"""程序题单元测试、本地诊断命令与通知测试（计划 4.11，T32e）。

按 T32e / P27 口径：
- 20 份程序题直接作为普通 pytest 参数化单元测试运行（调用 plan_text.evaluate_part1），不依赖外部规则仓指纹；
- 启用多路正反审核不再卡考试成绩与能用名单；
- `plan-exam` 仅保留本地诊断命令 `program` 与只读 `status`，不再保留 `run` / `import` / `approve` / `revoke`。
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

import pytest

from agent_broker import analytics
from agent_broker import plan_exam as px
from agent_broker import plan_lanes as pl
from agent_broker import plan_review as pr
from agent_broker import plan_text as ptext
from agent_broker import rule_book as rb
from agent_broker.config import PlanReviewSettings
from agent_broker.db import BrokerDB

RULES = {
    57: "计划要先写清目的，再写方向。",
    60: "计划要写明出错时怎么兜底。",
    152: "给人审的部分不放代码、命令或正则。",
}

SETTINGS = PlanReviewSettings(exam_max_false_positives=0.5)

_PACKAGED_PROGRAM_PAPERS = px.papers_for_lane(px.load_papers(), px.LANE_PROGRAM)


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
    import test_rule_book as trb

    lines = "".join(f"- 第 {i} 条：{b}\n" for i, b in (bodies or RULES).items())
    return {"rules/backbone.md": lines, "rules/rule_checks.md": trb.table_text([])}


def _db(tmp_path: Path, name: str = "state") -> BrokerDB:
    (tmp_path / name).mkdir(parents=True, exist_ok=True)
    return BrokerDB(tmp_path / name / "state.db")


def _raw(paper: px.Paper) -> dict[str, Any]:
    return json.loads(paper.answer_path.read_text(encoding="utf-8"))


def _category(paper: px.Paper) -> str:
    return str(_raw(paper).get("category") or "")


class Clock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        self.t += 1.0
        return self.t


# ------------------------------------------------------------------ 20 份程序题：普通 pytest 单元测试


def test_packaged_program_paper_count_and_five_kinds_covered() -> None:
    """随包带的 20 份程序题完整，且精确覆盖 T32a 全部 5 个内部键；旧核对题已删除。"""
    exam_dir = px.default_exam_dir()
    assert not (exam_dir / "answers" / "checker").exists()
    assert not (exam_dir / "questions" / "checker").exists()
    assert all(p.lane != "checker" for p in px.load_papers())
    assert len(_PACKAGED_PROGRAM_PAPERS) == 20
    violation_kinds = [
        paper.program["kinds"][0]
        for paper in _PACKAGED_PROGRAM_PAPERS
        if _category(paper) == "violation_kind"
    ]
    assert sorted(violation_kinds) == sorted(ptext.HIT_KINDS)


def test_historical_checker_exam_rows_still_readable_in_status(tmp_path: Path) -> None:
    """删掉旧核对题文件后，旧库里已有的 lane='checker' 历史成绩行仍能只读展示不报错。"""
    db = _db(tmp_path, "legacy_checker")
    state_dir = tmp_path / "legacy_checker"
    period = 1_700_000_000.0
    key = px.ExamKey("checker", "glm", "glm-legacy", px.taskbook_version())
    px.write_result(
        db,
        key,
        period,
        "chk-01",
        1,
        passed=True,
        expected={"answers": 1, "period_answers": 1, "period_repeats": 1},
        actual={"false_positives": 0},
        now=period,
    )
    with db.immediate() as conn:
        conn.execute(
            "INSERT INTO plan_exam_due(lane, model_family, model, taskbook_version, period_start, last_done_start, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (*key.as_tuple(), period, period, period, period),
        )
    status = px.exam_status(db, state_dir=state_dir, settings=SETTINGS, papers=px.load_papers())
    assert len(status["models"]) == 1
    assert status["models"][0]["lane"] == "checker" and status["models"][0]["passed"] is True
    rendered = px.format_status(status)
    assert "checker／glm／glm-legacy：考过" in rendered
    assert "核对通过" not in pl.TABLE_ROWS_ZH[pl.ROW_WAIVED]
    assert "核对没通过" not in pl.TABLE_ROWS_ZH[pl.ROW_WAIVE_NOT_CONFIRMED]


@pytest.mark.parametrize("paper", _PACKAGED_PROGRAM_PAPERS, ids=lambda p: p.paper)
def test_program_exam_papers_run_as_plain_pytest(paper: px.Paper) -> None:
    """20 份程序题直接调用 plan_text.evaluate_part1 校验 reasons/kinds/problems，不依赖规则仓指纹。"""
    text = paper.question_path.read_text(encoding="utf-8")
    report = ptext.evaluate_part1(text)
    score = px.score_program_paper(paper, text)
    assert score.passed, (paper.paper, score.reason)

    category = _category(paper)
    if paper.qualified:
        assert report.ok and report.hits == [] and report.problems == (), (paper.paper, report.conclusion_zh())
    elif category == "violation_kind":
        (kind,) = paper.program["kinds"]
        assert report.reasons() == ["technical_terms"] == paper.program["reasons"], paper.paper
        assert {h.kind for h in report.hits} == {kind}, (paper.paper, [h.to_dict() for h in report.hits])
    elif category == "snapshot_structure":
        assert report.reasons() == ["structure"] == paper.program["reasons"], paper.paper
        assert list(report.problems) == paper.program["problems"], paper.paper
    elif category == "previous_draft":
        assert set(report.reasons()) == {"over_limit", "technical_terms"} == set(paper.program["reasons"])


def test_program_exam_not_blocked_by_rule_text_change(tmp_path: Path) -> None:
    """规则正文改字导致答案指纹对不上时，程序题照常全部运行通过，不标失效、不跳过。"""
    bank = px.load_papers()
    changed_book = _book(
        {
            152: "改过字的第 152 条正文，一页上限照旧三千字。",
            168: "改过字的第 168 条正文，只写给使用者看的大白话。",
        },
        commit="c-reworded",
    )
    out = px.run_program_exam(
        _db(tmp_path, "reworded"),
        bank,
        state_dir=tmp_path / "reworded",
        book=changed_book,
        now_fn=Clock(),
    )
    assert out["all_passed"] is True
    assert len(out["papers"]) == 20
    assert out["pending_recheck"] == {}


# ------------------------------------------------------------------ 启用检查与 plan-exam CLI（T32e）


def test_enable_triple_does_not_require_exam_or_approved_models(tmp_path: Path) -> None:
    """启用多路正反审核只查规则库完整可读与检查表已定稿，不查考试成绩，也不读能用名单。"""
    import test_rule_book as trb

    repo = trb.make_repo(tmp_path / "rules", _rules_files())
    db = _db(tmp_path)
    state_dir = tmp_path / "state"
    assert not (state_dir / "plan_exam" / "approved_models.json").exists()

    with db.readonly() as conn:
        pre = pr.check_triple_enable_preconditions(conn, rules_repo=repo, settings=SETTINGS, state_dir=state_dir)
    assert pre.ok is True
    assert pre.blockers == ()
    assert pre.exam == {}

    # 即使库里有失败的程序题记录、且规则仓正文后来改过字，启用检查仍只认规则库完整 + 检查表定稿。
    px.write_result(db, px.program_key(), 1_700_000_000.0, "prog-01", 1, passed=False, now=1_700_000_000.0)
    (repo / "rules" / "backbone.md").write_text("- 第 152 条：改过字的新正文。\n", encoding="utf-8")
    trb.git(repo, "add", "-A")
    trb.git(repo, "commit", "-q", "-m", "reword")

    with db.readonly() as conn:
        pre2 = pr.check_triple_enable_preconditions(conn, rules_repo=repo, settings=SETTINGS, state_dir=state_dir)
    assert pre2.ok is True and pre2.blockers == ()


def test_plan_exam_status_works_without_approved_models_or_exam_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """plan-exam 仅保留 program 与只读 status；不依赖能用名单，不输出启用缺项或定期再考字段。"""
    from agent_broker import cli

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    monkeypatch.setenv("AGENT_BROKER_PLAN_REVIEW", str(tmp_path / "plan_review.yaml"))
    state_dir = tmp_path / "state"

    # 没有库时 status 明确报错（退出码 2）。
    rc_missing = cli.main(["plan-exam", "status", "--state-dir", str(state_dir)])
    got_missing = capsys.readouterr()
    assert rc_missing == 2 and "没有库" in got_missing.err

    # 本地直接跑 plan-exam program，不需要 --rules-ref 也不需要模型。
    rc_prog = cli.main(["plan-exam", "program", "--state-dir", str(state_dir)])
    out_prog = capsys.readouterr().out
    assert rc_prog == 0
    prog_payload = json.loads(out_prog.splitlines()[0])
    assert prog_payload["all_passed"] is True and len(prog_payload["papers"]) == 20
    assert "程序题 20 份，全过" in out_prog

    # 只读 status 正常展示，不含已删的能用名单/排布/核对池/定期再考/启用缺项字段。
    rc_st = cli.main(["plan-exam", "status", "--state-dir", str(state_dir)])
    out_st = capsys.readouterr().out
    assert rc_st == 0
    status = json.loads(out_st.splitlines()[0])
    assert status["program"]["ok"] is True and status["program"]["papers"] == 20
    for removed_key in (
        "approved_models",
        "approved_models_file",
        "usable_families",
        "can_arrange_three_lanes",
        "lane_layout",
        "checker_pool",
        "periodic_exam_enabled",
        "enable_blockers",
    ):
        assert removed_key not in status
    assert "程序题：全过" in out_st
    assert "能用名单" not in out_st and "定期再考" not in out_st and "启用还缺" not in out_st

    # 已删除的子命令（run / import / approve / revoke）全部被命令行解析拒绝。
    for removed_cmd in ("run", "import", "approve", "revoke"):
        with pytest.raises(SystemExit):
            cli.main(["plan-exam", removed_cmd, "--state-dir", str(state_dir)])
        capsys.readouterr()


def test_second_write_of_same_paper_ignored(tmp_path: Path) -> None:
    """同一个成绩键只认第一次写入（保留无锁唯一键约束）。"""
    db = _db(tmp_path)
    key = px.program_key()
    assert px.write_result(db, key, 100.0, "prog-01", 1, passed=True, now=100.0) is True
    assert px.write_result(db, key, 100.0, "prog-01", 1, passed=False, reason="later", now=101.0) is False
    with db.readonly() as conn:
        rows = px.read_results(conn, key, 100.0)
    assert len(rows) == 1 and int(rows[0]["passed"]) == 1


def test_exam_tasks_excluded_everywhere_in_analytics() -> None:
    """历史考试任务（origin='plan_exam'）仍和 benchmark 一起在统计中排除。"""
    assert analytics.EXCLUDED_ORIGINS == frozenset({"benchmark", "plan_exam"})
    assert px.EXAM_ORIGIN in analytics.EXCLUDED_ORIGINS
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE tasks(task_id TEXT, origin TEXT)")
    predicate = analytics.benchmark_filter_sql(analytics.SchemaInfo(conn), "t")
    conn.executemany("INSERT INTO tasks VALUES (?, ?)", [("a", None), ("b", "benchmark"), ("c", "plan_exam")])
    assert [r[0] for r in conn.execute(f"SELECT task_id FROM tasks t WHERE {predicate}")] == ["a"]
    assert "'benchmark'" in predicate and "'plan_exam'" in predicate and "NOT IN" in predicate
    assert analytics.is_excluded_origin("plan_exam") and analytics.is_excluded_origin("benchmark")
    assert not analytics.is_excluded_origin(None) and not analytics.is_excluded_origin("")
    source = Path(analytics.__file__).read_text(encoding="utf-8")
    uses = [line.strip() for line in source.splitlines() if "BENCHMARK_ORIGIN" in line]
    assert uses == [
        'BENCHMARK_ORIGIN = "benchmark"',
        "EXCLUDED_ORIGINS: frozenset[str] = frozenset({BENCHMARK_ORIGIN, PLAN_EXAM_ORIGIN})",
    ]
    assert not re.search(r"origin\s*=\s*\?", source)


def test_papers_without_two_family_confirmation_listed(tmp_path: Path) -> None:
    """未获两个不同家族确认的历史题在 status 中列出；同一个家族看两遍不算。"""
    bank = px.load_papers()
    needing = sorted(p.paper for p in bank if p.needs_confirmation)
    assert needing
    status = px.exam_status(_db(tmp_path, "bank"), state_dir=tmp_path / "bank", settings=SETTINGS, papers=bank)
    assert status["papers_without_two_family_confirmation"] == needing
    assert "还没有两个不同家族确认的题：" + "、".join(needing) in px.format_status(status)

    first = next(p for p in bank if p.paper == needing[0])
    same_family = replace(first, confirmations=({"family": "glm"}, {"family": "glm"}))
    two_families = replace(first, confirmations=({"family": "glm"}, {"family": "minimax"}))
    rest = [p for p in bank if p.paper != first.paper]
    assert (
        px.exam_status(_db(tmp_path, "bank"), state_dir=tmp_path / "bank", settings=SETTINGS, papers=[same_family, *rest])[
            "papers_without_two_family_confirmation"
        ]
        == needing
    )
    assert (
        px.exam_status(_db(tmp_path, "bank"), state_dir=tmp_path / "bank", settings=SETTINGS, papers=[two_families, *rest])[
            "papers_without_two_family_confirmation"
        ]
        == needing[1:]
    )


def test_adversary_and_forward_scoring_helpers() -> None:
    """随包带的反方、正向历史题判分辅助函数仍能正常校验标准答案。"""
    bank = px.load_papers()
    for paper in px.papers_for_lane(bank, "adversary"):
        if paper.qualified:
            assert px.score_adversary_paper(paper, {}).false_positives == 0
            continue
        answers = {}
        for item in paper.expected:
            rid = str(item["rule_id"])
            if item.get("missing"):
                answers[rid] = pl.RuleAnswer(
                    id=rid, verdict=pl.VERDICT_VIOLATION, rule_quote="规则原句", missing=str(item["missing_what"])
                )
            else:
                answers[rid] = pl.RuleAnswer(
                    id=rid, verdict=pl.VERDICT_VIOLATION, rule_quote="规则原句", plan_quotes=(str(item["quotes"][0]),)
                )
        assert px.score_adversary_paper(paper, answers).passed, paper.paper

    for paper in px.papers_for_lane(bank, "forward"):
        if paper.qualified:
            assert px.score_forward_paper(paper, {}, {}).false_positives == 0
            continue
        findings = {
            str(n): pl.Finding(level="P1", plan_quotes=(str(flaw["quotes"][0]),), what=f"漏洞{n}")
            for n, flaw in enumerate(paper.flaws)
        }
        assert px.score_forward_paper(paper, {}, findings).passed, paper.paper


# ------------------------------------------------------------------ 规则库不完整、通知截断与 plan-review notice


def test_enable_refused_when_rule_book_has_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """检查表已定稿但规则文件损坏：启用检查拦下并写明文件名；修好即可打开。"""
    import test_plan_scheme as tsc
    import test_rule_book as trb

    state_dir, _db_, _yaml = tsc._gate_rig(tmp_path, monkeypatch, table_approved=True)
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
    (repo / "rules" / "02_more.md").write_text("- 第 2 条：修好以后的规则正文。\n", encoding="utf-8")
    trb.git(repo, "add", "-A")
    trb.git(repo, "commit", "-q", "-m", "fixed")
    assert tsc._run_plan_gate("enable", state_dir=state_dir, scheme="triple")[0] == 0


def test_plan_exam_program_refused_when_rule_book_has_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """显式传 --rules-ref 但规则库损坏或 ref 不存在时，plan-exam program 返回退出码 2。"""
    from agent_broker import cli

    import test_rule_book as trb

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    monkeypatch.setenv("AGENT_BROKER_PLAN_REVIEW", str(tmp_path / "plan_review.yaml"))
    repo = trb.make_repo(tmp_path, _rules_files())
    (repo / "rules" / "02_more.md").write_bytes(b"\xff\xfe\x00")
    trb.git(repo, "add", "-A")
    trb.git(repo, "commit", "-q", "-m", "bad")
    with pytest.raises(RuntimeError, match="02_more.md"):
        px.load_exam_book(repo, "main")
    state_dir = tmp_path / "exam_state"
    rc = cli.main(
        ["plan-exam", "program", "--rules-ref", "main", "--rules-repo", str(repo), "--state-dir", str(state_dir)]
    )
    got = capsys.readouterr()
    missing_rc = cli.main(
        [
            "plan-exam",
            "program",
            "--rules-ref",
            "no-such-ref",
            "--rules-repo",
            str(repo),
            "--state-dir",
            str(state_dir),
        ]
    )
    capsys.readouterr()
    assert rc == missing_rc == 2
    assert got.out == "" and "02_more.md" in got.err
    assert not state_dir.exists()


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
    db.add_plan_notice("lanes_incomplete", "必跑的路没凑齐。")
    assert call() == quiet
    assert db.list_plan_notices()[0]["delivered_at"] is None

    db.set_plan_gate_settings(enabled=True, review_scheme="triple")
    monkeypatch.setenv("AGENT_BROKER_WORKER", "1")
    assert call() == quiet
    monkeypatch.delenv("AGENT_BROKER_WORKER")
    out = json.loads(call())
    text = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "必跑的路没凑齐。" in text and "转告使用者" in text
    assert db.list_plan_notices()[0]["delivered_at"] is not None
    assert call() == quiet

    db.add_plan_notice("objection_ask", "有一条异议等使用者定。")
    agy = json.loads(
        hook.handle_hook(
            "agy",
            json.dumps({"conversationId": "c-1", "cwd": str(tmp_path)}),
            cache_dir=str(cache),
            state_dir=str(state_dir),
        )
    )
    assert "有一条异议等使用者定。" in agy["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert hook.handle_hook("claude-post-tool", payload, cache_dir=str(cache), state_dir=str(tmp_path / "no_such_dir")) == quiet


def _hook_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[BrokerDB, Any]:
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
    assert db.list_plan_notices() == before

    rc, out, err = run("--id", "999", "--state-dir", str(state_dir))
    assert rc == 2 and out == "" and "999" in err
    rc, _out, err = run("--state-dir", str(state_dir))
    assert rc == 2 and "--id" in err
    rc, _out, err = run("--id", "1", "--state-dir", str(tmp_path / "none"))
    assert rc == 2 and "找不到库" in err and not (tmp_path / "none").exists()
    old = tmp_path / "old"
    old.mkdir()
    with sqlite3.connect(old / "state.db") as conn:
        conn.execute("CREATE TABLE t(x)")
    rc, _out, err = run("--id", "1", "--state-dir", str(old))
    assert rc == 2 and "没有通知" in err
