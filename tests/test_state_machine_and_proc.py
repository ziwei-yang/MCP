"""State machine concurrency, Branch A/B reaping races, 429 deadline inheritance, and _exec-gate fault injection."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

from agent_broker.config import DEFAULT_CONFIG_YAML
from agent_broker.db import BrokerDB, BrokerDBError
from agent_broker.models import (
    AttemptStatus,
    ErrorCode,
    ProcessState,
    QuotaSnapshot,
    WindowUsage,
)
from agent_broker.proc import compute_cred_fingerprint, reap_stale_attempts


def _seed_db(tmp_path: Path) -> tuple[BrokerDB, object]:
    db = BrokerDB(tmp_path / "state.db")
    cfg = db.publish_config_text(DEFAULT_CONFIG_YAML)
    now = time.time()
    for aid, drv, subj, buckets in [
        ("agy_acc01", "agy", "agy@example.com", ["gemini", "3p"]),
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


def test_concurrent_4x_claim_only_one_wins(tmp_path: Path) -> None:
    db, cfg = _seed_db(tmp_path)
    tid, _ = db.create_task(
        role="explore", mode="read_only", prompt="p1",
        repo_root="/tmp", workdir="/tmp", target_branch="main", base_oid="a" * 40
    )

    def _try(i: int):
        try:
            r = db.claim_attempt(cfg, tid, 1, 1000 + i, f"s{i}")
            return r.claimed
        except BrokerDBError:
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_try, range(4)))
    assert results.count(True) == 1


def test_reply_task_forbids_appending_to_queued_or_active_and_checks_expected_turn_id(tmp_path: Path) -> None:
    db, cfg = _seed_db(tmp_path)
    tid, _ = db.create_task(
        role="explore", mode="read_only", prompt="p1",
        repo_root="/tmp", workdir="/tmp", target_branch="main", base_oid="a" * 40
    )
    # Latest turn is queued -> reply MUST fail!
    with pytest.raises(BrokerDBError):
        db.reply_task(tid, 1, "p2")

    c1 = db.claim_attempt(cfg, tid, 1, 100, "s0")
    assert c1.claimed and c1.attempt_id
    # Active starting -> reply MUST fail!
    with pytest.raises(BrokerDBError):
        db.reply_task(tid, 1, "p2")

    db.cas_start_running(c1.attempt_id, 101, "w0", 900)
    db.cas_complete_attempt(c1.attempt_id, status=AttemptStatus.COMPLETED, summary={"ok": True}, session_id="sid-1")

    # Wrong expected_turn_id -> fail!
    with pytest.raises(BrokerDBError):
        db.reply_task(tid, 99, "p2")

    # Correct expected_turn_id -> turn 2 created; duplicate expected_turn_id=1 fails!
    assert db.reply_task(tid, 1, "p2") == 2
    with pytest.raises(BrokerDBError):
        db.reply_task(tid, 1, "p2-dup")


def test_sticky_resume_rejects_account_subject_change(tmp_path: Path) -> None:
    db, cfg = _seed_db(tmp_path)
    tid, _ = db.create_task(
        role="explore", mode="read_only", prompt="p1",
        repo_root="/tmp", workdir="/tmp", target_branch="main", base_oid="a" * 40
    )
    c1 = db.claim_attempt(cfg, tid, 1, 100, "s0")
    assert c1.claimed and c1.attempt_id
    with db.readonly() as conn:
        att = dict(conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (c1.attempt_id,)).fetchone())
    db.cas_start_running(c1.attempt_id, 101, "w0", 900)
    db.cas_complete_attempt(c1.attempt_id, status=AttemptStatus.COMPLETED, summary={"ok": True}, session_id="sid-1")

    db.reply_task(tid, 1, "p2")
    # Simulate account directory logged into a DIFFERENT email before turn 2 runs!
    db.upsert_account_identity(att["account_id"], att["driver"], "someone-else@example.com", "fp-new", cfg.config_generation)
    c2 = db.claim_attempt(cfg, tid, 2, 100, "s0")
    assert c2.claimed is False
    assert c2.error_code == ErrorCode.AUTH_IDENTITY_MISMATCH


def test_branch_a_reaper_vs_starting_to_running_cas_interleaving(tmp_path: Path) -> None:
    """§5 3(a): Both directions of the Branch A vs starting->running CAS boundary."""
    db, cfg = _seed_db(tmp_path)
    now = 10000.0
    # --- Case 1: Runner wins starting->running BEFORE reaper's pre-gate CAS -> ZERO signals sent! ---
    tid1, _ = db.create_task(
        role="explore", mode="read_only", prompt="p1",
        repo_root="/tmp", workdir="/tmp", target_branch="main", base_oid="a" * 40, now=now
    )
    c1 = db.claim_attempt(cfg, tid1, 1, 2001, "s1", now=now)
    assert c1.claimed and c1.attempt_id
    ok, _ = db.cas_start_running(c1.attempt_id, 2002, "w1", 900, now=now + 10)
    assert ok is True
    # Now reaper tries cas_acquire_pre_gate_reap at expired lease time -> MUST fail (False)!
    assert db.cas_acquire_pre_gate_reap(c1.attempt_id, now=now + 40) is False

    # --- Case 2: Branch A wins pre-gate CAS FIRST -> runner's starting->running CAS fails (0 model requests) & single slot release ---
    tid2, _ = db.create_task(
        role="explore", mode="read_only", prompt="p2",
        repo_root="/tmp", workdir="/tmp", target_branch="main", base_oid="a" * 40, now=now
    )
    c2 = db.claim_attempt(cfg, tid2, 1, 3001, "s2", now=now)
    assert c2.claimed and c2.attempt_id
    signals_sent: list[int] = []

    def fake_term(pid: int, st: str, g: float) -> ProcessState:
        signals_sent.append(pid)
        return ProcessState.CONFIRMED_GONE

    # At exact lease expiry (now + 30 >= lease_expires_at), Branch A wins pre-gate CAS!
    reaped = reap_stale_attempts(
        db,
        cfg,
        now=now + 30.0,
        runner_inspector=lambda p, s: ProcessState.CONFIRMED_ALIVE if p == 3001 else ProcessState.CONFIRMED_ALIVE,
        pgid_inspector=lambda pg, s, aid: ProcessState.CONFIRMED_ALIVE,
        runner_terminator=fake_term,
    )
    assert reaped == [c2.attempt_id]
    assert signals_sent == [3001]

    # Late runner now tries starting->running CAS -> MUST FAIL!
    ok2, _ = db.cas_start_running(c2.attempt_id, 3002, "w2", 900, now=now + 31)
    assert ok2 is False
    # Self-cleanup also returns False (slot already released exactly once!)
    assert db.cas_cleanup_failed_start(c2.attempt_id, now=now + 31) is False
    _, turn2 = db.get_task_and_turn(tid2, 1)
    assert turn2["status"] == "failed" and turn2["error_code"] == "timeout"


def test_429_retry_inherits_turn_deadline_and_blocks_expired_retry(tmp_path: Path) -> None:
    db, cfg = _seed_db(tmp_path)
    now = 20000.0
    tid, _ = db.create_task(
        role="explore", mode="read_only", prompt="p1",
        repo_root="/tmp", workdir="/tmp", target_branch="main", base_oid="a" * 40, now=now
    )
    c1 = db.claim_attempt(cfg, tid, 1, 4001, "s1", now=now)
    assert c1.claimed and c1.attempt_id
    ok, deadline1 = db.cas_start_running(c1.attempt_id, 4002, "w1", 900, now=now)
    assert ok and deadline1 == now + 900

    # Hit 429 at now + 890 (10s left!)
    won, retry_aid = db.cas_handle_429(
        cfg, c1.attempt_id, cooldown_until=now + 3000,
        clean_baseline_for_retry=True, runner_pid=4001, runner_start_time="s1", now=now + 890
    )
    assert won and retry_aid is not None

    with db.readonly() as conn:
        ratt = dict(conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (retry_aid,)).fetchone())
    # Retry MUST explicitly copy turn_deadline_at == deadline1 (NOT NULL!)
    assert ratt["turn_deadline_at"] == deadline1

    # Simulate prep taking 15s (now + 905 > deadline1) -> CAS MUST FAIL with zero model requests!
    ok_retry, _ = db.cas_start_running(retry_aid, 4003, "w2", 900, now=now + 905)
    assert ok_retry is False


def test_reaper_respects_unverifiable_and_handles_pid_reuse_and_pre_gate_cancelling(tmp_path: Path) -> None:
    db, cfg = _seed_db(tmp_path)
    now = 30000.0
    tid, _ = db.create_task(
        role="explore", mode="read_only", prompt="p1",
        repo_root="/tmp", workdir="/tmp", target_branch="main", base_oid="a" * 40, now=now
    )
    c1 = db.claim_attempt(cfg, tid, 1, 5001, "s1", now=now)
    assert c1.claimed and c1.attempt_id
    # User cancels BEFORE worker_pgid is written (pre-gate cancelling!)
    db.request_cancel(tid, now=now + 1)

    # If runner state is UNVERIFIABLE -> MUST retain slot & send zero signals!
    reaped_u = reap_stale_attempts(
        db, cfg, now=now + 20, runner_inspector=lambda p, s: ProcessState.UNVERIFIABLE
    )
    assert reaped_u == []
    assert len(db.list_active_attempts()) == 1

    # Once runner is CONFIRMED_GONE (e.g. PID reused by unrelated process) -> finalized as cancelled, zero signals!
    called = []
    reaped_g = reap_stale_attempts(
        db,
        cfg,
        now=now + 20,
        runner_inspector=lambda p, s: ProcessState.CONFIRMED_GONE,
        runner_terminator=lambda p, s, g: (called.append(p) or ProcessState.CONFIRMED_GONE),
    )
    assert reaped_g == [c1.attempt_id]
    assert called == []
    _, turn = db.get_task_and_turn(tid, 1)
    assert turn["status"] == "cancelled"


def test_exec_gate_blocks_on_eof_expired_deadline_and_cred_switch(tmp_path: Path) -> None:
    marker = tmp_path / "executed.txt"
    cred = tmp_path / "cred.json"
    cred.write_text('{"acct":"A"}', encoding="utf-8")
    fp = compute_cred_fingerprint([cred])

    spec = {
        "cmd": [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('RAN')"],
        "cwd": str(tmp_path),
        "cred_paths": [str(cred)],
        "expected_cred_fingerprint": fp,
    }

    # 1. EOF without GO -> exits 125, marker NOT created!
    r1 = subprocess.run(
        [sys.executable, "-m", "agent_broker.cli", "_exec-gate", json.dumps(spec)],
        input="", text=True, capture_output=True, timeout=5
    )
    assert r1.returncode == 125 and not marker.exists()

    # 2. Expired turn_deadline_at -> exits 124, marker NOT created!
    r2 = subprocess.run(
        [sys.executable, "-m", "agent_broker.cli", "_exec-gate", json.dumps(spec)],
        input=json.dumps({"go": True, "turn_deadline_at": time.time() - 5}) + "\n",
        text=True, capture_output=True, timeout=5
    )
    assert r2.returncode == 124 and not marker.exists()

    # 3. Credential changed right before exec -> exits 126, marker NOT created!
    cred.write_text('{"acct":"B_SWITCHED"}', encoding="utf-8")
    r3 = subprocess.run(
        [sys.executable, "-m", "agent_broker.cli", "_exec-gate", json.dumps(spec)],
        input=json.dumps({"go": True, "turn_deadline_at": time.time() + 60}) + "\n",
        text=True, capture_output=True, timeout=5
    )
    assert r3.returncode == 126 and not marker.exists()

    # 4. Valid GO with matching cred & deadline -> executes cleanly!
    spec["expected_cred_fingerprint"] = compute_cred_fingerprint([cred])
    r4 = subprocess.run(
        [sys.executable, "-m", "agent_broker.cli", "_exec-gate", json.dumps(spec)],
        input=json.dumps({"go": True, "turn_deadline_at": time.time() + 60}) + "\n",
        text=True, capture_output=True, timeout=5
    )
    assert r4.returncode == 0 and marker.read_text() == "RAN"


def test_inspect_pgid_recognizes_orphaned_macos_security_helper_for_reaping(monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import agent_broker.proc as proc_mod

    my_uid = os.getuid()
    monkeypatch.setattr(proc_mod.os, "kill", lambda pid, sig: None)

    def _fake_run(cmd, capture_output=True, text=True, timeout=3):
        if cmd[:2] == ["ps", "-g"]:
            # Leader pgid=54189 is gone; only orphaned /usr/bin/security (ppid=1) remains!
            out = f"19401     1   {my_uid} Thu Nov 26 14:30:04 2026     /usr/bin/security\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        if cmd[:2] == ["ps", "eww"]:
            # SIP strips all env vars (no '=' in last line)
            out = "  PID   TT  STAT      TIME COMMAND\n19401   ??  S      0:00.01 /usr/bin/security -i\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(proc_mod.subprocess, "run", _fake_run)
    # Orphan started after worker_start_time -> confirmed alive so reaper can SIGTERM & reap it!
    assert (
        proc_mod.inspect_pgid(54189, "Thu Nov 26 14:11:28 2026", "a-test")
        == ProcessState.CONFIRMED_ALIVE
    )
    # If member started BEFORE worker_start_time -> stays UNVERIFIABLE (never kill unrelated proc)
    assert (
        proc_mod.inspect_pgid(54189, "Thu Nov 26 15:00:00 2026", "a-test")
        == ProcessState.UNVERIFIABLE
    )


def test_drain_owned_pgid_terminates_lingering_grandchild_cleanly() -> None:
    import os
    import agent_broker.proc as proc_mod

    # Spawn a leader in a new session that spawns a sleeping grandchild and exits immediately.
    code = (
        "import subprocess, sys; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        "print(p.pid, flush=True)"
    )
    leader = subprocess.Popen(
        [sys.executable, "-c", code],
        start_new_session=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    pgid = leader.pid
    assert leader.stdout is not None
    child_pid = int(leader.stdout.readline().strip())
    leader.wait(timeout=5)
    # Grandchild is still alive in pgid even though leader has exited!
    os.kill(-pgid, 0)
    assert proc_mod.drain_owned_pgid(pgid, kill_grace_seconds=2.0) == ProcessState.CONFIRMED_GONE
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)
