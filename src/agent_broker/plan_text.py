"""Plan text tools: split a plan, count Part 1 words, flag file:line / code / commands / regex.

Pure functions only (no DB, no config). Used by the ``plan-count`` / ``plan-check`` CLI and,
later, by the plan-review submission gate, so authors, the program and reviewers all share
one counter.

Counting rule (fixed by the user): only Han characters, English letters and digits count
(full-width letters and digits included); punctuation and layout symbols do not. The scope
is everything before the principle-snapshot heading. The limit is 3000.

Technical-term checks cover only that same scope. Technical detail rewritten in plain Chinese
cannot be detected here by design; the opposing reviewer checks that.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Mapping

PART1_CHAR_LIMIT = 3000
PART1_END_MARKER = "<!-- plan-part1-end -->"
# Same literal as ``plan_review.PLAN_BODY_END_MARKER`` (kept local so this module stays import-light;
# a test pins the two together).
PLAN_BODY_END_MARKER = "<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->"
SNAPSHOT_HEADING_EXAMPLE = "### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）"

_SNAPSHOT_HEADING_RE = re.compile(r"^#{2,6}\s.*原则快照")
_HEADING_RE = re.compile(r"^(#{1,6})\s")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)、])\s")
_TABLE_ROW_RE = re.compile(r"^\s*\|")

# ---------------------------------------------------------------- counting


def _is_han(cp: int) -> bool:
    return (
        cp == 0x3007  # 〇
        or 0x3400 <= cp <= 0x4DBF  # Ext A
        or 0x4E00 <= cp <= 0x9FFF  # URO
        or 0xF900 <= cp <= 0xFAFF  # compatibility ideographs
        or 0x20000 <= cp <= 0x323AF  # Ext B-H (planes 2-3)
    )


def _is_counted(ch: str) -> bool:
    cp = ord(ch)
    if cp < 0x80:
        return ch.isalnum()  # ASCII letters and digits only
    if 0xFF10 <= cp <= 0xFF19 or 0xFF21 <= cp <= 0xFF3A or 0xFF41 <= cp <= 0xFF5A:
        return True  # full-width digits / letters
    return _is_han(cp)


def count_chars(text: str) -> int:
    """Han characters + English letters + digits (full-width included). Nothing else."""
    return sum(1 for ch in text if _is_counted(ch))


# ---------------------------------------------------------------- splitting


@dataclass(frozen=True)
class PlanParts:
    front: str  # everything before the principle-snapshot heading
    snapshot: str  # snapshot heading up to (not including) the plan-part1-end marker
    part2: str  # after the plan-part1-end marker up to (not including) plan-body-end
    status_line: str | None  # the status line only when it is in the fixed progress form
    problems: tuple[str, ...]


PROBLEM_MESSAGES_ZH: dict[str, str] = {
    "snapshot_heading_missing": (
        f"缺少原则快照标题。第 1 部分末尾应有且只有一个原则快照标题，写法：{SNAPSHOT_HEADING_EXAMPLE}"
    ),
    "snapshot_heading_duplicate": (
        f"原则快照标题出现了不止一个。只能有一个，写法：{SNAPSHOT_HEADING_EXAMPLE}"
    ),
    "section_after_snapshot": (
        "原则快照之后、第 1 部分结束标记之前出现了同级或更高级的新标题。"
        "正文要放在原则快照之前；快照里只能用更低级的小标题。"
    ),
    "part1_end_marker_missing": f"缺少第 1 部分结束标记。快照末尾应单独一行写：{PART1_END_MARKER}",
    "part1_end_marker_duplicate": f"第 1 部分结束标记出现了不止一行。只能有一行：{PART1_END_MARKER}",
    "part1_end_marker_before_snapshot": (
        f"第 1 部分结束标记在原则快照标题之前。应放在快照末尾：{PART1_END_MARKER}"
    ),
}

_DATE = r"(?:\d{4}-\d{1,2}-\d{1,2}|\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}月\d{1,2}日)"
_TIME = r"(?:\d{1,2}:\d{2}(?::\d{2})?)"
_STATUS_PHRASE = (
    r"(?:第\s?[12]\s?部分\s?(?:起草中|待定案|已定案|审核中|第\s?\d+\s?轮审核中|已通过|撰写中)"
    r"|审核中|执行中|T\d+\s?(?:进行中|已完成)|已完成|已停|已上线"
    rf"|{_DATE}(?:\s{_TIME})?|{_TIME})"
)
_STATUS_LINE_RE = re.compile(rf"^状态：{_STATUS_PHRASE}(?:，{_STATUS_PHRASE})*。$")


def _split_lf(text: str) -> list[str]:
    """Split on ``\\n`` only, keeping line endings (so joins reproduce the exact text)."""
    parts = text.split("\n")
    lines = [p + "\n" for p in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _content(line: str) -> str:
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith(("\n", "\r")):
        return line[:-1]
    return line


@dataclass
class _Layout:
    lines: list[str]
    snapshot_idx: list[int] = field(default_factory=list)
    marker_idx: list[int] = field(default_factory=list)
    body_end_idx: int | None = None
    headings: dict[int, int] = field(default_factory=dict)  # line index -> level (outside fences)
    in_fence: list[bool] = field(default_factory=list)  # line is a fence line or inside a fence
    fence_blocks: dict[int, int] = field(default_factory=dict)  # opening line -> stop (exclusive)


def _layout(text: str) -> _Layout:
    lines = _split_lf(text)
    lay = _Layout(lines=lines)
    fence: str | None = None
    fence_start = 0
    for i, raw in enumerate(lines):
        line = _content(raw)
        m = _FENCE_RE.match(line)
        if fence is not None:
            lay.in_fence.append(True)
            run = m.group(1) if m else ""
            if run and run[0] == fence[0] and len(run) >= len(fence) and line.strip() == run:
                fence = None
                lay.fence_blocks[fence_start] = i + 1
            continue
        if m:
            fence = m.group(1)
            fence_start = i
            lay.in_fence.append(True)
            continue
        lay.in_fence.append(False)
        if line == PLAN_BODY_END_MARKER and lay.body_end_idx is None:
            lay.body_end_idx = i
        if lay.body_end_idx is not None:
            continue
        if line == PART1_END_MARKER:
            lay.marker_idx.append(i)
            continue
        hm = _HEADING_RE.match(line)
        if hm:
            lay.headings[i] = len(hm.group(1))
            if _SNAPSHOT_HEADING_RE.match(line):
                lay.snapshot_idx.append(i)
    if fence is not None:  # unclosed block runs to the end of the file
        lay.fence_blocks[fence_start] = len(lines)
    return lay


def _status_line_index(lay: _Layout, end: int) -> int | None:
    """First line starting with 「状态：」 after the title and before the first ``##`` heading."""
    seen_title = False
    for i in range(end):
        if lay.in_fence[i]:
            continue
        line = _content(lay.lines[i]).lstrip("\ufeff")
        level = lay.headings.get(i)
        if level is None and _HEADING_RE.match(line):  # BOM-prefixed title
            level = len(_HEADING_RE.match(line).group(1))
        if level is not None:
            if level == 1 and not seen_title:
                seen_title = True
                continue
            if level >= 2:
                return None
        if line.startswith("状态："):
            return i
    return None


def _split(text: str) -> tuple[PlanParts, _Layout, tuple[int, int, int, int], int | None]:
    lay = _layout(text)
    n = len(lay.lines)
    problems: list[str] = []
    body_end = lay.body_end_idx if lay.body_end_idx is not None else n

    snap = lay.snapshot_idx[0] if lay.snapshot_idx else None
    if snap is None:
        problems.append("snapshot_heading_missing")
    elif len(lay.snapshot_idx) > 1:
        problems.append("snapshot_heading_duplicate")

    marker = lay.marker_idx[0] if lay.marker_idx else None
    if marker is None:
        problems.append("part1_end_marker_missing")
    elif len(lay.marker_idx) > 1:
        problems.append("part1_end_marker_duplicate")

    if marker is not None and snap is not None and marker < snap:
        problems.append("part1_end_marker_before_snapshot")
        marker = next((m for m in lay.marker_idx if m > snap), None)

    part1_end = marker if marker is not None else body_end
    front_end = snap if snap is not None else part1_end
    snap_end = part1_end if snap is not None else front_end

    if snap is not None:
        level = lay.headings[snap]
        if any(snap < i < snap_end and lv <= level for i, lv in lay.headings.items()):
            problems.append("section_after_snapshot")

    part2_start = (marker + 1) if marker is not None else snap_end
    part2_end = max(body_end, part2_start)

    status_idx = _status_line_index(lay, front_end)
    status_line = None
    if status_idx is not None and _STATUS_LINE_RE.match(_content(lay.lines[status_idx])):
        status_line = _content(lay.lines[status_idx])
    else:
        status_idx = None

    lines = lay.lines
    parts = PlanParts(
        front="".join(lines[:front_end]),
        snapshot="".join(lines[front_end:snap_end]),
        part2="".join(lines[part2_start:part2_end]),
        status_line=status_line,
        problems=tuple(problems),
    )
    return parts, lay, (front_end, snap_end, part2_start, part2_end), status_idx


def split_plan(text: str) -> PlanParts:
    return _split(text)[0]


# 结束标记不唯一或者不合法的三种情况；有一种，第 1 部分到哪里为止就说不准。
_PART1_END_PROBLEMS = frozenset(
    {"part1_end_marker_missing", "part1_end_marker_duplicate", "part1_end_marker_before_snapshot"}
)


def has_unique_part1_end(text: str) -> bool:
    """有没有唯一合法的第 1 部分结束标记。没有时第 1 部分的指纹会把后面的正文也算进去，不能存。"""
    return not _PART1_END_PROBLEMS.intersection(split_plan(text).problems)


# ---------------------------------------------------------------- fingerprints


def _fingerprint(raw: bytes, *, include_part2: bool) -> str:
    text = raw.decode("utf-8")
    _parts, lay, (front_end, snap_end, p2_start, p2_end), status_idx = _split(text)
    keep = list(range(0, snap_end))
    if include_part2:
        keep += list(range(p2_start, p2_end))
    h = hashlib.sha256()
    for i in keep:
        if i != status_idx:
            h.update(lay.lines[i].encode("utf-8"))
    return h.hexdigest()


def part1_sha256(raw: bytes) -> str:
    """SHA-256 of the raw bytes of front + snapshot, minus a fixed-form status line."""
    return _fingerprint(raw, include_part2=False)


def body_norm_sha256(raw: bytes) -> str:
    """Part 1 fingerprint input plus Part 2 (up to plan-body-end), minus a fixed-form status line."""
    return _fingerprint(raw, include_part2=True)


# ---------------------------------------------------------------- technical-term checks


@dataclass(frozen=True)
class Hit:
    kind: str
    line_no: int  # 1-based line in the whole file
    token: str
    paragraph_hash: str  # SHA-256 of the paragraph / list item / table row containing the hit
    raw_text: str = ""  # 实际命中的完整原文（代码块为整段含围栏，其余为命中所在整行）

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "kind_zh": KIND_LABELS_ZH[self.kind],
            "line_no": self.line_no,
            "token": self.token,
            "paragraph_hash": self.paragraph_hash,
        }


KIND_LABELS_ZH: dict[str, str] = {
    "code_block": "代码块",
    "file_line": "带行号的文件位置",
    "command": "命令",
    "regex": "正则",
    "inline_code": "行内代码",
}
HIT_KINDS: tuple[str, ...] = tuple(KIND_LABELS_ZH)

_EXT = (
    "py|pyi|pyc|ipynb|md|markdown|rst|yaml|yml|json|jsonl|toml|ini|cfg|conf|env|lock|"
    "sh|bash|zsh|fish|ps1|bat|cmd|js|mjs|cjs|ts|tsx|jsx|vue|go|rs|c|h|cc|cpp|hpp|cxx|java|kt|swift|"
    "rb|php|pl|lua|sql|db|sqlite|sqlite3|log|txt|csv|tsv|xml|html|htm|css|scss|proto|plist|"
    "patch|diff|gz|tgz|tar|zip|whl|so|dylib|dll|exe"
)
_PROGRAMS = (
    "git|python|python3|pip|pip3|uv|uvx|pytest|npm|npx|pnpm|yarn|node|deno|bun|cargo|rustc|gcc|clang|"
    "docker|kubectl|helm|ssh|scp|rsync|curl|wget|ls|grep|rg|sed|awk|rm|cp|mv|mkdir|rmdir|chmod|"
    "chown|sudo|cd|tmux|brew|apt|apt-get|yum|systemctl|launchctl|sqlite3|psql|mysql|redis-cli|jq|tar|"
    "unzip|agent-broker|codex|claude|agy|gemini|bash|zsh|sh|pkill|crontab|gh"
)

_A = re.ASCII
# 按顺序匹配：同一行里区间重叠时，排前面的规则生效。
# 程序硬检查只保留四类：带行号的文件位置、代码（代码块／行内代码／多词 SQL 语句）、命令、正则；
# 单独文件名、不带行号的路径、名字本身、独立参数、比较符号、普通 word(x) 不再硬退回。
_CONTENT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "file_line",
        re.compile(
            rf"(?<![A-Za-z0-9_.-])[A-Za-z0-9_.~/-]*\.(?:{_EXT})(?::\d+(?:[-,]\d+)*|#L\d+(?:-L?\d+)?)(?![A-Za-z0-9_])"
            r"|(?:^|(?<=\s)):\d+(?:[-,]\d+)+(?![A-Za-z0-9_])",
            _A | re.IGNORECASE,
        ),
    ),
    (
        "_sql_stmt",
        re.compile(
            r"(?i:(?<![A-Za-z0-9_])(?:"
            r"select\s+(?:distinct\s+)?(?:[A-Za-z0-9_*.,()]+(?:\s*,\s*[A-Za-z0-9_*.,()]+)*)\s+from|"
            r"insert\s+(?:or\s+(?:abort|fail|ignore|replace|rollback)\s+)?into|"
            r"replace\s+into|"
            r"update\s+(?:or\s+(?:abort|fail|ignore|replace|rollback)\s+)?[A-Za-z_][A-Za-z0-9_.]*\s+set|"
            r"delete\s+from|"
            r"truncate\s+table|"
            r"create\s+(?:unique\s+)?(?:table|index)|"
            r"alter\s+table|"
            r"drop\s+(?:table|index)|"
            r"begin\s+(?:immediate|exclusive|transaction)|"
            r"order\s+by\s+[A-Za-z0-9_.]+|"
            r"group\s+by\s+[A-Za-z0-9_.]+"
            r")(?![A-Za-z0-9_]))",
            _A,
        ),
    ),
    (
        "command",
        re.compile(
            r"^\s*\$\s+\S.*$"
            rf"|(?<![A-Za-z0-9_./-])(?:{_PROGRAMS})[ \t]+[A-Za-z\-./~$<\"'][^\s，。；、）)`]*",
            _A,
        ),
    ),
    (
        "regex",
        re.compile(
            r"\\[dDsSwWbB]"
            r"|\(\?[:=!<P]"
            r"|\[\^[^\]\s]+\]"
            r"|\[[A-Za-z0-9_-]*(?:[a-z]-[a-z]|[A-Z]-[A-Z]|[0-9]-[0-9])[A-Za-z0-9_-]*\]"
            r"|(?<![A-Za-z0-9.])\.[*+]\??"
            r"|\{\d+,\d*\}",
            _A,
        ),
    ),
)
_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    *_CONTENT_RULES,
    ("inline_code", re.compile(r"(`+)[^`\n]+?\1")),
)
# 反引号里的赋值（例如 `x = 1` / `fanout=2`），排除 `--flag=val` 这类独立参数，外面不按这条判。
_INLINE_ASSIGN_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])[A-Za-z_][A-Za-z0-9_.]*\s*=\s*[A-Za-z0-9_\"'\[{]",
    _A,
)
# 仅供反引号内使用的代码运算符（只含 == / != / && / || / ::，不含 <= / >=）。
_INLINE_OPERATOR_RE = re.compile(
    r"==|!=|&&|\|\||::",
    _A,
)
# 只在反引号里按命令判的构建／运行类程序名（裸文字里的 make、go 是普通英文词，不放进 _PROGRAMS）。
_INLINE_EXTRA_PROGRAMS = "make|cmake|ninja|go"
_INLINE_COMMAND_RE = re.compile(
    rf"(?<![A-Za-z0-9_./-])(?:{_INLINE_EXTRA_PROGRAMS})[ \t]+[A-Za-z\-./~$<\"'][^\s，。；、）)`]*",
    _A,
)
# 平时中文说明里常配英文词当名词用的工具／产品名：只在跟命令行参数、路径或常见子命令时按命令拦。
_CLI_TOOL_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "docker": frozenset(
        {
            "run", "build", "compose", "exec", "ps", "pull", "push", "stop", "start", "restart",
            "rm", "rmi", "logs", "inspect", "login", "logout", "tag", "images", "volume", "network",
            "system", "cp", "kill", "stats", "top", "info", "version", "create", "commit", "save",
            "load", "prune",
        }
    ),
    "claude": frozenset({"mcp", "auth", "login", "logout", "update", "doctor", "config", "resume", "setup-token"}),
    "codex": frozenset({"exec", "resume", "login", "logout", "mcp", "apply", "sandbox", "completion"}),
    "gemini": frozenset({"mcp", "extensions", "auth", "login", "logout", "config", "update"}),
    "agy": frozenset({"run", "chat", "mcp", "auth", "login", "logout", "status", "config", "update"}),
}


def _valid_char_class_range(token: str) -> bool:
    """方括号字符范围只认同类且递增的区间（如 [a-z]、[A-Z0-9_-]），排除 [Q1-Q4]、[dry-run]。"""
    if not (token.startswith("[") and token.endswith("]") and not token.startswith("[^")):
        return True
    inner = token[1:-1]
    has_range = False
    i = 0
    while i < len(inner):
        if i + 2 < len(inner) and inner[i + 1] == "-":
            lo, hi = inner[i], inner[i + 2]
            if not (("a" <= lo < hi <= "z") or ("A" <= lo < hi <= "Z") or ("0" <= lo < hi <= "9")):
                return False
            has_range = True
            i += 3
        else:
            i += 1
    return has_range


def _command_accepted(token: str) -> bool:
    """收窄常见英文名词短语误伤（如 ssh key、claude code、docker desktop、node a）。"""
    if token.startswith("$"):
        return True
    parts = token.split(None, 1)
    if len(parts) != 2:
        return True
    prog, arg = parts
    if prog == "ssh":
        return arg.startswith("-") or any(c in arg for c in ".@/~\"'")
    if prog == "node":
        return arg.startswith("-") or any(c in arg for c in "./~\"'")
    subcommands = _CLI_TOOL_SUBCOMMANDS.get(prog)
    if subcommands is not None:
        return arg.startswith("-") or arg in subcommands
    return True


def _unwrap_inline_code(token: str) -> str:
    n = 0
    while n < len(token) and token[n] == "`":
        n += 1
    if not n or len(token) <= 2 * n:
        return ""
    return token[n:-n].strip()


def _inline_code_has_detail(inner: str) -> bool:
    """反引号里的内容本身含带行号位置、命令、正则、赋值、代码运算符或多词 SQL 语句时才算。"""
    if not inner:
        return False
    if _INLINE_ASSIGN_RE.search(inner) or _INLINE_OPERATOR_RE.search(inner) or _INLINE_COMMAND_RE.search(inner):
        return True
    for kind, pattern in _CONTENT_RULES:
        for m in pattern.finditer(inner):
            tok = m.group(0).strip()
            if tok and _accept(kind, tok, inner):
                return True
    return False


def _accept(kind: str, token: str, line: str) -> bool:
    if kind == "inline_code":
        return _inline_code_has_detail(_unwrap_inline_code(token))
    if kind == "regex":
        return _valid_char_class_range(token)
    if kind == "command":
        return _command_accepted(token)
    return True


def _paragraph_units(lay: _Layout, end: int) -> list[tuple[int, int]]:
    """Units (start, stop) over lines[:end]: paragraphs, list items, table rows, headings, code blocks."""
    units: list[tuple[int, int]] = []
    start: int | None = None
    i = 0
    while i < end:
        line = _content(lay.lines[i])
        if i in lay.fence_blocks:
            if start is not None:
                units.append((start, i))
                start = None
            j = min(lay.fence_blocks[i], end)
            units.append((i, j))
            i = j
            continue
        if not line.strip():
            if start is not None:
                units.append((start, i))
                start = None
        elif i in lay.headings or _TABLE_ROW_RE.match(line):
            if start is not None:
                units.append((start, i))
                start = None
            units.append((i, i + 1))
        elif _LIST_ITEM_RE.match(line):
            if start is not None:
                units.append((start, i))
            start = i
        elif start is None:
            start = i
        i += 1
    if start is not None:
        units.append((start, end))
    return units


def _unit_hash(lay: _Layout, unit: tuple[int, int]) -> str:
    text = "\n".join(_content(lay.lines[k]) for k in range(*unit)).strip()
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check_part1(text: str) -> list[Hit]:
    """Flag file:line, code, commands and regex in everything before the snapshot heading."""
    _parts, lay, (front_end, *_rest), _status = _split(text)
    units = _paragraph_units(lay, front_end)
    unit_of: dict[int, tuple[int, int]] = {}
    for u in units:
        for k in range(*u):
            unit_of[k] = u

    hits: list[Hit] = []
    i = 0
    while i < front_end:
        raw_line = _content(lay.lines[i])
        if i in lay.fence_blocks:
            u = unit_of[i]
            block_lines = [_content(lay.lines[k]) for k in range(*u)]
            body = [ln.strip() for ln in block_lines[1:]]
            first = next((b for b in body if b and not _FENCE_RE.match(b)), raw_line.strip())
            hits.append(Hit("code_block", i + 1, first[:80], _unit_hash(lay, u), "\n".join(block_lines)))
            i = u[1]
            continue
        line = unicodedata.normalize("NFKC", raw_line)
        taken: list[tuple[int, int]] = []
        for kind, pattern in _RULES:
            for m in pattern.finditer(line):
                s, e = m.span()
                token = m.group(0).strip()
                if not token or not _accept(kind, token, line):
                    continue
                if any(s < te and ts < e for ts, te in taken):
                    continue
                taken.append((s, e))
                hit_kind = "inline_code" if kind == "_sql_stmt" else kind
                hits.append(Hit(hit_kind, i + 1, token, _unit_hash(lay, unit_of[i]), raw_line))
        i += 1
    hits.sort(key=lambda h: (h.line_no, HIT_KINDS.index(h.kind)))
    return hits


# ---------------------------------------------------------------- report


@dataclass
class Part1Report:
    count: int
    limit: int
    hits: list[Hit]
    problems: tuple[str, ...]

    @property
    def over_limit(self) -> bool:
        return self.count > self.limit

    @property
    def ok(self) -> bool:
        return not self.over_limit and not self.hits and not self.problems

    def reasons(self) -> list[str]:
        out = []
        if self.problems:
            out.append("structure")
        if self.over_limit:
            out.append("over_limit")
        if self.hits:
            out.append("technical_terms")
        return out

    def conclusion_zh(self) -> str:
        words = f"原则快照之前 {self.count} 字（上限 {self.limit}）"
        if self.ok:
            return f"通过：{words}，没有带行号的文件位置、代码、命令或正则。"
        bits = []
        if self.problems:
            bits.append("结构不对：" + "；".join(PROBLEM_MESSAGES_ZH[p] for p in self.problems))
        if self.over_limit:
            bits.append(f"{words}，超过一页")
        if self.hits:
            by_kind: dict[str, int] = {}
            for h in self.hits:
                by_kind[h.kind] = by_kind.get(h.kind, 0) + 1
            detail = "、".join(f"{KIND_LABELS_ZH[k]} {n}" for k, n in by_kind.items())
            bits.append(f"出现 {len(self.hits)} 处带行号的文件位置、代码、命令或正则（{detail}）")
        return "退回：" + "；".join(bits) + "。"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "count": self.count,
            "limit": self.limit,
            "over_limit": self.over_limit,
            "reasons": self.reasons(),
            "problems": list(self.problems),
            "problem_messages": [PROBLEM_MESSAGES_ZH[p] for p in self.problems],
            "hits": [h.to_dict() for h in self.hits],
            "conclusion": self.conclusion_zh(),
        }


def evaluate_part1(text: str, *, limit: int | None = None) -> Part1Report:
    parts = split_plan(text)
    return Part1Report(
        count=count_chars(parts.front),
        limit=PART1_CHAR_LIMIT if limit is None else int(limit),
        hits=check_part1(text),
        problems=parts.problems,
    )


# ---------------------------------------------------------------------------
# 同一处的定位（计划 4.10）
#
# 这里的 same_place 仅用于趋势计数与分项去重（plan_lanes.same_problem）；
# 送审入口检查（T9）走 plan_submission.exact_program_spot，判定与改状态／异议拒收／
# 沿用决定不调用 same_place。
#
# 定位串有三种：
# - 引了计划原句的：规则编号 + 被引的那一句规范化后的文本 + 这一句所在的最近一级小节标题；
#   没有编号的 P0、P1，编号那一栏是空的。
# - 说计划里没写某内容的：规则编号 + 没写的是什么（missing）。
# - 程序退回的：「命中的词｜所在那一句」这种普通字符串，整串一样才是同一处。
# ---------------------------------------------------------------------------

PLACE_PREFIX = "place:"
PLACE_KIND_QUOTE = "quote"
PLACE_KIND_MISSING = "missing"

# 结论绑的是什么（4.10）：默认绑规则正文的指纹，使用者写明「认的是规则的意思」的绑意思。
BINDING_TEXT = "text"
BINDING_MEANING = "meaning"


def norm_text(text: str) -> str:
    """只留文字和数字的规范化文本（4.5）；核对引文和认同一处用同一套。"""
    normalized = unicodedata.normalize("NFKC", str(text or "")).lower()
    return "".join(ch for ch in normalized if unicodedata.category(ch)[0] in "LN")


def _place(kind: str, rule: Any, **fields: str) -> str:
    payload = {"kind": kind, "rule": str(rule if rule is not None else "").strip()}
    payload.update(fields)
    return PLACE_PREFIX + json.dumps(payload, ensure_ascii=False, sort_keys=True)


def quote_place(rule: Any, quote: str, section: str) -> str:
    """一处引了计划原句的意见的定位：规则编号 + 那一句 + 所在的最近一级小节标题。"""
    return _place(PLACE_KIND_QUOTE, rule, quote=norm_text(quote), section=norm_text(section))


def missing_place(rule: Any, missing: str) -> str:
    """说计划里没写某内容的那一类的定位：规则编号 + 没写的是什么。"""
    return _place(PLACE_KIND_MISSING, rule, missing=norm_text(missing))


def parse_place(locator: Any) -> dict[str, str] | None:
    """把定位串拆开；程序退回那种普通字符串返回 None。"""
    text = str(locator or "")
    if not text.startswith(PLACE_PREFIX):
        return None
    try:
        data = json.loads(text[len(PLACE_PREFIX):])
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("kind") not in (PLACE_KIND_QUOTE, PLACE_KIND_MISSING):
        return None
    return {str(key): str(value if value is not None else "") for key, value in data.items()}


def same_place(a: Any, b: Any) -> bool:
    """两条意见是不是同一处（4.10；仅用于趋势计数与分项去重）。

    规则编号一样、所在小节一样、引的那一句规范化后一样才是同一处；同一个违规这一轮引
    半句、下一轮引整句时，一句包含另一句只在同一小节里算同一处。同一句在别的小节出现、
    同一段里另一句的同号违反，都是另一处。说计划里没写的那一类，编号和没写的是什么都
    一样才是同一处。程序退回的按整串比。
    """
    if not a or not b:
        return False
    pa, pb = parse_place(a), parse_place(b)
    if pa is None or pb is None:
        return pa is None and pb is None and str(a) == str(b)
    if pa["kind"] != pb["kind"] or pa.get("rule", "") != pb.get("rule", ""):
        return False
    if pa["kind"] == PLACE_KIND_MISSING:
        return bool(pa.get("missing")) and pa.get("missing") == pb.get("missing")
    qa, qb = pa.get("quote", ""), pb.get("quote", "")
    if not qa or not qb or pa.get("section", "") != pb.get("section", ""):
        return False
    return qa == qb or qa in qb or qb in qa


def decision_binding_holds(
    *,
    binding: Any,
    rule_id: Any,
    bound_hash: Any,
    needs_reconfirm: Any,
    rule_hashes: Mapping[str, str] | None,
) -> bool:
    """一条已定或已放行的结论，照它绑的东西看还算不算数（4.10）。

    - 标了「要重新确认」的不算数。
    - 绑规则正文的（默认）：规则正文的指纹和定的时候不一样，或者这一号规则没了，不算数；
      定的时候没记下指纹的，看不出正文改没改，也不算数。
    - 认规则的意思的：正文改了照样算数；规则换号（这一号没了）就不算数。
    这条没有规则编号，按算数处理；rule_hashes 是 None 表示调用方不比规则正文。读不到规则库时
    调用方要传空表，那样绑了规则编号的一律不算数。
    """
    if int(needs_reconfirm or 0):
        return False
    rule = str(rule_id if rule_id is not None else "").strip()
    if not rule:
        return True
    by_meaning = str(binding or BINDING_TEXT) == BINDING_MEANING
    if not by_meaning and not bound_hash:
        return False
    if rule_hashes is None:
        return True
    current = rule_hashes.get(rule)
    if by_meaning:
        return current is not None
    return current is not None and str(current) == str(bound_hash)


# ---------------------------------------------------------------------------
# 单步细节文件头解析与第 1 部分逻辑步骤提取、按步算指纹（T35a）
# ---------------------------------------------------------------------------

STEP_DETAIL_HEADER_USAGE_ZH = (
    "正确写法：在正文里（代码块外、正文结束标记之前）各独占一行写 "
    "`主计划：<相对本仓根目录的主计划路径>` 和 "
    "`逻辑步骤：<主计划第 1 部分逻辑步骤里的步骤编号>`。"
)


class StepDetailHeaderError(ValueError):
    """单步细节文件的两行头写错、缺行、重复，或主计划路径不是相对本仓根目录的文件路径。"""


@dataclass(frozen=True)
class StepDetailHeader:
    main_plan_rel_path: str
    step_id: str


_STEP_MAIN_PLAN_RE = re.compile(r"^ {0,3}主计划[：:](.*)$")
_STEP_LOGICAL_STEP_RE = re.compile(r"^ {0,3}逻辑步骤[：:](.*)$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_LOGICAL_STEPS_HEADING_RE = re.compile(
    r"^(#{2,6})\s+"
    r"(?:(?:\d+(?:\.\d+)*|[一二三四五六七八九十]+)(?:\s*[.、)）]\s*|\s+)|[（(](?:\d+|[一二三四五六七八九十]+)[）)]\s*)?"
    r"逻辑步骤"
    r"(?:\s*(?:[（(：:—\-].*)?)?$"
)
_PART2_HEADING_RE = re.compile(
    r"^#{1,2}\s*(?:第\s*[2二]\s*部分|Part\s*2)(?:[\s：:—\-（(]|$)",
    re.IGNORECASE,
)
_HRULE_RE = re.compile(r"^ {0,3}(?:-\s*-\s*-+|_\s*_\s*_+|[*]\s*[*]\s*[*]+)\s*$")
_STEP_ID_TOKEN = r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*"
_STEP_SUBHEADING_ID_RE = re.compile(
    rf"^(?:(?:步骤\s*|第\s*)({_STEP_ID_TOKEN})(?:\s*步)?|({_STEP_ID_TOKEN}))"
    r"(?=$|[\s：:.、)）—\-])"
)
_STEP_BOLD_HEADER_RE = re.compile(
    rf"^\*\*(?:步骤\s*|第\s*)({_STEP_ID_TOKEN})(?:\s*步)?(?:[\s：:.、)）—\-*].*)?$"
)
_STEP_NUMBERED_ITEM_RE = re.compile(r"^(\d+[A-Za-z]?)[.)、]\s+")
_SUBSECTION_NUMBER_RE = re.compile(r"^(\d+(?:\.\d+)*[A-Za-z]?)(?=$|[\s：:.、)）—\-])")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*(?::?-{3,}:?\s*)?\|?\s*$")
_TABLE_CELL_STEP_PREFIX_RE = re.compile(rf"^(?:步骤\s*|第\s*)({_STEP_ID_TOKEN})(?:\s*步)?$")


def _is_valid_repo_rel_path(path: str) -> bool:
    if not path or "\x00" in path or "\\" in path:
        return False
    if path.startswith("~") or _WIN_DRIVE_RE.match(path):
        return False
    return not any(seg in ("", ".", "..") for seg in path.split("/"))


def parse_step_detail_header(text: str) -> StepDetailHeader | None:
    """识别单步细节文件的两行头（`主计划：` 与 `逻辑步骤：`）。

    两行都不出现（代码块外、`<!-- plan-body-end -->` 之前）返回 ``None``，按整份计划处理；
    出现不完整、重复、空值或主计划路径不是相对本仓根目录的合法文件路径时抛 ``StepDetailHeaderError``。
    """
    lay = _layout(text)
    body_end = lay.body_end_idx if lay.body_end_idx is not None else len(lay.lines)
    main_plans: list[tuple[int, str]] = []
    step_ids: list[tuple[int, str]] = []

    for i in range(body_end):
        if lay.in_fence[i]:
            continue
        line = _content(lay.lines[i])
        if i == 0:
            line = line.lstrip("\ufeff")
        m_main = _STEP_MAIN_PLAN_RE.match(line)
        if m_main is not None:
            main_plans.append((i + 1, m_main.group(1).strip()))
            continue
        m_step = _STEP_LOGICAL_STEP_RE.match(line)
        if m_step is not None:
            step_ids.append((i + 1, m_step.group(1).strip()))

    if not main_plans and not step_ids:
        return None
    if not main_plans:
        raise StepDetailHeaderError(
            f"单步细节文件头缺少 `主计划：` 行。{STEP_DETAIL_HEADER_USAGE_ZH}"
        )
    if not step_ids:
        raise StepDetailHeaderError(
            f"单步细节文件头缺少 `逻辑步骤：` 行。{STEP_DETAIL_HEADER_USAGE_ZH}"
        )
    if len(main_plans) > 1:
        raise StepDetailHeaderError(
            f"`主计划：` 只能写一行，当前出现 {len(main_plans)} 行。{STEP_DETAIL_HEADER_USAGE_ZH}"
        )
    if len(step_ids) > 1:
        raise StepDetailHeaderError(
            f"`逻辑步骤：` 只能写一行，当前出现 {len(step_ids)} 行。{STEP_DETAIL_HEADER_USAGE_ZH}"
        )

    main_line_no, main_path = main_plans[0]
    step_line_no, step_id = step_ids[0]
    if not main_path:
        raise StepDetailHeaderError(
            f"第 {main_line_no} 行 `主计划：` 后路径为空。{STEP_DETAIL_HEADER_USAGE_ZH}"
        )
    if not _is_valid_repo_rel_path(main_path):
        raise StepDetailHeaderError(
            f"第 {main_line_no} 行 `主计划：` 路径 {main_path!r} 无效："
            f"只认相对本仓根目录的文件路径，不能用绝对路径、`~`、`./`、`..`、反斜杠或目录路径。"
            f"{STEP_DETAIL_HEADER_USAGE_ZH}"
        )
    if not step_id:
        raise StepDetailHeaderError(
            f"第 {step_line_no} 行 `逻辑步骤：` 后步骤编号为空。{STEP_DETAIL_HEADER_USAGE_ZH}"
        )
    return StepDetailHeader(main_plan_rel_path=main_path, step_id=step_id)


def _part1_front_end(lay: _Layout, front_end: int) -> int:
    if lay.snapshot_idx or lay.marker_idx:
        return front_end
    for i in sorted(lay.headings):
        if i >= front_end:
            break
        if _PART2_HEADING_RE.match(_content(lay.lines[i])):
            return i
    return front_end


def _find_logical_steps_section(lay: _Layout, front_end: int) -> tuple[int, int, int] | None:
    search_end = _part1_front_end(lay, front_end)
    matches: list[tuple[int, int]] = []
    for i in sorted(lay.headings):
        if i >= search_end:
            break
        if _LOGICAL_STEPS_HEADING_RE.match(_content(lay.lines[i])):
            matches.append((i, lay.headings[i]))
    if len(matches) != 1:
        return None
    sec_idx, sec_level = matches[0]
    sec_end = search_end
    for i in sorted(lay.headings):
        if i <= sec_idx:
            continue
        if i >= search_end:
            break
        if lay.headings[i] <= sec_level:
            sec_end = i
            break
    return sec_idx + 1, sec_end, sec_level


def _trim_step_lines(lines: list[str]) -> str:
    end = len(lines)
    while end > 0 and (not lines[end - 1].strip() or _HRULE_RE.match(lines[end - 1])):
        end -= 1
    return "\n".join(lines[:end])


def _unique_steps(pairs: list[tuple[str, str]]) -> dict[str, str]:
    counts: dict[str, int] = {}
    for sid, _ in pairs:
        counts[sid] = counts.get(sid, 0) + 1
    return {sid: body for sid, body in pairs if counts[sid] == 1}


def _strip_inline_emphasis(token: str) -> str:
    s = token.strip()
    for wrap in ("**", "__", "`"):
        if len(s) > 2 * len(wrap) and s.startswith(wrap) and s.endswith(wrap):
            s = s[len(wrap) : -len(wrap)].strip()
    return s


def _extract_steps_from_subheadings(
    lay: _Layout, sec_start: int, sec_end: int, sub_level: int
) -> tuple[list[tuple[str, str]], bool]:
    sub_indices = [i for i in sorted(lay.headings) if sec_start <= i < sec_end and lay.headings[i] == sub_level]
    if not sub_indices:
        return [], False
    parsed: list[tuple[int, str | None, bool]] = []
    for idx in sub_indices:
        title = re.sub(r"^#{2,6}\s+", "", _content(lay.lines[idx])).strip().lstrip("*").strip()
        m = _STEP_SUBHEADING_ID_RE.match(title)
        explicit = bool(m and m.group(1))
        sid = (m.group(1) or m.group(2)) if m else None
        parsed.append((idx, sid, explicit))
    if not any(sid is not None for _, sid, _ in parsed):
        return [], False
    pairs: list[tuple[str, str]] = []
    for pos, (idx, sid, _explicit) in enumerate(parsed):
        if sid is None:
            continue
        stop = parsed[pos + 1][0] if pos + 1 < len(parsed) else sec_end
        body = _trim_step_lines([_content(lay.lines[j]) for j in range(idx, stop)])
        pairs.append((sid, body))
    has_explicit = any(explicit for _, _, explicit in parsed)
    return pairs, has_explicit


def _extract_steps_from_bold_headers(
    lay: _Layout, sec_start: int, sec_end: int
) -> list[tuple[str, str]]:
    headers: list[tuple[int, str]] = []
    for i in range(sec_start, sec_end):
        if lay.in_fence[i]:
            continue
        m = _STEP_BOLD_HEADER_RE.match(_content(lay.lines[i]))
        if m is not None:
            headers.append((i, m.group(1)))
    if not headers:
        return []
    pairs: list[tuple[str, str]] = []
    for pos, (idx, sid) in enumerate(headers):
        stop = headers[pos + 1][0] if pos + 1 < len(headers) else sec_end
        body = _trim_step_lines([_content(lay.lines[j]) for j in range(idx, stop)])
        pairs.append((sid, body))
    return pairs


def _extract_steps_from_numbered_list(
    lay: _Layout, sec_start: int, sec_end: int
) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    current_id: str | None = None
    current_lines: list[str] = []
    pending_blanks: list[str] = []

    def flush() -> None:
        nonlocal current_id, current_lines, pending_blanks
        if current_id is not None:
            pairs.append((current_id, _trim_step_lines(current_lines)))
        current_id = None
        current_lines = []
        pending_blanks = []

    for i in range(sec_start, sec_end):
        line = _content(lay.lines[i])
        if lay.in_fence[i]:
            if current_id is not None:
                current_lines.extend(pending_blanks)
                pending_blanks = []
                current_lines.append(line)
            continue
        m = _STEP_NUMBERED_ITEM_RE.match(line)
        if m is not None:
            flush()
            current_id = m.group(1)
            current_lines = [line]
            continue
        if current_id is None:
            continue
        if not line.strip():
            pending_blanks.append(line)
            continue
        if i in lay.headings or _HRULE_RE.match(line) or (pending_blanks and not line[0].isspace()):
            flush()
            continue
        current_lines.extend(pending_blanks)
        pending_blanks = []
        current_lines.append(line)

    flush()
    return pairs


def _extract_steps_from_table(
    lay: _Layout, sec_start: int, sec_end: int
) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for i in range(sec_start, max(sec_start, sec_end - 1)):
        if lay.in_fence[i] or lay.in_fence[i + 1]:
            continue
        if not (_TABLE_ROW_RE.match(_content(lay.lines[i])) and _TABLE_SEP_RE.match(_content(lay.lines[i + 1]))):
            continue
        for j in range(i + 2, sec_end):
            if lay.in_fence[j]:
                break
            row = _content(lay.lines[j])
            if not _TABLE_ROW_RE.match(row):
                break
            first_cell = _strip_inline_emphasis(row.strip().strip("|").split("|", 1)[0])
            if not first_cell:
                continue
            m = _TABLE_CELL_STEP_PREFIX_RE.match(first_cell)
            sid = m.group(1) if m else first_cell
            pairs.append((sid, row))
        break
    return pairs


def _extract_steps_from_numbered_list_with_subsections(
    lay: _Layout, sec_start: int, sec_end: int, sub_level: int
) -> tuple[list[tuple[str, str]], bool]:
    """提取编号列表步骤；带编号小节之间列表编号有重复时，每步编号记为「小节号.序号」。"""
    sub_indices = [
        i for i in sorted(lay.headings) if sec_start <= i < sec_end and lay.headings[i] == sub_level
    ]
    if len(sub_indices) >= 2:
        spans: list[tuple[str | None, list[tuple[str, str]]]] = []
        if sub_indices[0] > sec_start:
            lead_items = _extract_steps_from_numbered_list(lay, sec_start, sub_indices[0])
            if lead_items:
                spans.append((None, lead_items))
        for pos, idx in enumerate(sub_indices):
            title = re.sub(r"^#{2,6}\s+", "", _content(lay.lines[idx])).strip().lstrip("*").strip()
            m = _SUBSECTION_NUMBER_RE.match(title)
            sub_id = m.group(1) if m else None
            stop = sub_indices[pos + 1] if pos + 1 < len(sub_indices) else sec_end
            items = _extract_steps_from_numbered_list(lay, idx + 1, stop)
            spans.append((sub_id, items))

        sub_id_counts: dict[str, int] = {}
        for sub_id, items in spans:
            if sub_id is None or not items:
                continue
            for item_id in {iid for iid, _ in items}:
                sub_id_counts[item_id] = sub_id_counts.get(item_id, 0) + 1

        if any(count >= 2 for count in sub_id_counts.values()):
            pairs: list[tuple[str, str]] = []
            for sub_id, items in spans:
                for item_id, body in items:
                    sid = f"{sub_id}.{item_id}" if sub_id is not None else item_id
                    pairs.append((sid, body))
            return pairs, True

    return _extract_steps_from_numbered_list(lay, sec_start, sec_end), False


def _extract_logical_steps_info(text: str) -> tuple[dict[str, str], bool]:
    _parts, lay, (front_end, *_rest), _status = _split(text)
    section = _find_logical_steps_section(lay, front_end)
    if section is None:
        return {}, False
    sec_start, sec_end, sec_level = section
    sub_pairs, sub_explicit = _extract_steps_from_subheadings(lay, sec_start, sec_end, sec_level + 1)
    if sub_pairs and sub_explicit:
        return _unique_steps(sub_pairs), False
    bold_pairs = _extract_steps_from_bold_headers(lay, sec_start, sec_end)
    if bold_pairs:
        return _unique_steps(bold_pairs), False
    numbered_pairs, uses_subsection_prefix = _extract_steps_from_numbered_list_with_subsections(
        lay, sec_start, sec_end, sec_level + 1
    )
    if numbered_pairs:
        return _unique_steps(numbered_pairs), uses_subsection_prefix
    table_pairs = _extract_steps_from_table(lay, sec_start, sec_end)
    if table_pairs:
        return _unique_steps(table_pairs), False
    if sub_pairs:
        return _unique_steps(sub_pairs), False
    return {}, False


def extract_logical_steps(text: str) -> dict[str, str]:
    """从主计划第 1 部分「逻辑步骤」节提取各步骤原文，返回 ``{步骤编号: 原文}``。

    只在原则快照之前（或第 1 部分结束标记 / 第 2 部分标题之前）找唯一的「逻辑步骤」小节标题，
    不把「第 1 部分：目的、方向、逻辑步骤」这类总标题当成逻辑步骤节。
    逻辑步骤节下有带编号的小节且小节之间编号列表有重复时，每步编号用「小节号.序号」，小节本身不算一步；
    编号不重复时保持原编号。缺失或重复出现「逻辑步骤」节时返回空字典；同一编号重复出现时不计入结果。
    """
    return _extract_logical_steps_info(text)[0]


def uses_subsection_step_ids(text: str) -> bool:
    """主计划第 1 部分「逻辑步骤」节是否按多小节「小节号.序号」编号。"""
    return _extract_logical_steps_info(text)[1]


def logical_step_sha256(text: str, step_id: str) -> str | None:
    """计算主计划第 1 部分「逻辑步骤」节中指定步骤原文的 SHA-256；找不到唯一步骤返回 ``None``。"""
    key = str(step_id or "").strip()
    if not key:
        return None
    step_text = extract_logical_steps(text).get(key)
    if step_text is None:
        return None
    return hashlib.sha256(step_text.encode("utf-8")).hexdigest()
