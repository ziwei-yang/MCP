"""Pure CLAUDE.md / AGENTS.md norm discovery and prompt header formatting (§4.4)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from agent_broker.principles import (
    _allocate_fair_budgets,
    discover_entry_files,
    discover_referenced_principle_cards,
    truncate_utf8,
)
from agent_broker.rule_dict import expand_role_entries, load_dictionary_for


INLINE_MAX_BYTES = 16384
PREAMBLE_TLDR_MAX_BYTES = 1600
# Per-entry and total caps of the role preamble's dictionary entries (T5 rework).
ROLE_ENTRY_MAX_BYTES = 24576
ROLE_ENTRIES_TOTAL_MAX_BYTES = 49152

COMPACT_SAFETY_REDLINES = """\
Fixed Repository Redlines (enforced for every subagent):
- MUST strictly obey AGENTS.md and all applicable ./rules/*.md principles above (permissions bypass is for avoiding interactive prompts only, NEVER for bypassing AGENTS.md rules).
- Only modify files with dedicated edit tools; never use destructive `rm` without an explicit literal path prefix.
- Never run `git commit`, `git push`, `git stash`, or `sudo` unless explicitly authorized by AGENTS.md and the task brief.
- Stream or slice large files instead of dumping them whole.
- Keep your final summary concise and focused on verified facts.
"""


@dataclass(frozen=True)
class DiscoveredRuleFile:
    path: Path
    kind: str  # "AGENTS.md" | "CLAUDE.md" | "rules_doc" | "principle_tldr" | "rule_dict_entry"
    size_bytes: int
    inline_content: str | None  # populated if <= INLINE_MAX_BYTES (or TL;DR body)
    headings: tuple[str, ...]  # H1/H2 headings when > INLINE_MAX_BYTES
    skipped_native: bool  # False for AGENTS.md so ALL drivers (incl. Claude --safe-mode) receive it


def _extract_headings(text: str) -> tuple[str, ...]:
    headings: list[str] = []
    for line in text.splitlines():
        m = re.match(r"^(#{1,2})\s+(.+?)\s*$", line)
        if m:
            headings.append(f"{m.group(1)} {m.group(2)}")
    return tuple(headings)


def discover_repo_rules(workdir: Path, repo_root: Path, role: str | None = None) -> list[DiscoveredRuleFile]:
    """Scan from the workspace Git root down to ``workdir`` inclusive.

    Uses ``principles.discover_entry_files`` so detached/linked worktrees stop
    at the worktree's own ``.git`` root instead of walking to ``/``.
    When both AGENTS.md and CLAUDE.md exist in the same directory, AGENTS.md
    takes precedence and is ALWAYS read (inline <= INLINE_MAX_BYTES, else
    headings) so every driver — including Claude under ``--safe-mode`` —
    strictly receives the repository AGENTS rules. Any ``rules/*.md`` files
    under ``workspace_root/rules`` (falling back to ``origin_root/rules``) are
    also discovered and listed for mandatory reading. Referenced principle
    ``## TL;DR`` / ``principle-card`` snippets (excluding entry files already
    inlined in full) are appended as ``kind="principle_tldr"``. When ``role``
    is given and the repository has a rule dictionary (``rule_dict``), every
    dictionary entry listing that role is appended as ``kind="rule_dict_entry"``.
    """
    workspace_root, origin_root, entries = discover_entry_files(workdir, repo_root=repo_root)

    found: list[DiscoveredRuleFile] = []
    inlined_entry_paths: set[Path] = set()

    for _, target in entries:
        kind = "AGENTS.md" if target.name == "AGENTS.md" else "CLAUDE.md"
        raw = target.read_bytes()
        size = len(raw)
        text = raw.decode("utf-8", errors="replace")
        if size <= INLINE_MAX_BYTES:
            inlined_entry_paths.add(target.resolve())
            found.append(
                DiscoveredRuleFile(
                    path=target,
                    kind=kind,
                    size_bytes=size,
                    inline_content=text,
                    headings=(),
                    skipped_native=False,
                )
            )
        else:
            found.append(
                DiscoveredRuleFile(
                    path=target,
                    kind=kind,
                    size_bytes=size,
                    inline_content=None,
                    headings=_extract_headings(text),
                    skipped_native=False,
                )
            )

    rules_dir = workspace_root / "rules"
    if not rules_dir.is_dir() and origin_root is not None and origin_root != workspace_root:
        cand = origin_root / "rules"
        if cand.is_dir():
            rules_dir = cand
    if rules_dir.is_dir():
        for rf in sorted(rules_dir.glob("*.md")):
            if not rf.is_file():
                continue
            raw = rf.read_bytes()
            text = raw.decode("utf-8", errors="replace")
            found.append(
                DiscoveredRuleFile(
                    path=rf,
                    kind="rules_doc",
                    size_bytes=len(raw),
                    inline_content=None,
                    headings=_extract_headings(text),
                    skipped_native=False,
                )
            )

    if entries:
        snippets = discover_referenced_principle_cards(entries, workspace_root, origin_root)
        for sn in snippets:
            # Deduplicate ONLY against entry files whose full content was actually inlined.
            if sn.is_entry_self and sn.doc_path.resolve() in inlined_entry_paths:
                continue
            snippet_bytes = len(sn.text.encode("utf-8"))
            found.append(
                DiscoveredRuleFile(
                    path=sn.doc_path,
                    kind="principle_tldr",
                    size_bytes=snippet_bytes,
                    inline_content=sn.text,
                    headings=(),
                    skipped_native=False,
                )
            )

    if role:
        rdict = load_dictionary_for(workdir, repo_root)
        if rdict is not None:
            role_entries = rdict.entries_for_role(role)
            if role_entries:
                raw_contents = [f"[{entry.id}]\n{entry.body}" for entry in role_entries]
                expanded_contents = expand_role_entries(
                    raw_contents,
                    rdict.path.parent,
                    per_entry_max_bytes=ROLE_ENTRY_MAX_BYTES,
                    total_max_bytes=ROLE_ENTRIES_TOTAL_MAX_BYTES,
                    exclude_files=(rdict.path.name,),
                )
                for content in expanded_contents:
                    found.append(
                        DiscoveredRuleFile(
                            path=rdict.path,
                            kind="rule_dict_entry",
                            size_bytes=len(content.encode("utf-8")),
                            inline_content=content,
                            headings=(),
                            skipped_native=False,
                        )
                    )

    return found


def build_rules_preamble(rules: list[DiscoveredRuleFile], driver: str) -> str:
    """Build mandatory briefing preamble for workers across ALL drivers.

    Always injects discovered AGENTS.md (and CLAUDE.md when no AGENTS.md exists
    in that directory), any extracted external/oversized principle ``TL;DR``
    snippets, plus a mandatory reading list of ``rules/*.md`` files, followed
    by fixed repository redlines.
    """
    _ = driver
    sections: list[str] = []
    rules_docs: list[DiscoveredRuleFile] = []
    principle_tldrs: list[DiscoveredRuleFile] = []
    dict_entries: list[DiscoveredRuleFile] = []
    for r in rules:
        if r.skipped_native:
            continue
        if r.kind == "rules_doc":
            rules_docs.append(r)
            continue
        if r.kind == "rule_dict_entry":
            if r.inline_content:
                dict_entries.append(r)
            continue
        if r.kind == "principle_tldr":
            if r.inline_content:
                principle_tldrs.append(r)
            continue
        if r.inline_content is not None:
            sections.append(
                f"### Mandatory Repository Rules ({r.path})\n\n{r.inline_content.strip()}"
            )
        else:
            toc = "\n".join(f"- {h}" for h in r.headings) if r.headings else "- (No H1/H2 headings)"
            sections.append(
                f"### Large Repository Instructions ({r.path}, {r.size_bytes} bytes)\n"
                f"You MUST read the relevant sections of `{r.path}` before planning, editing, or running commands.\n"
                f"Table of Contents:\n{toc}"
            )
    if dict_entries:
        blocks = [
            truncate_utf8(de.inline_content.strip(), ROLE_ENTRY_MAX_BYTES)
            for de in dict_entries
            if de.inline_content
        ]
        sep_bytes = 2 * max(0, len(blocks) - 1)
        body_budget = max(0, ROLE_ENTRIES_TOTAL_MAX_BYTES - sep_bytes)
        budgets = _allocate_fair_budgets([len(b.encode("utf-8")) for b in blocks], body_budget)
        rendered_entries = [truncate_utf8(blk, bud) for blk, bud in zip(blocks, budgets) if bud > 0]
        if rendered_entries:
            sections.append(
                "### Rule Dictionary Entries (role-specific)\n\n" + "\n\n".join(rendered_entries)
            )
    if principle_tldrs:
        blocks = [f"Source: `{pt.path}`\n{pt.inline_content.strip()}" for pt in principle_tldrs if pt.inline_content]
        if blocks:
            sep_bytes = 2 * max(0, len(blocks) - 1)
            body_budget = max(0, PREAMBLE_TLDR_MAX_BYTES - sep_bytes)
            lengths = [len(b.encode("utf-8")) for b in blocks]
            budgets = _allocate_fair_budgets(lengths, body_budget)
            rendered_blocks = [
                truncate_utf8(blk, bud) for blk, bud in zip(blocks, budgets) if bud > 0
            ]
            if rendered_blocks:
                sections.append(
                    "### Project Principles (TL;DR)\n\n" + "\n\n".join(rendered_blocks)
                )
    if rules_docs:
        lines = [
            "### Mandatory Companion Rule Files (`rules/`)",
            "Before editing or executing commands, you MUST read the applicable rule files below (as referenced by `AGENTS.md`):",
        ]
        for rd in rules_docs:
            lines.append(f"- `{rd.path}` ({rd.size_bytes} bytes)")
        sections.append("\n".join(lines))
    sections.append(COMPACT_SAFETY_REDLINES.strip())
    return "\n\n---\n\n".join(sections)
