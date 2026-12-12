"""T8 — analytics Q2–Q7 (plan §3.2 benchmark isolation, §3.3 Q2–Q7)."""

from __future__ import annotations

import json
import math
from pathlib import Path
import sqlite3
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

from agent_broker import analytics
from agent_broker.analytics import (
    CrossRoleAggregationError,
    STATUS_ORDER,
    build_report,
    duration_stats,
    quantile_linear,
)
from agent_broker.db import BrokerDB
from agent_broker.models import AccountConfig, QuotaOverride, WorkerConfig
from agent_broker.subscriptions import DEFAULT_THRESHOLDS, Milestone, PlanChange, Subscription, Subscriptions

T0 = 1_796_169_600.0  # 2026-12-02 00:00:00 UTC == 08:00 HKT (peak = 09:00-23:00 HKT == 01:00-15:00 UTC)
H = 3600.0
D = 86400.0
SINCE = T0 - D
UNTIL = T0 + 28 * D
PRICE = {"input": 1.0, "cache_read": 0.1, "cache_write": 1.25, "output": 10.0}  # USD / 1M tokens
PEAK_TS = T0 + 2 * H  # 10:00 HKT
OFFPEAK_TS = T0 + 17 * H  # 01:00 HKT next day


def cost_of(out: int, inp: int = 0) -> float:
    return (inp * PRICE["input"] + out * PRICE["output"]) / 1e6


def _sub(account_id: str, *, window_type: str = "weekly", monthly: float | None = 200.0,
         changes: tuple[float, ...] = ()) -> Subscription:
    return Subscription(
        account_id=account_id, plan="Max", monthly_cost_usd=monthly, currency="USD", effective_from=None,
        effective_to=None, window_type=window_type, notes=None,
        changes=tuple(PlanChange(date=d, kind="upgrade") for d in changes),
    )


def _subs(*subs: Subscription, ref: Any = None, milestones: tuple[Milestone, ...] = ()) -> Subscriptions:
    th = dict(DEFAULT_THRESHOLDS)
    th["cost_per_1pct_ref"] = ref
    po = {m: PRICE for m in ("test-model", "model-a", "model-b", "model-c", "claude-opus-5-5")}
    return Subscriptions(
        accounts=MappingProxyType({s.account_id: s for s in subs}),
        milestones=milestones,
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

    # -- raw inserts -------------------------------------------------------
    def task(self, tid: str, role: str, *, created: float = T0, parent: str | None = None,
             origin: str | None = None, caller: str | None = None) -> str:
        self.conn.execute(
            "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, parent_task_id, "
            "origin, caller, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, role, "read_only", "/r", "/r", "main", "abc", parent, origin, caller, created, created),
        )
        return tid

    def turn(self, tid: str, turn_id: int = 1, *, status: str = "completed", created: float = T0,
             ended: float | None = None, summary: dict[str, Any] | None = None, patch: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO turns(task_id, turn_id, prompt, status, summary_json, patch_sha256, created_at, ended_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (tid, turn_id, "p", status, json.dumps(summary) if summary is not None else None, patch, created,
             ended if ended is not None else created + 60),
        )

    def attempt(self, tid: str, turn_id: int = 1, *, status: str = "completed", model: str = "test-model",
                worker: str = "w1", account: str = "acc1", scope: str = "claude:h1:default",
                started: float = T0, running: float | None = None, ended: float | None = None,
                out: int | None = 1000, inp: int | None = 0, token_status: str | None = "recorded",
                error_code: str | None = None, effort: str | None = None, generation: int = 1) -> str:
        self.n += 1
        aid = f"a{self.n}"
        toks = (inp, 0, 0, out) if out is not None else (None, None, None, None)
        self.conn.execute(
            "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, quota_scope_id, "
            "model_id, effort, pool_name, tier_name, config_generation, runner_pid, runner_start_time, "
            "lease_expires_at, running_started_at, started_at, ended_at, error_code, input_tokens, "
            "cache_read_tokens, cache_write_tokens, output_tokens, token_status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,'p','t',?,1,'x',?,?,?,?,?,?,?,?,?,?)",
            (aid, tid, turn_id, status, worker, account, scope.split(":")[0], scope, model, effort, generation,
             started, running, started, ended if ended is not None else started + 60, error_code, *toks,
             token_status),
        )
        return aid

    def simple(self, role: str, *, started: float = T0, dur: float = 60.0, origin: str | None = None,
               running: float | None = None, **kw: Any) -> str:
        self.n += 1
        tid = self.task(f"t{self.n}", role, created=started, origin=origin)
        self.turn(tid, created=started, ended=started + dur)
        self.attempt(tid, started=started, running=running, ended=started + dur, **kw)
        return tid

    def quota(self, scope: str, samples: list[tuple[float, float, float | None]], *,
              used_5h: list[float | None] | None = None, resets_5h: list[float | None] | None = None) -> None:
        drv, _, bucket = scope.split(":")
        for i, (obs, used, resets) in enumerate(samples):
            self.conn.execute(
                "INSERT INTO quota_history(observed_at, quota_scope_id, driver, bucket, used_7d, resets_7d, "
                "used_5h, resets_5h) VALUES (?,?,?,?,?,?,?,?)",
                (obs, scope, drv, bucket, used, resets, used_5h[i] if used_5h else None,
                 resets_5h[i] if resets_5h else None),
            )

    def bench(self, *, sha: str = "sha1", qid: str = "q1", model: str = "model-a", started: float = T0,
              status: str = "passed", cli: str | None = "1.0", effort: str | None = "high", dur: float = 60.0,
              out: int | None = 6000, worker: str = "w1") -> None:
        self.n += 1
        tid = self.task(f"b{self.n}", "explore", created=started, origin="benchmark")
        self.turn(tid, created=started, ended=started + dur)
        aid = self.attempt(tid, model=model, worker=worker, started=started, ended=started + dur, out=out,
                           token_status="recorded" if out is not None else "unknown")
        self.conn.execute(
            "INSERT INTO benchmark_runs(run_id, task_id, attempt_id, worker_id, account_id, driver, model_id, effort, "
            "cli_version, prompt_sha256, question_id, peak_offpeak, started_at, ended_at, status, checks_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"r{self.n}", tid, aid, worker, "acc1", "claude", model, effort, cli, sha, qid, "peak", started,
             started + dur, status, "[]"),
        )

    def main_chat(self, hour: float, scope_key: str, out: int, model: str = "test-model") -> None:
        self.conn.execute(
            "INSERT INTO main_chat_usage_hourly(hour_bucket, source, scope_key, model, origin, output_tokens, events) "
            "VALUES (?,?,?,?,?,?,1)",
            (int(hour), "claude", scope_key, model, "main_chat", out),
        )

    def report(self, subs: Subscriptions, **kw: Any) -> dict[str, Any]:
        self.conn.commit()
        kw.setdefault("since", SINCE)
        kw.setdefault("until", UNTIL)
        kw.setdefault("tier_schedule_path", Path("/nonexistent/tier_schedule.yaml"))
        return build_report(self.path, subs=subs, **kw)


@pytest.fixture()
def env(tmp_path: Path) -> Env:
    e = Env(tmp_path)
    yield e
    e.conn.close()


def sec(rep: dict[str, Any], q: int) -> dict[str, Any]:
    (s,) = [s for s in rep["sections"] if s["question"] == q]
    return s


def rows(rep: dict[str, Any], q: int, **match: Any) -> list[dict[str, Any]]:
    return [r for r in sec(rep, q)["rows"] if all(r.get(k) == v for k, v in match.items())]


def one(rep: dict[str, Any], q: int, **match: Any) -> dict[str, Any]:
    got = rows(rep, q, **match)
    assert len(got) == 1, (match, got)
    return got[0]


def metric(rep: dict[str, Any], q: int, key: str) -> dict[str, Any]:
    (m,) = [m for m in sec(rep, q)["metrics"] if m["key"] == key]
    return m


# ---------------------------------------------------------------------------
# shared helpers
# ---------------------------------------------------------------------------


def test_quantile_linear_matches_numpy_linear_method() -> None:
    vals = [10, 20, 30, 40, 50]
    assert quantile_linear(vals, 0.5) == pytest.approx(30.0)
    assert quantile_linear(vals, 0.9) == pytest.approx(46.0)
    assert quantile_linear(vals, 0.95) == pytest.approx(48.0)
    assert quantile_linear([7], 0.9) == pytest.approx(7.0)
    assert quantile_linear([], 0.5) is None


def test_build_report_produces_all_seven_sections(env: Env) -> None:
    rep = env.report(_subs())
    assert [s["question"] for s in rep["sections"]] == [1, 2, 3, 4, 5, 6, 7]
    for s in rep["sections"]:
        assert s["status"] in STATUS_ORDER
        for m in s["metrics"]:
            assert m["status"] in STATUS_ORDER
        for r in s["rows"]:
            assert r["status"] in STATUS_ORDER


def test_missing_db_still_yields_seven_field_missing_sections(tmp_path: Path) -> None:
    rep = build_report(tmp_path / "nope.db", subs=_subs(), since=SINCE, until=UNTIL)
    assert [s["question"] for s in rep["sections"]] == [1, 2, 3, 4, 5, 6, 7]
    assert all(s["status"] == "field_missing" for s in rep["sections"])


# ---------------------------------------------------------------------------
# Q2 — efficiency & quality (dual track)
# ---------------------------------------------------------------------------


def _dual(env: Env, pid: str, *, va: str | None, vb: str | None, sa: str = "completed", sb: str = "completed",
          out_a: int | None = 2000, out_b: int | None = 1000, reports: bool = True, started: float = T0) -> None:
    env.task(pid, "review", created=started)
    kids = []
    for suffix, model, worker, st, out in (("a", "model-a", "wa", sa, out_a), ("b", "model-b", "wb", sb, out_b)):
        cid = env.task(f"{pid}{suffix}", "review", created=started, parent=pid)
        env.turn(cid, status=st, created=started, ended=started + 100)
        env.attempt(cid, status=st, model=model, worker=worker, started=started, ended=started + 100, out=out,
                    token_status="recorded" if out is not None else "unknown")
        kids.append((cid, model, worker, st))
    summ = None
    if reports:
        summ = {"dual_review": {"degraded_to_single": False},
                "reports": [{"route_index": i + 1, "child_task_id": cid, "model_id": m, "worker_id": w, "status": st,
                             "review_verdict": v}
                            for i, ((cid, m, w, st), v) in enumerate(zip(kids, (va, vb)))]}
    env.turn(pid, created=started, ended=started + 120, summary=summ)


def test_q2_track_a_pairs_with_side_by_side_fail_rates(env: Env) -> None:
    _dual(env, "p1", va="approved", vb="approved")
    _dual(env, "p2", va="approved", vb="changes_requested")
    _dual(env, "p3", va="approved", vb=None, sb="failed", out_b=None)
    rep = env.report(_subs())
    r = one(rep, 2, track="A", model_a="model-a", model_b="model-b")
    assert r["n_pairs"] == 2
    assert r["cost_ratio"] == pytest.approx(2.0)
    assert r["output_ratio"] == pytest.approx(2.0)
    assert r["disagree_rate"] == pytest.approx(0.5)
    # denominator = all child tasks of that route (survivorship guard)
    assert r["fail_rate_a"] == pytest.approx(0.0)
    assert r["fail_rate_b"] == pytest.approx(1 / 3)
    assert r["n_children_a"] == 3 and r["n_children_b"] == 3
    assert r["weak_evidence"] is False
    assert r["status"] == "insufficient_sample"  # 2 pairs < min_pair_n (10)
    for k in ("track", "pair_key", "prompt_sha256", "model_a", "model_b", "n_pairs", "cost_ratio", "output_ratio",
              "disagree_rate", "fail_rate_a", "fail_rate_b", "weak_evidence", "segment", "status"):
        assert k in r


def test_q2_track_a_historical_missing_is_not_zero_disagreement(env: Env) -> None:
    _dual(env, "p1", va=None, vb=None, reports=False)
    rep = env.report(_subs())
    r = one(rep, 2, track="A", model_a="model-a", model_b="model-b")
    assert r["n_pairs"] == 1
    assert r["disagree_rate"] is None
    assert r["verdict_label"] == "历史缺失"
    assert r["n_verdict_missing"] == 1


def test_q2_track_a_weak_evidence_excludes_benchmark(env: Env) -> None:
    _dual(env, "p1", va="approved", vb="approved")
    for i in range(3):
        env.simple("explore", model="model-c", started=PEAK_TS + i * 60)
        env.simple("explore", model="model-c", started=PEAK_TS + i * 60, origin="benchmark")
    rep = env.report(_subs())
    weak = rows(rep, 2, track="A", weak_evidence=True, model_a="model-c")
    assert weak, sec(rep, 2)["rows"]
    w = [r for r in weak if r["peak_offpeak"] == "peak"]
    assert len(w) == 1 and w[0]["n"] == 3 and w[0]["role"] == "explore"
    assert w[0]["status"] == "insufficient_sample"
    # models covered by natural dual pairs in that role are not repeated as weak evidence
    assert not rows(rep, 2, track="A", weak_evidence=True, model_a="model-a", role="review")


def test_q2_track_b_same_prompt_sha_and_min_weeks(env: Env) -> None:
    for w in range(2):
        env.bench(sha="shaX", started=T0 + w * 7 * D)
    for w in range(3):
        env.bench(sha="shaY", started=T0 + w * 7 * D, status="passed" if w else "quality_fail")
    env.bench(sha="shaY", started=T0 + 8 * D, status="blocked_quota")  # never counted as quality failure
    env.bench(sha="shaY", started=T0 + 9 * D, cli="2.0")  # cli change -> separate segment
    rep = env.report(_subs())
    x = one(rep, 2, track="B", prompt_sha256="shaX", segment="cli=1.0|effort=high|gen=1")
    assert x["n_weeks"] == 2 and x["status"] == "insufficient_sample"
    y = one(rep, 2, track="B", prompt_sha256="shaY", segment="cli=1.0|effort=high|gen=1")
    assert y["n_weeks"] == 3 and y["status"] == "ok"
    assert y["n_runs"] == 3 and y["n_not_answered"] == 1
    assert y["pass_rate"] == pytest.approx(2 / 3)
    assert [p["week"] for p in y["weekly"]] == sorted(p["week"] for p in y["weekly"])
    seg2 = one(rep, 2, track="B", prompt_sha256="shaY", segment="cli=2.0|effort=high|gen=1")
    assert seg2["n_weeks"] == 1 and seg2["status"] == "insufficient_sample"
    assert not rows(rep, 2, track="B", prompt_sha256="shaX", segment="cli=2.0|effort=high|gen=1")


# ---------------------------------------------------------------------------
# Q3 — speed
# ---------------------------------------------------------------------------


def test_q3_role_duration_running_started_fallback_and_benchmark_excluded(env: Env) -> None:
    durs = [100, 200, 300, 400, 500]
    for d in durs:
        # started_at earlier than running_started_at: duration uses running_started_at
        env.simple("review", model="model-a", started=PEAK_TS - 1000, running=PEAK_TS, dur=d + 1000)
    env.simple("review", model="model-a", started=OFFPEAK_TS, dur=50)  # no running_started_at -> started_at
    env.simple("review", model="model-a", started=PEAK_TS, dur=99999, origin="benchmark")
    env.simple("implement", model="model-a", started=PEAK_TS, dur=7777)
    rep = env.report(_subs())
    allr = one(rep, 3, kind="role_duration", role="review", model_id="model-a", peak_offpeak="all")
    assert allr["n"] == 6
    peak = one(rep, 3, kind="role_duration", role="review", model_id="model-a", peak_offpeak="peak")
    assert peak["n"] == 5
    assert peak["p50"] == pytest.approx(300.0)
    assert peak["p90"] == pytest.approx(460.0)
    off = one(rep, 3, kind="role_duration", role="review", model_id="model-a", peak_offpeak="offpeak")
    assert off["n"] == 1 and off["p50"] == pytest.approx(50.0)
    impl = one(rep, 3, kind="role_duration", role="implement", model_id="model-a", peak_offpeak="all")
    assert impl["p50"] == pytest.approx(7777.0)
    for r in rows(rep, 3, kind="role_duration"):
        assert r["role"] in ("review", "implement")
        assert r["status"] == "insufficient_sample"  # n < 20


def test_q3_cross_role_aggregation_is_rejected() -> None:
    rows_ = [{"role": "review", "duration": 1.0, "peak": True}, {"role": "implement", "duration": 2.0, "peak": False}]
    with pytest.raises(CrossRoleAggregationError):
        duration_stats(rows_, role="review")
    with pytest.raises(CrossRoleAggregationError):
        duration_stats([{"duration": 1.0, "peak": True}], role="review")
    ok = duration_stats([{"role": "review", "duration": 1.0, "peak": True}], role="review")
    assert ok["role"] == "review" and ok["n"] == 1


def test_q3_paired_speed_dual_never_fakes_pass_rate_benchmark_does(env: Env) -> None:
    _dual(env, "p1", va="approved", vb="approved", out_a=2000, out_b=1000)
    env.bench(sha="shaS", started=T0, out=6000, dur=60, status="passed")
    env.bench(sha="shaS", started=T0 + D, out=6000, dur=60, status="quality_fail")
    env.bench(sha="shaS", started=T0 + 2 * D, out=None, status="rate_limited")
    rep = env.report(_subs())
    d = one(rep, 3, kind="paired_speed", source="dual", model_a="model-a", model_b="model-b")
    assert d["role"] == "review"
    assert d["implied_speed_a"] == pytest.approx(20.0)  # 2000 tokens / 100 s
    assert d["implied_speed_b"] == pytest.approx(10.0)
    assert d["effective_output_per_min"] is None
    assert "pass_rate" not in d or d["pass_rate"] is None
    b = one(rep, 3, kind="paired_speed", source="benchmark", prompt_sha256="shaS", model_a="model-a")
    assert b["role"] == "explore"
    assert b["implied_speed"] == pytest.approx(100.0)
    assert b["pass_rate"] == pytest.approx(0.5)
    assert b["effective_output_per_min"] == pytest.approx(6000 * 0.5)
    assert b["n"] == 2


# ---------------------------------------------------------------------------
# Q4 — generosity ranking
# ---------------------------------------------------------------------------


def _early_clear(env: Env, scope: str, start: float, used: float = 60.0) -> None:
    r1 = start + 3 * D
    env.quota(scope, [(start, used, r1), (start + H, 2.0, start + H + 7 * D), (start + 2 * H, 3.0, start + H + 7 * D)])


def test_q4_ranking_requires_three_confirmed(env: Env) -> None:
    _early_clear(env, "claude:h1:default", T0, used=60.0)
    _early_clear(env, "codex:h2:default", T0, used=40.0)
    env.attempt(env.task("x1", "explore"), account="acc_claude", scope="claude:h1:default")
    env.attempt(env.task("x2", "explore"), account="acc_codex", scope="codex:h2:default")
    env.attempt(env.task("x3", "explore"), account="acc_mm", scope="minimax:h3:default")
    env.quota("minimax:h3:default", [(T0, 50.0, T0 + D), (T0 + H, 1.0, T0 + D), (T0 + 2 * H, 1.0, T0 + D)])
    subs = _subs(_sub("acc_claude"), _sub("acc_codex"), _sub("acc_mm", window_type="rolling_5h_mapped"))
    rep = env.report(subs)
    assert sec(rep, 4)["status"] != "ok"
    c = one(rep, 4, scope="claude:h1:default")
    assert c["early_clear_count"] == 1 and c["gifted_pct_total"] == pytest.approx(58.0)
    assert c["rank"] is None and c["status"] == "insufficient_sample"
    mm = one(rep, 4, scope="minimax:h3:default")
    assert mm["grayed"] is True and mm["window_type"] == "rolling_5h_mapped" and mm["rank"] is None

    _early_clear(env, "claude:h1:default", T0 + 4 * D, used=30.0)
    rep2 = env.report(subs)
    c2 = one(rep2, 4, scope="claude:h1:default")
    k2 = one(rep2, 4, scope="codex:h2:default")
    assert c2["early_clear_count"] == 2 and c2["gifted_pct_total"] == pytest.approx(58.0 + 28.0)
    assert (c2["rank"], k2["rank"]) == (1, 2)
    assert c2["status"] == "ok"
    for k in ("driver", "scope", "window_type", "early_clear_count", "partial_refill_count", "gifted_pct_total",
              "last_event_at", "status"):
        assert k in c2


# ---------------------------------------------------------------------------
# Q5 — dispatch parameter calibration
# ---------------------------------------------------------------------------

SC5 = "claude:h1:default"
SC_NO5H = "minimax:h9:default"


def _q5_env(env: Env, *, n_known: int = 20, n_null_hist: int = 0, n_unknown: int = 2) -> None:
    # 20 hourly samples: used_5h +2/h in 5h windows, used_7d +1/h.
    samples = [(T0 + i * H, float(i), T0 + 6 * D) for i in range(21)]
    # each 5h window resets visibly: used goes 2,4,6,8,10 then back to 2
    u5 = [0.0] + [float(2 * (((i - 1) % 5) + 1)) for i in range(1, 21)]
    r5 = [T0 + 5 * H] + [T0 + (((i - 1) // 5) + 1) * 5 * H for i in range(1, 21)]
    env.quota(SC5, samples, used_5h=u5, resets_5h=r5)
    env.quota(SC_NO5H, [(T0 + i * H, float(i), T0 + 6 * D) for i in range(21)], used_5h=[0.0] * 21)
    for i in range(n_known):
        env.simple("review", model="model-a", worker="w_rev", account="acc1", scope=SC5,
                   started=T0 + i * H + 0.4 * H, dur=0.1 * H, out=200_000)
    for i in range(n_null_hist):
        env.simple("review", model="model-a", worker="w_rev", account="acc1", scope=SC5,
                   started=T0 + i * H + 0.5 * H, dur=60, out=200_000, token_status=None)
    for i in range(n_unknown):
        env.simple("review", model="model-a", worker="w_rev", account="acc1", scope=SC5,
                   started=T0 + i * H + 0.6 * H, dur=60, out=None, token_status="unknown")
    # benchmark task in same group must be excluded from Q5 quantiles
    env.simple("review", model="model-a", worker="w_rev", account="acc1", scope=SC5, started=T0 + 0.7 * H,
               dur=60, out=9_000_000, origin="benchmark")
    # minimax group without a 5h window
    for i in range(20):
        env.simple("explore", model="model-b", worker="w_mm", account="acc_mm", scope=SC_NO5H,
                   started=T0 + i * H + 0.4 * H, dur=60, out=100_000)


def _cfg(h5: float | None = 10.0, h7: float | None = 1.0) -> Any:
    acct = AccountConfig(account_id="acc1", driver="claude",
                         quota_overrides={"default": QuotaOverride(inflight_hold_5h_pct=h5, inflight_hold_7d_pct=h7)})
    acct_mm = AccountConfig(account_id="acc_mm", driver="minimax")
    return SimpleNamespace(
        accounts={"acc1": acct, "acc_mm": acct_mm},
        workers={"w_rev": WorkerConfig("w_rev", "acc1", "default", "model-a"),
                 "w_mm": WorkerConfig("w_mm", "acc_mm", "default", "model-b",
                                      quota_overrides=QuotaOverride(inflight_hold_7d_pct=3.0))},
    )


def test_q5_attempt_granularity_null_history_unknown_ratio_and_quantiles(env: Env) -> None:
    _q5_env(env, n_known=20, n_null_hist=3, n_unknown=2)
    rep = env.report(_subs(_sub("acc1"), _sub("acc_mm")), config=_cfg())
    r = one(rep, 5, model_id="model-a", role="review")
    assert r["n"] == 23  # 20 recorded + 3 historical NULL-status rows with tokens; benchmark excluded
    assert r["unknown_count"] == 2
    assert r["unknown_ratio"] == pytest.approx(2 / 25)
    assert r["p50_cost_usd"] == pytest.approx(2.0)
    assert r["p95_cost_usd"] == pytest.approx(2.0)
    assert r["p90_output_tokens"] == pytest.approx(200_000)
    assert r["quantile_method"] == "linear"
    assert r["task_p90_cost_usd"] == pytest.approx(2.0)  # auxiliary task-level column


def test_q5_5h_and_7d_converted_separately_and_current_from_router(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _q5_env(env, n_known=20, n_unknown=0)
    calls: list[tuple[str, str, str | None]] = []
    real = analytics._router.resolve_inflight_hold_pcts

    def spy(acct: Any, bucket: str, worker: Any = None) -> tuple[float, float]:
        calls.append((acct.account_id, bucket, getattr(worker, "worker_id", None)))
        return real(acct, bucket, worker)

    monkeypatch.setattr(analytics._router, "resolve_inflight_hold_pcts", spy)
    rep = env.report(_subs(_sub("acc1"), _sub("acc_mm")), config=_cfg(h5=10.0, h7=1.0))
    r = one(rep, 5, model_id="model-a", role="review")
    assert ("acc1", "default", "w_rev") in calls
    assert r["cost_per_1pct_5h"] == pytest.approx(1.0)  # $2 per +2% 5h
    assert r["cost_per_1pct_7d"] == pytest.approx(2.0)  # $2 per +1% 7d
    assert r["p90_need_5h_pct"] == pytest.approx(2.0)
    assert r["p95_need_7d_pct"] == pytest.approx(1.0)
    assert (r["current_5h"], r["suggest_5h"], r["delta_5h"]) == (10.0, 2, -8.0)
    assert (r["current_7d"], r["suggest_7d"], r["delta_7d"]) == (1.0, 1, 0.0)
    assert r["recommendation_5h"] == "lower" and r["recommendation_7d"] == "keep"
    assert r["recommendation"] == "lower"
    mm = one(rep, 5, model_id="model-b", role="explore")
    assert mm["status_5h"] == "field_missing"
    assert mm["suggest_5h"] is None and mm["need_5h_basis"] is None
    assert mm["current_7d"] == 3.0
    assert mm["recommendation_5h"] == "keep"
    m = metric(rep, 5, "manual_confirmation")
    assert "建议需人工确认" in m["note"]


def test_q5_keep_when_few_samples_or_unknown_ratio_high(env: Env) -> None:
    _q5_env(env, n_known=20, n_unknown=10)
    rep = env.report(_subs(_sub("acc1"), _sub("acc_mm")), config=_cfg(h5=10.0, h7=9.0))
    r = one(rep, 5, model_id="model-a", role="review")
    assert r["unknown_ratio"] == pytest.approx(10 / 30)
    assert r["unknown_ratio_flag"] is True
    assert r["recommendation"] == "keep"
    assert r["status"] != "ok"
    assert r["p50_cost_usd"] == pytest.approx(2.0)  # unknown never coerced to 0


def test_q5_keep_when_n_below_20_and_no_config(env: Env) -> None:
    _q5_env(env, n_known=5, n_unknown=0)
    rep = env.report(_subs(_sub("acc1"), _sub("acc_mm")), config=_cfg(h5=10.0, h7=9.0))
    r = one(rep, 5, model_id="model-a", role="review")
    assert r["n"] == 5 and r["recommendation"] == "keep" and r["status"] == "insufficient_sample"
    rep2 = env.report(_subs(_sub("acc1"), _sub("acc_mm")))
    r2 = one(rep2, 5, model_id="model-a", role="review")
    assert r2["current_5h"] is None and r2["recommendation"] == "keep"


def test_q5_half_way_waste_split_extracted_vs_unknown(env: Env) -> None:
    _q5_env(env, n_known=20, n_unknown=0)
    env.simple("review", model="model-a", worker="w_rev", account="acc1", scope=SC5, status="failed",
               error_code="quota_exceeded", out=300_000, token_status="backfilled")
    env.simple("review", model="model-a", worker="w_rev", account="acc1", scope=SC5, status="failed",
               error_code="timeout", out=None, token_status="unknown")
    env.simple("review", model="model-a", worker="w_rev", account="acc1", scope=SC5, status="cancelled",
               out=None, token_status=None)
    env.simple("review", model="model-a", worker="w_rev", account="acc1", scope=SC5, status="failed",
               error_code="protocol_error", out=999_999)  # not a half-way quota/timeout waste
    rep = env.report(_subs(_sub("acc1"), _sub("acc_mm")), config=_cfg())
    r = one(rep, 5, model_id="model-a", role="review")
    assert r["waste_extracted_n"] == 1
    assert r["waste_extracted_cost_usd"] == pytest.approx(3.0)
    assert r["waste_unknown_n"] == 2
    assert r["n"] == 20  # failed attempts never enter the per-attempt consumption quantiles


# ---------------------------------------------------------------------------
# Q6 — waste structure & ROI
# ---------------------------------------------------------------------------


def test_q6_waste_breakdown_and_benchmark_cost(env: Env) -> None:
    env.simple("explore", out=1_000_000, origin="benchmark")  # $10 benchmark
    env.simple("review", status="failed", error_code="timeout", out=500_000)  # $5 failed
    env.simple("review", status="cancelled", out=None, token_status="unknown")
    # implement: one empty patch, one real patch
    env.task("i1", "implement")
    env.turn("i1", summary={"changed_files": []})
    env.attempt("i1", out=200_000)
    env.task("i2", "implement")
    env.turn("i2", summary={"changed_files": ["a.py"]}, patch="sha")
    env.attempt("i2", out=200_000)
    # context snowball: 3 turns 10k -> 30k -> 60k
    env.task("s1", "implement")
    for t, ctx in ((1, 10_000), (2, 30_000), (3, 60_000)):
        env.turn("s1", t, created=T0 + t * H, summary={"session_context": {"latest_context_tokens": ctx},
                                                       "changed_files": ["x"]}, patch=f"p{t}")
    rep = env.report(_subs())
    assert metric(rep, 6, "benchmark_cost")["value"] == pytest.approx(10.0)
    assert metric(rep, 6, "failed_cost")["value"] == pytest.approx(5.0)
    assert metric(rep, 6, "unknown_cost_count")["value"] == 1
    ep = metric(rep, 6, "empty_patch_rate")
    assert ep["value"] == pytest.approx(1 / 5) and ep["n"] == 5  # i1, i2, s1 x3 completed implement turns
    assert metric(rep, 6, "empty_patch_cost")["value"] == pytest.approx(2.0)
    snow = one(rep, 6, kind="context_snowball", role="implement")
    assert snow["n_turn_pairs"] == 2
    assert snow["median_growth_tokens"] == pytest.approx(25_000)


def test_q6_reset_waste_idle_hours_and_eta(env: Env) -> None:
    weekly, rolling, sat = "claude:h1:default", "minimax:h2:default", "codex:h3:default"
    r1, r2 = T0 + 2 * D, T0 + 9 * D
    env.quota(weekly, [(T0, 30.0, r1), (T0 + 10 * H, 60.0, r1), (r1 + H, 5.0, r2), (r1 + 21 * H, 25.0, r2)])
    env.quota(rolling, [(T0, 70.0, r1), (r1 + H, 1.0, r2)])
    env.quota(sat, [(T0 + i * H, 99.6, r2) for i in range(7)] + [(T0 + 7 * H, 99.7, r2)])
    for sc, acc in ((weekly, "acc_w"), (rolling, "acc_r"), (sat, "acc_s")):
        env.attempt(env.task(f"x{acc}", "explore"), account=acc, scope=sc)
    rep = env.report(_subs(_sub("acc_w"), _sub("acc_r", window_type="rolling_5h_mapped"), _sub("acc_s")))
    w = one(rep, 6, kind="quota_scope", scope=weekly)
    assert w["reset_waste_pct"] == pytest.approx(40.0)
    assert w["eta_to_full_hours"] == pytest.approx(75.0 / 1.0)  # +20% over last 20h -> 1%/h
    assert w["status"] == "ok"
    ro = one(rep, 6, kind="quota_scope", scope=rolling)
    assert ro["reset_waste_pct"] is None
    s = one(rep, 6, kind="quota_scope", scope=sat)
    assert s["idle_hours_after_saturation"] == pytest.approx(7.0)
    assert s["eta_to_full_hours"] is None and s["status"] == "quota_saturated"


def test_q6_roi_merges_claude_fable_without_double_count(env: Env) -> None:
    sd, sf = "claude:h1:default", "claude:h1:fable"
    env.simple("review", account="acc_c", scope=sd, out=1_000_000)  # $10
    env.simple("review", account="acc_c", scope=sf, out=500_000, model="claude-opus-5-5")  # $5
    env.simple("review", account="acc_c", scope=sd, out=9_000_000, origin="benchmark")  # excluded from ROI
    env.main_chat(T0, "claude:default", 300_000)  # $3
    env.main_chat(T0 + H, "claude:fable", 200_000)  # $2
    env.simple("review", account="acc_nosub", scope="codex:h2:default", out=100_000)
    rep = env.report(_subs(_sub("acc_c", monthly=100.0)))
    r = one(rep, 6, kind="roi", account_id="acc_c")
    assert r["api_equiv_usd"] == pytest.approx(20.0)
    days = (UNTIL - SINCE) / D
    assert r["weekly_api_equiv_usd"] == pytest.approx(20.0 * 7 / days)
    assert r["roi"] == pytest.approx(20.0 * 7 / days * 4.345 / 100.0)
    assert r["status"] == "ok"
    n = one(rep, 6, kind="roi", account_id="acc_nosub")
    assert n["roi"] is None and n["status"] == "field_missing"


# ---------------------------------------------------------------------------
# Q7 — process & habits
# ---------------------------------------------------------------------------


def test_q7_adoption_and_milestone_segments(env: Env) -> None:
    ms = T0 + 10 * D
    # adoption: one adopted, one not adopted (turn+1), one caller missing
    env.task("n1", "implement", caller="c1")
    env.turn("n1", ended=T0 + 100, summary={"session_context": {"next_step_recommendation": "start_new_task"}})
    env.task("n2", "implement", created=T0 + 200, caller="c1")
    env.turn("n2", created=T0 + 200)
    env.task("n3", "implement", caller="c2")
    env.turn("n3", summary={"session_context": {"next_step_recommendation": "start_new_task"}})
    env.turn("n3", 2, created=T0 + 300)
    env.task("n4", "test", caller=None)
    env.turn("n4", summary={"session_context": {"next_step_recommendation": "start_new_task"}})
    for i in range(20):
        env.simple("review", started=T0 + D + i * 60, dur=100, out=1000)  # before: 10 tok/s
        env.simple("review", started=ms + D + i * 60, dur=50, out=1000)  # after: 20 tok/s
    for i in range(3):
        env.simple("review", started=ms + 2 * D + i, dur=1, out=999_999, origin="benchmark")  # excluded
    env.bench(sha="shaM", started=T0 + 2 * D, out=6000, dur=60)
    env.bench(sha="shaM", started=ms + 2 * D, out=12000, dur=60)
    rep = env.report(_subs(milestones=(Milestone(date=ms, label="瘦上下文 v2"),)))
    a = one(rep, 7, kind="adoption")
    assert (a["suggested"], a["adopted"], a["not_adopted"], a["caller_missing"]) == (3, 1, 1, 1)
    assert a["adoption_rate"] == pytest.approx(0.5)
    before = one(rep, 7, kind="segment_role", role="review", segment="before:2026-12-12")
    after = one(rep, 7, kind="segment_role", role="review", segment="from:2026-12-12")
    assert before["n"] == 20 and after["n"] == 20
    assert before["implied_speed"] == pytest.approx(10.0)
    assert after["implied_speed"] == pytest.approx(20.0)
    assert before["status"] == "ok" and after["status"] == "ok"
    b = one(rep, 7, kind="segment_benchmark", prompt_sha256="shaM")
    assert b["effective_output_per_min_before"] == pytest.approx(6000.0)
    assert b["effective_output_per_min_after"] == pytest.approx(12000.0)


def test_q7_insufficient_sample_below_20(env: Env) -> None:
    ms = T0 + 10 * D
    for i in range(5):
        env.simple("review", started=T0 + D + i * 60, dur=100, out=1000)
    rep = env.report(_subs(milestones=(Milestone(date=ms, label="m"),)))
    before = one(rep, 7, kind="segment_role", role="review", segment="before:2026-12-12")
    assert before["status"] == "insufficient_sample"
    assert not rows(rep, 7, kind="segment_benchmark")


def test_q7_config_generation_fallback_segments(env: Env) -> None:
    for i in range(3):
        env.simple("review", started=T0 + D + i * 60, dur=100, out=1000, generation=1)
        env.simple("review", started=T0 + 5 * D + i * 60, dur=100, out=1000, generation=2)
    rep = env.report(_subs())
    segs = {r["segment"] for r in rows(rep, 7, kind="segment_role", role="review")}
    assert segs == {"config_generation:1", "config_generation:2"}


def test_never_writes_db(env: Env) -> None:
    _dual(env, "p1", va="approved", vb="approved")
    env.conn.commit()
    before = env.path.stat().st_mtime_ns, env.path.read_bytes()
    env.report(_subs(), config=_cfg())
    assert (env.path.stat().st_mtime_ns, env.path.read_bytes()) == before
    assert math.isfinite(1.0)
