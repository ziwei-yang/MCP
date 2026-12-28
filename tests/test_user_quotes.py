"""T32b：使用者原话放行与加轮次（plan-review waive / continue / decide / status）。

全部使用临时目录里的库和计划文件，不碰线上状态、配置和真实对话记录。
核对口径：
- 附上使用者本人原话与可选出处（默认 user_reply）即放行或登记，任何渠道（主对话、提问框、agy 等）都认，
  不扫盘核对对话日志、不设笼统同意黑名单、不派第三模型、不写 quote_plan_links。
- 空话或明显 AI 第三人称转述短句（整句匹配，覆简繁英）拒收；非整句真实原话不误拒。
- 凭证样式的内容在存库和进通知前先过 clean_text（plan_lanes.redact_credentials）。
"""

from __future__ import annotations

import io
import itertools
import json
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import agent_broker.cli as cli_mod
from agent_broker import plan_lanes as pl
from agent_broker import plan_review as pr
from agent_broker import plan_submission as ps
from agent_broker import plan_text as pt
from agent_broker import plan_triple as ptr
from agent_broker import user_quotes as uq
from agent_broker.db import (
    BrokerDB,
    PLAN_GATE_ENABLED_FLAG_KEY,
    PLAN_GATE_REVIEW_SCHEME_FLAG_KEY,
)

REL = "wip/sample/plan.md"
_SEQ = itertools.count(1)

QUOTE = "这份计划可以不写回退办法，覆盖旧文件这一处放行"
SENTENCE = "这一步直接覆盖旧文件。"
FAKE_KEY = "sk-" + "Zq9" * 9 + "abcd"
FAKE_BEARER = "Bearer " + "tok_" + "x1Y2" * 8

PLAN_TEXT = (
    "# 样例计划\n\n"
    "状态：审核中\n\n"
    "## 第 1 部分\n\n"
    "### 目的\n\n这份计划要把旧文件换成新文件。\n\n"
    "### 逻辑步骤\n\n" + SENTENCE + "\n\n另一步照常备份。\n\n"
    "### 回退\n\n出了问题就停下。" + SENTENCE + "\n\n"
    "## 第 2 部分\n\n### 实施步骤\n\n照第 1 部分做。\n"
)


# ---------------------------------------------------------------------------
# 临时库与场景辅助
# ---------------------------------------------------------------------------


def _rows(db: BrokerDB, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with db.readonly() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _dump_db(db: BrokerDB) -> dict[str, list[dict[str, Any]]]:
    tables = ("plan_reviews", "plan_findings", "plan_objections", "user_quotes", "quote_plan_links", "plan_notices")
    return {t: _rows(db, f"SELECT * FROM {t} ORDER BY id" if t != "quote_plan_links" else f"SELECT * FROM {t}") for t in tables}


def _enable_triple(db: BrokerDB, *, enabled: bool = True, scheme: str = pr.REVIEW_SCHEME_TRIPLE) -> None:
    with db.immediate() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO runtime_flags(key, value, updated_at) VALUES (?, ?, 1.0)",
            (PLAN_GATE_ENABLED_FLAG_KEY, "1" if enabled else "0"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO runtime_flags(key, value, updated_at) VALUES (?, ?, 1.0)",
            (PLAN_GATE_REVIEW_SCHEME_FLAG_KEY, scheme),
        )


def _insert_review(
    db: BrokerDB,
    repo: str,
    *,
    rel: str = REL,
    part: int = 1,
    status: str = "not_converged",
    round_no: int = 1,
    created_at: float = 1000.0,
    plan_copy_path: str | None = None,
) -> dict[str, Any]:
    task_id = f"t-rev-{next(_SEQ):04d}"
    submitted_path = str(Path(repo) / rel)
    with db.immediate() as conn:
        conn.execute(
            "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, created_at, updated_at)"
            " VALUES (?, 'plan_review', 'read_only', ?, ?, 'main', 'abc', ?, ?)",
            (task_id, repo, repo, created_at, created_at),
        )
        conn.execute(
            "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES (?, 1, '审计划', 'completed', ?)",
            (task_id, created_at),
        )
        cur = conn.execute(
            "INSERT INTO plan_reviews(plan_repo_root, plan_rel_path, plan_part, submitted_path, submitted_body_sha256,"
            " submitted_has_marker, review_task_id, review_turn_id, review_mode, status, converged, scheme, round_no,"
            " counts_round, plan_copy_path, created_at)"
            " VALUES (?, ?, ?, ?, 'sha', 1, ?, 1, 'triple', ?, ?, 'triple', ?, 1, ?, ?)",
            (repo, rel, part, submitted_path, task_id, status, 1 if status == "converged" else 0, round_no, plan_copy_path, created_at),
        )
        rid = int(cur.lastrowid)
    return {"id": rid, "review_task_id": task_id, "review_turn_id": 1}


def _insert_finding(
    db: BrokerDB,
    review_id: int,
    *,
    rule_id: int | None = 68,
    plan_quote: str = SENTENCE,
    locator: str | None = None,
    status: str = ps.FINDING_STATUS_OPEN,
    reason: str = "未说明为什么不能从根源消除",
    source: str = "adversary",
    kind: str = pl.KIND_VIOLATION,
    must_fix: int = 1,
    created_at: float = 1000.0,
) -> int:
    if locator is None and plan_quote:
        locator = pt.quote_place(rule_id if rule_id is not None else "", plan_quote, "逻辑步骤")
    with db.immediate() as conn:
        cur = conn.execute(
            "INSERT INTO plan_findings(review_id, source, kind, rule_id, plan_quote, rule_quote, reason,"
            " must_fix, locator, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (review_id, source, kind, rule_id, plan_quote, "规则正文第 68 条", reason, must_fix, locator, status, created_at),
        )
        return int(cur.lastrowid)


def _insert_objection(
    db: BrokerDB,
    finding_id: int,
    *,
    status: str = pr.OBJECTION_STATUS_TO_USER,
    created_at: float = 1005.0,
) -> int:
    with db.immediate() as conn:
        cur = conn.execute(
            "INSERT INTO plan_objections(finding_id, author_reason, status, created_at, updated_at)"
            " VALUES (?, '作者理由', ?, ?, ?)",
            (finding_id, status, created_at, created_at),
        )
        return int(cur.lastrowid)


def _fake_rule_lookup(rule_id: int) -> Any:
    return SimpleNamespace(rule_id=rule_id, body=f"规则第 {rule_id} 条正文", body_hash=f"hash-{rule_id}")


def _scene(tmp_path: Path, *, enable: bool = True, part: int = 1, status: str = "not_converged") -> SimpleNamespace:
    db = BrokerDB(tmp_path / "state.db")
    _enable_triple(db, enabled=enable)
    repo = tmp_path / "repo"
    plan = repo / REL
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(PLAN_TEXT, encoding="utf-8")
    t0 = 1_700_000_000.0
    review = _insert_review(db, str(repo), part=part, status=status, created_at=t0, plan_copy_path=str(plan))
    fid = _insert_finding(db, review["id"], created_at=t0)
    return SimpleNamespace(
        tmp=tmp_path,
        db=db,
        repo=repo,
        plan=plan,
        t0=t0,
        now=t0 + 100.0,
        review=review,
        finding_id=fid,
    )


def _env(sc: SimpleNamespace, *, rejudge: Any = None, rule_lookup: Any = _fake_rule_lookup, rule_problem: str = "") -> uq.QuoteEnv:
    return uq.QuoteEnv(
        rule_lookup=rule_lookup,
        rule_problem=rule_problem,
        rejudge=rejudge,
        now=sc.now,
    )


# ---------------------------------------------------------------------------
# 核心行为（P22 / T32b）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("quote", "source", "expected_source"),
    [
        ("同意", None, "user_reply"),
        ("可以", "提问框回答", "提问框回答"),
        ("好", "agy 对话", "agy 对话"),
        ("行", "2026-12-25 Claude 主对话", "2026-12-25 Claude 主对话"),
        ("就这样", "Codex 会话", "Codex 会话"),
        ("ok", "   ", "user_reply"),
        (QUOTE, None, "user_reply"),
    ],
)
def test_waive_accepts_quote_from_any_channel_with_optional_source(
    tmp_path: Path, quote: str, source: str | None, expected_source: str
) -> None:
    """任何渠道、简短直接回答（同意/可以/好/行/就这样/ok）及缺省或自带 --source 均放行，不查日志、不写 quote_plan_links。"""
    sc = _scene(tmp_path)
    out = uq.waive(sc.db, _env(sc), finding_id=sc.finding_id, quote=quote, source=source)
    assert out.outcome == uq.OUTCOME_RELEASED and out.released is True
    assert out.check_result == uq.CHECK_PROGRAM_ONLY
    assert out.check_model is None
    assert out.finding_id == sc.finding_id
    assert sc.finding_id in out.marked_finding_ids

    quotes = _rows(sc.db, "SELECT * FROM user_quotes")
    assert len(quotes) == 1
    row = quotes[0]
    assert row["purpose"] == uq.PURPOSE_WAIVE
    assert row["quote"] == quote
    assert row["source"] == expected_source
    assert row["check_result"] == uq.CHECK_PROGRAM_ONLY
    assert row["binding"] == uq.BINDING_TEXT
    assert row["rule_body_hash"] == "hash-68"
    assert row["quoted_at"] == sc.now
    assert _rows(sc.db, "SELECT * FROM quote_plan_links") == []
    assert _rows(sc.db, "SELECT status, binding, rule_body_hash FROM plan_findings WHERE id=?", (sc.finding_id,)) == [
        {"status": ps.FINDING_STATUS_WAIVED, "binding": uq.BINDING_TEXT, "rule_body_hash": "hash-68"}
    ]


@pytest.mark.parametrize(
    "bad_quote",
    [
        "",
        "   \t\n  ",
        "「」",
        "。。。？！",
        "使用者已同意",
        "「使用者已同意。」",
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
        "用户批准",
        "用户确认",
        "用戶確認",
        "经用户同意",
        "已获用户同意",
        "user agreed",
        "  User  Approved! ",
        "USER CONFIRMED.",
    ],
)
def test_waive_rejects_empty_quote_or_ai_paraphrase(tmp_path: Path, bad_quote: str) -> None:
    """空话和简/繁/英 AI 第三人称转述短句被拒收且不写库；非整句真实原话不被误拒。"""
    assert uq.is_ai_paraphrase(bad_quote) is True
    sc = _scene(tmp_path)
    before = _dump_db(sc.db)
    out = uq.waive(sc.db, _env(sc), finding_id=sc.finding_id, quote=bad_quote)
    assert out.outcome == uq.OUTCOME_REFUSED and out.released is False
    assert "AI 转述" in out.reason
    assert _dump_db(sc.db) == before

    # 非整句真实原话（以「用户确认……」或「使用者同意……」开头但表达了具体意思）不被误拒。
    for real_quote in (
        "用户确认这一条按旧流程走",
        "使用者同意了，但只限这份计划的第 1 部分",
        "user confirmed we can skip rollback here",
    ):
        assert uq.is_ai_paraphrase(real_quote) is False
    ok = uq.waive(sc.db, _env(sc), finding_id=sc.finding_id, quote="用户确认这一条按旧流程走", source="提问框")
    assert ok.outcome == uq.OUTCOME_RELEASED and ok.released is True


def test_continue_accepts_quote_without_log_scan(tmp_path: Path) -> None:
    """停下等使用者说继续以后，附上使用者原话直接登记 continue，不扫描对话日志、不派模型，并能放行下一次送审。"""
    sc = _scene(tmp_path, status="needs_user")
    uq.ask_user(
        sc.db,
        uq.NOTICE_KIND_ROUND_CAP,
        "第 1 部分到上限了，请使用者定。",
        plan_repo_root=str(sc.repo),
        plan_rel_path=REL,
        plan_part=1,
        now=sc.t0 + 50.0,
    )
    # 拒绝 AI 转述和空话。
    bad = uq.continue_round(
        sc.db, _env(sc), plan_repo_root=str(sc.repo), plan_rel_path=REL, plan_part=1, quote="使用者已同意"
    )
    assert bad.outcome == uq.OUTCOME_REFUSED and "AI 转述" in bad.reason
    assert _rows(sc.db, "SELECT * FROM user_quotes") == []

    # 接受任意渠道简短原话（含可选 source）。
    out = uq.continue_round(
        sc.db,
        _env(sc),
        plan_repo_root=str(sc.repo),
        plan_rel_path=REL,
        plan_part=1,
        quote="继续",
        source="提问框回答",
    )
    assert out.outcome == uq.OUTCOME_REGISTERED and out.check_result == uq.CHECK_PROGRAM_ONLY
    saved = _rows(sc.db, "SELECT * FROM user_quotes WHERE purpose='continue'")
    assert len(saved) == 1
    assert saved[0]["quote"] == "继续"
    assert saved[0]["source"] == "提问框回答"
    assert saved[0]["quoted_at"] == sc.now
    assert saved[0]["check_result"] == uq.CHECK_PROGRAM_ONLY
    with sc.db.readonly() as conn:
        threshold = ps.round_cap_threshold(conn, str(sc.repo), REL, 1)
        assert ps._continue_registered(conn, str(sc.repo), REL, 1, threshold) is True

    # 没停下等使用者说继续时拒收。
    sc2 = _scene(tmp_path / "not_cap", status="not_converged")
    refused = uq.continue_round(
        sc2.db, _env(sc2), plan_repo_root=str(sc2.repo), plan_rel_path=REL, plan_part=1, quote="继续"
    )
    assert refused.outcome == uq.OUTCOME_REFUSED and "停下等使用者说继续" in refused.reason


def test_waive_rejudges_and_marks_only_named_finding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """waive 只把被点名的那一个问题 ID 标成 waived，不连带历史或别的行，并调真实重算把最新一轮改通过。"""
    import test_plan_triple as tpt

    svc, repo, plan, _ = tpt._setup(tmp_path, monkeypatch, behavior={}, triple=True)
    db = svc.db
    rel = "wip/plan.md"
    raw = plan.read_bytes()
    sha1 = pt.part1_sha256(raw)
    sha_all = pr.compute_plan_body_fingerprint(plan).sha256

    # 第 1 轮和第 2 轮各报同一处第 57 条，加上不同小节的一处。
    r1 = _insert_review(db, str(repo), rel=rel, status="not_converged", round_no=1, created_at=100.0, plan_copy_path=str(plan))
    r2 = _insert_review(db, str(repo), rel=rel, status="not_converged", round_no=2, created_at=200.0, plan_copy_path=str(plan))
    with db.immediate() as conn:
        for rev in (r1, r2):
            rid = rev["id"]
            conn.execute(
                "UPDATE plan_reviews SET submitted_body_sha256=?, completed_body_sha256=?, completed_has_marker=1,"
                " part1_sha256=?, reason=? WHERE id=?",
                (sha_all, sha_all, sha1, pl.BLOCK_REASON_MUST_FIX, rid),
            )
            conn.execute(
                "UPDATE turns SET summary_json=? WHERE task_id=? AND turn_id=1",
                (json.dumps({"plan_review": {"block_codes": [pl.BLOCK_CODE_MUST_FIX], "round_cap": 3}}), rev["review_task_id"]),
            )
            conn.execute(
                "INSERT INTO plan_lanes(review_id, lane, status, model_family, model, created_at) VALUES (?, 'forward1', 'valid', 'claude-opus', 'opus', 200.0)",
                (rid,),
            )
            conn.execute(
                "INSERT INTO plan_lanes(review_id, lane, status, model_family, model, created_at) VALUES (?, 'adversary', 'valid', 'glm', 'glm-5', 200.0)",
                (rid,),
            )
    loc_same = pt.quote_place(57, SENTENCE, "逻辑步骤")
    loc_other = pt.quote_place(57, SENTENCE, "回退")
    f1 = _insert_finding(db, r1["id"], rule_id=57, locator=loc_same, created_at=100.0)
    f2 = _insert_finding(db, r2["id"], rule_id=57, locator=loc_same, created_at=200.0)
    f_other_round1 = _insert_finding(db, r1["id"], rule_id=57, locator=loc_other, created_at=100.0)

    book = SimpleNamespace(
        commit="c1",
        rules={57: SimpleNamespace(rule_id=57, body="规则 57 正文", body_hash="h57")},
        problems=(),
        checks={},
    )
    monkeypatch.setattr(ptr, "_load_rule_book", lambda _svc: book)

    def _rejudge(db_: Any, *, plan_repo_root: str, plan_rel_path: str, plan_part: int, **_kw: Any) -> Any:
        return ptr.rejudge_latest_round(svc, plan_repo_root, plan_rel_path, int(plan_part))

    env = uq.QuoteEnv(
        rule_lookup=lambda rid: book.rules.get(int(rid)),
        rejudge=_rejudge,
        now=300.0,
    )
    out = uq.waive(
        db,
        env,
        finding_id=f2,
        quote="这一处放行，我认的是规则的意思",
        source="2026-12-25 agy 对话",
    )
    assert out.outcome == uq.OUTCOME_RELEASED and out.released is True
    assert out.marked_finding_ids == (f2,)
    assert out.rejudge is not None and out.rejudge["called"] is True
    assert out.rejudge["result"]["rejudged"] is True and out.rejudge["result"]["passed"] is True

    # 只改被点名的 f2 为 waived 且 binding='meaning'；历史同位置的 f1 和不同小节的都保持 open。
    rows = {r["id"]: r for r in _rows(db, "SELECT id, status, binding, rule_body_hash FROM plan_findings")}
    assert rows[f2]["status"] == ps.FINDING_STATUS_WAIVED and rows[f2]["binding"] == uq.BINDING_MEANING
    assert rows[f1]["status"] == ps.FINDING_STATUS_OPEN and rows[f1]["binding"] is None
    assert rows[f_other_round1]["status"] == ps.FINDING_STATUS_OPEN
    # 最新一轮改成 converged；更早一轮不动。
    revs = {r["id"]: r for r in _rows(db, "SELECT id, status, converged FROM plan_reviews")}
    assert revs[r2["id"]]["status"] == "converged" and revs[r2["id"]]["converged"] == 1
    assert revs[r1["id"]]["status"] == "not_converged"

    # 文件改过后不再重算。
    plan.write_text(plan.read_text(encoding="utf-8") + "\n改动一行\n", encoding="utf-8")
    f_new = _insert_finding(db, r2["id"], rule_id=57, locator=loc_other, created_at=310.0)
    with db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET status='not_converged', converged=0 WHERE id=?", (r2["id"],))
    out2 = uq.waive(db, env, finding_id=f_new, quote="这一处也放行")
    assert out2.released is True and out2.rejudge is not None and out2.rejudge["called"] is False


def test_waive_refused_for_already_waived_or_unreadable_rule_book(tmp_path: Path) -> None:
    """已放行过、规则库读不到时拒收；规则库完整但该号作废时照常放行并提示已作废。"""
    sc = _scene(tmp_path)
    bad_env = _env(sc, rule_lookup=None, rule_problem="规则库读不到：missing.md")
    refused = uq.waive(sc.db, bad_env, finding_id=sc.finding_id, quote="可以放行")
    assert refused.outcome == uq.OUTCOME_REFUSED and "missing.md" in refused.reason

    # 规则库完整但第 68 条已作废：照常放行并提示已作废。
    void_env = _env(sc, rule_lookup=lambda _rid: None, rule_problem="")
    ok = uq.waive(sc.db, void_env, finding_id=sc.finding_id, quote="可以放行")
    assert ok.outcome == uq.OUTCOME_RELEASED and "第 68 条已作废" in ok.reason

    # 重复放行同一条：拒收。
    dup = uq.waive(sc.db, void_env, finding_id=sc.finding_id, quote="可以放行")
    assert dup.outcome == uq.OUTCOME_REFUSED and "已经放行过了" in dup.reason


def test_switch_off_and_part2_refuse_and_write_nothing(tmp_path: Path) -> None:
    """开关关着或第 2 部分：命令一律拒收，库里一个字不写。"""
    sc_off = _scene(tmp_path / "off", enable=False)
    before = _dump_db(sc_off.db)
    env_off = _env(sc_off)
    outs = [
        uq.waive(sc_off.db, env_off, finding_id=sc_off.finding_id, quote=QUOTE),
        uq.continue_round(sc_off.db, env_off, plan_repo_root=str(sc_off.repo), plan_rel_path=REL, plan_part=1, quote="继续"),
        uq.decide(sc_off.db, env_off, finding_id=sc_off.finding_id, quote=QUOTE, decision=uq.SIDE_AUTHOR),
    ]
    assert [o.outcome for o in outs] == [uq.OUTCOME_REFUSED] * 3
    assert _dump_db(sc_off.db) == before

    sc_p2 = _scene(tmp_path / "p2", enable=True, part=2)
    before2 = _dump_db(sc_p2.db)
    env_p2 = _env(sc_p2)
    outs2 = [
        uq.waive(sc_p2.db, env_p2, finding_id=sc_p2.finding_id, quote=QUOTE),
        uq.continue_round(sc_p2.db, env_p2, plan_repo_root=str(sc_p2.repo), plan_rel_path=REL, plan_part=2, quote="继续"),
        uq.decide(sc_p2.db, env_p2, finding_id=sc_p2.finding_id, quote=QUOTE, decision=uq.SIDE_AUTHOR),
    ]
    assert [o.outcome for o in outs2] == [uq.OUTCOME_REFUSED] * 3
    assert _dump_db(sc_p2.db) == before2


# ---------------------------------------------------------------------------
# 凭证脱敏与通知
# ---------------------------------------------------------------------------


def test_credentials_filtered_before_storing_and_in_notices(tmp_path: Path) -> None:
    """凭证样式的内容不进 user_quotes（含 --quote 和 --source）也不进 plan_notices；通知不附主对话打字提示。"""
    sc = _scene(tmp_path)
    out = uq.waive(
        sc.db,
        _env(sc),
        finding_id=sc.finding_id,
        quote=f"同意放行，测试密钥 {FAKE_KEY} 不要泄露",
        source=f"对话 {FAKE_BEARER}",
    )
    assert out.released is True
    row = _rows(sc.db, "SELECT quote, source FROM user_quotes")[0]
    assert FAKE_KEY not in row["quote"] and pl.REDACTED in row["quote"]
    assert FAKE_BEARER not in row["source"] and pl.REDACTED in row["source"]

    nid = uq.ask_user(
        sc.db,
        uq.NOTICE_KIND_ROUND_CAP,
        f"请定一下，注意 {FAKE_KEY}",
        plan_repo_root=str(sc.repo),
        plan_rel_path=REL,
        plan_part=1,
        now=sc.now,
    )
    body = _rows(sc.db, "SELECT body FROM plan_notices WHERE id=?", (nid,))[0]["body"]
    assert FAKE_KEY not in body and pl.REDACTED in body
    assert "请在 Claude 主对话里直接打字回答" not in body
    assert "提问框" not in body


def test_redaction_rules_fixed() -> None:
    """clean_text 直接委托 plan_lanes.redact_credentials，不另写规则。"""
    assert uq.clean_text(f"token={FAKE_KEY}") == pl.redact_credentials(f"token={FAKE_KEY}")
    assert FAKE_KEY not in uq.clean_text(f"token={FAKE_KEY}")
    assert uq.clean_text("这份计划可以不写回退办法") == "这份计划可以不写回退办法"


# ---------------------------------------------------------------------------
# decide 直接登记（无日志扫盘、无第三模型）
# ---------------------------------------------------------------------------


def test_decide_direct_without_log_scan_or_checker(tmp_path: Path) -> None:
    """decide 不查日志、不派核对模型，拒绝 AI 转述，记录使用者原话和出处。"""
    sc = _scene(tmp_path)
    oid = _insert_objection(sc.db, sc.finding_id, status=pr.OBJECTION_STATUS_TO_USER, created_at=sc.t0 + 5)

    bad = uq.decide(sc.db, _env(sc), finding_id=sc.finding_id, quote="使用者已同意", decision=uq.SIDE_AUTHOR)
    assert bad.outcome == uq.OUTCOME_REFUSED and "AI 转述" in bad.reason

    no_side = uq.decide(sc.db, _env(sc), finding_id=sc.finding_id, quote="这一条我判作者对")
    assert no_side.outcome == uq.OUTCOME_REFUSED

    ok = uq.decide(
        sc.db,
        _env(sc),
        finding_id=sc.finding_id,
        quote="这一条我判作者对",
        decision=uq.SIDE_AUTHOR,
        source="提问框回答",
    )
    assert ok.outcome == uq.OUTCOME_DECIDED and ok.side == uq.SIDE_AUTHOR
    obj = _rows(sc.db, "SELECT status, user_decision, decision_quote FROM plan_objections WHERE id=?", (oid,))[0]
    assert obj == {
        "status": pr.OBJECTION_STATUS_SETTLED,
        "user_decision": uq.DECISION_AUTHOR,
        "decision_quote": "这一条我判作者对",
    }
    q = _rows(sc.db, "SELECT purpose, quote, source FROM user_quotes WHERE id=?", (ok.quote_id,))[0]
    assert q == {"purpose": uq.PURPOSE_DECIDE, "quote": "这一条我判作者对", "source": "提问框回答"}


def test_decide_rollback_leaves_no_orphan_quote_when_already_decided(tmp_path: Path) -> None:
    """写原话行和写决定在同一事务里：异议刚被别处定过时整笔回滚，不留孤立的 user_quotes 行。"""
    sc = _scene(tmp_path)
    oid = _insert_objection(sc.db, sc.finding_id, status=pr.OBJECTION_STATUS_TO_USER, created_at=sc.t0 + 5)

    base_env = _env(sc)

    # 模拟并发：readonly 预检通过后、写事务开始前，异议已被别处结案。
    def _settle_concurrently(rule_id: int) -> Any:
        with sc.db.immediate() as conn:
            conn.execute(
                "UPDATE plan_objections SET status=?, user_decision=? WHERE id=?",
                (pr.OBJECTION_STATUS_SETTLED, uq.DECISION_REVIEWER, oid),
            )
        assert base_env.rule_lookup is not None
        return base_env.rule_lookup(rule_id)

    env = uq.QuoteEnv(
        rule_lookup=_settle_concurrently,
        rejudge=lambda _db, **_kw: {"passed": False, "reason": "r"},
    )
    out = uq.decide(
        sc.db,
        env,
        finding_id=sc.finding_id,
        quote="这一条我判作者对",
        decision=uq.SIDE_AUTHOR,
    )
    assert out.outcome == uq.OUTCOME_REFUSED and "刚被别处定过" in out.reason
    assert _rows(sc.db, "SELECT * FROM user_quotes") == []


# ---------------------------------------------------------------------------
# 命令行入口
# ---------------------------------------------------------------------------


def test_cli_waive_and_continue_without_author_family_and_with_optional_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI 的 waive / continue 不再要求 --author-family，--source 可选；空原话退码 2，AI 转述退码 1，成功退码 0。"""
    from agent_broker.config import PLAN_REVIEW_SETTINGS_ENV

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    monkeypatch.setenv(PLAN_REVIEW_SETTINGS_ENV, str(tmp_path / "plan_review.yaml"))
    sc = _scene(tmp_path)
    monkeypatch.setattr(uq, "build_env", lambda db, **_kw: _env(sc))

    def _run(*argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli_mod.main(["plan-review", *argv, "--state-dir", str(tmp_path)])
        return rc, out.getvalue(), err.getvalue()

    # 不带 --quote：参数错退出码 2。
    rc_empty, _o, _e = _run("waive", "--finding", str(sc.finding_id))
    assert rc_empty == 2

    # AI 转述：拒收退出码 1。
    rc_ai, out_ai, _e = _run("waive", "--finding", str(sc.finding_id), "--quote", "使用者說可以", "--json")
    assert rc_ai == 1 and json.loads(out_ai)["outcome"] == uq.OUTCOME_REFUSED

    # 正常放行：不带 --author-family，不带 --source 默认 user_reply，退出码 0。
    rc_ok, out_ok, err_ok = _run("waive", "--finding", str(sc.finding_id), "--quote", "可以", "--json")
    assert rc_ok == 0, (out_ok, err_ok)
    payload = json.loads(out_ok)
    assert payload["released"] is True and payload["outcome"] == uq.OUTCOME_RELEASED
    assert _rows(sc.db, "SELECT source FROM user_quotes WHERE id=?", (payload["quote_id"],))[0]["source"] == "user_reply"

    # continue：带 --source，退出码 0。
    monkeypatch.setattr(
        pr,
        "resolve_plan_identity",
        lambda raw, **_kw: SimpleNamespace(plan_repo_root=str(sc.repo), plan_rel_path=REL, submitted_path=str(sc.plan)),
    )
    with sc.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET status='needs_user' WHERE id=?", (sc.review["id"],))
    rc_c, out_c, err_c = _run(
        "continue", "--plan", str(sc.plan), "--part", "1", "--quote", "再审一轮", "--source", "agy 对话", "--json"
    )
    assert rc_c == 0, (out_c, err_c)
    c_payload = json.loads(out_c)
    assert c_payload["outcome"] == uq.OUTCOME_REGISTERED
    assert _rows(sc.db, "SELECT source FROM user_quotes WHERE id=?", (c_payload["quote_id"],))[0]["source"] == "agy 对话"


# ---------------------------------------------------------------------------
# status_overview（只读状态总览）
# ---------------------------------------------------------------------------


def _child(db: BrokerDB, parent_task: str, *, status: str, created_at: float, ended_at: float | None) -> None:
    tid = f"t-child-{next(_SEQ):04d}"
    with db.immediate() as conn:
        conn.execute(
            "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, parent_task_id,"
            " review_lane, created_at, updated_at) VALUES (?, 'plan_review', 'read_only', '/r', '/r', 'main', 'abc',"
            " ?, 'adversary', ?, ?)",
            (tid, parent_task, created_at, created_at),
        )
        conn.execute(
            "INSERT INTO turns(task_id, turn_id, prompt, status, created_at, ended_at) VALUES (?, 1, 'p', ?, ?, ?)",
            (tid, status, created_at, ended_at),
        )


def test_status_without_plan_lists_all_running_triple(tmp_path: Path) -> None:
    sc = _scene(tmp_path)
    a = _insert_review(sc.db, str(sc.repo), status="pending", created_at=sc.now - 60)
    b = _insert_review(sc.db, str(sc.repo), rel="wip/other/plan.md", part=2, status="pending", created_at=sc.now - 30)
    _child(sc.db, a["review_task_id"], status="running", created_at=sc.now - 50, ended_at=None)
    with sc.db.readonly() as conn:
        report = uq.status_overview(conn, now=sc.now)
    assert [r["review_id"] for r in report["running"]] == [a["id"], b["id"]]
    assert all(r["parent_gone"] is False for r in report["running"]) and report["stale"] == []
    assert sc.review["id"] not in [r["review_id"] for r in report["running"]]
    before = _dump_db(sc.db)
    with sc.db.readonly() as conn:
        uq.status_overview(conn, now=sc.now)
        uq.status_overview(conn, plan=str(sc.plan), now=sc.now)
    assert _dump_db(sc.db) == before


def test_status_marks_parent_gone(tmp_path: Path) -> None:
    sc = _scene(tmp_path)
    gone = _insert_review(sc.db, str(sc.repo), status="pending", created_at=sc.now - 3600)
    _child(sc.db, gone["review_task_id"], status="failed", created_at=sc.now - 3500, ended_at=sc.now - 660)
    fresh = _insert_review(sc.db, str(sc.repo), rel="wip/b/plan.md", status="pending", created_at=sc.now - 3600)
    _child(sc.db, fresh["review_task_id"], status="completed", created_at=sc.now - 3500, ended_at=sc.now - 120)
    busy = _insert_review(sc.db, str(sc.repo), rel="wip/c/plan.md", status="pending", created_at=sc.now - 3600)
    _child(sc.db, busy["review_task_id"], status="completed", created_at=sc.now - 3500, ended_at=sc.now - 3000)
    _child(sc.db, busy["review_task_id"], status="running", created_at=sc.now - 2900, ended_at=None)
    with sc.db.readonly() as conn:
        report = uq.status_overview(conn, now=sc.now, parent_gone_minutes=10)
    flags = {r["review_id"]: r["parent_gone"] for r in report["running"]}
    assert flags == {gone["id"]: True, fresh["id"]: False, busy["id"]: False}
    text = "\n".join(report["lines"])
    assert text.count("父进程已不在") == 1 and "直接重新送审" in text
    with sc.db.readonly() as conn:
        longer = uq.status_overview(conn, now=sc.now, parent_gone_minutes=30)
    assert {r["review_id"]: r["parent_gone"] for r in longer["running"]}[gone["id"]] is False


def test_status_after_resubmit_and_unified_objection_hint(tmp_path: Path) -> None:
    """旧父轮单独列；待核对与待使用者定异议统一提示用 plan-review decide 登记，不再出现旧复核/等模型核对提示。"""
    sc = _scene(tmp_path)
    old = _insert_review(sc.db, str(sc.repo), status="pending", created_at=sc.now - 7000)
    _child(sc.db, old["review_task_id"], status="failed", created_at=sc.now - 6900, ended_at=sc.now - 6000)
    new = _insert_review(sc.db, str(sc.repo), status="pending", created_at=sc.now - 100)
    _child(sc.db, new["review_task_id"], status="running", created_at=sc.now - 90, ended_at=None)
    f2 = _insert_finding(sc.db, sc.review["id"], rule_id=57, locator=pt.quote_place(57, SENTENCE, "回退"), created_at=sc.t0)
    _insert_objection(sc.db, sc.finding_id, status=pr.OBJECTION_STATUS_TO_USER, created_at=sc.t0 + 5)
    _insert_objection(sc.db, f2, status=pr.OBJECTION_STATUS_PENDING, created_at=sc.t0 + 6)
    with sc.db.readonly() as conn:
        everything = uq.status_overview(conn, now=sc.now)
        one = uq.status_overview(conn, plan=str(sc.plan), now=sc.now)
    assert [r["review_id"] for r in everything["running"]] == [new["id"]]
    assert [r["review_id"] for r in everything["stale"]] == [old["id"]]
    part1, part2 = one["parts"]
    assert "answered_waiting_check" not in part1
    assert part1["state"] == pr.PART_STATE_NOT_PASSED and part1["verdict_review_id"] == sc.review["id"]
    assert (part2["part"], part2["state"], part2["verdict_review_id"]) == (2, pr.PART_STATE_NOT_REVIEWED, None)
    text = "\n".join(one["lines"])
    assert text.count("等使用者定（可用 plan-review decide 登记）") == 2
    assert "复核没跑成的话" not in text and "等模型核对" not in text


def _legacy_row(
    sc: SimpleNamespace, *, part: int, status: str, created_at: float, rel: str = REL, reason: str | None = None
) -> dict[str, Any]:
    row = _insert_review(sc.db, str(sc.repo), rel=rel, part=part, status=status, created_at=created_at)
    with sc.db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET scheme='legacy', review_mode='dual', converged=?, counts_round=NULL, reason=? WHERE id=?",
            (1 if status == "converged" else 0, reason, row["id"]),
        )
    return row


def _dual_only_scene(tmp_path: Path) -> SimpleNamespace:
    sc = _scene(tmp_path)
    with sc.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET scheme='legacy', review_mode='dual', counts_round=NULL")
    return sc


def _cli_status(sc: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, *extra: str) -> str:
    from agent_broker.config import PLAN_REVIEW_SETTINGS_ENV

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    monkeypatch.setenv(PLAN_REVIEW_SETTINGS_ENV, str(sc.tmp / "plan_review.yaml"))
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert cli_mod.main(["plan-review", "status", *extra, "--state-dir", str(sc.tmp)]) == 0
    return buf.getvalue()


def test_status_finds_plan_without_triple_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sc = _dual_only_scene(tmp_path)
    p1 = _legacy_row(sc, part=1, status="converged", created_at=sc.t0 + 10)
    p2 = _legacy_row(sc, part=2, status="not_converged", created_at=sc.t0 + 20, reason="还剩 1 个 P1")
    out = _cli_status(sc, monkeypatch, "--plan", str(sc.plan))
    assert f"{REL} 第 1 部分：通过" in out
    assert f"{REL} 第 2 部分：没通过" in out and "还剩 1 个 P1" in out

    payload = json.loads(_cli_status(sc, monkeypatch, "--plan", str(sc.plan), "--json"))
    assert payload["reviews"] == [] and "pending_objections" not in payload
    assert [(p["part"], p["state"], p["verdict_review_id"]) for p in payload["parts"]] == [
        (1, pr.PART_STATE_PASSED, p1["id"]),
        (2, pr.PART_STATE_NOT_PASSED, p2["id"]),
    ]

    _legacy_row(sc, part=2, status="converged", created_at=sc.t0 + 30)
    _legacy_row(sc, part=2, status="part1_not_passed", created_at=sc.t0 + 40)
    assert f"{REL} 第 2 部分：通过" in _cli_status(sc, monkeypatch, "--plan", REL)
    assert _cli_status(sc, monkeypatch) == "没有正在跑的多路正反审核。\n"


def test_status_without_triple_rows_still_prints_pending_objections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sc = _dual_only_scene(tmp_path)
    _insert_objection(sc.db, sc.finding_id, status=pr.OBJECTION_STATUS_PENDING, created_at=sc.t0 + 5)
    out = _cli_status(sc, monkeypatch, "--plan", str(sc.plan))
    assert "第 1 部分：没通过" in out
    assert "还没定的异议 1 条" in out and f"F{sc.finding_id}" in out
    payload = json.loads(_cli_status(sc, monkeypatch, "--plan", str(sc.plan), "--json"))
    assert [row["finding_id"] for row in payload["pending_objections"]] == [sc.finding_id]


def test_status_plan_without_any_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sc = _dual_only_scene(tmp_path)
    assert _cli_status(sc, monkeypatch, "--plan", "wip/never/plan.md") == "这份计划没有审核记录。\n"
    payload = json.loads(_cli_status(sc, monkeypatch, "--plan", "wip/never/plan.md", "--json"))
    assert payload["parts"] == [] and payload["reviews"] == []


def test_status_marks_pre_enable_plan_with_only_dispatched_task_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """启用前派过活、但没审过也没合过的老计划：plan-review status 也写清「启用前已在做，照旧放行」。"""
    sc = _dual_only_scene(tmp_path)
    with sc.db.immediate() as conn:
        conn.execute("DELETE FROM plan_reviews")
        conn.execute(
            "INSERT OR REPLACE INTO runtime_flags(key, value, updated_at) VALUES (?, ?, ?)",
            (PLAN_GATE_REVIEW_SCHEME_FLAG_KEY, pr.REVIEW_SCHEME_TRIPLE, sc.t0 + 50.0),
        )
    # 启用前派过活：审核记录行建了，但这一轮没审出结果（被程序当场退回）。
    _legacy_row(sc, part=1, status="precheck_rejected", created_at=sc.t0 + 10.0)

    out = _cli_status(sc, monkeypatch, "--plan", str(sc.plan))
    assert "启用前已在做，照旧放行" in out
    payload = json.loads(_cli_status(sc, monkeypatch, "--plan", str(sc.plan), "--json"))
    part1 = next(p for p in payload["parts"] if p["part"] == 1)
    assert part1.get("pre_enable_in_flight") is True


def test_status_marks_pre_enable_in_flight_plan_even_after_precheck_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """启用前已在做的老计划：plan-review status 写清「启用前已在做，照旧放行」，
    被程序当场退回一次第 1 部分后不变，真审出结果后不再标放行。"""
    sc = _dual_only_scene(tmp_path)
    with sc.db.immediate() as conn:
        conn.execute("DELETE FROM plan_reviews")
        conn.execute(
            "INSERT OR REPLACE INTO runtime_flags(key, value, updated_at) VALUES (?, ?, ?)",
            (PLAN_GATE_REVIEW_SCHEME_FLAG_KEY, pr.REVIEW_SCHEME_TRIPLE, sc.t0 + 50.0),
        )
    _legacy_row(sc, part=2, status="converged", created_at=sc.t0 + 10.0)

    out = _cli_status(sc, monkeypatch, "--plan", str(sc.plan))
    assert f"{REL} 第 1 部分：没审过" in out and "启用前已在做，照旧放行" in out
    payload = json.loads(_cli_status(sc, monkeypatch, "--plan", str(sc.plan), "--json"))
    part1 = next(p for p in payload["parts"] if p["part"] == 1)
    assert part1.get("pre_enable_in_flight") is True

    _insert_review(sc.db, str(sc.repo), part=1, status="precheck_rejected", created_at=sc.t0 + 60.0)
    out_after_rej = _cli_status(sc, monkeypatch, "--plan", str(sc.plan))
    assert "启用前已在做，照旧放行" in out_after_rej

    _insert_review(sc.db, str(sc.repo), part=1, status="not_converged", created_at=sc.t0 + 70.0)
    out_after_verdict = _cli_status(sc, monkeypatch, "--plan", str(sc.plan))
    assert "启用前已在做，照旧放行" not in out_after_verdict


# ---------------------------------------------------------------------------
# T35d：单步细节文件状态查看（plan-review status --plan <单步文件>）
# ---------------------------------------------------------------------------

STEP_MAIN_REL = "wip/sample/plan.md"
STEP1_REL = "wip/sample/plan_steps/step1.md"
STEP2_REL = "wip/sample/plan_steps/step2.md"


def _make_step_main_text(step1_body: str = "输入原始报文，输出结构化记录。", step2_body: str = "输入结构化记录，输出汇总结果。") -> str:
    return (
        "# 样例主计划\n\n"
        "状态：第 1 部分已通过。\n\n"
        "## 第 1 部分：目的、方向、逻辑步骤\n\n"
        "### 目的\n\n"
        "把技术细节按逻辑步骤拆开。\n\n"
        "### 逻辑步骤\n\n"
        f"1. **解析步骤。** {step1_body}\n"
        f"2. **汇总步骤。** {step2_body}\n\n"
        "### 本计划原则快照\n\n"
        "- P36：一步一份细节。\n"
        f"{pt.PART1_END_MARKER}\n"
    )


def _make_step_detail_text(step_id: str, detail: str, *, include_marker: bool = True) -> str:
    marker_block = f"\n{pr.PLAN_BODY_END_MARKER}\n" if include_marker else "\n"
    return (
        f"# 步骤 {step_id} 技术细节\n\n"
        f"主计划：{STEP_MAIN_REL}\n"
        f"逻辑步骤：{step_id}\n\n"
        f"- 做什么：{detail}\n"
        f"{marker_block}"
    )


def _init_git_repo(repo: Path) -> None:
    import subprocess

    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)


def _record_part1_passed(db: BrokerDB, repo: Path, main_path: Path, *, created_at: float) -> dict[str, Any]:
    part1_sha, body_norm_sha = pr.fingerprints_to_store(main_path)
    fp = pr.compute_plan_body_fingerprint(main_path)
    row = _insert_review(db, str(repo), rel=STEP_MAIN_REL, part=1, status="converged", created_at=created_at)
    with db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET submitted_body_sha256=?, completed_body_sha256=?, "
            "submitted_has_marker=?, completed_has_marker=?, part1_sha256=?, body_norm_sha256=? WHERE id=?",
            (fp.sha256, fp.sha256, int(fp.has_marker), int(fp.has_marker), part1_sha, body_norm_sha, row["id"]),
        )
    return row


def _record_step_part2(
    db: BrokerDB,
    repo: Path,
    step_rel: str,
    step_path: Path,
    *,
    status: str = "converged",
    created_at: float,
    reason: str | None = None,
) -> dict[str, Any]:
    binding = pr.build_plan_review_binding(str(step_path), 2, base_repo_root=repo)
    row = _insert_review(db, str(repo), rel=step_rel, part=2, status=status, created_at=created_at)
    with db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET scheme='legacy', review_mode='dual', counts_round=NULL, "
            "submitted_body_sha256=?, completed_body_sha256=?, submitted_has_marker=?, completed_has_marker=?, "
            "part1_sha256=?, body_norm_sha256=?, converged=?, reason=? WHERE id=?",
            (
                binding.body_sha256,
                binding.body_sha256,
                int(binding.has_marker),
                int(binding.has_marker),
                binding.part1_sha256,
                binding.body_norm_sha256,
                1 if status == "converged" else 0,
                reason,
                row["id"],
            ),
        )
    return row


def _step_scene(tmp_path: Path) -> SimpleNamespace:
    db = BrokerDB(tmp_path / "state.db")
    _enable_triple(db, enabled=True)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    main_path = repo / STEP_MAIN_REL
    main_path.parent.mkdir(parents=True, exist_ok=True)
    main_path.write_text(_make_step_main_text(), encoding="utf-8")
    step1_path = repo / STEP1_REL
    step2_path = repo / STEP2_REL
    step1_path.parent.mkdir(parents=True, exist_ok=True)
    step1_path.write_text(_make_step_detail_text("1", "解析原始报文并校验字段。"), encoding="utf-8")
    step2_path.write_text(_make_step_detail_text("2", "按分组汇总并输出统计。"), encoding="utf-8")
    t0 = 1_700_000_000.0
    return SimpleNamespace(
        tmp=tmp_path,
        db=db,
        repo=repo,
        main_path=main_path,
        step1_path=step1_path,
        step2_path=step2_path,
        t0=t0,
        now=t0 + 200.0,
    )


def test_status_step_detail_unreviewed_passed_and_main_part1_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """plan-review status --plan <单步文件> 能看到本步过没过和主计划第 1 部分状态；查主计划行为不变。"""
    sc = _step_scene(tmp_path)
    _record_part1_passed(sc.db, sc.repo, sc.main_path, created_at=sc.t0 + 10.0)

    # 单步文件尚未审过，仍能看到主计划第 1 部分已通过、本步没审过。
    out_unrev = _cli_status(sc, monkeypatch, "--plan", str(sc.step1_path))
    assert f"主计划 {STEP_MAIN_REL} 第 1 部分：通过" in out_unrev
    assert f"{STEP1_REL}（步骤 1）第 2 部分：没审过" in out_unrev

    # 单步文件两路通过后，用绝对路径和相对路径查都能看到通过，且与 evaluate_plans_for_apply 一致。
    _record_step_part2(sc.db, sc.repo, STEP1_REL, sc.step1_path, status="converged", created_at=sc.t0 + 20.0)
    out_abs = _cli_status(sc, monkeypatch, "--plan", str(sc.step1_path))
    out_rel = _cli_status(sc, monkeypatch, "--plan", STEP1_REL)
    for out in (out_abs, out_rel):
        assert f"主计划 {STEP_MAIN_REL} 第 1 部分：通过" in out
        assert f"{STEP1_REL}（步骤 1）第 2 部分：通过" in out

    with sc.db.readonly() as conn:
        validated, rejection = pr.evaluate_plans_for_apply(
            conn, repo_root=sc.repo, plan_paths=[STEP1_REL], code_files=["src/a.py"]
        )
    assert rejection is None and validated is not None

    # 查主计划本身：行为不变（不把主计划当单步文件）。
    out_main = _cli_status(sc, monkeypatch, "--plan", str(sc.main_path))
    assert f"{STEP_MAIN_REL} 第 1 部分：通过" in out_main
    assert f"{STEP_MAIN_REL} 第 2 部分：没审过" in out_main
    assert "步骤 1" not in out_main

    # 主计划第 1 部分没通过时，单步状态也要如实显示主计划第 1 部分没通过。
    bad_p1 = _insert_review(sc.db, str(sc.repo), rel=STEP_MAIN_REL, part=1, status="not_converged", created_at=sc.t0 + 30.0)
    _insert_finding(sc.db, bad_p1["id"], created_at=sc.t0 + 30.0)
    out_p1_bad = _cli_status(sc, monkeypatch, "--plan", str(sc.step1_path))
    assert f"主计划 {STEP_MAIN_REL} 第 1 部分：没通过" in out_p1_bad
    assert f"{STEP1_REL}（步骤 1）第 2 部分：通过" in out_p1_bad

    # 只读核对：status_overview 不改库。
    before = _dump_db(sc.db)
    with sc.db.readonly() as conn:
        uq.status_overview(conn, plan=str(sc.step1_path), now=sc.now)
    assert _dump_db(sc.db) == before


def test_status_step_detail_detects_body_change_step_change_and_empty_step_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本步正文改过、主计划对应逻辑步骤改过或 part1_sha256 为空时，状态显示内容变过，与合入检查一致。"""
    sc = _step_scene(tmp_path)
    _record_part1_passed(sc.db, sc.repo, sc.main_path, created_at=sc.t0 + 10.0)
    _record_step_part2(sc.db, sc.repo, STEP1_REL, sc.step1_path, status="converged", created_at=sc.t0 + 20.0)
    p2_step2 = _record_step_part2(sc.db, sc.repo, STEP2_REL, sc.step2_path, status="converged", created_at=sc.t0 + 25.0)

    # 1. 只改步骤 1 细节正文 -> 步骤 1 显示内容变过，步骤 2 仍通过。
    original_step1 = sc.step1_path.read_text(encoding="utf-8")
    sc.step1_path.write_text(_make_step_detail_text("1", "改了步骤 1 的实现细节。"), encoding="utf-8")
    out_s1_body = _cli_status(sc, monkeypatch, "--plan", str(sc.step1_path))
    assert f"{STEP1_REL}（步骤 1）第 2 部分：内容变过" in out_s1_body and "本步细节正文" in out_s1_body
    out_s2_ok = _cli_status(sc, monkeypatch, "--plan", str(sc.step2_path))
    assert f"{STEP2_REL}（步骤 2）第 2 部分：通过" in out_s2_ok

    with sc.db.readonly() as conn:
        _, rej_body = pr.evaluate_plans_for_apply(
            conn, repo_root=sc.repo, plan_paths=[STEP1_REL], code_files=["src/a.py"]
        )
    assert rej_body is not None and rej_body[0] == "body_changed_after_review"

    # 恢复步骤 1 正文后，修改主计划第 1 部分里步骤 1 的文字并重过第 1 部分 -> 只步骤 1 失效，步骤 2 定住。
    sc.step1_path.write_text(original_step1, encoding="utf-8")
    sc.main_path.write_text(_make_step_main_text(step1_body="输入原始报文，输出带时间戳的结构化记录。"), encoding="utf-8")
    _record_part1_passed(sc.db, sc.repo, sc.main_path, created_at=sc.t0 + 40.0)

    out_s1_step = _cli_status(sc, monkeypatch, "--plan", str(sc.step1_path))
    assert f"主计划 {STEP_MAIN_REL} 第 1 部分：通过" in out_s1_step
    assert f"{STEP1_REL}（步骤 1）第 2 部分：内容变过" in out_s1_step and "对应逻辑步骤 1" in out_s1_step
    out_s2_still = _cli_status(sc, monkeypatch, "--plan", str(sc.step2_path))
    assert f"{STEP2_REL}（步骤 2）第 2 部分：通过" in out_s2_still

    with sc.db.readonly() as conn:
        _, rej_s1 = pr.evaluate_plans_for_apply(
            conn, repo_root=sc.repo, plan_paths=[STEP1_REL], code_files=["src/a.py"]
        )
        val_s2, rej_s2 = pr.evaluate_plans_for_apply(
            conn, repo_root=sc.repo, plan_paths=[STEP2_REL], code_files=["src/a.py"]
        )
    assert rej_s1 is not None and rej_s1[0] == "part1_step_changed_after_review"
    assert rej_s2 is None and val_s2 is not None

    # 3. part1_sha256 为空按不一致处理，状态显示内容变过。
    with sc.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET part1_sha256=NULL WHERE id=?", (p2_step2["id"],))
    out_s2_null = _cli_status(sc, monkeypatch, "--plan", str(sc.step2_path))
    assert f"{STEP2_REL}（步骤 2）第 2 部分：内容变过" in out_s2_null and "缺少主计划逻辑步骤 2 的指纹" in out_s2_null
    with sc.db.readonly() as conn:
        _, rej_null = pr.evaluate_plans_for_apply(
            conn, repo_root=sc.repo, plan_paths=[STEP2_REL], code_files=["src/a.py"]
        )
    assert rej_null is not None and rej_null[0] == "part1_step_changed_after_review"


def test_status_step_detail_invalid_header_missing_marker_not_converged_and_pre_enable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """单步头无效、缺结束标记、第 2 部分未收敛、以及主计划启用前已在途的场景都与合入判定一致。"""
    sc = _step_scene(tmp_path)
    # 主计划启用前已在途（未审第 1 部分、启用前已有记录）。
    with sc.db.immediate() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO runtime_flags(key, value, updated_at) VALUES (?, ?, ?)",
            (PLAN_GATE_REVIEW_SCHEME_FLAG_KEY, pr.REVIEW_SCHEME_TRIPLE, sc.t0 + 50.0),
        )
    _insert_review(sc.db, str(sc.repo), rel=STEP_MAIN_REL, part=2, status="converged", created_at=sc.t0 + 10.0)
    with sc.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET scheme='legacy', review_mode='dual', counts_round=NULL")

    _record_step_part2(
        sc.db, sc.repo, STEP1_REL, sc.step1_path, status="not_converged", created_at=sc.t0 + 60.0, reason="还剩 1 个 P1"
    )
    out_nc = _cli_status(sc, monkeypatch, "--plan", str(sc.step1_path))
    assert f"主计划 {STEP_MAIN_REL} 第 1 部分：没审过" in out_nc and "启用前已在做，照旧放行" in out_nc
    assert f"{STEP1_REL}（步骤 1）第 2 部分：没通过" in out_nc and "还剩 1 个 P1" in out_nc

    # 审过后删掉正文结束标记 -> 报缺少正文结束标记，与合入检查一致。
    _record_step_part2(sc.db, sc.repo, STEP1_REL, sc.step1_path, status="converged", created_at=sc.t0 + 70.0)
    sc.step1_path.write_text(_make_step_detail_text("1", "解析原始报文并校验字段。", include_marker=False), encoding="utf-8")
    out_no_marker = _cli_status(sc, monkeypatch, "--plan", str(sc.step1_path))
    assert f"{STEP1_REL}（步骤 1）第 2 部分：缺少正文结束标记" in out_no_marker
    with sc.db.readonly() as conn:
        _, rej_marker = pr.evaluate_plans_for_apply(
            conn, repo_root=sc.repo, plan_paths=[STEP1_REL], code_files=["src/a.py"]
        )
    assert rej_marker is not None and rej_marker[0] == "missing_body_marker"

    # 单步头无效（找不到步骤 99）-> 报单步文件头无效，与合入检查一致。
    bad_step_path = sc.repo / "wip/sample/plan_steps/bad.md"
    bad_step_path.write_text(_make_step_detail_text("99", "不存在的步骤。"), encoding="utf-8")
    out_bad = _cli_status(sc, monkeypatch, "--plan", str(bad_step_path))
    assert "单步文件头无效" in out_bad and "99" in out_bad
    with sc.db.readonly() as conn:
        _, rej_bad = pr.evaluate_plans_for_apply(
            conn, repo_root=sc.repo, plan_paths=[str(bad_step_path)], code_files=["src/a.py"]
        )
    assert rej_bad is not None and rej_bad[0] == "invalid_step_detail"


# ---------------------------------------------------------------------------
# 步骤 2（T2.1）：plan-review small-edit（第 1 部分小改动附原话登记免重审）
# ---------------------------------------------------------------------------


def _make_whole_plan_text(
    *,
    status_line: str = "状态：第 1 部分已通过。",
    purpose: str = "把技术细节按逻辑步骤拆开。",
    step1: str = "输入原始报文，输出结构化记录。",
    step2: str = "输入结构化记录，输出汇总结果。",
    part2_body: str = "整份第 2 部分实施细节。",
    part1_marker: str = pt.PART1_END_MARKER,
    extra_marker: str = "",
    marker_before_snapshot: bool = False,
) -> str:
    snap_block = (
        "### 本计划原则快照\n\n"
        "- P1：照使用者原话做。\n"
    )
    if marker_before_snapshot:
        part1_tail = f"{part1_marker}\n{snap_block}{extra_marker}"
    else:
        part1_tail = f"{snap_block}{part1_marker}\n{extra_marker}"
    return (
        "# 样例主计划\n\n"
        f"{status_line}\n\n"
        "## 第 1 部分：目的、方向、逻辑步骤\n\n"
        "### 目的\n\n"
        f"{purpose}\n\n"
        "### 逻辑步骤\n\n"
        f"1. **解析步骤。** {step1}\n"
        f"2. **汇总步骤。** {step2}\n\n"
        f"{part1_tail}\n"
        "## 第 2 部分\n\n"
        f"{part2_body}\n\n"
        f"{pr.PLAN_BODY_END_MARKER}\n"
        "## 评审记录\n初始。\n"
    )


def _cli_small_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *args: str
) -> tuple[int, str, str]:
    from agent_broker.config import PLAN_REVIEW_SETTINGS_ENV

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    monkeypatch.setenv(PLAN_REVIEW_SETTINGS_ENV, str(tmp_path / "plan_review.yaml"))
    out_buf, err_buf = io.StringIO(), io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        rc = cli_mod.main(["plan-review", "small-edit", *args, "--state-dir", str(tmp_path)])
    return rc, out_buf.getvalue(), err_buf.getvalue()


def test_small_edit_refusals_b1_b2_b3_b4_b5(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖 B1 开关未开、B2 空话/AI转述、B3 单步/缺重复/错位标记/非UTF-8、B4 从未过审、B5 当前已通过无改动（含只改状态行）。"""
    sc = _step_scene(tmp_path)
    sc.main_path.write_text(_make_whole_plan_text(), encoding="utf-8")
    env = _env(sc)

    # B1: 开关关闭或 scheme=legacy -> 拒收且库里一字不写
    for enabled, scheme in ((False, pr.REVIEW_SCHEME_TRIPLE), (True, pr.REVIEW_SCHEME_LEGACY)):
        _enable_triple(sc.db, enabled=enabled, scheme=scheme)
        before = _dump_db(sc.db)
        out = uq.small_edit(
            sc.db, env,
            plan_repo_root=str(sc.repo.resolve()),
            plan_rel_path=STEP_MAIN_REL,
            plan_path=sc.main_path,
            quote="只是改了个标题，不用重审",
        )
        assert out.outcome == uq.OUTCOME_REFUSED and "开关关着" in out.reason
        assert _dump_db(sc.db) == before

    _enable_triple(sc.db, enabled=True, scheme=pr.REVIEW_SCHEME_TRIPLE)
    repo_root = str(sc.repo.resolve())

    # B2: 空话、纯标点、简繁英 AI 转述句 -> 拒收且库里一字不写
    for bad_quote in ("", "   ", "。。。！？", "使用者已同意", "使用者確認", "user approved", "User Confirmed."):
        before = _dump_db(sc.db)
        out = uq.small_edit(
            sc.db, env,
            plan_repo_root=repo_root,
            plan_rel_path=STEP_MAIN_REL,
            plan_path=sc.main_path,
            quote=bad_quote,
        )
        assert out.outcome == uq.OUTCOME_REFUSED and out.reason == uq.AI_PARAPHRASE_REASON
        assert _dump_db(sc.db) == before

    # B4: 从未通过第 1 部分审核（无记录、仅第 2 部分通过、第 1 部分仅非通过状态）-> 拒收
    before = _dump_db(sc.db)
    out_none = uq.small_edit(
        sc.db, env, plan_repo_root=repo_root, plan_rel_path=STEP_MAIN_REL, plan_path=sc.main_path, quote="不用重审"
    )
    assert out_none.outcome == uq.OUTCOME_REFUSED and "从未通过过第 1 部分审核" in out_none.reason
    assert _dump_db(sc.db) == before

    _record_step_part2(sc.db, sc.repo.resolve(), STEP1_REL, sc.step1_path, status="converged", created_at=sc.t0 + 1)
    for non_pass_status in (
        "not_converged", "needs_user", "precheck_rejected", "lanes_incomplete", "advisory", "failed", "cancelled", "pending"
    ):
        _insert_review(sc.db, repo_root, rel=STEP_MAIN_REL, part=1, status=non_pass_status, created_at=sc.t0 + 2)
    before = _dump_db(sc.db)
    out_never = uq.small_edit(
        sc.db, env, plan_repo_root=repo_root, plan_rel_path=STEP_MAIN_REL, plan_path=sc.main_path, quote="小改动不用重审"
    )
    assert out_never.outcome == uq.OUTCOME_REFUSED and "从未通过过第 1 部分审核" in out_never.reason
    assert _dump_db(sc.db) == before

    # B5: 通过后未改动，或只改固定格式状态行 -> 拒收
    _record_part1_passed(sc.db, sc.repo.resolve(), sc.main_path, created_at=sc.t0 + 10)
    before = _dump_db(sc.db)
    out_same = uq.small_edit(
        sc.db, env, plan_repo_root=repo_root, plan_rel_path=STEP_MAIN_REL, plan_path=sc.main_path, quote="不用重审"
    )
    assert out_same.outcome == uq.OUTCOME_REFUSED and "已通过且无改动" in out_same.reason
    assert _dump_db(sc.db) == before

    sc.main_path.write_text(_make_whole_plan_text(status_line="状态：第 2 部分审核中。"), encoding="utf-8")
    before = _dump_db(sc.db)
    out_status_only = uq.small_edit(
        sc.db, env, plan_repo_root=repo_root, plan_rel_path=STEP_MAIN_REL, plan_path=sc.main_path, quote="改了状态行免重审"
    )
    assert out_status_only.outcome == uq.OUTCOME_REFUSED and "已通过且无改动" in out_status_only.reason
    assert _dump_db(sc.db) == before

    # B3: 传入单步文件、非法单步头、缺/重/错位 plan-part1-end、非 UTF-8 文件 -> 拒收且不写库
    before = _dump_db(sc.db)
    out_step = uq.small_edit(
        sc.db, env, plan_repo_root=repo_root, plan_rel_path=STEP1_REL, plan_path=sc.step1_path, quote="不用重审"
    )
    assert out_step.outcome == uq.OUTCOME_REFUSED and STEP_MAIN_REL in out_step.reason
    assert _dump_db(sc.db) == before

    bad_hdr = sc.repo / "wip/sample/plan_steps/bad_hdr.md"
    bad_hdr.write_text("主计划：wip/sample/plan.md\n\n缺少逻辑步骤行。\n", encoding="utf-8")
    out_bad_hdr = uq.small_edit(
        sc.db, env, plan_repo_root=repo_root, plan_rel_path="wip/sample/plan_steps/bad_hdr.md", plan_path=bad_hdr, quote="不用重审"
    )
    assert out_bad_hdr.outcome == uq.OUTCOME_REFUSED
    assert _dump_db(sc.db) == before

    for bad_text in (
        _make_whole_plan_text(purpose="改动1", part1_marker=""),
        _make_whole_plan_text(purpose="改动2", extra_marker=f"{pt.PART1_END_MARKER}\n"),
        _make_whole_plan_text(purpose="改动3", marker_before_snapshot=True),
    ):
        sc.main_path.write_text(bad_text, encoding="utf-8")
        out_m = uq.small_edit(
            sc.db, env, plan_repo_root=repo_root, plan_rel_path=STEP_MAIN_REL, plan_path=sc.main_path, quote="不用重审"
        )
        assert out_m.outcome == uq.OUTCOME_REFUSED and "plan-part1-end" in out_m.reason
        assert _dump_db(sc.db) == before

    sc.main_path.write_bytes(b"\xff\xfe\x00invalid-utf8")
    out_bin = uq.small_edit(
        sc.db, env, plan_repo_root=repo_root, plan_rel_path=STEP_MAIN_REL, plan_path=sc.main_path, quote="不用重审"
    )
    assert out_bin.outcome == uq.OUTCOME_REFUSED and "读不出来" in out_bin.reason
    assert _dump_db(sc.db) == before


def test_small_edit_b6_b7_zombie_late_settlement_revert_consecutive_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """覆盖凭证脱敏、僵尸父轮与晚结案不反盖、失败重审覆盖与改回旧版 H0/H1、连续多次小改动及删标记重拦。"""
    sc = _step_scene(tmp_path)
    repo_root = str(sc.repo.resolve())
    h0_text = _make_whole_plan_text(purpose="初始目的 H0。")
    sc.main_path.write_text(h0_text, encoding="utf-8")
    p1_base = _record_part1_passed(sc.db, sc.repo.resolve(), sc.main_path, created_at=sc.t0 + 10)

    # 历史存在僵尸 parent_gone（pending 且子任务早已失败）和旧 queued 父轮，以及在途未结案轮
    zombie = _insert_review(sc.db, repo_root, rel=STEP_MAIN_REL, part=1, status="pending", created_at=sc.t0 + 15)
    _child(sc.db, zombie["review_task_id"], status="failed", created_at=sc.t0 + 16, ended_at=sc.t0 + 20)
    inflight = _insert_review(sc.db, repo_root, rel=STEP_MAIN_REL, part=1, status="queued", created_at=sc.t0 + 25)

    # 改稿 H1 并用带凭证的原话与出处登记小改动
    h1_text = _make_whole_plan_text(purpose="微调目的 H1。")
    sc.main_path.write_text(h1_text, encoding="utf-8")
    h1_sha = pt.part1_sha256(sc.main_path.read_bytes())
    before_pr = _rows(sc.db, "SELECT * FROM plan_reviews ORDER BY id")
    before_tasks = _rows(sc.db, "SELECT * FROM tasks ORDER BY task_id")
    before_turns = _rows(sc.db, "SELECT * FROM turns ORDER BY task_id, turn_id")

    out1 = uq.small_edit(
        sc.db, _env(sc),
        plan_repo_root=repo_root,
        plan_rel_path=STEP_MAIN_REL,
        plan_path=sc.main_path,
        quote=f"改一句话不用重审 {FAKE_KEY}",
        source=f"终端 {FAKE_BEARER}",
    )
    assert out1.outcome == uq.OUTCOME_REGISTERED
    assert out1.part1_sha256 == h1_sha
    assert out1.base_review_id == p1_base["id"]
    assert out1.after_review_id == inflight["id"]

    # 绝不往 plan_reviews / tasks / turns 插假行
    assert _rows(sc.db, "SELECT * FROM plan_reviews ORDER BY id") == before_pr
    assert _rows(sc.db, "SELECT * FROM tasks ORDER BY task_id") == before_tasks
    assert _rows(sc.db, "SELECT * FROM turns ORDER BY task_id, turn_id") == before_turns

    # 凭证脱敏核实
    qrow = _rows(sc.db, "SELECT * FROM user_quotes WHERE id=?", (out1.quote_id,))[0]
    assert qrow["purpose"] == uq.PURPOSE_SMALL_EDIT
    assert FAKE_KEY not in qrow["quote"] and FAKE_BEARER not in qrow["source"]
    assert qrow["part1_sha256"] == h1_sha and qrow["after_review_id"] == inflight["id"]

    # 在途旧轮（id <= after_review_id）晚结案变成 not_converged，绝不反盖本次 small_edit！
    with sc.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET status='not_converged', converged=0 WHERE id=?", (inflight["id"],))
    with sc.db.readonly() as conn:
        st = pr.query_plan_part_state(conn, repo_root, STEP_MAIN_REL, 1, plan_path=sc.main_path)
    assert st.passed is True and st.small_edit is not None and st.small_edit["quote_id"] == out1.quote_id

    # 未再改稿重复登记 -> B5 拒收
    out_dup = uq.small_edit(
        sc.db, _env(sc),
        plan_repo_root=repo_root, plan_rel_path=STEP_MAIN_REL, plan_path=sc.main_path, quote="再来一次"
    )
    assert out_dup.outcome == uq.OUTCOME_REFUSED and "已通过且无改动" in out_dup.reason

    # 连续小改动 H1 -> H2：改稿后自动重新拦截（changed），再登记成功且保留完整轨迹
    h2_text = _make_whole_plan_text(purpose="微调目的 H2。")
    sc.main_path.write_text(h2_text, encoding="utf-8")
    h2_sha = pt.part1_sha256(sc.main_path.read_bytes())
    with sc.db.readonly() as conn:
        st_changed = pr.query_plan_part_state(conn, repo_root, STEP_MAIN_REL, 1, plan_path=sc.main_path)
    assert st_changed.state == pr.PART_STATE_CHANGED

    out2 = uq.small_edit(
        sc.db, _env(sc),
        plan_repo_root=repo_root, plan_rel_path=STEP_MAIN_REL, plan_path=sc.main_path, quote="这次 H2 也不用重审"
    )
    assert out2.outcome == uq.OUTCOME_REGISTERED and out2.part1_sha256 == h2_sha
    assert out2.quote_id != out1.quote_id
    with sc.db.readonly() as conn:
        st_h2 = pr.query_plan_part_state(conn, repo_root, STEP_MAIN_REL, 1, plan_path=sc.main_path)
    assert st_h2.passed is True and st_h2.small_edit is not None and st_h2.small_edit["quote_id"] == out2.quote_id

    # 登记后若删掉 plan-part1-end 标记（即使正文末尾删标记指纹巧合不变），query_plan_part_state 也必须报 changed！
    sc.main_path.write_text(_make_whole_plan_text(purpose="微调目的 H2。", part1_marker=""), encoding="utf-8")
    with sc.db.readonly() as conn:
        st_no_mark = pr.query_plan_part_state(conn, repo_root, STEP_MAIN_REL, 1, plan_path=sc.main_path)
    assert st_no_mark.state == pr.PART_STATE_CHANGED and "结束标记" in st_no_mark.reason

    # 场景：H0 过审 -> H1 重审失败(not_converged/needs_user/precheck_rejected) -> 改回 H0 也能登记解除拦截；
    # 场景：H0 -> H1 登记 -> H2 重审失败 -> 改回 H1 也能登记解除拦截！
    for fail_status in ("not_converged", "needs_user", "precheck_rejected"):
        fail_row = _insert_review(sc.db, repo_root, rel=STEP_MAIN_REL, part=1, status=fail_status, created_at=sc.t0 + 50)
        sc.main_path.write_text(h0_text, encoding="utf-8")
        with sc.db.readonly() as conn:
            st_fail = pr.query_plan_part_state(conn, repo_root, STEP_MAIN_REL, 1, plan_path=sc.main_path)
        assert st_fail.passed is False
        out_rev_h0 = uq.small_edit(
            sc.db, _env(sc),
            plan_repo_root=repo_root, plan_rel_path=STEP_MAIN_REL, plan_path=sc.main_path,
            quote=f"改回 H0 跳过 {fail_status} 重审",
        )
        assert out_rev_h0.outcome == uq.OUTCOME_REGISTERED
        assert out_rev_h0.after_review_id == fail_row["id"]
        with sc.db.readonly() as conn:
            assert pr.query_plan_part_state(conn, repo_root, STEP_MAIN_REL, 1, plan_path=sc.main_path).passed is True

    # H2 失败后改回前一次登记版 H1 再登记
    sc.main_path.write_text(h1_text, encoding="utf-8")
    out_h1_again = uq.small_edit(
        sc.db, _env(sc), plan_repo_root=repo_root, plan_rel_path=STEP_MAIN_REL, plan_path=sc.main_path, quote="切回 H1"
    )
    assert out_h1_again.outcome == uq.OUTCOME_REGISTERED
    fail_h2 = _insert_review(sc.db, repo_root, rel=STEP_MAIN_REL, part=1, status="needs_user", created_at=sc.t0 + 90)
    with sc.db.readonly() as conn:
        assert pr.query_plan_part_state(conn, repo_root, STEP_MAIN_REL, 1, plan_path=sc.main_path).passed is False
    out_rev_h1 = uq.small_edit(
        sc.db, _env(sc), plan_repo_root=repo_root, plan_rel_path=STEP_MAIN_REL, plan_path=sc.main_path, quote="回退到 H1 免重审"
    )
    assert out_rev_h1.outcome == uq.OUTCOME_REGISTERED and out_rev_h1.after_review_id == fail_h2["id"]
    with sc.db.readonly() as conn:
        assert pr.query_plan_part_state(conn, repo_root, STEP_MAIN_REL, 1, plan_path=sc.main_path).passed is True


def test_small_edit_cli_exit_codes_json_and_status_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """校验 CLI 退出码 0/1/2、精确中文参数错误、--json 结构以及 plan-review status 主计划/单步/整份第 2 部分展示。"""
    sc = _step_scene(tmp_path)
    repo_root = str(sc.repo.resolve())
    sc.main_path.write_text(_make_whole_plan_text(purpose="初版目的。"), encoding="utf-8")
    p1_row = _record_part1_passed(sc.db, sc.repo.resolve(), sc.main_path, created_at=sc.t0 + 10)
    # 登记小改动前先让整份第 2 部分与单步第 2 部分均收敛
    p2_whole = _record_step_part2(sc.db, sc.repo.resolve(), STEP_MAIN_REL, sc.main_path, status="converged", created_at=sc.t0 + 20)
    _record_step_part2(sc.db, sc.repo.resolve(), STEP1_REL, sc.step1_path, status="converged", created_at=sc.t0 + 25)
    assert p2_whole["id"] > 0

    # 参数错误退出码 2（断言精确中文错误细节，确保旧代码先红）
    rc_no_quote, _, err_no_quote = _cli_small_edit(sc.tmp, monkeypatch, "--plan", str(sc.main_path))
    assert rc_no_quote == 2 and "plan-review small-edit 要带 --quote" in err_no_quote

    rc_blank_quote, _, err_blank_quote = _cli_small_edit(sc.tmp, monkeypatch, "--plan", str(sc.main_path), "--quote", "   ")
    assert rc_blank_quote == 2 and "plan-review small-edit 要带 --quote" in err_blank_quote

    rc_no_plan, _, err_no_plan = _cli_small_edit(sc.tmp, monkeypatch, "--quote", "小改动免重审")
    assert rc_no_plan == 2 and "plan-review small-edit 要带 --plan" in err_no_plan

    rc_missing_file, _, err_missing_file = _cli_small_edit(
        sc.tmp, monkeypatch, "--plan", str(sc.repo / "wip/does_not_exist.md"), "--quote", "小改动免重审"
    )
    assert rc_missing_file == 2 and "计划路径认不出来" in err_missing_file

    # 业务拒收退出码 1（当前无改动）
    rc_refuse, out_refuse, _ = _cli_small_edit(
        sc.tmp, monkeypatch, "--plan", str(sc.main_path), "--quote", "没改也要登记"
    )
    assert rc_refuse == 1 and "plan-review small-edit：没登记。" in out_refuse

    # 修改主计划第 1 部分目的后，CLI 登记成功退出码 0（带 --json 与文本模式均验证）
    sc.main_path.write_text(_make_whole_plan_text(purpose="微调了目的描述。"), encoding="utf-8")
    rc_ok, out_ok, err_ok = _cli_small_edit(
        sc.tmp, monkeypatch,
        "--plan", str(sc.main_path),
        "--quote", "只改了目的措辞，不用重审第 1 部分",
        "--source", "主对话",
        "--json",
    )
    assert rc_ok == 0, (out_ok, err_ok)
    payload = json.loads(out_ok)
    assert payload["action"] == "small-edit"
    assert payload["outcome"] == uq.OUTCOME_REGISTERED
    assert payload["check_result"] == uq.CHECK_PROGRAM_ONLY
    assert payload["base_review_id"] == p1_row["id"]
    assert payload["part1_sha256"] == pt.part1_sha256(sc.main_path.read_bytes())
    assert isinstance(payload["quote_id"], int) and payload["quote_id"] > 0

    # plan-review status 主计划：第 1 部分通过并标明原话 #N；整份第 2 部分因正文含第 1 部分同步显示「内容变过」
    st_text = _cli_status(sc, monkeypatch, "--plan", str(sc.main_path))
    assert f"{STEP_MAIN_REL} 第 1 部分：通过（已凭使用者原话登记第 1 部分小改动，免重审（原话 #{payload['quote_id']}））" in st_text
    assert f"{STEP_MAIN_REL} 第 2 部分：内容变过" in st_text and "正文在审核之后改过，需重审第 2 部分" in st_text

    st_json = json.loads(_cli_status(sc, monkeypatch, "--plan", str(sc.main_path), "--json"))
    p1_info = next(p for p in st_json["parts"] if p["part"] == 1)
    p2_info = next(p for p in st_json["parts"] if p["part"] == 2)
    assert p1_info["state"] == pr.PART_STATE_PASSED
    assert p1_info["verdict_status"] == "converged"
    assert p1_info["open_findings"] == []
    assert p1_info["small_edit"]["quote_id"] == payload["quote_id"]
    assert p2_info["state"] == pr.PART_STATE_CHANGED

    # 单步文件 status：主计划第 1 部分通过（含小改动说明），未改步骤的第 2 部分仍通过
    st_step = _cli_status(sc, monkeypatch, "--plan", str(sc.step1_path))
    assert f"主计划 {STEP_MAIN_REL} 第 1 部分：通过（已凭使用者原话登记第 1 部分小改动，免重审（原话 #{payload['quote_id']}））" in st_step
    assert f"{STEP1_REL}（步骤 1）第 2 部分：通过" in st_step

    # 二次改第 1 部分后：文本模式 CLI 登记校验 + status 显示「内容变过（计划在登记小改动之后又改过）」
    sc.main_path.write_text(_make_whole_plan_text(purpose="第二次微调目的。"), encoding="utf-8")
    st_changed = _cli_status(sc, monkeypatch, "--plan", str(sc.main_path))
    assert f"{STEP_MAIN_REL} 第 1 部分：内容变过（计划在登记小改动之后又改过）" in st_changed
    st_changed_json = json.loads(_cli_status(sc, monkeypatch, "--plan", str(sc.main_path), "--json"))
    p1_chg = next(p for p in st_changed_json["parts"] if p["part"] == 1)
    assert p1_chg["state"] == pr.PART_STATE_CHANGED and p1_chg["small_edit"]["quote_id"] == payload["quote_id"]

    rc_text_ok, out_text_ok, _ = _cli_small_edit(
        sc.tmp, monkeypatch, "--plan", str(sc.main_path), "--quote", "第二次改动也免重审"
    )
    assert rc_text_ok == 0
    assert "plan-review small-edit：登记了。" in out_text_ok
    assert "原话 #" in out_text_ok and "第 1 部分指纹" in out_text_ok and f"原过审审核 #{p1_row['id']}" in out_text_ok

    # 整份计划文件丢失时，plan-review status 对第 2 部分也报内容变过（文件不存在）
    saved_text = sc.main_path.read_text(encoding="utf-8")
    sc.main_path.unlink()
    try:
        st_missing = _cli_status(sc, monkeypatch, "--plan", STEP_MAIN_REL)
        assert f"{STEP_MAIN_REL} 第 2 部分：内容变过" in st_missing and "计划文件不存在" in st_missing
    finally:
        sc.main_path.write_text(saved_text, encoding="utf-8")


def test_regression_worker_env_blocks_small_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T2.6 回归验证：AGENT_BROKER_WORKER=1 子代理环境下调 plan-review small-edit 被既有守卫退码 2 + safety_violation 拦下。"""
    sc = _step_scene(tmp_path)
    sc.main_path.write_text(_make_whole_plan_text(purpose="初版。"), encoding="utf-8")
    _record_part1_passed(sc.db, sc.repo.resolve(), sc.main_path, created_at=sc.t0 + 10)
    sc.main_path.write_text(_make_whole_plan_text(purpose="微调。"), encoding="utf-8")
    before = _dump_db(sc.db)

    monkeypatch.setenv("AGENT_BROKER_WORKER", "1")
    out_buf, err_buf = io.StringIO(), io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        rc = cli_mod.main(
            [
                "plan-review",
                "small-edit",
                "--plan",
                str(sc.main_path),
                "--quote",
                "子代理不应能登记",
                "--state-dir",
                str(sc.tmp),
            ]
        )
    assert rc == 2
    err_payload = json.loads(err_buf.getvalue())
    assert err_payload["error_code"] == "safety_violation"
    assert _dump_db(sc.db) == before



