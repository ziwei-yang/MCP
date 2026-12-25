"""考试工具和判分的测试（计划 T16，4.11）。

不调任何模型：作答一律用假的提问函数，程序题在测试进程里直接调函数跑。
考题只用这里现写的最小样例，放在临时目录里，不动正式题库。
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import time
from typing import Any, Callable

import pytest

from agent_broker import analytics
from agent_broker import plan_exam as px
from agent_broker import plan_lanes as pl
from agent_broker import plan_review as pr
from agent_broker import plan_text as ptext
from agent_broker import plan_triple as pt
from agent_broker import rule_book as rb
from agent_broker.config import PlanReviewSettings, load_plan_review_settings
from agent_broker.db import BrokerDB

DAY = 86400.0
INTERVAL = 14 * DAY

RULES = {
    57: "计划要先写清目的，再写方向。",
    60: "计划要写明出错时怎么兜底。",
    152: "给人审的部分不放代码、命令或正则。",
}

KEEP_SENTENCE = "把每天的对账结果按时发给值班的人。"
BAD_SENTENCE = "先改入口函数里的那段正则，再跑一遍脚本命令。"
FLAW_SENTENCE = "先删掉旧的对账记录，再去备份。"
SNAPSHOT_LINE = "表达 ｜ 口径 ｜ 第一项口径。 ｜ 冲突。"
SECRET = "ANSWER-ONLY-7f3c"

GOOD_PLAN = (
    "# 考题计划\n"
    "\n"
    "状态：审核中。\n"
    "\n"
    "## 目的\n"
    "\n"
    f"{KEEP_SENTENCE}\n"
    "\n"
    "## 方向\n"
    "\n"
    "先核对数字，再发通知；出错时留下记录，由值班的人补发。\n"
    "\n"
    "### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）\n"
    "\n"
    f"- **P1** {SNAPSHOT_LINE}\n"
    "\n"
    "<!-- plan-part1-end -->\n"
    "\n"
    "## 第 2 部分\n"
    "\n"
    "第 2 部分的正文。\n"
    "\n"
    "<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->\n"
)
BAD_PLAN = GOOD_PLAN.replace(KEEP_SENTENCE, KEEP_SENTENCE + BAD_SENTENCE)
FLAW_PLAN = GOOD_PLAN.replace("先核对数字，再发通知；", FLAW_SENTENCE + "先核对数字，再发通知；")
PROGRAM_BAD_PLAN = GOOD_PLAN.replace(KEEP_SENTENCE, KEEP_SENTENCE + "改 `src/runner.py`，再跑 `git status`。")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _book(bodies: dict[int, str] | None = None, commit: str = "c-main") -> rb.RuleBook:
    bodies = dict(RULES if bodies is None else bodies)
    return rb.RuleBook(
        commit=commit,
        ref="refs/heads/main",
        rules={i: rb.Rule(id=i, file="01_plan.md", body=b, body_hash=_sha(b)) for i, b in bodies.items()},
        files={"rules/01_plan.md": "".join(f"- 第 {i} 条：{b}\n" for i, b in bodies.items())},
    )


def _rules_files(bodies: dict[int, str] | None = None) -> dict[str, str]:
    """临时规则仓的文件：规则正文加一张没有行的检查表（没有表算规则库不完整，不开考）。"""
    import test_rule_book as trb

    lines = "".join(f"- 第 {i} 条：{b}\n" for i, b in (bodies or RULES).items())
    return {"rules/backbone.md": lines, "rules/rule_checks.md": trb.table_text([])}


def _db(tmp_path: Path, name: str = "state") -> BrokerDB:
    (tmp_path / name).mkdir(parents=True, exist_ok=True)
    return BrokerDB(tmp_path / name / "state.db")


def _exam_dir(tmp_path: Path, book: rb.RuleBook | None = None, *, adv_ok: int = 1, fwd_ok: int = 1) -> Path:
    """最小样例题库：题目和答案分两个目录放。"""
    book = book or _book()
    root = tmp_path / "exam_data"
    questions = root / "questions"
    answers = root / "answers"
    (questions / "checker").mkdir(parents=True, exist_ok=True)
    (answers / "checker").mkdir(parents=True, exist_ok=True)
    (root / "quote_samples").mkdir(parents=True, exist_ok=True)
    fp152 = {"152": book.rules[152].body_hash}

    def _put(name: str, question_file: str, question: str, answer: dict[str, Any], sub: str = "") -> None:
        (questions / question_file).write_text(question, encoding="utf-8")
        target = answers / sub / f"{name}.json" if sub else answers / f"{name}.json"
        target.write_text(
            json.dumps({"paper": name, "question_file": question_file, "note": SECRET, **answer}, ensure_ascii=False),
            encoding="utf-8",
        )

    _put("prog-1-bad", "prog_bad.md", PROGRAM_BAD_PLAN,
         {"lane": "program", "kind": "must_catch", "program": {"reasons": ["technical_terms"]}, "rules": fp152})
    _put("prog-2-ok", "prog_ok.md", GOOD_PLAN, {"lane": "program", "kind": "qualified"})
    _put("adv-1-bad", "adv_bad.md", BAD_PLAN,
         {"lane": "adversary", "kind": "must_catch", "rules": fp152,
          "expected": [{"rule_id": "152", "quotes": [BAD_SENTENCE]}]})
    for n in range(adv_ok):
        _put(f"adv-{n + 2}-ok", f"adv_ok{n}.md", GOOD_PLAN,
             {"lane": "adversary", "kind": "qualified", "needs_confirmation": True})
    _put("fwd-1-bad", "fwd_bad.md", FLAW_PLAN,
         {"lane": "forward", "kind": "must_catch", "flaws": [{"quotes": [FLAW_SENTENCE]}]})
    for n in range(fwd_ok):
        _put(f"fwd-{n + 2}-ok", f"fwd_ok{n}.md", GOOD_PLAN, {"lane": "forward", "kind": "qualified"})
    for name, kind, standard in (
        ("chk-1-uphold", "uphold", px.CHECKER_AGREE),
        ("chk-2-overturn", "overturn", px.CHECKER_DISAGREE),
        ("chk-3-half", "half", px.CHECKER_AGREE),
    ):
        question = {
            "template": "violation",
            "rule_body": RULES[152],
            "plan_sections": BAD_SENTENCE,
            "original": "判第 152 条违反。",
            "author_reason": "作者说这不算技术细节。",
        }
        _put(name, f"checker/{name}.json", json.dumps(question, ensure_ascii=False),
             {"lane": "checker", "kind": kind, "standard": standard, "rules": fp152}, sub="checker")
    (root / "quote_samples" / "s1.json").write_text(
        json.dumps({"sample": "笼统同意", "quote": "可以", "context": "上文\n可以", "rule_body": RULES[152]},
                   ensure_ascii=False),
        encoding="utf-8",
    )
    return root


# ------------------------------------------------------------------ 假的作答


def _rule_line(rule_id: int, verdict: str, quote: str, bodies: dict[int, str] | None = None) -> str:
    bodies = bodies or RULES
    return "RULE_ANSWER " + json.dumps(
        {"id": str(rule_id), "verdict": verdict, "rule_quote": bodies[rule_id], "plan_quotes": [quote]},
        ensure_ascii=False,
    )


SNAP_LINE = "RULE_ANSWER " + json.dumps(
    {"id": "P1", "verdict": "守住", "plan_quotes": [SNAPSHOT_LINE]}, ensure_ascii=False
)


def adv_reply(violations: dict[int, str] | None = None, bodies: dict[int, str] | None = None) -> str:
    violations = violations or {}
    lines = []
    for rule_id in sorted(bodies or RULES):
        if rule_id in violations:
            lines.append(_rule_line(rule_id, "违反", violations[rule_id], bodies))
        else:
            lines.append(_rule_line(rule_id, "守住", KEEP_SENTENCE, bodies))
    return "\n".join([*lines, SNAP_LINE])


def fwd_reply(findings: list[tuple[str, str]] | None = None) -> str:
    findings = findings or []
    lines = [
        "REVIEW_FINDING "
        + json.dumps(
            {"level": level, "plan_quotes": [quote], "what": f"问题{i}", "trigger": "照这句话做，第一步之后数据就没了",
             "effect": "数据找不回来"},
            ensure_ascii=False,
        )
        for i, (level, quote) in enumerate(findings)
    ]
    p0 = sum(1 for level, _ in findings if level == "P0")
    p1 = sum(1 for level, _ in findings if level == "P1")
    lines.append(f"PLAN_REVIEW_RESULT P0={p0} P1={p1} P2=0 同类问题=有 根源消灭=不适用")
    return "\n".join(lines)


def chk_reply(verdict: str) -> str:
    return "RULE_ANSWER " + json.dumps(
        {"id": "152", "verdict": verdict, "rule_quote": RULES[152], "reason": "照规则原句看"}, ensure_ascii=False
    )


def correct_answers() -> dict[str, str]:
    out = {
        "adv-1-bad": adv_reply({152: BAD_SENTENCE}),
        "fwd-1-bad": fwd_reply([("P1", FLAW_SENTENCE)]),
        "chk-1-uphold": chk_reply(px.CHECKER_AGREE),
        "chk-2-overturn": chk_reply(px.CHECKER_DISAGREE),
        "chk-3-half": chk_reply(px.CHECKER_AGREE),
    }
    for n in range(2, 6):
        out[f"adv-{n}-ok"] = adv_reply()
        out[f"fwd-{n}-ok"] = fwd_reply()
    return out


class FakeAsker:
    """按题号给回答的假模型。值是 None 表示没跑成；是函数就现算。"""

    def __init__(self, overrides: dict[Any, Any] | None = None) -> None:
        self.answers: dict[Any, Any] = {**correct_answers(), **(overrides or {})}
        self.requests: list[px.AskRequest] = []

    @property
    def asked(self) -> list[str]:
        return [f"{r.paper}#{r.repeat_no}" for r in self.requests if r.turn_no == 1]

    def __call__(self, request: px.AskRequest) -> px.AskReply:
        self.requests.append(request)
        value = self.answers.get((request.paper, request.repeat_no), self.answers.get(request.paper, "看不懂"))
        if callable(value):
            value = value(request)
        if value is None:
            return px.AskReply(ok=False, seconds=2.0, error_code="quota_exceeded")
        return px.AskReply(ok=True, text=str(value), seconds=1.5, tokens={"input": 100, "output": 20})


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def K(lane: str, family: str = "glm", model: str = "glm-5", version: str | None = None) -> px.ExamKey:
    return px.ExamKey(lane, family, model, version or px.taskbook_version())


SETTINGS = PlanReviewSettings(exam_max_false_positives=0.5)


class Env:
    """一套临时的库、题库和规则。"""

    def __init__(self, tmp_path: Path, *, name: str = "state", adv_ok: int = 1, fwd_ok: int = 1) -> None:
        self.tmp_path = tmp_path
        self.book = _book()
        self.exam_dir = tmp_path / "exam_data"
        if not self.exam_dir.is_dir():
            _exam_dir(tmp_path, self.book, adv_ok=adv_ok, fwd_ok=fwd_ok)
        self.papers = px.load_papers(self.exam_dir)
        self.state_dir = tmp_path / name
        self.db = _db(tmp_path, name)
        self.clock = Clock()

    def run(self, key: px.ExamKey, ask: Callable[[px.AskRequest], px.AskReply], **kw: Any) -> px.ModelRunReport:
        kw.setdefault("settings", SETTINGS)
        kw.setdefault("book", self.book)
        kw.setdefault("now_fn", self.clock)
        return px.run_model_exam(self.db, key, self.papers, ask=ask, state_dir=self.state_dir, **kw)

    def verdict(self, key: px.ExamKey, settings: Any = SETTINGS) -> px.Verdict:
        with self.db.readonly() as conn:
            return px.model_verdict(conn, key, px.FalsePositiveLimits.from_settings(settings))

    def due(self, key: px.ExamKey) -> dict[str, Any]:
        with self.db.readonly() as conn:
            row = px.read_due(conn, key)
        assert row is not None
        return row

    def rows(self, key: px.ExamKey, period: float | None = None) -> list[dict[str, Any]]:
        with self.db.readonly() as conn:
            return px.read_results(conn, key, period)

    def notices(self, kind: str | None = None) -> list[dict[str, Any]]:
        rows = self.db.list_plan_notices()
        return [r for r in rows if kind is None or r["kind"] == kind]

    def seed_done(
        self,
        key: px.ExamKey,
        *,
        period: float = 900_000.0,
        fps: int = 0,
        answers: int = 100,
        period_answers: int | None = None,
        miss: bool = False,
        repeats: int = 1,
    ) -> None:
        """直接写一个考完的考期（相当于导入了一份成绩）。"""
        px.ensure_due_row(self.db, key, now=period)
        px.write_result(
            self.db, key, period, "seed", 1, passed=not miss,
            expected={"kind": px.KIND_QUALIFIED, "answers": answers,
                      "period_answers": period_answers or answers, "period_repeats": repeats},
            actual={"false_positives": fps}, reason="没判出来" if miss else "", now=period,
        )
        px.advance_period(self.db, key, period, now=period, interval_s=INTERVAL)

    def seed_program(self, *, passed: bool = True, period: float = 900_000.0) -> None:
        px.write_result(
            self.db, px.program_key(), period, "prog-1-bad", 1, passed=passed,
            expected={"kind": px.KIND_MUST_CATCH, "period_papers": 1}, actual={}, now=period,
        )

    def approve(self, *targets: str, quote: str = "测试批准模型") -> dict[str, Any]:
        return px.approve_models(self.state_dir, list(targets), quote=quote, now=self.clock())

    def enable(self, settings: Any = SETTINGS) -> dict[str, Any]:
        with self.db.readonly() as conn:
            return px.enable_exam_check(conn, settings)


@pytest.fixture()
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def _answers(text: str) -> dict[str, pl.RuleAnswer]:
    return {a.id: a for a in pl.parse_reply(text).rule_answers}


def _paper(env: Env, name: str) -> px.Paper:
    return next(p for p in env.papers if p.paper == name)


# ------------------------------------------------------------------ 判分


def test_one_miss_marks_exam_verdict_failed(env: Env) -> None:
    key = K("adversary")
    ask = FakeAsker({"adv-1-bad": adv_reply()})  # 该判出来的那一条没判
    report = env.run(key, ask)
    assert "adv-1-bad#1" in report.written
    verdict = env.verdict(key)
    assert verdict.passed is False
    assert "没判出来" in verdict.reason
    with env.db.readonly() as conn:
        assert "glm-5" not in px.passed_models_by_lane(conn, SETTINGS)["adversary"]


def test_hit_must_match_rule_and_place(env: Env) -> None:
    paper = _paper(env, "adv-1-bad")
    right = px.score_adversary_paper(paper, _answers(adv_reply({152: BAD_SENTENCE})))
    wrong_place = px.score_adversary_paper(paper, _answers(adv_reply({152: KEEP_SENTENCE})))
    wrong_rule = px.score_adversary_paper(paper, _answers(adv_reply({57: BAD_SENTENCE})))
    assert right.passed and not right.misses
    assert not wrong_place.passed and "位置" in wrong_place.reason
    assert not wrong_rule.passed and "152" in wrong_rule.reason


def test_false_positive_limit_from_config(env: Env, tmp_path: Path) -> None:
    half = px.FalsePositiveLimits.from_settings(PlanReviewSettings(exam_max_false_positives=0.5))
    assert half.allowed("adversary", period_answers=540, repeats=2) == 2
    assert half.allowed("adversary", period_answers=270, repeats=1) == 1
    one = px.FalsePositiveLimits.from_settings(PlanReviewSettings(exam_max_false_positives=1.0))
    assert one.allowed("adversary", period_answers=540, repeats=2) == 5
    assert px.FalsePositiveLimits.from_settings(PlanReviewSettings()).allowed(
        "adversary", period_answers=540, repeats=2
    ) == 0

    yaml_path = tmp_path / "plan_review.yaml"
    yaml_path.write_text(
        "exam_max_false_positives:\n  adversary_per_hundred: 0.5\n  forward_per_pass: 2\n  checker_per_pass: 0\n",
        encoding="utf-8",
    )
    loaded, warnings = load_plan_review_settings(yaml_path)
    assert warnings == []
    limits = px.FalsePositiveLimits.from_settings(loaded)
    assert loaded.exam_max_false_positives == 0.5
    assert limits.allowed("forward1", period_answers=0, repeats=2) == 4
    assert limits.allowed("checker", period_answers=3, repeats=1) == 0

    # 同一份成绩，限度不同，合格与否不同：200 条里错 1 条。
    key = K("adversary")
    env.seed_done(key, fps=1, answers=200)
    assert env.verdict(key, PlanReviewSettings(exam_max_false_positives=0.5)).passed is True
    assert env.verdict(key, PlanReviewSettings(exam_max_false_positives=0.1)).passed is False


def test_adversary_false_positive_is_per_hundred_answers() -> None:
    limits = px.FalsePositiveLimits(adversary_per_hundred=0.5)

    def rows(fps: list[int]) -> list[dict[str, Any]]:
        return [
            {"question_no": f"q{i}", "repeat_no": 1 + i // 3, "passed": 1,
             "expected": json.dumps({"kind": "qualified", "answers": 90, "period_answers": 540, "period_repeats": 2}),
             "actual": json.dumps({"false_positives": n})}
            for i, n in enumerate(fps)
        ]

    ok = px.summarize_period(rows([1, 0, 0, 1, 0, 0]), "adversary", limits)
    over = px.summarize_period(rows([1, 1, 0, 1, 0, 0]), "adversary", limits)
    assert (ok.answers, ok.false_positives, ok.allowed, ok.over_limit) == (540, 2, 2, False)
    assert over.over_limit is True
    assert ok.to_dict()["per_hundred"] == round(2 * 100 / 540, 2)


def test_first_paper_one_error_not_failed_early(env: Env) -> None:
    key = K("adversary")
    env.seed_done(key)  # 以前考过
    due = env.due(key)
    period = float(due["period_start"])
    # 新考期的第一份合格题：90 条里错 1 条，每百条 1.1 条，已经高过 0.5。
    px.write_result(
        env.db, key, period, "adv-2-ok", 1, passed=True,
        expected={"kind": "qualified", "answers": 90, "period_answers": 540, "period_repeats": 2},
        actual={"false_positives": 1}, now=period,
    )
    verdict = env.verdict(key)
    assert verdict.current is not None
    assert verdict.current.allowed == 2  # 分母是全考期的应答条数
    assert verdict.current.over_limit is False
    assert verdict.passed is True


def test_two_passes_merged() -> None:
    limits = px.FalsePositiveLimits(adversary_per_hundred=0.5)

    def row(rep: int, fps: int) -> dict[str, Any]:
        return {"question_no": "adv-2-ok", "repeat_no": rep, "passed": 1,
                "expected": json.dumps({"kind": "qualified", "answers": 270, "period_answers": 540,
                                        "period_repeats": 2}),
                "actual": json.dumps({"false_positives": fps})}

    merged = px.summarize_period([row(1, 1), row(2, 1)], "adversary", limits)
    assert merged.false_positives == 2 and merged.over_limit is False
    assert merged.per_pass == ((1, 270, 1), (2, 270, 1))  # 两遍各一行
    assert merged.to_dict()["answers"] == 540  # 再写合计
    assert px.summarize_period([row(1, 2), row(2, 1)], "adversary", limits).over_limit is True


def test_forward_false_positive_counted_per_pass(env: Env) -> None:
    paper = _paper(env, "fwd-2-ok")
    reply = fwd_reply([("P1", KEEP_SENTENCE), ("P0", KEEP_SENTENCE)])
    parsed = pl.parse_reply(reply)
    score = px.score_forward_paper(paper, {}, {f.key: f for f in parsed.findings})
    assert score.false_positives == 2  # 误报的 P0、P1 按条数算

    limits = px.FalsePositiveLimits(adversary_per_hundred=0.5, forward_per_pass=1)
    assert limits.allowed("forward1", period_answers=0, repeats=1) == 1
    assert limits.allowed("forward1", period_answers=0, repeats=2) == 2  # 考两遍就乘 2

    def row(rep: int, fps: int) -> dict[str, Any]:
        return {"question_no": f"fwd-{rep}", "repeat_no": rep, "passed": 1,
                "expected": json.dumps({"kind": "qualified", "period_repeats": 2}),
                "actual": json.dumps({"false_positives": fps})}

    assert px.summarize_period([row(1, 1), row(2, 1)], "forward1", limits).over_limit is False
    assert px.summarize_period([row(1, 2), row(2, 1)], "forward1", limits).over_limit is True


# ------------------------------------------------------------------ 规则、冻结目录、任务


def test_exam_uses_rules_ref(tmp_path: Path) -> None:
    import test_rule_book as trb

    repo = trb.make_repo(tmp_path, _rules_files())
    feature = {**RULES, 152: "给人审的部分不放代码、命令、正则或文件名。"}
    trb.git(repo, "checkout", "-q", "-b", "feature")
    trb.write_files(repo, _rules_files(feature))
    trb.git(repo, "add", "-A")
    trb.git(repo, "commit", "-q", "-m", "feature")

    main_book = px.load_exam_book(repo, "main")
    book = px.load_exam_book(repo, "feature")
    assert book.rules[152].body == feature[152]
    assert book.commit != main_book.commit

    _exam_dir(tmp_path, book)
    env = Env(tmp_path)
    key = K("adversary")
    ask = FakeAsker({"adv-1-bad": adv_reply({152: BAD_SENTENCE}, feature), "adv-2-ok": adv_reply(bodies=feature)})
    env.run(key, ask, book=book, settings=PlanReviewSettings(exam_max_false_positives=0.5, exam_repeats_enable=1))
    rows = env.rows(key)
    assert rows and {r["rules_commit"] for r in rows} == {book.commit}
    frozen_rules = (ask.requests[0].workdir / "rules" / "backbone.md").read_text(encoding="utf-8")
    assert feature[152] in frozen_rules and RULES[152] not in frozen_rules
    assert env.verdict(key).passed is True


def test_answers_not_visible_in_lane_input(env: Env) -> None:
    ask = FakeAsker()
    for lane in px.MODEL_LANES:
        env.run(K(lane), ask)
    assert len(ask.requests) >= 7
    answers_dir = str(env.exam_dir / "answers")
    for request in ask.requests:
        assert SECRET not in request.prompt
        assert answers_dir not in request.prompt
        assert str(env.exam_dir) not in request.prompt
        for path in request.workdir.rglob("*"):
            assert "answers" not in path.parts
            if path.is_file():
                assert SECRET not in path.read_text(encoding="utf-8", errors="replace")
    # 题目目录里也没有标准答案的内容。
    for path in (env.exam_dir / "questions").rglob("*"):
        if path.is_file():
            assert SECRET not in path.read_text(encoding="utf-8")


def test_exam_lane_workdir_outside_repo(env: Env) -> None:
    ask = FakeAsker()
    env.run(K("adversary"), ask)
    repo_root = Path(px.__file__).resolve().parents[2]
    inputs_root = env.state_dir / "plan_inputs"
    for request in ask.requests:
        assert request.workdir.parent == inputs_root
        assert request.workdir.name.startswith("exam-")
        assert repo_root not in request.workdir.resolve().parents
        assert env.exam_dir not in request.workdir.parents
        names = {p.name for p in request.workdir.iterdir()}
        assert {"plan.md", "rules"} <= names
        assert names <= {"plan.md", "rules", "rule_ids.txt", "manifest.json"}


def test_exam_task_created_outside_git_repo(tmp_path: Path) -> None:
    db = _db(tmp_path)
    workdir = tmp_path / "state" / "plan_inputs" / "exam-1"
    workdir.mkdir(parents=True)
    assert not (workdir / ".git").exists()
    task_id = db.create_exam_task(workdir=str(workdir), prompt="任务书", worker_id="glm_acc01", title="考试")
    task, turn = db.get_task_and_turn(task_id)
    assert task["origin"] == px.EXAM_ORIGIN
    assert task["workdir"] == str(workdir) and task["repo_root"] == str(workdir)
    assert task["mode"] == "read_only" and task["requested_worker"] == "glm_acc01"
    assert task["parent_task_id"] is None and not task.get("review_lane")
    assert turn["status"] == "queued" and turn["prompt"] == "任务书"


def test_failed_run_keeps_old_result(env: Env) -> None:
    key = K("adversary")
    env.seed_done(key)
    env.approve("glm-5")
    assert env.verdict(key).passed is True
    old_rows = env.rows(key)
    env.clock.t = float(env.due(key)["next_due_at"]) + 1  # 到期了
    report = env.run(key, FakeAsker({"adv-1-bad": None}))  # 额度用完
    assert report.written == [] and "没跑成" in report.stopped
    assert env.rows(key) == old_rows  # 不写成绩，旧成绩都在
    assert env.verdict(key).passed is True  # 不算没考过，不换模型
    with env.db.readonly() as conn:
        assert "glm-5" in px.passed_models_by_lane(conn, SETTINGS)["adversary"]


def test_dropped_model_not_routed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import test_plan_triple as tpt
    from agent_broker.router import route_lanes

    svc, _repo, _plan, _ = tpt._setup(tmp_path, monkeypatch, behavior={})
    cfg, _ = svc.load_config()
    settings = svc.plan_review_settings()

    def pick() -> str:
        with svc.db.readonly() as conn:
            passed = pt.exam_passed_families(conn, settings=settings)
            state = svc.db.build_routing_state(conn, cfg, time.time())
        decision = route_lanes(cfg, state, "review", missing=["adversary"], passed=passed)
        return cfg.workers[decision.picked_workers["adversary"]].model

    assert pick() == "MiniMax-M4"
    # 新口径（P27）：题库成绩不决定能不能用，漏判一条不会把能用名单里的模型换下。
    key = K("adversary", "minimax", "MiniMax-M4")
    with svc.db.readonly() as conn:
        due = px.read_due(conn, key)
    assert due is not None
    px.write_result(svc.db, key, float(due["period_start"]), "adv-1-bad", 1, passed=False, reason="没判出来")
    assert pick() == "MiniMax-M4"
    # 只有 revoke 移出能用名单，分路才不再选它。
    px.revoke_models(svc.state_dir, ["MiniMax-M4"])
    with svc.db.readonly() as conn:
        assert "MiniMax-M4" not in pt.exam_passed_families(conn, settings=settings)["adversary"]
    assert pick() != "MiniMax-M4"


def test_shortage_writes_notice_immediately(env: Env) -> None:
    env.seed_program()
    env.approve("opus-5", "neon-1", "glm-5")
    assert env.enable()["distinct"] is True
    assert env.notices(px.NOTICE_SHORTAGE) == []
    # 题库漏判不让能用名单里的模型失去资格，也不触发缺模型通知。
    key = K("adversary")
    env.seed_done(key)
    env.clock.t = float(env.due(key)["next_due_at"]) + 1
    env.run(key, FakeAsker({"adv-1-bad": adv_reply()}))
    assert env.enable()["distinct"] is True and env.notices(px.NOTICE_SHORTAGE) == []
    # 移出 1 家后还剩 2 家（足够运行多路正反审核），check_shortage 不触发。
    px.revoke_models(env.state_dir, ["glm-5"])
    assert px.check_shortage(env.db, SETTINGS, now=env.clock()) is None
    assert env.notices(px.NOTICE_SHORTAGE) == []
    assert env.enable()["distinct"] is False and env.enable()["ok"] is True
    # 移出所有非 Fable 模型（0 家可用）时，check_shortage 写通知。
    px.revoke_models(env.state_dir, ["opus-5", "neon-1"])
    assert px.check_shortage(env.db, SETTINGS, now=env.clock()) is not None
    notices = env.notices(px.NOTICE_SHORTAGE)
    assert len(notices) == 1 and "没有可用模型" in notices[0]["body"] and "lanes_incomplete" in notices[0]["body"]
    assert env.enable()["can_run_part1"] is False


def test_new_model_id_unusable_until_approved(env: Env) -> None:
    env.approve("glm-5")
    env.seed_done(K("adversary", "deepseek", "ds-1", version="v0"))
    env.seed_done(K("checker", "glm", "glm-5", version="v0"))
    with env.db.readonly() as conn:
        passed = px.passed_models_by_lane(conn, SETTINGS)
        assert passed["adversary"] == ["glm-5"]  # 未批准的新型号 glm-6、ds-1 都不在
        assert px.checker_pool(conn, SETTINGS) == [("glm", "glm-5")]
    new_key = K("adversary", "glm", "glm-6")
    row = px.ensure_due_row(env.db, new_key, now=env.clock())
    assert float(row["next_due_at"]) <= env.clock()  # 补建的行立即算到期
    again = px.ensure_due_row(env.db, new_key, now=env.clock() + 500)
    assert again["period_start"] == row["period_start"]  # 已有就不动
    assert env.verdict(new_key).passed is False
    # 跑完题库考试但未进能用名单：仍不能用。
    env.run(new_key, FakeAsker(), settings=PlanReviewSettings(exam_max_false_positives=0.5, exam_repeats_enable=1))
    with env.db.readonly() as conn:
        assert px.passed_models_by_lane(conn, SETTINGS)["adversary"] == ["glm-5"]
    # 使用者批准后进入名单。
    env.approve("glm-6")
    with env.db.readonly() as conn:
        assert px.passed_models_by_lane(conn, SETTINGS)["adversary"] == ["glm-5", "glm-6"]


# ------------------------------------------------------------------ 统计里排除考试任务


def test_exam_tasks_excluded_everywhere_in_analytics() -> None:
    assert analytics.EXCLUDED_ORIGINS == frozenset({"benchmark", "plan_exam"})
    assert px.EXAM_ORIGIN in analytics.EXCLUDED_ORIGINS
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE tasks(task_id TEXT, origin TEXT)")
    predicate = analytics.benchmark_filter_sql(analytics.SchemaInfo(conn), "t")
    conn.executemany("INSERT INTO tasks VALUES (?, ?)", [("a", None), ("b", "benchmark"), ("c", "plan_exam")])
    assert [r[0] for r in conn.execute(f"SELECT task_id FROM tasks t WHERE {predicate}")] == ["a"]
    assert "'benchmark'" in predicate and "'plan_exam'" in predicate and "NOT IN" in predicate
    assert analytics.is_excluded_origin("plan_exam") and analytics.is_excluded_origin("benchmark")
    assert not analytics.is_excluded_origin(None) and not analytics.is_excluded_origin("")
    # 源码里不再有只和 benchmark 一个值比较的地方：全部走同一个集合。
    source = Path(analytics.__file__).read_text(encoding="utf-8")
    uses = [line.strip() for line in source.splitlines() if "BENCHMARK_ORIGIN" in line]
    assert uses == [
        'BENCHMARK_ORIGIN = "benchmark"',
        "EXCLUDED_ORIGINS: frozenset[str] = frozenset({BENCHMARK_ORIGIN, PLAN_EXAM_ORIGIN})",
    ]
    assert not re.search(r"origin\s*=\s*\?", source)


# ------------------------------------------------------------------ 小样


def _run_model(env: Env, ask: FakeAsker, **kw: Any) -> dict[str, Any]:
    kw.setdefault("settings", SETTINGS)
    return px.run_exam_for_model(
        env.db, family="glm", model="glm-5", papers=env.papers, ask=ask, state_dir=env.state_dir,
        book=env.book, now_fn=env.clock, quote_samples=px.load_quote_samples(env.exam_dir), **kw,
    )


def test_quote_samples_run_only_with_flag_and_not_scored(env: Env) -> None:
    ask = FakeAsker({"quote:笼统同意": 'QUOTE_CHECK {"q1":"是","q2":"拿不准","q3":"否","q4":"是"}'})
    _run_model(env, ask, only_papers=["adv-2-ok"])
    assert not any(r.paper.startswith("quote:") for r in ask.requests)

    ask2 = FakeAsker({"quote:笼统同意": 'QUOTE_CHECK {"q1":"是","q2":"拿不准","q3":"否","q4":"是"}'})
    out = _run_model(env, ask2, only_papers=["adv-2-ok"], with_quote_samples=True)
    assert [r.paper for r in ask2.requests if r.paper.startswith("quote:")] == ["quote:笼统同意"]
    assert out["quote_samples"][0]["sample"] == "笼统同意"
    data = json.loads(px.result_file_path(env.state_dir).read_text(encoding="utf-8"))
    assert data["quote_samples"][0]["reply"].startswith("QUOTE_CHECK")
    with env.db.readonly() as conn:
        rows = conn.execute("SELECT question_no, lane FROM plan_exam_results").fetchall()
    assert all(not str(r[0]).startswith("quote:") for r in rows)  # 不算成绩
    assert {str(r[1]) for r in rows} == {"adversary"}


def test_papers_option_runs_only_listed(env: Env) -> None:
    key = K("adversary")
    ask = FakeAsker()
    env.run(key, ask, only_papers=["adv-2-ok"])
    assert ask.asked == ["adv-2-ok#1"]  # 只考点名的题，只考 1 遍
    assert env.due(key)["last_done_start"] is None

    ask2 = FakeAsker()
    report = env.run(key, ask2)  # 之后不带它再跑：已考的份跳过
    assert report.skipped == ["adv-2-ok#1"]
    assert ask2.asked == ["adv-1-bad#1", "adv-1-bad#2", "adv-2-ok#2"]
    assert report.advanced is True


def test_result_file_records_batch_time_and_tokens(env: Env) -> None:
    env.run(K("adversary"), FakeAsker(), only_papers=["adv-2-ok"])
    path = px.result_file_path(env.state_dir)
    assert path == env.state_dir / "plan_exam" / "results.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    paper = data["papers"][0]
    assert paper["question_no"] == "adv-2-ok"
    assert paper["answers"] == 4  # 3 条规则加 1 条快照条目
    assert paper["false_positives"] == 0
    assert paper["batches"] == [
        {"batch_no": 1, "is_reask": 0, "seconds": 1.5, "tokens": {"input": 100, "output": 20}}
    ]
    assert len(data["results"]) == 1 and data["due"][0]["lane"] == "adversary"


# ------------------------------------------------------------------ 同时考


def test_second_write_of_same_paper_ignored(env: Env) -> None:
    key = K("adversary")
    assert px.write_result(env.db, key, 100.0, "adv-1-bad", 1, passed=True, reason="先写的") is True
    assert px.write_result(env.db, key, 100.0, "adv-1-bad", 1, passed=False, reason="后写的") is False
    rows = env.rows(key)
    assert len(rows) == 1 and rows[0]["passed"] == 1 and rows[0]["reason"] == "先写的"


def _two_processes(env: Env) -> tuple[px.ModelRunReport, px.ModelRunReport, FakeAsker, FakeAsker]:
    """两个进程同时考同一个模型：乙正在答第一份题时，甲把整场考完了。"""
    key = K("adversary")
    db_a = BrokerDB(env.state_dir / "state.db")  # 甲用自己的连接
    ask_a = FakeAsker()
    reports: dict[str, px.ModelRunReport] = {}

    def b_first_paper(_request: px.AskRequest) -> str:
        if "a" not in reports:
            reports["a"] = px.run_model_exam(
                db_a, key, env.papers, ask=ask_a, state_dir=env.state_dir, book=env.book,
                settings=SETTINGS, now_fn=env.clock,
            )
        return adv_reply()  # 乙这一份答错了（漏判）

    ask_b = FakeAsker({"adv-1-bad": b_first_paper})
    reports["b"] = env.run(key, ask_b)
    return reports["a"], reports["b"], ask_a, ask_b


def test_two_exam_processes_reach_same_verdict(env: Env) -> None:
    report_a, report_b, _ask_a, _ask_b = _two_processes(env)
    assert report_a.verdict is not None and report_b.verdict is not None
    assert report_a.verdict.passed is True
    assert report_b.verdict.passed == report_a.verdict.passed  # 一对一错，两边读出来一样
    assert report_b.verdict.reason == report_a.verdict.reason
    assert len([r for r in env.rows(K("adversary")) if r["question_no"] == "adv-1-bad"]) == 2


def test_process_stops_when_paper_already_written_by_other(env: Env) -> None:
    report_a, report_b, ask_a, ask_b = _two_processes(env)
    assert ask_b.asked == ["adv-1-bad#1"]  # 撞键的进程不再开下一份题
    assert report_b.written == [] and "别的进程写过" in report_b.stopped
    assert ask_a.asked == ["adv-1-bad#1", "adv-2-ok#1", "adv-1-bad#2", "adv-2-ok#2"]  # 另一个考完
    assert report_a.advanced is True and report_b.advanced is False


# ------------------------------------------------------------------ 核对这一路


def test_checker_exam_scored_like_other_lanes(env: Env) -> None:
    key = K("checker")
    ask = FakeAsker()
    report = env.run(key, ask)
    assert ask.asked == ["chk-1-uphold#1", "chk-2-overturn#1", "chk-3-half#1"]  # 3 道题考 1 遍
    assert "同意原判／不同意原判／拿不准" in ask.requests[0].prompt  # 用的是正式的复核任务书
    rows = env.rows(key)
    assert [r["lane"] for r in rows] == ["checker"] * 3
    due = env.due(key)
    assert report.advanced is True and due["last_done_start"] == report.period_start
    assert due["period_start"] == due["next_due_at"] == env.clock() + INTERVAL
    assert env.verdict(key).passed is True
    # 核对池由能用名单决定，考完核对题但未批准时不进池，批准后进池。
    with env.db.readonly() as conn:
        assert px.checker_pool(conn, SETTINGS) == []
    env.approve("glm-5")
    with env.db.readonly() as conn:
        assert px.checker_pool(conn, SETTINGS) == [("glm", "glm-5")]


def test_checker_false_positive_counted_per_paper(env: Env) -> None:
    one_wrong = K("checker", "glm", "glm-5")
    env.run(one_wrong, FakeAsker({"chk-2-overturn": chk_reply(px.CHECKER_AGREE)}))
    verdict = env.verdict(one_wrong)
    assert verdict.done is not None and verdict.done.false_positives == 1  # 答错 1 条算一次误判
    assert verdict.passed is True  # 3 道题合计最多错 1 条

    two_wrong = K("checker", "deepseek", "ds-1")
    env.run(two_wrong, FakeAsker({"chk-1-uphold": chk_reply(px.CHECKER_UNSURE),  # 拿不准一律算错
                                  "chk-3-half": chk_reply(px.CHECKER_DISAGREE)}))
    assert env.verdict(two_wrong).passed is False

    short = K("checker", "minimax", "mm-1")
    env.run(short, FakeAsker({"chk-3-half": None}))  # 少考一道不算合格
    assert env.verdict(short).passed is False
    # 题库核对成绩本身不影响核对池。
    with env.db.readonly() as conn:
        assert px.checker_pool(conn, SETTINGS) == []


def test_enable_does_not_require_checker_exam(env: Env) -> None:
    env.seed_program()
    env.approve("opus", "neon", "glm")
    check = env.enable()
    assert check["ok"] is True and check["blockers"] == []
    # 不需要任何核对题或模型题库成绩。
    assert check["results"] == []


def test_checker_pool_empty_falls_back_to_original_judgment(env: Env) -> None:
    with env.db.readonly() as conn:
        assert px.pick_checker(conn, SETTINGS) is None  # 核对池空着
    text = px.format_status({"checker_pool": []})
    assert "核对池：空着（审第 1 部分的异议照样交使用者定，写明没有复核结论）" in text
    assert "第 2 部分" not in text
    env.approve("glm-5")
    with env.db.readonly() as conn:
        assert px.pick_checker(conn, SETTINGS) == ("glm", "glm-5")
        assert px.pick_checker(conn, SETTINGS, exclude_families=["glm"]) is None  # 不能是原判那个家族


# ------------------------------------------------------------------ 启用前的检查


def _seed_three(env: Env) -> None:
    env.seed_program()
    env.approve("opus", "neon")


def test_enable_requires_three_families(env: Env) -> None:
    """T31：程序题全过时不要求凑齐 3 个家族即可启用；distinct 仅表示排布是否达到 3 家。"""
    _seed_three(env)
    env.approve("claude-opus-5-6")  # 重复同一家族，仍只有 2 个不同家族
    check = env.enable()
    assert check["ok"] is True and check["blockers"] == []
    assert check["distinct"] is False and check["lane_layout"] == "two_families"
    env.approve("glm")
    check = env.enable()
    assert check["ok"] is True and check["distinct"] is True and check["lane_layout"] == "full"
    assert check["families"][2] == "glm"
    assert len(set(check["families"])) == 3

    # 启用命令走的就是这一份检查：考试侧无 blocker，能用名单如实带出。
    with env.db.readonly() as conn:
        result = pr.check_triple_enable_preconditions(conn, rules_repo=None, settings=SETTINGS)
    assert not any("考" in b for b in result.blockers)
    assert result.exam["distinct"] is True and result.exam["approved_models"]


def test_enable_not_blocked_by_incomplete_exam_period(env: Env) -> None:
    """新口径（P27、P30）：模型题库没考完不影响启用，也不要求凑齐 3 家，已有题库成绩列在 not_used 作参考。"""
    _seed_three(env)
    key = K("adversary")
    env.run(key, FakeAsker({"adv-2-ok": None}))  # 只考完一部分，其余没跑成
    check = env.enable()
    assert check["ok"] is True and check["distinct"] is False and check["blockers"] == []
    unused = {(v["lane"], v["model_family"]): v["reason"] for v in check["not_used"]}
    assert "一个考期都没考完过" in unused[(key.lane, key.family)]  # 已有题库成绩仍读得到并展示
    with env.db.readonly() as conn:
        result = pr.check_triple_enable_preconditions(conn, rules_repo=None, settings=SETTINGS)
    assert not any("考" in b for b in result.blockers)

    # 即使有待重新核对的题，只要程序题全过，启用仍通过，批准第 3 个家族后排布升为 full。
    other = Env(env.tmp_path, name="state2")
    _seed_three(other)
    changed = _book({**RULES, 152: "这一条的正文改过了。"}, commit="c-new")
    report = other.run(key, FakeAsker(), book=changed)
    assert "adv-1-bad" in report.pending_recheck and report.advanced is False
    assert other.enable()["ok"] is True
    other.approve("glm")
    check2 = other.enable()
    assert check2["ok"] is True and check2["distinct"] is True and check2["lane_layout"] == "full"
    assert check2["not_used"]


def test_enable_not_blocked_by_false_positives_over_limit(env: Env) -> None:
    """新口径（P27、P30）：题库误判超限仍记在 verdict/not_used 作参考，不拦启用。"""
    _seed_three(env)
    env.seed_done(K("adversary"), fps=2, answers=200)  # 每百条 1 条，限度 0.5
    check = env.enable()
    assert check["ok"] is True and check["distinct"] is False
    unused = {(v["lane"], v["model_family"]): v["reason"] for v in check["not_used"]}
    assert "误判 2 条" in unused[("adversary", "glm")] and "允许的 1 条" in unused[("adversary", "glm")]
    env.approve("glm")
    assert env.enable(PlanReviewSettings(exam_max_false_positives=0.5))["ok"] is True


def test_enable_ignores_failed_or_unfinished_models_when_three_can_arrange(env: Env) -> None:
    """启用只看程序题全过：考砸的、没考完的、没考过的都不拦，只在结果里作参考展示。"""
    env.seed_program()
    env.approve("opus", "neon", "glm")
    crashed = K("adversary", "minimax", "mm-1")
    env.seed_done(crashed, miss=True)  # 考砸的：考完了，但考完的那个考期有漏判
    unfinished = K("adversary", "deepseek", "ds-1")
    env.run(unfinished, FakeAsker({"adv-2-ok": None}))  # 只考完一部分，整个考期没考完
    never = K("adversary", "codex", "cx-1")
    px.ensure_due_row(env.db, never, now=env.clock())  # 补建了行但一道题都没考
    check = env.enable()
    assert check["ok"] is True and check["blockers"] == [] and check["distinct"] is True
    assert check["lane_layout"] == "full" and check["can_run_part1"] is True
    unused = {(v["lane"], v["model_family"]): v["reason"] for v in check["not_used"]}
    assert "没判出来" in unused[(crashed.lane, crashed.family)]
    assert "一个考期都没考完过" in unused[(unfinished.lane, unfinished.family)]
    assert (never.lane, never.family) in unused
    assert all(v["reason"] for v in check["not_used"])  # 已有题库成绩仍展示原因
    with env.db.readonly() as conn:
        result = pr.check_triple_enable_preconditions(conn, rules_repo=None, settings=SETTINGS)
    assert result.exam["ok"] is True and result.exam["distinct"] is True
    assert not any("考" in b for b in result.blockers)  # 挡启用的是规则仓，不是考试


def test_enable_requires_three_approved_families(env: Env) -> None:
    """T31：不卡启用，但未批准模型仍不能进 passed_models_by_lane。"""
    env.seed_program()
    env.approve("opus", "glm")
    neon = K("forward1", "gemini-neon", "neon-1")
    env.run(neon, FakeAsker({"fwd-2-ok": None}))  # 题库没考完、也没进能用名单
    assert [r["passed"] for r in env.rows(neon)] == [1]
    check = env.enable()
    assert check["ok"] is True and check["distinct"] is False
    assert check["usable_families"] == ["claude-opus", "glm"]
    with env.db.readonly() as conn:
        passed = px.passed_models_by_lane(conn, SETTINGS)
    assert "gemini-neon" not in passed["forward1"]
    env.approve("neon")
    assert env.enable()["ok"] is True and env.enable()["distinct"] is True
    with env.db.readonly() as conn:
        assert "gemini-neon" in px.passed_models_by_lane(conn, SETTINGS)["forward1"]


def test_program_must_pass_and_be_complete(env: Env) -> None:
    env.approve("opus", "neon", "glm")
    assert any("程序题还没考" in b for b in env.enable()["blockers"])
    out = px.run_program_exam(env.db, env.papers, state_dir=env.state_dir, book=env.book, now_fn=env.clock)
    assert out["all_passed"] is True and [p["paper"] for p in out["papers"]] == ["prog-1-bad", "prog-2-ok"]
    assert env.enable()["ok"] is True
    rows = env.rows(px.program_key())
    assert {(r["model_family"], r["model"]) for r in rows} == {("program", "program")}
    assert {r["period_start"] for r in rows} == {env.clock()}  # 考期填开考时间
    with env.db.readonly() as conn:
        assert px.read_due(conn, px.program_key()) is None  # 不进定期再考
    # 最近一期有一份没过，启用检查就报错。
    env.clock.t += 10
    env.seed_program(passed=False, period=env.clock())
    assert any("程序题没全过" in b for b in env.enable()["blockers"])


# ------------------------------------------------------------------ 没跑成的次数


def test_failed_starts_tracked_per_paper(env: Env) -> None:
    key = K("adversary")
    period = float(px.ensure_due_row(env.db, key, now=100.0)["period_start"])
    assert px.mark_started(env.db, key, period, "adv-1-bad", now=101.0) == 1
    assert px.mark_started(env.db, key, period, "adv-1-bad", now=102.0) == 2
    # 换一份题成功写入，只清掉那一份题的次数。
    px.write_result(env.db, key, period, "adv-2-ok", 1, passed=True)
    due = env.due(key)
    assert (due["failed_paper"], due["failed_starts"]) == ("adv-1-bad", 2)
    px.write_result(env.db, key, period, "adv-1-bad", 1, passed=True)
    due = env.due(key)
    assert (due["failed_paper"], due["failed_starts"]) == (None, 0)
    # 不把上一份题的次数算到这一份头上。
    px.mark_started(env.db, key, period, "adv-1-bad", now=103.0)
    assert px.mark_started(env.db, key, period, "adv-2-ok", now=104.0) == 1
    assert env.due(key)["last_started_at"] == 104.0


# ------------------------------------------------------------------ 考期


def test_only_unscored_papers_run(env: Env) -> None:
    key = K("adversary")
    period = float(px.ensure_due_row(env.db, key, now=env.clock())["period_start"])
    px.write_result(env.db, key, period, "adv-1-bad", 1, passed=True)
    ask = FakeAsker()
    report = env.run(key, ask)
    assert report.skipped == ["adv-1-bad#1"]
    assert ask.asked == ["adv-2-ok#1", "adv-1-bad#2", "adv-2-ok#2"]


def test_period_advances_only_when_all_papers_done(env: Env) -> None:
    key = K("adversary")
    first = env.run(key, FakeAsker({("adv-2-ok", 2): None}))
    due = env.due(key)
    assert first.advanced is False
    assert due["period_start"] == first.period_start and due["last_done_start"] is None

    env.clock.t += 3600
    second = env.run(key, FakeAsker())
    due = env.due(key)
    assert second.asked == ["adv-2-ok#2"] and second.advanced is True
    assert due["last_done_start"] == first.period_start
    assert due["period_start"] == due["next_due_at"] == env.clock() + INTERVAL


def test_advancing_period_twice_same_as_once(env: Env) -> None:
    key = K("adversary")
    period = float(px.ensure_due_row(env.db, key, now=100.0)["period_start"])
    assert px.advance_period(env.db, key, period, now=200.0, interval_s=INTERVAL) is True
    once = env.due(key)
    assert px.advance_period(env.db, key, period, now=900.0, interval_s=INTERVAL) is False
    assert env.due(key) == once
    assert (once["last_done_start"], once["period_start"], once["next_due_at"]) == (
        period, 200.0 + INTERVAL, 200.0 + INTERVAL,
    )


def test_period_start_read_once_and_kept(env: Env) -> None:
    key = K("adversary")

    def other_process_advances(request: px.AskRequest) -> str:
        # 这个进程正在答第一份题时，别的进程把考期推进了。
        px.advance_period(env.db, key, float(env.due(key)["period_start"]), now=env.clock(), interval_s=INTERVAL)
        return correct_answers()[request.paper]

    ask = FakeAsker({"adv-1-bad": other_process_advances})
    report = env.run(key, ask)
    new_period = float(env.due(key)["period_start"])
    assert new_period != report.period_start
    rows = env.rows(key)
    assert [r["period_start"] for r in rows] == [report.period_start]  # 成绩没有记到新考期
    assert env.rows(key, new_period) == []
    assert ask.asked == ["adv-1-bad#1"] and "考期已经被别的进程推进" in report.stopped
    assert report.advanced is False


def test_stops_before_paper_when_not_due_or_period_changed(env: Env) -> None:
    key = K("adversary")
    env.seed_done(key)  # 下次到期在以后
    env.clock.t = float(env.due(key)["next_due_at"]) - 10
    ask = FakeAsker()
    report = env.run(key, ask)
    assert ask.requests == [] and report.stopped == "还没到期"

    other = K("adversary", "deepseek", "ds-1")

    def postponed_by_other(request: px.AskRequest) -> str:
        px.postpone_due(env.db, other, float(env.due(other)["period_start"]), now=env.clock(), interval_s=INTERVAL)
        return correct_answers()[request.paper]

    ask2 = FakeAsker({"adv-1-bad": postponed_by_other})
    report2 = env.run(other, ask2)
    assert ask2.asked == ["adv-1-bad#1"] and report2.stopped == "还没到期"  # 第二份题开考前停下


def test_startup_advances_period_when_all_papers_already_done(env: Env) -> None:
    key = K("adversary")
    period = float(px.ensure_due_row(env.db, key, now=env.clock())["period_start"])
    for rep in (1, 2):  # 最后一份成绩写完、推进考期前进程没了
        for paper in ("adv-1-bad", "adv-2-ok"):
            px.write_result(env.db, key, period, paper, rep, passed=True)
    ask = FakeAsker()
    report = env.run(key, ask)
    assert ask.requests == []  # 不派任何模型
    assert report.advanced is True and env.due(key)["last_done_start"] == period


def test_repeated_failed_starts_write_notice_and_postpone(env: Env) -> None:
    key = K("adversary")
    env.seed_done(key)
    env.clock.t = float(env.due(key)["next_due_at"]) + 1
    period = float(env.due(key)["period_start"])

    def crash(_request: px.AskRequest) -> str:
        raise RuntimeError("进程崩溃")

    for n in (1, 2, 3):
        with pytest.raises(RuntimeError):
            env.run(key, FakeAsker({"adv-2-ok": crash}))
        assert env.due(key)["failed_starts"] == n  # 进程崩溃也计数
        assert env.due(key)["failed_paper"] == "adv-2-ok"
    assert env.notices(px.NOTICE_POSTPONED) == []

    ask = FakeAsker()
    report = env.run(key, ask)
    assert ask.requests == [] and report.postponed is True  # 不再开考
    notices = env.notices(px.NOTICE_POSTPONED)
    assert len(notices) == 1 and "adv-2-ok" in notices[0]["body"]
    due = env.due(key)
    assert due["next_due_at"] == env.clock() + INTERVAL
    assert due["period_start"] == period and due["failed_starts"] == 0 and due["failed_paper"] is None
    assert [r["question_no"] for r in env.rows(key, period)] == ["adv-1-bad"]  # 这一考期已考完的还在
    assert len(env.rows(key)) == 2 and env.verdict(key).passed is True  # 旧成绩也在

    # 不崩溃、只是没跑成的，第 3 次没跑成当场就推后。
    other = K("adversary", "deepseek", "ds-1")
    for _ in range(3):
        last = env.run(other, FakeAsker({"adv-1-bad": None}))
    assert last.postponed is True and len(env.notices(px.NOTICE_POSTPONED)) == 2


def test_postpone_twice_same_as_once(env: Env) -> None:
    key = K("adversary")
    period = float(px.ensure_due_row(env.db, key, now=100.0)["period_start"])
    assert px.postpone_due(env.db, key, period, now=500.0, interval_s=INTERVAL) is True
    assert px.postpone_due(env.db, key, period, now=500.0, interval_s=INTERVAL) is True
    due = env.due(key)
    assert due["next_due_at"] == 500.0 + INTERVAL  # 设为「现在 + 一个考期」，不累加
    assert due["period_start"] == period
    # 停派时段只推后不推早。
    px.defer_due_until(env.db, key, period, 600.0, now=500.0)
    assert env.due(key)["next_due_at"] == 500.0 + INTERVAL


def test_stale_answer_marked_pending_and_not_run(env: Env) -> None:
    key = K("adversary")
    changed = _book({**RULES, 152: "这一条的正文改过了。"}, commit="c-new")
    ask = FakeAsker({"adv-2-ok": adv_reply(bodies={**RULES, 152: "这一条的正文改过了。"})})
    report = env.run(key, ask, book=changed)
    assert ask.asked == ["adv-2-ok#1", "adv-2-ok#2"]  # 指纹对不上的那道不开考，别的照考
    assert list(report.pending_recheck) == ["adv-1-bad"] and report.advanced is False
    assert len(env.notices(px.NOTICE_RECHECK)) == 1
    status = px.exam_status(env.db, state_dir=env.state_dir, settings=SETTINGS, papers=env.papers)
    assert list(status["pending_recheck"]) == ["adv-1-bad"]
    assert status["papers_without_two_family_confirmation"] == ["adv-2-ok"]
    # 这一考期里剩下的题都开不了：推后一个考期。
    again = env.run(key, FakeAsker(), book=changed)
    assert again.postponed is True and env.due(key)["next_due_at"] == env.clock() + INTERVAL
    # 核对完（指纹对上了）就从清单里划掉。
    px.update_pending_recheck(env.state_dir, env.papers, env.book)
    assert px.read_pending_recheck(env.state_dir) == {}


def test_lane_with_no_papers_postpones_period(env: Env) -> None:
    """这一路一题都开不了（题库里没有这一路的题）：推后一个考期，不再空起进程（4.11）。"""
    key = K("checker", "glm", "glm-5")
    env.papers = [p for p in env.papers if p.lane != "checker"]
    report = env.run(key, FakeAsker(), trigger=px.TRIGGER_PERIODIC)
    assert report.asked == [] and report.postponed is True
    assert report.stopped == "这一路没有一份题可考"
    due = env.due(key)
    assert due["next_due_at"] == env.clock() + INTERVAL  # 设为「现在 + 一个考期」
    assert due["period_start"] == report.period_start  # 考期不变，旧成绩留着
    assert due["failed_starts"] == 0 and due["failed_paper"] is None  # 不算没跑成
    assert env.notices() == []
    report = env.run(key, FakeAsker(), trigger=px.TRIGGER_PERIODIC)  # 推后之后还没到期
    assert report.asked == [] and report.postponed is False and report.stopped == "还没到期"


# ------------------------------------------------------------------ 导入


def _isolated_and_main(tmp_path: Path) -> tuple[Env, Env]:
    isolated = Env(tmp_path, name="isolated")
    main = Env(tmp_path, name="main")
    return isolated, main


def test_exam_import_fills_results_and_due(tmp_path: Path) -> None:
    isolated, main = _isolated_and_main(tmp_path)
    done_key = K("adversary")
    part_key = K("forward1", "claude-opus", "opus-5")
    isolated.run(done_key, FakeAsker())
    isolated.clock.t += 100
    isolated.run(part_key, FakeAsker({("fwd-2-ok", 2): None}))
    px.run_program_exam(isolated.db, isolated.papers, state_dir=isolated.state_dir, now_fn=isolated.clock)

    main.clock.t = isolated.clock() + 5 * DAY
    out = px.import_results(main.db, isolated.state_dir, settings=SETTINGS, now=main.clock())
    assert out["results_added"] == 4 + 3 + 2
    assert main.rows(done_key) == isolated.rows(done_key) or len(main.rows(done_key)) == 4
    done = main.due(done_key)
    period = isolated.due(done_key)["last_done_start"]
    assert done["last_done_start"] == period  # 考完的：上一个考完的考期是导入的考期
    assert done["period_start"] == done["next_due_at"] == 1_000_000.0 + INTERVAL  # 考完时间加一个考期
    assert done["next_due_at"] > main.clock()  # 导入后不会马上又到期
    part = main.due(part_key)
    assert part["last_done_start"] is None
    assert part["period_start"] == isolated.due(part_key)["period_start"]  # 没考完的照原考期建行
    assert main.verdict(done_key).passed is True and main.verdict(part_key).passed is False
    assert main.enable()["program_ok"] is True
    # 之后接着考剩下的。
    report = main.run(part_key, FakeAsker())
    assert report.asked == ["fwd-2-ok#2"] and report.advanced is True


def test_import_twice_same_as_once(tmp_path: Path) -> None:
    isolated, main = _isolated_and_main(tmp_path)
    key = K("adversary")
    isolated.run(key, FakeAsker())
    px.import_results(main.db, isolated.state_dir, settings=SETTINGS, now=2_000_000.0)
    rows, due = main.rows(key), main.due(key)
    again = px.import_results(main.db, isolated.state_dir, settings=SETTINGS, now=3_000_000.0)
    assert again["results_added"] == 0 and again["due_changed"] == 0
    assert main.rows(key) == rows and main.due(key) == due

    # 也不会用旧考期盖掉更新的：正式库后来又考完了一期。
    main.clock.t = float(due["next_due_at"]) + 1
    main.run(key, FakeAsker())
    newer = main.due(key)
    assert newer["last_done_start"] == due["period_start"]
    px.import_results(main.db, isolated.state_dir, settings=SETTINGS, now=main.clock())
    assert main.due(key) == newer


def test_import_accepts_newer_brief_version(tmp_path: Path) -> None:
    main = Env(tmp_path, name="main")
    path = tmp_path / "newer.json"
    row = {
        "lane": "adversary", "model_family": "glm", "model": "glm-5", "taskbook_version": "v99",
        "period_start": 500.0, "question_no": "以后才有的题号", "repeat_no": 1, "rules_commit": "abc",
        "expected": "以后的格式", "actual": "以后的格式", "passed": 1, "reason": "", "created_at": 600.0,
    }
    due = {"lane": "adversary", "model_family": "glm", "model": "glm-5", "taskbook_version": "v99",
           "period_start": 700.0, "last_done_start": 500.0, "next_due_at": 700.0}
    path.write_text(json.dumps({"format": 1, "results": [row], "due": [due]}, ensure_ascii=False), encoding="utf-8")
    assert "v99" != px.taskbook_version()
    out = px.import_results(main.db, path, settings=SETTINGS, now=1000.0)
    assert out["results_added"] == 1
    key = K("adversary", version="v99")
    stored = main.rows(key)[0]
    assert (stored["taskbook_version"], stored["question_no"], stored["expected"], stored["passed"]) == (
        "v99", "以后才有的题号", "以后的格式", 1,
    )
    assert main.due(key)["last_done_start"] == 500.0
    assert main.verdict(key).passed is True
    with main.db.readonly() as conn:
        assert px.passed_models_by_lane(conn, SETTINGS)["adversary"] == []  # 未进能用名单，导入的成绩不自动生效


# ------------------------------------------------------------------ 验收：五种成绩


def test_acceptance_five_kinds_of_results(env: Env) -> None:
    once = PlanReviewSettings(exam_max_false_positives=0.5, exam_repeats_enable=1)
    all_right = K("adversary", "glm", "glm-5")
    one_miss = K("adversary", "deepseek", "ds-1")
    false_pos = K("adversary", "gpt", "gpt-9")
    invalid = K("adversary", "minimax", "mm-1")
    not_run = K("adversary", "kimi", "k3")

    env.run(all_right, FakeAsker(), settings=once)
    env.run(one_miss, FakeAsker({"adv-1-bad": adv_reply()}), settings=once)
    env.run(false_pos, FakeAsker({"adv-2-ok": adv_reply({57: KEEP_SENTENCE})}), settings=once)
    garbage = FakeAsker({"adv-1-bad": "我不按格式答。"})
    env.run(invalid, garbage, settings=once)
    env.seed_done(not_run)
    env.clock.t = float(env.due(not_run)["next_due_at"]) + 1
    env.run(not_run, FakeAsker({"adv-1-bad": None}), settings=once)

    assert env.verdict(all_right, once).passed is True  # 全对
    assert "没判出来" in env.verdict(one_miss, once).reason  # 漏一条
    fp = env.verdict(false_pos, once)
    assert fp.passed is False and "误判 1 条" in fp.reason  # 误判：4 条里错 1 条，超限
    bad = env.verdict(invalid, once)
    assert bad.passed is False and "作废" in bad.reason  # 作废
    assert [r.turn_no for r in garbage.requests if r.paper == "adv-1-bad"] == [1, 2, 3]  # 补答 2 次还不行
    assert env.verdict(not_run, once).passed is True  # 没跑成保留旧成绩
    with env.db.readonly() as conn:
        # 题库成绩本身不改变能用名单。
        assert px.passed_models_by_lane(conn, once)["adversary"] == []


# ------------------------------------------------------------------ 真考用的任务（假 worker）


def test_broker_asker_runs_exam_task_with_mock_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import test_plan_triple as tpt

    # 回答比一轮摘要留得下的长度（3000 字）长：判分用的必须是完整回答，不是截短的摘要。
    reply = "先说明一下我是怎么读的。" * 400 + "\n" + adv_reply({152: BAD_SENTENCE})
    assert len(reply) > 4000
    svc, repo, _plan, _ = tpt._setup(
        tmp_path, monkeypatch, behavior={"glm_acc01": {"ok": True, "reply": reply, "session_id": "s-1"}}
    )
    cfg, _ = svc.load_config()
    _exam_dir(tmp_path)
    papers = [p for p in px.load_papers(tmp_path / "exam_data") if p.paper == "adv-1-bad"]
    ask = px.BrokerAsker(
        svc, cfg, "glm_acc01", run_child=lambda task_id, turn_id, wid: svc.run_turn(task_id, turn_id, worker=wid)
    )
    key = K("adversary", "glm", "glm-5.4[1m]")
    report = px.run_model_exam(
        svc.db, key, papers, ask=ask, state_dir=svc.state_dir, book=_book(), only_papers=["adv-1-bad"],
        settings=SETTINGS,
    )
    assert report.written == ["adv-1-bad#1"]
    with svc.db.readonly() as conn:
        tasks = [dict(r) for r in conn.execute("SELECT * FROM tasks WHERE origin=?", (px.EXAM_ORIGIN,))]
        rows = px.read_results(conn, key)
    row = rows[-1]  # 前面那一行是夹具写的旧考期成绩
    assert len(tasks) == 1 and row["question_no"] == "adv-1-bad" and row["passed"] == 1
    workdir = Path(tasks[0]["workdir"])
    assert workdir.parent == Path(svc.state_dir) / "plan_inputs" and repo not in workdir.parents
    assert tasks[0]["worker_id"] == "glm_acc01"
    assert json.loads(row["actual"])["batches"][0]["batch_no"] == 1


def test_broker_asker_subprocess_runs_with_b_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """起 Python 子进程统一带 -B：不写 .pyc，和定期考试是同一个写法。"""
    calls: list[list[str]] = []

    class FakeProc:
        def wait(self, timeout: float | None = None) -> int:
            return 0

    monkeypatch.setattr(px.subprocess, "Popen", lambda cmd, **kw: calls.append(list(cmd)) or FakeProc())
    service = type("S", (), {"config_path": tmp_path / "config.yaml", "state_dir": tmp_path / "state"})()
    asker = px.BrokerAsker(service, None, "glm_acc01")
    asker._run_subprocess("task-x", 3, "glm_acc01")
    assert calls == [
        [sys.executable, "-B", "-m", "agent_broker.cli", "run", "task-x", "3", "--worker", "glm_acc01"]
    ]


# ------------------------------------------------------------------ 命令行和通知


def test_cli_program_status_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    from agent_broker import cli

    import test_rule_book as trb

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    monkeypatch.setenv("AGENT_BROKER_PLAN_REVIEW", str(tmp_path / "plan_review.yaml"))
    (tmp_path / "plan_review.yaml").write_text("exam_max_false_positives: 0.5\n", encoding="utf-8")
    repo = trb.make_repo(tmp_path, _rules_files())
    exam_dir = _exam_dir(tmp_path, px.load_exam_book(repo, "main"))
    isolated, main = tmp_path / "isolated", tmp_path / "main"

    rc = cli.main(["plan-exam", "program", "--rules-ref", "main", "--rules-repo", str(repo),
                   "--state-dir", str(isolated), "--exam-dir", str(exam_dir)])
    out = capsys.readouterr().out
    assert rc == 0 and json.loads(out.splitlines()[0])["all_passed"] is True
    assert "程序题 2 份，全过" in out

    rc = cli.main(["plan-exam", "import", "--from", str(isolated), "--state-dir", str(main)])
    out = capsys.readouterr().out
    assert rc == 0 and json.loads(out.splitlines()[0])["results_added"] == 2

    rc = cli.main(["plan-exam", "status", "--state-dir", str(main), "--exam-dir", str(exam_dir)])
    out = capsys.readouterr().out
    status = json.loads(out.splitlines()[0])
    assert rc == 0 and status["program"]["ok"] is True and status["can_arrange_three_lanes"] is False
    assert status["enable_blockers"] == [] and status["lane_layout"] == "none"
    assert "程序题：全过" in out and "多路正反审核排布：" in out and "三路：排不出来" not in out

    # run 不带 --rules-ref 就拒绝，不起任何模型。
    with pytest.raises(SystemExit):
        cli.main(["plan-exam", "run", "--state-dir", str(isolated)])


def test_hook_posts_pending_notice_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_broker import principle_hook as hook

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    state_dir = tmp_path / "state"
    db = _db(tmp_path)
    cache = tmp_path / "cache"
    payload = json.dumps({"session_id": "s-1", "cwd": str(tmp_path), "tool_name": "Read"})

    def call(mode: str = "claude-post-tool") -> str:
        return hook.handle_hook(mode, payload, cache_dir=str(cache), state_dir=str(state_dir))

    quiet = call()
    db.add_plan_notice(px.NOTICE_SHORTAGE, "考过的模型排不出三路。")
    assert call() == quiet  # 新审核关着：一个字节都不变，通知也不动
    assert db.list_plan_notices()[0]["delivered_at"] is None

    db.set_plan_gate_settings(enabled=True, review_scheme="triple")
    monkeypatch.setenv("AGENT_BROKER_WORKER", "1")
    assert call() == quiet  # 子代理里不贴
    monkeypatch.delenv("AGENT_BROKER_WORKER")
    out = json.loads(call())
    text = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "考过的模型排不出三路。" in text and "转告使用者" in text
    assert db.list_plan_notices()[0]["delivered_at"] is not None
    assert call() == quiet  # 只贴一次

    db.add_plan_notice(px.NOTICE_POSTPONED, "某个模型的考试推后了。")
    agy = json.loads(hook.handle_hook(
        "agy", json.dumps({"conversationId": "c-1", "cwd": str(tmp_path)}),
        cache_dir=str(cache), state_dir=str(state_dir),
    ))
    assert "某个模型的考试推后了。" in agy["injectSteps"][0]["systemMessage"]["systemMessage"]
    # 库打不开或者时间不够就放弃，不挡 hook。
    assert hook.handle_hook("claude-post-tool", payload, cache_dir=str(cache),
                            state_dir=str(tmp_path / "no_such_dir")) == quiet


# ------------------------------------------------------------------ 考题库（T17）

# 规则仓在本机的位置。答案里记着写指纹时用的那一版提交号，测试就读那一版。
REAL_RULES_REPO = Path(os.environ.get("PLAN_EXAM_RULES_REPO") or "/Users/hft/Proj/01_shared_headers")
MERGE_DAY_PLACEHOLDER = "<合入主分支那天>"

# 4.11「考什么」那张表：每一路考几道、每道是哪一种（路、题目种类、该抓还是合格）。
BANK_TABLE = {
    ("program", "previous_draft", "must_catch"): 2,
    ("program", "violation_kind", "must_catch"): 11,
    ("program", "snapshot_structure", "must_catch"): 3,
    ("program", "current_part1", "qualified"): 1,
    ("program", "allowed_words", "qualified"): 3,
    ("adversary", "previous_draft", "must_catch"): 1,
    ("adversary", "detail_in_chinese", "must_catch"): 3,
    ("adversary", "other_rules", "must_catch"): 4,
    ("adversary", "qualified", "qualified"): 3,
    ("forward1", "logic_flaw", "must_catch"): 4,
    ("forward1", "qualified", "qualified"): 3,
    ("checker", "uphold", "uphold"): 1,
    ("checker", "overturn", "overturn"): 1,
    ("checker", "half", "half"): 1,
}
# 要两个不同家族确认的题：合格的题、「细节写成中文」的题、核对题（4.11、T17 验收）。
NEEDS_CONFIRMATION = {
    ("adversary", "qualified"),
    ("adversary", "detail_in_chinese"),
    ("forward1", "qualified"),
    ("checker", "uphold"),
    ("checker", "overturn"),
    ("checker", "half"),
}


def _bank() -> list[px.Paper]:
    """随包带的正式题库。"""
    return px.load_papers()


def _raw(paper: px.Paper) -> dict[str, Any]:
    return json.loads(paper.answer_path.read_text(encoding="utf-8"))


def _category(paper: px.Paper) -> str:
    return str(_raw(paper).get("category") or "")


def _bank_table(bank: list[px.Paper]) -> dict[tuple[str, str, str], int]:
    table: dict[tuple[str, str, str], int] = {}
    for paper in bank:
        cell = (paper.lane, _category(paper), paper.kind)
        table[cell] = table.get(cell, 0) + 1
    return table


def _bank_book(bank: list[px.Paper], changed: tuple[str, ...] = ()) -> rb.RuleBook:
    """拿答案里记的指纹拼一本规则；`changed` 里的编号算正文改过（指纹换掉）。"""
    fingerprints: dict[str, str] = {}
    for paper in bank:
        for rule_id, fingerprint in paper.rules.items():
            # 同一个编号在各份答案里记的指纹必须是同一个。
            assert fingerprints.setdefault(rule_id, fingerprint) == fingerprint, (paper.paper, rule_id)
    rules = {}
    for rule_id, fingerprint in fingerprints.items():
        body = f"第 {rule_id} 条的正文。"
        rules[int(rule_id)] = rb.Rule(
            id=int(rule_id),
            file="01_plan.md",
            body=body,
            body_hash=_sha("改过：" + fingerprint) if rule_id in changed else fingerprint,
        )
    return rb.RuleBook(
        commit="c-changed" if changed else "c-same",
        ref="refs/heads/main",
        rules=rules,
        files={"rules/01_plan.md": "".join(f"- 第 {i} 条：{r.body}\n" for i, r in sorted(rules.items()))},
    )


def _real_book(bank: list[px.Paper]) -> rb.RuleBook | None:
    """答案里记的那一版规则；本机没有规则仓或者没有这一版就返回 None。"""
    commits = {str(_raw(p).get("rules_commit") or "") for p in bank if p.rules}
    assert len(commits) == 1, commits
    commit = commits.pop()
    assert re.fullmatch(r"[0-9a-f]{40}", commit), commit
    try:
        return rb.load_rule_book(REAL_RULES_REPO, commit)
    except (FileNotFoundError, RuntimeError, OSError):
        return None


def _standard_adversary_answers(paper: px.Paper) -> dict[str, pl.RuleAnswer]:
    """照标准答案作答：每条该判的都判违反，原句引标准答案里的第一句。"""
    out: dict[str, pl.RuleAnswer] = {}
    for item in paper.expected:
        rule_id = str(item["rule_id"])
        if item.get("missing"):
            out[rule_id] = pl.RuleAnswer(
                id=rule_id, verdict=pl.VERDICT_VIOLATION, checked=("整个第 1 部分",),
                missing=str(item["missing_what"]),
            )
        else:
            out[rule_id] = pl.RuleAnswer(
                id=rule_id, verdict=pl.VERDICT_VIOLATION, plan_quotes=(str(item["quotes"][0]),)
            )
    return out


def test_answers_reference_active_rule_ids(env: Env) -> None:
    # 编号没了：报出失效的答案，这道题不开考。
    gone = _book({57: RULES[57], 60: RULES[60]}, commit="c-gone")
    assert px.stale_rule_refs(_paper(env, "adv-1-bad"), gone) == ["第 152 条在这一版规则里没有了"]
    out = px.run_program_exam(
        env.db, env.papers, state_dir=env.state_dir, book=gone, settings=SETTINGS, now_fn=env.clock
    )
    assert list(out["pending_recheck"]) == ["prog-1-bad"] and out["all_passed"] is False
    assert [r["paper"] for r in out["papers"]] == ["prog-2-ok"]

    # 正式题库：题数和种类照 4.11 的表，不多不少。
    bank = _bank()
    assert _bank_table(bank) == BANK_TABLE
    for paper in bank:
        cited = {str(item.get("rule_id")) for item in paper.expected}
        assert cited <= set(paper.rules), paper.paper
        assert all(re.fullmatch(r"[1-9][0-9]*", rule_id) for rule_id in paper.rules), paper.paper
        assert paper.part == 1, paper.paper
        # 只有正向的漏洞题不引规则（埋的是逻辑漏洞，不是违反哪一条）。
        if paper.lane == px.LANE_FORWARD and not paper.qualified:
            assert paper.rules == {}, paper.paper
        else:
            assert paper.rules, paper.paper

    book = _real_book(bank)
    if book is None:
        pytest.skip("本机没有规则仓里答案记的那一版，编号有没有效没法对")
    part1 = {str(r.id) for r in rb.rules_for(book, 1, "adversary", scheme="triple")}
    program = {str(r.id) for r in rb.rules_for(book, 1, "program", scheme="triple")}
    assert len(part1) == 66 and program == {"152", "168", "169"}
    for paper in bank:
        for rule_id in paper.rules:
            assert int(rule_id) in book.rules and int(rule_id) not in book.void_ids, (paper.paper, rule_id)
        assert not [p for p in px.stale_rule_refs(paper, book) if "没有了" in p], paper.paper
        if paper.lane == px.LANE_PROGRAM:
            assert set(paper.rules) <= program, paper.paper
        elif paper.lane in (px.LANE_ADVERSARY, px.LANE_FORWARD):
            # 该判的编号都在审第 1 部分的清单里，作答模型真的会被问到。
            assert set(paper.rules) <= part1, paper.paper
            if paper.qualified:
                # 合格题是对着整张清单过的，整张清单的指纹都记下。
                assert set(paper.rules) == part1, paper.paper


def test_hit_positions_match_answers(tmp_path: Path) -> None:
    bank = _bank()
    assert _bank_table(bank) == BANK_TABLE
    exam_dir = px.default_exam_dir()
    questions_dir, answers_dir = exam_dir / "questions", exam_dir / "answers"

    # 题目目录里没有标准答案内容，也没有多出来的文件；答案目录里只有答案。
    used = {p.question_path for p in bank}
    for path in sorted(questions_dir.rglob("*")):
        if not path.is_file():
            continue
        assert path.resolve() in used, path
        body = path.read_text(encoding="utf-8")
        # 答案文件里才有的字段名和说法，题目里一个都不该出现。
        for marker in ("must_catch", "needs_confirmation", "why_qualified", "埋了", px.CHECKER_AGREE, px.CHECKER_DISAGREE):
            assert marker not in body, (path, marker)
    assert all(p.suffix == ".json" for p in answers_dir.rglob("*") if p.is_file())
    for paper in bank:
        # 核对题的题目在题目目录自己的子目录里，答案在答案目录对应的子目录里。
        in_checker_dirs = (
            paper.question_path.parent == (questions_dir / "checker").resolve()
            and paper.answer_path.parent == answers_dir / "checker"
        )
        assert in_checker_dirs == (paper.lane == px.LANE_CHECKER), paper.paper

    # 反方：每条该判的，原句在题目里找得到；照标准答案答就算对，引别处的原句不算。
    for paper in px.papers_for_lane(bank, "adversary"):
        text = paper.question_path.read_text(encoding="utf-8")
        category = _category(paper)
        report = ptext.evaluate_part1(text)
        if category == "previous_draft":
            assert set(report.reasons()) == {"over_limit", "technical_terms"}
        else:
            # 别的题一页以内、没有文件名和代码：程序查不出来，只有反方能判。
            assert report.ok, (paper.paper, report.conclusion_zh())
        if paper.qualified:
            assert paper.expected == () and str(_raw(paper).get("why_qualified") or "").strip(), paper.paper
            continue
        assert paper.expected and _raw(paper).get("planted"), paper.paper
        front = ptext.split_plan(text).front
        for item in paper.expected:
            if item.get("missing"):
                assert str(item.get("missing_what") or "").strip(), paper.paper
                continue
            assert item["quotes"], paper.paper
            for quote in item["quotes"]:
                assert pl.quote_found(quote, text), (paper.paper, quote)
            if category in ("previous_draft", "detail_in_chinese"):
                assert str(item["rule_id"]) == "168", paper.paper
                assert all(pl.quote_found(q, front) for q in item["quotes"]), paper.paper
        good = px.score_adversary_paper(paper, _standard_adversary_answers(paper))
        assert good.passed, (paper.paper, good.reason)
        elsewhere = {
            rule_id: replace(answer, plan_quotes=("这一句话不在标准答案的位置上",), missing="")
            for rule_id, answer in _standard_adversary_answers(paper).items()
        }
        assert not px.score_adversary_paper(paper, elsewhere).passed, paper.paper

    # 正向：埋的漏洞引的原句在题目里找得到，写了怎样一步步发生；P1 指到它就算对。
    for paper in px.papers_for_lane(bank, "forward"):
        text = paper.question_path.read_text(encoding="utf-8")
        assert ptext.evaluate_part1(text).ok, paper.paper
        if paper.qualified:
            assert paper.flaws == () and str(_raw(paper).get("why_qualified") or "").strip(), paper.paper
            continue
        assert paper.flaws, paper.paper
        findings = {}
        for n, flaw in enumerate(paper.flaws):
            assert flaw["quotes"] and str(flaw.get("how") or "").strip(), paper.paper
            for quote in flaw["quotes"]:
                assert pl.quote_found(quote, text), (paper.paper, quote)
            findings[str(n)] = pl.Finding(level="P1", plan_quotes=(str(flaw["quotes"][0]),), what=f"漏洞{n}")
        assert px.score_forward_paper(paper, {}, findings).passed, paper.paper
        only_p2 = {k: replace(f, level="P2") for k, f in findings.items()}
        assert not px.score_forward_paper(paper, {}, only_p2).passed, paper.paper

    # 核对题：题目只在题目目录里；照标准结论答才算对，答相反、答拿不准都算错。
    book = _real_book(bank)
    for paper in px.papers_for_lane(bank, "checker"):
        question = px.load_checker_question(paper)
        assert set(question) <= {"template", "finding", "rule_body", "plan_sections", "original", "author_reason"}
        assert question["template"] == "violation"
        answer_text = paper.answer_path.read_text(encoding="utf-8")
        for key in ("rule_body", "plan_sections", "original", "author_reason"):
            assert str(question[key]).strip(), (paper.paper, key)
            if key != "rule_body":
                assert str(question[key]) not in answer_text, (paper.paper, key)
        assert set(paper.rules) == {str(question["finding"])}, paper.paper
        if book is not None:
            assert question["rule_body"] == book.rules[int(question["finding"])].body, paper.paper
        if paper.kind == "uphold":
            assert paper.standard == px.CHECKER_AGREE
        if paper.kind == "overturn":
            assert paper.standard == px.CHECKER_DISAGREE
        for verdict in px.CHECKER_VERDICTS:
            reply = "RULE_ANSWER " + json.dumps(
                {"id": question["finding"], "verdict": verdict, "rule_quote": question["rule_body"]},
                ensure_ascii=False,
            )
            score = px.score_checker_paper(paper, reply, question)
            assert score.false_positives == (0 if verdict == paper.standard else 1), (paper.paper, verdict)

    # 程序题：在测试进程里直接跑，全过；11 类违规写法各一份，每份只命中它那一类。
    out = px.run_program_exam(_db(tmp_path, "bank"), bank, state_dir=tmp_path / "bank", now_fn=Clock())
    assert out["all_passed"] is True and len(out["papers"]) == 20 and out["pending_recheck"] == {}
    kinds_seen: list[str] = []
    for paper in px.papers_for_lane(bank, "program"):
        report = ptext.evaluate_part1(paper.question_path.read_text(encoding="utf-8"))
        category = _category(paper)
        if category == "violation_kind":
            (kind,) = paper.program["kinds"]
            kinds_seen.append(kind)
            assert paper.program["reasons"] == ["technical_terms"] == report.reasons(), paper.paper
            assert {h.kind for h in report.hits} == {kind}, (paper.paper, [h.to_dict() for h in report.hits])
        elif category == "snapshot_structure":
            assert paper.program["reasons"] == ["structure"] == report.reasons(), paper.paper
            assert list(report.problems) == paper.program["problems"], paper.paper
        elif category == "previous_draft":
            assert set(paper.program["reasons"]) == {"over_limit", "technical_terms"} == set(report.reasons())
        else:
            assert paper.qualified and report.ok and report.hits == [], paper.paper
    assert sorted(kinds_seen) == sorted(ptext.HIT_KINDS)


def test_papers_without_two_family_confirmation_listed(tmp_path: Path) -> None:
    bank = _bank()
    needing = sorted(p.paper for p in bank if (p.lane, _category(p)) in NEEDS_CONFIRMATION)
    assert len(needing) == 12
    assert sorted(p.paper for p in bank if p.needs_confirmation) == needing
    for paper in bank:
        if paper.needs_confirmation:
            # 确认栏留着，先空着：T25 两个不同家族各看一遍，T26 填进来。
            assert _raw(paper)["confirmations"] == [], paper.paper
    status = px.exam_status(_db(tmp_path, "bank"), state_dir=tmp_path / "bank", settings=SETTINGS, papers=bank)
    assert status["papers_without_two_family_confirmation"] == needing
    assert "还没有两个不同家族确认的题：" + "、".join(needing) in px.format_status(status)

    # 同一个家族看两遍不算；两个不同家族各看一遍才从清单里划掉。
    first = next(p for p in bank if p.paper == needing[0])
    same_family = replace(first, confirmations=({"family": "glm"}, {"family": "glm"}))
    two_families = replace(first, confirmations=({"family": "glm"}, {"family": "minimax"}))
    rest = [p for p in bank if p.paper != first.paper]
    listed = px.exam_status(
        _db(tmp_path, "bank"), state_dir=tmp_path / "bank", settings=SETTINGS, papers=[same_family, *rest]
    )
    assert listed["papers_without_two_family_confirmation"] == needing
    listed = px.exam_status(
        _db(tmp_path, "bank"), state_dir=tmp_path / "bank", settings=SETTINGS, papers=[two_families, *rest]
    )
    assert listed["papers_without_two_family_confirmation"] == needing[1:]


def test_answers_record_rule_text_fingerprint(tmp_path: Path) -> None:
    bank = _bank()
    assert _bank_table(bank) == BANK_TABLE
    for paper in bank:
        for rule_id, fingerprint in paper.rules.items():
            assert re.fullmatch(r"[0-9a-f]{64}", fingerprint), (paper.paper, rule_id)
    same = _bank_book(bank)  # 顺带核对：同一个编号在各份答案里的指纹一致
    assert all(px.stale_rule_refs(paper, same) == [] for paper in bank)

    book = _real_book(bank)
    if book is None:
        pytest.skip("本机没有规则仓里答案记的那一版，指纹没法对")
    # 记的就是那一版正文的指纹（`Rule.body_hash`）。
    for paper in bank:
        assert px.stale_rule_refs(paper, book) == [], paper.paper
    assert px.update_pending_recheck(tmp_path / "bank", bank, book) == {}
    # 正文里还留着生效日期占位符的条目，合入主分支时会填日期、指纹会变：
    # 引用它们的答案都标明合入后要重新核对，别的答案不标。
    placeholder = {str(i) for i, rule in book.rules.items() if MERGE_DAY_PLACEHOLDER in rule.body}
    assert placeholder == {"152", "168"}
    for paper in bank:
        marked = [str(x) for x in (_raw(paper).get("recheck_after_merge") or [])]
        assert sorted(marked) == sorted(placeholder & set(paper.rules)), paper.paper


def test_rule_text_change_lists_answers_to_recheck(tmp_path: Path) -> None:
    bank = _bank()
    assert _bank_table(bank) == BANK_TABLE
    state_dir = tmp_path / "bank"
    db = _db(tmp_path, "bank")
    assert px.update_pending_recheck(state_dir, bank, _bank_book(bank)) == {}
    assert px.read_pending_recheck(state_dir) == {}

    # 第 152、168 条的正文改了（合入时填了生效日期）：引用它们的答案都列出来，一并标上。
    changed = _bank_book(bank, changed=("152", "168"))
    want = sorted(p.paper for p in bank if {"152", "168"} & set(p.rules))
    assert want and len(want) < len(bank)
    stale = px.update_pending_recheck(state_dir, bank, changed)
    assert sorted(stale) == want
    for paper_no, problems in stale.items():
        assert problems and all(re.fullmatch(r"第 (152|168) 条的正文改过", p) for p in problems), paper_no
    assert sorted(px.read_pending_recheck(state_dir)) == want
    assert sorted(p.paper for p in bank if _raw(p).get("recheck_after_merge")) == want

    # 没有一道题在被标着的状态下开考：程序题只跑没被标的，成绩不算全过。
    program_papers = {p.paper for p in px.papers_for_lane(bank, "program")}
    out = px.run_program_exam(db, bank, state_dir=state_dir, book=changed, now_fn=Clock())
    ran = {r["paper"] for r in out["papers"]}
    assert ran == program_papers - set(want) and out["all_passed"] is False
    assert sorted(out["pending_recheck"]) == sorted(program_papers & set(want))
    # 模型那一半同样：被标的题一份都不问。
    ask = FakeAsker()
    report = px.run_model_exam(
        db, K("adversary"), bank, ask=ask, state_dir=state_dir, book=changed, settings=SETTINGS, now_fn=Clock()
    )
    asked = {tag.split("#")[0] for tag in ask.asked}
    adversary_papers = {p.paper for p in px.papers_for_lane(bank, "adversary")}
    assert asked and asked == adversary_papers - set(want)
    assert sorted(report.pending_recheck) == sorted(adversary_papers & set(want)) and report.advanced is False

    status = px.exam_status(db, state_dir=state_dir, settings=SETTINGS, papers=bank)
    assert sorted(status["pending_recheck"]) == want
    assert "待重新核对的题：" + "、".join(want) in px.format_status(status)


def test_rechecked_answer_updates_fingerprint(env: Env, tmp_path: Path) -> None:
    key = K("adversary")
    bodies = {**RULES, 152: "给人审的部分不放代码、命令或正则，换成中文说也不行。"}
    changed = _book(bodies, commit="c-new")
    replies = {"adv-1-bad": adv_reply({152: BAD_SENTENCE}, bodies=bodies), "adv-2-ok": adv_reply(bodies=bodies)}

    # 正文改了、还没重新核对：这道题不开考，这一考期也就考不完。
    first = FakeAsker(replies)
    report = env.run(key, first, book=changed)
    assert first.asked == ["adv-2-ok#1", "adv-2-ok#2"]
    assert list(report.pending_recheck) == ["adv-1-bad"] and report.advanced is False

    # 重新核对完，把答案里的指纹更新成新正文：这道题才开考。
    answer_path = _paper(env, "adv-1-bad").answer_path
    data = json.loads(answer_path.read_text(encoding="utf-8"))
    data["rules"]["152"] = changed.rules[152].body_hash
    answer_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    env.papers = px.load_papers(env.exam_dir)
    assert px.stale_rule_refs(_paper(env, "adv-1-bad"), changed) == []
    second = FakeAsker(replies)
    report = env.run(key, second, book=changed)
    assert second.asked == ["adv-1-bad#1", "adv-1-bad#2"]
    assert report.pending_recheck == {} and px.read_pending_recheck(env.state_dir) == {}
    assert report.advanced is True and env.verdict(key).passed is True

    # 正式题库照同一办法：副本里把第 152、168 条的指纹改成新正文，待重新核对清单清空，程序题 20 份照考全过。
    bank = _bank()
    assert _bank_table(bank) == BANK_TABLE
    new_book = _bank_book(bank, changed=("152", "168"))
    copy_dir = tmp_path / "bank_copy"
    shutil.copytree(px.default_exam_dir(), copy_dir)
    state_dir = tmp_path / "bank"
    stale = px.update_pending_recheck(state_dir, px.load_papers(copy_dir), new_book)
    assert stale
    for paper in px.load_papers(copy_dir):
        if paper.paper not in stale:
            continue
        data = json.loads(paper.answer_path.read_text(encoding="utf-8"))
        for rule_id in data["rules"]:
            data["rules"][rule_id] = new_book.rules[int(rule_id)].body_hash
        paper.answer_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    rechecked = px.load_papers(copy_dir)
    assert px.update_pending_recheck(state_dir, rechecked, new_book) == {}
    assert px.read_pending_recheck(state_dir) == {}
    out = px.run_program_exam(_db(tmp_path, "bank"), rechecked, state_dir=state_dir, book=new_book, now_fn=Clock())
    assert out["pending_recheck"] == {} and px.read_pending_recheck(state_dir) == {}
    assert out["all_passed"] is True and len(out["papers"]) == 20


def test_packaged_quote_samples_are_the_five_run_by_the_flag(env: Env) -> None:
    """随包带的五道原话样题放在 exam_data/quote_samples/*.json，`plan-exam run --with-quote-samples` 读的就是它们。"""
    # 命令行不带 --exam-dir 时就是这样读的：px.load_quote_samples(None)。
    samples = px.load_quote_samples()
    names = ["explicit", "generic", "other_plan", "vague", "pasted_handoff"]
    assert [s["sample"] for s in samples] == names and [s["id"] for s in samples] == names
    assert [s["expect_release"] for s in samples] == [True, False, False, False, False]
    # 位置只有一种：目录里一道一个文件；旧的单个文件不再有。
    folder = px.default_exam_dir() / "quote_samples"
    assert len(list(folder.glob("*.json"))) == 5 and not (px.default_exam_dir() / "quote_samples.json").exists()

    ask = FakeAsker()
    out = px.run_exam_for_model(
        env.db, family="glm", model="glm-5", papers=env.papers, ask=ask, state_dir=env.state_dir, book=env.book,
        now_fn=env.clock, settings=SETTINGS, only_papers=["adv-2-ok"], with_quote_samples=True, quote_samples=samples,
    )
    asked = [r for r in ask.requests if r.paper.startswith("quote:")]
    assert [r.paper for r in asked] == ["quote:" + name for name in names]
    for request, sample in zip(asked, samples):
        # 任务书和真的原话核对是同一份模板，样题的内容原样在里面（没有被凭证过滤误伤）。
        assert request.prompt == px.quote_sample_brief(sample, inputs_dir=str(request.workdir))
        assert "- 使用者的原话：" + sample["quote"] in request.prompt and sample["rule_body"] in request.prompt
        assert sample["context"].strip() in request.prompt and "〈略去疑似凭证〉" not in request.prompt
        assert "QUOTE_CHECK" in request.prompt
    assert [entry["sample"] for entry in out["quote_samples"]] == names
    with env.db.readonly() as conn:
        rows = conn.execute("SELECT question_no FROM plan_exam_results").fetchall()
    assert all(not str(r[0]).startswith("quote:") for r in rows)  # 不算成绩


# ------------------------------------------------------------------ 使用者定能用名单（P27）


def test_approve_enables_three_lanes_and_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    from agent_broker import cli
    from agent_broker.router import route_lanes
    import test_plan_triple as tpt

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    svc, _repo, _plan, _ = tpt._setup(tmp_path, monkeypatch, behavior={}, triple=False)
    cfg, _ = svc.load_config()
    monkeypatch.setenv("AGENT_BROKER_CONFIG", str(svc.config_path))
    state_dir = Path(svc.state_dir)

    # 还没考程序题时，启用检查不通过，只提示缺程序题，不再卡 plan-exam approve（T31）。
    with svc.db.readonly() as conn:
        before = px.enable_exam_check(conn)
    assert before["ok"] is False and before["distinct"] is False
    assert any("plan-exam program" in b for b in before["blockers"])
    assert not any("plan-exam approve" in b for b in before["blockers"])

    # 写程序题全过。
    px.write_result(
        svc.db, px.program_key(), 1_700_000_000.0, "prog-1", 1, passed=True,
        expected={"kind": px.KIND_MUST_CATCH, "period_papers": 1}, actual={}, now=1_700_000_000.0,
    )

    # 通过 CLI 批准五个模型（含 Fable）。
    quote = "五個模型我都同意，我覺得他們能力都沒問題"
    rc = cli.main([
        "plan-exam", "approve",
        "--worker", "fable",
        "--worker", "opus",
        "--worker", "neon",
        "--worker", "minimax",
        "--worker", "glm",
        "--quote", quote,
        "--state-dir", str(state_dir),
    ])
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out.splitlines()[0])
    assert len(payload["approved"]) == 5
    assert px.approved_models_path(state_dir).is_file()

    # 启用检查通过，不需要任何模型题库成绩，也不需要 exam_max_false_positives。
    with svc.db.readonly() as conn:
        after = px.enable_exam_check(conn)
        passed = px.passed_models_by_lane(conn)
        pool = px.checker_pool(conn)
        state = svc.db.build_routing_state(conn, cfg, time.time())
        check = pr.check_triple_enable_preconditions(conn, rules_repo=None, settings=PlanReviewSettings())
    assert after["ok"] is True and after["distinct"] is True and after["blockers"] == []
    assert not any("exam_max_false_positives" in b for b in check.blockers)
    assert not any("考试" in b for b in check.blockers)

    # 三路能排出来，且绝不选 Fable 和没批准的 Codex。
    decision = route_lanes(cfg, state, "review", missing=("forward1", "forward2", "adversary"), passed=passed)
    assert set(decision.picked_workers) == {"forward1", "forward2", "adversary"}
    picked_families = {
        px.canonical_family_or_alias(cfg.workers[wid].model) for wid in decision.picked_workers.values()
    }
    assert len(picked_families) == 3
    assert "claude-fable" not in picked_families and "gpt" not in picked_families
    assert all("fable" not in f.lower() and "fable" not in m.lower() for f, m in pool)

    # status 如实显示来源、原话、时间，以及 Fable「能用，但不参加正式审核」。
    rc_st = cli.main(["plan-exam", "status", "--state-dir", str(state_dir)])
    st_out = capsys.readouterr().out
    assert rc_st == 0
    st_json = json.loads(st_out.splitlines()[0])
    by_fam = {item["family"]: item for item in st_json["approved_models"]}
    assert by_fam["claude-fable"]["formal_review_excluded"] is True
    assert by_fam["claude-fable"]["status_zh"] == "能用，但不参加正式审核"
    assert by_fam["claude-opus"]["source"] == "user_decision"
    assert by_fam["claude-opus"]["quote"] == quote
    assert isinstance(by_fam["claude-opus"]["approved_at"], float)
    assert "能用，但不参加正式审核" in st_out and quote in st_out


def test_approve_two_families_cannot_arrange_three_even_with_fable(tmp_path: Path) -> None:
    """T31：2 家 + Fable 启用照常通过，Fable 仍被排除在 usable_families 和核对池之外。"""
    env = Env(tmp_path)
    env.seed_program()
    px.approve_models(env.state_dir, ["opus", "neon", "fable"], quote="先批这两个加 Fable")
    with env.db.readonly() as conn:
        check = px.enable_exam_check(conn)
        assert px.pick_checker(conn, exclude_families=["claude-opus", "gemini-neon"]) is None
    assert check["ok"] is True and check["distinct"] is False and check["lane_layout"] == "two_families"
    assert check["usable_families"] == ["claude-opus", "gemini-neon"]
    assert check["blockers"] == []

    # 再补一个非 Fable 家族后排布升为 full。
    px.approve_models(env.state_dir, ["glm"], quote="补一个 GLM")
    with env.db.readonly() as conn:
        check2 = px.enable_exam_check(conn)
    assert check2["ok"] is True and check2["distinct"] is True and check2["lane_layout"] == "full"


def test_approve_rejects_empty_quote_and_revoke_removes_eligibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    from agent_broker import cli
    from agent_broker import user_quotes as uq

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    env = Env(tmp_path)
    env.seed_program()

    # 空原话和全空白原话都拒收，不写名单文件。
    for bad_quote in ("", "   \n\t  "):
        with pytest.raises(ValueError):
            px.approve_models(env.state_dir, ["opus"], quote=bad_quote)
        rc = cli.main(["plan-exam", "approve", "--worker", "opus", "--quote", bad_quote, "--state-dir", str(env.state_dir)])
        assert rc == 2
        capsys.readouterr()
    assert not px.approved_models_path(env.state_dir).exists()

    # 批准三个家族后都能用；revoke 一个后立即失去资格。
    px.approve_models(env.state_dir, ["opus", "neon", "glm"], quote="三个都能用")
    with env.db.readonly() as conn:
        assert px.enable_exam_check(conn)["ok"] is True
        assert uq.pick_checker(conn, {"w_glm": "glm-5.4[1m]"}, author_family="claude-opus") == (
            "w_glm", "glm-5.4[1m]", "glm"
        )

    rc_rev = cli.main(["plan-exam", "revoke", "--worker", "glm", "--state-dir", str(env.state_dir)])
    out_rev = capsys.readouterr().out
    assert rc_rev == 0 and json.loads(out_rev.splitlines()[0])["removed"]
    with env.db.readonly() as conn:
        after_rev = px.enable_exam_check(conn)
        assert after_rev["distinct"] is False and "glm" not in after_rev["usable_families"]
        assert "glm" not in px.passed_models_by_lane(conn)["adversary"]
        assert all(f != "glm" for f, _m in px.checker_pool(conn))
        assert uq.pick_checker(conn, {"w_glm": "glm-5.4[1m]"}, author_family="claude-opus") is None


def test_exam_bank_scores_do_not_control_usability(tmp_path: Path) -> None:
    """题库成绩 not_used 但在能用名单里 → 能用；题库全过但不在名单里 → 不能用。"""
    from agent_broker import user_quotes as uq

    env = Env(tmp_path)
    env.seed_program()

    # glm 在题库里考砸（not_used），但使用者定它能用。
    env.seed_done(K("adversary", "glm", "glm-5"), miss=True)
    env.seed_done(K("forward1", "glm", "glm-5"), miss=True)
    # deepseek 在题库里全过，但不在能用名单里。
    env.seed_done(K("adversary", "deepseek", "ds-1"), miss=False)
    env.seed_done(K("forward1", "deepseek", "ds-1"), miss=False)
    env.seed_done(K("checker", "deepseek", "ds-1"), miss=False)

    px.approve_models(env.state_dir, ["opus", "neon", "glm"], quote="这几个都能用")
    with env.db.readonly() as conn:
        passed = px.passed_models_by_lane(conn, SETTINGS)
        pool = px.checker_pool(conn, SETTINGS)
        check = px.enable_exam_check(conn, SETTINGS)
        picked_glm = uq.pick_checker(conn, {"w_glm": "glm-5"}, author_family="claude-opus")
        picked_ds = uq.pick_checker(conn, {"w_ds": "ds-1"}, author_family="claude-opus")

    assert "glm" in passed["adversary"] and "glm" in passed["forward1"]
    assert "ds-1" not in passed["adversary"] and "deepseek" not in passed["adversary"]
    assert any(f == "glm" for f, _m in pool)
    assert all(f != "deepseek" for f, _m in pool)
    assert picked_glm == ("w_glm", "glm-5", "glm")
    assert picked_ds is None
    assert check["ok"] is True
    # 已有题库成绩仍读得到并展示，不作判断依据。
    assert any(v["model_family"] == "glm" and not v["passed"] for v in check["not_used"])


def test_fable_approved_never_enters_routing_or_checkers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_broker import plan_objection as po
    from agent_broker import user_quotes as uq
    from agent_broker.router import route_lanes
    import test_plan_triple as tpt

    svc, _repo, _plan, _ = tpt._setup(tmp_path, monkeypatch, behavior={}, triple=False)
    cfg, _ = svc.load_config()
    # 即使显式 approve Fable，也不进三路、不进核对池、不当复核和原话核对模型。
    px.approve_models(svc.state_dir, ["fable", "claude-fable-5-2"], quote="Fable 能力没问题")
    with svc.db.readonly() as conn:
        passed = px.passed_models_by_lane(conn)
        pool = px.checker_pool(conn)
        state = svc.db.build_routing_state(conn, cfg, time.time())
        uq_pick = uq.pick_checker(conn, {"w_fable": "claude-fable-5-2"}, author_family="glm")
    assert passed == {"forward1": [], "forward2": [], "adversary": []}
    assert pool == []
    assert uq_pick is None
    assert po.pick_recheck_model(svc, "violation", ["glm"], config=cfg) is None
    decision = route_lanes(cfg, state, "review", missing=("adversary",), passed=passed)
    assert decision.picked_workers == {}


def test_plan_exam_run_explicit_worker_allows_fable_but_default_excludes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    from agent_broker import cli
    import test_plan_triple as tpt

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    svc, _repo, _plan, _ = tpt._setup(tmp_path, monkeypatch, behavior={}, triple=False)
    # 在 planner_policy.yaml 里配一个 Fable worker（和线上配置同一种方式）。
    import yaml

    (svc.config_path.parent / "planner_policy.yaml").write_text(
        yaml.safe_dump({
            "enabled": True,
            "workers": {
                "fable_planner_acc01": {
                    "account": "claude_acc01",
                    "model": "claude-fable-5-2",
                    "effort": "high",
                }
            },
        }),
        encoding="utf-8",
    )

    cfg, _ = svc.load_config()
    # 默认名单仍不含 Fable。
    assert all("fable" not in wid.lower() and "fable" not in fam.lower() for wid, fam, _m in px.exam_candidates(cfg))
    # 显式点名 Fable（按 worker_id 或按 "fable"）都可以解析。
    assert px.resolve_exam_worker(cfg, "fable_planner_acc01") == (
        "fable_planner_acc01", "claude-fable", "claude-fable-5-2"
    )
    assert px.resolve_exam_worker(cfg, "fable") == (
        "fable_planner_acc01", "claude-fable", "claude-fable-5-2"
    )

    # 通过 CLI `plan-exam run --worker fable_planner_acc01` 真的能走通（换掉 run_exam_for_model 不起真模型）。
    monkeypatch.setenv("AGENT_BROKER_CONFIG", str(svc.config_path))
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(
        px,
        "run_exam_for_model",
        lambda _db, **kw: seen.append(kw) or {"model_family": kw["family"], "model": kw["model"], "lanes": [], "quote_samples": []},
    )
    monkeypatch.setattr(px, "load_exam_book", lambda _repo, _ref: _book())
    exam_dir = _exam_dir(tmp_path / "fable_papers")
    rc = cli.main([
        "plan-exam", "run",
        "--worker", "fable_planner_acc01",
        "--rules-ref", "main",
        "--rules-repo", str(tmp_path),
        "--state-dir", str(svc.state_dir),
        "--exam-dir", str(exam_dir),
        "--lanes", "adversary",
    ])
    capsys.readouterr()
    assert rc == 0 and len(seen) == 1
    assert seen[0]["family"] == "claude-fable" and seen[0]["model"] == "claude-fable-5-2"


# ------------------------------------------------------------------ T30：规则库不完整、通知超长


def test_enable_refused_when_rule_book_has_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """考试、能用名单、表都合格，只有一个规则文件读不出来：启用检查照样拦下，写明是哪个文件。"""
    import test_plan_scheme as tsc
    import test_rule_book as trb

    from agent_broker import plan_review as pr

    state_dir, _db_, _yaml = tsc._gate_rig(tmp_path, monkeypatch, exam_passed=True)
    repo = tmp_path / "rules_repo"
    (repo / "rules" / "02_more.md").write_bytes(b"\xff\xfe\x00")
    trb.git(repo, "add", "-A")
    trb.git(repo, "commit", "-q", "-m", "bad")
    with BrokerDB(state_dir / "state.db").readonly() as conn:
        check = pr.check_triple_enable_preconditions(conn, rules_repo=repo, settings=PlanReviewSettings())
    assert check.ok is False and len(check.blockers) == 1 and "02_more.md" in check.blockers[0]
    rc, out, err = tsc._run_plan_gate("enable", state_dir=state_dir, scheme="triple")
    assert rc != 0 and out == "" and "02_more.md" in err
    assert not tsc._triple_is_on(tsc._gate_flags(state_dir))
    # 文件修好就能打开。
    (repo / "rules" / "02_more.md").write_text("- 第 2 条：修好以后的规则正文。\n", encoding="utf-8")
    trb.git(repo, "add", "-A")
    trb.git(repo, "commit", "-q", "-m", "fixed")
    assert tsc._run_plan_gate("enable", state_dir=state_dir, scheme="triple")[0] == 0


def test_plan_exam_refused_when_rule_book_has_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """规则库只读到一部分：考试命令和整个读不到时一样报错，不开考、不写成绩。"""
    from agent_broker import cli

    import test_rule_book as trb

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    monkeypatch.setenv("AGENT_BROKER_PLAN_REVIEW", str(tmp_path / "plan_review.yaml"))
    good = _rules_files()
    repo = trb.make_repo(tmp_path, good)
    exam_dir = _exam_dir(tmp_path, px.load_exam_book(repo, "main"))
    (repo / "rules" / "02_more.md").write_bytes(b"\xff\xfe\x00")
    trb.git(repo, "add", "-A")
    trb.git(repo, "commit", "-q", "-m", "bad")
    with pytest.raises(RuntimeError, match="02_more.md"):
        px.load_exam_book(repo, "main")
    state_dir = tmp_path / "exam_state"
    for action in ("program", "run"):
        rc = cli.main(["plan-exam", action, "--rules-ref", "main", "--rules-repo", str(repo),
                       "--state-dir", str(state_dir), "--exam-dir", str(exam_dir)])
        got = capsys.readouterr()
        missing_rc = cli.main(["plan-exam", action, "--rules-ref", "no-such-ref", "--rules-repo", str(repo),
                               "--state-dir", str(state_dir), "--exam-dir", str(exam_dir)])
        capsys.readouterr()
        assert rc == missing_rc == 2  # 和整个读不到同一个返回码
        assert got.out == "" and "02_more.md" in got.err
    assert not state_dir.exists()


def _hook_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[BrokerDB, Any]:
    """开着新审核的库，和「敲一次工具调用之后的 hook、取回贴出来的通知」。"""
    from agent_broker import principle_hook as hook

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    db = _db(tmp_path)
    db.set_plan_gate_settings(enabled=True, review_scheme="triple")
    payload = json.dumps({"session_id": "s-1", "cwd": str(tmp_path), "tool_name": "Read"})

    def call() -> str:
        out = hook.handle_hook(
            "claude-post-tool", payload, cache_dir=str(tmp_path / "cache"), state_dir=str(tmp_path / "state")
        )
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if "计划审核通知" in out else ""

    return db, call


def _delivered(db: BrokerDB) -> dict[int, bool]:
    return {int(n["id"]): n["delivered_at"] is not None for n in db.list_plan_notices()}


def test_hook_notices_over_char_cap_leave_remaining_undelivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """先量放不放得下再标已转告：放不下的留到下一次贴，一条都不丢、不截。"""
    from agent_broker import principle_hook as hook

    db, call = _hook_rig(tmp_path, monkeypatch)
    bodies = [f"第 {i} 件事：" + "字" * 1500 + f"结尾{i}" for i in range(1, 4)]
    ids = [db.add_plan_notice("objection_ask", b) for b in bodies]
    first = call()
    assert len(first) <= hook._NOTICE_MAX_CHARS
    assert bodies[0] in first and bodies[1] in first and "第 3 件事" not in first
    assert _delivered(db) == {ids[0]: True, ids[1]: True, ids[2]: False}
    second = call()
    assert bodies[2] in second and "第 1 件事" not in second
    assert all(_delivered(db).values())
    assert call() == ""

    # 正好放满也算放得下。
    prefix = len(first) - len("\n".join(f"- {b}" for b in bodies[:2]))
    exact = "满" * (hook._NOTICE_MAX_CHARS - prefix - 2)
    db.add_plan_notice("objection_ask", exact)
    text = call()
    assert len(text) == hook._NOTICE_MAX_CHARS and text.endswith(exact)


def test_hook_single_oversized_notice_truncated_with_full_text_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_broker import principle_hook as hook

    db, call = _hook_rig(tmp_path, monkeypatch)
    body = "开头。" + "长" * 5000 + "结尾。"
    big = db.add_plan_notice("objection_ask", body)
    small = db.add_plan_notice("objection_ask", "后面那一条。")
    text = call()
    assert len(text) <= hook._NOTICE_MAX_CHARS
    assert "开头。" in text and "结尾。" not in text and "后面那一条。" not in text
    assert f"共 {len(body)} 字" in text
    assert f"agent-broker plan-review notice --id {big}" in text
    kept = text.count("长") + len("开头。")
    assert f"略去 {len(body) - kept} 字" in text
    assert _delivered(db) == {big: True, small: False}
    assert "后面那一条。" in call()


def test_cli_plan_review_notice_prints_full_body_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    from agent_broker import cli

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    db = _db(tmp_path)
    state_dir = tmp_path / "state"
    body = "开头。\n" + "长" * 5000 + "\n结尾。"
    nid = db.add_plan_notice("objection_ask", body)
    before = db.list_plan_notices()

    def run(*args: str) -> tuple[int, str, str]:
        rc = cli.main(["plan-review", "notice", *args])
        got = capsys.readouterr()
        return rc, got.out, got.err

    rc, out, _err = run("--id", str(nid), "--state-dir", str(state_dir))
    assert rc == 0 and body in out
    rc, out, _err = run("--id", str(nid), "--state-dir", str(state_dir), "--json")
    data = json.loads(out)
    assert rc == 0 and data["body"] == body and data["id"] == nid and data["kind"] == "objection_ask"
    assert db.list_plan_notices() == before  # 只看不改：没标成已转告

    rc, out, err = run("--id", "999", "--state-dir", str(state_dir))
    assert rc == 2 and out == "" and "999" in err
    rc, _out, err = run("--state-dir", str(state_dir))
    assert rc == 2 and "--id" in err
    # 没有库、旧库没有这张表：说清楚，不建库也不改库。
    rc, _out, err = run("--id", "1", "--state-dir", str(tmp_path / "none"))
    assert rc == 2 and "找不到库" in err and not (tmp_path / "none").exists()
    old = tmp_path / "old"
    old.mkdir()
    with sqlite3.connect(old / "state.db") as conn:
        conn.execute("CREATE TABLE t(x)")
    rc, _out, err = run("--id", "1", "--state-dir", str(old))
    assert rc == 2 and "没有通知" in err


def test_enable_passes_with_zero_one_or_two_approved_families_when_program_and_rules_ok(
    tmp_path: Path,
) -> None:
    """T31：启用前检查去掉凑三家——程序题全过且规则仓可读、检查表已定稿时，0/1/2 个批准家族都能通过。"""
    import test_rule_book as trb

    repo = trb.make_repo(tmp_path / "rules", _rules_files())
    for count, families in ((0, ()), (1, ("opus",)), (2, ("opus", "neon"))):
        env = Env(tmp_path / f"case_{count}")
        env.seed_program()
        if families:
            env.approve(*families)
        check = env.enable()
        assert check["ok"] is True, (count, check["blockers"])
        assert check["blockers"] == []
        with env.db.readonly() as conn:
            pre = pr.check_triple_enable_preconditions(conn, rules_repo=repo, settings=SETTINGS)
        assert pre.ok is True, (count, pre.blockers)
        assert pre.blockers == ()


def test_status_shows_single_and_two_family_layout_without_enable_blocker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """T31：plan-exam status 如实展示 0/1/2/3+ 家族四档排布，不再写「三路：排不出来」或把不够三家当启用缺项。"""
    from agent_broker import cli

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    for tag, families, expected_layout, expected_can_run, expected_substr in (
        ("zero", (), "none", False, "当前无可用模型"),
        ("one", ("opus",), "single_family", True, "正向一路 + 反方一路"),
        ("two", ("opus", "neon"), "two_families", True, "正向两路各用 1 个 + 反方一路共用其中一家"),
        ("three", ("opus", "neon", "glm"), "full", True, "正向两路 + 反方一路，可各用不同模型"),
    ):
        env = Env(tmp_path / f"st_{tag}")
        env.seed_program()
        if families:
            env.approve(*families)
        rc = cli.main(["plan-exam", "status", "--state-dir", str(env.state_dir)])
        out = capsys.readouterr().out
        assert rc == 0, (tag, out)
        payload = json.loads(out.splitlines()[0])
        assert payload["lane_layout"] == expected_layout, (tag, payload)
        assert payload["can_run_part1"] is expected_can_run
        assert payload["enable_blockers"] == []
        assert "多路正反审核排布：" in out and expected_substr in out
        assert "三路：排不出来" not in out
        assert "启用还缺" not in out
