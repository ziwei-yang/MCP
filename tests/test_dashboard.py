"""T10: terminal summary + self-contained offline HTML dashboard + snapshot + four CLI subcommands (plan §5 / §6 T10)."""

from __future__ import annotations

from datetime import date, datetime, time as dtime, timedelta
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

import pytest

from agent_broker import analytics, cli
from agent_broker.analytics import MANUAL_CONFIRM_NOTE, SECTION_TITLES, Metric, build_report, make_section, section_to_dict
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
    q1_rows = [
        {"period": f"cycle:2026-11-{d:02d}", "scope": scope, "channel": "broker", "peak_offpeak": "all",
         "burned_pct": 20.0 + d, "cost_usd": 100.0 + d, "cost_per_1pct": 4.0 + d / 10 + off, "status": "ok"}
        for d in (3, 10, 17, 24) for scope, off in (("claude:h1:default", 0.0), ("codex:h2:default", 1.5))
    ]
    q3_rows = [
        {"kind": "role_duration", "role": "review", "model_id": "model-a", "peak_offpeak": "all", "n": 30,
         "p50": 120.0, "p90": 300.0, "unit": "seconds", "status": "ok"},
        {"kind": "role_duration", "role": "review", "model_id": "model-b", "peak_offpeak": "all", "n": 30,
         "p50": 90.0, "p90": 200.0, "unit": "seconds", "status": "ok"},
    ]
    q5_rows = [
        {"model_id": "model-a", "role": "review", "n": 30, "p50_cost_usd": 1.0, "p90_cost_usd": 2.0,
         "p95_cost_usd": 2.5, "current_7d": 1.0, "suggest_7d": 2.0, "current_5h": 10.0, "suggest_5h": 12.0,
         "recommendation": "raise", "status": "ok", "note": MANUAL_CONFIRM_NOTE},
        {"model_id": "model-b", "role": "explore", "n": 25, "p50_cost_usd": 0.5, "p90_cost_usd": 0.8,
         "p95_cost_usd": 0.9, "current_7d": 3.0, "suggest_7d": 3.0, "current_5h": None, "suggest_5h": None,
         "recommendation": "keep", "status": "ok", "note": MANUAL_CONFIRM_NOTE},
    ]
    q6_rows = [
        {"kind": "roi", "account_id": "acc1", "plan": "Max", "monthly_cost_usd": 200.0, "api_equiv_usd": 400.0,
         "roi": 2.0, "main_chat_keys": ["claude:default"], "status": "ok"},
        {"kind": "roi", "account_id": "acc2", "plan": "Pro", "monthly_cost_usd": 20.0, "api_equiv_usd": 10.0,
         "roi": 0.5, "main_chat_keys": [], "status": "ok"},
    ]
    secs = [
        make_section(1, SECTION_TITLES[1], [_m("unattributed_pct", 0.05, "ratio"),
                                            _m("cost_per_1pct_median", 4.2, "usd_per_pct")], q1_rows),
        make_section(2, SECTION_TITLES[2], [_m("track_a_pairs", 12, "pairs")],
                     [{"track": "A", "pair_key": "model-a|model-b", "n_pairs": 12, "cost_ratio": 1.4, "status": "ok"}]),
        make_section(3, SECTION_TITLES[3], [_m("role_duration_attempts", 60, "attempts")], q3_rows),
        make_section(4, SECTION_TITLES[4], [_m("confirmed_early_resets", 4, "events")],
                     [{"driver": "claude", "scope": "claude:h1:default", "early_clear_count": 4, "rank": 1,
                       "last_event_at": 1_797_000_000.0, "status": "ok"}]),
        make_section(5, SECTION_TITLES[5], [_m("groups", 2, "model_role"),
                                            _m("manual_confirmation", None, "", "ok", 0, MANUAL_CONFIRM_NOTE)], q5_rows),
        make_section(6, SECTION_TITLES[6], [_m("benchmark_cost", 9.5, "usd")], q6_rows),
        make_section(7, SECTION_TITLES[7], [_m("adoption_rate", 0.6, "ratio")],
                     [{"kind": "adoption", "suggested": 30, "adopted": 18, "adoption_rate": 0.6, "status": "ok"}]),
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
        _m("track_a_pairs", 3, "pairs", "insufficient_sample", 3, "min_pair_n=10")], [
        {"track": "A", "pair_key": "a|b", "n_pairs": 3, "status": "insufficient_sample"}]))
    q3 = section_to_dict(make_section(3, SECTION_TITLES[3], [
        _m("tokens_per_second_stream", None, "tokens_per_second", "field_missing", 0,
           "per-message stream timing not collected")], []))
    q6 = section_to_dict(make_section(6, SECTION_TITLES[6], [
        _m("unattributed_pct", 0.4, "ratio", "high_unattributed", 5, "external usage")], secs[5]["rows"]))
    secs[1], secs[2], secs[5] = q2, q3, q6
    return _report(secs, warnings=["subscriptions_missing"])


def evil_report() -> dict[str, Any]:
    secs = _normal_sections()
    secs[0]["title"] = EVIL
    secs[0]["rows"][0]["scope"] = EVIL
    secs[4]["rows"][0]["model_id"] = EVIL
    secs[1]["metrics"][0]["note"] = EVIL
    secs[1]["status"] = "insufficient_sample"
    return _report(secs, db_path=EVIL, warnings=[EVIL])


def weird_values_report() -> dict[str, Any]:
    secs = _normal_sections()
    secs[0]["rows"][0]["cost_per_1pct"] = float("nan")
    secs[0]["rows"][1]["cost_per_1pct"] = float("inf")
    secs[4]["rows"][0]["p90_cost_usd"] = None
    secs[5]["rows"][0]["roi"] = None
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


def test_terminal_has_all_seven_questions_with_3_to_6_lines_each() -> None:
    text = render_terminal(normal_report())
    blocks = _blocks(text)
    assert sorted(blocks) == [1, 2, 3, 4, 5, 6, 7]
    for q, lines in blocks.items():
        assert SECTION_TITLES[q] in lines[0]
        assert 3 <= len(lines) <= 6, (q, lines)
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
        q5 = _blocks(render_terminal(rep))[5]
        assert "建议需人工确认" in q5[-1]
    q5 = "\n".join(_blocks(render_terminal(normal_report()))[5])
    assert "model-a" in q5 and "raise" in q5


def test_terminal_missing_and_empty_db(tmp_path: Path) -> None:
    for rep in (missing_db_report(tmp_path), empty_db_report(tmp_path)):
        text = render_terminal(rep)
        blocks = _blocks(text)
        assert sorted(blocks) == [1, 2, 3, 4, 5, 6, 7]
        assert all(3 <= len(b) <= 6 for b in blocks.values())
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


def test_html_charts_drawn_from_rows() -> None:
    page = render_html(normal_report())
    q1 = re.search(r'id="q1".*?</section>', page, re.S).group(0)
    assert 'class="chart line"' in q1 and "<polyline" in q1
    q6 = re.search(r'id="q6".*?</section>', page, re.S).group(0)
    assert 'class="chart bar"' in q6 and "<rect" in q6 and "acc1" in q6
    q5 = re.search(r'id="q5".*?</section>', page, re.S).group(0)
    assert 'class="chart quantile"' in q5 and "<circle" in q5
    assert "<table" in page and 'data-v="' in page


def test_html_empty_charts_show_placeholder(tmp_path: Path) -> None:
    page = render_html(empty_db_report(tmp_path))
    assert "chart-empty" in page and "暂无数据" in page
    assert not FORBIDDEN.search(page)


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
