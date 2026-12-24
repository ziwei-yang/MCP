"""Strict multi-service x multi-account config.yaml parser, validator, and publisher (§4.5)."""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import os
from pathlib import Path
import re
import stat
import threading
from typing import Any

import yaml

from agent_broker.models import (
    AccountConfig,
    AuthIsolationConfig,
    BlackoutWindow,
    BrokerConfig,
    DriverConfig,
    DriverProbeConfig,
    ExecutionDefaults,
    PoolConfig,
    QuotaDefaults,
    QuotaOverride,
    ReviewPolicy,
    RoleConfig,
    RoleMode,
    SafetyDefaults,
    SpilloverConfig,
    TierConfig,
    WorkerConfig,
    is_model_forbidden,
)


class ConfigValidationError(ValueError):
    """Raised when config.yaml fails schema, safety, or isolation validation."""


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """PyYAML SafeLoader that strictly rejects duplicate keys at any nesting level."""


def _construct_mapping_no_duplicates(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ConfigValidationError(f"Duplicate YAML key detected: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping_no_duplicates
)


# Default declared buckets per built-in driver (adapters can extend this map).
DEFAULT_DRIVER_BUCKETS: dict[str, frozenset[str]] = {
    "agy": frozenset({"gemini", "3p", "argon"}),
    "claude": frozenset({"default"}),
    "codex": frozenset({"default"}),
    "glm": frozenset({"default"}),
    "kimi": frozenset({"default"}),
    "minimax": frozenset({"default"}),
    "anthropic_compat": frozenset({"default"}),
    "deepseek": frozenset({"default"}),
    "bailian": frozenset({"default"}),
    "volcengine": frozenset({"default"}),
}

# Default home/config directory resolution per built-in driver for realpath collision checks.
DEFAULT_DRIVER_DIRS: dict[str, tuple[str, str]] = {
    # driver -> (env_var_name, default_path)
    "agy": ("HOME", "~/.gemini/antigravity-cli"),
    "claude": ("CLAUDE_CONFIG_DIR", "~/.claude"),
    "codex": ("CODEX_HOME", "~/.codex"),
    "glm": ("GLM_CONFIG_DIR", "~/.config/agent-broker/glm_acc01"),
    "kimi": ("KIMI_CONFIG_DIR", "~/.config/agent-broker/kimi_acc01"),
    "minimax": ("MINIMAX_CONFIG_DIR", "~/.config/agent-broker/minimax_acc01"),
    "anthropic_compat": ("COMPAT_CONFIG_DIR", "~/.config/agent-broker/compat_acc01"),
    "deepseek": ("DEEPSEEK_CONFIG_DIR", "~/.config/agent-broker/deepseek_acc01"),
    "bailian": ("BAILIAN_CONFIG_DIR", "~/.config/agent-broker/bailian_acc01"),
    "volcengine": ("VOLCENGINE_CONFIG_DIR", "~/.config/agent-broker/volcengine_acc01"),
}

# Anthropic-compatible drivers (one adapter, see adapters/anthropic_compat.py). Besides their own
# ``<PREFIX>_CONFIG_DIR`` they all accept the shared ``COMPAT_CONFIG_DIR`` / ``COMPAT_BASE_URL``.
COMPAT_DRIVERS: frozenset[str] = frozenset({"anthropic_compat", "deepseek", "bailian", "volcengine"})
COMPAT_CONFIG_DIR_ENV = "COMPAT_CONFIG_DIR"
COMPAT_BASE_URL_ENV = "COMPAT_BASE_URL"

SECRET_KEY_SUBSTRINGS = ("token", "secret", "api_key", "apikey", "password", "credential")


def _reject_unknown_keys(obj: dict[str, Any], allowed: set[str], ctx: str) -> None:
    unknown = set(obj.keys()) - allowed
    if unknown:
        raise ConfigValidationError(f"Unknown key(s) in {ctx}: {sorted(unknown)}")


def _require_dict(val: Any, ctx: str) -> dict[str, Any]:
    if not isinstance(val, dict):
        raise ConfigValidationError(f"{ctx} must be a mapping")
    return val


def _require_pos_int(val: Any, ctx: str, *, min_val: int = 1) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < min_val:
        raise ConfigValidationError(f"{ctx} must be an integer >= {min_val}")
    return val


def _require_optional_concurrency(val: Any, ctx: str) -> int | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ConfigValidationError(f"{ctx} must be null, 0 (unlimited), or an integer >= 1")
    return None if val == 0 else val


def _require_pct(val: Any, ctx: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not (0 < float(val) <= 100.0):
        raise ConfigValidationError(f"{ctx} must be a number in (0, 100]")
    return float(val)


def _check_no_plaintext_secrets_in_env(env: dict[str, str], ctx: str) -> None:
    for k, v in env.items():
        lk = k.lower()
        # Allow *_ENV indirect references or path-like config dirs, reject raw keys/tokens.
        if any(s in lk for s in SECRET_KEY_SUBSTRINGS) and not lk.endswith("_env") and not lk.endswith("_dir"):
            raise ConfigValidationError(
                f"{ctx}.env[{k!r}] appears to embed a plaintext secret; only isolated directory paths or *_ENV references are permitted"
            )
        if isinstance(v, str) and (v.startswith("sk-") or v.startswith("ya29.")):
            raise ConfigValidationError(f"{ctx}.env[{k!r}] contains a plaintext API key / OAuth token")


def _require_nonneg_pct(val: Any, ctx: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not (0.0 <= float(val) <= 100.0):
        raise ConfigValidationError(f"{ctx} must be a number in [0, 100]")
    return float(val)


def _parse_quota_override(raw: Any, ctx: str) -> QuotaOverride:
    d = _require_dict(raw, ctx)
    _reject_unknown_keys(
        d,
        {
            "block_above_5h_pct",
            "block_above_7d_pct",
            "local_window_budget",
            "reserve_per_hour_pct",
            "reserve_per_day_pct",
            "max_reserve_pct",
            "max_reserve_5h_pct",
            "inflight_hold_5h_pct",
            "inflight_hold_7d_pct",
        },
        ctx,
    )
    b5 = _require_pct(d["block_above_5h_pct"], f"{ctx}.block_above_5h_pct") if "block_above_5h_pct" in d else None
    b7 = _require_pct(d["block_above_7d_pct"], f"{ctx}.block_above_7d_pct") if "block_above_7d_pct" in d else None
    lbud = (
        _require_pos_int(d["local_window_budget"], f"{ctx}.local_window_budget")
        if "local_window_budget" in d
        else None
    )
    r_hr = (
        _require_nonneg_pct(d["reserve_per_hour_pct"], f"{ctx}.reserve_per_hour_pct")
        if "reserve_per_hour_pct" in d
        else None
    )
    r_day = (
        _require_nonneg_pct(d["reserve_per_day_pct"], f"{ctx}.reserve_per_day_pct")
        if "reserve_per_day_pct" in d
        else None
    )
    r_max = (
        _require_nonneg_pct(d["max_reserve_pct"], f"{ctx}.max_reserve_pct")
        if "max_reserve_pct" in d
        else None
    )
    r_5h = (
        _require_nonneg_pct(d["max_reserve_5h_pct"], f"{ctx}.max_reserve_5h_pct")
        if "max_reserve_5h_pct" in d
        else None
    )
    h_5h = (
        _require_nonneg_pct(d["inflight_hold_5h_pct"], f"{ctx}.inflight_hold_5h_pct")
        if "inflight_hold_5h_pct" in d
        else None
    )
    h_7d = (
        _require_nonneg_pct(d["inflight_hold_7d_pct"], f"{ctx}.inflight_hold_7d_pct")
        if "inflight_hold_7d_pct" in d
        else None
    )
    return QuotaOverride(
        block_above_5h_pct=b5,
        block_above_7d_pct=b7,
        local_window_budget=lbud,
        reserve_per_hour_pct=r_hr,
        reserve_per_day_pct=r_day,
        max_reserve_pct=r_max,
        max_reserve_5h_pct=r_5h,
        inflight_hold_5h_pct=h_5h,
        inflight_hold_7d_pct=h_7d,
        inflight_hold_5h_explicit="inflight_hold_5h_pct" in d,
        inflight_hold_7d_explicit="inflight_hold_7d_pct" in d,
    )


def _resolve_account_dir(driver: str, iso: AuthIsolationConfig) -> str:
    env_key, default_rel = DEFAULT_DRIVER_DIRS.get(driver, ("", ""))
    if iso.mode == "default":
        if default_rel:
            return os.path.realpath(os.path.expanduser(default_rel))
        return f"default:{driver}"
    # isolated mode
    if env_key and env_key in iso.env:
        base = os.path.expanduser(iso.env[env_key])
        if driver == "agy":
            base = os.path.join(base, ".gemini", "antigravity-cli")
        return os.path.realpath(base)
    # Compat drivers fall back to the shared key (same priority as the adapter): without this an
    # account using COMPAT_CONFIG_DIR would resolve to a synthetic key here and a same-directory
    # collision with a sibling account using <PREFIX>_CONFIG_DIR would go undetected.
    if driver in COMPAT_DRIVERS and COMPAT_CONFIG_DIR_ENV in iso.env:
        return os.path.realpath(os.path.expanduser(iso.env[COMPAT_CONFIG_DIR_ENV]))
    if iso.env:
        # Canonicalize all isolation env values deterministically
        items = tuple(sorted((k, os.path.realpath(os.path.expanduser(v))) for k, v in iso.env.items()))
        return f"isolated:{driver}:{items}"
    raise ConfigValidationError(f"Isolated account for driver {driver!r} must specify auth_isolation.env")


def parse_and_validate_config(
    raw_yaml: str,
    *,
    driver_buckets: dict[str, frozenset[str]] | None = None,
    config_generation: int = 0,
) -> BrokerConfig:
    """Strictly parse and validate config.yaml per §4.5.1 and §4.5.2."""
    buckets_map = driver_buckets if driver_buckets is not None else DEFAULT_DRIVER_BUCKETS
    try:
        data = yaml.load(raw_yaml, Loader=_UniqueKeySafeLoader)
    except ConfigValidationError:
        raise
    except Exception as exc:
        raise ConfigValidationError(f"Invalid YAML syntax: {exc}") from exc

    root = _require_dict(data, "config root")
    _reject_unknown_keys(
        root,
        {"schema_version", "defaults", "drivers", "accounts", "workers", "roles", "pools"},
        "config root",
    )

    schema_version = root.get("schema_version")
    if schema_version != 1:
        raise ConfigValidationError(f"Unsupported schema_version: {schema_version!r} (expected 1)")

    # --- defaults ---
    defs = _require_dict(root.get("defaults", {}), "defaults")
    _reject_unknown_keys(defs, {"quota", "execution", "safety"}, "defaults")

    q_raw = _require_dict(defs.get("quota", {}), "defaults.quota")
    _reject_unknown_keys(
        q_raw,
        {
            "ttl_seconds",
            "refresh_wait_budget_seconds",
            "probe_timeout_seconds",
            "probe_max_concurrency",
            "probe_error_backoff_seconds",
            "stale_max_age_seconds",
            "cooldown_default_seconds",
            "block_above_5h_pct",
            "block_above_7d_pct",
            "inflight_penalty_pct",
            "local_window_seconds",
            "local_window_budget",
        },
        "defaults.quota",
    )
    qd = QuotaDefaults(
        ttl_seconds=_require_pos_int(q_raw.get("ttl_seconds", 180), "defaults.quota.ttl_seconds"),
        refresh_wait_budget_seconds=_require_pos_int(
            q_raw.get("refresh_wait_budget_seconds", 6), "defaults.quota.refresh_wait_budget_seconds"
        ),
        probe_timeout_seconds=_require_pos_int(
            q_raw.get("probe_timeout_seconds", 6), "defaults.quota.probe_timeout_seconds"
        ),
        probe_max_concurrency=_require_pos_int(
            q_raw.get("probe_max_concurrency", 3), "defaults.quota.probe_max_concurrency"
        ),
        probe_error_backoff_seconds=_require_pos_int(
            q_raw.get("probe_error_backoff_seconds", 30), "defaults.quota.probe_error_backoff_seconds"
        ),
        stale_max_age_seconds=_require_pos_int(
            q_raw.get("stale_max_age_seconds", 900), "defaults.quota.stale_max_age_seconds"
        ),
        cooldown_default_seconds=_require_pos_int(
            q_raw.get("cooldown_default_seconds", 1800), "defaults.quota.cooldown_default_seconds"
        ),
        block_above_5h_pct=_require_pct(q_raw.get("block_above_5h_pct", 90), "defaults.quota.block_above_5h_pct"),
        block_above_7d_pct=_require_pct(q_raw.get("block_above_7d_pct", 92), "defaults.quota.block_above_7d_pct"),
        inflight_penalty_pct=_require_pct(
            q_raw.get("inflight_penalty_pct", 5), "defaults.quota.inflight_penalty_pct"
        ),
        local_window_seconds=_require_pos_int(
            q_raw.get("local_window_seconds", 18000), "defaults.quota.local_window_seconds"
        ),
        local_window_budget=_require_pos_int(
            q_raw.get("local_window_budget", 20), "defaults.quota.local_window_budget"
        ),
    )
    if qd.probe_timeout_seconds > qd.refresh_wait_budget_seconds:
        raise ConfigValidationError(
            "defaults.quota.probe_timeout_seconds must be <= defaults.quota.refresh_wait_budget_seconds"
        )

    e_raw = _require_dict(defs.get("execution", {}), "defaults.execution")
    _reject_unknown_keys(
        e_raw,
        {
            "global_max_concurrency",
            "startup_lease_seconds",
            "turn_timeout_seconds",
            "kill_grace_seconds",
            "log_retention_days",
            "max_log_bytes",
            "session_retention_hours",
            "worktree_retention_hours",
            "max_sessions_mb",
            "auto_gc_interval_seconds",
            "min_free_disk_gb",
        },
        "defaults.execution",
    )
    ed = ExecutionDefaults(
        global_max_concurrency=_require_optional_concurrency(
            e_raw.get("global_max_concurrency"), "defaults.execution.global_max_concurrency"
        ),
        startup_lease_seconds=_require_pos_int(
            e_raw.get("startup_lease_seconds", 30), "defaults.execution.startup_lease_seconds"
        ),
        turn_timeout_seconds=_require_pos_int(
            e_raw.get("turn_timeout_seconds", 59940), "defaults.execution.turn_timeout_seconds"
        ),
        kill_grace_seconds=_require_pos_int(
            e_raw.get("kill_grace_seconds", 5), "defaults.execution.kill_grace_seconds"
        ),
        log_retention_days=_require_pos_int(
            e_raw.get("log_retention_days", 3), "defaults.execution.log_retention_days"
        ),
        max_log_bytes=_require_pos_int(
            e_raw.get("max_log_bytes", 10_485_760), "defaults.execution.max_log_bytes", min_val=1024
        ),
        session_retention_hours=_require_pos_int(
            e_raw.get("session_retention_hours", 72), "defaults.execution.session_retention_hours"
        ),
        worktree_retention_hours=_require_pos_int(
            e_raw.get("worktree_retention_hours", 72), "defaults.execution.worktree_retention_hours"
        ),
        max_sessions_mb=_require_pos_int(
            e_raw.get("max_sessions_mb", 3072), "defaults.execution.max_sessions_mb", min_val=0
        ),
        auto_gc_interval_seconds=_require_pos_int(
            e_raw.get("auto_gc_interval_seconds", 3600), "defaults.execution.auto_gc_interval_seconds", min_val=0
        ),
        min_free_disk_gb=_require_pos_int(
            e_raw.get("min_free_disk_gb", 15), "defaults.execution.min_free_disk_gb", min_val=0
        ),
    )

    s_raw = _require_dict(defs.get("safety", {}), "defaults.safety")
    _reject_unknown_keys(
        s_raw,
        {"extra_forbidden_models"},
        "defaults.safety",
    )
    extra_forb = s_raw.get("extra_forbidden_models", [])
    if not isinstance(extra_forb, list) or not all(isinstance(x, str) for x in extra_forb):
        raise ConfigValidationError("defaults.safety.extra_forbidden_models must be a list of strings")
    sd = SafetyDefaults(
        extra_forbidden_models=tuple(extra_forb),
    )

    # --- drivers ---
    drivers_raw = _require_dict(root.get("drivers"), "drivers")
    drivers: dict[str, DriverConfig] = {}
    for drv_id, drv_val in drivers_raw.items():
        d = _require_dict(drv_val, f"drivers.{drv_id}")
        _reject_unknown_keys(
            d,
            {"binary", "enabled", "capabilities", "probe", "allowed_models", "default_args"},
            f"drivers.{drv_id}",
        )
        binary = d.get("binary")
        if not isinstance(binary, str) or not binary.strip():
            raise ConfigValidationError(f"drivers.{drv_id}.binary must be a non-empty string")
        enabled = d.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigValidationError(f"drivers.{drv_id}.enabled must be boolean")
        caps_raw = d.get("capabilities", ["read_only", "write"])
        if not isinstance(caps_raw, list) or not caps_raw:
            raise ConfigValidationError(f"drivers.{drv_id}.capabilities must be a non-empty list")
        caps: list[RoleMode] = []
        for c in caps_raw:
            try:
                caps.append(RoleMode(c))
            except ValueError as exc:
                raise ConfigValidationError(f"Invalid capability {c!r} in drivers.{drv_id}") from exc
        probe_raw = _require_dict(d.get("probe", {}), f"drivers.{drv_id}.probe")
        _reject_unknown_keys(probe_raw, {"enabled", "timeout_seconds"}, f"drivers.{drv_id}.probe")
        p_en = probe_raw.get("enabled", True)
        if not isinstance(p_en, bool):
            raise ConfigValidationError(f"drivers.{drv_id}.probe.enabled must be boolean")
        p_to = (
            _require_pos_int(probe_raw["timeout_seconds"], f"drivers.{drv_id}.probe.timeout_seconds")
            if "timeout_seconds" in probe_raw
            else None
        )
        if p_to is not None and p_to > qd.refresh_wait_budget_seconds:
            raise ConfigValidationError(
                f"drivers.{drv_id}.probe.timeout_seconds ({p_to}) exceeds defaults.quota.refresh_wait_budget_seconds ({qd.refresh_wait_budget_seconds})"
            )
        allowed_models = d.get("allowed_models", [])
        if not isinstance(allowed_models, list) or not all(isinstance(x, str) for x in allowed_models):
            raise ConfigValidationError(f"drivers.{drv_id}.allowed_models must be a list of strings")
        for am in allowed_models:
            if is_model_forbidden(am, sd.extra_forbidden_models):
                raise ConfigValidationError(f"drivers.{drv_id}.allowed_models contains forbidden model {am!r}")
        default_args = d.get("default_args", [])
        if not isinstance(default_args, list) or not all(isinstance(x, str) for x in default_args):
            raise ConfigValidationError(f"drivers.{drv_id}.default_args must be a list of strings")
        drivers[drv_id] = DriverConfig(
            driver_id=drv_id,
            binary=binary,
            enabled=enabled,
            capabilities=tuple(caps),
            probe=DriverProbeConfig(enabled=p_en, timeout_seconds=p_to),
            allowed_models=tuple(allowed_models),
            default_args=tuple(default_args),
        )

    # --- accounts ---
    accts_raw = _require_dict(root.get("accounts"), "accounts")
    accounts: dict[str, AccountConfig] = {}
    seen_dirs_by_driver: dict[str, dict[str, str]] = {}
    seen_passive_caches: dict[str, str] = {}

    for acct_id, acct_val in accts_raw.items():
        d = _require_dict(acct_val, f"accounts.{acct_id}")
        _reject_unknown_keys(
            d,
            {
                "driver",
                "enabled",
                "label",
                "is_planner_shared",
                "auth_isolation",
                "passive_quota_cache",
                "max_concurrency",
                "quota_overrides",
            },
            f"accounts.{acct_id}",
        )
        drv_id = d.get("driver")
        if drv_id not in drivers:
            raise ConfigValidationError(f"accounts.{acct_id}.driver references unknown driver {drv_id!r}")
        enabled = d.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigValidationError(f"accounts.{acct_id}.enabled must be boolean")
        is_ps = d.get("is_planner_shared", False)
        if not isinstance(is_ps, bool):
            raise ConfigValidationError(f"accounts.{acct_id}.is_planner_shared must be boolean")
        max_c = _require_optional_concurrency(d.get("max_concurrency"), f"accounts.{acct_id}.max_concurrency")

        iso_raw = _require_dict(d.get("auth_isolation", {"mode": "default"}), f"accounts.{acct_id}.auth_isolation")
        _reject_unknown_keys(iso_raw, {"mode", "env", "extra_args"}, f"accounts.{acct_id}.auth_isolation")
        iso_mode = iso_raw.get("mode", "default")
        if iso_mode not in ("default", "isolated"):
            raise ConfigValidationError(f"accounts.{acct_id}.auth_isolation.mode must be 'default' or 'isolated'")
        iso_env = iso_raw.get("env", {})
        if not isinstance(iso_env, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in iso_env.items()
        ):
            raise ConfigValidationError(f"accounts.{acct_id}.auth_isolation.env must be a string map")
        _check_no_plaintext_secrets_in_env(iso_env, f"accounts.{acct_id}.auth_isolation")
        iso_args = iso_raw.get("extra_args", [])
        if not isinstance(iso_args, list) or not all(isinstance(x, str) for x in iso_args):
            raise ConfigValidationError(f"accounts.{acct_id}.auth_isolation.extra_args must be a list of strings")
        iso = AuthIsolationConfig(mode=iso_mode, env=dict(iso_env), extra_args=tuple(iso_args))

        passive_cache = d.get("passive_quota_cache")
        if passive_cache is not None and (not isinstance(passive_cache, str) or not passive_cache.strip()):
            raise ConfigValidationError(f"accounts.{acct_id}.passive_quota_cache must be null or non-empty path")

        qov_raw = _require_dict(d.get("quota_overrides", {}), f"accounts.{acct_id}.quota_overrides")
        valid_buckets = buckets_map.get(drv_id, frozenset({"default"}))
        qov: dict[str, QuotaOverride] = {}
        for bname, bval in qov_raw.items():
            if bname not in valid_buckets:
                raise ConfigValidationError(
                    f"accounts.{acct_id}.quota_overrides references unknown bucket {bname!r} for driver {drv_id!r}"
                )
            qov[bname] = _parse_quota_override(bval, f"accounts.{acct_id}.quota_overrides.{bname}")

        # Built-in dynamic 5h reserve (10%, linear decay over 5h) for AGY gemini when not explicitly set:
        # kept in code defaults so existing config.yaml stays backward-compatible with already-running MCP servers.
        if drv_id == "agy":
            gem_ov = qov.get("gemini")
            if gem_ov is None:
                qov["gemini"] = QuotaOverride(max_reserve_5h_pct=10.0)
            elif gem_ov.max_reserve_5h_pct is None:
                # dataclasses.replace keeps every other field (incl. inflight_hold_*_explicit) intact.
                qov["gemini"] = replace(gem_ov, max_reserve_5h_pct=10.0)

        # Built-in dynamic reserve for planner-shared Claude account when reserve keys are omitted:
        # 1%/hour within each day, capped at 15%/day, overall capped at 50%.
        if drv_id == "claude" and is_ps:
            cur = qov.get("default")
            if cur is None:
                qov["default"] = QuotaOverride(
                    reserve_per_hour_pct=1.0,
                    reserve_per_day_pct=15.0,
                    max_reserve_pct=50.0,
                )
            elif (
                cur.reserve_per_hour_pct is None
                and cur.reserve_per_day_pct is None
                and cur.max_reserve_pct is None
            ):
                qov["default"] = replace(
                    cur,
                    reserve_per_hour_pct=1.0,
                    reserve_per_day_pct=15.0,
                    max_reserve_pct=50.0,
                )

        # Built-in empirical per-inflight quota holds (5h, 7d) per driver/bucket when omitted:
        # prevents parallel subagent bursts from blowing past thresholds or triggering batch 429s,
        # while staying backward-compatible with existing config.yaml on running MCP servers.
        _builtin_holds: dict[tuple[str, str], tuple[float, float]] = {
            ("agy", "gemini"): (1.0, 0.5),
            ("agy", "3p"): (10.0, 15.0),
            ("claude", "default"): (0.0, 0.3),
            ("codex", "default"): (10.0, 1.5),
            ("glm", "default"): (3.0, 0.5),
            ("kimi", "default"): (5.0, 2.0),
            ("minimax", "default"): (0.0, 0.5),
            # Anthropic-compatible drivers have no cloud windows, so these are inert placeholders
            # (no measured hold): routing spends against the local rolling window budget instead.
            ("anthropic_compat", "default"): (0.0, 0.0),
            ("deepseek", "default"): (0.0, 0.0),
            ("bailian", "default"): (0.0, 0.0),
            ("volcengine", "default"): (0.0, 0.0),
        }
        for (h_drv, h_bkt), (def_h5, def_h7) in _builtin_holds.items():
            if drv_id != h_drv or h_bkt not in valid_buckets:
                continue
            cur = qov.get(h_bkt)
            if cur is None:
                qov[h_bkt] = QuotaOverride(inflight_hold_5h_pct=def_h5, inflight_hold_7d_pct=def_h7)
            elif cur.inflight_hold_5h_pct is None or cur.inflight_hold_7d_pct is None:
                # Only fill the missing builtin hold; a manually pinned one keeps its *_explicit flag.
                qov[h_bkt] = replace(
                    cur,
                    inflight_hold_5h_pct=def_h5 if cur.inflight_hold_5h_pct is None else cur.inflight_hold_5h_pct,
                    inflight_hold_7d_pct=def_h7 if cur.inflight_hold_7d_pct is None else cur.inflight_hold_7d_pct,
                )

        # Collision checks for enabled accounts
        if enabled and drivers[drv_id].enabled:
            resolved_dir = _resolve_account_dir(drv_id, iso)
            drv_seen = seen_dirs_by_driver.setdefault(drv_id, {})
            if resolved_dir in drv_seen:
                raise ConfigValidationError(
                    f"Account directory collision for driver {drv_id!r}: {acct_id!r} and {drv_seen[resolved_dir]!r} resolve to {resolved_dir!r}"
                )
            drv_seen[resolved_dir] = acct_id

            if passive_cache is not None:
                norm_cache = os.path.realpath(os.path.expanduser(passive_cache))
                if norm_cache in seen_passive_caches:
                    raise ConfigValidationError(
                        f"passive_quota_cache collision: {acct_id!r} and {seen_passive_caches[norm_cache]!r} share {norm_cache!r}"
                    )
                seen_passive_caches[norm_cache] = acct_id

        accounts[acct_id] = AccountConfig(
            account_id=acct_id,
            driver=drv_id,
            enabled=enabled,
            label=str(d.get("label", "")),
            is_planner_shared=is_ps,
            auth_isolation=iso,
            passive_quota_cache=passive_cache,
            max_concurrency=max_c,
            quota_overrides=qov,
        )

    # --- workers ---
    workers_raw = _require_dict(root.get("workers"), "workers")
    workers: dict[str, WorkerConfig] = {}
    for wid, wval in workers_raw.items():
        d = _require_dict(wval, f"workers.{wid}")
        _reject_unknown_keys(
            d,
            {
                "account",
                "quota_bucket",
                "model",
                "enabled",
                "weight",
                "effort",
                "max_concurrency",
                "roles_allowed",
                "quota_overrides",
            },
            f"workers.{wid}",
        )
        acct_id = d.get("account")
        if acct_id not in accounts:
            raise ConfigValidationError(f"workers.{wid}.account references unknown account {acct_id!r}")
        drv_id = accounts[acct_id].driver
        drv = drivers[drv_id]

        bucket = d.get("quota_bucket", "default")
        valid_buckets = buckets_map.get(drv_id, frozenset({"default"}))
        if bucket not in valid_buckets:
            raise ConfigValidationError(
                f"workers.{wid}.quota_bucket {bucket!r} is not declared by driver {drv_id!r} (allowed: {sorted(valid_buckets)})"
            )

        model = d.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ConfigValidationError(f"workers.{wid}.model must be a non-empty string")
        if is_model_forbidden(model, sd.extra_forbidden_models):
            raise ConfigValidationError(f"workers.{wid}.model {model!r} is forbidden by safety policy")
        if drv.allowed_models and model not in drv.allowed_models:
            raise ConfigValidationError(
                f"workers.{wid}.model {model!r} is not in drivers.{drv_id}.allowed_models"
            )

        enabled = d.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigValidationError(f"workers.{wid}.enabled must be boolean")
        weight = d.get("weight", 1.0)
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) or float(weight) <= 0:
            raise ConfigValidationError(f"workers.{wid}.weight must be > 0")
        max_c = _require_optional_concurrency(d.get("max_concurrency"), f"workers.{wid}.max_concurrency")
        roles_allowed_raw = d.get("roles_allowed")
        roles_allowed: tuple[str, ...] | None = None
        if roles_allowed_raw is not None:
            if not isinstance(roles_allowed_raw, list) or not all(isinstance(x, str) for x in roles_allowed_raw):
                raise ConfigValidationError(f"workers.{wid}.roles_allowed must be a list of strings")
            roles_allowed = tuple(roles_allowed_raw)

        wqov = (
            _parse_quota_override(d["quota_overrides"], f"workers.{wid}.quota_overrides")
            if "quota_overrides" in d and d["quota_overrides"] is not None
            else None
        )

        effort_raw = d.get("effort")
        effort_val: str | None = None
        if effort_raw is not None:
            if not isinstance(effort_raw, str) or not effort_raw.strip():
                raise ConfigValidationError(f"workers.{wid}.effort must be a non-empty string")
            effort_val = effort_raw.strip().lower()

        workers[wid] = WorkerConfig(
            worker_id=wid,
            account=acct_id,
            quota_bucket=bucket,
            model=model,
            enabled=enabled,
            weight=float(weight),
            effort=effort_val,
            max_concurrency=max_c,
            roles_allowed=roles_allowed,
            quota_overrides=wqov,
        )

    # --- pools ---
    pools_raw = _require_dict(root.get("pools"), "pools")
    pools: dict[str, PoolConfig] = {}
    for pname, pval in pools_raw.items():
        d = _require_dict(pval, f"pools.{pname}")
        _reject_unknown_keys(
            d,
            {
                "tiers",
                "fallback_on_non_quota_error",
                "fallback_on_concurrency_full",
                "guaranteed_slots",
                "spillover",
            },
            f"pools.{pname}",
        )
        if "guaranteed_slots" in d and pname != "review":
            raise ConfigValidationError(
                f"pools.{pname}.guaranteed_slots is not supported in v1 (only pools.review may set guaranteed_slots)"
            )
        g_slots = d.get("guaranteed_slots", 0)
        if isinstance(g_slots, bool) or not isinstance(g_slots, int) or g_slots not in (0, 1):
            raise ConfigValidationError(f"pools.{pname}.guaranteed_slots must be 0 or 1 in v1")
        if g_slots == 1 and ed.global_max_concurrency is not None and g_slots >= ed.global_max_concurrency:
            raise ConfigValidationError(
                "pools.review.guaranteed_slots (1) must be strictly less than defaults.execution.global_max_concurrency"
            )

        tiers_raw = d.get("tiers")
        if not isinstance(tiers_raw, list) or not tiers_raw:
            raise ConfigValidationError(f"pools.{pname}.tiers must be a non-empty list")
        tiers: list[TierConfig] = []
        for idx, tval in enumerate(tiers_raw):
            td = _require_dict(tval, f"pools.{pname}.tiers[{idx}]")
            _reject_unknown_keys(
                td,
                {"name", "strategy", "workers", "announce_fallback", "active_hours", "active_tz"},
                f"pools.{pname}.tiers[{idx}]",
            )
            tname = td.get("name")
            if not isinstance(tname, str) or not tname.strip():
                raise ConfigValidationError(f"pools.{pname}.tiers[{idx}].name must be a non-empty string")
            tstrat = td.get("strategy", "remaining_weighted")
            if tstrat != "remaining_weighted":
                raise ConfigValidationError(f"Unsupported strategy {tstrat!r} in pools.{pname}.tiers[{idx}]")
            tworkers = td.get("workers")
            if not isinstance(tworkers, list) or not tworkers:
                raise ConfigValidationError(f"pools.{pname}.tiers[{idx}].workers must be a non-empty list")
            for wid in tworkers:
                if wid not in workers:
                    raise ConfigValidationError(
                        f"pools.{pname}.tiers[{idx}].workers references unknown worker {wid!r}"
                    )
            active_hours_val, active_tz_val = _validate_active_hours_tz(
                td.get("active_hours"),
                td.get("active_tz", "Asia/Hong_Kong"),
                f"pools.{pname}.tiers[{idx}]",
            )
            tiers.append(
                TierConfig(
                    name=tname,
                    workers=tuple(tworkers),
                    strategy=tstrat,
                    announce_fallback=bool(td.get("announce_fallback", False)),
                    active_hours=active_hours_val,
                    active_tz=active_tz_val,
                )
            )
        spillover_cfg: SpilloverConfig | None = None
        if "spillover" in d:
            sp_raw = d["spillover"]
            if sp_raw is None or sp_raw is False:
                spillover_cfg = None
            else:
                sp = _require_dict(sp_raw, f"pools.{pname}.spillover")
                _reject_unknown_keys(
                    sp,
                    {
                        "enabled",
                        "workers",
                        "when_primary_below_pct_per_hour",
                        "min_remaining_pct",
                        "max_hours_to_reset",
                        "max_inflight",
                        "score_weight",
                    },
                    f"pools.{pname}.spillover",
                )
                sp_enabled = sp.get("enabled", True)
                if not isinstance(sp_enabled, bool):
                    raise ConfigValidationError(f"pools.{pname}.spillover.enabled must be boolean")
                sp_workers = sp.get("workers")
                if not isinstance(sp_workers, list) or not sp_workers:
                    raise ConfigValidationError(f"pools.{pname}.spillover.workers must be a non-empty list")
                for wid in sp_workers:
                    if wid not in workers:
                        raise ConfigValidationError(
                            f"pools.{pname}.spillover.workers references unknown worker {wid!r}"
                        )
                sp_primary = sp.get("when_primary_below_pct_per_hour", 0.55)
                if isinstance(sp_primary, bool) or not isinstance(sp_primary, (int, float)) or float(sp_primary) <= 0:
                    raise ConfigValidationError(
                        f"pools.{pname}.spillover.when_primary_below_pct_per_hour must be > 0"
                    )
                sp_min_rem = _require_pct(
                    sp.get("min_remaining_pct", 20.0), f"pools.{pname}.spillover.min_remaining_pct"
                )
                sp_max_h = sp.get("max_hours_to_reset", 36.0)
                if isinstance(sp_max_h, bool) or not isinstance(sp_max_h, (int, float)) or float(sp_max_h) <= 0:
                    raise ConfigValidationError(f"pools.{pname}.spillover.max_hours_to_reset must be > 0")
                sp_max_in = _require_pos_int(
                    sp.get("max_inflight", 1), f"pools.{pname}.spillover.max_inflight"
                )
                sp_weight = sp.get("score_weight", 0.25)
                if isinstance(sp_weight, bool) or not isinstance(sp_weight, (int, float)) or float(sp_weight) <= 0:
                    raise ConfigValidationError(f"pools.{pname}.spillover.score_weight must be > 0")
                spillover_cfg = (
                    SpilloverConfig(
                        workers=tuple(sp_workers),
                        when_primary_below_pct_per_hour=float(sp_primary),
                        min_remaining_pct=float(sp_min_rem),
                        max_hours_to_reset=float(sp_max_h),
                        max_inflight=sp_max_in,
                        score_weight=float(sp_weight),
                        enabled=True,
                    )
                    if sp_enabled
                    else None
                )
        elif pname == "execution" and len(tiers) >= 2:
            # Built-in default spillover for `execution` pool when omitted from config.yaml
            # (keeps existing config.yaml 100% compatible with already-running MCP servers).
            # Gentle cap (max_inflight=1, score_weight=0.25) respects $20 Codex vs $100/$200 primary tiers.
            spillover_cfg = SpilloverConfig(
                workers=tiers[1].workers,
                when_primary_below_pct_per_hour=0.55,
                min_remaining_pct=20.0,
                max_hours_to_reset=36.0,
                max_inflight=1,
                score_weight=0.25,
                enabled=True,
            )

        pools[pname] = PoolConfig(
            pool_name=pname,
            tiers=tuple(tiers),
            fallback_on_non_quota_error=bool(d.get("fallback_on_non_quota_error", False)),
            fallback_on_concurrency_full=bool(d.get("fallback_on_concurrency_full", False)),
            guaranteed_slots=g_slots,
            spillover=spillover_cfg,
        )

    # --- roles ---
    roles_raw = _require_dict(root.get("roles"), "roles")
    roles: dict[str, RoleConfig] = {}
    for rname, rval in roles_raw.items():
        d = _require_dict(rval, f"roles.{rname}")
        _reject_unknown_keys(d, {"pool", "mode"}, f"roles.{rname}")
        pname = d.get("pool")
        if pname not in pools:
            raise ConfigValidationError(f"roles.{rname}.pool references unknown pool {pname!r}")
        try:
            mode = RoleMode(d.get("mode"))
        except ValueError as exc:
            raise ConfigValidationError(f"roles.{rname}.mode must be 'read_only' or 'write'") from exc
        roles[rname] = RoleConfig(role_name=rname, pool=pname, mode=mode)

    # Role capability coverage check (§4.5.2 item 2)
    def _worker_supports_role(wid: str, r: RoleConfig) -> bool:
        w = workers[wid]
        a = accounts[w.account]
        dr = drivers[a.driver]
        if not (dr.enabled and a.enabled and w.enabled):
            return False
        if r.mode not in dr.capabilities:
            return False
        if w.roles_allowed is not None and r.role_name not in w.roles_allowed:
            return False
        return True

    for rname, role in roles.items():
        pool = pools[role.pool]
        all_pool_wids = [wid for t in pool.tiers for wid in t.workers]
        if not any(_worker_supports_role(wid, role) for wid in all_pool_wids):
            raise ConfigValidationError(
                f"Role {rname!r} (mode={role.mode.value}) has no enabled capable worker in pool {role.pool!r}"
            )

    # Review guaranteed_slots=1 satisfiability in review tier 1
    if "review" in pools and pools["review"].guaranteed_slots == 1:
        tier1 = pools["review"].tiers[0].workers
        review_roles = [r for r in roles.values() if r.pool == "review"]
        for r in review_roles:
            if not any(_worker_supports_role(wid, r) for wid in tier1):
                raise ConfigValidationError(
                    f"pools.review.guaranteed_slots=1 cannot be satisfied for role {r.role_name!r} in tier 1"
                )

    config_hash = hashlib.sha256(raw_yaml.encode("utf-8")).hexdigest()
    return BrokerConfig(
        schema_version=1,
        quota_defaults=qd,
        execution_defaults=ed,
        safety_defaults=sd,
        drivers=drivers,
        accounts=accounts,
        workers=workers,
        roles=roles,
        pools=pools,
        config_hash=config_hash,
        config_generation=config_generation,
    )


def check_config_file_permissions(path: Path) -> str | None:
    """Return a warning message if config.yaml permissions are looser than 0600."""
    st = path.stat()
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o077:
        return f"Config file {path} has permissions {oct(mode)}; expected 0600"
    return None


def _validate_active_hours_tz(
    active_hours_raw: Any,
    active_tz_raw: Any,
    ctx: str,
) -> tuple[str | None, str]:
    active_hours_val: str | None = None
    if active_hours_raw is not None:
        if not isinstance(active_hours_raw, str):
            raise ConfigValidationError(f"{ctx}.active_hours must be 'HH:MM-HH:MM'")
        s_ah = active_hours_raw.strip()
        parts = s_ah.split("-")
        if len(parts) != 2:
            raise ConfigValidationError(f"{ctx}.active_hours {s_ah!r} must be 'HH:MM-HH:MM'")
        parsed_mins: list[int] = []
        for p in parts:
            hm = p.split(":")
            if len(hm) != 2 or not (hm[0].isdigit() and hm[1].isdigit()) or len(hm[0]) != 2 or len(hm[1]) != 2:
                raise ConfigValidationError(f"{ctx}.active_hours {s_ah!r} must be 'HH:MM-HH:MM'")
            hh, mm = int(hm[0]), int(hm[1])
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                raise ConfigValidationError(f"{ctx}.active_hours {s_ah!r} out of 00:00..23:59 range")
            parsed_mins.append(hh * 60 + mm)
        if parsed_mins[0] == parsed_mins[1]:
            raise ConfigValidationError(f"{ctx}.active_hours {s_ah!r} start and end cannot be identical")
        active_hours_val = s_ah
    if not isinstance(active_tz_raw, str) or not active_tz_raw.strip():
        raise ConfigValidationError(f"{ctx}.active_tz must be a non-empty timezone name")
    active_tz_val = active_tz_raw.strip()
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(active_tz_val)
    except Exception as exc:
        raise ConfigValidationError(f"{ctx}.active_tz {active_tz_val!r} is not a valid IANA timezone") from exc
    return active_hours_val, active_tz_val


def load_review_policy(config_path: Path) -> ReviewPolicy:
    """Hot-load optional companion ``review_policy.yaml`` without breaking legacy MCP config parsers."""
    env_path = os.environ.get("AGENT_BROKER_REVIEW_POLICY", "").strip()
    policy_path = Path(os.path.expanduser(env_path)) if env_path else (config_path.parent / "review_policy.yaml")
    if not policy_path.is_file():
        return ReviewPolicy(fanout=1)
    try:
        raw = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ConfigValidationError(f"Invalid YAML in {policy_path}: {exc}") from exc
    if raw is None:
        return ReviewPolicy(fanout=1)
    if not isinstance(raw, dict):
        raise ConfigValidationError(f"{policy_path} must be a YAML mapping")
    _reject_unknown_keys(raw, {"fanout"}, str(policy_path))
    fanout = raw.get("fanout", 1)
    if isinstance(fanout, bool) or not isinstance(fanout, int) or fanout not in (1, 2):
        raise ConfigValidationError(f"{policy_path}.fanout must be 1 or 2")
    return ReviewPolicy(fanout=fanout)


def apply_tier_schedule(config: BrokerConfig, config_path: Path) -> BrokerConfig:
    """Overlay optional companion ``tier_schedule.yaml`` onto ``config.pools`` tiers.

    Keeping ``active_hours`` / ``active_tz`` in a companion file next to ``config.yaml``
    preserves 100% compatibility with already-running legacy ``agent-broker-mcp`` processes
    while fresh ``agent-broker run`` processes immediately honor the schedule.
    """
    env_path = os.environ.get("AGENT_BROKER_TIER_SCHEDULE", "").strip()
    sched_path = Path(os.path.expanduser(env_path)) if env_path else (config_path.parent / "tier_schedule.yaml")
    if not sched_path.is_file():
        return config
    try:
        raw = yaml.safe_load(sched_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ConfigValidationError(f"Invalid YAML in {sched_path}: {exc}") from exc
    if raw is None:
        return config
    root = _require_dict(raw, "tier_schedule")
    _reject_unknown_keys(root, {"tiers"}, "tier_schedule")
    tiers_map = _require_dict(root.get("tiers", {}), "tier_schedule.tiers")
    parsed: dict[str, tuple[str | None, str]] = {}
    for key, val in tiers_map.items():
        if not isinstance(key, str) or not key.strip():
            raise ConfigValidationError("tier_schedule.tiers keys must be non-empty strings")
        td = _require_dict(val, f"tier_schedule.tiers.{key}")
        _reject_unknown_keys(td, {"active_hours", "active_tz"}, f"tier_schedule.tiers.{key}")
        parsed[key.strip()] = _validate_active_hours_tz(
            td.get("active_hours"),
            td.get("active_tz", "Asia/Hong_Kong"),
            f"tier_schedule.tiers.{key}",
        )
    if not parsed:
        return config

    from dataclasses import replace

    new_pools: dict[str, PoolConfig] = {}
    changed = False
    for pname, pool in config.pools.items():
        new_tiers: list[TierConfig] = []
        for tier in pool.tiers:
            ov = parsed.get(f"{pname}.{tier.name}") or parsed.get(tier.name)
            if ov is not None and tier.active_hours is None:
                new_tiers.append(replace(tier, active_hours=ov[0], active_tz=ov[1]))
                changed = True
            else:
                new_tiers.append(tier)
        new_pools[pname] = replace(pool, tiers=tuple(new_tiers))
    return replace(config, pools=new_pools) if changed else config


_WEEKDAY_NAME_MAP: dict[str, int] = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tues": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}


def _parse_blackout_days(raw: Any, ctx: str) -> tuple[int, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigValidationError(f"{ctx}.days must be a list of weekday names (mon..sun) or ints (0..6)")
    if not raw:
        # An explicit empty list would match no day at all, so it is always a config mistake:
        # only an omitted or `null` `days` means "all 7 days".
        raise ConfigValidationError(
            f"{ctx}.days must not be empty: omit it (or pass null) for all 7 days, "
            "or list weekday names (mon..sun) or ints (0..6)"
        )
    days: set[int] = set()
    for item in raw:
        if isinstance(item, bool):
            raise ConfigValidationError(f"{ctx}.days cannot contain boolean {item!r}")
        if isinstance(item, int):
            if not (0 <= item <= 6):
                raise ConfigValidationError(f"{ctx}.days int {item!r} out of 0..6 range")
            days.add(item)
        elif isinstance(item, str):
            mapped = _WEEKDAY_NAME_MAP.get(item.strip().lower())
            if mapped is None:
                raise ConfigValidationError(f"{ctx}.days contains invalid weekday {item!r}")
            days.add(mapped)
        else:
            raise ConfigValidationError(f"{ctx}.days contains invalid entry {item!r}")
    return tuple(sorted(days))


def _parse_account_blackout_windows(raw_entry: Any, ctx: str) -> tuple[BlackoutWindow, ...]:
    entry = _require_dict(raw_entry, ctx)
    _reject_unknown_keys(entry, {"blackout_windows"}, ctx)
    bw_list = entry.get("blackout_windows", [])
    if not isinstance(bw_list, list):
        raise ConfigValidationError(f"{ctx}.blackout_windows must be a list")
    windows: list[BlackoutWindow] = []
    for idx, item in enumerate(bw_list):
        ictx = f"{ctx}.blackout_windows[{idx}]"
        d = _require_dict(item, ictx)
        _reject_unknown_keys(d, {"days", "hours", "tz", "reason"}, ictx)
        raw_hours = d.get("hours")
        if not isinstance(raw_hours, str) or not raw_hours.strip():
            raise ConfigValidationError(f"{ictx}.hours must be a non-empty 'HH:MM-HH:MM' string")
        hours_val, tz_val = _validate_active_hours_tz(
            raw_hours,
            d.get("tz", "Asia/Hong_Kong"),
            ictx,
        )
        assert hours_val is not None
        days_val = _parse_blackout_days(d.get("days"), ictx)
        reason_raw = d.get("reason", "")
        if not isinstance(reason_raw, str):
            raise ConfigValidationError(f"{ictx}.reason must be a string")
        windows.append(
            BlackoutWindow(
                days=days_val,
                hours=hours_val,
                tz=tz_val,
                reason=reason_raw.strip(),
            )
        )
    return tuple(windows)


def _load_account_schedule_yaml_strict(raw_text: str) -> dict[str, tuple[BlackoutWindow, ...]]:
    """Parse an entire account_schedule YAML strictly (used for validating last-good snapshots)."""
    raw = yaml.load(raw_text, Loader=_UniqueKeySafeLoader)
    if raw is None:
        return {}
    root = _require_dict(raw, "account_schedule")
    _reject_unknown_keys(root, {"accounts"}, "account_schedule")
    accts_map = _require_dict(root.get("accounts", {}), "account_schedule.accounts")
    parsed: dict[str, tuple[BlackoutWindow, ...]] = {}
    for key, val in accts_map.items():
        if not isinstance(key, str) or not key.strip():
            raise ConfigValidationError("account_schedule.accounts keys must be non-empty strings")
        aid = key.strip()
        parsed[aid] = _parse_account_blackout_windows(val, f"account_schedule.accounts.{aid}")
    return parsed


def _save_last_good_account_schedule(state_dir: Path, raw_text: str) -> None:
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        dst = state_dir / "account_schedule.last_good.yaml"
        # pid + thread id in the temp name: two threads of one process never clobber each other's write.
        tmp = state_dir / f".account_schedule.last_good.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.write_text(raw_text, encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
    except OSError:
        pass


def apply_account_schedule(
    config: BrokerConfig,
    config_path: Path,
    *,
    state_dir: Path | None = None,
) -> tuple[BrokerConfig, list[str]]:
    """Overlay optional companion ``account_schedule.yaml`` onto ``config.accounts``.

    Uses a tiered fail-closed policy so a typo or YAML syntax error never silently
    re-enables an account during a scheduled peak blackout:
    - Per-account validation error (including an explicit empty ``days: []``) -> inject
      ``always_blocked=True`` on THAT account only.
    - Entry for an account unknown to ``config.yaml`` (e.g. a typo'd id) -> warn and ignore it; the
      valid entries still apply but the file is NOT saved as the last-good snapshot.
    - File-level syntax/structure error -> restore ``state_dir/account_schedule.last_good.yaml``
      if available; otherwise inject ``always_blocked=True`` on any configured account_id
      mentioned in the raw text; otherwise raise ``ConfigValidationError``.
    """
    env_path = os.environ.get("AGENT_BROKER_ACCOUNT_SCHEDULE", "").strip()
    sched_path = Path(os.path.expanduser(env_path)) if env_path else (config_path.parent / "account_schedule.yaml")
    if not sched_path.is_file():
        return config, []

    warnings: list[str] = []
    try:
        raw_text = sched_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigValidationError(f"Failed to read {sched_path}: {exc}") from exc

    if not raw_text.strip():
        return config, []

    try:
        raw = yaml.load(raw_text, Loader=_UniqueKeySafeLoader)
        if raw is None:
            # Comment-only file: consistent with tier_schedule / review_policy / planner_policy.
            return config, []
        root = _require_dict(raw, "account_schedule")
        _reject_unknown_keys(root, {"accounts"}, "account_schedule")
        accts_map = _require_dict(root.get("accounts", {}), "account_schedule.accounts")
    except (yaml.YAMLError, ConfigValidationError) as exc:
        # Branch 3: File-level error -> prefer last-good snapshot, else fail-closed on mentioned accounts.
        if state_dir is not None:
            last_good = state_dir / "account_schedule.last_good.yaml"
            if last_good.is_file():
                try:
                    lg_parsed = _load_account_schedule_yaml_strict(last_good.read_text(encoding="utf-8"))
                    new_accts = dict(config.accounts)
                    changed = False
                    for aid, windows in lg_parsed.items():
                        if aid in new_accts:
                            new_accts[aid] = replace(new_accts[aid], blackout_windows=windows)
                            changed = True
                    warnings.append(
                        f"Rejected account_schedule.yaml ({exc}); keeping last-good account schedule"
                    )
                    return (replace(config, accounts=new_accts) if changed else config), warnings
                except (OSError, yaml.YAMLError, ConfigValidationError):
                    pass

        mentioned = [aid for aid in config.accounts if re.search(rf"\b{re.escape(aid)}\b", raw_text)]
        if mentioned:
            new_accts = dict(config.accounts)
            fc = BlackoutWindow(
                always_blocked=True,
                reason=f"invalid account_schedule.yaml ({exc}); fail-closed",
            )
            for aid in mentioned:
                new_accts[aid] = replace(new_accts[aid], blackout_windows=(fc,))
            warnings.append(
                f"Rejected account_schedule.yaml ({exc}); fail-closed applied to {','.join(sorted(mentioned))}"
            )
            return replace(config, accounts=new_accts), warnings
        raise ConfigValidationError(f"Invalid account_schedule.yaml: {exc}") from exc

    # Per-account validation & overlay (invalid entry fails closed for that account only).
    new_accts = dict(config.accounts)
    changed = False
    has_account_error = False
    has_unknown_account = False
    for key, val in accts_map.items():
        if not isinstance(key, str) or not key.strip():
            has_account_error = True
            warnings.append("Rejected non-string account key in account_schedule.yaml")
            continue
        aid = key.strip()
        try:
            windows = _parse_account_blackout_windows(val, f"account_schedule.accounts.{aid}")
        except ConfigValidationError as exc:
            has_account_error = True
            warnings.append(f"Rejected account_schedule.yaml entry for {aid} ({exc}); fail-closed")
            if aid in new_accts:
                fc = BlackoutWindow(
                    always_blocked=True,
                    reason=f"invalid account_schedule.yaml entry ({exc}); fail-closed",
                )
                new_accts[aid] = replace(new_accts[aid], blackout_windows=(fc,))
                changed = True
            continue
        if aid in new_accts:
            new_accts[aid] = replace(new_accts[aid], blackout_windows=windows)
            changed = True
        else:
            # Unknown account id (most likely a typo such as `glm_ac01` -> `glm_ac1`): the valid
            # entries still apply, but this file must never become the last-good snapshot, otherwise
            # a later broken file would silently restore a schedule that lost the mistyped account.
            has_unknown_account = True
            warnings.append(
                f"Ignored account_schedule.yaml entry for unknown account {aid} "
                "(no such account in config.yaml); last-good schedule left unchanged"
            )

    if state_dir is not None and not has_account_error and not has_unknown_account:
        _save_last_good_account_schedule(state_dir, raw_text)

    return (replace(config, accounts=new_accts) if changed else config), warnings


_PLANNER_ALLOWED_FABLE_MODELS = frozenset({"claude-fable-5-2", "claude-fable-5-1", "claude-fable-5"})
_PLANNER_ALLOWED_NEON_MODELS = frozenset({"gemini-4-neon-high"})


def apply_planner_policy(config: BrokerConfig, config_path: Path) -> BrokerConfig:
    """Overlay optional companion ``planner_policy.yaml`` onto ``config``.

    Keeping the ``planner`` role, pool, and Fable/Neon planner workers in a companion
    file next to ``config.yaml`` preserves 100% compatibility with already-running
    legacy ``agent-broker-mcp`` processes (whose in-memory validators still hard-ban
    Fable in ``config.yaml``) while fresh processes immediately support ``role="planner"``.
    """
    env_path = os.environ.get("AGENT_BROKER_PLANNER_POLICY", "").strip()
    policy_path = Path(os.path.expanduser(env_path)) if env_path else (config_path.parent / "planner_policy.yaml")
    if not policy_path.is_file():
        return config
    try:
        raw = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ConfigValidationError(f"Invalid YAML in {policy_path}: {exc}") from exc
    if raw is None:
        return config
    root = _require_dict(raw, "planner_policy")
    _reject_unknown_keys(root, {"enabled", "workers"}, "planner_policy")
    enabled = root.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigValidationError("planner_policy.enabled must be boolean")
    if not enabled:
        return config

    workers_raw = _require_dict(root.get("workers"), "planner_policy.workers")
    if not workers_raw:
        raise ConfigValidationError("planner_policy.workers must define at least one Fable or Neon worker")

    from dataclasses import replace

    new_drivers = dict(config.drivers)
    new_workers = dict(config.workers)
    planner_wids: list[str] = []
    no_reserve_ov = QuotaOverride(
        block_above_5h_pct=100.0,
        block_above_7d_pct=100.0,
        max_reserve_pct=0.0,
        max_reserve_5h_pct=0.0,
        inflight_hold_5h_pct=0.0,
        inflight_hold_7d_pct=0.0,
    )

    for wid, wval in workers_raw.items():
        if not isinstance(wid, str) or not wid.strip():
            raise ConfigValidationError("planner_policy.workers keys must be non-empty strings")
        wid = wid.strip()
        if wid in new_workers:
            raise ConfigValidationError(f"planner_policy.workers.{wid} collides with an existing worker_id")
        wd = _require_dict(wval, f"planner_policy.workers.{wid}")
        _reject_unknown_keys(
            wd,
            {"account", "quota_bucket", "model", "effort", "enabled", "weight"},
            f"planner_policy.workers.{wid}",
        )
        acct_id = wd.get("account")
        if acct_id not in config.accounts:
            raise ConfigValidationError(f"planner_policy.workers.{wid}.account references unknown account {acct_id!r}")
        acct = config.accounts[acct_id]
        drv_id = acct.driver
        drv = new_drivers.get(drv_id)
        if drv is None:
            raise ConfigValidationError(f"planner_policy.workers.{wid} references unknown driver {drv_id!r}")

        model = wd.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ConfigValidationError(f"planner_policy.workers.{wid}.model must be a non-empty string")
        model = model.strip()
        norm_model = model.lower()
        if is_model_forbidden(model, config.safety_defaults.extra_forbidden_models, allow_fable=True):
            raise ConfigValidationError(f"planner_policy.workers.{wid}.model {model!r} is forbidden by extra_forbidden_models")

        bucket = str(wd.get("quota_bucket") or ("fable" if drv_id == "claude" else "gemini")).strip()
        if drv_id == "claude":
            if norm_model not in _PLANNER_ALLOWED_FABLE_MODELS:
                raise ConfigValidationError(
                    f"planner_policy.workers.{wid}.model {model!r} must be an allowed Fable model "
                    f"({sorted(_PLANNER_ALLOWED_FABLE_MODELS)})"
                )
            if bucket != "fable":
                raise ConfigValidationError(f"planner_policy.workers.{wid}.quota_bucket must be 'fable' for claude planner")
            # Overlay the Fable model into claude driver's in-memory allowed_models ONLY.
            if drv.allowed_models and model not in drv.allowed_models:
                new_drivers[drv_id] = replace(drv, allowed_models=(*drv.allowed_models, model))
            effort_raw = wd.get("effort", "high")
            if not isinstance(effort_raw, str) or effort_raw.strip().lower() != "high":
                raise ConfigValidationError(
                    f"planner_policy.workers.{wid}.effort must be 'high' for claude planner (got {effort_raw!r})"
                )
            effort_raw = "high"
        elif drv_id == "agy":
            if norm_model not in _PLANNER_ALLOWED_NEON_MODELS:
                raise ConfigValidationError(
                    f"planner_policy.workers.{wid}.model {model!r} must be an allowed Neon model "
                    f"({sorted(_PLANNER_ALLOWED_NEON_MODELS)})"
                )
            if bucket != "gemini":
                raise ConfigValidationError(f"planner_policy.workers.{wid}.quota_bucket must be 'gemini' for agy planner")
            if drv.allowed_models and model not in drv.allowed_models:
                new_drivers[drv_id] = replace(drv, allowed_models=(*drv.allowed_models, model))
            effort_raw = wd.get("effort")
        else:
            raise ConfigValidationError(
                f"planner_policy.workers.{wid} driver {drv_id!r} is not allowed; planner only allows claude (Fable) or agy (Neon)"
            )

        w_enabled = wd.get("enabled", True)
        if not isinstance(w_enabled, bool):
            raise ConfigValidationError(f"planner_policy.workers.{wid}.enabled must be boolean")
        weight = wd.get("weight", 1.0)
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) or float(weight) <= 0:
            raise ConfigValidationError(f"planner_policy.workers.{wid}.weight must be > 0")
        effort_val: str | None = None
        if effort_raw is not None:
            if not isinstance(effort_raw, str) or not effort_raw.strip():
                raise ConfigValidationError(f"planner_policy.workers.{wid}.effort must be null or non-empty string")
            effort_val = effort_raw.strip()

        new_workers[wid] = WorkerConfig(
            worker_id=wid,
            account=acct_id,
            quota_bucket=bucket,
            model=model,
            enabled=w_enabled,
            weight=float(weight),
            effort=effort_val,
            max_concurrency=None,
            roles_allowed=("planner",),
            quota_overrides=no_reserve_ov,
        )
        planner_wids.append(wid)

    if not any(new_workers[w].enabled for w in planner_wids):
        raise ConfigValidationError("planner_policy must have at least one enabled worker")

    new_roles = dict(config.roles)
    new_roles["planner"] = RoleConfig(role_name="planner", pool="planner", mode=RoleMode.WRITE)
    new_pools = dict(config.pools)
    new_pools["planner"] = PoolConfig(
        pool_name="planner",
        tiers=(TierConfig(name="planner", workers=tuple(planner_wids)),),
        fallback_on_non_quota_error=False,
        fallback_on_concurrency_full=False,
        guaranteed_slots=0,
    )
    return replace(
        config,
        drivers=new_drivers,
        workers=new_workers,
        roles=new_roles,
        pools=new_pools,
    )


DEFAULT_CONFIG_YAML = """\
schema_version: 1

defaults:
  quota:
    ttl_seconds: 180
    refresh_wait_budget_seconds: 6
    probe_timeout_seconds: 6
    probe_max_concurrency: 3
    probe_error_backoff_seconds: 30
    stale_max_age_seconds: 900
    cooldown_default_seconds: 1800
    block_above_5h_pct: 90
    block_above_7d_pct: 92
    inflight_penalty_pct: 5
  execution:
    startup_lease_seconds: 30
    turn_timeout_seconds: 59940
    kill_grace_seconds: 5
    log_retention_days: 3
    max_log_bytes: 10485760
  safety:
    extra_forbidden_models: []

drivers:
  agy:
    binary: "agy"
    enabled: true
    capabilities: ["read_only", "write"]
    probe: { enabled: true, timeout_seconds: 6 }
    allowed_models:
      - "gemini-4-neon-high"
      - "gemini-4-neon-medium"
      - "gemini-4-argon-high"
      - "gemini-3.8-flash-low"
      - "claude-opus-5-5-high"
      - "claude-opus-5-5-medium"
      - "claude-opus-5-5-low"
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
    allowed_models: []

accounts:
  agy_acc01:
    driver: "agy"
    enabled: true
    label: "Google/AGY 账户 01"
    auth_isolation:
      mode: "default"
    quota_overrides:
      gemini:
        block_above_7d_pct: 90
        reserve_per_hour_pct: 1.0
        reserve_per_day_pct: 15.0
        max_reserve_pct: 30.0
      3p:
        block_above_7d_pct: 95

  claude_acc01:
    driver: "claude"
    enabled: true
    label: "Anthropic Max 账户 01（与 Fable 主脑共享额度）"
    is_planner_shared: true
    auth_isolation:
      mode: "default"
    passive_quota_cache: "~/.cache/claude_usage/rate_limits.json"
    quota_overrides:
      default:
        block_above_5h_pct: 85
        block_above_7d_pct: 85

  codex_acc01:
    driver: "codex"
    enabled: true
    label: "Codex 账户 01"
    auth_isolation:
      mode: "default"
    quota_overrides:
      default:
        block_above_5h_pct: 100
        block_above_7d_pct: 100

workers:
  neo_acc01:
    account: "agy_acc01"
    quota_bucket: "gemini"
    model: "gemini-4-neon-high"
    enabled: true
    weight: 1.0
  agy_opus_acc01:
    account: "agy_acc01"
    quota_bucket: "3p"
    model: "claude-opus-5-5-high"
    enabled: true
    weight: 1.0
  opus_acc01:
    account: "claude_acc01"
    quota_bucket: "default"
    model: "claude-opus-5-5"
    enabled: true
    weight: 0.5
  codex_acc01:
    account: "codex_acc01"
    quota_bucket: "default"
    model: "gpt-6.2-sol"
    enabled: true
    weight: 1.0

roles:
  explore:     { pool: "large_context", mode: "read_only" }
  implement:   { pool: "execution",     mode: "write" }
  test:        { pool: "execution",     mode: "write" }
  review:      { pool: "review",        mode: "read_only" }
  plan_review: { pool: "review",        mode: "read_only" }
  code_review: { pool: "review",        mode: "read_only" }

pools:
  large_context:
    fallback_on_non_quota_error: false
    fallback_on_concurrency_full: false
    tiers:
      - name: "primary"
        strategy: "remaining_weighted"
        workers: ["neo_acc01", "agy_opus_acc01", "opus_acc01"]
      - name: "fallback"
        strategy: "remaining_weighted"
        workers: ["codex_acc01"]
        announce_fallback: true
  execution:
    fallback_on_non_quota_error: false
    fallback_on_concurrency_full: false
    tiers:
      - name: "primary"
        strategy: "remaining_weighted"
        workers: ["neo_acc01", "agy_opus_acc01", "opus_acc01"]
      - name: "fallback"
        strategy: "remaining_weighted"
        workers: ["codex_acc01"]
        announce_fallback: true
  review:
    fallback_on_non_quota_error: false
    fallback_on_concurrency_full: false
    tiers:
      - name: "primary"
        strategy: "remaining_weighted"
        workers: ["codex_acc01"]
      - name: "fallback"
        strategy: "remaining_weighted"
        workers: ["agy_opus_acc01", "neo_acc01", "opus_acc01"]
        announce_fallback: true
"""


# ---------------------------------------------------------------------------
# plan_review.yaml: the optional companion file for the new plan review
# ---------------------------------------------------------------------------

PLAN_REVIEW_YAML_NAME = "plan_review.yaml"
PLAN_REVIEW_SETTINGS_ENV = "AGENT_BROKER_PLAN_REVIEW"

# Settings the user decides (values fixed by the plan; changing them needs the user's word).
_PLAN_REVIEW_USER_KEYS = ("part1_char_limit", "exam_max_false_positives")
# Settings the implementation decides (documented defaults; changing them needs no one).
_PLAN_REVIEW_IMPL_KEYS = (
    "periodic_exam_enabled",
    "exam_repeats_enable",
    "exam_repeats_periodic",
    "exam_interval_days",
    "exam_recent_start_minutes",
    "exam_max_failed_starts",
    "parent_gone_minutes",
    "max_reasks",
    "max_lane_families",
    "adversary_batch_size",
    "min_quote_chars",
    "quote_lookback_days",
)
PLAN_REVIEW_KEYS = _PLAN_REVIEW_USER_KEYS + _PLAN_REVIEW_IMPL_KEYS


@dataclass(frozen=True)
class PlanReviewSettings:
    """Values the new (three-lane) plan review reads; the old way needs none of them."""

    part1_char_limit: int = 3000
    # Adversary: wrong answers allowed per hundred answers. None counts as 0. Only the score shown by
    # `plan-exam status` depends on it; it never keeps the new review from being switched on.
    exam_max_false_positives: float | None = None
    # Forward and checker: wrong items allowed per pass (plan §10 starts both at 1). Set them
    # with the mapping form of exam_max_false_positives; a plain number sets the adversary only.
    exam_max_false_positives_forward: int = 1
    exam_max_false_positives_checker: int = 1
    # 定期自动再考默认关闭（P27：考试由使用者决定，不再定期自动重考）。
    periodic_exam_enabled: bool = False
    exam_repeats_enable: int = 2
    exam_repeats_periodic: int = 1
    exam_interval_days: int = 14
    exam_recent_start_minutes: int = 60
    exam_max_failed_starts: int = 3
    parent_gone_minutes: int = 10
    max_reasks: int = 2
    # None means "no separate cap": every user-approved family gets one try (plan §10).
    max_lane_families: int | None = None
    adversary_batch_size: int = 40
    min_quote_chars: int = 6
    quote_lookback_days: int = 30

    def to_dict(self) -> dict[str, Any]:
        return {
            "part1_char_limit": self.part1_char_limit,
            "exam_max_false_positives": self.exam_max_false_positives,
            "periodic_exam_enabled": self.periodic_exam_enabled,
            "exam_repeats_enable": self.exam_repeats_enable,
            "exam_repeats_periodic": self.exam_repeats_periodic,
            "exam_interval_days": self.exam_interval_days,
            "exam_recent_start_minutes": self.exam_recent_start_minutes,
            "exam_max_failed_starts": self.exam_max_failed_starts,
            "parent_gone_minutes": self.parent_gone_minutes,
            "max_reasks": self.max_reasks,
            "max_lane_families": self.max_lane_families,
            "adversary_batch_size": self.adversary_batch_size,
            "min_quote_chars": self.min_quote_chars,
            "quote_lookback_days": self.quote_lookback_days,
        }


def plan_review_settings_path(config_path: Path | str | None = None) -> Path:
    """Where plan_review.yaml lives: the env var wins, then next to config.yaml, then the default dir."""
    env_path = os.environ.get(PLAN_REVIEW_SETTINGS_ENV, "").strip()
    if env_path:
        return Path(env_path).expanduser()
    if config_path is not None:
        return Path(config_path).expanduser().parent / PLAN_REVIEW_YAML_NAME
    return Path.home() / ".config" / "agent-broker" / PLAN_REVIEW_YAML_NAME


def _plan_review_int(raw: Any, key: str, warnings: list[str], *, min_value: int = 1) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < min_value:
        warnings.append(f"plan_review.yaml：{key} 的值 {raw!r} 不对，要 >= {min_value} 的整数，用默认值")
        return getattr(PlanReviewSettings(), key)
    return raw


def load_plan_review_settings(
    path: Path | str | None,
) -> tuple[PlanReviewSettings, list[str]]:
    """Read the optional plan_review.yaml. Missing file -> defaults; bad values -> defaults + warnings.

    The file is optional on purpose: without it the new review keeps its documented
    default values, and nothing in it is needed to switch the new review on.
    """
    defaults = PlanReviewSettings()
    if path is None:
        return defaults, []
    p = Path(path).expanduser()
    if not p.is_file():
        return defaults, []
    try:
        raw_text = p.read_text(encoding="utf-8")
    except OSError as exc:
        return defaults, [f"plan_review.yaml：读不出来（{exc}），用默认值"]
    try:
        data = yaml.load(raw_text, Loader=_UniqueKeySafeLoader)
    except Exception as exc:
        return defaults, [f"plan_review.yaml：不是合法的 YAML（{exc}），用默认值"]
    if data is None:
        return defaults, []
    if not isinstance(data, dict):
        return defaults, ["plan_review.yaml：顶层要是一个映射，用默认值"]
    root = data.get("plan_review") if isinstance(data.get("plan_review"), dict) else data

    warnings: list[str] = []
    values: dict[str, Any] = {}
    for key in PLAN_REVIEW_KEYS:
        if key not in root:
            continue
        raw = root[key]
        if key == "exam_max_false_positives":
            if isinstance(raw, dict):
                # Mapping form: one limit per kind of exam (plan §10).
                rate = raw.get("adversary_per_hundred")
                if rate is None:
                    values[key] = None
                elif isinstance(rate, bool) or not isinstance(rate, (int, float)) or rate < 0:
                    warnings.append(
                        f"plan_review.yaml：{key}.adversary_per_hundred 的值 {rate!r} 不对，要是不小于 0 的数，用默认值"
                    )
                else:
                    values[key] = float(rate)
                for sub, field_name in (
                    ("forward_per_pass", "exam_max_false_positives_forward"),
                    ("checker_per_pass", "exam_max_false_positives_checker"),
                ):
                    if sub not in raw:
                        continue
                    count = raw[sub]
                    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                        warnings.append(
                            f"plan_review.yaml：{key}.{sub} 的值 {count!r} 不对，要是不小于 0 的整数，用默认值"
                        )
                    else:
                        values[field_name] = count
                for sub in sorted(set(raw) - {"adversary_per_hundred", "forward_per_pass", "checker_per_pass"}):
                    warnings.append(f"plan_review.yaml：{key}.{sub} 不认识，忽略")
                continue
            if raw is None:
                values[key] = None
            elif isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw < 0:
                warnings.append(f"plan_review.yaml：{key} 的值 {raw!r} 不对，要是不小于 0 的数，用默认值")
            else:
                values[key] = float(raw)
            continue
        if key == "periodic_exam_enabled":
            if not isinstance(raw, bool):
                warnings.append(f"plan_review.yaml：{key} 的值 {raw!r} 不对，要是 true 或 false，用默认值")
            else:
                values[key] = raw
            continue
        if key == "max_lane_families":
            if raw is None:
                values[key] = None
            else:
                values[key] = _plan_review_int(raw, key, warnings, min_value=1)
            continue
        values[key] = _plan_review_int(raw, key, warnings, min_value=1)

    unknown = sorted(set(root) - set(PLAN_REVIEW_KEYS))
    for key in unknown:
        warnings.append(f"plan_review.yaml：{key} 不认识，忽略")
    return PlanReviewSettings(**values), warnings
