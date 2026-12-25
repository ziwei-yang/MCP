"""Core data models, canonical enums, and immutable safety constants."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
import fnmatch
from typing import Any


# Built-in immutable safety ban — cannot be removed or weakened by config.yaml.
BUILTIN_FORBIDDEN_MODEL_PATTERNS: tuple[str, ...] = ("fable", "*fable*")

# Strict allowed stages for the explicit user-invoked `planner` role (mutually exclusive).
PLANNER_STAGES: frozenset[str] = frozenset({"part1_logic", "part2_tech"})

# Strict task_id validation to prevent shell/command injection.
TASK_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,63}$"


def normalize_model_id(model: str) -> str:
    return model.strip().lower()


def is_model_forbidden(
    model: str,
    extra_forbidden: tuple[str, ...] = (),
    *,
    allow_fable: bool = False,
) -> bool:
    norm = normalize_model_id(model)
    if not norm:
        return True
    patterns = extra_forbidden if allow_fable else (*BUILTIN_FORBIDDEN_MODEL_PATTERNS, *extra_forbidden)
    for pat in patterns:
        p = pat.strip().lower()
        if not p:
            continue
        if norm == p or fnmatch.fnmatchcase(norm, p):
            return True
    return False


class ErrorCode(StrEnum):
    # Scheduling & execution errors
    CONFIG_ERROR = "config_error"
    SAFETY_VIOLATION = "safety_violation"
    AUTH_ERROR = "auth_error"
    AUTH_IDENTITY_MISMATCH = "auth_identity_mismatch"
    ACCOUNT_DISABLED = "account_disabled"
    PERMISSION_ERROR = "permission_error"
    PROTOCOL_ERROR = "protocol_error"
    QUOTA_EXCEEDED = "quota_exceeded"
    QUOTA_BLOCKED = "quota_blocked"
    COOLDOWN = "cooldown"
    TRANSIENT_RATE_LIMIT = "transient_rate_limit"
    CONCURRENCY_FULL = "concurrency_full"
    DISABLED = "disabled"
    CAPABILITY_UNSUPPORTED = "capability_unsupported"
    TIMEOUT = "timeout"
    TASK_FAILED = "task_failed"
    # Apply & task precondition errors
    REPO_APPLY_RECOVERY_REQUIRED = "repo_apply_recovery_required"
    APPLY_IN_PROGRESS = "apply_in_progress"
    PATCH_MISMATCH = "patch_mismatch"
    REVIEW_NOT_APPROVED = "review_not_approved"
    PLAN_REVIEW_REQUIRED = "plan_review_required"
    CONFLICT_MANUAL = "conflict_manual"


# Strict total order for exhausted-pool error reporting (§4.1.3 step 4).
ERROR_PRIORITY_ORDER: tuple[ErrorCode, ...] = (
    ErrorCode.CONFIG_ERROR,
    ErrorCode.SAFETY_VIOLATION,
    ErrorCode.AUTH_ERROR,
    ErrorCode.AUTH_IDENTITY_MISMATCH,
    ErrorCode.PROTOCOL_ERROR,
    ErrorCode.QUOTA_BLOCKED,
    ErrorCode.COOLDOWN,
    ErrorCode.CONCURRENCY_FULL,
    ErrorCode.DISABLED,
    ErrorCode.CAPABILITY_UNSUPPORTED,
)


def pick_highest_priority_error(codes: list[ErrorCode]) -> ErrorCode:
    if not codes:
        return ErrorCode.CONFIG_ERROR
    rank = {c: i for i, c in enumerate(ERROR_PRIORITY_ORDER)}
    return min(codes, key=lambda c: rank.get(c, len(ERROR_PRIORITY_ORDER)))


class AttemptStatus(StrEnum):
    QUEUED = "queued"
    STARTING = "starting"
    RUNNING = "running"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


ACTIVE_ATTEMPT_STATUSES: frozenset[AttemptStatus] = frozenset(
    {AttemptStatus.STARTING, AttemptStatus.RUNNING, AttemptStatus.CANCELLING}
)

TERMINAL_ATTEMPT_STATUSES: frozenset[AttemptStatus] = frozenset(
    {AttemptStatus.COMPLETED, AttemptStatus.FAILED, AttemptStatus.CANCELLED}
)


class ApplyStatus(StrEnum):
    NONE = "none"
    APPLYING = "applying"
    APPLIED = "applied"
    CONFLICT_MANUAL = "conflict_manual"
    RESOLVED_APPLIED = "resolved_applied"
    RESOLVED_ABORTED = "resolved_aborted"
    DISCARDED = "discarded"


# Task apply_status values that forbid new reply_task / run / new apply.
BLOCKED_TASK_APPLY_STATUSES: frozenset[ApplyStatus] = frozenset(
    {
        ApplyStatus.APPLYING,
        ApplyStatus.CONFLICT_MANUAL,
        ApplyStatus.APPLIED,
        ApplyStatus.RESOLVED_APPLIED,
        ApplyStatus.RESOLVED_ABORTED,
        ApplyStatus.DISCARDED,
    }
)


class ReviewVerdict(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    CHANGES_REQUESTED = "changes_requested"
    BLOCKED = "blocked"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ProcessState(StrEnum):
    CONFIRMED_ALIVE = "confirmed_alive"
    CONFIRMED_GONE = "confirmed_gone"
    UNVERIFIABLE = "unverifiable"


class Freshness(StrEnum):
    FRESH = "fresh"
    STALE = "stale"
    UNKNOWN = "unknown"


class RoleMode(StrEnum):
    READ_ONLY = "read_only"
    WRITE = "write"


# --- Config models ---


@dataclass(frozen=True)
class QuotaDefaults:
    ttl_seconds: int = 180
    refresh_wait_budget_seconds: int = 6
    probe_timeout_seconds: int = 6
    probe_max_concurrency: int = 3
    probe_error_backoff_seconds: int = 30
    stale_max_age_seconds: int = 900
    cooldown_default_seconds: int = 1800
    block_above_5h_pct: float = 90.0
    block_above_7d_pct: float = 92.0
    inflight_penalty_pct: float = 5.0
    local_window_seconds: int = 18000
    local_window_budget: int = 20


@dataclass(frozen=True)
class ExecutionDefaults:
    global_max_concurrency: int | None = None
    startup_lease_seconds: int = 30
    turn_timeout_seconds: int = 59940
    kill_grace_seconds: int = 5
    log_retention_days: int = 3
    max_log_bytes: int = 10_485_760
    session_retention_hours: int = 72
    worktree_retention_hours: int = 72
    max_sessions_mb: int = 3072
    auto_gc_interval_seconds: int = 3600
    min_free_disk_gb: int = 15


@dataclass(frozen=True)
class SafetyDefaults:
    extra_forbidden_models: tuple[str, ...] = ()


@dataclass(frozen=True)
class DriverProbeConfig:
    enabled: bool = True
    timeout_seconds: int | None = None


@dataclass(frozen=True)
class DriverConfig:
    driver_id: str
    binary: str
    enabled: bool = True
    capabilities: tuple[RoleMode, ...] = (RoleMode.READ_ONLY, RoleMode.WRITE)
    probe: DriverProbeConfig = field(default_factory=DriverProbeConfig)
    allowed_models: tuple[str, ...] = ()
    default_args: tuple[str, ...] = ()


@dataclass(frozen=True)
class AuthIsolationConfig:
    mode: str = "default"  # "default" | "isolated"
    env: dict[str, str] = field(default_factory=dict)
    extra_args: tuple[str, ...] = ()


@dataclass(frozen=True)
class QuotaOverride:
    block_above_5h_pct: float | None = None
    block_above_7d_pct: float | None = None
    local_window_budget: int | None = None
    reserve_per_hour_pct: float | None = None
    reserve_per_day_pct: float | None = None
    max_reserve_pct: float | None = None
    max_reserve_5h_pct: float | None = None
    inflight_hold_5h_pct: float | None = None
    inflight_hold_7d_pct: float | None = None
    # True only when the raw config.yaml dict explicitly contained the key above (never for builtin
    # defaults injected by the parser). Manually pinned holds must never be auto-scaled by plan capacity.
    inflight_hold_5h_explicit: bool = False
    inflight_hold_7d_explicit: bool = False


@dataclass(frozen=True)
class BlackoutWindow:
    days: tuple[int, ...] = ()  # 0=Mon .. 6=Sun; empty means all 7 days
    hours: str = ""  # "HH:MM-HH:MM" half-open [start, end)
    tz: str = "Asia/Hong_Kong"
    reason: str = ""
    always_blocked: bool = False  # fail-closed sentinel when schedule entry is invalid


@dataclass(frozen=True)
class AccountConfig:
    account_id: str
    driver: str
    enabled: bool = True
    label: str = ""
    is_planner_shared: bool = False
    auth_isolation: AuthIsolationConfig = field(default_factory=AuthIsolationConfig)
    passive_quota_cache: str | None = None
    max_concurrency: int | None = None
    quota_overrides: dict[str, QuotaOverride] = field(default_factory=dict)
    blackout_windows: tuple[BlackoutWindow, ...] = ()


@dataclass(frozen=True)
class WorkerConfig:
    worker_id: str
    account: str
    quota_bucket: str
    model: str
    enabled: bool = True
    weight: float = 1.0
    effort: str | None = None
    max_concurrency: int | None = None
    roles_allowed: tuple[str, ...] | None = None
    quota_overrides: QuotaOverride | None = None

    @property
    def quota_key(self) -> str:
        return f"{self.account}:{self.quota_bucket}"


@dataclass(frozen=True)
class RoleConfig:
    role_name: str
    pool: str
    mode: RoleMode


@dataclass(frozen=True)
class TierConfig:
    name: str
    workers: tuple[str, ...]
    strategy: str = "remaining_weighted"
    announce_fallback: bool = False
    active_hours: str | None = None
    active_tz: str = "Asia/Hong_Kong"


@dataclass(frozen=True)
class SpilloverConfig:
    workers: tuple[str, ...]
    when_primary_below_pct_per_hour: float = 0.55
    min_remaining_pct: float = 20.0
    max_hours_to_reset: float = 36.0
    max_inflight: int = 1
    score_weight: float = 0.25
    enabled: bool = True


@dataclass(frozen=True)
class PoolConfig:
    pool_name: str
    tiers: tuple[TierConfig, ...]
    fallback_on_non_quota_error: bool = False
    fallback_on_concurrency_full: bool = False
    guaranteed_slots: int = 0
    spillover: SpilloverConfig | None = None


@dataclass(frozen=True)
class BrokerConfig:
    schema_version: int
    quota_defaults: QuotaDefaults
    execution_defaults: ExecutionDefaults
    safety_defaults: SafetyDefaults
    drivers: dict[str, DriverConfig]
    accounts: dict[str, AccountConfig]
    workers: dict[str, WorkerConfig]
    roles: dict[str, RoleConfig]
    pools: dict[str, PoolConfig]
    config_hash: str = ""
    config_generation: int = 0


# --- Runtime quota & routing state ---


@dataclass(frozen=True)
class WindowUsage:
    window: str  # "5h" | "7d"
    used_pct: float  # 0..100
    resets_at: float | None = None
    required: bool = True


@dataclass(frozen=True)
class QuotaSnapshot:
    quota_scope_id: str
    driver: str
    bucket: str
    windows: dict[str, WindowUsage]  # keyed by "5h", "7d"
    ordinary_usage_allowed: bool = True
    probe_seq: int = 0
    probe_started_at: float = 0.0
    observed_at: float = 0.0
    source: str = "cli_probe"
    last_error: str | None = None
    balance_amount: float | None = None
    balance_currency: str | None = None


@dataclass(frozen=True)
class CooldownState:
    quota_scope_id: str
    cooldown_until: float
    invalidated_seq: int
    reason: str = "quota_exceeded"


@dataclass(frozen=True)
class StickyBlockState:
    quota_scope_id: str
    blocked_seq: int
    blocked_at: float
    resets_at: float | None = None


@dataclass(frozen=True)
class AccountRuntimeInfo:
    account_id: str
    account_subject: str | None  # None means unresolved
    subject_hash: str | None
    auth_error: ErrorCode | None = None  # auth_error / auth_identity_mismatch / protocol_error
    cred_fingerprint: str | None = None


@dataclass(frozen=True)
class CandidateEvaluation:
    worker_id: str
    account_id: str
    quota_scope_id: str | None
    eligible: bool
    reason: ErrorCode | None = None
    score: float | None = None
    effective_remaining: float | None = None
    freshness: Freshness = Freshness.UNKNOWN
    detail: str = ""


@dataclass(frozen=True)
class RouteDecision:
    selected_worker_id: str | None
    selected_tier_index: int | None
    selected_tier_name: str | None
    announce_fallback: bool
    error_code: ErrorCode | None
    evaluations: tuple[CandidateEvaluation, ...]
    fallback_reason: str | None = None
    review_effective_reserved: int = 0


@dataclass(frozen=True)
class RuntimeRoutingState:
    now: float
    account_info: dict[str, AccountRuntimeInfo]
    snapshots: dict[str, QuotaSnapshot]  # keyed by quota_scope_id
    cooldowns: dict[str, CooldownState]  # keyed by quota_scope_id
    sticky_blocks: dict[str, StickyBlockState]  # keyed by quota_scope_id
    global_in_use: int
    account_in_use: dict[str, int]
    worker_in_use: dict[str, int]
    scope_inflight: dict[str, int]  # starting|running|cancelling per quota_scope_id
    scope_unreconciled_ended: dict[str, int]  # ran & ended >= probe_started_at
    scope_local_recent_runs: dict[str, int]  # runs inside local_window_seconds
    review_inflight: int  # review pool attempts in starting|running|cancelling
    worker_last_dispatched: dict[str, float]  # worker_id -> timestamp (0.0 if never)
    driver_extra_errors: dict[str, ErrorCode] = field(default_factory=dict)


@dataclass(frozen=True)
class ReviewPolicy:
    fanout: int = 1


@dataclass(frozen=True)
class FanoutRouteDecision:
    selected_worker_ids: tuple[str, ...]
    degraded_to_single: bool = False
    degraded_reason: str | None = None
    error_code: ErrorCode | None = None
    evaluations: tuple[CandidateEvaluation, ...] = ()


@dataclass(frozen=True)
class LaneRouteDecision:
    """The workers picked for the lanes that are still missing (plan 4.7)."""

    picks: tuple[tuple[str, str], ...] = ()
    error_code: ErrorCode | None = None
    reason: str | None = None
    evaluations: tuple[CandidateEvaluation, ...] = ()

    @property
    def picked_workers(self) -> dict[str, str]:
        return {lane: worker_id for lane, worker_id in self.picks}


@dataclass(frozen=True)
class ProbeResult:
    account_id: str
    driver: str
    account_subject: str | None
    cred_fingerprint: str | None
    snapshots_by_bucket: dict[str, QuotaSnapshot]
    error_code: ErrorCode | None = None
    error_detail: str = ""
    raw_meta: dict[str, Any] = field(default_factory=dict)
