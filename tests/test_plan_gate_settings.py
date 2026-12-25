"""T9 tests for DB-backed plan-gate runtime flags, CLI handler, and removed config keys.

Calls ``_cmd_plan_gate(ns)`` directly instead of the CLI entrypoint so the
``AGENT_BROKER_WORKER=1`` anti-recursion guard is preserved untouched.
"""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
from contextlib import redirect_stderr, redirect_stdout

import pytest
import yaml

from agent_broker.cli import _cmd_plan_gate
from agent_broker.config import ConfigValidationError, DEFAULT_CONFIG_YAML, parse_and_validate_config
from agent_broker.db import (
    BrokerDB,
    BrokerDBError,
    PLAN_GATE_ENABLED_FLAG_KEY,
    PLAN_GATE_REVIEW_SCHEME_FLAG_KEY,
    PLAN_GATE_SHARED_DICT_FLAG_KEY,
    read_plan_gate_settings_readonly,
)
from agent_broker.git_ops import capture_immutable_artifact, create_worktree, inspect_repo_baseline
from agent_broker.models import AttemptStatus, ErrorCode, QuotaSnapshot, WindowUsage
from agent_broker.proc import compute_cred_fingerprint
from agent_broker.runner import BrokerService


def _run_cmd_plan_gate(
    action: str,
    *,
    state_dir: Path,
    shared_dict: str | None = None,
) -> tuple[int, str, str]:
    ns = argparse.Namespace(
        action=action,
        shared_dict=shared_dict,
        state_dir=str(state_dir),
    )
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = _cmd_plan_gate(ns)
    return rc, out.getvalue(), err.getvalue()


def _write_valid_shared_dict(path: Path) -> Path:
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


def _create_legacy_db(db_path: Path) -> None:
    """Create a pre-principle-gates SQLite DB without the 4 new tables or 3 new apply_journals columns."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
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
                status TEXT NOT NULL,
                quota_scope_id TEXT NOT NULL,
                started_at REAL NOT NULL,
                ended_at REAL
            );
            CREATE TABLE apply_journals (
                journal_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                turn_id INTEGER NOT NULL,
                repo_root TEXT NOT NULL,
                target_branch TEXT NOT NULL,
                base_oid TEXT NOT NULL,
                pre_index_tree TEXT NOT NULL,
                patch_sha256 TEXT NOT NULL,
                per_path_hashes_json TEXT NOT NULL,
                status TEXT NOT NULL,
                resolution_note TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            """
        )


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


def test_status_readonly_on_missing_and_legacy_db_does_not_create_tables(tmp_path: Path) -> None:
    # 1. Missing DB / missing state dir: returns disabled and does not create state_dir or state.db
    missing_state = tmp_path / "missing_state"
    assert read_plan_gate_settings_readonly(missing_state / "state.db") == (False, None)
    rc, out, err = _run_cmd_plan_gate("status", state_dir=missing_state)
    assert rc == 0, err
    payload = json.loads(out)
    assert payload["enabled"] is False
    assert payload["shared_rule_dictionary_path"] is None
    assert not missing_state.exists()

    # 2. Legacy DB without runtime_flags: returns disabled and leaves schema untouched
    legacy_state = tmp_path / "legacy_state"
    legacy_db = legacy_state / "state.db"
    _create_legacy_db(legacy_db)

    assert read_plan_gate_settings_readonly(legacy_db) == (False, None)
    rc2, out2, err2 = _run_cmd_plan_gate("status", state_dir=legacy_state)
    assert rc2 == 0, err2
    payload2 = json.loads(out2)
    assert payload2["enabled"] is False
    assert payload2["shared_rule_dictionary_path"] is None

    with sqlite3.connect(legacy_db) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        aj_cols = {r[1] for r in conn.execute("PRAGMA table_info(apply_journals)").fetchall()}
    assert "runtime_flags" not in tables
    assert "plan_apply_hook_checks" not in tables
    assert "plan_reviews" not in tables
    assert "plan_apply_rejections" not in tables
    assert "apply_category" not in aj_cols


def test_enable_upgrades_legacy_db_stores_shared_dict_and_creates_no_triggers(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "state.db"
    _create_legacy_db(db_path)
    shared_dict = _write_valid_shared_dict(tmp_path / "shared" / "rule_dictionary.md")

    # Works without any config.yaml (does not call load_config())
    rc, out, err = _run_cmd_plan_gate("enable", state_dir=state_dir, shared_dict=str(shared_dict))
    assert rc == 0, err
    data = json.loads(out)
    assert data["enabled"] is True
    assert data["shared_rule_dictionary_path"] == str(shared_dict.resolve())

    # Verify DB schema upgraded (4 new tables + 3 apply_journals cols + index + 0 triggers)
    with sqlite3.connect(db_path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        triggers = conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        aj_cols = {r[1] for r in conn.execute("PRAGMA table_info(apply_journals)").fetchall()}
        hook_cols = [r[1] for r in conn.execute("PRAGMA table_info(plan_apply_hook_checks)").fetchall()]
        flag_rows = dict(conn.execute("SELECT key, value FROM runtime_flags").fetchall())

    assert {"plan_reviews", "plan_apply_rejections", "runtime_flags", "plan_apply_hook_checks"}.issubset(tables)
    assert {"apply_category", "plan_paths_json", "plan_body_edits_json"}.issubset(aj_cols)
    assert hook_cols == [
        "id",
        "task_id",
        "turn_id",
        "repo_root",
        "patch_sha256",
        "apply_category",
        "plan_paths_json",
        "plan_body_edits_json",
        "created_at",
    ]
    assert triggers == []
    assert any("plan_apply_hook_checks" in ix for ix in indexes)
    assert flag_rows[PLAN_GATE_ENABLED_FLAG_KEY] == "1"
    assert flag_rows[PLAN_GATE_SHARED_DICT_FLAG_KEY] == str(shared_dict.resolve())

    assert read_plan_gate_settings_readonly(db_path) == (True, str(shared_dict.resolve()))
    rc_st, out_st, _ = _run_cmd_plan_gate("status", state_dir=state_dir)
    assert rc_st == 0
    st = json.loads(out_st)
    assert st["enabled"] is True
    assert st["shared_rule_dictionary_path"] == str(shared_dict.resolve())


def test_enable_rejects_invalid_shared_dict_and_keeps_gate_disabled(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "state.db"

    # 1. Missing file
    rc1, _, err1 = _run_cmd_plan_gate(
        "enable", state_dir=state_dir, shared_dict=str(tmp_path / "does_not_exist.md")
    )
    assert rc1 != 0
    assert "shared" in err1.lower() or "dict" in err1.lower()
    assert read_plan_gate_settings_readonly(db_path) == (False, None)

    # 2. Blank string
    rc2, _, _ = _run_cmd_plan_gate("enable", state_dir=state_dir, shared_dict="   ")
    assert rc2 != 0
    assert read_plan_gate_settings_readonly(db_path) == (False, None)

    # 3. File exists but has no usable edit_code classification config
    bad_dict = tmp_path / "bad_dict.md"
    bad_dict.write_text("# No config block here\n", encoding="utf-8")
    rc3, _, _ = _run_cmd_plan_gate("enable", state_dir=state_dir, shared_dict=str(bad_dict))
    assert rc3 != 0
    assert read_plan_gate_settings_readonly(db_path) == (False, None)

    # 4. File with empty edit_code arrays (unusable classifier)
    empty_cfg = {
        "version": 1,
        "fresh_calls": 50,
        "notes": {"block": "b", "stop": "s", "danger": "d"},
        "edit_code": {"code_exts": [], "code_names": [], "config_exts": [], "draft_dirs": ["wip"]},
        "wrappers": {},
        "command_triggers": [],
        "deny": [],
    }
    empty_dict = tmp_path / "empty_dict.md"
    empty_dict.write_text(
        "<!-- rule-dict:index:start -->\n- x\n<!-- rule-dict:index:end -->\n"
        "<!-- rule-dict:config:start -->\n```json\n"
        + json.dumps(empty_cfg)
        + "\n```\n<!-- rule-dict:config:end -->\n",
        encoding="utf-8",
    )
    rc4, _, _ = _run_cmd_plan_gate("enable", state_dir=state_dir, shared_dict=str(empty_dict))
    assert rc4 != 0
    assert read_plan_gate_settings_readonly(db_path) == (False, None)


def test_disable_sets_zero_and_preserves_shared_dict_and_history(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "state.db"
    shared_dict = _write_valid_shared_dict(tmp_path / "shared" / "rule_dictionary.md")

    rc_en, _, err_en = _run_cmd_plan_gate("enable", state_dir=state_dir, shared_dict=str(shared_dict))
    assert rc_en == 0, err_en

    # Seed a historical record in plan_apply_hook_checks to confirm disable retains history
    db = BrokerDB(db_path)
    with db.immediate() as conn:
        conn.execute(
            "INSERT INTO plan_apply_hook_checks("
            "task_id, turn_id, repo_root, patch_sha256, apply_category, plan_paths_json, plan_body_edits_json, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("t-hist000001", 1, "/tmp/repo", "abc123", "mechanical_batch", "[]", "[]", time.time()),
        )

    rc_dis, out_dis, err_dis = _run_cmd_plan_gate("disable", state_dir=state_dir)
    assert rc_dis == 0, err_dis
    dis = json.loads(out_dis)
    assert dis["enabled"] is False
    assert dis["shared_rule_dictionary_path"] == str(shared_dict.resolve())

    with sqlite3.connect(db_path) as conn:
        flag_rows = dict(conn.execute("SELECT key, value FROM runtime_flags").fetchall())
        hook_count = conn.execute("SELECT COUNT(*) FROM plan_apply_hook_checks").fetchone()[0]
    assert flag_rows[PLAN_GATE_ENABLED_FLAG_KEY] == "0"
    assert flag_rows[PLAN_GATE_SHARED_DICT_FLAG_KEY] == str(shared_dict.resolve())
    assert hook_count == 1

    assert read_plan_gate_settings_readonly(db_path) == (False, str(shared_dict.resolve()))

    # Re-enable without passing --shared-dict retains previously saved shared path
    rc_re, out_re, err_re = _run_cmd_plan_gate("enable", state_dir=state_dir)
    assert rc_re == 0, err_re
    re_data = json.loads(out_re)
    assert re_data["enabled"] is True
    assert re_data["shared_rule_dictionary_path"] == str(shared_dict.resolve())


def test_parse_and_validate_config_rejects_removed_plan_gate_keys() -> None:
    for removed_key, val in (
        ("require_plan_review_on_apply", True),
        ("shared_rule_dictionary_path", "/tmp/shared/rule_dictionary.md"),
    ):
        d = yaml.safe_load(DEFAULT_CONFIG_YAML)
        d["defaults"]["safety"][removed_key] = val
        with pytest.raises(ConfigValidationError, match=f"Unknown key\\(s\\) in defaults\\.safety.*{removed_key}"):
            parse_and_validate_config(yaml.safe_dump(d, sort_keys=False))


def test_worktree_action_apply_follows_db_plan_gate_switch(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo", {"src/app.py": "print('v1')\n"})
    shared_dict = _write_valid_shared_dict(tmp_path / "shared" / "rule_dictionary.md")

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    state_dir = tmp_path / "state"
    svc = BrokerService(config_path=cfg_path, state_dir=state_dir)
    cfg, warns = svc.load_config()
    assert warns == []

    seq = svc.db.acquire_probe_lease("agy_acc01", 10.0)
    assert seq is not None
    svc.db.commit_probe_snapshot(
        cfg,
        "agy_acc01",
        "agy@example.com",
        compute_cred_fingerprint([]),
        seq,
        1.0,
        [QuotaSnapshot("", "agy", "gemini", {"5h": WindowUsage("5h", 5.0), "7d": WindowUsage("7d", 5.0)}, True, seq, 1.0, 2.0)],
    )

    def _make_code_task(code_body: str) -> tuple[str, str]:
        base = inspect_repo_baseline(repo, require_clean=True)
        tid, _ = svc.db.create_task(
            role="implement",
            mode="write",
            prompt="code edit",
            repo_root=str(base.repo_root),
            workdir=str(repo),
            target_branch=base.target_branch,
            base_oid=base.base_oid,
        )
        wt = state_dir / "worktrees" / tid
        create_worktree(base.repo_root, base.base_oid, wt)
        (wt / "src/app.py").write_text(code_body, encoding="utf-8")
        art = capture_immutable_artifact(wt, base.base_oid, state_dir / "artifacts" / f"{tid}_t1")
        claim = svc.db.claim_attempt(cfg, tid, 1, 100, "s0")
        assert claim.claimed and claim.attempt_id
        svc.db.cas_start_running(claim.attempt_id, 101, "w0", 900)
        svc.db.cas_complete_attempt(
            claim.attempt_id,
            status=AttemptStatus.COMPLETED,
            summary={"ok": True},
            session_id="sess-pg",
            patch_sha256=art.patch_sha256,
            artifact_dir=str(art.artifact_dir),
            worktree_path=str(wt),
        )
        return tid, art.patch_sha256

    # 1. Switch OFF by default -> code apply succeeds without plan_paths
    tid1, sha1 = _make_code_task("print('v2')\n")
    res1 = svc.worktree_action(tid1, "apply", expected_patch_sha256=sha1, require_review_match=False)
    assert res1["status"] == "applied"
    subprocess.run(["git", "add", "src/app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "v2"], cwd=repo, check=True)

    # 2. Switch ON in DB -> code apply without plan_paths is rejected
    rc_en, _, err_en = _run_cmd_plan_gate("enable", state_dir=state_dir, shared_dict=str(shared_dict))
    assert rc_en == 0, err_en

    tid2, sha2 = _make_code_task("print('v3')\n")
    with pytest.raises(BrokerDBError) as ei:
        svc.worktree_action(tid2, "apply", expected_patch_sha256=sha2, require_review_match=False)
    assert ei.value.code == ErrorCode.PLAN_REVIEW_REQUIRED

    # 3. Switch OFF in DB -> the same task now applies cleanly without touching config.yaml
    rc_dis, _, err_dis = _run_cmd_plan_gate("disable", state_dir=state_dir)
    assert rc_dis == 0, err_dis

    res2 = svc.worktree_action(tid2, "apply", expected_patch_sha256=sha2, require_review_match=False)
    assert res2["status"] == "applied"
    assert (repo / "src/app.py").read_text(encoding="utf-8") == "print('v3')\n"


# --------------------------------------------------------------------------
# T8: the review scheme marker in the same plan-gate command
# --------------------------------------------------------------------------


def _run_plan_gate_with_scheme(
    action: str,
    *,
    state_dir: Path,
    scheme: str | None,
) -> tuple[int, str, str]:
    ns = argparse.Namespace(
        action=action,
        scheme=scheme,
        shared_dict=None,
        state_dir=str(state_dir),
    )
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = _cmd_plan_gate(ns)
    return rc, out.getvalue(), err.getvalue()


def test_plan_gate_status_shows_review_scheme(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    rc, out, err = _run_plan_gate_with_scheme("status", state_dir=state_dir, scheme=None)
    assert rc == 0, err
    payload = json.loads(out)
    # Without the marker the old way is used; the old keys stay as they are.
    assert payload["scheme"] == "legacy"
    assert payload["enabled"] is False
    assert payload["shared_rule_dictionary_path"] is None


def test_enable_with_legacy_scheme_keeps_old_output(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    rc, out, err = _run_plan_gate_with_scheme("enable", state_dir=state_dir, scheme="legacy")
    assert rc == 0, err
    payload = json.loads(out)
    # The output of enable is byte-identical to the one before T8.
    assert set(payload) == {"action", "enabled", "shared_rule_dictionary_path", "db_path"}
    assert payload["enabled"] is True
    with sqlite3.connect(state_dir / "state.db") as conn:
        flags = dict(conn.execute("SELECT key, value FROM runtime_flags").fetchall())
    assert flags[PLAN_GATE_REVIEW_SCHEME_FLAG_KEY] == "legacy"


def test_set_scheme_legacy_while_enabled_needs_no_exam(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    rc, _, err = _run_plan_gate_with_scheme("enable", state_dir=state_dir, scheme=None)
    assert rc == 0, err
    rc2, out2, err2 = _run_plan_gate_with_scheme("set-scheme", state_dir=state_dir, scheme="legacy")
    assert rc2 == 0, err2
    payload = json.loads(out2)
    assert payload["scheme"] == "legacy"
    assert payload["enabled"] is True
