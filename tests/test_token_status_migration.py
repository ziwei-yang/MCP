"""T1: additive migration + token_status/log_path on the five attempt end paths (plan §2.2 / §2.3 / §6 T1)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
from typing import Any

import pytest

from agent_broker import db as db_mod
from agent_broker.adapters import ClaudeAdapter, LaunchPlan, ParsedTurnResult, build_default_registry
from agent_broker.config import DEFAULT_CONFIG_YAML
from agent_broker.db import BrokerDB
from agent_broker.log_usage import attempt_log_path
from agent_broker.models import AttemptStatus, ErrorCode, ProcessState, QuotaSnapshot, WindowUsage
from agent_broker.proc import reap_stale_attempts
from agent_broker.runner import BrokerService


NEW_TABLES = ("main_chat_usage_hourly", "main_chat_scan_state", "main_chat_seen_ids", "benchmark_runs")


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def _legacy_db(path: Path) -> None:
    """Create a pre-T1 database exactly as the original SCHEMA_SQL would (no new cols / tables)."""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(db_mod.SCHEMA_SQL)
        conn.execute(
            "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, created_at, updated_at) "
            "VALUES ('t-legacy', 'explore', 'read_only', '/r', '/r', 'main', 'abc', 1.0, 1.0)"
        )
        conn.execute(
            "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES ('t-legacy', 1, 'p', 'completed', 1.0)"
        )
        conn.execute(
            "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, quota_scope_id, "
            "model_id, pool_name, tier_name, config_generation, runner_pid, runner_start_time, lease_expires_at, "
            "started_at, ended_at, input_tokens, output_tokens) "
            "VALUES ('a-legacy', 't-legacy', 1, 'completed', 'w', 'acc', 'claude', 's', 'm', 'p', 'primary', 1, 1, '0', "
            "2.0, 1.0, 2.0, 11, 22)"
        )
        conn.commit()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(attempts)")}
        assert "token_status" not in cols
    finally:
        conn.close()


def _schema(path: Path) -> tuple[set[str], set[str], set[str], set[str]]:
    conn = sqlite3.connect(path)
    try:
        att = {r[1] for r in conn.execute("PRAGMA table_info(attempts)")}
        tasks = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        idx = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        return att, tasks, tables, idx
    finally:
        conn.close()


def test_old_db_upgrade_is_additive_and_idempotent(tmp_path: Path) -> None:
    p = tmp_path / "state.db"
    _legacy_db(p)
    BrokerDB(p)
    first = _schema(p)
    BrokerDB(p)  # second init must be a no-op
    second = _schema(p)
    assert first == second
    att, tasks, tables, idx = second
    assert {"token_status", "token_source", "log_path"} <= att
    assert "origin" in tasks
    assert set(NEW_TABLES) <= tables
    assert {"idx_tasks_origin", "idx_benchmark_prompt"} <= idx

    conn = sqlite3.connect(p)
    try:
        row = conn.execute(
            "SELECT input_tokens, output_tokens, token_status, token_source FROM attempts WHERE attempt_id='a-legacy'"
        ).fetchone()
        assert row == (11, 22, None, None)  # migration never back-fills values
        assert conn.execute("SELECT origin FROM tasks WHERE task_id='t-legacy'").fetchone() == (None,)
        hourly_cols = [r[1] for r in conn.execute("PRAGMA table_info(main_chat_usage_hourly)")]
        assert hourly_cols[:5] == ["hour_bucket", "source", "scope_key", "model", "origin"]
        bench_cols = {r[1] for r in conn.execute("PRAGMA table_info(benchmark_runs)")}
        assert {"prompt_sha256", "question_id", "status", "checks_json"} <= bench_cols
        # privacy: main-chat tables carry no free-text body columns
        for t in ("main_chat_usage_hourly", "main_chat_seen_ids"):
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}
            assert not cols & {"text", "content", "prompt", "message", "body"}
    finally:
        conn.close()


def test_concurrent_init_on_legacy_db_never_duplicates_columns(tmp_path: Path) -> None:
    p = tmp_path / "state.db"
    _legacy_db(p)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: BrokerDB(p), range(4)))
    att, tasks, tables, _ = _schema(p)
    assert {"token_status", "token_source"} <= att and "origin" in tasks
    assert set(NEW_TABLES) <= tables


# ---------------------------------------------------------------------------
# create_task(origin=...) single atomic INSERT
# ---------------------------------------------------------------------------


def test_db_create_task_origin_written_in_single_insert(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = BrokerDB(tmp_path / "state.db")
    statements: list[str] = []
    orig_connect = BrokerDB._connect

    def _traced(self: BrokerDB) -> sqlite3.Connection:
        conn = orig_connect(self)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(BrokerDB, "_connect", _traced)
    tid, _ = db.create_task(
        role="explore", mode="read_only", prompt="p", repo_root="/r", workdir="/r", target_branch="main",
        base_oid="a" * 40, origin="benchmark",
    )
    task_inserts = [s for s in statements if s.lstrip().upper().startswith("INSERT INTO TASKS")]
    assert len(task_inserts) == 1 and "origin" in task_inserts[0]
    assert not [s for s in statements if s.lstrip().upper().startswith("UPDATE TASKS")]
    monkeypatch.setattr(BrokerDB, "_connect", orig_connect)

    with db.readonly() as conn:
        assert conn.execute("SELECT origin FROM tasks WHERE task_id=?", (tid,)).fetchone()[0] == "benchmark"
    tid2, _ = db.create_task(
        role="explore", mode="read_only", prompt="p", repo_root="/r", workdir="/r", target_branch="main",
        base_oid="a" * 40,
    )
    with db.readonly() as conn:
        assert conn.execute("SELECT origin FROM tasks WHERE task_id=?", (tid2,)).fetchone()[0] is None


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


def test_service_create_task_passes_origin(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")
    res = svc.create_task(role="explore", prompt="bench", workdir=str(repo), origin="benchmark")
    res2 = svc.create_task(role="explore", prompt="normal", workdir=str(repo))
    with svc.db.readonly() as conn:
        assert conn.execute("SELECT origin FROM tasks WHERE task_id=?", (res["task_id"],)).fetchone()[0] == "benchmark"
        assert conn.execute("SELECT origin FROM tasks WHERE task_id=?", (res2["task_id"],)).fetchone()[0] is None


# ---------------------------------------------------------------------------
# DB-level CAS kwargs (no new transactions, CAS semantics unchanged)
# ---------------------------------------------------------------------------


def _seed_db(tmp_path: Path) -> tuple[BrokerDB, Any]:
    db = BrokerDB(tmp_path / "state.db")
    cfg = db.publish_config_text(DEFAULT_CONFIG_YAML)
    now = time.time()
    for aid, drv, subj, buckets in [
        ("claude_acc01", "claude", "claude@example.com", ["default"]),
        ("codex_acc01", "codex", "codex-1", ["default"]),
    ]:
        seq = db.acquire_probe_lease(aid, 10.0, now=now)
        assert seq is not None
        snaps = [
            QuotaSnapshot("", drv, b, {"5h": WindowUsage("5h", 5.0), "7d": WindowUsage("7d", 5.0)}, True, seq, now - 1, now)
            for b in buckets
        ]
        db.commit_probe_snapshot(cfg, aid, subj, f"fp-{aid}", seq, now - 1, snaps, now=now)
    return db, cfg


def _running_attempt(db: BrokerDB, cfg: Any, *, pgid: int = 7001, now: float | None = None) -> tuple[str, str]:
    ts = time.time() if now is None else now
    tid, _ = db.create_task(
        role="explore", mode="read_only", prompt="p", repo_root="/tmp", workdir="/tmp", target_branch="main",
        base_oid="a" * 40, now=ts,
    )
    c = db.claim_attempt(cfg, tid, 1, 6001, "rs", now=ts)
    assert c.claimed and c.attempt_id
    ok, _ = db.cas_start_running(c.attempt_id, pgid, "ws", 900, now=ts)
    assert ok
    return tid, c.attempt_id


def _att(db: BrokerDB, aid: str) -> dict[str, Any]:
    with db.readonly() as conn:
        return dict(conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (aid,)).fetchone())


def test_cas_complete_attempt_writes_token_status_and_keeps_cas(tmp_path: Path) -> None:
    db, cfg = _seed_db(tmp_path)
    _, aid = _running_attempt(db, cfg)
    assert db.cas_complete_attempt(
        aid, status=AttemptStatus.FAILED, summary={"error": "x"}, error_code=ErrorCode.TIMEOUT,
        usage_tokens=(1, 2, 3, 4), log_path="/logs/x.log", token_status="backfilled", token_source="log_messages",
    )
    a = _att(db, aid)
    assert (a["token_status"], a["token_source"], a["log_path"]) == ("backfilled", "log_messages", "/logs/x.log")
    assert (a["input_tokens"], a["output_tokens"], a["error_code"]) == (1, 4, "timeout")
    # CAS semantics unchanged: a second completion loses and does not clobber anything
    assert not db.cas_complete_attempt(
        aid, status=AttemptStatus.COMPLETED, summary={}, log_path="/other.log", token_status="recorded",
        token_source="parse",
    )
    assert _att(db, aid) == a

    # Back-compat: callers that pass nothing leave the new columns NULL
    _, aid2 = _running_attempt(db, cfg, pgid=7002)
    assert db.cas_complete_attempt(aid2, status=AttemptStatus.COMPLETED, summary={})
    a2 = _att(db, aid2)
    assert (a2["token_status"], a2["token_source"], a2["log_path"]) == (None, None, None)


def test_cas_handle_429_main_and_cancelling_branches_write_kwargs(tmp_path: Path) -> None:
    db, cfg = _seed_db(tmp_path)
    _, aid = _running_attempt(db, cfg)
    # claim the second attempt BEFORE the 429 cooldown blocks the scope
    tid2, aid2 = _running_attempt(db, cfg, pgid=7003)
    won, _ = db.cas_handle_429(
        cfg, aid, cooldown_until=time.time() + 600, clean_baseline_for_retry=False, runner_pid=6001,
        runner_start_time="rs", usage_tokens=(5, 6, 0, 7), log_path="/l/429.log", token_status="backfilled",
        token_source="log_steps",
    )
    assert won
    a = _att(db, aid)
    assert (a["status"], a["error_code"]) == ("failed", "quota_exceeded")
    assert (a["token_status"], a["token_source"], a["log_path"]) == ("backfilled", "log_steps", "/l/429.log")
    assert (a["input_tokens"], a["cache_read_tokens"], a["output_tokens"]) == (5, 6, 7)

    db.request_cancel(tid2)
    won2, retry = db.cas_handle_429(
        cfg, aid2, cooldown_until=None, clean_baseline_for_retry=True, runner_pid=6001, runner_start_time="rs",
        usage_tokens=None, log_path="/l/c.log", token_status="unknown", token_source=None,
    )
    assert (won2, retry) == (False, None)
    a2 = _att(db, aid2)
    assert a2["status"] == "cancelled"
    assert (a2["token_status"], a2["token_source"], a2["log_path"]) == ("unknown", None, "/l/c.log")
    assert a2["input_tokens"] is None and a2["output_tokens"] is None


def test_cas_finalize_reaped_writes_kwargs(tmp_path: Path) -> None:
    db, cfg = _seed_db(tmp_path)
    tid, aid = _running_attempt(db, cfg)
    db.request_cancel(tid)
    assert db.cas_finalize_reaped(
        aid, expect_pgid_null=False, usage_tokens=(9, 8, 7, 6), log_path="/l/r.log",
        token_status="backfilled", token_source="log_messages",
    )
    a = _att(db, aid)
    assert a["status"] == "cancelled"
    assert (a["input_tokens"], a["cache_read_tokens"], a["cache_write_tokens"], a["output_tokens"]) == (9, 8, 7, 6)
    assert (a["token_status"], a["token_source"], a["log_path"]) == ("backfilled", "log_messages", "/l/r.log")


# ---------------------------------------------------------------------------
# reap_stale_attempts usage_collector injection
# ---------------------------------------------------------------------------


def test_reap_without_collector_is_unchanged(tmp_path: Path) -> None:
    db, cfg = _seed_db(tmp_path)
    _, aid = _running_attempt(db, cfg, now=40000.0)
    reaped = reap_stale_attempts(
        db, cfg, now=40001.0,
        runner_inspector=lambda p, s: ProcessState.CONFIRMED_GONE,
        pgid_inspector=lambda pg, s, a: ProcessState.CONFIRMED_GONE,
    )
    assert reaped == [aid]
    a = _att(db, aid)
    assert (a["token_status"], a["token_source"], a["log_path"], a["input_tokens"]) == (None, None, None, None)


def test_reap_with_collector_called_after_confirmed_gone(tmp_path: Path) -> None:
    db, cfg = _seed_db(tmp_path)
    _, aid_gone = _running_attempt(db, cfg, pgid=8001, now=50000.0)
    _, aid_unv = _running_attempt(db, cfg, pgid=8002, now=50000.0)
    seen: list[str] = []

    from agent_broker.log_usage import LogUsage

    def _collector(att: dict[str, Any]) -> tuple[Any, str]:
        seen.append(att["attempt_id"])
        return LogUsage(1, 2, 3, 4, "log_messages", 1, True, False), f"/l/{att['attempt_id']}.log"

    reaped = reap_stale_attempts(
        db, cfg, now=50001.0,
        runner_inspector=lambda p, s: ProcessState.CONFIRMED_GONE,
        pgid_inspector=lambda pg, s, a: ProcessState.CONFIRMED_GONE if pg == 8001 else ProcessState.UNVERIFIABLE,
        usage_collector=_collector,
    )
    assert reaped == [aid_gone]
    assert seen == [aid_gone]  # never invoked for UNVERIFIABLE attempts
    a = _att(db, aid_gone)
    assert (a["token_status"], a["token_source"], a["log_path"]) == ("backfilled", "log_messages", f"/l/{aid_gone}.log")
    assert (a["input_tokens"], a["output_tokens"]) == (1, 4)

    def _none_collector(att: dict[str, Any]) -> tuple[Any, str]:
        return None, "/l/none.log"

    _, aid3 = _running_attempt(db, cfg, pgid=8003, now=50000.0)
    reap_stale_attempts(
        db, cfg, now=50002.0,
        runner_inspector=lambda p, s: ProcessState.CONFIRMED_GONE,
        pgid_inspector=lambda pg, s, a: ProcessState.CONFIRMED_GONE if pg == 8003 else ProcessState.UNVERIFIABLE,
        usage_collector=_none_collector,
    )
    a3 = _att(db, aid3)
    assert (a3["token_status"], a3["log_path"], a3["input_tokens"]) == ("unknown", "/l/none.log", None)


# ---------------------------------------------------------------------------
# Runner end-to-end: five end paths
# ---------------------------------------------------------------------------


def _claude_log(msgs: list[tuple[str, int, int, int, int]], *, result_usage: dict[str, int] | None,
                with_result: bool = True) -> str:
    lines = [json.dumps({"type": "system", "subtype": "init", "session_id": "s-e2e", "model": "claude-opus-5-5"})]
    for mid, i, cr, cw, o in msgs:
        lines.append(json.dumps({
            "type": "assistant",
            "message": {
                "id": mid,
                "content": [{"type": "text", "text": "body"}],
                "usage": {"input_tokens": i, "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw,
                          "output_tokens": o},
            },
        }))
    if with_result:
        res: dict[str, Any] = {"type": "result", "session_id": "s-e2e", "result": "Done.", "num_turns": 1}
        if result_usage is not None:
            res["usage"] = result_usage
        lines.append(json.dumps(res))
    return "\n".join(lines) + "\n"


class _FakeClaude(ClaudeAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.force_429 = False

    def prepare_pinned_execution(self, driver, account, worker, role_mode, workdir, prompt, attempt_id, pin_dir,
                                 *, session_id=None, repo_root=None) -> LaunchPlan:
        return LaunchPlan(cmd=["true"], cwd=str(workdir), env=dict(os.environ), cred_paths=[],
                          expected_cred_fingerprint="fp-ok", pinned_dir=str(pin_dir))

    def parse_turn_output(self, stdout_text, stderr_text, exit_code, expected_model, extra_forbidden=(), *,
                          is_code_review=False, allow_fable=False) -> ParsedTurnResult:
        if self.force_429:
            return ParsedTurnResult(ok=False, summary_text="429", session_id=None, resolved_model=None,
                                    error_code=ErrorCode.QUOTA_EXCEEDED, retry_after_ts=time.time() + 600)
        return super().parse_turn_output(stdout_text, stderr_text, exit_code, expected_model, extra_forbidden,
                                         is_code_review=is_code_review, allow_fable=allow_fable)


class _Harness:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.repo = tmp_path / "repo"
        _init_git_repo(self.repo)
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
        os.chmod(cfg_path, 0o600)
        monkeypatch.delenv("AGENT_BROKER_REVIEW_POLICY", raising=False)
        reg = build_default_registry()
        self.adapter = _FakeClaude()
        reg.register(self.adapter)
        self.svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state", registry=reg)
        cfg, _ = self.svc.load_config()
        now = time.time()
        seq = self.svc.db.acquire_probe_lease("claude_acc01", 10.0, now=now)
        self.svc.db.commit_probe_snapshot(
            cfg, "claude_acc01", "claude@example.com", "fp-claude", seq, now - 1,
            [QuotaSnapshot("", "claude", "default", {"5h": WindowUsage("5h", 5.0), "7d": WindowUsage("7d", 5.0)},
                           True, seq, now - 1, now)],
            now=now,
        )
        monkeypatch.setattr(self.svc, "refresh_quotas", lambda *a, **kw: {"refreshed": [], "skipped": True})
        self.log_text = ""
        self.on_first_poll = None  # callable(attempt_id)
        self.cred_fp = "fp-ok"
        self.reap_kwargs: list[dict[str, Any]] = []

        harness = self

        class _FakeHelper:
            def __init__(self, cmd: Any, **kwargs: Any) -> None:
                self.pid = 424242
                self.stdin = io.BytesIO()
                self._polls = 0
                out = kwargs["stdout"]
                out.write(harness.log_text.encode("utf-8"))
                out.flush()

            def poll(self) -> int | None:
                self._polls += 1
                if self._polls == 1 and harness.on_first_poll is not None:
                    harness.on_first_poll()
                    return None
                return 0

            def wait(self, timeout: float | None = None) -> int:
                return 0

        orig_popen = subprocess.Popen

        def _popen(cmd: Any, *a: Any, **kw: Any) -> Any:
            if isinstance(cmd, list) and "_exec-gate" in cmd:
                return _FakeHelper(cmd, **kw)
            return orig_popen(cmd, *a, **kw)

        import agent_broker.runner as runner_mod

        orig_reap = runner_mod.reap_stale_attempts

        def _spy_reap(db: Any, config: Any, **kw: Any) -> Any:
            harness.reap_kwargs.append(kw)
            return orig_reap(db, config, **kw)

        monkeypatch.setattr(runner_mod.subprocess, "Popen", _popen)
        monkeypatch.setattr(runner_mod, "get_process_start_time", lambda pid: "st")
        monkeypatch.setattr(runner_mod, "drain_owned_pgid", lambda pg, g: ProcessState.CONFIRMED_GONE)
        monkeypatch.setattr(runner_mod, "terminate_pgid", lambda *a, **k: ProcessState.CONFIRMED_GONE)
        monkeypatch.setattr(runner_mod, "compute_cred_fingerprint", lambda paths: harness.cred_fp)
        monkeypatch.setattr(runner_mod, "reap_stale_attempts", _spy_reap)

    def new_task(self) -> str:
        return self.svc.create_task(role="explore", prompt="look", workdir=str(self.repo), worker="opus_acc01")["task_id"]

    def attempts(self, task_id: str) -> list[dict[str, Any]]:
        with self.svc.db.readonly() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM attempts WHERE task_id=? ORDER BY started_at, attempt_id", (task_id,)
            ).fetchall()]


def _expected_log(h: _Harness, a: dict[str, Any]) -> str:
    return str(attempt_log_path(h.svc.state_dir, a["task_id"], int(a["turn_id"]), a["attempt_id"]))


def test_runner_completed_parse_records_and_writes_log_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(tmp_path, monkeypatch)
    h.log_text = _claude_log(
        [("m1", 10, 100, 0, 5)],
        result_usage={"input_tokens": 10, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 0,
                      "output_tokens": 5},
    )
    tid = h.new_task()
    res = h.svc.run_turn(tid, 1)
    assert res["status"] == "completed"
    (a,) = h.attempts(tid)
    assert (a["token_status"], a["token_source"]) == ("recorded", "parse")
    assert a["log_path"] == _expected_log(h, a)
    assert (a["input_tokens"], a["cache_read_tokens"], a["output_tokens"]) == (10, 100, 5)
    # run_turn injects the usage collector into the stale-attempt reaper
    assert h.reap_kwargs and callable(h.reap_kwargs[0].get("usage_collector"))


def test_runner_completed_without_parse_usage_backfills_from_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(tmp_path, monkeypatch)
    h.log_text = _claude_log([("m1", 10, 100, 1, 5), ("m1", 10, 100, 1, 6), ("m2", 3, 0, 0, 2)], result_usage=None)
    tid = h.new_task()
    assert h.svc.run_turn(tid, 1)["status"] == "completed"
    (a,) = h.attempts(tid)
    assert (a["token_status"], a["token_source"]) == ("backfilled", "log_messages")
    assert (a["input_tokens"], a["cache_read_tokens"], a["cache_write_tokens"], a["output_tokens"]) == (13, 100, 1, 8)
    assert a["log_path"] == _expected_log(h, a)


def test_runner_completed_without_any_usage_is_unknown_never_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(tmp_path, monkeypatch)
    h.log_text = _claude_log([], result_usage=None)
    tid = h.new_task()
    assert h.svc.run_turn(tid, 1)["status"] == "completed"
    (a,) = h.attempts(tid)
    assert a["token_status"] == "unknown"
    assert (a["input_tokens"], a["cache_read_tokens"], a["cache_write_tokens"], a["output_tokens"]) == (
        None, None, None, None,
    )
    assert a["log_path"] == _expected_log(h, a)


def test_runner_cred_mismatch_failure_scans_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(tmp_path, monkeypatch)
    h.cred_fp = "fp-CHANGED"
    h.log_text = _claude_log([("m1", 4, 40, 0, 2)], result_usage=None, with_result=False)
    tid = h.new_task()
    res = h.svc.run_turn(tid, 1)
    assert res["error_code"] == ErrorCode.AUTH_IDENTITY_MISMATCH.value
    (a,) = h.attempts(tid)
    assert (a["status"], a["error_code"]) == ("failed", "auth_identity_mismatch")
    assert (a["token_status"], a["token_source"]) == ("backfilled", "log_messages")
    assert (a["input_tokens"], a["cache_read_tokens"], a["output_tokens"]) == (4, 40, 2)
    assert a["log_path"] == _expected_log(h, a)


def test_runner_timeout_scans_log_before_cas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(tmp_path, monkeypatch)
    h.log_text = _claude_log([("m1", 7, 70, 0, 3), ("m2", 1, 0, 0, 1)], result_usage=None, with_result=False)
    tid = h.new_task()

    def _expire() -> None:
        with h.svc.db.immediate() as conn:
            conn.execute("UPDATE attempts SET turn_deadline_at=1.0 WHERE task_id=? AND status='running'", (tid,))

    h.on_first_poll = _expire
    res = h.svc.run_turn(tid, 1)
    assert res["error_code"] == "timeout"
    (a,) = h.attempts(tid)
    assert (a["status"], a["error_code"]) == ("failed", "timeout")
    assert (a["token_status"], a["token_source"]) == ("backfilled", "log_messages")
    assert (a["input_tokens"], a["cache_read_tokens"], a["output_tokens"]) == (8, 70, 4)
    assert a["log_path"] == _expected_log(h, a)


def test_runner_timeout_without_usage_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(tmp_path, monkeypatch)
    h.log_text = _claude_log([], result_usage=None, with_result=False)
    tid = h.new_task()

    def _expire() -> None:
        with h.svc.db.immediate() as conn:
            conn.execute("UPDATE attempts SET turn_deadline_at=1.0 WHERE task_id=? AND status='running'", (tid,))

    h.on_first_poll = _expire
    h.svc.run_turn(tid, 1)
    (a,) = h.attempts(tid)
    assert a["token_status"] == "unknown" and a["input_tokens"] is None and a["output_tokens"] is None
    assert a["log_path"] == _expected_log(h, a)


def test_runner_429_main_branch_scans_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(tmp_path, monkeypatch)
    h.adapter.force_429 = True
    h.log_text = _claude_log([("m1", 2, 20, 0, 1)], result_usage=None, with_result=False)
    tid = h.new_task()
    h.svc.run_turn(tid, 1)
    first = h.attempts(tid)[0]
    assert (first["status"], first["error_code"]) == ("failed", "quota_exceeded")
    assert (first["token_status"], first["token_source"]) == ("backfilled", "log_messages")
    assert (first["input_tokens"], first["cache_read_tokens"], first["output_tokens"]) == (2, 20, 1)
    assert first["log_path"] == _expected_log(h, first)


def test_runner_429_cancelling_branch_scans_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(tmp_path, monkeypatch)
    h.adapter.force_429 = True
    h.log_text = _claude_log([("m1", 6, 60, 0, 6)], result_usage=None, with_result=False)
    tid = h.new_task()
    h.on_first_poll = lambda: h.svc.db.request_cancel(tid)
    h.svc.run_turn(tid, 1)
    (a,) = h.attempts(tid)
    assert a["status"] == "cancelled"
    assert (a["token_status"], a["token_source"]) == ("backfilled", "log_messages")
    assert (a["input_tokens"], a["cache_read_tokens"], a["output_tokens"]) == (6, 60, 6)
    assert a["log_path"] == _expected_log(h, a)


def test_cancel_task_scans_log_after_confirmed_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(tmp_path, monkeypatch)
    cfg, _ = h.svc.load_config()
    tid = h.new_task()
    claim = h.svc.db.claim_attempt(cfg, tid, 1, 6001, "rs")
    assert claim.claimed and claim.attempt_id
    assert h.svc.db.cas_start_running(claim.attempt_id, 9001, "ws", 900)[0]
    lp = attempt_log_path(h.svc.state_dir, tid, 1, claim.attempt_id)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text(_claude_log([("m1", 3, 30, 0, 3), ("m1", 3, 30, 0, 4)], result_usage=None, with_result=False),
                  encoding="utf-8")
    res = h.svc.cancel_task(tid)
    assert res["state"] == "cancelled"
    (a,) = h.attempts(tid)
    assert a["status"] == "cancelled"
    assert (a["token_status"], a["token_source"], a["log_path"]) == ("backfilled", "log_messages", str(lp))
    assert (a["input_tokens"], a["cache_read_tokens"], a["output_tokens"]) == (3, 30, 4)


def test_cancel_task_without_log_marks_log_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(tmp_path, monkeypatch)
    cfg, _ = h.svc.load_config()
    tid = h.new_task()
    claim = h.svc.db.claim_attempt(cfg, tid, 1, 6001, "rs")
    assert claim.claimed and claim.attempt_id
    assert h.svc.db.cas_start_running(claim.attempt_id, 9002, "ws", 900)[0]
    assert h.svc.cancel_task(tid)["state"] == "cancelled"
    (a,) = h.attempts(tid)
    assert (a["token_status"], a["token_source"]) == ("unknown", "log_missing")
    assert a["input_tokens"] is None and a["log_path"] is None


def test_service_reap_collector_reports_partial_usage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(tmp_path, monkeypatch)
    cfg, _ = h.svc.load_config()
    tid = h.new_task()
    claim = h.svc.db.claim_attempt(cfg, tid, 1, 6001, "rs")
    assert claim.claimed and claim.attempt_id
    lp = attempt_log_path(h.svc.state_dir, tid, 1, claim.attempt_id)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text(_claude_log([("m1", 1, 1, 1, 1)], result_usage=None, with_result=False), encoding="utf-8")
    with h.svc.db.readonly() as conn:
        att = dict(conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (claim.attempt_id,)).fetchone())
    usage, path = h.svc._collect_attempt_usage_for_reap(att)
    assert path == str(lp)
    assert usage is not None and usage.partial is True and usage.source == "log_messages"
