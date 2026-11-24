#!/usr/bin/env bash
# Antigravity (agy) lifecycle hook: sync current conversation title to tmux pane_title
# so tmux window tabs display the conversation topic (matching Claude Code's behavior).
# Fires on SessionStart, PreInvocation, and Stop; strictly no-op inside workers or outside tmux.
set -euo pipefail

# Never touch tmux titles inside agent-broker worker subprocesses.
if [ "${AGENT_BROKER_WORKER:-0}" = "1" ] || [ -z "${TMUX_PANE:-}" ]; then
  # Still emit valid hook response matching event contract.
  /usr/bin/python3 -B -c '
import json, sys
try:
    ev = json.loads(sys.stdin.read() or "{}")
except Exception:
    ev = {}
name = str(ev.get("hookEventName") or "")
if name == "Stop":
    print(json.dumps({"decision": "allow"}))
elif name == "PreInvocation":
    print(json.dumps({"injectSteps": [], "terminationBehavior": ""}))
else:
    print(json.dumps({"injectSteps": []}))
'
  exit 0
fi

/usr/bin/python3 -B - <<'PY'
import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.parse

raw = sys.stdin.read()
try:
    ev = json.loads(raw) if raw.strip() else {}
except Exception:
    ev = {}

hook_event = str(ev.get("hookEventName") or "")
conv_id = str(ev.get("conversationId") or "").strip()
last_input = str(ev.get("lastUserInput") or "")
cwd = str(ev.get("cwd") or "")
pane = os.environ.get("TMUX_PANE", "").strip()


def clean_title(text: str, max_len: int = 40) -> str:
    if not text:
        return ""
    for line in re.split(r"[\r\n]+", text):
        s = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", line)
        s = re.sub(r"^[✳✶✻✽✢·#>*\-\s]+", "", s)
        s = " ".join(s.split()).strip()
        if s:
            return s if len(s) <= max_len else s[: max_len - 2].rstrip() + ".."
    return ""


def lookup_summary_title(conversation_id: str) -> str:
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


try:
    title = clean_title(lookup_summary_title(conv_id))
    if not title:
        title = clean_title(last_input, max_len=28)
    if not title and cwd:
        title = clean_title(os.path.basename(cwd.rstrip("/")), max_len=28)
    if title and pane:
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

if hook_event == "Stop":
    print(json.dumps({"decision": "allow"}))
elif hook_event == "PreInvocation":
    print(json.dumps({"injectSteps": [], "terminationBehavior": ""}))
else:
    print(json.dumps({"injectSteps": []}))
PY
