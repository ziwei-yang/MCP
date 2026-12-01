"""Tests for automatic/periodic GC, 72h retention, worktree pruning, and session LRU cap."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import time

import pytest

from agent_broker import runner as runner_mod
from agent_broker.config import DEFAULT_CONFIG_YAML
from agent_broker.runner import BrokerService


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    out = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    return out


def _make_service(tmp_path: Path, extra_exec_yaml: str = "") -> BrokerService:
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "config.yaml"
    state_dir = tmp_path / "state"
    text = DEFAULT_CONFIG_YAML
    if extra_exec_yaml:
        text = text.replace("    max_log_bytes: 10485760", f"    max_log_bytes: 10485760\n{extra_exec_yaml}")
    cfg_path.write_text(text, encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    return BrokerService(config_path=cfg_path, state_dir=state_dir)


def _seed_task(
    svc: BrokerService,
    *,
    task_id: str,
    mode: str = "write",
    apply_status: str = "none",
    updated_at: float,
    repo_root: str = "/tmp/fake",
    attempt_status: str = "completed",
    worktree_path: str | None = None,
) -> None:
    with svc.db.immediate() as conn:
        conn.execute(
            """
            INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid,
                              worktree_path, latest_turn_id, apply_status, created_at, updated_at)
            VALUES (?, 'implement', ?, ?, ?, 'main', 'abc', ?, 1, ?, ?, ?)
            """,
            (task_id, mode, repo_root, repo_root, worktree_path, apply_status, updated_at, updated_at),
        )
        conn.execute(
            "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES (?, 1, 'p', ?, ?)",
            (task_id, attempt_status, updated_at),
        )
        conn.execute(
            """
            INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver,
                                 quota_scope_id, model_id, pool_name, tier_name, config_generation,
                                 runner_pid, runner_start_time, lease_expires_at, started_at)
            VALUES (?, ?, 1, ?, 'neo_acc01', 'agy_acc01', 'agy', 'agy:s:gemini', 'gemini-4-neon-high',
                    'execution', 'primary', 1, 999999, '0', ?, ?)
            """,
            (f"a-{task_id}", task_id, attempt_status, updated_at + 600, updated_at),
        )


def _touch_age(path: Path, ts: float) -> None:
    os.utime(path, (ts, ts))


def test_gc_prunes_expired_unapplied_worktrees_sessions_and_protects_recent_and_non_task_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner_mod, "_free_disk_bytes", lambda _p: 100 * (1024 ** 3))
    svc = _make_service(tmp_path)
    repo = tmp_path / "repo"
    base_oid = _init_git_repo(repo)
    now = 1_800_000_000.0
    old_ts = now - (80 * 3600)  # 80h > 72h default
    fresh_ts = now - (24 * 3600)  # 24h < 72h default

    # 1. Abandoned unapplied write task > 72h -> MUST be pruned (previously leaked forever)
    wt_old = svc.state_dir / "worktrees" / "t-aaaaaaaaaa"
    wt_old.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "worktree", "add", "--detach", str(wt_old), base_oid], cwd=repo, check=True)
    _touch_age(wt_old, old_ts)
    sess_old = svc.state_dir / "task_sessions" / "t-aaaaaaaaaa"
    sess_old.mkdir(parents=True, exist_ok=True)
    (sess_old / "data.bin").write_bytes(b"x" * 1024)
    _touch_age(sess_old, old_ts)
    log_old = svc.state_dir / "logs" / "t-aaaaaaaaaa_t1_a1.log"
    log_old.parent.mkdir(parents=True, exist_ok=True)
    log_old.write_text("old\n", encoding="utf-8")
    _touch_age(log_old, old_ts)
    _seed_task(
        svc,
        task_id="t-aaaaaaaaaa",
        mode="write",
        apply_status="none",
        updated_at=old_ts,
        repo_root=str(repo),
        worktree_path=str(wt_old),
    )

    # 2. Recent unapplied write task < 72h -> MUST stay protected
    wt_fresh = svc.state_dir / "worktrees" / "t-bbbbbbbbbb"
    subprocess.run(["git", "worktree", "add", "--detach", str(wt_fresh), base_oid], cwd=repo, check=True)
    _touch_age(wt_fresh, fresh_ts)
    sess_fresh = svc.state_dir / "task_sessions" / "t-bbbbbbbbbb"
    sess_fresh.mkdir(parents=True, exist_ok=True)
    _touch_age(sess_fresh, fresh_ts)
    _seed_task(
        svc,
        task_id="t-bbbbbbbbbb",
        mode="write",
        apply_status="none",
        updated_at=fresh_ts,
        repo_root=str(repo),
        worktree_path=str(wt_fresh),
    )

    # 3. Stray applied worktree < 72h -> worktree pruned immediately, session kept within 72h
    wt_applied = svc.state_dir / "worktrees" / "t-ccccccccce"
    wt_applied.mkdir(parents=True, exist_ok=True)
    _touch_age(wt_applied, fresh_ts)
    sess_applied = svc.state_dir / "task_sessions" / "t-ccccccccce"
    sess_applied.mkdir(parents=True, exist_ok=True)
    _touch_age(sess_applied, fresh_ts)
    _seed_task(
        svc,
        task_id="t-ccccccccce",
        mode="write",
        apply_status="applied",
        updated_at=fresh_ts,
        repo_root=str(repo),
        worktree_path=str(wt_applied),
    )

    # 4. Task with old outer dir mtime (100h) but recent reply_task (updated_at = 2h ago) -> protected!
    sess_replied = svc.state_dir / "task_sessions" / "t-dddddddddd"
    sess_replied.mkdir(parents=True, exist_ok=True)
    _touch_age(sess_replied, now - (100 * 3600))
    _seed_task(
        svc,
        task_id="t-dddddddddd",
        mode="read_only",
        apply_status="none",
        updated_at=now - (2 * 3600),
        repo_root=str(repo),
    )

    # 5. Non-broker sibling directory inside worktrees/ (e.g. build dep) -> MUST NEVER be touched
    sibling = svc.state_dir / "worktrees" / "01_shared_headers"
    sibling.mkdir(parents=True, exist_ok=True)
    _touch_age(sibling, old_ts)

    # 6. Conflict manual task > 72h -> MUST stay protected regardless of age
    wt_conflict = svc.state_dir / "worktrees" / "t-eeeeeeeeee"
    wt_conflict.mkdir(parents=True, exist_ok=True)
    _touch_age(wt_conflict, old_ts)
    _seed_task(
        svc,
        task_id="t-eeeeeeeeee",
        mode="write",
        apply_status="conflict_manual",
        updated_at=old_ts,
        repo_root=str(repo),
        worktree_path=str(wt_conflict),
    )

    res = svc.gc(now=now)
    assert res["pruned_worktrees"] == 2  # t-aaaaaaaaaa (expired) + t-ccccccccce (stray applied)
    assert res["pruned_sessions"] == 1  # t-aaaaaaaaaa
    assert res["pruned_logs"] == 1
    assert not wt_old.exists()
    assert not sess_old.exists()
    assert not log_old.exists()
    assert wt_fresh.exists() and sess_fresh.exists()
    assert not wt_applied.exists() and sess_applied.exists()
    assert sess_replied.exists()
    assert sibling.exists()
    assert wt_conflict.exists()

    # Pruned worktree_path cleared in DB
    with svc.db.readonly() as conn:
        row_old = conn.execute("SELECT worktree_path FROM tasks WHERE task_id='t-aaaaaaaaaa'").fetchone()
        assert row_old["worktree_path"] is None


def test_gc_sessions_lru_cap_evicts_oldest_non_protected_first(tmp_path: Path) -> None:
    # Cap task_sessions at 1 MB; seed three 600 KB sessions within 72h (1 protected, 2 evictable).
    svc = _make_service(tmp_path, extra_exec_yaml="    max_sessions_mb: 1")
    now = 1_800_000_000.0

    for tid, age_h, apply_status, mode in (
        ("t-1111111111", 30, "applied", "write"),  # oldest evictable
        ("t-2222222222", 10, "applied", "write"),  # newer evictable
        ("t-3333333333", 40, "conflict_manual", "write"),  # oldest overall, but PROTECTED
    ):
        ts = now - age_h * 3600
        d = svc.state_dir / "task_sessions" / tid
        d.mkdir(parents=True, exist_ok=True)
        (d / "blob.bin").write_bytes(b"a" * (600 * 1024))
        _touch_age(d, ts)
        _seed_task(svc, task_id=tid, mode=mode, apply_status=apply_status, updated_at=ts)

    # Total = 1.8 MB > 1 MB cap; evicting t-1111111111 drops to 1.2 MB (still > 1 MB),
    # evicting t-2222222222 drops to 0.6 MB <= 1 MB; protected t-3333333333 must survive.
    res = svc.gc(now=now)
    assert res["pruned_sessions"] == 0
    assert res["pruned_sessions_cap"] == 2
    assert not (svc.state_dir / "task_sessions" / "t-1111111111").exists()
    assert not (svc.state_dir / "task_sessions" / "t-2222222222").exists()
    assert (svc.state_dir / "task_sessions" / "t-3333333333").exists()


def test_maybe_auto_gc_throttling_and_disable(tmp_path: Path) -> None:
    svc = _make_service(tmp_path, extra_exec_yaml="    auto_gc_interval_seconds: 3600")
    t0 = 1_800_000_000.0

    first = svc.maybe_auto_gc(now=t0)
    assert first is not None
    assert (svc.state_dir / "last_gc_at").is_file()

    # Within 1h -> skipped
    assert svc.maybe_auto_gc(now=t0 + 1800) is None
    # Past 1h -> runs again
    assert svc.maybe_auto_gc(now=t0 + 3601) is not None

    # Disabled when set to 0
    svc_off = _make_service(tmp_path / "off", extra_exec_yaml="    auto_gc_interval_seconds: 0")
    assert svc_off.maybe_auto_gc(now=t0) is None


def test_maybe_auto_gc_skips_when_lock_held_and_respects_manual_gc(tmp_path: Path) -> None:
    import fcntl

    svc = _make_service(tmp_path, extra_exec_yaml="    auto_gc_interval_seconds: 3600")
    t0 = 1_800_000_000.0

    # Hold gc.lock from a separate fd -> maybe_auto_gc must skip immediately without blocking.
    lock_path = svc.state_dir / "gc.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        try:
            assert svc.maybe_auto_gc(now=t0) is None
        finally:
            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)

    # Once released, manual gc() runs and updates last_gc_at, so immediate maybe_auto_gc skips.
    svc.gc(now=t0)
    assert svc.maybe_auto_gc(now=t0 + 60) is None
    assert svc.maybe_auto_gc(now=t0 + 3601) is not None


def test_gc_low_disk_force_evicts_single_oldest_unused_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc = _make_service(tmp_path)  # default min_free_disk_gb = 15
    repo = tmp_path / "repo"
    base_oid = _init_git_repo(repo)
    now = 1_800_000_000.0
    wt_root = svc.state_dir / "worktrees"
    wt_root.mkdir(parents=True, exist_ok=True)

    def _add_wt(
        tid: str,
        age_h: float,
        *,
        apply_status: str = "none",
        attempt_status: str = "completed",
        git_wt: bool = False,
    ) -> Path:
        ts = now - age_h * 3600
        d = wt_root / tid
        if git_wt:
            subprocess.run(["git", "worktree", "add", "--detach", str(d), base_oid], cwd=repo, check=True)
        else:
            d.mkdir(parents=True, exist_ok=True)
        _touch_age(d, ts)
        _seed_task(
            svc,
            task_id=tid,
            mode="write",
            apply_status=apply_status,
            updated_at=ts,
            repo_root=str(repo),
            attempt_status=attempt_status,
            worktree_path=str(d),
        )
        return d

    # In-use tasks (older than unused ones, MUST still stay protected even under low disk):
    wt_running = _add_wt("t-1111111111", 50, attempt_status="running")
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE attempts SET runner_pid = ?, lease_expires_at = ?, turn_deadline_at = ? WHERE task_id = 't-1111111111'",
            (os.getpid(), now + 3600, now + 3600),
        )
    wt_conflict = _add_wt("t-2222222222", 48, apply_status="conflict_manual")
    wt_queued = _add_wt("t-3333333333", 45, attempt_status="queued")
    wt_review = _add_wt("t-4444444444", 44)
    with svc.db.immediate() as conn:
        conn.execute(
            """
            INSERT INTO reviews(review_task_id, review_turn_id, source_task_id, source_turn_id, patch_sha256, verdict)
            VALUES ('t-rev1111111', 1, 't-4444444444', 1, 'sha', 'pending')
            """
        )
    # Non-broker sibling dir (oldest of all, MUST NEVER be touched):
    sibling = wt_root / "01_shared_headers"
    sibling.mkdir(parents=True, exist_ok=True)
    _touch_age(sibling, now - 60 * 3600)

    # Two recent (< 72h) UNUSED worktrees:
    wt_oldest_unused = _add_wt("t-aaaaaaaaaa", 20, git_wt=True)
    wt_newer_unused = _add_wt("t-bbbbbbbbbb", 5, git_wt=True)

    # 1. Free disk > 15 GiB -> no forced eviction.
    monkeypatch.setattr(runner_mod, "_free_disk_bytes", lambda _p: 16 * (1024 ** 3))
    r_ok = svc.gc(now=now)
    assert r_ok["pruned_worktrees"] == 0
    assert r_ok["pruned_worktrees_low_disk"] == 0
    assert r_ok["low_disk_evicted_task_id"] is None
    assert wt_oldest_unused.exists() and wt_newer_unused.exists()

    # 2. Free disk == 15 GiB -> force-evicts ONLY the single oldest unused worktree (t-aaaaaaaaaa).
    monkeypatch.setattr(runner_mod, "_free_disk_bytes", lambda _p: 15 * (1024 ** 3))
    r_low1 = svc.gc(now=now)
    assert r_low1["pruned_worktrees"] == 1
    assert r_low1["pruned_worktrees_low_disk"] == 1
    assert r_low1["low_disk_evicted_task_id"] == "t-aaaaaaaaaa"
    assert not wt_oldest_unused.exists()
    assert wt_newer_unused.exists()
    assert wt_running.exists() and wt_conflict.exists() and wt_queued.exists() and wt_review.exists() and sibling.exists()
    with svc.db.readonly() as conn:
        assert conn.execute("SELECT worktree_path FROM tasks WHERE task_id='t-aaaaaaaaaa'").fetchone()["worktree_path"] is None

    # 3. Trigger cadence of maybe_auto_gc is unchanged even under low disk (still throttled within 3600s).
    monkeypatch.setattr(runner_mod, "_free_disk_bytes", lambda _p: 5 * (1024 ** 3))
    assert svc.maybe_auto_gc(now=now + 60) is None
    assert wt_newer_unused.exists()

    # 4. Next GC call while still <= 15 GiB evicts the next-oldest unused worktree (t-bbbbbbbbbb).
    r_low2 = svc.gc(now=now + 60)
    assert r_low2["pruned_worktrees_low_disk"] == 1
    assert r_low2["low_disk_evicted_task_id"] == "t-bbbbbbbbbb"
    assert not wt_newer_unused.exists()

    # 5. Another GC call when only in-use worktrees remain -> evicts 0.
    r_low3 = svc.gc(now=now + 120)
    assert r_low3["pruned_worktrees_low_disk"] == 0
    assert r_low3["low_disk_evicted_task_id"] is None
    assert wt_running.exists() and wt_conflict.exists() and wt_queued.exists() and wt_review.exists() and sibling.exists()

    # 6. Disabled when min_free_disk_gb = 0.
    svc_off = _make_service(tmp_path / "off", extra_exec_yaml="    min_free_disk_gb: 0")
    wt_off = svc_off.state_dir / "worktrees" / "t-cccccccccc"
    wt_off.mkdir(parents=True, exist_ok=True)
    _touch_age(wt_off, now - 10 * 3600)
    _seed_task(svc_off, task_id="t-cccccccccc", mode="write", apply_status="none", updated_at=now - 10 * 3600, worktree_path=str(wt_off))
    r_off = svc_off.gc(now=now)
    assert r_off["pruned_worktrees_low_disk"] == 0
    assert wt_off.exists()
