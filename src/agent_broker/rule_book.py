"""Read the rule library and its check table out of a committed git ref (T7).

Only committed content is read (git show <commit>:rules/…), never the working tree and
never HEAD: the rule repo may sit on an unapproved feature branch while the approved text
still lives on the main branch, and reading the working tree would make unapproved edits
take effect immediately.

The check table (rules/rule_checks.md) says for every rule id in which part it applies,
whether the program checks it or the reviewer does, and whether a violation must be fixed.
Rules the table does not list fall back to the documented default: both parts, checked by
the adversary, and a violation must be fixed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import subprocess
from typing import Literal, Mapping

# Rules live in a rules/ directory inside the rule repo; the table and the action
# dictionary sit next to them.
RULES_DIR = "rules"
TABLE_NAME = "rule_checks.md"
DICTIONARY_NAME = "rule_dictionary.md"
REGISTRY_NAME = "rule_registry.json"

# The table is final only with this exact first line.
APPROVED_STATUS = "状态：使用者已定"

TABLE_HEADER = ("编号", "方案", "第 1 部分", "第 2 部分", "程序查", "审核查", "违反必须改")
SCHEMES = ("triple", "legacy", "两者")
PROGRAM_CHECKS = ("one_page", "no_code_tokens", "snapshot_present")

# Default for rules the table does not list: both parts, adversary checks, must fix.
DEFAULT_SCHEME = "两者"
DEFAULT_PART = True
DEFAULT_PROGRAM_CHECK = "否"
DEFAULT_REVIEWER = True
DEFAULT_MUST_FIX = True

# Main branch first, then the old name; HEAD is never used.
MAIN_REFS = ("refs/heads/main", "refs/heads/master")

MAX_BLOB_BYTES = 4 * 1024 * 1024

_RULE_LINE_RE = re.compile(r"^- 第 ([1-9][0-9]*) 条：(.*)$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")


@dataclass(frozen=True)
class Rule:
    """One numbered rule with its body."""

    id: int
    file: str
    body: str
    body_hash: str


@dataclass(frozen=True)
class TableRow:
    """One line of the check table."""

    id: int
    scheme: str = DEFAULT_SCHEME
    part1: bool = DEFAULT_PART
    part2: bool = DEFAULT_PART
    program_check: str = DEFAULT_PROGRAM_CHECK
    reviewer: bool = DEFAULT_REVIEWER
    must_fix: bool = DEFAULT_MUST_FIX


@dataclass(frozen=True)
class RuleBook:
    """The rules and the table, both read from one commit."""

    commit: str
    ref: str
    rules: Mapping[int, Rule] = field(default_factory=dict)
    table: Mapping[int, TableRow] = field(default_factory=dict)
    files: Mapping[str, str] = field(default_factory=dict)
    table_text: str = ""
    approved: bool = False
    void_ids: frozenset[int] = frozenset()
    problems: tuple[str, ...] = ()

    @property
    def ready_for_triple(self) -> bool:
        """True when the table is final and the rules are numbered."""
        return self.approved and bool(self.rules)


# ---------------------------------------------------------------------------
# git plumbing
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> bytes:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
    )
    if res.returncode != 0:
        detail = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError("git " + " ".join(args) + " 失败：" + detail)
    return res.stdout


def _resolve_ref(repo: Path, ref: str | None) -> tuple[str, str]:
    """Return (ref name, commit) for the branch to read."""
    if ref is None:
        candidates = list(MAIN_REFS)
    else:
        candidates = [ref, f"refs/heads/{ref}", f"refs/remotes/origin/{ref}"]
    for cand in candidates:
        try:
            out = _git(repo, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}")
        except RuntimeError:
            continue
        commit = out.decode("ascii", errors="replace").strip()
        if commit:
            return cand, commit
    wanted = ref if ref is not None else " 或 ".join(MAIN_REFS)
    raise FileNotFoundError(f"规则仓里找不到分支：{wanted}")


def _read_blob(repo: Path, commit: str, path: str) -> str | None:
    try:
        raw = _git(repo, "show", f"{commit}:{path}")
    except RuntimeError:
        return None
    if len(raw) > MAX_BLOB_BYTES:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _list_tree(repo: Path, commit: str, prefix: str) -> list[str]:
    """Paths under prefix/ at this commit (repo relative, prefix/ stripped off)."""
    arg = f"{prefix}/" if prefix else ""
    args = ["ls-tree", "-r", "--name-only", commit]
    if arg:
        args += ["--", arg]
    try:
        out = _git(repo, *args)
    except RuntimeError:
        return []
    paths = []
    for line in out.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        paths.append(line[len(arg):] if arg else line)
    return paths


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------


def parse_numbered_rules(text: str) -> dict[int, str]:
    """Split '- 第 N 条：正文' entries (2-space continuations, fenced blocks kept).

    The body must come out exactly as the other two parsers (the rule dictionary engine
    and the rule repo's own tool) split it, otherwise a quoted rule sentence and the text
    the program checks would not match.
    """
    out: dict[int, str] = {}
    cur_id: int | None = None
    cur_lines: list[str] = []
    fence: str | None = None

    def _flush() -> None:
        nonlocal cur_id, cur_lines
        if cur_id is not None:
            body = "\n".join(cur_lines).strip()
            if body and cur_id not in out:
                out[cur_id] = body
        cur_id = None
        cur_lines = []

    for line in text.splitlines():
        if fence is None:
            m = _RULE_LINE_RE.match(line)
            if m:
                _flush()
                cur_id = int(m.group(1))
                cur_lines = [m.group(2)]
                continue
        fm = _FENCE_RE.match(line)
        if cur_id is not None:
            if fence is not None:
                cur_lines.append(line[2:] if line.startswith("  ") else line)
            elif not line.strip():
                cur_lines.append("")
            elif line.startswith("  "):
                cur_lines.append(line[2:])
            else:
                _flush()
        if fm:
            marker = fm.group(1)
            rest = fm.group(2).strip()
            if fence is None:
                fence = marker[0] * len(marker)
            elif marker[0] == fence[0] and len(marker) >= len(fence) and not rest:
                fence = None
    _flush()
    return out


def _split_row(line: str) -> list[str]:
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    return [cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", text)]


def _is_separator_row(cells: list[str]) -> bool:
    """True for the table's '|---|---|' line, which is not a rule row."""
    return bool(cells) and all(re.fullmatch(r":?-+:?", cell) for cell in cells)


def _yes_no(value: str) -> bool | None:
    if value == "是":
        return True
    if value == "否":
        return False
    return None


def parse_check_table(text: str) -> tuple[dict[int, TableRow], bool, list[str]]:
    """Parse the check table into rows, plus whether it is final and what is wrong."""
    problems: list[str] = []
    rows: dict[int, TableRow] = {}
    lines = text.splitlines()
    approved = bool(lines) and lines[0].rstrip("\r") == APPROVED_STATUS

    header_seen = False
    for no, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = _split_row(line)
        if header_seen and _is_separator_row(cells):
            continue
        at = f"{TABLE_NAME}:{no}"
        if not header_seen:
            header_seen = True
            if tuple(cells) != TABLE_HEADER:
                problems.append(at + "：表头要是 " + " | ".join(TABLE_HEADER))
            continue
        if len(cells) != len(TABLE_HEADER):
            problems.append(at + f"：有 {len(cells)} 列，要 {len(TABLE_HEADER)} 列")
            continue
        if not re.fullmatch(r"[1-9][0-9]*", cells[0]):
            problems.append(at + "：编号写法不对：" + cells[0])
            continue
        rid = int(cells[0])
        if rid in rows:
            problems.append(at + f"：第 {rid} 条重复")
            continue
        scheme, p1, p2, program, reviewer, must_fix = cells[1:]
        if scheme not in SCHEMES:
            problems.append(at + f"：第 {rid} 条的「方案」写了 {scheme}，只能是 " + "、".join(SCHEMES))
            scheme = DEFAULT_SCHEME
        part1 = _yes_no(p1)
        part2 = _yes_no(p2)
        rev = _yes_no(reviewer)
        must = _yes_no(must_fix)
        for title, value, parsed in (
            ("第 1 部分", p1, part1),
            ("第 2 部分", p2, part2),
            ("审核查", reviewer, rev),
            ("违反必须改", must_fix, must),
        ):
            if parsed is None:
                problems.append(at + f"：第 {rid} 条的「{title}」写了 {value}，只能是 是 或 否")
        if program != DEFAULT_PROGRAM_CHECK and program not in PROGRAM_CHECKS:
            problems.append(
                at + f"：第 {rid} 条的「程序查」写了 {program}，程序不认识这个检查名，按「审核查」处理"
            )
        rows[rid] = TableRow(
            id=rid,
            scheme=scheme,
            part1=bool(part1),
            part2=bool(part2),
            program_check=program,
            reviewer=bool(rev),
            must_fix=bool(must),
        )
    if not header_seen:
        problems.append(TABLE_NAME + "：没有表")
    return rows, approved, problems


def _parse_registry(text: str) -> tuple[frozenset[int], list[str]]:
    """Void rule ids from the numbering registry."""
    problems: list[str] = []
    try:
        data = json.loads(text)
    except ValueError:
        return frozenset(), [REGISTRY_NAME + "：不是合法的 JSON，编号记录没读到"]
    if not isinstance(data, dict):
        return frozenset(), [REGISTRY_NAME + "：编号记录格式不对"]
    rules = data.get("rules")
    if not isinstance(rules, dict):
        return frozenset(), []
    void: set[int] = set()
    for key, rec in rules.items():
        if not isinstance(key, str) or not key.isdigit() or not isinstance(rec, dict):
            continue
        if rec.get("status") == "void":
            void.add(int(key))
    return frozenset(void), problems


# ---------------------------------------------------------------------------
# loading
# ---------------------------------------------------------------------------


def load_rule_book(rules_repo: Path, ref: str | None = None) -> RuleBook:
    """Read the rules and the check table from one commit of the rule repo."""
    repo = Path(rules_repo)
    if not repo.is_dir():
        raise FileNotFoundError(f"规则仓目录不存在：{repo}")
    resolved_ref, commit = _resolve_ref(repo, ref)

    prefix = ""
    tree = _list_tree(repo, commit, "")
    if any(path.startswith(RULES_DIR + "/") for path in tree):
        prefix = RULES_DIR

    problems: list[str] = []
    files: dict[str, str] = {}
    rules: dict[int, Rule] = {}
    for path in _list_tree(repo, commit, prefix):
        name = path.rsplit("/", 1)[-1]
        if not name.endswith(".md") or name in (TABLE_NAME, DICTIONARY_NAME):
            continue
        full = f"{prefix}/{path}" if prefix else path
        text = _read_blob(repo, commit, full)
        if text is None:
            problems.append(f"{full}：读不出来")
            continue
        files[full] = text
        for rid, body in parse_numbered_rules(text).items():
            if rid in rules:
                problems.append(f"第 {rid} 条在 {rules[rid].file} 和 {name} 里重复")
                continue
            rules[rid] = Rule(
                id=rid,
                file=name,
                body=body,
                body_hash=hashlib.sha256(body.encode("utf-8")).hexdigest(),
            )

    table_path = f"{prefix}/{TABLE_NAME}" if prefix else TABLE_NAME
    table_text = _read_blob(repo, commit, table_path) or ""
    if not table_text:
        problems.append(f"{table_path}：规则仓里没有这张表")
    rows, approved, table_problems = parse_check_table(table_text)
    problems.extend(table_problems)

    registry_path = f"{prefix}/{REGISTRY_NAME}" if prefix else REGISTRY_NAME
    registry_text = _read_blob(repo, commit, registry_path)
    void_ids: frozenset[int] = frozenset()
    if registry_text:
        void_ids, registry_problems = _parse_registry(registry_text)
        problems.extend(registry_problems)
    for vid in void_ids:
        rules.pop(vid, None)

    return RuleBook(
        commit=commit,
        ref=resolved_ref,
        rules=rules,
        table=rows,
        files=files,
        table_text=table_text,
        approved=approved,
        void_ids=void_ids,
        problems=tuple(problems),
    )


def incomplete_reason(book: RuleBook) -> str:
    """What could not be read when only part of the rule repo was; empty when the book is complete."""
    if not book.problems:
        return ""
    return "规则库有读不出来的部分：" + "；".join(book.problems)


def rules_repo_from_dictionary_path(dictionary_path: Path) -> Path | None:
    """Rule repo root, derived from the configured shared rule dictionary path.

    The shared dictionary lives inside the rule repo (rules/…), so the nearest git root
    above it is the rule repo. Returns None when there is no git root above the path.
    """
    path = Path(dictionary_path)
    start = path.parent if path.suffix else path
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


# ---------------------------------------------------------------------------
# picking rules
# ---------------------------------------------------------------------------


def table_row_for(book: RuleBook, rule_id: int) -> TableRow:
    """The table row for a rule; rules the table does not list get the default row."""
    row = book.table.get(rule_id)
    if row is not None:
        return row
    return TableRow(id=rule_id)


def rules_for(
    book: RuleBook,
    part: int,
    checker: Literal["program", "adversary"],
    *,
    scheme: str | None = None,
) -> list[Rule]:
    """Rules to check in one part, for the program or for the adversary.

    part: 1 for the first part of a plan, 2 for the second.
    checker: "program" for the checks the program runs, "adversary" for the rules the
        reviewer answers one by one.
    scheme: when given, only rules whose 方案 column equals this scheme or 两者 are used.
    """
    if part not in (1, 2):
        raise ValueError("part 只能是 1 或 2")
    if checker not in ("program", "adversary"):
        raise ValueError("checker 只能是 program 或 adversary")
    out: list[Rule] = []
    for rid in sorted(book.rules):
        rule = book.rules[rid]
        row = table_row_for(book, rid)
        if not (row.part1 if part == 1 else row.part2):
            continue
        if scheme is not None and row.scheme not in (scheme, DEFAULT_SCHEME):
            continue
        program_known = row.program_check in PROGRAM_CHECKS
        if checker == "program":
            if not program_known:
                continue
        else:
            # A program check the program does not know falls back to the reviewer.
            unknown_check = row.program_check != DEFAULT_PROGRAM_CHECK and not program_known
            if not (row.reviewer or unknown_check):
                continue
        out.append(rule)
    return out


def must_fix_rule_ids(book: RuleBook) -> frozenset[int]:
    """Rule ids whose violation has to be fixed (unlisted rules count as must fix)."""
    return frozenset(rid for rid in book.rules if table_row_for(book, rid).must_fix)


def export_copy(book: RuleBook, dest: Path) -> None:
    """Write the rules and the table of this commit into dest, byte for byte."""
    target = Path(dest)
    target.mkdir(parents=True, exist_ok=True)
    for path, text in book.files.items():
        out = target / path.rsplit("/", 1)[-1]
        with open(out, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
    if book.table_text:
        with open(target / TABLE_NAME, "w", encoding="utf-8", newline="") as fh:
            fh.write(book.table_text)
