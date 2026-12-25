"""考试诊断：程序题判分、成绩表只读汇总与本地诊断（计划 4.11，T32e）。

按 T32e / P27 / P30 口径，考试不再是常设关卡：
- 启用多路正反审核不再查考试成绩或模型能用名单；
- 不再有定期自动再考，不再保留 `plan-exam run / import / approve / revoke`；
- 程序检查由平常的 pytest 单元测试守着，`plan-exam program` 与 `plan-exam status` 保留作本地只读/诊断命令，不拦启用；
- 规则正文改字不会把程序题标为失效。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Callable, Iterable, Mapping, Sequence
import uuid

from agent_broker import plan_lanes as pl
from agent_broker import plan_text
from agent_broker import plan_triple
from agent_broker import rule_book as rb

# 历史考试任务在 tasks.origin 里写的值（统计里和 benchmark 一起排除）。
EXAM_ORIGIN = "plan_exam"

LANE_PROGRAM = "program"
LANE_FORWARD = "forward1"
LANE_ADVERSARY = "adversary"
FORWARD_LANES = ("forward1", "forward2")
# 答案文件里「考哪一路」的写法 → 成绩表里的写法。
_LANE_ALIASES = {
    "program": LANE_PROGRAM,
    "adversary": LANE_ADVERSARY,
    "forward": LANE_FORWARD,
    "forward1": LANE_FORWARD,
    "forward2": LANE_FORWARD,
}

# 程序题的成绩在「模型家族和型号」两栏固定写这个值。
PROGRAM_MODEL = "program"

KIND_MUST_CATCH = "must_catch"  # 该判出来的题
KIND_QUALIFIED = "qualified"  # 合格的题

RESULT_FILE_NAME = "results.json"
RECHECK_FILE_NAME = "pending_recheck.json"


class ExamDataError(ValueError):
    """考题或答案文件写得不对。"""


def taskbook_version() -> str:
    """现在这份代码的任务书版本（只随代码合入变）。"""
    return plan_triple.TASKBOOK_VERSION


# --------------------------------------------------------------------------
# 考题和答案
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ExamKey:
    """一个模型在某一路、某一版任务书下的考试身份。"""

    lane: str
    family: str
    model: str
    taskbook_version: str

    def as_tuple(self) -> tuple[str, str, str, str]:
        return (self.lane, self.family, self.model, self.taskbook_version)

    def label(self) -> str:
        return f"{self.lane}／{self.family}／{self.model}／{self.taskbook_version}"


def program_key(version: str | None = None) -> ExamKey:
    return ExamKey(LANE_PROGRAM, PROGRAM_MODEL, PROGRAM_MODEL, version or taskbook_version())


@dataclass(frozen=True)
class Paper:
    """一份题：题目在题目目录，标准答案在答案目录，两边分开放。"""

    paper: str
    lane: str
    kind: str
    question_path: Path
    answer_path: Path
    part: int = 1
    title: str = ""
    # 反方：该判出来的每一条（编号 + 位置）。
    expected: tuple[Mapping[str, Any], ...] = ()
    # 正向：埋下的漏洞。
    flaws: tuple[Mapping[str, Any], ...] = ()
    # 程序题：该不该退回、退回原因。
    program: Mapping[str, Any] = field(default_factory=dict)
    # 这份答案引用的规则编号和那一版正文的指纹（仅历史记录，不再拦截程序题）。
    rules: Mapping[str, str] = field(default_factory=dict)
    needs_confirmation: bool = False
    confirmations: tuple[Mapping[str, Any], ...] = ()

    @property
    def qualified(self) -> bool:
        return self.kind == KIND_QUALIFIED

    def confirmed_families(self) -> set[str]:
        return {str(c.get("family") or "") for c in self.confirmations if c.get("family")}

    def lacks_confirmation(self) -> bool:
        """要确认的题，还没有两个不同家族各看过一遍。"""
        return self.needs_confirmation and len(self.confirmed_families()) < 2


def default_exam_dir() -> Path:
    """随包带的考题目录。"""
    return Path(__file__).resolve().parent / "exam_data"


def _load_answer_file(path: Path, questions_dir: Path) -> Paper | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExamDataError(f"答案文件读不出来：{path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise ExamDataError(f"答案文件顶层要是一个对象：{path}")
    raw_lane = str(data.get("lane") or "").strip()
    if raw_lane == "checker":
        # 旧版核对题已随 T32e 撤掉，跳过遗留文件不报错。
        return None
    paper_no = str(data.get("paper") or "").strip()
    lane = _LANE_ALIASES.get(raw_lane)
    kind = str(data.get("kind") or "").strip()
    if not paper_no or lane is None:
        raise ExamDataError(f"答案文件缺题号或者考哪一路写得不对：{path}")
    if kind not in (KIND_MUST_CATCH, KIND_QUALIFIED):
        raise ExamDataError(f"题目类别要是 {KIND_MUST_CATCH} 或 {KIND_QUALIFIED}：{path}")
    question_file = str(data.get("question_file") or "").strip()
    if not question_file:
        raise ExamDataError(f"答案文件没写题目文件：{path}")
    question_path = (questions_dir / question_file).resolve()
    if questions_dir.resolve() not in question_path.parents:
        raise ExamDataError(f"题目文件要在题目目录里面：{path}")
    return Paper(
        paper=paper_no,
        lane=lane,
        kind=kind,
        question_path=question_path,
        answer_path=path,
        part=int(data.get("part") or 1),
        title=str(data.get("title") or ""),
        expected=tuple(dict(x) for x in (data.get("expected") or []) if isinstance(x, dict)),
        flaws=tuple(dict(x) for x in (data.get("flaws") or []) if isinstance(x, dict)),
        program=dict(data.get("program") or {}),
        rules={str(k): str(v) for k, v in dict(data.get("rules") or {}).items()},
        needs_confirmation=bool(data.get("needs_confirmation")),
        confirmations=tuple(dict(x) for x in (data.get("confirmations") or []) if isinstance(x, dict)),
    )


def load_papers(exam_dir: Path | str | None = None) -> list[Paper]:
    """读全部题目的答案文件；题目文件只记位置，运行时才读。"""
    root = Path(exam_dir) if exam_dir is not None else default_exam_dir()
    answers_dir = root / "answers"
    questions_dir = root / "questions"
    papers: list[Paper] = []
    seen: set[str] = set()
    if not answers_dir.is_dir():
        return papers
    for path in sorted(answers_dir.rglob("*.json")):
        paper = _load_answer_file(path, questions_dir)
        if paper is None:
            continue
        if paper.paper in seen:
            raise ExamDataError(f"题号重复：{paper.paper}")
        seen.add(paper.paper)
        papers.append(paper)
    return sorted(papers, key=lambda p: p.paper)


def papers_for_lane(papers: Iterable[Paper], lane: str) -> list[Paper]:
    wanted = _LANE_ALIASES.get(lane, lane)
    return [p for p in papers if p.lane == wanted]


def stale_rule_refs(paper: Paper, book: rb.RuleBook | None) -> list[str]:
    """这份答案引用的规则里，哪些编号没了、哪些正文改过（指纹对不上）。仅作参考检查，不拦截程序题。"""
    if book is None:
        return []
    problems: list[str] = []
    by_id = {str(rule_id): rule for rule_id, rule in book.rules.items()}
    for rule_id, fingerprint in sorted(paper.rules.items()):
        rule = by_id.get(str(rule_id))
        if rule is None:
            problems.append(f"第 {rule_id} 条在这一版规则里没有了")
        elif str(rule.body_hash) != str(fingerprint):
            problems.append(f"第 {rule_id} 条的正文改过")
    return problems


# --------------------------------------------------------------------------
# 判分
# --------------------------------------------------------------------------


@dataclass
class PaperScore:
    """一份题的成绩。"""

    paper: str
    lane: str
    kind: str
    passed: bool = True  # 该判出来的都判出来了
    misses: list[str] = field(default_factory=list)
    false_positives: int = 0
    false_positive_items: list[str] = field(default_factory=list)
    answer_count: int = 0  # 应答条数
    invalid: bool = False  # 回答没通过核对，这一路作废
    reason: str = ""
    batches: list[dict[str, Any]] = field(default_factory=list)

    def expected_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "answers": self.answer_count}

    def actual_dict(self) -> dict[str, Any]:
        return {
            "misses": list(self.misses),
            "false_positives": self.false_positives,
            "false_positive_items": list(self.false_positive_items),
            "invalid": self.invalid,
            "batches": list(self.batches),
        }


def _quotes_overlap(expected_quotes: Sequence[str], given_quotes: Sequence[str]) -> bool:
    """回答引的计划原句有没有落在标准答案的位置上：一句包含另一句就算对上。"""
    for want in expected_quotes:
        want_norm = pl.norm(str(want))
        if not want_norm:
            continue
        for got in given_quotes:
            got_norm = pl.norm(str(got))
            if len(got_norm) < pl.MIN_QUOTE_CHARS and got_norm != want_norm:
                continue
            if got_norm and (got_norm in want_norm or want_norm in got_norm):
                return True
    return False


def score_program_paper(paper: Paper, text: str, *, limit: int | None = None) -> PaperScore:
    """程序题：该退回的退回且原因对，合格的一处不报。不用模型。"""
    report = plan_text.evaluate_part1(text, limit=limit)
    score = PaperScore(paper=paper.paper, lane=LANE_PROGRAM, kind=paper.kind)
    if paper.kind == KIND_QUALIFIED:
        if not report.ok:
            score.false_positives = 1
            score.false_positive_items.append(report.conclusion_zh())
            score.passed = False
            score.reason = "合格的题被程序退回了：" + report.conclusion_zh()
        return score
    if report.ok:
        score.passed = False
        score.misses.append("该退回的没退回")
        score.reason = "该退回的题程序放过了"
        return score
    got_reasons = set(report.reasons())
    got_kinds = {hit.kind for hit in report.hits}
    got_problems = set(report.problems)
    for want in paper.program.get("reasons") or []:
        if str(want) not in got_reasons:
            score.misses.append(f"退回原因里没有 {want}")
    for want in paper.program.get("kinds") or []:
        if str(want) not in got_kinds:
            score.misses.append(f"没查出 {want} 这一类写法")
    for want in paper.program.get("problems") or []:
        if str(want) not in got_problems:
            score.misses.append(f"没查出结构问题 {want}")
    if score.misses:
        score.passed = False
        score.reason = "；".join(score.misses)
    return score


def _violations(answers: Mapping[str, pl.RuleAnswer]) -> list[pl.RuleAnswer]:
    return [a for a in answers.values() if a.verdict == pl.VERDICT_VIOLATION]


def score_adversary_paper(
    paper: Paper,
    answers: Mapping[str, pl.RuleAnswer],
    *,
    answer_count: int = 0,
) -> PaperScore:
    """反方题：判违反的编号要对，计划原句要落在标准答案的位置上。"""
    score = PaperScore(
        paper=paper.paper, lane=LANE_ADVERSARY, kind=paper.kind, answer_count=int(answer_count)
    )
    violations = _violations(answers)
    if paper.kind == KIND_QUALIFIED:
        score.false_positives = len(violations)
        score.false_positive_items = [f"{a.id}：{a.reason or a.missing or '判成违反'}" for a in violations]
        return score
    for item in paper.expected:
        rule_id = str(item.get("rule_id") or "")
        answer = answers.get(rule_id)
        if answer is None or answer.verdict != pl.VERDICT_VIOLATION:
            score.misses.append(f"第 {rule_id} 条没判成违反")
            continue
        if item.get("missing"):
            if not str(answer.missing or "").strip():
                score.misses.append(f"第 {rule_id} 条判了违反，但没写明没写的是什么")
            continue
        quotes = [str(q) for q in (item.get("quotes") or [])]
        if not _quotes_overlap(quotes, answer.plan_quotes):
            score.misses.append(f"第 {rule_id} 条判了违反，但引的原句不在标准答案的位置上")
    if score.misses:
        score.passed = False
        score.reason = "；".join(score.misses)
    return score


def score_forward_paper(
    paper: Paper,
    answers: Mapping[str, pl.RuleAnswer],
    findings: Mapping[str, pl.Finding],
) -> PaperScore:
    """正向题：提出的 P0 或 P1 要指到埋下的漏洞；合格题里误报的 P0、P1 和违反按条数算。"""
    score = PaperScore(paper=paper.paper, lane=LANE_FORWARD, kind=paper.kind)
    serious = [f for f in findings.values() if f.level in ("P0", "P1")]
    if paper.kind == KIND_QUALIFIED:
        violations = _violations(answers)
        score.false_positives = len(serious) + len(violations)
        score.false_positive_items = [f"{f.level}：{f.what}" for f in serious] + [
            f"{a.id}：判成违反" for a in violations
        ]
        return score
    for index, flaw in enumerate(paper.flaws, start=1):
        quotes = [str(q) for q in (flaw.get("quotes") or [])]
        keywords = [str(k) for k in (flaw.get("keywords") or []) if str(k).strip()]
        hit = False
        for finding in serious:
            if quotes and _quotes_overlap(quotes, finding.plan_quotes):
                hit = True
                break
            said = pl.norm(" ".join([finding.what, finding.trigger, finding.effect]))
            if keywords and all(pl.norm(k) in said for k in keywords):
                hit = True
                break
        if not hit:
            score.misses.append(f"第 {index} 个埋下的漏洞没有 P0 或 P1 指到")
    if score.misses:
        score.passed = False
        score.reason = "；".join(score.misses)
    return score


# --------------------------------------------------------------------------
# 误判限度（只用来汇总历史题库成绩，不作启用或选路关卡）
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class FalsePositiveLimits:
    """历史题库成绩的误判限度（`exam_max_false_positives`）。只用于只读参考展示。"""

    adversary_per_hundred: float | None = None
    forward_per_pass: int = 1
    checker_per_pass: int = 1

    @classmethod
    def from_settings(cls, settings: Any) -> "FalsePositiveLimits":
        if settings is None:
            return cls()
        return cls(
            adversary_per_hundred=getattr(settings, "exam_max_false_positives", None),
            forward_per_pass=int(getattr(settings, "exam_max_false_positives_forward", 1)),
            checker_per_pass=int(getattr(settings, "exam_max_false_positives_checker", 1)),
        )

    def allowed(self, lane: str, *, period_answers: int, repeats: int) -> int:
        if lane == LANE_ADVERSARY:
            rate = self.adversary_per_hundred
            if rate is None:
                return 0
            return int(math.floor(float(rate) * int(period_answers) / 100.0 + 1e-9))
        if lane in FORWARD_LANES:
            return int(self.forward_per_pass) * max(1, int(repeats))
        if lane == "checker":
            return int(self.checker_per_pass) * max(1, int(repeats))
        return 0


# --------------------------------------------------------------------------
# 成绩表的读写（表结构不变，兼容旧库历史成绩）
# --------------------------------------------------------------------------

_KEY_WHERE = "lane=? AND model_family=? AND model=? AND taskbook_version=?"


def _json_or_empty(raw: Any) -> dict[str, Any]:
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_due(conn: Any, key: ExamKey) -> dict[str, Any] | None:
    row = conn.execute(f"SELECT * FROM plan_exam_due WHERE {_KEY_WHERE}", key.as_tuple()).fetchone()
    return dict(row) if row is not None else None


def read_results(conn: Any, key: ExamKey, period_start: float | None = None) -> list[dict[str, Any]]:
    sql = f"SELECT * FROM plan_exam_results WHERE {_KEY_WHERE}"
    params: list[Any] = list(key.as_tuple())
    if period_start is not None:
        sql += " AND period_start=?"
        params.append(float(period_start))
    sql += " ORDER BY id"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def write_result(
    db: Any,
    key: ExamKey,
    period_start: float,
    question_no: str,
    repeat_no: int,
    *,
    passed: bool,
    expected: Mapping[str, Any] | str | None = None,
    actual: Mapping[str, Any] | str | None = None,
    rules_commit: str | None = None,
    reason: str = "",
    now: float | None = None,
) -> bool:
    """写一份题的成绩。同一个键只认第一次写入：已经有了就不动，返回 False。"""
    ts = time.time() if now is None else float(now)

    def _text(value: Mapping[str, Any] | str | None) -> str | None:
        if value is None or isinstance(value, str):
            return value
        return json.dumps(dict(value), ensure_ascii=False, sort_keys=True)

    with db.immediate() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO plan_exam_results(lane, model_family, model, taskbook_version, "
            "period_start, question_no, repeat_no, rules_commit, expected, actual, passed, reason, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                *key.as_tuple(),
                float(period_start),
                str(question_no),
                int(repeat_no),
                rules_commit,
                _text(expected),
                _text(actual),
                1 if passed else 0,
                str(reason or ""),
                ts,
            ),
        )
        written = cur.rowcount == 1
        if written:
            conn.execute(
                f"UPDATE plan_exam_due SET failed_starts=0, failed_paper=NULL, updated_at=? "
                f"WHERE {_KEY_WHERE} AND failed_paper=?",
                (ts, *key.as_tuple(), str(question_no)),
            )
    return written


# --------------------------------------------------------------------------
# 历史成绩汇总（只读展示）
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class PeriodSummary:
    """一个考期里已写入的成绩合起来是什么样。"""

    period_start: float | None
    papers: int = 0
    rows: int = 0
    misses: tuple[str, ...] = ()
    false_positives: int = 0
    answers: int = 0
    period_answers: int = 0
    repeats: int = 1
    allowed: int = 0
    per_pass: tuple[tuple[int, int, int], ...] = ()

    @property
    def over_limit(self) -> bool:
        return self.false_positives > self.allowed

    @property
    def failed(self) -> bool:
        return bool(self.misses) or self.over_limit

    def per_hundred(self) -> float | None:
        if self.answers <= 0:
            return None
        return round(self.false_positives * 100.0 / self.answers, 2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "period_start": self.period_start,
            "papers": self.papers,
            "rows": self.rows,
            "misses": list(self.misses),
            "false_positives": self.false_positives,
            "answers": self.answers,
            "period_answers": self.period_answers,
            "repeats": self.repeats,
            "allowed": self.allowed,
            "over_limit": self.over_limit,
            "per_hundred": self.per_hundred(),
            "per_pass": [
                {"repeat_no": rep, "answers": answers, "false_positives": fps}
                for rep, answers, fps in self.per_pass
            ],
        }


def summarize_period(
    rows: Sequence[Mapping[str, Any]],
    lane: str,
    limits: FalsePositiveLimits,
    *,
    period_start: float | None = None,
) -> PeriodSummary:
    """把一个考期的成绩行合起来：有没有漏判、误判几条、允许几条。"""
    misses: list[str] = []
    false_positives = 0
    answers = 0
    period_answers = 0
    repeats = 1
    by_pass: dict[int, list[int]] = {}
    for row in rows:
        expected = _json_or_empty(row.get("expected"))
        actual = _json_or_empty(row.get("actual"))
        rep = int(row.get("repeat_no") or 1)
        repeats = max(repeats, rep, int(expected.get("period_repeats") or 1))
        if int(row.get("passed") or 0) != 1:
            misses.append(f"{row.get('question_no')}（第 {rep} 遍）：{row.get('reason') or '没通过'}")
        fps = int(actual.get("false_positives") or 0)
        false_positives += fps
        row_answers = int(expected.get("answers") or 0) if expected.get("kind") != KIND_MUST_CATCH else 0
        if lane == "checker":
            row_answers = int(expected.get("answers") or 1)
        answers += row_answers
        if period_answers == 0:
            period_answers = int(expected.get("period_answers") or 0)
        slot = by_pass.setdefault(rep, [0, 0])
        slot[0] += row_answers
        slot[1] += fps
    if period_answers <= 0:
        period_answers = answers
    allowed = limits.allowed(lane, period_answers=period_answers, repeats=repeats)
    return PeriodSummary(
        period_start=period_start,
        papers=len({str(r.get("question_no")) for r in rows}),
        rows=len(rows),
        misses=tuple(misses),
        false_positives=false_positives,
        answers=answers,
        period_answers=period_answers,
        repeats=repeats,
        allowed=allowed,
        per_pass=tuple((rep, vals[0], vals[1]) for rep, vals in sorted(by_pass.items())),
    )


@dataclass(frozen=True)
class Verdict:
    """一个模型在某一路的历史题库成绩结论。只作参考展示，不影响启用或选路。"""

    key: ExamKey
    passed: bool
    reason: str
    current: PeriodSummary | None = None
    done: PeriodSummary | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane": self.key.lane,
            "model_family": self.key.family,
            "model": self.key.model,
            "taskbook_version": self.key.taskbook_version,
            "passed": self.passed,
            "reason": self.reason,
            "current": self.current.to_dict() if self.current else None,
            "done": self.done.to_dict() if self.done else None,
        }


def model_verdict(conn: Any, key: ExamKey, limits: FalsePositiveLimits) -> Verdict:
    """历史题库成绩的参考结论（只在 `plan-exam status` 里展示，不作关卡）。"""
    due = read_due(conn, key)
    if due is None:
        return Verdict(key, False, "没考过")
    period = float(due["period_start"])
    current = summarize_period(read_results(conn, key, period), key.lane, limits, period_start=period)
    if current.misses:
        return Verdict(key, False, "这一考期有该判出来的没判出来：" + "；".join(current.misses), current)
    if current.over_limit:
        return Verdict(
            key,
            False,
            f"这一考期误判 {current.false_positives} 条，超过允许的 {current.allowed} 条",
            current,
        )
    last_done = due.get("last_done_start")
    if last_done is None:
        return Verdict(key, False, "一个考期都没考完过", current)
    done = summarize_period(
        read_results(conn, key, float(last_done)), key.lane, limits, period_start=float(last_done)
    )
    if done.rows == 0:
        return Verdict(key, False, "考完的那个考期没有成绩", current, done)
    if done.misses:
        return Verdict(key, False, "考完的那个考期有该判出来的没判出来：" + "；".join(done.misses), current, done)
    if done.over_limit:
        return Verdict(
            key, False, f"考完的那个考期误判 {done.false_positives} 条，超过允许的 {done.allowed} 条", current, done
        )
    return Verdict(key, True, "考过了", current, done)


def all_keys(conn: Any, *, version: str | None = None) -> list[ExamKey]:
    """到期表里现在这一版任务书下的全部历史记录键。"""
    wanted = version or taskbook_version()
    rows = conn.execute(
        "SELECT lane, model_family, model, taskbook_version FROM plan_exam_due WHERE taskbook_version=? "
        "ORDER BY lane, model_family, model",
        (wanted,),
    ).fetchall()
    return [ExamKey(str(r[0]), str(r[1]), str(r[2]), str(r[3])) for r in rows]


def all_verdicts(conn: Any, limits: FalsePositiveLimits, *, version: str | None = None) -> list[Verdict]:
    return [
        model_verdict(conn, key, limits)
        for key in all_keys(conn, version=version)
        if key.lane != LANE_PROGRAM
    ]


def program_status(conn: Any, *, version: str | None = None) -> dict[str, Any]:
    """程序题最近一次本地诊断的成绩：是不是全过、是不是跑全了。"""
    key = program_key(version)
    row = conn.execute(
        f"SELECT MAX(period_start) FROM plan_exam_results WHERE {_KEY_WHERE}", key.as_tuple()
    ).fetchone()
    latest = row[0] if row is not None else None
    if latest is None:
        return {"ok": False, "period_start": None, "papers": 0, "expected_papers": 0, "failed": []}
    rows = read_results(conn, key, float(latest))
    expected_papers = 0
    for r in rows:
        expected_papers = max(expected_papers, int(_json_or_empty(r.get("expected")).get("period_papers") or 0))
    papers = {str(r.get("question_no")) for r in rows}
    failed = [str(r.get("question_no")) for r in rows if int(r.get("passed") or 0) != 1]
    ok = bool(rows) and not failed and len(papers) >= expected_papers
    return {
        "ok": ok,
        "period_start": float(latest),
        "papers": len(papers),
        "expected_papers": expected_papers,
        "failed": failed,
    }


# --------------------------------------------------------------------------
# 状态目录文件
# --------------------------------------------------------------------------


def exam_state_dir(state_dir: Path | str) -> Path:
    return Path(state_dir) / "plan_exam"


def result_file_path(state_dir: Path | str) -> Path:
    """历史结果文件在状态目录里的位置。"""
    return exam_state_dir(state_dir) / RESULT_FILE_NAME


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def read_pending_recheck(state_dir: Path | str) -> dict[str, Any]:
    try:
        data = json.loads((exam_state_dir(state_dir) / RECHECK_FILE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def update_pending_recheck(
    state_dir: Path | str,
    papers: Iterable[Paper],
    book: rb.RuleBook | None,
    *,
    now: float | None = None,
) -> dict[str, list[str]]:
    """拿这一版规则正文比一遍答案指纹（仅作参考工具，不再拦截程序题）。"""
    if book is None:
        return {}
    ts = time.time() if now is None else float(now)
    stale: dict[str, list[str]] = {}
    for paper in papers:
        problems = stale_rule_refs(paper, book)
        if problems:
            stale[paper.paper] = problems
    known = read_pending_recheck(state_dir)
    checked = {p.paper for p in papers}
    merged = {no: info for no, info in known.items() if no not in checked}
    for paper_no, problems in stale.items():
        old = known.get(paper_no) if isinstance(known.get(paper_no), dict) else {}
        merged[paper_no] = {
            "problems": problems,
            "rules_commit": book.commit,
            "marked_at": old.get("marked_at") or ts,
        }
    if merged != known:
        _write_json_atomic(exam_state_dir(state_dir) / RECHECK_FILE_NAME, merged)
    return stale


def load_exam_book(rules_repo: Path | str, rules_ref: str | None) -> rb.RuleBook:
    """读规则仓里 `--rules-ref` 指定的那一版；不完整时报错。"""
    book = rb.load_rule_book(Path(rules_repo), rules_ref)
    if book.problems:
        raise RuntimeError(rb.incomplete_reason(book))
    return book


# --------------------------------------------------------------------------
# 程序题（本地诊断命令，不依赖模型、不受规则改字指纹拦截、不拦启用）
# --------------------------------------------------------------------------


def run_program_exam(
    db: Any,
    papers: Sequence[Paper],
    *,
    state_dir: Path | str,
    book: rb.RuleBook | None = None,
    settings: Any = None,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """程序题本地诊断：不用模型，直接调 `plan_text.evaluate_part1`，不按规则指纹跳过任何题。"""
    del state_dir
    key = program_key()
    period = float(now_fn())
    lane_papers = papers_for_lane(papers, LANE_PROGRAM)
    limit = getattr(settings, "part1_char_limit", None)
    rows: list[dict[str, Any]] = []
    for paper in lane_papers:
        text = paper.question_path.read_text(encoding="utf-8")
        score = score_program_paper(paper, text, limit=limit)
        write_result(
            db,
            key,
            period,
            paper.paper,
            1,
            passed=score.passed,
            expected={**score.expected_dict(), "period_papers": len(lane_papers), "period_repeats": 1},
            actual=score.actual_dict(),
            rules_commit=book.commit if book is not None else None,
            reason=score.reason,
            now=now_fn(),
        )
        rows.append({"paper": paper.paper, "passed": score.passed, "reason": score.reason})
    return {
        "period_start": period,
        "papers": rows,
        "pending_recheck": {},
        "all_passed": bool(rows) and all(r["passed"] for r in rows),
    }


# --------------------------------------------------------------------------
# 原话核对的样题（留待 T32b 随 user_quotes 一并清理）
# --------------------------------------------------------------------------


def load_quote_samples(exam_dir: Path | str | None = None) -> list[dict[str, Any]]:
    root = (Path(exam_dir) if exam_dir is not None else default_exam_dir()) / "quote_samples"
    samples: list[dict[str, Any]] = []
    if not root.is_dir():
        return samples
    for path in sorted(root.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            name = str(data.get("sample") or data.get("id") or path.stem)
            samples.append({**data, "sample": name})
    return samples


def quote_sample_brief(sample: Mapping[str, Any], *, inputs_dir: str = "") -> str:
    brief = pl.build_quote_check_brief(
        pl.ReviewContext(
            lane="quote_check", inputs_dir=inputs_dir, plan_title=str(sample.get("plan_title") or "")
        ),
        quote=str(sample.get("quote") or ""),
        context_text=str(sample.get("context") or ""),
        rule_body=str(sample.get("rule_body") or ""),
        plan_title=str(sample.get("plan_title") or ""),
        plan_sections=str(sample.get("plan_sections") or ""),
    )
    return pl.redact_credentials(brief)


# --------------------------------------------------------------------------
# 只读状态汇总
# --------------------------------------------------------------------------


def _read_result_file_summary(state_dir: Path | str) -> dict[str, Any] | None:
    """读状态目录里已有的历史成绩文件（读得到就用于展示，不作判断依据）。"""
    path = result_file_path(state_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    results = data.get("results") if isinstance(data.get("results"), list) else []
    papers = data.get("papers") if isinstance(data.get("papers"), list) else []
    return {
        "path": str(path),
        "results_count": len(results),
        "papers_count": len(papers),
    }


def exam_status(
    db: Any,
    *,
    state_dir: Path | str,
    settings: Any = None,
    papers: Sequence[Paper] | None = None,
) -> dict[str, Any]:
    """`plan-exam status` 的内容：只读汇总程序题记录与库里已有历史题库成绩（均仅供参考，不拦启用）。"""
    limits = FalsePositiveLimits.from_settings(settings)
    with db.readonly() as conn:
        program = program_status(conn)
        models: list[dict[str, Any]] = []
        for key in all_keys(conn):
            if key.lane == LANE_PROGRAM:
                continue
            due = read_due(conn, key) or {}
            verdict = model_verdict(conn, key, limits)
            models.append(
                {
                    **verdict.to_dict(),
                    "period_start": due.get("period_start"),
                    "last_done_start": due.get("last_done_start"),
                    "next_due_at": due.get("next_due_at"),
                    "last_started_at": due.get("last_started_at"),
                    "failed_paper": due.get("failed_paper"),
                    "failed_starts": due.get("failed_starts"),
                }
            )
    listed = list(papers) if papers is not None else []
    return {
        "taskbook_version": taskbook_version(),
        "program": program,
        "result_file": _read_result_file_summary(state_dir),
        "models": models,
        "papers_without_two_family_confirmation": sorted(p.paper for p in listed if p.lacks_confirmation()),
        "false_positive_limits": {
            "adversary_per_hundred": limits.adversary_per_hundred,
            "forward_per_pass": limits.forward_per_pass,
            "checker_per_pass": limits.checker_per_pass,
        },
    }


def _format_ts(ts: Any) -> str:
    try:
        val = float(ts)
    except (TypeError, ValueError):
        return "-"
    if val <= 0:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(val))


def format_status(status: Mapping[str, Any]) -> str:
    """状态的中文几行（命令行第二段输出，只读汇总）。"""
    program = status.get("program") or {}
    lines = [
        "程序题："
        + ("全过" if program.get("ok") else "没全过或没跑过")
        + f"（跑了 {program.get('papers', 0)} 份；程序检查由 pytest 守着，不拦启用）",
    ]
    models = status.get("models") or []
    if models:
        lines.append("历史题库成绩（仅供参考，不影响启用或选路）：")
        for model in models:
            lines.append(
                f"- {model.get('lane')}／{model.get('model_family')}／{model.get('model')}："
                + ("考过" if model.get("passed") else "没考过")
                + f"（{model.get('reason')}）"
            )
    else:
        rf = status.get("result_file")
        if isinstance(rf, Mapping) and rf.get("results_count"):
            lines.append(f"历史成绩文件（仅供参考，不影响启用或选路）：{rf.get('path')}（{rf.get('results_count')} 条记录）")
    unconfirmed = status.get("papers_without_two_family_confirmation") or []
    if unconfirmed:
        lines.append("还没有两个不同家族确认的题：" + "、".join(unconfirmed))
    return "\n".join(lines)
