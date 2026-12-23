"""T7: read the rule library and its check table from a committed git ref.

The rule book is read out of the rule repo's *committed* content (`git show <commit>:…`),
never from the working tree and never from `HEAD`: the rule repo may sit on an unapproved
feature branch while the approved text still lives on the main branch.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

from agent_broker import rule_book as rb
from agent_broker.rule_dict import _parse_numbered_rule_file  # cross-parser body check

# One rule file with a plain rule, a rule with indented continuation lines and a rule whose
# body carries a fenced code block (both existing parsers support fences).
RULE_MD = """**doing backbone**

- 第 1 条：先读总则。
- 第 2 条：目的由使用者定。
  1. 第一小点。
  2. 第二小点。
- 第 3 条：正文里可以有代码块：

  ```
  agent-broker plan-count plan.md
  ```
"""

ONE_RULE = """- 第 1 条：正文。
"""

TWO_RULES = """- 第 1 条：表里写明两个部分都不查。
- 第 9 条：表里没写。
"""


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def git(repo: Path, *args: str, check: bool = True) -> str:
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and res.returncode != 0:
        raise AssertionError("git " + " ".join(args) + " 失败：" + res.stderr)
    return res.stdout


def write_files(repo: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def make_repo(tmp_path: Path, files: dict[str, str], *, branch: str = "main") -> Path:
    repo = tmp_path / "rule_repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", branch)
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "t")
    write_files(repo, files)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "rules")
    return repo


def table_text(rows: list[tuple[int, list[str]]], status: str = "状态：使用者已定") -> str:
    head = "| " + " | ".join(rb.TABLE_HEADER) + " |"
    sep = "|" + "|".join(["---"] * len(rb.TABLE_HEADER)) + "|"
    body = [f"| {rid} | " + " | ".join(cells) + " |" for rid, cells in rows]
    return "\n".join([status, "", head, sep, *body]) + "\n"


def both_parts() -> list[str]:
    return ["两者", "是", "是", "否", "是", "是"]


# ---------------------------------------------------------------------------
# committed content, not the working tree
# ---------------------------------------------------------------------------


def test_reads_committed_version_not_worktree(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "rules/backbone.md": RULE_MD,
            "rules/rule_checks.md": table_text([(1, both_parts()), (2, both_parts())]),
        },
    )
    # Uncommitted change in the working tree must not be visible.
    write_files(repo, {"rules/backbone.md": "- 第 1 条：工作区里改过的正文。\n"})

    book = rb.load_rule_book(repo)

    assert book.rules[1].body == "先读总则。"
    assert book.commit == git(repo, "rev-parse", "HEAD").strip()
    assert book.ref == "refs/heads/main"


def test_default_ref_is_main_branch_not_head(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "rules/backbone.md": "- 第 1 条：主分支上的正文。\n",
            "rules/rule_checks.md": table_text([(1, both_parts())]),
        },
    )
    git(repo, "checkout", "-q", "-b", "feature")
    write_files(repo, {"rules/backbone.md": "- 第 1 条：特性分支上的正文。\n"})
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "feature")

    book = rb.load_rule_book(repo)

    assert book.ref == "refs/heads/main"
    assert book.rules[1].body == "主分支上的正文。"
    assert book.commit != git(repo, "rev-parse", "HEAD").strip()


def test_default_ref_falls_back_to_master(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "rules/backbone.md": ONE_RULE,
            "rules/rule_checks.md": table_text([(1, both_parts())]),
        },
        branch="master",
    )

    book = rb.load_rule_book(repo)

    assert book.ref == "refs/heads/master"
    assert book.rules[1].body == "正文。"


def test_explicit_ref_is_read(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "rules/backbone.md": "- 第 1 条：主分支上的正文。\n",
            "rules/rule_checks.md": table_text([(1, both_parts())]),
        },
    )
    git(repo, "checkout", "-q", "-b", "feature")
    write_files(repo, {"rules/backbone.md": "- 第 1 条：特性分支上的正文。\n"})
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "feature")

    book = rb.load_rule_book(repo, "feature")

    assert book.rules[1].body == "特性分支上的正文。"
    assert book.ref == "feature"


# ---------------------------------------------------------------------------
# the table
# ---------------------------------------------------------------------------


def test_unlisted_rule_defaults_to_adversary_must_fix_both_parts(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "rules/backbone.md": TWO_RULES,
            "rules/rule_checks.md": table_text([(1, ["两者", "否", "否", "否", "否", "否"])]),
        },
    )

    book = rb.load_rule_book(repo)

    assert 9 not in book.table
    part1 = [r.id for r in rb.rules_for(book, 1, "adversary")]
    part2 = [r.id for r in rb.rules_for(book, 2, "adversary")]
    assert 9 in part1 and 9 in part2
    assert 1 not in part1 and 1 not in part2
    assert 9 in rb.must_fix_rule_ids(book)
    assert 1 not in rb.must_fix_rule_ids(book)
    # 默认由反方查，程序不查
    assert 9 not in [r.id for r in rb.rules_for(book, 1, "program")]


def test_separator_row_is_not_a_rule_row(tmp_path: Path) -> None:
    """The '|---|---|' line under the header is not a rule row and not a problem."""
    repo = make_repo(
        tmp_path,
        {
            "rules/backbone.md": ONE_RULE,
            "rules/rule_checks.md": table_text([(1, both_parts())]),
        },
    )

    book = rb.load_rule_book(repo)

    assert book.problems == ()
    assert sorted(book.table) == [1]


def test_unknown_program_check_falls_back_to_reviewer(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "rules/backbone.md": ONE_RULE,
            "rules/rule_checks.md": table_text([(1, ["两者", "是", "是", "no_such_check", "否", "是"])]),
        },
    )

    book = rb.load_rule_book(repo)

    assert 1 in [r.id for r in rb.rules_for(book, 1, "adversary")]
    assert 1 not in [r.id for r in rb.rules_for(book, 1, "program")]
    assert any("no_such_check" in p for p in book.problems)


def test_program_only_rules_not_sent_to_adversary(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "rules/backbone.md": "- 第 152 条：字数。\n- 第 168 条：技术细节。\n- 第 169 条：快照。\n",
            "rules/rule_checks.md": table_text(
                [
                    (152, ["两者", "是", "否", "one_page", "否", "是"]),
                    (168, ["两者", "是", "否", "no_code_tokens", "是", "是"]),
                    (169, ["两者", "是", "否", "snapshot_present", "否", "是"]),
                ]
            ),
        },
    )

    book = rb.load_rule_book(repo)

    adversary = [r.id for r in rb.rules_for(book, 1, "adversary")]
    program = [r.id for r in rb.rules_for(book, 1, "program")]
    assert adversary == [168]
    assert program == [152, 168, 169]
    assert rb.rules_for(book, 2, "program") == []


def test_scheme_filter_selects_rows_for_the_plan_scheme(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "rules/backbone.md": "- 第 1 条：两者都管。\n- 第 2 条：只管三路。\n- 第 3 条：只管旧办法。\n",
            "rules/rule_checks.md": table_text(
                [
                    (1, ["两者", "是", "是", "否", "是", "是"]),
                    (2, ["triple", "是", "是", "否", "是", "是"]),
                    (3, ["legacy", "是", "是", "否", "是", "是"]),
                ]
            ),
        },
    )

    book = rb.load_rule_book(repo)

    triple = [r.id for r in rb.rules_for(book, 1, "adversary", scheme="triple")]
    legacy = [r.id for r in rb.rules_for(book, 1, "adversary", scheme="legacy")]
    assert triple == [1, 2]
    assert legacy == [1, 3]


def test_approved_only_for_exact_status_line(tmp_path: Path) -> None:
    cases = {
        "状态：使用者已定": True,
        "状态：待使用者定": False,
        "状态：使用者已定。": False,
        "状态：使用者已定表": False,
        "状态：使用者已定 ": False,
        "状态：使用者已定：": False,
    }
    for i, (status, expected) in enumerate(cases.items()):
        repo = make_repo(
            tmp_path / str(i),
            {
                "rules/backbone.md": ONE_RULE,
                "rules/rule_checks.md": table_text([(1, both_parts())], status=status),
            },
        )
        book = rb.load_rule_book(repo)
        assert book.approved is expected, status


def test_old_unnumbered_rules_refuse_triple(tmp_path: Path) -> None:
    old_rules = "## 标题\n\n1. 旧规则第一条。\n2. 旧规则第二条。\n"
    repo = make_repo(tmp_path, {"rules/backbone.md": old_rules})

    book = rb.load_rule_book(repo)

    assert book.rules == {}
    assert book.approved is False
    assert not book.ready_for_triple
    assert rb.rules_for(book, 1, "adversary") == []


def test_void_ids_never_sent(tmp_path: Path) -> None:
    registry = {
        "version": 1,
        "next_id": 3,
        "rules": {
            "1": {"status": "active", "file": "backbone.md"},
            "2": {"status": "void", "file": "backbone.md", "void_reason": "删掉了"},
        },
    }
    repo = make_repo(
        tmp_path,
        {
            "rules/backbone.md": "- 第 1 条：还在。\n- 第 2 条：已经作废。\n",
            "rules/rule_checks.md": table_text([(1, both_parts()), (2, both_parts())]),
            "rules/rule_registry.json": json.dumps(registry, ensure_ascii=False),
        },
    )

    book = rb.load_rule_book(repo)

    assert 2 in book.void_ids
    assert 2 not in book.rules
    assert 2 not in [r.id for r in rb.rules_for(book, 1, "adversary")]
    assert 2 not in [r.id for r in rb.rules_for(book, 1, "program")]


# ---------------------------------------------------------------------------
# bodies
# ---------------------------------------------------------------------------


def test_bodies_match_rule_dict_parser(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "rules/backbone.md": RULE_MD,
            "rules/rule_checks.md": table_text([(1, both_parts())]),
        },
    )

    book = rb.load_rule_book(repo)

    assert {r.id: r.body for r in book.rules.values()} == _parse_numbered_rule_file(RULE_MD)
    assert book.rules[2].body == "目的由使用者定。\n1. 第一小点。\n2. 第二小点。"
    assert book.rules[3].body.startswith("正文里可以有代码块：")
    assert "agent-broker plan-count plan.md" in book.rules[3].body


def test_rules_in_file_need_not_be_sorted(tmp_path: Path) -> None:
    md = "- 第 300 条：三百。\n- 第 12 条：十二。\n- 第 47 条：四十七。\n"
    repo = make_repo(
        tmp_path,
        {
            "rules/backbone.md": md,
            "rules/rule_checks.md": table_text([(12, both_parts()), (47, both_parts()), (300, both_parts())]),
        },
    )

    book = rb.load_rule_book(repo)

    assert sorted(book.rules) == [12, 47, 300]
    assert book.rules[300].body == "三百。"
    assert [r.id for r in rb.rules_for(book, 1, "adversary")] == [12, 47, 300]


def test_body_hash_is_sha256_of_the_body(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "rules/backbone.md": ONE_RULE,
            "rules/rule_checks.md": table_text([(1, both_parts())]),
        },
    )

    book = rb.load_rule_book(repo)

    assert book.rules[1].body_hash == hashlib.sha256(book.rules[1].body.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------


def test_export_copy_matches_commit(tmp_path: Path) -> None:
    files = {
        "rules/backbone.md": RULE_MD,
        "rules/writing_and_glossary.md": "- 第 400 条：用词。\n",
        "rules/rule_checks.md": table_text([(1, both_parts())]),
    }
    repo = make_repo(tmp_path, files)

    book = rb.load_rule_book(repo)
    dest = tmp_path / "out"
    rb.export_copy(book, dest)

    assert (dest / "backbone.md").read_text(encoding="utf-8") == files["rules/backbone.md"]
    assert (dest / "writing_and_glossary.md").read_text(encoding="utf-8") == files["rules/writing_and_glossary.md"]
    assert (dest / "rule_checks.md").read_text(encoding="utf-8") == files["rules/rule_checks.md"]


# ---------------------------------------------------------------------------
# where the rule repo is
# ---------------------------------------------------------------------------


def test_rules_repo_from_dictionary_path(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "rules/backbone.md": ONE_RULE,
            "rules/rule_dictionary.md": "<!-- rule-dict:index:start -->\n",
            "rules/rule_checks.md": table_text([(1, both_parts())]),
        },
    )

    derived = rb.rules_repo_from_dictionary_path(repo / "rules" / "rule_dictionary.md")

    assert derived == repo
    assert rb.rules_repo_from_dictionary_path(tmp_path / "nowhere" / "rule_dictionary.md") is None
