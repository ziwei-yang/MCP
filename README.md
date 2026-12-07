# agent-broker — 多引擎 × 多账号 Subagent 负载均衡调度器 (MCP)

`agent-broker` 是一个运行在本地的 **Subagent（子代理）负载均衡与调度中间件（MCP Server + CLI）**。

当你同时拥有多个 AI 编程订阅/账号（例如 **Claude Code**、**Antigravity / Gemini**、**Codex**，或者同一平台的多个隔离账号）时，`agent-broker` 会把**主对话（Planner）**和**干活的子代理（Subagent）**彻底解耦：主脑只负责拆解任务与验收，所有调研、规划评审、编码、测试、代码审查都通过 `agent-broker` **按云端实时剩余额度自动负载均衡**地分发到最合适、余量最充足的引擎和账号上执行。

> 本文档前半部分**给人看**（介绍核心能力、**子代理分派与负载均衡规则**、安装、日常用法与 tmux 状态栏）；后半部分**[给 AI 看](#给-ai-看的planner--agent-接入与调度协议)**（可直接粘贴进 `CLAUDE.md` / `GEMINI.md` / `AGENTS.md` 的标准化调用协议）。

---

## 一、核心解决什么问题？

1. **多引擎 × 多账号实时负载均衡（0-token 额度探测）**
   - 直接调用各家 CLI 的 0-token 云端用量接口（带 3 分钟 TTL 缓存与在途扣分），实时掌握每个账号 / 配额桶的 **5h / 7d 剩余额度与重置时间**。
   - 统一按**精确小时剩余率（`%/h`）**自动挑出“剩余额度相对剩余时间最宽裕、最不该过期浪费”的 worker，并用 `5h` 短窗平滑保护与在途均衡扣分把并行任务分散到各可用引擎；遇到 429 限流自动冷却并切换备选引擎（Fallback）。
   - **Claude 主脑动态预留**与 **Codex `execution` 池温和顶班（`spillover`）**：既保证与主脑共享的 Claude 账号始终留有充足余量，又避免即将重置的 Codex 余量过期浪费。
   - 默认不设人为并发上限，支持同时拉起多个子代理并行干活。
2. **按角色分池调度（好钢用在刀刃上）**
   - `explore` → **`large_context` 池**：优先派给大上下文模型（1M 上下文的 Gemini / Claude Opus），主池全部熔断时自动降级到 Codex。
   - `implement` / `test` → **`execution` 池**：主备分层，优先走余量最足的执行模型；当主池偏紧且 Codex 即将重置且有富余时，允许 Codex 温和顶班。
   - `review`（兼容旧别名 `plan_review` / `code_review`）→ **`review` 池**：统一优先由 **Codex** 做跨模型方案评审与代码审查，限额/冷却时自动回退 Opus / Neon，避免“自己审自己”。
3. **Git Worktree 隔离写入 + 原子合入**
   - 所有写入型任务（`implement` / `test`）都在独立的 `git worktree` 中执行，**绝不直接污染你的主工作区**。
   - 完成后自动生成不可变补丁包（`patch.diff` + `manifest.json`），支持一键 `apply` 合入、`discard` 丢弃、冲突恢复，以及按需开启的 `code_review` 强门禁。
4. **后台异步执行 + 自动唤醒（零轮询）**
   - MCP Server 只承担轻量的控制面（建任务、查结果、合入/丢弃）；真正执行通过主脑原生后台 shell 跑 `agent-broker run <task_id> <turn_id>`。
   - 子代理跑完后由宿主自动唤醒主脑，不浪费轮询 token，也支持多轮 `reply_task` 续接同一子代理会话。
5. **开箱即用的多账号隔离与安全边界**
   - 支持单引擎多账号目录隔离（`auth_isolation: isolated`）+ `0400` 凭据快照，绝不串号、绝不落盘明文密钥。
   - 子代理内部强制注入 `AGENT_BROKER_WORKER=1`，暴露 **0 个 MCP 工具**，彻底杜绝无限套娃；同时自动内联仓库 `AGENTS.md` / `CLAUDE.md` 规范，确保所有子代理遵守项目规则。
6. **tmux 实时多行状态栏**
   - 顶部动态展示所有正在运行的 Subagent（模型、角色、来源窗口、任务标题、实时进度），下方以双层余量进度条展示所有账号的 5h / 7d 用量与重置倒计时，纯缓存读取仅 ~2ms。

```mermaid
flowchart LR
    U["用户"] --> P["主脑 Planner<br/>(Claude Code / Antigravity / Codex)"]
    P -- "1. MCP create_task" --> M["agent-broker-mcp<br/>(控制面 / SQLite)"]
    P -- "2. 后台执行 agent-broker run" --> R["实时额度路由器<br/>(0-token 探测 + 剩余额度负载均衡)"]
    R --> W1["AGY / Gemini<br/>(gemini / 3p 桶)"]
    R --> W2["Claude Code<br/>(acc01 / acc02...)"]
    R --> W3["Codex<br/>(acc01 / acc02...)"]
    W1 & W2 & W3 -- "只读调研 / 独立 Git Worktree 写入" --> A["结构化结果 + patch.diff"]
    A -- "3. 自动唤醒主脑 -> get_result / worktree_action(apply)" --> P
```

---

## 二、子代理分派与负载均衡规则

每次主脑调用 `create_task` 派发子代理时，`agent-broker` 会按以下 5 套规则自动决定由哪一个引擎 / 账号执行，确保**高上下文任务不掉链子、即将重置的额度不浪费、主脑共享 Claude 永不被打空、并行任务自然分散**。

### 1. 角色与路由池映射（Roles → Pools → Tiers）

| 角色（`role`） | 写入模式 | 路由池（`pool`） | `primary` 主力层 | `fallback` 备选层 | 特殊策略 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `explore` | 只读（直读主仓） | `large_context` | `neo_acc01`（AGY `gemini` 桶）<br/>`agy_opus_acc01`（AGY `3p` 桶）<br/>`opus_acc01`（Claude `default` 桶） | `codex_acc01`（Codex `default` 桶） | 仅当 `primary` 全部熔断/冷却时降级，**不启用** Codex 顶班 |
| `implement` / `test` | 独立 `git worktree` 写入 | `execution` | `neo_acc01`、`agy_opus_acc01`、`opus_acc01` | `codex_acc01` | **启用 Codex 温和顶班（`spillover`）**，见第 4 节 |
| `review`（兼容 `plan_review` / `code_review`） | 只读 | `review` | `codex_acc01` | `agy_opus_acc01`、`neo_acc01`、`opus_acc01` | 统一优先由 **Codex** 做方案评审与代码交叉审查，限额时回退 Opus / Neon |

> **硬禁模型与只读展示桶**：`fable` 模型在代码层硬禁，绝不会进入任何子代理路由池；Claude 账号的 `Fable` 周用量仅作为 `display_quotas` 只读胶囊展示在 tmux 状态栏中供主脑参考。

---

### 2. 统一按「子代理可支配小时余量（`%/h`）」负载均衡打分

同一 tier 内多个可用 worker 采用 `remaining_weighted` 策略竞争，分子直接取**扣除保留缓冲/主脑预留后的真实可支配余量（`threshold_7d - used_7d`）**，折算为每剩余 1 小时可消耗的额度速率（`%/h`），再乘以渠道权重 `weight`：

```text
hours_left   = max((resets_at - now) / 3600, 1.0)                 # 浮点小时精度，下限 1h 防重置前除零；缺 resets_at 按 168h
penalty      = (inflight + unreconciled_ended + 1) * 5%           # 每次并发在途扣 5% 均衡分（inflight_penalty_pct）
base_rate    = max(0, threshold_7d - (used_7d + penalty)) / hours_left

# 若该账号存在活跃 5h 短窗且 5h 可支配余量 < 30%，乘以平滑保护衰减：
rem_5h       = max(0, threshold_5h - (used_5h + penalty))
atten_5h     = min(1.0, rem_5h / 30%)                             # 无 5h 窗（如 Claude）时恒为 1.0

score        = base_rate * atten_5h * worker.weight
```

- **渠道默认权重**：`neo_acc01`（`AGY-G`）与 `agy_opus_acc01`（`AGY-3P`）默认 `weight = 1.0`；`opus_acc01`（Claude）默认 **`weight = 0.5`**（因 Claude Opus 单次消耗明显快于 AGY 且与主脑共享，优先消耗 AGY，仅在 AGY 高并发或 Claude 临期真有富余时自动补位）。
- **核心效果（防过期浪费 + 平滑让流）**：同等可支配余量下，距离重置越近的桶得分越高；越逼近自身熔断线（`threshold_7d`），可支配余量越平滑趋近于 0，自然把流量提前让给其余可用引擎。
- **并行自然分散**：每个正在跑的同桶子代理都会增加 `5%` 的均衡扣分，连续派发 3～5 个并行任务时会自动把流量摊开到多个可用桶。
- **破平规则（Tie-breaker）**：得分相同（浮点误差内）时，优先选择 **LRU（最久未派发）** 的 worker，仍相同则按 `worker_id` 字典序确定性挑选。

---

### 3. 硬熔断阈值与 Claude 主对话 / Fable 精准预留

- **在途预扣防并发冲穿红线**：除了负载均衡打分扣 `5%` 外，硬熔断还会按同桶**当前已在跑的并行子代理数（`inflight`，不含本次 `+1`）**做实测分桶预扣 `used_pct + inflight * inflight_hold_pct >= threshold`——余量充裕时不限并发，越临近熔断线自动收窄并发（`inflight = 0` 时不缩水），防止多任务并发一起冲穿主对话预留或触发批量 429：
  - `AGY-G`：`5h 2%` / `7d 1%`；`AGY-3P`：`5h 10%` / `7d 15%`；`Claude`：`7d 1%`；`Codex`：`5h 3%` / `7d 1%`（均可在 `quota_overrides` 下通过 `inflight_hold_5h_pct` / `inflight_hold_7d_pct` 覆写，设 `0` 关闭）。
- **默认不设人为并发上限**：`global_max_concurrency`、`accounts.*.max_concurrency`、`pools.review.guaranteed_slots` 均默认关闭（不限并发 / `0` 预留槽位），只在 `config.yaml` 显式配置时才生效。
- **Fail-closed 保护**：标记 `is_planner_shared: true`（与主脑共享）的账号若拿不到有效云端用量快照，宁可拦截也不盲派。

各默认账号 / 配额桶的硬熔断线如下：

| 账号 / 配额桶 | 默认 `weight` | `5h` 硬熔断线 | `7d` 硬熔断线 | 说明 |
| :--- | :---: | :--- | :--- | :--- |
| **AGY Gemini**（`agy_acc01:gemini` / `neo_acc01`） | `1.0` | **动态熔断线 `100% - reserve_5h`** | **动态熔断线 `100% - reserve_7d`** | 5h 留 `min(10%, 2%/时)`；7d 留 `min(30%, 15%/天 + 1%/时)`（缺 `resets_at` 退回静态 `90%`） |
| **AGY 3P**（`agy_acc01:3p` / `agy_opus_acc01`） | `1.0` | `>= 90%` | `>= 95%` | 预留 5% 周缓冲、10% 短窗缓冲 |
| **Codex**（`codex_acc01:default`） | `1.0` | `>= 100%` | `>= 100%` | 不提前熔断，用满或遇到真实 429 才冷却切换 |
| **Claude**（`claude_acc01:default` / `opus_acc01`，与主脑共享） | **`0.5`** | 无 `5h` 窗 | **动态熔断线 `100% - reserve`** | 见下方 Fable 50% 份额精准预留公式；缺失快照时退化到纯时间预留 / 静态 `85%` |

#### AGY Gemini（`AGY-G`）主对话动态预留公式（7d 30% + 5h 10%，随剩余时间释放）

`agy_acc01:gemini`（`neo_acc01`）与 AGY 主对话共享 5h / 7d 配额，默认配置 `reserve_per_hour_pct = 1.0`、`reserve_per_day_pct = 15.0`、`max_reserve_pct = 30.0`、`max_reserve_5h_pct = 10.0`（`AGY-3P` 不受影响，仍为静态 `5h 90%` / `7d 95%`）：

```text
# 7d 分段预留（前 5 天锁 30%，最后 48h 逐步释放至 0%）
reserve_7d(h) = min(30%, 15% * floor(h / 24) + min(1% * (h mod 24), 15%))
threshold_7d  = 100% - reserve_7d(h)   # 缺 resets_at 时退回静态 90%

# 5h 线性预留（满 5h 留 10%，每小时线性释放 2%，临近重置释放至 0%）
reserve_5h(h) = min(10%, 10% * (h / 5))
threshold_5h  = 100% - reserve_5h(h)   # 缺 resets_at 时退回静态 90%
```

- **7d 典型点**：剩 `>= 48h` 留 **30%**（`70%` 熔断）→ 剩 `36h` 留 `27%`（`73%`）→ 剩 `24h` 留 `15%`（`85%`）→ 剩 `10h` 留 `10%`（`90%`）→ 剩 `0h` 留 `0%`。
- **5h 典型点**：剩 `5h` 留 **10%**（`90%` 熔断）→ 剩 `3h` 留 `6%`（`94%`）→ 剩 `2.5h` 留 `5%`（`95%`）→ 剩 `1h` 留 `2%`（`98%`）→ 剩 `0h` 留 `0%`。

#### Claude 主脑共享账号的精准预留公式（Fable 50% 份额锁定 + 主对话兜底）

Claude 周总量中 **Fable 占总量的 50%** 且计入 Claude 整体 `7d` 用量。为确保主对话习惯使用的 Fable 始终能完整用完这 50% 份额、同时在 Fable 用完后仍给主对话留出兜底缓冲，`claude_acc01` 实时结合同账号的 `fable` 快照计算预留（默认 `reserve_per_hour_pct = 1.0`、`reserve_per_day_pct = 15.0`、`max_reserve_pct = 50.0`）：

```text
reserve_fable    = 50% * (1 - used_fable / 100)            # Fable 尚未用完的 Claude 总额份额
reserve_floor(h) = min(15%, 1% * hours_left)               # 主对话兜底缓冲（剩 >=15h 留 15%，最后 15h 线性释放）
reserve          = min(50%, max(reserve_fable, reserve_floor(h)))
threshold_7d     = 100% - reserve                          # 云端 7d 已用比例 >= threshold_7d 即对子代理硬熔断
```

> 若本次未拿到 `fable` 桶快照，自动退化为纯时间分段公式：`reserve(h) = min(50%, 15% * floor(h / 24) + min(1% * (h mod 24), 15%))`。

典型场景对照：

| 场景 | `Fable` 已用 | 给 Fable 留额 | 兜底缓冲 | 最终预留 `reserve` | 子代理硬熔断线 `threshold_7d` |
| :--- | :---: | :---: | :---: | :---: | :---: |
| 周初刚重置（剩 `168h`） | `0%` | `50%` | `15%` | **`50%`** | **`50%`**（完整锁定一半给 Fable） |
| Fable 用到 40%（剩 `100h`） | `40%` | `30%` | `15%` | **`30%`** | **`70%`**（精准留 `30%` 给 Fable，Opus 可用满另一半 `50%`） |
| Fable 用到 80%（剩 `70h`） | `80%` | `10%` | `15%` | **`15%`** | **`85%`**（覆盖 Fable 剩余 `10%` + 兜底） |
| Fable 已用完（剩 `48h`） | `100%` | `0%` | `15%` | **`15%`** | **`85%`**（保护主对话切回 Opus 后的余量） |
| Fable 已用完且最后 `5h` | `100%` | `0%` | `5%` | **`5%`** | **`95%`**（临近重置自动放开尾量不浪费） |

> 可在 `~/.config/agent-broker/config.yaml` 中对应账号或 worker 的 `quota_overrides` 下自定义 `reserve_per_hour_pct`、`reserve_per_day_pct`、`max_reserve_pct` 或 `weight`（热加载立即生效）。

---

### 4. Codex `execution` 池温和顶班规则（`spillover`）

Codex 主力定位是 `code_review`，且常见订阅档位（如 `$20`）相对主力引擎（`$100 / $200`）较小；但当 Codex 临近重置且还有较多富余、同时主力引擎偏紧时，完全不用会白白过期。因此在 **`execution` 池（`implement` / `test`）** 中内置了**温和顶班机制**（`large_context` 池不启用）：

只有**同时满足以下两个条件**时，才会把 `codex_acc01` 临时提升到 `primary` 层参与打分竞争：
1. **主力层吃紧**：`primary` 层所有可用 worker 的**最高真实小时余量 `< 0.55%/h`**（低于 7 天匀速基准 `0.60%/h`）；
2. **Codex 临期且有富余**：`codex_acc01` 真实 `7d` 剩余 **`>= 20%`**（给 `code_review` 留底）**且**距离重置 **`<= 36 小时`**。

顶班时的两层防打爆保护：
- **`max_inflight: 1`**：顶班模式下 Codex 同时最多承接 **1 个** `execution` 在途任务（不影响专职 `review` 池的 `code_review`）。
- **`score_weight: 0.25`**：参与 `primary` 竞争时，Codex 的 `%/h` 得分乘以 `0.25` 折算权重，只在主力明显紧张或高并发时温和补位，不会瞬间抢空 Codex 额度。

可在 `config.yaml` 的 `pools.execution.spillover` 中按需调整（设为 `null` 或 `enabled: false` 可关闭）：

```yaml
pools:
  execution:
    spillover:
      workers: ["codex_acc01"]
      when_primary_below_pct_per_hour: 0.55
      min_remaining_pct: 20.0
      max_hours_to_reset: 36.0
      max_inflight: 1
      score_weight: 0.25
```

---

### 5. 多轮续接（Sticky Session）、降级与 429 自动切换

- **同任务续轮粘性绑定（`reply_task`）**：同一任务的后续轮次固定回到**原 worker、原账号与原 CLI 会话**（`--resume` / `--conversation`），保证上下文连贯且绝不串号；续轮不做跨引擎切换。
- **严格的错误分级与降级策略**：
  - `config_error` / `safety_violation`：立即停止，**绝不降级**。
  - `quota_blocked` / `cooldown`：同层无可用 worker 时，按顺序降级到下一 tier（`fallback`）。
  - `auth_error` / 探针异常：默认**不静默降级**（`fallback_on_non_quota_error: false`），直接报错提醒排查登录或凭据问题。
- **执行期 429 自动重试**：若首轮执行期间触发上游 429 限流，系统立即将该配额桶置入冷却期（`cooldown`）；只要工作区仍干净，会自动原子切换至备选 worker 重试，并继承原任务超时截止时间（`turn_deadline_at`）。

---

## 三、快速安装与配置

### 1. 环境要求
- macOS / Linux，**Python 3.12+**、[`uv`](https://docs.astral.sh/uv/)、`git`
- 至少安装并登录以下任意一个或多个 CLI：
  - `claude`（Claude Code CLI）
  - `agy`（Antigravity CLI）
  - `codex`（OpenAI Codex CLI）

### 2. 克隆与安装
```bash
git clone https://github.com/ziwei-yang/MCP.git ~/Proj/mcp
cd ~/Proj/mcp
uv sync

# 链接 CLI、MCP Server 与 tmux 状态栏脚本到 ~/.local/bin
mkdir -p ~/.local/bin
ln -sf "$PWD/.venv/bin/agent-broker" ~/.local/bin/agent-broker
ln -sf "$PWD/.venv/bin/agent-broker-mcp" ~/.local/bin/agent-broker-mcp
ln -sf "$PWD/scripts/tmux-ai-usage" ~/.local/bin/tmux-ai-usage
```

### 3. 初始化配置文件并验证额度探针
```bash
# 生成 ~/.config/agent-broker/config.yaml（自动设置 0600 权限）
agent-broker init-config

# 0-token 探测各家云端实时余量与账号状态
agent-broker status --refresh
```
> 配置文件支持**热加载（hot-reload）**：修改 `~/.config/agent-broker/config.yaml` 后保存即自动校验并原子生效，若语法有误会自动拒绝并保留上一份有效配置。

### 4. 在主脑中注册 MCP Server

- **Claude Code**：
  ```bash
  claude mcp add -s user agent-broker -- ~/.local/bin/agent-broker-mcp
  ```
- **Antigravity (`agy`)**：在 `~/.gemini/config/mcp_config.json` 中添加：
  ```json
  {
    "mcpServers": {
      "agent-broker": {
        "command": "/你的HOME目录/.local/bin/agent-broker-mcp"
      }
    }
  }
  ```
- **（可选）拦截主脑自带的原生子代理工具**：若希望主脑**强制**走 `agent-broker` 做负载均衡而不是调用单厂商原生子代理，可将仓库自带的 `PreToolUse` Hook 挂到配置中：
  - Claude Code：`hooks/claude_block_native_agent.sh`
  - Antigravity：`hooks/agy_block_native_subagent.sh`
  - macOS 上请把 Hook 命令写成 `bash /路径/hooks/xxx.sh`（经解释器调用），不要直接写脚本路径，原因见下文 tmux 一节的「macOS 内核泄漏」说明。
  - 调试时可通过环境变量临时放行：`AGENT_BROKER_ALLOW_NATIVE_SUBAGENT=1 claude`（或 `agy`）。

- **让主脑学会调用协议**：把本文档最下方的 **[给 AI 看的协议](#给-ai-看的planner--agent-接入与调度协议)** 复制进你的全局规则文件（如 `~/.claude/CLAUDE.md` 或 `~/.gemini/config/GEMINI.md`）。

---

## 四、日常用法

### 1. 对人来说怎么用？
接好之后，你**不需要手动敲调度命令**，直接像平时一样跟主脑对话即可，例如：
- “帮我开 3 个并行 subagent 分别调研模块 A、B、C 的实现逻辑。”
- “先做一个 `plan_review` 评审一下这个重构方案，再派子代理去写代码并跑单测。”
- “这个改动涉及核心交易链路，写完后用 Codex 做一次 `code_review`，通过再合入。”

主脑会自动通过 `agent-broker` 创建任务、挑选当前余量最足的引擎执行、在独立 worktree 里完成修改并把结果汇总给你。

### 2. 常用观测与运维命令

```bash
# 0-token 刷新并查看所有引擎/账号的 5h/7d 实时剩余额度与可用状态
agent-broker status --refresh

# 实时看板：盯住所有运行中及最近的子代理（模型、角色、标题、实时进度）
agent-broker watch

# 追踪某个子代理的实时输出（-p 自动把 NDJSON 事件格式化为人类可读进度）
agent-broker tail <task_id> -f -p

# 手动中止某个卡住或不再需要的子代理（安全清理整个进程组）
agent-broker cancel <task_id>

# 手动合入 / 丢弃某个写入任务的 worktree 补丁
agent-broker apply <task_id> --no-review-check
agent-broker discard <task_id>

# 手动解决合入冲突后解除任务锁定
agent-broker resolve-conflict <task_id> --resolution applied

# 手动清除 429 冷却期 / 粘性封禁
agent-broker clear-cooldown

# 清理过期日志、已结束的 worktree 与补丁产物
agent-broker gc
```

### 3. tmux 多行实时状态栏（强烈推荐）

`agent-broker` 内置了零卡顿（~2ms 缓存读取）的 tmux 状态栏集成：
- **没有子代理运行时**：显示 2 行（AI 额度胶囊行 + 原有底部状态栏）。
- **有子代理运行时**：自动在顶部动态扩展 **1～3 行**实时子代理状态行（最多扩至 5 行，格式为 `1/5 12m AGY:Opus 5.5(impl) 来源-任务标题 实时进度`；含已运行分钟数 `0m..999m`，仅多渠道的 Opus/Claude 系列加 `AGY:` / `CLD:` 前缀，`gemini-4-neon-high` 简写为 `Neon High`；超过 3 个子代理时不自动晃动，**鼠标左键点击任意子代理行即手动翻下一页**并铺满 3 行，如 4 个呈 `123 → 234`、8 个呈 `123 → 456 → 678`），运行结束后自动缩回 2 行。
- **双层余量进度条**：每个账号/桶的彩色胶囊填充宽度即当前真实剩余额度比例（Claude 旁还会显示只读 `Fable` 周用量胶囊，仅供主脑参考、不参与子代理调度），并支持根据终端宽度自动切换宽屏 / 窄屏（`--narrow`）。

在 `~/.tmux.conf` 中加入：

```tmux
set -g status 2
set -g status-interval 1

# 动态 2..5 行布局（0..3 行活跃 subagent + AI 额度行 + 原始底部行）
# 若你自定义过底部 status-format，请把你的原格式填进 @ai_bottom_format
set -g @ai_quota_format '#[align=left]#{?#{e|<:#{client_width},#{?#{@ai_wide_width},#{@ai_wide_width},97}},#(bash ~/.local/bin/tmux-ai-usage narrow),#(bash ~/.local/bin/tmux-ai-usage wide)}'
set -g @ai_bottom_format '#[align=left]#{T:status-left}#[align=centre]#{W:#{T:window-status-format},#{T:window-status-current-format}}#[align=right]#{T:status-right}'
set -g status-format[0] '#[align=left]#{?#{e|<:#{client_width},#{?#{@ai_wide_width},#{@ai_wide_width},97}},#(bash ~/.local/bin/tmux-ai-usage narrow),#(bash ~/.local/bin/tmux-ai-usage wide)}'
set -g status-format[1] '#[align=left]#{T:status-left}#[align=centre]#{W:#{T:window-status-format},#{T:window-status-current-format}}#[align=right]#{T:status-right}'
# 左键点击顶部子代理行翻页（其他区域保持原有切换窗口行为）
bind-key -T root MouseDown1Status if-shell -F '#{==:#{mouse_status_range},ai_sub}' "run-shell -b 'bash ~/.local/bin/tmux-ai-usage subagent-next'" "switch-client -t ="
```

> **macOS 内核泄漏（必须用 `bash` 调用）**：macOS（实测 15.7.7 / Intel）的 `AppleSystemPolicy` 内核扩展有 bug，每次**直接执行脚本文件**（shebang 方式，包括 venv 生成的 `agent-broker` 入口脚本）都会在内核区 `data.kalloc.1024` 泄漏 1 KB，只有重启才释放。`status-interval 1` 下每秒执行数次，几周后内核 zone map 耗尽并 panic（`zone map exhausted`）。把同一个文件作为解释器的参数来运行（`bash 脚本`、`python 脚本`）则不泄漏。因此：
> - 上面的 `#()` 一律写成 `#(bash ~/.local/bin/tmux-ai-usage ...)`；状态栏里你自己的其他脚本同理。
> - `tmux-ai-usage` 内部已处理：动态生成的子代理行使用 `#(bash ...)`，调用 `agent-broker` 时经其 shebang 解释器运行（`run_broker`）。
> - 查看当前泄漏量：`zprint | grep data.kalloc.1024`（无需 sudo）。

手动强制刷新一次状态栏缓存：
```bash
bash ~/.local/bin/tmux-ai-usage --refresh wide
```

### 4. 进阶：零代码扩展多账号（`acc02`）或自定义路由

直接编辑 `~/.config/agent-broker/config.yaml`：
1. 在 `accounts:` 下新增一个隔离账号（例如 `claude_acc02` 或 `codex_acc02`），设置 `auth_isolation.mode: "isolated"` 并指向独立的凭据目录（如 `~/.config/agent-broker/auth/claude_acc02`，权限 `0700`）：
   ```yaml
   accounts:
     claude_acc02:
       driver: "claude"
       enabled: true
       label: "Claude 账户 02"
       auth_isolation:
         mode: "isolated"
         env:
           CLAUDE_CONFIG_DIR: "~/.config/agent-broker/auth/claude_acc02"
   ```
2. 在 `workers:` 下新增对应的 worker（如 `opus_acc02`），可以按需设置权重 `weight`。
3. 把该 worker ID 加入目标 `pools.<pool>.tiers` 列表中。
4. 运行 `agent-broker status --refresh` 验证热加载与新账号额度。

> 如需扩展全新的 AI CLI 引擎，只需在 `src/agent_broker/adapters/` 下实现一个 `CliAdapter` 子类（`probe_quota`、`prepare_pinned_execution`、`parse_output`）并注册到 `src/agent_broker/adapters/__init__.py`。

### 5. 目录结构与开发测试

- 配置文件（`0600`）：`~/.config/agent-broker/config.yaml`
- 运行状态 / SQLite / worktrees / 补丁产物 / 日志：`~/.local/state/agent-broker/`
- 详细架构与契约文档：[REQUIREMENTS.md](./REQUIREMENTS.md) · [STAGE0_CONTRACT.md](./STAGE0_CONTRACT.md) · [PLANNER_GUIDE.md](./PLANNER_GUIDE.md)

```bash
uv run pytest -q
```

---

## 给 AI 看的：Planner / Agent 接入与调度协议

> **致接入本 MCP Server 的主脑 AI（Claude Code / Antigravity / Codex 等）**：请严格遵循以下协议委派子代理任务。你可以将本节直接纳入全局 System Rule（如 `~/.claude/CLAUDE.md`、`~/.gemini/config/GEMINI.md` 或 `AGENTS.md`）。

### 1. MCP 工具清单（`agent-broker`）

| 工具名 | 作用 | 关键参数 |
| :--- | :--- | :--- |
| `create_task` | 创建子代理任务，返回 `task_id`、`turn_id` 与可执行命令 | `role`, `prompt`, `workdir`, `title`(推荐), `caller`(可选), `source_task_id`(用于绑定评审) |
| `reply_task` | 向已完成/失败/取消的任务追加续轮（复用原会话与模型） | `task_id`, `expected_turn_id`, `prompt` |
| `get_result` | 幂等获取任务结构化结果、改动文件列表、`patch_sha256`、`review_verdict` 与日志路径 | `task_id`, `turn_id`(可选) |
| `list_tasks` | 列出最近任务及其最新轮次与合入状态 | `limit` |
| `cancel_task` | 中止排队中或运行中的任务并清理进程组 | `task_id` |
| `worktree_action` | 对写入型任务的独立 worktree 执行 `diff` / `apply` / `discard` / `resolve_conflict` | `task_id`, `action`, `require_review_match`(默认 `false`), `expected_patch_sha256` |
| `engine_status` | 查看所有引擎/账号的 5h/7d 实时云端额度、冷却期与可用性 | `refresh`(设为 `true` 触发 0-token 实时探测) |

### 2. 标准执行协议（Scheme B+）

1. **禁止使用宿主原生子代理工具**：委派调研、规划评审、实现、测试、代码审查时，统一使用 `agent-broker` MCP，不要调用宿主原生的 `Agent` / `Task` / `invoke_subagent` / `define_subagent`。
2. **创建任务（`create_task`）**：
   - **只读角色**（直接在目标仓库只读运行，可任意并行）：
     - `explore`：代码调研、架构梳理、日志排查（路由至 `large_context` 池，优先 1M 上下文模型）。
     - `review`：方案评审、代码审查或绑定 `source_task_id` 的补丁验收（统一路由至 `review` 池，优先 Codex 交叉审查，限额回退 Opus / Neon；旧别名 `plan_review` / `code_review` 均指向同一 `review` 池）。
   - **写入角色**（在独立 `git worktree` 中隔离执行，不直接修改主工作区）：
     - `implement`：功能开发、重构、Bug 修复。
     - `test`：编写与运行测试。
   - 调用 `create_task` 时尽量传入简洁的 `title`（展示在 tmux 状态栏与看板中）和 `caller`（主脑来源标识）。
3. **后台执行并被动等待唤醒（严禁轮询）**：
   - 将 `create_task` 或 `reply_task` 返回的 `agent-broker run <task_id> <turn_id>` 通过宿主原生后台 shell 启动。
   - **禁止** `sleep` 循环或反复轮询状态；启动后可继续并行处理其他工作，或直接结束本轮，等待系统在后台命令结束时自动唤醒。
   - 多个相互独立的只读任务或互不冲突的写入任务可同时发起。
4. **读取结果与多轮续接**：
   - 收到完成通知后调用 `get_result(task_id)` 获取结构化摘要。
   - 若需在同一子代理上下文中继续追问或返工，调用 `reply_task(task_id, expected_turn_id, prompt)` 并后台执行返回的新一轮 `agent-broker run`。
5. **规划先审、按需代码评审与 Worktree 合入**：
   - 非平凡或多步骤改动，建议先运行一次 `plan_review` 锁定架构与步骤。
   - 写入型任务完成且测试通过后，`code_review` 默认按需开启：
     - 常规任务可直接调用 `worktree_action(task_id, action="apply", require_review_match=False)` 合入主仓库，或 `action="discard"` 丢弃。
     - 若用户明确要求 code review，或涉及高风险/核心生产代码，先创建绑定 `source_task_id` 的 `code_review` 任务，待 `review_verdict == "approved"` 后再调用 `worktree_action(task_id, action="apply", require_review_match=True)`。
   - 若 `apply` 报冲突，人工或主脑检查并解决冲突后，调用 `worktree_action(task_id, action="resolve_conflict", resolution="applied" | "aborted")` 解锁。
6. **异常与安全准则**：
   - **不要提前操心额度与容量**：主脑只需选对 `role` 直接调用 `create_task` 派发，不要派前预查 `engine_status` 或自行限流/犹豫——额度保护、负载均衡与自动降级全部由 `agent-broker` 接管；只有当 `agent-broker` 真正返回 `quota_blocked` 或 `auth_error` 时，再调用 `engine_status(refresh=True)`（0-token）核实并如实向用户汇报。
   - 禁止在任务 prompt 中粘贴明文 API Key / Token / 密码。
   - 处于子代理环境（`AGENT_BROKER_WORKER=1`）时，MCP 与 CLI 调度命令均被硬阻断，严禁尝试绕过或嵌套委派。

更精简的英文提示词卡片见 [PLANNER_GUIDE.md](./PLANNER_GUIDE.md)。
