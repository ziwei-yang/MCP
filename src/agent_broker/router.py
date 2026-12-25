"""Pure functional routing, quota projection, fail-closed, and guaranteed_slots engine (§4.1)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
import hashlib
import re
from zoneinfo import ZoneInfo

from agent_broker.models import (
    AccountConfig,
    BlackoutWindow,
    BrokerConfig,
    CandidateEvaluation,
    ErrorCode,
    FanoutRouteDecision,
    Freshness,
    LaneRouteDecision,
    RoleMode,
    RouteDecision,
    RuntimeRoutingState,
    TierConfig,
    WorkerConfig,
    is_model_forbidden,
    pick_highest_priority_error,
)
from agent_broker.subscriptions import Subscriptions, plan_capacity_scale, scale_inflight_hold_pct


def tier_is_active(tier: TierConfig, now: float) -> bool:
    """Return True if ``tier`` is active at Unix timestamp ``now`` (half-open ``[start, end)`` in ``active_tz``)."""
    if not tier.active_hours:
        return True
    parts = tier.active_hours.strip().split("-")
    if len(parts) != 2:
        return True
    try:
        sh, sm = (int(x) for x in parts[0].split(":"))
        eh, em = (int(x) for x in parts[1].split(":"))
        dt = datetime.fromtimestamp(now, tz=ZoneInfo(tier.active_tz))
    except Exception:
        return True
    cur = dt.hour * 60 + dt.minute
    start = sh * 60 + sm
    end = eh * 60 + em
    if start < end:
        return start <= cur < end
    # Wrap-around overnight window (e.g. 23:00-09:00)
    return cur >= start or cur < end


def account_in_blackout(acct: AccountConfig, now: float) -> BlackoutWindow | None:
    """Return the first active ``BlackoutWindow`` for ``acct`` at ``now``, or ``None``."""
    for bw in acct.blackout_windows:
        if bw.always_blocked:
            return bw
        if not bw.hours:
            continue
        parts = bw.hours.strip().split("-")
        if len(parts) != 2:
            continue
        try:
            sh, sm = (int(x) for x in parts[0].split(":"))
            eh, em = (int(x) for x in parts[1].split(":"))
            dt = datetime.fromtimestamp(now, tz=ZoneInfo(bw.tz))
        except Exception:
            continue
        days = set(bw.days) if bw.days else {0, 1, 2, 3, 4, 5, 6}
        cur = dt.hour * 60 + dt.minute
        start = sh * 60 + sm
        end = eh * 60 + em
        if start < end:
            if dt.weekday() in days and start <= cur < end:
                return bw
        else:
            # Overnight wrap-around window (e.g. 23:00-02:00 on Mon covers Mon 23:00..23:59 & Tue 00:00..01:59)
            if (dt.weekday() in days and cur >= start) or (((dt.weekday() - 1) % 7) in days and cur < end):
                return bw
    return None


def compute_subject_hash(account_subject: str) -> str:
    return hashlib.sha256(account_subject.strip().lower().encode("utf-8")).hexdigest()[:16]


def make_quota_scope_id(driver: str, subject_hash: str, bucket: str) -> str:
    return f"{driver}:{subject_hash}:{bucket}"


def resolve_worker_thresholds(config: BrokerConfig, worker: WorkerConfig) -> tuple[float, float, int]:
    """Precedence: worker.quota_overrides > account.quota_overrides.<bucket> > defaults.quota."""
    qd = config.quota_defaults
    b5 = qd.block_above_5h_pct
    b7 = qd.block_above_7d_pct
    lbud = qd.local_window_budget

    acct = config.accounts[worker.account]
    acct_ov = acct.quota_overrides.get(worker.quota_bucket)
    if acct_ov:
        if acct_ov.block_above_5h_pct is not None:
            b5 = acct_ov.block_above_5h_pct
        if acct_ov.block_above_7d_pct is not None:
            b7 = acct_ov.block_above_7d_pct
        if acct_ov.local_window_budget is not None:
            lbud = acct_ov.local_window_budget

    if worker.quota_overrides:
        if worker.quota_overrides.block_above_5h_pct is not None:
            b5 = worker.quota_overrides.block_above_5h_pct
        if worker.quota_overrides.block_above_7d_pct is not None:
            b7 = worker.quota_overrides.block_above_7d_pct
        if worker.quota_overrides.local_window_budget is not None:
            lbud = worker.quota_overrides.local_window_budget

    return b5, b7, lbud


def compute_dynamic_reserve_pct(
    hours_left: float,
    per_hour_pct: float,
    per_day_pct: float,
    max_reserve_pct: float,
) -> float:
    """Continuous piecewise reserve: `per_day_pct` per full 24h day + `min(rem_hours * per_hour_pct, per_day_pct)`,
    overall capped at `max_reserve_pct`.
    """
    if hours_left <= 0.0 or max_reserve_pct <= 0.0:
        return 0.0
    full_days = int(hours_left // 24.0)
    rem_hours = hours_left - (full_days * 24.0)
    raw = full_days * per_day_pct + min(rem_hours * per_hour_pct, per_day_pct)
    return min(max_reserve_pct, max(0.0, raw))


def resolve_dynamic_reserve_policy(
    acct: AccountConfig,
    bucket: str,
    worker: WorkerConfig | None = None,
) -> tuple[float, float, float] | None:
    """Return `(per_hour_pct, per_day_pct, max_reserve_pct)` if dynamic reserve is enabled, else None."""
    r_hr: float | None = None
    r_day: float | None = None
    r_max: float | None = None
    acct_ov = acct.quota_overrides.get(bucket)
    if acct_ov:
        if acct_ov.reserve_per_hour_pct is not None:
            r_hr = acct_ov.reserve_per_hour_pct
        if acct_ov.reserve_per_day_pct is not None:
            r_day = acct_ov.reserve_per_day_pct
        if acct_ov.max_reserve_pct is not None:
            r_max = acct_ov.max_reserve_pct
    if worker and worker.quota_overrides:
        if worker.quota_overrides.reserve_per_hour_pct is not None:
            r_hr = worker.quota_overrides.reserve_per_hour_pct
        if worker.quota_overrides.reserve_per_day_pct is not None:
            r_day = worker.quota_overrides.reserve_per_day_pct
        if worker.quota_overrides.max_reserve_pct is not None:
            r_max = worker.quota_overrides.max_reserve_pct
    if r_max is None or r_max <= 0.0:
        return None
    return (
        r_hr if r_hr is not None else 1.0,
        r_day if r_day is not None else 15.0,
        r_max,
    )


def compute_dynamic_reserve_5h_pct(
    hours_left: float,
    max_reserve_5h_pct: float,
) -> float:
    """Linear time-decaying reserve across a 5-hour window: ``min(max, max * hours_left / 5)``."""
    if hours_left <= 0.0 or max_reserve_5h_pct <= 0.0:
        return 0.0
    return min(max_reserve_5h_pct, max(0.0, max_reserve_5h_pct * (hours_left / FIVE_HOUR_WINDOW_HOURS)))


def resolve_dynamic_reserve_5h_pct(
    acct: AccountConfig,
    bucket: str,
    worker: WorkerConfig | None = None,
) -> float | None:
    """Return ``max_reserve_5h_pct`` if dynamic 5h reserve is enabled, else None."""
    r5: float | None = None
    acct_ov = acct.quota_overrides.get(bucket)
    if acct_ov and acct_ov.max_reserve_5h_pct is not None:
        r5 = acct_ov.max_reserve_5h_pct
    if worker and worker.quota_overrides and worker.quota_overrides.max_reserve_5h_pct is not None:
        r5 = worker.quota_overrides.max_reserve_5h_pct
    if r5 is None or r5 <= 0.0:
        return None
    return r5


def resolve_inflight_hold_pcts(
    acct: AccountConfig,
    bucket: str,
    worker: WorkerConfig | None = None,
    *,
    subs: Subscriptions | None = None,
) -> tuple[float, float]:
    """Return `(hold_5h_pct, hold_7d_pct)` reserved per currently inflight attempt in hard-block checks.

    When ``subs`` is provided, holds that were NOT hand-pinned in ``config.yaml`` are auto-scaled by the
    account's plan capacity (see ``subscriptions.plan_capacity_scale``). ``subs=None`` keeps today's
    behaviour byte-for-byte and never touches ``$HOME`` (pure unit tests stay hermetic).
    """
    h5 = 0.0
    h7 = 0.0
    h5_explicit = False
    h7_explicit = False
    acct_ov = acct.quota_overrides.get(bucket)
    if acct_ov:
        if acct_ov.inflight_hold_5h_pct is not None:
            h5 = acct_ov.inflight_hold_5h_pct
            h5_explicit = bool(getattr(acct_ov, "inflight_hold_5h_explicit", False))
        if acct_ov.inflight_hold_7d_pct is not None:
            h7 = acct_ov.inflight_hold_7d_pct
            h7_explicit = bool(getattr(acct_ov, "inflight_hold_7d_explicit", False))
    if worker and worker.quota_overrides:
        if worker.quota_overrides.inflight_hold_5h_pct is not None:
            h5 = worker.quota_overrides.inflight_hold_5h_pct
            h5_explicit = bool(getattr(worker.quota_overrides, "inflight_hold_5h_explicit", False))
        if worker.quota_overrides.inflight_hold_7d_pct is not None:
            h7 = worker.quota_overrides.inflight_hold_7d_pct
            h7_explicit = bool(getattr(worker.quota_overrides, "inflight_hold_7d_explicit", False))
    h5 = max(0.0, h5)
    h7 = max(0.0, h7)
    if subs is not None:
        scale = plan_capacity_scale(subs, acct.account_id, acct.driver)
        if not h5_explicit:
            h5 = scale_inflight_hold_pct(h5, scale)
        if not h7_explicit:
            h7 = scale_inflight_hold_pct(h7, scale)
    return (h5, h7)


FABLE_CLAUDE_SHARE_PCT = 50.0


def _companion_fable_used_pct(
    driver: str,
    bucket: str,
    subject_hash: str,
    snapshots: dict[str, QuotaSnapshot],
    now: float,
) -> float | None:
    """Return active 7d Fable usage % for a Claude default bucket, or None if unavailable/expired."""
    if driver != "claude" or bucket != "default" or not subject_hash:
        return None
    fable_scope = make_quota_scope_id("claude", subject_hash, "fable")
    fsnap = snapshots.get(fable_scope)
    if fsnap is None:
        return None
    w7 = fsnap.windows.get("7d")
    if w7 is None:
        return None
    if w7.resets_at is not None and w7.resets_at <= now:
        return None
    return max(0.0, min(100.0, float(w7.used_pct)))


def effective_window_threshold(
    b5: float,
    b7: float,
    reserve_policy: tuple[float, float, float] | None,
    wname: str,
    wusage: WindowUsage,
    now: float,
    *,
    fable_used_pct: float | None = None,
    max_reserve_5h_pct: float | None = None,
) -> float:
    """Return the effective hard-block usage % threshold for a single quota window.

    When ``max_reserve_5h_pct`` is enabled on the ``5h`` window and ``resets_at`` is active:
        ``reserve_5h = min(max_reserve_5h_pct, max_reserve_5h_pct * (hours_left / 5))``
        ``threshold  = 100% - reserve_5h``
    (falls back to static ``b5`` when ``resets_at`` is absent or expired).

    When ``reserve_policy`` is enabled on the ``7d`` window:
    - If companion ``fable_used_pct`` is provided (Claude accounts where Fable occupies
      50% of total weekly quota), lock Fable's remaining share plus a planner floor:
          ``reserve_fable = 50% * (1 - fable_used_pct / 100)``
          ``reserve_floor = min(per_day_pct, per_hour_pct * hours_left)``
          ``reserve       = min(max_reserve_pct, max(reserve_fable, reserve_floor))``
    - Otherwise fall back to the pure time-based dynamic reserve formula.
    """
    if wname == "5h":
        if max_reserve_5h_pct is not None and max_reserve_5h_pct > 0.0:
            hours_left = _weekly_hours_left(wusage, now)
            if hours_left is not None:
                reserve_5h = compute_dynamic_reserve_5h_pct(hours_left, max_reserve_5h_pct)
                return max(0.0, 100.0 - reserve_5h)
        return b5
    if wname == "7d" and reserve_policy is not None:
        per_hour_pct, per_day_pct, max_reserve_pct = reserve_policy
        hours_left = _weekly_hours_left(wusage, now)
        if fable_used_pct is not None:
            clamped_fable = max(0.0, min(100.0, float(fable_used_pct)))
            reserve_fable = FABLE_CLAUDE_SHARE_PCT * (1.0 - clamped_fable / 100.0)
            reserve_floor = (
                min(per_day_pct, per_hour_pct * max(0.0, hours_left))
                if hours_left is not None
                else per_day_pct
            )
            reserve = min(max_reserve_pct, max(reserve_fable, reserve_floor))
            return max(0.0, 100.0 - reserve)
        if hours_left is not None:
            reserve = compute_dynamic_reserve_pct(hours_left, per_hour_pct, per_day_pct, max_reserve_pct)
            return max(0.0, 100.0 - reserve)
    return b7


def aggregate_planner_shared_scopes(config: BrokerConfig, state: RuntimeRoutingState) -> tuple[set[str], set[str]]:
    """Return (planner_shared_scope_ids, drivers_with_unresolved_planner_shared_account).

    If ANY enabled account mapping to a quota_scope_id has is_planner_shared=True,
    the entire quota_scope_id inherits planner_shared=True.
    If ANY enabled is_planner_shared=True account has unresolved account_subject,
    its driver is added to unresolved_drivers so unconfirmed peers cannot bypass protection.
    """
    shared_scopes: set[str] = set()
    unresolved_drivers: set[str] = set()

    for acct_id, acct in config.accounts.items():
        if not acct.enabled or not acct.is_planner_shared:
            continue
        info = state.account_info.get(acct_id)
        if info is None or not info.subject_hash:
            unresolved_drivers.add(acct.driver)
            continue
        # Mark all buckets referenced by workers of this account (plus default)
        buckets = {w.quota_bucket for w in config.workers.values() if w.account == acct_id}
        buckets.add("default")
        for b in buckets:
            shared_scopes.add(make_quota_scope_id(acct.driver, info.subject_hash, b))

    return shared_scopes, unresolved_drivers


def _snapshot_freshness(config: BrokerConfig, observed_at: float, now: float) -> Freshness:
    if observed_at <= 0:
        return Freshness.UNKNOWN
    age = max(0.0, now - observed_at)
    if age <= config.quota_defaults.ttl_seconds:
        return Freshness.FRESH
    if age <= config.quota_defaults.stale_max_age_seconds:
        return Freshness.STALE
    return Freshness.UNKNOWN


WEEKLY_WINDOW_HOURS = 168.0
FIVE_HOUR_WINDOW_HOURS = 5.0
MIN_HOURS_TO_RESET_FLOOR = 1.0
FIVE_HOUR_HEADROOM_PCT = 30.0


def _weekly_hours_left(w7: WindowUsage, now: float) -> float | None:
    """Return exact positive hours until 7d reset, or None if unknown/expired."""
    if w7.resets_at is None or w7.resets_at <= now:
        return None
    return (w7.resets_at - now) / 3600.0


def _raw_hourly_rate_7d(snap: QuotaSnapshot | None, now: float) -> float | None:
    """Unpenalized 7d remaining quota per hour (`%/h`) using exact hours until reset."""
    if snap is None:
        return None
    w7 = snap.windows.get("7d")
    if w7 is None:
        return None
    hours_left = _weekly_hours_left(w7, now)
    denom = max(hours_left, MIN_HOURS_TO_RESET_FLOOR) if hours_left is not None else WEEKLY_WINDOW_HOURS
    return max(0.0, 100.0 - w7.used_pct) / denom


def _hourly_effective_remaining(
    snap: QuotaSnapshot,
    now: float,
    penalty: float,
    *,
    threshold_7d: float = 100.0,
    threshold_5h: float = 100.0,
) -> float:
    """Compute time-normalized disposable quota score (`%/h`) with inflight penalty and 5h headroom guard."""
    w7 = snap.windows.get("7d")
    if w7 is not None:
        hours_left = _weekly_hours_left(w7, now)
        denom = max(hours_left, MIN_HOURS_TO_RESET_FLOOR) if hours_left is not None else WEEKLY_WINDOW_HOURS
        base_rate = max(0.0, threshold_7d - (w7.used_pct + penalty)) / denom
    else:
        rem_vals = [max(0.0, 100.0 - (wu.used_pct + penalty)) for wu in snap.windows.values()]
        base_rate = (min(rem_vals) / WEEKLY_WINDOW_HOURS) if rem_vals else 0.0

    w5 = snap.windows.get("5h")
    if w5 is not None and (w5.used_pct > 0.0 or (w5.resets_at is not None and w5.resets_at > now)):
        rem_5h = max(0.0, threshold_5h - (w5.used_pct + penalty))
        headroom = min(1.0, rem_5h / FIVE_HOUR_HEADROOM_PCT)
        return base_rate * headroom
    return base_rate


FABLE_EXPLICIT_ROLES = frozenset({"planner", "review", "plan_review", "code_review", "explore", "test", "implement"})


def is_planner_only_worker(worker: WorkerConfig) -> bool:
    """True when *worker* is strictly scoped to the explicit user-invoked ``planner`` role."""
    return worker.roles_allowed == ("planner",)


def is_fable_worker(worker: WorkerConfig) -> bool:
    """True when *worker* runs a Claude Fable model."""
    return "fable" in worker.model.lower()


def is_fable_explicit_allowed(role_name: str, worker: WorkerConfig, *, explicit_override: bool) -> bool:
    """True when an explicit user-chosen Fable override is allowed for *role_name*."""
    return explicit_override and role_name in FABLE_EXPLICIT_ROLES and is_fable_worker(worker)


def _planner_pool_worker_ids(config: BrokerConfig) -> set[str]:
    pool = config.pools.get("planner")
    if pool is None:
        return set()
    return {wid for t in pool.tiers for wid in t.workers}


def resolve_fable_workers(config: BrokerConfig, requested_worker: str) -> list[str]:
    """Resolve an explicit Fable selector (``"fable"`` or exact Fable planner ``worker_id``).

    NEVER matches generic driver names such as ``"claude"``.
    """
    key = requested_worker.strip()
    if not key:
        return []
    pool = config.pools.get("planner")
    if pool is None:
        return []
    fable_wids = [
        wid
        for t in pool.tiers
        for wid in t.workers
        if wid in config.workers and is_fable_worker(config.workers[wid])
    ]
    if key in fable_wids:
        return [key]
    if key.lower() == "fable":
        return fable_wids
    return []


def resolve_planner_workers(config: BrokerConfig, requested_worker: str) -> list[str]:
    """Resolve explicit model selection for ``role="planner"`` (Fable or Neon ONLY).

    Accepts exact planner ``worker_id`` or friendly aliases ``"fable"`` / ``"neon"``.
    Rejects any non-planner worker or arbitrary driver names.
    """
    key = requested_worker.strip()
    if not key:
        return []
    pool = config.pools.get("planner")
    if pool is None:
        return []
    ordered_wids = [wid for t in pool.tiers for wid in t.workers if wid in config.workers]
    if key in ordered_wids:
        return [key]
    key_l = key.lower()
    if key_l == "fable":
        return [wid for wid in ordered_wids if is_fable_worker(config.workers[wid])]
    if key_l == "neon":
        return [wid for wid in ordered_wids if "neon" in config.workers[wid].model.lower()]
    return []


def resolve_requested_workers(
    config: BrokerConfig,
    requested_worker: str,
    *,
    role_name: str | None = None,
) -> list[str]:
    """Resolve an explicit worker_id (e.g. ``minimax_acc01``) or driver name (e.g. ``minimax``)."""
    if role_name == "planner":
        return resolve_planner_workers(config, requested_worker)
    key = requested_worker.strip()
    if not key:
        return []
    if role_name in FABLE_EXPLICIT_ROLES:
        fable_matched = resolve_fable_workers(config, key)
        if fable_matched:
            return fable_matched
    if key in config.workers:
        wcfg = config.workers[key]
        if role_name is not None and role_name != "planner" and is_planner_only_worker(wcfg):
            return []
        return [key]
    key_l = key.lower()
    matched: list[str] = []
    for wid, wcfg in config.workers.items():
        if is_planner_only_worker(wcfg):
            continue
        acct = config.accounts.get(wcfg.account)
        if acct is not None and acct.driver.lower() == key_l:
            matched.append(wid)
    if role_name is not None and len(matched) > 1:
        # When selecting by generic driver name (e.g. worker="deepseek" / "glm" / "minimax"),
        # pick workers dedicated to this role first, then unrestricted workers, falling back
        # to all matched workers only when none explicitly matches the role.
        dedicated = [
            wid
            for wid in matched
            if config.workers[wid].roles_allowed is not None
            and role_name in config.workers[wid].roles_allowed
        ]
        if dedicated:
            return dedicated
        unrestricted = [
            wid
            for wid in matched
            if config.workers[wid].roles_allowed is None
        ]
        if unrestricted:
            return unrestricted
    return matched


def _evaluate_worker_base(
    config: BrokerConfig,
    state: RuntimeRoutingState,
    worker_id: str,
    role_name: str,
    shared_scopes: set[str],
    unresolved_shared_drivers: set[str],
    *,
    check_concurrency: bool = True,
    explicit_override: bool = False,
    subs: Subscriptions | None = None,
) -> CandidateEvaluation:
    """Evaluate a single worker candidate (without cross-pool guaranteed_slots check)."""
    worker = config.workers.get(worker_id)
    if worker is None:
        return CandidateEvaluation(
            worker_id=worker_id,
            account_id="",
            quota_scope_id=None,
            eligible=False,
            reason=ErrorCode.CONFIG_ERROR,
            detail="unknown worker_id",
        )
    acct = config.accounts.get(worker.account)
    if acct is None:
        return CandidateEvaluation(
            worker_id=worker_id,
            account_id=worker.account,
            quota_scope_id=None,
            eligible=False,
            reason=ErrorCode.CONFIG_ERROR,
            detail="unknown account",
        )
    drv = config.drivers.get(acct.driver)
    if drv is None:
        return CandidateEvaluation(
            worker_id=worker_id,
            account_id=acct.account_id,
            quota_scope_id=None,
            eligible=False,
            reason=ErrorCode.CONFIG_ERROR,
            detail="unknown driver",
        )
    role = config.roles[role_name]

    # Step 1a: config / capability skip
    if not (drv.enabled and acct.enabled and worker.enabled):
        return CandidateEvaluation(
            worker_id=worker_id,
            account_id=acct.account_id,
            quota_scope_id=None,
            eligible=False,
            reason=ErrorCode.DISABLED,
            detail="driver, account, or worker disabled",
        )
    if role.mode not in drv.capabilities:
        return CandidateEvaluation(
            worker_id=worker_id,
            account_id=acct.account_id,
            quota_scope_id=None,
            eligible=False,
            reason=ErrorCode.CAPABILITY_UNSUPPORTED,
            detail=f"driver lacks capability {role.mode}",
        )
    explicit_fable = is_fable_explicit_allowed(role_name, worker, explicit_override=explicit_override)
    if role_name != "planner" and is_planner_only_worker(worker) and not explicit_fable:
        return CandidateEvaluation(
            worker_id=worker_id,
            account_id=acct.account_id,
            quota_scope_id=None,
            eligible=False,
            reason=ErrorCode.CAPABILITY_UNSUPPORTED,
            detail=f"planner-only worker {worker_id} cannot run role {role_name}",
        )
    if role_name == "planner" and worker_id not in _planner_pool_worker_ids(config):
        return CandidateEvaluation(
            worker_id=worker_id,
            account_id=acct.account_id,
            quota_scope_id=None,
            eligible=False,
            reason=ErrorCode.CAPABILITY_UNSUPPORTED,
            detail=f"worker {worker_id} is not allowed for role planner (Fable or Neon only)",
        )
    if not explicit_override and worker.roles_allowed is not None and role_name not in worker.roles_allowed:
        return CandidateEvaluation(
            worker_id=worker_id,
            account_id=acct.account_id,
            quota_scope_id=None,
            eligible=False,
            reason=ErrorCode.CAPABILITY_UNSUPPORTED,
            detail=f"role {role_name} not in roles_allowed",
        )

    # Step 1b: fatal / safety / non-quota errors
    if is_model_forbidden(
        worker.model,
        config.safety_defaults.extra_forbidden_models,
        allow_fable=(role_name == "planner" or explicit_fable),
    ):
        return CandidateEvaluation(
            worker_id=worker_id,
            account_id=acct.account_id,
            quota_scope_id=None,
            eligible=False,
            reason=ErrorCode.SAFETY_VIOLATION,
            detail=f"forbidden model {worker.model}",
        )
    if drv.allowed_models and worker.model not in drv.allowed_models:
        return CandidateEvaluation(
            worker_id=worker_id,
            account_id=acct.account_id,
            quota_scope_id=None,
            eligible=False,
            reason=ErrorCode.CONFIG_ERROR,
            detail=f"model {worker.model} not in driver allowed_models",
        )
    if acct.driver in state.driver_extra_errors:
        return CandidateEvaluation(
            worker_id=worker_id,
            account_id=acct.account_id,
            quota_scope_id=None,
            eligible=False,
            reason=state.driver_extra_errors[acct.driver],
            detail="driver runtime error",
        )

    if not explicit_override:
        bw = account_in_blackout(acct, state.now)
        if bw is not None:
            bw_desc = bw.reason or ("fail-closed" if bw.always_blocked else f"{bw.hours} ({bw.tz})")
            return CandidateEvaluation(
                worker_id=worker_id,
                account_id=acct.account_id,
                quota_scope_id=None,
                eligible=False,
                reason=ErrorCode.DISABLED,
                detail=f"scheduled blackout: {bw_desc}",
            )

    acct_info = state.account_info.get(acct.account_id)
    if acct_info is not None and acct_info.auth_error is not None:
        return CandidateEvaluation(
            worker_id=worker_id,
            account_id=acct.account_id,
            quota_scope_id=None,
            eligible=False,
            reason=acct_info.auth_error,
            detail="account auth/identity error",
        )
    if acct_info is None or not acct_info.subject_hash:
        # Subject must be resolved before claim; cannot bypass planner_shared with placeholder!
        return CandidateEvaluation(
            worker_id=worker_id,
            account_id=acct.account_id,
            quota_scope_id=None,
            eligible=False,
            reason=ErrorCode.AUTH_ERROR,
            detail="account_subject unresolved before claim",
        )

    scope_id = make_quota_scope_id(acct.driver, acct_info.subject_hash, worker.quota_bucket)
    is_planner_shared = acct.is_planner_shared or (scope_id in shared_scopes)

    # If ANY planner_shared account of this driver failed subject resolution,
    # conservatively block peers of this driver unless we know they can't collide.
    if acct.driver in unresolved_shared_drivers:
        return CandidateEvaluation(
            worker_id=worker_id,
            account_id=acct.account_id,
            quota_scope_id=scope_id,
            eligible=False,
            reason=ErrorCode.QUOTA_BLOCKED,
            detail="planner-shared account of same driver has unresolved subject (fail-closed)",
        )

    # Step 1c: Cooldown & Quota projection
    cd = state.cooldowns.get(scope_id)
    if cd is not None and state.now < cd.cooldown_until:
        return CandidateEvaluation(
            worker_id=worker_id,
            account_id=acct.account_id,
            quota_scope_id=scope_id,
            eligible=False,
            reason=ErrorCode.COOLDOWN,
            detail=f"cooldown until {cd.cooldown_until:.0f}",
        )

    b5, b7, local_budget = resolve_worker_thresholds(config, worker)
    inflight = state.scope_inflight.get(scope_id, 0)
    unreconciled = state.scope_unreconciled_ended.get(scope_id, 0)
    penalty = (inflight + unreconciled + 1) * config.quota_defaults.inflight_penalty_pct

    snap = state.snapshots.get(scope_id)
    sticky = state.sticky_blocks.get(scope_id)
    freshness = _snapshot_freshness(config, snap.observed_at, state.now) if snap else Freshness.UNKNOWN

    # Check if snapshot is usable (fresh or stale) and has no missing required windows
    missing_required = False
    if snap is None or freshness == Freshness.UNKNOWN:
        missing_required = True
    else:
        if not snap.ordinary_usage_allowed:
            return CandidateEvaluation(
                worker_id=worker_id,
                account_id=acct.account_id,
                quota_scope_id=scope_id,
                eligible=False,
                reason=ErrorCode.QUOTA_BLOCKED,
                freshness=freshness,
                detail="ordinaryUsageAllowed is false",
            )
        if not snap.windows and snap.source != "balance_api":
            missing_required = True

    bypass_reserve = role_name == "planner" or explicit_fable
    if missing_required:
        # Fail-closed for planner-shared scopes or sticky hard-blocked scopes!
        # Explicit user-invoked `planner` and explicit Fable overrides bypass planner-shared
        # reserve guards (rate-limit 429 cooldowns remain enforced by `cooldowns` above).
        if is_planner_shared and not bypass_reserve:
            return CandidateEvaluation(
                worker_id=worker_id,
                account_id=acct.account_id,
                quota_scope_id=scope_id,
                eligible=False,
                reason=ErrorCode.QUOTA_BLOCKED,
                freshness=Freshness.UNKNOWN,
                detail="planner-shared scope missing fresh/stale snapshot (fail-closed)",
            )
        if sticky is not None and not bypass_reserve:
            return CandidateEvaluation(
                worker_id=worker_id,
                account_id=acct.account_id,
                quota_scope_id=scope_id,
                eligible=False,
                reason=ErrorCode.QUOTA_BLOCKED,
                freshness=Freshness.UNKNOWN,
                detail="sticky hard-block cannot be cleared without fresh cloud snapshot",
            )
        # Non-planner-shared & non-sticky fallback to local rolling window budget
        local_used = state.scope_local_recent_runs.get(scope_id, 0) + inflight + 1
        if local_budget <= 0 or local_used > local_budget:
            return CandidateEvaluation(
                worker_id=worker_id,
                account_id=acct.account_id,
                quota_scope_id=scope_id,
                eligible=False,
                reason=ErrorCode.QUOTA_BLOCKED,
                freshness=Freshness.UNKNOWN,
                detail=f"local window budget exhausted ({local_used}/{local_budget})",
            )
        eff_rem = max(0.0, (1.0 - (local_used / float(local_budget))) * 100.0) / WEEKLY_WINDOW_HOURS
    else:
        assert snap is not None
        # Sticky block requires a fresh snapshot no older than blocked_seq (and newer than any 429 invalidated_seq);
        # per-worker thresholds below still enforce exact window blocking!
        # Explicit user-invoked `planner` and explicit Fable ignore account-level reserve sticky blocks (still stops at 100% / 429).
        if (
            not bypass_reserve
            and sticky is not None
            and not (freshness == Freshness.FRESH and snap.probe_seq >= sticky.blocked_seq)
        ):
            return CandidateEvaluation(
                worker_id=worker_id,
                account_id=acct.account_id,
                quota_scope_id=scope_id,
                eligible=False,
                reason=ErrorCode.QUOTA_BLOCKED,
                freshness=freshness,
                detail="sticky hard-block requires newer fresh cloud snapshot",
            )
        # Per-window hard block checks reported cloud usage plus empirical per-inflight quota hold
        # (counting only currently inflight tasks, never +1, so inflight=0 keeps exact thresholds
        # while parallel bursts automatically narrow as remaining headroom shrinks).
        reserve_policy = resolve_dynamic_reserve_policy(acct, worker.quota_bucket, worker)
        max_reserve_5h = resolve_dynamic_reserve_5h_pct(acct, worker.quota_bucket, worker)
        hold_5h_pct, hold_7d_pct = resolve_inflight_hold_pcts(acct, worker.quota_bucket, worker, subs=subs)
        fable_used = _companion_fable_used_pct(
            acct.driver, worker.quota_bucket, acct_info.subject_hash, state.snapshots, state.now
        )
        eff_threshold_7d = b7
        eff_threshold_5h = b5
        for wname, wusage in snap.windows.items():
            threshold = effective_window_threshold(
                b5,
                b7,
                reserve_policy,
                wname,
                wusage,
                state.now,
                fable_used_pct=fable_used,
                max_reserve_5h_pct=max_reserve_5h,
            )
            hold_pct = 0.0
            if wname == "7d":
                eff_threshold_7d = threshold
                hold_pct = hold_7d_pct
            elif wname == "5h":
                eff_threshold_5h = threshold
                hold_pct = hold_5h_pct
            projected_used = wusage.used_pct + (inflight * hold_pct)
            if wusage.used_pct >= threshold:
                return CandidateEvaluation(
                    worker_id=worker_id,
                    account_id=acct.account_id,
                    quota_scope_id=scope_id,
                    eligible=False,
                    reason=ErrorCode.QUOTA_BLOCKED,
                    freshness=freshness,
                    detail=f"window {wname} used {wusage.used_pct:.1f}% >= {threshold:.1f}%",
                )
            if inflight > 0 and hold_pct > 0.0 and projected_used >= threshold:
                return CandidateEvaluation(
                    worker_id=worker_id,
                    account_id=acct.account_id,
                    quota_scope_id=scope_id,
                    eligible=False,
                    reason=ErrorCode.QUOTA_BLOCKED,
                    freshness=freshness,
                    detail=(
                        f"window {wname} projected {projected_used:.1f}% "
                        f"({wusage.used_pct:.1f}% + {inflight} inflight * {hold_pct:.1f}%) >= {threshold:.1f}%"
                    ),
                )
        if snap.source == "balance_api":
            eff_rem = 100.0 / WEEKLY_WINDOW_HOURS
        else:
            eff_rem = _hourly_effective_remaining(
                snap,
                state.now,
                penalty,
                threshold_7d=eff_threshold_7d,
                threshold_5h=eff_threshold_5h,
            )

    # Step 1d: Concurrency limits (global, account, worker) — None means unlimited
    if check_concurrency:
        if (
            config.execution_defaults.global_max_concurrency is not None
            and state.global_in_use + 1 > config.execution_defaults.global_max_concurrency
        ):
            return CandidateEvaluation(
                worker_id=worker_id,
                account_id=acct.account_id,
                quota_scope_id=scope_id,
                eligible=False,
                reason=ErrorCode.CONCURRENCY_FULL,
                freshness=freshness,
                detail="global_max_concurrency reached",
            )
        if acct.max_concurrency is not None:
            acct_used = state.account_in_use.get(acct.account_id, 0)
            if acct_used + 1 > acct.max_concurrency:
                return CandidateEvaluation(
                    worker_id=worker_id,
                    account_id=acct.account_id,
                    quota_scope_id=scope_id,
                    eligible=False,
                    reason=ErrorCode.CONCURRENCY_FULL,
                    freshness=freshness,
                    detail=f"account {acct.account_id} max_concurrency reached",
                )
        if worker.max_concurrency is not None:
            w_used = state.worker_in_use.get(worker_id, 0)
            if w_used + 1 > worker.max_concurrency:
                return CandidateEvaluation(
                    worker_id=worker_id,
                    account_id=acct.account_id,
                    quota_scope_id=scope_id,
                    eligible=False,
                    reason=ErrorCode.CONCURRENCY_FULL,
                    freshness=freshness,
                    detail=f"worker {worker_id} max_concurrency reached",
                )

    return CandidateEvaluation(
        worker_id=worker_id,
        account_id=acct.account_id,
        quota_scope_id=scope_id,
        eligible=True,
        reason=None,
        score=eff_rem * worker.weight,
        effective_remaining=eff_rem,
        freshness=freshness,
        detail="eligible",
    )


def _simulate_claim(
    state: RuntimeRoutingState,
    worker_id: str,
    account_id: str,
    quota_scope_id: str,
    *,
    is_review: bool = False,
) -> RuntimeRoutingState:
    new_acct = dict(state.account_in_use)
    new_acct[account_id] = new_acct.get(account_id, 0) + 1
    new_worker = dict(state.worker_in_use)
    new_worker[worker_id] = new_worker.get(worker_id, 0) + 1
    new_scope = dict(state.scope_inflight)
    new_scope[quota_scope_id] = new_scope.get(quota_scope_id, 0) + 1
    return replace(
        state,
        global_in_use=state.global_in_use + 1,
        account_in_use=new_acct,
        worker_in_use=new_worker,
        scope_inflight=new_scope,
        review_inflight=state.review_inflight + (1 if is_review else 0),
    )


def review_all_roles_runnable(
    config: BrokerConfig,
    state: RuntimeRoutingState,
    shared_scopes: set[str],
    unresolved_shared_drivers: set[str],
    subs: Subscriptions | None = None,
) -> bool:
    """True iff every role in `review` pool has >= 1 eligible candidate in tier 1."""
    review_pool = config.pools.get("review")
    if review_pool is None or not review_pool.tiers:
        return False
    review_roles = [r.role_name for r in config.roles.values() if r.pool == "review"]
    if not review_roles:
        return False
    active_tiers = [t for t in review_pool.tiers if tier_is_active(t, state.now)]
    if not active_tiers:
        return False
    tier1_workers = active_tiers[0].workers
    for rname in review_roles:
        ok = any(
            _evaluate_worker_base(
                config, state, wid, rname, shared_scopes, unresolved_shared_drivers,
                check_concurrency=True, subs=subs,
            ).eligible
            for wid in tier1_workers
        )
        if not ok:
            return False
    return True


def compute_review_effective_reserved(
    config: BrokerConfig,
    state: RuntimeRoutingState,
    shared_scopes: set[str],
    unresolved_shared_drivers: set[str],
    subs: Subscriptions | None = None,
) -> int:
    """R_eff ∈ {0, 1} per §4.1.2."""
    review_pool = config.pools.get("review")
    if review_pool is None or review_pool.guaranteed_slots <= 0:
        return 0
    if state.review_inflight > 0:
        return 0
    return 1 if review_all_roles_runnable(config, state, shared_scopes, unresolved_shared_drivers, subs=subs) else 0


def route_turn(
    config: BrokerConfig,
    state: RuntimeRoutingState,
    role_name: str,
    *,
    requested_worker: str | None = None,
    explicit_override: bool = False,
    subs: Subscriptions | None = None,
) -> RouteDecision:
    """Deterministic 4-step tier arbitration & routing (§4.1.2 & §4.1.3).

    When ``requested_worker`` is provided (a ``worker_id`` or ``driver`` name),
    routing pins strictly to the matching worker(s) with ``explicit_override=True``
    so default ``roles_allowed`` / pool restrictions do not block explicit evaluation
    while all safety, capability, auth, quota, and concurrency checks remain enforced.
    """
    role = config.roles.get(role_name)
    if role is None:
        return RouteDecision(
            selected_worker_id=None,
            selected_tier_index=None,
            selected_tier_name=None,
            announce_fallback=False,
            error_code=ErrorCode.CONFIG_ERROR,
            evaluations=(),
            fallback_reason=f"unknown role {role_name}",
        )
    pool = config.pools.get(role.pool)
    if pool is None or not pool.tiers:
        return RouteDecision(
            selected_worker_id=None,
            selected_tier_index=None,
            selected_tier_name=None,
            announce_fallback=False,
            error_code=ErrorCode.CONFIG_ERROR,
            evaluations=(),
            fallback_reason=f"unknown or empty pool {role.pool}",
        )

    shared_scopes, unresolved_shared_drivers = aggregate_planner_shared_scopes(config, state)
    r_eff = compute_review_effective_reserved(config, state, shared_scopes, unresolved_shared_drivers, subs=subs)
    is_review_pool = pool.pool_name == "review"

    all_evals: list[CandidateEvaluation] = []
    degraded_reasons: list[str] = []

    def _eval_candidate(wid: str, *, override: bool = False) -> CandidateEvaluation:
        ev = _evaluate_worker_base(
            config,
            state,
            wid,
            role_name,
            shared_scopes,
            unresolved_shared_drivers,
            check_concurrency=True,
            explicit_override=override,
            subs=subs,
        )
        # Enforce review guaranteed_slots on non-review claims!
        if ev.eligible and not is_review_pool and r_eff > 0:
            assert ev.quota_scope_id is not None
            state_after = _simulate_claim(state, ev.worker_id, ev.account_id, ev.quota_scope_id)
            gmax = config.execution_defaults.global_max_concurrency
            global_ok = True if gmax is None else (state_after.global_in_use <= (gmax - r_eff))
            review_ok = review_all_roles_runnable(
                config, state_after, shared_scopes, unresolved_shared_drivers, subs=subs
            )
            if not (global_ok and review_ok):
                ev = replace(
                    ev,
                    eligible=False,
                    reason=ErrorCode.CONCURRENCY_FULL,
                    score=None,
                    detail="blocked by review.guaranteed_slots reservation",
                )
        return ev

    if role_name == "planner" and not (requested_worker and requested_worker.strip()):
        return RouteDecision(
            selected_worker_id=None,
            selected_tier_index=None,
            selected_tier_name=None,
            announce_fallback=False,
            error_code=ErrorCode.CONFIG_ERROR,
            evaluations=(),
            fallback_reason="role 'planner' requires an explicit user-chosen model ('fable' or 'neon'); default routing is disabled",
            review_effective_reserved=r_eff,
        )

    if requested_worker is not None and requested_worker.strip():
        explicit_candidates = resolve_requested_workers(config, requested_worker, role_name=role_name)
        if not explicit_candidates:
            msg = (
                f"role 'planner' only allows explicit Fable or Neon workers (got {requested_worker!r})"
                if role_name == "planner"
                else f"unknown requested worker or driver {requested_worker!r}"
            )
            return RouteDecision(
                selected_worker_id=None,
                selected_tier_index=None,
                selected_tier_name=None,
                announce_fallback=False,
                error_code=ErrorCode.CONFIG_ERROR,
                evaluations=(),
                fallback_reason=msg,
                review_effective_reserved=r_eff,
            )
        explicit_evals = [_eval_candidate(wid, override=True) for wid in explicit_candidates]
        eligible = [e for e in explicit_evals if e.eligible]
        if eligible:
            eligible.sort(
                key=lambda e: (
                    -(e.score if e.score is not None else -1.0),
                    state.worker_last_dispatched.get(e.worker_id, 0.0),
                    e.worker_id,
                )
            )
            winner = eligible[0]
            return RouteDecision(
                selected_worker_id=winner.worker_id,
                selected_tier_index=0,
                selected_tier_name="explicit",
                announce_fallback=False,
                error_code=None,
                evaluations=tuple(explicit_evals),
                fallback_reason=None,
                review_effective_reserved=r_eff,
            )
        reasons = [e.reason for e in explicit_evals if e.reason is not None]
        details = list(dict.fromkeys(e.detail for e in explicit_evals if e.detail))
        fb_reason = f"requested worker {requested_worker!r} unavailable"
        if details:
            fb_reason = f"{fb_reason} ({'; '.join(details)})"
        return RouteDecision(
            selected_worker_id=None,
            selected_tier_index=None,
            selected_tier_name=None,
            announce_fallback=False,
            error_code=pick_highest_priority_error(reasons),
            evaluations=tuple(explicit_evals),
            fallback_reason=fb_reason,
            review_effective_reserved=r_eff,
        )

    active_tiers = [t for t in pool.tiers if tier_is_active(t, state.now)]
    for tier_idx, tier in enumerate(active_tiers):
        tier_evals: list[CandidateEvaluation] = [_eval_candidate(wid, override=explicit_override) for wid in tier.workers]
        promoted_reasons: dict[str, str] = {}

        # Optional spillover promotion at primary tier (e.g. Codex helping `execution`
        # ONLY when primary hourly budget is tight AND spillover worker has ample quota
        # expiring soon).
        sp = pool.spillover
        if tier_idx == 0 and sp is not None and sp.enabled and sp.workers:
            primary_eligible = [e for e in tier_evals if e.eligible]
            primary_raw_rates = [
                rate
                for e in primary_eligible
                if e.quota_scope_id is not None
                and (rate := _raw_hourly_rate_7d(state.snapshots.get(e.quota_scope_id), state.now)) is not None
            ]
            if primary_raw_rates and max(primary_raw_rates) < sp.when_primary_below_pct_per_hour:
                tier_wids = set(tier.workers)
                for swid in sp.workers:
                    if swid in tier_wids:
                        continue
                    sev = _eval_candidate(swid)
                    if not sev.eligible or sev.quota_scope_id is None:
                        continue
                    # Gentle spillover cap: never pile multiple spillover tasks onto a smaller-tier worker.
                    if state.scope_inflight.get(sev.quota_scope_id, 0) >= sp.max_inflight:
                        continue
                    snap = state.snapshots.get(sev.quota_scope_id)
                    w7 = snap.windows.get("7d") if snap else None
                    if w7 is None:
                        continue
                    raw_rem = max(0.0, 100.0 - w7.used_pct)
                    h_left = _weekly_hours_left(w7, state.now)
                    if (
                        raw_rem >= sp.min_remaining_pct
                        and h_left is not None
                        and 0.0 < h_left <= sp.max_hours_to_reset
                    ):
                        reason = (
                            f"spillover: primary max {max(primary_raw_rates):.2f}%/h < "
                            f"{sp.when_primary_below_pct_per_hour:.2f}%/h & {swid} has "
                            f"{raw_rem:.0f}% rem resetting in {h_left:.1f}h"
                        )
                        promoted_reasons[swid] = reason
                        scaled_score = (sev.score * sp.score_weight) if sev.score is not None else None
                        tier_evals.append(replace(sev, score=scaled_score, detail=f"eligible ({reason})"))

        all_evals.extend(tier_evals)

        # Step 2: Select winner if >= 1 eligible
        eligible = [e for e in tier_evals if e.eligible]
        if eligible:
            # Sort: highest score DESC, oldest last_dispatched_at ASC (LRU), worker_id ASC
            eligible.sort(
                key=lambda e: (
                    -(e.score if e.score is not None else -1.0),
                    state.worker_last_dispatched.get(e.worker_id, 0.0),
                    e.worker_id,
                )
            )
            winner = eligible[0]
            fb_reason = promoted_reasons.get(winner.worker_id) or (
                "; ".join(degraded_reasons) if degraded_reasons else None
            )
            return RouteDecision(
                selected_worker_id=winner.worker_id,
                selected_tier_index=tier_idx,
                selected_tier_name=tier.name,
                announce_fallback=tier.announce_fallback or tier_idx > 0,
                error_code=None,
                evaluations=tuple(all_evals),
                fallback_reason=fb_reason,
                review_effective_reserved=r_eff,
            )

        # Step 3: Stay vs Degrade (strict total order)
        reasons = [e.reason for e in tier_evals if e.reason is not None]

        # 3(i): config_error > safety_violation -> STOP immediately, never degrade
        if ErrorCode.CONFIG_ERROR in reasons:
            return RouteDecision(
                None, None, None, False, ErrorCode.CONFIG_ERROR, tuple(all_evals), None, r_eff
            )
        if ErrorCode.SAFETY_VIOLATION in reasons:
            return RouteDecision(
                None, None, None, False, ErrorCode.SAFETY_VIOLATION, tuple(all_evals), None, r_eff
            )

        # 3(ii): concurrency_full & fallback_on_concurrency_full == False -> STOP
        if ErrorCode.CONCURRENCY_FULL in reasons and not pool.fallback_on_concurrency_full:
            return RouteDecision(
                None, None, None, False, ErrorCode.CONCURRENCY_FULL, tuple(all_evals), None, r_eff
            )

        # 3(iii): non-quota errors & fallback_on_non_quota_error == False -> STOP
        non_quota_present = [
            c
            for c in (ErrorCode.AUTH_ERROR, ErrorCode.AUTH_IDENTITY_MISMATCH, ErrorCode.PROTOCOL_ERROR)
            if c in reasons
        ]
        if non_quota_present and not pool.fallback_on_non_quota_error:
            return RouteDecision(
                None, None, None, False, non_quota_present[0], tuple(all_evals), None, r_eff
            )

        # 3(iv): Degrade to next tier
        deg = f"tier {tier.name} unavailable ({','.join(sorted({r.value for r in reasons}))})"
        if tier.name == "sticky":
            s_details = list(dict.fromkeys(e.detail for e in tier_evals if e.detail))
            if s_details:
                deg = f"{deg}: {'; '.join(s_details)}"
        degraded_reasons.append(deg)

    # Step 4: Exhausted all tiers
    all_reasons = [e.reason for e in all_evals if e.reason is not None]
    return RouteDecision(
        selected_worker_id=None,
        selected_tier_index=None,
        selected_tier_name=None,
        announce_fallback=False,
        error_code=pick_highest_priority_error(all_reasons),
        evaluations=tuple(all_evals),
        fallback_reason="; ".join(degraded_reasons) if degraded_reasons else None,
        review_effective_reserved=r_eff,
    )


_EFFORT_SUFFIX_RE = re.compile(r"-(?:low|medium|high|xhigh|max|ultra)$", re.IGNORECASE)
_CONTEXT_SUFFIX_RE = re.compile(r"\[[^\]]+\]$")


def canonical_model_family(model: str) -> str:
    """Normalize a model ID to its distinct model family so two Opus/GPT accounts never pair together."""
    low = _CONTEXT_SUFFIX_RE.sub("", model.strip().lower())
    low = _EFFORT_SUFFIX_RE.sub("", low)
    if low.startswith("claude-fable"):
        return "claude-fable"
    if low.startswith("claude-opus"):
        return "claude-opus"
    if low.startswith("claude-sonnet"):
        return "claude-sonnet"
    if low.startswith("claude-haiku"):
        return "claude-haiku"
    if low.startswith("gemini-") and "neon" in low:
        return "gemini-neon"
    if low.startswith("gemini-") and "argon" in low:
        return "gemini-argon"
    if low.startswith("gpt-"):
        return "gpt"
    if low.startswith("minimax-"):
        return "minimax"
    if low.startswith("glm-"):
        return "glm"
    if low.startswith("kimi-") or low.startswith("k3"):
        return "kimi"
    if low.startswith("deepseek-"):
        return "deepseek"
    if low.startswith("qwen"):
        return "qwen"
    # Volcengine Ark ids are model names (doubao-*), `ark-*` aliases or opaque endpoint ids (ep-*).
    if low.startswith("doubao") or low.startswith("ark-") or low.startswith("ep-"):
        return "volcengine"
    return low



# ---------------------------------------------------------------------------
# Multi-lane forward/adversary routing (plan 4.7, T31)
# ---------------------------------------------------------------------------

# Forward lanes are mutually exclusive by canonical model family so the same
# model never runs both forward1 and forward2 (P30).
_FORWARD_LANES: frozenset[str] = frozenset({"forward1", "forward2"})

# Which model families each lane prefers, in order. This is a preference, not a
# restriction: families that are not listed come after the listed ones.
LANE_PRIORITY_FAMILIES: dict[str, tuple[str, ...]] = {
    "forward1": ("claude-opus", "gemini-neon"),
    "forward2": ("claude-opus", "gemini-neon"),
    "adversary": ("minimax", "glm", "deepseek", "gpt"),
}


def _lane_priority(lane: str, family: str, tier_index: int) -> int:
    """How good a family is for a lane (smaller is better)."""
    order = LANE_PRIORITY_FAMILIES.get(lane, ())
    if family in order:
        return order.index(family)
    return len(order) + tier_index


def route_lanes(
    config: BrokerConfig,
    state: RuntimeRoutingState,
    role_name: str,
    *,
    missing: Sequence[str],
    used_families: Sequence[str] = (),
    used_forward_families: Sequence[str] = (),
    tried: Mapping[str, Sequence[str]] | None = None,
    tried_workers: Mapping[str, Sequence[str]] | None = None,
    passed: Mapping[str, Sequence[str]] | None = None,
    subs: Subscriptions | None = None,
) -> LaneRouteDecision:
    """Pick workers for missing lanes of the multi-lane forward/adversary review (plan 4.7, T31).

    Forward lanes (``forward1``, ``forward2``) are strictly mutually exclusive by
    ``canonical_model_family`` and skip ``used_forward_families`` so one model family
    never runs two forward lanes. ``adversary`` is not family-excluded and may share a
    family (or even a worker, subject to ``_simulate_claim`` concurrency/quota checks)
    with a forward lane; ``used_families`` acts as a soft preference so a third unused
    family is always picked first when available. Fable never enters, and only models
    listed in ``passed`` (when provided) may enter.
    """
    lanes = [lane for lane in missing if lane]
    if not lanes:
        return LaneRouteDecision((), None, "no lane is missing")
    role = config.roles.get(role_name)
    if role is None:
        return LaneRouteDecision((), ErrorCode.CONFIG_ERROR, f"unknown role {role_name}")
    pool = config.pools.get(role.pool)
    if pool is None or not pool.tiers:
        return LaneRouteDecision((), ErrorCode.CONFIG_ERROR, f"unknown or empty pool {role.pool}")

    used = frozenset(str(f) for f in used_families if f)
    used_fwd = frozenset(str(f) for f in used_forward_families if f)
    tried_map: dict[str, set[str]] = {
        str(lane): {str(f) for f in families} for lane, families in (tried or {}).items()
    }
    tried_worker_map: dict[str, set[str]] = {
        str(lane): {str(w) for w in workers} for lane, workers in (tried_workers or {}).items()
    }

    shared_scopes, unresolved_shared_drivers = aggregate_planner_shared_scopes(config, state)
    is_review_pool = pool.pool_name == "review"

    ordered: list[tuple[int, str, CandidateEvaluation]] = []
    seen_wids: set[str] = set()
    active_tiers = [t for t in pool.tiers if tier_is_active(t, state.now)]
    for tier_idx, tier in enumerate(active_tiers):
        for wid in tier.workers:
            if wid in seen_wids:
                continue
            seen_wids.add(wid)
            if is_fable_worker(config.workers[wid]):
                # Fable never reviews a plan lane, so it is not even looked at.
                continue
            ev = _evaluate_worker_base(
                config, state, wid, role_name, shared_scopes, unresolved_shared_drivers,
                check_concurrency=True, subs=subs,
            )
            ordered.append((tier_idx, wid, ev))

    all_evals = tuple(ev for _, _, ev in ordered)
    for _, _, ev in ordered:
        if ev.reason in (ErrorCode.CONFIG_ERROR, ErrorCode.SAFETY_VIOLATION):
            return LaneRouteDecision((), ev.reason, ev.detail, all_evals)

    def _allowed_for_lane(lane: str, model: str, family: str) -> bool:
        if passed is None:
            return True
        allowed = passed.get(lane)
        if allowed is None:
            return False
        allowed_set = {str(x) for x in allowed}
        return model in allowed_set or family in allowed_set

    # Workers in the pool (excluding Fable) that match the approved list for at least one missing lane.
    in_passed: list[tuple[int, str, CandidateEvaluation]] = []
    for tier_idx, wid, ev in ordered:
        worker = config.workers[wid]
        family = canonical_model_family(worker.model)
        if any(_allowed_for_lane(lane, worker.model, family) for lane in lanes):
            in_passed.append((tier_idx, wid, ev))

    # One candidate list per lane (note: used_families is a soft preference, not a hard skip).
    candidates: dict[str, list[tuple[str, str, int, CandidateEvaluation]]] = {lane: [] for lane in lanes}
    for tier_idx, wid, ev in ordered:
        if not ev.eligible or ev.quota_scope_id is None:
            continue
        worker = config.workers[wid]
        if is_fable_worker(worker):
            continue
        family = canonical_model_family(worker.model)
        for lane in lanes:
            if lane in _FORWARD_LANES and family in used_fwd:
                continue
            if family in tried_map.get(lane, set()):
                continue
            if wid in tried_worker_map.get(lane, set()):
                continue
            if not _allowed_for_lane(lane, worker.model, family):
                continue
            candidates[lane].append((wid, family, tier_idx, ev))

    best_key: tuple | None = None
    best_picks: tuple[tuple[str, str], ...] = ()

    def _walk(
        index: int,
        state_now: RuntimeRoutingState,
        forward_families_now: frozenset[str],
        occupied_families_now: frozenset[str],
        batch_workers_now: frozenset[str],
        family_reuse_count: int,
        worker_reuse_count: int,
        acc: list[tuple[Any, ...]],
    ) -> None:
        nonlocal best_key, best_picks
        if index >= len(lanes):
            if not acc:
                return
            key = (
                -len(acc),
                family_reuse_count,
                worker_reuse_count,
                sum(item[3] for item in acc),
                tuple(item[3] for item in acc),
                sum(item[6] for item in acc),
                -sum(item[4] for item in acc),
                sum(item[5] for item in acc),
                tuple(item[0] for item in acc),
                tuple(sorted(item[1] for item in acc)),
            )
            if best_key is None or key < best_key:
                best_key = key
                best_picks = tuple((str(item[0]), str(item[1])) for item in acc)
            return
        lane = lanes[index]
        is_fwd = lane in _FORWARD_LANES
        for wid, family, tier_idx, base_ev in candidates[lane]:
            if is_fwd and family in forward_families_now:
                continue
            if acc:
                ev_now = _evaluate_worker_base(
                    config,
                    state_now,
                    wid,
                    role_name,
                    shared_scopes,
                    unresolved_shared_drivers,
                    check_concurrency=True,
                    subs=subs,
                )
                if not ev_now.eligible or ev_now.quota_scope_id is None:
                    continue
            else:
                ev_now = base_ev
            assert ev_now.quota_scope_id is not None
            next_state = _simulate_claim(
                state_now, wid, ev_now.account_id, ev_now.quota_scope_id, is_review=is_review_pool
            )
            score = ev_now.score if ev_now.score is not None else -1.0
            lru = state.worker_last_dispatched.get(wid, 0.0)
            acc.append((lane, wid, family, _lane_priority(lane, family, tier_idx), score, lru, tier_idx))
            _walk(
                index + 1,
                next_state,
                forward_families_now | (frozenset({family}) if is_fwd else frozenset()),
                occupied_families_now | frozenset({family}),
                batch_workers_now | frozenset({wid}),
                family_reuse_count + (1 if family in occupied_families_now else 0),
                worker_reuse_count + (1 if wid in batch_workers_now else 0),
                acc,
            )
            acc.pop()
        # This lane may stay empty (e.g. single model family leaves forward2 empty,
        # or max_concurrency=1 runs one lane per batch).
        _walk(
            index + 1,
            state_now,
            forward_families_now,
            occupied_families_now,
            batch_workers_now,
            family_reuse_count,
            worker_reuse_count,
            acc,
        )

    _walk(0, state, used_fwd, used, frozenset(), 0, 0, [])

    if best_picks:
        return LaneRouteDecision(best_picks, None, None, all_evals)

    # Three distinct failure branches when no lane can be picked (T31, P2-1, P2-3):
    # (a) Approved list (excluding Fable) has no matching worker in the review pool.
    if not in_passed:
        return LaneRouteDecision(
            (),
            None,
            "能用名单（不含 Fable）在审核池里没有匹配的模型",
            all_evals,
        )

    eligible_in_passed = [
        (tier_idx, wid, ev) for tier_idx, wid, ev in in_passed if ev.eligible and ev.quota_scope_id is not None
    ]
    ineligible_in_passed = [
        (tier_idx, wid, ev) for tier_idx, wid, ev in in_passed if not (ev.eligible and ev.quota_scope_id is not None)
    ]

    # (b) Approved workers exist in the pool, but all are currently ineligible due to broker checks.
    if not eligible_in_passed:
        reasons = [ev.reason for _, _, ev in ineligible_in_passed if ev.reason is not None]
        err_code = pick_highest_priority_error(reasons)
        details = "; ".join(f"{wid}: {ev.detail}" for _, wid, ev in ineligible_in_passed if ev.detail)
        reason_text = f"能用名单里没有当前可用的模型（{details}）" if details else "能用名单里没有当前可用的模型"
        return LaneRouteDecision((), err_code, reason_text, all_evals)

    # (c) Approved workers are eligible, but all were excluded by used_forward_families / tried / tried_workers.
    reason_text = "名单内当前可用的模型均已在本轮试过或已占满正向路，无法再排"
    if ineligible_in_passed:
        details = "; ".join(f"{wid}: {ev.detail}" for _, wid, ev in ineligible_in_passed if ev.detail)
        if details:
            reason_text += f"；名单内其余模型不可用：{details}"
    return LaneRouteDecision((), None, reason_text, all_evals)

def route_turn_fanout(
    config: BrokerConfig,
    state: RuntimeRoutingState,
    role_name: str,
    *,
    fanout: int = 2,
    subs: Subscriptions | None = None,
) -> FanoutRouteDecision:
    """Select up to ``fanout`` (1 or 2) eligible workers from distinct model families, highest tiers first.

    Uses non-greedy pair search for ``fanout == 2`` so shared-account concurrency limits
    never miss a valid 2-model pair (e.g. ``Neon + Claude Opus`` when AGY has 1 slot left).
    Automatically degrades to 1 worker when only 1 distinct model is eligible.
    """
    if fanout <= 1:
        dec = route_turn(config, state, role_name, subs=subs)
        if dec.selected_worker_id is None:
            return FanoutRouteDecision((), False, dec.fallback_reason, dec.error_code, dec.evaluations)
        return FanoutRouteDecision((dec.selected_worker_id,), False, None, None, dec.evaluations)

    role = config.roles.get(role_name)
    if role is None:
        return FanoutRouteDecision((), False, f"unknown role {role_name}", ErrorCode.CONFIG_ERROR)
    pool = config.pools.get(role.pool)
    if pool is None or not pool.tiers:
        return FanoutRouteDecision((), False, f"unknown or empty pool {role.pool}", ErrorCode.CONFIG_ERROR)

    shared_scopes, unresolved_shared_drivers = aggregate_planner_shared_scopes(config, state)
    is_review_pool = pool.pool_name == "review"

    # Evaluate every unique worker across tiers once in priority order.
    ordered: list[tuple[int, str, CandidateEvaluation]] = []
    seen_wids: set[str] = set()
    active_tiers = [t for t in pool.tiers if tier_is_active(t, state.now)]
    for tier_idx, tier in enumerate(active_tiers):
        for wid in tier.workers:
            if wid in seen_wids:
                continue
            seen_wids.add(wid)
            ev = _evaluate_worker_base(
                config, state, wid, role_name, shared_scopes, unresolved_shared_drivers,
                check_concurrency=True, subs=subs,
            )
            ordered.append((tier_idx, wid, ev))

    all_evals = tuple(ev for _, _, ev in ordered)
    for _, _, ev in ordered:
        if ev.reason in (ErrorCode.CONFIG_ERROR, ErrorCode.SAFETY_VIOLATION):
            return FanoutRouteDecision((), False, ev.detail, ev.reason, all_evals)

    eligible_first = [(t_idx, wid, ev) for t_idx, wid, ev in ordered if ev.eligible and ev.quota_scope_id is not None]
    if not eligible_first:
        reasons = [ev.reason for _, _, ev in ordered if ev.reason is not None]
        return FanoutRouteDecision((), False, "no eligible review workers", pick_highest_priority_error(reasons), all_evals)

    # Non-greedy pair enumeration across eligible workers with distinct model families.
    best_pair_key: tuple | None = None
    best_pair: tuple[str, str] | None = None
    for idx1, (t1, wid1, ev1) in enumerate(eligible_first):
        fam1 = canonical_model_family(config.workers[wid1].model)
        assert ev1.quota_scope_id is not None
        state_after_1 = _simulate_claim(state, wid1, ev1.account_id, ev1.quota_scope_id, is_review=is_review_pool)
        s1 = ev1.score if ev1.score is not None else -1.0
        lru1 = state.worker_last_dispatched.get(wid1, 0.0)
        for idx2, (t2, wid2, _) in enumerate(eligible_first):
            if idx2 <= idx1:
                continue
            fam2 = canonical_model_family(config.workers[wid2].model)
            if fam1 == fam2:
                continue
            ev2 = _evaluate_worker_base(
                config,
                state_after_1,
                wid2,
                role_name,
                shared_scopes,
                unresolved_shared_drivers,
                check_concurrency=True,
                subs=subs,
            )
            if not ev2.eligible:
                continue
            s2 = ev2.score if ev2.score is not None else -1.0
            lru2 = state.worker_last_dispatched.get(wid2, 0.0)
            key = (min(t1, t2), max(t1, t2), -(s1 + s2), lru1, lru2, wid1, wid2)
            if best_pair_key is None or key < best_pair_key:
                best_pair_key = key
                best_pair = (wid1, wid2)

    if best_pair is not None:
        return FanoutRouteDecision(best_pair, False, None, None, all_evals)

    # Only 1 distinct model is currently eligible -> degrade cleanly to single-route.
    eligible_first.sort(
        key=lambda item: (
            item[0],
            -(item[2].score if item[2].score is not None else -1.0),
            state.worker_last_dispatched.get(item[1], 0.0),
            item[1],
        )
    )
    winner_wid = eligible_first[0][1]
    return FanoutRouteDecision(
        (winner_wid,),
        degraded_to_single=True,
        degraded_reason="only 1 distinct eligible model available in review pool",
        error_code=None,
        evaluations=all_evals,
    )
