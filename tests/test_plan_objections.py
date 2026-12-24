"""T13：异议复核（计划 4.10）。

用例名照计划 T13 一节。复核模型不真的调：用假的 worker（FakeChecker）；使用者的原话
核对（T14 的活）用假的读取函数。送审流程沿用 T12 用例里的 Flow：真的走送审入口、
判定和写库，只有模型是假的。每个用例都用临时目录里的库、配置和计划文件。
"""

from __future__ import annotations

import argparse
import hashlib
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
    S2_BAD_CHANGED,
    S2_OTHER,
    S_BAD,
    S_BAD_CHANGED,
    S_OTHER,
    S_THIRD,
    _book,
    _p1,
    _passed,
    _plan_text,
)

from agent_broker import plan_exam as px
from agent_broker import plan_lanes as pl
from agent_broker import plan_objection as po
from agent_broker import plan_review as prv
from agent_broker import plan_submission as ps
from agent_broker import plan_text as pt
from agent_broker.db import PLAN_OBJECTION_T13_COLUMNS, BrokerDB

OPUS = ("claude-opus", "claude-opus-5-5")
NEON = ("gemini-neon", "gemini-4-neon-high")
GPT = ("gpt", "gpt-6.2-sol")

PLAIN = "这一句外行看得懂，不算夹带技术细节。"
REASON = PLAIN + "\n详细理由：这句话没有写任何实现上的东西。"
USER_WORDS = "这一条我看过了，照我说的办。"


class FakeChecker:
    """假的复核 worker：照设定的结论，按任务书要的格式回答。"""

    def __init__(
        self,
        verdict: Any = pl.RECHECK_AGREE,
        *,
        ok: bool = True,
        rule_gap: bool = False,
        bad_quote: bool = False,
        same: str = po.SAME_PLACE_UNSURE,
    ) -> None:
        self.verdict = verdict
        self.ok = ok
        self.rule_gap = rule_gap
        self.bad_quote = bad_quote
        self.same = same
        self.requests: list[po.RecheckRequest] = []

    def __call__(self, request: po.RecheckRequest) -> po.RecheckReply:
        self.requests.append(request)
        if not self.ok:
            return po.RecheckReply(ok=False, error_code="quota_exhausted")
        lines = []
        for item in request.items:
            fid = int(item["finding_id"])
            if request.template == po.TEMPLATE_SAME_PLACE:
                answer: dict[str, Any] = {"id": f"F{fid}", "verdict": self.same}
                if item.get("candidates"):
                    answer["same_as"] = f"F{item['candidates'][0]['finding_id']}"
            else:
                verdict = self.verdict[fid] if isinstance(self.verdict, dict) else self.verdict
                answer = {"id": f"F{fid}", "verdict": verdict, "reason": "逐句核过了"}
                if self.bad_quote:
                    answer["rule_quote"] = "规则里面根本没有出现过的一句话。"
                elif item.get("rule_body"):
                    answer["rule_quote"] = item["rule_body"]
                if self.rule_gap:
                    answer["rule_gap"] = True
            lines.append("RULE_ANSWER " + json.dumps(answer, ensure_ascii=False))
        return po.RecheckReply(ok=True, text="\n".join(lines), task_id="t-fake")

    @property
    def calls(self) -> int:
        return len(self.requests)


def _reader(decision: str, **kw: Any) -> Any:
    """假的原话核对（T14 的接口）：读出使用者选的是哪一边。"""

    def read(service: Any, request: po.DecisionRequest) -> po.DecisionReading:
        return po.DecisionReading(
            accepted=True, decision=decision, quote=request.quote or USER_WORDS, user_quote_id=7, **kw
        )

    return read


class Env(base.Flow):
    """Flow 加上异议用的动作。"""

    def seed(self, model: tuple[str, str], *lanes: str) -> None:
        """让一款模型进入能用名单（同时保留写题库成绩行的兼容；不含 checker 路时只写题库成绩，不进名单）。"""
        period = 1_700_000_000.0
        for lane in lanes:
            key = px.ExamKey(lane, model[0], model[1], px.taskbook_version())
            px.ensure_due_row(self.db, key, now=period)
            px.write_result(self.db, key, period, "q1", 1, passed=True, now=period)
            px.advance_period(self.db, key, period, now=period, interval_s=14 * 86400.0)
        if "checker" in lanes:
            px.approve_models(self.svc.state_dir, [model[1]], quote="测试批准复核模型", now=period)

    def seed_all(self) -> None:
        for model in (GPT, OPUS, NEON):
            self.seed(model, "adversary", "forward1", "checker")

    def file(self, *finding_ids: int, checker: Any = None, reason: str = REASON) -> dict[str, Any]:
        return po.file_objections(
            self.svc, [(fid, reason) for fid in finding_ids], rechecker=checker or FakeChecker()
        )

    def decide(self, finding_id: int, decision: str, **kw: Any) -> dict[str, Any]:
        return po.register_user_decision(
            self.svc, finding_id, quote=USER_WORDS, reader=_reader(decision, **kw)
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
        """第 1 部分第 1 轮：反方（gpt）判 S_BAD 违反第 57 条。"""
        first = self.submit(adv={57: S_BAD})
        assert first["status"] == "not_converged", first["reason"]
        return first, self.one(first, kind="violation")

    def part2_violation(self) -> tuple[dict[str, Any], dict[str, Any]]:
        self.pass_part1()
        first = self.submit(2, adv={57: S2_BAD})
        assert first["status"] == "not_converged", first["reason"]
        return first, self.one(first, kind="violation")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(tmp_path, monkeypatch)


# ---------------------------------------------------------------------------
# 复核模型怎么选
# ---------------------------------------------------------------------------


def test_checker_family_differs_from_original(env: Env) -> None:
    _first, finding = env.part1_violation()
    env.seed(GPT, "adversary", "checker")  # 原判就是 gpt：不能当复核
    assert po.original_family(env.db, finding) == "gpt"
    assert po.pick_recheck_model(env.svc, "violation", ["gpt"]) is None
    env.seed(("claude-fable", "claude-fable-5-2"), "adversary", "checker")  # Fable 永远不当复核
    assert po.pick_recheck_model(env.svc, "violation", ["gpt"]) is None
    env.seed(OPUS, "adversary", "checker")
    checker = FakeChecker()
    env.file(finding["id"], checker=checker)
    assert checker.calls == 1
    request = checker.requests[0]
    assert request.family == "claude-opus" and request.family != "gpt"
    assert "fable" not in request.model.lower()
    assert env.obj(finding["id"])["recheck_family"] == "claude-opus"
    # 同一处已经有一条异议在等：下一轮又报出来的那一行不另记一条。
    second = env.submit(adv={57: S_BAD})
    again = env.file(env.one(second, kind="violation")["id"], checker=checker)
    assert again["filed"] == [] and "同一处" in again["refused"][0]["reason"] and checker.calls == 1


def test_rule_type_recheck_uses_approved_model(env: Env) -> None:
    _first, finding = env.part1_violation()
    # 新口径（P27）：复核模型由能用名单决定（不看题库成绩）；未批准的模型不进复核池。
    env.seed(NEON, "forward1")  # 只写了题库成绩、未进能用名单
    env.seed(OPUS, "adversary", "checker")
    checker = FakeChecker()
    env.file(finding["id"], checker=checker)
    request = checker.requests[0]
    assert request.template == "violation" and request.model == OPUS[1]
    assert RULES[57] in request.prompt and S_BAD in request.prompt and PLAIN in request.prompt
    assert request.workdir != str(env.repo)


def test_logic_type_recheck_uses_approved_model_with_repo_access(env: Env) -> None:
    env.pass_part1()
    first = env.submit(2, f1={"findings": [_p1(S2_BAD)]})
    finding = env.one(first, kind="P1")
    env.seed(GPT, "adversary")  # 只写了题库成绩、未进能用名单
    env.seed(NEON, "forward1", "checker")
    checker = FakeChecker()
    env.file(finding["id"], checker=checker)
    request = checker.requests[0]
    assert request.template == "logic" and request.model == NEON[1]
    # 审第 2 部分时给计划所在仓的只读工作目录。
    assert Path(request.workdir).resolve() == env.repo.resolve()
    assert "只读工作目录" in request.prompt


def test_checker_pool_requires_approved_model(env: Env) -> None:
    _first, finding = env.part1_violation()
    env.seed(OPUS, "adversary")  # 只写了题库成绩、未进能用名单
    checker = FakeChecker(pl.RECHECK_DISAGREE)
    env.file(finding["id"], checker=checker)
    assert checker.calls == 0
    row = env.obj(finding["id"])
    # 审第 1 部分：排不出复核模型照样交使用者。
    assert row["status"] == prv.OBJECTION_STATUS_TO_USER
    assert row["recheck_state"] == po.RECHECK_STATE_NO_CHECKER and not row["review_verdict"]


def test_checker_pool_requires_approved_model_part2(env: Env) -> None:
    first, finding = env.part2_violation()
    env.seed(OPUS, "adversary")
    checker = FakeChecker(pl.RECHECK_DISAGREE)
    env.file(finding["id"], checker=checker)
    assert checker.calls == 0
    # 审第 2 部分：照原判改。
    assert env.obj(finding["id"])["status"] == prv.OBJECTION_STATUS_SETTLED
    assert env.verdict(first, finding["id"]).row == pl.ROW_P2_NO_CHECKER


# ---------------------------------------------------------------------------
# 审第 1 部分：每条交使用者定
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("verdict", [pl.RECHECK_AGREE, pl.RECHECK_DISAGREE, pl.RECHECK_UNSURE])
def test_part1_objection_always_goes_to_user(env: Env, verdict: str) -> None:
    first, finding = env.part1_violation()
    env.seed_all()
    result = env.file(finding["id"], checker=FakeChecker(verdict))
    row = env.obj(finding["id"])
    # 不管复核答什么，都停在「待使用者定」，程序不自己结案。
    assert row["status"] == prv.OBJECTION_STATUS_TO_USER
    assert row["review_verdict"] == verdict and not row["user_decision"]
    assert row["plan_part"] == 1 and row["recheck_state"] == po.RECHECK_STATE_RAN
    assert env.finding(finding["id"])["status"] == ps.FINDING_STATUS_TO_USER
    assert env.row(first)["status"] == "not_converged"
    item = env.verdict(first, finding["id"])
    assert item.row == pl.ROW_OBJ_PENDING_USER and item.blocks
    asks = env.notices(po.NOTICE_ASK)
    assert len(asks) == 1 and f"F{finding['id']}" in asks[0]["body"] and verdict in asks[0]["body"]
    assert result["filed"][0]["status"] == prv.OBJECTION_STATUS_TO_USER
    assert result["rejudge"] is None


def test_part1_objection_without_checker_goes_to_user(env: Env) -> None:
    _first, finding = env.part1_violation()
    checker = FakeChecker()
    env.file(finding["id"], checker=checker)
    assert checker.calls == 0
    assert env.obj(finding["id"])["status"] == prv.OBJECTION_STATUS_TO_USER
    assert "没有复核结论" in env.notices(po.NOTICE_ASK)[0]["body"]


def test_part1_checker_agreement_is_not_a_rejection(env: Env) -> None:
    first, finding = env.part1_violation()
    env.seed_all()
    env.file(finding["id"], checker=FakeChecker(pl.RECHECK_AGREE))
    assert env.obj(finding["id"])["status"] == prv.OBJECTION_STATUS_TO_USER
    assert not env.verdict(first, finding["id"]).rejected
    # 使用者没驳回（规则没管到、这次按审核一边算）：核对答过「同意原判」也不拦再提。
    env.decide(
        finding["id"],
        pl.USER_DECISION_RULE_GAP,
        counted_side=pl.COUNTED_SIDE_REVIEWER,
        rule_change=po.RULE_CHANGE_REWRITE,
    )
    again = env.file(finding["id"], checker=FakeChecker(pl.RECHECK_AGREE))
    assert again["refused"] == [] and len(env.objections(finding["id"])) == 2
    # 使用者驳回过（判「审核对」）才拦。
    env.decide(finding["id"], pl.USER_DECISION_REVIEWER)
    third = env.file(finding["id"], checker=FakeChecker(pl.RECHECK_DISAGREE))
    assert third["filed"] == [] and "驳回过" in third["refused"][0]["reason"]


def test_part1_objection_asks_plain_words(env: Env) -> None:
    first = env.submit(f1={"findings": [_p1(S_THIRD, what="这一步调用 run_turn() 的顺序会出错")]})
    finding = env.one(first, kind="P1")
    # 作者那一句带了实现细节：不收，请改成大白话。
    refused = env.file(finding["id"], reason="应该先改 `plan_lanes.py` 再说。\n别的理由。")
    assert refused["filed"] == [] and "大白话" in refused["refused"][0]["reason"]
    env.file(finding["id"])
    body = env.notices(po.NOTICE_ASK)[0]["body"]
    assert f"作者：{PLAIN}" in body
    reviewer_line = next(line for line in body.splitlines() if "审核方：" in line)
    # 审核方那一句不带实现细节：代码样的词略去。
    assert "run_turn" not in reviewer_line and "顺序会出错" in reviewer_line
    assert "作者的理由" in body and "原判" in body and "复核结论" in body
    assert "直接打字" in body


def test_multiple_objections_merged(env: Env) -> None:
    first = env.submit(adv={57: [S_BAD, S_THIRD]})
    rows = env.findings(first, kind="violation")
    assert len(rows) == 2
    env.seed_all()
    checker = FakeChecker()
    result = env.file(rows[0]["id"], rows[1]["id"], checker=checker)
    # 合成一次复核、一次告诉使用者，询问里每条带 ID。
    assert checker.calls == 1 and len(checker.requests[0].items) == 2
    asks = env.notices(po.NOTICE_ASK)
    assert len(asks) == 1
    assert f"F{rows[0]['id']}" in asks[0]["body"] and f"F{rows[1]['id']}" in asks[0]["body"]
    assert len(result["filed"]) == 2
    assert env.obj(rows[0]["id"])["notice_id"] == env.obj(rows[1]["id"])["notice_id"] == asks[0]["id"]


# ---------------------------------------------------------------------------
# 使用者怎么定
# ---------------------------------------------------------------------------


def test_user_decision_three_values(env: Env) -> None:
    first = env.submit(
        f1={"findings": [_p1(S_THIRD)]}, f2={"findings": [_p1(S_OTHER)]}, adv={57: S_BAD}
    )
    v = env.one(first, kind="violation")
    a = env.one(first, source="forward1", kind="P1")
    b = env.one(first, source="forward2", kind="P1")
    env.file(v["id"], a["id"], b["id"])
    env.decide(v["id"], pl.USER_DECISION_REVIEWER)
    env.decide(a["id"], pl.USER_DECISION_AUTHOR)
    env.decide(
        b["id"],
        pl.USER_DECISION_RULE_GAP,
        counted_side=pl.COUNTED_SIDE_AUTHOR,
        rule_change=po.RULE_CHANGE_NEW,
        rule_change_text="补一条：步骤之间的先后要写明。",
    )
    assert env.obj(v["id"])["user_decision"] == pl.USER_DECISION_REVIEWER
    assert env.obj(a["id"])["user_decision"] == pl.USER_DECISION_AUTHOR
    assert env.obj(b["id"])["user_decision"] == pl.USER_DECISION_RULE_GAP
    for row in (v, a, b):
        got = env.obj(row["id"])
        assert got["status"] == prv.OBJECTION_STATUS_SETTLED
        assert got["decision_quote"] == USER_WORDS and got["user_quote_id"] == 7
    assert env.finding(v["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert env.finding(a["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert env.finding(b["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert env.verdict(first, v["id"]).row == pl.ROW_USER_REVIEWER
    assert env.verdict(first, a["id"]).row == pl.ROW_USER_AUTHOR
    assert env.verdict(first, b["id"]).row == pl.ROW_GAP_AUTHOR


def test_user_decision_only_through_verified_quote(env: Env) -> None:
    """使用者的决定只能由带原话、核对过的登记写入；没接上原话核对时一律不写。"""
    first, finding = env.part1_violation()
    env.seed_all()
    env.file(finding["id"], checker=FakeChecker(pl.RECHECK_DISAGREE))
    # 没接上 T14 的原话核对：不登记。
    assert not hasattr(po, "user_quotes")
    out = po.register_user_decision(env.svc, finding["id"], quote="作者对")
    assert out["decided"] is False
    # 核对没通过（不是本人写的、看不出选哪边）：留在「待使用者定」。
    out = po.register_user_decision(
        env.svc,
        finding["id"],
        quote="同意",
        reader=lambda s, r: po.DecisionReading(accepted=False, reason="笼统的同意，看不出选哪边"),
    )
    assert out["decided"] is False and "看不出" in out["reason"]
    # 读出了一边，却没有原话：也不登记。
    out = po.register_user_decision(
        env.svc,
        finding["id"],
        reader=lambda s, r: po.DecisionReading(accepted=True, decision=pl.USER_DECISION_AUTHOR),
    )
    assert out["decided"] is False
    row = env.obj(finding["id"])
    assert row["status"] == prv.OBJECTION_STATUS_TO_USER and not row["user_decision"]
    assert env.row(first)["status"] == "not_converged"
    # 不认识的决定取值也不登记。
    out = env.decide(finding["id"], "随便")
    assert out["decided"] is False and env.obj(finding["id"])["status"] == prv.OBJECTION_STATUS_TO_USER


def test_rule_gap_counted_as_reviewer_side(env: Env) -> None:
    first, finding = env.part1_violation()
    env.file(finding["id"])
    out = env.decide(
        finding["id"],
        pl.USER_DECISION_RULE_GAP,
        counted_side=pl.COUNTED_SIDE_REVIEWER,
        rule_change=po.RULE_CHANGE_REWRITE,
    )
    assert out["decided"] is True
    assert env.finding(finding["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert env.obj(finding["id"])["counted_side"] == pl.COUNTED_SIDE_REVIEWER
    # 回到未处理，一直挡到作者改掉它引的那一句。
    second = env.submit()
    assert second["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in second["reason"]
    item = env.verdict(second, finding["id"])
    assert item.row == pl.ROW_GAP_REVIEWER and item.blocks and not item.rejected
    env.write(_plan_text(purpose=(S_BAD_CHANGED, S_THIRD)))
    assert _passed(env.submit())


def test_rule_gap_records_rule_change_and_effective_round(env: Env) -> None:
    first, finding = env.part1_violation()
    env.file(finding["id"])
    asked = env.obj(finding["id"])["notice_id"]
    # 只说了「规则没管到」，三件事读不全：留在「待使用者定」，再问一次。
    out = env.decide(finding["id"], pl.USER_DECISION_RULE_GAP)
    assert out["decided"] is False
    row = env.obj(finding["id"])
    assert row["status"] == prv.OBJECTION_STATUS_TO_USER and not row["user_decision"]
    assert row["notice_id"] != asked and len(env.notices(po.NOTICE_ASK)) == 2
    assert "这次按哪边算" in env.notices(po.NOTICE_ASK)[0]["body"]
    # 规则改动不能管正在审的这一轮。
    out = env.decide(
        finding["id"],
        pl.USER_DECISION_RULE_GAP,
        counted_side=pl.COUNTED_SIDE_AUTHOR,
        rule_change=po.RULE_CHANGE_REWRITE,
        effective_round=int(first["round_no"]),
    )
    assert out["decided"] is False
    out = env.decide(
        finding["id"],
        pl.USER_DECISION_RULE_GAP,
        counted_side=pl.COUNTED_SIDE_AUTHOR,
        rule_change=po.RULE_CHANGE_REWRITE,
        rule_change_text="第 57 条写清楚：只管正文，不管标题。",
    )
    assert out["decided"] is True
    row = env.obj(finding["id"])
    assert row["rule_change"] == po.RULE_CHANGE_REWRITE
    assert row["rule_change_text"] == "第 57 条写清楚：只管正文，不管标题。"
    assert row["counted_side"] == pl.COUNTED_SIDE_AUTHOR
    # 从下一轮送审起管，正在审的这一轮不重跑。
    assert row["rule_effective_from"] == f"第 {int(first['round_no']) + 1} 轮送审"
    assert "rule_effective_round" not in row


# ---------------------------------------------------------------------------
# 轮次和状态不因为异议变
# ---------------------------------------------------------------------------


def test_objection_does_not_change_round_status_or_count(env: Env) -> None:
    first, finding = env.part1_violation()
    before = env.row(first)
    env.seed_all()
    env.file(finding["id"])
    after = env.row(first)
    for key in ("status", "round_no", "counts_round", "converged", "reason"):
        assert after[key] == before[key]
    assert env.review_count() == 1


def test_waiting_does_not_add_round_or_change_round_status(env: Env) -> None:
    first, finding = env.part1_violation()
    env.file(finding["id"])
    before = env.row(first)
    # 等使用者期间：查看待定异议、登记没核对上的回答，都不产生新的一轮。
    assert len(po.pending_objections(env.db)) == 1
    po.register_user_decision(
        env.svc, finding["id"], quote="嗯", reader=lambda s, r: po.DecisionReading(accepted=False)
    )
    assert env.review_count() == 1
    after = env.row(first)
    assert (after["status"], after["round_no"], after["counts_round"]) == (
        before["status"],
        before["round_no"],
        before["counts_round"],
    )


def test_other_findings_still_editable_while_waiting(env: Env) -> None:
    first = env.submit(f1={"findings": [_p1(S_THIRD)]}, adv={57: S_BAD})
    v = env.one(first, kind="violation")
    env.file(v["id"])
    # 别的没有异议的问题作者照改、照常送审；这一轮照常算一轮。
    env.write(_plan_text(purpose=(S_BAD, "第三句话已经照意见改过了一遍。")))
    second = env.submit()
    assert sorted(env.ran) == ["adversary", "forward1", "forward2"]
    assert int(second["round_no"]) == int(first["round_no"]) + 1
    assert second["status"] == "not_converged"
    assert second["reason"].count("还有") == 1 and pl.BLOCK_REASON_OBJECTION in second["reason"]


# ---------------------------------------------------------------------------
# 定完以后重算同一轮
# ---------------------------------------------------------------------------


def test_upheld_objection_rejudges_round_only_if_blocking_reason_file_unchanged_and_no_later_round(
    env: Env,
) -> None:
    first, finding = env.part1_violation()
    env.file(finding["id"])
    ran_before = list(env.ran)
    out = env.decide(finding["id"], pl.USER_DECISION_AUTHOR)
    assert out["decided"] is True
    assert out["rejudge"]["rejudged"] is True and out["rejudge"]["passed"] is True
    row = env.row(first)
    # 不重跑三路、不加轮次，这一行改成通过。
    assert _passed(row) and env.review_count() == 1 and env.ran == ran_before
    assert int(row["round_no"]) == int(first["round_no"])


def test_upheld_objection_with_changed_file_takes_effect_next_round(env: Env) -> None:
    first, finding = env.part1_violation()
    env.file(finding["id"])
    env.write(_plan_text(purpose=(S_BAD, S_THIRD, "后来又补了一句别的内容进来。")))
    out = env.decide(finding["id"], pl.USER_DECISION_AUTHOR)
    assert out["decided"] is True and out["rejudge"]["rejudged"] is False
    assert env.row(first)["status"] == "not_converged"
    # 结论在下一轮生效。
    assert _passed(env.submit(adv={57: S_BAD}))


def test_upheld_objection_with_later_round_takes_effect_next_round(env: Env) -> None:
    first, finding = env.part1_violation()
    env.file(finding["id"])
    second = env.submit()
    out = env.decide(finding["id"], pl.USER_DECISION_AUTHOR)
    # 后面已经有新一轮：第 1 轮不改；最新那一轮照表重算。
    assert env.row(first)["status"] == "not_converged"
    assert out["rejudge"]["review_id"] == int(second["id"])


def test_resettle_same_round_without_rerun(env: Env) -> None:
    first, finding = env.part2_violation()
    env.seed_all()
    ran_before = list(env.ran)
    count = env.review_count()
    result = env.file(finding["id"], checker=FakeChecker(pl.RECHECK_DISAGREE))
    assert result["rejudge"]["rejudged"] is True and result["rejudge"]["passed"] is True
    assert _passed(env.row(first)) and env.ran == ran_before and env.review_count() == count


# ---------------------------------------------------------------------------
# 审第 2 部分：不找使用者
# ---------------------------------------------------------------------------


def test_part2_objection_agree_keeps_violation(env: Env) -> None:
    first, finding = env.part2_violation()
    env.seed_all()
    env.file(finding["id"], checker=FakeChecker(pl.RECHECK_AGREE))
    row = env.obj(finding["id"])
    assert row["status"] == prv.OBJECTION_STATUS_SETTLED and row["plan_part"] == 2
    assert not row["user_decision"] and env.notices(po.NOTICE_ASK) == []
    assert env.finding(finding["id"])["status"] == ps.FINDING_STATUS_OPEN
    item = env.verdict(first, finding["id"])
    assert item.row == pl.ROW_P2_AGREE and item.blocks and item.rejected
    assert env.row(first)["status"] == "not_converged"
    assert pl.BLOCK_REASON_REJECTED in env.row(first)["reason"]


def test_part2_objection_disagree_is_upheld(env: Env) -> None:
    first, finding = env.part2_violation()
    env.seed_all()
    env.file(finding["id"], checker=FakeChecker(pl.RECHECK_DISAGREE))
    assert env.obj(finding["id"])["status"] == prv.OBJECTION_STATUS_SETTLED
    assert env.finding(finding["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert env.verdict(first, finding["id"]).row == pl.ROW_P2_DISAGREE
    assert _passed(env.row(first))


@pytest.mark.parametrize("bad_quote", [False, True])
def test_part2_objection_unsure_keeps_original_judgment(env: Env, bad_quote: bool) -> None:
    first, finding = env.part2_violation()
    env.seed_all()
    # 答拿不准；或者答「不同意原判」但引的原句在规则里找不到：都按拿不准，不算成立。
    checker = FakeChecker(pl.RECHECK_DISAGREE if bad_quote else pl.RECHECK_UNSURE, bad_quote=bad_quote)
    env.file(finding["id"], checker=checker)
    assert env.obj(finding["id"])["review_verdict"] == pl.RECHECK_UNSURE
    assert env.finding(finding["id"])["status"] == ps.FINDING_STATUS_OPEN
    item = env.verdict(first, finding["id"])
    assert item.row == pl.ROW_P2_UNSURE and item.blocks
    assert env.row(first)["status"] == "not_converged"


def test_part2_objection_without_checker_keeps_original_judgment(env: Env) -> None:
    first, finding = env.part2_violation()
    checker = FakeChecker(pl.RECHECK_DISAGREE)
    env.file(finding["id"], checker=checker)
    assert checker.calls == 0
    row = env.obj(finding["id"])
    assert row["status"] == prv.OBJECTION_STATUS_SETTLED and not row["review_verdict"]
    assert row["recheck_state"] == po.RECHECK_STATE_NO_CHECKER
    item = env.verdict(first, finding["id"])
    assert item.row == pl.ROW_P2_NO_CHECKER and item.blocks and not item.rejected
    assert env.row(first)["status"] == "not_converged"


def test_part2_objection_not_checked_can_be_repeated(env: Env) -> None:
    first, finding = env.part2_violation()
    env.file(finding["id"])
    env.seed_all()
    again = env.file(finding["id"], checker=FakeChecker(pl.RECHECK_DISAGREE))
    assert again["refused"] == [] and len(env.objections(finding["id"])) == 2
    assert _passed(env.row(first))


def test_unsure_checker_counts_as_rejected(env: Env) -> None:
    _first, finding = env.part2_violation()
    env.seed_all()
    env.file(finding["id"], checker=FakeChecker(pl.RECHECK_UNSURE))
    checker = FakeChecker(pl.RECHECK_DISAGREE)
    again = env.file(finding["id"], checker=checker)
    # 复核跑成了但答拿不准：按驳回过处理，内容没改不能再提，也不再问复核。
    assert again["filed"] == [] and "驳回过" in again["refused"][0]["reason"]
    assert checker.calls == 0 and len(env.objections(finding["id"])) == 1


def test_part2_converged_notice_carries_objection_count(env: Env) -> None:
    """第 2 部分通过时那一句汇报后面附上由核对模型定了的异议条数。"""
    first, finding = env.part2_violation()
    env.seed_all()
    env.file(finding["id"], checker=FakeChecker(pl.RECHECK_DISAGREE))
    row = env.row(first)
    assert _passed(row) and "有 1 条异议由核对模型定了" in row["user_notice"]


def test_broker_rechecker_creates_read_only_recheck_task(env: Env, tmp_path: Path) -> None:
    """真的派复核时：建一个只读的复核任务；子进程没跑成就报没跑成，不当成有结论。"""
    config, _warnings = env.svc.load_config()
    ran: list[tuple[str, int, str]] = []
    broker = po.BrokerRechecker(env.svc, config, run_child=lambda task, turn, worker: ran.append((task, turn, worker)))
    reply = broker(
        po.RecheckRequest(
            prompt="只核这一条。",
            template="violation",
            family="claude-opus",
            model=OPUS[1],
            worker_id="opus_acc01",
            workdir=str(tmp_path / "recheck"),
        )
    )
    assert reply.ok is False and reply.task_id and ran == [(reply.task_id, 1, "opus_acc01")]
    with env.db.readonly() as conn:
        task = dict(conn.execute("SELECT * FROM tasks WHERE task_id=?", (reply.task_id,)).fetchone())
        turn = conn.execute("SELECT prompt FROM turns WHERE task_id=?", (reply.task_id,)).fetchone()
    assert task["review_lane"] == "recheck" and task["mode"] == "read_only" and task["role"] == "review"
    assert task["parent_task_id"] is None and turn["prompt"] == "只核这一条。"


def test_part2_objection_never_waits_for_user(env: Env) -> None:
    first = None
    env.pass_part1()
    first = env.submit(2, f1={"findings": [_p1(S2_OTHER)]}, adv={57: S2_BAD})
    v = env.one(first, kind="violation")
    p = env.one(first, kind="P1")
    env.seed_all()
    env.file(v["id"], p["id"], checker=FakeChecker({v["id"]: pl.RECHECK_UNSURE, p["id"]: pl.RECHECK_AGREE}))
    for row in (v, p):
        assert env.obj(row["id"])["status"] == prv.OBJECTION_STATUS_SETTLED
    assert env.notices(po.NOTICE_ASK) == []
    assert po.pending_objections(env.db) == []
    # 审第 2 部分的异议没有使用者决定这一栏：登记使用者决定的命令不收。
    out = env.decide(v["id"], pl.USER_DECISION_AUTHOR)
    assert out["decided"] is False
    assert env.finding(v["id"])["status"] == ps.FINDING_STATUS_OPEN


def test_recheck_not_run_keeps_objection_pending(env: Env) -> None:
    first, finding = env.part2_violation()
    env.seed_all()
    env.file(finding["id"], checker=FakeChecker(ok=False))
    row = env.obj(finding["id"])
    assert row["status"] == prv.OBJECTION_STATUS_PENDING
    assert row["recheck_state"] == po.RECHECK_STATE_NOT_RUN and row["recheck_error"] == "quota_exhausted"
    item = env.verdict(first, finding["id"])
    assert item.row == pl.ROW_OBJ_PENDING_CHECK and item.blocks
    assert env.row(first)["status"] == "not_converged"
    pending = po.pending_objections(env.db, str(env.repo.resolve()), REL)
    assert [p["finding_id"] for p in pending] == [finding["id"]]
    assert "重跑" in po.format_pending(pending)
    # 主会话照同一条再派一次；跑成以后按重跑那条的结论结算，不另记一条异议。
    out = po.rerun_rechecks(env.svc, rechecker=FakeChecker(pl.RECHECK_DISAGREE))
    assert len(out["filed"]) == 1 and len(env.objections(finding["id"])) == 1
    row = env.obj(finding["id"])
    assert row["status"] == prv.OBJECTION_STATUS_SETTLED and row["recheck_state"] == po.RECHECK_STATE_RAN
    assert _passed(env.row(first))


def test_recheck_not_run_in_part1_stays_pending_then_goes_to_user(env: Env) -> None:
    first, finding = env.part1_violation()
    env.seed_all()
    env.file(finding["id"], checker=FakeChecker(ok=False))
    assert env.obj(finding["id"])["status"] == prv.OBJECTION_STATUS_PENDING
    assert env.verdict(first, finding["id"]).blocks
    po.rerun_rechecks(env.svc, rechecker=FakeChecker(pl.RECHECK_DISAGREE))
    assert env.obj(finding["id"])["status"] == prv.OBJECTION_STATUS_TO_USER
    assert env.row(first)["status"] == "not_converged"


def test_part2_objection_reported_to_user_afterwards(env: Env) -> None:
    env.pass_part1()
    first = env.submit(2, f1={"findings": [_p1(S2_OTHER)]}, adv={57: S2_BAD})
    v = env.one(first, kind="violation")
    p = env.one(first, kind="P1")
    env.seed_all()
    checker = FakeChecker({v["id"]: pl.RECHECK_AGREE, p["id"]: pl.RECHECK_DISAGREE}, rule_gap=True)
    result = env.file(v["id"], p["id"], checker=checker)
    reports = env.notices(po.NOTICE_REPORT)
    assert len(reports) == 1 and result["notice"] == reports[0]["body"]
    body = reports[0]["body"]
    # 原判怎样发生（逻辑问题）或规则原句（违反类）、作者理由、核对结论都带上。
    assert "先做了后一步" in body and RULES[57] in body
    assert PLAIN in body and pl.RECHECK_AGREE in body and pl.RECHECK_DISAGREE in body
    assert "像是规则没管到或者没写清" in body
    for row in (v, p):
        got = env.obj(row["id"])
        assert got["reported_at"] is not None and got["rule_gap_flag"] == 1
    report = po.part2_report(env.db, str(env.repo.resolve()), REL)
    assert report["count"] == 2 and len(report["rule_gaps"]) == 2
    assert "异议成立" in report["text"] and "照原判改" in report["text"]


# ---------------------------------------------------------------------------
# 驳回过、内容没改不能再提
# ---------------------------------------------------------------------------


def test_rejected_objection_cannot_be_repeated(env: Env) -> None:
    _first, finding = env.part1_violation()
    env.file(finding["id"])
    env.decide(finding["id"], pl.USER_DECISION_REVIEWER)
    again = env.file(finding["id"])
    assert again["filed"] == [] and "驳回过" in again["refused"][0]["reason"]
    # 下一轮同一处又被报出来，换一条问题 ID 再提也不行。
    second = env.submit(adv={57: S_BAD})
    newer = env.one(second, kind="violation")
    again = env.file(newer["id"])
    assert again["filed"] == [] and "驳回过" in again["refused"][0]["reason"]
    assert env.finding(newer["id"])["status"] == ps.FINDING_STATUS_OPEN


def test_rejected_objection_cannot_be_repeated_part2(env: Env) -> None:
    _first, finding = env.part2_violation()
    env.seed_all()
    env.file(finding["id"], checker=FakeChecker(pl.RECHECK_AGREE))
    again = env.file(finding["id"], checker=FakeChecker(pl.RECHECK_DISAGREE))
    assert again["filed"] == [] and "驳回过" in again["refused"][0]["reason"]
    # 内容改了（那一句改掉了）以后新报的，可以提。
    env.write(_plan_text(part2=(S2_OTHER, S2_BAD_CHANGED)))
    second = env.submit(2, adv={57: S2_BAD_CHANGED})
    newer = env.one(second, kind="violation")
    assert env.file(newer["id"], checker=FakeChecker(pl.RECHECK_DISAGREE))["refused"] == []


def test_reworded_reason_counts_as_unchanged_content(env: Env) -> None:
    _first, finding = env.part1_violation()
    env.file(finding["id"])
    env.decide(finding["id"], pl.USER_DECISION_REVIEWER)
    again = env.file(finding["id"], reason="换一个说法：这句话其实写得很清楚。\n完全不同的一套理由。")
    assert again["filed"] == [] and "驳回过" in again["refused"][0]["reason"]
    assert len(env.objections(finding["id"])) == 1


def test_reworded_rejected_objection_blocked(env: Env) -> None:
    env.pass_part1()
    first = env.submit(2, f1={"findings": [_p1(S2_BAD)]})
    finding = env.one(first, kind="P1")
    env.seed_all()
    env.file(finding["id"], checker=FakeChecker(pl.RECHECK_AGREE))
    # 同一处又报出来：不许再提，不用问复核。
    second = env.submit(2, f1={"findings": [_p1(S2_BAD, what="换了一个说法讲同一个问题")]})
    same = env.one(second, kind="P1")
    checker = FakeChecker(pl.RECHECK_DISAGREE)
    out = env.file(same["id"], checker=checker)
    assert out["filed"] == [] and checker.calls == 0
    # 不是同一处（引了另一句）：问复核；复核拿不准按「同一处、内容没改」处理，并写通知。
    third = env.submit(2, f1={"findings": [_p1(S2_OTHER, what="换了一个说法讲同一个问题")]})
    other = env.one(third, kind="P1")
    checker = FakeChecker(pl.RECHECK_DISAGREE, same=po.SAME_PLACE_UNSURE)
    out = env.file(other["id"], checker=checker)
    assert out["filed"] == [] and checker.calls == 1
    assert checker.requests[0].template == po.TEMPLATE_SAME_PLACE
    assert len(env.notices(po.NOTICE_REPEAT)) == 1
    assert "原话" in env.notices(po.NOTICE_REPEAT)[0]["body"]
    # 复核明确说「不是同一处」才当新问题，可以提。
    checker = FakeChecker(pl.RECHECK_DISAGREE, same=po.SAME_PLACE_NO)
    out = env.file(other["id"], checker=checker)
    assert out["refused"] == [] and len(out["filed"]) == 1


def test_reworded_rejected_objection_blocked_without_checker(env: Env) -> None:
    env.pass_part1()
    first = env.submit(2, f1={"findings": [_p1(S2_BAD)]})
    finding = env.one(first, kind="P1")
    env.seed(NEON, "forward1", "checker")
    env.file(finding["id"], checker=FakeChecker(pl.RECHECK_AGREE))
    second = env.submit(2, f2={"findings": [_p1(S2_OTHER)]})
    other = env.one(second, kind="P1")
    # 这一条是 gemini 报的，核对池里只有 gemini：排不出复核模型，按同一处处理，不许再提。
    checker = FakeChecker(same=po.SAME_PLACE_NO)
    out = env.file(other["id"], checker=checker)
    assert out["filed"] == [] and checker.calls == 0
    assert len(env.notices(po.NOTICE_REPEAT)) == 1


def test_rejected_objection_still_counted(env: Env) -> None:
    _first, finding = env.part1_violation()
    env.file(finding["id"])
    env.decide(finding["id"], pl.USER_DECISION_REVIEWER)
    second = env.submit()
    # 回到未处理的条目不算已定：没改之前照样挡着，没人重报也挡。
    assert second["status"] == "not_converged" and pl.BLOCK_REASON_REJECTED in second["reason"]
    env.write(_plan_text(purpose=(S_BAD_CHANGED, S_THIRD)))
    assert _passed(env.submit())


# ---------------------------------------------------------------------------
# 已定以后：同一处不再重判，别处照常计入
# ---------------------------------------------------------------------------


def _settle_part1(env: Env, finding_id: int, **kw: Any) -> None:
    env.file(finding_id)
    assert env.decide(finding_id, pl.USER_DECISION_AUTHOR, **kw)["decided"] is True


def test_upheld_objection_not_rejudged_until_text_changes(env: Env) -> None:
    _first, finding = env.part1_violation()
    _settle_part1(env, finding["id"])
    second = env.submit(adv={57: S_BAD})
    assert _passed(second)
    assert env.one(second, kind="violation")["status"] == ps.FINDING_STATUS_SETTLED
    # 那一句改过以后再报，按新问题算。
    env.write(_plan_text(purpose=(S_BAD_CHANGED, S_THIRD)))
    third = env.submit(adv={57: S_BAD_CHANGED})
    assert third["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in third["reason"]


def test_unrelated_edit_keeps_exemption(env: Env) -> None:
    _first, finding = env.part1_violation()
    _settle_part1(env, finding["id"])
    # 同一段里别的句子改了，和这一处无关。
    env.write(_plan_text(purpose=(S_BAD, "第三句话换成了另外一种完全不同的说法。")))
    second = env.submit(adv={57: S_BAD})
    assert _passed(second), second["reason"]


def test_same_rule_other_place_counts_as_new_finding(env: Env) -> None:
    _first, finding = env.part1_violation()
    _settle_part1(env, finding["id"])
    checker = FakeChecker(same=po.SAME_PLACE_YES)
    base_default = po.default_rechecker
    po.default_rechecker = lambda service, config: checker  # type: ignore[assignment]
    try:
        # 同一号规则、另一个小节里的另一句：直接当新问题，不沿用、不问复核；排不出复核模型也一样。
        second = env.submit(adv={57: S_OTHER})
    finally:
        po.default_rechecker = base_default  # type: ignore[assignment]
    assert second["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in second["reason"]
    assert checker.calls == 0
    assert env.one(second, kind="violation")["status"] == ps.FINDING_STATUS_OPEN


def test_other_sentence_in_same_paragraph_is_new_finding(env: Env) -> None:
    _first, finding = env.part1_violation()
    _settle_part1(env, finding["id"])
    second = env.submit(adv={57: S_THIRD})
    assert second["status"] == "not_converged"
    item = env.verdict(second, env.one(second, kind="violation")["id"])
    assert item.row == pl.ROW_NEW_REPORT and item.blocks


def test_same_place_when_quote_is_substring(env: Env) -> None:
    first = env.submit(adv={57: S_BAD[:12]})
    finding = env.one(first, kind="violation")
    _settle_part1(env, finding["id"])
    # 这一轮引半句、下一轮引整句：同一小节里一句包含另一句，算同一处。
    second = env.submit(adv={57: S_BAD})
    assert _passed(second), second["reason"]
    assert env.verdict(second, env.one(second, kind="violation")["id"]).row == pl.ROW_REQUOTED


def test_same_quote_in_two_sections_is_two_places(env: Env) -> None:
    env.write(_plan_text(direction=(S_OTHER, S_BAD)))
    first = env.submit(adv={57: S_BAD})
    rows = env.findings(first, kind="violation")
    assert len(rows) == 2  # 两个小节各记一处
    in_purpose = next(r for r in rows if pt.parse_place(r["locator"])["section"] == pt.norm_text("目的"))
    in_direction = next(r for r in rows if r["id"] != in_purpose["id"])
    env.file(in_purpose["id"])
    env.decide(in_purpose["id"], pl.USER_DECISION_AUTHOR)
    # 使用者只放过一处，另一处照样当新问题计入。
    assert env.finding(in_direction["id"])["status"] == ps.FINDING_STATUS_OPEN
    second = env.submit(adv={57: S_BAD})
    assert second["status"] == "not_converged"
    blocking = [i for i in env.judge(second).items if i.blocks]
    assert len(blocking) == 1 and blocking[0].row == pl.ROW_NEW_REPORT


def _settled_p1(env: Env) -> dict[str, Any]:
    """一条没有编号的 P1（正向第 1 路 claude-opus 报的），使用者判作者对。"""
    first = env.submit(f1={"findings": [_p1(S_THIRD)]})
    finding = env.one(first, kind="P1")
    _settle_part1(env, finding["id"])
    return finding


def _with_default_checker(env: Env, monkeypatch: pytest.MonkeyPatch, checker: FakeChecker) -> None:
    monkeypatch.setattr(po, "default_rechecker", lambda service, config: checker)


def test_settled_p0_without_rule_id_same_quote_and_section_not_counted(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _settled_p1(env)
    env.seed_all()
    checker = FakeChecker()
    _with_default_checker(env, monkeypatch, checker)
    second = env.submit(f1={"findings": [_p1(S_THIRD, what="换了一个说法讲同一个问题")]})
    # 同一处（那一句 + 所在小节）：沿用原决定，不计入，不问复核，写一条通知。
    assert _passed(second), second["reason"]
    assert checker.calls == 0 and len(env.notices(po.NOTICE_REUSED)) == 1


def test_settled_p0_without_rule_id_moved_to_other_section_counts_as_new(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _settled_p1(env)
    checker = FakeChecker(same=po.SAME_PLACE_YES)
    _with_default_checker(env, monkeypatch, checker)
    # 那一句挪到了别的小节：原来的已定不再适用，再报按新问题算，也不问复核。
    env.write(_plan_text(purpose=(S_BAD,), direction=(S_OTHER, S_THIRD)))
    second = env.submit(f1={"findings": [_p1(S_THIRD)]})
    assert second["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in second["reason"]
    assert checker.calls == 0


@pytest.mark.parametrize("mode", ["unsure", "no_checker", "not_run"])
def test_settled_finding_not_reopened_by_reworded_report(
    env: Env, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    settled = _settled_p1(env)
    if mode != "no_checker":
        env.seed_all()
    checker = FakeChecker(same=po.SAME_PLACE_UNSURE, ok=mode != "not_run")
    _with_default_checker(env, monkeypatch, checker)
    # 换个说法、引另一句再报：不是同一处才问复核；排不出复核模型、复核没跑成、复核拿不准，
    # 一律按新问题计入（挡），并写一条通知，不再沿用原决定。
    second = env.submit(f1={"findings": [_p1(S_OTHER, what="换了一个说法讲同一个问题")]})
    assert second["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in second["reason"]
    assert checker.calls == (0 if mode == "no_checker" else 1)
    newer = env.one(second, kind="P1")
    assert newer["status"] == ps.FINDING_STATUS_OPEN
    assert env.notices(po.NOTICE_REUSED) == []
    notices = env.notices(po.NOTICE_SAME_PLACE_NEW)
    assert len(notices) == 1
    assert f"F{newer['id']}" in notices[0]["body"] and f"F{settled['id']}" in notices[0]["body"]


def test_reworded_same_finding_carries_decision(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    settled = _settled_p1(env)
    env.seed_all()
    checker = FakeChecker(same=po.SAME_PLACE_YES)
    _with_default_checker(env, monkeypatch, checker)
    second = env.submit(f1={"findings": [_p1(S_OTHER, what="换了一个说法讲同一个问题")]})
    assert _passed(second), second["reason"]
    request = checker.requests[0]
    # 复核不能和报这一条的那一路同一个家族。
    assert request.template == po.TEMPLATE_SAME_PLACE and request.family != "claude-opus"
    item = env.verdict(second, env.one(second, kind="P1")["id"])
    assert not item.blocks
    assert f"F{settled['id']}" in env.notices(po.NOTICE_REUSED)[0]["body"]


def test_reworded_report_judged_different_place_counts_as_new(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _settled_p1(env)
    env.seed_all()
    checker = FakeChecker(same=po.SAME_PLACE_NO)
    _with_default_checker(env, monkeypatch, checker)
    second = env.submit(f1={"findings": [_p1(S_OTHER)]})
    # 复核明确说不是同一处：当新问题计入。
    assert second["status"] == "not_converged" and checker.calls == 1
    assert env.notices(po.NOTICE_REUSED) == []


# ---------------------------------------------------------------------------
# 结论绑什么、什么时候要重新确认
# ---------------------------------------------------------------------------


def _change_rule_57(env: Env) -> None:
    env.book = _book({**RULES, 57: "计划里的每一句话都要让外行看得懂，标题不在此列。"}, commit="c2")


def test_rule_text_change_requires_reconfirmation(env: Env) -> None:
    _first, finding = env.part1_violation()
    _settle_part1(env, finding["id"])
    got = env.finding(finding["id"])
    assert got["binding"] == pl.BINDING_TEXT
    assert got["rule_body_hash"] == hashlib.sha256(RULES[57].encode("utf-8")).hexdigest()
    _change_rule_57(env)
    # 规则正文改了、结论还没重新确认：不算已定，再报就计入。
    second = env.submit(adv={57: S_BAD})
    assert second["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in second["reason"]
    newer = env.one(second, kind="violation")
    # 审第 1 部分：重新问使用者。
    out = env.file(newer["id"])
    assert out["refused"] == [] and env.obj(newer["id"])["status"] == prv.OBJECTION_STATUS_TO_USER
    assert env.decide(newer["id"], pl.USER_DECISION_AUTHOR)["rejudge"]["passed"] is True
    assert env.finding(finding["id"])["rule_body_hash"] == env.book.rules[57].body_hash


def test_meaning_binding_survives_text_change(env: Env) -> None:
    _first, finding = env.part1_violation()
    _settle_part1(env, finding["id"], binding=pl.BINDING_MEANING)
    assert env.finding(finding["id"])["binding"] == pl.BINDING_MEANING
    assert env.obj(finding["id"])["decision_binding"] == pl.BINDING_MEANING
    assert "binding" not in env.obj(finding["id"])
    _change_rule_57(env)
    # 认的是规则的意思：正文改清楚以后继续有效。
    second = env.submit(adv={57: S_BAD})
    assert _passed(second), second["reason"]


def test_meaning_binding_marked_for_reconfirmation_by_later_rule_gap(env: Env) -> None:
    """后来又有一次「规则没写清、保持原号改写法」落在同一号规则上：以前认规则意思的结论要重新确认。"""
    # 另一条在别的小节：认规则意思的结论只盖同一号规则、同一小节（T12 的读法）。
    first = env.submit(adv={57: [S_BAD, S_OTHER]})
    one, two = env.findings(first, kind="violation")
    _settle_part1(env, one["id"], binding=pl.BINDING_MEANING)
    env.file(two["id"])
    env.decide(
        two["id"],
        pl.USER_DECISION_RULE_GAP,
        counted_side=pl.COUNTED_SIDE_REVIEWER,
        rule_change=po.RULE_CHANGE_REWRITE,
    )
    assert env.finding(one["id"])["needs_reconfirm"] == 1
    assert env.verdict(first, one["id"]).row == pl.ROW_MEANING_VOIDED


def test_rule_text_change_voids_exemption(env: Env) -> None:
    _first, finding = env.part2_violation()
    env.seed_all()
    env.file(finding["id"], checker=FakeChecker(pl.RECHECK_DISAGREE))
    assert env.finding(finding["id"])["rule_body_hash"] == env.book.rules[57].body_hash
    _change_rule_57(env)
    second = env.submit(2, adv={57: S2_BAD})
    assert second["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in second["reason"]
    newer = env.one(second, kind="violation")
    # 审第 2 部分不找使用者，只重新走一遍核对；复核说拿不准的照原判改。
    env.file(newer["id"], checker=FakeChecker(pl.RECHECK_UNSURE))
    assert env.row(second)["status"] == "not_converged" and env.notices(po.NOTICE_ASK) == []


def test_word_count_waiver_not_exceeded(env: Env) -> None:
    filler = "这是一句专门用来凑够字数的普通句子。"
    long_purpose = tuple([S_THIRD] + [filler] * 200)
    env.write(_plan_text(purpose=long_purpose))
    first = env.submit()
    assert first["status"] == "precheck_rejected", first["reason"]
    finding = env.one(first, source="program")
    assert finding["locator"].startswith("字数超限")
    _settle_part1(env, finding["id"])
    decided = json.loads(env.finding(finding["id"])["detail_json"])["decided_char_count"]
    assert decided > 3000
    # 字数不超过定的时候的数：继续有效，不再退回。
    second = env.submit()
    assert _passed(second), second["reason"]
    # 字数超过了定的时候的数：照样退回。
    env.write(_plan_text(purpose=long_purpose + (filler,)))
    third = env.submit()
    assert third["status"] == "precheck_rejected", third["reason"]


# ---------------------------------------------------------------------------
# 实现问题核对结果的异议
# ---------------------------------------------------------------------------


def _unsolved_impl(env: Env) -> tuple[dict[str, Any], dict[str, Any]]:
    first = env.submit(
        f1={"findings": [{"level": "实现问题", "plan_quotes": [S_THIRD], "what": "验收用的数据从哪里来还没定"}]}
    )
    assert _passed(first), first["reason"]
    second = env.submit(2, f1={"impl": {"*": ("没解决", "第 2 部分没有写数据从哪里来", [])}})
    assert second["status"] == "not_converged" and pl.BLOCK_REASON_IMPL in second["reason"]
    return second, env.one(second, kind=pl.KIND_IMPL_CHECK)


def test_impl_question_dispute_goes_to_user_and_author_side_drops_it(env: Env) -> None:
    """「是不是实现问题」两边说法不一样：走违反类的复核，交使用者；判作者对以后不再留给第 2 部分。"""
    from agent_broker import plan_triple as ptr

    first = env.submit(
        f1={"findings": [{"level": "实现问题", "plan_quotes": [S_THIRD], "what": "验收用的数据从哪里来还没定"}]}
    )
    question = env.one(first, kind=pl.KIND_IMPL_QUESTION)
    root = str(env.repo.resolve())
    assert len(ptr.impl_questions_for_plan(env.db, root, REL)) == 1
    env.seed_all()
    checker = FakeChecker()
    env.file(question["id"], checker=checker)
    assert checker.requests[0].template == "violation"
    assert env.obj(question["id"])["status"] == prv.OBJECTION_STATUS_TO_USER
    assert _passed(env.row(first))  # 实现问题不挡通过，提了异议也一样
    assert env.decide(question["id"], pl.USER_DECISION_AUTHOR)["decided"] is True
    assert ptr.impl_questions_for_plan(env.db, root, REL) == []


def test_impl_question_objection_template(env: Env) -> None:
    review, check = _unsolved_impl(env)
    env.seed(GPT, "adversary")  # 只写了题库成绩、未进能用名单
    env.seed(NEON, "forward1", "checker")
    checker = FakeChecker(pl.RECHECK_AGREE)
    env.file(check["id"], checker=checker)
    request = checker.requests[0]
    assert request.template == "impl" and request.model == NEON[1]
    assert "验收用的数据从哪里来还没定" in request.prompt and "没解决" in request.prompt
    # 复核没有明确说已经解决：照「没解决」算。
    assert env.finding(check["id"])["status"] == pl.FINDING_STATUS_UNSOLVED
    assert env.row(review)["status"] == "not_converged"
    # 驳回过、内容没改不能再提。
    assert env.file(check["id"], checker=FakeChecker(pl.RECHECK_DISAGREE))["filed"] == []


def test_impl_question_objection_upheld_clears_unsolved(env: Env) -> None:
    review, check = _unsolved_impl(env)
    env.seed_all()
    out = env.file(check["id"], checker=FakeChecker(pl.RECHECK_DISAGREE))
    # 复核明确说已经解决：解除「没解决」，重算这一轮。
    assert env.finding(check["id"])["status"] != pl.FINDING_STATUS_UNSOLVED
    assert out["rejudge"]["passed"] is True and _passed(env.row(review))


# ---------------------------------------------------------------------------
# 命令、旧库、开关
# ---------------------------------------------------------------------------


def test_cli_object_status_report(env: Env, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from agent_broker import cli

    first, finding = env.part2_violation()
    env.seed_all()
    reason_file = tmp_path / "reason.md"
    reason_file.write_text(REASON, encoding="utf-8")
    ns = argparse.Namespace(
        action="object", finding=[str(finding["id"])], reason_file=[str(reason_file)], as_json=False
    )
    assert cli._plan_review_object(ns, env.svc, rechecker=FakeChecker(ok=False)) == 0
    out = capsys.readouterr().out
    assert f"F{finding['id']}" in out and "待核对" in out
    lines = po.format_pending(po.pending_objections(env.db))
    assert f"F{finding['id']}" in lines and "没跑成" in lines
    ns = argparse.Namespace(action="report", plan=str(env.plan), as_json=False)
    assert cli._plan_review_report(ns, env.svc) == 0
    assert "0 条" in capsys.readouterr().out
    ns = argparse.Namespace(
        action="decide",
        finding=[str(finding["id"])],
        quote=USER_WORDS,
        author_family="claude-opus",
        state_dir=str(env.svc.state_dir),
        as_json=False,
    )
    assert cli._cmd_plan_review_write(ns) == 1
    assert "不找使用者" in capsys.readouterr().out
    assert not hasattr(cli, "_plan_review_decide")


def test_new_database_has_unified_objection_columns(tmp_path: Path) -> None:
    """新库建表：plan_objections 只有一套统一的列，没有重复含义的列。"""
    db = BrokerDB(tmp_path / "fresh" / "state.db")
    with db.readonly() as ro:
        cols = {row["name"] for row in ro.execute("PRAGMA table_info(plan_objections)").fetchall()}
    assert {
        "status",
        "review_verdict",
        "user_decision",
        "counted_side",
        "rule_change",
        "rule_effective_from",
        "decision_binding",
    } <= cols
    assert {name for name, _type in PLAN_OBJECTION_T13_COLUMNS} <= cols
    assert "rule_effective_round" not in cols
    assert "binding" not in cols
    assert "decision_side" not in cols


def test_old_database_gets_objection_columns(tmp_path: Path) -> None:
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
    db = BrokerDB(path)
    with db.readonly() as ro:
        cols = {row["name"] for row in ro.execute("PRAGMA table_info(plan_objections)").fetchall()}
        row = ro.execute("SELECT * FROM plan_objections").fetchone()
    assert {name for name, _type in PLAN_OBJECTION_T13_COLUMNS} <= cols
    assert "rule_effective_round" not in cols and "binding" not in cols
    assert row["author_reason"] == "旧的" and row["rule_gap_flag"] == 0 and row["plan_part"] is None


def test_rule_gap_constant_matches_plan_4_3() -> None:
    """计划 4.3 的取值是「规则没管到或没写清」，全仓常量一致。"""
    from agent_broker import user_quotes as uq

    assert pl.USER_DECISION_RULE_GAP == "规则没管到或没写清"
    assert uq.DECISION_RULE_GAP == "规则没管到或没写清"
    assert "规则没管到或没写清" in pl.TABLE_ROWS_ZH[pl.ROW_GAP_AUTHOR]
    assert "规则没管到或没写清" in pl.TABLE_ROWS_ZH[pl.ROW_GAP_REVIEWER]


def test_object_recheck_excludes_author_family_and_original_family(env: Env) -> None:
    """object 的复核同时排除原判家族和作者家族；剩下没有能用的模型就按排不出复核模型算。"""
    _first, finding = env.part1_violation()  # 原判家族是 gpt
    env.seed_all()  # GPT, OPUS, NEON 都在能用名单里
    checker = FakeChecker(pl.RECHECK_AGREE)
    out = po.file_objections(
        env.svc, [(finding["id"], REASON)], rechecker=checker, author_family="claude-opus"
    )
    assert out["refused"] == [] and checker.calls == 1
    assert checker.requests[0].family == "gemini-neon"
    # 另一处违反（原判仍是 gpt）：排除 gpt（原判）和 gemini-neon（作者）时，选到 claude-opus；三家都排除就排不出。
    second_round = env.submit(adv={68: S_OTHER})
    finding2 = env.one(second_round, kind="violation")
    second_out = po.file_objections(
        env.svc, [(finding2["id"], REASON)], rechecker=FakeChecker(), author_family="gemini-neon"
    )
    assert second_out["refused"] == []
    assert env.obj(finding2["id"])["recheck_family"] == "claude-opus"
    assert po.pick_recheck_model(env.svc, "violation", ["gpt", "claude-opus", "gemini-neon"]) is None


def test_read_decision_connects_t14_quote_check_to_t13_registration(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """user_quotes.read_decision 接通 T13 的 DecisionRequest/DecisionReading 和唯一写库入口。"""
    from dataclasses import replace
    import test_user_quotes as tuq

    from agent_broker import user_quotes as uq

    first, finding = env.part1_violation()
    env.seed_all()
    env.file(finding["id"], checker=FakeChecker(pl.RECHECK_AGREE))
    assert env.obj(finding["id"])["status"] == prv.OBJECTION_STATUS_TO_USER

    answer = "这一条我判作者对，理由充分"
    tuq._flow_say(tmp_path, answer, ts=env.obj(finding["id"])["asked_at"] + 10)
    checker = tuq.FakeChecker('DECIDE_CHECK {"own":"是","side":"author","reason":"读出来的"}')
    cfg, _ = env.svc.load_config()
    checker_model = cfg.workers["codex_acc01"].model
    tuq._pass_exam(env.db, checker_model, now=0.0)
    qenv = replace(
        uq.build_env(env.db, state_dir=Path(env.svc.state_dir), config=cfg, author_family="claude-opus"),
        sources=uq.QuoteSources(claude_dir=tmp_path / "chats" / "claude", codex_dir=None),
        workers={"codex_acc01": checker_model},
        run_check=checker,
        rule_lookup=lambda rule_id: env.book.rules.get(int(rule_id)),
    )
    monkeypatch.setattr(uq, "build_env", lambda *a, **kw: qenv)

    out = po.register_user_decision(env.svc, finding["id"], quote=answer, author_family="claude-opus")
    assert out["decided"] is True and out["decision"] == pl.USER_DECISION_AUTHOR
    assert out["rejudge"]["rejudged"] is True and out["rejudge"]["passed"] is True
    assert env.row(first)["status"] == "converged"
    row = env.obj(finding["id"])
    assert row["status"] == prv.OBJECTION_STATUS_SETTLED and row["decision_quote"] == answer


def test_recheck_and_same_place_children_get_full_brief_and_are_not_lanes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """recheck 和 same_place 子任务拿到完整任务书、读回超长完整回答，不算三路里的一路、不进三路统计。"""
    import test_plan_triple as tpt

    from agent_broker import analytics
    from agent_broker import user_quotes as uq

    long_recheck_reply = (
        "下面我把每条依据都核一遍。" * 400
        + '\nRULE_ANSWER {"id":"F1","verdict":"不同意原判","rule_quote":"规则正文","reason":"不违反"}'
    )
    long_same_reply = (
        "我把两处描述逐字对比了一遍。" * 400
        + '\nRULE_ANSWER {"id":"F2","verdict":"是同一处","same_as":"F1","reason":"说的是一回事"}'
    )
    replies = iter([long_recheck_reply, long_same_reply])
    svc, repo, _plan, _ = tpt._setup(
        tmp_path,
        monkeypatch,
        behavior={"glm_acc01": {"ok": True, "reply": long_recheck_reply}},
        exam_lanes={"forward1": ["claude-opus"], "forward2": ["gemini-neon"], "adversary": ["minimax"]},
    )
    tpt._fake_child_runner(svc, monkeypatch, [])
    task = svc.create_task(
        role="plan_review", prompt="审第 1 部分", workdir=str(repo), plan_path="wip/plan.md", plan_part=1
    )
    svc.run_turn(task["task_id"], 1)
    review = dict(svc.db.get_plan_review(task["task_id"], 1))

    def snapshot() -> dict[str, Any]:
        with svc.db.readonly() as conn:
            schema = analytics.SchemaInfo(conn)
            return {
                "review": dict(conn.execute("SELECT * FROM plan_reviews WHERE id=?", (review["id"],)).fetchone()),
                "plan_lanes": [tuple(r) for r in conn.execute("SELECT * FROM plan_lanes ORDER BY id").fetchall()],
                "lane_turns": [tuple(r) for r in conn.execute("SELECT * FROM plan_lane_turns ORDER BY id").fetchall()],
                "rounds": json.dumps(
                    analytics.extract_triple_rounds(conn, schema)[(task["task_id"], 1)], sort_keys=True
                ),
                "status": json.dumps(analytics.plan_lane_status(conn, schema, plan="wip/plan.md"), sort_keys=True),
                "overview": json.dumps(uq.status_overview(conn, plan="wip/plan.md", now=0.0)["reviews"], sort_keys=True),
            }

    before = snapshot()
    sent: dict[str, str] = {}
    build = svc._build_full_prompt

    def recording(t: dict[str, Any], turn: dict[str, Any], workdir: Path, driver_id: str) -> str:
        sent[str(t["task_id"])] = build(t, turn, workdir, driver_id)
        return sent[str(t["task_id"])]

    monkeypatch.setattr(svc, "_build_full_prompt", recording)
    cfg, _ = svc.load_config()
    broker = po.BrokerRechecker(
        svc, cfg, run_child=lambda cid, turn_id, wid: svc.run_turn(cid, turn_id, worker=wid)
    )

    # 1. 普通复核（recheck）
    recheck_prompt = po.build_recheck_prompt(
        [
            {
                "finding_id": 1,
                "template": "violation",
                "part": 1,
                "rule_id": 57,
                "rule_body": "规则正文",
                "plan_sections": "计划相关段落内容",
                "original": "原判违反第 57 条",
                "author_reason": "作者理由",
                "plan_repo_root": str(repo),
            }
        ]
    )
    got1 = broker(
        po.RecheckRequest(
            prompt=recheck_prompt,
            template="violation",
            family="glm",
            model=cfg.workers["glm_acc01"].model,
            worker_id="glm_acc01",
            workdir=str(tmp_path / "recheck_w1"),
            parent_task_id=task["task_id"],
            title="异议复核：F1",
        )
    )
    assert got1.ok is True and got1.text == next(replies) and got1.task_id
    assert recheck_prompt in sent[got1.task_id] and "作者理由" in sent[got1.task_id]

    # 2. 「是不是同一处」复核（同样走 recheck + add_check_child + full_reply_text）
    # 在父任务处于 pending 时跑，验证依然不写 plan_lanes / plan_lane_turns。
    with svc.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET status='pending' WHERE id=?", (review["id"],))
    same_prompt = po.build_same_place_prompt(
        [
            {
                "finding_id": 2,
                "original": "P1：新说法",
                "plan_sections": "计划相关段落内容",
                "candidates": [{"finding_id": 1, "original": "P1：旧说法"}],
            }
        ]
    )
    got2 = broker(
        po.RecheckRequest(
            prompt=same_prompt,
            template=po.TEMPLATE_SAME_PLACE,
            family="glm",
            model=cfg.workers["glm_acc01"].model,
            worker_id="glm_acc01",
            workdir=str(tmp_path / "recheck_w2"),
            parent_task_id=task["task_id"],
            title="异议复核：是不是同一处",
        )
    )
    assert got2.ok is True and got2.text == long_recheck_reply and got2.task_id
    assert same_prompt in sent[got2.task_id] and "P1：旧说法" in sent[got2.task_id]

    with svc.db.readonly() as conn:
        kids = [
            dict(r)
            for r in conn.execute("SELECT * FROM tasks WHERE review_lane='recheck' ORDER BY created_at").fetchall()
        ]
        assert len(kids) == 2
        for kid in kids:
            assert kid["parent_task_id"] == task["task_id"]
            assert kid["mode"] == "read_only" and kid["review_lane"] == "recheck"
            assert "plan_review_lane" not in svc.get_result(kid["task_id"], 1)["summary"]
        assert [tuple(r) for r in conn.execute("SELECT * FROM plan_lanes ORDER BY id").fetchall()] == before["plan_lanes"]
        assert [tuple(r) for r in conn.execute("SELECT * FROM plan_lane_turns ORDER BY id").fetchall()] == before["lane_turns"]
    with svc.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET status=? WHERE id=?", (before["review"]["status"], review["id"]))
    assert snapshot() == before


def test_objection_refused_outside_triple_scheme(env: Env) -> None:
    """只有新审核记下的问题能提异议；别的记录一律不收，也不动库。"""
    first, finding = env.part1_violation()
    with env.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET scheme='legacy' WHERE id=?", (int(first["id"]),))
    out = env.file(finding["id"])
    assert out["filed"] == [] and env.objections(finding["id"]) == []
    out = env.file(999_999)
    assert out["filed"] == [] and "没有这条问题" in out["refused"][0]["reason"]
