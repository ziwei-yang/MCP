# agent-broker — 多引擎 × 多账号 Subagent 调度器 (MCP)

> **三段式阅读**：最前面是 **[TL;DR 速览](#tldr30-秒看懂)**（30 秒看完）｜中间是 **[规则与公式](#规则与公式)**（只看角色定义、路由规则和计算公式）｜最后面是 **[给 AI 看的接入与运维手册](#给-ai-看的接入协议安装与运维)**（MCP 协议、安装注册、CLI 与 tmux 配置）。写计划、送审计划的办法单独放在 **[计划审核怎么走](#计划审核怎么走)** 一节。

> **写计划第 1 部分，先记住这五条**
> 1. 第 1 部分只给人看。
> 2. 只有一页：原则快照之前不超过 3000 字。只数汉字、英文字母、数字，标点、空格、表格符号都不数；原则快照不算在内。
> 3. 不带技术细节：不写文件名、路径、命令、函数调用、运算符、正则或代码块（单独出现的名字以及反引号里的普通名称或短语不算）。
> 4. 把技术细节换成中文说一遍，也不行。
> 5. 审核提了意见，不准用「往第 1 部分里加细节」来回应。
>
> 怎么数字数、怎么自查、被退回怎么办，见 [计划审核怎么走](#计划审核怎么走)。

---

## TL;DR（30 秒看懂）

![agent-broker tmux 多引擎并行调度与实时配额示意图](./docs/tmux-preview.svg)

**这是什么？**  
一个跑在本机的 MCP + CLI 工具，把 **主对话**（Planner）和 **子代理**（Subagent）拆开：你可以同时挂载 **AGY**（Neon / Opus）、**Claude Code**、**Codex**、**MiniMax**（`mcode`）、**GLM**（智谱 Coding Plan `glm-5.4[1m]`）、**Kimi**，以及开箱即用的**通用 Anthropic 兼容驱动**（内置 **DeepSeek**、**阿里云百炼**、**火山方舟** 预设与通用 `anthropic_compat`）。主对话只管拆任务和验收；具体干活全交给 `agent-broker` 自动挑余量最足的账号执行，跑完自动通知主对话。

**子代理按任务类型分为 4 种常规角色（另有 1 种需人工明确调用的 `planner`）：**
- `explore`（只读调研）：看代码、查问题、收集信息，不改文件。
- `review`（只读审核）：自动用两个不同模型并行审方案或审代码，不改文件。
- `implement`（写代码）：在独立的 `git worktree` 里改代码，不污染当前工作区，改完再决定是否合入。
- `test`（跑测试）：在独立的 `git worktree` 里补测试或跑验证。
- `planner`（计划规划，**仅在人明确要求时才调用，主对话绝不自动派发**）：必须由人明确指定模型（只能选 **Fable** 或 **Neon**，思考档位 `high`，不走默认路由），无视预留线（用到 100% 或触发 429 才停），在独立的 `git worktree` 里研究、写测试小脚本和起草计划；每次只能指定一项职责（`plan_stage="part1_logic"` 补第 1 部分逻辑步骤，或 `plan_stage="part2_tech"` 写第 2 部分纯技术细节），目的或方向不完整时必须直接拒绝执行。

**现在怎么派活？**
- **自动双路审核**：每次 `review`（审方案 / 审代码）自动并行派给两个不同模型独立把关，同时返回两份带模型标注的审核报告，覆盖单模型容易漏掉的问题；一路失败或只剩一个模型可用时自动降级并提示主对话。例外只有一种：多路正反审核打开以后，审计划第 1 部分走多路正反审核，反方不能缺、正向至少一路（见 [计划审核怎么走](#计划审核怎么走)）。
- **分时段调度与高峰自动停派**（`account_schedule.yaml`，支持工作日 + 时段，配置损坏自动 fail-closed 保护，均在高峰前 15 分钟提前软停派）：
  - **MiniMax**（`mcode`）：每天 `23:00–09:00 HKT` 享 50% 折扣 → 夜间优先跑 MiniMax，**每天 `08:45–23:00 HKT` 自动停派**；
  - **GLM**（`glm-5.4[1m]` / `glm-5.3-flash`）：非高峰享 50% 积分折扣 → 非高峰并入主力池与双路审核，**周一～周五 `13:45–18:00 HKT` 自动停派**（周六日全天开放）；
  - **DeepSeek**（`deepseek-v4-pro` / `deepseek-flash`，按量人民币计费）：闲时半价 → **周一～周五 `08:45–12:00` 与 `13:45–18:00 HKT` 自动停派**（午休、夜间及周末全天半价开放），状态栏直接显示实时整数人民币余额（如 `DeepSeek ¥50`）；
  - **手动指定一律放行**：高峰停派仅拦截自动路由、双路审核与自动路由续轮；当你显式指定 `worker="glm"` / `worker="minimax"` / `worker="deepseek"` 时随时可用，绝不拦人。
- **主对话与审核额度保护**：给跑主对话的 **AGY-G**（Neon）和 **Claude**（Opus + Fable）留动态余量；**MiniMax** 和 **GLM** 各留最后 **15%** 专供审核（普通任务到 85% 停派）；**Codex** 专职审核（仅在所有主力池用空时回退）；`AGY-3P` 用到 **100%**。
- **MCP 无锁热重载薄壳**：`agent-broker-mcp` 外层仅维持 stdio 管道，每次工具调用起独立无锁子进程加载磁盘最新代码（零 Python 锁、不断连）；升级路由/修 bug/加新模型无需重启已打开的旧对话。
- **避免上下文越滚越大**：写代码的子代理每做完一步会自检要不要换新会话，回合结束时 `agent-broker` 也会给出 `continue_same_task` / `start_new_task` 建议。
- **tmux 状态栏 + 长期用量分析**：顶部按当前活跃终端宽度自动 1～4 列左对齐展示正在跑的子代理（带 `[T4 4/6]` 步骤高亮），下方用**三色进度条**（左侧同色深一档 = 预留区：主对话预留 / 审核保留、中段同色浅一档 = 普通子代理可用余量、右侧浅灰 = 已用完）展示各家实时配额；每次刷新顺手把各服务的 `%` 变化和 token 记进 SQLite，支持一键生成离线 HTML 用量看板（`agent-broker dashboard`）核查各模型真实效率与是否缩水。

**怎么用？**  
作为 MCP Server 直接集成在 **Claude Code** 和 **Antigravity**（Neon / AGY）里（也支持 Codex）。接好之后平时直接在主对话里正常提需求就行，不用手动敲命令；安装和运维细节全部放在最后的 [给 AI 看的接入与运维手册](#给-ai-看的接入协议安装与运维)。

---

## 规则与公式

```mermaid
flowchart LR
    U["用户"] --> P["主对话 (Claude Code / Antigravity / Codex)"]
    P -- "1. MCP create_task (含 step/caller)" --> M["agent-broker-mcp (无锁热重载薄壳 + SQLite)"]
    P -- "2. 后台跑 agent-broker run" --> R["实时额度 / 高峰停派 / 分时段路由器"]
    R --> W1["AGY (gemini / 3p)"]
    R --> W2["Claude Code (多账号)"]
    R --> W3["Codex (多账号)"]
    R --> W4["MiniMax / GLM / Kimi / 通用兼容 (DeepSeek·百炼·火山)"]
    W1 & W2 & W3 & W4 -- "只读调研 / 双路审核 / 独立 worktree 写代码" --> A["结果摘要 + session_context + patch.diff"]
    A -- "3. 自动通知主对话 -> get_result / apply" --> P
```

### 1. 角色、路由池与分时段策略

- **层级时段叠加**（`~/.config/agent-broker/tier_schedule.yaml`）：按 tier 名叠加 `active_hours: "HH:MM-HH:MM"` 与 `active_tz`（默认 `Asia/Hong_Kong`，半开区间 `[start, end)`，支持跨午夜如 `23:00-09:00`）。
- **账户级高峰停派**（`~/.config/agent-broker/account_schedule.yaml`）：支持按**星期 + 时段**配置 `blackout_windows`（均提前 15 分钟软停派：GLM 工作日 `13:45–18:00`、MiniMax 每天 `08:45–23:00`、DeepSeek 工作日 `08:45–12:00` 与 `13:45–18:00`），分级 fail-closed（单账号写错仅停派该账号，文件损坏自动回退上次合法快照 `account_schedule.last_good.yaml`）。高峰停派只拦自动路由、双路审核与自动路由任务的 `reply_task` 续轮，**手动显式指定 `worker=` 一律放行**。

| 角色（`role`） | 写入模式 | 路由池 | 离峰 `23:00–08:45 HKT` | 白天非高峰 / 高峰时段 |
| :--- | :--- | :--- | :--- | :--- |
| `explore` | 只读 | `large_context` | `minimax-M4` → `primary`（Neon / Opus / GLM-5.3-Flash / DeepSeek-Flash）→ `codex` | `primary`（Neon / AGY-Opus / Claude-Opus / GLM-5.3-Flash* / DeepSeek-Flash*）→ `codex`（MiniMax `08:45–23:00` 自动停派） |
| `implement` / `test` | 独立 `git worktree` | `execution` | `minimax-M3.1-Flash` → `primary`（Neon / Opus / GLM-5.3-Flash / DeepSeek-Flash / Kimi）→ `codex` | `primary`（Neon / AGY-Opus / Claude-Opus / GLM-5.3-Flash* / DeepSeek-Flash* / Kimi）→ `codex` |
| `review`（兼容 `plan_review` / `code_review`） | 只读 | `review` | **双路**：`minimax-M4` + 另一不同模型（`codex` / `glm-5.4` / `deepseek-v4-pro` / Opus / Neon） | **双路**：`codex` + `glm-5.4`* / `deepseek-v4-pro`*（缺位自动回退 Opus / Neon） |
| `planner`（**仅人明确调用，主对话禁自动触发**） | 独立 `git worktree`（允许主工作区有未提交改动） | `planner`（配置在 `~/.config/agent-broker/planner_policy.yaml`） | 必须人工指定 `fable` 或 `neon`（思考档位 `high`，无默认路由） | 同左；无视一切预留线，只到 100% 或 429 才停 |

> `*` GLM（工作日 `13:45–18:00 HKT`）与 DeepSeek（工作日 `08:45–12:00` 与 `13:45–18:00 HKT`）在高峰前 15 分钟自动停派跳过，其余时段及周六日全天开放。MiniMax 按旗舰 / 轻量拆分：`explore` / `review` 用 **`MiniMax-M4`**、`implement` / `test` 用 **`MiniMax-M3.1-Flash`**；GLM 与 DeepSeek 仅 `review` 用旗舰（**`glm-5.4[1m]`** / **`deepseek-v4-pro`**），其余全部角色（`explore` / `implement` / `test`）均用高速轻量模型（**`glm-5.3-flash`** / **`deepseek-flash`**，后者即 `DeepSeek-V4.1-Flash-1214`），兼顾审查深度、执行速度与成本。

- **双路降级**：`review` 只剩 1 个可用模型时自动降级单路并明确提示；1 成 1 败时保留成功报告并提示失败路。多路正反审核打开以后，审计划第 1 部分按可用模型家族个数排路：1 个模型家族跑正向一路 + 反方一路，2 个或更多模型家族跑正向两路（各用不同家族）+ 反方一路，反方不能缺、正向至少一路（见 [计划审核怎么走](#计划审核怎么走)）。
- **禁用模型与人工指定 Fable**：默认路由和自动双路审核绝不选中 `fable`（`worker="claude"` 也不会选中 `fable`）；除 `planner` 外，`review`（含 `plan_review` / `code_review`）、`explore`（调研）、`test`（测试）与 `implement`（写代码）全部角色均仅在**人明确要求**时允许显式指定 `worker="fable"`（或 `fable_planner_acc01`，主对话绝不自行指定；无视预留线，只到 100% 或 429 停）。Claude 的 `Fable` 周用量继续显示在 tmux 状态栏供主对话参考。
- **两段式计划与单次单一职责**：调用 `planner` 时必须同时传 `worker`（`fable` / `neon`）与 `plan_stage`（`part1_logic` 仅补全第 1 部分逻辑步骤，或 `part2_tech` 仅写第 2 部分纯技术细节；两者不能在同一次调用里混做）；目的或方向不完整时 Planner 必须拒绝执行。旧对话不重启 MCP 也能直接走命令行 `agent-broker create-task --role planner --worker fable|neon --plan-stage part1_logic|part2_tech --workdir <repo> --prompt-file <brief.md>` 创建任务，后续照常 `agent-broker run` 并用 MCP `get_result` 收结果。
- **临时指定引擎**：`create_task(..., worker="glm")` / `worker="minimax_acc01"` 或 `agent-broker run <id> <turn> --worker codex` 可临时覆盖默认路由并**绕过账户高峰停派**（只读、额度与安全限制照常生效；人明确指定时也可在任意角色上用 `worker="fable"` 或 `--worker fable`）。

### 2. 池内负载均衡打分（`%/h`）

同一 tier 内多个可用 worker 按 **扣除预留后的每小时可用余量** 竞争：

```text
hours_left = max((resets_at - now) / 3600, 1.0)               # 缺 resets_at 按 168h
penalty    = (inflight + unreconciled_ended + 1) * 5%         # 每多 1 个并发任务扣 5%，把并行任务摊开
base_rate  = max(0, threshold_7d - (used_7d + penalty)) / hours_left
atten_5h   = min(1.0, max(0, threshold_5h - (used_5h + penalty)) / 30%)   # 无 5h 窗恒为 1.0
score      = base_rate * atten_5h * worker.weight
```

- 距离重置越近、余量越足的账号得分越高；得分相同时优先选最久没派过活的（LRU），再按 `worker_id` 字母序决定。
- `opus_acc01`（Claude）默认 `weight = 0.5`，其余 `1.0`。

### 3. 停派上限与主对话动态预留

除打分扣 `5%` 外，派发前还会按同桶正在跑的并发数做并发预扣 `used_pct + inflight * inflight_hold_pct >= threshold`（内置基线：`AGY-G` `5h 1% / 7d 0.5%`、`AGY-3P` `5h 10% / 7d 15%`、`Claude` `7d 0.3%`、`Codex` `5h 10% / 7d 1.5%`、`MiniMax` `7d 0.5%`、`GLM` `5h 3% / 7d 0.5%`，并可按 `~/.config/agent-broker/subscriptions.yaml` 中的订阅档位自动按比例缩放），并发越多越临近上限自动收窄；标了 `is_planner_shared: true` 的主对话共享账号若拿不到有效云端快照，宁可暂停派发也不盲派。通用兼容驱动分两类：配置了 `<PREFIX>_BALANCE_URL` / `COMPAT_BALANCE_URL` 的按量余额账号（如 DeepSeek `/user/balance`）走 `balance_api` 实时余额探测，无 5h/7d 或本地次数上限、余额降为 `¥0` 时自动停派；无云端额度/余额 API 的驱动（百炼 / 火山 / `anthropic_compat`）通过 `local_window_only` 哨兵快照自动使用本地 5 小时滚动窗口预算（`local_window_budget`，默认 20 次/5h，429 冷却期满自动恢复不死锁）。

| 账号 / 桶 | `weight` | `5h` 停派上限 | `7d` 停派上限 | 说明 |
| :--- | :---: | :--- | :--- | :--- |
| **AGY Gemini**（`agy_acc01:gemini`，主对话共享） | `1.0` | `100% - min(10%, 2%/时)` | `100% - min(30%, 15%/天 + 1%/时)` | 剩 `>=48h` 留 30%，最后 48h 逐步释放到 0% |
| **Claude**（`claude_acc01:default`，主对话共享） | `0.5` | 无 `5h` 窗 | `100% - min(50%, max(reserve_fable, min(15%, 1%/时)))` | `reserve_fable = 50% * (1 - used_fable/100)`，保住 Fable 剩余份额 + 主对话 15% 最低余量 |
| **AGY 3P**（`agy_acc01:3p`） | `1.0` | `>= 100%` | `>= 100%` | 不跑主对话，用到 100% |
| **Codex**（`codex_acc01:default`，与网页对话共享） | `1.0` | `>= 85%` | `>= 85%` | `5h` 与 `7d`（约 $3/周）均永久预留 15% 给网页对话；专职审核（非审核仅兜底回退），状态栏整段余量以深蓝标示 |
| **MiniMax**（`minimax_acc01:default`，`MiniMax-M4` / `MiniMax-M3.1-Flash`） | `1.0` | `>= 100%`（无硬锁） | 普通 `>= 85%` / 审核 `>= 100%` | 留最后 15% 专供审核（左侧明快粉标示）；`explore`/`review` 用 M4、`implement`/`test` 用 M3.1-Flash；每天 `08:45–23:00` 自动停派，仅 `23:00–08:45` 离峰半价自动派单（手动指定放行） |
| **GLM**（`glm_acc01:default`，`glm-5.4[1m]` / `glm-5.3-flash`） | `1.0` | 调研/编码 `>= 80%` / 审核 `>= 90%` | 普通 `>= 85%` / 审核 `>= 100%` | 留最后 15% 专供审核（左侧深紫标示）；仅 `review` 用 5.4，其余角色（`explore`/`implement`/`test`）均用 Flash；工作日 `13:45–18:00` 自动停派，周六日全天开放（手动指定放行） |
| **DeepSeek**（`deepseek_acc01:default`，`deepseek-v4-pro` / `deepseek-flash`） | `1.0` | 无百分比上限（看余额） | 无百分比上限（看余额） | 走 `/user/balance` 实时人民币余额，余额 `<= ¥0` 自动停派；仅 `review` 用 V4-Pro，其余角色（`explore`/`implement`/`test`）均用 `deepseek-flash`（`DeepSeek-V4.1-Flash-1214`）；工作日 `08:45–12:00` 与 `13:45–18:00` 自动停派，其余时段及周末全天半价（手动指定放行） |

- **状态栏三色预留比例与余额徽章**：对每个百分比配额桶，在其所有 worker 与活跃窗口的预留规则（`7d` 分段衰减、`5h` 线性衰减、Claude 的 `Fable` 剩余份额与时间保底、静态审核保留；以及仅在 `review` 与回退 tier 中的专职审核池按 `100%` 标示）中取**最大生效预留比例**，用**各服务同色系深一档**（AGY-G 深青、Claude 深橙、Codex 深蓝、MiniMax 明快粉、GLM 深紫）标在进度条左侧；一旦剩余额度跌入预留线以内，中段浅色可用区缩为 `0` 列完全消失，一眼看清普通子代理已停派。按量余额驱动（如 DeepSeek）直接以整数人民币显示余额（宽屏 `DeepSeek ¥50` / 窄屏 `DS ¥50`，按余量绿/橙/红着色，`¥0` 置灰）；无云端额度或余额 API 的兼容驱动（百炼 / 火山 / Compat）以真实彩色进度条展示本地窗口余量（如 `Bailian 20/20`）。

### 4. Codex 临期帮忙分担（可选 `spillover`）

可在 `pools.execution.spillover` 开启：当 `primary` 最高小时余量 `< 0.55%/h` **且** Codex 剩 `>= 20%`、距重置 `<= 36h` 时，临时允许 Codex 以 `max_inflight: 1`、`score_weight: 0.25` 帮忙分担，避免临期余量白白过期。

### 5. 续接原会话、降级与 429 重试

- **续接原会话**（`reply_task`）：同一个任务的后续轮次固定回到原账号和原 CLI 会话，不中途换引擎。
- **出错处理**：配置或安全违规立即停；登录/认证出错默认直接报错不悄悄换引擎；额度用尽或冷却时顺延下一 tier；首轮执行遇到 429 且 worktree 仍干净时自动冷却原桶并切到备选重试。
- **隔离、工具效率与换新会话**：子代理内部注入 `AGENT_BROKER_WORKER=1`（0 个 MCP 工具，禁止子代理再派子代理）；目标仓带有 `rules/rule_dictionary.md` 时按 `role` 自动注入对应规则字典条目（无字典的仓库则按原逻辑提取 `AGENTS.md`/`rules/` 摘要，绝不硬编码特定仓库名）；按角色下发精简工具调用约束（`implement`/`test` 带约 60 步客观交棒预算与防重读/合并修改/截短测试输出提示，非基准 `explore` 带按片段读提示，`review`/`planner` 与基准测试绝不注入）；`summary.session_context.next_step_recommendation` 按 `min(180k, 50% window)` 给换新建议（对不报逐步 usage 的 Codex/GLM/MiniMax 自动按本轮增量与步数做有界估算并标 `(estimated)`）；`agent-broker run` 默认输出精简回执、双路审核正文不再在 `reports[]` 重复存放；>8MB 日志头尾分段读取，不丢尾部结果。

---

## 计划审核怎么走

计划分两部分送审：第 1 部分写目的、方向、逻辑步骤，第 2 部分写执行技术细节。**审第 1 部分走多路正反审核，审第 2 部分和代码评审一直是两路。** 所有计划都一样，不分新计划、老计划。

### 1. 哪一段审核跑几路

| 审什么 | 跑几路 | 怎样算通过 | 审到几轮停 |
| :--- | :--- | :--- | :--- |
| 计划第 1 部分 | 多路正反审核：2 个或更多模型家族可用时，正向两路（各用不同家族）查逻辑和真 bug、反方一路（可与正向共用，有第三个家族优先用第三个）照规则查有没有违反；只有 1 个模型家族可用时，正向只跑一路 + 反方一路（两路用同一模型，不拿同一模型跑两路正向）。反方不能缺、正向至少一路（规则第 477 条） | 必跑的路都有效（反方有效、正向一路或两路有效）、正向各路合计没有 `P0` 和 `P1`、没有必须改的意见挡着 | 程序数：常规 3 轮、大规模 6 轮，到了就停下找使用者 |
| 计划第 2 部分 | 两路，用两个不同的模型；只剩一个模型时降为一路并提示（规则第 291 条） | 两路合计没有 `P0` 和 `P1`，两条必答项（同类问题、根源消灭）没有答「没有」的 | 程序不判断、不拦。主对话看每轮剩下的 `P0`、`P1` 个数：在减少就接着审，持平或反弹就停下找使用者（见第 4 小节） |
| 代码评审 | 两路，同上 | 两路合计没有 `P0` 和 `P1` | 主对话数：常规 3 轮、大规模 6 轮，到了还没收敛就停下找使用者 |

规则写在 `01_shared_headers/rules/`，现在有效的是 177 条，其中审第 1 部分时反方要查 31 条，下一个新编号是 501；规则改过以后，以规则仓里的为准。

送审时都要说明审的是哪份计划的哪一部分，写法只有两种，任选一种：调 `create_task` 时成对传 `plan_path` 和 `plan_part`；或者在任务说明里各占一行写 `计划路径：<计划路径>` 和 `审核部分：1`（审第 2 部分写 `审核部分：2`）。两样都没写，审核照常跑，但不算这份计划的计划审核。

### 2. 先看多路正反审核打开了没有

多路正反审核上线时由使用者点头打开一次。没打开之前，第 1 部分也先按两路审。任何人、任何时候都可以敲：

```bash
agent-broker plan-gate status
```

会看到一段 JSON。只看两栏：`enabled`（合入代码前查不查计划审核的总开关）和 `scheme`（多路正反审核打开没有：`triple` 是打开了，`legacy` 是没打开）。

| `enabled` | `scheme` | 审第 1 部分 | 送审第 2 部分 | 合入代码 |
| :--- | :--- | :--- | :--- | :--- |
| `true` | `triple` | 程序先查，查过了再走多路正反审核 | 第 1 部分没审过、没通过、或者查得出审过之后改过，就不收 | 两部分都查 |
| `true` | `legacy` | 两路 | 不查第 1 部分 | 只查第 2 部分 |
| `false` | 不管是什么 | 两路 | 不查第 1 部分 | 不查计划审核 |

派实现、测试任务一直不拦。

### 3. 第 1 部分：写法、自查、多路正反审核

#### 3.1 计划文件要有的固定写法

```text
# <计划标题>

状态：第 1 部分审核中。

## 第 1 部分：目的、方向、逻辑步骤
（给人看的正文，一页以内）

### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）
（快照内容，不算字数）
<!-- plan-part1-end -->

## 第 2 部分：执行技术细节
（技术细节）
<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->
（评审记录等，不算送审的正文）
```

- 原则快照标题必须有，而且只能有一个；第 1 部分的正文都写在它前面。
- `<!-- plan-part1-end -->` 单独占一行，必须有，而且只能有一行，放在快照末尾。
- 状态行（标题下面那一行「状态：…。」）只写进度，照固定格式写时，改它不算改了计划内容，不用重审。

逐条的写法和状态行能用哪些短句，见 [PLANNER_GUIDE.md](./PLANNER_GUIDE.md)。

#### 3.2 送审前先自己查一遍

写计划的人或 AI，在送审第 1 部分之前敲。写法只有一种：用装了 `agent-broker` 的那个 Python，加 `-B -m agent_broker.cli plan-count <计划文件>`（数字数）或 `-B -m agent_broker.cli plan-check <计划文件>`（字数、固定写法、文件名／路径／命令／函数调用／代码运算／代码块一起查；单独出现的名字和反引号里的普通名称或短语不算）。

怎么找到那个 Python：`agent-broker` 入口脚本的第一行写着它的路径。

```bash
head -1 "$(command -v agent-broker)"                          # 第一行形如 #!/…/python，「#!」后面就是那个 Python
<那个 Python> -B -m agent_broker.cli plan-count <计划文件>    # 只数字数
<那个 Python> -B -m agent_broker.cli plan-check <计划文件>    # 送审入口查的那几样，全查一遍
```

照 `python3 -B -m agent_broker.cli` 敲跑不起来：系统默认的 `python3` 里没有 `agent-broker` 这个包。

会看到两行：第一行是 JSON，第二行是一句中文结论，比如「原则快照之前 2987 字（上限 3000），没有超过一页。」或者以「退回：」开头、写明原因的一句。退出码 0 是合格，1 是退回，2 是文件读不了。退回了就照结论改，改到合格再送审。这两个命令只读文件，子代理环境里也能敲；审核方用的是同一个计数器。

#### 3.3 送审以后会怎样

主对话照常用 `create_task` 建一个 `review` 任务并在后台跑，结果用 `get_result` 看。

1. **程序先查第 1 部分**：字数、固定写法、有没有文件名、路径、命令、函数调用、运算符或代码块（单独出现的名字以及反引号里的普通名称或短语不算），每一轮都查。没过就退回，这一轮不派任何模型、不占轮次，结论里列出每一处命中的行、词、原因和两条出路：一是照着改掉；二是请使用者给原话放行这一处（见 3.4）。计划文件不是有效的 UTF-8、文件读不出来、续审时固定行写错的，同样当场退回并写明原因。
2. **多路正反审核**：正向找逻辑问题（`P0`、`P1`），反方逐条对着规则查有没有违反。用哪个模型、有没有模型可用由 `agent-broker` 从使用者定的能用名单里照平常办法排（见第 6 小节，Fable 不参加正式计划审核），按模型家族（`canonical_model_family`）算：只有 1 个模型家族可用时，正向只跑一路（`forward1`）+ 反方一路（两路用同一模型，不拿同一模型跑两路正向）；有 2 个或更多模型家族可用时，正向两路（`forward1`、`forward2`）各用一个不同家族、反方一路可与正向共用（有第三个家族时优先用第三个）。审核模型第一次回答有漏答、引句对不上或格式不合要求时，程序会续同一个会话让它只补答缺漏的那几条（每批最多补答 2 次），补答用完还不行才换别的模型重跑这一路（不占轮次）。一路缺席或作废只重跑它：反方重跑不成、正向一路都没有、没有可用模型（带出 `agent-broker` 选路报错原因），或规则库读不出来、只读到一部分、没有要反方查的规则时，状态停在 `lanes_incomplete` 并留一条通知写明原因，不算通过也不占轮次；正向重跑不成、还剩一路的照常判。
3. **判定**：必跑的路都有效（反方有效、正向一路或两路有效）、正向各路合计没有 `P0` 和 `P1`、没有必须改的意见挡着，这一部分才算通过。结果里有这一轮的状态、一句中文说明（`status_zh`）、要转告使用者的话（`user_notice`，本轮正向只跑了一路时会注明）、还没处理的问题清单（`open_findings`）、第几轮（`round_no`）。每种状态接下来怎么办，见 [PLANNER_GUIDE.md](./PLANNER_GUIDE.md) 的状态表。
4. **第 1 部分通过以后才能送第 2 部分**；两部分都通过，才能合入代码。
5. **实现问题不挡第 1 部分**：审核提到的「怎么实现」的问题只记下来，送审第 2 部分时由程序附给两路核对（见第 4 小节）。不用、也不准往第 1 部分里加细节来回应。

想看审到哪了，敲 `agent-broker plan-review status --plan <计划路径>`：会看到这份计划两个部分各自的状态、还没处理的问题和没定的异议；第 1 部分跑过多路正反审核的，还会列出每一路是在跑、有效、被换下、没跑成还是未派（单正向结案时未派的正向路标「未派（本轮正向只跑了一路）」），以及用的哪个模型。只跑过两路的计划也查得到。不带 `--plan` 时列出所有正在跑的第 1 部分多路正反审核。某一轮标着「父进程已不在」的，不用等，直接重新送审。这个命令只看，不改任何东西。

程序留给使用者的通知，会由工具调用之后的自动提醒贴进主对话，一次放不下的留到下一次贴。单独一条就太长的会截断，末尾写明略去多少字和通知 ID；敲 `agent-broker plan-review notice --id <通知 ID>` 看全文，加 `--json` 输出 JSON。这个命令同样只看，不改任何东西。

#### 3.4 使用者要亲口说的三件事

下面三条命令都只管第 1 部分，由主对话敲，但都只认使用者的原话，命令里不能写「使用者已同意」这类结论。原话指使用者在 Claude 主对话（或 Codex 的终端界面）里亲手打的字；贴进来的文字、提问框里点选或填写的回答、在 `agy` 里说的话都不算。查不到原话时，程序会留一条通知，请使用者在 Claude 主对话里直接打字回答。

```bash
agent-broker plan-review waive    --finding <问题 ID> --author-family <模型家族> --quote "<使用者原话>"                 # 放行某一条意见
agent-broker plan-review continue --plan <计划路径> --part 1 --quote "<使用者原话>"                                   # 到轮次上限后多审一轮，只管第 1 部分
agent-broker plan-review decide   --finding <问题 ID> --author-family <模型家族> [--quote "<使用者原话>"]               # 登记使用者对一条异议的决定
```

| 什么时候 | 敲哪条 | 程序怎么核对 | 会看到什么 |
| :--- | :--- | :--- | :--- |
| 使用者明确说过某一条意见不用改 | `plan-review waive` | 先在对话记录里找到这句原话，再派一个作者以外的模型核对：是不是本人写的、说的是不是这份计划、是不是这一条、是不是笼统的同意。只说「同意」「可以」「就这样」不放行；同一句话只能给一份计划用 | 「放行了」；没成是「没放行，已转交使用者当面确认」 |
| 审到轮次上限，使用者说继续 | `plan-review continue` | 只查这句话是使用者亲手打的、时间在程序问过之后。只多给一轮审核，不放行任何问题 | 「登记了」，之后重新送审 |
| 使用者对一条待他定的异议表了态 | `plan-review decide` | 查原话，再派一个作者以外的模型读出使用者选的是哪一边；读不出就再问一次 | 「定了」；模型一时排不出来是「原话存下了，等模型核对」，之后不带 `--quote` 再敲一次 |

`plan-review waive` 和 `plan-review decide` 都必须带 `--author-family <模型家族>`（写计划的那个模型的家族），不带会直接报错（退出码 2），因为核对使用者原话的必须是作者以外的一方，程序不会从作者所在的模型家族里选核对模型。命令成功退出码是 0，没成是 1，加 `--json` 输出 JSON。放行和定下来的结论只对那一处有效：那一句后来改了、挪到别的小节了，或者对应的规则正文改了，要重新确认。

带规则编号的意见，要核实规则正文才能放行、登记决定或派复核：规则库读不到、或者只读到一部分时一律不收，会写明原因，修好规则库再敲一次。规则库读得全、只是那一号规则已经作废的照常收，回执里写明「第 N 条已作废」；这样定下来的，本轮不会因此转成通过，要再送审一轮。

#### 3.5 不同意某条意见：提异议

只有审第 1 部分有这一步；审第 2 部分走两路，没有异议这一步，对第 2 部分的意见敲这些命令会被拒收。下面几条命令都由主对话敲（子代理环境里敲不了），加 `--json` 可输出 JSON。

```bash
agent-broker plan-review object --finding <问题 ID> --reason-file <文件> --author-family <模型家族>          # 对某条意见提异议并派复核
agent-broker plan-review object --rerun [--plan <计划路径>] --author-family <模型家族>                       # 复核没跑成时，照同一条再派一次
agent-broker plan-review decide --finding <问题 ID> --author-family <模型家族> [--quote "<使用者原话>"]      # 登记使用者对异议的决定
```

- **什么时候提、怎么写理由**：作者认为某条必须改的意见判错了，先写一份理由文件——**第一行是一句不带实现细节的大白话**（会直接给使用者看，带文件名、路径、命令、代码会被拒收），后面写详细理由——再由主对话敲 `plan-review object` 提交。`--finding` 和 `--reason-file` 可以各给几次一一对应，也可以几条共用一个理由文件，同一次提的几条合并派一次复核。`--author-family` 写计划作者的模型家族，程序会派一个既不在原判家族、也不在作者家族里的模型复核，结论只有三种：同意原判、不同意原判、拿不准。
- **会看到什么**：每条会打印「异议已登记，现在是『…』（复核：…）」或「没有登记」及原因；全部登记退出码是 0，有没登记的是 1，参数不对是 2。复核没跑成、停在「待核对」时，主对话敲 `plan-review object --rerun` 照同一条再派一次（不另记一条异议），带上 `--plan` 可只重派这一份计划的。
- **每条异议都交使用者定**：复核结论只作参考。主对话把每条的原判、作者理由、复核结论（以及双方各一句不带实现细节的大白话）转告使用者；使用者三选一：审核对（作者照改）、作者对（这条不再计入）、规则没管到或没写清（要同时说清三件事：规则库怎么改、这一条这次按哪边算、规则改动从哪一轮送审起管；第三件不说就从下一轮起，说了当前这一轮、更早的，或者读不出是第几轮的，会再问一次）。使用者在 Claude 主对话（或 Codex 终端界面）里直接打字回答后，主对话敲 `plan-review decide`（必带 `--author-family`）登记。
- **接下来怎么办**：提异议不改这一轮的状态，不退轮次，也不拦接着送审；这一条没定之前仍然挡着通过，别的问题照改照送。被驳回过、内容没改的不能再提。

#### 3.6 轮次上限和计划规模

- 审第 1 部分的轮次由程序数。只有必跑的路都有效（反方有效、正向至少一路有效）、判为没通过的一轮才算一轮；程序退回、必跑的路没凑齐（`lanes_incomplete`）、没跑成的都不算。通过一次，轮次清零。
- 上限：常规 3 轮，大规模 6 轮。大规模的计划，送审时在自己写的任务说明里单独加一行 `计划规模：大规模`，写过一次以后各轮沿用。到了上限之后才补写的不算。
- 到了上限，状态是 `needs_user`，程序不再收第 1 部分的送审。主对话停下，把情况告诉使用者；使用者说继续，用 `plan-review continue` 登记，再送审。

### 4. 第 2 部分和代码评审：两路

- **怎么送**：用 `review` 角色，自动两路并行审，两份报告一起回来；只剩一个模型时降为一路并提示（见 [规则与公式](#规则与公式) 第 1 小节）。提 `P0`、`P1` 之前必须证明真实生产条件下怎么触发。
- **第 1 部分留下的实现问题怎么传过来**：审第 1 部分时记下的实现问题，程序在送审第 2 部分时自动拼进两路的任务书，不用手工抄。两路逐条核对：解决了的，写明第 2 部分哪一节解决的；没解决的，写清查了哪几节、在什么情况下一步步出问题、后果是什么，按后果报 `P0` 或 `P1`；写不出怎么一步步出问题的，只能报 `P2`。多路正反审核没打开时不附这份清单。
- **审第 2 部分审到几轮**：程序不判断、不拦，由主对话照规则第 51、307 条看趋势。数的是每一轮两路合并、去掉重复以后剩下的 `P0`、`P1` 个数（两路报的是同一个问题，算一个）：
  - 比上一轮少，就是在收敛，接着改、接着审，不找使用者，到了 3 轮、6 轮也一样。例如三轮分别剩 5、3、1 个，第 4 轮照常送。
  - 和上一轮一样多，或者反而变多，算看不出趋势，停下找使用者。
  - 第 1 轮没有上一轮可比，改完照常送下一轮。
  - 收敛过、之后又改了正文重新送审的，从头数，那一轮当第 1 轮。
  - 审出来要改第 1 部分的（目的、方向、逻辑步骤或原则快照），不管还在不在收敛，都停下回使用者。
- **代码评审审到几轮**：上限不变，常规 3 轮、大规模 6 轮，由主对话数，到了还没收敛就停下找使用者。

### 5. 已经在走的计划，打开多路正反审核那一刻怎么算

打开之后，所有计划的第 1 部分下一次送审都走多路正反审核；打开之前审过的结果照认，看第 1 部分最近一次判出来的结果。正在跑的那一轮照开跑时的办法跑完。

| 打开那一刻做到哪一步 | 之后会怎样 | 要做什么 |
| :--- | :--- | :--- |
| 两部分都审过通过，准备合入 | 结果照认，直接能合入 | 不用重审 |
| 第 1 部分通过了，第 2 部分在审 | 第 1 部分的结果照认，第 2 部分接着走两路 | 照常往下审 |
| 第 1 部分从没审过，就在做或审第 2 部分 | 正在跑的那一轮跑完；之后再送第 2 部分或者合入，都会被拦，第 2 部分以前通过了的也一样 | 先把第 1 部分改成 3.1 的写法，走多路正反审核补审通过。正文改动过，第 2 部分一般也要再审一遍 |
| 第 1 部分审到一半，或者最近一次没通过 | 正在跑的两路跑完：通过了照认；没通过，下一次送审第 1 部分走多路正反审核 | 照结果走。最近一次没通过的，第 2 部分送不进去，也合入不了 |

打开之前审过的计划，之后又改了第 1 部分，程序认不认得出来，看文件里有没有 `<!-- plan-part1-end -->` 那一行：

- 有唯一一行的：审的时候，或者打开多路正反审核的那条命令执行时，程序记下了当时的内容，之后改了就认得出来。
- 没有的：照样认作审过，改了也认不出来。自己改了第 1 部分，要记得重新送审。

### 6. 审核模型的考试与能用名单

审核模型的考试用本项目已结案的真实问题在启用前考一次，成绩按程度看、不设一票否决；**哪些模型能用由使用者定名单决定**，不再由题库自动判分决定，之后也不再定期自动再考（除非使用者要求再手动跑）。Fable 即使在能用名单里，也不参加正式的计划审核（不进多路正反审核、不当复核和原话核对模型）。程序题那 20 份（不调模型、拿标准答案自动查）保留。子代理环境里敲不了下面这些命令。

```bash
agent-broker plan-exam program --rules-ref <规则仓的分支或提交> [--state-dir <隔离目录>]                              # 程序题：不起模型，很快
agent-broker plan-exam approve --worker <worker 或家族> [--worker <worker 或家族>] --quote "<使用者原话>" [--state-dir <目录>]  # 按使用者原话登记能用的模型
agent-broker plan-exam revoke  --worker <worker 或家族> [--worker <worker 或家族>] [--state-dir <目录>]               # 把某个模型移出能用名单
agent-broker plan-exam status  [--state-dir <目录>]                                                                  # 看能用名单、程序题结果和启用还缺什么
agent-broker plan-exam run     --rules-ref <规则仓的分支或提交> --state-dir <隔离目录>                                # 可选手动考题库：起真实模型，花真实额度
agent-broker plan-exam import  --from <隔离目录>                                                                     # 把隔离目录里的结果文件搬进正式库
```

- **`plan-exam program`**：考程序检查那一半（20 份，不调模型）。会看到一行 JSON 和一句「程序题 N 份，全过。」，没过的会列出题号。退出码 0 是全过。规则库读不到、或者只读到一部分时报错不开考（退出码 2），`plan-exam run` 也一样。
- **`plan-exam approve` / `plan-exam revoke`**：管理使用者定的能用名单（存在 `<state_dir>/plan_exam/approved_models.json`）。`approve` 必须带非空的 `--quote`（原话为空拒收），来源记为使用者决定，连同原话和时间存下来；`--worker` 可写 worker 名（如 `opus_acc01`）、型号或家族名（如 `opus`、`neon`、`minimax`、`glm`、`fable`），可重复传多次。`revoke` 把点到的模型或家族改回不能用。即使把 Fable 记进能用名单，多路正反审核、复核和原话核对仍然排除它，`status` 会如实显示「能用，但不参加正式审核」。
- **`plan-exam status`**：不带 `--state-dir` 时看正式库和正式名单。会看到：程序题全过没有、使用者定的能用名单（含来源、原话、时间及 Fable 不参加正式审核的标注）、「多路正反审核排布：…」四档展示（≥3 家／2 家／1 家／0 家）、核对池、定期再考开关状态、已有题库成绩（仅供参考，不影响能不能用）以及启用还缺哪一条（不再把不够三家列为启用缺项）。
- **不再定期自动再考**：任务结束时默认不做定期到期检查、不起后台考试进程（`plan_review.yaml` 的 `periodic_exam_enabled` 默认为 `false`）；成绩过期或到期不再让任何模型失去资格。手动命令 `plan-exam run` 保留，使用者要求时可手动跑（默认不含 Fable，显式 `--worker <fable>` 时可以考 Fable；支持 `--lanes`、`--papers`、`--rules-repo`、`--exam-dir`、`--periodic`、`--restart-period`、`--with-quote-samples`），`plan-exam import` 用于导入隔离目录的结果文件（重复导入结果一样）。

### 7. 启用多路正反审核和整套退回

每一步都由主对话执行，每一步都要使用者点头。

**启用**，按这个顺序：

1. 合入 `mcp` 代码，多路正反审核先不打开。敲 `agent-broker plan-gate status`，`scheme` 一栏是 `legacy`；照现有的两路审一份计划，行为和以前一样。代码必须先于规则库上线。
2. 规则库上线：条文带编号，检查表由使用者定稿（表的第一行是「状态：使用者已定」）。规则正文写的就是「第 1 部分多路正反审核，第 2 部分和代码评审两路」，所以开始这一步之前先拿到使用者对第 4 步的同意，第 2 到第 4 步连着做完，中间不留空档。
3. 跑程序题并登记能用名单：敲 `plan-exam program` 确认程序题全过（隔离目录跑的可用 `plan-exam import` 导入正式库），再按使用者原话敲 `plan-exam approve --worker … --quote "…"` 登记能用的模型。启用检查只查三项：**程序题全过**、**检查表已定稿**、**规则库完整可读**（去掉凑三家要求；有没有模型可用由 `agent-broker` 照平常办法选路与报错）。不再要求任何模型的题库成绩或误判限度；已有题库成绩读得到就只在 `agent-broker plan-exam status` 里作参考展示。
4. 打开：敲 `agent-broker plan-gate enable --scheme triple`（目标仓自己没有规则字典时，加 `--shared-dict <共享字典路径>`）；总开关已经开着时，也可以敲 `agent-broker plan-gate set-scheme --scheme triple`。
   - **先检查**：只要一条命令执行完会变成「总开关开着且 `scheme` 是 `triple`」，程序就会查上述三项（规则库读不读得全、规则检查表定稿没有、程序题全过没有）——包括关掉总开关后库里仍记着 `triple` 再敲 `plan-gate enable`，以及开着时敲 `plan-gate enable --shared-dict <共享字典路径>` 更换规则字典。条件不满足就报「还不能开」并列出缺哪一条和用哪条命令补，不会改动设置。总开关关着时敲 `agent-broker plan-gate set-scheme --scheme triple` 只记下来、不检查也不生效，以后敲 `plan-gate enable` 时再查。
   - **再补记**：检查通过后，程序给打开之前审过的计划补记一次第 1 部分当时的内容，输出里的 `part1_baseline` 列出补了哪几份、没补的是哪几份和原因。没补的那几份抄给使用者：它们改了第 1 部分程序认不出来（见第 5 小节）。
5. 盯着第一份计划走完：第 1 部分多路正反审核、第 2 部分两路并且收到第 1 部分的实现问题清单、合入，都正常。

**整套退回**：平时出问题就修，不靠来回拨开关。只有使用者定了「整个退回上线前的版本」，才按下面整套做完，不能只做第 1 步就停：那时规则正文写的是多路正反审核，程序跑的却是两路。

1. `agent-broker plan-gate set-scheme --scheme legacy`。立即生效，不用重启，之后送审第 1 部分走两路。
2. `agent-broker plan-review status`（不带 `--plan`）列出还在跑的多路正反审核：标着「父进程已不在」的不用等，直接重新送审；其余的等它按多路正反审核跑完，没通过的再按两路重新送审。再敲 `agent-broker plan-gate status`，确认 `scheme` 一栏是 `legacy`。
3. 规则仓撤回多路正反审核的条文和检查表，补回两路审第 1 部分的条文，跑同步脚本。编号不退：撤掉的号留空，补回来的条文拿新号；和多路正反审核无关的规则改动不撤。
4. 把两个兄弟仓 `AGENTS.md` 和两份全局文件里手写的那一段退回去。
5. 撤回 `mcp` 里多路正反审核的代码，保留两样：按编号贴规则正文、`plan-count` 和 `plan-check`。库里新加的表和列留着，旧代码不读它们。
6. 按两路送审一份计划并合入一次，确认和上线前一样。

`agent-broker plan-gate disable` 关的是总开关，不是退回：关掉以后合入代码不再查计划审核，所有计划的审核都是两路。

---

## 给 AI 看的：接入协议、安装与运维

> **致接入本 MCP Server 的主对话 AI**（Claude Code / Antigravity / Codex 等）：第 1～2 节可直接放入全局 System Rule（`~/.claude/CLAUDE.md` / `~/.gemini/config/GEMINI.md`）；第 3～6 节供安装、配置和排查使用。

### 1. MCP 工具清单（`agent-broker`）

| 工具名 | 作用 | 关键参数 |
| :--- | :--- | :--- |
| `create_task` | 创建子代理任务，返回 `task_id`、`turn_id` 与运行命令 | `role`, `prompt`, `workdir`, `title`, `caller`（主题）, `step`（步骤如 `T4 4/6`）, `worker`（可选指定引擎；`planner` 必填 `fable`/`neon`）, `plan_stage`（仅 `planner` 必填：`part1_logic` 或 `part2_tech`）, `source_task_id`（绑定评审） |
| `reply_task` | 向已完成/失败/取消的任务追加续轮（回到原会话与模型） | `task_id`, `expected_turn_id`, `prompt` |
| `get_result` | 获取结论（可重复调用），含 `session_context` 换新建议、双路审核报告、改动文件、`patch_sha256`、`review_verdict` 与日志路径 | `task_id`, `turn_id`（可选） |
| `list_tasks` | 列出最近任务及状态 | `limit` |
| `cancel_task` | 中止排队中或运行中的任务并清理进程组 | `task_id` |
| `worktree_action` | 对写入任务 worktree 执行 `diff` / `apply` / `discard` / `resolve_conflict` | `task_id`, `action`, `require_review_match`（默认 `false`）, `expected_patch_sha256` |
| `engine_status` | 查看各家实时云端额度、冷却期与可用性 | `refresh`（`true` 触发实时查询） |

### 2. 标准执行协议（Scheme B+）

1. **不用自带子代理工具**：委派调研、评审、实现、测试一律走 `agent-broker` MCP，不调用客户端自带的 `Agent` / `Task` / `invoke_subagent` / `define_subagent`。
2. **创建任务**（`create_task`）：
   - 只读：`explore`（调研/取证）、`review`（自动双路并行审核：Codex + MiniMax-M4，回退 Opus / Neon；兼容 `plan_review` / `code_review`；多路正反审核打开以后，审计划第 1 部分自动走多路正反审核）。
   - 写入（独立 `git worktree`）：`implement`、`test`。
   - 必传简洁 `title` 与 `caller`；对 `implement`（及绑定步骤的 `review`/`test`）**务必传入** `step`（如 `step="T4 4/6"`），旧 MCP 会话未加载 `step` 时写在 `caller` 里（如 `T4(4/6)`）。
3. **后台执行、不轮询**：用客户端自带的后台命令跑 `agent-broker run <task_id> <turn_id>`（按需可加 `--worker <worker_id|driver>`），禁止 `sleep` 循环轮询，等待自动通知。
4. **分步推进与换新会话**：按计划步骤（`T0`/`T1`/`T2`…）单步切片派活、读改分离；每次返回后看结论、子代理开头的换新建议与 `summary.session_context.next_step_recommendation`（`continue_same_task` vs `start_new_task`），任一方建议换新就合入或提交后新开 `create_task`，仍轻才 `reply_task`。
5. **规划先审、P0/P1 必证生产触发链、按需代码审、安全合入**：复杂或多步任务先跑规划 `review`；送审一律明确要求（且 `agent-broker` 自动注入）——提任何 `P0`/`P1` 前必须先证明在真实生产条件下具体如何触发，拿不出可触发链条的假问题一律拒收；`implement`/`test` 通过后默认直接 `worktree_action(action="apply", require_review_match=False)`（或 `discard`）；核心生产代码或用户明确要求时先跑绑定 `source_task_id` 的 `review`，待 `review_verdict == "approved"` 后以 `require_review_match=True` 合入。
6. **直接派活、不操心额度**：选对 `role` 直接调用 `create_task`，不要派前预查 `engine_status` 或自行限流；仅在实际返回 `quota_blocked` / `auth_error` 时再查 `engine_status(refresh=True)` 如实汇报。禁在 prompt 粘贴明文密钥，禁在 `AGENT_BROKER_WORKER=1` 下嵌套调用。

更精简的英文提示词卡片见 [PLANNER_GUIDE.md](./PLANNER_GUIDE.md)。

### 3. 安装、配置与 MCP 注册

- macOS / Linux，**Python 3.12+**、[`uv`](https://docs.astral.sh/uv/)、`git`
- 安装并登录任意一个或多个 CLI：`claude`（同时承接 GLM / Kimi / DeepSeek / 百炼 / 火山 / 通用兼容隔离实例）、`agy`、`codex`、`mcode`（MiniMax 官方 CLI）
- 配置文件（`0600`，保存即热加载）：`~/.config/agent-broker/config.yaml`（独立配套文件：`review_policy.yaml`、`tier_schedule.yaml`、`account_schedule.yaml`、`planner_policy.yaml`、`subscriptions.yaml`）
- 运行数据 / SQLite / worktrees / 日志：`~/.local/state/agent-broker/`

```bash
git clone https://github.com/ziwei-yang/MCP.git ~/Proj/mcp && cd ~/Proj/mcp && uv sync
ln -sf "$PWD/.venv/bin/agent-broker" ~/.local/bin/agent-broker
ln -sf "$PWD/.venv/bin/agent-broker-mcp" ~/.local/bin/agent-broker-mcp
ln -sf "$PWD/scripts/tmux-ai-usage" ~/.local/bin/tmux-ai-usage
agent-broker init-config && agent-broker status --refresh
```

**在主对话中注册 MCP Server：**
- **Claude Code**：`claude mcp add -s user agent-broker -- ~/.local/bin/agent-broker-mcp`
- **Antigravity**（`agy`）：在 `~/.gemini/config/mcp_config.json` 中注册 `"agent-broker": { "command": "/你的HOME目录/.local/bin/agent-broker-mcp" }`
- （可选）**拦截客户端自带的子代理工具**：挂载 `hooks/claude_block_native_agent.sh` 或 `hooks/agy_block_native_subagent.sh`（macOS 请写成 `bash /路径/hooks/xxx.sh`；调试期可用 `AGENT_BROKER_ALLOW_NATIVE_SUBAGENT=1` 临时放行）。
- （可选）**按动作触发的规则字典 hook**（`src/agent_broker/principle_hook.py`）：对任何自带 `rules/rule_dictionary.md` 的仓库自动生效（无字典的仓库全程静默），支持 `agy-pre-tool` / `agy-stop` / `claude-pre-tool` / `claude-stop` / `claude-compact`；运行模式由 `~/.cache/agent-broker-hooks/rule_dict_mode` 控制（`legacy` 关闭 | `observe` 仅脱敏记录到 `observe.jsonl` | `enforce` 首次动作退回提醒 + 改后结束前自查 + 危险命令硬拦），随时写 `legacy` 或设 `RULE_DICT_DISABLED=1` 立即退回。macOS 上务必通过 venv Mach-O Python 直接调用（`/路径/.venv/bin/python /路径/src/agent_broker/principle_hook.py <mode>`）。

### 4. 常用 CLI 命令

```bash
agent-broker status --refresh                         # 不耗 token 刷新并查看各家实时余量与停派状态
agent-broker watch                                    # 查看正在跑和最近的子代理
agent-broker tail <task_id> -f -p                     # 跟踪可读进度
agent-broker usage-report [--by month|week] [--json]  # 按月/周统计各服务配额与 token（查缩水）
agent-broker dashboard --window 30d --snapshot        # 生成离线 HTML 用量与双路效率对比看板
agent-broker plan-gate status                         # 查看/开关 apply 计划审核门禁
agent-broker plan-review status --plan <计划路径>     # 看一份计划两个部分的状态，只跑过两路的也查得到
agent-broker plan-review notice --id <通知 ID>        # 看一条通知的全文，只看不改
agent-broker plan-review object --finding <问题 ID> --reason-file <文件> --author-family <模型家族>          # 对第 1 部分的某条意见提异议并派复核
agent-broker plan-review object --rerun [--plan <计划路径>] --author-family <模型家族>                       # 重派没跑成的异议复核
agent-broker plan-review waive --finding <问题 ID> --author-family <模型家族> --quote "<使用者原话>"         # 放行第 1 部分的某一条意见
agent-broker plan-review continue --plan <计划路径> --part 1 --quote "<使用者原话>"                          # 第 1 部分到轮次上限后多审一轮
agent-broker plan-review decide --finding <问题 ID> --author-family <模型家族> [--quote "<使用者原话>"]      # 登记使用者对异议的决定
agent-broker plan-exam approve --worker <worker 或家族> --quote "<使用者原话>"                              # 按使用者原话登记能用的审核模型
agent-broker plan-exam revoke --worker <worker 或家族>                                                       # 把模型移出能用名单
agent-broker plan-exam status                         # 看能用名单、程序题结果和还缺什么
agent-broker cancel <task_id>                         # 中止任务并清理进程组
agent-broker apply <task_id> --no-review-check        # 合入 worktree 补丁（或 discard 丢弃）
agent-broker resolve-conflict <task_id> --resolution applied
agent-broker clear-cooldown                           # 清除 429 冷却与临时封禁
agent-broker gc                                       # 清理过期日志与已结束 worktree
```

### 5. tmux 实时多行状态栏

- 无子代理时占 2 行（AI 额度行 + 原底部状态栏）；有子代理时顶部自动扩 1～3 行（纯读缓存 ~2ms）。
- **子代理显示**：`1/6  23m GLM:5.4:高:作业 [T4 4/6] W1:採樣層 Issue 030`（按当前活跃终端宽度和最长子代理宽度自动 1～4 列左对齐，宽屏 4～6 个只占 1～2 行；点击子代理行手动翻页）。
- **三色余量进度条**：从左到右依次为**同色深一档（保留区：AGY-G / Claude 主对话预留，Codex 整段审核保留，MiniMax / GLM 15% 审核保留）｜同色浅一档（普通子代理可用余量）｜浅灰（已用完）**；剩余额度降到预留线内时浅色可用区消失、只剩深色预留与浅灰（含只看项 `Fable`；MiniMax 只显示 7d，省略无硬锁的 5h），按终端宽度自动切换宽/窄版。

在 `~/.tmux.conf` 中加入：
```tmux
set -g status 2
set -g status-interval 1
set -g @ai_quota_format '#[align=left]#{?#{e|<:#{client_width},#{?#{@ai_wide_width},#{@ai_wide_width},97}},#(bash ~/.local/bin/tmux-ai-usage narrow),#(bash ~/.local/bin/tmux-ai-usage wide)}'
set -g @ai_bottom_format '#[align=left]#{T:status-left}#[align=centre]#{W:#{T:window-status-format},#{T:window-status-current-format}}#[align=right]#{T:status-right}'
set -g status-format[0] '#[align=left]#{?#{e|<:#{client_width},#{?#{@ai_wide_width},#{@ai_wide_width},97}},#(bash ~/.local/bin/tmux-ai-usage narrow),#(bash ~/.local/bin/tmux-ai-usage wide)}'
set -g status-format[1] '#[align=left]#{T:status-left}#[align=centre]#{W:#{T:window-status-format},#{T:window-status-current-format}}#[align=right]#{T:status-right}'
bind-key -T root MouseDown1Status if-shell -F '#{==:#{mouse_status_range},ai_sub}' "run-shell -b 'bash ~/.local/bin/tmux-ai-usage subagent-next'" "switch-client -t ="
```

> **macOS 内核泄漏注意**：macOS（15.7.7 等）直接 shebang 执行脚本会在内核 `data.kalloc.1024` 每次泄漏 1 KB；所有 `#()` 必须经解释器调用（`#(bash ~/.local/bin/tmux-ai-usage ...)`），`tmux-ai-usage` 内部已同样处理。查看当前占用：`zprint | grep data.kalloc.1024`。手动刷新缓存：`bash ~/.local/bin/tmux-ai-usage --refresh wide`。

### 6. 多账号扩展、零代码接新模型与开发测试

- **免重启热重载**：`agent-broker-mcp` 外层保持常驻薄壳，每次调用自动通过无锁子进程执行 `_mcp_backend`，修改代码或新增驱动后旧对话直接热生效（仅修改 MCP 工具参数签名时才需重连）。
- **零代码接入任意 Anthropic 兼容模型**：已内置 `deepseek`、`bailian`（阿里云百炼）、`volcengine`（火山方舟）预设和通用 `anthropic_compat` 驱动；在 `config.yaml` 中配 `auth_isolation.mode: "isolated"`、凭据目录（放 `0600` 的 `api_key`）及可选 `COMPAT_BASE_URL` / `COMPAT_BALANCE_URL`（如 `DEEPSEEK_BALANCE_URL: "https://api.deepseek.com/user/balance"`）/ `CLAUDE_CODE_AUTO_COMPACT_WINDOW`，运行 `agent-broker status --refresh` 即可上线，无需写 Python 代码。
- 详细设计与接口文档：[REQUIREMENTS.md](./REQUIREMENTS.md) · [STAGE0_CONTRACT.md](./STAGE0_CONTRACT.md) · [PLANNER_GUIDE.md](./PLANNER_GUIDE.md)
- 运行全套测试：`uv run pytest -q`
