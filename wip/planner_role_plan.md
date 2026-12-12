# `agent-broker` 新增 `planner` 角色计划

## 第 1 部分：目的、方向与逻辑步骤（已由用户确认）

### 目的
为 `agent-broker` 新增一个独立的 `planner` 子代理角色，专门在用户明确要求时协助完成“两段式计划”的其中一段；默认禁止主对话自动调用，保持主对话本身作为 Planner 的原则一致性。

### 方向与硬约束
1. **调用触发**：`planner` 默认不调用、禁止主对话自动调用，**必须由用户明确要求时**才能发起。
2. **模型与档位**：
   - 模型只能是 **Fable**（`claude-fable-5-2`，思考档位 `high`）或 **Neon**（`gemini-4-neon-high`）。
   - **必须由用户显式指定模型**，不允许走默认路由（不传 `worker` 或传非 Fable/Neon 模型一律拒绝）。
   - Fable 仅对 `planner` 角色放开；`explore`、`review`、`implement`、`test` 依然代码层硬禁 Fable。
3. **额度限制**：`planner` **无视任何预留线**（忽略 AGY-G / Claude 主对话动态与静态预留，仅在云端已达 100% 用尽或 429 时停派）。
4. **隔离工作区**：`planner` 使用独立 `git worktree`（`RoleMode.WRITE`），但放宽创建前提不要求主工作区完全干净（`require_clean=False`），让 Planner 可以在隔离工作副本里自由读代码、写临时研究/验证脚本、写计划草稿，绝不污染当前工作目录。
5. **单一职责与拒执行红线**：
   - 计划固定分两部分：第 1 部分（目的、思考方向、做事方向、逻辑步骤/逻辑伪代码，抛开代码）与第 2 部分（严格遵守第 1 部分逻辑步骤的纯技术代码细节）。
   - 每次调用 `planner` 必须二选一指定 `plan_stage`：
     - `part1_logic`：只在目的与方向明确的前提下补全第 1 部分的逻辑步骤（不写代码细节）。
     - `part2_tech`：严格沿第 1 部分逻辑步骤编写第 2 部分的纯技术细节（不改第 1 部分）。
   - 若目的或方向不完整，Planner **必须直接拒绝执行**并列出缺失项；严禁一次同时做两项职责。
6. **旧会话兼容**：将 `planner` 角色、池与 Fable/Neon planner worker 放在独立扩展配置 `~/.config/agent-broker/planner_policy.yaml` 中叠加加载，不修改 `~/.config/agent-broker/config.yaml` 中任何旧 MCP 进程不认得的字段/模型，确保已运行的旧 `agent-broker-mcp` 零报错。

### 逻辑步骤
1. **配置与安全模型层**：扩展 `is_model_forbidden(..., allow_fable=False)`，仅在 `planner` 角色下放行 Fable；新增 `apply_planner_policy()` 从 `planner_policy.yaml` 热加载 `planner` 角色、池与 `fable_planner_acc01` / `neo_planner_acc01`。
2. **数据库与接口层**：`tasks` 表增加 `plan_stage` 列；`create_task`（MCP + `BrokerService`）支持 `plan_stage` 参数，并在 `role == "planner"` 时强校验必填 `plan_stage`（`part1_logic` | `part2_tech`）与必填 `worker`（仅限 Fable / Neon），允许主工作区非干净创建隔离 worktree。
3. **路由与执行层**：`route_turn` 在 `role == "planner"` 时强制校验显式指定的 `worker` 属于 `planner` 池、禁止默认路由、支持 `fable` / `neon` 别名、无视所有预留线；`adapter.parse_output` 仅在 `role == "planner"` 时传 `allow_fable=True`；`_build_full_prompt` 自动注入 Planner 职责规范与拒执行红线。
4. **状态栏与显示层**：`tmux_status.py` 增加 `ROLE_SHORT["planner"] = "计划"`；确保 `fable_planner_acc01` 存在时不破坏 `Fable` 进度条位置、不破坏 `Claude` 联动 Fable 预留与窄版 `(F ...)` 显示，也不拉低 `AGY-G` 主对话 30% 预留显示。
5. **实机配置与文档规则**：写入 `~/.config/agent-broker/planner_policy.yaml`（0600），跑通全套单测与实机配置验证，更新 `PLANNER_GUIDE.md`、`README.md`、全局 `GEMINI.md` / `CLAUDE.md` 与共享规则 `02_execution_and_git.md`（写明 `planner` 必须由用户显式要求、禁止主对话自动调用）。

---

## 第 2 部分：执行技术细节（已吸收 R1 双路审核全部 5 项 P1 与关键 P2）

### T1 — 安全模型与 `planner_policy.yaml` 叠加加载
- **`src/agent_broker/models.py`**：
  - `is_model_forbidden(model: str, extra_forbidden: tuple[str, ...] = (), *, allow_fable: bool = False) -> bool`：当 `allow_fable=True` 时跳过内置 `BUILTIN_FORBIDDEN_MODEL_PATTERNS`（仍检查 `extra_forbidden`）；默认 `allow_fable=False` 保持全部现有调用方严格禁 Fable。
  - 新增常量 `PLANNER_STAGES = frozenset({"part1_logic", "part2_tech"})`。
- **`src/agent_broker/config.py`**：
  - 新增 `apply_planner_policy(config: BrokerConfig, config_path: Path) -> BrokerConfig`（支持 `AGENT_BROKER_PLANNER_POLICY` 环境变量，默认 `config_path.parent / "planner_policy.yaml"`）。
  - 严格白名单与原子叠加：
    - 顶层仅允许 `enabled`、`workers`；`enabled: false` 或文件不存在时原样返回 `config`。
    - 每个 worker 必须是 `claude`（模型须匹配 `claude-fable-*`、`quota_bucket: "fable"`、`effort` 默认 `"high"`）或 `agy`（模型须匹配 `gemini-*-neon-*`、`quota_bucket: "gemini"`），且至少包含 1 个有效 worker。
    - 仅在内存中为 `claude` driver 的 `allowed_models` 叠加所声明的 Fable 模型（绝不修改主 `config.yaml`）。
    - 为每个 planner worker 强制附加 `roles_allowed=("planner",)` 与无预留覆盖：`QuotaOverride(block_above_5h_pct=100.0, block_above_7d_pct=100.0, max_reserve_pct=0.0, max_reserve_5h_pct=0.0, inflight_hold_5h_pct=0.0, inflight_hold_7d_pct=0.0)`。
    - 将 planner worker、role `planner`（`RoleMode.WRITE`）、pool `planner` 一律追加到字典末尾（不影响 `engine_status` 原有首角色选择）。
- **`src/agent_broker/runner.py`（`load_config`）**：
  - 在 `apply_tier_schedule` 之后调用 `apply_planner_policy`，像 `tier_schedule` 一样用 `try/except ConfigValidationError` 降级为 warning（原子回退原配置，防止坏策略文件拖垮旧进程或 tmux 状态栏）。

### T2 — DB 迁移、创建任务校验与 MCP 接口
- **`src/agent_broker/db.py`**：
  - 增量迁移 `tasks` 表新增可空 `plan_stage TEXT` 列（旧 MCP 写显式列名不受影响）。
  - `create_task(...)` 接收并持久化 `plan_stage: str | None = None`。
  - `claim_attempt`（`db.py:1176`）sticky 分支同步传入 `requested_worker=req_worker`（修复 R1 P1-1/P1-2：`reply_task` 第 2 轮不再因缺少 `requested_worker` 失败）；并在 `role_name not in config.roles` 时返回优雅的 `CONFIG_ERROR`（替代 `KeyError`）。
- **`src/agent_broker/runner.py`（`create_task` & `_run_turn_impl`）**：
  - `create_task` 新增参数 `plan_stage: str | None = None`。
  - 当 `role == "planner"`：
    - 强制 `plan_stage in PLANNER_STAGES`，否则抛 `CONFIG_ERROR`。
    - 强制 `clean_worker` 非空，并通过 `resolve_planner_workers(config, clean_worker)` 立即解析为规范 `worker_id`（`fable` → `fable_planner_acc01`，`neon` → `neo_planner_acc01`，或精确 `worker_id`），将规范 `worker_id` 写入 `tasks.requested_worker`（修复 R1 P1-2：下游 `_accounts_to_refresh`、sticky 续轮、`run --worker` 全链路拿到规范 `worker_id`）。
    - `inspect_repo_baseline(wd, require_clean=(rcfg.mode == RoleMode.WRITE and role != "planner"))`。
  - 当 `role != "planner"`：若误传非空 `plan_stage` 抛 `CONFIG_ERROR`；若传 `worker` 且经 `resolve_requested_workers(..., role_name=role)` 无非 planner 候选则拒绝。
  - `_run_turn_impl` 处理 `--worker` 时，若 `task["role"] == "planner"` 用 `resolve_planner_workers` 规范化并拒绝非 planner worker。
  - `_accounts_to_refresh`：当 `fable` bucket 仅在被动缓存回退缺失时不强制死循环重探测（仅在主动请求 `planner` 或 `force=True` 或主桶到期时探测 `claude_acc01`）。
- **`src/agent_broker/mcp_server.py`**：
  - `create_task` 增加可选参数 `plan_stage: str | None = None`，docstring 写明 `planner` 仅限用户显式要求时调用，必传 `worker`（`fable`/`neon`）与 `plan_stage`（`part1_logic`/`part2_tech`）。

### T3 — 路由硬拦截、全 Adapter 兼容与 Prompt 注入
- **`src/agent_broker/router.py`**：
  - 新增 `resolve_planner_workers(config, requested_worker)`：支持 `"fable"`、`"neon"` 别名及 `planner` 池内精确 `worker_id`；不接受其他池/驱动名。
  - `resolve_requested_workers(config, requested, *, role_name=None)`：当 `role_name != "planner"` 时**强制剔除** `roles_allowed == ("planner",)` 的 worker（修复 R1 P1-1/P1-4：`--worker agy`/`--worker claude` 绝不会选到无预留线的 planner worker）。
  - `_evaluate_worker_base`：
    - **双向强制隔离（无视 `explicit_override`）**：`role_name != "planner"` 且 `worker.roles_allowed == ("planner",)` 一律拒绝（`CAPABILITY_UNSUPPORTED`）；`role_name == "planner"` 且 `worker_id` 不在 `planner` 池一律拒绝（`CAPABILITY_UNSUPPORTED`）。
    - `is_model_forbidden(..., allow_fable=(role_name == "planner"))`。
    - 当 `role_name == "planner"`：豁免 `is_planner_shared` 缺快照 fail-closed 与账户级 `sticky` hard-block（429 冷却仍由 `cooldowns` 独立生效），有云端快照时只按 worker 覆盖阈值 `100.0%` 判定。
  - `route_turn`：当 `role_name == "planner"` 且 `requested_worker` 为空时直接返回 `CONFIG_ERROR`（禁止默认路由）。
- **`src/agent_broker/adapters/base.py` 与全部 5 个 adapter（`claude.py`、`agy.py`、`codex.py`、`minimax.py`、`kimi.py`）**：
  - `parse_turn_output` 统一新增可选关键字参数 `allow_fable: bool = False`（修复 R1 P1-3：避免 Neon planner 调 `agy.parse_turn_output` 抛 `TypeError`）。
  - `claude.py:544` 传 `allow_fable=allow_fable` 给 `is_model_forbidden`；`runner.py` 仅在 `task["role"] == "planner"` 时传 `allow_fable=True`。
- **`src/agent_broker/runner.py`（`_build_full_prompt`）**：
  - 为 `role == "planner"` 注入 `### Planner Role Contract & Guardrails`：
    1. 两段式计划背景（第 1 部分：目的/方向/逻辑步骤，抛开代码；第 2 部分：严格遵守第 1 部分的纯技术细节）。
    2. **拒执行红线**：开工前先查「目的」和「方向」是否完整，任一缺失/含糊立即拒绝执行并列出缺什么。
    3. **单一职责硬约束**：严格绑定本次 `plan_stage`（仅 `part1_logic` 或仅 `part2_tech`，禁止同时做两项）。
    4. **隔离 worktree 与脏工作区说明**：注明 `repo_root` 绝对路径（只读参考，并附 `git status --porcelain` 脏文件清单，防止 `part2_tech` 漏看主仓未提交的第 1 部分计划文件）；说明当前目录为隔离 worktree（可自由写临时研究/验证脚本与草稿，禁止直接写 `repo_root`、禁止 `git commit`、禁止跨 worktree 软链；最终回复须包含完整计划正文或清晰交付路径）。

### T4 — tmux 状态栏零回归与全面测试
- **`src/agent_broker/tmux_status.py`**：
  - `ROLE_SHORT["planner"] = "计划"`。
  - `_build_entries`：当 `display_quotas` 中已有同账号的 `("claude", "fable")` 时，在 `workers` 循环中跳过 `("claude", "fable")`（修复 R1 P2-7：让 `Fable` 进度条保持原位紧跟 `Claude`，`Claude` 联动 Fable 预留与窄版 `(F ...)` 100% 不受影响，`AGY-G` 保持 `max(30%, 0%) = 30%` 预留色，`Codex` 保持整段深蓝）。
- **新增专项测试 `tests/test_planner_role.py`**：
  1. `planner_policy.yaml` 加载、坏配置降级 warning、旧 `config.yaml` 零污染；
  2. `role="planner"` 缺 `worker` / 非 Fable-Neon 拒收、`worker="fable"`/`"neon"` 归一化存规范 `worker_id`；
  3. 非 `planner` 角色（含 `--worker agy`、`--worker claude`、`--worker fable_planner_acc01`、`--worker neo_planner_acc01`）绝不会选到 planner worker，也绝不放行 Fable；
  4. `planner` 在 `AGY-G` 76%（含账户级 sticky）与 `Fable` 95% 时照常放行，仅在 100% 用尽或 429 冷却时停派；
  5. `reply_task` 第 2 轮粘性续跑成功（验证 R1 P1-1/P1-2 修复）；
  6. `plan_stage` 必选校验与 `part1_logic` / `part2_tech` prompt 注入校验（含拒执行红线与脏文件清单）；
  7. 主工作区脏时仍可为 `planner` 拉起隔离 worktree；
  8. `claude.parse_turn_output` 与 `agy.parse_turn_output` 在 `allow_fable=True/False` 下均无 `TypeError` 且 Fable 安全门生效；
  9. `tmux_status` 验证 `ROLE_SHORT["planner"] == "计划"`、`Fable` 位置不变、`AGY-G` 30% 预留、`Claude` Fable 联动预留与 `Codex` 深蓝均零回归。

### T5 — 本机配置与文档规则更新
- 写入 `~/.config/agent-broker/planner_policy.yaml`（权限 `0600`），实测 `agent-broker status` 与模拟路由验证。
- 更新 `PLANNER_GUIDE.md`、`README.md`、全局 `~/.gemini/config/GEMINI.md`、`~/.claude/CLAUDE.md` 与 `01_shared_headers/rules/02_execution_and_git.md`（同步 3 仓）：明确 `planner` 必须由用户显式要求调用、禁止主对话自动调用、必选 Fable/Neon 与单一职责 `plan_stage`、旧 MCP 会话需重启才能使用 `planner`。

---

### 双路审核记录（R1）
- **收敛趋势**：R1（`MiniMax-M4` + `claude-opus-5-5` 双路并行）：**0 P0 / 5 P1 / 9 P2** → 全部 5 项 P1 与关键 P2 已全部吸收进上述 R2 技术细节，并将在实现后以全套单测钉死。
