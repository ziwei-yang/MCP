"""V2-T1 — analytics v2 Q2–Q7（plan_v2.md 第 1 部分 / 第 2 部分 §6.2–§6.3）。"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

from agent_broker import analytics
from agent_broker.analytics import (
    MANUAL_CONFIRM_NOTE,
    METHODOLOGY_DOCS,
    STATUS_ORDER,
    CrossRoleAggregationError,
    build_report,
    duration_stats,
    extract_dual_review_pairs,
    merge_active_segments,
    quantile_linear,
)
from agent_broker.db import BrokerDB
from agent_broker.models import AccountConfig, QuotaOverride, WorkerConfig
from agent_broker.subscriptions import DEFAULT_THRESHOLDS, Milestone, PlanChange, Subscription, Subscriptions

T0 = 1_796_169_600.0  # 2026-12-02 00:00:00 UTC == 08:00 HKT
H = 3600.0
D = 86400.0
SINCE = T0 - D
UNTIL = T0 + 28 * D
PRICE = {"input": 1.0, "cache_read": 0.1, "cache_write": 1.25, "output": 10.0}
SC = "claude:h1:default"


def _sub(account_id: str, *, window_type: str = "weekly", monthly: float | None = 200.0,
         changes: tuple[float, ...] = ()) -> Subscription:
    return Subscription(
        account_id=account_id, plan="Max", monthly_cost_usd=monthly, currency="USD", effective_from=None,
        effective_to=None, window_type=window_type, notes=None,
        changes=tuple(PlanChange(date=d, kind="upgrade") for d in changes),
    )


def _subs(*subs: Subscription, milestones: tuple[Milestone, ...] = ()) -> Subscriptions:
    th = dict(DEFAULT_THRESHOLDS)
    th["cost_per_1pct_ref"] = None
    po = {m: PRICE for m in ("test-model", "model-a", "model-b", "model-c", "model-z", "claude-opus-5-5")}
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

    def task(self, tid: str, role: str, *, created: float = T0, parent: str | None = None,
             origin: str | None = None, caller: str | None = None) -> str:
        self.conn.execute(
            "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, parent_task_id, "
            "origin, caller, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, role, "read_only", "/r", "/r", "main", "abc", parent, origin, caller, created, created),
        )
        return tid

    def turn(self, tid: str, turn_id: int = 1, *, status: str = "completed", created: float = T0,
             ended: float | None = None, summary: dict[str, Any] | None = None, patch: str | None = None,
             active_attempt: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO turns(task_id, turn_id, prompt, status, active_attempt_id, summary_json, patch_sha256, "
            "created_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (tid, turn_id, "p", status, active_attempt, json.dumps(summary) if summary is not None else None,
             patch, created, ended if ended is not None else created + 60),
        )

    def attempt(self, tid: str, turn_id: int = 1, *, status: str = "completed", model: str | None = "model-a",
                worker: str = "w1", account: str = "acc1", scope: str = SC, started: float = T0,
                running: float | None = None, ended: float | None = T0 + 100, out: int | None = 1000,
                inp: int | None = 0, token_status: str | None = "recorded", error_code: str | None = None,
                effort: str | None = None, generation: int = 1) -> str:
        self.n += 1
        aid = f"a{self.n}"
        toks = (inp, 0, 0, out) if out is not None else (None, None, None, None)
        self.conn.execute(
            "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, "
            "quota_scope_id, model_id, effort, pool_name, tier_name, config_generation, runner_pid, "
            "runner_start_time, lease_expires_at, running_started_at, started_at, ended_at, error_code, "
            "input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, token_status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,'p','t',?,1,'x',?,?,?,?,?,?,?,?,?,?)",
            (aid, tid, turn_id, status, worker, account, scope.split(":")[0], scope, model, effort, generation,
             started, running, started, ended, error_code, *toks, token_status),
        )
        return aid

    def simple(self, role: str, *, started: float = T0, dur: float = 60.0, origin: str | None = None,
               **kw: Any) -> str:
        self.n += 1
        tid = self.task(f"t{self.n}", role, created=started, origin=origin)
        aid = self.attempt(tid, started=started, ended=started + dur, **kw)
        self.turn(tid, created=started, ended=started + dur, active_attempt=aid)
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

    def main_chat(self, hour: float, scope_key: str, out: int, model: str = "test-model") -> None:
        self.conn.execute(
            "INSERT INTO main_chat_usage_hourly(hour_bucket, source, scope_key, model, origin, output_tokens, events) "
            "VALUES (?,?,?,?,?,?,1)",
            (int(hour), "claude", scope_key, model, "main_chat", out),
        )

    def scan_state(self, source: str, last_scan_at: float | None, last_error: str | None = None) -> None:
        self.conn.execute("INSERT INTO main_chat_scan_state(source, cursor, last_scan_at, last_error) VALUES (?,?,?,?)",
                          (source, "c", last_scan_at, last_error))

    def snapshot(self, scope: str) -> None:
        drv, _, bucket = scope.split(":")
        self.conn.execute(
            "INSERT INTO quota_snapshots(quota_scope_id, driver, bucket, windows_json, ordinary_usage_allowed, "
            "last_applied_seq, probe_started_at, observed_at, source, last_error) VALUES (?,?,?,'{}',1,1,?,?,'p',NULL)",
            (scope, drv, bucket, T0, T0),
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
# 共享护栏
# ---------------------------------------------------------------------------


def test_build_report_produces_all_seven_sections_with_methodology(env: Env) -> None:
    rep = env.report(_subs())
    assert [s["question"] for s in rep["sections"]] == [1, 2, 3, 4, 5, 6, 7]
    for s in rep["sections"]:
        assert s["status"] in STATUS_ORDER
        assert s["methodology"] == METHODOLOGY_DOCS[s["question"]]
        for m in s["metrics"]:
            assert m["status"] in STATUS_ORDER
        for r in s["rows"]:
            assert r["status"] in STATUS_ORDER


def test_missing_db_still_yields_seven_field_missing_sections(tmp_path: Path) -> None:
    rep = build_report(tmp_path / "nope.db", subs=_subs(), since=SINCE, until=UNTIL)
    assert [s["question"] for s in rep["sections"]] == [1, 2, 3, 4, 5, 6, 7]
    assert all(s["status"] == "field_missing" for s in rep["sections"])
    assert all(s["methodology"]["how"] for s in rep["sections"])


def test_quantile_linear_still_matches_numpy() -> None:
    assert quantile_linear([10, 20, 30, 40, 50], 0.5) == pytest.approx(30.0)
    assert quantile_linear([], 0.5) is None


# ---------------------------------------------------------------------------
# 父轮次双路配对
# ---------------------------------------------------------------------------


def _round(env: Env, pid: str, round_no: int, *, models: tuple[str | None, str | None] = ("model-a", "model-b"),
           verdicts: tuple[str | None, str | None] = ("approved", "approved"),
           outs: tuple[int | None, int | None] = (2000, 1000),
           statuses: tuple[str, str] = ("completed", "completed"),
           started: float = T0, reports: bool = True, dur: float = 100.0,
           scopes: tuple[str, str] = (SC, SC), accounts: tuple[str, str] = ("acc1", "acc1")) -> list[str]:
    if round_no == 1:
        env.task(pid, "review", created=started)
    kids: list[tuple[str, str | None, str | None, str]] = []
    for i in range(2):
        cid = f"{pid}-r{round_no}-c{i}"
        env.task(cid, "review", created=started, parent=pid)
        aid = env.attempt(cid, status=statuses[i], model=models[i], started=started, ended=started + dur,
                          out=outs[i], scope=scopes[i], account=accounts[i],
                          token_status="recorded" if outs[i] is not None else "unknown")
        env.turn(cid, 1, status=statuses[i], created=started, ended=started + dur, active_attempt=aid)
        kids.append((cid, models[i], verdicts[i], statuses[i]))
    summ = None
    if reports:
        summ = {"dual_review": {"degraded_to_single": False},
                "reports": [{"route_index": i + 1, "child_task_id": cid, "model_id": m, "status": st,
                             "review_verdict": v} for i, (cid, m, v, st) in enumerate(kids)]}
    env.turn(pid, round_no, created=started, ended=started + dur + 20, summary=summ)
    return [k[0] for k in kids]


def test_pairs_are_built_per_parent_round_never_cross_round(env: Env) -> None:
    _round(env, "p1", 1, models=("model-a", "model-b"))
    _round(env, "p1", 2, models=("model-a", "model-c"), started=T0 + H)
    rep = env.report(_subs())
    assert one(rep, 2, kind="dual_pair", model_a="model-a", model_b="model-b")["n_rounds_total"] == 1
    assert one(rep, 2, kind="dual_pair", model_a="model-a", model_b="model-c")["n_rounds_total"] == 1
    assert len(rows(rep, 2, kind="dual_pair")) == 2


def test_only_child_turn_one_is_used(env: Env) -> None:
    kids = _round(env, "p1", 1)
    # 人工追加的第 2 轮（不同模型、巨量 token）绝不能污染第 1 轮配对
    aid = env.attempt(kids[0], 2, model="model-z", started=T0 + H, ended=T0 + H + 50, out=9_999_999)
    env.turn(kids[0], 2, created=T0 + H, ended=T0 + H + 50, active_attempt=aid)
    rep = env.report(_subs())
    r = one(rep, 2, kind="dual_pair", model_a="model-a", model_b="model-b")
    assert r["avg_tokens_a"] == pytest.approx(2000)
    assert not rows(rep, 2, model_a="model-z")


def test_legacy_fallback_pairs_same_second_children(env: Env) -> None:
    env.task("p2", "review", created=T0)
    for i, m in enumerate(("model-a", "model-b")):
        cid = f"p2-c{i}"
        env.task(cid, "review", created=T0, parent="p2")
        aid = env.attempt(cid, model=m, started=T0, ended=T0 + 100, out=1000)
        env.turn(cid, 1, created=T0, ended=T0 + 100, active_attempt=aid)
    env.task("p2-late", "review", created=T0 + 5000, parent="p2")  # 不同秒 -> 另一轮，只有 1 条
    aid = env.attempt("p2-late", model="model-c", started=T0 + 5000, ended=T0 + 5100, out=1000)
    env.turn("p2-late", 1, created=T0 + 5000, ended=T0 + 5100, active_attempt=aid)
    env.turn("p2", 1, created=T0, ended=T0 + 200)  # 无 reports
    rep = env.report(_subs())
    assert one(rep, 2, kind="dual_pair", model_a="model-a", model_b="model-b")["n_rounds_total"] == 1
    assert metric(rep, 2, "degraded_single_count")["value"] == 1


def test_degraded_to_single_is_counted_not_paired(env: Env) -> None:
    env.task("p3", "review", created=T0)
    env.task("p3-c0", "review", created=T0, parent="p3")
    aid = env.attempt("p3-c0", model="model-a", started=T0, ended=T0 + 100, out=1000)
    env.turn("p3-c0", 1, created=T0, ended=T0 + 100, active_attempt=aid)
    env.turn("p3", 1, created=T0, ended=T0 + 200,
             summary={"dual_review": {"degraded_to_single": True}, "reports": [{"child_task_id": "p3-c0"}]})
    rep = env.report(_subs())
    assert rows(rep, 2, kind="dual_pair") == []
    assert metric(rep, 2, "degraded_single_count")["value"] == 1


def test_same_model_pair_is_separated_and_missing_model_counted(env: Env) -> None:
    _round(env, "p4", 1, models=("model-a", "model-a"))
    # p5：一侧完全没有 attempt，报告里也没有 model_id -> 无法归一化
    env.task("p5", "review", created=T0)
    for i in range(2):
        cid = f"p5-c{i}"
        env.task(cid, "review", created=T0, parent="p5")
        env.turn(cid, 1, created=T0, ended=T0 + 100)
    env.turn("p5", 1, created=T0, ended=T0 + 200,
             summary={"reports": [{"child_task_id": "p5-c0"}, {"child_task_id": "p5-c1"}]})
    rep = env.report(_subs())
    assert one(rep, 2, kind="same_model_pair", model_a="model-a", model_b="model-a")["n_rounds_total"] == 1
    assert metric(rep, 2, "missing_model_pairs")["value"] == 1


def test_extract_dual_review_pairs_is_pure_read(env: Env) -> None:
    _round(env, "p1", 1)
    env.conn.commit()
    before = env.path.read_bytes()
    conn = analytics.open_ro(env.path)
    schema = analytics.SchemaInfo(conn)
    res = extract_dual_review_pairs(conn, schema, since=SINCE, until=UNTIL)
    conn.close()
    assert len(res["pairs"]) == 1
    assert res["pairs"][0]["a"]["model"] == "model-a"
    assert env.path.read_bytes() == before


# ---------------------------------------------------------------------------
# 三路审核（T19）：轮次单独计数；两路正向当一对；反方和被换下的不进配对
# ---------------------------------------------------------------------------

LANES = ("forward1", "forward2", "adversary")
_OLD_PLAN_REVIEW_COLS = (
    "review_task_id, review_turn_id, plan_repo_root, plan_rel_path, plan_part, submitted_path, "
    "submitted_body_sha256, submitted_has_marker, review_mode, single_lane_reason, status, converged, "
    "created_at, completed_at"
)


def _plan_review_row(env: Env, pid: str, turn: int, mode: str | None, *, status: str = "converged",
                     reason: str | None = None, started: float = T0, rel: str = "wip/a/plan.md",
                     scheme: str | None = None) -> int:
    """一行顶层计划审核记录；scheme 不给就不碰新列（旧办法的记录就是这样）。"""
    cur = env.conn.execute(
        f"INSERT INTO plan_reviews({_OLD_PLAN_REVIEW_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (pid, turn, "/r", rel, 2, f"/r/{rel}", "sha", 1, mode, reason, status,
         1 if status == "converged" else 0, started, started + 300),
    )
    rid = int(cur.lastrowid or 0)
    if scheme is not None:
        env.conn.execute("UPDATE plan_reviews SET scheme=? WHERE id=?", (scheme, rid))
    return rid


def _triple_round(env: Env, pid: str, turn: int = 1, *, models: tuple[str, str, str] = ("model-a", "model-b", "model-c"),
                  outs: tuple[int, int, int] = (2000, 1000, 7000), replaced: tuple[tuple[str, str], ...] = (),
                  missing: tuple[str, ...] = (), started: float = T0) -> dict[str, str]:
    """一轮三路审核：父任务、plan_reviews、各路子任务、plan_lanes。

    replaced 里每项是 (哪一路, 模型)：先跑、没跑成、被换下的那一次，建得比最终那一路早 30 秒。
    missing 里的路最后没有有效的回答（三路凑不齐）。返回各路最终有效的子任务 ID。
    """
    if turn == 1:
        env.task(pid, "plan_review", created=started)
    env.turn(pid, turn, created=started, ended=started + 300,
             summary={"triple_review": {"mode": "triple"}, "plan_review": {"review_mode": "triple"}})
    rid = _plan_review_row(env, pid, turn, "triple", status="lanes_incomplete" if missing else "converged",
                           started=started, scheme="triple")
    index: dict[str, int] = {}

    def lane_child(lane: str, model: str, out: int, ok: bool, at: float) -> str:
        index[lane] = index.get(lane, 0) + 1
        cid = f"{pid}-t{turn}-{lane}-{index[lane]}"
        env.task(cid, "plan_review", created=at, parent=pid)
        env.conn.execute("UPDATE tasks SET review_lane=? WHERE task_id=?", (lane, cid))
        st = "completed" if ok else "failed"
        aid = env.attempt(cid, status=st, model=model, started=at, ended=at + 100, out=out)
        env.turn(cid, 1, status=st, created=at, ended=at + 100, active_attempt=aid)
        env.conn.execute(
            "INSERT INTO plan_lanes(review_id, lane, model_index, model_family, model, reask_count, status, "
            "result_json, created_at, updated_at) VALUES (?,?,?,?,?,0,?,?,?,?)",
            (rid, lane, index[lane], model, model, "valid" if ok else "failed",
             json.dumps({"child_task_id": cid}), at, at + 100),
        )
        return cid

    for lane, model in replaced:
        lane_child(lane, model, 999_999, False, started)
    final: dict[str, str] = {}
    for lane, model, out in zip(LANES, models, outs):
        if lane in missing:
            lane_child(lane, model, out, False, started)
            continue
        final[lane] = lane_child(lane, model, out, True, started + (30 if lane in dict(replaced) else 0))
    lanes = [{"lane": lane, "child_task_id": cid, "valid": True, "status": "completed",
              "model_id": models[LANES.index(lane)]} for lane, cid in final.items()]
    env.conn.execute("UPDATE plan_reviews SET lanes_json=? WHERE id=?", (json.dumps(lanes), rid))
    return final


def _pairs(env: Env) -> dict[str, Any]:
    env.conn.commit()
    conn = analytics.open_ro(env.path)
    try:
        return extract_dual_review_pairs(conn, analytics.SchemaInfo(conn), since=SINCE, until=UNTIL)
    finally:
        conn.close()


def test_triple_rounds_counted_separately(env: Env) -> None:
    for pid, mode, reason in (("d1", "dual", None), ("s1", "single", "pool_degraded")):
        env.task(pid, "plan_review", created=T0)
        env.turn(pid, 1, created=T0, ended=T0 + 300)
        _plan_review_row(env, pid, 1, mode, reason=reason)
    _triple_round(env, "t1")
    _triple_round(env, "t2", replaced=(("forward2", "model-z"),), started=T0 + H)
    pr = env.report(_subs())["plan_gates"]["plan_reviews"]
    assert pr["total_rounds"] == 4
    assert pr["dual_rounds"] == 1  # 三路的轮次不算进两路
    assert pr["single_lane_rounds"] == 1  # 也不算进单路
    assert pr["single_lane_by_reason"] == {"pool_degraded": 1}
    assert pr["triple_rounds"] == 2
    assert pr["triple_replaced_lanes"] == 1  # 被换下的单独计数


def test_forward_pair_from_triple_used_for_dual_stats(env: Env) -> None:
    # forward1 先用 model-z 没跑成、被换下，换 model-a 才有效：只有最终有效的那一路进配对
    final = _triple_round(env, "t1", replaced=(("forward1", "model-z"),))
    res = _pairs(env)
    assert [(p["a"]["task_id"], p["b"]["task_id"]) for p in res["pairs"]] == [(final["forward1"], final["forward2"])]
    assert (res["triple_rounds"], res["triple_replaced_lanes"], res["triple_unpaired_rounds"]) == (1, 1, 0)
    assert res["degraded_single_count"] == 0  # 晚建的那个子任务不能被当成「单路降级」

    rep = env.report(_subs())
    r = one(rep, 2, kind="dual_pair", model_a="model-a", model_b="model-b")
    assert r["n_rounds_total"] == 1 and r["n_pairs_token"] == 1
    assert r["avg_tokens_a"] == pytest.approx(2000) and r["avg_tokens_b"] == pytest.approx(1000)
    assert not [x for x in sec(rep, 2)["rows"] if "model-z" in (x.get("model_a"), x.get("model_b"))]
    assert metric(rep, 2, "dual_rounds_total")["value"] == 1
    assert metric(rep, 2, "degraded_single_count")["value"] == 0
    assert metric(rep, 2, "triple_rounds_total")["value"] == 1
    assert metric(rep, 2, "triple_replaced_lanes")["value"] == 1


def test_adversary_not_mixed_into_pair_stats(env: Env) -> None:
    _triple_round(env, "t1")
    # 第二轮正向第二路没跑成：只剩正向第一路和反方，这两路任务书不同，不能凑成一对
    _triple_round(env, "t2", missing=("forward2",), started=T0 + H)
    res = _pairs(env)
    assert len(res["pairs"]) == 1
    assert {res["pairs"][0]["a"]["model"], res["pairs"][0]["b"]["model"]} == {"model-a", "model-b"}
    assert (res["triple_rounds"], res["triple_unpaired_rounds"]) == (2, 1)
    assert res["degraded_single_count"] == 0

    rep = env.report(_subs())
    q2 = [x for x in sec(rep, 2)["rows"] if x["kind"] in ("dual_pair", "same_model_pair")]
    assert [(x["model_a"], x["model_b"], x["n_rounds_total"]) for x in q2] == [("model-a", "model-b", 1)]
    for q in (2, 3, 6):  # 反方的模型不出现在任何一张配对表里
        assert not [x for x in sec(rep, q)["rows"]
                    if x.get("kind") in ("dual_pair", "same_model_pair", "dual_speed", "same_task_sub_cost")
                    and "model-c" in (x.get("model_a"), x.get("model_b"))]

    # 旧版那处配对（只认恰好两个子任务）同样只取两路正向：t2 剩下的正向第一路加反方正好两个，也不能配
    conn = analytics.open_ro(env.path)
    try:
        ctx = analytics._Ctx(conn, analytics.SchemaInfo(conn), SINCE, UNTIL, _subs(),
                             analytics.load_peak_window(Path("/nonexistent/tier_schedule.yaml")),
                             analytics.resolve_thresholds(_subs()))
        v1 = analytics._dual_pairs(ctx)
    finally:
        conn.close()
    assert [(p["parent"], p["a"]["model"], p["b"]["model"]) for p in v1] == [("t1", "model-a", "model-b")]


def test_old_db_without_new_columns(env: Env) -> None:
    _round(env, "p1", 1)
    env.task("s1", "plan_review", created=T0)
    env.turn("s1", 1, created=T0, ended=T0 + 300)
    _plan_review_row(env, "s1", 1, "single", reason="pool_degraded")
    before = env.report(_subs())

    # 把库退回到没有三路那些表和列的样子
    env.conn.execute("ALTER TABLE tasks DROP COLUMN review_lane")
    for col in ("scheme", "part1_sha256", "body_norm_sha256", "plan_copy_path", "rules_commit", "table_sha256",
                "round_no", "counts_round", "plan_scale", "user_notice"):
        if col in {r[1] for r in env.conn.execute("PRAGMA table_info(plan_reviews)")}:
            env.conn.execute(f"ALTER TABLE plan_reviews DROP COLUMN {col}")
    for table in ("plan_lanes", "plan_lane_turns"):
        env.conn.execute(f"DROP TABLE {table}")
    after = env.report(_subs())

    assert after["sections"] == before["sections"]
    assert after["plan_gates"] == before["plan_gates"]
    assert "triple_rounds" not in after["plan_gates"]["plan_reviews"]
    assert one(after, 2, kind="dual_pair", model_a="model-a", model_b="model-b")["n_rounds_total"] == 1
    conn = analytics.open_ro(env.path)
    try:
        schema = analytics.SchemaInfo(conn)
        assert analytics.extract_triple_rounds(conn, schema) == {}
        assert analytics.plan_lane_status(conn, schema) == []
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Q2
# ---------------------------------------------------------------------------


def test_q2_is_ok_with_ten_pairs_and_no_benchmark(env: Env) -> None:
    for i in range(10):
        _round(env, f"p{i}", 1, started=T0 + i * H, outs=(2000, 1000))
    rep = env.report(_subs())
    r = one(rep, 2, kind="dual_pair", model_a="model-a", model_b="model-b")
    assert r["n_pairs_token"] == 10
    assert r["token_ratio_avg"] == pytest.approx(2.0)
    assert r["token_ratio_median"] == pytest.approx(2.0)
    assert r["output_ratio_avg"] == pytest.approx(2.0)
    assert r["n_pairs_verdict"] == 10 and r["disagree_rate"] == pytest.approx(0.0)
    assert r["status"] == "ok"
    assert sec(rep, 2)["status"] == "ok"
    assert rows(rep, 2, kind="track_b") == []  # 没有标定题也绝不置灰


def test_q2_fail_rate_covers_all_ended_rounds(env: Env) -> None:
    for i in range(9):
        _round(env, f"p{i}", 1, started=T0 + i * H)
    _round(env, "pf", 1, started=T0 + 10 * H, statuses=("completed", "failed"), outs=(2000, None))
    rep = env.report(_subs())
    r = one(rep, 2, kind="dual_pair", model_a="model-a", model_b="model-b")
    assert r["n_rounds_total"] == 10
    assert r["n_pairs_token"] == 9
    assert r["fail_rate_a"] == pytest.approx(0.0)
    assert r["fail_rate_b"] == pytest.approx(0.1)


def test_q2_missing_verdicts_are_not_zero_disagreement(env: Env) -> None:
    _round(env, "p1", 1, verdicts=(None, None))
    rep = env.report(_subs())
    r = one(rep, 2, kind="dual_pair", model_a="model-a", model_b="model-b")
    assert r["disagree_rate"] is None
    assert r["verdict_missing_pairs"] == 1
    assert r["verdict_label"] == "历史缺失"


# ---------------------------------------------------------------------------
# Q2 同题隐含美元成本（plan_q2_implied_cost.md T0）
# ---------------------------------------------------------------------------

SA = "claude:acc1:default"
SB = "glm:acc2:default"
Q2_COST_KEYS = ("implied_usd_per_1m_a", "implied_usd_per_1m_b", "implied_cost_usd_a", "implied_cost_usd_b",
                "cost_ratio_avg", "cost_basis_a", "cost_basis_b", "cost_verdict", "scope_a", "scope_b",
                "account_a", "account_b", "monthly_cost_usd_a", "monthly_cost_usd_b",
                "weekly_capacity_tokens_a", "weekly_capacity_tokens_b")


def _q1row(scope: str, *, account: str | None = "acc1", tokens: float | None = 1.0e9, burned: float = 50.0,
           mainchat: bool = True, zero: float | None = 0.05, comparable: bool = True,
           win_end: float = T0 + 5 * D) -> dict[str, Any]:
    per1 = (tokens / burned) if (tokens is not None and burned >= 10.0) else None
    return {
        "kind": "weekly_capacity", "scope": scope, "account_id": account, "driver": scope.split(":")[0],
        "bucket": scope.split(":")[-1], "period": f"cycle:{win_end}", "win_start": win_end - 5 * D,
        "win_end": win_end, "observed_hours": 120.0, "burned_pct": burned, "mainchat_source_present": mainchat,
        "saturated": False, "comparable": comparable, "zero_activity_unattributed_pct": zero,
        "unattributed_pct": zero if mainchat else 1.0, "tokens_total": tokens, "tokens_per_1pct_total": per1,
        "weekly_capacity_tokens": per1 * 100.0 if per1 is not None else None, "status": "ok", "note": "",
    }


def _patch_q1(monkeypatch: pytest.MonkeyPatch, q1_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake(conn: Any, schema: Any, **kw: Any) -> analytics.Section:
        calls.append(kw)
        return analytics.make_section(1, analytics.Q1_TITLE, [], [dict(r) for r in q1_rows], METHODOLOGY_DOCS[1])

    monkeypatch.setattr(analytics, "compute_q1", fake)
    return calls


def _cost_rounds(env: Env, *, models: tuple[str, str] = ("model-a", "model-b"),
                 outs: tuple[int, int] = (1000, 2000), scopes: tuple[str, str] = (SA, SB),
                 accounts: tuple[str, str] = ("acc1", "acc2"), n: int = 10) -> None:
    for i in range(n):
        _round(env, f"pc{i}", 1, started=T0 + i * H, models=models, outs=outs, scopes=scopes, accounts=accounts)


def _ab_subs() -> Subscriptions:
    return _subs(_sub("acc1", monthly=200.0), _sub("acc2", monthly=50.0))


def _u(monthly: float, cap: float) -> float:
    return (monthly / analytics.WEEKS_PER_MONTH) / (cap / 1e6)


def test_q2_exact_cost_reverses_token_winner(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch_q1(monkeypatch, [_q1row(SA, account="acc1"), _q1row(SB, account="acc2")])
    _cost_rounds(env)
    rep = env.report(_ab_subs())
    assert len(calls) == 1
    r = one(rep, 2, kind="dual_pair", model_a="model-a", model_b="model-b")
    assert r["token_ratio_avg"] == pytest.approx(0.5)  # A 省 Token
    ua, ub = _u(200.0, 2.0e9), _u(50.0, 2.0e9)
    assert r["implied_usd_per_1m_a"] == pytest.approx(ua)
    assert r["implied_usd_per_1m_b"] == pytest.approx(ub)
    assert r["implied_cost_usd_a"] == pytest.approx(1000 / 1e6 * ua)
    assert r["implied_cost_usd_b"] == pytest.approx(2000 / 1e6 * ub)
    assert r["cost_ratio_avg"] == pytest.approx(2.0)  # 但 B 更省钱
    assert (r["cost_basis_a"], r["cost_basis_b"], r["cost_verdict"]) == ("sub_implied", "sub_implied", "exact")
    assert (r["scope_a"], r["scope_b"], r["account_a"], r["account_b"]) == (SA, SB, "acc1", "acc2")
    assert (r["monthly_cost_usd_a"], r["monthly_cost_usd_b"]) == (200.0, 50.0)
    assert r["weekly_capacity_tokens_a"] == pytest.approx(2.0e9)
    assert r["weekly_capacity_tokens_b"] == pytest.approx(2.0e9)
    assert r["avg_tokens_a"] == pytest.approx(1000) and r["n_pairs_token"] == 10  # 旧字段原样保留


def test_q2_at_least_when_cheaper_side_is_upper_bound(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_q1(monkeypatch, [_q1row(SA, account="acc1"), _q1row(SB, account="acc2", mainchat=False)])
    _cost_rounds(env)
    r = one(env.report(_ab_subs()), 2, kind="dual_pair")
    assert (r["cost_basis_a"], r["cost_basis_b"]) == ("sub_implied", "sub_implied_upper")
    assert r["implied_cost_usd_b"] < r["implied_cost_usd_a"]
    assert r["cost_verdict"] == "at_least"


@pytest.mark.parametrize("a_kw,b_kw", [
    ({"zero": 0.30}, {}),  # 败方（A，较贵）未归因 > 20% -> 上界
    ({"mainchat": False}, {"mainchat": False}),  # 双侧上界
])
def test_q2_upper_bound_only_when_loser_is_upper_bound(env: Env, monkeypatch: pytest.MonkeyPatch,
                                                       a_kw: dict[str, Any], b_kw: dict[str, Any]) -> None:
    _patch_q1(monkeypatch, [_q1row(SA, account="acc1", **a_kw), _q1row(SB, account="acc2", **b_kw)])
    _cost_rounds(env)
    r = one(env.report(_ab_subs()), 2, kind="dual_pair")
    assert r["cost_basis_a"] == "sub_implied_upper"
    assert r["implied_cost_usd_a"] > r["implied_cost_usd_b"]
    assert r["cost_verdict"] == "upper_bound_only"


def test_q2_subscribed_without_q1_is_unpriced_not_api_list(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_q1(monkeypatch, [_q1row(SA, account="acc1")])  # SB 无 Q1 行；model-b 却有参考价
    _cost_rounds(env)
    r = one(env.report(_ab_subs()), 2, kind="dual_pair")
    assert r["implied_cost_usd_a"] is not None and r["cost_basis_a"] == "sub_implied"
    assert r["implied_usd_per_1m_b"] is None and r["implied_cost_usd_b"] is None
    assert r["cost_basis_b"] is None and r["cost_basis_b"] != "api_list"
    assert r["monthly_cost_usd_b"] == 50.0
    assert r["cost_ratio_avg"] is None
    assert r["cost_verdict"] == "unpriced"


def test_q2_pay_as_you_go_api_uses_list_price(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_q1(monkeypatch, [_q1row(SA, account="acc1")])
    _cost_rounds(env, models=("model-a", "deepseek-v4-pro"), scopes=(SA, "deepseek:ds1:default"),
                 accounts=("acc1", "ds1"))
    r = one(env.report(_ab_subs()), 2, kind="dual_pair", model_a="deepseek-v4-pro", model_b="model-a")
    assert r["cost_basis_a"] == "api_list" and r["monthly_cost_usd_a"] is None
    assert r["implied_cost_usd_a"] == pytest.approx(2000 * 1.98 / 1e6)
    assert r["implied_usd_per_1m_a"] == pytest.approx(1.98)
    assert r["cost_basis_b"] == "sub_implied"
    assert r["cost_verdict"] == "exact"


def test_q2_same_model_pair_carries_cost_fields(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_q1(monkeypatch, [_q1row(SA, account="acc1")])
    _cost_rounds(env, models=("model-a", "model-a"), scopes=(SA, SA), accounts=("acc1", "acc1"), outs=(1000, 1000))
    r = one(env.report(_ab_subs()), 2, kind="same_model_pair")
    assert all(k in r for k in Q2_COST_KEYS)
    assert r["cost_verdict"] == "exact" and r["cost_ratio_avg"] == pytest.approx(1.0)


def test_q2_without_subs_or_q1_never_fills_zero(env: Env) -> None:
    _round(env, "p1", 1, models=("model-q", "model-r"))  # 无订阅、无参考价、无 Q1
    r = one(env.report(_subs()), 2, kind="dual_pair")
    for k in ("implied_usd_per_1m_a", "implied_usd_per_1m_b", "implied_cost_usd_a", "implied_cost_usd_b",
              "cost_ratio_avg", "cost_basis_a", "cost_basis_b"):
        assert r[k] is None, k
    assert r["cost_verdict"] == "unpriced"


def test_scope_implied_price_skips_near_all_zero_activity_cycles() -> None:
    subs = _ab_subs()
    rows_ = [_q1row(SA, tokens=1.0e9, burned=50.0, zero=0.05),
             _q1row(SA, tokens=1.0e7, burned=40.0, zero=0.97, win_end=T0 + 12 * D),
             _q1row(SA, tokens=5.0e8, burned=5.0, zero=0.0, comparable=False),  # 不可比，跳过
             _q1row(SB, account="acc2", tokens=1.0e6, burned=30.0)]  # 其它桶，跳过
    got = analytics._scope_implied_usd_per_1m(rows_, subs, SA, "acc1")
    assert got["is_subscribed"] is True
    assert got["weekly_capacity_tokens"] == pytest.approx(2.0e9)
    assert got["implied_usd_per_1m"] == pytest.approx(_u(200.0, 2.0e9))
    assert got["monthly_cost_usd"] == 200.0
    # 过滤前 comp 的 burned 加权未归因 = (0.05*50 + 0.97*40) / 90 > 20% -> 诚实标上界
    assert got["cost_basis"] == "sub_implied_upper"


def test_scope_implied_price_all_zero_activity_returns_none() -> None:
    rows_ = [_q1row(SA, zero=0.95), _q1row(SA, zero=0.99, win_end=T0 + 12 * D)]
    got = analytics._scope_implied_usd_per_1m(rows_, _ab_subs(), SA, "acc1")
    assert got["is_subscribed"] is True
    assert got["implied_usd_per_1m"] is None and got["cost_basis"] is None


def test_scope_implied_price_account_fallback_and_subscription_flags() -> None:
    subs = _ab_subs()
    got = analytics._scope_implied_usd_per_1m([_q1row(SA, account="acc1")], subs, SA, None)
    assert got["account_id"] == "acc1" and got["is_subscribed"] is True
    assert got["cost_basis"] == "sub_implied"
    assert got["implied_usd_per_1m"] == pytest.approx(_u(200.0, 2.0e9))
    missing = analytics._scope_implied_usd_per_1m([], subs, SB, "acc2")
    assert missing["is_subscribed"] is True and missing["implied_usd_per_1m"] is None
    api = analytics._scope_implied_usd_per_1m([], subs, "deepseek:ds1:default", "ds1")
    assert api["is_subscribed"] is False and api["implied_usd_per_1m"] is None
    none_subs = analytics._scope_implied_usd_per_1m([_q1row(SA)], None, SA, "acc1")
    assert none_subs["is_subscribed"] is False and none_subs["implied_usd_per_1m"] is None


@pytest.mark.parametrize("ca,cb,ba,bb,want", [
    (None, 1.0, "sub_implied", "sub_implied", "unpriced"),
    (1.0, 0.0, "sub_implied", "sub_implied", "unpriced"),
    (1.0, 2.0, "sub_implied", "api_list", "exact"),
    (2.0, 1.0, "api_list", "api_list", "exact"),
    (1.0, 2.0, "sub_implied_upper", "sub_implied", "at_least"),
    (2.0, 1.0, "api_list", "sub_implied_upper", "at_least"),
    (1.0, 2.0, "sub_implied", "sub_implied_upper", "upper_bound_only"),
    (1.0, 2.0, "sub_implied_upper", "sub_implied_upper", "upper_bound_only"),
    (1.0, 1.0, "sub_implied_upper", "sub_implied", "at_least"),  # 相等时胜方取 A
    (1.0, 1.0, "sub_implied", "sub_implied_upper", "upper_bound_only"),
])
def test_classify_cost_verdict_four_tiers(ca: float | None, cb: float | None, ba: str, bb: str, want: str) -> None:
    assert analytics._classify_cost_verdict(ca, cb, ba, bb) == want


def test_ctx_q1_is_lazy_and_cached(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.conn.commit()
    calls = _patch_q1(monkeypatch, [])
    subs = _subs()
    conn = analytics.open_ro(env.path)
    try:
        schema = analytics.SchemaInfo(conn)
        peak = analytics.load_peak_window(Path("/nonexistent/tier_schedule.yaml"))
        th = analytics.resolve_thresholds(subs)
        ctx = analytics._Ctx(conn, schema, SINCE, UNTIL, subs, peak, th)
        assert calls == []
        s1 = ctx.q1()
        assert ctx.q1() is s1 and len(calls) == 1
        assert (calls[0]["since"], calls[0]["until"], calls[0]["subs"]) == (SINCE, UNTIL, subs)
        preset = analytics.make_section(1, analytics.Q1_TITLE, [], [])
        ctx2 = analytics._Ctx(conn, schema, SINCE, UNTIL, subs, peak, th, _q1_section=preset)
        assert ctx2.q1() is preset and len(calls) == 1
    finally:
        conn.close()


def test_build_report_runs_compute_q1_once(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    orig = analytics.compute_q1
    calls: list[int] = []

    def counting(*a: Any, **k: Any) -> analytics.Section:
        calls.append(1)
        return orig(*a, **k)

    monkeypatch.setattr(analytics, "compute_q1", counting)
    _round(env, "p1", 1)
    env.report(_subs())
    assert len(calls) == 1


def test_q2_title_and_methodology_mention_implied_cost() -> None:
    assert "省钱" in analytics.SECTION_TITLES[2]
    doc = METHODOLOGY_DOCS[2]
    assert any("隐含单价" in f and "4.345" in f for f in doc["formulas"])
    assert any("同题隐含花费" in f for f in doc["formulas"])
    joined = "".join(doc["caveats"])
    assert "≤" in joined and "95%" in joined and "Q6" in joined


# ---------------------------------------------------------------------------
# Q3
# ---------------------------------------------------------------------------


def test_q3_dual_speed_and_effective_rate(env: Env) -> None:
    for i in range(10):
        _round(env, f"p{i}", 1, started=T0 + i * H, outs=(2000, 1000), dur=100.0 if i else 200.0)
    rep = env.report(_subs())
    r = one(rep, 3, kind="dual_speed", model_a="model-a", model_b="model-b")
    assert r["n_pairs_duration"] == 10
    assert r["median_sec_a"] == pytest.approx(100.0)
    assert r["median_sec_b"] == pytest.approx(100.0)
    assert r["duration_ratio"] == pytest.approx(1.0)
    assert r["effective_tasks_per_hour_a"] == pytest.approx(36.0)
    assert r["raw_output_tps_a"] == pytest.approx(20.0)
    assert r["q2_token_ratio_avg"] == pytest.approx(2.0)
    assert r["status"] == "ok"
    assert sec(rep, 3)["status"] == "ok"


def test_q3_role_duration_kept_and_cross_role_rejected(env: Env) -> None:
    for i in range(3):
        env.simple("review", model="model-a", started=T0 + i * 60, dur=100, out=1000)
    env.simple("implement", model="model-a", started=T0 + 500, dur=777, out=1000)
    rep = env.report(_subs())
    assert one(rep, 3, kind="role_duration", role="review", model_id="model-a", peak_offpeak="all")["n"] == 3
    assert one(rep, 3, kind="role_duration", role="implement", model_id="model-a", peak_offpeak="all")["n"] == 1
    with pytest.raises(CrossRoleAggregationError):
        duration_stats([{"role": "review", "duration": 1.0}, {"role": "implement", "duration": 2.0}], role="review")


# ---------------------------------------------------------------------------
# Q4
# ---------------------------------------------------------------------------


def _early_clear(env: Env, scope: str, start: float, used: float = 60.0) -> None:
    r1 = start + 3 * D
    env.quota(scope, [(start, used, r1), (start + H, 2.0, start + H + 7 * D),
                      (start + 2 * H, 3.0, start + H + 7 * D)])


def test_q4_ranking_counts_and_no_history_bucket(env: Env) -> None:
    _early_clear(env, "claude:h1:default", T0, used=60.0)
    _early_clear(env, "codex:h2:default", T0, used=40.0)
    env.attempt(env.task("x1", "explore"), account="acc_claude", scope="claude:h1:default")
    env.attempt(env.task("x2", "explore"), account="acc_codex", scope="codex:h2:default")
    env.snapshot("agy:h9:argon")
    rep = env.report(_subs(_sub("acc_claude"), _sub("acc_codex")))
    c = one(rep, 4, scope="claude:h1:default")
    k = one(rep, 4, scope="codex:h2:default")
    assert c["confirmed_total"] == 1 and k["confirmed_total"] == 1
    assert (c["rank"], k["rank"]) == (1, 2)  # 同次数按白送额度降序
    assert c["gifted_pct_total"] > k["gifted_pct_total"]
    assert c["observed_days"] == pytest.approx(2 * H / D)
    assert c["status"] == "ok"
    assert "持续累积中" in c["note"]
    assert sec(rep, 4)["status"] == "ok"
    nh = one(rep, 4, scope="agy:h9:argon")
    assert nh["status"] == "no_history" and nh["rank"] is None


# ---------------------------------------------------------------------------
# Q5
# ---------------------------------------------------------------------------


def _q5_samples(n: int = 6) -> list[tuple[float, float, float | None]]:
    return [(T0 + i * H, float(i), T0 + 6 * D) for i in range(n)]


def test_q5_running_attempt_marks_incomplete_end(env: Env) -> None:
    env.quota(SC, _q5_samples())
    env.simple("review", model="model-a", started=T0 + H, dur=0.0, out=1000)
    env.conn.execute("UPDATE attempts SET ended_at = NULL WHERE task_id = 't1'")
    rep = env.report(_subs(_sub("acc1")))
    r = one(rep, 5, scope=SC, window="7d")
    assert r["segments_total"] == 1
    assert r["segments_incomplete_end"] == 1
    assert r["segments_eligible"] == 0
    assert r["avg_pct_per_task"] is None
    assert r["recommendation"] == "keep"


def test_q5_task_running_before_first_sample_marks_incomplete_start(env: Env) -> None:
    env.quota(SC, _q5_samples())
    env.simple("review", model="model-a", started=T0 - H, dur=2 * H, out=1000)
    rep = env.report(_subs(_sub("acc1")))
    r = one(rep, 5, scope=SC, window="7d")
    assert r["segments_incomplete_start"] == 1
    assert r["segments_eligible"] == 0


def test_q5_zero_delta_intervals_are_kept_in_one_segment(env: Env) -> None:
    samples = [(T0, 0.0, T0 + 6 * D), (T0 + H, 1.0, T0 + 6 * D), (T0 + 2 * H, 1.0, T0 + 6 * D),
               (T0 + 3 * H, 1.0, T0 + 6 * D), (T0 + 4 * H, 3.0, T0 + 6 * D), (T0 + 5 * H, 3.0, T0 + 6 * D)]
    env.quota(SC, samples)
    for i in range(4):
        env.simple("review", model="model-a", started=T0 + i * H + 600, dur=600, out=1000)
    rep = env.report(_subs(_sub("acc1")))
    r = one(rep, 5, scope=SC, window="7d")
    assert r["segments_total"] == 1  # 中间真实 0 增量间隔没有被切碎
    assert r["sum_delta_pct"] == pytest.approx(3.0)
    assert r["sum_n_done"] == 4
    assert r["avg_pct_per_task"] == pytest.approx(0.75)


def test_q5_crossed_reset_segment_is_excluded(env: Env) -> None:
    samples = [(T0, 50.0, T0 + 6 * D), (T0 + H, 55.0, T0 + 6 * D), (T0 + 2 * H, 2.0, T0 + 6 * D),
               (T0 + 3 * H, 8.0, T0 + 6 * D), (T0 + 4 * H, 9.0, T0 + 6 * D)]
    env.quota(SC, samples)
    for i in range(4):
        env.simple("review", model="model-a", started=T0 + i * H + 600, dur=600, out=1000)
    rep = env.report(_subs(_sub("acc1")))
    r = one(rep, 5, scope=SC, window="7d")
    assert r["segments_crossed_reset"] == 1
    assert r["segments_eligible"] == 0


def test_q5_placeholder_5h_zero_is_not_observable(env: Env) -> None:
    env.quota(SC, _q5_samples(), used_5h=[0.0] * 6, resets_5h=[T0 + (i + 1) * 5 * H for i in range(6)])
    rep = env.report(_subs(_sub("acc1")))
    r = one(rep, 5, scope=SC, window="5h")
    assert r["window_observable"] is False
    assert r["status"] == "field_missing"
    assert r["avg_pct_per_task"] is None


def test_q5_5h_observable_when_used_5h_positive(env: Env) -> None:
    env.quota(SC, _q5_samples(), used_5h=[0.0, 2.0, 4.0, 6.0, 8.0, 10.0],
              resets_5h=[T0 + 6 * H] * 6)
    for i in range(4):
        env.simple("review", model="model-a", started=T0 + i * H + 600, dur=600, out=1000)
    rep = env.report(_subs(_sub("acc1")))
    r = one(rep, 5, scope=SC, window="5h")
    assert r["window_observable"] is True
    assert r["segments_total"] >= 1


def test_q5_scan_watermark_uses_last_scan_at(env: Env) -> None:
    env.quota(SC, _q5_samples())
    for i in range(4):
        env.simple("review", model="model-a", started=T0 + i * H + 600, dur=600, out=1000)
    env.scan_state("claude", T0 + 2 * H)  # 覆盖不到段末
    rep = env.report(_subs(_sub("acc1")))
    r = one(rep, 5, scope=SC, window="7d")
    assert r["segments_unscanned_or_mainchat"] == 1
    assert r["clean_sum_n_done"] == 0

    env.conn.execute("UPDATE main_chat_scan_state SET last_scan_at = ?", (T0 + 5 * H + 600,))
    rep2 = env.report(_subs(_sub("acc1")))
    r2 = one(rep2, 5, scope=SC, window="7d")
    assert r2["segments_unscanned_or_mainchat"] == 0
    assert r2["clean_sum_n_done"] == 4

    env.conn.execute("UPDATE main_chat_scan_state SET last_error = 'boom'")
    rep3 = env.report(_subs(_sub("acc1")))
    assert one(rep3, 5, scope=SC, window="7d")["segments_unscanned_or_mainchat"] == 1


def test_q5_recommendation_needs_twenty_clean_tasks(env: Env) -> None:
    env.quota(SC, [(T0 + i * H, float(40 * i), T0 + 6 * D) for i in range(6)])
    for i in range(20):  # 20 个任务铺满前 5 个小时，最后一个小时无任务 -> 段在 T0+5H 闭合
        env.simple("review", model="model-a", started=T0 + i * 900, dur=60, out=1000)
    env.scan_state("claude", T0 + 6 * H)

    def _cfg(hold: float) -> Any:
        return SimpleNamespace(
            accounts={"acc1": AccountConfig(account_id="acc1", driver="claude",
                                            quota_overrides={"default": QuotaOverride(inflight_hold_7d_pct=hold)})},
            workers={"w1": WorkerConfig("w1", "acc1", "default", "model-a")},
        )

    rep = env.report(_subs(_sub("acc1")), config=_cfg(10.0))
    r = one(rep, 5, scope=SC, window="7d")
    assert r["clean_sum_n_done"] == 20
    assert r["clean_avg_pct_per_task"] == pytest.approx(10.0)
    assert r["recommendation"] == "keep"  # 实占 10% 与当前预扣 10% 差距 < 2%
    assert r["note"] == MANUAL_CONFIRM_NOTE

    rep2 = env.report(_subs(_sub("acc1")), config=_cfg(1.0))
    r2 = one(rep2, 5, scope=SC, window="7d")
    assert r2["recommendation"] == "raise"


def test_merge_active_segments_is_pure() -> None:
    samples = [{"observed_at": T0 + i * H, "used_7d": float(i), "resets_7d": T0 + 6 * D} for i in range(4)]
    attempts = [{"started_at": T0 + 600, "ended_at": T0 + 2 * H, "status": "completed"}]
    segs = merge_active_segments(samples, attempts, window_kind="7d", mainchat_hours=[],
                                mainchat_scan_covered_until=T0 + 10 * H)
    assert len(segs) == 1
    assert segs[0]["n_done"] == 1 and segs[0]["k_max"] == 1
    assert segs[0]["eligible"] is True

def test_q5_shows_plan_scale_and_only_counts_post_change_samples(env: Env) -> None:
    cfg = SimpleNamespace(
        accounts={"acc1": AccountConfig(account_id="acc1", driver="codex",
                                        quota_overrides={"default": QuotaOverride(inflight_hold_5h_pct=10.0,
                                                                            inflight_hold_7d_pct=1.5)})},
        workers={"w1": WorkerConfig("w1", "acc1", "default", "model-a")},
    )
    env.quota(SC, [(T0 + i * H, float(i), T0 + 6 * D) for i in range(6)])
    for i in range(4):
        env.simple("review", model="model-a", started=T0 + i * H + 600, dur=600, out=1000)

    # Codex $20 -> $200 => 10x capacity => builtin 10% / 1.5% shrinks to 1.0% / 0.15%
    rep = env.report(_subs(_sub("acc1", monthly=200.0)), config=cfg)
    r = one(rep, 5, scope=SC, window="7d")
    assert r["plan_scale"] == pytest.approx(10.0)
    assert r["current_hold_pct"] == pytest.approx(0.15)
    assert r["sum_delta_pct"] == pytest.approx(4.0)
    assert r["sum_n_done"] == 4
    assert r["avg_pct_per_task"] == pytest.approx(1.0)

    # plan change at T0 + 3H: only samples observed at/after the change are calibrated
    rep2 = env.report(_subs(_sub("acc1", monthly=200.0, changes=(T0 + 3 * H,))), config=cfg)
    r2 = one(rep2, 5, scope=SC, window="7d")
    # 旧套餐时期的 3.0% 增量被裁掉，只剩换套餐后 1 个区间的 1.0%
    assert r2["sum_delta_pct"] == pytest.approx(1.0)
    assert r2["sum_n_done"] == 1
    assert r2["avg_pct_per_task"] == pytest.approx(1.0)
    assert "换套餐" in r2["window_note"]
    assert r2["plan_scale"] == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# Q6
# ---------------------------------------------------------------------------


def test_q6_bucket_isolation_and_cost_note(env: Env) -> None:
    other = "agy:h2:gemini"
    env.quota(SC, [(T0 + i * H, float(2 * i), T0 + 7 * D) for i in range(25)])
    env.quota(other, [(T0, 0.0, T0 + 7 * D), (T0 + H, 4.99, T0 + 7 * D)])
    env.main_chat(T0, "claude:default", 1, model="claude-opus-5-5")
    for i in range(24):  # 每个区间都有归属该桶的活动，保证归因干净
        env.simple("explore", account="acc1", scope=SC, started=T0 + i * H + 1800, dur=60, out=1000)
    for i in range(10):
        _round(env, f"p{i}", 1, started=T0 + i * H, outs=(2_000_000, 1_000_000), scopes=(SC, other))
    rep = env.report(_subs(_sub("acc1"), _sub("acc2")))
    r = one(rep, 6, kind="same_task_sub_cost", model_a="model-a", model_b="model-b")
    assert r["scope_a"] == SC and r["scope_b"] == other
    assert r["real_sub_cost_usd_a"] is not None
    assert r["real_sub_cost_usd_b"] is None
    assert "4.99" in r["cost_note_b"] and "暂不折算" in r["cost_note_b"]
    assert r["avg_tokens_b"] == 1_000_000  # 成本不折算，数字照常展示


def test_q6_dirty_attribution_bucket_is_not_priced(env: Env) -> None:
    other = "agy:h2:gemini"
    env.quota(SC, [(T0 + i * H, float(2 * i), T0 + 7 * D) for i in range(25)])
    env.quota(other, [(T0 + i * H, float(2 * i), T0 + 7 * D) for i in range(25)])
    env.main_chat(T0, "claude:default", 1, model="claude-opus-5-5")
    for i in range(24):  # claude 桶每个区间都有活动
        env.simple("explore", account="acc1", scope=SC, started=T0 + i * H + 1800, dur=60, out=1000)
    for i in range(10):  # agy 桶周耗 48% >= 10%，但完全没有活动 -> 归因不干净
        _round(env, f"p{i}", 1, started=T0 + i * H, outs=(2_000_000, 1_000_000), scopes=(SC, other))
    rep = env.report(_subs(_sub("acc1"), _sub("acc2")))
    r = one(rep, 6, kind="same_task_sub_cost", model_a="model-a", model_b="model-b")
    assert r["real_sub_cost_usd_a"] is not None
    assert r["real_sub_cost_usd_b"] is None
    assert "归因不足" in r["cost_note_b"]
    assert "10%" not in r["cost_note_b"]


def test_q6_active_days_are_deduplicated_local_days(env: Env) -> None:
    # 同一 HKT 自然日内的两次 + 次日一次 -> 2 个活跃日（而不是 3 天跨度）
    env.simple("review", account="acc1", started=T0 + 600, dur=60, out=1000)
    env.simple("review", account="acc1", started=T0 + 2 * H, dur=60, out=1000)
    env.simple("review", account="acc1", started=T0 + D, dur=60, out=1000)
    rep = env.report(_subs(_sub("acc1", monthly=100.0)))
    r = one(rep, 6, kind="effective_task_cost", account_id="acc1", role="review")
    assert r["active_days"] == 2
    assert r["n_effective"] == 3
    assert r["prorated_cost_usd"] == pytest.approx(100.0 * 2 / 30.4375)
    assert r["cost_per_effective_task"] == pytest.approx(100.0 * 2 / 30.4375 / 3)


def test_q6_keeps_waste_structure_and_drops_api_roi(env: Env) -> None:
    env.simple("explore", out=1_000_000, origin="benchmark")
    env.simple("review", status="failed", error_code="timeout", out=500_000)
    env.task("i1", "implement")
    env.turn("i1", summary={"changed_files": []})
    env.attempt("i1", out=200_000)
    env.task("i2", "implement")
    env.turn("i2", summary={"changed_files": ["a.py"]}, patch="sha")
    env.attempt("i2", out=200_000)
    rep = env.report(_subs())
    assert rows(rep, 6, kind="roi") == []
    assert metric(rep, 6, "empty_patch_rate")["value"] == pytest.approx(0.5)
    assert metric(rep, 6, "failed_token_share")["value"] == pytest.approx(500_000 / 900_000)


def _plain_tasks(env: Env) -> None:
    env.simple("review", status="failed", error_code="timeout", out=500_000)
    env.task("i1", "implement")
    env.turn("i1", summary={"changed_files": []})
    env.attempt("i1", out=200_000)
    env.task("i2", "implement")
    env.turn("i2", summary={"changed_files": ["a.py"]}, patch="sha")
    env.attempt("i2", out=200_000)


def test_exam_tasks_left_out_like_benchmark_tasks(env: Env, tmp_path: Path) -> None:
    """考试任务（origin 是 plan_exam）和 benchmark 任务用同一个排除集合：Q2 到 Q7 的输出不因为它变。"""
    _plain_tasks(env)
    before = env.report(_subs())

    other = Env(tmp_path / "with_exam")
    try:
        _plain_tasks(other)
        other.simple("explore", out=1_000_000, origin="plan_exam")
        other.simple("review", out=3_000_000, origin="plan_exam")
        other.simple("review", status="failed", error_code="timeout", out=2_000_000, origin="plan_exam")
        after = other.report(_subs())
    finally:
        other.conn.close()

    assert metric(after, 6, "failed_token_share")["value"] == pytest.approx(500_000 / 900_000)
    for q in (2, 3, 4, 5, 6, 7):
        assert sec(after, q)["rows"] == sec(before, q)["rows"], q
        assert [(m["key"], m["value"]) for m in sec(after, q)["metrics"]] == [
            (m["key"], m["value"]) for m in sec(before, q)["metrics"]
        ], q


# ---------------------------------------------------------------------------
# Q7
# ---------------------------------------------------------------------------


def test_q7_null_effort_falls_back_with_note(env: Env) -> None:
    for i in range(12):
        env.simple("review", started=T0 + i * 60, dur=100, out=2000, generation=1, effort=None)
        env.simple("review", started=T0 + 5 * D + i * 60, dur=100, out=1000, generation=2, effort="high")
    rep = env.report(_subs())
    r = one(rep, 7, kind="before_after_tokens", role="review", model_id="model-a")
    assert r["effort_note"] == "早期未记录 effort"
    assert r["n_before"] == 12 and r["n_after"] == 12
    assert r["delta_median_pct"] == pytest.approx(-50.0)
    assert r["verdict"] == "improved"


def test_q7_verdict_needs_ten_on_both_sides(env: Env) -> None:
    for i in range(9):
        env.simple("review", started=T0 + i * 60, dur=100, out=2000, generation=1, effort="high")
        env.simple("review", started=T0 + 5 * D + i * 60, dur=100, out=1000, generation=2, effort="high")
    rep = env.report(_subs())
    r = one(rep, 7, kind="before_after_tokens", role="review", model_id="model-a")
    assert r["n_before"] == 9
    assert r["verdict"] == "insufficient_sample"
    assert r["status"] == "insufficient_sample"
    assert r["delta_median_pct"] == pytest.approx(-50.0)  # 数字照常展示


def test_q7_flat_and_regressed_bands(env: Env) -> None:
    for i in range(12):
        env.simple("review", started=T0 + i * 60, dur=100, out=1000, generation=1, effort="high")
        env.simple("review", started=T0 + 5 * D + i * 60, dur=100, out=1020, generation=2, effort="high")
    rep = env.report(_subs())
    assert one(rep, 7, kind="before_after_tokens")["verdict"] == "flat"


def test_q7_strata_are_kept_separate(env: Env) -> None:
    for i in range(12):
        env.simple("review", started=T0 + i * 60, dur=100, out=2000, generation=1, effort="high")
        env.simple("review", started=T0 + 5 * D + i * 60, dur=100, out=3000, generation=2, effort="high")
    for i in range(12):
        env.simple("implement", started=T0 + i * 60, dur=100, out=500, generation=1, effort="high")
        env.simple("implement", started=T0 + 5 * D + i * 60, dur=100, out=500, generation=2, effort="high")
    rep = env.report(_subs())
    rs = rows(rep, 7, kind="before_after_tokens")
    assert len(rs) == 2
    rev = one(rep, 7, kind="before_after_tokens", role="review")
    imp = one(rep, 7, kind="before_after_tokens", role="implement")
    assert rev["verdict"] == "regressed"
    assert imp["verdict"] == "flat"


def test_q7_adoption_row_is_kept(env: Env) -> None:
    env.task("n1", "implement", caller="c1")
    env.turn("n1", ended=T0 + 100, summary={"session_context": {"next_step_recommendation": "start_new_task"}})
    env.task("n2", "implement", created=T0 + 200, caller="c1")
    env.turn("n2", created=T0 + 200)
    rep = env.report(_subs())
    a = one(rep, 7, kind="adoption")
    assert a["suggested"] == 1 and a["adopted"] == 1


def test_triple_round_with_single_forward_counts_unpaired_without_error(env: Env) -> None:
    """T31 回归固定：多路正反审核单正向（forward1 + adversary）轮次照常计入 triple_rounds 和 triple_unpaired_rounds，不混入反方配对。"""
    env.task("p1", "plan_review", created=T0)
    env.turn(
        "p1",
        1,
        created=T0,
        ended=T0 + 120,
        summary={"plan_review": {"review_scheme": "triple", "status": "converged"}},
    )
    env.conn.execute(
        "INSERT INTO plan_reviews(id, review_task_id, review_turn_id, plan_repo_root, plan_rel_path, "
        "plan_part, submitted_path, submitted_body_sha256, submitted_has_marker, review_mode, scheme, "
        "status, converged, created_at, completed_at) VALUES (1,'p1',1,'/r','wip/p.md',1,'/r/wip/p.md',"
        "'sha',1,'triple','triple','converged',1,?,?)",
        (T0, T0 + 120),
    )
    # 只有 forward1 和 adversary 两路（没有 forward2）。
    lanes_payload = []
    for lane, cid, model in (("forward1", "c_f1", "model-a"), ("adversary", "c_adv", "model-a")):
        env.task(cid, "plan_review", created=T0 + 5, parent="p1")
        env.conn.execute("UPDATE tasks SET review_lane=? WHERE task_id=?", (lane, cid))
        aid = env.attempt(cid, 1, model=model, started=T0 + 5, ended=T0 + 60, out=1500)
        env.turn(cid, 1, created=T0 + 5, ended=T0 + 60, active_attempt=aid)
        env.conn.execute(
            "INSERT INTO plan_lanes(review_id, lane, model_index, model_family, model, reask_count, "
            "status, result_json, created_at, updated_at) VALUES (1,?,1,'claude-opus',?,0,'valid',?,?,?)",
            (lane, model, json.dumps({"child_task_id": cid}), T0 + 5, T0 + 60),
        )
        lanes_payload.append({"lane": lane, "child_task_id": cid, "valid": True})
    env.conn.execute("UPDATE plan_reviews SET lanes_json=? WHERE id=1", (json.dumps(lanes_payload),))
    env.conn.commit()
    rep = env.report(_subs())
    assert metric(rep, 2, "triple_rounds_total")["value"] == 1
    assert metric(rep, 2, "triple_unpaired_rounds")["value"] == 1
    assert metric(rep, 2, "triple_replaced_lanes")["value"] == 0
    assert rows(rep, 2, kind="pair_main") == []
