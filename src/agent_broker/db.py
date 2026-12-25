"""SQLite WAL state machine with BEGIN IMMEDIATE atomic claim, CAS handshakes, and review/apply journals."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
from pathlib import Path
import random
import sqlite3
import time
from typing import TYPE_CHECKING, Any, Iterator
import uuid

if TYPE_CHECKING:
    from agent_broker.plan_review import PlanReviewBinding, PlanReviewSettlement

from agent_broker.config import ConfigValidationError, parse_and_validate_config
from agent_broker.models import (
    ACTIVE_ATTEMPT_STATUSES,
    ApplyStatus,
    AttemptStatus,
    BLOCKED_TASK_APPLY_STATUSES,
    BrokerConfig,
    CooldownState,
    ErrorCode,
    QuotaSnapshot,
    ReviewVerdict,
    RouteDecision,
    RuntimeRoutingState,
    StickyBlockState,
    TERMINAL_ATTEMPT_STATUSES,
    WindowUsage,
    AccountRuntimeInfo,
)
from agent_broker.router import (
    compute_subject_hash,
    effective_window_threshold,
    is_fable_explicit_allowed,
    make_quota_scope_id,
    resolve_dynamic_reserve_policy,
    route_turn,
)
from agent_broker.subscriptions import Subscriptions


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS config_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    config_generation INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    raw_yaml TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sequences (
    name TEXT PRIMARY KEY,
    val INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS account_identities (
    account_id TEXT PRIMARY KEY,
    driver TEXT NOT NULL,
    account_subject TEXT,
    subject_hash TEXT,
    cred_fingerprint TEXT,
    auth_error TEXT,
    config_generation INTEGER NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS quota_snapshots (
    quota_scope_id TEXT PRIMARY KEY,
    driver TEXT NOT NULL,
    bucket TEXT NOT NULL,
    windows_json TEXT NOT NULL,
    ordinary_usage_allowed INTEGER NOT NULL DEFAULT 1,
    last_applied_seq INTEGER NOT NULL,
    probe_started_at REAL NOT NULL,
    observed_at REAL NOT NULL,
    source TEXT NOT NULL,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS cooldowns (
    quota_scope_id TEXT PRIMARY KEY,
    cooldown_until REAL NOT NULL,
    invalidated_seq INTEGER NOT NULL,
    reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sticky_blocks (
    quota_scope_id TEXT PRIMARY KEY,
    blocked_seq INTEGER NOT NULL,
    blocked_at REAL NOT NULL,
    resets_at REAL
);

CREATE TABLE IF NOT EXISTS probe_leases (
    account_id TEXT PRIMARY KEY,
    lease_until REAL NOT NULL,
    probe_seq INTEGER NOT NULL,
    error_count INTEGER NOT NULL DEFAULT 0,
    backoff_until REAL NOT NULL DEFAULT 0.0,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    mode TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    workdir TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    base_oid TEXT NOT NULL,
    worktree_path TEXT,
    latest_turn_id INTEGER NOT NULL DEFAULT 1,
    apply_status TEXT NOT NULL DEFAULT 'none',
    worker_id TEXT,
    account_id TEXT,
    account_subject TEXT,
    cred_fingerprint TEXT,
    driver TEXT,
    quota_scope_id TEXT,
    model_id TEXT,
    session_id TEXT,
    source_task_id TEXT,
    source_turn_id INTEGER,
    source_patch_sha256 TEXT,
    title TEXT,
    caller TEXT,
    step TEXT,
    requested_worker TEXT,
    parent_task_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS turns (
    task_id TEXT NOT NULL,
    turn_id INTEGER NOT NULL,
    prompt TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    active_attempt_id TEXT,
    summary_json TEXT,
    patch_sha256 TEXT,
    artifact_dir TEXT,
    error_code TEXT,
    created_at REAL NOT NULL,
    ended_at REAL,
    PRIMARY KEY (task_id, turn_id),
    FOREIGN KEY (task_id) REFERENCES tasks(task_id)
);

CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    turn_id INTEGER NOT NULL,
    retry_of_attempt_id TEXT,
    status TEXT NOT NULL,
    cancel_reason TEXT,
    worker_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    account_subject TEXT,
    driver TEXT NOT NULL,
    quota_scope_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    effort TEXT,
    pool_name TEXT NOT NULL,
    tier_name TEXT NOT NULL,
    announce_fallback INTEGER NOT NULL DEFAULT 0,
    fallback_reason TEXT,
    config_generation INTEGER NOT NULL,
    runner_pid INTEGER NOT NULL,
    runner_start_time TEXT NOT NULL,
    worker_pgid INTEGER,
    worker_start_time TEXT,
    lease_expires_at REAL NOT NULL,
    running_started_at REAL,
    turn_deadline_at REAL,
    cancel_requested_at REAL,
    started_at REAL NOT NULL,
    ended_at REAL,
    entered_running INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    log_path TEXT,
    input_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    output_tokens INTEGER,
    FOREIGN KEY (task_id, turn_id) REFERENCES turns(task_id, turn_id)
);

CREATE INDEX IF NOT EXISTS idx_attempts_status ON attempts(status);
CREATE INDEX IF NOT EXISTS idx_attempts_task_turn ON attempts(task_id, turn_id);
CREATE INDEX IF NOT EXISTS idx_attempts_scope_ended ON attempts(quota_scope_id, ended_at);

CREATE TABLE IF NOT EXISTS quota_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    observed_at REAL NOT NULL,
    quota_scope_id TEXT NOT NULL,
    driver TEXT NOT NULL,
    bucket TEXT NOT NULL,
    used_5h REAL,
    resets_5h REAL,
    used_7d REAL,
    resets_7d REAL
);

CREATE INDEX IF NOT EXISTS idx_quota_history_scope_ts ON quota_history(quota_scope_id, observed_at);

CREATE TABLE IF NOT EXISTS reviews (
    review_task_id TEXT NOT NULL,
    review_turn_id INTEGER NOT NULL,
    source_task_id TEXT NOT NULL,
    source_turn_id INTEGER NOT NULL,
    patch_sha256 TEXT NOT NULL,
    verdict TEXT NOT NULL DEFAULT 'pending',
    review_seq INTEGER,
    completed_at REAL,
    PRIMARY KEY (review_task_id, review_turn_id)
);

CREATE INDEX IF NOT EXISTS idx_reviews_source ON reviews(source_task_id, source_turn_id, patch_sha256);

CREATE TABLE IF NOT EXISTS plan_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_task_id TEXT NOT NULL,
    review_turn_id INTEGER NOT NULL,
    plan_repo_root TEXT NOT NULL,
    plan_rel_path TEXT NOT NULL,
    plan_part INTEGER NOT NULL CHECK (plan_part IN (1, 2)),
    submitted_path TEXT NOT NULL,
    submitted_body_sha256 TEXT NOT NULL,
    submitted_has_marker INTEGER NOT NULL CHECK (submitted_has_marker IN (0, 1)),
    completed_body_sha256 TEXT,
    completed_has_marker INTEGER CHECK (completed_has_marker IN (0, 1)),
    review_mode TEXT,
    single_lane_reason TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    converged INTEGER NOT NULL DEFAULT 0 CHECK (converged IN (0, 1)),
    reason TEXT,
    lanes_json TEXT,
    created_at REAL NOT NULL,
    completed_at REAL,
    UNIQUE (review_task_id, review_turn_id),
    FOREIGN KEY (review_task_id, review_turn_id) REFERENCES turns(task_id, turn_id)
);

CREATE INDEX IF NOT EXISTS idx_plan_reviews_plan_latest
    ON plan_reviews(plan_repo_root, plan_rel_path, plan_part, id DESC);
CREATE INDEX IF NOT EXISTS idx_plan_reviews_created
    ON plan_reviews(created_at);

CREATE TABLE IF NOT EXISTS plan_apply_rejections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    turn_id INTEGER NOT NULL,
    repo_root TEXT NOT NULL,
    patch_sha256 TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    reason TEXT NOT NULL,
    plans_json TEXT,
    code_files_json TEXT,
    created_at REAL NOT NULL,
    FOREIGN KEY (task_id, turn_id) REFERENCES turns(task_id, turn_id)
);

CREATE INDEX IF NOT EXISTS idx_plan_apply_rejections_task_turn
    ON plan_apply_rejections(task_id, turn_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_plan_apply_rejections_created
    ON plan_apply_rejections(created_at);

CREATE TABLE IF NOT EXISTS apply_journals (
    journal_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    turn_id INTEGER NOT NULL,
    repo_root TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    base_oid TEXT NOT NULL,
    pre_index_tree TEXT NOT NULL,
    patch_sha256 TEXT NOT NULL,
    per_path_hashes_json TEXT NOT NULL,
    status TEXT NOT NULL,
    resolution_note TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    apply_category TEXT,
    plan_paths_json TEXT,
    plan_body_edits_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_apply_journals_repo_status ON apply_journals(repo_root, status);
CREATE INDEX IF NOT EXISTS idx_apply_journals_task ON apply_journals(task_id, status);

CREATE TABLE IF NOT EXISTS runtime_flags (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS plan_apply_hook_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    turn_id INTEGER NOT NULL,
    repo_root TEXT NOT NULL,
    patch_sha256 TEXT NOT NULL,
    apply_category TEXT,
    plan_paths_json TEXT,
    plan_body_edits_json TEXT,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_plan_apply_hook_checks_lookup
    ON plan_apply_hook_checks(task_id, turn_id, patch_sha256, id DESC);

CREATE TABLE IF NOT EXISTS plan_lane_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id INTEGER NOT NULL,
    task_id TEXT NOT NULL,
    turn_id INTEGER NOT NULL,
    lane TEXT NOT NULL,
    batch_no INTEGER NOT NULL DEFAULT 1,
    is_reask INTEGER NOT NULL DEFAULT 0 CHECK (is_reask IN (0, 1)),
    reply_text TEXT,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_plan_lane_turns_review
    ON plan_lane_turns(review_id, lane, id);

CREATE TABLE IF NOT EXISTS plan_lanes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id INTEGER NOT NULL,
    lane TEXT NOT NULL,
    model_index INTEGER NOT NULL DEFAULT 1,
    model_family TEXT,
    model TEXT,
    reask_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    result_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL,
    UNIQUE (review_id, lane, model_index)
);

CREATE TABLE IF NOT EXISTS plan_findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    rule_id INTEGER,
    rule_quote TEXT,
    plan_quote TEXT,
    checked_places TEXT,
    missing_content TEXT,
    reason TEXT,
    must_fix INTEGER NOT NULL DEFAULT 0 CHECK (must_fix IN (0, 1)),
    locator TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL,
    updated_at REAL,
    detail_json TEXT,
    binding TEXT,
    rule_body_hash TEXT,
    needs_reconfirm INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_plan_findings_review
    ON plan_findings(review_id, status, id);

CREATE TABLE IF NOT EXISTS plan_objections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    finding_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT '待核对',
    author_reason TEXT,
    review_model TEXT,
    review_verdict TEXT,
    user_decision TEXT,
    created_at REAL NOT NULL,
    updated_at REAL,
    counted_side TEXT,
    rule_change TEXT,
    rule_effective_from TEXT,
    decision_binding TEXT,
    plan_part INTEGER,
    recheck_kind TEXT,
    recheck_state TEXT,
    recheck_task_id TEXT,
    recheck_family TEXT,
    recheck_reason TEXT,
    recheck_error TEXT,
    rule_gap_flag INTEGER NOT NULL DEFAULT 0,
    rule_change_text TEXT,
    reported_at REAL,
    notice_id INTEGER,
    asked_at REAL,
    author_plain TEXT,
    user_quote_id INTEGER,
    decision_quote TEXT
);

CREATE INDEX IF NOT EXISTS idx_plan_objections_finding
    ON plan_objections(finding_id, id);

CREATE TABLE IF NOT EXISTS user_quotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    purpose TEXT NOT NULL,
    plan_repo_root TEXT,
    plan_rel_path TEXT,
    plan_part INTEGER,
    finding_id INTEGER,
    quote TEXT NOT NULL,
    source_file TEXT,
    session_id TEXT,
    message_id TEXT,
    quoted_at REAL,
    context TEXT,
    check_model TEXT,
    check_result TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS quote_plan_links (
    source TEXT NOT NULL,
    message_id TEXT NOT NULL,
    plan_repo_root TEXT,
    plan_rel_path TEXT,
    created_at REAL NOT NULL,
    PRIMARY KEY (source, message_id)
);

CREATE TABLE IF NOT EXISTS plan_exam_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lane TEXT NOT NULL,
    model_family TEXT NOT NULL,
    model TEXT NOT NULL,
    taskbook_version TEXT NOT NULL,
    period_start REAL NOT NULL,
    question_no TEXT NOT NULL,
    repeat_no INTEGER NOT NULL DEFAULT 1,
    rules_commit TEXT,
    expected TEXT,
    actual TEXT,
    passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
    reason TEXT,
    created_at REAL NOT NULL,
    UNIQUE (lane, model_family, model, taskbook_version, period_start, question_no, repeat_no)
);

CREATE INDEX IF NOT EXISTS idx_plan_exam_results_period
    ON plan_exam_results(lane, period_start);

CREATE TABLE IF NOT EXISTS plan_exam_due (
    lane TEXT NOT NULL,
    model_family TEXT NOT NULL,
    model TEXT NOT NULL,
    taskbook_version TEXT NOT NULL,
    period_start REAL NOT NULL,
    last_done_start REAL,
    next_due_at REAL,
    last_started_at REAL,
    failed_starts INTEGER NOT NULL DEFAULT 0,
    failed_paper TEXT,
    created_at REAL NOT NULL,
    updated_at REAL,
    PRIMARY KEY (lane, model_family, model, taskbook_version)
);

CREATE TABLE IF NOT EXISTS plan_notices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at REAL NOT NULL,
    delivered_at REAL
);

CREATE INDEX IF NOT EXISTS idx_plan_notices_created
    ON plan_notices(created_at);
"""

PLAN_GATE_ENABLED_FLAG_KEY = "plan_gate.enabled"
PLAN_GATE_SHARED_DICT_FLAG_KEY = "plan_gate.shared_rule_dictionary_path"
# The marker for the new review scheme. It only matters while the total switch is on.
PLAN_GATE_REVIEW_SCHEME_FLAG_KEY = "plan_gate.review_scheme"
PLAN_GATE_REVIEW_SCHEMES = ("legacy", "triple")
PLAN_GATE_DEFAULT_REVIEW_SCHEME = "legacy"
PLAN_GATE_REQUIRED_TABLES = (
    "plan_reviews",
    "plan_apply_rejections",
    "runtime_flags",
    "plan_apply_hook_checks",
)
PLAN_GATE_REQUIRED_APPLY_JOURNAL_COLUMNS = (
    "apply_category",
    "plan_paths_json",
    "plan_body_edits_json",
)
_UNSET = object()


def _plan_review_scheme(
    conn: sqlite3.Connection,
    plan_repo_root: str,
    plan_rel_path: str,
    plan_part: int,
) -> str:
    """The way this part of this plan is reviewed right now (plan 4.2).

    Legacy unless the new review is switched on and this is Part 1.
    """
    from agent_broker.plan_review import scheme_for_plan

    return scheme_for_plan(conn, plan_repo_root, plan_rel_path, int(plan_part))


def _read_plan_gate_settings_from_conn(conn: sqlite3.Connection) -> tuple[bool, str | None]:
    rows = conn.execute(
        "SELECT key, value FROM runtime_flags WHERE key IN (?, ?)",
        (PLAN_GATE_ENABLED_FLAG_KEY, PLAN_GATE_SHARED_DICT_FLAG_KEY),
    ).fetchall()
    by_key = {str(r[0]): r[1] for r in rows}
    enabled_raw = by_key.get(PLAN_GATE_ENABLED_FLAG_KEY)
    enabled = (str(enabled_raw).strip() == "1") if enabled_raw is not None else False
    dict_raw = by_key.get(PLAN_GATE_SHARED_DICT_FLAG_KEY)
    shared_dict = str(dict_raw).strip() if dict_raw is not None and str(dict_raw).strip() else None
    return enabled, shared_dict


def _read_plan_gate_scheme_from_conn(conn: sqlite3.Connection) -> str:
    """The review scheme marker; a missing or unknown value means the old way."""
    try:
        row = conn.execute(
            "SELECT value FROM runtime_flags WHERE key=?",
            (PLAN_GATE_REVIEW_SCHEME_FLAG_KEY,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return PLAN_GATE_DEFAULT_REVIEW_SCHEME
        raise
    if row is None:
        return PLAN_GATE_DEFAULT_REVIEW_SCHEME
    value = str(row[0]).strip()
    return value if value in PLAN_GATE_REVIEW_SCHEMES else PLAN_GATE_DEFAULT_REVIEW_SCHEME


def read_plan_gate_scheme_readonly(
    db_path: Path | str,
    busy_timeout_ms: int = 800,
) -> str:
    """Strictly read-only read of the review scheme marker (never creates anything)."""
    p = Path(db_path)
    if not p.is_file():
        return PLAN_GATE_DEFAULT_REVIEW_SCHEME
    timeout_s = max(0.05, float(busy_timeout_ms) / 1000.0)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(
            f"{p.resolve().as_uri()}?mode=ro",
            uri=True,
            timeout=timeout_s,
        )
        conn.execute(f"PRAGMA busy_timeout={int(max(0, busy_timeout_ms))};")
        return _read_plan_gate_scheme_from_conn(conn)
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return PLAN_GATE_DEFAULT_REVIEW_SCHEME
        raise
    finally:
        if conn is not None:
            conn.close()


def read_plan_gate_settings_readonly(
    db_path: Path | str,
    busy_timeout_ms: int = 800,
) -> tuple[bool, str | None]:
    """Strictly read-only read of DB-backed plan-gate flags.

    Returns ``(False, None)`` when the database file or ``runtime_flags`` table does not exist.
    """
    p = Path(db_path)
    if not p.is_file():
        return False, None
    timeout_s = max(0.05, float(busy_timeout_ms) / 1000.0)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(
            f"{p.resolve().as_uri()}?mode=ro",
            uri=True,
            timeout=timeout_s,
        )
        conn.execute(f"PRAGMA busy_timeout={int(max(0, busy_timeout_ms))};")
        return _read_plan_gate_settings_from_conn(conn)
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "no such table" in msg:
            return False, None
        if "unable to open" in msg and not p.is_file():
            return False, None
        raise
    finally:
        if conn is not None:
            conn.close()


def query_latest_plan_review_for_plan(
    conn: sqlite3.Connection,
    plan_repo_root: str,
    plan_rel_path: str,
    plan_part: int,
) -> dict[str, Any] | None:
    """Return the latest review round for ``(plan_repo_root, plan_rel_path, plan_part)`` by actual turns.

    First fetches the newest ``plan_reviews`` row (``latest_pr``, ordered by ``id DESC``), skipping
    ``part1_not_passed`` rows: that submission was returned before any model ran, so it says nothing
    about Part 2 and must not hide the review before it.
    Then checks whether ANY task previously bound to that ``(plan_repo_root, plan_rel_path, plan_part)``
    has a newer ``turns`` row (``turn_id > max_bound_turn_id``) with no corresponding ``plan_reviews``
    row and ``turns.created_at >= latest_pr.created_at`` (e.g. queued, cancelled before run, failed,
    or running). If such a turn exists, that turn is the latest round and is NOT converged.
    """
    part = int(plan_part)
    latest_pr_row = conn.execute(
        "SELECT * FROM plan_reviews "
        "WHERE plan_repo_root=? AND plan_rel_path=? AND plan_part=? AND status<>'part1_not_passed' "
        "ORDER BY id DESC LIMIT 1",
        (plan_repo_root, plan_rel_path, part),
    ).fetchone()
    if latest_pr_row is None:
        return None

    latest_pr = dict(latest_pr_row)
    latest_created_at = float(latest_pr["created_at"])

    unbound = conn.execute(
        "SELECT "
        "  t.task_id AS review_task_id, "
        "  t.turn_id AS review_turn_id, "
        "  t.status AS turn_status, "
        "  t.error_code AS turn_error_code, "
        "  t.created_at AS turn_created_at, "
        "  t.ended_at AS turn_ended_at, "
        "  b.submitted_path AS submitted_path, "
        "  b.submitted_body_sha256 AS submitted_body_sha256, "
        "  b.submitted_has_marker AS submitted_has_marker "
        "FROM turns t "
        "INNER JOIN ("
        "  SELECT "
        "    p.review_task_id, "
        "    MAX(p.review_turn_id) AS max_bound_turn_id, "
        "    ("
        "      SELECT p2.submitted_path FROM plan_reviews p2 "
        "      WHERE p2.review_task_id = p.review_task_id "
        "        AND p2.plan_repo_root = ? AND p2.plan_rel_path = ? AND p2.plan_part = ? "
        "      ORDER BY p2.id DESC LIMIT 1"
        "    ) AS submitted_path, "
        "    ("
        "      SELECT p2.submitted_body_sha256 FROM plan_reviews p2 "
        "      WHERE p2.review_task_id = p.review_task_id "
        "        AND p2.plan_repo_root = ? AND p2.plan_rel_path = ? AND p2.plan_part = ? "
        "      ORDER BY p2.id DESC LIMIT 1"
        "    ) AS submitted_body_sha256, "
        "    ("
        "      SELECT p2.submitted_has_marker FROM plan_reviews p2 "
        "      WHERE p2.review_task_id = p.review_task_id "
        "        AND p2.plan_repo_root = ? AND p2.plan_rel_path = ? AND p2.plan_part = ? "
        "      ORDER BY p2.id DESC LIMIT 1"
        "    ) AS submitted_has_marker "
        "  FROM plan_reviews p "
        "  WHERE p.plan_repo_root = ? AND p.plan_rel_path = ? AND p.plan_part = ? "
        "  GROUP BY p.review_task_id"
        ") b ON t.task_id = b.review_task_id "
        "WHERE t.turn_id > b.max_bound_turn_id "
        "  AND t.created_at >= ? "
        "  AND NOT EXISTS ("
        "    SELECT 1 FROM plan_reviews pr_any "
        "    WHERE pr_any.review_task_id = t.task_id AND pr_any.review_turn_id = t.turn_id"
        "  ) "
        "ORDER BY t.created_at DESC, t.turn_id DESC "
        "LIMIT 1",
        (
            plan_repo_root,
            plan_rel_path,
            part,
            plan_repo_root,
            plan_rel_path,
            part,
            plan_repo_root,
            plan_rel_path,
            part,
            plan_repo_root,
            plan_rel_path,
            part,
            latest_created_at,
        ),
    ).fetchone()
    if unbound is None:
        return latest_pr

    t_status = str(unbound["turn_status"] or "unknown")
    t_err = unbound["turn_error_code"]
    err_suffix = f" ({t_err})" if t_err else ""
    return {
        "id": None,
        "review_task_id": str(unbound["review_task_id"]),
        "review_turn_id": int(unbound["review_turn_id"]),
        "plan_repo_root": plan_repo_root,
        "plan_rel_path": plan_rel_path,
        "plan_part": part,
        "submitted_path": unbound["submitted_path"],
        "submitted_body_sha256": unbound["submitted_body_sha256"],
        "submitted_has_marker": unbound["submitted_has_marker"],
        "completed_body_sha256": None,
        "completed_has_marker": None,
        "review_mode": None,
        "single_lane_reason": None,
        "status": t_status,
        "converged": 0,
        "reason": f"follow-up turn {int(unbound['review_turn_id'])} has status={t_status}{err_suffix} without converged plan review",
        "lanes_json": None,
        "created_at": unbound["turn_created_at"],
        "completed_at": unbound["turn_ended_at"],
    }

# Usage analytics tables (plan §2.2). Executed AFTER the additive ALTER migration block because
# idx_tasks_origin depends on the tasks.origin column. Only numeric aggregates / IDs, never bodies.
EXTRA_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS main_chat_usage_hourly (
    hour_bucket INTEGER NOT NULL,
    source TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    model TEXT NOT NULL,
    origin TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    events INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour_bucket, source, scope_key, model, origin)
);

CREATE TABLE IF NOT EXISTS main_chat_scan_state (
    source TEXT PRIMARY KEY,
    cursor TEXT,
    last_scan_at REAL,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS main_chat_seen_ids (
    source TEXT NOT NULL,
    dedup_id TEXT NOT NULL,
    seen_at REAL NOT NULL,
    PRIMARY KEY (source, dedup_id)
);

CREATE TABLE IF NOT EXISTS benchmark_runs (
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_id TEXT,
    worker_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    driver TEXT NOT NULL,
    model_id TEXT NOT NULL,
    effort TEXT,
    cli_version TEXT,
    prompt_sha256 TEXT NOT NULL,
    question_id TEXT NOT NULL,
    peak_offpeak TEXT,
    started_at REAL NOT NULL,
    ended_at REAL,
    status TEXT NOT NULL,
    checks_json TEXT,
    PRIMARY KEY (run_id, task_id)
);
CREATE INDEX IF NOT EXISTS idx_benchmark_prompt
    ON benchmark_runs(prompt_sha256, question_id, started_at);
CREATE INDEX IF NOT EXISTS idx_tasks_origin ON tasks(origin) WHERE origin IS NOT NULL;
"""


def _local_window_only_source() -> str:
    """``QuotaSnapshot.source`` sentinel of drivers without a cloud quota API.

    Lazy import: ``agent_broker.adapters.*`` imports this module (via ``proc``), so the constant
    cannot be imported at module top level without a cycle.
    """
    from agent_broker.adapters.anthropic_compat import LOCAL_WINDOW_ONLY_SOURCE

    return LOCAL_WINDOW_ONLY_SOURCE


def _balance_api_source() -> str:
    from agent_broker.adapters.anthropic_compat import BALANCE_API_SOURCE

    return BALANCE_API_SOURCE


# 计划 4.3 / 4.10：旧库升级时 plan_objections 补齐的全部列（合并 T12 / T13 / T14，每列只加一次，
# 和上面 SCHEMA_SQL 一一对应）。列名和取值以 T14 接合表为准，T13 多出来的列一并保留。
PLAN_OBJECTION_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("counted_side", "TEXT"),  # 规则没管到或没写清时这次按哪边算：作者 / 审核
    ("rule_change", "TEXT"),  # 规则库改动：新号 / 保持原号改写法
    ("rule_effective_from", "TEXT"),  # 规则改动从哪一轮送审起管
    ("decision_binding", "TEXT"),  # 结论绑定方式：text / meaning
    ("plan_part", "INTEGER"),  # 审的是第几部分：现在只记 1（第 2 部分没有异议这一步）
    ("recheck_kind", "TEXT"),  # 复核用哪种模板：violation / logic
    ("recheck_state", "TEXT"),  # 复核有没有跑成：跑成 / 没跑成 / 排不出复核模型
    ("recheck_task_id", "TEXT"),
    ("recheck_family", "TEXT"),
    ("recheck_reason", "TEXT"),
    ("recheck_error", "TEXT"),
    ("rule_gap_flag", "INTEGER NOT NULL DEFAULT 0"),  # 复核模型标的「像规则缺口」
    ("rule_change_text", "TEXT"),  # 规则改动说明原文
    ("reported_at", "REAL"),  # 不再写（以前记第 2 部分异议汇报的时间），列留着不删
    ("notice_id", "INTEGER"),  # 交使用者那一次询问（plan_notices 的行）
    ("asked_at", "REAL"),
    ("author_plain", "TEXT"),  # 作者那一句大白话
    ("user_quote_id", "INTEGER"),
    ("decision_quote", "TEXT"),
)
# 保留旧常量名，避免现有引用断掉。
PLAN_OBJECTION_T13_COLUMNS = PLAN_OBJECTION_EXTRA_COLUMNS


class BrokerDBError(RuntimeError):
    def __init__(self, code: ErrorCode, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ClaimResult:
    claimed: bool
    attempt_id: str | None
    decision: RouteDecision
    config_generation: int
    error_code: ErrorCode | None = None
    error_detail: str = ""


class BrokerDB:
    """Thin, transaction-safe SQLite WAL state machine."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,  # explicit BEGIN IMMEDIATE control
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _ensure_wal_mode(self, conn: sqlite3.Connection, *, max_retries: int = 12) -> None:
        for attempt in range(max_retries + 1):
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            if row is not None and str(row[0]).lower() == "wal":
                return
            try:
                res = conn.execute("PRAGMA journal_mode=WAL;").fetchone()
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", None)
                if code is not None:
                    retryable = (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                else:
                    msg = str(exc).lower()
                    retryable = "locked" in msg or "busy" in msg
                if retryable and attempt < max_retries:
                    time.sleep(min(0.01 * (attempt + 1), 0.08) * random.uniform(0.5, 1.5))
                    continue
                raise
            mode = str(res[0]).lower() if res is not None else ""
            if mode == "wal":
                return
            raise sqlite3.OperationalError(f"failed to enable WAL journal_mode: got {mode!r}")

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            self._ensure_wal_mode(conn)
            conn.executescript(SCHEMA_SQL)
            with self._immediate_on(conn):
                task_cols = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
                if "title" not in task_cols:
                    conn.execute("ALTER TABLE tasks ADD COLUMN title TEXT")
                if "caller" not in task_cols:
                    conn.execute("ALTER TABLE tasks ADD COLUMN caller TEXT")
                if "step" not in task_cols:
                    conn.execute("ALTER TABLE tasks ADD COLUMN step TEXT")
                if "requested_worker" not in task_cols:
                    conn.execute("ALTER TABLE tasks ADD COLUMN requested_worker TEXT")
                if "parent_task_id" not in task_cols:
                    conn.execute("ALTER TABLE tasks ADD COLUMN parent_task_id TEXT")
                if "plan_stage" not in task_cols:
                    conn.execute("ALTER TABLE tasks ADD COLUMN plan_stage TEXT")
                if "review_lane" not in task_cols:
                    conn.execute("ALTER TABLE tasks ADD COLUMN review_lane TEXT")
                att_cols = {row["name"] for row in conn.execute("PRAGMA table_info(attempts)").fetchall()}
                if "effort" not in att_cols:
                    conn.execute("ALTER TABLE attempts ADD COLUMN effort TEXT")
                for tok_col in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens"):
                    if tok_col not in att_cols:
                        conn.execute(f"ALTER TABLE attempts ADD COLUMN {tok_col} INTEGER")
                # Usage analytics (plan §2.2): additive token provenance + benchmark origin marker.
                for col in ("token_status", "token_source"):
                    if col not in att_cols:
                        conn.execute(f"ALTER TABLE attempts ADD COLUMN {col} TEXT")
                if "origin" not in task_cols:
                    conn.execute("ALTER TABLE tasks ADD COLUMN origin TEXT")
                pr_cols = {row["name"] for row in conn.execute("PRAGMA table_info(plan_reviews)").fetchall()}
                for pr_col, pr_type in (
                    ("completed_body_sha256", "TEXT"),
                    ("completed_has_marker", "INTEGER"),
                    ("review_mode", "TEXT"),
                    ("single_lane_reason", "TEXT"),
                    ("status", "TEXT NOT NULL DEFAULT 'pending'"),
                    ("converged", "INTEGER NOT NULL DEFAULT 0"),
                    ("reason", "TEXT"),
                    ("lanes_json", "TEXT"),
                    ("completed_at", "REAL"),
                    # T8: the new (three-lane) review writes its own columns; all additive.
                    ("scheme", "TEXT"),
                    ("part1_sha256", "TEXT"),
                    ("body_norm_sha256", "TEXT"),
                    ("plan_copy_path", "TEXT"),
                    ("rules_commit", "TEXT"),
                    ("table_sha256", "TEXT"),
                    ("round_no", "INTEGER"),
                    ("counts_round", "INTEGER"),
                    ("plan_scale", "TEXT"),
                    ("user_notice", "TEXT"),
                ):
                    if pr_col not in pr_cols:
                        conn.execute(f"ALTER TABLE plan_reviews ADD COLUMN {pr_col} {pr_type}")
                # T8 + T12 + T13 + T14：plan_objections 全部升级列合在一处，每列只加一次。
                obj_cols = {row["name"] for row in conn.execute("PRAGMA table_info(plan_objections)").fetchall()}
                if "status" not in obj_cols:
                    conn.execute(
                        "ALTER TABLE plan_objections ADD COLUMN status TEXT NOT NULL DEFAULT '待核对'"
                    )
                    obj_cols.add("status")
                for obj_col, obj_type in PLAN_OBJECTION_EXTRA_COLUMNS:
                    if obj_col not in obj_cols:
                        conn.execute(f"ALTER TABLE plan_objections ADD COLUMN {obj_col} {obj_type}")
                        obj_cols.add(obj_col)
                # T14: a user quote records how it binds (rule text fingerprint or the rule's
                # meaning) and where it came from. All additive.
                uq_cols = {row["name"] for row in conn.execute("PRAGMA table_info(user_quotes)").fetchall()}
                for uq_col, uq_type in (
                    ("binding", "TEXT NOT NULL DEFAULT 'text'"),
                    ("rule_body_hash", "TEXT"),
                    ("source", "TEXT"),
                ):
                    if uq_col not in uq_cols:
                        conn.execute(f"ALTER TABLE user_quotes ADD COLUMN {uq_col} {uq_type}")
                pf_cols = {row["name"] for row in conn.execute("PRAGMA table_info(plan_findings)").fetchall()}
                for pf_col, pf_type in (
                    ("detail_json", "TEXT"),
                    ("binding", "TEXT"),
                    ("rule_body_hash", "TEXT"),
                    ("needs_reconfirm", "INTEGER NOT NULL DEFAULT 0"),
                ):
                    if pf_col not in pf_cols:
                        conn.execute(f"ALTER TABLE plan_findings ADD COLUMN {pf_col} {pf_type}")
                # T16: which paper the failed-start counter of an exam belongs to.
                due_cols = {row["name"] for row in conn.execute("PRAGMA table_info(plan_exam_due)").fetchall()}
                if "failed_paper" not in due_cols:
                    conn.execute("ALTER TABLE plan_exam_due ADD COLUMN failed_paper TEXT")
                aj_cols = {row["name"] for row in conn.execute("PRAGMA table_info(apply_journals)").fetchall()}
                for aj_col, aj_type in (
                    ("apply_category", "TEXT"),
                    ("plan_paths_json", "TEXT"),
                    ("plan_body_edits_json", "TEXT"),
                ):
                    if aj_col not in aj_cols:
                        conn.execute(f"ALTER TABLE apply_journals ADD COLUMN {aj_col} {aj_type}")
                qs_cols = {row["name"] for row in conn.execute("PRAGMA table_info(quota_snapshots)").fetchall()}
                if "balance_json" not in qs_cols:
                    conn.execute("ALTER TABLE quota_snapshots ADD COLUMN balance_json TEXT")
                conn.execute("INSERT OR IGNORE INTO sequences(name, val) VALUES ('quota_seq', 0)")
                conn.execute("INSERT OR IGNORE INTO sequences(name, val) VALUES ('review_seq', 0)")
            # After the ALTER block: idx_tasks_origin depends on tasks.origin existing.
            conn.executescript(EXTRA_SCHEMA_SQL)
        finally:
            conn.close()

    @contextmanager
    def _immediate_on(self, conn: sqlite3.Connection, max_retries: int = 8) -> Iterator[sqlite3.Connection]:
        attempt = 0
        while True:
            try:
                conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower() and attempt < max_retries:
                    attempt += 1
                    time.sleep(0.02 * attempt)
                    continue
                raise
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    @contextmanager
    def immediate(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            with self._immediate_on(conn) as tx:
                yield tx
        finally:
            conn.close()

    @contextmanager
    def readonly(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _next_seq(self, conn: sqlite3.Connection, name: str) -> int:
        conn.execute("INSERT OR IGNORE INTO sequences(name, val) VALUES (?, 0)", (name,))
        conn.execute("UPDATE sequences SET val = val + 1 WHERE name = ?", (name,))
        row = conn.execute("SELECT val FROM sequences WHERE name = ?", (name,)).fetchone()
        return int(row["val"])

    def _settle_pending_review(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        turn_id: int,
        verdict: ReviewVerdict,
        now: float,
    ) -> int | None:
        row = conn.execute(
            "SELECT verdict FROM reviews WHERE review_task_id=? AND review_turn_id=?",
            (task_id, turn_id),
        ).fetchone()
        if row is None or row["verdict"] != ReviewVerdict.PENDING.value:
            return None
        rseq = self._next_seq(conn, "review_seq")
        conn.execute(
            "UPDATE reviews SET verdict=?, review_seq=?, completed_at=? "
            "WHERE review_task_id=? AND review_turn_id=? AND verdict='pending'",
            (verdict.value, rseq, now, task_id, turn_id),
        )
        return rseq

    def _settle_pending_plan_review(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        turn_id: int,
        *,
        now: float,
        settlement: PlanReviewSettlement | None = None,
        status: str | None = None,
        reason: str | None = None,
    ) -> bool:
        if settlement is not None:
            cur = conn.execute(
                "UPDATE plan_reviews SET "
                "completed_body_sha256=?, completed_has_marker=?, "
                "review_mode=?, single_lane_reason=?, "
                "status=?, converged=?, reason=?, lanes_json=?, completed_at=? "
                "WHERE review_task_id=? AND review_turn_id=? AND status='pending'",
                (
                    settlement.completed_body_sha256,
                    (1 if settlement.completed_has_marker else 0)
                    if settlement.completed_has_marker is not None
                    else None,
                    settlement.review_mode,
                    settlement.single_lane_reason,
                    settlement.status,
                    1 if settlement.converged else 0,
                    settlement.reason,
                    settlement.lanes_json,
                    now,
                    task_id,
                    turn_id,
                ),
            )
            return cur.rowcount == 1
        final_status = status or "failed"
        cur = conn.execute(
            "UPDATE plan_reviews SET status=?, converged=0, reason=?, completed_at=? "
            "WHERE review_task_id=? AND review_turn_id=? AND status='pending'",
            (final_status, reason, now, task_id, turn_id),
        )
        return cur.rowcount == 1

    # --- Config generation publishing (§4.5.3) ---

    def publish_config_from_file(
        self,
        config_path: Path,
        lock_path: Path,
        *,
        driver_buckets: dict[str, frozenset[str]] | None = None,
    ) -> tuple[BrokerConfig, str | None]:
        """Acquire config_publish_lock, re-read disk file, validate, and publish atomically.

        Returns (effective_config, warning_if_rejected_and_kept_previous).
        Raises ConfigValidationError if no previous valid config exists and file is invalid.
        """
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                raw_yaml = config_path.read_text(encoding="utf-8")
                try:
                    parsed = parse_and_validate_config(raw_yaml, driver_buckets=driver_buckets)
                except ConfigValidationError as exc:
                    prev = self.get_published_config(driver_buckets=driver_buckets)
                    if prev is not None:
                        return prev, f"Rejected invalid config update (kept generation {prev.config_generation}): {exc}"
                    raise

                now = time.time()
                with self.immediate() as conn:
                    row = conn.execute(
                        "SELECT config_generation, config_hash FROM config_meta WHERE id=1"
                    ).fetchone()
                    if row is None:
                        gen = 1
                        conn.execute(
                            "INSERT INTO config_meta(id, config_generation, config_hash, raw_yaml, updated_at) "
                            "VALUES (1, ?, ?, ?, ?)",
                            (gen, parsed.config_hash, raw_yaml, now),
                        )
                    elif row["config_hash"] != parsed.config_hash:
                        gen = int(row["config_generation"]) + 1
                        conn.execute(
                            "UPDATE config_meta SET config_generation=?, config_hash=?, raw_yaml=?, updated_at=? WHERE id=1",
                            (gen, parsed.config_hash, raw_yaml, now),
                        )
                    else:
                        gen = int(row["config_generation"])

                return parse_and_validate_config(
                    raw_yaml, driver_buckets=driver_buckets, config_generation=gen
                ), None
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def publish_config_text(
        self,
        raw_yaml: str,
        *,
        driver_buckets: dict[str, frozenset[str]] | None = None,
    ) -> BrokerConfig:
        """Direct publish helper (mainly for tests)."""
        parsed = parse_and_validate_config(raw_yaml, driver_buckets=driver_buckets)
        now = time.time()
        with self.immediate() as conn:
            row = conn.execute("SELECT config_generation, config_hash FROM config_meta WHERE id=1").fetchone()
            if row is None:
                gen = 1
                conn.execute(
                    "INSERT INTO config_meta(id, config_generation, config_hash, raw_yaml, updated_at) "
                    "VALUES (1, ?, ?, ?, ?)",
                    (gen, parsed.config_hash, raw_yaml, now),
                )
            elif row["config_hash"] != parsed.config_hash:
                gen = int(row["config_generation"]) + 1
                conn.execute(
                    "UPDATE config_meta SET config_generation=?, config_hash=?, raw_yaml=?, updated_at=? WHERE id=1",
                    (gen, parsed.config_hash, raw_yaml, now),
                )
            else:
                gen = int(row["config_generation"])
        return parse_and_validate_config(raw_yaml, driver_buckets=driver_buckets, config_generation=gen)

    def get_published_config(
        self, *, driver_buckets: dict[str, frozenset[str]] | None = None
    ) -> BrokerConfig | None:
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT config_generation, raw_yaml FROM config_meta WHERE id=1"
            ).fetchone()
        if row is None:
            return None
        return parse_and_validate_config(
            row["raw_yaml"],
            driver_buckets=driver_buckets,
            config_generation=int(row["config_generation"]),
        )

    # --- Account identities & Quota snapshots ---

    def upsert_account_identity(
        self,
        account_id: str,
        driver: str,
        account_subject: str | None,
        cred_fingerprint: str | None,
        config_generation: int,
        *,
        auth_error: ErrorCode | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        shash = compute_subject_hash(account_subject) if account_subject else None
        with self.immediate() as conn:
            conn.execute(
                "INSERT INTO account_identities("
                "account_id, driver, account_subject, subject_hash, cred_fingerprint, auth_error, config_generation, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(account_id) DO UPDATE SET "
                "driver=excluded.driver, account_subject=excluded.account_subject, "
                "subject_hash=excluded.subject_hash, cred_fingerprint=excluded.cred_fingerprint, "
                "auth_error=excluded.auth_error, config_generation=excluded.config_generation, updated_at=excluded.updated_at",
                (
                    account_id,
                    driver,
                    account_subject,
                    shash,
                    cred_fingerprint,
                    auth_error.value if auth_error else None,
                    config_generation,
                    ts,
                ),
            )

    def acquire_probe_lease(
        self,
        account_id: str,
        lease_seconds: float,
        *,
        now: float | None = None,
    ) -> int | None:
        """Atomically acquire cross-process probe lease and allocate monotonic probe_seq.

        Returns probe_seq if acquired, None if another process holds an active lease or backoff is active.
        """
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            row = conn.execute(
                "SELECT lease_until, backoff_until FROM probe_leases WHERE account_id=?",
                (account_id,),
            ).fetchone()
            if row is not None and (ts < float(row["lease_until"]) or ts < float(row["backoff_until"])):
                return None
            pseq = self._next_seq(conn, "quota_seq")
            conn.execute(
                "INSERT INTO probe_leases(account_id, lease_until, probe_seq, error_count, backoff_until, last_error) "
                "VALUES (?, ?, ?, 0, 0.0, NULL) "
                "ON CONFLICT(account_id) DO UPDATE SET lease_until=excluded.lease_until, probe_seq=excluded.probe_seq",
                (account_id, ts + lease_seconds, pseq),
            )
            return pseq

    def release_probe_lease_error(
        self,
        account_id: str,
        error_detail: str,
        backoff_base_seconds: float,
        *,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            row = conn.execute(
                "SELECT error_count FROM probe_leases WHERE account_id=?", (account_id,)
            ).fetchone()
            ec = int(row["error_count"]) + 1 if row else 1
            backoff = min(backoff_base_seconds * (2 ** min(ec - 1, 4)), 600.0)
            conn.execute(
                "UPDATE probe_leases SET lease_until=?, error_count=?, backoff_until=?, last_error=? "
                "WHERE account_id=?",
                (ts, ec, ts + backoff, error_detail[:500], account_id),
            )

    def commit_probe_snapshot(
        self,
        config: BrokerConfig,
        account_id: str,
        account_subject: str,
        cred_fingerprint: str | None,
        probe_seq: int,
        probe_started_at: float,
        snapshots: list[QuotaSnapshot],
        *,
        now: float | None = None,
    ) -> list[str]:
        """Monotonically commit probe snapshots, dropping late/stale or superseded generation results.

        Returns list of quota_scope_ids actually updated.
        """
        ts = time.time() if now is None else now
        updated: list[str] = []
        # Resolved before the write tx opens (the adapters package imports this module, so lazily).
        local_window_only_source = _local_window_only_source()
        balance_api_source = _balance_api_source()
        with self.immediate() as conn:
            # Verify config_generation still active and account still enabled
            cm = conn.execute("SELECT config_generation FROM config_meta WHERE id=1").fetchone()
            if cm is not None and int(cm["config_generation"]) != config.config_generation:
                return []
            acct = config.accounts.get(account_id)
            if acct is None or not acct.enabled:
                return []

            shash = compute_subject_hash(account_subject)
            conn.execute(
                "INSERT INTO account_identities("
                "account_id, driver, account_subject, subject_hash, cred_fingerprint, auth_error, config_generation, updated_at"
                ") VALUES (?, ?, ?, ?, ?, NULL, ?, ?) "
                "ON CONFLICT(account_id) DO UPDATE SET "
                "driver=excluded.driver, account_subject=excluded.account_subject, "
                "subject_hash=excluded.subject_hash, cred_fingerprint=excluded.cred_fingerprint, "
                "auth_error=NULL, config_generation=excluded.config_generation, updated_at=excluded.updated_at",
                (account_id, acct.driver, account_subject, shash, cred_fingerprint, config.config_generation, ts),
            )

            fable_used_7d: float | None = None
            if acct.driver == "claude":
                for s in snapshots:
                    if s.bucket == "fable":
                        w7f = s.windows.get("7d")
                        if w7f is not None and (w7f.resets_at is None or w7f.resets_at > ts):
                            fable_used_7d = max(0.0, min(100.0, float(w7f.used_pct)))
                            break

            for snap in snapshots:
                scope_id = make_quota_scope_id(acct.driver, shash, snap.bucket)
                # Monotonic check against invalidated_seq and last_applied_seq
                cd = conn.execute(
                    "SELECT invalidated_seq FROM cooldowns WHERE quota_scope_id=?", (scope_id,)
                ).fetchone()
                if cd is not None and probe_seq <= int(cd["invalidated_seq"]):
                    continue
                ex = conn.execute(
                    "SELECT last_applied_seq FROM quota_snapshots WHERE quota_scope_id=?", (scope_id,)
                ).fetchone()
                if ex is not None and probe_seq <= int(ex["last_applied_seq"]):
                    continue

                wjson = json.dumps(
                    {
                        k: {
                            "window": v.window,
                            "used_pct": v.used_pct,
                            "resets_at": v.resets_at,
                            "required": v.required,
                        }
                        for k, v in snap.windows.items()
                    }
                )
                bjson = (
                    json.dumps({"amount": snap.balance_amount, "currency": snap.balance_currency or "CNY"})
                    if snap.balance_amount is not None
                    else None
                )
                conn.execute(
                    "INSERT INTO quota_snapshots("
                    "quota_scope_id, driver, bucket, windows_json, ordinary_usage_allowed, "
                    "last_applied_seq, probe_started_at, observed_at, source, last_error, balance_json"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?) "
                    "ON CONFLICT(quota_scope_id) DO UPDATE SET "
                    "windows_json=excluded.windows_json, ordinary_usage_allowed=excluded.ordinary_usage_allowed, "
                    "last_applied_seq=excluded.last_applied_seq, probe_started_at=excluded.probe_started_at, "
                    "observed_at=excluded.observed_at, source=excluded.source, last_error=NULL, "
                    "balance_json=excluded.balance_json",
                    (
                        scope_id,
                        acct.driver,
                        snap.bucket,
                        wjson,
                        1 if snap.ordinary_usage_allowed else 0,
                        probe_seq,
                        probe_started_at,
                        snap.observed_at or ts,
                        snap.source,
                        bjson,
                    ),
                )
                updated.append(scope_id)
                if snap.windows:
                    # Only real window readings are history-worthy: a window-less sentinel (e.g.
                    # source="local_window_only") must never insert all-NULL garbage rows.
                    self._maybe_record_quota_history(
                        conn,
                        scope_id=scope_id,
                        driver=acct.driver,
                        bucket=snap.bucket,
                        observed_at=snap.observed_at or ts,
                        windows=snap.windows,
                    )

                # Update sticky hard-block state based on fresh cloud reading
                b5 = config.quota_defaults.block_above_5h_pct
                b7 = config.quota_defaults.block_above_7d_pct
                ov = acct.quota_overrides.get(snap.bucket)
                if ov:
                    if ov.block_above_5h_pct is not None:
                        b5 = ov.block_above_5h_pct
                    if ov.block_above_7d_pct is not None:
                        b7 = ov.block_above_7d_pct
                exceeded = not snap.ordinary_usage_allowed
                earliest_reset: float | None = None
                reserve_policy = resolve_dynamic_reserve_policy(acct, snap.bucket)
                companion_fable = fable_used_7d if (acct.driver == "claude" and snap.bucket == "default") else None
                for wname, wu in snap.windows.items():
                    th = effective_window_threshold(
                        b5, b7, reserve_policy, wname, wu, ts, fable_used_pct=companion_fable
                    )
                    if wu.used_pct >= th:
                        exceeded = True
                        if wu.resets_at is not None:
                            earliest_reset = (
                                wu.resets_at
                                if earliest_reset is None
                                else min(earliest_reset, wu.resets_at)
                            )
                if exceeded:
                    conn.execute(
                        "INSERT INTO sticky_blocks(quota_scope_id, blocked_seq, blocked_at, resets_at) "
                        "VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(quota_scope_id) DO UPDATE SET "
                        "blocked_seq=excluded.blocked_seq, blocked_at=excluded.blocked_at, resets_at=excluded.resets_at",
                        (scope_id, probe_seq, ts, earliest_reset),
                    )
                else:
                    # Only clear sticky block if fresh snapshot is strictly newer than blocked_seq.
                    # Fail-closed: a reading WITHOUT windows proves nothing for a cloud-quota driver, so
                    # only a real window reading may clear its sticky block. The single exception is the
                    # `local_window_only` sentinel (ordinary usage allowed; spend is capped by the local
                    # rolling window): once a 429 cooldown has been served and a newer probe succeeds it
                    # clears the stale sticky block, so an account can never deadlock permanently.
                    if not exceeded and (
                        bool(snap.windows) or snap.source in (local_window_only_source, balance_api_source)
                    ):
                        conn.execute(
                            "DELETE FROM sticky_blocks WHERE quota_scope_id=? AND blocked_seq < ?",
                            (scope_id, probe_seq),
                        )

            conn.execute(
                "UPDATE probe_leases SET lease_until=?, error_count=0, backoff_until=0.0, last_error=NULL "
                "WHERE account_id=?",
                (ts, account_id),
            )
        return updated

    @staticmethod
    def _maybe_record_quota_history(
        conn: sqlite3.Connection,
        *,
        scope_id: str,
        driver: str,
        bucket: str,
        observed_at: float,
        windows: dict[str, WindowUsage],
        heartbeat_seconds: float = 3600.0,
    ) -> bool:
        """Append a row to ``quota_history`` when quota % / reset shifts or hourly heartbeat elapses."""
        w5 = windows.get("5h")
        w7 = windows.get("7d")
        u5 = float(w5.used_pct) if w5 is not None else None
        r5 = float(w5.resets_at) if (w5 is not None and w5.resets_at is not None) else None
        u7 = float(w7.used_pct) if w7 is not None else None
        r7 = float(w7.resets_at) if (w7 is not None and w7.resets_at is not None) else None

        last = conn.execute(
            "SELECT observed_at, used_5h, resets_5h, used_7d, resets_7d "
            "FROM quota_history WHERE quota_scope_id=? ORDER BY id DESC LIMIT 1",
            (scope_id,),
        ).fetchone()

        def _pct_changed(a: float | None, b: float | None) -> bool:
            if a is None or b is None:
                return a is not b
            return abs(a - b) >= 0.05

        def _reset_changed(a: float | None, b: float | None) -> bool:
            if a is None or b is None:
                return a is not b
            return abs(a - b) >= 300.0

        should_insert = (
            last is None
            or _pct_changed(u7, last["used_7d"])
            or _pct_changed(u5, last["used_5h"])
            or _reset_changed(r7, last["resets_7d"])
            or (observed_at - float(last["observed_at"])) >= heartbeat_seconds
        )
        if not should_insert:
            return False
        conn.execute(
            "INSERT INTO quota_history("
            "observed_at, quota_scope_id, driver, bucket, used_5h, resets_5h, used_7d, resets_7d"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (observed_at, scope_id, driver, bucket, u5, r5, u7, r7),
        )
        return True

    # --- Task & Turn State Machine (§3.2) ---

    def create_task(
        self,
        *,
        role: str,
        mode: str,
        prompt: str,
        repo_root: str,
        workdir: str,
        target_branch: str,
        base_oid: str,
        task_id: str | None = None,
        source_task_id: str | None = None,
        source_turn_id: int | None = None,
        source_patch_sha256: str | None = None,
        title: str | None = None,
        caller: str | None = None,
        step: str | None = None,
        requested_worker: str | None = None,
        parent_task_id: str | None = None,
        plan_stage: str | None = None,
        plan_review: PlanReviewBinding | None = None,
        origin: str | None = None,
        now: float | None = None,
    ) -> tuple[str, int]:
        ts = time.time() if now is None else now
        tid = task_id or f"t-{uuid.uuid4().hex[:10]}"
        origin_val = origin.strip() or None if isinstance(origin, str) else None
        title_val = title.strip() or None if isinstance(title, str) else None
        caller_val = caller.strip() or None if isinstance(caller, str) else None
        step_val = step.strip() or None if isinstance(step, str) else None
        req_worker_val = requested_worker.strip() or None if isinstance(requested_worker, str) else None
        parent_val = parent_task_id.strip() or None if isinstance(parent_task_id, str) else None
        plan_stage_val = plan_stage.strip() or None if isinstance(plan_stage, str) else None
        with self.immediate() as conn:
            conn.execute(
                "INSERT INTO tasks("
                "task_id, role, mode, repo_root, workdir, target_branch, base_oid, "
                "latest_turn_id, apply_status, source_task_id, source_turn_id, source_patch_sha256, "
                "title, caller, step, requested_worker, parent_task_id, plan_stage, origin, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'none', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    tid,
                    role,
                    mode,
                    repo_root,
                    workdir,
                    target_branch,
                    base_oid,
                    source_task_id,
                    source_turn_id,
                    source_patch_sha256,
                    title_val,
                    caller_val,
                    step_val,
                    req_worker_val,
                    parent_val,
                    plan_stage_val,
                    origin_val,
                    ts,
                    ts,
                ),
            )
            conn.execute(
                "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES (?, 1, ?, 'queued', ?)",
                (tid, prompt, ts),
            )
            # Persist pending review immediately on patch-bound review task creation (§4.2).
            # Child fanout sub-tasks (parent_task_id IS NOT NULL) NEVER create rows in reviews.
            if (
                parent_val is None
                and role in ("review", "code_review", "plan_review")
                and source_task_id
                and source_turn_id is not None
                and source_patch_sha256
            ):
                conn.execute(
                    "INSERT INTO reviews("
                    "review_task_id, review_turn_id, source_task_id, source_turn_id, patch_sha256, verdict, review_seq"
                    ") VALUES (?, 1, ?, ?, ?, 'pending', NULL)",
                    (tid, source_task_id, source_turn_id, source_patch_sha256),
                )
            # Persist pending plan review row in the same transaction for top-level plan-bound reviews.
            # Child fanout sub-tasks (parent_task_id IS NOT NULL) NEVER create rows in plan_reviews.
            if parent_val is None and plan_review is not None:
                scheme = _plan_review_scheme(
                    conn, plan_review.plan_repo_root, plan_review.plan_rel_path, plan_review.plan_part
                )
                conn.execute(
                    "INSERT INTO plan_reviews("
                    "review_task_id, review_turn_id, plan_repo_root, plan_rel_path, plan_part, "
                    "submitted_path, submitted_body_sha256, submitted_has_marker, scheme, "
                    "part1_sha256, body_norm_sha256, status, converged, created_at"
                    ") VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?)",
                    (
                        tid,
                        plan_review.plan_repo_root,
                        plan_review.plan_rel_path,
                        int(plan_review.plan_part),
                        plan_review.submitted_path,
                        plan_review.body_sha256,
                        1 if plan_review.has_marker else 0,
                        scheme,
                        plan_review.part1_sha256,
                        plan_review.body_norm_sha256,
                        ts,
                    ),
                )
        return tid, 1

    def set_requested_worker(self, task_id: str, requested_worker: str, *, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        val = requested_worker.strip() or None
        with self.immediate() as conn:
            row = conn.execute("SELECT worker_id FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise BrokerDBError(ErrorCode.PERMISSION_ERROR, f"Unknown task_id {task_id}")
            if row["worker_id"] is not None:
                return
            conn.execute(
                "UPDATE tasks SET requested_worker=?, updated_at=? WHERE task_id=?",
                (val, ts, task_id),
            )

    def reply_task(
        self,
        task_id: str,
        expected_turn_id: int,
        prompt: str,
        *,
        now: float | None = None,
    ) -> int:
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None:
                raise BrokerDBError(ErrorCode.TASK_FAILED, f"Task {task_id} not found")
            if ApplyStatus(task["apply_status"]) in BLOCKED_TASK_APPLY_STATUSES:
                code = (
                    ErrorCode.APPLY_IN_PROGRESS
                    if task["apply_status"] == ApplyStatus.APPLYING.value
                    else ErrorCode.CONFLICT_MANUAL
                    if task["apply_status"] == ApplyStatus.CONFLICT_MANUAL.value
                    else ErrorCode.PERMISSION_ERROR
                )
                raise BrokerDBError(
                    code, f"Task {task_id} cannot accept reply in apply_status={task['apply_status']}"
                )
            if int(task["latest_turn_id"]) != expected_turn_id:
                raise BrokerDBError(
                    ErrorCode.PERMISSION_ERROR,
                    f"expected_turn_id={expected_turn_id} does not match latest_turn_id={task['latest_turn_id']}",
                )
            prev_turn = conn.execute(
                "SELECT status FROM turns WHERE task_id=? AND turn_id=?",
                (task_id, expected_turn_id),
            ).fetchone()
            if prev_turn is None or AttemptStatus(prev_turn["status"]) not in TERMINAL_ATTEMPT_STATUSES:
                raise BrokerDBError(
                    ErrorCode.PERMISSION_ERROR,
                    f"Turn {expected_turn_id} is not terminal (status={prev_turn['status'] if prev_turn else None})",
                )
            # Check no active attempt exists
            act = conn.execute(
                "SELECT attempt_id FROM attempts WHERE task_id=? AND status IN ('starting','running','cancelling')",
                (task_id,),
            ).fetchone()
            if act is not None:
                raise BrokerDBError(ErrorCode.PERMISSION_ERROR, f"Task {task_id} has active attempt {act['attempt_id']}")
            # Check no pending apply_journal exists
            aj = conn.execute(
                "SELECT status FROM apply_journals WHERE task_id=? AND status IN ('applying','conflict_manual')",
                (task_id,),
            ).fetchone()
            if aj is not None:
                raise BrokerDBError(ErrorCode.APPLY_IN_PROGRESS, f"Task {task_id} has unresolved apply_journal")

            next_turn = expected_turn_id + 1
            conn.execute(
                "UPDATE tasks SET latest_turn_id=?, updated_at=? WHERE task_id=? AND latest_turn_id=?",
                (next_turn, ts, task_id, expected_turn_id),
            )
            conn.execute(
                "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES (?, ?, ?, 'queued', ?)",
                (task_id, next_turn, prompt, ts),
            )
            if (
                task["role"] in ("review", "code_review", "plan_review")
                and task["source_task_id"]
                and task["source_turn_id"] is not None
                and task["source_patch_sha256"]
            ):
                conn.execute(
                    "INSERT INTO reviews("
                    "review_task_id, review_turn_id, source_task_id, source_turn_id, patch_sha256, verdict, review_seq"
                    ") VALUES (?, ?, ?, ?, ?, 'pending', NULL)",
                    (
                        task_id,
                        next_turn,
                        task["source_task_id"],
                        int(task["source_turn_id"]),
                        task["source_patch_sha256"],
                    ),
                )
            return next_turn

    def insert_plan_review_if_absent(
        self,
        *,
        task_id: str,
        turn_id: int,
        plan_repo_root: str,
        plan_rel_path: str,
        plan_part: int,
        submitted_path: str,
        submitted_body_sha256: str,
        submitted_has_marker: bool,
        part1_sha256: str | None = None,
        body_norm_sha256: str | None = None,
        scheme: str | None = None,
        status: str = "pending",
        converged: bool = False,
        reason: str | None = None,
        now: float | None = None,
        completed_at: float | None = None,
    ) -> dict[str, Any]:
        """Idempotently insert a ``plan_reviews`` row for ``(task_id, turn_id)`` if absent and return it."""
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            row_scheme = scheme or _plan_review_scheme(conn, plan_repo_root, plan_rel_path, plan_part)
            conn.execute(
                "INSERT OR IGNORE INTO plan_reviews("
                "review_task_id, review_turn_id, plan_repo_root, plan_rel_path, plan_part, "
                "submitted_path, submitted_body_sha256, submitted_has_marker, scheme, "
                "part1_sha256, body_norm_sha256, "
                "status, converged, reason, created_at, completed_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    int(turn_id),
                    plan_repo_root,
                    plan_rel_path,
                    int(plan_part),
                    submitted_path,
                    submitted_body_sha256,
                    1 if submitted_has_marker else 0,
                    row_scheme,
                    part1_sha256,
                    body_norm_sha256,
                    status,
                    1 if converged else 0,
                    reason,
                    ts,
                    completed_at,
                ),
            )
            row = conn.execute(
                "SELECT * FROM plan_reviews WHERE review_task_id=? AND review_turn_id=?",
                (task_id, int(turn_id)),
            ).fetchone()
            assert row is not None
            return dict(row)

    def get_plan_review(self, task_id: str, turn_id: int) -> dict[str, Any] | None:
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT * FROM plan_reviews WHERE review_task_id=? AND review_turn_id=?",
                (task_id, turn_id),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_latest_plan_review_for_task(self, task_id: str) -> dict[str, Any] | None:
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT * FROM plan_reviews WHERE review_task_id=? ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_latest_plan_review_for_plan(
        self,
        plan_repo_root: str,
        plan_rel_path: str,
        plan_part: int,
    ) -> dict[str, Any] | None:
        with self.readonly() as conn:
            return query_latest_plan_review_for_plan(conn, plan_repo_root, plan_rel_path, int(plan_part))

    def list_reviewed_plans(self) -> list[dict[str, Any]]:
        with self.readonly() as conn:
            rows = conn.execute(
                "SELECT p.* FROM plan_reviews p "
                "INNER JOIN ("
                "  SELECT plan_repo_root, plan_rel_path, plan_part, MAX(id) AS max_id "
                "  FROM plan_reviews GROUP BY plan_repo_root, plan_rel_path, plan_part"
                ") latest ON p.id = latest.max_id "
                "ORDER BY p.id DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def list_plan_apply_rejections(self, task_id: str, turn_id: int | None = None) -> list[dict[str, Any]]:
        with self.readonly() as conn:
            if turn_id is None:
                rows = conn.execute(
                    "SELECT * FROM plan_apply_rejections WHERE task_id=? ORDER BY id ASC",
                    (task_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM plan_apply_rejections WHERE task_id=? AND turn_id=? ORDER BY id ASC",
                    (task_id, int(turn_id)),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_latest_apply_journal_for_turn(
        self, task_id: str, turn_id: int, *, applied_only: bool = False
    ) -> dict[str, Any] | None:
        with self.readonly() as conn:
            if applied_only:
                row = conn.execute(
                    "SELECT * FROM apply_journals "
                    "WHERE task_id=? AND turn_id=? AND status IN ('applied','resolved_applied') "
                    "ORDER BY updated_at DESC LIMIT 1",
                    (task_id, int(turn_id)),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM apply_journals WHERE task_id=? AND turn_id=? ORDER BY updated_at DESC LIMIT 1",
                    (task_id, int(turn_id)),
                ).fetchone()
            return dict(row) if row is not None else None

    def get_latest_apply_hook_check(
        self, task_id: str, turn_id: int, patch_sha256: str
    ) -> dict[str, Any] | None:
        with self.readonly() as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_apply_hook_checks'"
            ).fetchone()
            if has_table is None:
                return None
            row = conn.execute(
                "SELECT * FROM plan_apply_hook_checks "
                "WHERE task_id=? AND turn_id=? AND patch_sha256=? "
                "ORDER BY id DESC LIMIT 1",
                (task_id, int(turn_id), patch_sha256),
            ).fetchone()
            return dict(row) if row is not None else None

    def build_routing_state(self, conn: sqlite3.Connection, config: BrokerConfig, now: float) -> RuntimeRoutingState:
        acct_info: dict[str, AccountRuntimeInfo] = {}
        for row in conn.execute("SELECT * FROM account_identities"):
            err = ErrorCode(row["auth_error"]) if row["auth_error"] else None
            acct_info[row["account_id"]] = AccountRuntimeInfo(
                account_id=row["account_id"],
                account_subject=row["account_subject"],
                subject_hash=row["subject_hash"],
                auth_error=err,
                cred_fingerprint=row["cred_fingerprint"],
            )

        snapshots: dict[str, QuotaSnapshot] = {}
        for row in conn.execute("SELECT * FROM quota_snapshots"):
            wraw = json.loads(row["windows_json"])
            windows = {
                k: WindowUsage(
                    window=v["window"],
                    used_pct=float(v["used_pct"]),
                    resets_at=v.get("resets_at"),
                    required=bool(v.get("required", True)),
                )
                for k, v in wraw.items()
            }
            bal_amount: float | None = None
            bal_currency: str | None = None
            raw_bal = row["balance_json"] if "balance_json" in row.keys() else None
            if raw_bal:
                try:
                    bobj = json.loads(raw_bal)
                    if isinstance(bobj, dict) and bobj.get("amount") is not None:
                        bal_amount = float(bobj["amount"])
                        bal_currency = str(bobj.get("currency") or "CNY")
                except (TypeError, ValueError):
                    pass
            snapshots[row["quota_scope_id"]] = QuotaSnapshot(
                quota_scope_id=row["quota_scope_id"],
                driver=row["driver"],
                bucket=row["bucket"],
                windows=windows,
                ordinary_usage_allowed=bool(row["ordinary_usage_allowed"]),
                probe_seq=int(row["last_applied_seq"]),
                probe_started_at=float(row["probe_started_at"]),
                observed_at=float(row["observed_at"]),
                source=row["source"],
                last_error=row["last_error"],
                balance_amount=bal_amount,
                balance_currency=bal_currency,
            )

        cooldowns: dict[str, CooldownState] = {}
        for row in conn.execute("SELECT * FROM cooldowns"):
            cooldowns[row["quota_scope_id"]] = CooldownState(
                quota_scope_id=row["quota_scope_id"],
                cooldown_until=float(row["cooldown_until"]),
                invalidated_seq=int(row["invalidated_seq"]),
                reason=row["reason"],
            )

        sticky_blocks: dict[str, StickyBlockState] = {}
        for row in conn.execute("SELECT * FROM sticky_blocks"):
            sticky_blocks[row["quota_scope_id"]] = StickyBlockState(
                quota_scope_id=row["quota_scope_id"],
                blocked_seq=int(row["blocked_seq"]),
                blocked_at=float(row["blocked_at"]),
                resets_at=float(row["resets_at"]) if row["resets_at"] is not None else None,
            )

        global_in_use = 0
        account_in_use: dict[str, int] = {}
        worker_in_use: dict[str, int] = {}
        scope_inflight: dict[str, int] = {}
        review_inflight = 0
        for row in conn.execute(
            "SELECT account_id, worker_id, quota_scope_id, pool_name FROM attempts "
            "WHERE status IN ('starting','running','cancelling')"
        ):
            global_in_use += 1
            account_in_use[row["account_id"]] = account_in_use.get(row["account_id"], 0) + 1
            worker_in_use[row["worker_id"]] = worker_in_use.get(row["worker_id"], 0) + 1
            scope_inflight[row["quota_scope_id"]] = scope_inflight.get(row["quota_scope_id"], 0) + 1
            if row["pool_name"] == "review":
                review_inflight += 1

        # Unreconciled ended attempts (entered_running=1 and ended_at >= snapshot.probe_started_at)
        scope_unreconciled: dict[str, int] = {}
        for scope_id, snap in snapshots.items():
            cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM attempts "
                "WHERE quota_scope_id=? AND entered_running=1 AND ended_at IS NOT NULL AND ended_at >= ?",
                (scope_id, snap.probe_started_at),
            ).fetchone()["c"]
            scope_unreconciled[scope_id] = int(cnt)

        # Local rolling window recent runs for unknown fallback
        local_cutoff = now - config.quota_defaults.local_window_seconds
        scope_local_recent: dict[str, int] = {}
        for row in conn.execute(
            "SELECT quota_scope_id, COUNT(*) AS c FROM attempts "
            "WHERE entered_running=1 AND started_at >= ? GROUP BY quota_scope_id",
            (local_cutoff,),
        ):
            scope_local_recent[row["quota_scope_id"]] = int(row["c"])

        worker_last: dict[str, float] = {}
        for row in conn.execute(
            "SELECT worker_id, MAX(started_at) AS m FROM attempts GROUP BY worker_id"
        ):
            worker_last[row["worker_id"]] = float(row["m"] or 0.0)

        return RuntimeRoutingState(
            now=now,
            account_info=acct_info,
            snapshots=snapshots,
            cooldowns=cooldowns,
            sticky_blocks=sticky_blocks,
            global_in_use=global_in_use,
            account_in_use=account_in_use,
            worker_in_use=worker_in_use,
            scope_inflight=scope_inflight,
            scope_unreconciled_ended=scope_unreconciled,
            scope_local_recent_runs=scope_local_recent,
            review_inflight=review_inflight,
            worker_last_dispatched=worker_last,
        )

    def claim_attempt(
        self,
        config: BrokerConfig,
        task_id: str,
        turn_id: int,
        runner_pid: int,
        runner_start_time: str,
        *,
        now: float | None = None,
        subs: Subscriptions | None = None,
    ) -> ClaimResult:
        """Atomically claim (task_id, turn_id) as `starting` inside BEGIN IMMEDIATE."""
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            cm = conn.execute("SELECT config_generation FROM config_meta WHERE id=1").fetchone()
            if cm is not None and int(cm["config_generation"]) != config.config_generation:
                return ClaimResult(
                    claimed=False,
                    attempt_id=None,
                    decision=RouteDecision(None, None, None, False, ErrorCode.CONFIG_ERROR, ()),
                    config_generation=int(cm["config_generation"]),
                    error_code=ErrorCode.CONFIG_ERROR,
                    error_detail="stale config_generation during claim",
                )

            task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None:
                raise BrokerDBError(ErrorCode.TASK_FAILED, f"Task {task_id} not found")
            if ApplyStatus(task["apply_status"]) in BLOCKED_TASK_APPLY_STATUSES:
                raise BrokerDBError(
                    ErrorCode.PERMISSION_ERROR,
                    f"Task {task_id} apply_status={task['apply_status']} forbids run",
                )
            if int(task["latest_turn_id"]) != turn_id:
                raise BrokerDBError(
                    ErrorCode.PERMISSION_ERROR,
                    f"Turn {turn_id} is not latest_turn_id={task['latest_turn_id']}",
                )
            turn = conn.execute(
                "SELECT * FROM turns WHERE task_id=? AND turn_id=?", (task_id, turn_id)
            ).fetchone()
            if turn is None or turn["status"] != AttemptStatus.QUEUED.value:
                raise BrokerDBError(
                    ErrorCode.PERMISSION_ERROR,
                    f"Turn ({task_id}, {turn_id}) is not queued (status={turn['status'] if turn else None})",
                )
            aj = conn.execute(
                "SELECT status FROM apply_journals WHERE task_id=? AND status IN ('applying','conflict_manual')",
                (task_id,),
            ).fetchone()
            if aj is not None:
                raise BrokerDBError(ErrorCode.APPLY_IN_PROGRESS, f"Task {task_id} has unresolved apply_journal")

            state = self.build_routing_state(conn, config, ts)
            role_name = task["role"]
            if role_name not in config.roles:
                conn.execute(
                    "UPDATE turns SET status='failed', error_code=?, ended_at=? WHERE task_id=? AND turn_id=?",
                    (ErrorCode.CONFIG_ERROR.value, ts, task_id, turn_id),
                )
                self._settle_pending_review(conn, task_id, turn_id, ReviewVerdict.FAILED, ts)
                self._settle_pending_plan_review(
                    conn, task_id, turn_id, now=ts, status="failed", reason=f"role {role_name!r} is not configured"
                )
                return ClaimResult(
                    False,
                    None,
                    RouteDecision(None, None, None, False, ErrorCode.CONFIG_ERROR, ()),
                    config.config_generation,
                    ErrorCode.CONFIG_ERROR,
                    f"role {role_name!r} is not configured",
                )
            role_cfg = config.roles[role_name]

            # Turn > 1: sticky identity! Must keep original account_id & worker_id & subject.
            if turn_id > 1 and task["account_id"] is not None:
                orig_acct_id = task["account_id"]
                orig_worker_id = task["worker_id"]
                orig_subject = task["account_subject"]
                acct_cfg = config.accounts.get(orig_acct_id)
                worker_cfg = config.workers.get(orig_worker_id) if orig_worker_id else None
                if acct_cfg is None or not acct_cfg.enabled or worker_cfg is None or not worker_cfg.enabled:
                    conn.execute(
                        "UPDATE turns SET status='failed', error_code=?, ended_at=? WHERE task_id=? AND turn_id=?",
                        (ErrorCode.ACCOUNT_DISABLED.value, ts, task_id, turn_id),
                    )
                    self._settle_pending_review(conn, task_id, turn_id, ReviewVerdict.FAILED, ts)
                    self._settle_pending_plan_review(
                        conn,
                        task_id,
                        turn_id,
                        now=ts,
                        status="failed",
                        reason=f"sticky account/worker disabled: {orig_acct_id}/{orig_worker_id}",
                    )
                    return ClaimResult(
                        False,
                        None,
                        RouteDecision(None, None, None, False, ErrorCode.ACCOUNT_DISABLED, ()),
                        config.config_generation,
                        ErrorCode.ACCOUNT_DISABLED,
                        f"sticky account/worker disabled for resume: {orig_acct_id}/{orig_worker_id}",
                    )
                cur_info = state.account_info.get(orig_acct_id)
                if cur_info is None or cur_info.account_subject != orig_subject:
                    conn.execute(
                        "UPDATE turns SET status='failed', error_code=?, ended_at=? WHERE task_id=? AND turn_id=?",
                        (ErrorCode.AUTH_IDENTITY_MISMATCH.value, ts, task_id, turn_id),
                    )
                    self._settle_pending_review(conn, task_id, turn_id, ReviewVerdict.FAILED, ts)
                    self._settle_pending_plan_review(
                        conn, task_id, turn_id, now=ts, status="failed", reason="sticky account_subject mismatch on resume"
                    )
                    return ClaimResult(
                        False,
                        None,
                        RouteDecision(None, None, None, False, ErrorCode.AUTH_IDENTITY_MISMATCH, ()),
                        config.config_generation,
                        ErrorCode.AUTH_IDENTITY_MISMATCH,
                        "sticky account_subject mismatch on resume",
                    )
                # Session mutex: no other active task may resume same (driver, account_subject, session_id)
                if task["session_id"]:
                    clash = conn.execute(
                        "SELECT t.task_id FROM tasks t JOIN attempts a ON a.task_id=t.task_id "
                        "WHERE t.task_id != ? AND t.driver=? AND t.account_subject=? AND t.session_id=? "
                        "AND a.status IN ('starting','running','cancelling')",
                        (task_id, task["driver"], orig_subject, task["session_id"]),
                    ).fetchone()
                    if clash is not None:
                        raise BrokerDBError(
                            ErrorCode.CONCURRENCY_FULL,
                            f"Session {task['session_id']} is active in task {clash['task_id']}",
                        )
                # Restrict routing config to only the sticky worker
                sticky_pool = config.pools[role_cfg.pool]
                sticky_cfg = BrokerConfig(
                    schema_version=config.schema_version,
                    quota_defaults=config.quota_defaults,
                    execution_defaults=config.execution_defaults,
                    safety_defaults=config.safety_defaults,
                    drivers=config.drivers,
                    accounts=config.accounts,
                    workers=config.workers,
                    roles=config.roles,
                    pools={
                        **config.pools,
                        role_cfg.pool: type(sticky_pool)(
                            pool_name=sticky_pool.pool_name,
                            tiers=(type(sticky_pool.tiers[0])(name="sticky", workers=(orig_worker_id,)),),
                            fallback_on_non_quota_error=False,
                            fallback_on_concurrency_full=False,
                            guaranteed_slots=sticky_pool.guaranteed_slots,
                        ),
                    },
                    config_hash=config.config_hash,
                    config_generation=config.config_generation,
                )
                req_worker = task["requested_worker"] if "requested_worker" in task.keys() else None
                orig_wcfg = config.workers.get(orig_worker_id)
                sticky_fable = bool(
                    req_worker
                    and orig_wcfg is not None
                    and is_fable_explicit_allowed(role_name, orig_wcfg, explicit_override=True)
                )
                decision = route_turn(
                    sticky_cfg,
                    state,
                    role_name,
                    requested_worker=(req_worker or orig_worker_id) if (role_name == "planner" or sticky_fable) else None,
                    explicit_override=bool(req_worker),
                    subs=subs,
                )
            else:
                req_worker = task["requested_worker"] if "requested_worker" in task.keys() else None
                decision = route_turn(config, state, role_name, requested_worker=req_worker, subs=subs)

            if decision.selected_worker_id is None:
                err = decision.error_code or ErrorCode.QUOTA_BLOCKED
                conn.execute(
                    "UPDATE turns SET status='failed', error_code=?, ended_at=? WHERE task_id=? AND turn_id=?",
                    (err.value, ts, task_id, turn_id),
                )
                self._settle_pending_review(conn, task_id, turn_id, ReviewVerdict.FAILED, ts)
                self._settle_pending_plan_review(
                    conn, task_id, turn_id, now=ts, status="failed", reason=decision.fallback_reason or err.value
                )
                return ClaimResult(
                    claimed=False,
                    attempt_id=None,
                    decision=decision,
                    config_generation=config.config_generation,
                    error_code=err,
                    error_detail=decision.fallback_reason or err.value,
                )

            wid = decision.selected_worker_id
            wcfg = config.workers[wid]
            acfg = config.accounts[wcfg.account]
            ainfo = state.account_info[acfg.account_id]
            assert ainfo.subject_hash is not None
            scope_id = make_quota_scope_id(acfg.driver, ainfo.subject_hash, wcfg.quota_bucket)
            attempt_id = f"a-{uuid.uuid4().hex[:10]}"
            lease_exp = ts + config.execution_defaults.startup_lease_seconds

            conn.execute(
                "INSERT INTO attempts("
                "attempt_id, task_id, turn_id, retry_of_attempt_id, status, worker_id, account_id, "
                "account_subject, driver, quota_scope_id, model_id, effort, pool_name, tier_name, "
                "announce_fallback, fallback_reason, config_generation, runner_pid, runner_start_time, "
                "lease_expires_at, started_at, entered_running"
                ") VALUES (?, ?, ?, NULL, 'starting', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    attempt_id,
                    task_id,
                    turn_id,
                    wid,
                    acfg.account_id,
                    ainfo.account_subject,
                    acfg.driver,
                    scope_id,
                    wcfg.model,
                    wcfg.effort,
                    role_cfg.pool,
                    decision.selected_tier_name or "primary",
                    1 if decision.announce_fallback else 0,
                    decision.fallback_reason,
                    config.config_generation,
                    runner_pid,
                    runner_start_time,
                    lease_exp,
                    ts,
                ),
            )
            conn.execute(
                "UPDATE turns SET status='starting', active_attempt_id=? WHERE task_id=? AND turn_id=?",
                (attempt_id, task_id, turn_id),
            )
            return ClaimResult(
                claimed=True,
                attempt_id=attempt_id,
                decision=decision,
                config_generation=config.config_generation,
            )

    def cas_start_running(
        self,
        attempt_id: str,
        worker_pgid: int,
        worker_start_time: str,
        turn_timeout_seconds: int,
        *,
        now: float | None = None,
    ) -> tuple[bool, float | None]:
        """starting -> running CAS checking lease_expires_at AND turn_deadline_at (§3.2)."""
        ts = time.time() if now is None else now
        default_deadline = ts + turn_timeout_seconds
        with self.immediate() as conn:
            cur = conn.execute(
                "UPDATE attempts SET status='running', worker_pgid=?, worker_start_time=?, "
                "running_started_at=?, turn_deadline_at=COALESCE(turn_deadline_at, ?), entered_running=1 "
                "WHERE attempt_id=? AND status='starting' AND lease_expires_at > ? "
                "AND (turn_deadline_at IS NULL OR turn_deadline_at > ?)",
                (worker_pgid, worker_start_time, ts, default_deadline, attempt_id, ts, ts),
            )
            if cur.rowcount != 1:
                return False, None
            row = conn.execute(
                "SELECT task_id, turn_id, turn_deadline_at FROM attempts WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            conn.execute(
                "UPDATE turns SET status='running' WHERE task_id=? AND turn_id=? AND active_attempt_id=?",
                (row["task_id"], row["turn_id"], attempt_id),
            )
            return True, float(row["turn_deadline_at"])

    def cas_cleanup_failed_start(
        self,
        attempt_id: str,
        *,
        error_code: ErrorCode = ErrorCode.TIMEOUT,
        now: float | None = None,
    ) -> bool:
        """Self-cleanup by runner after starting->running CAS failed and _exec-gate exited (§3.2 2(5))."""
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            row = conn.execute(
                "SELECT task_id, turn_id, status, cancel_reason FROM attempts WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if row is None or row["status"] not in ("starting", "cancelling"):
                return False
            if row["status"] == "starting":
                final_status = AttemptStatus.FAILED.value
                err = error_code.value
                verdict = ReviewVerdict.FAILED
            else:
                if row["cancel_reason"] == "user_cancel":
                    final_status = AttemptStatus.CANCELLED.value
                    err = None
                    verdict = ReviewVerdict.CANCELLED
                else:
                    final_status = AttemptStatus.FAILED.value
                    err = ErrorCode.TIMEOUT.value
                    verdict = ReviewVerdict.FAILED

            cur = conn.execute(
                "UPDATE attempts SET status=?, error_code=?, ended_at=? "
                "WHERE attempt_id=? AND worker_pgid IS NULL AND status=?",
                (final_status, err, ts, attempt_id, row["status"]),
            )
            if cur.rowcount != 1:
                return False
            conn.execute(
                "UPDATE turns SET status=?, error_code=?, ended_at=? "
                "WHERE task_id=? AND turn_id=? AND active_attempt_id=?",
                (final_status, err, ts, row["task_id"], row["turn_id"], attempt_id),
            )
            self._settle_pending_review(conn, row["task_id"], int(row["turn_id"]), verdict, ts)
            self._settle_pending_plan_review(
                conn,
                row["task_id"],
                int(row["turn_id"]),
                now=ts,
                status="cancelled" if final_status == AttemptStatus.CANCELLED.value else "failed",
                reason=err or final_status,
            )
            return True

    def cas_complete_attempt(
        self,
        attempt_id: str,
        *,
        status: AttemptStatus,
        summary: dict[str, Any],
        session_id: str | None = None,
        cred_fingerprint: str | None = None,
        patch_sha256: str | None = None,
        artifact_dir: str | None = None,
        worktree_path: str | None = None,
        error_code: ErrorCode | None = None,
        review_verdict: ReviewVerdict | None = None,
        plan_review_settlement: PlanReviewSettlement | None = None,
        usage_tokens: tuple[int | None, int | None, int | None, int | None] | None = None,
        log_path: str | None = None,
        token_status: str | None = None,
        token_source: str | None = None,
        now: float | None = None,
    ) -> bool:
        """Ownership CAS for normal completion/failure (§3.2 item 3)."""
        ts = time.time() if now is None else now
        u_in, u_cr, u_cw, u_out = usage_tokens if usage_tokens is not None else (None, None, None, None)
        with self.immediate() as conn:
            att = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if att is None:
                return False
            task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (att["task_id"],)).fetchone()
            if task is None or int(task["latest_turn_id"]) != int(att["turn_id"]):
                return False

            cur = conn.execute(
                "UPDATE attempts SET status=?, error_code=?, ended_at=?, "
                "input_tokens=?, cache_read_tokens=?, cache_write_tokens=?, output_tokens=?, "
                "log_path=COALESCE(?, log_path), token_status=?, token_source=? "
                "WHERE attempt_id=? AND status='running'",
                (
                    status.value,
                    error_code.value if error_code else None,
                    ts,
                    u_in,
                    u_cr,
                    u_cw,
                    u_out,
                    log_path,
                    token_status,
                    token_source,
                    attempt_id,
                ),
            )
            if cur.rowcount != 1:
                # If cancelling, let cancel path finalize without clobbering
                return False

            conn.execute(
                "UPDATE turns SET status=?, summary_json=?, patch_sha256=?, artifact_dir=?, error_code=?, ended_at=? "
                "WHERE task_id=? AND turn_id=? AND active_attempt_id=?",
                (
                    status.value,
                    json.dumps(summary, ensure_ascii=False),
                    patch_sha256,
                    artifact_dir,
                    error_code.value if error_code else None,
                    ts,
                    att["task_id"],
                    att["turn_id"],
                    attempt_id,
                ),
            )
            # Persist sticky session/account identity on task when turn succeeds (or has verified session)
            if session_id and error_code != ErrorCode.AUTH_IDENTITY_MISMATCH:
                conn.execute(
                    "UPDATE tasks SET worker_id=?, account_id=?, account_subject=?, cred_fingerprint=?, "
                    "driver=?, quota_scope_id=?, model_id=?, session_id=?, worktree_path=COALESCE(?, worktree_path), "
                    "updated_at=? WHERE task_id=?",
                    (
                        att["worker_id"],
                        att["account_id"],
                        att["account_subject"],
                        cred_fingerprint,
                        att["driver"],
                        att["quota_scope_id"],
                        att["model_id"],
                        session_id,
                        worktree_path,
                        ts,
                        att["task_id"],
                    ),
                )
            elif worktree_path:
                conn.execute(
                    "UPDATE tasks SET worktree_path=COALESCE(?, worktree_path), updated_at=? WHERE task_id=?",
                    (worktree_path, ts, att["task_id"]),
                )

            if task["role"] in ("review", "code_review", "plan_review"):
                final_v = review_verdict
                if final_v is None:
                    final_v = ReviewVerdict.FAILED if status != AttemptStatus.COMPLETED else ReviewVerdict.FAILED
                self._settle_pending_review(conn, att["task_id"], int(att["turn_id"]), final_v, ts)
            if plan_review_settlement is not None:
                self._settle_pending_plan_review(
                    conn, att["task_id"], int(att["turn_id"]), now=ts, settlement=plan_review_settlement
                )
            elif status != AttemptStatus.COMPLETED:
                self._settle_pending_plan_review(
                    conn,
                    att["task_id"],
                    int(att["turn_id"]),
                    now=ts,
                    status="cancelled" if status == AttemptStatus.CANCELLED else "failed",
                    reason=error_code.value if error_code else status.value,
                )
            return True

    def cas_handle_429(
        self,
        config: BrokerConfig,
        attempt_id: str,
        *,
        cooldown_until: float | None,
        clean_baseline_for_retry: bool,
        runner_pid: int,
        runner_start_time: str,
        usage_tokens: tuple[int | None, int | None, int | None, int | None] | None = None,
        log_path: str | None = None,
        token_status: str | None = None,
        token_source: str | None = None,
        now: float | None = None,
        subs: Subscriptions | None = None,
    ) -> tuple[bool, str | None]:
        """Unconditionally record 429 cooldown + invalidated_seq; atomically create retry attempt if eligible (§3.2).

        Returns (won_ownership, new_retry_attempt_id_or_None).
        """
        ts = time.time() if now is None else now
        u_in, u_cr, u_cw, u_out = usage_tokens if usage_tokens is not None else (None, None, None, None)
        cd_until = cooldown_until if cooldown_until is not None else (ts + config.quota_defaults.cooldown_default_seconds)
        with self.immediate() as conn:
            att = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if att is None:
                return False, None
            task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (att["task_id"],)).fetchone()
            if task is None or int(task["latest_turn_id"]) != int(att["turn_id"]):
                return False, None
            if ApplyStatus(task["apply_status"]) in BLOCKED_TASK_APPLY_STATUSES:
                return False, None

            if att["status"] == AttemptStatus.CANCELLING.value:
                final_s = (
                    AttemptStatus.CANCELLED.value
                    if att["cancel_reason"] == "user_cancel"
                    else AttemptStatus.FAILED.value
                )
                cur = conn.execute(
                    "UPDATE attempts SET status=?, ended_at=?, "
                    "input_tokens=?, cache_read_tokens=?, cache_write_tokens=?, output_tokens=?, "
                    "log_path=COALESCE(?, log_path), token_status=?, token_source=? "
                    "WHERE attempt_id=? AND status='cancelling'",
                    (final_s, ts, u_in, u_cr, u_cw, u_out, log_path, token_status, token_source, attempt_id),
                )
                if cur.rowcount == 1:
                    conn.execute(
                        "UPDATE turns SET status=?, ended_at=? WHERE task_id=? AND turn_id=? AND active_attempt_id=?",
                        (final_s, ts, att["task_id"], att["turn_id"], attempt_id),
                    )
                    self._settle_pending_review(
                        conn,
                        att["task_id"],
                        int(att["turn_id"]),
                        ReviewVerdict.CANCELLED if final_s == "cancelled" else ReviewVerdict.FAILED,
                        ts,
                    )
                    self._settle_pending_plan_review(
                        conn,
                        att["task_id"],
                        int(att["turn_id"]),
                        now=ts,
                        status="cancelled" if final_s == "cancelled" else "failed",
                        reason=final_s,
                    )
                return False, None

            cur = conn.execute(
                "UPDATE attempts SET status='failed', error_code='quota_exceeded', ended_at=?, "
                "input_tokens=?, cache_read_tokens=?, cache_write_tokens=?, output_tokens=?, "
                "log_path=COALESCE(?, log_path), token_status=?, token_source=? "
                "WHERE attempt_id=? AND status='running'",
                (ts, u_in, u_cr, u_cw, u_out, log_path, token_status, token_source, attempt_id),
            )
            if cur.rowcount != 1:
                return False, None

            # Unconditionally record cooldown + monotonic invalidated_seq + sticky block!
            inv_seq = self._next_seq(conn, "quota_seq")
            conn.execute(
                "INSERT INTO cooldowns(quota_scope_id, cooldown_until, invalidated_seq, reason) "
                "VALUES (?, ?, ?, 'quota_exceeded') "
                "ON CONFLICT(quota_scope_id) DO UPDATE SET "
                "cooldown_until=MAX(cooldowns.cooldown_until, excluded.cooldown_until), "
                "invalidated_seq=excluded.invalidated_seq, reason='quota_exceeded'",
                (att["quota_scope_id"], cd_until, inv_seq),
            )
            conn.execute(
                "INSERT INTO sticky_blocks(quota_scope_id, blocked_seq, blocked_at, resets_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(quota_scope_id) DO UPDATE SET "
                "blocked_seq=excluded.blocked_seq, blocked_at=excluded.blocked_at, resets_at=excluded.resets_at",
                (att["quota_scope_id"], inv_seq, ts, cd_until),
            )

            # Check retry eligibility: turn 1, clean baseline, not already a retry, and before turn_deadline_at!
            orig_deadline = float(att["turn_deadline_at"]) if att["turn_deadline_at"] is not None else None
            can_retry = (
                int(att["turn_id"]) == 1
                and clean_baseline_for_retry
                and att["retry_of_attempt_id"] is None
                and orig_deadline is not None
                and ts < orig_deadline
            )
            if can_retry:
                state = self.build_routing_state(conn, config, ts)
                req_worker = task["requested_worker"] if "requested_worker" in task.keys() else None
                decision = route_turn(config, state, task["role"], requested_worker=req_worker, subs=subs)
                if decision.selected_worker_id is not None:
                    wid = decision.selected_worker_id
                    wcfg = config.workers[wid]
                    acfg = config.accounts[wcfg.account]
                    ainfo = state.account_info[acfg.account_id]
                    assert ainfo.subject_hash is not None
                    new_scope = make_quota_scope_id(acfg.driver, ainfo.subject_hash, wcfg.quota_bucket)
                    new_att_id = f"a-{uuid.uuid4().hex[:10]}"
                    lease_exp = ts + config.execution_defaults.startup_lease_seconds
                    role_cfg = config.roles[task["role"]]
                    # Explicitly copy turn_deadline_at = old_attempt.turn_deadline_at (NEVER NULL)!
                    conn.execute(
                        "INSERT INTO attempts("
                        "attempt_id, task_id, turn_id, retry_of_attempt_id, status, worker_id, account_id, "
                        "account_subject, driver, quota_scope_id, model_id, effort, pool_name, tier_name, "
                        "announce_fallback, fallback_reason, config_generation, runner_pid, runner_start_time, "
                        "lease_expires_at, turn_deadline_at, started_at, entered_running"
                        ") VALUES (?, ?, ?, ?, 'starting', ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, 0)",
                        (
                            new_att_id,
                            att["task_id"],
                            att["turn_id"],
                            attempt_id,
                            wid,
                            acfg.account_id,
                            ainfo.account_subject,
                            acfg.driver,
                            new_scope,
                            wcfg.model,
                            wcfg.effort,
                            role_cfg.pool,
                            decision.selected_tier_name or "fallback",
                            f"429 retry from {att['worker_id']}",
                            config.config_generation,
                            runner_pid,
                            runner_start_time,
                            lease_exp,
                            orig_deadline,
                            ts,
                        ),
                    )
                    conn.execute(
                        "UPDATE turns SET status='starting', active_attempt_id=? WHERE task_id=? AND turn_id=?",
                        (new_att_id, att["task_id"], att["turn_id"]),
                    )
                    return True, new_att_id

            # No retry possible -> finalize turn as failed(quota_exceeded) and settle pending review
            conn.execute(
                "UPDATE turns SET status='failed', error_code='quota_exceeded', ended_at=? "
                "WHERE task_id=? AND turn_id=? AND active_attempt_id=?",
                (ts, att["task_id"], att["turn_id"], attempt_id),
            )
            self._settle_pending_review(conn, att["task_id"], int(att["turn_id"]), ReviewVerdict.FAILED, ts)
            self._settle_pending_plan_review(
                conn, att["task_id"], int(att["turn_id"]), now=ts, status="failed", reason=ErrorCode.QUOTA_EXCEEDED.value
            )
            return True, None

    def request_cancel(self, task_id: str, *, now: float | None = None) -> dict[str, Any]:
        """Cancel queued turn directly or transition starting|running -> cancelling (§3.2 item 4)."""
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None:
                raise BrokerDBError(ErrorCode.TASK_FAILED, f"Task {task_id} not found")
            turn_id = int(task["latest_turn_id"])
            turn = conn.execute(
                "SELECT * FROM turns WHERE task_id=? AND turn_id=?", (task_id, turn_id)
            ).fetchone()
            if turn is None:
                raise BrokerDBError(ErrorCode.TASK_FAILED, f"Turn {turn_id} not found")
            if turn["status"] == AttemptStatus.QUEUED.value:
                conn.execute(
                    "UPDATE turns SET status='cancelled', ended_at=? WHERE task_id=? AND turn_id=? AND status='queued'",
                    (ts, task_id, turn_id),
                )
                self._settle_pending_review(conn, task_id, turn_id, ReviewVerdict.CANCELLED, ts)
                self._settle_pending_plan_review(
                    conn, task_id, turn_id, now=ts, status="cancelled", reason="user_cancel"
                )
                return {"state": "cancelled", "attempt_id": None}

            att = conn.execute(
                "SELECT * FROM attempts WHERE task_id=? AND turn_id=? AND status IN ('starting','running','cancelling')",
                (task_id, turn_id),
            ).fetchone()
            if att is None:
                return {"state": turn["status"], "attempt_id": None}

            if att["status"] in ("starting", "running"):
                conn.execute(
                    "UPDATE attempts SET status='cancelling', cancel_reason='user_cancel', cancel_requested_at=? "
                    "WHERE attempt_id=? AND status IN ('starting','running')",
                    (ts, att["attempt_id"]),
                )
                conn.execute(
                    "UPDATE turns SET status='cancelling' WHERE task_id=? AND turn_id=?",
                    (task_id, turn_id),
                )
            return {
                "state": "cancelling",
                "attempt_id": att["attempt_id"],
                "runner_pid": att["runner_pid"],
                "runner_start_time": att["runner_start_time"],
                "worker_pgid": att["worker_pgid"],
                "worker_start_time": att["worker_start_time"],
            }

    def cas_acquire_pre_gate_reap(self, attempt_id: str, *, now: float | None = None) -> bool:
        """Branch A pre-signal CAS mutually exclusive with starting -> running (§3.2 2(6))."""
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            row = conn.execute(
                "SELECT status, worker_pgid FROM attempts WHERE attempt_id=?", (attempt_id,)
            ).fetchone()
            if row is None or row["worker_pgid"] is not None:
                return False
            if row["status"] == AttemptStatus.CANCELLING.value:
                return True
            cur = conn.execute(
                "UPDATE attempts SET status='cancelling', cancel_reason='timeout', cancel_requested_at=? "
                "WHERE attempt_id=? AND status='starting' AND worker_pgid IS NULL "
                "AND (lease_expires_at <= ? OR (turn_deadline_at IS NOT NULL AND turn_deadline_at <= ?))",
                (ts, attempt_id, ts, ts),
            )
            return cur.rowcount == 1

    def cas_finalize_reaped(
        self,
        attempt_id: str,
        *,
        expect_pgid_null: bool,
        usage_tokens: tuple[int | None, int | None, int | None, int | None] | None = None,
        log_path: str | None = None,
        token_status: str | None = None,
        token_source: str | None = None,
        now: float | None = None,
    ) -> bool:
        """Finalize a reaped attempt in a single transaction after runner_gone / pgid_gone."""
        ts = time.time() if now is None else now
        u_in, u_cr, u_cw, u_out = usage_tokens if usage_tokens is not None else (None, None, None, None)
        with self.immediate() as conn:
            att = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if att is None:
                return False
            if expect_pgid_null and att["worker_pgid"] is not None:
                return False
            if not expect_pgid_null and att["worker_pgid"] is None:
                return False

            allowed = ("starting", "cancelling") if expect_pgid_null else ("running", "cancelling")
            if att["status"] not in allowed:
                return False

            if att["status"] == "cancelling" and att["cancel_reason"] == "user_cancel":
                final_status = AttemptStatus.CANCELLED.value
                err = None
                verdict = ReviewVerdict.CANCELLED
            else:
                final_status = AttemptStatus.FAILED.value
                err = ErrorCode.TIMEOUT.value
                verdict = ReviewVerdict.FAILED

            pgid_cond = "worker_pgid IS NULL" if expect_pgid_null else "worker_pgid IS NOT NULL"
            cur = conn.execute(
                f"UPDATE attempts SET status=?, error_code=?, ended_at=?, "
                f"input_tokens=?, cache_read_tokens=?, cache_write_tokens=?, output_tokens=?, "
                f"log_path=COALESCE(?, log_path), token_status=?, token_source=? "
                f"WHERE attempt_id=? AND {pgid_cond} AND status=?",
                (
                    final_status,
                    err,
                    ts,
                    u_in,
                    u_cr,
                    u_cw,
                    u_out,
                    log_path,
                    token_status,
                    token_source,
                    attempt_id,
                    att["status"],
                ),
            )
            if cur.rowcount != 1:
                return False
            conn.execute(
                "UPDATE turns SET status=?, error_code=?, ended_at=? "
                "WHERE task_id=? AND turn_id=? AND active_attempt_id=?",
                (final_status, err, ts, att["task_id"], att["turn_id"], attempt_id),
            )
            self._settle_pending_review(conn, att["task_id"], int(att["turn_id"]), verdict, ts)
            self._settle_pending_plan_review(
                conn,
                att["task_id"],
                int(att["turn_id"]),
                now=ts,
                status="cancelled" if final_status == AttemptStatus.CANCELLED.value else "failed",
                reason=err or final_status,
            )
            return True

    def list_active_attempts(self) -> list[dict[str, Any]]:
        with self.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM attempts WHERE status IN ('starting','running','cancelling') ORDER BY started_at ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_task_and_turn(self, task_id: str, turn_id: int | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        with self.readonly() as conn:
            task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None:
                raise BrokerDBError(ErrorCode.TASK_FAILED, f"Task {task_id} not found")
            tid = int(task["latest_turn_id"]) if turn_id is None else turn_id
            turn = conn.execute(
                "SELECT * FROM turns WHERE task_id=? AND turn_id=?", (task_id, tid)
            ).fetchone()
            if turn is None:
                raise BrokerDBError(ErrorCode.TASK_FAILED, f"Turn ({task_id}, {tid}) not found")
            return dict(task), dict(turn)

    def claim_dual_review_turn(
        self,
        task_id: str,
        turn_id: int,
        selected_workers: tuple[str, ...],
        *,
        child_prompt_override: str | None = None,
        now: float | None = None,
    ) -> list[tuple[str, str]]:
        """Atomically transition a queued review turn to running and create isolated child review tasks."""
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None:
                raise BrokerDBError(ErrorCode.PERMISSION_ERROR, f"Unknown task_id {task_id}")
            if int(task["latest_turn_id"]) != turn_id:
                raise BrokerDBError(
                    ErrorCode.PERMISSION_ERROR,
                    f"Turn {turn_id} is not latest_turn_id ({task['latest_turn_id']})",
                )
            turn = conn.execute(
                "SELECT * FROM turns WHERE task_id=? AND turn_id=?", (task_id, turn_id)
            ).fetchone()
            if turn is None or turn["status"] != AttemptStatus.QUEUED.value:
                raise BrokerDBError(
                    ErrorCode.PERMISSION_ERROR,
                    f"Turn ({task_id}, {turn_id}) is not queued (status={turn['status'] if turn else None})",
                )
            aj = conn.execute(
                "SELECT status FROM apply_journals WHERE task_id=? AND status IN ('applying','conflict_manual')",
                (task_id,),
            ).fetchone()
            if aj is not None:
                raise BrokerDBError(ErrorCode.APPLY_IN_PROGRESS, f"Task {task_id} has unresolved apply_journal")

            conn.execute(
                "UPDATE turns SET status='running' WHERE task_id=? AND turn_id=? AND status='queued'",
                (task_id, turn_id),
            )
            child_prompt = child_prompt_override if child_prompt_override is not None else turn["prompt"]
            children: list[tuple[str, str]] = []
            for wid in selected_workers:
                ctid = f"t-{uuid.uuid4().hex[:10]}"
                conn.execute(
                    "INSERT INTO tasks("
                    "task_id, role, mode, repo_root, workdir, target_branch, base_oid, "
                    "latest_turn_id, apply_status, source_task_id, source_turn_id, source_patch_sha256, "
                    "title, caller, step, requested_worker, parent_task_id, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'none', NULL, NULL, NULL, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        ctid,
                        task["role"],
                        task["mode"],
                        task["repo_root"],
                        task["workdir"],
                        task["target_branch"],
                        task["base_oid"],
                        task["title"],
                        task["caller"],
                        task["step"],
                        wid,
                        task_id,
                        ts,
                        ts,
                    ),
                )
                conn.execute(
                    "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES (?, 1, ?, 'queued', ?)",
                    (ctid, child_prompt, ts),
                )
                children.append((ctid, wid))
            return children

    # --- Exam tasks (plan 4.11, T16) ---

    def create_exam_task(
        self,
        *,
        workdir: str,
        prompt: str,
        worker_id: str,
        role: str = "review",
        title: str | None = None,
        now: float | None = None,
    ) -> str:
        """Create one exam task and its first queued turn in one transaction.

        An exam task lives in a frozen directory outside any git repo, so it cannot
        go through create_task (that one checks the git baseline first). The rows are
        written directly, the way claim_dual_review_turn writes its child tasks. The
        task is marked with origin = plan_exam so the usage statistics leave it out.
        """
        ts = time.time() if now is None else now
        task_id = f"t-{uuid.uuid4().hex[:10]}"
        with self.immediate() as conn:
            conn.execute(
                "INSERT INTO tasks("
                "task_id, role, mode, repo_root, workdir, target_branch, base_oid, "
                "latest_turn_id, apply_status, source_task_id, source_turn_id, source_patch_sha256, "
                "title, caller, step, requested_worker, parent_task_id, origin, created_at, updated_at"
                ") VALUES (?, ?, 'read_only', ?, ?, '', '', 1, 'none', NULL, NULL, NULL, "
                "?, 'plan-exam', NULL, ?, NULL, 'plan_exam', ?, ?)",
                (task_id, str(role), str(workdir), str(workdir), title, str(worker_id), ts, ts),
            )
            conn.execute(
                "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES (?, 1, ?, 'queued', ?)",
                (task_id, str(prompt), ts),
            )
        return task_id

    def create_recheck_task(
        self,
        *,
        workdir: str,
        prompt: str,
        worker_id: str,
        title: str | None = None,
        now: float | None = None,
    ) -> str:
        """Create one read-only recheck task (plan 4.10) and its first queued turn.

        A recheck looks at one objection batch only. It has no parent review turn,
        so the rows are written directly, the way create_exam_task does it. The
        task carries review_lane = recheck and origin = plan_recheck.
        """
        ts = time.time() if now is None else now
        task_id = f"t-{uuid.uuid4().hex[:10]}"
        with self.immediate() as conn:
            conn.execute(
                "INSERT INTO tasks("
                "task_id, role, mode, repo_root, workdir, target_branch, base_oid, "
                "latest_turn_id, apply_status, source_task_id, source_turn_id, source_patch_sha256, "
                "title, caller, step, requested_worker, parent_task_id, review_lane, origin, "
                "created_at, updated_at"
                ") VALUES (?, 'review', 'read_only', ?, ?, '', '', 1, 'none', NULL, NULL, NULL, "
                "?, 'plan-review', NULL, ?, NULL, 'recheck', 'plan_recheck', ?, ?)",
                (task_id, str(workdir), str(workdir), title, str(worker_id), ts, ts),
            )
            conn.execute(
                "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES (?, 1, ?, 'queued', ?)",
                (task_id, str(prompt), ts),
            )
        return task_id

    # --- Notices for the user (plan 4.3; written here once, used by T13/T14/T16/T18) ---

    def add_plan_notice(self, kind: str, body: str, *, now: float | None = None) -> int:
        """Write one thing the user has to know about into the plan_notices table."""
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            cur = conn.execute(
                "INSERT INTO plan_notices(kind, body, created_at) VALUES (?, ?, ?)",
                (str(kind), str(body), ts),
            )
            return int(cur.lastrowid or 0)

    def mark_plan_notice_delivered(self, notice_id: int, *, now: float | None = None) -> bool:
        """Record that a notice has been shown to the user."""
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            cur = conn.execute(
                "UPDATE plan_notices SET delivered_at=? WHERE id=? AND delivered_at IS NULL",
                (ts, int(notice_id)),
            )
            return cur.rowcount == 1

    def list_plan_notices(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """The newest notices first."""
        with self.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM plan_notices ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [dict(r) for r in rows]

    # --- Three-lane review helpers (plan T10) ---

    def claim_lane_review_turn(
        self,
        task_id: str,
        turn_id: int,
        *,
        now: float | None = None,
    ) -> bool:
        """Move a queued plan-review turn to running for the three-lane review.

        Only one row is touched, so a plain conditional UPDATE keeps two runners
        from taking the same turn.
        """
        _ = now
        with self.immediate() as conn:
            turn = conn.execute(
                "SELECT status FROM turns WHERE task_id=? AND turn_id=?", (task_id, turn_id)
            ).fetchone()
            if turn is None:
                raise BrokerDBError(ErrorCode.PERMISSION_ERROR, f"Unknown turn ({task_id}, {turn_id})")
            if str(turn["status"]) != AttemptStatus.QUEUED.value:
                return False
            cur = conn.execute(
                "UPDATE turns SET status='running' WHERE task_id=? AND turn_id=? AND status='queued'",
                (task_id, turn_id),
            )
            return cur.rowcount == 1

    def add_lane_child(
        self,
        parent_task_id: str,
        parent_turn_id: int,
        *,
        lane: str,
        worker_id: str,
        prompt: str,
        review_id: int,
        model_family: str | None = None,
        model: str | None = None,
        now: float | None = None,
    ) -> str:
        """Create one child task for one lane and its plan_lanes row.

        The child task carries review_lane, so the runner knows which lane it
        belongs to and stores the full final reply in plan_lane_turns.
        """
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            parent = conn.execute("SELECT * FROM tasks WHERE task_id=?", (parent_task_id,)).fetchone()
            if parent is None:
                raise BrokerDBError(ErrorCode.PERMISSION_ERROR, f"Unknown task_id {parent_task_id}")
            child_id = f"t-{uuid.uuid4().hex[:10]}"
            conn.execute(
                "INSERT INTO tasks("
                "task_id, role, mode, repo_root, workdir, target_branch, base_oid, "
                "latest_turn_id, apply_status, source_task_id, source_turn_id, source_patch_sha256, "
                "title, caller, step, requested_worker, parent_task_id, review_lane, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'none', NULL, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    child_id,
                    parent["role"],
                    parent["mode"],
                    parent["repo_root"],
                    parent["workdir"],
                    parent["target_branch"],
                    parent["base_oid"],
                    parent["title"],
                    parent["caller"],
                    parent["step"],
                    worker_id,
                    parent_task_id,
                    str(lane),
                    ts,
                    ts,
                ),
            )
            conn.execute(
                "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES (?, 1, ?, 'queued', ?)",
                (child_id, prompt, ts),
            )
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM plan_lanes WHERE review_id=? AND lane=?",
                (int(review_id), str(lane)),
            ).fetchone()
            model_index = int(row["n"]) + 1
            conn.execute(
                "INSERT INTO plan_lanes(review_id, lane, model_index, model_family, model, reask_count, "
                "status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 0, 'running', ?, ?)",
                (
                    int(review_id),
                    str(lane),
                    model_index,
                    model_family,
                    model,
                    ts,
                    ts,
                ),
            )
            return child_id

    def add_check_child(
        self,
        parent_task_id: str,
        *,
        lane: str,
        worker_id: str,
        prompt: str,
        workdir: str | None = None,
        title: str | None = None,
        origin: str | None = None,
        now: float | None = None,
    ) -> str:
        """建一个只读的核对／复核子任务（quote_check 或 recheck），它不是三路里的一路。

        子任务的 review_lane 填 quote_check 或 recheck，prompt 就是完整任务书，runner 原样发出。
        和 add_lane_child 不同，这里不写 plan_lanes：它不进各路状态、不进三路统计，也不影响
        「三路齐不齐」的判定。workdir / title / origin 不给就沿用父任务的值。
        """
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            parent = conn.execute("SELECT * FROM tasks WHERE task_id=?", (parent_task_id,)).fetchone()
            if parent is None:
                raise BrokerDBError(ErrorCode.PERMISSION_ERROR, f"Unknown task_id {parent_task_id}")
            child_id = f"t-{uuid.uuid4().hex[:10]}"
            task_repo = str(workdir) if workdir is not None else parent["repo_root"]
            task_workdir = str(workdir) if workdir is not None else parent["workdir"]
            task_title = str(title) if title is not None else parent["title"]
            conn.execute(
                "INSERT INTO tasks("
                "task_id, role, mode, repo_root, workdir, target_branch, base_oid, "
                "latest_turn_id, apply_status, source_task_id, source_turn_id, source_patch_sha256, "
                "title, caller, step, requested_worker, parent_task_id, review_lane, origin, created_at, updated_at"
                ") VALUES (?, ?, 'read_only', ?, ?, ?, ?, 1, 'none', NULL, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    child_id,
                    parent["role"],
                    task_repo,
                    task_workdir,
                    parent["target_branch"],
                    parent["base_oid"],
                    task_title,
                    parent["caller"],
                    parent["step"],
                    worker_id,
                    parent_task_id,
                    str(lane),
                    origin,
                    ts,
                    ts,
                ),
            )
            conn.execute(
                "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES (?, 1, ?, 'queued', ?)",
                (child_id, prompt, ts),
            )
            return child_id

    def save_lane_turn(
        self,
        *,
        review_id: int,
        task_id: str,
        turn_id: int,
        lane: str,
        reply_text: str | None,
        batch_no: int = 1,
        is_reask: int = 0,
        now: float | None = None,
    ) -> int:
        """Store the full final reply of one lane turn (plan 4.3 plan_lane_turns)."""
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            existing = conn.execute(
                "SELECT id FROM plan_lane_turns WHERE task_id=? AND turn_id=? AND lane=? "
                "ORDER BY id DESC LIMIT 1",
                (str(task_id), int(turn_id), str(lane)),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    "UPDATE plan_lane_turns SET review_id=?, batch_no=?, is_reask=?, reply_text=? WHERE id=?",
                    (int(review_id), int(batch_no), int(is_reask), reply_text, int(existing["id"])),
                )
                return int(existing["id"])
            cur = conn.execute(
                "INSERT INTO plan_lane_turns(review_id, task_id, turn_id, lane, batch_no, is_reask, "
                "reply_text, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(review_id),
                    str(task_id),
                    int(turn_id),
                    str(lane),
                    int(batch_no),
                    int(is_reask),
                    reply_text,
                    ts,
                ),
            )
            return int(cur.lastrowid or 0)

    def set_plan_review_inputs(
        self,
        review_task_id: str,
        review_turn_id: int,
        *,
        part1_sha256: str | None = None,
        body_norm_sha256: str | None = None,
        plan_copy_path: str | None = None,
        rules_commit: str | None = None,
        table_sha256: str | None = None,
        now: float | None = None,
    ) -> bool:
        """Store what the new review needs about the content it reviews (plan 4.3)."""
        _ = now
        columns = {
            "part1_sha256": part1_sha256,
            "body_norm_sha256": body_norm_sha256,
            "plan_copy_path": plan_copy_path,
            "rules_commit": rules_commit,
            "table_sha256": table_sha256,
        }
        sets = [f"{col}=?" for col, val in columns.items() if val is not None]
        if not sets:
            return False
        params = [val for val in columns.values() if val is not None]
        params.extend([str(review_task_id), int(review_turn_id)])
        with self.immediate() as conn:
            cur = conn.execute(
                f"UPDATE plan_reviews SET {', '.join(sets)} WHERE review_task_id=? AND review_turn_id=?",
                params,
            )
            return cur.rowcount > 0

    def get_lane_turns(self, review_id: int, lane: str | None = None) -> list[dict[str, Any]]:
        """The stored lane turns of one review, oldest first."""
        with self.readonly() as conn:
            if lane is None:
                rows = conn.execute(
                    "SELECT * FROM plan_lane_turns WHERE review_id=? ORDER BY id ASC",
                    (int(review_id),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM plan_lane_turns WHERE review_id=? AND lane=? ORDER BY id ASC",
                    (int(review_id), str(lane)),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_lane_rows(self, review_id: int) -> list[dict[str, Any]]:
        """The plan_lanes rows of one review."""
        with self.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM plan_lanes WHERE review_id=? ORDER BY lane ASC, model_index ASC",
                (int(review_id),),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_lane_status(
        self,
        review_id: int,
        lane: str,
        status: str,
        *,
        model_index: int | None = None,
        result: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> int:
        """Record how one lane ended (valid / failed / invalid ...)."""
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            if model_index is None:
                row = conn.execute(
                    "SELECT id FROM plan_lanes WHERE review_id=? AND lane=? ORDER BY model_index DESC LIMIT 1",
                    (int(review_id), str(lane)),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT id FROM plan_lanes WHERE review_id=? AND lane=? AND model_index=?",
                    (int(review_id), str(lane), int(model_index)),
                ).fetchone()
            if row is None:
                return 0
            payload = json.dumps(result, ensure_ascii=False) if result is not None else None
            cur = conn.execute(
                "UPDATE plan_lanes SET status=?, result_json=?, updated_at=? WHERE id=?",
                (str(status), payload, ts, int(row["id"])),
            )
            return cur.rowcount

    def list_plan_reviews_for_plan(
        self,
        plan_repo_root: str,
        plan_rel_path: str,
        plan_part: int,
    ) -> list[dict[str, Any]]:
        """The review records of one plan part, newest first.

        Used to pick the base of the "difference since the last version" (plan 4.8).
        """
        with self.readonly() as conn:
            rows = conn.execute(
                "SELECT id, status, scheme, submitted_body_sha256, body_norm_sha256, "
                "created_at, completed_at FROM plan_reviews "
                "WHERE plan_repo_root=? AND plan_rel_path=? AND plan_part=? ORDER BY id DESC",
                (str(plan_repo_root), str(plan_rel_path), int(plan_part)),
            ).fetchall()
        return [dict(r) for r in rows]

    def find_reusable_lanes(
        self,
        *,
        plan_repo_root: str,
        plan_rel_path: str,
        plan_part: int,
        content_sha256: str | None,
        rules_commit: str | None,
        taskbook_version: str | None,
    ) -> list[dict[str, Any]]:
        """The lanes of the newest incomplete round that may be reused (plan 4.7).

        Only a lanes_incomplete record of the same content, the same rules commit
        and the same taskbook version may be reused; a round that was judged
        "not passed" is never reused. A value that is missing, now or in the stored
        record, cannot be compared, so nothing is reused then.
        """
        if not content_sha256 or not rules_commit or not taskbook_version:
            return []
        with self.readonly() as conn:
            # An incomplete round that was followed by a judged multi-lane round
            # is over: resubmitting the same content after a "not passed" means
            # the required lanes look again (plan 4.9).
            rows = conn.execute(
                "SELECT * FROM plan_reviews r WHERE plan_repo_root=? AND plan_rel_path=? AND plan_part=? "
                "AND status='lanes_incomplete' AND NOT EXISTS ("
                "SELECT 1 FROM plan_reviews n WHERE n.plan_repo_root=r.plan_repo_root "
                "AND n.plan_rel_path=r.plan_rel_path AND n.plan_part=r.plan_part AND n.id>r.id "
                "AND n.review_mode='triple' AND n.status IN ('converged','not_converged','needs_user')"
                ") ORDER BY id DESC",
                (str(plan_repo_root), str(plan_rel_path), int(plan_part)),
            ).fetchall()
        for row in rows:
            record = dict(row)
            if record.get("submitted_body_sha256") != content_sha256:
                continue
            if record.get("rules_commit") != rules_commit:
                continue
            lanes = self.get_lane_rows(int(record["id"]))
            reusable: list[dict[str, Any]] = []
            for lane_row in lanes:
                if str(lane_row.get("status") or "") != "valid":
                    continue
                try:
                    stored_result = json.loads(lane_row.get("result_json") or "{}")
                except (TypeError, ValueError):
                    stored_result = {}
                if not isinstance(stored_result, dict) or stored_result.get("taskbook_version") != taskbook_version:
                    continue
                reusable.append(lane_row)
            if reusable:
                return reusable
        return []

    # --- Judgment, rounds, implementation questions (plan T12) ---

    def get_lane_turns_for_task(self, task_id: str) -> list[dict[str, Any]]:
        """The stored answers of one lane child, oldest first, whichever round stored them.

        A lane reused from an unfinished round keeps its answers under that round.
        """
        with self.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM plan_lane_turns WHERE task_id=? ORDER BY id ASC", (str(task_id),)
            ).fetchall()
        return [dict(r) for r in rows]

    def insert_plan_findings(
        self,
        review_id: int,
        source: str,
        rows: list[dict[str, Any]],
        *,
        now: float | None = None,
    ) -> int:
        """Write what one lane reported in one round into plan_findings.

        One lane is written once per round: when rows of this lane already exist
        for this round nothing is written again.
        """
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            existing = conn.execute(
                "SELECT 1 FROM plan_findings WHERE review_id=? AND source=? LIMIT 1",
                (int(review_id), str(source)),
            ).fetchone()
            if existing is not None:
                return 0
            for row in rows:
                conn.execute(
                    "INSERT INTO plan_findings("
                    "review_id, source, kind, rule_id, rule_quote, plan_quote, checked_places, "
                    "missing_content, reason, must_fix, locator, status, created_at, "
                    "detail_json, rule_body_hash"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        int(review_id),
                        str(source),
                        str(row.get("kind") or ""),
                        row.get("rule_id"),
                        row.get("rule_quote"),
                        row.get("plan_quote"),
                        row.get("checked_places"),
                        row.get("missing_content"),
                        row.get("reason"),
                        1 if row.get("must_fix") else 0,
                        row.get("locator"),
                        str(row.get("status") or "open"),
                        ts,
                        row.get("detail_json"),
                        row.get("rule_body_hash"),
                    ),
                )
            return len(rows)

    def list_plan_findings_for_plan(
        self,
        plan_repo_root: str,
        plan_rel_path: str,
        plan_part: int,
    ) -> list[dict[str, Any]]:
        """Every finding of one plan part, all rounds, with what the judgment needs.

        Each row carries the part and the content fingerprint of its round, the
        newest objection on it and how many waive records point at it.
        """
        with self.readonly() as conn:
            rows = conn.execute(
                "SELECT f.*, r.plan_part AS plan_part, "
                "CASE WHEN r.plan_part=1 THEN r.part1_sha256 ELSE r.body_norm_sha256 END AS round_sha, "
                "o.id AS objection_id, o.status AS objection_status, "
                "o.user_decision AS objection_user_decision, "
                "o.counted_side AS objection_counted_side, "
                "o.review_verdict AS objection_review_verdict, "
                "(SELECT COUNT(*) FROM user_quotes q WHERE q.purpose='waive' AND q.finding_id=f.id) "
                "AS waive_attempts "
                "FROM plan_findings f JOIN plan_reviews r ON r.id=f.review_id "
                "LEFT JOIN plan_objections o ON o.id="
                "(SELECT MAX(o2.id) FROM plan_objections o2 WHERE o2.finding_id=f.id) "
                "WHERE r.plan_repo_root=? AND r.plan_rel_path=? AND r.plan_part=? ORDER BY f.id ASC",
                (str(plan_repo_root), str(plan_rel_path), int(plan_part)),
            ).fetchall()
        return [dict(r) for r in rows]

    def set_plan_review_scale(
        self,
        review_id: int,
        *,
        wrote_large: bool,
    ) -> str:
        """Decide and store the plan scale of one round: 'large' or 'normal' (plan 4.9).

        Once a round wrote "large" before the cap was reached, later rounds keep
        it. Writing it only after the cap was reached does not count.
        """
        with self.immediate() as conn:
            row = conn.execute("SELECT * FROM plan_reviews WHERE id=?", (int(review_id),)).fetchone()
            if row is None:
                return "normal"
            plan = (row["plan_repo_root"], row["plan_rel_path"])
            remembered = conn.execute(
                "SELECT 1 FROM plan_reviews WHERE plan_repo_root=? AND plan_rel_path=? "
                "AND scheme='triple' AND plan_scale='large' AND id<? LIMIT 1",
                (*plan, int(review_id)),
            ).fetchone()
            scale = "normal"
            if remembered is not None:
                scale = "large"
            elif wrote_large:
                last_passed = self._last_passed_review_id(conn, row)
                cap_hit = conn.execute(
                    "SELECT 1 FROM plan_reviews WHERE plan_repo_root=? AND plan_rel_path=? AND plan_part=? "
                    "AND scheme='triple' AND status='needs_user' AND id<? AND id>? LIMIT 1",
                    (*plan, int(row["plan_part"]), int(review_id), last_passed),
                ).fetchone()
                scale = "normal" if cap_hit is not None else "large"
            conn.execute("UPDATE plan_reviews SET plan_scale=? WHERE id=?", (scale, int(review_id)))
            return scale

    @staticmethod
    def _last_passed_review_id(conn: sqlite3.Connection, row: Any) -> int:
        """The newest earlier round of this plan part that passed (0 when there is none)."""
        found = conn.execute(
            "SELECT MAX(id) AS id FROM plan_reviews WHERE plan_repo_root=? AND plan_rel_path=? "
            "AND plan_part=? AND scheme='triple' AND status='converged' AND id<?",
            (row["plan_repo_root"], row["plan_rel_path"], int(row["plan_part"]), int(row["id"])),
        ).fetchone()
        return int(found["id"]) if found is not None and found["id"] is not None else 0

    def current_cycle_round(self, plan_repo_root: str, plan_rel_path: str, plan_part: int) -> int:
        """The newest counted round of this plan part since it last passed; 0 before the first one ends.

        Same counting as finalize_triple_round: three-lane rounds only, and a pass
        starts the count again (plan 4.9).
        """
        plan = (str(plan_repo_root), str(plan_rel_path), int(plan_part))
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT MAX(round_no) AS n FROM plan_reviews WHERE plan_repo_root=? AND plan_rel_path=? "
                "AND plan_part=? AND scheme='triple' AND id>COALESCE(("
                "SELECT MAX(id) FROM plan_reviews WHERE plan_repo_root=? AND plan_rel_path=? AND plan_part=? "
                "AND scheme='triple' AND status='converged'), 0)",
                (*plan, *plan),
            ).fetchone()
        return int(row["n"] or 0)

    def finalize_triple_round(
        self,
        task_id: str,
        turn_id: int,
        *,
        complete: bool,
        passed: bool,
        cap_normal: int,
        cap_large: int,
        build: Any,
        primary_worker_info: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Close one round of the multi-lane review in one transaction (plan 4.9).

        The round number is counted here, inside the transaction that writes it:
        only a complete round (required lanes valid) that did not pass adds one;
        a missing required lane, an advisory review and a program rejection never
        do; a pass resets the count. At the cap the round ends as needs_user.

        build(status, round_no, counts_round, cap, plan_scale) returns
        (PlanReviewSettlement, summary dict, user notice).
        """
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            row = conn.execute(
                "SELECT * FROM plan_reviews WHERE review_task_id=? AND review_turn_id=?",
                (task_id, int(turn_id)),
            ).fetchone()
            if row is None:
                return None
            scale = str(row["plan_scale"] or "normal")
            cap = int(cap_large) if scale == "large" else int(cap_normal)
            round_no: int | None = None
            counts = 0
            if not complete:
                status = "lanes_incomplete"
            else:
                last_passed = self._last_passed_review_id(conn, row)
                counted = conn.execute(
                    "SELECT COUNT(*) AS n FROM plan_reviews WHERE plan_repo_root=? AND plan_rel_path=? "
                    "AND plan_part=? AND scheme='triple' AND counts_round=1 AND id<? AND id>?",
                    (
                        row["plan_repo_root"],
                        row["plan_rel_path"],
                        int(row["plan_part"]),
                        int(row["id"]),
                        last_passed,
                    ),
                ).fetchone()
                round_no = int(counted["n"]) + 1
                if passed:
                    status = "converged"
                else:
                    counts = 1
                    status = "needs_user" if round_no >= cap else "not_converged"
            settlement, summary, user_notice = build(status, round_no, counts, cap, scale)
            cur = conn.execute(
                "UPDATE turns SET status=?, summary_json=?, error_code=NULL, ended_at=? "
                "WHERE task_id=? AND turn_id=? AND status IN ('starting','running','cancelling')",
                (
                    AttemptStatus.COMPLETED.value,
                    json.dumps(summary, ensure_ascii=False),
                    ts,
                    task_id,
                    int(turn_id),
                ),
            )
            if cur.rowcount != 1:
                return None
            if primary_worker_info:
                conn.execute(
                    "UPDATE tasks SET worker_id=?, account_id=?, driver=?, model_id=?, updated_at=? WHERE task_id=?",
                    (
                        primary_worker_info.get("worker_id"),
                        primary_worker_info.get("account_id"),
                        primary_worker_info.get("driver"),
                        primary_worker_info.get("model_id"),
                        ts,
                        task_id,
                    ),
                )
            self._settle_pending_plan_review(conn, task_id, int(turn_id), now=ts, settlement=settlement)
            conn.execute(
                "UPDATE plan_reviews SET round_no=?, counts_round=?, plan_scale=?, user_notice=? WHERE id=?",
                (round_no, counts, scale, user_notice, int(row["id"])),
            )
            return {
                "status": status,
                "round_no": round_no,
                "counts_round": counts,
                "cap": cap,
                "plan_scale": scale,
                "summary": summary,
            }

    def finalize_dual_review_turn(
        self,
        task_id: str,
        turn_id: int,
        *,
        status: AttemptStatus,
        summary: dict[str, Any],
        primary_worker_info: dict[str, Any] | None = None,
        error_code: ErrorCode | None = None,
        review_verdict: ReviewVerdict | None = None,
        plan_review_settlement: PlanReviewSettlement | None = None,
        now: float | None = None,
    ) -> bool:
        """Atomically persist the aggregated dual-review summary, turn status, and review gate verdict."""
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            cur = conn.execute(
                "UPDATE turns SET status=?, summary_json=?, error_code=?, ended_at=? "
                "WHERE task_id=? AND turn_id=? AND status IN ('starting','running','cancelling')",
                (
                    status.value,
                    json.dumps(summary, ensure_ascii=False),
                    error_code.value if error_code else None,
                    ts,
                    task_id,
                    turn_id,
                ),
            )
            if cur.rowcount != 1:
                return False
            if primary_worker_info:
                conn.execute(
                    "UPDATE tasks SET worker_id=?, account_id=?, driver=?, model_id=?, updated_at=? WHERE task_id=?",
                    (
                        primary_worker_info.get("worker_id"),
                        primary_worker_info.get("account_id"),
                        primary_worker_info.get("driver"),
                        primary_worker_info.get("model_id"),
                        ts,
                        task_id,
                    ),
                )
            if review_verdict is not None:
                self._settle_pending_review(conn, task_id, turn_id, review_verdict, ts)
            elif status != AttemptStatus.COMPLETED:
                v = ReviewVerdict.CANCELLED if status == AttemptStatus.CANCELLED else ReviewVerdict.FAILED
                self._settle_pending_review(conn, task_id, turn_id, v, ts)
            if plan_review_settlement is not None:
                self._settle_pending_plan_review(conn, task_id, turn_id, now=ts, settlement=plan_review_settlement)
            elif status != AttemptStatus.COMPLETED:
                self._settle_pending_plan_review(
                    conn,
                    task_id,
                    turn_id,
                    now=ts,
                    status="cancelled" if status == AttemptStatus.CANCELLED else "failed",
                    reason=error_code.value if error_code else status.value,
                )
            return True

    def list_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.readonly() as conn:
            rows = conn.execute(
                "SELECT t.*, tr.status AS latest_turn_status, tr.patch_sha256 AS latest_patch_sha256, "
                "tr.error_code AS latest_error_code "
                "FROM tasks t LEFT JOIN turns tr ON tr.task_id=t.task_id AND tr.turn_id=t.latest_turn_id "
                "WHERE t.parent_task_id IS NULL "
                "ORDER BY t.updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def clear_cooldowns(self, quota_scope_id: str | None = None) -> dict[str, int]:
        """Manually clear cooldowns and sticky blocks (admin recovery after false positives)."""
        with self.immediate() as conn:
            if quota_scope_id:
                c1 = conn.execute("DELETE FROM cooldowns WHERE quota_scope_id=?", (quota_scope_id,)).rowcount
                c2 = conn.execute("DELETE FROM sticky_blocks WHERE quota_scope_id=?", (quota_scope_id,)).rowcount
            else:
                c1 = conn.execute("DELETE FROM cooldowns").rowcount
                c2 = conn.execute("DELETE FROM sticky_blocks").rowcount
            return {"cleared_cooldowns": int(c1), "cleared_sticky_blocks": int(c2)}

    def verify_plan_gate_schema(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return ``(missing_tables, missing_apply_journal_columns)`` for plan-gate schema readiness."""
        with self.readonly() as conn:
            tables = {
                str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            aj_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(apply_journals)").fetchall()
            }
        missing_tables = tuple(t for t in PLAN_GATE_REQUIRED_TABLES if t not in tables)
        missing_cols = tuple(c for c in PLAN_GATE_REQUIRED_APPLY_JOURNAL_COLUMNS if c not in aj_cols)
        return missing_tables, missing_cols

    def get_plan_gate_settings(self) -> tuple[bool, str | None]:
        """Read ``(enabled, shared_rule_dictionary_path)`` from ``runtime_flags``."""
        with self.readonly() as conn:
            return _read_plan_gate_settings_from_conn(conn)

    def get_plan_gate_scheme(self) -> str:
        """Read the review scheme marker: ``legacy`` (old way) or ``triple`` (new way)."""
        with self.readonly() as conn:
            return _read_plan_gate_scheme_from_conn(conn)

    def set_plan_gate_scheme(self, scheme: str, *, now: float | None = None) -> str:
        """Write the review scheme marker; it only matters while the total switch is on."""
        if scheme not in PLAN_GATE_REVIEW_SCHEMES:
            raise ValueError(f"review scheme must be one of {PLAN_GATE_REVIEW_SCHEMES} (got {scheme!r})")
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            conn.execute(
                "INSERT INTO runtime_flags(key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (PLAN_GATE_REVIEW_SCHEME_FLAG_KEY, scheme, ts),
            )
        return scheme

    def set_plan_gate_settings(
        self,
        *,
        enabled: bool | None = None,
        shared_rule_dictionary_path: str | None | object = _UNSET,
        review_scheme: str | None = None,
        now: float | None = None,
    ) -> tuple[bool, str | None]:
        """Atomically update plan-gate ``runtime_flags`` entries and return the resulting settings."""
        ts = time.time() if now is None else now
        with self.immediate() as conn:
            if enabled is not None:
                conn.execute(
                    "INSERT INTO runtime_flags(key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (PLAN_GATE_ENABLED_FLAG_KEY, "1" if enabled else "0", ts),
                )
            if shared_rule_dictionary_path is not _UNSET:
                if shared_rule_dictionary_path is None:
                    val: str | None = None
                else:
                    val = str(shared_rule_dictionary_path).strip()
                    if not val:
                        raise ValueError("shared_rule_dictionary_path must be a non-empty string or None")
                conn.execute(
                    "INSERT INTO runtime_flags(key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (PLAN_GATE_SHARED_DICT_FLAG_KEY, val, ts),
                )
            if review_scheme is not None:
                if review_scheme not in PLAN_GATE_REVIEW_SCHEMES:
                    raise ValueError(
                        f"review scheme must be one of {PLAN_GATE_REVIEW_SCHEMES} (got {review_scheme!r})"
                    )
                conn.execute(
                    "INSERT INTO runtime_flags(key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (PLAN_GATE_REVIEW_SCHEME_FLAG_KEY, review_scheme, ts),
                )
            return _read_plan_gate_settings_from_conn(conn)
