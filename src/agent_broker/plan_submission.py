"""T9：送审入口检查（开着新审核才查；关着的时候，旧行为一个字节都不变）。

这一层在派模型之前跑，做三件事：

1. 第 1 部分的程序检查：字数上限、结构、带行号的文件位置/代码/命令/正则。直接调 T1 的
   plan_text.evaluate_part1，和 plan-check 用同一个计数器、同一套规则。
2. 送第 2 部分之前，查第 1 部分现在的状态（调 T8 的 query_plan_part_state）。
   状态是「没通过」或者「内容变过」就退回。
3. 第 1 部分上一轮停下等使用者定以后不再收新的送审（同样用 T8 的状态查询，不另查轮次表）。
   什么时候停由收敛趋势定（P33）：第 3 轮起没通过的条数没有比上一轮少，就停下找使用者。
   第 2 部分走两路，程序不拦轮次，由主会话照规则判断（计划 4.9）。

程序查到的问题写进 plan_findings，这样异议和原话放行能指到它；程序问题对应的
规则编号照 T7 读到的表登记。同一处的命中要是已经「已定」或者「已放行」，不再退回
（4.9 的表里「已定或已放行」那几行）；程序退回这条命中按 4.10 的「命中的词 + 所在
那一句」定位。

有异议停在「待核对」「待使用者定」的命中不挡送审（4.9：异议等不等使用者不拦送审），
所以同一处有异议没定的命中也不重复报。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Mapping

from agent_broker import plan_text
from agent_broker import rule_book as rb
from agent_broker.plan_review import (
    PART_STATE_CHANGED,
    PART_STATE_NOT_PASSED,
    PART_STATE_NOT_REVIEWED,
    PLAN_REVIEW_ROLES,
    REVIEW_SCHEME_TRIPLE,
    StepDetailError,
    _PROMPT_REVIEW_DECL_USAGE,
    current_scheme,
    is_pre_enable_in_flight_plan,
    plan_gate_enabled,
    query_plan_part_state,
    resolve_step_detail,
)

# 审核记录的状态（4.3）：程序退回、第 1 部分没通过、停下等使用者说继续、声明/单步头非法。
GATE_STATUS_PRECHECK_REJECTED = "precheck_rejected"
GATE_STATUS_PART1_NOT_PASSED = "part1_not_passed"
GATE_STATUS_NEEDS_USER = "needs_user"
GATE_STATUS_INVALID_DECLARATION = "invalid_declaration"

# 程序查的三种检查（rule_book.PROGRAM_CHECKS 里的名字）。
CHECK_ONE_PAGE = "one_page"
CHECK_NO_CODE_TOKENS = "no_code_tokens"
CHECK_SNAPSHOT_PRESENT = "snapshot_present"

# plan_findings.status 的取值（4.3：未处理／交使用者／已放行／已定）。
FINDING_STATUS_OPEN = "open"
FINDING_STATUS_TO_USER = "to_user"
FINDING_STATUS_WAIVED = "waived"
FINDING_STATUS_SETTLED = "settled"

FINDING_SOURCE_PROGRAM = "program"
FINDING_KIND_VIOLATION = "violation"

# 原话登记的用途（4.10）：continue 是「使用者说继续」。
QUOTE_PURPOSE_CONTINUE = "continue"

# 停下等使用者说继续写进 plan_notices 的种类（和 user_quotes.continue_round 共用同一套口径）。
# 种类沿用 plan_round_cap：旧库里已经写下的通知还要认，不改。
NOTICE_KIND_ROUND_CAP = "plan_round_cap"

# 两条出路：改掉这一处，或者请使用者给原话放行。
WAYS_OUT = (
    "两条出路：一是照着上面这几处改掉（带行号的文件位置、代码、命令、正则改成大白话，字数压回一页以内）；"
    "二是请使用者给原话放行这一处（plan-review waive --finding <问题 ID>）。"
)


def _normalize_sentence(text: str) -> str:
    """一句规范化：压掉空白，末尾不留空格（4.10 说的「规范化后一样」）。"""
    return re.sub(r"\s+", " ", str(text or "")).strip()


@dataclass(frozen=True)
class ProgramHit:
    """程序查到的一处问题。"""

    check: str  # one_page / no_code_tokens / snapshot_present
    detail: str  # 一句话说明（中文）
    line_no: int  # 命中所在行（0 表示不是按行命中的）
    token: str  # 命中的词
    sentence: str  # 所在那一句
    locator: str  # 同一处的定位：命中的词 + 所在那一句（4.10）
    rule_ids: tuple[int, ...] = ()
    rule_quotes: tuple[str, ...] = ()
    must_fix: bool = True
    matched_text: str = ""  # 实际命中的完整原文（代码块含整段原文，用于放行精确比对）

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "detail": self.detail,
            "line_no": self.line_no,
            "token": self.token,
            "sentence": self.sentence,
            "locator": self.locator,
            "rule_ids": list(self.rule_ids),
            "must_fix": self.must_fix,
        }


@dataclass(frozen=True)
class SubmissionGateResult:
    """送审入口检查的结果。"""

    ok: bool  # 能不能收下这一轮
    applied: bool  # 这道检查有没有真的跑（关着、非送审任务就是 False）
    status: str  # '' / precheck_rejected / part1_not_passed / needs_user
    reason: str  # 一句话理由
    conclusion: str  # 写进结论和提示的正文
    hits: tuple[ProgramHit, ...] = ()
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "applied": self.applied,
            "status": self.status,
            "reason": self.reason,
            "conclusion": self.conclusion,
            "hits": [h.to_dict() for h in self.hits],
            "detail": dict(self.detail),
        }


def _not_applied(reason: str) -> SubmissionGateResult:
    return SubmissionGateResult(ok=True, applied=False, status="", reason=reason, conclusion="")


# ---------------------------------------------------------------------------
# 程序查的规则编号（照 T7 读到的表登记）
# ---------------------------------------------------------------------------


def _rules_for_check(book: rb.RuleBook | None, part: int, check: str) -> tuple[rb.Rule, ...]:
    """表里「程序查」这一列写着这个检查名的规则。"""
    if book is None:
        return ()
    out: list[rb.Rule] = []
    for rule in rb.rules_for(book, part, "program", scheme=REVIEW_SCHEME_TRIPLE):
        row = rb.table_row_for(book, rule.id)
        if row.program_check == check:
            out.append(rule)
    return tuple(out)


def _hit_with_rules(hit: ProgramHit, book: rb.RuleBook | None, part: int) -> ProgramHit:
    """给一处命中配上规则编号和规则原句。"""
    rules = _rules_for_check(book, part, hit.check)
    if not rules:
        return hit
    must_fix = True
    for rule in rules:
        row = rb.table_row_for(book, rule.id)
        if not row.must_fix:
            must_fix = False
            break
    return ProgramHit(
        check=hit.check,
        detail=hit.detail,
        line_no=hit.line_no,
        token=hit.token,
        sentence=hit.sentence,
        locator=hit.locator,
        rule_ids=tuple(r.id for r in rules),
        rule_quotes=tuple(r.body for r in rules),
        must_fix=must_fix,
        matched_text=hit.matched_text,
    )


# ---------------------------------------------------------------------------
# 第 1 部分的程序检查
# ---------------------------------------------------------------------------


def program_hits(path: Path, *, limit: int, book: rb.RuleBook | None = None) -> list[ProgramHit]:
    """第 1 部分程序查到的问题（结构、字数上限、带行号的文件位置/代码/命令/正则）。

    走 T1 的 evaluate_part1，和 plan-check 用同一套规则、同一个计数器。
    """
    text = Path(path).read_text(encoding="utf-8")
    report = plan_text.evaluate_part1(text, limit=limit)
    lines = text.split("\n")
    hits: list[ProgramHit] = []

    for problem in report.problems:
        locator = f"结构不对｜{problem}"
        hits.append(
            _hit_with_rules(
                ProgramHit(
                    check=CHECK_SNAPSHOT_PRESENT,
                    detail=plan_text.PROBLEM_MESSAGES_ZH.get(problem, problem),
                    line_no=0,
                    token=problem,
                    sentence="",
                    locator=locator,
                    matched_text=locator,
                ),
                book,
                1,
            )
        )

    if report.over_limit:
        locator = "字数超限｜原则快照之前"
        hits.append(
            _hit_with_rules(
                ProgramHit(
                    check=CHECK_ONE_PAGE,
                    detail=f"原则快照之前 {report.count} 字，超过上限 {report.limit}。",
                    line_no=0,
                    token=f"{report.count} 字",
                    sentence="原则快照之前的正文",
                    locator=locator,
                    matched_text=locator,
                ),
                book,
                1,
            )
        )

    for hit in report.hits:
        raw = lines[hit.line_no - 1] if 0 < hit.line_no <= len(lines) else ""
        sentence = _normalize_sentence(raw)
        raw_match = hit.raw_text if hit.raw_text else raw
        matched_text = raw_match if hit.kind == "code_block" else f"{hit.token}｜{raw_match}"
        hits.append(
            _hit_with_rules(
                ProgramHit(
                    check=CHECK_NO_CODE_TOKENS,
                    detail=f"第 {hit.line_no} 行出现{plan_text.KIND_LABELS_ZH[hit.kind]}「{hit.token}」。",
                    line_no=hit.line_no,
                    token=hit.token,
                    sentence=sentence,
                    locator=f"{hit.token}｜{sentence}",
                    matched_text=matched_text,
                ),
                book,
                1,
            )
        )
    return hits


# ---------------------------------------------------------------------------
# 同一处以前的状态（已定／已放行／还在等使用者定的异议）
# ---------------------------------------------------------------------------


def _decided_char_count(detail_json: Any) -> int | None:
    """字数超限那一条定了或者放行时记下的字数（T13 写在 detail_json 里）；没记就是 None。"""
    try:
        data = json.loads(detail_json or "{}")
    except (TypeError, ValueError):
        return None
    value = data.get("decided_char_count") if isinstance(data, dict) else None
    return int(value) if isinstance(value, int) else None


def _hit_char_count(hit: "ProgramHit") -> int | None:
    """字数超限那一条命中时的字数；别的命中没有字数。"""
    if hit.check != CHECK_ONE_PAGE:
        return None
    match = re.match(r"^(\d+) 字$", hit.token)
    return int(match.group(1)) if match else None


def program_spot_sha256(text: Any) -> str:
    """程序检查命中完整原文的 SHA-256 指纹；空串返回空串。"""
    raw = str(text or "")
    if not raw:
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _stored_spot_sha256(detail_json: Any) -> str:
    """从 detail_json 读命中完整原文指纹；旧记录里没有完整原文的返回空串（按不一致处理）。"""
    try:
        data = json.loads(detail_json or "{}")
    except (TypeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    digest = data.get("matched_text_sha256")
    if isinstance(digest, str) and digest:
        return digest
    raw = data.get("matched_text")
    if isinstance(raw, str) and raw:
        return program_spot_sha256(raw)
    return ""


def exact_program_spot(
    a: Any,
    b: Any,
    *,
    a_sha256: Any = None,
    b_sha256: Any = None,
) -> bool:
    """程序检查命中是不是同一处：非空、非审方引文定位、且定位串与完整原文一字不差（包含关系不算）。

    给了 a_sha256 或 b_sha256 时，两边都必须有非空指纹且完全一致（旧记录缺完整原文指纹按不一致处理）。
    """
    sa, sb = str(a or ""), str(b or "")
    if not sa or not sb:
        return False
    if plan_text.parse_place(sa) is not None or plan_text.parse_place(sb) is not None:
        return False
    if sa != sb:
        return False
    if a_sha256 is not None or b_sha256 is not None:
        ha, hb = str(a_sha256 or ""), str(b_sha256 or "")
        if not ha or not hb or ha != hb:
            return False
    return True


def _program_check_of(locator: Any, detail_json: Any) -> str:
    """一条程序退回记录属于哪一种程序检查：优先读 detail_json['check']，旧记录按定位串前缀识别。"""
    try:
        data = json.loads(detail_json or "{}")
    except (TypeError, ValueError):
        data = {}
    if isinstance(data, dict) and data.get("check"):
        return str(data["check"])
    loc = str(locator or "")
    if loc.startswith("结构不对｜"):
        return CHECK_SNAPSHOT_PRESENT
    if loc.startswith("字数超限｜"):
        return CHECK_ONE_PAGE
    return CHECK_NO_CODE_TOKENS


def prior_spot_status(
    conn: sqlite3.Connection,
    plan_repo_root: str,
    plan_rel_path: str,
    locator: str,
    *,
    check: str | None = None,
    matched_text: str | None = None,
    exclude_review_id: int | None = None,
    rule_hashes: Any = None,
    char_count: int | None = None,
    must_fix: bool | None = None,
) -> tuple[bool, str]:
    """同一条程序退回命中以前是不是已经「已定」或者「已放行」，或者还有异议没定。

    返回 (不再退回, 说明)。

    只比程序检查记下的同类违反记录（source='program'、kind='violation'），给 must_fix 时要求
    同为必须改或同为不必改；只有同一种程序检查（check 一致）、定位串与实际命中的完整原文
    一字不差（exact_program_spot + detail_json 里的完整原文指纹，包含关系不算；旧记录缺完整
    原文按不一致处理）才算同一处。已定、已放行的结论还算不算数（规则正文改了、还没重新确认的
    不算）用 plan_text.decision_binding_holds。rule_hashes 是现在规则库里每一号规则正文的指纹
    （或者一个用到时才去读的函数）；不给就不比。
    """
    sql = (
        "SELECT f.status AS fstatus, f.source AS source, f.kind AS kind, f.must_fix AS must_fix, "
        "f.locator AS locator, f.rule_id AS rule_id, "
        "f.binding AS binding, f.rule_body_hash AS rule_body_hash, "
        "f.needs_reconfirm AS needs_reconfirm, f.detail_json AS detail_json, o.id AS oid "
        "FROM plan_findings f JOIN plan_reviews r ON r.id = f.review_id "
        "LEFT JOIN plan_objections o ON o.finding_id = f.id "
        "WHERE r.plan_repo_root=? AND r.plan_rel_path=?"
    )
    params: list[Any] = [plan_repo_root, plan_rel_path]
    if exclude_review_id is not None:
        sql += " AND f.review_id <> ?"
        params.append(int(exclude_review_id))
    target_sha = program_spot_sha256(locator if matched_text is None else matched_text)
    hashes: Any = None
    hashes_loaded = False
    for row in conn.execute(sql, tuple(params)).fetchall():
        if str(row["source"] or "") != FINDING_SOURCE_PROGRAM:
            continue
        if str(row["kind"] or "") != FINDING_KIND_VIOLATION:
            continue
        if must_fix is not None and bool(int(row["must_fix"] or 0)) != bool(must_fix):
            continue
        if check is not None and _program_check_of(row["locator"], row["detail_json"]) != str(check):
            continue
        if not exact_program_spot(
            row["locator"],
            locator,
            a_sha256=_stored_spot_sha256(row["detail_json"]),
            b_sha256=target_sha,
        ):
            continue
        status = str(row["fstatus"] or "")
        if status in (FINDING_STATUS_WAIVED, FINDING_STATUS_SETTLED):
            if rule_hashes is not None and not hashes_loaded:
                hashes = rule_hashes() if callable(rule_hashes) else rule_hashes
                hashes_loaded = True
            holds = plan_text.decision_binding_holds(
                binding=row["binding"],
                rule_id=row["rule_id"],
                bound_hash=row["rule_body_hash"],
                needs_reconfirm=row["needs_reconfirm"],
                rule_hashes=hashes,
            )
            if not holds:
                # 4.9 的表：规则正文改了、结论还没重新确认的，不算已定，照样退回。
                continue
            decided_count = _decided_char_count(row["detail_json"])
            if char_count is not None and decided_count is not None and int(char_count) > decided_count:
                # 4.10：字数超过一页的，字数超过了定的时候的数，原来的已定、已放行不再适用。
                continue
            return True, "已定" if status == FINDING_STATUS_SETTLED else "已放行"
        if status == FINDING_STATUS_TO_USER and row["oid"] is not None:
            return True, "还有异议没定"
    return False, ""


def notice_tag_plan(root: str, rel: str, part: int) -> str:
    """写进 plan_notices 正文的计划与部分标签，continue 和送审入口检查都靠它认出同一份计划的询问。"""
    return f"计划 {root}/{rel} 第 {int(part)} 部分｜"


def latest_round_cap_notice(
    conn: sqlite3.Connection,
    plan_repo_root: str,
    plan_rel_path: str,
    plan_part: int,
) -> dict[str, Any] | None:
    """找这份计划这一部分最近一条停下等使用者说继续的询问通知。"""
    tag = notice_tag_plan(plan_repo_root, plan_rel_path, plan_part)
    rows = conn.execute(
        "SELECT * FROM plan_notices WHERE kind=? ORDER BY id DESC",
        (NOTICE_KIND_ROUND_CAP,),
    ).fetchall()
    for row in rows:
        if tag in str(row["body"] or ""):
            return dict(row)
    return None


def round_cap_threshold(
    conn: sqlite3.Connection,
    plan_repo_root: str,
    plan_rel_path: str,
    plan_part: int,
    *,
    fallback_record: Mapping[str, Any] | None = None,
) -> float:
    """停下以后判断使用者原话是否晚于本次询问的门槛时间（4.10）。

    优先用这份计划这一部分最近一条 plan_round_cap 通知的产生时间；
    只有在旧数据或单元测试没有写通知行时，才退回取停下那一轮审核记录的时间
    （优先取计入轮次的那一轮，不被退回的重复送审往后推）。
    """
    ask = latest_round_cap_notice(conn, plan_repo_root, plan_rel_path, plan_part)
    if ask is not None and ask.get("created_at") is not None:
        return float(ask["created_at"])
    cap_row = conn.execute(
        "SELECT completed_at, created_at FROM plan_reviews "
        "WHERE plan_repo_root=? AND plan_rel_path=? AND plan_part=? "
        "AND scheme=? AND status=? AND counts_round=1 ORDER BY id DESC LIMIT 1",
        (plan_repo_root, plan_rel_path, int(plan_part), REVIEW_SCHEME_TRIPLE, GATE_STATUS_NEEDS_USER),
    ).fetchone()
    if cap_row is not None:
        stamp = cap_row["completed_at"] if cap_row["completed_at"] is not None else cap_row["created_at"]
        if stamp is not None:
            return float(stamp)
    if fallback_record is not None:
        stamp = fallback_record.get("completed_at")
        if stamp is None:
            stamp = fallback_record.get("created_at")
        if stamp is not None:
            return float(stamp)
    return 0.0


def _continue_registered(
    conn: sqlite3.Connection,
    plan_repo_root: str,
    plan_rel_path: str,
    plan_part: int,
    since: float,
) -> bool:
    """停下以后，使用者有没有登记过「继续」（4.10 的 continue）。"""
    rows = conn.execute(
        "SELECT quoted_at, created_at, plan_part FROM user_quotes "
        "WHERE purpose=? AND plan_repo_root=? AND plan_rel_path=?",
        (QUOTE_PURPOSE_CONTINUE, plan_repo_root, plan_rel_path),
    ).fetchall()
    for row in rows:
        part = row["plan_part"]
        if part is not None and int(part) != int(plan_part):
            continue
        stamp = row["quoted_at"]
        if stamp is None:
            stamp = row["created_at"]
        if stamp is not None and float(stamp) > float(since):
            return True
    return False


# ---------------------------------------------------------------------------
# 写库
# ---------------------------------------------------------------------------


def _record_rejection(
    db: Any,
    pr: dict[str, Any],
    *,
    status: str,
    reason: str,
    hits: tuple[ProgramHit, ...],
    now: float,
) -> None:
    """把这一轮记成程序退回，并且把程序查到的问题写进 plan_findings。"""
    review_id = int(pr["id"])
    with db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET status=?, converged=0, reason=?, completed_at=? "
            "WHERE id=? AND status='pending'",
            (status, reason, now, review_id),
        )
        for hit in hits:
            detail: dict[str, Any] = {"check": hit.check}
            spot_sha = program_spot_sha256(hit.matched_text or hit.locator)
            if spot_sha:
                detail["matched_text_sha256"] = spot_sha
            conn.execute(
                "INSERT INTO plan_findings("
                "review_id, source, kind, rule_id, rule_quote, plan_quote, checked_places, "
                "missing_content, reason, must_fix, locator, status, detail_json, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    review_id,
                    FINDING_SOURCE_PROGRAM,
                    FINDING_KIND_VIOLATION,
                    hit.rule_ids[0] if hit.rule_ids else None,
                    hit.rule_quotes[0] if hit.rule_quotes else None,
                    hit.sentence or None,
                    hit.sentence or None,
                    None,
                    hit.detail,
                    1 if hit.must_fix else 0,
                    hit.locator,
                    FINDING_STATUS_OPEN,
                    json.dumps(detail, ensure_ascii=False),
                    now,
                ),
            )


# ---------------------------------------------------------------------------
# 结论
# ---------------------------------------------------------------------------


def _not_pending_conclusion(status: str, reason: str, submitted_path: str) -> str:
    """这一轮的审核记录不是「等着审」：退回说明写原来的原因和怎么改。"""
    head = f"退回：{reason}。这一轮没有派任何模型，也不占轮次。"
    if status == "invalid_declaration":
        if plan_text.STEP_DETAIL_HEADER_USAGE_ZH in reason:
            fix = "改好以后重新送审。"
        else:
            usage = "" if _PROMPT_REVIEW_DECL_USAGE in reason else _PROMPT_REVIEW_DECL_USAGE
            fix = (
                f"{usage}审第 1 部分写 `审核部分：1`，这两行里不要加括号注释。改好以后重新送审。"
            )
    elif status == "plan_file_missing":
        fix = f"请确认计划文件存在、读得出来，再重新送审：{submitted_path}"
    else:
        fix = f"这一轮的审核记录已经是「{status}」，不能再审一遍；要再审请重新送审。"
    return _reject_conclusion(head, (), fix)


def _reject_conclusion(head: str, hits: tuple[ProgramHit, ...], ways_out: str) -> str:
    parts = [head]
    if hits:
        parts.extend(f"- {h.detail}" for h in hits)
    parts.append(ways_out)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def _part1_reason(state: Any) -> str:
    """第 1 部分没过时的一句话理由（按 T8 的状态查询写，不写「等使用者定异议」）。"""
    if state.state == PART_STATE_NOT_REVIEWED:
        return "第 1 部分还没有审过"
    if state.state == PART_STATE_CHANGED:
        return "第 1 部分在审核之后改过"
    if state.state == PART_STATE_NOT_PASSED:
        return "第 1 部分没通过"
    return "第 1 部分没通过"


def gate_submission(
    db: Any,
    *,
    task: dict[str, Any],
    turn: dict[str, Any],
    pr: dict[str, Any] | None,
    settings: Any,
    rules_repo: Path | None = None,
    now: float | None = None,
    record: bool = True,
) -> SubmissionGateResult:
    """送审入口检查：这一轮能不能收下。

    task/turn/pr 分别是任务行、轮次行和这一轮的 plan_reviews 行。
    pr 是 None、角色不是送审角色、父任务有值，都不检查。审第 1 部分时，审核记录不是
    pending（固定行写错、文件读不出来，或者留着别的状态）而轮次还在排队的，在这里退回，
    库里保留原来的状态和原因。已经跑完的一轮不在这里退回：走多路正反审核的由 run_triple_turn
    开头「只认领 pending」的防线挡下，返回失败，不派模型。
    record=False 时只算不写（create_task 的回执用）。
    """
    ts = time.time() if now is None else now

    if task.get("parent_task_id") or str(task.get("role") or "") not in PLAN_REVIEW_ROLES:
        return _not_applied("不是送审任务，不检查")
    if not pr:
        return _not_applied("这一轮没有计划信息，不检查")

    repo_root = str(pr.get("plan_repo_root") or "")
    rel_path = str(pr.get("plan_rel_path") or "")
    part = int(pr.get("plan_part") or 1)
    submitted_path = Path(str(pr.get("submitted_path") or ""))

    with db.readonly() as conn:
        switched_on = plan_gate_enabled(conn) and current_scheme(conn) == REVIEW_SCHEME_TRIPLE
    if not switched_on:
        return _not_applied("新审核没打开，不检查")

    pr_status = str(pr.get("status") or "")
    if pr_status != "pending":
        if part != 1 and pr_status != GATE_STATUS_INVALID_DECLARATION:
            return _not_applied(f"这一轮的审核记录状态是 {pr_status}，不检查")
        if str(turn.get("status") or "queued") not in ("queued", "starting"):
            # 已经跑完的一轮又被敲了一次：没有东西可退回，后面认领不到这一轮，照旧报错。
            return _not_applied("这一轮已经跑过了，不检查")
        # 不写库：原来的状态和原因都留着，也不占轮次。
        pr_reason = str(pr.get("reason") or f"审核记录状态是 {pr_status}")
        return SubmissionGateResult(
            ok=False,
            applied=True,
            status=pr_status,
            reason=pr_reason,
            conclusion=_not_pending_conclusion(pr_status, pr_reason, str(submitted_path)),
            detail={"part": part},
        )

    book: rb.RuleBook | None = None

    def _load_book() -> rb.RuleBook | None:
        nonlocal book
        if book is None and rules_repo is not None:
            try:
                book = rb.load_rule_book(Path(rules_repo))
            except (FileNotFoundError, RuntimeError, OSError):
                book = None
        return book

    def _book_doubt() -> str:
        """规则库靠不住时，原来的放行为什么没法确认；读得全就是空串。"""
        loaded = _load_book()
        if loaded is None:
            return "规则库读不到，原来的放行没法确认"
        missing = rb.incomplete_reason(loaded)
        return f"{missing}，原来的放行没法确认" if missing else ""

    # --- 送第 2 部分之前，先看第 1 部分现在的状态（单步文件改查主计划第 1 部分与步骤存在） ---
    if part == 2:
        try:
            step_detail = resolve_step_detail(submitted_path, plan_repo_root=repo_root, plan_part=2)
        except StepDetailError as exc:
            reason = str(exc)
            conclusion = _reject_conclusion(
                f"退回：{reason} 这一轮没有派任何模型。",
                (),
                "请按上面的正确写法修好单步细节文件头或主计划逻辑步骤，再重新送审。",
            )
            if record:
                _record_rejection(
                    db, pr, status=GATE_STATUS_INVALID_DECLARATION, reason=reason, hits=(), now=ts
                )
            return SubmissionGateResult(
                ok=False,
                applied=True,
                status=GATE_STATUS_INVALID_DECLARATION,
                reason=reason,
                conclusion=conclusion,
                detail={"part": part},
            )

        if step_detail is not None:
            part1_repo_root = step_detail.main_plan_repo_root
            part1_rel_path = step_detail.main_plan_rel_path
            part1_path = Path(step_detail.main_plan_path)
            step_detail_dict: dict[str, Any] | None = {
                "main_plan_rel_path": step_detail.main_plan_rel_path,
                "step_id": step_detail.step_id,
            }
        else:
            part1_repo_root = repo_root
            part1_rel_path = rel_path
            part1_path = submitted_path
            step_detail_dict = None

        with db.readonly() as conn:
            state1 = query_plan_part_state(conn, part1_repo_root, part1_rel_path, 1, plan_path=part1_path)
            pre_enable = (
                not state1.passed and is_pre_enable_in_flight_plan(conn, part1_repo_root, part1_rel_path)
            )
        if not state1.passed and not pre_enable:
            base_reason = _part1_reason(state1)
            if step_detail is not None:
                reason = f"主计划 {step_detail.main_plan_rel_path} 的{base_reason}"
                head = f"退回：{reason}，不能送单步第 2 部分（逻辑步骤 {step_detail.step_id}）。这一轮没有派任何模型。"
            else:
                reason = base_reason
                head = f"退回：{reason}，不能送第 2 部分。这一轮没有派任何模型。"
            if state1.state == PART_STATE_CHANGED:
                ways = (
                    "两条出路：一是照着第 1 部分上一轮的意见改，改完重新送审第 1 部分"
                    "（若第 1 部分曾通过审核、且使用者明确表示是小改动免重审，可先运行 "
                    f"`agent-broker plan-review small-edit --plan {part1_path} --quote \"<使用者原话>\"` "
                    "登记后再送第 2 部分）；二是这一轮先不送第 2 部分。"
                )
            else:
                ways = (
                    "两条出路：一是照着第 1 部分上一轮的意见改，改完重新送审第 1 部分；"
                    "二是这一轮先不送第 2 部分。"
                )
            conclusion = _reject_conclusion(head, (), ways)
            if record:
                _record_rejection(
                    db, pr, status=GATE_STATUS_PART1_NOT_PASSED, reason=reason, hits=(), now=ts
                )
            detail_out: dict[str, Any] = {"part": part, "part1_state": state1.to_dict()}
            if step_detail_dict is not None:
                detail_out["step_detail"] = step_detail_dict
            return SubmissionGateResult(
                ok=False,
                applied=True,
                status=GATE_STATUS_PART1_NOT_PASSED,
                reason=reason,
                conclusion=conclusion,
                detail=detail_out,
            )
        if pre_enable:
            detail_out = {"part": part, "part1_state": state1.to_dict(), "pre_enable_in_flight": True}
            if step_detail_dict is not None:
                detail_out["step_detail"] = step_detail_dict
            return SubmissionGateResult(
                ok=True,
                applied=True,
                status="",
                reason="启用前已在途的旧计划，照旧放行送第 2 部分",
                conclusion="",
                detail=detail_out,
            )
        detail_out = {"part": part, "part1_state": state1.to_dict()}
        if step_detail_dict is not None:
            detail_out["step_detail"] = step_detail_dict
        return SubmissionGateResult(
            ok=True,
            applied=True,
            status="",
            reason="第 1 部分通过了，可以送第 2 部分",
            conclusion="",
            detail=detail_out,
        )

    # --- 单步细节文件不许送审第 1 部分 ---
    try:
        resolve_step_detail(submitted_path, plan_repo_root=repo_root, plan_part=part)
    except StepDetailError as exc:
        reason = str(exc)
        conclusion = _reject_conclusion(
            f"退回：{reason} 这一轮没有派任何模型。",
            (),
            "请按上面的正确写法送审，不要把单步细节文件当成第 1 部分送审。",
        )
        if record:
            _record_rejection(
                db, pr, status=GATE_STATUS_INVALID_DECLARATION, reason=reason, hits=(), now=ts
            )
        return SubmissionGateResult(
            ok=False,
            applied=True,
            status=GATE_STATUS_INVALID_DECLARATION,
            reason=reason,
            conclusion=conclusion,
            detail={"part": part},
        )

    # --- 第 1 部分停下等使用者定以后不收新的送审（只看 T8 的状态查询） ---
    with db.readonly() as conn:
        state = query_plan_part_state(conn, repo_root, rel_path, part, plan_path=submitted_path)
        state_row = state.record
        stopped = state_row is not None and str(state_row.get("status") or "") == GATE_STATUS_NEEDS_USER
        continued = False
        if stopped:
            threshold = round_cap_threshold(
                conn, repo_root, rel_path, part, fallback_record=state_row
            )
            continued = _continue_registered(conn, repo_root, rel_path, part, threshold)
    if stopped and not continued:
        reason = f"上一轮停下等使用者定（收敛趋势没了），要使用者说继续（第 {part} 部分）"
        conclusion = _reject_conclusion(
            f"退回：{reason}。这一轮没有派任何模型。",
            (),
            f"两条出路：一是请使用者说一声继续，再附上原话登记（plan-review continue --plan <计划路径> --part "
            f"{part} --quote \"<使用者原话>\"）；二是这一轮先停下，等使用者定。",
        )
        if record:
            _record_rejection(
                db, pr, status=GATE_STATUS_NEEDS_USER, reason=reason, hits=(), now=ts
            )
        return SubmissionGateResult(
            ok=False,
            applied=True,
            status=GATE_STATUS_NEEDS_USER,
            reason=reason,
            conclusion=conclusion,
            detail={"part": part, "continue_registered": False},
        )

    # --- 第 1 部分：程序检查 ---
    limit = int(getattr(settings, "part1_char_limit", plan_text.PART1_CHAR_LIMIT))
    try:
        hits = program_hits(submitted_path, limit=limit, book=None)
    except (OSError, UnicodeDecodeError) as exc:
        why = "计划文件不是有效的 UTF-8 编码" if isinstance(exc, UnicodeDecodeError) else "计划文件读不出来"
        reason = f"{why}，没法做程序检查（{exc}）"
        if record:
            _record_rejection(db, pr, status=GATE_STATUS_PRECHECK_REJECTED, reason=reason, hits=(), now=ts)
        return SubmissionGateResult(
            ok=False,
            applied=True,
            status=GATE_STATUS_PRECHECK_REJECTED,
            reason=reason,
            conclusion=_reject_conclusion(
                f"退回：{reason}。这一轮没有派任何模型。", (), f"请把文件修好再重新送审：{submitted_path}"
            ),
            detail={"part": part, "count_limit": limit},
        )

    if not hits:
        return SubmissionGateResult(
            ok=True,
            applied=True,
            status="",
            reason="第 1 部分程序检查通过",
            conclusion="",
            detail={"part": part, "count_limit": limit},
        )

    # 同一处以前已经「已定」「已放行」，或者还有异议没定的，不再退回（4.9、4.10）。
    kept: list[ProgramHit] = []
    skipped: list[tuple[ProgramHit, str]] = []
    doubt = ""  # 有放行过、定过的命中，只因为规则库靠不住才退回时，写进退回理由

    def _rule_hashes() -> dict[str, str]:
        # 只有碰到已定、已放行的同一处才去读规则库；读不到、只读到一部分都给空表：
        # 绑了规则编号的一律没法确认，照最保守的算（和判定那边一致）。
        loaded = _load_book()
        if loaded is None or loaded.problems:
            return {}
        return {str(rule_id): rule.body_hash for rule_id, rule in loaded.rules.items()}

    with db.readonly() as conn:

        def _prior(hit: ProgramHit, rule_hashes: Any) -> tuple[bool, str]:
            return prior_spot_status(
                conn,
                repo_root,
                rel_path,
                hit.locator,
                check=hit.check,
                matched_text=hit.matched_text,
                exclude_review_id=int(pr.get("id") or 0) or None,
                rule_hashes=rule_hashes,
                char_count=_hit_char_count(hit),
                must_fix=hit.must_fix,
            )

        for hit in hits:
            done, why = _prior(hit, _rule_hashes)
            if done:
                skipped.append((hit, why))
                continue
            kept.append(hit)
            # 不比规则正文就算数、比了才不算：没有这个差别的，退回和规则库没关系。
            if not doubt and _prior(hit, None)[0]:
                doubt = _book_doubt()

    if not kept:
        return SubmissionGateResult(
            ok=True,
            applied=True,
            status="",
            reason="命中的地方都已经定了或者放行了，不再退回",
            conclusion="",
            detail={"part": part, "skipped": [{"locator": h.locator, "why": why} for h, why in skipped]},
        )

    kept_with_rules = [_hit_with_rules(hit, _load_book(), 1) for hit in kept]
    reason = "第 1 部分程序检查没过：" + "；".join(h.detail for h in kept_with_rules)
    if doubt:
        reason += f"；{doubt}"
    conclusion = _reject_conclusion(
        "退回：第 1 部分程序检查没过，这一轮没有派任何模型。" + (f"{doubt}。" if doubt else ""),
        tuple(kept_with_rules),
        WAYS_OUT,
    )
    if record:
        _record_rejection(
            db,
            pr,
            status=GATE_STATUS_PRECHECK_REJECTED,
            reason=reason,
            hits=tuple(kept_with_rules),
            now=ts,
        )
    return SubmissionGateResult(
        ok=False,
        applied=True,
        status=GATE_STATUS_PRECHECK_REJECTED,
        reason=reason,
        conclusion=conclusion,
        hits=tuple(kept_with_rules),
        detail={
            "part": part,
            "count_limit": limit,
            "skipped": [{"locator": h.locator, "why": why} for h, why in skipped],
        },
    )


# ---------------------------------------------------------------------------
# 退回以后怎么结束这一轮
# ---------------------------------------------------------------------------


def finish_rejected_turn(
    db: Any,
    *,
    task: dict[str, Any],
    turn: dict[str, Any],
    pr: dict[str, Any] | None,
    result: SubmissionGateResult,
    now: float | None = None,
) -> dict[str, Any]:
    """退回的这一轮正常结束：不派模型，把结论写进这一轮的小结。"""
    ts = time.time() if now is None else now
    task_id = str(task["task_id"])
    turn_id = int(turn["turn_id"])
    summary: dict[str, Any] = {
        "plan_review": {
            "status": result.status,
            "converged": False,
            "reason": result.reason,
            "review_mode": "precheck",
        },
        "plan_review_notice": result.conclusion,
        "precheck": result.to_dict(),
    }
    if pr is not None:
        summary["plan_review"].update(
            {
                "plan_repo_root": pr.get("plan_repo_root"),
                "plan_rel_path": pr.get("plan_rel_path"),
                "plan_part": int(pr.get("plan_part") or 1),
                "submitted_path": pr.get("submitted_path"),
            }
        )
    with db.immediate() as conn:
        conn.execute(
            "UPDATE turns SET status='completed', summary_json=?, ended_at=? "
            "WHERE task_id=? AND turn_id=? AND status IN ('queued','starting')",
            (json.dumps(summary, ensure_ascii=False), ts, task_id, turn_id),
        )
    return {
        "task_id": task_id,
        "turn_id": turn_id,
        "status": "completed",
        "summary": summary,
    }
