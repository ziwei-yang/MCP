# agent-broker — 多引擎 × 多账号 Subagent 调度器 (MCP)

> **三段式阅读**：最前面是 **[TL;DR 速览](#tldr30-秒看懂)**（30 秒看完）｜中间是 **[规则与公式](#规则与公式)**（只看角色定义、路由规则和计算公式）｜最后面是 **[给 AI 看的接入与运维手册](#给-ai-看的接入协议安装与运维)**（MCP 协议、安装注册、CLI 与 tmux 配置）。写计划、送审计划的办法单独放在 **[计划审核怎么走](#计划审核怎么走)** 一节。

> **写计划第 1 部分，先记住这五条**
> 1. 第 1 部分只给人看。
> 2. 只有一页：原则快照之前不超过 3000 字。只数汉字、英文字母、数字，标点、空格、表格符号都不数；原则快照不算在内。
> 3. 不带技术细节：程序直接退回带行号的文件位置、代码、命令、正则（单独的文件名、不带行号的路径、名字本身不算）；其余由反方照规则判。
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
| `review`（兼容 `plan_review` / `code_review`） | 只读 | `review` | **双路**：由 `agent-broker` 按当前时段与可用余量自动选定两个不同模型（审计划第 1 部分走多路正反审核） | **双路**：由 `agent-broker` 按当前时段与可用余量自动选定两个不同模型（审计划第 1 部分走多路正反审核） |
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

计划分两部分送审：第 1 部分写目的、方向、逻辑步骤（每个逻辑步骤写明输入和输出），第 2 部分写执行技术细节，整份还是按步拆成一步一份独立细节文件由主会话自己估、不问使用者；拆步时各步细节同时送审，哪一步通过就直接做并合入，不等别的步骤（已整份通过的照旧有效）。**审第 1 部分走多路正反审核，审第 2 部分和代码评审一直是两路。** 所有计划都一样，不分新计划、老计划。

### 1. 哪一段审核跑几路

| 审什么 | 跑几路 | 怎样算通过 | 审到几轮停 |
| :--- | :--- | :--- | :--- |
| 计划第 1 部分 | 多路正反审核：2 个或更多模型家族可用时，正向两路（各用不同家族）查逻辑和真 bug、反方一路（可与正向共用，有第三个家族优先用第三个）照规则查有没有违反；只有 1 个模型家族可用时，正向只跑一路 + 反方一路（两路用同一模型，不拿同一模型跑两路正向）。反方不能缺、正向至少一路（规则第 477 条） | 必跑的路都有效（反方有效、正向一路或两路有效）、正向各路合计没有 `P0` 和 `P1`、没有必须改的意见挡着 | 程序数：第 3 轮起看收敛趋势——这一轮没通过的条数比上一轮少就接着审（不用找使用者），没有变少（持平或变多）就停下找使用者（记 `needs_user`，停审通知附各轮条数与每轮 `P0`/`P1`/`P2`、必须改的违反分项） |
| 计划第 2 部分（整份或单步） | 两路，用两个不同的模型；只剩一个模型时降为一路并提示（规则第 291 条）；拆不拆由主会话自估不问使用者，拆步各步同时送审 | 两路合计没有 `P0` 和 `P1`，三条必答项里 `同类问题`、`根源消灭` 没有答「没有」的、且 `多做` 答「没有」；拆步时哪步通过直接做并合入、不等别的步骤 | 程序不判断、不拦。每一轮都在收敛、看得出趋势就接着审，不找使用者；不收敛或看不出趋势才停下找使用者（见第 4 小节） |
| 代码评审 | 两路，同上 | 两路合计没有 `P0` 和 `P1` | 主对话数：常规 3 轮、大规模 6 轮，到了还没收敛就停下找使用者 |

规则写在 `01_shared_headers/rules/`，有效条数、反方要查的条数和下一个新编号都以规则仓当前主分支里的为准（规则改过以后照样以规则仓为准）。

送审时都要说明审的是哪份计划的哪一部分，写法只有两种，任选一种：调 `create_task` 时成对传 `plan_path` 和 `plan_part`；或者在任务说明里各占一行写 `计划路径：<计划路径>` 和 `审核部分：1`（审第 2 部分写 `审核部分：2`）。审单步细节文件时，路径直接填该步细节文件、审核部分填 `2`，不用另附主计划路径。两样都没写，审核照常跑，但不算这份计划的计划审核。

### 2. 先看多路正反审核打开了没有

多路正反审核上线时由使用者点头打开一次。没打开之前，第 1 部分也先按两路审。任何人、任何时候都可以敲：

```bash
agent-broker plan-gate status
```

会看到一段 JSON。只看两栏：`enabled`（合入代码前查不查计划审核的总开关）和 `scheme`（多路正反审核打开没有：`triple` 是打开了，`legacy` 是没打开）。

| `enabled` | `scheme` | 审第 1 部分 | 送审第 2 部分 | 合入代码 |
| :--- | :--- | :--- | :--- | :--- |
| `true` | `triple` | 程序先查，查过了再走多路正反审核 | 第 1 部分没审过、没通过、或者查得出审过之后改过，就不收（启用前已经在做的旧计划照旧放行，见第 5 小节） | 两部分都查（启用前已经在做的旧计划照旧放行） |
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

- 原则快照标题必须有，而且只能有一个；第 1 部分的正文都写在它前面；逻辑步骤各写明输入和输出。
- `<!-- plan-part1-end -->` 单独占一行，必须有，而且只能有一行，放在快照末尾。
- 状态行（标题下面那一行「状态：…。」）只写进度，照固定格式写时，改它不算改了计划内容，不用重审。
- 第 2 部分按逻辑步骤拆成一步一份独立细节文件时（建议放 `<主计划同目录>/<主计划文件名去后缀>_steps/<步骤名>.md`），在正文里（代码块外、正文结束标记之前）各独占一行写两行文件头认归属，末尾照旧单独一行写 `<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->`：

```text
主计划：<相对本仓根目录的主计划路径>
逻辑步骤：<主计划第 1 部分逻辑步骤里的步骤编号>
```

  两行都没有按整份计划处理；主计划路径只认相对本仓根目录一种写法。单步头认不出、主计划路径无效、在主计划第 1 部分逻辑步骤里找不到唯一对应步骤，或把单步文件送审第 1 部分，程序直接退回并说明正确写法。

逐条的写法和状态行能用哪些短句，见 [PLANNER_GUIDE.md](./PLANNER_GUIDE.md)。

#### 3.2 送审前先自己查一遍

写计划的人或 AI，在送审第 1 部分之前敲：

```bash
agent-broker plan-count <计划文件>    # 只数字数
agent-broker plan-check <计划文件>    # 字数、固定写法、带行号的文件位置、代码、命令、正则一起查
```

会看到两行：第一行是 JSON，第二行是一句中文结论，比如「原则快照之前 2987 字（上限 3000），没有超过一页。」或者以「退回：」开头、写明原因的一句。退出码 0 是合格，1 是退回，2 是文件读不了。退回了就照结论改，改到合格再送审。这两个命令只读文件，子代理环境里也能敲；审核方用的是同一个计数器。

#### 3.3 送审以后会怎样

主对话照常用 `create_task` 建一个 `review` 任务并在后台跑，结果用 `get_result` 看。

1. **程序先查第 1 部分**：字数、固定写法、有没有带行号的文件位置、代码（代码块、多词 SQL、含真实细节的反引号行内代码）、命令或正则（单独的文件名、不带行号的路径、名字本身不算），每一轮都查。没过就退回，这一轮不派任何模型、不占轮次，结论里列出每一处命中的行、词、原因和两条出路：一是照着改掉；二是请使用者给原话放行这一处（见 3.4）。计划文件不是有效的 UTF-8、文件读不出来、续审时固定行写错的，同样当场退回并写明原因。
2. **多路正反审核**：正向找逻辑问题（`P0`、`P1`），反方逐条对着规则查有没有违反。哪些模型参加审核、用哪个、有没有可用，全由 `agent-broker` 照平常办法选定（不含 Fable），按模型家族（`canonical_model_family`）算：只有 1 个模型家族可用时，正向只跑一路（`forward1`）+ 反方一路（两路用同一模型，不拿同一模型跑两路正向）；有 2 个或更多模型家族可用时，正向两路（`forward1`、`forward2`）各用一个不同家族、反方一路可与正向共用（有第三个家族时优先用第三个）。审核模型第一次回答有漏答、引句对不上或格式不合要求时，程序会续同一个会话让它只补答缺漏的那几条（每批最多补答 2 次），补答用完还不行才换别的模型重跑这一路（不占轮次）。一路缺席或作废只重跑它：反方重跑不成、正向一路都没有、没有可用模型（带出 `agent-broker` 选路报错原因），或规则库读不出来、只读到一部分、没有要反方查的规则时，状态停在 `lanes_incomplete` 并留一条通知写明原因，不算通过也不占轮次；正向重跑不成、还剩一路的照常判。
3. **判定**：必跑的路都有效（反方有效、正向一路或两路有效）、正向各路合计没有 `P0` 和 `P1`、没有必须改的意见挡着，这一部分才算通过。结果里有这一轮的状态、一句中文说明（`status_zh`）、要转告使用者的话（`user_notice`，本轮正向只跑了一路时会注明）、还没处理的问题清单（`open_findings`）、第几轮（`round_no`）。每种状态接下来怎么办，见 [PLANNER_GUIDE.md](./PLANNER_GUIDE.md) 的状态表。
4. **第 1 部分通过以后才能送第 2 部分**（启用前已经在做的旧计划除外，见第 5 小节）；两部分都通过，才能合入代码。
5. **实现问题不挡第 1 部分**：审核提到的「怎么实现」的问题只记下来，送审第 2 部分时由程序附给两路核对（见第 4 小节）。不用、也不准往第 1 部分里加细节来回应。

想看审到哪了，敲 `agent-broker plan-review status --plan <计划路径>`：会看到这份计划两个部分各自的状态、还没处理的问题和没定的异议；第 1 部分跑过多路正反审核的，还会列出每一路是在跑、有效、被换下、没跑成还是未派（单正向结案时未派的正向路标「未派（本轮正向只跑了一路）」），以及用的哪个模型。传入单步细节文件（`agent-broker plan-review status --plan <单步文件路径>`）时，会显示主计划第 1 部分状态以及这一步过没过（包括本步正文或主计划对应逻辑步骤审后有没有改过）；查主计划行为不变。只跑过两路的计划也查得到。不带 `--plan` 时列出所有正在跑的第 1 部分多路正反审核。某一轮标着「父进程已不在」的，不用等，直接重新送审。这个命令只看，不改任何东西。

程序留给使用者的通知，会由工具调用之后的自动提醒贴进主对话，一次放不下的留到下一次贴。单独一条就太长的会截断，末尾写明略去多少字和通知 ID；敲 `agent-broker plan-review notice --id <通知 ID>` 看全文，加 `--json` 输出 JSON。这个命令同样只看，不改任何东西。

#### 3.4 使用者要亲口说的四件事

下面四条命令都只管第 1 部分，由主对话敲（子代理环境里敲不了），但都必须附使用者的原话——AI 写「使用者已同意」「user approved」这类转述句或空内容会被拒收；使用者本人在任何渠道（主对话、提问框、终端等）说的话都认，可附可选的 `--source <出处>`（默认 `user_reply`）。

```bash
agent-broker plan-review waive      --finding <问题 ID> --quote "<使用者原话>" [--source "<出处>"]                                # 放行某一条意见
agent-broker plan-review continue   --plan <计划路径> --part 1 --quote "<使用者原话>" [--source "<出处>"]                         # 停下等使用者说继续后多审一轮，只管第 1 部分
agent-broker plan-review decide     --finding <问题 ID> --decision author|reviewer --quote "<使用者原话>" [--source "<出处>"] [--rule-gap]  # 登记使用者对一条异议的决定
agent-broker plan-review small-edit --plan <计划路径> --quote "<使用者原话>" [--source "<出处>"] [--json]                         # 第 1 部分过审后小改动附原话登记免重审
```

| 什么时候 | 敲哪条 | 程序怎么处理 | 会看到什么 |
| :--- | :--- | :--- | :--- |
| 使用者明确说过某一条意见不用改 | `plan-review waive` | 检查原话非空且非 AI 转述句，记下原话与出处，只把被点名的这一个问题 ID 标为放行并重算最新一轮 | 「放行了」；拒收时写明原因 |
| 审到收敛趋势没了停下，使用者说继续 | `plan-review continue` | 检查当前停在 `needs_user`、原话非空且非 AI 转述句，登记后多给一轮审核（不放行任何问题） | 「登记了」，之后重新送审 |
| 使用者对一条待他定的异议表了态 | `plan-review decide` | 必填 `--decision author`（作者对，不用改）或 `--decision reviewer`（审核对，要不要改照轻重表），无默认值；附使用者原话与可选出处，并重算最新一轮 | 「定了」；带 `--rule-gap` 时同时提醒另走规则库流程 |
| 第 1 部分过审后又改了，使用者明说不用重审 | `plan-review small-edit` | 不判改动大小、不设门槛；检查历史曾通过第 1 部分且当前未通过/有改（有在途或僵尸旧轮也可登记，旧轮晚结案不反盖）、非单步文件且有唯一 `<!-- plan-part1-end -->`、原话非空且非 AI 转述句，只写 `user_quotes` 登记当刻指纹（再改自动重新拦截） | 「登记了」；拒收退码 1 且不写库，参数/路径错退码 2 |

命令成功退出码是 0，拒收是 1，参数不对是 2，加 `--json` 输出 JSON。**使用者定的是哪一条就只算哪一条，不连带；要全部的，逐条带原话登记**：`decide` 和 `waive` 只改被点名的那一个问题 ID，不连带同轮别路、同句或以前各轮的任何行；下一轮审核方再报一律按新的一条照常计入、照常挡（要把使用者以前说过的话用到新一条上，由主会话带着原话对新的问题 ID 再登记一次）；对应的规则正文改了要重新确认。

带规则编号的意见，要核实规则正文才能放行、登记决定或提异议：规则库读不到、或者只读到一部分时一律不收，会写明原因，修好规则库再敲一次。规则库读得全、只是那一号规则已经作废的照常收，回执里写明「第 N 条已作废」；这样定下来的，本轮不会因此转成通过，要再送审一轮。

#### 3.5 不同意某条意见：提异议

只有审第 1 部分有这一步；审第 2 部分走两路，没有异议这一步，对第 2 部分的意见敲这些命令会被拒收。下面几条命令都由主对话敲（子代理环境里敲不了），加 `--json` 可输出 JSON。

```bash
agent-broker plan-review object --finding <问题 ID> --reason-file <文件>                                                                    # 对某条意见提异议，直接交使用者定
agent-broker plan-review decide --finding <问题 ID> --decision author|reviewer --quote "<使用者原话>" [--source "<出处>"] [--rule-gap]      # 登记使用者对异议的决定
```

- **什么时候提、怎么写理由**：作者认为某条意见判错了（不论是否必须改，包括 P2 与标了不必改的违反），写一份理由文件（第一行写一句概括理由，后面写详细理由），再由主对话敲 `plan-review object` 提交。`--finding` 和 `--reason-file` 可以各给几次一一对应，也可以几条共用一个理由文件。提交后直接记为「待使用者定」，生成交使用者定的询问通知；意见挡不挡通过仍照轻重表不变。
- **会看到什么**：每条会打印「异议已登记，现在是『待使用者定』」或「没有登记」及原因；全部登记退出码是 0，有没登记的是 1，参数不对是 2。
- **每条异议直接交使用者定**：主对话把每条的原判和作者理由转告使用者，只有两个结论——**作者对**（这一条不用改，登记时传 `--decision author`）或**审核对**（要不要改照轻重表，登记时传 `--decision reviewer`；对不必改的意见回执只写「审核对」），不设默认值。如果使用者同时看出规则没管到或没写清，登记时加上 `--rule-gap`（它只记下标记并提醒另走规则库流程，不改变这一条算谁对）。
- **接下来怎么办**：提异议不改这一轮的状态，不退轮次，也不拦接着送审；这一条没定之前仍然挡着通过，别的问题照改照送。

#### 3.6 轮次和收敛趋势

- 审第 1 部分的轮次由程序数。只有必跑的路都有效（反方有效、正向至少一路有效）、判为没通过的一轮才算一轮；程序退回、必跑的路没凑齐（`lanes_incomplete`）、没跑成的都不算。通过一次，轮次清零；通过以后又改再送审的，轮次重新算。
- 什么时候停：没有轮次上限，也不分常规／大规模，口径只有一条——**还在收敛就接着审，条数持平或变多才停**。第 1、2 轮没通过照常；第 3 轮起每一轮判完看「没通过的条数」（就是通知里已经在数的那个数，「还有必须改的问题没改（N 条）」那一类，同一条正向意见多处引文先归成一条再跨路去重；前面各轮用结算时的条数当基线，不跟着后来的放行和异议决定变；这一轮或上一轮算不出来都不停，照常记没通过、下一轮跳过它比）有没有比前面少：还在收敛就接着审，不用使用者说继续；只有条数持平或变多才停下。
- 停下的那一轮状态是 `needs_user`，通知里写明各轮没通过的条数以及每轮 `P0`、`P1`、`P2` 和必须改的违反各多少（规则第 469 条）。如果使用者放行或判了其中几条、重算后条数已经变少，状态会改回 `not_converged`，下次送审不再拦（停下后被入口退回的重复送审不算又送过审）；否则程序不再收第 1 部分的送审，主对话停下把情况告诉使用者，使用者说继续后用 `plan-review continue` 登记再送审，之后每一轮照同一条判。

### 4. 第 2 部分和代码评审：两路

- **怎么送**：用 `review` 角色，自动两路并行审，审核模型由 `agent-broker` 自动选定，两份报告一起回来；只剩一个模型时降为一路并提示（见 [规则与公式](#规则与公式) 第 1 小节）。提 `P0`、`P1` 之前必须证明真实生产条件下怎么触发。
- **整份或按步拆由主会话自估（不问使用者）、拆步各步同时送审、哪步通过先做哪步**：
  - 第 1 部分每个逻辑步骤写明输入和输出；第 2 部分写整份还是按步拆成一步一份独立细节文件（写清两行文件头 `主计划：`、`逻辑步骤：` 和末尾的正文结束标记）由主会话自己估，不问使用者；拆步时各步细节同时送审，哪一步通过就直接做并合入，不用等别的步骤。
  - 送审时直接传该步细节文件和 `plan_part=2`（或任务说明里写 `计划路径：<该步细节文件>`、`审核部分：2`），不用另附主计划路径。程序自动核对主计划第 1 部分是否通过（启用前已在做的旧主计划照旧放行）及对应步骤是否存在；两路只审本步细节，以主计划第 1 部分对应步骤和原则快照为准绳。
  - 审过的一步定住：只改本步细节只让本步失效；改主计划第 1 部分并凭 `plan-review small-edit` 登记（或重过第 1 部分）后，单步未改步骤定住放行、对应逻辑步骤原文被改的步骤仍报失效需重审，整份登记前已审第 2 部分因正文含第 1 部分仍需重审第 2 部分（送审、`apply`、`principle_hook`、`plan-review status` 口径一致）；审核期间改本步正文或主计划对应步骤，本轮不算收敛。
  - 一步通过就可直接派实现任务并合入：任务书 `计划路径：` 或合入 `plan_paths` 填该步细节文件，合入时只查主计划第 1 部分通过、本步细节已通过且正文未改、主计划对应步骤未改，不查其他步骤。无两行头的整份计划走原路径，已整份通过的记录照旧有效、不迁移不重审。新增功能默认不考虑兼容，除非使用者特别指定。
- **第 2 部分固定必查「有没有比使用者原话多做」**：审第 2 部分的任务书在现有两条必答项（`同类问题`、`根源消灭`）之外，固定多一条必答项 `多做`——对照计划原则快照里引的使用者原话，查第 2 部分和它描述的程序有没有比原话多做（多出来的门槛、清单、机制、例外、步骤）；比原话多出来的要报出来，算引入了第 1 部分没写的决定，必须改（不自行定级；「多做」指第 1 部分没写的决定，即改变已定的范围、对外行为或使用者要做的事，照第 1 部分写出来的实现细节不算；原则快照没引使用者原话时答 `没有`）。最终回复的 `PLAN_REVIEW_RESULT` 行多一个必填字段 `多做=<有|没有>`（示例：`PLAN_REVIEW_RESULT P0=0 P1=0 P2=1 同类问题=有 根源消灭=不适用 多做=没有`）；答 `有` 或漏答这一栏本轮不算收敛。审第 1 部分和代码评审不加这一栏；新旧版本同时在跑时，旧记录和升级前在途的旧版子任务没有这一栏照常兼容。
- **第 1 部分留下的实现问题怎么传过来**：审第 1 部分时记下的实现问题，程序在送审第 2 部分时自动拼进两路的任务书，不用手工抄。两路逐条核对：解决了的，写明第 2 部分哪一节解决的；没解决的，写清查了哪几节、在什么情况下一步步出问题、后果是什么，按后果报 `P0` 或 `P1`；写不出怎么一步步出问题的，只能报 `P2`。多路正反审核没打开时不附这份清单。
- **审第 2 部分审到几轮**：程序不判断、不拦，由主对话照规则第 51、307 条看趋势。每一轮都在收敛、看得出趋势就接着审，不找使用者（到了 3 轮、6 轮也一样）；不收敛或看不出趋势才停下找使用者。审出来要改第 1 部分的（目的、方向、逻辑步骤或原则快照），不管还在不在收敛，都停下回使用者。
- **代码评审审到几轮**：上限不变，常规 3 轮、大规模 6 轮，由主对话数，到了还没收敛就停下找使用者。

### 5. 已经在走的计划，打开多路正反审核那一刻怎么算

打开之后，所有计划的第 1 部分下一次送审都走多路正反审核；打开之前审过的结果照认；**打开之前已经在做的旧计划（尚未走过 `triple` 审第 1 部分的）照旧放行，不倒回去补审第 1 部分**。正在跑的那一轮照开跑时的办法跑完。

| 打开那一刻做到哪一步 | 之后会怎样 | 要做什么 |
| :--- | :--- | :--- |
| 两部分都审过通过，准备合入 | 结果照认，直接能合入 | 不用重审 |
| 第 1 部分通过了，第 2 部分在审 | 第 1 部分的结果照认，第 2 部分接着走两路 | 照常往下审 |
| 启用前已在做或已审第 2 部分，没审过第 1 部分（或旧第 1 部分未收敛） | 照旧放行：送审第 2 部分与合入都不拦，不倒回去补审第 1 部分 | 照常完成第 2 部分与合入；如果主动走 `triple` 重审第 1 部分，之后就按新流程管 |
| 启用后新建的计划 | 未通过第 1 部分前，不收第 2 部分送审，也不允许合入 | 先按 3.1 写法通过第 1 部分，再送第 2 部分 |

打开之前审过的计划，之后又改了第 1 部分，程序认不认得出来，看文件里有没有唯一一行 `<!-- plan-part1-end -->`：有唯一一行时审过的记录记下了当时内容，改了认得出来；没有的照样认作审过，自己改了第 1 部分要记得重新送审。

### 6. 考试（不再作常设关卡）

审核模型的考试已在启用前用已结案的真实问题考过一次，成绩按程度看、不设一票否决；之后不再定期自动再考（除非使用者要求）。哪些模型参加审核、用哪个、有没有可用，全由 `agent-broker` 照平常办法管（Fable 不参加自动审核）。程序检查那 20 份标准题已并入日常单元测试守着，不再卡启用；CLI 仅保留本地诊断与只读查看两条命令（子代理环境里敲不了）：

```bash
agent-broker plan-exam program [--rules-ref <规则仓的分支或提交>] [--state-dir <隔离目录>]   # 本地跑 20 份程序题（不起模型，不拦启用）
agent-broker plan-exam status  [--state-dir <目录>]                                          # 只读查看程序题记录与历史考试成绩
```

- **`plan-exam program`**：本地跑程序检查那 20 份题（不调模型，不拦启用）。会看到一行 JSON 和一句「程序题 N 份，全过。」，没过的会列出题号；退出码 0 是全过。可选传 `--rules-ref`（及 `--rules-repo`）同时核验对应规则仓提交可读。
- **`plan-exam status`**：只读汇总程序题结果与库里已有的历史考试成绩（仅供参考，不影响模型能不能用，也不影响启用）。

### 7. 启用多路正反审核和整套退回

每一步都由主对话执行，每一步都要使用者点头。

**启用**，按这个顺序：

1. 合入 `mcp` 代码，多路正反审核先不打开。敲 `agent-broker plan-gate status`，`scheme` 一栏是 `legacy`；照现有的两路审一份计划，行为和以前一样。代码必须先于规则库上线。
2. 规则库上线：条文带编号，检查表由使用者定稿（表的第一行是「状态：使用者已定」）。规则正文写的就是「第 1 部分多路正反审核，第 2 部分和代码评审两路」，所以开始这一步之前先拿到使用者对第 3 步的同意，第 2 到第 3 步连着做完，中间不留空档。
3. 打开：敲 `agent-broker plan-gate enable --scheme triple`（目标仓自己没有规则字典时，加 `--shared-dict <共享字典路径>`）；总开关已经开着时，也可以敲 `agent-broker plan-gate set-scheme --scheme triple`。
   - **先检查两项**：只要一条命令执行完会变成「总开关开着且 `scheme` 是 `triple`」，程序就会查两项——**规则库完整可读**、**检查表已定稿**（不再卡考试成绩，也不再查模型名单；有没有模型可用由 `agent-broker` 照平常办法选路与报错）。包括关掉总开关后库里仍记着 `triple` 再敲 `plan-gate enable`，以及开着时敲 `plan-gate enable --shared-dict <共享字典路径>` 更换规则字典。条件不满足就报「还不能开」并列出缺哪一条，不会改动设置。总开关关着时敲 `agent-broker plan-gate set-scheme --scheme triple` 只记下来、不检查也不生效，以后敲 `plan-gate enable` 时再查。
   - **重复执行不覆盖初次启用时间**：在 `scheme` 已经是 `triple` 时重复执行 `plan-gate enable --scheme triple`（或 `set-scheme --scheme triple`），保留原先记下的启用时间点，确保启用前已在途的旧计划照旧放行、启用后新建的计划照常受门禁约束（若先切回 `legacy` 再重新打开 `triple`，启用时间会更新为再次打开的时刻）。
4. 盯着第一份计划走完：第 1 部分多路正反审核、第 2 部分两路并且收到第 1 部分的实现问题清单、合入，都正常。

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
   - 只读：`explore`（调研/取证）、`review`（自动双路并行审核，审核模型由 `agent-broker` 自动选定；兼容 `plan_review` / `code_review`；多路正反审核打开以后，审计划第 1 部分自动走多路正反审核）。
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
agent-broker plan-review object --finding <问题 ID> --reason-file <文件>                                                    # 对第 1 部分的某条意见提异议（直接交使用者定）
agent-broker plan-review waive --finding <问题 ID> --quote "<使用者原话>" [--source "<出处>"]                               # 放行第 1 部分的某一条意见
agent-broker plan-review continue --plan <计划路径> --part 1 --quote "<使用者原话>" [--source "<出处>"]                     # 第 1 部分停下等使用者说继续后多审一轮
agent-broker plan-review decide --finding <问题 ID> --decision author|reviewer --quote "<使用者原话>" [--source "<出处>"] [--rule-gap]  # 登记使用者对异议的决定
agent-broker plan-review small-edit --plan <计划路径> --quote "<使用者原话>" [--source "<出处>"]                                # 第 1 部分过审后小改动附原话登记免重审
agent-broker plan-exam program [--rules-ref <规则仓分支或提交>] [--state-dir <隔离目录>]                                    # 本地跑 20 份程序题（不起模型，不拦启用）
agent-broker plan-exam status [--state-dir <目录>]                                                                          # 只读查看程序题结果与历史考试成绩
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
