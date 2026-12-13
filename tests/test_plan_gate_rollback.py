"""Dual-version compatibility and rollback verification across upgraded state.db.

Verifies the T9 DB-backed plan-gate contract (old-format YAML with zero new config keys,
switch stored in ``runtime_flags`` via ``_cmd_plan_gate``) between this workspace's
``src/`` (new version) and ``/Users/hft/Proj/mcp/src`` (old master baseline).

Calls Python APIs and ``_cmd_plan_gate`` directly rather than CLI/MCP entrypoints so the
worker anti-recursion guard (``AGENT_BROKER_WORKER=1``) is preserved untouched.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import textwrap
from typing import Any

import pytest
import yaml

NEW_SRC = Path(__file__).resolve().parents[1] / "src"
OLD_SRC = Path("/Users/hft/Proj/mcp/src")


def _run_py_with_src(src_dir: Path, code: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Execute ``code`` in a subprocess with ``PYTHONPATH=src_dir`` without clearing env vars."""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(src_dir)
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code, json.dumps(payload)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Subprocess with PYTHONPATH={src_dir} failed (rc={proc.returncode}).\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert lines, f"Subprocess produced no JSON output. STDERR:\n{proc.stderr}"
    return json.loads(lines[-1])


def _require_expected_old_src() -> Path:
    """Skip (never fail) if OLD_SRC is unreadable or already contains principle-gates changes."""
    cfg_py = OLD_SRC / "agent_broker" / "config.py"
    if not OLD_SRC.is_dir() or not cfg_py.is_file():
        pytest.skip(f"Old baseline source not readable at {OLD_SRC}")
    try:
        cfg_py.read_text(encoding="utf-8")
    except OSError as exc:
        pytest.skip(f"Old baseline source at {OLD_SRC} cannot be read: {exc}")

    probe_code = textwrap.dedent(
        """
        import json, sys
        from pathlib import Path
        import agent_broker
        from agent_broker import db as db_mod

        expected_src = Path(json.loads(sys.argv[1])["expected_src"]).resolve()
        loaded_file = Path(agent_broker.__file__).resolve()
        has_plan_review_module = (expected_src / "agent_broker" / "plan_review.py").exists()
        has_runtime_flags = "runtime_flags" in getattr(db_mod, "SCHEMA_SQL", "")
        print(json.dumps({
            "loaded_file": str(loaded_file),
            "under_expected_src": loaded_file.is_relative_to(expected_src),
            "has_plan_review_module": has_plan_review_module,
            "has_runtime_flags": has_runtime_flags,
        }))
        """
    )
    try:
        probe = _run_py_with_src(OLD_SRC, probe_code, {"expected_src": str(OLD_SRC)})
    except AssertionError as exc:
        pytest.skip(f"Old baseline probe failed for {OLD_SRC}: {exc}")
    if not probe["under_expected_src"]:
        pytest.skip(
            f"PYTHONPATH={OLD_SRC} resolved agent_broker to {probe['loaded_file']} instead of {OLD_SRC}"
        )
    if probe["has_plan_review_module"] or probe["has_runtime_flags"]:
        pytest.skip(
            f"Source at {OLD_SRC} already contains principle-gates changes "
            f"(plan_review.py={probe['has_plan_review_module']}, "
            f"runtime_flags={probe['has_runtime_flags']}); "
            "not the pre-principle-gates baseline"
        )
    return OLD_SRC


def _init_git_repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    for rel, content in files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


def _write_shared_rule_dict(path: Path) -> Path:
    cfg = {
        "version": 1,
        "fresh_calls": 50,
        "notes": {"block": "blocked", "stop": "stop", "danger": "danger"},
        "edit_code": {
            "code_exts": [".py", ".sh"],
            "code_names": ["Makefile"],
            "config_exts": [".yaml", ".yml", ".json"],
            "draft_dirs": ["wip", "issues"],
        },
        "wrappers": {},
        "command_triggers": [],
        "deny": [],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# Shared Rule Dictionary\n\n"
        "<!-- rule-dict:index:start -->\n- test\n<!-- rule-dict:index:end -->\n\n"
        "<!-- rule-dict:config:start -->\n```json\n"
        + json.dumps(cfg, indent=2)
        + "\n```\n<!-- rule-dict:config:end -->\n",
        encoding="utf-8",
    )
    return path


def test_full_rollback_on_upgraded_db_with_db_plan_gate_switch(tmp_path: Path) -> None:
    """Verify old-format YAML + DB-backed switch enable/disable + old-version coexistence and rollback."""
    old_src = _require_expected_old_src()

    state_dir = tmp_path / "state"
    cfg_path = tmp_path / "config.yaml"
    shared_dict = _write_shared_rule_dict(tmp_path / "shared_rules" / "rule_dictionary.md")
    target_repo = _init_git_repo(
        tmp_path / "target_repo",
        {"README.md": "hello\n", "src/app.py": "print('v1')\n"},
    )
    plan_repo = _init_git_repo(
        tmp_path / "plan_repo",
        {
            "wip/roll/plan.md": (
                "# Rollback Plan\n\n## Part 1\nLogic.\n\n## Part 2\nDetails.\n"
                "<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->\n"
                "## 评审记录\n初始。\n"
            )
        },
    )
    plan_file = plan_repo / "wip" / "roll" / "plan.md"

    # ------------------------------------------------------------------
    # (a) New version: publish old-format YAML (zero new config keys),
    #     enable plan-gate in DB via _cmd_plan_gate, produce plan_review,
    #     plan_apply_rejection, apply_journal, and plan_apply_hook_checks row.
    # ------------------------------------------------------------------
    step_a_code = textwrap.dedent(
        """
        import argparse, io, json, os, subprocess, sys, time
        from contextlib import redirect_stderr, redirect_stdout
        from pathlib import Path
        import yaml
        import agent_broker
        from agent_broker.cli import _cmd_plan_gate
        from agent_broker.config import DEFAULT_CONFIG_YAML
        from agent_broker.db import BrokerDBError
        from agent_broker.git_ops import capture_immutable_artifact, create_worktree, inspect_repo_baseline
        from agent_broker.models import AttemptStatus, ErrorCode, QuotaSnapshot, WindowUsage
        from agent_broker.plan_review import PlanReviewSettlement, build_plan_review_binding
        from agent_broker.proc import compute_cred_fingerprint
        from agent_broker.runner import BrokerService

        args = json.loads(sys.argv[1])
        expected_src = Path(args["expected_src"]).resolve()
        assert Path(agent_broker.__file__).resolve().is_relative_to(expected_src), agent_broker.__file__

        cfg_path = Path(args["cfg_path"])
        state_dir = Path(args["state_dir"])
        target_repo = Path(args["target_repo"])
        plan_repo = Path(args["plan_repo"])
        plan_file = Path(args["plan_file"])
        shared_dict = str(args["shared_dict"])

        # Old-format YAML only (defaults.safety has ONLY extra_forbidden_models)
        cfg_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
        os.chmod(cfg_path, 0o600)

        # Enable DB switch via _cmd_plan_gate (upgrades schema + stores shared dict)
        out_en, err_en = io.StringIO(), io.StringIO()
        with redirect_stdout(out_en), redirect_stderr(err_en):
            rc_en = _cmd_plan_gate(
                argparse.Namespace(action="enable", shared_dict=shared_dict, state_dir=str(state_dir))
            )
        assert rc_en == 0, err_en.getvalue()
        en_payload = json.loads(out_en.getvalue())
        assert en_payload["enabled"] is True
        assert en_payload["shared_rule_dictionary_path"] == str(Path(shared_dict).resolve())

        svc = BrokerService(config_path=cfg_path, state_dir=state_dir)
        cfg, warns = svc.load_config()
        assert warns == [], warns
        assert svc.db.get_plan_gate_settings() == (True, str(Path(shared_dict).resolve()))

        for acc_id, drv, bucket in (("agy_acc01", "agy", "gemini"), ("codex_acc01", "codex", "default")):
            seq = svc.db.acquire_probe_lease(acc_id, 10.0)
            assert seq is not None
            svc.db.commit_probe_snapshot(
                cfg, acc_id, f"{acc_id}@example.com", compute_cred_fingerprint([]), seq, 1.0,
                [QuotaSnapshot("", drv, bucket, {"5h": WindowUsage("5h", 5.0), "7d": WindowUsage("7d", 5.0)}, True, seq, 1.0, 2.0)],
            )

        # 1. Create & settle a converged Part 2 plan_review record
        binding = build_plan_review_binding(str(plan_file), 2, base_repo_root=plan_repo)
        pbase = inspect_repo_baseline(plan_repo, require_clean=False)
        pr_tid, pr_turn = svc.db.create_task(
            role="plan_review", mode="read_only", prompt="review part 2",
            repo_root=str(pbase.repo_root), workdir=str(pbase.repo_root),
            target_branch=pbase.target_branch, base_oid=pbase.base_oid,
            plan_review=binding,
        )
        c_pr = svc.db.claim_attempt(cfg, pr_tid, pr_turn, 200, "r0")
        assert c_pr.claimed and c_pr.attempt_id
        svc.db.cas_start_running(c_pr.attempt_id, 201, "rw0", 900)
        settlement = PlanReviewSettlement(
            review_mode="dual",
            single_lane_reason=None,
            status="converged",
            converged=True,
            reason="converged",
            completed_body_sha256=binding.body_sha256,
            completed_has_marker=binding.has_marker,
            lanes=(
                {"worker_id": "codex_acc01", "status": "completed", "valid": True, "converged": True, "p0": 0, "p1": 0, "p2": 0},
                {"worker_id": "opus_acc01", "status": "completed", "valid": True, "converged": True, "p0": 0, "p1": 0, "p2": 0},
            ),
        )
        svc.db.cas_complete_attempt(
            c_pr.attempt_id, status=AttemptStatus.COMPLETED,
            summary={"plan_review": settlement.to_summary_dict()},
            session_id="rs-roll", plan_review_settlement=settlement,
        )

        # 2. Create a write task editing code, trigger a plan-gate rejection, then apply with converged plan
        tbase = inspect_repo_baseline(target_repo, require_clean=True)
        code_tid, _ = svc.db.create_task(
            role="implement", mode="write", prompt="new version code edit",
            repo_root=str(tbase.repo_root), workdir=str(target_repo),
            target_branch=tbase.target_branch, base_oid=tbase.base_oid,
        )
        wt = state_dir / "worktrees" / code_tid
        create_worktree(tbase.repo_root, tbase.base_oid, wt)
        (wt / "src/app.py").write_text("print('v2-new-version')\\n", encoding="utf-8")
        art = capture_immutable_artifact(wt, tbase.base_oid, state_dir / "artifacts" / f"{code_tid}_t1")
        c_code = svc.db.claim_attempt(cfg, code_tid, 1, 100, "s0")
        assert c_code.claimed and c_code.attempt_id
        svc.db.cas_start_running(c_code.attempt_id, 101, "w0", 900)
        svc.db.cas_complete_attempt(
            c_code.attempt_id, status=AttemptStatus.COMPLETED, summary={"ok": True},
            session_id="sess-new", patch_sha256=art.patch_sha256,
            artifact_dir=str(art.artifact_dir), worktree_path=str(wt),
        )

        try:
            svc.worktree_action(code_tid, "apply", expected_patch_sha256=art.patch_sha256, require_review_match=False)
            raise AssertionError("Expected PLAN_REVIEW_REQUIRED rejection without plan_paths")
        except BrokerDBError as exc:
            assert exc.code == ErrorCode.PLAN_REVIEW_REQUIRED, exc

        apply_res = svc.worktree_action(
            code_tid, "apply", expected_patch_sha256=art.patch_sha256,
            require_review_match=False, plan_paths=[str(plan_file)],
        )
        assert apply_res["status"] == "applied"
        assert (target_repo / "src/app.py").read_text(encoding="utf-8") == "print('v2-new-version')\\n"
        subprocess.run(["git", "add", "src/app.py"], cwd=target_repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "commit v2"], cwd=target_repo, check=True)

        # Seed a plan_apply_hook_checks record to confirm retention across old-version ops and disable
        with svc.db.immediate() as conn:
            cur = conn.execute(
                "INSERT INTO plan_apply_hook_checks("
                "task_id, turn_id, repo_root, patch_sha256, apply_category, plan_paths_json, plan_body_edits_json, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (code_tid, 1, str(tbase.repo_root), art.patch_sha256, None, json.dumps([str(plan_file)]), "[]", time.time()),
            )
            hook_check_id = int(cur.lastrowid)

        rejs = svc.db.list_plan_apply_rejections(code_tid, 1)
        assert len(rejs) == 1
        print(json.dumps({
            "loaded_file": agent_broker.__file__,
            "config_generation": cfg.config_generation,
            "plan_review_task_id": pr_tid,
            "code_task_id": code_tid,
            "apply_journal_id": apply_res["journal_id"],
            "rejection_id": int(rejs[0]["id"]),
            "rejection_reason_code": rejs[0]["reason_code"],
            "hook_check_id": hook_check_id,
        }))
        """
    )
    res_a = _run_py_with_src(
        NEW_SRC,
        step_a_code,
        {
            "expected_src": str(NEW_SRC),
            "cfg_path": str(cfg_path),
            "state_dir": str(state_dir),
            "target_repo": str(target_repo),
            "plan_repo": str(plan_repo),
            "plan_file": str(plan_file),
            "shared_dict": str(shared_dict),
        },
    )
    assert res_a["rejection_reason_code"] == "missing_plan_path"

    # ------------------------------------------------------------------
    # (b) Old version running on the SAME upgraded DB WHILE DB switch is ON:
    #     load_config, list_tasks, get_result, engine_status, create_task,
    #     cancel_task, and worktree_action("apply") ALL succeed with ZERO errors!
    # ------------------------------------------------------------------
    step_b_code = textwrap.dedent(
        """
        import json, subprocess, sys
        from pathlib import Path
        import agent_broker
        from agent_broker.git_ops import capture_immutable_artifact, create_worktree
        from agent_broker.models import AttemptStatus
        from agent_broker.runner import BrokerService

        args = json.loads(sys.argv[1])
        expected_src = Path(args["expected_src"]).resolve()
        assert Path(agent_broker.__file__).resolve().is_relative_to(expected_src), agent_broker.__file__

        cfg_path = Path(args["cfg_path"])
        state_dir = Path(args["state_dir"])
        target_repo = Path(args["target_repo"])
        new_code_tid = str(args["new_code_tid"])

        svc = BrokerService(config_path=cfg_path, state_dir=state_dir)
        cfg, warns = svc.load_config()
        assert warns == [], warns
        pub = svc.db.get_published_config(driver_buckets=svc.registry.driver_buckets())
        assert pub is not None and pub.config_generation == cfg.config_generation

        # Old version read/status/list/cancel tools work with zero errors
        tasks = svc.db.list_tasks(limit=20)
        assert any(t["task_id"] == new_code_tid for t in tasks)
        got = svc.get_result(new_code_tid)
        assert got["task_id"] == new_code_tid
        st = svc.engine_status(refresh=False)
        assert isinstance(st, dict)

        to_cancel = svc.create_task(role="explore", prompt="old cancel check", workdir=str(target_repo))
        cancel_res = svc.cancel_task(to_cancel["task_id"])
        assert cancel_res["state"] == "cancelled", cancel_res

        # Old version create_task + apply succeeds cleanly while DB switch is ON
        created = svc.create_task(
            role="implement",
            prompt="old version implement while switch enabled",
            workdir=str(target_repo),
        )
        old_tid = created["task_id"]
        old_task, _ = svc.db.get_task_and_turn(old_tid)
        wt = state_dir / "worktrees" / old_tid
        create_worktree(Path(old_task["repo_root"]), old_task["base_oid"], wt)
        (wt / "src/app.py").write_text("print('v3-old-while-enabled')\\n", encoding="utf-8")
        art = capture_immutable_artifact(wt, old_task["base_oid"], state_dir / "artifacts" / f"{old_tid}_t1")

        claim = svc.db.claim_attempt(cfg, old_tid, 1, 300, "old-s0")
        assert claim.claimed and claim.attempt_id
        svc.db.cas_start_running(claim.attempt_id, 301, "old-w0", 900)
        svc.db.cas_complete_attempt(
            claim.attempt_id,
            status=AttemptStatus.COMPLETED,
            summary={"ok": True},
            session_id="sess-old-enabled",
            patch_sha256=art.patch_sha256,
            artifact_dir=str(art.artifact_dir),
            worktree_path=str(wt),
        )

        res = svc.worktree_action(
            old_tid,
            "apply",
            expected_patch_sha256=art.patch_sha256,
            require_review_match=False,
        )
        assert res["status"] == "applied"
        assert not wt.exists()
        assert (target_repo / "src/app.py").read_text(encoding="utf-8") == "print('v3-old-while-enabled')\\n"
        subprocess.run(["git", "add", "src/app.py"], cwd=target_repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "commit v3 old"], cwd=target_repo, check=True)

        print(json.dumps({
            "loaded_file": agent_broker.__file__,
            "config_generation": cfg.config_generation,
            "old_task_id": old_tid,
            "old_journal_id": res["journal_id"],
        }))
        """
    )
    res_b = _run_py_with_src(
        old_src,
        step_b_code,
        {
            "expected_src": str(old_src),
            "cfg_path": str(cfg_path),
            "state_dir": str(state_dir),
            "target_repo": str(target_repo),
            "new_code_tid": res_a["code_task_id"],
        },
    )
    assert res_b["config_generation"] == res_a["config_generation"]

    # ------------------------------------------------------------------
    # (c) New version disables DB switch via _cmd_plan_gate("disable"):
    #     zero YAML edits needed; new version code apply immediately works without plan_paths.
    # ------------------------------------------------------------------
    step_c_code = textwrap.dedent(
        """
        import argparse, io, json, subprocess, sys
        from contextlib import redirect_stderr, redirect_stdout
        from pathlib import Path
        import agent_broker
        from agent_broker.cli import _cmd_plan_gate
        from agent_broker.git_ops import capture_immutable_artifact, create_worktree, inspect_repo_baseline
        from agent_broker.models import AttemptStatus
        from agent_broker.runner import BrokerService

        args = json.loads(sys.argv[1])
        expected_src = Path(args["expected_src"]).resolve()
        assert Path(agent_broker.__file__).resolve().is_relative_to(expected_src), agent_broker.__file__

        cfg_path = Path(args["cfg_path"])
        state_dir = Path(args["state_dir"])
        target_repo = Path(args["target_repo"])
        shared_dict = str(Path(args["shared_dict"]).resolve())

        out_dis, err_dis = io.StringIO(), io.StringIO()
        with redirect_stdout(out_dis), redirect_stderr(err_dis):
            rc_dis = _cmd_plan_gate(
                argparse.Namespace(action="disable", shared_dict=None, state_dir=str(state_dir))
            )
        assert rc_dis == 0, err_dis.getvalue()
        dis_payload = json.loads(out_dis.getvalue())
        assert dis_payload["enabled"] is False
        assert dis_payload["shared_rule_dictionary_path"] == shared_dict

        svc = BrokerService(config_path=cfg_path, state_dir=state_dir)
        cfg, warns = svc.load_config()
        assert warns == [], warns

        tbase = inspect_repo_baseline(target_repo, require_clean=True)
        tid, _ = svc.db.create_task(
            role="implement", mode="write", prompt="new version after disable",
            repo_root=str(tbase.repo_root), workdir=str(target_repo),
            target_branch=tbase.target_branch, base_oid=tbase.base_oid,
        )
        wt = state_dir / "worktrees" / tid
        create_worktree(tbase.repo_root, tbase.base_oid, wt)
        (wt / "src/app.py").write_text("print('v4-new-after-disable')\\n", encoding="utf-8")
        art = capture_immutable_artifact(wt, tbase.base_oid, state_dir / "artifacts" / f"{tid}_t1")
        claim = svc.db.claim_attempt(cfg, tid, 1, 400, "s4")
        assert claim.claimed and claim.attempt_id
        svc.db.cas_start_running(claim.attempt_id, 401, "w4", 900)
        svc.db.cas_complete_attempt(
            claim.attempt_id, status=AttemptStatus.COMPLETED, summary={"ok": True},
            session_id="sess-new-disabled", patch_sha256=art.patch_sha256,
            artifact_dir=str(art.artifact_dir), worktree_path=str(wt),
        )
        res = svc.worktree_action(
            tid, "apply", expected_patch_sha256=art.patch_sha256, require_review_match=False,
        )
        assert res["status"] == "applied"
        subprocess.run(["git", "add", "src/app.py"], cwd=target_repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "commit v4 new"], cwd=target_repo, check=True)
        print(json.dumps({
            "loaded_file": agent_broker.__file__,
            "config_generation": cfg.config_generation,
            "new_disabled_journal_id": res["journal_id"],
        }))
        """
    )
    res_c = _run_py_with_src(
        NEW_SRC,
        step_c_code,
        {
            "expected_src": str(NEW_SRC),
            "cfg_path": str(cfg_path),
            "state_dir": str(state_dir),
            "target_repo": str(target_repo),
            "shared_dict": str(shared_dict),
        },
    )
    assert res_c["config_generation"] == res_a["config_generation"]

    # ------------------------------------------------------------------
    # (d) Old version on the SAME upgraded DB after disable: apply succeeds cleanly!
    # ------------------------------------------------------------------
    step_d_code = textwrap.dedent(
        """
        import json, sys
        from pathlib import Path
        import agent_broker
        from agent_broker.git_ops import capture_immutable_artifact, create_worktree
        from agent_broker.models import AttemptStatus
        from agent_broker.runner import BrokerService

        args = json.loads(sys.argv[1])
        expected_src = Path(args["expected_src"]).resolve()
        assert Path(agent_broker.__file__).resolve().is_relative_to(expected_src), agent_broker.__file__

        cfg_path = Path(args["cfg_path"])
        state_dir = Path(args["state_dir"])
        target_repo = Path(args["target_repo"])

        svc = BrokerService(config_path=cfg_path, state_dir=state_dir)
        cfg, warns = svc.load_config()
        assert warns == [], warns

        created = svc.create_task(
            role="implement",
            prompt="old version implement after rollback",
            workdir=str(target_repo),
        )
        old_tid = created["task_id"]
        old_task, _ = svc.db.get_task_and_turn(old_tid)
        wt = state_dir / "worktrees" / old_tid
        create_worktree(Path(old_task["repo_root"]), old_task["base_oid"], wt)
        (wt / "src/app.py").write_text("print('v5-old-after-rollback')\\n", encoding="utf-8")
        art = capture_immutable_artifact(wt, old_task["base_oid"], state_dir / "artifacts" / f"{old_tid}_t1")

        claim = svc.db.claim_attempt(cfg, old_tid, 1, 500, "old-s5")
        assert claim.claimed and claim.attempt_id
        svc.db.cas_start_running(claim.attempt_id, 501, "old-w5", 900)
        svc.db.cas_complete_attempt(
            claim.attempt_id,
            status=AttemptStatus.COMPLETED,
            summary={"ok": True},
            session_id="sess-old-after-rollback",
            patch_sha256=art.patch_sha256,
            artifact_dir=str(art.artifact_dir),
            worktree_path=str(wt),
        )

        res = svc.worktree_action(
            old_tid,
            "apply",
            expected_patch_sha256=art.patch_sha256,
            require_review_match=False,
        )
        assert res["status"] == "applied"
        assert not wt.exists()
        assert (target_repo / "src/app.py").read_text(encoding="utf-8") == "print('v5-old-after-rollback')\\n"
        print(json.dumps({
            "loaded_file": agent_broker.__file__,
            "config_generation": cfg.config_generation,
            "old_task_id": old_tid,
            "old_journal_id": res["journal_id"],
        }))
        """
    )
    res_d = _run_py_with_src(
        old_src,
        step_d_code,
        {
            "expected_src": str(old_src),
            "cfg_path": str(cfg_path),
            "state_dir": str(state_dir),
            "target_repo": str(target_repo),
        },
    )
    assert res_d["config_generation"] == res_a["config_generation"]
    assert (target_repo / "src/app.py").read_text(encoding="utf-8") == "print('v5-old-after-rollback')\n"

    # ------------------------------------------------------------------
    # (e) Verify YAML remained old-format throughout and all tables/records/flags remain intact.
    # ------------------------------------------------------------------
    disk_text = cfg_path.read_text(encoding="utf-8")
    assert "require_plan_review_on_apply" not in disk_text
    assert "shared_rule_dictionary_path" not in disk_text
    assert set(yaml.safe_load(disk_text)["defaults"]["safety"].keys()) == {"extra_forbidden_models"}

    with sqlite3.connect(state_dir / "state.db") as conn:
        conn.row_factory = sqlite3.Row
        raw_db_yaml = conn.execute("SELECT raw_yaml FROM config_meta WHERE id=1").fetchone()[0]
        assert "require_plan_review_on_apply" not in raw_db_yaml
        assert "shared_rule_dictionary_path" not in raw_db_yaml
        assert set(yaml.safe_load(raw_db_yaml)["defaults"]["safety"].keys()) == {"extra_forbidden_models"}

        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {"plan_reviews", "plan_apply_rejections", "runtime_flags", "plan_apply_hook_checks"}.issubset(tables)

        aj_cols = {r["name"] for r in conn.execute("PRAGMA table_info(apply_journals)").fetchall()}
        assert {"apply_category", "plan_paths_json", "plan_body_edits_json"}.issubset(aj_cols)

        flags = dict(conn.execute("SELECT key, value FROM runtime_flags").fetchall())
        assert flags["plan_gate.enabled"] == "0"
        assert flags["plan_gate.shared_rule_dictionary_path"] == str(shared_dict.resolve())

        pr_row = conn.execute(
            "SELECT * FROM plan_reviews WHERE review_task_id=? AND review_turn_id=1",
            (res_a["plan_review_task_id"],),
        ).fetchone()
        assert pr_row is not None and int(pr_row["plan_part"]) == 2 and int(pr_row["converged"]) == 1

        rej_row = conn.execute(
            "SELECT * FROM plan_apply_rejections WHERE id=?",
            (res_a["rejection_id"],),
        ).fetchone()
        assert rej_row is not None and rej_row["reason_code"] == "missing_plan_path"

        hk_row = conn.execute(
            "SELECT * FROM plan_apply_hook_checks WHERE id=?",
            (res_a["hook_check_id"],),
        ).fetchone()
        assert hk_row is not None and hk_row["task_id"] == res_a["code_task_id"]

        j_old = conn.execute(
            "SELECT * FROM apply_journals WHERE journal_id=?",
            (res_d["old_journal_id"],),
        ).fetchone()
        assert j_old is not None and j_old["status"] == "applied"
        assert j_old["apply_category"] is None
        assert j_old["plan_paths_json"] is None
        assert j_old["plan_body_edits_json"] is None


def test_unupgraded_legacy_db_hook_treats_off_and_disable_restores_hook_for_old_and_new(
    tmp_path: Path,
) -> None:
    """Verify:
    1. On a legacy DB created by OLD_SRC (no ``runtime_flags`` table), NEW hook treats switch as
       OFF, allows code apply without plan, and does NOT create new tables.
    2. After NEW_SRC upgrades DB & enables switch, NEW hook denies unreviewed old-session code
       apply and records ``plan_apply_rejections``.
    3. After ``_cmd_plan_gate('disable')``, NEW hook immediately allows unreviewed code apply for
       both old and new sessions; config stays old-format; tables/columns/history stay intact.
    """
    old_src = _require_expected_old_src()

    state_dir = tmp_path / "state"
    cfg_path = tmp_path / "config.yaml"
    cache_dir = tmp_path / "hook_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "rule_dict_mode").write_text("enforce\n", encoding="utf-8")
    shared_dict = _write_shared_rule_dict(tmp_path / "shared_rules" / "rule_dictionary.md")
    target_repo = _init_git_repo(
        tmp_path / "target_repo",
        {"README.md": "hello\n", "src/app.py": "print('v1')\n"},
    )

    # 1. Legacy DB created strictly by OLD_SRC (no runtime_flags / plan_reviews / hook_checks tables)
    legacy_init_code = textwrap.dedent(
        """
        import json, os, sys
        from pathlib import Path
        import agent_broker
        from agent_broker.config import DEFAULT_CONFIG_YAML
        from agent_broker.git_ops import capture_immutable_artifact, create_worktree
        from agent_broker.models import AttemptStatus, QuotaSnapshot, WindowUsage
        from agent_broker.proc import compute_cred_fingerprint
        from agent_broker.runner import BrokerService

        a = json.loads(sys.argv[1])
        assert Path(agent_broker.__file__).resolve().is_relative_to(Path(a["expected_src"]).resolve())
        cfg_path = Path(a["cfg_path"])
        cfg_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
        os.chmod(cfg_path, 0o600)

        state_dir = Path(a["state_dir"])
        repo = Path(a["target_repo"])
        svc = BrokerService(config_path=cfg_path, state_dir=state_dir)
        cfg, warns = svc.load_config()
        assert warns == [], warns
        for acc_id, drv, bucket in (("agy_acc01", "agy", "gemini"), ("codex_acc01", "codex", "default")):
            seq = svc.db.acquire_probe_lease(acc_id, 10.0)
            assert seq is not None
            svc.db.commit_probe_snapshot(
                cfg, acc_id, f"{acc_id}@example.com", compute_cred_fingerprint([]), seq, 1.0,
                [QuotaSnapshot("", drv, bucket, {"5h": WindowUsage("5h", 5.0), "7d": WindowUsage("7d", 5.0)}, True, seq, 1.0, 2.0)],
            )

        created = svc.create_task(role="implement", prompt="legacy code edit", workdir=str(repo))
        tid = created["task_id"]
        task, _ = svc.db.get_task_and_turn(tid)
        wt = state_dir / "worktrees" / tid
        create_worktree(Path(task["repo_root"]), task["base_oid"], wt)
        (wt / "src/app.py").write_text("print('legacy-before-upgrade')\\n", encoding="utf-8")
        art = capture_immutable_artifact(wt, task["base_oid"], state_dir / "artifacts" / f"{tid}_t1")
        cl = svc.db.claim_attempt(cfg, tid, 1, 111, "leg-s1")
        assert cl.claimed and cl.attempt_id
        svc.db.cas_start_running(cl.attempt_id, 112, "leg-w1", 900)
        svc.db.cas_complete_attempt(
            cl.attempt_id, status=AttemptStatus.COMPLETED, summary={"ok": True},
            session_id="sess-leg", patch_sha256=art.patch_sha256,
            artifact_dir=str(art.artifact_dir), worktree_path=str(wt),
        )
        print(json.dumps({"task_id": tid, "patch_sha256": art.patch_sha256}))
        """
    )
    leg_task = _run_py_with_src(
        old_src,
        legacy_init_code,
        {
            "expected_src": str(old_src),
            "cfg_path": str(cfg_path),
            "state_dir": str(state_dir),
            "target_repo": str(target_repo),
        },
    )

    with sqlite3.connect(state_dir / "state.db") as conn:
        tables_before = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "runtime_flags" not in tables_before

    # NEW hook on unupgraded DB: treats missing runtime_flags as switch OFF (allow) and does NOT create tables!
    hook_probe_code = textwrap.dedent(
        """
        import json, sys
        from pathlib import Path
        import agent_broker
        from agent_broker.principle_hook import handle_hook

        a = json.loads(sys.argv[1])
        assert Path(agent_broker.__file__).resolve().is_relative_to(Path(a["expected_src"]).resolve())
        payload = json.dumps({
            "conversationId": "conv-rb-1",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "agent-broker",
                    "ToolName": "worktree_action",
                    "Arguments": {
                        "task_id": a["task_id"],
                        "action": "apply",
                        "expected_patch_sha256": a["patch_sha256"],
                    },
                },
            },
        })
        out = handle_hook("agy-pre-tool", payload, cache_dir=a["cache_dir"], state_dir=a["state_dir"])
        print(json.dumps({"out": out}))
        """
    )
    hk_unupgraded = _run_py_with_src(
        NEW_SRC,
        hook_probe_code,
        {
            "expected_src": str(NEW_SRC),
            "task_id": leg_task["task_id"],
            "patch_sha256": leg_task["patch_sha256"],
            "cache_dir": str(cache_dir),
            "state_dir": str(state_dir),
        },
    )
    assert hk_unupgraded["out"] == '{"decision":"allow"}\n'

    with sqlite3.connect(state_dir / "state.db") as conn:
        tables_after_hook = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "runtime_flags" not in tables_after_hook

    # 2. Upgrade DB & enable plan-gate -> NEW hook now DENIES that exact old-session task!
    toggle_code = textwrap.dedent(
        """
        import argparse, io, json, sys
        from contextlib import redirect_stderr, redirect_stdout
        from agent_broker.cli import _cmd_plan_gate

        a = json.loads(sys.argv[1])
        ob, eb = io.StringIO(), io.StringIO()
        with redirect_stdout(ob), redirect_stderr(eb):
            rc = _cmd_plan_gate(argparse.Namespace(action=a["action"], shared_dict=a.get("shared_dict"), state_dir=a["state_dir"]))
        assert rc == 0, eb.getvalue()
        print(json.dumps(json.loads(ob.getvalue())))
        """
    )
    en_res = _run_py_with_src(
        NEW_SRC,
        toggle_code,
        {"action": "enable", "shared_dict": str(shared_dict), "state_dir": str(state_dir)},
    )
    assert en_res["enabled"] is True

    hk_enabled = _run_py_with_src(
        NEW_SRC,
        hook_probe_code,
        {
            "expected_src": str(NEW_SRC),
            "task_id": leg_task["task_id"],
            "patch_sha256": leg_task["patch_sha256"],
            "cache_dir": str(cache_dir),
            "state_dir": str(state_dir),
        },
    )
    assert json.loads(hk_enabled["out"])["decision"] == "deny"

    # 3. Disable plan-gate -> NEW hook immediately ALLOWS again, OLD_SRC applies cleanly, history preserved!
    dis_res = _run_py_with_src(
        NEW_SRC,
        toggle_code,
        {"action": "disable", "shared_dict": None, "state_dir": str(state_dir)},
    )
    assert dis_res["enabled"] is False

    hk_disabled = _run_py_with_src(
        NEW_SRC,
        hook_probe_code,
        {
            "expected_src": str(NEW_SRC),
            "task_id": leg_task["task_id"],
            "patch_sha256": leg_task["patch_sha256"],
            "cache_dir": str(cache_dir),
            "state_dir": str(state_dir),
        },
    )
    assert hk_disabled["out"] == '{"decision":"allow"}\n'

    old_apply_code = textwrap.dedent(
        """
        import json, sys
        from pathlib import Path
        import agent_broker
        from agent_broker.runner import BrokerService

        a = json.loads(sys.argv[1])
        assert Path(agent_broker.__file__).resolve().is_relative_to(Path(a["expected_src"]).resolve())
        svc = BrokerService(config_path=Path(a["cfg_path"]), state_dir=Path(a["state_dir"]))
        res = svc.worktree_action(
            a["task_id"], "apply", expected_patch_sha256=a["patch_sha256"], require_review_match=False
        )
        print(json.dumps(res))
        """
    )
    applied_old = _run_py_with_src(
        old_src,
        old_apply_code,
        {
            "expected_src": str(old_src),
            "cfg_path": str(cfg_path),
            "state_dir": str(state_dir),
            "task_id": leg_task["task_id"],
            "patch_sha256": leg_task["patch_sha256"],
        },
    )
    assert applied_old["status"] == "applied"
    assert (target_repo / "src/app.py").read_text(encoding="utf-8") == "print('legacy-before-upgrade')\n"

    # Verify old-format YAML and historical rejection row + tables/columns remain intact
    assert set(yaml.safe_load(cfg_path.read_text(encoding="utf-8"))["defaults"]["safety"].keys()) == {
        "extra_forbidden_models"
    }
    with sqlite3.connect(state_dir / "state.db") as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {"plan_reviews", "plan_apply_rejections", "runtime_flags", "plan_apply_hook_checks"}.issubset(tables)
        aj_cols = {r[1] for r in conn.execute("PRAGMA table_info(apply_journals)").fetchall()}
        assert {"apply_category", "plan_paths_json", "plan_body_edits_json"}.issubset(aj_cols)
        rej_cnt = conn.execute(
            "SELECT COUNT(*) FROM plan_apply_rejections WHERE task_id=?", (leg_task["task_id"],)
        ).fetchone()[0]
        assert rej_cnt == 1
