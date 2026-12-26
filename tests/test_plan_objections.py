"""T32c：审第 1 部分的异议流程——作者提异议 → 每条直接交使用者定（计划 4.10）。

撤掉异议复核模型、`same_place` 复核、`--rerun`、`--author-family` 与驳回禁重提；
每条异议直接写入「待使用者定」，由 `plan-review decide --finding <ID> --decision <author|reviewer>
--quote "<使用者原话>" [--source "<出处>"] [--rule-gap]` 直接登记并重算最新一轮，同时兼容
升级前遗留的「待核对」行。
"""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import sqlite3
from typing import Any

import pytest

import test_plan_settle as base
from test_plan_settle import (
    REL,
    RULES,
    S2_BAD,
    S_BAD,
    S_BAD_CHANGED,
    S_OTHER,
    S_THIRD,
    _book,
    _p1,
    _passed,
    _plan_text,
)

from agent_broker import cli
from agent_broker import plan_lanes as pl
from agent_broker import plan_objection as po
from agent_broker import plan_review as prv
from agent_broker import plan_submission as ps
from agent_broker import plan_text as pt
from agent_broker import plan_triple as ptr
from agent_broker import user_quotes as uq
from agent_broker.db import PLAN_OBJECTION_T13_COLUMNS, BrokerDB

PLAIN = "这一句外行看得懂，不算夹带技术细节。"
REASON = PLAIN + "\n详细理由：这句话没有写任何实现上的东西。"
USER_WORDS = "这一条我看过了，照我说的办。"


class Env(base.Flow):
    """Flow 加上 T32c 异议动作。"""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.tmp_path = tmp_path

    def file(self, *finding_ids: int, reason: str = REASON) -> dict[str, Any]:
        return po.file_objections(self.svc, [(fid, reason) for fid in finding_ids])

    def qenv(self) -> uq.QuoteEnv:
        book = self.book
        problem = ptr.rule_book_problem(self.svc, book)
        return uq.QuoteEnv(
            rule_lookup=(lambda rule_id: book.rules.get(int(rule_id))) if book is not None else None,
            rule_problem=problem,
            rejudge=lambda _db, *, plan_repo_root, plan_rel_path, plan_part, **_kw: ptr.rejudge_latest_round(
                self.svc, plan_repo_root, plan_rel_path, int(plan_part)
            ),
            settings=self.svc.plan_review_settings(),
        )

    def decide(
        self,
        finding_id: int,
        decision: str,
        *,
        quote: str = USER_WORDS,
        source: str | None = None,
        rule_gap: bool = False,
    ) -> uq.QuoteOutcome:
        return uq.decide(
            self.db,
            self.qenv(),
            finding_id=finding_id,
            decision=decision,
            quote=quote,
            source=source,
            rule_gap=rule_gap,
        )

    def obj(self, finding_id: int) -> dict[str, Any]:
        with self.db.readonly() as conn:
            row = conn.execute(
                "SELECT * FROM plan_objections WHERE finding_id=? ORDER BY id DESC LIMIT 1", (finding_id,)
            ).fetchone()
        assert row is not None
        return dict(row)

    def objections(self, finding_id: int) -> list[dict[str, Any]]:
        with self.db.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM plan_objections WHERE finding_id=? ORDER BY id", (finding_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def notices(self, kind: str) -> list[dict[str, Any]]:
        return [r for r in self.db.list_plan_notices(limit=200) if r["kind"] == kind]

    def review_count(self) -> int:
        with self.db.readonly() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM plan_reviews").fetchone()[0])

    def part1_violation(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """第 1 部分第 1 轮：反方判 S_BAD 违反第 57 条。"""
        first = self.submit(adv={57: S_BAD})
        assert first["status"] == "not_converged", first["reason"]
        return first, self.one(first, kind="violation")

    def part2_finding(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """直接往库里摆一条第 2 部分的问题：两路审核自己不会写出这种行。"""
        self.pass_part1()
        review = self.put_review(part=2, scheme="triple", status="not_converged")
        row = {"kind": "violation", "rule_id": 57, "plan_quote": S2_BAD, "must_fix": True, "locator": "x"}
        self.db.insert_plan_findings(int(review["id"]), "adversary", [row])
        return review, self.one(review, kind="violation")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(tmp_path, monkeypatch)


def _settle_author(env: Env, finding_id: int, *, quote: str = USER_WORDS) -> None:
    assert env.file(finding_id)["refused"] == []
    out = env.decide(finding_id, uq.SIDE_AUTHOR, quote=quote)
    assert out.outcome == uq.OUTCOME_DECIDED, out.reason


# ---------------------------------------------------------------------------
# T32c 核心行为：直交使用者定、明确选边无默认值、可选 --rule-gap、兼容旧待核对行、不禁止重提
# ---------------------------------------------------------------------------


def test_object_goes_straight_to_user_without_recheck(env: Env) -> None:
    """提异议直接写入「待使用者定」，不派复核模型，不改这一轮状态和轮次。"""
    first, finding = env.part1_violation()
    before = env.row(first)
    result = env.file(finding["id"])
    assert result["refused"] == []
    assert result["filed"] == [
        {
            "finding_id": finding["id"],
            "objection_id": env.obj(finding["id"])["id"],
            "plan_part": 1,
            "status": prv.OBJECTION_STATUS_TO_USER,
        }
    ]
    row = env.obj(finding["id"])
    assert row["status"] == prv.OBJECTION_STATUS_TO_USER
    assert row["review_model"] is None
    assert row["review_verdict"] is None
    assert row["recheck_state"] is None
    assert env.finding(finding["id"])["status"] == ps.FINDING_STATUS_TO_USER
    # 不改本轮状态和轮次。
    after = env.row(first)
    for key in ("status", "round_no", "counts_round", "converged", "reason"):
        assert after[key] == before[key]
    assert env.review_count() == 1
    item = env.verdict(first, finding["id"])
    assert item.row == pl.ROW_OBJ_PENDING_USER and item.blocks
    # 询问通知里不含复核结论、不含「直接打字」旧提示。
    asks = env.notices(po.NOTICE_ASK)
    assert len(asks) == 1
    body = asks[0]["body"]
    assert f"F{finding['id']}" in body
    assert "作者对" in body and "审核对" in body
    assert "复核结论" not in body and "直接打字" not in body and "哪一轮送审起管" not in body
    # 同一个问题 ID 已经有一条异议在等：再次对同一个 ID 提异议拒收；下一轮新报的问题是新 ID，照收。
    dup_same = env.file(finding["id"])
    assert dup_same["filed"] == [] and "已经有一条异议在等" in dup_same["refused"][0]["reason"]
    second = env.submit(adv={57: S_BAD})
    second_finding = env.one(second, kind="violation")
    other_id = env.file(second_finding["id"])
    assert len(other_id["filed"]) == 1 and other_id["refused"] == []
    assert other_id["filed"][0]["finding_id"] == int(second_finding["id"])


def test_decide_requires_explicit_author_or_reviewer(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """plan-review decide 必须明确给 --decision author|reviewer，无默认值；缺省或非法值退码 2。"""
    from agent_broker.config import PLAN_REVIEW_SETTINGS_ENV

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    monkeypatch.setenv(PLAN_REVIEW_SETTINGS_ENV, str(env.tmp_path / "plan_review.yaml"))
    monkeypatch.setattr(uq, "build_env", lambda db, **_kw: env.qenv())

    _first, finding = env.part1_violation()
    env.file(finding["id"])

    def _run(*argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["plan-review", *argv, "--state-dir", str(env.svc.state_dir)])
        return rc, out.getvalue(), err.getvalue()

    # 1. 缺 --decision：退出码 2（无默认值）。
    rc, _o, _e = _run("decide", "--finding", str(finding["id"]), "--quote", USER_WORDS)
    assert rc == 2
    assert env.obj(finding["id"])["status"] == prv.OBJECTION_STATUS_TO_USER

    # 2. 非法 --decision 值（例如旧的 rule_gap）：argparse 退出码 2。
    with pytest.raises(SystemExit) as exc_info:
        _run("decide", "--finding", str(finding["id"]), "--decision", "rule_gap", "--quote", USER_WORDS)
    assert exc_info.value.code == 2

    # 3. 缺 --quote：退出码 2。
    rc_q, _o, _e = _run("decide", "--finding", str(finding["id"]), "--decision", "author")
    assert rc_q == 2

    # 4. 直接调 uq.decide 缺 decision 或传无效值：拒收，不改库。
    assert env.decide(finding["id"], "").outcome == uq.OUTCOME_REFUSED
    assert env.decide(finding["id"], "rule_gap").outcome == uq.OUTCOME_REFUSED
    assert env.obj(finding["id"])["status"] == prv.OBJECTION_STATUS_TO_USER

    # 5. AI 转述：退码 1，不改库。
    rc_ai, out_ai, _e = _run(
        "decide", "--finding", str(finding["id"]), "--decision", "author", "--quote", "使用者已同意", "--json"
    )
    assert rc_ai == 1 and json.loads(out_ai)["outcome"] == uq.OUTCOME_REFUSED
    assert env.obj(finding["id"])["status"] == prv.OBJECTION_STATUS_TO_USER


def test_decide_author_and_reviewer_with_optional_rule_gap_flag(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """author / reviewer 配合可选 --rule-gap：标记不改变选边，只记标记并提醒另走规则库流程。"""
    from agent_broker.config import PLAN_REVIEW_SETTINGS_ENV

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    monkeypatch.setenv(PLAN_REVIEW_SETTINGS_ENV, str(env.tmp_path / "plan_review.yaml"))
    monkeypatch.setattr(uq, "build_env", lambda db, **_kw: env.qenv())

    first = env.submit(
        adv={57: S_BAD, 68: S_OTHER},
        f1={"findings": [_p1(S_THIRD)]},
    )
    f57 = env.one(first, rule_id=57)
    f68 = env.one(first, rule_id=68)
    fp1 = env.one(first, kind="P1")
    assert env.file(f57["id"], f68["id"], fp1["id"])["refused"] == []

    def _run(*argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["plan-review", *argv, "--state-dir", str(env.svc.state_dir)])
        return rc, out.getvalue(), err.getvalue()

    # 1. reviewer + --rule-gap：按审核对算（回到 open 仍挡），同时记规则缺口标记并提醒另走规则库流程。
    rc1, out1, err1 = _run(
        "decide",
        "--finding",
        str(f57["id"]),
        "--decision",
        "reviewer",
        "--rule-gap",
        "--quote",
        "这条按审核对改掉，另外规则 57 没写清，回头补规则。",
        "--source",
        "Claude 主对话",
        "--json",
    )
    assert rc1 == 0, (out1, err1)
    p1 = json.loads(out1)
    assert p1["outcome"] == uq.OUTCOME_DECIDED and p1["side"] == "reviewer" and p1["rule_gap"] is True
    assert "规则库的补充或修改另走规则库流程" in p1["reason"]
    obj57 = env.obj(f57["id"])
    assert obj57["status"] == prv.OBJECTION_STATUS_SETTLED
    assert obj57["user_decision"] == pl.USER_DECISION_RULE_GAP
    assert obj57["counted_side"] == pl.COUNTED_SIDE_REVIEWER
    assert obj57["rule_gap_flag"] == 1
    assert env.finding(f57["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert env.verdict(first, f57["id"]).row == pl.ROW_GAP_REVIEWER
    assert env.verdict(first, f57["id"]).blocks is True

    # 2. author + --rule-gap：按作者对算（标成 settled 不挡），记规则缺口标记并提醒。
    rc2, out2, err2 = _run(
        "decide",
        "--finding",
        str(f68["id"]),
        "--decision",
        "author",
        "--rule-gap",
        "--quote",
        "这条不用改，规则 68 没管到这种场景。",
        "--json",
    )
    assert rc2 == 0, (out2, err2)
    p2 = json.loads(out2)
    assert p2["outcome"] == uq.OUTCOME_DECIDED and p2["side"] == "author" and p2["rule_gap"] is True
    assert "规则库的补充或修改另走规则库流程" in p2["reason"]
    obj68 = env.obj(f68["id"])
    assert obj68["user_decision"] == pl.USER_DECISION_RULE_GAP
    assert obj68["counted_side"] == pl.COUNTED_SIDE_AUTHOR
    assert obj68["rule_gap_flag"] == 1
    assert env.finding(f68["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert env.verdict(first, f68["id"]).row == pl.ROW_GAP_AUTHOR
    assert env.verdict(first, f68["id"]).blocks is False

    # 3. 纯 author（不带 --rule-gap）：记为「作者对」，rule_gap_flag=0，不写规则库提醒。
    rc3, out3, err3 = _run(
        "decide",
        "--finding",
        str(fp1["id"]),
        "--decision",
        "author",
        "--quote",
        "这个 P1 我判作者对。",
        "--json",
    )
    assert rc3 == 0, (out3, err3)
    p3 = json.loads(out3)
    assert p3["outcome"] == uq.OUTCOME_DECIDED and p3["side"] == "author" and p3["rule_gap"] is False
    assert "另走规则库流程" not in p3["reason"]
    objp = env.obj(fp1["id"])
    assert objp["user_decision"] == pl.USER_DECISION_AUTHOR
    assert objp["counted_side"] is None
    assert objp["rule_gap_flag"] == 0
    assert env.finding(fp1["id"])["status"] == ps.FINDING_STATUS_SETTLED
    # user_quotes.check_result 统一记为「程序查过」（不再硬编码「核对通过」）。
    with env.db.readonly() as conn:
        results = {
            row["check_result"]
            for row in conn.execute("SELECT check_result FROM user_quotes WHERE purpose='decide'").fetchall()
        }
    assert results == {uq.CHECK_PROGRAM_ONLY}


def test_decide_accepts_legacy_pending_recheck_objection(env: Env) -> None:
    """P8 新旧共存兼容：升级前遗留停在「待核对」状态的旧异议，status 照常展示且 decide 能直接定案。"""
    first, finding = env.part1_violation()
    # 模拟升级前旧进程复核失败留下的「待核对」记录。
    oid = env.object(finding["id"], status=prv.OBJECTION_STATUS_PENDING)
    pending = po.pending_objections(env.db, str(env.repo.resolve()), REL)
    assert [row["finding_id"] for row in pending] == [finding["id"]]
    formatted = po.format_pending(pending)
    assert f"F{finding['id']}" in formatted
    assert "等使用者定（可用 plan-review decide 登记）" in formatted
    assert "--rerun" not in formatted and "复核结论" not in formatted

    with env.db.readonly() as conn:
        overview = uq.status_overview(conn, plan=REL, now=0.0)
    assert any("等使用者定（可用 plan-review decide 登记）" in line for line in overview["lines"])

    # 直接用 decide 定为作者对 → 结案并重算最新一轮为通过。
    out = env.decide(finding["id"], uq.SIDE_AUTHOR, quote="旧异议我也判作者对")
    assert out.outcome == uq.OUTCOME_DECIDED, out.reason
    assert out.rejudge and out.rejudge["called"] is True and out.rejudge["result"]["passed"] is True
    assert env.objection(oid)["status"] == prv.OBJECTION_STATUS_SETTLED
    assert env.objection(oid)["user_decision"] == pl.USER_DECISION_AUTHOR
    assert _passed(env.row(first))


def test_reviewer_decision_does_not_forbid_reobjecting(env: Env) -> None:
    """撤掉驳回禁重提：判「审核对」后回到 open（按 BLOCK_CODE_MUST_FIX 挡通过），仍允许再提异议。"""
    first, finding = env.part1_violation()
    assert env.file(finding["id"])["refused"] == []
    out = env.decide(finding["id"], uq.SIDE_REVIEWER, quote="先判审核对，你改掉。")
    assert out.outcome == uq.OUTCOME_DECIDED
    assert env.finding(finding["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert pl.BLOCK_REASON_MUST_FIX in str(env.row(first)["reason"] or "")
    assert env.verdict(first, finding["id"]).rejected is False

    # 没改之前照样挡通过。
    second = env.submit()
    assert second["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in second["reason"]

    # 作者想再提异议：不再被「驳回过」拦截。
    again = env.file(finding["id"], reason="补充说明为什么这一句不算技术细节。\n正文细节。")
    assert again["refused"] == [] and len(again["filed"]) == 1
    assert len(env.objections(finding["id"])) == 2
    assert env.obj(finding["id"])["status"] == prv.OBJECTION_STATUS_TO_USER

    # 最终改掉引用的那一句再送审即通过。
    env.decide(finding["id"], uq.SIDE_REVIEWER, quote="还是改掉吧。")
    env.write(_plan_text(purpose=(S_BAD_CHANGED, S_THIRD)))
    assert _passed(env.submit())


# ---------------------------------------------------------------------------
# 询问文案与合并拆批
# ---------------------------------------------------------------------------


def test_part1_objection_asks_plain_words(env: Env) -> None:
    first = env.submit(f1={"findings": [_p1(S_THIRD, what="这一步调用 run_turn() 的顺序会出错")]})
    finding = env.one(first, kind="P1")
    # 作者理由第一行含文件名、路径、参数等词照常收下、不拒收，也不删词。
    reason_line = "应该先改 `plan_lanes.py` 和 doc/05_design_principles.md，参数 --worker 不用动。"
    filed = env.file(finding["id"], reason=f"{reason_line}\n别的理由。")
    assert filed["refused"] == [] and len(filed["filed"]) == 1
    body = env.notices(po.NOTICE_ASK)[0]["body"]
    assert f"作者：{reason_line}" in body
    reviewer_line = next(line for line in body.splitlines() if "审核方：" in line)
    assert "run_turn()" in reviewer_line and "顺序会出错" in reviewer_line
    assert "（略）" not in reviewer_line
    assert "作者的理由" in body and "原判" in body
    assert "复核结论" not in body and "直接打字" not in body


def test_multiple_objections_merged(env: Env) -> None:
    first = env.submit(adv={57: [S_BAD, S_THIRD]})
    rows = env.findings(first, kind="violation")
    assert len(rows) == 2
    result = env.file(rows[0]["id"], rows[1]["id"])
    asks = env.notices(po.NOTICE_ASK)
    assert len(asks) == 1
    assert f"F{rows[0]['id']}" in asks[0]["body"] and f"F{rows[1]['id']}" in asks[0]["body"]
    assert len(result["filed"]) == 2
    assert env.obj(rows[0]["id"])["notice_id"] == env.obj(rows[1]["id"])["notice_id"] == asks[0]["id"]


# ---------------------------------------------------------------------------
# 轮次、重算与第 2 部分拒收
# ---------------------------------------------------------------------------


def test_other_findings_still_editable_while_waiting(env: Env) -> None:
    first = env.submit(f1={"findings": [_p1(S_THIRD)]}, adv={57: S_BAD})
    v = env.one(first, kind="violation")
    env.file(v["id"])
    env.write(_plan_text(purpose=(S_BAD, "第三句话已经照意见改过了一遍。")))
    second = env.submit()
    assert sorted(env.ran) == ["adversary", "forward1", "forward2"]
    assert int(second["round_no"]) == int(first["round_no"]) + 1
    assert second["status"] == "not_converged"
    assert second["reason"].count("还有") == 1 and pl.BLOCK_REASON_OBJECTION in second["reason"]


def test_upheld_objection_rejudges_round_without_rerun(env: Env) -> None:
    first, finding = env.part1_violation()
    env.file(finding["id"])
    ran_before = list(env.ran)
    out = env.decide(finding["id"], uq.SIDE_AUTHOR)
    assert out.outcome == uq.OUTCOME_DECIDED
    assert out.rejudge and out.rejudge["result"]["rejudged"] is True and out.rejudge["result"]["passed"] is True
    row = env.row(first)
    assert _passed(row) and env.review_count() == 1 and env.ran == ran_before
    assert int(row["round_no"]) == int(first["round_no"])


def test_upheld_objection_with_changed_file_does_not_rejudge_and_next_round_is_new(env: Env) -> None:
    first, finding = env.part1_violation()
    env.file(finding["id"])
    env.write(_plan_text(purpose=(S_BAD, S_THIRD, "后来又补了一句别的内容进来。")))
    out = env.decide(finding["id"], uq.SIDE_AUTHOR)
    assert out.outcome == uq.OUTCOME_DECIDED
    assert out.rejudge and out.rejudge["called"] is False
    assert env.finding(finding["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert env.row(first)["status"] == "not_converged"
    # 下一轮再报是新的一条，不自动沿用；照常计入、照常挡，带原话对新 ID 登记后通过。
    second = env.submit(adv={57: S_BAD})
    assert second["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in second["reason"]
    newer = env.one(second, kind="violation")
    assert env.finding(newer["id"])["status"] == ps.FINDING_STATUS_OPEN
    w = uq.waive(env.db, env.qenv(), finding_id=int(newer["id"]), quote="这一条不用改，放行。")
    assert w.released is True and env.row(second)["status"] == "converged"


def test_upheld_objection_with_later_round_rejudges_latest_only(env: Env) -> None:
    first, finding = env.part1_violation()
    env.file(finding["id"])
    second = env.submit()
    out = env.decide(finding["id"], uq.SIDE_AUTHOR)
    assert env.row(first)["status"] == "not_converged"
    assert out.rejudge and out.rejudge["review_id"] == int(second["id"])


def test_part2_finding_refused_for_objection(env: Env) -> None:
    _review, finding = env.part2_finding()
    out = env.file(finding["id"])
    assert out["filed"] == [] and out["notice"] is None
    assert out["refused"] == [{"finding_id": finding["id"], "reason": "第 2 部分走两路，没有异议这一步"}]
    assert env.objections(finding["id"]) == []
    assert env.finding(finding["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert env.notices(po.NOTICE_ASK) == []


def test_decide_refuses_part2(env: Env) -> None:
    _review, finding = env.part2_finding()
    env.object(finding["id"], status=prv.OBJECTION_STATUS_TO_USER)
    out = env.decide(finding["id"], uq.SIDE_AUTHOR)
    assert out.outcome == uq.OUTCOME_REFUSED and out.reason == "第 2 部分走两路，没有异议这一步"
    assert env.obj(finding["id"])["status"] == prv.OBJECTION_STATUS_TO_USER


# ---------------------------------------------------------------------------
# 已定以后不连带、不沿用：下一轮再报一律按新的一条计入并照常挡
# ---------------------------------------------------------------------------


def test_upheld_objection_next_round_requote_is_new_finding(env: Env) -> None:
    _first, finding = env.part1_violation()
    _settle_author(env, finding["id"])
    second = env.submit(adv={57: S_BAD})
    assert second["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in second["reason"]
    newer = env.one(second, kind="violation")
    assert newer["status"] == ps.FINDING_STATUS_OPEN
    assert env.verdict(second, newer["id"]).row == pl.ROW_NEW_REPORT
    # 原来那一条本身仍是已定。
    assert env.finding(finding["id"])["status"] == ps.FINDING_STATUS_SETTLED


def test_unrelated_edit_keeps_original_finding_settled_but_next_round_is_new(env: Env) -> None:
    _first, finding = env.part1_violation()
    _settle_author(env, finding["id"])
    env.write(_plan_text(purpose=(S_BAD, "第三句话换成了另外一种完全不同的说法。")))
    second = env.submit(adv={57: S_BAD})
    # 原来那一条本身仍适用，不标成失效；但下一轮新报的是新的一条，照常挡。
    assert env.verdict(second, finding["id"]).row == pl.ROW_USER_AUTHOR
    assert second["status"] == "not_converged"
    assert env.verdict(second, env.one(second, kind="violation")["id"]).row == pl.ROW_NEW_REPORT


def test_same_rule_other_place_and_other_sentence_count_as_new(env: Env) -> None:
    _first, finding = env.part1_violation()
    _settle_author(env, finding["id"])
    # 同一号规则、另一小节：当新问题。
    second = env.submit(adv={57: S_OTHER})
    assert second["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in second["reason"]
    assert env.one(second, kind="violation")["status"] == ps.FINDING_STATUS_OPEN
    # 同段另一句：也当新问题。
    third = env.submit(adv={57: S_THIRD})
    assert third["status"] == "not_converged"
    assert env.verdict(third, env.one(third, kind="violation")["id"]).row == pl.ROW_NEW_REPORT


def test_same_place_substring_and_two_sections(env: Env) -> None:
    first = env.submit(adv={57: S_BAD[:12]})
    finding = env.one(first, kind="violation")
    _settle_author(env, finding["id"])
    # 下一轮就算引文包含原句，也是新的一条，不沿用。
    second = env.submit(adv={57: S_BAD})
    assert second["status"] == "not_converged"
    assert env.verdict(second, env.one(second, kind="violation")["id"]).row == pl.ROW_NEW_REPORT

    # 同一句在两个小节各记一行，都是未处理。
    env.write(_plan_text(direction=(S_OTHER, S_BAD)))
    third = env.submit(adv={57: S_BAD})
    rows = env.findings(third, kind="violation")
    assert len(rows) == 2
    assert all(env.finding(r["id"])["status"] == ps.FINDING_STATUS_OPEN for r in rows)
    assert third["status"] == "not_converged"


def test_settled_p1_not_auto_reused_in_next_round(env: Env) -> None:
    """无编号 P1：下一轮再报（就算同一句、同一小节）一律按新的一条计入并照常挡，不自动沿用、不写沿用通知。"""
    first = env.submit(f1={"findings": [_p1(S_THIRD)]})
    finding = env.one(first, kind="P1")
    _settle_author(env, finding["id"])

    # 同一句同一小节，换个说法或原样再报：不再自动沿用，照常挡，也不写 decision_reused 通知。
    second = env.submit(f1={"findings": [_p1(S_THIRD, what="换了一个说法讲同一个问题")]})
    assert second["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in second["reason"]
    assert env.one(second, kind="P1")["status"] == ps.FINDING_STATUS_OPEN
    assert env.notices(po.NOTICE_REUSED) == []

    # 换引另一句：照样按新问题计入。
    third = env.submit(f1={"findings": [_p1(S_OTHER, what="换了一个说法讲同一个问题")]})
    assert third["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in third["reason"]
    assert env.one(third, kind="P1")["status"] == ps.FINDING_STATUS_OPEN


# ---------------------------------------------------------------------------
# 结论绑定、字数放行上限与实现问题异议
# ---------------------------------------------------------------------------


def _change_rule_57(env: Env) -> None:
    env.book = _book({**RULES, 57: "计划里的每一句话都要让外行看得懂，标题不在此列。"}, commit="c2")


def test_rule_text_change_and_meaning_binding(env: Env) -> None:
    _first, finding = env.part1_violation()
    _settle_author(env, finding["id"])
    got = env.finding(finding["id"])
    assert got["binding"] == pl.BINDING_TEXT
    assert got["rule_body_hash"] == hashlib.sha256(RULES[57].encode("utf-8")).hexdigest()
    _change_rule_57(env)
    second = env.submit(adv={57: S_BAD})
    assert second["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in second["reason"]
    assert env.verdict(second, finding["id"]).row == pl.ROW_RULE_TEXT_CHANGED
    newer = env.one(second, kind="violation")
    assert env.file(newer["id"])["refused"] == []
    out = env.decide(newer["id"], uq.SIDE_AUTHOR, quote="我认的是规则的意思，这一条判作者对。")
    assert out.outcome == uq.OUTCOME_DECIDED and out.rejudge["result"]["passed"] is True
    # 只改 newer 这一条的 binding，不连带改旧的 finding。
    assert env.finding(newer["id"])["binding"] == pl.BINDING_MEANING
    assert env.finding(finding["id"])["binding"] == pl.BINDING_TEXT
    # 认的是规则的意思：正文再改，newer 这一条本身仍然有效（不标成 ROW_RULE_TEXT_CHANGED）。
    env.book = _book({**RULES, 57: "计划里每句话都要让非技术人员看懂。"}, commit="c3")
    assert ptr.judge_review(env.svc, int(second["id"])).passed is True
    assert env.verdict(second, newer["id"]).row == pl.ROW_USER_AUTHOR


def test_meaning_binding_marked_for_reconfirmation_by_record_user_decision_rewrite(env: Env) -> None:
    """record_user_decision 收到 RULE_CHANGE_REWRITE 时仍把同规则认意思的已定行标成 needs_reconfirm。"""
    first = env.submit(adv={57: [S_BAD, S_OTHER]})
    one, two = env.findings(first, kind="violation")
    _settle_author(env, one["id"], quote="我认的是规则的意思，这一条判作者对。")
    assert env.file(two["id"])["refused"] == []
    oid = int(env.obj(two["id"])["id"])
    po.record_user_decision(
        env.db,
        objection_id=oid,
        finding_id=int(two["id"]),
        user_decision=pl.USER_DECISION_RULE_GAP,
        counted_side=pl.COUNTED_SIDE_REVIEWER,
        rule_change=po.RULE_CHANGE_REWRITE,
        require_to_user=True,
    )
    assert env.finding(one["id"])["needs_reconfirm"] == 1
    assert env.verdict(first, one["id"]).row == pl.ROW_MEANING_VOIDED


def test_word_count_waiver_not_exceeded(env: Env) -> None:
    filler = "这是一句专门用来凑够字数的普通句子。"
    long_purpose = tuple([S_THIRD] + [filler] * 200)
    env.write(_plan_text(purpose=long_purpose))
    first = env.submit()
    assert first["status"] == "precheck_rejected", first["reason"]
    finding = env.one(first, source="program")
    assert finding["locator"].startswith("字数超限")
    _settle_author(env, finding["id"])
    decided = json.loads(env.finding(finding["id"])["detail_json"])["decided_char_count"]
    assert decided > 3000
    assert _passed(env.submit())
    env.write(_plan_text(purpose=long_purpose + (filler,)))
    assert env.submit()["status"] == "precheck_rejected"


def test_impl_question_dispute_goes_to_user_and_author_side_drops_it(env: Env) -> None:
    first = env.submit(
        f1={"findings": [{"level": "实现问题", "plan_quotes": [S_THIRD], "what": "验收用的数据从哪里来还没定"}]}
    )
    question = env.one(first, kind=pl.KIND_IMPL_QUESTION)
    root = str(env.repo.resolve())
    assert len(ptr.impl_questions_for_plan(env.db, root, REL)) == 1
    assert env.file(question["id"])["refused"] == []
    assert env.obj(question["id"])["status"] == prv.OBJECTION_STATUS_TO_USER
    assert _passed(env.row(first))
    assert env.decide(question["id"], uq.SIDE_AUTHOR).outcome == uq.OUTCOME_DECIDED
    assert ptr.impl_questions_for_plan(env.db, root, REL) == []


# ---------------------------------------------------------------------------
# CLI、库表兼容、拆批、规则库异常与作废规则
# ---------------------------------------------------------------------------


def test_cli_object_and_decide_end_to_end(
    env: Env, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    first, finding = env.part1_violation()
    reason_file = tmp_path / "reason.md"
    reason_file.write_text(REASON, encoding="utf-8")
    ns = argparse.Namespace(
        action="object", finding=[str(finding["id"])], reason_file=[str(reason_file)], as_json=False
    )
    assert cli._plan_review_object(ns, env.svc) == 0
    out = capsys.readouterr().out
    assert f"F{finding['id']}" in out and "待使用者定" in out and "复核" not in out
    lines = po.format_pending(po.pending_objections(env.db))
    assert f"F{finding['id']}" in lines and "plan-review decide" in lines

    monkeypatch.setattr(uq, "build_env", lambda db, **_kw: env.qenv())
    ns_decide = argparse.Namespace(
        action="decide",
        finding=[str(finding["id"])],
        decision="author",
        rule_gap=False,
        quote=USER_WORDS,
        source="提问框回答",
        state_dir=str(env.svc.state_dir),
        as_json=False,
    )
    assert cli._cmd_plan_review_write(ns_decide) == 0
    dec_out = capsys.readouterr().out
    assert "定了" in dec_out and "作者对" in dec_out
    assert _passed(env.row(first))
    assert set(cli._PLAN_REVIEW_WRITE_ACTIONS) == {"object"} and not hasattr(cli, "_plan_review_report")
    assert not hasattr(cli, "_plan_review_decide")


def test_new_and_old_database_objection_columns_unchanged(tmp_path: Path) -> None:
    db = BrokerDB(tmp_path / "fresh" / "state.db")
    with db.readonly() as ro:
        cols = {row["name"] for row in ro.execute("PRAGMA table_info(plan_objections)").fetchall()}
    assert {name for name, _type in PLAN_OBJECTION_T13_COLUMNS} <= cols
    assert "rule_effective_round" not in cols and "binding" not in cols and "decision_side" not in cols

    path = tmp_path / "old" / "state.db"
    path.parent.mkdir()
    BrokerDB(path)
    conn = sqlite3.connect(path)
    try:
        for name, _type in PLAN_OBJECTION_T13_COLUMNS:
            conn.execute(f"ALTER TABLE plan_objections DROP COLUMN {name}")
        conn.execute(
            "INSERT INTO plan_objections(finding_id, status, author_reason, created_at) VALUES (1, '待核对', '旧的', 1.0)"
        )
        conn.commit()
    finally:
        conn.close()
    db2 = BrokerDB(path)
    with db2.readonly() as ro:
        row = ro.execute("SELECT * FROM plan_objections").fetchone()
    assert row["author_reason"] == "旧的" and row["rule_gap_flag"] == 0 and row["plan_part"] is None


def test_rule_gap_constant_matches_plan_4_3() -> None:
    assert pl.USER_DECISION_RULE_GAP == "规则没管到或没写清"
    assert uq.DECISION_RULE_GAP == "规则没管到或没写清"
    assert "规则没管到或没写清" in pl.TABLE_ROWS_ZH[pl.ROW_GAP_AUTHOR]
    assert "规则没管到或没写清" in pl.TABLE_ROWS_ZH[pl.ROW_GAP_REVIEWER]


def test_objection_refused_outside_triple_scheme(env: Env) -> None:
    first, finding = env.part1_violation()
    with env.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET scheme='legacy' WHERE id=?", (int(first["id"]),))
    assert env.file(finding["id"])["filed"] == [] and env.objections(finding["id"]) == []
    missing = env.file(999_999)
    assert missing["filed"] == [] and "没有这条问题" in missing["refused"][0]["reason"]


LONG_REASON = PLAIN + "\n" + "这里把为什么不同意写得很细。" * 110


def test_merged_objection_ask_splits_into_multiple_notices_within_cap(env: Env) -> None:
    from agent_broker import principle_hook as hook

    first = env.submit(adv={57: [S_BAD, S_OTHER, S_THIRD], 68: S_BAD}, f1={"findings": [_p1(S_THIRD)]})
    ids = [int(f["id"]) for f in env.findings(first)]
    assert len(ids) == 5
    result = env.file(*ids, reason=LONG_REASON)
    assert not result["refused"]
    asks = sorted(env.notices(po.NOTICE_ASK), key=lambda r: int(r["id"]))
    total = len(asks)
    assert total > 1
    seen: list[int] = []
    for index, ask in enumerate(asks, 1):
        body = str(ask["body"])
        assert len(body) <= po.ASK_MAX_CHARS and len(body) + 60 <= hook._NOTICE_MAX_CHARS
        assert po.ASK_HEAD in body and f"第 {index}/{total} 批" in body
        mine = [fid for fid in ids if f"【问题 F{fid}】" in body]
        assert mine
        seen += mine
        for fid in mine:
            row = env.obj(fid)
            assert row["notice_id"] == ask["id"] and row["status"] == prv.OBJECTION_STATUS_TO_USER
    assert sorted(seen) == ids
    assert len({env.obj(fid)["asked_at"] for fid in ids}) == 1


def test_split_ask_same_asked_at_not_marked_needs_reconfirm(env: Env) -> None:
    first = env.submit(adv={57: [S_BAD, S_OTHER, S_THIRD]})
    ids = [int(f["id"]) for f in env.findings(first)]
    env.file(*ids, reason=LONG_REASON)
    a, b = ids[0], ids[-1]
    assert env.obj(a)["notice_id"] != env.obj(b)["notice_id"]

    other = env.put_review(part=1, scheme="triple", status="not_converged")
    env.db.insert_plan_findings(
        int(other["id"]), "adversary", [{"kind": "violation", "rule_id": 57, "must_fix": True, "locator": "x"}]
    )
    far = int(env.one(other)["id"])
    env.object(
        far,
        status=prv.OBJECTION_STATUS_SETTLED,
        user_decision=pl.USER_DECISION_AUTHOR,
        finding_status=ps.FINDING_STATUS_SETTLED,
    )
    with env.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET plan_rel_path='wip/other.md' WHERE id=?", (int(other["id"]),))
        conn.execute("UPDATE plan_findings SET binding=? WHERE id=?", (pl.BINDING_MEANING, far))
        conn.execute("UPDATE plan_objections SET asked_at=? WHERE finding_id=?", (env.obj(a)["asked_at"], far))

    assert env.decide(a, uq.SIDE_AUTHOR, quote="我认的是规则的意思，判作者对。").outcome == uq.OUTCOME_DECIDED
    po.record_user_decision(
        env.db,
        objection_id=int(env.obj(b)["id"]),
        finding_id=b,
        user_decision=pl.USER_DECISION_RULE_GAP,
        counted_side=pl.COUNTED_SIDE_AUTHOR,
        rule_change=po.RULE_CHANGE_REWRITE,
        require_to_user=True,
    )
    assert int(env.finding(a)["needs_reconfirm"] or 0) == 0
    assert int(env.finding(far)["needs_reconfirm"] or 0) == 1


def test_violation_objection_and_decide_refused_when_rule_book_unreadable(env: Env) -> None:
    good = env.book
    partial = replace(good, problems=("rules/02_more.md：读不出来",))
    first = env.submit(adv={57: S_BAD}, f1={"findings": [_p1(S_THIRD)]})
    numbered = int(env.one(first, kind="violation")["id"])
    plain = int(env.one(first, kind="P1")["id"])

    for book, why in ((None, "规则库读不"), (partial, "02_more.md")):
        env.book = book
        got = env.file(numbered)
        assert got["filed"] == [] and got["notice"] is None
        assert [r["finding_id"] for r in got["refused"]] == [numbered] and why in got["refused"][0]["reason"]
    assert env.objections(numbered) == [] and env.finding(numbered)["status"] == ps.FINDING_STATUS_OPEN
    env.book = None
    assert [r["finding_id"] for r in env.file(plain)["filed"]] == [plain]

    # 正常提异议后，规则库读不到时 decide 不登记。
    env.book = good
    assert env.file(numbered)["refused"] == []
    for book, why in ((None, "规则库读不"), (partial, "02_more.md")):
        env.book = book
        out = env.decide(numbered, uq.SIDE_AUTHOR)
        assert out.outcome == uq.OUTCOME_REFUSED and why in out.reason
    assert env.obj(numbered)["status"] == prv.OBJECTION_STATUS_TO_USER
    env.book = good
    assert env.decide(numbered, uq.SIDE_AUTHOR).outcome == uq.OUTCOME_DECIDED


def test_voided_rule_allows_decide_and_waive_without_blocking_next_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import test_user_quotes as tuq

    void = "第 57 条已作废"
    again = "本轮不会因此转成通过，请再送审一轮"

    def scene(name: str) -> tuple[Env, dict[str, Any], int]:
        (tmp_path / name).mkdir()
        env = Env(tmp_path / name, monkeypatch)
        first, finding = env.part1_violation()
        return env, first, int(finding["id"])

    def void_rule(env: Env) -> None:
        env.book = _book({rid: body for rid, body in RULES.items() if rid != 57}, commit="c2")

    def settled(env: Env, first: dict[str, Any], fid: int, words: str) -> None:
        assert void in words and again in words, words
        assert void in str(env.finding(fid)["detail_json"])
        assert env.row(first)["status"] == "not_converged"
        assert _passed(env.submit()), "下一轮还被作废的那一条挡着"

    # 规则作废 → 提异议（询问里写明已作废）→ decide 作者对。
    env, first, fid = scene("decide_author")
    void_rule(env)
    got = env.file(fid)
    assert got["refused"] == [] and void in got["notice"]
    done = env.decide(fid, uq.SIDE_AUTHOR, quote="这一条我判作者对")
    assert done.outcome == uq.OUTCOME_DECIDED, done.reason
    settled(env, first, fid, done.reason)

    # 规则作废 → decide 审核对：写明已作废，不说「再送审一轮」就能过。
    env, first, fid = scene("decide_reviewer")
    env.file(fid)
    void_rule(env)
    done_rev = env.decide(fid, uq.SIDE_REVIEWER, quote="这一条我判审核对")
    assert done_rev.outcome == uq.OUTCOME_DECIDED and void in done_rev.reason and again not in done_rev.reason

    # 原话放行。
    env, first, fid = scene("waive")
    void_rule(env)
    done_w = uq.waive(env.db, env.qenv(), finding_id=fid, quote=tuq.QUOTE)
    assert done_w.released is True, done_w.reason
    settled(env, first, fid, done_w.reason)


def test_non_must_fix_p2_and_violation_objections_go_to_user_without_blocking(env: Env) -> None:
    """不必改的意见（P2、标了不必改的违反）也照常收异议交使用者定；挡不挡通过仍照轻重表不变。"""
    p2_item = {
        "level": "P2",
        "plan_quotes": [S_THIRD],
        "what": "这一句措辞略微冗长",
        "trigger": "",
        "effect": "阅读略慢",
    }
    first = env.submit(adv={60: S_BAD}, f1={"findings": [p2_item]})
    # 不必改的意见不挡通过：本轮照常通过。
    assert env.row(first)["status"] == "converged"
    f_viol = env.one(first, kind="violation")
    f_p2 = env.one(first, kind="P2")
    assert int(f_viol["must_fix"]) == 0 and int(f_p2["must_fix"]) == 0

    # 两条不必改的意见都可以提异议，直接交使用者定，不按 must_fix 拒收。
    got = env.file(int(f_viol["id"]), int(f_p2["id"]))
    assert got["refused"] == [], got["refused"]
    assert {item["finding_id"] for item in got["filed"]} == {int(f_viol["id"]), int(f_p2["id"])}
    assert all(item["status"] == prv.OBJECTION_STATUS_TO_USER for item in got["filed"])
    assert got["notice"] is not None
    assert "第 60 条" in got["notice"]
    assert "P2：这一句措辞略微冗长" in got["notice"]
    assert "判这一处违反规则" not in got["notice"]

    # 提了异议、等使用者定期间，这两条不必改的意见仍不挡通过（轻重表不变）。
    judgment = ptr.judge_review(env.svc, int(first["id"]))
    assert judgment.passed is True
    assert all(not item.blocks for item in judgment.items)

    # 使用者照常定案（一条作者对、一条审核对）。
    d1 = env.decide(int(f_viol["id"]), uq.SIDE_AUTHOR, quote="第 60 条这一处不算违反。")
    d2 = env.decide(int(f_p2["id"]), uq.SIDE_REVIEWER, quote="这条 P2 审核说得对，记着顺手改。")
    assert d1.outcome == uq.OUTCOME_DECIDED and d2.outcome == uq.OUTCOME_DECIDED
    assert "审核对" in d2.reason and "这一条要改" not in d2.reason
    assert env.finding(int(f_viol["id"]))["status"] == ps.FINDING_STATUS_SETTLED
    assert env.finding(int(f_p2["id"]))["status"] == ps.FINDING_STATUS_OPEN
    assert ptr.judge_review(env.svc, int(first["id"])).passed is True


def test_same_quote_p2_decision_and_waive_do_not_settle_p1_f21_f37(env: Env) -> None:
    """线上真实组合 F21（P2）与 F37（P1）：同小节引文有包含关系，定或放行 P2 不拦也不标掉 P1。"""
    short_q = "规则和给人看的说明里不写具体模型名"
    long_q = f"哪些模型参加审核由派活的程序管，{short_q}，本条顶替旧名单口径。"
    env.write(_plan_text(purpose=(long_q, S_OTHER)))

    f21_item = {
        "level": "P2",
        "plan_quotes": [short_q],
        "what": "第 1 部分正文原因 3 点了具体模型名，和这一句字面相撞",
        "trigger": "",
        "effect": "措辞与快照略不一致",
    }
    f37_item = _p1(long_q, what="快照里 P20、P30 仍保留旧名单口径，与本句直接冲突")

    first = env.submit(f1={"findings": [f21_item]}, f2={"findings": [f37_item]})
    assert env.row(first)["status"] == "not_converged"
    f21 = env.one(first, source="forward1", kind="P2")
    f37 = env.one(first, source="forward2", kind="P1")
    assert pt.same_place(f21["locator"], f37["locator"])

    # 先对 P2 提异议，不应拦住作者对同句 P1 另提异议；这里验证 P2 提异议期间 P1 未被挡。
    obj_p2 = env.file(int(f21["id"]))
    assert obj_p2["refused"] == []
    obj_p1_probe = po._refusal(env.svc, po._load_finding(env.db, int(f37["id"])), PLAIN)
    assert obj_p1_probe is None

    # 使用者只判 F21「作者对」：F37 状态不变、照常挡通过。
    done = env.decide(int(f21["id"]), uq.SIDE_AUTHOR, quote="F21 作者对，不用改。")
    assert done.outcome == uq.OUTCOME_DECIDED
    assert done.marked_finding_ids == (int(f21["id"]),)
    assert env.finding(int(f21["id"]))["status"] == ps.FINDING_STATUS_SETTLED
    assert env.finding(int(f37["id"]))["status"] == ps.FINDING_STATUS_OPEN
    assert env.row(first)["status"] == "not_converged"

    # 对 F21 做原话放行，同样不动 F37。
    waived = uq.waive(env.db, env.qenv(), finding_id=int(f21["id"]), quote="F21 这条放行。")
    assert waived.released is True
    assert waived.marked_finding_ids == (int(f21["id"]),)
    assert env.finding(int(f37["id"]))["status"] == ps.FINDING_STATUS_OPEN
    assert env.row(first)["status"] == "not_converged"

    # 下一轮再报 F37：不沿用 F21 的已定，照常挡通过。
    second = env.submit(f2={"findings": [f37_item]})
    assert env.row(second)["status"] == "not_converged"
    f37_r2 = env.one(second, kind="P1")
    assert env.verdict(second, int(f37_r2["id"])).row == pl.ROW_NEW_REPORT
    assert env.finding(int(f37_r2["id"]))["status"] == ps.FINDING_STATUS_OPEN


def test_same_lane_overlapping_p2_decision_does_not_settle_p1_f83_f79(env: Env) -> None:
    """线上真实组合 F83（P2）与 F79（P1）：同一路同轮引文包含，只定 F83 时 F79 照常挡通过且第 2 部分门禁仍拦。"""
    inner_q = "第51、307条还写着按数量递减和持平算看不出趋势的数法"
    outer_q = f"冲突：旧程序还带着声明行检查；{inner_q}，照第2部分改。"
    env.write(_plan_text(purpose=(outer_q, S_OTHER)))

    f79_item = _p1(inner_q, what="逻辑步骤第 3 步仍保留旧的严格递减口径，与快照直接冲突")
    f83_item = {
        "level": "P2",
        "plan_quotes": [outer_q],
        "what": "冲突栏漏记了旧程序里还留着声明行检查和驳回禁重提",
        "trigger": "",
        "effect": "冲突栏记录略不全",
    }

    first = env.submit(f2={"findings": [f79_item, f83_item]})
    assert env.row(first)["status"] == "not_converged"
    f79 = env.one(first, kind="P1")
    f83 = env.one(first, kind="P2")
    assert pt.same_place(f79["locator"], f83["locator"])

    # 作者只对 F83 提异议，使用者只判 F83 作者对：F79 不被连带标掉，本轮仍不收敛。
    assert env.file(int(f83["id"]))["refused"] == []
    done = env.decide(int(f83["id"]), uq.SIDE_AUTHOR, quote="F83 作者对，冲突栏这样写够了。")
    assert done.outcome == uq.OUTCOME_DECIDED
    assert done.marked_finding_ids == (int(f83["id"]),)
    assert env.finding(int(f83["id"]))["status"] == ps.FINDING_STATUS_SETTLED
    assert env.finding(int(f79["id"]))["status"] == ps.FINDING_STATUS_OPEN
    assert env.row(first)["status"] == "not_converged"

    # 下一轮再报 F79 照常按新问题挡通过。
    second = env.submit(f2={"findings": [f79_item]})
    assert env.row(second)["status"] == "not_converged"
    assert env.verdict(second, int(env.one(second, kind="P1")["id"])).row == pl.ROW_NEW_REPORT


def test_p1_and_p2_decisions_do_not_drop_impl_question_from_part2_checklist(env: Env) -> None:
    """线上真实组合 P1（F79）与实现问题（F122）：定或放行 P1/P2，同句实现问题状态不变、仍留在第 2 部分核对清单。"""
    inner_q = "第51、307条还写着按数量递减和持平算看不出趋势的数法"
    outer_q = f"冲突：{inner_q}，照第2部分改。"
    env.write(_plan_text(purpose=(outer_q, S_OTHER)))

    p1_item = _p1(outer_q, what="逻辑步骤第 3 步与快照的收敛口径直接冲突")
    iq_item = {
        "level": "实现问题",
        "plan_quotes": [inner_q],
        "what": "第 2 部分需要写清程序怎么算条数以及算不出来时怎么比较",
        "trigger": "",
        "effect": "",
    }
    p2_item = {
        "level": "P2",
        "plan_quotes": [inner_q],
        "what": "这一句措辞可以再精简一点",
        "trigger": "",
        "effect": "阅读略长",
    }

    first = env.submit(f1={"findings": [iq_item, p2_item]}, f2={"findings": [p1_item]})
    assert env.row(first)["status"] == "not_converged"
    f_p1 = env.one(first, kind="P1")
    f_iq = env.one(first, kind="impl_question")
    f_p2 = env.one(first, kind="P2")
    assert pt.same_place(f_p1["locator"], f_iq["locator"])
    assert pt.same_place(f_p2["locator"], f_iq["locator"])

    # 对 P1 提异议不拦实现问题提异议；定 P1 作者对、放行 P2 后，实现问题仍保持 open 且留在核对清单。
    assert env.file(int(f_p1["id"]))["refused"] == []
    assert po._refusal(env.svc, po._load_finding(env.db, int(f_iq["id"])), PLAIN) is None

    d_p1 = env.decide(int(f_p1["id"]), uq.SIDE_AUTHOR, quote="这条 P1 作者对。")
    assert d_p1.marked_finding_ids == (int(f_p1["id"]),)
    w_p2 = uq.waive(env.db, env.qenv(), finding_id=int(f_p2["id"]), quote="这条 P2 放行。")
    assert w_p2.released is True and w_p2.marked_finding_ids == (int(f_p2["id"]),)

    assert env.finding(int(f_iq["id"]))["status"] == ps.FINDING_STATUS_OPEN
    checklist = ptr.impl_questions_for_plan(env.db, str(env.repo.resolve()), REL)
    assert any(qid == f"Q{int(f_iq['id'])}" for qid, _text in checklist), checklist


def test_real_online_f162_f166_f167_deciding_one_never_touches_others(env: Env) -> None:
    """线上第 652 轮真实组合 F162/F166/F167（跨路同句不同实现问题）：只定或放行 F162，其余状态、核对清单与提异议都不变。"""
    p34_quote = "第 2 部分和程序有没有比原则快照里使用者原话多做，必须逐条核对并合入规则仓最新提交。"
    env.write(_plan_text(purpose=(p34_quote, S_OTHER)))

    f162_item = {
        "level": "实现问题",
        "plan_quotes": [p34_quote],
        "what": "规则仓快进合并时是否漏掉 2849806 等增量提交，以及有效条数和下一编号以实测为准",
        "trigger": "",
        "effect": "",
    }
    f166_item = {
        "level": "实现问题",
        "plan_quotes": [p34_quote],
        "what": "原则快照里没有引使用者原话时，多做这一栏应该答什么，以及实现细节与多做的边界",
        "trigger": "",
        "effect": "",
    }
    f167_item = {
        "level": "实现问题",
        "plan_quotes": [p34_quote],
        "what": "升级前在途旧版子任务缺少多做字段时的兼容读取路径是否完备",
        "trigger": "",
        "effect": "",
    }

    first = env.submit(f1={"findings": [f162_item]}, f2={"findings": [f166_item, f167_item]})
    iq_rows = env.findings(first, kind="impl_question")
    assert len(iq_rows) == 3
    f162 = next(r for r in iq_rows if r["source"] == "forward1")
    f166 = next(r for r in iq_rows if "没有引使用者原话" in str(r["reason"]))
    f167 = next(r for r in iq_rows if "旧版子任务" in str(r["reason"]))
    assert pt.same_place(f162["locator"], f166["locator"])
    assert pt.same_place(f162["locator"], f167["locator"])

    # 先对 F162 提异议：只拦 F162 自己重提，绝不拦 F166 或 F167 提异议。
    assert env.file(int(f162["id"]))["refused"] == []
    assert env.file(int(f162["id"]))["filed"] == []
    assert po._refusal(env.svc, po._load_finding(env.db, int(f166["id"])), PLAIN) is None
    assert po._refusal(env.svc, po._load_finding(env.db, int(f167["id"])), PLAIN) is None

    # 只定 F162 作者对：只改 F162 一行；F166、F167 保持 open，且仍都在第 2 部分核对清单里。
    done = env.decide(int(f162["id"]), uq.SIDE_AUTHOR, quote="F162 这条作者对，其余两条另看。")
    assert done.outcome == uq.OUTCOME_DECIDED
    assert done.marked_finding_ids == (int(f162["id"]),)
    assert env.finding(int(f162["id"]))["status"] == ps.FINDING_STATUS_SETTLED
    assert env.finding(int(f166["id"]))["status"] == ps.FINDING_STATUS_OPEN
    assert env.finding(int(f167["id"]))["status"] == ps.FINDING_STATUS_OPEN

    checklist = ptr.impl_questions_for_plan(env.db, str(env.repo.resolve()), REL)
    qids = {qid for qid, _text in checklist}
    assert f"Q{int(f162['id'])}" not in qids
    assert f"Q{int(f166['id'])}" in qids and f"Q{int(f167['id'])}" in qids

    # F166 和 F167 仍可各自独立提异议；放行 F162 也不会动 F166/F167。
    waived = uq.waive(env.db, env.qenv(), finding_id=int(f162["id"]), quote="F162 放行。")
    assert waived.released is True and waived.marked_finding_ids == (int(f162["id"]),)
    assert env.finding(int(f166["id"]))["status"] == ps.FINDING_STATUS_OPEN
    assert env.finding(int(f167["id"]))["status"] == ps.FINDING_STATUS_OPEN
    assert env.file(int(f166["id"]))["refused"] == []
    assert env.file(int(f167["id"]))["refused"] == []


def test_two_lanes_same_issue_deciding_one_leaves_other_untouched(env: Env) -> None:
    """两路把同一件事各报一遍、同一条意见拆出多处引文：定一条，另一条状态、挡不挡、能否提异议都不变；要全部时逐条带原话登记。"""
    q_step = "第 3 步括号里写着问题一轮比一轮少才算收敛。"
    q_snap1 = "原则快照写明审第 2 部分不按问题个数递减数法。"
    q_snap2 = "第51、307条还写着按数量递减和持平算看不出趋势的数法。"
    q_p2 = f"冲突：旧程序留着声明行检查；{q_snap2}"
    env.write(_plan_text(purpose=(q_step,), direction=(q_snap1, q_p2)))

    f1_p1 = {
        "level": "P1",
        "plan_quotes": [q_step, q_snap1],
        "what": "第 3 步按个数递减的写法和快照相反",
        "trigger": "照第 3 步写规则会和快照矛盾",
        "effect": "第 2 部分停审口径自相矛盾",
    }
    f2_p1 = {
        "level": "P1",
        "plan_quotes": [q_step, q_snap1, q_snap2],
        "what": "逻辑步骤仍保留旧的严格递减口径，与快照冲突",
        "trigger": "两处相反要求会让执行方不知听哪边",
        "effect": "审第 2 部分提前停审",
    }
    f2_p2 = {
        "level": "P2",
        "plan_quotes": [q_p2],
        "what": "冲突栏漏记了旧程序里的声明行检查",
        "trigger": "",
        "effect": "记录略不全",
    }

    first = env.submit(f1={"findings": [f1_p1]}, f2={"findings": [f2_p1, f2_p2]})
    assert env.row(first)["status"] == "not_converged"
    p1_rows = env.findings(first, kind="P1")
    assert len(p1_rows) == 5
    f1_rows = [r for r in p1_rows if r["source"] == "forward1"]
    f2_rows = [r for r in p1_rows if r["source"] == "forward2"]
    f_p2 = env.one(first, kind="P2")

    # 只拦同一个问题 ID 重提异议；同条意见拆出的第二行、另一路报的同一件事、同句 P2 一律照收。
    assert env.file(int(f1_rows[0]["id"]))["refused"] == []
    assert env.file(int(f1_rows[0]["id"]))["filed"] == []
    assert env.file(int(f1_rows[1]["id"]))["refused"] == []
    assert env.file(int(f2_rows[0]["id"]))["refused"] == []
    assert po._refusal(env.svc, po._load_finding(env.db, int(f_p2["id"])), PLAIN) is None

    # 只判 f1_rows[0] 作者对：只改这 1 个 ID，其余 4 条 P1 和 P2 全部不变，本轮仍未通过。
    done = env.decide(int(f1_rows[0]["id"]), uq.SIDE_AUTHOR, quote="这一条我判作者对。")
    assert done.outcome == uq.OUTCOME_DECIDED
    assert done.marked_finding_ids == (int(f1_rows[0]["id"]),)
    assert env.finding(int(f1_rows[0]["id"]))["status"] == ps.FINDING_STATUS_SETTLED
    assert env.finding(int(f1_rows[1]["id"]))["status"] == ps.FINDING_STATUS_TO_USER
    assert env.finding(int(f2_rows[0]["id"]))["status"] == ps.FINDING_STATUS_TO_USER
    for r in f2_rows[1:]:
        assert env.finding(int(r["id"]))["status"] == ps.FINDING_STATUS_OPEN
    assert env.finding(int(f_p2["id"]))["status"] == ps.FINDING_STATUS_OPEN
    assert env.row(first)["status"] == "not_converged"

    # 使用者说「全部都是」时：由主会话带着原话逐个问题 ID 登记，全部登记完才通过。
    for r in p1_rows[1:]:
        w = uq.waive(env.db, env.qenv(), finding_id=int(r["id"]), quote="这几条全部都是，不用改。")
        assert w.released is True and w.marked_finding_ids == (int(r["id"]),)
    assert env.row(first)["status"] == "converged"
    assert env.finding(int(f_p2["id"]))["status"] == ps.FINDING_STATUS_OPEN

    # 下一轮再报同一件事：新的一条，不再自动沿用，照常挡。
    second = env.submit(f2={"findings": [f2_p1]})
    assert second["status"] == "not_converged"
    for r in env.findings(second, kind="P1"):
        assert env.verdict(second, int(r["id"])).row == pl.ROW_NEW_REPORT
        assert env.finding(int(r["id"]))["status"] == ps.FINDING_STATUS_OPEN


def test_record_decided_char_count_updates_only_target_finding(env: Env) -> None:
    """字数超限时登记决定只把 decided_char_count 记在被点名的那一个问题 ID 上，不改别的同定位行。"""
    big1 = "字" * 3050
    env.write(_plan_text(purpose=(big1,)))
    r1 = env.submit()
    assert r1["status"] == "precheck_rejected"
    f1 = env.one(r1, source="program")
    w1 = uq.waive(env.db, env.qenv(), finding_id=int(f1["id"]), quote="先放行 3050 字。")
    assert w1.released is True
    c1 = json.loads(env.finding(int(f1["id"]))["detail_json"])["decided_char_count"]

    big2 = "字" * 3200
    env.write(_plan_text(purpose=(big2,)))
    r2 = env.submit()
    assert r2["status"] == "precheck_rejected"
    f2 = env.one(r2, source="program")
    w2 = uq.waive(env.db, env.qenv(), finding_id=int(f2["id"]), quote="放行 3200 字。")
    assert w2.released is True
    c2 = json.loads(env.finding(int(f2["id"]))["detail_json"])["decided_char_count"]
    assert c2 > c1
    # 旧行 f1 的 decided_char_count 未被 f2 的放行改写。
    assert json.loads(env.finding(int(f1["id"]))["detail_json"])["decided_char_count"] == c1


def test_same_lane_two_distinct_p1_on_overlapping_quote_do_not_settle_each_other(env: Env) -> None:
    """同一路同轮在重叠引文上报两条理由不同的独立 P1：只定第一条，第二条不变、照常挡通过。"""
    inner_q = "模型由派活程序排且规则里不写模型名"
    outer_q = f"总口径：{inner_q}，同时保留旧名单例外。"
    env.write(_plan_text(purpose=(outer_q, S_OTHER)))

    p1_a = _p1(inner_q, what="模型名单口径前后相反")
    p1_b = _p1(outer_q, what="Fable 例外是否保留未写清")

    first = env.submit(f1={"findings": [p1_a, p1_b]})
    assert env.row(first)["status"] == "not_converged"
    p1_rows = env.findings(first, kind="P1")
    assert len(p1_rows) == 2
    fa, fb = p1_rows[0], p1_rows[1]
    assert pt.same_place(fa["locator"], fb["locator"])

    assert env.file(int(fa["id"]))["refused"] == []
    assert po._refusal(env.svc, po._load_finding(env.db, int(fb["id"])), PLAIN) is None
    done = env.decide(int(fa["id"]), uq.SIDE_AUTHOR, quote="第一条作者对，第二条另看。")
    assert done.marked_finding_ids == (int(fa["id"]),)
    assert env.finding(int(fa["id"]))["status"] == ps.FINDING_STATUS_SETTLED
    assert env.finding(int(fb["id"]))["status"] == ps.FINDING_STATUS_OPEN
    assert env.row(first)["status"] == "not_converged"


def test_decide_reviewer_receipt_matches_must_fix(env: Env) -> None:
    """判「审核对」的回执：必须改的写「审核对（这一条要改）」，不必改的只写「审核对」。"""
    p2_item = {
        "level": "P2",
        "plan_quotes": [S_THIRD],
        "what": "这一处表述可以再简洁一点",
        "trigger": "",
        "effect": "略长",
    }
    first = env.submit(adv={57: S_BAD}, f1={"findings": [p2_item]})
    f_must = env.one(first, kind="violation")
    f_p2 = env.one(first, kind="P2")
    assert env.file(int(f_must["id"]), int(f_p2["id"]))["refused"] == []

    r_must = env.decide(int(f_must["id"]), uq.SIDE_REVIEWER, quote="第 57 条审核对，改掉。")
    r_p2 = env.decide(int(f_p2["id"]), uq.SIDE_REVIEWER, quote="这条 P2 审核对，随手改就行。")
    assert "审核对（这一条要改）" in r_must.reason
    assert "审核对" in r_p2.reason and "这一条要改" not in r_p2.reason
    assert env.finding(int(f_p2["id"]))["status"] == ps.FINDING_STATUS_OPEN
