"""Unified low-latency hook entrypoint for AGY and Claude Code principle reminders.

Invoked explicitly via the venv Mach-O Python interpreter (never direct shebang exec):
    /Users/hft/Proj/mcp/.venv/bin/python /Users/hft/Proj/mcp/src/agent_broker/principle_hook.py <mode>

Modes:
    agy               AGY main-chat PreInvocation (default interval=8)
    agy-worker        AGY agent-broker worker PreInvocation (default interval=12)
    claude-compact    Claude Code SessionStart (matcher="compact")
    claude-post-tool  Claude Code PostToolUse (default interval=8)

Quiet steps import ONLY minimal stdlib modules (no filesystem repo scan). State is
stored in a single ``state.json`` protected by a single permanent, never-unlinked
``.lock`` file via ``fcntl.flock`` and atomic ``os.replace``.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sys
import time
from typing import Any


DEFAULT_INTERVALS: dict[str, int] = {
    "agy": 8,
    "agy-worker": 12,
    "claude-post-tool": 8,
}
STATE_TTL_SECONDS = 7 * 86400
GC_INTERVAL_SECONDS = 86400


def _default_cache_dir() -> str:
    env_dir = os.environ.get("PRINCIPLE_REMINDER_CACHE_DIR", "").strip()
    if env_dir:
        return os.path.expanduser(env_dir)
    return os.path.join(os.path.expanduser("~"), ".cache", "agent-broker-hooks")


def _parse_interval(mode: str) -> int:
    default_n = DEFAULT_INTERVALS.get(mode, 8)
    raw = os.environ.get("PRINCIPLE_REMINDER_INTERVAL", "").strip()
    if not raw:
        return default_n
    try:
        val = int(raw)
        return max(0, val)
    except ValueError:
        return default_n


def _session_key(engine: str, session_id: str) -> str:
    digest = hashlib.sha256(session_id.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{engine}_{digest}"


def _fresh_state(now: int) -> dict[str, Any]:
    return {"last_gc_at": now, "sessions": {}}


def _load_state_or_reset(state_path: str, now: int) -> dict[str, Any]:
    if not os.path.exists(state_path):
        return _fresh_state(now)
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            obj = json.load(f)
        if (
            not isinstance(obj, dict)
            or not isinstance(obj.get("sessions"), dict)
            or not isinstance(obj.get("last_gc_at", 0), int)
        ):
            return _fresh_state(now)
        return obj
    except Exception:
        # Self-heal malformed/corrupted state.json under the permanent lock
        return _fresh_state(now)


def _prune_expired_in_memory(state: dict[str, Any], now: int) -> None:
    last_gc = int(state.get("last_gc_at", 0))
    if now - last_gc < GC_INTERVAL_SECONDS:
        return
    cutoff = now - STATE_TTL_SECONDS
    sessions = state.get("sessions", {})
    expired = [
        k
        for k, v in sessions.items()
        if not isinstance(v, dict) or int(v.get("updated_at", 0)) < cutoff
    ]
    for k in expired:
        sessions.pop(k, None)
    state["last_gc_at"] = now


def _write_state_atomic(cache_dir: str, state_path: str, state: dict[str, Any]) -> None:
    tmp_path = os.path.join(cache_dir, f".state.{os.getpid()}.{time.time_ns()}.tmp")
    with open(tmp_path, "w", encoding="utf-8") as tf:
        json.dump(state, tf, separators=(",", ":"))
    os.replace(tmp_path, state_path)


def update_counter(
    cache_dir: str,
    key: str,
    *,
    reset: bool = False,
    now: int | None = None,
) -> int:
    """Atomically increment or reset ``key`` in ``state.json`` under permanent ``.lock``."""
    ts = int(time.time()) if now is None else int(now)
    os.makedirs(cache_dir, exist_ok=True)
    lock_path = os.path.join(cache_dir, ".lock")
    state_path = os.path.join(cache_dir, "state.json")

    with open(lock_path, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            state = _load_state_or_reset(state_path, ts)
            _prune_expired_in_memory(state, ts)
            sessions: dict[str, Any] = state["sessions"]
            if reset:
                new_count = 0
            else:
                prev = sessions.get(key)
                prev_count = int(prev.get("count", 0)) if isinstance(prev, dict) else 0
                new_count = prev_count + 1
            sessions[key] = {"count": new_count, "updated_at": ts}
            _write_state_atomic(cache_dir, state_path, state)
            return new_count
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _extract_cwd(mode: str, payload: dict[str, Any]) -> str | None:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return cwd.strip()
    if mode in ("agy", "agy-worker"):
        ws = payload.get("workspacePaths")
        if isinstance(ws, list) and ws and isinstance(ws[0], str) and ws[0].strip():
            return ws[0].strip()
    return None


def _render_card_lazy(cwd: str, repo_root: str | None) -> str | None:
    from pathlib import Path
    from agent_broker.principles import render_principle_card

    rr = Path(repo_root) if repo_root else None
    return render_principle_card(Path(cwd), repo_root=rr)


def _silent_output(mode: str) -> str:
    return "{}\n" if mode in ("agy", "agy-worker") else ""


def handle_hook(
    mode: str,
    raw_stdin: str,
    *,
    repo_root: str | None = None,
    cache_dir: str | None = None,
    now: int | None = None,
) -> str:
    """Process one hook invocation and return exact stdout string (fail-open)."""
    if mode not in ("agy", "agy-worker", "claude-compact", "claude-post-tool"):
        return ""

    try:
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            return _silent_output(mode)
    except Exception:
        return _silent_output(mode)

    interval = _parse_interval(mode)
    if mode != "claude-compact" and interval <= 0:
        return _silent_output(mode)

    cdir = cache_dir if cache_dir else _default_cache_dir()

    try:
        if mode in ("agy", "agy-worker"):
            conv_id = str(payload.get("conversationId") or "").strip()
            if not conv_id:
                return "{}\n"
            count = update_counter(cdir, _session_key(mode, conv_id), reset=False, now=now)
            if count <= 0 or (count % interval) != 0:
                return "{}\n"
            cwd = _extract_cwd(mode, payload)
            if not cwd:
                return "{}\n"
            card = _render_card_lazy(cwd, repo_root)
            if not card:
                return "{}\n"
            return (
                json.dumps(
                    {"injectSteps": [{"systemMessage": {"systemMessage": card}}]},
                    ensure_ascii=False,
                )
                + "\n"
            )

        if mode == "claude-compact":
            source = payload.get("source")
            if source is not None and str(source) != "compact":
                return ""
            # Note: even if PRINCIPLE_REMINDER_INTERVAL=0, explicitly respect 0 as disabled
            if os.environ.get("PRINCIPLE_REMINDER_INTERVAL", "").strip() == "0":
                return ""
            sess_id = str(payload.get("session_id") or "").strip()
            if sess_id:
                update_counter(cdir, _session_key("claude", sess_id), reset=True, now=now)
            cwd = _extract_cwd(mode, payload)
            if not cwd:
                return ""
            card = _render_card_lazy(cwd, repo_root)
            if not card:
                return ""
            return (
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "SessionStart",
                            "additionalContext": card,
                        }
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )

        if mode == "claude-post-tool":
            sess_id = str(payload.get("session_id") or "").strip()
            if not sess_id:
                return ""
            count = update_counter(cdir, _session_key("claude", sess_id), reset=False, now=now)
            if count <= 0 or (count % interval) != 0:
                return ""
            cwd = _extract_cwd(mode, payload)
            if not cwd:
                return ""
            card = _render_card_lazy(cwd, repo_root)
            if not card:
                return ""
            return (
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PostToolUse",
                            "additionalContext": card,
                        }
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    except Exception:
        return _silent_output(mode)

    return _silent_output(mode)


def _parse_argv(argv: list[str]) -> tuple[str, str | None, str | None]:
    if not argv:
        return "", None, None
    mode = argv[0]
    repo_root: str | None = None
    cache_dir: str | None = None
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg == "--repo-root" and i + 1 < len(argv):
            repo_root = argv[i + 1]
            i += 2
        elif arg == "--cache-dir" and i + 1 < len(argv):
            cache_dir = argv[i + 1]
            i += 2
        else:
            i += 1
    return mode, repo_root, cache_dir


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    mode, repo_root, cache_dir = _parse_argv(args)
    try:
        raw = sys.stdin.read()
    except Exception:
        raw = ""
    out = handle_hook(mode, raw, repo_root=repo_root, cache_dir=cache_dir)
    if out:
        sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
