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


# ---------------------------------------------------------------- T35a: step detail header & logical steps


def test_parse_step_detail_header_absent_returns_none() -> None:
    assert pt.parse_step_detail_header("") is None
    assert pt.parse_step_detail_header(FIXTURE.read_text(encoding="utf-8")) is None
    assert pt.parse_step_detail_header(make_plan("普通整份计划。")) is None

    # 代码块内（``` 和 ~~~）的两行头一律忽略，按整份计划处理。
    in_backtick_fence = (
        "# 整份计划\n\n"
        "```text\n"
        "主计划：wip/demo/plan.md\n"
        "逻辑步骤：1\n"
        "```\n"
    )
    in_tilde_fence = (
        "# 整份计划\n\n"
        "~~~\n"
        "主计划：wip/demo/plan.md\n"
        "逻辑步骤：1\n"
        "~~~\n"
    )
    # 正文结束标记之后的两行头也忽略。
    after_body_end = (
        "# 整份计划\n\n正文。\n\n"
        f"{pt.PLAN_BODY_END_MARKER}\n"
        "主计划：wip/demo/plan.md\n"
        "逻辑步骤：1\n"
    )
    # 引用块、列表项、4 空格缩进代码块不是独占一行的两行头。
    non_standalone = (
        "# 整份计划\n\n"
        "> 主计划：wip/demo/plan.md\n"
        "> 逻辑步骤：1\n\n"
        "- 主计划：wip/demo/plan.md\n"
        "- 逻辑步骤：1\n\n"
        "    主计划：wip/demo/plan.md\n"
        "    逻辑步骤：1\n"
    )
    for sample in (in_backtick_fence, in_tilde_fence, after_body_end, non_standalone):
        assert pt.parse_step_detail_header(sample) is None, sample


def test_parse_step_detail_header_valid() -> None:
    text = (
        "# 第 14 步细节\n\n"
        "主计划：wip/principle_enforcement/plan.md\n"
        "逻辑步骤：14\n\n"
        "做什么：...\n"
        "```text\n"
        "主计划：wip/other/plan.md\n"
        "逻辑步骤：99\n"
        "```\n"
        f"{pt.PLAN_BODY_END_MARKER}\n"
        "主计划：wip/ignored/plan.md\n"
        "逻辑步骤：88\n"
    )
    hdr = pt.parse_step_detail_header(text)
    assert hdr == pt.StepDetailHeader(
        main_plan_rel_path="wip/principle_enforcement/plan.md",
        step_id="14",
    )

    # 半角冒号、逆序、BOM、CRLF、最多 3 个前导空格、前后空白、根路径与字母编号均支持。
    variant = "\ufeff   逻辑步骤:  S1 \r\n主计划:  plan.md  \r\n\r\n正文。\r\n"
    assert pt.parse_step_detail_header(variant) == pt.StepDetailHeader(
        main_plan_rel_path="plan.md",
        step_id="S1",
    )


@pytest.mark.parametrize(
    "bad_text",
    [
        "主计划：wip/a/plan.md\n",
        "逻辑步骤：1\n",
        "主计划：wip/a/plan.md\n主计划：wip/b/plan.md\n逻辑步骤：1\n",
        "主计划：wip/a/plan.md\n逻辑步骤：1\n逻辑步骤：2\n",
        "主计划：\n逻辑步骤：1\n",
        "主计划：   \n逻辑步骤：1\n",
        "主计划：wip/a/plan.md\n逻辑步骤：\n",
        "主计划：wip/a/plan.md\n逻辑步骤：   \n",
        "主计划：/Users/hft/Proj/mcp/wip/a/plan.md\n逻辑步骤：1\n",
        "主计划：~/wip/a/plan.md\n逻辑步骤：1\n",
        "主计划：../plan.md\n逻辑步骤：1\n",
        "主计划：wip/../plan.md\n逻辑步骤：1\n",
        "主计划：./wip/a/plan.md\n逻辑步骤：1\n",
        "主计划：.\n逻辑步骤：1\n",
        "主计划：wip/a/\n逻辑步骤：1\n",
        "主计划：wip//a/plan.md\n逻辑步骤：1\n",
        "主计划：wip\\a\\plan.md\n逻辑步骤：1\n",
        "主计划：C:wip/a/plan.md\n逻辑步骤：1\n",
    ],
)
def test_parse_step_detail_header_invalid_raises(bad_text: str) -> None:
    with pytest.raises(pt.StepDetailHeaderError) as exc_info:
        pt.parse_step_detail_header(bad_text)
    assert isinstance(exc_info.value, ValueError)
    msg = str(exc_info.value)
    assert "主计划：" in msg and "逻辑步骤：" in msg


def test_extract_logical_steps_real_fixture_ignores_part1_overview_heading() -> None:
    """真实样例同时有「第 1 部分：目的、方向、逻辑步骤」总标题和「### 逻辑步骤」小节标题。"""
    text = FIXTURE.read_text(encoding="utf-8")
    assert "## 第 1 部分：目的、方向、逻辑步骤" in text
    assert "### 逻辑步骤" in text

    steps = pt.extract_logical_steps(text)
    assert list(steps.keys()) == [str(i) for i in range(1, 15)]
    # 不能把前面「原因验证与逻辑推演」里的 1. 审什么... 误当成逻辑步骤，也不能夹带导语。
    assert steps["1"].startswith("1. **拆规则。**")
    assert "改之前：" not in steps["1"]
    assert steps["14"].startswith("14. **对照计划三问自查**")
    assert "原则快照" not in steps["14"]


def test_extract_logical_steps_formats_and_boundaries() -> None:
    # 1) 带序号的逻辑步骤标题 + 缩进子项 + 末尾分隔线与非缩进尾注不并入最后一步。
    numbered = make_plan(
        "### 目的\n\n目标。\n\n"
        "### 四、逻辑步骤（先逻辑，不写代码细节）\n\n"
        "1. **步骤一**：做第一件事。\n"
        "   - 输入：A\n"
        "   - 输出：B\n\n"
        "   补充说明。\n\n"
        "2. **步骤二**：做第二件事。\n\n"
        "先后关系：1 -> 2。\n\n"
        "---\n"
    )
    s_num = pt.extract_logical_steps(numbered)
    assert list(s_num.keys()) == ["1", "2"]
    assert "补充说明。" in s_num["1"]
    assert s_num["2"] == "2. **步骤二**：做第二件事。"

    # 2) Markdown 表格格式（类似 wip/rule_dictionary/plan.md）。
    table_plan = make_plan(
        "### 逻辑步骤\n\n"
        "| 步骤 | 做什么 | 输入 → 输出 |\n"
        "|---|---|---|\n"
        "| S0 | 核实前提 | 清单 → 事实表 |\n"
        "| **S1** | 写草稿 | 原文 → 草稿 |\n\n"
        "先后关系：S0 → S1。\n"
    )
    s_tbl = pt.extract_logical_steps(table_plan)
    assert list(s_tbl.keys()) == ["S0", "S1"]
    assert "核实前提" in s_tbl["S0"]
    assert "写草稿" in s_tbl["S1"]
    assert "先后关系" not in s_tbl["S1"]

    # 3) 子标题格式（#### 步骤 A / #### 步骤 B）。
    subheading_plan = make_plan(
        "### 逻辑步骤\n\n"
        "#### 步骤 A：准备数据\n"
        "- 输入：原始文件\n"
        "- 输出：清洗结果\n\n"
        "#### 步骤 B：校验输出\n"
        "- 输入：清洗结果\n"
        "- 输出：校验报告\n"
    )
    s_sub = pt.extract_logical_steps(subheading_plan)
    assert list(s_sub.keys()) == ["A", "B"]
    assert "原始文件" in s_sub["A"] and "校验输出" not in s_sub["A"]
    assert "校验报告" in s_sub["B"]

    # 4) 独立加粗步骤头格式（类似 wip/principle_gates/plan.md）。
    bold_plan = make_plan(
        "### 逻辑步骤\n\n"
        "**步骤 1：登记结果。**\n\n"
        "- 要点一\n\n"
        "**步骤 2：合入检查。**\n\n"
        "- 要点二\n"
    )
    s_bold = pt.extract_logical_steps(bold_plan)
    assert list(s_bold.keys()) == ["1", "2"]
    assert "要点一" in s_bold["1"] and "要点二" not in s_bold["1"]
    assert "要点二" in s_bold["2"]

    # 5) 边界：代码块内或第 2 部分的逻辑步骤标题不算；缺失或重复逻辑步骤节返回空；重复步骤号不算唯一。
    only_in_part2 = make_plan(
        "### 目的\n\n没有逻辑步骤节。\n\n```\n### 逻辑步骤\n1. 假的\n```",
        part2="\n## 第 2 部分\n\n### 逻辑步骤\n\n1. 第 2 部分的\n",
    )
    assert pt.extract_logical_steps(only_in_part2) == {}

    dup_section = make_plan("### 逻辑步骤\n\n1. 第一处\n\n### 逻辑步骤\n\n2. 第二处\n")
    assert pt.extract_logical_steps(dup_section) == {}

    dup_step = make_plan("### 逻辑步骤\n\n1. 第一次\n1. 第二次\n2. 唯一一步\n")
    assert pt.extract_logical_steps(dup_step) == {"2": "2. 唯一一步"}


def test_logical_step_sha256_isolates_edits_per_step() -> None:
    # 1) 真实样例上只改第 1 步，不改变第 2 步指纹；改状态行、目的、原则快照都不改变步骤指纹。
    raw = FIXTURE.read_text(encoding="utf-8")
    h1 = pt.logical_step_sha256(raw, "1")
    h2 = pt.logical_step_sha256(raw, "2")
    assert h1 is not None and h2 is not None and len(h1) == 64 and h1 != h2
    steps = pt.extract_logical_steps(raw)
    assert h1 == hashlib.sha256(steps["1"].encode("utf-8")).hexdigest()

    edit_step1 = raw.replace("拆成一条只管一个要求", "拆成一条只管一件事")
    assert pt.logical_step_sha256(edit_step1, "1") != h1
    assert pt.logical_step_sha256(edit_step1, "2") == h2

    edit_elsewhere = (
        raw.replace("状态：第 1 部分已定案，审核中。", "状态：第 1 部分已通过。")
        .replace("计划第 1 部分是给人看的", "计划第 1 部分给人看")
        .replace("出现一处即退回", "出现一处就退回")
    )
    assert pt.logical_step_sha256(edit_elsewhere, "1") == h1
    assert pt.logical_step_sha256(edit_elsewhere, "2") == h2

    # 2) 字母步骤 A / B：只改步骤 A，不改变步骤 B 指纹；两步间加空行也不改变各自指纹。
    plan_ab = make_plan(
        "### 逻辑步骤\n\n"
        "#### 步骤 A：解析头\n"
        "- 输入：文件原文\n"
        "- 输出：主计划路径和步骤编号\n\n"
        "#### 步骤 B：算指纹\n"
        "- 输入：主计划原文和步骤编号\n"
        "- 输出：单步指纹\n"
    )
    ha = pt.logical_step_sha256(plan_ab, "A")
    hb = pt.logical_step_sha256(plan_ab, "B")
    assert ha is not None and hb is not None and ha != hb

    plan_ab_edited = plan_ab.replace("文件原文", "步骤文件原文")
    assert pt.logical_step_sha256(plan_ab_edited, "A") != ha
    assert pt.logical_step_sha256(plan_ab_edited, "B") == hb

    plan_ab_blank = plan_ab.replace("\n\n#### 步骤 B", "\n\n\n#### 步骤 B")
    assert pt.logical_step_sha256(plan_ab_blank, "A") == ha
    assert pt.logical_step_sha256(plan_ab_blank, "B") == hb

    # 3) 找不到唯一步骤（缺编号、空编号、无逻辑步骤节、重复编号）返回 None。
    assert pt.logical_step_sha256(plan_ab, "C") is None
    assert pt.logical_step_sha256(plan_ab, "") is None
    assert pt.logical_step_sha256(make_plan("### 目的\n\n无步骤。\n"), "A") is None
    dup_plan = make_plan("### 逻辑步骤\n\n1. 甲\n1. 乙\n2. 丙\n")
    assert pt.logical_step_sha256(dup_plan, "1") is None
    assert pt.logical_step_sha256(dup_plan, "2") is not None


def test_extract_logical_steps_matches_step2_direction_template() -> None:
    """照现行 plan-cycle 模板 step2_direction.md 写的主计划（`## 2 逻辑步骤（一行一个环节）` + `### 2.1 …` + `1.`/`2.`）能认出各逻辑步骤。"""
    template_plan = (
        "# 示例模块：方向与逻辑步骤（第 1 部分完整版）\n\n"
        "状态：第 1 部分起草中。\n\n"
        "## 0 目的与行为（从 `01_purpose.md` 原文抄入）\n\n"
        "### 目的\n\n"
        "目标。\n\n"
        "## 1 方向\n\n"
        "### 1.1 放哪、分几层\n\n"
        "分两层。\n\n"
        "## 2 逻辑步骤（一行一个环节）\n\n"
        "（每条线一节；每步写明输入和输出，写清做什么、何时部署、怎么验收；末步为「对照计划三问自查」。）\n\n"
        "### 2.1 数据处理线\n\n"
        "1. **读取输入**：输入：原始报文；输出：校验后的记录；做什么 / 何时部署 / 怎么验收：完成解析。\n"
        "2. **写入存储**：输入：校验后的记录；输出：持久化结果；做什么 / 何时部署 / 怎么验收：完成落盘。\n\n"
        "### 2.2 收尾验收线\n\n"
        "3. **对照计划三问自查**：输入：已实现改动；输出：三问自查记录；做什么 / 何时部署 / 怎么验收：不漏不多不偏。\n\n"
        "## 3 对照表（双向）\n\n"
        "| 行为 | 支撑的目的 | 实现它的步骤 |\n"
        "|---|---|---|\n"
        "| B1 | P1 | 1, 2 |\n\n"
        f"{pt.SNAPSHOT_HEADING_EXAMPLE}\n\n"
        "- P1：测试口径。\n\n"
        f"{pt.PART1_END_MARKER}\n\n"
        f"{pt.PLAN_BODY_END_MARKER}\n"
    )
    steps = pt.extract_logical_steps(template_plan)
    assert list(steps.keys()) == ["1", "2", "3"]
    assert steps["1"].startswith("1. **读取输入**")
    assert "### 2.1" not in steps["1"]
    assert steps["2"].startswith("2. **写入存储**")
    assert "### 2.2" not in steps["2"]
    assert steps["3"].startswith("3. **对照计划三问自查**")
    assert "对照表" not in steps["3"]

    h1 = pt.logical_step_sha256(template_plan, "1")
    h2 = pt.logical_step_sha256(template_plan, "2")
    h3 = pt.logical_step_sha256(template_plan, "3")
    assert h1 is not None and h2 is not None and h3 is not None and len({h1, h2, h3}) == 3

    edited_step1 = template_plan.replace("完成解析", "完成字段解析")
    assert pt.logical_step_sha256(edited_step1, "1") != h1
    assert pt.logical_step_sha256(edited_step1, "2") == h2
    assert pt.logical_step_sha256(edited_step1, "3") == h3

    # 紧挨着下一个分组小标题（中间无空行）也不把小标题吞进上一步。
    tight = template_plan.replace("完成落盘。\n\n### 2.2 收尾验收线", "完成落盘。\n### 2.2 收尾验收线")
    assert pt.logical_step_sha256(tight, "2") == h2
    assert pt.logical_step_sha256(tight, "3") == h3
    assert pt.uses_subsection_step_ids(template_plan) is False


def test_extract_logical_steps_template_per_subsection_restarted_numbering() -> None:
    """模板结构下多个带编号小节各自从 1. 起编号时，每步编号为「小节号.序号」，小节本身不算一步。"""
    template_plan = (
        "# 示例模块：方向与逻辑步骤（第 1 部分完整版）\n\n"
        "状态：第 1 部分起草中。\n\n"
        "## 0 目的与行为（从 `01_purpose.md` 原文抄入）\n\n"
        "### 目的\n\n"
        "目标。\n\n"
        "## 1 方向\n\n"
        "### 1.1 放哪、分几层\n\n"
        "分两层。\n\n"
        "## 2 逻辑步骤（一行一个环节）\n\n"
        "（每条线一节；每步写明输入和输出，写清做什么、何时部署、怎么验收；末步为「对照计划三问自查」。）\n\n"
        "### 2.1 数据处理线\n\n"
        "1. **读取输入**：输入：原始报文；输出：校验后的记录；做什么 / 何时部署 / 怎么验收：完成解析。\n"
        "2. **写入存储**：输入：校验后的记录；输出：持久化结果；做什么 / 何时部署 / 怎么验收：完成落盘。\n\n"
        "### 2.2 收尾验收线\n\n"
        "1. **补齐测试**：输入：实现代码；输出：测试报告；做什么 / 何时部署 / 怎么验收：全绿。\n"
        "2. **对照计划三问自查**：输入：已实现改动；输出：三问自查记录；做什么 / 何时部署 / 怎么验收：不漏不多不偏。\n\n"
        "## 3 对照表（双向）\n\n"
        "| 行为 | 支撑的目的 | 实现它的步骤 |\n"
        "|---|---|---|\n"
        "| B1 | P1 | 2.1.1, 2.1.2 |\n\n"
        f"{pt.SNAPSHOT_HEADING_EXAMPLE}\n\n"
        "- P1：测试口径。\n\n"
        f"{pt.PART1_END_MARKER}\n\n"
        f"{pt.PLAN_BODY_END_MARKER}\n"
    )
    steps = pt.extract_logical_steps(template_plan)
    assert list(steps.keys()) == ["2.1.1", "2.1.2", "2.2.1", "2.2.2"]
    assert steps["2.1.1"] == "1. **读取输入**：输入：原始报文；输出：校验后的记录；做什么 / 何时部署 / 怎么验收：完成解析。"
    assert steps["2.1.2"] == "2. **写入存储**：输入：校验后的记录；输出：持久化结果；做什么 / 何时部署 / 怎么验收：完成落盘。"
    assert steps["2.2.1"] == "1. **补齐测试**：输入：实现代码；输出：测试报告；做什么 / 何时部署 / 怎么验收：全绿。"
    assert steps["2.2.2"] == "2. **对照计划三问自查**：输入：已实现改动；输出：三问自查记录；做什么 / 何时部署 / 怎么验收：不漏不多不偏。"
    assert "2.1" not in steps and "2.2" not in steps and "1" not in steps and "2" not in steps
    assert pt.uses_subsection_step_ids(template_plan) is True

    # 单步细节文件头写法 `逻辑步骤：2.1.1` 可正常解析并算指纹；只改 2.1.1 不改变其他步指纹。
    hdr = pt.parse_step_detail_header("主计划：wip/demo/02_direction.md\n逻辑步骤：2.1.1\n\n正文。\n")
    assert hdr == pt.StepDetailHeader(main_plan_rel_path="wip/demo/02_direction.md", step_id="2.1.1")
    hashes = {sid: pt.logical_step_sha256(template_plan, sid) for sid in ("2.1.1", "2.1.2", "2.2.1", "2.2.2")}
    assert all(h is not None for h in hashes.values()) and len(set(hashes.values())) == 4
    assert pt.logical_step_sha256(template_plan, "1") is None
    assert pt.logical_step_sha256(template_plan, "2.1") is None

    edited = template_plan.replace("完成解析", "完成字段解析")
    assert pt.logical_step_sha256(edited, "2.1.1") != hashes["2.1.1"]
    for sid in ("2.1.2", "2.2.1", "2.2.2"):
        assert pt.logical_step_sha256(edited, sid) == hashes[sid]

    # 只有一个小节时编号不重复，仍保持原编号。
    single_sub = make_plan(
        "## 2 逻辑步骤（一行一个环节）\n\n"
        "### 2.1 数据处理线\n\n"
        "1. 第一步。\n"
        "2. 第二步。\n"
    )
    assert list(pt.extract_logical_steps(single_sub).keys()) == ["1", "2"]
    assert pt.uses_subsection_step_ids(single_sub) is False
