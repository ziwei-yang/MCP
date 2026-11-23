# Agent Broker（方案 B+）需求与架构规格

## 1. 背景与目标

建立一套本机、去厂商绑定的多引擎 Subagent 调度系统（`agent-broker`），仓库位于 `~/Proj/mcp`，供本机所有项目共用：

1. **基于实时云端余量均衡负载，防止 Claude 过快耗尽**：目前以 Fable 为主脑做规划、95% 子任务开 Opus 执行，导致 Claude 额度几天即见底。引入 Neo（`agy` Gemini 池）、`agy_opus`（`agy` 独立 3P Claude 池）与 Codex（`codex`）分担子任务，并通过三家官方 CLI 实时查询 5h/7d 云端余量，在编码执行池内按余量均衡消耗、自动给主脑留出安全边际。
2. **解耦主脑（Planner）与执行层（Subagent）**：主脑可以是 Claude（Fable），也可以无缝切换为 Neon（`agy`）；主脑只按任务角色派活，不关心底层引擎。
3. **保留接近原生的协作体验**：支持多轮追问返工、独立实时日志监看，以及**子任务完成后自动唤醒主脑**（免轮询，并带防漏读兜底）。
4. **继承既有仓库规范**：兼容已有 `CLAUDE.md` 的项目，无需改动老仓库即可让各类 Worker 遵守编码原则与安全红线。
5. **面向未来扩展（多账号与新 AI 无痛接入）**：核心路由、状态机与数据库不写死厂商或账号枚举；后续接入**已有 AI 的新账号**只需改配置文件零代码热生效，接入**全新 AI CLI** 只需新增一个薄 Adapter。

---

## 2. 主脑与 Subagent 角色定位

### 2.1 层级划分

- **Planner（主脑）**：Claude（Fable）或 Neon（`agy`），未来可扩展其他支持 MCP 与后台命令的主脑。负责需求对齐、架构与计划撰写、拆解任务简报、验收集成。
- **Subagent（Worker）三层抽象（不写死厂商与账号）**：
  1. **`driver`（CLI 驱动）**：可插拔的 CLI 适配器类型（首版内置 `agy`、`claude`、`codex`，后续可平滑扩展其他 AI CLI）。
  2. **`account`（账号实例）**：同一 `driver` 下可配置任意多个独立账号（通过独立凭据/配置目录隔离登录态与会话，如 `claude_acc01`、`claude_acc02`、`agy_acc01`、`codex_acc01`）。
  3. **`worker`、`quota_key` 与 `quota_scope_id`**：每个 `worker` 绑定 `(account, model, quota_bucket, weight, thresholds)`。其中 **`quota_key = "<account_id>:<bucket>"` 仅用于配置层寻址**；运行期额度快照、冷却与在途记账统一以真实账户主体规范化后的 **`quota_scope_id = "<driver>:<subject_hash>:<bucket>"`** 为主键（认领前必须先解析真实主体映射，禁止用未解析的 `account_id` 占位绕过共享主脑保护）。
     - 首版默认配置四个 `worker`（四个配置寻址 `quota_key`）：`neo_acc01`（`agy_acc01:gemini`）、`agy_opus_acc01`（`agy_acc01:3p`，不消耗 Anthropic 订阅额度）、`opus_acc01`（`claude_acc01:default`）、`codex_acc01`（`codex_acc01:default`）。
- **硬性禁区**：**严禁 Fable 作为任何 Subagent 运行**（Broker 层按全局模型黑名单/允许列表拦截，跨所有新旧账号与驱动统一生效，并配合 Claude Hook 双重锁死）。

### 2.2 角色划分与能力池路由

按资深工程师日常开发流程划分标准角色，角色映射到可配置的能力池（`pools`），每个池按有序梯队（`tiers`）组织任意数量的 `worker`（含同厂商多账号或新接入的 AI）：

1. **编码与执行池（`execution` Pool：默认第一梯队 `neo_acc01` + `agy_opus_acc01` + `opus_acc01`，兜底梯队 `codex_acc01`）**
   - 承担：`explore`（调研/代码梳理/根因定位，只读）、`implement`（功能实现/重构/修复，写入）、`test`（编写与运行测试，写入）。
   - 调度原则：常规在当前最高可用梯队的所有启用且具备该角色权限能力的 `worker`（后续加入新账号或新 AI 直接挂入对应梯队）之间，按**实时云端剩余额度（扣减在途与未对账预留）与配置权重**均衡调度；任一 `quota_scope_id` 触达低余量硬阻断线或进入限流冷却即自动绕开（如某 Anthropic 账号 7d 接近上限时自动停派并切换至其余可用 `worker` / 账号）；当整层梯队均无额度合规候选时，顺次降级至下一梯队（默认 `codex_acc01`）并在摘要中显式标注。
2. **评审池（`review` Pool：默认第一梯队 `codex_acc01`，兜底梯队为编码第一梯队）**
   - 承担：`plan_review`（评审主脑产出的计划与设计方案，只读）、`code_review`（代码评审、边界条件检查、对照计划自查，只读；支持指定未合入写任务的 `source_task_id` 及可选 `source_turn_id`，默认解析并绑定为该任务最新已完工轮次的不可变补丁产物 `(source_turn_id, patch_sha256)`，见 4.2，不直接读取易变的实时 worktree）。
   - 调度原则：优先在第一梯队（默认 `codex_acc01` 及其扩展账号）调度，同时为评审池预留最低并发槽避免被编码兜底占满；第一梯队不可用时按配置顺次降级至下一梯队。

---

## 3. 核心架构：方案 B+（MCP 建单管理 + 原生背景指令主动唤醒）

### 3.1 分层架构图

```text
+-------------------------------------------------------------------+
| Planner: Claude (Fable)  /  Neon (agy)                            |
+-------------------------------------------------------------------+
            | (1) MCP Stdio                  | (2) Native BG Shell
            v                                v
+-------------------------------------------------------------------+
| Agent Broker (~/Proj/mcp)                                         |
|  - MCP Tools : create_task / reply_task / get_result /            |
|                list_tasks / cancel_task / worktree_action /       |
|                engine_status                                      |
|  - CLI       : agent-broker run <task_id> <turn_id>               |
|                agent-broker watch / tail <task_id> / gc           |
|  - Config    : ~/.config/agent-broker/config.yaml (atomic reload) |
|  - State/Log : ~/.local/state/agent-broker/ (SQLite WAL + logs)   |
|  - Drivers   : Pluggable Adapter Registry (account-isolated env)  |
+-------------------------------------------------------------------+
         |               |               |               |
         v (3)           v (4)           v (5)           v (N)
  +-------------+ +-------------+ +-------------+ +--------------+
  | agy driver  | | claude drv  | | codex drv   | | Future CLIs  |
  | (1..N accts)| | (1..N accts)| | (1..N accts)| | (1..N accts) |
  +-------------+ +-------------+ +-------------+ +--------------+
```

图注：
- (1) 主脑通过 MCP 建单、追问、兜底查结果、取消任务、查询状态以及查看/合入 worktree。
- (2) 主脑通过原生背景命令（Claude `Bash(run_in_background=true)` / Neon `run_command` 后台任务）运行 `agent-broker run <task_id> <turn_id>`；子进程结束后由主脑原生 runtime 自动唤醒主脑。
- (3)~(5) 首版内置 `agy`、`claude`、`codex` 三个驱动，每个驱动支持挂载多个隔离凭据目录的 `account`（具体执行、`resume` 与账号隔离参数经阶段 0 实测固化）。
- (N) 未来新增其他 AI CLI 仅需注册新的 `CliAdapter` 实现，不改动上层调度与状态机。

### 3.2 任务与轮次状态机（防错跑、防漏唤醒、原子并发控制）

1. **轮次绑定、必填前置轮次与账号身份粘滞（`task_id` + `turn_id` + `attempt_id`）**
   - 每次 `create_task` 生成 `turn_id = 1`；每次 `reply_task(task_id, expected_turn_id, prompt)` **必填 `expected_turn_id`**，在 SQLite `BEGIN IMMEDIATE` 事务内原子校验四项前置条件：(a) 任务状态 `apply_status NOT IN ('applying', 'conflict_manual', 'applied', 'resolved_applied', 'resolved_aborted', 'discarded')`；(b) `expected_turn_id == task.latest_turn_id`；(c) 轮次 `expected_turn_id` 必须已处于**终态**（`completed | failed | cancelled`，严禁在前轮仍为 `queued | starting | running | cancelling` 时继续追加导致多轮待跑逆序）；(d) 通过 `UNIQUE(task_id, turn_id)` 约束保证至多追加一轮。
   - 后台命令必须携带确切参数：`agent-broker run <task_id> <turn_id>`，认领前校验 `turn_id == task.latest_turn_id`、该轮状态为 `queued`，且任务未处于 `applying | conflict_manual | applied | resolved_applied | resolved_aborted | discarded`，防止延迟或重复触发的旧命令误跑。
   - **独立尝试实体（`attempt_id`）、429 冷却落库与原子重试交接**：每轮执行创建独立 `attempt_id`，显式区分 `queued -> starting -> running -> (cancelling -> cancelled | completed | failed)`。
     - **所有确认命中 429 / quota 的尝试（含不可重试的续轮 `turn_id > 1`、非干净基线或已用完重试次数）**：在确认旧尝试进程组已清空（`pgid_gone`，定义见第 2(6) 步）后，赢得 `WHERE attempt_id=? AND status='running'`（且 `turn_id == task.latest_turn_id`、任务未进入终结/合入态）归属 CAS 的一方，**无条件在同事务内将其置为 `failed(quota_exceeded)`、写入原 `quota_scope_id` 的冷却截止时间与单调 `invalidated_seq` 并释放旧槽**（若旧尝试已为 `cancelling` 则条件落 `cancelled` 释槽；若已达终态如被 `reap_stale_attempts` 回收为 `failed(timeout)` 则直接放弃，严禁再次释槽或重试）。
     - **可重试 429 的原子交接（仅限 `turn_id == 1`、确认未写入或可从干净基线重启、且尚未重试过，最多 1 次）**：**绝不把轮次退回 `queued`**（防止重复 `run` 抢占或丢失并发取消）；在上述同一 `BEGIN IMMEDIATE` 事务内完成旧尝试终结与冷却落库后，若轮次尚未超过 `old_attempt.turn_deadline_at`，**原子路由并插入新的重试 `attempt_id`（`retry_of_attempt_id`，状态 `starting`，并显式复制 `turn_deadline_at = old_attempt.turn_deadline_at` 写入新行，严禁留 `NULL` 重置预算）**占新槽，确保重试准备期、启动 CAS 与门控均严格受同一截止时间约束；若无备用候选或已超轮次截止时间，则同事务落轮次 `failed(quota_exceeded)`。
   - **认领前真实主体解析 + 首个模型请求前固定凭据绑定**：首轮落定后持久化 `(worker_id, account_id, account_subject, cred_fingerprint, driver, quota_scope_id, model_id, session_id)`。
     - **认领前解析**：认领事务前（事务外）先在白名单隔离环境下解析全部候选账号及同 `driver` 下全部启用 `is_planner_shared: true` 账号的真实 `account_subject` 与凭据来源指纹 `cred_fingerprint`（覆盖单默认账号与隔离多账号），确定其真实 `quota_scope_id` 与共享主脑归属；若任一 `is_planner_shared: true` 账号的主体无法解析，保守阻断同 `driver` 下所有未确认独立主体的候选，严禁未解析占位符绕过主脑保护。
     - **防错账执行期硬契约（覆盖单默认账号与多账号）**：
       1. 任一已启用的执行路径（含单默认账号模式）**必须保证在首个模型请求发出前已固定有效凭据来源或由 CLI 原生核验主体**——优先由 Broker 在核验通过后生成本次尝试专属的只读/固定凭据快照目录（在白名单隔离环境中指向该固定快照，切断对可变登录目录的二次读取，且 `_exec-gate` 在 `os.execvp` 前复验快照与 `cred_fingerprint`）；
       2. 凡在阶段 0 实测中既无法固定有效凭据来源（例如强制回退读取可变系统 Keychain）、又无法在首个模型请求发出前阻断错误主体的驱动或执行路径，**一律禁用该执行路径**（绝不带 TOCTOU 窗口上线）；
       3. 作为纵深兜底，运行期仍校验 CLI 输出事件中的主体元数据及退出后指纹，一旦异常立即中止、拒绝绑定 `session_id`、返回 `auth_identity_mismatch` 并令该账号快照失效。
     - 按 `(driver, account_subject, session_id)` 强制活动互斥，禁止两个任务并行续接同一 CLI 会话。
2. **SQLite WAL 原子认领（`BEGIN IMMEDIATE`）、独立进程组门控握手与两阶段崩溃回收**
   - **按需探针、跨进程租约与单调序号 `probe_seq`**：SQLite 维护 `quota_snapshots`、`cooldowns`（均以 `quota_scope_id` 为主键）、`probe_leases`（按 `account_id` 加短期租约）与单调递增序列 `quota_seq`。`run` 在进入认领事务**之前**（事务外），**仅针对当前请求角色有资格调用且快照已过期的启用账号**（及未解析主体的同驱动主脑共享账号）并行刷新（总等待预算 `refresh_wait_budget_seconds` 默认 **6s**，并设独立探针并发上限 `probe_max_concurrency` 与连续失败退避）；申请探针租约时在事务内分配单调序号 `probe_seq = next_seq()`，命中 429 失效时同样分配 `invalidated_seq = next_seq()`。探针回写须同时校验：(a) 目标账号在当前有效 `config_generation` 中仍启用且隔离配置未变、主体匹配；(b) `probe_seq > existing.last_applied_seq AND probe_seq > existing.invalidated_seq`。迟到或过时配置样本一律丢弃。
   - **独立监督进程 + 门控子进程启动握手（消灭自杀、失管进程与槽位泄漏）**：
     - `agent-broker run` 本身作为本次尝试的**短生命周期监督进程**（**不加入** Worker 进程组，从而超时或取消时向 `-worker_pgid` 发 `SIGTERM`/`SIGKILL` 绝不会杀掉监督进程自己）。
     1. 认领阶段使用 `BEGIN IMMEDIATE`（配合 `busy_timeout` 与有界重试）：校验 `turn_id == task.latest_turn_id` 且为 `queued`、校验任务 `apply_status` 允许执行、核验当前有效 `config_generation`、执行角色能力过滤 + 路由 + 联合并发槽准入（全局槽、账号槽、`worker` 槽与 `review.guaranteed_slots`）、插入 `status='starting'` 的 `attempt_id`（写入 `runner_pid`、`runner_start_time`、`lease_expires_at = now + startup_lease_seconds`）并原子占槽与记入在途预留。若全池无可用候选，直接落可诊断失败终态（错误优先级见 4.1.3），不无限挂起。
     2. 事务外准备 worktree（如需要）并通过管道 `gate_fd` 拉起内置薄包装器 `agent-broker _exec-gate <attempt_id>`（带 `start_new_session=True` 与唯一环境标记 `AGENT_BROKER_ATTEMPT_ID=<attempt_id>`）。`_exec-gate` 立即阻塞等待 `gate_fd` 放行信号，**在收到放行前绝不 `exec` AI CLI**；若 `runner` 提前退出导致 `gate_fd` 关闭（EOF），`_exec-gate` 立即静默退出。
     3. `runner` 读取已创建的 `worker_pgid = helper.pid` 与 OS 进程启动时间 `worker_start_time`，执行**带租约与轮次截止时间检查的 CAS**（首次 `running` 固定 `turn_deadline_at`，429 重试沿用已有 `turn_deadline_at`）：
        `UPDATE attempts SET status='running', worker_pgid=?, worker_start_time=?, running_started_at=now, turn_deadline_at=COALESCE(turn_deadline_at, now + turn_timeout_seconds) WHERE attempt_id=? AND status='starting' AND lease_expires_at > now AND (turn_deadline_at IS NULL OR turn_deadline_at > now)`。
     4. **仅当 CAS 成功（影响 1 行）**：`runner` 向 `gate_fd` 写入放行信号（附带 `turn_deadline_at`），`_exec-gate` 在 `os.execvp` 前完成最终 `cred_fingerprint` 与 `now < turn_deadline_at` 校验通过后替换为真实 AI CLI（天然继承已落库的 `worker_pgid`；若剩余预算已在启动准备期耗尽则直接退出，**零模型请求发出**）。
     5. **若 CAS 失败（影响 0 行，如已被 `cancel_task` 或分支 A 置为 `cancelling`、租约过期或已超 `turn_deadline_at`）**：`runner` 立即关闭 `gate_fd` 并等待 `helper.wait()` 确认门控子进程已退出（AI CLI 从未启动），**绝不替 `cancelling` 盲目终结或提前释放槽位**——仅执行条件清理：若仍处于 `starting`（超时自清）则条件更新 `WHERE attempt_id=? AND worker_pgid IS NULL AND status='starting'` 落 `failed(timeout)` 并释放槽位；若处于 `cancelling` 则确认无进程存活后通过条件更新 `WHERE attempt_id=? AND worker_pgid IS NULL AND status='cancelling'` 按 `cancel_reason` 落终态（`user_cancel -> cancelled`，`timeout -> failed(timeout)`）并与 `cancel_task`/回收器互斥释放槽位（至多一方成功）。
     6. **显式区分「孤儿尝试接管回收」与「磁盘产物清理」，按 `worker_pgid` 是否落库全覆盖分流**：
        - **接管回收（`reap_stale_attempts`，在 `gc`、`run`、`cancel_task`、`engine_status` 前均可触发；显式区分「确认存活 / 确认已消失 / 无法确认」三态，杜绝 PID/PGID 复用卡槽或盲目提前释槽）**：
          - 进程核验三态定义：
            - **`runner_gone`（确认已消失）**：`kill(runner_pid, 0)` 返回 `ESRCH`，**或**成功读取 `runner_pid` 的 UID 与 OS 启动时间且明确不匹配 `runner_start_time`（原 runner 已退且 PID 被复用，不发信号，直接视为已退）。若读取系统信息失败，判为 **`unverifiable`**。
            - **`pgid_gone`（确认已消失）**：`kill(-worker_pgid, 0)` 返回 `ESRCH`，**或**进程表枚举完整成功、该 `worker_pgid` 下**全部存活进程**均完整读取了 UID、`lstart` 与环境标记（无截断/报错）且零个进程匹配原身份（属主 UID 一致、`lstart >= worker_start_time` 且含 `AGENT_BROKER_ATTEMPT_ID=<attempt_id>`）。若枚举或任一成员元数据读取失败，判为 **`unverifiable`**。
            - **`unverifiable`（无法确认）**：保守保留槽位、**禁止发信号、禁止提前释槽、禁止从 worktree 采集补丁**，记录告警待下次重试或人工介入。
            - *OS 边界声明*：macOS 无 `pidfd`，每次发信号前的身份复验为首版核心防误伤约束，但复验与按数字 PID/PGID 调用 `kill` 之间在 OS 层仍存在极小竞态窗口（单人可信开发机可接受范围）。
          - **分支 A（`worker_pgid IS NULL`，完整覆盖 `starting` 与门控前 `cancelling`）**：触发条件为 `runner_gone`、或 `status='starting'` 且（`now >= lease_expires_at` 或 `turn_deadline_at IS NOT NULL AND now >= turn_deadline_at`——与下方回收 CAS 的 `<= now` 口径严格一致；门控前尚未拉起 AI CLI，超截止即可立即接管，无需额外等待 `runner` 终止宽限）、或 `status='cancelling'` 且 `now >= cancel_requested_at + kill_grace_seconds`。
            - **发信号前的门控前回收权 CAS（与 `starting -> running` 严格互斥）**：若核验为原 `runner` 确认存活（需发信号终止），**在发送首次 `SIGTERM` 之前必须先在 `BEGIN IMMEDIATE` 事务内原子取得门控前回收权**：对超时 `starting` 行执行 `UPDATE attempts SET status='cancelling', cancel_reason='timeout', cancel_requested_at=now WHERE attempt_id=? AND status='starting' AND worker_pgid IS NULL AND (lease_expires_at <= now OR (turn_deadline_at IS NOT NULL AND turn_deadline_at <= now))`（若本就为 `status='cancelling'` 且 `worker_pgid IS NULL`，则核验状态未变化即可）。若条件更新影响 0 行（说明 `runner` 已合法赢得 `starting -> running`），**立即放弃并绝不发送任何信号**！仅在取得回收权后才向 `runner_pid` 发 `SIGTERM`，等待 `kill_grace_seconds`（自本次 `SIGTERM` 单独计时）后若仍确认存活则**再次复验 `runner_start_time`** 再发 `SIGKILL`；若核验为 `unverifiable` 则中止本次回收并保留槽位。
            - 仅在确认 **`runner_gone`**（从而 `gate_fd` 必然关闭 EOF、门控子进程绝不会 `exec` AI CLI）后，在单事务条件更新 `WHERE attempt_id=? AND worker_pgid IS NULL AND status IN ('starting','cancelling')` 落终态（`cancel_reason='user_cancel'` 落 `cancelled`，其余超时/崩溃落 `failed(timeout)`）并释放槽位与预留。
          - **分支 B（`worker_pgid IS NOT NULL`，完整覆盖 `running` 与门控后 `cancelling`）**：触发条件为 `runner_gone`、或 `status='running'` 且 **`now > turn_deadline_at + kill_grace_seconds`**（`runner` 运行监督自身在 `now >= turn_deadline_at` 发起终止）、或 `status='cancelling'` 且 `now > cancel_requested_at + kill_grace_seconds`。若核验为 `unverifiable` 则中止本次回收并保留槽位；若确认存在匹配本 `attempt_id` 的存活成员，向 `-worker_pgid` 发 `SIGTERM`；等待 `kill_grace_seconds`（自本次 `SIGTERM` 单独计时）后若仍确认存活，**发送 `SIGKILL` 前必须再次重新复验存在匹配本 `attempt_id` 的存活成员**。仅在确认 **`pgid_gone`** 后，在**同一 `BEGIN IMMEDIATE` 事务**内按 `WHERE attempt_id=? AND worker_pgid IS NOT NULL AND status IN ('running','cancelling')` 落终态（`cancelling -> cancelled`，`running -> failed(timeout)`）并释放槽位与预留。
        - **磁盘清理（`prune_artifacts`，由 `gc` 在 `reap_stale_attempts` 之后执行）**：仅清理已达终态且无未决引用的旧 worktree、日志与产物，**严格跳过所有仍存在活动尝试（`queued|starting|running|cancelling`）、未合入任务、未决 `apply_journal` 或 `conflict_manual` 的任务**。
   - **所有重 I/O（CLI 额度探测、主体核验、创建 `git worktree`、拉起子进程、读写大 diff、写日志）一律放在事务之外**。
3. **先等整个进程组清零并经归属 CAS 持久化终态，再退出触发唤醒**
   - Worker 主进程结束后，`agent-broker run` **必须先确认整个原进程组已清空（`pgid_gone`）**（若有测试子进程滞留写入，等待短暂收尾窗口后按第 2(6) 步身份核验执行 `SIGTERM -> kill_grace_seconds -> 复验 -> SIGKILL` 直至 `pgid_gone`），随后从静止的 worktree 采集候选补丁产物（`patch_sha256`、`diff --stat`），并在 `BEGIN IMMEDIATE` 事务内执行与 429 交接一致的**严格归属 CAS**（`WHERE attempt_id=? AND status='running'` 且 `turn_id == task.latest_turn_id`）：
     - **仅赢得活动态退出（影响 1 行）的一方**方可将终态、有界摘要（结论、`session_id`、改动文件、不可变补丁产物、评审单调序号 `review_seq` 与 `review_verdict`、失败分类或 `needs_input` 问题）与 `ended_at` 持久化并释放并发槽（任何进入过 `running` 的尝试，无论终态为 `completed`/`failed`/`cancelled`/`timeout`，均按 `ended_at >= snapshot.probe_started_at` 计入未对账消耗；未过门控的 `starting` 失败不计入），再将摘要打印至 stdout 并退出；
     - 若受影响行数为 0（如期间已被取消或已被 `reap_stale_attempts` 回收终结），`runner` 丢弃临时产物、**绝不覆写终态或重复释放槽位**，直接退出（若为 `cancelling` 则按取消分支条件落 `cancelled` 释槽）。
   - 提供 MCP `get_result(task_id, turn_id?)`：即使主脑因重连、取消或异常漏接后台唤醒通知，也能按轮次幂等补读结果并去重。
4. **互斥范围、取消语义、统一锁序与计时起算点**
   - **持锁范围与双向持久化互斥**：Worker 运行全程**绝不持有**文件锁或 SQLite 锁；进程间长期互斥统一靠 SQLite 持久化行状态双向约束——活动轮次（`starting|running|cancelling`）互斥同任务的 `reply_task`/`apply`/`discard`/`gc`；未决 `apply_journal`（`applying|conflict_manual`）反向互斥同任务的 `reply_task`/`run`/`discard`/`gc` 以及同仓库其余 `apply`。文件锁 `repo_lock`（`flock`）**仅在 `apply` 与 `resolve_conflict` 检查、写入工作区与 journal 提交期间短时持有**；配置文件发布锁 `config_publish_lock`（`flock`）仅在热更新读盘与发布代际期间短时持有。任何操作遵守固定锁序：**`repo_lock`（仅 `apply` / `resolve_conflict`）→ `config_publish_lock`（仅发布配置）→ SQLite `BEGIN IMMEDIATE`（事务内按 `(repo_id, task_id, session_key)` 确定性行序更新）**，确保 `cancel_task` 永不被运行中 Worker 阻塞且无死锁。
   - **取消语义**：`queued` 状态的 `cancel_task` 直接在事务内原子置 `queued -> cancelled`；`starting|running` 状态在事务内原子置 `status='cancelling', cancel_reason='user_cancel', cancel_requested_at=now`：若 `worker_pgid IS NOT NULL` 按第 2(6) 分支 B 安全回收；若 `worker_pgid IS NULL`（门控前）则由 `runner` 在 CAS 失败路径或按第 2(6) 分支 A 确认 `runner_gone` 后，统一以单事务条件更新落 `cancelled` 并释放槽位。
   - **计时起算点**：启动租约 `startup_lease_seconds`（默认 30s）自每次 `starting` 事务提交起算；整轮截止时间 **`turn_deadline_at = now + turn_timeout_seconds`（默认 900s）在该轮首个尝试提交 `running` 时固定，429 重试沿用同一 `turn_deadline_at` 不重置预算**；取消宽限与 `kill_grace_seconds`（默认 5s）分别自 `cancel_requested_at` 与首次发送 `SIGTERM` 起算。

---

## 4. 已定案的全部需求与契约

### 4.1 实时云端额度探测、均衡路由与降级决策表（在 `run` 认领时统一决策）

经本机实测，三套订阅 CLI 均提供 **0 token 消耗、返回结构化 JSON 的实时云端用量查询接口**，因此额度调度升级为**「实时云端余量为主（TTL 缓存）+ 在途预留 + 429 限流冷却兜底」**：

#### 4.1.1 CLI 实时用量探针与主体归属契约（首版三家已实测，支持按账号扩展与新驱动回落）

每个 `CliAdapter` 负责声明其支持的权限能力（`read_only`/`write`）、模型涉及的配额桶与必填/可选限制窗口，并在**白名单隔离环境**（仅透传 `PATH`/`HOME`/`USER`/`LANG`/`LC_*`/`TERM`/`TMPDIR` 等非凭据基础变量 + 该 `account.auth_isolation.env`）下执行探针、主体核验与 Worker 调用，返回可核验的 **`account_subject`**（用于绑定会话、合并同订阅账号的真实额度归属 `quota_scope_id = "<driver>:<subject_hash>:<bucket>"`）。凭据来源优先级（配置目录 vs macOS Keychain vs 环境变量）经阶段 0 实测固化；**凡无法可靠隔离多账号凭据来源的驱动，强制限制仅启用单个默认账号，拒绝启动未锁定主体的额外账号**。

| `driver`（已测版本） | 0-token 探测方式（在白名单隔离环境下执行） | 典型耗时 | 主体标识、必填窗口与产出的配额桶 |
| :--- | :--- | :--- | :--- |
| **`agy`（1.5.14）** | `agy --output-format json -p="/usage"` | ~3.0s | 主体：OAuth 邮箱（阶段 0 锁定获取路径）；单次探测刷新 `<scope>:gemini`（`gemini-5h` + `gemini-weekly`）与 `<scope>:3p`（`3p-5h` + `3p-weekly`）两个独立桶 |
| **`claude`（2.1.330）** | `claude -p --safe-mode --no-session-persistence --output-format stream-json --verbose "/usage"` | ~3.8s | 主体：`claude auth status` 的 `email`/`orgId`；必填 `weekly_all`，可选 `five_hour`（未激活窗口视为 0%）与 `weekly_scoped`；被动缓存（`passive_quota_cache`）仅在可核验归属本账号且未缺必填窗口时才允许复用 |
| **`codex`（0.171.0）** | `codex app-server --stdio` 发送 JSON-RPC `initialize` → `account/rateLimits/read` | ~0.8s | 主体：`result.accountId`；必填 `primary`（5h）、`secondary`（7d）及 `ordinaryUsageAllowed`（为 `false` 时直接硬阻断） |
| **未来新增 `driver`** | 实现统一 `probe_quota(account)` 接口；不支持云端探针时设 `probe.enabled: false` 并返回 `unknown` | 按实现 | 非主脑共享作用域自动退化为本地滚动窗口预算 + 429 冷却参与调度 |

#### 4.1.2 统一准入公式、Fail-Closed 保护、打分与预留槽规则

- **缓存、总等待预算与退避**：快照默认 TTL **180s（3 分钟）**，认领前并行刷新总等待预算 `refresh_wait_budget_seconds` 默认 **6s**（单驱动 `probe.timeout_seconds` 可覆盖，但配置校验强制要求 `<= refresh_wait_budget_seconds`）；连续探针失败进入指数退避（默认 30s 起步）。失败时若旧快照在 `stale_max_age_seconds`（默认 900s / 15 分钟）内标 `stale`，超龄标 `unknown`。
- **统一逐窗口准入公式（含本次预留 `+1` 与全终态未对账上界）**：
  - 针对每个 `quota_scope_id`，统计当前 `inflight_count`（`status IN ('starting','running','cancelling')` 的在途尝试数）与 `unreconciled_ended`（**曾进入过 `running`** 且 `ended_at >= snapshot.probe_started_at` 的已结束尝试数，涵盖 `completed`、`failed`、`cancelled`、`timeout`；未通过门控的 `starting` 失败未触发模型请求，不计入）。
  - 评估某候选 `worker` 能否接下**本次认领**时，逐适用窗口计算含本次预留的投影值：`projected_used_pct(w) = used_pct(w) + (inflight_count + unreconciled_ended + 1) * inflight_penalty_pct`。
  - 阻断判定：任一适用窗口满足 `projected_used_pct(w) >= worker_threshold(w)`（默认 5h ≥ 90%、7d ≥ 92%），或 `ordinaryUsageAllowed == false`，判为 `quota_blocked`；处于 429 冷却期判为 `cooldown`。
- **按共享作用域聚合 Fail-Closed 与粘性硬阻断（严禁别名或 `stale`/`unknown` 绕过）**：
  - **共享作用域聚合**：认领前完成主体解析后，只要映射到同一 `quota_scope_id` 的**任意配置账号**标记了 `is_planner_shared: true`，整个 `quota_scope_id` 统一继承 `planner_shared = true`，无法通过未标记别名绕过；该作用域遇到必填窗口缺失或快照进入 `unknown` 时一律 **fail-closed（停派子任务）**。
  - **粘性硬阻断与逐 Worker 阈值解封**：任一 `quota_scope_id` 一旦因云端快照触发阻断或命中 429，记录 `blocked_seq` 与 `resets_at`：**本地估算绝不能解除云端硬阻断**；对具体候选 `worker`，必须经更新鲜的云端快照（`probe_seq > blocked_seq`）确认所有适用窗口的 `projected_used_pct(w) < worker_threshold(w)`（或过了 `resets_at` 后经新探针确认），方可对该 `worker` 解除阻断。
- **均衡打分与平局规则**：
  - 在当前梯队所有具备该角色能力、通过准入且有空槽的候选 `worker` 中，计算 `effective_remaining = min_w(100 - projected_used_pct(w))`（`unknown` 且允许本地回落者用本地窗口剩余率折算）。
  - 综合得分 `score = effective_remaining * worker.weight`；得分相同时优先选最久未派发（LRU，`last_dispatched_at` 最早），仍相同则按 `worker_id` 字典序确定性打破平局。
- **联合并发槽与 `review.guaranteed_slots` 预留算法（首版范围 `0 | 1`，消除多步混合角色歧义）**：
  - 同一 `account` 下所有 `quota_bucket` / `worker` 共享 `account.max_concurrency`，单个 `worker` 同时受自身 `worker.max_concurrency`（若配置）约束。
  - **首版预留范围**：仅允许 `pools.review` 配置 `guaranteed_slots` 且合法值限定为 **`0` 或 `1`**（配置校验拒绝非 `review` 池配置该字段及超出 `{0, 1}` 的取值，确保配置与调度语义完全一致）。
  - 记 `review_inflight` 为 `review` 池当前处于 **`starting | running | cancelling`** 的在途尝试数；对任意状态 `state`，定义 `review_all_roles_runnable(state)` 为真当且仅当 **`review` 池下的每个评审角色（`plan_review` 与 `code_review`）**在 `review` 一梯队中均存在至少 1 个可通过完整准入检查（`driver.capabilities`、`worker.roles_allowed`、账号槽、Worker 槽与共享 `quota_scope_id` 投影额度）的候选 `worker`。
  - 当前待兑现预留数：**`R_eff = 1` 当且仅当 `R == 1` 且 `review_inflight == 0` 且 `review_all_roles_runnable(state_current)`；否则 `R_eff = 0`**。
  - **非 `review` 池认领时，模拟将本次尝试计入目标 `(target_account, target_worker, target_quota_scope)` 后的状态 `state_after`，须同时满足**：
    1. 全局槽：`global_in_use(state_after) <= global_max_concurrency - R_eff`；
    2. 账号、Worker 与共享额度联合可兑现性：`target_account` 与 `target_worker` 均未超上限，且当 `R_eff == 1` 时 **`review_all_roles_runnable(state_after)` 仍为真**（保证两个评审角色各自至少保留 1 个可实际派发的槽位）。
  - *注：当 `review` 一梯队此前全部阻断/冷却使 `R_eff` 临时降为 0、期间 `execution` 合法借用全局槽后，`review` 恢复时不抢占已在途编码任务，待下一个空槽释放后立即优先归还评审预留。*

#### 4.1.3 确定性梯队裁决顺序与统一错误/原因码契约

- **公开错误与候选拒绝码全集（全文 §3.2、§4.1、§4.2、§4.5 严格统一）**：
  - 调度/执行错误码：`config_error`、`safety_violation`、`auth_error`、`auth_identity_mismatch`、`account_disabled`、`permission_error`、`protocol_error`、`quota_exceeded`、`quota_blocked`、`cooldown`、`transient_rate_limit`、`concurrency_full`、`disabled`、`capability_unsupported`、`timeout`、`task_failed`。
  - 合入/任务前置错误码：`repo_apply_recovery_required`、`apply_in_progress`、`patch_mismatch`、`review_not_approved`、`conflict_manual`。
- **单梯队裁决与跨梯队降级的确定性 4 步算法（全分支穷举，消除混合拒绝原因歧义）**：
  1. **逐候选过滤定性**：对当前梯队 `k` 内每个 `worker` 计算唯一拒绝原因（或判为 `eligible`）：配置/能力过滤（`disabled` / `capability_unsupported`）→ 致命/非额度故障（`config_error` / `safety_violation` / `auth_error` / `auth_identity_mismatch` / `protocol_error`）→ 额度不可用（`cooldown` / `quota_blocked`）→ 并发满槽（`concurrency_full`）→ `eligible`。
  2. **存在可用候选**：若 `eligible` 非空，按 `effective_remaining * weight` + LRU 平局规则选出获胜者（同梯队其余候选的拒绝原因记入观测日志）。
  3. **零可用候选时的停留 vs 降级顺序（严格按以下全序，命中首条即终止判断）**：
     - (i) 本梯队任一候选触发 `config_error` 或 `safety_violation` → **立即停止，永不降级**，按严格优先级 **`config_error` > `safety_violation`** 返回错误。
     - (ii) 本梯队存在至少 1 个 `concurrency_full` 候选 **且 `fallback_on_concurrency_full == false`（默认）** → **停止并返回 `concurrency_full`**（同梯队若并存损坏节点的 `auth_error`/`protocol_error`，写入诊断详情但不静默跨梯队）。
     - (iii) 本梯队存在 `auth_error` / `auth_identity_mismatch` / `protocol_error` 候选 **且 `fallback_on_non_quota_error == false`（默认）** → **停止并返回最高优先级非额度错**（`auth_error` > `auth_identity_mismatch` > `protocol_error`）。
     - (iv) 其余全部情形（本梯队剩余拒绝原因均为可降级项：`quota_blocked` / `cooldown` / `disabled` / `capability_unsupported`，以及在 `fallback_on_concurrency_full == true` 时的 `concurrency_full` 和在 `fallback_on_non_quota_error == true` 时的 `auth_error`/`auth_identity_mismatch`/`protocol_error`）→ **降级至梯队 `k+1`**（并在结果摘要显式标注降级原因）。
  4. **全部梯队耗尽时的最终错误码优先级**：按跨已评估梯队的严格全序返回主错误码（并在结构化详情列出所有候选的拒绝原因）：
     **`config_error` > `safety_violation` > `auth_error` > `auth_identity_mismatch` > `protocol_error` > `quota_blocked` > `cooldown` > `concurrency_full` > `disabled` > `capability_unsupported`**。
- **运行期 429 冷却与重试边界**：任何尝试命中确认 429/quota 错误，赢得终态归属 CAS 的一方均须在同事务写入原 `quota_scope_id` 的冷却与 `invalidated_seq`（含不可重试的续轮或脏基线）；仅在 `turn_id == 1`、确认前次未写入或可从干净基线重启且未超 `turn_deadline_at` 时，按 §3.2 第 1 条在同一事务内原子切换新 `attempt_id` 重试（最多 1 次）；已有会话续轮（`turn_id > 1`）保持原身份不跨账号重试。

*注：同账号多桶（如 `agy_acc01:gemini` 与 `agy_acc01:3p`）额度独立计账、并发共享 `agy_acc01.max_concurrency`；不同配置账号若探测出同一真实 `(driver, account_subject)`，额度与 `is_planner_shared` 保护按同一 `quota_scope_id` 合并计账并告警。*

### 4.2 Worktree 固定基线、不可变评审产物与可崩溃恢复的 `apply` 契约

- **固定基线约束（建单锁死 OID）**：写入型任务（`implement` / `test`）仅接受存在有效 `HEAD` 且**主工作区干净**（无暂存、未暂存、未忽略的未跟踪文件）的 Git 仓库；`create_task` 时即持久化 `(repo_root, target_branch, base_oid)`，后续创建 worktree 严格基于该固定 `base_oid`。若主工作区脏，建单/启动阶段直接返回明确错误。（脏工作区快照支持留到后续迭代。）
- **只读评审绑定不可变产物**：写任务每轮完成时，Broker 生成并持久化该轮的**不可变产物**（规范化补丁、逐路径清单、`patch_sha256`、`diff --stat`），同时核验：
  - 忽略 `.gitignore` 产物，仅纳入受跟踪变更与未忽略新增文件；
  - 逐路径校验写入边界（禁止 `..` 越界、禁止指向仓库外的符号链接、禁止改动子模块指针）；
  - 核验 worktree `HEAD == base_oid`（若 Worker 违规自行 `git commit`，标记 `permission_error` 并拒绝静默合入）。
  - **`code_review` 建单绑定、全路径结清与单调结论契约**：每次发起 `code_review`（`create_task` 或 `reply_task`）**在建单事务内即向 `reviews` 表持久化绑定记录** `reviews(review_task_id, review_turn_id, source_task_id, source_turn_id, patch_sha256, verdict='pending', review_seq=NULL)`，并从不可变产物读取。**该评审轮的每一条终态路径**（正常完工、`queued` 取消、认领失败、运行中取消、或 `reap_stale_attempts` 超时回收）均须在落终态的**同一 `BEGIN IMMEDIATE` 事务内**结清其 `pending` 记录——分配严格单调递增序号 `review_seq = next_review_seq()` 并写入最终 `verdict ∈ {"approved", "changes_requested", "blocked", "failed", "cancelled"}`（若正常完工却缺失/无法解析结构化结论则记 `protocol_error` 与 `verdict='failed'`，绝不视为通过）。
  - `apply(task_id, expected_patch_sha256, require_review_match?: bool = true)`：只要 `reviews` 表中存在任意归属于 `source_task_id = task_id` 的评审记录（**评审一经发起即开启门禁**）且 `require_review_match=true`（默认），在建 journal 的 `BEGIN IMMEDIATE` 事务内以完整三元组 **`(source_task_id, source_turn_id, patch_sha256)`**（严格限定 `source_task_id = task_id AND source_turn_id = turn_id AND patch_sha256 = expected_patch_sha256`）依次核验：(1) 不存在任何 `verdict='pending'` 的在途/复审记录（防止复审 B 进行期间沿用旧批准 A，也杜绝跨任务误匹配）；(2) 按 **`ORDER BY review_seq DESC LIMIT 1`** 确定性取出该三元组的最新一条终态评审且要求其 `verdict == "approved"`；任一不满足即返回 `review_not_approved`（除非重新评审通过或显式传 `require_review_match=false` + 目标 `patch_sha256`）。
- **`apply` 崩溃恢复与真幂等契约**：
  - 绝不自动 `git commit` 或 `git push`，绝不使用 `git stash`。
  - 补丁生成与合入完整涵盖：修改、删除、未忽略新增文件、二进制文件与可执行权限位，且保持主工作区暂存区（index）不被破坏。
  - **仓库级恢复优先 + 双向互斥 + 人工冲突闭环 + 两阶段日志**：
    1. 持有目标仓库短时独占 `repo_lock`（写入期间要求无外部并发编辑）；**第一步优先查询 `apply_journal` 检查该 `repo_root` 是否存在任意未决 `status IN ('applying', 'conflict_manual')` 记录**（与 §3.2 互斥契约完全对称）：
       - 若存在**任意** `conflict_manual` 记录（无论本任务还是他任务）：立即拒绝常规 `apply`（返回 `conflict_manual` / `repo_apply_recovery_required`），必须先经人工处理并调用第 7 步 `resolve_conflict` 显式解锁；
       - 若存在**其他任务**的未决 `applying` 记录：立即拒绝当前新 `apply`（返回 `repo_apply_recovery_required`），防止在未清理的崩溃现场上叠加写入；
       - 若存在**本任务自身**的未决 `applying` 记录：**先校验本次请求的 `expected_patch_sha256`（若传入）与 `apply_journal.patch_sha256` 一致**（不匹配返回 `patch_mismatch`），随后**跳过常规「工作区必须干净」前置检查**，直接转入**第 6 步崩溃恢复**。
    2. 若本任务已处于 `applied`（或 `resolved_applied`）状态：**先核验传入的 `expected_patch_sha256`（若传入）与已提交 `apply_journal.patch_sha256` 一致**（不匹配返回 `patch_mismatch`），一致才幂等返回成功（若旧 worktree 尚未清理则顺带重试清理）。
    3. 常规新合入前置检查：重检主工作区 `target_branch`、`HEAD == base_oid`、工作区干净，并计算写入前暂存区 `pre_index_tree` 与逐路径前/后镜像。
    4. **原子建立 `apply_journal`（双向互斥闸口）**：在写入主工作区**之前**，于 SQLite `BEGIN IMMEDIATE` 事务内原子重验：(a) 本任务 `apply_status NOT IN ('applying', 'conflict_manual', 'applied', 'resolved_applied', 'resolved_aborted', 'discarded')`；(b) 待合入的 `turn_id == task.latest_turn_id` 且该轮已处于 `completed` 终态（严禁存在更新的 `queued | starting | running | cancelling` 返工轮）；(c) 该轮 `patch_sha256 == expected_patch_sha256` 且满足上述最新评审结构化 `verdict == "approved"` 约束；(d) 该 `repo_root` 无其他未决 `applying | conflict_manual` journal；全部通过后原子插入 `apply_journal(status='applying', repo_root, target_branch, base_oid, pre_index_tree, patch_sha256, per_path_hashes)` 并更新 `task.apply_status='applying'`（自此反向阻塞该任务的 `reply_task`/`run`/`discard`/`gc` 及同仓库其他 `apply`）。
    5. 执行主工作区写入；完成后在**同一 SQLite `BEGIN IMMEDIATE` 事务内原子提交** `apply_journal.status='applied'` 与 `task.apply_status='applied'`，随后将 worktree 清理作为独立可重试后置步骤执行。
    6. **崩溃后重试恢复（完整镜像判定）**：重检主工作区 `target_branch`、`HEAD == base_oid`、`current_index_tree == pre_index_tree`，且清单外无额外脏文件——
       - 清单内全部路径与前镜像（`pre_hash/pre_mode`）完全匹配 → 安全重放写入并走第 5 步原子提交；
       - 清单内全部路径与后镜像（`post_hash/post_mode`）完全匹配 → 直接在单事务内原子提交 `apply_journal.status='applied'` 与 `task.apply_status='applied'`，返回幂等成功；
       - 任何不匹配（部分写入、暂存区变化、清单外脏文件、分支或 `HEAD` 偏移）→ 在单事务内原子置 `apply_journal.status='conflict_manual'` 与 `task.apply_status='conflict_manual'`，**完整保留补丁、journal 与 worktree** 交由主脑或人处理。
    7. **人工冲突解锁闭环（`worktree_action(task_id, action="resolve_conflict", resolution="applied"|"aborted", note?)`）**：人工完成现场处理后调用；持有 `repo_lock`，核验目标任务确处于 `conflict_manual`——当 `resolution="aborted"` 时**强制核验主工作区已恢复干净**（`git status --porcelain` 为空，防止普通补丁半成品残留在工作区）并记录当前 `HEAD` 与审计备注；当 `resolution="applied"` 时记录人工确认与当前 `HEAD`/摘要。在单事务内原子将 `apply_journal` 与 `task.apply_status` 置为**任务终态** `resolved_applied`（禁止 `reply_task`/`run` 与再次写入主工作区；重复调用 `apply` 在通过第 1 步仓库级未决 journal 检查后，按第 2 步核验补丁哈希一致幂等返回既有结果）或 `resolved_aborted`（终态，禁止 `reply_task`/`run`/`apply`），解锁目标仓库并允许后续清理 worktree 或新任务合入。

### 4.3 进程组回收、执行边界与安全假设

- **安全模型显式声明（首版范围）**：本系统运行在单人可信开发机（Intel Mac）上，安全边界用于**防止模型误操作、防套娃、防误烧 Fable 额度与防破坏工作区外文件**，不作为对抗恶意仓库代码的强沙箱；首版不做独立常驻监管 daemon，Broker 自身异常崩溃后的残留进程与陈旧状态由下次命令或 `gc` 识别回收。
- **进程组管理与边界说明**：`runner` 作为组外短生命周期监督进程，通过 `start_new_session=True` 拉起内置门控子进程 `_exec-gate`（带唯一标记 `AGENT_BROKER_ATTEMPT_ID=<attempt_id>`），在 `starting -> running` CAS 成功落库 `worker_pgid`/`worker_start_time` 且门控内最终复验凭据指纹后才放行 `exec` 真实 AI CLI；超时、取消或崩溃接管回收时按 §3.2 第 2(6) 步在**每次发送信号前（含 `SIGTERM` 与宽限期后 `SIGKILL` 前）**重新核验组长或组内成员身份，确认 **`pgid_gone`** 再单事务释槽（注：在单人可信开发机模型下，不试图对抗恶意子进程主动 `setsid` 脱离进程组）。
- **防套娃与防误开 Fable（落实到启动路径与硬编码常量）**：
  1. **双重防套娃**：启动子进程时注入 `AGENT_BROKER_WORKER=1`，不仅 Broker MCP 检测到该变量返回空工具集，**`agent-broker` CLI 本身检测到该变量也直接拒绝执行建单/`run` 等调度子命令**。
  2. **子进程能力与白名单环境隔离**：隔离非必要 MCP 与原生委派能力（Claude 使用 `--strict-mcp-config` 与禁用原生 `Agent` 工具；`agy` / `codex` 按阶段 0 实测参数禁用嵌套委派）；探针、主体核验与 Worker 子进程一律按**环境变量白名单**（仅透传 `PATH`/`HOME`/`USER`/`LANG`/`LC_*`/`TERM`/`TMPDIR` 等非凭据基础变量 + 目标 `account.auth_isolation.env`）构造环境，不继承父进程其余环境变量。
  3. **代码内置 Fable 硬禁区 + 规范化校验**：禁止 Fable 的模型黑名单**硬编码在 Broker 源码常量中**（`config.yaml` 仅可追加黑名单，不可删除内置禁区）。各 Adapter 启动与 `resume` 前均须校验规范化后的目标模型 ID，禁用默认模型与隐式回退；无法锁定模型或输出中实际解析模型命中禁区的组合直接拒绝启用/立即中止。
  4. 主脑放行规则收紧校验：`agent-broker run <task_id> <turn_id>` 的参数必须匹配严格格式（如 `^[a-z0-9-]+$`），禁止使用宽泛通配符 `agent-broker run *` 以防命令拼接注入。
- **读写权限双层强制**：
  - **执行层（第一层）**：只读角色强制只读沙箱/工具集（如 `codex exec -s read-only`、Claude/AGY 只读模式与受限工具）；写入角色限定在 worktree 目录内编辑与跑测试，禁止 `sudo`、`git commit`、`git push`。任何驱动若在阶段 0 实测无法提供只读保护，则禁用其只读角色资格。
  - **校验层（第二层）**：每轮写任务结束后由 Broker 独立核验 `HEAD == base_oid` 与全部改动路径边界（见 4.2），绝不单靠提示词约束。

### 4.4 `CLAUDE.md` / `AGENTS.md` 规范继承

- **发现优先级**：沿 `workdir` 向上至 Git 根目录扫描；同目录同时存在 `AGENTS.md` 与 `CLAUDE.md` 时，以 `AGENTS.md` 为准（Neo/Codex 原生读取，不重复注入）。
- **大份 `CLAUDE.md` 处理**（参考 `websocket_pb/CLAUDE.md` 达 40 KB）：
  - 文件 <= 4 KB 时直接内联到简报头部；
  - 超过 4 KB 时不全文内联，注入其绝对路径 + 一级标题章节目录，要求 worker 按当前任务先读相关章节，并附带固定精简红线（只用编辑工具改文件、严禁无字面路径前缀的 `rm`、绝不自行 commit、流式读取大文件、报告简短）。硬性禁令仍由权限层兜底，不单靠提示词约束。

### 4.5 配置文件规格（多服务 × 多账户）、热更新与状态观测

#### 4.5.1 四层配置模型（`~/.config/agent-broker/config.yaml`）

为支撑「多服务（新 AI CLI）× 多账户（同 CLI 多订阅号）× 单账户多配额桶（如 `agy` 的 `gemini` 与 `3p`）」，配置文件采用 **`defaults` → `drivers` → `accounts` → `workers` → `pools / roles`** 分层结构，参数按「`worker` > `account` > `defaults`」就近覆盖：

```yaml
schema_version: 1

defaults:
  quota:
    ttl_seconds: 180               # 云端用量快照缓存 TTL（3 分钟）
    refresh_wait_budget_seconds: 6 # 认领前并行刷新总等待预算（单驱动超时须 <= 本值）
    probe_timeout_seconds: 6       # 默认单账号探针超时
    probe_max_concurrency: 3       # 探针独立并发上限
    probe_error_backoff_seconds: 30 # 连续探针失败退避基准
    stale_max_age_seconds: 900     # 探针失败时允许沿用旧快照的最长时效（15 分钟）
    cooldown_default_seconds: 1800 # 命中 429 且服务端未给恢复时间时的默认冷却（30 分钟）
    block_above_5h_pct: 90         # 5h 窗口硬阻断线
    block_above_7d_pct: 92         # 7d 窗口硬阻断线
    inflight_penalty_pct: 5        # 每个同 quota_scope_id 在途/未对账/本次预留任务的等效余量扣减
  execution:
    global_max_concurrency: 4
    startup_lease_seconds: 30      # starting 启动租约（自 starting 提交起算）
    turn_timeout_seconds: 900      # 整轮执行超时（自 running 提交起算）
    kill_grace_seconds: 5          # SIGTERM -> SIGKILL 宽限期（自首次发信号起算）
    log_retention_days: 3
    max_log_bytes: 10485760        # 单日志文件上限 10 MB
  safety:
    extra_forbidden_models: []     # 仅允许追加黑名单；Fable 硬禁区内置于代码常量不可通过配置解除

# 第 1 层：服务驱动（CLI 类型；新增全新 AI 时只需新增一个 Adapter + 在此声明）
drivers:
  agy:
    binary: "agy"
    enabled: true
    capabilities: ["read_only", "write"]  # 若阶段 0 某能力未通过验收，可仅移除对应能力项
    probe: { enabled: true, timeout_seconds: 6 }
    allowed_models:
      - "gemini-4-neon-high"
      - "gemini-4-neon-medium"
      - "gemini-4-argon-high"
      - "claude-opus-5-5-high"
      - "claude-opus-5-5-medium"
      - "claude-sonnet-5-5-high"
  claude:
    binary: "claude"
    enabled: true
    capabilities: ["read_only", "write"]
    probe: { enabled: true, timeout_seconds: 6 }
    allowed_models:
      - "claude-opus-5-5"
      - "claude-sonnet-5-5"
  codex:
    binary: "codex"
    enabled: true
    capabilities: ["read_only", "write"]
    probe: { enabled: true, timeout_seconds: 6 }
    allowed_models: []             # 空表示仅受内置与追加模型黑名单约束
  # 示例：未来扩展新 AI CLI（若无云端探针设 probe.enabled: false，自动走本地窗口 + 429 冷却）
  # gemini_cli:
  #   binary: "gemini"
  #   enabled: false
  #   capabilities: ["read_only", "write"]
  #   probe: { enabled: false }

# 第 2 层：账户实例（同服务可配任意多个独立账号；新增账号纯改配置、零代码改动）
accounts:
  agy_acc01:
    driver: "agy"
    enabled: true
    label: "Google/AGY 账户 01"
    auth_isolation:
      mode: "default"              # 使用默认 ~/.gemini/antigravity-cli
    max_concurrency: 2
    quota_overrides:
      gemini:                      # 可按 bucket 精细覆盖
        block_above_7d_pct: 90     # 若 Neon 也当主脑，为 Gemini 桶多留安全边际
      3p:
        block_above_7d_pct: 95     # 3P 桶专供 Subagent，可更充分使用

  claude_acc01:
    driver: "claude"
    enabled: true
    label: "Anthropic Max 账户 01（与 Fable 主脑共享额度）"
    is_planner_shared: true
    auth_isolation:
      mode: "default"              # 使用默认 ~/.claude
    passive_quota_cache: "~/.cache/claude_usage/rate_limits.json"  # 严格绑定到本账号
    max_concurrency: 2
    quota_overrides:
      default:
        block_above_7d_pct: 88     # 保护主脑，更早停派 Opus 子任务

  codex_acc01:
    driver: "codex"
    enabled: true
    label: "Codex 账户 01"
    auth_isolation:
      mode: "default"              # 使用默认 ~/.codex
    max_concurrency: 2

  # 示例：同服务扩展第二个独立账号（独立目录 + 独立并发 + 独立阈值，不共享被动缓存）
  # claude_acc02:
  #   driver: "claude"
  #   enabled: true
  #   label: "Anthropic 账户 02（纯 Worker）"
  #   is_planner_shared: false
  #   auth_isolation:
  #     mode: "isolated"
  #     env:
  #       CLAUDE_CONFIG_DIR: "~/.claude-acc02"
  #   passive_quota_cache: null    # 严禁复写/串读主账号缓存
  #   max_concurrency: 2
  #   quota_overrides:
  #     default:
  #       block_above_7d_pct: 95
  #
  # codex_acc02:
  #   driver: "codex"
  #   enabled: true
  #   auth_isolation:
  #     mode: "isolated"
  #     env:
  #       CODEX_HOME: "~/.codex-acc02"
  #   max_concurrency: 2

# 第 3 层：Worker 调度单元（quota_key = "<account>:<quota_bucket>"）
workers:
  neo_acc01:
    account: "agy_acc01"
    quota_bucket: "gemini"         # quota_key = agy_acc01:gemini
    model: "gemini-4-neon-high"
    enabled: true
    weight: 1.0
  agy_opus_acc01:
    account: "agy_acc01"
    quota_bucket: "3p"             # quota_key = agy_acc01:3p（与 gemini 桶完全独立）
    model: "claude-opus-5-5-high"
    enabled: true
    weight: 1.0
  opus_acc01:
    account: "claude_acc01"
    quota_bucket: "default"        # quota_key = claude_acc01:default
    model: "claude-opus-5-5"
    enabled: true
    weight: 1.0
  codex_acc01:
    account: "codex_acc01"
    quota_bucket: "default"        # quota_key = codex_acc01:default
    model: "gpt-6.2-sol"           # 阶段 0 已实测锁定
    enabled: true
    weight: 1.0
  # 示例：启用 claude_acc02 后，只需加一条 worker 并放入 pools.execution.tiers[0]
  # opus_acc02:
  #   account: "claude_acc02"
  #   quota_bucket: "default"
  #   model: "claude-opus-5-5"
  #   enabled: true
  #   weight: 1.2

# 第 4 层：角色映射与多梯队能力池
roles:
  explore:     { pool: "execution", mode: "read_only" }
  implement:   { pool: "execution", mode: "write" }
  test:        { pool: "execution", mode: "write" }
  plan_review: { pool: "review",    mode: "read_only" }
  code_review: { pool: "review",    mode: "read_only" }

pools:
  execution:
    fallback_on_non_quota_error: false
    fallback_on_concurrency_full: false
    tiers:
      - name: "primary"
        strategy: "remaining_weighted"
        workers: ["neo_acc01", "agy_opus_acc01", "opus_acc01"]  # 扩展新账号/新 AI 直接追加于此
      - name: "fallback"
        strategy: "remaining_weighted"
        workers: ["codex_acc01"]
        announce_fallback: true    # 触发本梯队时在摘要显式标注降级原因
  review:
    fallback_on_non_quota_error: false
    fallback_on_concurrency_full: false
    guaranteed_slots: 1            # 为评审池保留至少 1 个第一梯队并发槽，禁止被其他池兜底占满
    tiers:
      - name: "primary"
        strategy: "remaining_weighted"
        workers: ["codex_acc01"]
      - name: "fallback"
        strategy: "remaining_weighted"
        workers: ["agy_opus_acc01", "neo_acc01", "opus_acc01"]
        announce_fallback: true
```

#### 4.5.2 作用域优先级、多账户隔离与配置原子校验规则

- **作用域与覆盖优先级**：
  - 账户级参数（`auth_isolation`、`max_concurrency`、`is_planner_shared`、`passive_quota_cache`）归 `accounts`；探针开关与单次超时按 `driver.probe > defaults.quota`（且校验 `driver.probe.timeout_seconds <= defaults.quota.refresh_wait_budget_seconds`）；额度阻断线按 `worker.quota_overrides > account.quota_overrides.<bucket> > defaults.quota`；权重、单 Worker 并发上限与角色限定归 `workers`。
  - **三级生效开关**：任一 `worker` 可被调度当且仅当 `driver.enabled && account.enabled && worker.enabled`。
- **凭据隔离与防串账硬校验**（加载与热更新前原子校验，任一条不通过即整份拒绝并保留上一有效版本）：
  1. `schema_version` 合法；使用严格解析器**拒绝重复 YAML 键**与**拒绝未知字段**；校验全部数值范围（`0 < block_pct <= 100`、`weight > 0`、`max_concurrency >= 1`、`ttl_seconds > 0`、`driver.probe.timeout_seconds <= refresh_wait_budget_seconds`）。
  2. 引用与角色能力闭环：`roles -> pools -> workers -> accounts -> drivers` 闭合有效；`worker.quota_bucket` 必须属于其 `driver` 声明的合法桶集合；路由时按 `roles[role].mode in driver.capabilities`（及 `worker.roles_allowed`）过滤候选，校验要求**每个已配置角色在其所属池内至少有 1 个启用且具备对应 `mode` 能力的候选 `worker`**（允许某驱动仅启用 `write` 而保留其写入能力，不与同池只读角色冲突）；首版**仅允许 `pools.review` 配置 `guaranteed_slots` 且取值限定为 `0` 或 `1`**（拒绝其他池声明预留或取值 `> 1`），且当取 `1` 时须满足 `1 < global_max_concurrency` 且 `review` 一梯队对 `plan_review` 与 `code_review` 均有可用候选。
  3. 禁区校验：所有 `worker.model`（规范化后）均不得命中内置 Fable 硬禁区及 `extra_forbidden_models`，且当 `driver.allowed_models` 非空时必须在白名单内。
  4. **防跨账号碰撞**：对所有默认目录与隔离目录执行 `realpath` 规范化；同一 `driver` 下不得有两个启用账号解析到相同的配置/数据目录，也不得共用同一个 `passive_quota_cache` 文件路径。
  5. **无明文密钥原则**：`config.yaml` 权限须为 `0600`，严禁写入明文 OAuth Token 或 API Key；仅允许配置本地隔离目录路径或环境变量名引用。
- **扩展承诺**：
  - **新增已有 AI 的新账号**：在本机对应隔离目录完成一次 CLI 登录，在 `config.yaml` 新增 `account` + `worker` 并加入 `pools`，**零代码改动、热更新即时生效**。
  - **新增全新 AI CLI**：实现统一 `CliAdapter`（`probe_quota` / `run_turn` / `classify_error` / 声明支持桶与能力）并注册到 Adapter Registry，再在 `config.yaml` 声明 `driver` / `account` / `worker`，状态机、SQLite、路由核心与 MCP 层**零改动**。

#### 4.5.3 跨进程配置代际、失败分类与日志磁盘管理

- **跨进程共享配置代际与锁内重读发布**：热更新或首次加载配置时，先获取独占文件锁 `config_publish_lock`（`flock`），**在持锁期间重新从磁盘读取 `config.yaml`** 并完成 4.5.2 全部校验，随后在 SQLite `BEGIN IMMEDIATE` 事务内仅当内容哈希 `config_hash != existing.config_hash` 时递增 `config_generation` 并写入规范化快照（彻底杜绝同 `mtime` 冲突或慢读者以旧文件反盖新代际）。认领事务与探针回写均严格核验当前有效代际。配置变更后（如删除/禁用某账号或下调并发上限）：**已处于 `starting`/`running` 的在途尝试不受打断**，仍按启动时代际正常收尾；新认领立即按新代际生效；对已禁用/删除账号发起 `reply_task` 时显式返回 `account_disabled` 错误（安全黑名单模型一律立即拒绝）。
- **失败分类与观测**：采用 4.1.3 统一公开错误/原因码契约（调度/执行错误含 `config_error` / `safety_violation` / `auth_error` / `auth_identity_mismatch` / `account_disabled` / `permission_error` / `protocol_error` / `quota_exceeded` / `quota_blocked` / `cooldown` / `transient_rate_limit` / `concurrency_full` / `disabled` / `capability_unsupported` / `timeout` / `task_failed`；合入前置错误含 `repo_apply_recovery_required` / `apply_in_progress` / `patch_mismatch` / `review_not_approved` / `conflict_manual`）；`engine_status(refresh?: bool)` 动态遍历所有已配置的 `worker` / `quota_scope_id`，输出其 `account`、`account_subject`、`driver`、`capabilities`、`planner_shared`（按作用域聚合）、各窗口实时使用率与 `observed_at`/`probe_seq`、重置时间、快照新鲜度（`fresh` / `stale` / `unknown`）、最后探针失败原因、在途与未对账消耗、当前准入结论与拒绝原因、冷却截止时间，以及 `review` 池配置的 `guaranteed_slots`（`0|1`）与当前实际可兑现容量 `R_eff`。
- **状态与日志管理**（适配 Mac 磁盘紧张）：
  - 统一存放于 `~/.local/state/agent-broker/`（`state.db`、`artifacts/<task_id>_t<turn_id>/` 不可变补丁产物与 `logs/<task_id>_t<turn_id>_a<attempt_id>.log`，带独立标识且权限 `0600`，设单文件体积上限避免爆盘）。
  - 提供 `agent-broker watch` / `agent-broker tail <task_id>` 实时查看进度。
  - `apply` / `discard` 成功后立即删除对应 worktree；`gc` 先执行 `reap_stale_attempts` 接管回收崩溃孤儿尝试（释放槽位），再执行 `prune_artifacts` 清理磁盘——后者严格跳过所有存在活动尝试（`queued|starting|running|cancelling`）、未合入任务、未决 `apply_journal` 或 `conflict_manual` 的任务；常规日志与已完成产物默认保留 **3 天**，但**明确豁免所有未合入任务、活动任务、未决 `apply_journal`、`conflict_manual` 及仍被评审记录引用的补丁产物与日志**。

### 4.6 双主脑防误开 Hook 策略

- **Claude（Fable）端**：配置 `PreToolUse` Hook 拦截原生 `Agent` tool，强制引导改用 `agent-broker`。
- **Neon（`agy`）端**：配置全局规则与 Hook 拦截原生 `invoke_subagent`，确保换主脑后调度口径统一；仅在受信任的 Planner 配置中支持调试放行开关。

### 4.7 技术栈与代码组织

- **语言与环境**：**Python 3.12+**（通过 `uv` 在 `~/Proj/mcp/.venv` 管理独立环境），核心依赖：官方 `mcp` Python SDK（`FastMCP`）、`PyYAML`、`pytest`。
- **结构原则**：决策逻辑（状态机、路由与额度决策表、配置校验、规范扫描）写成纯函数核心，**核心层、SQLite 与 MCP 工具严禁出现硬编码厂商/账号枚举**，单测逐条钉死；CLI 驱动通过统一 `CliAdapter` 协议与 Adapter Registry 插件化注册，MCP / CLI / SQLite / Git / Subprocess Adapter 仅作薄外壳。

---

## 5. 阶段 0（开工前实测门槛）与验收条件

> **阶段 0 实测已完成并锁定**，详见 [STAGE0_CONTRACT.md](STAGE0_CONTRACT.md)（三家 CLI 隔离、只读/写入沙箱、模型锁定、`resume`、防套娃与 macOS `ps eww` 均已在本机实测通过；仅剩阶段 1 开工前安装 `uv`/Python 3.12 及联调期在 Claude Code TUI 中补跑一次交互式唤醒确认）。

在进入阶段 1 正式编码前，必须在本台 Intel Mac 上先完成以下实测并记录锁定结果（任一已启用驱动若无法满足身份、模型锁定或权限约束，则禁用其对应能力后再验收）：

1. **三套 CLI 契约与多账号身份实测**：三家 0-token 实时用量探针已在本机实测锁定（见 4.1.1，对应 `agy 1.5.14`、`claude 2.1.330`、`codex 0.171.0`）；阶段 0 剩余需实测锁定：
   - 非交互执行、显式模型锁定（禁用默认回退，实测验证 `agy_opus` 与 `opus` 绝不落回 Fable）、只读/写入沙箱、嵌套委派禁用（含 `AGENT_BROKER_WORKER=1` 下防调 Broker CLI 与外部原生委派），以及**验证启用驱动的 Worker 及其常见子进程保留 `AGENT_BROKER_ATTEMPT_ID` 环境标记且在 macOS 下可持续识别进程组身份**；
   - 结构化 JSON 输出、`session_id` 提取与 `resume` 续接命令；
   - **双账号目录隔离与真实身份/固定凭据绑定验证**（`CODEX_HOME`、`CLAUDE_CONFIG_DIR`、`agy` 独立数据目录 + 凭据来源优先级与 macOS Keychain 行为实测 + 覆盖单默认账号与隔离多账号的 `account_subject`/固定凭据快照绑定验证 + **注入「复验后、CLI 取凭据前」切换账号实测，通过标准为「错误主体零模型请求发出」**；凡既无法固定有效凭据来源、又无法在首个模型请求前确认实际主体的驱动或执行路径，阶段 1 禁用该执行路径）。
2. **双主脑自动唤醒实测**：分别在 **Claude Code** 与 **Antigravity（`agy`）** 中验证后台命令在主脑空闲、继续对话、被取消时的完成通知与自动唤醒行为；确认任何一端若存在边界情况，立即记录对应的 `get_result` 兜底策略。
3. **关键边界与故障注入验收设计（阶段 1 必过自动化测试套件）**：
   - **(a) 状态机与启动/取消故障注入**：并发 4 次 `run` + `reply_task` 必填 `expected_turn_id` 竞态 + 跨账号会话身份变更拒接 + 在 `starting`/`running`/`cancelling` 各窗口强杀 runner 后的零孤儿进程与零槽位泄漏回收测试 + **分支 A 回收器与 `starting -> running` CAS 租约边界交错测试（同时覆盖 `runner` 先赢不误杀，以及回收 CAS 先赢时的零模型请求与单次释槽）** + **429 重试在启动准备期耗尽 `turn_deadline_at` 时零模型请求发出测试**；
   - **(b) Worktree 与 `apply` 崩溃恢复**：固定 `base_oid` + 新增/删除/二进制/权限位/路径越界与私自 commit 拦截 + 不可变评审产物 `(source_task_id, source_turn_id, patch_sha256)` 绑定（含**已批准补丁遇在途 `pending` 复审时拒绝 `apply`** 与跨任务同补丁隔离） + **在 Git 写入后、`applied` 落库前强杀并重跑恢复**（前镜像重放 / 后镜像补记 / 混合态保留转人工）；
   - **(c) 额度路由、预留槽与乱序防护**：探针解析、跨进程租约去重、迟到快照不覆盖 429 `invalidated_seq`（含**不可重试的 429 仍写入原作用域冷却并挡住迟到探针**）、主脑共享作用域聚合 fail-closed 与粘性硬阻断、**全局槽打满时 `review.guaranteed_slots` 准入保护**、多账号/多桶 `quota_scope_id` 路由与降级矩阵逐行单元测试；
   - **(d) 配置校验与热更新**：重复 YAML 键/未知字段/未知桶/路径碰撞/内置 Fable 禁区防绕过，以及 `config_generation` 切换不打断在途尝试测试。
