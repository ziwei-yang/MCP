"""T0 baseline guards for the usage analytics work (plan §0 / §6 T0).

These guards freeze behaviour that the analytics/backfill work must NEVER change:
- ``turn_timeout_seconds`` default stays 59940 (never tightened);
- ``config.yaml`` allowed-key whitelist for the static sections is unchanged (no new keys,
  ``schema_version`` stays 1);
- pre-existing table column sets are unchanged (only the approved additive columns/tables may appear);
- ``extract_attempt_tokens`` normalisation stays bit-for-bit identical.
"""

from __future__ import annotations

from pathlib import Path
import sqlite3

import yaml

import agent_broker.config as config_mod
from agent_broker.config import DEFAULT_CONFIG_YAML, parse_and_validate_config
from agent_broker.db import BrokerDB
from agent_broker.usage_report import extract_attempt_tokens


# Snapshot of the allowed-key whitelist of every static config section (taken before T1).
_ALLOWED_KEYS_SNAPSHOT: dict[str, tuple[str, ...]] = {
    "config root": ("accounts", "defaults", "drivers", "pools", "roles", "schema_version", "workers"),
    "defaults": ("execution", "quota", "safety"),
    "defaults.execution": (
        "auto_gc_interval_seconds",
        "global_max_concurrency",
        "kill_grace_seconds",
        "log_retention_days",
        "max_log_bytes",
        "max_sessions_mb",
        "min_free_disk_gb",
        "session_retention_hours",
        "startup_lease_seconds",
        "turn_timeout_seconds",
        "worktree_retention_hours",
    ),
    "defaults.quota": (
        "block_above_5h_pct",
        "block_above_7d_pct",
        "cooldown_default_seconds",
        "inflight_penalty_pct",
        "local_window_budget",
        "local_window_seconds",
        "probe_error_backoff_seconds",
        "probe_max_concurrency",
        "probe_timeout_seconds",
        "refresh_wait_budget_seconds",
        "stale_max_age_seconds",
        "ttl_seconds",
    ),
    "defaults.safety": (
        "extra_forbidden_models",
    ),
}

# Snapshot of the pre-existing schema (taken before T1). Columns may only ever be ADDED.
_EXISTING_TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "account_identities": ('account_id', 'driver', 'account_subject', 'subject_hash', 'cred_fingerprint', 'auth_error', 'config_generation', 'updated_at'),
    "apply_journals": ('journal_id', 'task_id', 'turn_id', 'repo_root', 'target_branch', 'base_oid', 'pre_index_tree', 'patch_sha256', 'per_path_hashes_json', 'status', 'resolution_note', 'created_at', 'updated_at'),
    "attempts": ('attempt_id', 'task_id', 'turn_id', 'retry_of_attempt_id', 'status', 'cancel_reason', 'worker_id', 'account_id', 'account_subject', 'driver', 'quota_scope_id', 'model_id', 'effort', 'pool_name', 'tier_name', 'announce_fallback', 'fallback_reason', 'config_generation', 'runner_pid', 'runner_start_time', 'worker_pgid', 'worker_start_time', 'lease_expires_at', 'running_started_at', 'turn_deadline_at', 'cancel_requested_at', 'started_at', 'ended_at', 'entered_running', 'error_code', 'log_path', 'input_tokens', 'cache_read_tokens', 'cache_write_tokens', 'output_tokens'),
    "config_meta": ('id', 'config_generation', 'config_hash', 'raw_yaml', 'updated_at'),
    "cooldowns": ('quota_scope_id', 'cooldown_until', 'invalidated_seq', 'reason'),
    "probe_leases": ('account_id', 'lease_until', 'probe_seq', 'error_count', 'backoff_until', 'last_error'),
    "quota_history": ('id', 'observed_at', 'quota_scope_id', 'driver', 'bucket', 'used_5h', 'resets_5h', 'used_7d', 'resets_7d'),
    "quota_snapshots": ('quota_scope_id', 'driver', 'bucket', 'windows_json', 'ordinary_usage_allowed', 'last_applied_seq', 'probe_started_at', 'observed_at', 'source', 'last_error'),
    "reviews": ('review_task_id', 'review_turn_id', 'source_task_id', 'source_turn_id', 'patch_sha256', 'verdict', 'review_seq', 'completed_at'),
    "sequences": ('name', 'val'),
    "sticky_blocks": ('quota_scope_id', 'blocked_seq', 'blocked_at', 'resets_at'),
    "tasks": ('task_id', 'role', 'mode', 'repo_root', 'workdir', 'target_branch', 'base_oid', 'worktree_path', 'latest_turn_id', 'apply_status', 'worker_id', 'account_id', 'account_subject', 'cred_fingerprint', 'driver', 'quota_scope_id', 'model_id', 'session_id', 'source_task_id', 'source_turn_id', 'source_patch_sha256', 'title', 'caller', 'step', 'requested_worker', 'parent_task_id', 'created_at', 'updated_at', 'plan_stage'),
    "turns": ('task_id', 'turn_id', 'prompt', 'status', 'active_attempt_id', 'summary_json', 'patch_sha256', 'artifact_dir', 'error_code', 'created_at', 'ended_at'),
}

# Only these additive columns / tables are approved by plan §2.2.
_APPROVED_NEW_COLUMNS: dict[str, frozenset[str]] = {
    "apply_journals": frozenset({"apply_category", "plan_paths_json", "plan_body_edits_json"}),
    "attempts": frozenset({"token_status", "token_source"}),
    "quota_snapshots": frozenset({"balance_json"}),
    "tasks": frozenset({"origin", "review_lane"}),
}
_APPROVED_NEW_TABLES = frozenset(
    {
        "main_chat_usage_hourly",
        "main_chat_scan_state",
        "main_chat_seen_ids",
        "benchmark_runs",
        "plan_reviews",
        "plan_apply_rejections",
        "runtime_flags",
        "plan_apply_hook_checks",
        # T8: the new plan-review tables (plan 4.3).
        "plan_lane_turns",
        "plan_lanes",
        "plan_findings",
        "plan_objections",
        "user_quotes",
        "quote_plan_links",
        "plan_exam_results",
        "plan_exam_due",
        "plan_notices",
    }
)


def test_defaults_unchanged() -> None:
    cfg = parse_and_validate_config(DEFAULT_CONFIG_YAML)
    # Never tighten the long-running turn tolerance.
    assert cfg.execution_defaults.turn_timeout_seconds == 59940
    raw = yaml.safe_load(DEFAULT_CONFIG_YAML)
    assert raw["schema_version"] == 1
    # Omitting turn_timeout_seconds still falls back to exactly 59940 (no new required key).
    raw["defaults"]["execution"].pop("turn_timeout_seconds", None)
    cfg2 = parse_and_validate_config(yaml.safe_dump(raw))
    assert cfg2.execution_defaults.turn_timeout_seconds == 59940


def test_config_allowed_keys_whitelist_snapshot(monkeypatch) -> None:
    recorded: dict[str, tuple[str, ...]] = {}
    orig = config_mod._reject_unknown_keys

    def _spy(obj, allowed, ctx):
        recorded.setdefault(ctx, tuple(sorted(allowed)))
        return orig(obj, allowed, ctx)

    monkeypatch.setattr(config_mod, "_reject_unknown_keys", _spy)
    parse_and_validate_config(DEFAULT_CONFIG_YAML)
    for ctx, keys in _ALLOWED_KEYS_SNAPSHOT.items():
        assert recorded.get(ctx) == keys, ctx


def test_config_does_not_add_required_keys() -> None:
    """Dropping every optional execution/quota key must still parse (no new mandatory keys)."""
    raw = yaml.safe_load(DEFAULT_CONFIG_YAML)
    raw["defaults"]["execution"] = {}
    raw["defaults"]["quota"] = {}
    cfg = parse_and_validate_config(yaml.safe_dump(raw))
    assert cfg.execution_defaults.turn_timeout_seconds == 59940


def test_existing_table_columns_unchanged(tmp_path: Path) -> None:
    BrokerDB(tmp_path / "state.db")
    conn = sqlite3.connect(tmp_path / "state.db")
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        assert set(_EXISTING_TABLE_COLUMNS) <= tables
        assert tables - set(_EXISTING_TABLE_COLUMNS) <= _APPROVED_NEW_TABLES
        for table, expected in _EXISTING_TABLE_COLUMNS.items():
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
            # Existing columns keep their position/order; only approved columns may be appended.
            assert tuple(cols[: len(expected)]) == expected, table
            extra = set(cols[len(expected):])
            assert extra <= _APPROVED_NEW_COLUMNS.get(table, frozenset()), (table, extra)
    finally:
        conn.close()


def test_extract_attempt_tokens_behaviour_frozen() -> None:
    assert extract_attempt_tokens(
        "codex",
        {"turn_input_tokens": 1_270_780, "turn_cached_input_tokens": 1_137_408, "turn_output_tokens": 5_961},
    ) == (133_372, 1_137_408, 0, 5_961)
    assert extract_attempt_tokens(
        "codex", {}, {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 50}
    ) == (600, 400, 0, 50)
    assert extract_attempt_tokens(
        "minimax",
        {},
        {"inputTokens": 50_000, "cacheReadTokens": 1_400_000, "cacheWriteTokens": 2_000, "outputTokens": 20_000},
    ) == (50_000, 1_400_000, 2_000, 20_000)
    assert extract_attempt_tokens(
        "claude",
        {},
        {"input_tokens": 10, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 30, "output_tokens": 40},
    ) == (10, 20, 30, 40)
    assert extract_attempt_tokens(
        "agy",
        {"session_input_tokens": 355_389, "session_cache_read_tokens": 6_019_949, "session_output_tokens": 38_394},
    ) == (355_389, 6_019_949, 0, 38_394)
    assert extract_attempt_tokens("agy", {}, {"input_tokens": 5, "cache_read_tokens": 6, "output_tokens": 7}) == (
        5,
        6,
        0,
        7,
    )
    assert extract_attempt_tokens("minimax", {}, {}) == (None, None, None, None)
    assert extract_attempt_tokens("codex", None, None) == (None, None, None, None)
    # Negative / bool values are rejected, never coerced.
    assert extract_attempt_tokens("claude", {}, {"input_tokens": -1, "output_tokens": True}) == (
        None,
        None,
        None,
        None,
    )
