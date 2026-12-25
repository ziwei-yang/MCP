"""Unified low-latency hook entrypoint for AGY and Claude Code principle reminders.

Invoked explicitly via the venv Mach-O Python interpreter (never direct shebang exec):
    /Users/hft/Proj/mcp/.venv/bin/python /Users/hft/Proj/mcp/src/agent_broker/principle_hook.py <mode>

Modes (periodic principle card):
    agy               AGY main-chat PreInvocation (default interval=8)
    agy-worker        AGY agent-broker worker PreInvocation (default interval=12)
    claude-compact    Claude Code SessionStart (matcher="compact")
    claude-post-tool  Claude Code PostToolUse (default interval=8)

Modes (action-triggered rule dictionary, see ``rule_dict.py``):
    agy-pre-tool      AGY PreToolUse: quiet ``{"decision":"allow"}`` / ``{"decision":"deny",...}``
    agy-stop          AGY Stop: quiet ``{"decision":"allow"}`` / ``{"decision":"continue",...}``
    claude-pre-tool   Claude Code PreToolUse: quiet ``""`` / permissionDecision deny
    claude-stop       Claude Code Stop: quiet ``""`` / ``{"decision":"block",...}``

Rule dictionary run mode (read every call, no lock): ``RULE_DICT_DISABLED=1`` ->
``legacy``; else ``PRINCIPLE_REMINDER_MODE`` (``legacy|observe|enforce``); else
the ``<cache>/rule_dict_mode`` file; else ``legacy``. ``legacy`` keeps the new
modes silent; ``observe`` only records redacted decisions to
``<cache>/observe.jsonl``; ``enforce`` blocks / injects dictionary entries and
silences the periodic card in repositories that have a dictionary.

Quiet steps for unrelated tools import ONLY minimal stdlib modules (no
filesystem repo scan). State is stored in a single ``state.json`` protected by
a single permanent, never-unlinked ``.lock`` file via ``fcntl.flock`` and
atomic ``os.replace``; dictionary files are always read outside the lock.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sys
import time
from typing import Any, Callable


DEFAULT_INTERVALS: dict[str, int] = {
    "agy": 8,
    "agy-worker": 12,
    "claude-post-tool": 8,
}
STATE_TTL_SECONDS = 7 * 86400
GC_INTERVAL_SECONDS = 86400
CLIENT_PIDS_TTL_SECONDS = 86400
_CLIENT_PIDS_MAX_DEPTH = 6
_CLIENT_PIDS_TIMEOUT_S = 0.3
_HOOK_TOTAL_BUDGET_S = 3.5

LEGACY_MODES = ("agy", "agy-worker", "claude-compact", "claude-post-tool")
RULE_DICT_MODES = ("agy-pre-tool", "agy-stop", "claude-pre-tool", "claude-stop")
RD_RUN_MODES = ("legacy", "observe", "enforce")
OBSERVE_MAX_BYTES = 8 * 1024 * 1024
MODE_FILE_MAX_BYTES = 64

_AGY_QUIET = "{}\n"
_AGY_STOP_ALLOW = '{"decision":"allow"}\n'

_AGY_EDIT_TOOLS = ("edit_file", "write_file")
_CLAUDE_EDIT_KEYS = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
_CLAUDE_DISPATCH_RE = re.compile(r"^mcp__agent[-_]broker__(create_task|reply_task)$")
_CLAUDE_WORKTREE_ACTION_RE = re.compile(r"^mcp__agent[-_]broker__worktree_action$")
_BROKER_SERVER = "agent-broker"
_VERIFY_ACTIONS = ("apply", "discard")


def _default_cache_dir() -> str:
    env_dir = os.environ.get("PRINCIPLE_REMINDER_CACHE_DIR", "").strip()
    if env_dir:
        return os.path.expanduser(env_dir)
    return os.path.join(os.path.expanduser("~"), ".cache", "agent-broker-hooks")


def _default_state_dir() -> str:
    env_dir = os.environ.get("AGENT_BROKER_STATE_DIR", "").strip()
    if env_dir:
        return os.path.abspath(os.path.expanduser(env_dir))
    return os.path.abspath(os.path.join(os.path.expanduser("~"), ".local", "state", "agent-broker"))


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


def _digest16(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8", errors="replace")).hexdigest()[:16]


def _session_key(engine: str, session_id: str) -> str:
    return f"{engine}_{_digest16(session_id)}"


def _rd_key(observe: bool, engine: str, session_id: str) -> str:
    return f"{'rdobs' if observe else 'rd'}:{engine}:{_digest16(session_id)}"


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
    expired = []
    for k, v in sessions.items():
        try:
            if not isinstance(v, dict) or int(v.get("updated_at", 0)) < cutoff:
                expired.append(k)
        except (TypeError, ValueError):
            expired.append(k)
    for k in expired:
        sessions.pop(k, None)
    state["last_gc_at"] = now


def _write_state_atomic(cache_dir: str, state_path: str, state: dict[str, Any]) -> None:
    tmp_path = os.path.join(cache_dir, f".state.{os.getpid()}.{time.time_ns()}.tmp")
    with open(tmp_path, "w", encoding="utf-8") as tf:
        json.dump(state, tf, separators=(",", ":"))
    os.replace(tmp_path, state_path)


def update_session(
    cache_dir: str,
    key: str,
    fn: Callable[[dict[str, Any]], Any],
    now: int | None = None,
) -> Any:
    """Read -> prune -> ``fn(session)`` -> stamp ``updated_at`` -> write, under the single ``.lock``."""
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
            prev = sessions.get(key)
            sess: dict[str, Any] = dict(prev) if isinstance(prev, dict) else {}
            result = fn(sess)
            sess["updated_at"] = ts
            sessions[key] = sess
            _write_state_atomic(cache_dir, state_path, state)
            return result
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def update_counter(
    cache_dir: str,
    key: str,
    *,
    reset: bool = False,
    now: int | None = None,
) -> int:
    """Atomically increment or reset ``key`` in ``state.json`` under permanent ``.lock``."""

    def _fn(sess: dict[str, Any]) -> int:
        new_count = 0 if reset else _int(sess.get("count", 0)) + 1
        sess.clear()
        sess["count"] = new_count
        return new_count

    return update_session(cache_dir, key, _fn, now)


def _int(val: Any) -> int:
    if isinstance(val, bool):
        return 0
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def _peek_session(cache_dir: str, key: str) -> dict[str, Any] | None:
    """Lock-free read of one session (``state.json`` is only ever replaced atomically)."""
    try:
        with open(os.path.join(cache_dir, "state.json"), "r", encoding="utf-8") as f:
            obj = json.load(f)
        sess = obj.get("sessions", {}).get(key) if isinstance(obj, dict) else None
        return sess if isinstance(sess, dict) else None
    except Exception:
        return None


def _resolve_rd_mode(cache_dir: str) -> str:
    if os.environ.get("RULE_DICT_DISABLED", "").strip() == "1":
        return "legacy"
    env_mode = os.environ.get("PRINCIPLE_REMINDER_MODE", "").strip().lower()
    if env_mode in RD_RUN_MODES:
        return env_mode
    try:
        with open(os.path.join(cache_dir, "rule_dict_mode"), "r", encoding="utf-8") as f:
            file_mode = f.read(MODE_FILE_MAX_BYTES).strip().lower()
        if file_mode in RD_RUN_MODES:
            return file_mode
    except (OSError, UnicodeDecodeError):
        pass
    return "legacy"


def _extract_cwd(mode: str, payload: dict[str, Any]) -> str | None:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return cwd.strip()
    if mode.startswith("agy"):
        ws = payload.get("workspacePaths")
        if isinstance(ws, list) and ws and isinstance(ws[0], str) and ws[0].strip():
            return ws[0].strip()
    return None


def _render_card_lazy(cwd: str, repo_root: str | None) -> str | None:
    from pathlib import Path
    from agent_broker.principles import render_principle_card

    rr = Path(repo_root) if repo_root else None
    return render_principle_card(Path(cwd), repo_root=rr)


def _load_dict_lazy(start: str | None, repo_root: str | None) -> Any:
    if not start:
        return None
    from pathlib import Path
    from agent_broker import rule_dict

    return rule_dict.load_dictionary_for(Path(start), Path(repo_root) if repo_root else None)


def _silent_output(mode: str) -> str:
    if mode in ("agy-stop", "agy-pre-tool"):
        return _AGY_STOP_ALLOW
    return _AGY_QUIET if mode in ("agy", "agy-worker") else ""


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False) + "\n"


# ---------------------------------------------------------------------------
# Argument coercion (AGY args may be JSON-encoded up to two levels)
# ---------------------------------------------------------------------------


def _maybe_json_value(v: str, depth: int = 0) -> Any:
    s = v.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            out = json.loads(s)
            if isinstance(out, str):
                return out
        except ValueError:
            pass
    elif len(s) >= 2 and s[0] == "{" and s[-1] == "}" and depth == 0:
        try:
            out = json.loads(s)
            if isinstance(out, dict):
                return _coerce_dict(out, depth + 1)
        except ValueError:
            pass
    return v


def _coerce_dict(obj: dict[str, Any], depth: int = 0) -> dict[str, Any]:
    return {k: (_maybe_json_value(v, depth) if isinstance(v, str) else v) for k, v in obj.items()}


def _coerce_args(args: Any) -> dict[str, Any] | None:
    obj = args
    for _ in range(2):
        if not isinstance(obj, str):
            break
        try:
            obj = json.loads(obj)
        except ValueError:
            return None
    if not isinstance(obj, dict):
        return None
    return _coerce_dict(obj)


def _arg(d: Any, key: str) -> Any:
    if not isinstance(d, dict):
        return None
    if key in d:
        return d[key]
    kl = key.lower()
    for k, v in d.items():
        if isinstance(k, str) and k.lower() == kl:
            return v
    return None


def _str_or_none(v: Any) -> str | None:
    return v.strip() if isinstance(v, str) and v.strip() else None


def _format_deny(engine: str, reason: str) -> str:
    if engine == "agy":
        return _dump({"decision": "deny", "reason": reason})
    return _dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    )


def _decode_agy_wa_value(v: Any, *, key_lower: str) -> Any:
    """Decode AGY-stringified scalar/list/null values for ``worktree_action`` arguments."""
    cur = v
    for _ in range(2):
        if not isinstance(cur, str):
            return cur
        s = cur.strip()
        if s == "null":
            return None
        if key_lower == "note":
            if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
                try:
                    out = json.loads(s)
                    if isinstance(out, str):
                        cur = out
                        continue
                except ValueError:
                    pass
            return cur
        if s == "true":
            return True
        if s == "false":
            return False
        if len(s) >= 2 and s[0] == "[" and s[-1] == "]":
            try:
                out = json.loads(s)
                if isinstance(out, list):
                    return out
            except ValueError:
                return cur
        if len(s) >= 2 and s[0] == "{" and s[-1] == "}":
            try:
                out = json.loads(s)
                if isinstance(out, dict):
                    return out
            except ValueError:
                return cur
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            try:
                out = json.loads(s)
                if isinstance(out, str):
                    cur = out
                    continue
            except ValueError:
                return cur
        return cur
    return cur


def _coerce_worktree_action_args(raw: Any) -> dict[str, Any] | None:
    obj = raw
    for _ in range(2):
        if not isinstance(obj, str):
            break
        try:
            obj = json.loads(obj)
        except ValueError:
            return None
    if not isinstance(obj, dict):
        return None
    return {
        k: _decode_agy_wa_value(v, key_lower=k.lower() if isinstance(k, str) else "")
        for k, v in obj.items()
    }


def _decode_bool_default_false(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if v is None:
        return False
    if isinstance(v, str):
        s = v.strip().lower()
        if s == "true":
            return True
        if s in ("false", "null", ""):
            return False
    return bool(v)


def _extract_apply_call(engine: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Pure-stdlib fast-path detector for MCP ``worktree_action(action='apply')``."""
    if engine == "claude":
        name = payload.get("tool_name")
        if not isinstance(name, str) or not _CLAUDE_WORKTREE_ACTION_RE.match(name):
            return None
        ti = payload.get("tool_input")
        if not isinstance(ti, dict) or ti.get("action") != "apply":
            return None
        raw_sha = ti.get("expected_patch_sha256")
        exp_sha = raw_sha.strip() if isinstance(raw_sha, str) and raw_sha.strip() else None
        raw_note = ti.get("note")
        return {
            "task_id": ti.get("task_id"),
            "expected_patch_sha256": exp_sha,
            "require_review_match": _decode_bool_default_false(ti.get("require_review_match")),
            "plan_paths": ti.get("plan_paths"),
            "apply_category": ti.get("apply_category"),
            "note": raw_note if isinstance(raw_note, str) else None,
        }

    tc = payload.get("toolCall")
    if not isinstance(tc, dict):
        return None
    name = tc.get("name")
    raw_inner: Any
    if name == "call_mcp_tool":
        args = _coerce_args(tc.get("args"))
        if (
            args is None
            or _arg(args, "ServerName") != _BROKER_SERVER
            or _arg(args, "ToolName") != "worktree_action"
        ):
            return None
        raw_inner = _arg(args, "Arguments")
    elif name == "worktree_action":
        raw_inner = tc.get("args")
    else:
        return None

    inner = _coerce_worktree_action_args(raw_inner)
    if inner is None or _arg(inner, "action") != "apply":
        return None
    raw_sha = _arg(inner, "expected_patch_sha256")
    exp_sha = raw_sha.strip() if isinstance(raw_sha, str) and raw_sha.strip() else None
    raw_note = _arg(inner, "note")
    return {
        "task_id": _arg(inner, "task_id"),
        "expected_patch_sha256": exp_sha,
        "require_review_match": _decode_bool_default_false(_arg(inner, "require_review_match")),
        "plan_paths": _arg(inner, "plan_paths"),
        "apply_category": _arg(inner, "apply_category"),
        "note": raw_note if isinstance(raw_note, str) else None,
    }


def _write_hook_rejection(
    db_path: str,
    *,
    task_id: str,
    turn_id: int,
    repo_root: str,
    patch_sha256: str,
    reason_code: str,
    reason: str,
    involved_plans: list[dict[str, Any]],
    code_files: list[str],
    timeout_s: float,
) -> None:
    import sqlite3

    t_s = max(0.05, float(timeout_s))
    conn = sqlite3.connect(db_path, timeout=t_s, isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout={int(max(1, t_s * 1000))};")
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            "INSERT INTO plan_apply_rejections("
            "task_id, turn_id, repo_root, patch_sha256, reason_code, reason, "
            "plans_json, code_files_json, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                int(turn_id),
                repo_root,
                patch_sha256,
                reason_code,
                reason,
                json.dumps(involved_plans, ensure_ascii=False),
                json.dumps(code_files, ensure_ascii=False),
                time.time(),
            ),
        )
        conn.execute("COMMIT;")
    except Exception:
        try:
            conn.execute("ROLLBACK;")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def _write_hook_check(
    db_path: str,
    *,
    task_id: str,
    turn_id: int,
    repo_root: str,
    patch_sha256: str,
    apply_category: str | None,
    validated_plans: list[dict[str, Any]] | None,
    plan_body_edits: list[dict[str, Any]],
    timeout_s: float,
) -> None:
    import sqlite3

    t_s = max(0.05, float(timeout_s))
    conn = sqlite3.connect(db_path, timeout=t_s, isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout={int(max(1, t_s * 1000))};")
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            "INSERT INTO plan_apply_hook_checks("
            "task_id, turn_id, repo_root, patch_sha256, apply_category, "
            "plan_paths_json, plan_body_edits_json, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                int(turn_id),
                repo_root,
                patch_sha256,
                apply_category,
                json.dumps(validated_plans, ensure_ascii=False) if validated_plans else None,
                json.dumps(plan_body_edits, ensure_ascii=False) if plan_body_edits else None,
                time.time(),
            ),
        )
        conn.execute("COMMIT;")
    except Exception:
        try:
            conn.execute("ROLLBACK;")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def _check_apply_plan_gate(
    *,
    apply_call: dict[str, Any],
    state_dir: str | None,
    deadline: float,
) -> str | None:
    """Run read-only precheck + plan gate for ``worktree_action(action='apply')``.

    Returns a denial reason string if blocked, or ``None`` if allowed / fail-open.
    """
    raw_tid = apply_call.get("task_id")
    if not isinstance(raw_tid, str) or not raw_tid.strip():
        return None
    task_id = raw_tid.strip()

    sdir = os.path.abspath(os.path.expanduser(state_dir)) if state_dir else _default_state_dir()
    db_path = os.path.join(sdir, "state.db")
    if not os.path.isfile(db_path):
        return None

    def _rem() -> float:
        return deadline - time.monotonic()

    r0 = _rem()
    if r0 <= 0.1:
        return None

    try:
        from pathlib import Path
        import sqlite3
        from agent_broker.db import read_plan_gate_settings_readonly
        from agent_broker.plan_review import (
            compute_plan_body_edits_for_apply,
            evaluate_apply_plan_gate,
            precheck_apply_for_hook,
        )

        read_s = min(0.8, r0)
        enabled, shared_dict_path = read_plan_gate_settings_readonly(
            db_path, busy_timeout_ms=int(max(1, read_s * 1000))
        )
        if not enabled:
            return None

        r1 = _rem()
        if r1 <= 0.1:
            return None

        read_s2 = min(0.8, r1)
        ro_conn = sqlite3.connect(
            f"{Path(db_path).resolve().as_uri()}?mode=ro",
            uri=True,
            timeout=read_s2,
        )
        try:
            ro_conn.row_factory = sqlite3.Row
            ro_conn.execute(f"PRAGMA busy_timeout={int(max(1, read_s2 * 1000))};")
            precheck = precheck_apply_for_hook(
                ro_conn,
                task_id=task_id,
                expected_patch_sha256=apply_call.get("expected_patch_sha256"),
                require_review_match=bool(apply_call.get("require_review_match", False)),
                remaining_s_fn=_rem,
            )
            if not precheck.ready or precheck.repo_root is None or precheck.artifact_dir is None:
                return None

            gate = evaluate_apply_plan_gate(
                ro_conn,
                repo_root=precheck.repo_root,
                manifest=precheck.manifest,
                shared_rule_dictionary_path=shared_dict_path,
                plan_paths=apply_call.get("plan_paths"),
                apply_category=apply_call.get("apply_category"),
                note=apply_call.get("note"),
                turn_prompts=precheck.turn_prompts,
            )
            plan_body_edits: list[dict[str, Any]] = []
            if gate.allowed:
                plan_body_edits = compute_plan_body_edits_for_apply(
                    ro_conn,
                    repo_root=precheck.repo_root,
                    artifact_dir=precheck.artifact_dir,
                    manifest=precheck.manifest,
                )
        finally:
            ro_conn.close()
    except Exception:
        # Any unexpected error BEFORE a deny verdict is reached fails open.
        return None

    # Verdict is final: record-writing errors or low remaining budget MUST NOT reverse a deny.
    if not gate.allowed:
        r_w = _rem()
        if r_w > 0.15:
            try:
                _write_hook_rejection(
                    db_path,
                    task_id=precheck.task_id,
                    turn_id=precheck.turn_id,
                    repo_root=str(precheck.repo_root),
                    patch_sha256=precheck.patch_sha256,
                    reason_code=gate.reason_code or "plan_review_required",
                    reason=gate.reason,
                    involved_plans=gate.involved_plans,
                    code_files=gate.code_files,
                    timeout_s=min(0.4, r_w - 0.1),
                )
            except Exception:
                pass
        return gate.reason

    r_w = _rem()
    if r_w > 0.15:
        try:
            _write_hook_check(
                db_path,
                task_id=precheck.task_id,
                turn_id=precheck.turn_id,
                repo_root=str(precheck.repo_root),
                patch_sha256=precheck.patch_sha256,
                apply_category=gate.apply_category,
                validated_plans=gate.validated_plans,
                plan_body_edits=plan_body_edits,
                timeout_s=min(0.4, r_w - 0.1),
            )
        except Exception:
            pass
    return None


# ---------------------------------------------------------------------------
# Client ancestor PID recording (PreToolUse rd:/rdobs: entries only)
# ---------------------------------------------------------------------------


def _run_ps_table(*, timeout_s: float) -> str | None:
    import subprocess

    try:
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        res = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,lstart="],
            capture_output=True,
            text=True,
            timeout=max(0.05, float(timeout_s)),
            env=env,
        )
        return res.stdout if res.returncode == 0 else None
    except Exception:
        return None


def _parse_ancestor_pids(
    ps_output: str,
    *,
    self_pid: int,
    fallback_ppid: int,
    max_depth: int = _CLIENT_PIDS_MAX_DEPTH,
) -> list[dict[str, Any]]:
    table: dict[int, tuple[int, str]] = {}
    for line in ps_output.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        lstart = parts[2].strip()
        if lstart:
            table[pid] = (ppid, lstart)

    cur = table[self_pid][0] if self_pid in table else fallback_ppid
    ancestors: list[dict[str, Any]] = []
    seen: set[int] = set()
    for _ in range(max_depth):
        if cur <= 0 or cur in seen or cur not in table:
            break
        seen.add(cur)
        ppid, lstart = table[cur]
        ancestors.append({"pid": cur, "lstart": lstart})
        cur = ppid
    return ancestors


def _needs_client_pids(sess: dict[str, Any] | None, ts: int) -> bool:
    if not isinstance(sess, dict):
        return True
    recorded_at = sess.get("client_pids_at")
    if isinstance(recorded_at, bool) or not isinstance(recorded_at, int):
        return True
    return recorded_at > ts or (ts - recorded_at) >= CLIENT_PIDS_TTL_SECONDS


def _record_client_pids(cdir: str, key: str, ts: int, deadline: float) -> None:
    try:
        rem = deadline - time.monotonic()
        if rem <= 0.05:
            return
        ps_timeout = min(_CLIENT_PIDS_TIMEOUT_S, rem - 0.02)
        if ps_timeout <= 0.0:
            return
        ps_out = _run_ps_table(timeout_s=ps_timeout)
        ancestors = (
            _parse_ancestor_pids(
                ps_out,
                self_pid=os.getpid(),
                fallback_ppid=os.getppid(),
                max_depth=_CLIENT_PIDS_MAX_DEPTH,
            )
            if ps_out
            else []
        )

        def _set_pids(sess: dict[str, Any]) -> None:
            if not _needs_client_pids(sess, ts):
                return
            sess["client_pids"] = ancestors
            sess["client_pids_at"] = ts

        update_session(cdir, key, _set_pids, now=ts)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Tool classification (stdlib only; protocol constants of the two clients)
# ---------------------------------------------------------------------------


def _classify_agy(payload: dict[str, Any]) -> tuple[str, tuple[Any, ...]] | None:
    tc = payload.get("toolCall")
    if not isinstance(tc, dict):
        return None
    name = tc.get("name")
    if name == "ask_question":
        return "ask_user", (name,)
    if name not in (*_AGY_EDIT_TOOLS, "run_command", "call_mcp_tool"):
        return None
    args = _coerce_args(tc.get("args"))
    if args is None:
        return None
    if name in _AGY_EDIT_TOOLS:
        p = _str_or_none(_arg(args, "Path"))
        return ("edit", (name, p)) if p else None
    if name == "run_command":
        c = _str_or_none(_arg(args, "CommandLine"))
        return ("command", (name, c)) if c else None
    if _arg(args, "ServerName") != _BROKER_SERVER:
        return None
    tool = _arg(args, "ToolName")
    inner = _arg(args, "Arguments")
    if isinstance(inner, str):
        inner = _coerce_args(inner)
    if not isinstance(inner, dict):
        inner = {}
    if tool in ("create_task", "reply_task"):
        workdir = _str_or_none(_arg(inner, "workdir")) if tool == "create_task" else None
        return "dispatch", (tool, workdir)
    if tool == "worktree_action" and _arg(inner, "action") in _VERIFY_ACTIONS:
        return "verify", ("worktree_action",)
    return None


def _classify_claude(payload: dict[str, Any]) -> tuple[str, tuple[Any, ...]] | None:
    name = payload.get("tool_name")
    if not isinstance(name, str):
        return None
    if name == "AskUserQuestion":
        return "ask_user", (name,)
    ti = payload.get("tool_input")
    if not isinstance(ti, dict):
        ti = {}
    if name in _CLAUDE_EDIT_KEYS:
        p = _str_or_none(ti.get(_CLAUDE_EDIT_KEYS[name]))
        return ("edit", (name, p)) if p else None
    if name == "Bash":
        c = _str_or_none(ti.get("command"))
        return ("command", (name, c)) if c else None
    m = _CLAUDE_DISPATCH_RE.match(name)
    if m:
        workdir = _str_or_none(ti.get("workdir")) if m.group(1) == "create_task" else None
        return "dispatch", (m.group(1), workdir)
    if _CLAUDE_WORKTREE_ACTION_RE.match(name) and ti.get("action") in _VERIFY_ACTIONS:
        return "verify", ("worktree_action",)
    return None


# ---------------------------------------------------------------------------
# Redacted observe log (written while already holding the single .lock)
# ---------------------------------------------------------------------------


def _append_observe(cache_dir: str, rec: dict[str, Any]) -> None:
    path = os.path.join(cache_dir, "observe.jsonl")
    try:
        try:
            if os.stat(path).st_size > OBSERVE_MAX_BYTES:
                os.replace(path, path + ".1")
        except FileNotFoundError:
            pass
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, (json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:
        pass


def _observe_record(
    *,
    now: int | None,
    engine: str,
    event: str,
    session_id: str,
    tool: str | None,
    trigger: str,
    target: str | None,
    d: Any,
    would: str,
    entries: list[Any],
    rule: str | None,
) -> dict[str, Any]:
    return {
        "ts": int(time.time()) if now is None else int(now),
        "engine": engine,
        "event": event,
        "session": _digest16(session_id),
        "tool": tool,
        "trigger": trigger,
        "target": target,
        "dict": str(d.path) if d is not None else None,
        "would": would,
        "entries": [e.id for e in entries],
        "rule": rule,
    }


# ---------------------------------------------------------------------------
# New rule dictionary modes
# ---------------------------------------------------------------------------


def _pre_tool(
    engine: str,
    mode: str,
    payload: dict[str, Any],
    cdir: str,
    repo_root: str | None,
    now: int | None,
    rd_mode: str,
    *,
    deadline: float | None = None,
) -> str:
    quiet = _silent_output(mode)
    sid = _str_or_none(payload.get("conversationId" if engine == "agy" else "session_id"))
    if not sid:
        return quiet
    ts = int(time.time()) if now is None else int(now)
    dl = (time.monotonic() + _HOOK_TOTAL_BUDGET_S) if deadline is None else deadline
    observe = rd_mode == "observe"
    key = _rd_key(observe, engine, sid)
    action = _classify_agy(payload) if engine == "agy" else _classify_claude(payload)

    if action is None:
        def _count_only(sess: dict[str, Any]) -> bool:
            sess["count"] = _int(sess.get("count", 0)) + 1
            return _needs_client_pids(sess, ts)

        need_pids = update_session(cdir, key, _count_only, now)
        if need_pids:
            _record_client_pids(cdir, key, ts, dl)
        return quiet

    # ---- Outside the lock: dictionary lookup and pure classification ----
    from pathlib import Path
    from agent_broker import rule_dict as rdm

    kind, info = action
    tool_name = info[0]
    cwd = _extract_cwd(mode, payload)
    d: Any = None
    trigger = "none"
    entries: list[Any] = []
    danger_rule: Any = None
    target: str | None = None
    verify = False

    if kind == "edit":
        raw_path = info[1]
        p = Path(raw_path)
        if not p.is_absolute():
            p = Path(cwd) / p if cwd else p
        if p.is_absolute():
            d = rdm.load_dictionary_for(p.parent, Path(repo_root) if repo_root else None)
            if d is not None:
                try:
                    target = rdm._resolve_loose(p).relative_to(d.workspace_root).as_posix()
                except ValueError:
                    target = None
                if rdm.classify_edit_path(d, p):
                    trigger = "edit_code"
                    entries = d.entries_for_trigger("edit_code")
    elif kind == "command":
        cmd = info[1]
        d = _load_dict_lazy(cwd, repo_root)
        if d is not None:
            wrappers = d.config.wrappers if d.config is not None else {}
            hit = rdm.match_deny_segment(d, cmd)
            if hit is not None and d.entry(hit[0].entry) is not None:
                danger_rule = hit[0]
                trigger = "danger"
                target = hit[1]
                entries = [d.entry(hit[0].entry)]
            else:
                target = rdm.first_program(cmd, wrappers) or None
                trig = rdm.match_command_trigger(d, cmd)
                if trig:
                    trigger = trig
                    entries = d.entries_for_trigger(trig)
                elif rdm.is_broker_apply(cmd, wrappers):
                    trigger = "verify_subagent"
                    verify = True
    elif kind == "dispatch":
        workdir = info[1]
        lookup = workdir if workdir and os.path.isabs(workdir) else cwd
        d = _load_dict_lazy(lookup, repo_root)
        if d is None and cwd and lookup != cwd:
            d = _load_dict_lazy(cwd, repo_root)
        target = tool_name
        if d is not None:
            trigger = "dispatch_subagent"
            entries = d.entries_for_trigger("dispatch_subagent")
    elif kind == "verify":
        d = _load_dict_lazy(cwd, repo_root)
        target = tool_name
        if d is not None:
            trigger = "verify_subagent"
            verify = True
    elif kind == "ask_user":
        d = _load_dict_lazy(cwd, repo_root)
        target = tool_name
        if d is not None:
            trigger = "ask_user"
            entries = d.entries_for_trigger("ask_user")

    # ---- Single short critical section: count, freshness, shown/edited, observe log ----
    def _decide(sess: dict[str, Any]) -> tuple[str, list[Any], bool]:
        count = _int(sess.get("count", 0)) + 1
        sess["count"] = count
        decision, shown_entries, would = "pass", [], "none"
        if d is not None:
            if danger_rule is not None:
                decision, shown_entries, would = "danger", entries, "deny_danger"
            elif trigger in ("edit_code", "dispatch_subagent") or (
                trigger not in ("none", "verify_subagent", "danger") and entries
            ):
                stale = rdm.stale_entries(sess, d, entries, count)
                blocking = trigger in rdm.BLOCKABLE_TRIGGERS and any(e.block_first for e in stale)
                if blocking:
                    rdm.mark_shown(sess, d, stale, count)
                    decision, shown_entries, would = "block", stale, "deny_first"
                elif trigger == "edit_code":
                    sess["edited"] = str(d.path)
                    sess["edited_src"] = "edit_code"
                    would = "mark_edited"
                else:
                    would = "pass_fresh" if entries else "none"
            elif verify:
                sess["edited"] = str(d.path)
                sess["edited_src"] = "verify_subagent"
                would = "mark_edited"
        if kind == "dispatch" and sess.get("edited_src") == "verify_subagent" and (decision != "block" or observe):
            sess.pop("edited", None)
            sess.pop("edited_src", None)
        if observe:
            _append_observe(
                cdir,
                _observe_record(
                    now=now, engine=engine, event="pre_tool", session_id=sid, tool=tool_name,
                    trigger=trigger, target=target, d=d, would=would, entries=entries,
                    rule=danger_rule.id if danger_rule is not None else None,
                ),
            )
        return decision, shown_entries, _needs_client_pids(sess, ts)

    decision, shown_entries, need_pids = update_session(cdir, key, _decide, now)
    if observe or decision == "pass" or d is None:
        out = quiet
    else:
        if decision == "danger":
            note = d.note("danger")
            head = f"{note}\n(rule: `{danger_rule.id}`)" if note else f"(rule: `{danger_rule.id}`)"
            reason = rdm.render_reminder(
                d, head, shown_entries, deadline=dl, first_rule_id=getattr(danger_rule, "rule", None)
            )
        else:
            reason = rdm.render_reminder(d, d.note("block"), shown_entries, deadline=dl)
        out = _format_deny(engine, reason)
    if need_pids:
        _record_client_pids(cdir, key, ts, dl)
    return out


def _stop(
    engine: str,
    mode: str,
    payload: dict[str, Any],
    cdir: str,
    now: int | None,
    rd_mode: str,
    *,
    deadline: float | None = None,
) -> str:
    quiet = _silent_output(mode)
    sid = _str_or_none(payload.get("conversationId" if engine == "agy" else "session_id"))
    if not sid:
        return quiet
    observe = rd_mode == "observe"
    key = _rd_key(observe, engine, sid)
    bg_running = engine == "agy" and payload.get("fullyIdle") is False
    if engine == "agy":
        eligible = (
            payload.get("continuationActive") is not True
            and payload.get("terminationReason") == "NO_TOOL_CALL"
            and not bg_running
        )
    else:
        eligible = payload.get("stop_hook_active") is not True

    # Outside the lock: peek the edited dictionary and parse it read-only
    peek = _peek_session(cdir, key)
    edited_peek = peek.get("edited") if peek else None
    d: Any = None
    entries: list[Any] = []
    if eligible and isinstance(edited_peek, str) and edited_peek:
        from pathlib import Path
        from agent_broker import rule_dict as rdm

        d = rdm.load_dictionary_file(Path(edited_peek))
        if d is not None:
            entries = d.entries_for_trigger("stop_after_edit")

    def _clear(sess: dict[str, Any]) -> bool:
        if bg_running:
            fire = False
        else:
            edited = sess.pop("edited", None)
            sess.pop("edited_src", None)
            fire = bool(eligible and edited and d is not None and entries and edited == edited_peek)
        if observe:
            would = ("continue_stop" if engine == "agy" else "block_stop") if fire else "none"
            _append_observe(
                cdir,
                _observe_record(
                    now=now, engine=engine, event="stop", session_id=sid, tool=None,
                    trigger="stop_after_edit", target=None, d=d, would=would,
                    entries=entries if fire else [], rule=None,
                ),
            )
        return fire

    fire = update_session(cdir, key, _clear, now)
    if not fire or observe:
        return quiet
    from agent_broker import rule_dict as rdm

    reason = rdm.render_reminder(d, d.note("stop"), entries, deadline=deadline)
    if engine == "agy":
        return _dump({"decision": "continue", "reason": reason})
    return _dump({"decision": "block", "reason": reason})


def _compact_rule_dict(
    payload: dict[str, Any],
    cdir: str,
    repo_root: str | None,
    now: int | None,
    rd_mode: str,
    *,
    deadline: float | None = None,
) -> tuple[bool, str]:
    """Returns ``(handled, stdout)``; ``handled`` means the legacy card must not be rendered."""
    cwd = _extract_cwd("claude-compact", payload)
    d = _load_dict_lazy(cwd, repo_root)
    entries = d.entries_for_trigger("compact_resume") if d is not None else []
    sid = _str_or_none(payload.get("session_id"))
    observe = rd_mode == "observe"
    if sid:
        def _reset_shown(sess: dict[str, Any]) -> None:
            sess["shown"] = {}
            if observe:
                _append_observe(
                    cdir,
                    _observe_record(
                        now=now, engine="claude", event="compact", session_id=sid, tool=None,
                        trigger="compact_resume", target=None, d=d,
                        would="inject" if entries else "none", entries=entries, rule=None,
                    ),
                )

        update_session(cdir, _rd_key(observe, "claude", sid), _reset_shown, now)
    if observe or d is None:
        return False, ""
    if not entries:
        return True, ""
    from agent_broker import rule_dict as rdm

    text = rdm.render_reminder(d, "", entries, deadline=deadline)
    return True, _dump({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}})


# ---------------------------------------------------------------------------
# Notices for the user (plan 4.11): posted into the main conversation, each one once
# ---------------------------------------------------------------------------

# Only the hooks whose output is plain added context carry a notice.
_NOTICE_MODES = ("claude-post-tool", "agy")
_NOTICE_MAX_ITEMS = 5
_NOTICE_MAX_CHARS = 4000
_NOTICE_DB_TIMEOUT_MS = 200
_NOTICE_MIN_BUDGET_S = 1.0
_NOTICE_HEAD = "【计划审核通知】下面的事请原样转告使用者：\n"
_NOTICE_FLAG_ENABLED = "plan_gate.enabled"
_NOTICE_FLAG_SCHEME = "plan_gate.review_scheme"


def _cut_notice(notice_id: int, body: str) -> str:
    """One notice that is too long on its own: its beginning, and the command that prints all of it."""
    room = _NOTICE_MAX_CHARS - len(_NOTICE_HEAD) - len("- ")

    def tail(cut: int) -> str:
        return (
            f"\n（本条共 {len(body)} 字，这里略去 {cut} 字，"
            f"看全文用 agent-broker plan-review notice --id {int(notice_id)}）"
        )

    kept = room - len(tail(len(body)))
    return body[:kept] + tail(len(body) - kept)


def _take_plan_notices(state_dir: str | None, deadline: float) -> str | None:
    """The notices nobody has passed on yet, marked as passed on. None when there is nothing to post.

    Nothing is read while the new review is off, so the hook output stays what it was.
    A notice is posted only by the process whose conditional update marked it, so two
    hooks running at once never post the same one twice. When the database is busy or
    the time budget is short this gives up; the notice stays for the next hook call.
    A notice is marked only after it is known to fit; the ones that do not fit stay for
    the next hook call. Only a notice too long to ever fit is cut, with a pointer to the
    command that prints all of it.
    """
    if os.environ.get("AGENT_BROKER_WORKER") == "1":
        return None
    try:
        if deadline - time.monotonic() < _NOTICE_MIN_BUDGET_S:
            return None
        sdir = state_dir if state_dir else _default_state_dir()
        db_path = os.path.join(sdir, "state.db")
        if not os.path.isfile(db_path):
            return None
        import sqlite3  # stdlib only: the hook must stay light while the new review is off

        timeout_s = _NOTICE_DB_TIMEOUT_MS / 1000.0
        bodies: list[str] = []
        # Looking is read-only; the database is opened for writing only when there is something to mark.
        from urllib.parse import quote

        reader = sqlite3.connect("file:" + quote(db_path) + "?mode=ro", uri=True, timeout=timeout_s)
        try:
            reader.execute(f"PRAGMA busy_timeout={_NOTICE_DB_TIMEOUT_MS};")
            flags = {
                str(key): str(value).strip()
                for key, value in reader.execute(
                    "SELECT key, value FROM runtime_flags WHERE key IN (?, ?)",
                    (_NOTICE_FLAG_ENABLED, _NOTICE_FLAG_SCHEME),
                ).fetchall()
            }
            if flags.get(_NOTICE_FLAG_ENABLED) != "1" or flags.get(_NOTICE_FLAG_SCHEME) != "triple":
                return None
            rows = reader.execute(
                "SELECT id, body FROM plan_notices WHERE delivered_at IS NULL ORDER BY id LIMIT ?",
                (_NOTICE_MAX_ITEMS,),
            ).fetchall()
        finally:
            reader.close()
        if not rows:
            return None
        conn = sqlite3.connect(db_path, timeout=timeout_s)
        try:
            conn.execute(f"PRAGMA busy_timeout={_NOTICE_DB_TIMEOUT_MS};")
            used = len(_NOTICE_HEAD)
            for notice_id, raw in rows:
                if deadline - time.monotonic() < _NOTICE_MIN_BUDGET_S / 2:
                    break
                body = str(raw)
                size = len("- ") + len(body) + (1 if bodies else 0)
                too_long = used + size > _NOTICE_MAX_CHARS
                if too_long and bodies:
                    break
                cur = conn.execute(
                    "UPDATE plan_notices SET delivered_at=? WHERE id=? AND delivered_at IS NULL",
                    (time.time(), int(notice_id)),
                )
                conn.commit()
                if cur.rowcount == 1:
                    bodies.append(_cut_notice(int(notice_id), body) if too_long else body)
                    used += size
                    if too_long:
                        break
        finally:
            conn.close()
    except Exception:
        return None
    if not bodies:
        return None
    return _NOTICE_HEAD + "\n".join(f"- {b}" for b in bodies)


def _notice_output(mode: str, text: str) -> str:
    if mode == "agy":
        return _dump({"injectSteps": [{"systemMessage": {"systemMessage": text}}]})
    return _dump({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def handle_hook(
    mode: str,
    raw_stdin: str,
    *,
    repo_root: str | None = None,
    cache_dir: str | None = None,
    state_dir: str | None = None,
    now: int | None = None,
) -> str:
    """Process one hook invocation and return exact stdout string (fail-open)."""
    if mode not in LEGACY_MODES and mode not in RULE_DICT_MODES:
        return ""

    deadline = time.monotonic() + _HOOK_TOTAL_BUDGET_S

    try:
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            return _silent_output(mode)
    except Exception:
        return _silent_output(mode)

    cdir = cache_dir if cache_dir else _default_cache_dir()

    if mode in _NOTICE_MODES:
        notice = _take_plan_notices(state_dir, deadline)
        if notice:
            return _notice_output(mode, notice)

    if mode in RULE_DICT_MODES:
        try:
            rd_mode = _resolve_rd_mode(cdir)
            if mode in ("agy-pre-tool", "claude-pre-tool"):
                engine = "agy" if mode == "agy-pre-tool" else "claude"
                apply_call = _extract_apply_call(engine, payload)
                if apply_call is not None:
                    deny_reason = _check_apply_plan_gate(
                        apply_call=apply_call,
                        state_dir=state_dir,
                        deadline=deadline,
                    )
                    if deny_reason is not None:
                        if rd_mode != "legacy":
                            sid = _str_or_none(
                                payload.get("conversationId" if engine == "agy" else "session_id")
                            )
                            if sid:
                                ts = int(time.time()) if now is None else int(now)
                                key = _rd_key(rd_mode == "observe", engine, sid)
                                if _needs_client_pids(_peek_session(cdir, key), ts):
                                    _record_client_pids(cdir, key, ts, deadline)
                        return _format_deny(engine, deny_reason)
            if rd_mode == "legacy":
                return _silent_output(mode)
            if mode == "agy-pre-tool":
                return _pre_tool("agy", mode, payload, cdir, repo_root, now, rd_mode, deadline=deadline)
            if mode == "claude-pre-tool":
                return _pre_tool("claude", mode, payload, cdir, repo_root, now, rd_mode, deadline=deadline)
            if mode == "agy-stop":
                return _stop("agy", mode, payload, cdir, now, rd_mode, deadline=deadline)
            return _stop("claude", mode, payload, cdir, now, rd_mode, deadline=deadline)
        except Exception:
            return _silent_output(mode)

    interval = _parse_interval(mode)
    if mode != "claude-compact" and interval <= 0:
        return _silent_output(mode)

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
            if mode == "agy" and _resolve_rd_mode(cdir) == "enforce":
                d = _load_dict_lazy(cwd, repo_root)
                if d is not None:
                    # New agy-pre-tool hook already active for this conversation -> stay silent.
                    if _peek_session(cdir, _rd_key(False, "agy", conv_id)) is not None:
                        return "{}\n"
                    # Un-restarted session without the new hooks: show the action index instead.
                    from agent_broker import rule_dict as rdm

                    idx = rdm.render_index(d)
                    if not idx:
                        return "{}\n"
                    return _dump({"injectSteps": [{"systemMessage": {"systemMessage": idx}}]})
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
            rd_mode = _resolve_rd_mode(cdir)
            if rd_mode != "legacy":
                handled, out = _compact_rule_dict(payload, cdir, repo_root, now, rd_mode, deadline=deadline)
                if handled:
                    sess_id = str(payload.get("session_id") or "").strip()
                    if sess_id:
                        update_counter(cdir, _session_key("claude", sess_id), reset=True, now=now)
                    return out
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
            if _resolve_rd_mode(cdir) == "enforce" and _load_dict_lazy(cwd, repo_root) is not None:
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


def _parse_argv(argv: list[str]) -> tuple[str, str | None, str | None, str | None]:
    if not argv:
        return "", None, None, None
    mode = argv[0]
    repo_root: str | None = None
    cache_dir: str | None = None
    state_dir: str | None = None
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg == "--repo-root" and i + 1 < len(argv):
            repo_root = argv[i + 1]
            i += 2
        elif arg == "--cache-dir" and i + 1 < len(argv):
            cache_dir = argv[i + 1]
            i += 2
        elif arg == "--state-dir" and i + 1 < len(argv):
            state_dir = argv[i + 1]
            i += 2
        else:
            i += 1
    return mode, repo_root, cache_dir, state_dir


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    mode, repo_root, cache_dir, state_dir = _parse_argv(args)
    try:
        raw = sys.stdin.read()
    except Exception:
        raw = ""
    out = handle_hook(mode, raw, repo_root=repo_root, cache_dir=cache_dir, state_dir=state_dir)
    if out:
        sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    # Launched by script path: resolve sibling ``agent_broker`` modules from this same source tree.
    _src_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _src_root not in sys.path:
        sys.path.insert(1, _src_root)
    raise SystemExit(main())
