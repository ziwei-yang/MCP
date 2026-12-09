"""Tests for implement/test step hygiene prompt injection and objective context advice."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agent_broker.adapters.agy import AgyAdapter
from agent_broker.adapters.claude import ClaudeAdapter
from agent_broker.db import BrokerDB
from agent_broker.runner import BrokerService, _attach_context_advice, _read_log_bounded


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


def test_read_log_bounded_preserves_head_init_and_tail_result(tmp_path: Path) -> None:
    log_path = tmp_path / "oversized.log"
    init_line = json.dumps({"type": "system", "subtype": "init", "session_id": "s-big", "model": "MiniMax-M4"})
    filler_line = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "x" * 1000}]}})
    result_line = json.dumps({
        "type": "result",
        "session_id": "s-big",
        "result": "### Context & Next-Step Advice\n1. Done.\n2. start_new_task",
        "usage": {"input_tokens": 500, "cache_read_input_tokens": 250_000, "output_tokens": 1200},
        "modelUsage": {"MiniMax-M4": {"contextWindow": 1_000_000}},
        "num_turns": 80,
    })
    content = "\n".join([init_line] + [filler_line] * 120 + [result_line]) + "\n"
    log_path.write_text(content, encoding="utf-8")
    assert log_path.stat().st_size > 100_000

    bounded = _read_log_bounded(log_path, max_bytes=16_384, head_bytes=4096)
    parsed = ClaudeAdapter().parse_turn_output(bounded, "", 0, "MiniMax-M4")
    assert parsed.ok is True
    assert parsed.session_id == "s-big"
    assert parsed.resolved_model == "MiniMax-M4"
    assert parsed.summary_text.startswith("### Context & Next-Step Advice")
    assert parsed.context_stats["context_window"] == 1_000_000
    assert parsed.context_stats["turn_steps"] == 80


def test_claude_parser_ignores_trailing_zero_usage_chunk() -> None:
    lines = [
        json.dumps({"type": "system", "subtype": "init", "session_id": "s-zero", "model": "MiniMax-M4"}),
        json.dumps({
            "type": "assistant",
            "message": {"usage": {"input_tokens": 400, "cache_read_input_tokens": 210_000, "output_tokens": 100}},
        }),
        json.dumps({
            "type": "assistant",
            "message": {"usage": {"input_tokens": 0, "output_tokens": 0}},
        }),
        json.dumps({
            "type": "result",
            "session_id": "s-zero",
            "result": "Done cleanly.",
            "usage": {"input_tokens": 400, "cache_read_input_tokens": 210_000, "output_tokens": 500},
            "modelUsage": {"MiniMax-M4": {"contextWindow": 1_000_000}},
            "num_turns": 20,
        }),
    ]
    parsed = ClaudeAdapter().parse_turn_output("\n".join(lines), "", 0, "MiniMax-M4")
    assert parsed.ok is True
    assert parsed.context_stats["latest_context_tokens"] == 210_400


def test_agy_parser_prefers_final_agent_response_step() -> None:
    lines = [
        json.dumps({"event": "init", "conversation_id": "c-agy1", "init": {"model": "gemini-4-neon-high"}}),
        json.dumps({
            "event": "step_update",
            "step_update": {"step_index": 10, "step_type": "agent_response", "text_delta": "Waiting for build...\n"},
        }),
        json.dumps({
            "event": "step_update",
            "step_update": {"step_index": 20, "step_type": "agent_response", "text_delta": "Waiting for tests...\n"},
        }),
        json.dumps({
            "event": "step_update",
            "step_update": {"step_index": 30, "step_type": "agent_response", "text_delta": "### Context & Next-Step Advice\n"},
        }),
        json.dumps({
            "event": "step_update",
            "step_update": {
                "step_index": 30,
                "step_type": "agent_response",
                "text_delta": "1. Done.\n2. start_new_task",
                "usage": {"input_tokens": 1000, "cache_read_tokens": 190_000},
            },
        }),
        json.dumps({
            "event": "result",
            "result": {
                "conversation_id": "c-agy1",
                "status": "SUCCESS",
                "response": "Waiting for build...\nWaiting for tests...\n### Context & Next-Step Advice\n1. Done.\n2. start_new_task",
                "usage": {"input_tokens": 5000, "cache_read_tokens": 500_000, "output_tokens": 2000},
            },
        }),
    ]
    parsed = AgyAdapter().parse_turn_output("\n".join(lines), "", 0, "gemini-4-neon-high")
    assert parsed.ok is True
    assert parsed.summary_text.startswith("### Context & Next-Step Advice")
    assert "Waiting for build" not in parsed.summary_text
    assert parsed.context_stats["latest_context_tokens"] == 191_000
