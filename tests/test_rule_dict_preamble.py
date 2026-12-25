"""Role-based rule dictionary entries in the subagent opening preamble (``rules.py`` / ``runner.py``)."""

from __future__ import annotations

from pathlib import Path
import re

import pytest

from _rule_dict_fixture import (
    build_dict_text,
    git,
    init_git,
    make_dict_repo,
    make_numbered_dict_repo,
    make_realistic_dict_repo,
)
from agent_broker.db import BrokerDB
from agent_broker.rules import (
    COMPACT_SAFETY_REDLINES,
    ROLE_ENTRIES_TOTAL_MAX_BYTES,
    ROLE_ENTRY_MAX_BYTES,
    build_rules_preamble,
    discover_repo_rules,
)
from agent_broker.runner import BrokerService


SECTION_HEADER = "### Rule Dictionary Entries (role-specific)"
ALL_SENTINELS = {
    "plan_request": "PLAN_ENTRY_SENTINEL",
    "edit_code": "EDIT_ENTRY_SENTINEL",
    "debug": "DEBUG_ENTRY_SENTINEL",
    "write_test": "WRITE_TEST_SENTINEL",
    "dispatch": "DISPATCH_ENTRY_SENTINEL",
    "review": "REVIEW_ENTRY_SENTINEL",
    "deliver": "DELIVER_ENTRY_SENTINEL",
    "writing": "WRITING_ENTRY_SENTINEL",
    "git_commit": "GIT_ENTRY_SENTINEL",
    "delete": "DELETE_ENTRY_SENTINEL",
    "host_safety": "HOST_ENTRY_SENTINEL",
    "compact_resume": "COMPACT_ENTRY_SENTINEL",
    "user_correction": "USER_CORRECTION_SENTINEL",
}
ROLE_EXPECTED = {
    "explore": ["debug", "host_safety"],
    "implement": ["edit_code", "write_test", "deliver", "delete"],
    "test": ["edit_code", "write_test", "deliver", "delete"],
    "review": ["review"],
    "code_review": ["review"],
    "plan_review": ["review"],
    "planner": ["plan_request", "writing"],
}


def _section(preamble: str) -> str:
    start = preamble.index(SECTION_HEADER)
    end = preamble.find("\n\n---\n\n", start)
    return preamble[start: end if end >= 0 else len(preamble)]


@pytest.mark.parametrize("role", sorted(ROLE_EXPECTED))
def test_each_role_gets_its_entries(tmp_path: Path, role: str) -> None:
    repo = make_dict_repo(tmp_path / "repo")
    found = discover_repo_rules(repo, repo, role=role)
    rd_entries = [r for r in found if r.kind == "rule_dict_entry"]
    assert [r.inline_content.split("\n", 1)[0] for r in rd_entries] == [f"[{i}]" for i in ROLE_EXPECTED[role]]
    assert all(r.path == (repo / "rules" / "rule_dictionary.md").resolve() for r in rd_entries)

    pre = build_rules_preamble(found, driver="claude")
    assert pre.count(SECTION_HEADER) == 1
    section = _section(pre)
    for eid, sentinel in ALL_SENTINELS.items():
        if eid in ROLE_EXPECTED[role]:
            assert sentinel in section, (role, eid)
            assert f"[{eid}]" in section
        else:
            assert sentinel not in pre, (role, eid)
    # Placement: after the entry-file section(s), before Project Principles (TL;DR) and the rules list
    assert pre.index("### Mandatory Repository Rules") < pre.index(SECTION_HEADER)
    assert pre.index(SECTION_HEADER) < pre.index("### Project Principles (TL;DR)")
    assert pre.index("### Project Principles (TL;DR)") < pre.index("### Mandatory Companion Rule Files")
    assert pre.rstrip().endswith(COMPACT_SAFETY_REDLINES.strip())


def test_role_entries_byte_caps(tmp_path: Path) -> None:
    assert ROLE_ENTRY_MAX_BYTES == 24576
    assert ROLE_ENTRIES_TOTAL_MAX_BYTES == 49152
    big3 = [(f"big{i}", "", "implement", False, False, f"### Big {i}\nBIG{i}_HEAD " + ("长" * 3000)) for i in range(3)]
    repo3 = make_dict_repo(tmp_path / "r3", dict_text=build_dict_text(specs=big3))
    sec3 = _section(build_rules_preamble(discover_repo_rules(repo3, repo3, role="implement"), driver="codex"))
    blocks3 = sec3[len(SECTION_HEADER) + 2:].split("\n\n[")
    assert len(blocks3) == 3
    for i, blk in enumerate(blocks3):
        text = blk if i == 0 else "[" + blk
        assert len(text.encode("utf-8")) <= ROLE_ENTRY_MAX_BYTES
        assert f"BIG{i}_HEAD" in text

    big8 = [(f"big{i}", "", "implement", False, False, f"### Big {i}\nBIG{i}_HEAD " + ("长" * 3000)) for i in range(8)]
    repo8 = make_dict_repo(tmp_path / "r8", dict_text=build_dict_text(specs=big8))
    sec8 = _section(build_rules_preamble(discover_repo_rules(repo8, repo8, role="implement"), driver="codex"))
    body8 = sec8[len(SECTION_HEADER) + 2:]
    assert len(body8.encode("utf-8")) <= ROLE_ENTRIES_TOTAL_MAX_BYTES
    for i in range(8):
        assert f"BIG{i}_HEAD" in body8
    assert body8.encode("utf-8").decode("utf-8") == body8


def test_linked_worktree_origin_fallback_finds_dictionary(tmp_path: Path) -> None:
    origin = make_dict_repo(tmp_path / "proj" / "origin_repo", with_marker=False, with_dict=False, fake_git=False)
    init_git(origin)
    git(origin, "add", ".")
    git(origin, "commit", "-q", "-m", "init")
    make_dict_repo(origin, fake_git=False)  # dictionary only in the live main checkout
    wt = tmp_path / "store" / "t-1"
    git(origin, "worktree", "add", "-q", "--detach", str(wt), "HEAD")
    found = discover_repo_rules(wt, origin, role="implement")
    pre = build_rules_preamble(found, driver="agy")
    assert "EDIT_ENTRY_SENTINEL" in _section(pre)
    assert "WRITE_TEST_SENTINEL" in pre


def test_no_dictionary_or_no_role_is_byte_identical(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    (plain / ".git").mkdir(parents=True)
    agents = "# Plain repo\nBe careful.\n"
    (plain / "AGENTS.md").write_text(agents, encoding="utf-8")
    golden = (
        f"### Mandatory Repository Rules ({plain / 'AGENTS.md'})\n\n{agents.strip()}"
        f"\n\n---\n\n{COMPACT_SAFETY_REDLINES.strip()}"
    )
    assert build_rules_preamble(discover_repo_rules(plain, plain), driver="codex") == golden
    for role in (None, "implement", "planner", "explore"):
        found = discover_repo_rules(plain, plain, role=role)
        assert not any(r.kind == "rule_dict_entry" for r in found)
        assert build_rules_preamble(found, driver="codex") == golden

    # Dictionary repo with role=None: identical to the call without the role argument, no section
    repo = make_dict_repo(tmp_path / "repo")
    base = build_rules_preamble(discover_repo_rules(repo, repo), driver="claude")
    assert build_rules_preamble(discover_repo_rules(repo, repo, role=None), driver="claude") == base
    assert SECTION_HEADER not in base
    # Unknown role -> no entries -> identical too
    assert build_rules_preamble(discover_repo_rules(repo, repo, role="nobody"), driver="claude") == base


def _make_stub_service(tmp_path: Path) -> BrokerService:
    svc = object.__new__(BrokerService)
    svc.db = BrokerDB(tmp_path / "state.db")
    return svc


def test_runner_passes_role_on_turn1_and_reply_turn2(tmp_path: Path) -> None:
    repo = make_dict_repo(tmp_path / "repo")
    svc = _make_stub_service(tmp_path)
    svc.db.create_task(
        task_id="t-rd1", role="implement", mode="write", repo_root=str(repo), workdir=str(repo),
        target_branch="main", base_oid="0" * 40, prompt="Implement T1",
    )
    task, turn1 = svc.db.get_task_and_turn("t-rd1", 1)
    p1 = svc._build_full_prompt(task, turn1, repo, "minimax")
    assert SECTION_HEADER in p1
    assert "EDIT_ENTRY_SENTINEL" in p1 and "DELIVER_ENTRY_SENTINEL" in p1
    assert "REVIEW_ENTRY_SENTINEL" not in p1

    with svc.db._connect() as conn:
        conn.execute("UPDATE turns SET status='completed' WHERE task_id='t-rd1' AND turn_id=1")
    svc.db.reply_task("t-rd1", 1, "Implement T2")
    task2, turn2 = svc.db.get_task_and_turn("t-rd1", 2)
    p2 = svc._build_full_prompt(task2, turn2, repo, "minimax")
    assert SECTION_HEADER in p2 and "EDIT_ENTRY_SENTINEL" in p2

    svc.db.create_task(
        task_id="t-rd2", role="planner", mode="write", repo_root=str(repo), workdir=str(repo),
        target_branch="main", base_oid="0" * 40, prompt="Plan it", plan_stage="part1_logic",
    )
    tp, turnp = svc.db.get_task_and_turn("t-rd2", 1)
    pp = svc._build_full_prompt(tp, turnp, repo, "agy")
    assert "PLAN_ENTRY_SENTINEL" in pp and "WRITING_ENTRY_SENTINEL" in pp
    assert "EDIT_ENTRY_SENTINEL" not in pp


def test_t2_role_fixed_prompt_additions_keep_rules_preamble_byte_identical(tmp_path: Path) -> None:
    from agent_broker.plan_review import PLAN_BODY_END_MARKER, build_plan_review_binding

    repo = make_dict_repo(tmp_path / "repo")
    extra_sentence = "做了超出任务书的改动，请在回报里单独列出改了什么、为什么"
    svc = _make_stub_service(tmp_path)

    # Rules preamble itself stays byte-identical (not modified by T2 role additions)
    found_impl = discover_repo_rules(repo, repo, role="implement")
    pre_impl = build_rules_preamble(found_impl, driver="codex")
    assert extra_sentence not in pre_impl

    # implement & test get the extra sentence on BOTH turn 1 and reply turn 2
    for role in ("implement", "test"):
        tid = f"t-{role}-extra"
        svc.db.create_task(
            task_id=tid, role=role, mode="write", repo_root=str(repo), workdir=str(repo),
            target_branch="main", base_oid="0" * 40, prompt="Do step 1",
        )
        t1, tr1 = svc.db.get_task_and_turn(tid, 1)
        p1 = svc._build_full_prompt(t1, tr1, repo, "codex")
        assert p1.startswith(pre_impl)
        assert extra_sentence in p1
        assert "PLAN_REVIEW_RESULT" not in p1

        with svc.db.immediate() as conn:
            conn.execute("UPDATE turns SET status='completed' WHERE task_id=? AND turn_id=1", (tid,))
        svc.db.reply_task(tid, 1, "Do step 2")
        t2, tr2 = svc.db.get_task_and_turn(tid, 2)
        p2 = svc._build_full_prompt(t2, tr2, repo, "codex")
        assert extra_sentence in p2

    # explore and planner MUST NOT get the extra-edits sentence
    svc.db.create_task(
        task_id="t-exp-no-extra", role="explore", mode="read_only", repo_root=str(repo), workdir=str(repo),
        target_branch="main", base_oid="0" * 40, prompt="Inspect",
    )
    te, tre = svc.db.get_task_and_turn("t-exp-no-extra", 1)
    assert extra_sentence not in svc._build_full_prompt(te, tre, repo, "codex")

    svc.db.create_task(
        task_id="t-pln-no-extra", role="planner", mode="write", repo_root=str(repo), workdir=str(repo),
        target_branch="main", base_oid="0" * 40, prompt="Plan", plan_stage="part1_logic",
    )
    tpl, trpl = svc.db.get_task_and_turn("t-pln-no-extra", 1)
    assert extra_sentence not in svc._build_full_prompt(tpl, trpl, repo, "agy")

    # Unbound review has NO mandatory plan questions / result format; bound review HAS them + P0/P1 evidence
    svc.db.create_task(
        task_id="t-rev-unbound", role="review", mode="read_only", repo_root=str(repo), workdir=str(repo),
        target_branch="main", base_oid="0" * 40, prompt="General review",
    )
    tu, tru = svc.db.get_task_and_turn("t-rev-unbound", 1)
    pu = svc._build_full_prompt(tu, tru, repo, "codex")
    assert "### Review Evidence Standard (Mandatory for P0/P1)" in pu
    assert "PLAN_REVIEW_RESULT" not in pu
    assert "根源消灭" not in pu

    plan_file = repo / "wip" / "p" / "plan.md"
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    plan_file.write_text(f"# Plan\n\nBody.\n{PLAN_BODY_END_MARKER}\n", encoding="utf-8")
    binding = build_plan_review_binding(str(plan_file), 2, base_repo_root=repo)
    svc.db.create_task(
        task_id="t-rev-bound", role="plan_review", mode="read_only", repo_root=str(repo), workdir=str(repo),
        target_branch="main", base_oid="0" * 40, prompt="Review plan", plan_review=binding,
    )
    tb, trb = svc.db.get_task_and_turn("t-rev-bound", 1)
    pb = svc._build_full_prompt(tb, trb, repo, "codex")
    assert "### Review Evidence Standard (Mandatory for P0/P1)" in pb
    assert str(plan_file.resolve()) in pb
    assert "第 2 部分" in pb
    assert "同类问题" in pb and "根源消灭" in pb and "不适用" in pb
    assert "PLAN_REVIEW_RESULT" in pb
    assert extra_sentence not in pb


def test_preamble_expands_rule_ids(tmp_path: Path) -> None:
    repo = make_numbered_dict_repo(tmp_path / "num_repo")
    found = discover_repo_rules(repo, repo, role="implement")
    rd_entries = [r for r in found if r.kind == "rule_dict_entry"]
    assert [r.inline_content.split("\n", 1)[0] for r in rd_entries] == ["[edit_code]", "[write_test]", "[deliver]"]

    pre = build_rules_preamble(found, driver="codex")
    sec = _section(pre)
    assert "- 第 12 条：出现计划没预料到的问题先回原计划，改计划重新过审核后才合入。" in sec
    assert "- 第 57 条：任何行为改动先写计划，失败测试先于修复落地。" in sec
    assert "- 第 58 条：禁止筛选或躲避合法输入让测试变绿。" in sec
    assert "- 第 59 条：纯函数可模拟就造输入测，边角情况直接造输入密集测试。" in sec
    assert "- 第 1 条：动手前先读项目的总设计原则和目标模块的设计文档，全程照做。" in sec
    # Byte caps respected when many/large rules expand across entries
    big_files = {"01_a.md": "\n".join(f"- 第 {i} 条：规则{i}_" + ("长" * 200) for i in range(1, 21)) + "\n"}
    big_specs = [
        (f"e{k}", "", "implement", False, False, f"### Entry {k}\n第 {k*4+1}-{k*4+4} 条")
        for k in range(5)
    ]
    big_repo = make_numbered_dict_repo(tmp_path / "big_num", rule_files=big_files, include_registry=False, specs=big_specs)
    big_found = discover_repo_rules(big_repo, big_repo, role="implement")
    big_sec = _section(build_rules_preamble(big_found, driver="claude"))
    body = big_sec[len(SECTION_HEADER) + 2:]
    assert len(body.encode("utf-8")) <= ROLE_ENTRIES_TOTAL_MAX_BYTES
    assert body.encode("utf-8").decode("utf-8") == body
    for de in [r for r in big_found if r.kind == "rule_dict_entry"]:
        assert de.inline_content is not None
        assert len(de.inline_content.encode("utf-8")) <= ROLE_ENTRY_MAX_BYTES
    # Every body is pasted whole; no per-number placeholder line is left
    assert "（见" not in body
    assert len(_pasted_rule_ids(body)) == 20


# ---------------------------------------------------------------------------
# T5 rework: realistic-scale library, every preamble entry pastes every body
# ---------------------------------------------------------------------------


def _pasted_rule_ids(text: str) -> list[int]:
    return [int(m.group(1)) for m in re.finditer(r"(?m)^- 第 ([0-9]+) 条：", text)]


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        ("planner", [("plan_request", 124), ("ask_user", 44), ("writing", 49)]),
        ("implement", [("edit_code", 34), ("write_test", 37), ("deliver", 33), ("delete", 13)]),
        ("test", [("edit_code", 34), ("write_test", 37), ("deliver", 33), ("delete", 13)]),
        ("explore", [("debug", 43), ("host_safety", 63)]),
        ("review", [("review", 62)]),
        ("code_review", [("review", 62)]),
        ("plan_review", [("review", 62)]),
    ],
)
def test_realistic_library_preamble_pastes_every_body(
    tmp_path: Path, role: str, expected: list[tuple[str, int]]
) -> None:
    repo = make_realistic_dict_repo(tmp_path / f"real_{role}")
    found = discover_repo_rules(repo, repo, role=role)
    rd_entries = [r for r in found if r.kind == "rule_dict_entry"]
    assert [r.inline_content.split("\n", 1)[0] for r in rd_entries] == [f"[{eid}]" for eid, _ in expected]
    for entry, (eid, count) in zip(rd_entries, expected):
        assert entry.inline_content is not None
        ids = _pasted_rule_ids(entry.inline_content)
        assert len(ids) == count, (eid, len(ids), count)
        assert "（见" not in entry.inline_content
        assert len(entry.inline_content.encode("utf-8")) <= ROLE_ENTRY_MAX_BYTES

    pre = build_rules_preamble(found, driver="claude")
    sec = _section(pre)
    body = sec[len(SECTION_HEADER) + 2:]
    assert len(body.encode("utf-8")) <= ROLE_ENTRIES_TOTAL_MAX_BYTES
    assert len(_pasted_rule_ids(body)) == sum(c for _, c in expected)
    assert "（见" not in body
