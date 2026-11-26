"""Pure CLAUDE.md / AGENTS.md norm discovery and prompt header formatting (§4.4)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re


INLINE_MAX_BYTES = 12288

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
    kind: str  # "AGENTS.md" | "CLAUDE.md" | "rules_doc"
    size_bytes: int
    inline_content: str | None  # populated if <= INLINE_MAX_BYTES
    headings: tuple[str, ...]  # H1/H2 headings when > INLINE_MAX_BYTES
    skipped_native: bool  # False for AGENTS.md so ALL drivers (incl. Claude --safe-mode) receive it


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
    takes precedence and is ALWAYS read (inline <= INLINE_MAX_BYTES, else
    headings) so every driver — including Claude under ``--safe-mode`` —
    strictly receives the repository AGENTS rules. Any ``rules/*.md`` files
    under ``repo_root/rules`` are also discovered and listed for mandatory
    reading. Returned ordered from repo_root down to workdir.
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
        target = agents_md if agents_md.is_file() else (claude_md if claude_md.is_file() else None)
        if target is None:
            continue
        kind = "AGENTS.md" if target == agents_md else "CLAUDE.md"
        raw = target.read_bytes()
        size = len(raw)
        text = raw.decode("utf-8", errors="replace")
        if size <= INLINE_MAX_BYTES:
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

    rules_dir = root / "rules"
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
    return found


def build_rules_preamble(rules: list[DiscoveredRuleFile], driver: str) -> str:
    """Build mandatory briefing preamble for workers across ALL drivers.

    Always injects discovered AGENTS.md (and CLAUDE.md when no AGENTS.md exists
    in that directory) plus a mandatory reading list of ``rules/*.md`` files,
    followed by fixed repository redlines.
    """
    _ = driver
    sections: list[str] = []
    rules_docs: list[DiscoveredRuleFile] = []
    for r in rules:
        if r.skipped_native:
            continue
        if r.kind == "rules_doc":
            rules_docs.append(r)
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
