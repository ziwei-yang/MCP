"""T6 — structured labels (plan §2.6): dual-review routes, implement empty patches, start_new_task adoption."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from typing import Any

import pytest

from agent_broker.analytics import (
    extract_dual_review_routes,
    extract_empty_patches,
    extract_start_new_task_adoptions,
)
from agent_broker.db import BrokerDB

T0 = 1_796_800_000.0
H = 3600.0
SECRET = "SECRET-RECOMMENDATION-BODY-DO-NOT-LEAK"


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    p = tmp_path / "state.db"
    BrokerDB(p)
    c = sqlite3.connect(p)
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def add_task(
    c: sqlite3.Connection,
    task_id: str,
    *,
    role: str = "implement",
    parent: str | None = None,
    caller: str | None = None,
    repo: str = "/repo",
    origin: str | None = None,
    created_at: float = T0,
) -> None:
    c.execute(
        "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, caller, "
        "parent_task_id, origin, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (task_id, role, "worktree_write", repo, repo, "main", "abc", caller, parent, origin, created_at, created_at),
    )


def add_turn(
    c: sqlite3.Connection,
    task_id: str,
    turn_id: int = 1,
    *,
    status: str = "completed",
    summary: dict[str, Any] | None = None,
    patch_sha: str | None = None,
    ended_at: float = T0 + H,
) -> None:
    c.execute(
        "INSERT INTO turns(task_id, turn_id, prompt, status, summary_json, patch_sha256, created_at, ended_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (task_id, turn_id, "p", status, json.dumps(summary) if summary is not None else None, patch_sha, T0, ended_at),
    )


_ATT_N = [0]


def add_attempt(
    c: sqlite3.Connection,
    task_id: str,
    turn_id: int = 1,
    *,
    tokens: tuple[int | None, int | None, int | None, int | None] = (None, None, None, None),
    model: str = "m",
    status: str = "completed",
) -> None:
    _ATT_N[0] += 1
    c.execute(
        "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, quota_scope_id, "
        "model_id, pool_name, tier_name, config_generation, runner_pid, runner_start_time, lease_expires_at, "
        "started_at, ended_at, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (f"a{_ATT_N[0]}", task_id, turn_id, status, "w", "acc", "claude", "claude:h:default", model, "p", "t", 1, 1,
         "x", T0, T0, T0 + 60, *tokens),
    )


def add_journal(c: sqlite3.Connection, task_id: str, turn_id: int, status: str) -> None:
    c.execute(
        "INSERT INTO apply_journals(journal_id, task_id, turn_id, repo_root, target_branch, base_oid, pre_index_tree, "
        "patch_sha256, per_path_hashes_json, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (f"j-{task_id}-{turn_id}-{status}", task_id, turn_id, "/repo", "main", "abc", "t", "sha", "{}", status, T0, T0),
    )


# ---------------------------------------------------------------------------
# dual review routes
# ---------------------------------------------------------------------------


def _report(idx: int, child: str | None, verdict: str | None, *, status: str = "completed", model: str = "m") -> dict:
    return {
        "route_index": idx,
        "child_task_id": child,
        "worker_id": f"w{idx}",
        "model_id": model,
        "status": status,
        "review_verdict": verdict,
        "conclusion": SECRET,
    }


def test_dual_review_routes_with_child_tokens(conn: sqlite3.Connection) -> None:
    add_task(conn, "P", role="review")
    add_task(conn, "C1", role="review", parent="P")
    add_task(conn, "C2", role="review", parent="P")
    add_turn(conn, "P", summary={"dual_review": {"degraded_to_single": False},
                                 "reports": [_report(1, "C1", "approved", model="ma"),
                                             _report(2, "C2", "changes_requested", model="mb")]})
    add_turn(conn, "C1")
    add_turn(conn, "C2")
    add_attempt(conn, "C1", tokens=(10, 100, 5, 7))
    add_attempt(conn, "C1", tokens=(1, 0, 0, 3), status="failed")
    add_attempt(conn, "C2", tokens=(None, None, None, None))
    out = extract_dual_review_routes(conn)
    (p,) = out
    assert p["task_id"] == "P" and p["label_status"] == "ok" and p["degraded_to_single"] is False
    r1, r2 = p["routes"]
    assert (r1["review_verdict"], r1["status"], r1["model_id"], r1["worker_id"], r1["child_task_id"]) == (
        "approved", "completed", "ma", "w1", "C1")
    assert (r1["input_tokens"], r1["cache_read_tokens"], r1["cache_write_tokens"], r1["output_tokens"]) == (11, 100, 5, 10)
    assert r1["token_status"] == "known"
    assert r2["token_status"] == "unknown"
    assert r2["output_tokens"] is None and r2["input_tokens"] is None  # never 0
    assert p["verdict_disagree"] is True
    assert SECRET not in json.dumps(out)
    assert "conclusion" not in r1


def test_dual_review_agreeing_routes(conn: sqlite3.Connection) -> None:
    add_task(conn, "P", role="review")
    add_task(conn, "C1", role="review", parent="P")
    add_task(conn, "C2", role="review", parent="P")
    add_turn(conn, "P", summary={"reports": [_report(1, "C1", "approved"), _report(2, "C2", "approved")]})
    assert extract_dual_review_routes(conn)[0]["verdict_disagree"] is False


def test_dual_review_failed_route_gives_no_disagreement_value(conn: sqlite3.Connection) -> None:
    add_task(conn, "P", role="review")
    add_task(conn, "C1", role="review", parent="P")
    add_task(conn, "C2", role="review", parent="P")
    add_turn(conn, "P", summary={"reports": [_report(1, "C1", "approved"), _report(2, "C2", None, status="failed")]})
    assert extract_dual_review_routes(conn)[0]["verdict_disagree"] is None


def test_historical_parent_without_reports_is_historical_missing(conn: sqlite3.Connection) -> None:
    add_task(conn, "OLD", role="review")
    add_task(conn, "OC1", role="review", parent="OLD")
    add_task(conn, "OC2", role="review", parent="OLD")
    add_turn(conn, "OLD", summary={"conclusion": SECRET})
    (p,) = extract_dual_review_routes(conn)
    assert p["task_id"] == "OLD"
    assert p["label_status"] == "historical_missing"
    assert p["label_display"] == "历史缺失"
    assert p["routes"] == []
    assert p["verdict_disagree"] is None  # never treated as 0% disagreement


def test_degraded_single_route_uses_parent_attempts(conn: sqlite3.Connection) -> None:
    add_task(conn, "D", role="review")
    rep = _report(1, None, "approved")
    add_turn(conn, "D", summary={"dual_review": {"degraded_to_single": True}, "reports": [rep]})
    add_attempt(conn, "D", tokens=(1, 2, 3, 4))
    (p,) = extract_dual_review_routes(conn)
    assert p["degraded_to_single"] is True
    (r,) = p["routes"]
    assert r["output_tokens"] == 4 and r["token_status"] == "known"
    assert p["verdict_disagree"] is None


def test_plain_tasks_are_not_dual_review(conn: sqlite3.Connection) -> None:
    add_task(conn, "X", role="review")
    add_turn(conn, "X", summary={"review_verdict": "approved"})
    assert extract_dual_review_routes(conn) == []


# ---------------------------------------------------------------------------
# implement empty patch
# ---------------------------------------------------------------------------


def test_empty_patch_detection(conn: sqlite3.Connection) -> None:
    add_task(conn, "E1")
    add_turn(conn, "E1", patch_sha=None, summary={"changed_files": ["a.py"]})
    add_task(conn, "E2")
    add_turn(conn, "E2", patch_sha="sha", summary={"changed_files": []})
    add_task(conn, "N1")
    add_turn(conn, "N1", patch_sha="sha", summary={"changed_files": ["a.py"]})
    add_task(conn, "N2")  # empty-looking but actually applied
    add_turn(conn, "N2", patch_sha=None, summary={"changed_files": []})
    add_journal(conn, "N2", 1, "applied")
    add_task(conn, "E3")  # non-applied journal does not rescue
    add_turn(conn, "E3", patch_sha=None)
    add_journal(conn, "E3", 1, "rolled_back")
    add_task(conn, "F")
    add_turn(conn, "F", status="failed", patch_sha=None)
    add_task(conn, "R", role="review")
    add_turn(conn, "R", patch_sha=None)
    add_task(conn, "B", origin="benchmark")
    add_turn(conn, "B", patch_sha=None)
    rows = {(r["task_id"], r["turn_id"]): r for r in extract_empty_patches(conn)}
    assert set(rows) == {("E1", 1), ("E2", 1), ("N1", 1), ("N2", 1), ("E3", 1)}
    assert rows[("E1", 1)]["empty_patch"] is True
    assert rows[("E2", 1)]["empty_patch"] is True
    assert rows[("N1", 1)]["empty_patch"] is False
    assert rows[("N2", 1)]["empty_patch"] is False and rows[("N2", 1)]["applied"] is True
    assert rows[("E3", 1)]["empty_patch"] is True


def test_empty_patch_multi_turn_journal_is_per_turn(conn: sqlite3.Connection) -> None:
    add_task(conn, "M")
    add_turn(conn, "M", 1, patch_sha=None)
    add_turn(conn, "M", 2, patch_sha=None)
    add_journal(conn, "M", 2, "applied")
    rows = {r["turn_id"]: r["empty_patch"] for r in extract_empty_patches(conn)}
    assert rows == {1: True, 2: False}


# ---------------------------------------------------------------------------
# start_new_task adoption
# ---------------------------------------------------------------------------


def _suggest(rec: str = "start_new_task") -> dict[str, Any]:
    return {"session_context": {"next_step_recommendation": rec, "recommendation_reason": SECRET}}


def test_start_new_task_adoption_priorities(conn: sqlite3.Connection) -> None:
    end = T0 + H
    # NA: has turn+1 -> not_adopted even though same caller opens a new task within 2h
    add_task(conn, "NA", caller="alice", repo="/r1")
    add_turn(conn, "NA", 1, summary=_suggest(), ended_at=end)
    add_turn(conn, "NA", 2, ended_at=end + 600)
    add_task(conn, "NA-new", caller="alice", repo="/r1", created_at=end + 300)
    # AD: adopted (same caller + repo within 2h)
    add_task(conn, "AD", role="test", caller="bob", repo="/r2")
    add_turn(conn, "AD", 1, summary=_suggest(), ended_at=end)
    add_task(conn, "AD-new", caller="bob", repo="/r2", created_at=end + 1800)
    # LATE: new task after 2h -> indeterminate
    add_task(conn, "LATE", caller="carol", repo="/r3")
    add_turn(conn, "LATE", 1, summary=_suggest(), ended_at=end)
    add_task(conn, "LATE-new", caller="carol", repo="/r3", created_at=end + 2 * H + 1)
    # OTHERREPO: same caller, different repo -> indeterminate
    add_task(conn, "OR", caller="dave", repo="/r4")
    add_turn(conn, "OR", 1, summary=_suggest(), ended_at=end)
    add_task(conn, "OR-new", caller="dave", repo="/elsewhere", created_at=end + 60)
    # CHILD/BEFORE/BENCH new tasks never count as adoption
    add_task(conn, "CH", caller="erin", repo="/r5")
    add_turn(conn, "CH", 1, summary=_suggest(), ended_at=end)
    add_task(conn, "CH-child", caller="erin", repo="/r5", parent="CH", created_at=end + 60)
    add_task(conn, "CH-before", caller="erin", repo="/r5", created_at=end - 60)
    add_task(conn, "CH-bench", caller="erin", repo="/r5", origin="benchmark", created_at=end + 60)
    # NULL caller without turn+1 -> caller_missing + indeterminate
    add_task(conn, "NC", caller=None, repo="/r6")
    add_turn(conn, "NC", 1, summary=_suggest(), ended_at=end)
    add_task(conn, "NC-new", caller=None, repo="/r6", created_at=end + 60)
    # NULL caller WITH turn+1 -> not_adopted, NOT counted in caller_missing
    add_task(conn, "NC2", caller=None, repo="/r7")
    add_turn(conn, "NC2", 1, summary=_suggest(), ended_at=end)
    add_turn(conn, "NC2", 2, ended_at=end + 60)
    # Excluded populations
    add_task(conn, "REV", role="review", caller="alice")
    add_turn(conn, "REV", 1, summary=_suggest(), ended_at=end)
    add_task(conn, "SUB", caller="alice", parent="AD")
    add_turn(conn, "SUB", 1, summary=_suggest(), ended_at=end)
    add_task(conn, "BEN", caller="alice", origin="benchmark")
    add_turn(conn, "BEN", 1, summary=_suggest(), ended_at=end)
    add_task(conn, "CONT", caller="alice")
    add_turn(conn, "CONT", 1, summary=_suggest("continue_same_task"), ended_at=end)

    out = extract_start_new_task_adoptions(conn)
    outcome = {(r["task_id"], r["turn_id"]): r["outcome"] for r in out["rows"]}
    assert outcome == {
        ("NA", 1): "not_adopted",
        ("AD", 1): "adopted",
        ("LATE", 1): "indeterminate",
        ("OR", 1): "indeterminate",
        ("CH", 1): "indeterminate",
        ("NC", 1): "indeterminate",
        ("NC2", 1): "not_adopted",
    }
    flags = {r["task_id"]: r["caller_missing"] for r in out["rows"]}
    assert flags["NC"] is True and flags["NC2"] is False
    c = out["counts"]
    assert c == {"suggested": 7, "adopted": 1, "not_adopted": 2, "indeterminate": 4, "caller_missing": 1}
    assert out["adoption_rate"] == pytest.approx(1 / 3)
    assert SECRET not in json.dumps(out)


def test_start_new_task_no_samples_rate_is_none(conn: sqlite3.Connection) -> None:
    out = extract_start_new_task_adoptions(conn)
    assert out["rows"] == [] and out["adoption_rate"] is None
    assert out["counts"]["suggested"] == 0


def test_start_new_task_only_null_caller_never_enters_denominator(conn: sqlite3.Connection) -> None:
    add_task(conn, "NC", caller=None)
    add_turn(conn, "NC", 1, summary=_suggest())
    out = extract_start_new_task_adoptions(conn)
    assert out["counts"]["caller_missing"] == 1
    assert out["adoption_rate"] is None


def test_labels_tolerate_unmigrated_db_without_origin(tmp_path: Path) -> None:
    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.executescript(
        "CREATE TABLE tasks(task_id TEXT PRIMARY KEY, role TEXT, repo_root TEXT, caller TEXT, parent_task_id TEXT,"
        " created_at REAL);"
        "CREATE TABLE turns(task_id TEXT, turn_id INTEGER, status TEXT, summary_json TEXT, patch_sha256 TEXT,"
        " created_at REAL, ended_at REAL);"
    )
    c.execute("INSERT INTO tasks VALUES ('T','implement','/r','alice',NULL,?)", (T0,))
    c.execute("INSERT INTO turns VALUES ('T',1,'completed',?,NULL,?,?)", (json.dumps(_suggest()), T0, T0 + H))
    c.commit()
    c.row_factory = sqlite3.Row
    assert extract_start_new_task_adoptions(c)["counts"]["suggested"] == 1
    (row,) = extract_empty_patches(c)  # no apply_journals table -> not applied
    assert row["empty_patch"] is True
    assert extract_dual_review_routes(c) == []
    c.close()
