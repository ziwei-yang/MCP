"""T10: terminal summary + self-contained offline HTML dashboard + snapshot + four CLI subcommands (plan §5 / §6 T10)."""

from __future__ import annotations

from datetime import date, datetime, time as dtime, timedelta
import hashlib
import html
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

import pytest

from agent_broker import analytics, cli
from agent_broker import dashboard as dashboard_mod
from agent_broker.analytics import (
    MANUAL_CONFIRM_NOTE,
    METHODOLOGY_DOCS,
    SECTION_TITLES,
    Metric,
    build_report,
    make_section,
    section_to_dict,
)
from agent_broker.benchmark import BENCHMARK_QUESTIONS
from agent_broker.dashboard import render_html, render_terminal, write_snapshot
from agent_broker.db import BrokerDB

FORBIDDEN = re.compile(r"https?://|//cdn", re.IGNORECASE)
WIN = (1_796_083_200.0, 1_798_588_800.0)
EVIL = '<script>alert("x")</script> & https://evil.example/x //cdn.example'


# ---------------------------------------------------------------------------
# synthetic reports (built through the real analytics dataclasses so the schema stays honest)
# ---------------------------------------------------------------------------


def _m(key: str, value: Any, unit: str = "", status: str = "ok", n: int = 25, note: str = "") -> Metric:
    return Metric(key, value, unit, status, n, WIN, note)


def _normal_sections() -> list[dict[str, Any]]:
    """v2 report fixtures: row shapes mirror the real `analytics.compute_q1..q7` output."""
    q1_rows = [
        {"kind": "weekly_capacity", "scope": "claude:acc1:default", "account_id": "acc1", "driver": "claude",
         "bucket": "default", "channel": "all", "peak_offpeak": "all", "period": period,
         "observed_hours": 120.0, "burned_pct": burned, "start_used_7d": 0.0, "end_used_7d": burned,
         "attempts": 40, "boundary_hour_tokens": 0, "is_combined_bucket": False,
         "mainchat_source_present": True, "saturated": False, "comparable": True,
         "zero_activity_unattributed_pct": 0.05, "unattributed_pct": 0.05, "cache_read_share": 0.9,
         "tokens_total": 3.0e7, "trend_verdict": "observing", "note": "",
         "tokens_input": 1.0e6, "tokens_cache_read": 2.7e7, "tokens_cache_write": 0.0,
         "tokens_output": 2.0e6, "tokens_per_1pct_input": 4.0e4, "tokens_per_1pct_cache_read": 1.08e6,
         "tokens_per_1pct_cache_write": 0.0, "tokens_per_1pct_output": 8.0e4,
         "tokens_per_1pct_total": 1.2e6, "weekly_capacity_tokens": cap, "status": "ok"}
        for period, burned, cap in (("cycle:2026-11-26", 25.0, 1.2e9), ("cycle:2026-12-03", 40.0, 1.1e9))
    ]
    q2_rows = [
        {"kind": "dual_pair", "track": "A", "pair_key": "model-a|model-b", "model_a": "model-a",
         "model_b": "model-b", "same_model_pair": False, "n_rounds_total": 40, "n_pairs_token": 38,
         "n_pairs_duration": 38, "n_pairs_verdict": 12, "verdict_missing_pairs": 28, "avg_tokens_a": 1.0e6,
         "avg_tokens_b": 2.0e6, "median_tokens_a": 9.0e5, "median_tokens_b": 1.8e6, "token_ratio_avg": 0.5,
         "token_ratio_median": 0.5, "output_ratio_avg": 1.2, "fail_rate_a": 0.05, "fail_rate_b": 0.02,
         "disagree_rate": 0.25, "verdict_label": "", "weak_evidence": False, "segment": "all",
         "status": "ok", "note": ""},
        {"kind": "same_model_pair", "track": "A", "pair_key": "model-a|model-a", "model_a": "model-a",
         "model_b": "model-a", "same_model_pair": True, "n_rounds_total": 12, "n_pairs_token": 12,
         "n_pairs_duration": 12, "n_pairs_verdict": 0, "verdict_missing_pairs": 12, "avg_tokens_a": 1.1e6,
         "avg_tokens_b": 1.1e6, "median_tokens_a": 1.0e6, "median_tokens_b": 1.0e6, "token_ratio_avg": 1.0,
         "token_ratio_median": 1.0, "output_ratio_avg": 1.0, "fail_rate_a": 0.0, "fail_rate_b": 0.0,
         "disagree_rate": None, "verdict_label": "历史缺失", "weak_evidence": True, "segment": "all",
         "status": "ok", "note": ""},
        {"kind": "track_b", "track": "B", "prompt_sha256": "abc", "question_id": "q1", "model_a": "model-a",
         "model_b": "model-b", "n": 3, "status": "ok", "note": ""},
    ]
    q3_rows = [
        {"kind": "dual_speed", "model_a": "model-a", "model_b": "model-b", "same_model_pair": False,
         "n_pairs_duration": 38, "n_rounds_total": 40, "median_sec_a": 515.0, "median_sec_b": 308.0,
         "avg_sec_a": 635.0, "avg_sec_b": 306.0, "duration_ratio": 1.67, "fail_rate_a": 0.05,
         "fail_rate_b": 0.02, "effective_tasks_per_hour_a": 6.9, "effective_tasks_per_hour_b": 11.6,
         "raw_output_tps_a": 69.0, "raw_output_tps_b": 103.0, "q2_token_ratio_avg": 0.5,
         "peak_duration_ratio": 1.3, "offpeak_duration_ratio": 2.0, "unit": "seconds", "status": "ok",
         "note": ""},
        {"kind": "role_duration", "role": "review", "model_id": "model-a", "peak_offpeak": "all", "n": 30,
         "p50": 120.0, "p90": 300.0, "unit": "seconds", "status": "ok", "peak_offpeak_p50_ratio": 1.2},
        {"kind": "role_duration", "role": "review", "model_id": "model-b", "peak_offpeak": "all", "n": 30,
         "p50": 90.0, "p90": 200.0, "unit": "seconds", "status": "ok", "peak_offpeak_p50_ratio": 1.1},
    ]
    q4_rows = [
        {"kind": "scope_rank", "driver": "codex", "scope": "codex:acc2:default", "account_id": "acc2",
         "window_type": "weekly", "confirmed_total": 2, "early_clear_count": 1, "partial_refill_count": 1,
         "gifted_pct_total": 198.0, "last_event_at": 1_797_000_000.0, "pending_count": 0,
         "plan_change_count": 0, "normal_reset_count": 3, "observed_days": 30.0, "grayed": False,
         "rank": 1, "status": "ok", "note": "当前观测 30.0 天、确认 2 次，持续累积中"},
        {"kind": "scope_rank", "driver": "claude", "scope": "claude:acc1:default", "account_id": "acc1",
         "window_type": "weekly", "confirmed_total": 0, "early_clear_count": 0, "partial_refill_count": 0,
         "gifted_pct_total": 0.0, "last_event_at": None, "pending_count": 0, "plan_change_count": 0,
         "normal_reset_count": 4, "observed_days": 30.0, "grayed": False, "rank": 2, "status": "ok",
         "note": ""},
        {"kind": "no_history", "driver": "agy", "bucket": "argon", "scope": "agy:acc3:argon",
         "account_id": None, "window_type": "unknown", "confirmed_total": 0, "early_clear_count": 0,
         "partial_refill_count": 0, "gifted_pct_total": 0.0, "last_event_at": None, "pending_count": 0,
         "plan_change_count": 0, "normal_reset_count": 0, "observed_days": 0.0, "grayed": False,
         "rank": None, "status": "no_history", "note": "仅快照、缺历史观测"},
    ]
    q5_rows = [
        {"kind": "hold_calibration", "scope": "claude:acc1:default", "account_id": "acc1", "worker_id": "w1",
         "window": "7d", "window_observable": True, "current_hold_pct": 2.0, "note": MANUAL_CONFIRM_NOTE,
         "segments_total": 6, "segments_eligible": 5, "segments_incomplete_start": 1,
         "segments_incomplete_end": 0, "segments_crossed_reset": 0, "segments_unscanned_or_mainchat": 1,
         "sum_delta_pct": 60.0, "sum_n_done": 40, "avg_pct_per_task": 1.5,
         "parallel_avg_pct_per_task": 1.6, "avg_k_max": 2.0, "parallel_expected_pct": 3.2,
         "parallel_current_hold_total": 4.0, "clean_sum_n_done": 40, "clean_avg_pct_per_task": 1.5,
         "recommendation": "raise", "segments": [{"start_ts": 1.0, "end_ts": 2.0}], "status": "ok",
         "window_note": ""},
        {"kind": "hold_calibration", "scope": "codex:acc2:default", "account_id": "acc2", "worker_id": "w2",
         "window": "5h", "window_observable": False, "current_hold_pct": None, "note": MANUAL_CONFIRM_NOTE,
         "segments_total": 0, "segments_eligible": 0, "segments_incomplete_start": 0,
         "segments_incomplete_end": 0, "segments_crossed_reset": 0, "segments_unscanned_or_mainchat": 0,
         "sum_delta_pct": 0.0, "sum_n_done": 0, "avg_pct_per_task": None, "parallel_avg_pct_per_task": None,
         "avg_k_max": None, "parallel_expected_pct": None, "parallel_current_hold_total": None,
         "clean_sum_n_done": 0, "clean_avg_pct_per_task": None, "recommendation": "keep", "segments": [],
         "status": "ok", "window_note": "缺 5h 观测"},
    ]
    q6_rows = [
        {"kind": "same_task_sub_cost", "model_a": "model-a", "model_b": "model-b", "n_pairs_token": 38,
         "n_pairs_duration": 38, "n_rounds_total": 40, "avg_tokens_a": 1.0e6, "avg_tokens_b": 2.0e6,
         "median_sec_a": 515.0, "median_sec_b": 308.0, "fail_rate_a": 0.05, "fail_rate_b": 0.02,
         "status": "ok", "note": "", "scope_a": "claude:acc1:default", "account_a": "acc1",
         "monthly_cost_usd_a": 200.0, "sub_cost_per_1pct_a": 0.46, "q1_tokens_per_1pct_a": 1.2e6,
         "pct_per_task_a": 0.83, "real_sub_cost_usd_a": 0.38, "cost_note_a": "",
         "scope_b": "codex:acc2:default", "account_b": "acc2", "monthly_cost_usd_b": 20.0,
         "sub_cost_per_1pct_b": 0.046, "q1_tokens_per_1pct_b": 2.0e6, "pct_per_task_b": 1.0,
         "real_sub_cost_usd_b": 0.046, "cost_note_b": ""},
        {"kind": "same_task_sub_cost", "model_a": "model-c", "model_b": "model-d", "n_pairs_token": 12,
         "n_pairs_duration": 12, "n_rounds_total": 12, "avg_tokens_a": 5.0e5, "avg_tokens_b": 6.0e5,
         "median_sec_a": 200.0, "median_sec_b": 250.0, "fail_rate_a": 0.0, "fail_rate_b": 0.0,
         "status": "ok", "note": "", "scope_a": "agy:acc3:3p", "account_a": "acc3",
         "monthly_cost_usd_a": 200.0, "sub_cost_per_1pct_a": 0.46, "q1_tokens_per_1pct_a": None,
         "pct_per_task_a": None, "real_sub_cost_usd_a": None,
         "cost_note_a": "agy:3p 周耗仅 4.99% < 10%，暂不折算",
         "scope_b": "claude:acc1:default", "account_b": "acc1", "monthly_cost_usd_b": 200.0,
         "sub_cost_per_1pct_b": 0.46, "q1_tokens_per_1pct_b": 1.2e6, "pct_per_task_b": 0.5,
         "real_sub_cost_usd_b": 0.23, "cost_note_b": ""},
        {"kind": "effective_task_cost", "account_id": "acc1", "role": "implement", "n_effective": 60,
         "active_days": 15, "monthly_cost_usd": 200.0, "prorated_cost_usd": 98.56,
         "cost_per_effective_task": 1.64, "status": "ok", "note": ""},
        {"kind": "effective_task_cost", "account_id": "acc2", "role": "explore", "n_effective": 100,
         "active_days": 20, "monthly_cost_usd": 20.0, "prorated_cost_usd": 13.14,
         "cost_per_effective_task": 0.13, "status": "ok", "note": ""},
        {"kind": "context_snowball", "role": "explore", "n_turn_pairs": 60, "median_growth_tokens": 32837.5,
         "p90_growth_tokens": 81945.2, "median_growth_ratio": 1.24, "status": "ok"},
        {"kind": "quota_scope", "scope": "claude:acc1:default", "driver": "claude", "account_id": "acc1",
         "window_type": "weekly", "latest_used_7d": 80.0, "reset_count": 4, "reset_waste_pct": 20.0,
         "idle_hours_after_saturation": 12.5, "saturated": False, "burn_rate_pct_per_hour": 0.5,
         "eta_to_full_hours": 40.0, "eta_to_full_at": 1_797_000_000.0, "fills_before_reset": 1.0,
         "status": "ok", "note": ""},
    ]
    q7_rows = [
        {"kind": "before_after_tokens", "segment_pair": "config_generation:12 -> config_generation:13",
         "role": "implement", "model_id": "model-a", "effort": "high", "effort_note": "", "n_before": 67,
         "n_after": 40, "median_tok_before": 8.9e6, "median_tok_after": 7.4e6, "avg_tok_before": 1.8e7,
         "avg_tok_after": 1.5e7, "delta_median_pct": -16.6, "delta_avg_pct": -18.0,
         "empty_patch_before": 0.7, "empty_patch_after": 0.6, "verdict": "improved", "status": "ok",
         "note": "", "median_input_before": 3.0e5, "median_input_after": 2.8e5,
         "median_cache_read_before": 8.7e6, "median_cache_read_after": 7.0e6,
         "median_cache_write_before": 0.0, "median_cache_write_after": 0.0,
         "median_output_before": 7.0e4, "median_output_after": 6.0e4},
        {"kind": "before_after_tokens", "segment_pair": "config_generation:12 -> config_generation:13",
         "role": "review", "model_id": "model-b", "effort": None, "effort_note": "早期未记录 effort",
         "n_before": 30, "n_after": 3, "median_tok_before": 1.0e6, "median_tok_after": 1.2e6,
         "avg_tok_before": 1.1e6, "avg_tok_after": 1.2e6, "delta_median_pct": 20.0, "delta_avg_pct": 9.0,
         "empty_patch_before": 0.1, "empty_patch_after": 0.1, "verdict": "insufficient_sample",
         "status": "insufficient_sample", "note": "", "median_input_before": 1.0e5,
         "median_input_after": 1.1e5, "median_cache_read_before": 8.0e5, "median_cache_read_after": 9.0e5,
         "median_cache_write_before": 0.0, "median_cache_write_after": 0.0,
         "median_output_before": 1.0e4, "median_output_after": 1.1e4},
        {"kind": "adoption", "suggested": 30, "adopted": 18, "not_adopted": 4, "indeterminate": 8,
         "caller_missing": 0, "adoption_rate": 0.82, "status": "ok"},
    ]
    secs = [
        make_section(1, SECTION_TITLES[1],
                     [_m("weekly_capacity_rows", 2, "rows"),
                      _m("zero_activity_unattributed_pct", 0.05, "ratio"),
                      _m("weekly_capacity_tokens_median", 1.15e9, "tokens"),
                      _m("cache_read_share_median", 0.9, "ratio")], q1_rows, METHODOLOGY_DOCS[1]),
        make_section(2, SECTION_TITLES[2],
                     [_m("dual_pair_max_token_pairs", 38, "pairs"),
                      _m("dual_rounds_total", 52, "rounds")], q2_rows, METHODOLOGY_DOCS[2]),
        make_section(3, SECTION_TITLES[3],
                     [_m("role_duration_attempts", 60, "attempts"),
                      _m("dual_speed_pairs", 38, "pairs")], q3_rows, METHODOLOGY_DOCS[3]),
        make_section(4, SECTION_TITLES[4],
                     [_m("confirmed_early_resets", 2, "events"),
                      _m("no_history_scopes", 1, "scopes")], q4_rows, METHODOLOGY_DOCS[4]),
        make_section(5, SECTION_TITLES[5],
                     [_m("scopes", 2, "scopes"), _m("eligible_segments", 5, "segments"),
                      _m("manual_confirmation", None, "", "ok", 0, MANUAL_CONFIRM_NOTE)],
                     q5_rows, METHODOLOGY_DOCS[5]),
        make_section(6, SECTION_TITLES[6],
                     [_m("same_task_cost_rows", 2, "rows"),
                      _m("effective_task_cost_rows", 2, "rows"),
                      _m("empty_patch_rate", 0.3, "ratio")], q6_rows, METHODOLOGY_DOCS[6]),
        make_section(7, SECTION_TITLES[7],
                     [_m("adoption_rate", 0.82, "ratio"),
                      _m("segment_pairs", 1, "pairs")], q7_rows, METHODOLOGY_DOCS[7]),
    ]
    return [section_to_dict(s) for s in secs]


def _report(sections: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    rep = {
        "generated_at": 1_797_042_707.0,
        "db_path": "/tmp/state.db",
        "window": {"label": "30d", "since": WIN[0], "until": WIN[1]},
        "status_order": list(analytics.STATUS_ORDER),
        "thresholds": {"min_sample_n": 20},
        "peak_window": {"active_hours": "09:00-23:00", "tz": "Asia/Hong_Kong", "source": "default"},
        "subscriptions_loaded": True,
        "warnings": [],
        "sections": sections,
    }
    rep.update(extra)
    return rep


def normal_report() -> dict[str, Any]:
    return _report(_normal_sections())


def partial_report() -> dict[str, Any]:
    secs = _normal_sections()
    q2 = section_to_dict(make_section(2, SECTION_TITLES[2], [
        _m("dual_pair_max_token_pairs", 3, "pairs", "insufficient_sample", 3, "min_pair_n=10")], [
        {"kind": "dual_pair", "track": "A", "pair_key": "a|b", "model_a": "a", "model_b": "b",
         "n_pairs_token": 3, "token_ratio_avg": 0.9, "status": "insufficient_sample"}],
        METHODOLOGY_DOCS[2]))
    q3 = section_to_dict(make_section(3, SECTION_TITLES[3], [
        _m("tokens_per_second_stream", None, "tokens_per_second", "field_missing", 0,
           "per-message stream timing not collected")], [], METHODOLOGY_DOCS[3]))
    q6 = section_to_dict(make_section(6, SECTION_TITLES[6], [
        _m("unattributed_pct", 0.4, "ratio", "high_unattributed", 5, "external usage")],
        secs[5]["rows"], METHODOLOGY_DOCS[6]))
    secs[1], secs[2], secs[5] = q2, q3, q6
    return _report(secs, warnings=["subscriptions_missing"])


def evil_report() -> dict[str, Any]:
    secs = _normal_sections()
    secs[0]["title"] = EVIL
    secs[0]["rows"][0]["scope"] = EVIL
    secs[4]["rows"][0]["scope"] = EVIL
    secs[1]["metrics"][0]["note"] = EVIL
    secs[1]["status"] = "insufficient_sample"
    secs[0]["methodology"] = {"how": EVIL, "formulas": [EVIL], "explain": EVIL, "caveats": [EVIL]}
    return _report(secs, db_path=EVIL, warnings=[EVIL])


def weird_values_report() -> dict[str, Any]:
    secs = _normal_sections()
    secs[0]["rows"][0]["weekly_capacity_tokens"] = float("nan")
    secs[0]["rows"][1]["weekly_capacity_tokens"] = float("inf")
    secs[4]["rows"][0]["avg_pct_per_task"] = None
    secs[5]["rows"][0]["real_sub_cost_usd_a"] = None
    secs[6]["rows"] = [{"kind": "adoption", "nested": {"a": [1, 2]}, "flag": True}]
    return _report(secs)


def empty_db_report(tmp_path: Path) -> dict[str, Any]:
    p = tmp_path / "empty" / "state.db"
    p.parent.mkdir()
    BrokerDB(p)
    return build_report(p, window="30d", tier_schedule_path=tmp_path / "none.yaml")


def missing_db_report(tmp_path: Path) -> dict[str, Any]:
    return build_report(tmp_path / "nope.db", window="7d", tier_schedule_path=tmp_path / "none.yaml")


def _blocks(text: str) -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    cur: int | None = None
    for line in text.splitlines():
        m = re.match(r"^Q(\d) ", line)
        if m:
            cur = int(m.group(1))
            out[cur] = [line]
        elif cur is not None and line.strip():
            if line.startswith("  "):
                out[cur].append(line)
            else:
                cur = None
    return out


# ---------------------------------------------------------------------------
# terminal
# ---------------------------------------------------------------------------


def test_terminal_has_all_seven_questions_with_3_to_8_lines_each() -> None:
    text = render_terminal(normal_report())
    blocks = _blocks(text)
    assert sorted(blocks) == [1, 2, 3, 4, 5, 6, 7]
    for q, lines in blocks.items():
        assert SECTION_TITLES[q] in lines[0]
        assert 3 <= len(lines) <= 8, (q, lines)
    assert "置灰" not in text


def test_terminal_marks_non_ok_sections_gray_with_reason_and_no_conclusion() -> None:
    blocks = _blocks(render_terminal(partial_report()))
    for q, status, reason in ((2, "insufficient_sample", "min_pair_n=10"),
                              (3, "field_missing", "per-message stream timing not collected"),
                              (6, "high_unattributed", "external usage")):
        body = "\n".join(blocks[q])
        assert status in blocks[q][0]
        assert "置灰" in body and reason in body and "不下结论" in body
    assert "置灰" not in "\n".join(blocks[1])


def test_terminal_q5_always_ends_with_manual_confirmation() -> None:
    for rep in (normal_report(), partial_report()):
        for explain in (False, True):
            q5 = _blocks(render_terminal(rep, explain=explain))[5]
            assert "建议需人工确认" in q5[-1]


def test_terminal_q5_shows_measured_pct_against_current_hold() -> None:
    q5 = "\n".join(_blocks(render_terminal(normal_report()))[5])
    assert "7d" in q5
    assert "实测" in q5 and "预扣" in q5 and "raise" in q5


def test_terminal_summary_shows_human_conclusions() -> None:
    blocks = _blocks(render_terminal(normal_report()))
    q1 = "\n".join(blocks[1])
    assert "满周" in q1 and "亿" in q1 and "已用" in q1
    q2 = "\n".join(blocks[2])
    assert re.search(r"省 \d+(\.\d+)?% Token", q2), q2
    q3 = "\n".join(blocks[3])
    assert re.search(r"快 \d+\.\d+ 倍", q3), q3
    assert "任务/小时" in q3
    q4 = "\n".join(blocks[4])
    assert "提前免费重置" in q4 and "次" in q4
    q6 = "\n".join(blocks[6])
    assert "更省钱" in q6 and "真实月费" in q6
    q7 = "\n".join(blocks[7])
    assert "中位 Token" in q7 and "start_new_task" in q7


def test_render_terminal_explain_prints_methodology_per_question() -> None:
    rep = normal_report()
    plain = render_terminal(rep)
    assert "评估方式" not in plain and "计算公式" not in plain and "注意事项" not in plain
    text = render_terminal(rep, explain=True)
    for q in range(1, 8):
        m = re.search(rf"^Q{q} .*?(?=^Q\d |\Z)", text, re.S | re.M)
        assert m, q
        body = m.group(0)
        for label in ("评估方式", "计算公式", "怎么看", "注意事项"):
            assert label in body, (q, label)
        assert METHODOLOGY_DOCS[q]["formulas"][0] in body, q
        assert METHODOLOGY_DOCS[q]["caveats"][0] in body, q
    assert "建议需人工确认" in _blocks(text)[5][-1]


def test_terminal_missing_and_empty_db(tmp_path: Path) -> None:
    for rep in (missing_db_report(tmp_path), empty_db_report(tmp_path)):
        text = render_terminal(rep)
        blocks = _blocks(text)
        assert sorted(blocks) == [1, 2, 3, 4, 5, 6, 7]
        assert all(3 <= len(b) <= 8 for b in blocks.values())
        assert "建议需人工确认" in blocks[5][-1]
    blocks = _blocks(render_terminal(missing_db_report(tmp_path)))
    assert all("置灰" in "\n".join(b) and "field_missing" in b[0] for b in blocks.values())


def test_terminal_tolerates_weird_values() -> None:
    text = render_terminal(weird_values_report())
    assert sorted(_blocks(text)) == [1, 2, 3, 4, 5, 6, 7]


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["normal", "partial", "empty_db", "missing_db", "evil", "weird"])
def test_html_is_offline_self_contained(kind: str, tmp_path: Path) -> None:
    rep = {
        "normal": normal_report, "partial": partial_report, "evil": evil_report, "weird": weird_values_report,
        "empty_db": lambda: empty_db_report(tmp_path), "missing_db": lambda: missing_db_report(tmp_path),
    }[kind]()
    page = render_html(rep)
    assert page.lstrip().lower().startswith("<!doctype html>")
    assert not FORBIDDEN.search(page), FORBIDDEN.search(page)
    assert "xmlns" not in page
    assert not re.search(r"<(?:link|img|iframe)\b|\bsrc\s*=|@import|url\(", page, re.IGNORECASE)
    assert "<style>" in page and "<script>" in page and "<svg" in page
    assert page.count('<section class="q') == 7
    for q in range(1, 8):
        assert f'id="q{q}"' in page
    assert "data-sort" in page and "filter" in page and "data-show" in page
    assert page.count('<details class="raw-appendix"') == 1
    for q in range(1, 8):
        body = _section_body(page, q)
        assert body.count("<svg") == 1, (kind, q)
        assert 'class="takeaways"' in body and 'class="method-box"' in body, (kind, q)
        assert "<table" not in body, (kind, q)
    assert "<table" in _appendix_body(page)


def test_html_escapes_dynamic_text() -> None:
    page = render_html(evil_report())
    assert '<script>alert("x")</script>' not in page
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in page
    assert page.count("<script>") == 1
    assert not FORBIDDEN.search(page)


def test_html_gray_sections_have_reason_labels() -> None:
    page = render_html(partial_report())
    for q, status, reason in ((2, "insufficient_sample", "min_pair_n=10"),
                              (3, "field_missing", "per-message stream timing not collected"),
                              (6, "high_unattributed", "external usage")):
        m = re.search(rf'<section class="q grayed" id="q{q}" data-status="{status}">(.*?)</section>', page, re.S)
        assert m, q
        assert "gray-reason" in m.group(1) and reason in m.group(1)
    assert re.search(r'<section class="q" id="q1" data-status="ok">', page)
    assert MANUAL_CONFIRM_NOTE in page


def _section_body(page: str, q: int) -> str:
    m = re.search(rf'id="q{q}"(.*?)</section>', page, re.S)
    assert m, q
    return m.group(1)


def _appendix_body(page: str) -> str:
    m = re.search(r'<details class="raw-appendix" id="raw-appendix">(.*?)</details>', page, re.S)
    assert m, "raw appendix missing"
    return m.group(1)


def test_html_every_question_is_takeaways_plus_one_chart_plus_method() -> None:
    page = render_html(normal_report())
    for q in range(1, 8):
        body = _section_body(page, q)
        assert 'class="takeaways"' in body, q
        assert 'class="chart-single"' in body, q
        assert body.count("<svg") == 1, (q, body.count("<svg"))
        assert '<div class="method-box">' in body, q
        assert "<table" not in body and 'class="data"' not in body, q
        assert not FORBIDDEN.search(body), q


def test_html_takeaways_say_who_wins_in_plain_words() -> None:
    page = render_html(normal_report())
    q2 = _section_body(page, 2)
    assert re.search(r"省 \d+(\.\d+)?% Token", q2), q2
    assert "model-a" in q2 and "model-b" in q2
    q3 = _section_body(page, 3)
    assert re.search(r"快 \d+\.\d+ 倍", q3), q3
    assert "任务/小时" in q3
    q6 = _section_body(page, 6)
    assert "更省钱" in q6 and re.search(r"便宜 \d+%", q6), q6
    q1 = _section_body(page, 1)
    assert "满周" in q1 and "亿" in q1
    q4 = _section_body(page, 4)
    assert "提前免费重置" in q4
    q5 = _section_body(page, 5)
    assert "实测" in q5 and "预扣" in q5
    q7 = _section_body(page, 7)
    assert "中位 Token" in q7


def test_html_single_chart_uses_real_row_labels() -> None:
    page = render_html(normal_report())
    expectations = {
        1: ("Claude",),
        2: ("model-a", "model-b"),
        3: ("model-a", "model-b"),
        4: ("Codex",),
        5: ("7d",),
        6: ("model-a", "model-b"),
        7: ("implement",),
    }
    for q, labels in expectations.items():
        body = _section_body(page, q)
        assert body.count("<svg") == 1, q
        for label in labels:
            assert label in body, (q, label)


def test_html_raw_tables_live_in_collapsed_appendix() -> None:
    page = render_html(normal_report())
    assert page.count('<details class="raw-appendix"') == 1
    tag = re.search(r'<details class="raw-appendix"[^>]*>', page)
    assert tag and "open" not in tag.group(0), tag
    assert "原始指标与完整明细表" in page
    apx = _appendix_body(page)
    assert "<table" in apx and 'class="data"' in apx and 'data-sort' in apx and 'data-filter' in apx
    for q in range(1, 8):
        assert f'id="q{q}-metrics"' in apx, q
        assert f'id="q{q}-rows-0"' in apx, q
    assert page.index('<details class="raw-appendix"') > page.index('id="q7"')
    assert "<table" not in _section_body(page, 7)


def test_html_appendix_holds_every_raw_table() -> None:
    page = render_html(normal_report())
    apx = _appendix_body(page)
    assert page.count("<table") == apx.count("<table")
    assert page.count('data-v="') == apx.count('data-v="')


def test_html_renders_method_box_for_all_seven_questions() -> None:
    page = render_html(normal_report())
    esc = dashboard_mod._esc
    assert page.count('<div class="method-box">') == 7
    for q in range(1, 8):
        body = _section_body(page, q)
        assert '<div class="method-box">' in body
        assert "评估方式与计算公式" in body
        for label in ("怎么评估", "计算公式", "怎么看", "注意事项"):
            assert label in body, (q, label)
        doc = METHODOLOGY_DOCS[q]
        assert esc(doc["how"]) in body, q
        assert '<code class="formula">' + esc(doc["formulas"][0]) + "</code>" in body, q
        assert esc(doc["explain"]) in body, q
        assert esc(doc["caveats"][0]) in body, q
        assert "<details" not in body and "display:none" not in body  # expanded by default


def test_html_method_box_escapes_methodology_text() -> None:
    page = render_html(evil_report())
    assert page.count('<div class="method-box">') == 7
    assert '<script>alert("x")</script>' not in page
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in page
    assert not FORBIDDEN.search(page)


def _legacy_report() -> dict[str, Any]:
    """Old snapshot JSON: sections carry no ``methodology`` key at all."""
    secs = _normal_sections()
    for s in secs:
        s.pop("methodology", None)
    return _report(secs)


def test_html_method_box_survives_legacy_json_without_methodology() -> None:
    page = render_html(_legacy_report())
    assert page.count('<div class="method-box">') == 7
    assert page.count("本报告未附带评估方式说明") == 7
    assert not FORBIDDEN.search(page)
    text = render_terminal(_legacy_report(), explain=True)
    assert text.count("评估方式") >= 7


def test_html_q7_verdict_colored_only_when_both_sides_have_10_samples() -> None:
    apx = _appendix_body(render_html(normal_report()))
    assert 'class="cell-good"' in apx  # n_before=67 / n_after=40 -> improved
    assert 'class="cell-bad"' not in apx  # the insufficient_sample row must not be painted red
    assert 'class="cell-muted"' in apx


def test_html_empty_charts_show_placeholder(tmp_path: Path) -> None:
    page = render_html(empty_db_report(tmp_path))
    assert "chart-empty" in page and "暂无数据" in page
    assert not FORBIDDEN.search(page)
    for q in range(1, 8):
        body = _section_body(page, q)
        assert body.count("<svg") == 1, q
        assert 'class="takeaways"' in body and "<table" not in body, q


def test_html_missing_db_still_has_one_chart_and_takeaways_per_question(tmp_path: Path) -> None:
    page = render_html(missing_db_report(tmp_path))
    for q in range(1, 8):
        body = _section_body(page, q)
        assert body.count("<svg") == 1, q
        assert 'class="takeaways"' in body and "不下结论" in body, q
        assert "<table" not in body, q
    assert page.count('<details class="raw-appendix"') == 1


def test_html_weird_values_do_not_break_svg() -> None:
    page = render_html(weird_values_report())
    assert "nan" not in re.sub(r"<[^>]*>", "", "".join(re.findall(r"<svg.*?</svg>", page, re.S))).lower()
    for pts in re.findall(r'points="([^"]*)"', page):
        assert "nan" not in pts.lower() and "inf" not in pts.lower()


# ---------------------------------------------------------------------------
# snapshot
# ---------------------------------------------------------------------------


def test_write_snapshot_writes_dated_html_and_json(tmp_path: Path) -> None:
    out = tmp_path / "reports" / "nested"
    rep = normal_report()
    html_path, json_path = write_snapshot(rep, out, today=date(2026, 12, 12))
    assert html_path == out / "dashboard-2026-12-12.html"
    assert json_path == out / "dashboard-2026-12-12.json"
    page = html_path.read_text(encoding="utf-8")
    assert not FORBIDDEN.search(page) and "<svg" in page
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert [s["question"] for s in data["sections"]] == [1, 2, 3, 4, 5, 6, 7]
    # re-running the same day overwrites in place; no temp leftovers
    write_snapshot(rep, out, today=date(2026, 12, 12))
    assert sorted(p.name for p in out.iterdir()) == ["dashboard-2026-12-12.html", "dashboard-2026-12-12.json"]


def test_write_snapshot_json_tolerates_non_finite(tmp_path: Path) -> None:
    _, json_path = write_snapshot(weird_values_report(), tmp_path, today=date(2026, 1, 2))
    assert json_path.name == "dashboard-2026-01-02.json"
    json.loads(json_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class _Boom:
    def __init__(self, *a: Any, **k: Any) -> None:
        raise AssertionError("BrokerService must not be constructed")


@pytest.fixture()
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    monkeypatch.setenv("AGENT_BROKER_STATE_DIR", str(state))
    monkeypatch.setenv("AGENT_BROKER_CONFIG", str(tmp_path / "cfg" / "config.yaml"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr("agent_broker.subscriptions.DEFAULT_SUBSCRIPTIONS_PATH", tmp_path / "subs.yaml")
    monkeypatch.setattr(analytics, "DEFAULT_TIER_SCHEDULE_PATH", tmp_path / "tier_schedule.yaml")
    return state


def _no_service(monkeypatch: pytest.MonkeyPatch, *, no_migration: bool = True) -> None:
    monkeypatch.setattr(cli, "BrokerService", _Boom)
    if no_migration:
        def _no_db(*a: Any, **k: Any) -> None:
            raise AssertionError("BrokerDB (migration) must not be opened by a read-only command")
        monkeypatch.setattr("agent_broker.db.BrokerDB.__init__", _no_db)


def _legacy_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE tasks (task_id TEXT PRIMARY KEY, role TEXT, created_at REAL);
        CREATE TABLE turns (task_id TEXT, turn_id INTEGER, status TEXT, created_at REAL, ended_at REAL);
        CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, task_id TEXT, turn_id INTEGER, status TEXT,
                               worker_id TEXT, model_id TEXT, started_at REAL, ended_at REAL);
        CREATE TABLE quota_history (observed_at REAL, quota_scope_id TEXT, used_7d REAL, resets_7d REAL);
        INSERT INTO tasks VALUES ('t1', 'review', 1796169600.0);
        INSERT INTO turns VALUES ('t1', 1, 'completed', 1796169600.0, 1796169660.0);
        INSERT INTO attempts VALUES ('a1', 't1', 1, 'completed', 'w1', 'model-a', 1796169600.0, 1796169660.0);
        """
    )
    conn.commit()
    conn.close()


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_cli_dashboard_returns_before_broker_service(cli_env: Path, monkeypatch, capsys) -> None:
    _no_service(monkeypatch)
    assert cli.main(["dashboard"]) == 0
    out = capsys.readouterr().out
    for q in range(1, 8):
        assert re.search(rf"^Q{q} ", out, re.M)
    assert "建议需人工确认" in out
    assert not (cli_env / "state.db").exists()  # never creates/migrates a DB


def test_cli_dashboard_legacy_db_untouched(cli_env: Path, monkeypatch, capsys) -> None:
    _no_service(monkeypatch)
    db = cli_env / "state.db"
    _legacy_db(db)
    before = _sha(db)
    files_before = sorted(p.name for p in cli_env.iterdir())
    assert cli.main(["dashboard", "--window", "all", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert [s["question"] for s in rep["sections"]] == [1, 2, 3, 4, 5, 6, 7]
    assert rep["window"]["label"] == "all"
    assert _sha(db) == before
    assert sorted(p.name for p in cli_env.iterdir()) == files_before


def test_cli_dashboard_json_window_and_date_range(cli_env: Path, monkeypatch, capsys) -> None:
    _no_service(monkeypatch)
    assert cli.main(["dashboard", "--window", "7d", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["window"]["label"] == "7d"
    assert rep["window"]["until"] - rep["window"]["since"] == pytest.approx(7 * 86400.0)

    assert cli.main(["dashboard", "--from", "2026-12-01", "--to", "2026-12-07", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    since = datetime.combine(date(2026, 12, 1), dtime.min).timestamp()
    until = datetime.combine(date(2026, 12, 7) + timedelta(days=1), dtime.min).timestamp()
    assert rep["window"]["label"] == "custom"
    assert rep["window"]["since"] == pytest.approx(since)
    assert rep["window"]["until"] == pytest.approx(until)


def test_cli_dashboard_rejects_bad_dates(cli_env: Path, monkeypatch, capsys) -> None:
    _no_service(monkeypatch)
    assert cli.main(["dashboard", "--from", "2026-13-01"]) == 2
    assert cli.main(["dashboard", "--from", "2026-12-09", "--to", "2026-12-01"]) == 2


def test_cli_dashboard_snapshot_out(cli_env: Path, tmp_path: Path, monkeypatch, capsys) -> None:
    _no_service(monkeypatch)
    out_dir = tmp_path / "reports"
    assert cli.main(["dashboard", "--snapshot", "--out", str(out_dir)]) == 0
    out = capsys.readouterr().out
    htmls = list(out_dir.glob("dashboard-*.html"))
    jsons = list(out_dir.glob("dashboard-*.json"))
    assert len(htmls) == 1 and len(jsons) == 1
    assert re.fullmatch(r"dashboard-\d{4}-\d{2}-\d{2}\.html", htmls[0].name)
    assert htmls[0].stem == jsons[0].stem
    assert str(htmls[0]) in out and str(jsons[0]) in out
    assert not FORBIDDEN.search(htmls[0].read_text(encoding="utf-8"))
    json.loads(jsons[0].read_text(encoding="utf-8"))

    # --json + --snapshot keeps stdout pure JSON; paths go to stderr
    out_dir2 = tmp_path / "reports2"
    assert cli.main(["dashboard", "--json", "--snapshot", "--out", str(out_dir2)]) == 0
    cap = capsys.readouterr()
    json.loads(cap.out)
    assert str(out_dir2) in cap.err
    assert len(list(out_dir2.glob("dashboard-*.json"))) == 1


def test_cli_dashboard_tolerates_broken_config(cli_env: Path, tmp_path: Path, monkeypatch, capsys) -> None:
    _no_service(monkeypatch)
    cfg = tmp_path / "cfg" / "config.yaml"
    cfg.parent.mkdir()
    cfg.write_text("this: [is: not valid yaml", encoding="utf-8")
    assert cli.main(["dashboard", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert len(rep["sections"]) == 7


def _seed_attempt(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, created_at, updated_at) "
        "VALUES ('t-0000000001','review','read_only','/r','/r','main','abc',1.0,1.0)"
    )
    conn.execute(
        "INSERT INTO turns(task_id, turn_id, prompt, status, created_at, ended_at) "
        "VALUES ('t-0000000001',1,'p','completed',1.0,2.0)"
    )
    conn.execute(
        "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, quota_scope_id, "
        "model_id, pool_name, tier_name, config_generation, runner_pid, runner_start_time, lease_expires_at, "
        "started_at, ended_at, output_tokens) "
        "VALUES ('a1','t-0000000001',1,'completed','w1','acc1','claude','claude:h1:default','m','p','t',1,1,'x',"
        "1.0,1.0,2.0,500)"
    )
    conn.commit()
    conn.close()


def test_cli_usage_backfill(cli_env: Path, monkeypatch, capsys) -> None:
    _no_service(monkeypatch, no_migration=False)
    BrokerDB(cli_env / "state.db")
    _seed_attempt(cli_env / "state.db")
    assert cli.main(["usage-backfill", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["recorded"] == 1
    assert set(res) >= {"recorded", "backfilled", "unknown", "log_missing"}
    assert cli.main(["usage-backfill"]) == 0  # idempotent; human summary
    out = capsys.readouterr().out
    assert "usage-backfill" in out and "recorded=0" in out


def test_cli_mainchat_scan(cli_env: Path, monkeypatch, capsys) -> None:
    _no_service(monkeypatch, no_migration=False)
    assert cli.main(["mainchat-scan", "--sources", "mcode,claude", "--max-files", "5", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert set(res["sources"]) == {"mcode", "claude"}
    assert all(s["status"] == "missing" for s in res["sources"].values())
    assert (cli_env / "state.db").exists()
    assert cli.main(["mainchat-scan"]) == 0
    out = capsys.readouterr().out
    for src in ("mcode", "claude", "codex", "agy"):
        assert src in out
    assert cli.main(["mainchat-scan", "--sources", "mcode,bogus"]) == 2
    assert cli.main(["mainchat-scan", "--max-files", "0"]) == 2


def test_cli_benchmark_list(cli_env: Path, monkeypatch, capsys) -> None:
    _no_service(monkeypatch)
    assert cli.main(["benchmark", "list", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert [q["question_id"] for q in res] == [q.question_id for q in BENCHMARK_QUESTIONS]
    assert all(q["checks"] for q in res)
    assert cli.main(["benchmark", "list"]) == 0
    out = capsys.readouterr().out
    for q in BENCHMARK_QUESTIONS:
        assert q.question_id in out


def test_cli_benchmark_run_uses_broker_service(cli_env: Path, monkeypatch, capsys) -> None:
    calls: dict[str, Any] = {}

    class FakeSvc:
        def __init__(self, *a: Any, **k: Any) -> None:
            calls["svc"] = True

    def fake_run(svc: Any, *, only: str | None = None, question: str | None = None, **kw: Any) -> list[dict[str, Any]]:
        calls.update(only=only, question=question)
        if only == "nope":
            raise ValueError("unknown worker 'nope'")
        return [{"worker_id": only, "question_id": question, "status": "passed"}]

    monkeypatch.setattr(cli, "BrokerService", FakeSvc)
    monkeypatch.setattr("agent_broker.benchmark.run_benchmark", fake_run)
    assert cli.main(["benchmark", "run", "--only", "w1", "--question", "inventory_totals", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res == [{"worker_id": "w1", "question_id": "inventory_totals", "status": "passed"}]
    assert calls == {"svc": True, "only": "w1", "question": "inventory_totals"}
    assert cli.main(["benchmark", "run", "--only", "w1"]) == 0
    assert "passed" in capsys.readouterr().out
    assert cli.main(["benchmark", "run", "--only", "nope"]) == 2


def test_cli_dashboard_explain_flag(cli_env: Path, monkeypatch, capsys) -> None:
    _no_service(monkeypatch)
    assert cli.main(["dashboard", "--explain"]) == 0
    out = capsys.readouterr().out
    for q in range(1, 8):
        assert re.search(rf"^Q{q} ", out, re.M)
    assert "评估方式" in out and "计算公式" in out and "怎么看" in out and "注意事项" in out
    assert "建议需人工确认" in out
    assert not (cli_env / "state.db").exists()  # still read-only: never creates/migrates a DB


def test_dashboard_plan_gates_window_filtering_and_html_invariants(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    BrokerDB(db_path)
    now = 1_797_000_000.0
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, created_at, updated_at) "
            "VALUES ('t-pr-in','plan_review','read_only','/r','/r','main','a',?,?)",
            (now - 100.0, now - 100.0),
        )
        conn.execute(
            "INSERT INTO turns(task_id, turn_id, prompt, status, created_at, ended_at) "
            "VALUES ('t-pr-in',1,'p','completed',?,?)",
            (now - 100.0, now - 90.0),
        )
        conn.execute(
            "INSERT INTO plan_reviews("
            "review_task_id, review_turn_id, plan_repo_root, plan_rel_path, plan_part, "
            "submitted_path, submitted_body_sha256, submitted_has_marker, completed_body_sha256, "
            "completed_has_marker, review_mode, single_lane_reason, status, converged, reason, "
            "lanes_json, created_at, completed_at"
            ") VALUES ('t-pr-in',1,'/r','wip/a/plan.md',2,'/r/wip/a/plan.md','sha1',1,'sha1',1,"
            "'single','pool_degraded','converged',1,'converged','[]',?,?)",
            (now - 100.0, now - 90.0),
        )
        # Out-of-window plan review (must be excluded by since/until)
        conn.execute(
            "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, created_at, updated_at) "
            "VALUES ('t-pr-old','plan_review','read_only','/r','/r','main','a',?,?)",
            (now - 90 * 86400.0, now - 90 * 86400.0),
        )
        conn.execute(
            "INSERT INTO turns(task_id, turn_id, prompt, status, created_at, ended_at) "
            "VALUES ('t-pr-old',1,'p','completed',?,?)",
            (now - 90 * 86400.0, now - 90 * 86400.0),
        )
        conn.execute(
            "INSERT INTO plan_reviews("
            "review_task_id, review_turn_id, plan_repo_root, plan_rel_path, plan_part, "
            "submitted_path, submitted_body_sha256, submitted_has_marker, completed_body_sha256, "
            "completed_has_marker, review_mode, single_lane_reason, status, converged, reason, "
            "lanes_json, created_at, completed_at"
            ") VALUES ('t-pr-old',1,'/r','wip/old/plan.md',2,'/r/wip/old/plan.md','sha0',1,'sha0',1,"
            "'single','explicit_worker','converged',1,'converged','[]',?,?)",
            (now - 90 * 86400.0, now - 90 * 86400.0),
        )
        conn.commit()
    finally:
        conn.close()

    rep = build_report(
        db_path,
        since=now - 3600.0,
        until=now + 60.0,
        tier_schedule_path=tmp_path / "none.yaml",
    )
    assert rep["plan_gates"]["plan_reviews"]["single_lane_rounds"] == 1
    assert rep["plan_gates"]["plan_reviews"]["single_lane_by_reason"] == {"pool_degraded": 1}

    page = render_html(rep)
    apx = _appendix_body(page)
    assert page.count('<section class="q') == 7
    assert page.count("<table") == apx.count("<table")
    assert page.count('data-v="') == apx.count('data-v="')
    assert "pool_degraded" in page
    assert "t-pr-old" not in page
    assert not FORBIDDEN.search(page)


def test_dashboard_mechanical_batch_hook_fallback_dedup_and_no_phantom_count(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    BrokerDB(db_path)
    now = 1_797_000_000.0
    conn = sqlite3.connect(db_path)
    try:
        # 1. Old-process applied journal (apply_category NULL) + matching hook check -> count 1
        conn.execute(
            "INSERT INTO apply_journals("
            "journal_id, task_id, turn_id, repo_root, target_branch, base_oid, pre_index_tree, "
            "patch_sha256, per_path_hashes_json, status, created_at, updated_at, "
            "apply_category, plan_paths_json, plan_body_edits_json"
            ") VALUES ('j-old-mb','t-old-mb',1,'/r','main','a','t','sha-old','[]','applied',?,?,NULL,NULL,NULL)",
            (now - 50.0, now - 40.0),
        )
        conn.execute(
            "INSERT INTO plan_apply_hook_checks("
            "task_id, turn_id, repo_root, patch_sha256, apply_category, plan_paths_json, plan_body_edits_json, created_at"
            ") VALUES ('t-old-mb',1,'/r','sha-old','mechanical_batch',NULL,NULL,?)",
            (now - 51.0,),
        )
        # 2. New-session applied journal (apply_category set) + matching hook check -> count 1 (not 2!)
        conn.execute(
            "INSERT INTO apply_journals("
            "journal_id, task_id, turn_id, repo_root, target_branch, base_oid, pre_index_tree, "
            "patch_sha256, per_path_hashes_json, status, created_at, updated_at, "
            "apply_category, plan_paths_json, plan_body_edits_json"
            ") VALUES ('j-new-mb','t-new-mb',1,'/r','main','a','t','sha-new','[]','applied',?,?,'mechanical_batch',NULL,NULL)",
            (now - 30.0, now - 20.0),
        )
        conn.execute(
            "INSERT INTO plan_apply_hook_checks("
            "task_id, turn_id, repo_root, patch_sha256, apply_category, plan_paths_json, plan_body_edits_json, created_at"
            ") VALUES ('t-new-mb',1,'/r','sha-new','mechanical_batch',NULL,NULL,?)",
            (now - 31.0,),
        )
        # 3a. Hook check with NO apply_journals row -> count 0
        conn.execute(
            "INSERT INTO plan_apply_hook_checks("
            "task_id, turn_id, repo_root, patch_sha256, apply_category, plan_paths_json, plan_body_edits_json, created_at"
            ") VALUES ('t-hook-only',1,'/r','sha-only','mechanical_batch',NULL,NULL,?)",
            (now - 15.0,),
        )
        # 3b. Hook check paired with non-applied (resolved_aborted) journal -> count 0
        conn.execute(
            "INSERT INTO apply_journals("
            "journal_id, task_id, turn_id, repo_root, target_branch, base_oid, pre_index_tree, "
            "patch_sha256, per_path_hashes_json, status, created_at, updated_at, "
            "apply_category, plan_paths_json, plan_body_edits_json"
            ") VALUES ('j-aborted','t-aborted',1,'/r','main','a','t','sha-ab','[]','resolved_aborted',?,?,NULL,NULL,NULL)",
            (now - 12.0, now - 10.0),
        )
        conn.execute(
            "INSERT INTO plan_apply_hook_checks("
            "task_id, turn_id, repo_root, patch_sha256, apply_category, plan_paths_json, plan_body_edits_json, created_at"
            ") VALUES ('t-aborted',1,'/r','sha-ab','mechanical_batch',NULL,NULL,?)",
            (now - 13.0,),
        )
        # 4. Old-process applied journal with MISMATCHED patch_sha256 vs hook check -> count 0
        conn.execute(
            "INSERT INTO apply_journals("
            "journal_id, task_id, turn_id, repo_root, target_branch, base_oid, pre_index_tree, "
            "patch_sha256, per_path_hashes_json, status, created_at, updated_at, "
            "apply_category, plan_paths_json, plan_body_edits_json"
            ") VALUES ('j-sha-diff','t-sha-diff',1,'/r','main','a','t','sha-actual','[]','applied',?,?,NULL,NULL,NULL)",
            (now - 8.0, now - 7.0),
        )
        conn.execute(
            "INSERT INTO plan_apply_hook_checks("
            "task_id, turn_id, repo_root, patch_sha256, apply_category, plan_paths_json, plan_body_edits_json, created_at"
            ") VALUES ('t-sha-diff',1,'/r','sha-other','mechanical_batch',NULL,NULL,?)",
            (now - 9.0,),
        )
        conn.commit()
    finally:
        conn.close()

    rep = build_report(
        db_path,
        since=now - 3600.0,
        until=now + 60.0,
        tier_schedule_path=tmp_path / "none.yaml",
    )
    mb = rep["plan_gates"]["mechanical_batch_applies"]
    assert mb["total"] == 2
    assert {r["task_id"] for r in mb["rows"]} == {"t-old-mb", "t-new-mb"}

    term = render_terminal(rep)
    page = render_html(rep)
    apx = _appendix_body(page)
    for out in (term, page):
        assert "t-old-mb" in out
        assert "t-new-mb" in out
        assert "t-hook-only" not in out
        assert "t-aborted" not in out
        assert "t-sha-diff" not in out
    assert page.count('<section class="q') == 7
    assert page.count("<table") == apx.count("<table")
    assert not FORBIDDEN.search(page)


# ---------------------------------------------------------------------------
# Q2 同题隐含美元成本（plan_q2_implied_cost.md T0）
# ---------------------------------------------------------------------------


def _q2_pair(ma: str = "model-a", mb: str = "model-b", *, n: int = 38, ta: float = 1.0e6, tb: float = 2.0e6,
             **cost: Any) -> dict[str, Any]:
    base = {k: v for k, v in _normal_sections()[1]["rows"][0].items()}
    base.update({"model_a": ma, "model_b": mb, "pair_key": f"{ma}|{mb}", "n_pairs_token": n,
                 "avg_tokens_a": ta, "avg_tokens_b": tb})
    base.update(cost)
    return base


def _cost(ca: float | None, cb: float | None, ba: str | None, bb: str | None, verdict: str | None = None,
          ua: float | None = 0.046, ub: float | None = 0.0115) -> dict[str, Any]:
    out: dict[str, Any] = {"implied_cost_usd_a": ca, "implied_cost_usd_b": cb, "cost_basis_a": ba,
                           "cost_basis_b": bb, "implied_usd_per_1m_a": ua, "implied_usd_per_1m_b": ub,
                           "cost_ratio_avg": (ca / cb) if (ca and cb) else None}
    if verdict is not None:
        out["cost_verdict"] = verdict
    return out


def _q2_report(q2_rows: list[dict[str, Any]]) -> dict[str, Any]:
    secs = _normal_sections()
    secs[1]["rows"] = q2_rows
    return _report(secs)


def _q2_outputs(rep: dict[str, Any]) -> tuple[str, str, str]:
    """(terminal Q2 conclusions without the title line, HTML takeaways as plain text, the single Q2 SVG)."""
    term = "\n".join(_blocks(render_terminal(rep))[2][1:])
    page = render_html(rep)
    body = _section_body(page, 2)
    tk = re.search(r'<div class="takeaways">(.*?)</div>', body, re.S)
    svg = re.search(r"<svg.*?</svg>", body, re.S)
    assert tk and svg, body
    assert body.count("<svg") == 1
    assert not FORBIDDEN.search(page)
    return term, html.unescape(re.sub(r"<[^>]+>", "", tk.group(1))), svg.group(0)


def test_q2_exact_verdict_says_who_saves_money() -> None:
    rep = _q2_report([_q2_pair(**_cost(0.046, 0.023, "sub_implied", "sub_implied", "exact"))])
    term, body, svg = _q2_outputs(rep)
    for out in (term, body):
        assert "model-b 比 model-a 省钱 50%" in out, out
        assert "隐含单价" in out and "Token 2.00M vs 1.00M" in out
        assert "≤" not in out and "按量API" not in out
    assert "同题隐含花费：谁更省钱" in svg and "model-b 省钱 50%" in svg
    assert "$0.0230" in svg and "$0.0460" in svg


def test_q2_at_least_verdict_floors_pct_and_marks_upper_bound() -> None:
    rep = _q2_report([_q2_pair(**_cost(0.1, 0.3, "sub_implied_upper", "sub_implied", "at_least"))])
    term, body, svg = _q2_outputs(rep)
    for out in (term, body):
        assert "model-a 比 model-b 至少省钱 66%" in out, out  # 66.67 -> floor 66
        assert "≤$0.1000" in out
    assert "model-a 至少省钱 66%" in svg


def test_q2_upper_bound_only_verdict_never_claims_winner() -> None:
    rep = _q2_report([_q2_pair(**_cost(0.1, 0.3, "sub_implied", "sub_implied_upper", "upper_bound_only"))])
    term, body, svg = _q2_outputs(rep)
    for out in (term, body):
        assert "按上界估" in out and "上界差 67%" in out, out
        assert "≤$0.3000" in out
        assert not re.search(r"比 \S+ (至少)?省钱", out), out
    assert "上界估 · model-a 低 67%" in svg


def test_q2_api_list_mix_is_labelled() -> None:
    rep = _q2_report([_q2_pair(**_cost(0.0396, 0.023, "api_list", "sub_implied", "exact", ua=1.98))])
    term, body, _ = _q2_outputs(rep)
    for out in (term, body):
        assert "model-b 比 model-a 省钱 42%" in out and "按量API" in out, out


def test_q2_legacy_json_without_verdict_derives_it_from_basis() -> None:
    rep = _q2_report([_q2_pair(**_cost(0.1, 0.3, "sub_implied_upper", "sub_implied"))])
    term, body, _ = _q2_outputs(rep)
    assert "model-a 比 model-b 至少省钱 66%" in term and "至少省钱 66%" in body


@pytest.mark.parametrize("cost", [
    {},  # 旧 JSON：完全没有新字段
    {"implied_cost_usd_a": 0.05},  # 半字段：只有一侧花费
    {"implied_cost_usd_a": 0.05, "implied_cost_usd_b": None, "cost_verdict": "exact"},  # verdict 与数据不符
    {"implied_cost_usd_a": 0.05, "implied_cost_usd_b": 0.02},  # 缺 cost_verdict 且缺 cost_basis
    _cost(0.05, 0.02, "sub_implied", "sub_implied", "unpriced"),
])
def test_q2_old_or_partial_json_falls_back_to_token_text(cost: dict[str, Any]) -> None:
    rep = _q2_report([_q2_pair(**cost)])
    term, body, svg = _q2_outputs(rep)
    for out in (term, body):
        assert re.search(r"model-a 比 model-b 省 50% Token", out), out
        assert "省钱" not in out and "隐含单价" not in out
    assert "同题 Token：谁更省" in svg and "隐含花费" not in svg


def test_q2_cost_chart_only_draws_fully_priced_pairs() -> None:
    priced = _q2_pair(**_cost(0.046, 0.023, "sub_implied", "sub_implied", "exact"))
    unpriced = _q2_pair("model-c", "model-d", n=20, **_cost(0.03, None, "sub_implied", None, "unpriced"))
    term, body, svg = _q2_outputs(_q2_report([priced, unpriced]))
    assert "model-b 比 model-a 省钱 50%" in term
    assert re.search(r"model-c 比 model-d 省 50% Token", term), term  # 缺费用组照常回退 Token 文案
    assert "同题隐含花费：谁更省钱" in svg
    assert "model-a vs model-b" in svg and "model-c" not in svg and "model-d" not in svg
    assert "$0.0000" not in svg


def test_q2_cost_chart_caps_at_six_pairs() -> None:
    pairs = [_q2_pair(f"m{i}a", f"m{i}b", n=40 - i, **_cost(0.04, 0.02, "sub_implied", "sub_implied", "exact"))
             for i in range(8)]
    _, _, svg = _q2_outputs(_q2_report(pairs))
    assert svg.count("同题 ") == 6 and "m5a vs m5b" in svg and "m6a" not in svg


def test_q2_new_columns_have_display_units() -> None:
    unit = dashboard_mod._col_unit
    for col in ("implied_cost_usd_a", "implied_cost_usd_b", "implied_usd_per_1m_a", "implied_usd_per_1m_b"):
        assert unit(col) == "usd4", col
    assert unit("cost_ratio_avg") == "x"
    assert unit("weekly_capacity_tokens_a") == "tokens" and unit("weekly_capacity_tokens_b") == "tokens"


# ---------------------------------------------------------------------------
# T19：三路审核的数据进来不出错、不被当成两路；没有三路数据时输出不变
# ---------------------------------------------------------------------------

_PG_NOW = 1_797_000_000.0
_PG_LEGACY_KEYS = {"total_rounds", "dual_rounds", "single_lane_rounds", "single_lane_by_reason", "single_lane_rows"}
_Q2_LEGACY_METRICS = ["dual_pair_max_token_pairs", "dual_rounds_total", "degraded_single_count",
                      "missing_model_pairs", "track_b_series"]


def _pg_task(conn: sqlite3.Connection, tid: str, *, at: float, parent: str | None = None, lane: str | None = None,
             status: str = "completed", model: str | None = None) -> None:
    conn.execute(
        "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, parent_task_id, "
        "review_lane, created_at, updated_at) VALUES (?,'plan_review','read_only','/r','/r','main','a',?,?,?,?)",
        (tid, parent, lane, at, at),
    )
    aid = None
    if model is not None:
        aid = f"a-{tid}"
        conn.execute(
            "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, "
            "quota_scope_id, model_id, pool_name, tier_name, config_generation, runner_pid, runner_start_time, "
            "lease_expires_at, started_at, ended_at, input_tokens, cache_read_tokens, cache_write_tokens, "
            "output_tokens, token_status) VALUES (?,?,1,?,'w','acc','claude','claude:h:default',?,'p','t',1,1,'x',"
            "?,?,?,0,0,0,1000,'recorded')",
            (aid, tid, status, model, at, at, at + 50),
        )
    conn.execute(
        "INSERT INTO turns(task_id, turn_id, prompt, status, active_attempt_id, created_at, ended_at) "
        "VALUES (?,1,'p',?,?,?,?)",
        (tid, status, aid, at, at + 60),
    )


def _pg_review(conn: sqlite3.Connection, tid: str, mode: str | None, *, at: float, reason: str | None = None,
               status: str = "converged", scheme: str | None = None, rel: str = "wip/a/plan.md") -> int:
    cur = conn.execute(
        "INSERT INTO plan_reviews(review_task_id, review_turn_id, plan_repo_root, plan_rel_path, plan_part, "
        "submitted_path, submitted_body_sha256, submitted_has_marker, review_mode, single_lane_reason, status, "
        "converged, lanes_json, created_at, completed_at) VALUES (?,1,'/r',?,2,?,'sha',1,?,?,?,?,'[]',?,?)",
        (tid, rel, f"/r/{rel}", mode, reason, status, 1 if status == "converged" else 0, at,
         None if status == "pending" else at + 60),
    )
    rid = int(cur.lastrowid or 0)
    if scheme is not None:
        conn.execute("UPDATE plan_reviews SET scheme=? WHERE id=?", (scheme, rid))
    return rid


def _pg_lane(conn: sqlite3.Connection, rid: int, parent: str, lane: str, index: int, model: str, status: str, *,
             at: float) -> str:
    """一路的一次执行：子任务加 plan_lanes 的一行。status 是 valid / failed / running。"""
    cid = f"{parent}-{lane}-{index}"
    task_status = {"valid": "completed", "failed": "failed"}.get(status, "running")
    _pg_task(conn, cid, at=at, parent=parent, lane=lane, status=task_status, model=model)
    conn.execute(
        "INSERT INTO plan_lanes(review_id, lane, model_index, model_family, model, reask_count, status, "
        "result_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (rid, lane, index, model.split("-")[0], model, 1 if status == "valid" and lane == "adversary" else 0, status,
         None if status == "running" else json.dumps({"child_task_id": cid}), at, at + 50),
    )
    return cid


def _pg_dual_only_db(db_path: Path) -> None:
    BrokerDB(db_path)
    conn = sqlite3.connect(db_path)
    try:
        _pg_task(conn, "t-dual", at=_PG_NOW - 300.0)
        _pg_review(conn, "t-dual", "dual", at=_PG_NOW - 300.0)
        for i, model in enumerate(("claude-x", "gpt-y")):  # 同一秒建的两个子任务：旧办法的两路
            _pg_task(conn, f"t-dual-c{i}", at=_PG_NOW - 300.0, parent="t-dual", model=model)
        _pg_task(conn, "t-single", at=_PG_NOW - 200.0)
        _pg_review(conn, "t-single", "single", at=_PG_NOW - 200.0, reason="pool_degraded")
        conn.commit()
    finally:
        conn.close()


def _pg_add_triple(db_path: Path) -> None:
    """一轮跑完的三路（正向第二路换过一次模型）和一轮还在跑的三路。"""
    conn = sqlite3.connect(db_path)
    try:
        at = _PG_NOW - 100.0
        _pg_task(conn, "t-tri", at=at)
        rid = _pg_review(conn, "t-tri", "triple", at=at, scheme="triple")
        final = {
            "forward1": _pg_lane(conn, rid, "t-tri", "forward1", 1, "claude-x", "valid", at=at),
            "replaced": _pg_lane(conn, rid, "t-tri", "forward2", 1, "glm-z", "failed", at=at),
            "forward2": _pg_lane(conn, rid, "t-tri", "forward2", 2, "gpt-y", "valid", at=at + 20.0),
            "adversary": _pg_lane(conn, rid, "t-tri", "adversary", 1, "gemini-w", "valid", at=at),
        }
        lanes = [{"lane": lane, "child_task_id": final[lane], "valid": True} for lane in ("forward1", "forward2", "adversary")]
        conn.execute("UPDATE plan_reviews SET lanes_json=? WHERE id=?", (json.dumps(lanes), rid))
        _pg_task(conn, "t-run", at=_PG_NOW - 30.0, status="running")
        rid2 = _pg_review(conn, "t-run", None, at=_PG_NOW - 30.0, status="pending", scheme="triple", rel="wip/b/plan.md")
        _pg_lane(conn, rid2, "t-run", "forward1", 1, "claude-x", "running", at=_PG_NOW - 30.0)
        conn.commit()
    finally:
        conn.close()


def _pg_report(db_path: Path, tmp_path: Path) -> dict[str, Any]:
    return build_report(db_path, since=_PG_NOW - 3600.0, until=_PG_NOW + 60.0,
                        tier_schedule_path=tmp_path / "none.yaml")


def _q2_metric_keys(rep: dict[str, Any]) -> list[str]:
    (q2,) = [s for s in rep["sections"] if s["question"] == 2]
    return [m["key"] for m in q2["metrics"]]


def test_dual_only_output_unchanged(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _pg_dual_only_db(db_path)
    rep = _pg_report(db_path, tmp_path)

    # 没有三路数据：字段、指标、页面文字都和加三路之前一样
    pr = rep["plan_gates"]["plan_reviews"]
    assert set(pr) == _PG_LEGACY_KEYS
    assert (pr["total_rounds"], pr["dual_rounds"], pr["single_lane_rounds"]) == (2, 1, 1)
    assert _q2_metric_keys(rep) == _Q2_LEGACY_METRICS
    term, page = render_terminal(rep), render_html(rep)
    assert "  单路计划审核：1 轮（总计划审核 2 轮，双路 1 轮） — pool_degraded(审核池自动降级)=1" in term.splitlines()
    assert "（共 2 轮，双路 1 轮，按顶层审核轮次计一次）" in page
    assert "多路正反审核" not in term and "多路正反审核" not in page and "triple" not in report_json_text(rep)

    # 多路正反审核数据进来：不出错，两路和单路的数不变，多路正反审核单独报
    _pg_add_triple(db_path)
    rep3 = _pg_report(db_path, tmp_path)
    pr3 = rep3["plan_gates"]["plan_reviews"]
    assert (pr3["total_rounds"], pr3["dual_rounds"], pr3["single_lane_rounds"]) == (4, 1, 1)
    assert (pr3["triple_rounds"], pr3["triple_replaced_lanes"]) == (1, 1)  # 还在跑的那轮没有判出结果，不算多路正反审核轮次
    (q2,) = [s for s in rep3["sections"] if s["question"] == 2]
    assert {m["key"]: m["value"] for m in q2["metrics"]}["degraded_single_count"] == 0
    term3, page3 = render_terminal(rep3), render_html(rep3)
    assert "双路 1 轮，多路正反审核 1 轮" in term3 and "双路 1 轮，多路正反审核 1 轮" in page3
    assert page3.count('<section class="q') == 7  # 不加新的一节
    assert page3.count("<table") == _appendix_body(page3).count("<table")
    assert not FORBIDDEN.search(page3)
    for q, lines in _blocks(term3).items():
        assert 3 <= len(lines) <= 8, (q, lines)


def report_json_text(rep: dict[str, Any]) -> str:
    return dashboard_mod.report_to_json(rep)


def test_lane_status_in_cli_output(cli_env: Path, monkeypatch, capsys) -> None:
    db = cli_env / "state.db"
    _pg_dual_only_db(db)
    _pg_add_triple(db)
    before = _sha(db)
    _no_service(monkeypatch)  # 只读命令：不起 BrokerService，也不开会升级库的 BrokerDB

    # 带 --plan：这份计划的各路情况，被换下的那一次单独标出来
    assert cli.main(["plan-review", "status", "--plan", "wip/a/plan.md"]) == 0
    out = capsys.readouterr().out
    assert "wip/a/plan.md" in out and "wip/b/plan.md" not in out
    lane_lines = {lane: [ln for ln in out.splitlines() if ln.strip().startswith(lane)]
                  for lane in ("forward1", "forward2", "adversary")}
    assert len(lane_lines["forward1"]) == 1 and "claude-x" in lane_lines["forward1"][0]
    assert "最终有效" in lane_lines["forward1"][0]
    assert len(lane_lines["forward2"]) == 2
    assert "glm-z" in lane_lines["forward2"][0] and "被换下" in lane_lines["forward2"][0]
    assert "gpt-y" in lane_lines["forward2"][1] and "最终有效" in lane_lines["forward2"][1]
    assert "gemini-w" in lane_lines["adversary"][0] and "补答 1 次" in lane_lines["adversary"][0]
    assert "被换下 1 路" in out

    # 不带 --plan：只列正在跑的三路审核
    assert cli.main(["plan-review", "status"]) == 0
    out = capsys.readouterr().out
    assert "wip/b/plan.md" in out and "wip/a/plan.md" not in out
    assert "在跑" in out

    assert cli.main(["plan-review", "status", "--plan", "wip/a/plan.md", "--json"]) == 0
    (review,) = json.loads(capsys.readouterr().out)["reviews"]
    assert review["review_task_id"] == "t-tri" and review["replaced_lanes"] == 1
    assert [(r["lane"], r["model"], r["state"]) for r in review["lanes"]] == [
        ("forward1", "claude-x", "final"), ("forward2", "glm-z", "replaced"),
        ("forward2", "gpt-y", "final"), ("adversary", "gemini-w", "final"),
    ]
    assert _sha(db) == before  # 只显示，不改库

    # 没有库、旧库：照常返回，不建库
    db.unlink()
    assert cli.main(["plan-review", "status"]) == 0
    assert "没有正在跑的多路正反审核" in capsys.readouterr().out
    assert not db.exists()
    _legacy_db(db)
    assert cli.main(["plan-review", "status", "--plan", "wip/a/plan.md"]) == 0
    assert "没有多路正反审核记录" in capsys.readouterr().out
