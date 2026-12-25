"""CLI entrypoint (`agent-broker`) with strict recursion guard and parameter validation."""

from __future__ import annotations

import argparse
from datetime import date as date_cls, datetime, time as dtime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any

from agent_broker.db import BrokerDBError
from agent_broker.models import ErrorCode, TASK_ID_PATTERN
from agent_broker.proc import run_exec_gate
from agent_broker.progress import IncrementalLogTailer, derive_task_title, extract_latest_progress
from agent_broker.runner import BrokerService, default_state_dir


_TASK_ID_RE = re.compile(TASK_ID_PATTERN)


def _latest_log(state_dir: Path, task_id: str, *, prefer_stdout: bool = False) -> Path | None:
    log_dir = state_dir / "logs"
    if not log_dir.is_dir():
        return None
    all_matches = list(log_dir.glob(f"{task_id}_t*.log"))
    if not all_matches:
        return None

    def _mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    if prefer_stdout:
        stdout_matches = [p for p in all_matches if not p.name.endswith(".err.log")]
        if stdout_matches:
            stdout_matches.sort(key=_mtime)
            return stdout_matches[-1]
    all_matches.sort(key=_mtime)
    return all_matches[-1]


def _resolve_task_worker_model(svc: BrokerService, task: dict, turn: dict) -> tuple[str, str]:
    worker_id = task.get("worker_id")
    model_id = task.get("model_id")
    active_aid = turn.get("active_attempt_id")
    if (not worker_id or not model_id) and active_aid and hasattr(svc.db, "readonly"):
        try:
            with svc.db.readonly() as conn:
                row = conn.execute(
                    "SELECT worker_id, model_id FROM attempts WHERE attempt_id=?",
                    (active_aid,),
                ).fetchone()
                if row is not None:
                    worker_id = worker_id or row["worker_id"]
                    model_id = model_id or row["model_id"]
        except Exception:
            pass
    return str(worker_id or "-"), str(model_id or "-")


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


def _compact_run_receipt(res: dict[str, Any]) -> dict[str, Any]:
    """Build a compact `run` receipt without dumping conclusion/diff/report bodies."""
    raw_summary = res.get("summary")
    summary: dict[str, Any] = raw_summary if isinstance(raw_summary, dict) else {}

    def _pick(key: str) -> Any:
        val = res.get(key)
        return summary.get(key) if val is None else val

    out: dict[str, Any] = {
        "task_id": res.get("task_id"),
        "turn_id": res.get("turn_id"),
        "role": res.get("role"),
        "status": res.get("status"),
        "apply_status": res.get("apply_status"),
        "worker_id": _pick("worker_id"),
        "model_id": _pick("model_id"),
        "patch_sha256": _pick("patch_sha256"),
        "error_code": _pick("error_code"),
    }
    review_verdict = summary.get("review_verdict")
    if review_verdict is not None:
        out["review_verdict"] = review_verdict
    changed_files = summary.get("changed_files")
    if isinstance(changed_files, list) and changed_files:
        out["changed_files_count"] = len(changed_files)
    dual_review = summary.get("dual_review")
    if isinstance(dual_review, dict):
        compact_dual = {
            key: dual_review.get(key)
            for key in (
                "mode",
                "succeeded_routes",
                "failed_routes",
                "degraded_to_single",
                "partial_failure",
                "models",
            )
        }
        if dual_review.get("notice"):
            compact_dual["notice"] = dual_review["notice"]
        out["dual_review"] = compact_dual
    plan_review_src = res.get("plan_review")
    if not isinstance(plan_review_src, dict):
        plan_review_src = summary.get("plan_review")
    if isinstance(plan_review_src, dict):
        compact_pr: dict[str, Any] = {
            "status": plan_review_src.get("status"),
            "converged": plan_review_src.get("converged"),
        }
        if plan_review_src.get("reason"):
            compact_pr["reason"] = plan_review_src["reason"]
        out["plan_review"] = compact_pr
    session_context = summary.get("session_context")
    if isinstance(session_context, dict):
        next_step = session_context.get("next_step_recommendation")
        if next_step is not None:
            out["next_step_recommendation"] = next_step
    if summary.get("fallback_reason"):
        out["fallback_reason"] = summary["fallback_reason"]
    if summary.get("log_path"):
        out["log_path"] = summary["log_path"]
    if res.get("status") != "completed":
        err_source: Any = None
        if isinstance(raw_summary, dict):
            err_source = summary.get("error") or summary.get("conclusion")
        if not err_source:
            detail = res.get("detail")
            if isinstance(detail, str) and detail:
                err_source = detail
        if not err_source and isinstance(raw_summary, str) and raw_summary:
            err_source = raw_summary
        raw_err = str(err_source or "").strip()
        if raw_err:
            preview = raw_err[:300]
            if len(raw_err) > 300:
                preview += "..."
            out["error_preview"] = preview
    out["next_action"] = "call get_result(task_id) for full conclusion"
    return out


def _cmd_tmux_status(ns: argparse.Namespace, svc: BrokerService | None) -> int:
    """`agent-broker tmux-status`: render (and optionally cache) the tmux status segment."""
    from agent_broker.tmux_status import (
        ACTIVE_QUERY_LIMIT,
        MAX_SUBAGENT_LINES,
        collect_active_subagents,
        count_active_subagents,
        load_claude_passive_cache,
        render_subagent_grid_rows,
        render_subagent_rows,
        render_tmux_pair,
        subagent_grid_col_width,
        write_tmux_cache_files,
    )

    if ns.from_json:
        try:
            with open(Path(ns.from_json).expanduser(), "r", encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, ValueError) as exc:
            print(json.dumps({"error": f"cannot read status JSON {ns.from_json!r}: {exc}"}), file=sys.stderr)
            return 1
        if not isinstance(payload, dict):
            print(json.dumps({"error": f"status JSON {ns.from_json!r} is not an object"}), file=sys.stderr)
            return 1
    else:
        assert svc is not None
        payload = svc.engine_status(refresh=ns.refresh)

    passive = load_claude_passive_cache(Path(ns.claude_cache) if ns.claude_cache else None)
    active: list[dict] = []
    total_active = 0
    if not ns.no_active:
        if ns.state_dir:
            state_dir = Path(ns.state_dir).expanduser()
        else:
            svc_state_dir = getattr(svc, "state_dir", None) if svc is not None else None
            state_dir = Path(svc_state_dir) if svc_state_dir else default_state_dir()
        total_active = count_active_subagents(state_dir)
        if total_active > 0:
            active = collect_active_subagents(state_dir, limit=ACTIVE_QUERY_LIMIT)

    inline_active = active if getattr(ns, "inline_active", False) else None
    now_ts = time.time()
    wide, narrow = render_tmux_pair(
        payload,
        now=now_ts,
        claude_passive=passive,
        active_subagents=inline_active,
    )
    sub_wide = render_subagent_rows(
        active, narrow=False, max_lines=ACTIVE_QUERY_LIMIT, total_active=total_active, now=now_ts
    )
    sub_narrow = render_subagent_rows(
        active, narrow=True, max_lines=ACTIVE_QUERY_LIMIT, total_active=total_active, now=now_ts
    )
    sub_wide2 = render_subagent_grid_rows(
        active, cols=2, max_lines=ACTIVE_QUERY_LIMIT, total_active=total_active, now=now_ts
    )
    sub_wide3 = render_subagent_grid_rows(
        active, cols=3, max_lines=ACTIVE_QUERY_LIMIT, total_active=total_active, now=now_ts
    )
    sub_wide4 = render_subagent_grid_rows(
        active, cols=4, max_lines=ACTIVE_QUERY_LIMIT, total_active=total_active, now=now_ts
    )
    col_w = subagent_grid_col_width(active, total_active=total_active, now=now_ts)
    if ns.write_cache_dir:
        write_tmux_cache_files(
            Path(ns.write_cache_dir),
            wide,
            narrow,
            has_active=bool(active),
            subagent_rows_wide=sub_wide,
            subagent_rows_narrow=sub_narrow,
            subagent_rows_wide2=sub_wide2,
            subagent_rows_wide3=sub_wide3,
            subagent_rows_wide4=sub_wide4,
            subagent_col_width=col_w,
        )
    if not ns.quiet:
        if getattr(ns, "show_subagents", False):
            for row in (sub_narrow if ns.narrow else sub_wide)[:MAX_SUBAGENT_LINES]:
                print(row)
        else:
            print(narrow if ns.narrow else wide)
    return 0


def _err(detail: str, code: str = ErrorCode.CONFIG_ERROR.value) -> int:
    print(json.dumps({"error_code": code, "detail": detail}, ensure_ascii=False), file=sys.stderr)
    return 2


def _state_dir_arg(ns: argparse.Namespace) -> Path:
    return Path(ns.state_dir).expanduser() if getattr(ns, "state_dir", None) else default_state_dir()


def _load_config_readonly() -> object | None:
    """Parse config.yaml (+ tier schedule) without publishing, locking or touching state.db; ``None`` on any failure."""
    try:
        from agent_broker.adapters import build_default_registry
        from agent_broker.config import apply_account_schedule, apply_tier_schedule, parse_and_validate_config
        from agent_broker.runner import default_config_path

        path = default_config_path()
        if not path.is_file():
            return None
        cfg = parse_and_validate_config(
            path.read_text(encoding="utf-8"), driver_buckets=build_default_registry().driver_buckets()
        )
        try:
            cfg = apply_tier_schedule(cfg, path)
        except Exception:
            pass
        try:
            cfg, _ = apply_account_schedule(cfg, path, state_dir=None)
        except Exception:
            pass
        return cfg
    except Exception:
        return None


def _parse_day(text: str, flag: str) -> "date_cls":
    try:
        return date_cls.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{flag} must be YYYY-MM-DD, got {text!r}") from None


def _cmd_dashboard(ns: argparse.Namespace) -> int:
    """`agent-broker dashboard`: strictly read-only (opens state.db with mode=ro; never migrates)."""
    from agent_broker.analytics import build_report
    from agent_broker.dashboard import default_reports_dir, render_terminal, report_to_json, write_snapshot

    since: float | None = None
    until: float | None = None
    try:
        if ns.date_from:
            since = datetime.combine(_parse_day(ns.date_from, "--from"), dtime.min).timestamp()
        if ns.date_to:
            until = datetime.combine(_parse_day(ns.date_to, "--to") + timedelta(days=1), dtime.min).timestamp()
        if since is not None and until is not None and until <= since:
            raise ValueError("--to must not be earlier than --from")
        sdir = _state_dir_arg(ns)
        report = build_report(sdir / "state.db", window=ns.window, since=since, until=until,
                              config=_load_config_readonly())
    except ValueError as exc:
        return _err(str(exc))
    if ns.as_json:
        print(report_to_json(report))
    else:
        print(render_terminal(report, explain=getattr(ns, "explain", False)), end="")
    if ns.snapshot:
        out_dir = Path(ns.out).expanduser() if ns.out else default_reports_dir(sdir)
        html_path, json_path = write_snapshot(report, out_dir)
        stream = sys.stderr if ns.as_json else sys.stdout
        print(f"snapshot html: {html_path}", file=stream)
        print(f"snapshot json: {json_path}", file=stream)
    return 0


def _cmd_usage_backfill(ns: argparse.Namespace) -> int:
    from agent_broker.db import BrokerDB
    from agent_broker.log_usage import run_usage_backfill

    sdir = _state_dir_arg(ns)
    sdir.mkdir(parents=True, exist_ok=True)
    res = run_usage_backfill(BrokerDB(sdir / "state.db"), sdir)
    if ns.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print("usage-backfill: " + " ".join(f"{k}={v}" for k, v in res.items()))
    return 0


def _cmd_mainchat_scan(ns: argparse.Namespace) -> int:
    from dataclasses import asdict

    from agent_broker.db import BrokerDB
    from agent_broker.mainchat import SOURCES, scan_main_chat

    sources = tuple(s.strip() for s in ns.sources.split(",") if s.strip()) if ns.sources else SOURCES
    bad = [s for s in sources if s not in SOURCES]
    if not sources or bad:
        return _err(f"unknown main-chat source(s): {bad or sources}; allowed: {','.join(SOURCES)}")
    if ns.max_files is not None and ns.max_files < 1:
        return _err("--max-files must be >= 1")
    sdir = _state_dir_arg(ns)
    sdir.mkdir(parents=True, exist_ok=True)
    res = scan_main_chat(BrokerDB(sdir / "state.db"), sources=sources, state_dir=sdir, max_files=ns.max_files)
    if ns.as_json:
        print(json.dumps(asdict(res), ensure_ascii=False, indent=2))
        return 0
    print(f"mainchat-scan: broker_sessions_excluded={res.broker_session_count}")
    for name, st in res.sources.items():
        print(
            f"  {name:<6} status={st.status:<20} ingested={st.events_ingested} "
            f"excluded_broker={st.events_excluded_broker} duplicate={st.events_duplicate} "
            f"skipped={st.events_skipped} files={st.files_scanned}"
            + (f" warnings={';'.join(st.warnings[:3])}" if st.warnings else "")
        )
    return 0


def _cli_plan_review_settings_path() -> Path:
    """和 runner.plan_review_settings() 走同一个取法：环境变量 → config.yaml 旁边 → 默认目录。"""
    from agent_broker.config import plan_review_settings_path
    from agent_broker.runner import default_config_path

    return plan_review_settings_path(default_config_path())


def _triple_enable_blockers(db: BrokerDB, shared_dict_path: str | None) -> list[str]:
    """What is still missing before the new (three-lane) review may be switched on."""
    from agent_broker import plan_review as pr
    from agent_broker.config import load_plan_review_settings
    from agent_broker.rule_book import rules_repo_from_dictionary_path

    settings, _warnings = load_plan_review_settings(_cli_plan_review_settings_path())
    rules_repo = None
    if shared_dict_path:
        rules_repo = rules_repo_from_dictionary_path(Path(shared_dict_path))
    with db.readonly() as conn:
        check = pr.check_triple_enable_preconditions(conn, rules_repo=rules_repo, settings=settings)
    return list(check.blockers)


def _triple_on_after(db: BrokerDB, *, enabled: bool | None = None, scheme: str | None = None) -> bool:
    """Whether the DB will say "scheme triple and the total switch on" after this write (None: left as it is)."""
    enabled_after = db.get_plan_gate_settings()[0] if enabled is None else bool(enabled)
    scheme_after = scheme if scheme is not None else db.get_plan_gate_scheme()
    return enabled_after and scheme_after == "triple"


def _triple_on_blockers_after(
    db: BrokerDB,
    *,
    enabled: bool | None = None,
    scheme: str | None = None,
    shared_dict: str | None = None,
) -> list[str]:
    """What forbids a plan-gate write that would leave "scheme triple and the total switch on".

    Every command that writes the total switch, the scheme or the shared dictionary calls
    this first, with the values it is about to write (None: left as it is in the DB). The
    question is what the DB will say afterwards, not which option was typed: a scheme
    written down while the switch was off counts when the switch is turned on later.
    Empty when the write does not end in that state (the old way is never checked) or
    when the enable check passes.
    """
    if not _triple_on_after(db, enabled=enabled, scheme=scheme):
        return []
    return _triple_enable_blockers(db, shared_dict if shared_dict is not None else db.get_plan_gate_settings()[1])


def _part1_baseline_payload(
    db: BrokerDB, *, enabled: bool | None = None, scheme: str | None = None
) -> dict[str, Any]:
    """The Part 1 baseline of plans that passed before the three lanes were on (plan T28).

    Called after the enable check passed and before the flags are written. Only a write
    that ends with the three lanes on records it; any other write adds nothing to the output.
    """
    if not _triple_on_after(db, enabled=enabled, scheme=scheme):
        return {}
    from agent_broker.plan_review import backfill_part1_baseline

    return {"part1_baseline": backfill_part1_baseline(db)}


def _cmd_plan_gate(ns: argparse.Namespace) -> int:
    """`agent-broker plan-gate {status,enable,disable,set-scheme}`: manage DB-backed apply plan gate without load_config()."""
    from agent_broker.db import (
        BrokerDB,
        read_plan_gate_scheme_readonly,
        read_plan_gate_settings_readonly,
    )
    from agent_broker.rule_dict import has_usable_code_classifier, load_dictionary_file

    action = getattr(ns, "action", None)
    shared_dict_arg = getattr(ns, "shared_dict", None)
    scheme_arg = getattr(ns, "scheme", None)
    sdir = _state_dir_arg(ns)
    db_path = sdir / "state.db"

    if action not in ("status", "enable", "disable", "set-scheme"):
        return _err(
            f"unknown plan-gate action {action!r}; expected status, enable, disable, or set-scheme"
        )
    if action != "enable" and shared_dict_arg is not None:
        return _err("--shared-dict is only valid with 'plan-gate enable'")
    if action == "set-scheme" and scheme_arg not in ("legacy", "triple"):
        return _err("plan-gate set-scheme needs --scheme legacy or --scheme triple")
    if action == "enable" and scheme_arg not in (None, "legacy", "triple"):
        return _err("plan-gate enable needs --scheme legacy or --scheme triple")

    if action == "status":
        enabled, shared_dict = read_plan_gate_settings_readonly(db_path)
        print(
            json.dumps(
                {
                    "action": "status",
                    "enabled": enabled,
                    "scheme": read_plan_gate_scheme_readonly(db_path),
                    "shared_rule_dictionary_path": shared_dict,
                    "db_path": str(db_path),
                    "db_exists": db_path.is_file(),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if action == "enable":
        db = BrokerDB(db_path)
        missing_tables, missing_cols = db.verify_plan_gate_schema()
        if missing_tables or missing_cols:
            return _err(
                f"state.db schema incomplete after upgrade: "
                f"missing_tables={list(missing_tables)}, missing_apply_journals_columns={list(missing_cols)}"
            )
        resolved_shared_dict: str | None = None
        if shared_dict_arg is not None:
            raw = str(shared_dict_arg).strip()
            if not raw:
                return _err("--shared-dict must be a non-empty file path")
            sp = Path(raw).expanduser().resolve()
            if not sp.is_file():
                return _err(f"--shared-dict file does not exist or is not a file: {sp}")
            rd = load_dictionary_file(sp, workspace_root=sp.parent)
            if not has_usable_code_classifier(rd):
                return _err(
                    f"--shared-dict at {sp} is unreadable or has no usable edit_code classification config"
                )
            resolved_shared_dict = str(sp)
        blockers = _triple_on_blockers_after(
            db, enabled=True, scheme=scheme_arg, shared_dict=resolved_shared_dict
        )
        if blockers:
            if scheme_arg == "triple":
                return _err("plan-gate enable --scheme triple 还不能开：" + "；".join(blockers))
            return _err(
                "plan-gate enable 还不能开（库里记的方案是 triple，开了就是新审核）：" + "；".join(blockers)
            )
        settings: dict[str, object] = {"enabled": True}
        if resolved_shared_dict is not None:
            settings["shared_rule_dictionary_path"] = resolved_shared_dict
        if scheme_arg is not None:
            settings["review_scheme"] = scheme_arg
        baseline = _part1_baseline_payload(db, enabled=True, scheme=scheme_arg)
        enabled, shared_dict = db.set_plan_gate_settings(**settings)
        print(
            json.dumps(
                {
                    "action": "enable",
                    "enabled": enabled,
                    "shared_rule_dictionary_path": shared_dict,
                    "db_path": str(db_path),
                    **baseline,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if action == "set-scheme":
        db = BrokerDB(db_path)
        enabled_now, shared_dict_now = db.get_plan_gate_settings()
        blockers = _triple_on_blockers_after(db, scheme=str(scheme_arg))
        if blockers:
            return _err("plan-gate set-scheme triple 还不能开：" + "；".join(blockers))
        baseline = _part1_baseline_payload(db, scheme=str(scheme_arg))
        db.set_plan_gate_scheme(str(scheme_arg))
        print(
            json.dumps(
                {
                    "action": "set-scheme",
                    "scheme": scheme_arg,
                    "enabled": enabled_now,
                    "shared_rule_dictionary_path": shared_dict_now,
                    "db_path": str(db_path),
                    **baseline,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    db = BrokerDB(db_path)
    enabled, shared_dict = db.set_plan_gate_settings(enabled=False)
    print(
        json.dumps(
            {
                "action": "disable",
                "enabled": enabled,
                "shared_rule_dictionary_path": shared_dict,
                "db_path": str(db_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


_LANE_LABELS_ZH = {"forward1": "正向第一路", "forward2": "正向第二路", "adversary": "反方"}
_LANE_STATE_ZH = {"final": "最终有效", "replaced": "被换下", "failed": "没跑成", "running": "在跑"}


def _cmd_plan_review(ns: argparse.Namespace) -> int:
    """`agent-broker plan-review status [--plan <路径>]`：计划审核的情况（T19、T28）。只读打开库，不升级、不改库。

    带 --plan：这份计划第 1 部分最近一轮三路审核，和两个部分各自的状态；只跑过两路、一条三路
    记录都没有的计划也一样显示。不带：全部正在跑的第 1 部分三路审核。
    """
    from agent_broker.analytics import SchemaInfo, open_ro, plan_lane_status

    action = getattr(ns, "action", "status")
    if action in _PLAN_REVIEW_WRITE_ACTIONS:
        # T13：提异议要写库、要派复核，走完整的服务。
        svc = BrokerService(state_dir=_state_dir_arg(ns)) if getattr(ns, "state_dir", None) else BrokerService()
        return _PLAN_REVIEW_WRITE_ACTIONS[action](ns, svc)
    if action == "notice":
        return _plan_review_notice(ns)
    if action != "status":
        # T14：waive / continue / decide 先在对话记录里核对使用者原话。
        return _cmd_plan_review_write(ns)
    db_path = _state_dir_arg(ns) / "state.db"
    plan = getattr(ns, "plan", None)
    reviews: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    overview: dict[str, Any] | None = None
    has_triple = False
    conn = open_ro(db_path)
    if conn is not None:
        try:
            schema = SchemaInfo(conn)
            reviews = plan_lane_status(conn, schema, plan=plan)
            has_triple = bool(reviews)
            pending = _pending_objections_for_status(conn, plan)
            if has_triple or (plan and schema.has("plan_reviews", "scheme")):
                # T14：各部分的状态、未处理的问题、父进程已不在的父轮。带 --plan 时没有三路记录也走
                # 这里；旧版本的库没有 scheme 这一列，照旧走后面那一支，免得查没有的列报错。
                overview = _plan_review_overview(conn, plan)
                reviews = overview["reviews"] if plan else overview["running"]
        finally:
            conn.close()
    if overview is not None:
        if getattr(ns, "as_json", False):
            extra = {k: overview[k] for k in ("stale", "parts", "lines")}
            if not has_triple and pending:
                extra["pending_objections"] = pending
            print(json.dumps({"action": "status", "plan": plan, "reviews": reviews, **extra}, ensure_ascii=False, indent=2))
            return 0
        if not has_triple:
            # 只跑过两路，或者一条审核记录都没有。
            print("\n".join(overview["lines"]) if overview["parts"] else "这份计划没有审核记录。")
            _print_pending_objections(pending)
            return 0
        if not reviews:
            print("没有正在跑的多路正反审核。")
            print("\n".join(overview["lines"]))
            return 0
    if getattr(ns, "as_json", False):
        payload: dict[str, Any] = {"action": "status", "plan": plan, "reviews": reviews}
        if pending:
            payload["pending_objections"] = pending
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if not reviews:
        print("这份计划没有多路正反审核记录。" if plan else "没有正在跑的多路正反审核。")
        _print_pending_objections(pending)
        return 0
    for rv in reviews:
        print(
            f"{rv.get('plan_rel_path') or '?'} 第 {rv.get('plan_part') or '?'} 部分 | "
            f"审核 #{rv['review_id']}（{rv['review_task_id']} 第 {rv['review_turn_id']} 轮）| "
            f"状态 {rv.get('status') or '?'}"
        )
        for ln in rv["lanes"]:
            lane = str(ln["lane"])
            state = str(ln["state"])
            tail = "，沿用上一次没跑完的那一轮" if ln.get("reused") else f"，补答 {int(ln.get('reask_count') or 0)} 次"
            print(
                f"  {lane} {_LANE_LABELS_ZH.get(lane, lane)}：{_LANE_STATE_ZH.get(state, state)}，"
                f"第 {ln.get('model_index') or '?'} 个模型 {ln.get('model') or '?'}"
                f"（{ln.get('model_family') or '?'}），子任务 {ln.get('child_task_id') or '-'}{tail}"
            )
        seen = {str(ln["lane"]) for ln in rv["lanes"]}
        settled = str(rv.get("status") or "") in ("converged", "not_converged", "needs_user")
        for lane in ("forward1", "forward2", "adversary"):
            if lane not in seen:
                if settled and lane in ("forward1", "forward2"):
                    print(f"  {lane} {_LANE_LABELS_ZH[lane]}：未派（本轮正向只跑了一路）")
                else:
                    print(f"  {lane} {_LANE_LABELS_ZH[lane]}：还没有记录")
        print(f"  被换下 {int(rv.get('replaced_lanes') or 0)} 路")
    _print_pending_objections(pending)
    if overview is not None and overview["lines"]:
        print("\n".join(overview["lines"]))
    return 0


def _plan_review_notice(ns: argparse.Namespace) -> int:
    """`plan-review notice --id <通知 ID>`：看一条通知的全文。只读打开库，不改「转告过没有」。

    hook 一次贴不下的单条通知会截断，并写明用这条命令看全文。
    """
    from agent_broker.analytics import SchemaInfo, open_ro

    notice_id = getattr(ns, "notice_id", None)
    if notice_id is None:
        return _err("plan-review notice 要带 --id <通知 ID>")
    db_path = _state_dir_arg(ns) / "state.db"
    conn = open_ro(db_path)
    if conn is None:
        return _err(f"找不到库：{db_path}")
    try:
        row = None
        if SchemaInfo(conn).has("plan_notices", "body"):
            row = conn.execute(
                "SELECT id, kind, body, created_at, delivered_at FROM plan_notices WHERE id=?", (int(notice_id),)
            ).fetchone()
    finally:
        conn.close()
    if row is None:
        return _err(f"库里没有通知 #{int(notice_id)}")
    if getattr(ns, "as_json", False):
        print(json.dumps({"action": "notice", **dict(row)}, ensure_ascii=False, indent=2))
    else:
        print(f"通知 #{row['id']}（{row['kind']}，{'转告过' if row['delivered_at'] is not None else '还没转告'}）")
        print(row["body"])
    return 0


def _pending_objections_for_status(conn: Any, plan: str | None) -> list[dict[str, Any]]:
    """`plan-review status` 顺带列出还没定的异议（T13）。只读；没有异议时什么都不多显示。"""
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_objections'"
        ).fetchone()
        if has_table is None:
            return []
        from agent_broker import plan_objection as po

        rows = po.pending_objections_conn(conn)
    except sqlite3.Error:
        return []
    if plan:
        wanted = {str(plan)}
        try:
            wanted.add(str(Path(plan).expanduser().resolve()))
        except OSError:
            pass
        rows = [
            r
            for r in rows
            if r["plan_rel_path"] in wanted or f"{r['plan_repo_root']}/{r['plan_rel_path']}" in wanted
        ]
    return rows


def _print_pending_objections(pending: list[dict[str, Any]]) -> None:
    if not pending:
        return
    from agent_broker import plan_objection as po

    print(po.format_pending(pending))


def _plan_review_object(ns: argparse.Namespace, svc: BrokerService, *, rechecker: Any = None) -> int:
    """`plan-review object --finding <问题 ID> --reason-file <文件>`：提异议并派复核（T13）。

    --finding 和 --reason-file 可以各给几次，一一对应（只给一个理由文件就几条共用），同一次
    提的几条合成一次复核。`--rerun` 把停在「待核对」的异议照同一条再派一次。
    退出码：0 都登记了，1 有没登记的，2 参数不对。
    """
    from agent_broker import plan_objection as po

    author_family = getattr(ns, "author_family", None)
    if getattr(ns, "rerun", False):
        identity = _plan_identity(getattr(ns, "plan", None))
        result = po.rerun_rechecks(
            svc,
            plan_repo_root=identity.plan_repo_root if identity else None,
            plan_rel_path=identity.plan_rel_path if identity else None,
            rechecker=rechecker,
            author_family=author_family,
        )
    else:
        findings = [str(f) for f in (getattr(ns, "finding", None) or [])]
        files = [str(f) for f in (getattr(ns, "reason_file", None) or [])]
        if not findings or not files or len(files) not in (1, len(findings)):
            return _err("plan-review object 要给 --finding 和 --reason-file（一一对应，或者几条共用一个理由文件）")
        items: list[tuple[int, str]] = []
        for index, raw in enumerate(findings):
            number = raw.strip().lstrip("Ff")
            if not number.isdigit():
                return _err(f"问题 ID 认不出来：{raw}")
            try:
                reason = Path(files[index if len(files) > 1 else 0]).expanduser().read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                return _err(f"理由文件读不出来：{exc}")
            items.append((int(number), reason))
        result = po.file_objections(svc, items, rechecker=rechecker, author_family=author_family)
    if getattr(ns, "as_json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for row in result["filed"]:
            verdict = row.get("review_verdict") or row.get("recheck_state") or ""
            print(f"问题 F{row['finding_id']}：异议已登记，现在是「{row['status']}」（复核：{verdict}）")
        for row in result["refused"]:
            print(f"问题 F{row['finding_id']}：没有登记。{row['reason']}")
        if result.get("notice"):
            print(result["notice"])
    return 1 if result["refused"] else 0


def _plan_identity(plan: str | None) -> Any:
    if not plan:
        return None
    from agent_broker.plan_review import resolve_plan_identity

    return resolve_plan_identity(str(plan), base_repo_root=Path.cwd())


_PLAN_REVIEW_WRITE_ACTIONS: dict[str, Any] = {
    "object": _plan_review_object,
}


def _plan_review_overview(conn: Any, plan: str | None) -> dict[str, Any]:
    """`plan-review status` 在各路情况之外多显示的部分（T14）。只读。"""
    from agent_broker import user_quotes as uq
    from agent_broker.config import PlanReviewSettings, load_plan_review_settings

    try:
        settings, _warnings = load_plan_review_settings(_cli_plan_review_settings_path())
    except Exception:
        settings = PlanReviewSettings()
    return uq.status_overview(conn, plan=plan, parent_gone_minutes=settings.parent_gone_minutes)


def _cmd_plan_review_write(ns: argparse.Namespace) -> int:
    """`agent-broker plan-review waive|continue|decide`：使用者原话放行、加一轮、定异议（T14 + T13 统一入口）。

    命令里只给原话，不写「使用者已同意」这类结论：原话要在对话记录里对得上，
    放行和定异议还要由作者以外的一方核对（--author-family 必填）。没成的返回码是 1。
    """
    from agent_broker import plan_review as pr
    from agent_broker import user_quotes as uq
    from agent_broker.config import PlanReviewSettings, load_plan_review_settings
    from agent_broker.db import BrokerDB
    from agent_broker.rule_book import rules_repo_from_dictionary_path

    action = str(ns.action)
    finding = getattr(ns, "finding", None)
    if isinstance(finding, (list, tuple)):
        finding = finding[0] if finding else None
    quote = getattr(ns, "quote", None)
    author_family = (getattr(ns, "author_family", None) or "").strip()
    finding_num: int | None = None
    if action in ("waive", "decide"):
        if finding is None:
            return _err(f"plan-review {action} 要带 --finding <问题 ID>")
        raw_num = str(finding).strip().lstrip("Ff")
        if not raw_num.isdigit():
            return _err(f"问题 ID 认不出来：{finding}")
        finding_num = int(raw_num)
        if not author_family:
            return _err(f"plan-review {action} 必须带 --author-family <作者模型家族>，守住作者以外的一方核对")
    if action in ("waive", "continue") and not (quote or "").strip():
        return _err(f"plan-review {action} 要带 --quote \"<使用者原话>\"")
    if action == "continue" and (not getattr(ns, "plan", None) or getattr(ns, "part", None) is None):
        return _err("plan-review continue 要带 --plan <路径> --part 1")
    state_dir = _state_dir_arg(ns)
    db_path = state_dir / "state.db"
    if not db_path.is_file():
        return _err(f"找不到库：{db_path}")
    db = BrokerDB(db_path)
    try:
        settings, _warnings = load_plan_review_settings(_cli_plan_review_settings_path())
    except Exception:
        settings = PlanReviewSettings()
    _enabled, shared_dict = db.get_plan_gate_settings()

    def _service() -> BrokerService:
        svc = BrokerService()
        if Path(svc.state_dir).resolve() != state_dir.resolve():
            raise RuntimeError("--state-dir 和调度用的状态目录不是同一个，不派核对子任务")
        return svc

    env = uq.build_env(
        db,
        state_dir=state_dir,
        config=_load_config_readonly(),
        service_factory=_service,
        author_family=author_family or None,
        lookback_days=settings.quote_lookback_days,
        rules_repo=rules_repo_from_dictionary_path(Path(shared_dict)) if shared_dict else None,
        settings=settings,
    )
    if action == "waive":
        assert finding_num is not None
        out = uq.waive(db, env, finding_id=finding_num, quote=str(quote))
    elif action == "decide":
        assert finding_num is not None
        out = uq.decide(db, env, finding_id=finding_num, quote=quote if (quote or "").strip() else None)
    else:
        try:
            ident = pr.resolve_plan_identity(str(ns.plan), base_repo_root=Path.cwd())
        except Exception as exc:
            return _err(f"计划路径认不出来：{exc}")
        out = uq.continue_round(
            db, env, plan_repo_root=ident.plan_repo_root, plan_rel_path=ident.plan_rel_path,
            plan_part=int(ns.part), quote=str(quote),
        )
    if getattr(ns, "as_json", False):
        print(json.dumps(out.to_dict(), ensure_ascii=False, indent=2))
    else:
        print("\n".join(uq.outcome_lines(out)))
    done = (uq.OUTCOME_RELEASED, uq.OUTCOME_REGISTERED, uq.OUTCOME_DECIDED, uq.OUTCOME_SAVED)
    return 0 if out.outcome in done else 1


def _cmd_benchmark_list(ns: argparse.Namespace) -> int:
    from agent_broker.benchmark import BENCHMARK_QUESTIONS

    items = [
        {
            "question_id": q.question_id,
            "prompt": q.prompt,
            "checks": [{"check": c.check_id, "kind": c.kind, "key": c.key, "expected": c.expected} for c in q.checks],
        }
        for q in BENCHMARK_QUESTIONS
    ]
    if ns.as_json:
        print(json.dumps(items, ensure_ascii=False, indent=2, default=str))
    else:
        for it in items:
            print(f"{it['question_id']}: {len(it['checks'])} checks ({', '.join(c['check'] for c in it['checks'])})")
    return 0


def _cmd_benchmark_run(ns: argparse.Namespace, svc: BrokerService) -> int:
    from agent_broker import benchmark

    try:
        results = benchmark.run_benchmark(svc, only=ns.only, question=ns.question)
    except ValueError as exc:
        return _err(str(exc))
    if ns.as_json:
        print(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    else:
        for r in results:
            wid, qid, st = (str(r.get(k) or "-") for k in ("worker_id", "question_id", "status"))
            print(f"{wid:<16} {qid:<20} {st}")
    return 0


def _add_plan_exam_parser(sub: Any) -> None:
    """`plan-exam {program,run,status,import,approve,revoke}`: the exam and usable-model list (plan 4.11, P27)."""
    p_exam = sub.add_parser("plan-exam", help="Plan-review exam: program, run, status, import, approve, revoke")
    exam_sub = p_exam.add_subparsers(dest="exam_cmd", required=True)

    def _common(p: Any, *, rules: bool) -> None:
        p.add_argument("--state-dir", dest="state_dir", default=None, help="Broker state dir (isolated dir for an exam)")
        p.add_argument("--exam-dir", dest="exam_dir", default=None, help="Exam data dir (default: packaged exam_data)")
        if rules:
            p.add_argument("--rules-ref", dest="rules_ref", required=True, help="Git ref of the rule repo to read")
            p.add_argument("--rules-repo", dest="rules_repo", default=None, help="Rule repo path (default: from plan gate)")

    _common(exam_sub.add_parser("program", help="Run the program papers (no model)"), rules=True)
    p_run = exam_sub.add_parser("run", help="Run the model papers (starts real model tasks)")
    _common(p_run, rules=True)
    p_run.add_argument("--papers", default=None, help="Comma-separated paper numbers: only these, one pass")
    p_run.add_argument(
        "--with-quote-samples",
        dest="with_quote_samples",
        action="store_true",
        default=False,
        help="Also ask each model the user-quote check samples; replies are kept as they are, not scored",
    )
    p_run.add_argument("--worker", default=None, help="Examine only this worker (default: one process per model; explicit Fable allowed)")
    p_run.add_argument("--lanes", default=None, help="Comma-separated: adversary,forward,checker (default: all)")
    p_run.add_argument("--periodic", action="store_true", default=False, help="Periodic re-exam (one pass)")
    p_run.add_argument(
        "--restart-period",
        dest="restart_period",
        action="store_true",
        default=False,
        help="Start a new exam period now and examine it again (after answers were re-checked)",
    )
    p_status = exam_sub.add_parser("status", help="Show usable models, program exam results and what is missing")
    _common(p_status, rules=False)
    p_import = exam_sub.add_parser("import", help="Import a result file of an isolated state dir")
    p_import.add_argument("--from", dest="source", required=True, help="Isolated state dir or its result file")
    p_import.add_argument("--state-dir", dest="state_dir", default=None, help="Target state dir (default: the live one)")
    p_approve = exam_sub.add_parser("approve", help="Approve model(s) or family(s) as usable with the user's quote")
    p_approve.add_argument(
        "--worker",
        dest="workers",
        action="append",
        required=True,
        help="Worker id, model id, or family name (repeatable or comma-separated)",
    )
    p_approve.add_argument("--quote", dest="quote", required=True, help="Verbatim user quote approving these models (non-empty)")
    p_approve.add_argument("--state-dir", dest="state_dir", default=None, help="Target state dir (default: the live one)")
    p_revoke = exam_sub.add_parser("revoke", help="Revoke model(s) or family(s) from the usable list")
    p_revoke.add_argument(
        "--worker",
        dest="workers",
        action="append",
        required=True,
        help="Worker id, model id, or family name to revoke (repeatable or comma-separated)",
    )
    p_revoke.add_argument("--state-dir", dest="state_dir", default=None, help="Target state dir (default: the live one)")


def _try_load_config_for_exam() -> Any:
    """能读到配置文件就读，用来把 worker_id 解析成家族和型号；没有或读不了时返回 None。"""
    cfg = _load_config_readonly()
    if cfg is None:
        return None
    try:
        from agent_broker.config import apply_planner_policy
        from agent_broker.runner import default_config_path

        cfg = apply_planner_policy(cfg, default_config_path())
    except Exception:
        pass
    return cfg


def _plan_exam_rules_repo(ns: argparse.Namespace, sdir: Path) -> Path | None:
    """The rule repo of an exam: --rules-repo, else the plan gate setting of this or the live state dir."""
    from agent_broker.db import read_plan_gate_settings_readonly
    from agent_broker.rule_book import rules_repo_from_dictionary_path

    if getattr(ns, "rules_repo", None):
        return Path(ns.rules_repo).expanduser()
    for candidate in (sdir, default_state_dir()):
        try:
            _enabled, shared = read_plan_gate_settings_readonly(candidate / "state.db")
        except Exception:
            continue
        if shared:
            repo = rules_repo_from_dictionary_path(Path(shared))
            if repo is not None:
                return repo
    return None


def _cmd_plan_exam(ns: argparse.Namespace) -> int:
    """plan-exam: line 1 is JSON, the following lines a short Chinese summary. Exit 0 ok, 1 not ok, 2 unusable."""
    from agent_broker import plan_exam as px
    from agent_broker.config import load_plan_review_settings
    from agent_broker.db import BrokerDB

    sdir = _state_dir_arg(ns)
    settings, _warnings = load_plan_review_settings(_cli_plan_review_settings_path())
    action = ns.exam_cmd

    if action == "approve":
        cfg = _try_load_config_for_exam()
        try:
            out = px.approve_models(sdir, ns.workers, quote=ns.quote, config=cfg)
        except ValueError as exc:
            return _err(str(exc))
        print(json.dumps(out, ensure_ascii=False))
        labels = [
            f"{m['family']}" + (f"（{m['status_zh']}）" if m.get("formal_review_excluded") else "")
            for m in out["approved"]
        ]
        print(f"已登记能用名单（{len(out['approved'])} 项）：" + "、".join(labels) + f"。文件：{out['path']}")
        return 0

    if action == "revoke":
        cfg = _try_load_config_for_exam()
        try:
            out = px.revoke_models(sdir, ns.workers, config=cfg)
        except ValueError as exc:
            return _err(str(exc))
        print(json.dumps(out, ensure_ascii=False))
        removed_labels = [str(m.get("key") or m.get("family")) for m in out["removed"]]
        if removed_labels:
            print("已移出能用名单：" + "、".join(removed_labels) + "。")
        else:
            print("能用名单里没有匹配的模型：" + "、".join(out["not_found"]) + "。")
        return 0

    if action == "import":
        sdir.mkdir(parents=True, exist_ok=True)
        try:
            out = px.import_results(BrokerDB(sdir / "state.db"), ns.source, settings=settings)
        except px.ExamDataError as exc:
            return _err(str(exc))
        print(json.dumps(out, ensure_ascii=False))
        print(f"导入完成：结果文件里 {out['results_in_file']} 行成绩，新增 {out['results_added']} 行。")
        return 0

    try:
        papers = px.load_papers(getattr(ns, "exam_dir", None))
    except px.ExamDataError as exc:
        return _err(str(exc))

    if action == "status":
        if not (sdir / "state.db").is_file() and not px.approved_models_path(sdir).is_file():
            return _err(f"这个状态目录里没有库：{sdir}")
        status = px.exam_status(BrokerDB(sdir / "state.db"), state_dir=sdir, settings=settings, papers=papers)
        print(json.dumps(status, ensure_ascii=False))
        print(px.format_status(status))
        return 0

    rules_repo = _plan_exam_rules_repo(ns, sdir)
    if rules_repo is None:
        return _err("规则仓位置定不出来：加 --rules-repo，或者先设好 plan-gate 的共享字典位置")
    try:
        book = px.load_exam_book(rules_repo, ns.rules_ref)
    except (FileNotFoundError, RuntimeError, OSError) as exc:
        return _err(f"规则仓读不出来：{exc}")
    sdir.mkdir(parents=True, exist_ok=True)

    if action == "program":
        out = px.run_program_exam(BrokerDB(sdir / "state.db"), papers, state_dir=sdir, book=book, settings=settings)
        out["rules_commit"] = book.commit
        out["result_file"] = str(px.result_file_path(sdir))
        print(json.dumps(out, ensure_ascii=False))
        failed = [p["paper"] for p in out["papers"] if not p["passed"]]
        words = "全过" if out["all_passed"] else ("没过：" + "、".join(failed) if failed else "没考全")
        print(f"程序题 {len(out['papers'])} 份，{words}。")
        if out["pending_recheck"]:
            print("待重新核对的题：" + "、".join(sorted(out["pending_recheck"])))
        return 0 if out["all_passed"] else 1

    # run: starts real model tasks, so it needs the scheduler service of this state dir.
    from agent_broker.runner import BrokerService

    svc = BrokerService(state_dir=sdir)
    config, _config_warnings = svc.load_config()
    only_papers = [p.strip() for p in ns.papers.split(",") if p.strip()] if ns.papers else None
    lanes = [s.strip() for s in ns.lanes.split(",") if s.strip()] if ns.lanes else list(px.MODEL_LANES)
    if ns.restart_period and only_papers:
        return _err("--restart-period 是把整个考期重考一次，不能和 --papers（小样）一起用")
    candidates = px.exam_candidates(config)
    if ns.worker:
        resolved = px.resolve_exam_worker(config, ns.worker)
        if resolved is None:
            return _err(f"审核池里没有这个 worker，或者它不参加考试：{ns.worker}")
        worker_id, family, model = resolved
        if ns.restart_period:
            # Re-examine the period (plan 4.11, after answers were re-checked): a new period, due at once.
            px.restart_periods_for_model(svc.db, family, model, lanes)
        out = px.run_exam_for_model(
            svc.db,
            family=family,
            model=model,
            papers=papers,
            ask=px.BrokerAsker(svc, config, worker_id),
            state_dir=sdir,
            book=book,
            settings=settings,
            lanes=lanes,
            trigger=px.TRIGGER_PERIODIC if ns.periodic else px.TRIGGER_ENABLE,
            only_papers=only_papers,
            with_quote_samples=bool(ns.with_quote_samples),
            quote_samples=px.load_quote_samples(getattr(ns, "exam_dir", None)),
            blackout_until=px.blackout_until_for(config, worker_id) if ns.periodic else None,
        )
        out["result_file"] = str(px.result_file_path(sdir))
        print(json.dumps(out, ensure_ascii=False))
        for lane_report in out["lanes"]:
            verdict = lane_report.get("verdict") or {}
            print(
                f"{lane_report['key']}：写了 {len(lane_report['written'])} 份成绩，"
                + ("考过" if verdict.get("passed") else "没考过")
                + (f"；停在：{lane_report['stopped']}" if lane_report.get("stopped") else "")
            )
        return 0

    # No worker named: one process per model, all at once. Each process writes its own results by key.
    import subprocess

    procs: list[tuple[str, Any]] = []
    for worker_id, _family, _model in candidates:
        cmd = [sys.executable, "-B", "-m", "agent_broker.cli", "plan-exam", "run", "--worker", worker_id,
               "--rules-ref", ns.rules_ref, "--rules-repo", str(rules_repo), "--state-dir", str(sdir),
               "--lanes", ",".join(lanes)]
        if ns.exam_dir:
            cmd += ["--exam-dir", str(ns.exam_dir)]
        if only_papers:
            cmd += ["--papers", ",".join(only_papers)]
        if ns.with_quote_samples:
            cmd.append("--with-quote-samples")
        if ns.periodic:
            cmd.append("--periodic")
        if ns.restart_period:
            cmd.append("--restart-period")
        procs.append((worker_id, subprocess.Popen(cmd, stdin=subprocess.DEVNULL)))
    codes = {worker_id: proc.wait() for worker_id, proc in procs}
    status = px.exam_status(svc.db, state_dir=sdir, settings=settings, papers=papers)
    print(json.dumps({"workers": codes, "result_file": str(px.result_file_path(sdir))}, ensure_ascii=False))
    print(px.format_status(status))
    return 0 if all(code == 0 for code in codes.values()) else 1


_PLAN_TEXT_CMDS = ("plan-count", "plan-check")


def _add_plan_text_parsers(sub: Any) -> None:
    p_count = sub.add_parser(
        "plan-count",
        help="Count plan Part 1 words before the principle snapshot (Han + letters + digits; limit 3000)",
    )
    p_count.add_argument("path", help="Plan markdown file")
    p_check = sub.add_parser(
        "plan-check",
        help="Check plan Part 1: word limit, snapshot/marker structure, file:line / code / commands / regex",
        description=(
            "Check plan Part 1 before submission: word limit (<= 3000 before principle snapshot), "
            "snapshot/marker structure, and four technical-detail categories (file:line, code "
            "[code blocks, multi-word SQL, and inline code containing real detail], commands, regex). "
            "Standalone file names, paths without line numbers, bare names, standalone CLI flags, "
            "plain comparison symbols, and word(x) are allowed."
        ),
    )
    p_check.add_argument("path", help="Plan markdown file")


def _cmd_plan_text(ns: argparse.Namespace) -> int:
    """plan-count / plan-check: line 1 is JSON, line 2 a one-line Chinese verdict. Exit 0 pass, 1 reject, 2 unreadable."""
    from agent_broker import plan_text

    path = Path(ns.path).expanduser()
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(json.dumps({"ok": False, "path": str(path), "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        print(f"读不了文件：{path}（{type(exc).__name__}）")
        return 2
    report = plan_text.evaluate_part1(text)
    if ns.cmd == "plan-check":
        payload = {"path": str(path), **report.to_dict()}
        ok, line = report.ok, report.conclusion_zh()
    else:
        scope_problems = [p for p in report.problems if p.startswith("snapshot_heading")]
        ok = not report.over_limit and not scope_problems
        payload = {
            "ok": ok,
            "path": str(path),
            "count": report.count,
            "limit": report.limit,
            "over_limit": report.over_limit,
            "problems": list(report.problems),
            "problem_messages": [plan_text.PROBLEM_MESSAGES_ZH[p] for p in report.problems],
        }
        if scope_problems:
            msgs = "；".join(plan_text.PROBLEM_MESSAGES_ZH[p] for p in scope_problems)
            line = f"退回：{msgs}（没有唯一的原则快照标题，按第 1 部分结束标记之前的全文数得 {report.count} 字）。"
        elif report.over_limit:
            line = f"退回：原则快照之前 {report.count} 字，超过上限 {report.limit}。"
        else:
            line = f"原则快照之前 {report.count} 字（上限 {report.limit}），没有超过一页。"
        payload["conclusion"] = line
    print(json.dumps(payload, ensure_ascii=False))
    print(line)
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    args_list = sys.argv[1:] if argv is None else argv

    # Read-only plan text tools (pure functions, no DB/scheduler) are allowed inside workers:
    # reviewers run as workers and must use the same counter as authors and the program.
    if args_list and args_list[0] in _PLAN_TEXT_CMDS:
        pt_parser = argparse.ArgumentParser(prog="agent-broker")
        _add_plan_text_parsers(pt_parser.add_subparsers(dest="cmd", required=True))
        return _cmd_plan_text(pt_parser.parse_args(args_list))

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

    p_create = sub.add_parser(
        "create-task",
        help="Create a queued subagent task via CLI (works from legacy MCP sessions too)",
    )
    p_create.add_argument("--role", required=True, help="Role: explore, review, implement, test, or planner")
    p_create.add_argument("--workdir", required=True, help="Target repository working directory")
    g_prompt = p_create.add_mutually_exclusive_group(required=True)
    g_prompt.add_argument("--prompt", default=None, help="Task prompt text")
    g_prompt.add_argument(
        "--prompt-file",
        dest="prompt_file",
        default=None,
        help="Read task prompt text from file (or '-' for stdin)",
    )
    p_create.add_argument(
        "--worker",
        default=None,
        help="Optional worker/driver override (required for planner: fable/neon; explicit user-requested fable also allowed on review/explore/test)",
    )
    p_create.add_argument(
        "--plan-stage",
        dest="plan_stage",
        default=None,
        help="Required for role=planner: 'part1_logic' or 'part2_tech'",
    )
    p_create.add_argument(
        "--plan-path",
        dest="plan_path",
        default=None,
        help="Optional plan file path to bind for plan reviews (pair with --plan-part)",
    )
    p_create.add_argument(
        "--plan-part",
        dest="plan_part",
        type=int,
        choices=(1, 2),
        default=None,
        help="Plan part being reviewed (1 or 2; required when --plan-path is provided)",
    )
    p_create.add_argument("--title", default=None, help="Concise human-readable task title")
    p_create.add_argument("--caller", default=None, help="Parent conversation topic for tmux bar")
    p_create.add_argument("--step", default=None, help="Plan step progress (e.g. 'T4 4/6')")
    p_create.add_argument("--source-task-id", dest="source_task_id", default=None)
    p_create.add_argument("--source-turn-id", dest="source_turn_id", type=int, default=None)

    p_run = sub.add_parser("run", help="Execute a queued task turn")
    p_run.add_argument("task_id", type=str)
    p_run.add_argument("turn_id", type=int)
    p_run.add_argument(
        "--worker",
        default=None,
        help="Explicitly pin routing to a worker_id (e.g. minimax_acc01) or driver (e.g. minimax)",
    )
    p_run.add_argument("--expect-review-verdict", action="store_true", help=argparse.SUPPRESS)
    p_run.add_argument(
        "--full",
        action="store_true",
        default=False,
        help="Print full get_result JSON including conclusion",
    )

    p_st = sub.add_parser("status", help="Show engine and quota status")
    p_st.add_argument("--refresh", action="store_true")

    sub.add_parser("gc", help="Reap crashed attempts and prune expired logs/artifacts")

    p_watch = sub.add_parser("watch", help="Watch active and recent tasks")
    p_watch.add_argument("--interval", type=float, default=2.0)

    p_tail = sub.add_parser("tail", help="Tail logs for a task")
    p_tail.add_argument("task_id", type=str)
    p_tail.add_argument("-f", "--follow", action="store_true")
    p_tail.add_argument("-p", "--pretty", action="store_true", help="Format NDJSON events into human-readable progress")

    p_cancel = sub.add_parser("cancel", help="Cancel a task")
    p_cancel.add_argument("task_id", type=str)

    p_apply = sub.add_parser("apply", help="Apply a completed task's patch to main working tree")
    p_apply.add_argument("task_id", type=str)
    p_apply.add_argument("--expected-patch-sha256", dest="patch_sha", default=None)
    p_apply.add_argument("--no-review-check", action="store_true")
    p_apply.add_argument(
        "--plan-path",
        dest="plan_paths",
        action="append",
        default=None,
        help="Plan file path whose converged Part 2 review authorizes code apply (repeatable)",
    )
    p_apply.add_argument(
        "--apply-category",
        dest="apply_category",
        choices=("mechanical_batch",),
        default=None,
        help="Exempt apply category ('mechanical_batch'; mutually exclusive with --plan-path)",
    )
    p_apply.add_argument(
        "--note",
        default="",
        help="Optional apply note (supports plan=<path> and category=mechanical_batch)",
    )

    p_rc = sub.add_parser("resolve-conflict", help="Manually unlock a conflict_manual task")
    p_rc.add_argument("task_id", type=str)
    p_rc.add_argument("--resolution", choices=["applied", "aborted"], required=True)
    p_rc.add_argument("--note", default="")

    p_disc = sub.add_parser("discard", help="Discard an unapplied task")
    p_disc.add_argument("task_id", type=str)

    p_cc = sub.add_parser("clear-cooldown", help="Clear worker cooldowns and sticky blocks")
    p_cc.add_argument("--scope", default=None, help="Optional quota_scope_id to clear (default: all)")

    p_tmux = sub.add_parser("tmux-status", help="Render quota status as a tmux status-line segment")
    g_width = p_tmux.add_mutually_exclusive_group()
    g_width.add_argument("--narrow", dest="narrow", action="store_true", help="Compact line for <=88 columns")
    g_width.add_argument("--wide", dest="narrow", action="store_false", help="Full line (default)")
    p_tmux.set_defaults(narrow=False)
    p_tmux.add_argument("--refresh", action="store_true", help="Probe live quotas (ignored with --from-json)")
    p_tmux.add_argument("--from-json", dest="from_json", default=None, help="Read a pre-fetched `status` JSON file")
    p_tmux.add_argument(
        "--write-cache-dir",
        dest="write_cache_dir",
        default=None,
        help="Atomically write rendered_wide.txt and rendered_narrow.txt into DIR",
    )
    p_tmux.add_argument(
        "--claude-cache",
        dest="claude_cache",
        default=None,
        help="Claude passive rate_limits.json (default: ~/.cache/claude_usage/rate_limits.json)",
    )
    p_tmux.add_argument("--quiet", action="store_true", help="Do not print the rendered line")
    p_tmux.add_argument(
        "--state-dir",
        dest="state_dir",
        default=None,
        help="Broker state dir holding state.db/logs for the active subagent pill "
        "(default: $AGENT_BROKER_STATE_DIR or ~/.local/state/agent-broker)",
    )
    p_tmux.add_argument(
        "--no-active",
        dest="no_active",
        action="store_true",
        help="Do not collect or render active subagents",
    )
    p_tmux.add_argument(
        "--inline-active",
        dest="inline_active",
        action="store_true",
        help="Append compact active subagent pill inline to the AI quota row (legacy)",
    )
    p_tmux.add_argument(
        "--show-subagents",
        dest="show_subagents",
        action="store_true",
        help="Print active subagent rows one per line instead of the AI quota row",
    )

    p_rep = sub.add_parser(
        "usage-report",
        help="Summarize recorded quota_history 7d%% burn and attempt tokens per service (month/week)",
    )
    p_rep.add_argument("--by", dest="group_by", choices=("month", "week"), default="month")
    p_rep.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON instead of table")
    p_rep.add_argument("--state-dir", dest="state_dir", default=None, help="Override broker state dir")

    p_ub = sub.add_parser(
        "usage-backfill",
        help="Normalize historical token_status and backfill tokens from on-disk logs (one-shot, idempotent)",
    )
    p_ub.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON instead of a summary line")
    p_ub.add_argument("--state-dir", dest="state_dir", default=None, help="Override broker state dir")

    p_mc = sub.add_parser("mainchat-scan", help="Incrementally scan local main-chat usage (mcode/claude/codex/agy)")
    p_mc.add_argument(
        "--sources",
        default=None,
        help="Comma-separated sources to scan (default: mcode,claude,codex,agy)",
    )
    p_mc.add_argument("--max-files", dest="max_files", type=int, default=None, help="Max files per source")
    p_mc.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON instead of a table")
    p_mc.add_argument("--state-dir", dest="state_dir", default=None, help="Override broker state dir")

    p_bm = sub.add_parser("benchmark", help="Weekly fixed calibration questions (list / run)")
    bm_sub = p_bm.add_subparsers(dest="bm_cmd", required=True)
    p_bm_list = bm_sub.add_parser("list", help="List the fixed benchmark questions")
    p_bm_list.add_argument("--json", dest="as_json", action="store_true")
    p_bm_run = bm_sub.add_parser("run", help="Run each question once on each enabled read-only worker (serial)")
    p_bm_run.add_argument("--only", default=None, help="Only this worker_id")
    p_bm_run.add_argument("--question", default=None, help="Only this question_id")
    p_bm_run.add_argument("--json", dest="as_json", action="store_true")

    p_dash = sub.add_parser("dashboard", help="Read-only usage analytics: terminal summary, JSON or offline HTML")
    p_dash.add_argument("--window", default="30d", help="Lookback window: 7d, 30d, all (also 12h / 2w)")
    p_dash.add_argument("--from", dest="date_from", default=None, help="Start date YYYY-MM-DD (local time, inclusive)")
    p_dash.add_argument("--to", dest="date_to", default=None, help="End date YYYY-MM-DD (local time, inclusive)")
    p_dash.add_argument("--json", dest="as_json", action="store_true", help="Emit the full report as JSON")
    p_dash.add_argument("--explain", action="store_true",
                         help="Terminal mode: also print each question's 评估方式 / 计算公式 / 怎么看 / 注意事项")
    p_dash.add_argument(
        "--snapshot",
        action="store_true",
        help="Also write dashboard-YYYY-MM-DD.html + .json (default dir: <state_dir>/reports)",
    )
    p_dash.add_argument("--out", default=None, help="Snapshot output directory")
    p_dash.add_argument("--state-dir", dest="state_dir", default=None, help="Override broker state dir")

    p_pg = sub.add_parser(
        "plan-gate",
        help=(
            "Inspect, enable, or disable the DB-backed apply plan-review gate; "
            "set-scheme picks the review scheme (legacy or triple)"
        ),
    )
    p_pg.add_argument("action", choices=("status", "enable", "disable", "set-scheme"))
    p_pg.add_argument(
        "--scheme",
        dest="scheme",
        choices=("legacy", "triple"),
        default=None,
        help=(
            "How Part 1 of every plan is reviewed: legacy (two lanes) or triple "
            "(multi-lane forward/adversary review); Part 2 and code reviews always run two lanes"
        ),
    )
    p_pg.add_argument(
        "--shared-dict",
        dest="shared_dict",
        default=None,
        help="Path to shared rule_dictionary.md used when target repo has none (only for enable)",
    )
    p_pg.add_argument("--state-dir", dest="state_dir", default=None, help="Override broker state dir")

    p_prv = sub.add_parser(
        "plan-review",
        help=(
            "Multi-lane forward/adversary plan review (Part 1): status shows the state of each lane (read-only); "
            "notice prints one notice in full (read-only); "
            "object, waive, continue and decide write the DB "
            "(object starts a re-check; waive and decide start a model check of the user's own words)"
        ),
    )
    p_prv.add_argument("action", choices=("status", "notice", "object", "decide", "waive", "continue"))
    p_prv.add_argument("--id", dest="notice_id", type=int, default=None, help="Notice ID (notice)")
    p_prv.add_argument(
        "--plan", dest="plan", default=None, help="Plan path; without it, list the Part 1 multi-lane reviews still running"
    )
    p_prv.add_argument("--finding", dest="finding", action="append", default=None, help="Finding ID (object / decide / waive)")
    p_prv.add_argument(
        "--reason-file", dest="reason_file", action="append", default=None,
        help="object: the author's reason; line 1 is one plain sentence",
    )
    p_prv.add_argument("--rerun", dest="rerun", action="store_true", help="object: run the pending rechecks again")
    p_prv.add_argument("--quote", dest="quote", default=None, help="The user's own words, exactly as typed")
    p_prv.add_argument("--part", dest="part", type=int, choices=(1,), default=None, help="Plan part (continue): only Part 1 has a round cap")
    p_prv.add_argument(
        "--author-family",
        dest="author_family",
        default=None,
        help="Model family of the plan's author; the quote checker is never picked from it",
    )
    p_prv.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print JSON instead of text lines (status and the outcome of waive, continue, decide)",
    )
    p_prv.add_argument("--state-dir", dest="state_dir", default=None, help="Override broker state dir")

    _add_plan_text_parsers(sub)  # listed in --help; dispatched before the worker guard above
    _add_plan_exam_parser(sub)

    ns = parser.parse_args(args_list)

    if ns.cmd == "plan-exam":
        return _cmd_plan_exam(ns)

    # Read-only analytics: no BrokerService, no BrokerDB (no locks, no publish, no migration).
    if ns.cmd == "dashboard":
        return _cmd_dashboard(ns)
    if ns.cmd == "plan-gate":
        return _cmd_plan_gate(ns)
    if ns.cmd == "plan-review":
        return _cmd_plan_review(ns)
    if ns.cmd == "benchmark" and ns.bm_cmd == "list":
        return _cmd_benchmark_list(ns)
    # Write commands that only need the DB (BrokerDB.immediate()), not the scheduler service.
    if ns.cmd == "usage-backfill":
        return _cmd_usage_backfill(ns)
    if ns.cmd == "mainchat-scan":
        return _cmd_mainchat_scan(ns)

    if ns.cmd == "usage-report":
        from agent_broker.usage_report import build_usage_report, format_usage_report

        sdir = Path(ns.state_dir).expanduser() if ns.state_dir else default_state_dir()
        rep = build_usage_report(sdir / "state.db", group_by=ns.group_by)
        if ns.as_json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
        else:
            print(format_usage_report(rep))
        return 0

    if ns.cmd == "tmux-status" and ns.from_json:
        return _cmd_tmux_status(ns, None)

    svc = BrokerService()

    try:
        if ns.cmd == "tmux-status":
            return _cmd_tmux_status(ns, svc)
        if ns.cmd == "init-config":
            p = svc.ensure_default_config()
            print(json.dumps({"config_path": str(p)}, ensure_ascii=False))
            return 0
        if ns.cmd == "create-task":
            if ns.prompt_file is not None:
                if ns.prompt_file == "-":
                    prompt_text = sys.stdin.read()
                else:
                    try:
                        prompt_text = Path(ns.prompt_file).expanduser().read_text(encoding="utf-8")
                    except OSError as exc:
                        print(
                            json.dumps(
                                {"error_code": ErrorCode.CONFIG_ERROR.value, "detail": f"Cannot read prompt file: {exc}"},
                                ensure_ascii=False,
                            )
                        )
                        return 1
            else:
                prompt_text = ns.prompt or ""
            res = svc.create_task(
                role=ns.role,
                prompt=prompt_text,
                workdir=ns.workdir,
                source_task_id=ns.source_task_id,
                source_turn_id=ns.source_turn_id,
                title=ns.title,
                caller=ns.caller,
                step=ns.step,
                worker=ns.worker,
                plan_stage=ns.plan_stage,
                plan_path=ns.plan_path,
                plan_part=ns.plan_part,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if ns.cmd == "run":
            tid = _validate_task_id(ns.task_id)
            if ns.turn_id < 1:
                raise SystemExit("turn_id must be >= 1")
            run_kwargs: dict[str, object] = {"worker": ns.worker}
            if getattr(ns, "expect_review_verdict", False):
                run_kwargs["expect_review_verdict"] = True
            res = svc.run_turn(tid, ns.turn_id, **run_kwargs)
            payload = res if ns.full else _compact_run_receipt(res)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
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
                plan_paths=ns.plan_paths,
                apply_category=ns.apply_category,
                note=ns.note,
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
        if ns.cmd == "benchmark" and ns.bm_cmd == "run":
            return _cmd_benchmark_run(ns, svc)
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
                        title = "(untitled)"
                        worker_disp = str(t.get("worker_id") or "-")
                        model_disp = str(t.get("model_id") or "-")
                        try:
                            task_row, turn_row = svc.db.get_task_and_turn(t["task_id"])
                            title = derive_task_title(turn_row.get("prompt"))
                            worker_disp, model_disp = _resolve_task_worker_model(svc, task_row, turn_row)
                        except BrokerDBError:
                            pass
                        log_path = _latest_log(svc.state_dir, t["task_id"], prefer_stdout=True)
                        latest_activity = extract_latest_progress(log_path) if log_path is not None else None
                        print(
                            f"  {t['task_id']}  t{t['latest_turn_id']}  {t['role']:<11} "
                            f"{str(t['latest_turn_status']):<10} apply={t['apply_status']:<10} "
                            f"worker={worker_disp:<14} model={model_disp:<22} {title}"
                        )
                        if latest_activity:
                            print(f"      -> {latest_activity}")
                    time.sleep(ns.interval)
            except KeyboardInterrupt:
                return 0
        if ns.cmd == "tail":
            tid = _validate_task_id(ns.task_id)
            log_path = _latest_log(svc.state_dir, tid, prefer_stdout=ns.pretty)
            if log_path is None:
                print(f"No logs found for {tid}", file=sys.stderr)
                return 1
            if ns.pretty:
                role = "-"
                worker_id = "-"
                model_id = "-"
                title = "(untitled)"
                try:
                    task_row, turn_row = svc.db.get_task_and_turn(tid)
                    role = str(task_row.get("role") or "-")
                    worker_id, model_id = _resolve_task_worker_model(svc, task_row, turn_row)
                    title = derive_task_title(turn_row.get("prompt"))
                except BrokerDBError:
                    pass
                print(
                    f"=== {tid} | role={role} | worker={worker_id} ({model_id}) | {title} ===",
                    flush=True,
                )
                tailer = IncrementalLogTailer(log_path)
                for ev in tailer.drain(flush_partial=not ns.follow):
                    print(ev, flush=True)
                if ns.follow:
                    try:
                        while True:
                            events = tailer.poll()
                            if events:
                                for ev in events:
                                    print(ev, flush=True)
                            elif not tailer._has_more:
                                time.sleep(0.3)
                    except KeyboardInterrupt:
                        pass
                return 0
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
