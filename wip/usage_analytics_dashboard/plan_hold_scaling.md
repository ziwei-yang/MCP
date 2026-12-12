# 按订阅 Plan 自动缩放 `inflight_hold` 计划（第 1 + 2 部分）

## 第 1 部分：目的、方向与逻辑步骤

### 一、目的
当前内置并发预扣（`inflight_hold_5h_pct` / `inflight_hold_7d_pct`）按当前实测套餐写死（Codex `$20` 档 `10% / 1.5%`、Claude `$200` 档 `0% / 0.3%`、MiniMax `¥1300≈$185` 档 `0% / 0.5%`、AGY Gemini `$200` 档 `1.0% / 0.5%`）。同一个任务消耗的 Token 固定，未来升级或降级套餐（例如 Codex `$20 → $200` 或 Claude Max `20x → 5x`）时，如果不按容量比例缩放，预扣会立刻偏高 10 倍或偏低 4 倍。

### 二、方向与核心规则
1. **复用独立的 `~/.config/agent-broker/subscriptions.yaml`**：不改 `config.yaml` schema，避免破坏仍在运行的老 `agent-broker-mcp` 进程，且改完 `subscriptions.yaml` 下一次 `agent-broker run` / `status` / `dashboard` 立刻热生效。
2. **缩放公式**（仅对未在 `config.yaml` 里手工显式覆盖 `inflight_hold_*_pct` 的账号生效）：
   - 基准月费（`1.0×`）：`codex: 20.0`、`claude: 200.0`、`agy: 200.0`、`minimax: 185.0`。
   - 容量倍数 `S`：
     1. 若账号在 `subscriptions.yaml` 中显式填写了 `capacity_scale`（`> 0`，用于非价格线性套餐，如 Claude Max 20x→5x 填 `0.25`），直接取 `S = capacity_scale`；
     2. 否则若填写了 `monthly_cost_usd > 0` 且驱动在基准表内，取 `S = monthly_cost_usd / baseline_monthly_cost_usd`；
     3. 否则（文件缺失、解析失败、未配置该账号）安全兜底 `S = 1.0`，绝不阻断路由。
   - 缩放计算：
     - `0.0%` 保持 `0.0%`（无该窗口的不凭空造预扣）；
     - 非零基准预扣 `h > 0`：`effective = round(clamp(h / S, 0.05, 50.0), 2)`。
3. **显式覆盖优先**：若用户在 `config.yaml` 里手工写了 `inflight_hold_5h_pct` 或 `inflight_hold_7d_pct`（账号级或 worker 级），视为人工钉死值，不做自动缩放。
4. **Dashboard Q5 联动**：
   - Q5 读取当前生效预扣时透传 `subs`，展示实际缩放后的 `current_hold_pct` 与 `plan_scale`；
   - 若该账号在 `subscriptions.yaml` 中记录了换套餐日期（`changes[].date`），Q5 只取最近一次换套餐之后的配额采样段做校准，避免把旧套餐时期的占比混进新套餐。

### 三、逻辑步骤
1. 审阅本计划（确认边界与无兼容风险）。
2. 先写 failing test，覆盖：`capacity_scale` 校验、按月费比例缩放、显式 `capacity_scale` 优先、`config.yaml` 手工覆盖不被缩放、文件缺失/损坏安全兜底 `1.0`、Q5 展示缩放值并按换套餐日期切分。
3. 最小改动实现并跑全量 pytest，然后用真实 `subscriptions.yaml` 冒烟验证当前为 `1.0×`、模拟 Codex 改 `$200` 自动缩成 `1.0% / 0.15%`。

---

## 第 2 部分：技术细节设计

### 四、改动文件与精确接口

1. **`src/agent_broker/subscriptions.py`**：
   - `_ACCOUNT_KEYS` 新增 `"capacity_scale"`；`AccountProfile` 新增 `capacity_scale: float | None = None`（严格校验为有限数值 `math.isfinite` 且 `> 0`，拒绝 `bool`/`NaN`/`Inf`/`<=0`，否则抛 `SubscriptionsValidationError`）。
   - 新增常量：
     ```python
     DEFAULT_PLAN_BASELINE_USD: Mapping[str, float] = MappingProxyType({
         "codex": 20.0,
         "claude": 200.0,
         "agy": 200.0,
         "minimax": 185.0,
     })
     ```
   - 新增纯函数：
     - `plan_capacity_scale(subs: Subscriptions | None, account_id: str, driver: str) -> float`（`NaN`/`Inf`/`<=0` 均安全回落 `1.0`）
     - `scale_inflight_hold_pct(base_pct: float, scale: float, *, min_pct: float = 0.05, max_pct: float = 50.0) -> float`（`base_pct <= 0` 原样返回 `0.0`；`not math.isfinite(scale) or scale <= 0` 返回 `base_pct`；否则 `round(min(max_pct, max(min_pct, base_pct / scale)), 2)`）
     - `load_subscriptions_best_effort(path: Path | None = None) -> Subscriptions`：支持环境变量 `AGENT_BROKER_SUBSCRIPTIONS_PATH`（为空时用 `DEFAULT_SUBSCRIPTIONS_PATH`），任何 `OSError` / `SubscriptionsValidationError` 一律静默回落 `Subscriptions.default()`，绝不中断路由或启动。

2. **`src/agent_broker/config.py` 与 `src/agent_broker/models.py`**：
   - `QuotaOverride` 末尾新增两个默认字段（不进 YAML 允许键白名单，不改 `config.yaml` schema）：
     - `inflight_hold_5h_explicit: bool = False`
     - `inflight_hold_7d_explicit: bool = False`
   - 解析 `quota_overrides`（`_parse_quota_override`）时，仅当原始 YAML dict 明确包含 `"inflight_hold_5h_pct"` / `"inflight_hold_7d_pct"` 时将对应 `*_explicit` 置 `True`。
   - **全部三处 `QuotaOverride` 重建分支**（`config.py:490-501` agy gemini、`config.py:517-527` claude planner-shared、`config.py:545-557` `_builtin_holds`）统一使用 `dataclasses.replace(...)`（或显式透传两个 `*_explicit` 字段），确保生产配置里手工写死的 `inflight_hold_*_pct` 绝不会被重建分支悄悄洗掉！

3. **`src/agent_broker/router.py`（全链路透传 `subs`，零遗漏）**：
   - `resolve_inflight_hold_pcts(acct: AccountConfig, quota_bucket: str, worker: WorkerConfig | None = None, *, subs: Subscriptions | None = None) -> tuple[float, float]`：
     - 分别跟踪 `h5_explicit` / `h7_explicit`（账号级或 worker 级任一显式配置即 `True`）。
     - 若 `subs is not None`，算出 `scale = plan_capacity_scale(subs, acct.id, acct.driver)`；对 `not h5_explicit` 的 `h5` 和 `not h7_explicit` 的 `h7` 调用 `scale_inflight_hold_pct(h, scale)`。
     - `subs=None`（如既有纯单测）时行为与今天完全一致，**绝不偷偷读 `$HOME` 污染单测**。
   - **全链路透传 `subs: Subscriptions | None = None`**：
     - `_evaluate_worker_base(..., subs=None)` → 传给 `resolve_inflight_hold_pcts(..., subs=subs)`
     - `review_all_roles_runnable(..., subs=None)` → 传给 `_evaluate_worker_base`
     - `compute_review_effective_reserved(..., subs=None)` → 传给 `review_all_roles_runnable`
     - `route_turn(..., subs=None)` → 传给 `compute_review_effective_reserved` 与 `_evaluate_worker_base`
     - `route_turn_fanout(..., subs=None)` → 传给两处 `_evaluate_worker_base`（`router.py:1221`、`1251`）

4. **`src/agent_broker/db.py` 与 `src/agent_broker/runner.py`（全部 4 处线上入口一致透传 `subs`）**：
   - `db.claim_attempt(..., subs: Subscriptions | None = None)` → 传给 `route_turn(..., subs=subs)`
   - `db.cas_handle_429(..., subs: Subscriptions | None = None)` → 传给 `route_turn(..., subs=subs)`（`db.py:1623`，修复 429 重试选路缩放！）
   - `runner.py` 全部 4 处线上路由/评估入口统一调用 `load_subscriptions_best_effort()` 并透传 `subs`：
     1. `engine_status`（`runner.py:1865` `_evaluate_worker_base`）
     2. `claim_attempt`（单路选路）
     3. `route_turn_fanout`（`runner.py:1358` 双审 fanout=2 选路！）
     4. `cas_handle_429`（429 重试选路）

5. **`src/agent_broker/analytics.py`（Q5 联动）**：
   - `_current_hold_for_scope` 调用 `_router.resolve_inflight_hold_pcts(acct, w.quota_bucket, w, subs=ctx.subs)`，并在 Q5 row 中新增 `plan_scale: float` 字段（方便对账）。
   - 若该账号在 `ctx.subs.accounts` 中存在有效 `changes[].date`（且落在观测窗口内），Q5 取 `latest_change = max(c.date for c in changes if c.date is not None and c.date <= until)`，先将 `samples` 裁剪到 `observed_at >= latest_change` 再交给 `merge_active_segments`（首尾基线校验正常作用于裁剪后的段，并在 `window_note` 注明「仅统计换套餐后」）。

### 五、红线与测试清单（先红后绿）
- **红线**：不改 `config.yaml` schema、不新增锁、不破坏旧 `agent-broker-mcp` 进程、纯单测不读 `$HOME`。
- **测试文件**：`tests/test_subscriptions.py`、`tests/test_router_and_quota.py`、`tests/test_analytics_q2_q7.py`。
  1. `capacity_scale` 合法值与非法值（`<=0`、bool、`NaN`/`Inf`、str）校验；
  2. Codex 月费 `$20 → $200` 自动缩成 `(1.0, 0.15)`；Claude 设 `capacity_scale: 0.25` 自动放大 4 倍 `(0.0, 1.2)`；`0.0` 永远保持 `0.0`；极小值钳位 `0.05`、极大值钳位 `50.0`；
  3. **`config.yaml` 显式覆盖保护**：在 `claude_acc01`（`is_planner_shared=True`，走重建分支）与 `agy_acc01:gemini`（走 `max_reserve_5h_pct` 重建分支）手工写 `inflight_hold_7d_pct: 2.0`，验证重建后 `*_explicit=True` 未丢失、即使 `subscriptions.yaml` 升 10 倍也不被缩放；
  4. **双审 `route_turn_fanout(..., fanout=2, subs=...)` 与 `db.cas_handle_429(..., subs=...)`**：验证 Codex `$20 → $200` 升级后双审选路与 429 重试均按缩放后 `1.0%` 放行，与 `engine_status` 完全一致；
  5. `load_subscriptions_best_effort` 遇文件缺失或损坏 YAML 返回默认 `1.0` 不抛错；
  6. Q5 在有 `subs` 时显示缩放后的 `current_hold_pct` 与 `plan_scale`，且在 `changes[].date` 换套餐后只拿换套餐之后的采样段计算实占均值。
