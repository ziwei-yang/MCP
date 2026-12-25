"""审第 1 部分的异议流程（计划 4.10，T32c 简化版）。

作者认为第 1 部分某条必须改的意见判错了，可以提异议；每条异议直接交使用者定，不派另一
个模型复核，不做「是不是同一处」模型复核，也不禁驳回后重提：

- 只管审第 1 部分的异议（第 2 部分走两路，没有异议这一步）。
- 提异议直接写入 `待使用者定` 与 `plan_notices`（`objection_ask`），不改本轮状态和轮次。
- 使用者对每条明确给出「作者对（这一条不用改）」或「审核对（这一条要改）」，可同时带
  「规则没管到或没写清」标记；全仓写决定只走这里的 `record_user_decision`，同时兼容
  升级前遗留的 `待核对` 行。
- 一条意见挡不挡通过只照 4.9 那张表（`plan_lanes.judge_round`），定完以后由调用方调
  `plan_triple.rejudge_latest_round` 重算。不加锁：写库都在 `db.immediate()` 事务里
  靠状态列条件更新保证。
"""

from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Sequence

from agent_broker import plan_lanes as pl
from agent_broker import plan_review as pr
from agent_broker import plan_submission as ps
from agent_broker import plan_text
from agent_broker import plan_triple as ptr

# plan_objections.rule_change：规则库怎么改（保留供 record_user_decision 兼容旧调用与 needs_reconfirm 标记）。
RULE_CHANGE_NEW = "新号"
RULE_CHANGE_REWRITE = "保持原号改写法"
RULE_CHANGES = (RULE_CHANGE_NEW, RULE_CHANGE_REWRITE)

USER_DECISIONS = (pl.USER_DECISION_REVIEWER, pl.USER_DECISION_AUTHOR, pl.USER_DECISION_RULE_GAP)
COUNTED_SIDES = (pl.COUNTED_SIDE_AUTHOR, pl.COUNTED_SIDE_REVIEWER)

# plan_notices.kind。
NOTICE_ASK = "objection_ask"  # 请使用者定
NOTICE_REUSED = "decision_reused"  # 有一条例外被沿用（和 T12 用同一个种类）

# 一条询问的正文最多多少字。hook 一次最多贴 4000 字，留出它的抬头和列表符；超过就拆成几条。
ASK_MAX_CHARS = 3800

OVER_LIMIT_PREFIX = "字数超限｜"
_LOGIC_KINDS = (pl.KIND_P0, pl.KIND_P1)
_PENDING = (pr.OBJECTION_STATUS_PENDING, pr.OBJECTION_STATUS_TO_USER)
_PART2_REFUSED = "第 2 部分走两路，没有异议这一步"


# --------------------------------------------------------------------------
# 读库的小工具
# --------------------------------------------------------------------------

_FINDING_SQL = (
    "SELECT f.*, r.plan_repo_root AS plan_repo_root, r.plan_rel_path AS plan_rel_path, "
    "r.plan_part AS plan_part, r.scheme AS scheme, r.submitted_path AS submitted_path, "
    "r.round_no AS round_no, "
    "CASE WHEN r.plan_part=1 THEN r.part1_sha256 ELSE r.body_norm_sha256 END AS round_sha "
    "FROM plan_findings f JOIN plan_reviews r ON r.id=f.review_id "
)


def _load_finding(db: Any, finding_id: int) -> dict[str, Any] | None:
    with db.readonly() as conn:
        row = conn.execute(_FINDING_SQL + "WHERE f.id=?", (int(finding_id),)).fetchone()
    return dict(row) if row is not None else None


def _latest_objection(db: Any, finding_id: int) -> dict[str, Any] | None:
    with db.readonly() as conn:
        row = conn.execute(
            "SELECT * FROM plan_objections WHERE finding_id=? ORDER BY id DESC LIMIT 1", (int(finding_id),)
        ).fetchone()
    return dict(row) if row is not None else None


def _detail(finding: Mapping[str, Any]) -> dict[str, Any]:
    try:
        data = json.loads(finding.get("detail_json") or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _one_line(text: Any) -> str:
    return " ".join(str(text or "").split())


def rule_book_refusal(problem: str) -> str:
    """规则库靠不住时，带规则编号的问题为什么先不收（提异议、放行、登记决定共用这一句）。"""
    return f"{problem}，没法核实规则正文、记下它的指纹，这一条先不收；修好规则库再来一次"


def void_rule_note(book: Any, rule_id: Any) -> str:
    """规则库读得全、只是没有这一号了：「第 N 条已作废」；别的情况是空串。"""
    if book is None or book.problems or rule_id is None or int(rule_id) in book.rules:
        return ""
    return void_rule_words(rule_id)


def void_rule_words(rule_id: Any) -> str:
    return f"第 {int(rule_id)} 条已作废"


def void_rule_receipt(note: str, *, author_side: bool, passed: bool) -> str:
    """登记作废规则的回执里多写的话。定成不算违反、而本轮又没转成通过的，说清还要再送审一轮。"""
    if author_side and not passed:
        return f"{note}；本轮不会因此转成通过，请再送审一轮"
    return note


def note_void_rule_in(conn: Any, finding_id: int, note: str) -> None:
    """在这条问题的记录里写明规则已作废（用现有的 detail_json，不加新列）。"""
    row = conn.execute("SELECT detail_json FROM plan_findings WHERE id=?", (int(finding_id),)).fetchone()
    if row is None:
        return
    detail = {**_detail(dict(row)), "void_rule": note}
    conn.execute(
        "UPDATE plan_findings SET detail_json=? WHERE id=?", (json.dumps(detail, ensure_ascii=False), int(finding_id))
    )


def _rule_book_check(service: Any) -> tuple[Callable[[Mapping[str, Any]], str], Callable[[], Any]]:
    """返回 (检查函数, 已加载的规则库获取函数)。规则库用到才读，只读一次。"""
    state: dict[str, Any] = {"loaded": False, "book": None, "problem": ""}

    def _ensure() -> None:
        if not state["loaded"]:
            book = ptr._load_rule_book(service)
            state["book"] = book
            state["problem"] = ptr.rule_book_problem(service, book)
            state["loaded"] = True

    def check(finding: Mapping[str, Any]) -> str:
        if finding.get("rule_id") is None:
            return ""
        _ensure()
        return rule_book_refusal(state["problem"]) if state["problem"] else ""

    def get_book() -> Any:
        return state["book"]

    return check, get_book


def original_statement(finding: Mapping[str, Any]) -> str:
    """原判说的是什么（给使用者看）。"""
    kind = str(finding.get("kind") or "")
    quote = _one_line(finding.get("plan_quote"))
    reason = _one_line(finding.get("reason"))
    quoted = f"引的计划原句：「{quote}」。" if quote else ""
    if kind in _LOGIC_KINDS and finding.get("rule_id") is None:
        raw = _detail(finding)
        what = _one_line(raw.get("what")) or reason
        return (
            f"{kind}：{what}。怎样发生：{_one_line(raw.get('trigger')) or '（没写）'}。"
            f"后果：{_one_line(raw.get('effect')) or '（没写）'}。{quoted}"
        )
    if kind == pl.KIND_IMPL_QUESTION:
        return f"记成留给第 2 部分的实现问题：{reason}。{quoted}"
    if str(finding.get("source") or "") == ps.FINDING_SOURCE_PROGRAM:
        return f"程序退回：{reason}{quoted}"
    missing = _one_line(finding.get("missing_content"))
    head = f"判这一处违反第 {finding.get('rule_id')} 条。" if finding.get("rule_id") is not None else "判这一处违反规则。"
    return head + quoted + (f"说计划里没写：{missing}。" if missing else "") + (f"理由：{reason}" if reason else "")


def plain_sentence(text: Any, *, limit: int = 120) -> str:
    """取第一行非空文字并整理空白，保留原文不删词。"""
    first = next((line.strip() for line in str(text or "").splitlines() if line.strip()), "")
    return _one_line(first)[:limit]


def reviewer_plain(finding: Mapping[str, Any]) -> str:
    """审核方那一句大白话：这条判的是什么。"""
    kind = str(finding.get("kind") or "")
    missing = _one_line(finding.get("missing_content"))
    if kind in _LOGIC_KINDS and finding.get("rule_id") is None:
        return plain_sentence(_detail(finding).get("what") or finding.get("reason"))
    if kind == pl.KIND_IMPL_QUESTION:
        return "这是要留到第 2 部分再解决的实现问题：" + plain_sentence(finding.get("reason"))
    if missing:
        return "计划里该写的没写：" + plain_sentence(missing)
    if finding.get("rule_id") is not None:
        why = plain_sentence(finding.get("reason")) or plain_sentence(finding.get("rule_quote"))
        return f"这一处没守住第 {finding['rule_id']} 条规则" + (f"：{why}" if why else "。")
    return plain_sentence(finding.get("reason"))


# --------------------------------------------------------------------------
# 提异议（直接交使用者定，不派复核模型）
# --------------------------------------------------------------------------


def _split_reason(reason: str) -> tuple[str, str]:
    """（作者那一句大白话, 理由全文）：大白话取理由文件第一行。"""
    text = pl.redact_credentials(str(reason or "")).strip()
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return first, text


def _refusal(service: Any, finding: dict[str, Any], plain: str) -> str | None:
    """这条意见现在能不能提异议；不能就返回一句理由。"""
    db = service.db
    fid = int(finding["id"])
    part = int(finding["plan_part"])
    if part != 1:
        return _PART2_REFUSED
    if str(finding.get("scheme") or "") != pr.REVIEW_SCHEME_TRIPLE:
        return "这条问题不是新审核记下的，不能提异议"
    kind = str(finding.get("kind") or "")
    if not plain:
        return "理由文件是空的：第一行写一句大白话说清你为什么不同意，后面写详细理由"
    latest = _latest_objection(db, fid)
    if latest is not None and str(latest["status"]) in _PENDING:
        return f"这条问题已经有一条异议在等（{latest['status']}），不另记一条"

    rows = db.list_plan_findings_for_plan(str(finding["plan_repo_root"]), str(finding["plan_rel_path"]), part)
    judgment = ptr.judge_review(service, int(finding["review_id"]))
    items = {item.finding_id: item for item in judgment.items}
    mine = items.get(fid)
    is_program = str(finding.get("source") or "") == ps.FINDING_SOURCE_PROGRAM
    if mine is not None and mine.status in pl.DECIDED_STATUSES and not mine.blocks:
        return "这条问题已经定了或者放行了，不用再提异议"
    if not is_program and kind != pl.KIND_IMPL_QUESTION and not int(finding.get("must_fix") or 0):
        return "这条不必改，不挡通过，不用提异议"

    # 同一处已经有一条异议在等：定了以后同一处的行一并算，不重复问。
    for row in rows:
        if int(row["id"]) == fid or str(row.get("objection_status") or "") not in _PENDING:
            continue
        if plan_text.same_place(row.get("locator"), finding.get("locator")):
            return f"同一处已经有一条异议在等（问题 F{int(row['id'])}，{row['objection_status']}），定了以后这一条一并算"

    return None


def file_objections(
    service: Any,
    items: Sequence[tuple[int, str]],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """登记异议并直接交使用者定（`plan-review object`）。items 是（问题 ID, 理由全文）。

    同一次提的几条合成一份询问（超长自动拆批），每条直接写入「待使用者定」，不派复核模型，
    也不改这一轮的状态和轮次。第 2 部分的问题一律不收。
    """
    db = service.db
    ts = time.time() if now is None else float(now)
    refused: list[dict[str, Any]] = []
    accepted: list[dict[str, Any]] = []
    rule_book_check, get_book = _rule_book_check(service)
    seen: set[int] = set()
    for raw_id, reason in items:
        fid = int(raw_id)
        if fid in seen:
            continue
        seen.add(fid)
        finding = _load_finding(db, fid)
        if finding is None:
            refused.append({"finding_id": fid, "reason": "没有这条问题"})
            continue
        plain, full = _split_reason(reason)
        why = rule_book_check(finding) or _refusal(service, finding, plain)
        if why:
            refused.append({"finding_id": fid, "reason": why})
            continue
        accepted.append({"finding": finding, "reason": full, "plain": plain})

    batch: list[dict[str, Any]] = []
    with db.immediate() as conn:
        for entry in accepted:
            finding = entry["finding"]
            fid = int(finding["id"])
            waiting = conn.execute(
                "SELECT status FROM plan_objections WHERE finding_id=? AND status IN (?, ?)", (fid, *_PENDING)
            ).fetchone()
            if waiting is not None:
                refused.append({"finding_id": fid, "reason": f"这条问题已经有一条异议在等（{waiting['status']}）"})
                continue
            cur = conn.execute(
                "INSERT INTO plan_objections(finding_id, status, author_reason, author_plain, plan_part, "
                "review_model, review_verdict, recheck_state, decision_binding, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?)",
                (
                    fid,
                    pr.OBJECTION_STATUS_TO_USER,
                    entry["reason"],
                    entry["plain"],
                    int(finding["plan_part"]),
                    pl.BINDING_TEXT,
                    ts,
                    ts,
                ),
            )
            # 4.9 的表：这条意见「交使用者」。
            conn.execute(
                "UPDATE plan_findings SET status=?, updated_at=? WHERE id=?",
                (ps.FINDING_STATUS_TO_USER, ts, fid),
            )
            batch.append({**entry, "objection_id": int(cur.lastrowid or 0)})

    filed = [
        {
            "finding_id": int(entry["finding"]["id"]),
            "objection_id": int(entry["objection_id"]),
            "plan_part": int(entry["finding"]["plan_part"]),
            "status": pr.OBJECTION_STATUS_TO_USER,
        }
        for entry in batch
    ]
    notices: list[str] = []
    if batch:
        book = get_book()
        entries = {int(entry["objection_id"]): entry for entry in batch}
        to_user = [int(entry["objection_id"]) for entry in batch]
        for (_root, rel), oids in _by_plan(entries, to_user).items():
            for batch_oids, body in _ask_batches(db, rel, oids, book=book):
                notice_id = db.add_plan_notice(NOTICE_ASK, body, now=ts)
                with db.immediate() as conn:
                    for oid in batch_oids:
                        conn.execute(
                            "UPDATE plan_objections SET notice_id=?, asked_at=? WHERE id=?", (notice_id, ts, oid)
                        )
                notices.append(body)

    return {"filed": filed, "notice": "\n\n".join(notices) if notices else None, "refused": refused}


def _by_plan(entries: Mapping[int, Mapping[str, Any]], oids: Sequence[int]) -> dict[tuple[str, str], list[int]]:
    grouped: dict[tuple[str, str], list[int]] = {}
    for oid in oids:
        finding = entries[oid]["finding"]
        grouped.setdefault((str(finding["plan_repo_root"]), str(finding["plan_rel_path"])), []).append(oid)
    return grouped


_OBJECTION_SQL = (
    "SELECT o.id AS objection_id, o.status AS status, o.author_reason, o.author_plain, o.plan_part AS obj_part, "
    "o.rule_gap_flag, o.user_decision, o.counted_side, o.rule_change, o.rule_change_text, "
    "o.rule_effective_from, o.decision_binding AS obj_binding, o.reported_at, o.notice_id, o.asked_at, "
    "o.created_at AS objected_at, f.id AS finding_id, f.review_id, f.source, f.kind, f.rule_id, f.rule_quote, "
    "f.plan_quote, f.missing_content, f.reason, f.detail_json, f.locator, f.status AS finding_status, "
    "r.plan_repo_root, r.plan_rel_path, r.plan_part "
    "FROM plan_objections o JOIN plan_findings f ON f.id=o.finding_id JOIN plan_reviews r ON r.id=f.review_id "
)


def _objection_rows(db: Any, oids: Sequence[int]) -> list[dict[str, Any]]:
    if not oids:
        return []
    marks = ",".join("?" for _ in oids)
    with db.readonly() as conn:
        rows = conn.execute(
            _OBJECTION_SQL + f"WHERE o.id IN ({marks}) ORDER BY o.id", tuple(int(o) for o in oids)
        ).fetchall()
    return [dict(row) for row in rows]


ASK_HEAD = (
    "每条只有两个结论，请明确选一边：作者对（这一条不用改）或审核对（这一条要改）。\n"
    "如果看出规则没管到或没写清，请同时说明一下（只作标记，不决定这一条算谁对；规则库另走流程补或改）。"
)


def _ask_block(row: Mapping[str, Any], book: Any) -> str:
    """询问里的一条：带问题 ID，作者和审核方各一句大白话，再带原判和作者理由。"""
    void = void_rule_note(book, row.get("rule_id"))
    return "\n".join(
        [
            f"【问题 F{int(row['finding_id'])}】",
            f"- 审核方：{reviewer_plain(row)}",
            f"- 作者：{row.get('author_plain') or ''}",
            f"- 原判：{original_statement(row)}",
            f"- 作者的理由：{_one_line(row.get('author_reason'))}",
            *([f"- 注意：{void}，上面引的是审核当时的规则正文。"] if void else []),
        ]
    )


def _ask_text(db: Any, rel: str, oids: Sequence[int], *, again: str = "", book: Any = None) -> str:
    """交使用者的询问，几条合成一份。"""
    rows = _objection_rows(db, oids)
    head = f"{rel} 第 1 部分有 {len(rows)} 条异议要请使用者定。\n{ASK_HEAD}" + (f"\n{again}" if again else "")
    return "\n\n".join([head, *(_ask_block(row, book) for row in rows)])


def _ask_batches(db: Any, rel: str, oids: Sequence[int], *, book: Any = None) -> list[tuple[list[int], str]]:
    """一次询问拆成几条通知：（这一条里的异议 ID, 正文）。放得下就只有一条，和 _ask_text 一样。

    单独一条异议就超长的自成一条，由 hook 截断并指到看全文的命令。
    """
    whole = _ask_text(db, rel, oids, book=book)
    rows = _objection_rows(db, oids)
    if len(whole) <= ASK_MAX_CHARS or len(rows) < 2:
        return [([int(oid) for oid in oids], whole)]

    def head(index: int, total: int, size: int) -> str:
        return (
            f"{rel} 第 1 部分有 {len(rows)} 条异议要请使用者定，分成几条通知问，"
            f"这是第 {index}/{total} 批，有 {size} 条。\n{ASK_HEAD}"
        )

    # 批数、第几批、每批几条都不会比总条数大，按总条数量抬头，拆完一定放得下。
    room = ASK_MAX_CHARS - len(head(len(rows), len(rows), len(rows)))
    batches: list[tuple[list[int], list[str]]] = []
    used = 0
    for row in rows:
        block = "\n\n" + _ask_block(row, book)
        if not batches or used + len(block) > room:
            batches.append(([], []))
            used = 0
        batches[-1][0].append(int(row["objection_id"]))
        batches[-1][1].append(block)
        used += len(block)
    return [
        (ids, head(index, len(batches), len(ids)) + "".join(blocks))
        for index, (ids, blocks) in enumerate(batches, 1)
    ]


# --------------------------------------------------------------------------
# 查看待定的异议（`plan-review status` 用；只读）
# --------------------------------------------------------------------------


def pending_objections_conn(
    conn: Any, plan_repo_root: str | None = None, plan_rel_path: str | None = None
) -> list[dict[str, Any]]:
    """还没定的异议（待使用者定，兼容旧库遗留的待核对）。旧库没有 T13 的列时返回空表，不改库。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(plan_objections)").fetchall()}
    if "author_plain" not in cols:
        return []
    sql = _OBJECTION_SQL + "WHERE o.status IN (?, ?)"
    params: list[Any] = list(_PENDING)
    if plan_repo_root is not None:
        sql += " AND r.plan_repo_root=?"
        params.append(str(plan_repo_root))
    if plan_rel_path is not None:
        sql += " AND r.plan_rel_path=?"
        params.append(str(plan_rel_path))
    return [dict(row) for row in conn.execute(sql + " ORDER BY o.id", tuple(params)).fetchall()]


def pending_objections(
    db: Any, plan_repo_root: str | None = None, plan_rel_path: str | None = None
) -> list[dict[str, Any]]:
    with db.readonly() as conn:
        return pending_objections_conn(conn, plan_repo_root, plan_rel_path)


def format_pending(rows: Sequence[Mapping[str, Any]]) -> str:
    """待定异议的清单，一条一行。对「待使用者定」与升级前遗留的「待核对」统一提示直接定案。"""
    lines: list[str] = []
    for row in rows:
        head = f"  问题 F{int(row['finding_id'])}｜{row['plan_rel_path']} 第 {row['plan_part']} 部分｜{row['status']}"
        lines.append(f"{head}｜等使用者定（可用 plan-review decide 登记）")
    if lines:
        lines.insert(0, f"还没定的异议 {len(lines)} 条：")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 登记使用者的决定（全仓唯一写库入口）
# --------------------------------------------------------------------------


def mark_needs_reconfirm(
    db: Any,
    rule_id: int,
    *,
    exclude_finding_id: int | None = None,
    exclude_notice_id: int | None = None,
    exclude_ask: tuple[str, str, float] | None = None,
) -> int:
    """这一号规则的意思可能变了：以前认规则意思的已定、已放行，标成要重新确认。

    同一次询问里一起定的那几条不标（它们就是这次定的）：通知是同一条的，或者
    exclude_ask（计划所在的仓、计划路径、询问时刻）对得上的——一次询问拆成几条通知时，
    各条的询问时刻一样；带上计划是免得别的计划碰巧同一时刻也被当成同一次。返回标了几条。
    """
    ask_root, ask_rel, asked_at = exclude_ask or (None, None, None)
    with db.immediate() as conn:
        cur = conn.execute(
            "UPDATE plan_findings SET needs_reconfirm=1, updated_at=? WHERE rule_id=? AND binding=? "
            "AND status IN (?, ?) AND id<>? AND id NOT IN ("
            "SELECT o.finding_id FROM plan_objections o JOIN plan_findings f ON f.id=o.finding_id "
            "JOIN plan_reviews r ON r.id=f.review_id "
            "WHERE o.notice_id=? OR (o.asked_at=? AND r.plan_repo_root=? AND r.plan_rel_path=?))",
            (
                time.time(),
                int(rule_id),
                pl.BINDING_MEANING,
                ps.FINDING_STATUS_SETTLED,
                ps.FINDING_STATUS_WAIVED,
                int(exclude_finding_id or 0),
                exclude_notice_id,
                asked_at,
                ask_root,
                ask_rel,
            ),
        )
        return int(cur.rowcount or 0)


def record_decided_char_count(
    service_or_db: Any,
    finding: Mapping[str, Any],
    *,
    settings: Any = None,
) -> int | None:
    """字数超过一页的那一条定了或者放行时，记下当时的字数：以后字数超过这个数就不再算已定。

    接受 BrokerService 或 BrokerDB；finding 里如果缺 submitted_path 等审核列，自动按 review_id 补查。
    """
    if not str(finding.get("locator") or "").startswith(OVER_LIMIT_PREFIX):
        return None
    db = service_or_db.db if hasattr(service_or_db, "db") else service_or_db
    submitted_path = finding.get("submitted_path")
    root = finding.get("plan_repo_root")
    rel = finding.get("plan_rel_path")
    if (not submitted_path or not root or not rel) and finding.get("review_id") is not None:
        review = ptr._review_row(db, int(finding["review_id"])) or {}
        submitted_path = submitted_path or review.get("submitted_path")
        root = root or review.get("plan_repo_root")
        rel = rel or review.get("plan_rel_path")
    if not submitted_path or not root or not rel:
        return None
    try:
        cfg = settings if settings is not None else service_or_db.plan_review_settings()
        limit = int(cfg.part1_char_limit)
    except Exception:
        limit = plan_text.PART1_CHAR_LIMIT
    try:
        text = Path(str(submitted_path)).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    count = int(plan_text.evaluate_part1(text, limit=limit).count)
    with db.immediate() as conn:
        rows = conn.execute(
            "SELECT f.id, f.detail_json FROM plan_findings f JOIN plan_reviews r ON r.id=f.review_id "
            "WHERE r.plan_repo_root=? AND r.plan_rel_path=? AND f.locator=? AND f.status IN (?, ?)",
            (
                str(root),
                str(rel),
                str(finding["locator"]),
                ps.FINDING_STATUS_SETTLED,
                ps.FINDING_STATUS_WAIVED,
            ),
        ).fetchall()
        for row in rows:
            detail = _detail(dict(row))
            detail["decided_char_count"] = count
            conn.execute(
                "UPDATE plan_findings SET detail_json=? WHERE id=?",
                (json.dumps(detail, ensure_ascii=False), int(row["id"])),
            )
    return count


class _AlreadyDecidedError(RuntimeError):
    """这条异议刚被别处定过了，不再重复登记。"""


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
    binding: str = pl.BINDING_TEXT,
    rule_body_hash: str | None = None,
    quote_id: int | None = None,
    decision_quote: str | None = None,
    check_model: str | None = None,
    check_result: str = "程序查过",
    rule_note: str = "",
    now: float | None = None,
    service: Any = None,
    settings: Any = None,
    require_to_user: bool = False,
    insert_quote: Callable[[Any], int] | None = None,
) -> list[int]:
    """全仓唯一一处把使用者对异议的决定写进库（一个事务）：更新异议、结算意见、标同一处。

    返回一并标成已定的问题 ID（审核一边时返回空列表）。
    取值只收 plan_lanes 的常量：user_decision 是 USER_DECISION_*；counted_side 只在
    「规则没管到或没写清」时填 COUNTED_SIDE_*；binding 是 BINDING_*。rule_note 是这一号规则
    已作废时要写进记录的那句话。require_to_user=True 时兼容接收「待使用者定」与升级前遗留
    的「待核对」行。提供 ``insert_quote`` 时，在同一个写事务里写入 ``user_quotes`` 原话行；
    若决定没写成（如异议已被别处定过），整笔事务一起回滚，不留下孤立原话行。
    """
    if user_decision not in USER_DECISIONS:
        raise ValueError(f"认不出的使用者决定：{user_decision}")
    if user_decision == pl.USER_DECISION_RULE_GAP and counted_side not in COUNTED_SIDES:
        raise ValueError("规则没管到或没写清要写明这次按哪边算")
    if binding not in (pl.BINDING_TEXT, pl.BINDING_MEANING):
        raise ValueError(f"认不出的绑定方式：{binding}")
    ts = time.time() if now is None else float(now)
    gap = user_decision == pl.USER_DECISION_RULE_GAP
    author_side = user_decision == pl.USER_DECISION_AUTHOR or (gap and counted_side == pl.COUNTED_SIDE_AUTHOR)
    marked: list[int] = []
    finding_row: dict[str, Any] | None = None
    obj_notice_id: int | None = None
    obj_asked_at: float | None = None
    with db.immediate() as conn:
        if insert_quote is not None and quote_id is None:
            quote_id = int(insert_quote(conn))
        found = conn.execute(_FINDING_SQL + "WHERE f.id=?", (int(finding_id),)).fetchone()
        if found is not None:
            finding_row = dict(found)
        obj_row = conn.execute(
            "SELECT notice_id, asked_at FROM plan_objections WHERE id=?", (int(objection_id),)
        ).fetchone()
        if obj_row is not None and obj_row["notice_id"] is not None:
            obj_notice_id = int(obj_row["notice_id"])
        if obj_row is not None and obj_row["asked_at"] is not None:
            obj_asked_at = float(obj_row["asked_at"])
        where_sql = "WHERE id=? AND status IN (?, ?)" if require_to_user else "WHERE id=?"
        where_params: tuple[Any, ...] = (
            (int(objection_id), pr.OBJECTION_STATUS_TO_USER, pr.OBJECTION_STATUS_PENDING)
            if require_to_user
            else (int(objection_id),)
        )
        cur = conn.execute(
            "UPDATE plan_objections SET status=?, user_decision=?, counted_side=?, rule_gap_flag=?, "
            "rule_change=?, rule_change_text=?, rule_effective_from=?, decision_binding=?, "
            "user_quote_id=COALESCE(?, user_quote_id), decision_quote=COALESCE(?, decision_quote), "
            f"updated_at=? {where_sql}",
            (
                pr.OBJECTION_STATUS_SETTLED,
                user_decision,
                counted_side if gap else None,
                1 if gap else 0,
                (str(rule_change) or None) if gap else None,
                (str(rule_change_text) or None) if gap else None,
                (str(rule_effective_from) or None) if gap else None,
                binding,
                quote_id,
                pl.redact_credentials(str(decision_quote)).strip() if decision_quote else None,
                ts,
                *where_params,
            ),
        )
        if require_to_user and int(cur.rowcount or 0) != 1:
            raise _AlreadyDecidedError("这条异议刚被别处定过了，不重复登记")
        if author_side:
            marked = ptr.mark_same_place_in(
                conn, int(finding_id), ps.FINDING_STATUS_SETTLED, binding=binding, rule_body_hash=rule_body_hash, now=ts
            )
        else:
            conn.execute(
                "UPDATE plan_findings SET status=?, updated_at=? WHERE id=?",
                (ps.FINDING_STATUS_OPEN, ts, int(finding_id)),
            )
        if rule_note:
            note_void_rule_in(conn, int(finding_id), rule_note)
        if quote_id is not None:
            conn.execute(
                "UPDATE user_quotes SET check_model=?, check_result=?, binding=?, rule_body_hash=? WHERE id=?",
                (check_model, check_result, binding, rule_body_hash, int(quote_id)),
            )
    if author_side and finding_row is not None:
        record_decided_char_count(service if service is not None else db, finding_row, settings=settings)
    if (
        gap
        and str(rule_change or "") == RULE_CHANGE_REWRITE
        and finding_row is not None
        and finding_row.get("rule_id") is not None
    ):
        mark_needs_reconfirm(
            db,
            int(finding_row["rule_id"]),
            exclude_finding_id=int(finding_id),
            exclude_notice_id=obj_notice_id,
            exclude_ask=(
                (str(finding_row["plan_repo_root"]), str(finding_row["plan_rel_path"]), obj_asked_at)
                if obj_asked_at is not None
                else None
            ),
        )
    return marked
