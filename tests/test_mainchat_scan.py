"""T4: read-only incremental main-chat usage scanner (``mainchat.py``, plan §2.4 / §6 T4)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
from typing import Any

import pytest

from agent_broker.db import BrokerDB
from agent_broker.mainchat import (
    MainChatScanResult,
    collect_broker_session_ids,
    scan_main_chat,
)

SECRET = "SECRET_BODY_TEXT_DO_NOT_STORE"
T0 = 1_797_000_000.0  # fixed epoch for deterministic hour buckets
HOUR = 3600


def _bucket(ts: float) -> int:
    return int(ts // HOUR) * HOUR


def _iso(ts: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.state_dir = tmp_path / "state"
        (self.state_dir / "logs").mkdir(parents=True)
        self.db = BrokerDB(self.state_dir / "state.db")
        self.mcode_db = tmp_path / "mcode" / "runtime-state.sqlite"
        self.claude_dir = tmp_path / "claude" / "projects"
        self.codex_dir = tmp_path / "codex" / "sessions"
        self.agy_dir = tmp_path / "agy"
        self._tseq = 0

    # ---- broker state -------------------------------------------------
    def add_task(self, session_id: str | None, *, summary_sid: str | None = None) -> str:
        self._tseq += 1
        tid = f"t-{self._tseq:04d}"
        with self.db.immediate() as c:
            c.execute(
                "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, session_id, "
                "created_at, updated_at) VALUES (?, 'explore', 'read_only', '/r', '/r', 'main', 'abc', ?, 1.0, 1.0)",
                (tid, session_id),
            )
            summary = json.dumps({"session_id": summary_sid, "summary": SECRET}) if summary_sid else None
            c.execute(
                "INSERT INTO turns(task_id, turn_id, prompt, status, summary_json, created_at) "
                "VALUES (?, 1, ?, 'completed', ?, 1.0)",
                (tid, SECRET, summary),
            )
        return tid

    def add_attempt(self, tid: str, *, status: str, driver: str, started_at: float) -> str:
        aid = f"a-{tid}-{status}-{driver}"
        with self.db.immediate() as c:
            c.execute(
                "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, "
                "quota_scope_id, model_id, pool_name, tier_name, config_generation, runner_pid, runner_start_time, "
                "lease_expires_at, started_at) VALUES (?, ?, 1, ?, 'w', 'acc', ?, 's', 'm', 'p', 'primary', 1, 1, "
                "'0', 0.0, ?)",
                (aid, tid, status, driver, started_at),
            )
        return aid

    def set_attempt_status(self, aid: str, status: str) -> None:
        with self.db.immediate() as c:
            c.execute("UPDATE attempts SET status=? WHERE attempt_id=?", (status, aid))

    def write_log(self, name: str, events: list[Any]) -> Path:
        p = self.state_dir / "logs" / name
        p.write_text("\n".join(e if isinstance(e, str) else json.dumps(e) for e in events) + "\n", encoding="utf-8")
        return p

    # ---- mcode ---------------------------------------------------------
    def mcode_rows(self, rows: list[dict[str, Any]]) -> None:
        self.mcode_db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.mcode_db)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS local_runtime_token_usage (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "session_id TEXT, agent_name TEXT, framework_type TEXT, turn_id TEXT, model TEXT, ts INTEGER, "
                "input_tokens INTEGER, output_tokens INTEGER, reasoning_tokens INTEGER, cache_read_tokens INTEGER, "
                "cache_write_tokens INTEGER, cost_usd REAL, raw TEXT)"
            )
            for r in rows:
                conn.execute(
                    "INSERT INTO local_runtime_token_usage(session_id, agent_name, framework_type, turn_id, model, ts, "
                    "input_tokens, output_tokens, reasoning_tokens, cache_read_tokens, cache_write_tokens, cost_usd, raw) "
                    "VALUES (?, ?, 'fw', 'turn', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        r["sid"],
                        r.get("agent", "mavis"),
                        r.get("model", "minimax/MiniMax-M4"),
                        int(r["ts"] * 1000),  # mcode stores epoch milliseconds
                        r.get("inp", 10),
                        r.get("out", 2),
                        r.get("reason", 1),
                        r.get("cr", 100),
                        r.get("cw", 5),
                        r.get("cost", 0.01),
                        json.dumps({"prompt": SECRET}),
                    ),
                )
            conn.commit()
        finally:
            conn.close()

    # ---- scan ------------------------------------------------------------
    def scan(self, **kw: Any) -> MainChatScanResult:
        kw.setdefault("state_dir", self.state_dir)
        kw.setdefault("mcode_db_path", self.mcode_db)
        kw.setdefault("claude_dir", self.claude_dir)
        kw.setdefault("codex_dir", self.codex_dir)
        kw.setdefault("agy_dir", self.agy_dir)
        kw.setdefault("now", T0 + 10 * HOUR)
        return scan_main_chat(self.db, **kw)

    def rows(self, source: str | None = None) -> list[dict[str, Any]]:
        with self.db.readonly() as c:
            q = "SELECT * FROM main_chat_usage_hourly"
            args: tuple[Any, ...] = ()
            if source:
                q += " WHERE source=?"
                args = (source,)
            return [dict(r) for r in c.execute(q + " ORDER BY hour_bucket, scope_key, model, origin", args)]

    def totals(self, source: str) -> dict[str, int]:
        with self.db.readonly() as c:
            r = c.execute(
                "SELECT COALESCE(SUM(input_tokens),0) i, COALESCE(SUM(cache_read_tokens),0) cr, "
                "COALESCE(SUM(cache_write_tokens),0) cw, COALESCE(SUM(output_tokens),0) o, "
                "COALESCE(SUM(reasoning_tokens),0) r, COALESCE(SUM(events),0) e "
                "FROM main_chat_usage_hourly WHERE source=?",
                (source,),
            ).fetchone()
            return dict(r)

    def cursor(self, source: str) -> Any:
        with self.db.readonly() as c:
            r = c.execute("SELECT cursor FROM main_chat_scan_state WHERE source=?", (source,)).fetchone()
            return json.loads(r["cursor"]) if r and r["cursor"] else None

    def clear_cursor(self, source: str) -> None:
        with self.db.immediate() as c:
            c.execute("DELETE FROM main_chat_scan_state WHERE source=?", (source,))


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def _claude_line(
    mid: str | None,
    *,
    sid: str = "main-sess-1",
    model: str = "claude-opus-5-5",
    ts: float = T0,
    inp: int = 3,
    cr: int = 100,
    cw: int = 10,
    out: int = 7,
    sidechain: bool = False,
    request_id: str | None = None,
) -> str:
    msg: dict[str, Any] = {
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": SECRET}],
        "usage": {
            "input_tokens": inp,
            "cache_read_input_tokens": cr,
            "cache_creation_input_tokens": cw,
            "output_tokens": out,
        },
    }
    if mid is not None:
        msg["id"] = mid
    ev: dict[str, Any] = {
        "type": "assistant",
        "sessionId": sid,
        "isSidechain": sidechain,
        "timestamp": _iso(ts),
        "uuid": f"u-{mid}-{ts}",
        "cwd": f"/home/{SECRET}",
        "message": msg,
    }
    if request_id:
        ev["requestId"] = request_id
    return json.dumps(ev)


def _claude_user_line(sid: str = "main-sess-1") -> str:
    return json.dumps(
        {"type": "user", "sessionId": sid, "timestamp": _iso(T0), "message": {"role": "user", "content": SECRET}}
    )


def _codex_file(
    path: Path,
    *,
    sid: str = "codex-main-1",
    model: str = "gpt-5-codex",
    events: list[tuple[float, dict[str, int]]] | None = None,
    trailing: str = "",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[dict[str, Any]] = [
        {
            "timestamp": _iso(T0 - 5),
            "type": "session_meta",
            "ordinal": 0,
            "payload": {"id": sid, "cwd": "/x", "base_instructions": {"text": SECRET * 20}},
        },
        {"timestamp": _iso(T0 - 4), "type": "turn_context", "ordinal": 1, "payload": {"model": model, "cwd": "/x"}},
        {
            "timestamp": _iso(T0 - 3),
            "type": "response_item",
            "ordinal": 2,
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": SECRET}]},
        },
    ]
    total = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
    ordinal = 3
    for ts, last in events or []:
        for k in total:
            total[k] += last.get(k, 0) * 1000  # deliberately huge/cumulative: must never be used
        lines.append(
            {
                "timestamp": _iso(ts),
                "type": "token_usage_record",  # duplicate carrier of the same usage: must never be added
                "ordinal": ordinal,
                "payload": {"session_id": sid, "usage": dict(last)},
            }
        )
        ordinal += 1
        lines.append(
            {
                "timestamp": _iso(ts),
                "type": "event_msg",
                "ordinal": ordinal,
                "payload": {
                    "type": "token_count",
                    "info": {"last_token_usage": dict(last), "total_token_usage": dict(total)},
                    "rate_limits": {},
                },
            }
        )
        ordinal += 1
    text = "\n".join(json.dumps(x) for x in lines) + "\n" + trailing
    path.write_text(text, encoding="utf-8")
    return path


def _usage(inp: int, cached: int, out: int, reason: int = 0) -> dict[str, int]:
    return {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": 0,
        "output_tokens": out,
        "reasoning_output_tokens": reason,
        "total_tokens": inp + out,
    }


# ---------------------------------------------------------------------------
# broker session set S (three-way union)
# ---------------------------------------------------------------------------


def test_broker_session_set_is_three_way_union(env: Env) -> None:
    env.add_task("sess-from-tasks")
    env.add_task(None, summary_sid="sess-from-turn-summary")
    # claude worker hit 429 before tasks.session_id was ever written back
    env.write_log(
        "t-9_t1_a-429.log",
        [
            {"type": "system", "subtype": "init", "session_id": "sess-claude-429", "model": "m", "cwd": SECRET},
            {"type": "assistant", "message": {"content": SECRET}},
        ],
    )
    # codex worker timed out (no turn.completed): thread id only in the init event
    env.write_log("t-8_t1_a-timeout.log", [{"type": "thread.started", "thread_id": "sess-codex-timeout"}])
    env.write_log("t-7_t1_a-mm.log", ["not json", {"type": "init", "sessionId": "mvs_minimax"}])
    env.write_log("t-6_t1_a-agy.log", [{"type": "init", "conversation_id": "agy-conv-1"}])
    # stderr logs are never treated as init sources
    (env.state_dir / "logs" / "t-5_t1_a-x.err.log").write_text(
        json.dumps({"session_id": "from-stderr"}) + "\n", encoding="utf-8"
    )
    s = collect_broker_session_ids(env.db, env.state_dir)
    assert {
        "sess-from-tasks",
        "sess-from-turn-summary",
        "sess-claude-429",
        "sess-codex-timeout",
        "mvs_minimax",
        "agy-conv-1",
    } <= s
    assert "from-stderr" not in s
    assert SECRET not in "".join(s)


def test_broker_session_set_tolerates_missing_logs_dir(env: Env, tmp_path: Path) -> None:
    env.add_task("only-task")
    s = collect_broker_session_ids(env.db, tmp_path / "no-such-state")
    assert s == {"only-task"}


# ---------------------------------------------------------------------------
# mcode
# ---------------------------------------------------------------------------


def test_mcode_excludes_broker_sessions_and_classifies_origin(env: Env) -> None:
    env.add_task("broker-task-sess")
    env.write_log("t-1_t1_a-1.log", [{"type": "init", "sessionId": "broker-log-sess"}])
    env.mcode_rows(
        [
            {"sid": "broker-task-sess", "ts": T0, "inp": 1000},
            {"sid": "broker-log-sess", "ts": T0, "inp": 2000},
            {"sid": "broker-task-sess", "ts": T0, "agent": "explore", "inp": 3000},
            {"sid": "main-1", "ts": T0, "inp": 10, "out": 2, "reason": 1, "cr": 100, "cw": 5, "cost": 0.25},
            {"sid": "main-1", "ts": T0 + 60, "inp": 20, "out": 4, "reason": 2, "cr": 200, "cw": 6, "cost": 0.5},
            {"sid": "main-2", "ts": T0 + HOUR, "agent": "explore", "inp": 7, "out": 1, "cost": None},
            {"sid": "main-2", "ts": T0 + HOUR, "agent": "worker", "inp": 8, "out": 1, "cost": 0.1},
        ]
    )
    res = env.scan(sources=("mcode",))
    st = res.sources["mcode"]
    assert st.status == "ok"
    assert st.events_excluded_broker == 3
    assert st.events_ingested == 4
    rows = env.rows("mcode")
    assert {r["scope_key"] for r in rows} == {"minimax:default"}
    main = [r for r in rows if r["origin"] == "main_chat"]
    assert len(main) == 1
    m = main[0]
    assert m["hour_bucket"] == _bucket(T0)
    assert m["model"] == "minimax/MiniMax-M4"
    assert (m["input_tokens"], m["output_tokens"], m["reasoning_tokens"]) == (30, 6, 3)
    assert (m["cache_read_tokens"], m["cache_write_tokens"], m["events"]) == (300, 11, 2)
    assert m["cost_usd"] == pytest.approx(0.75)
    sub = [r for r in rows if r["origin"] == "native_subagent"]
    assert len(sub) == 1 and sub[0]["hour_bucket"] == _bucket(T0 + HOUR)
    assert sub[0]["input_tokens"] == 15 and sub[0]["events"] == 2
    assert sub[0]["cost_usd"] == pytest.approx(0.1)
    # broker token amounts never leak into the main-chat table
    assert all(r["input_tokens"] < 1000 for r in rows)


def test_mcode_inflight_watermark_never_passes_running_minimax_task(env: Env) -> None:
    tid = env.add_task(None)
    started = T0 + 600
    aid = env.add_attempt(tid, status="running", driver="minimax", started_at=started)
    # unrelated running claude attempt must not hold the mcode watermark
    env.add_attempt(env.add_task(None), status="running", driver="claude", started_at=T0 - 9999)
    env.mcode_rows(
        [
            {"sid": "main-1", "ts": T0, "inp": 1},  # id 1: settled
            {"sid": "main-1", "ts": started - 120, "inp": 2},  # id 2: settled (< started-60)
            {"sid": "inflight-sess", "ts": started - 30, "inp": 400},  # id 3: inside safety margin
            {"sid": "inflight-sess", "ts": started + 5, "inp": 500},  # id 4: in-flight broker run
            {"sid": "main-1", "ts": started + 10, "inp": 4},  # id 5: after in-flight start -> wait
        ]
    )
    env.scan(sources=("mcode",))
    assert env.cursor("mcode")["last_id"] == 2
    assert env.totals("mcode")["i"] == 3

    # re-scan while still in flight: nothing new, cursor stays
    env.scan(sources=("mcode",))
    assert env.cursor("mcode")["last_id"] == 2
    assert env.totals("mcode")["i"] == 3

    # broker run ends and writes its session id back -> rows 3/4 excluded, row 5 ingested
    with env.db.immediate() as c:
        c.execute("UPDATE tasks SET session_id='inflight-sess' WHERE task_id=?", (tid,))
    env.set_attempt_status(aid, "completed")
    res = env.scan(sources=("mcode",))
    assert env.cursor("mcode")["last_id"] == 5
    assert env.totals("mcode")["i"] == 7
    assert res.sources["mcode"].events_excluded_broker == 2


def test_mcode_starting_attempt_also_holds_watermark(env: Env) -> None:
    env.add_attempt(env.add_task(None), status="starting", driver="minimax", started_at=T0)
    env.mcode_rows([{"sid": "a", "ts": T0 - 3600}, {"sid": "b", "ts": T0 - 10}])
    env.scan(sources=("mcode",))
    assert env.cursor("mcode")["last_id"] == 1


def test_mcode_no_inflight_advances_to_max_id_and_rerun_is_idempotent(env: Env) -> None:
    env.mcode_rows([{"sid": "m", "ts": T0 + i} for i in range(5)])
    env.scan(sources=("mcode",))
    assert env.cursor("mcode")["last_id"] == 5
    before = env.totals("mcode")
    env.scan(sources=("mcode",))
    assert env.totals("mcode") == before
    env.mcode_rows([{"sid": "m", "ts": T0 + 99, "inp": 1}])
    env.scan(sources=("mcode",))
    assert env.cursor("mcode")["last_id"] == 6
    assert env.totals("mcode")["e"] == before["e"] + 1


def test_mcode_source_opened_read_only_and_unchanged(env: Env) -> None:
    env.mcode_rows([{"sid": "m", "ts": T0}])
    digest = hashlib.sha256(env.mcode_db.read_bytes()).hexdigest()
    os.chmod(env.mcode_db, 0o444)
    try:
        res = env.scan(sources=("mcode",))
    finally:
        os.chmod(env.mcode_db, 0o644)
    assert res.sources["mcode"].status == "ok"
    assert hashlib.sha256(env.mcode_db.read_bytes()).hexdigest() == digest


def test_mcode_missing_source_is_reported_not_raised(env: Env) -> None:
    res = env.scan(sources=("mcode",))
    assert res.sources["mcode"].status == "missing"
    assert env.rows("mcode") == []


# ---------------------------------------------------------------------------
# claude
# ---------------------------------------------------------------------------


def _claude_file(env: Env, name: str = "proj/s1.jsonl") -> Path:
    p = env.claude_dir / name
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def test_claude_active_append_and_half_line_not_consumed(env: Env) -> None:
    p = _claude_file(env)
    full = [_claude_user_line(), _claude_line("m1", out=1), _claude_line("m2", out=2)]
    half = _claude_line("m3", out=4)
    head = "\n".join(full) + "\n"
    p.write_text(head + half[: len(half) // 2], encoding="utf-8")

    env.scan(sources=("claude",))
    assert env.totals("claude")["o"] == 3
    cur = env.cursor("claude")["files"][str(p)]
    assert cur["offset"] == len(head.encode("utf-8"))
    assert cur["inode"] == p.stat().st_ino

    # writer finishes the half line and appends another one
    with open(p, "a", encoding="utf-8") as f:
        f.write(half[len(half) // 2 :] + "\n" + _claude_line("m4", out=8) + "\n")
    env.scan(sources=("claude",))
    t = env.totals("claude")
    assert t["o"] == 1 + 2 + 4 + 8
    assert t["e"] == 4
    assert env.cursor("claude")["files"][str(p)]["offset"] == p.stat().st_size


def test_claude_rerun_and_cursor_loss_never_double_count(env: Env) -> None:
    p = _claude_file(env)
    p.write_text("\n".join([_claude_line("m1"), _claude_line("m2")]) + "\n", encoding="utf-8")
    env.scan(sources=("claude",))
    first = env.totals("claude")
    assert first["e"] == 2
    env.scan(sources=("claude",))
    assert env.totals("claude") == first
    # cursor lost -> whole file re-read, global seen_ids prevents double counting
    env.clear_cursor("claude")
    res = env.scan(sources=("claude",))
    assert env.totals("claude") == first
    assert res.sources["claude"].events_duplicate == 2


def test_claude_resume_copy_in_other_file_dedups_globally(env: Env) -> None:
    a = _claude_file(env, "proj/a.jsonl")
    a.write_text(_claude_line("m1", sid="sess-a") + "\n", encoding="utf-8")
    env.scan(sources=("claude",))
    # --resume copies history into a new session file with a different sessionId
    b = _claude_file(env, "proj/b.jsonl")
    b.write_text(
        _claude_line("m1", sid="sess-b") + "\n" + _claude_line("m2", sid="sess-b", out=50) + "\n", encoding="utf-8"
    )
    env.scan(sources=("claude",))
    t = env.totals("claude")
    assert t["e"] == 2
    assert t["o"] == 7 + 50


def test_claude_streaming_repeats_count_once_last_wins(env: Env) -> None:
    p = _claude_file(env)
    p.write_text(
        "\n".join([_claude_line("m1", out=1), _claude_line("m1", out=5), _claude_line(None, request_id="req-1", out=9)])
        + "\n",
        encoding="utf-8",
    )
    env.scan(sources=("claude",))
    t = env.totals("claude")
    assert t["e"] == 2
    assert t["o"] == 5 + 9
    with env.db.readonly() as c:
        ids = {r["dedup_id"] for r in c.execute("SELECT dedup_id FROM main_chat_seen_ids WHERE source='claude'")}
    assert ids == {"m1", "req-1"}  # message.id or requestId, never prefixed with sessionId


def test_claude_inode_change_or_truncation_resets_offset(env: Env) -> None:
    p = _claude_file(env)
    p.write_text(_claude_line("m1") + "\n" + _claude_line("m2") + "\n", encoding="utf-8")
    env.scan(sources=("claude",))
    # rewrite as a new file (new inode) that is SHORTER than the old offset
    tmp = p.with_suffix(".new")
    tmp.write_text(_claude_line("m3", out=11) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    env.scan(sources=("claude",))
    t = env.totals("claude")
    assert t["e"] == 3 and t["o"] == 7 + 7 + 11
    assert env.cursor("claude")["files"][str(p)]["offset"] == p.stat().st_size


def test_claude_fable_writes_single_fable_bucket_only(env: Env) -> None:
    p = _claude_file(env)
    p.write_text(
        "\n".join(
            [
                _claude_line("f1", model="claude-fable-5-2", out=10),
                _claude_line("f2", model="claude-fable-5-1", out=20),
                _claude_line("o1", model="claude-opus-5-5", out=1),
                _claude_line("h1", model="claude-haiku-5-5", out=2),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    env.scan(sources=("claude",))
    rows = env.rows("claude")
    fable_rows = [r for r in rows if r["model"].startswith("claude-fable")]
    assert len(fable_rows) == 2  # one per model, never duplicated across scopes
    assert {r["scope_key"] for r in fable_rows} == {"claude:fable"}
    assert {r["scope_key"] for r in rows if not r["model"].startswith("claude-fable")} == {"claude:default"}
    # cross-scope sum equals raw total exactly once (no double write)
    assert sum(r["output_tokens"] for r in rows) == 10 + 20 + 1 + 2
    assert sum(r["events"] for r in rows) == 4


def test_claude_excludes_broker_sessions_and_marks_sidechain(env: Env) -> None:
    env.add_task("broker-claude")
    env.write_log("t-1_t1_a.log", [{"type": "system", "subtype": "init", "session_id": "broker-429"}])
    p = _claude_file(env)
    p.write_text(
        "\n".join(
            [
                _claude_line("b1", sid="broker-claude", out=1000),
                _claude_line("b2", sid="broker-429", out=1000),
                _claude_line("s1", sidechain=True, out=3),
                _claude_line("m1", out=4),
                "{broken json",
                _claude_user_line(),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    res = env.scan(sources=("claude",))
    st = res.sources["claude"]
    assert st.events_excluded_broker == 2
    assert st.native_subagent_events == 1
    rows = env.rows("claude")
    by_origin = {r["origin"]: r for r in rows}
    assert by_origin["native_subagent"]["output_tokens"] == 3
    assert by_origin["main_chat"]["output_tokens"] == 4
    assert by_origin["main_chat"]["hour_bucket"] == _bucket(T0)
    assert by_origin["main_chat"]["cost_usd"] is None
    assert env.cursor("claude")["files"][str(p)]["offset"] == p.stat().st_size


def test_claude_nested_subagent_files_and_max_files(env: Env) -> None:
    for i in range(3):
        _claude_file(env, f"proj{i}/sess/subagents/agent-{i}.jsonl").write_text(
            _claude_line(f"x{i}", sidechain=True) + "\n", encoding="utf-8"
        )
    res = env.scan(sources=("claude",), max_files=2)
    assert res.sources["claude"].files_scanned == 2
    assert env.totals("claude")["e"] == 2
    env.scan(sources=("claude",), max_files=2)
    assert env.totals("claude")["e"] == 3


# ---------------------------------------------------------------------------
# codex
# ---------------------------------------------------------------------------


def test_codex_uses_last_token_usage_only_never_total(env: Env) -> None:
    p = _codex_file(
        env.codex_dir / "2026/12/12/rollout-a.jsonl",
        events=[(T0, _usage(1000, 600, 50, 10)), (T0 + 30, _usage(2000, 1500, 70, 0))],
    )
    res = env.scan(sources=("codex",))
    assert res.sources["codex"].status == "ok"
    rows = env.rows("codex")
    assert len(rows) == 1
    r = rows[0]
    assert (r["scope_key"], r["model"], r["origin"]) == ("codex:default", "gpt-5-codex", "main_chat")
    # input is stored uncached (input - cached), cache_read = cached
    assert r["input_tokens"] == (1000 - 600) + (2000 - 1500)
    assert r["cache_read_tokens"] == 600 + 1500
    assert r["output_tokens"] == 50 + 70
    assert r["reasoning_tokens"] == 10
    assert r["events"] == 2
    assert r["cost_usd"] is None
    assert env.cursor("codex")["files"][str(p)]["offset"] == p.stat().st_size


def test_codex_dedup_key_hashes_first_512_bytes_and_survives_cursor_loss(env: Env) -> None:
    p = _codex_file(env.codex_dir / "2026/12/12/rollout-b.jsonl", events=[(T0, _usage(100, 0, 5))])
    env.scan(sources=("codex",))
    prefix = hashlib.sha256(p.read_bytes()[:512]).hexdigest()[:16]
    with env.db.readonly() as c:
        ids = [r["dedup_id"] for r in c.execute("SELECT dedup_id FROM main_chat_seen_ids WHERE source='codex'")]
    assert len(ids) == 1 and ids[0].startswith(prefix)
    # append: first 512 bytes unchanged -> same prefix, only new event counted
    with open(p, "a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "timestamp": _iso(T0 + 60),
                    "type": "event_msg",
                    "ordinal": 99,
                    "payload": {"type": "token_count", "info": {"last_token_usage": _usage(10, 0, 1)}},
                }
            )
            + "\n"
        )
    env.scan(sources=("codex",))
    assert env.totals("codex")["e"] == 2
    # cursor lost + file copied to a new inode: global keys prevent double counting
    env.clear_cursor("codex")
    cp = p.with_name("copy.tmp")
    shutil.copyfile(p, cp)
    os.replace(cp, p)
    res = env.scan(sources=("codex",))
    assert env.totals("codex")["e"] == 2
    assert env.totals("codex")["o"] == 6
    assert res.sources["codex"].events_duplicate == 2


def test_codex_half_line_and_incremental_session_context(env: Env) -> None:
    env.write_log("t-1_t1_a.log", [{"type": "thread.started", "thread_id": "codex-broker"}])
    half = json.dumps(
        {
            "timestamp": _iso(T0 + 90),
            "type": "event_msg",
            "ordinal": 50,
            "payload": {"type": "token_count", "info": {"last_token_usage": _usage(40, 0, 4)}},
        }
    )
    p = _codex_file(
        env.codex_dir / "2026/12/12/rollout-c.jsonl",
        events=[(T0, _usage(10, 0, 1))],
        trailing=half[:20],
    )
    env.scan(sources=("codex",))
    assert env.totals("codex")["o"] == 1
    assert env.cursor("codex")["files"][str(p)]["offset"] == p.stat().st_size - 20
    with open(p, "a", encoding="utf-8") as f:
        f.write(half[20:] + "\n")
    env.scan(sources=("codex",))
    # session id + model remembered across incremental reads that start mid-file
    rows = env.rows("codex")
    assert sum(r["output_tokens"] for r in rows) == 5
    assert {r["model"] for r in rows} == {"gpt-5-codex"}

    # broker codex session (thread id seen in a broker log) is dropped entirely
    _codex_file(env.codex_dir / "2026/12/12/rollout-d.jsonl", sid="codex-broker", events=[(T0, _usage(9, 0, 900))])
    res = env.scan(sources=("codex",))
    assert res.sources["codex"].events_excluded_broker == 1
    assert sum(r["output_tokens"] for r in env.rows("codex")) == 5


# ---------------------------------------------------------------------------
# agy
# ---------------------------------------------------------------------------


def test_agy_missing_dir_is_field_missing_no_writes(env: Env) -> None:
    res = env.scan(sources=("agy",))
    assert res.sources["agy"].status == "field_missing"
    assert env.rows("agy") == []
    assert env.cursor("agy") is None


def test_agy_without_per_event_usage_is_field_missing(env: Env) -> None:
    (env.agy_dir / "conversations").mkdir(parents=True)
    (env.agy_dir / "conversations" / "abc.db").write_bytes(b"\x00binary")
    (env.agy_dir / "cli.log").write_text(f"log line {SECRET}\n", encoding="utf-8")
    (env.agy_dir / "brain").mkdir()
    (env.agy_dir / "brain" / "x.jsonl").write_text(json.dumps({"text": SECRET}) + "\n", encoding="utf-8")
    res = env.scan(sources=("agy",))
    assert res.sources["agy"].status == "field_missing"
    assert env.rows("agy") == []


# ---------------------------------------------------------------------------
# cross-cutting: write boundary, privacy, source selection
# ---------------------------------------------------------------------------


def _populate_all(env: Env) -> None:
    env.add_task("broker-x")
    env.add_attempt(env.add_task(None), status="completed", driver="minimax", started_at=T0 - 99)
    env.mcode_rows([{"sid": "main-m", "ts": T0}, {"sid": "broker-x", "ts": T0}])
    _claude_file(env).write_text(
        "\n".join([_claude_user_line(), _claude_line("m1"), _claude_line("bx", sid="broker-x")]) + "\n",
        encoding="utf-8",
    )
    _codex_file(env.codex_dir / "2026/12/12/rollout-z.jsonl", events=[(T0, _usage(10, 2, 3))])


def test_only_main_chat_tables_written_via_immediate(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _populate_all(env)
    with env.db.readonly() as c:
        before = {t: list(c.execute(f"SELECT * FROM {t}")) for t in ("tasks", "turns", "attempts")}
        before = {t: [tuple(r) for r in rows] for t, rows in before.items()}

    statements: list[str] = []
    orig_connect = BrokerDB._connect

    def _traced(self: BrokerDB) -> sqlite3.Connection:
        conn = orig_connect(self)
        conn.set_trace_callback(statements.append)
        return conn

    immediate_calls = {"n": 0}
    orig_immediate = BrokerDB.immediate

    def _counting(self: BrokerDB):  # type: ignore[no-untyped-def]
        immediate_calls["n"] += 1
        return orig_immediate(self)

    monkeypatch.setattr(BrokerDB, "_connect", _traced)
    monkeypatch.setattr(BrokerDB, "immediate", _counting)
    res = env.scan()
    monkeypatch.undo()

    assert {k: v.status for k, v in res.sources.items()} == {
        "mcode": "ok",
        "claude": "ok",
        "codex": "ok",
        "agy": "field_missing",
    }
    assert immediate_calls["n"] >= 1
    writes = [s for s in statements if re.match(r"\s*(INSERT|UPDATE|DELETE|REPLACE|ALTER|CREATE|DROP)\b", s, re.I)]
    assert writes, "scanner must persist through BrokerDB connections"
    for s in writes:
        if re.match(r"\s*(CREATE|ALTER|DROP)\b", s, re.I):
            continue  # schema init of BrokerDB itself (not issued by the scanner)
        m = re.match(r"\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+(\w+)", s, re.I)
        assert m, s
        assert m.group(1) in {"main_chat_usage_hourly", "main_chat_scan_state", "main_chat_seen_ids"}, s
    with env.db.readonly() as c:
        after = {t: [tuple(r) for r in c.execute(f"SELECT * FROM {t}")] for t in ("tasks", "turns", "attempts")}
    assert after == before


def test_product_tables_have_no_body_fields_and_no_secret_leak(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    _populate_all(env)
    caplog.set_level(logging.DEBUG)
    res = env.scan()
    with env.db.readonly() as c:
        cols = {
            t: {r["name"] for r in c.execute(f"PRAGMA table_info({t})")}
            for t in ("main_chat_usage_hourly", "main_chat_scan_state", "main_chat_seen_ids")
        }
        dump = "\n".join(
            line
            for line in c.iterdump()
            if "main_chat_" in line and not line.startswith("CREATE")
        )
    forbidden = {"content", "prompt", "text", "body", "message", "raw", "cwd", "credential", "token", "summary"}
    for t, cs in cols.items():
        assert not (cs & forbidden), (t, cs & forbidden)
    assert dump, "expected product rows"
    assert SECRET not in dump
    assert "/home/" not in dump
    assert SECRET not in caplog.text
    assert SECRET not in repr(res)


def test_sources_selection_only_touches_requested_source(env: Env) -> None:
    _populate_all(env)
    res = env.scan(sources=("codex",))
    assert set(res.sources) == {"codex"}
    with env.db.readonly() as c:
        assert {r["source"] for r in c.execute("SELECT DISTINCT source FROM main_chat_usage_hourly")} == {"codex"}
        assert {r["source"] for r in c.execute("SELECT source FROM main_chat_scan_state")} == {"codex"}


def test_unknown_source_rejected(env: Env) -> None:
    with pytest.raises(ValueError):
        env.scan(sources=("bogus",))


def test_result_summary_fields(env: Env) -> None:
    _populate_all(env)
    res = env.scan()
    assert res.broker_session_count >= 1
    assert res.scanned_at == T0 + 10 * HOUR
    with env.db.readonly() as c:
        st = {r["source"]: dict(r) for r in c.execute("SELECT * FROM main_chat_scan_state")}
    assert set(st) == {"mcode", "claude", "codex"}
    assert all(v["last_scan_at"] == T0 + 10 * HOUR for v in st.values())
    assert all(v["last_error"] is None for v in st.values())
