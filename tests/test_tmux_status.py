from __future__ import annotations

import copy
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import threading
import time
from typing import Any

import pytest

from agent_broker import cli
from agent_broker.tmux_status import (
    ACTIVE_ACCENT_FG,
    ACTIVE_BG,
    BASE_FG,
    EMPTY_BG,
    FALLBACK_BG,
    MAX_SUBAGENT_LINES,
    PILL_END,
    PILL_GAP,
    RESERVE_BG,
    reserve_bg_for,
    ROLE_SHORT,
    SUBAGENT_CALLER_FG,
    SUBAGENT_MODEL_FG,
    SUBAGENT_PROGRESS_FG,
    SUBTLE_FG,
    _apply_dual_bg,
    _build_entries,
    _char_width,
    _clip_display_width,
    _display_width,
    _fable_used_by_account,
    _fmt_windows,
    _remaining_ratio,
    _to_float,
    _worker_reserve_pct,
    collect_active_subagents,
    count_active_subagents,
    escape_tmux,
    fmt_5h_left,
    fmt_left,
    has_active_5h,
    load_claude_passive_cache,
    pct_style,
    render_subagent_row,
    render_subagent_rows,
    render_tmux_pair,
    render_tmux_status,
    strip_tmux_tags,
    visible_width,
    write_tmux_cache_files,
)

NOW = 1_800_000_000.0
H = 3600
D = 86400


def _worker(
    wid: str,
    driver: str,
    account: str,
    bucket: str,
    *,
    w5: tuple[float, float | None] | None = None,
    w7: tuple[float, float | None] | None = None,
    freshness: str = "fresh",
    planner_shared: bool = False,
    observed_at: float = NOW - 60,
    last_probe_error: str | None = None,
) -> dict[str, Any]:
    windows: dict[str, Any] = {}
    if w5 is not None:
        windows["5h"] = {"used_pct": w5[0], "resets_at": w5[1]}
    if w7 is not None:
        windows["7d"] = {"used_pct": w7[0], "resets_at": w7[1]}
    return {
        "worker_id": wid,
        "account": account,
        "driver": driver,
        "quota_key": f"{account}:{bucket}",
        "planner_shared": planner_shared,
        "freshness": freshness,
        "observed_at": observed_at,
        "windows": windows,
        "last_probe_error": last_probe_error,
    }


def _payload() -> dict[str, Any]:
    """Realistic 4-quota-scope dataset (5 workers; two Claude workers share one quota_key)."""
    return {
        "workers": [
            _worker("agy_flash", "agy", "agy_acc01", "gemini",
                    w5=(12, NOW + 3 * H), w7=(45, NOW + 2 * D + 20 * H + 1800)),
            _worker("agy_3p", "agy", "agy_acc01", "3p",
                    w5=(0, None), w7=(0, NOW + 6 * D + 1 * H + 1800)),
            _worker("opus", "claude", "claude_acc01", "default", planner_shared=True,
                    w5=(34, NOW + 2 * H), w7=(97, NOW + 2 * D + 20 * H + 1800)),
            _worker("sonnet", "claude", "claude_acc01", "default", planner_shared=True,
                    w5=(34, NOW + 2 * H), w7=(97, NOW + 2 * D + 20 * H + 1800)),
            _worker("codex", "codex", "codex_acc01", "default",
                    w5=(5, NOW + 1 * H), w7=(60, NOW + 5 * D + 3 * H + 1800)),
        ]
    }


def _pills(line: str) -> list[str]:
    return line.split(PILL_GAP)


# ---------------------------------------------------------------------------
# Pills / separators
# ---------------------------------------------------------------------------


def _pill_bg_per_col(pill: str) -> list[tuple[str, str]]:
    """Simulate tmux rendering of *pill*, returning ``(visible_char, bg)`` per column."""
    bg = "default"
    cols: list[tuple[str, str]] = []
    i = 0
    n = len(pill)
    while i < n:
        ch = pill[i]
        if ch == "#" and i + 1 < n and pill[i + 1] == "[":
            end = pill.index("]", i + 2)
            tag = pill[i + 2 : end]
            if tag.startswith("bg="):
                bg = tag[3:]
            i = end + 1
            continue
        if ch == "#" and i + 1 < n and pill[i + 1] == "#":
            cols.append(("#", bg))
            i += 2
            continue
        cols.append((ch, bg))
        i += 1
    assert bg == "default", f"pill did not reset bg to default: {pill!r}"
    return cols


def test_wide_renders_distinct_background_pills_without_pipe_separator() -> None:
    line = render_tmux_status(_payload(), now=NOW)
    assert "|" not in strip_tmux_tags(line)
    pills = _pills(line)
    assert len(pills) == 4  # deduplicated by quota_key
    expected = [
        ("colour116", "colour23", "AGY-G", True),   # 45% used -> 55% remaining (split)
        ("colour117", "colour24", "AGY-3P", False),  # 0% used -> 100% remaining (full)
        ("colour216", "colour130", "Claude", True),  # 97% used -> 3% remaining (split)
        ("colour111", "colour18", "Codex", True),   # 60% used -> 40% remaining (split)
    ]
    for pill, (bg, label_fg, label, has_split) in zip(pills, expected):
        assert pill.startswith(f"#[bg={bg}]#[fg=colour235] ")
        no_bg = re.sub(r"#\[bg=[^\]]*\]", "", pill)
        assert f"#[fg={label_fg}]#[bright]{label}#[nobright]#[fg=colour235]" in no_bg
        assert pill.endswith(f" {PILL_END}")
        # Background is never reset to default mid-pill.
        assert pill.count("#[bg=default]") == 1
        assert pill.count("#[bg=") == (3 if has_split else 2)
        if has_split:
            assert f"#[bg={EMPTY_BG}]" in pill
        else:
            assert f"#[bg={EMPTY_BG}]" not in pill
    assert strip_tmux_tags(line) == (
        " AGY-G 3H88% 68H55% "
        " "
        " AGY-3P 6D100% "
        " "
        " Claude 2H66% 68H3% "
        " "
        " Codex 60M95% 5D40% "
    )


def test_every_pill_terminates_with_default_background() -> None:
    for narrow in (False, True):
        line = render_tmux_status(_payload(), now=NOW, narrow=narrow)
        assert line.endswith("#[bg=default]#[fg=default]#[nobright]")
        assert line.count(PILL_END) == len(_pills(line))
        for gap_idx in [m.start() for m in re.finditer(re.escape(PILL_GAP), line)]:
            assert line[:gap_idx].endswith(PILL_END)


def test_unknown_driver_uses_fallback_palette() -> None:
    payload = {"workers": [_worker("x", "grok", "grok_acc01", "default", w7=(10, NOW + 3 * H))]}
    line = render_tmux_status(payload, now=NOW)
    assert line.startswith(f"#[bg={FALLBACK_BG}]#[fg=colour235] #[fg=colour235]#[bright]GROK#[nobright]")
    assert f"#[bg={EMPTY_BG}]" in line
    assert strip_tmux_tags(line) == " GROK 3H90% "
    narrow = render_tmux_status(payload, now=NOW, narrow=True)
    assert strip_tmux_tags(narrow) == " GR 3H90% "


def test_empty_payload_is_safe() -> None:
    assert "no workers" in strip_tmux_tags(render_tmux_status({}, now=NOW))
    assert "no workers" in strip_tmux_tags(render_tmux_status({"workers": None}, now=NOW))


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------


def test_5h_shown_only_when_active() -> None:
    def text(w5: tuple[float, float | None] | None) -> str:
        p = {"workers": [_worker("c", "codex", "codex_acc01", "default", w5=w5, w7=(10, None))]}
        return strip_tmux_tags(render_tmux_status(p, now=NOW))

    assert text((0, None)) == " Codex 7D90% "
    assert text((0, NOW - 10)) == " Codex 7D90% "  # expired window
    assert text(None) == " Codex 7D90% "
    assert text((0, NOW + 600)) == " Codex 10M100% 7D90% "  # running window, nothing used yet
    assert text((22, None)) == " Codex 5H78% 7D90% "


def test_fmt_5h_left_boundaries() -> None:
    assert fmt_5h_left(NOW + 5 * H, NOW) == "5H"
    assert fmt_5h_left(NOW + 4 * H + 1200, NOW) == "4H"
    assert fmt_5h_left(NOW + 3 * H, NOW) == "3H"
    assert fmt_5h_left(NOW + 100 * 60, NOW) == "2H"
    assert fmt_5h_left(NOW + 99 * 60 + 59, NOW) == "99M"
    assert fmt_5h_left(NOW + 60 * 60, NOW) == "60M"
    assert fmt_5h_left(NOW + 45 * 60, NOW) == "45M"
    assert fmt_5h_left(NOW + 10 * 60, NOW) == "10M"
    assert fmt_5h_left(NOW + 5 * 60, NOW) == "5M"
    assert fmt_5h_left(NOW + 20, NOW) == "1M"
    assert fmt_5h_left(NOW, NOW) == ""
    assert fmt_5h_left(NOW - 10, NOW) == ""
    assert fmt_5h_left(None, NOW) == ""


def test_7d_countdown_formatting() -> None:
    assert fmt_left(NOW + 6 * D + 12 * H, NOW) == "6D"
    assert fmt_left(NOW + 72 * H, NOW) == "3D"  # 72h exact (>=72h -> whole days)
    assert fmt_left(NOW + 72 * H - 1, NOW) == "71H"  # 71h 59m 59s (<72h -> hours)
    assert fmt_left(NOW + 2 * D + 20 * H + 59, NOW) == "68H"
    assert fmt_left(NOW + 49 * H, NOW) == "49H"
    assert fmt_left(NOW + 48 * H + 1, NOW) == "48H"
    assert fmt_left(NOW + 48 * H, NOW) == "48H"
    assert fmt_left(NOW + 36 * H, NOW) == "36H"
    assert fmt_left(NOW + 5 * H + 1200, NOW) == "5H"
    assert fmt_left(NOW + 1800, NOW) == "<1H"  # 30m
    assert fmt_left(NOW + 0.5, NOW) == "<1H"  # positive subsecond
    assert fmt_left(NOW - 1, NOW) == ""
    assert fmt_left(NOW, NOW) == ""
    assert fmt_left(None, NOW) == ""
    assert fmt_left("garbage", NOW) == ""

    assert strip_tmux_tags(_fmt_windows({"7d": {"used_pct": 12, "resets_at": NOW + 6 * D + 12 * H}}, NOW)) == "6D88%"
    assert strip_tmux_tags(_fmt_windows({"7d": {"used_pct": 98, "resets_at": NOW + 72 * H}}, NOW)) == "3D2%"
    assert strip_tmux_tags(_fmt_windows({"7d": {"used_pct": 98, "resets_at": NOW + 72 * H - 1}}, NOW)) == "71H2%"
    assert strip_tmux_tags(_fmt_windows({"7d": {"used_pct": 98, "resets_at": NOW + 49 * H}}, NOW)) == "49H2%"
    assert strip_tmux_tags(_fmt_windows({"7d": {"used_pct": 98, "resets_at": NOW + 48 * H + 1}}, NOW)) == "48H2%"
    assert strip_tmux_tags(_fmt_windows({"7d": {"used_pct": 98, "resets_at": NOW + 48 * H}}, NOW)) == "48H2%"
    assert strip_tmux_tags(_fmt_windows({"7d": {"used_pct": 98, "resets_at": NOW + 36 * H}}, NOW)) == "36H2%"
    assert strip_tmux_tags(_fmt_windows({"7d": {"used_pct": 98, "resets_at": NOW + 1800}}, NOW)) == "<1H2%"
    assert strip_tmux_tags(_fmt_windows({"7d": {"used_pct": 98, "resets_at": NOW + 0.5}}, NOW)) == "<1H2%"
    assert strip_tmux_tags(_fmt_windows({"7d": {"used_pct": 98, "resets_at": NOW - 100}}, NOW)) == "7D2%"
    assert strip_tmux_tags(_fmt_windows({"7d": {"used_pct": 98, "resets_at": None}}, NOW)) == "7D2%"
    assert strip_tmux_tags(
        _fmt_windows(
            {"5h": {"used_pct": 11, "resets_at": NOW + 2 * H}, "7d": {"used_pct": 12, "resets_at": NOW + 6 * D + 12 * H}},
            NOW,
        )
    ) == "2H89% 6D88%"

    def text(resets: float | None) -> str:
        p = {"workers": [_worker("c", "codex", "codex_acc01", "default", w7=(98, resets))]}
        return strip_tmux_tags(render_tmux_status(p, now=NOW))

    assert text(NOW + 6 * D + 12 * H) == " Codex 6D2% "
    assert text(NOW + 72 * H) == " Codex 3D2% "
    assert text(NOW + 72 * H - 1) == " Codex 71H2% "
    assert text(NOW + 49 * H) == " Codex 49H2% "
    assert text(NOW + 48 * H + 1) == " Codex 48H2% "
    assert text(NOW + 48 * H) == " Codex 48H2% "
    assert text(NOW + 36 * H) == " Codex 36H2% "
    assert text(NOW + 5 * H + 5) == " Codex 5H2% "
    assert text(NOW + 1800) == " Codex <1H2% "
    assert text(NOW + 0.5) == " Codex <1H2% "
    assert text(NOW - 100) == " Codex 7D2% "
    assert text(None) == " Codex 7D2% "


def test_missing_windows_render_question_mark() -> None:
    p = {"workers": [_worker("c", "codex", "codex_acc01", "default")]}
    assert strip_tmux_tags(render_tmux_status(p, now=NOW)) == " Codex ? "


def test_percentage_color_thresholds() -> None:
    # Remaining-quota thresholds: <20% red bright, 20..49% amber, >=50% green
    assert pct_style(0) == "#[fg=colour160]#[bright]0%#[nobright]#[fg=colour235]"
    assert pct_style(2.6) == "#[fg=colour160]#[bright]3%#[nobright]#[fg=colour235]"
    assert pct_style(19) == "#[fg=colour160]#[bright]19%#[nobright]#[fg=colour235]"
    assert pct_style(20) == "#[fg=colour130]20%#[fg=colour235]"
    assert pct_style(49) == "#[fg=colour130]49%#[fg=colour235]"
    assert pct_style(50) == "#[fg=colour22]50%#[fg=colour235]"
    assert pct_style(100) == "#[fg=colour22]100%#[fg=colour235]"
    for p in (0, 19, 20, 49, 50, 100):
        assert "bg=" not in pct_style(p)
        assert pct_style(p).endswith("#[fg=colour235]")

    line = render_tmux_status(_payload(), now=NOW)
    no_bg = re.sub(r"#\[bg=[^\]]*\]", "", line)
    assert "#[fg=colour160]#[bright]3%#[nobright]#[fg=colour235]" in no_bg
    assert "#[fg=colour130]40%#[fg=colour235]" in no_bg
    assert "#[fg=colour22]88%#[fg=colour235]" in no_bg


def test_stale_indicator_for_non_fresh_or_probe_error() -> None:
    stale = "#[fg=colour243]~#[fg=colour235]"
    payload = {
        "workers": [
            _worker("a", "codex", "codex_acc01", "default", w7=(1, None), freshness="fresh"),
            _worker("b", "claude", "claude_acc01", "default", w7=(1, None), freshness="stale"),
            _worker("c", "agy", "agy_acc01", "gemini", w7=(1, None), last_probe_error="HTTP 500"),
            _worker("d", "agy", "agy_acc01", "3p", w7=(1, None), freshness=""),
        ]
    }
    pills = _pills(render_tmux_status(payload, now=NOW))
    assert stale not in pills[0]
    assert f"Claude#[nobright]#[fg=colour235]{stale} " in pills[1]
    assert f"AGY-G#[nobright]#[fg=colour235]{stale} " in pills[2]
    assert stale not in pills[3]
    assert strip_tmux_tags(pills[1]).startswith(" Claude~ 7D")

    # Narrow: a stale 3P bucket marks the folded AGY pill as stale.
    payload["workers"][3]["freshness"] = "expired"
    payload["workers"][2]["last_probe_error"] = None
    narrow = _pills(render_tmux_status(payload, now=NOW, narrow=True))
    assert len(narrow) == 3
    assert stale in narrow[2] and strip_tmux_tags(narrow[2]).startswith(" AGY~ ")


# ---------------------------------------------------------------------------
# Accounts / dedupe
# ---------------------------------------------------------------------------


def test_multi_account_suffix_only_when_driver_has_multiple_accounts() -> None:
    payload = _payload()
    payload["workers"].append(
        _worker("codex2", "codex", "codex_acc02", "default", w7=(20, NOW + 4 * H))
    )
    payload["workers"].append(  # duplicate quota_key: deduped
        _worker("codex2b", "codex", "codex_acc02", "default", w7=(20, NOW + 4 * H))
    )
    texts = [strip_tmux_tags(p) for p in _pills(render_tmux_status(payload, now=NOW))]
    assert texts[0].startswith(" AGY-G ")
    assert texts[2].startswith(" Claude ")
    assert texts[3].startswith(" Codex#1 ")
    assert texts[4] == " Codex#2 4H80% "
    assert len(texts) == 5

    narrow = [strip_tmux_tags(p) for p in _pills(render_tmux_status(payload, now=NOW, narrow=True))]
    assert narrow[-2].startswith(" CX#1 ") and narrow[-1].startswith(" CX#2 ")


def test_multi_account_agy_suffix_placement_and_fold_per_account() -> None:
    payload = {
        "workers": [
            _worker("a1", "agy", "agy_acc01", "gemini", w7=(10, None)),
            _worker("a1p", "agy", "agy_acc01", "3p", w7=(20, None)),
            _worker("a2", "agy", "agy_acc02", "gemini", w7=(30, None)),
            _worker("a2p", "agy", "agy_acc02", "3p", w7=(40, None)),
        ]
    }
    wide = [strip_tmux_tags(p) for p in _pills(render_tmux_status(payload, now=NOW))]
    assert wide == [" AGY#1-G 7D90% ", " AGY#1-3P 7D80% ", " AGY#2-G 7D70% ", " AGY#2-3P 7D60% "]
    narrow = [strip_tmux_tags(p) for p in _pills(render_tmux_status(payload, now=NOW, narrow=True))]
    assert narrow == [" AGY#1 7D90% (3P 80%) ", " AGY#2 7D70% (3P 60%) "]


# ---------------------------------------------------------------------------
# Narrow folding
# ---------------------------------------------------------------------------


def test_narrow_folds_agy_3p_inline() -> None:
    line = render_tmux_status(_payload(), now=NOW, narrow=True)
    assert strip_tmux_tags(line) == (
        " AGY 3H88% 68H55% (3P 100%) "
        " "
        " CL 2H66% 68H3% "
        " "
        " CX 60M95% 5D40% "
    )
    pills = _pills(line)
    assert pills[0].startswith("#[bg=colour116]")
    assert "#[fg=colour24]3P#[fg=colour235]" in re.sub(r"#\[bg=[^\]]*\]", "", pills[0])
    assert pills[1].startswith("#[bg=colour216]")
    assert pills[2].startswith("#[bg=colour111]")

    payload = _payload()
    payload["workers"][1]["windows"]["5h"] = {"used_pct": 3, "resets_at": NOW + H}
    folded = strip_tmux_tags(_pills(render_tmux_status(payload, now=NOW, narrow=True))[0])
    assert folded == " AGY 3H88% 68H55% (3P 97%/100%) "


def test_narrow_keeps_orphan_3p_bucket_as_own_pill() -> None:
    payload = {"workers": [_worker("p", "agy", "agy_acc01", "3p", w7=(5, None))]}
    line = render_tmux_status(payload, now=NOW, narrow=True)
    assert line.startswith("#[bg=colour117]")
    assert strip_tmux_tags(line) == " AGY-3P 7D95% "


def test_visible_width_limits_for_four_worker_dataset() -> None:
    wide, narrow = render_tmux_pair(_payload(), now=NOW)
    assert visible_width(wide) <= 97
    assert visible_width(narrow) <= 88
    assert visible_width(narrow) < visible_width(wide)
    assert len(strip_tmux_tags(wide)) == visible_width(wide)
    assert re.search(r"#\[", strip_tmux_tags(wide)) is None

    # Absolute worst-case 4 registered models: all 100% remaining (0% used), <1H reset, all stale (~)
    worst = {
        "workers": [
            _worker("g", "agy", "agy_acc01", "gemini", w5=(0, NOW + H), w7=(0, NOW + 1800), freshness="stale"),
            _worker("p", "agy", "agy_acc01", "3p", w5=(0, NOW + H), w7=(0, NOW + 1800), freshness="stale"),
            _worker("c", "claude", "claude_acc01", "default", w5=(0, NOW + H), w7=(0, NOW + 1800), freshness="stale"),
            _worker("x", "codex", "codex_acc01", "default", w5=(0, NOW + H), w7=(0, NOW + 1800), freshness="stale"),
        ]
    }
    w_max, n_max = render_tmux_pair(worst, now=NOW)
    assert visible_width(w_max) == 101
    assert visible_width(n_max) == 81


def test_write_tmux_cache_files_records_exact_wide_width(tmp_path: Path) -> None:
    wide, narrow = render_tmux_pair(_payload(), now=NOW)
    write_tmux_cache_files(tmp_path, wide, narrow)
    assert (tmp_path / "wide_width.txt").read_text(encoding="utf-8").strip() == str(visible_width(wide))


def test_render_pair_matches_individual_renders() -> None:
    wide, narrow = render_tmux_pair(_payload(), now=NOW)
    assert wide == render_tmux_status(_payload(), now=NOW)
    assert narrow == render_tmux_status(_payload(), now=NOW, narrow=True)


def test_render_does_not_mutate_payload() -> None:
    payload = _payload()
    before = copy.deepcopy(payload)
    render_tmux_pair(payload, now=NOW, claude_passive=(NOW, {"seven_day": {"used_percentage": 1}}))
    assert payload == before


# ---------------------------------------------------------------------------
# Claude passive cache
# ---------------------------------------------------------------------------


def test_claude_passive_merge_when_fresher() -> None:
    passive = (
        NOW - 5,
        {
            "five_hour": {"used_percentage": 71, "resets_at": NOW + H},
            "seven_day": {"used_percentage": 98.6, "resets_at": NOW + 5 * H + 10},
        },
    )
    pills = _pills(render_tmux_status(_payload(), now=NOW, claude_passive=passive))
    assert strip_tmux_tags(pills[2]) == " Claude 60M29% 5H1% "
    # Other drivers untouched.
    assert strip_tmux_tags(pills[3]) == " Codex 60M95% 5D40% "


def test_claude_passive_ignored_when_older_or_not_planner_shared() -> None:
    passive = (NOW - 3600, {"seven_day": {"used_percentage": 1, "resets_at": None}})
    pills = _pills(render_tmux_status(_payload(), now=NOW, claude_passive=passive))
    assert strip_tmux_tags(pills[2]) == " Claude 2H66% 68H3% "

    payload = _payload()
    for w in payload["workers"]:
        w["planner_shared"] = False
    fresh = (NOW, {"seven_day": {"used_percentage": 1, "resets_at": None}})
    pills = _pills(render_tmux_status(payload, now=NOW, claude_passive=fresh))
    assert strip_tmux_tags(pills[2]) == " Claude 2H66% 68H3% "


def test_claude_passive_partial_merge_keeps_other_window() -> None:
    passive = (NOW, {"seven_day": {"used_percentage": 10, "resets_at": None}, "five_hour": {}})
    pills = _pills(render_tmux_status(_payload(), now=NOW, claude_passive=passive))
    assert strip_tmux_tags(pills[2]) == " Claude 2H66% 7D90% "


def test_load_claude_passive_cache(tmp_path: Path) -> None:
    p = tmp_path / "rate_limits.json"
    assert load_claude_passive_cache(p) is None  # missing

    p.write_text("{not json", encoding="utf-8")
    assert load_claude_passive_cache(p) is None

    p.write_text(json.dumps([1, 2]), encoding="utf-8")
    assert load_claude_passive_cache(p) is None

    p.write_text(json.dumps({"ts": 0, "rate_limits": {"seven_day": {}}}), encoding="utf-8")
    assert load_claude_passive_cache(p) is None

    p.write_text(json.dumps({"ts": 123.5, "rate_limits": {}}), encoding="utf-8")
    assert load_claude_passive_cache(p) is None

    rl = {"seven_day": {"used_percentage": 40, "resets_at": NOW + D}}
    p.write_text(json.dumps({"ts": 123.5, "rate_limits": rl}), encoding="utf-8")
    assert load_claude_passive_cache(p) == (123.5, rl)

    assert load_claude_passive_cache(tmp_path) is None  # directory, not a file


def test_load_claude_passive_cache_default_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert load_claude_passive_cache() is None
    target = tmp_path / ".cache" / "claude_usage" / "rate_limits.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"ts": 5, "rate_limits": {"five_hour": {"used_percentage": 1}}}), encoding="utf-8")
    assert load_claude_passive_cache() == (5.0, {"five_hour": {"used_percentage": 1}})


# ---------------------------------------------------------------------------
# Cache files
# ---------------------------------------------------------------------------


def test_write_tmux_cache_files_atomic(tmp_path: Path) -> None:
    cache_dir = tmp_path / "nested" / "agent-broker-tmux"
    wide_p, narrow_p = write_tmux_cache_files(cache_dir, "WIDE", "NARROW")
    assert wide_p == cache_dir / "rendered_wide.txt"
    assert narrow_p == cache_dir / "rendered_narrow.txt"
    assert wide_p.read_text(encoding="utf-8") == "WIDE\n"
    assert narrow_p.read_text(encoding="utf-8") == "NARROW\n"
    assert (cache_dir / "active_count.txt").read_text(encoding="utf-8") == "0\n"
    write_tmux_cache_files(cache_dir, "W2", "N2")
    assert wide_p.read_text(encoding="utf-8") == "W2\n"
    assert sorted(x.name for x in cache_dir.iterdir()) == [
        "active_count.txt",
        "rendered_narrow.txt",
        "rendered_wide.txt",
        "subagent_total.txt",
        "wide_width.txt",
    ]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    # Isolate from the real ~/.local/state/agent-broker (live subagents would add a pill).
    monkeypatch.setenv("AGENT_BROKER_STATE_DIR", str(tmp_path / "empty_state"))
    monkeypatch.setattr(cli.time, "time", lambda: NOW)
    status_json = tmp_path / "status.json"
    status_json.write_text(json.dumps(_payload()), encoding="utf-8")
    return status_json


def _no_service(*_a: Any, **_k: Any) -> Any:
    raise AssertionError("BrokerService must not be constructed with --from-json")


def test_cli_tmux_status_from_json_and_write_cache(
    cli_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "BrokerService", _no_service)
    cache_dir = tmp_path / "cache"
    missing_claude = tmp_path / "no_such_rate_limits.json"
    rc = cli.main(
        [
            "tmux-status",
            "--from-json", str(cli_env),
            "--write-cache-dir", str(cache_dir),
            "--claude-cache", str(missing_claude),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    wide, narrow = render_tmux_pair(_payload(), now=NOW)
    assert out == wide + "\n"
    assert (cache_dir / "rendered_wide.txt").read_text(encoding="utf-8") == wide + "\n"
    assert (cache_dir / "rendered_narrow.txt").read_text(encoding="utf-8") == narrow + "\n"


def test_cli_tmux_status_narrow_quiet_and_claude_cache(
    cli_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "BrokerService", _no_service)
    claude = tmp_path / "rate_limits.json"
    rl = {"seven_day": {"used_percentage": 12, "resets_at": NOW + 5 * H + 10}}
    claude.write_text(json.dumps({"ts": NOW, "rate_limits": rl}), encoding="utf-8")

    rc = cli.main(["tmux-status", "--narrow", "--from-json", str(cli_env), "--claude-cache", str(claude)])
    assert rc == 0
    out = capsys.readouterr().out
    assert out == render_tmux_status(_payload(), narrow=True, now=NOW, claude_passive=(NOW, rl)) + "\n"
    assert " CL 2H66% 5H88% " in strip_tmux_tags(out)

    cache_dir = tmp_path / "c2"
    rc = cli.main(
        ["tmux-status", "--from-json", str(cli_env), "--write-cache-dir", str(cache_dir),
         "--claude-cache", str(claude), "--quiet"]
    )
    assert rc == 0
    assert capsys.readouterr().out == ""
    assert (cache_dir / "rendered_wide.txt").is_file()
    assert (cache_dir / "rendered_narrow.txt").is_file()


def test_cli_tmux_status_narrow_wide_mutually_exclusive(cli_env: Path) -> None:
    with pytest.raises(SystemExit) as ei:
        cli.main(["tmux-status", "--narrow", "--wide", "--from-json", str(cli_env)])
    assert ei.value.code == 2


def test_cli_tmux_status_bad_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    monkeypatch.setattr(cli, "BrokerService", _no_service)
    bad = tmp_path / "bad.json"
    bad.write_text("{oops", encoding="utf-8")
    cache_dir = tmp_path / "cache"
    assert cli.main(["tmux-status", "--from-json", str(bad), "--write-cache-dir", str(cache_dir)]) == 1
    assert cli.main(["tmux-status", "--from-json", str(tmp_path / "missing.json")]) == 1
    assert not cache_dir.exists()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "cannot read status JSON" in captured.err


def test_cli_tmux_status_live_uses_engine_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    monkeypatch.setattr(cli.time, "time", lambda: NOW)
    calls: list[bool] = []

    class FakeService:
        state_dir = tmp_path / "fake_state"

        def engine_status(self, *, refresh: bool = False) -> dict[str, Any]:
            calls.append(refresh)
            return _payload()

    monkeypatch.setattr(cli, "BrokerService", FakeService)
    no_claude = str(tmp_path / "none.json")
    assert cli.main(["tmux-status", "--refresh", "--claude-cache", no_claude]) == 0
    assert cli.main(["tmux-status", "--wide", "--claude-cache", no_claude]) == 0
    assert calls == [True, False]
    lines = capsys.readouterr().out.splitlines()
    assert lines == [render_tmux_status(_payload(), now=NOW)] * 2


def test_cli_tmux_status_respects_worker_recursion_guard(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_BROKER_WORKER", "1")
    assert cli.main(["tmux-status", "--from-json", str(cli_env)]) == 2


# ---------------------------------------------------------------------------
# ISO 8601 resets_at, malformed inputs, argon palette, and refresh lock
# ---------------------------------------------------------------------------


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_iso8601_resets_at_in_fmt_left_has_active_5h_and_passive_merge() -> None:
    assert fmt_left(_iso_utc(NOW + 2 * D + 5 * H + 30), NOW) == "53H"
    assert fmt_left(_iso_utc(NOW + 3 * D + 5 * H + 30), NOW) == "3D"
    assert fmt_left(datetime.fromtimestamp(NOW + 3 * H + 10, tz=timezone.utc).isoformat(), NOW) == "3H"
    assert fmt_left("2027-01-15T12:00:00.1234567Z", NOW) == fmt_left(
        datetime(2027, 1, 15, 12, 0, 0, tzinfo=timezone.utc).timestamp(), NOW
    )
    assert fmt_left(_iso_utc(NOW - 60), NOW) == ""
    assert fmt_left("not-an-iso-ts", NOW) == ""

    assert has_active_5h({"used_pct": 0, "resets_at": _iso_utc(NOW + 600)}, NOW) is True
    assert has_active_5h({"used_pct": 0, "resets_at": _iso_utc(NOW - 600)}, NOW) is False

    passive = (
        NOW - 5,
        {
            "five_hour": {"used_percentage": 0, "resets_at": _iso_utc(NOW + 2 * H)},
            "seven_day": {"used_percentage": 64.2, "resets_at": _iso_utc(NOW + 3 * D + 4 * H + 20)},
        },
    )
    pills = _pills(render_tmux_status(_payload(), now=NOW, claude_passive=passive))
    assert strip_tmux_tags(pills[2]) == " Claude 2H100% 3D36% "


def test_defensive_parsing_against_non_finite_and_malformed_inputs(tmp_path: Path) -> None:
    for bad in (float("nan"), float("inf"), float("-inf"), "nan", "inf", "-inf", True, False, None, {}, []):
        assert _to_float(bad) is None
        assert fmt_left(bad, NOW) == ""

    assert has_active_5h({"used_pct": float("nan"), "resets_at": NOW + H}, NOW) is False
    assert has_active_5h({"used_pct": 0, "resets_at": float("inf")}, NOW) is False
    assert has_active_5h("not-a-dict", NOW) is False

    for bad_payload in (
        None,
        [],
        {"workers": 42},
        {"workers": "oops"},
        {"workers": {"k": "v"}},
        {"workers": [None, 42, "str"]},
    ):
        rendered = render_tmux_status(bad_payload, now=NOW)  # type: ignore[arg-type]
        assert "no workers" in strip_tmux_tags(rendered)

    malformed_workers = {
        "workers": [
            "not-a-dict",
            None,
            {
                "worker_id": "w1",
                "driver": "codex",
                "account": "codex_acc01",
                "quota_key": "codex_acc01:default",
                "windows": 42,
                "observed_at": float("nan"),
            },
            {
                "worker_id": "w2",
                "driver": "claude",
                "account": "claude_acc01",
                "quota_key": "claude_acc01:default",
                "planner_shared": True,
                "observed_at": NOW - 60,
                "windows": {
                    "5h": "bad-window",
                    "7d": {"used_pct": float("nan"), "resets_at": float("inf")},
                },
            },
            {
                "worker_id": "w3",
                "driver": "agy",
                "account": "agy_acc01",
                "quota_key": "agy_acc01:gemini",
                "windows": {
                    "5h": {"used_pct": True, "resets_at": float("-inf")},
                    "7d": {"used_pct": 25, "resets_at": float("nan")},
                },
            },
        ]
    }
    bad_passive = (NOW, {"seven_day": "not-a-dict", "five_hour": {"used_percentage": float("inf")}})
    pills = [strip_tmux_tags(p) for p in _pills(render_tmux_status(malformed_workers, now=NOW, claude_passive=bad_passive))]
    assert pills == [" Codex ? ", " Claude ? ", " AGY-G 7D75% "]

    # Passive cache loader rejects non-finite ts and non-dict rate_limits.
    p = tmp_path / "rate_limits.json"
    p.write_text(json.dumps({"ts": 100, "rate_limits": [1, 2]}), encoding="utf-8")
    assert load_claude_passive_cache(p) is None


def test_agy_argon_has_distinct_background_palette() -> None:
    payload = {
        "workers": [
            _worker("g", "agy", "agy_acc01", "gemini", w7=(10, None)),
            _worker("p", "agy", "agy_acc01", "3p", w7=(20, None)),
            _worker("a", "agy", "agy_acc01", "argon", w7=(30, NOW + 2 * H)),
        ]
    }
    pills = _pills(render_tmux_status(payload, now=NOW))
    assert len(pills) == 3
    assert pills[0].startswith("#[bg=colour116]")
    assert pills[1].startswith("#[bg=colour117]")
    assert pills[2].startswith("#[bg=colour114]#[fg=colour235] #[fg=colour22]#[bright]AGY-A#[nobright]")
    assert strip_tmux_tags(pills[2]) == " AGY-A 2H70% "

    narrow_pills = _pills(render_tmux_status(payload, now=NOW, narrow=True))
    assert len(narrow_pills) == 2
    assert narrow_pills[1].startswith("#[bg=colour114]#[fg=colour235] #[fg=colour22]#[bright]AGY-A#[nobright]")
    assert strip_tmux_tags(narrow_pills[1]) == " AGY-A 2H70% "


# ---------------------------------------------------------------------------
# Dual-layer remaining-quota background progress bar
# ---------------------------------------------------------------------------


def test_dual_bg_full_remaining_and_full_used() -> None:
    # 0% used -> 100% remaining: uniform filled_bg, no empty_bg transition.
    p_full = {"workers": [_worker("c", "codex", "codex_acc01", "default", w7=(0, NOW + 2 * H))]}
    pill_full = render_tmux_status(p_full, now=NOW)
    assert strip_tmux_tags(pill_full) == " Codex 2H100% "
    assert pill_full.startswith("#[bg=colour111]#[fg=colour235] ")
    assert f"#[bg={EMPTY_BG}]" not in pill_full
    assert pill_full.count("#[bg=") == 2  # start + PILL_END
    cols_full = _pill_bg_per_col(pill_full)
    assert "".join(c for c, _ in cols_full) == " Codex 2H100% "
    assert all(bg == "colour111" for _, bg in cols_full)

    # 100% used -> 0% remaining: uniform empty_bg, no filled_bg.
    p_empty = {"workers": [_worker("c", "codex", "codex_acc01", "default", w7=(100, NOW + 2 * H))]}
    pill_empty = render_tmux_status(p_empty, now=NOW)
    assert strip_tmux_tags(pill_empty) == " Codex 2H0% "
    assert pill_empty.startswith(f"#[bg={EMPTY_BG}]#[fg=colour235] ")
    assert "#[bg=colour111]" not in pill_empty
    assert pill_empty.count("#[bg=") == 2  # start + PILL_END
    cols_empty = _pill_bg_per_col(pill_empty)
    assert "".join(c for c, _ in cols_empty) == " Codex 2H0% "
    assert all(bg == EMPTY_BG for _, bg in cols_empty)

    # 99.99% used (0.01% remaining -> rounds to "0%") -> must render fully drained (0 filled cols), not 1 clamped col.
    p_near_empty = {
        "workers": [_worker("a", "agy", "agy_acc01", "3p", w5=(0.0, NOW + 2 * H), w7=(99.99, NOW + 5 * D))]
    }
    pill_near_empty = render_tmux_status(p_near_empty, now=NOW)
    assert strip_tmux_tags(pill_near_empty) == " AGY-3P 2H100% 5D0% "
    assert "#[bg=colour117]" not in pill_near_empty
    assert all(bg == EMPTY_BG for _, bg in _pill_bg_per_col(pill_near_empty))

    # Symmetrically, 0.01% used (99.99% remaining -> rounds to "100%") -> must render fully filled (0 empty cols).
    p_near_full = {"workers": [_worker("c", "codex", "codex_acc01", "default", w7=(0.01, NOW + 2 * H))]}
    pill_near_full = render_tmux_status(p_near_full, now=NOW)
    assert strip_tmux_tags(pill_near_full) == " Codex 2H100% "
    assert f"#[bg={EMPTY_BG}]" not in pill_near_full
    assert all(bg == "colour111" for _, bg in _pill_bg_per_col(pill_near_full))


def test_dual_bg_partial_usage_exact_split_and_clamping() -> None:
    cases = [
        # (used_pct, expected_visible, expected_fill_cols)
        # " Codex 7D98% " -> total 13; round(0.98 * 13) = 13 -> clamped to total - 1 = 12
        (2, " Codex 7D98% ", 12),
        # " Codex 7D50% " -> total 13; round(0.50 * 13) = 6
        (50, " Codex 7D50% ", 6),
        # " Codex 7D2% " -> total 12; round(0.02 * 12) = 0 -> clamped to 1
        (98, " Codex 7D2% ", 1),
    ]
    for used_pct, expected_text, expected_fill in cases:
        payload = {"workers": [_worker("c", "codex", "codex_acc01", "default", w7=(used_pct, None))]}
        pill = render_tmux_status(payload, now=NOW)
        assert strip_tmux_tags(pill) == expected_text
        assert visible_width(pill) == len(expected_text)
        assert pill.count("#[bg=") == 3  # filled_bg + empty_bg + default
        assert pill.endswith(PILL_END)
        cols = _pill_bg_per_col(pill)
        assert len(cols) == len(expected_text)
        assert "".join(c for c, _ in cols) == expected_text
        bgs = [bg for _, bg in cols]
        assert 1 <= expected_fill <= len(cols) - 1
        assert bgs[:expected_fill] == ["colour111"] * expected_fill
        assert bgs[expected_fill:] == [EMPTY_BG] * (len(cols) - expected_fill)


def test_dual_bg_binding_window_selection() -> None:
    # Active 5h higher than 7d -> binding remaining is 100% - 60% = 40%.
    assert _remaining_ratio(
        {"5h": {"used_pct": 60, "resets_at": NOW + H}, "7d": {"used_pct": 10, "resets_at": None}},
        NOW,
    ) == pytest.approx(0.40)

    p_5h_binds = {
        "workers": [_worker("c", "codex", "codex_acc01", "default", w5=(60, NOW + H), w7=(10, None))]
    }
    pill_5h = render_tmux_status(p_5h_binds, now=NOW)
    expected_5h_text = " Codex 60M40% 7D90% "
    assert strip_tmux_tags(pill_5h) == expected_5h_text
    cols_5h = _pill_bg_per_col(pill_5h)
    expected_fill_5h = int(round(0.40 * len(expected_5h_text)))  # round(7.6) = 8
    assert [bg for _, bg in cols_5h] == (
        ["colour111"] * expected_fill_5h + [EMPTY_BG] * (len(expected_5h_text) - expected_fill_5h)
    )

    # Inactive 5h (0% with expired/missing resets_at) -> ignored; bar reflects 7d remaining (90%).
    assert _remaining_ratio(
        {"5h": {"used_pct": 0, "resets_at": NOW - 10}, "7d": {"used_pct": 10, "resets_at": None}},
        NOW,
    ) == pytest.approx(0.90)
    p_7d_binds = {
        "workers": [_worker("c", "codex", "codex_acc01", "default", w5=(0, NOW - 10), w7=(10, None))]
    }
    pill_7d = render_tmux_status(p_7d_binds, now=NOW)
    expected_7d_text = " Codex 7D90% "
    assert strip_tmux_tags(pill_7d) == expected_7d_text
    cols_7d = _pill_bg_per_col(pill_7d)
    expected_fill_7d = int(round(0.90 * len(expected_7d_text)))  # round(11.7) = 12
    assert [bg for _, bg in cols_7d] == (
        ["colour111"] * expected_fill_7d + [EMPTY_BG] * (len(expected_7d_text) - expected_fill_7d)
    )

    # Active 5h-only window (no 7d) and clamping of out-of-range / non-finite values.
    assert _remaining_ratio({"5h": {"used_pct": 0, "resets_at": NOW + 60}}, NOW) == pytest.approx(1.0)
    assert _remaining_ratio({"7d": {"used_pct": 125}}, NOW) == pytest.approx(0.0)
    assert _remaining_ratio({"7d": {"used_pct": -5}}, NOW) == pytest.approx(1.0)
    assert _remaining_ratio({"7d": {"used_pct": float("nan")}}, NOW) is None
    assert _remaining_ratio("not-a-dict", NOW) is None


def test_five_ai_wide_mode_stays_compact() -> None:
    payload = {
        "workers": [
            _worker("g", "agy", "agy_acc01", "gemini", w5=(11, NOW + 3 * H), w7=(12, NOW + 6 * D + 12 * H)),
            _worker("p", "agy", "agy_acc01", "3p", w5=(0, None), w7=(0, NOW + 6 * D + 1 * H)),
            _worker("a", "agy", "agy_acc01", "argon", w5=(5, NOW + 2 * H), w7=(30, NOW + 36 * H)),
            _worker("cl", "claude", "claude_acc01", "default", w5=(34, NOW + 2 * H), w7=(98, NOW + 48 * H)),
            _worker("cx", "codex", "codex_acc01", "default", w5=(5, NOW + 1 * H), w7=(60, NOW + 5 * D + 3 * H)),
        ]
    }
    wide = render_tmux_status(payload, now=NOW)
    assert strip_tmux_tags(wide) == (
        " AGY-G 3H89% 6D88% "
        " "
        " AGY-3P 6D100% "
        " "
        " AGY-A 2H95% 36H70% "
        " "
        " Claude 2H66% 48H2% "
        " "
        " Codex 60M95% 5D40% "
    )
    assert visible_width(wide) <= 103


def test_dual_bg_unknown_windows_uniform_empty_bg() -> None:
    p = {"workers": [_worker("c", "codex", "codex_acc01", "default")]}
    pill = render_tmux_status(p, now=NOW)
    assert strip_tmux_tags(pill) == " Codex ? "
    assert pill.startswith(f"#[bg={EMPTY_BG}]#[fg=colour235] ")
    assert "#[bg=colour111]" not in pill
    assert pill.count("#[bg=") == 2
    cols = _pill_bg_per_col(pill)
    assert all(bg == EMPTY_BG for _, bg in cols)


def test_dual_bg_never_splits_escaped_double_hash() -> None:
    inner = " #[fg=colour23]#[bright]A##B#[nobright]#[fg=colour235] 50% "
    # Visible columns: " A#B 50% " -> length 9 (index 2 is the atomic "##" pair).
    total = 9
    for fill_cols in range(1, total):
        ratio = fill_cols / total
        rendered = _apply_dual_bg(inner, "colour116", EMPTY_BG, ratio)
        # Escaped pair "##" must remain intact (never "# #[bg=...] #" or "#[bg=...]" inside it).
        assert "##" in rendered
        assert f"#[bg={EMPTY_BG}]#" not in rendered or f"#[bg={EMPTY_BG}]##" in rendered
        # Must tokenize cleanly with tmux rules and preserve exact visible text & split.
        directives, visible = _tmux_tokens(rendered)
        assert visible == " A#B 50% "
        assert f"bg={EMPTY_BG}" in directives
        assert directives[0] == "bg=colour116"
        assert directives[-3:] == ["bg=default", "fg=default", "nobright"]
        cols = _pill_bg_per_col(rendered)
        assert "".join(c for c, _ in cols) == " A#B 50% "
        assert [bg for _, bg in cols] == ["colour116"] * fill_cols + [EMPTY_BG] * (total - fill_cols)


def test_dual_bg_distinct_palette_across_all_ai_pills_and_clean_reset() -> None:
    payload = {
        "workers": [
            _worker("g", "agy", "agy_acc01", "gemini", w7=(40, NOW + H)),
            _worker("p", "agy", "agy_acc01", "3p", w7=(40, NOW + H)),
            _worker("a", "agy", "agy_acc01", "argon", w7=(40, NOW + H)),
            _worker("cl", "claude", "claude_acc01", "default", w7=(40, NOW + H)),
            _worker("cx", "codex", "codex_acc01", "default", w7=(40, NOW + H)),
        ]
    }
    pills = _pills(render_tmux_status(payload, now=NOW))
    assert len(pills) == 5
    expected_bgs = ["colour116", "colour117", "colour114", "colour216", "colour111"]
    assert len(set(expected_bgs)) == 5
    assert BASE_FG == "colour235"
    assert SUBTLE_FG == "colour243"
    assert EMPTY_BG == "colour253"
    assert FALLBACK_BG == "colour250"
    assert ACTIVE_BG == "colour223"
    assert ACTIVE_ACCENT_FG == "colour130"
    assert EMPTY_BG not in expected_bgs
    assert FALLBACK_BG not in expected_bgs
    for pill, expected_bg in zip(pills, expected_bgs):
        assert pill.startswith(f"#[bg={expected_bg}]#[fg=colour235] ")
        assert f"#[bg={EMPTY_BG}]" in pill
        assert pill.endswith(PILL_END)
        assert pill.count("#[bg=default]") == 1
        cols = _pill_bg_per_col(pill)
        assert cols[0][1] == expected_bg
        assert cols[-1][1] == EMPTY_BG


def test_script_flock_locking_and_fast_path(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parent.parent / "scripts" / "tmux-ai-usage"
    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    cache_root = tmp_path / "xdg_cache"
    lock_file = cache_root / "agent-broker-tmux" / "refresh.lockfile"
    events_log = tmp_path / "events.log"

    broker = bin_dir / "agent-broker"
    broker.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'if [ "$1" = "status" ]; then\n'
        '  if [ -n "${MOCK_READY_FILE:-}" ]; then\n'
        '    printf "%s\\n" "$PPID" > "${MOCK_READY_FILE}.tmp"\n'
        '    mv -f "${MOCK_READY_FILE}.tmp" "$MOCK_READY_FILE"\n'
        '    while [ ! -e "${MOCK_GO_FILE}" ]; do sleep 0.05; done\n'
        '    printf "orphan_write\\n" >> "${MOCK_EVENTS_LOG}"\n'
        "  fi\n"
        '  printf "status_call\\n" >> "${MOCK_EVENTS_LOG}"\n'
        '  echo \'{"workers":[]}\'\n'
        'elif [ "$1" = "tmux-status" ]; then\n'
        '  cache_dir=""\n'
        '  while [ $# -gt 0 ]; do\n'
        '    if [ "$1" = "--write-cache-dir" ]; then cache_dir="$2"; shift 2; continue; fi\n'
        '    shift\n'
        '  done\n'
        '  printf "OK-WIDE\\n" > "$cache_dir/rendered_wide.txt"\n'
        '  printf "OK-NARROW\\n" > "$cache_dir/rendered_narrow.txt"\n'
        "fi\n",
        encoding="utf-8",
    )
    broker.chmod(broker.stat().st_mode | stat.S_IXUSR)

    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "XDG_CACHE_HOME": str(cache_root),
        "XDG_STATE_HOME": str(tmp_path / "xdg_state"),
        "FLOCK_PYTHON": "/usr/bin/python3",
        "TMUX_AI_SYNC_LAYOUT": "0",
        "MOCK_EVENTS_LOG": str(events_log),
    }

    # 0. Baseline --refresh populates cache and releases flock on exit.
    res = subprocess.run(["/usr/bin/env", "bash", str(script), "--refresh", "wide"], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert res.stdout == "OK-WIDE\n"
    assert lock_file.is_file()
    assert events_log.read_text(encoding="utf-8").splitlines() == ["status_call"]

    # Verify kernel lock was released by acquiring LOCK_EX | LOCK_NB immediately.
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        # 1. Non-blocking --bg-update skips immediately while refresh.lockfile is flock-held.
        events_log.write_text("", encoding="utf-8")
        res_bg = subprocess.run(
            ["/usr/bin/env", "bash", str(script), "--bg-update"],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert res_bg.returncode == 0, res_bg.stderr
        assert events_log.read_text(encoding="utf-8") == ""

        # 2. Fast path (`cat` when fresh) runs immediately without waiting on lock or invoking Python.
        res_fast = subprocess.run(
            ["/usr/bin/env", "bash", str(script), "wide"],
            env={**env, "FLOCK_PYTHON": "/nonexistent/python"},
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert res_fast.returncode == 0, res_fast.stderr
        assert res_fast.stdout == "OK-WIDE\n"
        assert events_log.read_text(encoding="utf-8") == ""

        # 3. Blocking --refresh waits until existing flock holder releases (no overlap!).
        events_log.write_text("", encoding="utf-8")

        def _release_after_delay() -> None:
            time.sleep(0.15)
            with open(events_log, "a", encoding="utf-8") as f:
                f.write("holder_releasing\n")
            os.close(fd)

        t = threading.Thread(target=_release_after_delay)
        t.start()
        try:
            res_wait = subprocess.run(
                ["/usr/bin/env", "bash", str(script), "--refresh", "narrow"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
        finally:
            t.join()
        fd = -1  # closed by thread
        assert res_wait.returncode == 0, res_wait.stderr
        assert res_wait.stdout == "OK-NARROW\n"
        assert events_log.read_text(encoding="utf-8").splitlines() == [
            "holder_releasing",
            "status_call",
        ]
    finally:
        if fd >= 0:
            os.close(fd)

    # 4. execvp semantics: updater owns the lock directly (same PID, no wrapper process);
    #    killing the locked updater immediately releases the kernel lock with no orphan writes.
    events_log.write_text("", encoding="utf-8")
    ready_file = tmp_path / "updater_ready.pid"
    go_file = tmp_path / "updater_go.flag"
    proc = subprocess.Popen(
        ["/usr/bin/env", "bash", str(script), "--refresh", "wide"],
        env={**env, "MOCK_READY_FILE": str(ready_file), "MOCK_GO_FILE": str(go_file)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not ready_file.is_file():
            assert time.monotonic() < deadline, "timed out waiting for updater to acquire lock"
            time.sleep(0.02)
        # Verify --do-update replaced the python wrapper via execvp (same PID as proc).
        assert int(ready_file.read_text(encoding="utf-8").strip()) == proc.pid

        # While updater is alive, lock is held (non-blocking acquire fails).
        check_fd = os.open(lock_file, os.O_RDWR)
        try:
            try:
                fcntl.flock(check_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                raise AssertionError("expected lock to be held by running updater")
            except BlockingIOError:
                pass
        finally:
            os.close(check_fd)

        # Kill the locked updater process group and poll until the kernel releases flock.
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)

    rel_fd = os.open(lock_file, os.O_RDWR)
    try:
        lock_deadline = time.monotonic() + 2.0
        while True:
            try:
                fcntl.flock(rel_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                assert time.monotonic() < lock_deadline, "timed out waiting for kernel flock release"
                time.sleep(0.02)
    finally:
        os.close(rel_fd)
    # Signal the handshake file and wait briefly to prove no surviving mock writes afterward.
    go_file.write_text("go\n", encoding="utf-8")
    time.sleep(0.15)
    assert events_log.read_text(encoding="utf-8") == ""


# ---------------------------------------------------------------------------
# Active subagent pill
# ---------------------------------------------------------------------------

_ACTIVE_DIRECTIVES = {
    "bg=colour223", "fg=colour235", "fg=colour130", "fg=colour243",
    "bright", "nobright", "bg=default", "fg=default",
}
_SUBAGENT_ROW_DIRECTIVES = _ACTIVE_DIRECTIVES | {
    f"fg={SUBAGENT_CALLER_FG}",
    f"fg={SUBAGENT_MODEL_FG}",
    f"fg={SUBAGENT_PROGRESS_FG}",
}


def _tmux_tokens(s: str) -> tuple[list[str], str]:
    """Tokenize like tmux: return (directives, visible text); fail on any other ``#x`` sequence."""
    directives: list[str] = []
    visible: list[str] = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch != "#":
            visible.append(ch)
            i += 1
            continue
        nxt = s[i + 1] if i + 1 < len(s) else ""
        if nxt == "#":
            visible.append("#")
            i += 2
        elif nxt == "[":
            end = s.index("]", i)
            directives.append(s[i + 2 : end])
            i = end + 1
        else:
            raise AssertionError(f"unescaped tmux '#{nxt}' at {i} in {s!r}")
    return directives, "".join(visible)


def _active(
    model: str = "gpt-6.2-sol",
    title: str = "Fix tmux bar",
    progress: str | None = "tool: read_file a/b.py",
    **extra: Any,
) -> dict[str, Any]:
    return {"task_id": "t-1", "role": "coder", "worker_id": "w", "model_id": model,
            "status": "running", "title": title, "latest_progress": progress, **extra}


def _split_active(line: str, base: str) -> str:
    assert line.startswith(base + PILL_GAP), line
    return line[len(base) + len(PILL_GAP):]


def test_active_pill_wide_single_subagent() -> None:
    base = render_tmux_status(_payload(), now=NOW)
    line = render_tmux_status(_payload(), now=NOW, active_subagents=[_active()])
    pill = _split_active(line, base)
    assert pill.startswith("#[bg=colour223]#[fg=colour235] #[fg=colour130]#[bright]> GPT:SOL#[nobright]")
    assert pill.endswith(" " + PILL_END)
    assert pill.endswith("#[bg=default]#[fg=default]#[nobright]")
    directives, visible = _tmux_tokens(pill)
    assert set(directives) <= _ACTIVE_DIRECTIVES
    assert visible == " > GPT:SOL | Fix tmux bar: tool: read_file a/b.py "
    assert strip_tmux_tags(pill) == visible
    # The quota pills before it are untouched.
    assert _pills(line)[:-1] == _pills(base)


def test_active_pill_wide_truncates_and_omits_missing_progress() -> None:
    a = _active(title="Implement the brand new router quota fallback", progress="tool: run_command pytest -q tests/test_tmux_status.py")
    pill = _split_active(render_tmux_status(_payload(), now=NOW, active_subagents=[a]), render_tmux_status(_payload(), now=NOW))
    _, visible = _tmux_tokens(pill)
    assert visible.startswith(" > GPT:SOL | ")
    title_part, prog_part = visible[len(" > GPT:SOL | "):-1].split(": ", 1)
    assert len(title_part) <= 20 and title_part.endswith("..")
    assert len(prog_part) <= 24 and prog_part.endswith("..")
    assert visible.isascii()

    for prog in (None, ""):
        pill = _split_active(
            render_tmux_status(_payload(), now=NOW, active_subagents=[_active(progress=prog)]),
            render_tmux_status(_payload(), now=NOW),
        )
        assert _tmux_tokens(pill)[1] == " > GPT:SOL | Fix tmux bar "


def test_active_pill_multiple_subagents_wide_and_narrow() -> None:
    actives = [
        _active(model="claude-opus-5-5-high", title="Review patch", progress="tool: Bash pytest"),
        _active(model="gemini-4-neon-high", title="Other task", progress="cmd: ls"),
    ]
    wide, narrow = render_tmux_pair(_payload(), now=NOW, active_subagents=actives)
    base_w, base_n = render_tmux_pair(_payload(), now=NOW)
    pill_w = _split_active(wide, base_w)
    pill_n = _split_active(narrow, base_n)
    assert pill_w.startswith("#[bg=colour223]#[fg=colour235] #[fg=colour130]#[bright]>2 Opus:高#[nobright]")
    assert _tmux_tokens(pill_w)[1] == " >2 Opus:高 | Review patch: tool: Bash pytest "
    # Narrow keeps title (<=14) and compact progress (<=14) even when n > 1.
    assert _tmux_tokens(pill_n)[1] == " >2 Opus:高 Review patch: tool: Bash p.. "
    assert pill_n.endswith(PILL_END)
    assert "gemini-4-neon-high" not in wide
    actives.append(_active(model="m3"))
    assert _tmux_tokens(_split_active(render_tmux_status(_payload(), narrow=True, now=NOW, active_subagents=actives), base_n))[1] == " >3 Opus:高 Review patch: tool: Bash p.. "
    actives[0] = _active(model="claude-opus-5-5-high", title="Review patch", progress=None)
    assert _tmux_tokens(_split_active(render_tmux_status(_payload(), narrow=True, now=NOW, active_subagents=actives), base_n))[1] == " >3 Opus:高 Review patch "


def test_active_pill_narrow_single_subagent() -> None:
    base_n = render_tmux_status(_payload(), narrow=True, now=NOW)
    line = render_tmux_status(
        _payload(), narrow=True, now=NOW,
        active_subagents=[_active(model="gemini-4-neon-high", title="Refactor the router module")],
    )
    pill = _split_active(line, base_n)
    assert pill.startswith("#[bg=colour223]#[fg=colour235] #[fg=colour130]#[bright]> Neon:高#[nobright]")
    visible = _tmux_tokens(pill)[1]
    assert visible == " > Neon:高 Refactor the..: tool: read_f.. "
    title_part, prog_part = visible[len(" > Neon:高 "):-1].split(": ", 1)
    assert len(title_part) <= 14 and len(prog_part) <= 14
    # Progress omitted cleanly when absent.
    for prog in (None, ""):
        no_prog = render_tmux_status(
            _payload(), narrow=True, now=NOW,
            active_subagents=[_active(model="gemini-4-neon-high", title="Short", progress=prog)],
        )
        assert _tmux_tokens(_split_active(no_prog, base_n))[1] == " > Neon:高 Short "


def test_active_pill_escapes_tmux_directives_in_untrusted_text() -> None:
    evil = _active(
        model="evil#[fg=red]",
        title="#(rm -rf ~)",
        progress="x #{pane_id} ##[bg=red] ###[",
    )
    for narrow in (False, True):
        base = render_tmux_status(_payload(), narrow=narrow, now=NOW)
        pill = _split_active(render_tmux_status(_payload(), narrow=narrow, now=NOW, active_subagents=[evil]), base)
        directives, visible = _tmux_tokens(pill)  # raises on any unescaped '#'
        assert set(directives) <= _ACTIVE_DIRECTIVES
        assert "evil##[fg=red]" in pill
        assert "fg=red" not in directives and "bg=red" not in directives
        assert visible.startswith(" > evil#[fg=red]")
    wide_pill = _split_active(
        render_tmux_status(_payload(), now=NOW, active_subagents=[evil]), render_tmux_status(_payload(), now=NOW)
    )
    assert "##(rm -rf ~)" in wide_pill
    assert "##{pane_id}" in wide_pill


def test_escape_tmux_is_idempotent_and_even() -> None:
    assert escape_tmux("a#[b]") == "a##[b]"
    assert escape_tmux("##") == "##"
    assert escape_tmux("###{x}") == "####{x}"
    assert escape_tmux(None) == ""
    for s in ("#[fg=red]", "##[x", "a#b##c###d", "#"):
        once = escape_tmux(s)
        assert escape_tmux(once) == once
        assert all(len(run) % 2 == 0 for run in re.findall(r"#+", once))


def test_active_pill_omitted_when_empty_or_none() -> None:
    for narrow in (False, True):
        base = render_tmux_status(_payload(), narrow=narrow, now=NOW)
        assert render_tmux_status(_payload(), narrow=narrow, now=NOW, active_subagents=None) == base
        assert render_tmux_status(_payload(), narrow=narrow, now=NOW, active_subagents=[]) == base
        assert "colour223" not in base
    assert render_tmux_pair(_payload(), now=NOW, active_subagents=[]) == render_tmux_pair(_payload(), now=NOW)
    # Empty payload + active subagent still renders the pill after the placeholder.
    line = render_tmux_status({}, now=NOW, active_subagents=[_active()])
    assert line.startswith("#[fg=colour243]AI usage: no workers#[fg=default]" + PILL_GAP + "#[bg=colour223]")


# --- collect_active_subagents ----------------------------------------------


def _make_state(state_dir: Path) -> Path:
    from agent_broker.db import BrokerDB

    BrokerDB(state_dir / "state.db")
    (state_dir / "logs").mkdir(parents=True, exist_ok=True)
    return state_dir / "state.db"


def _insert_attempt(
    db_path: Path,
    *,
    task_id: str,
    attempt_id: str,
    status: str,
    model_id: str,
    started_at: float,
    prompt: str,
    role: str = "coder",
    worker_id: str = "worker_x",
    turn_id: int = 1,
    workdir: str = "/r",
    title: str | None = None,
    caller: str | None = None,
) -> None:
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT OR IGNORE INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, "
            "title, caller, created_at, updated_at) VALUES (?, ?, 'worktree', '/r', ?, 'main', 'abc', ?, ?, ?, ?)",
            (task_id, role, workdir, title, caller, started_at, started_at),
        )
        conn.execute(
            "INSERT OR IGNORE INTO turns(task_id, turn_id, prompt, status, active_attempt_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, turn_id, prompt, status, attempt_id, started_at),
        )
        conn.execute(
            "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, "
            "quota_scope_id, model_id, pool_name, tier_name, config_generation, runner_pid, runner_start_time, "
            "lease_expires_at, started_at) VALUES (?, ?, ?, ?, ?, 'acc', 'agy', 'scope', ?, 'pool', 'tier', 1, 1, "
            "'0', ?, ?)",
            (attempt_id, task_id, turn_id, status, worker_id, model_id, started_at + 600, started_at),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_two_active(state_dir: Path) -> None:
    db_path = _make_state(state_dir)
    logs = state_dir / "logs"
    _insert_attempt(db_path, task_id="t-run1", attempt_id="a-run1", status="running",
                    model_id="gemini-4-neon-high", started_at=100.0, prompt="# Fix #42 tmux status\nmore details")
    (logs / "t-run1_t1_a-run1.log").write_text(
        json.dumps({"event": "init", "init": {"model": "gemini-4-neon-high"}}) + "\n"
        + json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE",
                                                              "tool_name": "read_file",
                                                              "tool_args": {"Path": "/repo/src/app.py"}}}) + "\n",
        encoding="utf-8",
    )
    (logs / "t-run1_t1_a-run1.err.log").write_text("noise\n", encoding="utf-8")

    _insert_attempt(db_path, task_id="t-start2", attempt_id="a-start2", status="starting",
                    model_id="claude-opus-5-5-high", started_at=200.0, prompt="Review #[fg=red] patch",
                    role="reviewer")
    # Only logs of an *older* attempt / turn exist for this starting attempt: they must be ignored.
    (logs / "t-start2_t1_a-older.log").write_text(
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "echo stale"}}]}}) + "\n",
        encoding="utf-8",
    )
    (logs / "t-start2_t0_a-turn0.log").write_text(json.dumps({"type": "thread.started"}) + "\n", encoding="utf-8")
    err = logs / "t-start2_t1_a-older.err.log"
    err.write_text(json.dumps({"type": "result", "is_error": True}) + "\n", encoding="utf-8")
    os.utime(err, (time.time() + 60, time.time() + 60))

    _insert_attempt(db_path, task_id="t-done3", attempt_id="a-done3", status="completed",
                    model_id="gpt-6.2-sol", started_at=50.0, prompt="Finished task")


def test_collect_active_subagents_reads_db_and_logs(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    _seed_two_active(state_dir)
    active = collect_active_subagents(state_dir)
    assert [a["task_id"] for a in active] == ["t-run1", "t-start2"]  # started_at ASC, completed excluded

    first, second = active
    assert first["model_id"] == "gemini-4-neon-high"
    assert first["driver"] == "agy"
    assert first["role"] == "coder"
    assert first["worker_id"] == "worker_x"
    assert first["status"] == "running"
    assert first["title"] == "Fix ##42 tmux status"  # '#' escaped for tmux
    assert first["latest_progress"] == "tool: read_file src/app.py"

    assert second["model_id"] == "claude-opus-5-5-high"
    assert second["driver"] == "agy"
    assert second["role"] == "reviewer"
    assert second["status"] == "starting"
    assert second["title"] == "Review ##[fg=red] patch"
    assert second["latest_progress"] is None  # never a prior attempt's stale progress

    wide = render_tmux_status(_payload(), now=NOW, active_subagents=active)
    pill = _split_active(wide, render_tmux_status(_payload(), now=NOW))
    directives, visible = _tmux_tokens(pill)
    assert set(directives) <= _ACTIVE_DIRECTIVES
    # latest_progress is clipped to 24 visible chars with an ASCII ".." in the pill.
    assert visible == " >2 Neon:高 | Fix #42 tmux status: tool: read_file src/ap.. "


def test_collect_active_subagents_reads_only_exact_attempt_log(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = _make_state(state_dir)
    logs = state_dir / "logs"
    # Retry on turn 2: previous turn's / attempt's logs exist (newer mtime), current one not yet.
    _insert_attempt(db_path, task_id="t-retry", attempt_id="a-new", status="starting",
                    model_id="gpt-6.2-sol", started_at=10.0, prompt="Retry task", turn_id=2)
    prior = json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": "echo old"}}]}}) + "\n"
    future = time.time() + 120
    for name in ("t-retry_t1_a-prev.log", "t-retry_t2_a-failed.log", "t-retry_t2_a-new.err.log"):
        (logs / name).write_text(prior, encoding="utf-8")
        os.utime(logs / name, (future, future))
    active = collect_active_subagents(state_dir)
    assert len(active) == 1 and active[0]["latest_progress"] is None
    assert active[0]["turn_id"] == 2

    # Once the attempt's own stdout log appears it is used (and tmux-escaped).
    (logs / "t-retry_t2_a-new.log").write_text(
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "echo #[bg=red]"}}]}}) + "\n",
        encoding="utf-8",
    )
    assert collect_active_subagents(state_dir)[0]["latest_progress"] == "tool: Bash echo ##[bg=red]"


def test_collect_active_subagents_cancelling_and_title_length(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = _make_state(state_dir)
    _insert_attempt(db_path, task_id="t-can1", attempt_id="a-can1", status="cancelling",
                    model_id="gpt-6.2-sol", started_at=10.0, prompt="A" * 80)
    active = collect_active_subagents(state_dir)
    assert len(active) == 1
    assert active[0]["status"] == "cancelling"
    assert active[0]["latest_progress"] is None  # no log at all
    assert 24 < len(active[0]["title"]) <= 48
    assert active[0]["title"].endswith("..")


def test_collect_active_subagents_safe_when_missing_or_corrupt(tmp_path: Path) -> None:
    assert collect_active_subagents(tmp_path / "does-not-exist") == []
    assert not (tmp_path / "does-not-exist").exists()
    empty = tmp_path / "empty"
    empty.mkdir()
    assert collect_active_subagents(empty) == []
    assert not (empty / "state.db").exists()
    corrupt = tmp_path / "corrupt"
    corrupt.mkdir()
    (corrupt / "state.db").write_bytes(b"this is not a sqlite database at all" * 10)
    assert collect_active_subagents(corrupt) == []
    nodb_schema = tmp_path / "noschema"
    nodb_schema.mkdir()
    import sqlite3

    sqlite3.connect(str(nodb_schema / "state.db")).close()
    assert collect_active_subagents(nodb_schema) == []


def test_write_tmux_cache_files_has_active_marker(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    write_tmux_cache_files(cache_dir, "W", "N", has_active=True)
    marker = cache_dir / "has_active"
    assert marker.is_file() and marker.read_bytes() == b""
    write_tmux_cache_files(cache_dir, "W", "N", has_active=True)
    assert marker.is_file()
    write_tmux_cache_files(cache_dir, "W", "N", has_active=False)
    assert not marker.exists()
    write_tmux_cache_files(cache_dir, "W", "N")
    assert not marker.exists()
    assert sorted(x.name for x in cache_dir.iterdir()) == [
        "active_count.txt",
        "rendered_narrow.txt",
        "rendered_wide.txt",
        "subagent_total.txt",
        "wide_width.txt",
    ]


def test_cli_tmux_status_with_state_dir_writes_separate_subagent_rows(
    cli_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "BrokerService", _no_service)
    state_dir = tmp_path / "state"
    _seed_two_active(state_dir)
    cache_dir = tmp_path / "cache"
    missing_claude = str(tmp_path / "no_such_rate_limits.json")
    common = ["tmux-status", "--from-json", str(cli_env), "--claude-cache", missing_claude,
              "--write-cache-dir", str(cache_dir)]

    # Default: quota row stays clean (dedicated to AI quota pills) while per-subagent rows are cached separately.
    assert cli.main([*common, "--state-dir", str(state_dir)]) == 0
    out = capsys.readouterr().out
    active = collect_active_subagents(state_dir)
    wide, narrow = render_tmux_pair(_payload(), now=NOW)
    sub_wide = render_subagent_rows(active, narrow=False)
    sub_narrow = render_subagent_rows(active, narrow=True)
    assert out == wide + "\n"
    assert "colour223" not in out
    assert (cache_dir / "rendered_wide.txt").read_text(encoding="utf-8") == wide + "\n"
    assert (cache_dir / "rendered_narrow.txt").read_text(encoding="utf-8") == narrow + "\n"
    assert (cache_dir / "active_count.txt").read_text(encoding="utf-8") == "2\n"
    assert (cache_dir / "has_active").is_file()
    for idx in range(2):
        assert (cache_dir / f"subagent_{idx}_wide.txt").read_text(encoding="utf-8") == sub_wide[idx] + "\n"
        assert (cache_dir / f"subagent_{idx}_narrow.txt").read_text(encoding="utf-8") == sub_narrow[idx] + "\n"

    # --show-subagents prints active subagent rows one per line (wide and narrow).
    assert cli.main([*common, "--state-dir", str(state_dir), "--show-subagents"]) == 0
    assert capsys.readouterr().out == "\n".join(sub_wide) + "\n"
    assert cli.main([*common, "--state-dir", str(state_dir), "--show-subagents", "--narrow"]) == 0
    assert capsys.readouterr().out == "\n".join(sub_narrow) + "\n"

    # --inline-active preserves legacy inline pill behavior on the quota row.
    assert cli.main([*common, "--state-dir", str(state_dir), "--inline-active"]) == 0
    inline_out = capsys.readouterr().out
    inline_wide, _ = render_tmux_pair(_payload(), now=NOW, active_subagents=active)
    assert inline_out == inline_wide + "\n"
    assert "#[bg=colour223]" in inline_out
    assert "Neon:高" in inline_out

    assert cli.main([*common, "--state-dir", str(state_dir), "--narrow", "--quiet"]) == 0
    assert capsys.readouterr().out == ""

    # --no-active: quota-only rendering, marker removed, active_count reset to 0, subagent files cleaned.
    assert cli.main([*common, "--state-dir", str(state_dir), "--no-active"]) == 0
    assert capsys.readouterr().out == wide + "\n"
    assert not (cache_dir / "has_active").exists()
    assert (cache_dir / "active_count.txt").read_text(encoding="utf-8") == "0\n"
    assert list(cache_dir.glob("subagent_*_*.txt")) == []

    # Subagents complete -> subagent rows disappear and active_count resets to 0.
    assert cli.main([*common, "--state-dir", str(state_dir), "--quiet"]) == 0
    assert (cache_dir / "active_count.txt").read_text(encoding="utf-8") == "2\n"

    import sqlite3

    conn = sqlite3.connect(str(state_dir / "state.db"))
    conn.execute("UPDATE attempts SET status='completed'")
    conn.commit()
    conn.close()
    assert cli.main([*common, "--state-dir", str(state_dir)]) == 0
    out = capsys.readouterr().out
    assert out == wide + "\n"
    assert "colour223" not in out
    assert not (cache_dir / "has_active").exists()
    assert (cache_dir / "active_count.txt").read_text(encoding="utf-8") == "0\n"
    assert list(cache_dir.glob("subagent_*_*.txt")) == []


def test_cli_tmux_status_default_state_dir_from_env(
    cli_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "BrokerService", _no_service)
    state_dir = tmp_path / "env_state"
    _seed_two_active(state_dir)
    monkeypatch.setenv("AGENT_BROKER_STATE_DIR", str(state_dir))
    assert (
        cli.main(["tmux-status", "--from-json", str(cli_env), "--claude-cache", str(tmp_path / "x.json"), "--show-subagents"])
        == 0
    )
    out = capsys.readouterr().out
    assert "1/2 999m Neon:高:code r " in strip_tmux_tags(out)
    assert "Neon:高:code" in out
    assert "2/2 999m AGY:Opus:高:revi r " in strip_tmux_tags(out)
    assert "AGY:Opus:高:revi" in out
    assert "subagt" not in strip_tmux_tags(out)
    assert (
        cli.main(["tmux-status", "--from-json", str(cli_env), "--claude-cache", str(tmp_path / "x.json"), "--inline-active"])
        == 0
    )
    assert ">2 Neon:高" in capsys.readouterr().out


def test_script_active_marker_shortens_render_ttl(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parent.parent / "scripts" / "tmux-ai-usage"
    text = script.read_text(encoding="utf-8")
    assert "ACTIVE_RENDER_TTL=3" in text
    assert "REFRESH_TTL=180" in text

    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    cache = tmp_path / "xdg_cache" / "agent-broker-tmux"
    cache.mkdir(parents=True)
    events_log = tmp_path / "events.log"
    events_log.write_text("", encoding="utf-8")
    broker = bin_dir / "agent-broker"
    broker.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >> "${MOCK_EVENTS_LOG}"\n'
        'if [ "$1" = "status" ]; then echo \'{"workers":[]}\'; exit 0; fi\n'
        'printf "NEW-WIDE\\n" > "$MOCK_CACHE/rendered_wide.txt"\n'
        'printf "NEW-NARROW\\n" > "$MOCK_CACHE/rendered_narrow.txt"\n',
        encoding="utf-8",
    )
    broker.chmod(broker.stat().st_mode | stat.S_IXUSR)
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "XDG_CACHE_HOME": str(tmp_path / "xdg_cache"),
        "XDG_STATE_HOME": str(tmp_path / "xdg_state"),
        "FLOCK_PYTHON": "/usr/bin/python3",
        "TMUX_AI_SYNC_LAYOUT": "0",
        "MOCK_EVENTS_LOG": str(events_log),
        "MOCK_CACHE": str(cache),
    }

    def _prime(active: bool) -> None:
        now = time.time()
        (cache / "status.json").write_text('{"workers":[]}\n', encoding="utf-8")
        (cache / "last_refresh").write_text("", encoding="utf-8")
        for name in ("rendered_wide.txt", "rendered_narrow.txt"):
            (cache / name).write_text("OLD\n", encoding="utf-8")
            os.utime(cache / name, (now - 5, now - 5))  # older than 3s, younger than 60s
        marker = cache / "has_active"
        if active:
            marker.write_text("", encoding="utf-8")
        elif marker.exists():
            marker.unlink()
        events_log.write_text("", encoding="utf-8")

    # No active subagent: a 5s-old render is still fresh (RENDER_TTL=60) -> no update.
    _prime(active=False)
    res = subprocess.run(["/usr/bin/env", "bash", str(script), "wide"], env=env, capture_output=True, text=True, timeout=5)
    assert res.returncode == 0, res.stderr
    assert res.stdout == "OLD\n"
    time.sleep(0.5)
    assert events_log.read_text(encoding="utf-8") == ""

    # Active subagent marker: same 5s-old render is stale (ACTIVE_RENDER_TTL=3) -> local re-render only.
    # STATE_DIR matches BrokerService: $AGENT_BROKER_STATE_DIR, else $HOME/.local/state/agent-broker
    # (XDG_STATE_HOME is deliberately ignored).
    custom_state = tmp_path / "custom_state"
    for extra_env, expected_state in (
        ({}, tmp_path / ".local" / "state" / "agent-broker"),
        ({"AGENT_BROKER_STATE_DIR": str(custom_state)}, custom_state),
    ):
        _prime(active=True)
        res = subprocess.run(
            ["/usr/bin/env", "bash", str(script), "wide"],
            env={**env, **extra_env}, capture_output=True, text=True, timeout=5,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout == "OLD\n"  # fast path still prints the cache immediately
        deadline = time.monotonic() + 5.0
        while "tmux-status" not in events_log.read_text(encoding="utf-8"):
            assert time.monotonic() < deadline, "background re-render did not run"
            time.sleep(0.05)
        time.sleep(0.3)  # let the background updater finish and release its lock
        calls = events_log.read_text(encoding="utf-8").splitlines()
        assert not any(c.startswith("status") for c in calls)  # no quota probe / status call
        tmux_call = next(c for c in calls if c.startswith("tmux-status"))
        assert f"--state-dir {expected_state} " in tmux_call
        assert "xdg_state" not in tmux_call
        assert f"--write-cache-dir {cache}" in tmux_call


# ---------------------------------------------------------------------------
# Dedicated per-subagent rows & dynamic tmux layout
# ---------------------------------------------------------------------------


def test_render_subagent_row_wide_and_narrow_formatting_and_limits() -> None:
    assert ROLE_SHORT == {
        "implement": "作业",
        "explore": "调研",
        "review": "审核",
        "code_review": "审核",
        "plan_review": "审核",
        "test": "测试",
        "planner": "计划",
    }

    # Exact target format: expanded caller only (no "-{title}" suffix, no live tool progress).
    exact = _active(
        caller="W5:mcp(Neon)",
        model="gemini-4-neon-high",
        role="implement",
        title="優化子代理狀態欄",
        progress="tool: edit_file tmux_status.py",
    )
    row_exact = render_subagent_row(exact, narrow=False)
    assert row_exact.startswith(
        "#[bg=colour223]#[fg=colour235]"
        "#[fg=colour89]#[bright]Neon:高:作业#[nobright]#[fg=colour235] "
        "#[fg=colour24]W5:mcp(Neon)#[fg=colour235]"
    )
    assert "edit_file" not in row_exact
    assert "優化子代理狀態欄" not in row_exact
    assert row_exact.endswith(" " + PILL_END)
    directives_ex, vis_ex = _tmux_tokens(row_exact)
    assert set(directives_ex) <= _SUBAGENT_ROW_DIRECTIVES
    assert vis_ex == "Neon:高:作业 W5:mcp(Neon) "

    # Without caller -> falls back to plain "{title}" (still omitting progress); without role -> plain "{model}".
    no_caller = _active(
        model="gemini-4-neon-high",
        role="implement",
        title="Fix bug",
        progress="tool: run_command pytest -v",
    )
    assert _tmux_tokens(render_subagent_row(no_caller, narrow=False))[1] == (
        "Neon:高:作业 Fix bug "
    )
    no_role = _active(model="gemini-4-neon-high", role="", title="Fix bug", progress="cmd: git status")
    assert _tmux_tokens(render_subagent_row(no_role, narrow=False))[1] == (
        "Neon:高 Fix bug "
    )

    # Wide and narrow give full budget to caller (no truncation for realistic long conversation topic + step).
    long_caller = "W1:採樣層 / Issue 030 T4 s100 cross-machine recut"
    sub = _active(
        caller=long_caller,
        model="MiniMax-M4",
        driver="minimax",
        effort="high",
        role="implement",
        title="Issue 030 T4 s100 cross-machine recut & digest",
        progress="tool: Bash until grep -q 'drill rc=' /tmp/t030_t4_logs/drill.log",
    )

    wide = render_subagent_row(sub, narrow=False, index=1, total=4)
    assert wide.endswith(" " + PILL_END)
    directives_w, vis_w = _tmux_tokens(wide)
    assert set(directives_w) <= _SUBAGENT_ROW_DIRECTIVES
    assert vis_w == f"1/4 MNMX:M4:高:作业 {long_caller} "
    assert "digest" not in vis_w
    assert "Bash" not in vis_w

    # Narrow gives all remaining columns (within <= 88 cols) to caller.
    narrow = render_subagent_row(sub, narrow=True, index=1, total=4)
    assert narrow.endswith(" " + PILL_END)
    directives_n, vis_n = _tmux_tokens(narrow)
    assert set(directives_n) <= _SUBAGENT_ROW_DIRECTIVES
    assert vis_n == f"1/4 MNMX:M4:高:作业 {long_caller} "
    assert visible_width(narrow) <= 88

    # Over-budget wide caller (> 96 cols) clips cleanly with "..".
    very_long_wide = render_subagent_row(
        _active(caller="W1:" + "A" * 120, model="gemini-4-neon-high", role="review"),
        narrow=False,
    )
    _, vis_vlw = _tmux_tokens(very_long_wide)
    assert vis_vlw.endswith(".. ")
    assert _display_width(vis_vlw.split(" ", 1)[1].rstrip()) <= 96

    # Worst-case narrow row (very long caller/model/role/title/progress + overflow count) still fits <= 88 columns.
    huge = _active(
        caller="W99:" + "C" * 100,
        model="m" * 60,
        role="implement",
        title="T" * 80,
        progress="tool: " + "P" * 120,
    )
    narrow_huge = render_subagent_row(huge, narrow=True, extra_count=12)
    assert visible_width(narrow_huge) <= 88
    assert "#[fg=colour130]#[bright](+12)#[nobright]#[fg=colour235]" in narrow_huge
    assert strip_tmux_tags(narrow_huge).startswith("mmm")
    assert ":作业" in strip_tmux_tags(narrow_huge)
    assert "TTT" not in strip_tmux_tags(narrow_huge)
    assert "PPP" not in strip_tmux_tags(narrow_huge)
    assert narrow_huge.endswith(" " + PILL_END)

    # Progress is never shown regardless of value.
    for prog in (None, "", "tool: ", "tool: Bash ls"):
        w_no = render_subagent_row(_active(role="explore", progress=prog), narrow=False)
        assert _tmux_tokens(w_no)[1] == "GPT:SOL:调研 Fix tmux bar "
        n_no = render_subagent_row(_active(role="explore", progress=prog), narrow=True)
        assert _tmux_tokens(n_no)[1] == "GPT:SOL:调研 Fix tmux bar "

    # Provider prefix applies to multi-provider Claude (AGY / CLD) and compact GPT / MNMX / KIMI labels;
    # Gemini Neon/Argon & tier suffixes use compact Simplified Chinese :低/:中/:高/:极高/:最高.
    for raw_m, drv, short_m in (
        ("claude-opus-5-5", None, "Opus"),
        ("claude-opus-5-5", "claude", "CLD:Opus"),
        ("claude-opus-5-5-high", "agy", "AGY:Opus:高"),
        ("claude-opus-5-5-medium", "agy", "AGY:Opus:中"),
        ("claude-opus-5-5-low", "agy", "AGY:Opus:低"),
        ("claude-sonnet-5-5-high", "claude", "CLD:Sonnet:高"),
        ("claude-haiku-5-5", "agy", "AGY:Haiku"),
        ("gemini-4-neon-high", "agy", "Neon:高"),
        ("gemini-4-neon-medium", "agy", "Neon:中"),
        ("gemini-4-neon-low", "agy", "Neon:低"),
        ("gemini-4-neon", "agy", "Neon"),
        ("gemini-4-argon-high", "agy", "Argon:高"),
        ("gemini-4-argon", "agy", "Argon"),
        ("gpt-6.2-sol", "codex", "GPT:SOL"),
        ("MiniMax-M4", "minimax", "MNMX:M4"),
        ("kimi-for-coding", "kimi", "KIMI:CODE"),
    ):
        row_cl = render_subagent_row(
            _active(model=raw_m, driver=drv, role="implement", title="Build", progress=None),
            index=1,
            total=5,
        )
        assert _tmux_tokens(row_cl)[1] == f"1/5 {short_m}:作业 Build "

    # Overflow badge (+N) rendered in bold colour130 when extra_count > 0.
    w_extra = render_subagent_row(_active(role="test", progress=None), narrow=False, extra_count=2)
    assert "#[fg=colour130]#[bright](+2)#[nobright]#[fg=colour235]" in w_extra
    assert _tmux_tokens(w_extra)[1] == "GPT:SOL:测试 Fix tmux bar (+2) "

    # Elapsed runtime rendered as 3-digit right-aligned minutes (  0m..999m).
    for delta_s, expected_m in (
        (-30, "  0m"),
        (45, "  0m"),
        (5 * 60, "  5m"),
        (12 * 60 + 20, " 12m"),
        (180 * 60, "180m"),
        (1500 * 60, "999m"),
    ):
        row_t = render_subagent_row(
            _active(model="claude-opus-5-5-high", driver="agy", role="implement", title="Build", progress=None, started_at=NOW - delta_s),
            index=1,
            total=3,
            now=NOW,
        )
        directives_t, vis_t = _tmux_tokens(row_t)
        assert set(directives_t) <= _SUBAGENT_ROW_DIRECTIVES
        assert vis_t == f"1/3 {expected_m} AGY:Opus:高:作业 Build "

    huge_timed = render_subagent_row(
        _active(caller="W99:" + "C" * 30, model="m" * 40, role="implement", title="T" * 60, progress="tool: " + "P" * 80, started_at=NOW - 999999),
        narrow=True,
        index=1,
        total=12,
        now=NOW,
    )
    assert visible_width(huge_timed) <= 88
    assert strip_tmux_tags(huge_timed).startswith("1/12 999m ")


def test_render_subagent_row_escapes_tmux_and_strips_ansi() -> None:
    evil = _active(
        caller="W1:#[bg=red]mcp\x1b[31m",
        model="\x1b[31mevil#[fg=red]\x1b[0m",
        role="code\x1b]0;pwn\x07r#1",
        title="#(rm -rf ~)\nnextline",
        progress="tool: x #{pane_id} ##[bg=red] ###[ \x1b[1mbold\x1b[0m",
    )
    evil_no_caller = _active(
        caller=None,
        model="\x1b[31mevil#[fg=red]\x1b[0m",
        role="code\x1b]0;pwn\x07r#1",
        title="#(rm -rf ~)\nnextline",
        progress="tool: x #{pane_id}",
    )
    for narrow in (False, True):
        row = render_subagent_row(evil, narrow=narrow)
        directives, vis = _tmux_tokens(row)  # raises on any unescaped '#'
        assert set(directives) <= _SUBAGENT_ROW_DIRECTIVES
        assert "\x1b" not in row and "\n" not in row and "\x07" not in row
        assert "fg=red" not in directives and "bg=red" not in directives
        assert "evil##[fg=red]" in row
        assert "W1:##[bg=red]mcp" in row
        assert vis.startswith("evil#[fg=red]:")
        assert "W1:#[bg=red]" in vis
        assert row.endswith(" " + PILL_END)

        row_fb = render_subagent_row(evil_no_caller, narrow=narrow)
        directives_fb, _ = _tmux_tokens(row_fb)
        assert set(directives_fb) <= _SUBAGENT_ROW_DIRECTIVES
        assert "##(rm -rf ~)" in row_fb
        assert row_fb.endswith(" " + PILL_END)


def test_render_subagent_rows_counts_and_overflow() -> None:
    assert MAX_SUBAGENT_LINES == 3
    assert render_subagent_rows(None) == []
    assert render_subagent_rows([]) == []

    subs = [
        _active(
            caller=f"W{i}:mcp",
            model=f"model-{i}",
            role="implement",
            title=f"Task {i}",
            progress=f"tool: step {i}",
        )
        for i in range(5)
    ]

    for count in (1, 2, 3):
        rows_w = render_subagent_rows(subs[:count], narrow=False)
        rows_n = render_subagent_rows(subs[:count], narrow=True)
        assert len(rows_w) == count
        assert len(rows_n) == count
        for idx in range(count):
            expected_vis = f"{idx + 1}/{count} model-{idx}:作业 W{idx}:mcp "
            assert _tmux_tokens(rows_w[idx])[1] == expected_vis
            assert _tmux_tokens(rows_n[idx])[1] == expected_vis
            assert "(+" not in rows_w[idx]
            assert "(+" not in rows_n[idx]

    # 5 active subagents -> 3 rows showing 1/5, 2/5, 3/5.
    rows5_w = render_subagent_rows(subs, narrow=False)
    rows5_n = render_subagent_rows(subs, narrow=True)
    assert len(rows5_w) == 3
    assert len(rows5_n) == 3
    for idx in range(3):
        expected_vis = f"{idx + 1}/5 model-{idx}:作业 W{idx}:mcp "
        assert f"#[fg=colour130]#[bright]{idx + 1}/5#[nobright]" in rows5_w[idx]
        assert _tmux_tokens(rows5_w[idx])[1] == expected_vis
        assert _tmux_tokens(rows5_n[idx])[1] == expected_vis
    assert "model-3" not in "".join(rows5_w)
    assert "model-4" not in "".join(rows5_w)


def test_write_tmux_cache_files_subagent_rows_and_stale_cleanup(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    # Seed a stray stale file to ensure glob cleanup removes it too.
    (cache_dir / "subagent_9_wide.txt").write_text("STALE\n", encoding="utf-8")

    # 2 active subagents
    write_tmux_cache_files(
        cache_dir,
        "QW",
        "QN",
        subagent_rows_wide=["W0", "W1"],
        subagent_rows_narrow=["N0", "N1"],
    )
    assert (cache_dir / "active_count.txt").read_text(encoding="utf-8") == "2\n"
    assert (cache_dir / "has_active").is_file()
    assert (cache_dir / "subagent_0_wide.txt").read_text(encoding="utf-8") == "W0\n"
    assert (cache_dir / "subagent_0_narrow.txt").read_text(encoding="utf-8") == "N0\n"
    assert (cache_dir / "subagent_1_wide.txt").read_text(encoding="utf-8") == "W1\n"
    assert (cache_dir / "subagent_1_narrow.txt").read_text(encoding="utf-8") == "N1\n"
    assert not (cache_dir / "subagent_9_wide.txt").exists()

    # Shrink 2 -> 1: subagent_1_* removed
    write_tmux_cache_files(
        cache_dir,
        "QW",
        "QN",
        subagent_rows_wide=["W0-new"],
        subagent_rows_narrow=["N0-new"],
    )
    assert (cache_dir / "active_count.txt").read_text(encoding="utf-8") == "1\n"
    assert (cache_dir / "has_active").is_file()
    assert (cache_dir / "subagent_0_wide.txt").read_text(encoding="utf-8") == "W0-new\n"
    assert (cache_dir / "subagent_0_narrow.txt").read_text(encoding="utf-8") == "N0-new\n"
    assert not (cache_dir / "subagent_1_wide.txt").exists()
    assert not (cache_dir / "subagent_1_narrow.txt").exists()

    # Shrink 1 -> 0: all subagent files and has_active marker removed
    write_tmux_cache_files(cache_dir, "QW", "QN", subagent_rows_wide=[], subagent_rows_narrow=[])
    assert (cache_dir / "active_count.txt").read_text(encoding="utf-8") == "0\n"
    assert not (cache_dir / "has_active").exists()
    assert list(cache_dir.glob("subagent_*_*.txt")) == []


def test_script_subagent_fast_path(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parent.parent / "scripts" / "tmux-ai-usage"
    cache = tmp_path / "xdg_cache" / "agent-broker-tmux"
    cache.mkdir(parents=True)
    (cache / "rendered_wide.txt").write_text("QUOTA-WIDE\n", encoding="utf-8")
    (cache / "subagent_0_wide.txt").write_text("SUB0-WIDE\n", encoding="utf-8")
    (cache / "subagent_0_narrow.txt").write_text("SUB0-NARROW\n", encoding="utf-8")
    (cache / "subagent_1_narrow.txt").write_text("SUB1-NARROW\n", encoding="utf-8")
    (cache / "subagent_2_wide.txt").write_text("SUB2-WIDE\n", encoding="utf-8")

    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "XDG_CACHE_HOME": str(tmp_path / "xdg_cache"),
        "FLOCK_PYTHON": "/nonexistent/python",
    }

    def _run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/usr/bin/env", "bash", str(script), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )

    assert _run("subagent", "0", "wide").stdout == "SUB0-WIDE\n"
    assert _run("subagent", "0", "narrow").stdout == "SUB0-NARROW\n"
    assert _run("subagent", "0").stdout == "SUB0-WIDE\n"
    assert _run("subagent", "0", "80").stdout == "SUB0-NARROW\n"
    assert _run("subagent", "0", "140").stdout == "SUB0-WIDE\n"
    assert _run("subagent", "1", "narrow").stdout == "SUB1-NARROW\n"
    assert _run("subagent", "2", "wide").stdout == "SUB2-WIDE\n"

    # Missing file for valid index exits 0 cleanly with empty output.
    res_missing = _run("subagent", "2", "narrow")
    assert res_missing.returncode == 0 and res_missing.stdout == ""

    # Invalid indices (out of range / non-numeric / traversal) exit 0 with empty output.
    for bad in ("3", "-1", "abc", "", "../rendered_wide"):
        res_bad = _run("subagent", bad, "wide")
        assert res_bad.returncode == 0, res_bad.stderr
        assert res_bad.stdout == ""


def test_script_sync_tmux_layout(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parent.parent / "scripts" / "tmux-ai-usage"
    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    mock_bin = tmp_path / "mock_bin"
    mock_bin.mkdir()
    cache = tmp_path / "xdg_cache" / "agent-broker-tmux"
    cache.mkdir(parents=True)
    tmux_state = tmp_path / "tmux_state"
    tmux_state.mkdir()
    tmux_log = tmp_path / "tmux_set.log"
    tmux_log.write_text("", encoding="utf-8")
    desired_count_file = tmp_path / "desired_active_count.txt"

    # Mock agent-broker writes rendered files + active_count.txt from desired_count_file.
    broker = bin_dir / "agent-broker"
    broker.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'if [ "$1" = "status" ]; then\n'
        '  echo \'{"workers":[]}\'\n'
        "  exit 0\n"
        "fi\n"
        'cache_dir=""\n'
        'while [ $# -gt 0 ]; do\n'
        '  if [ "$1" = "--write-cache-dir" ]; then cache_dir="$2"; shift 2; continue; fi\n'
        '  shift\n'
        "done\n"
        'printf "QUOTA-W\\n" > "$cache_dir/rendered_wide.txt"\n'
        'printf "QUOTA-N\\n" > "$cache_dir/rendered_narrow.txt"\n'
        'cat "$MOCK_DESIRED_COUNT" > "$cache_dir/active_count.txt"\n',
        encoding="utf-8",
    )
    broker.chmod(broker.stat().st_mode | stat.S_IXUSR)

    # Mock tmux binary supporting `list-clients`, `show -gv <opt>` and atomic chained `set -g <opt> <val> ; ...`.
    mock_tmux = mock_bin / "tmux"
    mock_tmux.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'if [ "${1:-}" = "list-clients" ]; then\n'
        '  if [ -f "$MOCK_TMUX_STATE/clients" ]; then\n'
        '    cat "$MOCK_TMUX_STATE/clients"\n'
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        'if [ "${1:-}" = "show" ] && [ "${2:-}" = "-gv" ]; then\n'
        '  key="${3:-}"\n'
        '  if [ -f "$MOCK_TMUX_STATE/$key" ]; then\n'
        '    cat "$MOCK_TMUX_STATE/$key"\n'
        "    exit 0\n"
        "  fi\n"
        "  exit 1\n"
        "fi\n"
        "# Record full argv as JSON array on one line and apply each `set -g <k> <v>`.\n"
        '/usr/bin/python3 -B -c \'\n'
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        'with open(os.environ["MOCK_TMUX_LOG"], "a", encoding="utf-8") as f:\n'
        '    f.write(json.dumps(args) + "\\n")\n'
        "state_dir = os.environ[\"MOCK_TMUX_STATE\"]\n"
        "i = 0\n"
        "while i < len(args):\n"
        '    if args[i] == ";":\n'
        "        i += 1\n"
        "        continue\n"
        '    assert args[i] == "set" and args[i + 1] == "-g", f"unexpected args: {args[i:]}"\n'
        "    k, v = args[i + 2], args[i + 3]\n"
        '    with open(os.path.join(state_dir, k), "w", encoding="utf-8") as f:\n'
        '        f.write(v + "\\n")\n'
        "    i += 4\n"
        '\' "$@"\n',
        encoding="utf-8",
    )
    mock_tmux.chmod(mock_tmux.stat().st_mode | stat.S_IXUSR)

    base_env = {
        "PATH": f"{mock_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "XDG_CACHE_HOME": str(tmp_path / "xdg_cache"),
        "FLOCK_PYTHON": "/usr/bin/python3",
        "MOCK_TMUX_STATE": str(tmux_state),
        "MOCK_TMUX_LOG": str(tmux_log),
        "MOCK_DESIRED_COUNT": str(desired_count_file),
    }

    def _run_update(count: int, extra_env: dict[str, str] | None = None) -> list[list[str]]:
        desired_count_file.write_text(f"{count}\n", encoding="utf-8")
        tmux_log.write_text("", encoding="utf-8")
        env = {**base_env, **(extra_env or {})}
        res = subprocess.run(
            ["/usr/bin/env", "bash", str(script), "--do-update", "1"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res.returncode == 0, res.stderr
        lines = [ln for ln in tmux_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        return [json.loads(ln) for ln in lines]

    def _sub_fmt(i: int, cmd: str = str(script)) -> str:
        return (
            "#[align=left range=user|ai_sub]#{?#{e|<:#{client_width},97},"
            f"#(bash {cmd} subagent {i} narrow),"
            "#{?#{e|<:#{client_width},154},"
            f"#(bash {cmd} subagent {i} wide),"
            "#{?#{e|<:#{client_width},232},"
            f"#(bash {cmd} subagent {i} wide2),"
            "#{?#{e|<:#{client_width},310},"
            f"#(bash {cmd} subagent {i} wide3),"
            f"#(bash {cmd} subagent {i} wide4)"
            "}}}}#[norange]"
        )

    quota_fmt = "#[align=left]#(~/.local/bin/tmux-ai-usage #{client_width})"
    bottom_fmt = "#[align=left]#{T:status-left}#[align=right]#{T:status-right}"

    # 1. Gracefully skips when @ai_quota_format / @ai_bottom_format are unset.
    (tmux_state / "status").write_text("2\n", encoding="utf-8")
    assert _run_update(1) == []
    assert not (cache / "applied_tmux_count.txt").exists()

    # Only one option set -> still skips cleanly.
    (tmux_state / "@ai_quota_format").write_text(quota_fmt + "\n", encoding="utf-8")
    assert _run_update(1) == []
    assert not (cache / "applied_tmux_count.txt").exists()

    # Configure both user options.
    (tmux_state / "@ai_bottom_format").write_text(bottom_fmt + "\n", encoding="utf-8")

    # 2. TMUX_AI_SYNC_LAYOUT=0 disables layout mutation.
    assert _run_update(2, extra_env={"TMUX_AI_SYNC_LAYOUT": "0"}) == []
    assert not (cache / "applied_tmux_count.txt").exists()

    # 3. k=0 -> single atomic command setting status-format[0]=quota, [1]=bottom, status=2.
    calls = _run_update(0)
    assert calls == [
        [
            "set", "-g", "status-format[0]", quota_fmt,
            ";", "set", "-g", "status-format[1]", bottom_fmt,
            ";", "set", "-g", "status", "2",
        ]
    ]
    assert (cache / "applied_tmux_count.txt").read_text(encoding="utf-8") == "0\n"
    assert (tmux_state / "status").read_text(encoding="utf-8").strip() == "2"

    # 4. Repeating k=0 with status=2 is a no-op (no tmux set invoked).
    assert _run_update(0) == []

    # 5. k=1 -> status 3
    calls = _run_update(1)
    assert calls == [
        [
            "set", "-g", "status-format[0]", _sub_fmt(0),
            ";", "set", "-g", "status-format[1]", quota_fmt,
            ";", "set", "-g", "status-format[2]", bottom_fmt,
            ";", "set", "-g", "status", "3",
        ]
    ]
    assert (cache / "applied_tmux_count.txt").read_text(encoding="utf-8") == "1\n"
    assert (tmux_state / "status").read_text(encoding="utf-8").strip() == "3"

    # 6. k=2 -> status 4
    calls = _run_update(2)
    assert calls == [
        [
            "set", "-g", "status-format[0]", _sub_fmt(0),
            ";", "set", "-g", "status-format[1]", _sub_fmt(1),
            ";", "set", "-g", "status-format[2]", quota_fmt,
            ";", "set", "-g", "status-format[3]", bottom_fmt,
            ";", "set", "-g", "status", "4",
        ]
    ]
    assert (cache / "applied_tmux_count.txt").read_text(encoding="utf-8") == "2\n"
    assert _run_update(2) == []  # unchanged -> no-op

    # Simulate tmux reload resetting status to 2 while applied_count is still 2 -> re-syncs!
    (tmux_state / "status").write_text("2\n", encoding="utf-8")
    calls = _run_update(2)
    assert len(calls) == 1
    assert calls[0][-4:] == ["set", "-g", "status", "4"]

    # 7. k=3 -> status 5
    calls = _run_update(3)
    assert calls == [
        [
            "set", "-g", "status-format[0]", _sub_fmt(0),
            ";", "set", "-g", "status-format[1]", _sub_fmt(1),
            ";", "set", "-g", "status-format[2]", _sub_fmt(2),
            ";", "set", "-g", "status-format[3]", quota_fmt,
            ";", "set", "-g", "status-format[4]", bottom_fmt,
            ";", "set", "-g", "status", "5",
        ]
    ]
    assert (cache / "applied_tmux_count.txt").read_text(encoding="utf-8") == "3\n"

    # Values > 3 are clamped to 3 (status 5 -> no-op since already at 3/status 5).
    assert _run_update(5) == []

    # 8. Collapse 3 -> 2 -> 0 -> status 2
    calls = _run_update(2)
    assert len(calls) == 1 and calls[0][-1] == "4"
    calls = _run_update(0)
    assert calls == [
        [
            "set", "-g", "status-format[0]", quota_fmt,
            ";", "set", "-g", "status-format[1]", bottom_fmt,
            ";", "set", "-g", "status", "2",
        ]
    ]
    assert (cache / "applied_tmux_count.txt").read_text(encoding="utf-8") == "0\n"
    assert (tmux_state / "status").read_text(encoding="utf-8").strip() == "2"

    # 9. Invoking wrapper from a custom install path (including spaces) uses that path, never hardcoded ~/.local/bin.
    custom_dir = tmp_path / "custom dir"
    custom_dir.mkdir()
    custom_script = custom_dir / "my-tmux-usage"
    custom_script.write_text(script.read_text(encoding="utf-8"), encoding="utf-8")
    custom_script.chmod(0o755)
    desired_count_file.write_text("1\n", encoding="utf-8")
    tmux_log.write_text("", encoding="utf-8")
    res_custom = subprocess.run(
        ["/usr/bin/env", "bash", str(custom_script), "--do-update", "1"],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_custom.returncode == 0, res_custom.stderr
    custom_calls = [json.loads(ln) for ln in tmux_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    expected_quoted = f"'{custom_script}'"
    assert custom_calls == [
        [
            "set", "-g", "status-format[0]", _sub_fmt(0, expected_quoted),
            ";", "set", "-g", "status-format[1]", quota_fmt,
            ";", "set", "-g", "status-format[2]", bottom_fmt,
            ";", "set", "-g", "status", "3",
        ]
    ]
    assert "~/.local/bin/tmux-ai-usage" not in custom_calls[0][3]


def test_render_subagent_row_cjk_display_width_budget() -> None:
    assert _char_width("中") == 2
    assert _char_width("Ａ") == 2
    assert _char_width("a") == 1
    assert _char_width("\u0301") == 0
    assert _display_width("中文a\u0301") == 5
    clipped = _clip_display_width("升级状态栏为多行显示架构", 10)
    assert _display_width(clipped) <= 10 and clipped.endswith("..")

    cjk_sub = _active(
        caller="W5:中文專案(Neon)",
        model="claude-opus-5-5-high",
        role="code_review",
        title="升级状态栏为多行显示架构并支持中文字符显示宽度精确截断",
        progress="tool: 正在读取核心配置文件并运行全部回归单元测试验证结果",
    )
    row_n = render_subagent_row(cjk_sub, narrow=True, extra_count=14)
    directives, vis = _tmux_tokens(row_n)
    assert set(directives) <= _SUBAGENT_ROW_DIRECTIVES
    assert _display_width(strip_tmux_tags(row_n)) <= 88
    assert _display_width(vis) <= 88
    assert visible_width(row_n) <= 88
    assert "#[fg=colour130]#[bright](+14)#[nobright]#[fg=colour235]" in row_n
    assert vis.endswith(" (+14) ")
    assert row_n.endswith(" " + PILL_END)

    # Even with an ultra-long CJK caller, CJK model, CJK role, CJK title, CJK progress, and large overflow count, narrow stays <= 88 cols.
    extreme_cjk = _active(
        caller="W9:超長中文呼叫端名稱測試限制",
        model="超级无敌长的中文模型名称测试二十列限制",
        role="代碼審查員",
        title="中文标题测试非常长非常长非常长非常长",
        progress="中文进度测试非常长非常长非常长非常长非常长",
    )
    row_ext = render_subagent_row(extreme_cjk, narrow=True, extra_count=1234)
    assert _display_width(strip_tmux_tags(row_ext)) <= 88
    assert visible_width(row_ext) <= 88
    assert "#[fg=colour130]#[bright](+1234)#[nobright]#[fg=colour235]" in row_ext


def test_collect_active_subagents_explicit_title_caller_workdir_and_legacy_db(tmp_path: Path) -> None:
    import sqlite3

    # 1. Explicit title & caller vs fallback to derived title (skipping boilerplate) & workdir name.
    state_dir = tmp_path / "state_meta"
    db_path = _make_state(state_dir)
    _insert_attempt(
        db_path,
        task_id="t-explicit",
        attempt_id="a-explicit",
        status="running",
        model_id="gemini-4-neon-high",
        started_at=100.0,
        prompt="注意：這是提示詞第一行\n真正的任務內容",
        role="implement",
        workdir="/Users/hft/Proj/mcp",
        title="優化子代理狀態欄",
        caller="W5:mcp(Neon)",
    )
    _insert_attempt(
        db_path,
        task_id="t-fallback",
        attempt_id="a-fallback",
        status="running",
        model_id="gpt-6.2-sol",
        started_at=200.0,
        prompt="注意：沙盒禁止讀取外部路徑\n實作新路由器重試邏輯",
        role="explore",
        workdir="/Users/hft/Proj/alpha-service",
        title=None,
        caller=None,
    )
    active = collect_active_subagents(state_dir)
    assert len(active) == 2
    assert active[0]["title"] == "優化子代理狀態欄"
    assert active[0]["caller"] == "W5:mcp(Neon)"
    assert active[1]["title"] == "實作新路由器重試邏輯"
    assert active[1]["caller"] == "alpha-service"

    # 2. Legacy state.db whose tasks table has NO title / caller columns is still readable.
    legacy_dir = tmp_path / "legacy_state"
    legacy_dir.mkdir(parents=True)
    legacy_db = legacy_dir / "state.db"
    conn = sqlite3.connect(str(legacy_db))
    try:
        conn.executescript(
            """
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY,
                role TEXT NOT NULL,
                mode TEXT NOT NULL,
                repo_root TEXT NOT NULL,
                workdir TEXT NOT NULL,
                target_branch TEXT NOT NULL,
                base_oid TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE turns (
                task_id TEXT NOT NULL,
                turn_id INTEGER NOT NULL,
                prompt TEXT NOT NULL,
                status TEXT NOT NULL,
                PRIMARY KEY (task_id, turn_id)
            );
            CREATE TABLE attempts (
                attempt_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                turn_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                worker_id TEXT NOT NULL,
                model_id TEXT NOT NULL,
                started_at REAL NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO tasks VALUES ('t-old', 'implement', 'write', '/repo', '/repo/legacy-proj', 'main', 'abc', 1.0, 1.0)"
        )
        conn.execute("INSERT INTO turns VALUES ('t-old', 1, 'Note: warning\nMigrate legacy table', 'running')")
        conn.execute("INSERT INTO attempts VALUES ('a-old', 't-old', 1, 'running', 'w1', 'gemini-4-neon-high', 10.0)")
        conn.commit()
    finally:
        conn.close()

    legacy_active = collect_active_subagents(legacy_dir)
    assert len(legacy_active) == 1
    assert legacy_active[0]["title"] == "Migrate legacy table"
    assert legacy_active[0]["caller"] == "legacy-proj"


def test_broker_db_migrates_legacy_tasks_table_idempotently(tmp_path: Path) -> None:
    import sqlite3
    from agent_broker.db import BrokerDB

    db_path = tmp_path / "legacy_migrate.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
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
                worker_id TEXT,
                account_id TEXT,
                account_subject TEXT,
                cred_fingerprint TEXT,
                driver TEXT,
                quota_scope_id TEXT,
                model_id TEXT,
                session_id TEXT,
                source_task_id TEXT,
                source_turn_id INTEGER,
                source_patch_sha256 TEXT,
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
                PRIMARY KEY (task_id, turn_id),
                FOREIGN KEY (task_id) REFERENCES tasks(task_id)
            );
            """
        )
        conn.execute(
            "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, created_at, updated_at) "
            "VALUES ('t-existing', 'explore', 'read_only', '/r', '/r/proj', 'main', 'abc', 1.0, 1.0)"
        )
        conn.execute("INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES ('t-existing', 1, 'old prompt', 'completed', 1.0)")
        conn.commit()
    finally:
        conn.close()

    # Initializing BrokerDB migrates existing tasks table without losing data.
    db = BrokerDB(db_path)
    # Re-initializing is idempotent.
    db = BrokerDB(db_path)

    with db.readonly() as rconn:
        cols = {row["name"] for row in rconn.execute("PRAGMA table_info(tasks)").fetchall()}
        assert "title" in cols and "caller" in cols

    old_task, old_turn = db.get_task_and_turn("t-existing")
    assert old_task["task_id"] == "t-existing"
    assert old_task["title"] is None
    assert old_task["caller"] is None
    assert old_turn["prompt"] == "old prompt"

    tid, _ = db.create_task(
        role="implement",
        mode="write",
        prompt="Do work",
        repo_root="/r",
        workdir="/r/mcp",
        target_branch="main",
        base_oid="abc",
        title="優化狀態欄",
        caller="W5:mcp(Neon)",
    )
    new_task, _ = db.get_task_and_turn(tid)
    assert new_task["title"] == "優化狀態欄"
    assert new_task["caller"] == "W5:mcp(Neon)"


def test_detect_caller_tmux_planners_and_explicit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from agent_broker import runner as broker_runner

    monkeypatch.setenv("HOME", str(tmp_path))
    agy_cfg = tmp_path / ".gemini" / "antigravity-cli" / "settings.json"
    agy_cfg.parent.mkdir(parents=True)
    agy_cfg.write_text(json.dumps({"model": "Gemini 4 Neon (High)"}), encoding="utf-8")

    claude_cfg = tmp_path / ".claude" / "settings.json"
    claude_cfg.parent.mkdir(parents=True)
    claude_cfg.write_text(json.dumps({"model": "fable"}), encoding="utf-8")

    monkeypatch.setattr(broker_runner.socket, "gethostname", lambda: "macbook.local")
    wd = tmp_path / "mcp"

    def _mock_run(tmux_out: str, ps_out: str):
        def _fake(cmd: list[str], **_kw: Any) -> Any:
            if cmd[0] == "tmux":
                return SimpleNamespace(returncode=0, stdout=tmux_out)
            if cmd[0] == "ps":
                return SimpleNamespace(returncode=0, stdout=ps_out)
            return SimpleNamespace(returncode=1, stdout="")
        return _fake

    # 1. agy planner with hostname pane_title ignored -> W5:mcp(Neon)
    monkeypatch.setenv("TMUX_PANE", "%12")
    monkeypatch.setattr(broker_runner.subprocess, "run", _mock_run("5\tmacbook.local\tagy\n", "/opt/bin/agy\n"))
    assert broker_runner._detect_caller(wd, None) == "W5:mcp(Neon)"

    # 2. Meaningful pane title with leading spinner stripped -> W5:mcp/status-bar(Neon)
    monkeypatch.setattr(broker_runner.subprocess, "run", _mock_run("5\t✳ status-bar\tagy\n", "agy\n"))
    assert broker_runner._detect_caller(wd, None) == "W5:mcp/status-bar(Neon)"

    # 3. Claude version-string command -> W2:mcp(Fable)
    monkeypatch.setattr(broker_runner.subprocess, "run", _mock_run("2\tmacbook\t2.1.76\n", "2.1.76\n"))
    assert broker_runner._detect_caller(wd, None) == "W2:mcp(Fable)"

    # 4. Codex command -> W3:mcp(Codex)
    monkeypatch.setattr(broker_runner.subprocess, "run", _mock_run("3\t\tcodex\n", "node\n"))
    assert broker_runner._detect_caller(wd, None) == "W3:mcp(Codex)"

    # 5. Explicit caller prepends W5: when not already starting with W\d
    monkeypatch.setattr(broker_runner.subprocess, "run", _mock_run("5\t\tagy\n", "agy\n"))
    assert broker_runner._detect_caller(wd, "custom-caller") == "W5:custom-caller"
    assert broker_runner._detect_caller(wd, "W9:custom-caller") == "W9:custom-caller"

    # 6. Without TMUX_PANE -> falls back cleanly to project(planner)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setattr(broker_runner.subprocess, "run", _mock_run("", "agy\n"))
    assert broker_runner._detect_caller(wd, None) == "mcp(Neon)"


def test_seventeen_active_attempts_exact_overflow_badge(
    cli_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "BrokerService", _no_service)
    state_dir = tmp_path / "state17"
    db_path = _make_state(state_dir)
    for i in range(17):
        _insert_attempt(
            db_path,
            task_id=f"t-act{i:02d}",
            attempt_id=f"a-act{i:02d}",
            status="running",
            model_id=f"model-{i:02d}",
            started_at=100.0 + i,
            prompt=f"Task number {i:02d}",
            role="coder",
        )
    # Also insert a completed attempt to confirm it is excluded from the count.
    _insert_attempt(
        db_path,
        task_id="t-done",
        attempt_id="a-done",
        status="completed",
        model_id="model-done",
        started_at=50.0,
        prompt="Completed task",
    )

    assert count_active_subagents(state_dir) == 17
    active_default = collect_active_subagents(state_dir)
    assert len(active_default) == 16  # bounded by ACTIVE_QUERY_LIMIT
    active_top3 = collect_active_subagents(state_dir, limit=MAX_SUBAGENT_LINES)
    assert len(active_top3) == 3

    rows_direct = render_subagent_rows(active_top3, narrow=False, total_active=count_active_subagents(state_dir))
    assert len(rows_direct) == 3
    assert strip_tmux_tags(rows_direct[0]).startswith("1/17 999m model-00:")
    assert strip_tmux_tags(rows_direct[1]).startswith("2/17 999m model-01:")
    assert strip_tmux_tags(rows_direct[2]).startswith("3/17 999m model-02:")

    cache_dir = tmp_path / "cache17"
    rc = cli.main(
        [
            "tmux-status",
            "--from-json", str(cli_env),
            "--claude-cache", str(tmp_path / "missing.json"),
            "--state-dir", str(state_dir),
            "--write-cache-dir", str(cache_dir),
            "--show-subagents",
        ]
    )
    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 3
    assert strip_tmux_tags(lines[0]).startswith("1/17 999m model-00:")
    assert strip_tmux_tags(lines[2]).startswith("3/17 999m model-02:")
    assert (cache_dir / "active_count.txt").read_text(encoding="utf-8") == "3\n"
    assert (cache_dir / "subagent_total.txt").read_text(encoding="utf-8") == "16\n"
    assert strip_tmux_tags((cache_dir / "subagent_2_wide.txt").read_text(encoding="utf-8")).startswith("3/17 999m model-02:")
    assert strip_tmux_tags((cache_dir / "subagent_15_wide.txt").read_text(encoding="utf-8")).startswith("16/17 999m model-15:")
    assert strip_tmux_tags((cache_dir / "subagent_2_narrow.txt").read_text(encoding="utf-8")).startswith("3/17 999m model-02:")


def test_script_subagent_click_to_page_no_auto_rotation(tmp_path: Path) -> None:
    import subprocess

    script = Path(__file__).resolve().parent.parent / "scripts" / "tmux-ai-usage"
    xdg_cache = tmp_path / "xdg_cache"
    cache_dir = xdg_cache / "agent-broker-tmux"
    env = {**os.environ, "XDG_CACHE_HOME": str(xdg_cache), "TMUX_AI_SYNC_LAYOUT": "0"}

    def _read_page() -> list[str]:
        out = []
        for idx in (0, 1, 2):
            cp = subprocess.run(
                ["bash", str(script), "subagent", str(idx), "wide"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            out.append(cp.stdout.strip())
        return out

    def _click() -> None:
        subprocess.run(["bash", str(script), "subagent-next"], env=env, check=True)

    # 4 subagents: stays on 123 without clicking; click -> 234 -> click -> 123
    rows4 = [f"row-{i + 1}/4" for i in range(4)]
    write_tmux_cache_files(cache_dir, "W", "N", has_active=True, subagent_rows_wide=rows4, subagent_rows_narrow=rows4)
    assert _read_page() == ["row-1/4", "row-2/4", "row-3/4"]
    assert _read_page() == ["row-1/4", "row-2/4", "row-3/4"]  # no auto-rotation
    _click()
    assert _read_page() == ["row-2/4", "row-3/4", "row-4/4"]
    _click()
    assert _read_page() == ["row-1/4", "row-2/4", "row-3/4"]

    # 8 subagents: 123 -> click -> 456 -> click -> 678 -> click -> 123
    rows8 = [f"row-{i + 1}/8" for i in range(8)]
    write_tmux_cache_files(cache_dir, "W", "N", has_active=True, subagent_rows_wide=rows8, subagent_rows_narrow=rows8)
    assert _read_page() == ["row-1/8", "row-2/8", "row-3/8"]
    _click()
    assert _read_page() == ["row-4/8", "row-5/8", "row-6/8"]
    _click()
    assert _read_page() == ["row-6/8", "row-7/8", "row-8/8"]
    _click()
    assert _read_page() == ["row-1/8", "row-2/8", "row-3/8"]

    # Clearing active subagents resets page state cleanly
    _click()
    assert (cache_dir / "subagent_page.txt").is_file()
    write_tmux_cache_files(cache_dir, "W", "N", has_active=False)
    assert not (cache_dir / "subagent_page.txt").exists()


def test_claude_fable_display_quota_wide_and_narrow_and_passive_isolation() -> None:
    payload = _payload()
    payload["display_quotas"] = [
        {
            "account": "claude_acc01",
            "driver": "claude",
            "bucket": "fable",
            "quota_key": "claude_acc01:fable",
            "planner_shared": True,
            "display_only": True,
            "freshness": "fresh",
            "observed_at": NOW - 60,
            "windows": {"7d": {"used_pct": 30, "resets_at": NOW + 6 * D + 1 * H}},
            "last_probe_error": None,
        }
    ]
    # Fresher passive cache only has weekly_all (20%) — MUST update Claude default only, NOT Fable (30%)!
    passive = (
        NOW - 5,
        {"seven_day": {"used_percentage": 20, "resets_at": NOW + 6 * D + 1 * H}},
    )

    wide = render_tmux_status(payload, now=NOW, narrow=False, claude_passive=passive)
    pills = _pills(wide)
    assert len(pills) == 5
    # Fable sits immediately after Claude (index 3) with lavender fill & deep violet label
    assert strip_tmux_tags(pills[2]) == " Claude 2H66% 6D80% "
    assert strip_tmux_tags(pills[3]) == " Fable 6D70% "
    assert pills[3].startswith("#[bg=colour216]#[fg=colour235] ")
    assert "#[fg=colour130]#[bright]Fable#[nobright]" in re.sub(r"#\[bg=[^\]]*\]", "", pills[3])
    assert f"#[bg={EMPTY_BG}]" in pills[3]  # 70% remaining -> dual-layer split bar

    # Narrow mode folds Fable inline into CL as (F 70%)
    narrow = render_tmux_status(payload, now=NOW, narrow=True, claude_passive=passive)
    npills = _pills(narrow)
    assert len(npills) == 3  # AGY (with 3P inline), CL (with F inline), CX
    assert strip_tmux_tags(npills[1]) == " CL 2H66% 6D80% (F 70%) "
    assert "#[fg=colour130]F" in npills[1]


def test_engine_status_exposes_fable_only_in_display_quotas_not_workers(tmp_path: Path) -> None:
    from agent_broker.config import DEFAULT_CONFIG_YAML
    from agent_broker.models import QuotaSnapshot, WindowUsage
    from agent_broker.runner import BrokerService

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")
    cfg, _ = svc.load_config()
    now = time.time()
    pseq = svc.db.acquire_probe_lease("claude_acc01", 10.0, now=now)
    assert pseq is not None
    svc.db.commit_probe_snapshot(
        cfg,
        "claude_acc01",
        "u@example.com:org-1",
        "fp1",
        pseq,
        now - 1,
        [
            QuotaSnapshot(
                "",
                "claude",
                "default",
                {"7d": WindowUsage("7d", 20.0, now + 6 * D), "5h": WindowUsage("5h", 0.0, None, False)},
                True,
                pseq,
                now - 1,
                now,
            ),
            QuotaSnapshot(
                "",
                "claude",
                "fable",
                {"7d": WindowUsage("7d", 30.0, now + 6 * D)},
                True,
                pseq,
                now - 1,
                now,
            ),
        ],
        now=now,
    )
    st = svc.engine_status(refresh=False)
    # Never appears in routable workers!
    assert all("fable" not in str(w.get("quota_key", "")).lower() for w in st["workers"])
    assert all("fable" not in str(w.get("model", "")).lower() for w in st["workers"])
    # Appears in display_quotas!
    assert len(st["display_quotas"]) == 1
    dq = st["display_quotas"][0]
    assert dq["driver"] == "claude"
    assert dq["bucket"] == "fable"
    assert dq["display_only"] is True
    assert dq["windows"]["7d"]["used_pct"] == 30.0


def test_collect_and_count_active_subagents_filter_out_dead_runner_and_expired_zombies(tmp_path: Path) -> None:
    import sqlite3

    state_dir = tmp_path / "state_zombies"
    db_path = _make_state(state_dir)
    now = time.time()
    # Live attempt: runner_pid = current process, future deadline
    _insert_attempt(
        db_path,
        task_id="t-live",
        attempt_id="a-live",
        status="running",
        model_id="claude-opus-5-5",
        started_at=now - 10,
        prompt="Real active work",
    )
    # Dead-runner zombie: nonexistent PID 999999
    _insert_attempt(
        db_path,
        task_id="t-dead",
        attempt_id="a-dead",
        status="running",
        model_id="gemini-4-neon-high",
        started_at=now - 5000,
        prompt="Dead runner zombie",
    )
    # Expired-deadline zombie: live PID (current proc), but turn_deadline_at expired > 60s ago
    _insert_attempt(
        db_path,
        task_id="t-exp",
        attempt_id="a-exp",
        status="running",
        model_id="gemini-4-neon-high",
        started_at=now - 5000,
        prompt="Expired deadline zombie",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE attempts SET runner_pid=?, turn_deadline_at=? WHERE attempt_id='a-live'",
            (os.getpid(), now + 1800),
        )
        conn.execute(
            "UPDATE attempts SET runner_pid=?, turn_deadline_at=? WHERE attempt_id='a-dead'",
            (999999, now + 1800),
        )
        conn.execute(
            "UPDATE attempts SET runner_pid=?, turn_deadline_at=? WHERE attempt_id='a-exp'",
            (os.getpid(), now - 300),
        )
        conn.commit()

    assert count_active_subagents(state_dir) == 1
    active = collect_active_subagents(state_dir)
    assert [a["task_id"] for a in active] == ["t-live"]


def test_subagent_row_and_pill_render_all_effort_levels_across_models() -> None:
    cases = [
        ("gpt-6.2-sol", "codex", "low", "GPT:SOL:低"),
        ("gpt-6.2-sol", "codex", "medium", "GPT:SOL:中"),
        ("gpt-6.2-sol", "codex", "high", "GPT:SOL:高"),
        ("gpt-6.2-sol", "codex", "xhigh", "GPT:SOL:极高"),
        ("gpt-6.2-sol", "codex", "max", "GPT:SOL:最高"),
        ("claude-opus-5-5", "claude", "low", "CLD:Opus:低"),
        ("claude-opus-5-5", "claude", "medium", "CLD:Opus:中"),
        ("claude-opus-5-5", "claude", "high", "CLD:Opus:高"),
        ("claude-opus-5-5", "claude", "xhigh", "CLD:Opus:极高"),
        ("claude-opus-5-5", "claude", "max", "CLD:Opus:最高"),
        ("claude-opus-5-5-high", "agy", None, "AGY:Opus:高"),
        ("claude-opus-5-5-high", "agy", "max", "AGY:Opus:最高"),
        ("gemini-4-neon-high", "agy", None, "Neon:高"),
        ("MiniMax-M4", "minimax", "low", "MNMX:M4:低"),
        ("MiniMax-M4", "minimax", "medium", "MNMX:M4:中"),
        ("MiniMax-M4", "minimax", "high", "MNMX:M4:高"),
        ("MiniMax-M4", "minimax", "xhigh", "MNMX:M4:极高"),
        ("MiniMax-M4", "minimax", "max", "MNMX:M4:最高"),
        ("kimi-for-coding", "kimi", "high", "KIMI:CODE:高"),
        ("kimi-k2.5", "kimi", "medium", "KIMI:K2.5:中"),
    ]
    for model, drv, effort, expected in cases:
        item = _active(model=model, driver=drv, effort=effort, role="implement", title="Build", progress=None)
        row = render_subagent_row(item, index=1, total=1)
        assert _tmux_tokens(row)[1] == f"1/1 {expected}:作业 Build "
        base = render_tmux_status(_payload(), now=NOW)
        line = render_tmux_status(_payload(), now=NOW, active_subagents=[item])
        pill = _split_active(line, base)
        assert _tmux_tokens(pill)[1] == f" > {expected} | Build "


def test_attempts_effort_column_migration_collect_and_codex_flag(tmp_path: Path) -> None:
    import sqlite3
    from agent_broker.adapters.codex import CodexAdapter
    from agent_broker.db import BrokerDB
    from agent_broker.models import AccountConfig, AuthIsolationConfig, DriverConfig, RoleMode, WorkerConfig

    # 1. BrokerDB schema includes attempts.effort and collect_active_subagents surfaces it
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    db = BrokerDB(state_dir / "state.db")
    now = time.time()
    with sqlite3.connect(state_dir / "state.db") as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(attempts)").fetchall()}
        assert "effort" in cols
        conn.execute(
            "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, title, caller, created_at, updated_at) "
            "VALUES ('t-eff', 'implement', 'write', '/r', '/r/proj', 'main', 'abc', 'Impl feature', 'W1:proj', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES ('t-eff', 1, 'Do it', 'running', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, quota_scope_id, "
            "model_id, effort, pool_name, tier_name, config_generation, runner_pid, runner_start_time, lease_expires_at, started_at) "
            "VALUES ('a-eff', 't-eff', 1, 'running', 'minimax_acc01', 'minimax_acc01', 'minimax', 's', "
            "'MiniMax-M4', 'high', 'execution', 'primary', 1, ?, '0', ?, ?)",
            (os.getpid(), now + 60, now),
        )
        conn.commit()

    active = collect_active_subagents(state_dir)
    assert len(active) == 1
    assert active[0]["effort"] == "high"
    row_txt = _tmux_tokens(render_subagent_row(active[0], index=1, total=1, now=now))[1]
    assert "MNMX:M4:高:作业" in row_txt

    # 2. CodexAdapter forwards worker.effort via -c model_reasoning_effort="..."
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "auth.json").write_text('{"tokens": {"access_token": "tok"}}', encoding="utf-8")
    drv = DriverConfig(driver_id="codex", binary="codex", capabilities=frozenset({RoleMode.READ_ONLY, RoleMode.WRITE}))
    acct = AccountConfig(
        account_id="codex_acc01",
        driver="codex",
        auth_isolation=AuthIsolationConfig(mode="isolated", env={"CODEX_HOME": str(codex_home)}),
    )
    wk = WorkerConfig(worker_id="codex_acc01", account="codex_acc01", quota_bucket="default", model="gpt-6.2-sol", effort="xhigh")
    adapter = CodexAdapter()
    lp_fresh = adapter.prepare_pinned_execution(drv, acct, wk, RoleMode.READ_ONLY, tmp_path, "review", "a1", tmp_path / "p1")
    lp_resume = adapter.prepare_pinned_execution(
        drv, acct, wk, RoleMode.READ_ONLY, tmp_path, "followup", "a2", tmp_path / "p2", session_id="sess-1"
    )
    for lp in (lp_fresh, lp_resume):
        idx = lp.cmd.index('model_reasoning_effort="xhigh"')
        assert lp.cmd[idx - 1] == "-c"
        assert all("sandbox_permissions" not in arg for arg in lp.cmd)
    assert lp_fresh.cmd[lp_fresh.cmd.index("-s") + 1] == "read-only"
    assert lp_resume.cmd[lp_resume.cmd.index('sandbox_mode="read-only"') - 1] == "-c"
    lp_write = adapter.prepare_pinned_execution(drv, acct, wk, RoleMode.WRITE, tmp_path, "impl", "a3", tmp_path / "p3")
    assert "--dangerously-bypass-approvals-and-sandbox" in lp_write.cmd
    assert all("sandbox_permissions" not in arg for arg in lp_write.cmd)


def test_subagent_row_step_field_migration_rendering_and_dedup(tmp_path: Path) -> None:
    import sqlite3
    from agent_broker.db import BrokerDB

    # 1. Rendering highlighted [step] in wide & narrow, bracket stripping, escaping, and A+B de-dup.
    item = _active(caller="W1:採樣層 Issue 030", model="MiniMax-M4", driver="minimax", effort="high", role="implement")
    item["step"] = "T4 4/6"
    row_w = render_subagent_row(item, narrow=False, index=1, total=4)
    directives_w, vis_w = _tmux_tokens(row_w)
    assert set(directives_w) <= _SUBAGENT_ROW_DIRECTIVES
    assert vis_w == "1/4 MNMX:M4:高:作业 [T4 4/6] W1:採樣層 Issue 030 "
    assert f"#[fg={ACTIVE_ACCENT_FG}]#[bright][T4 4/6]#[nobright]#[fg={BASE_FG}]" in row_w

    row_n = render_subagent_row(item, narrow=True, index=1, total=4)
    directives_n, vis_n = _tmux_tokens(row_n)
    assert set(directives_n) <= _SUBAGENT_ROW_DIRECTIVES
    assert vis_n == "1/4 MNMX:M4:高:作业 [T4 4/6] W1:採樣層 Issue 030 "
    assert visible_width(row_n) <= 88

    # Surrounding brackets in input step are stripped (never rendered as [[T4 4/6]]).
    bracketed = {**item, "step": "[T4 4/6]"}
    assert _tmux_tokens(render_subagent_row(bracketed, index=1, total=4))[1] == vis_w

    # A+B de-dup: when caller already contains step verbatim (case-insensitive), [step] is not duplicated.
    dedup_item = {**item, "caller": "W1:採樣層 Issue 030 T4(4/6)", "step": "t4(4/6)"}
    assert _tmux_tokens(render_subagent_row(dedup_item, index=1, total=4))[1] == (
        "1/4 MNMX:M4:高:作业 W1:採樣層 Issue 030 T4(4/6) "
    )

    # Tmux escaping & narrow worst-case <= 88 cols with long step + caller + extra_count.
    evil_step = {**item, "step": "T4 #[bg=red] 4/6\x1b[31m"}
    row_evil = render_subagent_row(evil_step, narrow=False)
    directives_e, vis_e = _tmux_tokens(row_evil)
    assert set(directives_e) <= _SUBAGENT_ROW_DIRECTIVES
    assert "bg=red" not in directives_e and "\x1b" not in row_evil
    assert "[T4 #[bg=red] 4/6]" in vis_e

    huge_step = {
        **_active(caller="W9:" + "C" * 80, model="m" * 50, role="implement"),
        "step": "S12 " + "9" * 40,
    }
    row_huge = render_subagent_row(huge_step, narrow=True, extra_count=99, index=1, total=12, now=NOW)
    assert visible_width(row_huge) <= 88
    assert row_huge.endswith(" " + PILL_END)

    # 2. BrokerDB persists `step`, migrates cleanly, propagates to dual-review children, and collect_active_subagents surfaces it.
    state_dir = tmp_path / "state_step"
    state_dir.mkdir(parents=True)
    db = BrokerDB(state_dir / "state.db")
    now = time.time()
    tid, _ = db.create_task(
        role="implement",
        mode="write",
        prompt="Do T4",
        repo_root="/r",
        workdir="/r/proj",
        target_branch="main",
        base_oid="abc",
        title="Step 4 impl",
        caller="W1:採樣層 Issue 030",
        step="T4 4/6",
        now=now,
    )
    task, _ = db.get_task_and_turn(tid)
    assert task["step"] == "T4 4/6"

    with sqlite3.connect(state_dir / "state.db") as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        assert "step" in cols
        conn.execute(
            "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, quota_scope_id, "
            "model_id, effort, pool_name, tier_name, config_generation, runner_pid, runner_start_time, lease_expires_at, started_at) "
            "VALUES ('a-step', ?, 1, 'running', 'minimax_acc01', 'minimax_acc01', 'minimax', 's', "
            "'MiniMax-M4', 'high', 'execution', 'primary', 1, ?, '0', ?, ?)",
            (tid, os.getpid(), now + 60, now),
        )
        conn.commit()

    active = collect_active_subagents(state_dir)
    assert len(active) == 1
    assert active[0]["step"] == "T4 4/6"
    rendered = _tmux_tokens(render_subagent_row(active[0], index=1, total=1, now=now))[1]
    assert "[T4 4/6] W1:採樣層 Issue 030" in rendered

    # Dual-review child tasks inherit `step` from parent task.
    rtid, _ = db.create_task(
        role="review",
        mode="read_only",
        prompt="Review S3",
        repo_root="/r",
        workdir="/r/proj",
        target_branch="main",
        base_oid="abc",
        title="S3 review",
        caller="W2:hft_zwy/026",
        step="S3 3/12",
        now=now,
    )
    children = db.claim_dual_review_turn(rtid, 1, ("codex_acc01", "minimax_acc01"), now=now)
    assert len(children) == 2
    for ctid, _ in children:
        ctask, _ = db.get_task_and_turn(ctid)
        assert ctask["step"] == "S3 3/12"


def test_minimax_omits_5h_window_in_wide_and_narrow() -> None:
    payload = {
        "workers": [
            _worker(
                "minimax_acc01",
                "minimax",
                "minimax_acc01",
                "default",
                w5=(12, NOW + 4 * H),
                w7=(43, NOW + 6 * D + 2 * H),
            ),
        ]
    }
    wide = render_tmux_status(payload, now=NOW, narrow=False)
    narrow = render_tmux_status(payload, now=NOW, narrow=True)
    assert strip_tmux_tags(wide) == " MiniMax 6D57% "
    assert strip_tmux_tags(narrow) == " MM 6D57% "
    assert "4H" not in strip_tmux_tags(wide)
    assert "4H" not in strip_tmux_tags(narrow)
    # Input payload must not be mutated.
    assert "5h" in payload["workers"][0]["windows"]


def test_render_subagent_grid_rows_alignment_and_active_client_row_count(tmp_path: Path) -> None:
    from agent_broker.tmux_status import (
        SUBAGENT_GRID_CELL_COLS,
        SUBAGENT_GRID_GAP,
        render_subagent_grid_rows,
        subagent_grid_col_width,
    )

    subs = [
        _active(
            caller=f"W2:Issue 026 S{i} 中文任务测试",
            model="MiniMax-M4",
            driver="minimax",
            effort="high",
            role="implement",
        )
        for i in range(1, 5)
    ]
    subs[0]["step"] = "S1 1/4"
    subs[2]["step"] = "S3 3/4"

    col_w = subagent_grid_col_width(subs)
    assert 40 < col_w < SUBAGENT_GRID_CELL_COLS  # dynamic longest cell width, much tighter than 76!

    # 2-column grid for 4 subagents -> 2 aligned rows, column 2 starts at exact col (col_w + gap).
    rows2 = render_subagent_grid_rows(subs, cols=2)
    assert len(rows2) == 2
    for row in rows2:
        assert visible_width(row) <= 2 * col_w + SUBAGENT_GRID_GAP
    vis0 = strip_tmux_tags(rows2[0])
    vis1 = strip_tmux_tags(rows2[1])
    assert _display_width(vis0.split("2/4")[0]) == col_w + SUBAGENT_GRID_GAP
    assert _display_width(vis1.split("4/4")[0]) == col_w + SUBAGENT_GRID_GAP

    # 3-column grid for 4 subagents -> 2 rows (row 0 has 3 cells, row 1 has 1 cell).
    rows3 = render_subagent_grid_rows(subs, cols=3)
    assert len(rows3) == 2
    assert visible_width(rows3[0]) <= 3 * col_w + 2 * SUBAGENT_GRID_GAP
    vis3_0 = strip_tmux_tags(rows3[0])
    assert _display_width(vis3_0.split("2/4")[0]) == col_w + SUBAGENT_GRID_GAP
    assert _display_width(vis3_0.split("3/4")[0]) == 2 * (col_w + SUBAGENT_GRID_GAP)
    assert "4/4" in strip_tmux_tags(rows3[1])

    # Active client width drives tmux status row count: 4 subagents on 161-col active client -> 2 rows (status=4).
    script = Path(__file__).resolve().parent.parent / "scripts" / "tmux-ai-usage"
    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    mock_bin = tmp_path / "mock_bin"
    mock_bin.mkdir()
    cache = tmp_path / "xdg_cache" / "agent-broker-tmux"
    cache.mkdir(parents=True)
    tmux_state = tmp_path / "tmux_state"
    tmux_state.mkdir()
    (tmux_state / "@ai_quota_format").write_text("Q\n", encoding="utf-8")
    (tmux_state / "@ai_bottom_format").write_text("B\n", encoding="utf-8")
    (tmux_state / "status").write_text("2\n", encoding="utf-8")
    # Latest active client (act=2000) has width=161; older client (act=1000) has width=80.
    (tmux_state / "clients").write_text("1000 80\n2000 161\n", encoding="utf-8")

    broker = bin_dir / "agent-broker"
    broker.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "status" ]; then echo \'{"workers":[]}\'; exit 0; fi\n'
        'cache_dir=""\n'
        'while [ $# -gt 0 ]; do\n'
        '  if [ "$1" = "--write-cache-dir" ]; then cache_dir="$2"; shift 2; continue; fi\n'
        '  shift\n'
        "done\n"
        'printf "W\\n" > "$cache_dir/rendered_wide.txt"\n'
        'printf "N\\n" > "$cache_dir/rendered_narrow.txt"\n'
        'printf "3\\n" > "$cache_dir/active_count.txt"\n'
        'printf "4\\n" > "$cache_dir/subagent_total.txt"\n',
        encoding="utf-8",
    )
    broker.chmod(0o755)
    mock_tmux = mock_bin / "tmux"
    mock_tmux.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'if [ "${1:-}" = "list-clients" ]; then cat "$MOCK_TMUX_STATE/clients"; exit 0; fi\n'
        'if [ "${1:-}" = "show" ] && [ "${2:-}" = "-gv" ]; then\n'
        '  [ -f "$MOCK_TMUX_STATE/${3:-}" ] && cat "$MOCK_TMUX_STATE/${3:-}" && exit 0\n'
        "  exit 1\n"
        "fi\n"
        '/usr/bin/python3 -B -c \'\n'
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "sd = os.environ[\"MOCK_TMUX_STATE\"]\n"
        "i = 0\n"
        "while i < len(args):\n"
        '    if args[i] == ";": i += 1; continue\n'
        "    k, v = args[i + 2], args[i + 3]\n"
        '    open(os.path.join(sd, k), "w").write(v + "\\n")\n'
        "    i += 4\n"
        '\' "$@"\n',
        encoding="utf-8",
    )
    mock_tmux.chmod(0o755)
    env = {
        "PATH": f"{mock_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "XDG_CACHE_HOME": str(tmp_path / "xdg_cache"),
        "FLOCK_PYTHON": "/usr/bin/python3",
        "MOCK_TMUX_STATE": str(tmux_state),
    }
    res = subprocess.run(["/usr/bin/env", "bash", str(script), "--do-update", "1"], env=env, capture_output=True, text=True, timeout=10)
    assert res.returncode == 0, res.stderr
    assert (tmux_state / "status").read_text(encoding="utf-8").strip() == "4"  # 2 subagent rows + quota + bottom!
    assert (cache / "applied_tmux_count.txt").read_text(encoding="utf-8").strip() == "2"

    # Switch active client to 80-col phone -> 4 subagents expand to 3 rows (status=5).
    (tmux_state / "clients").write_text("3000 80\n2000 161\n", encoding="utf-8")
    res2 = subprocess.run(["/usr/bin/env", "bash", str(script), "--do-update", "1"], env=env, capture_output=True, text=True, timeout=10)
    assert res2.returncode == 0, res2.stderr
    assert (tmux_state / "status").read_text(encoding="utf-8").strip() == "5"
    assert (cache / "applied_tmux_count.txt").read_text(encoding="utf-8").strip() == "3"


# ---------------------------------------------------------------------------
# 3-color pills: planner reserve / service-usable / drained
# ---------------------------------------------------------------------------


def _policy(
    b5: float = 100.0,
    b7: float = 100.0,
    max_reserve_5h_pct: float | None = None,
    reserve_7d: tuple[float, float, float] | None = None,
) -> dict[str, Any]:
    """Build a ``quota_policy`` payload exactly as ``engine_status`` emits it."""
    return {
        "block_above_5h_pct": b5,
        "block_above_7d_pct": b7,
        "max_reserve_5h_pct": max_reserve_5h_pct,
        "reserve_7d": (
            {
                "per_hour_pct": reserve_7d[0],
                "per_day_pct": reserve_7d[1],
                "max_reserve_pct": reserve_7d[2],
            }
            if reserve_7d is not None
            else None
        ),
    }


def _bg_directives(rendered: str) -> list[str]:
    """Return every ``bg=`` directive of *rendered* in emission order."""
    directives, _ = _tmux_tokens(rendered)
    return [d[3:] for d in directives if d.startswith("bg=")]


def test_apply_dual_bg_three_color_geometry() -> None:
    inner = " ABCDEFGHIJ "  # 12 visible columns
    total = 12

    # 1. r_rem > r_res > 0 -> reserve | usable | drained, all three tones visible.
    rendered = _apply_dual_bg(inner, "colour116", EMPTY_BG, 0.9, reserve_ratio=0.3)
    cols = _pill_bg_per_col(rendered)
    assert "".join(c for c, _ in cols) == inner
    assert [bg for _, bg in cols] == [RESERVE_BG] * 4 + ["colour116"] * 7 + [EMPTY_BG] * 1
    assert rendered.startswith(f"#[bg={RESERVE_BG}]#[fg={BASE_FG}]")
    assert rendered.endswith(PILL_END)

    # 2. r_rem == 1.0 > r_res > 0 -> fully remaining pill still shows the reserve first.
    rendered = _apply_dual_bg(inner, "colour116", EMPTY_BG, 1.0, reserve_ratio=0.3)
    assert [bg for _, bg in _pill_bg_per_col(rendered)] == [RESERVE_BG] * 4 + ["colour116"] * 8
    assert f"#[bg={EMPTY_BG}]" not in rendered

    # 3. 0 < r_rem <= r_res -> remaining quota sits inside the reserve: zero usable columns.
    rendered = _apply_dual_bg(inner, "colour116", EMPTY_BG, 0.3, reserve_ratio=0.5)
    assert [bg for _, bg in _pill_bg_per_col(rendered)] == [RESERVE_BG] * 4 + [EMPTY_BG] * 8
    assert "#[bg=colour116]" not in rendered

    # 4. r_rem == 0 -> fully drained: no reserve and no usable column at all.
    rendered = _apply_dual_bg(inner, "colour116", EMPTY_BG, 0.0, reserve_ratio=0.5)
    assert [bg for _, bg in _pill_bg_per_col(rendered)] == [EMPTY_BG] * total
    assert RESERVE_BG not in rendered

    # 5. r_res == 0 / None / non-finite -> byte-identical to the legacy two-tone bar.
    for r_res in (0.0, None, float("nan")):
        rendered = _apply_dual_bg(inner, "colour116", EMPTY_BG, 0.5, reserve_ratio=r_res)
        assert [bg for _, bg in _pill_bg_per_col(rendered)] == ["colour116"] * 6 + [EMPTY_BG] * 6
        assert RESERVE_BG not in rendered

    # 6. fill_cols == 1 with r_rem > r_res > 0 -> the single remaining column stays usable.
    rendered = _apply_dual_bg(inner, "colour116", EMPTY_BG, 0.04, reserve_ratio=0.02)
    assert [bg for _, bg in _pill_bg_per_col(rendered)] == ["colour116"] + [EMPTY_BG] * (total - 1)
    assert RESERVE_BG not in rendered

    # 7. Never emit zero-width / duplicate transitions and never split ``##`` or a style tag.
    tagged = " #[fg=colour23]#[bright]A##B#[nobright]#[fg=colour235] 50% "  # " A#B 50% " -> 9 cols
    for r_rem in (0.2, 0.5, 0.9, 1.0):
        rendered = _apply_dual_bg(tagged, "colour116", EMPTY_BG, r_rem, reserve_ratio=0.35)
        directives, visible = _tmux_tokens(rendered)
        assert visible == " A#B 50% "
        assert "##" in rendered
        assert "".join(c for c, _ in _pill_bg_per_col(rendered)) == " A#B 50% "
        bgs = _bg_directives(rendered)
        assert bgs[-1] == "default"
        for prev, cur in zip(bgs, bgs[1:]):
            assert prev != cur  # no zero-width / duplicate background transition
        assert bgs[0] in (RESERVE_BG, "colour116", EMPTY_BG)

    # 8. Non-finite / out-of-range reserve ratios are clamped, never crash.
    for r_res in (float("inf"), 5.0, -1.0):
        rendered = _apply_dual_bg(inner, "colour116", EMPTY_BG, 0.9, reserve_ratio=r_res)
        assert visible_width(rendered) == total
        assert _bg_directives(rendered)[-1] == "default"


def test_max_reserve_ratio_selection_across_windows_and_methods() -> None:
    # AGY-G: 7d dynamic reserve 30% vs active 5h reserve 4% -> maximum wins.
    agy = {"driver": "agy", "quota_policy": _policy(b5=90.0, b7=90.0, max_reserve_5h_pct=10.0, reserve_7d=(1.0, 15.0, 30.0))}
    windows = {
        "7d": {"used_pct": 45.0, "resets_at": NOW + 6 * D + 2 * H},
        "5h": {"used_pct": 20.0, "resets_at": NOW + 2 * H},
    }
    assert _worker_reserve_pct(agy, windows, NOW, None) == pytest.approx(30.0)

    # Near weekly reset: 7d reserve decays to 2% while the active 5h reserve is 9%.
    near = {"driver": "agy", "quota_policy": _policy(b5=90.0, b7=90.0, max_reserve_5h_pct=15.0, reserve_7d=(2.0, 15.0, 30.0))}
    near_windows = {
        "7d": {"used_pct": 45.0, "resets_at": NOW + 1 * H},
        "5h": {"used_pct": 20.0, "resets_at": NOW + 3 * H},
    }
    assert _worker_reserve_pct(near, near_windows, NOW, None) == pytest.approx(9.0)

    # An inactive 5h window (unused / expired / absent) never overrides the 7d reserve.
    for w5 in ({"used_pct": 0.0, "resets_at": None}, {"used_pct": 0.0, "resets_at": NOW - 10}):
        wins = {"7d": near_windows["7d"], "5h": w5}
        assert _worker_reserve_pct(near, wins, NOW, None) == pytest.approx(2.0)
    assert _worker_reserve_pct(near, {"7d": near_windows["7d"]}, NOW, None) == pytest.approx(2.0)

    # MiniMax never locks 5h, so only its 7d policy counts.
    mm = {"driver": "minimax", "quota_policy": _policy(b5=90.0, b7=100.0, max_reserve_5h_pct=50.0)}
    mm_windows = {
        "7d": {"used_pct": 10.0, "resets_at": NOW + 5 * D},
        "5h": {"used_pct": 30.0, "resets_at": NOW + 4 * H},
    }
    assert _worker_reserve_pct(mm, mm_windows, NOW, None) == 0.0

    # Fallback path (no quota_policy) and hard guards.
    assert _worker_reserve_pct({"reserve_pct": 42.5}, {}, NOW, None) == pytest.approx(42.5)
    assert _worker_reserve_pct({"reserve_pct": 180.0}, {}, NOW, None) == 100.0
    assert _worker_reserve_pct({"reserve_pct": -5.0}, {}, NOW, None) == 0.0
    assert _worker_reserve_pct({}, {}, NOW, None) == 0.0
    assert _worker_reserve_pct({"display_only": True, "reserve_pct": 30.0}, windows, NOW, None) == 0.0
    assert _worker_reserve_pct(
        {"display_only": True, "quota_policy": agy["quota_policy"]}, windows, NOW, None
    ) == 0.0


def test_claude_reserve_uses_fable_display_quota_and_live_passive_override() -> None:
    worker = _worker(
        "opus",
        "claude",
        "claude_acc01",
        "default",
        planner_shared=True,
        w5=(0, None),
        w7=(40, NOW + 2 * H),
    )
    worker["quota_policy"] = _policy(b5=85.0, b7=85.0, max_reserve_5h_pct=25.0, reserve_7d=(1.0, 15.0, 50.0))
    payload = {
        "workers": [worker],
        "display_quotas": [
            {
                "driver": "claude",
                "account": "claude_acc01",
                "bucket": "fable",
                "quota_key": "claude_acc01:fable",
                "display_only": True,
                "windows": {"7d": {"used_pct": 90.0, "resets_at": NOW + 6 * D}},
            }
        ],
    }
    assert _fable_used_by_account(payload, NOW) == {"claude_acc01": 90.0}

    # Fable 90% used -> reserve_fable 5%; planner floor min(15, 1.0 * 2h) = 2 -> 5%.
    entries, _ = _build_entries(payload, NOW, None)
    assert entries[0]["reserve_pct"] == pytest.approx(5.0)
    assert entries[1]["reserve_pct"] == 0.0  # display-only Fable never reserves

    # Local re-render with a fresher Claude passive cache overrides both windows.
    passive = (
        NOW + 5,
        {
            "seven_day": {"used_percentage": 40.0, "resets_at": NOW + 6 * D},
            "five_hour": {"used_percentage": 80.0, "resets_at": NOW + 4 * H},
        },
    )
    live, _ = _build_entries(payload, NOW, passive)
    # 7d floor min(15, 1.0 * 144h) = 15%; active 5h reserve 25 * 4/5 = 20% -> 20%.
    assert live[0]["reserve_pct"] == pytest.approx(20.0)
    pill = _pills(render_tmux_status(payload, now=NOW, claude_passive=passive))[0]
    assert f"#[bg={reserve_bg_for('colour216')}]" in pill

    # An expired companion Fable window contributes no lock at all.
    expired = {
        "workers": [worker],
        "display_quotas": [
            {
                "driver": "claude",
                "account": "claude_acc01",
                "bucket": "fable",
                "quota_key": "claude_acc01:fable",
                "display_only": True,
                "windows": {"7d": {"used_pct": 90.0, "resets_at": NOW - 10}},
            }
        ],
    }
    assert _fable_used_by_account(expired, NOW) == {}


def test_shared_quota_key_takes_highest_worker_reserve() -> None:
    permissive = _worker("minimax_acc01", "minimax", "minimax_acc01", "default", w7=(20, NOW + 5 * D))
    permissive["quota_policy"] = _policy(b5=100.0, b7=100.0)
    strict = _worker("minimax_work_acc01", "minimax", "minimax_acc01", "default", w7=(20, NOW + 5 * D))
    strict["quota_policy"] = _policy(b5=100.0, b7=85.0)

    entries, _ = _build_entries({"workers": [permissive, strict]}, NOW, None)
    assert len(entries) == 1
    assert entries[0]["reserve_pct"] == pytest.approx(15.0)
    assert f"#[bg={reserve_bg_for('colour218')}]" in render_tmux_status({"workers": [permissive, strict]}, now=NOW)

    # Order-independent: strict worker first still surfaces the 15% reserve.
    entries_rev, _ = _build_entries({"workers": [strict, permissive]}, NOW, None)
    assert entries_rev[0]["reserve_pct"] == pytest.approx(15.0)

    # A single-policy bucket keeps its full max(5h, 7d) planner reserve.
    solo = _worker("neo_acc01", "agy", "agy_acc01", "gemini", w5=(20, NOW + 2 * H), w7=(45, NOW + 6 * D + 2 * H))
    solo["quota_policy"] = _policy(b5=90.0, b7=90.0, max_reserve_5h_pct=10.0, reserve_7d=(1.0, 15.0, 30.0))
    entries_solo, _ = _build_entries({"workers": [solo]}, NOW, None)
    assert entries_solo[0]["reserve_pct"] == pytest.approx(30.0)

    # A later worker without any policy field never lowers the bucket reserve...
    follower = _worker("neo_acc01b", "agy", "agy_acc01", "gemini", w7=(45, NOW + 6 * D + 2 * H))
    entries_keep, _ = _build_entries({"workers": [solo, follower]}, NOW, None)
    assert entries_keep[0]["reserve_pct"] == pytest.approx(30.0)

    # ...and a later worker with a higher explicit reserve raises it.
    higher = _worker("neo_acc01c", "agy", "agy_acc01", "gemini", w7=(45, NOW + 6 * D + 2 * H))
    higher["reserve_pct"] = 45.0
    entries_high, _ = _build_entries({"workers": [solo, higher]}, NOW, None)
    assert entries_high[0]["reserve_pct"] == pytest.approx(45.0)

    # Display-only Fable entries are rendered with a 0% reserve.
    payload = {
        "workers": [solo],
        "display_quotas": [
            {
                "driver": "claude",
                "account": "claude_acc01",
                "bucket": "fable",
                "quota_key": "claude_acc01:fable",
                "display_only": True,
                "windows": {"7d": {"used_pct": 30.0, "resets_at": NOW + 6 * D}},
            }
        ],
    }
    entries_dq, _ = _build_entries(payload, NOW, None)
    assert entries_dq[1]["reserve_pct"] == 0.0
    fable_pill = _pills(render_tmux_status(payload, now=NOW))[1]
    assert f"#[bg={reserve_bg_for('colour216')}]" not in fable_pill


def test_engine_status_to_render_marks_reserve_only_on_reserving_pills(tmp_path: Path) -> None:
    import yaml
    from agent_broker.config import DEFAULT_CONFIG_YAML
    from agent_broker.models import QuotaSnapshot, WindowUsage
    from agent_broker.runner import BrokerService

    d = yaml.safe_load(DEFAULT_CONFIG_YAML)
    d["accounts"]["agy_acc01"]["quota_overrides"]["3p"] = {
        "block_above_5h_pct": 100,
        "block_above_7d_pct": 100,
    }
    d["accounts"]["claude_acc01"]["quota_overrides"]["default"].update(
        {"reserve_per_hour_pct": 1.0, "reserve_per_day_pct": 15.0, "max_reserve_pct": 50.0}
    )
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(d), encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")
    cfg, _ = svc.load_config()
    now = time.time()

    def _commit(account: str, subject: str, buckets: list[tuple[str, dict[str, WindowUsage]]]) -> None:
        pseq = svc.db.acquire_probe_lease(account, 10.0, now=now)
        assert pseq is not None
        svc.db.commit_probe_snapshot(
            cfg,
            account,
            subject,
            "fp1",
            pseq,
            now - 2,
            [
                QuotaSnapshot(
                    quota_scope_id="",
                    driver=cfg.accounts[account].driver,
                    bucket=bucket,
                    windows=windows,
                    ordinary_usage_allowed=True,
                    probe_seq=pseq,
                    probe_started_at=now - 2,
                    observed_at=now - 1,
                )
                for bucket, windows in buckets
            ],
            now=now,
        )

    _commit(
        "agy_acc01",
        "agy-user@example.com",
        [
            (
                "gemini",
                {"7d": WindowUsage("7d", 45.0, now + 6 * D), "5h": WindowUsage("5h", 20.0, now + 2 * H)},
            ),
            ("3p", {"7d": WindowUsage("7d", 10.0, now + 6 * D)}),
        ],
    )
    _commit(
        "claude_acc01",
        "u@example.com:org-1",
        [
            (
                "default",
                {"7d": WindowUsage("7d", 20.0, now + 6 * D), "5h": WindowUsage("5h", 10.0, now + 2 * H)},
            ),
            ("fable", {"7d": WindowUsage("7d", 30.0, now + 6 * D)}),
        ],
    )
    _commit("codex_acc01", "codex-user@example.com", [("default", {"7d": WindowUsage("7d", 60.0, now + 5 * D)})])

    st = svc.engine_status(refresh=False)
    for w in st["workers"]:
        assert isinstance(w["quota_policy"], dict)
        assert isinstance(w["reserve_pct"], float)
    by_worker = {w["quota_key"]: w for w in st["workers"]}
    assert by_worker["agy_acc01:gemini"]["reserve_pct"] == pytest.approx(30.0)
    assert by_worker["agy_acc01:3p"]["reserve_pct"] == 0.0
    # Codex only sits in review + announce_fallback work tiers -> 100% review-reserved display tone.
    assert by_worker["codex_acc01:default"]["reserve_pct"] == pytest.approx(100.0)
    # Fable 30% used -> reserve_fable 35% > planner floor 15%, capped at 50%.
    assert by_worker["claude_acc01:default"]["reserve_pct"] == pytest.approx(35.0)

    before = copy.deepcopy(st)
    wide = {strip_tmux_tags(p).split()[0]: p for p in _pills(render_tmux_status(st, now=now))}
    assert set(wide) == {"AGY-G", "AGY-3P", "Claude", "Codex", "Fable"}
    agy_res = reserve_bg_for("colour116")
    cld_res = reserve_bg_for("colour216")
    cdx_res = reserve_bg_for("colour111")
    assert agy_res == "colour73" and cld_res == "colour209" and cdx_res == "colour75"
    assert f"#[bg={agy_res}]" in wide["AGY-G"]
    assert f"#[bg={cld_res}]" in wide["Claude"]
    assert f"#[bg={cdx_res}]" in wide["Codex"] and "#[bg=colour111]" not in wide["Codex"]
    for neutral, res_bg in (("AGY-3P", reserve_bg_for("colour117")), ("Fable", reserve_bg_for("colour216"))):
        assert f"#[bg={res_bg}]" not in wide[neutral]
    # Narrow folds 3P into AGY and Fable into CL: AGY, CL and review-reserved CX carry reserve tones.
    narrow = {strip_tmux_tags(p).split()[0]: p for p in _pills(render_tmux_status(st, now=now, narrow=True))}
    assert set(narrow) == {"AGY", "CL", "CX"}
    assert f"#[bg={agy_res}]" in narrow["AGY"]
    assert f"#[bg={cld_res}]" in narrow["CL"]
    assert f"#[bg={cdx_res}]" in narrow["CX"] and "#[bg=colour111]" not in narrow["CX"]
    # The payload is never mutated by rendering.
    assert st == before
