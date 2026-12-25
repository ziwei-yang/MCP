"""使用者原话：记录使用者当面同意的原话与出处，用于放行、加轮次和定异议（计划 4.10，T32b 简化版）。

三个命令共用这里的最小检查：
- waive（放行某条违反）：校验非空原话、非 AI 转述与规则库完整，写入 user_quotes、标同一处已放行并重算最新一轮。
- continue（到轮次上限后加一轮）：校验停在轮次上限、非空原话且非 AI 转述，写入 user_quotes 后立即登记。
- decide（登记使用者对异议的决定）：校验非空原话、非 AI 转述与规则库完整，写入 user_quotes 与决定并重算最新一轮。

两条底线：
1. 使用者当面同意过的，附上使用者本人原话与可选出处即可，任何渠道都认；
   纯空话或明显 AI 第三人称转述短句（如「使用者已同意」）不算原话，直接拒收。
2. 凭证样式的内容不进库、不进通知：存原话和出处前先过 clean_text
   （即 plan_lanes.redact_credentials，全仓只有那一处管凭证样式）。

新审核开关关着的时候，三个命令都不适用，库里不写任何记录；写库只用 db.immediate() 事务，不新增锁。
"""

from __future__ import annotations

import re
import sqlite3
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from agent_broker import plan_lanes as pl
from agent_broker import plan_objection as po
from agent_broker import plan_review as pr
from agent_broker import plan_text as pt
from agent_broker import plan_triple
from agent_broker.db import query_latest_plan_review_for_plan
from agent_broker.plan_submission import (
    FINDING_STATUS_OPEN,
    FINDING_STATUS_TO_USER,
    FINDING_STATUS_WAIVED,
    NOTICE_KIND_ROUND_CAP,
    notice_tag_plan,
)

# 缺省出处（--source 可选）。
DEFAULT_SOURCE = "user_reply"

# user_quotes.purpose 的取值（4.3）。
PURPOSE_WAIVE = "waive"
PURPOSE_CONTINUE = "continue"
PURPOSE_DECIDE = "decide"

# 绑定方式（4.10）：默认绑规则正文指纹；使用者写明「认的是规则的意思」的记 meaning。
# 取值和 plan_findings.binding 是同一套常量。
BINDING_TEXT = pl.BINDING_TEXT
BINDING_MEANING = pl.BINDING_MEANING

# user_quotes.check_result 的取值。
CHECK_PROGRAM_ONLY = "程序查过"

# 命令的结果。
OUTCOME_RELEASED = "released"  # waive：放行了
OUTCOME_REGISTERED = "registered"  # continue：登记了
OUTCOME_DECIDED = "decided"  # decide：定了
OUTCOME_REFUSED = "refused"  # 拒收或不适用

# 使用者决定的取值，和「规则没管到」时这次按哪边算：库里存的就是 T12 判定读的那一套常量。
DECISION_REVIEWER = pl.USER_DECISION_REVIEWER
DECISION_AUTHOR = pl.USER_DECISION_AUTHOR
DECISION_RULE_GAP = pl.USER_DECISION_RULE_GAP
COUNTED_SIDE_AUTHOR = pl.COUNTED_SIDE_AUTHOR
COUNTED_SIDE_REVIEWER = pl.COUNTED_SIDE_REVIEWER

SIDE_AUTHOR = "author"
SIDE_REVIEWER = "reviewer"

AI_PARAPHRASE_REASON = "请附使用者本人的原话，不要写 AI 转述句"

_RUNNING_TURN_STATUSES = ("running", "starting", "cancelling")

# 明显 AI 第三人称转述短句（仅做整句匹配，不做前缀匹配，避免误拒以「用户确认……」开头的真实原话）。
_AI_PARAPHRASE_PHRASES = frozenset(
    (
        "使用者已同意",
        "使用者同意了",
        "使用者说可以",
        "使用者說可以",
        "使用者表示同意",
        "使用者批准",
        "使用者批准了",
        "使用者确认",
        "使用者確認",
        "经使用者同意",
        "經使用者同意",
        "已获使用者同意",
        "已獲使用者同意",
        "用户已同意",
        "用户同意了",
        "用户说可以",
        "用戶已同意",
        "用戶同意了",
        "用戶說可以",
        "用户表示同意",
        "用戶表示同意",
        "用户批准",
        "用戶批准",
        "用户批准了",
        "用戶批准了",
        "用户确认",
        "用戶確認",
        "经用户同意",
        "經用戶同意",
        "已获用户同意",
        "已獲用戶同意",
        "user agreed",
        "user approved",
        "user confirmed",
    )
)
_AI_PARAPHRASE_COMPACT = frozenset(re.sub(r"\s+", "", item) for item in _AI_PARAPHRASE_PHRASES)
_QUOTE_STRIP_CHARS = " \t\r\n\"'“”‘’「」『』《》〈〉()（）[]【】.。!！?？,，;；:：、~～…·—"


def clean_text(text: str) -> str:
    """滤掉凭证样式的内容（4.10）。存库和进通知之前都先过这一道。

    样式只在 plan_lanes.redact_credentials 一处管，这里不另加。
    """
    return pl.redact_credentials(str(text or ""))


def _normalize_source(source: str | None) -> str:
    cleaned = clean_text(str(source or "")).strip()
    return cleaned or DEFAULT_SOURCE


def is_ai_paraphrase(quote: str) -> bool:
    """判断传入文字是不是空话或明显 AI 第三人称转述短句（仅整句匹配，不做前缀匹配）。"""
    normalized = unicodedata.normalize("NFKC", str(quote or ""))
    normalized = re.sub(r"\s+", " ", normalized).strip()
    core = normalized.strip(_QUOTE_STRIP_CHARS).strip()
    if not core:
        return True
    lowered = re.sub(r"\s+", " ", core.lower())
    if lowered in _AI_PARAPHRASE_PHRASES:
        return True
    compact = re.sub(r"\s+", "", lowered)
    return compact in _AI_PARAPHRASE_COMPACT


@dataclass(frozen=True)
class QuoteEnv:
    """放行、加轮次、定异议共用的环境。测试里换成临时目录和假的重算/规则查询。"""

    # 规则编号 → 带 body、body_hash 的规则；规则库读得全而查不到，就是这一号作废了。
    rule_lookup: Callable[[int], Any] | None = None
    rule_problem: str = ""  # 规则库读不到、只读到一部分时的原因；带规则编号的问题这时不放行、不登记
    # 重算最新一轮的入口：线上是 plan_triple.rejudge_latest_round（build_env 接好），挡不挡由它照表判。
    rejudge: Callable[..., Any] | None = None
    # 真正把使用者的决定写进库的那一下；不给就用本模块的 record_user_decision。
    record_decision: Callable[..., Any] | None = None
    settings: Any = None
    now: float | None = None


@dataclass
class QuoteOutcome:
    """一条命令的结果。"""

    action: str
    outcome: str
    reason: str
    released: bool = False
    finding_id: int | None = None
    quote_id: int | None = None
    notice_id: int | None = None
    check_model: str | None = None
    check_result: str | None = None
    side: str | None = None
    rule_gap: bool = False
    marked_finding_ids: tuple[int, ...] = ()
    rejudge: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "outcome": self.outcome,
            "released": self.released,
            "reason": self.reason,
            "finding_id": self.finding_id,
            "quote_id": self.quote_id,
            "notice_id": self.notice_id,
            "check_model": self.check_model,
            "check_result": self.check_result,
            "side": self.side,
            "rule_gap": self.rule_gap,
            "marked_finding_ids": list(self.marked_finding_ids),
            "rejudge": self.rejudge,
        }


# ---------------------------------------------------------------------------
# 同一处（4.10）
# ---------------------------------------------------------------------------


def finding_place(row: Mapping[str, Any], text: str = "") -> str:
    """一条问题的「同一处」定位串。

    写进 plan_findings 的行都带着 locator（T12 用 plan_text.quote_place / missing_place 写的），
    直接用它。没存 locator 的行，照同一套函数现算；认不准时返回空串。
    """
    locator = str(row.get("locator") or "").strip()
    if locator:
        return locator
    rule = row.get("rule_id")
    quote = str(row.get("plan_quote") or "").strip()
    if quote:
        sections = pl.quote_sections(text, quote)
        if len(sections) != 1 or not pl.quote_found(quote, text):
            return ""
        return pt.quote_place(rule if rule is not None else "", quote, sections[0])
    missing = str(row.get("missing_content") or "").strip()
    return pt.missing_place(rule if rule is not None else "", missing) if missing else ""


def same_spot(a: Mapping[str, Any], b: Mapping[str, Any], text_a: str = "", text_b: str = "") -> bool:
    """两条问题是不是同一处：把两行各自变成定位串，交给 plan_text.same_place 判。"""
    return pt.same_place(finding_place(a, text_a), finding_place(b, text_b))


# ---------------------------------------------------------------------------
# 库：读 / 写
# ---------------------------------------------------------------------------


def _load_finding(conn: sqlite3.Connection, finding_id: int) -> tuple[dict[str, Any], dict[str, Any]] | None:
    row = conn.execute("SELECT * FROM plan_findings WHERE id=?", (int(finding_id),)).fetchone()
    if row is None:
        return None
    review = conn.execute("SELECT * FROM plan_reviews WHERE id=?", (int(row["review_id"]),)).fetchone()
    if review is None:
        return None
    return dict(row), dict(review)


def _is_triple(conn: sqlite3.Connection) -> bool:
    """多路正反审核开着没有。"""
    return pr.plan_gate_enabled(conn) and pr.current_scheme(conn) == pr.REVIEW_SCHEME_TRIPLE


def notice_tag_finding(finding_id: int) -> str:
    return f"问题 #{int(finding_id)}｜"


def ask_user(
    db: Any,
    kind: str,
    body: str,
    *,
    plan_repo_root: str | None = None,
    plan_rel_path: str | None = None,
    plan_part: int | None = None,
    finding_id: int | None = None,
    now: float | None = None,
) -> int:
    """给使用者写一条询问或说明（plan_notices，用 T8 那一份写入函数）。"""
    tags = ""
    if finding_id is not None:
        tags += notice_tag_finding(finding_id)
    if plan_repo_root is not None and plan_rel_path is not None and plan_part is not None:
        tags += notice_tag_plan(plan_repo_root, plan_rel_path, plan_part)
    text = f"[{tags}]\n{clean_text(body).strip()}"
    return int(db.add_plan_notice(kind, text, now=now))


def _insert_quote(
    conn: sqlite3.Connection,
    *,
    purpose: str,
    root: str,
    rel: str,
    part: int,
    finding_id: int | None,
    quote: str,
    source: str,
    binding: str,
    rule_body_hash: str | None,
    now: float,
) -> int:
    cur = conn.execute(
        "INSERT INTO user_quotes(purpose, plan_repo_root, plan_rel_path, plan_part, finding_id, quote,"
        " quoted_at, check_result, binding, rule_body_hash, created_at, source)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            purpose,
            root,
            rel,
            int(part),
            finding_id,
            clean_text(quote).strip(),
            now,
            CHECK_PROGRAM_ONLY,
            binding,
            rule_body_hash,
            now,
            source,
        ),
    )
    return int(cur.lastrowid)


def request_rejudge(
    db: Any, env: QuoteEnv, *, root: str, rel: str, part: int, trigger: str, finding_id: int, now: float
) -> dict[str, Any]:
    """放行或者定为作者一边以后，要不要重算最新一轮（4.9 表后第 1 条）。"""
    ready = plan_triple.rejudge_ready(db, root, rel, part)
    review = ready.get("review") or {}
    out: dict[str, Any] = {"called": False, "why": "", "review_id": review.get("id"), "result": None}
    if not ready["ok"]:
        out["why"] = str(ready["reason"])
    elif env.rejudge is None:
        out["why"] = "这次没接重算入口，结论在下一轮生效"
    else:
        result = env.rejudge(
            db,
            review_id=int(review["id"]),
            plan_repo_root=root,
            plan_rel_path=rel,
            plan_part=int(part),
            trigger=trigger,
            finding_id=int(finding_id),
            now=now,
        )
        out["result"] = result
        out["called"] = True
        out["why"] = "已经用库里存的意见重算最新一轮"
        if isinstance(result, dict) and "rejudged" in result:
            if not result.get("rejudged"):
                out["why"] = f"没有重算：{result.get('reason') or ''}"
            elif result.get("passed"):
                out["why"] = "用库里存的意见重算了最新一轮：通过了，这一行已经改成通过"
            else:
                out["why"] = f"用库里存的意见重算了最新一轮：还没通过（{result.get('reason') or ''}）"
    return out


def record_user_decision(
    db: Any,
    *,
    objection_id: int,
    finding_id: int,
    user_decision: str,
    counted_side: str | None = None,
    rule_change: str | None = None,
    rule_change_text: str | None = None,
    rule_effective_from: str | None = None,
    binding: str = BINDING_TEXT,
    rule_body_hash: str | None = None,
    quote_id: int | None = None,
    decision_quote: str | None = None,
    check_model: str | None = None,
    check_result: str = CHECK_PROGRAM_ONLY,
    rule_note: str = "",
    now: float | None = None,
    settings: Any = None,
    require_to_user: bool = False,
    insert_quote: Callable[[Any], int] | None = None,
) -> list[int]:
    """把使用者对一条异议的决定写进库：统一走 plan_objection.record_user_decision，不另写一份。"""
    return po.record_user_decision(
        db,
        objection_id=objection_id,
        finding_id=finding_id,
        user_decision=user_decision,
        counted_side=counted_side,
        rule_change=rule_change,
        rule_change_text=rule_change_text,
        rule_effective_from=rule_effective_from,
        binding=binding,
        rule_body_hash=rule_body_hash,
        quote_id=quote_id,
        decision_quote=decision_quote,
        check_model=check_model,
        check_result=check_result,
        rule_note=rule_note,
        now=now,
        settings=settings,
        require_to_user=require_to_user,
        insert_quote=insert_quote,
    )


# ---------------------------------------------------------------------------
# 三个命令
# ---------------------------------------------------------------------------


def _rule_book_refusal(env: QuoteEnv, finding: Mapping[str, Any]) -> str:
    """带规则编号的问题要核实并记下规则正文的指纹：规则库靠不住时不收，给出理由；可以收就是空串。"""
    if finding.get("rule_id") is None:
        return ""
    problem = env.rule_problem or ("" if env.rule_lookup is not None else "规则库读不到")
    return po.rule_book_refusal(problem) if problem else ""


def _rejudge_passed(rejudge: Mapping[str, Any] | None) -> bool:
    result = (rejudge or {}).get("result")
    return isinstance(result, Mapping) and bool(result.get("passed"))


def _refused(action: str, reason: str, finding_id: int | None = None) -> QuoteOutcome:
    return QuoteOutcome(action=action, outcome=OUTCOME_REFUSED, reason=reason, finding_id=finding_id)


def _binding_of(quote: str) -> str:
    """使用者写明「认的是规则的意思」才记 meaning，别的都绑规则正文指纹。"""
    normalized = pl.norm(quote)
    return BINDING_MEANING if any(pl.norm(p) in normalized for p in ("认的是规则的意思", "認的是規則的意思")) else BINDING_TEXT


def waive(
    db: Any,
    env: QuoteEnv,
    *,
    finding_id: int,
    quote: str,
    source: str | None = None,
) -> QuoteOutcome:
    """plan-review waive：附上使用者本人原话与可选出处，放行某条问题并重算最新一轮。"""
    action = PURPOSE_WAIVE
    now = time.time() if env.now is None else float(env.now)
    with db.readonly() as conn:
        loaded = _load_finding(conn, finding_id)
        if loaded is None:
            return _refused(action, "没有这条问题", finding_id)
        finding, review = loaded
        root, rel, part = str(review["plan_repo_root"]), str(review["plan_rel_path"]), int(review["plan_part"])
        if not _is_triple(conn):
            return _refused(action, "这份计划不走新审核（开关关着），原话放行不适用", finding_id)
        if part != 1:
            return _refused(action, "第 2 部分走两路，没有原话放行这一步", finding_id)
    if str(finding.get("status") or "") == FINDING_STATUS_WAIVED:
        return _refused(action, "这条已经放行过了", finding_id)
    refusal = _rule_book_refusal(env, finding)
    if refusal:
        return _refused(action, refusal, finding_id)
    if is_ai_paraphrase(quote):
        return _refused(action, AI_PARAPHRASE_REASON, finding_id)

    rule = env.rule_lookup(int(finding["rule_id"])) if env.rule_lookup and finding.get("rule_id") is not None else None
    void = po.void_rule_words(finding["rule_id"]) if finding.get("rule_id") is not None and rule is None else ""
    binding = _binding_of(quote)
    rule_hash = getattr(rule, "body_hash", None)
    clean_source = _normalize_source(source)

    with db.immediate() as conn:
        quote_id = _insert_quote(
            conn,
            purpose=PURPOSE_WAIVE,
            root=root,
            rel=rel,
            part=part,
            finding_id=int(finding_id),
            quote=quote,
            source=clean_source,
            binding=binding,
            rule_body_hash=rule_hash,
            now=now,
        )
        ids = plan_triple.mark_same_place_in(
            conn, int(finding_id), FINDING_STATUS_WAIVED, binding=binding, rule_body_hash=rule_hash, now=now
        )
        if void:
            po.note_void_rule_in(conn, int(finding_id), void)

    # 放行「字数超过一页」那一条时记下当时的字数，以后超过这个数照样退回。
    po.record_decided_char_count(db, {**review, **finding}, settings=env.settings)
    rejudge = request_rejudge(
        db, env, root=root, rel=rel, part=part, trigger=PURPOSE_WAIVE, finding_id=int(finding_id), now=now
    )
    reason = "已记录使用者原话并放行"
    if void:
        reason += "。" + po.void_rule_receipt(void, author_side=True, passed=_rejudge_passed(rejudge))
    return QuoteOutcome(
        action=action,
        outcome=OUTCOME_RELEASED,
        released=True,
        reason=reason,
        finding_id=int(finding_id),
        quote_id=quote_id,
        check_result=CHECK_PROGRAM_ONLY,
        marked_finding_ids=tuple(ids),
        rejudge=rejudge,
    )


def continue_round(
    db: Any,
    env: QuoteEnv,
    *,
    plan_repo_root: str,
    plan_rel_path: str,
    plan_part: int,
    quote: str,
    source: str | None = None,
) -> QuoteOutcome:
    """plan-review continue：到轮次上限后附上使用者原话登记加一轮，不扫描对话日志、不派模型。"""
    action = PURPOSE_CONTINUE
    now = time.time() if env.now is None else float(env.now)
    root, rel, part = str(plan_repo_root), str(plan_rel_path), pr.validate_plan_part(plan_part)
    with db.readonly() as conn:
        if not _is_triple(conn):
            return _refused(action, "这份计划不走新审核（开关关着），不用登记")
        if part != 1:
            return _refused(action, "第 2 部分走两路，程序不拦轮次，不用登记")
        record = pr.query_plan_part_state(conn, root, rel, part).record
        if record is None or str(record.get("status") or "") != "needs_user":
            return _refused(action, "这一部分没有停在轮次上限上，不用登记")
    if is_ai_paraphrase(quote):
        return _refused(action, AI_PARAPHRASE_REASON)
    clean_source = _normalize_source(source)
    with db.immediate() as conn:
        quote_id = _insert_quote(
            conn,
            purpose=PURPOSE_CONTINUE,
            root=root,
            rel=rel,
            part=part,
            finding_id=None,
            quote=quote,
            source=clean_source,
            binding=BINDING_TEXT,
            rule_body_hash=None,
            now=now,
        )
    return QuoteOutcome(
        action=action,
        outcome=OUTCOME_REGISTERED,
        reason="使用者说继续，已登记，可以再送审一轮",
        quote_id=quote_id,
        check_result=CHECK_PROGRAM_ONLY,
    )


def decide(
    db: Any,
    env: QuoteEnv,
    *,
    finding_id: int,
    decision: str | None = None,
    quote: str | None = None,
    source: str | None = None,
    rule_gap: bool = False,
) -> QuoteOutcome:
    """plan-review decide：登记使用者对一条异议的决定（不再扫描对话日志或派核对模型）。

    decision 必须明确是 author（作者对）或 reviewer（审核对），没有默认值；rule_gap 只是
    可选标记，不决定算哪一边。兼容接收升级前遗留停在「待核对」状态的异议。
    """
    action = PURPOSE_DECIDE
    now = time.time() if env.now is None else float(env.now)
    raw_decision = str(decision or "").strip()
    if raw_decision not in (SIDE_AUTHOR, SIDE_REVIEWER):
        return _refused(action, "请明确指定使用者决定（author 或 reviewer），没有默认值", finding_id)
    with db.readonly() as conn:
        loaded = _load_finding(conn, finding_id)
        if loaded is None:
            return _refused(action, "没有这条问题", finding_id)
        finding, review = loaded
        root, rel, part = str(review["plan_repo_root"]), str(review["plan_rel_path"]), int(review["plan_part"])
        if not _is_triple(conn):
            return _refused(action, "这份计划不走新审核（开关关着），不适用", finding_id)
        if part != 1:
            return _refused(action, "第 2 部分走两路，没有异议这一步", finding_id)
        latest_obj = conn.execute(
            "SELECT * FROM plan_objections WHERE finding_id=? ORDER BY id DESC LIMIT 1",
            (int(finding_id),),
        ).fetchone()
        if latest_obj is None or str(latest_obj["status"]) not in (
            pr.OBJECTION_STATUS_TO_USER,
            pr.OBJECTION_STATUS_PENDING,
        ):
            return _refused(action, "这条问题没有待使用者定的异议", finding_id)
        objection = dict(latest_obj)
    refusal = _rule_book_refusal(env, finding)
    if refusal:
        return _refused(action, refusal, finding_id)
    if is_ai_paraphrase(quote or ""):
        return _refused(action, AI_PARAPHRASE_REASON, finding_id)

    is_author = raw_decision == SIDE_AUTHOR
    gap = bool(rule_gap)
    if gap:
        mapped_decision = DECISION_RULE_GAP
        mapped_counted: str | None = COUNTED_SIDE_AUTHOR if is_author else COUNTED_SIDE_REVIEWER
    else:
        mapped_decision = DECISION_AUTHOR if is_author else DECISION_REVIEWER
        mapped_counted = None

    rule = env.rule_lookup(int(finding["rule_id"])) if env.rule_lookup and finding.get("rule_id") is not None else None
    void = po.void_rule_words(finding["rule_id"]) if finding.get("rule_id") is not None and rule is None else ""
    binding = _binding_of(str(quote or ""))
    rule_hash = getattr(rule, "body_hash", None)
    clean_quote = clean_text(str(quote or "")).strip()
    clean_source = _normalize_source(source)

    record = env.record_decision or record_user_decision
    inserted_quote_id: list[int] = []

    def _write_quote(conn: Any) -> int:
        qid = _insert_quote(
            conn,
            purpose=PURPOSE_DECIDE,
            root=root,
            rel=rel,
            part=part,
            finding_id=int(finding_id),
            quote=clean_quote,
            source=clean_source,
            binding=binding,
            rule_body_hash=rule_hash,
            now=now,
        )
        inserted_quote_id.append(qid)
        return qid

    quote_id: int | None = None
    record_kwargs: dict[str, Any] = {
        "objection_id": int(objection["id"]),
        "finding_id": int(finding_id),
        "user_decision": mapped_decision,
        "counted_side": mapped_counted,
        "rule_change": None,
        "rule_effective_from": None,
        "binding": binding,
        "rule_body_hash": rule_hash,
        "quote_id": None,
        "check_model": None,
        "now": now,
    }
    if record is record_user_decision:
        record_kwargs["decision_quote"] = clean_quote
        record_kwargs["check_result"] = CHECK_PROGRAM_ONLY
        record_kwargs["settings"] = env.settings
        record_kwargs["rule_note"] = void
        record_kwargs["require_to_user"] = True
        record_kwargs["insert_quote"] = _write_quote
    else:
        with db.immediate() as conn:
            quote_id = _write_quote(conn)
        record_kwargs["quote_id"] = quote_id
    try:
        ids = record(db, **record_kwargs)
    except po._AlreadyDecidedError as exc:
        return _refused(action, str(exc), finding_id)
    if quote_id is None and inserted_quote_id:
        quote_id = inserted_quote_id[0]

    rejudge = request_rejudge(
        db, env, root=root, rel=rel, part=part, trigger=PURPOSE_DECIDE, finding_id=int(finding_id), now=now
    )
    side_zh = "作者对（这一条不用改）" if is_author else "审核对（这一条要改）"
    reason = f"使用者定的是：{side_zh}"
    if gap:
        reason += "；已标记「规则没管到或没写清」（规则库的补充或修改另走规则库流程）"
    if void:
        reason += "。" + po.void_rule_receipt(void, author_side=is_author, passed=_rejudge_passed(rejudge))
    return QuoteOutcome(
        action=action,
        outcome=OUTCOME_DECIDED,
        reason=reason,
        finding_id=int(finding_id),
        quote_id=quote_id,
        check_result=CHECK_PROGRAM_ONLY,
        side=SIDE_AUTHOR if is_author else SIDE_REVIEWER,
        rule_gap=gap,
        marked_finding_ids=tuple(ids or ()),
        rejudge=rejudge,
    )


# ---------------------------------------------------------------------------
# 状态（plan-review status 在各路情况之外多显示的部分）
# ---------------------------------------------------------------------------

_PART_STATE_ZH = {
    pr.PART_STATE_PASSED: "通过",
    pr.PART_STATE_NOT_PASSED: "没通过",
    pr.PART_STATE_NOT_REVIEWED: "没审过",
    pr.PART_STATE_CHANGED: "内容变过",
    # 第 2 部分走两路，照最近一轮的状态显示；下面这些是还没判出收不收敛的。
    "pending": "还没判出结果",
    "queued": "还没判出结果",
    "starting": "还没判出结果",
    "running": "还没判出结果",
    "failed": "最近一轮没跑成",
    "cancelled": "最近一轮取消了",
    "plan_file_missing": "最近一轮没审成，计划文件读不出来",
    "invalid_declaration": "最近一轮没审成，送审的写法不对",
}


def _part2_state(conn: sqlite3.Connection, root: str, rel: str) -> pr.PlanPartState:
    """第 2 部分走两路：显示两路最近一轮的状态，和合入检查查的是同一条记录。"""
    record = query_latest_plan_review_for_plan(conn, root, rel, 2)
    if record is None:
        return pr.PlanPartState(pr.PART_STATE_NOT_REVIEWED, None, "第 2 部分没有审核记录")
    status = str(record.get("status") or "")
    if pr.is_plan_review_converged(record):
        state = pr.PART_STATE_PASSED
    else:
        state = pr.PART_STATE_NOT_PASSED if status == "not_converged" else status
    reason = f"两路最近一轮：{record['review_task_id']} 第 {record['review_turn_id']} 轮"
    if state != pr.PART_STATE_PASSED and record.get("reason"):
        reason += f"，{record['reason']}"
    return pr.PlanPartState(state, record, reason)


def _parent_gone(conn: sqlite3.Connection, review: Mapping[str, Any], now: float, minutes: float) -> bool:
    """父轮还在等结果，但没有一个子任务在跑，并且这种情况已经超过设定的时间。"""
    rows = conn.execute(
        "SELECT t.created_at AS task_created, u.status AS status, u.created_at AS turn_created, u.ended_at AS ended_at"
        " FROM tasks t LEFT JOIN turns u ON u.task_id = t.task_id WHERE t.parent_task_id=?",
        (str(review["review_task_id"]),),
    ).fetchall()
    last = float(review.get("created_at") or 0.0)
    for row in rows:
        if str(row["status"] or "") in _RUNNING_TURN_STATUSES:
            return False
        for value in (row["task_created"], row["turn_created"], row["ended_at"]):
            if value is not None:
                last = max(last, float(value))
    return (now - last) > float(minutes) * 60.0


def _has_later_round(conn: sqlite3.Connection, review: Mapping[str, Any]) -> bool:
    row = conn.execute(
        "SELECT 1 FROM plan_reviews WHERE plan_repo_root=? AND plan_rel_path=? AND plan_part=? AND id>? LIMIT 1",
        (review["plan_repo_root"], review["plan_rel_path"], review["plan_part"], int(review["review_id"])),
    ).fetchone()
    return row is not None


def _plan_matches(want: str, root: str, rel: str) -> bool:
    if want == rel:
        return True
    try:
        return Path(want).expanduser().resolve() == Path(root, rel)
    except OSError:
        return False


def status_overview(
    conn: sqlite3.Connection, *, plan: str | None = None, now: float | None = None, parent_gone_minutes: float = 10
) -> dict[str, Any]:
    """`plan-review status` 要显示的全部。只读，不改库。

    不带 plan：全部正在跑的多路正反审核（running）；父进程已不在、并且已经重新送审的旧父轮单独列（stale），
    不算正在跑的审核。带 plan：最近一轮多路正反审核（reviews）、旧父轮（stale）、两个部分的状态和未处理的
    问题（parts）；计划按路径找，只跑过两路的也找得到，一条审核记录都没有时 parts 是空的。
    """
    from agent_broker.analytics import SchemaInfo, extract_triple_rounds, plan_lane_status

    ts = time.time() if now is None else float(now)
    schema = SchemaInfo(conn)
    reviews = plan_lane_status(conn, schema, plan=plan)
    pending = [
        {k: v for k, v in r.items() if k != "final"}
        for r in sorted(extract_triple_rounds(conn, schema).values(), key=lambda r: r["review_id"])
        if str(r["status"] or "") == "pending"
        and (plan is None or _plan_matches(str(plan), str(r["plan_repo_root"] or ""), str(r["plan_rel_path"] or "")))
    ]
    gone = {int(r["review_id"]): _parent_gone(conn, r, ts, parent_gone_minutes) for r in pending}
    stale = [r for r in pending if gone[int(r["review_id"])] and _has_later_round(conn, r)]
    stale_ids = {int(r["review_id"]) for r in stale}
    for r in reviews:
        r["parent_gone"] = bool(gone.get(int(r["review_id"]), False))
    running = [r for r in reviews if str(r.get("status") or "") == "pending" and int(r["review_id"]) not in stale_ids]
    lines: list[str] = []

    def _name(r: Mapping[str, Any]) -> str:
        return f"审核 #{r['review_id']}（{r.get('plan_rel_path') or '?'} 第 {r.get('plan_part') or '?'} 部分）"

    for r in running:
        if r["parent_gone"]:
            lines.append(f"{_name(r)}：父进程已不在，不用等，直接重新送审。")
    for r in stale:
        lines.append(f"{_name(r)}：父进程已不在，已重新送审；这一轮不算正在跑的审核，判定只看新的那一轮。")

    parts: list[dict[str, Any]] = []
    if plan is not None:
        idents = sorted(
            {
                (str(row["plan_repo_root"]), str(row["plan_rel_path"]))
                for row in conn.execute(
                    "SELECT DISTINCT plan_repo_root, plan_rel_path FROM plan_reviews"
                ).fetchall()
                if _plan_matches(str(plan), str(row["plan_repo_root"]), str(row["plan_rel_path"]))
            }
        )
        for root, rel in idents:
            for part in (1, 2):
                state = pr.query_plan_part_state(conn, root, rel, 1) if part == 1 else _part2_state(conn, root, rel)
                record = state.record or {}
                findings = [
                    dict(row)
                    for row in conn.execute(
                        "SELECT f.id, f.rule_id, f.plan_quote, f.reason, f.status, f.review_id FROM plan_findings f"
                        " JOIN plan_reviews r ON r.id = f.review_id WHERE r.plan_repo_root=? AND r.plan_rel_path=?"
                        " AND r.plan_part=? AND f.must_fix=1 AND f.status IN (?, ?) AND f.review_id=? ORDER BY f.id",
                        (root, rel, part, FINDING_STATUS_OPEN, FINDING_STATUS_TO_USER, int(record.get("id") or 0)),
                    ).fetchall()
                ]
                objections = [
                    dict(row)
                    for row in conn.execute(
                        "SELECT o.id, o.finding_id, o.status FROM plan_objections o JOIN plan_findings f"
                        " ON f.id = o.finding_id JOIN plan_reviews r ON r.id = f.review_id WHERE r.plan_repo_root=?"
                        " AND r.plan_rel_path=? AND r.plan_part=? AND o.status IN (?, ?) ORDER BY o.id",
                        (root, rel, part, pr.OBJECTION_STATUS_PENDING, pr.OBJECTION_STATUS_TO_USER),
                    ).fetchall()
                ]
                parts.append(
                    {
                        "plan_repo_root": root,
                        "plan_rel_path": rel,
                        "part": part,
                        "state": state.state,
                        "reason": state.reason,
                        "verdict_review_id": record.get("id"),
                        "verdict_status": record.get("status"),
                        "open_findings": findings,
                        "pending_objections": objections,
                    }
                )
                lines.append(f"{rel} 第 {part} 部分：{_PART_STATE_ZH.get(state.state, state.state)}（{state.reason}）")
                for f in findings:
                    mark = "交使用者" if f["status"] == FINDING_STATUS_TO_USER else "未处理"
                    rule = f"第 {f['rule_id']} 条" if f["rule_id"] is not None else "没有编号"
                    lines.append(f"  问题 #{f['id']}（{rule}，{mark}）：{str(f['plan_quote'] or f['reason'] or '')[:80]}")
                for o in objections:
                    lines.append(
                        f"  问题 #{o['finding_id']} 的异议：等使用者定（可用 plan-review decide 登记）。"
                    )
    return {"reviews": reviews, "running": running, "stale": stale, "parts": parts, "lines": lines}


# ---------------------------------------------------------------------------
# 真实环境的接线（命令行用；测试里换成假的）
# ---------------------------------------------------------------------------


def build_env(
    db: Any,
    *,
    state_dir: Path | None = None,
    rules_repo: Path | None = None,
    settings: Any = None,
) -> QuoteEnv:
    """线上的环境：规则仓与重算入口（不再扫描对话记录或派核对子任务）。"""
    from types import SimpleNamespace

    from agent_broker.rule_book import incomplete_reason, load_rule_book

    book = None
    rule_problem = "规则库读不到：规则仓位置定不出来（plan_gate.shared_rule_dictionary_path 没设，或者它指的地方不在 git 仓里）"
    if rules_repo is not None:
        try:
            book = load_rule_book(rules_repo)
            rule_problem = incomplete_reason(book)
        except (FileNotFoundError, RuntimeError, OSError) as exc:
            rule_problem = f"规则库读不到：{exc}"

    def _settings() -> Any:
        if settings is not None:
            return settings
        from agent_broker.config import PlanReviewSettings

        return PlanReviewSettings()

    def _rejudge(db_: Any, *, plan_repo_root: str, plan_rel_path: str, plan_part: int, **_info: Any) -> Any:
        # T12 的重算只用到库、设置和规则仓，不用起整个调度；用的就是命令行打开的这个库。
        shim = SimpleNamespace(db=db_, plan_review_settings=_settings, plan_rules_repo=lambda: rules_repo)
        return plan_triple.rejudge_latest_round(shim, plan_repo_root, plan_rel_path, int(plan_part))

    return QuoteEnv(
        rule_lookup=(lambda rule_id: book.rules.get(int(rule_id))) if book is not None else None,
        rule_problem=rule_problem,
        rejudge=_rejudge,
        settings=settings,
    )


def outcome_lines(out: QuoteOutcome) -> list[str]:
    """一条命令的结果，写成给人看的几行。"""
    head = {
        OUTCOME_RELEASED: "放行了",
        OUTCOME_REGISTERED: "登记了",
        OUTCOME_DECIDED: "定了",
        OUTCOME_REFUSED: {"waive": "没放行", "continue": "没登记", "decide": "没定下来"}.get(out.action, "没成"),
    }[out.outcome]
    lines = [f"plan-review {out.action}：{head}。{out.reason}"]
    if out.finding_id is not None:
        lines.append(f"  问题 #{out.finding_id}")
    if out.marked_finding_ids:
        lines.append("  一并标的同一处的行：" + "、".join(f"#{i}" for i in out.marked_finding_ids))
    if out.rejudge is not None:
        lines.append(f"  重算最新一轮：{'调了' if out.rejudge.get('called') else '没调'}（{out.rejudge.get('why')}）")
    if out.notice_id is not None:
        lines.append(f"  通知 #{out.notice_id} 已写")
    return lines
