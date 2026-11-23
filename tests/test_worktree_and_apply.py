"""Tests for Git worktree baseline, immutable patch artifacts, review gate, and apply crash recovery (§5 3(b))."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess

import pytest

from agent_broker.config import DEFAULT_CONFIG_YAML
from agent_broker.db import BrokerDB, BrokerDBError
from agent_broker.git_ops import (
    apply_task,
    capture_immutable_artifact,
    create_worktree,
    inspect_repo_baseline,
    resolve_conflict,
)
from agent_broker.models import AttemptStatus, ErrorCode, QuotaSnapshot, ReviewVerdict, WindowUsage


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
    (path / "hello.txt").write_text("hello\n", encoding="utf-8")
    (path / "to_delete.txt").write_text("bye\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


def _setup_write_task_with_artifact(tmp_path: Path, repo: Path) -> tuple[BrokerDB, Path, str, str]:
    state_dir = tmp_path / "state"
    db = BrokerDB(state_dir / "state.db")
    cfg = db.publish_config_text(DEFAULT_CONFIG_YAML)
    seq = db.acquire_probe_lease("agy_acc01", 10.0)
    assert seq is not None
    db.commit_probe_snapshot(
        cfg, "agy_acc01", "agy@example.com", "fp1", seq, 1.0,
        [QuotaSnapshot("", "agy", "gemini", {"5h": WindowUsage("5h", 5.0), "7d": WindowUsage("7d", 5.0)}, True, seq, 1.0, 2.0)],
    )
    base = inspect_repo_baseline(repo, require_clean=True)
    tid, _ = db.create_task(
        role="implement", mode="write", prompt="impl",
        repo_root=str(base.repo_root), workdir=str(repo),
        target_branch=base.target_branch, base_oid=base.base_oid,
    )
    wt = state_dir / "worktrees" / tid
    create_worktree(base.repo_root, base.base_oid, wt)

    # Make comprehensive edits: modify, delete, add new exec script, add binary, add .ignored (must be excluded!)
    (wt / "hello.txt").write_text("hello updated\n", encoding="utf-8")
    (wt / "to_delete.txt").unlink()
    script = wt / "run.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    os.chmod(script, 0o755)
    (wt / "data.bin").write_bytes(b"\x00\x01\x02\xffbinary")
    (wt / "temp.ignored").write_text("ignore me", encoding="utf-8")

    art = capture_immutable_artifact(wt, base.base_oid, state_dir / "artifacts" / f"{tid}_t1")
    assert "temp.ignored" not in art.changed_files

    claim = db.claim_attempt(cfg, tid, 1, 100, "s0")
    assert claim.claimed and claim.attempt_id
    db.cas_start_running(claim.attempt_id, 101, "w0", 900)
    db.cas_complete_attempt(
        claim.attempt_id,
        status=AttemptStatus.COMPLETED,
        summary={"ok": True},
        session_id="s1",
        patch_sha256=art.patch_sha256,
        artifact_dir=str(art.artifact_dir),
        worktree_path=str(wt),
    )
    return db, state_dir, tid, art.patch_sha256


def test_dirty_repo_rejected_and_worker_commit_blocked(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "dirty.txt").write_text("untracked", encoding="utf-8")
    with pytest.raises(BrokerDBError) as ei:
        inspect_repo_baseline(repo, require_clean=True)
    assert ei.value.code == ErrorCode.PERMISSION_ERROR

    (repo / "dirty.txt").unlink()
    base = inspect_repo_baseline(repo, require_clean=True)
    wt = tmp_path / "wt"
    create_worktree(base.repo_root, base.base_oid, wt)
    (wt / "hello.txt").write_text("committed illegally\n", encoding="utf-8")
    subprocess.run(["git", "add", "hello.txt"], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "illegal"], cwd=wt, check=True)
    with pytest.raises(BrokerDBError) as ei2:
        capture_immutable_artifact(wt, base.base_oid, tmp_path / "art")
    assert ei2.value.code == ErrorCode.PERMISSION_ERROR


def test_apply_covers_add_delete_binary_exec_mode_and_preserves_index(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    db, state_dir, tid, sha = _setup_write_task_with_artifact(tmp_path, repo)

    res = apply_task(db, state_dir, tid, expected_patch_sha256=sha)
    assert res["status"] == "applied"
    assert (repo / "hello.txt").read_text() == "hello updated\n"
    assert not (repo / "to_delete.txt").exists()
    assert (repo / "data.bin").read_bytes() == b"\x00\x01\x02\xffbinary"
    assert stat.S_IMODE((repo / "run.sh").stat().st_mode) == 0o755
    assert not (repo / "temp.ignored").exists()
    # Index must NOT be staged!
    staged = subprocess.check_output(["git", "diff", "--cached", "--name-only"], cwd=repo, text=True).strip()
    assert staged == ""

    # Idempotent retry succeeds with matching hash, fails with wrong hash!
    res2 = apply_task(db, state_dir, tid, expected_patch_sha256=sha)
    assert res2["idempotent"] is True
    with pytest.raises(BrokerDBError) as ei:
        apply_task(db, state_dir, tid, expected_patch_sha256="wrong" * 10)
    assert ei.value.code == ErrorCode.PATCH_MISMATCH


def test_review_gate_pending_re_review_and_monotonic_supersede(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    db, state_dir, tid, sha = _setup_write_task_with_artifact(tmp_path, repo)
    cfg = db.get_published_config()
    assert cfg is not None
    seq_c = db.acquire_probe_lease("codex_acc01", 10.0)
    assert seq_c is not None
    db.commit_probe_snapshot(
        cfg, "codex_acc01", "codex-1", "fp-c", seq_c, 1.0,
        [QuotaSnapshot("", "codex", "default", {"5h": WindowUsage("5h", 1.0), "7d": WindowUsage("7d", 1.0)}, True, seq_c, 1.0, 2.0)],
    )

    # 1. Initiate review #1 -> immediately inserts pending -> apply MUST be blocked!
    rev1_id, _ = db.create_task(
        role="code_review", mode="read_only", prompt="review",
        repo_root=str(repo), workdir=str(repo), target_branch="main", base_oid="0" * 40,
        source_task_id=tid, source_turn_id=1, source_patch_sha256=sha,
    )
    with pytest.raises(BrokerDBError) as ei:
        apply_task(db, state_dir, tid, expected_patch_sha256=sha)
    assert ei.value.code == ErrorCode.REVIEW_NOT_APPROVED

    # 2. Complete review #1 as approved
    c1 = db.claim_attempt(cfg, rev1_id, 1, 200, "s0")
    assert c1.claimed and c1.attempt_id
    db.cas_start_running(c1.attempt_id, 201, "w0", 900)
    db.cas_complete_attempt(
        c1.attempt_id, status=AttemptStatus.COMPLETED, summary={"v": "ok"},
        session_id="rs1", review_verdict=ReviewVerdict.APPROVED,
    )

    # 3. Initiate re-review #2 (pending) on the SAME already-approved patch -> MUST block apply!
    rev2_id, _ = db.create_task(
        role="code_review", mode="read_only", prompt="re-review",
        repo_root=str(repo), workdir=str(repo), target_branch="main", base_oid="0" * 40,
        source_task_id=tid, source_turn_id=1, source_patch_sha256=sha,
    )
    with pytest.raises(BrokerDBError) as ei2:
        apply_task(db, state_dir, tid, expected_patch_sha256=sha)
    assert ei2.value.code == ErrorCode.REVIEW_NOT_APPROVED

    # 4. Complete re-review #2 as changes_requested -> higher review_seq supersedes review #1!
    c2 = db.claim_attempt(cfg, rev2_id, 1, 200, "s0")
    assert c2.claimed and c2.attempt_id
    db.cas_start_running(c2.attempt_id, 202, "w1", 900)
    db.cas_complete_attempt(
        c2.attempt_id, status=AttemptStatus.COMPLETED, summary={"v": "no"},
        session_id="rs2", review_verdict=ReviewVerdict.CHANGES_REQUESTED,
    )
    with pytest.raises(BrokerDBError) as ei3:
        apply_task(db, state_dir, tid, expected_patch_sha256=sha)
    assert ei3.value.code == ErrorCode.REVIEW_NOT_APPROVED


def test_apply_crash_recovery_post_image_pre_image_and_conflict_manual(tmp_path: Path) -> None:
    # --- Case 1: Crash AFTER Git write, BEFORE SQLite applied commit -> post-image reconciliation! ---
    repo1 = _init_repo(tmp_path / "repo1")
    db1, sd1, tid1, sha1 = _setup_write_task_with_artifact(tmp_path / "case1", repo1)

    def _boom() -> None:
        raise RuntimeError("SIMULATED_CRASH_AFTER_GIT_WRITE")

    with pytest.raises(RuntimeError, match="SIMULATED_CRASH_AFTER_GIT_WRITE"):
        apply_task(db1, sd1, tid1, expected_patch_sha256=sha1, crash_after_write_hook=_boom)

    # Another task on same repo MUST be blocked by unresolved applying journal!
    with pytest.raises(BrokerDBError) as ei_other:
        tid_other, _ = db1.create_task(
            role="implement", mode="write", prompt="other",
            repo_root=str(repo1), workdir=str(repo1), target_branch="main", base_oid="0" * 40
        )
        apply_task(db1, sd1, tid_other)
    assert ei_other.value.code == ErrorCode.REPO_APPLY_RECOVERY_REQUIRED

    # Retrying apply on tid1 reconciles full post-image and marks applied!
    rec = apply_task(db1, sd1, tid1, expected_patch_sha256=sha1)
    assert rec["status"] == "applied" and rec["recovered"] == "post_image_reconciled"

    # --- Case 2: Mixed/partial write during applying -> conflict_manual -> resolve_conflict(aborted) ---
    repo2 = _init_repo(tmp_path / "repo2")
    db2, sd2, tid2, sha2 = _setup_write_task_with_artifact(tmp_path / "case2", repo2)

    with pytest.raises(RuntimeError):
        apply_task(db2, sd2, tid2, expected_patch_sha256=sha2, crash_after_write_hook=_boom)

    # Corrupt working tree with an external edit to create mixed state
    (repo2 / "hello.txt").write_text("external edit conflict\n", encoding="utf-8")
    with pytest.raises(BrokerDBError) as ei_cm:
        apply_task(db2, sd2, tid2, expected_patch_sha256=sha2)
    assert ei_cm.value.code == ErrorCode.CONFLICT_MANUAL

    # resolve_conflict(aborted) MUST fail while repo2 is still dirty!
    with pytest.raises(BrokerDBError) as ei_dirty:
        resolve_conflict(db2, sd2, tid2, "aborted")
    assert ei_dirty.value.code == ErrorCode.CONFLICT_MANUAL

    # Clean working tree manually -> resolve_conflict(aborted) unlocks & marks terminal resolved_aborted!
    subprocess.run(["git", "checkout", "--", "."], cwd=repo2, check=True)
    for extra in ("run.sh", "data.bin"):
        if (repo2 / extra).exists():
            (repo2 / extra).unlink()
    res_rc = resolve_conflict(db2, sd2, tid2, "aborted", note="cleaned manually")
    assert res_rc["status"] == "resolved_aborted"

    # Terminal resolved_aborted forbids reply_task & apply!
    with pytest.raises(BrokerDBError):
        db2.reply_task(tid2, 1, "should fail")
    with pytest.raises(BrokerDBError):
        apply_task(db2, sd2, tid2, expected_patch_sha256=sha2)
