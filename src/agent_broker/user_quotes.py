"""使用者原话：在主对话记录里查、存、交给作者以外的一方核对，然后放行、登记或者定异议（计划 4.10，T14）。

三个命令共用这里的同一个判断：
- waive（放行某条违反）：程序查 + 模型核对，两关都过才放行。
- decide（使用者对待使用者定的异议表态）：程序查两点，再由核对模型读出选哪一边。
- continue（到轮次上限后加一轮）：只做程序查的两点。

两条底线：
1. 作者自己写一句「使用者已同意」不算原话。只收记录上有肯定标记、证明是使用者亲手输入的消息；
   没有标记、标记认不出、来源不在表里的一律不收。核对拿不准、没跑成、对不上，都不放行。
2. 凭证样式的内容不进库、不进任务书、不进通知：存原话和取前后文之前先过 clean_text
   （就是 plan_lanes.redact_credentials，全仓只有那一处管凭证样式）。

和别的步骤怎么接（这里不另写一套口径）：
- 挡不挡通过只由 T12 照 4.9 的表判（plan_triple.judge_review / rejudge_latest_round）。这里只写状态，
  要不要调重算先问 plan_triple.rejudge_ready。
- 「同一处」只有 plan_text.same_place 一套；一并标同一处的行用 plan_triple.mark_same_place_in。
- 结论还算不算数（规则正文改没改）只有 plan_text.decision_binding_holds 一套，读 plan_findings 上的绑定。
- 核对模型从使用者定的能用名单里挑（plan_exam.passed_models_by_lane 读的就是这份名单），不看题库成绩和考期；
  不挑作者那个家族，也永远不挑 Fable。
- 使用者决定、按哪边算、绑定方式的取值都用 plan_lanes 的常量。

新审核的开关关着的时候，这三个命令都不适用，库里一个字不写。
这里不加锁：写库只用 db.immediate() 的事务，「一条消息只给一份计划」靠 quote_plan_links 的唯一键。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from agent_broker import plan_exam
from agent_broker import plan_lanes as pl
from agent_broker import plan_objection as po
from agent_broker import plan_review as pr
from agent_broker import plan_text as pt
from agent_broker import plan_triple
from agent_broker.db import query_latest_plan_review_for_plan
from agent_broker.plan_submission import (
    FINDING_STATUS_OPEN,
    FINDING_STATUS_SETTLED,
    FINDING_STATUS_TO_USER,
    FINDING_STATUS_WAIVED,
    NOTICE_KIND_ROUND_CAP,
    notice_tag_plan,
    round_cap_threshold,
)
from agent_broker.router import canonical_model_family

# 来源（4.10 的表）：只有这两种记录里有「使用者亲手输入」的肯定标记。
SOURCE_CLAUDE = "claude"
SOURCE_CODEX = "codex"

# user_quotes.purpose 的取值（4.3）。
PURPOSE_WAIVE = "waive"
PURPOSE_CONTINUE = "continue"
PURPOSE_DECIDE = "decide"

# 绑定方式（4.10）：默认绑规则正文指纹；使用者写明「认的是规则的意思」的记 meaning。
# 取值和 plan_findings.binding 是同一套常量。
BINDING_TEXT = pl.BINDING_TEXT
BINDING_MEANING = pl.BINDING_MEANING

# user_quotes.check_result 的取值。
CHECK_PENDING = "待核对"
CHECK_PASSED = "核对通过"
CHECK_FAILED = "核对没通过"
CHECK_OTHER_PLAN = "这条消息已经给了别的计划"
CHECK_PROGRAM_ONLY = "程序查过"

# 命令的结果。
OUTCOME_RELEASED = "released"  # waive：放行了
OUTCOME_REGISTERED = "registered"  # continue：登记了
OUTCOME_DECIDED = "decided"  # decide：定了
OUTCOME_SAVED = "saved_pending_check"  # decide：使用者已回答，等模型核对
OUTCOME_TO_USER = "to_user"  # 没成，转交使用者当面确认
OUTCOME_REFUSED = "refused"  # 这条命令在这里不适用

# 使用者决定的三种取值（4.10），和「规则没管到」时这次按哪边算：库里存的就是 T12 判定读的那一套常量。
DECISION_REVIEWER = pl.USER_DECISION_REVIEWER
DECISION_AUTHOR = pl.USER_DECISION_AUTHOR
DECISION_RULE_GAP = pl.USER_DECISION_RULE_GAP
COUNTED_SIDE_AUTHOR = pl.COUNTED_SIDE_AUTHOR
COUNTED_SIDE_REVIEWER = pl.COUNTED_SIDE_REVIEWER

# 核对模型回答里用的字眼（DECIDE_CHECK 的 side / this_time），不进库。
SIDE_AUTHOR = "author"
SIDE_REVIEWER = "reviewer"
SIDE_RULE_GAP = "rule_gap"
_COUNTED_SIDE_OF = {SIDE_AUTHOR: COUNTED_SIDE_AUTHOR, SIDE_REVIEWER: COUNTED_SIDE_REVIEWER}

# plan_notices.kind：到上限的询问（由 plan_submission 统一定义并在此转出）、异议的询问、没成之后转交使用者的说明。
NOTICE_KIND_DECIDE_ASK = "plan_decide_ask"
NOTICE_KIND_TO_USER = "plan_quote_to_user"

# 核对子任务的路名（runner 按 review_lane 发任务书）。
LANE_QUOTE_CHECK = "quote_check"

TYPED_REPLY_HINT = (
    "请使用者在 Claude 主对话里直接打字回答；在提问框里点选或填写、贴进来的文字都不算原话。"
    "答了以后再登记：异议表态用 plan-review decide --finding <问题 ID>，"
    "到上限加一轮用 plan-review continue，放行某一条用 plan-review waive。"
)

# 纯粹的笼统同意（归一化后等于清单里的某一条）直接不放行。
_GENERIC_CONSENTS = frozenset(
    pl.norm(item)
    for item in (
        "同意", "我同意", "可以", "可以的", "好", "好的", "行", "就这样", "就這樣", "没问题", "沒問題",
        "我同意你的决定", "我同意你的決定", "同意你的决定", "同意你的決定", "照你说的办", "照你說的辦",
        "你决定", "你決定", "你定", "都行", "ok", "okay", "yes", "agree", "agreed", "lgtm",
    )
)

# 包裹内容：粘贴块、系统塞进来的提醒和命令输出。只在去掉它们之后剩下的文字里找原话。
_WRAPPER_TAGS = (
    "pasted_content", "ADDITIONAL_METADATA", "system-reminder", "task-notification",
    "local-command-stdout", "local-command-stderr", "local-command-caveat",
    "command-name", "command-message", "command-args", "user-prompt-submit-hook",
    "bash-input", "bash-stdout", "bash-stderr",
)
_WRAPPER_RES = tuple(
    re.compile(r"<%s\b[^>]*>.*?</%s\b[^>]*>" % (re.escape(tag), re.escape(tag)), re.DOTALL | re.IGNORECASE)
    for tag in _WRAPPER_TAGS
)
_WRAPPER_OPEN_RES = tuple(
    re.compile(r"<%s\b[^>]*>.*\Z" % re.escape(tag), re.DOTALL | re.IGNORECASE) for tag in _WRAPPER_TAGS
)

_CONTEXT_EACH_SIDE = 3  # 前后各 3 条消息（4.10）
_CONTEXT_CHARS = 600  # 前后文每条最多留这么多字
_RUNNING_TURN_STATUSES = ("running", "starting", "cancelling")


def clean_text(text: str) -> str:
    """滤掉凭证样式的内容（4.10）。存库、进任务书、进通知之前都先过这一道。

    样式只在 plan_lanes.redact_credentials 一处管，这里不另加。
    """
    return pl.redact_credentials(str(text or ""))


def strip_wrapped(text: str) -> str:
    """去掉粘贴块和系统包裹的内容；整条都是粘贴的，剩下的就是空的。"""
    out = str(text or "")
    for pattern in _WRAPPER_RES:
        out = pattern.sub(" ", out)
    for pattern in _WRAPPER_OPEN_RES:  # 只有开头没有结尾的：后面的都不要
        out = pattern.sub(" ", out)
    return out.strip()


def is_generic_consent(quote: str) -> bool:
    """是不是纯粹的笼统同意（「同意」「可以」「就这样」「我同意你的决定」这类固定清单）。"""
    normalized = pl.norm(quote)
    return not normalized or normalized in _GENERIC_CONSENTS


# ---------------------------------------------------------------------------
# 读对话记录：怎样算使用者亲手输入（三个命令共用）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QuoteSources:
    """去哪里找对话记录。agy、MiniMax 和别的来源没有肯定标记，这里根本没有它们的位置。"""

    claude_dir: Path | None = None
    codex_dir: Path | None = None

    @classmethod
    def default(cls) -> "QuoteSources":
        home = Path.home()
        return cls(claude_dir=home / ".claude" / "projects", codex_dir=home / ".codex" / "sessions")


@dataclass(frozen=True)
class Entry:
    """对话记录里的一条消息。accepted 为真才算使用者亲手输入。"""

    source: str
    source_file: str
    session_id: str
    message_id: str
    ts: float | None
    role: str  # user（收下的使用者输入）/ assistant / other
    text: str
    accepted: bool


@dataclass(frozen=True)
class QuoteMatch:
    """程序查到的一条原话。context 已经滤过凭证。"""

    source: str
    source_file: str
    session_id: str
    message_id: str
    ts: float | None
    context: str


def _parse_ts(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) / 1000.0 if value > 1e11 else float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _iter_json_lines(path: Path, marker: str | None = None) -> Iterator[tuple[int, dict[str, Any]]]:
    """一行一条 JSON。给了 marker 时，第一行之后不含它的行不解析（只为了快：没有肯定标记的行本来就不收）。"""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line_no, line in enumerate(fh, start=1):
                if marker is not None and line_no > 1 and marker not in line:
                    continue
                line = line.strip()
                if not line or line[0] != "{":
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    yield line_no, rec
    except OSError:
        return


def _content_text(content: Any, kinds: Sequence[str]) -> tuple[str, bool]:
    """消息正文里的文字；第二个值说明里面有没有工具返回。"""
    if isinstance(content, str):
        return content, False
    parts: list[str] = []
    has_tool = False
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or "")
            if kind in ("tool_result", "tool_use"):
                has_tool = True
            elif kind in kinds and isinstance(item.get("text"), str):
                parts.append(item["text"])
    return "\n".join(parts), has_tool


def claude_record_is_user_typed(rec: Mapping[str, Any]) -> bool:
    """Claude 普通使用者记录是不是使用者亲手打的字（4.10 的表）。

    只认自己的 origin.kind 是 human 的；没有 origin 的（程序启动的、压缩摘要、工具返回、
    提问框的回答）、kind 是别的值的、按键接受的 AI 建议、isMeta、子代理支线都不收。
    """
    origin = rec.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != "human":
        return False
    if rec.get("promptSource") == "suggestion_accepted":
        return False
    if rec.get("isMeta") or rec.get("isCompactSummary") or rec.get("isSidechain"):
        return False
    return "toolUseResult" not in rec


def _read_claude(path: Path, excluded: frozenset[str], marker: str | None = None) -> list[Entry]:
    entries: list[Entry] = []
    for line_no, rec in _iter_json_lines(path, marker):
        kind = rec.get("type")
        session = str(rec.get("sessionId") or rec.get("session_id") or "")
        message_id = str(rec.get("uuid") or f"{path.name}:{line_no}")
        ts = _parse_ts(rec.get("timestamp"))
        in_scope = session not in excluded
        if kind == "user":
            message = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            text, has_tool = _content_text(message.get("content"), ("text",))
            accepted = in_scope and not has_tool and claude_record_is_user_typed(rec)
            text = strip_wrapped(text) if accepted else text
            if text.strip():
                entries.append(
                    Entry(SOURCE_CLAUDE, str(path), session, message_id, ts, "user" if accepted else "other",
                          text if accepted else text[:_CONTEXT_CHARS], accepted)
                )
        elif kind == "attachment":
            att = rec.get("attachment") if isinstance(rec.get("attachment"), dict) else {}
            if att.get("type") != "queued_command" or not isinstance(att.get("prompt"), str):
                continue
            origin = att.get("origin")
            accepted = (
                in_scope and isinstance(origin, dict) and origin.get("kind") == "human" and not rec.get("isSidechain")
            )
            text = strip_wrapped(att["prompt"]) if accepted else att["prompt"][:_CONTEXT_CHARS]
            if text.strip():
                entries.append(
                    Entry(SOURCE_CLAUDE, str(path), session, message_id, ts, "user" if accepted else "other", text, accepted)
                )
        elif kind == "assistant":
            message = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            text, _has_tool = _content_text(message.get("content"), ("text",))
            if text.strip():
                entries.append(
                    Entry(SOURCE_CLAUDE, str(path), session, message_id, ts, "assistant", text[:_CONTEXT_CHARS], False)
                )
    return entries


def _read_codex(path: Path, excluded: frozenset[str], marker: str | None = None) -> list[Entry]:
    """Codex：只收手开的会话（首行 source 是 vscode 且 originator 是 codex-tui）。

    source 是 exec、缺失或其他值的整份会话都不读。
    """
    entries: list[Entry] = []
    session = ""
    first = True
    for line_no, rec in _iter_json_lines(path, marker):
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        if first:
            first = False
            if rec.get("type") != "session_meta":
                return []
            if payload.get("source") != "vscode" or payload.get("originator") != "codex-tui":
                return []
            session = str(payload.get("id") or path.stem)
            if session in excluded:
                return []
            continue
        if rec.get("type") != "response_item" or payload.get("type") != "message":
            continue
        role = payload.get("role")
        text, _has_tool = _content_text(payload.get("content"), ("input_text", "output_text", "text"))
        if not text.strip():
            continue
        message_id = str(payload.get("id") or f"{session}:{line_no}")
        ts = _parse_ts(rec.get("timestamp"))
        if role == "user":
            meta = payload.get("internal_chat_message_metadata_passthrough")
            kinds = meta.get("content_item_kinds") if isinstance(meta, dict) else None
            accepted = isinstance(kinds, list) and "user.text" in kinds
            body = strip_wrapped(text) if accepted else text[:_CONTEXT_CHARS]
            if body.strip():
                entries.append(
                    Entry(SOURCE_CODEX, str(path), session, message_id, ts, "user" if accepted else "other", body, accepted)
                )
        elif role == "assistant":
            entries.append(Entry(SOURCE_CODEX, str(path), session, message_id, ts, "assistant", text[:_CONTEXT_CHARS], False))
    return entries


def read_transcript(
    source: str, path: Path, excluded_sessions: frozenset[str] = frozenset(), *, marked_only: bool = False
) -> list[Entry]:
    """读一份对话记录。来源不在表里的不去解析，一条也不收。

    marked_only 为真时只解析带肯定标记字样的行（Claude 的 "human"、Codex 的 user.text），
    用来先快速看这份记录里有没有可能命中；判断收不收用的还是同一套判据。
    """
    if source == SOURCE_CLAUDE:
        return _read_claude(Path(path), frozenset(excluded_sessions), '"human"' if marked_only else None)
    if source == SOURCE_CODEX:
        return _read_codex(Path(path), frozenset(excluded_sessions), "user.text" if marked_only else None)
    return []


def iter_transcript_files(sources: QuoteSources, since_ts: float) -> Iterator[tuple[str, Path]]:
    """所有项目目录里、since_ts 以来改动过的记录文件。"""
    for source, root in ((SOURCE_CLAUDE, sources.claude_dir), (SOURCE_CODEX, sources.codex_dir)):
        if root is None or not Path(root).is_dir():
            continue
        for path in sorted(Path(root).rglob("*.jsonl")):
            try:
                if path.is_file() and path.stat().st_mtime >= since_ts:
                    yield source, path
            except OSError:
                continue


def _context(entries: Sequence[Entry], index: int) -> str:
    """这条消息和它前后各 3 条，凭证样式的内容先滤掉。"""
    labels = {"assistant": "AI", "other": "其他（不是使用者亲手输入）"}
    lines: list[str] = []
    lo = max(0, index - _CONTEXT_EACH_SIDE)
    for i in range(lo, min(len(entries), index + _CONTEXT_EACH_SIDE + 1)):
        entry = entries[i]
        label = "使用者" if entry.accepted else labels.get(entry.role, "其他")
        mark = "→ " if i == index else "  "
        body = re.sub(r"\s+", " ", entry.text).strip()[:_CONTEXT_CHARS]
        lines.append(f"{mark}[{label}] {body}")
    return clean_text("\n".join(lines))


def find_quote(
    quote: str,
    *,
    sources: QuoteSources,
    since_ts: float,
    excluded_sessions: frozenset[str] = frozenset(),
    after_ts: float | None = None,
) -> list[QuoteMatch]:
    """在使用者亲手输入的消息里找原话（归一化后要能找到），按时间从早到晚排。

    after_ts 给了的话，只认时间晚于它的消息（decide、continue 比的是询问的产生时间）。
    """
    needle = pl.norm(quote)
    if not needle:
        return []
    found: list[QuoteMatch] = []
    for source, path in iter_transcript_files(sources, since_ts):
        quick = read_transcript(source, path, excluded_sessions, marked_only=True)
        if not any(entry.accepted and needle in pl.norm(entry.text) for entry in quick):
            continue  # 这份记录里没有命中，不用为了取前后文把整份都解析一遍
        entries = read_transcript(source, path, excluded_sessions)
        for index, entry in enumerate(entries):
            if not entry.accepted or needle not in pl.norm(entry.text):
                continue
            if after_ts is not None and (entry.ts is None or entry.ts <= after_ts):
                continue
            found.append(
                QuoteMatch(entry.source, entry.source_file, entry.session_id, entry.message_id, entry.ts,
                           _context(entries, index))
            )
    found.sort(key=lambda m: (m.ts or 0.0, m.source_file, m.message_id))
    return found


# ---------------------------------------------------------------------------
# 核对模型（作者以外的一方）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CheckRequest:
    """交给核对模型的一次核对。"""

    kind: str  # waive / decide
    brief: str
    worker_id: str
    model: str
    model_family: str
    finding_id: int
    review_id: int
    parent_task_id: str
    parent_turn_id: int


@dataclass(frozen=True)
class CheckReply:
    """核对模型的回答。ran 为假表示没跑成（额度、登录、异常退出）。"""

    ran: bool
    text: str = ""
    error: str = ""


@dataclass(frozen=True)
class QuoteEnv:
    """三个命令共用的环境。测试里换成临时目录和假的 worker。"""

    sources: QuoteSources
    lookback_days: int = 30
    excluded_sessions: frozenset[str] = frozenset()
    workers: Mapping[str, str] = field(default_factory=dict)  # worker 名 → 模型
    author_family: str | None = None
    run_check: Callable[[CheckRequest], CheckReply] | None = None
    # 规则编号 → 带 body、body_hash 的规则；规则库读得全而查不到，就是这一号作废了。
    rule_lookup: Callable[[int], Any] | None = None
    rule_problem: str = ""  # 规则库读不到、只读到一部分时的原因；带规则编号的问题这时不放行、不登记
    # 重算最新一轮的入口：线上是 plan_triple.rejudge_latest_round（build_env 接好），挡不挡由它照表判。
    rejudge: Callable[..., Any] | None = None
    # 真正把使用者的决定写进库的那一下；不给就用本模块的 record_user_decision。T13 并入后可以换成它的。
    record_decision: Callable[..., Any] | None = None
    # plan_review.yaml 的设置：挑核对模型时原样传给 plan_exam；能用名单不看它，里面的误判限度不影响挑谁。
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
            "marked_finding_ids": list(self.marked_finding_ids),
            "rejudge": self.rejudge,
        }


def pick_checker(
    conn: sqlite3.Connection, workers: Mapping[str, str], *, author_family: str | None, settings: Any = None
) -> tuple[str, str, str] | None:
    """挑一个核对模型：在使用者定的能用名单里、不是作者那个家族、永远不是 Fable。排不出就返回 None。

    没有给 author_family 时一律不挑，守死「核对的是作者以外的一方」。
    """
    author = str(author_family or "").strip()
    if not author:
        return None
    passed = set(plan_exam.passed_models_by_lane(conn, settings).get("adversary") or [])
    authors = {author, canonical_model_family(author)}
    for worker_id in sorted(workers):
        model = str(workers[worker_id] or "")
        family = canonical_model_family(model)
        if (model not in passed and family not in passed) or "fable" in model.lower() or "fable" in family.lower():
            continue
        if family in authors or model in authors:
            continue
        return worker_id, model, family
    return None


def parse_check_line(text: str, prefix: str) -> dict[str, Any] | None:
    """回答里最后一行 `<prefix> {…}`。没有、解析不了都返回 None。"""
    parsed: dict[str, Any] | None = None
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line.startswith(prefix):
            continue
        try:
            value = json.loads(line[len(prefix):].strip())
        except ValueError:
            continue
        if isinstance(value, dict):
            parsed = value
    return parsed


# 四问怎样才放行（前三问答「是」、第 4 问答「否」）和任务书里那句话写在同一处：plan_lanes。
quote_check_passed = pl.quote_check_passed


def build_decide_brief(
    *,
    ask_text: str,
    quote: str,
    context_text: str,
    finding: Mapping[str, Any],
    author_reason: str,
    current_round: int = 0,
) -> str:
    """读使用者回复的任务书（4.10 的 decide）：是不是本人写的；选的是哪一边。"""
    lines = [
        "# 读使用者回复的任务书",
        "",
        "有一条异议在等使用者定。使用者在主对话里答了一句话，你来读这句话对这一条选的是哪一边。",
        "",
        "## 你的资料",
        "- 询问原文：",
        ask_text.strip() or "（没有存下询问原文）",
        f"- 这一条问题（ID {finding.get('id')}）：{str(finding.get('reason') or '').strip() or '（没有说明）'}",
        f"- 审核引的计划原句：{str(finding.get('plan_quote') or '').strip() or '（没有）'}",
        f"- 作者的理由：{author_reason.strip() or '（没有）'}",
        f"- 当前轮次：第 {current_round} 轮（本周期；还没完成过一轮时为 0）",
        f"- 使用者的原话：{quote.strip()}",
        "- 前后文（凭证样式的内容已经略去）：",
        context_text.strip() or "（没有前后文）",
        "",
        "## 回答",
        "1. own：这段话是不是使用者本人写的，不是贴进来的 AI 文字、任务书或者交接稿？是／否／拿不准。",
        "2. side：对这一条问题选的是哪一边？author（作者对）、reviewer（审核对）、"
        "rule_gap（规则没管到或没写清）、unclear（看不出：笼统同意、没答到这一条、说得含糊）。",
        "3. 选 rule_gap 时还要读出三件事：rule_change（规则库怎么改：新号／保持原号改写法）、"
        "this_time（这一条这次按哪边算：author／reviewer），这两件读不出的留空；第三件是规则改动从哪一轮送审起管，"
        "写进 effective_round 和 effective_from，分三种情况：",
        "   - 没说，或者只说「下一轮」：effective_round 填 null，effective_from 留空。",
        "   - 说出了具体是第几轮，或者说「当前轮」「本轮」「这一轮」：effective_round 填那个整数"
        "（当前轮填上面资料里的当前轮次号），effective_from 抄原话。",
        "   - 说了从哪一轮起管，但含糊、读不出是第几轮：effective_round 填 0，effective_from 抄原话。",
        "4. binding：使用者写明「认的是规则的意思」填 meaning，否则填 text。",
        "",
        "只按原话读，不替使用者补意思；拿不准就答 unclear。",
        "",
        "一行 JSON：",
        'DECIDE_CHECK {"own":"是|否|拿不准","side":"author|reviewer|rule_gap|unclear","rule_change":"…",'
        '"this_time":"author|reviewer","effective_round":null,"effective_from":"…",'
        '"binding":"text|meaning","reason":"…"}',
    ]
    return "\n".join(lines)


# 核对模型漏填轮次数字时的兜底：只认写得明明白白的一种说法，别的一律当读不出、再问使用者。
_NEXT_ROUND_RE = re.compile(r"下一?[个個]?[轮輪]")
_CURRENT_ROUND_RE = re.compile(r"(?:当前|當前|本|[这這]一?)[轮輪]")
_NUMBERED_ROUND_RE = re.compile(r"第([0-9]+|[一二两兩三四五六七八九十]+)[轮輪]")
_VAGUE_ROUND_RE = re.compile(r"[不别別非]|下下|[以之][后後]|再[过過]")
_CHINESE_DIGITS = {ch: n for n, chars in enumerate(("", "一", "二两兩", "三", "四", "五", "六", "七", "八", "九")) for ch in chars}


def _round_number(text: str) -> int | None:
    """「3」「三」「十二」「二十」这样的轮次号；写法不对返回 None。"""
    if text.isdigit():
        return int(text)
    tens, ten, ones = text.rpartition("十")
    if len(tens) > 1 or len(ones) > 1 or (not ten and not ones) or "十" in tens:
        return None
    if not ten:
        return _CHINESE_DIGITS.get(ones)
    return _CHINESE_DIGITS.get(tens, 1) * 10 + _CHINESE_DIGITS.get(ones, 0)


def _round_words(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(text or "")))


def parse_effective_round(text: str, current_round: int) -> int | None:
    """从使用者的说法里认出是第几轮；简体、繁体、阿拉伯数字、中文数字都认。认不准返回 None。"""
    words = _round_words(text)
    if _VAGUE_ROUND_RE.search(words):
        return None
    found: set[int | None] = {_round_number(m) for m in _NUMBERED_ROUND_RE.findall(words)}
    if _NEXT_ROUND_RE.search(words):
        found.add(current_round + 1)
    if _CURRENT_ROUND_RE.search(words):
        found.add(current_round)
    return found.pop() if len(found) == 1 else None


def read_effective_round(parsed: Mapping[str, Any], current_round: int) -> tuple[int, str]:
    """规则改动从哪一轮送审起管：（轮次号, 记进库的文字）。读不出是第几轮时轮次号是 0。

    没说、或者只说下一轮的，按下一轮算。主要看核对模型填的 effective_round；它漏填而
    effective_from 有字时，才由 parse_effective_round 兜底。
    """
    raw = parsed.get("effective_round")
    text = str(parsed.get("effective_from") or "").strip()
    if isinstance(raw, str):
        raw = raw.strip()
        if re.fullmatch(r"-?[0-9]+", raw):
            raw = int(raw)
    if raw is None or raw == "":
        number = (parse_effective_round(text, current_round) or 0) if text else current_round + 1
    elif isinstance(raw, int) and not isinstance(raw, bool):
        number = raw
    else:
        number = 0
    only_next = not text or (
        parse_effective_round(text, current_round) == current_round + 1
        and not _NUMBERED_ROUND_RE.search(_round_words(text))
    )
    if number == current_round + 1 and only_next:
        return number, po.next_round_words(current_round)
    return number, text or f"第 {number} 轮送审"


def _run_child_subprocess(service: Any, child_id: str, worker_id: str) -> None:
    env = dict(os.environ)
    env["AGENT_BROKER_CONFIG"] = str(service.config_path)
    env["AGENT_BROKER_STATE_DIR"] = str(service.state_dir)
    subprocess.run(
        [sys.executable, "-m", "agent_broker.cli", "run", child_id, "1", "--worker", worker_id],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        env=env,
        timeout=3600,
        check=False,
    )


def dispatch_check_child(
    service: Any, request: CheckRequest, *, run_child: Callable[[Any, str, str], None] | None = None
) -> CheckReply:
    """真的派一个只读子任务去核对（waive 的原话核对和 decide 的读回复都走这里）。

    子任务挂在那一轮审核任务下面，review_lane 是 quote_check，prompt 就是完整任务书
    （request.brief），runner 原样发出去。它不是三路里的一路：不写 plan_lanes、不写
    plan_lane_turns，所以不进 status 的各路情况和三路的统计，也不影响「三路齐不齐」。
    完整回答从这一轮的输出记录里读回来（和考试同一个读法）。run_child 只给测试换假 worker 用。
    """
    try:
        child_id = service.db.add_check_child(
            request.parent_task_id,
            lane=LANE_QUOTE_CHECK,
            worker_id=request.worker_id,
            prompt=request.brief,
        )
        (run_child or _run_child_subprocess)(service, child_id, request.worker_id)
        result = service.get_result(child_id, 1)
        if str(result.get("status") or "") != "completed":
            return CheckReply(ran=False, error=str(result.get("error_code") or result.get("status") or "failed"))
        text = plan_exam.full_reply_text(service, request.model, result)
    except Exception as exc:  # 没跑成就是没跑成：不放行，由调用方转交使用者
        return CheckReply(ran=False, error=type(exc).__name__)
    return CheckReply(ran=bool(text.strip()), text=text, error="" if text.strip() else "没有回答")


# ---------------------------------------------------------------------------
# 同一处（4.10）
# ---------------------------------------------------------------------------


def finding_place(row: Mapping[str, Any], text: str = "") -> str:
    """一条问题的「同一处」定位串。

    三路写进 plan_findings 的行都带着 locator（T12 用 plan_text.quote_place / missing_place 写的），
    直接用它。没存 locator 的行，照同一套函数现算：有原句的按「规则编号 + 那一句 + 所在的最近
    一级小节标题」，说计划里没写的按「规则编号 + 没写的是什么」。那一句在好几个小节都出现、
    或者哪个小节都对不上，认不准，返回空串（空串和谁都不是同一处）。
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
    """两条问题是不是同一处：把两行各自变成定位串，交给 plan_text.same_place 判。

    怎样算同一处只有 plan_text.same_place 那一套，这里不另写判断；认不准的一律不算同一处，
    放行只对定了的那一处算。
    """
    return pt.same_place(finding_place(a, text_a), finding_place(b, text_b))


# ---------------------------------------------------------------------------
# 库：读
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
    """新审核开着没有。不分新旧计划：开着，所有计划的第 1 部分都走三路（计划 4.2）。"""
    return pr.plan_gate_enabled(conn) and pr.current_scheme(conn) == pr.REVIEW_SCHEME_TRIPLE


def _since_ts(conn: sqlite3.Connection, root: str, rel: str, lookback_days: int, now: float) -> float:
    """计划文件第一次出现（第一次送审）前 lookback_days 天。"""
    first = pr.first_plan_review_row(conn, root, rel)
    start = float(first.get("created_at") or now) if first else now
    return min(start, now) - float(lookback_days) * 86400.0


def _plan_text(review: Mapping[str, Any]) -> str:
    """这一轮看的计划文字：先用这一轮冻结的副本，没有就读现在的文件。"""
    candidates: list[Path] = []
    if review.get("plan_copy_path"):
        candidates.append(Path(str(review["plan_copy_path"])))
    candidates.append(pr.main_checkout_plan_path(str(review["plan_repo_root"]), str(review["plan_rel_path"])))
    for path in candidates:
        try:
            if path.is_file():
                return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return ""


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
    """给使用者写一条询问或说明（plan_notices，用 T8 那一份写入函数）。

    第一行带「问题 #…｜」「计划 … 第 N 部分｜」这样的标记，decide、continue 靠它找到是哪一次询问，
    比的是这条记录的产生时间。正文末尾固定写明要在 Claude 主对话里直接打字回答。
    """
    tags = ""
    if finding_id is not None:
        tags += notice_tag_finding(finding_id)
    if plan_repo_root is not None and plan_rel_path is not None and plan_part is not None:
        tags += notice_tag_plan(plan_repo_root, plan_rel_path, plan_part)
    text = f"[{tags}]\n{clean_text(body).strip()}\n{TYPED_REPLY_HINT}"
    return int(db.add_plan_notice(kind, text, now=now))


def _latest_ask(conn: sqlite3.Connection, kind: str, tag: str) -> dict[str, Any] | None:
    rows = conn.execute("SELECT * FROM plan_notices WHERE kind=? ORDER BY id DESC", (kind,)).fetchall()
    for row in rows:
        if tag in str(row["body"] or ""):
            return dict(row)
    return None


def _quote_row(
    conn: sqlite3.Connection, purpose: str, finding_id: int | None, quote: str | None, *, pending_only: bool = False
) -> dict[str, Any] | None:
    """以前存下的原话（原文件没了也照样用）。"""
    rows = conn.execute(
        "SELECT * FROM user_quotes WHERE purpose=? AND finding_id IS ? AND message_id IS NOT NULL ORDER BY id DESC",
        (purpose, finding_id),
    ).fetchall()
    want = pl.norm(clean_text(quote)) if quote is not None else None
    for row in rows:
        if pending_only and str(row["check_result"] or "") != CHECK_PENDING:
            continue
        if want is None or pl.norm(str(row["quote"] or "")) == want:
            return dict(row)
    return None


# ---------------------------------------------------------------------------
# 库：写
# ---------------------------------------------------------------------------


def _save_quote(
    db: Any,
    *,
    purpose: str,
    review: Mapping[str, Any] | None,
    root: str,
    rel: str,
    part: int,
    finding_id: int | None,
    quote: str,
    match: QuoteMatch,
    check_result: str,
    now: float,
) -> int:
    """把查到的原话、前后文、会话和消息 ID 存进 user_quotes，以后不再依赖原文件。同一条不重复存。"""
    with db.immediate() as conn:
        row = conn.execute(
            "SELECT id FROM user_quotes WHERE purpose=? AND finding_id IS ? AND plan_repo_root=? AND plan_rel_path=?"
            " AND plan_part=? AND source=? AND message_id=? ORDER BY id DESC LIMIT 1",
            (purpose, finding_id, root, rel, int(part), match.source, match.message_id),
        ).fetchone()
        if row is not None:
            return int(row["id"])
        cur = conn.execute(
            "INSERT INTO user_quotes(purpose, plan_repo_root, plan_rel_path, plan_part, finding_id, quote,"
            " source_file, session_id, message_id, quoted_at, context, check_result, created_at, source)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (purpose, root, rel, int(part), finding_id, clean_text(quote).strip(), match.source_file,
             match.session_id, match.message_id, match.ts, clean_text(match.context), check_result, now, match.source),
        )
        return int(cur.lastrowid)


def _set_check(db: Any, quote_id: int, *, model: str | None, result: str, **extra: Any) -> None:
    cols = {"check_model": model, "check_result": result, **extra}
    assignments = ", ".join(f"{name}=?" for name in cols)
    with db.immediate() as conn:
        conn.execute(f"UPDATE user_quotes SET {assignments} WHERE id=?", (*cols.values(), int(quote_id)))


def claim_message(
    conn: sqlite3.Connection, source: str, message_id: str, root: str, rel: str, *, now: float
) -> bool:
    """「消息 → 计划」只认第一次写入：先写，撞键就读回已有的那一行。是同一份计划返回真，别的计划返回假。"""
    conn.execute(
        "INSERT OR IGNORE INTO quote_plan_links(source, message_id, plan_repo_root, plan_rel_path, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (source, message_id, root, rel, now),
    )
    row = conn.execute(
        "SELECT plan_repo_root, plan_rel_path FROM quote_plan_links WHERE source=? AND message_id=?",
        (source, message_id),
    ).fetchone()
    return row is not None and str(row["plan_repo_root"]) == root and str(row["plan_rel_path"]) == rel


def request_rejudge(
    db: Any, env: QuoteEnv, *, root: str, rel: str, part: int, trigger: str, finding_id: int, now: float
) -> dict[str, Any]:
    """放行或者定为作者一边以后，要不要重算最新一轮（4.9 表后第 1 条）。

    这里自己不判任何一条：要不要调只问 plan_triple.rejudge_ready（最新一次送审是三路判过、
    没通过的一轮；这之后没有再送过审；计划文件的指纹没变），那是 T12 重算函数自己用的同一个
    检查。它说可以才调重算入口；「没通过的理由是不是只有表里说挡的那几种」、重算以后通不通过、
    把那一行改成通过，都在入口里照表判（plan_triple.rejudge_latest_round）。
    不重跑三路、不加轮次。入口没接上就不调，结论在下一轮生效。
    """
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
    rule_note: str = "",
    now: float | None = None,
    settings: Any = None,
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
        rule_note=rule_note,
        now=now,
        settings=settings,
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


def _to_user(
    db: Any,
    action: str,
    reason: str,
    *,
    now: float,
    kind: str = NOTICE_KIND_TO_USER,
    root: str,
    rel: str,
    part: int,
    finding_id: int | None = None,
    quote: str = "",
    **fields: Any,
) -> QuoteOutcome:
    """没成：不放行、不登记，写一条 plan_notices 转交使用者当面确认。宁可多问一次，不错放一条。"""
    head = {"waive": "原话放行没成", "decide": "异议还没定下来", "continue": "加一轮还没登记"}[action]
    body = f"{head}：{reason}"
    if quote.strip():
        body += f"\n命令里给的原话：{clean_text(quote).strip()[:300]}"
    notice_id = ask_user(db, kind, body, plan_repo_root=root, plan_rel_path=rel, plan_part=part,
                         finding_id=finding_id, now=now)
    return QuoteOutcome(action=action, outcome=OUTCOME_TO_USER, reason=reason, finding_id=finding_id,
                        notice_id=notice_id, **fields)


def _ask_checker(
    env: QuoteEnv, checker: tuple[str, str, str], *, kind: str, brief: str, finding_id: int, review: Mapping[str, Any]
) -> CheckReply:
    if env.run_check is None:
        return CheckReply(ran=False, error="没有接上核对的通道")
    worker_id, model, family = checker
    request = CheckRequest(
        kind=kind,
        brief=clean_text(brief),
        worker_id=worker_id,
        model=model,
        model_family=family,
        finding_id=int(finding_id),
        review_id=int(review["id"]),
        parent_task_id=str(review["review_task_id"]),
        parent_turn_id=int(review["review_turn_id"]),
    )
    return env.run_check(request)


def _binding_of(quote: str) -> str:
    """使用者写明「认的是规则的意思」才记 meaning，别的都绑规则正文指纹。"""
    normalized = pl.norm(quote)
    return BINDING_MEANING if any(pl.norm(p) in normalized for p in ("认的是规则的意思", "認的是規則的意思")) else BINDING_TEXT


def waive(db: Any, env: QuoteEnv, *, finding_id: int, quote: str) -> QuoteOutcome:
    """plan-review waive：放行某条违反。程序查和模型核对两关都过才放行。"""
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
        since = _since_ts(conn, root, rel, env.lookback_days, now)
        stored = _quote_row(conn, PURPOSE_WAIVE, int(finding_id), quote)
        checker = pick_checker(conn, env.workers, author_family=env.author_family, settings=env.settings)
    if str(finding.get("status") or "") == FINDING_STATUS_WAIVED:
        return _refused(action, "这条已经放行过了", finding_id)
    if not str(env.author_family or "").strip():
        return _refused(action, "原话放行必须提供作者模型家族（--author-family），守住作者以外的一方核对", finding_id)
    refusal = _rule_book_refusal(env, finding)
    if refusal:
        return _refused(action, refusal, finding_id)
    common = {"now": now, "root": root, "rel": rel, "part": part, "finding_id": int(finding_id), "quote": quote}

    # 第一关：程序查。
    if is_generic_consent(quote):
        return _to_user(db, action, "这是一句笼统的同意，没有说到这一条，不放行", **common)
    matches = find_quote(quote, sources=env.sources, since_ts=since, excluded_sessions=env.excluded_sessions)
    if matches:
        match = matches[-1]
        quote_id = _save_quote(db, purpose=PURPOSE_WAIVE, review=review, root=root, rel=rel, part=part,
                               finding_id=int(finding_id), quote=quote, match=match, check_result=CHECK_PENDING, now=now)
    elif stored is not None:
        match = QuoteMatch(str(stored.get("source") or SOURCE_CLAUDE), str(stored.get("source_file") or ""),
                           str(stored.get("session_id") or ""), str(stored["message_id"]), stored.get("quoted_at"),
                           str(stored.get("context") or ""))
        quote_id = int(stored["id"])
    else:
        return _to_user(
            db, action,
            "在 Claude 主对话和手开的 Codex 会话里，使用者亲手输入的消息中找不到这句原话"
            "（在 agy、MiniMax 或别的工具里说的、提问框里答的、贴进来的、AI 转述的都不算）", **common)
    common["quote_id"] = quote_id

    # 第二关：作者以外的一方核对。
    if checker is None:
        _set_check(db, quote_id, model=None, result=CHECK_PENDING)
        return _to_user(db, action, "排不出核对模型（要在使用者定的能用名单里、不是作者那个家族、不是 Fable），不放行",
                        check_result=CHECK_PENDING, **common)
    rule = env.rule_lookup(int(finding["rule_id"])) if env.rule_lookup and finding.get("rule_id") is not None else None
    void = po.void_rule_words(finding["rule_id"]) if finding.get("rule_id") is not None and rule is None else ""
    plan_text = _plan_text(review)
    spot = str(finding.get("plan_quote") or finding.get("missing_content") or finding.get("locator") or "").strip()
    sections = [s for s in pl.quote_sections(plan_text, str(finding.get("plan_quote") or "")) if s]
    brief = pl.build_quote_check_brief(
        pl.ReviewContext(lane=LANE_QUOTE_CHECK, part=part, plan_repo_root=root, plan_title=pl.first_heading(plan_text)),
        quote=clean_text(quote),
        context_text=match.context,
        rule_body=str(getattr(rule, "body", "") or finding.get("rule_quote") or ""),
        plan_title=pl.first_heading(plan_text),
        plan_sections=(
            f"问题 ID {finding_id}（第 {part} 部分）。审核的理由：{str(finding.get('reason') or '').strip() or '（没有）'}\n"
            f"被判违反的那一处：{spot or '（没有）'}\n"
            f"所在小节：{'、'.join(sections) or '（认不出）'}"
        ),
    )
    reply = _ask_checker(env, checker, kind=PURPOSE_WAIVE, brief=brief, finding_id=finding_id, review=review)
    common["check_model"] = checker[1]
    if not reply.ran:
        _set_check(db, quote_id, model=checker[1], result=CHECK_PENDING)
        return _to_user(db, action, f"核对没跑成（{clean_text(reply.error) or '没有回答'}），不放行",
                        check_result=CHECK_PENDING, **common)
    passed, why = quote_check_passed(parse_check_line(reply.text, "QUOTE_CHECK"))
    if not passed:
        _set_check(db, quote_id, model=checker[1], result=CHECK_FAILED)
        return _to_user(db, action, f"核对没通过：{why}，不放行", check_result=CHECK_FAILED, **common)

    # 两关都过：同一个事务里先写「消息 → 计划」，撞键就不放行。
    # 这条和同一处的行一并标成已放行、挂着的待定异议收成已定，用 T12 的同一个函数；
    # 绑定方式和规则正文指纹同时记在 plan_findings（判定读它）和 user_quotes（原话这一栏）上。
    ids: list[int] = []
    binding = _binding_of(quote)
    rule_hash = getattr(rule, "body_hash", None)
    with db.immediate() as conn:
        claimed = claim_message(conn, match.source, match.message_id, root, rel, now=now)
        if claimed:
            ids = plan_triple.mark_same_place_in(
                conn, int(finding_id), FINDING_STATUS_WAIVED, binding=binding, rule_body_hash=rule_hash, now=now
            )
            conn.execute(
                "UPDATE user_quotes SET check_model=?, check_result=?, binding=?, rule_body_hash=? WHERE id=?",
                (checker[1], CHECK_PASSED, binding, rule_hash, quote_id),
            )
            if void:
                po.note_void_rule_in(conn, int(finding_id), void)
    if not claimed:
        _set_check(db, quote_id, model=checker[1], result=CHECK_OTHER_PLAN)
        return _to_user(db, action, "这条消息已经给别的计划放行用过了，一条消息只给一份计划用，不放行",
                        check_result=CHECK_OTHER_PLAN, **common)
    # 放行「字数超过一页」那一条时记下当时的字数，以后超过这个数照样退回（T13 留的接口）。
    po.record_decided_char_count(db, {**review, **finding}, settings=env.settings)
    rejudge = request_rejudge(db, env, root=root, rel=rel, part=part, trigger=PURPOSE_WAIVE,
                              finding_id=int(finding_id), now=now)
    reason = "原话在对话记录里对得上，并且由作者以外的一方核对过说的就是这一条"
    if void:
        reason += "。" + po.void_rule_receipt(void, author_side=True, passed=_rejudge_passed(rejudge))
    return QuoteOutcome(
        action=action, outcome=OUTCOME_RELEASED, released=True,
        reason=reason,
        finding_id=int(finding_id), quote_id=quote_id, check_model=checker[1], check_result=CHECK_PASSED,
        marked_finding_ids=tuple(ids), rejudge=rejudge,
    )


def continue_round(
    db: Any, env: QuoteEnv, *, plan_repo_root: str, plan_rel_path: str, plan_part: int, quote: str
) -> QuoteOutcome:
    """plan-review continue：到轮次上限后加一轮。只做程序查的两点，不放行任何问题，不派模型。"""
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
        asked_at = round_cap_threshold(conn, root, rel, part, fallback_record=record)
        since = _since_ts(conn, root, rel, env.lookback_days, now)
    matches = find_quote(quote, sources=env.sources, since_ts=since, excluded_sessions=env.excluded_sessions,
                         after_ts=asked_at)
    if not matches:
        return _to_user(
            db, action,
            "到上限的询问发出之后，使用者亲手输入的消息里找不到这句话（询问之前说的、AI 转述的、贴进来的都不算）",
            now=now, root=root, rel=rel, part=part, quote=quote)
    quote_id = _save_quote(db, purpose=PURPOSE_CONTINUE, review=None, root=root, rel=rel, part=part, finding_id=None,
                           quote=quote, match=matches[0], check_result=CHECK_PROGRAM_ONLY, now=now)
    return QuoteOutcome(action=action, outcome=OUTCOME_REGISTERED, reason="使用者说继续，已登记，可以再送审一轮",
                        quote_id=quote_id, check_result=CHECK_PROGRAM_ONLY)


def _decide_ask_info(
    conn: sqlite3.Connection, finding_id: int, objection: Mapping[str, Any]
) -> tuple[str, float]:
    """找这条异议最近一次交使用者的询问原文和产生时间（兼容 T13 的 notice_id 和 T14 的 NOTICE_KIND_DECIDE_ASK）。"""
    best_body = ""
    best_at: float | None = None
    notice_id = objection.get("notice_id")
    if notice_id is not None:
        row = conn.execute("SELECT body, created_at FROM plan_notices WHERE id=?", (int(notice_id),)).fetchone()
        if row is not None:
            best_body = str(row["body"] or "")
            best_at = float(row["created_at"] or 0.0)
    if best_at is None and objection.get("asked_at") is not None:
        best_at = float(objection["asked_at"])
    t14_ask = _latest_ask(conn, NOTICE_KIND_DECIDE_ASK, notice_tag_finding(finding_id))
    if t14_ask is not None:
        t14_at = float(t14_ask["created_at"] or 0.0)
        if best_at is None or t14_at >= best_at:
            best_body = str(t14_ask["body"] or "")
            best_at = t14_at
    if best_at is None:
        best_at = float(objection.get("created_at") or 0.0)
    return best_body, best_at


def _verify_decide_quote(
    db: Any,
    env: QuoteEnv,
    *,
    finding: Mapping[str, Any],
    review: Mapping[str, Any],
    objection: Mapping[str, Any],
    quote: str | None,
    ask_text: str,
    asked_at: float,
    now: float,
) -> po.DecisionReading:
    """在对话记录里核对使用者原话，并由作者以外的一方读出选哪一边，返回 plan_objection.DecisionReading。"""
    finding_id = int(finding["id"])
    root, rel, part = str(review["plan_repo_root"]), str(review["plan_rel_path"]), int(review["plan_part"])
    if not str(env.author_family or "").strip():
        return po.DecisionReading(
            accepted=False, refused=True,
            reason="登记使用者决定必须提供作者模型家族（--author-family），守住作者以外的一方核对",
        )
    refusal = _rule_book_refusal(env, finding)
    if refusal:
        return po.DecisionReading(accepted=False, refused=True, reason=refusal)
    current_round = po._current_round(db, root, rel, part)
    with db.readonly() as conn:
        since = _since_ts(conn, root, rel, env.lookback_days, now)
        stored = _quote_row(conn, PURPOSE_DECIDE, finding_id, None, pending_only=True)
        if stored is not None and float(stored.get("quoted_at") or 0.0) <= asked_at:
            stored = None  # 存下的那句答的是更早的一次询问
        checker = pick_checker(conn, env.workers, author_family=env.author_family, settings=env.settings)

    common = {"now": now, "root": root, "rel": rel, "part": part, "finding_id": finding_id}
    if quote is None:
        if stored is None:
            return po.DecisionReading(
                accepted=False, refused=True, reason="没有存下的原话可读，请带 --quote 给出使用者的原话"
            )
        quote_text, context_text, quote_id = str(stored["quote"]), str(stored.get("context") or ""), int(stored["id"])
    else:
        matches = find_quote(quote, sources=env.sources, since_ts=since, excluded_sessions=env.excluded_sessions,
                             after_ts=asked_at)
        if not matches:
            out = _to_user(
                db, PURPOSE_DECIDE,
                "这次询问发出之后，使用者亲手输入的消息里找不到这句话（询问之前说的、AI 转述的、贴进来的都不算），"
                "这条留在「待使用者定」",
                quote=quote, **common,
            )
            return po.DecisionReading(accepted=False, notice_id=out.notice_id, reason=out.reason)
        quote_text, context_text = clean_text(quote).strip(), matches[0].context
        quote_id = _save_quote(db, purpose=PURPOSE_DECIDE, review=review, root=root, rel=rel, part=part,
                               finding_id=finding_id, quote=quote, match=matches[0], check_result=CHECK_PENDING,
                               now=now)

    # 读回复的模型排不出来或者没跑成：原话已经存下，不重新问使用者。
    pending_msg = "使用者已回答，等模型核对；有模型可用后不带 --quote 再跑一次"
    if checker is None:
        return po.DecisionReading(
            accepted=False, pending_check=True, quote=quote_text, user_quote_id=quote_id,
            check_result=CHECK_PENDING, reason=pending_msg,
        )
    brief = build_decide_brief(ask_text=ask_text, quote=quote_text, context_text=context_text,
                               finding=finding, author_reason=str(objection.get("author_reason") or ""),
                               current_round=current_round)
    reply = _ask_checker(env, checker, kind=PURPOSE_DECIDE, brief=brief, finding_id=finding_id, review=review)
    if not reply.ran:
        return po.DecisionReading(
            accepted=False, pending_check=True, quote=quote_text, user_quote_id=quote_id,
            check_model=checker[1], check_result=CHECK_PENDING, reason=pending_msg,
        )
    parsed = parse_check_line(reply.text, "DECIDE_CHECK") or {}
    side = str(parsed.get("side") or "").strip()
    this_time = str(parsed.get("this_time") or "").strip()
    rule_change = str(parsed.get("rule_change") or "").strip()
    effective_round, effective_from = read_effective_round(parsed, current_round)
    problem = ""
    if str(parsed.get("own") or "").strip() != "是":
        problem = "核对模型不能确认这段话是使用者本人写的"
    elif side not in (SIDE_AUTHOR, SIDE_REVIEWER, SIDE_RULE_GAP):
        problem = "从这句话里看不出对这一条选的是哪一边（笼统同意、没答到这一条或者说得含糊）"
    elif side == SIDE_RULE_GAP and not (rule_change and this_time in (SIDE_AUTHOR, SIDE_REVIEWER)):
        problem = ("选的是「规则没管到或没写清」，但没读全：规则库怎么改（新号／保持原号改写法）、"
                   "这一条这次按哪边算；规则改动从哪一轮送审起管可以不说，不说就从下一轮起")
    elif side == SIDE_RULE_GAP and effective_round <= current_round:
        said = f"说的是「{effective_from}」" if effective_round > 0 else "说了但读不出是第几轮"
        problem = (f"规则改动从哪一轮送审起管，{said}；正在审的这一轮不重跑，规则改动只能从下一轮"
                   f"（第 {current_round + 1} 轮或更晚）起管")
    if problem:
        _set_check(db, quote_id, model=checker[1], result=CHECK_FAILED)
        out = _to_user(db, PURPOSE_DECIDE, problem + "，这条留在「待使用者定」，请再答一次", kind=NOTICE_KIND_DECIDE_ASK,
                       quote_id=quote_id, check_model=checker[1], check_result=CHECK_FAILED, **common)
        return po.DecisionReading(
            accepted=False, quote=quote_text, user_quote_id=quote_id, check_model=checker[1],
            check_result=CHECK_FAILED, notice_id=out.notice_id, reason=out.reason,
        )

    gap = side == SIDE_RULE_GAP
    decision = {SIDE_AUTHOR: DECISION_AUTHOR, SIDE_REVIEWER: DECISION_REVIEWER, SIDE_RULE_GAP: DECISION_RULE_GAP}[side]
    binding = BINDING_MEANING if str(parsed.get("binding") or "").strip() == BINDING_MEANING else BINDING_TEXT
    return po.DecisionReading(
        accepted=True,
        decision=decision,
        counted_side=_COUNTED_SIDE_OF[this_time] if gap else "",
        rule_change=rule_change if gap else "",
        effective_round=effective_round if gap else None,
        rule_effective_from=effective_from if gap else "",
        binding=binding,
        quote=quote_text,
        user_quote_id=quote_id,
        check_model=checker[1],
        check_result=CHECK_PASSED,
        side=side,
    )


def read_decision(
    service: Any,
    request: po.DecisionRequest,
    *,
    env: QuoteEnv | None = None,
) -> po.DecisionReading:
    """T14 接给 T13 的原话核对入口：查对话记录 + 作者以外的一方读出选哪边，返回 DecisionReading。"""
    db = service.db if hasattr(service, "db") else service
    if env is None:
        config = None
        settings = None
        rules_repo = None
        state_dir = Path(getattr(service, "state_dir", "."))
        if hasattr(service, "load_config"):
            try:
                config, _w = service.load_config()
            except Exception:
                config = None
        if hasattr(service, "plan_review_settings"):
            try:
                settings = service.plan_review_settings()
            except Exception:
                settings = None
        if hasattr(service, "plan_rules_repo"):
            try:
                rules_repo = service.plan_rules_repo()
            except Exception:
                rules_repo = None
        env = build_env(
            db,
            state_dir=state_dir,
            config=config,
            service_factory=(lambda: service) if hasattr(service, "get_result") else None,
            author_family=request.author_family,
            lookback_days=int(getattr(settings, "quote_lookback_days", 30) or 30),
            rules_repo=rules_repo,
            settings=settings,
        )
    now = time.time() if env.now is None else float(env.now)
    with db.readonly() as conn:
        loaded = _load_finding(conn, int(request.finding_id))
        if loaded is None:
            return po.DecisionReading(accepted=False, refused=True, reason="没有这条问题")
        finding, review = loaded
        root, rel = str(review["plan_repo_root"]), str(review["plan_rel_path"])
        if not _is_triple(conn):
            return po.DecisionReading(
                accepted=False, refused=True, reason="这份计划不走新审核（开关关着），不适用"
            )
        obj_row = conn.execute("SELECT * FROM plan_objections WHERE id=?", (int(request.objection_id),)).fetchone()
        if obj_row is None:
            return po.DecisionReading(accepted=False, refused=True, reason="这条问题没有待使用者定的异议")
        objection = dict(obj_row)
        default_ask, default_at = _decide_ask_info(conn, int(request.finding_id), objection)
    ask_text = request.ask_text if request.ask_text else default_ask
    asked_at = float(request.asked_at) if request.asked_at is not None else default_at
    return _verify_decide_quote(
        db, env, finding=finding, review=review, objection=objection,
        quote=request.quote, ask_text=ask_text, asked_at=asked_at, now=now,
    )


def decide(db: Any, env: QuoteEnv, *, finding_id: int, quote: str | None = None) -> QuoteOutcome:
    """plan-review decide：使用者对待使用者定的异议表态。命令里不写选哪一边，由核对模型读出来。

    核对原话、读出选哪边走 _verify_decide_quote（返回 DecisionReading）；写决定、结算异议、标同一处
    统一走 plan_objection.record_user_decision（或 env.record_decision）；三种决定定完后都调一次重算。
    """
    action = PURPOSE_DECIDE
    now = time.time() if env.now is None else float(env.now)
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
        if not str(env.author_family or "").strip():
            return _refused(action, "登记使用者决定必须提供作者模型家族（--author-family），守住作者以外的一方核对", finding_id)
        objection = conn.execute(
            "SELECT * FROM plan_objections WHERE finding_id=? AND status=? ORDER BY id DESC LIMIT 1",
            (int(finding_id), pr.OBJECTION_STATUS_TO_USER),
        ).fetchone()
        if objection is None:
            return _refused(action, "这条问题没有待使用者定的异议", finding_id)
        objection = dict(objection)
        ask_text, asked_at = _decide_ask_info(conn, int(finding_id), objection)

    reading = _verify_decide_quote(
        db, env, finding=finding, review=review, objection=objection,
        quote=quote, ask_text=ask_text, asked_at=asked_at, now=now,
    )
    if reading.refused:
        return _refused(action, reading.reason, finding_id)
    if reading.pending_check:
        return QuoteOutcome(
            action=action, outcome=OUTCOME_SAVED, finding_id=int(finding_id), quote_id=reading.user_quote_id,
            check_model=reading.check_model, check_result=CHECK_PENDING, reason=reading.reason,
        )
    if not reading.accepted:
        return QuoteOutcome(
            action=action, outcome=OUTCOME_TO_USER, reason=reading.reason, finding_id=int(finding_id),
            quote_id=reading.user_quote_id, notice_id=reading.notice_id,
            check_model=reading.check_model, check_result=reading.check_result,
        )

    gap = reading.decision == DECISION_RULE_GAP
    rule = env.rule_lookup(int(finding["rule_id"])) if env.rule_lookup and finding.get("rule_id") is not None else None
    void = po.void_rule_words(finding["rule_id"]) if finding.get("rule_id") is not None and rule is None else ""
    record = env.record_decision or record_user_decision
    record_kwargs: dict[str, Any] = {
        "objection_id": int(objection["id"]),
        "finding_id": int(finding_id),
        "user_decision": reading.decision,
        "counted_side": reading.counted_side if gap else None,
        "rule_change": reading.rule_change if gap else None,
        "rule_effective_from": reading.rule_effective_from if gap else None,
        "binding": reading.binding,
        "rule_body_hash": getattr(rule, "body_hash", None),
        "quote_id": reading.user_quote_id,
        "check_model": reading.check_model,
        "now": now,
    }
    if record is record_user_decision:
        record_kwargs["decision_quote"] = reading.quote
        record_kwargs["settings"] = env.settings
        record_kwargs["rule_note"] = void
    ids = record(db, **record_kwargs)
    # 三种决定（作者对、审核对、规则没管到或没写清）都调一次重算，让这一轮记录里的理由当场更新；
    # 挡不挡只由 T12 照表判。
    rejudge = request_rejudge(db, env, root=root, rel=rel, part=part, trigger=PURPOSE_DECIDE,
                              finding_id=int(finding_id), now=now)
    reason = f"使用者定的是：{reading.decision}"
    if void:
        author_side = reading.decision == DECISION_AUTHOR or (gap and reading.counted_side == COUNTED_SIDE_AUTHOR)
        reason += "。" + po.void_rule_receipt(void, author_side=author_side, passed=_rejudge_passed(rejudge))
    return QuoteOutcome(
        action=action, outcome=OUTCOME_DECIDED, reason=reason, finding_id=int(finding_id),
        quote_id=reading.user_quote_id, check_model=reading.check_model, check_result=CHECK_PASSED, side=reading.side,
        marked_finding_ids=tuple(ids or ()), rejudge=rejudge,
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

    不带 plan：全部正在跑的三路审核（running）；父进程已不在、并且已经重新送审的旧父轮单独列（stale），
    不算正在跑的审核。带 plan：最近一轮三路审核（reviews）、旧父轮（stale）、两个部分的状态和未处理的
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
                waiting = [
                    int(row["finding_id"])
                    for row in conn.execute(
                        "SELECT DISTINCT finding_id FROM user_quotes WHERE purpose=? AND plan_repo_root=?"
                        " AND plan_rel_path=? AND plan_part=? AND check_result=? AND finding_id IS NOT NULL",
                        (PURPOSE_DECIDE, root, rel, part, CHECK_PENDING),
                    ).fetchall()
                ]
                waiting = [fid for fid in waiting
                           if any(o["finding_id"] == fid and o["status"] == pr.OBJECTION_STATUS_TO_USER for o in objections)]
                parts.append(
                    {
                        "plan_repo_root": root, "plan_rel_path": rel, "part": part, "state": state.state,
                        "reason": state.reason, "verdict_review_id": record.get("id"),
                        "verdict_status": record.get("status"), "open_findings": findings,
                        "pending_objections": objections, "answered_waiting_check": waiting,
                    }
                )
                lines.append(f"{rel} 第 {part} 部分：{_PART_STATE_ZH.get(state.state, state.state)}（{state.reason}）")
                for f in findings:
                    mark = "交使用者" if f["status"] == FINDING_STATUS_TO_USER else "未处理"
                    rule = f"第 {f['rule_id']} 条" if f["rule_id"] is not None else "没有编号"
                    lines.append(f"  问题 #{f['id']}（{rule}，{mark}）：{str(f['plan_quote'] or f['reason'] or '')[:80]}")
                for o in objections:
                    if o["status"] == pr.OBJECTION_STATUS_PENDING:
                        lines.append(f"  问题 #{o['finding_id']} 的异议停在「待核对」：复核没跑成的话照同一条再派一次复核。")
                if any(o["status"] == pr.OBJECTION_STATUS_TO_USER for o in objections):
                    lines.append("  这一部分还有待使用者定的异议：等决定，或先改这一处。")
                for fid in waiting:
                    lines.append(f"  问题 #{fid}：使用者已回答，等模型核对（有模型可用后跑 plan-review decide --finding {fid}）。")
    return {"reviews": reviews, "running": running, "stale": stale, "parts": parts, "lines": lines}


# ---------------------------------------------------------------------------
# 五道实跑样题（还没用真实模型跑过；使用者要求时手动带 --with-quote-samples 跑，不算成绩）
# ---------------------------------------------------------------------------

def load_quote_samples(exam_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """五道样题：明确说到这一条、笼统同意、别的计划的原话、说得含糊、贴进来的 AI 交接稿（不带粘贴标记）。

    样题放在 `exam_data/quote_samples/*.json`，读法只有 plan_exam.load_quote_samples 一个，
    `plan-exam run --with-quote-samples` 读的就是这五道。
    """
    return plan_exam.load_quote_samples(exam_dir)


def build_sample_brief(sample: Mapping[str, Any]) -> str:
    """样题的任务书：和真的原话核对用同一份模板（plan_exam.quote_sample_brief，考试跑样题也用它）。"""
    return plan_exam.quote_sample_brief(sample)


# ---------------------------------------------------------------------------
# 真实环境的接线（命令行用；测试里换成假的）
# ---------------------------------------------------------------------------


def build_env(
    db: Any,
    *,
    state_dir: Path,
    config: Any = None,
    service_factory: Callable[[], Any] | None = None,
    author_family: str | None = None,
    lookback_days: int = 30,
    rules_repo: Path | None = None,
    settings: Any = None,
) -> QuoteEnv:
    """线上的环境：真实的对话记录目录（只读）、配置里的 worker、规则仓、派子任务的核对通道、T12 的重算入口。"""
    from types import SimpleNamespace

    from agent_broker import mainchat
    from agent_broker.rule_book import incomplete_reason, load_rule_book

    workers: dict[str, str] = {}
    for worker_id, worker in (getattr(config, "workers", None) or {}).items():
        workers[str(worker_id)] = str(getattr(worker, "model", "") or "")
    book = None
    rule_problem = "规则库读不到：规则仓位置定不出来（plan_gate.shared_rule_dictionary_path 没设，或者它指的地方不在 git 仓里）"
    if rules_repo is not None:
        try:
            book = load_rule_book(rules_repo)
            rule_problem = incomplete_reason(book)
        except (FileNotFoundError, RuntimeError, OSError) as exc:
            rule_problem = f"规则库读不到：{exc}"

    def _run(request: CheckRequest) -> CheckReply:
        if service_factory is None:
            return CheckReply(ran=False, error="没有接上核对的通道")
        try:
            service = service_factory()
        except Exception as exc:  # 调度起不来：按没跑成算，不放行
            return CheckReply(ran=False, error=type(exc).__name__)
        return dispatch_check_child(service, request)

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
        sources=QuoteSources.default(),
        lookback_days=int(lookback_days),
        excluded_sessions=frozenset(mainchat.collect_broker_session_ids(db, state_dir)),
        workers=workers,
        author_family=author_family,
        run_check=_run,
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
        OUTCOME_SAVED: "原话存下了，等模型核对",
        OUTCOME_TO_USER: {"waive": "没放行", "continue": "没登记", "decide": "没定下来"}.get(out.action, "没成")
        + "，已转交使用者当面确认",
        OUTCOME_REFUSED: {"waive": "没放行", "continue": "没登记", "decide": "没定下来"}.get(out.action, "没成"),
    }[out.outcome]
    lines = [f"plan-review {out.action}：{head}。{out.reason}"]
    if out.finding_id is not None:
        lines.append(f"  问题 #{out.finding_id}" + (f"，核对模型 {out.check_model}（{out.check_result}）" if out.check_model else ""))
    if out.marked_finding_ids:
        lines.append("  一并标的同一处的行：" + "、".join(f"#{i}" for i in out.marked_finding_ids))
    if out.rejudge is not None:
        lines.append(f"  重算最新一轮：{'调了' if out.rejudge.get('called') else '没调'}（{out.rejudge.get('why')}）")
    if out.notice_id is not None:
        lines.append(f"  通知 #{out.notice_id} 已写：{TYPED_REPLY_HINT}")
    return lines
