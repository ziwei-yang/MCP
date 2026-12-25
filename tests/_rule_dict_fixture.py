"""Shared fixture builders for rule dictionary tests (mirrors the production dictionary format)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess


FIXTURE_CONFIG: dict = {
    "version": 1,
    "fresh_calls": 5,
    "notes": {
        "block": "NOTE_BLOCK_SENTINEL first time in a while; check the entry below then retry.",
        "stop": "NOTE_STOP_SENTINEL self-check before finishing.",
        "danger": "NOTE_DANGER_SENTINEL command rejected.",
    },
    "edit_code": {
        "code_exts": [".py", ".sh", ".bash", ".zsh", ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp",
                      ".hxx", ".ipp", ".rs", ".go", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".pl", ".rb",
                      ".lua", ".sql", ".cmake", ".mk", ".ipynb", ".service"],
        "code_names": ["Makefile", "GNUmakefile", "CMakeLists.txt", "Dockerfile"],
        "config_exts": [".toml", ".yaml", ".yml", ".ini", ".cfg", ".conf", ".json"],
        "draft_dirs": ["wip", "issues"],
    },
    "wrappers": {"sudo": ["-u", "-g", "-C", "-D"], "env": ["-u"], "nice": ["-n"], "nohup": [], "time": [], "command": []},
    "command_triggers": [
        {"trigger": "git_commit_push", "program": ["git"], "subcommand": ["commit", "push"],
         "opts_with_value": ["-C", "-c", "--git-dir", "--work-tree"]}
    ],
    "deny": [
        {"id": "git_stash", "entry": "debug", "program": ["git"], "subcommand": ["stash"],
         "opts_with_value": ["-C", "-c", "--git-dir", "--work-tree"]},
        {"id": "kill_by_cmdline", "entry": "host_safety", "program": ["pkill", "pgrep"],
         "short_flag": "f", "long_flags": ["--full"]},
        {"id": "rm_literal_abs", "entry": "delete", "program": ["rm"],
         "operands_must_match": "^/(?!\\.\\.(?:/|$))[^/$`~*?\\[{]+(/|$)"},
        {"id": "co_authored_by", "entry": "git_commit", "program": ["git"], "subcommand": ["commit"],
         "opts_with_value": ["-C", "-c", "--git-dir", "--work-tree"],
         "arg_line_regex": "(?i)^\\s*co-authored-by:\\s*\\S"},
    ],
}

INDEX_BODY = (
    "### Action index (look up the same id below before acting)\n"
    "- INDEX_SENTINEL edit code or scripts `edit_code`: **Write the failing test first**\n"
    "- dispatch a subagent `dispatch`: **Brief is self-contained**\n"
    "- deliver `deliver`: **Were all requirements done?**"
)


def _entry(eid: str, triggers: str, roles: str, block_first: bool, attach_tldr: bool, body: str) -> str:
    return (
        f'<!-- rule-dict:entry id="{eid}" triggers="{triggers}" roles="{roles}" '
        f'block_first="{"true" if block_first else "false"}" attach_tldr="{"true" if attach_tldr else "false"}" -->\n'
        f"{body}\n"
        "<!-- rule-dict:entry:end -->\n"
    )


ENTRY_SPECS: list[tuple[str, str, str, bool, bool, str]] = [
    ("plan_request", "", "planner", False, False, "### Plan a request\n- **PLAN_ENTRY_SENTINEL**"),
    ("edit_code", "edit_code", "implement,test", True, True,
     "### Edit code or scripts (even one line)\n- **EDIT_ENTRY_SENTINEL** `rules/02.md` (keyword: `failing test`)"),
    ("debug", "", "explore", False, False, "### Debug\n- **DEBUG_ENTRY_SENTINEL**"),
    ("write_test", "", "implement,test", False, False, "### Write tests\n- **WRITE_TEST_SENTINEL**"),
    ("dispatch", "dispatch_subagent", "", True, False, "### Dispatch a subagent\n- **DISPATCH_ENTRY_SENTINEL**"),
    ("review", "", "review,code_review,plan_review", False, False, "### Review\n- **REVIEW_ENTRY_SENTINEL**"),
    ("deliver", "stop_after_edit", "implement,test", False, False, "### Deliver\n- **DELIVER_ENTRY_SENTINEL**"),
    ("writing", "stop_after_edit", "planner", False, False, "### Writing for humans\n- **WRITING_ENTRY_SENTINEL**"),
    ("git_commit", "git_commit_push", "", True, False, "### Git commit or push\n- **GIT_ENTRY_SENTINEL**"),
    ("delete", "", "implement,test", False, False, "### Delete files\n- **DELETE_ENTRY_SENTINEL**"),
    ("host_safety", "", "explore", False, False, "### Host safety\n- **HOST_ENTRY_SENTINEL**"),
    ("compact_resume", "compact_resume", "", False, False, "### After compaction\n- **COMPACT_ENTRY_SENTINEL**"),
    ("user_correction", "", "", False, False, "### User correction\n- **USER_CORRECTION_SENTINEL**"),
]


def build_dict_text(
    *,
    config: dict | None = None,
    raw_config: str | None = None,
    include_config: bool = True,
    specs: list[tuple[str, str, str, bool, bool, str]] | None = None,
) -> str:
    cfg_text = raw_config if raw_config is not None else json.dumps(config if config is not None else FIXTURE_CONFIG, ensure_ascii=False, indent=2)
    parts = [
        '<!-- rule-dict:sources files="01_a.md,02_b.md" extra="../../other/doc/principles.md" -->',
        "# Rule dictionary: look up rules by the action you are about to take",
        "",
        "Usage: find the action in the index, then read the entry with the same id.",
        "",
        "<!-- rule-dict:index:start -->",
        INDEX_BODY,
        "<!-- rule-dict:index:end -->",
        "",
        "## Entries",
        "",
        "Example of the marker syntax (inside a fence, must be ignored):",
        "```text",
        '<!-- rule-dict:entry id="fake_fenced" triggers="edit_code" roles="implement" block_first="true" attach_tldr="false" -->',
        "FAKE_FENCED_SENTINEL",
        "<!-- rule-dict:entry:end -->",
        "```",
        "",
    ]
    for spec in (specs if specs is not None else ENTRY_SPECS):
        parts.append(_entry(*spec))
    parts += [
        "## Unmapped",
        "",
        "<!-- rule-dict:unmapped:start -->",
        "<!-- rule-dict:unmapped:end -->",
        "",
    ]
    if include_config:
        parts += [
            "## Config",
            "",
            "<!-- rule-dict:config:start -->",
            "```json",
            cfg_text,
            "```",
            "<!-- rule-dict:config:end -->",
            "",
        ]
    return "\n".join(parts)


def agents_md_with_marker(src: str = "rules/rule_dictionary.md") -> str:
    return (
        "# Repo rules\n"
        "Read `doc/principles.md` first.\n\n"
        f'<!-- rule-dict:index:start src="{src}" -->\n'
        f"{INDEX_BODY}\n"
        "<!-- rule-dict:index:end -->\n"
    )


PRINCIPLES_DOC = "# Principles\n\n## TL;DR\n- TLDR_SENTINEL keep functions pure\n\n## Details\nlong text\n"


def make_dict_repo(
    root: Path,
    *,
    dict_text: str | None = None,
    with_marker: bool = True,
    with_dict: bool = True,
    fake_git: bool = True,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if fake_git:
        (root / ".git").mkdir(exist_ok=True)
    (root / "AGENTS.md").write_text(
        agents_md_with_marker() if with_marker else "# Repo rules\nRead `doc/principles.md` first.\n",
        encoding="utf-8",
    )
    (root / "doc").mkdir(exist_ok=True)
    (root / "doc" / "principles.md").write_text(PRINCIPLES_DOC, encoding="utf-8")
    if with_dict:
        (root / "rules").mkdir(exist_ok=True)
        (root / "rules" / "rule_dictionary.md").write_text(
            dict_text if dict_text is not None else build_dict_text(), encoding="utf-8"
        )
    (root / "src").mkdir(exist_ok=True)
    return root


NUMBERED_RULE_FILES: dict[str, str] = {
    "backbone.md": (
        "# backbone.md\n"
        "全局通用主线规则。\n\n"
        "- 第 1 条：动手前先读项目的总设计原则和目标模块的设计文档，全程照做。\n"
        "- 第 2 条：目的、方向、逻辑步骤由使用者定。\n"
    ),
    "01_a.md": (
        "# 01_a.md\n"
        "协作与计划规则。\n\n"
        "- 第 12 条：出现计划没预料到的问题先回原计划，改计划重新过审核后才合入。\n"
        "- 第 13 条：没有特别原因绝不引入任何锁结构。\n"
        "- 第 14 条：拒收或跳过必须最小粒度，禁止一刀切连坐无关数据。\n"
    ),
    "02_b.md": (
        "# 02_b.md\n"
        "执行与测试规则。\n\n"
        "- 第 57 条：任何行为改动先写计划，失败测试先于修复落地。\n"
        "- 第 58 条：禁止筛选或躲避合法输入让测试变绿。\n"
        "- 第 59 条：纯函数可模拟就造输入测，边角情况直接造输入密集测试。\n"
    ),
}

NUMBERED_REGISTRY: dict = {
    "version": 1,
    "next_id": 61,
    "rules": {
        "1": {"status": "active", "file": "backbone.md", "origin_text": "动手前先读项目的总设计原则和目标模块的设计文档，全程照做。", "split_from": None, "split_into": []},
        "2": {"status": "active", "file": "backbone.md", "origin_text": "目的、方向、逻辑步骤由使用者定。", "split_from": None, "split_into": []},
        "12": {"status": "active", "file": "01_a.md", "origin_text": "出现计划没预料到的问题先回原计划，改计划重新过审核后才合入。", "split_from": None, "split_into": []},
        "13": {"status": "active", "file": "01_a.md", "origin_text": "没有特别原因绝不引入任何锁结构。", "split_from": None, "split_into": []},
        "14": {"status": "active", "file": "01_a.md", "origin_text": "拒收或跳过必须最小粒度，禁止一刀切连坐无关数据。", "split_from": None, "split_into": []},
        "57": {"status": "active", "file": "02_b.md", "origin_text": "任何行为改动先写计划，失败测试先于修复落地。", "split_from": None, "split_into": []},
        "58": {"status": "active", "file": "02_b.md", "origin_text": "禁止筛选或躲避合法输入让测试变绿。", "split_from": None, "split_into": []},
        "59": {"status": "active", "file": "02_b.md", "origin_text": "纯函数可模拟就造输入测，边角情况直接造输入密集测试。", "split_from": None, "split_into": []},
        "60": {"status": "void", "origin_text": "已经作废的旧规则原文。", "void_reason": "已不再适用", "split_from": None, "split_into": []},
    },
    "dropped_clauses": [],
    "single_ref_ok": [],
}

NUMBERED_ENTRY_SPECS: list[tuple[str, str, str, bool, bool, str]] = [
    ("edit_code", "edit_code", "implement,test", True, True,
     "### 准备改代码或脚本\n什么时候算：改任何代码或脚本。\n第 12、57、58 条"),
    ("write_test", "", "implement,test", False, False,
     "### 写测试、跑测试\n第 57-59 条"),
    ("deliver", "stop_after_edit", "implement,test", False, False,
     "### 准备交活\n第 1、2 条"),
    ("compact_resume", "compact_resume", "", False, False,
     "### 压缩之后\n第 12、13 条"),
]


def make_numbered_dict_repo(
    root: Path,
    *,
    rule_files: dict[str, str] | None = None,
    registry: dict | str | None = None,
    include_registry: bool = True,
    specs: list[tuple[str, str, str, bool, bool, str]] | None = None,
    config: dict | None = None,
    fake_git: bool = True,
) -> Path:
    """Create a temp repo with a numbered rule library and ID-only rule dictionary."""
    dict_text = build_dict_text(
        config=config,
        specs=specs if specs is not None else NUMBERED_ENTRY_SPECS,
    )
    make_dict_repo(root, dict_text=dict_text, fake_git=fake_git)
    rules_dir = root / "rules"
    files = NUMBERED_RULE_FILES if rule_files is None else rule_files
    for name, content in files.items():
        (rules_dir / name).write_text(content, encoding="utf-8")
    if include_registry:
        reg_val = NUMBERED_REGISTRY if registry is None else registry
        reg_text = reg_val if isinstance(reg_val, str) else json.dumps(reg_val, ensure_ascii=False, indent=2)
        (rules_dir / "rule_registry.json").write_text(reg_text, encoding="utf-8")
    return root


def git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)
    return res.stdout.strip()


def init_git(root: Path) -> None:
    git(root, "init", "-q")
    git(root, "config", "user.name", "Tester")
    git(root, "config", "user.email", "tester@example.com")
    git(root, "config", "commit.gpgsign", "false")


# ---------------------------------------------------------------------------
# Realistic-scale fixture (T5 rework)
#
# The live rule library has ~490 numbered rules spread over 5 files; every
# dictionary entry references between 13 and 124 of those numbers. These
# builders reproduce that shape with self-contained synthetic data so the
# tests never depend on an external rule library being present.
# ---------------------------------------------------------------------------

REALISTIC_RULE_COUNT = 490

# entry id -> (triggers, roles, number of referenced rule numbers)
REALISTIC_ENTRY_SHAPE: dict[str, tuple[str, str, int]] = {
    "plan_request": ("", "planner", 124),
    "edit_code": ("edit_code", "implement,test", 34),
    "debug": ("", "explore", 43),
    "write_test": ("", "implement,test", 37),
    "dispatch": ("dispatch_subagent", "", 46),
    "review": ("", "review,code_review,plan_review", 62),
    "ask_user": ("ask_user", "planner", 44),
    "deliver": ("stop_after_edit", "implement,test", 33),
    "writing": ("stop_after_edit", "planner", 49),
    "git_commit": ("git_commit_push", "", 17),
    "delete": ("", "implement,test", 13),
    "host_safety": ("", "explore", 63),
    "compact_resume": ("compact_resume", "", 19),
    "user_correction": ("", "", 29),
}

# Entries that block the first time they fire (mirrors the live dictionary).
REALISTIC_BLOCK_FIRST: frozenset[str] = frozenset({"edit_code", "dispatch", "ask_user", "git_commit"})

# Which rule numbers each entry references (inclusive range, may overlap).
REALISTIC_REF_RANGES: dict[str, tuple[int, int]] = {
    "plan_request": (1, 124),
    "edit_code": (125, 158),
    "debug": (159, 201),
    "write_test": (202, 238),
    "dispatch": (239, 284),
    "review": (285, 346),
    "ask_user": (347, 390),
    "deliver": (391, 423),
    "writing": (424, 472),
    "git_commit": (473, 489),
    "delete": (1, 13),
    "host_safety": (159, 221),
    "compact_resume": (424, 442),
    "user_correction": (391, 419),
}

# Rule number -> which of the 5 rule files holds it (contiguous, like the real library).
REALISTIC_FILE_RANGES: tuple[tuple[str, int, int], ...] = (
    ("backbone.md", 1, 57),
    ("01_collaboration_and_plan.md", 58, 262),
    ("02_execution_and_git.md", 263, 374),
    ("03_safety_principles.md", 375, 425),
    ("writing_and_glossary.md", 426, 490),
)

# The violated rule each deny rule points at (T5: dictionary deny gains a rule field).
REALISTIC_DENY_RULE_IDS: dict[str, int] = {
    "git_stash": 170,
    "kill_by_cmdline": 200,
    "rm_literal_abs": 5,
    "co_authored_by": 480,
}


def realistic_body_length(rule_no: int) -> int:
    """Byte length of a synthetic rule body, following the real library's mix."""
    bucket = rule_no % 20
    if bucket < 7:
        return 25 + (rule_no % 30)
    if bucket < 15:
        return 60 + (rule_no % 50)
    if bucket < 18:
        return 120 + (rule_no % 60)
    if bucket < 20:
        return 200 + (rule_no % 100)
    return 320 + (rule_no % 200)


def realistic_body(rule_no: int) -> str:
    """Synthetic rule body text of roughly ``realistic_body_length`` bytes."""
    target = realistic_body_length(rule_no)
    text = f"规则{rule_no}。"
    while len(text.encode("utf-8")) < target:
        text += "按这一条做事，不许偷懒。"
    raw = text.encode("utf-8")
    if len(raw) > target:
        text = raw[:target].decode("utf-8", errors="ignore")
    return text


def realistic_ref_line(entry_id: str) -> str:
    lo, hi = REALISTIC_REF_RANGES[entry_id]
    return "第 " + "、".join(str(i) for i in range(lo, hi + 1)) + " 条"


def realistic_config(*, with_rule_field: bool = True) -> dict:
    """Fixture config whose deny rules optionally carry the violated rule number."""
    cfg = json.loads(json.dumps(FIXTURE_CONFIG))
    deny: list[dict] = []
    for raw in cfg["deny"]:
        item = dict(raw)
        if with_rule_field:
            item["rule"] = REALISTIC_DENY_RULE_IDS[item["id"]]
        deny.append(item)
    cfg["deny"] = deny
    return cfg


def make_realistic_dict_repo(root: Path, *, with_rule_field: bool = True) -> Path:
    """Temp repo holding ~490 numbered rules plus an ID-only dictionary."""
    specs: list[tuple[str, str, str, bool, bool, str]] = []
    for entry_id, (triggers, roles, _count) in REALISTIC_ENTRY_SHAPE.items():
        body = f"### {entry_id}" + chr(10) + realistic_ref_line(entry_id)
        specs.append((entry_id, triggers, roles, entry_id in REALISTIC_BLOCK_FIRST, False, body))
    dict_text = build_dict_text(config=realistic_config(with_rule_field=with_rule_field), specs=specs)
    make_dict_repo(root, dict_text=dict_text)
    rules_dir = root / "rules"
    for name, lo, hi in REALISTIC_FILE_RANGES:
        lines = [f"# {name}", "", "本文件里的规则。", ""]
        for rule_no in range(lo, hi + 1):
            lines.append(f"- 第 {rule_no} 条：{realistic_body(rule_no)}")
        (rules_dir / name).write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
    registry = {
        "version": 1,
        "next_id": REALISTIC_RULE_COUNT + 1,
        "rules": {
            str(rule_no): {
                "status": "active",
                "file": next(name for name, lo, hi in REALISTIC_FILE_RANGES if lo <= rule_no <= hi),
                "origin_text": realistic_body(rule_no),
                "split_from": None,
                "split_into": [],
            }
            for rule_no in range(1, REALISTIC_RULE_COUNT + 1)
        },
        "dropped_clauses": [],
        "single_ref_ok": [],
    }
    (rules_dir / "rule_registry.json").write_text(
        json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return root
