"""Human-readable task titles and live NDJSON progress formatting for agy, claude, and codex workers."""

from __future__ import annotations

import codecs
import json
import math
import os
from pathlib import Path
import re
from typing import Any


_LEADING_TITLE_CHARS_RE = re.compile(r"^[\s#\-*]+")
# 7-bit & 8-bit control strings: OSC, DCS, SOS, PM, APC (terminated by BEL, 7-bit ST, or 8-bit ST)
_ANSI_CTRL_STRING_RE = re.compile(r"(?:\x1b[\]PX^_]|[\x90\x98\x9d\x9e\x9f])[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)")
# 7-bit & 8-bit CSI sequences (including private parameter bytes like '>', '?', '=')
_ANSI_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
# 2-byte/3-byte ESC sequences including charset designators like ESC(B, ESC(0, ESC c
_ANSI_ESC_SEQ_RE = re.compile(r"\x1b[ -/]*[0-~]")
_WHITESPACE_CTRL_RE = re.compile(r"[\t\n\r\f\v\u2028\u2029]+")
_NON_NL_WHITESPACE_CTRL_RE = re.compile(r"[\t\f\v\u2028\u2029]+")
# Leftover non-whitespace C0 (0x00-0x1f), DEL (0x7f), and C1 (0x80-0x9f) control characters
_NON_WS_CTRL_RE = re.compile(r"[\x00-\x08\x0e-\x1f\x7f-\x9f]")
_NEWLINE_SPLIT_RE = re.compile(r"[\r\n]+")


def _strip_terminal_controls(text: str, *, preserve_newlines: bool = False) -> str:
    """Strip ANSI CSI/OSC/DCS/SOS/PM/APC/ESC sequences and C0/DEL/C1 control chars."""
    s = _ANSI_CTRL_STRING_RE.sub("", text)
    s = _ANSI_CSI_RE.sub("", s)
    s = _ANSI_ESC_SEQ_RE.sub("", s)
    if preserve_newlines:
        s = _NON_NL_WHITESPACE_CTRL_RE.sub(" ", s)
        s = _NON_WS_CTRL_RE.sub("", s)
        return s
    s = _WHITESPACE_CTRL_RE.sub(" ", s)
    s = _NON_WS_CTRL_RE.sub("", s)
    return " ".join(s.split())


def _sanitize_terminal_text(text: str) -> str:
    """Strip ANSI CSI/OSC/DCS/SOS/PM/APC/ESC sequences and C0/DEL/C1 control chars."""
    return _strip_terminal_controls(text, preserve_newlines=False)


def _truncate(text: str, max_len: int) -> str:
    collapsed = _sanitize_terminal_text(text)
    if max_len <= 0:
        return ""
    if len(collapsed) <= max_len:
        return collapsed
    if max_len == 1:
        return "…"
    return collapsed[: max_len - 1].rstrip() + "…"


def _short_path(path_str: str, max_len: int = 48) -> str:
    raw = _sanitize_terminal_text(path_str).rstrip("/\\")
    if not raw:
        return ""
    parts = [p for p in re.split(r"[/\\]+", raw) if p]
    if not parts:
        return raw
    if len(parts) == 1:
        return _truncate(parts[0], max_len)
    tail2 = f"{parts[-2]}/{parts[-1]}"
    if len(tail2) <= max_len:
        return tail2
    return _truncate(parts[-1], max_len)


def _coerce_args_dict(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        s = raw_args.strip()
        if s.startswith("{"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
    return {}


def _safe_duration_seconds(val: Any, *, divisor: float = 1.0) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    try:
        dur = float(val) / divisor
    except (OverflowError, ValueError, TypeError):
        return None
    if not math.isfinite(dur) or dur < 0.0 or dur > 1e7:
        return None
    return dur


_BOILERPLATE_PREFIXES = (
    "注意：",
    "注意:",
    "note:",
    "warning:",
    "important:",
    "reminder:",
    "rules:",
    "規則：",
    "規則:",
    "system:",
    "do not ",
    "---",
    "===",
)


def _is_boilerplate_line(raw_line: str, cleaned: str) -> bool:
    raw_lower = raw_line.strip().lower()
    cleaned_lower = cleaned.lower()
    return raw_lower.startswith(_BOILERPLATE_PREFIXES) or cleaned_lower.startswith(_BOILERPLATE_PREFIXES)


def derive_task_title(prompt: str | None, max_len: int = 44) -> str:
    """Extract a concise single-line, terminal-safe title from the first meaningful line of a prompt."""
    if not prompt or not isinstance(prompt, str):
        return "(untitled)"
    sanitized = _strip_terminal_controls(prompt, preserve_newlines=True)
    first_non_empty: str | None = None
    for line in _NEWLINE_SPLIT_RE.split(sanitized):
        cleaned = _LEADING_TITLE_CHARS_RE.sub("", line).strip()
        cleaned = " ".join(cleaned.split())
        if not cleaned:
            continue
        if first_non_empty is None:
            first_non_empty = cleaned
        if not _is_boilerplate_line(line, cleaned):
            return _truncate(cleaned, max_len)
    if first_non_empty is not None:
        return _truncate(first_non_empty, max_len)
    return "(untitled)"


def _format_agy_tool(tool_name: str, args: dict[str, Any]) -> str:
    if tool_name in (
        "read_file",
        "write_file",
        "edit_file",
        "view_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
    ):
        for key in ("Path", "path", "file_path", "TargetFile", "AbsolutePath"):
            val = args.get(key)
            if val:
                short = _short_path(str(val))
                if short:
                    return f"tool: {tool_name} {short}"
        return f"tool: {tool_name}"

    if tool_name == "run_command":
        for key in ("CommandLine", "command", "cmd"):
            val = args.get(key)
            if val:
                cmd = _truncate(str(val), 60)
                if cmd:
                    return f"tool: run_command {cmd}"
        return "tool: run_command"

    return f"tool: {tool_name}"


def _format_agy_event(ev: dict[str, Any]) -> str | None:
    event = ev.get("event")
    if event == "init":
        init_obj = ev.get("init") if isinstance(ev.get("init"), dict) else {}
        model = init_obj.get("model") or ev.get("model")
        model_s = _sanitize_terminal_text(str(model)) if model else ""
        return f"init model={model_s}" if model_s else "init"

    if event == "step_update":
        payload = ev.get("step_update")
        if not isinstance(payload, dict):
            payload = ev.get("step")
        if not isinstance(payload, dict):
            payload = ev

        step_type = str(payload.get("step_type") or ev.get("step_type") or "").strip().lower()
        state = str(payload.get("state") or ev.get("state") or "").strip().upper()

        if step_type == "tool" and state == "ACTIVE":
            tool_info = payload.get("tool_info") if isinstance(payload.get("tool_info"), dict) else {}
            if not tool_info and isinstance(ev.get("tool_info"), dict):
                tool_info = ev["tool_info"]
            tool_obj = payload.get("tool")
            if not isinstance(tool_obj, dict):
                tool_obj = payload.get("tool_call") if isinstance(payload.get("tool_call"), dict) else tool_info
            tool_name = (
                payload.get("tool_name")
                or tool_obj.get("name")
                or tool_obj.get("tool_name")
                or tool_info.get("name")
                or tool_info.get("tool_name")
                or payload.get("name")
                or (payload.get("tool") if isinstance(payload.get("tool"), str) else None)
                or ev.get("tool_name")
                or "unknown"
            )
            tool_name_str = _sanitize_terminal_text(str(tool_name)) or "unknown"

            raw_args: Any = None
            for src in (payload, tool_obj, tool_info, ev):
                for key in ("tool_args", "args", "arguments", "input", "parameters"):
                    if key in src and src[key] is not None:
                        raw_args = src[key]
                        break
                if raw_args is not None:
                    break
            return _format_agy_tool(tool_name_str, _coerce_args_dict(raw_args))

        if step_type == "agent_response" and state == "DONE":
            dur_s: float | None = None
            for key in ("duration_s", "duration_seconds", "duration"):
                val = payload.get(key) if payload.get(key) is not None else ev.get(key)
                dur_s = _safe_duration_seconds(val)
                if dur_s is not None:
                    break
            if dur_s is None:
                val_ms = (
                    payload.get("duration_ms")
                    if payload.get("duration_ms") is not None
                    else ev.get("duration_ms")
                )
                dur_s = _safe_duration_seconds(val_ms, divisor=1000.0)
            if dur_s is not None:
                return f"thinking/response ({dur_s:.1f}s)"
            return "thinking/response"

        return None

    if event == "result":
        res = ev.get("result") if isinstance(ev.get("result"), dict) else ev
        status = res.get("status") or ev.get("status") or "unknown"
        status_s = _sanitize_terminal_text(str(status)) or "unknown"
        return f"result status={status_s}"

    return None


def _format_claude_or_codex_event(ev: dict[str, Any]) -> str | None:
    etype = ev.get("type")

    # --- Claude stream-json events ---
    if etype == "system" and ev.get("subtype") == "init":
        model = ev.get("model")
        model_s = _sanitize_terminal_text(str(model)) if model else ""
        return f"init model={model_s}" if model_s else "init"

    if etype == "assistant":
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else ev
        content = msg.get("content")
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                name = _sanitize_terminal_text(str(block.get("name") or "unknown")) or "unknown"
                inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                arg = ""
                for key in ("file_path", "path", "notebook_path"):
                    if inp.get(key):
                        arg = _short_path(str(inp[key]))
                        break
                if not arg:
                    for key in ("command", "cmd"):
                        if inp.get(key):
                            arg = _truncate(str(inp[key]), 60)
                            break
                if not arg:
                    for key in ("pattern", "query", "glob"):
                        if inp.get(key):
                            arg = _truncate(str(inp[key]), 60)
                            break
                parts.append(f"tool: {name} {arg}" if arg else f"tool: {name}")
            if parts:
                return "; ".join(parts)
        return None

    if etype == "result":
        is_error = bool(ev.get("is_error", False))
        return f"result is_error={is_error}"

    # --- Codex --json & MiniMax mcode stream-json events ---
    if etype == "thread.started":
        return "thread started"

    if etype == "exec.started":
        return "mcode exec started"

    if etype in ("item.started", "item.completed"):
        item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
        itype = str(item.get("type") or "").strip()

        if itype == "tool_call":
            tc = item.get("toolCall") if isinstance(item.get("toolCall"), dict) else {}
            if etype != "item.completed":
                return None
            tname = _sanitize_terminal_text(str(tc.get("name") or "tool")) or "tool"
            inp = tc.get("input") if isinstance(tc.get("input"), dict) else {}
            arg = ""
            for key in ("path", "file_path"):
                if inp.get(key):
                    arg = _short_path(str(inp[key]))
                    break
            if not arg and inp.get("command"):
                arg = _truncate(str(inp["command"]), 60)
            if not arg and inp.get("description"):
                arg = _truncate(str(inp["description"]), 60)
            return f"tool: {tname} {arg}" if arg else f"tool: {tname}"

        if itype == "command_execution":
            cmd = _sanitize_terminal_text(str(item.get("command") or item.get("cmd") or ""))
            if etype == "item.started":
                return f"cmd: {_truncate(cmd, 60)}" if cmd else "cmd"
            ec = item.get("exit_code")
            if ec is not None and not isinstance(ec, bool):
                ec_s = _sanitize_terminal_text(str(ec))
                return f"cmd done (exit={ec_s}): {_truncate(cmd, 50)}" if cmd else f"cmd done (exit={ec_s})"
            return f"cmd done: {_truncate(cmd, 55)}" if cmd else "cmd done"

        if itype == "file_change":
            paths: list[str] = []
            changes = item.get("changes")
            if isinstance(changes, list):
                for ch in changes:
                    if isinstance(ch, dict) and ch.get("path"):
                        p_s = _short_path(str(ch["path"]))
                        if p_s:
                            paths.append(p_s)
                    elif isinstance(ch, str) and ch.strip():
                        p_s = _short_path(ch.strip())
                        if p_s:
                            paths.append(p_s)
            else:
                p = item.get("path") or item.get("file_path")
                if p:
                    p_s = _short_path(str(p))
                    if p_s:
                        paths.append(p_s)
            summary_paths = ", ".join(paths[:3])
            if len(paths) > 3:
                summary_paths += f" (+{len(paths) - 3})"
            if etype == "item.completed" and item.get("status"):
                st = _sanitize_terminal_text(str(item["status"]))
                if st:
                    return f"file_change ({st}): {summary_paths}" if summary_paths else f"file_change ({st})"
            return f"file_change: {summary_paths}" if summary_paths else "file_change"

        if itype == "agent_message":
            raw_msg = item.get("text")
            if raw_msg is None and etype == "item.completed":
                raw_msg = item.get("content")
            text = _sanitize_terminal_text(str(raw_msg or ""))
            if text:
                return f"agent: {_truncate(text, 80)}"
            return None

        return None

    if etype == "turn.completed":
        return "turn completed"

    if etype == "turn.failed":
        err = ev.get("error")
        if isinstance(err, dict):
            msg_val = err.get("message") or str(err)
        else:
            msg_val = err or ev.get("message")
        msg_s = _truncate(str(msg_val), 80) if msg_val else ""
        return f"turn failed: {msg_s}" if msg_s else "turn failed"

    if etype == "error":
        err = ev.get("message") or ev.get("error")
        if isinstance(err, dict):
            msg_val = err.get("message") or str(err)
        else:
            msg_val = err
        msg_s = _truncate(str(msg_val), 80) if msg_val else ""
        return f"error: {msg_s}" if msg_s else "error"

    return None


def format_event_pretty(raw_line: str) -> str | None:
    """Parse a single NDJSON line from agy/claude/codex and return a short terminal-safe string or None."""
    try:
        if not isinstance(raw_line, str):
            return None
        line = raw_line.strip()
        if not line.startswith("{"):
            return None
        ev = json.loads(line)
        if not isinstance(ev, dict):
            return None

        out: str | None = None
        if "event" in ev:
            out = _format_agy_event(ev)
        elif "type" in ev:
            out = _format_claude_or_codex_event(ev)
        if out is None:
            return None
        sanitized = _sanitize_terminal_text(out)
        return sanitized if sanitized else None
    except Exception:
        return None


def extract_latest_progress(log_path: Path, max_tail_bytes: int = 65536) -> str | None:
    """Read up to the last `max_tail_bytes` of `log_path` and return the newest pretty progress event."""
    path = Path(log_path)
    try:
        if not path.is_file():
            return None
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - max_tail_bytes)
            f.seek(start)
            data = f.read(max_tail_bytes)
    except OSError:
        return None

    if not data:
        return None
    if start > 0:
        nl = data.find(b"\n")
        if nl != -1:
            data = data[nl + 1 :]
    text = data.decode("utf-8", errors="replace")
    for line in reversed(text.split("\n")):
        if line.endswith("\r"):
            line = line[:-1]
        pretty = format_event_pretty(line)
        if pretty is not None:
            return pretty
    return None


class IncrementalLogTailer:
    """Stateful bounded incremental reader for NDJSON stdout logs yielding deduplicated progress messages."""

    def __init__(
        self,
        path: Path,
        offset: int = 0,
        partial: str = "",
        *,
        max_chunk_bytes: int = 65536,
        max_partial_bytes: int = 131072,
    ) -> None:
        self.path: Path = Path(path)
        self.offset: int = offset
        self.partial: str = partial
        self.max_chunk_bytes: int = max(1, int(max_chunk_bytes))
        self.max_partial_bytes: int = max(1, int(max_partial_bytes))
        self._discarding_oversized: bool = False
        self._has_more: bool = False
        self._last_message: str | None = None
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def _emit_line(self, line: str, events: list[str]) -> None:
        if line.endswith("\r"):
            line = line[:-1]
        msg = format_event_pretty(line)
        if msg is not None and msg != self._last_message:
            self._last_message = msg
            events.append(msg)

    def poll(self, *, flush_partial: bool = False) -> list[str]:
        """Read up to `max_chunk_bytes` newly appended bytes and return deduplicated formatted events."""
        raw = b""
        eof_reached = True
        try:
            if self.path.is_file():
                with open(self.path, "rb") as f:
                    f.seek(0, os.SEEK_END)
                    size = f.tell()
                    if size < self.offset:
                        self.offset = 0
                        self.partial = ""
                        self._discarding_oversized = False
                        self._decoder.reset()
                    if size > self.offset:
                        f.seek(self.offset)
                        raw = f.read(self.max_chunk_bytes)
                        self.offset += len(raw)
                        eof_reached = self.offset >= size
        except OSError:
            return []

        self._has_more = not eof_reached
        finalize = flush_partial and eof_reached
        chunk = self._decoder.decode(raw, final=finalize) if (raw or finalize) else ""

        events: list[str] = []
        if not chunk and not self.partial:
            if finalize:
                self._discarding_oversized = False
            return events

        buf = chunk if self._discarding_oversized else (self.partial + chunk)
        parts = buf.split("\n")

        if len(parts) == 1:
            # No newline seen in this chunk
            if finalize:
                if not self._discarding_oversized and parts[0]:
                    self._emit_line(parts[0], events)
                self.partial = ""
                self._discarding_oversized = False
                return events

            if self._discarding_oversized:
                self.partial = ""
            elif len(parts[0].encode("utf-8", errors="ignore")) > self.max_partial_bytes:
                self.partial = ""
                self._discarding_oversized = True
            else:
                self.partial = parts[0]
            return events

        # At least one '\n' was found
        start_idx = 0
        if self._discarding_oversized:
            # Drop the remainder of the oversized line up to the first '\n'
            self._discarding_oversized = False
            start_idx = 1

        for ln in parts[start_idx:-1]:
            self._emit_line(ln, events)

        tail = parts[-1]
        if finalize:
            if tail:
                self._emit_line(tail, events)
            self.partial = ""
            self._discarding_oversized = False
        elif len(tail.encode("utf-8", errors="ignore")) > self.max_partial_bytes:
            self.partial = ""
            self._discarding_oversized = True
        else:
            self.partial = tail
        return events

    def drain(self, *, max_chunks: int | None = None, flush_partial: bool = True) -> list[str]:
        """Drain remaining unread chunks up to `max_chunks` (or EOF when None)."""
        collected: list[str] = []
        chunks_read = 0
        while True:
            batch = self.poll(flush_partial=flush_partial)
            if batch:
                collected.extend(batch)
            chunks_read += 1
            if not self._has_more:
                break
            if max_chunks is not None and chunks_read >= max_chunks:
                break
        return collected
