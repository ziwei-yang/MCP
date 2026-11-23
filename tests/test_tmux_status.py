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
    PILL_END,
    PILL_GAP,
    _to_float,
    collect_active_subagents,
    escape_tmux,
    fmt_left,
    has_active_5h,
    load_claude_passive_cache,
    pct_style,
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


def test_wide_renders_distinct_background_pills_without_pipe_separator() -> None:
    line = render_tmux_status(_payload(), now=NOW)
    assert "|" not in strip_tmux_tags(line)
    pills = _pills(line)
    assert len(pills) == 4  # deduplicated by quota_key
    expected = [
        ("colour23", "colour87", "AGY-G"),
        ("colour24", "colour117", "AGY-3P"),
        ("colour53", "colour213", "Claude"),
        ("colour17", "colour75", "Codex"),
    ]
    for pill, (bg, label_fg, label) in zip(pills, expected):
        assert pill.startswith(f"#[bg={bg}]#[fg=colour255] ")
        assert f"#[fg={label_fg}]#[bright]{label}#[nobright]#[fg=colour255]" in pill
        assert pill.endswith(f" {PILL_END}")
        # Background is never reset mid-pill.
        assert pill.count("#[bg=default]") == 1
        assert pill.count("#[bg=") == 2
    assert strip_tmux_tags(line) == (
        " AGY-G 5h 12% 7d 45% 2D20H "
        " "
        " AGY-3P 7d 0% 6D1H "
        " "
        " Claude 5h 34% 7d 97% 2D20H "
        " "
        " Codex 5h 5% 7d 60% 5D3H "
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
    assert line.startswith("#[bg=colour236]#[fg=colour255] #[fg=colour255]#[bright]GROK#[nobright]")
    assert strip_tmux_tags(line) == " GROK 7d 10% 3H "
    narrow = render_tmux_status(payload, now=NOW, narrow=True)
    assert strip_tmux_tags(narrow) == " GR 7d 10% 3H "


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

    assert text((0, None)) == " Codex 7d 10% "
    assert text((0, NOW - 10)) == " Codex 7d 10% "  # expired window
    assert text(None) == " Codex 7d 10% "
    assert text((0, NOW + 600)) == " Codex 5h 0% 7d 10% "  # running window, nothing used yet
    assert text((22, None)) == " Codex 5h 22% 7d 10% "


def test_7d_countdown_formatting() -> None:
    assert fmt_left(NOW + 2 * D + 20 * H + 59, NOW) == "2D20H"
    assert fmt_left(NOW + 2 * D, NOW) == "2D0H"
    assert fmt_left(NOW + 5 * H + 1200, NOW) == "5H"
    assert fmt_left(NOW + 1800, NOW) == "<1H"
    assert fmt_left(NOW - 1, NOW) == ""
    assert fmt_left(NOW, NOW) == ""
    assert fmt_left(None, NOW) == ""
    assert fmt_left("garbage", NOW) == ""

    def text(resets: float | None) -> str:
        p = {"workers": [_worker("c", "codex", "codex_acc01", "default", w7=(97, resets))]}
        return strip_tmux_tags(render_tmux_status(p, now=NOW))

    assert text(NOW + 2 * D + 20 * H + 5) == " Codex 7d 97% 2D20H "
    assert text(NOW + 5 * H + 5) == " Codex 7d 97% 5H "
    assert text(NOW + 59) == " Codex 7d 97% <1H "
    assert text(NOW - 100) == " Codex 7d 97% "
    assert text(None) == " Codex 7d 97% "


def test_missing_windows_render_question_mark() -> None:
    p = {"workers": [_worker("c", "codex", "codex_acc01", "default")]}
    assert strip_tmux_tags(render_tmux_status(p, now=NOW)) == " Codex ? "


def test_percentage_color_thresholds() -> None:
    assert pct_style(0) == "#[fg=colour82]0%#[fg=colour255]"
    assert pct_style(50) == "#[fg=colour82]50%#[fg=colour255]"
    assert pct_style(51) == "#[fg=colour226]51%#[fg=colour255]"
    assert pct_style(80) == "#[fg=colour226]80%#[fg=colour255]"
    assert pct_style(81) == "#[fg=colour203]#[bright]81%#[nobright]#[fg=colour255]"
    assert pct_style(97.4) == "#[fg=colour203]#[bright]97%#[nobright]#[fg=colour255]"
    for p in (0, 50, 51, 80, 81, 100):
        assert "bg=" not in pct_style(p)
        assert pct_style(p).endswith("#[fg=colour255]")

    line = render_tmux_status(_payload(), now=NOW)
    assert "#[fg=colour203]#[bright]97%#[nobright]#[fg=colour255]" in line
    assert "#[fg=colour226]60%#[fg=colour255]" in line
    assert "#[fg=colour82]12%#[fg=colour255]" in line


def test_stale_indicator_for_non_fresh_or_probe_error() -> None:
    stale = "#[fg=colour246]~#[fg=colour255]"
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
    assert f"Claude#[nobright]#[fg=colour255]{stale} " in pills[1]
    assert f"AGY-G#[nobright]#[fg=colour255]{stale} " in pills[2]
    assert stale not in pills[3]
    assert strip_tmux_tags(pills[1]).startswith(" Claude~ 7d")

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
    assert texts[4] == " Codex#2 7d 20% 4H "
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
    assert wide == [" AGY#1-G 7d 10% ", " AGY#1-3P 7d 20% ", " AGY#2-G 7d 30% ", " AGY#2-3P 7d 40% "]
    narrow = [strip_tmux_tags(p) for p in _pills(render_tmux_status(payload, now=NOW, narrow=True))]
    assert narrow == [" AGY#1 7d 10% (3P 20%) ", " AGY#2 7d 30% (3P 40%) "]


# ---------------------------------------------------------------------------
# Narrow folding
# ---------------------------------------------------------------------------


def test_narrow_folds_agy_3p_inline() -> None:
    line = render_tmux_status(_payload(), now=NOW, narrow=True)
    assert strip_tmux_tags(line) == (
        " AGY 5h 12% 7d 45% 2D20H (3P 0%) "
        " "
        " CL 5h 34% 7d 97% 2D20H "
        " "
        " CX 5h 5% 7d 60% 5D3H "
    )
    pills = _pills(line)
    assert pills[0].startswith("#[bg=colour23]")
    assert pills[1].startswith("#[bg=colour53]")
    assert pills[2].startswith("#[bg=colour17]")

    payload = _payload()
    payload["workers"][1]["windows"]["5h"] = {"used_pct": 3, "resets_at": NOW + H}
    folded = strip_tmux_tags(_pills(render_tmux_status(payload, now=NOW, narrow=True))[0])
    assert folded == " AGY 5h 12% 7d 45% 2D20H (3P 3%/0%) "


def test_narrow_keeps_orphan_3p_bucket_as_own_pill() -> None:
    payload = {"workers": [_worker("p", "agy", "agy_acc01", "3p", w7=(5, None))]}
    line = render_tmux_status(payload, now=NOW, narrow=True)
    assert line.startswith("#[bg=colour24]")
    assert strip_tmux_tags(line) == " AGY-3P 7d 5% "


def test_visible_width_limits_for_four_worker_dataset() -> None:
    wide, narrow = render_tmux_pair(_payload(), now=NOW)
    assert visible_width(wide) <= 105
    assert visible_width(narrow) <= 88
    assert visible_width(narrow) < visible_width(wide)
    assert len(strip_tmux_tags(wide)) == visible_width(wide)
    assert re.search(r"#\[", strip_tmux_tags(wide)) is None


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
    assert strip_tmux_tags(pills[2]) == " Claude 5h 71% 7d 99% 5H "
    # Other drivers untouched.
    assert strip_tmux_tags(pills[3]) == " Codex 5h 5% 7d 60% 5D3H "


def test_claude_passive_ignored_when_older_or_not_planner_shared() -> None:
    passive = (NOW - 3600, {"seven_day": {"used_percentage": 1, "resets_at": None}})
    pills = _pills(render_tmux_status(_payload(), now=NOW, claude_passive=passive))
    assert strip_tmux_tags(pills[2]) == " Claude 5h 34% 7d 97% 2D20H "

    payload = _payload()
    for w in payload["workers"]:
        w["planner_shared"] = False
    fresh = (NOW, {"seven_day": {"used_percentage": 1, "resets_at": None}})
    pills = _pills(render_tmux_status(payload, now=NOW, claude_passive=fresh))
    assert strip_tmux_tags(pills[2]) == " Claude 5h 34% 7d 97% 2D20H "


def test_claude_passive_partial_merge_keeps_other_window() -> None:
    passive = (NOW, {"seven_day": {"used_percentage": 10, "resets_at": None}, "five_hour": {}})
    pills = _pills(render_tmux_status(_payload(), now=NOW, claude_passive=passive))
    assert strip_tmux_tags(pills[2]) == " Claude 5h 34% 7d 10% "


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
    write_tmux_cache_files(cache_dir, "W2", "N2")
    assert wide_p.read_text(encoding="utf-8") == "W2\n"
    assert sorted(x.name for x in cache_dir.iterdir()) == ["rendered_narrow.txt", "rendered_wide.txt"]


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
    assert " CL 5h 34% 7d 12% 5H " in strip_tmux_tags(out)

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
    assert fmt_left(_iso_utc(NOW + 2 * D + 5 * H + 30), NOW) == "2D5H"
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
    assert strip_tmux_tags(pills[2]) == " Claude 5h 0% 7d 64% 3D4H "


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
    assert pills == [" Codex ? ", " Claude ? ", " AGY-G 7d 25% "]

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
    assert pills[0].startswith("#[bg=colour23]")
    assert pills[1].startswith("#[bg=colour24]")
    assert pills[2].startswith("#[bg=colour22]#[fg=colour255] #[fg=colour120]#[bright]AGY-A#[nobright]")
    assert strip_tmux_tags(pills[2]) == " AGY-A 7d 30% 2H "

    narrow_pills = _pills(render_tmux_status(payload, now=NOW, narrow=True))
    assert len(narrow_pills) == 2
    assert narrow_pills[1].startswith("#[bg=colour22]#[fg=colour255] #[fg=colour120]#[bright]AGY-A#[nobright]")
    assert strip_tmux_tags(narrow_pills[1]) == " AGY-A 7d 30% 2H "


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
    "bg=colour94", "fg=colour255", "fg=colour220", "fg=colour246",
    "bright", "nobright", "bg=default", "fg=default",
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
    assert pill.startswith("#[bg=colour94]#[fg=colour255] #[fg=colour220]#[bright]> gpt-6.2-sol#[nobright]")
    assert pill.endswith(" " + PILL_END)
    assert pill.endswith("#[bg=default]#[fg=default]#[nobright]")
    directives, visible = _tmux_tokens(pill)
    assert set(directives) <= _ACTIVE_DIRECTIVES
    assert visible == " > gpt-6.2-sol | Fix tmux bar: tool: read_file a/b.py "
    assert strip_tmux_tags(pill) == visible
    # The quota pills before it are untouched.
    assert _pills(line)[:-1] == _pills(base)


def test_active_pill_wide_truncates_and_omits_missing_progress() -> None:
    a = _active(title="Implement the brand new router quota fallback", progress="tool: run_command pytest -q tests/test_tmux_status.py")
    pill = _split_active(render_tmux_status(_payload(), now=NOW, active_subagents=[a]), render_tmux_status(_payload(), now=NOW))
    _, visible = _tmux_tokens(pill)
    assert visible.startswith(" > gpt-6.2-sol | ")
    title_part, prog_part = visible[len(" > gpt-6.2-sol | "):-1].split(": ", 1)
    assert len(title_part) <= 20 and title_part.endswith("..")
    assert len(prog_part) <= 24 and prog_part.endswith("..")
    assert visible.isascii()

    for prog in (None, ""):
        pill = _split_active(
            render_tmux_status(_payload(), now=NOW, active_subagents=[_active(progress=prog)]),
            render_tmux_status(_payload(), now=NOW),
        )
        assert _tmux_tokens(pill)[1] == " > gpt-6.2-sol | Fix tmux bar "


def test_active_pill_multiple_subagents_wide_and_narrow() -> None:
    actives = [
        _active(model="claude-opus-5-5-high", title="Review patch", progress="tool: Bash pytest"),
        _active(model="gemini-4-neon-high", title="Other task", progress="cmd: ls"),
    ]
    wide, narrow = render_tmux_pair(_payload(), now=NOW, active_subagents=actives)
    base_w, base_n = render_tmux_pair(_payload(), now=NOW)
    pill_w = _split_active(wide, base_w)
    pill_n = _split_active(narrow, base_n)
    assert pill_w.startswith("#[bg=colour94]#[fg=colour255] #[fg=colour220]#[bright]>2 claude-opus-5-5-high#[nobright]")
    assert _tmux_tokens(pill_w)[1] == " >2 claude-opus-5-5-high | Review patch: tool: Bash pytest "
    # Narrow keeps title (<=14) and compact progress (<=14) even when n > 1.
    assert _tmux_tokens(pill_n)[1] == " >2 claude-opus-5-5-high Review patch: tool: Bash p.. "
    assert pill_n.endswith(PILL_END)
    assert "gemini-4-neon-high" not in wide
    actives.append(_active(model="m3"))
    assert _tmux_tokens(_split_active(render_tmux_status(_payload(), narrow=True, now=NOW, active_subagents=actives), base_n))[1] == " >3 claude-opus-5-5-high Review patch: tool: Bash p.. "
    actives[0] = _active(model="claude-opus-5-5-high", title="Review patch", progress=None)
    assert _tmux_tokens(_split_active(render_tmux_status(_payload(), narrow=True, now=NOW, active_subagents=actives), base_n))[1] == " >3 claude-opus-5-5-high Review patch "


def test_active_pill_narrow_single_subagent() -> None:
    base_n = render_tmux_status(_payload(), narrow=True, now=NOW)
    line = render_tmux_status(
        _payload(), narrow=True, now=NOW,
        active_subagents=[_active(model="gemini-4-neon-high", title="Refactor the router module")],
    )
    pill = _split_active(line, base_n)
    assert pill.startswith("#[bg=colour94]#[fg=colour255] #[fg=colour220]#[bright]> gemini-4-neon-high#[nobright]")
    visible = _tmux_tokens(pill)[1]
    assert visible == " > gemini-4-neon-high Refactor the..: tool: read_f.. "
    title_part, prog_part = visible[len(" > gemini-4-neon-high "):-1].split(": ", 1)
    assert len(title_part) <= 14 and len(prog_part) <= 14
    # Progress omitted cleanly when absent.
    for prog in (None, ""):
        no_prog = render_tmux_status(
            _payload(), narrow=True, now=NOW,
            active_subagents=[_active(model="gemini-4-neon-high", title="Short", progress=prog)],
        )
        assert _tmux_tokens(_split_active(no_prog, base_n))[1] == " > gemini-4-neon-high Short "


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
        assert "colour94" not in base
    assert render_tmux_pair(_payload(), now=NOW, active_subagents=[]) == render_tmux_pair(_payload(), now=NOW)
    # Empty payload + active subagent still renders the pill after the placeholder.
    line = render_tmux_status({}, now=NOW, active_subagents=[_active()])
    assert line.startswith("#[fg=colour246]AI usage: no workers#[fg=default]" + PILL_GAP + "#[bg=colour94]")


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
) -> None:
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT OR IGNORE INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, "
            "created_at, updated_at) VALUES (?, ?, 'worktree', '/r', '/r', 'main', 'abc', ?, ?)",
            (task_id, role, started_at, started_at),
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
    assert first["role"] == "coder"
    assert first["worker_id"] == "worker_x"
    assert first["status"] == "running"
    assert first["title"] == "Fix ##42 tmux status"  # '#' escaped for tmux
    assert first["latest_progress"] == "tool: read_file src/app.py"

    assert second["model_id"] == "claude-opus-5-5-high"
    assert second["role"] == "reviewer"
    assert second["status"] == "starting"
    assert second["title"] == "Review ##[fg=red] patch"
    assert second["latest_progress"] is None  # never a prior attempt's stale progress

    wide = render_tmux_status(_payload(), now=NOW, active_subagents=active)
    pill = _split_active(wide, render_tmux_status(_payload(), now=NOW))
    directives, visible = _tmux_tokens(pill)
    assert set(directives) <= _ACTIVE_DIRECTIVES
    # latest_progress is clipped to 24 visible chars with an ASCII ".." in the pill.
    assert visible == " >2 gemini-4-neon-high | Fix #42 tmux status: tool: read_file src/ap.. "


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
    assert len(active[0]["title"]) <= 24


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
    assert sorted(x.name for x in cache_dir.iterdir()) == ["rendered_narrow.txt", "rendered_wide.txt"]


def test_cli_tmux_status_with_state_dir_shows_active_pill(
    cli_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "BrokerService", _no_service)
    state_dir = tmp_path / "state"
    _seed_two_active(state_dir)
    cache_dir = tmp_path / "cache"
    missing_claude = str(tmp_path / "no_such_rate_limits.json")
    common = ["tmux-status", "--from-json", str(cli_env), "--claude-cache", missing_claude,
              "--write-cache-dir", str(cache_dir)]

    assert cli.main([*common, "--state-dir", str(state_dir)]) == 0
    out = capsys.readouterr().out
    wide, narrow = render_tmux_pair(_payload(), now=NOW, active_subagents=collect_active_subagents(state_dir))
    assert out == wide + "\n"
    assert "#[bg=colour94]" in out
    assert "gemini-4-neon-high" in out
    assert (cache_dir / "rendered_wide.txt").read_text(encoding="utf-8") == wide + "\n"
    assert (cache_dir / "rendered_narrow.txt").read_text(encoding="utf-8") == narrow + "\n"
    assert (cache_dir / "has_active").is_file()

    assert cli.main([*common, "--state-dir", str(state_dir), "--narrow", "--quiet"]) == 0
    assert capsys.readouterr().out == ""

    # --no-active: identical to the quota-only rendering and the marker is removed.
    assert cli.main([*common, "--state-dir", str(state_dir), "--no-active"]) == 0
    assert capsys.readouterr().out == render_tmux_pair(_payload(), now=NOW)[0] + "\n"
    assert not (cache_dir / "has_active").exists()

    # Subagents complete -> pill disappears.
    import sqlite3

    conn = sqlite3.connect(str(state_dir / "state.db"))
    conn.execute("UPDATE attempts SET status='completed'")
    conn.commit()
    conn.close()
    assert cli.main([*common, "--state-dir", str(state_dir)]) == 0
    out = capsys.readouterr().out
    assert out == render_tmux_pair(_payload(), now=NOW)[0] + "\n"
    assert "colour94" not in out
    assert not (cache_dir / "has_active").exists()


def test_cli_tmux_status_default_state_dir_from_env(
    cli_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "BrokerService", _no_service)
    state_dir = tmp_path / "env_state"
    _seed_two_active(state_dir)
    monkeypatch.setenv("AGENT_BROKER_STATE_DIR", str(state_dir))
    assert cli.main(["tmux-status", "--from-json", str(cli_env), "--claude-cache", str(tmp_path / "x.json")]) == 0
    assert ">2 gemini-4-neon-high" in capsys.readouterr().out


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
