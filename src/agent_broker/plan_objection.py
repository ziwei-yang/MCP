"""T13：异议复核（计划 4.10）。

作者认为某条意见判错了，可以提异议；另一个模型只核对这一条。

- 审第 1 部分的异议：不管复核答什么，每条都交使用者定，复核结论只作参考；使用者的
  决定只能由带原话、核对过的登记写入（原话核对是 T14 的活，这里只调接口）。
- 审第 2 部分的异议：不找使用者、不停下等；只有复核明确说和原判相反才算成立，别的
  都照原判改；每条记下来，事后一并报给使用者。
- 驳回过的异议，内容没改不能再提。

这里只负责把异议的状态和结论写对；一条意见挡不挡通过只照 4.9 那张表
（plan_lanes.judge_round），定完以后调 plan_triple.rejudge_latest_round 重算。
不加锁：写库都在一个事务里做完，靠状态列比对后再写。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Sequence

from agent_broker import plan_exam as px
from agent_broker import plan_lanes as pl
from agent_broker import plan_review as pr
from agent_broker import plan_submission as ps
from agent_broker import plan_text
from agent_broker import plan_triple as ptr

# plan_objections.recheck_state：复核有没有跑成。
RECHECK_STATE_RAN = "跑成"
RECHECK_STATE_NOT_RUN = "没跑成"
RECHECK_STATE_NO_CHECKER = "排不出复核模型"

# plan_objections.rule_change：规则库怎么改。
RULE_CHANGE_NEW = "新号"
RULE_CHANGE_REWRITE = "保持原号改写法"
RULE_CHANGES = (RULE_CHANGE_NEW, RULE_CHANGE_REWRITE)

USER_DECISIONS = (pl.USER_DECISION_REVIEWER, pl.USER_DECISION_AUTHOR, pl.USER_DECISION_RULE_GAP)
COUNTED_SIDES = (pl.COUNTED_SIDE_AUTHOR, pl.COUNTED_SIDE_REVIEWER)

# 「是不是同一处」的复核（没有编号的 P0、P1 换个说法再报、再提时用）。
TEMPLATE_SAME_PLACE = "same_place"
SAME_PLACE_YES = "是同一处"
SAME_PLACE_NO = "不是同一处"
SAME_PLACE_UNSURE = "拿不准"

# plan_notices.kind。
NOTICE_ASK = "objection_ask"  # 审第 1 部分：请使用者定
NOTICE_REPORT = "objection_report"  # 审第 2 部分：事后报
NOTICE_REPEAT = "objection_repeat"  # 驳回过的没排出复核，按同一处处理
NOTICE_REUSED = "decision_reused"  # 有一条例外被沿用（和 T12 用同一个种类）
NOTICE_SAME_PLACE_NEW = "same_place_counted_new"  # 换说法的新报没法确认是不是同一处，按新问题计入

OVER_LIMIT_PREFIX = "字数超限｜"
_LOGIC_KINDS = (pl.KIND_P0, pl.KIND_P1)
_PENDING = (pr.OBJECTION_STATUS_PENDING, pr.OBJECTION_STATUS_TO_USER)
_DETAIL_PLACEHOLDER = "（略）"


# --------------------------------------------------------------------------
# 复核模型怎么派（测试里换成假的 worker）
# --------------------------------------------------------------------------


@dataclass
class RecheckRequest:
    """派给复核模型的一次任务：一批异议合成一次。"""

    prompt: str
    template: str
    family: str
    model: str
    worker_id: str
    workdir: str
    # 每条异议的材料：finding_id、template、rule_body、plan_sections、original、author_reason。
    items: tuple[Mapping[str, Any], ...] = ()
    title: str = ""
    parent_task_id: str | None = None

    @property
    def finding_ids(self) -> tuple[int, ...]:
        return tuple(int(item["finding_id"]) for item in self.items)


@dataclass
class RecheckReply:
    """复核模型这一次的结果。ok 为假就是没跑成（额度、登录、异常退出）。"""

    ok: bool
    text: str = ""
    error_code: str | None = None
    task_id: str | None = None


Rechecker = Callable[[RecheckRequest], RecheckReply]


class BrokerRechecker:
    """真的派一次复核：建一个只读的复核任务，起子进程跑一轮，再把完整回答读回来。"""

    def __init__(
        self,
        service: Any,
        config: Any,
        *,
        run_child: Callable[[str, int, str], None] | None = None,
        timeout_s: float = 3600.0,
    ) -> None:
        self.service = service
        self.config = config
        self._run_child = run_child
        self.timeout_s = float(timeout_s)

    def __call__(self, request: RecheckRequest) -> RecheckReply:
        # 和 quote_check 走同一条路：有父审核任务时用 db.add_check_child（不写 plan_lanes，
        # 不进三路统计），review_lane=recheck 在 PROMPT_CARRIED_LANES 里原样发任务书，
        # 完整回答用 plan_exam.full_reply_text 读回。
        asker = px.BrokerAsker(
            self.service, self.config, request.worker_id, run_child=self._run_child, timeout_s=self.timeout_s
        )
        task_id: str | None = None
        try:
            Path(request.workdir).mkdir(parents=True, exist_ok=True)
            if request.parent_task_id:
                task_id = self.service.db.add_check_child(
                    request.parent_task_id,
                    lane="recheck",
                    worker_id=request.worker_id,
                    prompt=request.prompt,
                    workdir=request.workdir,
                    title=request.title or "异议复核",
                    origin="plan_recheck",
                )
            else:
                task_id = self.service.db.create_recheck_task(
                    workdir=request.workdir,
                    prompt=request.prompt,
                    worker_id=request.worker_id,
                    title=request.title or "异议复核",
                )
            asker._run_child(task_id, 1, request.worker_id)
            result = self.service.get_result(task_id, 1)
        except Exception as exc:
            return RecheckReply(ok=False, error_code=type(exc).__name__, task_id=task_id)
        if str(result.get("status") or "") != "completed":
            return RecheckReply(
                ok=False, error_code=str(result.get("error_code") or result.get("status") or "failed"), task_id=task_id
            )
        text = px.full_reply_text(self.service, request.model, result)
        if not text.strip():
            return RecheckReply(ok=False, error_code="empty_reply", task_id=task_id)
        return RecheckReply(ok=True, text=text, task_id=task_id)


def default_rechecker(service: Any, config: Any) -> Rechecker:
    """没有另外给的时候用哪个复核 worker（测试里换掉这个函数）。"""
    return BrokerRechecker(service, config)


class _Dispatch:
    """这一次调用里派复核要用的东西；配置和 worker 用到时才取。"""

    def __init__(self, service: Any, rechecker: Rechecker | None, config: Any) -> None:
        self.service = service
        self._rechecker = rechecker
        self._config = config

    @property
    def config(self) -> Any:
        if self._config is None:
            self._config, _warnings = self.service.load_config()
        return self._config

    def call(self, request: RecheckRequest) -> RecheckReply:
        if self._rechecker is None:
            self._rechecker = default_rechecker(self.service, self.config)
        return self._rechecker(request)


def recheck_template(finding: Mapping[str, Any]) -> str:
    """这条意见的复核用哪种模板（4.10 的三种）。"""
    kind = str(finding.get("kind") or "")
    if kind == pl.KIND_IMPL_CHECK:
        return "impl"
    if kind in _LOGIC_KINDS and finding.get("rule_id") is None:
        return "logic"
    # 违反类：规则违反、程序退回、「是不是实现问题」的分歧。
    return "violation"


def pick_recheck_model(
    service: Any,
    template: str,
    exclude_families: Sequence[str] = (),
    *,
    config: Any = None,
) -> tuple[str, str, str] | None:
    """挑复核模型：（家族, 型号, worker）；排不出来返回 None。

    从使用者定的能用名单里选（不看题库成绩）；家族不能和原判或作者相同，永远不是 Fable。
    """
    try:
        settings = service.plan_review_settings()
    except Exception:
        settings = None
    with service.db.readonly() as conn:
        pool = px.checker_pool(conn, settings)
        lanes = px.passed_models_by_lane(conn, settings)
    need = set(lanes["adversary"] if template == "violation" else lanes["forward1"])
    if config is None:
        config, _warnings = service.load_config()
    workers: dict[str, str] = {}
    by_family: dict[str, tuple[str, str]] = {}
    for worker_id, fam, model in px.exam_candidates(config):
        workers.setdefault(model, worker_id)
        by_family.setdefault(fam, (model, worker_id))
    from agent_broker.router import canonical_model_family

    excluded: set[str] = set()
    for item in exclude_families:
        raw = str(item or "").strip()
        if raw:
            excluded.add(raw)
            excluded.add(canonical_model_family(raw))
    for family, model in pool:
        if (model not in need and family not in need) or family in excluded or model in excluded:
            continue
        if "fable" in family.lower() or "fable" in model.lower():
            continue
        worker_id = workers.get(model)
        if worker_id is not None:
            return family, model, worker_id
        if model == family and family in by_family:
            resolved_model, resolved_wid = by_family[family]
            return family, resolved_model, resolved_wid
    return None


def original_family(db: Any, finding: Mapping[str, Any]) -> str | None:
    """报这条意见的那一路是哪个模型家族。程序退回的没有家族（空串）；查不到返回 None。"""
    source = str(finding.get("source") or "")
    if source not in ptr.LANES:
        return ""
    rows = [row for row in db.get_lane_rows(int(finding["review_id"])) if str(row.get("lane") or "") == source]
    rows.sort(key=lambda row: (str(row.get("status") or "") == "valid", int(row.get("model_index") or 0)))
    family = str(rows[-1].get("model_family") or "") if rows else ""
    return family or None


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


def _rule_hash(book: Any, rule_id: Any) -> str | None:
    if book is None or rule_id is None:
        return None
    rule = book.rules.get(int(rule_id))
    return rule.body_hash if rule is not None else None


def _rule_body(book: Any, finding: Mapping[str, Any]) -> str:
    rule_id = finding.get("rule_id")
    if book is not None and rule_id is not None and int(rule_id) in book.rules:
        return str(book.rules[int(rule_id)].body)
    return str(finding.get("rule_quote") or "")


def original_statement(finding: Mapping[str, Any]) -> str:
    """原判说的是什么（给复核和使用者看）。"""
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
    if kind == pl.KIND_IMPL_CHECK:
        return f"遗留的实现问题核对结果是「没解决」：{reason}"
    if kind == pl.KIND_IMPL_QUESTION:
        return f"记成留给第 2 部分的实现问题：{reason}。{quoted}"
    if str(finding.get("source") or "") == ps.FINDING_SOURCE_PROGRAM:
        return f"程序退回：{reason}{quoted}"
    missing = _one_line(finding.get("missing_content"))
    head = f"判这一处违反第 {finding.get('rule_id')} 条。" if finding.get("rule_id") is not None else "判这一处违反规则。"
    return head + quoted + (f"说计划里没写：{missing}。" if missing else "") + (f"理由：{reason}" if reason else "")


def how_or_rule(finding: Mapping[str, Any], rule_body: str = "") -> str:
    """事后报里带的：逻辑问题讲的怎样发生，违反类的规则原句。"""
    if str(finding.get("kind") or "") in _LOGIC_KINDS and finding.get("rule_id") is None:
        return "怎样发生：" + (_one_line(_detail(finding).get("trigger")) or "（没写）")
    if str(finding.get("kind") or "") == pl.KIND_IMPL_CHECK:
        return "核对时说的：" + (_one_line(finding.get("reason")) or "（没写）")
    return "规则原句：" + (_one_line(finding.get("rule_quote")) or _one_line(rule_body) or "（没有规则原句）")


def plain_sentence(text: Any, *, limit: int = 120) -> str:
    """一句不带实现细节的话：文件名、命令、代码样的词略去，只留第一句。"""
    first = next((line.strip() for line in str(text or "").splitlines() if line.strip()), "")
    cleaned, _tokens = plan_text.strip_code_tokens(first, _DETAIL_PLACEHOLDER)
    return _one_line(cleaned)[:limit]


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


def _sections_for(finding: Mapping[str, Any], part_text: str) -> str:
    """计划相关段落：被引那一句所在的小节；说计划里没写的那一类给整个这一部分。"""
    place = plan_text.parse_place(finding.get("locator"))
    quote = str(finding.get("plan_quote") or "")
    picked: list[str] = []
    if place is not None and place["kind"] == plan_text.PLACE_KIND_QUOTE:
        for title, body in pl.plan_sections(part_text):
            if plan_text.norm_text(title) == place.get("section", ""):
                picked.append(body)
    if not picked and quote.strip():
        picked = [body for _title, body in pl.plan_sections(part_text) if pl.quote_found(quote, body)]
    return "\n\n".join(picked) if picked else part_text


# --------------------------------------------------------------------------
# 复核的任务书和回答
# --------------------------------------------------------------------------


def _recheck_item(service: Any, entry: Mapping[str, Any], book: Any) -> dict[str, Any]:
    finding = entry["finding"]
    review = ptr._review_row(service.db, int(finding["review_id"])) or {}
    template = str(entry["template"])
    item: dict[str, Any] = {
        "finding_id": int(finding["id"]),
        "objection_id": int(entry["objection_id"]),
        "template": template,
        "part": int(finding["plan_part"]),
        "rule_id": finding.get("rule_id"),
        "rule_body": _rule_body(book, finding) if template == "violation" else "",
        "plan_sections": "" if template == "impl" else _sections_for(finding, ptr._part_text(review)),
        "original": original_statement(finding),
        "author_reason": str(entry.get("reason") or ""),
        "plan_repo_root": str(finding["plan_repo_root"]),
        "parent_task_id": str(review.get("review_task_id") or ""),
    }
    if template == "impl":
        questions = dict(
            ptr.impl_questions_for_plan(service.db, str(finding["plan_repo_root"]), str(finding["plan_rel_path"]))
        )
        question_id = str(finding.get("locator") or "").split(":", 1)[-1]
        item["question"] = questions.get(question_id, "") + "\n核对时说的：" + _one_line(finding.get("reason"))
    return item


def build_recheck_prompt(items: Sequence[Mapping[str, Any]]) -> str:
    """一批异议合成一份复核任务书；每条的正文由 plan_lanes.build_recheck_brief 生成。"""
    lines = [
        f"# 复核（共 {len(items)} 条，每条只核这一条）",
        "",
        "下面每一条都是一份独立的复核任务书。逐条回答，每条一行 RULE_ANSWER。",
        '这一行里的 id 一律填这一条的问题编号（例如 "F12"），不要填规则编号。',
        '如果你觉得这一条像是规则没管到或者没写清，在这一行里加上 "rule_gap": true。',
    ]
    for index, item in enumerate(items, 1):
        template = str(item["template"])
        part = int(item.get("part") or 1)
        ctx = pl.ReviewContext(lane="recheck", part=part, plan_repo_root=str(item.get("plan_repo_root") or ""))
        brief = pl.build_recheck_brief(
            ctx,
            kind=template,
            rule_body=str(item.get("rule_body") or ""),
            plan_sections=str(item.get("plan_sections") or ""),
            original=str(item.get("original") or ""),
            author_reason=str(item.get("author_reason") or ""),
            finding=str(item.get("question") or "") if template == "impl" else str(item.get("rule_id") or ""),
            impl_state=pl.IMPL_STATE_UNSOLVED,
            read_only_workdir=(
                str(item.get("plan_repo_root") or "") if template == "logic" and part == 2 else ""
            ),
        )
        lines.extend(["", "---", "", f"## 第 {index} 条：问题 F{int(item['finding_id'])}", "", brief])
    return "\n".join(lines)


def _finding_no(raw: Any) -> int | None:
    text = str(raw if raw is not None else "").strip().lstrip("Ff").strip()
    return int(text) if text.isdigit() else None


def _answer_lines(text: str) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("RULE_ANSWER"):
            continue
        try:
            data = json.loads(stripped[len("RULE_ANSWER") :].strip())
        except ValueError:
            continue
        if isinstance(data, dict):
            out.append((stripped, data))
    return out


def _answers_by_finding(text: str, ids: Sequence[int]) -> dict[int, tuple[str, dict[str, Any]]]:
    lines = _answer_lines(text)
    found: dict[int, tuple[str, dict[str, Any]]] = {}
    for line, data in lines:
        number = _finding_no(data.get("id"))
        if number in ids:
            found[int(number)] = (line, data)  # type: ignore[arg-type]
    if not found and len(ids) == 1 and len(lines) == 1:
        # 只有一条、只答了一行：id 写成规则编号也认。
        found[int(ids[0])] = lines[0]
    return found


def parse_recheck_reply(text: str, items: Sequence[Mapping[str, Any]]) -> dict[int, dict[str, Any] | None]:
    """把复核的回答拆到每一条上：结论、是不是像规则缺口、理由。没答到的那条是 None。

    结论只有三种；引的原句在原文里找不到、违反类没有引规则原句，都按「拿不准」算。
    """
    answers = _answers_by_finding(text, [int(item["finding_id"]) for item in items])
    out: dict[int, dict[str, Any] | None] = {}
    for item in items:
        fid = int(item["finding_id"])
        got = answers.get(fid)
        if got is None:
            out[fid] = None
            continue
        line, data = got
        rule_body = str(item.get("rule_body") or "")
        verdict = px.parse_checker_verdict(
            line, rule_body=rule_body, plan_sections=str(item.get("plan_sections") or "")
        )
        if (
            item.get("template") == "violation"
            and rule_body.strip()
            and not str(data.get("rule_quote") or "").strip()
        ):
            verdict = pl.RECHECK_UNSURE
        out[fid] = {
            "verdict": verdict,
            "rule_gap": data.get("rule_gap") is True or str(data.get("rule_gap") or "") in ("是", "true"),
            "reason": _one_line(data.get("reason")),
        }
    return out


def build_same_place_prompt(items: Sequence[Mapping[str, Any]]) -> str:
    """「是不是同一处」的复核任务书：新报的一条，对着以前定过或者驳回过的几条。"""
    lines = [
        f"# 复核的任务书（是不是同一处，共 {len(items)} 条）",
        "",
        "以前已经定过（或者驳回过）一些问题。现在又报出新的一条。你只判断：新报的这一条，和以前",
        "哪一条说的是不是同一处、同一个问题，只是换了个说法或者换了一句来引。",
        "逐条回答，每条一行 RULE_ANSWER，id 填新报这一条的问题编号。",
    ]
    for index, item in enumerate(items, 1):
        lines.extend(
            [
                "",
                "---",
                "",
                f"## 第 {index} 条：新报的问题 F{int(item['finding_id'])}",
                f"- 原判：{item.get('original') or ''}",
                "- 计划相关段落：",
                str(item.get("plan_sections") or "（没有计划段落）"),
                "",
                "### 以前的问题",
            ]
        )
        for cand in item.get("candidates") or ():
            lines.append(f"- 问题 F{int(cand['finding_id'])}：{cand.get('original') or ''}")
    lines.extend(
        [
            "",
            "## 结论",
            "三选一：是同一处／不是同一处／拿不准。是同一处时写明是以前的哪一条。",
            "",
            "一行一条 JSON：",
            'RULE_ANSWER {"id":"F12","verdict":"是同一处|不是同一处|拿不准","same_as":"F3","reason":"…"}',
        ]
    )
    return "\n".join(lines)


def _recheck_workdir(service: Any, items: Sequence[Mapping[str, Any]], template: str) -> str:
    part2_logic = template == "logic" and all(int(item.get("part") or 1) == 2 for item in items)
    if part2_logic:
        # 审第 2 部分的逻辑类：给计划所在仓的只读工作目录。
        return str(items[0].get("plan_repo_root") or "")
    first = int(items[0]["finding_id"])
    return str(Path(service.state_dir) / "plan_recheck" / f"{int(time.time() * 1000)}-F{first}")


def ask_same_place(
    service: Any,
    dispatch: _Dispatch,
    pairs: Sequence[tuple[Mapping[str, Any], Sequence[Mapping[str, Any]]]],
    *,
    author_family: str | None = None,
) -> dict[int, dict[str, Any]]:
    """请复核模型判「是不是同一处」。返回 {新报的问题 ID: {verdict, same_as, why}}。

    排不出复核模型、复核没跑成、没答到、答得认不出，结论一律是「拿不准」。
    """
    out: dict[int, dict[str, Any]] = {}
    groups: dict[str | None, list[dict[str, Any]]] = {}
    for new, candidates in pairs:
        review = ptr._review_row(service.db, int(new["review_id"])) or {}
        item = {
            "finding_id": int(new["id"]),
            "template": TEMPLATE_SAME_PLACE,
            "part": int(new.get("plan_part") or 1),
            "original": original_statement(new),
            "plan_sections": ptr._part_text(review),
            "plan_repo_root": str(new.get("plan_repo_root") or review.get("plan_repo_root") or ""),
            "parent_task_id": str(review.get("review_task_id") or ""),
            "candidates": [
                {"finding_id": int(cand["id"]), "original": original_statement(cand)} for cand in candidates
            ],
        }
        groups.setdefault(original_family(service.db, new), []).append(item)
    for family, items in groups.items():
        excludes = [f for f in (family, author_family) if f]
        picked = (
            pick_recheck_model(service, "logic", excludes, config=dispatch.config) if family is not None else None
        )
        if picked is None:
            for item in items:
                out[int(item["finding_id"])] = {
                    "verdict": SAME_PLACE_UNSURE, "same_as": None, "why": "这一刻排不出复核模型"
                }
            continue
        parent_task_id = next((str(i.get("parent_task_id") or "") for i in items if i.get("parent_task_id")), None)
        reply = dispatch.call(
            RecheckRequest(
                prompt=build_same_place_prompt(items),
                template=TEMPLATE_SAME_PLACE,
                family=picked[0],
                model=picked[1],
                worker_id=picked[2],
                workdir=_recheck_workdir(service, items, TEMPLATE_SAME_PLACE),
                items=tuple(items),
                title="异议复核：是不是同一处",
                parent_task_id=parent_task_id,
            )
        )
        answers = _answers_by_finding(reply.text, [int(i["finding_id"]) for i in items]) if reply.ok else {}
        for item in items:
            fid = int(item["finding_id"])
            allowed = {int(c["finding_id"]) for c in item["candidates"]}
            data = answers.get(fid, ("", {}))[1]
            verdict = str(data.get("verdict") or "").strip()
            same_as = _finding_no(data.get("same_as"))
            if not reply.ok:
                verdict, why = SAME_PLACE_UNSURE, f"复核没跑成（{reply.error_code or '原因不明'}）"
            elif verdict == SAME_PLACE_NO:
                why = "复核模型明确说不是同一处"
            elif verdict == SAME_PLACE_YES and same_as in allowed:
                why = "复核模型判是同一处"
            else:
                verdict, why = SAME_PLACE_UNSURE, "复核模型拿不准"
            out[fid] = {"verdict": verdict, "same_as": same_as if same_as in allowed else None, "why": why}
    return out


# --------------------------------------------------------------------------
# 提异议
# --------------------------------------------------------------------------


def _split_reason(reason: str) -> tuple[str, str]:
    """（作者那一句大白话, 理由全文）：大白话取理由文件第一行。"""
    text = pl.redact_credentials(str(reason or "")).strip()
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return first, text


def _refusal(
    service: Any,
    dispatch: _Dispatch,
    finding: dict[str, Any],
    plain: str,
    *,
    author_family: str | None = None,
) -> str | None:
    """这条意见现在能不能提异议；不能就返回一句理由。"""
    db = service.db
    fid = int(finding["id"])
    if str(finding.get("scheme") or "") != pr.REVIEW_SCHEME_TRIPLE:
        return "这条问题不是新审核记下的，不能提异议"
    part = int(finding["plan_part"])
    kind = str(finding.get("kind") or "")
    template = recheck_template(finding)
    if not plain:
        return "理由文件是空的：第一行写一句大白话说清你为什么不同意，后面写详细理由"
    if part == 1:
        _cleaned, tokens = plan_text.strip_code_tokens(plain, _DETAIL_PLACEHOLDER)
        if tokens:
            return (
                "理由文件第一行要交给使用者看，请改成一句不带实现细节的大白话（现在里面有："
                + "、".join(tokens[:5])
                + "）"
            )
    latest = _latest_objection(db, fid)
    if latest is not None and str(latest["status"]) in _PENDING:
        return f"这条问题已经有一条异议在等（{latest['status']}），不另记一条"

    rows = db.list_plan_findings_for_plan(str(finding["plan_repo_root"]), str(finding["plan_rel_path"]), part)

    if template == "impl":
        if part != 2 or str(finding.get("status") or "") != pl.FINDING_STATUS_UNSOLVED:
            return "这条实现问题的核对结果不是「没解决」，不用提异议"
        with db.readonly() as conn:
            for row in rows:
                if str(row.get("kind") or "") != pl.KIND_IMPL_CHECK or row.get("locator") != finding.get("locator"):
                    continue
                if str(row.get("round_sha") or "") != str(finding.get("round_sha") or ""):
                    continue
                old = conn.execute(
                    "SELECT 1 FROM plan_objections WHERE finding_id=? AND status=? AND review_verdict IN (?, ?)",
                    (int(row["id"]), pr.OBJECTION_STATUS_SETTLED, pl.RECHECK_AGREE, pl.RECHECK_UNSURE),
                ).fetchone()
                if old is not None:
                    return "这条实现问题的异议被核对模型驳回过，内容没改不能再提；请改计划或者改实现"
        return None

    judgment = ptr.judge_review(service, int(finding["review_id"]))
    items = {item.finding_id: item for item in judgment.items}
    mine = items.get(fid)
    by_id = {int(row["id"]): row for row in rows}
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

    # 驳回过的异议，内容没改不能再提（审第 1 部分看使用者，审第 2 部分看核对模型；
    # 算不算驳回过读 4.9 那张表判出来的结果）。
    rejected = [by_id[item.finding_id] for item in judgment.items if item.rejected and item.finding_id in by_id]
    for row in rejected:
        if int(row["id"]) == fid or plan_text.same_place(row.get("locator"), finding.get("locator")):
            who = "使用者" if part == 1 else "核对模型"
            return f"这一处的异议被{who}驳回过（问题 F{int(row['id'])}），内容没改不能再提；理由换个说法不算改内容"
    if template == "logic":
        # 没有编号的 P0、P1：不是同一处的才问复核，复核明确说「不是同一处」才当新问题。
        candidates = [
            row
            for row in rejected
            if row.get("rule_id") is None
            and str(row.get("kind") or "") in _LOGIC_KINDS
            and items[int(row["id"])].blocks
        ]
        if candidates:
            answer = ask_same_place(service, dispatch, [(finding, candidates)], author_family=author_family)[fid]
            if answer["verdict"] != SAME_PLACE_NO:
                olds = "、".join(f"F{int(row['id'])}" for row in candidates)
                db.add_plan_notice(
                    NOTICE_REPEAT,
                    f"问题 F{fid} 的异议没有登记：以前驳回过的异议（{olds}）可能说的是同一处，{answer['why']}，"
                    "按「同一处、内容没改」处理，没有再提。要重提，请使用者给一句原话。",
                )
                return f"以前驳回过的异议（{olds}）可能说的是同一处（{answer['why']}），按同一处处理，不能再提"
    return None


def file_objections(
    service: Any,
    items: Sequence[tuple[int, str]],
    *,
    rechecker: Rechecker | None = None,
    config: Any = None,
    author_family: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """登记异议并派复核（`plan-review object`）。items 是（问题 ID, 理由全文）。

    同一次提的几条合成一次复核。审第 1 部分的每条都交使用者（写一条询问）；审第 2 部分的
    照复核结论自己走，不找使用者。提异议不改这一轮的状态和轮次。
    """
    dispatch = _Dispatch(service, rechecker, config)
    db = service.db
    ts = time.time() if now is None else now
    refused: list[dict[str, Any]] = []
    accepted: list[dict[str, Any]] = []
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
        why = _refusal(service, dispatch, finding, plain, author_family=author_family)
        if why is not None:
            refused.append({"finding_id": fid, "reason": why})
            continue
        accepted.append(
            {"finding": finding, "reason": full, "plain": plain, "template": recheck_template(finding)}
        )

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
                "recheck_kind, decision_binding, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    fid,
                    pr.OBJECTION_STATUS_PENDING,
                    entry["reason"],
                    entry["plain"],
                    int(finding["plan_part"]),
                    entry["template"],
                    pl.BINDING_TEXT,
                    ts,
                    ts,
                ),
            )
            if entry["template"] != "impl":
                # 4.9 的表：这条意见「交使用者」。实现问题的核对结果保持「没解决」，照旧挡着。
                conn.execute(
                    "UPDATE plan_findings SET status=?, updated_at=? WHERE id=?",
                    (ps.FINDING_STATUS_TO_USER, ts, fid),
                )
            batch.append({**entry, "objection_id": int(cur.lastrowid or 0)})

    result = _run_rechecks(service, dispatch, batch, author_family=author_family, now=ts)
    result["refused"] = refused
    return result


def rerun_rechecks(
    service: Any,
    *,
    plan_repo_root: str | None = None,
    plan_rel_path: str | None = None,
    rechecker: Rechecker | None = None,
    config: Any = None,
    author_family: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """把停在「待核对」的异议照同一条再派一次复核（主会话做；不另记一条异议）。"""
    batch: list[dict[str, Any]] = []
    for row in pending_objections(service.db, plan_repo_root, plan_rel_path):
        if row["status"] != pr.OBJECTION_STATUS_PENDING:
            continue
        finding = _load_finding(service.db, int(row["finding_id"]))
        if finding is None:
            continue
        batch.append(
            {
                "finding": finding,
                "reason": str(row.get("author_reason") or ""),
                "plain": str(row.get("author_plain") or ""),
                "template": str(row.get("recheck_kind") or recheck_template(finding)),
                "objection_id": int(row["objection_id"]),
            }
        )
    result = _run_rechecks(
        service, _Dispatch(service, rechecker, config), batch, author_family=author_family, now=now
    )
    result["refused"] = []
    return result


def _run_rechecks(
    service: Any,
    dispatch: _Dispatch,
    batch: Sequence[Mapping[str, Any]],
    *,
    author_family: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """派复核、记下结论、照部分结算。返回 {filed, notice, rejudge}。"""
    db = service.db
    ts = time.time() if now is None else now
    out: dict[str, Any] = {"filed": [], "notice": None, "rejudge": None}
    if not batch:
        return out
    book = ptr._load_rule_book(service)
    entries = {int(entry["objection_id"]): entry for entry in batch}

    # 一、按（模板, 原判的家族）分组，一组派一次。
    groups: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
    for entry in batch:
        family = original_family(db, entry["finding"])
        groups.setdefault((str(entry["template"]), family), []).append(_recheck_item(service, entry, book))

    outcomes: dict[int, dict[str, Any]] = {}
    for (template, family), group_items in groups.items():
        excludes = [f for f in (family, author_family) if f]
        picked = (
            pick_recheck_model(service, template, excludes, config=dispatch.config) if family is not None else None
        )
        if picked is None:
            # 排不出复核模型：审第 2 部分照原判改，审第 1 部分照样交使用者。
            for item in group_items:
                outcomes[int(item["objection_id"])] = {"state": RECHECK_STATE_NO_CHECKER}
            continue
        parent_task_id = next(
            (str(i.get("parent_task_id") or "") for i in group_items if i.get("parent_task_id")), None
        )
        reply = dispatch.call(
            RecheckRequest(
                prompt=build_recheck_prompt(group_items),
                template=template,
                family=picked[0],
                model=picked[1],
                worker_id=picked[2],
                workdir=_recheck_workdir(service, group_items, template),
                items=tuple(group_items),
                title="异议复核：" + "、".join(f"F{int(i['finding_id'])}" for i in group_items),
                parent_task_id=parent_task_id,
            )
        )
        parsed = parse_recheck_reply(reply.text, group_items) if reply.ok else {}
        for item in group_items:
            answer = parsed.get(int(item["finding_id"]))
            base = {"family": picked[0], "model": picked[1], "task_id": reply.task_id}
            if not reply.ok or answer is None:
                # 复核派出去但没跑成：停在「待核对」，等主会话重跑。
                error = reply.error_code or "原因不明" if not reply.ok else "复核的回答里没有这一条"
                outcomes[int(item["objection_id"])] = {**base, "state": RECHECK_STATE_NOT_RUN, "error": error}
            else:
                outcomes[int(item["objection_id"])] = {**base, "state": RECHECK_STATE_RAN, **answer}

    # 二、记下复核结论；照部分结算。
    to_user: list[int] = []
    settled_part2: list[int] = []
    upheld: list[int] = []
    for oid, outcome in outcomes.items():
        entry = entries[oid]
        finding = entry["finding"]
        fid, part = int(finding["id"]), int(finding["plan_part"])
        state = outcome["state"]
        verdict = outcome.get("verdict") if state == RECHECK_STATE_RAN else None
        if state == RECHECK_STATE_NOT_RUN:
            new_status = pr.OBJECTION_STATUS_PENDING
        elif part == 1:
            # 审第 1 部分：不管复核答什么（或者排不出复核模型），都交使用者。
            new_status = pr.OBJECTION_STATUS_TO_USER
            to_user.append(oid)
        else:
            new_status = pr.OBJECTION_STATUS_SETTLED
            settled_part2.append(oid)
        with db.immediate() as conn:
            conn.execute(
                "UPDATE plan_objections SET status=?, review_model=?, recheck_family=?, review_verdict=?, "
                "recheck_state=?, recheck_task_id=?, recheck_reason=?, recheck_error=?, rule_gap_flag=?, "
                "updated_at=? WHERE id=? AND status=?",
                (
                    new_status,
                    outcome.get("model"),
                    outcome.get("family"),
                    verdict,
                    state,
                    outcome.get("task_id"),
                    outcome.get("reason"),
                    outcome.get("error"),
                    1 if outcome.get("rule_gap") else 0,
                    ts,
                    oid,
                    pr.OBJECTION_STATUS_PENDING,
                ),
            )
            if new_status == pr.OBJECTION_STATUS_SETTLED and verdict != pl.RECHECK_DISAGREE:
                if entry["template"] != "impl":
                    # 照原判改：这条意见回到未处理。
                    conn.execute(
                        "UPDATE plan_findings SET status=?, updated_at=? WHERE id=? AND status=?",
                        (ps.FINDING_STATUS_OPEN, ts, fid, ps.FINDING_STATUS_TO_USER),
                    )
        if new_status == pr.OBJECTION_STATUS_SETTLED and verdict == pl.RECHECK_DISAGREE:
            # 审第 2 部分：复核明确说和原判相反，异议成立。
            upheld.append(oid)
            if entry["template"] == "impl":
                with db.immediate() as conn:
                    conn.execute(
                        "UPDATE plan_findings SET status=?, updated_at=? WHERE id=? AND status=?",
                        (ps.FINDING_STATUS_SETTLED, ts, fid, pl.FINDING_STATUS_UNSOLVED),
                    )
            else:
                ptr.mark_same_place(
                    db,
                    fid,
                    ps.FINDING_STATUS_SETTLED,
                    binding=pl.BINDING_TEXT,
                    rule_body_hash=_rule_hash(book, finding.get("rule_id")),
                    now=ts,
                )
        out["filed"].append(
            {
                "finding_id": fid,
                "objection_id": oid,
                "plan_part": part,
                "status": new_status,
                "recheck_state": state,
                "review_verdict": verdict,
                "review_model": outcome.get("model"),
                "upheld": oid in upheld,
            }
        )

    notices: list[str] = []
    # 三、审第 1 部分：同一次的几条合成一次询问。
    for (root, rel), oids in _by_plan(entries, to_user).items():
        body = _ask_text(db, rel, oids)
        notice_id = db.add_plan_notice(NOTICE_ASK, body, now=ts)
        with db.immediate() as conn:
            for oid in oids:
                conn.execute(
                    "UPDATE plan_objections SET notice_id=?, asked_at=? WHERE id=?", (notice_id, ts, oid)
                )
        notices.append(body)
    # 四、审第 2 部分：每条都记下来，事后一并报给使用者；然后重算最新那一轮。
    for (root, rel), oids in _by_plan(entries, settled_part2).items():
        report = _report_text(db, rel, oids, book)
        db.add_plan_notice(NOTICE_REPORT, report, now=ts)
        with db.immediate() as conn:
            for oid in oids:
                conn.execute("UPDATE plan_objections SET reported_at=? WHERE id=?", (ts, oid))
        notices.append(report)
        rejudged = ptr.rejudge_latest_round(service, root, rel, 2)
        out["rejudge"] = out["rejudge"] or rejudged
    out["notice"] = "\n\n".join(notices) if notices else None
    return out


def _by_plan(entries: Mapping[int, Mapping[str, Any]], oids: Sequence[int]) -> dict[tuple[str, str], list[int]]:
    grouped: dict[tuple[str, str], list[int]] = {}
    for oid in oids:
        finding = entries[oid]["finding"]
        grouped.setdefault((str(finding["plan_repo_root"]), str(finding["plan_rel_path"])), []).append(oid)
    return grouped


_OBJECTION_SQL = (
    "SELECT o.id AS objection_id, o.status AS status, o.author_reason, o.author_plain, o.plan_part AS obj_part, "
    "o.review_model, o.review_verdict, o.recheck_state, o.recheck_error, o.recheck_kind, o.recheck_reason, "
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


def _verdict_words(row: Mapping[str, Any]) -> str:
    state = str(row.get("recheck_state") or "")
    if state == RECHECK_STATE_RAN:
        return f"{row.get('review_verdict')}（复核模型 {row.get('review_model') or '?'}）"
    if state == RECHECK_STATE_NO_CHECKER:
        return "没有复核结论（排不出复核模型）"
    if state == RECHECK_STATE_NOT_RUN:
        return f"复核没跑成（{row.get('recheck_error') or '原因不明'}）"
    return "还没有复核结论"


ASK_HEAD = (
    "请在 Claude 主对话里直接打字回答；在提问框里点选或填写、贴进来的文字都不算原话。\n"
    "每条给一个结论，三选一：审核对（作者照改）／作者对（这条不再计入）／规则没管到或没写清。\n"
    "选「规则没管到或没写清」要同时说三件事：规则库怎么改（新要求拿新号，改写法保持原号）、"
    "这一条这次按哪边算（作者一边还是审核一边）、规则改动从哪一轮送审起管"
    "（不说就从下一轮送审起管；正在审的这一轮不重跑）。\n"
    "复核结论只作参考。"
)


def _ask_text(db: Any, rel: str, oids: Sequence[int], *, again: str = "") -> str:
    """交使用者的询问：每条带问题 ID，作者和审核方各一句大白话，再带原判、作者理由、复核结论。"""
    rows = _objection_rows(db, oids)
    lines = [f"{rel} 第 1 部分有 {len(rows)} 条异议要请使用者定。", ASK_HEAD]
    if again:
        lines.append(again)
    for row in rows:
        lines.extend(
            [
                "",
                f"【问题 F{int(row['finding_id'])}】",
                f"- 审核方：{reviewer_plain(row)}",
                f"- 作者：{row.get('author_plain') or ''}",
                f"- 原判：{original_statement(row)}",
                f"- 作者的理由：{_one_line(row.get('author_reason'))}",
                f"- 复核结论：{_verdict_words(row)}"
                + ("；复核模型觉得这像是规则没管到或者没写清" if row.get("rule_gap_flag") else ""),
            ]
        )
    return "\n".join(lines)


def _part2_outcome(row: Mapping[str, Any]) -> str:
    return px.objection_outcome_for_part2(row.get("review_verdict") or None)


def _report_text(db: Any, rel: str, oids: Sequence[int], book: Any = None) -> str:
    """审第 2 部分异议的事后报：原判讲的怎样发生或规则原句、作者理由、核对结论；像规则缺口的单独标出。"""
    rows = _objection_rows(db, oids)
    upheld = sum(1 for row in rows if _part2_outcome(row) == "异议成立")
    lines = [
        f"{rel} 审第 2 部分期间有 {len(rows)} 条异议由核对模型定了（不找使用者）："
        f"异议成立 {upheld} 条，照原判改 {len(rows) - upheld} 条。"
    ]
    for row in rows:
        lines.extend(
            [
                f"【问题 F{int(row['finding_id'])}】{_part2_outcome(row)}",
                f"- 原判：{original_statement(row)}",
                f"- {how_or_rule(row, _rule_body(book, row))}",
                f"- 作者的理由：{_one_line(row.get('author_reason'))}",
                f"- 核对结论：{_verdict_words(row)}"
                + (f"；{row['recheck_reason']}" if row.get("recheck_reason") else ""),
            ]
        )
    gaps = [f"F{int(row['finding_id'])}" for row in rows if row.get("rule_gap_flag")]
    if gaps:
        lines.append("像是规则没管到或者没写清的（复核模型标的）：" + "、".join(gaps))
    return "\n".join(lines)


def part2_report(db: Any, plan_repo_root: str, plan_rel_path: str) -> dict[str, Any]:
    """这份计划审第 2 部分期间全部已定的异议（`plan-review report`；成绩单和启用清单用同一份）。"""
    with db.readonly() as conn:
        oids = [
            int(row[0])
            for row in conn.execute(
                "SELECT o.id FROM plan_objections o JOIN plan_findings f ON f.id=o.finding_id "
                "JOIN plan_reviews r ON r.id=f.review_id WHERE r.plan_repo_root=? AND r.plan_rel_path=? "
                "AND r.plan_part=2 AND o.status=? ORDER BY o.id",
                (str(plan_repo_root), str(plan_rel_path), pr.OBJECTION_STATUS_SETTLED),
            ).fetchall()
        ]
    rows = _objection_rows(db, oids)
    return {
        "count": len(rows),
        "upheld": [int(r["finding_id"]) for r in rows if _part2_outcome(r) == "异议成立"],
        "rule_gaps": [int(r["finding_id"]) for r in rows if r.get("rule_gap_flag")],
        "items": rows,
        "text": _report_text(db, plan_rel_path, oids),
    }


# --------------------------------------------------------------------------
# 查看待定的异议（`plan-review status` 用；只读）
# --------------------------------------------------------------------------


def pending_objections_conn(
    conn: Any, plan_repo_root: str | None = None, plan_rel_path: str | None = None
) -> list[dict[str, Any]]:
    """还没定的异议（待核对、待使用者定）。旧库没有 T13 的列时返回空表，不改库。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(plan_objections)").fetchall()}
    if "recheck_state" not in cols:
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
    """待定异议的清单，一条一行。"""
    lines: list[str] = []
    for row in rows:
        head = f"  问题 F{int(row['finding_id'])}｜{row['plan_rel_path']} 第 {row['plan_part']} 部分｜{row['status']}"
        if row["status"] == pr.OBJECTION_STATUS_TO_USER:
            tail = f"复核结论：{_verdict_words(row)}｜等决定，或先改这一处"
        elif str(row.get("recheck_state") or "") == RECHECK_STATE_NOT_RUN:
            tail = f"{_verdict_words(row)}｜请主会话重跑：plan-review object --rerun"
        else:
            tail = "复核还没有结果｜请主会话重跑：plan-review object --rerun"
        lines.append(f"{head}｜{tail}")
    if lines:
        lines.insert(0, f"还没定的异议 {len(lines)} 条：")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 登记使用者的决定（审第 1 部分；原话核对是 T14 的接口）
# --------------------------------------------------------------------------


@dataclass
class DecisionRequest:
    """交给原话核对的材料：哪一条、哪一次询问、使用者的原话。"""

    finding_id: int
    objection_id: int
    plan_repo_root: str
    plan_rel_path: str
    plan_part: int
    notice_id: int | None
    asked_at: float | None  # 这次询问的产生时间；回答要晚于它
    ask_text: str
    quote: str | None  # 没给就读以前存下的那句（T14）
    author_family: str | None = None


@dataclass
class DecisionReading:
    """原话核对读出来的结果。accepted 为假时这条留在「待使用者定」。"""

    accepted: bool
    decision: str = ""  # 审核对／作者对／规则没管到或没写清
    counted_side: str = ""  # 规则没管到或没写清时这次按哪边算：作者／审核
    rule_change: str = ""  # 新号／保持原号改写法
    rule_change_text: str = ""
    effective_round: int | None = None  # 轮次号（可选；没给 rule_effective_from 时换算成文字）
    rule_effective_from: str = ""  # 规则改动从哪一轮送审起管（原文字）
    binding: str = ""  # text（默认）／meaning（使用者写明认的是规则的意思）
    quote: str = ""  # 核对过的使用者原话
    user_quote_id: int | None = None
    check_model: str | None = None
    check_result: str | None = None
    side: str | None = None  # author / reviewer / rule_gap
    pending_check: bool = False  # 原话已存，等模型核对
    notice_id: int | None = None
    refused: bool = False
    reason: str = ""


DecisionReader = Callable[[Any, DecisionRequest], DecisionReading]


def read_user_decision(service: Any, request: DecisionRequest) -> DecisionReading:
    """T14 的接口：查这句原话是不是使用者亲手输入、晚于询问，并由作者以外的模型读出选哪一边。

    由 `agent_broker.user_quotes.read_decision(service, request)` 实现；还没接上时一律不收。
    """
    try:
        from agent_broker import user_quotes  # type: ignore[attr-defined]

        reader = user_quotes.read_decision
    except (ImportError, AttributeError):
        return DecisionReading(accepted=False, reason="原话核对还没接上，不能登记使用者的决定")
    return reader(service, request)


def _current_round(db: Any, root: str, rel: str, part: int) -> int:
    with db.readonly() as conn:
        row = conn.execute(
            "SELECT MAX(round_no) FROM plan_reviews WHERE plan_repo_root=? AND plan_rel_path=? AND plan_part=?",
            (root, rel, int(part)),
        ).fetchone()
    return int(row[0] or 0) if row is not None else 0


def mark_needs_reconfirm(
    db: Any, rule_id: int, *, exclude_finding_id: int | None = None, exclude_notice_id: int | None = None
) -> int:
    """这一号规则的意思可能变了：以前认规则意思的已定、已放行，标成要重新确认。

    同一次询问里一起定的那几条不标（它们就是这次定的）。返回标了几条。
    """
    with db.immediate() as conn:
        cur = conn.execute(
            "UPDATE plan_findings SET needs_reconfirm=1, updated_at=? WHERE rule_id=? AND binding=? "
            "AND status IN (?, ?) AND id<>? AND id NOT IN ("
            "SELECT finding_id FROM plan_objections WHERE notice_id IS NOT NULL AND notice_id=?)",
            (
                time.time(),
                int(rule_id),
                pl.BINDING_MEANING,
                ps.FINDING_STATUS_SETTLED,
                ps.FINDING_STATUS_WAIVED,
                int(exclude_finding_id or 0),
                exclude_notice_id,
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
    now: float | None = None,
    service: Any = None,
    settings: Any = None,
    require_to_user: bool = False,
) -> list[int]:
    """全仓唯一一处把使用者对异议的决定写进库（一个事务）：更新异议、结算意见、标同一处。

    返回一并标成已定的问题 ID（审核一边时返回空列表）。
    取值只收 plan_lanes 的常量：user_decision 是 USER_DECISION_*；counted_side 只在
    「规则没管到或没写清」时填 COUNTED_SIDE_*；binding 是 BINDING_*。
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
    with db.immediate() as conn:
        found = conn.execute(_FINDING_SQL + "WHERE f.id=?", (int(finding_id),)).fetchone()
        if found is not None:
            finding_row = dict(found)
        obj_row = conn.execute("SELECT notice_id FROM plan_objections WHERE id=?", (int(objection_id),)).fetchone()
        if obj_row is not None and obj_row["notice_id"] is not None:
            obj_notice_id = int(obj_row["notice_id"])
        where_sql = "WHERE id=? AND status=?" if require_to_user else "WHERE id=?"
        where_params: tuple[Any, ...] = (
            (int(objection_id), pr.OBJECTION_STATUS_TO_USER) if require_to_user else (int(objection_id),)
        )
        cur = conn.execute(
            "UPDATE plan_objections SET status=?, user_decision=?, counted_side=?, rule_change=?, "
            "rule_change_text=?, rule_effective_from=?, decision_binding=?, "
            "user_quote_id=COALESCE(?, user_quote_id), decision_quote=COALESCE(?, decision_quote), "
            f"updated_at=? {where_sql}",
            (
                pr.OBJECTION_STATUS_SETTLED,
                user_decision,
                counted_side if gap else None,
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
        if quote_id is not None:
            conn.execute(
                "UPDATE user_quotes SET check_model=?, check_result=?, binding=?, rule_body_hash=? WHERE id=?",
                (check_model, "核对通过", binding, rule_body_hash, int(quote_id)),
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
        )
    return marked


def register_user_decision(
    service: Any,
    finding_id: int,
    *,
    quote: str | None = None,
    reader: DecisionReader | None = None,
    author_family: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """登记使用者对一条异议的决定。

    命令里不写选哪一边：由原话核对（T14 的 `user_quotes.read_decision`）读出来。没核对上、
    读不出选哪边、没有原话的，这条留在「待使用者定」，什么也不写。三种决定定完后都调重算。
    """
    db = service.db
    ts = time.time() if now is None else now

    def _no(reason: str, **extra: Any) -> dict[str, Any]:
        return {"decided": False, "finding_id": int(finding_id), "reason": reason, "rejudge": None, **extra}

    finding = _load_finding(db, int(finding_id))
    if finding is None:
        return _no("没有这条问题")
    objection = _latest_objection(db, int(finding_id))
    if objection is None:
        return _no("这条问题没有异议")
    part = int(finding["plan_part"])
    if part != 1:
        return _no("审第 2 部分的异议不找使用者，由核对结论定")
    if str(objection["status"]) != pr.OBJECTION_STATUS_TO_USER:
        return _no(f"这条异议现在是「{objection['status']}」，不在等使用者定")
    oid = int(objection["id"])
    root, rel = str(finding["plan_repo_root"]), str(finding["plan_rel_path"])
    notice_id = objection.get("notice_id")
    ask_text = ""
    if notice_id is not None:
        with db.readonly() as conn:
            notice = conn.execute("SELECT body FROM plan_notices WHERE id=?", (int(notice_id),)).fetchone()
        ask_text = str(notice["body"]) if notice is not None else ""

    reading = (reader or read_user_decision)(
        service,
        DecisionRequest(
            finding_id=int(finding_id),
            objection_id=oid,
            plan_repo_root=root,
            plan_rel_path=rel,
            plan_part=part,
            notice_id=int(notice_id) if notice_id is not None else None,
            asked_at=objection.get("asked_at"),
            ask_text=ask_text,
            quote=quote,
            author_family=author_family,
        ),
    )
    if not reading.accepted:
        return _no(
            reading.reason or "原话没有核对上，这条留在「待使用者定」", pending_check=bool(reading.pending_check)
        )
    words = pl.redact_credentials(str(reading.quote or "")).strip()
    if not words:
        return _no("没有核对过的使用者原话，不登记")
    decision = str(reading.decision or "")
    if decision not in USER_DECISIONS:
        return _no("读不出使用者选的是哪一边，这条留在「待使用者定」")
    binding = str(reading.binding or pl.BINDING_TEXT)
    if binding not in (pl.BINDING_TEXT, pl.BINDING_MEANING):
        return _no("结论绑定方式认不出来，这条留在「待使用者定」")

    counted_side = ""
    rule_effective_from: str | None = None
    current_round = _current_round(db, root, rel, part)
    if decision == pl.USER_DECISION_RULE_GAP:
        counted_side = str(reading.counted_side or "")
        raw_from = str(reading.rule_effective_from or "").strip()
        effective_round: int | None = None
        if reading.effective_round is not None:
            effective_round = int(reading.effective_round)
        elif not raw_from:
            effective_round = current_round + 1
        problems = []
        if str(reading.rule_change or "") not in RULE_CHANGES:
            problems.append("规则库怎么改（新要求拿新号，还是保持原号改写法）")
        if counted_side not in COUNTED_SIDES:
            problems.append("这一条这次按哪边算（作者一边还是审核一边）")
        if effective_round is not None and effective_round <= current_round:
            problems.append("规则改动从哪一轮送审起管（正在审的这一轮不重跑，只能从下一轮起）")
        if problems:
            # 三件事读不全：留在「待使用者定」，再问一次。
            again = f"问题 F{int(finding_id)} 选的是「规则没管到或没写清」，还要请使用者说清：" + "；".join(problems) + "。"
            body = _ask_text(db, rel, [oid], again=again)
            new_notice = db.add_plan_notice(NOTICE_ASK, body, now=ts)
            with db.immediate() as conn:
                conn.execute(
                    "UPDATE plan_objections SET notice_id=?, asked_at=?, updated_at=? WHERE id=? AND status=?",
                    (new_notice, ts, ts, oid, pr.OBJECTION_STATUS_TO_USER),
                )
            return _no(again, asked_again=True, notice=body)
        rule_effective_from = raw_from or f"第 {effective_round} 轮送审"

    book = ptr._load_rule_book(service)
    try:
        record_user_decision(
            db,
            objection_id=oid,
            finding_id=int(finding_id),
            user_decision=decision,
            counted_side=counted_side or None,
            rule_change=(str(reading.rule_change) or None) if decision == pl.USER_DECISION_RULE_GAP else None,
            rule_change_text=(str(reading.rule_change_text) or None) if decision == pl.USER_DECISION_RULE_GAP else None,
            rule_effective_from=rule_effective_from,
            binding=binding,
            rule_body_hash=_rule_hash(book, finding.get("rule_id")),
            quote_id=reading.user_quote_id,
            decision_quote=words,
            check_model=reading.check_model,
            now=ts,
            service=service,
            require_to_user=True,
        )
    except _AlreadyDecidedError as exc:
        return _no(str(exc))

    rejudged = ptr.rejudge_latest_round(service, root, rel, part)
    return {
        "decided": True,
        "finding_id": int(finding_id),
        "objection_id": oid,
        "decision": decision,
        "counted_side": counted_side,
        "binding": binding,
        "rule_effective_from": rule_effective_from,
        "rejudge": rejudged,
        "reason": "",
    }


# --------------------------------------------------------------------------
# 没有编号的 P0、P1 换个说法再报（结算一轮时由 plan_triple 调）
# --------------------------------------------------------------------------


def carry_reworded_decisions(
    service: Any,
    review_id: int,
    judgment: pl.RoundJudgment,
    *,
    rechecker: Rechecker | None = None,
    config: Any = None,
    author_family: str | None = None,
) -> bool:
    """本轮新报的没有编号的 P0、P1，和以前定过的不是同一处时，交复核判「是不是同一处」。

    只有复核明确判「是同一处」才沿用原决定、不计入，并写一条 plan_notices 请使用者看一眼；
    排不出复核模型、复核没跑成、复核拿不准的，一律按新问题计入（挡），并写一条通知；
    复核明确说不是同一处的，按新问题计入（不写通知）。
    有规则编号的违反不走这里：不是同一处就直接当新问题。返回有没有改动（改了要重判）。
    """
    review = ptr._review_row(service.db, int(review_id))
    if review is None:
        return False
    rows = {
        int(row["id"]): row
        for row in service.db.list_plan_findings_for_plan(
            str(review["plan_repo_root"]), str(review["plan_rel_path"]), int(review["plan_part"])
        )
    }

    def _unnumbered(row: Mapping[str, Any] | None) -> bool:
        return row is not None and row.get("rule_id") is None and str(row.get("kind") or "") in _LOGIC_KINDS

    new = [
        rows[item.finding_id]
        for item in judgment.items
        if item.row == pl.ROW_NEW_REPORT
        and _unnumbered(rows.get(item.finding_id))
        and int(rows[item.finding_id]["review_id"]) == int(review_id)
    ]
    decided = [
        rows[item.finding_id]
        for item in judgment.items
        if item.status in pl.DECIDED_STATUSES
        and not item.blocks
        and _unnumbered(rows.get(item.finding_id))
        and int(rows[item.finding_id].get("must_fix") or 0)
        and int(rows[item.finding_id]["review_id"]) != int(review_id)
    ]
    if not new or not decided:
        return False
    answers = ask_same_place(
        service, _Dispatch(service, rechecker, config), [(row, decided) for row in new], author_family=author_family
    )
    changed = False
    ts = time.time()
    olds = "、".join(f"F{int(cand['id'])}" for cand in decided)
    for row in new:
        answer = answers[int(row["id"])]
        if answer["verdict"] == SAME_PLACE_NO:
            continue
        if answer["verdict"] != SAME_PLACE_YES or not answer.get("same_as"):
            # 保守方向：排不出复核模型、复核没跑成、复核拿不准，一律按新问题计入（挡），并写一条通知。
            service.db.add_plan_notice(
                NOTICE_SAME_PLACE_NEW,
                f"问题 F{int(row['id'])}（{row['kind']}，引的是「{row.get('plan_quote') or ''}」）"
                f"和以前定过的问题（{olds}）引的不是同一句，{answer['why']}，"
                "按新问题计入并挡通过；如确属同一处，请提异议或由使用者确认。",
            )
            continue
        source = rows[int(answer["same_as"])]
        with service.db.immediate() as conn:
            conn.execute(
                "UPDATE plan_findings SET status=?, binding=?, rule_body_hash=?, updated_at=? WHERE id=? AND status=?",
                (
                    source["status"],
                    source.get("binding"),
                    source.get("rule_body_hash"),
                    ts,
                    int(row["id"]),
                    ps.FINDING_STATUS_OPEN,
                ),
            )
        service.db.add_plan_notice(
            NOTICE_REUSED,
            f"有一条例外被沿用：问题 F{int(row['id'])}（{row['kind']}，引的是「{row.get('plan_quote') or ''}」）"
            f"和以前定过的问题 F{int(source['id'])} 引的不是同一句，{answer['why']}，"
            "这一轮按原决定算、没有计入。请看一眼是不是新问题。",
        )
        changed = True
    return changed
