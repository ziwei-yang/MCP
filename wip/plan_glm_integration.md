# Plan: Integrate GLM Coding Plan (GLM-5.4) + Account-Level Off-Peak Blackout Gate (Rev 2)

## Part 1 — Goal, Direction & Logic (Approved by User)

### Goal
Integrate Zhipu BigModel **GLM Coding Plan (`glm-5.4[1m]`)** into `agent-broker` with:
1. Full credential/HOME/CLAUDE_CONFIG_DIR isolation (same model as `KimiAdapter`), never touching `~/.claude` or Claude's quota.
2. Live 5h + 7d credit-limit quota probing via BigModel's `/api/monitor/usage/quota/limit`.
3. **Account-level off-peak soft-stop gate**: block all new GLM dispatches and `reply_task` continuations during **Mon–Fri 13:55–18:00 Asia/Hong_Kong (UTC+8)** (5 minutes before BigModel's Mon–Fri 14:00–18:00 peak window); allow all day Sat/Sun and Mon–Fri 18:00–13:55. In-flight GLM tasks started before 13:55 finish naturally (soft stop).
4. Pool placement (Option 2A):
   - `explore` / `implement` / `test`: `glm_work_acc01` (`block_above_7d_pct: 85`, 15% weekly reserve for review) in `primary` alongside `neo_acc01` / `agy_opus_acc01` / `opus_acc01`, with `max_concurrency: 2` on `glm_acc01` (matching Pro tier guidance).
   - `review`: `glm_acc01` (`block_above_7d_pct: 100`) in `secondary` alongside `minimax_acc01` (so dual-review pairs Codex + GLM-5.4 / MiniMax-M4).
   - Both workers enforce `block_above_5h_pct: 90` (defaults) to prevent hitting Pro's 12,000/5h rolling cap.
5. Full backward compatibility with already-running legacy `agent-broker-mcp` processes (no unknown keys in `config.yaml` or `tier_schedule.yaml`).
6. Full observability: `tmux_status` pill (lavender `colour183` / reserve `colour141`, label `GLM` / `GL`, badge `GLM:5.4:高`), `log_usage.py` token accounting, `subscriptions.yaml`, `dashboard.py`, and comprehensive unit + live E2E tests.

---

## Part 2 — Technical Design & File-by-File Specification (Updated after Review Round 1)

### T1. New Data Model & Fail-Closed Companion Schedule Overlay (`models.py`, `config.py`, `runner.py`, `cli.py`)
1. **`src/agent_broker/models.py`**:
   - Add frozen dataclass:
     ```python
     @dataclass(frozen=True)
     class BlackoutWindow:
         days: tuple[int, ...] = ()   # 0=Mon .. 6=Sun; empty means every day
         hours: str = ""              # "HH:MM-HH:MM" half-open [start, end)
         tz: str = "Asia/Hong_Kong"
         reason: str = ""
         always_blocked: bool = False # fail-closed sentinel when schedule entry is invalid
     ```
   - Add `blackout_windows: tuple[BlackoutWindow, ...] = ()` to `AccountConfig` (default `()` keeps every existing caller/test 100% compatible).

2. **`src/agent_broker/config.py`**:
   - Register `"glm"` in:
     - `DEFAULT_DRIVER_BUCKETS["glm"] = frozenset({"default"})`
     - `DEFAULT_DRIVER_DIRS["glm"] = ("GLM_CONFIG_DIR", "~/.config/agent-broker/glm_acc01")`
     - `_builtin_holds[("glm", "default")] = (3.0, 0.5)` (empirical GLM Pro ~2.25% per 5h, ~0.45% per 7d; scales down automatically via `plan_capacity_scale` if user later upgrades Pro -> Max).
   - Add `apply_account_schedule(config: BrokerConfig, config_path: Path, *, state_dir: Path | None = None) -> tuple[BrokerConfig, list[str]]`:
     - Reads optional companion file `account_schedule.yaml` next to `config_path` (or env `AGENT_BROKER_ACCOUNT_SCHEDULE`). If the file does not exist or is empty/whitespace-only, returns `(config, [])`.
     - Uses `_UniqueKeySafeLoader` (duplicate YAML keys rejected rather than silently overwriting).
     - Strict schema validation:
       - Top-level keys: `{"accounts"}`.
       - Under `accounts.<account_id>`: `{"blackout_windows"}` (list of mappings).
       - Each item in `blackout_windows`: allowed keys `{"days", "hours", "tz", "reason"}`.
         - `hours`: MUST explicitly validate `isinstance(hours, str) and bool(hours.strip())` BEFORE calling `_validate_active_hours_tz(hours, tz, ctx)` (since `_validate_active_hours_tz` allows `None`).
         - `tz`: optional, default `"Asia/Hong_Kong"`, validated via `ZoneInfo`.
         - `days`: optional list of day names (`mon`/`monday`..`sun`/`sunday`, case-insensitive) or ints `0..6` (reject booleans / out-of-range / invalid strings); deduplicated & sorted into `tuple[int, ...]`; omitted/empty means all 7 days `()`.
         - `reason`: optional string (must be `str` if present), default `""`.
       - Unreferenced account IDs (not in `config.accounts`) are still structurally validated, then skipped during overlay.
     - **Tiered Fail-Closed Policy (prevents silent fail-open on typos/corruption while protecting unrelated accounts)**:
       1. **Valid file**: If `state_dir is not None` and no per-account errors occurred, atomically save a last-good snapshot to `state_dir / "account_schedule.last_good.yaml"` (best-effort temp file + `os.replace`, `0600`).
       2. **Per-account validation error** (YAML & `accounts` mapping valid, one account's `blackout_windows` fails validation): attach `BlackoutWindow(always_blocked=True, reason=f"invalid account_schedule.yaml entry ({exc}); fail-closed")` to THAT configured account and append a warning. Unrelated accounts remain 100% unaffected.
       3. **File-level syntax / top-level structure error** (file exists & non-empty, `YAMLError` or root/`accounts` invalid):
          - First try loading `state_dir / "account_schedule.last_good.yaml"` (if `state_dir` is provided and snapshot exists and is valid): apply last-good blackout windows and append a warning that the edited file was rejected and last-good schedule remains active.
          - If no valid last-good snapshot exists: scan raw file text for word-boundary mentions (`\b{re.escape(aid)}\b`) of any configured `account_id` in `config.accounts` and inject `BlackoutWindow(always_blocked=True, reason=f"invalid account_schedule.yaml ({exc}); fail-closed")` onto those accounts + append warning.
          - If no configured account ID is identifiable in the broken non-empty file, raise `ConfigValidationError` so it can NEVER fail open silently.

3. **`src/agent_broker/runner.py` & `src/agent_broker/cli.py`**:
   - Call `cfg, sched_warnings = apply_account_schedule(cfg, self.config_path, state_dir=self.state_dir)` in `BrokerService.load_config()` and extend `warnings.extend(sched_warnings)` (do NOT swallow file-level `ConfigValidationError` when no fallback applies).
   - Call `cfg, _ = apply_account_schedule(cfg, path, state_dir=None)` in `cli.py:_load_config_readonly()` (wrapped safely only for readonly display).
   - In `runner.py:engine_status()`: include `"in_blackout": bool(bw is not None)` and `"blackout_reason": (bw.reason or f"{bw.hours} {bw.tz}") if bw else None` on each worker output dict.

---

### T2. Account Blackout Evaluation & Routing (`router.py`)
1. **`src/agent_broker/router.py`**:
   - Add helper `account_in_blackout(acct: AccountConfig, now: float) -> BlackoutWindow | None`:
     - Iterates `acct.blackout_windows`:
       - **First check**: `if bw.always_blocked: return bw`.
       - Converts `now` to `dt = datetime.fromtimestamp(now, tz=ZoneInfo(bw.tz))`.
       - Computes `cur = dt.hour * 60 + dt.minute`, `start = sh * 60 + sm`, `end = eh * 60 + em`.
       - Active days set: `days = set(bw.days) if bw.days else {0, 1, 2, 3, 4, 5, 6}`.
       - If `start < end`: matches iff `dt.weekday() in days and start <= cur < end`.
       - If `start > end` (overnight wrap-around): matches iff `(dt.weekday() in days and cur >= start) or (((dt.weekday() - 1) % 7) in days and cur < end)`.
       - Returns first matching `BlackoutWindow`, else `None`.
   - Enforce inside `_evaluate_worker_base(...)`:
     - Placement: right after Step 1b fatal/safety/allowed_models checks, BEFORE auth/quota/concurrency checks.
     - When `bw = account_in_blackout(acct, state.now)` is not `None`:
       - Detail string: `f"scheduled blackout: {bw.reason}"` if `bw.reason` else `f"scheduled blackout: {bw.hours} ({bw.tz})"` (or `"scheduled blackout: fail-closed"` if `bw.always_blocked`).
       - Return `CandidateEvaluation(worker_id=worker_id, account_id=acct.account_id, quota_scope_id=None, eligible=False, reason=ErrorCode.DISABLED, detail=detail)`.
   - **Explicit-worker error visibility (`router.py:1055`)**:
     - When explicit `requested_worker` has no eligible candidates, append deduplicated non-empty `e.detail` values from `explicit_evals` to `fallback_reason` (e.g. `f"requested worker {requested_worker!r} unavailable ({'; '.join(details)})"`), so callers (`db.py:1812`) immediately see `"scheduled blackout: ..."` instead of a generic message!
   - Register GLM family in `canonical_model_family(model)`:
     - Strip trailing bracket context suffix (`re.sub(r"\[[^\]]+\]$", "", ...)`) before effort-suffix stripping, and map `low.startswith("glm-")` -> `"glm"`.

---

### T3. New `GlmAdapter` (`adapters/glm.py`, `adapters/__init__.py`)
1. **`src/agent_broker/adapters/glm.py`** (modeled on `adapters/kimi.py`, using ONLY valid `ErrorCode` members from `models.py`):
   - Constants:
     - `DEFAULT_GLM_BASE_URL = "https://open.bigmodel.cn/api/anthropic"`
     - `DEFAULT_GLM_QUOTA_URL = "https://open.bigmodel.cn/api/monitor/usage/quota/limit"`
     - `DEFAULT_GLM_CONFIG_DIR = Path("~/.config/agent-broker/glm_acc01")`
     - `DEFAULT_GLM_AUTO_COMPACT_WINDOW = "512000"`
   - Config helpers: `_glm_config_dir`, `_glm_base_url`, `_glm_quota_url` (derives `{scheme}://{netloc}/api/monitor/usage/quota/limit` when `GLM_QUOTA_URL` not explicitly set), `_read_glm_api_key`.
   - Defensive numeric helper `_to_float(val)`: rejects `bool`, converts to `float`, and requires `math.isfinite(f)` (prevents `NaN`/`Inf`).
   - Pure parser `parse_glm_quota_payload(payload: dict[str, Any]) -> dict[str, WindowUsage]`:
     - Safely checks `data = payload.get("data")`; if not `isinstance(data, dict)`, returns `{}`.
     - Safely checks `limits = data.get("limits")`; if not `isinstance(limits, list)`, returns `{}`.
     - Filters to credit/token entries: `str(item.get("type") or "").upper() in ("CREDIT_LIMIT", "TOKENS_LIMIT")` (ignores `"TIME_LIMIT"` MCP counters).
     - Computes `used_pct`:
       - Primary: if `usage` (> 0) and `currentValue` are finite floats -> `min(100.0, max(0.0, (currentValue / usage) * 100.0))`.
       - Secondary: if `usage` (> 0) and `remaining` are finite floats -> `min(100.0, max(0.0, ((usage - remaining) / usage) * 100.0))`.
       - Tertiary: finite `percentage` clamped to `[0.0, 100.0]`.
     - Parses `nextResetTime` via `_parse_reset_ts` (ms > `1e12` -> `/ 1000.0`; `None` allowed when idle).
     - Window classification:
       - `unit == 3 and number == 5` -> `"5h"` (`required=False`)
       - `(unit == 6 and number == 1)` or `(unit == 4 and number == 7)` or `(unit == 3 and number == 168)` -> `"7d"` (`required=True`)
     - If `"7d"` present and `"5h"` absent, synthesize `"5h"` with `used_pct=0.0, resets_at=None, required=False`.
   - `probe_quota(driver, account, timeout_s)`:
     - Valid standard `ErrorCode` mappings ONLY (matching `claude.py` / `codex.py` / `agy.py`):
       - Missing/empty key -> `ErrorCode.AUTH_ERROR`
       - `HTTPError`: `401`/`403` -> `ErrorCode.AUTH_ERROR`, `429` -> `ErrorCode.QUOTA_BLOCKED`, other HTTP codes -> `ErrorCode.PROTOCOL_ERROR`
       - `URLError` / `TimeoutError` / `OSError`: if `isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)` -> `ErrorCode.TIMEOUT`, else `ErrorCode.PROTOCOL_ERROR`
       - JSON parse error / non-dict -> `ErrorCode.PROTOCOL_ERROR`
       - Envelope check: `biz_code = safe_int(payload.get("code"))`; if `payload.get("success") is False` or (`payload.get("code") is not None` and `biz_code != 200`):
         - `biz_code in (401, 403, 1001, 1002, 1003, 1004)` -> `ErrorCode.AUTH_ERROR`
         - `biz_code in (429, 1302, 1305)` -> `ErrorCode.QUOTA_BLOCKED`
         - otherwise -> `ErrorCode.PROTOCOL_ERROR`
       - Missing `"7d"` window after `parse_glm_quota_payload` -> `ErrorCode.PROTOCOL_ERROR`
     - Returns `ProbeResult` with `QuotaSnapshot(..., source="glm_quota_api")`.
   - `prepare_pinned_execution(...)`:
     - Copies `api_key` to `pin_dir / "api_key"` (`0400`), computes `cred_fingerprint`.
     - Creates minimal `pin_dir / ".claude.json"` (`{"hasCompletedOnboarding": true}`, `0600`) and symlinks `~/.ssh` -> `pin_dir / ".ssh"`.
     - Runs `prepare_ro_sandbox` for `RoleMode.READ_ONLY` (Seatbelt on macOS / Landlock on Linux, fallback to no-Bash RO mode).
     - Builds `claude -p --model <worker.model> --strict-mcp-config --safe-mode ... --output-format stream-json --verbose [--resume ...] [--effort ...]`.
     - Sets isolated env (`HOME`, `CLAUDE_CONFIG_DIR`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_MODEL`, `ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU,FABLE}_MODEL`, `CLAUDE_CODE_AUTO_COMPACT_WINDOW` default `"512000"`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1"`), and pops `ANTHROPIC_API_KEY`.
   - `parse_turn_output(...)`: delegates to `ClaudeAdapter().parse_turn_output(...)`.
2. **`src/agent_broker/adapters/__init__.py`**:
   - Import and register `GlmAdapter()` in `build_default_registry()` and export in `__all__`.

---

### T4. Token Accounting, Status Bar, Subscriptions & Dashboard (`log_usage.py`, `tmux_status.py`, `subscriptions.py`, `dashboard.py`)
1. **`src/agent_broker/log_usage.py`**:
   - Line 257: `if drv in ("claude", "glm"):` -> `_scan_claude(_iter_events(p), partial)`.
2. **`src/agent_broker/tmux_status.py`**:
   - Add `("glm", "default"): ("GLM", "GL", "colour183", EMPTY_BG, "colour54")` to `_PALETTE` and `"glm": ("GLM", "GL", "colour183", EMPTY_BG, "colour54")` to `_DRIVER_DEFAULT`.
   - Add `"glm": "GLM"` to `PROVIDER_SHORT`.
   - Add generalized `_GLM_MODEL_RE = re.compile(r"^glm-([a-z0-9.-]+?)(?:\[[^\]]+\])?(?:-(low|medium|high|xhigh|max|ultra))?$", re.IGNORECASE)` -> `GLM:<GROUP1.UPPER>[:effort]` (e.g. `glm-5.4[1m]` + `effort="high"` -> `GLM:5.4:高`, `glm-5.3-flash` -> `GLM:5.3-FLASH`).
3. **`src/agent_broker/subscriptions.py`**:
   - Add `"glm": 75.0` to `DEFAULT_PLAN_BASELINE_USD`.
   - Add `"["` to `_BOUNDARY` so `price_for(..., "glm-5.4[1m]")` matches `"glm-5.4"` while still supporting exact `"glm-5.4[1m]"` overrides in `price_overrides`.
   - Add reference prices to `DEFAULT_PRICE_REFERENCE`:
     - `"glm-5.4"`: `{"input": 0.6, "cache_read": 0.14, "cache_write": 0.6, "output": 2.2}`
     - `"glm-5.3-flash"`: `{"input": 0.3, "cache_read": 0.07, "cache_write": 0.3, "output": 1.1}`
     - `"glm-5.3"`: `{"input": 0.9, "cache_read": 0.22, "cache_write": 0.9, "output": 3.3}`
4. **`src/agent_broker/dashboard.py`**:
   - Add `"glm": "GLM"` to provider display names.

---

### T5. Local User Configuration (Outside Git Repo)
1. `~/.config/agent-broker/glm_acc01/api_key` (`chmod 600`) with the user's GLM Coding Plan API Key.
2. `~/.config/agent-broker/account_schedule.yaml` (`chmod 600`):
   ```yaml
   accounts:
     glm_acc01:
       blackout_windows:
         - days: ["mon", "tue", "wed", "thu", "fri"]
           hours: "13:55-18:00"
           tz: "Asia/Hong_Kong"
           reason: "GLM 工作日高峰期提前 5 分钟停派 (13:55-18:00 UTC+8)"
   ```
3. `~/.config/agent-broker/config.yaml`:
   - `drivers.glm`: `binary: "claude"`, `enabled: true`, `capabilities: ["read_only", "write"]`, `probe: { enabled: true, timeout_seconds: 6 }`, `allowed_models: ["glm-5.4[1m]", "glm-5.4", "glm-5.3-flash"]`.
   - `accounts.glm_acc01`: `driver: "glm"`, `enabled: true`, `max_concurrency: 2`, `auth_isolation: { mode: "isolated", env: { GLM_CONFIG_DIR: "~/.config/agent-broker/glm_acc01", GLM_BASE_URL: "https://open.bigmodel.cn/api/anthropic" } }`, `quota_overrides.default: { block_above_5h_pct: 90, block_above_7d_pct: 100 }`.
   - `workers`:
     - `glm_acc01` (`account: "glm_acc01"`, `model: "glm-5.4[1m]"`, `effort: "high"`, `weight: 1.0`) — for `review` (100% weekly, 90% 5h).
     - `glm_work_acc01` (`account: "glm_acc01"`, `model: "glm-5.4[1m]"`, `effort: "high"`, `weight: 1.0`, `quota_overrides: { block_above_7d_pct: 85 }`) — for `explore` / `implement` / `test` (15% weekly reserve for review).
   - `pools`:
     - `large_context.primary`: add `"glm_work_acc01"`
     - `execution.primary`: add `"glm_work_acc01"`
     - `review.secondary`: add `"glm_acc01"`
4. `~/.config/agent-broker/subscriptions.yaml`:
   - Add `glm_acc01`: `plan: "GLM Pro ¥530/月"`, `monthly_cost_usd: 75.0`, `currency: "USD"`, `window_type: "weekly"`.

---

### T6. Verification & Edge-Case Tests
1. Unit tests (`tests/test_glm_adapter.py` + additions to `tests/test_tmux_status.py`, `tests/test_ro_sandbox.py`, `tests/test_log_usage_scan.py`, `tests/test_subscriptions.py`):
   - `parse_glm_quota_payload`: Pro (12k/60k) and Max (28k/140k), missing `nextResetTime`, decimal `currentValue/usage` vs `percentage`, `TIME_LIMIT` ignored, `data: null`, `NaN`/`Inf` rejected, string `"200"` / `"1001"` / `1302` codes.
   - `probe_quota` error mapping: HTTP 401/403 (`AUTH_ERROR`), 429 (`QUOTA_BLOCKED`), 502 (`PROTOCOL_ERROR`), `TimeoutError` and `URLError(TimeoutError())` (`TIMEOUT`), JSON `success:false` (`AUTH_ERROR` / `QUOTA_BLOCKED` / `PROTOCOL_ERROR`) — zero `AttributeError`!
   - `GlmAdapter.prepare_pinned_execution`: full isolation (`HOME`, `CLAUDE_CONFIG_DIR`, `0400` pinned key, `ANTHROPIC_API_KEY` stripped, `CLAUDE_CODE_AUTO_COMPACT_WINDOW=512000`, RO sandbox).
   - `account_schedule.yaml` + fail-closed + routing integration:
     - Mon–Fri `13:54:59` eligible, `13:55:00` blocked, `17:59:59` blocked, `18:00:00` eligible; Sat/Sun `15:00:00` eligible; overnight wrap-around window exact.
     - Per-account validation error -> THAT account fail-closed (`always_blocked=True`), unrelated accounts unaffected.
     - File-level syntax error -> falls back to `account_schedule.last_good.yaml` if present; else fail-closed on mentioned accounts; else raises `ConfigValidationError` (NEVER fail-open!).
     - Duplicate YAML key rejected by `_UniqueKeySafeLoader`; `hours: null` / missing `hours` rejected.
     - Auto-routing & dual-review fanout skip GLM seamlessly during blackout; explicit `worker="glm"` and sticky `reply_task` resume fail with `ErrorCode.DISABLED` and expose `"scheduled blackout: ..."` in `fallback_reason` / `error_detail`.
   - `canonical_model_family("glm-5.4[1m]") == "glm"`, `_short_model("glm-5.4[1m]", driver="glm", effort="high") == "GLM:5.4:高"`, `price_for(..., "glm-5.4[1m]")` matches `"glm-5.4"`, `scan_log_usage(..., "glm")` extracts tokens, `tmux_status` renders `GLM` pill with 15% reserve band.
2. Full pytest suite (`uv run pytest`).
3. Live E2E verification (currently off-peak):
   - `agent-broker status --refresh` confirms `glm_acc01` live 5h + 7d quota.
   - Run 1 real read-only task pinned to `worker="glm"`, verify `glm-5.4[1m]` succeeds and logs tokens into `state.db`.
   - Verify `agent-broker tmux-status` displays lavender `GLM` pill cleanly.
