"""T2: full-log streaming usage scanner (``log_usage.py``) and ``usage_backfill`` logic (plan §2.3 / §6 T2)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

import pytest

from agent_broker import usage_report
from agent_broker.db import BrokerDB
from agent_broker.log_usage import (
    LogUsage,
    agy_prior_baseline,
    attempt_log_path,
    run_usage_backfill,
    scan_attempt_log,
    scan_log_usage,
)


def _write_log(path: Path, events: list[Any], *, extra_lines: list[str] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(e) if not isinstance(e, str) else e for e in events]
    if extra_lines:
        lines.extend(extra_lines)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _claude_msg(mid: str | None, inp: int, cr: int, cw: int, out: int, *, text: str = "") -> dict[str, Any]:
    msg: dict[str, Any] = {
        "role": "assistant",
        "content": [{"type": "text", "text": text or "SECRET_BODY_TEXT"}],
        "usage": {
            "input_tokens": inp,
            "cache_read_input_tokens": cr,
            "cache_creation_input_tokens": cw,
            "output_tokens": out,
        },
    }
    if mid is not None:
        msg["id"] = mid
    return {"type": "assistant", "message": msg, "session_id": "s-claude"}


def _tuple(u: LogUsage | None) -> tuple[int | None, ...] | None:
    if u is None:
        return None
    return (u.input_tokens, u.cache_read_tokens, u.cache_write_tokens, u.output_tokens)


# ---------------------------------------------------------------------------
# claude
# ---------------------------------------------------------------------------


def test_claude_dedup_by_message_id_takes_last_occurrence(tmp_path: Path) -> None:
    log = _write_log(
        tmp_path / "c.log",
        [
            {"type": "system", "subtype": "init", "session_id": "s-claude", "model": "claude-opus-5-5"},
            # streaming re-sends of the same message id: only the LAST one counts
            _claude_msg("msg_1", 10, 100, 5, 1),
            _claude_msg("msg_1", 10, 100, 5, 7),
            _claude_msg("msg_2", 20, 200, 0, 3),
            _claude_msg("msg_2", 20, 200, 0, 9),
            _claude_msg("msg_2", 20, 200, 0, 11),
            # no message.id -> fallback to request_id
            {**_claude_msg(None, 1, 2, 3, 4), "request_id": "req_a"},
            {**_claude_msg(None, 1, 2, 3, 5), "request_id": "req_a"},
            # no id nor request_id -> fallback to uuid
            {**_claude_msg(None, 2, 0, 0, 2), "uuid": "u-1"},
        ],
    )
    u = scan_log_usage(log, "claude")
    assert u is not None
    assert u.source == "log_messages"
    assert u.events == 4  # msg_1, msg_2, req_a, u-1
    assert _tuple(u) == (10 + 20 + 1 + 2, 100 + 200 + 2 + 0, 5 + 0 + 3 + 0, 7 + 11 + 5 + 2)


def test_claude_result_usage_preferred_and_cross_check(tmp_path: Path) -> None:
    events = [
        _claude_msg("msg_1", 10, 1000, 50, 100),
        _claude_msg("msg_1", 10, 1000, 50, 120),
        _claude_msg("msg_2", 12, 1100, 0, 200),
        {
            "type": "result",
            "result": "SECRET_RESULT_TEXT",
            "usage": {
                "input_tokens": 22,
                "cache_read_input_tokens": 2100,
                "cache_creation_input_tokens": 50,
                "output_tokens": 330,
            },
        },
    ]
    u = scan_log_usage(_write_log(tmp_path / "a.log", events), "claude")
    assert u is not None
    assert u.source == "log_aggregate"
    assert _tuple(u) == (22, 2100, 50, 330)
    # deduped messages sum (22, 2100, 50, 320) is within 20% of result -> no mismatch flag
    assert u.usage_mismatch is False

    # Result differs from deduped sum by > 20% -> value still from result, mismatch flagged
    events_bad = events[:-1] + [
        {"type": "result", "usage": {"input_tokens": 22, "cache_read_input_tokens": 9000, "output_tokens": 330}}
    ]
    u2 = scan_log_usage(_write_log(tmp_path / "b.log", events_bad), "claude")
    assert u2 is not None and u2.source == "log_aggregate"
    assert _tuple(u2) == (22, 9000, 0, 330)
    assert u2.usage_mismatch is True


def test_claude_streams_entire_file_beyond_bounded_reader_window(tmp_path: Path) -> None:
    """A usage event buried in the middle of a >10MB log must still be counted (no head/tail truncation)."""
    log = tmp_path / "big.log"
    filler = "x" * 1023 + "\n"
    with open(log, "w", encoding="utf-8") as f:
        f.write(json.dumps(_claude_msg("head", 1, 0, 0, 1)) + "\n")
        for _ in range(6 * 1024):
            f.write(filler)
        f.write(json.dumps(_claude_msg("middle", 100, 0, 0, 50)) + "\n")
        for _ in range(6 * 1024):
            f.write(filler)
        f.write(json.dumps(_claude_msg("tail", 2, 0, 0, 2)) + "\n")
    assert log.stat().st_size > 10 * 1024 * 1024
    u = scan_log_usage(log, "claude")
    assert u is not None and u.events == 3
    assert _tuple(u) == (103, 0, 0, 53)


def test_claude_without_any_usage_returns_none(tmp_path: Path) -> None:
    log = _write_log(
        tmp_path / "n.log",
        [
            {"type": "system", "subtype": "init", "session_id": "s"},
            {"type": "assistant", "message": {"id": "m", "content": [{"type": "text", "text": "hi"}]}},
            "not json at all",
            "{broken json",
            "[1, 2, 3]",
        ],
    )
    assert scan_log_usage(log, "claude") is None


# ---------------------------------------------------------------------------
# minimax
# ---------------------------------------------------------------------------


def test_minimax_two_aggregates_never_summed(tmp_path: Path) -> None:
    turn_usage = {"inputTokens": 1000, "cacheReadTokens": 50000, "cacheWriteTokens": 10, "outputTokens": 300}
    exec_usage = {"inputTokens": 1000, "cacheReadTokens": 50000, "cacheWriteTokens": 10, "outputTokens": 300}
    log = _write_log(
        tmp_path / "m.log",
        [
            {"type": "session.started", "sessionId": "mm-1"},
            {"type": "turn.completed", "usage": turn_usage, "model": {"modelId": "MiniMax-M4"}},
            {"type": "exec.completed", "result": {"sessionId": "mm-1", "output": "SECRET", "usage": exec_usage}},
        ],
    )
    u = scan_log_usage(log, "minimax")
    assert u is not None and u.source == "log_aggregate"
    # exec.completed preferred, NEVER turn + exec
    assert _tuple(u) == (1000, 50000, 10, 300)

    # exec.completed value wins even when it differs from turn.completed
    log2 = _write_log(
        tmp_path / "m2.log",
        [
            {"type": "turn.completed", "usage": {"inputTokens": 1, "outputTokens": 1}},
            {"type": "exec.completed", "result": {"usage": {"inputTokens": 7, "cacheReadTokens": 8, "outputTokens": 9}}},
        ],
    )
    assert _tuple(scan_log_usage(log2, "minimax")) == (7, 8, 0, 9)

    # only turn.completed present (e.g. timeout before exec.completed)
    log3 = _write_log(
        tmp_path / "m3.log",
        [{"type": "exec.started"}, {"type": "turn.completed", "usage": {"inputTokens": 4, "outputTokens": 5}}],
    )
    assert _tuple(scan_log_usage(log3, "minimax")) == (4, 0, 0, 5)

    # no usage at all (timeout) -> None
    log4 = _write_log(tmp_path / "m4.log", [{"type": "exec.started"}, {"type": "item.completed"}])
    assert scan_log_usage(log4, "minimax") is None


def test_minimax_claude_harness_format_falls_back_to_claude_scan(tmp_path: Path) -> None:
    log = _write_log(
        tmp_path / "mc.log",
        [
            _claude_msg("m1", 5, 50, 0, 1),
            _claude_msg("m1", 5, 50, 0, 2),
            _claude_msg("m2", 6, 60, 0, 3),
        ],
    )
    u = scan_log_usage(log, "minimax")
    assert u is not None and u.source == "log_messages"
    assert _tuple(u) == (11, 110, 0, 5)


# ---------------------------------------------------------------------------
# codex
# ---------------------------------------------------------------------------


def test_codex_no_usage_returns_none_and_turn_completed_normalised(tmp_path: Path) -> None:
    failed = _write_log(
        tmp_path / "cx_fail.log",
        [
            {"type": "thread.started", "thread_id": "th-1"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "SECRET"}},
            {"type": "turn.failed", "error": {"message": "boom"}},
        ],
    )
    assert scan_log_usage(failed, "codex") is None

    ok = _write_log(
        tmp_path / "cx_ok.log",
        [
            {"type": "thread.started", "thread_id": "th-1"},
            {"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 30}},
        ],
    )
    u = scan_log_usage(ok, "codex")
    assert u is not None and u.source == "log_aggregate"
    # normalised through extract_attempt_tokens: uncached input = 1000 - 800
    assert _tuple(u) == (200, 800, 0, 30)


# ---------------------------------------------------------------------------
# agy
# ---------------------------------------------------------------------------


def _agy_step(idx: int, inp: int, cr: int, out: int) -> dict[str, Any]:
    return {
        "event": "step_update",
        "step_update": {
            "step_index": idx,
            "step_type": "agent_response",
            "text_delta": "SECRET_STEP_TEXT",
            "usage": {"input_tokens": inp, "cache_read_tokens": cr, "output_tokens": out, "thinking_tokens": 1},
        },
    }


def test_agy_steps_dedup_by_step_index(tmp_path: Path) -> None:
    log = _write_log(
        tmp_path / "g.log",
        [
            {"event": "init", "conversation_id": "c-1", "init": {"model": "gemini-4-neon-high"}},
            _agy_step(1, 100, 0, 5),
            _agy_step(1, 100, 0, 9),  # same step re-emitted -> last wins
            _agy_step(4, 200, 100, 7),
            {"event": "step_update", "step_update": {"step_index": 5, "text_delta": "no usage"}},
        ],
    )
    u = scan_log_usage(log, "agy")
    assert u is not None and u.source == "log_steps" and u.events == 2
    assert _tuple(u) == (300, 100, 0, 16)
    # steps are per-run deltas: prior cumulative baseline is NOT subtracted from them
    assert _tuple(scan_log_usage(log, "agy", prior_cumulative=(50, 50, 0, 5))) == (300, 100, 0, 16)


def test_agy_result_usage_preferred_with_cross_turn_diff(tmp_path: Path) -> None:
    log = _write_log(
        tmp_path / "g2.log",
        [
            _agy_step(1, 100, 0, 5),
            {
                "event": "result",
                "result": {
                    "conversation_id": "c-1",
                    "response": "SECRET_RESPONSE",
                    "usage": {"input_tokens": 1500, "cache_read_tokens": 9000, "output_tokens": 400},
                },
            },
        ],
    )
    u = scan_log_usage(log, "agy")
    assert u is not None and u.source == "log_aggregate"
    assert _tuple(u) == (1500, 9000, 0, 400)
    d = scan_log_usage(log, "agy", prior_cumulative=(1000, 9500, 0, 100))
    assert d is not None
    # negative deltas are clamped to 0
    assert _tuple(d) == (500, 0, 0, 300)


# ---------------------------------------------------------------------------
# privacy / robustness / helpers
# ---------------------------------------------------------------------------


def test_privacy_whitelist_drops_bodies(tmp_path: Path) -> None:
    log = _write_log(
        tmp_path / "p.log",
        [
            _claude_msg("m1", 1, 2, 3, 4, text="SECRET_PROMPT_TOKEN sk-ant-XXXX"),
            {"type": "result", "result": "SECRET_RESULT", "usage": {"input_tokens": 1, "output_tokens": 4}},
        ],
    )
    u = scan_log_usage(log, "claude")
    assert u is not None
    field_names = {f.name for f in dataclasses.fields(LogUsage)}
    assert field_names == {
        "input_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "output_tokens",
        "source",
        "events",
        "partial",
        "usage_mismatch",
    }
    blob = repr(u) + json.dumps(dataclasses.asdict(u))
    assert "SECRET" not in blob and "sk-ant" not in blob
    for f in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "events"):
        v = getattr(u, f)
        assert v is None or isinstance(v, int)


def test_missing_or_unreadable_log_returns_none(tmp_path: Path) -> None:
    assert scan_log_usage(tmp_path / "nope.log", "claude") is None
    assert scan_log_usage(tmp_path, "claude") is None  # directory -> OSError swallowed
    assert scan_log_usage(_write_log(tmp_path / "k.log", [{"x": 1}]), "kimi") is None


def test_scan_attempt_log_uses_runner_naming(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    p = attempt_log_path(state_dir, "t-abc", 2, "a-xyz")
    assert p == state_dir / "logs" / "t-abc_t2_a-xyz.log"
    _write_log(p, [_claude_msg("m", 1, 0, 0, 1)])
    u = scan_attempt_log(state_dir, "t-abc", 2, "a-xyz", "claude", partial=True)
    assert u is not None and u.partial is True and _tuple(u) == (1, 0, 0, 1)
    assert scan_attempt_log(state_dir, "t-abc", 3, "a-xyz", "claude") is None


def test_legacy_backfill_attempt_tokens_removed() -> None:
    assert not hasattr(usage_report, "backfill_attempt_tokens")


# ---------------------------------------------------------------------------
# usage_backfill
# ---------------------------------------------------------------------------


def _insert_attempt(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    task_id: str,
    turn_id: int,
    driver: str,
    status: str,
    tokens: tuple[int | None, int | None, int | None, int | None] = (None, None, None, None),
    ended_at: float | None,
    started_at: float,
) -> None:
    conn.execute(
        "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, quota_scope_id, "
        "model_id, pool_name, tier_name, config_generation, runner_pid, runner_start_time, lease_expires_at, "
        "started_at, ended_at, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens) "
        "VALUES (?, ?, ?, ?, 'w', 'acc', ?, 'scope', 'm', 'p', 'primary', 1, 1, '0', ?, ?, ?, ?, ?, ?, ?)",
        (attempt_id, task_id, turn_id, status, driver, started_at + 60, started_at, ended_at, *tokens),
    )


def _new_task(db: BrokerDB, now: float, turns: int = 1) -> str:
    tid, _ = db.create_task(
        role="explore", mode="read_only", prompt="p", repo_root="/r", workdir="/r", target_branch="main",
        base_oid="a" * 40, now=now,
    )
    with db.immediate() as conn:
        for t in range(2, turns + 1):
            conn.execute(
                "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES (?, ?, 'p', 'completed', ?)",
                (tid, t, now),
            )
    return tid


def _att_row(db_path: Path, aid: str) -> dict[str, Any]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return dict(conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (aid,)).fetchone())
    finally:
        conn.close()


def test_usage_backfill_marks_recorded_then_backfills_by_disk_log_and_is_idempotent(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "state.db"
    db = BrokerDB(db_path)
    now = time.time()
    very_old = now - 40 * 86400  # far older than log_retention_days: must NOT be truncated by ended_at

    t_hist = _new_task(db, now)
    t_claude = _new_task(db, now)
    t_codex = _new_task(db, now)
    t_gone = _new_task(db, now)
    t_run = _new_task(db, now)
    t_old = _new_task(db, very_old)
    with db.immediate() as conn:
        # 1. historical row with tokens AND a log on disk -> recorded/parse (never re-scanned)
        _insert_attempt(conn, attempt_id="a-hist", task_id=t_hist, turn_id=1, driver="claude", status="completed",
                        tokens=(1, 2, 0, 3), started_at=now, ended_at=now + 1)
        # 2. cancelled claude with log -> backfilled/log_messages
        _insert_attempt(conn, attempt_id="a-cl", task_id=t_claude, turn_id=1, driver="claude", status="cancelled",
                        started_at=now, ended_at=now + 1)
        # 3. codex task_failed with log but NO usage -> unknown, columns stay NULL (never 0)
        _insert_attempt(conn, attempt_id="a-cx", task_id=t_codex, turn_id=1, driver="codex", status="failed",
                        started_at=now, ended_at=now + 1)
        # 4. log already GC'd -> unknown/log_missing
        _insert_attempt(conn, attempt_id="a-gone", task_id=t_gone, turn_id=1, driver="claude", status="failed",
                        started_at=now, ended_at=now + 1)
        # 5. still running -> untouched
        _insert_attempt(conn, attempt_id="a-run", task_id=t_run, turn_id=1, driver="claude", status="running",
                        started_at=now, ended_at=None)
        # 6. very old ended attempt whose log is still on disk -> backfilled (no ended_at cutoff)
        _insert_attempt(conn, attempt_id="a-old", task_id=t_old, turn_id=1, driver="minimax", status="failed",
                        started_at=very_old, ended_at=very_old + 5)

    _write_log(attempt_log_path(state_dir, t_hist, 1, "a-hist"), [_claude_msg("h", 999, 0, 0, 999)])
    _write_log(
        attempt_log_path(state_dir, t_claude, 1, "a-cl"),
        [_claude_msg("m1", 10, 100, 1, 5), _claude_msg("m1", 10, 100, 1, 6), _claude_msg("m2", 20, 200, 0, 7)],
    )
    _write_log(attempt_log_path(state_dir, t_codex, 1, "a-cx"), [{"type": "turn.failed"}])
    _write_log(attempt_log_path(state_dir, t_run, 1, "a-run"), [_claude_msg("r", 5, 0, 0, 5)])
    _write_log(
        attempt_log_path(state_dir, t_old, 1, "a-old"),
        [{"type": "exec.completed", "result": {"usage": {"inputTokens": 3, "cacheReadTokens": 4, "outputTokens": 5}}}],
    )

    res = run_usage_backfill(db, state_dir)
    assert res["recorded"] == 1
    assert res["backfilled"] == 2
    assert res["unknown"] == 1
    assert res["log_missing"] == 1

    h = _att_row(db_path, "a-hist")
    assert (h["token_status"], h["token_source"]) == ("recorded", "parse")
    assert (h["input_tokens"], h["cache_read_tokens"], h["cache_write_tokens"], h["output_tokens"]) == (1, 2, 0, 3)

    c = _att_row(db_path, "a-cl")
    assert (c["token_status"], c["token_source"]) == ("backfilled", "log_messages")
    assert (c["input_tokens"], c["cache_read_tokens"], c["cache_write_tokens"], c["output_tokens"]) == (30, 300, 1, 13)
    assert c["log_path"] == str(attempt_log_path(state_dir, t_claude, 1, "a-cl"))

    x = _att_row(db_path, "a-cx")
    assert x["token_status"] == "unknown"
    assert (x["input_tokens"], x["cache_read_tokens"], x["cache_write_tokens"], x["output_tokens"]) == (
        None, None, None, None,
    )

    g = _att_row(db_path, "a-gone")
    assert (g["token_status"], g["token_source"]) == ("unknown", "log_missing")
    assert g["input_tokens"] is None and g["output_tokens"] is None

    r = _att_row(db_path, "a-run")
    assert r["token_status"] is None and r["input_tokens"] is None

    o = _att_row(db_path, "a-old")
    assert (o["token_status"], o["token_source"]) == ("backfilled", "log_aggregate")
    assert (o["input_tokens"], o["cache_read_tokens"], o["output_tokens"]) == (3, 4, 5)

    snapshot = {aid: _att_row(db_path, aid) for aid in ("a-hist", "a-cl", "a-cx", "a-gone", "a-run", "a-old")}
    # Re-running is a no-op (idempotent: WHERE token_status IS NULL)
    res2 = run_usage_backfill(db, state_dir)
    assert res2 == {"recorded": 0, "backfilled": 0, "unknown": 0, "log_missing": 0}
    for aid, row in snapshot.items():
        assert _att_row(db_path, aid) == row


def test_usage_backfill_agy_cross_turn_diff_includes_failed_turns(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "state.db"
    db = BrokerDB(db_path)
    now = time.time()
    tid = _new_task(db, now, turns=3)
    with db.immediate() as conn:
        # turn 1 completed & recorded via parse (session cumulative == turn delta for turn 1)
        _insert_attempt(conn, attempt_id="g1", task_id=tid, turn_id=1, driver="agy", status="completed",
                        tokens=(1000, 5000, 0, 100), started_at=now, ended_at=now + 1)
        # turn 2 failed (timeout) with cumulative result.usage in its log
        _insert_attempt(conn, attempt_id="g2", task_id=tid, turn_id=2, driver="agy", status="failed",
                        started_at=now + 2, ended_at=now + 3)
        # turn 3 failed too (429) with a larger cumulative result.usage
        _insert_attempt(conn, attempt_id="g3", task_id=tid, turn_id=3, driver="agy", status="failed",
                        started_at=now + 4, ended_at=now + 5)

    def _agy_result(inp: int, cr: int, out: int) -> list[dict[str, Any]]:
        return [{"event": "result", "result": {"usage": {"input_tokens": inp, "cache_read_tokens": cr, "output_tokens": out}}}]

    _write_log(attempt_log_path(state_dir, tid, 2, "g2"), _agy_result(1600, 9000, 180))
    _write_log(attempt_log_path(state_dir, tid, 3, "g3"), _agy_result(2000, 15000, 300))

    res = run_usage_backfill(db, state_dir)
    assert res["backfilled"] == 2 and res["recorded"] == 1
    g2 = _att_row(db_path, "g2")
    assert (g2["input_tokens"], g2["cache_read_tokens"], g2["output_tokens"]) == (600, 4000, 80)
    g3 = _att_row(db_path, "g3")
    # baseline = turn1 (recorded) + turn2 (backfilled failed turn) -> no double counting
    assert (g3["input_tokens"], g3["cache_read_tokens"], g3["output_tokens"]) == (400, 6000, 120)

    with db.readonly() as conn:
        assert agy_prior_baseline(conn, tid, 3) == (1600, 9000, 0, 180)
        assert agy_prior_baseline(conn, tid, 4) == (2000, 15000, 0, 300)
        assert agy_prior_baseline(conn, tid, 1) is None


def test_agy_prior_baseline_counts_recorded_and_backfilled_failed_rounds(tmp_path: Path) -> None:
    db = BrokerDB(tmp_path / "state.db")
    now = time.time()
    tid = _new_task(db, now, turns=4)
    with db.immediate() as conn:
        _insert_attempt(conn, attempt_id="b1", task_id=tid, turn_id=1, driver="agy", status="completed",
                        tokens=(10, 20, 0, 30), started_at=now, ended_at=now)
        _insert_attempt(conn, attempt_id="b2", task_id=tid, turn_id=2, driver="agy", status="failed",
                        tokens=(1, 2, 0, 3), started_at=now, ended_at=now)
        _insert_attempt(conn, attempt_id="b3", task_id=tid, turn_id=3, driver="agy", status="failed",
                        tokens=(100, 200, 0, 300), started_at=now, ended_at=now)
        conn.execute("UPDATE attempts SET token_status='backfilled' WHERE attempt_id='b2'")
        # b3 failed with token_status NULL (never landed through new paths) -> NOT part of baseline
    with db.readonly() as conn:
        assert agy_prior_baseline(conn, tid, 4) == (11, 22, 0, 33)
        assert agy_prior_baseline(conn, tid, 2) == (10, 20, 0, 30)


@pytest.mark.parametrize("driver", ["claude", "minimax", "codex", "agy"])
def test_scanner_never_returns_zero_filled_usage_for_empty_logs(tmp_path: Path, driver: str) -> None:
    log = _write_log(tmp_path / f"{driver}.log", [{"type": "noop"}, {"event": "noop"}])
    assert scan_log_usage(log, driver) is None
