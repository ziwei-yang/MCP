"""T14 dual-version coexistence acceptance, review-record failure chains, and DB contention tests.

Verifies the contract from ``wip/principle_gates/plan.md`` ("上线方式：新旧两个版本同时正常工作"
and T14) using an isolated SQLite DB shared between:
- ``OLD_SRC=/Users/hft/Proj/mcp/src`` (loaded in subprocesses via ``PYTHONPATH``), and
- ``NEW_SRC=<this worktree>/src`` (loaded in-process / via ``PYTHONPATH``).

All files, repos, configs, hook caches, and SQLite DBs live strictly inside pytest ``tmp_path``.
No CLI entrypoints are invoked (preserving ``AGENT_BROKER_WORKER=1`` compatibility).
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import textwrap
import time
from contextlib import redirect_stderr, redirect_stdout
from typing import Any

import pytest
import yaml

import agent_broker
from agent_broker.adapters.base import LaunchPlan, ParsedTurnResult
from agent_broker.analytics import build_report
from agent_broker.cli import _cmd_plan_gate
from agent_broker.config import DEFAULT_CONFIG_YAML
from agent_broker.db import BrokerDBError
from agent_broker.git_ops import (
    apply_task,
    capture_immutable_artifact,
    create_worktree,
    inspect_repo_baseline,
)
from agent_broker.models import (
    AttemptStatus,
    ErrorCode,
    QuotaSnapshot,
    ReviewVerdict,
    WindowUsage,
)
from agent_broker.plan_review import (
    MALFORMED_PLAN_DECLARATION_CODE,
    PLAN_BODY_END_MARKER,
    PlanReviewSettlement,
    build_plan_review_binding,
    find_matching_plan_body_edit_journal,
)
import agent_broker.principle_hook as ph
from agent_broker.principle_hook import handle_hook
from agent_broker.proc import compute_cred_fingerprint
from agent_broker.router import compute_subject_hash, make_quota_scope_id
from agent_broker.runner import BrokerService

NEW_SRC = Path(__file__).resolve().parents[1] / "src"
OLD_SRC = Path("/Users/hft/Proj/mcp/src")
AGY_ALLOW = '{"decision":"allow"}\n'


# ---------------------------------------------------------------------------
# Subprocess & fixture helpers (strictly isolated under tmp_path)
# ---------------------------------------------------------------------------


def _run_py_with_src(src_dir: Path, code: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Run ``code`` in a child Python process with ``PYTHONPATH=src_dir``."""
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
    """Ensure OLD_SRC is readable and is genuinely the pre-principle-gates baseline."""
    cfg_py = OLD_SRC / "agent_broker" / "config.py"
    if not OLD_SRC.is_dir() or not cfg_py.is_file():
        pytest.skip(f"Old baseline source not readable at {OLD_SRC}")
    probe_code = textwrap.dedent(
        """
        import json, sys
        from pathlib import Path
        import agent_broker
        from agent_broker import db as db_mod

        expected_src = Path(json.loads(sys.argv[1])["expected_src"]).resolve()
        loaded_file = Path(agent_broker.__file__).resolve()
        print(json.dumps({
            "loaded_file": str(loaded_file),
            "under_expected_src": loaded_file.is_relative_to(expected_src),
            "has_plan_review_module": (expected_src / "agent_broker" / "plan_review.py").exists(),
            "has_runtime_flags": "runtime_flags" in getattr(db_mod, "SCHEMA_SQL", ""),
        }))
        """
    )
    probe = _run_py_with_src(OLD_SRC, probe_code, {"expected_src": str(OLD_SRC)})
    if not probe["under_expected_src"]:
        pytest.skip(f"PYTHONPATH={OLD_SRC} resolved to {probe['loaded_file']}")
    if probe["has_plan_review_module"] or probe["has_runtime_flags"]:
        pytest.skip(f"{OLD_SRC} already has principle-gates changes")
    return OLD_SRC


def _init_git_repo(path: Path, files: dict[str, str] | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    base_files = {"README.md": "hello\n", "src/app.py": "print('v1')\n"}
    if files:
        base_files.update(files)
    for rel, content in base_files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


def _commit_all(repo: Path, msg: str = "commit") -> str:
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", msg], cwd=repo, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


def _write_shared_rule_dict(path: Path) -> Path:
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


def _write_plan(
    path: Path,
    body: str = "# Compat Plan\n\n## Part 1\nLogic.\n\n## Part 2\nDetails.\n",
    *,
    with_marker: bool = True,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if with_marker:
        path.write_text(f"{body}{PLAN_BODY_END_MARKER}\n## 评审记录\n初始。\n", encoding="utf-8")
    else:
        path.write_text(body, encoding="utf-8")
    return path


def _setup_cache_dir(tmp_path: Path, mode: str = "enforce", name: str = "hook_cache") -> Path:
    cdir = tmp_path / name
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "rule_dict_mode").write_text(mode + "\n", encoding="utf-8")
    return cdir


def _set_plan_gate(state_dir: Path, action: str, shared_dict: Path | None = None) -> dict[str, Any]:
    out_buf, err_buf = io.StringIO(), io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        rc = _cmd_plan_gate(
            argparse.Namespace(
                action=action,
                shared_dict=str(shared_dict) if shared_dict is not None else None,
                state_dir=str(state_dir),
            )
        )
    assert rc == 0, f"_cmd_plan_gate({action}) failed: {err_buf.getvalue()}"
    return json.loads(out_buf.getvalue())


def _setup_new_service(
    tmp_path: Path,
    *,
    enable_gate: bool = True,
    shared_dict: Path | None = None,
    custom_cfg_dict: dict[str, Any] | None = None,
) -> tuple[BrokerService, Path, Path, Path]:
    assert Path(agent_broker.__file__).resolve().is_relative_to(NEW_SRC.resolve())
    cfg_path = tmp_path / "config.yaml"
    state_dir = tmp_path / "state"
    if shared_dict is None:
        shared_dict = _write_shared_rule_dict(tmp_path / "shared_rules" / "rule_dictionary.md")

    if custom_cfg_dict is not None:
        cfg_path.write_text(yaml.safe_dump(custom_cfg_dict, sort_keys=False), encoding="utf-8")
    else:
        cfg_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
    os.chmod(cfg_path, 0o600)

    if enable_gate:
        _set_plan_gate(state_dir, "enable", shared_dict)
    else:
        _set_plan_gate(state_dir, "disable", None)

    svc = BrokerService(config_path=cfg_path, state_dir=state_dir)
    cfg, warns = svc.load_config()
    assert warns == [], warns
    _seed_quotas(svc, cfg)
    return svc, cfg_path, state_dir, shared_dict


def _seed_quotas(svc: BrokerService, cfg: Any) -> None:
    now = time.time()
    for acc_id, drv, bucket, sub in (
        ("agy_acc01", "agy", "gemini", "agy@example.com"),
        ("codex_acc01", "codex", "default", "codex@example.com"),
        ("claude_acc01", "claude", "default", "claude@example.com"),
        ("minimax_acc01", "minimax", "default", "minimax:abc@api.minimaxi.com"),
    ):
        if acc_id not in cfg.accounts:
            continue
        sh = compute_subject_hash(sub)
        sc = make_quota_scope_id(drv, sh, bucket)
        seq = svc.db.acquire_probe_lease(acc_id, 10.0)
        if seq is not None:
            svc.db.commit_probe_snapshot(
                cfg,
                acc_id,
                sub,
                compute_cred_fingerprint([]),
                seq,
                now - 2.0,
                [
                    QuotaSnapshot(
                        sc,
                        drv,
                        bucket,
                        {
                            "5h": WindowUsage("5h", 5.0, now + 3600.0, required=True),
                            "7d": WindowUsage("7d", 5.0, now + 5 * 86400.0, required=True),
                        },
                        True,
                        seq,
                        now - 2.0,
                        now - 1.0,
                        source="test",
                    )
                ],
                now=now,
            )


def _agy_apply_payload(
    *,
    task_id: str,
    expected_patch_sha256: str | None = None,
    note: str = "",
    require_review_match: Any = None,
    plan_paths: Any = None,
    apply_category: str | None = None,
    conv_id: str = "conv-compat-1",
) -> str:
    inner: dict[str, Any] = {"task_id": task_id, "action": "apply"}
    if expected_patch_sha256 is not None:
        inner["expected_patch_sha256"] = expected_patch_sha256
    if note:
        inner["note"] = note
    if require_review_match is not None:
        inner["require_review_match"] = require_review_match
    if plan_paths is not None:
        inner["plan_paths"] = plan_paths
    if apply_category is not None:
        inner["apply_category"] = apply_category
    return json.dumps(
        {
            "conversationId": conv_id,
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "agent-broker",
                    "ToolName": "worktree_action",
                    "Arguments": inner,
                },
            },
        },
        ensure_ascii=False,
    )


def _claude_apply_payload(
    *,
    task_id: str,
    expected_patch_sha256: str | None = None,
    note: str = "",
    require_review_match: bool | None = None,
    plan_paths: list[str] | None = None,
    apply_category: str | None = None,
    session_id: str = "sess-claude-compat-1",
    cwd: str = "",
) -> str:
    ti: dict[str, Any] = {"task_id": task_id, "action": "apply"}
    if expected_patch_sha256 is not None:
        ti["expected_patch_sha256"] = expected_patch_sha256
    if note:
        ti["note"] = note
    if require_review_match is not None:
        ti["require_review_match"] = require_review_match
    if plan_paths is not None:
        ti["plan_paths"] = plan_paths
    if apply_category is not None:
        ti["apply_category"] = apply_category
    payload: dict[str, Any] = {
        "session_id": session_id,
        "tool_name": "mcp__agent-broker__worktree_action",
        "tool_input": ti,
    }
    if cwd:
        payload["cwd"] = cwd
    return json.dumps(payload, ensure_ascii=False)


def _old_create_completed_write_task(
    old_src: Path,
    *,
    cfg_path: Path,
    state_dir: Path,
    repo: Path,
    edits: dict[str, str | None],
    prompt: str = "old session implement change",
    extra_turns: list[str] | None = None,
) -> tuple[str, str, Path]:
    """Use OLD_SRC BrokerService to create a write task (and optional reply_task turns) and complete its artifact."""
    code = textwrap.dedent(
        """
        import json, sys
        from pathlib import Path
        import agent_broker
        from agent_broker.git_ops import capture_immutable_artifact, create_worktree
        from agent_broker.models import AttemptStatus
        from agent_broker.runner import BrokerService

        a = json.loads(sys.argv[1])
        assert Path(agent_broker.__file__).resolve().is_relative_to(Path(a["expected_src"]).resolve())
        svc = BrokerService(config_path=Path(a["cfg_path"]), state_dir=Path(a["state_dir"]))
        cfg, warns = svc.load_config()
        assert warns == [], warns

        created = svc.create_task(role="implement", prompt=a["prompt"], workdir=a["repo"])
        tid = created["task_id"]
        task, _ = svc.db.get_task_and_turn(tid)
        wt = Path(a["state_dir"]) / "worktrees" / tid
        create_worktree(Path(task["repo_root"]), task["base_oid"], wt)

        extra_turns = a.get("extra_turns") or []
        edits = a["edits"]

        def _apply_edits():
            for rel, content in edits.items():
                fp = wt / rel
                if content is None:
                    if fp.exists() or fp.is_symlink():
                        fp.unlink()
                else:
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text(content, encoding="utf-8")

        if not extra_turns:
            _apply_edits()
        art1 = capture_immutable_artifact(wt, task["base_oid"], Path(a["state_dir"]) / "artifacts" / f"{tid}_t1")
        c1 = svc.db.claim_attempt(cfg, tid, 1, 101, "old-s1")
        assert c1.claimed and c1.attempt_id
        svc.db.cas_start_running(c1.attempt_id, 102, "old-w1", 900)
        svc.db.cas_complete_attempt(
            c1.attempt_id,
            status=AttemptStatus.COMPLETED,
            summary={"ok": True},
            session_id=f"sess-old-{tid}",
            patch_sha256=art1.patch_sha256,
            artifact_dir=str(art1.artifact_dir),
            worktree_path=str(wt),
        )
        last_sha = art1.patch_sha256

        for idx, next_prompt in enumerate(extra_turns, start=2):
            svc.reply_task(tid, expected_turn_id=idx - 1, prompt=next_prompt)
            if idx == len(extra_turns) + 1:
                _apply_edits()
            art_n = capture_immutable_artifact(wt, task["base_oid"], Path(a["state_dir"]) / "artifacts" / f"{tid}_t{idx}")
            cn = svc.db.claim_attempt(cfg, tid, idx, 100 + idx, f"old-s{idx}")
            assert cn.claimed and cn.attempt_id
            svc.db.cas_start_running(cn.attempt_id, 200 + idx, f"old-w{idx}", 900)
            svc.db.cas_complete_attempt(
                cn.attempt_id,
                status=AttemptStatus.COMPLETED,
                summary={"ok": True},
                session_id=f"sess-old-{tid}",
                patch_sha256=art_n.patch_sha256,
                artifact_dir=str(art_n.artifact_dir),
                worktree_path=str(wt),
            )
            last_sha = art_n.patch_sha256

        print(json.dumps({"task_id": tid, "patch_sha256": last_sha, "worktree": str(wt)}))
        """
    )
    res = _run_py_with_src(
        old_src,
        code,
        {
            "expected_src": str(old_src),
            "cfg_path": str(cfg_path),
            "state_dir": str(state_dir),
            "repo": str(repo),
            "edits": edits,
            "prompt": prompt,
            "extra_turns": extra_turns or [],
        },
    )
    return res["task_id"], res["patch_sha256"], Path(res["worktree"])


def _old_worktree_action(
    old_src: Path,
    *,
    cfg_path: Path,
    state_dir: Path,
    task_id: str,
    action: str,
    expected_patch_sha256: str | None = None,
    require_review_match: bool = False,
    resolution: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    """Call OLD_SRC BrokerService.worktree_action and return either ok result or serialized BrokerDBError."""
    code = textwrap.dedent(
        """
        import json, sys
        from pathlib import Path
        import agent_broker
        from agent_broker.db import BrokerDBError
        from agent_broker.runner import BrokerService

        a = json.loads(sys.argv[1])
        assert Path(agent_broker.__file__).resolve().is_relative_to(Path(a["expected_src"]).resolve())
        svc = BrokerService(config_path=Path(a["cfg_path"]), state_dir=Path(a["state_dir"]))
        try:
            res = svc.worktree_action(
                a["task_id"],
                a["action"],
                expected_patch_sha256=a.get("expected_patch_sha256"),
                require_review_match=bool(a.get("require_review_match", False)),
                resolution=a.get("resolution"),
                note=a.get("note", ""),
            )
            print(json.dumps({"ok": True, "result": res}))
        except BrokerDBError as exc:
            print(json.dumps({"ok": False, "error_code": exc.code.value, "message": str(exc)}))
        """
    )
    return _run_py_with_src(
        old_src,
        code,
        {
            "expected_src": str(old_src),
            "cfg_path": str(cfg_path),
            "state_dir": str(state_dir),
            "task_id": task_id,
            "action": action,
            "expected_patch_sha256": expected_patch_sha256,
            "require_review_match": require_review_match,
            "resolution": resolution,
            "note": note,
        },
    )


def _new_create_completed_write_task(
    svc: BrokerService,
    repo: Path,
    edits: dict[str, str | None],
    *,
    prompt: str = "new session implement change",
) -> tuple[str, str, Path]:
    created = svc.create_task(role="implement", prompt=prompt, workdir=str(repo))
    tid = created["task_id"]
    task, _ = svc.db.get_task_and_turn(tid)
    wt = svc.state_dir / "worktrees" / tid
    create_worktree(Path(task["repo_root"]), task["base_oid"], wt)
    for rel, content in edits.items():
        fp = wt / rel
        if content is None:
            if fp.exists() or fp.is_symlink():
                fp.unlink()
        else:
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")
    art = capture_immutable_artifact(wt, task["base_oid"], svc.state_dir / "artifacts" / f"{tid}_t1")
    cfg = svc.db.get_published_config()
    assert cfg is not None
    c1 = svc.db.claim_attempt(cfg, tid, 1, 501, "new-s1")
    assert c1.claimed and c1.attempt_id
    svc.db.cas_start_running(c1.attempt_id, 502, "new-w1", 900)
    svc.db.cas_complete_attempt(
        c1.attempt_id,
        status=AttemptStatus.COMPLETED,
        summary={"ok": True},
        session_id=f"sess-new-{tid}",
        patch_sha256=art.patch_sha256,
        artifact_dir=str(art.artifact_dir),
        worktree_path=str(wt),
    )
    return tid, art.patch_sha256, wt


def _register_mock_adapters(
    svc: BrokerService,
    monkeypatch: pytest.MonkeyPatch,
    *,
    driver_ids: tuple[str, ...] = ("codex",),
    reply_map: dict[str, str] | None = None,
    default_reply: str = "Looks great.\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用",
) -> list[tuple[str, str]]:
    captured: list[tuple[str, str]] = []
    replies = reply_map if reply_map is not None else {}

    monkeypatch.setattr(svc, "refresh_quotas", lambda *a, **kw: {"refreshed": [], "skipped": True})

    class _MockAdapter:
        def __init__(self, driver_id: str) -> None:
            self.driver_id = driver_id
            self.declared_buckets = frozenset({"default"})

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
            captured.append((worker.worker_id, prompt))
            text = replies.get(worker.worker_id, default_reply)
            payload = json.dumps({"reply": text}, ensure_ascii=False)
            env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.environ.get("PYTHONPATH", "")}
            return LaunchPlan(
                cmd=[sys.executable, "-B", "-c", f"import sys; sys.stdout.write({payload!r})"],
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
            reply = json.loads(stdout_text)["reply"]
            return ParsedTurnResult(
                ok=True,
                summary_text=reply[:4000],
                session_id=f"sess-{self.driver_id}",
                resolved_model=expected_model,
                final_reply_text=reply,
            )

    for drv in driver_ids:
        svc.registry.register(_MockAdapter(drv))
    return captured


def _build_dual_review_cfg_dict(tmp_path: Path) -> dict[str, Any]:
    d = yaml.safe_load(DEFAULT_CONFIG_YAML)
    d["drivers"]["minimax"] = {
        "binary": "claude",
        "enabled": True,
        "capabilities": ["read_only", "write"],
        "probe": {"enabled": True, "timeout_seconds": 6},
        "allowed_models": ["MiniMax-M4"],
    }
    d["accounts"]["minimax_acc01"] = {
        "driver": "minimax",
        "enabled": True,
        "label": "MiniMax",
        "auth_isolation": {
            "mode": "isolated",
            "env": {"MINIMAX_CONFIG_DIR": str(tmp_path / "mm_cfg")},
        },
    }
    d["workers"]["minimax_acc01"] = {
        "account": "minimax_acc01",
        "quota_bucket": "default",
        "model": "MiniMax-M4",
        "effort": "high",
        "enabled": True,
        "weight": 1.0,
    }
    d["pools"]["review"] = {
        "fallback_on_non_quota_error": False,
        "fallback_on_concurrency_full": False,
        "tiers": [
            {"name": "primary", "strategy": "remaining_weighted", "workers": ["codex_acc01"]},
            {"name": "secondary", "strategy": "remaining_weighted", "workers": ["minimax_acc01"], "announce_fallback": True},
        ],
    }
    return d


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
    c = svc.db.claim_attempt(cfg, tid, turn_id, 601, "pr-s1")
    assert c.claimed and c.attempt_id
    svc.db.cas_start_running(c.attempt_id, 602, "pr-w1", 900)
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
            {"worker_id": "minimax_acc01", "status": "completed", "valid": True, "converged": True, "p0": 0, "p1": 0, "p2": 0},
        ),
    )
    svc.db.cas_complete_attempt(
        c.attempt_id,
        status=AttemptStatus.COMPLETED,
        summary={"plan_review": settlement.to_summary_dict()},
        session_id=f"rs-{tid}",
        plan_review_settlement=settlement,
    )
    return tid


# ---------------------------------------------------------------------------
# Group 1: Action Table Rows 1-7 (Old Session + New Session)
# ---------------------------------------------------------------------------


def test_action_table_row1_daily_ops_old_and_new_both_switch_states(tmp_path: Path) -> None:
    """Action table Row 1: create_task(implement), reply_task, diff, discard, resolve_conflict,
    get_result, engine_status, list_tasks, cancel_task all work identically in OLD_SRC and NEW_SRC
    on an upgraded DB with plan-gate both OFF and ON.
    """
    old_src = _require_expected_old_src()
    repo = _init_git_repo(tmp_path / "repo")
    svc, cfg_path, state_dir, shared_dict = _setup_new_service(tmp_path, enable_gate=False)

    # Seed one NEW_SRC task so OLD_SRC can list_tasks & get_result on a new-version task too.
    new_seed_tid, _, _ = _new_create_completed_write_task(
        svc, repo, {"README.md": "seed\n"}, prompt="new seed task"
    )
    svc.worktree_action(new_seed_tid, "discard")

    old_daily_code = textwrap.dedent(
        """
        import json, sys, time
        from pathlib import Path
        import agent_broker
        from agent_broker.git_ops import capture_immutable_artifact, create_worktree
        from agent_broker.models import AttemptStatus
        from agent_broker.runner import BrokerService

        a = json.loads(sys.argv[1])
        assert Path(agent_broker.__file__).resolve().is_relative_to(Path(a["expected_src"]).resolve())
        svc = BrokerService(config_path=Path(a["cfg_path"]), state_dir=Path(a["state_dir"]))
        cfg, warns = svc.load_config()
        assert warns == [], warns

        # 1. list_tasks & get_result (including a task written by NEW_SRC) & engine_status
        listed = svc.db.list_tasks(limit=50)
        assert any(t["task_id"] == a["new_seed_tid"] for t in listed)
        got_seed = svc.get_result(a["new_seed_tid"])
        assert got_seed["task_id"] == a["new_seed_tid"]
        st = svc.engine_status(refresh=False)
        assert isinstance(st, dict) and "workers" in st

        # 2. create_task + cancel_task
        c_cancel = svc.create_task(role="explore", prompt="old cancel op", workdir=a["repo"])
        cancelled = svc.cancel_task(c_cancel["task_id"])
        assert cancelled["state"] == "cancelled", cancelled

        # 3. create_task(implement) -> complete turn 1 -> reply_task turn 2 -> diff -> discard
        c_imp = svc.create_task(role="implement", prompt="old implement turn 1", workdir=a["repo"])
        tid = c_imp["task_id"]
        task, _ = svc.db.get_task_and_turn(tid)
        wt = Path(a["state_dir"]) / "worktrees" / tid
        create_worktree(Path(task["repo_root"]), task["base_oid"], wt)
        (wt / "src/app.py").write_text("print('t1')\\n", encoding="utf-8")
        art1 = capture_immutable_artifact(wt, task["base_oid"], Path(a["state_dir"]) / "artifacts" / f"{tid}_t1")
        cl1 = svc.db.claim_attempt(cfg, tid, 1, 701, "old-d1")
        assert cl1.claimed and cl1.attempt_id
        svc.db.cas_start_running(cl1.attempt_id, 702, "old-dw1", 900)
        svc.db.cas_complete_attempt(
            cl1.attempt_id, status=AttemptStatus.COMPLETED, summary={"ok": True},
            session_id=f"s-{tid}", patch_sha256=art1.patch_sha256,
            artifact_dir=str(art1.artifact_dir), worktree_path=str(wt),
        )

        rep = svc.reply_task(tid, expected_turn_id=1, prompt="old implement turn 2")
        assert rep["turn_id"] == 2
        (wt / "src/app.py").write_text("print('t2')\\n", encoding="utf-8")
        art2 = capture_immutable_artifact(wt, task["base_oid"], Path(a["state_dir"]) / "artifacts" / f"{tid}_t2")
        cl2 = svc.db.claim_attempt(cfg, tid, 2, 703, "old-d2")
        assert cl2.claimed and cl2.attempt_id
        svc.db.cas_start_running(cl2.attempt_id, 704, "old-dw2", 900)
        svc.db.cas_complete_attempt(
            cl2.attempt_id, status=AttemptStatus.COMPLETED, summary={"ok": True},
            session_id=f"s-{tid}", patch_sha256=art2.patch_sha256,
            artifact_dir=str(art2.artifact_dir), worktree_path=str(wt),
        )

        diff_res = svc.worktree_action(tid, "diff")
        assert "print('t2')" in diff_res["diff"]
        res_view = svc.get_result(tid)
        assert res_view["task_id"] == tid and res_view["turn_id"] == 2
        disc = svc.worktree_action(tid, "discard")
        assert disc["status"] == "discarded"
        assert not wt.exists()

        # 4. resolve_conflict on a conflict_manual journal
        c_conf = svc.create_task(role="implement", prompt="old conflict op", workdir=a["repo"])
        cid = c_conf["task_id"]
        ctask, _ = svc.db.get_task_and_turn(cid)
        cwt = Path(a["state_dir"]) / "worktrees" / cid
        create_worktree(Path(ctask["repo_root"]), ctask["base_oid"], cwt)
        (cwt / "README.md").write_text("conflict\\n", encoding="utf-8")
        cart = capture_immutable_artifact(cwt, ctask["base_oid"], Path(a["state_dir"]) / "artifacts" / f"{cid}_t1")
        cl3 = svc.db.claim_attempt(cfg, cid, 1, 705, "old-c1")
        assert cl3.claimed and cl3.attempt_id
        svc.db.cas_start_running(cl3.attempt_id, 706, "old-cw1", 900)
        svc.db.cas_complete_attempt(
            cl3.attempt_id, status=AttemptStatus.COMPLETED, summary={"ok": True},
            session_id=f"s-{cid}", patch_sha256=cart.patch_sha256,
            artifact_dir=str(cart.artifact_dir), worktree_path=str(cwt),
        )
        now = time.time()
        with svc.db.immediate() as conn:
            conn.execute(
                "INSERT INTO apply_journals(journal_id, task_id, turn_id, repo_root, target_branch, "
                "base_oid, pre_index_tree, patch_sha256, per_path_hashes_json, status, created_at, updated_at) "
                "VALUES (?, ?, 1, ?, ?, ?, 'tree', ?, '[]', 'conflict_manual', ?, ?)",
                (f"j-conf-{cid}", cid, ctask["repo_root"], ctask["target_branch"], ctask["base_oid"], cart.patch_sha256, now, now),
            )
            conn.execute("UPDATE tasks SET apply_status='conflict_manual', updated_at=? WHERE task_id=?", (now, cid))
        rc_res = svc.worktree_action(cid, "resolve_conflict", resolution="aborted", note="manual abort")
        assert rc_res["status"] == "resolved_aborted"
        assert not cwt.exists()

        print(json.dumps({"ok": True, "discard_tid": tid, "conflict_tid": cid}))
        """
    )

    for switch_action in ("disable", "enable"):
        _set_plan_gate(state_dir, switch_action, shared_dict if switch_action == "enable" else None)
        # Old session daily ops
        old_res = _run_py_with_src(
            old_src,
            old_daily_code,
            {
                "expected_src": str(old_src),
                "cfg_path": str(cfg_path),
                "state_dir": str(state_dir),
                "repo": str(repo),
                "new_seed_tid": new_seed_tid,
            },
        )
        assert old_res["ok"] is True

        # New session daily ops on the same DB
        listed_new = svc.db.list_tasks(limit=50)
        assert any(t["task_id"] == old_res["discard_tid"] for t in listed_new)
        assert svc.get_result(old_res["discard_tid"])["task_id"] == old_res["discard_tid"]
        assert isinstance(svc.engine_status(refresh=False), dict)

        c_nc = svc.create_task(role="explore", prompt=f"new cancel {switch_action}", workdir=str(repo))
        assert svc.cancel_task(c_nc["task_id"])["state"] == "cancelled"

        ntid, _, nwt = _new_create_completed_write_task(
            svc, repo, {"src/app.py": f"print('new-{switch_action}')\n"}, prompt=f"new daily {switch_action}"
        )
        assert f"new-{switch_action}" in svc.worktree_action(ntid, "diff")["diff"]
        assert svc.worktree_action(ntid, "discard")["status"] == "discarded"
        assert not nwt.exists()

        # New session resolve_conflict
        ncid, ncsha, ncwt = _new_create_completed_write_task(
            svc, repo, {"README.md": f"nc-{switch_action}\n"}, prompt="new conflict"
        )
        nctask, _ = svc.db.get_task_and_turn(ncid)
        now = time.time()
        with svc.db.immediate() as conn:
            conn.execute(
                "INSERT INTO apply_journals(journal_id, task_id, turn_id, repo_root, target_branch, "
                "base_oid, pre_index_tree, patch_sha256, per_path_hashes_json, status, created_at, updated_at) "
                "VALUES (?, ?, 1, ?, ?, ?, 'tree', ?, '[]', 'conflict_manual', ?, ?)",
                (f"j-nconf-{ncid}", ncid, nctask["repo_root"], nctask["target_branch"], nctask["base_oid"], ncsha, now, now),
            )
            conn.execute("UPDATE tasks SET apply_status='conflict_manual', updated_at=? WHERE task_id=?", (now, ncid))
        assert svc.worktree_action(ncid, "resolve_conflict", resolution="applied", note="ok")["status"] == "resolved_applied"
        assert not ncwt.exists()


def test_action_table_row2_apply_preconditions_hook_silent_old_and_new_preserve_original_behavior(
    tmp_path: Path,
) -> None:
    """Action table Row 2: already-applied idempotent/mismatch, crash recovery, patch_sha mismatch,
    turn still running, discarded, dirty worktree, and moved HEAD -> hook stays silent & writes 0
    plan_apply_rejections; OLD_SRC and NEW_SRC both preserve exact original error / recovery behavior.
    """
    old_src = _require_expected_old_src()
    repo = _init_git_repo(tmp_path / "repo")
    cache_dir = _setup_cache_dir(tmp_path, mode="enforce")
    svc, cfg_path, state_dir, shared_dict = _setup_new_service(tmp_path, enable_gate=True)

    def _assert_zero_rejections(task_id: str) -> None:
        assert svc.db.list_plan_apply_rejections(task_id, 1) == []

    # (a) Already applied -> repeat apply (matching sha = idempotent applied; wrong sha = PATCH_MISMATCH)
    tid_app, sha_app, _ = _old_create_completed_write_task(
        old_src, cfg_path=cfg_path, state_dir=state_dir, repo=repo, edits={"README.md": "applied-doc\n"}
    )
    assert _old_worktree_action(
        old_src, cfg_path=cfg_path, state_dir=state_dir, task_id=tid_app, action="apply", expected_patch_sha256=sha_app
    )["result"]["status"] == "applied"
    _commit_all(repo, "commit applied doc")

    out_a1 = handle_hook("agy-pre-tool", _agy_apply_payload(task_id=tid_app, expected_patch_sha256=sha_app), cache_dir=str(cache_dir), state_dir=str(state_dir))
    assert out_a1 == AGY_ALLOW
    out_a2 = handle_hook("claude-pre-tool", _claude_apply_payload(task_id=tid_app, expected_patch_sha256="0" * 64), cache_dir=str(cache_dir), state_dir=str(state_dir))
    assert out_a2 == ""
    _assert_zero_rejections(tid_app)

    rep_old = _old_worktree_action(
        old_src, cfg_path=cfg_path, state_dir=state_dir, task_id=tid_app, action="apply", expected_patch_sha256=sha_app
    )
    assert rep_old["ok"] and rep_old["result"]["status"] == "applied"
    assert svc.worktree_action(tid_app, "apply", expected_patch_sha256=sha_app, require_review_match=False)["status"] == "applied"

    rep_bad_old = _old_worktree_action(
        old_src, cfg_path=cfg_path, state_dir=state_dir, task_id=tid_app, action="apply", expected_patch_sha256="0" * 64
    )
    assert not rep_bad_old["ok"] and rep_bad_old["error_code"] == ErrorCode.PATCH_MISMATCH.value
    with pytest.raises(BrokerDBError) as exc_nm:
        svc.worktree_action(tid_app, "apply", expected_patch_sha256="0" * 64, require_review_match=False)
    assert exc_nm.value.code == ErrorCode.PATCH_MISMATCH

    # (b) Crash recovery (pending 'applying' journal with post-image on disk) -> hook silent, OLD & NEW recover!
    for label, runner_kind in (("old", "old"), ("new", "new")):
        tid_rec, sha_rec, _ = _old_create_completed_write_task(
            old_src, cfg_path=cfg_path, state_dir=state_dir, repo=repo, edits={"src/app.py": f"print('rec-{label}')\n"}
        )
        # Simulate crash right after writing working tree (with plan gate momentarily bypassed at apply_task level)
        with pytest.raises(RuntimeError, match="simulated crash"):
            apply_task(
                svc.db,
                state_dir,
                tid_rec,
                expected_patch_sha256=sha_rec,
                require_review_match=False,
                require_plan_review=False,
                crash_after_write_hook=lambda: (_ for _ in ()).throw(RuntimeError("simulated crash")),
            )
        # Switch is ON, task has code edits & NO plan, but has a pending applying journal -> hook MUST stay silent!
        out_rec = handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_rec, expected_patch_sha256=sha_rec),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        assert out_rec == AGY_ALLOW
        _assert_zero_rejections(tid_rec)
        if runner_kind == "old":
            rec_res = _old_worktree_action(
                old_src, cfg_path=cfg_path, state_dir=state_dir, task_id=tid_rec, action="apply", expected_patch_sha256=sha_rec
            )
            assert rec_res["ok"] and rec_res["result"]["status"] == "applied"
            assert rec_res["result"]["recovered"] == "post_image_reconciled"
        else:
            rec_new = svc.worktree_action(tid_rec, "apply", expected_patch_sha256=sha_rec, require_review_match=False)
            assert rec_new["status"] == "applied"
            assert rec_new["recovered"] == "post_image_reconciled"
        _commit_all(repo, f"commit recovered {label}")

    # (c) Patch SHA mismatch -> hook silent, OLD & NEW report PATCH_MISMATCH
    tid_mm, sha_mm, _ = _old_create_completed_write_task(
        old_src, cfg_path=cfg_path, state_dir=state_dir, repo=repo, edits={"src/app.py": "print('mm')\n"}
    )
    out_mm = handle_hook(
        "agy-pre-tool",
        _agy_apply_payload(task_id=tid_mm, expected_patch_sha256="deadbeef" * 8),
        cache_dir=str(cache_dir),
        state_dir=str(state_dir),
    )
    assert out_mm == AGY_ALLOW
    _assert_zero_rejections(tid_mm)
    old_mm = _old_worktree_action(
        old_src, cfg_path=cfg_path, state_dir=state_dir, task_id=tid_mm, action="apply", expected_patch_sha256="deadbeef" * 8
    )
    assert not old_mm["ok"] and old_mm["error_code"] == ErrorCode.PATCH_MISMATCH.value
    with pytest.raises(BrokerDBError) as exc_mm:
        svc.worktree_action(tid_mm, "apply", expected_patch_sha256="deadbeef" * 8, require_review_match=False)
    assert exc_mm.value.code == ErrorCode.PATCH_MISMATCH

    # (d) Task still running -> hook silent, OLD & NEW report original error (not PLAN_REVIEW_REQUIRED)
    created_run = svc.create_task(role="implement", prompt="running task", workdir=str(repo))
    tid_run = created_run["task_id"]
    cfg = svc.db.get_published_config()
    assert cfg is not None
    cr = svc.db.claim_attempt(cfg, tid_run, 1, 801, "run-s1")
    assert cr.claimed and cr.attempt_id
    svc.db.cas_start_running(cr.attempt_id, 802, "run-w1", 900)
    out_run = handle_hook(
        "agy-pre-tool",
        _agy_apply_payload(task_id=tid_run),
        cache_dir=str(cache_dir),
        state_dir=str(state_dir),
    )
    assert out_run == AGY_ALLOW
    _assert_zero_rejections(tid_run)
    old_run = _old_worktree_action(old_src, cfg_path=cfg_path, state_dir=state_dir, task_id=tid_run, action="apply")
    assert not old_run["ok"] and old_run["error_code"] != "PLAN_REVIEW_REQUIRED"
    with pytest.raises(BrokerDBError) as exc_run:
        svc.worktree_action(tid_run, "apply", require_review_match=False)
    assert exc_run.value.code == ErrorCode(old_run["error_code"])

    # (e) Discarded task -> hook silent, OLD & NEW report original error
    assert svc.worktree_action(tid_mm, "discard")["status"] == "discarded"
    out_disc = handle_hook(
        "agy-pre-tool",
        _agy_apply_payload(task_id=tid_mm, expected_patch_sha256=sha_mm),
        cache_dir=str(cache_dir),
        state_dir=str(state_dir),
    )
    assert out_disc == AGY_ALLOW
    _assert_zero_rejections(tid_mm)
    old_disc = _old_worktree_action(
        old_src, cfg_path=cfg_path, state_dir=state_dir, task_id=tid_mm, action="apply", expected_patch_sha256=sha_mm
    )
    assert not old_disc["ok"] and old_disc["error_code"] != "PLAN_REVIEW_REQUIRED"
    with pytest.raises(BrokerDBError) as exc_disc:
        svc.worktree_action(tid_mm, "apply", expected_patch_sha256=sha_mm, require_review_match=False)
    assert exc_disc.value.code == ErrorCode(old_disc["error_code"])

    # (f) Dirty working tree & moved HEAD -> hook silent, OLD & NEW report original baseline errors
    tid_base, sha_base, _ = _old_create_completed_write_task(
        old_src, cfg_path=cfg_path, state_dir=state_dir, repo=repo, edits={"src/app.py": "print('base')\n"}
    )
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    out_dirty = handle_hook(
        "agy-pre-tool",
        _agy_apply_payload(task_id=tid_base, expected_patch_sha256=sha_base),
        cache_dir=str(cache_dir),
        state_dir=str(state_dir),
    )
    assert out_dirty == AGY_ALLOW
    _assert_zero_rejections(tid_base)
    old_dirty = _old_worktree_action(
        old_src, cfg_path=cfg_path, state_dir=state_dir, task_id=tid_base, action="apply", expected_patch_sha256=sha_base
    )
    assert not old_dirty["ok"] and old_dirty["error_code"] == ErrorCode.CONFLICT_MANUAL.value
    assert "not clean" in old_dirty["message"]
    with pytest.raises(BrokerDBError) as exc_dirty:
        svc.worktree_action(tid_base, "apply", expected_patch_sha256=sha_base, require_review_match=False)
    assert exc_dirty.value.code == ErrorCode.CONFLICT_MANUAL

    _commit_all(repo, "move HEAD")
    out_head = handle_hook(
        "agy-pre-tool",
        _agy_apply_payload(task_id=tid_base, expected_patch_sha256=sha_base),
        cache_dir=str(cache_dir),
        state_dir=str(state_dir),
    )
    assert out_head == AGY_ALLOW
    _assert_zero_rejections(tid_base)
    old_head = _old_worktree_action(
        old_src, cfg_path=cfg_path, state_dir=state_dir, task_id=tid_base, action="apply", expected_patch_sha256=sha_base
    )
    assert not old_head["ok"] and old_head["error_code"] == ErrorCode.CONFLICT_MANUAL.value
    assert "HEAD" in old_head["message"]
    with pytest.raises(BrokerDBError) as exc_head:
        svc.worktree_action(tid_base, "apply", expected_patch_sha256=sha_base, require_review_match=False)
    assert exc_head.value.code == ErrorCode.CONFLICT_MANUAL


def test_action_table_row3_review_and_followup_old_fixed_line_and_new_formal_params(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Action table Row 3: OLD_SRC creates/replies plan_review (without path -> no error, not bound;
    with fixed lines -> bound by NEW_SRC before run & converges; OLD_SRC get_result reads conclusion cleanly);
    NEW_SRC creates/replies with formal plan_path & plan_part.
    """
    old_src = _require_expected_old_src()
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo / "wip" / "row3" / "plan.md")
    _commit_all(repo, "add plan")

    svc, cfg_path, state_dir, _ = _setup_new_service(tmp_path, enable_gate=True)
    captured = _register_mock_adapters(svc, monkeypatch, driver_ids=("codex",))

    old_create_review = textwrap.dedent(
        """
        import json, sys
        from pathlib import Path
        import agent_broker
        from agent_broker.runner import BrokerService

        a = json.loads(sys.argv[1])
        assert Path(agent_broker.__file__).resolve().is_relative_to(Path(a["expected_src"]).resolve())
        svc = BrokerService(config_path=Path(a["cfg_path"]), state_dir=Path(a["state_dir"]))
        if a["op"] == "create":
            res = svc.create_task(role="plan_review", prompt=a["prompt"], workdir=a["repo"], worker="codex_acc01")
        elif a["op"] == "reply":
            res = svc.reply_task(a["task_id"], expected_turn_id=a["expected_turn_id"], prompt=a["prompt"])
        elif a["op"] == "get_result":
            res = svc.get_result(a["task_id"])
        else:
            raise ValueError(a["op"])
        print(json.dumps(res))
        """
    )

    # (a) Old session creates plan_review WITHOUT path -> succeeds, runs cleanly, no plan_reviews row
    c_no_path = _run_py_with_src(
        old_src,
        old_create_review,
        {"expected_src": str(old_src), "cfg_path": str(cfg_path), "state_dir": str(state_dir), "op": "create", "repo": str(repo), "prompt": "free-form review"},
    )
    tid_np = c_no_path["task_id"]
    r_np = svc.run_turn(tid_np, 1)
    assert r_np["status"] == "completed"
    assert svc.db.get_plan_review(tid_np, 1) is None
    old_view_np = _run_py_with_src(
        old_src,
        old_create_review,
        {"expected_src": str(old_src), "cfg_path": str(cfg_path), "state_dir": str(state_dir), "op": "get_result", "task_id": tid_np},
    )
    assert old_view_np["status"] == "completed"

    # (b) Old session creates plan_review WITH fixed lines -> NEW_SRC binds before run & converges
    captured.clear()
    c_fl = _run_py_with_src(
        old_src,
        old_create_review,
        {
            "expected_src": str(old_src),
            "cfg_path": str(cfg_path),
            "state_dir": str(state_dir),
            "op": "create",
            "repo": str(repo),
            "prompt": "请审核计划：\n计划路径：wip/row3/plan.md\n审核部分：2",
        },
    )
    tid_fl = c_fl["task_id"]
    assert svc.db.get_plan_review(tid_fl, 1) is None  # not created by old session
    r_fl1 = svc.run_turn(tid_fl, 1)
    assert r_fl1["status"] == "completed"
    assert r_fl1["summary"]["plan_review"]["converged"] is True
    assert str(plan.resolve()) in captured[0][1]
    assert svc.db.get_plan_review(tid_fl, 1)["converged"] == 1

    # Old session get_result reads review conclusion cleanly (no error)
    old_view_fl = _run_py_with_src(
        old_src,
        old_create_review,
        {"expected_src": str(old_src), "cfg_path": str(cfg_path), "state_dir": str(state_dir), "op": "get_result", "task_id": tid_fl},
    )
    assert old_view_fl["summary"]["plan_review"]["converged"] is True

    # (c) Old session reply_task (续审) -> NEW_SRC binds turn 2 before run & converges
    rep_fl = _run_py_with_src(
        old_src,
        old_create_review,
        {
            "expected_src": str(old_src),
            "cfg_path": str(cfg_path),
            "state_dir": str(state_dir),
            "op": "reply",
            "task_id": tid_fl,
            "expected_turn_id": 1,
            "prompt": "已补充细节，请复审。",
        },
    )
    assert rep_fl["turn_id"] == 2
    assert svc.db.get_plan_review(tid_fl, 2) is None  # bound only when run starts
    r_fl2 = svc.run_turn(tid_fl, 2)
    assert r_fl2["status"] == "completed"
    assert r_fl2["summary"]["plan_review"]["converged"] is True
    assert svc.db.get_plan_review(tid_fl, 2)["converged"] == 1

    # (d) New session formal plan_path & plan_part + reply_task
    c_new = svc.create_task(
        role="plan_review",
        prompt="formal review",
        workdir=str(repo),
        worker="codex_acc01",
        plan_path="wip/row3/plan.md",
        plan_part=2,
    )
    tid_new = c_new["task_id"]
    assert svc.run_turn(tid_new, 1)["summary"]["plan_review"]["converged"] is True
    svc.reply_task(tid_new, expected_turn_id=1, prompt="formal round 2")
    assert svc.run_turn(tid_new, 2)["summary"]["plan_review"]["converged"] is True


def test_action_table_row4_doc_only_apply_allowed_old_and_new(tmp_path: Path) -> None:
    """Action table Row 4: doc-only apply allowed for both old and new sessions; doc-only edit
    that changes a converged plan body is allowed and recorded for subsequent attribution.
    """
    old_src = _require_expected_old_src()
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo / "wip" / "row4" / "plan.md")
    _commit_all(repo, "add plan")
    cache_dir = _setup_cache_dir(tmp_path, mode="enforce")
    svc, cfg_path, state_dir, _ = _setup_new_service(tmp_path, enable_gate=True)
    _record_converged_part2(svc, plan_path=plan, plan_repo=repo)

    # Old session doc-only edit (README.md) -> hook allows silently, old process applies cleanly
    tid_old_doc, sha_old_doc, _ = _old_create_completed_write_task(
        old_src, cfg_path=cfg_path, state_dir=state_dir, repo=repo, edits={"README.md": "doc v2\n"}
    )
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_old_doc, expected_patch_sha256=sha_old_doc),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == AGY_ALLOW
    )
    assert (
        handle_hook(
            "claude-pre-tool",
            _claude_apply_payload(task_id=tid_old_doc, expected_patch_sha256=sha_old_doc, cwd=str(repo)),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == ""
    )
    res_old = _old_worktree_action(
        old_src, cfg_path=cfg_path, state_dir=state_dir, task_id=tid_old_doc, action="apply", expected_patch_sha256=sha_old_doc
    )
    assert res_old["ok"] and res_old["result"]["status"] == "applied"
    assert (repo / "README.md").read_text(encoding="utf-8") == "doc v2\n"
    _commit_all(repo, "commit doc v2")

    # Old session doc-only edit modifying a converged plan body -> hook allows & logs plan_body_edits
    new_plan_text = f"# Compat Plan EDITED\n\n## Part 2\nChanged.\n{PLAN_BODY_END_MARKER}\n## 评审记录\n"
    tid_plan_edit, sha_plan_edit, _ = _old_create_completed_write_task(
        old_src, cfg_path=cfg_path, state_dir=state_dir, repo=repo, edits={"wip/row4/plan.md": new_plan_text}
    )
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_plan_edit, expected_patch_sha256=sha_plan_edit),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == AGY_ALLOW
    )
    res_pe = _old_worktree_action(
        old_src, cfg_path=cfg_path, state_dir=state_dir, task_id=tid_plan_edit, action="apply", expected_patch_sha256=sha_plan_edit
    )
    assert res_pe["ok"] and res_pe["result"]["status"] == "applied"
    _commit_all(repo, "commit plan body edit")

    # Attribution finds the old-session doc task via plan_apply_hook_checks fallback!
    new_body_sha = hashlib.sha256(b"# Compat Plan EDITED\n\n## Part 2\nChanged.\n").hexdigest()
    with svc.db.readonly() as conn:
        attrib = find_matching_plan_body_edit_journal(
            conn,
            plan_repo_root=str(repo.resolve()),
            plan_rel_path="wip/row4/plan.md",
            current_body_sha256=new_body_sha,
            deleted=False,
        )
    assert attrib is not None and attrib["task_id"] == tid_plan_edit

    # New session doc-only apply
    tid_new_doc, sha_new_doc, _ = _new_create_completed_write_task(svc, repo, {"README.md": "doc v3\n"})
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_new_doc, expected_patch_sha256=sha_new_doc),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == AGY_ALLOW
    )
    assert svc.worktree_action(tid_new_doc, "apply", expected_patch_sha256=sha_new_doc, require_review_match=False)["status"] == "applied"


def test_action_table_row5_converged_plan_code_apply_three_declaration_forms_old_and_new(
    tmp_path: Path,
) -> None:
    """Action table Row 5: converged plan code apply works across all 3 declaration forms:
    (1) prompt fixed line (including multi-turn implement task inheriting latest declared turn),
    (2) apply note ``plan=...``, (3) formal ``plan_paths=[...]``. Also verifies ``rd_mode=legacy``
    and target repo without local rule dictionary (uses DB shared dict).
    """
    old_src = _require_expected_old_src()
    # Target repo has NO local rule_dictionary.md -> must use DB shared dict!
    target_repo = _init_git_repo(tmp_path / "target_no_dict")
    plan_repo = _init_git_repo(tmp_path / "plan_repo")
    plan = _write_plan(plan_repo / "wip" / "row5" / "plan.md")
    _commit_all(plan_repo, "add plan")

    # Test under rd_mode="legacy" to also prove plan gate is independent of rule_dict_mode!
    cache_dir = _setup_cache_dir(tmp_path, mode="legacy")
    svc, cfg_path, state_dir, _ = _setup_new_service(tmp_path, enable_gate=True)
    _record_converged_part2(svc, plan_path=plan, plan_repo=plan_repo)

    # Form 1: Old session prompt fixed line (turn 1 declares plan, turn 2 omits it -> inherits turn 1!)
    tid1, sha1, _ = _old_create_completed_write_task(
        old_src,
        cfg_path=cfg_path,
        state_dir=state_dir,
        repo=target_repo,
        edits={"src/app.py": "print('form1-prompt-line')\n"},
        prompt=f"请按计划修改：\n计划路径：{plan}\n",
        extra_turns=["继续微调输出格式"],
    )
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid1, expected_patch_sha256=sha1),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == AGY_ALLOW
    )
    res1 = _old_worktree_action(
        old_src, cfg_path=cfg_path, state_dir=state_dir, task_id=tid1, action="apply", expected_patch_sha256=sha1
    )
    assert res1["ok"] and res1["result"]["status"] == "applied"
    assert (target_repo / "src/app.py").read_text(encoding="utf-8") == "print('form1-prompt-line')\n"
    _commit_all(target_repo, "commit form 1")

    # Form 2: Old session apply note `plan=<path>`
    tid2, sha2, _ = _old_create_completed_write_task(
        old_src,
        cfg_path=cfg_path,
        state_dir=state_dir,
        repo=target_repo,
        edits={"src/app.py": "print('form2-note')\n"},
        prompt="no plan in prompt",
    )
    note_val = f"plan={plan}"
    assert (
        handle_hook(
            "claude-pre-tool",
            _claude_apply_payload(task_id=tid2, expected_patch_sha256=sha2, note=note_val),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == ""
    )
    res2 = _old_worktree_action(
        old_src,
        cfg_path=cfg_path,
        state_dir=state_dir,
        task_id=tid2,
        action="apply",
        expected_patch_sha256=sha2,
        note=note_val,
    )
    assert res2["ok"] and res2["result"]["status"] == "applied"
    assert (target_repo / "src/app.py").read_text(encoding="utf-8") == "print('form2-note')\n"
    _commit_all(target_repo, "commit form 2")

    # Form 3: New session formal parameter `plan_paths=[...]` (plus AGY JSON-stringified list decoding)
    tid3, sha3, _ = _new_create_completed_write_task(
        svc, target_repo, {"src/app.py": "print('form3-formal')\n"}, prompt="no plan in prompt"
    )
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid3, expected_patch_sha256=sha3, plan_paths=json.dumps([str(plan)])),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == AGY_ALLOW
    )
    res3 = svc.worktree_action(
        tid3, "apply", expected_patch_sha256=sha3, require_review_match=False, plan_paths=[str(plan)]
    )
    assert res3["status"] == "applied"
    assert (target_repo / "src/app.py").read_text(encoding="utf-8") == "print('form3-formal')\n"


def test_action_table_row6_mechanical_batch_old_note_and_new_formal_param_with_analytics(
    tmp_path: Path,
) -> None:
    """Action table Row 6: mechanical_batch via old session note and new session formal param;
    analytics counts 1 for old session (hook fallback) + 1 for new session (deduped) = 2 total.
    """
    old_src = _require_expected_old_src()
    repo = _init_git_repo(tmp_path / "repo")
    cache_dir = _setup_cache_dir(tmp_path, mode="enforce")
    svc, cfg_path, state_dir, _ = _setup_new_service(tmp_path, enable_gate=True)

    # Old session via note
    tid_old, sha_old, _ = _old_create_completed_write_task(
        old_src, cfg_path=cfg_path, state_dir=state_dir, repo=repo, edits={"src/app.py": "print('mb-old')\n"}
    )
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_old, expected_patch_sha256=sha_old, note="category=mechanical_batch"),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == AGY_ALLOW
    )
    res_old = _old_worktree_action(
        old_src,
        cfg_path=cfg_path,
        state_dir=state_dir,
        task_id=tid_old,
        action="apply",
        expected_patch_sha256=sha_old,
        note="category=mechanical_batch",
    )
    assert res_old["ok"] and res_old["result"]["status"] == "applied"
    _commit_all(repo, "commit mb old")

    # Confirm old apply_journals has NULL apply_category, yet get_result & analytics report mechanical_batch
    with sqlite3.connect(state_dir / "state.db") as conn:
        row = conn.execute("SELECT apply_category FROM apply_journals WHERE task_id=?", (tid_old,)).fetchone()
        assert row is not None and row[0] is None
    gr_old = svc.get_result(tid_old)
    assert gr_old["apply_exemption"]["apply_category"] == "mechanical_batch"

    # New session via formal apply_category (hook + new process -> still counted once!)
    tid_new, sha_new, _ = _new_create_completed_write_task(svc, repo, {"src/app.py": "print('mb-new')\n"})
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_new, expected_patch_sha256=sha_new, apply_category="mechanical_batch"),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == AGY_ALLOW
    )
    res_new = svc.worktree_action(
        tid_new,
        "apply",
        expected_patch_sha256=sha_new,
        require_review_match=False,
        apply_category="mechanical_batch",
    )
    assert res_new["status"] == "applied"

    now = time.time()
    rep = build_report(
        state_dir / "state.db",
        since=now - 3600.0,
        until=now + 60.0,
        tier_schedule_path=tmp_path / "none.yaml",
    )
    mb = rep["plan_gates"]["mechanical_batch_applies"]
    assert mb["total"] == 2
    assert {r["task_id"] for r in mb["rows"]} == {tid_old, tid_new}


def test_action_table_row7_unreviewed_code_apply_denied_then_recovered_after_plan_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Action table Row 7: unreviewed code apply is denied by hook (AGY & Claude), old process is
    NOT called, target repo & worktree remain unchanged; after adding & converging a plan, old
    session applies cleanly with note ``plan=...``. New session is denied by both hook and process.
    """
    old_src = _require_expected_old_src()
    target_repo = _init_git_repo(tmp_path / "target_repo")
    plan_repo = _init_git_repo(tmp_path / "plan_repo")
    cache_dir = _setup_cache_dir(tmp_path, mode="enforce")
    svc, cfg_path, state_dir, _ = _setup_new_service(tmp_path, enable_gate=True)
    _register_mock_adapters(svc, monkeypatch, driver_ids=("codex",))

    head_before = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=target_repo, text=True).strip()
    tid, sha, wt = _old_create_completed_write_task(
        old_src, cfg_path=cfg_path, state_dir=state_dir, repo=target_repo, edits={"src/app.py": "print('unreviewed')\n"}
    )

    # AGY hook denies
    agy_out = json.loads(
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid, expected_patch_sha256=sha),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
    )
    assert agy_out["decision"] == "deny"
    assert agy_out["reason"]

    # Claude hook denies
    claude_out = json.loads(
        handle_hook(
            "claude-pre-tool",
            _claude_apply_payload(task_id=tid, expected_patch_sha256=sha, cwd=str(target_repo)),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
    )
    assert claude_out["hookSpecificOutput"]["permissionDecision"] == "deny"

    # Old process was NEVER called: target repo, HEAD, worktree, and apply_status are completely untouched!
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=target_repo, text=True).strip() == head_before
    assert (target_repo / "src/app.py").read_text(encoding="utf-8") == "print('v1')\n"
    assert wt.exists() and (wt / "src/app.py").read_text(encoding="utf-8") == "print('unreviewed')\n"
    task_row, _ = svc.db.get_task_and_turn(tid)
    assert task_row["apply_status"] == "none"
    assert len(svc.db.list_plan_apply_rejections(tid, 1)) == 2

    # Now write plan in plan_repo, review & converge via fixed-line review task, then retry apply via note!
    plan = _write_plan(plan_repo / "wip" / "recover" / "plan.md")
    _commit_all(plan_repo, "add plan")
    pr_created = svc.create_task(
        role="plan_review",
        prompt="计划路径：wip/recover/plan.md\n审核部分：2",
        workdir=str(plan_repo),
        worker="codex_acc01",
    )
    assert svc.run_turn(pr_created["task_id"], 1)["summary"]["plan_review"]["converged"] is True

    note = f"plan={plan}"
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid, expected_patch_sha256=sha, note=note),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == AGY_ALLOW
    )
    apply_res = _old_worktree_action(
        old_src, cfg_path=cfg_path, state_dir=state_dir, task_id=tid, action="apply", expected_patch_sha256=sha, note=note
    )
    assert apply_res["ok"] and apply_res["result"]["status"] == "applied"
    assert (target_repo / "src/app.py").read_text(encoding="utf-8") == "print('unreviewed')\n"
    _commit_all(target_repo, "commit recovered code")

    # New session denied by both hook and direct NEW_SRC worktree_action
    ntid, nsha, nwt = _new_create_completed_write_task(svc, target_repo, {"src/app.py": "print('new-unrev')\n"})
    n_agy = json.loads(
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=ntid, expected_patch_sha256=nsha),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
    )
    assert n_agy["decision"] == "deny"
    with pytest.raises(BrokerDBError) as exc_new:
        svc.worktree_action(ntid, "apply", expected_patch_sha256=nsha, require_review_match=False)
    assert exc_new.value.code == ErrorCode.PLAN_REVIEW_REQUIRED
    assert (target_repo / "src/app.py").read_text(encoding="utf-8") == "print('unreviewed')\n"
    assert nwt.exists()


# ---------------------------------------------------------------------------
# Group 2: All Review-Record Specific Failure Chains
# ---------------------------------------------------------------------------


def test_review_chain_followup_cancelled_before_run_invalidates_prior_convergence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review chain: reply_task queued on converged plan_review then cancelled before running ->
    neither hook nor NEW_SRC bypasses turn 2 to accept turn 1's convergence.
    """
    old_src = _require_expected_old_src()
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo / "wip" / "cancel_fu" / "plan.md")
    _commit_all(repo, "add plan")
    cache_dir = _setup_cache_dir(tmp_path, mode="enforce")
    svc, cfg_path, state_dir, _ = _setup_new_service(tmp_path, enable_gate=True)
    _register_mock_adapters(svc, monkeypatch, driver_ids=("codex",))

    # OLD_SRC creates review task with fixed lines -> NEW_SRC runs turn 1 to convergence
    old_ops = textwrap.dedent(
        """
        import json, sys
        from pathlib import Path
        import agent_broker
        from agent_broker.runner import BrokerService

        a = json.loads(sys.argv[1])
        assert Path(agent_broker.__file__).resolve().is_relative_to(Path(a["expected_src"]).resolve())
        svc = BrokerService(config_path=Path(a["cfg_path"]), state_dir=Path(a["state_dir"]))
        if a["op"] == "create":
            out = svc.create_task(role="plan_review", prompt=a["prompt"], workdir=a["repo"], worker="codex_acc01")
        elif a["op"] == "reply_and_cancel":
            svc.reply_task(a["task_id"], expected_turn_id=1, prompt="再审一轮")
            out = svc.cancel_task(a["task_id"])
        print(json.dumps(out))
        """
    )
    c1 = _run_py_with_src(
        old_src,
        old_ops,
        {
            "expected_src": str(old_src),
            "cfg_path": str(cfg_path),
            "state_dir": str(state_dir),
            "op": "create",
            "repo": str(repo),
            "prompt": "计划路径：wip/cancel_fu/plan.md\n审核部分：2",
        },
    )
    pr_tid = c1["task_id"]
    assert svc.run_turn(pr_tid, 1)["summary"]["plan_review"]["converged"] is True

    # OLD_SRC queues turn 2 and cancels BEFORE turn 2 runs (no plan_reviews row for turn 2!)
    cancel_res = _run_py_with_src(
        old_src,
        old_ops,
        {
            "expected_src": str(old_src),
            "cfg_path": str(cfg_path),
            "state_dir": str(state_dir),
            "op": "reply_and_cancel",
            "task_id": pr_tid,
        },
    )
    assert cancel_res["state"] == "cancelled"
    assert svc.db.get_plan_review(pr_tid, 2) is None

    # Code apply referencing this plan MUST be denied by both hook and NEW_SRC!
    tid, sha, _ = _old_create_completed_write_task(
        old_src, cfg_path=cfg_path, state_dir=state_dir, repo=repo, edits={"src/app.py": "print('after-cancel')\n"}
    )
    agy_out = json.loads(
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid, expected_patch_sha256=sha, note=f"plan={plan}"),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
    )
    assert agy_out["decision"] == "deny"
    with pytest.raises(BrokerDBError) as exc_new:
        svc.worktree_action(tid, "apply", expected_patch_sha256=sha, require_review_match=False, plan_paths=[str(plan)])
    assert exc_new.value.code == ErrorCode.PLAN_REVIEW_REQUIRED


def test_review_chain_dual_review_turn2_first_declaration_both_lanes_converge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review chain: dual-lane review created by OLD_SRC with NO declaration on turn 1, then
    turn 2 reply_task adds fixed-line declaration for the first time -> both child lanes receive
    the plan review prompt section, converge as dual-lane, and unlock code apply.
    """
    old_src = _require_expected_old_src()
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo / "wip" / "dual_t2" / "plan.md")
    _commit_all(repo, "add plan")
    cache_dir = _setup_cache_dir(tmp_path, mode="enforce")

    (tmp_path / "review_policy.yaml").write_text("fanout: 2\n", encoding="utf-8")
    monkeypatch.delenv("AGENT_BROKER_REVIEW_POLICY", raising=False)
    dual_cfg = _build_dual_review_cfg_dict(tmp_path)
    svc, cfg_path, state_dir, _ = _setup_new_service(tmp_path, enable_gate=True, custom_cfg_dict=dual_cfg)
    captured = _register_mock_adapters(svc, monkeypatch, driver_ids=("codex", "minimax"))

    orig_popen = subprocess.Popen

    class _InProcessChildRunner:
        def __init__(self, cmd: list[str]) -> None:
            self.pid = os.getpid()
            child_tid = cmd[cmd.index("run") + 1]
            wid = cmd[cmd.index("--worker") + 1]
            svc.run_turn(child_tid, 1, worker=wid)

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def _dispatch_popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and "agent_broker.cli" in cmd and "run" in cmd:
            return _InProcessChildRunner(cmd)
        return orig_popen(cmd, *args, **kwargs)

    monkeypatch.setattr("agent_broker.runner.subprocess.Popen", _dispatch_popen)

    old_dual_ops = textwrap.dedent(
        """
        import json, sys
        from pathlib import Path
        import agent_broker
        from agent_broker.runner import BrokerService

        a = json.loads(sys.argv[1])
        assert Path(agent_broker.__file__).resolve().is_relative_to(Path(a["expected_src"]).resolve())
        svc = BrokerService(config_path=Path(a["cfg_path"]), state_dir=Path(a["state_dir"]))
        if a["op"] == "create":
            out = svc.create_task(role="plan_review", prompt=a["prompt"], workdir=a["repo"])
        else:
            out = svc.reply_task(a["task_id"], expected_turn_id=1, prompt=a["prompt"])
        print(json.dumps(out))
        """
    )

    # Turn 1: NO declaration
    c1 = _run_py_with_src(
        old_src,
        old_dual_ops,
        {"expected_src": str(old_src), "cfg_path": str(cfg_path), "state_dir": str(state_dir), "op": "create", "repo": str(repo), "prompt": "第一轮泛泛讨论"},
    )
    pr_tid = c1["task_id"]
    r1 = svc.run_turn(pr_tid, 1)
    assert r1["status"] == "completed"
    assert svc.db.get_plan_review(pr_tid, 1) is None
    assert len(captured) == 2
    assert all("Plan Review Target & Mandatory Result Format" not in p for _, p in captured)

    # Turn 2: OLD_SRC reply_task adds fixed-line declaration for the FIRST time
    captured.clear()
    rep2 = _run_py_with_src(
        old_src,
        old_dual_ops,
        {
            "expected_src": str(old_src),
            "cfg_path": str(cfg_path),
            "state_dir": str(state_dir),
            "op": "reply",
            "task_id": pr_tid,
            "prompt": "正式送审第 2 部分：\n计划路径：wip/dual_t2/plan.md\n审核部分：2",
        },
    )
    assert rep2["turn_id"] == 2
    r2 = svc.run_turn(pr_tid, 2)
    assert r2["status"] == "completed"
    assert len(captured) == 2
    assert {w for w, _ in captured} == {"codex_acc01", "minimax_acc01"}
    assert all(str(plan.resolve()) in p and "Plan Review Target & Mandatory Result Format" in p for _, p in captured)
    pr2 = svc.db.get_plan_review(pr_tid, 2)
    assert pr2 is not None and pr2["converged"] == 1 and pr2["review_mode"] == "dual"

    # Now OLD_SRC apply referencing this plan succeeds through hook!
    tid, sha, _ = _old_create_completed_write_task(
        old_src, cfg_path=cfg_path, state_dir=state_dir, repo=repo, edits={"src/app.py": "print('dual-t2-ok')\n"}
    )
    note = f"plan={plan}"
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid, expected_patch_sha256=sha, note=note),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == AGY_ALLOW
    )
    applied = _old_worktree_action(
        old_src, cfg_path=cfg_path, state_dir=state_dir, task_id=tid, action="apply", expected_patch_sha256=sha, note=note
    )
    assert applied["ok"] and applied["result"]["status"] == "applied"


def test_review_chain_require_review_match_unapproved_hook_silent_old_reports_original_error(
    tmp_path: Path,
) -> None:
    """Review chain: require_review_match=True (including AGY stringified 'true') with unapproved
    code review -> hook stays silent & writes 0 rejections, OLD_SRC raises original REVIEW_NOT_APPROVED.
    Contrast: require_review_match=True with ZERO code reviews -> git_ops continues, so hook DENIES!
    """
    old_src = _require_expected_old_src()
    repo = _init_git_repo(tmp_path / "repo")
    cache_dir = _setup_cache_dir(tmp_path, mode="enforce")
    svc, cfg_path, state_dir, _ = _setup_new_service(tmp_path, enable_gate=True)

    # Task A: has an unapproved code review (changes_requested) and NO plan
    tid_a, sha_a, _ = _old_create_completed_write_task(
        old_src, cfg_path=cfg_path, state_dir=state_dir, repo=repo, edits={"src/app.py": "print('need-cr')\n"}
    )
    base = inspect_repo_baseline(repo, require_clean=False)
    rev_tid, _ = svc.db.create_task(
        role="code_review",
        mode="read_only",
        prompt="review code",
        repo_root=str(base.repo_root),
        workdir=str(repo),
        target_branch=base.target_branch,
        base_oid=base.base_oid,
        source_task_id=tid_a,
        source_turn_id=1,
        source_patch_sha256=sha_a,
    )
    cfg = svc.db.get_published_config()
    assert cfg is not None
    rc = svc.db.claim_attempt(cfg, rev_tid, 1, 901, "cr-s1")
    assert rc.claimed and rc.attempt_id
    svc.db.cas_start_running(rc.attempt_id, 902, "cr-w1", 900)
    svc.db.cas_complete_attempt(
        rc.attempt_id,
        status=AttemptStatus.COMPLETED,
        summary={"verdict": "changes_requested"},
        session_id="cr-sess",
        review_verdict=ReviewVerdict.CHANGES_REQUESTED,
    )

    # Hook with bool True and AGY stringified "true" MUST stay silent & write 0 plan rejections!
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_a, expected_patch_sha256=sha_a, require_review_match="true"),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == AGY_ALLOW
    )
    assert (
        handle_hook(
            "claude-pre-tool",
            _claude_apply_payload(task_id=tid_a, expected_patch_sha256=sha_a, require_review_match=True),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == ""
    )
    assert svc.db.list_plan_apply_rejections(tid_a, 1) == []

    # OLD_SRC reports its original REVIEW_NOT_APPROVED!
    old_res = _old_worktree_action(
        old_src,
        cfg_path=cfg_path,
        state_dir=state_dir,
        task_id=tid_a,
        action="apply",
        expected_patch_sha256=sha_a,
        require_review_match=True,
    )
    assert not old_res["ok"] and old_res["error_code"] == ErrorCode.REVIEW_NOT_APPROVED.value

    # Task B: ZERO code reviews + require_review_match=True -> original apply_task continues -> hook MUST DENY!
    tid_b, sha_b, _ = _old_create_completed_write_task(
        old_src, cfg_path=cfg_path, state_dir=state_dir, repo=repo, edits={"src/app.py": "print('no-cr-no-plan')\n"}
    )
    agy_b = json.loads(
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_b, expected_patch_sha256=sha_b, require_review_match="true"),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
    )
    assert agy_b["decision"] == "deny"


def test_review_chain_malformed_declaration_no_fallback_and_multi_plan_partial_invalid(
    tmp_path: Path,
) -> None:
    """Review chains:
    - Malformed higher-priority note does NOT fall back to lower-priority valid prompt line (code -> deny, doc-only -> allow).
    - Multi-plan with one converged + one malformed or missing -> entire apply denied (no skipping).
    - Multi-turn implement task where latest declared turn is malformed does NOT fall back to earlier turn.
    - Fixed-line syntax inside fenced code block / blockquote is ignored.
    """
    old_src = _require_expected_old_src()
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo / "wip" / "mal" / "plan.md")
    _commit_all(repo, "add plan")
    cache_dir = _setup_cache_dir(tmp_path, mode="enforce")
    svc, cfg_path, state_dir, _ = _setup_new_service(tmp_path, enable_gate=True)
    _record_converged_part2(svc, plan_path=plan, plan_repo=repo)

    # (a) Code edit: valid converged plan in prompt, malformed note="plan=" -> DENY (no fallback!)
    tid_code, sha_code, _ = _old_create_completed_write_task(
        old_src,
        cfg_path=cfg_path,
        state_dir=state_dir,
        repo=repo,
        edits={"src/app.py": "print('mal')\n"},
        prompt=f"计划路径：{plan}\n",
    )
    deny_mal = json.loads(
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_code, expected_patch_sha256=sha_code, note="plan="),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
    )
    assert deny_mal["decision"] == "deny"
    assert svc.db.list_plan_apply_rejections(tid_code, 1)[-1]["reason_code"] == MALFORMED_PLAN_DECLARATION_CODE
    with pytest.raises(BrokerDBError) as exc_mal:
        svc.worktree_action(tid_code, "apply", expected_patch_sha256=sha_code, require_review_match=False, note="plan=")
    assert exc_mal.value.code == ErrorCode.PLAN_REVIEW_REQUIRED

    # (b) Multi-plan: one converged + one malformed (`plan=`) -> ENTIRE apply denied!
    deny_multi1 = json.loads(
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_code, expected_patch_sha256=sha_code, note=f"plan={plan} plan="),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
    )
    assert deny_multi1["decision"] == "deny"
    with pytest.raises(BrokerDBError) as exc_m1:
        svc.worktree_action(
            tid_code, "apply", expected_patch_sha256=sha_code, require_review_match=False, note=f"plan={plan} plan="
        )
    assert exc_m1.value.code == ErrorCode.PLAN_REVIEW_REQUIRED

    # (c) Multi-plan: one converged + one nonexistent path -> ENTIRE apply denied!
    missing = repo / "wip" / "mal" / "does_not_exist.md"
    deny_multi2 = json.loads(
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_code, expected_patch_sha256=sha_code, note=f"plan={plan} plan={missing}"),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
    )
    assert deny_multi2["decision"] == "deny"
    with pytest.raises(BrokerDBError) as exc_m2:
        svc.worktree_action(
            tid_code,
            "apply",
            expected_patch_sha256=sha_code,
            require_review_match=False,
            plan_paths=[str(plan), str(missing)],
        )
    assert exc_m2.value.code == ErrorCode.PLAN_REVIEW_REQUIRED

    # (d) Multi-turn implement task: turn 1 valid converged plan, turn 2 malformed `计划路径：` -> NO fallback to turn 1!
    tid_mt, sha_mt, _ = _old_create_completed_write_task(
        old_src,
        cfg_path=cfg_path,
        state_dir=state_dir,
        repo=repo,
        edits={"src/app.py": "print('mt-bad')\n"},
        prompt=f"计划路径：{plan}\n",
        extra_turns=["第二轮误写空声明：\n计划路径：\n"],
    )
    deny_mt = json.loads(
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_mt, expected_patch_sha256=sha_mt),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
    )
    assert deny_mt["decision"] == "deny"
    assert svc.db.list_plan_apply_rejections(tid_mt, 2)[-1]["reason_code"] == MALFORMED_PLAN_DECLARATION_CODE

    # (e) Fixed-line inside fenced code block or blockquote is NOT treated as a declaration -> denied as missing_plan_path
    tid_fence, sha_fence, _ = _old_create_completed_write_task(
        old_src,
        cfg_path=cfg_path,
        state_dir=state_dir,
        repo=repo,
        edits={"src/app.py": "print('fence')\n"},
        prompt=f"示例写法：\n```text\n计划路径：{plan}\n```\n> 计划路径：{plan}\n",
    )
    deny_fence = json.loads(
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_fence, expected_patch_sha256=sha_fence),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
    )
    assert deny_fence["decision"] == "deny"
    assert svc.db.list_plan_apply_rejections(tid_fence, 1)[-1]["reason_code"] == "missing_plan_path"

    # (f) Doc-only edit with malformed note="plan=" -> ALLOWED for both OLD_SRC+hook and NEW_SRC!
    tid_doc, sha_doc, _ = _old_create_completed_write_task(
        old_src, cfg_path=cfg_path, state_dir=state_dir, repo=repo, edits={"README.md": "doc malformed note\n"}
    )
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_doc, expected_patch_sha256=sha_doc, note="plan="),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == AGY_ALLOW
    )
    res_doc = _old_worktree_action(
        old_src, cfg_path=cfg_path, state_dir=state_dir, task_id=tid_doc, action="apply", expected_patch_sha256=sha_doc, note="plan="
    )
    assert res_doc["ok"] and res_doc["result"]["status"] == "applied"
    _commit_all(repo, "commit doc malformed note")

    tid_ndoc, sha_ndoc, _ = _new_create_completed_write_task(svc, repo, {"README.md": "new doc malformed note\n"})
    assert (
        svc.worktree_action(tid_ndoc, "apply", expected_patch_sha256=sha_ndoc, require_review_match=False, note="plan=")["status"]
        == "applied"
    )


def test_review_chain_review_malformed_declaration_and_deleted_file_on_followup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review chains:
    - Turn 1 malformed review declaration runs without error and records invalid_declaration (converged=False).
    - Follow-up malformed declaration (even if reviewer prints P0=0 P1=0) skips plan prompt injection,
      records invalid_declaration, invalidates turn 1 convergence, and old get_result sees converged=False.
    - Deleting plan file before reply_task still lets reply_task queue cleanly; run_turn marks plan_file_missing.
    """
    old_src = _require_expected_old_src()
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo / "wip" / "bad_rev" / "plan.md")
    _commit_all(repo, "add plan")
    cache_dir = _setup_cache_dir(tmp_path, mode="enforce")
    svc, cfg_path, state_dir, _ = _setup_new_service(tmp_path, enable_gate=True)
    captured = _register_mock_adapters(svc, monkeypatch, driver_ids=("codex",))

    old_rev = textwrap.dedent(
        """
        import json, sys
        from pathlib import Path
        import agent_broker
        from agent_broker.runner import BrokerService

        a = json.loads(sys.argv[1])
        assert Path(agent_broker.__file__).resolve().is_relative_to(Path(a["expected_src"]).resolve())
        svc = BrokerService(config_path=Path(a["cfg_path"]), state_dir=Path(a["state_dir"]))
        if a["op"] == "create":
            out = svc.create_task(role="plan_review", prompt=a["prompt"], workdir=a["repo"], worker="codex_acc01")
        elif a["op"] == "reply":
            out = svc.reply_task(a["task_id"], expected_turn_id=a["expected_turn_id"], prompt=a["prompt"])
        else:
            out = svc.get_result(a["task_id"])
        print(json.dumps(out))
        """
    )

    # (a) Turn 1 malformed (missing 审核部分：) -> runs cleanly, converged=False
    c_t1_bad = _run_py_with_src(
        old_src,
        old_rev,
        {"expected_src": str(old_src), "cfg_path": str(cfg_path), "state_dir": str(state_dir), "op": "create", "repo": str(repo), "prompt": "计划路径：wip/bad_rev/plan.md\n漏写部分"},
    )
    r_t1_bad = svc.run_turn(c_t1_bad["task_id"], 1)
    assert r_t1_bad["status"] == "completed"
    assert r_t1_bad["summary"]["plan_review"]["status"] == "invalid_declaration"
    assert r_t1_bad["summary"]["plan_review"]["converged"] is False

    # (b) Turn 1 valid & converges -> Turn 2 malformed (two plan paths) -> invalidates turn 1 & never fakes convergence!
    c_ok = _run_py_with_src(
        old_src,
        old_rev,
        {"expected_src": str(old_src), "cfg_path": str(cfg_path), "state_dir": str(state_dir), "op": "create", "repo": str(repo), "prompt": "计划路径：wip/bad_rev/plan.md\n审核部分：2"},
    )
    tid_r = c_ok["task_id"]
    assert svc.run_turn(tid_r, 1)["summary"]["plan_review"]["converged"] is True

    captured.clear()
    _run_py_with_src(
        old_src,
        old_rev,
        {
            "expected_src": str(old_src),
            "cfg_path": str(cfg_path),
            "state_dir": str(state_dir),
            "op": "reply",
            "task_id": tid_r,
            "expected_turn_id": 1,
            "prompt": "计划路径：wip/bad_rev/plan.md\n计划路径：wip/other/plan.md\n审核部分：2",
        },
    )
    r2 = svc.run_turn(tid_r, 2)
    assert r2["status"] == "completed"
    assert "Plan Review Target & Mandatory Result Format" not in captured[0][1]
    assert r2["summary"]["plan_review"]["status"] == "invalid_declaration"
    assert r2["summary"]["plan_review"]["converged"] is False

    # Old session get_result sees converged=False (NOT fake convergence!)
    old_gr = _run_py_with_src(
        old_src,
        old_rev,
        {"expected_src": str(old_src), "cfg_path": str(cfg_path), "state_dir": str(state_dir), "op": "get_result", "task_id": tid_r},
    )
    assert old_gr["summary"]["plan_review"]["converged"] is False

    # Hook MUST deny apply referencing this plan (turn 1 convergence invalidated!)
    tid_code, sha_code, _ = _old_create_completed_write_task(
        old_src, cfg_path=cfg_path, state_dir=state_dir, repo=repo, edits={"src/app.py": "print('after-bad-fu')\n"}
    )
    agy_deny = json.loads(
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_code, expected_patch_sha256=sha_code, note=f"plan={plan}"),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
    )
    assert agy_deny["decision"] == "deny"

    # (c) Delete plan file before reply_task -> reply_task queues cleanly, run_turn records plan_file_missing
    plan.unlink()
    rep3 = _run_py_with_src(
        old_src,
        old_rev,
        {"expected_src": str(old_src), "cfg_path": str(cfg_path), "state_dir": str(state_dir), "op": "reply", "task_id": tid_r, "expected_turn_id": 2, "prompt": "请继续"},
    )
    assert rep3["turn_id"] == 3
    r3 = svc.run_turn(tid_r, 3)
    assert r3["status"] == "completed"
    assert r3["summary"]["plan_review"]["status"] == "plan_file_missing"
    assert r3["summary"]["plan_review"]["converged"] is False


def test_review_chain_hook_allow_then_old_apply_rejected_not_counted_and_new_session_deduped(
    tmp_path: Path,
) -> None:
    """Review chains:
    - Hook allows mechanical_batch / plan-body edit (writes plan_apply_hook_checks), then OLD_SRC
      rejects the apply (e.g., repo became dirty) -> 0 mechanical_batch count, no get_result
      apply_exemption, and no phantom plan-body-edit attribution.
    - New session hook + new process each checking once -> still counted as 1 (never 2).
    """
    old_src = _require_expected_old_src()
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo / "wip" / "phantom" / "plan.md")
    _commit_all(repo, "add plan")
    cache_dir = _setup_cache_dir(tmp_path, mode="enforce")
    svc, cfg_path, state_dir, _ = _setup_new_service(tmp_path, enable_gate=True)
    _record_converged_part2(svc, plan_path=plan, plan_repo=repo)

    # (a) Hook allows mechanical_batch + plan-body edit, then repo becomes dirty before OLD_SRC applies!
    new_plan_text = f"# Phantom Edit\n\nBody changed.\n{PLAN_BODY_END_MARKER}\n## 评审记录\n"
    tid_fail, sha_fail, _ = _old_create_completed_write_task(
        old_src,
        cfg_path=cfg_path,
        state_dir=state_dir,
        repo=repo,
        edits={"src/app.py": "print('fail')\n", "wip/phantom/plan.md": new_plan_text},
    )
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_fail, expected_patch_sha256=sha_fail, note="category=mechanical_batch"),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == AGY_ALLOW
    )
    # Confirm hook DID write a plan_apply_hook_checks row
    with sqlite3.connect(state_dir / "state.db") as conn:
        hk_cnt = conn.execute("SELECT COUNT(*) FROM plan_apply_hook_checks WHERE task_id=?", (tid_fail,)).fetchone()[0]
        assert hk_cnt == 1

    # Now make target repo dirty so OLD_SRC rejects apply!
    (repo / "README.md").write_text("external dirty\n", encoding="utf-8")
    old_fail = _old_worktree_action(
        old_src,
        cfg_path=cfg_path,
        state_dir=state_dir,
        task_id=tid_fail,
        action="apply",
        expected_patch_sha256=sha_fail,
        note="category=mechanical_batch",
    )
    assert not old_fail["ok"] and old_fail["error_code"] == ErrorCode.CONFLICT_MANUAL.value
    assert "not clean" in old_fail["message"]

    # Analytics MUST count 0, get_result MUST have no apply_exemption, attribution MUST be None!
    now = time.time()
    rep0 = build_report(
        state_dir / "state.db",
        since=now - 3600.0,
        until=now + 60.0,
        tier_schedule_path=tmp_path / "none.yaml",
    )
    assert rep0["plan_gates"]["mechanical_batch_applies"]["total"] == 0
    assert "apply_exemption" not in svc.get_result(tid_fail)
    phantom_sha = hashlib.sha256(b"# Phantom Edit\n\nBody changed.\n").hexdigest()
    with svc.db.readonly() as conn:
        assert (
            find_matching_plan_body_edit_journal(
                conn,
                plan_repo_root=str(repo.resolve()),
                plan_rel_path="wip/phantom/plan.md",
                current_body_sha256=phantom_sha,
                deleted=False,
            )
            is None
        )

    # Restore clean repo and verify new session (hook + new process) counts as EXACTLY 1 (never 2)!
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    tid_new, sha_new, _ = _new_create_completed_write_task(svc, repo, {"src/app.py": "print('dedup')\n"})
    assert (
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid_new, expected_patch_sha256=sha_new, apply_category="mechanical_batch"),
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        == AGY_ALLOW
    )
    assert (
        svc.worktree_action(
            tid_new,
            "apply",
            expected_patch_sha256=sha_new,
            require_review_match=False,
            apply_category="mechanical_batch",
        )["status"]
        == "applied"
    )
    with sqlite3.connect(state_dir / "state.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM plan_apply_hook_checks WHERE task_id=?", (tid_new,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM apply_journals WHERE task_id=? AND status='applied'", (tid_new,)).fetchone()[0] == 1

    now2 = time.time()
    rep1 = build_report(
        state_dir / "state.db",
        since=now2 - 3600.0,
        until=now2 + 60.0,
        tier_schedule_path=tmp_path / "none.yaml",
    )
    assert rep1["plan_gates"]["mechanical_batch_applies"]["total"] == 1
    assert [r["task_id"] for r in rep1["plan_gates"]["mechanical_batch_applies"]["rows"]] == [tid_new]


def test_review_chain_client_pids_only_on_pre_tool_rd_entries_and_not_legacy_or_periodic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review chain (T9-T15 R2/R3): client_pids recorded ONLY on PreToolUse rd:/rdobs: entries,
    never on periodic reminder (agy/claude-post-tool) or rd_mode=legacy.
    """
    repo = _init_git_repo(tmp_path / "repo")
    svc, _, state_dir, _ = _setup_new_service(tmp_path, enable_gate=True)
    tid, sha, _ = _new_create_completed_write_task(svc, repo, {"src/app.py": "print('pids')\n"})

    fake_ps = (
        f"  {os.getpid()}   2000 Thu Dec 13 10:00:00 2026\n"
        "   2000   1000 Thu Dec 13 09:00:00 2026\n"
        "   1000      1 Thu Dec 13 08:00:00 2026\n"
    )
    monkeypatch.setattr(ph, "_run_ps_table", lambda *, timeout_s: fake_ps)

    # 1. PreToolUse (enforce) records client_pids under rd:agy:<hash16>
    c_enf = _setup_cache_dir(tmp_path, mode="enforce", name="cache_enf")
    out_deny = json.loads(
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid, expected_patch_sha256=sha, conv_id="conv-pids-1"),
            cache_dir=str(c_enf),
            state_dir=str(state_dir),
            now=1700000000,
        )
    )
    assert out_deny["decision"] == "deny"
    st_enf = json.loads((c_enf / "state.json").read_text(encoding="utf-8"))
    rd_key = "rd:agy:" + hashlib.sha256(b"conv-pids-1").hexdigest()[:16]
    assert rd_key in st_enf["sessions"]
    assert [p["pid"] for p in st_enf["sessions"][rd_key]["client_pids"]] == [2000, 1000]
    assert st_enf["sessions"][rd_key]["client_pids_at"] == 1700000000

    # 2. Periodic reminder (mode="agy") does NOT write client_pids
    c_per = _setup_cache_dir(tmp_path, mode="enforce", name="cache_per")
    handle_hook(
        "agy",
        json.dumps({"conversationId": "conv-per-1", "workspaceDir": str(repo)}),
        cache_dir=str(c_per),
        state_dir=str(state_dir),
        now=1700000000,
    )
    st_per = json.loads((c_per / "state.json").read_text(encoding="utf-8"))
    for entry in st_per["sessions"].values():
        assert "client_pids" not in entry
        assert "client_pids_at" not in entry

    # 3. Legacy mode (rd_mode="legacy") does NOT write client_pids / state.json
    c_leg = _setup_cache_dir(tmp_path, mode="legacy", name="cache_leg")
    out_leg = json.loads(
        handle_hook(
            "agy-pre-tool",
            _agy_apply_payload(task_id=tid, expected_patch_sha256=sha, conv_id="conv-leg-1"),
            cache_dir=str(c_leg),
            state_dir=str(state_dir),
            now=1700000000,
        )
    )
    assert out_leg["decision"] == "deny"
    assert not (c_leg / "state.json").exists()


# ---------------------------------------------------------------------------
# Group 3: Real SQLite Lock Contention Tests (Read Phase & Write Phase)
# ---------------------------------------------------------------------------


def test_db_contention_read_phase_exclusive_lock_delete_mode_fails_open_within_budget(
    tmp_path: Path,
) -> None:
    """Group 3(a): Real SQLITE_BUSY during hook READ phase.

    Uses an isolated DB switched to ``PRAGMA journal_mode=DELETE`` with a second connection
    holding ``BEGIN EXCLUSIVE``. Verifies:
    - Hook genuinely hits SQLITE_BUSY on read (elapsed >= 0.4s) and fails open (allow),
    - Elapsed time stays well within budget (< 3.0s < 5.0s client timeout),
    - Once the lock is released, the exact same call returns DENY.
    """
    repo = _init_git_repo(tmp_path / "repo")
    cache_dir = _setup_cache_dir(tmp_path, mode="legacy")
    svc, _, state_dir, _ = _setup_new_service(tmp_path, enable_gate=True)
    tid, sha, _ = _new_create_completed_write_task(svc, repo, {"src/app.py": "print('read-lock')\n"})

    db_path = state_dir / "state.db"
    # Switch isolated DB to DELETE journal mode so BEGIN EXCLUSIVE blocks readers
    sw_conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        mode = sw_conn.execute("PRAGMA journal_mode=DELETE;").fetchone()[0]
        assert str(mode).lower() == "delete", mode
    finally:
        sw_conn.close()

    payload = _agy_apply_payload(task_id=tid, expected_patch_sha256=sha)

    locker = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        locker.execute("BEGIN EXCLUSIVE;")
        t0 = time.monotonic()
        out_locked = handle_hook(
            "agy-pre-tool",
            payload,
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        elapsed_read_lock = time.monotonic() - t0
    finally:
        try:
            locker.execute("ROLLBACK;")
        except Exception:
            pass
        locker.close()

    print(f"[timing] read_phase_delete_exclusive={elapsed_read_lock:.3f}s")
    assert out_locked == AGY_ALLOW, f"Expected fail-open allow on read SQLITE_BUSY, got: {out_locked!r}"
    assert elapsed_read_lock >= 0.4, (
        f"Read lock wait too short ({elapsed_read_lock:.3f}s) — SQLITE_BUSY may not have actually triggered"
    )
    assert elapsed_read_lock < 3.0, f"Read lock wait exceeded 3.0s budget: {elapsed_read_lock:.3f}s"

    # Confirm exact same call DENIES once lock is released
    out_unlocked = json.loads(
        handle_hook("agy-pre-tool", payload, cache_dir=str(cache_dir), state_dir=str(state_dir))
    )
    assert out_unlocked["decision"] == "deny"


def test_db_contention_write_phase_immediate_lock_wal_still_denies_and_allows_within_budget(
    tmp_path: Path,
) -> None:
    """Group 3(b): Real SQLITE_BUSY during hook WRITE-RECORD phase on a normal WAL DB.

    Holds ``BEGIN IMMEDIATE`` on another connection so WAL readers succeed immediately while
    ``_write_hook_rejection`` and ``_write_hook_check`` genuinely hit ``SQLITE_BUSY``:
    - Deny verdict: read precheck & gate succeed, rejection insert hits SQLITE_BUSY, hook
      STILL RETURNS DENY within < 3.0s (and >= 0.25s proving real write lock wait), 0 rows written.
    - Allow verdict: read precheck & gate succeed, hook-check insert hits SQLITE_BUSY, hook
      STILL RETURNS ALLOW within < 3.0s (and >= 0.25s), 0 rows written.
    """
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo / "wip" / "wlock" / "plan.md")
    _commit_all(repo, "add plan")
    cache_dir = _setup_cache_dir(tmp_path, mode="legacy")
    svc, _, state_dir, _ = _setup_new_service(tmp_path, enable_gate=True)
    _record_converged_part2(svc, plan_path=plan, plan_repo=repo)

    tid_deny, sha_deny, _ = _new_create_completed_write_task(svc, repo, {"src/app.py": "print('wlock-deny')\n"})
    tid_allow, sha_allow, _ = _new_create_completed_write_task(
        svc, repo, {"src/app.py": "print('wlock-allow')\n"}, prompt=f"计划路径：{plan}\n"
    )

    db_path = state_dir / "state.db"
    chk = sqlite3.connect(str(db_path))
    try:
        jmode = chk.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(jmode).lower() == "wal", jmode
    finally:
        chk.close()

    deny_payload = _agy_apply_payload(task_id=tid_deny, expected_patch_sha256=sha_deny)
    allow_payload = _agy_apply_payload(task_id=tid_allow, expected_patch_sha256=sha_allow)

    locker = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        locker.execute("BEGIN IMMEDIATE;")

        t0 = time.monotonic()
        out_deny_raw = handle_hook(
            "agy-pre-tool",
            deny_payload,
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        elapsed_write_deny = time.monotonic() - t0

        t1 = time.monotonic()
        out_allow_raw = handle_hook(
            "agy-pre-tool",
            allow_payload,
            cache_dir=str(cache_dir),
            state_dir=str(state_dir),
        )
        elapsed_write_allow = time.monotonic() - t1
    finally:
        try:
            locker.execute("ROLLBACK;")
        except Exception:
            pass
        locker.close()

    print(
        f"[timing] write_phase_wal_immediate_deny={elapsed_write_deny:.3f}s "
        f"write_phase_wal_immediate_allow={elapsed_write_allow:.3f}s"
    )
    out_deny = json.loads(out_deny_raw)
    assert out_deny["decision"] == "deny", f"Write SQLITE_BUSY must NEVER turn deny into allow: {out_deny_raw!r}"
    assert elapsed_write_deny >= 0.25, f"Write-deny wait too short ({elapsed_write_deny:.3f}s)"
    assert elapsed_write_deny < 3.0, f"Write-deny exceeded 3.0s budget: {elapsed_write_deny:.3f}s"

    assert out_allow_raw == AGY_ALLOW, f"Write SQLITE_BUSY must keep allow verdict: {out_allow_raw!r}"
    assert elapsed_write_allow >= 0.25, f"Write-allow wait too short ({elapsed_write_allow:.3f}s)"
    assert elapsed_write_allow < 3.0, f"Write-allow exceeded 3.0s budget: {elapsed_write_allow:.3f}s"

    # Neither write succeeded while locked
    assert svc.db.list_plan_apply_rejections(tid_deny, 1) == []
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM plan_apply_hook_checks WHERE task_id=?", (tid_allow,)).fetchone()[0] == 0

    # After lock release, both writes succeed cleanly
    out_deny2 = json.loads(handle_hook("agy-pre-tool", deny_payload, cache_dir=str(cache_dir), state_dir=str(state_dir)))
    assert out_deny2["decision"] == "deny"
    assert len(svc.db.list_plan_apply_rejections(tid_deny, 1)) == 1

    out_allow2 = handle_hook("agy-pre-tool", allow_payload, cache_dir=str(cache_dir), state_dir=str(state_dir))
    assert out_allow2 == AGY_ALLOW
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM plan_apply_hook_checks WHERE task_id=?", (tid_allow,)).fetchone()[0] == 1
