"""Repo-agnostic project principle discovery and reminder card rendering.

Discovers repository rule entry files (``AGENTS.md`` / ``CLAUDE.md``) within the
Git repository boundary, resolves explicit relative ``.md`` references (with
linked-worktree main-checkout fallback for out-of-tree sibling references),
extracts ``## TL;DR`` or ``<!-- principle-card:start/end -->`` blocks, and
renders a neutral, strictly byte-bounded checkpoint card.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re


MAX_CARD_BYTES = 1800
MAX_SOURCE_FOOTER_BYTES = 240
MAX_SCAN_FILE_BYTES = 262144  # 256 KiB safety limit per referenced doc
MAX_EXPLICIT_REFS_PER_ENTRY = 16

NEUTRAL_HEADER = (
    "[Principle Checkpoint] Re-check your current direction and edits "
    "against this repository's rules & principles:"
)

_FENCED_BLOCK_RE = re.compile(r"(?ms)^[ \t]*(```|~~~).*?^[ \t]*\1[ \t]*$")
_BACKTICK_MD_RE = re.compile(r"`([^`\r\n]+?\.md)(?:#[^`\r\n]*)?`", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\r\n\s]+?\.md)(?:#[^)\r\n\s]*)?\)", re.IGNORECASE)
_CARD_MARKER_RE = re.compile(
    r"<!--\s*principle-card:start\s*-->(.*?)<!--\s*principle-card:end\s*-->",
    re.IGNORECASE | re.DOTALL,
)
_TLDR_HEADING_RE = re.compile(r"(?im)^##\s+TL;DR\b.*$")
_H2_HEADING_RE = re.compile(r"(?m)^##\s+")
_H12_RE = re.compile(r"^(#{1,2})\s+(.+?)\s*$")


@dataclass(frozen=True)
class PrincipleSnippet:
    doc_path: Path
    entry_path: Path
    text: str
    is_entry_self: bool


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _parse_git_config_core(config_path: Path) -> tuple[bool, str | None]:
    """Return ``(is_bare, core_worktree)`` from a Git config file."""
    if not config_path.is_file():
        return False, None
    try:
        raw = config_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False, None
    in_core = False
    is_bare = False
    worktree: str | None = None
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            sec = stripped[1:-1].strip().lower()
            in_core = sec == "core"
            continue
        if not in_core or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        k = key.strip().lower()
        v = val.strip().strip('"').strip("'")
        if k == "bare":
            is_bare = v.lower() in ("true", "yes", "1", "on")
        elif k == "worktree" and v:
            worktree = v
    return is_bare, worktree


def _read_gitfile_gitdir(root: Path) -> Path | None:
    """If ``root/.git`` is a gitfile, return its resolved ``gitdir`` path."""
    dot_git = root / ".git"
    if not dot_git.is_file():
        return None
    try:
        first_line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    if not first_line.lower().startswith("gitdir:"):
        return None
    target = first_line.split(":", 1)[1].strip()
    if not target:
        return None
    p = Path(target)
    if not p.is_absolute():
        p = root / p
    return p.resolve()


def _resolve_common_git_dir(gitdir: Path) -> Path:
    """Resolve ``common_git_dir`` from a worktree/repo ``gitdir``."""
    commondir_file = gitdir / "commondir"
    if commondir_file.is_file():
        try:
            rel = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
            if rel:
                p = Path(rel)
                if not p.is_absolute():
                    p = gitdir / p
                return p.resolve()
        except OSError:
            pass
    # Fallback: <common>/.git/worktrees/<name> -> <common>/.git
    if gitdir.parent.name == "worktrees" and gitdir.parent.parent != gitdir.parent:
        return gitdir.parent.parent.resolve()
    return gitdir.resolve()


def _is_linked_worktree_gitdir(gitdir: Path, common_git_dir: Path) -> bool:
    return gitdir.resolve() != common_git_dir.resolve()


def _resolve_git_main_checkout(root: Path, explicit_repo_root: Path | None = None) -> Path | None:
    """Derive the authoritative main checkout root for a linked worktree.

    Returns ``None`` for bare repos or unresolvable separate metadata dirs.
    """
    gitdir = _read_gitfile_gitdir(root)
    if gitdir is None:
        return root.resolve() if (root / ".git").is_dir() else None
    common_git_dir = _resolve_common_git_dir(gitdir)

    is_bare, core_worktree = _parse_git_config_core(common_git_dir / "config")
    if is_bare:
        return None
    if core_worktree:
        wt_path = Path(core_worktree)
        if not wt_path.is_absolute():
            wt_path = common_git_dir / wt_path
        wt_resolved = wt_path.resolve()
        if wt_resolved.is_dir():
            return wt_resolved

    # If explicit_repo_root itself points directly to common_git_dir (e.g. --separate-git-dir),
    # it is the authoritative main checkout even without core.worktree.
    if explicit_repo_root is not None:
        er = explicit_repo_root.resolve()
        er_gitdir = _read_gitfile_gitdir(er)
        if er_gitdir is not None and er_gitdir.resolve() == common_git_dir.resolve():
            return er
        if (er / ".git").is_dir() and (er / ".git").resolve() == common_git_dir.resolve():
            return er

    # Standard <repo>/.git/ layout
    if common_git_dir.name == ".git" and (common_git_dir.parent / ".git").is_dir():
        return common_git_dir.parent.resolve()
    return None


def resolve_workspace_roots(cwd: Path, repo_root: Path | None = None) -> tuple[Path, Path | None]:
    """Return ``(workspace_root, origin_root)`` bounded by the Git repository root.

    - ``workspace_root`` is the nearest ancestor containing ``.git`` (dir or file).
      If outside Git, uses ``repo_root`` when it is an ancestor of ``cwd``, else ``cwd``.
    - ``origin_root`` is the main checkout root used for out-of-tree ``../`` sibling
      references from linked worktrees (or ``None`` if bare / unresolvable).
    """
    wd = cwd.resolve()
    explicit = repo_root.resolve() if repo_root is not None else None

    workspace_root: Path | None = None
    cur = wd
    while True:
        if (cur / ".git").exists():
            workspace_root = cur
            break
        if cur.parent == cur:
            break
        cur = cur.parent

    if workspace_root is None:
        if explicit is not None and _is_within(wd, explicit):
            workspace_root = explicit
        else:
            workspace_root = wd

    ws_gitdir = _read_gitfile_gitdir(workspace_root)
    ws_is_linked = False
    if ws_gitdir is not None:
        ws_common = _resolve_common_git_dir(ws_gitdir)
        ws_is_linked = _is_linked_worktree_gitdir(ws_gitdir, ws_common)

    if ws_is_linked:
        origin = _resolve_git_main_checkout(workspace_root, explicit_repo_root=explicit)
        if origin is None and explicit is not None and explicit != workspace_root:
            # Explicit repo_root might itself be a non-git test fixture or linked worktree
            if (explicit / ".git").is_file():
                origin = _resolve_git_main_checkout(explicit)
            elif (explicit / ".git").is_dir():
                origin = explicit
        return workspace_root, origin

    # Not a linked worktree: check if explicit repo_root is distinct (e.g. non-git test fixture)
    if explicit is not None and explicit != workspace_root:
        if (explicit / ".git").is_file():
            resolved_explicit = _resolve_git_main_checkout(explicit)
            return workspace_root, resolved_explicit
        return workspace_root, explicit

    return workspace_root, workspace_root


def discover_entry_files(
    cwd: Path,
    repo_root: Path | None = None,
) -> tuple[Path, Path | None, list[tuple[Path, Path]]]:
    """Discover ``AGENTS.md`` / ``CLAUDE.md`` from ``workspace_root`` down to ``cwd``.

    Within each directory, ``AGENTS.md`` takes precedence over ``CLAUDE.md``.
    Returns ``(workspace_root, origin_root, entries)`` ordered root-to-leaf.
    """
    wd = cwd.resolve()
    workspace_root, origin_root = resolve_workspace_roots(wd, repo_root=repo_root)

    dirs: list[Path] = []
    cur = wd
    while True:
        dirs.append(cur)
        if cur == workspace_root or cur.parent == cur:
            break
        cur = cur.parent
    dirs.reverse()

    entries: list[tuple[Path, Path]] = []
    for d in dirs:
        agents_md = d / "AGENTS.md"
        claude_md = d / "CLAUDE.md"
        if agents_md.is_file():
            entries.append((d, agents_md))
        elif claude_md.is_file():
            entries.append((d, claude_md))
    return workspace_root, origin_root, entries


def extract_explicit_md_refs(text: str, max_refs: int = MAX_EXPLICIT_REFS_PER_ENTRY) -> list[str]:
    """Extract unique explicit relative ``.md`` references from Markdown text."""
    stripped = _FENCED_BLOCK_RE.sub("", text)
    matches: list[tuple[int, str]] = []
    for m in _BACKTICK_MD_RE.finditer(stripped):
        matches.append((m.start(), m.group(1).strip()))
    for m in _MD_LINK_RE.finditer(stripped):
        matches.append((m.start(), m.group(1).strip()))
    matches.sort(key=lambda pair: pair[0])

    refs: list[str] = []
    seen: set[str] = set()
    for _, raw in matches:
        ref = raw.strip().strip("'\"")
        if not ref or ref.startswith(("/", "http://", "https://", "mailto:", "file://", "#")):
            continue
        if any(ch in ref for ch in ("*", "?", "<", ">", "|")):
            continue
        if ref not in seen:
            seen.add(ref)
            refs.append(ref)
            if len(refs) >= max_refs:
                break
    return refs


def extract_principle_snippet(text: str) -> str | None:
    """Extract ``<!-- principle-card:start/end -->`` or ``## TL;DR`` section."""
    m_marker = _CARD_MARKER_RE.search(text)
    if m_marker:
        body = m_marker.group(1).strip()
        if body:
            return body

    m_tldr = _TLDR_HEADING_RE.search(text)
    if not m_tldr:
        return None
    start = m_tldr.end()
    m_next = _H2_HEADING_RE.search(text, pos=start)
    end = m_next.start() if m_next else len(text)
    body = text[start:end].strip()
    return body or None


def extract_headings(text: str) -> tuple[str, ...]:
    headings: list[str] = []
    for line in text.splitlines():
        m = _H12_RE.match(line)
        if m:
            headings.append(f"{m.group(1)} {m.group(2)}")
    return tuple(headings)


def _read_text_bounded(path: Path, max_bytes: int = MAX_SCAN_FILE_BYTES) -> str | None:
    try:
        st = path.stat()
        if not path.is_file() or st.st_size > max_bytes:
            return None
        return path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None


def _is_linked_workspace(workspace_root: Path, origin_root: Path | None) -> bool:
    if (workspace_root / ".git").is_file():
        gitdir = _read_gitfile_gitdir(workspace_root)
        if gitdir is not None:
            common = _resolve_common_git_dir(gitdir)
            if _is_linked_worktree_gitdir(gitdir, common):
                return True
    return origin_root is not None and origin_root.resolve() != workspace_root.resolve()


def discover_referenced_principle_cards(
    entries: list[tuple[Path, Path]],
    workspace_root: Path,
    origin_root: Path | None,
) -> list[PrincipleSnippet]:
    """Discover ``## TL;DR`` / ``principle-card`` snippets from entries and explicit refs.

    Out-of-tree sibling references (``../...``) inside a linked worktree resolve
    authoritatively against ``origin_root`` first so colliding directories under
    the broker worktree store are never matched accidentally.
    """
    ws_root = workspace_root.resolve()
    orig_root = origin_root.resolve() if origin_root is not None else None
    linked = _is_linked_workspace(ws_root, orig_root)

    snippets: list[PrincipleSnippet] = []
    seen_docs: set[Path] = set()

    for entry_dir, entry_path in entries:
        entry_text = _read_text_bounded(entry_path)
        if entry_text is None:
            continue

        resolved_entry = entry_path.resolve()
        self_snippet = extract_principle_snippet(entry_text)
        if self_snippet and resolved_entry not in seen_docs:
            seen_docs.add(resolved_entry)
            snippets.append(
                PrincipleSnippet(
                    doc_path=resolved_entry,
                    entry_path=resolved_entry,
                    text=self_snippet,
                    is_entry_self=True,
                )
            )

        try:
            rel_entry_dir = entry_dir.resolve().relative_to(ws_root)
        except ValueError:
            rel_entry_dir = Path(".")

        for ref in extract_explicit_md_refs(entry_text):
            ws_candidate = (entry_dir / ref).resolve()
            if _is_within(ws_candidate, ws_root):
                target = ws_candidate
            elif linked:
                # Out-of-tree sibling ref in linked worktree: authoritative origin_root ONLY
                if orig_root is None:
                    continue
                target = ((orig_root / rel_entry_dir) / ref).resolve()
            else:
                target = ws_candidate

            if target in seen_docs or not target.is_file():
                continue
            doc_text = _read_text_bounded(target)
            if doc_text is None:
                continue
            snippet = extract_principle_snippet(doc_text)
            if snippet:
                seen_docs.add(target)
                snippets.append(
                    PrincipleSnippet(
                        doc_path=target,
                        entry_path=resolved_entry,
                        text=snippet,
                        is_entry_self=False,
                    )
                )

    return snippets


def truncate_utf8(text: str, max_bytes: int, suffix: str = "...") -> str:
    """Safely truncate ``text`` so its UTF-8 encoding fits within ``max_bytes``."""
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    if len(suffix_bytes) >= max_bytes:
        return raw[:max_bytes].decode("utf-8", errors="ignore")
    keep = max_bytes - len(suffix_bytes)
    cut = raw[:keep].decode("utf-8", errors="ignore").rstrip()
    return cut + suffix


def _allocate_fair_budgets(byte_lengths: list[int], total_budget: int) -> list[int]:
    """Distribute ``total_budget`` fairly across items (equal floor + surplus redistribution)."""
    n = len(byte_lengths)
    if n == 0 or total_budget <= 0:
        return [0] * n
    alloc = [0] * n
    remaining = total_budget
    active = list(range(n))
    while active and remaining > 0:
        share = remaining // len(active)
        if share == 0:
            for idx in active:
                if remaining <= 0:
                    break
                if alloc[idx] < byte_lengths[idx]:
                    alloc[idx] += 1
                    remaining -= 1
            break
        next_active: list[int] = []
        progressed = False
        for idx in active:
            need = byte_lengths[idx] - alloc[idx]
            if need <= share:
                alloc[idx] += need
                remaining -= need
                progressed = True
            else:
                alloc[idx] += share
                remaining -= share
                next_active.append(idx)
                progressed = True
        if not progressed:
            break
        active = next_active
    return alloc


def _short_source_label(path: Path, workspace_root: Path, origin_root: Path | None) -> str:
    resolved = path.resolve()
    for base in (workspace_root.resolve(), origin_root.resolve() if origin_root else None):
        if base is not None and _is_within(resolved, base):
            rel = resolved.relative_to(base).as_posix()
            if len(rel.encode("utf-8")) <= 64:
                return rel
    parts = resolved.parts
    tail = "/".join(parts[-2:]) if len(parts) >= 2 else resolved.name
    return truncate_utf8(tail, 64, suffix="...")


def _format_bounded_sources(
    paths: list[Path],
    workspace_root: Path,
    origin_root: Path | None,
    max_bytes: int,
) -> str:
    if not paths or max_bytes <= 16:
        return ""
    unique: list[Path] = []
    seen: set[Path] = set()
    for p in paths:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            unique.append(rp)

    prefix = "Sources: "
    labels = [_short_source_label(p, workspace_root, origin_root) for p in unique]
    chosen: list[str] = []
    for i, label in enumerate(labels):
        rem = len(labels) - (i + 1)
        more_str = f" (+{rem} more)" if rem > 0 else ""
        candidate_list = chosen + [label]
        line = prefix + ", ".join(candidate_list) + more_str
        if len(line.encode("utf-8")) <= max_bytes:
            chosen.append(label)
        else:
            if not chosen:
                avail = max_bytes - len((prefix + more_str).encode("utf-8"))
                if avail > 8:
                    chosen.append(truncate_utf8(label, avail))
            break
    if not chosen:
        return ""
    omitted = len(labels) - len(chosen)
    suffix = f" (+{omitted} more)" if omitted > 0 else ""
    return truncate_utf8(prefix + ", ".join(chosen) + suffix, max_bytes)


def render_principle_card(
    cwd: Path,
    repo_root: Path | None = None,
    max_bytes: int = MAX_CARD_BYTES,
) -> str | None:
    """Render a neutral, byte-bounded principle reminder card, or ``None`` if no entry exists."""
    workspace_root, origin_root, entries = discover_entry_files(cwd, repo_root=repo_root)
    if not entries:
        return None

    snippets = discover_referenced_principle_cards(entries, workspace_root, origin_root)

    # Group blocks by level (ordered root -> leaf so root principles are always anchored)
    level_blocks: list[str] = []
    source_paths: list[Path] = []

    if snippets:
        by_entry: dict[Path, list[PrincipleSnippet]] = {}
        for sn in snippets:
            by_entry.setdefault(sn.entry_path, []).append(sn)
            source_paths.append(sn.doc_path)
        for _, entry_path in entries:
            ep = entry_path.resolve()
            lvl_snips = by_entry.get(ep)
            if not lvl_snips:
                continue
            joined = "\n\n".join(s.text.strip() for s in lvl_snips if s.text.strip())
            if joined:
                level_blocks.append(joined)
    else:
        # Fallback: no ## TL;DR / principle-card found -> list entry path + H1/H2 headings
        for _, entry_path in entries:
            ep = entry_path.resolve()
            source_paths.append(ep)
            txt = _read_text_bounded(ep)
            if txt is None:
                continue
            headings = extract_headings(txt)
            label = _short_source_label(ep, workspace_root, origin_root)
            if headings:
                body = f"{label}:\n" + "\n".join(f"- {h}" for h in headings)
            else:
                body = f"{label} (re-read repository instructions)"
            level_blocks.append(body)

    if not level_blocks:
        return None

    header = NEUTRAL_HEADER
    header_bytes = len(header.encode("utf-8"))
    # Reserve guaranteed body space first, then bound source footer <= 240B
    overhead_newlines = 4  # "\n\n" after header + "\n\n" before footer
    available = max(0, max_bytes - header_bytes - overhead_newlines)
    if available <= 0:
        return truncate_utf8(header, max_bytes)

    if available >= 1200 + MAX_SOURCE_FOOTER_BYTES:
        footer_cap = MAX_SOURCE_FOOTER_BYTES
    elif available > 1200:
        footer_cap = available - 1200
    else:
        footer_cap = min(MAX_SOURCE_FOOTER_BYTES, available // 6)

    footer = _format_bounded_sources(source_paths, workspace_root, origin_root, footer_cap)
    footer_bytes = len(footer.encode("utf-8")) + (2 if footer else 0)
    sep_bytes = 2 * max(0, len(level_blocks) - 1)
    body_budget = max(0, max_bytes - header_bytes - 2 - footer_bytes - sep_bytes)

    lengths = [len(b.encode("utf-8")) for b in level_blocks]
    budgets = _allocate_fair_budgets(lengths, body_budget)
    trimmed_blocks = [
        truncate_utf8(blk, bud) for blk, bud in zip(level_blocks, budgets) if bud > 0
    ]

    parts = [header]
    if trimmed_blocks:
        parts.append("\n\n".join(trimmed_blocks))
    if footer:
        parts.append(footer)
    rendered = "\n\n".join(parts)
    return truncate_utf8(rendered, max_bytes)
