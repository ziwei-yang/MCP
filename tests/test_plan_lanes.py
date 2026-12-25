"""Tests for the taskbooks, checking the answers and asking again (plan T11).

Pure functions plus the frozen-input wiring: no database, no config, no model.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest

from agent_broker import plan_lanes as pl
from agent_broker import plan_text
from agent_broker import plan_triple as pt
from agent_broker import rule_book as rb

RULE_57 = "给人审的部分一页内，不放代码、命令或正则。"
RULE_68 = "写降级、兜底、人工介入之前先写为什么无法从根源消除。"

PLAN_TEXT = (
    "# 计划标题\n"
    "\n"
    "状态：审核中。\n"
    "\n"
    "## 目的\n"
    "\n"
    "给人审的部分一页内。\n"
    "\n"
    "## 方向\n"
    "\n"
    "先写为什么无法从根源消除。\n"
    "\n"
    "## 逻辑步骤\n"
    "\n"
    "第一项口径。第二项口径。\n"
    "\n"
    "### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）\n"
    "\n"
    "- **P1** 表达 ｜ 第一项口径。 ｜ 无。\n"
    "- **P2** 表达 ｜ 第二项口径。 ｜ 无。\n"
    "\n"
    "<!-- plan-part1-end -->\n"
    "\n"
    "## 第 2 部分\n"
    "\n"
    "第 2 部分的正文。\n"
    "\n"
    "<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->\n"
)

AUTHOR_NOTE = "作者说这一版不用看逻辑。"
DIFF_TEXT = "-旧的一行\n+新的一行"


def _ctx(**kw) -> pl.ReviewContext:
    base: dict = dict(
        lane="adversary",
        part=1,
        plan_repo_root="/tmp/repo",
        plan_copy="/tmp/inputs/1/plan.md",
        inputs_dir="/tmp/inputs/1",
        rules_dir="/tmp/inputs/1/rules",
        design_principles_path="/tmp/inputs/1/05_design_principles.md",
        plan_text=PLAN_TEXT,
        plan_title="计划标题",
        rule_ids=(("57", "01_collaboration_and_plan.md"), ("68", "02_execution_and_git.md")),
        rule_bodies={"57": RULE_57, "68": RULE_68},
        program_checks={"57": "one_page", "68": "no_code_tokens"},
        snapshot_items=(("P1", "第一项口径。"), ("P2", "第二项口径。")),
        facts={
            "part1_char_count": 120,
            "part1_char_limit": 3000,
            "part1_over_limit": False,
            "part1_code_token_count": 0,
            "snapshot_present": True,
            "part1_sections": ["目的", "方向", "逻辑步骤"],
            "plan_path": "/tmp/repo/plan.md",
        },
        section_titles=("目的", "方向", "逻辑步骤"),
        design_titles=("G 先验证机制再断言",),
        required_ids=("57", "68", "P1", "P2"),
        author_note=AUTHOR_NOTE,
        diff_text=DIFF_TEXT,
    )
    base.update(kw)
    return pl.ReviewContext(**base)


def _answer(item_id: str, **kw) -> str:
    payload = {
        "id": item_id,
        "verdict": "守住",
        "rule_quote": RULE_57,
        "plan_quotes": ["给人审的部分一页内"],
        "checked": ["目的"],
        "missing": "",
        "reason": "",
    }
    payload.update(kw)
    return "RULE_ANSWER " + json.dumps(payload, ensure_ascii=False)


def _good_adversary_reply() -> str:
    return "\n".join(
        [
            _answer("57", rule_quote="给人审的部分一页内"),
            _answer("68", verdict="违反", rule_quote="写降级、兜底、人工介入之前先写为什么无法从根源消除",
                    plan_quotes=["先写为什么无法从根源消除"]),
            _answer("P1", rule_quote="", plan_quotes=["第一项口径。第二项口径"]),
            _answer("P2", verdict="用不上", rule_quote="", reason="这份计划是审第 2 部分的，规则管不到"),
        ]
    )


# --------------------------------------------------------------------------
# 原句核对（4.5）
# --------------------------------------------------------------------------


def test_quote_tolerates_punct_space_newline_bold():
    assert pl.quote_found("给人审的部分，一页内", RULE_57)
    assert pl.quote_found("给人审的部分一页内", RULE_57)
    assert pl.quote_found("**给人审的部分，一页内**", RULE_57)
    assert pl.quote_found("给人审的\n部分一页内", RULE_57)
    assert pl.quote_found("给人审的部分 一页内", RULE_57)


def test_quote_changed_word_rejected():
    assert not pl.quote_found("给人审的部分两页内", RULE_57)
    assert not pl.quote_found("给人审的部分一页内不放技术细节", RULE_57)


def test_quote_from_other_rule_rejected():
    ctx = _ctx()
    answer = pl.RuleAnswer(id="57", verdict="守住", rule_quote=RULE_68)
    problems = pl.check_rule_answer(answer, ctx)
    assert problems
    assert any("找不到" in p for p in problems)


def test_ellipsis_segments_in_order():
    assert pl.quote_found("给人审的部分一页内…不放代码、命令或正则", RULE_57)
    assert not pl.quote_found("不放代码、命令或正则…给人审的部分一页内", RULE_57)


def test_checked_sections_must_exist():
    ctx = _ctx()
    ok = pl.RuleAnswer(id="57", verdict="守住", rule_quote="给人审的部分一页内", checked=["目的"])
    assert pl.check_rule_answer(ok, ctx) == []
    whole = pl.RuleAnswer(id="57", verdict="守住", rule_quote="给人审的部分一页内", checked=["整个第 1 部分"])
    assert pl.check_rule_answer(whole, ctx) == []
    design = pl.RuleAnswer(
        id="57", verdict="守住", rule_quote="给人审的部分一页内",
        checked=["05_design_principles.md 的 G 先验证机制再断言"],
    )
    assert pl.check_rule_answer(design, ctx) == []
    bad = pl.RuleAnswer(id="57", verdict="守住", rule_quote="给人审的部分一页内", checked=["没有这个小节"])
    problems = pl.check_rule_answer(bad, ctx)
    assert any("查过的地方找不到" in p for p in problems)


def test_absence_violation_needs_missing():
    ctx = _ctx()
    no_missing = pl.RuleAnswer(id="57", verdict="违反", rule_quote="给人审的部分一页内", checked=["目的"])
    problems = pl.check_rule_answer(no_missing, ctx)
    assert any("没写的是什么" in p for p in problems)
    ok = pl.RuleAnswer(
        id="57", verdict="违反", rule_quote="给人审的部分一页内",
        checked=["目的"], missing="没有交代这一页怎么算",
    )
    assert pl.check_rule_answer(ok, ctx) == []


def test_not_applicable_needs_reason():
    ctx = _ctx()
    no_reason = pl.RuleAnswer(id="57", verdict="用不上", rule_quote="给人审的部分一页内")
    assert any("理由" in p for p in pl.check_rule_answer(no_reason, ctx))
    empty_reason = pl.RuleAnswer(id="57", verdict="用不上", rule_quote="给人审的一部分一页内", reason="不适用")
    assert any("理由太空" in p for p in pl.check_rule_answer(empty_reason, ctx))
    ok = pl.RuleAnswer(
        id="57", verdict="用不上", rule_quote="给人审的部分一页内",
        reason="这份计划是审第 2 部分的，这条管第 1 部分",
    )
    assert pl.check_rule_answer(ok, ctx) == []


def test_numeric_answer_needs_program_fact():
    ctx = _ctx()
    wrong_number = pl.RuleAnswer(
        id="57", verdict="守住", rule_quote="给人审的部分一页内", checked=["目的"],
        reason="程序数出来第 1 部分 2500 字",
    )
    assert any("程序没有这个事实" in p for p in pl.check_rule_answer(wrong_number, ctx))
    right_number = pl.RuleAnswer(
        id="57", verdict="守住", rule_quote="给人审的部分一页内", checked=["目的"],
        reason="程序数出来第 1 部分 120 字",
    )
    assert pl.check_rule_answer(right_number, ctx) == []


def test_broken_json_line_affects_only_that_item():
    ctx = _ctx()
    reply = "\n".join(
        [
            "RULE_ANSWER {不是 JSON",
            _answer("57", rule_quote="给人审的部分一页内"),
            _answer("68", verdict="违反", rule_quote="写降级、兜底、人工介入之前先写为什么无法从根源消除",
                    plan_quotes=["先写为什么无法从根源消除"]),
            _answer("P1", rule_quote="", plan_quotes=["第一项口径。第二项口径"]),
            _answer("P2", verdict="用不上", rule_quote="", reason="这份计划是审第 2 部分的"),
        ]
    )
    check = pl.evaluate_reply(reply, ctx, lane="adversary")
    assert not check.ok
    assert len(check.invalid) == 1
    assert check.invalid[0].kind == "broken"
    assert set(check.answers) == {"57", "68", "P1", "P2"}


# --------------------------------------------------------------------------
# 补答
# --------------------------------------------------------------------------


def test_reask_only_missing_items():
    ctx = _ctx()
    reply = "\n".join(
        [
            _answer("57", rule_quote="给人审的部分一页内"),
            _answer("68", verdict="违反", rule_quote="写错的原句",
                    plan_quotes=["先写为什么无法从根源消除"]),
            _answer("P1", rule_quote="", plan_quotes=["第一项口径。第二项口径"]),
        ]
    )
    check = pl.evaluate_reply(reply, ctx, lane="adversary")
    ids = {item.item_id for item in check.invalid}
    assert "68" in ids
    assert "P2" in ids
    assert "57" not in ids
    prompt = pl.build_reask_prompt(check.invalid)
    assert "第 68 条" in prompt
    assert "第 P2 条" in prompt
    assert "第 57 条" not in prompt


def test_reask_limit_then_lane_invalid():
    ctx = _ctx()
    state = pl.LaneState(lane="adversary")
    bad = _answer("68", verdict="违反", rule_quote="写错的原句", plan_quotes=["先写为什么无法从根源消除"])
    check = pl.evaluate_reply(bad, ctx, lane="adversary", state=state)
    assert not check.ok
    assert pl.lane_is_valid(check, max_reasks=2)
    for _ in range(2):
        state.reask_count += 1
        check = pl.evaluate_reply(bad, ctx, lane="adversary", state=state, is_reask=True)
    assert not pl.lane_is_valid(check, max_reasks=2)


def test_violation_cannot_flip_on_reask():
    ctx = _ctx()
    state = pl.LaneState(lane="adversary")
    first = _answer("68", verdict="违反", rule_quote="写错的原句", plan_quotes=["先写为什么无法为根源消除"])
    check = pl.evaluate_reply(first, ctx, lane="adversary", state=state)
    assert not check.ok
    flip = _answer("68", verdict="守住", rule_quote="给人审的部分一页内")
    check = pl.evaluate_reply(flip, ctx, lane="adversary", state=state, is_reask=True)
    assert not check.ok
    assert any("不能改成守住" in item.reason for item in check.invalid)
    assert "68" not in check.answers


def test_valid_answers_frozen_on_reask():
    ctx = _ctx()
    state = pl.LaneState(lane="adversary")
    reply = _answer("57", rule_quote="给人审的部分一页内")
    pl.evaluate_reply(reply, ctx, lane="adversary", state=state)
    original = state.answers["57"]
    changed = _answer("57", verdict="违反", rule_quote="给人审的部分一页内", plan_quotes=["给人审的部分一页内"])
    check = pl.evaluate_reply(changed, ctx, lane="adversary", state=state, is_reask=True)
    assert state.answers["57"] == original
    assert check.answers["57"] == original


# --------------------------------------------------------------------------
# 正向
# --------------------------------------------------------------------------


def _forward_ctx() -> pl.ReviewContext:
    return _ctx(lane="forward1", required_ids=())


def test_forward_not_required_to_answer_all():
    ctx = _forward_ctx()
    reply = "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用"
    check = pl.evaluate_reply(reply, ctx, lane="forward1")
    assert check.ok


def test_forward_violation_checked_same_way():
    ctx = _forward_ctx()
    reply = "\n".join(
        [
            _answer("57", verdict="违反", rule_quote="别的一条规则的正文"),
            "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用",
        ]
    )
    check = pl.evaluate_reply(reply, ctx, lane="forward1")
    assert not check.ok
    assert any("规则原句" in item.reason for item in check.invalid)


def test_p1_without_trigger_reasked():
    ctx = _forward_ctx()
    reply = "\n".join(
        [
            'REVIEW_FINDING {"level":"P1","plan_quotes":[],"what":"计划第 1 部分方向错了",'
            '"trigger":"","effect":"走错方向"}',
            "PLAN_REVIEW_RESULT P0=0 P1=1 P2=0 同类问题=有 根源消灭=不适用",
        ]
    )
    check = pl.evaluate_reply(reply, ctx, lane="forward1")
    assert not check.ok
    assert any(item.kind == "finding" for item in check.invalid)
    assert any("怎么一步步发生" in item.reason for item in check.invalid)


def test_result_line_counts_must_match():
    ctx = _forward_ctx()
    reply = "\n".join(
        [
            'REVIEW_FINDING {"level":"P1","plan_quotes":[],"what":"计划第 1 部分方向错了",'
            '"trigger":"真实情况下这样发生","effect":"走错方向"}',
            "PLAN_REVIEW_RESULT P0=0 P1=2 P2=0 同类问题=有 根源消灭=不适用",
        ]
    )
    check = pl.evaluate_reply(reply, ctx, lane="forward1")
    assert not check.ok
    assert any("个数不一致" in item.reason for item in check.invalid)


def test_missing_mandatory_answer_needs_rule_id():
    ctx = _forward_ctx()
    reply = "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=没有 根源消灭=有"
    check = pl.evaluate_reply(reply, ctx, lane="forward1")
    assert not check.ok
    assert any(item.kind == "mandatory" for item in check.invalid)


# --------------------------------------------------------------------------
# 任务书
# --------------------------------------------------------------------------


def test_adversary_brief_has_ids_and_paths_not_bodies():
    ctx = _ctx()
    brief = pl.build_adversary_brief(ctx)
    assert "/tmp/inputs/1/plan.md" in brief
    assert "/tmp/inputs/1/rules" in brief
    assert "57" in brief and "01_collaboration_and_plan.md" in brief
    assert "68" in brief and "02_execution_and_git.md" in brief
    assert "不放代码、命令或正则" not in brief
    assert "写降级、兜底、人工介入" not in brief


def test_author_note_only_in_forward_and_marked():
    ctx = _ctx()
    adversary = pl.build_adversary_brief(ctx)
    forward = pl.build_forward_brief(ctx)
    assert AUTHOR_NOTE not in adversary
    assert AUTHOR_NOTE in forward
    assert "一律无效" in forward


def test_all_snapshot_items_listed():
    ctx = _ctx()
    brief = pl.build_adversary_brief(ctx)
    assert "P1" in brief and "第一项口径" in brief
    assert "P2" in brief and "第二项口径" in brief


def test_forward_brief_has_repo_and_frozen_paths():
    ctx = _ctx()
    brief = pl.build_forward_brief(ctx)
    assert "/tmp/repo" in brief
    assert "/tmp/inputs/1/plan.md" in brief
    assert "/tmp/inputs/1" in brief
    assert "/tmp/inputs/1/rules" in brief


def test_diff_with_previous_version_included():
    ctx = _ctx()
    brief = pl.build_forward_brief(ctx)
    assert DIFF_TEXT in brief


def test_diff_base_skips_incomplete_and_advisory_rounds():
    reviews = [
        {"id": 1, "status": "precheck_rejected", "content_sha256": "aaa"},
        {"id": 2, "status": "lanes_incomplete", "content_sha256": "bbb"},
        {"id": 3, "status": "advisory", "content_sha256": "ccc"},
        {"id": 4, "status": "converged", "content_sha256": "ddd"},
        {"id": 5, "status": "converged", "content_sha256": "eee"},
    ]
    base = pl.select_diff_base(reviews, "eee")
    assert base is not None
    assert base["id"] == 4
    assert pl.select_diff_base(reviews, "ddd")["id"] == 5
    assert pl.select_diff_base(reviews[:3], "zzz") is None


def test_part1_brief_says_impl_questions_do_not_block():
    ctx = _ctx(part=1)
    brief = pl.build_forward_brief(ctx)
    assert "实现问题" in brief
    assert "实现问题不算这一部分没通过" in brief


def test_brief_word_count_from_same_counter():
    facts = pl.program_facts(PLAN_TEXT, limit=3000, plan_path="/tmp/repo/plan.md")
    parts = plan_text.split_plan(PLAN_TEXT)
    assert facts["part1_char_count"] == plan_text.count_chars(parts.front)
    ctx = _ctx(facts=facts)
    brief = pl.build_adversary_brief(ctx)
    assert f"part1_char_count：{facts['part1_char_count']}" in brief


def test_continuation_turn_sends_increment_only():
    ctx = _ctx(batch_size=2)
    full = pl.build_adversary_brief(ctx, batch_no=1, batch_total=2)
    # 每一批只列自己那批的条目（这一批是 57、68）。
    assert "57" in full
    assert "P2" not in full
    prior = [
        {
            "turn_id": 1,
            "batch_no": 1,
            "is_reask": 0,
            "reply_text": "\n".join(
                [
                    _answer("57", rule_quote="给人审的部分一页内"),
                    _answer("68", verdict="违反",
                            rule_quote="写降级、兜底、人工介入之前先写为什么无法从根源消除",
                            plan_quotes=["先写为什么无法从根源消除"]),
                ]
            ),
        },
    ]
    plan = pl.lane_turn_prompt(ctx, "adversary", turn_no=2, prior_turns=prior)
    assert plan["kind"] == "batch"
    assert plan["batch_no"] == 2
    assert "/tmp/inputs/1/rules" not in plan["prompt"]
    assert "第 2 批" in plan["prompt"]
    first = pl.lane_turn_prompt(ctx, "adversary", turn_no=1, prior_turns=[])
    assert first["kind"] == "full"
    assert "57" in first["prompt"]

    # 这一批没答全，续轮就是补答：只列缺的那几条。
    incomplete = [{"turn_id": 1, "batch_no": 1, "is_reask": 0,
                   "reply_text": _answer("57", rule_quote="给人审的部分一页内")}]
    plan = pl.lane_turn_prompt(ctx, "adversary", turn_no=2, prior_turns=incomplete)
    assert plan["kind"] == "reask"
    assert plan["is_reask"] == 1
    assert "第 68 条" in plan["prompt"]


def test_batches_of_configured_size():
    ids = ["1", "2", "3", "4", "5"]
    snapshot = ["P1", "P2"]
    batches = pl.batch_items(ids, snapshot, 2)
    assert batches == [["1", "2"], ["3", "4"], ["5", "P1"], ["P2"]]
    assert pl.batch_items(ids, snapshot, 40) == [["1", "2", "3", "4", "5", "P1", "P2"]]
    ctx = _ctx()
    assert pl.batch_total(ctx) == 1
    ctx2 = _ctx(batch_size=2)
    assert pl.batch_total(ctx2) == 2


# --------------------------------------------------------------------------
# 复核和原话核对的任务书
# --------------------------------------------------------------------------


def test_recheck_brief_has_rule_body_and_finding():
    ctx = _ctx()
    brief = pl.build_recheck_brief(
        ctx,
        kind="violation",
        rule_body=RULE_57,
        plan_sections="给人审的部分一页内。",
        original="第 57 条违反",
        author_reason="作者说不算违反",
        finding="57",
    )
    assert RULE_57 in brief
    assert "第 57 条违反" in brief
    assert "作者说不算违反" in brief
    assert "同意原判" in brief


def test_forward_brief_has_no_impl_check_line():
    """审第 1 部分的正向任务书里不再教审核方写没人认的回答。"""
    for lane in ("forward1", "forward2"):
        assert "IMPL_CHECK" not in pl.build_forward_brief(_ctx(lane=lane, part=1))


def test_recheck_brief_has_two_templates():
    ctx = _ctx()
    violation = pl.build_recheck_brief(ctx, kind="violation", rule_body=RULE_57, finding="57")
    logic = pl.build_recheck_brief(ctx, kind="logic", plan_sections="正文一段")
    assert "违反类" in violation
    assert "逻辑类" in logic
    assert RULE_57 in violation
    assert "正文一段" in logic
    for brief in (violation, logic):
        assert "实现问题核对结果" not in brief
    assert pl.RECHECK_TEMPLATES == ("violation", "logic")
    for kind in ("impl", "不知道"):
        with pytest.raises(ValueError):
            pl.build_recheck_brief(ctx, kind=kind)


def test_quote_check_brief_has_quote_and_rule_body():
    ctx = _ctx()
    brief = pl.build_quote_check_brief(
        ctx,
        quote="这条我同意",
        context_text="前后文",
        rule_body=RULE_57,
        plan_title="计划标题",
        plan_sections="给人审的部分一页内。",
    )
    assert "这条我同意" in brief
    assert RULE_57 in brief
    assert "计划标题" in brief
    assert "本人写的" in brief
    assert "笼统的同意" in brief



def test_runner_uses_the_lane_taskbook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The runner sends the taskbook of plan_lanes to a lane child (plan 4.8)."""
    import yaml

    from agent_broker.config import DEFAULT_CONFIG_YAML
    from agent_broker.runner import BrokerService

    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(DEFAULT_CONFIG_YAML), encoding="utf-8")
    svc = BrokerService(config_path=config_path, state_dir=tmp_path / "state")
    ctx = _ctx()
    monkeypatch.setattr(svc, "_lane_context_for_task", lambda task: ctx)
    monkeypatch.setattr(
        svc, "_get_parent_current_plan_review", lambda parent_id: {"id": 1}
    )
    task = {
        "task_id": "t-child",
        "role": "plan_review",
        "repo_root": str(tmp_path),
        "workdir": str(tmp_path),
        "review_lane": "adversary",
        "parent_task_id": "t-parent",
    }
    turn = {"turn_id": 1, "prompt": "旧的临时任务书"}
    prompt = svc._build_full_prompt(task, turn, Path(tmp_path), "claude")
    assert "反方的任务书" in prompt
    assert "旧的临时任务书" not in prompt
    assert "### Task Brief" not in prompt

# --------------------------------------------------------------------------
# 冻结目录（4.7）
# --------------------------------------------------------------------------


def _fake_rule_book(tmp_path: Path) -> rb.RuleBook:
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir(parents=True)
    (rules_dir / "01_collaboration_and_plan.md").write_text(
        f"# 规则\n\n- 第 57 条：{RULE_57}\n", encoding="utf-8"
    )
    (rules_dir / "rule_checks.md").write_text(
        "状态：待使用者定\n\n"
        "| 编号 | 方案 | 第 1 部分 | 第 2 部分 | 程序查 | 审核查 | 违反必须改 |\n"
        "|---|---|---|---|---|---|---|\n"
        "| 57 | 两者 | 是 | 是 | one_page | 是 | 是 |\n"
        "| 68 | 两者 | 否 | 是 | 否 | 是 | 是 |\n",
        encoding="utf-8",
    )
    book = rb.RuleBook(
        commit="abc123",
        ref="refs/heads/main",
        rules={
            57: rb.Rule(id=57, file="01_collaboration_and_plan.md", body=RULE_57, body_hash="h57"),
            68: rb.Rule(id=68, file="02_execution_and_git.md", body=RULE_68, body_hash="h68"),
        },
        table={
            57: rb.TableRow(id=57, scheme="两者", part1=True, part2=True, program_check="one_page",
                            reviewer=True, must_fix=True),
            68: rb.TableRow(id=68, scheme="两者", part1=False, part2=True, program_check="否",
                            reviewer=True, must_fix=True),
        },
        files={"rules/01_collaboration_and_plan.md": f"- 第 57 条：{RULE_57}\n"},
    )
    return book


def _triple_ctx(tmp_path: Path) -> pt.TripleContext:
    plan = tmp_path / "repo" / "plan.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(PLAN_TEXT, encoding="utf-8")
    return pt.TripleContext(
        review_id=1,
        task_id="t-parent",
        turn_id=1,
        role="plan_review",
        state_dir=tmp_path / "state",
        plan_repo_root=str(tmp_path / "repo"),
        plan_rel_path="plan.md",
        plan_part=1,
        submitted_path=plan,
        workdir=tmp_path / "repo",
    )


def test_frozen_dir_has_plan_rules_ids_and_reference(tmp_path: Path):
    ctx = _triple_ctx(tmp_path)
    book = _fake_rule_book(tmp_path)
    design = tmp_path / "05_design_principles.md"
    design.write_text("# 设计原则\n\n## G 先验证机制再断言\n\n正文。\n", encoding="utf-8")
    plan_copy = pt.freeze_plan_copy(ctx, book=book, design_principles_path=design)
    inputs = ctx.inputs_dir
    assert plan_copy == inputs / "plan.md"
    assert (inputs / "rules" / "01_collaboration_and_plan.md").is_file()
    assert (inputs / "rule_ids.txt").is_file()
    assert (inputs / "05_design_principles.md").is_file()
    manifest = json.loads((inputs / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["plan_copy"] == str(plan_copy)
    ids_text = (inputs / "rule_ids.txt").read_text(encoding="utf-8")
    assert "57" in ids_text


def test_lane_context_and_brief_use_the_real_rule_book(tmp_path: Path):
    ctx = _triple_ctx(tmp_path)
    book = _fake_rule_book(tmp_path)
    pt.freeze_plan_copy(ctx, book=book)
    lane_ctx = pt.build_lane_context(
        ctx,
        book=book,
        plan_text_content=PLAN_TEXT,
        author_note=AUTHOR_NOTE,
    )
    assert lane_ctx.rules_dir.endswith("/rules")
    assert [rid for rid, _ in lane_ctx.rule_ids] == ["57"]
    assert lane_ctx.rule_bodies["57"] == RULE_57
    assert lane_ctx.snapshot_items[0][0] == "P1"
    brief = pl.build_adversary_brief(lane_ctx)
    assert "57" in brief
    assert RULE_57 not in brief
    assert AUTHOR_NOTE not in brief


def test_sample_answers_all_pass_and_one_broken_quote_needs_reask():
    """照 4.8 的验收：全部答对的样例只坏一条时，只有那一条要补。"""
    ctx = _ctx()
    reply = _good_adversary_reply()
    check = pl.evaluate_reply(reply, ctx, lane="adversary")
    assert check.ok, check.reasons_zh()

    broken = reply.replace("给人审的部分一页内", "给人审的部分两页内", 1)
    check = pl.evaluate_reply(broken, ctx, lane="adversary")
    assert not check.ok
    assert [item.item_id for item in check.invalid] == ["57"]


def test_redact_credentials_covers_underscore_tokens_bearer_and_key_blocks() -> None:
    """凭证样式只在 redact_credentials 一处管：带下划线的 token、bearer 后面的长串、私钥块、JWT 都要滤掉。"""
    secrets = [
        "ghp_" + "A1b2" * 9,
        "github_pat_" + "Zz9" * 10,
        "Bearer tok_" + "x1Y2" * 8,
        "sk-" + "Zq9" * 9 + "abcd",
        "sk_live_" + "a1B2" * 6,
        "AKIA" + "ABCD1234" * 2,
        "eyJ" + "hbGciOi" * 2 + "." + "eyJzdWIi" * 2 + "." + "SflKxwRJ" * 2,
        "sess_" + "a1b2c3" * 5,
        "Q" * 14 + "7" * 14 + "zz",
    ]
    for secret in secrets:
        cleaned = pl.redact_credentials("前面 " + secret + " 后面")
        assert pl.REDACTED in cleaned and secret not in cleaned, secret
        # bearer 这类带一个词头的，词头后面的那一串也不能留下。
        assert secret.split(" ", 1)[-1] not in cleaned, secret
    block = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow" + "Ab1" * 20 + "\n-----END RSA PRIVATE KEY-----"
    cleaned = pl.redact_credentials("钥匙：\n" + block + "\n下一行照常")
    assert "MIIEow" not in cleaned and "PRIVATE KEY" not in cleaned and "下一行照常" in cleaned
    header = pl.redact_credentials("Authorization: Basic dXNlcjpwYXNzd29yZA==")
    assert "dXNlcjpwYXNzd29yZA" not in header and pl.REDACTED in header
    assert "hunter2-hunter2" not in pl.redact_credentials("password: hunter2-hunter2 已经记下")
    # 平常的话、文件名、命令原样留着。
    for plain in (
        "这份计划可以不写回退办法，覆盖旧文件这一处放行",
        "见 wip/principle_enforcement/plan.md 的 4.10",
        "跑 plan-review waive --finding 12 再看 tests/test_user_quotes.py",
    ):
        assert pl.redact_credentials(plain) == plain


def test_quote_check_brief_wording_and_pass_rule_agree() -> None:
    """任务书里写的放行条件和程序判的是同一份：前三问答「是」、第 4 问（是不是笼统的同意）答「否」。"""
    brief = pl.build_quote_check_brief(pl.ReviewContext(lane="quote_check"), quote="这一处放行")
    assert "四个都要明确回答「是」" not in brief
    assert "第 1、2、3 问都答「是」" in brief and "第 4 问答「否」" in brief
    assert "4. 是不是笼统的同意" in brief
    assert [(key, want) for key, want, _label in pl.QUOTE_CHECK_EXPECTED] == [
        ("q1", "是"), ("q2", "是"), ("q3", "是"), ("q4", "否"),
    ]
    good = {"q1": "是", "q2": "是", "q3": "是", "q4": "否"}
    assert pl.quote_check_passed(good) == (True, "四个问题都明确")
    # 四个都答「是」等于说「这是笼统的同意」：不放行。
    assert pl.quote_check_passed({**good, "q4": "是"})[0] is False
    for key in good:
        assert pl.quote_check_passed({**good, key: "拿不准"})[0] is False
        assert pl.quote_check_passed({k: v for k, v in good.items() if k != key})[0] is False
    assert pl.quote_check_passed({**good, "q1": "否"})[0] is False
    assert pl.quote_check_passed(None)[0] is False and pl.quote_check_passed({})[0] is False
    # 原话核对和异议复核都不是三路里的一路：子任务的 prompt 就是完整任务书。
    assert pl.PROMPT_CARRIED_LANES == ("quote_check", "recheck")


def test_judge_round_reason_notes_single_forward_lane() -> None:
    """单正向加反方通过时，理由标明「正向一路、反方一路」；双正向或空 lanes 标「多路正反审核都跑完」。"""
    single = pl.judge_round(
        pl.JudgeInput(
            review_id=1,
            lanes={"forward1": (True, ""), "adversary": (True, "")},
            findings=(),
        )
    )
    assert single.passed is True
    assert single.reason == "多路正反审核跑完（正向一路、反方一路），没有必须改的问题挡着"

    both = pl.judge_round(
        pl.JudgeInput(
            review_id=2,
            lanes={"forward1": (True, ""), "forward2": (True, ""), "adversary": (True, "")},
            findings=(),
        )
    )
    assert both.passed is True
    assert both.reason == "多路正反审核都跑完，没有必须改的问题挡着"

    empty = pl.judge_round(pl.JudgeInput(review_id=3, lanes={}, findings=()))
    assert empty.passed is True
    assert empty.reason == "多路正反审核都跑完，没有必须改的问题挡着"
