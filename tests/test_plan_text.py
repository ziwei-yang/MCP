"""T1: plan Part 1 word counter and program checks (``agent_broker.plan_text``).

The counting rule is fixed by the user: only Han characters, English letters and digits count
(full-width letters/digits included); punctuation and layout symbols do not; the scope is
everything before the principle-snapshot heading; the limit is 3000.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_broker import plan_text as pt
from agent_broker.cli import main as cli_main

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "tests" / "fixtures" / "plan_text" / "current_part1.md"
# Fixed copy of plan lines 1-101 (Part 1 through the plan-part1-end marker) at commit fadc995.
FIXTURE_SHA256 = "f63ffb0466a47a46960fa0655a1c8da5ea9f5ba0e8584570d63380201199908b"
PREV_DRAFT_SHA12 = ("703ae204262d", "9fb28d8672ff")

SNAP = "### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）"
END = "<!-- plan-part1-end -->"


def make_plan(front_body: str, *, snapshot: str = "- **P1** 表达 ｜ 来源 `a.md:1`。", part2: str = "") -> str:
    return (
        "# 标题\n\n状态：第 1 部分起草中。\n\n## 第 1 部分：目的、方向、逻辑步骤\n\n"
        f"{front_body}\n\n{SNAP}\n\n{snapshot}\n\n{END}\n{part2}"
    )


def kinds(text: str) -> set[str]:
    return {h.kind for h in pt.check_part1(text)}


# ---------------------------------------------------------------- counting


def test_count_only_han_letters_digits() -> None:
    # Punctuation, spaces, table pipes, bold markers, emoji: not counted.
    assert pt.count_chars("，。！？、；：「」『』（）《》—…·") == 0
    assert pt.count_chars(" \t\n|---|***__~~``#>-+=*/\\") == 0
    assert pt.count_chars("😀🎉✅★→←①") == 0
    assert pt.count_chars("**加粗**") == 2
    assert pt.count_chars("| 做法 | 结论 |") == 4
    # Han + ASCII letters + digits.
    assert pt.count_chars("中文abcXYZ123") == 11
    assert pt.count_chars("GLM 第 5 轮") == 6
    # Full-width letters and digits count.
    assert pt.count_chars("ＡＢｃ１２３") == 6
    # 〇 and extension-block ideographs count (Ext A U+3400, Ext B U+20000, Ext G U+30000).
    assert pt.count_chars("〇") == 1
    assert pt.count_chars("\u3400\U00020000\U00030000") == 3
    # Other scripts are not "汉字 / 英文字母": kana, Greek, accented Latin, Cyrillic.
    assert pt.count_chars("かなカナαβéЖ") == 0
    assert pt.count_chars("") == 0


def test_count_scope_is_everything_before_snapshot() -> None:
    text = make_plan("正文四字", snapshot="快照里的字一律不算" * 50, part2="第二部分也不算" * 50)
    parts = pt.split_plan(text)
    assert parts.problems == ()
    # title 标题(2) + status 状态第1部分起草中(9) + heading 第1部分目的方向逻辑步骤(12) + body(4)
    assert pt.count_chars(parts.front) == 2 + 9 + 12 + 4
    report = pt.evaluate_part1(text)
    assert report.count == 27
    assert "快照" not in parts.front
    assert parts.snapshot.startswith(SNAP)
    assert "第二部分也不算" in parts.part2


def test_limit_3000_boundary() -> None:
    base = pt.count_chars(pt.split_plan(make_plan("")).front)
    at_limit = make_plan("字" * (pt.PART1_CHAR_LIMIT - base))
    over = make_plan("字" * (pt.PART1_CHAR_LIMIT - base + 1))
    r_ok = pt.evaluate_part1(at_limit)
    r_bad = pt.evaluate_part1(over)
    assert pt.PART1_CHAR_LIMIT == 3000
    assert (r_ok.count, r_ok.over_limit, r_ok.ok) == (3000, False, True)
    assert (r_bad.count, r_bad.over_limit, r_bad.ok) == (3001, True, False)


def test_current_part1_passes() -> None:
    raw = FIXTURE.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == FIXTURE_SHA256
    text = raw.decode("utf-8")
    report = pt.evaluate_part1(text)
    assert report.count == 3000
    assert report.hits == []
    assert report.problems == ()
    assert report.ok is True
    assert pt.split_plan(text).status_line == "状态：第 1 部分已定案，审核中。"


def _previous_draft_like() -> str:
    tech = (
        "送审时 runner.py:1180 调 ensure_plan_review_before_run(conn, task)，"
        "在 `src/agent_broker/plan_review.py` 里按 plan_gate.enabled 判断；"
        "运行 agent-broker create-task --role review 发起；"
        "SELECT id FROM plan_reviews WHERE converged = 1；"
        "标记用 ^<!-- plan-body-end --> 整行匹配，lanesJson 存两路结果。"
    )
    body = "\n\n".join(f"{i}. 这一步讲的是实现：{tech}" for i in range(1, 60))
    return make_plan(body + "\n\n```python\nprint(1)\n```")


def test_previous_draft_rejected() -> None:
    report = pt.evaluate_part1(_previous_draft_like())
    assert report.over_limit is True
    assert report.count > pt.PART1_CHAR_LIMIT
    assert len(report.hits) > 100
    assert {"file_line", "command", "inline_code", "code_block"} <= {
        h.kind for h in report.hits
    }
    assert report.ok is False
    reasons = report.to_dict()["reasons"]
    assert "over_limit" in reasons and "technical_terms" in reasons


def _archived_previous_drafts() -> list[Path]:
    root = REPO / "src" / "agent_broker" / "exam_data"
    if not root.is_dir():
        return []
    found = []
    for p in sorted(root.rglob("*")):
        if p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest()[:12] in PREV_DRAFT_SHA12:
            found.append(p)
    return found


def test_previous_draft_archive_rejected() -> None:
    """Real round-6/7 drafts are archived by T0 into T17's exam directory; skip until they exist."""
    drafts = _archived_previous_drafts()
    if not drafts:
        pytest.skip("T0 archive of the previous draft (703ae204262d / 9fb28d8672ff) not present yet")
    for p in drafts:
        report = pt.evaluate_part1(p.read_text(encoding="utf-8"))
        assert report.over_limit and report.hits, p


# ---------------------------------------------------------------- technical-term checks

ALLOWED_WORDS = [
    "Opus",
    "Neon",
    "GLM",
    "MiniMax",
    "DeepSeek",
    "Codex",
    "Fable",
    "Claude",
    "Gemini",
    "Kimi",
    "GPT-5",
    "Claude Opus 4.5",
    "P0/P1",
    "P0、P1",
    "BTC/USDT",
    "BTC/USDT/ETH",
    "TCP/IP",
    "I/O",
    "A/B",
    "24/7",
    "1/2",
    "v2.0",
    "3.14",
    "Node.js",
    "Vue.js",
    "agent-broker",
    "git",
    "macOS",
    "iOS",
    "iPhone",
    "single-writer",
    "dry-run",
    "SHA-256",
    "Telegram",
    "bug",
    "coding",
    "e.g.",
    "2026-12-23",
    "20:09",
    "50%",
    "A 股",
    "C++",
    "kHz",
    "bug(s)",
    "改之前 -> 改之后",
    "make sure",
    "python 3.12",
    "10:30-11:00",
    "UTF-8",
    "HTTP/2",
    "and/or",
]


@pytest.mark.parametrize("word", ALLOWED_WORDS)
def test_allowed_words_not_flagged(word: str) -> None:
    for sentence in (f"这里提到 {word} 这个词。", f"用{word}做事", f"{word}", f"- {word}：说明"):
        assert pt.check_part1(make_plan(sentence)) == [], (word, sentence)


VIOLATIONS = [
    ("file_line", "见 runner.py:718 这一行", "runner.py:718"),
    ("file_line", "见db.py:227-249", "db.py:227-249"),
    ("file_line", "见 plan_review.py:32,261", "plan_review.py:32,261"),
    ("file_line", "见 cli.py#L947", "cli.py#L947"),
    ("file_line", "见独立行号范围 :12-20 这一处", ":12-20"),
    ("command", "运行 git commit 提交", "git commit"),
    ("command", "用 agent-broker run 跑一轮", "agent-broker run"),
    ("command", "$ make build", "$ make build"),
    ("regex", r"用 ^#{2,6}\s 匹配标题", r"\s"),
    ("regex", r"数字用 \d+ 表示", r"\d"),
    ("regex", "字母用 [a-z] 表示", "[a-z]"),
    ("regex", "排除用 [^abc] 表示", "[^abc]"),
    ("inline_code", "SELECT id FROM plan_reviews 取最新", "SELECT id FROM"),
    ("inline_code", "用 BEGIN IMMEDIATE 事务", "BEGIN IMMEDIATE"),
    ("inline_code", "执行 insert into t 一行", "insert into"),
    ("inline_code", "在终端里跑 `$ make build` 看结果", "`$ make build`"),
    ("inline_code", "把配置写成 `notify_enabled = true` 即可", "`notify_enabled = true`"),
    ("inline_code", "判断条件 `a == b` 成立时触发", "`a == b`"),
]


ALLOWED_NAMES_AND_INLINE = [
    "FLUSH_GAP",
    "flush_index",
    "MktEvent",
    "review_scheme",
    "__init__",
    "splitPlan",
    "`dedup`",
    "`ring buffer`",
    "`failing test`",
    "`FLUSH_GAP`",
    "`[FLUSH_GAP]`",
    "`flush_index`",
    "`MktEvent`",
    "`值班通知`",
    "`agent-broker`",
    "`make`",
    "`docker`",
    "make sure",
    "go live",
    # T32a: 单独文件名、不带行号路径、单大写词、独立参数、比较符号/等号、普通 word(x) 不再硬退回。
    "plan.md",
    "plan_text.py",
    "Makefile",
    ".gitignore",
    "`config.yaml`",
    "doc/05_design_principles.md",
    "wip/xxx/",
    "/Users/hft/Proj/mcp",
    "`src/agent_broker/plan_text.py`",
    "SELECT",
    "UPDATE",
    "INSERT",
    "REPLACE",
    "TRUNCATE",
    "DELETE",
    "WHERE",
    "JOIN",
    "`SELECT`",
    "`UPDATE`",
    "-B",
    "--worker",
    "--worker=codex",
    "`-B`",
    "`--worker`",
    "`--worker=codex`",
    "a <= b",
    "count >= 3000",
    "a == b",
    "x != y",
    "a::b",
    "key=val",
    "`<=`",
    "`>=`",
    "`count >= 3000`",
    "plan(v2)",
    "notify(text)",
    "foo()",
    "`foo()`",
    "`os.path.join(a, b)`",
]


@pytest.mark.parametrize("token", ALLOWED_NAMES_AND_INLINE)
def test_names_and_plain_inline_code_allowed(token: str) -> None:
    report = pt.evaluate_part1(make_plan(f"告警和字段 {token} 只是名字，不算技术细节。"))
    assert report.ok is True, (token, report.hits)
    assert report.hits == []
    assert pt.HIT_KINDS == ("code_block", "file_line", "command", "regex", "inline_code")
    assert set(pt.KIND_LABELS_ZH) == set(pt.HIT_KINDS)
    assert not hasattr(pt, "strip_code_tokens")


@pytest.mark.parametrize(
    "sentence",
    [
        "见 `foo.py:12` 的位置",
        "运行 `git status` 查看改动",
        "在终端跑 `$ make build` 构建",
        "把参数设成 `fanout=2`",
        "把开关写成 `notify_enabled = true`",
        "判断条件 `a == b` 成立时触发",
        "判断条件 `a != b` 成立时触发",
        "条件 `a && b` 或 `a || b`",
        "引用 `std::move` 写法",
        "执行 `SELECT id FROM t` 取数",
        r"匹配 `\d+` 数字",
        "跑 `make test` 看结果",
        "跑 `cmake .` 生成构建目录",
        "跑 `ninja all` 编译",
        "跑 `go test` 验证",
        "跑 `cargo build` 构建",
        "执行 `sudo systemctl restart x` 重启服务",
    ],
)
def test_inline_code_with_real_detail_still_rejected(sentence: str) -> None:
    report = pt.evaluate_part1(make_plan(sentence))
    assert report.ok is False, sentence
    assert report.reasons() == ["technical_terms"]
    assert report.hits, sentence


@pytest.mark.parametrize(("kind", "sentence", "token"), VIOLATIONS)
def test_each_violation_kind_flagged(kind: str, sentence: str, token: str) -> None:
    text = make_plan(f"前面一段。\n\n{sentence}\n\n后面一段。")
    hits = pt.check_part1(text)
    line_no = text.split("\n").index(sentence) + 1
    matching = [h for h in hits if h.kind == kind]
    assert matching, (kind, sentence, hits)
    assert any(token in h.token for h in matching), (token, matching)
    assert all(h.line_no == line_no for h in matching)
    assert pt.evaluate_part1(text).ok is False


def test_all_named_kinds_covered() -> None:
    assert {k for k, _, _ in VIOLATIONS} | {"code_block"} == set(pt.HIT_KINDS)
    assert set(pt.HIT_KINDS) == set(pt.KIND_LABELS_ZH)


def test_code_block_flagged_once_and_contents_not_scanned() -> None:
    text = make_plan("说明如下：\n\n```python\nfoo_bar = splitPlan(x)\nprint(1)\n```\n\n结束。")
    hits = pt.check_part1(text)
    assert [h.kind for h in hits] == ["code_block"]
    assert hits[0].line_no == text.split("\n").index("```python") + 1
    assert hits[0].raw_text == "```python\nfoo_bar = splitPlan(x)\nprint(1)\n```"
    tilde = make_plan("~~~\nanything\n~~~")
    assert [h.kind for h in pt.check_part1(tilde)] == ["code_block"]


def test_unclosed_code_block_still_flagged() -> None:
    text = make_plan("```\n没有结束的代码块")
    assert "code_block" in kinds(text)


def test_table_cells_checked_with_line_numbers() -> None:
    table = "| 做法 | 结论 |\n|---|---|\n| 写清目的 | 采用 |\n| 改 a.py:12 的逻辑 | 不采用 |\n|  | 空格子 |"
    text = make_plan(table)
    hits = pt.check_part1(text)
    assert [(h.kind, h.token) for h in hits] == [("file_line", "a.py:12")]
    assert hits[0].line_no == text.split("\n").index("| 改 a.py:12 的逻辑 | 不采用 |") + 1


def test_chinese_only_technical_detail_not_detectable() -> None:
    # Expected limitation: technical detail rewritten in plain Chinese is left to the opposing reviewer.
    text = make_plan("在审核记录里加一栏存指纹，送审时比对这一栏和文件现在的指纹。")
    assert pt.check_part1(text) == []


def test_mixed_chinese_english_and_fullwidth() -> None:
    text = make_plan("用Opus和GLM两路审核，ＡＢ测试也行，第１步先做。")
    assert pt.check_part1(text) == []
    # Full-width spelled file:line is still caught after width folding.
    assert "file_line" in kinds(make_plan("见 ｃｏｎｆｉｇ．ｙａｍｌ:12 的值"))
    assert "file_line" in kinds(make_plan("见 ｃｏｎｆｉｇ．ｙａｍｌ：１２ 的值"))


@pytest.mark.parametrize(
    "sentence",
    [
        "UPDATE users SET name='x' WHERE id=1",
        "update t set a=1 where b=2",
        "INSERT OR REPLACE INTO t VALUES(1)",
        "执行 `INSERT OR REPLACE INTO t VALUES(1)` 写库",
        "INSERT OR IGNORE INTO t VALUES(1)",
        "insert or ignore into t values(1)",
        "REPLACE INTO t VALUES(1)",
        "replace into t values(1)",
        "TRUNCATE TABLE users",
        "truncate table users",
        "ORDER BY created_at 排序",
        "按 group by user_id 汇总",
    ],
)
def test_multiword_sql_write_statements_flagged_as_inline_code(sentence: str) -> None:
    hits = pt.check_part1(make_plan(sentence))
    assert hits and all(h.kind == "inline_code" for h in hits), (sentence, hits)


@pytest.mark.parametrize(
    "sentence",
    [
        "耗时：3-5 分钟。",
        "字数上限：3,000。",
        "季度 [Q1-Q4] 都要跑。",
        "配好 ssh key 就行。",
        "时间：10-20分钟",
        "步骤如下：12-20 天内完成",
        "规则：1,2,3",
        "计划范围：1-5 天内完成",
        "在 claude code 里运行",
        "在 claude desktop 里确认",
        "用 gemini pro 审一下",
        "在 agy app 里操作",
        "在 docker desktop 运行",
        "每个 node a 都独立",
        "we select a model from the pool",
        "按 order by 时间排",
        "按 group by 账户算",
    ],
)
def test_normal_chinese_and_product_phrases_not_false_positive(sentence: str) -> None:
    assert pt.check_part1(make_plan(sentence)) == [], sentence


@pytest.mark.parametrize(
    ("expected_kind", "sentence"),
    [
        ("file_line", "见 :12-20 这一处"),
        ("file_line", ":12-20 这一处"),
        ("file_line", "见 `foo.py:12` 这一行"),
        ("regex", "字母范围用 [A-Z0-9_-] 匹配"),
        ("command", "运行 ssh -i ~/.ssh/id_rsa nuc 登录"),
        ("command", "运行 ssh user@host 登录"),
        ("command", "运行 docker run -it ubuntu 测试"),
        ("command", "运行 claude -p 'hello' 检查"),
        ("command", "运行 node app.js 启动"),
    ],
)
def test_real_file_line_regex_and_commands_still_flagged(expected_kind: str, sentence: str) -> None:
    hits = pt.check_part1(make_plan(sentence))
    assert any(h.kind == expected_kind for h in hits), (expected_kind, sentence, hits)


def test_hit_paragraph_hash_locates_paragraph() -> None:
    text = make_plan("第一段没有问题。\n\n第二段改 a.py:10 的逻辑，\n还有第二行。\n\n- 列表项提到 b.py:20\n- 另一项")
    hits = {h.token: h for h in pt.check_part1(text)}
    para = "第二段改 a.py:10 的逻辑，\n还有第二行。"
    item = "- 列表项提到 b.py:20"
    assert hits["a.py:10"].paragraph_hash == hashlib.sha256(para.encode("utf-8")).hexdigest()
    assert hits["b.py:20"].paragraph_hash == hashlib.sha256(item.encode("utf-8")).hexdigest()
    # Same word in an unchanged paragraph keeps its hash after unrelated edits elsewhere.
    edited = text.replace("第一段没有问题。", "第一段改过了。")
    assert {h.paragraph_hash for h in pt.check_part1(edited)} == {h.paragraph_hash for h in hits.values()}


def test_only_front_is_checked_not_snapshot_or_part2() -> None:
    text = make_plan("干净的正文。", part2="\n## 第 2 部分\n\n`runner.py:718` 调 foo_bar()\n")
    assert pt.check_part1(text) == []


# ---------------------------------------------------------------- structure


def test_snapshot_filenames_not_flagged() -> None:
    snapshot = (
        "每条：类别 ｜ 来源。规则在 `/Users/hft/Proj/01_shared_headers/rules/`；\n\n"
        "- **P1** 表达 ｜ `01_collaboration_and_plan.md:77`「不放 `file:line`」；"
        "`02_execution_and_git.md:42,51`；`agent-broker` 定。"
    )
    report = pt.evaluate_part1(make_plan("干净的正文。", snapshot=snapshot))
    assert report.hits == [] and report.problems == () and report.ok


def test_snapshot_missing_duplicate_or_followed_by_section_rejected() -> None:
    missing = "# 标题\n\n## 第 1 部分\n\n正文。\n\n" + END + "\n"
    dup = make_plan("正文。", snapshot="说明。\n\n### 原则快照（第二个）\n\n- x")
    section_after = make_plan("正文。", snapshot="- **P1** 口径。\n\n## 挪到快照后面的正文\n\n藏起来的字")
    same_level_after = make_plan("正文。", snapshot="- **P1** 口径。\n\n### 另一节\n\n藏起来的字")
    deeper_ok = make_plan("正文。", snapshot="#### 快照里的小标题\n\n- **P1** 口径。")
    fenced_heading = make_plan("正文。\n\n```\n### 原则快照\n```")

    assert "snapshot_heading_missing" in pt.split_plan(missing).problems
    assert "snapshot_heading_duplicate" in pt.split_plan(dup).problems
    assert "section_after_snapshot" in pt.split_plan(section_after).problems
    assert "section_after_snapshot" in pt.split_plan(same_level_after).problems
    assert pt.split_plan(deeper_ok).problems == ()
    # A snapshot-looking heading inside a code block does not count as a second heading.
    assert "snapshot_heading_duplicate" not in pt.split_plan(fenced_heading).problems
    for text in (missing, dup, section_after, same_level_after):
        report = pt.evaluate_part1(text)
        assert report.ok is False
        msg = " ".join(report.to_dict()["problem_messages"])
        assert "原则快照" in msg or "标题" in msg
    assert "本计划原则快照" in pt.PROBLEM_MESSAGES_ZH["snapshot_heading_missing"]


def test_section_after_snapshot_text_not_hidden_from_count() -> None:
    # Moving body text after the snapshot does not make the plan pass.
    text = make_plan("短正文。", snapshot="- 口径。\n\n## 藏起来\n\n" + "字" * 5000)
    assert pt.evaluate_part1(text).ok is False


def test_part1_end_marker_missing_or_duplicate_rejected() -> None:
    no_marker = make_plan("正文。").replace(END + "\n", "")
    two_markers = make_plan("正文。", part2="\n" + END + "\n")
    before_snapshot = "# 标题\n\n正文。\n\n" + END + "\n\n" + SNAP + "\n\n- 口径。\n"
    indented = make_plan("正文。").replace(END, "  " + END)
    assert "part1_end_marker_missing" in pt.split_plan(no_marker).problems
    assert "part1_end_marker_duplicate" in pt.split_plan(two_markers).problems
    assert "part1_end_marker_before_snapshot" in pt.split_plan(before_snapshot).problems
    assert "part1_end_marker_missing" in pt.split_plan(indented).problems
    for text in (no_marker, two_markers, before_snapshot):
        assert pt.evaluate_part1(text).ok is False


def test_empty_and_symbol_only_files() -> None:
    for text in ("", "\n\n", "，。！？——|---|***\n> - + =\n"):
        parts = pt.split_plan(text)
        assert pt.count_chars(parts.front) == 0
        assert "snapshot_heading_missing" in parts.problems
        assert "part1_end_marker_missing" in parts.problems
        report = pt.evaluate_part1(text)
        assert report.count == 0 and report.ok is False


def test_split_parts_with_body_end_marker() -> None:
    text = make_plan("正文。", part2="\n## 第 2 部分\n\n技术细节。\n" + pt.PLAN_BODY_END_MARKER + "\n尾注不算。\n")
    parts = pt.split_plan(text)
    assert "技术细节" in parts.part2 and "尾注不算" not in parts.part2
    assert END not in parts.snapshot and END not in parts.part2


def test_body_end_marker_matches_plan_review() -> None:
    from agent_broker.plan_review import PLAN_BODY_END_MARKER

    assert pt.PLAN_BODY_END_MARKER == PLAN_BODY_END_MARKER


# ---------------------------------------------------------------- fingerprints


def test_status_line_only_fixed_forms_excluded_from_fingerprint() -> None:
    base = make_plan("正文。", part2="\n## 第 2 部分\n\n细节。\n").encode("utf-8")
    p1 = pt.part1_sha256(base)
    body = pt.body_norm_sha256(base)

    def with_status(line: str) -> bytes:
        return base.replace("状态：第 1 部分起草中。".encode("utf-8"), line.encode("utf-8"))

    fixed_forms = [
        "状态：第 1 部分已定案，审核中。",
        "状态：第 2 部分第 3 轮审核中，T1 进行中。",
        "状态：执行中，T12已完成，2026-12-23，20:09。",
        "状态：已完成。",
        "状态：已停，2026-12-24。",
        "状态：第1部分已通过，第2部分撰写中。",
    ]
    for line in fixed_forms:
        changed = with_status(line)
        assert pt.split_plan(changed.decode("utf-8")).status_line == line
        assert pt.part1_sha256(changed) == p1, line
        assert pt.body_norm_sha256(changed) == body, line

    smuggled = [
        "状态：第 1 部分已定案，审核中。另外第 5 步改成两路。",
        "状态：审核中，改用 runner.py 判断。",
        "状态：第 1 部分已定案，审核中",  # missing the closing 。
        "状态：随便写点什么。",
    ]
    for line in smuggled:
        changed = with_status(line)
        assert pt.split_plan(changed.decode("utf-8")).status_line is None
        assert pt.part1_sha256(changed) != p1, line
        assert pt.body_norm_sha256(changed) != body, line


def test_fingerprint_scope() -> None:
    base = make_plan("正文。", part2="\n## 第 2 部分\n\n细节。\n" + pt.PLAN_BODY_END_MARKER + "\n尾注。\n")
    raw = base.encode("utf-8")
    p1, body = pt.part1_sha256(raw), pt.body_norm_sha256(raw)
    # Punctuation / layout changes in Part 1 count as changes.
    punct = base.replace("正文。", "正文！").encode("utf-8")
    assert pt.part1_sha256(punct) != p1 and pt.body_norm_sha256(punct) != body
    # Part 2 edits leave the Part 1 fingerprint alone but change the whole-body one.
    p2_edit = base.replace("细节。", "细节改了。").encode("utf-8")
    assert pt.part1_sha256(p2_edit) == p1 and pt.body_norm_sha256(p2_edit) != body
    # Text after the body-end marker is outside both fingerprints.
    tail_edit = base.replace("尾注。", "尾注改了。").encode("utf-8")
    assert pt.part1_sha256(tail_edit) == p1 and pt.body_norm_sha256(tail_edit) == body
    # Snapshot edits change the Part 1 fingerprint.
    snap_edit = base.replace("来源", "出处").encode("utf-8")
    assert pt.part1_sha256(snap_edit) != p1
    # Hash is over raw bytes: CRLF differs from LF.
    assert pt.part1_sha256(base.replace("\n", "\r\n").encode("utf-8")) != p1
    assert len(p1) == 64 and len(body) == 64


def test_fingerprint_rejects_non_utf8() -> None:
    with pytest.raises(UnicodeDecodeError):
        pt.part1_sha256(b"\xff\xfe\x00bad")


# ---------------------------------------------------------------- CLI


def _run_cli(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict, str]:
    code = cli_main(list(args))
    out = capsys.readouterr().out.strip().split("\n")
    return code, json.loads(out[0]), out[-1]


def test_cli_plan_count_current_plan_fixture(capsys: pytest.CaptureFixture[str]) -> None:
    code, payload, line = _run_cli(capsys, "plan-count", str(FIXTURE))
    assert code == 0
    assert payload["count"] == 3000 and payload["limit"] == 3000 and payload["over_limit"] is False
    assert "3000" in line


def test_cli_plan_check_pass_and_reject(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, payload, line = _run_cli(capsys, "plan-check", str(FIXTURE))
    assert code == 0 and payload["ok"] is True and payload["hits"] == []
    assert line.startswith("通过") and "没有带行号的文件位置、代码、命令或正则" in line

    bad = tmp_path / "bad.md"
    bad.write_text(make_plan("改 runner.py:718 的逻辑。"), encoding="utf-8")
    code, payload, line = _run_cli(capsys, "plan-check", str(bad))
    assert code == 1 and payload["ok"] is False
    assert payload["hits"][0]["kind"] == "file_line" and payload["hits"][0]["line_no"] == 7
    assert line.startswith("退回") and "带行号的文件位置、代码、命令或正则" in line

    long = tmp_path / "long.md"
    long.write_text(make_plan("字" * 3100), encoding="utf-8")
    code, payload, line = _run_cli(capsys, "plan-count", str(long))
    assert code == 1 and payload["over_limit"] is True and "3000" in line
    code, payload, _ = _run_cli(capsys, "plan-check", str(long))
    assert code == 1 and payload["reasons"] == ["over_limit"]

    nosnap = tmp_path / "nosnap.md"
    nosnap.write_text("# 标题\n\n正文。\n", encoding="utf-8")
    code, payload, line = _run_cli(capsys, "plan-count", str(nosnap))
    assert code == 1 and "snapshot_heading_missing" in payload["problems"]


def test_cli_unreadable_file_exit_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    binary = tmp_path / "bin.md"
    binary.write_bytes(b"\xff\xfe\xfa")
    for cmd in ("plan-count", "plan-check"):
        for target in (tmp_path / "missing.md", tmp_path, binary):
            code, payload, line = _run_cli(capsys, cmd, str(target))
            assert code == 2, (cmd, target)
            assert payload["error"] and "读不了" in line


def test_cli_works_inside_worker_and_reads_workspace_source(tmp_path: Path) -> None:
    """Reviewers run inside workers (AGENT_BROKER_WORKER=1); the read-only counter must still work."""
    env = dict(os.environ, AGENT_BROKER_WORKER="1", PYTHONPATH=str(REPO / "src"))
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "agent_broker.cli", "plan-count", str(FIXTURE)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.splitlines()[0])["count"] == 3000
    # Scheduling commands stay forbidden inside a worker.
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "agent_broker.cli", "status"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert proc.returncode == 2 and "Nested agent-broker CLI invocation" in proc.stderr


def test_has_unique_part1_end() -> None:
    """只有唯一一行、并且在快照标题后面的结束标记才算；别的结构问题不影响这个判断。"""
    head = "# 计划\n\n## 目的\n\n正文。\n\n"
    snap = f"{SNAP}\n\n- **P1** 口径。\n\n"
    tail = "\n## 第 2 部分\n\n细节。\n"
    assert pt.has_unique_part1_end(head + snap + END + "\n" + tail)
    assert not pt.has_unique_part1_end(head + snap + tail)
    assert not pt.has_unique_part1_end(head + snap + END + "\n" + END + "\n" + tail)
    assert not pt.has_unique_part1_end(head + END + "\n" + snap + tail)
    # 写在代码块里的标记不算。
    assert not pt.has_unique_part1_end(head + snap + "```\n" + END + "\n```\n" + tail)
    # 没有快照标题是另一种结构问题，标记本身仍然唯一合法。
    assert pt.has_unique_part1_end(head + END + "\n" + tail)


def test_decision_binding_holds_rejects_empty_hash_for_text_binding() -> None:
    """绑规则正文的结论没记下指纹：没法确认正文改没改，不算数；认规则的意思的、没有规则编号的不看指纹。"""

    def holds(**kw: object) -> bool:
        args: dict = {
            "binding": pt.BINDING_TEXT, "rule_id": 57, "bound_hash": "h", "needs_reconfirm": 0,
            "rule_hashes": {"57": "h"}, **kw,
        }
        return pt.decision_binding_holds(**args)

    assert holds() is True
    for empty in (None, ""):
        assert holds(bound_hash=empty) is False
        assert holds(bound_hash=empty, binding=None) is False  # 没写绑定方式的按绑正文算
        assert holds(bound_hash=empty, rule_hashes={}) is False
        assert holds(bound_hash=empty, rule_id=None) is True
        assert holds(bound_hash=empty, binding=pt.BINDING_MEANING) is True
        assert holds(bound_hash=empty, binding=pt.BINDING_MEANING, rule_hashes={}) is False
