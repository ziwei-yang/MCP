"""T12 tests: hook-side apply plan gate, precheck parity, budgets, fast path, and client_pids."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from typing import Any

import pytest
import yaml

from agent_broker.config import DEFAULT_CONFIG_YAML
from agent_broker.db import BrokerDB
from agent_broker.git_ops import (
    capture_immutable_artifact,
    create_worktree,
    inspect_repo_baseline,
)
from agent_broker.models import AttemptStatus, QuotaSnapshot, ReviewVerdict, WindowUsage
from agent_broker.plan_review import (
    MALFORMED_PLAN_DECLARATION_CODE,
    PLAN_BODY_END_MARKER,
    PlanReviewSettlement,
    build_plan_review_binding,
)
import agent_broker.principle_hook as ph
from agent_broker.principle_hook import handle_hook
from agent_broker.proc import compute_cred_fingerprint
from agent_broker.runner import BrokerService

HOOK_SCRIPT = str(Path(ph.__file__).resolve())
AGY_PRE_ALLOW = '{"decision":"allow"}\n'


# ---------------------------------------------------------------------------
# Helpers (strictly isolated in tmp_path)
# ---------------------------------------------------------------------------


def _sha16(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def _sample_rule_dict_text() -> str:
    cfg = {
        "version": 1,
        "fresh_calls": 50,
        "notes": {"block": "blocked", "stop": "stop", "danger": "danger"},
        "edit_code": {
            "code_exts": [".py", ".sh", ".cpp", ".ts"],
            "code_names": ["Makefile", "Dockerfile"],
            "config_exts": [".yaml", ".yml", ".json", ".toml"],
            "draft_dirs": ["wip", "issues"],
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


def _install_repo_dictionary(repo: Path, *, commit: bool = True) -> Path:
    rules_dir = repo / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    dict_path = rules_dir / "rule_dictionary.md"
    dict_path.write_text(_sample_rule_dict_text(), encoding="utf-8")
    (repo / "AGENTS.md").write_text(
        '# Rules\n<!-- rule-dict:index:start src="rules/rule_dictionary.md" -->\n<!-- rule-dict:index:end -->\n',
        encoding="utf-8",
    )
    if commit:
        subprocess.run(["git", "add", "AGENTS.md", "rules/rule_dictionary.md"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add rule dictionary"], cwd=repo, check=True)
    return dict_path


def _init_repo(path: Path, *, files: dict[str, str] | None = None, with_dict: bool = True) -> Path:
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
        _install_repo_dictionary(path, commit=True)
    return path


def _write_plan(
    path: Path,
    body: str = "# Plan\n\n## Part 1\nLogic.\n\n## Part 2\nDetails.\n",
    *,
    with_marker: bool = True,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if with_marker:
        path.write_text(f"{body}{PLAN_BODY_END_MARKER}\n## 评审记录\n初始。\n", encoding="utf-8")
    else:
        path.write_text(body, encoding="utf-8")
    return path


def _make_service(
    tmp_path: Path,
    *,
    enabled: bool = True,
    shared_dict_path: str | None = None,
) -> tuple[BrokerService, Path]:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(yaml.safe_dump(yaml.safe_load(DEFAULT_CONFIG_YAML), sort_keys=False), encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    state_dir = tmp_path / "state"
    svc = BrokerService(config_path=cfg_path, state_dir=state_dir)
    svc.db.set_plan_gate_settings(enabled=enabled, shared_rule_dictionary_path=shared_dict_path)
    cfg, _ = svc.load_config()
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
    return svc, state_dir


def _create_completed_write_task(
    svc: BrokerService,
    repo: Path,
    edits: dict[str, str | None],
    *,
    prompt: str = "implement change",
    extra_turns: list[str] | None = None,
) -> tuple[str, str, Path]:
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

    cfg = svc.db.get_published_config()
    assert cfg is not None

    # Turn 1
    if not extra_turns:
        for rel, content in edits.items():
            target = wt / rel
            if content is None:
                if target.exists() or target.is_symlink():
                    target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
    art1 = capture_immutable_artifact(wt, base.base_oid, svc.state_dir / "artifacts" / f"{tid}_t1")
    claim = svc.db.claim_attempt(cfg, tid, 1, 100, "s0")
    assert claim.claimed and claim.attempt_id
    svc.db.cas_start_running(claim.attempt_id, 101, "w0", 900)
    svc.db.cas_complete_attempt(
        claim.attempt_id,
        status=AttemptStatus.COMPLETED,
        summary={"ok": True},
        session_id=f"sess-{tid}",
        patch_sha256=art1.patch_sha256,
        artifact_dir=str(art1.artifact_dir),
        worktree_path=str(wt),
    )
    last_sha = art1.patch_sha256

    if extra_turns:
        for idx, next_prompt in enumerate(extra_turns, start=2):
            svc.db.reply_task(tid, idx - 1, next_prompt)
            if idx == len(extra_turns) + 1:
                for rel, content in edits.items():
                    target = wt / rel
                    if content is None:
                        if target.exists() or target.is_symlink():
                            target.unlink()
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(content, encoding="utf-8")
            art_n = capture_immutable_artifact(wt, base.base_oid, svc.state_dir / "artifacts" / f"{tid}_t{idx}")
            c_n = svc.db.claim_attempt(cfg, tid, idx, 100 + idx, f"s{idx}")
            assert c_n.claimed and c_n.attempt_id
            svc.db.cas_start_running(c_n.attempt_id, 200 + idx, f"w{idx}", 900)
            svc.db.cas_complete_attempt(
                c_n.attempt_id,
                status=AttemptStatus.COMPLETED,
                summary={"ok": True},
                session_id=f"sess-{tid}",
                patch_sha256=art_n.patch_sha256,
                artifact_dir=str(art_n.artifact_dir),
                worktree_path=str(wt),
            )
            last_sha = art_n.patch_sha256

    return tid, last_sha, wt


def _record_converged_part2(svc: BrokerService, *, plan_path: Path, plan_repo: Path) -> str:
    binding = build_plan_review_binding(str(plan_path), 2, base_repo_root=plan_repo)
    base = inspect_repo_baseline(plan_repo, require_clean=False)
    tid, turn_id = svc.db.create_task(
        role="plan_review",
        mode="read_only",
        prompt="review part 2",
        repo_root=str(base.repo_root),
        workdir=str(base.repo_root),
        target_branch=base.target_branch,
        base_oid=base.base_oid,
        plan_review=binding,
    )
    cfg = svc.db.get_published_config()
    assert cfg is not None
    c = svc.db.claim_attempt(cfg, tid, turn_id, 300, "r0")
    assert c.claimed and c.attempt_id
    svc.db.cas_start_running(c.attempt_id, 301, "rw0", 900)
    settlement = PlanReviewSettlement(
        review_mode="dual",
        single_lane_reason=None,
        status="converged",
        converged=True,
        reason="converged",
        completed_body_sha256=binding.body_sha256,
        completed_has_marker=binding.has_marker,
        lanes=({"worker_id": "codex", "status": "completed", "valid": True, "converged": True, "p0": 0, "p1": 0, "p2": 0},),
    )
    svc.db.cas_complete_attempt(
        c.attempt_id,
        status=AttemptStatus.COMPLETED,
        summary={"plan_review": settlement.to_summary_dict()},
        plan_review_settlement=settlement,
    )
    return tid


def _cl_apply_payload(
    *,
    tool_name: str = "mcp__agent-broker__worktree_action",
    sid: str = "cl-sess-1",
    cwd: Path | str | None = None,
    **tool_input: Any,
) -> str:
    payload: dict[str, Any] = {
        "session_id": sid,
        "tool_name": tool_name,
        "tool_input": tool_input,
    }
    if cwd is not None:
        payload["cwd"] = str(cwd)
    return json.dumps(payload)


def _agy_apply_payload(
    *,
    direct: bool = False,
    stringify_outer: bool = False,
    conv: str = "agy-conv-1",
    cwd: Path | str | None = None,
    **args: Any,
) -> str:
    if direct:
        tc_args: Any = json.dumps(args) if stringify_outer else args
        tc = {"id": "tc-1", "name": "worktree_action", "args": tc_args}
    else:
        inner: Any = json.dumps(args) if stringify_outer else args
        tc = {
            "id": "tc-1",
            "name": "call_mcp_tool",
            "args": {
                "ServerName": "agent-broker",
                "ToolName": "worktree_action",
                "Arguments": inner,
            },
        }
    payload: dict[str, Any] = {"toolCall": tc, "conversationId": conv, "stepIdx": 1}
    if cwd is not None:
        payload["cwd"] = str(cwd)
        payload["workspacePaths"] = [str(cwd)]
    return json.dumps(payload)


def _claude_deny_reason(stdout: str) -> str | None:
    if not stdout.strip():
        return None
    obj = json.loads(stdout)
    hso = obj.get("hookSpecificOutput", {})
    if hso.get("permissionDecision") == "deny":
        return str(hso.get("permissionDecisionReason") or "")
    return None


def _agy_deny_reason(stdout: str) -> str | None:
    if not stdout.strip():
        return None
    obj = json.loads(stdout)
    if obj.get("decision") == "deny":
        return str(obj.get("reason") or "")
    return None


def _rejections(db: BrokerDB, task_id: str) -> list[dict[str, Any]]:
    return db.list_plan_apply_rejections(task_id)


def _hook_checks(db: BrokerDB, task_id: str) -> list[dict[str, Any]]:
    with db.readonly() as conn:
        rows = conn.execute(
            "SELECT * FROM plan_apply_hook_checks WHERE task_id=? ORDER BY id ASC",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 1. Claude / AGY payloads, AGY stringified args, deny JSON & DB recording
# ---------------------------------------------------------------------------


def test_claude_and_agy_payloads_and_stringified_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "enforce")
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    plan_repo = _init_repo(tmp_path / "plan_repo", with_dict=False)
    plan = _write_plan(plan_repo / "wip" / "p.md")
    svc, state_dir = _make_service(tmp_path / "broker", enabled=True)
    _record_converged_part2(svc, plan_path=plan, plan_repo=plan_repo)
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    cache = str(tmp_path / "cache")

    # Claude dash and underscore tool names both deny without plan & record rejection
    for tool_name in ("mcp__agent-broker__worktree_action", "mcp__agent_broker__worktree_action"):
        out = handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(
                tool_name=tool_name,
                cwd=repo,
                task_id=tid,
                action="apply",
                expected_patch_sha256=sha,
            ),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        reason = _claude_deny_reason(out)
        assert reason is not None and "src/app.py" in reason

    # Denied apply must NOT mark `edited` in state.json
    st_path = Path(cache) / "state.json"
    if st_path.exists():
        st = json.loads(st_path.read_text(encoding="utf-8"))
        sess = st.get("sessions", {}).get(f"rd:claude:{_sha16('cl-sess-1')}", {})
        assert "edited" not in sess

    # AGY call_mcp_tool (with stringified Arguments) and direct worktree_action both deny
    out_agy_mcp = handle_hook(
        "agy-pre-tool",
        _agy_apply_payload(
            direct=False,
            stringify_outer=True,
            cwd=repo,
            task_id=tid,
            action="apply",
            expected_patch_sha256=sha,
            require_review_match="false",
            plan_paths="null",
        ),
        cache_dir=cache,
        state_dir=str(state_dir),
    )
    assert _agy_deny_reason(out_agy_mcp) is not None

    out_agy_direct = handle_hook(
        "agy-pre-tool",
        _agy_apply_payload(
            direct=True,
            cwd=repo,
            task_id=tid,
            action="apply",
            expected_patch_sha256=sha,
            require_review_match="false",
        ),
        cache_dir=cache,
        state_dir=str(state_dir),
    )
    assert _agy_deny_reason(out_agy_direct) is not None

    rejs = _rejections(svc.db, tid)
    assert len(rejs) == 4
    assert all(r["reason_code"] == "missing_plan_path" for r in rejs)
    assert all(json.loads(r["code_files_json"]) == ["src/app.py"] for r in rejs)

    # AGY stringified plan_paths '["<plan>"]' decodes to list and allows!
    out_agy_pass = handle_hook(
        "agy-pre-tool",
        _agy_apply_payload(
            direct=False,
            cwd=repo,
            task_id=tid,
            action="apply",
            expected_patch_sha256=sha,
            require_review_match="false",
            plan_paths=json.dumps([str(plan)]),
        ),
        cache_dir=cache,
        state_dir=str(state_dir),
    )
    assert out_agy_pass == AGY_PRE_ALLOW
    checks = _hook_checks(svc.db, tid)
    assert len(checks) == 1
    assert checks[0]["apply_category"] is None
    plans_recorded = json.loads(checks[0]["plan_paths_json"])
    assert len(plans_recorded) == 1
    assert plans_recorded[0]["plan_rel_path"] == "wip/p.md"


# ---------------------------------------------------------------------------
# 2. rd_mode="legacy", no-dict repo, and env AGENT_BROKER_STATE_DIR
# ---------------------------------------------------------------------------


def test_legacy_mode_and_no_dict_repo_still_enforce_plan_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared_dict = tmp_path / "shared_rule_dict.md"
    shared_dict.write_text(_sample_rule_dict_text(), encoding="utf-8")
    nodict_repo = _init_repo(tmp_path / "nodict_repo", with_dict=False)
    svc, state_dir = _make_service(
        tmp_path / "broker", enabled=True, shared_dict_path=str(shared_dict)
    )
    tid, sha, _ = _create_completed_write_task(svc, nodict_repo, {"src/app.py": "print('v2')\n"})
    cache = str(tmp_path / "cache")

    # Even in legacy mode (and with RULE_DICT_DISABLED=1) AND no-dict repo, plan gate still blocks!
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "legacy")
    monkeypatch.setenv("AGENT_BROKER_STATE_DIR", str(state_dir))
    out_cl = handle_hook(
        "claude-pre-tool",
        _cl_apply_payload(cwd=nodict_repo, task_id=tid, action="apply", expected_patch_sha256=sha),
        cache_dir=cache,
    )
    assert _claude_deny_reason(out_cl) is not None
    # Legacy mode must NOT create state.json!
    assert not (Path(cache) / "state.json").exists()

    monkeypatch.setenv("RULE_DICT_DISABLED", "1")
    out_agy = handle_hook(
        "agy-pre-tool",
        _agy_apply_payload(cwd=nodict_repo, task_id=tid, action="apply", expected_patch_sha256=sha),
        cache_dir=cache,
    )
    assert _agy_deny_reason(out_agy) is not None
    assert not (Path(cache) / "state.json").exists()
    assert len(_rejections(svc.db, tid)) == 2


# ---------------------------------------------------------------------------
# 3. Switch off / missing DB / missing runtime_flags table -> allow
# ---------------------------------------------------------------------------


def test_switch_off_missing_db_and_missing_table_allow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "legacy")
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    svc, state_dir = _make_service(tmp_path / "broker", enabled=False)
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    cache = str(tmp_path / "cache")

    # Switch off
    assert (
        handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        == ""
    )
    assert _rejections(svc.db, tid) == []
    assert _hook_checks(svc.db, tid) == []

    # Missing DB directory
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha),
            cache_dir=cache,
            state_dir=str(tmp_path / "no_such_state_dir"),
        )
        == AGY_PRE_ALLOW
    )

    # DB exists but lacks runtime_flags table (pre-T9 old DB)
    old_state = tmp_path / "old_state"
    old_state.mkdir()
    conn = sqlite3.connect(str(old_state / "state.db"))
    conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()
    assert (
        handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha),
            cache_dir=cache,
            state_dir=str(old_state),
        )
        == ""
    )


# ---------------------------------------------------------------------------
# 4. Precheck parity with git_ops.py (every precondition skip -> allow, 0 writes)
# ---------------------------------------------------------------------------


def test_precheck_skips_for_every_unmet_git_ops_precondition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "legacy")
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    svc, state_dir = _make_service(tmp_path / "broker", enabled=True)
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    cache = str(tmp_path / "cache")

    def _call_cl(**kw: Any) -> str:
        params: dict[str, Any] = {"task_id": tid, "action": "apply", "expected_patch_sha256": sha}
        params.update(kw)
        return handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(cwd=repo, **params),
            cache_dir=cache,
            state_dir=str(state_dir),
        )

    # 4.0 Non-existent task -> allow
    assert _call_cl(task_id="t-nonexistent") == ""
    assert _call_cl(task_id="") == ""

    # 4.1 Step 1: repo-wide unresolved applying (own task), applying (other task), conflict_manual
    now_ts = time.time()
    for j_id, j_tid, j_status in (
        ("j-own", tid, "applying"),
        ("j-other", "t-other", "applying"),
        ("j-conf", tid, "conflict_manual"),
    ):
        with svc.db.immediate() as conn:
            conn.execute(
                "INSERT INTO apply_journals("
                "journal_id, task_id, turn_id, repo_root, target_branch, base_oid, pre_index_tree, "
                "patch_sha256, per_path_hashes_json, status, created_at, updated_at"
                ") VALUES (?, ?, 1, ?, 'main', 'abc', 'tree', ?, '[]', ?, ?, ?)",
                (j_id, j_tid, str(repo.resolve()), sha, j_status, now_ts, now_ts),
            )
        assert _call_cl() == ""
        with svc.db.immediate() as conn:
            conn.execute("DELETE FROM apply_journals WHERE journal_id=?", (j_id,))

    # 4.2 Step 2: already applied / resolved_applied
    for applied_st in ("applied", "resolved_applied"):
        with svc.db.immediate() as conn:
            conn.execute("UPDATE tasks SET apply_status=? WHERE task_id=?", (applied_st, tid))
        assert _call_cl() == ""
    with svc.db.immediate() as conn:
        conn.execute("UPDATE tasks SET apply_status='none' WHERE task_id=?", (tid,))

    # 4.3 Step 3a: working tree dirty
    dirty_file = repo / "untracked.txt"
    dirty_file.write_text("dirty\n", encoding="utf-8")
    assert _call_cl() == ""
    dirty_file.unlink()

    # 4.3 Step 3b: branch changed (same HEAD OID, different branch name)
    subprocess.run(["git", "checkout", "-q", "-b", "other-branch"], cwd=repo, check=True)
    assert _call_cl() == ""
    subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True)

    # 4.3 Step 3c: HEAD moved (still on main)
    (repo / "README.md").write_text("moved\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "move head"], cwd=repo, check=True)
    assert _call_cl() == ""
    subprocess.run(["git", "reset", "-q", "--hard", "HEAD~1"], cwd=repo, check=True)

    # 4.3 Step 3d: manifest.json missing
    _, turn = svc.db.get_task_and_turn(tid)
    manifest_p = Path(turn["artifact_dir"]) / "manifest.json"
    manifest_bytes = manifest_p.read_bytes()
    manifest_p.unlink()
    assert _call_cl() == ""
    manifest_p.write_bytes(manifest_bytes)

    # 4.4 Step 4a: BLOCKED_TASK_APPLY_STATUSES (discarded, resolved_aborted)
    for blocked_st in ("discarded", "resolved_aborted"):
        with svc.db.immediate() as conn:
            conn.execute("UPDATE tasks SET apply_status=? WHERE task_id=?", (blocked_st, tid))
        assert _call_cl() == ""
    with svc.db.immediate() as conn:
        conn.execute("UPDATE tasks SET apply_status='none' WHERE task_id=?", (tid,))

    # 4.4 Step 4b: latest turn not completed
    with svc.db.immediate() as conn:
        conn.execute("UPDATE turns SET status='running' WHERE task_id=? AND turn_id=1", (tid,))
    assert _call_cl() == ""
    with svc.db.immediate() as conn:
        conn.execute("UPDATE turns SET status='completed' WHERE task_id=? AND turn_id=1", (tid,))

    # 4.4 Step 4c: patch_sha256 mismatch
    assert _call_cl(expected_patch_sha256="deadbeef" * 8) == ""

    # 4.4 Step 4d: require_review_match=True & reviews exist (pending / changes_requested -> skip!)
    with svc.db.immediate() as conn:
        conn.execute(
            "INSERT INTO reviews(review_task_id, review_turn_id, source_task_id, source_turn_id, patch_sha256, verdict, review_seq, completed_at) "
            "VALUES ('rev-1', 1, ?, 1, ?, 'pending', NULL, NULL)",
            (tid, sha),
        )
    assert _call_cl(require_review_match=True) == ""
    # AGY stringified "true" also skips when review is pending!
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(
                cwd=repo,
                task_id=tid,
                action="apply",
                expected_patch_sha256=sha,
                require_review_match="true",
            ),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        == AGY_PRE_ALLOW
    )

    # changes_requested -> hook skips when require_review_match=True (does NOT mask review_not_approved!)
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE reviews SET verdict=?, review_seq=1, completed_at=? WHERE review_task_id='rev-1'",
            (ReviewVerdict.CHANGES_REQUESTED.value, now_ts),
        )
    assert _call_cl(require_review_match=True) == ""

    # Zero rejection rows and zero hook check rows written across ALL skipped preconditions!
    assert _rejections(svc.db, tid) == []
    assert _hook_checks(svc.db, tid) == []

    # Now verify positive cases (hook DOES run & deny):
    # (a) require_review_match=False (default) with changes_requested review -> DENIES
    assert _claude_deny_reason(_call_cl(require_review_match=False)) is not None

    # (b) require_review_match=True with latest review APPROVED -> DENIES
    with svc.db.immediate() as conn:
        conn.execute(
            "INSERT INTO reviews(review_task_id, review_turn_id, source_task_id, source_turn_id, patch_sha256, verdict, review_seq, completed_at) "
            "VALUES ('rev-2', 1, ?, 1, ?, ?, 2, ?)",
            (tid, sha, ReviewVerdict.APPROVED.value, now_ts + 1),
        )
    assert _claude_deny_reason(_call_cl(require_review_match=True)) is not None

    # (c) require_review_match=True with NO review records at all -> continues and DENIES
    with svc.db.immediate() as conn:
        conn.execute("DELETE FROM reviews WHERE source_task_id=?", (tid,))
    assert _claude_deny_reason(_call_cl(require_review_match=True)) is not None
    assert len(_rejections(svc.db, tid)) == 3


# ---------------------------------------------------------------------------
# 5. Malformed declarations (no fallback) & multi-plan one valid + one bad
# ---------------------------------------------------------------------------


def test_malformed_declaration_no_fallback_and_multi_plan_rejects_whole_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "legacy")
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    plan_repo = _init_repo(tmp_path / "plan_repo", with_dict=False)
    valid_plan = _write_plan(plan_repo / "wip" / "valid.md")
    unreviewed_plan = _write_plan(plan_repo / "wip" / "unreviewed.md")
    svc, state_dir = _make_service(tmp_path / "broker", enabled=True)
    _record_converged_part2(svc, plan_path=valid_plan, plan_repo=plan_repo)
    cache = str(tmp_path / "cache")

    # Task has a valid converged plan in its prompt
    tid_code, sha_code, _ = _create_completed_write_task(
        svc,
        repo,
        {"src/app.py": "print('v2')\n"},
        prompt=f"计划路径：{valid_plan}\nimplement",
    )

    # 5a. Malformed note does NOT fall back to prompt's valid plan -> DENY malformed_plan_declaration
    out_note_bad = handle_hook(
        "claude-pre-tool",
        _cl_apply_payload(
            cwd=repo,
            task_id=tid_code,
            action="apply",
            expected_patch_sha256=sha_code,
            note="plan=",
        ),
        cache_dir=cache,
        state_dir=str(state_dir),
    )
    assert _claude_deny_reason(out_note_bad) is not None
    assert _rejections(svc.db, tid_code)[-1]["reason_code"] == MALFORMED_PLAN_DECLARATION_CODE

    # 5b. Malformed formal arg does NOT fall back to valid note -> DENY malformed_plan_declaration
    out_formal_bad = handle_hook(
        "claude-pre-tool",
        _cl_apply_payload(
            cwd=repo,
            task_id=tid_code,
            action="apply",
            expected_patch_sha256=sha_code,
            apply_category="not_a_real_category",
            note=f"plan={valid_plan}",
        ),
        cache_dir=cache,
        state_dir=str(state_dir),
    )
    assert _claude_deny_reason(out_formal_bad) is not None
    assert _rejections(svc.db, tid_code)[-1]["reason_code"] == MALFORMED_PLAN_DECLARATION_CODE

    # 5c. Multi-plan: one valid + one malformed in note -> whole apply DENIED
    out_multi_malformed = handle_hook(
        "claude-pre-tool",
        _cl_apply_payload(
            cwd=repo,
            task_id=tid_code,
            action="apply",
            expected_patch_sha256=sha_code,
            note=f"plan={valid_plan} plan=",
        ),
        cache_dir=cache,
        state_dir=str(state_dir),
    )
    assert _claude_deny_reason(out_multi_malformed) is not None
    assert _rejections(svc.db, tid_code)[-1]["reason_code"] == MALFORMED_PLAN_DECLARATION_CODE

    # 5d. Multi-plan: one converged + one nonexistent path -> whole apply DENIED (invalid_plan_path)
    out_multi_missing = handle_hook(
        "claude-pre-tool",
        _cl_apply_payload(
            cwd=repo,
            task_id=tid_code,
            action="apply",
            expected_patch_sha256=sha_code,
            plan_paths=[str(valid_plan), str(plan_repo / "wip" / "missing.md")],
        ),
        cache_dir=cache,
        state_dir=str(state_dir),
    )
    assert _claude_deny_reason(out_multi_missing) is not None
    assert _rejections(svc.db, tid_code)[-1]["reason_code"] == "invalid_plan_path"

    # 5e. Multi-plan: one converged + one unreviewed -> whole apply DENIED (part2_not_reviewed)
    out_multi_unrev = handle_hook(
        "claude-pre-tool",
        _cl_apply_payload(
            cwd=repo,
            task_id=tid_code,
            action="apply",
            expected_patch_sha256=sha_code,
            plan_paths=[str(valid_plan), str(unreviewed_plan)],
        ),
        cache_dir=cache,
        state_dir=str(state_dir),
    )
    assert _claude_deny_reason(out_multi_unrev) is not None
    assert _rejections(svc.db, tid_code)[-1]["reason_code"] == "part2_not_reviewed"

    # 5f. Multi-turn: turn 1 valid prompt, turn 2 malformed prompt -> does NOT fall back to turn 1!
    tid_mt, sha_mt, _ = _create_completed_write_task(
        svc,
        repo,
        {"src/app.py": "print('v3')\n"},
        prompt=f"计划路径：{valid_plan}\nturn 1",
        extra_turns=["计划路径：\nturn 2 malformed"],
    )
    out_mt = handle_hook(
        "claude-pre-tool",
        _cl_apply_payload(cwd=repo, task_id=tid_mt, action="apply", expected_patch_sha256=sha_mt),
        cache_dir=cache,
        state_dir=str(state_dir),
    )
    assert _claude_deny_reason(out_mt) is not None
    assert _rejections(svc.db, tid_mt)[-1]["reason_code"] == MALFORMED_PLAN_DECLARATION_CODE

    # 5g. Pure docs task with malformed declaration -> ALLOWED!
    tid_docs, sha_docs, _ = _create_completed_write_task(svc, repo, {"README.md": "updated doc\n"})
    out_docs = handle_hook(
        "claude-pre-tool",
        _cl_apply_payload(
            cwd=repo,
            task_id=tid_docs,
            action="apply",
            expected_patch_sha256=sha_docs,
            note="plan= category=bogus",
        ),
        cache_dir=cache,
        state_dir=str(state_dir),
    )
    assert out_docs == ""
    assert _rejections(svc.db, tid_docs) == []
    assert len(_hook_checks(svc.db, tid_docs)) == 1


# ---------------------------------------------------------------------------
# 6. Pass paths (note / prompt / mechanical_batch / docs editing plan body)
# ---------------------------------------------------------------------------


def test_pass_records_hook_checks_for_note_prompt_category_and_plan_body_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "enforce")
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    # Create a reviewed plan inside `repo` so we can also test docs-only editing its body
    local_plan = _write_plan(repo / "wip" / "local_plan.md")
    subprocess.run(["git", "add", "wip/local_plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add local plan"], cwd=repo, check=True)

    svc, state_dir = _make_service(tmp_path / "broker", enabled=True)
    _record_converged_part2(svc, plan_path=local_plan, plan_repo=repo)
    cache = str(tmp_path / "cache")

    # 6a. Pass via note plan=
    tid1, sha1, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('n1')\n"})
    assert (
        handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(
                cwd=repo,
                task_id=tid1,
                action="apply",
                expected_patch_sha256=sha1,
                note="applying plan=wip/local_plan.md done",
            ),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        == ""
    )
    hc1 = _hook_checks(svc.db, tid1)
    assert len(hc1) == 1
    assert hc1[0]["apply_category"] is None
    assert json.loads(hc1[0]["plan_paths_json"])[0]["plan_rel_path"] == "wip/local_plan.md"
    # Rule-dict flow still ran after hook allow -> `edited` marked on enforce repo!
    st = json.loads((Path(cache) / "state.json").read_text(encoding="utf-8"))
    assert st["sessions"][f"rd:claude:{_sha16('cl-sess-1')}"]["edited_src"] == "verify_subagent"

    # 6b. Pass via note category=mechanical_batch
    tid2, sha2, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('n2')\n"})
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(
                cwd=repo,
                task_id=tid2,
                action="apply",
                expected_patch_sha256=sha2,
                note="category=mechanical_batch",
            ),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        == AGY_PRE_ALLOW
    )
    hc2 = _hook_checks(svc.db, tid2)
    assert len(hc2) == 1
    assert hc2[0]["apply_category"] == "mechanical_batch"
    assert hc2[0]["plan_paths_json"] is None

    # 6c. Pass via task prompt fixed line (turn 1 declares, turn 2 has no declaration -> uses turn 1)
    tid3, sha3, _ = _create_completed_write_task(
        svc,
        repo,
        {"src/app.py": "print('n3')\n"},
        prompt="计划路径：wip/local_plan.md\ndo work",
        extra_turns=["follow up without re-declaring plan"],
    )
    assert (
        handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(cwd=repo, task_id=tid3, action="apply", expected_patch_sha256=sha3),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        == ""
    )
    hc3 = _hook_checks(svc.db, tid3)
    assert len(hc3) == 1
    assert json.loads(hc3[0]["plan_paths_json"])[0]["plan_rel_path"] == "wip/local_plan.md"

    # 6d. Pure-docs apply modifying a reviewed plan's body -> allows AND records plan_body_edits_json!
    tid4, sha4, _ = _create_completed_write_task(
        svc,
        repo,
        {"wip/local_plan.md": f"# Plan EDITED\n\nNew body.\n{PLAN_BODY_END_MARKER}\n## 评审记录\n"},
    )
    assert (
        handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(cwd=repo, task_id=tid4, action="apply", expected_patch_sha256=sha4),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        == ""
    )
    hc4 = _hook_checks(svc.db, tid4)
    assert len(hc4) == 1
    body_edits = json.loads(hc4[0]["plan_body_edits_json"])
    assert len(body_edits) == 1
    assert body_edits[0]["plan_rel_path"] == "wip/local_plan.md"
    assert body_edits[0]["before_body_sha256"] != body_edits[0]["after_body_sha256"]


# ---------------------------------------------------------------------------
# 7. Already denied: write error / WAL lock / low remaining budget STILL denies
# ---------------------------------------------------------------------------


def test_already_denied_still_denies_on_write_lock_or_low_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "legacy")
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    svc, state_dir = _make_service(tmp_path / "broker", enabled=True)
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    cache = str(tmp_path / "cache")

    # 7a. Real WAL write lock (BEGIN IMMEDIATE held by another connection) -> STILL denies within budget!
    db_path = state_dir / "state.db"
    locker = sqlite3.connect(str(db_path), isolation_level=None)
    locker.execute("BEGIN IMMEDIATE;")
    try:
        t0 = time.monotonic()
        out_locked = handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        elapsed = time.monotonic() - t0
    finally:
        locker.execute("ROLLBACK;")
        locker.close()

    assert _claude_deny_reason(out_locked) is not None
    assert elapsed < 2.0, f"Write-lock deny took too long: {elapsed:.2f}s"
    assert _rejections(svc.db, tid) == []

    # 7b. Remaining time <= 0.15s before writing rejection -> skips DB write immediately and STILL denies!
    write_called = {"count": 0}
    orig_write = ph._write_hook_rejection

    def _spy_write(*a: Any, **kw: Any) -> None:
        write_called["count"] += 1
        orig_write(*a, **kw)

    monkeypatch.setattr(ph, "_write_hook_rejection", _spy_write)

    # Simulate monotonic clock jumping to (deadline - 0.10s) right after evaluation finishes
    real_mono = time.monotonic
    state_clk = {"base": None, "eval_done": False}
    import agent_broker.plan_review as pr_mod

    orig_eval = pr_mod.evaluate_apply_plan_gate

    def _wrap_eval(*a: Any, **kw: Any) -> Any:
        res = orig_eval(*a, **kw)
        state_clk["eval_done"] = True
        return res

    def _fake_mono() -> float:
        now_m = real_mono()
        if state_clk["base"] is None:
            state_clk["base"] = now_m
        if state_clk["eval_done"]:
            return state_clk["base"] + ph._HOOK_TOTAL_BUDGET_S - 0.10
        return now_m

    monkeypatch.setattr(pr_mod, "evaluate_apply_plan_gate", _wrap_eval)
    monkeypatch.setattr(ph.time, "monotonic", _fake_mono)

    out_low_rem = handle_hook(
        "agy-pre-tool",
        _agy_apply_payload(cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha),
        cache_dir=cache,
        state_dir=str(state_dir),
    )
    assert _agy_deny_reason(out_low_rem) is not None
    assert write_called["count"] == 0
    assert _rejections(svc.db, tid) == []


# ---------------------------------------------------------------------------
# 8. Read-phase lock & deadline budget fail-open (< 5.0s worst case)
# ---------------------------------------------------------------------------


def test_read_phase_lock_fail_opens_within_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "legacy")
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    svc, state_dir = _make_service(tmp_path / "broker", enabled=True)
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    cache = str(tmp_path / "cache")

    # Switch isolated DB to DELETE mode and hold BEGIN EXCLUSIVE so reads genuinely hit SQLITE_BUSY
    db_path = state_dir / "state.db"
    locker = sqlite3.connect(str(db_path), isolation_level=None)
    locker.execute("PRAGMA journal_mode=DELETE;")
    locker.execute("BEGIN EXCLUSIVE;")
    try:
        t0 = time.monotonic()
        out = handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        elapsed = time.monotonic() - t0
    finally:
        locker.execute("ROLLBACK;")
        locker.close()

    assert out == ""
    assert elapsed < 3.0, f"Read-lock fail-open exceeded budget: {elapsed:.2f}s"


# ---------------------------------------------------------------------------
# 9. Non-apply fast path: zero heavy imports (no sqlite3/plan_review/rule_dict)
# ---------------------------------------------------------------------------


def test_non_apply_fast_path_does_not_import_sqlite_or_plan_review(tmp_path: Path) -> None:
    cache = str(tmp_path / "cache")
    env = dict(os.environ, PRINCIPLE_REMINDER_MODE="enforce")
    env.pop("RULE_DICT_DISABLED", None)

    agy_read = json.dumps(
        {
            "toolCall": {"id": "tc-1", "name": "view_file", "args": {"AbsolutePath": "/tmp/x"}},
            "conversationId": "fast-agy",
            "cwd": str(tmp_path),
        }
    )
    cl_read = json.dumps(
        {
            "session_id": "fast-cl",
            "tool_name": "Read",
            "tool_input": {"file_path": "/tmp/x"},
            "cwd": str(tmp_path),
        }
    )
    # Non-apply worktree_action (diff) also must NOT import sqlite3 / plan_review
    cl_diff = json.dumps(
        {
            "session_id": "fast-cl-diff",
            "tool_name": "mcp__agent-broker__worktree_action",
            "tool_input": {"task_id": "t-1", "action": "diff"},
            "cwd": str(tmp_path),
        }
    )

    for mode, payload, expected in (
        ("agy-pre-tool", agy_read, AGY_PRE_ALLOW),
        ("claude-pre-tool", cl_read, ""),
        ("claude-pre-tool", cl_diff, ""),
    ):
        res = subprocess.run(
            [sys.executable, "-X", "importtime", HOOK_SCRIPT, mode, "--cache-dir", cache],
            input=payload,
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        assert res.stdout == expected
        for heavy in ("sqlite3", "plan_review", "rule_dict", "agent_broker.principles"):
            assert heavy not in res.stderr, f"Unexpected heavy import {heavy} in {mode}"


# ---------------------------------------------------------------------------
# 10. client_pids recording: PreToolUse only, 6-layer chain, 1-day TTL, ps failure, legacy/periodic untouched
# ---------------------------------------------------------------------------


def test_client_pids_recording_ttl_failure_and_periodic_legacy_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = str(tmp_path / "cache")
    now = 1_760_000_000

    # Fake 8-level process tree (self=9000 -> 8000 -> 7000 -> ... -> 2000 -> 1000 -> 1)
    fake_ps_out = "\n".join(
        [
            "    1     0 Sat Nov 28 03:33:16 2026",
            " 1000     1 Mon Nov 30 01:00:00 2026",
            " 2000  1000 Mon Nov 30 02:00:00 2026",
            " 3000  2000 Tue Dec  1 03:00:00 2026",
            " 4000  3000 Wed Dec  2 04:00:00 2026",
            " 5000  4000 Thu Dec  3 05:00:00 2026",
            " 6000  5000 Fri Dec  4 06:00:00 2026",
            " 7000  6000 Sat Dec  5 07:00:00 2026",
            " 8000  7000 Sun Dec  6 08:00:00 2026",
            " 9000  8000 Mon Dec  7 09:00:00 2026",
        ]
    ) + "\n"

    ps_calls: list[dict[str, Any]] = []
    ps_mode = {"fail": False, "out": fake_ps_out}

    def _fake_run_ps(*, timeout_s: float) -> str | None:
        ps_calls.append({"timeout_s": timeout_s})
        if ps_mode["fail"]:
            return None
        return ps_mode["out"]

    monkeypatch.setattr(ph, "_run_ps_table", _fake_run_ps)
    monkeypatch.setattr(ph.os, "getpid", lambda: 9000)
    monkeypatch.setattr(ph.os, "getppid", lambda: 8000)

    # 10a. Legacy mode -> does NOT run ps and does NOT create state.json
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "legacy")
    agy_quiet = json.dumps(
        {"toolCall": {"id": "1", "name": "view_file", "args": {}}, "conversationId": "c-leg"}
    )
    assert handle_hook("agy-pre-tool", agy_quiet, cache_dir=cache, now=now) == AGY_PRE_ALLOW
    assert ps_calls == []
    assert not (Path(cache) / "state.json").exists()

    # 10b. Periodic reminder hooks (agy, claude-post-tool) -> do NOT run ps, state.json field-for-field unchanged
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "enforce")
    assert handle_hook("agy", json.dumps({"conversationId": "c-per", "cwd": str(tmp_path)}), cache_dir=cache, now=now) == "{}\n"
    assert handle_hook("claude-post-tool", json.dumps({"session_id": "s-per", "cwd": str(tmp_path)}), cache_dir=cache, now=now) == ""
    assert ps_calls == []
    st_per = json.loads((Path(cache) / "state.json").read_text(encoding="utf-8"))
    assert st_per["sessions"][f"agy_{_sha16('c-per')}"] == {"count": 1, "updated_at": now}
    assert st_per["sessions"][f"claude_{_sha16('s-per')}"] == {"count": 1, "updated_at": now}

    # 10c. PreToolUse enforce -> records parent (8000), grandparent (7000), up to 6 layers in rd:agy:<hash16>
    agy_call = json.dumps(
        {"toolCall": {"id": "1", "name": "view_file", "args": {}}, "conversationId": "c-enf"}
    )
    assert handle_hook("agy-pre-tool", agy_call, cache_dir=cache, now=now) == AGY_PRE_ALLOW
    assert len(ps_calls) == 1
    assert ps_calls[0]["timeout_s"] <= 0.3 + 1e-6
    st1 = json.loads((Path(cache) / "state.json").read_text(encoding="utf-8"))
    rec = st1["sessions"][f"rd:agy:{_sha16('c-enf')}"]
    assert rec["client_pids_at"] == now
    assert len(rec["client_pids"]) == 6
    assert rec["client_pids"][0] == {"pid": 8000, "lstart": "Sun Dec  6 08:00:00 2026"}
    assert rec["client_pids"][1] == {"pid": 7000, "lstart": "Sat Dec  5 07:00:00 2026"}
    assert [p["pid"] for p in rec["client_pids"]] == [8000, 7000, 6000, 5000, 4000, 3000]

    # 10d. Within 1 day -> does NOT re-run ps or overwrite client_pids_at
    assert handle_hook("agy-pre-tool", agy_call, cache_dir=cache, now=now + 3600) == AGY_PRE_ALLOW
    assert handle_hook("agy-pre-tool", agy_call, cache_dir=cache, now=now + 86399) == AGY_PRE_ALLOW
    assert len(ps_calls) == 1
    st2 = json.loads((Path(cache) / "state.json").read_text(encoding="utf-8"))
    assert st2["sessions"][f"rd:agy:{_sha16('c-enf')}"]["client_pids_at"] == now

    # 10e. After >= 1 day -> re-runs ps and refreshes client_pids_at
    assert handle_hook("agy-pre-tool", agy_call, cache_dir=cache, now=now + 86400) == AGY_PRE_ALLOW
    assert len(ps_calls) == 2
    st3 = json.loads((Path(cache) / "state.json").read_text(encoding="utf-8"))
    assert st3["sessions"][f"rd:agy:{_sha16('c-enf')}"]["client_pids_at"] == now + 86400

    # 10f. Observe mode writes into rdobs:claude:<hash16>; ps failure keeps hook output unchanged and writes empty list + timestamp
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "observe")
    ps_mode["fail"] = True
    cl_call = json.dumps({"session_id": "s-obs", "tool_name": "Read", "tool_input": {"file_path": "/x"}})
    assert handle_hook("claude-pre-tool", cl_call, cache_dir=cache, now=now) == ""
    assert len(ps_calls) == 3
    st4 = json.loads((Path(cache) / "state.json").read_text(encoding="utf-8"))
    obs_rec = st4["sessions"][f"rdobs:claude:{_sha16('s-obs')}"]
    assert obs_rec["client_pids"] == []
    assert obs_rec["client_pids_at"] == now

    # Subsequent call within 1 day after ps failure does NOT re-run ps!
    assert handle_hook("claude-pre-tool", cl_call, cache_dir=cache, now=now + 60) == ""
    assert len(ps_calls) == 3


# ---------------------------------------------------------------------------
# 11. Per-stage timeout clipping by remaining budget & git rev-parse arg order
# ---------------------------------------------------------------------------


def test_stage_timeouts_clipped_by_remaining_budget_and_git_arg_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "legacy")
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    svc, state_dir = _make_service(tmp_path / "broker", enabled=True)
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    cache = str(tmp_path / "cache")

    import agent_broker.plan_review as pr_mod

    seen_git_calls: list[tuple[list[str], float]] = []
    real_run = pr_mod.subprocess.run

    def _spy_run(cmd: list[str], *a: Any, **kw: Any) -> Any:
        seen_git_calls.append((list(cmd), float(kw.get("timeout", -1.0))))
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(pr_mod.subprocess, "run", _spy_run)

    # 11a. Verify exact `git rev-parse HEAD --abbrev-ref HEAD` arg order and timeout <= 0.8s
    out = handle_hook(
        "claude-pre-tool",
        _cl_apply_payload(cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha),
        cache_dir=cache,
        state_dir=str(state_dir),
    )
    assert _claude_deny_reason(out) is not None
    assert len(seen_git_calls) == 2
    assert seen_git_calls[0][0] == ["git", "rev-parse", "HEAD", "--abbrev-ref", "HEAD"]
    assert 0.0 < seen_git_calls[0][1] <= 0.8
    assert seen_git_calls[1][0] == ["git", "status", "--porcelain", "--untracked-files=normal"]
    assert 0.0 < seen_git_calls[1][1] <= 0.8

    # 11b. When remaining time is clipped to 0.25s, git timeout is clipped to <= 0.25s
    seen_git_calls.clear()
    real_mono = time.monotonic
    t_start = real_mono()
    calls_clk = {"n": 0}

    def _clipped_mono() -> float:
        calls_clk["n"] += 1
        # Call 1 sets deadline = t_start + 3.5; subsequent calls leave ~0.25s remaining
        if calls_clk["n"] == 1:
            return t_start
        return t_start + ph._HOOK_TOTAL_BUDGET_S - 0.25

    monkeypatch.setattr(ph.time, "monotonic", _clipped_mono)
    out2 = handle_hook(
        "claude-pre-tool",
        _cl_apply_payload(cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha),
        cache_dir=cache,
        state_dir=str(state_dir),
    )
    assert _claude_deny_reason(out2) is not None
    assert len(seen_git_calls) == 2
    assert all(0.0 < t <= 0.26 for _, t in seen_git_calls)

    # 11c. When remaining time <= 0.1s before git, precheck fail-opens immediately without running git
    seen_git_calls.clear()
    calls_clk["n"] = 0

    def _exhausted_mono() -> float:
        calls_clk["n"] += 1
        if calls_clk["n"] == 1:
            return t_start
        return t_start + ph._HOOK_TOTAL_BUDGET_S - 0.05

    monkeypatch.setattr(ph.time, "monotonic", _exhausted_mono)
    out3 = handle_hook(
        "claude-pre-tool",
        _cl_apply_payload(cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha),
        cache_dir=cache,
        state_dir=str(state_dir),
    )
    assert out3 == ""
    assert seen_git_calls == []



# ---------------------------------------------------------------------------
# T15：新办法审的计划，hook 和合入事务给出同一个结论
# ---------------------------------------------------------------------------


def _triple_plan_text(*, status: str = "审核中", front: str = "这一段是第 1 部分的正文。") -> str:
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
        "- **P1** 表达 ｜ 口径 ｜ 第一项口径。 ｜ 冲突。\n"
        "\n"
        "<!-- plan-part1-end -->\n"
        "\n"
        "## 第 2 部分\n"
        "\n"
        "第 2 部分的正文。\n"
        "\n"
        f"{PLAN_BODY_END_MARKER}\n"
        "## 评审记录\n初始。\n"
    )


def _record_review_row(
    svc: BrokerService, *, plan_path: Path, plan_repo: Path, plan_part: int, status: str = "converged"
) -> str:
    """建一条审核记录，再把它的状态直接写成 ``status``（scheme 和两个指纹由建记录的路写好）。"""
    binding = build_plan_review_binding(str(plan_path), plan_part, base_repo_root=plan_repo)
    base = inspect_repo_baseline(plan_repo, require_clean=False)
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
            "UPDATE plan_reviews SET status=?, converged=?, completed_at=?, "
            "completed_body_sha256=submitted_body_sha256, completed_has_marker=submitted_has_marker "
            "WHERE review_task_id=? AND review_turn_id=?",
            (status, 1 if status == "converged" else 0, time.time(), tid, turn_id),
        )
        scheme = conn.execute(
            "SELECT scheme FROM plan_reviews WHERE review_task_id=?", (tid,)
        ).fetchone()["scheme"]
    assert scheme == ("triple" if plan_part == 1 else "legacy")
    return tid


def test_hook_and_transaction_same_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "enforce")
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    plan_repo = _init_repo(tmp_path / "plan_repo", with_dict=False)
    svc, state_dir = _make_service(tmp_path / "broker", enabled=True)
    svc.db.set_plan_gate_scheme("triple")
    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v2')\n"})
    cache = str(tmp_path / "cache")
    plan = plan_repo / "wip" / "triple.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(_triple_plan_text(), encoding="utf-8")

    def _hook() -> str | None:
        out = handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(
                cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha, plan_paths=[str(plan)]
            ),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        return _claude_deny_reason(out)

    def _both_reject(expected_code: str) -> None:
        n_before = len(_rejections(svc.db, tid))
        hook_reason = _hook()
        assert hook_reason is not None
        with pytest.raises(Exception) as ei:
            svc.worktree_action(
                tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(plan)]
            )
        rows = _rejections(svc.db, tid)[n_before:]
        # 一条是 hook 记的，一条是合入事务记的：原因代码和提示文字都一样。
        assert len(rows) == 2
        assert [r["reason_code"] for r in rows] == [expected_code, expected_code]
        assert rows[0]["reason"] == rows[1]["reason"]
        assert rows[0]["reason"] in hook_reason
        assert rows[1]["reason"] == getattr(ei.value, "message", str(ei.value))

    # 1. 没审过第 1 部分
    _both_reject("part1_not_reviewed")

    # 2. 第 1 部分没通过，第 2 部分通过了也不放行
    _record_review_row(svc, plan_path=plan, plan_repo=plan_repo, plan_part=1, status="not_converged")
    _record_review_row(svc, plan_path=plan, plan_repo=plan_repo, plan_part=2)
    _both_reject("part1_not_converged")

    # 3. 第 1 部分通过以后正文又改了
    _record_review_row(svc, plan_path=plan, plan_repo=plan_repo, plan_part=1)
    plan.write_text(_triple_plan_text(front="第 1 部分的正文改过了。"), encoding="utf-8")
    _both_reject("part1_changed_after_review")

    # 4. 第 1 部分按新内容通过，第 2 部分还是按旧内容审的
    _record_review_row(svc, plan_path=plan, plan_repo=plan_repo, plan_part=1)
    _both_reject("body_changed_after_review")

    # 5. 两部分都通过，之后只改状态行：hook 放行，合入事务也放行
    _record_review_row(svc, plan_path=plan, plan_repo=plan_repo, plan_part=2)
    plan.write_text(
        _triple_plan_text(status="执行中", front="第 1 部分的正文改过了。"), encoding="utf-8"
    )
    assert _hook() is None
    checks = _hook_checks(svc.db, tid)
    assert len(checks) == 1
    assert json.loads(checks[0]["plan_paths_json"])[0]["scheme"] == "triple"
    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(plan)]
    )
    assert res["status"] == "applied"


# ---------------------------------------------------------------------------
# T35c：单步细节文件在 hook 与合入事务之间行为完全一致
# ---------------------------------------------------------------------------


def _t35c_hook_main_text(
    *,
    step1: str = "解析输入。输入：请求。输出：对象。",
    step2: str = "写回存储。输入：对象。输出：结果。",
) -> str:
    return (
        "# 计划标题\n\n"
        "状态：审核中。\n\n"
        "## 第 1 部分：目的、方向、逻辑步骤\n\n"
        "### 目的\n测试单步合入与 hook 一致。\n\n"
        "### 逻辑步骤\n"
        f"1. **步骤一**：{step1}\n"
        f"2. **步骤二**：{step2}\n\n"
        "### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）\n"
        "- **P1** 评审 ｜ 审过定住。 ｜ 例：改步一不拦步二。 ｜ 冲突：无。\n\n"
        "<!-- plan-part1-end -->\n\n"
        "## 第 2 部分\n细节拆分见步骤文件。\n\n"
        f"{PLAN_BODY_END_MARKER}\n"
        "## 评审记录\n初始。\n"
    )


def _write_t35c_hook_step(
    plan_repo: Path,
    rel_path: str,
    *,
    main_rel: str | None,
    step_id: str | None,
    body: str = "本步细节。",
) -> Path:
    lines: list[str] = []
    if main_rel is not None:
        lines.append(f"主计划：{main_rel}")
    if step_id is not None:
        lines.append(f"逻辑步骤：{step_id}")
    lines.extend(["", f"# 步骤 {step_id or 'x'}", body, "", PLAN_BODY_END_MARKER, "## 评审记录", "初始。", ""])
    p = plan_repo / rel_path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines), encoding="utf-8")
    return p


def test_t35c_step_detail_hook_and_apply_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hook（claude/agy）与 git_ops.apply_task 对单步文件在各种放行/拦下场景下结论完全一致。"""
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "enforce")
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    plan_repo = _init_repo(tmp_path / "plan_repo", with_dict=False)
    svc, state_dir = _make_service(tmp_path / "broker", enabled=True)
    svc.db.set_plan_gate_scheme("triple")
    cache = str(tmp_path / "cache")

    main_rel = "wip/demo/plan.md"
    main_plan = plan_repo / main_rel
    main_plan.parent.mkdir(parents=True, exist_ok=True)
    main_plan.write_text(_t35c_hook_main_text(), encoding="utf-8")

    step1 = _write_t35c_hook_step(plan_repo, "wip/demo/plan_steps/s1.md", main_rel=main_rel, step_id="1")
    bad_step = _write_t35c_hook_step(plan_repo, "wip/demo/plan_steps/bad.md", main_rel=main_rel, step_id=None)

    tid, sha, _ = _create_completed_write_task(
        svc,
        repo,
        {"src/app.py": "print('v2')\n"},
        prompt=f"计划路径：{step1}\n实现步骤一。",
    )

    def _both_reject(expected_code: str, **call_kw: Any) -> None:
        n_before = len(_rejections(svc.db, tid))
        hook_out = handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(
                cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha, **call_kw
            ),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        hook_reason = _claude_deny_reason(hook_out)
        assert hook_reason is not None
        with pytest.raises(Exception) as ei:
            svc.worktree_action(
                tid, "apply", expected_patch_sha256=sha, require_review_match=False, **call_kw
            )
        rows = _rejections(svc.db, tid)[n_before:]
        assert len(rows) == 2
        assert [r["reason_code"] for r in rows] == [expected_code, expected_code]
        assert rows[0]["reason"] == rows[1]["reason"]
        assert rows[0]["reason"] in hook_reason
        assert rows[1]["reason"] == getattr(ei.value, "message", str(ei.value))

    # 1. 非法单步头 -> 两边同报 invalid_step_detail
    _both_reject("invalid_step_detail", plan_paths=[str(bad_step)])

    # 2. 主计划第 1 部分未审过 -> 两边同报 part1_not_reviewed（经任务书 `计划路径：` 自动命中）
    _both_reject("part1_not_reviewed")

    # 3. 主计划第 1 部分通过 + 步骤一收敛（步骤二未写） -> claude/agy hook 在 plan_paths/note/计划路径：均放行
    _record_review_row(svc, plan_path=main_plan, plan_repo=plan_repo, plan_part=1)
    _record_review_row(svc, plan_path=step1, plan_repo=plan_repo, plan_part=2)

    assert (
        handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        == ""
    )
    assert (
        handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(
                cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha, note=f"plan={step1}"
            ),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        == ""
    )
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(
                cwd=repo,
                task_id=tid,
                action="apply",
                expected_patch_sha256=sha,
                plan_paths=[str(step1)],
            ),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        == AGY_PRE_ALLOW
    )

    # 4. 补写步骤二并收敛，改主计划步骤一并重过第 1 部分：
    #    步骤一两边同报 part1_step_changed_after_review，步骤二两边放行
    step2 = _write_t35c_hook_step(plan_repo, "wip/demo/plan_steps/s2.md", main_rel=main_rel, step_id="2")
    rt_s2 = _record_review_row(svc, plan_path=step2, plan_repo=plan_repo, plan_part=2)
    main_plan.write_text(
        _t35c_hook_main_text(step1="解析并鉴权。输入：请求。输出：鉴权对象。"),
        encoding="utf-8",
    )
    _record_review_row(svc, plan_path=main_plan, plan_repo=plan_repo, plan_part=1)

    _both_reject("part1_step_changed_after_review", plan_paths=[str(step1)])

    # 步骤二在 hook 放行
    assert (
        handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(
                cwd=repo,
                task_id=tid,
                action="apply",
                expected_patch_sha256=sha,
                plan_paths=[str(step2)],
            ),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        == ""
    )

    # 5. 清空步骤二 part1_sha256 -> 两边同报 part1_step_changed_after_review
    with svc.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET part1_sha256=NULL WHERE review_task_id=?", (rt_s2,))
    _both_reject("part1_step_changed_after_review", plan_paths=[str(step2)])

    # 6. 重审步骤一收敛，再只改步骤一正文 -> 两边同报 body_changed_after_review
    _record_review_row(svc, plan_path=step1, plan_repo=plan_repo, plan_part=2)
    _write_t35c_hook_step(
        plan_repo, "wip/demo/plan_steps/s1.md", main_rel=main_rel, step_id="1", body="改过的本步细节。"
    )
    _both_reject("body_changed_after_review", plan_paths=[str(step1)])

    # 7. 重审步骤二收敛后，hook 放行且实际 apply 成功
    _record_review_row(svc, plan_path=step2, plan_repo=plan_repo, plan_part=2)
    assert (
        handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(
                cwd=repo,
                task_id=tid,
                action="apply",
                expected_patch_sha256=sha,
                plan_paths=[str(step2)],
            ),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        == ""
    )
    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(step2)]
    )
    assert res["status"] == "applied"


def test_small_edit_hook_and_apply_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """步骤 2（T2.1）：principle_hook（claude/agy）与 worktree_action(apply) 对 small-edit 放行与拦截完全一致。"""
    from agent_broker import user_quotes as uq

    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "enforce")
    repo = _init_repo(tmp_path / "repo", with_dict=True)
    plan_repo = _init_repo(tmp_path / "plan_repo", with_dict=False)
    svc, state_dir = _make_service(tmp_path / "broker", enabled=True)
    svc.db.set_plan_gate_scheme("triple")
    cache = str(tmp_path / "cache")

    main_rel = "wip/demo/plan.md"
    main_plan = plan_repo / main_rel
    main_plan.parent.mkdir(parents=True, exist_ok=True)
    main_plan.write_text(_t35c_hook_main_text(), encoding="utf-8")

    step1 = _write_t35c_hook_step(plan_repo, "wip/demo/plan_steps/s1.md", main_rel=main_rel, step_id="1")
    step2 = _write_t35c_hook_step(plan_repo, "wip/demo/plan_steps/s2.md", main_rel=main_rel, step_id="2")

    _record_review_row(svc, plan_path=main_plan, plan_repo=plan_repo, plan_part=1)
    _record_review_row(svc, plan_path=step1, plan_repo=plan_repo, plan_part=2)
    _record_review_row(svc, plan_path=step2, plan_repo=plan_repo, plan_part=2)
    _record_review_row(svc, plan_path=main_plan, plan_repo=plan_repo, plan_part=2)

    tid, sha, _ = _create_completed_write_task(svc, repo, {"src/app.py": "print('v-se')\n"})

    def _both_reject(expected_code: str, *, plan_path: Path) -> str:
        n_before = len(_rejections(svc.db, tid))
        hook_out = handle_hook(
            "claude-pre-tool",
            _cl_apply_payload(
                cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha, plan_paths=[str(plan_path)]
            ),
            cache_dir=cache,
            state_dir=str(state_dir),
        )
        hook_reason = _claude_deny_reason(hook_out)
        assert hook_reason is not None
        with pytest.raises(Exception):
            svc.worktree_action(
                tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(plan_path)]
            )
        rows = _rejections(svc.db, tid)[n_before:]
        assert len(rows) == 2
        assert [r["reason_code"] for r in rows] == [expected_code, expected_code]
        assert rows[0]["reason"] == rows[1]["reason"]
        assert rows[0]["reason"] in hook_reason
        return hook_reason

    def _both_allow_hook(plan_path: Path) -> None:
        assert (
            handle_hook(
                "claude-pre-tool",
                _cl_apply_payload(
                    cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha, plan_paths=[str(plan_path)]
                ),
                cache_dir=cache,
                state_dir=str(state_dir),
            )
            == ""
        )
        assert (
            handle_hook(
                "agy-pre-tool",
                _agy_apply_payload(
                    cwd=repo, task_id=tid, action="apply", expected_patch_sha256=sha, plan_paths=[str(plan_path)]
                ),
                cache_dir=cache,
                state_dir=str(state_dir),
            )
            == AGY_PRE_ALLOW
        )

    # 1. 改主计划第 1 部分目的：hook 与 apply 同步报 part1_changed_after_review 且透传 small-edit 出路
    main_plan.write_text(
        _t35c_hook_main_text().replace("测试单步合入与 hook 一致。", "微调目的测试 small-edit。"),
        encoding="utf-8",
    )
    reason_pre = _both_reject("part1_changed_after_review", plan_path=step1)
    assert "agent-broker plan-review small-edit" in reason_pre and "若第 1 部分曾通过审核" in reason_pre

    # 2. 登记 small-edit 后：未改步骤 step1/step2 双放行；登记前已审整份计划仍报 body_changed_after_review
    env = uq.QuoteEnv(now=time.time())
    reg1 = uq.small_edit(
        svc.db, env,
        plan_repo_root=str(plan_repo.resolve()),
        plan_rel_path=main_rel,
        plan_path=main_plan,
        quote="目的微调不用重审第 1 部分",
    )
    assert reg1.outcome == uq.OUTCOME_REGISTERED
    _both_allow_hook(step1)
    _both_allow_hook(step2)
    _both_reject("body_changed_after_review", plan_path=main_plan)

    # 3. 登记后新审整份第 2 部分收敛 -> hook 与 apply 双放行
    _record_review_row(svc, plan_path=main_plan, plan_repo=plan_repo, plan_part=2)
    _both_allow_hook(main_plan)

    # 4. 改主计划步骤一原文并登记 small-edit -> 步骤二双放行，步骤一双报 part1_step_changed_after_review
    main_plan.write_text(
        _t35c_hook_main_text(step1="解析并鉴权输入。输入：请求。输出：鉴权对象。"),
        encoding="utf-8",
    )
    reg2 = uq.small_edit(
        svc.db, env,
        plan_repo_root=str(plan_repo.resolve()),
        plan_rel_path=main_rel,
        plan_path=main_plan,
        quote="改步骤一免重审第 1 部分",
    )
    assert reg2.outcome == uq.OUTCOME_REGISTERED
    _both_allow_hook(step2)
    _both_reject("part1_step_changed_after_review", plan_path=step1)

    # 5. 二次改第 1 部分未登记 -> hook 与 apply 双报 part1_changed_after_review
    main_plan.write_text(
        _t35c_hook_main_text(step1="解析并鉴权输入（二次改动）。"),
        encoding="utf-8",
    )
    _both_reject("part1_changed_after_review", plan_path=step2)

    # 6. 再次登记后实际 apply 成功
    reg3 = uq.small_edit(
        svc.db, env,
        plan_repo_root=str(plan_repo.resolve()),
        plan_rel_path=main_rel,
        plan_path=main_plan,
        quote="二次改动也免重审第 1 部分",
    )
    assert reg3.outcome == uq.OUTCOME_REGISTERED
    _both_allow_hook(step2)
    res = svc.worktree_action(
        tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(step2)]
    )
    assert res["status"] == "applied"


