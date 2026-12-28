"""T3 tests: plan-gated apply, dictionary fallback, rejection logging, exemptions, git flows, and display."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from typing import Any

import pytest
import yaml

from agent_broker.adapters.base import LaunchPlan, ParsedTurnResult
from agent_broker.analytics import build_report
import agent_broker.cli as cli_mod
from agent_broker.config import DEFAULT_CONFIG_YAML, parse_and_validate_config
from agent_broker.dashboard import render_html, render_terminal, report_to_json
from agent_broker.db import BrokerDB, BrokerDBError
from agent_broker.git_ops import (
    apply_task,
    capture_immutable_artifact,
    create_worktree,
    inspect_repo_baseline,
)
from agent_broker.mcp_server import create_mcp_server
from agent_broker.models import (
    AttemptStatus,
    ErrorCode,
    ProbeResult,
    QuotaSnapshot,
    ReviewVerdict,
    WindowUsage,
)
from agent_broker.plan_review import (
    PLAN_BODY_END_MARKER,
    SINGLE_LANE_CONFIG_SINGLE,
    SINGLE_LANE_EXPLICIT_WORKER,
    SINGLE_LANE_POOL_DEGRADED,
    SINGLE_LANE_STICKY_RESUME,
    PlanReviewSettlement,
    build_plan_review_binding,
    compute_plan_body_fingerprint,
)
from agent_broker.proc import compute_cred_fingerprint
from agent_broker.runner import AdapterRegistry, BrokerService

FORBIDDEN_HTML_URL_RE = re.compile(r"https?://|//cdn", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


def _sample_rule_dict_text(
    *,
    code_exts: list[str] | None = None,
    code_names: list[str] | None = None,
    config_exts: list[str] | None = None,
    draft_dirs: list[str] | None = None,
    malformed: bool = False,
) -> str:
    if malformed:
        return (
            "# Broken Dictionary\n"
            "<!-- rule-dict:config:start -->\n"
            "```json\n{not valid json\n```\n"
            "<!-- rule-dict:config:end -->\n"
        )
    cfg = {
        "version": 1,
        "fresh_calls": 50,
        "notes": {"block": "blocked", "stop": "stop", "danger": "danger"},
        "edit_code": {
            "code_exts": code_exts if code_exts is not None else [".py", ".sh", ".cpp", ".ts"],
            "code_names": code_names if code_names is not None else ["Makefile", "Dockerfile"],
            "config_exts": config_exts if config_exts is not None else [".yaml", ".yml", ".json", ".toml"],
            "draft_dirs": draft_dirs if draft_dirs is not None else ["wip", "issues"],
        },
        "wrappers": {},
        "command_triggers": [],
        "deny": [],
    }
    return (
        "# Rule Dictionary\n\n"
        "<!-- rule-dict:index:start -->\n- test\n<!-- rule-dict:index:end -->\n\n"
        "<!-- rule-dict:config:start -->\n```json\n"
        + json.dumps(cfg, indent=2)
        + "\n```\n<!-- rule-dict:config:end -->\n"
    )


def _install_repo_dictionary(repo: Path, dict_text: str | None = None, *, commit: bool = True) -> Path:
    rules_dir = repo / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    dict_path = rules_dir / "rule_dictionary.md"
    dict_path.write_text(dict_text if dict_text is not None else _sample_rule_dict_text(), encoding="utf-8")
    (repo / "AGENTS.md").write_text(
        '# Rules\n<!-- rule-dict:index:start src="rules/rule_dictionary.md" -->\n<!-- rule-dict:index:end -->\n',
        encoding="utf-8",
    )
    if commit:
        subprocess.run(["git", "add", "AGENTS.md", "rules/rule_dictionary.md"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add rule dictionary"], cwd=repo, check=True)
    return dict_path


def _init_repo(
    path: Path,
    *,
    files: dict[str, str] | None = None,
    with_dict: bool = False,
    dict_text: str | None = None,
) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    base_files = {"README.md": "init\n", "src/app.py": "print('v1')\n"}
    if files:
        base_files.update(files)
    for rel, content in base_files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    if with_dict:
        _install_repo_dictionary(path, dict_text=dict_text, commit=True)
    return path


def _write_plan(
    path: Path,
    body: str = "# Plan\n\n## Part 1\nLogic.\n\n## Part 2\nDetails.\n",
    *,
    with_marker: bool = True,
    tail: str = "## 评审记录\n初始。\n",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if with_marker:
        path.write_text(f"{body}{PLAN_BODY_END_MARKER}\n{tail}", encoding="utf-8")
    else:
        path.write_text(body, encoding="utf-8")
    return path


def _make_config_yaml() -> str:
    d = yaml.safe_load(DEFAULT_CONFIG_YAML)
    return yaml.safe_dump(d, sort_keys=False)


def _make_service(
    tmp_path: Path,
    *,
    require_plan_review_on_apply: bool | None = True,
    shared_rule_dictionary_path: str | None = None,
    registry: AdapterRegistry | None = None,
) -> tuple[BrokerService, Path, Path]:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(_make_config_yaml(), encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    state_dir = tmp_path / "state"
    svc = BrokerService(config_path=cfg_path, state_dir=state_dir, registry=registry)
    if require_plan_review_on_apply is not None or shared_rule_dictionary_path is not None:
        svc.db.set_plan_gate_settings(
            enabled=require_plan_review_on_apply,
            shared_rule_dictionary_path=shared_rule_dictionary_path,
        )
    cfg, _ = svc.load_config()
    # Seed fresh quota snapshots so claims/runs work cleanly without external CLI probes.
    for acc_id, drv, bucket in (
        ("agy_acc01", "agy", "gemini"),
        ("codex_acc01", "codex", "default"),
        ("claude_acc01", "claude", "default"),
    ):
        seq = svc.db.acquire_probe_lease(acc_id, 10.0)
        if seq is not None:
            svc.db.commit_probe_snapshot(
                cfg,
                acc_id,
                f"{acc_id}@example.com",
                compute_cred_fingerprint([]),
                seq,
                1.0,
                [
                    QuotaSnapshot(
                        "",
                        drv,
                        bucket,
                        {"5h": WindowUsage("5h", 5.0), "7d": WindowUsage("7d", 5.0)},
                        True,
                        seq,
                        1.0,
                        2.0,
                    )
                ],
            )
    return svc, cfg_path, state_dir


def _create_completed_write_task(
    svc: BrokerService,
    repo: Path,
    edits: dict[str, str | None],
    *,
    prompt: str = "implement change",
) -> tuple[str, str, Path]:
    """Create a write task, apply ``edits`` in its isolated worktree, capture artifact, and mark completed."""
    base = inspect_repo_baseline(repo, require_clean=True)
    tid, _ = svc.db.create_task(
        role="implement",
        mode="write",
        prompt=prompt,
        repo_root=str(base.repo_root),
        workdir=str(repo),
        target_branch=base.target_branch,
        base_oid=base.base_oid,
    )
    wt = svc.state_dir / "worktrees" / tid
    create_worktree(base.repo_root, base.base_oid, wt)
    for rel, content in edits.items():
        target = wt / rel
        if content is None:
            if target.exists() or target.is_symlink():
                target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    art = capture_immutable_artifact(wt, base.base_oid, svc.state_dir / "artifacts" / f"{tid}_t1")
    cfg = svc.db.get_published_config()
    assert cfg is not None
    claim = svc.db.claim_attempt(cfg, tid, 1, 100, "s0")
    assert claim.claimed and claim.attempt_id
    svc.db.cas_start_running(claim.attempt_id, 101, "w0", 900)
    svc.db.cas_complete_attempt(
        claim.attempt_id,
        status=AttemptStatus.COMPLETED,
        summary={"ok": True},
        session_id=f"sess-{tid}",
        patch_sha256=art.patch_sha256,
        artifact_dir=str(art.artifact_dir),
        worktree_path=str(wt),
    )
    return tid, art.patch_sha256, wt


def _record_plan_review_round(
    svc: BrokerService,
    *,
    plan_path: str | Path,
    base_repo_root: Path,
    plan_part: int = 2,
    converged: bool = True,
    status: str | None = None,
    review_mode: str = "dual",
    single_lane_reason: str | None = None,
    reason: str | None = None,
    now: float | None = None,
) -> tuple[str, int]:
    """Create and settle a realistic top-level plan_review round in DB."""
    binding = build_plan_review_binding(str(plan_path), plan_part, base_repo_root=base_repo_root)
    base = inspect_repo_baseline(base_repo_root, require_clean=False)
    ts = time.time() if now is None else now
    tid, turn_id = svc.db.create_task(
        role="plan_review",
        mode="read_only",
        prompt=f"review part {plan_part}",
        repo_root=str(base.repo_root),
        workdir=str(base.repo_root),
        target_branch=base.target_branch,
        base_oid=base.base_oid,
        plan_review=binding,
        now=ts,
    )
    cfg = svc.db.get_published_config()
    assert cfg is not None
    final_status = status if status is not None else ("converged" if converged else "not_converged")
    final_reason = reason if reason is not None else ("converged" if converged else "blocking issues remain (P0=0, P1=1)")
    lanes = (
        {"worker_id": "codex_acc01", "status": "completed", "valid": True, "converged": converged, "p0": 0, "p1": 0 if converged else 1, "p2": 0},
    ) if review_mode == "single" else (
        {"worker_id": "codex_acc01", "status": "completed", "valid": True, "converged": converged, "p0": 0, "p1": 0 if converged else 1, "p2": 0},
        {"worker_id": "opus_acc01", "status": "completed", "valid": True, "converged": converged, "p0": 0, "p1": 0, "p2": 0},
    )
    settlement = PlanReviewSettlement(
        review_mode=review_mode,
        single_lane_reason=single_lane_reason,
        status=final_status,
        converged=converged and final_status == "converged",
        reason=final_reason,
        completed_body_sha256=binding.body_sha256,
        completed_has_marker=binding.has_marker,
        lanes=lanes,
    )
    if status == "pending":
        return tid, turn_id
    claim = svc.db.claim_attempt(cfg, tid, turn_id, 200, "r0", now=ts)
    assert claim.claimed and claim.attempt_id
    svc.db.cas_start_running(claim.attempt_id, 201, "rw0", 900, now=ts)
    svc.db.cas_complete_attempt(
        claim.attempt_id,
        status=AttemptStatus.COMPLETED,
        summary={"plan_review": settlement.to_summary_dict()},
        session_id=f"rs-{tid}",
        plan_review_settlement=settlement,
        now=ts + 1.0,
    )
    return tid, turn_id


def _call_mcp_tool(mcp_server: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    raw = asyncio.run(mcp_server.call_tool(name, arguments))
    if hasattr(raw, "content"):
        blocks = raw.content
    elif isinstance(raw, tuple):
        blocks = raw[0]
    else:
        blocks = raw
    text = blocks[0].text if isinstance(blocks, list) else str(blocks)
    return json.loads(text)


def _git_head(repo: Path) -> str:
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


def _git_status(repo: Path) -> str:
    return subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True).strip()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# 1. Normal apply failing tests (all gate cases + dictionary resolution)
# ---------------------------------------------------------------------------


def test_apply_empty_manifest_and_docs_only_bypass_plan_check(tmp_path: Path) -> None:
    # No dictionary configured at all -> empty manifest still succeeds directly!
    repo_empty = _init_repo(tmp_path / "repo_empty", with_dict=False)
    svc_no_dict, _, _ = _make_service(tmp_path / "svc1", require_plan_review_on_apply=True)
    tid_empty, sha_empty, _ = _create_completed_write_task(svc_no_dict, repo_empty, {})
    res_empty = svc_no_dict.worktree_action(tid_empty, "apply", expected_patch_sha256=sha_empty, require_review_match=False)
    assert res_empty["status"] == "applied"

    # Docs-only change in repo with dictionary -> passes without plan_paths
    repo_doc = _init_repo(tmp_path / "repo_doc", with_dict=True)
    svc_doc, _, _ = _make_service(tmp_path / "svc2", require_plan_review_on_apply=True)
    tid_doc, sha_doc, _ = _create_completed_write_task(
        svc_doc, repo_doc, {"docs/guide.md": "# Guide\n", "wip/notes.md": "draft\n"}
    )
    res_doc = svc_doc.worktree_action(tid_doc, "apply", expected_patch_sha256=sha_doc, require_review_match=False)
    assert res_doc["status"] == "applied"
    assert (repo_doc / "docs/guide.md").read_text(encoding="utf-8") == "# Guide\n"


def test_apply_code_without_plan_rejected_preserves_state_and_logs_each_retry(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)
    tid, sha, wt = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})

    head_before = _git_head(repo)
    app_before = (repo / "src/app.py").read_text(encoding="utf-8")

    # 1st attempt without plan_paths -> rejected
    with pytest.raises(BrokerDBError) as ei1:
        svc.worktree_action(tid, "apply", expected_patch_sha256=sha, require_review_match=False)
    assert ei1.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert "src/app.py" in ei1.value.message

    # Target repo untouched, worktree & artifact intact, no apply_journal, apply_status='none'
    assert _git_head(repo) == head_before
    assert _git_status(repo) == ""
    assert (repo / "src/app.py").read_text(encoding="utf-8") == app_before
    assert wt.exists() and (wt / "src/app.py").read_text(encoding="utf-8") == "print('v2')\n"
    task, turn = svc.db.get_task_and_turn(tid)
    assert task["apply_status"] == "none"
    assert turn["patch_sha256"] == sha
    with svc.db.readonly() as conn:
        j_cnt = conn.execute("SELECT COUNT(*) FROM apply_journals WHERE task_id=?", (tid,)).fetchone()[0]
        r_rows = conn.execute("SELECT * FROM plan_apply_rejections WHERE task_id=? ORDER BY id ASC", (tid,)).fetchall()
    assert j_cnt == 0
    assert len(r_rows) == 1
    assert r_rows[0]["reason_code"] == "missing_plan_path"
    assert r_rows[0]["patch_sha256"] == sha

    # 2nd identical retry -> still rejected AND appends a 2nd rejection row
    with pytest.raises(BrokerDBError) as ei2:
        svc.worktree_action(tid, "apply", expected_patch_sha256=sha, require_review_match=False)
    assert ei2.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    res_info = svc.get_result(tid)
    assert len(res_info["plan_apply_rejections"]) == 2
    assert all(r["reason_code"] == "missing_plan_path" for r in res_info["plan_apply_rejections"])


def test_apply_plan_gate_distinct_rejection_reasons_and_valid_pass(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    plan_repo = _init_repo(tmp_path / "plan_repo")
    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})

    # 1. Invalid plan path (outside git repo) -> rejected
    outside_plan = _write_plan(tmp_path / "not_a_repo" / "plan.md")
    with pytest.raises(BrokerDBError) as ei_inv:
        svc.worktree_action(
            tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(outside_plan)]
        )
    assert ei_inv.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert "Git" in ei_inv.value.message or "outside" in ei_inv.value.message

    # 2. Only Part 1 reviewed -> rejected with part2_not_reviewed and lists reviewed plans with repo
    p_part1 = _write_plan(plan_repo / "wip/p1/plan.md", with_marker=True)
    _record_plan_review_round(svc, plan_path=p_part1, base_repo_root=plan_repo, plan_part=1, converged=True)
    with pytest.raises(BrokerDBError) as ei_p1:
        svc.worktree_action(
            tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(p_part1)]
        )
    assert ei_p1.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert str(plan_repo.resolve()) in ei_p1.value.message
    assert "wip/p1/plan.md" in ei_p1.value.message

    # 3. Part 2 reviewed but NOT converged -> rejected
    p_unconv = _write_plan(plan_repo / "wip/unconv/plan.md", with_marker=True)
    _record_plan_review_round(svc, plan_path=p_unconv, base_repo_root=plan_repo, plan_part=2, converged=False)
    with pytest.raises(BrokerDBError) as ei_uc:
        svc.worktree_action(
            tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(p_unconv)]
        )
    assert ei_uc.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert "wip/unconv/plan.md" in ei_uc.value.message

    # 4. Missing marker (even if reviewed Part 2 converged on full file) -> rejected
    p_nomark = _write_plan(plan_repo / "wip/nomark/plan.md", with_marker=False)
    _record_plan_review_round(svc, plan_path=p_nomark, base_repo_root=plan_repo, plan_part=2, converged=True)
    with pytest.raises(BrokerDBError) as ei_nm:
        svc.worktree_action(
            tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(p_nomark)]
        )
    assert ei_nm.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert PLAN_BODY_END_MARKER in ei_nm.value.message or "marker" in ei_nm.value.message.lower()

    # 5. Body changed after Part 2 review -> rejected with fingerprint sources
    p_changed = _write_plan(plan_repo / "wip/changed/plan.md", body="# Original Body\n", with_marker=True)
    _record_plan_review_round(svc, plan_path=p_changed, base_repo_root=plan_repo, plan_part=2, converged=True)
    _write_plan(p_changed, body="# Edited Body After Review\n", with_marker=True)
    with pytest.raises(BrokerDBError) as ei_ch:
        svc.worktree_action(
            tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(p_changed)]
        )
    assert ei_ch.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert str(p_changed.resolve()) in ei_ch.value.message

    # 6. Multi-plan where one is valid and one fails -> rejected
    p_valid = _write_plan(plan_repo / "wip/valid/plan.md", body="# Valid Plan\n", with_marker=True)
    _record_plan_review_round(svc, plan_path=p_valid, base_repo_root=plan_repo, plan_part=2, converged=True)
    with pytest.raises(BrokerDBError) as ei_multi:
        svc.worktree_action(
            tid,
            "apply",
            expected_patch_sha256=sha,
            require_review_match=False,
            plan_paths=[str(p_valid), str(p_unconv)],
        )
    assert ei_multi.value.code == ErrorCode.PLAN_REVIEW_REQUIRED

    # Verify distinct reason_codes were logged
    rejs = svc.get_result(tid)["plan_apply_rejections"]
    codes = [r["reason_code"] for r in rejs]
    assert codes == [
        "invalid_plan_path",
        "part2_not_reviewed",
        "review_not_converged",
        "missing_body_marker",
        "body_changed_after_review",
        "review_not_converged",
    ]

    # 7. Append only after marker on valid plan -> STILL passes!
    _write_plan(p_valid, body="# Valid Plan\n", with_marker=True, tail="## 评审记录\n第 2 轮收敛。\n")
    res_ok = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(p_valid)]
    )
    assert res_ok["status"] == "applied"
    assert (repo / "src/app.py").read_text(encoding="utf-8") == "print('v2')\n"


def test_apply_worktree_submitted_plan_differs_from_main_checkout_reports_both_sources(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    plan_repo = _init_repo(tmp_path / "plan_repo")
    main_plan = _write_plan(plan_repo / "wip/wt/plan.md", body="# Main checkout version\n", with_marker=True)
    subprocess.run(["git", "add", "wip/wt/plan.md"], cwd=plan_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add plan"], cwd=plan_repo, check=True)

    wt_plan_repo = tmp_path / "plan_repo_wt"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "plan-branch", str(wt_plan_repo)], cwd=plan_repo, check=True)
    wt_plan = wt_plan_repo / "wip/wt/plan.md"
    _write_plan(wt_plan, body="# Worktree copy edited before review\n", with_marker=True)

    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)
    # Submit the linked-worktree copy for review (canonicalizes to plan_repo/wip/wt/plan.md)
    _record_plan_review_round(svc, plan_path=wt_plan, base_repo_root=wt_plan_repo, plan_part=2, converged=True)

    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    with pytest.raises(BrokerDBError) as ei:
        svc.worktree_action(
            tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(main_plan)]
        )
    assert ei.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    # Must explicitly tell where BOTH fingerprints came from (submitted worktree path vs main checkout path)
    assert str(wt_plan.resolve()) in ei.value.message
    assert str(main_plan.resolve()) in ei.value.message


def test_apply_dictionary_precedence_shared_fallback_and_both_unavailable(tmp_path: Path) -> None:
    shared_dict = tmp_path / "shared_rules" / "rule_dictionary.md"
    shared_dict.parent.mkdir(parents=True, exist_ok=True)
    shared_dict.write_text(_sample_rule_dict_text(code_exts=[".py"]), encoding="utf-8")

    # Case A: Target repo dictionary overrides shared dictionary (.custom treated as code ONLY in target repo)
    repo_custom = _init_repo(
        tmp_path / "repo_custom",
        with_dict=True,
        dict_text=_sample_rule_dict_text(code_exts=[".custom"], code_names=[], config_exts=[]),
    )
    svc_a, _, _ = _make_service(
        tmp_path / "svc_a",
        require_plan_review_on_apply=True,
        shared_rule_dictionary_path=str(shared_dict),
    )
    tid_a, sha_a, _ = _create_completed_write_task(svc_a, repo_custom, {"mod.custom": "x = 1\n"})
    with pytest.raises(BrokerDBError) as ei_a:
        svc_a.worktree_action(tid_a, "apply", expected_patch_sha256=sha_a, require_review_match=False)
    assert ei_a.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert "mod.custom" in ei_a.value.message

    # Case B: Target repo has NO dictionary -> falls back to shared_rule_dictionary_path with target repo as workspace_root
    repo_nodict = _init_repo(tmp_path / "repo_nodict", with_dict=False)
    svc_b, _, _ = _make_service(
        tmp_path / "svc_b",
        require_plan_review_on_apply=True,
        shared_rule_dictionary_path=str(shared_dict),
    )
    tid_b, sha_b, _ = _create_completed_write_task(svc_b, repo_nodict, {"src/app.py": "print('fallback')\n"})
    with pytest.raises(BrokerDBError) as ei_b:
        svc_b.worktree_action(tid_b, "apply", expected_patch_sha256=sha_b, require_review_match=False)
    assert ei_b.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert "src/app.py" in ei_b.value.message

    # Case C: Both unavailable (no target dict, shared_rule_dictionary_path unset) -> rejected with dictionary_unavailable
    svc_c, _, _ = _make_service(tmp_path / "svc_c", require_plan_review_on_apply=True, shared_rule_dictionary_path=None)
    tid_c, sha_c, _ = _create_completed_write_task(svc_c, repo_nodict, {"docs/readme.md": "hello\n"})
    with pytest.raises(BrokerDBError) as ei_c:
        svc_c.worktree_action(tid_c, "apply", expected_patch_sha256=sha_c, require_review_match=False)
    assert ei_c.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert "plan-gate enable --shared-dict" in ei_c.value.message
    rejs_c = svc_c.get_result(tid_c)["plan_apply_rejections"]
    assert len(rejs_c) == 1 and rejs_c[0]["reason_code"] == "dictionary_unavailable"

    # Case D: Target repo dictionary malformed AND shared dictionary unreadable -> rejected
    repo_bad = _init_repo(tmp_path / "repo_bad", with_dict=True, dict_text=_sample_rule_dict_text(malformed=True))
    svc_d, _, _ = _make_service(
        tmp_path / "svc_d",
        require_plan_review_on_apply=True,
        shared_rule_dictionary_path=str(tmp_path / "missing_dict.md"),
    )
    tid_d, sha_d, _ = _create_completed_write_task(svc_d, repo_bad, {"src/app.py": "print('x')\n"})
    with pytest.raises(BrokerDBError) as ei_d:
        svc_d.worktree_action(tid_d, "apply", expected_patch_sha256=sha_d, require_review_match=False)
    assert ei_d.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert "missing_dict.md" in ei_d.value.message


def test_apply_draft_dir_code_vs_config_and_code_deletion(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)

    # 1. Config inside draft dir (wip/draft.yaml) -> NOT code -> passes directly
    tid_dcfg, sha_dcfg, _ = _create_completed_write_task(svc, repo, {"wip/draft.yaml": "a: 1\n"})
    assert svc.worktree_action(tid_dcfg, "apply", expected_patch_sha256=sha_dcfg, require_review_match=False)["status"] == "applied"
    subprocess.run(["git", "add", "wip/draft.yaml"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "commit draft cfg"], cwd=repo, check=True)

    # 2. Code inside draft dir (wip/helper.py) -> IS code -> rejected without plan
    tid_dcode, sha_dcode, _ = _create_completed_write_task(svc, repo, {"wip/helper.py": "x = 1\n"})
    with pytest.raises(BrokerDBError) as ei_dc:
        svc.worktree_action(tid_dcode, "apply", expected_patch_sha256=sha_dcode, require_review_match=False)
    assert ei_dc.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert "wip/helper.py" in ei_dc.value.message

    # 3. Non-draft config (settings.yaml) -> IS code -> rejected without plan
    tid_cfg, sha_cfg, _ = _create_completed_write_task(svc, repo, {"settings.yaml": "x: 1\n"})
    with pytest.raises(BrokerDBError) as ei_cfg:
        svc.worktree_action(tid_cfg, "apply", expected_patch_sha256=sha_cfg, require_review_match=False)
    assert ei_cfg.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert "settings.yaml" in ei_cfg.value.message

    # 4. Deleting a code file (src/app.py) -> IS code -> rejected without plan
    tid_del, sha_del, _ = _create_completed_write_task(svc, repo, {"src/app.py": None})
    with pytest.raises(BrokerDBError) as ei_del:
        svc.worktree_action(tid_del, "apply", expected_patch_sha256=sha_del, require_review_match=False)
    assert ei_del.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert "src/app.py" in ei_del.value.message


def test_code_review_gate_and_plan_review_gate_are_independent(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    plan_repo = _init_repo(tmp_path / "plan_repo")
    plan = _write_plan(plan_repo / "wip/ind/plan.md", with_marker=True)
    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)
    _record_plan_review_round(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2, converged=True)

    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    # Create a pending code_review for tid -> require_review_match=True must block even with valid plan!
    rev_id, _ = svc.db.create_task(
        role="code_review",
        mode="read_only",
        prompt="review code",
        repo_root=str(repo),
        workdir=str(repo),
        target_branch="main",
        base_oid=_git_head(repo),
        source_task_id=tid,
        source_turn_id=1,
        source_patch_sha256=sha,
    )
    with pytest.raises(BrokerDBError) as ei_rev:
        svc.worktree_action(
            tid, "apply", expected_patch_sha256=sha, require_review_match=True, plan_paths=[str(plan)]
        )
    assert ei_rev.value.code == ErrorCode.REVIEW_NOT_APPROVED
    # Code review rejection must NOT write a plan_apply_rejections row
    assert "plan_apply_rejections" not in svc.get_result(tid)

    # Approve the code_review -> without plan_paths, plan gate STILL blocks!
    cfg = svc.db.get_published_config()
    assert cfg is not None
    c = svc.db.claim_attempt(cfg, rev_id, 1, 300, "c0")
    assert c.claimed and c.attempt_id
    svc.db.cas_start_running(c.attempt_id, 301, "cw0", 900)
    svc.db.cas_complete_attempt(
        c.attempt_id,
        status=AttemptStatus.COMPLETED,
        summary={"v": "ok"},
        session_id="cs1",
        review_verdict=ReviewVerdict.APPROVED,
    )
    with pytest.raises(BrokerDBError) as ei_plan:
        svc.worktree_action(tid, "apply", expected_patch_sha256=sha, require_review_match=True)
    assert ei_plan.value.code == ErrorCode.PLAN_REVIEW_REQUIRED

    # Both approved -> succeeds!
    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=True, plan_paths=[str(plan)]
    )
    assert res["status"] == "applied"


def test_mcp_and_cli_apply_plumbing_and_mutual_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    plan_repo = _init_repo(tmp_path / "plan_repo")
    p1 = _write_plan(plan_repo / "wip/m1/plan.md", with_marker=True)
    p2 = _write_plan(plan_repo / "wip/m2/plan.md", with_marker=True)
    svc, cfg_path, state_dir = _make_service(tmp_path, require_plan_review_on_apply=True)
    _record_plan_review_round(svc, plan_path=p1, base_repo_root=plan_repo, plan_part=2, converged=True)
    _record_plan_review_round(svc, plan_path=p2, base_repo_root=plan_repo, plan_part=2, converged=True)

    # MCP worktree_action: mutually exclusive plan_paths + apply_category rejected
    tid1, sha1, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('mcp')\n"})
    mcp = create_mcp_server(svc)
    err_both = _call_mcp_tool(
        mcp,
        "worktree_action",
        {
            "task_id": tid1,
            "action": "apply",
            "expected_patch_sha256": sha1,
            "plan_paths": [str(p1)],
            "apply_category": "mechanical_batch",
        },
    )
    assert err_both["error_code"] == ErrorCode.PLAN_REVIEW_REQUIRED.value
    rejs_both = svc.db.list_plan_apply_rejections(tid1, 1)
    assert len(rejs_both) == 1
    assert rejs_both[0]["reason_code"] == "malformed_plan_declaration"

    ok_mcp = _call_mcp_tool(
        mcp,
        "worktree_action",
        {
            "task_id": tid1,
            "action": "apply",
            "expected_patch_sha256": sha1,
            "plan_paths": [str(p1), str(p2)],
        },
    )
    assert ok_mcp["status"] == "applied"
    subprocess.run(["git", "add", "src/app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "mcp apply"], cwd=repo, check=True)

    # CLI apply with repeatable --plan-path and --apply-category mechanical_batch
    tid2, sha2, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('cli')\n"})
    monkeypatch.setenv("AGENT_BROKER_CONFIG", str(cfg_path))
    monkeypatch.setenv("AGENT_BROKER_STATE_DIR", str(state_dir))
    rc = cli_mod.main(
        ["apply", tid2, "--expected-patch-sha256", sha2, "--no-review-check", "--plan-path", str(p1), "--plan-path", str(p2)]
    )
    assert rc == 0
    out_cli = json.loads(capsys.readouterr().out)
    assert out_cli["status"] == "applied"
    subprocess.run(["git", "add", "src/app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "cli apply"], cwd=repo, check=True)

    tid3, sha3, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('mech')\n"})
    rc3 = cli_mod.main(["apply", tid3, "--no-review-check", "--apply-category", "mechanical_batch"])
    assert rc3 == 0
    out_mech = json.loads(capsys.readouterr().out)
    assert out_mech["status"] == "applied"
    assert svc.get_result(tid3)["apply_exemption"]["apply_category"] == "mechanical_batch"


# ---------------------------------------------------------------------------
# 2. Real Git fixture tests: cross-repo supplemental review & same-repo transfer
# ---------------------------------------------------------------------------


def test_real_git_cross_repo_supplemental_review_allows_original_task_apply(tmp_path: Path) -> None:
    target_repo = _init_repo(tmp_path / "target_repo", with_dict=True)
    other_repo = _init_repo(tmp_path / "other_plans_repo")
    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)

    # Complete a small code task without any plan
    tid, sha, wt = _create_completed_write_task(svc, target_repo, {"src/app.py": "print('cross-repo-v2')\n"})
    head_before = _git_head(target_repo)

    # 1st apply rejected for missing plan
    with pytest.raises(BrokerDBError) as ei:
        svc.worktree_action(tid, "apply", expected_patch_sha256=sha, require_review_match=False)
    assert ei.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert wt.exists()

    # Write plan in ANOTHER repo and converge Part 2 review
    cross_plan = _write_plan(other_repo / "wip/cross/plan.md", body="# Cross-repo plan\n", with_marker=True)
    _record_plan_review_round(svc, plan_path=cross_plan, base_repo_root=other_repo, plan_part=2, converged=True)

    # Target repo HEAD and working tree were NEVER touched
    assert _git_head(target_repo) == head_before
    assert _git_status(target_repo) == ""

    # Original task re-applies with original patch_sha256 and cross-repo plan path -> succeeds!
    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(cross_plan)]
    )
    assert res["status"] == "applied"
    assert res["patch_sha256"] == sha
    assert (target_repo / "src/app.py").read_text(encoding="utf-8") == "print('cross-repo-v2')\n"
    assert not wt.exists()


class _PortingStubAdapter:
    """Fixture worker that reads files from an old worktree and writes ONLY into its own new worktree."""

    driver_id = "agy"
    declared_buckets = frozenset({"gemini", "3p"})

    def __init__(self, *, old_worktree: Path, files_to_port: list[str]) -> None:
        self.old_worktree = old_worktree
        self.files_to_port = files_to_port
        self.seen_prompts: list[str] = []
        self.seen_cwds: list[Path] = []

    def probe_quota(self, driver: Any, account: Any, timeout_s: float) -> ProbeResult:
        return ProbeResult(
            account_id=account.account_id,
            driver=self.driver_id,
            account_subject=f"{account.account_id}@example.com",
            cred_fingerprint=compute_cred_fingerprint([]),
            snapshots_by_bucket={
                "gemini": QuotaSnapshot(
                    "",
                    self.driver_id,
                    "gemini",
                    {"5h": WindowUsage("5h", 5.0), "7d": WindowUsage("7d", 5.0)},
                    True,
                    0,
                    time.time(),
                    time.time(),
                )
            },
        )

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
        self.seen_prompts.append(prompt)
        self.seen_cwds.append(workdir)
        pin_dir.mkdir(parents=True, exist_ok=True)
        # Build a shell script that copies files strictly from old_worktree into this new worktree (workdir).
        copy_cmds = []
        for rel in self.files_to_port:
            src = self.old_worktree / rel
            dst = workdir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            copy_cmds.append(f"cp {json.dumps(str(src))} {json.dumps(str(dst))}")
        script = " && ".join(copy_cmds + ["printf 'ported ok\\n'"])
        return LaunchPlan(
            cmd=["/bin/sh", "-c", script],
            cwd=str(workdir),
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
            },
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
        return ParsedTurnResult(
            ok=exit_code == 0,
            summary_text="Ported files from old worktree cleanly.",
            session_id="sess-port-1",
            resolved_model=expected_model,
            final_reply_text="Ported files from old worktree cleanly.",
        )


def test_real_git_same_repo_plan_hits_baseline_checks_then_new_implement_task_ports_and_applies(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)

    # 1. Complete original code task t1 without plan -> rejected by plan gate
    tid1, sha1, wt1 = _create_completed_write_task(svc, repo, {"src/app.py": "print('ported-v2')\n"})
    with pytest.raises(BrokerDBError) as ei0:
        svc.worktree_action(tid1, "apply", expected_patch_sha256=sha1, require_review_match=False)
    assert ei0.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert wt1.exists()
    rej_count_after_plan_gate = len(svc.get_result(tid1)["plan_apply_rejections"])
    assert rej_count_after_plan_gate == 1

    # 2. Write same-repo plan and converge Part 2 review (uncommitted)
    same_plan = _write_plan(repo / "wip/same/plan.md", body="# Same-repo plan\n", with_marker=True)
    _record_plan_review_round(svc, plan_path=same_plan, base_repo_root=repo, plan_part=2, converged=True)

    # 3. Uncommitted plan makes target working tree dirty -> hits existing dirty-tree check BEFORE plan check!
    with pytest.raises(BrokerDBError) as ei_dirty:
        svc.worktree_action(
            tid1, "apply", expected_patch_sha256=sha1, require_review_match=False, plan_paths=["wip/same/plan.md"]
        )
    assert ei_dirty.value.code == ErrorCode.CONFLICT_MANUAL
    assert "not clean" in ei_dirty.value.message.lower()
    assert wt1.exists()
    # Must NOT add a plan_apply_rejections row because existing baseline check fired first
    assert len(svc.get_result(tid1)["plan_apply_rejections"]) == rej_count_after_plan_gate

    # 4. Commit the plan in repo -> HEAD moves -> hits existing baseline-moved check BEFORE plan check!
    subprocess.run(["git", "add", "wip/same/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add same-repo plan"], cwd=repo, check=True)
    with pytest.raises(BrokerDBError) as ei_head:
        svc.worktree_action(
            tid1, "apply", expected_patch_sha256=sha1, require_review_match=False, plan_paths=["wip/same/plan.md"]
        )
    assert ei_head.value.code == ErrorCode.CONFLICT_MANUAL
    assert "baseline moved" in ei_head.value.message.lower()
    # Original worktree and artifact still preserved!
    assert wt1.exists()
    _, t1_turn = svc.db.get_task_and_turn(tid1)
    assert (Path(t1_turn["artifact_dir"]) / "patch.diff").is_file()

    # 5. From the new clean baseline, create a NEW implement task t2 via BrokerService.create_task
    port_adapter = _PortingStubAdapter(old_worktree=wt1, files_to_port=["src/app.py"])
    svc.registry._adapters["agy"] = port_adapter
    brief = (
        f"按已收敛计划 `wip/same/plan.md` 搬运旧任务 `{tid1}` 的改动。\n"
        f"旧隔离工作区绝对路径：`{wt1.resolve()}`\n"
        f"搬运文件范围：`src/app.py`"
    )
    created2 = svc.create_task(role="implement", prompt=brief, workdir=str(repo))
    tid2 = created2["task_id"]
    assert created2["base_oid"] == _git_head(repo)
    run_res2 = svc.run_turn(tid2, 1, worker="neo_acc01")
    assert run_res2["status"] == "completed"
    res2_info = svc.get_result(tid2, 1)
    sha2 = res2_info["patch_sha256"]
    assert sha2 is not None
    diff2 = svc.worktree_action(tid2, "diff")
    assert "ported-v2" in diff2["diff"]
    # Fixture worker only wrote inside its own new worktree, NOT repo directly
    assert len(port_adapter.seen_cwds) == 1
    assert port_adapter.seen_cwds[0].resolve() != repo.resolve()
    assert port_adapter.seen_cwds[0].resolve() != wt1.resolve()
    assert (repo / "src/app.py").read_text(encoding="utf-8") == "print('v1')\n"

    # 6. Apply t2 with plan path -> succeeds! Verify final file and new patch SHA!
    res2 = svc.worktree_action(
        tid2, "apply", expected_patch_sha256=sha2, require_review_match=False, plan_paths=["wip/same/plan.md"]
    )
    assert res2["status"] == "applied"
    assert res2["patch_sha256"] == sha2
    assert (repo / "src/app.py").read_text(encoding="utf-8") == "print('ported-v2')\n"


# ---------------------------------------------------------------------------
# 3. Recording, plan-body-edit attribution, exemptions, recovery, switch-off, display
# ---------------------------------------------------------------------------


def test_mixed_apply_modifying_plan_body_is_blamed_on_next_code_apply(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    plan = _write_plan(repo / "wip/mix/plan.md", body="# Plan V1\n", with_marker=True)
    subprocess.run(["git", "add", "wip/mix/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add plan"], cwd=repo, check=True)

    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)
    _record_plan_review_round(svc, plan_path="wip/mix/plan.md", base_repo_root=repo, plan_part=2, converged=True)

    # First apply modifies BOTH src/app.py AND wip/mix/plan.md body
    edited_plan = f"# Plan V2 modified in mixed apply\n{PLAN_BODY_END_MARKER}\n## 评审记录\n"
    tid1, sha1, _ = _create_completed_write_task(
        svc, repo, {"src/app.py": "print('mix1')\n", "wip/mix/plan.md": edited_plan}
    )
    res1 = svc.worktree_action(
        tid1, "apply", expected_patch_sha256=sha1, require_review_match=False, plan_paths=["wip/mix/plan.md"]
    )
    assert res1["status"] == "applied"
    j1 = res1["journal_id"]

    # Commit so next task can start from a clean baseline
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "commit mixed apply"], cwd=repo, check=True)

    # Second code task applying with the same plan MUST be rejected and point to tid1 / j1!
    tid2, sha2, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('mix2')\n"})
    with pytest.raises(BrokerDBError) as ei:
        svc.worktree_action(
            tid2, "apply", expected_patch_sha256=sha2, require_review_match=False, plan_paths=["wip/mix/plan.md"]
        )
    assert ei.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert tid1 in ei.value.message or j1 in ei.value.message
    rejs = svc.get_result(tid2)["plan_apply_rejections"]
    assert rejs[-1]["reason_code"] == "body_changed_by_apply"


def test_doc_only_apply_modifying_reviewed_plan_body_is_blamed_without_plan_arg(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    _write_plan(repo / "wip/docedit/plan.md", body="# Doc Plan V1\n", with_marker=True)
    subprocess.run(["git", "add", "wip/docedit/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add plan"], cwd=repo, check=True)

    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)
    _record_plan_review_round(svc, plan_path="wip/docedit/plan.md", base_repo_root=repo, plan_part=2, converged=True)

    # Pure doc task edits plan body WITHOUT passing plan_paths -> applies directly
    new_plan_text = f"# Doc Plan V2 changed body\n{PLAN_BODY_END_MARKER}\n## 评审记录\n"
    tid_doc, sha_doc, _ = _create_completed_write_task(svc, repo, {"wip/docedit/plan.md": new_plan_text})
    res_doc = svc.worktree_action(tid_doc, "apply", expected_patch_sha256=sha_doc, require_review_match=False)
    assert res_doc["status"] == "applied"
    j_doc = res_doc["journal_id"]

    # Clean baseline for next code task
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "commit doc edit"], cwd=repo, check=True)

    # Next code task applying with that plan -> rejected, naming tid_doc / j_doc!
    tid_code, sha_code, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('after-doc')\n"})
    with pytest.raises(BrokerDBError) as ei:
        svc.worktree_action(
            tid_code, "apply", expected_patch_sha256=sha_code, require_review_match=False, plan_paths=["wip/docedit/plan.md"]
        )
    assert ei.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert tid_doc in ei.value.message or j_doc in ei.value.message
    assert svc.get_result(tid_code)["plan_apply_rejections"][-1]["reason_code"] == "body_changed_by_apply"

    # If the plan is edited AGAIN manually so current body != recorded after_body_sha256,
    # the earlier journal must NOT be falsely blamed!
    _write_plan(repo / "wip/docedit/plan.md", body="# Doc Plan V3 manual edit\n", with_marker=True)
    subprocess.run(["git", "add", "wip/docedit/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "manual plan edit"], cwd=repo, check=True)
    tid_code2, sha_code2, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('after-manual')\n"})
    with pytest.raises(BrokerDBError) as ei2:
        svc.worktree_action(
            tid_code2, "apply", expected_patch_sha256=sha_code2, require_review_match=False, plan_paths=["wip/docedit/plan.md"]
        )
    assert ei2.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert tid_doc not in ei2.value.message and j_doc not in ei2.value.message
    assert svc.get_result(tid_code2)["plan_apply_rejections"][-1]["reason_code"] == "body_changed_after_review"


def test_doc_only_apply_editing_only_post_marker_keeps_plan_valid(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    _write_plan(repo / "wip/tail/plan.md", body="# Stable Body\n", with_marker=True, tail="## 评审记录\nR1\n")
    subprocess.run(["git", "add", "wip/tail/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add plan"], cwd=repo, check=True)

    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)
    _record_plan_review_round(svc, plan_path="wip/tail/plan.md", base_repo_root=repo, plan_part=2, converged=True)

    # Pure doc task updates ONLY post-marker review log
    updated_tail = f"# Stable Body\n{PLAN_BODY_END_MARKER}\n## 评审记录\nR1\nR2 converged.\n"
    tid_doc, sha_doc, _ = _create_completed_write_task(svc, repo, {"wip/tail/plan.md": updated_tail})
    res_doc = svc.worktree_action(tid_doc, "apply", expected_patch_sha256=sha_doc, require_review_match=False)
    assert res_doc["status"] == "applied"
    with svc.db.readonly() as conn:
        jrow = conn.execute("SELECT plan_body_edits_json FROM apply_journals WHERE journal_id=?", (res_doc["journal_id"],)).fetchone()
    assert jrow["plan_body_edits_json"] is None

    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "commit tail"], cwd=repo, check=True)

    tid_code, sha_code, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('ok')\n"})
    res_code = svc.worktree_action(
        tid_code, "apply", expected_patch_sha256=sha_code, require_review_match=False, plan_paths=["wip/tail/plan.md"]
    )
    assert res_code["status"] == "applied"


def test_mechanical_batch_exemption_crash_recovery_counts_once_and_switch_off_uses_old_path(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)

    # 1. Without category -> rejected
    tid1, sha1, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('mech')\n"})
    with pytest.raises(BrokerDBError) as ei:
        svc.worktree_action(tid1, "apply", expected_patch_sha256=sha1, require_review_match=False)
    assert ei.value.code == ErrorCode.PLAN_REVIEW_REQUIRED

    # 2. Invalid category on code apply -> PLAN_REVIEW_REQUIRED + rejection logged
    with pytest.raises(BrokerDBError) as ei_cat:
        svc.worktree_action(
            tid1, "apply", expected_patch_sha256=sha1, require_review_match=False, apply_category="urgent_hotfix"
        )
    assert ei_cat.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    rejs_cat = svc.db.list_plan_apply_rejections(tid1, 1)
    assert rejs_cat[-1]["reason_code"] == "malformed_plan_declaration"

    # 3. mechanical_batch with simulated crash after write -> recovery reuses SAME journal, never duplicates!
    def _boom() -> None:
        raise RuntimeError("CRASH_AFTER_WRITE")

    with pytest.raises(RuntimeError, match="CRASH_AFTER_WRITE"):
        apply_task(
            svc.db,
            svc.state_dir,
            tid1,
            expected_patch_sha256=sha1,
            require_review_match=False,
            require_plan_review=True,
            apply_category="mechanical_batch",
            crash_after_write_hook=_boom,
        )

    rec = apply_task(
        svc.db,
        svc.state_dir,
        tid1,
        expected_patch_sha256=sha1,
        require_review_match=False,
        require_plan_review=True,
        apply_category="mechanical_batch",
    )
    assert rec["status"] == "applied"
    assert rec["recovered"] == "post_image_reconciled"

    # Idempotent retry does not duplicate journal either
    idem = svc.worktree_action(tid1, "apply", expected_patch_sha256=sha1, require_review_match=False)
    assert idem["idempotent"] is True

    with svc.db.readonly() as conn:
        jrows = conn.execute("SELECT * FROM apply_journals WHERE task_id=?", (tid1,)).fetchall()
    assert len(jrows) == 1
    assert jrows[0]["apply_category"] == "mechanical_batch"
    assert svc.get_result(tid1)["apply_exemption"]["apply_category"] == "mechanical_batch"

    # 4. Switch OFF -> old path works even with no dictionary and no plan_paths!
    repo_off = _init_repo(tmp_path / "repo_off", with_dict=False)
    svc_off, _, _ = _make_service(tmp_path / "svc_off", require_plan_review_on_apply=False)
    tid_off, sha_off, _ = _create_completed_write_task(svc_off, repo_off, {"src/app.py": "print('off')\n"})
    res_off = svc_off.worktree_action(tid_off, "apply", expected_patch_sha256=sha_off, require_review_match=False)
    assert res_off["status"] == "applied"


def test_get_result_and_dashboard_show_four_single_lane_reasons_and_mechanical_batch_once(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)
    plan = _write_plan(repo / "wip/disp/plan.md", body="# Display Plan\n", with_marker=True)
    subprocess.run(["git", "add", "wip/disp/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add display plan"], cwd=repo, check=True)

    now = time.time()
    four_reasons = (
        SINGLE_LANE_POOL_DEGRADED,
        SINGLE_LANE_STICKY_RESUME,
        SINGLE_LANE_EXPLICIT_WORKER,
        SINGLE_LANE_CONFIG_SINGLE,
    )
    created_reviews: list[tuple[str, str]] = []
    for idx, reason in enumerate(four_reasons):
        rtid, _ = _record_plan_review_round(
            svc,
            plan_path="wip/disp/plan.md",
            base_repo_root=repo,
            plan_part=2,
            converged=True,
            review_mode="single",
            single_lane_reason=reason,
            now=now - 100 + idx,
        )
        created_reviews.append((rtid, reason))
        # Assert get_result shows exact single_lane_reason
        gr = svc.get_result(rtid, 1)
        assert gr["plan_review"]["review_mode"] == "single"
        assert gr["plan_review"]["single_lane_reason"] == reason
        assert gr["plan_review"]["converged"] is True

    # Also add 1 dual review round (must NOT be counted as single-lane)
    _record_plan_review_round(
        svc,
        plan_path="wip/disp/plan.md",
        base_repo_root=repo,
        plan_part=2,
        converged=True,
        review_mode="dual",
        single_lane_reason=None,
        now=now - 50,
    )

    # Also add 1 mechanical_batch apply
    tid_m, sha_m, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('mech-disp')\n"})
    res_m = svc.worktree_action(
        tid_m, "apply", expected_patch_sha256=sha_m, require_review_match=False, apply_category="mechanical_batch"
    )
    assert res_m["status"] == "applied"

    rep = build_report(
        svc.state_dir / "state.db",
        window="7d",
        tier_schedule_path=tmp_path / "none.yaml",
    )
    pg = rep["plan_gates"]
    assert pg["plan_reviews_available"] is True
    assert pg["apply_exemptions_available"] is True
    assert pg["plan_reviews"]["total_rounds"] == 5
    assert pg["plan_reviews"]["dual_rounds"] == 1
    assert pg["plan_reviews"]["single_lane_rounds"] == 4
    for reason in four_reasons:
        assert pg["plan_reviews"]["single_lane_by_reason"][reason] == 1
    assert len(pg["plan_reviews"]["single_lane_rows"]) == 4

    assert pg["mechanical_batch_applies"]["total"] == 1
    assert len(pg["mechanical_batch_applies"]["rows"]) == 1
    assert pg["mechanical_batch_applies"]["rows"][0]["task_id"] == tid_m
    assert pg["mechanical_batch_applies"]["rows"][0]["apply_category"] == "mechanical_batch"

    # JSON, Terminal, and Offline HTML all show all 4 reasons + mechanical_batch!
    json_text = report_to_json(rep)
    term_text = render_terminal(rep)
    html_text = render_html(rep)

    assert not FORBIDDEN_HTML_URL_RE.search(html_text)
    for reason in four_reasons:
        assert reason in json_text
        assert reason in term_text
        assert reason in html_text
    for out in (json_text, term_text, html_text):
        assert "mechanical_batch" in out
        assert tid_m in out


def test_dashboard_legacy_db_without_plan_tables_stays_readonly(tmp_path: Path) -> None:
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy_db)
    conn.executescript(
        """
        CREATE TABLE tasks (task_id TEXT PRIMARY KEY, role TEXT, created_at REAL);
        CREATE TABLE turns (task_id TEXT, turn_id INTEGER, status TEXT, created_at REAL, ended_at REAL);
        CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, task_id TEXT, turn_id INTEGER, status TEXT,
                               worker_id TEXT, model_id TEXT, started_at REAL, ended_at REAL);
        CREATE TABLE apply_journals (
            journal_id TEXT PRIMARY KEY, task_id TEXT, turn_id INTEGER, repo_root TEXT,
            status TEXT, created_at REAL, updated_at REAL
        );
        INSERT INTO tasks VALUES ('t-old', 'implement', 1796169600.0);
        INSERT INTO turns VALUES ('t-old', 1, 'completed', 1796169600.0, 1796169660.0);
        INSERT INTO attempts VALUES ('a-old', 't-old', 1, 'completed', 'w1', 'm1', 1796169600.0, 1796169660.0);
        INSERT INTO apply_journals VALUES ('j-old', 't-old', 1, '/repo', 'applied', 1796169660.0, 1796169660.0);
        """
    )
    conn.commit()
    conn.close()

    sha_before = _sha256_file(legacy_db)
    rep = build_report(legacy_db, window="all", tier_schedule_path=tmp_path / "none.yaml")
    assert _sha256_file(legacy_db) == sha_before
    assert not (tmp_path / "legacy.db-wal").exists()
    assert rep["plan_gates"]["plan_reviews_available"] is False
    assert rep["plan_gates"]["apply_exemptions_available"] is False
    assert rep["plan_gates"]["plan_reviews"]["single_lane_rounds"] == 0
    assert rep["plan_gates"]["mechanical_batch_applies"]["total"] == 0

    term = render_terminal(rep)
    page = render_html(rep)
    assert not FORBIDDEN_HTML_URL_RE.search(page)
    assert [s["question"] for s in rep["sections"]] == [1, 2, 3, 4, 5, 6, 7]
    assert "Q1" in term


# ---------------------------------------------------------------------------
# T13: New apply process 3-source declarations, ordering, and hook-check sync
# ---------------------------------------------------------------------------


def test_new_apply_three_sources_priority_and_malformed_declaration_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    plan_repo = _init_repo(tmp_path / "plan_repo")
    p1 = _write_plan(plan_repo / "wip/t13_p1/plan.md", body="# P1\nBody 1.\n", with_marker=True)
    p2 = _write_plan(plan_repo / "wip/t13_p2/plan.md", body="# P2\nBody 2.\n", with_marker=True)
    p_unrev = _write_plan(plan_repo / "wip/t13_unrev/plan.md", body="# Unrev\nBody.\n", with_marker=True)
    svc, cfg_path, state_dir = _make_service(tmp_path, require_plan_review_on_apply=True)
    _record_plan_review_round(svc, plan_path=p1, base_repo_root=plan_repo, plan_part=2, converged=True)
    _record_plan_review_round(svc, plan_path=p2, base_repo_root=plan_repo, plan_part=2, converged=True)

    # 1. Source 3 (prompt fixed line) allows apply even with free-text note
    tid_p, sha_p, _ = _create_completed_write_task(
        svc,
        repo,
        {"src/app.py": "print('prompt-decl')\n"},
        prompt=f"请按计划实现。\n计划路径：{p1}\n",
    )
    res_p = svc.worktree_action(
        tid_p, "apply", expected_patch_sha256=sha_p, require_review_match=False, note="looks good"
    )
    assert res_p["status"] == "applied"
    subprocess.run(["git", "add", "src/app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "apply prompt decl"], cwd=repo, check=True)

    # 2. Priority: malformed note MUST reject and NOT fall back to valid prompt fixed line
    tid_mn, sha_mn, _ = _create_completed_write_task(
        svc,
        repo,
        {"src/app.py": "print('note-prio')\n"},
        prompt=f"实现。\n计划路径：{p1}\n",
    )
    with pytest.raises(BrokerDBError) as ei_mn:
        svc.worktree_action(
            tid_mn,
            "apply",
            expected_patch_sha256=sha_mn,
            require_review_match=False,
            note=f"plan={p1} plan=",
        )
    assert ei_mn.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    rejs_mn = svc.db.list_plan_apply_rejections(tid_mn, 1)
    assert len(rejs_mn) == 1
    assert rejs_mn[0]["reason_code"] == "malformed_plan_declaration"

    # Multi-plan: one converged + one unreviewed/invalid rejects whole apply (never skips)
    with pytest.raises(BrokerDBError) as ei_mp:
        svc.worktree_action(
            tid_mn,
            "apply",
            expected_patch_sha256=sha_mn,
            require_review_match=False,
            note=f"plan={p1} plan={p_unrev}",
        )
    assert ei_mp.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    rejs_mp = svc.db.list_plan_apply_rejections(tid_mn, 1)
    assert rejs_mp[-1]["reason_code"] == "part2_not_reviewed"

    # Priority: malformed formal MUST reject and NOT fall back to valid note or prompt
    with pytest.raises(BrokerDBError) as ei_mf:
        svc.worktree_action(
            tid_mn,
            "apply",
            expected_patch_sha256=sha_mn,
            require_review_match=False,
            plan_paths=[str(p1)],
            apply_category="mechanical_batch",
            note=f"plan={p1}",
        )
    assert ei_mf.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    rejs_mf = svc.db.list_plan_apply_rejections(tid_mn, 1)
    assert rejs_mf[-1]["reason_code"] == "malformed_plan_declaration"

    # Valid note overrides prompt (and CLI --note passes through)
    monkeypatch.setenv("AGENT_BROKER_CONFIG", str(cfg_path))
    monkeypatch.setenv("AGENT_BROKER_STATE_DIR", str(state_dir))
    rc_note = cli_mod.main(
        ["apply", tid_mn, "--expected-patch-sha256", sha_mn, "--no-review-check", "--note", f"plan={p2}"]
    )
    assert rc_note == 0
    out_note = json.loads(capsys.readouterr().out)
    assert out_note["status"] == "applied"
    with svc.db.readonly() as conn:
        j_mn = conn.execute("SELECT plan_paths_json FROM apply_journals WHERE task_id=?", (tid_mn,)).fetchone()
    assert j_mn is not None and "t13_p2" in str(j_mn["plan_paths_json"])
    subprocess.run(["git", "add", "src/app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "apply cli note plan"], cwd=repo, check=True)

    # 3. CLI --note "category=mechanical_batch" records mechanical_batch on apply_journals
    tid_mc, sha_mc, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('cli-note-mech')\n"})
    rc_mc = cli_mod.main(
        [
            "apply",
            tid_mc,
            "--expected-patch-sha256",
            sha_mc,
            "--no-review-check",
            "--note",
            "category=mechanical_batch",
        ]
    )
    assert rc_mc == 0
    assert json.loads(capsys.readouterr().out)["status"] == "applied"
    assert svc.get_result(tid_mc, 1)["apply_exemption"]["apply_category"] == "mechanical_batch"
    subprocess.run(["git", "add", "src/app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "apply cli note mech"], cwd=repo, check=True)

    # 4. Multi-turn implement task: turn 2 malformed prompt rejects without falling back to turn 1
    tid_mt, _, wt_mt = _create_completed_write_task(
        svc,
        repo,
        {"src/app.py": "print('mt-t1')\n"},
        prompt=f"第 1 轮。\n计划路径：{p1}\n",
    )
    turn2 = svc.db.reply_task(tid_mt, 1, "第 2 轮改写声明。\n计划路径：\n")
    (wt_mt / "src/app.py").write_text("print('mt-t2')\n", encoding="utf-8")
    base_mt = inspect_repo_baseline(repo, require_clean=True)
    art2 = capture_immutable_artifact(wt_mt, base_mt.base_oid, svc.state_dir / "artifacts" / f"{tid_mt}_t2")
    cfg = svc.db.get_published_config()
    assert cfg is not None
    claim2 = svc.db.claim_attempt(cfg, tid_mt, turn2, 102, "s2")
    assert claim2.claimed and claim2.attempt_id
    svc.db.cas_start_running(claim2.attempt_id, 103, "w2", 900)
    svc.db.cas_complete_attempt(
        claim2.attempt_id,
        status=AttemptStatus.COMPLETED,
        summary={"ok": True},
        session_id=f"sess-{tid_mt}",
        patch_sha256=art2.patch_sha256,
        artifact_dir=str(art2.artifact_dir),
        worktree_path=str(wt_mt),
    )
    with pytest.raises(BrokerDBError) as ei_mt:
        svc.worktree_action(tid_mt, "apply", expected_patch_sha256=art2.patch_sha256, require_review_match=False)
    assert ei_mt.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    rejs_mt = svc.db.list_plan_apply_rejections(tid_mt, turn2)
    assert len(rejs_mt) == 1
    assert rejs_mt[0]["reason_code"] == "malformed_plan_declaration"


def test_apply_declaration_validation_runs_after_prechecks_and_docs_only_bypass(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)

    # 1. Docs-only with malformed formal, malformed note, or malformed prompt -> ALL allowed, 0 rejections
    tid_doc1, sha_doc1, _ = _create_completed_write_task(
        svc,
        repo,
        {"README.md": "doc update 1\n"},
        prompt="更新文档。\n计划路径：\n",
    )
    res_doc1 = svc.worktree_action(
        tid_doc1,
        "apply",
        expected_patch_sha256=sha_doc1,
        require_review_match=False,
        plan_paths=["wip/fake.md"],
        apply_category="bogus_cat",
        note="plan=",
    )
    assert res_doc1["status"] == "applied"
    assert svc.db.list_plan_apply_rejections(tid_doc1, 1) == []
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "doc1"], cwd=repo, check=True)

    # 2. Preconditions MUST NOT be masked by malformed declarations (0 plan_apply_rejections)
    tid_code, sha_code, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('precheck')\n"})

    # 2a. Dirty working tree -> CONFLICT_MANUAL (not PLAN_REVIEW_REQUIRED / CONFIG_ERROR)
    (repo / "scratch.txt").write_text("dirty\n", encoding="utf-8")
    try:
        with pytest.raises(BrokerDBError) as ei_dirty:
            svc.worktree_action(
                tid_code,
                "apply",
                expected_patch_sha256=sha_code,
                require_review_match=False,
                apply_category="not_valid",
            )
        assert ei_dirty.value.code == ErrorCode.CONFLICT_MANUAL
    finally:
        (repo / "scratch.txt").unlink()
    assert svc.db.list_plan_apply_rejections(tid_code, 1) == []

    # 2b. Patch mismatch -> PATCH_MISMATCH
    with pytest.raises(BrokerDBError) as ei_sha:
        svc.worktree_action(
            tid_code,
            "apply",
            expected_patch_sha256="0" * 64,
            require_review_match=False,
            plan_paths=["wip/p.md"],
            apply_category="mechanical_batch",
        )
    assert ei_sha.value.code == ErrorCode.PATCH_MISMATCH
    assert svc.db.list_plan_apply_rejections(tid_code, 1) == []

    # 2c. Code review required & unapproved -> REVIEW_NOT_APPROVED
    base = inspect_repo_baseline(repo, require_clean=True)
    rtid, _ = svc.db.create_task(
        role="code_review",
        mode="read_only",
        prompt="review code",
        repo_root=str(base.repo_root),
        workdir=str(repo),
        target_branch=base.target_branch,
        base_oid=base.base_oid,
        source_task_id=tid_code,
        source_turn_id=1,
        source_patch_sha256=sha_code,
    )
    cfg_rev = svc.db.get_published_config()
    assert cfg_rev is not None
    c_rev = svc.db.claim_attempt(cfg_rev, rtid, 1, 300, "cr0")
    assert c_rev.claimed and c_rev.attempt_id
    svc.db.cas_start_running(c_rev.attempt_id, 301, "crw0", 900)
    svc.db.cas_complete_attempt(
        c_rev.attempt_id,
        status=AttemptStatus.COMPLETED,
        summary={"v": "changes"},
        session_id="crs1",
        review_verdict=ReviewVerdict.CHANGES_REQUESTED,
    )
    with pytest.raises(BrokerDBError) as ei_rev:
        svc.worktree_action(
            tid_code,
            "apply",
            expected_patch_sha256=sha_code,
            require_review_match=True,
            apply_category="bogus",
        )
    assert ei_rev.value.code == ErrorCode.REVIEW_NOT_APPROVED
    assert svc.db.list_plan_apply_rejections(tid_code, 1) == []

    # 2d. Apply cleanly, then idempotent replay with malformed declaration still returns idempotent=True
    ok = svc.worktree_action(
        tid_code,
        "apply",
        expected_patch_sha256=sha_code,
        require_review_match=False,
        apply_category="mechanical_batch",
    )
    assert ok["status"] == "applied"
    idem = svc.worktree_action(
        tid_code,
        "apply",
        expected_patch_sha256=sha_code,
        require_review_match=False,
        apply_category="bogus",
    )
    assert idem["idempotent"] is True
    assert svc.db.list_plan_apply_rejections(tid_code, 1) == []

    # 3. Switch OFF: code apply succeeds even with malformed declaration / no plan
    repo_off = _init_repo(tmp_path / "repo_off_t13", with_dict=False)
    svc_off, _, _ = _make_service(tmp_path / "svc_off_t13", require_plan_review_on_apply=False)
    tid_off, sha_off, _ = _create_completed_write_task(svc_off, repo_off, {"src/app.py": "print('off-t13')\n"})
    res_off = svc_off.worktree_action(
        tid_off,
        "apply",
        expected_patch_sha256=sha_off,
        require_review_match=False,
        apply_category="bogus",
        note="plan=",
    )
    assert res_off["status"] == "applied"
    assert svc_off.db.list_plan_apply_rejections(tid_off, 1) == []


def test_hook_check_fallback_for_legacy_apply_exemption_and_plan_body_attribution(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    plan_path = _write_plan(repo / "wip/t13_attr/plan.md", body="# Plan v1\nOriginal.\n", with_marker=True)
    subprocess.run(["git", "add", "wip/t13_attr/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "commit plan v1"], cwd=repo, check=True)

    svc, _, state_dir = _make_service(tmp_path, require_plan_review_on_apply=True)
    _record_plan_review_round(svc, plan_path="wip/t13_attr/plan.md", base_repo_root=repo, plan_part=2, converged=True)

    # 1. Legacy process applied mechanical_batch: apply_journals has apply_category=NULL, hook recorded it
    tid_legacy_mb, sha_legacy_mb, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('legacy-mb')\n"})
    res_legacy_mb = svc.worktree_action(
        tid_legacy_mb,
        "apply",
        expected_patch_sha256=sha_legacy_mb,
        require_review_match=False,
        apply_category="mechanical_batch",
    )
    assert res_legacy_mb["status"] == "applied"
    now = time.time()
    # Simulate old-version process leaving the 3 new columns NULL while hook wrote plan_apply_hook_checks
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE apply_journals SET apply_category=NULL, plan_paths_json=NULL, plan_body_edits_json=NULL "
            "WHERE task_id=?",
            (tid_legacy_mb,),
        )
        conn.execute(
            "INSERT INTO plan_apply_hook_checks("
            "task_id, turn_id, repo_root, patch_sha256, apply_category, plan_paths_json, plan_body_edits_json, created_at"
            ") VALUES (?, 1, ?, ?, 'mechanical_batch', NULL, NULL, ?)",
            (tid_legacy_mb, str(repo.resolve()), sha_legacy_mb, now),
        )

    gr_legacy = svc.get_result(tid_legacy_mb, 1)
    assert gr_legacy["apply_exemption"]["apply_category"] == "mechanical_batch"
    assert gr_legacy["apply_exemption"]["journal_id"] == res_legacy_mb["journal_id"]
    subprocess.run(["git", "add", "src/app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "legacy mb"], cwd=repo, check=True)

    # 2. New session: hook + new process BOTH write rows -> MUST still count ONCE (not twice!)
    tid_new_mb, sha_new_mb, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('new-mb')\n"})
    with svc.db.immediate() as conn:
        conn.execute(
            "INSERT INTO plan_apply_hook_checks("
            "task_id, turn_id, repo_root, patch_sha256, apply_category, plan_paths_json, plan_body_edits_json, created_at"
            ") VALUES (?, 1, ?, ?, 'mechanical_batch', NULL, NULL, ?)",
            (tid_new_mb, str(repo.resolve()), sha_new_mb, now + 1),
        )
    res_new_mb = svc.worktree_action(
        tid_new_mb,
        "apply",
        expected_patch_sha256=sha_new_mb,
        require_review_match=False,
        apply_category="mechanical_batch",
    )
    assert res_new_mb["status"] == "applied"
    assert svc.get_result(tid_new_mb, 1)["apply_exemption"]["apply_category"] == "mechanical_batch"
    subprocess.run(["git", "add", "src/app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "new mb"], cwd=repo, check=True)

    # 3. Hook allowed, then old process failed -> NO applied journal -> 0 count, no get_result exemption, no misattribution
    tid_ghost, sha_ghost, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('ghost')\n"})
    fake_edit_sha = hashlib.sha256(b"# Plan v2\nGhost.\n").hexdigest()
    ghost_edits = [
        {
            "plan_repo_root": str(repo.resolve()),
            "plan_rel_path": "wip/t13_attr/plan.md",
            "before_body_sha256": compute_plan_body_fingerprint(plan_path).sha256,
            "before_has_marker": True,
            "after_body_sha256": fake_edit_sha,
            "after_has_marker": True,
            "deleted": False,
        }
    ]
    with svc.db.immediate() as conn:
        conn.execute(
            "INSERT INTO plan_apply_hook_checks("
            "task_id, turn_id, repo_root, patch_sha256, apply_category, plan_paths_json, plan_body_edits_json, created_at"
            ") VALUES (?, 1, ?, ?, 'mechanical_batch', NULL, ?, ?)",
            (tid_ghost, str(repo.resolve()), sha_ghost, json.dumps(ghost_edits), now + 2),
        )
    assert "apply_exemption" not in svc.get_result(tid_ghost, 1)

    # 4. Old process applied with apply_category=NULL; earlier hook had mechanical_batch, LATEST hook had plan (NULL cat)
    tid_latest_wins, sha_lw, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('latest-wins')\n"})
    res_lw = svc.worktree_action(
        tid_latest_wins,
        "apply",
        expected_patch_sha256=sha_lw,
        require_review_match=False,
        plan_paths=["wip/t13_attr/plan.md"],
    )
    assert res_lw["status"] == "applied"
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE apply_journals SET apply_category=NULL, plan_paths_json=NULL, plan_body_edits_json=NULL "
            "WHERE task_id=?",
            (tid_latest_wins,),
        )
        conn.execute(
            "INSERT INTO plan_apply_hook_checks("
            "task_id, turn_id, repo_root, patch_sha256, apply_category, plan_paths_json, plan_body_edits_json, created_at"
            ") VALUES (?, 1, ?, ?, 'mechanical_batch', NULL, NULL, ?)",
            (tid_latest_wins, str(repo.resolve()), sha_lw, now + 3),
        )
        conn.execute(
            "INSERT INTO plan_apply_hook_checks("
            "task_id, turn_id, repo_root, patch_sha256, apply_category, plan_paths_json, plan_body_edits_json, created_at"
            ") VALUES (?, 1, ?, ?, NULL, '[]', NULL, ?)",
            (tid_latest_wins, str(repo.resolve()), sha_lw, now + 4),
        )
    assert "apply_exemption" not in svc.get_result(tid_latest_wins, 1)
    subprocess.run(["git", "add", "src/app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "latest wins"], cwd=repo, check=True)

    # Verify analytics + dashboard count: ONLY tid_legacy_mb and tid_new_mb (exactly 2 total, 1 each)
    rep = build_report(state_dir / "state.db", window="7d", tier_schedule_path=tmp_path / "none.yaml")
    mb = rep["plan_gates"]["mechanical_batch_applies"]
    assert mb["total"] == 2
    mb_tids = {r["task_id"] for r in mb["rows"]}
    assert mb_tids == {tid_legacy_mb, tid_new_mb}
    assert tid_ghost not in mb_tids
    assert tid_latest_wins not in mb_tids

    # 5. Legacy docs-only apply edits reviewed plan body (journal plan_body_edits_json=NULL, hook recorded edits)
    #    Next code apply MUST attribute body change to that legacy applied task/journal!
    new_plan_text = f"# Plan v2\nEdited by legacy doc apply.\n{PLAN_BODY_END_MARKER}\n## 评审记录\n初始。\n"
    tid_doc_edit, sha_doc_edit, _ = _create_completed_write_task(
        svc, repo, {"wip/t13_attr/plan.md": new_plan_text}
    )
    res_doc_edit = svc.worktree_action(
        tid_doc_edit, "apply", expected_patch_sha256=sha_doc_edit, require_review_match=False
    )
    assert res_doc_edit["status"] == "applied"
    with svc.db.immediate() as conn:
        j_doc = conn.execute(
            "SELECT plan_body_edits_json FROM apply_journals WHERE task_id=?", (tid_doc_edit,)
        ).fetchone()
        assert j_doc is not None and j_doc["plan_body_edits_json"]
        recorded_edits_json = str(j_doc["plan_body_edits_json"])
        # Clear apply_journals.plan_body_edits_json to simulate old-version process, place it in hook check table
        conn.execute(
            "UPDATE apply_journals SET plan_body_edits_json=NULL WHERE task_id=?",
            (tid_doc_edit,),
        )
        conn.execute(
            "INSERT INTO plan_apply_hook_checks("
            "task_id, turn_id, repo_root, patch_sha256, apply_category, plan_paths_json, plan_body_edits_json, created_at"
            ") VALUES (?, 1, ?, ?, NULL, NULL, ?, ?)",
            (tid_doc_edit, str(repo.resolve()), sha_doc_edit, recorded_edits_json, now + 5),
        )
    subprocess.run(["git", "add", "wip/t13_attr/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "legacy doc edit plan"], cwd=repo, check=True)

    tid_after, sha_after, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('after-doc-edit')\n"})
    with pytest.raises(BrokerDBError) as ei_attr:
        svc.worktree_action(
            tid_after,
            "apply",
            expected_patch_sha256=sha_after,
            require_review_match=False,
            plan_paths=["wip/t13_attr/plan.md"],
        )
    assert ei_attr.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert tid_doc_edit in ei_attr.value.message
    assert res_doc_edit["journal_id"] in ei_attr.value.message
    rejs_after = svc.db.list_plan_apply_rejections(tid_after, 1)
    assert rejs_after[-1]["reason_code"] == "body_changed_by_apply"

    # 6. Verify ghost hook_check (no applied journal) does NOT misattribute when plan body matches ghost's sha
    _write_plan(plan_path, body="# Plan v2\nGhost.\n", with_marker=True)
    subprocess.run(["git", "add", "wip/t13_attr/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "manual edit matching ghost sha"], cwd=repo, check=True)
    tid_after2, sha_after2, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('after-ghost')\n"})
    with pytest.raises(BrokerDBError) as ei_ghost:
        svc.worktree_action(
            tid_after2,
            "apply",
            expected_patch_sha256=sha_after2,
            require_review_match=False,
            plan_paths=["wip/t13_attr/plan.md"],
        )
    assert ei_ghost.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert tid_ghost not in ei_ghost.value.message
    rejs_ghost = svc.db.list_plan_apply_rejections(tid_after2, 1)
    assert rejs_ghost[-1]["reason_code"] == "body_changed_after_review"


# ---------------------------------------------------------------------------
# T15：合入检查第 1 部分（按新办法审的计划）
# ---------------------------------------------------------------------------


def _triple_plan_text(
    *,
    status: str = "审核中",
    front: str = "这一段是第 1 部分的正文。",
    snapshot: str = "第一项口径。",
    part2: str = "第 2 部分的正文。",
) -> str:
    return (
        "# 计划标题\n"
        "\n"
        f"状态：{status}。\n"
        "\n"
        "## 目的\n"
        "\n"
        f"{front}\n"
        "\n"
        "### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）\n"
        "\n"
        f"- **P1** 表达 ｜ 口径 ｜ {snapshot} ｜ 冲突。\n"
        "\n"
        "<!-- plan-part1-end -->\n"
        "\n"
        "## 第 2 部分\n"
        "\n"
        f"{part2}\n"
        "\n"
        f"{PLAN_BODY_END_MARKER}\n"
        "## 评审记录\n初始。\n"
    )


def _write_triple_plan(path: Path, **kwargs: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_triple_plan_text(**kwargs), encoding="utf-8")
    return path


def _record_review_row(
    svc: BrokerService,
    *,
    plan_path: str | Path,
    base_repo_root: Path,
    plan_part: int,
    status: str = "converged",
    reason: str | None = None,
) -> tuple[str, int]:
    """建一条审核记录，再把它的状态直接写成 ``status``。

    记录按当时的标记和部分写 ``scheme``（开着新审核时第 1 部分是 ``triple``，第 2 部分一直是
    ``legacy``），两个指纹取自送审那一刻的文件，和真实送审走的是同一条建记录的路。
    """
    binding = build_plan_review_binding(str(plan_path), plan_part, base_repo_root=base_repo_root)
    base = inspect_repo_baseline(base_repo_root, require_clean=False)
    tid, turn_id = svc.db.create_task(
        role="plan_review",
        mode="read_only",
        prompt=f"review part {plan_part}",
        repo_root=str(base.repo_root),
        workdir=str(base.repo_root),
        target_branch=base.target_branch,
        base_oid=base.base_oid,
        plan_review=binding,
    )
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET status=?, converged=?, reason=?, completed_at=?, "
            "completed_body_sha256=submitted_body_sha256, completed_has_marker=submitted_has_marker "
            "WHERE review_task_id=? AND review_turn_id=?",
            (status, 1 if status == "converged" else 0, reason, time.time(), tid, turn_id),
        )
    return tid, turn_id


def _review_row_scheme(svc: BrokerService, review_task_id: str) -> str | None:
    with svc.db.readonly() as conn:
        row = conn.execute(
            "SELECT scheme FROM plan_reviews WHERE review_task_id=?", (review_task_id,)
        ).fetchone()
    return row["scheme"]


def _apply_reject_code(svc: BrokerService, tid: str, sha: str, plan: Path) -> tuple[str, str]:
    """合入被拦时返回（原因代码，提示文字）。"""
    with pytest.raises(BrokerDBError) as ei:
        svc.worktree_action(
            tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(plan)]
        )
    assert ei.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    last = svc.db.list_plan_apply_rejections(tid)[-1]
    assert last["reason"] == ei.value.message
    return str(last["reason_code"]), ei.value.message


def _commit_all(repo: Path) -> None:
    """合入以后提交一次，下一个任务才能从干净的基线起。"""
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "commit apply"], cwd=repo, check=True)


def _triple_service(tmp_path: Path) -> tuple[BrokerService, Path, Path]:
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    plan_repo = _init_repo(tmp_path / "plan_repo")
    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)
    svc.db.set_plan_gate_scheme("triple")
    return svc, repo, plan_repo


def test_triple_plan_apply_requires_part1_passed(tmp_path: Path) -> None:
    svc, repo, plan_repo = _triple_service(tmp_path)
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})

    # 1. 新计划什么都没审过：先报第 1 部分没审过，不是第 2 部分。
    p_none = _write_triple_plan(plan_repo / "wip/none/plan.md")
    code, msg = _apply_reject_code(svc, tid, sha, p_none)
    assert code == "part1_not_reviewed"
    assert "Next step:" in msg and "plan_part=1" in msg
    assert "wip/none/plan.md" in msg

    # 2. 只有第 2 部分通过的记录（第 1 部分没有）：照样不放行。
    p_only2 = _write_triple_plan(plan_repo / "wip/only2/plan.md")
    rt, _ = _record_review_row(svc, plan_path=p_only2, base_repo_root=plan_repo, plan_part=2)
    assert _review_row_scheme(svc, rt) == "legacy"
    assert _apply_reject_code(svc, tid, sha, p_only2)[0] == "part1_not_reviewed"

    # 3. 第 1 部分最近一轮没通过，第 2 部分通过了也不放行，理由写「没通过」。
    p_fail = _write_triple_plan(plan_repo / "wip/fail/plan.md")
    rt_fail, _ = _record_review_row(
        svc,
        plan_path=p_fail,
        base_repo_root=plan_repo,
        plan_part=1,
        status="not_converged",
        reason="还有必须改的问题没改",
    )
    _record_review_row(svc, plan_path=p_fail, base_repo_root=plan_repo, plan_part=2)
    code, msg = _apply_reject_code(svc, tid, sha, p_fail)
    assert code == "part1_not_converged"
    assert "没通过" in msg and "还有必须改的问题没改" in msg
    assert rt_fail in msg and "Next step:" in msg

    # 3b. 这一轮有异议在等使用者定：不改这一行的状态，合入检查照旧拦。
    with svc.db.immediate() as conn:
        review_id = conn.execute(
            "SELECT id FROM plan_reviews WHERE review_task_id=?", (rt_fail,)
        ).fetchone()["id"]
        cur = conn.execute(
            "INSERT INTO plan_findings(review_id, source, kind, must_fix, status, created_at)"
            " VALUES (?, 'adversary', 'violation', 1, '交使用者', ?)",
            (review_id, time.time()),
        )
        conn.execute(
            "INSERT INTO plan_objections(finding_id, status, author_reason, created_at)"
            " VALUES (?, '待使用者定', '作者的理由', ?)",
            (cur.lastrowid, time.time()),
        )
    assert _apply_reject_code(svc, tid, sha, p_fail)[0] == "part1_not_converged"

    # 4. 到轮次上限、等使用者的那一轮也是没通过。
    p_cap = _write_triple_plan(plan_repo / "wip/cap/plan.md")
    _record_review_row(svc, plan_path=p_cap, base_repo_root=plan_repo, plan_part=1, status="needs_user")
    _record_review_row(svc, plan_path=p_cap, base_repo_root=plan_repo, plan_part=2)
    assert _apply_reject_code(svc, tid, sha, p_cap)[0] == "part1_not_converged"

    # 5. 第 1 部分先通过、后来一轮又没通过：看最近一轮。
    p_relapse = _write_triple_plan(plan_repo / "wip/relapse/plan.md")
    _record_review_row(svc, plan_path=p_relapse, base_repo_root=plan_repo, plan_part=1)
    _record_review_row(svc, plan_path=p_relapse, base_repo_root=plan_repo, plan_part=2)
    _record_review_row(
        svc, plan_path=p_relapse, base_repo_root=plan_repo, plan_part=1, status="not_converged"
    )
    assert _apply_reject_code(svc, tid, sha, p_relapse)[0] == "part1_not_converged"

    # 6. 第 1 部分通过以后才轮到第 2 部分：没审过、没通过，原因代码沿用现有的。
    p_ok = _write_triple_plan(plan_repo / "wip/ok/plan.md")
    rt1, rturn1 = _record_review_row(svc, plan_path=p_ok, base_repo_root=plan_repo, plan_part=1)
    assert _apply_reject_code(svc, tid, sha, p_ok)[0] == "part2_not_reviewed"
    # 送审入口退回的那条没派任何模型，不算第 2 部分审过。
    _record_review_row(
        svc, plan_path=p_ok, base_repo_root=plan_repo, plan_part=2, status="part1_not_passed"
    )
    assert _apply_reject_code(svc, tid, sha, p_ok)[0] == "part2_not_reviewed"
    _record_review_row(svc, plan_path=p_ok, base_repo_root=plan_repo, plan_part=2, status="not_converged")
    assert _apply_reject_code(svc, tid, sha, p_ok)[0] == "review_not_converged"
    rt2, rturn2 = _record_review_row(svc, plan_path=p_ok, base_repo_root=plan_repo, plan_part=2)

    # 7. 两部分都通过：放行，记下核对用的两条记录。
    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(p_ok)]
    )
    assert res["status"] == "applied"
    assert (repo / "src/app.py").read_text(encoding="utf-8") == "print('v2')\n"
    journal = svc.db.get_latest_apply_journal_for_turn(tid, 1, applied_only=True)
    assert journal is not None
    with svc.db.readonly() as conn:
        raw = conn.execute(
            "SELECT plan_paths_json FROM apply_journals WHERE journal_id=?", (journal["journal_id"],)
        ).fetchone()["plan_paths_json"]
    recorded = json.loads(raw)
    assert len(recorded) == 1
    assert recorded[0]["scheme"] == "triple"
    assert (recorded[0]["review_task_id"], recorded[0]["review_turn_id"]) == (rt2, rturn2)
    assert (recorded[0]["part1_review_task_id"], recorded[0]["part1_review_turn_id"]) == (rt1, rturn1)


def test_apply_rejected_when_part1_or_snapshot_changed(tmp_path: Path) -> None:
    svc, repo, plan_repo = _triple_service(tmp_path)
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    plan = _write_triple_plan(plan_repo / "wip/chg/plan.md")
    rt1, _ = _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1)
    _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2)

    # 1. 第 2 部分通过以后改了第 1 部分的正文：单独核对第 1 部分指纹，拦。
    _write_triple_plan(plan, front="第 1 部分的正文改过了。")
    code, msg = _apply_reject_code(svc, tid, sha, plan)
    assert code == "part1_changed_after_review"
    assert rt1 in msg and str(plan.resolve()) in msg and "Next step:" in msg

    # 2. 只改原则快照：也算第 1 部分变了。
    _write_triple_plan(plan, snapshot="第一项口径改过了。")
    assert _apply_reject_code(svc, tid, sha, plan)[0] == "part1_changed_after_review"

    # 3. 第 1 部分按新内容重新通过：第 2 部分的准绳变了，也要重新送审。
    _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1)
    code, msg = _apply_reject_code(svc, tid, sha, plan)
    assert code == "body_changed_after_review"
    assert "Part 2" in msg

    # 4. 第 2 部分重新通过以后，只改第 2 部分的正文：第 1 部分没事，第 2 部分拦。
    _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2)
    _write_triple_plan(plan, snapshot="第一项口径改过了。", part2="第 2 部分的正文改过了。")
    assert _apply_reject_code(svc, tid, sha, plan)[0] == "body_changed_after_review"

    # 5. 改回审过的内容：放行。
    _write_triple_plan(plan, snapshot="第一项口径改过了。")
    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(plan)]
    )
    assert res["status"] == "applied"


def test_apply_allowed_after_status_only_edit(tmp_path: Path) -> None:
    svc, repo, plan_repo = _triple_service(tmp_path)
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    plan = _write_triple_plan(plan_repo / "wip/status/plan.md", status="审核中")
    _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1)
    _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2)

    # 审完以后只把状态行从「审核中」改成进度：原始字节指纹变了，合入照样放行。
    before = compute_plan_body_fingerprint(plan).sha256
    _write_triple_plan(plan, status="T3 进行中")
    assert compute_plan_body_fingerprint(plan).sha256 != before

    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(plan)]
    )
    assert res["status"] == "applied"
    _commit_all(repo)

    # 状态行再改一次，下一个任务的合入也不受影响。
    _write_triple_plan(plan, status="T3 已完成")
    tid2, sha2, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v3')\n"})
    res2 = svc.worktree_action(
        tid2, "apply", expected_patch_sha256=sha2, require_review_match=False, plan_paths=[str(plan)]
    )
    assert res2["status"] == "applied"


def test_triple_scheme_checked_by_norm_hash_even_when_gate_off(tmp_path: Path) -> None:
    """开着时按归一化指纹核对，状态行改了照样放行；关着时回到原来的办法，只比原始字节。"""
    from agent_broker.plan_review import evaluate_plans_for_apply

    svc, repo, plan_repo = _triple_service(tmp_path)
    plan = _write_triple_plan(plan_repo / "wip/back/plan.md", status="审核中")
    _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1)
    rt2, _ = _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2)
    assert _review_row_scheme(svc, rt2) == "legacy"

    def _verdict() -> str | None:
        with svc.db.readonly() as conn:
            ok_plans, rej = evaluate_plans_for_apply(
                conn, repo_root=plan_repo, plan_paths=[str(plan)], code_files=["src/app.py"]
            )
        assert (ok_plans is None) != (rej is None)
        return None if rej is None else rej[0]

    # 审完以后只改状态行：开着时放行。
    _write_triple_plan(plan, status="执行中")
    assert _verdict() is None

    # 标记退回 legacy，或者总开关整个关掉：不查第 1 部分，第 2 部分只比原始字节，状态行也算。
    svc.db.set_plan_gate_scheme("legacy")
    assert _verdict() == "body_changed_after_review"
    svc.db.set_plan_gate_scheme("triple")
    svc.db.set_plan_gate_settings(enabled=False)
    assert _verdict() == "body_changed_after_review"
    svc.db.set_plan_gate_settings(enabled=True)
    assert _verdict() is None

    # 改回审过的那一字节不差的内容：关着也放行。
    _write_triple_plan(plan, status="审核中")
    svc.db.set_plan_gate_scheme("legacy")
    assert _verdict() is None
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(plan)]
    )
    assert res["status"] == "applied"

    # 正文真的改了：开着关着都拦。
    _write_triple_plan(plan, status="审核中", part2="第 2 部分的正文改过了。")
    assert _verdict() == "body_changed_after_review"
    svc.db.set_plan_gate_scheme("triple")
    assert _verdict() == "body_changed_after_review"


def test_legacy_plan_apply_unchanged(tmp_path: Path) -> None:
    from agent_broker.plan_review import evaluate_plans_for_apply, format_reviewed_plans_summary

    repo = _init_repo(tmp_path / "repo", with_dict=True)
    plan_repo = _init_repo(tmp_path / "plan_repo")
    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)

    # 开关关着时（默认）：只看第 2 部分最近一轮，按原始字节核对，第 1 部分不查。
    p_ok = _write_triple_plan(plan_repo / "wip/ok/plan.md")
    _record_plan_review_round(svc, plan_path=p_ok, base_repo_root=plan_repo, plan_part=2, converged=True)
    p_p1bad = _write_triple_plan(plan_repo / "wip/p1bad/plan.md")
    _record_plan_review_round(svc, plan_path=p_p1bad, base_repo_root=plan_repo, plan_part=1, converged=False)
    _record_plan_review_round(svc, plan_path=p_p1bad, base_repo_root=plan_repo, plan_part=2, converged=True)
    p_only1 = _write_triple_plan(plan_repo / "wip/only1/plan.md")
    rt_only1, rturn_only1 = _record_plan_review_round(
        svc, plan_path=p_only1, base_repo_root=plan_repo, plan_part=1, converged=True
    )
    p_unconv = _write_triple_plan(plan_repo / "wip/unconv/plan.md")
    rt_unconv, rturn_unconv = _record_plan_review_round(
        svc, plan_path=p_unconv, base_repo_root=plan_repo, plan_part=2, converged=False
    )
    p_status = _write_triple_plan(plan_repo / "wip/status/plan.md", status="审核中")
    _record_plan_review_round(svc, plan_path=p_status, base_repo_root=plan_repo, plan_part=2, converged=True)
    _write_triple_plan(p_status, status="执行中")
    p_failed_later = _write_triple_plan(plan_repo / "wip/later/plan.md")
    _record_plan_review_round(svc, plan_path=p_failed_later, base_repo_root=plan_repo, plan_part=2, converged=True)
    _record_plan_review_round(
        svc, plan_path=p_failed_later, base_repo_root=plan_repo, plan_part=2, converged=False, status="failed"
    )
    plans = [p_ok, p_p1bad, p_only1, p_unconv, p_status, p_failed_later]

    def _all_verdicts() -> list[Any]:
        out: list[Any] = []
        with svc.db.readonly() as conn:
            for p in plans:
                out.append(
                    evaluate_plans_for_apply(
                        conn, repo_root=plan_repo, plan_paths=[str(p)], code_files=["src/app.py"]
                    )
                )
            out.append(
                evaluate_plans_for_apply(conn, repo_root=plan_repo, plan_paths=[], code_files=["src/app.py"])
            )
        return out

    after = _all_verdicts()
    codes = [None if rej is None else rej[0] for _ok, rej in after]
    assert codes == [
        None,  # 第 2 部分通过就放行
        None,  # 第 1 部分没通过也不拦
        "part2_not_reviewed",
        "review_not_converged",
        "body_changed_after_review",  # 旧办法按原始字节核对，状态行也算
        "review_not_converged",  # 旧办法里后来失败的一轮就是最近一轮
        "missing_plan_path",
    ]
    assert set(after[0][0][0]) == {
        "raw_path",
        "plan_repo_root",
        "plan_rel_path",
        "main_checkout_path",
        "current_body_sha256",
        "current_has_marker",
        "review_task_id",
        "review_turn_id",
        "submitted_path",
        "reviewed_body_sha256",
    }

    # 提示文字逐字钉住两条。
    with svc.db.readonly() as conn:
        summary = format_reviewed_plans_summary(conn)
    root = str(plan_repo.resolve())
    assert after[2][1][1] == (
        f"Plan {root} + wip/only1/plan.md (Part 2) has no Part 2 plan review record."
        f" (Part 1 was reviewed by {rt_only1} turn {rturn_only1}, status=converged; Part 2 has not been reviewed.) "
        f"Next step: run a plan_review task with plan_part=2 for {p_only1.resolve()} until converged, then re-apply. "
        f"{summary}"
    )
    assert after[3][1][1] == (
        f"Plan {root} + wip/unconv/plan.md (Part 2) latest Part 2 review ({rt_unconv} turn {rturn_unconv}) "
        f"did not converge (status=not_converged, reason=blocking issues remain (P0=0, P1=1)). "
        f"Next step: address review findings in the plan and re-run Part 2 plan_review until converged, then re-apply. "
        f"{summary}"
    )

    # 真走一遍合入：第 1 部分没通过也照常合入。
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    assert _apply_reject_code(svc, tid, sha, p_status)[0] == "body_changed_after_review"
    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(p_p1bad)]
    )
    assert res["status"] == "applied"

    # 打开以后（T32g，恢复 1A）：启用前已在途且未进过 triple 第 1 部分的旧计划照旧放行到第 2 部分检查；
    # 启用之后才新建的计划仍严格要求第 1 部分通过。
    svc.db.set_plan_gate_scheme("triple")
    codes = [None if rej is None else rej[0] for _ok, rej in _all_verdicts()]
    assert codes == [
        None,  # 启用前已在途（仅第 2 部分收敛）照旧放行
        None,  # 启用前已在途（旧第 1 部分未收敛但第 2 部分已收敛）照旧放行
        "part2_not_reviewed",  # 启用前仅审过第 1 部分，轮到第 2 部分
        "review_not_converged",  # 启用前第 2 部分未收敛
        None,  # 启用前已在途且仅改了状态行：按规范正文指纹照认
        "review_not_converged",  # 启用前第 2 部分最近一轮失败
        "missing_plan_path",
    ]
    p_new = _write_triple_plan(plan_repo / "wip/new_after_enable/plan.md")
    assert _verdict(svc, plan_repo, p_new) == "part1_not_reviewed"


def test_docs_only_apply_not_blocked(tmp_path: Path) -> None:
    svc, repo, plan_repo = _triple_service(tmp_path)
    # 一份新计划，第 1 部分没通过。
    plan = _write_triple_plan(plan_repo / "wip/blocked/plan.md")
    _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1, status="not_converged")

    # 派活不拦：照常建任务、照常跑完。
    tid_doc, sha_doc, _ = _create_completed_write_task(
        svc, repo, {"docs/guide.md": "# Guide\n", "wip/notes.md": "draft\n"}
    )
    # 只改文档的合入不拦，声明了这份计划也一样。
    res_doc = svc.worktree_action(
        tid_doc, "apply", expected_patch_sha256=sha_doc, require_review_match=False, plan_paths=[str(plan)]
    )
    assert res_doc["status"] == "applied"
    assert svc.db.list_plan_apply_rejections(tid_doc) == []
    _commit_all(repo)

    # 机械性批量合入不拦。
    tid_mech, sha_mech, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('mech')\n"})
    res_mech = svc.worktree_action(
        tid_mech,
        "apply",
        expected_patch_sha256=sha_mech,
        require_review_match=False,
        apply_category="mechanical_batch",
    )
    assert res_mech["status"] == "applied"
    _commit_all(repo)

    # 改代码、挂这份计划的合入才拦。
    tid_code, sha_code, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('code')\n"})
    assert _apply_reject_code(svc, tid_code, sha_code, plan)[0] == "part1_not_converged"


def test_failed_or_cancelled_named_review_does_not_block_apply(tmp_path: Path) -> None:
    svc, repo, plan_repo = _triple_service(tmp_path)
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})

    # 只有点名单模型的记录（参考意见、失败、取消、还在排队）：不算审过。
    p_adv = _write_triple_plan(plan_repo / "wip/adv/plan.md")
    for status in ("advisory", "failed", "cancelled", "pending", "lanes_incomplete"):
        _record_review_row(svc, plan_path=p_adv, base_repo_root=plan_repo, plan_part=1, status=status)
    assert _apply_reject_code(svc, tid, sha, p_adv)[0] == "part1_not_reviewed"

    # 两部分都通过以后，第 1 部分再来几条没判出结果的记录：不改结论，照样放行。
    plan = _write_triple_plan(plan_repo / "wip/named/plan.md")
    _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1)
    _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2)
    for status in ("failed", "cancelled", "advisory", "pending", "lanes_incomplete"):
        rt, _ = _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1, status=status)
        assert _review_row_scheme(svc, rt) == "triple"
    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(plan)]
    )
    assert res["status"] == "applied"
    _commit_all(repo)

    # 标记退回 legacy 以后也一样：只看第 2 部分最近一轮。
    svc.db.set_plan_gate_scheme("legacy")
    tid2, sha2, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v3')\n"})
    res2 = svc.worktree_action(
        tid2, "apply", expected_patch_sha256=sha2, require_review_match=False, plan_paths=[str(plan)]
    )
    assert res2["status"] == "applied"

    # 第 2 部分走两路的老规矩：失败、取消的那一轮就是最近一轮，要重新审过。
    svc.db.set_plan_gate_scheme("triple")
    _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2, status="cancelled")
    _commit_all(repo)
    tid3, sha3, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v4')\n"})
    assert _apply_reject_code(svc, tid3, sha3, plan)[0] == "review_not_converged"


# ---------------------------------------------------------------------------
# T28：启用前审过的计划，启用后怎么合入（6.2 的 4 种状态）
# ---------------------------------------------------------------------------


END_LINE = "<!-- plan-part1-end -->\n"


def _dual_service(tmp_path: Path) -> tuple[BrokerService, Path, Path]:
    """合入检查开着、标记还是 legacy：启用之前的样子。"""
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    plan_repo = _init_repo(tmp_path / "plan_repo")
    svc, _, _ = _make_service(tmp_path, require_plan_review_on_apply=True)
    return svc, repo, plan_repo


def _verdict(svc: BrokerService, plan_repo: Path, plan: Path) -> str | None:
    """合入检查的结论：放行是 None，拦下是原因代码。"""
    from agent_broker.plan_review import evaluate_plans_for_apply

    with svc.db.readonly() as conn:
        _ok, rej = evaluate_plans_for_apply(
            conn, repo_root=plan_repo, plan_paths=[str(plan)], code_files=["src/app.py"]
        )
    return None if rej is None else rej[0]


def test_apply_accepts_pre_enable_converged_part1_without_part1_sha256(tmp_path: Path) -> None:
    """启用前两部分都收敛、旧代码没存指纹：启用后不用重审，直接能合入。"""
    svc, repo, plan_repo = _dual_service(tmp_path)
    plan = _write_triple_plan(plan_repo / "wip/old/plan.md")
    for part in (1, 2):
        _record_plan_review_round(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=part)
    with svc.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET scheme=NULL, part1_sha256=NULL, body_norm_sha256=NULL")
    svc.db.set_plan_gate_scheme("triple")
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(plan)]
    )
    assert res["status"] == "applied"

    # 三路审的第 1 部分没有指纹就核对不了，照旧拦。
    with svc.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET scheme='triple' WHERE plan_part=1")
    assert _verdict(svc, plan_repo, plan) == "part1_changed_after_review"


def test_apply_allows_pre_enable_in_flight_plan_without_part1_review_after_enable(tmp_path: Path) -> None:
    """T32g（1A）：启用前已在途（仅有第 2 部分记录或有早期合入记录）的老计划，启用后合入照旧放行。"""
    from agent_broker.plan_review import is_pre_enable_in_flight_plan, triple_enabled_at

    svc, repo, plan_repo = _dual_service(tmp_path)
    # 1. 启用前仅有第 2 部分收敛记录的老计划。
    plan = _write_triple_plan(plan_repo / "wip/skip/plan.md")
    _record_plan_review_round(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2)
    assert _verdict(svc, plan_repo, plan) is None

    # 2. 启用前仅有 apply_journals 记录（无 plan_reviews 行）的老计划。
    plan_aj = _write_triple_plan(plan_repo / "wip/from_journal/plan.md")
    aj_root = str(plan_repo.resolve())
    aj_rel = "wip/from_journal/plan.md"
    early_ts = time.time() - 60.0
    with svc.db.immediate() as conn:
        conn.execute(
            "INSERT INTO apply_journals(journal_id, task_id, turn_id, repo_root, target_branch, "
            "base_oid, pre_index_tree, patch_sha256, per_path_hashes_json, status, created_at, "
            "updated_at, plan_paths_json) "
            "VALUES ('j-pre-1', 't-pre-1', 1, ?, 'main', 'abc', 'tree', 'sha', '[]', 'applied', ?, ?, ?)",
            (
                aj_root,
                early_ts,
                early_ts,
                json.dumps([{"plan_repo_root": aj_root, "plan_rel_path": aj_rel}]),
            ),
        )

    svc.db.set_plan_gate_scheme("triple")
    with svc.db.readonly() as conn:
        first_enabled_at = triple_enabled_at(conn)
        assert first_enabled_at is not None
        assert is_pre_enable_in_flight_plan(conn, aj_root, "wip/skip/plan.md") is True
        assert is_pre_enable_in_flight_plan(conn, aj_root, aj_rel) is True

    # 重复写入 scheme='triple' 不冲掉初次启用时间点。
    svc.db.set_plan_gate_scheme("triple", now=first_enabled_at + 100.0)
    svc.db.set_plan_gate_settings(enabled=True, review_scheme="triple", now=first_enabled_at + 200.0)
    with svc.db.readonly() as conn:
        assert triple_enabled_at(conn) == first_enabled_at

    # 仅有第 2 部分记录的老计划直接合入放行。
    assert _verdict(svc, plan_repo, plan) is None
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(plan)]
    )
    assert res["status"] == "applied"

    # 仅有早期 apply_journals 记录的老计划：启用后补完第 2 部分收敛，不倒追第 1 部分，照旧放行。
    _record_plan_review_round(svc, plan_path=plan_aj, base_repo_root=plan_repo, plan_part=2)
    assert _verdict(svc, plan_repo, plan_aj) is None


def test_apply_allows_pre_enable_plan_with_only_dispatched_task_record(tmp_path: Path) -> None:
    """T32g 补充认定：启用前派过活、但没审过也没合过的旧计划，启用后照旧放行（1A）。

    两种"派过活"都算：启用前为这份计划建过审核记录行（这一轮没审出结果、比如被程序当场退回），
    以及启用前有写码任务绑定过这份计划（合入被拒，库里没有 apply_journals 行）。
    """
    from agent_broker.plan_review import is_pre_enable_in_flight_plan

    svc, repo, plan_repo = _dual_service(tmp_path)
    root = str(plan_repo.resolve())

    # 场景 A：启用前为这份计划派过活，但这一轮没审出结果、也没合过。
    plan = _write_triple_plan(plan_repo / "wip/dispatched_only/plan.md")
    _record_review_row(
        svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1, status="precheck_rejected"
    )

    # 场景 B：启用前有写码任务绑定过这份计划（合入被拒，没有 apply_journals 行）。
    plan_rej = _write_triple_plan(plan_repo / "wip/write_task_only/plan.md")
    early_ts = time.time() - 60.0
    with svc.db.immediate() as conn:
        conn.execute(
            "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, "
            "created_at, updated_at) VALUES ('t-pre-write-1', 'implement', 'write', ?, ?, 'main', "
            "'abc', ?, ?)",
            (root, root, early_ts, early_ts),
        )
        conn.execute(
            "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) "
            "VALUES ('t-pre-write-1', 1, 'p', 'failed', ?)",
            (early_ts,),
        )
        conn.execute(
            "INSERT INTO plan_apply_rejections(id, task_id, turn_id, repo_root, patch_sha256, "
            "reason_code, reason, plans_json, code_files_json, created_at) "
            "VALUES (1, 't-pre-write-1', 1, ?, 'sha', 'review_not_converged', "
            "'第 1 部分没审过', ?, '[]', ?)",
            (
                root,
                json.dumps([{"plan_repo_root": root, "plan_rel_path": "wip/write_task_only/plan.md"}]),
                early_ts,
            ),
        )

    svc.db.set_plan_gate_scheme("triple")
    with svc.db.readonly() as conn:
        assert is_pre_enable_in_flight_plan(conn, root, "wip/dispatched_only/plan.md") is True
        assert is_pre_enable_in_flight_plan(conn, root, "wip/write_task_only/plan.md") is True
        # 启用以后新建的计划没有任何启用前的任务记录，仍然被拦。
        assert is_pre_enable_in_flight_plan(conn, root, "wip/brand_new/plan.md") is False

    # 场景 A：启用后补完第 2 部分收敛，合入照旧放行（不倒追第 1 部分）。
    _record_plan_review_round(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2)
    assert _verdict(svc, plan_repo, plan) is None
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(plan)]
    )
    assert res["status"] == "applied"

    # 场景 B：同样照旧放行。
    _record_plan_review_round(svc, plan_path=plan_rej, base_repo_root=plan_repo, plan_part=2)
    assert _verdict(svc, plan_repo, plan_rej) is None


def test_pre_enable_task_binding_keeps_first_enable_point_after_fallback(tmp_path: Path) -> None:
    """先退回 legacy 再打开 triple：老计划仍照旧放行，新计划仍被拦（在途起点不往后挪）。"""
    from agent_broker.plan_review import is_pre_enable_in_flight_plan, triple_first_enabled_at

    svc, _repo, plan_repo = _dual_service(tmp_path)
    root = str(plan_repo.resolve())

    # 启用前就在做的老计划：派过活，但没审出结果。
    old_plan = _write_triple_plan(plan_repo / "wip/before_first_enable/plan.md")
    _record_review_row(
        svc, plan_path=old_plan, base_repo_root=plan_repo, plan_part=1, status="precheck_rejected"
    )

    svc.db.set_plan_gate_scheme("triple", now=time.time())
    with svc.db.readonly() as conn:
        first_enabled_at = triple_first_enabled_at(conn)
        assert first_enabled_at is not None

    # 启用以后新建的计划：派过活，但记录在首次启用时间点之后。
    new_plan = _write_triple_plan(plan_repo / "wip/after_first_enable/plan.md")
    _record_review_row(
        svc, plan_path=new_plan, base_repo_root=plan_repo, plan_part=1, status="precheck_rejected"
    )

    # 退回 legacy 再打开 triple：启用时间点会刷新，老计划的在途起点不能跟着往后挪。
    svc.db.set_plan_gate_scheme("legacy", now=time.time() + 10.0)
    svc.db.set_plan_gate_scheme("triple", now=time.time() + 20.0)
    with svc.db.readonly() as conn:
        assert triple_first_enabled_at(conn) == first_enabled_at
        assert is_pre_enable_in_flight_plan(conn, root, "wip/before_first_enable/plan.md") is True
        assert is_pre_enable_in_flight_plan(conn, root, "wip/after_first_enable/plan.md") is False


def test_apply_still_blocks_new_post_enable_plan_without_part1_review(tmp_path: Path) -> None:
    """启用之后新建、第 1 部分没审过的计划，即使第 2 部分收敛，合入仍必须拦在 part1_not_reviewed。"""
    from agent_broker.plan_review import is_pre_enable_in_flight_plan

    svc, repo, plan_repo = _triple_service(tmp_path)
    plan = _write_triple_plan(plan_repo / "wip/post_enable_new/plan.md")
    _record_plan_review_round(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2)
    with svc.db.readonly() as conn:
        assert is_pre_enable_in_flight_plan(conn, str(plan_repo.resolve()), "wip/post_enable_new/plan.md") is False
    assert _verdict(svc, plan_repo, plan) == "part1_not_reviewed"
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    assert _apply_reject_code(svc, tid, sha, plan)[0] == "part1_not_reviewed"


def test_apply_blocks_pre_enable_plan_once_it_enters_triple_part1_and_fails(tmp_path: Path) -> None:
    """启用前老计划一旦主动走过 scheme='triple' 审第 1 部分且未通过，此后按新门禁拦在 part1_not_converged。"""
    svc, _repo, plan_repo = _dual_service(tmp_path)
    plan = _write_triple_plan(plan_repo / "wip/enter_triple/plan.md")
    _record_plan_review_round(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2)
    svc.db.set_plan_gate_scheme("triple")
    assert _verdict(svc, plan_repo, plan) is None

    rt, _ = _record_review_row(
        svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1, status="not_converged"
    )
    assert _review_row_scheme(svc, rt) == "triple"
    assert _verdict(svc, plan_repo, plan) == "part1_not_converged"

    _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1, status="converged")
    assert _verdict(svc, plan_repo, plan) is None


def test_apply_checks_part1_triple_and_part2_dual_after_enable(tmp_path: Path) -> None:
    """启用后：第 1 部分认三路的结论，第 2 部分认两路最近一轮的结论。"""
    svc, _repo, plan_repo = _triple_service(tmp_path)
    plan = _write_triple_plan(plan_repo / "wip/new/plan.md")
    rt1, _ = _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1)
    assert _review_row_scheme(svc, rt1) == "triple"
    assert _verdict(svc, plan_repo, plan) == "part2_not_reviewed"
    rt2, _ = _record_plan_review_round(
        svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2, converged=False
    )
    assert _review_row_scheme(svc, rt2) == "legacy"
    assert _verdict(svc, plan_repo, plan) == "review_not_converged"
    _record_plan_review_round(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2)
    assert _verdict(svc, plan_repo, plan) is None


def test_part1_not_passed_rejection_does_not_hide_converged_part2(tmp_path: Path) -> None:
    """误送一次第 2 部分被退回，不盖住原来那条收敛记录；失败的那一轮照旧算最近一轮。"""
    svc, _repo, plan_repo = _dual_service(tmp_path)
    plan = _write_triple_plan(plan_repo / "wip/hide/plan.md")
    rt2, _ = _record_plan_review_round(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2)
    svc.db.set_plan_gate_scheme("triple")
    _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2, status="part1_not_passed")
    root = str(plan_repo.resolve())
    latest = svc.db.get_latest_plan_review_for_plan(root, "wip/hide/plan.md", 2)
    assert latest is not None and latest["review_task_id"] == rt2
    _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1)
    assert _verdict(svc, plan_repo, plan) is None
    rt_failed, _ = _record_review_row(
        svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2, status="failed"
    )
    latest = svc.db.get_latest_plan_review_for_plan(root, "wip/hide/plan.md", 2)
    assert latest is not None and latest["review_task_id"] == rt_failed
    assert _verdict(svc, plan_repo, plan) == "review_not_converged"


def test_adding_end_marker_only_keeps_part2_with_norm_hash(tmp_path: Path) -> None:
    """只补一行第 1 部分结束标记：存了整份正文指纹的第 2 部分收敛记录还算数，没存的要重审。"""
    svc, _repo, plan_repo = _dual_service(tmp_path)
    plan = plan_repo / "wip/marker/plan.md"
    plan.parent.mkdir(parents=True)
    full = _triple_plan_text()
    plan.write_text(full.replace(END_LINE, ""), encoding="utf-8")
    rt2, _ = _record_plan_review_round(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2)
    svc.db.set_plan_gate_scheme("triple")
    plan.write_text(full, encoding="utf-8")
    _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1)
    assert _verdict(svc, plan_repo, plan) is None
    with svc.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET body_norm_sha256=NULL WHERE review_task_id=?", (rt2,))
    assert _verdict(svc, plan_repo, plan) == "body_changed_after_review"


def test_apply_blocks_converged_part2_when_latest_part1_not_converged(tmp_path: Path) -> None:
    """启用前第 2 部分已收敛、旧第 1 部分未收敛的老计划（T32g 1A）照旧放行；
    一旦进入 triple 第 1 部分且未收敛（或启用后新建计划如此），照旧拦在 part1_not_converged。"""
    svc, _repo, plan_repo = _dual_service(tmp_path)
    plan = _write_triple_plan(plan_repo / "wip/p1bad/plan.md")
    _record_plan_review_round(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1)
    _record_plan_review_round(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1, converged=False)
    _record_plan_review_round(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2)
    assert _verdict(svc, plan_repo, plan) is None
    svc.db.set_plan_gate_scheme("triple")
    # 启用前已在途、未进过 triple 第 1 部分：照旧放行。
    assert _verdict(svc, plan_repo, plan) is None
    # 一旦进入 triple 审第 1 部分且未收敛：即便第 2 部分已收敛，也拦在 part1_not_converged；
    # 之后第 1 部分再改过，按指纹核对拦在 part1_changed_after_review。
    _record_review_row(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1, status="not_converged")
    assert _verdict(svc, plan_repo, plan) == "part1_not_converged"
    _write_triple_plan(plan, front="第 1 部分改过了。")
    assert _verdict(svc, plan_repo, plan) == "part1_changed_after_review"


def test_repeat_enable_keeps_enabled_at_and_still_blocks_rejected_new_plan(tmp_path: Path) -> None:
    """T32g：重复执行启用命令（含换 --shared-dict）不冲掉启用时间，启用后新建且曾被退回的新计划仍被拦。"""
    from agent_broker import plan_submission as ps
    from agent_broker.config import PlanReviewSettings
    from agent_broker.plan_review import is_pre_enable_in_flight_plan, triple_enabled_at

    svc, repo, plan_repo = _dual_service(tmp_path)
    t0 = time.time()
    svc.db.set_plan_gate_settings(enabled=True, review_scheme="triple", now=t0)
    with svc.db.readonly() as conn:
        assert triple_enabled_at(conn) == t0

    plan = _write_triple_plan(plan_repo / "wip/repeat_new/plan.md")
    root = str(plan_repo.resolve())
    rel = "wip/repeat_new/plan.md"

    # 启用后新建计划没审第 1 部分就送第 2 部分，被退回并留下 status='part1_not_passed' 记录。
    _record_review_row(
        svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2, status="part1_not_passed"
    )

    # 重复执行 enable（含换 shared_dict）与 set-scheme triple：初次启用时间点保持不变。
    alt_dict = tmp_path / "alt_rule_dictionary.md"
    alt_dict.write_text("# alt dict\n", encoding="utf-8")
    svc.db.set_plan_gate_settings(
        enabled=True,
        shared_rule_dictionary_path=str(alt_dict),
        review_scheme="triple",
        now=t0 + 100.0,
    )
    svc.db.set_plan_gate_scheme("triple", now=t0 + 200.0)

    with svc.db.readonly() as conn:
        assert triple_enabled_at(conn) == t0
        assert is_pre_enable_in_flight_plan(conn, root, rel) is False

    # 合入仍拦在 part1_not_reviewed，再送第 2 部分仍退回 part1_not_passed。
    assert _verdict(svc, plan_repo, plan) == "part1_not_reviewed"
    rt_p2, turn_p2 = _record_review_row(
        svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2, status="pending"
    )
    task, turn = svc.db.get_task_and_turn(rt_p2, turn_p2)
    pr_row = svc.db.get_plan_review(rt_p2, turn_p2)
    assert pr_row is not None
    gate_res = ps.gate_submission(svc.db, task=task, turn=turn, pr=pr_row, settings=PlanReviewSettings())
    assert (gate_res.ok, gate_res.status) == (False, "part1_not_passed")


def test_fallback_to_legacy_and_reenable_still_blocks_rejected_new_plan(tmp_path: Path) -> None:
    """T32g：先退回 legacy 再重新打开 triple，之前仅留下 part1_not_passed / precheck_rejected 的新计划仍被拦。"""
    from agent_broker import plan_submission as ps
    from agent_broker.config import PlanReviewSettings
    from agent_broker.plan_review import is_pre_enable_in_flight_plan, triple_enabled_at

    svc, _repo, plan_repo = _dual_service(tmp_path)
    root = str(plan_repo.resolve())
    t1 = time.time() - 60.0
    svc.db.set_plan_gate_settings(enabled=True, review_scheme="triple", now=t1)

    plan_a = _write_triple_plan(plan_repo / "wip/rej_p2/plan.md")
    plan_b = _write_triple_plan(plan_repo / "wip/rej_precheck/plan.md")
    rt_a, _ = _record_review_row(
        svc, plan_path=plan_a, base_repo_root=plan_repo, plan_part=2, status="part1_not_passed"
    )
    rt_b, _ = _record_review_row(
        svc, plan_path=plan_b, base_repo_root=plan_repo, plan_part=1, status="precheck_rejected"
    )
    # 模拟该退回记录发生在稍早时间，且把 plan_b 的 scheme 置为 legacy 验证状态过滤本身独立生效。
    t2 = t1 + 10.0
    with svc.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET created_at=? WHERE review_task_id=?", (t2, rt_a))
        conn.execute(
            "UPDATE plan_reviews SET created_at=?, scheme='legacy' WHERE review_task_id=?",
            (t2, rt_b),
        )

    # 先退回 legacy，再在更晚的 t4 重新启用 triple：此时 t2 < enabled_at。
    t3 = t1 + 20.0
    t4 = t1 + 30.0
    svc.db.set_plan_gate_scheme("legacy", now=t3)
    svc.db.set_plan_gate_settings(enabled=True, review_scheme="triple", now=t4)

    with svc.db.readonly() as conn:
        assert triple_enabled_at(conn) == t4
        assert is_pre_enable_in_flight_plan(conn, root, "wip/rej_p2/plan.md") is False
        assert is_pre_enable_in_flight_plan(conn, root, "wip/rej_precheck/plan.md") is False

    for plan in (plan_a, plan_b):
        assert _verdict(svc, plan_repo, plan) == "part1_not_reviewed"
        rt_p2, turn_p2 = _record_review_row(
            svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2, status="pending"
        )
        task, turn = svc.db.get_task_and_turn(rt_p2, turn_p2)
        pr_row = svc.db.get_plan_review(rt_p2, turn_p2)
        assert pr_row is not None
        gate_res = ps.gate_submission(svc.db, task=task, turn=turn, pr=pr_row, settings=PlanReviewSettings())
        assert (gate_res.ok, gate_res.status) == (False, "part1_not_passed")


@pytest.mark.parametrize(
    "unrun_status",
    ["pending", "cancelled", "failed", "plan_file_missing", "invalid_declaration"],
)
def test_fallback_to_legacy_and_reenable_still_blocks_new_plan_with_non_outcome_part2_row(
    unrun_status: str, tmp_path: Path
) -> None:
    """退回 legacy 再重开 triple 后，启用后新建且仅留下未出结果的第 2 部分记录的新计划仍被拦。"""
    from agent_broker import plan_submission as ps
    from agent_broker.config import PlanReviewSettings
    from agent_broker.plan_review import is_pre_enable_in_flight_plan, triple_enabled_at

    svc, _repo, plan_repo = _dual_service(tmp_path)
    root = str(plan_repo.resolve())
    t1 = time.time() - 60.0
    svc.db.set_plan_gate_settings(enabled=True, review_scheme="triple", now=t1)

    rel = f"wip/unrun_{unrun_status}/plan.md"
    plan = _write_triple_plan(plan_repo / rel)
    rt_unrun, _ = _record_review_row(
        svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2, status=unrun_status
    )
    t2 = t1 + 10.0
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET created_at=?, scheme='legacy' WHERE review_task_id=?",
            (t2, rt_unrun),
        )

    # 先退回 legacy，再在更晚的 t4 重新启用 triple（t2 < t4）。
    svc.db.set_plan_gate_scheme("legacy", now=t1 + 20.0)
    t4 = t1 + 30.0
    svc.db.set_plan_gate_settings(enabled=True, review_scheme="triple", now=t4)

    with svc.db.readonly() as conn:
        assert triple_enabled_at(conn) == t4
        assert is_pre_enable_in_flight_plan(conn, root, rel) is False

    # 合入与再次送审第 2 部分都仍被拦。
    assert _verdict(svc, plan_repo, plan) == "part1_not_reviewed"
    rt_p2, turn_p2 = _record_review_row(
        svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2, status="pending"
    )
    task, turn = svc.db.get_task_and_turn(rt_p2, turn_p2)
    pr_row = svc.db.get_plan_review(rt_p2, turn_p2)
    assert pr_row is not None
    gate_res = ps.gate_submission(svc.db, task=task, turn=turn, pr=pr_row, settings=PlanReviewSettings())
    assert (gate_res.ok, gate_res.status) == (False, "part1_not_passed")


def test_pre_enable_plan_stays_allowed_after_part1_precheck_rejection_but_blocks_after_real_verdict(
    tmp_path: Path,
) -> None:
    """启用前已在做的老计划：第 1 部分送审被程序当场退回后，送第 2 部分和合入仍照旧放行；
    一旦真审出结果且没通过（not_converged / needs_user），送第 2 部分和合入都拦。"""
    from agent_broker import plan_submission as ps
    from agent_broker import user_quotes as uq
    from agent_broker.config import PlanReviewSettings
    from agent_broker.plan_review import is_pre_enable_in_flight_plan

    svc, repo, plan_repo = _dual_service(tmp_path)
    root = str(plan_repo.resolve())
    rel = "wip/old_precheck_reject/plan.md"
    plan = _write_triple_plan(plan_repo / rel)
    _record_plan_review_round(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2)

    svc.db.set_plan_gate_scheme("triple")
    assert _verdict(svc, plan_repo, plan) is None

    # 启用后送审一次第 1 部分，被程序当场退回（未派任何模型，行上已写 scheme='triple'）。
    rt_rej, _ = _record_review_row(
        svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1, status="precheck_rejected"
    )
    assert _review_row_scheme(svc, rt_rej) == "triple"

    # 仍算启用前已在途：plan-review status 标明放行、合入照旧放行、再送第 2 部分照旧放行。
    with svc.db.readonly() as conn:
        assert is_pre_enable_in_flight_plan(conn, root, rel) is True
        overview = uq.status_overview(conn, plan=str(plan))
    part1_entry = next(p for p in overview["parts"] if p["part"] == 1)
    assert part1_entry.get("pre_enable_in_flight") is True
    assert any("启用前已在做，照旧放行" in line for line in overview["lines"])

    assert _verdict(svc, plan_repo, plan) is None
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(plan)]
    )
    assert res["status"] == "applied"

    rt_p2, turn_p2 = _record_review_row(
        svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2, status="pending"
    )
    task, turn = svc.db.get_task_and_turn(rt_p2, turn_p2)
    pr_row = svc.db.get_plan_review(rt_p2, turn_p2)
    assert pr_row is not None
    gate_ok = ps.gate_submission(svc.db, task=task, turn=turn, pr=pr_row, settings=PlanReviewSettings())
    assert gate_ok.ok is True and gate_ok.detail.get("pre_enable_in_flight") is True

    # 新一轮第 2 部分收敛后，仍照旧放行；一旦第 1 部分真审出结果且没通过（not_converged），
    # 不再算启用前已在途，送第 2 部分和合入都被拦。
    _record_plan_review_round(svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2)
    assert _verdict(svc, plan_repo, plan) is None

    _record_review_row(
        svc, plan_path=plan, base_repo_root=plan_repo, plan_part=1, status="not_converged"
    )
    with svc.db.readonly() as conn:
        assert is_pre_enable_in_flight_plan(conn, root, rel) is False
        overview2 = uq.status_overview(conn, plan=str(plan))
    assert not any("启用前已在做，照旧放行" in line for line in overview2["lines"])
    assert _verdict(svc, plan_repo, plan) == "part1_not_converged"

    rt_p2b, turn_p2b = _record_review_row(
        svc, plan_path=plan, base_repo_root=plan_repo, plan_part=2, status="pending"
    )
    task2, turn2 = svc.db.get_task_and_turn(rt_p2b, turn_p2b)
    pr_row2 = svc.db.get_plan_review(rt_p2b, turn_p2b)
    assert pr_row2 is not None
    gate_block = ps.gate_submission(svc.db, task=task2, turn=turn2, pr=pr_row2, settings=PlanReviewSettings())
    assert (gate_block.ok, gate_block.status) == (False, "part1_not_passed")


# ---------------------------------------------------------------------------
# T35c：合入检查按步放行与按步失效
# ---------------------------------------------------------------------------


def _t35c_main_plan_text(
    *,
    step1: str = "解析请求。输入：原始请求。输出：结构化对象。",
    step2: str = "落库写回。输入：结构化对象。输出：提交结果。",
) -> str:
    return (
        "# 拆步测试计划\n\n"
        "状态：审核中。\n\n"
        "## 第 1 部分：目的、方向、逻辑步骤\n\n"
        "### 目的\n验证按逻辑步骤拆开后的合入检查。\n\n"
        "### 逻辑步骤\n"
        f"1. **步骤一**：{step1}\n"
        f"2. **步骤二**：{step2}\n\n"
        "### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）\n"
        "- **P1** 评审 ｜ 按步拆开，审过定住。 ｜ 例：改步一不动步二。 ｜ 冲突：无。\n\n"
        "<!-- plan-part1-end -->\n\n"
        "## 第 2 部分\n技术细节见各步骤文件。\n\n"
        f"{PLAN_BODY_END_MARKER}\n"
        "## 评审记录\n初始。\n"
    )


def _write_t35c_step(
    plan_repo: Path,
    rel_path: str,
    *,
    main_rel: str | None,
    step_id: str | None,
    body: str = "具体实现细节。",
    with_marker: bool = True,
) -> Path:
    lines: list[str] = []
    if main_rel is not None:
        lines.append(f"主计划：{main_rel}")
    if step_id is not None:
        lines.append(f"逻辑步骤：{step_id}")
    lines.extend(["", f"# 步骤 {step_id or 'x'} 细节", body, ""])
    text = "\n".join(lines)
    if with_marker:
        text += f"{PLAN_BODY_END_MARKER}\n## 评审记录\n初始。\n"
    p = plan_repo / rel_path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_t35c_step_detail_step1_passes_without_step2_and_step_edit_isolated(tmp_path: Path) -> None:
    """第 1 步过审即可合入（第 2 步未写不拦）；plan_paths/note/计划路径：都一致；改某步细节只拦该步。"""
    svc, repo, plan_repo = _triple_service(tmp_path)
    main_rel = "wip/demo/plan.md"
    main_plan = plan_repo / main_rel
    main_plan.parent.mkdir(parents=True, exist_ok=True)
    main_plan.write_text(_t35c_main_plan_text(), encoding="utf-8")

    # 只写第 1 步细节，第 2 步细节文件压根不写
    step1 = _write_t35c_step(
        plan_repo, "wip/demo/plan_steps/s1.md", main_rel=main_rel, step_id="1", body="步骤一实现。"
    )

    # 主计划第 1 部分未审过 -> 拦 part1_not_reviewed
    assert _verdict(svc, plan_repo, step1) == "part1_not_reviewed"

    # 主计划第 1 部分通过、第 1 步未审 -> 拦 part2_not_reviewed
    _record_review_row(svc, plan_path=main_plan, base_repo_root=plan_repo, plan_part=1)
    assert _verdict(svc, plan_repo, step1) == "part2_not_reviewed"

    # 第 1 步细节第 2 部分收敛 -> 第 2 步未写不拦，三种声明来源都直接合入放行
    _record_review_row(svc, plan_path=step1, base_repo_root=plan_repo, plan_part=2)
    assert _verdict(svc, plan_repo, step1) is None

    # 1) formal plan_paths
    tid1, sha1, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('s1-formal')\n"})
    res1 = svc.worktree_action(
        tid1, "apply", expected_patch_sha256=sha1, require_review_match=False, plan_paths=[str(step1)]
    )
    assert res1["status"] == "applied"
    _commit_all(repo)

    # 2) note plan=<path>
    tid2, sha2, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('s1-note')\n"})
    res2 = svc.worktree_action(
        tid2, "apply", expected_patch_sha256=sha2, require_review_match=False, note=f"plan={step1}"
    )
    assert res2["status"] == "applied"
    _commit_all(repo)

    # 3) 任务书固定行 `计划路径：`（派 implement 活不拦，合入自动认单步文件）
    tid3, sha3, _ = _create_completed_write_task(
        svc,
        repo,
        {"src/app.py": "print('s1-prompt')\n"},
        prompt=f"计划路径：{step1}\n按步骤一实现。",
    )
    res3 = svc.worktree_action(tid3, "apply", expected_patch_sha256=sha3, require_review_match=False)
    assert res3["status"] == "applied"
    _commit_all(repo)

    # 补写第 2 步并收敛，然后只改第 1 步细节正文：只拦第 1 步，第 2 步照旧放行
    step2 = _write_t35c_step(
        plan_repo, "wip/demo/plan_steps/s2.md", main_rel=main_rel, step_id="2", body="步骤二实现。"
    )
    _record_review_row(svc, plan_path=step2, base_repo_root=plan_repo, plan_part=2)
    _write_t35c_step(
        plan_repo, "wip/demo/plan_steps/s1.md", main_rel=main_rel, step_id="1", body="步骤一实现（已改）。"
    )
    assert _verdict(svc, plan_repo, step1) == "body_changed_after_review"
    assert _verdict(svc, plan_repo, step2) is None

    tid4, sha4, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('s2-ok')\n"})
    res4 = svc.worktree_action(
        tid4, "apply", expected_patch_sha256=sha4, require_review_match=False, plan_paths=[str(step2)]
    )
    assert res4["status"] == "applied"


def test_t35c_step_detail_part1_step_change_invalidates_only_affected_step(tmp_path: Path) -> None:
    """改第 1 部分某步并重过第 1 部分后，只拦受影响步骤（part1_step_changed_after_review），未改步骤定住放行。"""
    svc, repo, plan_repo = _triple_service(tmp_path)
    main_rel = "wip/demo/plan.md"
    main_plan = plan_repo / main_rel
    main_plan.parent.mkdir(parents=True, exist_ok=True)
    main_plan.write_text(_t35c_main_plan_text(), encoding="utf-8")

    step1 = _write_t35c_step(plan_repo, "wip/demo/plan_steps/s1.md", main_rel=main_rel, step_id="1")
    step2 = _write_t35c_step(plan_repo, "wip/demo/plan_steps/s2.md", main_rel=main_rel, step_id="2")

    _record_review_row(svc, plan_path=main_plan, base_repo_root=plan_repo, plan_part=1)
    _record_review_row(svc, plan_path=step1, base_repo_root=plan_repo, plan_part=2)
    _record_review_row(svc, plan_path=step2, base_repo_root=plan_repo, plan_part=2)
    assert _verdict(svc, plan_repo, step1) is None
    assert _verdict(svc, plan_repo, step2) is None

    # 改主计划第 1 部分的步骤一（步骤二原文不动），重审第 1 部分之前两边都拦在 part1_changed_after_review
    main_plan.write_text(
        _t35c_main_plan_text(step1="解析请求并校验签名。输入：原始请求。输出：已验签对象。"),
        encoding="utf-8",
    )
    assert _verdict(svc, plan_repo, step1) == "part1_changed_after_review"
    assert _verdict(svc, plan_repo, step2) == "part1_changed_after_review"

    # 重过主计划第 1 部分后：只拦步骤一（part1_step_changed_after_review），步骤二照旧放行
    _record_review_row(svc, plan_path=main_plan, base_repo_root=plan_repo, plan_part=1)
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    code1, msg1 = _apply_reject_code(svc, tid, sha, step1)
    assert code1 == "part1_step_changed_after_review"
    assert main_rel in msg1 and "1" in msg1

    # 步骤二没有受影响，直接合入成功
    res2 = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(step2)]
    )
    assert res2["status"] == "applied"
    _commit_all(repo)

    # 重审步骤一第 2 部分并收敛后，步骤一重新放行
    _record_review_row(svc, plan_path=step1, base_repo_root=plan_repo, plan_part=2)
    tid2, sha2, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v3')\n"})
    res1 = svc.worktree_action(
        tid2, "apply", expected_patch_sha256=sha2, require_review_match=False, plan_paths=[str(step1)]
    )
    assert res1["status"] == "applied"


def test_t35c_step_detail_empty_part1_sha256_invalid_header_pre_enable_and_whole_plan(
    tmp_path: Path,
) -> None:
    """覆盖 part1_sha256 为空拦下、单步头非法拦下、启用前在途旧主计划放行、已整份通过的旧计划原样放行。"""
    svc, repo, plan_repo = _dual_service(tmp_path)
    main_rel = "wip/demo/plan.md"
    main_plan = plan_repo / main_rel
    main_plan.parent.mkdir(parents=True, exist_ok=True)
    main_plan.write_text(_t35c_main_plan_text(), encoding="utf-8")

    # 1. 启用前已在途的旧主计划 + 已整份通过的旧计划（无两行头）
    old_whole = _write_triple_plan(plan_repo / "wip/whole_old/plan.md")
    _record_plan_review_round(svc, plan_path=old_whole, base_repo_root=plan_repo, plan_part=2)
    old_main_rel = "wip/old_main/plan.md"
    old_main = plan_repo / old_main_rel
    old_main.parent.mkdir(parents=True, exist_ok=True)
    old_main.write_text(_t35c_main_plan_text(), encoding="utf-8")
    _record_plan_review_round(svc, plan_path=old_main, base_repo_root=plan_repo, plan_part=2, converged=False)

    svc.db.set_plan_gate_scheme("triple")

    # 已整份通过的旧计划（哪怕 part1_sha256 为空）原样放行
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET part1_sha256=NULL WHERE plan_rel_path=?",
            ("wip/whole_old/plan.md",),
        )
    assert _verdict(svc, plan_repo, old_whole) is None

    # 启用前已在途的旧主计划，其单步细节收敛后不倒追主计划第 1 部分，照旧放行
    old_step1 = _write_t35c_step(
        plan_repo, "wip/old_main/plan_steps/s1.md", main_rel=old_main_rel, step_id="1"
    )
    _record_review_row(svc, plan_path=old_step1, base_repo_root=plan_repo, plan_part=2)
    assert _verdict(svc, plan_repo, old_step1) is None

    # 2. 新主计划第 1 部分通过 + 单步第 2 部分收敛，但 part1_sha256 为空（NULL 或空串）-> 拦 part1_step_changed_after_review
    _record_review_row(svc, plan_path=main_plan, base_repo_root=plan_repo, plan_part=1)
    step1 = _write_t35c_step(plan_repo, "wip/demo/plan_steps/s1.md", main_rel=main_rel, step_id="1")
    rt_s1, _ = _record_review_row(svc, plan_path=step1, base_repo_root=plan_repo, plan_part=2)
    assert _verdict(svc, plan_repo, step1) is None
    for empty_val in (None, ""):
        with svc.db.immediate() as conn:
            conn.execute(
                "UPDATE plan_reviews SET part1_sha256=? WHERE review_task_id=?",
                (empty_val, rt_s1),
            )
        assert _verdict(svc, plan_repo, step1) == "part1_step_changed_after_review"

    # 3. 单步头非法（缺行、主计划不存在、步骤不存在）一律拦 invalid_step_detail
    bad_no_step = _write_t35c_step(
        plan_repo, "wip/demo/plan_steps/bad_no_step.md", main_rel=main_rel, step_id=None
    )
    bad_no_main = _write_t35c_step(
        plan_repo, "wip/demo/plan_steps/bad_no_main.md", main_rel=None, step_id="1"
    )
    bad_missing_main = _write_t35c_step(
        plan_repo, "wip/demo/plan_steps/bad_missing_main.md", main_rel="wip/demo/missing.md", step_id="1"
    )
    bad_missing_step = _write_t35c_step(
        plan_repo, "wip/demo/plan_steps/bad_missing_step.md", main_rel=main_rel, step_id="99"
    )
    for bad in (bad_no_step, bad_no_main, bad_missing_main, bad_missing_step):
        assert _verdict(svc, plan_repo, bad) == "invalid_step_detail"

    # 4. 真合入一次已整份通过的旧计划，确认端到端通过
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('whole')\n"})
    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(old_whole)]
    )
    assert res["status"] == "applied"


def test_small_edit_apply_step_and_whole_parity_and_analytics_clean(tmp_path: Path) -> None:
    """步骤 2（T2.1）：small-edit 后单步/整份第 2 部分差异合入、二次改动再拦、提示更新与 analytics 无污染。"""
    from agent_broker import analytics
    from agent_broker import user_quotes as uq

    svc, repo, plan_repo = _triple_service(tmp_path)
    main_rel = "wip/demo/plan.md"
    main_plan = plan_repo / main_rel
    main_plan.parent.mkdir(parents=True, exist_ok=True)
    main_plan.write_text(_t35c_main_plan_text(), encoding="utf-8")

    step1 = _write_t35c_step(plan_repo, "wip/demo/plan_steps/s1.md", main_rel=main_rel, step_id="1")
    step2 = _write_t35c_step(plan_repo, "wip/demo/plan_steps/s2.md", main_rel=main_rel, step_id="2")

    # 主计划第 1 部分通过；单步 step1、step2 与整份主计划第 2 部分均收敛
    _record_review_row(svc, plan_path=main_plan, base_repo_root=plan_repo, plan_part=1)
    _record_review_row(svc, plan_path=step1, base_repo_root=plan_repo, plan_part=2)
    _record_review_row(svc, plan_path=step2, base_repo_root=plan_repo, plan_part=2)
    _record_review_row(svc, plan_path=main_plan, base_repo_root=plan_repo, plan_part=2)

    with svc.db.readonly() as conn:
        schema = analytics.SchemaInfo(conn)
        triple_before = analytics.extract_triple_rounds(conn, schema)
        gates_before = analytics.compute_plan_gates(conn, schema, since=0.0, until=time.time() + 3600.0)
        pr_count_before = conn.execute("SELECT COUNT(*) FROM plan_reviews").fetchone()[0]

    # 1) 只改主计划第 1 部分目的（不改步骤一/二原文）：未登记前 apply 拦 part1_changed_after_review 且提示带 small-edit 与条件第 2 部分提示
    main_plan.write_text(
        _t35c_main_plan_text().replace("验证按逻辑步骤拆开后的合入检查。", "微调目的表述。"),
        encoding="utf-8",
    )
    tid1, sha1, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('se1')\n"})
    code_pre, msg_pre = _apply_reject_code(svc, tid1, sha1, step1)
    assert code_pre == "part1_changed_after_review"
    assert "agent-broker plan-review small-edit" in msg_pre
    assert "若第 1 部分曾通过审核" in msg_pre
    assert "its basis changed" not in msg_pre
    assert "if affected" in msg_pre or "若受影响" in msg_pre

    # 2) 登记 small-edit 后：
    #    - 单步未改步骤（step1, step2）自动恢复放行并成功合入；
    #    - 登记前已审过的整份第 2 部分仍报 body_changed_after_review（与 status 一致）
    env = uq.QuoteEnv(now=time.time())
    reg1 = uq.small_edit(
        svc.db, env,
        plan_repo_root=str(plan_repo.resolve()),
        plan_rel_path=main_rel,
        plan_path=main_plan,
        quote="目的微调免重审第 1 部分",
    )
    assert reg1.outcome == uq.OUTCOME_REGISTERED
    assert _verdict(svc, plan_repo, step1) is None
    assert _verdict(svc, plan_repo, step2) is None
    assert _verdict(svc, plan_repo, main_plan) == "body_changed_after_review"

    with svc.db.readonly() as conn:
        ov = uq.status_overview(conn, plan=str(main_plan))
    p1_ov = next(p for p in ov["parts"] if p["part"] == 1)
    p2_ov = next(p for p in ov["parts"] if p["part"] == 2)
    assert p1_ov["state"] == "passed" and p2_ov["state"] == "changed"

    res1 = svc.worktree_action(
        tid1, "apply", expected_patch_sha256=sha1, require_review_match=False, plan_paths=[str(step1)]
    )
    assert res1["status"] == "applied"
    _commit_all(repo)

    # 3) 登记后重审整份第 2 部分收敛 -> 整份计划合入放行
    _record_review_row(svc, plan_path=main_plan, base_repo_root=plan_repo, plan_part=2)
    tid2, sha2, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('se2-whole')\n"})
    res2 = svc.worktree_action(
        tid2, "apply", expected_patch_sha256=sha2, require_review_match=False, plan_paths=[str(main_plan)]
    )
    assert res2["status"] == "applied"
    _commit_all(repo)

    # 4) 改主计划第 1 部分步骤一原文（步骤二不动）并登记 small-edit：
    #    步骤二照旧放行，步骤一仍报 part1_step_changed_after_review
    main_plan.write_text(
        _t35c_main_plan_text(step1="解析请求并校验签名。输入：原始请求。输出：验签对象。"),
        encoding="utf-8",
    )
    assert _verdict(svc, plan_repo, step2) == "part1_changed_after_review"
    reg2 = uq.small_edit(
        svc.db, env,
        plan_repo_root=str(plan_repo.resolve()),
        plan_rel_path=main_rel,
        plan_path=main_plan,
        quote="步骤一加验签免重审第 1 部分",
    )
    assert reg2.outcome == uq.OUTCOME_REGISTERED
    assert _verdict(svc, plan_repo, step2) is None
    assert _verdict(svc, plan_repo, step1) == "part1_step_changed_after_review"

    # 5) 二次改动第 1 部分未登记 -> apply 再报 part1_changed_after_review
    main_plan.write_text(
        _t35c_main_plan_text(step1="解析请求并校验签名（再次微调）。"),
        encoding="utf-8",
    )
    assert _verdict(svc, plan_repo, step2) == "part1_changed_after_review"

    # 6) analytics 与 plan_reviews 不受 small_edit 污染（仅多出上面显式记录的第 2 部分 1 行，无任何第 1 部分假行）
    with svc.db.readonly() as conn:
        schema = analytics.SchemaInfo(conn)
        triple_after = analytics.extract_triple_rounds(conn, schema)
        gates_after = analytics.compute_plan_gates(conn, schema, since=0.0, until=time.time() + 3600.0)
        pr_count_after = conn.execute("SELECT COUNT(*) FROM plan_reviews").fetchone()[0]
    assert triple_after == triple_before
    assert gates_after["plan_reviews"]["total_rounds"] == gates_before["plan_reviews"]["total_rounds"] + 1
    assert pr_count_after == pr_count_before + 1


