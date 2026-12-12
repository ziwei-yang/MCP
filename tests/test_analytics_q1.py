"""T7 — analytics skeleton + Q1 (plan §2.4 unattributed, §3.1–§3.3 Q1)."""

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
    STATUS_ORDER,
    Metric,
    Section,
    build_report,
)
from agent_broker.db import BrokerDB
from agent_broker.subscriptions import DEFAULT_THRESHOLDS, PlanChange, Subscription, Subscriptions

T0 = 1_796_169_600.0  # 2026-12-02 00:00:00 UTC (whole hour)
H = 3600.0
D = 86400.0
R = T0 + 5 * D
SINCE = T0 - H
UNTIL = T0 + 4 * D
PRICE = {"input": 1.0, "cache_read": 0.1, "cache_write": 1.25, "output": 10.0}  # USD / 1M tokens
M20 = 2_000_000  # 2M output tokens == $20 at PRICE


def _sub(account_id: str, *, changes: tuple[float, ...] = (), window_type: str = "weekly") -> Subscription:
    return Subscription(
        account_id=account_id, plan="Max", monthly_cost_usd=200.0, currency="USD", effective_from=None,
        effective_to=None, window_type=window_type, notes=None,
        changes=tuple(PlanChange(date=d, kind="upgrade") for d in changes),
    )


def _subs(*subs: Subscription, ref: Any = None, prices: dict[str, dict[str, float]] | None = None) -> Subscriptions:
    th = dict(DEFAULT_THRESHOLDS)
    th["cost_per_1pct_ref"] = ref
    po = {"test-model": PRICE, "claude-fable-5-2": PRICE, "claude-opus-5-5": PRICE}
    po.update(prices or {})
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

    def quota(self, scope: str, samples: list[tuple[float, float]], *, resets: float = R) -> None:
        drv, _, bucket = scope.split(":")
        for obs, used in samples:
            self.conn.execute(
                "INSERT INTO quota_history(observed_at, quota_scope_id, driver, bucket, used_7d, resets_7d) "
                "VALUES (?,?,?,?,?,?)",
                (obs, scope, drv, bucket, used, resets),
            )
        self.conn.commit()

    def attempt(
        self,
        scope: str,
        account: str,
        ended_at: float,
        *,
        out: int | None = M20,
        model: str = "test-model",
        origin: str | None = None,
        inp: int | None = 0,
    ) -> None:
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


SC = "claude:h1:default"
ACC = "claude_acc01"


def _six_hour_samples(useds: list[float], start: float = T0) -> list[tuple[float, float]]:
    return [(start + i * 6 * H, u) for i, u in enumerate(useds)]


# ---------------------------------------------------------------------------
# skeleton
# ---------------------------------------------------------------------------


def test_public_constants_and_dataclasses() -> None:
    assert STATUS_ORDER == ("ok", "insufficient_sample", "quota_saturated", "high_unattributed", "field_missing")
    assert BENCHMARK_ORIGIN == "benchmark"
    assert {f.name for f in fields(Metric)} >= {"key", "value", "unit", "status", "n", "window", "note"}
    assert {f.name for f in fields(Section)} >= {"question", "title", "status", "metrics", "rows"}


def test_report_shape_and_window(env: Env) -> None:
    env.quota(SC, _six_hour_samples([0, 20]))
    rep = env.report(_subs(_sub(ACC)))
    assert rep["window"]["since"] == SINCE and rep["window"]["until"] == UNTIL
    assert isinstance(rep["sections"], list)
    sec = q1(rep)
    assert sec["status"] in STATUS_ORDER
    assert isinstance(sec["metrics"], list) and isinstance(sec["rows"], list)
    for m in sec["metrics"]:
        assert m["status"] in STATUS_ORDER
    for r in sec["rows"]:
        assert r["status"] in STATUS_ORDER


# ---------------------------------------------------------------------------
# unattributed (§2.4)
# ---------------------------------------------------------------------------


def _external_40pct(env: Env) -> None:
    # 5 intervals of +10% each; 3 with $20 broker activity (k = $2 / 1%), 2 with zero activity -> 40% external.
    env.quota(SC, _six_hour_samples([0, 10, 20, 30, 40, 50]))
    for i in (0, 1, 2):
        env.attempt(SC, ACC, T0 + i * 6 * H + 3 * H)


def test_external_40pct_triggers_high_unattributed_both_bounds(env: Env) -> None:
    _external_40pct(env)
    rep = env.report(_subs(_sub(ACC)))
    r = one(rep, scope=SC, channel="broker", peak_offpeak="all")
    assert r["burned_pct"] == pytest.approx(50.0)
    assert r["zero_activity_unattributed_pct"] == pytest.approx(0.4)
    assert r["unattributed_pct"] == pytest.approx(0.4)
    assert r["anchor_source"] == "median"
    assert r["anchor_k"] == pytest.approx(2.0)
    assert r["status"] == "high_unattributed"
    assert r["cost_usd"] == pytest.approx(60.0)
    assert r["cost_per_1pct"] == pytest.approx(1.2)
    sec = q1(rep)
    assert sec["status"] in ("high_unattributed", "field_missing")
    keys = {m["key"]: m for m in sec["metrics"]}
    assert keys["unattributed_pct"]["value"] == pytest.approx(0.4)
    assert keys["unattributed_pct"]["status"] == "high_unattributed"
    assert keys["zero_activity_unattributed_pct"]["value"] == pytest.approx(0.4)


def test_unattributed_never_negative_when_attribution_exceeds_quota(env: Env) -> None:
    env.quota(SC, _six_hour_samples([0, 10, 20, 30, 40]))
    for i in range(4):
        env.attempt(SC, ACC, T0 + i * 6 * H + 3 * H, out=M20 * (i + 1) * 5)
    for ref in (None, 0.01):
        rep = env.report(_subs(_sub(ACC), ref=ref))
        r = one(rep, scope=SC, channel="broker", peak_offpeak="all")
        assert 0.0 <= r["unattributed_pct"] <= 1.0
        assert r["zero_activity_unattributed_pct"] == 0.0
        assert r["unattributed_pct"] >= 0.0


def test_reference_anchor_from_subscriptions(env: Env) -> None:
    env.quota(SC, _six_hour_samples([0, 10, 20, 30]))
    for i in range(3):
        env.attempt(SC, ACC, T0 + i * 6 * H + 3 * H, out=M20 // 2)  # $10 per +10% -> C/k = 10 / 4 = 2.5%
    rep = env.report(_subs(_sub(ACC), ref={SC: 4.0}))
    r = one(rep, scope=SC, channel="broker", peak_offpeak="all")
    assert r["anchor_source"] == "ref"
    assert r["anchor_k"] == 4.0
    assert r["unattributed_pct"] == pytest.approx(0.75)  # (3 * (10 - 2.5)) / 30
    assert r["zero_activity_unattributed_pct"] == 0.0
    assert r["status"] == "high_unattributed"


def test_no_anchor_falls_back_to_zero_activity_lower_bound(env: Env) -> None:
    env.quota(SC, _six_hour_samples([0, 10, 20]))
    env.attempt(SC, ACC, T0 + 3 * H)
    rep = env.report(_subs(_sub(ACC)))
    r = one(rep, scope=SC, channel="broker", peak_offpeak="all")
    assert r["anchor_source"] is None
    assert r["zero_activity_unattributed_pct"] == pytest.approx(0.5)
    assert r["unattributed_pct"] == pytest.approx(0.5)
    assert r["unattributed_status"] == "insufficient_sample"
    assert r["status"] == "high_unattributed"


def test_low_external_share_is_ok(env: Env) -> None:
    env.quota(SC, _six_hour_samples([0, 10, 20, 30, 40]))
    for i in range(4):
        env.attempt(SC, ACC, T0 + i * 6 * H + 3 * H)
    r = one(env.report(_subs(_sub(ACC))), scope=SC, channel="broker", peak_offpeak="all")
    assert r["unattributed_pct"] == pytest.approx(0.0)
    assert r["status"] == "ok"
    assert r["tokens_per_1pct_output"] == pytest.approx(M20 * 4 / 40)
    assert r["tokens_per_1pct_input"] == 0.0


def test_main_chat_activity_counts_as_attributed_for_single_account(env: Env) -> None:
    env.quota(SC, _six_hour_samples([0, 10, 20, 30, 40]))
    for i in range(3):
        env.attempt(SC, ACC, T0 + i * 6 * H + 3 * H)
    env.main_chat(T0 + 3 * 6 * H + 2 * H, "claude:default", "claude-opus-5-5", M20)  # 4th interval: main chat only
    rep = env.report(_subs(_sub(ACC)))
    r = one(rep, scope=SC, channel="broker", peak_offpeak="all")
    assert r["zero_activity_unattributed_pct"] == 0.0
    assert r["unattributed_pct"] == pytest.approx(0.0)
    allr = one(rep, scope=SC, channel="all", peak_offpeak="all")
    assert allr["cost_usd"] == pytest.approx(80.0)
    assert allr["cost_per_1pct"] == pytest.approx(2.0)
    mc = one(rep, scope=SC, channel="main_chat", peak_offpeak="all")
    assert mc["cost_usd"] == pytest.approx(20.0)
    assert mc["cost_per_1pct"] is None  # main chat shown as its own column, never the numerator alone


# ---------------------------------------------------------------------------
# Q1 guards
# ---------------------------------------------------------------------------


def test_burned_below_10pct_has_no_cost_per_1pct(env: Env) -> None:
    env.quota(SC, _six_hour_samples([0, 4, 8]))
    env.attempt(SC, ACC, T0 + 3 * H)
    env.attempt(SC, ACC, T0 + 9 * H)
    r = one(env.report(_subs(_sub(ACC))), scope=SC, channel="broker", peak_offpeak="all")
    assert r["burned_pct"] == pytest.approx(8.0)
    assert r["cost_per_1pct"] is None
    for k in ("input", "cache_read", "cache_write", "output"):
        assert r[f"tokens_per_1pct_{k}"] is None
    assert r["status"] == "insufficient_sample"
    assert r["cost_usd"] == pytest.approx(40.0)


def test_benchmark_origin_is_included_in_attributed_total(env: Env) -> None:
    env.quota(SC, _six_hour_samples([0, 10, 20, 30, 40]))
    for i in range(3):
        env.attempt(SC, ACC, T0 + i * 6 * H + 3 * H)
    env.attempt(SC, ACC, T0 + 3 * 6 * H + 3 * H, origin=BENCHMARK_ORIGIN)
    r = one(env.report(_subs(_sub(ACC))), scope=SC, channel="broker", peak_offpeak="all")
    assert r["cost_usd"] == pytest.approx(80.0)
    assert r["zero_activity_unattributed_pct"] == 0.0
    assert r["attempts"] == 4


def test_unpriced_model_is_field_missing(env: Env) -> None:
    env.quota(SC, _six_hour_samples([0, 10, 20, 30, 40]))
    for i in range(3):
        env.attempt(SC, ACC, T0 + i * 6 * H + 3 * H)
    env.attempt(SC, ACC, T0 + 3 * 6 * H + 3 * H, model="mystery-model-x")
    rep = env.report(_subs(_sub(ACC)))
    r = one(rep, scope=SC, channel="broker", peak_offpeak="all")
    assert r["status"] == "field_missing"
    assert r["unpriced_models"] == ["mystery-model-x"]
    assert r["cost_per_1pct"] is None
    keys = {m["key"]: m for m in q1(rep)["metrics"]}
    assert keys["unpriced_models"]["status"] == "field_missing"
    assert "mystery-model-x" in keys["unpriced_models"]["note"]


def test_unknown_token_attempts_are_counted_not_zeroed(env: Env) -> None:
    env.quota(SC, _six_hour_samples([0, 10, 20, 30, 40]))
    for i in range(4):
        env.attempt(SC, ACC, T0 + i * 6 * H + 3 * H)
    env.attempt(SC, ACC, T0 + 4 * H, out=None)
    r = one(env.report(_subs(_sub(ACC))), scope=SC, channel="broker", peak_offpeak="all")
    assert r["attempts"] == 4
    assert r["unknown_attempts"] == 1


def test_saturated_scope_is_flagged(env: Env) -> None:
    env.quota(SC, [(T0, 80.0)] + [(T0 + (i + 1) * H, 99.6) for i in range(6)])
    env.attempt(SC, ACC, T0 + 0.5 * H)
    r = one(env.report(_subs(_sub(ACC))), scope=SC, channel="broker", peak_offpeak="all")
    assert r["saturated"] is True
    assert r["status"] in ("quota_saturated", "high_unattributed", "field_missing")
    assert STATUS_ORDER.index(r["status"]) >= STATUS_ORDER.index("quota_saturated")


def test_five_saturated_samples_are_not_enough(env: Env) -> None:
    env.quota(SC, [(T0, 80.0)] + [(T0 + (i + 1) * H, 99.6) for i in range(5)])
    r = one(env.report(_subs(_sub(ACC))), scope=SC, channel="broker", peak_offpeak="all")
    assert r["saturated"] is False


def test_reset_aware_burn_and_period_split(env: Env) -> None:
    r2 = R + 7 * D
    env.quota(SC, [(T0, 70.0), (T0 + 6 * H, 90.0)], resets=R)
    env.quota(SC, [(R + H, 15.0), (R + 7 * H, 30.0)], resets=r2)
    rep = env.report(_subs(_sub(ACC)), until=R + D)
    got = {r["period"]: r["burned_pct"] for r in rows(rep, scope=SC, channel="broker", peak_offpeak="all")}
    assert sorted(got.values()) == [pytest.approx(20.0), pytest.approx(30.0)]
    assert len(got) == 2


def test_peak_offpeak_from_tier_schedule(env: Env, tmp_path: Path) -> None:
    sched = tmp_path / "tier_schedule.yaml"
    sched.write_text("tiers:\n  primary:\n    active_hours: '00:00-12:00'\n    active_tz: UTC\n", encoding="utf-8")
    # T0 is 00:00 UTC; samples at 06:00 (peak) and 18:00 (offpeak)
    env.quota(SC, [(T0, 0.0), (T0 + 6 * H, 15.0), (T0 + 18 * H, 40.0)])
    env.attempt(SC, ACC, T0 + 3 * H)
    env.attempt(SC, ACC, T0 + 12 * H)
    rep = env.report(_subs(_sub(ACC)), tier_schedule_path=sched)
    peak = one(rep, scope=SC, channel="broker", peak_offpeak="peak")
    off = one(rep, scope=SC, channel="broker", peak_offpeak="offpeak")
    assert peak["burned_pct"] == pytest.approx(15.0)
    assert off["burned_pct"] == pytest.approx(25.0)
    assert one(rep, scope=SC, channel="broker", peak_offpeak="all")["burned_pct"] == pytest.approx(40.0)


def test_default_peak_window_is_hong_kong_daytime(env: Env, tmp_path: Path) -> None:
    # 06:00 UTC == 14:00 HKT (peak); 18:00 UTC == 02:00 HKT (offpeak)
    env.quota(SC, [(T0, 0.0), (T0 + 6 * H, 15.0), (T0 + 18 * H, 40.0)])
    rep = env.report(_subs(_sub(ACC)), tier_schedule_path=tmp_path / "missing.yaml")
    assert one(rep, scope=SC, channel="broker", peak_offpeak="peak")["burned_pct"] == pytest.approx(15.0)
    assert one(rep, scope=SC, channel="broker", peak_offpeak="offpeak")["burned_pct"] == pytest.approx(25.0)


def test_plan_segment_split_on_subscription_change(env: Env) -> None:
    change = T0 + D
    env.quota(SC, _six_hour_samples([0, 10, 20, 30, 40, 50, 60, 70, 80]))
    env.attempt(SC, ACC, T0 + 3 * H)  # maps scope -> account (whose changes cut the segments)
    rep = env.report(_subs(_sub(ACC, changes=(change,))))
    segs = {r["plan_segment"]: r["burned_pct"] for r in rows(rep, scope=SC, channel="broker", peak_offpeak="all")}
    assert len(segs) == 2
    assert sum(segs.values()) == pytest.approx(80.0)
    # intervals are bucketed by their closing sample: b at 6h/12h/18h < change(24h) -> base
    assert segs["base"] == pytest.approx(30.0)
    assert segs["from:2026-12-03"] == pytest.approx(50.0)


def test_multi_account_scopes_keep_main_chat_separate(env: Env) -> None:
    sc2 = "claude:h2:default"
    env.quota(SC, _six_hour_samples([0, 10, 20, 30]))
    env.quota(sc2, _six_hour_samples([0, 10, 20, 30]))
    for i in range(3):
        env.attempt(SC, ACC, T0 + i * 6 * H + 3 * H)
        env.attempt(sc2, "claude_acc02", T0 + i * 6 * H + 3 * H)
    env.main_chat(T0 + 2 * H, "claude:default", "claude-opus-5-5", M20)
    rep = env.report(_subs(_sub(ACC), _sub("claude_acc02")))
    assert rows(rep, channel="all") == []
    b = one(rep, scope=SC, channel="broker", peak_offpeak="all")
    assert b["cost_per_1pct"] == pytest.approx(2.0)  # broker only, main chat never mixed in
    mc = rows(rep, channel="main_chat", peak_offpeak="all")
    assert mc and all(r["cost_per_1pct"] is None for r in mc)


def test_claude_fable_main_chat_not_double_counted(env: Env) -> None:
    fab = "claude:h1:fable"
    env.quota(SC, _six_hour_samples([0, 10, 20]))
    env.quota(fab, _six_hour_samples([0, 10, 20]))
    env.attempt(SC, ACC, T0 + 3 * H)
    env.main_chat(T0 + 2 * H, "claude:fable", "claude-fable-5-2", 1_000_000)
    env.main_chat(T0 + 2 * H, "claude:default", "claude-opus-5-5", 1_000_000)
    rep = env.report(_subs(_sub(ACC)))
    d = one(rep, scope=SC, channel="main_chat", peak_offpeak="all")
    f = one(rep, scope=fab, channel="main_chat", peak_offpeak="all")
    assert d["tokens_output"] == 2_000_000  # fable + default aggregated once into the total bucket
    assert f["tokens_output"] == 1_000_000  # fable bucket only sees fable
    assert d["cost_usd"] == pytest.approx(20.0)


def test_native_subagent_channel_is_separate(env: Env) -> None:
    env.quota(SC, _six_hour_samples([0, 10, 20]))
    env.main_chat(T0 + 2 * H, "claude:default", "claude-opus-5-5", 1_000_000, origin="native_subagent")
    rep = env.report(_subs(_sub(ACC)))
    ns = one(rep, scope=SC, channel="native_subagent", peak_offpeak="all")
    assert ns["tokens_output"] == 1_000_000
    assert rows(rep, scope=SC, channel="main_chat") == []


# ---------------------------------------------------------------------------
# read-only / legacy DBs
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
    c.execute("INSERT INTO attempts VALUES ('a','t',1,'completed','acc','claude',?, 'test-model', ?, ?)",
              (SC, T0, T0 + H))
    for obs, used in _six_hour_samples([0, 10, 20]):
        c.execute("INSERT INTO quota_history(observed_at, quota_scope_id, driver, bucket, used_7d, resets_7d)"
                  " VALUES (?,?,?,?,?,?)", (obs, SC, "claude", "default", used, R))
    c.commit()
    before_tables = sorted(r[0] for r in c.execute("SELECT name FROM sqlite_master"))
    c.close()
    digest = _sha(p)
    rep = build_report(p, subs=_subs(_sub(ACC)), since=SINCE, until=UNTIL)
    sec = q1(rep)
    assert sec["status"] == "field_missing"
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


def test_empty_quota_history_is_insufficient(env: Env) -> None:
    rep = env.report(_subs(_sub(ACC)))
    sec = q1(rep)
    assert sec["rows"] == []
    assert sec["status"] in ("insufficient_sample", "field_missing")


def test_window_parsing_relative_to_until(env: Env) -> None:
    env.quota(SC, [(T0 - 10 * D, 0.0), (T0 - 9 * D, 30.0), (T0, 0.0), (T0 + 6 * H, 12.0)])
    rep = build_report(env.path, subs=_subs(_sub(ACC)), window="7d", until=T0 + D)
    assert rep["window"]["since"] == pytest.approx(T0 + D - 7 * D)
    total = sum(r["burned_pct"] for r in rows(rep, scope=SC, channel="broker", peak_offpeak="all"))
    assert total == pytest.approx(12.0)
    with pytest.raises(ValueError):
        build_report(env.path, subs=_subs(), window="bogus")
