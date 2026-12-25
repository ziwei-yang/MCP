"""Repo-agnostic rule dictionary engine (pure functions, stdlib + ``agent_broker.principles``).

A repository opts in by placing an action index marker in one of its entry files
(``AGENTS.md`` / ``CLAUDE.md``)::

    <!-- rule-dict:index:start src="<path relative to the entry file>" -->
    <!-- rule-dict:index:end -->

The referenced dictionary Markdown carries the action index, the per-action
entries, and an optional JSON config block::

    <!-- rule-dict:index:start --> ... <!-- rule-dict:index:end -->
    <!-- rule-dict:entry id="x" triggers="a,b" roles="r1,r2" block_first="true" attach_tldr="false" -->
    ...entry body...
    <!-- rule-dict:entry:end -->
    <!-- rule-dict:config:start -->
    ```json
    {"version": 1, ...}
    ```
    <!-- rule-dict:config:end -->

Markers inside fenced code blocks are ignored. Which actions map to which
entries, which roles receive which entries, and which shell commands are
rejected all live in the dictionary itself; this module only provides the
generic parsing / matching vocabulary. Every function fails closed to
``None`` / ``[]`` / ``False`` so callers can stay quiet on any error.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import time
from typing import Any, Collection

from agent_broker.principles import (
    MAX_SCAN_FILE_BYTES,
    _allocate_fair_budgets,
    _read_text_bounded,
    discover_entry_files,
    discover_referenced_principle_cards,
    truncate_utf8,
)


BLOCKABLE_TRIGGERS = frozenset({"edit_code", "dispatch_subagent", "git_commit_push", "ask_user"})
BUILTIN_TRIGGERS = frozenset({"edit_code", "dispatch_subagent", "stop_after_edit", "compact_resume", "ask_user"})
MAX_DICT_BYTES = MAX_SCAN_FILE_BYTES
MAX_REGISTRY_BYTES = 1024 * 1024  # 1 MiB safety limit for rule_registry.json
# Hook reminder caps: bytes and characters are both enforced (the host truncates
# each of them). MAX_INDEX_BYTES is the separate cap of the action index.
MAX_REMINDER_BYTES = 20480
MAX_REMINDER_CHARS = 9500
MAX_INDEX_BYTES = 4096
MAX_ENTRY_BYTES = 2048
MAX_TLDR_BYTES = 1600
MAX_NOTE_BYTES = 512
# Room each entry must keep in the reminder so the TL;DR does not crowd the bodies out.
TLDR_MIN_ROOM_PER_ENTRY = 128
MAX_SHOWN_KEYS = 64
DEFAULT_FRESH_CALLS = 50

_ID_RE = re.compile(r"^[a-z0-9_]{1,40}$")
_FENCED_BLOCK_RE = re.compile(r"(?ms)^[ \t]*(```|~~~).*?^[ \t]*\1[ \t]*$")
_MARKER_RE = re.compile(r"<!--\s*rule-dict:([a-z_]+(?::[a-z_]+)*)(.*?)-->", re.S)
_ATTR_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"([^"]*)"')
_CONFIG_FENCE_RE = re.compile(r"(?s)(```|~~~)[^\n]*\n(.*?)\n[ \t]*\1")
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

_RULE_LINE_RE = re.compile(r"^- 第 ([1-9][0-9]*) 条：(.*)$")
_RULE_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_REF_NUMS = r"[0-9]+(?:\s*(?:(?:条\s*)?(?:[至到]|[-–—~～])|[、,，和与及])\s*(?:第\s*)?[0-9]+)*"
_RULE_REF_RE = re.compile(rf"第\s*({_REF_NUMS})\s*条")
_REF_SPLIT_LIST_RE = re.compile(r"[、,，和与及]")
_REF_SPLIT_RANGE_RE = re.compile(r"[-–—~～至到]")
_REF_STRIP_RE = re.compile(r"[\s第条]")
_POS_INT_STR_RE = re.compile(r"^[1-9][0-9]*$")
_MAX_RANGE_SPAN = 1000
_SKIP_RULE_MD_FILES = frozenset({"rule_dictionary.md", "rule_checks.md"})
_REGISTRY_FILENAME = "rule_registry.json"

# Sentinels used while splitting commands to remember which characters were unquoted.
_HD = "\x01"  # heredoc placeholder delimiter
_AMP = "\x02"  # '&' that belongs to a redirection operator (>&, <&, &>)
_GT = "\x03"  # unquoted '>'
_LT = "\x04"  # unquoted '<'
_PIPE = "\x05"  # '|' that belongs to a '>|' redirection
_HEREDOC_TOKEN_RE = re.compile(r"^\x01(\d+)\x01$")
_REDIR_OP_RE = re.compile(r"^(?:\d+|\x02)?[\x03\x04]+[\x02\x05]?")
_RESTORE = str.maketrans({_AMP: "&", _GT: ">", _LT: "<", _PIPE: "|"})
_WORD_BREAK = " \t\n;&|()"


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    id: str
    triggers: tuple[str, ...]
    roles: tuple[str, ...]
    block_first: bool
    attach_tldr: bool
    body: str


@dataclass(frozen=True, eq=False)
class CommandRule:
    id: str
    entry: str
    trigger: str
    program: tuple[str, ...]
    subcommand: tuple[str, ...]
    opts_with_value: frozenset[str]
    short_flag: str
    long_flags: frozenset[str]
    operands_must_match: re.Pattern[str] | None
    arg_line_regex: re.Pattern[str] | None
    rule: int | None = None  # rule number this command violates (deny rules only)


@dataclass(frozen=True, eq=False)
class Config:
    version: int
    fresh_calls: int
    notes: dict[str, str]
    code_exts: frozenset[str]
    code_names: frozenset[str]
    config_exts: frozenset[str]
    draft_dirs: frozenset[str]
    wrappers: dict[str, tuple[str, ...]]
    command_triggers: tuple[CommandRule, ...]
    deny: tuple[CommandRule, ...]


@dataclass(frozen=True, eq=False)
class RuleDict:
    path: Path
    workspace_root: Path
    origin_root: Path | None
    index: str | None
    entries: tuple[Entry, ...]
    config: Config | None
    entry_files: tuple[tuple[Path, Path], ...] = ()

    def entries_for_trigger(self, trigger: str) -> list[Entry]:
        return [e for e in self.entries if trigger in e.triggers]

    def entries_for_role(self, role: str) -> list[Entry]:
        return [e for e in self.entries if role in e.roles]

    def entry(self, entry_id: str) -> Entry | None:
        for e in self.entries:
            if e.id == entry_id:
                return e
        return None

    @property
    def fresh_calls(self) -> int:
        return self.config.fresh_calls if self.config is not None else DEFAULT_FRESH_CALLS

    def note(self, key: str) -> str:
        if self.config is None:
            return ""
        return self.config.notes.get(key, "")

    def source_label(self) -> str:
        for base in (self.workspace_root, self.origin_root):
            if base is None:
                continue
            try:
                rel = self.path.relative_to(base.resolve())
            except ValueError:
                continue
            if len(rel.parts) >= 2:
                return rel.as_posix()
        parts = self.path.parts
        return "/".join(parts[-2:]) if len(parts) >= 2 else self.path.name


@dataclass(frozen=True)
class Segment:
    argv: tuple[str, ...]
    heredocs: tuple[str, ...] = ()
    raw: tuple[str, ...] = field(default=(), compare=False, repr=False)


# ---------------------------------------------------------------------------
# Markdown parsing
# ---------------------------------------------------------------------------


def _fence_spans(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _FENCED_BLOCK_RE.finditer(text)]


def _in_spans(pos: int, spans: list[tuple[int, int]]) -> bool:
    return any(s <= pos < e for s, e in spans)


def _iter_markers(text: str) -> list[tuple[str, str, int, int]]:
    spans = _fence_spans(text)
    out: list[tuple[str, str, int, int]] = []
    for m in _MARKER_RE.finditer(text):
        if _in_spans(m.start(), spans):
            continue
        out.append((m.group(1), m.group(2), m.start(), m.end()))
    return out


def _split_csv(raw: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in raw.split(",") if p.strip())


def _parse_entry(attrs_raw: str, body: str) -> Entry | None:
    attrs = dict(_ATTR_RE.findall(attrs_raw))
    eid = attrs.get("id", "")
    if not _ID_RE.match(eid):
        return None
    return Entry(
        id=eid,
        triggers=_split_csv(attrs.get("triggers", "")),
        roles=_split_csv(attrs.get("roles", "")),
        block_first=attrs.get("block_first", "false").strip().lower() == "true",
        attach_tldr=attrs.get("attach_tldr", "false").strip().lower() == "true",
        body=body.strip(),
    )


def find_index_src(text: str) -> str | None:
    """Return the ``src`` of the first unfenced ``rule-dict:index:start`` marker, if any."""
    for kind, rest, _, _ in _iter_markers(text):
        if kind == "index:start":
            attrs = dict(_ATTR_RE.findall(rest))
            src = attrs.get("src", "").strip()
            if src:
                return src
    return None


def _str_list(obj: Any, *, lower: bool = False) -> tuple[str, ...]:
    if obj is None:
        return ()
    if not isinstance(obj, list) or not all(isinstance(x, str) for x in obj):
        raise ValueError("expected list of strings")
    return tuple(x.lower() for x in obj) if lower else tuple(obj)


def _parse_rule(obj: Any, *, kind: str) -> CommandRule:
    if not isinstance(obj, dict):
        raise ValueError("rule must be an object")
    program = _str_list(obj.get("program"))
    if not program:
        raise ValueError("rule.program required")
    rid = obj.get("id", "")
    entry = obj.get("entry", "")
    trigger = obj.get("trigger", "")
    if not isinstance(rid, str) or not isinstance(entry, str) or not isinstance(trigger, str):
        raise ValueError("rule id/entry/trigger must be strings")
    if kind == "deny" and (not rid or not entry):
        raise ValueError("deny rule needs id and entry")
    if kind == "trigger" and not trigger:
        raise ValueError("command trigger needs trigger")
    short_flag = obj.get("short_flag", "")
    if not isinstance(short_flag, str) or len(short_flag) > 1:
        raise ValueError("short_flag must be one character")
    # The violated rule number is optional; a malformed value is ignored instead of
    # invalidating the whole config (that would silently disable the deny rules).
    violated = obj.get("rule")
    rule_no = violated if (type(violated) is int and violated > 0) else None
    omm = obj.get("operands_must_match")
    alr = obj.get("arg_line_regex")
    if omm is not None and not isinstance(omm, str):
        raise ValueError("operands_must_match must be a string")
    if alr is not None and not isinstance(alr, str):
        raise ValueError("arg_line_regex must be a string")
    return CommandRule(
        id=rid or trigger,
        entry=entry,
        trigger=trigger,
        program=program,
        subcommand=_str_list(obj.get("subcommand")),
        opts_with_value=frozenset(_str_list(obj.get("opts_with_value"))),
        short_flag=short_flag,
        long_flags=frozenset(_str_list(obj.get("long_flags"))),
        operands_must_match=re.compile(omm) if omm is not None else None,
        arg_line_regex=re.compile(alr, re.M) if alr is not None else None,
        rule=rule_no,
    )


def parse_config(raw: str) -> Config | None:
    """Parse the dictionary JSON config; any structural problem yields ``None``."""
    try:
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            return None
        version = obj.get("version")
        if type(version) is not int or version != 1:
            return None
        fresh = obj.get("fresh_calls", DEFAULT_FRESH_CALLS)
        if type(fresh) is not int or fresh <= 0:
            return None
        notes = obj.get("notes", {})
        if not isinstance(notes, dict) or not all(isinstance(v, str) for v in notes.values()):
            return None
        ec = obj.get("edit_code", {})
        if not isinstance(ec, dict):
            return None
        wrappers_raw = obj.get("wrappers", {})
        if not isinstance(wrappers_raw, dict):
            return None
        wrappers = {str(k): _str_list(v) for k, v in wrappers_raw.items()}
        ct_raw = obj.get("command_triggers", [])
        deny_raw = obj.get("deny", [])
        if not isinstance(ct_raw, list) or not isinstance(deny_raw, list):
            return None
        return Config(
            version=1,
            fresh_calls=fresh,
            notes={str(k): v for k, v in notes.items()},
            code_exts=frozenset(_str_list(ec.get("code_exts"), lower=True)),
            code_names=frozenset(_str_list(ec.get("code_names"))),
            config_exts=frozenset(_str_list(ec.get("config_exts"), lower=True)),
            draft_dirs=frozenset(_str_list(ec.get("draft_dirs"))),
            wrappers=wrappers,
            command_triggers=tuple(_parse_rule(r, kind="trigger") for r in ct_raw),
            deny=tuple(_parse_rule(r, kind="deny") for r in deny_raw),
        )
    except (ValueError, TypeError, re.error):
        return None


def parse_dictionary(text: str) -> tuple[str | None, tuple[Entry, ...], Config | None]:
    """Parse ``(index, entries, config)`` from dictionary Markdown text."""
    index: str | None = None
    entries: list[Entry] = []
    seen_ids: set[str] = set()
    config: Config | None = None

    index_start: int | None = None
    entry_open: tuple[str, int] | None = None
    config_start: int | None = None
    for kind, rest, start, end in _iter_markers(text):
        if kind == "index:start" and index is None:
            index_start = end
        elif kind == "index:end" and index_start is not None and index is None:
            index = text[index_start:start].strip() or None
            index_start = None
        elif kind == "entry":
            entry_open = (rest, end)
        elif kind == "entry:end" and entry_open is not None:
            ent = _parse_entry(entry_open[0], text[entry_open[1]:start])
            entry_open = None
            if ent is not None and ent.id not in seen_ids:
                seen_ids.add(ent.id)
                entries.append(ent)
        elif kind == "config:start" and config is None:
            config_start = end
        elif kind == "config:end" and config_start is not None and config is None:
            inner = text[config_start:start]
            m = _CONFIG_FENCE_RE.search(inner)
            config = parse_config(m.group(2) if m else inner)
            config_start = None
    return index, tuple(entries), config


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def _nearest_existing_dir(p: Path) -> Path | None:
    cur = p
    while True:
        if cur.is_dir():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def load_dictionary_file(
    path: Path,
    *,
    workspace_root: Path | None = None,
    origin_root: Path | None = None,
    entry_files: tuple[tuple[Path, Path], ...] | list[tuple[Path, Path]] = (),
) -> RuleDict | None:
    """Parse the dictionary at ``path``; derives the workspace from ``path`` when not given."""
    try:
        p = Path(path)
        text = _read_text_bounded(p, MAX_DICT_BYTES)
        if text is None:
            return None
        if workspace_root is None:
            workspace_root, origin_root, found = discover_entry_files(p.parent)
            entry_files = tuple(found)
        index, entries, config = parse_dictionary(text)
        return RuleDict(
            path=p.resolve(),
            workspace_root=Path(workspace_root).resolve(),
            origin_root=Path(origin_root).resolve() if origin_root is not None else None,
            index=index,
            entries=entries,
            config=config,
            entry_files=tuple(entry_files),
        )
    except Exception:
        return None


def _entry_file_in(d: Path) -> Path | None:
    for name in ("AGENTS.md", "CLAUDE.md"):
        cand = d / name
        if cand.is_file():
            return cand
    return None


def load_dictionary_for(start_dir: Path, repo_root: Path | None = None) -> RuleDict | None:
    """Find the dictionary referenced by the nearest entry-file index marker (root to leaf).

    Inside a linked worktree, a missing marker or dictionary falls back read-only
    to the same relative location under ``origin_root``; ``workspace_root``
    always stays the current worktree.
    """
    try:
        start = _nearest_existing_dir(Path(start_dir))
        if start is None:
            return None
        rr = Path(repo_root) if repo_root is not None else None
        ws, origin, entries = discover_entry_files(start, repo_root=rr)
        ws = ws.resolve()
        linked_origin = origin.resolve() if origin is not None and origin.resolve() != ws else None

        def _resolve_src(entry_dir: Path, src: str) -> Path | None:
            if os.path.isabs(src):
                return None
            cand = (entry_dir / src).resolve()
            if cand.is_file():
                return cand
            if linked_origin is not None:
                try:
                    rel_dir = entry_dir.resolve().relative_to(ws)
                except ValueError:
                    return None
                oc = (linked_origin / rel_dir / src).resolve()
                if oc.is_file():
                    return oc
            return None

        dict_path: Path | None = None
        for entry_dir, entry_path in entries:
            text = _read_text_bounded(entry_path)
            src = find_index_src(text) if text else None
            if src:
                dict_path = _resolve_src(entry_dir, src)
                if dict_path is not None:
                    break

        if dict_path is None and linked_origin is not None:
            try:
                rel = start.resolve().relative_to(ws)
            except ValueError:
                rel = Path(".")
            dirs = [linked_origin]
            for part in rel.parts:
                dirs.append(dirs[-1] / part)
            for od in dirs:
                ef = _entry_file_in(od)
                if ef is None:
                    continue
                text = _read_text_bounded(ef)
                src = find_index_src(text) if text else None
                if src and not os.path.isabs(src):
                    cand = (od / src).resolve()
                    if cand.is_file():
                        dict_path = cand
                        break

        if dict_path is None:
            return None
        return load_dictionary_file(dict_path, workspace_root=ws, origin_root=origin, entry_files=tuple(entries))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Edit classification
# ---------------------------------------------------------------------------


def _resolve_loose(p: Path) -> Path:
    norm = Path(os.path.normpath(str(p)))
    base = _nearest_existing_dir(norm if not norm.exists() or norm.is_dir() else norm.parent)
    if base is None:
        return norm
    try:
        tail = norm.relative_to(base)
    except ValueError:
        return norm
    return base.resolve() / tail


def has_usable_code_classifier(d: RuleDict | None) -> bool:
    """Return True when ``d`` has a parsed config with at least one code/config classification rule."""
    if d is None or d.config is None:
        return False
    cfg = d.config
    return bool(cfg.code_exts or cfg.code_names or cfg.config_exts)


def load_dictionary_for_apply(
    repo_root: Path,
    shared_dict_path: str | Path | None = None,
) -> tuple[RuleDict | None, str | None, str]:
    """Load the code-classification dictionary for an apply target repo.

    Resolution order:
    1. Target repo's own rule dictionary via ``load_dictionary_for(repo_root, repo_root=repo_root)``.
    2. Fallback to ``shared_dict_path`` via ``load_dictionary_file(..., workspace_root=repo_root)``.
    Returns ``(rule_dict, source, error_detail)`` where ``source`` is ``"target_repo"`` or ``"shared_config"``.
    """
    resolved_root = Path(repo_root).resolve()
    local_dict = load_dictionary_for(resolved_root, repo_root=resolved_root)
    if has_usable_code_classifier(local_dict):
        return local_dict, "target_repo", ""

    if local_dict is None:
        local_note = f"target repo {resolved_root} has no rule dictionary"
    else:
        local_note = f"target repo dictionary at {local_dict.path} has no usable edit_code classification config"

    if shared_dict_path is None or not str(shared_dict_path).strip():
        return (
            None,
            None,
            f"{local_note}, and shared rule dictionary path is not configured "
            "(set via `agent-broker plan-gate enable --shared-dict <path>`)",
        )

    sp = Path(str(shared_dict_path).strip()).expanduser()
    shared_dict = load_dictionary_file(sp, workspace_root=resolved_root)
    if has_usable_code_classifier(shared_dict):
        return shared_dict, "shared_config", ""

    return (
        None,
        None,
        f"{local_note}, and shared dictionary at {sp} is unreadable or has no usable edit_code classification config",
    )


def _classify_rel_parts(cfg: Config, rel: Path) -> bool:
    if not rel.parts:
        return False
    name = rel.name
    ext = Path(name).suffix.lower()
    if name in cfg.code_names or (ext and ext in cfg.code_exts):
        return True
    if ext and ext in cfg.config_exts:
        return not (len(rel.parts) > 1 and rel.parts[0] in cfg.draft_dirs)
    return False


def classify_rel_path(d: RuleDict, rel_path: str | Path) -> bool:
    """Return ``True`` when repo-relative ``rel_path`` counts as code/non-draft config (covers adds & deletes)."""
    try:
        cfg = d.config
        if cfg is None:
            return False
        raw = str(rel_path).strip()
        if not raw or os.path.isabs(raw):
            return False
        rel = Path(os.path.normpath(raw))
        if not rel.parts or rel.parts == (".",) or ".." in rel.parts:
            return False
        return _classify_rel_parts(cfg, rel)
    except Exception:
        return False


def classify_edit_path(d: RuleDict, abs_path: Path | str) -> bool:
    """Return ``True`` when editing ``abs_path`` counts as editing code or scripts."""
    try:
        cfg = d.config
        if cfg is None:
            return False
        p = Path(abs_path)
        if not p.is_absolute():
            return False
        rp = _resolve_loose(p)
        try:
            rel = rp.relative_to(d.workspace_root)
        except ValueError:
            return False
        return _classify_rel_parts(cfg, rel)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Command splitting & matching
# ---------------------------------------------------------------------------


def _preprocess(cmd: str) -> tuple[str, list[str]] | None:
    """Quote-aware pass: strip comments, mark redirections, extract heredocs, newline -> ';'."""
    out: list[str] = []
    heredocs: list[str] = []
    pending: list[tuple[int, str, bool]] = []
    quote: str | None = None
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if quote == "'":
            out.append(c)
            if c == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if c == "\\" and i + 1 < n:
                out.append(cmd[i : i + 2])
                i += 2
                continue
            out.append(c)
            if c == '"':
                quote = None
            i += 1
            continue
        if c == "\\":
            if i + 1 < n and cmd[i + 1] == "\n":
                out.append(" ")
                i += 2
                continue
            out.append(cmd[i : i + 2])
            i += 2
            continue
        if c in "'\"":
            quote = c
            out.append(c)
            i += 1
            continue
        if c == "#" and (i == 0 or cmd[i - 1] in _WORD_BREAK):
            nl = cmd.find("\n", i)
            i = n if nl < 0 else nl
            continue
        if c == "<" and cmd.startswith("<<", i) and not cmd.startswith("<<<", i):
            j = i + 2
            strip_tabs = j < n and cmd[j] == "-"
            if strip_tabs:
                j += 1
            while j < n and cmd[j] in " \t":
                j += 1
            if j < n and cmd[j] in "'\"":
                k = cmd.find(cmd[j], j + 1)
                if k < 0:
                    return None
                word = cmd[j + 1 : k]
                j = k + 1
            else:
                k = j
                while k < n and cmd[k] not in " \t\n;&|<>()":
                    k += 1
                word = cmd[j:k].replace("\\", "").replace("'", "").replace('"', "")
                j = k
            if not word:
                return None
            idx = len(heredocs)
            heredocs.append("")
            pending.append((idx, word, strip_tabs))
            out.append(f" {_HD}{idx}{_HD} ")
            i = j
            continue
        if c == "\n":
            out.append(";")
            i += 1
            if pending:
                for idx, word, strip_tabs in pending:
                    lines: list[str] = []
                    while i < n:
                        nl = cmd.find("\n", i)
                        line = cmd[i:] if nl < 0 else cmd[i:nl]
                        i = n if nl < 0 else nl + 1
                        cmp_line = line.lstrip("\t") if strip_tabs else line
                        if cmp_line == word:
                            break
                        lines.append(cmp_line)
                    heredocs[idx] = "\n".join(lines)
                pending = []
            continue
        if c == ">":
            out.append(_GT)
            if i + 1 < n and cmd[i + 1] == "|":
                out.append(_PIPE)
                i += 2
                continue
            i += 1
            continue
        if c == "<":
            out.append(_LT)
            i += 1
            continue
        if c == "&":
            prev = out[-1][-1:] if out else ""
            nxt = cmd[i + 1] if i + 1 < n else ""
            out.append(_AMP if prev in (_GT, _LT) or nxt == ">" else "&")
            i += 1
            continue
        out.append(c)
        i += 1
    if quote is not None:
        return None
    return "".join(out), heredocs


def split_command(cmd: str) -> list[Segment]:
    """Split a shell command line into simple-command segments (``[]`` on any error)."""
    try:
        if not isinstance(cmd, str) or not cmd.strip():
            return []
        pre = _preprocess(cmd)
        if pre is None:
            return []
        text, heredocs = pre
        lex = shlex.shlex(text, posix=True, punctuation_chars=";&|")
        lex.whitespace_split = True
        lex.commenters = ""
        tokens = list(lex)
    except Exception:
        return []

    segments: list[Segment] = []
    raw: list[str] = []
    docs: list[str] = []

    def _flush() -> None:
        if raw or docs:
            segments.append(
                Segment(argv=tuple(t.translate(_RESTORE) for t in raw), heredocs=tuple(docs), raw=tuple(raw))
            )

    for tok in tokens:
        if tok and all(ch in ";&|" for ch in tok):
            _flush()
            raw, docs = [], []
            continue
        m = _HEREDOC_TOKEN_RE.match(tok)
        if m:
            idx = int(m.group(1))
            if 0 <= idx < len(heredocs):
                docs.append(heredocs[idx])
            continue
        raw.append(tok)
    _flush()
    return [s for s in segments if s.argv]


def _strip_redirections(tokens: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        pos = min((p for p in (tok.find(_GT), tok.find(_LT)) if p >= 0), default=-1)
        if pos < 0:
            out.append(tok)
            continue
        prefix = tok[:pos]
        if prefix and not (prefix.isdigit() or prefix == _AMP):
            out.append(prefix)
            op_src = tok[pos:]
        else:
            op_src = tok
        m = _REDIR_OP_RE.match(op_src)
        remainder = op_src[m.end():] if m else ""
        if not remainder:
            skip_next = True
    return out


def normalize_segment(seg: Segment, wrappers: dict[str, tuple[str, ...]] | None = None) -> tuple[str, tuple[str, ...]]:
    """Return ``(program_basename, args)`` after stripping assignments, wrappers, redirections."""
    wr = wrappers or {}
    toks = [t.translate(_RESTORE) for t in _strip_redirections(seg.raw or seg.argv)]
    i = 0
    while i < len(toks):
        if _ASSIGN_RE.match(toks[i]):
            i += 1
            continue
        name = os.path.basename(toks[i])
        if name in wr:
            opts = wr[name]
            i += 1
            while i < len(toks) and toks[i].startswith("-") and toks[i] != "-":
                t = toks[i]
                i += 1
                if t == "--":
                    break
                if t in opts:
                    i += 1
            continue
        break
    if i >= len(toks):
        return "", ()
    return os.path.basename(toks[i]), tuple(toks[i + 1 :])


def _subcommand(args: tuple[str, ...], opts_with_value: frozenset[str]) -> str | None:
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            return args[i + 1] if i + 1 < len(args) else None
        if a.startswith("-") and a != "-":
            i += 2 if a in opts_with_value else 1
            continue
        return a
    return None


def _operands(args: tuple[str, ...]) -> list[str]:
    ops: list[str] = []
    after_dd = False
    for a in args:
        if after_dd:
            ops.append(a)
        elif a == "--":
            after_dd = True
        elif not a.startswith("-"):
            ops.append(a)
    return ops


def rule_matches(rule: CommandRule, program: str, args: tuple[str, ...], heredocs: tuple[str, ...] = ()) -> bool:
    if not program or program not in rule.program:
        return False
    if rule.subcommand and _subcommand(args, rule.opts_with_value) not in rule.subcommand:
        return False
    if rule.short_flag or rule.long_flags:
        flag_hit = False
        for a in args:
            if a in rule.long_flags:
                flag_hit = True
                break
            if rule.short_flag and a.startswith("-") and not a.startswith("--") and rule.short_flag in a[1:]:
                flag_hit = True
                break
        if not flag_hit:
            return False
    if rule.operands_must_match is not None:
        ops = _operands(args)
        if not ops or all(rule.operands_must_match.match(o) for o in ops):
            return False
    if rule.arg_line_regex is not None:
        if not any(rule.arg_line_regex.search(t) for t in (*args, *heredocs)):
            return False
    return True


def _iter_normalized(d: RuleDict, cmd: str) -> list[tuple[str, tuple[str, ...], tuple[str, ...]]]:
    wrappers = d.config.wrappers if d.config is not None else {}
    out = []
    for seg in split_command(cmd):
        program, args = normalize_segment(seg, wrappers)
        if program:
            out.append((program, args, seg.heredocs))
    return out


def match_deny_segment(d: RuleDict, cmd: str) -> tuple[CommandRule, str] | None:
    """Return ``(rule, program)`` for the first rejected segment, else ``None``."""
    if d.config is None or not d.config.deny:
        return None
    for program, args, docs in _iter_normalized(d, cmd):
        for rule in d.config.deny:
            if rule_matches(rule, program, args, docs):
                return rule, program
    return None


def match_deny(d: RuleDict, cmd: str) -> CommandRule | None:
    hit = match_deny_segment(d, cmd)
    return hit[0] if hit else None


def match_command_trigger(d: RuleDict, cmd: str) -> str | None:
    if d.config is None or not d.config.command_triggers:
        return None
    for program, args, docs in _iter_normalized(d, cmd):
        for rule in d.config.command_triggers:
            if rule_matches(rule, program, args, docs):
                return rule.trigger
    return None


def first_program(cmd: str, wrappers: dict[str, tuple[str, ...]] | None = None) -> str:
    for seg in split_command(cmd):
        program, _ = normalize_segment(seg, wrappers)
        if program:
            return program
    return ""


def is_broker_apply(cmd: str, wrappers: dict[str, tuple[str, ...]] | None = None) -> bool:
    """``True`` when any segment runs ``agent-broker apply`` (accepting a subagent result)."""
    for seg in split_command(cmd):
        program, args = normalize_segment(seg, wrappers)
        if program == "agent-broker" and _subcommand(args, frozenset()) == "apply":
            return True
    return False


# ---------------------------------------------------------------------------
# Freshness bookkeeping (pure functions over a session dict)
# ---------------------------------------------------------------------------


def shown_key(d: RuleDict, entry_id: str) -> str:
    digest = hashlib.sha256(str(d.path).encode("utf-8", errors="replace")).hexdigest()[:8]
    return f"{digest}:{entry_id}"


def stale_entries(sess: dict[str, Any], d: RuleDict, entries: list[Entry], count: int) -> list[Entry]:
    shown = sess.get("shown")
    if not isinstance(shown, dict):
        shown = {}
    fresh = d.fresh_calls
    out: list[Entry] = []
    for e in entries:
        at = shown.get(shown_key(d, e.id))
        if isinstance(at, int) and not isinstance(at, bool) and count - at < fresh:
            continue
        out.append(e)
    return out


def mark_shown(sess: dict[str, Any], d: RuleDict, entries: list[Entry], count: int) -> None:
    shown = sess.get("shown")
    if not isinstance(shown, dict):
        shown = {}
    for e in entries:
        k = shown_key(d, e.id)
        shown.pop(k, None)
        shown[k] = count
    if len(shown) > MAX_SHOWN_KEYS:
        ordered = sorted(shown.items(), key=lambda kv: kv[1] if isinstance(kv[1], int) else -1)
        shown = dict(ordered[-MAX_SHOWN_KEYS:])
    sess["shown"] = shown


# ---------------------------------------------------------------------------
# Rule ID expansion (numbered rules -> full body, byte- and time-bounded)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _RuleCatalog:
    bodies: dict[int, tuple[str, str]]  # rule_id -> (filename, body)
    registry_valid: bool
    void_ids: frozenset[int]
    registry_files: dict[int, str]  # active rule_id -> filename
    is_numbered: bool
    timed_out: bool = False


def _past_deadline(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _extract_rule_ids_ordered(text: str) -> list[int]:
    """Extract unique rule IDs from unfenced ``第 ... 条`` references in first-appearance order."""
    if "第" not in text or "条" not in text:
        return []
    spans = _fence_spans(text)
    out: list[int] = []
    seen: set[int] = set()
    for m in _RULE_REF_RE.finditer(text):
        if spans and _in_spans(m.start(), spans):
            continue
        cleaned = _REF_STRIP_RE.sub("", m.group(1))
        for part in _REF_SPLIT_LIST_RE.split(cleaned):
            if not part:
                continue
            ends = [int(x) for x in _REF_SPLIT_RANGE_RE.split(part) if x]
            if not ends:
                continue
            if len(ends) == 2 and ends[0] < ends[1] <= ends[0] + _MAX_RANGE_SPAN:
                nums: Any = range(ends[0], ends[1] + 1)
            else:
                nums = ends
            for n in nums:
                if n not in seen:
                    seen.add(n)
                    out.append(n)
    return out


def _parse_numbered_rule_file(text: str) -> dict[int, str]:
    """Parse ``- 第 N 条：body`` entries (with 2-space continuations and fenced blocks)."""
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
        fm = _RULE_FENCE_RE.match(line)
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


def _parse_registry(rules_dir: Path) -> tuple[bool, frozenset[int], dict[int, str]]:
    """Read optional ``rule_registry.json``; corrupt or empty-shell registry yields ``(False, ..., {})``."""
    reg_path = rules_dir / _REGISTRY_FILENAME
    if not reg_path.is_file():
        return False, frozenset(), {}
    raw = _read_text_bounded(reg_path, MAX_REGISTRY_BYTES)
    if raw is None:
        return False, frozenset(), {}
    try:
        data = json.loads(raw)
    except ValueError:
        return False, frozenset(), {}
    if not isinstance(data, dict):
        return False, frozenset(), {}
    rules_obj = data.get("rules")
    if not isinstance(rules_obj, dict) or not rules_obj:
        return False, frozenset(), {}

    void_ids: set[int] = set()
    reg_files: dict[int, str] = {}
    all_valid = True
    for key, rec in rules_obj.items():
        if not isinstance(key, str) or not _POS_INT_STR_RE.match(key) or not isinstance(rec, dict):
            all_valid = False
            continue
        status = rec.get("status")
        if status not in ("active", "void"):
            all_valid = False
            continue
        n = int(key)
        if status == "void":
            void_ids.add(n)
        else:
            fname = rec.get("file")
            if isinstance(fname, str) and fname.strip():
                reg_files[n] = fname.strip()
    valid = all_valid and bool(void_ids or reg_files)
    return valid, frozenset(void_ids), reg_files


def _load_rule_catalog(
    rules_dir: Path,
    *,
    deadline: float | None = None,
    exclude_files: Collection[str] = (),
) -> _RuleCatalog | None:
    if _past_deadline(deadline):
        return _RuleCatalog({}, False, frozenset(), {}, False, timed_out=True)
    if not rules_dir.is_dir():
        return None
    reg_valid, void_ids, reg_files = _parse_registry(rules_dir)
    if _past_deadline(deadline):
        return _RuleCatalog({}, reg_valid, void_ids, reg_files, reg_valid, timed_out=True)

    skip = _SKIP_RULE_MD_FILES | set(exclude_files)
    bodies: dict[int, tuple[str, str]] = {}
    timed_out = False
    try:
        candidates = sorted(
            (p for p in rules_dir.iterdir() if p.is_file() and p.suffix.lower() == ".md" and p.name not in skip),
            key=lambda p: p.name,
        )
    except OSError:
        candidates = []

    for p in candidates:
        if _past_deadline(deadline):
            timed_out = True
            break
        raw = _read_text_bounded(p, MAX_SCAN_FILE_BYTES)
        if raw is None:
            continue
        parsed = _parse_numbered_rule_file(raw)
        for rid, body in parsed.items():
            if rid not in bodies or reg_files.get(rid) == p.name:
                bodies[rid] = (p.name, body)

    is_numbered = bool(bodies) or reg_valid
    return _RuleCatalog(
        bodies=bodies,
        registry_valid=reg_valid,
        void_ids=void_ids,
        registry_files=reg_files,
        is_numbered=is_numbered,
        timed_out=timed_out,
    )


def _format_rule_full(rid: int, body: str) -> str:
    lines = body.splitlines()
    if len(lines) <= 1:
        return f"- 第 {rid} 条：{body}"
    rest = "\n".join(f"  {ln}" if ln else "" for ln in lines[1:])
    return f"- 第 {rid} 条：{lines[0]}\n{rest}"


@dataclass(frozen=True)
class _RuleItem:
    """One referenced rule number and what can be shown for it.

    "kind" is one of:

    "body"     the full body is available and may be pasted
    "nopaste"  the rule number is recorded but its body was not read
    "void"     the rule number was retired
    "missing"  the registry knows the numbering but not this number
    "notfound" no usable numbering record at all
    "timeout"  the read ran out of time before the number was resolved
    """

    rid: int
    kind: str
    fname: str | None = None
    body: str = ""


def _classify_rule_items(ids: list[int], catalog: _RuleCatalog) -> list[_RuleItem]:
    items: list[_RuleItem] = []
    for rid in ids:
        if rid in catalog.void_ids:
            items.append(_RuleItem(rid, "void"))
        elif rid in catalog.bodies:
            fname, body = catalog.bodies[rid]
            items.append(_RuleItem(rid, "body", fname, _format_rule_full(rid, body)))
        elif rid in catalog.registry_files:
            items.append(_RuleItem(rid, "nopaste", catalog.registry_files[rid]))
        elif catalog.timed_out:
            items.append(_RuleItem(rid, "timeout"))
        elif catalog.registry_valid:
            items.append(_RuleItem(rid, "missing"))
        else:
            items.append(_RuleItem(rid, "notfound"))
    return items


def _promote_rule_item(items: list[_RuleItem], rid: int | None) -> list[_RuleItem]:
    """Move the violated rule to the front; the order of the other rules is kept."""
    if rid is None:
        return items
    for i, it in enumerate(items):
        if it.rid == rid:
            return [it] + items[:i] + items[i + 1:]
    return items


def _rule_id_text(ids: list[int]) -> str:
    return "第 " + "、".join(str(i) for i in ids) + " 条"


_MERGED_LINE_PREFIX = "- 下面这些没贴出正文，动手前先到文件里按编号读："


def _summary_lines(items: list[_RuleItem]) -> list[str]:
    """One line per situation: what could not be shown, and where to read it."""
    by_file: dict[str, list[int]] = {}
    void: list[int] = []
    missing: list[int] = []
    notfound: list[int] = []
    timeout: list[int] = []
    for it in items:
        if it.kind in ("body", "nopaste"):
            by_file.setdefault(it.fname or "", []).append(it.rid)
        elif it.kind == "void":
            void.append(it.rid)
        elif it.kind == "missing":
            missing.append(it.rid)
        elif it.kind == "notfound":
            notfound.append(it.rid)
        elif it.kind == "timeout":
            timeout.append(it.rid)
    lines: list[str] = []
    if by_file:
        chunks = [f"{fname} {_rule_id_text(ids)}" for fname, ids in by_file.items()]
        lines.append(_MERGED_LINE_PREFIX + "；".join(chunks))
    if void:
        lines.append("- 已作废：" + _rule_id_text(void))
    if missing:
        lines.append("- 编号不存在：" + _rule_id_text(missing))
    if notfound:
        lines.append("- 未找到：" + _rule_id_text(notfound))
    if timeout:
        lines.append("- 时间用完没读到正文，动手前先到规则文件里按编号读：" + _rule_id_text(timeout))
    return lines


def _bound_text(text: str, max_bytes: int | None, max_chars: int | None = None) -> str:
    """Cut "text" to fit both caps (bytes first, then characters)."""
    out = text
    if max_bytes is not None and max_bytes > 0:
        out = truncate_utf8(out, max_bytes)
    if max_chars is not None and max_chars > 0 and len(out) > max_chars:
        out = out[:max_chars]
    return out


def _compose_expansion(base: str, body_lines: list[str], summary: list[str]) -> str:
    lines = body_lines + summary
    if not lines:
        return base
    return base + "\n\n" + "\n".join(lines)


def _expansion_size(base: str, lines: list[str]) -> tuple[int, int]:
    """Byte and character size of "base" + "lines" joined the way we join them."""
    sep = max(0, len(lines) - 1)
    return (
        _blen(base) + 2 + sum(_blen(ln) for ln in lines) + sep,
        len(base) + 2 + sum(len(ln) for ln in lines) + sep,
    )


def _within(nbytes: int, nchars: int, max_bytes: int | None, max_chars: int | None) -> bool:
    """True when a size of "nbytes" bytes and "nchars" characters stays inside both caps."""
    return (max_bytes is None or nbytes <= max_bytes) and (max_chars is None or nchars <= max_chars)


class _MergedTracker:
    """Size of the merged line while rule numbers are added to it.

    The line reads "<file> 第 1、2 条"; the Chinese characters take three bytes
    each, so the byte size and the character size are counted apart.
    """

    def __init__(self) -> None:
        self._files: dict[str, list[int]] = {}
        self._chunks = 0
        self._chunk_bytes = 0
        self._chunk_chars = 0

    def add(self, fname: str, rid: int) -> None:
        ids = self._files.setdefault(fname, [])
        digits = len(str(rid))
        if ids:
            self._chunk_bytes += digits + 3
            self._chunk_chars += digits + 1
        else:
            self._chunk_bytes += len(fname.encode("utf-8")) + 9 + digits
            self._chunk_chars += len(fname) + 5 + digits
            self._chunks += 1
        ids.append(rid)

    def sizes(self) -> tuple[int, int]:
        if not self._files:
            return 0, 0
        sep = self._chunks - 1
        return (
            _blen(_MERGED_LINE_PREFIX) + self._chunk_bytes + sep * 3,
            len(_MERGED_LINE_PREFIX) + self._chunk_chars + sep,
        )


def _expand_with_catalog(
    text: str,
    catalog: _RuleCatalog,
    max_bytes: int | None,
    *,
    max_chars: int | None = None,
    first_rule_id: int | None = None,
) -> str:
    """Paste the full body of every referenced rule, in reference order.

    A body that does not fit into the caps is never cut in half: that rule
    number goes into the merged line naming the file to read, and the rules
    after it are still pasted when they fit.  The merged line lists every
    number whose body was not pasted; when the merged line itself does not fit
    it is dropped and the bodies are kept.
    """
    ids = _extract_rule_ids_ordered(text)
    if not ids or not catalog.is_numbered:
        return _bound_text(text, max_bytes, max_chars)

    base = text.rstrip()
    items = _promote_rule_item(_classify_rule_items(ids, catalog), first_rule_id)
    body_items = [it for it in items if it.kind == "body"]
    other_items = [it for it in items if it.kind != "body"]
    nopaste_items = [it for it in other_items if it.kind == "nopaste"]
    other_lines = _summary_lines([it for it in other_items if it.kind != "nopaste"])
    n_other = len(other_lines)
    other_b = sum(_blen(ln) for ln in other_lines)
    other_c = sum(len(ln) for ln in other_lines)
    base_b = _blen(base) + 2
    base_c = len(base) + 2

    # Everything fits: paste every body and keep no other line.
    body_lines = [it.body for it in body_items]
    summary = _summary_lines(other_items)
    nb, nc = _expansion_size(base, body_lines + summary)
    if _within(nb, nc, max_bytes, max_chars):
        return _compose_expansion(base, body_lines, summary)

    def _walk(reserved: set[int]) -> tuple[list[int], list[int], set[int]]:
        """Walk the bodies in reference order.

        A body that does not fit goes into the merged line; the bodies behind
        it are tried as well.  Room for the merged line is reserved, so the
        line naming the numbers without a body still fits next to the bodies.
        """
        tracker = _MergedTracker()
        for it in nopaste_items:
            tracker.add(it.fname or "", it.rid)
        for i in sorted(reserved):
            tracker.add(body_items[i].fname or "", body_items[i].rid)
        pasted: list[int] = []
        merged: list[int] = []
        merged_set: set[int] = set()
        body_b = 0
        body_c = 0
        for i, it in enumerate(body_items):
            if i in reserved:
                merged.append(i)
                merged_set.add(i)
                continue
            b = _blen(it.body)
            c = len(it.body)
            mb, mc = tracker.sizes()
            sep = len(pasted) + (1 if mb else 0) + n_other
            tb = base_b + other_b + body_b + b + mb + sep
            tc = base_c + other_c + body_c + c + mc + sep
            if _within(tb, tc, max_bytes, max_chars):
                pasted.append(i)
                body_b += b
                body_c += c
            else:
                merged.append(i)
                merged_set.add(i)
                tracker.add(it.fname or "", it.rid)
        return pasted, merged, merged_set

    # The merged line grows while the bodies are walked; reserve room for it
    # until the set of merged numbers stops growing.
    reserved: set[int] = set()
    pasted: list[int] = []
    merged: list[int] = []
    plain_pasted: list[int] = []
    for _ in range(len(body_items) + 2):
        pasted, merged, merged_set = _walk(reserved)
        if not plain_pasted and pasted:
            plain_pasted = list(pasted)
        if merged_set == reserved:
            break
        reserved = merged_set

    body_lines = [body_items[i].body for i in pasted]
    summary = _summary_lines(other_items + [body_items[i] for i in merged])
    nb, nc = _expansion_size(base, body_lines + summary)
    if not _within(nb, nc, max_bytes, max_chars):
        # The merged line does not fit: drop it and keep the bodies that fit.
        body_lines = [body_items[i].body for i in plain_pasted]
        summary = _summary_lines(other_items)
        nb, nc = _expansion_size(base, body_lines + summary)
        if not _within(nb, nc, max_bytes, max_chars):
            reduced = [ln for ln in summary if not ln.startswith(_MERGED_LINE_PREFIX)]
            nb, nc = _expansion_size(base, body_lines + reduced)
            if not _within(nb, nc, max_bytes, max_chars):
                return _bound_text(text, max_bytes, max_chars)
            summary = reduced
    if not body_lines and not summary:
        return _bound_text(text, max_bytes, max_chars)
    return _compose_expansion(base, body_lines, summary)


def _desired_expanded_sizes(text: str, catalog: _RuleCatalog) -> tuple[int, int]:
    """Byte and character size of "text" with every referenced body pasted."""
    ids = _extract_rule_ids_ordered(text)
    if not ids or not catalog.is_numbered:
        return _blen(text), len(text)
    items = _classify_rule_items(ids, catalog)
    lines = [it.body for it in items if it.kind == "body"] + _summary_lines(
        [it for it in items if it.kind != "body"]
    )
    return _expansion_size(text.rstrip(), lines)


def expand_rule_ids(
    text: str,
    rules_dir: Path | str,
    budget: int = MAX_ENTRY_BYTES,
    *,
    deadline: float | None = None,
    exclude_files: Collection[str] = (),
    max_chars: int | None = None,
    first_rule_id: int | None = None,
) -> str:
    """Expand "第 N 条" references in "text" using numbered rule files in "rules_dir".

    Returns "text" unchanged (bounded to "budget") when no references appear,
    when the rule library is not yet numbered, when "rules_dir" is missing, or
    when "deadline" is already exhausted. Never adds titles or summaries: every
    referenced rule renders as "- 第 N 条：<full body>", and whatever does not
    fit is merged into one line naming the file to read.
    """
    try:
        if not text or budget <= 0:
            return ""
        if not _extract_rule_ids_ordered(text):
            return _bound_text(text, budget, max_chars)
        catalog = _load_rule_catalog(Path(rules_dir), deadline=deadline, exclude_files=exclude_files)
        if catalog is None or not catalog.is_numbered:
            return _bound_text(text, budget, max_chars)
        return _expand_with_catalog(
            text, catalog, budget, max_chars=max_chars, first_rule_id=first_rule_id
        )
    except Exception:
        return _bound_text(text, budget, max_chars)


def expand_role_entries(
    raw_contents: list[str],
    rules_dir: Path | str,
    *,
    per_entry_max_bytes: int,
    total_max_bytes: int,
    exclude_files: Collection[str] = (),
) -> list[str]:
    """Expand rule IDs across a role's preamble entries within per-entry and total byte caps."""
    if not raw_contents:
        return []
    has_refs = [bool(_extract_rule_ids_ordered(c)) for c in raw_contents]
    if not any(has_refs):
        return list(raw_contents)
    catalog = _load_rule_catalog(Path(rules_dir), exclude_files=exclude_files)
    if catalog is None or not catalog.is_numbered:
        return list(raw_contents)
    sep_bytes = 2 * max(0, len(raw_contents) - 1)
    total_budget = max(0, total_max_bytes - sep_bytes)
    desired = [
        min(per_entry_max_bytes, _desired_expanded_sizes(c, catalog)[0] if hr else _blen(c))
        for c, hr in zip(raw_contents, has_refs)
    ]
    budgets = _allocate_fair_budgets(desired, total_budget)
    out: list[str] = []
    for c, hr, bud in zip(raw_contents, has_refs, budgets):
        if hr:
            out.append(_expand_with_catalog(c, catalog, min(per_entry_max_bytes, bud)))
        else:
            out.append(c)
    return out


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _blen(s: str) -> int:
    return len(s.encode("utf-8"))


def _tldr_text(d: RuleDict) -> str:
    if not d.entry_files:
        return ""
    try:
        snippets = discover_referenced_principle_cards(list(d.entry_files), d.workspace_root, d.origin_root)
    except Exception:
        return ""
    body = "\n\n".join(s.text.strip() for s in snippets if s.text.strip())
    if not body:
        return ""
    return truncate_utf8("Principles summary (TL;DR):\n" + body, MAX_TLDR_BYTES)


def render_reminder(
    d: RuleDict,
    note: str,
    entries: list[Entry],
    max_bytes: int = MAX_REMINDER_BYTES,
    *,
    deadline: float | None = None,
    first_rule_id: int | None = None,
    max_chars: int | None = MAX_REMINDER_CHARS,
) -> str:
    """Render "note" + entries (each with its source anchor) + optional TL;DR.

    The result stays inside "max_bytes" bytes and "max_chars" characters; both
    caps are allocated fairly across the entries, and the first entry may be
    asked to lead with the rule a rejected command violated.
    """
    note_s = truncate_utf8(note.strip(), MAX_NOTE_BYTES) if note else ""
    label = d.source_label()
    srcs = [f"(source: `{label}#{e.id}`)" for e in entries]
    raw_bodies = [truncate_utf8(e.body.strip(), MAX_ENTRY_BYTES) for e in entries]
    tldr = _tldr_text(d) if any(e.attach_tldr for e in entries) else ""

    has_refs = [bool(_extract_rule_ids_ordered(b)) for b in raw_bodies]
    catalog = (
        _load_rule_catalog(d.path.parent, deadline=deadline, exclude_files=(d.path.name,))
        if any(has_refs)
        else None
    )
    numbered = catalog is not None and catalog.is_numbered

    sizes: list[tuple[int, int]] = []
    for body, hr in zip(raw_bodies, has_refs):
        if hr and numbered:
            sizes.append(_desired_expanded_sizes(body, catalog))
        else:
            sizes.append((_blen(body), len(body)))
    overhead_b = [1 + _blen(s) for s in srcs]
    overhead_c = [1 + len(s) for s in srcs]
    want_b = [sizes[i][0] + overhead_b[i] for i in range(len(entries))]
    want_c = [sizes[i][1] + overhead_c[i] for i in range(len(entries))]

    def _fixed(note_t: str, tldr_t: str) -> tuple[int, int]:
        n_parts = (1 if note_t else 0) + len(entries) + (1 if tldr_t else 0)
        sep = 2 * max(0, n_parts - 1)
        return (
            (_blen(note_t) if note_t else 0) + (_blen(tldr_t) if tldr_t else 0) + sep,
            (len(note_t) if note_t else 0) + (len(tldr_t) if tldr_t else 0) + sep,
        )

    fb, fc = _fixed(note_s, tldr)
    need = TLDR_MIN_ROOM_PER_ENTRY * max(1, len(entries))
    if tldr and (
        (max_bytes is not None and max_bytes - fb < need)
        or (max_chars is not None and max_chars - fc < need)
    ):
        tldr = truncate_utf8(tldr, max(0, MAX_TLDR_BYTES // 2))
        fb, fc = _fixed(note_s, tldr)
        if (max_bytes is not None and max_bytes - fb < need) or (
            max_chars is not None and max_chars - fc < need
        ):
            tldr = ""
            fb, fc = _fixed(note_s, tldr)

    body_budget = max(0, max_bytes - fb) if max_bytes is not None else None
    body_budget_c = max(0, max_chars - fc) if max_chars is not None else None
    byte_budgets = (
        _allocate_fair_budgets(want_b, body_budget) if body_budget is not None else list(want_b)
    )
    char_budgets = (
        _allocate_fair_budgets(want_c, body_budget_c) if body_budget_c is not None else list(want_c)
    )

    blocks: list[str] = []
    for i, body in enumerate(raw_bodies):
        src = srcs[i]
        content_b = byte_budgets[i] - overhead_b[i]
        content_c = char_budgets[i] - overhead_c[i]
        if content_b <= 0 or content_c <= 0:
            blocks.append(src)
            continue
        if has_refs[i] and numbered:
            content = _expand_with_catalog(
                body, catalog, content_b, max_chars=content_c, first_rule_id=first_rule_id
            )
        else:
            content = _bound_text(body, content_b, content_c)
        blocks.append(f"{content}\n{src}" if content else src)
    parts = ([note_s] if note_s else []) + blocks + ([tldr] if tldr else [])
    return _bound_text("\n\n".join(parts), max_bytes, max_chars)


def render_index(d: RuleDict, max_bytes: int = MAX_INDEX_BYTES) -> str | None:
    if not d.index:
        return None
    header = (
        f"[Rule Dictionary] Before acting, find the action below and read the entry with the same id "
        f"in `{d.source_label()}`:"
    )
    return truncate_utf8(f"{header}\n\n{d.index.strip()}", max_bytes)
