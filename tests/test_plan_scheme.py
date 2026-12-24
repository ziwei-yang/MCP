"""T8 tests: review scheme marker, plan classification, fingerprints, part-state query.

Nothing here touches the live state DB or the live config directory: every test uses a
temporary database under tmp_path and temporary config files.
"""

from __future__ import annotations

import argparse
import importlib.util
import io
import json
import sqlite3
import subprocess
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from agent_broker import plan_review as pr
from agent_broker import plan_text as pt
from agent_broker.cli import _cmd_plan_gate
from agent_broker.config import load_plan_review_settings
from agent_broker.db import BrokerDB, PLAN_GATE_REVIEW_SCHEME_FLAG_KEY

REPO = "/repo"
REL = "wip/plan.md"


# ------------------------------------------------------------------ helpers


def _db(tmp_path: Path) -> BrokerDB:
    return BrokerDB(tmp_path / "state.db")


def _insert_plan_review(
    db: BrokerDB,
    *,
    task_id: str,
    repo: str = REPO,
    rel: str = REL,
    part: int = 1,
    scheme: str | None = None,
    status: str = "converged",
    converged: int = 1,
    part1_sha256: str | None = None,
    body_norm_sha256: str | None = None,
    created_at: float | None = None,
) -> None:
    ts = created_at if created_at is not None else time.time()
    with db.immediate() as conn:
        conn.execute(
            "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, created_at, updated_at)"
            " VALUES (?, 'plan_review', 'read_only', '/r', '/r', 'main', 'abc', ?, ?)",
            (task_id, ts, ts),
        )
        conn.execute(
            "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES (?, 1, 'p', 'completed', ?)",
            (task_id, ts),
        )
        conn.execute(
            "INSERT INTO plan_reviews(review_task_id, review_turn_id, plan_repo_root, plan_rel_path, plan_part,"
            " submitted_path, submitted_body_sha256, submitted_has_marker, scheme, status, converged,"
            " part1_sha256, body_norm_sha256, created_at)"
            " VALUES (?, 1, ?, ?, ?, '/repo/wip/plan.md', 'deadbeef', 1, ?, ?, ?, ?, ?, ?)",
            (task_id, repo, rel, part, scheme, status, converged, part1_sha256, body_norm_sha256, ts),
        )


def _run_plan_gate(
    action: str,
    *,
    state_dir: Path,
    scheme: str | None = None,
    shared_dict: str | None = None,
) -> tuple[int, str, str]:
    ns = argparse.Namespace(
        action=action,
        scheme=scheme,
        shared_dict=shared_dict,
        state_dir=str(state_dir),
    )
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = _cmd_plan_gate(ns)
    return rc, out.getvalue(), err.getvalue()


def _plan_text(status: str = "审核中", snapshot: str = "第一项口径。", part2: str = "第 2 部分的正文。") -> str:
    return (
        "# 计划标题\n"
        "\n"
        f"状态：{status}。\n"
        "\n"
        "## 目的\n"
        "\n"
        "这一段是第 1 部分的正文。\n"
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
        "<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->\n"
    )


def _write_rules_repo(root: Path, *, approved: bool = True) -> Path:
    """A minimal rule repo whose check table is (or is not) final."""
    repo = root / "rules_repo"
    (repo / "rules").mkdir(parents=True, exist_ok=True)
    status_line = "状态：使用者已定" if approved else "状态：待使用者定"
    (repo / "rules" / "rule_checks.md").write_text(
        status_line
        + "\n\n"
        + "| 编号 | 方案 | 第 1 部分 | 第 2 部分 | 程序查 | 审核查 | 违反必须改 |\n"
        + "|---|---|---|---|---|---|---|\n"
        + "| 1 | 两者 | 是 | 否 | 否 | 是 | 是 |\n",
        encoding="utf-8",
    )
    (repo / "rules" / "backbone.md").write_text("- 第 1 条：这是一条规则正文。\n", encoding="utf-8")
    (repo / "rules" / "rule_dictionary.md").write_text("# 规则字典\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "rules"], cwd=repo, check=True)
    return repo


def _write_plan_review_yaml(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _insert_exam_results(
    db: BrokerDB,
    *,
    families: tuple[str, ...] = ("claude", "gemini", "glm"),
    period: float = 1_700_000_000.0,
) -> None:
    # A passed exam is a finished exam period under the current taskbook version (plan 4.11).
    from agent_broker import plan_exam

    plan_exam.write_result(db, plan_exam.program_key(), period, "q1", 1, passed=True, now=period)
    for lane, family in zip(("forward1", "forward2", "adversary"), families):
        key = plan_exam.ExamKey(lane, family, f"{family}-model", plan_exam.taskbook_version())
        plan_exam.ensure_due_row(db, key, now=period)
        plan_exam.write_result(db, key, period, "q1", 1, passed=True, now=period)
        plan_exam.advance_period(db, key, period, now=period, interval_s=14 * 86400.0)


# ------------------------------------------------------------------ scheme marker


def test_default_scheme_is_legacy(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with db.readonly() as conn:
        assert pr.current_scheme(conn) == "legacy"
        assert pr.scheme_for_plan(conn, REPO, REL) == "legacy"
    with db.readonly() as conn:
        rows = conn.execute(
            "SELECT key, value FROM runtime_flags WHERE key=?", (PLAN_GATE_REVIEW_SCHEME_FLAG_KEY,)
        ).fetchall()
    assert rows == []


def test_total_switch_off_means_legacy(tmp_path: Path) -> None:
    db = _db(tmp_path)
    db.set_plan_gate_settings(enabled=True)
    db.set_plan_gate_scheme("triple")
    db.set_plan_gate_settings(enabled=False)
    with db.readonly() as conn:
        assert pr.plan_gate_enabled(conn) is False
        assert pr.scheme_for_plan(conn, REPO, REL) == "legacy"


def test_plan_reviewed_before_enable_stays_legacy(tmp_path: Path) -> None:
    db = _db(tmp_path)
    # A row written before the upgrade has no scheme at all: always the old way.
    _insert_plan_review(db, task_id="t-legacy-1", scheme=None)
    db.set_plan_gate_settings(enabled=True)
    db.set_plan_gate_scheme("triple")
    with db.readonly() as conn:
        first = pr.first_plan_review_row(conn, REPO, REL)
        assert first is not None
        assert first["scheme"] is None
        assert pr.scheme_for_plan(conn, REPO, REL) == "legacy"


def test_first_submission_after_enable_is_triple(tmp_path: Path) -> None:
    db = _db(tmp_path)
    db.set_plan_gate_settings(enabled=True)
    db.set_plan_gate_scheme("triple")
    with db.readonly() as conn:
        assert pr.current_scheme(conn) == "triple"
        assert pr.scheme_for_plan(conn, REPO, REL) == "triple"


def test_disable_then_reenable_classification(tmp_path: Path) -> None:
    db = _db(tmp_path)
    db.set_plan_gate_settings(enabled=True)
    db.set_plan_gate_scheme("triple")
    # First submission while enabled: a new plan.
    _insert_plan_review(db, task_id="t-first", scheme="triple")
    # Switch off: everything runs the old way again.
    db.set_plan_gate_settings(enabled=False)
    with db.readonly() as conn:
        assert pr.scheme_for_plan(conn, REPO, REL) == "legacy"
    _insert_plan_review(db, task_id="t-second", scheme="legacy")
    # Switch on again: the plan keeps its classification from the first submission.
    db.set_plan_gate_settings(enabled=True)
    with db.readonly() as conn:
        assert pr.scheme_for_plan(conn, REPO, REL) == "triple"


# ------------------------------------------------------------------ fingerprints


def test_part1_hash_ignores_status_line_only(tmp_path: Path) -> None:
    a = _plan_text(status="审核中").encode("utf-8")
    b = _plan_text(status="已完成").encode("utf-8")
    assert pt.part1_sha256(a) == pt.part1_sha256(b)
    assert pt.body_norm_sha256(a) == pt.body_norm_sha256(b)


def test_part1_hash_covers_snapshot(tmp_path: Path) -> None:
    a = _plan_text(snapshot="第一项口径。").encode("utf-8")
    b = _plan_text(snapshot="第一项口径改了。").encode("utf-8")
    assert pt.part1_sha256(a) != pt.part1_sha256(b)


def test_part2_edit_keeps_part1_hash(tmp_path: Path) -> None:
    a = _plan_text(part2="第 2 部分的正文。").encode("utf-8")
    b = _plan_text(part2="第 2 部分的正文改了。").encode("utf-8")
    assert pt.part1_sha256(a) == pt.part1_sha256(b)
    assert pt.body_norm_sha256(a) != pt.body_norm_sha256(b)


# ------------------------------------------------------------------ migration


def _old_db_module(tmp_path: Path):
    """The newest revision of db.py that predates the T8 tables, loaded as its own module."""
    repo_root = Path(__file__).resolve().parents[1]
    if not (repo_root / ".git").exists():
        return None
    revs = subprocess.run(
        ["git", "-C", str(repo_root), "rev-list", "HEAD", "--", "src/agent_broker/db.py"],
        capture_output=True,
        text=True,
    )
    if revs.returncode != 0:
        return None
    for rev in revs.stdout.split():
        src = subprocess.run(
            ["git", "-C", str(repo_root), "show", f"{rev}:src/agent_broker/db.py"],
            capture_output=True,
            text=True,
        )
        if src.returncode != 0 or "plan_findings" in src.stdout:
            continue
        path = tmp_path / f"old_db_{rev[:8]}.py"
        path.write_text(src.stdout, encoding="utf-8")
        spec = importlib.util.spec_from_file_location(f"old_db_t8_{rev[:8]}", path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod
    return None


def test_migration_from_current_schema(tmp_path: Path) -> None:
    old_db = _old_db_module(tmp_path)
    if old_db is None:
        pytest.skip("no pre-T8 revision of db.py available in git history")
    db_path = tmp_path / "state.db"

    # 1. An old database, built and written by the pre-T8 code.
    old_db.BrokerDB(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, created_at, updated_at)"
            " VALUES ('t-old', 'plan_review', 'read_only', '/r', '/r', 'main', 'abc', 1.0, 1.0)"
        )
        conn.execute(
            "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES ('t-old', 1, 'p', 'completed', 1.0)"
        )
        conn.execute(
            "INSERT INTO plan_reviews(review_task_id, review_turn_id, plan_repo_root, plan_rel_path, plan_part,"
            " submitted_path, submitted_body_sha256, submitted_has_marker, status, converged, created_at)"
            " VALUES ('t-old', 1, '/repo', 'wip/plan.md', 1, '/repo/wip/plan.md', 'abc123', 1, 'converged', 1, 1.0)"
        )
        conn.commit()

    # 2. The new code opens it: the migration only adds, old rows stay as they are.
    db = BrokerDB(db_path)
    with db.readonly() as conn:
        row = conn.execute("SELECT * FROM plan_reviews WHERE review_task_id='t-old'").fetchone()
        assert row is not None
        assert row["submitted_body_sha256"] == "abc123"
        assert row["status"] == "converged"
        assert row["converged"] == 1
        assert row["scheme"] is None
        assert row["part1_sha256"] is None
        assert row["body_norm_sha256"] is None
        assert row["created_at"] == 1.0
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(plan_reviews)").fetchall()}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert {
        "scheme",
        "part1_sha256",
        "body_norm_sha256",
        "plan_copy_path",
        "rules_commit",
        "table_sha256",
        "round_no",
        "counts_round",
        "plan_scale",
        "user_notice",
    }.issubset(cols)
    assert {
        "plan_lane_turns",
        "plan_lanes",
        "plan_findings",
        "plan_objections",
        "user_quotes",
        "quote_plan_links",
        "plan_exam_results",
        "plan_exam_due",
        "plan_notices",
    }.issubset(tables)

    # 3. The old code opens the migrated database and still reads the old row.
    old_db.BrokerDB(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM plan_reviews WHERE review_task_id='t-old'").fetchone()
        assert row is not None
        assert row["submitted_body_sha256"] == "abc123"
        assert row["status"] == "converged"
        assert row["converged"] == 1
        # The old code writes with the old column set only: still fine.
        conn.execute(
            "INSERT INTO plan_reviews(review_task_id, review_turn_id, plan_repo_root, plan_rel_path, plan_part,"
            " submitted_path, submitted_body_sha256, submitted_has_marker, status, converged, created_at)"
            " VALUES ('t-old-2', 1, '/repo', 'wip/plan2.md', 1, '/repo/wip/plan2.md', 'abc124', 1, 'pending', 0, 2.0)"
        )
        conn.commit()


# ------------------------------------------------------------------ enable guard


def test_enable_triple_refused_without_exam_or_approved_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = _write_plan_review_yaml(
        tmp_path / "plan_review.yaml", "exam_max_false_positives: 0.5\npart1_char_limit: 3000\n"
    )
    monkeypatch.setenv("AGENT_BROKER_PLAN_REVIEW", str(yaml_path))
    _write_rules_repo(tmp_path, approved=False)

    rc, out, err = _run_plan_gate("enable", state_dir=state_dir, scheme="triple")
    assert rc != 0
    assert "triple" in err or "考试" in err or "表" in err
    assert out == ""
    # Nothing was switched on.
    with sqlite3.connect(state_dir / "state.db") as conn:
        flags = dict(conn.execute("SELECT key, value FROM runtime_flags").fetchall())
    assert flags.get("plan_gate.enabled") != "1"
    assert flags.get(PLAN_GATE_REVIEW_SCHEME_FLAG_KEY) != "triple"

    # An approved table alone is not enough: no exam results yet.
    rules_repo = _write_rules_repo(tmp_path / "approved", approved=True)
    db = BrokerDB(state_dir / "state.db")
    db.set_plan_gate_settings(shared_rule_dictionary_path=str(rules_repo / "rules" / "rule_dictionary.md"))
    rc2, _out2, err2 = _run_plan_gate("enable", state_dir=state_dir, scheme="triple")
    assert rc2 != 0
    assert "考试" in err2


def test_enable_triple_needs_three_distinct_families(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = _write_plan_review_yaml(tmp_path / "plan_review.yaml", "exam_max_false_positives: 0.5\n")
    monkeypatch.setenv("AGENT_BROKER_PLAN_REVIEW", str(yaml_path))
    rules_repo = _write_rules_repo(tmp_path, approved=True)
    db = BrokerDB(state_dir / "state.db")
    db.set_plan_gate_settings(shared_rule_dictionary_path=str(rules_repo / "rules" / "rule_dictionary.md"))

    # Two different families cannot staff three lanes.
    _insert_exam_results(db, families=("claude", "claude", "glm"))
    rc, _out, err = _run_plan_gate("enable", state_dir=state_dir, scheme="triple")
    assert rc != 0
    assert "家族" in err

    # Three distinct families: the switch goes on.
    _insert_exam_results(db, families=("claude", "gemini", "glm"), period=1_700_000_100.0)
    rc2, out2, err2 = _run_plan_gate("enable", state_dir=state_dir, scheme="triple")
    assert rc2 == 0, err2
    with sqlite3.connect(state_dir / "state.db") as conn:
        flags = dict(conn.execute("SELECT key, value FROM runtime_flags").fetchall())
    assert flags["plan_gate.enabled"] == "1"
    assert flags[PLAN_GATE_REVIEW_SCHEME_FLAG_KEY] == "triple"


# Every command sequence that ends with "scheme triple and the total switch on".
# The last step is the one that makes it so; it has to run the enable check.
_ROUTES_TO_TRIPLE_ON: dict[str, tuple[tuple[str, str | None], ...]] = {
    "enable_with_scheme": (("enable", "triple"),),
    "set_scheme_while_off_then_enable": (("set-scheme", "triple"), ("enable", None)),
    "set_scheme_while_off_then_enable_with_scheme": (("set-scheme", "triple"), ("enable", "triple")),
    "enable_then_set_scheme": (("enable", None), ("set-scheme", "triple")),
    "enable_legacy_then_set_scheme": (("enable", "legacy"), ("set-scheme", "triple")),
    "enable_legacy_then_enable_with_scheme": (("enable", "legacy"), ("enable", "triple")),
    "enable_disable_set_scheme_enable": (
        ("enable", None),
        ("disable", None),
        ("set-scheme", "triple"),
        ("enable", None),
    ),
}


def _gate_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, exam_passed: bool) -> tuple[Path, BrokerDB, Path]:
    """A state dir whose table is final and whose limit is set; the exam is passed or not taken."""
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = _write_plan_review_yaml(tmp_path / "plan_review.yaml", "exam_max_false_positives: 0.5\n")
    monkeypatch.setenv("AGENT_BROKER_PLAN_REVIEW", str(yaml_path))
    rules_repo = _write_rules_repo(tmp_path, approved=True)
    db = BrokerDB(state_dir / "state.db")
    db.set_plan_gate_settings(shared_rule_dictionary_path=str(rules_repo / "rules" / "rule_dictionary.md"))
    if exam_passed:
        _insert_exam_results(db)
    return state_dir, db, yaml_path


def _gate_flags(state_dir: Path) -> dict[str, str]:
    with sqlite3.connect(state_dir / "state.db") as conn:
        return dict(conn.execute("SELECT key, value FROM runtime_flags").fetchall())


def _triple_is_on(flags: dict[str, str]) -> bool:
    return flags.get("plan_gate.enabled") == "1" and flags.get(PLAN_GATE_REVIEW_SCHEME_FLAG_KEY) == "triple"


@pytest.mark.parametrize("route", sorted(_ROUTES_TO_TRIPLE_ON))
def test_every_route_to_triple_on_runs_the_enable_check(
    route: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir, _db_, _yaml = _gate_rig(tmp_path, monkeypatch, exam_passed=False)
    *lead, last = _ROUTES_TO_TRIPLE_ON[route]
    for action, scheme in lead:
        rc, _out, err = _run_plan_gate(action, state_dir=state_dir, scheme=scheme)
        assert rc == 0, (action, scheme, err)
    before = _gate_flags(state_dir)
    assert not _triple_is_on(before)

    rc, out, err = _run_plan_gate(last[0], state_dir=state_dir, scheme=last[1])
    assert rc != 0, (route, out)
    assert out == ""
    assert "考试" in err
    # The refused step wrote nothing: the switch and the scheme are what they were.
    assert _gate_flags(state_dir) == before


@pytest.mark.parametrize("route", sorted(_ROUTES_TO_TRIPLE_ON))
def test_every_route_to_triple_on_opens_once_the_check_passes(
    route: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir, _db_, _yaml = _gate_rig(tmp_path, monkeypatch, exam_passed=True)
    for action, scheme in _ROUTES_TO_TRIPLE_ON[route]:
        rc, _out, err = _run_plan_gate(action, state_dir=state_dir, scheme=scheme)
        assert rc == 0, (action, scheme, err)
    assert _triple_is_on(_gate_flags(state_dir))
    status = json.loads(_run_plan_gate("status", state_dir=state_dir)[1])
    assert (status["enabled"], status["scheme"]) == (True, "triple")


def test_set_scheme_triple_while_off_is_recorded_but_not_in_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Writing the scheme down while the total switch is off needs no exam; status shows both."""
    state_dir, db, _yaml = _gate_rig(tmp_path, monkeypatch, exam_passed=False)
    rc, out, err = _run_plan_gate("set-scheme", state_dir=state_dir, scheme="triple")
    assert rc == 0, err
    payload = json.loads(out)
    assert (payload["scheme"], payload["enabled"]) == ("triple", False)

    rc2, out2, err2 = _run_plan_gate("status", state_dir=state_dir)
    assert rc2 == 0, err2
    status = json.loads(out2)
    assert (status["scheme"], status["enabled"]) == ("triple", False)
    # Not in force: with the total switch off every plan still goes the old way.
    with db.readonly() as conn:
        assert pr.scheme_for_plan(conn, REPO, REL) == pr.REVIEW_SCHEME_LEGACY

    # The reported hole: a plain enable now ends in "triple and on", so it is checked.
    rc3, out3, err3 = _run_plan_gate("enable", state_dir=state_dir)
    assert rc3 != 0
    assert out3 == ""
    assert "triple" in err3 and "考试" in err3
    assert _gate_flags(state_dir).get("plan_gate.enabled") != "1"
    assert json.loads(_run_plan_gate("status", state_dir=state_dir)[1])["enabled"] is False


def test_reenable_with_stored_triple_is_checked_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Off and on again: the scheme stays triple in the DB, so the plain enable checks again."""
    state_dir, _db_, yaml_path = _gate_rig(tmp_path, monkeypatch, exam_passed=True)
    assert _run_plan_gate("enable", state_dir=state_dir, scheme="triple")[0] == 0
    assert _run_plan_gate("disable", state_dir=state_dir)[0] == 0
    # Still fine: it opens again.
    assert _run_plan_gate("enable", state_dir=state_dir)[0] == 0
    assert _run_plan_gate("disable", state_dir=state_dir)[0] == 0

    # A condition is gone meanwhile (the false-positive limit is no longer set).
    yaml_path.write_text("part1_char_limit: 3000\n", encoding="utf-8")
    rc, out, err = _run_plan_gate("enable", state_dir=state_dir)
    assert rc != 0
    assert out == ""
    assert "exam_max_false_positives" in err
    flags = _gate_flags(state_dir)
    assert flags["plan_gate.enabled"] == "0"
    assert flags[PLAN_GATE_REVIEW_SCHEME_FLAG_KEY] == "triple"


def test_enable_with_other_shared_dict_while_triple_on_is_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pointing a running new review at a rule repo whose table is not final is refused."""
    state_dir, _db_, _yaml = _gate_rig(tmp_path, monkeypatch, exam_passed=True)
    assert _run_plan_gate("enable", state_dir=state_dir, scheme="triple")[0] == 0
    before = _gate_flags(state_dir)

    other_repo = _write_rules_repo(tmp_path / "other", approved=False)
    other_dict = other_repo / "rules" / "rule_dictionary.md"
    cfg = {
        "version": 1,
        "fresh_calls": 50,
        "notes": {"block": "blocked", "stop": "stop", "danger": "danger"},
        "edit_code": {
            "code_exts": [".py"],
            "code_names": ["Makefile"],
            "config_exts": [".yaml"],
            "draft_dirs": ["wip"],
        },
        "wrappers": {},
        "command_triggers": [],
        "deny": [],
    }
    other_dict.write_text(
        "# Shared Rule Dictionary\n\n"
        "<!-- rule-dict:index:start -->\n- test\n<!-- rule-dict:index:end -->\n\n"
        "<!-- rule-dict:config:start -->\n```json\n"
        + json.dumps(cfg, indent=2)
        + "\n```\n<!-- rule-dict:config:end -->\n",
        encoding="utf-8",
    )
    rc, out, err = _run_plan_gate("enable", state_dir=state_dir, shared_dict=str(other_dict))
    assert rc != 0, out
    assert out == ""
    assert "定稿" in err
    assert _gate_flags(state_dir) == before


def test_legacy_plan_gate_never_runs_the_triple_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Under the old way enable, disable and status print what they always printed, and check nothing."""
    from agent_broker import cli as cli_mod

    def _boom(*_args: object, **_kwargs: object) -> list[str]:
        raise AssertionError("the triple enable check must not run under the old way")

    monkeypatch.setattr(cli_mod, "_triple_enable_blockers", _boom)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    db_path = str(state_dir / "state.db")

    def _dump(payload: dict[str, object]) -> str:
        return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    off = {"enabled": False, "shared_rule_dictionary_path": None, "db_path": db_path}
    on = {"enabled": True, "shared_rule_dictionary_path": None, "db_path": db_path}
    expected = [
        ("status", None, {"action": "status", "enabled": False, "scheme": "legacy",
                          "shared_rule_dictionary_path": None, "db_path": db_path, "db_exists": False}),
        ("enable", None, {"action": "enable", **on}),
        ("status", None, {"action": "status", "enabled": True, "scheme": "legacy",
                          "shared_rule_dictionary_path": None, "db_path": db_path, "db_exists": True}),
        ("disable", None, {"action": "disable", **off}),
        ("enable", "legacy", {"action": "enable", **on}),
        ("set-scheme", "legacy", {"action": "set-scheme", "scheme": "legacy", **on}),
        ("enable", None, {"action": "enable", **on}),
        ("disable", None, {"action": "disable", **off}),
        ("status", None, {"action": "status", "enabled": False, "scheme": "legacy",
                          "shared_rule_dictionary_path": None, "db_path": db_path, "db_exists": True}),
    ]
    for action, scheme, payload in expected:
        rc, out, err = _run_plan_gate(action, state_dir=state_dir, scheme=scheme)
        assert rc == 0, (action, err)
        assert err == ""
        assert out == _dump(payload), action


def test_plan_command_help_says_what_the_commands_do() -> None:
    """The four help texts that were behind the code."""
    from agent_broker import cli as cli_mod

    class _Captured(Exception):
        def __init__(self, parser: argparse.ArgumentParser) -> None:
            self.parser = parser

    def _capture(self: argparse.ArgumentParser, args: object = None, namespace: object = None) -> None:
        raise _Captured(self)

    # cli.main builds its parser on the spot: let parse_args hand it over, nothing is run.
    with pytest.MonkeyPatch.context() as m:
        m.delenv("AGENT_BROKER_WORKER", raising=False)
        m.setattr(argparse.ArgumentParser, "parse_args", _capture)
        with pytest.raises(_Captured) as info:
            cli_mod.main(["status"])

    def _subparsers(parser: argparse.ArgumentParser) -> argparse._SubParsersAction:
        return next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))

    def _option_help(parser: argparse.ArgumentParser, flag: str) -> str:
        return str(next(a for a in parser._actions if flag in a.option_strings).help or "")

    top = _subparsers(info.value.parser)
    listed = {str(a.dest): str(a.help or "") for a in top._choices_actions}

    review_help = listed["plan-review"]
    for word in ("status", "waive", "continue", "decide"):
        assert word in review_help, word
    assert "write" in review_help  # waive, continue and decide write the DB
    assert not review_help.rstrip().endswith("(read-only)")  # only status is read-only
    assert "set-scheme" in listed["plan-gate"]

    assert "JSON" in _option_help(top.choices["plan-review"], "--json")
    run_parser = _subparsers(top.choices["plan-exam"]).choices["run"]
    assert "quote" in _option_help(run_parser, "--with-quote-samples").lower()


# ------------------------------------------------------------------ state query


def test_state_query_only_reads_verdict_records(tmp_path: Path) -> None:
    db = _db(tmp_path)
    db.set_plan_gate_settings(enabled=True)
    db.set_plan_gate_scheme("triple")

    plan_path = tmp_path / "repo" / "wip" / "plan.md"
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    raw = _plan_text().encode("utf-8")
    plan_path.write_bytes(raw)
    repo_root = str(tmp_path / "repo")
    rel = "wip/plan.md"

    _insert_plan_review(
        db,
        task_id="t-verdict",
        repo=repo_root,
        rel=rel,
        part=1,
        scheme="triple",
        status="converged",
        converged=1,
        part1_sha256=pt.part1_sha256(raw),
    )
    # Later rows that are not verdicts must not change the answer.
    for i, status in enumerate(("failed", "cancelled", "pending", "lanes_incomplete", "advisory")):
        _insert_plan_review(
            db,
            task_id=f"t-noise-{i}",
            repo=repo_root,
            rel=rel,
            part=1,
            scheme="triple",
            status=status,
            converged=0,
            created_at=time.time() + i + 1,
        )

    with db.readonly() as conn:
        state = pr.query_plan_part_state(conn, repo_root, rel, 1, plan_path=plan_path)
    assert state.state == pr.PART_STATE_PASSED
    assert state.record is not None
    assert state.record["review_task_id"] == "t-verdict"

    # A verdict that is not a pass reads as not passed.
    _insert_plan_review(
        db,
        task_id="t-notpassed",
        repo=repo_root,
        rel=rel,
        part=1,
        scheme="triple",
        status="not_converged",
        converged=0,
        part1_sha256=pt.part1_sha256(raw),
        created_at=time.time() + 100,
    )
    with db.readonly() as conn:
        state2 = pr.query_plan_part_state(conn, repo_root, rel, 1, plan_path=plan_path)
    assert state2.state == pr.PART_STATE_NOT_PASSED

    # Nothing reviewed at all reads as not reviewed.
    with db.readonly() as conn:
        state3 = pr.query_plan_part_state(conn, repo_root, rel, 2, plan_path=plan_path)
    assert state3.state == pr.PART_STATE_NOT_REVIEWED
    assert state3.record is None


def test_state_query_reports_changed_content(tmp_path: Path) -> None:
    db = _db(tmp_path)
    db.set_plan_gate_settings(enabled=True)
    db.set_plan_gate_scheme("triple")
    plan_path = tmp_path / "repo" / "wip" / "plan.md"
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    raw = _plan_text().encode("utf-8")
    plan_path.write_bytes(raw)
    repo_root = str(tmp_path / "repo")
    rel = "wip/plan.md"
    _insert_plan_review(
        db,
        task_id="t-verdict",
        repo=repo_root,
        rel=rel,
        part=1,
        scheme="triple",
        status="converged",
        converged=1,
        part1_sha256=pt.part1_sha256(raw),
    )
    with db.readonly() as conn:
        assert pr.query_plan_part_state(conn, repo_root, rel, 1, plan_path=plan_path).state == pr.PART_STATE_PASSED

    # Part 1 changed after the review: the state reads as changed.
    changed = _plan_text(snapshot="第一项口径改了。").encode("utf-8")
    plan_path.write_bytes(changed)
    with db.readonly() as conn:
        state = pr.query_plan_part_state(conn, repo_root, rel, 1, plan_path=plan_path)
    assert state.state == pr.PART_STATE_CHANGED

    # Part 2 is checked with the whole-body fingerprint: a Part 2 edit counts too.
    raw2 = _plan_text(part2="第 2 部分的正文。").encode("utf-8")
    plan_path.write_bytes(raw2)
    _insert_plan_review(
        db,
        task_id="t-verdict2",
        repo=repo_root,
        rel=rel,
        part=2,
        scheme="triple",
        status="converged",
        converged=1,
        body_norm_sha256=pt.body_norm_sha256(raw2),
    )
    with db.readonly() as conn:
        state2 = pr.query_plan_part_state(conn, repo_root, rel, 2, plan_path=plan_path)
    assert state2.state == pr.PART_STATE_PASSED
    plan_path.write_bytes(_plan_text(part2="第 2 部分的正文改了。").encode("utf-8"))
    with db.readonly() as conn:
        state3 = pr.query_plan_part_state(conn, repo_root, rel, 2, plan_path=plan_path)
    assert state3.state == pr.PART_STATE_CHANGED


# ------------------------------------------------------------------ schema / cli


def test_new_tables_and_columns_created(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with db.readonly() as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        task_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        pr_cols = {r["name"] for r in conn.execute("PRAGMA table_info(plan_reviews)").fetchall()}
    assert {
        "plan_lane_turns",
        "plan_lanes",
        "plan_findings",
        "plan_objections",
        "user_quotes",
        "quote_plan_links",
        "plan_exam_results",
        "plan_exam_due",
        "plan_notices",
    }.issubset(tables)
    assert "review_lane" in task_cols
    assert {
        "scheme",
        "part1_sha256",
        "body_norm_sha256",
        "plan_copy_path",
        "rules_commit",
        "table_sha256",
        "round_no",
        "counts_round",
        "plan_scale",
        "user_notice",
    }.issubset(pr_cols)


def test_plan_gate_status_shows_scheme(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    rc, out, err = _run_plan_gate("status", state_dir=state_dir)
    assert rc == 0, err
    payload = json.loads(out)
    assert payload["scheme"] == "legacy"

    db = BrokerDB(state_dir / "state.db")
    db.set_plan_gate_scheme("triple")
    rc2, out2, err2 = _run_plan_gate("status", state_dir=state_dir)
    assert rc2 == 0, err2
    assert json.loads(out2)["scheme"] == "triple"


def test_set_scheme_command_sets_flag(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    rc, _out, err = _run_plan_gate("set-scheme", state_dir=state_dir, scheme="legacy")
    assert rc == 0, err
    with sqlite3.connect(state_dir / "state.db") as conn:
        flags = dict(conn.execute("SELECT key, value FROM runtime_flags").fetchall())
    assert flags[PLAN_GATE_REVIEW_SCHEME_FLAG_KEY] == "legacy"

    rc2, _out2, err2 = _run_plan_gate("set-scheme", state_dir=state_dir, scheme="triple")
    assert rc2 == 0, err2
    with sqlite3.connect(state_dir / "state.db") as conn:
        flags2 = dict(conn.execute("SELECT key, value FROM runtime_flags").fetchall())
    assert flags2[PLAN_GATE_REVIEW_SCHEME_FLAG_KEY] == "triple"


def test_legacy_enable_output_is_unchanged(tmp_path: Path) -> None:
    """With the marker off, the enable output stays byte-identical to the old one."""
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    rc, out, err = _run_plan_gate("enable", state_dir=state_dir)
    assert rc == 0, err
    payload = json.loads(out)
    assert payload["action"] == "enable"
    assert payload["enabled"] is True
    assert payload["shared_rule_dictionary_path"] is None
    assert set(payload) == {"action", "enabled", "shared_rule_dictionary_path", "db_path"}


# ------------------------------------------------------------------ config


def test_plan_review_yaml_defaults_and_overrides(tmp_path: Path) -> None:
    settings, warnings = load_plan_review_settings(None)
    assert warnings == []
    assert settings.part1_char_limit == 3000
    assert settings.exam_max_false_positives is None
    assert settings.exam_repeats_enable == 2
    assert settings.exam_repeats_periodic == 1
    assert settings.exam_interval_days == 14
    assert settings.exam_recent_start_minutes == 60
    assert settings.exam_max_failed_starts == 3
    assert settings.parent_gone_minutes == 10
    assert settings.max_reasks == 2
    assert settings.adversary_batch_size == 40
    assert settings.min_quote_chars == 6
    assert settings.quote_lookback_days == 30

    path = tmp_path / "plan_review.yaml"
    path.write_text(
        "part1_char_limit: 1200\nexam_max_false_positives: 0.5\nmin_quote_chars: 8\n",
        encoding="utf-8",
    )
    settings2, warnings2 = load_plan_review_settings(path)
    assert warnings2 == []
    assert settings2.part1_char_limit == 1200
    assert settings2.exam_max_false_positives == 0.5
    assert settings2.min_quote_chars == 8
    assert settings2.adversary_batch_size == 40


def test_part1_char_limit_is_configurable(tmp_path: Path) -> None:
    text = _plan_text()
    report_default = pt.evaluate_part1(text)
    assert report_default.limit == 3000
    report_small = pt.evaluate_part1(text, limit=10)
    assert report_small.limit == 10
    assert report_small.over_limit is True
    assert report_default.over_limit is False


# ---------------------------------------------- objection state and notices (plan 4.3)


def test_objection_has_its_own_state_column(tmp_path: Path) -> None:
    """An objection has its own state (pending, to the user, settled).

    The state of the plan review row does not change with it, and there is no
    "waiting for the user" state there (plan 4.3).
    """
    db = _db(tmp_path)
    with db.readonly() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(plan_objections)").fetchall()}
    assert "status" in cols

    with db.immediate() as conn:
        conn.execute(
            "INSERT INTO plan_findings(review_id, source, kind, status, created_at)"
            " VALUES (1, 'adversary', 'violation', 'open', ?)",
            (time.time(),),
        )
        conn.execute(
            "INSERT INTO plan_objections(finding_id, status, author_reason, created_at)"
            " VALUES (1, '待核对', '作者的理由', ?)",
            (time.time(),),
        )
    with db.readonly() as conn:
        row = conn.execute("SELECT status, author_reason FROM plan_objections").fetchone()
    assert row["status"] == "待核对"
    assert row["author_reason"] == "作者的理由"

    # The states of an objection are exactly the three of plan 4.3.
    assert pr.OBJECTION_STATUSES == ("待核对", "待使用者定", "已定")
    # No state of the plan review row waits for the user.
    assert not any("wait" in status.lower() for status in pr.VERDICT_REVIEW_STATUSES)
    assert not hasattr(pr, "PART_STATE_WAITING_FOR_USER")


def test_plan_notice_write_function(tmp_path: Path) -> None:
    """The notice table has one write function that everyone else uses."""
    db = _db(tmp_path)
    notice_id = db.add_plan_notice("lanes_incomplete", "三路凑不齐，缺反方")
    assert notice_id > 0
    notices = db.list_plan_notices()
    assert len(notices) == 1
    assert notices[0]["kind"] == "lanes_incomplete"
    assert notices[0]["body"] == "三路凑不齐，缺反方"
    assert notices[0]["created_at"] > 0
    assert notices[0]["delivered_at"] is None

    assert db.mark_plan_notice_delivered(notice_id) is True
    assert db.mark_plan_notice_delivered(notice_id) is False
    notices2 = db.list_plan_notices()
    assert notices2[0]["delivered_at"] is not None


def test_triple_enable_blockers_uses_same_plan_review_yaml_as_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cli._triple_enable_blockers 和 runner.plan_review_settings() 读的是同一份 plan_review.yaml。"""
    from agent_broker import cli as cli_mod
    from agent_broker.config import PLAN_REVIEW_SETTINGS_ENV, plan_review_settings_path
    from agent_broker.runner import default_config_path

    cfg_dir = tmp_path / "custom_cfg"
    cfg_dir.mkdir()
    cfg_path = cfg_dir / "config.yaml"
    cfg_path.write_text("", encoding="utf-8")
    pr_yaml = cfg_dir / "plan_review.yaml"
    pr_yaml.write_text(
        "exam_max_false_positives: 3\nexam_pass_window_days: 14\n",
        encoding="utf-8",
    )
    monkeypatch.delenv(PLAN_REVIEW_SETTINGS_ENV, raising=False)
    monkeypatch.setenv("AGENT_BROKER_CONFIG", str(cfg_path))
    assert cli_mod._cli_plan_review_settings_path() == plan_review_settings_path(default_config_path()) == pr_yaml

    db = _db(tmp_path)
    blockers = cli_mod._triple_enable_blockers(db, None)
    # 两项使用者必定的数值已在 custom_cfg/plan_review.yaml 里填好，不会再报它们缺失。
    assert not any("exam_max_false_positives" in b or "exam_pass_window_days" in b for b in blockers)
