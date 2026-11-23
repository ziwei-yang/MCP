"""CLI entrypoint (`agent-broker`) with strict recursion guard and parameter validation."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
import time

from agent_broker.db import BrokerDBError
from agent_broker.models import ErrorCode, TASK_ID_PATTERN
from agent_broker.proc import run_exec_gate
from agent_broker.runner import BrokerService


_TASK_ID_RE = re.compile(TASK_ID_PATTERN)


def _validate_task_id(tid: str) -> str:
    if not _TASK_ID_RE.match(tid):
        raise SystemExit(
            json.dumps(
                {
                    "error_code": ErrorCode.PERMISSION_ERROR.value,
                    "detail": f"Invalid task_id format: {tid!r} (must match {TASK_ID_PATTERN})",
                }
            )
        )
    return tid


def main(argv: list[str] | None = None) -> int:
    args_list = sys.argv[1:] if argv is None else argv

    # Internal gate helper is allowed inside worker subprocess (it is the gate itself!).
    if len(args_list) >= 2 and args_list[0] == "_exec-gate":
        return run_exec_gate(args_list[1])

    # Hard recursion guard: refuse all Broker CLI scheduling commands inside a Worker! (§4.3)
    if os.environ.get("AGENT_BROKER_WORKER") == "1":
        print(
            json.dumps(
                {
                    "error_code": ErrorCode.SAFETY_VIOLATION.value,
                    "detail": "Nested agent-broker CLI invocation is forbidden inside a worker (AGENT_BROKER_WORKER=1)",
                }
            ),
            file=sys.stderr,
        )
        return 2

    parser = argparse.ArgumentParser(prog="agent-broker", description="Multi-engine Subagent Broker CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init-config", help="Create default ~/.config/agent-broker/config.yaml (0600)")

    p_run = sub.add_parser("run", help="Execute a queued task turn")
    p_run.add_argument("task_id", type=str)
    p_run.add_argument("turn_id", type=int)

    p_st = sub.add_parser("status", help="Show engine and quota status")
    p_st.add_argument("--refresh", action="store_true")

    sub.add_parser("gc", help="Reap crashed attempts and prune expired logs/artifacts")

    p_watch = sub.add_parser("watch", help="Watch active and recent tasks")
    p_watch.add_argument("--interval", type=float, default=2.0)

    p_tail = sub.add_parser("tail", help="Tail logs for a task")
    p_tail.add_argument("task_id", type=str)
    p_tail.add_argument("-f", "--follow", action="store_true")

    p_cancel = sub.add_parser("cancel", help="Cancel a task")
    p_cancel.add_argument("task_id", type=str)

    p_apply = sub.add_parser("apply", help="Apply a completed task's patch to main working tree")
    p_apply.add_argument("task_id", type=str)
    p_apply.add_argument("--expected-patch-sha256", dest="patch_sha", default=None)
    p_apply.add_argument("--no-review-check", action="store_true")

    p_rc = sub.add_parser("resolve-conflict", help="Manually unlock a conflict_manual task")
    p_rc.add_argument("task_id", type=str)
    p_rc.add_argument("--resolution", choices=["applied", "aborted"], required=True)
    p_rc.add_argument("--note", default="")

    p_disc = sub.add_parser("discard", help="Discard an unapplied task")
    p_disc.add_argument("task_id", type=str)

    p_cc = sub.add_parser("clear-cooldown", help="Clear worker cooldowns and sticky blocks")
    p_cc.add_argument("--scope", default=None, help="Optional quota_scope_id to clear (default: all)")

    ns = parser.parse_args(args_list)
    svc = BrokerService()

    try:
        if ns.cmd == "init-config":
            p = svc.ensure_default_config()
            print(json.dumps({"config_path": str(p)}, ensure_ascii=False))
            return 0
        if ns.cmd == "run":
            tid = _validate_task_id(ns.task_id)
            if ns.turn_id < 1:
                raise SystemExit("turn_id must be >= 1")
            res = svc.run_turn(tid, ns.turn_id)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("status") == "completed" else 1
        if ns.cmd == "status":
            res = svc.engine_status(refresh=ns.refresh)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if ns.cmd == "gc":
            res = svc.gc()
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if ns.cmd == "cancel":
            tid = _validate_task_id(ns.task_id)
            res = svc.cancel_task(tid)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if ns.cmd == "apply":
            tid = _validate_task_id(ns.task_id)
            res = svc.worktree_action(
                tid,
                "apply",
                expected_patch_sha256=ns.patch_sha,
                require_review_match=not ns.no_review_check,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if ns.cmd == "resolve-conflict":
            tid = _validate_task_id(ns.task_id)
            res = svc.worktree_action(tid, "resolve_conflict", resolution=ns.resolution, note=ns.note)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if ns.cmd == "discard":
            tid = _validate_task_id(ns.task_id)
            res = svc.worktree_action(tid, "discard")
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if ns.cmd == "clear-cooldown":
            res = svc.db.clear_cooldowns(ns.scope)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if ns.cmd == "watch":
            try:
                while True:
                    tasks = svc.db.list_tasks(limit=20)
                    print("\033[2J\033[H", end="")
                    print(f"agent-broker watch ({time.strftime('%H:%M:%S')}) - {len(tasks)} recent tasks")
                    for t in tasks:
                        print(
                            f"  {t['task_id']}  t{t['latest_turn_id']}  {t['role']:<11} "
                            f"{str(t['latest_turn_status']):<10} apply={t['apply_status']:<10} "
                            f"worker={t['worker_id'] or '-'}"
                        )
                    time.sleep(ns.interval)
            except KeyboardInterrupt:
                return 0
        if ns.cmd == "tail":
            tid = _validate_task_id(ns.task_id)
            log_dir = svc.state_dir / "logs"
            matches = sorted(log_dir.glob(f"{tid}_t*.log"), key=lambda p: p.stat().st_mtime) if log_dir.is_dir() else []
            if not matches:
                print(f"No logs found for {tid}", file=sys.stderr)
                return 1
            log_path: Path = matches[-1]
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                print(f.read(), end="")
                if ns.follow:
                    try:
                        while True:
                            chunk = f.read()
                            if chunk:
                                print(chunk, end="", flush=True)
                            else:
                                time.sleep(0.3)
                    except KeyboardInterrupt:
                        pass
            return 0
    except BrokerDBError as exc:
        print(json.dumps({"error_code": exc.code.value, "detail": exc.message}, ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
