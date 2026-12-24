"""T12：判定、轮次、实现问题核对。

判定只照计划 4.9 那张表：表里每一行至少一个用例，用例名照 T12 的对照表。
不调模型：分路和起子进程换成假的，三路的回答由用例直接给；异议和原话放行
（T13、T14 的活）用直接往库里写的办法摆出各种状态。
每个用例都用临时目录里的库、配置和计划文件。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
from typing import Any

import pytest

from agent_broker import plan_lanes as pl
from agent_broker import plan_review as prv
from agent_broker import plan_submission as ps
from agent_broker import plan_text as pt
from agent_broker import plan_triple as ptr
from agent_broker import rule_book as rb
from agent_broker.config import DEFAULT_CONFIG_YAML
from agent_broker.router import canonical_model_family
from agent_broker.runner import BrokerService

REL = "wip/plan.md"
SNAP = "### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）"

S_BAD = "这一句话以后会被判成违反规则的句子。"
S_BAD_CHANGED = "这一句话已经改成了外行也看得懂的写法。"
S_THIRD = "第三句话讲的是做完以后大家怎么验收。"
S_OTHER = "这里写的是大方向上面的几条考虑内容。"
S2_BAD = "实现的时候先建表再写数据就可以了。"
S2_BAD_CHANGED = "实现的时候按顺序一步一步做并且每步都验证。"
S2_OTHER = "第二部分的正文写在这里一共有两句话。"

RULES = {
    57: "计划里的每一句话都要让外行看得懂不能夹带技术细节。",
    60: "措辞尽量简短一点不要啰嗦重复这一条违反了不必改。",
    68: "出错之后怎么处理要先写清楚为什么不能从根源消除。",
}

WORKERS = {"forward1": "opus_acc01", "forward2": "neo_acc01", "adversary": "codex_acc01"}


def _plan_text(
    *,
    purpose: tuple[str, ...] = (S_BAD, S_THIRD),
    direction: tuple[str, ...] = (S_OTHER,),
    part2: tuple[str, ...] = (S2_OTHER, S2_BAD),
) -> str:
    return (
        "# 计划标题\n\n状态：审核中。\n\n## 目的\n\n"
        + "\n".join(purpose)
        + "\n\n## 方向\n\n"
        + "\n".join(direction)
        + f"\n\n{SNAP}\n\n- **P1** 表达 ｜ 口径 ｜ 第一项口径。 ｜ 冲突。\n\n"
        "<!-- plan-part1-end -->\n\n## 第 2 部分\n\n"
        + "\n".join(part2)
        + "\n\n<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->\n"
    )


def _book(bodies: dict[int, str] | None = None, *, commit: str = "c1") -> rb.RuleBook:
    rules = {
        rid: rb.Rule(rid, "01_rules.md", body, hashlib.sha256(body.encode("utf-8")).hexdigest())
        for rid, body in (bodies or RULES).items()
    }
    table = {60: rb.TableRow(id=60, must_fix=False)} if 60 in rules else {}
    return rb.RuleBook(commit=commit, ref="refs/heads/main", rules=rules, table=table, approved=True)


def _forward_reply(ctx: pl.ReviewContext, lane: str, spec: dict[str, Any]) -> str:
    """照正向任务书的格式写一份回答。"""
    lines: list[str] = []
    findings = list(spec.get("findings") or [])
    for item in findings:
        lines.append("REVIEW_FINDING " + json.dumps(item, ensure_ascii=False))
    for rule_id, quote in (spec.get("rules") or {}).items():
        lines.append(
            "RULE_ANSWER "
            + json.dumps(
                {
                    "id": str(rule_id),
                    "verdict": "违反",
                    "rule_quote": ctx.rule_bodies[str(rule_id)],
                    "plan_quotes": [quote],
                },
                ensure_ascii=False,
            )
        )
    if lane == "forward1" and not spec.get("skip_impl"):
        impl = dict(spec.get("impl") or {})
        for qid, _text in ctx.impl_questions:
            state, reason, quotes = impl.get(qid, impl.get("*", ("解决了", "第 2 部分已经写清楚了", [])))
            lines.append(
                "IMPL_CHECK "
                + json.dumps(
                    {"id": qid, "state": state, "plan_quotes": list(quotes), "reason": reason},
                    ensure_ascii=False,
                )
            )
    counts = {level: sum(1 for f in findings if f.get("level") == level) for level in ("P0", "P1", "P2")}
    lines.append(
        f"PLAN_REVIEW_RESULT P0={counts['P0']} P1={counts['P1']} P2={counts['P2']} 同类问题=有 根源消灭=有"
    )
    return "\n".join(lines)


def _adversary_reply(ctx: pl.ReviewContext, spec: dict[Any, Any]) -> str:
    """照反方任务书的格式写一份回答：每个编号都答，spec 里的判违反。"""
    lines: list[str] = []
    wanted = {str(k): v for k, v in spec.items()}
    for item_id in ctx.required_ids:
        answer: dict[str, Any] = {"id": item_id, "verdict": "守住", "checked": ["目的"]}
        if item_id in ctx.rule_bodies:
            answer["rule_quote"] = ctx.rule_bodies[item_id]
        if item_id in wanted:
            answer["verdict"] = "违反"
            what = wanted[item_id]
            if isinstance(what, dict):
                answer.update(what)
            else:
                answer.pop("checked")
                answer["plan_quotes"] = [what] if isinstance(what, str) else list(what)
        lines.append("RULE_ANSWER " + json.dumps(answer, ensure_ascii=False))
    return "\n".join(lines)


class Flow:
    """一份计划的送审流程：真的走送审入口、冻结副本、判定和写库，只有模型是假的。"""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        for cmd in (
            ["git", "init", "-q", "-b", "main"],
            ["git", "config", "user.email", "t@example.com"],
            ["git", "config", "user.name", "T"],
        ):
            subprocess.run(cmd, cwd=self.repo, check=True)
        self.plan = self.repo / REL
        self.plan.parent.mkdir(parents=True)
        self.write(_plan_text())
        subprocess.run(["git", "add", REL], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "plan"], cwd=self.repo, check=True)

        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
        os.chmod(cfg_path, 0o600)
        monkeypatch.delenv("AGENT_BROKER_DESIGN_PRINCIPLES", raising=False)
        self.svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")
        self.db = self.svc.db
        self.db.set_plan_gate_settings(enabled=True, review_scheme="triple")
        monkeypatch.setattr(self.svc, "refresh_quotas", lambda *a, **kw: {"refreshed": [], "skipped": True})

        self.book = _book()
        self.specs: dict[str, Any] = {}
        self.ran: list[str] = []
        self.during_review: Any = None
        monkeypatch.setattr(ptr, "_load_rule_book", lambda service: self.book)
        monkeypatch.setattr(ptr, "route_lanes", self._route)
        monkeypatch.setattr(ptr, "run_lanes", self._run_lanes)

    # --- 假的分路和假的三路 ---

    def _route(self, config: Any, state: Any, role: str, **kw: Any) -> Any:
        tried = kw.get("tried_workers") or {}
        picks = {
            lane: WORKERS[lane]
            for lane in kw.get("missing") or []
            if not tried.get(lane) and self.specs.get(lane) != "ABSENT"
        }
        return SimpleNamespace(picked_workers=picks)

    def _run_lanes(
        self,
        service: Any,
        ctx: Any,
        config: Any,
        picks: dict[str, str],
        plan_copy: Path,
        lane_context: pl.ReviewContext | None = None,
    ) -> dict[str, Any]:
        assert lane_context is not None
        outcomes: dict[str, Any] = {}
        for lane, worker_id in picks.items():
            self.ran.append(lane)
            worker = config.workers[worker_id]
            family = canonical_model_family(worker.model)
            child_id = service.db.add_lane_child(
                ctx.task_id,
                ctx.turn_id,
                lane=lane,
                worker_id=worker_id,
                prompt="假的任务书",
                review_id=ctx.review_id,
                model_family=family,
                model=worker.model,
            )
            spec = self.specs.get(lane)
            if spec == "FAIL":
                service.db.update_lane_status(ctx.review_id, lane, "failed", result={})
                outcomes[lane] = ptr.LaneOutcome(
                    lane=lane,
                    worker_id=worker_id,
                    model_family=family,
                    model=worker.model,
                    child_task_id=child_id,
                    status="failed",
                    valid=False,
                    reason="这一路没跑成（timeout）",
                    error_code="timeout",
                )
                continue
            if isinstance(spec, str):
                reply = spec
            elif lane == "adversary":
                reply = _adversary_reply(lane_context, spec or {})
            else:
                reply = _forward_reply(lane_context, lane, spec or {})
            service.db.save_lane_turn(
                review_id=ctx.review_id, task_id=child_id, turn_id=1, lane=lane, reply_text=reply
            )
            check = ptr.lane_answer_check(service, ctx, lane, child_id, lane_context)
            assert check is not None
            assert check.ok, (lane, check.reasons_zh())
            service.db.update_lane_status(
                ctx.review_id,
                lane,
                "valid",
                result={
                    "taskbook_version": ctx.taskbook_version,
                    "child_task_id": child_id,
                    "worker_id": worker_id,
                    "model_family": family,
                    "model": worker.model,
                    "reply_text": reply,
                },
            )
            outcomes[lane] = ptr.LaneOutcome(
                lane=lane,
                worker_id=worker_id,
                model_family=family,
                model=worker.model,
                child_task_id=child_id,
                status="completed",
                valid=True,
                reply_text=reply,
            )
        if self.during_review is not None:
            self.during_review()
        return outcomes

    # --- 用例里用的动作 ---

    def write(self, text: str) -> None:
        self.plan.write_text(text, encoding="utf-8")

    def submit(
        self,
        part: int = 1,
        *,
        f1: Any = None,
        f2: Any = None,
        adv: Any = None,
        prompt: str = "请审这份计划。",
    ) -> dict[str, Any]:
        """送审一轮。f1／f2／adv 是三路各自的回答；不给就是「没有问题」。"""
        self.specs = {"forward1": f1, "forward2": f2, "adversary": adv}
        self.ran = []
        task = self.svc.create_task(
            role="plan_review", prompt=prompt, workdir=str(self.repo), plan_path=REL, plan_part=part
        )
        self.svc.run_turn(task["task_id"], 1)
        row = self.db.get_plan_review(task["task_id"], 1)
        assert row is not None
        row = dict(row)
        row["task_id"] = task["task_id"]
        return row

    def row(self, review: dict[str, Any]) -> dict[str, Any]:
        got = self.db.get_plan_review(review["task_id"], 1)
        assert got is not None
        return dict(got)

    def findings(self, review: dict[str, Any], **where: Any) -> list[dict[str, Any]]:
        with self.db.readonly() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM plan_findings WHERE review_id=? ORDER BY id", (int(review["id"]),)
                ).fetchall()
            ]
        return [r for r in rows if all(r.get(k) == v for k, v in where.items())]

    def one(self, review: dict[str, Any], **where: Any) -> dict[str, Any]:
        rows = self.findings(review, **where)
        assert len(rows) == 1, rows
        return rows[0]

    def finding(self, finding_id: int) -> dict[str, Any]:
        with self.db.readonly() as conn:
            row = conn.execute("SELECT * FROM plan_findings WHERE id=?", (finding_id,)).fetchone()
        assert row is not None
        return dict(row)

    def object(
        self,
        finding_id: int,
        *,
        status: str = prv.OBJECTION_STATUS_PENDING,
        user_decision: str | None = None,
        counted_side: str | None = None,
        review_model: str | None = None,
        review_verdict: str | None = None,
        finding_status: str | None = None,
    ) -> int:
        """T13 的活还没做：直接往库里摆出一条异议和它的状态。"""
        if finding_status is None:
            finding_status = (
                ps.FINDING_STATUS_OPEN
                if status == prv.OBJECTION_STATUS_SETTLED
                else ps.FINDING_STATUS_TO_USER
            )
        ts = time.time()
        with self.db.immediate() as conn:
            cur = conn.execute(
                "INSERT INTO plan_objections(finding_id, status, author_reason, review_model,"
                " review_verdict, user_decision, counted_side, created_at)"
                " VALUES (?, ?, '作者不同意这一条。', ?, ?, ?, ?, ?)",
                (finding_id, status, review_model, review_verdict, user_decision, counted_side, ts),
            )
            conn.execute(
                "UPDATE plan_findings SET status=?, updated_at=? WHERE id=?",
                (finding_status, ts, finding_id),
            )
        return int(cur.lastrowid or 0)

    def objection(self, objection_id: int) -> dict[str, Any]:
        with self.db.readonly() as conn:
            row = conn.execute("SELECT * FROM plan_objections WHERE id=?", (objection_id,)).fetchone()
        assert row is not None
        return dict(row)

    def waive_attempt(self, finding_id: int, check_result: str) -> None:
        """T14 的活还没做：直接往库里写一条原话放行的记录。"""
        with self.db.immediate() as conn:
            conn.execute(
                "INSERT INTO user_quotes(purpose, plan_repo_root, plan_rel_path, plan_part, finding_id,"
                " quote, check_result, created_at) VALUES ('waive', ?, ?, 1, ?, '这一条不算违反', ?, ?)",
                (str(self.repo), REL, finding_id, check_result, time.time()),
            )

    def settle_author_side(self, finding_id: int, **kw: Any) -> list[int]:
        return ptr.mark_same_place(self.db, finding_id, ps.FINDING_STATUS_SETTLED, **kw)

    def judge(self, review: dict[str, Any]) -> pl.RoundJudgment:
        return ptr.judge_review(self.svc, int(review["id"]))

    def verdict(self, review: dict[str, Any], finding_id: int) -> pl.FindingJudgment:
        for item in self.judge(review).items:
            if item.finding_id == finding_id:
                return item
        raise AssertionError(f"判定里没有第 {finding_id} 条")

    def rejudge(self, part: int = 1) -> dict[str, Any]:
        return ptr.rejudge_latest_round(self.svc, str(self.repo.resolve()), REL, part)

    def pass_part1(self) -> dict[str, Any]:
        row = self.submit(1)
        assert row["status"] == "converged", row["reason"]
        return row


@pytest.fixture
def flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Flow:
    return Flow(tmp_path, monkeypatch)


def _p1(quote: str, what: str = "这一步照写的顺序做会出错") -> dict[str, Any]:
    return {
        "level": "P1",
        "plan_quotes": [quote],
        "what": what,
        "trigger": "先做了后一步，前一步要的东西还没有，流程就停在半路。",
        "effect": "计划照着做做不完",
    }


def _passed(row: dict[str, Any]) -> bool:
    return row["status"] == "converged" and int(row["converged"]) == 1


# ---------------------------------------------------------------------------
# 表的第 1 行：不必改的，不管什么状态都不挡
# ---------------------------------------------------------------------------


def test_p2_does_not_block(flow: Flow) -> None:
    row = flow.submit(f1={"findings": [{"level": "P2", "plan_quotes": [S_BAD], "what": "措辞可以再顺一点"}]})
    assert _passed(row), row["reason"]
    finding = flow.one(row, kind="P2")
    assert finding["must_fix"] == 0
    assert finding["status"] == ps.FINDING_STATUS_OPEN
    assert finding["source"] == "forward1"
    item = flow.verdict(row, finding["id"])
    assert item.row == pl.ROW_NOT_MUST_FIX and not item.blocks
    # 不管它现在是什么状态都不挡：交使用者、有异议待定也一样。
    flow.object(finding["id"], status=prv.OBJECTION_STATUS_TO_USER)
    item = flow.verdict(row, finding["id"])
    assert item.row == pl.ROW_NOT_MUST_FIX and not item.blocks


def test_not_must_fix_violation_does_not_block(flow: Flow) -> None:
    """违反了要不要改照规则库那张表：第 60 条标了不必改，判违反也不挡。"""
    row = flow.submit(adv={60: S_BAD})
    assert _passed(row), row["reason"]
    finding = flow.one(row, kind="violation")
    assert finding["rule_id"] == 60
    assert finding["must_fix"] == 0
    assert flow.verdict(row, finding["id"]).row == pl.ROW_NOT_MUST_FIX


def test_impl_question_in_part1_recorded_not_blocking(flow: Flow) -> None:
    row = flow.submit(
        f1={"findings": [{"level": "实现问题", "plan_quotes": [S_THIRD], "what": "验收用的数从哪里取还没说"}]}
    )
    assert _passed(row), row["reason"]
    finding = flow.one(row, kind=pl.KIND_IMPL_QUESTION)
    assert finding["must_fix"] == 0
    assert flow.verdict(row, finding["id"]).row == pl.ROW_NOT_MUST_FIX


# ---------------------------------------------------------------------------
# 第 2、3 行：本轮新报的挡；以前报过、本轮没人重报的不挡
# ---------------------------------------------------------------------------


def test_forward_reported_must_fix_blocks(flow: Flow) -> None:
    row = flow.submit(f1={"findings": [_p1(S_BAD)]})
    assert row["status"] == "not_converged" and row["converged"] == 0
    assert pl.BLOCK_REASON_MUST_FIX in row["reason"]
    assert (row["round_no"], row["counts_round"]) == (1, 1)
    finding = flow.one(row, kind="P1")
    assert finding["must_fix"] == 1 and finding["status"] == ps.FINDING_STATUS_OPEN
    item = flow.verdict(row, finding["id"])
    assert item.row == pl.ROW_NEW_REPORT and item.blocks
    assert item.reason == pl.BLOCK_REASON_MUST_FIX


def test_p1_without_trigger_not_counted(flow: Flow) -> None:
    """正向的 P0、P1 拿不出「怎样一步步发生」的不计入（回答核对那一关没拦住时也一样）。"""
    row = flow.submit()
    check = pl.LaneCheck(
        lane="forward2",
        state=pl.LaneState(lane="forward2"),
        findings={"k": pl.Finding(level="P1", plan_quotes=(S_BAD,), what="说不清怎么发生的问题")},
    )
    rows = ptr.finding_rows_from_check(
        "forward2", check, plan_text=_plan_text(), part=1, book=flow.book
    )
    assert len(rows) == 1
    assert rows[0]["kind"] == "P1" and rows[0]["must_fix"] == 0
    assert _passed(row)


def test_previous_round_must_fix_not_reported_does_not_block(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD})
    assert first["status"] == "not_converged"
    finding = flow.one(first, kind="violation")
    second = flow.submit()
    assert _passed(second), second["reason"]
    item = flow.verdict(second, finding["id"])
    assert item.row == pl.ROW_OLD_NOT_REPORTED and not item.blocks
    assert flow.finding(finding["id"])["status"] == ps.FINDING_STATUS_OPEN


# ---------------------------------------------------------------------------
# 第 4、5 行：异议还没定
# ---------------------------------------------------------------------------


def test_pending_checker_objection_blocks(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD})
    finding = flow.one(first, kind="violation")
    flow.object(finding["id"], status=prv.OBJECTION_STATUS_PENDING)
    second = flow.submit()
    assert second["status"] == "not_converged"
    assert pl.BLOCK_REASON_OBJECTION in second["reason"]
    item = flow.verdict(second, finding["id"])
    assert item.row == pl.ROW_OBJ_PENDING_CHECK and item.blocks
    assert item.status == ps.FINDING_STATUS_TO_USER


def test_recheck_not_run_keeps_objection_pending(flow: Flow) -> None:
    """复核派出去但没跑成：异议停在「待核对」，还挡着；重算这一轮也不会通过。"""
    first = flow.submit(adv={57: S_BAD})
    finding = flow.one(first, kind="violation")
    oid = flow.object(finding["id"], status=prv.OBJECTION_STATUS_PENDING, review_model="glm")
    result = flow.rejudge()
    assert result["rejudged"] is True and result["passed"] is False
    assert pl.BLOCK_REASON_OBJECTION in flow.row(first)["reason"]
    assert flow.row(first)["status"] == "not_converged"
    assert flow.objection(oid)["status"] == prv.OBJECTION_STATUS_PENDING


def test_pending_user_objection_blocks(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD})
    finding = flow.one(first, kind="violation")
    flow.object(finding["id"], status=prv.OBJECTION_STATUS_TO_USER)
    second = flow.submit()
    assert second["status"] == "not_converged"
    assert pl.BLOCK_REASON_OBJECTION in second["reason"]
    assert flow.verdict(second, finding["id"]).row == pl.ROW_OBJ_PENDING_USER


def test_round_not_passed_while_objection_pending(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD})
    finding = flow.one(first, kind="violation")
    flow.object(finding["id"], status=prv.OBJECTION_STATUS_TO_USER)
    second = flow.submit()
    # 第 2 轮没人再报它，仍判没通过；轮次照计；送审照常收（三路都跑了）。
    assert flow.findings(second, kind="violation") == []
    assert second["status"] == "not_converged"
    assert pl.BLOCK_REASON_OBJECTION in second["reason"]
    assert (second["round_no"], second["counts_round"]) == (2, 1)
    assert sorted(flow.ran) == ["adversary", "forward1", "forward2"]


def test_p1_objection_pending_next_round_not_reported_still_blocks(flow: Flow) -> None:
    first = flow.submit(f1={"findings": [_p1(S_BAD)]})
    finding = flow.one(first, kind="P1")
    flow.object(finding["id"], status=prv.OBJECTION_STATUS_TO_USER)
    second = flow.submit()
    assert second["status"] == "not_converged"
    assert pl.BLOCK_REASON_OBJECTION in second["reason"]
    assert (second["round_no"], second["counts_round"]) == (2, 1)
    assert sorted(flow.ran) == ["adversary", "forward1", "forward2"]


# ---------------------------------------------------------------------------
# 第 6–9 行：审第 1 部分，使用者定了
# ---------------------------------------------------------------------------


def test_reviewer_upheld_objection_requires_fix(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD})
    finding = flow.one(first, kind="violation")
    flow.object(
        finding["id"], status=prv.OBJECTION_STATUS_SETTLED, user_decision=pl.USER_DECISION_REVIEWER
    )
    # 没改再送审，哪怕没人重报，也不算通过。
    second = flow.submit()
    assert second["status"] == "not_converged"
    assert pl.BLOCK_REASON_REJECTED in second["reason"]
    item = flow.verdict(second, finding["id"])
    assert item.row == pl.ROW_USER_REVIEWER and item.blocks and item.rejected
    assert item.status == ps.FINDING_STATUS_OPEN
    # 改掉它引的那一句再送审，才算通过。
    flow.write(_plan_text(purpose=(S_BAD_CHANGED, S_THIRD)))
    third = flow.submit()
    assert _passed(third), third["reason"]
    assert not flow.verdict(third, finding["id"]).blocks


def test_missing_finding_fixed_by_adding_content(flow: Flow) -> None:
    first = flow.submit(adv={57: {"missing": "没写做完以后谁来验收", "checked": ["目的"]}})
    finding = flow.one(first, kind="violation")
    assert finding["missing_content"] == "没写做完以后谁来验收"
    assert pt.parse_place(finding["locator"])["kind"] == "missing"
    flow.object(
        finding["id"], status=prv.OBJECTION_STATUS_SETTLED, user_decision=pl.USER_DECISION_REVIEWER
    )
    result = flow.rejudge()
    assert result["passed"] is False
    assert pl.BLOCK_REASON_REJECTED in flow.row(first)["reason"]
    # 作者把那部分内容补上就算改掉，再送审按新报的行算。
    flow.write(_plan_text(purpose=(S_BAD, S_THIRD, "做完以后由提需求的人照清单逐条验收。")))
    second = flow.submit()
    assert _passed(second), second["reason"]


def test_user_upheld_author_side_does_not_block(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD})
    finding = flow.one(first, kind="violation")
    flow.object(
        finding["id"], status=prv.OBJECTION_STATUS_SETTLED, user_decision=pl.USER_DECISION_AUTHOR
    )
    flow.settle_author_side(finding["id"])
    assert flow.finding(finding["id"])["status"] == ps.FINDING_STATUS_SETTLED
    second = flow.submit(adv={57: S_BAD})
    assert _passed(second), second["reason"]
    item = flow.verdict(second, finding["id"])
    assert item.row == pl.ROW_USER_AUTHOR and not item.blocks


def test_rule_gap_counted_as_author_side_does_not_block(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD})
    finding = flow.one(first, kind="violation")
    flow.object(
        finding["id"],
        status=prv.OBJECTION_STATUS_SETTLED,
        user_decision=pl.USER_DECISION_RULE_GAP,
        counted_side=pl.COUNTED_SIDE_AUTHOR,
    )
    flow.settle_author_side(finding["id"])
    second = flow.submit(adv={57: S_BAD})
    assert _passed(second), second["reason"]
    assert flow.verdict(second, finding["id"]).row == pl.ROW_GAP_AUTHOR


def test_rule_gap_counted_as_reviewer_side_blocks_until_fixed(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD})
    finding = flow.one(first, kind="violation")
    flow.object(
        finding["id"],
        status=prv.OBJECTION_STATUS_SETTLED,
        user_decision=pl.USER_DECISION_RULE_GAP,
        counted_side=pl.COUNTED_SIDE_REVIEWER,
    )
    second = flow.submit()
    assert second["status"] == "not_converged"
    assert pl.BLOCK_REASON_MUST_FIX in second["reason"]
    assert pl.BLOCK_REASON_REJECTED not in second["reason"]
    item = flow.verdict(second, finding["id"])
    # 这一条不算驳回过，作者还可以再提。
    assert item.row == pl.ROW_GAP_REVIEWER and item.blocks and not item.rejected
    flow.write(_plan_text(purpose=(S_BAD_CHANGED, S_THIRD)))
    third = flow.submit()
    assert _passed(third), third["reason"]


# ---------------------------------------------------------------------------
# 第 10–13 行：审第 2 部分，核对定了
# ---------------------------------------------------------------------------


def _part2_objection(flow: Flow, verdict: str | None, model: str | None = "glm") -> tuple[dict, dict]:
    flow.pass_part1()
    first = flow.submit(2, adv={57: S2_BAD})
    assert first["status"] == "not_converged", first["reason"]
    finding = flow.one(first, kind="violation")
    flow.object(
        finding["id"],
        status=prv.OBJECTION_STATUS_SETTLED,
        review_model=model,
        review_verdict=verdict,
    )
    return first, finding


def test_part2_checker_disagrees_objection_settled(flow: Flow) -> None:
    _first, finding = _part2_objection(flow, pl.RECHECK_DISAGREE)
    flow.settle_author_side(finding["id"])
    second = flow.submit(2, adv={57: S2_BAD})
    assert _passed(second), second["reason"]
    assert flow.verdict(second, finding["id"]).row == pl.ROW_P2_DISAGREE


def _assert_part2_blocks_until_fixed(flow: Flow, finding: dict, row_name: str, reason: str, rejected: bool) -> None:
    second = flow.submit(2)
    assert second["status"] == "not_converged"
    assert reason in second["reason"]
    item = flow.verdict(second, finding["id"])
    assert item.row == row_name and item.blocks and item.rejected is rejected
    assert item.status == ps.FINDING_STATUS_OPEN
    flow.write(_plan_text(part2=(S2_OTHER, S2_BAD_CHANGED)))
    third = flow.submit(2)
    assert _passed(third), third["reason"]


def test_part2_checker_agrees_objection_blocks_until_fixed(flow: Flow) -> None:
    _first, finding = _part2_objection(flow, pl.RECHECK_AGREE)
    _assert_part2_blocks_until_fixed(flow, finding, pl.ROW_P2_AGREE, pl.BLOCK_REASON_REJECTED, True)


def test_part2_checker_unsure_objection_blocks_until_fixed(flow: Flow) -> None:
    _first, finding = _part2_objection(flow, pl.RECHECK_UNSURE)
    _assert_part2_blocks_until_fixed(flow, finding, pl.ROW_P2_UNSURE, pl.BLOCK_REASON_REJECTED, True)


def test_part2_no_checker_model_objection_blocks_until_fixed(flow: Flow) -> None:
    _first, finding = _part2_objection(flow, None, model=None)
    # 没核对过的这条不算驳回过，以后可以再提。
    _assert_part2_blocks_until_fixed(flow, finding, pl.ROW_P2_NO_CHECKER, pl.BLOCK_REASON_MUST_FIX, False)


# ---------------------------------------------------------------------------
# 第 14、15 行：原话放行
# ---------------------------------------------------------------------------


def test_waive_confirmed_released_does_not_block(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD})
    finding = flow.one(first, kind="violation")
    oid = flow.object(finding["id"], status=prv.OBJECTION_STATUS_TO_USER)
    flow.waive_attempt(finding["id"], "通过")
    ptr.mark_same_place(flow.db, finding["id"], ps.FINDING_STATUS_WAIVED)
    assert flow.finding(finding["id"])["status"] == ps.FINDING_STATUS_WAIVED
    # 它上面还挂着的待定异议收成「已定」。
    assert flow.objection(oid)["status"] == prv.OBJECTION_STATUS_SETTLED
    second = flow.submit(adv={57: S_BAD})
    assert _passed(second), second["reason"]
    assert flow.verdict(second, finding["id"]).row == pl.ROW_WAIVED
    assert flow.one(second, kind="violation")["status"] == ps.FINDING_STATUS_WAIVED


def test_waive_not_confirmed_keeps_blocking(flow: Flow) -> None:
    """放行没核对上：意见保留原来的状态，挡不挡照原来那一行算。"""
    first = flow.submit(
        adv={57: S_BAD},
        f1={"rules": {68: S_OTHER}},
        f2={"findings": [_p1(S_THIRD)]},
    )
    plain = flow.one(first, source="adversary", kind="violation")
    pending = flow.one(first, source="forward1", kind="violation")
    rejected = flow.one(first, source="forward2", kind="P1")
    flow.object(pending["id"], status=prv.OBJECTION_STATUS_TO_USER)
    flow.object(
        rejected["id"], status=prv.OBJECTION_STATUS_SETTLED, user_decision=pl.USER_DECISION_REVIEWER
    )
    for row in (plain, pending, rejected):
        flow.waive_attempt(row["id"], "没通过")
    expected = {
        plain["id"]: (pl.ROW_NEW_REPORT, pl.BLOCK_REASON_MUST_FIX),
        pending["id"]: (pl.ROW_OBJ_PENDING_USER, pl.BLOCK_REASON_OBJECTION),
        rejected["id"]: (pl.ROW_USER_REVIEWER, pl.BLOCK_REASON_REJECTED),
    }
    for finding_id, (base_row, reason) in expected.items():
        item = flow.verdict(first, finding_id)
        assert item.row == pl.ROW_WAIVE_NOT_CONFIRMED
        assert item.base_row == base_row
        assert item.blocks and item.reason == reason
    assert flow.finding(plain["id"])["status"] == ps.FINDING_STATUS_OPEN
    result = flow.rejudge()
    assert result["passed"] is False
    for reason in (pl.BLOCK_REASON_MUST_FIX, pl.BLOCK_REASON_OBJECTION, pl.BLOCK_REASON_REJECTED):
        assert reason in flow.row(first)["reason"]


# ---------------------------------------------------------------------------
# 第 16、17 行：已定或已放行以后，那一处改没改
# ---------------------------------------------------------------------------


def _settled_violation(flow: Flow, **kw: Any) -> dict[str, Any]:
    first = flow.submit(adv={57: S_BAD})
    finding = flow.one(first, kind="violation")
    flow.object(
        finding["id"], status=prv.OBJECTION_STATUS_SETTLED, user_decision=pl.USER_DECISION_AUTHOR
    )
    flow.settle_author_side(finding["id"], **kw)
    return finding


def test_settled_finding_after_quote_changed_counts_as_new(flow: Flow) -> None:
    finding = _settled_violation(flow)
    flow.write(_plan_text(purpose=(S_BAD_CHANGED, S_THIRD)))
    second = flow.submit(adv={57: S_BAD_CHANGED})
    assert second["status"] == "not_converged"
    assert pl.BLOCK_REASON_MUST_FIX in second["reason"]
    assert flow.one(second, kind="violation")["status"] == ps.FINDING_STATUS_OPEN
    old = flow.verdict(second, finding["id"])
    assert old.row == pl.ROW_PLACE_CHANGED and old.status == ps.FINDING_STATUS_OPEN and not old.blocks
    # 这一轮没人重新报出来就不挡。
    third = flow.submit()
    assert _passed(third), third["reason"]


def test_settled_finding_after_quote_moved_to_other_section_counts_as_new(flow: Flow) -> None:
    finding = _settled_violation(flow)
    flow.write(_plan_text(purpose=(S_THIRD,), direction=(S_OTHER, S_BAD)))
    second = flow.submit(adv={57: S_BAD})
    assert second["status"] == "not_converged"
    assert pl.BLOCK_REASON_MUST_FIX in second["reason"]
    assert flow.verdict(second, finding["id"]).row == pl.ROW_PLACE_CHANGED
    third = flow.submit()
    assert _passed(third), third["reason"]


def _settled_p0(flow: Flow) -> dict[str, Any]:
    p0 = dict(_p1(S_BAD), level="P0")
    first = flow.submit(f1={"findings": [p0]})
    assert first["status"] == "not_converged"
    finding = flow.one(first, kind="P0")
    assert finding["rule_id"] is None
    flow.object(
        finding["id"], status=prv.OBJECTION_STATUS_SETTLED, user_decision=pl.USER_DECISION_AUTHOR
    )
    flow.settle_author_side(finding["id"])
    return finding


def test_settled_p0_without_rule_id_moved_to_other_section_counts_as_new(flow: Flow) -> None:
    _settled_p0(flow)
    flow.write(_plan_text(purpose=(S_THIRD,), direction=(S_OTHER, S_BAD)))
    second = flow.submit(f2={"findings": [dict(_p1(S_BAD), level="P0")]})
    assert second["status"] == "not_converged"
    assert pl.BLOCK_REASON_MUST_FIX in second["reason"]
    assert flow.one(second, kind="P0")["status"] == ps.FINDING_STATUS_OPEN


def test_settled_finding_requoted_same_quote_not_counted(flow: Flow) -> None:
    finding = _settled_violation(flow)
    second = flow.submit(adv={57: S_BAD}, f1={"rules": {57: S_BAD}})
    assert _passed(second), second["reason"]
    again = flow.findings(second, kind="violation")
    assert len(again) == 2
    for row in again:
        assert row["status"] == ps.FINDING_STATUS_SETTLED
        item = flow.verdict(second, row["id"])
        assert item.row == pl.ROW_REQUOTED and not item.blocks
    assert flow.finding(finding["id"])["status"] == ps.FINDING_STATUS_SETTLED


def test_same_place_when_quote_is_substring_in_same_section(flow: Flow) -> None:
    """这一轮引半句、下一轮引整句：一句包含另一句，只在同一小节里算同一处。"""
    _settled_violation(flow)
    second = flow.submit(adv={57: S_BAD[:12]})
    assert _passed(second), second["reason"]
    assert flow.one(second, kind="violation")["status"] == ps.FINDING_STATUS_SETTLED


def test_rule_68_finding_treated_as_settled(flow: Flow) -> None:
    """使用者认的是第 68 条的意思：规则正文照这个意思改清楚以后，再报还是按已定处理。"""
    first = flow.submit(adv={68: S_BAD})
    finding = flow.one(first, kind="violation")
    flow.object(
        finding["id"], status=prv.OBJECTION_STATUS_SETTLED, user_decision=pl.USER_DECISION_AUTHOR
    )
    flow.settle_author_side(finding["id"], binding=pl.BINDING_MEANING)
    flow.book = _book({**RULES, 68: RULES[68] + "这一条只管代码里出错之后怎么处理。"}, commit="c2")
    second = flow.submit(adv={68: S_BAD})
    assert _passed(second), second["reason"]
    assert flow.one(second, kind="violation")["status"] == ps.FINDING_STATUS_SETTLED
    # 认规则的意思的：计划这一段的文字改了也一样继续有效（同一小节里再报）。
    flow.write(_plan_text(purpose=(S_BAD_CHANGED, S_THIRD)))
    third = flow.submit(adv={68: S_BAD_CHANGED})
    assert _passed(third), third["reason"]


def test_settled_p0_without_rule_id_same_quote_and_section_not_counted(flow: Flow) -> None:
    _settled_p0(flow)
    before = len(flow.db.list_plan_notices())
    second = flow.submit(f2={"findings": [dict(_p1(S_BAD, what="换了个说法的同一个问题"), level="P0")]})
    assert _passed(second), second["reason"]
    again = flow.one(second, kind="P0")
    assert again["status"] == ps.FINDING_STATUS_SETTLED
    assert flow.verdict(second, again["id"]).row == pl.ROW_REQUOTED
    notices = flow.db.list_plan_notices()
    assert len(notices) == before + 1
    assert "沿用" in notices[0]["body"] and str(again["id"]) in notices[0]["body"]


def test_settled_p1_not_counted_as_blocking(flow: Flow) -> None:
    first = flow.submit(f1={"findings": [_p1(S_BAD)]})
    finding = flow.one(first, kind="P1")
    flow.object(
        finding["id"], status=prv.OBJECTION_STATUS_SETTLED, user_decision=pl.USER_DECISION_AUTHOR
    )
    flow.settle_author_side(finding["id"])
    second = flow.submit(f1={"findings": [_p1(S_BAD)]})
    assert _passed(second), second["reason"]


# ---------------------------------------------------------------------------
# 第 18、19 行：规则正文改了、绑规则意思的结论
# ---------------------------------------------------------------------------


def test_rule_text_changed_requires_reconfirmation_blocks_as_new(flow: Flow) -> None:
    finding = _settled_violation(flow)
    assert flow.finding(finding["id"])["rule_body_hash"] == flow.book.rules[57].body_hash
    flow.book = _book({**RULES, 57: RULES[57] + "数字和单位也要写清楚。"}, commit="c2")
    second = flow.submit(adv={57: S_BAD})
    assert second["status"] == "not_converged"
    assert pl.BLOCK_REASON_MUST_FIX in second["reason"]
    assert flow.one(second, kind="violation")["status"] == ps.FINDING_STATUS_OPEN
    old = flow.verdict(second, finding["id"])
    assert old.row == pl.ROW_RULE_TEXT_CHANGED and old.status == ps.FINDING_STATUS_OPEN
    # 这一轮没人重新报出来就不挡。
    third = flow.submit()
    assert _passed(third), third["reason"]
    # 重新确认（把结论绑到现在的正文上）以后，又按已定算。
    ptr.mark_same_place(
        flow.db,
        finding["id"],
        ps.FINDING_STATUS_SETTLED,
        rule_body_hash=flow.book.rules[57].body_hash,
    )
    fourth = flow.submit(adv={57: S_BAD})
    assert _passed(fourth), fourth["reason"]


def test_meaning_binding_voided_by_rule_renumber(flow: Flow) -> None:
    first = flow.submit(adv={68: S_BAD})
    finding = flow.one(first, kind="violation")
    flow.object(
        finding["id"], status=prv.OBJECTION_STATUS_SETTLED, user_decision=pl.USER_DECISION_AUTHOR
    )
    flow.settle_author_side(finding["id"], binding=pl.BINDING_MEANING)
    # 规则换号：第 68 条没了，同样的要求拿了新号 468。
    renumbered = {57: RULES[57], 60: RULES[60], 468: RULES[68]}
    flow.book = _book(renumbered, commit="c2")
    second = flow.submit(adv={468: S_BAD})
    assert second["status"] == "not_converged"
    assert pl.BLOCK_REASON_MUST_FIX in second["reason"]
    old = flow.verdict(second, finding["id"])
    assert old.row == pl.ROW_MEANING_VOIDED and old.status == ps.FINDING_STATUS_OPEN


def test_meaning_binding_voided_when_marked_for_reconfirmation(flow: Flow) -> None:
    """意思本身可能变了：标了「要重新确认」的结论不算已定。"""
    first = flow.submit(adv={68: S_BAD})
    finding = flow.one(first, kind="violation")
    flow.settle_author_side(finding["id"], binding=pl.BINDING_MEANING)
    with flow.db.immediate() as conn:
        conn.execute("UPDATE plan_findings SET needs_reconfirm=1 WHERE id=?", (finding["id"],))
    second = flow.submit(adv={68: S_BAD})
    assert second["status"] == "not_converged"
    assert flow.verdict(second, finding["id"]).row == pl.ROW_MEANING_VOIDED


# ---------------------------------------------------------------------------
# 表后第 1 条：什么时候重算已有的一轮
# ---------------------------------------------------------------------------


def test_rejudge_same_round_after_upheld_objection(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD})
    finding = flow.one(first, kind="violation")
    flow.object(
        finding["id"], status=prv.OBJECTION_STATUS_SETTLED, user_decision=pl.USER_DECISION_AUTHOR
    )
    flow.settle_author_side(finding["id"])
    flow.ran = []
    result = flow.rejudge()
    assert result["rejudged"] is True and result["passed"] is True
    row = flow.row(first)
    assert _passed(row)
    # 不重跑三路、不加轮次。
    assert flow.ran == []
    assert row["round_no"] == 1 and row["counts_round"] == 0
    res = flow.svc.get_result(first["task_id"], 1)
    assert res["plan_review"]["status"] == "converged"
    assert res["summary"]["plan_review"]["converged"] is True
    with flow.db.readonly() as conn:
        state = prv.query_plan_part_state(conn, str(flow.repo.resolve()), REL, 1, plan_path=flow.plan)
    assert state.passed


def test_rejudge_refused_when_file_changed_or_later_round(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD})
    finding = flow.one(first, kind="violation")
    flow.settle_author_side(finding["id"])
    # 文件改过：不重算，结论在下一轮生效。
    flow.write(_plan_text(purpose=(S_BAD, S_THIRD, "作者后来又加了一句别的话进来。")))
    result = flow.rejudge()
    assert result["rejudged"] is False and "改过" in result["reason"]
    assert flow.row(first)["status"] == "not_converged"
    # 后面已经有新一轮：只看最新那一轮，不回头改旧的。
    second = flow.submit(f1={"findings": [_p1(S_THIRD)]})
    assert second["status"] == "not_converged"
    flow.rejudge()
    assert flow.row(first)["status"] == "not_converged"


def test_rejudge_refused_when_round_failed_for_other_reason(flow: Flow) -> None:
    """没通过的理由不只是表里说「挡」的那几种（这里是审核期间文件改过）：不重算。"""
    flow.during_review = lambda: flow.write(_plan_text(purpose=(S_BAD, S_THIRD, "审核的时候加的话。")))
    first = flow.submit(adv={57: S_BAD})
    flow.during_review = None
    flow.write(_plan_text())
    finding = flow.one(first, kind="violation")
    flow.settle_author_side(finding["id"])
    result = flow.rejudge()
    assert result["rejudged"] is False
    assert flow.row(first)["status"] == "not_converged"


def test_needs_user_round_rejudged_after_objection_settled(flow: Flow) -> None:
    for _ in range(2):
        flow.submit(adv={57: S_BAD})
    third = flow.submit(adv={57: S_BAD})
    assert third["status"] == "needs_user"
    finding = flow.one(third, kind="violation")
    flow.object(
        finding["id"], status=prv.OBJECTION_STATUS_SETTLED, user_decision=pl.USER_DECISION_AUTHOR
    )
    flow.settle_author_side(finding["id"])
    flow.ran = []
    result = flow.rejudge()
    assert result["rejudged"] is True and result["passed"] is True
    row = flow.row(third)
    assert _passed(row) and row["round_no"] == 3
    assert flow.ran == []


def _part2_with_impl_question(flow: Flow) -> str:
    part1 = flow.submit(
        f1={"findings": [{"level": "实现问题", "plan_quotes": [S_THIRD], "what": "验收用的数从哪里取还没说"}]},
        f2={"findings": [{"level": "实现问题", "plan_quotes": [S_THIRD], "what": "验收用的数，从哪里取还没说。"}]},
    )
    assert _passed(part1), part1["reason"]
    questions = ptr.impl_questions_for_plan(flow.db, str(flow.repo.resolve()), REL)
    # 两路记下的同一个问题，按归一化后的正文合并成一条。
    assert len(questions) == 1
    return questions[0][0]


def test_rejudge_same_round_after_impl_question_settled(flow: Flow) -> None:
    qid = _part2_with_impl_question(flow)
    first = flow.submit(2, f1={"impl": {qid: ("没解决", "第 2 部分没写数从哪里取", [])}})
    assert first["status"] == "not_converged"
    assert pl.BLOCK_REASON_IMPL in first["reason"]
    check = flow.one(first, kind=pl.KIND_IMPL_CHECK)
    assert check["status"] == pl.FINDING_STATUS_UNSOLVED
    # 复核明确说已经解决（T13 的活，这里直接改库）：这条不再记「没解决」。
    with flow.db.immediate() as conn:
        conn.execute(
            "UPDATE plan_findings SET status=? WHERE id=?", (ps.FINDING_STATUS_SETTLED, check["id"])
        )
    flow.ran = []
    result = flow.rejudge(2)
    assert result["rejudged"] is True and result["passed"] is True
    row = flow.row(first)
    assert _passed(row) and row["round_no"] == 1
    assert flow.ran == []


# ---------------------------------------------------------------------------
# 表后第 2 条：同一处的行一并标
# ---------------------------------------------------------------------------


def test_settled_finding_covers_earlier_rounds_same_place(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD})
    v1 = flow.one(first, kind="violation")
    oid = flow.object(v1["id"], status=prv.OBJECTION_STATUS_TO_USER)
    second = flow.submit(adv={57: S_BAD})
    assert second["status"] == "not_converged"
    v2 = flow.one(second, kind="violation")
    with flow.db.immediate() as conn:
        conn.execute(
            "UPDATE plan_objections SET status=?, user_decision=? WHERE id=?",
            (prv.OBJECTION_STATUS_SETTLED, pl.USER_DECISION_AUTHOR, oid),
        )
    marked = flow.settle_author_side(v1["id"])
    assert set(marked) == {v1["id"], v2["id"]}
    assert flow.finding(v2["id"])["status"] == ps.FINDING_STATUS_SETTLED
    third = flow.submit()
    assert _passed(third), third["reason"]
    res = flow.svc.get_result(second["task_id"], 1)
    assert res["plan_review"]["open_findings"] == []


def test_settled_finding_covers_same_round_other_lane(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD}, f1={"rules": {57: S_BAD}}, f2={"findings": [_p1(S_THIRD)]})
    a = flow.one(first, source="adversary", kind="violation")
    b = flow.one(first, source="forward1", kind="violation")
    other = flow.one(first, kind="P1")
    res = flow.svc.get_result(first["task_id"], 1)
    assert {item["id"] for item in res["plan_review"]["open_findings"]} == {a["id"], b["id"], other["id"]}
    oid = flow.object(b["id"], status=prv.OBJECTION_STATUS_PENDING)
    flow.object(a["id"], status=prv.OBJECTION_STATUS_SETTLED, user_decision=pl.USER_DECISION_AUTHOR)
    marked = flow.settle_author_side(a["id"])
    assert set(marked) == {a["id"], b["id"]}
    assert flow.finding(b["id"])["status"] == ps.FINDING_STATUS_SETTLED
    # 那一行上挂着的待定异议一并收成「已定」。
    assert flow.objection(oid)["status"] == prv.OBJECTION_STATUS_SETTLED
    res = flow.svc.get_result(first["task_id"], 1)
    assert [item["id"] for item in res["plan_review"]["open_findings"]] == [other["id"]]


# ---------------------------------------------------------------------------
# 表后第 3 条：轮次照常计，不拦送审，不设新状态
# ---------------------------------------------------------------------------


def test_objection_does_not_block_round_settlement(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD})
    finding = flow.one(first, kind="violation")
    before = flow.row(first)
    flow.object(finding["id"], status=prv.OBJECTION_STATUS_TO_USER)
    flow.rejudge()
    after = flow.row(first)
    # 这一轮的状态和轮次不因为提异议而变：没通过、计 1 轮。
    assert (after["status"], after["round_no"], after["counts_round"]) == ("not_converged", 1, 1)
    assert (before["status"], before["round_no"], before["counts_round"]) == ("not_converged", 1, 1)
    with flow.db.readonly() as conn:
        state = prv.query_plan_part_state(conn, str(flow.repo.resolve()), REL, 1, plan_path=flow.plan)
    assert state.state == prv.PART_STATE_NOT_PASSED


def test_objection_pending_does_not_block_resubmission(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD}, f1={"findings": [_p1(S_THIRD)]})
    finding = flow.one(first, kind="violation")
    flow.object(finding["id"], status=prv.OBJECTION_STATUS_TO_USER)
    # 作者改别的问题再送：照常收、照常算一轮。
    flow.write(_plan_text(purpose=(S_BAD, "第三句话改过了现在讲清楚了怎么验收。")))
    second = flow.submit()
    assert sorted(flow.ran) == ["adversary", "forward1", "forward2"]
    assert second["status"] == "not_converged"
    assert (second["round_no"], second["counts_round"]) == (2, 1)
    assert second["reason"].count(pl.BLOCK_REASON_OBJECTION) == 1
    assert pl.BLOCK_REASON_MUST_FIX not in second["reason"]


# ---------------------------------------------------------------------------
# 轮次和上限
# ---------------------------------------------------------------------------


def test_missing_lane_never_converges(flow: Flow) -> None:
    row = flow.submit(adv="ABSENT")
    assert row["status"] == "lanes_incomplete" and row["converged"] == 0
    assert "adversary" in row["reason"]
    assert row["counts_round"] == 0 and row["round_no"] is None
    assert flow.findings(row) == []


def test_incomplete_round_not_counted(flow: Flow) -> None:
    flow.submit(f1="FAIL", adv={57: S_BAD})
    rejected = flow.submit(adv={57: S_BAD}, prompt="请审。")
    assert (rejected["status"], rejected["round_no"], rejected["counts_round"]) == ("not_converged", 1, 1)
    # 程序退回的也不算一轮。
    flow.write(_plan_text(purpose=(S_BAD, "这一句里夹了一个文件名 `main.py` 进来。")))
    program = flow.submit()
    assert program["status"] == "precheck_rejected"
    assert program["counts_round"] is None
    flow.write(_plan_text())
    again = flow.submit(adv={57: S_BAD})
    assert (again["status"], again["round_no"]) == ("not_converged", 2)


def test_named_review_not_counted_in_rounds(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD})
    assert first["round_no"] == 1
    with flow.db.immediate() as conn:
        for status in ("advisory", "failed", "cancelled"):
            conn.execute(
                "INSERT INTO turns(task_id, turn_id, prompt, status, created_at)"
                " VALUES (?, ?, '点名单个模型', 'completed', ?)",
                (first["task_id"], 100 + len(status), time.time()),
            )
            conn.execute(
                "INSERT INTO plan_reviews(review_task_id, review_turn_id, plan_repo_root, plan_rel_path,"
                " plan_part, submitted_path, submitted_body_sha256, submitted_has_marker, scheme, status,"
                " created_at) SELECT review_task_id, ?, plan_repo_root, plan_rel_path, plan_part,"
                " submitted_path, submitted_body_sha256, 1, 'triple', ?, created_at FROM plan_reviews"
                " WHERE id=?",
                (100 + len(status), status, first["id"]),
            )
    second = flow.submit(adv={57: S_BAD})
    assert (second["status"], second["round_no"], second["counts_round"]) == ("not_converged", 2, 1)


def test_round_cap_3_and_6(flow: Flow) -> None:
    statuses = [flow.submit(adv={57: S_BAD})["status"] for _ in range(3)]
    assert statuses == ["not_converged", "not_converged", "needs_user"]
    capped = flow.submit(adv={57: S_BAD})
    # 到上限后不再开新一轮：送审入口直接退回，三路没有跑。
    assert capped["status"] == "needs_user" and flow.ran == []
    assert capped["counts_round"] is None


def test_round_cap_6_for_large_scale(flow: Flow) -> None:
    rows = [
        flow.submit(adv={57: S_BAD}, prompt="请审。\n计划规模：大规模\n")
        for _ in range(6)
    ]
    assert [r["status"] for r in rows] == ["not_converged"] * 5 + ["needs_user"]
    assert [r["round_no"] for r in rows] == [1, 2, 3, 4, 5, 6]
    assert {r["plan_scale"] for r in rows} == {ptr.PLAN_SCALE_LARGE}
    assert "6" in rows[-1]["user_notice"]


def test_large_scale_remembered_across_rounds(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD}, prompt="请审。\n计划规模：大规模\n")
    assert first["plan_scale"] == ptr.PLAN_SCALE_LARGE
    rows = [flow.submit(adv={57: S_BAD}) for _ in range(3)]
    # 之后各轮沿用，不用每轮重写：第 3、4 轮还没到上限。
    assert [r["status"] for r in rows] == ["not_converged"] * 3
    assert {r["plan_scale"] for r in rows} == {ptr.PLAN_SCALE_LARGE}


def test_large_scale_added_after_cap_ignored(flow: Flow) -> None:
    rows = [flow.submit(adv={57: S_BAD}) for _ in range(3)]
    assert rows[-1]["status"] == "needs_user"
    assert {r["plan_scale"] for r in rows} == {ptr.PLAN_SCALE_NORMAL}
    large_prompt = "请审。\n计划规模：大规模\n"
    refused = flow.submit(adv={57: S_BAD}, prompt=large_prompt)
    # 到上限后才补写：状态仍是 needs_user，不开新一轮。
    assert refused["status"] == "needs_user" and flow.ran == []
    # 使用者说继续以后多跑一轮；规模仍按常规算，没通过还是停下等使用者。
    with flow.db.immediate() as conn:
        conn.execute(
            "INSERT INTO user_quotes(purpose, plan_repo_root, plan_rel_path, plan_part, quote,"
            " quoted_at, created_at) VALUES ('continue', ?, ?, 1, '继续', ?, ?)",
            (str(flow.repo.resolve()), REL, time.time() + 1, time.time() + 1),
        )
    extra = flow.submit(adv={57: S_BAD}, prompt=large_prompt)
    assert sorted(flow.ran) == ["adversary", "forward1", "forward2"]
    assert (extra["status"], extra["round_no"]) == ("needs_user", 4)
    assert extra["plan_scale"] == ptr.PLAN_SCALE_NORMAL


def test_rounds_reset_after_converged(flow: Flow) -> None:
    assert flow.submit(adv={57: S_BAD})["round_no"] == 1
    assert flow.submit(adv={57: S_BAD})["round_no"] == 2
    passed = flow.submit()
    assert _passed(passed) and passed["counts_round"] == 0
    again = flow.submit(f1={"findings": [_p1(S_THIRD)]})
    assert (again["status"], again["round_no"], again["counts_round"]) == ("not_converged", 1, 1)


def test_reuse_only_from_incomplete_round(flow: Flow) -> None:
    incomplete = flow.submit(adv="ABSENT", f1={"findings": [_p1(S_BAD)]})
    assert incomplete["status"] == "lanes_incomplete"
    # 同一内容重新送审：只从缺路的那条记录沿用有效的路，只跑缺的。
    resumed = flow.submit(f1={"findings": [_p1(S_THIRD)]})
    assert flow.ran == ["adversary"]
    assert resumed["status"] == "not_converged"
    # 沿用的那一路，意见按它当时的回答记进这一轮。
    assert flow.one(resumed, kind="P1")["plan_quote"] == S_BAD
    # 已经判过「没通过」的完整轮次不沿用：三路重新看一遍。
    flow.submit()
    assert sorted(flow.ran) == ["adversary", "forward1", "forward2"]


def test_file_changed_during_review_not_converged(flow: Flow) -> None:
    flow.during_review = lambda: flow.write(_plan_text(purpose=(S_BAD, S_THIRD, "审核的时候加的话。")))
    row = flow.submit()
    assert row["status"] == "not_converged" and row["converged"] == 0
    assert "审核期间" in row["reason"]


# ---------------------------------------------------------------------------
# 审第 2 部分：遗留的实现问题逐条核对
# ---------------------------------------------------------------------------


def test_part2_blocks_on_unsolved_impl_question(flow: Flow) -> None:
    qid = _part2_with_impl_question(flow)
    first = flow.submit(2, f1={"impl": {qid: ("没解决", "第 2 部分没写数从哪里取", [])}})
    assert first["status"] == "not_converged"
    assert pl.BLOCK_REASON_IMPL in first["reason"]
    assert (first["round_no"], first["counts_round"]) == (1, 1)
    second = flow.submit(2, f1={"impl": {qid: ("解决了", "第 2 部分写了从库里取", [S2_OTHER])}})
    assert _passed(second), second["reason"]
    assert flow.one(second, kind=pl.KIND_IMPL_CHECK)["status"] != pl.FINDING_STATUS_UNSOLVED
    # 审第 1 部分时它不挡通过（上面 part1 已经通过），任务书里逐条列出来了。
    ctx = pl.ReviewContext(lane="forward1", part=2, impl_questions=((qid, "验收用的数从哪里取还没说"),))
    brief = pl.build_forward_brief(ctx)
    assert qid in brief and "验收用的数从哪里取还没说" in brief


def test_part2_impl_check_quote_verified(flow: Flow) -> None:
    ctx = pl.ReviewContext(
        lane="forward1",
        part=2,
        plan_text=_plan_text(),
        impl_questions=(("Q1", "验收用的数从哪里取还没说"),),
    )
    result = "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=有"

    def _check(line: str) -> pl.LaneCheck:
        return pl.evaluate_reply(f"{line}\n{result}", ctx, lane="forward1")

    good = _check('IMPL_CHECK {"id":"Q1","state":"解决了","plan_quotes":["%s"],"reason":"写了"}' % S2_OTHER)
    assert good.ok, good.reasons_zh()
    # 引的计划原句对不上：这一条不合格，要补。
    bad_quote = _check('IMPL_CHECK {"id":"Q1","state":"解决了","plan_quotes":["计划里根本没有的一句话"],"reason":"写了"}')
    assert not bad_quote.ok and any("计划原句找不到" in r for r in bad_quote.reasons_zh())
    # 漏答一条：要补。
    missing = _check("")
    assert not missing.ok and any("Q1" in r for r in missing.reasons_zh())
    # 答了清单里没有的编号：不算数。
    unknown = _check('IMPL_CHECK {"id":"Q9","state":"解决了","plan_quotes":[],"reason":"写了"}')
    assert not unknown.ok
    # 另一路正向不用答。
    assert pl.evaluate_reply(result, ctx, lane="forward2").ok


def test_part2_unanswered_impl_question_counts_as_unsolved(flow: Flow) -> None:
    """正向第 1 路没答的实现问题（核对那一关没拦住时）按「没解决」算。"""
    _part2_with_impl_question(flow)
    judged = pl.judge_round(
        pl.JudgeInput(part=2, review_id=1, lanes={}, findings=(), impl_questions=(("Q1", "x"),))
    )
    assert not judged.passed and pl.BLOCK_CODE_IMPL in judged.codes


# ---------------------------------------------------------------------------
# 表里没有对应行的情况：照最保守的（挡）
# ---------------------------------------------------------------------------


def test_cases_without_a_table_row_block(flow: Flow) -> None:
    first = flow.submit(adv={57: S_BAD}, f1={"rules": {68: S_OTHER}})
    gap = flow.one(first, source="adversary", kind="violation")
    odd = flow.one(first, source="forward1", kind="violation")
    # 使用者判「规则没管到或没写清」但没定这次按哪边算；异议「已定」却没有使用者的决定。
    flow.object(gap["id"], status=prv.OBJECTION_STATUS_SETTLED, user_decision=pl.USER_DECISION_RULE_GAP)
    flow.object(odd["id"], status=prv.OBJECTION_STATUS_SETTLED)
    for row in (gap, odd):
        item = flow.verdict(first, row["id"])
        assert item.row == pl.ROW_NONE and item.blocks
        assert item.reason == pl.BLOCK_REASON_MUST_FIX


def test_part2_objection_waiting_for_user_blocks(flow: Flow) -> None:
    """审第 2 部分的异议停在「待使用者定」：表里没有对应行，一律挡。"""
    flow.pass_part1()
    first = flow.submit(2, adv={57: S2_BAD})
    finding = flow.one(first, kind="violation")
    flow.object(finding["id"], status=prv.OBJECTION_STATUS_TO_USER)
    judgment = flow.judge(first)
    item = flow.verdict(first, finding["id"])
    assert not judgment.passed
    assert item.row == pl.ROW_NONE and item.blocks
    assert item.reason == pl.BLOCK_REASON_OBJECTION


def test_unknown_recheck_verdict_or_objection_status_blocks(flow: Flow) -> None:
    """审第 2 部分复核结论认不出、或者异议状态认不出：表里没有对应行，一律挡。"""
    flow.pass_part1()
    first = flow.submit(2, adv={57: S2_BAD}, f1={"rules": {68: S2_OTHER}})
    bad_verdict = flow.one(first, source="adversary", kind="violation")
    bad_status = flow.one(first, source="forward1", kind="violation")
    flow.object(bad_verdict["id"], status=prv.OBJECTION_STATUS_SETTLED, review_verdict="认不出的结论")
    flow.object(bad_status["id"], status="认不出的状态")
    item_v = flow.verdict(first, bad_verdict["id"])
    assert item_v.row == pl.ROW_NONE and item_v.blocks
    assert item_v.reason == pl.BLOCK_REASON_MUST_FIX
    item_s = flow.verdict(first, bad_status["id"])
    assert item_s.row == pl.ROW_NONE and item_s.blocks
    assert item_s.reason == pl.BLOCK_REASON_OBJECTION


def test_unreadable_rule_book_voids_rule_bound_decisions(flow: Flow) -> None:
    """规则库读不到时，绑了规则（无论 text 还是 meaning）的已定／已放行一律不算已定，再报照挡。"""
    first = flow.submit(adv={57: S_BAD}, f1={"rules": {68: S_OTHER}})
    by_text = flow.one(first, source="adversary", kind="violation")
    by_meaning = flow.one(first, source="forward1", kind="violation")
    ptr.mark_same_place(
        flow.db,
        by_text["id"],
        ps.FINDING_STATUS_SETTLED,
        binding=pl.BINDING_TEXT,
        rule_body_hash=flow.book.rules[57].body_hash,
    )
    ptr.mark_same_place(
        flow.db,
        by_meaning["id"],
        ps.FINDING_STATUS_WAIVED,
        binding=pl.BINDING_MEANING,
        rule_body_hash=flow.book.rules[68].body_hash,
    )
    assert flow.judge(first).passed
    # 规则库读不到（book=None）：两条绑了规则的结论都不再算数，照挡。
    unreadable = ptr.judge_review(flow.svc, int(first["id"]), book=None)
    assert not unreadable.passed
    items = {item.finding_id: item for item in unreadable.items}
    assert items[by_text["id"]].row == pl.ROW_RULE_TEXT_CHANGED and items[by_text["id"]].blocks
    assert items[by_meaning["id"]].row == pl.ROW_MEANING_VOIDED and items[by_meaning["id"]].blocks


# ---------------------------------------------------------------------------
# 同一处：送审入口（T9）和判定用同一个函数
# ---------------------------------------------------------------------------


def test_same_place_function_shared_with_precheck(flow: Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    a = pt.quote_place("57", pl.norm(S_BAD), "目的")
    assert pt.same_place(a, pt.quote_place("57", pl.norm(S_BAD), "目的"))
    assert pt.same_place(a, pt.quote_place("57", pl.norm(S_BAD[:10]), "目的"))
    assert not pt.same_place(a, pt.quote_place("57", pl.norm(S_BAD), "方向"))
    assert not pt.same_place(a, pt.quote_place("68", pl.norm(S_BAD), "目的"))
    assert not pt.same_place(a, pt.quote_place("57", pl.norm(S_THIRD), "目的"))
    assert pt.same_place(pt.missing_place("57", "没写验收"), pt.missing_place("57", "没写 验收。"))
    assert not pt.same_place(pt.missing_place("57", "没写验收"), a)
    # 程序退回的按「命中的词 + 所在那一句」：整串一样才是同一处。
    assert pt.same_place("main.py｜这一句", "main.py｜这一句")
    assert not pt.same_place("main.py｜这一句", "main.py｜另一句")

    calls: list[tuple[str, str]] = []
    real = pt.same_place

    def _spy(x: str, y: str) -> bool:
        calls.append((x, y))
        return real(x, y)

    monkeypatch.setattr(pt, "same_place", _spy)
    flow.write(_plan_text(purpose=(S_BAD, "这一句里夹了一个文件名 `main.py` 进来。")))
    rejected = flow.submit()
    assert rejected["status"] == "precheck_rejected"
    hit = flow.one(rejected)
    with flow.db.immediate() as conn:
        conn.execute("UPDATE plan_findings SET status=? WHERE id=?", (ps.FINDING_STATUS_WAIVED, hit["id"]))
    calls.clear()
    with flow.db.readonly() as conn:
        done, why = ps.prior_spot_status(conn, str(flow.repo.resolve()), REL, hit["locator"])
    assert done and why == "已放行"
    assert calls, "送审入口没有用公共的同一处判断"
    calls.clear()
    assert flow.submit()["status"] == "converged"
    assert calls


def test_precheck_decision_void_when_rule_text_changed(flow: Flow) -> None:
    """程序退回的那一处已放行，后来规则正文改了、还没重新确认：不再算已放行。"""
    flow.write(_plan_text(purpose=(S_BAD, "这一句里夹了一个文件名 `main.py` 进来。")))
    rejected = flow.submit()
    hit = flow.one(rejected)
    with flow.db.immediate() as conn:
        conn.execute(
            "UPDATE plan_findings SET status=?, rule_id=57, rule_body_hash='old-hash' WHERE id=?",
            (ps.FINDING_STATUS_WAIVED, hit["id"]),
        )
    with flow.db.readonly() as conn:
        assert ps.prior_spot_status(conn, str(flow.repo.resolve()), REL, hit["locator"])[0]
        done, _why = ps.prior_spot_status(
            conn,
            str(flow.repo.resolve()),
            REL,
            hit["locator"],
            rule_hashes=lambda: {"57": "new-hash"},
        )
    assert not done


# ---------------------------------------------------------------------------
# 结果里多返回的字段、旧列、每种状态的大白话
# ---------------------------------------------------------------------------


def test_get_result_returns_triple_fields(flow: Flow) -> None:
    row = flow.submit(adv={57: S_BAD}, f1={"findings": [_p1(S_THIRD)]})
    review = flow.svc.get_result(row["task_id"], 1)["plan_review"]
    assert review["review_scheme"] == "triple"
    assert {lane["lane"] for lane in review["lane_models"]} == {"forward1", "forward2", "adversary"}
    assert all(lane["model"] and lane["status"] == "valid" for lane in review["lane_models"])
    assert review["round_no"] == 1 and review["counts_round"] is True
    assert review["plan_scale"] == ptr.PLAN_SCALE_NORMAL
    opened = review["open_findings"]
    assert {item["id"] for item in opened} == {f["id"] for f in flow.findings(row)}
    assert all(item["reason"] == pl.BLOCK_REASON_MUST_FIX for item in opened)
    assert review["missing"] and pl.BLOCK_REASON_MUST_FIX in "".join(review["missing"])
    assert review["user_notice"] and "第 1 轮" in review["user_notice"]
    incomplete = flow.submit(f2="FAIL")
    review = flow.svc.get_result(incomplete["task_id"], 1)["plan_review"]
    assert review["status"] == "lanes_incomplete"
    assert any("forward2" in item for item in review["missing"])


def test_old_columns_filled_at_settlement(flow: Flow) -> None:
    row = flow.submit()
    fp = prv.compute_plan_body_fingerprint(flow.plan)
    assert row["submitted_body_sha256"] == fp.sha256
    assert row["submitted_has_marker"] == 1
    assert row["completed_body_sha256"] == fp.sha256
    assert row["completed_has_marker"] == 1
    assert row["part1_sha256"] and row["body_norm_sha256"]


def test_every_status_has_plain_words() -> None:
    statuses = set(prv.VERDICT_REVIEW_STATUSES) | {
        "lanes_incomplete",
        "advisory",
        "pending",
        "failed",
        "cancelled",
    }
    for status in statuses:
        text = ptr.STATUS_EXPLAIN_ZH[status]
        assert text.endswith("。") and len(text) >= 8
        assert not any(ch.isascii() and ch.isalpha() for ch in text), text
    for reason in (pl.BLOCK_REASON_MUST_FIX, pl.BLOCK_REASON_OBJECTION, pl.BLOCK_REASON_REJECTED, pl.BLOCK_REASON_IMPL):
        assert reason


def test_legacy_result_has_no_new_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """开关关着：结果里一个新字段都不多。"""
    flow = Flow(tmp_path, monkeypatch)
    flow.db.set_plan_gate_settings(enabled=False, review_scheme="legacy")
    task = flow.svc.create_task(
        role="plan_review", prompt="请审", workdir=str(flow.repo), plan_path=REL, plan_part=1
    )
    row = flow.svc.ensure_plan_review_before_run(*flow.db.get_task_and_turn(task["task_id"], 1))[0]
    assert row is not None and row.get("scheme") != "triple"
    review = flow.svc.get_result(task["task_id"], 1)["plan_review"]
    assert set(review) == {
        "plan_repo_root",
        "plan_rel_path",
        "plan_part",
        "submitted_path",
        "submitted_body_sha256",
        "submitted_has_marker",
        "completed_body_sha256",
        "completed_has_marker",
        "review_mode",
        "single_lane_reason",
        "status",
        "converged",
        "reason",
        "lanes",
        "created_at",
        "completed_at",
    }
