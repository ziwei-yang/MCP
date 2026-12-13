"""Concurrency tests for BrokerDB WAL journal_mode initialization (T1).

Verifies that concurrent initialization of non-WAL legacy DBs and brand-new empty DBs
does not raise ``sqlite3.OperationalError: database is locked``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import selectors
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from typing import Any

import pytest

from agent_broker import db as db_mod
from agent_broker.db import BrokerDB

NEW_SRC = Path(__file__).resolve().parents[1] / "src"
OLD_SRC = Path("/Users/hft/Proj/mcp/src")

EXPECTED_CORE_TABLES = frozenset(
    {
        "config_meta",
        "sequences",
        "tasks",
        "turns",
        "attempts",
        "quota_history",
        "reviews",
        "plan_reviews",
        "plan_apply_rejections",
        "apply_journals",
        "runtime_flags",
        "plan_apply_hook_checks",
        "main_chat_usage_hourly",
        "main_chat_scan_state",
        "main_chat_seen_ids",
        "benchmark_runs",
    }
)


def _create_non_wal_legacy_db(path: Path) -> None:
    """Create a non-WAL (DELETE mode) legacy DB with base SCHEMA_SQL tables."""
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(db_mod.SCHEMA_SQL)
        conn.commit()
        mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
        assert mode_row is not None and str(mode_row[0]).lower() != "wal", (
            f"expected non-WAL legacy db, got {mode_row}"
        )
    finally:
        conn.close()


def _read_journal_mode(path: Path) -> str:
    conn = sqlite3.connect(str(path), timeout=5.0)
    try:
        row = conn.execute("PRAGMA journal_mode;").fetchone()
        assert row is not None
        return str(row[0]).lower()
    finally:
        conn.close()


def _assert_schema_complete(path: Path) -> None:
    conn = sqlite3.connect(str(path), timeout=5.0)
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        missing = EXPECTED_CORE_TABLES - tables
        assert not missing, f"missing tables after init: {sorted(missing)}"
        task_cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        assert {"origin", "plan_stage"} <= task_cols
        att_cols = {row[1] for row in conn.execute("PRAGMA table_info(attempts)").fetchall()}
        assert {"token_status", "token_source"} <= att_cols
        seq_names = {row[0] for row in conn.execute("SELECT name FROM sequences").fetchall()}
        assert {"quota_seq", "review_seq"} <= seq_names
    finally:
        conn.close()


def test_init_on_non_wal_db_succeeds_during_50ms_immediate_tx(tmp_path: Path) -> None:
    """10 rounds: BrokerDB(p) on a non-WAL DB while another connection holds BEGIN IMMEDIATE for 50ms."""
    rounds = 10
    failures: list[str] = []

    for i in range(rounds):
        db_path = tmp_path / f"immediate_tx_{i}.db"
        _create_non_wal_legacy_db(db_path)

        ready = threading.Event()
        holder_errors: list[BaseException] = []

        def _hold_immediate_tx() -> None:
            conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
            try:
                conn.execute("BEGIN IMMEDIATE")
                ready.set()
                time.sleep(0.05)
            except BaseException as exc:
                holder_errors.append(exc)
                ready.set()
            finally:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                finally:
                    conn.close()

        holder = threading.Thread(target=_hold_immediate_tx, daemon=True)
        holder.start()
        try:
            assert ready.wait(timeout=5.0), f"round {i}: holder did not acquire BEGIN IMMEDIATE"
            assert not holder_errors, f"round {i}: holder failed: {holder_errors[0]!r}"
            try:
                BrokerDB(db_path)
            except BaseException as exc:
                failures.append(f"round {i}: {type(exc).__name__}: {exc}")
                continue
        finally:
            holder.join(timeout=5.0)
            assert not holder.is_alive(), f"round {i}: holder thread did not finish"

        assert not holder_errors, f"round {i}: holder failed: {holder_errors[0]!r}"
        assert _read_journal_mode(db_path) == "wal"
        _assert_schema_complete(db_path)

    assert not failures, f"{len(failures)}/{rounds} rounds failed; first={failures[0]}"


def test_concurrent_threads_init_non_wal_and_empty_db(tmp_path: Path) -> None:
    """30 rounds x 4 threads each on non-WAL legacy DBs and brand-new empty DBs."""
    rounds_per_kind = 30
    n_threads = 4
    failures: list[str] = []

    for kind in ("legacy_non_wal", "empty"):
        for r in range(rounds_per_kind):
            db_path = tmp_path / f"threads_{kind}_{r}.db"
            if kind == "legacy_non_wal":
                _create_non_wal_legacy_db(db_path)

            barrier = threading.Barrier(n_threads, timeout=10.0)
            results: list[BaseException | None] = [None] * n_threads

            def _worker(idx: int) -> None:
                try:
                    barrier.wait()
                    BrokerDB(db_path)
                except BaseException as exc:
                    results[idx] = exc

            threads = [
                threading.Thread(target=_worker, args=(idx,), daemon=True)
                for idx in range(n_threads)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15.0)
                assert not t.is_alive(), f"{kind} round {r}: worker thread hung"

            round_errs = [
                f"t{idx}={type(exc).__name__}: {exc}"
                for idx, exc in enumerate(results)
                if exc is not None
            ]
            if round_errs:
                failures.append(f"{kind} round {r}: {', '.join(round_errs)}")
            else:
                assert _read_journal_mode(db_path) == "wal"
                _assert_schema_complete(db_path)

    total_rounds = rounds_per_kind * 2
    assert not failures, f"{len(failures)}/{total_rounds} rounds failed; first={failures[0]}"


_PROC_WORKER_CODE = textwrap.dedent(
    """
    import json
    from pathlib import Path
    import sys

    from agent_broker import db as db_mod
    from agent_broker.db import BrokerDB

    expected_src = Path(sys.argv[1]).resolve()
    loaded = Path(db_mod.__file__).resolve()
    assert loaded.is_relative_to(expected_src), f"loaded {loaded}, expected under {expected_src}"

    print("INIT_OK", flush=True)
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        if line == "QUIT":
            break
        db_path = Path(line)
        print("READY", flush=True)
        go = sys.stdin.readline()
        if not go or go.strip() != "GO":
            break
        try:
            BrokerDB(db_path)
        except BaseException as exc:
            print(
                json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}),
                flush=True,
            )
        else:
            print(json.dumps({"ok": True}), flush=True)
    """
)


def _read_line_with_timeout(
    proc: subprocess.Popen[bytes],
    buf: bytearray,
    timeout: float = 15.0,
) -> str:
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    deadline = time.monotonic() + timeout
    while True:
        nl = buf.find(b"\n")
        if nl != -1:
            line = bytes(buf[:nl]).decode("utf-8", errors="replace").strip()
            del buf[: nl + 1]
            return line
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"timed out waiting for line from worker pid={proc.pid}")
        sel = selectors.DefaultSelector()
        try:
            sel.register(fd, selectors.EVENT_READ)
            events = sel.select(timeout=remaining)
        finally:
            sel.close()
        if not events:
            raise TimeoutError(f"timed out waiting for line from worker pid={proc.pid}")
        chunk = os.read(fd, 4096)
        if not chunk:
            stderr_text = ""
            if proc.stderr is not None:
                try:
                    stderr_text = proc.stderr.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
            raise EOFError(
                f"worker pid={proc.pid} exited unexpectedly (rc={proc.poll()}): {stderr_text}"
            )
        buf.extend(chunk)


def test_concurrent_processes_init_non_wal_and_empty_db(tmp_path: Path) -> None:
    """30 rounds x 4 long-lived processes each on non-WAL legacy DBs and brand-new empty DBs."""
    rounds_per_kind = 30
    n_procs = 4
    env = os.environ.copy()
    env["PYTHONPATH"] = str(NEW_SRC)

    procs: list[subprocess.Popen[bytes]] = []
    bufs: list[bytearray] = []
    failures: list[str] = []

    try:
        for _ in range(n_procs):
            proc = subprocess.Popen(
                [sys.executable, "-B", "-c", _PROC_WORKER_CODE, str(NEW_SRC)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                bufsize=0,
            )
            procs.append(proc)
            bufs.append(bytearray())

        for idx, (proc, buf) in enumerate(zip(procs, bufs)):
            hello = _read_line_with_timeout(proc, buf, timeout=15.0)
            assert hello == "INIT_OK", f"worker {idx} startup handshake failed: {hello!r}"

        for kind in ("legacy_non_wal", "empty"):
            for r in range(rounds_per_kind):
                db_path = tmp_path / f"procs_{kind}_{r}.db"
                if kind == "legacy_non_wal":
                    _create_non_wal_legacy_db(db_path)

                path_line = f"{db_path}\n".encode("utf-8")
                for proc in procs:
                    assert proc.stdin is not None
                    proc.stdin.write(path_line)
                    proc.stdin.flush()

                for idx, (proc, buf) in enumerate(zip(procs, bufs)):
                    ready = _read_line_with_timeout(proc, buf, timeout=15.0)
                    assert ready == "READY", f"{kind} round {r} worker {idx}: expected READY, got {ready!r}"

                for proc in procs:
                    assert proc.stdin is not None
                    proc.stdin.write(b"GO\n")
                    proc.stdin.flush()

                round_errs: list[str] = []
                for idx, (proc, buf) in enumerate(zip(procs, bufs)):
                    raw_res = _read_line_with_timeout(proc, buf, timeout=15.0)
                    payload = json.loads(raw_res)
                    if not payload.get("ok"):
                        round_errs.append(f"p{idx}={payload.get('error')}")

                if round_errs:
                    failures.append(f"{kind} round {r}: {', '.join(round_errs)}")
                else:
                    assert _read_journal_mode(db_path) == "wal"
                    _assert_schema_complete(db_path)
    finally:
        for proc in procs:
            if proc.stdin is not None and not proc.stdin.closed:
                try:
                    proc.stdin.write(b"QUIT\n")
                    proc.stdin.flush()
                except OSError:
                    pass
                try:
                    proc.stdin.close()
                except OSError:
                    pass
        for proc in procs:
            try:
                proc.wait(timeout=15.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5.0)

    for idx, proc in enumerate(procs):
        stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        assert proc.returncode == 0, f"worker {idx} exited rc={proc.returncode}: {stderr_out}"

    total_rounds = rounds_per_kind * 2
    assert not failures, f"{len(failures)}/{total_rounds} rounds failed; first={failures[0]}"


def test_wal_db_never_executes_journal_mode_write_on_init_read_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An already-WAL DB must never execute journal_mode=<...> on init, write, or read."""
    db_path = tmp_path / "already_wal.db"
    BrokerDB(db_path)
    assert _read_journal_mode(db_path) == "wal"

    orig_connect = db_mod.sqlite3.connect
    phase_sql: dict[str, list[str]] = {"init": [], "write": [], "read": []}
    current_phase = "init"

    def _traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = orig_connect(*args, **kwargs)
        phase = current_phase
        conn.set_trace_callback(phase_sql[phase].append)
        return conn

    monkeypatch.setattr(db_mod.sqlite3, "connect", _traced_connect)

    current_phase = "init"
    db = BrokerDB(db_path)

    current_phase = "write"
    with db.immediate() as conn:
        conn.execute("UPDATE sequences SET val = val + 1 WHERE name = 'quota_seq'")

    current_phase = "read"
    with db.readonly() as conn:
        row = conn.execute("SELECT val FROM sequences WHERE name = 'quota_seq'").fetchone()
        assert row is not None and int(row["val"]) >= 1

    write_pattern = re.compile(r"(?i)journal_mode\s*=")
    read_pattern = re.compile(r"(?i)^\s*PRAGMA\s+journal_mode\s*;?\s*$")

    all_sql = phase_sql["init"] + phase_sql["write"] + phase_sql["read"]
    write_hits = [s for s in all_sql if write_pattern.search(s)]
    assert write_hits == [], f"unexpected journal_mode write statements: {write_hits}"

    init_reads = [s for s in phase_sql["init"] if read_pattern.match(s)]
    write_reads = [s for s in phase_sql["write"] if read_pattern.match(s)]
    read_reads = [s for s in phase_sql["read"] if read_pattern.match(s)]
    assert len(init_reads) == 1, f"expected 1 journal_mode query on init, got {init_reads}"
    assert write_reads == [], f"unexpected journal_mode query on write: {write_reads}"
    assert read_reads == [], f"unexpected journal_mode query on read: {read_reads}"


def test_wal_switch_retry_exhaustion_raises_operational_error_with_no_tables(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When another connection holds BEGIN IMMEDIATE on a 0-byte non-WAL DB, retries exhaust and no tables are created."""
    db_path = tmp_path / "empty_locked.db"
    db_path.touch()

    orig_sleep = db_mod.time.sleep
    sleeps: list[float] = []

    def _spy_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        orig_sleep(seconds)

    monkeypatch.setattr(db_mod.time, "sleep", _spy_sleep)

    holder = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        t0 = time.monotonic()
        with pytest.raises(sqlite3.OperationalError) as exc_info:
            BrokerDB(db_path)
        elapsed = time.monotonic() - t0
    finally:
        try:
            if holder.in_transaction:
                holder.execute("ROLLBACK")
        finally:
            holder.close()

    code = getattr(exc_info.value, "sqlite_errorcode", None)
    assert code is not None and (code & 0xFF) == sqlite3.SQLITE_BUSY, (
        f"expected SQLITE_BUSY, got code={code!r}, exc={exc_info.value!r}"
    )
    assert len(sleeps) == 12, f"expected 12 retry sleeps before exhaustion, got {len(sleeps)}"
    assert elapsed < 5.0, f"retry exhaustion exceeded 5.0s: {elapsed:.3f}s"

    check = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        tables = {
            row[0]
            for row in check.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        mode_row = check.execute("PRAGMA journal_mode;").fetchone()
        assert tables == set(), f"expected no tables created after WAL switch failure, got {tables}"
        assert mode_row is not None and str(mode_row[0]).lower() == "delete"
    finally:
        check.close()


def test_wal_switch_non_lock_error_and_non_wal_return_do_not_proceed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-lock errors (SQLITE_READONLY) and non-WAL PRAGMA return values fail immediately without creating tables."""
    # (a) Read-only (0o444) non-WAL DB: fails immediately with SQLITE_READONLY, 0 sleeps, no new tables.
    ro_path = tmp_path / "readonly_non_wal.db"
    setup_conn = sqlite3.connect(str(ro_path))
    try:
        setup_conn.execute("CREATE TABLE existing_marker (id INTEGER PRIMARY KEY)")
        setup_conn.commit()
    finally:
        setup_conn.close()

    sleeps: list[float] = []
    monkeypatch.setattr(db_mod.time, "sleep", sleeps.append)

    os.chmod(ro_path, 0o444)
    try:
        with pytest.raises(sqlite3.OperationalError) as ro_exc_info:
            BrokerDB(ro_path)
    finally:
        os.chmod(ro_path, 0o644)

    ro_code = getattr(ro_exc_info.value, "sqlite_errorcode", None)
    assert ro_code is not None and (ro_code & 0xFF) == sqlite3.SQLITE_READONLY, (
        f"expected SQLITE_READONLY (8), got code={ro_code!r}, exc={ro_exc_info.value!r}"
    )
    assert sleeps == [], f"SQLITE_READONLY must not retry, slept {sleeps}"

    ro_check = sqlite3.connect(str(ro_path), timeout=5.0)
    try:
        ro_tables = {
            row[0]
            for row in ro_check.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert ro_tables == {"existing_marker"}, f"unexpected tables on readonly db: {ro_tables}"
    finally:
        ro_check.close()

    # (b) Proxy connection intercepting PRAGMA journal_mode=WAL; to return ('delete',).
    non_wal_path = tmp_path / "non_wal_return.db"
    sleeps.clear()
    wal_write_re = re.compile(r"(?i)^\s*PRAGMA\s+journal_mode\s*=\s*WAL\s*;?\s*$")

    class _DummyCursor:
        def __init__(self, row: tuple[str, ...]) -> None:
            self._row = row

        def fetchone(self) -> tuple[str, ...]:
            return self._row

    class _ProxyConn:
        def __init__(self, real_conn: sqlite3.Connection) -> None:
            self._conn = real_conn

        def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
            if wal_write_re.match(sql):
                return _DummyCursor(("delete",))
            return self._conn.execute(sql, *args, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._conn, name)

    orig_broker_connect = BrokerDB._connect
    monkeypatch.setattr(BrokerDB, "_connect", lambda self: _ProxyConn(orig_broker_connect(self)))

    with pytest.raises(sqlite3.OperationalError, match="failed to enable WAL"):
        BrokerDB(non_wal_path)

    assert sleeps == [], f"non-WAL return must not retry, slept {sleeps}"

    nw_check = sqlite3.connect(str(non_wal_path), timeout=5.0)
    try:
        nw_tables = {
            row[0]
            for row in nw_check.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert nw_tables == set(), f"expected empty sqlite_master on non-WAL return, got {nw_tables}"
    finally:
        nw_check.close()


_OLD_SRC_PROBE_CODE = textwrap.dedent(
    """
    import inspect
    import json
    from pathlib import Path
    import sys

    from agent_broker import db as db_mod

    expected_src = Path(sys.argv[1]).resolve()
    loaded = Path(db_mod.__file__).resolve()
    assert loaded.is_relative_to(expected_src), f"loaded {loaded}, expected under {expected_src}"
    connect_src = inspect.getsource(db_mod.BrokerDB._connect)
    print(
        json.dumps(
            {
                "loaded": str(loaded),
                "has_wal_in_connect": "PRAGMA journal_mode=WAL" in connect_src,
            }
        )
    )
    """
)


def _require_old_wal_connect_src() -> Path:
    """Verify OLD_SRC is a distinct readable baseline whose BrokerDB._connect still sets WAL."""
    loaded_new = Path(db_mod.__file__).resolve()
    assert loaded_new.is_relative_to(NEW_SRC.resolve()), (
        f"parent process loaded {loaded_new}, expected under {NEW_SRC.resolve()}"
    )

    old_db_py = OLD_SRC / "agent_broker" / "db.py"
    if not OLD_SRC.is_dir() or not old_db_py.is_file():
        pytest.skip(f"OLD_SRC not available at {OLD_SRC}")
    if OLD_SRC.resolve() == NEW_SRC.resolve():
        pytest.skip(f"OLD_SRC equals NEW_SRC ({OLD_SRC}); dual-version check requires separate worktree")
    try:
        old_db_py.read_text(encoding="utf-8")
    except OSError as exc:
        pytest.skip(f"OLD_SRC unreadable at {OLD_SRC}: {exc}")

    env = os.environ.copy()
    env["PYTHONPATH"] = str(OLD_SRC)
    proc = subprocess.run(
        [sys.executable, "-B", "-c", _OLD_SRC_PROBE_CODE, str(OLD_SRC)],
        env=env,
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip(f"OLD_SRC probe failed (rc={proc.returncode}): {proc.stderr.strip()}")
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    if not lines:
        pytest.skip("OLD_SRC probe produced no output")
    probe = json.loads(lines[-1])
    if not probe.get("has_wal_in_connect"):
        pytest.skip(
            f"OLD_SRC ({probe.get('loaded')}) no longer executes PRAGMA journal_mode=WAL in _connect()"
        )
    return OLD_SRC


_OLD_CONTINUOUS_RW_CODE = textwrap.dedent(
    """
    import json
    import os
    from pathlib import Path
    import selectors
    import sys
    import time

    from agent_broker import db as db_mod
    from agent_broker.db import BrokerDB

    expected_src = Path(sys.argv[1]).resolve()
    db_path = Path(sys.argv[2])
    loaded = Path(db_mod.__file__).resolve()
    assert loaded.is_relative_to(expected_src), f"loaded {loaded}, expected under {expected_src}"

    db = BrokerDB(db_path)
    print("READY", flush=True)

    stdin_fd = sys.stdin.fileno()
    in_buf = bytearray()

    def _read_cmd_blocking(timeout: float) -> str | None:
        deadline = time.monotonic() + timeout
        while True:
            nl = in_buf.find(b"\\n")
            if nl != -1:
                line = bytes(in_buf[:nl]).decode("utf-8", errors="replace").strip()
                del in_buf[: nl + 1]
                return line
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            sel = selectors.DefaultSelector()
            try:
                sel.register(stdin_fd, selectors.EVENT_READ)
                events = sel.select(timeout=remaining)
            finally:
                sel.close()
            if not events:
                return None
            chunk = os.read(stdin_fd, 4096)
            if not chunk:
                return None
            in_buf.extend(chunk)

    def _poll_stop() -> bool:
        sel = selectors.DefaultSelector()
        try:
            sel.register(stdin_fd, selectors.EVENT_READ)
            events = sel.select(timeout=0.0)
        finally:
            sel.close()
        if events:
            chunk = os.read(stdin_fd, 4096)
            if not chunk:
                return True
            in_buf.extend(chunk)
        while True:
            nl = in_buf.find(b"\\n")
            if nl == -1:
                return False
            cmd = bytes(in_buf[:nl]).decode("utf-8", errors="replace").strip()
            del in_buf[: nl + 1]
            if cmd == "STOP":
                return True

    start_cmd = _read_cmd_blocking(10.0)
    if start_cmd != "START":
        print(json.dumps({"overlap_iters": 0, "error": f"expected START, got {start_cmd!r}"}), flush=True)
        sys.exit(1)

    overlap_iters = 0
    overlap_notified = False
    err_msg = None
    loop_t0 = time.monotonic()
    try:
        while time.monotonic() - loop_t0 < 10.0:
            if _poll_stop():
                break
            with db.immediate() as conn:
                conn.execute("UPDATE sequences SET val = val + 1 WHERE name = 'quota_seq'")
            with db.readonly() as conn:
                row = conn.execute("SELECT val FROM sequences WHERE name = 'quota_seq'").fetchone()
                if row is None:
                    raise RuntimeError("missing quota_seq row")
            overlap_iters += 1
            if not overlap_notified and overlap_iters >= 20:
                print("OVERLAP_OK", flush=True)
                overlap_notified = True
    except BaseException as exc:
        err_msg = f"{type(exc).__name__}: {exc}"

    print(json.dumps({"overlap_iters": overlap_iters, "error": err_msg}), flush=True)
    if err_msg is not None:
        sys.exit(1)
    """
)


def _drain_nonblocking_lines(proc: subprocess.Popen[bytes], buf: bytearray) -> list[str]:
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    sel = selectors.DefaultSelector()
    try:
        sel.register(fd, selectors.EVENT_READ)
        if sel.select(timeout=0.0):
            chunk = os.read(fd, 4096)
            if chunk:
                buf.extend(chunk)
    finally:
        sel.close()
    lines: list[str] = []
    while True:
        nl = buf.find(b"\n")
        if nl == -1:
            break
        lines.append(bytes(buf[:nl]).decode("utf-8", errors="replace").strip())
        del buf[: nl + 1]
    return lines


def test_dual_version_wal_db_old_continuous_rw_with_new_init_and_rw(tmp_path: Path) -> None:
    """S3(a): On an already-WAL DB, old version continuously R/Ws while new version inits and R/Ws."""
    old_src = _require_old_wal_connect_src()
    db_path = tmp_path / "dual_wal.db"
    BrokerDB(db_path)
    assert _read_journal_mode(db_path) == "wal"

    env = os.environ.copy()
    env["PYTHONPATH"] = str(old_src)
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", _OLD_CONTINUOUS_RW_CODE, str(old_src), str(db_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        bufsize=0,
    )
    buf = bytearray()
    overlap_ok_count = 0
    new_rounds = 0
    overlap_duration = 0.0
    rem_stdout = b""
    rem_stderr = b""

    try:
        ready = _read_line_with_timeout(proc, buf, timeout=10.0)
        assert ready == "READY", f"old worker did not emit READY, got {ready!r}"

        assert proc.stdin is not None
        proc.stdin.write(b"START\n")
        proc.stdin.flush()
        t0 = time.monotonic()

        while time.monotonic() - t0 < 10.0:
            new_db = BrokerDB(db_path)
            with new_db.immediate() as conn:
                conn.execute("UPDATE sequences SET val = val + 1 WHERE name = 'review_seq'")
            with new_db.readonly() as conn:
                row = conn.execute("SELECT val FROM sequences WHERE name = 'review_seq'").fetchone()
                assert row is not None and int(row["val"]) >= 1
            new_rounds += 1

            for ln in _drain_nonblocking_lines(proc, buf):
                if ln == "OVERLAP_OK":
                    overlap_ok_count += 1

            if overlap_ok_count >= 1 and new_rounds >= 20 and (time.monotonic() - t0) >= 0.3:
                break

        overlap_duration = time.monotonic() - t0
    finally:
        if proc.stdin is not None and not proc.stdin.closed:
            try:
                proc.stdin.write(b"STOP\n")
                proc.stdin.flush()
            except OSError:
                pass
        try:
            rem_stdout, rem_stderr = proc.communicate(timeout=10.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            rem_stdout, rem_stderr = proc.communicate(timeout=5.0)

    buf.extend(rem_stdout)
    tail_lines = [
        ln.strip()
        for ln in bytes(buf).decode("utf-8", errors="replace").splitlines()
        if ln.strip()
    ]
    for ln in tail_lines:
        if ln == "OVERLAP_OK":
            overlap_ok_count += 1
    json_lines = [ln for ln in tail_lines if ln.startswith("{")]

    stderr_text = rem_stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, f"old worker failed (rc={proc.returncode}): {stderr_text}; tail={tail_lines}"
    assert json_lines, f"old worker produced no JSON summary: tail={tail_lines}, stderr={stderr_text}"
    summary = json.loads(json_lines[-1])

    assert overlap_ok_count == 1, f"expected OVERLAP_OK exactly once, got {overlap_ok_count}"
    assert summary.get("error") is None, f"old worker error: {summary}"
    assert int(summary.get("overlap_iters", 0)) >= 20, f"old overlap_iters < 20: {summary}"
    assert new_rounds >= 20, f"new_rounds < 20: {new_rounds}"
    assert overlap_duration >= 0.3, f"overlap_duration < 0.3s: {overlap_duration:.3f}s"
    assert _read_journal_mode(db_path) == "wal"


def test_dual_version_non_wal_db_simultaneous_start(tmp_path: Path) -> None:
    """S3(b): 10 rounds of simultaneous old + new BrokerDB(p) on non-WAL DBs; new must have 0 errors."""
    old_src = _require_old_wal_connect_src()
    rounds = 10

    old_env = os.environ.copy()
    old_env["PYTHONPATH"] = str(old_src)
    new_env = os.environ.copy()
    new_env["PYTHONPATH"] = str(NEW_SRC)

    old_proc = subprocess.Popen(
        [sys.executable, "-B", "-c", _PROC_WORKER_CODE, str(old_src)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=old_env,
        bufsize=0,
    )
    new_proc = subprocess.Popen(
        [sys.executable, "-B", "-c", _PROC_WORKER_CODE, str(NEW_SRC)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=new_env,
        bufsize=0,
    )
    old_buf = bytearray()
    new_buf = bytearray()
    old_errors: list[str] = []
    new_errors: list[str] = []
    old_stderr = b""
    new_stderr = b""

    try:
        assert _read_line_with_timeout(old_proc, old_buf, timeout=15.0) == "INIT_OK"
        assert _read_line_with_timeout(new_proc, new_buf, timeout=15.0) == "INIT_OK"

        for r in range(rounds):
            db_path = tmp_path / f"dual_non_wal_{r}.db"
            _create_non_wal_legacy_db(db_path)
            path_line = f"{db_path}\n".encode("utf-8")

            assert old_proc.stdin is not None and new_proc.stdin is not None
            old_proc.stdin.write(path_line)
            old_proc.stdin.flush()
            new_proc.stdin.write(path_line)
            new_proc.stdin.flush()

            assert _read_line_with_timeout(old_proc, old_buf, timeout=15.0) == "READY"
            assert _read_line_with_timeout(new_proc, new_buf, timeout=15.0) == "READY"

            old_proc.stdin.write(b"GO\n")
            old_proc.stdin.flush()
            new_proc.stdin.write(b"GO\n")
            new_proc.stdin.flush()

            old_res = json.loads(_read_line_with_timeout(old_proc, old_buf, timeout=15.0))
            new_res = json.loads(_read_line_with_timeout(new_proc, new_buf, timeout=15.0))

            if not old_res.get("ok"):
                err = str(old_res.get("error", ""))
                old_errors.append(f"round {r}: {err}")
                assert "database is locked" in err.lower(), (
                    f"unexpected non-lock error from old version in round {r}: {err}"
                )
            if not new_res.get("ok"):
                new_errors.append(f"round {r}: {new_res.get('error')}")
            else:
                assert _read_journal_mode(db_path) == "wal"
                _assert_schema_complete(db_path)
    finally:
        for proc in (old_proc, new_proc):
            if proc.stdin is not None and not proc.stdin.closed:
                try:
                    proc.stdin.write(b"QUIT\n")
                    proc.stdin.flush()
                except OSError:
                    pass
        try:
            _, old_stderr = old_proc.communicate(timeout=15.0)
        except subprocess.TimeoutExpired:
            old_proc.kill()
            _, old_stderr = old_proc.communicate(timeout=5.0)
        try:
            _, new_stderr = new_proc.communicate(timeout=15.0)
        except subprocess.TimeoutExpired:
            new_proc.kill()
            _, new_stderr = new_proc.communicate(timeout=5.0)

    print(
        f"[dual_version_non_wal] rounds={rounds} new_errors={len(new_errors)} "
        f"old_locked_errors={len(old_errors)}"
    )
    assert old_proc.returncode == 0, f"old worker rc={old_proc.returncode}: {old_stderr.decode('utf-8', 'replace')}"
    assert new_proc.returncode == 0, f"new worker rc={new_proc.returncode}: {new_stderr.decode('utf-8', 'replace')}"
    assert new_errors == [], f"new version had {len(new_errors)}/{rounds} errors: {new_errors}"
