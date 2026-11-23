"""Pure CLAUDE.md / AGENTS.md norm discovery and prompt header formatting (§4.4)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re


INLINE_MAX_BYTES = 4096

COMPACT_SAFETY_REDLINES = """\
Fixed Repository Redlines (enforced alongside sandbox permissions):
- Only modify files with dedicated edit tools; never use destructive `rm` without an explicit literal path prefix.
- Never run `git commit`, `git push`, `git stash`, or `sudo`.
- Stream or slice large files instead of dumping them whole.
- Keep your final summary concise and focused on verified facts.
"""


@dataclass(frozen=True)
class DiscoveredRuleFile:
    path: Path
    kind: str  # "AGENTS.md" | "CLAUDE.md"
    size_bytes: int
    inline_content: str | None  # populated if <= 4 KB and kind == "CLAUDE.md"
    headings: tuple[str, ...]  # H1/H2 headings when > 4 KB
    skipped_native: bool  # True when AGENTS.md wins (Neo/Codex read natively)


def _extract_headings(text: str) -> tuple[str, ...]:
    headings: list[str] = []
    for line in text.splitlines():
        m = re.match(r"^(#{1,2})\s+(.+?)\s*$", line)
        if m:
            headings.append(f"{m.group(1)} {m.group(2)}")
    return tuple(headings)


def discover_repo_rules(workdir: Path, repo_root: Path) -> list[DiscoveredRuleFile]:
    """Scan upward from workdir to repo_root inclusive.

    When both AGENTS.md and CLAUDE.md exist in the same directory, AGENTS.md
    takes precedence (marked skipped_native=True so Neo/Codex don't get
    duplicate injection). Returned ordered from repo_root down to workdir.
    """
    wd = workdir.resolve()
    root = repo_root.resolve()
    dirs: list[Path] = []
    cur = wd
    while True:
        dirs.append(cur)
        if cur == root or cur.parent == cur:
            break
        cur = cur.parent
    dirs.reverse()

    found: list[DiscoveredRuleFile] = []
    for d in dirs:
        agents_md = d / "AGENTS.md"
        claude_md = d / "CLAUDE.md"
        if agents_md.is_file():
            size = agents_md.stat().st_size
            found.append(
                DiscoveredRuleFile(
                    path=agents_md,
                    kind="AGENTS.md",
                    size_bytes=size,
                    inline_content=None,
                    headings=(),
                    skipped_native=True,
                )
            )
            continue
        if claude_md.is_file():
            raw = claude_md.read_bytes()
            size = len(raw)
            text = raw.decode("utf-8", errors="replace")
            if size <= INLINE_MAX_BYTES:
                found.append(
                    DiscoveredRuleFile(
                        path=claude_md,
                        kind="CLAUDE.md",
                        size_bytes=size,
                        inline_content=text,
                        headings=(),
                        skipped_native=False,
                    )
                )
            else:
                found.append(
                    DiscoveredRuleFile(
                        path=claude_md,
                        kind="CLAUDE.md",
                        size_bytes=size,
                        inline_content=None,
                        headings=_extract_headings(text),
                        skipped_native=False,
                    )
                )
    return found


def build_rules_preamble(rules: list[DiscoveredRuleFile], driver: str) -> str:
    """Build briefing preamble for workers.

    Claude Code natively reads CLAUDE.md, whereas agy/codex natively read
    AGENTS.md. For non-Claude drivers we inject discovered CLAUDE.md files
    (inline <= 4KB; path + TOC + redlines if > 4KB).
    """
    sections: list[str] = []
    for r in rules:
        if r.skipped_native:
            continue
        if driver == "claude" and r.kind == "CLAUDE.md":
            # Claude reads CLAUDE.md natively when not in bare mode; still append redlines.
            continue
        if r.inline_content is not None:
            sections.append(
                f"### Repository Instructions ({r.path})\n\n{r.inline_content.strip()}"
            )
        else:
            toc = "\n".join(f"- {h}" for h in r.headings) if r.headings else "- (No H1/H2 headings)"
            sections.append(
                f"### Large Repository Instructions ({r.path}, {r.size_bytes} bytes)\n"
                f"Read the relevant sections of `{r.path}` before editing.\n"
                f"Table of Contents:\n{toc}\n\n"
                f"{COMPACT_SAFETY_REDLINES.strip()}"
            )
    if not sections:
        return COMPACT_SAFETY_REDLINES.strip()
    return "\n\n---\n\n".join(sections)
