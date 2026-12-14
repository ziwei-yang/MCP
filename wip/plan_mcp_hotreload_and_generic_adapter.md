# Plan (Rev 2): Thin Stateless-Dispatch MCP Shell + Generic `anthropic_compat` Adapter (with DeepSeek / Bailian / Volcengine Presets)

## Part 1 — 目的、方向与逻辑步骤

### 1. 目的
解决两个反复出现的运维痛点：
1. **彻底告别「升级 `agent-broker` 或加新模型时要重启旧对话」**：把 `agent-broker-mcp` 改成外层常驻薄壳 + 每次工具调用走独立无锁子进程（stateless subprocess dispatch），外层 stdio 管道永不断连，内层每次自动加载磁盘上最新的 `src/agent_broker/` 代码（包括新 adapter、新调度规则、bug 修复）。
   * *边界说明*：外层 `mcp_server.py` 的 `@mcp.tool()` 入参 schema 或工具增删仍需重启 MCP 客户端才能刷新工具清单；其余所有后端逻辑、驱动、路由、调度和修 bug 均可 100% 免重启热生效。
2. **新增任意 Anthropic 兼容模型不再需要写 Python 代码**：抽象通用的 `AnthropicCompatAdapter`，并预先注册主流国产厂商驱动（`anthropic_compat`、`deepseek`、`bailian`、`volcengine`），配合独立 `tmux_status` 配色、模型家族识别、`log_usage` token 解析和参考价格映射；以后接入新模型只需改本机 `config.yaml` 和放 `api_key` 文件即可开跑。
3. **顺带收口 commit `29cf1e8` 的 3 项小优化**：`account_schedule.yaml` 拼错账号名时追加 warning 且不覆盖 `last_good`、拒绝显式空列表 `days: []`（仅省略或 `null` 表示 7 天）、以及 `last_good` 原子写临时文件名附加线程 ID + `cancel_task` 容忍坏调度文件。

### 2. 思考方向
* **无锁短命子进程派发（Stateless Subprocess Dispatch）**：
  * 完全不引入 Python 锁（遵守「不经批准不引入锁」原则），多线程并发 MCP 工具调用各自启动独立短命子进程，并发安全由 SQLite WAL 原生保证。
  * 无常驻后端子进程僵死/内存泄漏/部分重载问题；实测 `import agent_broker.runner` 仅 ~150–260ms（严禁后端 `import mcp_server` 以避免多花 650–700ms 加载 MCP SDK）。
  * 保留 `create_mcp_server(service=svc)` 进程内直调模式，既有单测 100% 零改动高速通过；仅生产 `service is None` 走子进程派发。
* **`source="local_window_only"` 哨兵快照机制**：
  * 无云端额度 API 的兼容驱动在 `probe_quota` 中返回 `QuotaSnapshot(windows={}, ordinary_usage_allowed=True, source="local_window_only", ...)`，同时解决三个问题：
    1. 写入 `quota_snapshots.observed_at` 使 `_accounts_to_refresh` 的 TTL 缓存原生生效（不再每轮重探 + 两次写事务）；
    2. `commit_probe_snapshot` 对 `local_window_only` 快照跳过写 `quota_history`（不插全 NULL 垃圾行），并在新探针成功时正常清理旧 `sticky_blocks`（429 冷却期满后自动恢复，彻底杜绝永久死锁；云端额度驱动的 `sticky_blocks` fail-closed 契约保持 100% 不变）；
    3. `router.py:718-758` 见 `not snap.windows` 自动走 `local_window_budget` 本地滚动窗口预算，同时 `engine_status` 透出 `quota_source` 与 `local_window: {used, budget}` 让 `tmux_status.py` 用真实配色条渲染 `19/20` 而非灰色 `~ ?`。

### 3. 逻辑步骤
1. 新增 `src/agent_broker/_mcp_backend.py`（绝不 import `mcp_server` / MCP SDK）：OS fd 1 级 stdout 防污染，执行 7 个白名单方法并返回严格单段 JSON。
2. 改造 `src/agent_broker/mcp_server.py`：`service is None` 时通过独立进程组子进程（`start_new_session=True`、按方法分级超时、`apply` 放宽超时、`AGENT_BROKER_PARENT_PID` 透传、超时 `killpg` 回收、`OSError` 兜底）派发到 `_mcp_backend`；`service is not None` 保持进程内直调。
3. 改造 `runner.py`（`_detect_caller` 优先读 `AGENT_BROKER_PARENT_PID`、`cancel_task` 容忍坏 `account_schedule.yaml`、`engine_status` 输出 `quota_source` 与 `local_window`）与 `db.py`（`commit_probe_snapshot` 跳过空窗口写 `quota_history`、`local_window_only` 不触发永久 sticky 锁）。
4. 新增 `src/agent_broker/adapters/anthropic_compat.py` 并在 `adapters/__init__.py`、`config.py`、`router.py`、`log_usage.py`、`tmux_status.py`、`subscriptions.py`、`dashboard.py` 注册 `anthropic_compat`、`deepseek`、`bailian`、`volcengine`（含目录冲突对齐 `COMPAT_CONFIG_DIR`、合理预设 `default_auto_compact_window`、火山 `ep-*`/`ark-*` 识别、顺手把 `"kimi"` 加入 `log_usage.py`）。
5. 收口 `config.py` 中 `account_schedule.yaml` 的未知账号 warning（且不覆写 `last_good`）、拒绝显式空 `days: []`、以及线程安全临时文件名。
6. 补齐完整单元测试（含真实 worktree `PYTHONPATH` 注入的热重载实证、多线程无锁并发调用、OS fd 1 防污染、超时与 `OSError` 透传、`local_window_only` 429 冷却恢复 + TTL 缓存命中 + `quota_history` 零空行 + `tmux_status` 彩色本地窗口条、`AGENT_BROKER_PARENT_PID` 识别、`account_schedule.yaml` 未知账号与 `days: []` 边界），并跑通全量 pytest。

---

## Part 2 — 技术设计细节（Rev 2 — 已吸收 Neon + GLM-5.4 全部 P1/P2）

### T1. MCP 无锁子进程后端 (`src/agent_broker/_mcp_backend.py`, `src/agent_broker/mcp_server.py`, `src/agent_broker/runner.py`)
1. **`src/agent_broker/_mcp_backend.py`**（**严禁 import `mcp_server` 或 `mcp` SDK**，保持冷启动 ~150–260ms）：
   - **OS fd 1 级防污染**：入口第一时间 `saved_fd = os.dup(1); os.dup2(2, 1)`，将模块加载和业务调用期间任何 Python/C/子进程写往 fd 1 的杂讯全部导向 stderr；结束前再通过 `os.fdopen(saved_fd, "w", encoding="utf-8")` 写出唯一一段严格合法 JSON 并 flush。
   - **防递归**：若 `os.environ.get("AGENT_BROKER_WORKER") == "1"`，直接返回 `{"error_code": "permission_error", "detail": "MCP backend disabled inside worker"}`。
   - **白名单方法（7 个）**：
     - `create_task` -> `svc.create_task(**kwargs)`
     - `reply_task` -> `svc.reply_task(**kwargs)`
     - `get_result` -> `svc.get_result(**kwargs)`
     - `list_tasks` -> `{"tasks": svc.db.list_tasks(**kwargs)}`
     - `cancel_task` -> `svc.cancel_task(**kwargs)`
     - `worktree_action` -> `svc.worktree_action(**kwargs)`
     - `engine_status` -> `svc.engine_status(**kwargs)`
     - 未知 method 或非法输入 JSON -> 返回 `{"error_code": "config_error", "detail": ...}`。
   - **异常映射**：`BrokerDBError` -> `{"error_code": exc.code.value, "detail": exc.message}`；其他 `Exception` -> `{"error_code": "task_failed", "detail": str(exc)}`；进程始终以退出码 0 写出结构化 JSON。
2. **`src/agent_broker/mcp_server.py`**:
   - 保留 `create_mcp_server(service: BrokerService | None = None)`：
     - `service is not None`：原样进程内直调（既有全部单测零改动、零延迟）。
     - `service is None`：不实例化 `BrokerService()`，调用 `_dispatch_subprocess(method, kwargs)`。
   - **`_dispatch_subprocess(method: str, kwargs: dict[str, Any]) -> str`**：
     - **按方法分级超时**：
       - `worktree_action` 当 `kwargs.get("action") == "apply"` 时使用 `600.0s`（避免 `git` / `flock` 写盘中途被误杀留下 `applying` 恢复态）；
       - 其余方法使用 `120.0s`。
     - **环境透传**：复制 `os.environ`，显式注入 `AGENT_BROKER_PARENT_PID = str(os.getppid())`（保留宿主 `agy`/`claude`/`codex` CLI 身份）。
     - **隔离进程组 + 超时彻底回收**（复用 `adapters/base.py:56-83` 思路）：
       - 使用 `subprocess.Popen([sys.executable, "-m", "agent_broker._mcp_backend"], stdin=PIPE, stdout=PIPE, stderr=PIPE, text=True, encoding="utf-8", errors="replace", start_new_session=True, env=env)`；
       - `proc.communicate(payload_json, timeout=timeout_s)`；
       - 捕获 `subprocess.TimeoutExpired`：先对进程组发 `SIGTERM`（`os.killpg(proc.pid, signal.SIGTERM)`），短等 `1.0s` 后发 `SIGKILL`，返回 `{"error_code": "timeout", "detail": ...}`；
       - 捕获 `OSError`（如解释器路径异常/资源不足）：返回 `{"error_code": "task_failed", "detail": f"MCP backend spawn failed: {exc}"}`；
       - 检查 `proc.returncode != 0` 或 stdout 非合法 JSON：返回 `{"error_code": "task_failed", "detail": ...}`（附截断后 stderr 摘要，绝不抛未捕获异常）。
3. **`src/agent_broker/runner.py`**：
   - **`_detect_caller`（[runner.py:375-386](file:///Users/hft/Proj/mcp/src/agent_broker/runner.py#L375-L386)）**：优先读取 `os.environ.get("AGENT_BROKER_PARENT_PID")`（若为合法正整数则用于 `ps -o comm= -p <pid>`），否则回退 `os.getppid()`。
   - **`cancel_task`（[runner.py:822-826](file:///Users/hft/Proj/mcp/src/agent_broker/runner.py#L822-L826)）**：对 `self.load_config()` 增加容错，若配置损坏（例如无 `last_good` 的坏 `account_schedule.yaml`）仍使用默认 `kill_grace_seconds = 5.0` 完成任务取消，确保运维紧急止损不被配置错误挡住。

### T2. `local_window_only` 哨兵快照与 `db.py` / `runner.py` / `tmux_status.py` 闭环
1. **`src/agent_broker/adapters/anthropic_compat.py`**：
   - 常量 `LOCAL_WINDOW_ONLY_SOURCE = "local_window_only"`。
   - 类 `AnthropicCompatAdapter`：
     - 参数：`driver_id: str`, `env_prefix: str`, `default_base_url: str`, `default_config_dir: Path`, `default_auto_compact_window: str | None = None`。
     - 目录解析优先级：`auth_isolation.env[f"{env_prefix}_CONFIG_DIR"]` -> `auth_isolation.env["COMPAT_CONFIG_DIR"]` -> `default_config_dir`。
     - 地址解析优先级：`auth_isolation.env[f"{env_prefix}_BASE_URL"]` -> `auth_isolation.env["COMPAT_BASE_URL"]` -> `cfg_dir / "base_url"` -> `default_base_url`（最终为空则报错 `ErrorCode.CONFIG_ERROR`）。
     - `probe_quota`：
       - 校验 `api_key` 存在非空（否则 `ErrorCode.AUTH_ERROR`）且 `base_url` 非空合法（否则 `ErrorCode.CONFIG_ERROR`）。
       - 计算 `cred_fingerprint` 与 `subject = f"{self.driver_id}:{sha256(api_key)[:12]}@{host}"`。
       - 返回 `ProbeResult(..., snapshots_by_bucket={"default": QuotaSnapshot(quota_scope_id="", driver=self.driver_id, bucket="default", windows={}, ordinary_usage_allowed=True, probe_started_at=started, observed_at=now, source=LOCAL_WINDOW_ONLY_SOURCE)})`。
     - `prepare_pinned_execution`：
       - 与 `GlmAdapter` 同等级强隔离（独立 `HOME` + `CLAUDE_CONFIG_DIR`、`0400` 钉入 `api_key`、`.claude.json`、`~/.ssh` 软链、`prepare_ro_sandbox` 只读沙箱、剔除 `ANTHROPIC_API_KEY`）。
       - 仅当 `CLAUDE_CODE_AUTO_COMPACT_WINDOW`（`auth_isolation.env` 或 `default_auto_compact_window`）非空时才注入该环境变量（避免传空串）。
     - `parse_turn_output`：委托 `ClaudeAdapter().parse_turn_output(...)`。
   - **4 个预设注册（`adapters/__init__.py`）**：
     - `anthropic_compat`：`env_prefix="COMPAT"`, `default_base_url=""`, `default_config_dir="~/.config/agent-broker/compat_acc01"`, `default_auto_compact_window=None`
     - `deepseek`：`env_prefix="DEEPSEEK"`, `default_base_url="https://api.deepseek.com/anthropic"`, `default_config_dir="~/.config/agent-broker/deepseek_acc01"`, `default_auto_compact_window="100000"`（防 128k 档上下文溢出）
     - `bailian`：`env_prefix="BAILIAN"`, `default_base_url="https://coding.dashscope.aliyuncs.com/apps/anthropic"`, `default_config_dir="~/.config/agent-broker/bailian_acc01"`, `default_auto_compact_window="200000"`
     - `volcengine`：`env_prefix="VOLCENGINE"`, `default_base_url="https://ark.cn-beijing.volces.com/api/coding"`, `default_config_dir="~/.config/agent-broker/volcengine_acc01"`, `default_auto_compact_window="200000"`
   - *说明*：无云端额度 API 的驱动按 `router.py:746-758` 走**本地滚动窗口预算**（默认每 5 小时 20 次，可在 `config.yaml` 的 `quota_overrides.default.local_window_budget` 按需调大），`_builtin_holds` 仅作为默认占位不影响本地窗口计数。
2. **`src/agent_broker/db.py` (`commit_probe_snapshot`)**：
   - 第 1063 行：仅当 `snap.windows` 非空时才调用 `self._maybe_record_quota_history(...)`（杜绝向 `quota_history` 插入全 NULL 垃圾行）。
   - 第 1072-1110 行：`snap.source == "local_window_only"` 且 `snap.ordinary_usage_allowed` 为真时，`exceeded` 为 `False`，执行 `DELETE FROM sticky_blocks WHERE quota_scope_id=? AND blocked_seq < ?`（429 写入的 `cooldowns` 仍严格锁满冷却期，冷却结束后账号自动恢复调度，彻底消灭永久死锁；云端驱动行为 100% 不变）。
3. **`src/agent_broker/runner.py` (`engine_status`) & `src/agent_broker/tmux_status.py`**：
   - `engine_status` 为每个 worker 增加 `"quota_source": snap.source if snap else None`，并在 `snap is not None and snap.source == "local_window_only"` 时增加 `"local_window": {"used": local_used, "budget": lbud}`（其中 `local_used = state.scope_local_recent_runs.get(scope_id, 0) + state.scope_inflight.get(scope_id, 0)`）。
   - `tmux_status.py`：
     - 注册 4 个驱动的独立配色、预留深色与短标签：
       - `deepseek`: `("DeepSeek", "DS", "colour159", EMPTY_BG, "colour23")`, reserve `"colour80"`, short `"DSK"`
       - `bailian`: `("Bailian", "BL", "colour222", EMPTY_BG, "colour94")`, reserve `"colour179"`, short `"BLN"`
       - `volcengine`: `("Volc", "VC", "colour153", EMPTY_BG, "colour24")`, reserve `"colour110"`, short `"VLC"`
       - `anthropic_compat`: `("Compat", "CP", "colour187", EMPTY_BG, "colour58")`, reserve `"colour144"`, short `"CMP"`
     - 当 `quota_source == "local_window_only"` 且 `local_window` 有效（`budget > 0`）时：
       - 不因 `windows == {}` 判为 stale（仅看 `last_probe_error` / `freshness == "unknown"`）；
       - 填充比例取 `max(0.0, min(1.0, (budget - used) / float(budget)))`；
       - 胶囊内文案展示 `{max(0, budget - used)}/{budget}`（如 `DeepSeek 20/20`），呈现真实彩色进度条而非灰色 `~ ?`。
     - `_short_model` 支持 `deepseek-*`、`qwen*`、`doubao-*`、`ark-*`、`ep-*`（火山 endpoint ID 紧凑显示如 `VOLC:EP-...`）。

### T3. 配套注册 + commit `29cf1e8` 小优化收口 (`config.py`, `router.py`, `log_usage.py`, `subscriptions.py`, `dashboard.py`)
1. **`src/agent_broker/config.py`**：
   - `DEFAULT_DRIVER_BUCKETS` / `DEFAULT_DRIVER_DIRS` / `_builtin_holds` 加入 `"anthropic_compat"`, `"deepseek"`, `"bailian"`, `"volcengine"`。
   - `_resolve_account_dir`：isolated 模式下除检查 `DEFAULT_DRIVER_DIRS[driver][0]` 外，对兼容驱动同步回退检查 `COMPAT_CONFIG_DIR`，防止混用环境变量时漏检同目录冲突。
   - `apply_account_schedule` 收口（commit `29cf1e8` 的 3 项 P2）：
     - `_parse_blackout_days`：若用户显式传入空列表 `days: []`（`raw == []`），抛 `ConfigValidationError`（仅省略或 `null` 表示 7 天全周）；
     - 若 `aid not in new_accts`：追加 warning（提示未知账号名）且将 `has_unknown_account = True`，**停止覆盖 `last_good`**（防止手误拼错 `glm_ac01` 覆盖掉好的快照）；
     - `_save_last_good_account_schedule`：临时文件名包含 `f"{os.getpid()}.{threading.get_ident()}"` 防同进程多线程竞争。
2. **`src/agent_broker/router.py`**：
   - `canonical_model_family`：增加 `deepseek-` -> `"deepseek"`, `qwen` -> `"qwen"`, `doubao` / `ark-` / `ep-` -> `"volcengine"`。
3. **`src/agent_broker/log_usage.py`**：
   - 第 257 行扩展为 `if drv in ("claude", "glm", "kimi", "anthropic_compat", "deepseek", "bailian", "volcengine"):`。
4. **`src/agent_broker/subscriptions.py` & `src/agent_broker/dashboard.py`**：
   - `DEFAULT_PRICE_REFERENCE` 补充 `deepseek-chat` / `deepseek-reasoner` / `deepseek-v4` / `qwen3` / `doubao` 参考价；`dashboard.py` `_VENDORS` 补充 4 个驱动显示名。

### T4. 完备边界测试 (`tests/test_mcp_hotreload_and_compat.py`)
1. **MCP 热重载与并发无锁测试**：
   - **Worktree 安全 `PYTHONPATH` 注入**：在测试中构造指向临时代码目录 + 当前源码根（绝不回退主仓）的 `PYTHONPATH`，先创建一次 `create_mcp_server()`，不重建实例，直接修改临时插件/配置返回内容后再调工具，实证无需重启 MCP 即可读到新代码。
   - **多线程并发无锁调用**：8 个线程并发向同一个 `create_mcp_server()` 发工具请求，断言零串帧、零报错。
   - **OS fd 1 防污染**：子进程中往 fd 1 直接 `os.write(1, b"noise\n")` 后仍返回严格合法 JSON。
   - **超时 + `OSError` + `BrokerDBError` + `AGENT_BROKER_WORKER=1` + `AGENT_BROKER_PARENT_PID` 透传**：全部覆盖（含 `apply` 600s 超时策略验证）。
2. **`AnthropicCompatAdapter` 与 `local_window_only` 闭环测试**：
   - 4 个预设（`anthropic_compat`, `deepseek`, `bailian`, `volcengine`）注册、隔离执行（`0400` key、`ANTHROPIC_API_KEY` 剔除、`CLAUDE_CODE_AUTO_COMPACT_WINDOW` 仅非空注入、RO 沙箱）、`COMPAT_CONFIG_DIR` 冲突检测。
   - **429 冷却 -> 自动恢复端到端测试**：触发 `cas_handle_429` 写 `cooldowns` + `sticky_blocks`，验证冷却期内 blocked，冷却期后经 `refresh_quotas` (`local_window_only`) 清除 `sticky_blocks` 并恢复 `eligible=True`！
   - **TTL 缓存命中 + `quota_history` 零空行测试**：首次 `refresh_quotas` 写入 `quota_snapshots`（`quota_history` 行数为 0），TTL 内第二次 `refresh_quotas` 返回 `due=[]` 不再重复探针。
   - **`tmux_status` 彩色本地窗口渲染 + `_short_model`（含 `ark-*` / `ep-*`）+ `log_usage`（含 `kimi` + 4 预设）**。
3. **commit `29cf1e8` P2 收口测试**：
   - `account_schedule.yaml` 拼错账号名发出 warning 且不覆盖 `last_good`；
   - 显式 `days: []` 被拒绝触发 fail-closed；
   - `cancel_task` 在无 `last_good` 损坏 `account_schedule.yaml` 时仍可成功取消任务。

<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->
