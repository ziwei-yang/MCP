"""T6 / R6 full rollback verification across upgraded state.db between new and old agent_broker src.

Runs each version in an isolated Python subprocess with ``PYTHONPATH`` explicitly pinned to
either this workspace's ``src/`` (new version) or ``/Users/hft/Proj/mcp/src`` (old master
baseline). Calls Python APIs directly rather than CLI/MCP entrypoints so the worker
anti-recursion guard (``AGENT_BROKER_WORKER=1``) is preserved untouched.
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
        from agent_broker.models import SafetyDefaults

        expected_src = Path(json.loads(sys.argv[1])["expected_src"]).resolve()
        loaded_file = Path(agent_broker.__file__).resolve()
        has_plan_review_module = (expected_src / "agent_broker" / "plan_review.py").exists()
        has_new_safety_field = hasattr(SafetyDefaults(), "require_plan_review_on_apply")
        print(json.dumps({
            "loaded_file": str(loaded_file),
            "under_expected_src": loaded_file.is_relative_to(expected_src),
            "has_plan_review_module": has_plan_review_module,
            "has_new_safety_field": has_new_safety_field,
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
    if probe["has_plan_review_module"] or probe["has_new_safety_field"]:
        pytest.skip(
            f"Source at {OLD_SRC} already contains principle-gates changes "
            f"(plan_review.py={probe['has_plan_review_module']}, "
            f"require_plan_review_on_apply={probe['has_new_safety_field']}); "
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


def test_full_rollback_on_upgraded_db_matches_r6_procedure(tmp_path: Path) -> None:
    """Verify R6 rollback steps (a)-(e) end-to-end on the same isolated upgraded state.db."""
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
    # (a) New version: init DB, publish config with both new keys,
    #     produce >=1 plan_review, >=1 plan_apply_rejection, >=1 apply_journal.
    # ------------------------------------------------------------------
    step_a_code = textwrap.dedent(
        """
        import json, os, subprocess, sys
        from pathlib import Path
        import yaml
        import agent_broker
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

        d = yaml.safe_load(DEFAULT_CONFIG_YAML)
        d["defaults"]["safety"]["require_plan_review_on_apply"] = True
        d["defaults"]["safety"]["shared_rule_dictionary_path"] = shared_dict
        cfg_path.write_text(yaml.safe_dump(d, sort_keys=False), encoding="utf-8")
        os.chmod(cfg_path, 0o600)

        svc = BrokerService(config_path=cfg_path, state_dir=state_dir)
        cfg, warns = svc.load_config()
        assert warns == [], warns
        assert cfg.safety_defaults.require_plan_review_on_apply is True
        assert cfg.safety_defaults.shared_rule_dictionary_path == shared_dict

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
        # Commit so target_repo returns to a clean baseline for step (d)
        subprocess.run(["git", "add", "src/app.py"], cwd=target_repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "commit v2"], cwd=target_repo, check=True)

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
    # (b) Direct switch to old version while new keys remain MUST fail!
    # ------------------------------------------------------------------
    step_b_code = textwrap.dedent(
        """
        import json, sys
        from pathlib import Path
        import agent_broker
        from agent_broker.config import ConfigValidationError
        from agent_broker.runner import BrokerService

        args = json.loads(sys.argv[1])
        expected_src = Path(args["expected_src"]).resolve()
        assert Path(agent_broker.__file__).resolve().is_relative_to(expected_src), agent_broker.__file__

        svc = BrokerService(config_path=Path(args["cfg_path"]), state_dir=Path(args["state_dir"]))
        disk_err = None
        db_err = None
        try:
            svc.load_config()
        except ConfigValidationError as exc:
            disk_err = f"{type(exc).__name__}: {exc}"
        try:
            svc.db.get_published_config(driver_buckets=svc.registry.driver_buckets())
        except ConfigValidationError as exc:
            db_err = f"{type(exc).__name__}: {exc}"

        print(json.dumps({
            "loaded_file": agent_broker.__file__,
            "load_config_error": disk_err,
            "db_published_config_error": db_err,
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
        },
    )
    assert res_b["load_config_error"] is not None
    assert "Unknown key(s) in defaults.safety" in res_b["load_config_error"]
    assert "require_plan_review_on_apply" in res_b["load_config_error"]
    assert "shared_rule_dictionary_path" in res_b["load_config_error"]
    assert res_b["db_published_config_error"] is not None
    assert "Unknown key(s) in defaults.safety" in res_b["db_published_config_error"]

    # ------------------------------------------------------------------
    # (c) New version publishes old-format YAML with BOTH new keys removed;
    #     verify both disk config.yaml and DB config_meta.raw_yaml are old format.
    # ------------------------------------------------------------------
    step_c_code = textwrap.dedent(
        """
        import json, os, sys
        from pathlib import Path
        import yaml
        import agent_broker
        from agent_broker.config import DEFAULT_CONFIG_YAML
        from agent_broker.runner import BrokerService

        args = json.loads(sys.argv[1])
        expected_src = Path(args["expected_src"]).resolve()
        assert Path(agent_broker.__file__).resolve().is_relative_to(expected_src), agent_broker.__file__

        cfg_path = Path(args["cfg_path"])
        state_dir = Path(args["state_dir"])
        d_old = yaml.safe_load(DEFAULT_CONFIG_YAML)
        d_old["defaults"]["safety"].pop("require_plan_review_on_apply", None)
        d_old["defaults"]["safety"].pop("shared_rule_dictionary_path", None)
        old_yaml = yaml.safe_dump(d_old, sort_keys=False)
        cfg_path.write_text(old_yaml, encoding="utf-8")
        os.chmod(cfg_path, 0o600)

        svc = BrokerService(config_path=cfg_path, state_dir=state_dir)
        cfg, warns = svc.load_config()
        assert warns == [], warns
        assert cfg.safety_defaults.require_plan_review_on_apply is False
        assert cfg.safety_defaults.shared_rule_dictionary_path is None
        print(json.dumps({
            "loaded_file": agent_broker.__file__,
            "config_generation": cfg.config_generation,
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
        },
    )
    assert res_c["config_generation"] > res_a["config_generation"]

    disk_text = cfg_path.read_text(encoding="utf-8")
    assert "require_plan_review_on_apply" not in disk_text
    assert "shared_rule_dictionary_path" not in disk_text
    disk_parsed = yaml.safe_load(disk_text)
    assert set(disk_parsed["defaults"]["safety"].keys()) == {"extra_forbidden_models"}

    with sqlite3.connect(state_dir / "state.db") as conn:
        raw_db_yaml = conn.execute("SELECT raw_yaml FROM config_meta WHERE id=1").fetchone()[0]
    assert "require_plan_review_on_apply" not in raw_db_yaml
    assert "shared_rule_dictionary_path" not in raw_db_yaml
    db_parsed = yaml.safe_load(raw_db_yaml)
    assert set(db_parsed["defaults"]["safety"].keys()) == {"extra_forbidden_models"}

    # ------------------------------------------------------------------
    # (d) Old version on the SAME upgraded DB: create task, capture artifact,
    #     and apply once -> must succeed cleanly!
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
        (wt / "src/app.py").write_text("print('v3-old-version-after-rollback')\\n", encoding="utf-8")
        art = capture_immutable_artifact(wt, old_task["base_oid"], state_dir / "artifacts" / f"{old_tid}_t1")

        claim = svc.db.claim_attempt(cfg, old_tid, 1, 300, "old-s0")
        assert claim.claimed and claim.attempt_id
        svc.db.cas_start_running(claim.attempt_id, 301, "old-w0", 900)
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
        assert (target_repo / "src/app.py").read_text(encoding="utf-8") == "print('v3-old-version-after-rollback')\\n"
        print(json.dumps({
            "loaded_file": agent_broker.__file__,
            "config_generation": cfg.config_generation,
            "old_task_id": old_tid,
            "old_journal_id": res["journal_id"],
            "old_patch_sha256": art.patch_sha256,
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
    assert res_d["config_generation"] == res_c["config_generation"]
    assert (target_repo / "src/app.py").read_text(encoding="utf-8") == "print('v3-old-version-after-rollback')\n"

    # ------------------------------------------------------------------
    # (e) Verify newly added tables, columns, and step (a) records remain intact.
    # ------------------------------------------------------------------
    with sqlite3.connect(state_dir / "state.db") as conn:
        conn.row_factory = sqlite3.Row
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "plan_reviews" in tables
        assert "plan_apply_rejections" in tables

        aj_cols = {r["name"] for r in conn.execute("PRAGMA table_info(apply_journals)").fetchall()}
        assert {"apply_category", "plan_paths_json", "plan_body_edits_json"}.issubset(aj_cols)

        pr_row = conn.execute(
            "SELECT * FROM plan_reviews WHERE review_task_id=? AND review_turn_id=1",
            (res_a["plan_review_task_id"],),
        ).fetchone()
        assert pr_row is not None
        assert int(pr_row["plan_part"]) == 2
        assert int(pr_row["converged"]) == 1

        rej_row = conn.execute(
            "SELECT * FROM plan_apply_rejections WHERE id=?",
            (res_a["rejection_id"],),
        ).fetchone()
        assert rej_row is not None
        assert rej_row["task_id"] == res_a["code_task_id"]
        assert rej_row["reason_code"] == "missing_plan_path"

        j_new = conn.execute(
            "SELECT * FROM apply_journals WHERE journal_id=?",
            (res_a["apply_journal_id"],),
        ).fetchone()
        assert j_new is not None
        assert j_new["status"] == "applied"
        assert j_new["plan_paths_json"] is not None

        j_old = conn.execute(
            "SELECT * FROM apply_journals WHERE journal_id=?",
            (res_d["old_journal_id"],),
        ).fetchone()
        assert j_old is not None
        assert j_old["task_id"] == res_d["old_task_id"]
        assert j_old["status"] == "applied"
        assert j_old["apply_category"] is None
        assert j_old["plan_paths_json"] is None
        assert j_old["plan_body_edits_json"] is None
