"""使用者原话：记录使用者当面同意的原话与出处，用于放行、加轮次和定异议（计划 4.10，T32b 简化版）。

三个命令共用这里的最小检查：
- waive（放行某条违反）：校验非空原话、非 AI 转述与规则库完整，写入 user_quotes、仅把这一条问题标为已放行并重算最新一轮。
- continue（停下等使用者说继续后加一轮）：校验这一部分正停在等使用者说继续、非空原话且非 AI 转述，写入 user_quotes 后立即登记。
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
PURPOSE_SMALL_EDIT = "small_edit"
ACTION_SMALL_EDIT = "small-edit"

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
    part1_sha256: str | None = None
    base_review_id: int | None = None
    after_review_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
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
        if self.part1_sha256 is not None:
            out["part1_sha256"] = self.part1_sha256
        if self.base_review_id is not None:
            out["base_review_id"] = self.base_review_id
        if self.after_review_id is not None:
            out["after_review_id"] = self.after_review_id
        return out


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
    part1_sha256: str | None = None,
    after_review_id: int | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO user_quotes(purpose, plan_repo_root, plan_rel_path, plan_part, finding_id, quote,"
        " quoted_at, check_result, binding, rule_body_hash, created_at, source, part1_sha256, after_review_id)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
            part1_sha256,
            after_review_id,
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
            elif result.get("unblocked"):
                out["why"] = (
                    f"用库里存的意见重算了最新一轮：还没通过，但没通过的条数已经变少、恢复收敛，"
                    f"下次送审不再拦（{result.get('reason') or ''}）"
                )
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
    """plan-review continue：停下等使用者说继续以后，附上使用者原话登记加一轮，不扫描对话日志、不派模型。"""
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
            return _refused(action, "这一部分没有停下等使用者说继续，不用登记")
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


def small_edit(
    db: Any,
    env: QuoteEnv,
    *,
    plan_repo_root: str,
    plan_rel_path: str,
    plan_path: Path | str,
    quote: str,
    source: str | None = None,
) -> QuoteOutcome:
    """plan-review small-edit：凭使用者原话登记第 1 部分小改动免重审，只写 user_quotes。"""
    action = ACTION_SMALL_EDIT
    now = time.time() if env.now is None else float(env.now)
    root, rel = str(plan_repo_root), str(plan_rel_path)
    path = Path(plan_path)

    # B1: 开关未开（非 triple）
    with db.readonly() as conn:
        if not _is_triple(conn):
            return _refused(action, "这份计划不走新审核（开关关着），小改动登记不适用")

    # B2: 空话或明显 AI 转述句
    if is_ai_paraphrase(quote):
        return _refused(action, AI_PARAPHRASE_REASON)

    # B3: 文件可读性、单步文件拒绝与唯一合法的 plan-part1-end 校验
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return _refused(action, "计划文件读不出来或不是有效的 UTF-8")
    try:
        step_hdr = pt.parse_step_detail_header(text)
    except pt.StepDetailHeaderError as exc:
        return _refused(action, f"小改动登记只管主计划第 1 部分，不能传单步文件：{exc}")
    if step_hdr is not None:
        return _refused(
            action,
            f"小改动登记只管主计划第 1 部分，不能传单步细节文件；请改传主计划：{step_hdr.main_plan_rel_path}",
        )
    if not pt.has_unique_part1_end(text):
        problems = set(pt.split_plan(text).problems)
        if "part1_end_marker_duplicate" in problems:
            detail = f"计划里出现多行 {pt.PART1_END_MARKER}，无法唯一确定第 1 部分边界"
        elif "part1_end_marker_before_snapshot" in problems:
            detail = f"{pt.PART1_END_MARKER} 不能写在原则快照标题之前"
        else:
            detail = f"计划缺少独占一行的 {pt.PART1_END_MARKER} 结束标记，无法计算第 1 部分指纹"
        return _refused(action, detail)

    current_sha = pt.part1_sha256(raw)
    clean_source = _normalize_source(source)

    # B4 / B5 / B6 / B7: 在单次 BEGIN IMMEDIATE 事务内原子复核并写库
    with db.immediate() as conn:
        if not _is_triple(conn):
            return _refused(action, "这份计划不走新审核（开关关着），小改动登记不适用")
        base_converged = pr.latest_converged_part1_row(conn, root, rel)
        if base_converged is None:
            return _refused(action, "这份计划从未通过过第 1 部分审核，不能跳过首次审核登记小改动")
        state1 = pr.query_plan_part_state(conn, root, rel, 1, plan_path=path)
        unverifiable = bool(
            state1.record
            and state1.record.get("scheme") == pr.REVIEW_SCHEME_TRIPLE
            and not state1.record.get("part1_sha256")
        )
        if state1.passed and not unverifiable:
            return _refused(action, "第 1 部分当前已通过且无改动（修改固定格式状态行不算改动），无需登记小改动")
        max_row = conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS max_id FROM plan_reviews "
            "WHERE plan_repo_root=? AND plan_rel_path=? AND plan_part=1",
            (root, rel),
        ).fetchone()
        after_review_id = int(max_row["max_id"]) if max_row is not None else 0
        quote_id = _insert_quote(
            conn,
            purpose=PURPOSE_SMALL_EDIT,
            root=root,
            rel=rel,
            part=1,
            finding_id=None,
            quote=quote,
            source=clean_source,
            binding=BINDING_TEXT,
            rule_body_hash=None,
            now=now,
            part1_sha256=current_sha,
            after_review_id=after_review_id,
        )

    return QuoteOutcome(
        action=action,
        outcome=OUTCOME_REGISTERED,
        reason="已凭使用者原话登记第 1 部分小改动，当前版本免重审（后续若再修改第 1 部分将自动重新拦截）",
        quote_id=quote_id,
        check_result=CHECK_PROGRAM_ONLY,
        part1_sha256=current_sha,
        base_review_id=int(base_converged["id"]),
        after_review_id=after_review_id,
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
    must_fix = bool(int(finding.get("must_fix") or 0))
    if is_author:
        side_zh = "作者对（这一条不用改）"
    elif must_fix:
        side_zh = "审核对（这一条要改）"
    else:
        side_zh = "审核对"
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
    "part1_not_passed": "主计划第 1 部分未通过",
    "missing_body_marker": "缺少正文结束标记",
    "invalid_step_detail": "单步文件头无效",
}


def _part2_state(
    conn: sqlite3.Connection,
    root: str,
    rel: str,
    *,
    step_detail: pr.StepDetailBinding | None = None,
) -> pr.PlanPartState:
    """第 2 部分走两路：显示两路最近一轮的状态；单步文件共用合入检查的同一段判定。"""
    if step_detail is None:
        record = query_latest_plan_review_for_plan(conn, root, rel, 2)
        if record is None:
            return pr.PlanPartState(pr.PART_STATE_NOT_REVIEWED, None, "第 2 部分没有审核记录")
        status = str(record.get("status") or "")
        round_desc = f"两路最近一轮：{record['review_task_id']} 第 {record['review_turn_id']} 轮"
        if pr.is_plan_review_converged(record):
            has_body_fp = bool(record.get("completed_body_sha256") or record.get("body_norm_sha256"))
            if has_body_fp:
                check = pr.evaluate_part2_review_state(
                    conn,
                    plan_repo_root=root,
                    plan_rel_path=rel,
                    main_path=pr.main_checkout_plan_path(root, rel),
                    step_detail=None,
                )
                if check.reason_code == "plan_file_missing":
                    return pr.PlanPartState(
                        pr.PART_STATE_CHANGED, record, f"{round_desc}，计划文件不存在，没法核对正文指纹"
                    )
                if check.reason_code == "body_changed_after_review":
                    return pr.PlanPartState(
                        pr.PART_STATE_CHANGED, record, f"{round_desc}，正文在审核之后改过，需重审第 2 部分"
                    )
                if check.reason_code == "missing_body_marker":
                    return pr.PlanPartState("missing_body_marker", record, f"{round_desc}，缺少正文结束标记")
            return pr.PlanPartState(pr.PART_STATE_PASSED, record, round_desc)
        state = pr.PART_STATE_NOT_PASSED if status == "not_converged" else status
        reason = f"{round_desc}，{record['reason']}" if record.get("reason") else round_desc
        return pr.PlanPartState(state, record, reason)

    check = pr.evaluate_part2_review_state(
        conn,
        plan_repo_root=root,
        plan_rel_path=rel,
        main_path=pr.main_checkout_plan_path(root, rel),
        step_detail=step_detail,
    )
    record = check.record
    if check.reason_code == "part2_not_reviewed" or record is None:
        return pr.PlanPartState(pr.PART_STATE_NOT_REVIEWED, None, "第 2 部分没有审核记录")
    round_desc = f"两路最近一轮：{record['review_task_id']} 第 {record['review_turn_id']} 轮"
    if check.passed:
        return pr.PlanPartState(pr.PART_STATE_PASSED, record, round_desc)
    if check.reason_code == "review_not_converged":
        status = str(record.get("status") or "")
        state = pr.PART_STATE_NOT_PASSED if status == "not_converged" else status
        reason = f"{round_desc}，{record['reason']}" if record.get("reason") else round_desc
        return pr.PlanPartState(state, record, reason)
    if check.reason_code == "missing_body_marker":
        detail = (
            f"本步文件缺少独立的 {pr.PLAN_BODY_END_MARKER} 行"
            if check.missing_current_marker
            else "审核记录缺少正文结束标记"
        )
        return pr.PlanPartState("missing_body_marker", record, f"{round_desc}，{detail}")
    if check.reason_code == "body_changed_after_review":
        return pr.PlanPartState(pr.PART_STATE_CHANGED, record, f"{round_desc}，本步细节正文在审核之后改过，需重审本步")
    if check.reason_code == "part1_step_changed_after_review":
        if not check.reviewed_step_sha256:
            detail = f"审核记录缺少主计划逻辑步骤 {step_detail.step_id} 的指纹，需重审本步"
        else:
            detail = f"主计划第 1 部分对应逻辑步骤 {step_detail.step_id} 在审核之后改过，需重审本步"
        return pr.PlanPartState(pr.PART_STATE_CHANGED, record, f"{round_desc}，{detail}")
    return pr.PlanPartState("plan_file_missing", record, f"{round_desc}，本步文件读不出来")


def _part1_state_for_status(
    conn: sqlite3.Connection,
    root: str,
    rel: str,
    *,
    plan_path: Path | None = None,
    triple_on: bool = False,
    pre_enable: bool = False,
) -> pr.PlanPartState:
    state1 = pr.query_plan_part_state(conn, root, rel, 1, plan_path=plan_path)
    rec1 = state1.record or {}
    if (
        triple_on
        and not pre_enable
        and state1.passed
        and not str(rec1.get("part1_sha256") or "")
        and rec1.get("scheme") == pr.REVIEW_SCHEME_TRIPLE
    ):
        return pr.PlanPartState(pr.PART_STATE_CHANGED, state1.record, "第 1 部分审核记录缺少指纹，无法核对")
    return state1


def _resolve_unreviewed_step_target(
    conn: sqlite3.Connection, plan: str
) -> tuple[str, str, pr.StepDetailBinding | None, str | None] | None:
    """库里还没有审核记录时，若传入路径指向磁盘上的单步细节文件，仍识别出来用于状态查看。"""
    raw = str(plan or "").strip()
    if not raw:
        return None
    candidate: Path | None = None
    known_roots = sorted(
        {
            str(row["plan_repo_root"])
            for row in conn.execute("SELECT DISTINCT plan_repo_root FROM plan_reviews").fetchall()
            if row["plan_repo_root"]
        }
    )
    direct = Path(raw).expanduser()
    if direct.is_file():
        candidate = direct.resolve()
    elif not direct.is_absolute():
        for known_root in known_roots:
            probe = Path(known_root) / raw
            if probe.is_file():
                candidate = probe.resolve()
                break
    if candidate is None:
        return None

    try:
        text = candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    header_err: str | None = None
    try:
        header = pt.parse_step_detail_header(text)
    except pt.StepDetailHeaderError as exc:
        header = None
        header_err = str(exc)
    if header is None and header_err is None:
        return None

    root: str | None = None
    rel: str | None = None
    try:
        ident = pr.resolve_plan_identity(str(candidate), base_repo_root=candidate.parent)
        root, rel = ident.plan_repo_root, ident.plan_rel_path
    except Exception:
        for known_root in known_roots:
            try:
                rel = candidate.relative_to(Path(known_root).resolve()).as_posix()
                root = known_root
                break
            except ValueError:
                continue
    if root is None or rel is None:
        if header_err is not None:
            return str(candidate.parent), candidate.name, None, header_err
        return None
    if header_err is not None:
        return root, rel, None, header_err
    try:
        step_detail = pr.resolve_step_detail(candidate, plan_repo_root=root, plan_part=2)
    except pr.StepDetailError as exc:
        return root, rel, None, str(exc)
    if step_detail is None:
        return None
    return root, rel, step_detail, None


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
        targets: list[tuple[str, str, pr.StepDetailBinding | None, str | None]] = []
        if idents:
            for root, rel in idents:
                step_detail: pr.StepDetailBinding | None = None
                step_err: str | None = None
                try:
                    step_detail = pr.resolve_step_detail(
                        pr.main_checkout_plan_path(root, rel),
                        plan_repo_root=root,
                        plan_part=2,
                    )
                except pr.StepDetailError as exc:
                    step_err = str(exc)
                targets.append((root, rel, step_detail, step_err))
        else:
            unreviewed = _resolve_unreviewed_step_target(conn, str(plan))
            if unreviewed is not None:
                targets.append(unreviewed)

        triple_on = _is_triple(conn)

        def _append_part(
            p_root: str,
            p_rel: str,
            part: int,
            state: pr.PlanPartState,
            *,
            label: str,
            pre_enable_part1: bool = False,
            step_meta: dict[str, str] | None = None,
        ) -> None:
            record = state.record or {}
            findings = [
                dict(row)
                for row in conn.execute(
                    "SELECT f.id, f.rule_id, f.plan_quote, f.reason, f.status, f.review_id FROM plan_findings f"
                    " JOIN plan_reviews r ON r.id = f.review_id WHERE r.plan_repo_root=? AND r.plan_rel_path=?"
                    " AND r.plan_part=? AND f.must_fix=1 AND f.status IN (?, ?) AND f.review_id=? ORDER BY f.id",
                    (p_root, p_rel, part, FINDING_STATUS_OPEN, FINDING_STATUS_TO_USER, int(record.get("id") or 0)),
                ).fetchall()
            ]
            objections = [
                dict(row)
                for row in conn.execute(
                    "SELECT o.id, o.finding_id, o.status FROM plan_objections o JOIN plan_findings f"
                    " ON f.id = o.finding_id JOIN plan_reviews r ON r.id = f.review_id WHERE r.plan_repo_root=?"
                    " AND r.plan_rel_path=? AND r.plan_part=? AND o.status IN (?, ?) ORDER BY o.id",
                    (p_root, p_rel, part, pr.OBJECTION_STATUS_PENDING, pr.OBJECTION_STATUS_TO_USER),
                ).fetchall()
            ]
            part_entry: dict[str, Any] = {
                "plan_repo_root": p_root,
                "plan_rel_path": p_rel,
                "part": part,
                "state": state.state,
                "reason": state.reason,
                "verdict_review_id": record.get("id"),
                "verdict_status": record.get("status"),
                "open_findings": findings,
                "pending_objections": objections,
            }
            if pre_enable_part1:
                part_entry["pre_enable_in_flight"] = True
            if step_meta is not None:
                part_entry["step_detail"] = step_meta
            if state.small_edit is not None:
                part_entry["small_edit"] = state.small_edit
            parts.append(part_entry)
            if pre_enable_part1:
                lines.append(
                    f"{label}：{_PART_STATE_ZH.get(state.state, state.state)}"
                    f"（{state.reason}；启用前已在做，照旧放行）"
                )
            else:
                lines.append(f"{label}：{_PART_STATE_ZH.get(state.state, state.state)}（{state.reason}）")
            for f in findings:
                mark = "交使用者" if f["status"] == FINDING_STATUS_TO_USER else "未处理"
                rule = f"第 {f['rule_id']} 条" if f["rule_id"] is not None else "没有编号"
                lines.append(f"  问题 #{f['id']}（{rule}，{mark}）：{str(f['plan_quote'] or f['reason'] or '')[:80]}")
            for o in objections:
                lines.append(
                    f"  问题 #{o['finding_id']} 的异议：等使用者定（可用 plan-review decide 登记）。"
                )

        for root, rel, step_detail, step_err in targets:
            if step_err is not None:
                latest_p2 = query_latest_plan_review_for_plan(conn, root, rel, 2)
                _append_part(
                    root,
                    rel,
                    2,
                    pr.PlanPartState("invalid_step_detail", latest_p2, step_err),
                    label=f"{rel} 第 2 部分",
                )
                continue
            if step_detail is not None:
                main_root = step_detail.main_plan_repo_root
                main_rel = step_detail.main_plan_rel_path
                main_pre_enable = triple_on and pr.is_pre_enable_in_flight_plan(conn, main_root, main_rel)
                state1 = _part1_state_for_status(
                    conn,
                    main_root,
                    main_rel,
                    plan_path=Path(step_detail.main_plan_path),
                    triple_on=triple_on,
                    pre_enable=main_pre_enable,
                )
                _append_part(
                    main_root,
                    main_rel,
                    1,
                    state1,
                    label=f"主计划 {main_rel} 第 1 部分",
                    pre_enable_part1=main_pre_enable,
                )
                state2 = _part2_state(conn, root, rel, step_detail=step_detail)
                _append_part(
                    root,
                    rel,
                    2,
                    state2,
                    label=f"{rel}（步骤 {step_detail.step_id}）第 2 部分",
                    step_meta={
                        "main_plan_repo_root": main_root,
                        "main_plan_rel_path": main_rel,
                        "step_id": step_detail.step_id,
                    },
                )
                continue

            pre_enable = triple_on and pr.is_pre_enable_in_flight_plan(conn, root, rel)
            for part in (1, 2):
                state = (
                    _part1_state_for_status(conn, root, rel, triple_on=triple_on, pre_enable=pre_enable)
                    if part == 1
                    else _part2_state(conn, root, rel)
                )
                _append_part(
                    root,
                    rel,
                    part,
                    state,
                    label=f"{rel} 第 {part} 部分",
                    pre_enable_part1=(part == 1 and pre_enable),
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
        OUTCOME_REFUSED: {
            "waive": "没放行",
            "continue": "没登记",
            "decide": "没定下来",
            ACTION_SMALL_EDIT: "没登记",
        }.get(out.action, "没成"),
    }[out.outcome]
    lines = [f"plan-review {out.action}：{head}。{out.reason}"]
    if out.action == ACTION_SMALL_EDIT and out.outcome == OUTCOME_REGISTERED and out.quote_id is not None:
        lines.append(
            f"  原话 #{out.quote_id}｜第 1 部分指纹 {(out.part1_sha256 or '')[:12]}｜原过审审核 #{out.base_review_id}"
        )
    if out.finding_id is not None:
        lines.append(f"  问题 #{out.finding_id}")
    if out.marked_finding_ids:
        lines.append("  更新状态的问题：" + "、".join(f"#{i}" for i in out.marked_finding_ids))
    if out.rejudge is not None:
        lines.append(f"  重算最新一轮：{'调了' if out.rejudge.get('called') else '没调'}（{out.rejudge.get('why')}）")
    if out.notice_id is not None:
        lines.append(f"  通知 #{out.notice_id} 已写")
    return lines
