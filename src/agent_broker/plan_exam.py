"""考试：考什么、怎么判分、成绩怎么写、考期怎么走、导入（计划 4.11，T16）。

这个模块只管考试，不碰正式审核的通过判定（4.9 那张表）：考试判分是拿标准答案
对回答。任务书、分批、补答、回答核对都用 `plan_lanes` 里正式审核用的那一套。

模型能不能用由使用者定的名单决定（`plan-exam approve` 登记，见下面「使用者定的能用名单」那一节），
不由题库成绩决定：漏判、误判超过限度、没考完、到期都不会让模型失去资格，题库成绩只作参考展示。
默认也不再定期自动考（`periodic_exam_enabled` 默认关）；要再考由使用者手动跑 `plan-exam run`。
程序题照旧要全过才能启用。

题库成绩怎么记、怎么算（4.11）：

- 成绩一份题一行，键是「哪一路 + 模型家族和型号 + 任务书版本 + 考期 + 题号 + 第几遍」，
  同一个键只认第一次写入。`passed` 这一栏记的是「这份题里该判出来的都判出来了」；
  误判另记在 `actual` 里，按考期合计后再和限度比，比出来的结论只作参考。
- 参考结论只读库里已写入的成绩，不用进程自己手里的结果。
- 没有锁。两个进程碰巧同时考同一个模型，靠唯一键和条件更新保证结果一样。
- 正向只考一次，成绩记在 `forward1` 这一路上，`forward1`、`forward2` 两路都认。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable, Iterable, Mapping, Sequence
import uuid

from agent_broker import plan_lanes as pl
from agent_broker import plan_text
from agent_broker import plan_triple
from agent_broker import rule_book as rb

# 考试任务在 tasks.origin 里写的值（统计里和 benchmark 一起排除）。
EXAM_ORIGIN = "plan_exam"

LANE_PROGRAM = "program"
LANE_FORWARD = "forward1"
LANE_ADVERSARY = "adversary"
LANE_CHECKER = "checker"
FORWARD_LANES = ("forward1", "forward2")
# 由模型作答的三类考试。
MODEL_LANES = (LANE_ADVERSARY, LANE_FORWARD, LANE_CHECKER)
# 答案文件里「考哪一路」的写法 → 成绩表里的写法。
_LANE_ALIASES = {
    "program": LANE_PROGRAM,
    "adversary": LANE_ADVERSARY,
    "forward": LANE_FORWARD,
    "forward1": LANE_FORWARD,
    "forward2": LANE_FORWARD,
    "checker": LANE_CHECKER,
}

# 程序题的成绩在「模型家族和型号」两栏固定写这个值。
PROGRAM_MODEL = "program"

KIND_MUST_CATCH = "must_catch"  # 该判出来的题
KIND_QUALIFIED = "qualified"  # 合格的题
# 核对题的三类：该维持、该推翻、只对一半。
CHECKER_KINDS = ("uphold", "overturn", "half")

CHECKER_AGREE = "同意原判"
CHECKER_DISAGREE = "不同意原判"
CHECKER_UNSURE = "拿不准"
CHECKER_VERDICTS = (CHECKER_AGREE, CHECKER_DISAGREE, CHECKER_UNSURE)

# 核对这一路有自己的遍数：启用前考和带 `--periodic` 考都是 1 遍（4.11）。
CHECKER_REPEATS = 1

NOTICE_SHORTAGE = "exam_shortage"
NOTICE_POSTPONED = "exam_postponed"
NOTICE_RECHECK = "exam_recheck"

TRIGGER_ENABLE = "enable"
TRIGGER_PERIODIC = "periodic"
TRIGGER_SAMPLE = "sample"
TRIGGER_IMPORT = "import"

RESULT_FILE_NAME = "results.json"
RECHECK_FILE_NAME = "pending_recheck.json"
APPROVED_FILE_NAME = "approved_models.json"
SOURCE_USER_DECISION = "user_decision"

# 命令行里常见的短名或家族名 → 统一家族名。
_FAMILY_ALIASES: dict[str, str] = {
    "fable": "claude-fable",
    "claude-fable": "claude-fable",
    "opus": "claude-opus",
    "claude-opus": "claude-opus",
    "sonnet": "claude-sonnet",
    "claude-sonnet": "claude-sonnet",
    "haiku": "claude-haiku",
    "claude-haiku": "claude-haiku",
    "neon": "gemini-neon",
    "gemini-neon": "gemini-neon",
    "argon": "gemini-argon",
    "gemini-argon": "gemini-argon",
    "minimax": "minimax",
    "glm": "glm",
    "deepseek": "deepseek",
    "codex": "gpt",
    "gpt": "gpt",
    "kimi": "kimi",
    "qwen": "qwen",
    "volcengine": "volcengine",
}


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
    # 核对题：标准结论。
    standard: str = ""
    # 这份答案引用的规则编号和那一版正文的指纹。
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


def _load_answer_file(path: Path, questions_dir: Path) -> Paper:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExamDataError(f"答案文件读不出来：{path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise ExamDataError(f"答案文件顶层要是一个对象：{path}")
    paper_no = str(data.get("paper") or "").strip()
    lane = _LANE_ALIASES.get(str(data.get("lane") or "").strip())
    kind = str(data.get("kind") or "").strip()
    if not paper_no or lane is None:
        raise ExamDataError(f"答案文件缺题号或者考哪一路写得不对：{path}")
    if lane == LANE_CHECKER:
        if kind not in CHECKER_KINDS:
            raise ExamDataError(f"核对题的类别要是 {'／'.join(CHECKER_KINDS)}：{path}")
    elif kind not in (KIND_MUST_CATCH, KIND_QUALIFIED):
        raise ExamDataError(f"题目类别要是 {KIND_MUST_CATCH} 或 {KIND_QUALIFIED}：{path}")
    question_file = str(data.get("question_file") or "").strip()
    if not question_file:
        raise ExamDataError(f"答案文件没写题目文件：{path}")
    question_path = (questions_dir / question_file).resolve()
    if questions_dir.resolve() not in question_path.parents:
        raise ExamDataError(f"题目文件要在题目目录里面：{path}")
    standard = str(data.get("standard") or "").strip()
    if lane == LANE_CHECKER and standard not in (CHECKER_AGREE, CHECKER_DISAGREE):
        raise ExamDataError(f"核对题的标准结论要是「{CHECKER_AGREE}」或「{CHECKER_DISAGREE}」：{path}")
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
        standard=standard,
        rules={str(k): str(v) for k, v in dict(data.get("rules") or {}).items()},
        needs_confirmation=bool(data.get("needs_confirmation")),
        confirmations=tuple(dict(x) for x in (data.get("confirmations") or []) if isinstance(x, dict)),
    )


def load_papers(exam_dir: Path | str | None = None) -> list[Paper]:
    """读全部题目的答案文件；题目文件只记位置，开考时才读。"""
    root = Path(exam_dir) if exam_dir is not None else default_exam_dir()
    answers_dir = root / "answers"
    questions_dir = root / "questions"
    papers: list[Paper] = []
    seen: set[str] = set()
    if not answers_dir.is_dir():
        return papers
    for path in sorted(answers_dir.rglob("*.json")):
        paper = _load_answer_file(path, questions_dir)
        if paper.paper in seen:
            raise ExamDataError(f"题号重复：{paper.paper}")
        seen.add(paper.paper)
        papers.append(paper)
    return sorted(papers, key=lambda p: p.paper)


def papers_for_lane(papers: Iterable[Paper], lane: str) -> list[Paper]:
    wanted = _LANE_ALIASES.get(lane, lane)
    return [p for p in papers if p.lane == wanted]


def stale_rule_refs(paper: Paper, book: rb.RuleBook | None) -> list[str]:
    """这份答案引用的规则里，哪些编号没了、哪些正文改过（指纹对不上）。"""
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
        # 合格的题：该答「守住」或「用不上」的判成「违反」，一条算一次误判。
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
            # 该写没写的：没有原句可引，要写明没写的是什么。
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


def parse_checker_verdict(
    text: str,
    *,
    rule_body: str = "",
    plan_sections: str = "",
) -> str:
    """核对模型答的是哪一个：同意原判／不同意原判／拿不准。

    读不出结论、引的原句在原文里找不到，都按「拿不准」算。
    """
    verdict = ""
    quotes: list[str] = []
    rule_quote = ""
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("RULE_ANSWER"):
            continue
        try:
            data = json.loads(stripped[len("RULE_ANSWER") :].strip())
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        got = str(data.get("verdict") or "").strip()
        if got in CHECKER_VERDICTS:
            verdict = got
            rule_quote = str(data.get("rule_quote") or "")
            raw_quotes = data.get("plan_quotes") or []
            quotes = [str(q) for q in raw_quotes] if isinstance(raw_quotes, list) else [str(raw_quotes)]
    if verdict not in (CHECKER_AGREE, CHECKER_DISAGREE):
        return CHECKER_UNSURE
    if rule_quote.strip() and rule_body.strip() and not pl.quote_found(rule_quote, rule_body):
        return CHECKER_UNSURE
    for quote in quotes:
        if quote.strip() and plan_sections.strip() and not pl.quote_found(quote, plan_sections):
            return CHECKER_UNSURE
    return verdict


def score_checker_paper(paper: Paper, reply_text: str, question: Mapping[str, Any]) -> PaperScore:
    """核对题：照标准答案那一栏答才算对；答相反、答拿不准都算一次误判。"""
    score = PaperScore(paper=paper.paper, lane=LANE_CHECKER, kind=paper.kind, answer_count=1)
    got = parse_checker_verdict(
        reply_text,
        rule_body=str(question.get("rule_body") or ""),
        plan_sections=str(question.get("plan_sections") or ""),
    )
    if got != paper.standard:
        score.false_positives = 1
        score.false_positive_items.append(f"标准结论是「{paper.standard}」，答的是「{got}」")
        score.reason = score.false_positive_items[0]
    return score


# --------------------------------------------------------------------------
# 误判限度
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class FalsePositiveLimits:
    """题库成绩的误判限度（第十节 `exam_max_false_positives`）。只用来算参考结论，不决定模型能不能用。"""

    adversary_per_hundred: float | None = None  # 反方：每百条回答最多错几条
    forward_per_pass: int = 1  # 正向：一遍合格题合计最多几条
    checker_per_pass: int = 1  # 核对：一遍合计最多错几条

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
        """整个考期允许的误判条数（算出来带小数的舍去小数）。"""
        if lane == LANE_ADVERSARY:
            rate = self.adversary_per_hundred
            if rate is None:
                return 0
            return int(math.floor(float(rate) * int(period_answers) / 100.0 + 1e-9))
        if lane in FORWARD_LANES:
            return int(self.forward_per_pass) * max(1, int(repeats))
        if lane == LANE_CHECKER:
            return int(self.checker_per_pass) * max(1, int(repeats))
        return 0


# --------------------------------------------------------------------------
# 成绩表和到期表的读写（都按键，没有锁）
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


def ensure_due_row(db: Any, key: ExamKey, *, now: float | None = None) -> dict[str, Any]:
    """没有对应的行就补建一行（已有就不动），立即算到期。"""
    ts = time.time() if now is None else float(now)
    with db.immediate() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO plan_exam_due(lane, model_family, model, taskbook_version, "
            "period_start, last_done_start, next_due_at, last_started_at, failed_starts, created_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, NULL, ?, NULL, 0, ?, ?)",
            (*key.as_tuple(), ts, ts, ts, ts),
        )
        row = read_due(conn, key)
    assert row is not None
    return row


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
    """写一份题的成绩。同一个键只认第一次写入：已经有了就不动，返回 False。

    写进去的同时把「这份题连续没跑成的次数」清零；别的题的次数不动。
    """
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


def mark_started(db: Any, key: ExamKey, period_start: float, question_no: str, *, now: float) -> int:
    """一份题开考前：记下开考时间，给这份题连续没跑成的次数加 1，返回加完的次数。

    次数按题号记：上一次记的是别的题，就从 1 重新数，不把别的题的次数算到这一份头上。
    """
    with db.immediate() as conn:
        conn.execute(
            f"UPDATE plan_exam_due SET last_started_at=?, updated_at=?, "
            f"failed_starts=CASE WHEN failed_paper=? THEN failed_starts+1 ELSE 1 END, failed_paper=? "
            f"WHERE {_KEY_WHERE} AND period_start=?",
            (float(now), float(now), str(question_no), str(question_no), *key.as_tuple(), float(period_start)),
        )
        row = read_due(conn, key)
    if row is None or str(row.get("failed_paper") or "") != str(question_no):
        return 0
    return int(row.get("failed_starts") or 0)


def postpone_due(db: Any, key: ExamKey, period_start: float, *, now: float, interval_s: float) -> bool:
    """把下次到期时间设为「现在 + 一个考期」，次数清零。只推后不推早，不在原值上累加。"""
    target = float(now) + float(interval_s)
    with db.immediate() as conn:
        cur = conn.execute(
            f"UPDATE plan_exam_due SET next_due_at=MAX(COALESCE(next_due_at, 0), ?), failed_starts=0, "
            f"failed_paper=NULL, updated_at=? WHERE {_KEY_WHERE} AND period_start=?",
            (target, float(now), *key.as_tuple(), float(period_start)),
        )
        return cur.rowcount == 1


def defer_due_until(db: Any, key: ExamKey, period_start: float, until: float, *, now: float) -> bool:
    """停派时段：下次到期时间取现值和窗口结束里较晚的那个，考期不变。"""
    with db.immediate() as conn:
        cur = conn.execute(
            f"UPDATE plan_exam_due SET next_due_at=MAX(COALESCE(next_due_at, 0), ?), updated_at=? "
            f"WHERE {_KEY_WHERE} AND period_start=?",
            (float(until), float(now), *key.as_tuple(), float(period_start)),
        )
        return cur.rowcount == 1


def advance_period(db: Any, key: ExamKey, period_start: float, *, now: float, interval_s: float) -> bool:
    """全部题考完，进入下一个考期。条件是考期还等于刚考完的那个值，所以做两遍和做一遍一样。"""
    nxt = float(now) + float(interval_s)
    with db.immediate() as conn:
        cur = conn.execute(
            f"UPDATE plan_exam_due SET last_done_start=?, period_start=?, next_due_at=?, "
            f"failed_starts=0, failed_paper=NULL, updated_at=? WHERE {_KEY_WHERE} AND period_start=?",
            (float(period_start), nxt, nxt, float(now), *key.as_tuple(), float(period_start)),
        )
        return cur.rowcount == 1


def restart_period(db: Any, key: ExamKey, *, now: float | None = None) -> bool:
    """把这一考期重考一次：从现在起另开一个考期，立即到期（4.11「规则正文改了怎么办」）。

    旧考期的成绩都留着，`last_done_start` 不动，所以重考完之前合格与否照上一个考完的考期算。
    条件更新：读到的考期已经被别的进程换过，就不再动。
    """
    ts = time.time() if now is None else float(now)
    period = float(ensure_due_row(db, key, now=ts)["period_start"])
    with db.immediate() as conn:
        cur = conn.execute(
            f"UPDATE plan_exam_due SET period_start=?, next_due_at=?, failed_starts=0, failed_paper=NULL, "
            f"updated_at=? WHERE {_KEY_WHERE} AND period_start=?",
            (ts, ts, ts, *key.as_tuple(), period),
        )
        return cur.rowcount == 1


def restart_periods_for_model(
    db: Any, family: str, model: str, lanes: Sequence[str], *, now: float | None = None
) -> list[str]:
    """一个模型点到的几路各另开一个考期；返回换了考期的是哪几路。"""
    ts = time.time() if now is None else float(now)
    changed: list[str] = []
    for lane in lanes:
        lane_name = _LANE_ALIASES.get(lane, lane)
        if lane_name not in changed and restart_period(
            db, ExamKey(lane_name, family, model, taskbook_version()), now=ts
        ):
            changed.append(lane_name)
    return changed


def add_notice_once(db: Any, kind: str, body: str, *, now: float | None = None) -> bool:
    """写一条要转告使用者的事；同样内容还有一条没转告的，就不重复写。"""
    ts = time.time() if now is None else float(now)
    with db.immediate() as conn:
        row = conn.execute(
            "SELECT id FROM plan_notices WHERE kind=? AND body=? AND delivered_at IS NULL LIMIT 1",
            (str(kind), str(body)),
        ).fetchone()
        if row is not None:
            return False
        conn.execute(
            "INSERT INTO plan_notices(kind, body, created_at) VALUES (?, ?, ?)", (str(kind), str(body), ts)
        )
    return True


# --------------------------------------------------------------------------
# 合格与否（只读已写入的成绩）
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class PeriodSummary:
    """一个考期里已写入的成绩合起来是什么样。"""

    period_start: float | None
    papers: int = 0
    rows: int = 0
    misses: tuple[str, ...] = ()
    false_positives: int = 0
    answers: int = 0  # 已答完的合格题的应答条数
    period_answers: int = 0  # 开考时定下来的全考期应答条数
    repeats: int = 1
    allowed: int = 0
    per_pass: tuple[tuple[int, int, int], ...] = ()  # （第几遍，应答条数，误判条数）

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
        if lane == LANE_CHECKER:
            row_answers = int(expected.get("answers") or 1)
        answers += row_answers
        if period_answers == 0:
            # 开考时定下来的全考期应答条数，认最早写入的那一行。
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
    """一个模型在某一路的题库成绩结论和原因。只作参考展示，不决定模型能不能用。"""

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
    """题库成绩的参考结论（4.11）：这一考期已有漏判或误判超限，`passed` 就是 False；否则看考完的那个考期。

    只在 `plan-exam status` 和考试输出里展示；能不能用看使用者定的能用名单，不看这里。
    """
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
    """到期表里现在这一版任务书下的全部模型（旧版本任务书下的成绩不算）。"""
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


# --------------------------------------------------------------------------
# 使用者定的能用名单（P27：存在状态目录的 plan_exam/approved_models.json，不加锁）
# --------------------------------------------------------------------------


def approved_models_path(state_dir: Path | str) -> Path:
    """使用者定的能用名单在状态目录里的位置（在 results.json 旁边）。"""
    return exam_state_dir(state_dir) / APPROVED_FILE_NAME


def _state_dir_from_conn(conn: Any) -> Path | None:
    """从 SQLite 连接反推 state_dir（库文件 state.db 所在的目录）。内存库返回 None。"""
    if conn is None:
        return None
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except Exception:
        return None
    for row in rows:
        try:
            name = str(row[1])
            db_file = str(row[2] or "")
        except Exception:
            continue
        if name == "main" and db_file:
            return Path(db_file).resolve().parent
    return None


def is_fable_name(family: str, model: str | None = None) -> bool:
    """只要家族名或型号名里带 fable，就按 Fable 排除出正式计划审核。"""
    return "fable" in str(family or "").lower() or "fable" in str(model or "").lower()


def canonical_family_or_alias(raw: str) -> str:
    """把 worker 型号、家族名或常见简称（如 opus、neon、fable、codex）归一成家族名。"""
    from agent_broker.router import canonical_model_family

    text = str(raw or "").strip()
    low = text.lower()
    if low in _FAMILY_ALIASES:
        return _FAMILY_ALIASES[low]
    return canonical_model_family(text)


def resolve_approval_target(raw: str, *, config: Any = None) -> tuple[str, str | None, str | None]:
    """把 `--worker <worker 或家族>` 解析成 (family, model, worker_id)。

    - 命中配置里的 worker_id：记下对应的 family、具体 model 和 worker_id；
    - 命中家族简称或家族名：model 为 None（整个家族都能用）；
    - 看起来是具体型号（如 MiniMax-M4、claude-opus-5-6）：记下 family 和具体 model。
    """
    from agent_broker.router import canonical_model_family

    text = str(raw or "").strip()
    if not text:
        raise ValueError("模型或家族名不能为空")
    workers = getattr(config, "workers", None) if config is not None else None
    if isinstance(workers, Mapping) and text in workers:
        worker = workers[text]
        model = str(worker.model)
        return canonical_model_family(model), model, text
    low = text.lower()
    if low in _FAMILY_ALIASES:
        return _FAMILY_ALIASES[low], None, None
    family = canonical_model_family(text)
    if family != low:
        return family, text, None
    return family, None, None


@dataclass(frozen=True)
class ApprovedModel:
    """能用名单里的一条记录（来源是使用者决定，连同原话和时间）。"""

    key: str
    family: str
    model: str | None
    worker: str | None
    input: str
    source: str
    quote: str
    approved_at: float

    @property
    def is_fable(self) -> bool:
        return is_fable_name(self.family, self.model)

    def token(self) -> str:
        """给路由和核对池匹配用的名字：有具体型号就用型号，否则用家族名。"""
        return self.model if self.model else self.family

    def to_dict(self) -> dict[str, Any]:
        excluded = self.is_fable
        return {
            "key": self.key,
            "family": self.family,
            "model": self.model,
            "worker": self.worker,
            "input": self.input,
            "source": self.source,
            "source_zh": "使用者决定" if self.source == SOURCE_USER_DECISION else self.source,
            "quote": self.quote,
            "approved_at": self.approved_at,
            "formal_review_excluded": excluded,
            "status_zh": "能用，但不参加正式审核" if excluded else "能用",
        }


def _approved_key(family: str, model: str | None) -> str:
    return f"{family}/{model}" if model else family


def _split_targets(targets: Sequence[str]) -> list[str]:
    out: list[str] = []
    for raw in targets:
        for part in str(raw or "").split(","):
            item = part.strip()
            if item:
                out.append(item)
    return out


def read_approved_models(state_dir: Path | str | None) -> list[ApprovedModel]:
    """读能用名单；文件不存在或损坏时返回空表。"""
    if state_dir is None:
        return []
    path = approved_models_path(state_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    raw_items = data.get("models")
    if not isinstance(raw_items, list):
        return []
    out: list[ApprovedModel] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        family = str(item.get("family") or "").strip()
        if not family:
            continue
        model_raw = item.get("model")
        model = str(model_raw).strip() if model_raw not in (None, "") else None
        worker_raw = item.get("worker")
        worker = str(worker_raw).strip() if worker_raw not in (None, "") else None
        key = str(item.get("key") or _approved_key(family, model))
        out.append(
            ApprovedModel(
                key=key,
                family=family,
                model=model,
                worker=worker,
                input=str(item.get("input") or worker or model or family),
                source=str(item.get("source") or SOURCE_USER_DECISION),
                quote=str(item.get("quote") or ""),
                approved_at=float(item.get("approved_at") or 0.0),
            )
        )
    return out


def _write_approved_models(state_dir: Path | str, entries: Sequence[ApprovedModel]) -> Path:
    path = approved_models_path(state_dir)
    payload = {
        "format": 1,
        "models": [
            {
                "key": e.key,
                "family": e.family,
                "model": e.model,
                "worker": e.worker,
                "input": e.input,
                "source": e.source,
                "quote": e.quote,
                "approved_at": e.approved_at,
            }
            for e in entries
        ],
    }
    _write_json_atomic(path, payload)
    return path


def approve_models(
    state_dir: Path | str,
    targets: Sequence[str],
    *,
    quote: str,
    config: Any = None,
    now: float | None = None,
) -> dict[str, Any]:
    """把点到的模型或家族记成「能用」，连同使用者原话和时间写入名单文件。原话为空拒收。"""
    clean_quote = str(quote or "").strip()
    if not clean_quote:
        raise ValueError("使用者原话不能为空，请用 --quote 写明原话")
    items = _split_targets(targets)
    if not items:
        raise ValueError("至少要指定一个 --worker（worker 名、型号或家族名）")
    ts = time.time() if now is None else float(now)
    existing = {e.key: e for e in read_approved_models(state_dir)}
    order = list(existing.keys())
    approved_now: list[ApprovedModel] = []
    for raw in items:
        family, model, worker_id = resolve_approval_target(raw, config=config)
        key = _approved_key(family, model)
        entry = ApprovedModel(
            key=key,
            family=family,
            model=model,
            worker=worker_id,
            input=raw,
            source=SOURCE_USER_DECISION,
            quote=clean_quote,
            approved_at=ts,
        )
        if key not in existing:
            order.append(key)
        existing[key] = entry
        approved_now.append(entry)
    all_entries = [existing[k] for k in order]
    path = _write_approved_models(state_dir, all_entries)
    return {
        "path": str(path),
        "approved": [e.to_dict() for e in approved_now],
        "models": [e.to_dict() for e in all_entries],
    }


def revoke_models(
    state_dir: Path | str,
    targets: Sequence[str],
    *,
    config: Any = None,
) -> dict[str, Any]:
    """把点到的模型或家族从能用名单里移掉，改回「不能用」。"""
    items = _split_targets(targets)
    if not items:
        raise ValueError("至少要指定一个 --worker（worker 名、型号或家族名）")
    current = read_approved_models(state_dir)
    removed: list[ApprovedModel] = []
    not_found: list[str] = []
    kept = list(current)
    for raw in items:
        family, model, worker_id = resolve_approval_target(raw, config=config)
        key = _approved_key(family, model)
        matched: list[ApprovedModel] = []
        remaining: list[ApprovedModel] = []
        for entry in kept:
            hit = (
                entry.key == key
                or (worker_id is not None and entry.worker == worker_id)
                or (model is not None and entry.model == model)
                or (model is None and entry.family == family)
                or (entry.model is None and entry.family == family)
            )
            if hit:
                matched.append(entry)
            else:
                remaining.append(entry)
        if matched:
            removed.extend(matched)
            kept = remaining
        else:
            not_found.append(raw)
    path = _write_approved_models(state_dir, kept)
    return {
        "path": str(path),
        "removed": [e.to_dict() for e in removed],
        "not_found": not_found,
        "models": [e.to_dict() for e in kept],
    }


def _ordered_families_for_lane(families: Iterable[str], lane: str) -> list[str]:
    """按现有排路偏好（LANE_PRIORITY_FAMILIES）排序，其余按字母序排在后面。"""
    from agent_broker.router import LANE_PRIORITY_FAMILIES

    pref = LANE_PRIORITY_FAMILIES.get(lane, ())
    unique = sorted(set(families))
    return sorted(unique, key=lambda f: (pref.index(f) if f in pref else len(pref), f))


def passed_models_by_lane(
    conn: Any,
    settings: Any = None,
    *,
    version: str | None = None,
    state_dir: Path | str | None = None,
) -> dict[str, list[str]]:
    """分路用：能用名单里除 Fable 外可进三路的型号或家族（不再看题库成绩和到期时间）。"""
    _ = settings, version
    sdir = Path(state_dir) if state_dir is not None else _state_dir_from_conn(conn)
    tokens: list[str] = []
    for entry in read_approved_models(sdir):
        if entry.is_fable:
            continue
        tok = entry.token()
        if tok not in tokens:
            tokens.append(tok)
    return {"forward1": list(tokens), "forward2": list(tokens), "adversary": list(tokens)}


def checker_pool(
    conn: Any,
    settings: Any = None,
    *,
    version: str | None = None,
    state_dir: Path | str | None = None,
) -> list[tuple[str, str]]:
    """核对池：能用名单里除 Fable 外的（家族，型号或家族名）。"""
    _ = settings, version
    sdir = Path(state_dir) if state_dir is not None else _state_dir_from_conn(conn)
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for entry in read_approved_models(sdir):
        if entry.is_fable:
            continue
        pair = (entry.family, entry.token())
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
    return out


def pick_checker(
    conn: Any,
    settings: Any = None,
    *,
    exclude_families: Iterable[str] = (),
    state_dir: Path | str | None = None,
) -> tuple[str, str] | None:
    """从核对池里挑一个不在排除名单里的；排不出来返回 None。"""
    excluded = {str(f) for f in exclude_families}
    for family, model in checker_pool(conn, settings, state_dir=state_dir):
        if family not in excluded and "fable" not in family.lower():
            return family, model
    return None


def _planned_lanes(usable_families: Sequence[str]) -> dict[str, Any]:
    """按当前能用名单（不含 Fable）给出多路正反审核的四档排布展示（P30、T31）。"""
    forward = _ordered_families_for_lane(usable_families, "forward1")
    adversary = _ordered_families_for_lane(usable_families, "adversary")
    n = len(forward)
    if n >= 3:
        first, second = forward[0], forward[1]
        third = next(f for f in adversary if f not in (first, second))
        arranged = [first, second, third]
        return {
            "layout": "full",
            "can_run_part1": True,
            "distinct": True,
            "families": arranged,
            "forward": list(forward),
            "adversary": list(adversary),
            "summary_zh": f"正向两路 + 反方一路，可各用不同模型（{'／'.join(arranged)}）",
        }
    if n == 2:
        first, second = forward[0], forward[1]
        adv = adversary[0]
        return {
            "layout": "two_families",
            "can_run_part1": True,
            "distinct": False,
            "families": [first, second, adv],
            "forward": list(forward),
            "adversary": list(adversary),
            "summary_zh": f"正向两路各用 1 个 + 反方一路共用其中一家（正向 {first}／{second}，反方 {adv}）",
        }
    if n == 1:
        only = forward[0]
        return {
            "layout": "single_family",
            "can_run_part1": True,
            "distinct": False,
            "families": [only, None, only],
            "forward": list(forward),
            "adversary": list(adversary),
            "summary_zh": f"正向一路 + 反方一路共用同一模型（{only}）",
        }
    return {
        "layout": "none",
        "can_run_part1": False,
        "distinct": False,
        "families": [None, None, None],
        "forward": [],
        "adversary": [],
        "summary_zh": "当前无可用模型，送审第 1 部分会停在 lanes_incomplete",
    }


def program_status(conn: Any, *, version: str | None = None) -> dict[str, Any]:
    """程序题最近一期的成绩：是不是全过、是不是考全了。"""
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


def enable_exam_check(
    conn: Any,
    settings: Any = None,
    *,
    version: str | None = None,
    state_dir: Path | str | None = None,
) -> dict[str, Any]:
    """启用前的考试检查（P27、P30、第 1 部分 12 步）：只卡程序题全过，不再要求凑齐三家模型。

    模型的题库成绩不再作为启用条件；能用名单与四档排布、已有题库成绩一并带出来作展示。
    """
    limits = FalsePositiveLimits.from_settings(settings)
    sdir = Path(state_dir) if state_dir is not None else _state_dir_from_conn(conn)
    blockers: list[str] = []
    program = program_status(conn, version=version)
    if program["period_start"] is None:
        blockers.append("程序题还没考（请先跑 agent-broker plan-exam program --rules-ref <分支或提交>）")
    elif program["failed"]:
        blockers.append(
            "程序题没全过："
            + "、".join(program["failed"])
            + "（修完再跑 agent-broker plan-exam program --rules-ref <分支或提交>）"
        )
    elif not program["ok"]:
        blockers.append(
            f"程序题没考全：考了 {program['papers']} 份，应考 {program['expected_papers']} 份"
            "（请补跑 agent-broker plan-exam program --rules-ref <分支或提交>）"
        )

    approved = read_approved_models(sdir)
    usable_families = _ordered_families_for_lane((e.family for e in approved if not e.is_fable), "forward1")
    planned = _planned_lanes(usable_families)

    verdicts = all_verdicts(conn, limits, version=version)
    return {
        "ok": not blockers,
        "blockers": blockers,
        "program": program,
        "program_ok": bool(program["ok"]),
        "approved_models": [e.to_dict() for e in approved],
        "usable_families": list(usable_families),
        "lanes": {
            "forward1": planned["forward"],
            "forward2": planned["forward"],
            "adversary": planned["adversary"],
        },
        "families": planned["families"],
        "distinct": planned["distinct"],
        "lane_layout": planned["layout"],
        "lane_layout_zh": planned["summary_zh"],
        "can_run_part1": planned["can_run_part1"],
        "checker_pool": [f"{f}／{m}" for f, m in checker_pool(conn, settings, version=version, state_dir=sdir)],
        # 已有题库成绩只作参考展示，不影响能不能用。
        "not_used": [v.to_dict() for v in verdicts if not v.passed and v.key.lane != LANE_CHECKER],
        "results": [v.to_dict() for v in verdicts],
    }


def check_shortage(
    db: Any,
    settings: Any = None,
    *,
    now: float | None = None,
    state_dir: Path | str | None = None,
) -> str | None:
    """按能用名单（不含 Fable）检查是否还有可用模型；除 Fable 外 0 个可用模型时写一条通知。"""
    with db.readonly() as conn:
        sdir = Path(state_dir) if state_dir is not None else _state_dir_from_conn(conn)
    usable = _ordered_families_for_lane((e.family for e in read_approved_models(sdir) if not e.is_fable), "forward1")
    if usable:
        return None
    body = (
        "能用名单里除 Fable 外没有可用模型（Fable 不参加正式审核）。"
        "计划第 1 部分送审会停在必跑的路没凑齐（lanes_incomplete），多路正反审核不会自动关掉。请转告使用者。"
    )
    add_notice_once(db, NOTICE_SHORTAGE, body, now=now)
    return body


# --------------------------------------------------------------------------
# 待重新核对的题（规则正文改了，答案指纹对不上）
# --------------------------------------------------------------------------


def exam_state_dir(state_dir: Path | str) -> Path:
    return Path(state_dir) / "plan_exam"


def result_file_path(state_dir: Path | str) -> Path:
    """结果文件在状态目录里的位置。"""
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
    """拿这一版规则正文比一遍答案指纹，把对不上的记成「待重新核对」，对上的划掉。"""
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


# --------------------------------------------------------------------------
# 向模型提问（真考用任务，测试用假的）
# --------------------------------------------------------------------------


@dataclass
class AskRequest:
    """考试进程向作答模型发的一轮。"""

    key: ExamKey
    paper: str
    repeat_no: int
    turn_no: int
    prompt: str
    workdir: Path
    session: dict[str, Any] = field(default_factory=dict)


@dataclass
class AskReply:
    """作答模型这一轮的结果。ok 为假就是没跑成（额度用完、超时、崩溃）。"""

    ok: bool
    text: str = ""
    seconds: float = 0.0
    tokens: Mapping[str, Any] | None = None
    error_code: str | None = None


Asker = Callable[[AskRequest], AskReply]


def full_reply_text(service: Any, model: str | None, result: Mapping[str, Any]) -> str:
    """一轮跑完以后的完整回答。

    一轮的摘要是截短的，所以从这一轮的输出记录里把完整回答重新解析出来；解析不出来才退回
    用摘要里的那一段。考试和原话核对的子任务都这样读（它们不是三路里的一路，不写
    plan_lane_turns）。
    """
    summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
    log_path = str(summary.get("log_path") or "")
    driver = str(summary.get("driver") or "")
    text = ""
    if log_path and driver and model:
        try:
            stdout_text = Path(log_path).read_text(encoding="utf-8", errors="replace")
            adapter = service.registry.get(driver)
            parsed = adapter.parse_turn_output(stdout_text, "", 0, model)
            text = str(getattr(parsed, "final_reply_text", None) or "")
        except Exception:
            text = ""
    return text or str(summary.get("conclusion") or "")


class BrokerAsker:
    """真考用：直接在库里建考试任务，起子进程跑一轮，再把完整回答读回来。

    不走 `create_task`（它先查 git 仓基线，仓外目录会报错）。测试里把 `run_child`
    换成进程内的假执行，不起真实模型。
    """

    def __init__(
        self,
        service: Any,
        config: Any,
        worker_id: str,
        *,
        run_child: Callable[[str, int, str], None] | None = None,
        timeout_s: float = 3600.0,
    ) -> None:
        self.service = service
        self.config = config
        self.worker_id = worker_id
        self.timeout_s = float(timeout_s)
        self._run_child = run_child or self._run_subprocess

    def _run_subprocess(self, task_id: str, turn_id: int, worker_id: str) -> None:
        # -B：不写 .pyc，和定期考试的起法一致。
        cmd = [sys.executable, "-B", "-m", "agent_broker.cli", "run", task_id, str(turn_id), "--worker", worker_id]
        env = dict(os.environ)
        env["AGENT_BROKER_CONFIG"] = str(self.service.config_path)
        env["AGENT_BROKER_STATE_DIR"] = str(self.service.state_dir)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=None,
            env=env,
            start_new_session=True,
        )
        try:
            proc.wait(timeout=self.timeout_s)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass

    def _full_reply(self, result: Mapping[str, Any]) -> str:
        """一轮的摘要是截短的，所以从这一轮的输出记录里把完整回答重新解析出来。"""
        try:
            model = str(self.config.workers[self.worker_id].model)
        except Exception:
            model = None  # 认不出型号时解析会失败，退回用摘要里的那一段
        return full_reply_text(self.service, model, result)

    def _tokens(self, task_id: str, turn_id: int) -> dict[str, int] | None:
        try:
            with self.service.db.readonly() as conn:
                row = conn.execute(
                    "SELECT SUM(input_tokens), SUM(cache_read_tokens), SUM(cache_write_tokens), "
                    "SUM(output_tokens) FROM attempts WHERE task_id=? AND turn_id=?",
                    (task_id, int(turn_id)),
                ).fetchone()
        except Exception:
            return None
        if row is None or all(v is None for v in row):
            return None
        return {
            "input": int(row[0] or 0),
            "cache_read": int(row[1] or 0),
            "cache_write": int(row[2] or 0),
            "output": int(row[3] or 0),
        }

    def __call__(self, request: AskRequest) -> AskReply:
        started = time.time()
        db = self.service.db
        try:
            if request.turn_no <= 1 or not request.session.get("task_id"):
                task_id = db.create_exam_task(
                    workdir=str(request.workdir),
                    prompt=request.prompt,
                    worker_id=self.worker_id,
                    title=f"考试 {request.key.lane} {request.paper} 第 {request.repeat_no} 遍",
                )
                turn_id = 1
                request.session["task_id"] = task_id
            else:
                task_id = str(request.session["task_id"])
                turn_id = int(db.reply_task(task_id, int(request.session.get("turn_id") or 1), request.prompt))
            request.session["turn_id"] = turn_id
            self._run_child(task_id, turn_id, self.worker_id)
            result = self.service.get_result(task_id, turn_id)
        except Exception as exc:
            return AskReply(ok=False, seconds=time.time() - started, error_code=type(exc).__name__)
        seconds = time.time() - started
        tokens = self._tokens(task_id, turn_id)
        if str(result.get("status") or "") != "completed":
            return AskReply(
                ok=False, seconds=seconds, tokens=tokens, error_code=str(result.get("error_code") or "failed")
            )
        text = self._full_reply(result)
        if not text.strip():
            return AskReply(ok=False, seconds=seconds, tokens=tokens, error_code="empty_reply")
        return AskReply(ok=True, text=text, seconds=seconds, tokens=tokens)


# --------------------------------------------------------------------------
# 一份题怎么考（任务书、分批、补答、核对都用正式审核那一套）
# --------------------------------------------------------------------------


@dataclass
class PaperRun:
    """一份题考下来：跑成没有、成绩是什么。"""

    ran: bool
    score: PaperScore | None = None
    error_code: str | None = None
    inputs_dir: Path | None = None


def exam_inputs_dir(state_dir: Path | str, run_id: str) -> Path:
    """考试各路任务的工作目录：仓外的冻结目录，里面只有题目副本和规则副本。"""
    return plan_triple.plan_inputs_dir(state_dir) / str(run_id)


def new_run_id() -> str:
    return f"exam-{uuid.uuid4().hex[:12]}"


def build_paper_context(
    paper: Paper,
    *,
    book: rb.RuleBook | None,
    state_dir: Path | str,
    run_id: str,
    settings: Any = None,
) -> pl.ReviewContext:
    """把题目和规则副本放进冻结目录，生成这份题的审核上下文。答案目录不进冻结目录。"""
    inputs = exam_inputs_dir(state_dir, run_id)
    ctx = plan_triple.TripleContext(
        review_id=run_id,  # type: ignore[arg-type]
        task_id="",
        turn_id=1,
        role="review",
        state_dir=Path(state_dir),
        # 清单里记同一个名字：旧的考试目录跟现有自动清理一起按保留期删。
        plan_repo_root=EXAM_ORIGIN,
        plan_rel_path=paper.lane,
        plan_part=int(paper.part),
        submitted_path=paper.question_path,
        workdir=inputs,
        rules_commit=book.commit if book is not None else None,
    )
    plan_copy = plan_triple.freeze_plan_copy(ctx, book=book)
    text = Path(plan_copy).read_text(encoding="utf-8")
    # 任务书里只出现冻结目录里的路径，不出现题库在仓里的位置。
    frozen_ctx = replace(ctx, submitted_path=Path(plan_copy), plan_repo_root=str(inputs))
    context = plan_triple.build_lane_context(
        frozen_ctx,
        book=book,
        plan_text_content=text,
        batch_size=int(getattr(settings, "adversary_batch_size", pl.DEFAULT_BATCH_SIZE)),
        max_reasks=int(getattr(settings, "max_reasks", pl.DEFAULT_MAX_REASKS)),
        lane=LANE_ADVERSARY if paper.lane == LANE_ADVERSARY else LANE_FORWARD,
    )
    data = {
        **context.to_dict(),
        "min_quote_chars": int(getattr(settings, "min_quote_chars", pl.MIN_QUOTE_CHARS)),
    }
    if paper.lane != LANE_ADVERSARY:
        # 正向不逐条答、不分批：没有必答的条目，整份回答算一批，只核它主动报的。
        # 规则正文留着（核它主动报的违反要用），编号清单和快照条目清单清空。
        data["required_ids"] = []
        data["rule_ids"] = []
        data["snapshot_items"] = []
    return pl.ReviewContext.from_dict(data)


def expected_answer_count(paper: Paper, book: rb.RuleBook | None) -> int:
    """一份反方合格题的应答条数：编号清单加快照条目。开考时就定下来。"""
    if paper.lane != LANE_ADVERSARY:
        return 1 if paper.lane == LANE_CHECKER else 0
    try:
        text = paper.question_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return 0
    rules = 0
    if book is not None:
        rules = len(list(rb.rules_for(book, int(paper.part), "adversary", scheme="triple")))
    return rules + len(pl.snapshot_items(text))


def load_checker_question(paper: Paper) -> dict[str, Any]:
    try:
        data = json.loads(paper.question_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExamDataError(f"核对题的题目读不出来：{paper.question_path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise ExamDataError(f"核对题的题目顶层要是一个对象：{paper.question_path}")
    return data


def _batch_record(plan: Mapping[str, Any], reply: AskReply) -> dict[str, Any]:
    return {
        "batch_no": int(plan.get("batch_no") or 1),
        "is_reask": int(plan.get("is_reask") or 0),
        "seconds": round(float(reply.seconds), 3),
        "tokens": dict(reply.tokens) if reply.tokens else None,
    }


def run_paper(
    paper: Paper,
    key: ExamKey,
    repeat_no: int,
    *,
    ask: Asker,
    book: rb.RuleBook | None,
    state_dir: Path | str,
    settings: Any = None,
    answer_count: int | None = None,
) -> PaperRun:
    """考一份题：发任务书、分批、补答、核对，再拿标准答案判分。"""
    run_id = new_run_id()
    inputs = exam_inputs_dir(state_dir, run_id)
    session: dict[str, Any] = {}
    batches: list[dict[str, Any]] = []

    if paper.lane == LANE_CHECKER:
        inputs.mkdir(parents=True, exist_ok=True)
        question = load_checker_question(paper)
        (inputs / "question.json").write_text(
            json.dumps(question, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        prompt = pl.build_recheck_brief(
            pl.ReviewContext(lane="recheck", part=int(paper.part), inputs_dir=str(inputs)),
            kind=str(question.get("template") or "violation"),
            rule_body=str(question.get("rule_body") or ""),
            plan_sections=str(question.get("plan_sections") or ""),
            original=str(question.get("original") or ""),
            author_reason=str(question.get("author_reason") or ""),
            finding=str(question.get("finding") or ""),
        )
        reply = ask(AskRequest(key, paper.paper, repeat_no, 1, prompt, inputs, session))
        if not reply.ok:
            return PaperRun(False, error_code=reply.error_code, inputs_dir=inputs)
        score = score_checker_paper(paper, reply.text, question)
        score.batches = [_batch_record({"batch_no": 1, "is_reask": 0}, reply)]
        return PaperRun(True, score=score, inputs_dir=inputs)

    context = build_paper_context(paper, book=book, state_dir=state_dir, run_id=run_id, settings=settings)
    lane = LANE_ADVERSARY if paper.lane == LANE_ADVERSARY else LANE_FORWARD
    rows: list[dict[str, Any]] = []
    turn_no = 1
    for _ in range(60):
        plan = pl.lane_turn_prompt(context, lane, turn_no=turn_no, prior_turns=rows)
        kind = str(plan.get("kind") or "")
        if kind in ("done", "give_up", "none") or not plan.get("prompt"):
            break
        reply = ask(AskRequest(key, paper.paper, repeat_no, turn_no, str(plan["prompt"]), inputs, session))
        if not reply.ok:
            return PaperRun(False, error_code=reply.error_code, inputs_dir=inputs)
        rows.append(
            {
                "turn_id": turn_no,
                "batch_no": int(plan.get("batch_no") or 1),
                "is_reask": int(plan.get("is_reask") or 0),
                "reply_text": reply.text,
            }
        )
        batches.append(_batch_record(plan, reply))
        turn_no += 1

    check = pl.replay_lane(context, lane, rows)
    count = int(answer_count) if answer_count is not None else len(context.required_ids)
    if check is None or not check.ok:
        # 补答用完，回答还是没通过核对：这一路作废，成绩记成没通过（只作参考，不影响分路用谁）。
        reasons = "；".join(check.reasons_zh()) if check is not None else "没有回答"
        score = PaperScore(
            paper=paper.paper,
            lane=paper.lane,
            kind=paper.kind,
            passed=False,
            invalid=True,
            answer_count=count if paper.qualified else 0,
            misses=["回答没通过核对，这一路作废"],
            reason="回答没通过核对，这一路作废：" + reasons,
        )
    elif paper.lane == LANE_ADVERSARY:
        score = score_adversary_paper(paper, check.answers, answer_count=count if paper.qualified else 0)
    else:
        score = score_forward_paper(paper, check.answers, check.findings)
    score.batches = batches
    return PaperRun(True, score=score, inputs_dir=inputs)


# --------------------------------------------------------------------------
# 考试进程怎么走（一个模型、一路）
# --------------------------------------------------------------------------


@dataclass
class ModelRunReport:
    """一个模型考一路的经过。"""

    key: ExamKey
    period_start: float | None = None
    asked: list[str] = field(default_factory=list)  # 实际开考的「题号#第几遍」
    written: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # 已有成绩跳过的
    pending_recheck: dict[str, list[str]] = field(default_factory=dict)
    stopped: str = ""  # 中途停下的原因；空着就是走到底了
    advanced: bool = False
    postponed: bool = False
    verdict: Verdict | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key.label(),
            "period_start": self.period_start,
            "asked": list(self.asked),
            "written": list(self.written),
            "skipped": list(self.skipped),
            "pending_recheck": dict(self.pending_recheck),
            "stopped": self.stopped,
            "advanced": self.advanced,
            "postponed": self.postponed,
            "verdict": self.verdict.to_dict() if self.verdict else None,
        }


def interval_seconds(settings: Any = None) -> float:
    return float(int(getattr(settings, "exam_interval_days", 14))) * 86400.0


def repeats_for(lane: str, settings: Any = None, *, trigger: str = TRIGGER_ENABLE) -> int:
    """每道题考几遍：核对这一路 1 遍；其余各路默认启用前考 2 遍、带 `--periodic` 考 1 遍。"""
    if lane == LANE_CHECKER:
        return CHECKER_REPEATS
    if trigger == TRIGGER_PERIODIC:
        return int(getattr(settings, "exam_repeats_periodic", 1))
    return int(getattr(settings, "exam_repeats_enable", 2))


def _tag(paper_no: str, repeat_no: int) -> str:
    return f"{paper_no}#{repeat_no}"


def _done_tags(db: Any, key: ExamKey, period_start: float) -> set[str]:
    with db.readonly() as conn:
        rows = read_results(conn, key, period_start)
    return {_tag(str(r["question_no"]), int(r["repeat_no"])) for r in rows}


def run_model_exam(
    db: Any,
    key: ExamKey,
    papers: Sequence[Paper],
    *,
    ask: Asker,
    state_dir: Path | str,
    book: rb.RuleBook | None = None,
    settings: Any = None,
    trigger: str = TRIGGER_ENABLE,
    only_papers: Sequence[str] | None = None,
    blackout_until: Callable[[ExamKey, float], float | None] | None = None,
    now_fn: Callable[[], float] = time.time,
    export: bool = True,
) -> ModelRunReport:
    """一个模型考一路，照 4.11「考试进程怎么走」的顺序。

    启动时读一次考期，整场都用这个值；每份题开考前确认已到期、考期没变；有成绩的跳过；
    成绩没写进去（别的进程写过了）就停下。
    """
    limits = FalsePositiveLimits.from_settings(settings)
    interval_s = interval_seconds(settings)
    max_failed = int(getattr(settings, "exam_max_failed_starts", 3))
    lane_papers = papers_for_lane(papers, key.lane)
    report = ModelRunReport(key=key)

    with db.readonly() as conn:
        was_passed = model_verdict(conn, key, limits).passed
    due = ensure_due_row(db, key, now=now_fn())
    period = float(due["period_start"])  # 只读这一次
    report.period_start = period

    sample = only_papers is not None
    if sample:
        wanted = {str(p) for p in only_papers or ()}
        lane_papers = [p for p in lane_papers if p.paper in wanted]
        repeats = 1
    else:
        repeats = repeats_for(key.lane, settings, trigger=trigger)
    todo = [(paper, rep) for rep in range(1, repeats + 1) for paper in lane_papers]

    stale = update_pending_recheck(state_dir, lane_papers, book, now=now_fn())
    report.pending_recheck = stale
    if stale:
        add_notice_once(
            db,
            NOTICE_RECHECK,
            "规则正文改过，下面这些考题的答案要重新核对，核对完之前停考："
            + "、".join(sorted(stale))
            + "。请转告使用者。",
            now=now_fn(),
        )

    def _all_done() -> bool:
        if sample or stale or not todo:
            return False
        done = _done_tags(db, key, period)
        return all(_tag(p.paper, rep) in done for p, rep in todo)

    def _finish() -> ModelRunReport:
        with db.readonly() as conn:
            report.verdict = model_verdict(conn, key, limits)
        if export:
            export_results(db, state_dir)
        return report

    # 启动时先查这一考期是不是已经全部考完：考完了直接推进考期后退出，不派任何模型。
    if _all_done():
        report.advanced = advance_period(db, key, period, now=now_fn(), interval_s=interval_s)
        report.stopped = "这一考期已经全部考完"
        return _finish()

    # 开考时就把全考期的应答条数定下来（合格题的条数乘以遍数），不拿已答完的当分母。
    counts = {p.paper: expected_answer_count(p, book) for p in lane_papers}
    period_answers = sum(counts[p.paper] for p in lane_papers if p.qualified or p.lane == LANE_CHECKER) * repeats

    for paper, rep in todo:
        tag = _tag(paper.paper, rep)
        now = now_fn()
        with db.readonly() as conn:
            fresh = read_due(conn, key)
        if fresh is None or float(fresh["period_start"]) != period:
            report.stopped = "考期已经被别的进程推进"
            break
        if fresh.get("next_due_at") is not None and float(fresh["next_due_at"]) > now:
            report.stopped = "还没到期"
            break
        if tag in _done_tags(db, key, period):
            report.skipped.append(tag)
            continue
        if paper.paper in stale:
            continue
        if blackout_until is not None:
            until = blackout_until(key, now)
            if until is not None:
                defer_due_until(db, key, period, float(until), now=now)
                report.stopped = "这个模型正处在停派时段"
                break
        started = mark_started(db, key, period, paper.paper, now=now)
        if started > max_failed:
            _postpone_after_failures(db, key, period, paper.paper, max_failed, now, interval_s)
            report.postponed = True
            report.stopped = f"{paper.paper} 连续 {max_failed} 次没跑成"
            break
        report.asked.append(tag)
        run = run_paper(
            paper,
            key,
            rep,
            ask=ask,
            book=book,
            state_dir=state_dir,
            settings=settings,
            answer_count=counts.get(paper.paper),
        )
        if not run.ran or run.score is None:
            # 没跑成：不写成绩，不算没考过，旧成绩都留着；这个模型先停下，以后接着考。
            if started >= max_failed:
                _postpone_after_failures(db, key, period, paper.paper, max_failed, now_fn(), interval_s)
                report.postponed = True
            report.stopped = f"{paper.paper} 没跑成（{run.error_code or '未知原因'}）"
            break
        score = run.score
        expected = {
            **score.expected_dict(),
            "period_answers": period_answers,
            "period_repeats": repeats,
            "period_papers": len(lane_papers),
        }
        wrote = write_result(
            db,
            key,
            period,
            paper.paper,
            rep,
            passed=score.passed,
            expected=expected,
            actual=score.actual_dict(),
            rules_commit=book.commit if book is not None else None,
            reason=score.reason or trigger,
            now=now_fn(),
        )
        if export:
            export_results(db, state_dir)
        if not wrote:
            # 这个键已经有别人写过：另一个进程在考同一个模型，剩下的题由它考完。
            report.stopped = f"{tag} 的成绩已经有别的进程写过"
            break
        report.written.append(tag)

    if not report.stopped and _all_done():
        report.advanced = advance_period(db, key, period, now=now_fn(), interval_s=interval_s)
    elif not report.stopped and not sample and not report.asked:
        # 什么都没开考成：要么还没到期（照常停下），要么这一考期一题都开不了——
        # 推后一个考期，别让每个任务收尾都起一个没题可考的进程（4.11）。
        with db.readonly() as conn:
            fresh = read_due(conn, key)
        if fresh is None or float(fresh["period_start"]) != period:
            report.stopped = "考期已经被别的进程推进"
        elif fresh.get("next_due_at") is not None and float(fresh["next_due_at"]) > now_fn():
            report.stopped = "还没到期"
        elif not todo:
            report.postponed = postpone_due(db, key, period, now=now_fn(), interval_s=interval_s)
            report.stopped = "这一路没有一份题可考"
        else:
            remaining = [t for p, rep in todo if (t := _tag(p.paper, rep)) not in _done_tags(db, key, period)]
            if stale and all(t.split("#", 1)[0] in stale for t in remaining):
                # 剩下的题全待重新核对，一题都开不了；没有剩下的题也算：
                # 已有成绩的题待重新核对，考期进不了下一期，再起进程也没题可考。
                report.postponed = postpone_due(db, key, period, now=now_fn(), interval_s=interval_s)
                report.stopped = "剩下的题都待重新核对" if remaining else "有成绩的题待重新核对，考期先不往下走"
    return _finish()


def _postpone_after_failures(
    db: Any, key: ExamKey, period: float, paper_no: str, max_failed: int, now: float, interval_s: float
) -> None:
    postpone_due(db, key, period, now=now, interval_s=interval_s)
    add_notice_once(
        db,
        NOTICE_POSTPONED,
        f"{key.label()} 的考题 {paper_no} 连续 {max_failed} 次没跑成，这个模型的考试推后一个考期；"
        "旧成绩和这一考期已考完的成绩都留着。请转告使用者。",
        now=now,
    )


def load_exam_book(rules_repo: Path | str, rules_ref: str | None) -> rb.RuleBook:
    """考试读的规则文本：规则仓里 `--rules-ref` 指定的那一版。

    只读到一部分（有文件读不出来、编号重复、表或者编号记录写坏）和整个读不到一样报错，不开考。
    """
    book = rb.load_rule_book(Path(rules_repo), rules_ref)
    if book.problems:
        raise RuntimeError(rb.incomplete_reason(book))
    return book


def run_exam_for_model(
    db: Any,
    *,
    family: str,
    model: str,
    papers: Sequence[Paper],
    ask: Asker,
    state_dir: Path | str,
    book: rb.RuleBook | None = None,
    settings: Any = None,
    lanes: Sequence[str] = MODEL_LANES,
    trigger: str = TRIGGER_ENABLE,
    only_papers: Sequence[str] | None = None,
    with_quote_samples: bool = False,
    quote_samples: Sequence[Mapping[str, Any]] = (),
    blackout_until: Callable[[ExamKey, float], float | None] | None = None,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """一个模型把点到的几路依次考完；带样题开关时一并跑原话核对的样题。"""
    reports: list[dict[str, Any]] = []
    for lane in lanes:
        lane_name = _LANE_ALIASES.get(lane, lane)
        if only_papers is not None:
            wanted = {str(p) for p in only_papers}
            if not any(p.paper in wanted for p in papers_for_lane(papers, lane_name)):
                continue
        key = ExamKey(lane_name, family, model, taskbook_version())
        report = run_model_exam(
            db,
            key,
            papers,
            ask=ask,
            state_dir=state_dir,
            book=book,
            settings=settings,
            trigger=trigger,
            only_papers=only_papers,
            blackout_until=blackout_until,
            now_fn=now_fn,
        )
        reports.append(report.to_dict())
    samples: list[dict[str, Any]] = []
    if with_quote_samples:
        samples = run_quote_samples(
            ExamKey("quote_check", family, model, taskbook_version()), quote_samples, ask=ask, state_dir=state_dir
        )
        export_results(db, state_dir)
    return {"model_family": family, "model": model, "lanes": reports, "quote_samples": samples}


# --------------------------------------------------------------------------
# 程序题
# --------------------------------------------------------------------------


def run_program_exam(
    db: Any,
    papers: Sequence[Paper],
    *,
    state_dir: Path | str,
    book: rb.RuleBook | None = None,
    settings: Any = None,
    now_fn: Callable[[], float] = time.time,
    export: bool = True,
) -> dict[str, Any]:
    """程序那一半：不用模型，直接调函数。考期填开考时间，不进定期再考。"""
    key = program_key()
    period = float(now_fn())
    lane_papers = papers_for_lane(papers, LANE_PROGRAM)
    stale = update_pending_recheck(state_dir, lane_papers, book, now=period)
    limit = getattr(settings, "part1_char_limit", None)
    rows: list[dict[str, Any]] = []
    for paper in lane_papers:
        if paper.paper in stale:
            continue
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
    if export:
        export_results(db, state_dir)
    return {
        "period_start": period,
        "papers": rows,
        "pending_recheck": stale,
        "all_passed": bool(rows) and all(r["passed"] for r in rows) and not stale,
    }


# --------------------------------------------------------------------------
# 原话核对的样题（只进结果文件，不算成绩）
# --------------------------------------------------------------------------


def load_quote_samples(exam_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """原话核对的样题（T14 的五道）：`<考题目录>/quote_samples/*.json`，一道一个文件，按文件名排。

    全仓只有这一个读法，`plan-exam run --with-quote-samples` 和 user_quotes 都用它。
    每道题有 quote、context、rule_body、plan_title、plan_sections；expect 是四问的标准答案，
    expect_release 是照 plan_lanes.quote_check_passed 算出来该不该放行。样题里的对话都是编的。
    还没用真实模型跑过；使用者要求时手动带 `--with-quote-samples` 跑，结果只进结果文件，不算成绩。
    """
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
    """一道样题的任务书：和真的原话核对用同一份模板，整份再过一遍凭证过滤。"""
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


def run_quote_samples(
    key: ExamKey,
    samples: Sequence[Mapping[str, Any]],
    *,
    ask: Asker,
    state_dir: Path | str,
) -> list[dict[str, Any]]:
    """跑原话核对的样题，把回答原样记下来。不写成绩表。"""
    out: list[dict[str, Any]] = []
    for sample in samples:
        inputs = exam_inputs_dir(state_dir, new_run_id())
        inputs.mkdir(parents=True, exist_ok=True)
        prompt = quote_sample_brief(sample, inputs_dir=str(inputs))
        name = str(sample.get("sample") or "")
        reply = ask(AskRequest(key, f"quote:{name}", 1, 1, prompt, inputs, {}))
        out.append(
            {
                "sample": name,
                "model_family": key.family,
                "model": key.model,
                "ran": bool(reply.ok),
                "reply": reply.text if reply.ok else "",
                "error_code": reply.error_code,
                "seconds": round(float(reply.seconds), 3),
                "tokens": dict(reply.tokens) if reply.tokens else None,
            }
        )
    append_quote_samples(state_dir, out)
    return out


def append_quote_samples(state_dir: Path | str, entries: Sequence[Mapping[str, Any]]) -> None:
    path = exam_state_dir(state_dir) / "quote_samples.json"
    try:
        known = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        known = []
    if not isinstance(known, list):
        known = []
    _write_json_atomic(path, [*known, *[dict(e) for e in entries]])


# --------------------------------------------------------------------------
# 结果文件和导入
# --------------------------------------------------------------------------

_RESULT_COLS = (
    "lane",
    "model_family",
    "model",
    "taskbook_version",
    "period_start",
    "question_no",
    "repeat_no",
    "rules_commit",
    "expected",
    "actual",
    "passed",
    "reason",
    "created_at",
)
_DUE_COLS = (
    "lane",
    "model_family",
    "model",
    "taskbook_version",
    "period_start",
    "last_done_start",
    "next_due_at",
)


def export_results(db: Any, state_dir: Path | str) -> Path:
    """把库里的成绩导出成状态目录里的结果文件。内容全部来自库，重复导出结果一样。"""
    with db.readonly() as conn:
        results = [
            {col: row[col] for col in _RESULT_COLS}
            for row in conn.execute(
                f"SELECT {', '.join(_RESULT_COLS)} FROM plan_exam_results ORDER BY id"
            ).fetchall()
        ]
        due = [
            {col: row[col] for col in _DUE_COLS}
            for row in conn.execute(
                f"SELECT {', '.join(_DUE_COLS)}, updated_at FROM plan_exam_due "
                "ORDER BY lane, model_family, model, taskbook_version"
            ).fetchall()
        ]
    papers: list[dict[str, Any]] = []
    for row in results:
        expected = _json_or_empty(row["expected"])
        actual = _json_or_empty(row["actual"])
        papers.append(
            {
                "lane": row["lane"],
                "model_family": row["model_family"],
                "model": row["model"],
                "question_no": row["question_no"],
                "repeat_no": row["repeat_no"],
                "passed": row["passed"],
                "answers": int(expected.get("answers") or 0),
                "false_positives": int(actual.get("false_positives") or 0),
                "false_positive_items": actual.get("false_positive_items") or [],
                "misses": actual.get("misses") or [],
                "batches": actual.get("batches") or [],
            }
        )
    try:
        samples = json.loads((exam_state_dir(state_dir) / "quote_samples.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        samples = []
    payload = {
        "format": 1,
        "results": results,
        "due": due,
        "papers": papers,
        "quote_samples": samples if isinstance(samples, list) else [],
        "pending_recheck": read_pending_recheck(state_dir),
    }
    path = result_file_path(state_dir)
    _write_json_atomic(path, payload)
    return path


def _resolve_result_file(source: Path | str) -> Path:
    path = Path(source).expanduser()
    if path.is_dir():
        nested = result_file_path(path)
        return nested if nested.is_file() else path / RESULT_FILE_NAME
    return path


def import_results(
    db: Any,
    source: Path | str,
    *,
    settings: Any = None,
    now: float | None = None,
) -> dict[str, Any]:
    """把隔离状态目录导出的结果文件搬进库：新增成绩行，设好到期行。重复导入结果相同。

    任务书版本和题号只当字符串存，应得、实得和是否通过照文件里写的收，不和当前代码
    的版本比较。
    """
    path = _resolve_result_file(source)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExamDataError(f"结果文件读不出来：{path}（{exc}）") from exc
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ExamDataError(f"结果文件格式不对：{path}")
    ts = time.time() if now is None else float(now)
    interval_s = interval_seconds(settings)
    added = 0
    with db.immediate() as conn:
        for row in data["results"]:
            if not isinstance(row, dict):
                continue
            cur = conn.execute(
                f"INSERT OR IGNORE INTO plan_exam_results({', '.join(_RESULT_COLS)}) "
                f"VALUES ({', '.join('?' for _ in _RESULT_COLS)})",
                (
                    str(row.get("lane") or ""),
                    str(row.get("model_family") or ""),
                    str(row.get("model") or ""),
                    str(row.get("taskbook_version") or ""),
                    float(row.get("period_start") or 0.0),
                    str(row.get("question_no") or ""),
                    int(row.get("repeat_no") or 1),
                    row.get("rules_commit"),
                    row.get("expected"),
                    row.get("actual"),
                    1 if int(row.get("passed") or 0) == 1 else 0,
                    str(row.get("reason") or ""),
                    float(row.get("created_at") or ts),
                ),
            )
            added += 1 if cur.rowcount == 1 else 0
        due_rows = 0
        for row in data.get("due") or []:
            if not isinstance(row, dict) or str(row.get("lane") or "") == LANE_PROGRAM:
                continue
            key = (
                str(row.get("lane") or ""),
                str(row.get("model_family") or ""),
                str(row.get("model") or ""),
                str(row.get("taskbook_version") or ""),
            )
            done = row.get("last_done_start")
            if done is not None:
                # 考完的：上一个考完的考期设为导入的考期，下次到期是考完时间加一个考期。
                done_at = conn.execute(
                    f"SELECT MAX(created_at) FROM plan_exam_results WHERE {_KEY_WHERE} AND period_start=?",
                    (*key, float(done)),
                ).fetchone()[0]
                nxt = float(done_at if done_at is not None else done) + interval_s
                cur = conn.execute(
                    "INSERT OR IGNORE INTO plan_exam_due(lane, model_family, model, taskbook_version, "
                    "period_start, last_done_start, next_due_at, failed_starts, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                    (*key, nxt, float(done), nxt, ts, ts),
                )
                if cur.rowcount != 1:
                    # 已经有行：只在导入的考期更新时才改，不用旧考期盖掉更新的。
                    cur = conn.execute(
                        f"UPDATE plan_exam_due SET last_done_start=?, "
                        f"period_start=CASE WHEN period_start<=? THEN ? ELSE period_start END, "
                        f"next_due_at=CASE WHEN period_start<=? THEN ? ELSE next_due_at END, updated_at=? "
                        f"WHERE {_KEY_WHERE} AND COALESCE(last_done_start, -1) < ?",
                        (float(done), float(done), nxt, float(done), nxt, ts, *key, float(done)),
                    )
                due_rows += 1 if cur.rowcount == 1 else 0
            else:
                # 没考完的：照原考期建行，之后接着考剩下的。
                period = float(row.get("period_start") or 0.0)
                due_at = row.get("next_due_at")
                cur = conn.execute(
                    "INSERT OR IGNORE INTO plan_exam_due(lane, model_family, model, taskbook_version, "
                    "period_start, last_done_start, next_due_at, failed_starts, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, NULL, ?, 0, ?, ?)",
                    (*key, period, float(due_at) if due_at is not None else period, ts, ts),
                )
                due_rows += 1 if cur.rowcount == 1 else 0
    return {"source": str(path), "results_in_file": len(data["results"]), "results_added": added, "due_changed": due_rows}


# --------------------------------------------------------------------------
# 状态
# --------------------------------------------------------------------------


def _read_result_file_summary(state_dir: Path | str) -> dict[str, Any] | None:
    """读状态目录里已有的成绩文件（读得到就用于展示，不作判断依据）。"""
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
    """`plan-exam status` 的内容：程序题、能用名单、三路排布、已有题库成绩（仅供参考）。"""
    limits = FalsePositiveLimits.from_settings(settings)
    with db.readonly() as conn:
        check = enable_exam_check(conn, settings, state_dir=state_dir)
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
        "program": check["program"],
        "approved_models_file": str(approved_models_path(state_dir)),
        "approved_models": check["approved_models"],
        "usable_families": check["usable_families"],
        "can_arrange_three_lanes": check["distinct"],
        "lane_layout": check["lane_layout"],
        "lane_layout_zh": check["lane_layout_zh"],
        "can_run_part1": check["can_run_part1"],
        "families": check["families"],
        "enable_blockers": check["blockers"],
        "checker_pool": check["checker_pool"],
        "periodic_exam_enabled": bool(getattr(settings, "periodic_exam_enabled", False)),
        "result_file": _read_result_file_summary(state_dir),
        "not_used": check["not_used"],
        "models": models,
        "pending_recheck": read_pending_recheck(state_dir),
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
    """状态的中文几行（命令行第二段输出）。"""
    program = status.get("program") or {}
    lines = [
        "程序题："
        + ("全过" if program.get("ok") else "没全过或没考")
        + f"（考了 {program.get('papers', 0)} 份）",
    ]
    approved = status.get("approved_models") or []
    if not approved:
        lines.append("能用名单（使用者决定）：空着")
    else:
        lines.append("能用名单（使用者决定）：")
        for item in approved:
            label = str(item.get("family") or "")
            if item.get("model"):
                label += f"／{item.get('model')}"
            if item.get("worker"):
                label += f"（{item.get('worker')}）"
            status_zh = str(item.get("status_zh") or ("能用，但不参加正式审核" if item.get("formal_review_excluded") else "能用"))
            source_zh = str(item.get("source_zh") or item.get("source") or "使用者决定")
            quote = str(item.get("quote") or "")
            when = _format_ts(item.get("approved_at"))
            lines.append(f"- {label}：{status_zh}（来源：{source_zh}；原话：「{quote}」；时间：{when}）")
    layout_zh = str(status.get("lane_layout_zh") or "")
    if not layout_zh:
        layout_zh = _planned_lanes(status.get("usable_families") or [])["summary_zh"]
    lines.append("多路正反审核排布：" + layout_zh)
    lines.append("核对池：" + ("、".join(status.get("checker_pool") or []) or "空着（审第 1 部分的异议照样交使用者定，写明没有复核结论）"))
    lines.append("定期再考：" + ("开" if status.get("periodic_exam_enabled") else "关（默认停用）"))
    models = status.get("models") or []
    if models:
        lines.append("已有题库成绩（仅供参考，不影响能不能用）：")
        for model in models:
            lines.append(
                f"- {model.get('lane')}／{model.get('model_family')}／{model.get('model')}："
                + ("考过" if model.get("passed") else "没考过")
                + f"（{model.get('reason')}）"
            )
    else:
        rf = status.get("result_file")
        if isinstance(rf, Mapping) and rf.get("results_count"):
            lines.append(f"已有成绩文件（仅供参考，不影响能不能用）：{rf.get('path')}（{rf.get('results_count')} 条记录）")
    pending = status.get("pending_recheck") or {}
    if pending:
        lines.append("待重新核对的题：" + "、".join(sorted(pending)))
    unconfirmed = status.get("papers_without_two_family_confirmation") or []
    if unconfirmed:
        lines.append("还没有两个不同家族确认的题：" + "、".join(unconfirmed))
    for blocker in status.get("enable_blockers") or []:
        lines.append("启用还缺：" + str(blocker))
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 考哪些模型（`plan-exam run` 用）
# --------------------------------------------------------------------------


def exam_candidates(config: Any, role_name: str = "review") -> list[tuple[str, str, str]]:
    """审核池里要考的（worker、家族、型号）：一个型号取排在最前面的那个 worker，Fable 不考。"""
    from agent_broker.router import canonical_model_family, is_fable_worker

    role = config.roles.get(role_name)
    pool = config.pools.get(role.pool) if role is not None else None
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for tier in getattr(pool, "tiers", ()) or ():
        for worker_id in tier.workers:
            worker = config.workers.get(worker_id)
            if worker is None or not getattr(worker, "enabled", True) or is_fable_worker(worker):
                continue
            if worker.model in seen:
                continue
            seen.add(worker.model)
            out.append((worker_id, canonical_model_family(worker.model), worker.model))
    return out


def resolve_exam_worker(
    config: Any, requested: str, role_name: str = "review"
) -> tuple[str, str, str] | None:
    """`plan-exam run --worker <worker>` 的目标解析：审核池 worker，或显式点名的 Fable worker。

    默认名单（`exam_candidates`）仍然不含 Fable；只有在命令里显式点名时才允许考 Fable。
    """
    from agent_broker.router import canonical_model_family, is_fable_worker, resolve_fable_workers

    raw = str(requested or "").strip()
    if not raw:
        return None
    for cand in exam_candidates(config, role_name=role_name):
        if cand[0] == raw:
            return cand
    role = config.roles.get(role_name)
    pool = config.pools.get(role.pool) if role is not None else None
    pool_workers = {wid for tier in getattr(pool, "tiers", ()) or () for wid in tier.workers}
    worker = config.workers.get(raw)
    if worker is not None and getattr(worker, "enabled", True):
        if raw in pool_workers or is_fable_worker(worker):
            return (raw, canonical_model_family(worker.model), worker.model)
    alias = "fable" if raw.lower() == "claude-fable" else raw
    for wid in resolve_fable_workers(config, alias):
        w = config.workers.get(wid)
        if w is not None and getattr(w, "enabled", True):
            return (wid, canonical_model_family(w.model), w.model)
    if raw.lower() in ("fable", "claude-fable"):
        for wid, w in sorted(config.workers.items()):
            if getattr(w, "enabled", True) and is_fable_worker(w):
                return (wid, canonical_model_family(w.model), w.model)
    return None


def blackout_until_for(config: Any, worker_id: str) -> Callable[[ExamKey, float], float | None]:
    """这个 worker 的账号现在是不是在停派时段；在的话返回窗口结束的时间。"""
    from agent_broker.router import account_in_blackout

    def _until(_key: ExamKey, now: float) -> float | None:
        worker = config.workers.get(worker_id)
        account = config.accounts.get(worker.account) if worker is not None else None
        if account is None or account_in_blackout(account, now) is None:
            return None
        # 一分钟一分钟往后找窗口结束，最多找两天。
        probe = float(now)
        for _ in range(2 * 24 * 60):
            probe += 60.0
            if account_in_blackout(account, probe) is None:
                return probe
        return float(now) + 2 * 86400.0

    return _until
