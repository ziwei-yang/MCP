"""Process group supervision, 3-state identity verification, _exec-gate, and orphan reaping (§3.2, §4.3)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Callable

from agent_broker.db import BrokerDB
from agent_broker.models import BrokerConfig, ProcessState


def get_process_start_time(pid: int) -> str | None:
    """Return OS lstart string for `pid` on macOS/POSIX, or None if not found."""
    try:
        r = subprocess.run(
            ["ps", "-p", str(pid), "-o", "uid=,lstart="],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except Exception:
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    line = r.stdout.strip().splitlines()[0].strip()
    parts = line.split(None, 1)
    if len(parts) != 2:
        return None
    return parts[1].strip()


def inspect_runner(pid: int, expected_start_time: str) -> ProcessState:
    """3-state inspection of runner_pid (confirmed_alive / confirmed_gone / unverifiable)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return ProcessState.CONFIRMED_GONE
    except PermissionError:
        # Belongs to another UID -> definitely not our runner!
        return ProcessState.CONFIRMED_GONE
    except OSError:
        return ProcessState.UNVERIFIABLE

    try:
        r = subprocess.run(
            ["ps", "-p", str(pid), "-o", "uid=,lstart="],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except Exception:
        return ProcessState.UNVERIFIABLE
    if r.returncode != 0:
        # Re-check ESRCH
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return ProcessState.CONFIRMED_GONE
        return ProcessState.UNVERIFIABLE
    lines = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    if not lines:
        return ProcessState.CONFIRMED_GONE
    parts = lines[0].split(None, 1)
    if len(parts) != 2:
        return ProcessState.UNVERIFIABLE
    try:
        uid = int(parts[0])
    except ValueError:
        return ProcessState.UNVERIFIABLE
    lstart = parts[1].strip()
    if uid != os.getuid() or lstart != expected_start_time:
        return ProcessState.CONFIRMED_GONE
    return ProcessState.CONFIRMED_ALIVE


def inspect_pgid(pgid: int, worker_start_time: str, attempt_id: str) -> ProcessState:
    """3-state inspection of worker_pgid using macOS `ps -g` + separate `ps eww -p` (Stage 0 verified)."""
    try:
        os.kill(-pgid, 0)
    except ProcessLookupError:
        return ProcessState.CONFIRMED_GONE
    except PermissionError:
        return ProcessState.CONFIRMED_GONE
    except OSError:
        return ProcessState.UNVERIFIABLE

    try:
        r = subprocess.run(
            ["ps", "-g", str(pgid), "-o", "pid=,uid=,lstart="],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except Exception:
        return ProcessState.UNVERIFIABLE
    if r.returncode != 0:
        try:
            os.kill(-pgid, 0)
        except ProcessLookupError:
            return ProcessState.CONFIRMED_GONE
        return ProcessState.UNVERIFIABLE

    lines = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    if not lines:
        return ProcessState.CONFIRMED_GONE

    my_uid = os.getuid()
    marker = f"AGENT_BROKER_ATTEMPT_ID={attempt_id}"
    saw_unverifiable = False

    for ln in lines:
        parts = ln.split(None, 2)
        if len(parts) < 3:
            return ProcessState.UNVERIFIABLE
        try:
            pid = int(parts[0])
            uid = int(parts[1])
        except ValueError:
            return ProcessState.UNVERIFIABLE
        if uid != my_uid:
            continue
        # Inspect environment separately (`ps eww -p <pid>` without `-o`, Stage 0 verified!)
        try:
            er = subprocess.run(
                ["ps", "eww", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=3,
            )
        except Exception:
            saw_unverifiable = True
            continue
        if er.returncode != 0:
            # Process may have just exited
            try:
                os.kill(pid, 0)
                saw_unverifiable = True
            except ProcessLookupError:
                pass
            continue
        out = er.stdout
        if marker in out:
            return ProcessState.CONFIRMED_ALIVE
        # If this is a system binary under /bin or /usr/bin (SIP strips env on macOS),
        # check if ps eww omitted env vars completely; conservatively mark unverifiable
        # unless leader has exited and no env at all is visible.
        if "=" not in out.splitlines()[-1] if out.splitlines() else True:
            saw_unverifiable = True

    if saw_unverifiable:
        return ProcessState.UNVERIFIABLE
    return ProcessState.CONFIRMED_GONE


def terminate_runner(
    pid: int,
    expected_start_time: str,
    kill_grace_seconds: float,
    *,
    inspector: Callable[[int, str], ProcessState] = inspect_runner,
) -> ProcessState:
    """Identity-verified SIGTERM -> grace -> re-verify -> SIGKILL for runner_pid."""
    st = inspector(pid, expected_start_time)
    if st != ProcessState.CONFIRMED_ALIVE:
        return st
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return ProcessState.CONFIRMED_GONE
    except OSError:
        return ProcessState.UNVERIFIABLE

    deadline = time.monotonic() + kill_grace_seconds
    while time.monotonic() < deadline:
        st = inspector(pid, expected_start_time)
        if st != ProcessState.CONFIRMED_ALIVE:
            return st
        time.sleep(0.05)

    # Re-verify identity right before SIGKILL!
    st = inspector(pid, expected_start_time)
    if st != ProcessState.CONFIRMED_ALIVE:
        return st
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return ProcessState.CONFIRMED_GONE
    except OSError:
        return ProcessState.UNVERIFIABLE

    for _ in range(40):
        st = inspector(pid, expected_start_time)
        if st != ProcessState.CONFIRMED_ALIVE:
            return st
        time.sleep(0.05)
    return inspector(pid, expected_start_time)


def terminate_pgid(
    pgid: int,
    worker_start_time: str,
    attempt_id: str,
    kill_grace_seconds: float,
    *,
    inspector: Callable[[int, str, str], ProcessState] = inspect_pgid,
) -> ProcessState:
    """Identity-verified SIGTERM -> grace -> re-verify -> SIGKILL for -worker_pgid."""
    st = inspector(pgid, worker_start_time, attempt_id)
    if st != ProcessState.CONFIRMED_ALIVE:
        return st
    try:
        os.kill(-pgid, signal.SIGTERM)
    except ProcessLookupError:
        return ProcessState.CONFIRMED_GONE
    except OSError:
        return ProcessState.UNVERIFIABLE

    deadline = time.monotonic() + kill_grace_seconds
    while time.monotonic() < deadline:
        st = inspector(pgid, worker_start_time, attempt_id)
        if st != ProcessState.CONFIRMED_ALIVE:
            return st
        time.sleep(0.05)

    # Re-verify identity right before SIGKILL!
    st = inspector(pgid, worker_start_time, attempt_id)
    if st != ProcessState.CONFIRMED_ALIVE:
        return st
    try:
        os.kill(-pgid, signal.SIGKILL)
    except ProcessLookupError:
        return ProcessState.CONFIRMED_GONE
    except OSError:
        return ProcessState.UNVERIFIABLE

    for _ in range(40):
        st = inspector(pgid, worker_start_time, attempt_id)
        if st != ProcessState.CONFIRMED_ALIVE:
            return st
        time.sleep(0.05)
    return inspector(pgid, worker_start_time, attempt_id)


def reap_stale_attempts(
    db: BrokerDB,
    config: BrokerConfig,
    *,
    now: float | None = None,
    runner_inspector: Callable[[int, str], ProcessState] = inspect_runner,
    pgid_inspector: Callable[[int, str, str], ProcessState] = inspect_pgid,
    runner_terminator: Callable[[int, str, float], ProcessState] | None = None,
    pgid_terminator: Callable[[int, str, str, float], ProcessState] | None = None,
) -> list[str]:
    """Phase A orphan attempt takeover & reaping (Branch A: worker_pgid IS NULL; Branch B: IS NOT NULL)."""
    ts = time.time() if now is None else now
    grace = float(config.execution_defaults.kill_grace_seconds)
    r_term = runner_terminator or (
        lambda p, st, g: terminate_runner(p, st, g, inspector=runner_inspector)
    )
    p_term = pgid_terminator or (
        lambda pg, st, aid, g: terminate_pgid(pg, st, aid, g, inspector=pgid_inspector)
    )

    reaped: list[str] = []
    for att in db.list_active_attempts():
        aid = att["attempt_id"]
        r_pid = int(att["runner_pid"])
        r_start = str(att["runner_start_time"])
        r_state = runner_inspector(r_pid, r_start)
        status = att["status"]
        lease_exp = float(att["lease_expires_at"])
        t_dead = float(att["turn_deadline_at"]) if att["turn_deadline_at"] is not None else None
        c_req = float(att["cancel_requested_at"]) if att["cancel_requested_at"] is not None else None

        if att["worker_pgid"] is None:
            # --- Branch A: worker_pgid IS NULL (starting + pre-gate cancelling) ---
            triggered = (
                r_state == ProcessState.CONFIRMED_GONE
                or (
                    status == "starting"
                    and (ts >= lease_exp or (t_dead is not None and ts >= t_dead))
                )
                or (status == "cancelling" and c_req is not None and ts >= c_req + grace)
            )
            if not triggered:
                continue
            if r_state == ProcessState.UNVERIFIABLE:
                continue
            if r_state == ProcessState.CONFIRMED_ALIVE:
                # MUST acquire exclusive pre-gate reaping CAS before sending ANY signal!
                if not db.cas_acquire_pre_gate_reap(aid, now=ts):
                    continue
                r_state = r_term(r_pid, r_start, grace)
            if r_state == ProcessState.CONFIRMED_GONE:
                if db.cas_finalize_reaped(aid, expect_pgid_null=True, now=ts):
                    reaped.append(aid)
        else:
            # --- Branch B: worker_pgid IS NOT NULL (running + post-gate cancelling) ---
            pgid = int(att["worker_pgid"])
            w_start = str(att["worker_start_time"] or "")
            triggered = (
                r_state == ProcessState.CONFIRMED_GONE
                or (status == "running" and t_dead is not None and ts > t_dead + grace)
                or (status == "cancelling" and c_req is not None and ts > c_req + grace)
            )
            if not triggered:
                continue
            p_state = pgid_inspector(pgid, w_start, aid)
            if p_state == ProcessState.UNVERIFIABLE:
                continue
            if p_state == ProcessState.CONFIRMED_ALIVE:
                p_state = p_term(pgid, w_start, aid, grace)
            if p_state == ProcessState.CONFIRMED_GONE:
                if db.cas_finalize_reaped(aid, expect_pgid_null=False, now=ts):
                    reaped.append(aid)

    return reaped


def compute_cred_fingerprint(paths: list[Path]) -> str:
    """Compute a deterministic mtime+sha256 fingerprint over credential file(s)."""
    h = hashlib.sha256()
    for p in sorted(paths):
        if not p.is_file():
            h.update(f"MISSING:{p}\n".encode("utf-8"))
            continue
        st = p.stat()
        data = p.read_bytes()
        h.update(f"FILE:{p}:{st.st_size}:{hashlib.sha256(data).hexdigest()}\n".encode("utf-8"))
    return h.hexdigest()


def run_exec_gate(gate_spec_json: str) -> int:
    """Built-in gate helper (`agent-broker _exec-gate`).

    Blocks reading stdin until parent writes a JSON GO signal. On EOF (parent
    died or CAS failed), exits immediately with zero AI CLI execution.
    Right before `os.execvp`, re-verifies cred_fingerprint and turn_deadline_at.
    """
    spec = json.loads(gate_spec_json)
    cmd: list[str] = spec["cmd"]
    cwd: str = spec["cwd"]
    cred_paths = [Path(p) for p in spec.get("cred_paths", [])]
    expected_fp: str | None = spec.get("expected_cred_fingerprint")

    # Block waiting for GO payload from supervisor on stdin pipe
    go_line = sys.stdin.readline()
    if not go_line:
        return 125  # Parent closed gate (CAS failed or parent died) -> never exec!
    try:
        go_msg = json.loads(go_line)
    except Exception:
        return 125
    if not go_msg.get("go"):
        return 125

    turn_deadline_at = go_msg.get("turn_deadline_at")
    if turn_deadline_at is not None and time.time() >= float(turn_deadline_at):
        # Turn budget already exhausted during prep -> ZERO model requests!
        return 124

    if expected_fp and cred_paths:
        actual_fp = compute_cred_fingerprint(cred_paths)
        if actual_fp != expected_fp:
            # Credential changed right before exec -> ZERO model requests!
            return 126

    os.chdir(cwd)
    os.execvp(cmd[0], cmd)
    return 127
