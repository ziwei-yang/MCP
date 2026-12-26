"""T1 tests: plan review parameters, canonical plan path, body fingerprint, and DB records."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

import pytest

import agent_broker.cli as cli_mod
from agent_broker.config import DEFAULT_CONFIG_YAML
from agent_broker.db import BrokerDB, BrokerDBError
from agent_broker.mcp_server import create_mcp_server
from agent_broker.models import AttemptStatus, ErrorCode
from agent_broker.plan_review import (
    PLAN_BODY_END_MARKER,
    compute_plan_body_fingerprint,
    is_plan_review_converged,
    resolve_plan_identity,
)
from agent_broker.runner import BrokerService


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


def _make_service(tmp_path: Path) -> tuple[BrokerService, Path, Path]:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    state_dir = tmp_path / "state"
    svc = BrokerService(config_path=cfg_path, state_dir=state_dir)
    return svc, cfg_path, state_dir


def _write_plan(path: Path, body: str = "# Plan\n\nBody text.\n", *, with_marker: bool = True, tail: str = "## 评审记录\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if with_marker:
        content = f"{body}{PLAN_BODY_END_MARKER}\n{tail}"
    else:
        content = body
    path.write_text(content, encoding="utf-8")
    return path


def _call_mcp_tool(mcp_server, name: str, arguments: dict) -> dict:
    raw = asyncio.run(mcp_server.call_tool(name, arguments))
    if hasattr(raw, "content"):
        blocks = raw.content
    elif isinstance(raw, tuple):
        blocks = raw[0]
    else:
        blocks = raw
    text = blocks[0].text if isinstance(blocks, list) else str(blocks)
    return json.loads(text)


# ---------------------------------------------------------------------------
# 1. MCP & CLI parameter plumbing -> DB plan_reviews
# ---------------------------------------------------------------------------


def test_mcp_create_task_persists_plan_review_to_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo / "wip" / "gate" / "plan.md", body="# Gate Plan\n\nPart 2.\n", with_marker=True)
    svc, _, _ = _make_service(tmp_path)
    mcp = create_mcp_server(svc)

    res = _call_mcp_tool(
        mcp,
        "create_task",
        {
            "role": "plan_review",
            "prompt": "Review part 2",
            "workdir": str(repo),
            "plan_path": "wip/gate/plan.md",
            "plan_part": 2,
        },
    )
    assert "error_code" not in res, res
    tid = res["task_id"]
    assert res["turn_id"] == 1
    assert res["plan_binding"]["plan_repo_root"] == str(repo.resolve())
    assert res["plan_binding"]["plan_rel_path"] == "wip/gate/plan.md"
    assert res["plan_binding"]["plan_part"] == 2
    assert res["plan_binding"]["submitted_path"] == str(plan.resolve())
    assert res["plan_binding"]["has_marker"] is True

    fp = compute_plan_body_fingerprint(plan)
    row = svc.db.get_plan_review(tid, 1)
    assert row is not None
    assert row["plan_repo_root"] == str(repo.resolve())
    assert row["plan_rel_path"] == "wip/gate/plan.md"
    assert row["plan_part"] == 2
    assert row["submitted_path"] == str(plan.resolve())
    assert row["submitted_body_sha256"] == fp.sha256
    assert row["submitted_has_marker"] == 1
    assert row["status"] == "pending"
    assert row["converged"] == 0


def test_cli_create_task_persists_plan_review_to_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo / "wip" / "cli_plan" / "plan.md", body="# CLI Plan\n", with_marker=True)
    svc, cfg_path, state_dir = _make_service(tmp_path)
    monkeypatch.setenv("AGENT_BROKER_CONFIG", str(cfg_path))
    monkeypatch.setenv("AGENT_BROKER_STATE_DIR", str(state_dir))

    for part in (1, 2):
        rc = cli_mod.main(
            [
                "create-task",
                "--role",
                "plan_review",
                "--workdir",
                str(repo),
                "--prompt",
                f"Review part {part}",
                "--plan-path",
                str(plan),
                "--plan-part",
                str(part),
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        row = svc.db.get_plan_review(out["task_id"], 1)
        assert row is not None
        assert row["plan_repo_root"] == str(repo.resolve())
        assert row["plan_rel_path"] == "wip/cli_plan/plan.md"
        assert row["plan_part"] == part
        assert row["submitted_path"] == str(plan.resolve())
        assert row["status"] == "pending"
        assert row["converged"] == 0

    # CLI rejects invalid --plan-part value outside {1, 2}
    with pytest.raises(SystemExit) as exc_exit:
        cli_mod.main(
            [
                "create-task",
                "--role",
                "plan_review",
                "--workdir",
                str(repo),
                "--prompt",
                "bad part",
                "--plan-path",
                str(plan),
                "--plan-part",
                "3",
            ]
        )
    assert exc_exit.value.code != 0


# ---------------------------------------------------------------------------
# 2. Role rules: plan_review requires path; ordinary review & write roles untouched
# ---------------------------------------------------------------------------


def test_role_validation_and_worker_check_precedence(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo / "wip" / "p" / "plan.md")
    subprocess.run(["git", "add", "wip/p/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add plan"], cwd=repo, check=True)
    svc, _, _ = _make_service(tmp_path)

    # T11: plan_review without plan_path succeeds normally (legacy sessions) with no plan_reviews row
    res_pr_no_path = svc.create_task(role="plan_review", prompt="review", workdir=str(repo))
    assert "plan_binding" not in res_pr_no_path
    assert svc.db.get_plan_review(res_pr_no_path["task_id"], 1) is None

    # plan_review with plan_part but missing plan_path -> still rejected (paired formal args)
    with pytest.raises(BrokerDBError) as exc_pr_no_path_part:
        svc.create_task(role="plan_review", prompt="review", workdir=str(repo), plan_part=2)
    assert exc_pr_no_path_part.value.code == ErrorCode.CONFIG_ERROR
    assert "plan_path" in exc_pr_no_path_part.value.message

    # plan_review with invalid worker AND no plan_path -> worker check fires FIRST
    with pytest.raises(BrokerDBError) as exc_worker_first:
        svc.create_task(role="plan_review", prompt="review", workdir=str(repo), worker="nonexistent_worker_xyz")
    assert exc_worker_first.value.code == ErrorCode.CONFIG_ERROR
    assert "Unknown worker" in exc_worker_first.value.message

    # plan_review with plan_path but missing plan_part -> rejected
    with pytest.raises(BrokerDBError) as exc_no_part:
        svc.create_task(role="plan_review", prompt="review", workdir=str(repo), plan_path=str(plan))
    assert exc_no_part.value.code == ErrorCode.CONFIG_ERROR
    assert "plan_part" in exc_no_part.value.message

    # review / code_review without plan_path -> succeeds normally with no plan_reviews row
    for role in ("review", "code_review"):
        res = svc.create_task(role=role, prompt="general review", workdir=str(repo))
        assert "plan_binding" not in res
        assert svc.db.get_plan_review(res["task_id"], 1) is None

    # review with plan_path alone OR plan_part alone OR invalid part -> rejected
    with pytest.raises(BrokerDBError) as exc_rev_no_part:
        svc.create_task(role="review", prompt="r", workdir=str(repo), plan_path=str(plan))
    assert exc_rev_no_part.value.code == ErrorCode.CONFIG_ERROR

    with pytest.raises(BrokerDBError) as exc_rev_no_path:
        svc.create_task(role="review", prompt="r", workdir=str(repo), plan_part=1)
    assert exc_rev_no_path.value.code == ErrorCode.CONFIG_ERROR

    for bad_part in (0, 3, -1, True, False):
        with pytest.raises(BrokerDBError) as exc_bad_part:
            svc.create_task(
                role="review",
                prompt="r",
                workdir=str(repo),
                plan_path=str(plan),
                plan_part=bad_part,  # type: ignore[arg-type]
            )
        assert exc_bad_part.value.code == ErrorCode.CONFIG_ERROR

    # review with both plan_path and plan_part -> succeeds and records plan_reviews row
    res_bound = svc.create_task(role="review", prompt="r", workdir=str(repo), plan_path=str(plan), plan_part=1)
    assert svc.db.get_plan_review(res_bound["task_id"], 1) is not None

    # implement and test without plan_path -> succeed with zero plan checks
    for role in ("implement", "test", "explore"):
        res_w = svc.create_task(role=role, prompt="do work", workdir=str(repo))
        assert "plan_binding" not in res_w
        assert svc.db.get_plan_review(res_w["task_id"], 1) is None

    # Non-review roles passing plan_path / plan_part -> rejected
    for role in ("implement", "test", "explore"):
        with pytest.raises(BrokerDBError) as exc_non_rev:
            svc.create_task(role=role, prompt="do work", workdir=str(repo), plan_path=str(plan), plan_part=2)
        assert exc_non_rev.value.code == ErrorCode.CONFIG_ERROR

    # Existing patch-bound review (source_task_id) still writes to reviews without touching plan_reviews
    impl = svc.create_task(role="implement", prompt="impl patch", workdir=str(repo))
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE turns SET status='completed', patch_sha256='abc123', ended_at=? WHERE task_id=? AND turn_id=1",
            (time.time(), impl["task_id"]),
        )
    rev_patch = svc.create_task(
        role="code_review",
        prompt="review patch",
        workdir=str(repo),
        source_task_id=impl["task_id"],
        source_turn_id=1,
    )
    assert rev_patch["source_binding"] == {
        "source_task_id": impl["task_id"],
        "source_turn_id": 1,
        "patch_sha256": "abc123",
    }
    assert svc.db.get_plan_review(rev_patch["task_id"], 1) is None
    with svc.db.readonly() as conn:
        rev_row = conn.execute(
            "SELECT verdict, patch_sha256 FROM reviews WHERE review_task_id=? AND review_turn_id=1",
            (rev_patch["task_id"],),
        ).fetchone()
        assert rev_row is not None
        assert rev_row["verdict"] == "pending"
        assert rev_row["patch_sha256"] == "abc123"


# ---------------------------------------------------------------------------
# 3. Path canonicalization: 3 valid forms, cross-repo, independent repo, 3 bad forms + missing file
# ---------------------------------------------------------------------------


def test_three_valid_path_forms_and_linked_worktree_canonicalize_to_same_identity(tmp_path: Path) -> None:
    main_repo = _init_git_repo(tmp_path / "main_repo")
    plan_main = _write_plan(main_repo / "wip" / "feat" / "plan.md", body="# Main Body\n")
    subprocess.run(["git", "add", "wip/feat/plan.md"], cwd=main_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add plan"], cwd=main_repo, check=True)

    # Linked worktree (simulating .worktrees/ or broker isolated worktree)
    wt_dir = tmp_path / "isolated_wt"
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(wt_dir), "HEAD"], cwd=main_repo, check=True)
    plan_wt = wt_dir / "wip" / "feat" / "plan.md"
    assert plan_wt.is_file()

    # 1) Absolute path in main repo
    id_abs = resolve_plan_identity(str(plan_main), base_repo_root=main_repo)
    # 2) Relative path from main repo
    id_rel = resolve_plan_identity("wip/feat/plan.md", base_repo_root=main_repo)
    # 3) Path inside linked worktree (both absolute from main_repo and relative from wt_dir)
    id_wt_abs = resolve_plan_identity(str(plan_wt), base_repo_root=main_repo)
    id_wt_rel = resolve_plan_identity("./wip/feat/plan.md", base_repo_root=wt_dir)

    expected_root = str(main_repo.resolve())
    for ident in (id_abs, id_rel, id_wt_abs, id_wt_rel):
        assert ident.plan_repo_root == expected_root
        assert ident.plan_rel_path == "wip/feat/plan.md"

    assert id_abs.submitted_path == str(plan_main.resolve())
    assert id_wt_abs.submitted_path == str(plan_wt.resolve())
    assert id_wt_rel.submitted_path == str(plan_wt.resolve())

    # Independent git clone is identified by its OWN repo root (never follows remote URL)
    clone_repo = tmp_path / "independent_clone"
    subprocess.run(["git", "clone", "-q", str(main_repo), str(clone_repo)], check=True)
    plan_clone = clone_repo / "wip" / "feat" / "plan.md"
    id_clone = resolve_plan_identity(str(plan_clone), base_repo_root=main_repo)
    assert id_clone.plan_repo_root == str(clone_repo.resolve())
    assert id_clone.plan_repo_root != expected_root
    assert id_clone.plan_rel_path == "wip/feat/plan.md"


def test_cross_repo_plan_path_recorded_under_plan_own_repo(tmp_path: Path) -> None:
    repo_target = _init_git_repo(tmp_path / "repo_target")
    repo_docs = _init_git_repo(tmp_path / "repo_docs")
    plan_docs = _write_plan(repo_docs / "wip" / "cross" / "plan.md", body="# Cross-repo plan\n")
    subprocess.run(["git", "add", "wip/cross/plan.md"], cwd=repo_docs, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add cross plan"], cwd=repo_docs, check=True)

    # Also test linked worktree of repo_docs when task workdir is repo_target
    wt_docs = tmp_path / "wt_docs"
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(wt_docs), "HEAD"], cwd=repo_docs, check=True)

    svc, _, _ = _make_service(tmp_path)
    r1 = svc.create_task(
        role="plan_review",
        prompt="review cross",
        workdir=str(repo_target),
        plan_path=str(plan_docs),
        plan_part=2,
    )
    r2 = svc.create_task(
        role="plan_review",
        prompt="review cross wt",
        workdir=str(repo_target),
        plan_path=str(wt_docs / "wip" / "cross" / "plan.md"),
        plan_part=2,
    )
    row1 = svc.db.get_plan_review(r1["task_id"], 1)
    row2 = svc.db.get_plan_review(r2["task_id"], 1)
    assert row1 is not None and row2 is not None
    assert row1["plan_repo_root"] == str(repo_docs.resolve())
    assert row2["plan_repo_root"] == str(repo_docs.resolve())
    assert row1["plan_rel_path"] == "wip/cross/plan.md"
    assert row2["plan_rel_path"] == "wip/cross/plan.md"
    assert row2["submitted_path"] == str((wt_docs / "wip" / "cross" / "plan.md").resolve())


def test_invalid_path_forms_and_missing_file_rejected_with_guidance(tmp_path: Path) -> None:
    main_repo = _init_git_repo(tmp_path / "main_repo")
    _write_plan(main_repo / "wip" / "x" / "plan.md")
    subprocess.run(["git", "add", "wip/x/plan.md"], cwd=main_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add plan"], cwd=main_repo, check=True)
    svc, _, _ = _make_service(tmp_path)

    # Error 1: Leading '/' that is actually a repo-relative path
    with pytest.raises(BrokerDBError) as exc_slash:
        svc.create_task(
            role="plan_review",
            prompt="r",
            workdir=str(main_repo),
            plan_path="/wip/x/plan.md",
            plan_part=1,
        )
    assert exc_slash.value.code == ErrorCode.CONFIG_ERROR
    assert "/" in exc_slash.value.message
    assert str(main_repo.resolve()) in exc_slash.value.message

    # Error 2: Outside any Git repo (plain copy without .git metadata)
    non_git_dir = tmp_path / "plain_copy"
    non_git_plan = _write_plan(non_git_dir / "wip" / "x" / "plan.md")
    with pytest.raises(BrokerDBError) as exc_nongit:
        svc.create_task(
            role="plan_review",
            prompt="r",
            workdir=str(main_repo),
            plan_path=str(non_git_plan),
            plan_part=1,
        )
    assert exc_nongit.value.code == ErrorCode.CONFIG_ERROR
    assert "git" in exc_nongit.value.message.lower()

    # Error 3: Deleted worktree copy
    wt_gone = tmp_path / "wt_gone"
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(wt_gone), "HEAD"], cwd=main_repo, check=True)
    gone_plan = wt_gone / "wip" / "x" / "plan.md"
    subprocess.run(["git", "worktree", "remove", "--force", str(wt_gone)], cwd=main_repo, check=True)
    with pytest.raises(BrokerDBError) as exc_gone:
        svc.create_task(
            role="plan_review",
            prompt="r",
            workdir=str(main_repo),
            plan_path=str(gone_plan),
            plan_part=1,
        )
    assert exc_gone.value.code == ErrorCode.CONFIG_ERROR
    assert "not exist" in exc_gone.value.message.lower() or "missing" in exc_gone.value.message.lower()

    # Missing file inside valid repo (relative & absolute)
    for bad in ("wip/x/does_not_exist.md", str(main_repo / "wip" / "x" / "does_not_exist.md")):
        with pytest.raises(BrokerDBError) as exc_miss:
            svc.create_task(role="plan_review", prompt="r", workdir=str(main_repo), plan_path=bad, plan_part=2)
        assert exc_miss.value.code == ErrorCode.CONFIG_ERROR

    # Directory instead of file
    with pytest.raises(BrokerDBError) as exc_dir:
        svc.create_task(role="plan_review", prompt="r", workdir=str(main_repo), plan_path="wip/x", plan_part=2)
    assert exc_dir.value.code == ErrorCode.CONFIG_ERROR

    # Broken .git file pointing to nonexistent gitdir
    broken_wt = tmp_path / "broken_wt"
    broken_wt.mkdir()
    (broken_wt / ".git").write_text("gitdir: /nonexistent/path/to/gitdir\n", encoding="utf-8")
    broken_plan = _write_plan(broken_wt / "plan.md")
    with pytest.raises(BrokerDBError) as exc_broken:
        resolve_plan_identity(str(broken_plan), base_repo_root=main_repo)
    assert exc_broken.value.code == ErrorCode.CONFIG_ERROR

    # Verify failed creates left ZERO rows in tasks or plan_reviews
    with svc.db.readonly() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM plan_reviews").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# 4. Body fingerprint: before/after marker, inline marker text, CRLF, no marker
# ---------------------------------------------------------------------------


def test_plan_body_fingerprint_marker_and_no_marker_behavior(tmp_path: Path) -> None:
    p = tmp_path / "plan.md"

    # Inline mention of the marker inside body prose MUST NOT terminate the body
    body_with_inline = (
        "# Title\n"
        f"Mentioning `{PLAN_BODY_END_MARKER}` inside prose does not end the body.\n"
        f" {PLAN_BODY_END_MARKER}\n"  # leading space -> not exact standalone marker
        "Final body line.\n"
    )
    p.write_text(f"{body_with_inline}{PLAN_BODY_END_MARKER}\n## 评审记录\nRound 1\n", encoding="utf-8")
    fp1 = compute_plan_body_fingerprint(p)
    assert fp1.has_marker is True
    assert fp1.sha256 == hashlib.sha256(body_with_inline.encode("utf-8")).hexdigest()

    # Appending or editing content AFTER the standalone marker does NOT change fingerprint
    p.write_text(
        f"{body_with_inline}{PLAN_BODY_END_MARKER}\n## 评审记录\nRound 1\nRound 2 converged!\nExtra line\n",
        encoding="utf-8",
    )
    fp2 = compute_plan_body_fingerprint(p)
    assert fp2 == fp1

    # Editing a single character BEFORE the marker DOES change fingerprint
    body_edited = body_with_inline.replace("Final body line.", "Final body line!")
    p.write_text(f"{body_edited}{PLAN_BODY_END_MARKER}\n## 评审记录\nRound 1\n", encoding="utf-8")
    fp3 = compute_plan_body_fingerprint(p)
    assert fp3.has_marker is True
    assert fp3.sha256 != fp1.sha256

    # CRLF marker line still matches; raw CRLF bytes before marker are preserved in SHA-256
    crlf_body = b"# CRLF\r\nLine 2\r\n"
    p.write_bytes(crlf_body + PLAN_BODY_END_MARKER.encode("utf-8") + b"\r\n## Tail\r\n")
    fp_crlf = compute_plan_body_fingerprint(p)
    assert fp_crlf.has_marker is True
    assert fp_crlf.sha256 == hashlib.sha256(crlf_body).hexdigest()

    # Without marker: entire file is hashed, has_marker=False, appending review notes changes SHA-256
    raw_no_marker = "# No Marker Plan\nBody.\n"
    p.write_text(raw_no_marker, encoding="utf-8")
    fp_nm1 = compute_plan_body_fingerprint(p)
    assert fp_nm1.has_marker is False
    assert fp_nm1.sha256 == hashlib.sha256(raw_no_marker.encode("utf-8")).hexdigest()

    p.write_text(raw_no_marker + "\n## 评审记录\nAppended\n", encoding="utf-8")
    fp_nm2 = compute_plan_body_fingerprint(p)
    assert fp_nm2.has_marker is False
    assert fp_nm2.sha256 != fp_nm1.sha256


# ---------------------------------------------------------------------------
# 5. reply_task recomputes fingerprint; monotonic ordering; non-converged latest
# ---------------------------------------------------------------------------


def _mark_turn_terminal(db: BrokerDB, task_id: str, turn_id: int, status: AttemptStatus = AttemptStatus.COMPLETED) -> None:
    with db.immediate() as conn:
        conn.execute(
            "UPDATE turns SET status=?, ended_at=? WHERE task_id=? AND turn_id=?",
            (status.value, time.time(), task_id, turn_id),
        )


def test_reply_task_recomputes_fingerprint_and_monotonic_latest_order(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo / "wip" / "iter" / "plan.md", body="# V1\n", with_marker=False)
    svc, _, _ = _make_service(tmp_path)

    r1 = svc.create_task(
        role="plan_review",
        prompt="round 1",
        workdir=str(repo),
        plan_path="wip/iter/plan.md",
        plan_part=2,
    )
    tid = r1["task_id"]
    pr1 = svc.db.get_plan_review(tid, 1)
    assert pr1 is not None
    assert pr1["submitted_has_marker"] == 0
    sha_v1 = pr1["submitted_body_sha256"]

    # Complete turn 1, edit plan body and add marker, then reply_task:
    # T11: reply_task does NOT read disk or eagerly insert plan_reviews row at queue time.
    _mark_turn_terminal(svc.db, tid, 1, AttemptStatus.COMPLETED)
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET status='converged', converged=1, completed_at=100.0 WHERE id=?",
            (pr1["id"],),
        )
    _write_plan(plan, body="# V2 updated\n", with_marker=True, tail="## 评审记录\n")
    r2 = svc.reply_task(tid, expected_turn_id=1, prompt="round 2")
    assert r2["turn_id"] == 2
    assert "plan_binding" not in r2
    assert svc.db.get_plan_review(tid, 2) is None

    # Even before turn 2 runs, queued turn 2 MUST invalidate turn 1's convergence!
    latest_before_run = svc.db.get_latest_plan_review_for_plan(pr1["plan_repo_root"], pr1["plan_rel_path"], 2)
    assert latest_before_run is not None
    assert latest_before_run["review_task_id"] == tid
    assert latest_before_run["review_turn_id"] == 2
    assert latest_before_run["status"] == "queued"
    assert is_plan_review_converged(latest_before_run) is False

    # Running pre-run binding creates row 2 with recomputed fingerprint
    task_obj, turn2_obj = svc.db.get_task_and_turn(tid, 2)
    pr2_row, invalid_reason = svc.ensure_plan_review_before_run(task_obj, turn2_obj)
    assert invalid_reason is None
    assert pr2_row is not None

    pr1_after = svc.db.get_plan_review(tid, 1)
    pr2 = svc.db.get_plan_review(tid, 2)
    assert pr1_after is not None and pr2 is not None
    assert pr1_after["submitted_body_sha256"] == sha_v1
    assert pr1_after["submitted_has_marker"] == 0
    assert pr2["id"] > pr1_after["id"]
    assert pr2["plan_repo_root"] == pr1_after["plan_repo_root"]
    assert pr2["plan_rel_path"] == pr1_after["plan_rel_path"]
    assert pr2["plan_part"] == 2
    assert pr2["submitted_path"] == pr1_after["submitted_path"]
    assert pr2["submitted_body_sha256"] != sha_v1
    assert pr2["submitted_has_marker"] == 1
    assert pr2["status"] == "pending"
    assert pr2["converged"] == 0

    # Simulate round 1 finishing LATE with converged=1 (higher completed_at than round 2):
    # latest round is determined by dispatch AUTOINCREMENT id, so round 2 (pending/cancelled/failed) MUST win!
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET status='converged', converged=1, completed_at=9999999999.0 WHERE id=?",
            (pr1_after["id"],),
        )

    for latest_status in ("pending", "cancelled", "failed"):
        with svc.db.immediate() as conn:
            conn.execute(
                "UPDATE plan_reviews SET status=?, converged=0, completed_at=? WHERE id=?",
                (latest_status, 1000.0 if latest_status != "pending" else None, pr2["id"]),
            )
        latest = svc.db.get_latest_plan_review_for_plan(pr1_after["plan_repo_root"], pr1_after["plan_rel_path"], 2)
        assert latest is not None
        assert latest["id"] == pr2["id"]
        assert latest["status"] == latest_status
        assert is_plan_review_converged(latest) is False

    # T11: If the submitted plan file disappears before reply_task, reply_task STILL queues turn 3 cleanly
    # (no disk read at queue time); queued turn 3 invalidates turn 2's convergence; pre-run binding writes plan_file_missing.
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET status='converged', converged=1, completed_at=2000.0 WHERE id=?",
            (pr2["id"],),
        )
    _mark_turn_terminal(svc.db, tid, 2, AttemptStatus.COMPLETED)
    plan.unlink()
    r3 = svc.reply_task(tid, expected_turn_id=2, prompt="round 3 after delete")
    assert r3["turn_id"] == 3
    assert svc.db.get_plan_review(tid, 3) is None

    latest_q3 = svc.db.get_latest_plan_review_for_plan(pr1_after["plan_repo_root"], pr1_after["plan_rel_path"], 2)
    assert latest_q3 is not None
    assert latest_q3["review_turn_id"] == 3
    assert is_plan_review_converged(latest_q3) is False

    task_obj3, turn3_obj = svc.db.get_task_and_turn(tid, 3)
    pr3_row, inv3 = svc.ensure_plan_review_before_run(task_obj3, turn3_obj)
    assert inv3 is None
    assert pr3_row is not None
    assert pr3_row["status"] == "plan_file_missing"
    assert pr3_row["converged"] == 0
    assert pr3_row["reason"]


# ---------------------------------------------------------------------------
# 6. Legacy DB double-init migration: preserves old rows, fabricates zero plan_reviews
# ---------------------------------------------------------------------------


def test_legacy_db_double_init_preserves_rows_and_adds_no_fabricated_plan_reviews(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_state.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE config_meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                config_generation INTEGER NOT NULL,
                config_hash TEXT NOT NULL,
                raw_yaml TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE sequences (name TEXT PRIMARY KEY, val INTEGER NOT NULL);
            CREATE TABLE tasks (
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
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE turns (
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
                PRIMARY KEY (task_id, turn_id)
            );
            CREATE TABLE attempts (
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
                log_path TEXT
            );
            CREATE TABLE reviews (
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
            """
        )
        conn.execute(
            "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, created_at, updated_at) "
            "VALUES ('t-old-plan', 'plan_review', 'read_only', '/r', '/r', 'main', 'abc', 1.0, 2.0)"
        )
        conn.execute(
            "INSERT INTO turns(task_id, turn_id, prompt, status, created_at, ended_at) "
            "VALUES ('t-old-plan', 1, 'old review', 'completed', 1.0, 2.0)"
        )
        conn.execute(
            "INSERT INTO reviews(review_task_id, review_turn_id, source_task_id, source_turn_id, patch_sha256, verdict) "
            "VALUES ('t-old-code', 1, 't-impl', 1, 'deadbeef', 'approved')"
        )
        conn.commit()
    finally:
        conn.close()

    # Initialize BrokerDB twice consecutively
    db1 = BrokerDB(db_path)
    with db1.readonly() as c:
        cols_first = [r["name"] for r in c.execute("PRAGMA table_info(plan_reviews)").fetchall()]
    db2 = BrokerDB(db_path)
    with db2.readonly() as c:
        cols_second = [r["name"] for r in c.execute("PRAGMA table_info(plan_reviews)").fetchall()]
        assert cols_first == cols_second
        assert {
            "id",
            "review_task_id",
            "review_turn_id",
            "plan_repo_root",
            "plan_rel_path",
            "plan_part",
            "submitted_path",
            "submitted_body_sha256",
            "submitted_has_marker",
            "review_mode",
            "single_lane_reason",
            "status",
            "converged",
            "reason",
            "lanes_json",
            "created_at",
            "completed_at",
        } <= set(cols_second)

        # Legacy records preserved verbatim
        old_task = c.execute("SELECT task_id, role FROM tasks WHERE task_id='t-old-plan'").fetchone()
        assert old_task is not None and old_task["role"] == "plan_review"
        old_turn = c.execute("SELECT prompt, status FROM turns WHERE task_id='t-old-plan' AND turn_id=1").fetchone()
        assert old_turn is not None and old_turn["prompt"] == "old review"
        old_rev = c.execute("SELECT verdict FROM reviews WHERE review_task_id='t-old-code'").fetchone()
        assert old_rev is not None and old_rev["verdict"] == "approved"

        # Zero fabricated plan_reviews rows
        assert c.execute("SELECT COUNT(*) FROM plan_reviews").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# 7. T2: PLAN_REVIEW_RESULT line parsing, judgment edge cases, mid-review edits,
#        and out-of-order round settlement
# ---------------------------------------------------------------------------


def test_parse_plan_review_result_line_all_cases() -> None:
    from agent_broker.plan_review import parse_plan_review_result_line

    # Valid converged (0/0 with P2 > 0, and new-feature 不适用)
    r_ok = parse_plan_review_result_line(
        "Intro\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=3 同类问题=有 根源消灭=不适用\nClosing."
    )
    assert r_ok.valid is True
    assert (r_ok.p0, r_ok.p1, r_ok.p2) == (0, 0, 3)
    assert (r_ok.same_class, r_ok.root_cause) == ("有", "不适用")
    assert r_ok.converged is True

    # New-feature both 不适用 -> converged
    r_nf = parse_plan_review_result_line(
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=不适用 根源消灭=不适用"
    )
    assert r_nf.valid is True and r_nf.converged is True

    # P0 > 0 or P1 > 0 -> valid parse, NOT converged
    for line in (
        "PLAN_REVIEW_RESULT P0=1 P1=0 P2=0 同类问题=有 根源消灭=有",
        "PLAN_REVIEW_RESULT P0=0 P1=2 P2=0 同类问题=有 根源消灭=有",
    ):
        r = parse_plan_review_result_line(line)
        assert r.valid is True and r.converged is False

    # Either mandatory question answered 没有 -> valid parse, NOT converged
    for line in (
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=没有 根源消灭=有",
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=没有",
    ):
        r = parse_plan_review_result_line(line)
        assert r.valid is True and r.converged is False

    # Missing line (None, empty, or only inline prose mention)
    for text in (
        None,
        "",
        "No result line here.",
        "Example format: PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=有",
    ):
        r = parse_plan_review_result_line(text)
        assert r.valid is False and r.converged is False and r.error_code == "missing_result_line"

    # Duplicate result lines
    r_dup = parse_plan_review_result_line(
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=有\n"
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=1 同类问题=有 根源消灭=有"
    )
    assert r_dup.valid is False and r_dup.converged is False and r_dup.error_code == "duplicate_result_line"

    # Bad format / negative / non-int / out-of-range answer
    for bad in (
        "PLAN_REVIEW_RESULT P0=-1 P1=0 P2=0 同类问题=有 根源消灭=有",
        "PLAN_REVIEW_RESULT P0=abc P1=0 P2=0 同类问题=有 根源消灭=有",
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=未知 根源消灭=有",
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=部分",
        "PLAN_REVIEW_RESULT P0=0 P1=0",
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=有 extra=1",
    ):
        r = parse_plan_review_result_line(bad)
        assert r.valid is False and r.converged is False and r.error_code == "invalid_result_format", bad


def test_build_plan_review_prompt_section_root_cause_deduction() -> None:
    from agent_broker.plan_review import (
        build_plan_review_prompt_section,
        parse_plan_review_result_line,
    )

    part1_template = (
        "PLAN_REVIEW_RESULT P0=<非负整数> P1=<非负整数> P2=<非负整数> "
        "同类问题=<有|没有|不适用> 根源消灭=<有|没有|不适用>"
    )
    part1_example = (
        "示例：`PLAN_REVIEW_RESULT P0=0 P1=0 P2=1 同类问题=有 根源消灭=不适用`"
    )
    part2_template = (
        "PLAN_REVIEW_RESULT P0=<非负整数> P1=<非负整数> P2=<非负整数> "
        "同类问题=<有|没有|不适用> 根源消灭=<有|没有|不适用> 多做=<有|没有>"
    )
    part2_example = (
        "示例：`PLAN_REVIEW_RESULT P0=0 P1=0 P2=1 同类问题=有 根源消灭=不适用 多做=没有`"
    )

    for plan_part, expected_template, expected_example in (
        (1, part1_template, part1_example),
        (2, part2_template, part2_example),
    ):
        section = build_plan_review_prompt_section("wip/example.md", plan_part)
        assert "`wip/example.md`" in section
        assert f"第 {plan_part} 部分 (`plan_part={plan_part}`)" in section
        assert "原因验证与逻辑推演" in section
        assert "缺这一节或推演站不住脚同样答 `没有`" in section
        assert expected_template in section
        assert expected_example in section
        lines = section.splitlines()
        assert lines.count(expected_template) == 1
        assert [ln for ln in lines if ln.startswith("PLAN_REVIEW_RESULT ")] == [
            expected_template
        ]

    parsed = parse_plan_review_result_line(
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=1 同类问题=有 根源消灭=不适用",
        plan_part=1,
    )
    assert parsed.valid is True and parsed.converged is True
    parsed_p2 = parse_plan_review_result_line(
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=1 同类问题=有 根源消灭=不适用 多做=没有",
        plan_part=2,
    )
    assert parsed_p2.valid is True and parsed_p2.converged is True and parsed_p2.overdo == "没有"


def test_part2_prompt_and_result_line_require_overdo_check(tmp_path: Path) -> None:
    """P34 / T34：审第 2 部分固定必查「多做」，结果行必填 多做=有|没有；第 1 部分不加；旧记录兼容。"""
    from agent_broker.plan_review import (
        SINGLE_LANE_CONFIG_SINGLE,
        build_plan_review_prompt_section,
        evaluate_plan_review_round,
        parse_plan_review_result_line,
    )

    s1 = build_plan_review_prompt_section("wip/p34.md", 1)
    s2 = build_plan_review_prompt_section("wip/p34.md", 2)
    assert "多做" not in s1
    assert "三条必答项" in s2 and "多做" in s2 and "比原话多做" in s2
    assert "算引入了第 1 部分没写的决定，必须改" in s2
    assert "实现细节不算" in s2
    assert "原则快照没引使用者原话时答 `没有`" in s2
    assert "按 P1 报" not in s2

    # Part 2: 多做=没有 -> converged
    ok2 = parse_plan_review_result_line(
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用 多做=没有",
        plan_part=2,
    )
    assert ok2.valid is True and ok2.converged is True and ok2.overdo == "没有"
    assert ok2.to_lane_dict()["overdo"] == "没有"

    # Part 2: 多做=有 -> valid parse, NOT converged even when P0=0 P1=0
    bad2 = parse_plan_review_result_line(
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=有 多做=有",
        plan_part=2,
    )
    assert bad2.valid is True and bad2.converged is False and bad2.overdo == "有"
    assert "多做=有" in bad2.reason

    # Part 2: missing 多做 -> invalid_result_format (same handling as missing mandatory answer)
    miss2 = parse_plan_review_result_line(
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=有",
        plan_part=2,
    )
    assert miss2.valid is False and miss2.converged is False and miss2.error_code == "invalid_result_format"
    assert "多做" in miss2.reason

    # Part 2: invalid 多做 value (e.g. 不适用 / 无) -> invalid_result_format
    for bad_line in (
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=有 多做=不适用",
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=有 多做=无",
    ):
        inv = parse_plan_review_result_line(bad_line, plan_part=2)
        assert inv.valid is False and inv.converged is False and inv.error_code == "invalid_result_format"

    # Part 1: no 多做 required, and to_lane_dict omits overdo key
    ok1 = parse_plan_review_result_line(
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=有",
        plan_part=1,
    )
    assert ok1.valid is True and ok1.converged is True and ok1.overdo is None
    assert "overdo" not in ok1.to_lane_dict()

    # Old/new coexistence: legacy lane dict without overdo key still settles cleanly
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo / "wip" / "compat" / "plan.md", body="# Body\n", with_marker=True)
    fp = compute_plan_body_fingerprint(plan)
    legacy_lane = {
        "worker_id": "codex_acc01",
        "model_id": "gpt-6.2-sol",
        "status": "completed",
        "valid": True,
        "converged": True,
        "p0": 0,
        "p1": 0,
        "p2": 0,
        "same_class": "有",
        "root_cause": "不适用",
        "error_code": None,
        "reason": "converged",
    }
    settlement = evaluate_plan_review_round(
        review_mode="single",
        single_lane_reason=SINGLE_LANE_CONFIG_SINGLE,
        lanes=[legacy_lane],
        submitted_path=plan,
        submitted_body_sha256=fp.sha256,
        submitted_has_marker=fp.has_marker,
        turn_status=AttemptStatus.COMPLETED,
    )
    assert settlement.status == "converged" and settlement.converged is True


def test_code_review_does_not_add_overdo_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """代码评审不注入计划审核任务书，也不加「多做」必答项（P34）。"""
    svc, repo, captured_prompts, mock_spec = _setup_single_lane_runner(tmp_path, monkeypatch)
    mock_spec["reply"] = "Code review looks good. P0=0 P1=0."
    c = svc.create_task(
        role="code_review",
        prompt="请做代码评审，检查本次改动。",
        workdir=str(repo),
        worker="codex_acc01",
    )
    res = svc.run_turn(c["task_id"], 1)
    assert res["status"] == "completed"
    assert len(captured_prompts) == 1
    assert "Plan Review Target & Mandatory Result Format" not in captured_prompts[0]
    assert "多做=" not in captured_prompts[0]
    assert "plan_review" not in res["summary"]


def test_mid_review_body_edit_vs_tail_append_and_out_of_order_completion(tmp_path: Path) -> None:
    from agent_broker.plan_review import (
        SINGLE_LANE_CONFIG_SINGLE,
        evaluate_plan_review_round,
        parse_plan_review_result_line,
    )

    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo / "wip" / "mid" / "plan.md", body="# Body v1\n", with_marker=True, tail="## 评审记录\n")
    fp_start = compute_plan_body_fingerprint(plan)

    ok_lane = parse_plan_review_result_line(
        "PLAN_REVIEW_RESULT P0=0 P1=0 P2=1 同类问题=有 根源消灭=不适用"
    ).to_lane_dict(worker_id="codex_acc01", model_id="gpt-6.2-sol", status="completed")

    # 1) Only appending review notes AFTER marker during review -> fingerprint unchanged -> converged
    _write_plan(plan, body="# Body v1\n", with_marker=True, tail="## 评审记录\nRound 1 notes appended.\n")
    s_tail = evaluate_plan_review_round(
        review_mode="single",
        single_lane_reason=SINGLE_LANE_CONFIG_SINGLE,
        lanes=[ok_lane],
        submitted_path=plan,
        submitted_body_sha256=fp_start.sha256,
        submitted_has_marker=fp_start.has_marker,
        turn_status=AttemptStatus.COMPLETED,
    )
    assert s_tail.status == "converged" and s_tail.converged is True
    assert s_tail.completed_body_sha256 == fp_start.sha256

    # 2) Modifying body BEFORE marker during review -> NOT converged
    _write_plan(plan, body="# Body v1 MODIFIED\n", with_marker=True, tail="## 评审记录\n")
    s_edit = evaluate_plan_review_round(
        review_mode="single",
        single_lane_reason=SINGLE_LANE_CONFIG_SINGLE,
        lanes=[ok_lane],
        submitted_path=plan,
        submitted_body_sha256=fp_start.sha256,
        submitted_has_marker=fp_start.has_marker,
        turn_status=AttemptStatus.COMPLETED,
    )
    assert s_edit.status == "not_converged" and s_edit.converged is False
    assert s_edit.completed_body_sha256 != fp_start.sha256

    # 3) File deleted during review -> NOT converged
    plan.unlink()
    s_gone = evaluate_plan_review_round(
        review_mode="single",
        single_lane_reason=SINGLE_LANE_CONFIG_SINGLE,
        lanes=[ok_lane],
        submitted_path=plan,
        submitted_body_sha256=fp_start.sha256,
        submitted_has_marker=fp_start.has_marker,
        turn_status=AttemptStatus.COMPLETED,
    )
    assert s_gone.status == "not_converged" and s_gone.converged is False
    assert s_gone.completed_body_sha256 is None

    # 4) Out-of-order settlement between two separate review tasks on the same plan:
    #    newer task (id=2) settles not_converged at t=100; older task (id=1) settles converged LATE at t=500.
    #    Latest round MUST still be id=2 (not converged)!
    _write_plan(plan, body="# Body v2\n", with_marker=True)
    svc, _, _ = _make_service(tmp_path)
    t_old = svc.create_task(role="plan_review", prompt="old", workdir=str(repo), plan_path="wip/mid/plan.md", plan_part=2)
    t_new = svc.create_task(role="plan_review", prompt="new", workdir=str(repo), plan_path="wip/mid/plan.md", plan_part=2)

    p1_lane = parse_plan_review_result_line(
        "PLAN_REVIEW_RESULT P0=0 P1=1 P2=0 同类问题=有 根源消灭=有"
    ).to_lane_dict(worker_id="codex_acc01", model_id="gpt-6.2-sol", status="completed")
    fp_v2 = compute_plan_body_fingerprint(plan)
    s_new = evaluate_plan_review_round(
        review_mode="single",
        single_lane_reason=SINGLE_LANE_CONFIG_SINGLE,
        lanes=[p1_lane],
        submitted_path=plan,
        submitted_body_sha256=fp_v2.sha256,
        submitted_has_marker=fp_v2.has_marker,
        turn_status=AttemptStatus.COMPLETED,
    )
    s_old = evaluate_plan_review_round(
        review_mode="single",
        single_lane_reason=SINGLE_LANE_CONFIG_SINGLE,
        lanes=[ok_lane],
        submitted_path=plan,
        submitted_body_sha256=fp_v2.sha256,
        submitted_has_marker=fp_v2.has_marker,
        turn_status=AttemptStatus.COMPLETED,
    )

    # Settle t_new first (t=100), then t_old later (t=500)
    with svc.db.immediate() as conn:
        conn.execute("UPDATE turns SET status='running' WHERE task_id IN (?, ?) AND turn_id=1", (t_old["task_id"], t_new["task_id"]))
    svc.db.finalize_dual_review_turn(
        t_new["task_id"], 1, status=AttemptStatus.COMPLETED, summary={"conclusion": "p1"}, plan_review_settlement=s_new, now=100.0
    )
    svc.db.finalize_dual_review_turn(
        t_old["task_id"], 1, status=AttemptStatus.COMPLETED, summary={"conclusion": "ok"}, plan_review_settlement=s_old, now=500.0
    )

    latest = svc.db.get_latest_plan_review_for_plan(str(repo.resolve()), "wip/mid/plan.md", 2)
    assert latest is not None
    assert latest["review_task_id"] == t_new["task_id"]
    assert latest["status"] == "not_converged"
    assert is_plan_review_converged(latest) is False


# ---------------------------------------------------------------------------
# 8. T11: Pre-run plan binding, legacy session compatibility, invalid declaration /
#         missing file handling, and actual-turn latest review resolution
# ---------------------------------------------------------------------------


def _setup_single_lane_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[BrokerService, Path, list[str], dict[str, Any]]:
    import sys

    from agent_broker.adapters.base import LaunchPlan, ParsedTurnResult
    from agent_broker.models import QuotaSnapshot, WindowUsage
    from agent_broker.proc import compute_cred_fingerprint
    from agent_broker.router import compute_subject_hash, make_quota_scope_id

    repo = _init_git_repo(tmp_path / "repo")
    svc, _, _ = _make_service(tmp_path)
    (tmp_path / "review_policy.yaml").write_text("fanout: 1\n", encoding="utf-8")
    monkeypatch.delenv("AGENT_BROKER_REVIEW_POLICY", raising=False)
    cfg_loaded, _ = svc.load_config()
    now = time.time()
    sh = compute_subject_hash("codex@example.com")
    sc = make_quota_scope_id("codex", sh, "default")
    svc.db.commit_probe_snapshot(
        cfg_loaded,
        "codex_acc01",
        "codex@example.com",
        None,
        probe_seq=1,
        probe_started_at=now - 2,
        snapshots=[
            QuotaSnapshot(
                quota_scope_id=sc,
                driver="codex",
                bucket="default",
                windows={"7d": WindowUsage("7d", 10.0, now + 5 * 86400, required=True)},
                ordinary_usage_allowed=True,
                probe_started_at=now - 2,
                observed_at=now - 1,
                source="test",
            )
        ],
        now=now,
    )
    monkeypatch.setattr(svc, "refresh_quotas", lambda *a, **kw: {"refreshed": [], "skipped": True})

    captured_prompts: list[str] = []
    mock_spec: dict[str, Any] = {"ok": True, "reply": "Review complete.", "session_id": "sess-1"}

    class _MockCodexAdapter:
        driver_id = "codex"
        declared_buckets = frozenset({"default"})

        def probe_quota(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

        def prepare_pinned_execution(
            self,
            driver: Any,
            account: Any,
            worker: Any,
            role_mode: Any,
            workdir: Path,
            prompt: str,
            attempt_id: str,
            pin_dir: Path,
            *,
            session_id: str | None = None,
            repo_root: Path | None = None,
        ) -> LaunchPlan:
            captured_prompts.append(prompt)
            payload = json.dumps(mock_spec, ensure_ascii=False)
            env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.environ.get("PYTHONPATH", "")}
            return LaunchPlan(
                cmd=[sys.executable, "-c", f"import sys; sys.stdout.write({payload!r})"],
                cwd=str(workdir),
                env=env,
                cred_paths=[],
                expected_cred_fingerprint=compute_cred_fingerprint([]),
                pinned_dir=str(pin_dir),
            )

        def parse_turn_output(
            self,
            stdout_text: str,
            stderr_text: str,
            exit_code: int,
            expected_model: str,
            extra_forbidden: tuple[str, ...] = (),
            *,
            is_code_review: bool = False,
            allow_fable: bool = False,
        ) -> ParsedTurnResult:
            spec = json.loads(stdout_text)
            reply = spec["reply"]
            return ParsedTurnResult(
                ok=bool(spec.get("ok", True)),
                summary_text=reply[:4000],
                session_id=spec.get("session_id"),
                resolved_model=expected_model,
                final_reply_text=reply,
            )

    svc.registry.register(_MockCodexAdapter())
    return svc, repo, captured_prompts, mock_spec


def test_t11_legacy_plan_review_without_declaration_runs_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old session creates plan_review without formal params and without fixed lines -> runs cleanly with zero errors."""
    svc, repo, captured_prompts, mock_spec = _setup_single_lane_runner(tmp_path, monkeypatch)
    mock_spec["reply"] = "Plain legacy review output with no PLAN_REVIEW_RESULT line."

    created = svc.create_task(
        role="plan_review",
        prompt="Please review this design document in free-form style.",
        workdir=str(repo),
        worker="codex_acc01",
    )
    tid = created["task_id"]
    assert "plan_binding" not in created
    assert svc.db.get_plan_review(tid, 1) is None

    res = svc.run_turn(tid, 1)
    assert res["status"] == "completed"
    assert len(captured_prompts) == 1
    assert "Plan Review Target & Mandatory Result Format" not in captured_prompts[0]
    assert svc.db.get_plan_review(tid, 1) is None
    assert "plan_review" not in res["summary"]
    assert "plan_review_notice" not in res["summary"]

    # Follow-up turn without fixed lines also runs cleanly
    svc.reply_task(tid, expected_turn_id=1, prompt="One more question on section 3.")
    res2 = svc.run_turn(tid, 2)
    assert res2["status"] == "completed"
    assert svc.db.get_plan_review(tid, 2) is None
    assert "plan_review" not in res2["summary"]


def test_t11_fixed_line_binding_before_run_and_turn1_invalid_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old session fixed lines bind before run and converge; turn 1 malformed declaration runs cleanly but marks invalid_declaration."""
    svc, repo, captured_prompts, mock_spec = _setup_single_lane_runner(tmp_path, monkeypatch)
    plan = _write_plan(repo / "wip" / "t11" / "plan.md", body="# T11 Plan\n\nBody.\n", with_marker=True)
    ok_reply = "Looks good.\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用 多做=没有"
    mock_spec["reply"] = ok_reply

    # 1) Valid fixed-line prompt created without formal params -> no row at create, bound & converged on run
    c_ok = svc.create_task(
        role="plan_review",
        prompt="请审核以下计划：\n计划路径：wip/t11/plan.md\n审核部分：2\n重点看回退。",
        workdir=str(repo),
        worker="codex_acc01",
    )
    tid_ok = c_ok["task_id"]
    assert svc.db.get_plan_review(tid_ok, 1) is None

    r_ok = svc.run_turn(tid_ok, 1)
    assert r_ok["status"] == "completed"
    assert len(captured_prompts) == 1
    assert str(plan.resolve()) in captured_prompts[0]
    assert "第 2 部分" in captured_prompts[0]
    assert "Plan Review Target & Mandatory Result Format" in captured_prompts[0]
    pr_ok = svc.db.get_plan_review(tid_ok, 1)
    assert pr_ok is not None
    assert pr_ok["status"] == "converged"
    assert pr_ok["converged"] == 1
    assert r_ok["summary"]["plan_review"]["converged"] is True

    # 2) Turn 1 malformed declaration (missing 审核部分：) -> runs without error, skips plan prompt section,
    #    leaves zero plan_reviews rows, and writes summary["plan_review"] converged=False + plan_review_notice
    captured_prompts.clear()
    mock_spec["reply"] = ok_reply
    c_bad = svc.create_task(
        role="plan_review",
        prompt="计划路径：wip/t11/plan.md\n忘记写审核部分了",
        workdir=str(repo),
        worker="codex_acc01",
    )
    tid_bad = c_bad["task_id"]
    r_bad = svc.run_turn(tid_bad, 1)
    assert r_bad["status"] == "completed"
    assert len(captured_prompts) == 1
    assert "Plan Review Target & Mandatory Result Format" not in captured_prompts[0]
    assert svc.db.get_plan_review(tid_bad, 1) is None
    assert r_bad["summary"]["plan_review"]["status"] == "invalid_declaration"
    assert r_bad["summary"]["plan_review"]["converged"] is False
    assert "审核部分" in r_bad["summary"]["plan_review"]["reason"]
    assert r_bad["summary"]["plan_review_notice"] == r_bad["summary"]["plan_review"]["reason"]


def test_t11_followup_invalid_declaration_and_missing_file_single_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-up malformed declaration or deleted file invalidates prior convergence and never fakes convergence."""
    from agent_broker.plan_review import evaluate_plans_for_apply

    svc, repo, captured_prompts, mock_spec = _setup_single_lane_runner(tmp_path, monkeypatch)
    plan = _write_plan(repo / "wip" / "t11_fu" / "plan.md", body="# Followup Plan\n", with_marker=True)
    ok_reply = "All clear.\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=有 多做=没有"
    mock_spec["reply"] = ok_reply

    # Turn 1 converges
    c1 = svc.create_task(
        role="plan_review",
        prompt="Round 1",
        workdir=str(repo),
        worker="codex_acc01",
        plan_path="wip/t11_fu/plan.md",
        plan_part=2,
    )
    tid = c1["task_id"]
    r1 = svc.run_turn(tid, 1)
    assert r1["summary"]["plan_review"]["converged"] is True
    assert is_plan_review_converged(svc.db.get_latest_plan_review_for_plan(str(repo.resolve()), "wip/t11_fu/plan.md", 2))

    # Turn 2: follow-up writes malformed declaration (two plan paths), reviewer STILL outputs P0=0 P1=0
    captured_prompts.clear()
    svc.reply_task(
        tid,
        expected_turn_id=1,
        prompt="计划路径：wip/t11_fu/plan.md\n计划路径：wip/other/plan.md\n审核部分：2",
    )
    r2 = svc.run_turn(tid, 2)
    assert r2["status"] == "completed"
    assert len(captured_prompts) == 1
    assert "Plan Review Target & Mandatory Result Format" not in captured_prompts[0]
    assert r2["summary"]["plan_review"]["status"] == "invalid_declaration"
    assert r2["summary"]["plan_review"]["converged"] is False
    assert r2["summary"]["plan_review"]["reason"]
    assert r2["summary"]["plan_review_notice"] == r2["summary"]["plan_review"]["reason"]

    pr2 = svc.db.get_plan_review(tid, 2)
    assert pr2 is not None
    assert pr2["status"] == "invalid_declaration"
    assert pr2["converged"] == 0
    assert pr2["plan_rel_path"] == "wip/t11_fu/plan.md"

    # Turn 1's convergence MUST be invalidated by turn 2!
    latest_after_bad = svc.db.get_latest_plan_review_for_plan(str(repo.resolve()), "wip/t11_fu/plan.md", 2)
    assert latest_after_bad is not None
    assert latest_after_bad["review_turn_id"] == 2
    assert latest_after_bad["status"] == "invalid_declaration"
    assert is_plan_review_converged(latest_after_bad) is False
    with svc.db.readonly() as conn:
        ok_plans, rej = evaluate_plans_for_apply(
            conn, repo_root=repo, plan_paths=["wip/t11_fu/plan.md"], code_files=["src/a.py"]
        )
    assert ok_plans is None and rej is not None
    assert rej[0] == "review_not_converged"

    # Turn 3: plan file deleted BEFORE reply_task -> reply_task succeeds, run_turn records plan_file_missing
    captured_prompts.clear()
    plan.unlink()
    rep3 = svc.reply_task(tid, expected_turn_id=2, prompt="请继续复审")
    assert rep3["turn_id"] == 3
    r3 = svc.run_turn(tid, 3)
    assert r3["status"] == "completed"
    assert len(captured_prompts) == 1
    assert "Plan Review Target & Mandatory Result Format" not in captured_prompts[0]
    assert r3["summary"]["plan_review"]["status"] == "plan_file_missing"
    assert r3["summary"]["plan_review"]["converged"] is False
    assert r3["summary"]["plan_review"]["reason"]
    assert r3["summary"]["plan_review_notice"] == r3["summary"]["plan_review"]["reason"]

    pr3 = svc.db.get_plan_review(tid, 3)
    assert pr3 is not None
    assert pr3["status"] == "plan_file_missing"
    assert pr3["converged"] == 0


def test_t11_latest_plan_review_tracks_actual_turns_and_newer_converged_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Queued / cancelled-before-run / failed follow-up turns invalidate prior convergence; newer converged task supersedes."""
    from agent_broker.plan_review import evaluate_plans_for_apply

    svc, repo, _, mock_spec = _setup_single_lane_runner(tmp_path, monkeypatch)
    _write_plan(repo / "wip" / "t11_turns" / "plan.md", body="# Actual Turns Plan\n", with_marker=True)
    mock_spec["reply"] = "Converged.\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用 多做=没有"

    # Task A turn 1 converges
    ta = svc.create_task(
        role="plan_review",
        prompt="Round 1",
        workdir=str(repo),
        worker="codex_acc01",
        plan_path="wip/t11_turns/plan.md",
        plan_part=2,
    )
    tid_a = ta["task_id"]
    svc.run_turn(tid_a, 1)
    with svc.db.readonly() as conn:
        ok_plans, rej = evaluate_plans_for_apply(
            conn, repo_root=repo, plan_paths=["wip/t11_turns/plan.md"], code_files=["src/x.py"]
        )
    assert ok_plans is not None and rej is None

    # Reply turn 2 (queued, never run) -> MUST invalidate convergence
    svc.reply_task(tid_a, expected_turn_id=1, prompt="Round 2 queued")
    assert svc.db.get_plan_review(tid_a, 2) is None
    latest_q = svc.db.get_latest_plan_review_for_plan(str(repo.resolve()), "wip/t11_turns/plan.md", 2)
    assert latest_q is not None and latest_q["review_turn_id"] == 2 and latest_q["status"] == "queued"
    assert is_plan_review_converged(latest_q) is False
    with svc.db.readonly() as conn:
        ok_plans, rej = evaluate_plans_for_apply(
            conn, repo_root=repo, plan_paths=["wip/t11_turns/plan.md"], code_files=["src/x.py"]
        )
    assert ok_plans is None and rej is not None and rej[0] == "review_not_converged"

    # Cancel turn 2 BEFORE run -> still has no plan_reviews row, MUST still invalidate convergence!
    cancel_res = svc.cancel_task(tid_a)
    assert cancel_res["state"] == "cancelled"
    assert svc.db.get_plan_review(tid_a, 2) is None
    latest_c = svc.db.get_latest_plan_review_for_plan(str(repo.resolve()), "wip/t11_turns/plan.md", 2)
    assert latest_c is not None and latest_c["review_turn_id"] == 2 and latest_c["status"] == "cancelled"
    assert is_plan_review_converged(latest_c) is False
    with svc.db.readonly() as conn:
        ok_plans, rej = evaluate_plans_for_apply(
            conn, repo_root=repo, plan_paths=["wip/t11_turns/plan.md"], code_files=["src/x.py"]
        )
    assert ok_plans is None and rej is not None and rej[0] == "review_not_converged"

    # Turn 3 queued then marked failed without plan_reviews row -> MUST still invalidate convergence!
    svc.reply_task(tid_a, expected_turn_id=2, prompt="Round 3 fails before bind")
    _mark_turn_terminal(svc.db, tid_a, 3, AttemptStatus.FAILED)
    latest_f = svc.db.get_latest_plan_review_for_plan(str(repo.resolve()), "wip/t11_turns/plan.md", 2)
    assert latest_f is not None and latest_f["review_turn_id"] == 3 and latest_f["status"] == "failed"
    assert is_plan_review_converged(latest_f) is False

    # Open a NEW review task B later -> converges -> supersedes Task A's cancelled/failed turns and passes apply check!
    tb = svc.create_task(
        role="plan_review",
        prompt="Fresh review\n计划路径：wip/t11_turns/plan.md\n审核部分：2",
        workdir=str(repo),
        worker="codex_acc01",
    )
    tid_b = tb["task_id"]
    svc.run_turn(tid_b, 1)
    latest_b = svc.db.get_latest_plan_review_for_plan(str(repo.resolve()), "wip/t11_turns/plan.md", 2)
    assert latest_b is not None
    assert latest_b["review_task_id"] == tid_b
    assert latest_b["status"] == "converged"
    assert is_plan_review_converged(latest_b) is True
    with svc.db.readonly() as conn:
        ok_plans, rej = evaluate_plans_for_apply(
            conn, repo_root=repo, plan_paths=["wip/t11_turns/plan.md"], code_files=["src/x.py"]
        )
    assert ok_plans is not None and rej is None


def test_t11_help_text_drops_required_for_plan_review() -> None:
    """MCP docstring and CLI help no longer claim plan_path is required for role=plan_review."""
    mcp_src = Path(cli_mod.__file__).with_name("mcp_server.py").read_text(encoding="utf-8")
    cli_src = Path(cli_mod.__file__).read_text(encoding="utf-8")
    assert "REQUIRES both ``plan_path`` and ``plan_part``" not in mcp_src
    assert "required for role=plan_review" not in cli_src


# ---------------------------------------------------------------------------
# T35b: Step detail file binding, follow-up, prompt section, and settlement
# ---------------------------------------------------------------------------

_T35B_MAIN_PLAN_BODY = (
    "# 主计划\n\n"
    "## 第 1 部分：目的、方向、逻辑步骤\n\n"
    "### 逻辑步骤\n\n"
    "1. 步骤一：解析输入并校验。输入：原始文本；输出：结构化结果。\n"
    "2. 步骤二：落库并回报。输入：结构化结果；输出：状态记录。\n\n"
    "### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）\n\n"
    "- **P1** 口径 ｜ 使用者原话：「按步拆分，不要多做。」 ｜ 第 1 步。\n\n"
    "<!-- plan-part1-end -->\n\n"
    "## 第 2 部分\n\n"
    "按逻辑步骤拆成独立文件。\n"
)


def _write_t35b_step_file(
    path: Path,
    *,
    main_rel: str = "wip/demo/plan.md",
    step_id: str = "1",
    body: str = "## 实现细节\n\n完成步骤一。\n",
    with_marker: bool = True,
) -> Path:
    header = f"主计划：{main_rel}\n逻辑步骤：{step_id}\n\n"
    return _write_plan(path, body=header + body, with_marker=with_marker)


def test_t35b_step_detail_binding_records_step_sha256_and_rejects_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step detail file binds part1_sha256 to main plan's logical step; malformed header/missing step/part=1 rejected."""
    from agent_broker import plan_text

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    repo = _init_git_repo(tmp_path / "repo")
    main_plan = _write_plan(repo / "wip" / "demo" / "plan.md", body=_T35B_MAIN_PLAN_BODY, with_marker=True)
    step1 = _write_t35b_step_file(repo / "wip" / "demo" / "plan_steps" / "step1.md")
    svc, _, _ = _make_service(tmp_path)
    mcp = create_mcp_server(svc)

    res = _call_mcp_tool(
        mcp,
        "create_task",
        {
            "role": "plan_review",
            "prompt": "审单步细节",
            "workdir": str(repo),
            "plan_path": "wip/demo/plan_steps/step1.md",
            "plan_part": 2,
        },
    )
    assert "error_code" not in res, res
    tid = res["task_id"]
    expected_step_sha = plan_text.logical_step_sha256(main_plan.read_text(encoding="utf-8"), "1")
    assert expected_step_sha is not None
    expected_fp = compute_plan_body_fingerprint(step1)
    expected_norm = plan_text.body_norm_sha256(step1.read_bytes())

    assert res["plan_binding"]["plan_rel_path"] == "wip/demo/plan_steps/step1.md"
    assert res["plan_binding"]["plan_part"] == 2
    assert res["plan_binding"]["part1_sha256"] == expected_step_sha
    assert res["plan_binding"]["body_sha256"] == expected_fp.sha256
    assert res["plan_binding"]["body_norm_sha256"] == expected_norm

    row = svc.db.get_plan_review(tid, 1)
    assert row is not None
    assert row["plan_rel_path"] == "wip/demo/plan_steps/step1.md"
    assert row["plan_part"] == 2
    assert row["part1_sha256"] == expected_step_sha
    assert row["submitted_body_sha256"] == expected_fp.sha256
    assert row["body_norm_sha256"] == expected_norm

    # Single-step detail file submitted with plan_part=1 must be rejected with usage guidance
    res_p1 = _call_mcp_tool(
        mcp,
        "create_task",
        {
            "role": "plan_review",
            "prompt": "误传第 1 部分",
            "workdir": str(repo),
            "plan_path": "wip/demo/plan_steps/step1.md",
            "plan_part": 1,
        },
    )
    assert res_p1.get("error_code") == ErrorCode.CONFIG_ERROR.value
    assert "plan_part=2" in res_p1.get("detail", "")
    assert "主计划：" in res_p1.get("detail", "") and "逻辑步骤：" in res_p1.get("detail", "")

    # Malformed header (missing 逻辑步骤：), invalid main plan path, missing step ID -> all rejected
    bad_header = _write_plan(repo / "wip" / "demo" / "plan_steps" / "bad_header.md", body="主计划：wip/demo/plan.md\n\n内容。\n")
    bad_main = _write_t35b_step_file(repo / "wip" / "demo" / "plan_steps" / "bad_main.md", main_rel="wip/demo/missing.md")
    bad_step = _write_t35b_step_file(repo / "wip" / "demo" / "plan_steps" / "bad_step.md", step_id="99")
    for p in (bad_header, bad_main, bad_step):
        with pytest.raises(BrokerDBError) as exc_info:
            svc.create_task(
                role="plan_review",
                prompt="审单步",
                workdir=str(repo),
                plan_path=str(p.relative_to(repo)),
                plan_part=2,
            )
        assert exc_info.value.code == ErrorCode.CONFIG_ERROR
        assert "主计划：" in exc_info.value.message and "逻辑步骤：" in exc_info.value.message


def test_t35b_fixed_line_step_detail_and_followup_reply_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fixed-line prompt and reply_task follow-ups bind/refresh part1_sha256 and reject part=1 or broken header."""
    from agent_broker import plan_text

    svc, repo, captured_prompts, mock_spec = _setup_single_lane_runner(tmp_path, monkeypatch)
    main_plan = _write_plan(repo / "wip" / "demo" / "plan.md", body=_T35B_MAIN_PLAN_BODY, with_marker=True)
    step1 = _write_t35b_step_file(repo / "wip" / "demo" / "plan_steps" / "step1.md")
    ok_reply = "Looks good.\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用 多做=没有"
    mock_spec["reply"] = ok_reply

    # 1) Fixed-line prompt with 审核部分：2 binds step sha256 and converges
    c1 = svc.create_task(
        role="plan_review",
        prompt="请审单步：\n计划路径：wip/demo/plan_steps/step1.md\n审核部分：2",
        workdir=str(repo),
        worker="codex_acc01",
    )
    tid = c1["task_id"]
    r1 = svc.run_turn(tid, 1)
    assert r1["status"] == "completed"
    pr1 = svc.db.get_plan_review(tid, 1)
    assert pr1 is not None and pr1["status"] == "converged"
    sha_v1 = plan_text.logical_step_sha256(main_plan.read_text(encoding="utf-8"), "1")
    assert pr1["part1_sha256"] == sha_v1
    assert "只审本步" in captured_prompts[0]
    assert "wip/demo/plan.md" in captured_prompts[0]

    # 2) reply_task after editing main plan step 1 refreshes part1_sha256
    updated_main = _T35B_MAIN_PLAN_BODY.replace("解析输入并校验", "解析输入并严格校验")
    _write_plan(main_plan, body=updated_main, with_marker=True)
    sha_v2 = plan_text.logical_step_sha256(main_plan.read_text(encoding="utf-8"), "1")
    assert sha_v2 is not None and sha_v2 != sha_v1
    svc.reply_task(tid, expected_turn_id=1, prompt="按新步骤一复审")
    r2 = svc.run_turn(tid, 2)
    assert r2["status"] == "completed"
    pr2 = svc.db.get_plan_review(tid, 2)
    assert pr2 is not None and pr2["status"] == "converged"
    assert pr2["part1_sha256"] == sha_v2

    # 3) Breaking step header before reply_task marks turn 3 invalid_declaration
    _write_plan(step1, body="主计划：wip/demo/plan.md\n\n少了逻辑步骤行。\n", with_marker=True)
    svc.reply_task(tid, expected_turn_id=2, prompt="继续复审")
    r3 = svc.run_turn(tid, 3)
    assert r3["status"] == "completed"
    pr3 = svc.db.get_plan_review(tid, 3)
    assert pr3 is not None and pr3["status"] == "invalid_declaration" and pr3["converged"] == 0

    # 4) Fixed-line prompt submitting step detail file as 审核部分：1 -> invalid_declaration
    _write_t35b_step_file(step1)
    c_p1 = svc.create_task(
        role="plan_review",
        prompt="计划路径：wip/demo/plan_steps/step1.md\n审核部分：1",
        workdir=str(repo),
        worker="codex_acc01",
    )
    r_p1 = svc.run_turn(c_p1["task_id"], 1)
    assert r_p1["status"] == "completed"
    pr_p1 = svc.db.get_plan_review(c_p1["task_id"], 1)
    assert pr_p1 is not None and pr_p1["status"] == "invalid_declaration" and pr_p1["converged"] == 0
    assert "plan_part=2" in str(pr_p1["reason"])


def test_t35b_evaluate_round_detects_mid_review_step_body_or_main_step_change(tmp_path: Path) -> None:
    """Settlement verifies both step file raw body and main plan's logical step stayed unchanged during review."""
    from agent_broker import plan_text
    from agent_broker.plan_review import build_plan_review_binding, evaluate_plan_review_round

    repo = _init_git_repo(tmp_path / "repo")
    main_plan = _write_plan(repo / "wip" / "demo" / "plan.md", body=_T35B_MAIN_PLAN_BODY, with_marker=True)
    step1 = _write_t35b_step_file(repo / "wip" / "demo" / "plan_steps" / "step1.md")

    binding = build_plan_review_binding("wip/demo/plan_steps/step1.md", 2, base_repo_root=repo)
    ok_lanes = [
        {"worker_id": "w1", "status": "completed", "valid": True, "converged": True, "overdo": "没有"},
        {"worker_id": "w2", "status": "completed", "valid": True, "converged": True, "overdo": "没有"},
    ]

    # 1) Editing an UNRELATED step (step 2) in main plan does not invalidate step 1 settlement
    _write_plan(main_plan, body=_T35B_MAIN_PLAN_BODY.replace("落库并回报", "落库并输出摘要"), with_marker=True)
    s_ok = evaluate_plan_review_round(
        review_mode="dual",
        single_lane_reason=None,
        lanes=ok_lanes,
        submitted_path=Path(binding.submitted_path),
        submitted_body_sha256=binding.body_sha256,
        submitted_has_marker=binding.has_marker,
        turn_status=AttemptStatus.COMPLETED,
        plan_repo_root=binding.plan_repo_root,
        plan_part=2,
        submitted_part1_sha256=binding.part1_sha256,
    )
    assert s_ok.status == "converged" and s_ok.converged is True

    # 2) Editing step 1 in main plan during review -> not_converged
    _write_plan(main_plan, body=_T35B_MAIN_PLAN_BODY.replace("解析输入并校验", "改动步骤一"), with_marker=True)
    s_main_changed = evaluate_plan_review_round(
        review_mode="dual",
        single_lane_reason=None,
        lanes=ok_lanes,
        submitted_path=Path(binding.submitted_path),
        submitted_body_sha256=binding.body_sha256,
        submitted_has_marker=binding.has_marker,
        turn_status=AttemptStatus.COMPLETED,
        plan_repo_root=binding.plan_repo_root,
        plan_part=2,
        submitted_part1_sha256=binding.part1_sha256,
    )
    assert s_main_changed.status == "not_converged" and s_main_changed.converged is False
    assert "changed during review" in s_main_changed.reason

    # 3) Restoring main plan, editing step detail raw body during review -> not_converged
    _write_plan(main_plan, body=_T35B_MAIN_PLAN_BODY, with_marker=True)
    _write_t35b_step_file(step1, body="## 实现细节\n\n审中途改了正文。\n")
    s_body_changed = evaluate_plan_review_round(
        review_mode="dual",
        single_lane_reason=None,
        lanes=ok_lanes,
        submitted_path=Path(binding.submitted_path),
        submitted_body_sha256=binding.body_sha256,
        submitted_has_marker=binding.has_marker,
        turn_status=AttemptStatus.COMPLETED,
        plan_repo_root=binding.plan_repo_root,
        plan_part=2,
        submitted_part1_sha256=binding.part1_sha256,
    )
    assert s_body_changed.status == "not_converged" and s_body_changed.converged is False
    assert "Plan body changed during review" in s_body_changed.reason
    assert plan_text.logical_step_sha256(main_plan.read_text(encoding="utf-8"), "1") == binding.part1_sha256


def test_t35b_prompt_section_for_step_detail_and_whole_plan_regression(tmp_path: Path) -> None:
    """Step detail prompt states single-step scope, main plan + snapshot reference, and keeps impl_questions & 3 checks."""
    from agent_broker.plan_review import StepDetailBinding, build_plan_review_prompt_section

    step_binding = StepDetailBinding(
        main_plan_repo_root=str(tmp_path),
        main_plan_rel_path="wip/demo/plan.md",
        main_plan_path=str(tmp_path / "wip/demo/plan.md"),
        step_id="1",
        step_sha256="a" * 64,
    )
    step_sec = build_plan_review_prompt_section(
        str(tmp_path / "wip/demo/plan_steps/step1.md"),
        2,
        impl_questions=[("Q7", "确认边界输入如何处理")],
        step_detail=step_binding,
    )
    assert "只审本步" in step_sec
    assert "wip/demo/plan.md" in step_sec
    assert "逻辑步骤" in step_sec and "`1`" in step_sec
    assert "原则快照" in step_sec
    assert "同类问题" in step_sec and "根源消灭" in step_sec and "多做" in step_sec
    assert "PLAN_REVIEW_RESULT" in step_sec and "多做=<有|没有>" in step_sec
    assert "Q7：确认边界输入如何处理" in step_sec
    assert "不属于本步的问题，写明归别的步骤即可，不挡本步。" in step_sec

    whole_sec = build_plan_review_prompt_section(
        str(tmp_path / "wip/demo/plan.md"),
        2,
        impl_questions=[("Q7", "确认边界输入如何处理")],
    )
    assert "只审本步" not in whole_sec
    assert "多做=<有|没有>" in whole_sec
    assert "Q7：确认边界输入如何处理" in whole_sec
    assert "不属于本步的问题" not in whole_sec


def test_t35b_step_detail_multisubsection_binding_and_error_hint(tmp_path: Path) -> None:
    """Multi-subsection plans bind via 小节号.序号; missing step hints 小节号.序号 only for such plans."""
    from agent_broker import plan_text
    from agent_broker.plan_review import StepDetailError, resolve_step_detail

    repo = _init_git_repo(tmp_path / "repo")
    multi_body = (
        "# 模块方向\n\n"
        "## 2 逻辑步骤（一行一个环节）\n\n"
        "### 2.1 数据处理线\n\n"
        "1. 读取输入。\n"
        "2. 写入存储。\n\n"
        "### 2.2 收尾验收线\n\n"
        "1. 补齐测试。\n"
        "2. 对照计划三问自查。\n\n"
        f"{plan_text.SNAPSHOT_HEADING_EXAMPLE}\n\n"
        "- P1：测试。\n\n"
        f"{plan_text.PART1_END_MARKER}\n"
    )
    main_multi = _write_plan(repo / "wip" / "demo" / "02_direction.md", body=multi_body, with_marker=True)
    ok_step = _write_t35b_step_file(
        repo / "wip" / "demo" / "steps" / "step_2_1_1.md",
        main_rel="wip/demo/02_direction.md",
        step_id="2.1.1",
    )
    binding = resolve_step_detail(ok_step, plan_repo_root=str(repo), plan_part=2)
    assert binding is not None
    assert binding.step_id == "2.1.1"
    assert binding.step_sha256 == plan_text.logical_step_sha256(main_multi.read_text(encoding="utf-8"), "2.1.1")

    # Wrong step IDs (`1`, `2.1`) on a multi-subsection plan include the `小节号.序号` hint.
    for wrong_id in ("1", "2.1"):
        bad_step = _write_t35b_step_file(
            repo / "wip" / "demo" / "steps" / f"bad_{wrong_id}.md",
            main_rel="wip/demo/02_direction.md",
            step_id=wrong_id,
        )
        with pytest.raises(StepDetailError) as exc_info:
            resolve_step_detail(bad_step, plan_repo_root=str(repo), plan_part=2)
        assert "小节号.序号" in str(exc_info.value)

    # Non-multi-subsection plan does NOT include the `小节号.序号` hint.
    _write_plan(repo / "wip" / "demo" / "plan.md", body=_T35B_MAIN_PLAN_BODY, with_marker=True)
    bad_flat = _write_t35b_step_file(
        repo / "wip" / "demo" / "steps" / "bad_flat.md",
        main_rel="wip/demo/plan.md",
        step_id="99",
    )
    with pytest.raises(StepDetailError) as exc_info:
        resolve_step_detail(bad_flat, plan_repo_root=str(repo), plan_part=2)
    assert "小节号.序号" not in str(exc_info.value)
