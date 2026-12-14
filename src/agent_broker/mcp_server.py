"""MCP Stdio Server (`agent-broker-mcp`) exposing 7 task & status tools (empty when AGENT_BROKER_WORKER=1).

Resident *thin shell*. With ``service=None`` (the production ``agent-broker-mcp`` entrypoint) the
shell builds no :class:`BrokerService` and imports no backend code: every tool call is dispatched to
a fresh short-lived subprocess (``python -m agent_broker._mcp_backend``) that imports the newest
``agent_broker`` code from disk. Upgrading the broker, adding an adapter or fixing a routing bug thus
takes effect on the next call without restarting the MCP client; only changes to the tool schemas in
this file need a restart. Calls run in separate process groups with per-method timeouts, need no
Python locks, and always return one structured JSON document (errors included).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from typing import TYPE_CHECKING, Any

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:  # pragma: no cover - fallback for mcp 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[no-redef]

if TYPE_CHECKING:  # the thin shell itself never imports backend code
    from agent_broker.runner import BrokerService


#: Default per-call backend timeout (seconds).
MCP_DEFAULT_TIMEOUT_S = 120.0
#: ``worktree_action(action="apply")`` gets a wide budget so a slow ``git``/``flock`` write is never
#: killed halfway and left behind in the ``applying`` recovery state.
MCP_APPLY_TIMEOUT_S = 600.0
#: Grace between SIGTERM to the backend's process group and the SIGKILL escalation.
MCP_TERM_GRACE_SECONDS = 1.0
#: Bound on the final reap after SIGKILL (and on reaping after an I/O failure).
MCP_REAP_TIMEOUT_S = 5.0
#: Longest slice of backend stderr echoed back inside an error ``detail``.
MCP_STDERR_SUMMARY_MAX = 400

_ERROR_TIMEOUT = "timeout"
_ERROR_TASK_FAILED = "task_failed"

#: Stateless backend module (never imports this file or the MCP SDK).
BACKEND_MODULE = "agent_broker._mcp_backend"


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _backend_command() -> list[str]:
    """Launch command for one backend run (``sys.executable`` = this shell's interpreter/install)."""
    return [sys.executable, "-m", BACKEND_MODULE]


def _spawn_backend(env: dict[str, str]) -> subprocess.Popen:
    """Start one backend in its own session, i.e. its own process group.

    The group matters: a runaway backend and any ``git``/probe child it spawned are then terminated
    together (``os.killpg``) instead of leaking orphans behind a timed-out call.
    """
    return subprocess.Popen(
        _backend_command(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
        env=env,
    )


def _dispatch_timeout_s(method: str, kwargs: dict[str, Any]) -> float:
    """Per-method backend timeout: ``apply`` is slow by nature, everything else is bounded tightly."""
    if method == "worktree_action" and kwargs.get("action") == "apply":
        return MCP_APPLY_TIMEOUT_S
    return MCP_DEFAULT_TIMEOUT_S


def _stderr_summary(err: str | None) -> str:
    """Truncated tail of the backend's stderr (a traceback's last line names the failure)."""
    text = (err or "").strip()
    if len(text) > MCP_STDERR_SUMMARY_MAX:
        text = "..." + text[-MCP_STDERR_SUMMARY_MAX:]
    return text


def _close_backend_pipes(proc: subprocess.Popen) -> None:
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass


def _terminate_backend_group(proc: subprocess.Popen) -> None:
    """Stop a runaway backend and its children, then reap it (never raises).

    ``SIGTERM`` the whole process group (``start_new_session=True`` made the backend its leader, so
    its ``git``/probe children are signalled too), wait up to the grace period, escalate to
    ``SIGKILL`` and ``wait()`` so no zombie is left behind.
    """
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        # Group already gone (ESRCH) or not permitted: fall back to the leader alone.
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=MCP_TERM_GRACE_SECONDS)
        return
    except subprocess.TimeoutExpired:
        pass
    except OSError:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=MCP_REAP_TIMEOUT_S)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _dispatch_subprocess_impl(method: str, kwargs: dict[str, Any]) -> str:
    timeout_s = _dispatch_timeout_s(method, kwargs)
    env = dict(os.environ)
    # The backend's own ppid is this python shell: forward the host CLI's PID (agy/claude/codex) so
    # ``runner._detect_caller`` still names the real caller.
    env["AGENT_BROKER_PARENT_PID"] = str(os.getppid())
    payload = json.dumps({"method": method, "kwargs": kwargs}, ensure_ascii=False)
    try:
        proc = _spawn_backend(env)
    except OSError as exc:
        return _json({"error_code": _ERROR_TASK_FAILED, "detail": f"MCP backend spawn failed: {exc}"})
    try:
        out, err = proc.communicate(payload, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _terminate_backend_group(proc)
        _close_backend_pipes(proc)
        return _json(
            {
                "error_code": _ERROR_TIMEOUT,
                "detail": f"MCP backend {method!r} timed out after {timeout_s:.0f}s",
            }
        )
    except OSError as exc:
        _terminate_backend_group(proc)
        _close_backend_pipes(proc)
        return _json({"error_code": _ERROR_TASK_FAILED, "detail": f"MCP backend I/O failed: {exc}"})
    except Exception:
        # Anything else is a bug in this shell: still never leak the backend process (re-raised for the
        # generic ``task_failed`` mapping in the caller).
        _terminate_backend_group(proc)
        _close_backend_pipes(proc)
        raise
    if proc.returncode != 0:
        summary = _stderr_summary(err)
        detail = f"MCP backend {method} exited with code {proc.returncode}"
        return _json(
            {"error_code": _ERROR_TASK_FAILED, "detail": f"{detail}: {summary}" if summary else detail}
        )
    try:
        parsed = json.loads(out)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        summary = _stderr_summary(err)
        detail = f"MCP backend {method} returned invalid JSON (stdout[0:200]={out[:200]!r})"
        return _json(
            {"error_code": _ERROR_TASK_FAILED, "detail": f"{detail}; stderr: {summary}" if summary else detail}
        )
    # The backend terminates its document with "\n" (pipe framing): drop it so the tool returns the
    # exact same text as the in-process path.
    return out.rstrip("\n")


def _dispatch_subprocess(method: str, kwargs: dict[str, Any]) -> str:
    """Run one whitelisted backend method in a fresh subprocess; ALWAYS returns a JSON document."""
    if not isinstance(kwargs, dict):
        kwargs = {}
    try:
        return _dispatch_subprocess_impl(method, kwargs)
    except Exception as exc:  # noqa: BLE001 - a tool call must never surface as an uncaught exception
        return _json({"error_code": _ERROR_TASK_FAILED, "detail": f"MCP backend dispatch failed: {exc}"})


def _safe(fn: Any) -> str:
    """Result / error mapping of the in-process path (only used when a ``service`` was injected)."""
    try:
        return json.dumps(fn(), ensure_ascii=False, indent=2)
    except Exception as exc:
        from agent_broker.db import BrokerDBError  # lazy: the thin shell never imports backend code

        if isinstance(exc, BrokerDBError):
            return json.dumps({"error_code": exc.code.value, "detail": exc.message}, ensure_ascii=False)
        return json.dumps({"error_code": "task_failed", "detail": str(exc)}, ensure_ascii=False)


def create_mcp_server(service: BrokerService | None = None) -> _MCPServer:
    mcp = _MCPServer("agent-broker")

    # Anti-recursion guard: inside a worker, expose ZERO tools (§4.3).
    if os.environ.get("AGENT_BROKER_WORKER") == "1":
        return mcp

    svc = service

    def _dispatch(method: str, kwargs: dict[str, Any], direct: Any) -> str:
        """Stateless subprocess dispatch (production); in-process direct call when a service is injected."""
        if svc is None:
            return _dispatch_subprocess(method, kwargs)
        return _safe(direct)

    @mcp.tool()
    def create_task(
        role: str,
        prompt: str,
        workdir: str,
        source_task_id: str | None = None,
        source_turn_id: int | None = None,
        title: str | None = None,
        caller: str | None = None,
        step: str | None = None,
        worker: str | None = None,
        plan_stage: str | None = None,
        plan_path: str | None = None,
        plan_part: int | None = None,
    ) -> str:
        """Create a queued subagent task (returns task_id, turn_id=1, and exact `agent-broker run` command).

        Dispatch one plan step (e.g. T0/T1/T2) at a time with a brief scoped strictly to that step's
        slice (`path:lines`); separate read-heavy discovery/debug from edits (compact fact table first)
        and avoid bundling cross-repo writes.

        Optional ``title`` sets a concise human-readable goal for logs/fallback display.
        Optional ``caller`` sets the conversation topic label rendered in the tmux status bar
        (up to 96 cols; overrides auto-detection), e.g. ``採樣層 Issue 030`` or ``hft_zwy/026``.
        Optional ``step`` sets the technical plan step and total progress highlighted as ``[step]``
        in the tmux status bar, e.g. ``T4 4/6`` or ``S2 2/12``. ALWAYS pass ``step`` for
        ``implement`` tasks (and pass it for ``review``/``test`` when tied to a plan step).
        Optional ``worker`` explicitly pins routing to a worker_id (e.g. ``minimax_acc01``,
        ``codex_acc01``) or driver name (e.g. ``minimax``, ``codex``, ``claude``, ``kimi``,
        ``agy``), overriding default ``roles_allowed``/pool filters so any capable worker
        can be evaluated on any role when explicitly requested.
        Explicit ``worker="fable"`` (or ``"fable_planner_acc01"``) is ALSO allowed for
        ``review`` (including ``plan_review``/``code_review``), ``explore``, and ``test``
        **ONLY when explicitly requested by the user** (NEVER auto-selected by the main
        conversation or default routing; still forbidden for ``implement``).

        For ``role="planner"`` (NEVER call automatically; ONLY invoke when the user explicitly
        requests the planner subagent):
        - ``worker`` is REQUIRED and must be user-specified Fable or Neon (``"fable"`` /
          ``"fable_planner_acc01"`` or ``"neon"`` / ``"neo_planner_acc01"``).
        - ``plan_stage`` is REQUIRED and must be one of ``"part1_logic"`` (complete Part 1 logical
          steps only, given clear goal & direction) or ``"part2_tech"`` (write Part 2 pure technical
          details strictly following Part 1). Never combine both in one call.

        For plan reviews (``role="plan_review"``, or ``review`` / ``code_review`` when reviewing a plan):
          - Optionally pass both ``plan_path`` (repo-relative or absolute path to the plan file; cross-repo
            plans must use an absolute path) and ``plan_part`` (``1`` or ``2``) as a pair, or declare
            ``计划路径：<path>`` and ``审核部分：1|2`` as standalone lines in the prompt.
          - Without a plan declaration, the review still runs normally but does not count as a plan review
            for apply gating.
        """
        kwargs: dict[str, Any] = {
            "role": role,
            "prompt": prompt,
            "workdir": workdir,
            "source_task_id": source_task_id,
            "source_turn_id": source_turn_id,
            "title": title,
            "caller": caller,
            "step": step,
            "worker": worker,
            "plan_stage": plan_stage,
            "plan_path": plan_path,
            "plan_part": plan_part,
        }

        def _direct() -> Any:
            assert svc is not None
            return svc.create_task(**kwargs)

        return _dispatch("create_task", kwargs, _direct)

    @mcp.tool()
    def reply_task(task_id: str, expected_turn_id: int, prompt: str) -> str:
        """Append a follow-up turn to a completed/failed/cancelled task (expected_turn_id is mandatory).

        Check `get_result(task_id)`'s `summary.session_context.next_step_recommendation` and the
        subagent's opening handoff advice first: reuse via `reply_task` only when context is still
        light (`continue_same_task`) or when same-repo uncommitted work prevents opening a fresh
        write task; otherwise finish/commit the step and start a fresh `create_task`.
        """
        kwargs: dict[str, Any] = {"task_id": task_id, "expected_turn_id": expected_turn_id, "prompt": prompt}

        def _direct() -> Any:
            assert svc is not None
            return svc.reply_task(task_id, expected_turn_id, prompt)

        return _dispatch("reply_task", kwargs, _direct)

    @mcp.tool()
    def get_result(task_id: str, turn_id: int | None = None) -> str:
        """Idempotently retrieve the persisted result and summary for a task turn."""
        kwargs: dict[str, Any] = {"task_id": task_id, "turn_id": turn_id}

        def _direct() -> Any:
            assert svc is not None
            return svc.get_result(task_id, turn_id)

        return _dispatch("get_result", kwargs, _direct)

    @mcp.tool()
    def list_tasks(limit: int = 30) -> str:
        """List recent broker tasks with latest turn status and apply status."""
        kwargs: dict[str, Any] = {"limit": limit}

        def _direct() -> Any:
            assert svc is not None
            return {"tasks": svc.db.list_tasks(limit=limit)}

        return _dispatch("list_tasks", kwargs, _direct)

    @mcp.tool()
    def cancel_task(task_id: str) -> str:
        """Cancel a queued, starting, or running task and terminate its worker process group."""
        kwargs: dict[str, Any] = {"task_id": task_id}

        def _direct() -> Any:
            assert svc is not None
            return svc.cancel_task(task_id)

        return _dispatch("cancel_task", kwargs, _direct)

    @mcp.tool()
    def worktree_action(
        task_id: str,
        action: str,
        expected_patch_sha256: str | None = None,
        require_review_match: bool = False,
        plan_paths: list[str] | None = None,
        apply_category: str | None = None,
        resolution: str | None = None,
        note: str = "",
    ) -> str:
        """Perform diff, apply, discard, or resolve_conflict on a write task.

        For ``action="apply"`` when code files are modified and plan-review enforcement is enabled:
        - Pass ``plan_paths`` (list of repo-relative or absolute paths to plans with converged Part 2 reviews), OR
        - Pass ``apply_category="mechanical_batch"`` for mechanical batch work (mutually exclusive with ``plan_paths``).
        Code-review gate remains independently opt-in via ``require_review_match=True``.
        """
        kwargs: dict[str, Any] = {
            "task_id": task_id,
            "action": action,
            "expected_patch_sha256": expected_patch_sha256,
            "require_review_match": require_review_match,
            "plan_paths": plan_paths,
            "apply_category": apply_category,
            "resolution": resolution,
            "note": note,
        }

        def _direct() -> Any:
            assert svc is not None
            return svc.worktree_action(
                task_id,
                action,
                expected_patch_sha256=expected_patch_sha256,
                require_review_match=require_review_match,
                plan_paths=plan_paths,
                apply_category=apply_category,
                resolution=resolution,
                note=note,
            )

        return _dispatch("worktree_action", kwargs, _direct)

    @mcp.tool()
    def engine_status(refresh: bool = False) -> str:
        """Show real-time 5h/7d cloud quotas, freshness, cooldowns, reservations, and review guaranteed_slots."""
        kwargs: dict[str, Any] = {"refresh": refresh}

        def _direct() -> Any:
            assert svc is not None
            return svc.engine_status(refresh=refresh)

        return _dispatch("engine_status", kwargs, _direct)

    return mcp


def main() -> None:
    server = create_mcp_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
