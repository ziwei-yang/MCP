"""Tests for T10 plan declaration parsing and three-source priority resolution."""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from agent_broker.plan_review import (
    APPLY_CATEGORY_MECHANICAL_BATCH,
    MALFORMED_PLAN_DECLARATION_CODE,
    parse_note_plan_declarations,
    parse_prompt_plan_declarations,
    parse_review_prompt_declaration,
    resolve_apply_plan_declaration,
)


def _init_git_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
    return repo_dir


# ---------------------------------------------------------------------------
# 1. Prompt fixed-line parsing (计划路径：/ 计划路径: / 审核部分：/ 审核部分:)
# ---------------------------------------------------------------------------


class TestPromptFixedLineParsing:
    def test_single_and_multi_plan_cn_and_ascii_colons(self) -> None:
        text = (
            "计划路径：wip/principle_gates/plan.md\n"
            "  计划路径: wip/other/plan.md  \n"
            "   计划路径：/abs/path/with spaces/plan.md\n"
            "\n"
            "【任务】照计划实现。\n"
        )
        res = parse_prompt_plan_declarations(text)
        assert res.present is True
        assert res.has_plan_path is True
        assert res.has_plan_part is False
        assert res.apply_valid is True
        assert res.plan_paths == (
            "wip/principle_gates/plan.md",
            "wip/other/plan.md",
            "/abs/path/with spaces/plan.md",
        )
        assert res.plan_path_errors == ()

    def test_ignores_fenced_code_blocks_and_blockquotes(self) -> None:
        text = (
            "```markdown\n"
            "计划路径：wip/in_backticks.md\n"
            "审核部分：1\n"
            "```\n"
            "   ~~~text\n"
            "计划路径：wip/in_tildes.md\n"
            "审核部分：2\n"
            "   ~~~\n"
            "````\n"
            "```\n"
            "计划路径：wip/still_inside_four_backticks.md\n"
            "````\n"
            "> 计划路径：wip/in_blockquote.md\n"
            "  > 审核部分：2\n"
            "> ```\n"
            "计划路径：wip/real_plan.md\n"
            "审核部分: 2\n"
        )
        res = parse_prompt_plan_declarations(text)
        assert res.has_plan_path is True
        assert res.has_plan_part is True
        assert res.apply_valid is True
        assert res.plan_paths == ("wip/real_plan.md",)
        assert res.plan_parts == (2,)

    def test_unclosed_fence_ignores_until_eof(self) -> None:
        text = (
            "```text\n"
            "计划路径：wip/unclosed.md\n"
        )
        res = parse_prompt_plan_declarations(text)
        assert res.present is False
        assert res.has_plan_path is False
        assert res.plan_paths == ()

    def test_ignores_prose_inline_bullets_and_four_space_indent(self) -> None:
        text = (
            "请参考 wip/principle_gates/plan.md 完成实现。\n"
            "正文顺带提到 计划路径：wip/inline.md 不算。\n"
            "- 计划路径：wip/bullet.md\n"
            "**计划路径**：wip/bold.md\n"
            "    计划路径：wip/four_spaces.md\n"
            "\t计划路径：wip/tab_indent.md\n"
            "    审核部分：2\n"
        )
        res = parse_prompt_plan_declarations(text)
        assert res.present is False
        assert res.has_plan_path is False
        assert res.has_plan_part is False
        assert res.plan_paths == ()
        assert res.plan_parts == ()

    def test_two_plan_lines_one_valid_one_empty_fails_entire_declaration(self) -> None:
        text = (
            "计划路径：wip/a.md\n"
            "计划路径：\n"
        )
        res = parse_prompt_plan_declarations(text)
        assert res.has_plan_path is True
        assert res.apply_valid is False
        assert res.plan_path_errors

    def test_unclosed_quote_in_prompt_plan_line_fails(self) -> None:
        text = '计划路径："wip/my plan.md\n'
        res = parse_prompt_plan_declarations(text)
        assert res.has_plan_path is True
        assert res.apply_valid is False
        assert any("引号" in err for err in res.plan_path_errors)

    def test_quoted_prompt_plan_line_unquotes_cleanly(self) -> None:
        text = '计划路径："wip/my plan.md"\n'
        res = parse_prompt_plan_declarations(text)
        assert res.apply_valid is True
        assert res.plan_paths == ("wip/my plan.md",)

    def test_crlf_line_endings(self) -> None:
        text = "计划路径：wip/crlf.md\r\n审核部分：1\r\n"
        res = parse_prompt_plan_declarations(text)
        assert res.plan_paths == ("wip/crlf.md",)
        assert res.plan_parts == (1,)


# ---------------------------------------------------------------------------
# 2. Note key-value parsing (plan=<path> / plan="<path>" / category=<val>)
# ---------------------------------------------------------------------------


class TestNoteKeyValueParsing:
    def test_free_text_note_is_not_a_declaration(self) -> None:
        for text in (
            None,
            "",
            "   ",
            "apply T10 changes for wip/principle_gates/plan.md",
            "don't break anything here",
            "mechanical_batch without prefix",
            "my_plan=wip/a.md sub_category=mechanical_batch",
            "see https://example.com?plan=wip/a.md",
            "(plan=wip/a.md)",
        ):
            res = parse_note_plan_declarations(text)
            assert res.present is False, f"Expected not present for {text!r}"
            assert res.valid is True
            assert res.plan_paths == ()
            assert res.apply_category is None

    def test_note_ignores_fenced_code_blocks_and_blockquotes(self) -> None:
        note = (
            "```\n"
            "plan=wip/in_fence.md\n"
            "category=mechanical_batch\n"
            "```\n"
            "~~~\n"
            "plan=wip/in_tilde.md\n"
            "~~~\n"
            "> plan=wip/in_quote.md\n"
            "  > category=mechanical_batch\n"
            "ordinary free text\n"
        )
        res = parse_note_plan_declarations(note)
        assert res.present is False
        assert res.valid is True

    def test_note_quoted_path_with_spaces_and_multiple_plans(self) -> None:
        note = 'done applying plan="wip/my dir/plan one.md" plan=wip/two.md\nplan="wip/three 3.md"'
        res = parse_note_plan_declarations(note)
        assert res.present is True
        assert res.valid is True
        assert res.plan_paths == ("wip/my dir/plan one.md", "wip/two.md", "wip/three 3.md")
        assert res.apply_category is None

    def test_note_free_text_apostrophe_does_not_break_valid_plan(self) -> None:
        note = "don't worry plan=wip/ok.md"
        res = parse_note_plan_declarations(note)
        assert res.present is True
        assert res.valid is True
        assert res.plan_paths == ("wip/ok.md",)

    def test_note_mechanical_batch_category(self) -> None:
        res = parse_note_plan_declarations("bulk rename category=mechanical_batch")
        assert res.present is True
        assert res.valid is True
        assert res.apply_category == APPLY_CATEGORY_MECHANICAL_BATCH
        assert res.plan_paths == ()

    def test_note_multi_plan_one_valid_one_empty_rejects_whole_declaration(self) -> None:
        for note in ("plan=a.md plan=", "plan= plan=a.md", 'plan=a.md plan=""', 'plan=a.md plan="   "'):
            res = parse_note_plan_declarations(note)
            assert res.present is True
            assert res.valid is False
            assert res.error_code == MALFORMED_PLAN_DECLARATION_CODE
            assert "note" in res.reason or "备注" in res.reason
            assert "plan=" in res.reason

    def test_note_unclosed_or_stray_quote_fails(self) -> None:
        for note in (
            'plan="wip/unclosed.md',
            'plan=wip/a.md plan="wip/unclosed.md',
            'plan="wip/a.md"extra',
            'plan=wip/stray.md"',
            "plan='wip/single.md",
            'category="mechanical_batch',
        ):
            res = parse_note_plan_declarations(note)
            assert res.present is True
            assert res.valid is False
            assert res.error_code == MALFORMED_PLAN_DECLARATION_CODE
            assert "引号" in res.reason

    def test_note_unknown_or_empty_or_duplicate_category_fails(self) -> None:
        for note in (
            "category=",
            'category=""',
            "category=urgent_hotfix",
            "category=mechanical_batch category=mechanical_batch",
        ):
            res = parse_note_plan_declarations(note)
            assert res.present is True
            assert res.valid is False
            assert res.error_code == MALFORMED_PLAN_DECLARATION_CODE
            assert "mechanical_batch" in res.reason

    def test_note_mixed_plan_and_category_fails(self) -> None:
        res = parse_note_plan_declarations("plan=wip/a.md category=mechanical_batch")
        assert res.present is True
        assert res.valid is False
        assert res.error_code == MALFORMED_PLAN_DECLARATION_CODE
        assert "混写" in res.reason or "二选一" in res.reason


# ---------------------------------------------------------------------------
# 3. Three-source priority (formal > note > prompt) & multi-turn prompts
# ---------------------------------------------------------------------------


class TestThreeSourcePriority:
    def test_formal_wins_over_note_and_prompt_without_merging(self) -> None:
        res = resolve_apply_plan_declaration(
            plan_paths=["wip/formal.md"],
            apply_category=None,
            note="plan=wip/note.md",
            turn_prompts=[(1, "计划路径：wip/prompt.md")],
        )
        assert res.present is True
        assert res.valid is True
        assert res.source == "formal"
        assert res.plan_paths == ("wip/formal.md",)
        assert res.apply_category is None

    def test_formal_category_wins_over_note_and_prompt_without_mixing(self) -> None:
        res = resolve_apply_plan_declaration(
            plan_paths=None,
            apply_category="mechanical_batch",
            note="plan=wip/note.md",
            turn_prompts=[(1, "计划路径：wip/prompt.md")],
        )
        assert res.present is True
        assert res.valid is True
        assert res.source == "formal"
        assert res.apply_category == APPLY_CATEGORY_MECHANICAL_BATCH
        assert res.plan_paths == ()

    def test_note_wins_over_prompt_without_merging(self) -> None:
        res = resolve_apply_plan_declaration(
            plan_paths=None,
            apply_category=None,
            note="plan=wip/note1.md plan=wip/note2.md",
            turn_prompts=[(1, "计划路径：wip/prompt.md")],
        )
        assert res.present is True
        assert res.valid is True
        assert res.source == "note"
        assert res.plan_paths == ("wip/note1.md", "wip/note2.md")

    def test_free_text_note_falls_through_to_prompt(self) -> None:
        res = resolve_apply_plan_declaration(
            plan_paths=[],
            apply_category=None,
            note="apply finished step",
            turn_prompts=[(1, "计划路径：wip/prompt.md\n实现步骤")],
        )
        assert res.present is True
        assert res.valid is True
        assert res.source == "prompt"
        assert res.source_turn_id == 1
        assert res.plan_paths == ("wip/prompt.md",)

    def test_malformed_formal_never_falls_back_to_note_or_prompt(self) -> None:
        # Mixed formal args
        res_mix = resolve_apply_plan_declaration(
            plan_paths=["wip/a.md"],
            apply_category="mechanical_batch",
            note="plan=wip/valid_note.md",
            turn_prompts=[(1, "计划路径：wip/valid_prompt.md")],
        )
        assert res_mix.present is True
        assert res_mix.valid is False
        assert res_mix.source == "formal"
        assert res_mix.error_code == MALFORMED_PLAN_DECLARATION_CODE
        assert "正式参数" in res_mix.reason

        # One valid + one empty in formal plan_paths
        res_empty = resolve_apply_plan_declaration(
            plan_paths=["wip/a.md", "  "],
            apply_category=None,
            note="plan=wip/valid_note.md",
            turn_prompts=[(1, "计划路径：wip/valid_prompt.md")],
        )
        assert res_empty.valid is False
        assert res_empty.source == "formal"
        assert res_empty.error_code == MALFORMED_PLAN_DECLARATION_CODE

        # Unknown formal apply_category
        res_cat = resolve_apply_plan_declaration(
            plan_paths=None,
            apply_category="unknown_cat",
            note="plan=wip/valid_note.md",
            turn_prompts=[(1, "计划路径：wip/valid_prompt.md")],
        )
        assert res_cat.valid is False
        assert res_cat.source == "formal"
        assert res_cat.error_code == MALFORMED_PLAN_DECLARATION_CODE

        # Formal plan_paths passed as bare string instead of list
        res_str = resolve_apply_plan_declaration(
            plan_paths="wip/a.md",
            apply_category=None,
            note="plan=wip/valid_note.md",
        )
        assert res_str.valid is False
        assert res_str.source == "formal"
        assert res_str.error_code == MALFORMED_PLAN_DECLARATION_CODE

    def test_malformed_note_never_falls_back_to_prompt(self) -> None:
        res = resolve_apply_plan_declaration(
            plan_paths=None,
            apply_category=None,
            note="plan=wip/a.md plan=",
            turn_prompts=[(1, "计划路径：wip/valid_prompt.md")],
        )
        assert res.present is True
        assert res.valid is False
        assert res.source == "note"
        assert res.error_code == MALFORMED_PLAN_DECLARATION_CODE
        assert "备注" in res.reason or "note" in res.reason

    def test_multi_turn_picks_latest_turn_with_declaration_and_does_not_merge(self) -> None:
        # Turn 3 has no declaration -> picks Turn 2 (NOT Turn 1, and does NOT merge Turn 1)
        res = resolve_apply_plan_declaration(
            turn_prompts=[
                (1, "计划路径：wip/turn1.md\n第一轮"),
                (2, "计划路径：wip/turn2a.md\n计划路径: wip/turn2b.md\n第二轮"),
                (3, "继续修一个小细节，无声明行"),
            ],
        )
        assert res.present is True
        assert res.valid is True
        assert res.source == "prompt"
        assert res.source_turn_id == 2
        assert res.plan_paths == ("wip/turn2a.md", "wip/turn2b.md")

    def test_multi_turn_order_independent_sorting(self) -> None:
        # Passing turns in descending or unsorted order still selects highest turn_id with declaration
        res = resolve_apply_plan_declaration(
            turn_prompts=[
                (3, "无声明"),
                (1, "计划路径：wip/turn1.md"),
                (2, "计划路径：wip/turn2.md"),
            ],
        )
        assert res.valid is True
        assert res.source_turn_id == 2
        assert res.plan_paths == ("wip/turn2.md",)

    def test_multi_turn_latest_declaration_malformed_never_falls_back_to_earlier_turn(self) -> None:
        # Turn 2 has malformed 计划路径： -> MUST NOT fall back to Turn 1
        res = resolve_apply_plan_declaration(
            turn_prompts=[
                (1, "计划路径：wip/turn1_valid.md"),
                (2, "计划路径：wip/turn2_valid.md\n计划路径：   "),
                (3, "纯续轮文字"),
            ],
        )
        assert res.present is True
        assert res.valid is False
        assert res.source == "prompt"
        assert res.source_turn_id == 2
        assert res.error_code == MALFORMED_PLAN_DECLARATION_CODE
        assert "第 2 轮" in res.reason
        assert "计划路径：" in res.reason

    def test_fenced_declaration_in_later_turn_does_not_shadow_earlier_real_turn(self) -> None:
        res = resolve_apply_plan_declaration(
            turn_prompts=[
                (1, "计划路径：wip/turn1_real.md"),
                (2, "```\n计划路径：\n```\n> 计划路径："),
            ],
        )
        assert res.valid is True
        assert res.source == "prompt"
        assert res.source_turn_id == 1
        assert res.plan_paths == ("wip/turn1_real.md",)

    def test_no_declaration_anywhere_returns_not_present(self) -> None:
        res = resolve_apply_plan_declaration(
            plan_paths=None,
            apply_category=None,
            note="plain note",
            turn_prompts=[(1, "普通任务书"), (2, "审核部分：2")],
        )
        assert res.present is False
        assert res.valid is True
        assert res.source is None
        assert res.plan_paths == ()
        assert res.apply_category is None


# ---------------------------------------------------------------------------
# 4. Plan-review prompt declaration validation (parse_review_prompt_declaration)
# ---------------------------------------------------------------------------


class TestReviewPromptDeclaration:
    def test_no_declaration_returns_not_present(self) -> None:
        res = parse_review_prompt_declaration("请帮忙审一下这段代码改动，参考 wip/a.md。")
        assert res.present is False
        assert res.valid is True
        assert res.plan_path is None
        assert res.plan_part is None
        assert res.identity is None

    def test_valid_review_declaration_without_and_with_repo_root(self, tmp_path: Path) -> None:
        repo = _init_git_repo(tmp_path / "repo")
        plan_file = repo / "wip" / "demo" / "plan.md"
        plan_file.parent.mkdir(parents=True, exist_ok=True)
        plan_file.write_text("# Demo plan\n", encoding="utf-8")

        prompt = "计划路径：wip/demo/plan.md\n审核部分：2\n请审核第 2 部分。"

        pure = parse_review_prompt_declaration(prompt)
        assert pure.present is True
        assert pure.valid is True
        assert pure.plan_path == "wip/demo/plan.md"
        assert pure.plan_part == 2
        assert pure.identity is None

        resolved = parse_review_prompt_declaration(prompt, base_repo_root=repo)
        assert resolved.present is True
        assert resolved.valid is True
        assert resolved.plan_part == 2
        assert resolved.identity is not None
        assert resolved.identity.plan_repo_root == str(repo.resolve())
        assert resolved.identity.plan_rel_path == "wip/demo/plan.md"

    def test_review_missing_part_fails_clearly(self) -> None:
        res = parse_review_prompt_declaration("计划路径：wip/a.md\n请审核。")
        assert res.present is True
        assert res.valid is False
        assert res.error_code == MALFORMED_PLAN_DECLARATION_CODE
        assert "审核部分" in res.reason

    def test_review_part_without_path_fails_clearly(self) -> None:
        res = parse_review_prompt_declaration("审核部分：2\n请审核。")
        assert res.present is True
        assert res.valid is False
        assert res.error_code == MALFORMED_PLAN_DECLARATION_CODE
        assert "计划路径" in res.reason

    def test_review_multiple_plans_fails_clearly(self) -> None:
        res = parse_review_prompt_declaration(
            "计划路径：wip/a.md\n计划路径: wip/b.md\n审核部分：2\n"
        )
        assert res.present is True
        assert res.valid is False
        assert res.error_code == MALFORMED_PLAN_DECLARATION_CODE
        assert "多份" in res.reason or "1 份" in res.reason

    def test_review_invalid_part_value_fails_clearly(self) -> None:
        for bad in ("审核部分：", "审核部分：0", "审核部分：3", "审核部分：第2部分", "审核部分：two"):
            res = parse_review_prompt_declaration(f"计划路径：wip/a.md\n{bad}\n")
            assert res.present is True
            assert res.valid is False
            assert res.error_code == MALFORMED_PLAN_DECLARATION_CODE
            assert "1" in res.reason and "2" in res.reason

    def test_review_duplicate_part_lines_fails_clearly(self) -> None:
        res = parse_review_prompt_declaration(
            "计划路径：wip/a.md\n审核部分：1\n审核部分：2\n"
        )
        assert res.present is True
        assert res.valid is False
        assert res.error_code == MALFORMED_PLAN_DECLARATION_CODE
        assert "审核部分" in res.reason

    def test_review_unresolvable_path_fails_when_repo_root_given(self, tmp_path: Path) -> None:
        repo = _init_git_repo(tmp_path / "repo")
        outside = tmp_path / "outside.md"
        outside.write_text("# Not in git repo\n", encoding="utf-8")

        # Missing file
        res_missing = parse_review_prompt_declaration(
            "计划路径：wip/does_not_exist.md\n审核部分：2\n",
            base_repo_root=repo,
        )
        assert res_missing.present is True
        assert res_missing.valid is False
        assert res_missing.error_code == MALFORMED_PLAN_DECLARATION_CODE
        assert "无法换算" in res_missing.reason
        assert "计划路径：" in res_missing.reason

        # Outside git repo
        res_outside = parse_review_prompt_declaration(
            f"计划路径：{outside}\n审核部分：1\n",
            base_repo_root=repo,
        )
        assert res_outside.present is True
        assert res_outside.valid is False
        assert res_outside.error_code == MALFORMED_PLAN_DECLARATION_CODE
        assert "无法换算" in res_outside.reason
