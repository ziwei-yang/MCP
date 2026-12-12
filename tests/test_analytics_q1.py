"""V2-T1 — analytics v2 基础件 + Q1（plan_v2.md 第 1 部分 / 第 2 部分 §6.1、§6.3）。"""

from __future__ import annotations

from dataclasses import fields
import hashlib
from pathlib import Path
import sqlite3
from types import MappingProxyType
from typing import Any

import pytest

from agent_broker.analytics import (
    BENCHMARK_ORIGIN,
    METHODOLOGY_DOCS,
    STATUS_ORDER,
    SYNTHETIC_MODELS,
    Metric,
    Section,
    _assign_reset_clusters,
    build_report,
    section_to_dict,
)
from agent_broker.db import BrokerDB
from agent_broker.subscriptions import DEFAULT_THRESHOLDS, PlanChange, Subscription, Subscriptions

T0 = 1_796_169_600.0  # 2026-12-02 00:00:00 UTC (whole hour)
H = 3600.0
D = 86400.0
SINCE = T0 - H
UNTIL = T0 + 6 * D
PRICE = {"input": 1.0, "cache_read": 0.1, "cache_write": 1.25, "output": 10.0}
SC = "claude:h1:default"
ACC = "claude_acc01"


def _sub(account_id: str, *, changes: tuple[float, ...] = (), window_type: str = "weekly") -> Subscription:
    return Subscription(
        account_id=account_id, plan="Max", monthly_cost_usd=200.0, currency="USD", effective_from=None,
        effective_to=None, window_type=window_type, notes=None,
        changes=tuple(PlanChange(date=d, kind="upgrade") for d in changes),
    )


def _subs(*subs: Subscription) -> Subscriptions:
    th = dict(DEFAULT_THRESHOLDS)
    th["cost_per_1pct_ref"] = None
    po = {"test-model": PRICE, "claude-opus-5-5": PRICE}
    return Subscriptions(
        accounts=MappingProxyType({s.account_id: s for s in subs}),
        price_overrides=MappingProxyType({k: MappingProxyType(v) for k, v in po.items()}),
        thresholds=MappingProxyType(th),
        loaded=True,
    )


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.path = tmp_path / "state.db"
        BrokerDB(self.path)
        self.conn = sqlite3.connect(self.path)
        self.n = 0

    def quota(self, scope: str, samples: list[tuple[float, float]], *, resets: float | None = None) -> None:
        drv, _, bucket = scope.split(":")
        for obs, used in samples:
            self.conn.execute(
                "INSERT INTO quota_history(observed_at, quota_scope_id, driver, bucket, used_7d, resets_7d) "
                "VALUES (?,?,?,?,?,?)",
                (obs, scope, drv, bucket, used, resets),
            )
        self.conn.commit()

    def attempt(self, scope: str, account: str, ended_at: float, *, out: int | None = 1000, inp: int | None = 0,
                model: str = "test-model", origin: str | None = None) -> None:
        self.n += 1
        tid = f"t{self.n}"
        self.conn.execute(
            "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, origin, created_at, "
            "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (tid, "explore", "read_only", "/r", "/r", "main", "abc", origin, ended_at - 60, ended_at),
        )
        self.conn.execute(
            "INSERT INTO turns(task_id, turn_id, prompt, status, created_at, ended_at) VALUES (?,1,'p','completed',?,?)",
            (tid, ended_at - 60, ended_at),
        )
        toks = (inp, 0, 0, out) if out is not None else (None, None, None, None)
        self.conn.execute(
            "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, quota_scope_id, "
            "model_id, pool_name, tier_name, config_generation, runner_pid, runner_start_time, lease_expires_at, "
            "started_at, ended_at, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens) "
            "VALUES (?,?,1,'completed','w',?,?,?,?,'p','t',1,1,'x',?,?,?,?,?,?,?)",
            (f"a{self.n}", tid, account, scope.split(":")[0], scope, model, ended_at, ended_at - 60, ended_at, *toks),
        )
        self.conn.commit()

    def main_chat(self, hour: float, scope_key: str, model: str, out: int, origin: str = "main_chat") -> None:
        self.conn.execute(
            "INSERT INTO main_chat_usage_hourly(hour_bucket, source, scope_key, model, origin, output_tokens, events) "
            "VALUES (?,?,?,?,?,?,1)",
            (int(hour), "claude", scope_key, model, origin, out),
        )
        self.conn.commit()

    def report(self, subs: Subscriptions, **kw: Any) -> dict[str, Any]:
        self.conn.commit()
        kw.setdefault("since", SINCE)
        kw.setdefault("until", UNTIL)
        return build_report(self.path, subs=subs, **kw)


@pytest.fixture()
def env(tmp_path: Path) -> Env:
    e = Env(tmp_path)
    yield e
    e.conn.close()


def q1(report: dict[str, Any]) -> dict[str, Any]:
    (sec,) = [s for s in report["sections"] if s["question"] == 1]
    return sec


def rows(report: dict[str, Any], **match: Any) -> list[dict[str, Any]]:
    return [r for r in q1(report)["rows"] if all(r.get(k) == v for k, v in match.items())]


def one(report: dict[str, Any], **match: Any) -> dict[str, Any]:
    got = rows(report, **match)
    assert len(got) == 1, (match, got)
    return got[0]


# ---------------------------------------------------------------------------
# Section.methodology / METHODOLOGY_DOCS / SYNTHETIC_MODELS
# ---------------------------------------------------------------------------


def test_section_methodology_defaults_to_empty_and_is_passed_through() -> None:
    assert {f.name for f in fields(Section)} >= {"question", "title", "status", "metrics", "rows", "methodology"}
    sec = Section(1, "t", "ok", (), [])
    assert sec.methodology == {}
    assert section_to_dict(sec)["methodology"] == {}


def test_all_seven_methodology_docs_are_complete_and_plain() -> None:
    assert set(METHODOLOGY_DOCS) == {1, 2, 3, 4, 5, 6, 7}
    for q, doc in METHODOLOGY_DOCS.items():
        assert doc["how"] and isinstance(doc["how"], str), q
        assert isinstance(doc["formulas"], list) and doc["formulas"], q
        assert all(isinstance(x, str) and x for x in doc["formulas"]), q
        assert doc["explain"] and isinstance(doc["explain"], str), q
        assert isinstance(doc["caveats"], list) and doc["caveats"], q
        for text in (doc["how"], doc["explain"], *doc["formulas"], *doc["caveats"]):
            assert "{" not in text and "<synthetic>" not in text, (q, text)


def test_report_sections_carry_methodology(env: Env) -> None:
    env.quota(SC, [(T0, 0.0), (T0 + H, 12.0)], resets=T0 + 7 * D)
    rep = env.report(_subs(_sub(ACC)))
    for s in rep["sections"]:
        assert s["methodology"] == METHODOLOGY_DOCS[s["question"]]


def test_synthetic_models_constant() -> None:
    assert SYNTHETIC_MODELS == frozenset({"<synthetic>"})


# ---------------------------------------------------------------------------
# _assign_reset_clusters
# ---------------------------------------------------------------------------


def _s(obs: float, used: float, resets: float | None) -> dict[str, Any]:
    return {"observed_at": obs, "used_7d": used, "resets_7d": resets}


def test_reset_clusters_merge_one_second_jitter() -> None:
    r = T0 + 7 * D
    samples = [_s(T0, 10.0, r - 1), _s(T0 + H, 20.0, r), _s(T0 + 2 * H, 30.0, r + 1)]
    assert len(set(_assign_reset_clusters(samples))) == 1


def test_reset_clusters_ignore_rolling_drift_while_used_is_zero() -> None:
    r = T0 + 7 * D
    samples = [_s(T0, 0.0, r), _s(T0 + H, 0.0, r + 360), _s(T0 + 2 * H, 0.0, r + 720),
               _s(T0 + 3 * H, 12.0, r + 1080)]
    assert len(set(_assign_reset_clusters(samples))) == 1


def test_reset_clusters_split_on_usage_drop_or_reset_jump() -> None:
    r1, r2 = T0 + 7 * D, T0 + 14 * D
    drop = [_s(T0, 60.0, r1), _s(T0 + H, 2.0, r1)]
    assert len(set(_assign_reset_clusters(drop))) == 2
    jump = [_s(T0, 10.0, r1), _s(T0 + H, 12.0, r2)]
    assert len(set(_assign_reset_clusters(jump))) == 2
    no_jump_when_idle = [_s(T0, 0.0, r1), _s(T0 + H, 0.0, r2)]
    assert len(set(_assign_reset_clusters(no_jump_when_idle))) == 1


# ---------------------------------------------------------------------------
# Q1 分子分母同窗口
# ---------------------------------------------------------------------------


def test_q1_numerator_and_denominator_share_one_window(env: Env) -> None:
    first = T0 + 1800
    last = first + 3 * H
    env.quota(SC, [(first, 0.0), (last, 20.0)], resets=first + 7 * D)
    env.attempt(SC, ACC, first - 600, out=999_999)  # 窗口外，绝不计入分子
    env.attempt(SC, ACC, first + 600, out=1_000_000)
    r = one(env.report(_subs(_sub(ACC))), scope=SC)
    assert r["win_start"] == pytest.approx(first)
    assert r["win_end"] == pytest.approx(last)
    assert r["burned_pct"] == pytest.approx(20.0)
    assert r["tokens_output"] == 1_000_000
    assert r["tokens_per_1pct_output"] == pytest.approx(1_000_000 / 20.0)
    assert r["weekly_capacity_tokens"] == pytest.approx(1_000_000 / 20.0 * 100.0)


def test_q1_boundary_hour_buckets_are_reported_not_counted(env: Env) -> None:
    first = T0 + 1800
    last = first + 3 * H
    env.quota(SC, [(first, 0.0), (last, 20.0)], resets=first + 7 * D)
    env.main_chat(T0, "claude:default", "claude-opus-5-5", 1_000_000)  # 跨界首桶
    env.main_chat(T0 + H, "claude:default", "claude-opus-5-5", 2_000_000)  # 完全在窗口内
    env.main_chat(T0 + 2 * H, "claude:default", "claude-opus-5-5", 3_000_000)  # 完全在窗口内
    env.main_chat(last + H, "claude:default", "claude-opus-5-5", 7_000_000)  # 窗口外
    r = one(env.report(_subs(_sub(ACC))), scope=SC)
    assert r["tokens_output"] == 5_000_000
    assert r["boundary_hour_tokens"] == 1_000_000
    assert "boundary" in r["note"] or "跨界" in r["note"]


def test_q1_burned_uses_net_increase_not_sum_of_positive_steps(env: Env) -> None:
    """agy:gemini 形态：59 次小幅回落把 25.33% 虚夸成 109.85%（4.34 倍）。"""
    ups = [5.0] * 21 + [4.85]
    drops = [4.0] * 20 + [4.52]
    used, samples = 0.0, [(T0, 0.0)]
    for i, up in enumerate(ups):
        used += up
        samples.append((T0 + (2 * i + 1) * H, used))
        if i < len(drops):
            used -= drops[i]
            samples.append((T0 + (2 * i + 2) * H, used))
    assert samples[-1][1] == pytest.approx(25.33)
    positive_sum = sum(max(0.0, b[1] - a[1]) for a, b in zip(samples, samples[1:]))
    assert positive_sum == pytest.approx(109.85)
    assert len(set(_assign_reset_clusters([{"observed_at": t, "used_7d": u, "resets_7d": T0 + 7 * D}
                                           for t, u in samples]))) == 1
    env.quota(SC, samples, resets=T0 + 7 * D)
    env.attempt(SC, ACC, T0 + H, out=2_533_000)
    r = one(env.report(_subs(_sub(ACC))), scope=SC)
    assert r["burned_pct"] == pytest.approx(25.33)
    assert r["burned_pct"] != pytest.approx(positive_sum)
    assert r["tokens_per_1pct_total"] == pytest.approx(2_533_000 / 25.33)


def test_q1_below_ten_percent_has_no_per_1pct(env: Env) -> None:
    env.quota(SC, [(T0, 0.0), (T0 + H, 8.0)], resets=T0 + 7 * D)
    env.attempt(SC, ACC, T0 + 600, out=1_000_000)
    r = one(env.report(_subs(_sub(ACC))), scope=SC)
    assert r["burned_pct"] == pytest.approx(8.0)
    assert r["tokens_per_1pct_total"] is None
    assert r["weekly_capacity_tokens"] is None
    assert STATUS_ORDER.index(r["status"]) >= STATUS_ORDER.index("insufficient_sample")
    assert r["tokens_output"] == 1_000_000  # 数字照常展示，不藏


def test_q1_four_token_classes_and_cache_read_share(env: Env) -> None:
    env.quota(SC, [(T0, 0.0), (T0 + 2 * H, 20.0)], resets=T0 + 7 * D)
    env.conn.execute(
        "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, created_at, updated_at) "
        "VALUES ('tk','explore','read_only','/r','/r','main','abc',?,?)", (T0, T0 + H))
    env.conn.execute(
        "INSERT INTO turns(task_id, turn_id, prompt, status, created_at, ended_at) "
        "VALUES ('tk',1,'p','completed',?,?)", (T0, T0 + H))
    env.conn.execute(
        "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, quota_scope_id, "
        "model_id, pool_name, tier_name, config_generation, runner_pid, runner_start_time, lease_expires_at, "
        "started_at, ended_at, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens) "
        "VALUES ('ax','tk',1,'completed','w',?,?,?, 'test-model','p','t',1,1,'x',?,?,?,100,900,50,200)",
        (ACC, "claude", SC, T0, T0, T0 + H))
    env.conn.commit()
    r = one(env.report(_subs(_sub(ACC))), scope=SC)
    assert r["tokens_input"] == 100 and r["tokens_cache_read"] == 900
    assert r["tokens_cache_write"] == 50 and r["tokens_output"] == 200
    assert r["tokens_per_1pct_cache_read"] == pytest.approx(900 / 20.0)
    assert r["cache_read_share"] == pytest.approx(900 / 1250.0)


def test_q1_synthetic_rows_are_filtered_from_both_sources(env: Env) -> None:
    env.quota(SC, [(T0, 0.0), (T0 + 2 * H, 20.0)], resets=T0 + 7 * D)
    env.attempt(SC, ACC, T0 + 600, out=1_000_000, model="<synthetic>")
    env.attempt(SC, ACC, T0 + 900, out=2_000_000)
    env.main_chat(T0, "claude:default", "<synthetic>", 4_000_000)
    r = one(env.report(_subs(_sub(ACC))), scope=SC)
    assert r["tokens_output"] == 2_000_000
    assert r["attempts"] == 1


def test_q1_claude_default_total_bucket_is_flagged_and_not_double_counted(env: Env) -> None:
    fab = "claude:h1:fable"
    env.quota(SC, [(T0, 0.0), (T0 + 2 * H, 20.0)], resets=T0 + 7 * D)
    env.quota(fab, [(T0, 0.0), (T0 + 2 * H, 20.0)], resets=T0 + 7 * D)
    env.main_chat(T0 + H, "claude:fable", "claude-opus-5-5", 1_000_000)
    env.main_chat(T0 + H, "claude:default", "claude-opus-5-5", 2_000_000)
    rep = env.report(_subs(_sub(ACC)))
    d = one(rep, scope=SC)
    f = one(rep, scope=fab)
    assert d["is_combined_bucket"] is True
    assert f["is_combined_bucket"] is False
    assert d["tokens_output"] == 3_000_000
    assert f["tokens_output"] == 1_000_000


def test_q1_trend_verdict_requires_two_comparable_clean_cycles(env: Env) -> None:
    def cycle(start: float, out: int) -> None:
        env.quota(SC, [(start + i * H, float(i)) for i in range(25)], resets=start + 7 * D)
        for i in range(24):
            env.attempt(SC, ACC, start + i * H + 600, out=out, inp=out // 10)

    cycle(T0, 2_000_000)
    cycle(T0 + 30 * H, 1_000_000)
    env.main_chat(T0, "claude:default", "claude-opus-5-5", 1)  # 证明该 scope 有主对话源
    rep = env.report(_subs(_sub(ACC)), until=T0 + 6 * D)
    rs = rows(rep, scope=SC)
    assert len(rs) == 2
    assert all(r["comparable"] for r in rs)
    assert rs[0]["trend_verdict"] == "shrinking"
    assert rs[0]["zero_activity_unattributed_pct"] == pytest.approx(0.0)


def test_q1_trend_verdict_is_observing_without_mainchat_source(env: Env) -> None:
    def cycle(start: float, out: int) -> None:
        env.quota(SC, [(start + i * H, float(i)) for i in range(25)], resets=start + 7 * D)
        for i in range(24):
            env.attempt(SC, ACC, start + i * H + 600, out=out, inp=out // 10)

    cycle(T0, 2_000_000)
    cycle(T0 + 30 * H, 1_000_000)
    rep = env.report(_subs(_sub(ACC)), until=T0 + 6 * D)
    rs = rows(rep, scope=SC)
    assert all(r["trend_verdict"] == "observing" for r in rs)
    assert all(r["mainchat_source_present"] is False for r in rs)
    assert all(r["unattributed_pct"] == 1.0 for r in rs)


def test_q1_zero_activity_unattributed_detects_burn_without_activity(env: Env) -> None:
    env.quota(SC, [(T0 + i * H, float(10 * i)) for i in range(5)], resets=T0 + 7 * D)
    env.attempt(SC, ACC, T0 + 600, out=1_000_000)  # 只有第一个区间有活动
    r = one(env.report(_subs(_sub(ACC))), scope=SC)
    assert r["zero_activity_unattributed_pct"] == pytest.approx(0.75)


def test_q1_saturated_scope_is_flagged(env: Env) -> None:
    env.quota(SC, [(T0, 80.0)] + [(T0 + (i + 1) * H, 99.6) for i in range(6)], resets=T0 + 7 * D)
    r = one(env.report(_subs(_sub(ACC))), scope=SC)
    assert r["saturated"] is True
    assert STATUS_ORDER.index(r["status"]) >= STATUS_ORDER.index("quota_saturated")


# ---------------------------------------------------------------------------
# 只读 / 老库
# ---------------------------------------------------------------------------


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_unmigrated_old_db_read_only_no_crash(tmp_path: Path) -> None:
    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.executescript(
        "CREATE TABLE tasks(task_id TEXT PRIMARY KEY, role TEXT, repo_root TEXT, created_at REAL);"
        "CREATE TABLE attempts(attempt_id TEXT PRIMARY KEY, task_id TEXT, turn_id INTEGER, status TEXT,"
        " account_id TEXT, driver TEXT, quota_scope_id TEXT, model_id TEXT, started_at REAL, ended_at REAL);"
        "CREATE TABLE quota_history(id INTEGER PRIMARY KEY AUTOINCREMENT, observed_at REAL, quota_scope_id TEXT,"
        " driver TEXT, bucket TEXT, used_5h REAL, resets_5h REAL, used_7d REAL, resets_7d REAL);"
    )
    for obs, used in ((T0, 0.0), (T0 + H, 10.0), (T0 + 2 * H, 20.0)):
        c.execute("INSERT INTO quota_history(observed_at, quota_scope_id, driver, bucket, used_7d, resets_7d)"
                  " VALUES (?,?,?,?,?,?)", (obs, SC, "claude", "default", used, T0 + 7 * D))
    c.commit()
    before_tables = sorted(r[0] for r in c.execute("SELECT name FROM sqlite_master"))
    c.close()
    digest = _sha(p)
    rep = build_report(p, subs=_subs(_sub(ACC)), since=SINCE, until=UNTIL)
    assert q1(rep)["status"] == "field_missing"
    assert _sha(p) == digest
    c = sqlite3.connect(p)
    assert sorted(r[0] for r in c.execute("SELECT name FROM sqlite_master")) == before_tables
    c.close()
    assert not (tmp_path / "old.db-wal").exists()


def test_missing_db_file_does_not_create_it(tmp_path: Path) -> None:
    p = tmp_path / "nope" / "state.db"
    rep = build_report(p, subs=_subs(), since=SINCE, until=UNTIL)
    assert q1(rep)["status"] == "field_missing"
    assert not p.exists()


def test_empty_quota_history_still_returns_methodology(env: Env) -> None:
    rep = env.report(_subs(_sub(ACC)))
    sec = q1(rep)
    assert sec["rows"] == []
    assert sec["status"] in ("insufficient_sample", "field_missing")
    assert sec["methodology"]["how"]


def test_benchmark_origin_constant_unchanged() -> None:
    assert BENCHMARK_ORIGIN == "benchmark"
