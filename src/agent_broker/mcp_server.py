"""MCP Stdio Server (`agent-broker-mcp`) exposing 7 task & status tools (empty when AGENT_BROKER_WORKER=1)."""

from __future__ import annotations

import json
import os
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:  # pragma: no cover - fallback for mcp 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[no-redef]

from agent_broker.db import BrokerDBError
from agent_broker.runner import BrokerService


def create_mcp_server(service: BrokerService | None = None) -> _MCPServer:
    mcp = _MCPServer("agent-broker")

    # Anti-recursion guard: inside a worker, expose ZERO tools (§4.3).
    if os.environ.get("AGENT_BROKER_WORKER") == "1":
        return mcp

    svc = service or BrokerService()

    def _safe(fn: Any) -> str:
        try:
            return json.dumps(fn(), ensure_ascii=False, indent=2)
        except BrokerDBError as exc:
            return json.dumps({"error_code": exc.code.value, "detail": exc.message}, ensure_ascii=False)
        except Exception as exc:
            return json.dumps({"error_code": "task_failed", "detail": str(exc)}, ensure_ascii=False)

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
        return _safe(
            lambda: svc.create_task(
                role=role,
                prompt=prompt,
                workdir=workdir,
                source_task_id=source_task_id,
                source_turn_id=source_turn_id,
                title=title,
                caller=caller,
                step=step,
                worker=worker,
                plan_stage=plan_stage,
                plan_path=plan_path,
                plan_part=plan_part,
            )
        )

    @mcp.tool()
    def reply_task(task_id: str, expected_turn_id: int, prompt: str) -> str:
        """Append a follow-up turn to a completed/failed/cancelled task (expected_turn_id is mandatory).

        Check `get_result(task_id)`'s `summary.session_context.next_step_recommendation` and the
        subagent's opening handoff advice first: reuse via `reply_task` only when context is still
        light (`continue_same_task`) or when same-repo uncommitted work prevents opening a fresh
        write task; otherwise finish/commit the step and start a fresh `create_task`.
        """
        return _safe(lambda: svc.reply_task(task_id, expected_turn_id, prompt))

    @mcp.tool()
    def get_result(task_id: str, turn_id: int | None = None) -> str:
        """Idempotently retrieve the persisted result and summary for a task turn."""
        return _safe(lambda: svc.get_result(task_id, turn_id))

    @mcp.tool()
    def list_tasks(limit: int = 30) -> str:
        """List recent broker tasks with latest turn status and apply status."""
        return _safe(lambda: {"tasks": svc.db.list_tasks(limit=limit)})

    @mcp.tool()
    def cancel_task(task_id: str) -> str:
        """Cancel a queued, starting, or running task and terminate its worker process group."""
        return _safe(lambda: svc.cancel_task(task_id))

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
        return _safe(
            lambda: svc.worktree_action(
                task_id,
                action,
                expected_patch_sha256=expected_patch_sha256,
                require_review_match=require_review_match,
                plan_paths=plan_paths,
                apply_category=apply_category,
                resolution=resolution,
                note=note,
            )
        )

    @mcp.tool()
    def engine_status(refresh: bool = False) -> str:
        """Show real-time 5h/7d cloud quotas, freshness, cooldowns, reservations, and review guaranteed_slots."""
        return _safe(lambda: svc.engine_status(refresh=refresh))

    return mcp


def main() -> None:
    server = create_mcp_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
