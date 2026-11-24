#!/usr/bin/env python3
"""Antigravity (agy) lifecycle hook: sync conversation title to tmux pane_title.

Fires on SessionStart, PreInvocation, and Stop so tmux window tabs display the
conversation topic just like Claude Code. Strictly a no-op inside agent-broker
workers (AGENT_BROKER_WORKER=1) or outside tmux.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.parse


def _emit_response(hook_event: str) -> None:
    if hook_event == "Stop":
        print(json.dumps({"decision": "allow"}))
    elif hook_event == "PreInvocation":
        print(json.dumps({"injectSteps": [], "terminationBehavior": ""}))
    else:
        print(json.dumps({"injectSteps": []}))


def _clean_title(text: str, max_len: int = 40) -> str:
    if not text:
        return ""
    for line in re.split(r"[\r\n]+", text):
        s = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", line)
        s = re.sub(r"^[✳✶✻✽✢·#>*\-\s]+", "", s)
        s = " ".join(s.split()).strip()
        if s:
            return s if len(s) <= max_len else s[: max_len - 2].rstrip() + ".."
    return ""


def _lookup_summary_title(conversation_id: str) -> str:
    if not conversation_id:
        return ""
    db_path = os.path.expanduser("~/.gemini/antigravity-cli/conversation_summaries.db")
    if not os.path.isfile(db_path):
        return ""
    uri = "file:" + urllib.parse.quote(db_path, safe="/") + "?mode=ro"
    conn = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.3)
        row = conn.execute(
            "SELECT title FROM conversation_summaries WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
        if row and row[0]:
            return str(row[0])
    except Exception:
        return ""
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return ""


def main() -> int:
    raw = sys.stdin.read()
    try:
        ev = json.loads(raw) if raw.strip() else {}
    except Exception:
        ev = {}

    hook_event = str(ev.get("hookEventName") or "")
    pane = os.environ.get("TMUX_PANE", "").strip()

    if os.environ.get("AGENT_BROKER_WORKER") != "1" and pane:
        conv_id = str(ev.get("conversationId") or "").strip()
        last_input = str(ev.get("lastUserInput") or "")
        cwd = str(ev.get("cwd") or "")
        try:
            title = _clean_title(_lookup_summary_title(conv_id))
            if not title:
                title = _clean_title(last_input, max_len=28)
            if not title and cwd:
                title = _clean_title(os.path.basename(cwd.rstrip("/")), max_len=28)
            if title:
                subprocess.run(
                    ["tmux", "select-pane", "-t", pane, "-T", f"\u2733 {title}"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=0.5,
                    check=False,
                )
        except Exception:
            pass

    _emit_response(hook_event)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
