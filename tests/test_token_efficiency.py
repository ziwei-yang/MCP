"""Token-efficiency Part 2: Codex batch steps, MiniMax Flash window, bounded context estimate, prompt rules."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_broker.adapters.codex import CodexAdapter
from agent_broker.adapters.minimax import MiniMaxAdapter
from agent_broker.db import BrokerDBError
from agent_broker.models import ErrorCode
from agent_broker.runner import (
    _DEFAULT_CONTEXT_FRESH_THRESHOLD,
    BrokerService,
    _attach_context_advice,
    _estimate_latest_context_tokens,
)


# ---------------------------------------------------------------------------
# Codex adapter: turn_steps (request batches) + reasoning tokens
# ---------------------------------------------------------------------------


def _jl(*events: dict[str, Any]) -> str:
    return "\n".join(json.dumps(e) for e in events)


def _codex_parse(stdout: str) -> Any:
    return CodexAdapter().parse_turn_output(stdout, "", 0, "gpt-6.2-sol")


def test_codex_parallel_started_is_one_batch_and_reasoning_excluded() -> None:
    usage = {"input_tokens": 120_000, "cached_input_tokens": 90_000, "output_tokens": 5_000,
             "reasoning_output_tokens": 3_200}
    stdout = _jl(
        {"type": "thread.started", "thread_id": "th-1"},
        {"type": "item.started", "item": {"id": "r0", "type": "reasoning"}},
        {"type": "item.completed", "item": {"id": "r0", "type": "reasoning", "text": "think"}},
        # batch 1: two parallel tool calls
        {"type": "item.started", "item": {"id": "c1", "type": "command_execution"}},
        {"type": "item.started", "item": {"id": "c2", "type": "command_execution"}},
        {"type": "item.completed", "item": {"id": "c1", "type": "command_execution"}},
        {"type": "item.completed", "item": {"id": "c2", "type": "command_execution"}},
        {"type": "item.started", "item": {"id": "r1", "type": "reasoning"}},
        {"type": "item.completed", "item": {"id": "r1", "type": "reasoning"}},
        # batch 2: single tool call
        {"type": "item.started", "item": {"id": "c3", "type": "file_change"}},
        {"type": "item.completed", "item": {"id": "c3", "type": "file_change"}},
        # final request: unpaired agent_message completion
        {"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "done"}},
        {"type": "turn.completed", "usage": usage},
    )
    res = _codex_parse(stdout)
    assert res.ok is True
    assert res.context_stats["turn_steps"] == 3
    assert res.context_stats["turn_reasoning_output_tokens"] == 3_200
    assert res.context_stats["turn_input_tokens"] == 120_000
    assert res.context_stats["turn_cached_input_tokens"] == 90_000
    assert res.context_stats["turn_output_tokens"] == 5_000


def test_codex_only_reasoning_yields_no_turn_steps_and_missing_reasoning_usage() -> None:
    stdout = _jl(
        {"type": "item.started", "item": {"type": "reasoning"}},
        {"type": "item.completed", "item": {"type": "reasoning"}},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}},
    )
    res = _codex_parse(stdout)
    assert "turn_steps" not in res.context_stats
    assert "turn_reasoning_output_tokens" not in res.context_stats


def test_codex_new_batch_after_completion_and_single_agent_message() -> None:
    stdout = _jl(
        {"type": "item.started", "item": {"type": "command_execution"}},
        {"type": "item.completed", "item": {"type": "command_execution"}},
        {"type": "item.started", "item": {"type": "command_execution"}},
        {"type": "item.started", "item": {"type": "command_execution"}},
        {"type": "item.completed", "item": {"type": "command_execution"}},
        {"type": "item.completed", "item": {"type": "command_execution"}},
        {"type": "turn.completed", "usage": {"input_tokens": 1}},
    )
    assert _codex_parse(stdout).context_stats["turn_steps"] == 2
    only_msg = _jl(
        {"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}},
        {"type": "turn.completed", "usage": {"input_tokens": 1}},
    )
    assert _codex_parse(only_msg).context_stats["turn_steps"] == 1


# ---------------------------------------------------------------------------
# MiniMax adapter: Flash context window
# ---------------------------------------------------------------------------


def _minimax_stdout(model_id: str) -> str:
    return _jl(
        {"type": "exec.started", "sessionId": "mvs_1"},
        {"type": "item.completed", "item": {"type": "tool_call", "toolCall": {"id": "t1"}}},
        {"type": "item.completed", "item": {"type": "agent_message", "content": "ok"}},
        {
            "type": "exec.completed",
            "sessionId": "mvs_1",
            "result": {
                "sessionId": "mvs_1",
                "status": "succeeded",
                "output": "ok",
                "model": {"providerId": "minimax", "modelId": model_id},
                "usage": {"inputTokens": 1_000, "cacheReadTokens": 9_000, "outputTokens": 50},
            },
        },
    )


def test_minimax_flash_context_window_vs_m4() -> None:
    adapter = MiniMaxAdapter()
    flash = adapter.parse_turn_output(_minimax_stdout("MiniMax-M3-Flash"), "", 0, "MiniMax-M3-Flash")
    m4 = adapter.parse_turn_output(_minimax_stdout("MiniMax-M4"), "", 0, "MiniMax-M4")
    assert flash.context_stats["context_window"] == 1_000_000
    assert m4.context_stats["context_window"] == 400_000
    # tool round-trips present -> no exact latest_context_tokens claimed
    assert "latest_context_tokens" not in flash.context_stats
    assert flash.context_stats["turn_steps"] == 2


# ---------------------------------------------------------------------------
# _estimate_latest_context_tokens / _attach_context_advice
# ---------------------------------------------------------------------------


def test_exact_latest_context_tokens_never_overwritten() -> None:
    sc = {"turn_id": 1, "latest_context_tokens": 50_000, "turn_input_tokens": 900_000,
          "turn_cache_read_tokens": 900_000, "turn_steps": 2}
    _attach_context_advice(sc, driver_id="minimax", prev_session_context={"latest_context_tokens": 170_000})
    assert sc["latest_context_tokens"] == 50_000
    assert "latest_context_tokens_estimated" not in sc
    assert sc["next_step_recommendation"] == "continue_same_task"
    assert sc["recommendation_reason"].startswith("latest_context_tokens=50k < 180k threshold")


def test_glm_chunk_cache_bounded_estimate() -> None:
    base = {"turn_id": 3, "turn_input_tokens": 20_000, "turn_cache_read_tokens": 280_000,
            "turn_cache_write_tokens": 0, "turn_output_tokens": 3_000, "turn_steps": 5}
    # tot_in=300k, avg=60k, delta=23k; prev_ctx=50k -> max(60k, min(73k, max(50k, 120k-50k)))=70k
    sc = dict(base)
    _attach_context_advice(sc, driver_id="glm", prev_session_context={"latest_context_tokens": 50_000})
    assert sc["latest_context_tokens"] == 70_000
    assert sc["latest_context_tokens_estimated"] is True
    assert sc["next_step_recommendation"] == "continue_same_task"
    assert sc["recommendation_reason"].startswith("latest_context_tokens≈70k (estimated) < 180k threshold")
    # no prior baseline -> min(delta, 2*avg) = 23k
    assert _estimate_latest_context_tokens(dict(base), driver_id="glm") == 23_000
    # no steps -> prev + delta
    no_steps = {k: v for k, v in base.items() if k != "turn_steps"}
    assert _estimate_latest_context_tokens(
        no_steps, driver_id="glm", prev_session_context={"latest_context_tokens": 40_000}) == 63_000
    # only cache reads (delta 0) with steps -> avg_ctx
    cached_only = {"turn_id": 2, "turn_cache_read_tokens": 300_000, "turn_steps": 3}
    assert _estimate_latest_context_tokens(cached_only, driver_id="glm") == 100_000


def test_minimax_multistep_estimate_over_threshold_recommends_new_task() -> None:
    sc = {"turn_id": 4, "turn_input_tokens": 30_000, "turn_cache_read_tokens": 770_000,
          "turn_output_tokens": 5_000, "turn_steps": 4, "context_window": 1_000_000}
    # tot=800k, avg=200k, delta=35k, prev=150k -> max(200k, min(185k, 250k)) = 200k
    _attach_context_advice(sc, driver_id="minimax", prev_session_context={"latest_context_tokens": 150_000})
    assert sc["latest_context_tokens"] == 200_000
    assert sc["latest_context_tokens_estimated"] is True
    assert sc["next_step_recommendation"] == "start_new_task"
    assert sc["recommendation_reason"].startswith(
        f"latest_context_tokens≈200k (estimated) >= {_DEFAULT_CONTEXT_FRESH_THRESHOLD // 1000}k threshold")


def test_codex_turn1_estimate_uses_uncached_and_visible_output() -> None:
    sc = {"turn_id": 1, "turn_input_tokens": 100_000, "turn_cached_input_tokens": 80_000,
          "turn_output_tokens": 6_000, "turn_reasoning_output_tokens": 4_000, "turn_steps": 4}
    # tot=100k, uncached=20k, visible=2k -> delta 22k; avg=25k -> min(22k, 50k)
    _attach_context_advice(sc, driver_id="codex", prev_session_context=None)
    assert sc["latest_context_tokens"] == 22_000
    assert sc["latest_context_tokens_estimated"] is True
    assert sc["next_step_recommendation"] == "continue_same_task"


_CODEX_PREV = {"turn_id": 1, "turn_input_tokens": 100_000, "turn_cached_input_tokens": 80_000,
               "turn_output_tokens": 6_000, "turn_reasoning_output_tokens": 4_000,
               "latest_context_tokens": 22_000}


def test_codex_turn2_subtracts_cumulative_prior_totals() -> None:
    sc = {"turn_id": 2, "turn_input_tokens": 250_000, "turn_cached_input_tokens": 200_000,
          "turn_output_tokens": 10_000, "turn_reasoning_output_tokens": 7_000, "turn_steps": 3}
    # tot=150k, cached_delta=120k -> uncached 30k; out_delta 4k - reasoning_delta 3k = 1k; delta=31k
    # avg=50k, prev=22k -> max(50k, min(53k, max(22k, 100k-22k))) = 53k
    _attach_context_advice(sc, driver_id="codex", prev_session_context=dict(_CODEX_PREV))
    assert sc["latest_context_tokens"] == 53_000
    assert sc["latest_context_tokens_estimated"] is True
    # without delta subtraction the cumulative 250k would have been misreported as >= threshold
    assert sc["next_step_recommendation"] == "continue_same_task"


@pytest.mark.parametrize(
    "prev",
    [
        None,
        {},
        {"latest_context_tokens": 22_000},  # baseline turn_input_tokens missing
        {"turn_input_tokens": "garbage"},
        {"turn_input_tokens": 300_000},  # cur_in < prev_in (e.g. compaction / session reset)
    ],
)
def test_codex_turn2_safe_skip_without_trustworthy_baseline(prev: dict[str, Any] | None) -> None:
    sc = {"turn_id": 2, "turn_input_tokens": 250_000, "turn_cached_input_tokens": 200_000,
          "turn_output_tokens": 10_000, "turn_steps": 3}
    assert _estimate_latest_context_tokens(sc, driver_id="codex", prev_session_context=prev) is None
    _attach_context_advice(sc, driver_id="codex", prev_session_context=prev)
    assert "latest_context_tokens" not in sc
    assert "latest_context_tokens_estimated" not in sc
    assert "next_step_recommendation" not in sc


def test_estimate_capped_to_context_window_and_threshold_follows_window() -> None:
    sc = {"turn_id": 5, "turn_input_tokens": 10_000, "turn_cache_read_tokens": 50_000,
          "turn_output_tokens": 20_000, "context_window": 200_000}
    # no steps: prev 190k + delta 30k = 220k -> capped to 200k
    _attach_context_advice(sc, driver_id="glm", prev_session_context={"latest_context_tokens": 190_000})
    assert sc["latest_context_tokens"] == 200_000
    assert sc["next_step_recommendation"] == "start_new_task"
    assert sc["recommendation_reason"].startswith("latest_context_tokens≈200k (estimated) >= 100k threshold")


def test_estimate_returns_none_without_input_usage() -> None:
    assert _estimate_latest_context_tokens({"turn_id": 1}, driver_id="glm") is None
    assert _estimate_latest_context_tokens({"turn_id": 1, "turn_output_tokens": 5}, driver_id="codex") is None
    sc: dict[str, Any] = {"turn_id": 1}
    _attach_context_advice(sc)
    assert sc == {"turn_id": 1}


# ---------------------------------------------------------------------------
# _get_prior_turn_session_context + _build_full_prompt
# ---------------------------------------------------------------------------


class _StubDB:
    def __init__(self, summaries: dict[int, Any] | None = None) -> None:
        self.summaries = summaries or {}

    def get_task_and_turn(self, task_id: str, turn_id: int | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        if turn_id not in self.summaries:
            raise BrokerDBError(ErrorCode.TASK_FAILED, "missing")
        return {"task_id": task_id}, {"turn_id": turn_id, "summary_json": self.summaries[turn_id]}

    def get_plan_review(self, task_id: str, turn_id: int) -> None:
        return None


def _svc(summaries: dict[int, Any] | None = None) -> BrokerService:
    svc = object.__new__(BrokerService)
    svc.db = _StubDB(summaries)  # type: ignore[assignment]
    return svc


def _prompt(svc: BrokerService, tmp_path: Path, role: str, *, origin: str | None = None, turn_id: int = 1) -> str:
    task = {"task_id": "t-abc12345", "role": role, "repo_root": str(tmp_path), "workdir": str(tmp_path)}
    if origin is not None:
        task["origin"] = origin
    return svc._build_full_prompt(task, {"turn_id": turn_id, "prompt": "BRIEF"}, tmp_path, "claude")


def test_get_prior_turn_session_context_variants() -> None:
    ctx = {"turn_id": 1, "latest_context_tokens": 53_000}
    svc = _svc({1: json.dumps({"session_context": ctx}), 2: "not-json{", 3: json.dumps({"session_context": [1]}),
                4: None})
    assert svc._get_prior_turn_session_context("t", 1) is None
    assert svc._get_prior_turn_session_context("t", 0) is None
    assert svc._get_prior_turn_session_context("t", 2) == ctx
    assert svc._get_prior_turn_session_context("t", 3) is None  # malformed JSON
    assert svc._get_prior_turn_session_context("t", 4) is None  # non-dict session_context
    assert svc._get_prior_turn_session_context("t", 5) is None  # empty summary_json
    assert svc._get_prior_turn_session_context("t", 99) is None  # missing turn


@pytest.mark.parametrize("role", ["implement", "test"])
def test_implement_and_test_prompt_has_budget_and_tool_rules(tmp_path: Path, role: str) -> None:
    out = _prompt(_svc(), tmp_path, role)
    assert "### Context & Next-Step Advice" in out
    assert "~60 tool calls" in out
    assert "### Tool Efficiency" in out
    assert "Avoid re-reading files already in your context" in out
    assert "Batch related edits to the same file into 1–2 focused edits" in out
    assert "do NOT rewrite entire files unnecessarily" in out
    assert "`pytest -x`" in out and "throwaway debug scripts" in out
    assert "### Read Efficiency" not in out
    assert out.rstrip().endswith("### Task Brief\nBRIEF")


def test_implement_prompt_reports_prior_turn_context(tmp_path: Path) -> None:
    svc = _svc({1: json.dumps({"session_context": {"latest_context_tokens": 53_000}})})
    out = _prompt(svc, tmp_path, "implement", turn_id=2)
    assert "This is turn #2 of `t-abc12345` (prior turn context: ~53k tokens)." in out
    out_missing = _prompt(_svc(), tmp_path, "implement", turn_id=2)
    assert "This is turn #2 of `t-abc12345`. Work step-by-step" in out_missing


def test_explore_prompt_has_read_efficiency_only_when_not_benchmark(tmp_path: Path) -> None:
    out = _prompt(_svc(), tmp_path, "explore")
    assert "### Read Efficiency" in out
    assert "### Tool Efficiency" not in out
    assert "~60 tool calls" not in out
    bench = _prompt(_svc(), tmp_path, "explore", origin="benchmark")
    assert "### Read Efficiency" not in bench
    assert "### Tool Efficiency" not in bench
    other = _prompt(_svc(), tmp_path, "explore", origin="mcp")
    assert "### Read Efficiency" in other


@pytest.mark.parametrize("role", ["review", "plan_review", "code_review", "planner"])
def test_review_and_planner_prompts_have_no_efficiency_rules(tmp_path: Path, role: str) -> None:
    out = _prompt(_svc(), tmp_path, role)
    assert "### Read Efficiency" not in out
    assert "### Tool Efficiency" not in out
    assert "~60 tool calls" not in out
