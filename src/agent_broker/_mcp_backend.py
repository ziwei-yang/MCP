"""Stateless single-shot backend behind the thin MCP shell (see ``mcp_server._dispatch_subprocess``).

The resident ``agent-broker-mcp`` process never holds backend code: for every tool call it spawns
``python -m agent_broker._mcp_backend``, pipes one JSON request in on stdin and reads exactly one
JSON document back from stdout. Each process therefore imports the newest ``agent_broker`` code from
disk (hot reload: new adapters, routing rules and bug fixes apply on the next call, without
restarting the MCP client) and concurrent calls are isolated by process boundaries — no Python
locks, SQLite WAL does the rest.

Hard constraints:

- NEVER import ``agent_broker.mcp_server`` or the ``mcp`` SDK (cold start stays ~150-260 ms).
- OS fd 1 is redirected onto fd 2 at entry, so whatever is written to stdout during the call (C
  extensions, child processes, a stray ``print``) lands on stderr, never in the JSON channel.
- The process always exits 0 with one structured JSON document: errors are data, not tracebacks.

Request (stdin)::

    {"method": "engine_status", "kwargs": {"refresh": false}}

Response (stdout): the method's JSON result, or ``{"error_code": ..., "detail": ...}``, followed by a
single ``"\\n"`` (pipe framing; the shell strips it so both dispatch modes return identical tool text).
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

#: Anti-recursion marker set inside every worker; the backend refuses to serve there.
WORKER_ENV = "AGENT_BROKER_WORKER"

#: The only methods a request may name (the 7 MCP tools).
WHITELISTED_METHODS: frozenset[str] = frozenset(
    {
        "create_task",
        "reply_task",
        "get_result",
        "list_tasks",
        "cancel_task",
        "worktree_action",
        "engine_status",
    }
)

CONFIG_ERROR = "config_error"
PERMISSION_ERROR = "permission_error"
TASK_FAILED = "task_failed"


class _RequestError(ValueError):
    """Malformed request (bad JSON, unknown method, bad ``kwargs``)."""


def dumps(payload: Any) -> str:
    """Serialize exactly like the in-process MCP path (same JSON shape in both modes)."""
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _error(code: str, detail: str) -> str:
    return dumps({"error_code": code, "detail": detail})


def _redirect_stdout_to_stderr() -> int | None:
    """Point OS fd 1 at fd 2 and return the saved original stdout fd.

    ``None`` means fd 1 could not be duplicated (closed/invalid): the caller then falls back to
    ``sys.stdout``. If fd 2 itself is unusable the original channel is kept (still a single writer).
    """
    try:
        saved_fd = os.dup(1)
    except OSError:
        return None
    try:
        os.dup2(2, 1)
    except OSError:
        return saved_fd
    return saved_fd


def parse_request(raw: bytes) -> dict[str, Any]:
    """Parse and validate the stdin payload: ``{"method": <whitelisted>, "kwargs": <object>}``."""
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _RequestError(f"invalid request JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise _RequestError("request must be a JSON object with 'method' and 'kwargs'")
    method = payload.get("method")
    if not isinstance(method, str) or method not in WHITELISTED_METHODS:
        raise _RequestError(
            f"unknown method {method!r}; allowed: {', '.join(sorted(WHITELISTED_METHODS))}"
        )
    kwargs = payload.get("kwargs")
    if kwargs is None:
        kwargs = {}
    if not isinstance(kwargs, dict):
        raise _RequestError("kwargs must be a JSON object")
    return {"method": method, "kwargs": kwargs}


def invoke(method: str, kwargs: dict[str, Any]) -> Any:
    """Run one whitelisted method on a fresh :class:`BrokerService` and return its JSON-ready result."""
    # Lazy: ``permission_error`` / ``config_error`` answers never pay for backend imports.
    from agent_broker.runner import BrokerService

    svc = BrokerService()
    if method == "create_task":
        return svc.create_task(**kwargs)
    if method == "reply_task":
        return svc.reply_task(**kwargs)
    if method == "get_result":
        return svc.get_result(**kwargs)
    if method == "list_tasks":
        return {"tasks": svc.db.list_tasks(**kwargs)}
    if method == "cancel_task":
        return svc.cancel_task(**kwargs)
    if method == "worktree_action":
        return svc.worktree_action(**kwargs)
    return svc.engine_status(**kwargs)  # method == "engine_status" (whitelist is exhaustive)


def _error_code(exc: Exception) -> str:
    try:
        from agent_broker.db import BrokerDBError  # lazy: only needed on the failure path
    except Exception:  # noqa: BLE001 - a broken install must still yield structured JSON
        return TASK_FAILED
    if isinstance(exc, BrokerDBError):
        return exc.code.value
    return TASK_FAILED


def handle(raw: bytes) -> str:
    """Execute one request and return the JSON document to emit (never raises for ``Exception``)."""
    if os.environ.get(WORKER_ENV) == "1":
        return _error(PERMISSION_ERROR, "MCP backend disabled inside worker")
    try:
        request = parse_request(raw)
    except _RequestError as exc:
        return _error(CONFIG_ERROR, str(exc))
    try:
        return dumps(invoke(request["method"], request["kwargs"]))
    except Exception as exc:  # noqa: BLE001 - every failure must become structured JSON
        return _error(_error_code(exc), str(exc))


def emit(saved_fd: int | None, text: str) -> None:
    """Write the single JSON document through the saved original stdout fd, then flush + close it."""
    try:
        if saved_fd is None:
            sys.stdout.write(text + "\n")
            sys.stdout.flush()
            return
        with os.fdopen(saved_fd, "w", encoding="utf-8") as stream:
            stream.write(text + "\n")
    except OSError:
        # The caller is gone or closed its end: nothing is left to report to.
        pass


def main() -> int:
    saved_fd = _redirect_stdout_to_stderr()
    text = ""
    try:
        try:
            raw = sys.stdin.buffer.read()
        except OSError as exc:
            text = _error(TASK_FAILED, f"MCP backend failed to read the request: {exc}")
        else:
            text = handle(raw)
    finally:
        # ``text`` is empty only when a BaseException (e.g. KeyboardInterrupt) interrupted the call.
        emit(saved_fd, text or _error(TASK_FAILED, "MCP backend interrupted before producing a result"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
