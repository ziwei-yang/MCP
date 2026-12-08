"""Tests for implement/test step hygiene prompt injection and objective context advice."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agent_broker.db import BrokerDB
from agent_broker.runner import BrokerService, _attach_context_advice


def _make_stub_service(tmp_path: Path) -> BrokerService:
    svc = object.__new__(BrokerService)
    svc.db = BrokerDB(tmp_path / "state.db")
    return svc


def test_attach_context_advice_1m_window() -> None:
    light: dict[str, Any] = {"turn_id": 1, "latest_context_tokens": 120_000, "context_window": 1_000_000}
    _attach_context_advice(light)
    assert light["next_step_recommendation"] == "continue_same_task"
    assert "120k < 180k" in light["recommendation_reason"]

    heavy: dict[str, Any] = {"turn_id": 2, "latest_context_tokens": 180_000, "context_window": 1_000_000}
    _attach_context_advice(heavy)
    assert heavy["next_step_recommendation"] == "start_new_task"
    assert "180k >= 180k" in heavy["recommendation_reason"]


def test_attach_context_advice_200k_window_and_guards() -> None:
    # 200k window -> 50% threshold = 100k
    s200: dict[str, Any] = {"turn_id": 1, "latest_context_tokens": 105_000, "context_window": 200_000}
    _attach_context_advice(s200)
    assert s200["next_step_recommendation"] == "start_new_task"
    assert "105k >= 100k" in s200["recommendation_reason"]

    # Non-positive context_window falls back to 180k (never threshold 0)
    s_zero_cw: dict[str, Any] = {"turn_id": 1, "latest_context_tokens": 50_000, "context_window": 0}
    _attach_context_advice(s_zero_cw)
    assert s_zero_cw["next_step_recommendation"] == "continue_same_task"
    assert "50k < 180k" in s_zero_cw["recommendation_reason"]

    # Missing latest_context_tokens -> omitted cleanly
    s_missing: dict[str, Any] = {"turn_id": 1}
    _attach_context_advice(s_missing)
    assert "next_step_recommendation" not in s_missing
    assert "recommendation_reason" not in s_missing


def test_build_full_prompt_implement_and_prior_context(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    svc = _make_stub_service(tmp_path)

    svc.db.create_task(
        task_id="t-step1",
        role="implement",
        mode="write",
        repo_root=str(repo),
        workdir=str(repo),
        target_branch="main",
        base_oid="0" * 40,
        prompt="Implement T1",
    )

    task, turn1 = svc.db.get_task_and_turn("t-step1", 1)
    p1 = svc._build_full_prompt(task, turn1, repo, "minimax")
    assert "### Step Hygiene & Handoff (Required Opening Lines)" in p1
    assert "very top" in p1
    assert "continue_same_task" in p1
    assert "start_new_task" in p1
    assert "review_verdict" not in p1
    assert "prior turn context" not in p1

    # Persist turn 1 summary with latest_context_tokens and test turn 2 hint
    with svc.db._connect() as conn:
        conn.execute(
            "UPDATE turns SET status='completed', summary_json=? WHERE task_id='t-step1' AND turn_id=1",
            (json.dumps({"session_context": {"turn_id": 1, "latest_context_tokens": 215_000}}),),
        )
    svc.db.reply_task("t-step1", 1, "Implement T2")
    task2, turn2 = svc.db.get_task_and_turn("t-step1", 2)
    p2 = svc._build_full_prompt(task2, turn2, repo, "minimax")
    assert "prior turn context: ~215k tokens" in p2

    # Malformed prior summary_json must degrade gracefully without raising
    with svc.db._connect() as conn:
        conn.execute(
            "UPDATE turns SET summary_json='not-json' WHERE task_id='t-step1' AND turn_id=1",
        )
    p2_bad = svc._build_full_prompt(task2, turn2, repo, "minimax")
    assert "### Step Hygiene & Handoff (Required Opening Lines)" in p2_bad
    assert "prior turn context" not in p2_bad

    # `test` role also receives step hygiene injection
    svc.db.create_task(
        task_id="t-test1",
        role="test",
        mode="write",
        repo_root=str(repo),
        workdir=str(repo),
        target_branch="main",
        base_oid="0" * 40,
        prompt="Run tests",
    )
    t_test, turn_test = svc.db.get_task_and_turn("t-test1", 1)
    p_test = svc._build_full_prompt(t_test, turn_test, repo, "minimax")
    assert "### Step Hygiene & Handoff (Required Opening Lines)" in p_test


def test_build_full_prompt_explore_and_review_untouched(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    svc = _make_stub_service(tmp_path)

    svc.db.create_task(
        task_id="t-exp",
        role="explore",
        mode="read_only",
        repo_root=str(repo),
        workdir=str(repo),
        target_branch="main",
        base_oid="0" * 40,
        prompt="Explore X",
    )
    t_exp, turn_exp = svc.db.get_task_and_turn("t-exp", 1)
    p_exp = svc._build_full_prompt(t_exp, turn_exp, repo, "agy")
    assert "Step Hygiene & Handoff" not in p_exp
    assert "Review Session Hygiene" not in p_exp

    svc.db.create_task(
        task_id="t-rev",
        role="review",
        mode="read_only",
        repo_root=str(repo),
        workdir=str(repo),
        target_branch="main",
        base_oid="0" * 40,
        prompt="Review X",
    )
    t_rev, turn_rev = svc.db.get_task_and_turn("t-rev", 1)
    p_rev = svc._build_full_prompt(t_rev, turn_rev, repo, "codex")
    assert "Review Session Hygiene" in p_rev
    assert "Step Hygiene & Handoff" not in p_rev
