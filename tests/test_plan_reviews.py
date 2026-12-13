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

    # plan_review without plan_path -> rejected
    with pytest.raises(BrokerDBError) as exc_missing:
        svc.create_task(role="plan_review", prompt="review", workdir=str(repo))
    assert exc_missing.value.code == ErrorCode.CONFIG_ERROR
    assert "plan_path" in exc_missing.value.message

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

    # Complete turn 1, edit plan body and add marker, then reply_task -> new row with recomputed fingerprint
    _mark_turn_terminal(svc.db, tid, 1, AttemptStatus.COMPLETED)
    _write_plan(plan, body="# V2 updated\n", with_marker=True, tail="## 评审记录\n")
    r2 = svc.reply_task(tid, expected_turn_id=1, prompt="round 2")
    assert r2["turn_id"] == 2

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

    # If the submitted plan file disappears before reply_task, reply_task rejects without mutating DB
    _mark_turn_terminal(svc.db, tid, 2, AttemptStatus.COMPLETED)
    plan.unlink()
    with pytest.raises(BrokerDBError) as exc_deleted:
        svc.reply_task(tid, expected_turn_id=2, prompt="round 3 after delete")
    assert exc_deleted.value.code == ErrorCode.CONFIG_ERROR
    with svc.db.readonly() as conn:
        t_row = conn.execute("SELECT latest_turn_id FROM tasks WHERE task_id=?", (tid,)).fetchone()
        assert t_row["latest_turn_id"] == 2
        cnt = conn.execute("SELECT COUNT(*) FROM plan_reviews WHERE review_task_id=?", (tid,)).fetchone()[0]
        assert cnt == 2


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
