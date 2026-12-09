# agent-broker — 多引擎 × 多账号 Subagent 负载均衡调度器 (MCP)

> **三段式阅读**：最前面是 **[TL;DR 速览](#tldr30-秒看懂)**（人 30 秒看完）｜中间是 **[详细规则与安装](#详细说明)**（需要调配置/查公式时看）｜最后面是 **[给 AI 看的接入协议](#给-ai-看的planner--agent-接入与调度协议)**（直接贴进 `CLAUDE.md` / `GEMINI.md`）。

---

## TL;DR（30 秒看懂）

**这是什么？**  
一个本地运行的 MCP + CLI 中间件：把**主对话（Planner）**和**干活的子代理（Subagent）**解耦，支持同时挂载 **AGY（Neon / Opus）**、**Claude Code**、**Codex**、**MiniMax（`mcode`）**、**Kimi** 多引擎多账号，按云端 0-token 实时余量自动派活、写代码走独立 `git worktree`、跑完自动唤醒主脑。

**现在怎么派活？**
- **夜间离峰（HKT `23:00–09:00`）**：`mcode` 享 50% 折扣 → 所有角色优先走 **MiniMax**；双路审核自动用 **MiniMax + 另一不同模型**（Codex 优先，次选 AGY-Opus / Neon / Opus）。
- **白天高峰（HKT `09:00–23:00`）**：`explore` / `implement` / `test` 优先走主力池（AGY / Claude），全没额度依次回退 Codex → MiniMax；**MiniMax 白天专职参与双路审核（Codex + MiniMax）**。
- **额度护栏**：只给跑主对话的 **`AGY-G`（Neon）** 和 **`Claude`（Opus + Fable）** 留动态预留；不跑主对话的 `AGY-3P`、`Codex`、`MiniMax` 全部用满 **100%**。
- **防上下文滚雪球**：写入型子代理自动注入步末交棒提示，回合结束给出 `continue_same_task` / `start_new_task` 建议。
- **状态栏 + 防缩水账本**：tmux 顶部按当前活跃终端宽度自动 1～4 列左对齐展示子代理（含 `[T4 4/6]` 步骤高亮），下方展示各家余量条；每次刷新自动把各服务 `%` 变化和 token 落 SQLite，随时按月核查有没有偷偷缩水。

**最常用的 4 条命令：**
```bash
agent-broker status --refresh           # 0-token 刷新并看所有引擎实时余量
agent-broker watch                      # 看正在跑和最近的子代理
agent-broker usage-report               # 按月对比各服务 7d% 消耗、每 1% token 与周总容量
agent-broker tail <task_id> -f -p       # 实时跟踪某个子代理人类可读进度
```

**三步上手：**
```bash
git clone https://github.com/ziwei-yang/MCP.git ~/Proj/mcp && cd ~/Proj/mcp && uv sync
ln -sf "$PWD/.venv/bin/agent-broker" ~/.local/bin/agent-broker
ln -sf "$PWD/.venv/bin/agent-broker-mcp" ~/.local/bin/agent-broker-mcp
ln -sf "$PWD/scripts/tmux-ai-usage" ~/.local/bin/tmux-ai-usage
agent-broker init-config && agent-broker status --refresh
```

---

## 详细说明

```mermaid
flowchart LR
    U["用户"] --> P["主脑 Planner<br/>(Claude Code / Antigravity / Codex)"]
    P -- "1. MCP create_task (含 step/caller)" --> M["agent-broker-mcp<br/>(控制面 / SQLite + quota_history)"]
    P -- "2. 后台执行 agent-broker run" --> R["实时额度 & 分时段路由器<br/>(0-token 探测 + HKT 23:00-09:00 离峰优先)"]
    R --> W1["AGY / Gemini<br/>(gemini / 3p 桶)"]
    R --> W2["Claude Code<br/>(acc01 / acc02...)"]
    R --> W3["Codex<br/>(acc01 / acc02...)"]
    R --> W4["MiniMax (mcode) / Kimi<br/>(离峰 0.5x 优先 / 双路审核)"]
    W1 & W2 & W3 & W4 -- "只读调研 / 双路并行审核 / 独立 Git Worktree 写入" --> A["结构化结果 + session_context + patch.diff"]
    A -- "3. 自动唤醒主脑 -> get_result / worktree_action(apply)" --> P
```

### 一、子代理分派与负载均衡规则

#### 1. 角色、路由池与分时段策略

每个 tier 支持可选的 `active_hours: "HH:MM-HH:MM"` 与 `active_tz`（默认 `Asia/Hong_Kong`，半开区间 `[start, end)`，支持跨午夜如 `23:00-09:00`；推荐写在伴生文件 `~/.config/agent-broker/tier_schedule.yaml` 按 tier 名叠加，热加载且不影响已启动的旧版 MCP 进程）。

| 角色（`role`） | 写入模式 | 路由池 | 离峰 `23:00–09:00 HKT` | 白天 `09:00–23:00 HKT` |
| :--- | :--- | :--- | :--- | :--- |
| `explore` | 只读 | `large_context` | `minimax` → `primary` → `codex` | `primary`（Neon / AGY-Opus / Claude-Opus）→ `codex` → `minimax` |
| `implement` / `test` | 独立 `git worktree` | `execution` | `minimax` → `primary` → `codex` | `primary`（Neon / AGY-Opus / Claude-Opus / Kimi）→ `codex` → `minimax` |
| `review`（兼容 `plan_review` / `code_review`） | 只读 | `review` | **双路**：`minimax` + 另一不同模型（`codex` 优先，其次 Opus / Neon） | **双路**：`codex` + `minimax`（缺位回退 Opus / Neon） |

- **双路降级**：`review` 仅剩 1 个可用模型时自动降级单路并显式提醒；1 成 1 败时保留成功报告并告警失败路。
- **硬禁模型与只读展示桶**：`fable` 在代码层硬禁，绝不进子代理池；Claude 的 `Fable` 周用量仅作为只读胶囊展示在 tmux 状态栏。
- **临时指定引擎**：`create_task(..., worker="minimax_acc01")` 或 `agent-broker run <id> <turn> --worker codex` 可临时覆盖默认路由（仍受只读、额度与安全护栏保护）。

#### 2. 池内负载均衡打分（`%/h`）

同一 tier 内多个可用 worker 按**扣除预留后的可支配小时余量**竞争：

```text
hours_left = max((resets_at - now) / 3600, 1.0)               # 缺 resets_at 按 168h
penalty    = (inflight + unreconciled_ended + 1) * 5%         # 并行在途均衡扣分
base_rate  = max(0, threshold_7d - (used_7d + penalty)) / hours_left
atten_5h   = min(1.0, max(0, threshold_5h - (used_5h + penalty)) / 30%)   # 无 5h 窗恒为 1.0
score      = base_rate * atten_5h * worker.weight
```

- 距离重置越近、可支配余量越足的桶得分越高；并行多任务靠在途扣分自然分散；平分按 LRU（最久未派发）→ `worker_id` 字典序破平。
- `opus_acc01`（Claude）默认 `weight = 0.5`，其余 `1.0`。

#### 3. 硬熔断线与主对话动态预留

除打分扣 `5%` 外，硬熔断按同桶当前在跑数做实测预扣 `used_pct + inflight * inflight_hold_pct >= threshold`（`AGY-G`: `5h 2% / 7d 1%`，`AGY-3P`: `5h 10% / 7d 15%`，`Claude`: `7d 1%`，`Codex`: `5h 3% / 7d 1%`），并发越多越临近红线自动收窄；`is_planner_shared: true` 账号拿不到有效快照时 fail-closed 不盲派。

| 账号 / 桶 | `weight` | `5h` 硬熔断线 | `7d` 硬熔断线 | 说明 |
| :--- | :---: | :--- | :--- | :--- |
| **AGY Gemini**（`agy_acc01:gemini`，主对话共享） | `1.0` | `100% - min(10%, 2%/时)` | `100% - min(30%, 15%/天 + 1%/时)` | 剩 `>=48h` 留 30%，最后 48h 逐步释放至 0% |
| **Claude**（`claude_acc01:default`，主对话共享） | `0.5` | 无 `5h` 窗 | `100% - min(50%, max(reserve_fable, min(15%, 1%/时)))` | `reserve_fable = 50% * (1 - used_fable/100)`，锁住 Fable 剩余份额 + 主对话 15% 兜底 |
| **AGY 3P**（`agy_acc01:3p`） | `1.0` | `>= 100%` | `>= 100%` | 不跑主对话，用满 100% |
| **Codex**（`codex_acc01:default`） | `1.0` | `>= 100%` | `>= 100%` | 不跑主对话，用满或真实 429 才冷却 |
| **MiniMax**（`minimax_acc01:default`，`mcode`） | `1.0` | `>= 100%`（无硬锁） | `>= 100%` | 不跑主对话，用满 100%；HKT `23:00–09:00` 享 0.5x 折扣 |

#### 4. Codex `execution` 池温和顶班（可选 `spillover`）

可在 `pools.execution.spillover` 开启：当 `primary` 最高小时余量 `< 0.55%/h` **且** Codex 剩 `>= 20%`、距重置 `<= 36h` 时，临时以 `max_inflight: 1`、`score_weight: 0.25` 温和补位，避免临期浪费。

#### 5. 粘性续轮、降级与 429 重试

- **`reply_task` 粘性绑定**：同任务后续轮次固定回原 worker / 原账号 / 原 CLI 会话，不跨引擎切换。
- **错误分级**：`config_error` / `safety_violation` 绝不降级；`auth_error` 默认不静默降级；`quota_blocked` / `cooldown` 顺延下一 tier；首轮执行遇 429 且 worktree 仍干净时自动冷却原桶并原子切换备选重试。
- **上下文交棒与安全隔离**：子代理内注入 `AGENT_BROKER_WORKER=1`（0 MCP 工具禁套娃）、自动提取目标仓 `AGENTS.md`/`rules/` 原则 TL;DR；`implement`/`test` 步末自评交棒，`summary.session_context.next_step_recommendation` 按 `min(180k, 50% window)` 给换新建议；>8MB 日志头尾分段读取防截断。

---

### 二、安装、接入与日常运维

#### 1. 环境要求与安装
- macOS / Linux，**Python 3.12+**、[`uv`](https://docs.astral.sh/uv/)、`git`
- 安装并登录任意一个或多个 CLI：`claude`、`agy`、`codex`、`mcode`（MiniMax 官方 CLI，亦兼容 `claude` 协议端点）、Kimi Code（隔离 `KIMI_CONFIG_DIR`）
- 配置文件（`0600`，支持热加载）：`~/.config/agent-broker/config.yaml`（伴生策略：`review_policy.yaml`、`tier_schedule.yaml`）
- 运行数据 / SQLite / worktrees / 日志：`~/.local/state/agent-broker/`

#### 2. 在主脑注册 MCP Server
- **Claude Code**：`claude mcp add -s user agent-broker -- ~/.local/bin/agent-broker-mcp`
- **Antigravity (`agy`)**：在 `~/.gemini/config/mcp_config.json` 中注册 `"agent-broker": { "command": "/你的HOME目录/.local/bin/agent-broker-mcp" }`
- **（可选）拦截原生子代理 Hook**：`hooks/claude_block_native_agent.sh`、`hooks/agy_block_native_subagent.sh`（macOS 请写成 `bash /路径/hooks/xxx.sh`；调试期可用 `AGENT_BROKER_ALLOW_NATIVE_SUBAGENT=1` 临时放行）。

#### 3. 常用 CLI 命令
```bash
agent-broker status --refresh                         # 0-token 刷新并看实时额度
agent-broker watch                                    # 实时子代理看板
agent-broker tail <task_id> -f -p                     # 跟踪人类可读进度
agent-broker usage-report [--by month|week] [--json]  # 长期配额与 token 账本（防缩水核查）
agent-broker cancel <task_id>                         # 中止任务并清理进程组
agent-broker apply <task_id> --no-review-check        # 合入 worktree 补丁（或 discard 丢弃）
agent-broker resolve-conflict <task_id> --resolution applied
agent-broker clear-cooldown                           # 清除 429 冷却 / 粘性封禁
agent-broker gc                                       # 清理过期日志与已结束 worktree
```

#### 4. tmux 实时多行网格状态栏

- 无子代理时占 2 行（AI 额度条 + 底部原状态栏）；有子代理时顶部动态扩 1～3 行（纯缓存读取 ~2ms）。
- **子代理格式**：`1/4  23m MNMX:M4:高:作业 [T4 4/6] W1:採樣層 Issue 030`（按最近活跃终端宽度与当前最长子代理宽度自动 1～4 列左对齐，宽屏 4 个只占 1～2 行；点击子代理行手动翻页）。
- **配额胶囊**：双层余量进度条（含只读 `Fable`；MiniMax 仅显示 7d 省略无硬锁的 5h），按终端宽度自动切换宽/窄版。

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

#### 5. 多账号扩展与开发测试
- 新增隔离账号：在 `config.yaml` 的 `accounts:` 下配置 `auth_isolation.mode: "isolated"` + 独立 `env` 凭据目录，再添加到 `workers:` 与 `pools.*.tiers`，保存后 `agent-broker status --refresh` 热加载即可。
- 详细契约与协议文档：[REQUIREMENTS.md](./REQUIREMENTS.md) · [STAGE0_CONTRACT.md](./STAGE0_CONTRACT.md) · [PLANNER_GUIDE.md](./PLANNER_GUIDE.md)
- 运行全部测试：`uv run pytest -q`

---

## 给 AI 看的：Planner / Agent 接入与调度协议

> **致接入本 MCP Server 的主脑 AI（Claude Code / Antigravity / Codex 等）**：请直接将本节纳入全局 System Rule（`~/.claude/CLAUDE.md` / `~/.gemini/config/GEMINI.md`）。

### 1. MCP 工具清单（`agent-broker`）

| 工具名 | 作用 | 关键参数 |
| :--- | :--- | :--- |
| `create_task` | 创建子代理任务，返回 `task_id`、`turn_id` 与运行命令 | `role`, `prompt`, `workdir`, `title`, `caller`(主题), `step`(步骤如 `T4 4/6`), `worker`(可选指定引擎), `source_task_id`(绑定评审) |
| `reply_task` | 向已完成/失败/取消的任务追加续轮（复用原会话与模型） | `task_id`, `expected_turn_id`, `prompt` |
| `get_result` | 幂等获取结构化结论、`session_context` 换新建议、双路审核报告、改动文件、`patch_sha256`、`review_verdict` 与日志路径 | `task_id`, `turn_id`(可选) |
| `list_tasks` | 列出最近任务及状态 | `limit` |
| `cancel_task` | 中止排队中或运行中的任务并清理进程组 | `task_id` |
| `worktree_action` | 对写入任务 worktree 执行 `diff` / `apply` / `discard` / `resolve_conflict` | `task_id`, `action`, `require_review_match`(默认 `false`), `expected_patch_sha256` |
| `engine_status` | 查看实时云端额度、冷却期与可用性 | `refresh`(`true` 触发 0-token 实时探测) |

### 2. 标准执行协议（Scheme B+）

1. **禁原生子代理**：委派调研、评审、实现、测试一律用 `agent-broker` MCP，不调用宿主原生 `Agent` / `Task` / `invoke_subagent` / `define_subagent`。
2. **创建任务（`create_task`）**：
   - 只读：`explore`（调研/取证）、`review`（自动双路并行审核：Codex + MiniMax-M4，回退 Opus / Neon；兼容 `plan_review` / `code_review`）。
   - 写入（独立 `git worktree`）：`implement`、`test`。
   - 必传简洁 `title` 与 `caller`；**`implement`（及绑定步骤的 `review`/`test`）务必传 `step`**（如 `step="T4 4/6"`），旧 MCP 会话未加载 `step` 时写在 `caller` 里（如 `T4(4/6)`）。
3. **后台执行、零轮询**：用宿主原生后台 shell 跑 `agent-broker run <task_id> <turn_id>`（按需可加 `--worker <worker_id|driver>`），禁止 `sleep`/循环轮询，等待自动唤醒。
4. **分步推进与上下文换新**：按计划步骤（`T0`/`T1`/`T2`…）单步切片派活、读改分离；每次返回后看结论、子代理开头交棒建议与 `summary.session_context.next_step_recommendation`（`continue_same_task` vs `start_new_task`），任一方建议换新即落盘/提交后新开 `create_task`，仍轻才 `reply_task`。
5. **规划先审、按需代码审、原子合入**：非平凡/多步任务先跑规划 `review`；`implement`/`test` 通过后默认直接 `worktree_action(action="apply", require_review_match=False)`（或 `discard`）；核心生产代码或用户明确要求时先跑绑定 `source_task_id` 的 `review`，待 `review_verdict == "approved"` 后以 `require_review_match=True` 合入。
6. **直接派活、不操心额度**：选对 `role` 直接调用 `create_task`，不要派前预查 `engine_status` 或自行限流；仅在实际返回 `quota_blocked` / `auth_error` 时再查 `engine_status(refresh=True)` 如实汇报。禁在 prompt 粘贴明文密钥，禁在 `AGENT_BROKER_WORKER=1` 下嵌套调用。

更精简的英文提示词卡片见 [PLANNER_GUIDE.md](./PLANNER_GUIDE.md)。
