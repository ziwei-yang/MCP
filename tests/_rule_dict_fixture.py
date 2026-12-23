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
