"""Orchestrator service: on-demand probe refresh, gated worker execution, engine_status, and gc."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from typing import Any, Sequence

from agent_broker import plan_lanes
from agent_broker import plan_submission
from agent_broker.adapters import AdapterRegistry, build_default_registry
from agent_broker.adapters.anthropic_compat import LOCAL_WINDOW_ONLY_SOURCE
from agent_broker.adapters.base import safe_int
from agent_broker.analytics import BENCHMARK_ORIGIN
from agent_broker.config import (
    DEFAULT_CONFIG_YAML,
    PlanReviewSettings,
    apply_account_schedule,
    apply_planner_policy,
    apply_tier_schedule,
    check_config_file_permissions,
    load_plan_review_settings,
    load_review_policy,
    plan_review_settings_path,
)
from agent_broker.db import BrokerDB, BrokerDBError
from agent_broker.git_ops import (
    apply_task,
    capture_immutable_artifact,
    create_worktree,
    discard_task,
    inspect_repo_baseline,
    is_working_tree_clean,
    remove_worktree,
    resolve_conflict,
)
from agent_broker.models import (
    AttemptStatus,
    BrokerConfig,
    ErrorCode,
    ExecutionDefaults,
    Freshness,
    PLANNER_STAGES,
    ProcessState,
    ReviewVerdict,
    RoleMode,
)
from agent_broker.plan_review import (
    PLAN_REVIEW_ROLES,
    SINGLE_LANE_CONFIG_SINGLE,
    SINGLE_LANE_EXPLICIT_WORKER,
    SINGLE_LANE_POOL_DEGRADED,
    SINGLE_LANE_STICKY_RESUME,
    PlanReviewBinding,
    PlanReviewSettlement,
    REVIEW_SCHEME_TRIPLE,
    StepDetailError,
    build_plan_review_binding,
    build_plan_review_prompt_section,
    compute_plan_body_fingerprint,
    evaluate_plan_review_round,
    fingerprints_to_store,
    parse_plan_review_result_line,
    parse_review_prompt_declaration,
    resolve_step_detail,
    scheme_for_plan,
    validate_plan_part,
)
from agent_broker.proc import (
    compute_cred_fingerprint,
    drain_owned_pgid,
    get_process_start_time,
    inspect_pgid,
    reap_stale_attempts,
    reaped_usage_kwargs,
    terminate_pgid,
    terminate_runner,
)
from agent_broker.progress import IncrementalLogTailer, _sanitize_terminal_text, derive_task_title
from agent_broker.log_usage import (
    TOKEN_SOURCE_LOG_MISSING,
    TOKEN_SOURCE_PARSE,
    TOKEN_STATUS_RECORDED,
    LogUsage,
    agy_prior_baseline,
    attempt_log_path,
    scan_log_usage,
    usage_to_columns,
)
from agent_broker.usage_report import extract_attempt_tokens
from agent_broker.router import (
    FABLE_EXPLICIT_ROLES,
    _companion_fable_used_pct,
    _evaluate_worker_base,
    _snapshot_freshness,
    account_in_blackout,
    aggregate_planner_shared_scopes,
    compute_review_effective_reserved,
    effective_window_threshold,
    is_fable_explicit_allowed,
    is_fable_worker,
    make_quota_scope_id,
    resolve_dynamic_reserve_5h_pct,
    resolve_dynamic_reserve_policy,
    resolve_fable_workers,
    resolve_planner_workers,
    resolve_requested_workers,
    resolve_worker_thresholds,
    route_turn_fanout,
)
from agent_broker.rule_book import rules_repo_from_dictionary_path
from agent_broker.rules import build_rules_preamble, discover_repo_rules
from agent_broker.subscriptions import load_subscriptions_best_effort


_MANAGED_TASK_DIR_RE = re.compile(r"^t-[0-9a-f]{8,}$")
_DEFAULT_CONTEXT_FRESH_THRESHOLD = 180_000


def _should_allow_fable_output(task: dict[str, Any], wcfg: Any) -> bool:
    """True ONLY for ``planner`` or an explicitly user-requested Fable worker on allowed roles."""
    role = str(task.get("role") or "")
    if role == "planner":
        return True
    req_worker = str(task.get("requested_worker") or "").strip()
    return bool(req_worker) and is_fable_explicit_allowed(role, wcfg, explicit_override=True)


def _positive_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        n = int(val)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _estimate_latest_context_tokens(
    session_context: dict[str, Any],
    *,
    driver_id: str | None = None,
    prev_session_context: dict[str, Any] | None = None,
) -> int | None:
    """Bounded estimate of the final request's context size from per-turn usage totals.

    Returns ``None`` whenever the inputs cannot support a trustworthy estimate (never misreport).
    """
    prev = prev_session_context if isinstance(prev_session_context, dict) else None

    def _nn(src: dict[str, Any] | None, key: str) -> int:
        v = safe_int(src.get(key)) if src is not None else None
        return v if v is not None and v > 0 else 0

    if driver_id == "codex":
        # Codex: input_tokens INCLUDES cached_input_tokens; resumed turns report session-cumulative totals.
        cur_in = safe_int(session_context.get("turn_input_tokens"))
        if cur_in is None or cur_in <= 0:
            return None
        cur_cached = _nn(session_context, "turn_cached_input_tokens")
        cur_out = _nn(session_context, "turn_output_tokens")
        cur_reasoning = _nn(session_context, "turn_reasoning_output_tokens")
        turn_id = safe_int(session_context.get("turn_id"))
        if turn_id is not None and turn_id > 1:
            prev_in = safe_int(prev.get("turn_input_tokens")) if prev is not None else None
            if prev_in is None or prev_in < 0 or cur_in < prev_in:
                return None
            tot_in = cur_in - prev_in
            cached_delta = max(0, cur_cached - _nn(prev, "turn_cached_input_tokens"))
            uncached_in = max(0, tot_in - cached_delta)
            out_delta = max(0, cur_out - _nn(prev, "turn_output_tokens"))
            reasoning_delta = max(0, cur_reasoning - _nn(prev, "turn_reasoning_output_tokens"))
            visible_out = max(0, out_delta - reasoning_delta)
        else:
            tot_in = cur_in
            uncached_in = max(0, cur_in - cur_cached)
            visible_out = max(0, cur_out - cur_reasoning)
    else:
        # Anthropic-compatible (Claude/GLM/MiniMax): per-turn totals, input EXCLUDES cache read/write.
        v_in = _nn(session_context, "turn_input_tokens")
        v_cr = _nn(session_context, "turn_cache_read_tokens")
        v_cw = _nn(session_context, "turn_cache_write_tokens")
        v_out = _nn(session_context, "turn_output_tokens")
        v_reasoning = _nn(session_context, "turn_reasoning_output_tokens")
        tot_in = v_in + v_cr + v_cw
        uncached_in = v_in + v_cw
        visible_out = max(0, v_out - v_reasoning)

    if tot_in <= 0:
        return None
    delta = uncached_in + visible_out
    steps = _positive_int(session_context.get("turn_steps"))
    prev_ctx = (_positive_int(prev.get("latest_context_tokens")) if prev is not None else None) or 0
    if steps is not None:
        avg_ctx = tot_in / steps
        if prev_ctx > 0:
            est = max(int(avg_ctx), min(prev_ctx + delta, max(prev_ctx, int(2.0 * avg_ctx) - prev_ctx)))
        else:
            est = min(delta, int(2.0 * avg_ctx)) if delta > 0 else int(avg_ctx)
    else:
        est = (prev_ctx + delta) if delta > 0 else prev_ctx
    cw = _positive_int(session_context.get("context_window"))
    if cw is not None and est > cw:
        est = cw
    return est if est > 0 else None


def _attach_context_advice(
    session_context: dict[str, Any],
    *,
    driver_id: str | None = None,
    prev_session_context: dict[str, Any] | None = None,
) -> None:
    """Populate objective next-step reuse vs fresh-task advice on session_context.

    Exact adapter-reported ``latest_context_tokens`` is never overwritten; otherwise a bounded
    estimate is attached and flagged with ``latest_context_tokens_estimated=True``.
    """
    latest = _positive_int(session_context.get("latest_context_tokens"))
    if latest is None:
        est = _estimate_latest_context_tokens(
            session_context, driver_id=driver_id, prev_session_context=prev_session_context
        )
        if est is None or est <= 0:
            return
        session_context["latest_context_tokens"] = est
        session_context["latest_context_tokens_estimated"] = True
        latest = est
    cw = _positive_int(session_context.get("context_window"))
    threshold = (
        min(_DEFAULT_CONTEXT_FRESH_THRESHOLD, max(1, int(cw * 0.5)))
        if cw is not None
        else _DEFAULT_CONTEXT_FRESH_THRESHOLD
    )
    latest_k = round(latest / 1000)
    thresh_k = round(threshold / 1000)
    latest_label = (
        f"latest_context_tokens≈{latest_k}k (estimated)"
        if session_context.get("latest_context_tokens_estimated") is True
        else f"latest_context_tokens={latest_k}k"
    )
    if latest >= threshold:
        session_context["next_step_recommendation"] = "start_new_task"
        session_context["recommendation_reason"] = (
            f"{latest_label} >= {thresh_k}k threshold; "
            "finish/apply this step and start a fresh create_task for the next step "
            "(for same-repo write tasks requiring a clean tree, commit on a feature branch or approved commit first; otherwise continue via reply_task with a tight slice)."
        )
    else:
        session_context["next_step_recommendation"] = "continue_same_task"
        session_context["recommendation_reason"] = (
            f"{latest_label} < {thresh_k}k threshold; "
            "context is still light enough to continue via reply_task if appropriate."
        )


def _read_log_bounded(path: Path, max_bytes: int, head_bytes: int = 65536) -> str:
    """Read a JSONL log up to ``max_bytes`` without chopping off the tail result event.

    When the file exceeds ``max_bytes``, preserves the leading ``head_bytes`` (for ``init`` /
    ``thread.started`` session/model metadata) plus the trailing ``max_bytes - head_bytes``
    (for the final ``result`` / ``turn.completed`` / ``usage`` events), aligned on line
    boundaries so JSONL lines remain parseable.
    """
    if max_bytes <= 0:
        return ""
    size = path.stat().st_size
    if size <= max_bytes:
        return path.read_bytes().decode("utf-8", errors="replace")
    with path.open("rb") as f:
        if max_bytes <= head_bytes:
            f.seek(max(0, size - max_bytes))
            tail = f.read(max_bytes)
            nl = tail.find(b"\n")
            if nl != -1 and nl + 1 < len(tail):
                tail = tail[nl + 1 :]
            return tail.decode("utf-8", errors="replace")
        head = f.read(head_bytes)
        last_nl = head.rfind(b"\n")
        if last_nl != -1:
            head = head[: last_nl + 1]
        tail_len = max_bytes - len(head)
        f.seek(max(len(head), size - tail_len))
        tail = f.read(tail_len)
        first_nl = tail.find(b"\n")
        if first_nl != -1 and first_nl + 1 < len(tail):
            tail = tail[first_nl + 1 :]
    return (head + b"\n" + tail).decode("utf-8", errors="replace")


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for dp, _, fns in os.walk(path):
        for fn in fns:
            fp = os.path.join(dp, fn)
            try:
                if not os.path.islink(fp):
                    total += os.path.getsize(fp)
            except OSError:
                pass
    return total


def _effective_mtime(path: Path, task_updated_at: float | None) -> float:
    try:
        st_mtime = path.stat().st_mtime
    except OSError:
        st_mtime = 0.0
    if task_updated_at is not None:
        return max(st_mtime, task_updated_at)
    return st_mtime


def _free_disk_bytes(path: Path) -> int | None:
    """Return available bytes on the filesystem containing ``path`` (or None on error)."""
    try:
        target = path if path.exists() else path.parent
        return int(shutil.disk_usage(target).free)
    except OSError:
        return None


def _safe_remove_worktree_dir(repo_root: str | None, wt_dir: Path) -> None:
    if repo_root:
        rp = Path(repo_root)
        if rp.is_dir() and (rp / ".git").exists():
            try:
                remove_worktree(rp, wt_dir)
                return
            except Exception:
                pass
    shutil.rmtree(wt_dir, ignore_errors=True)


def default_config_path() -> Path:
    env = os.environ.get("AGENT_BROKER_CONFIG")
    if env:
        return Path(os.path.expanduser(env)).resolve()
    return (Path.home() / ".config" / "agent-broker" / "config.yaml").resolve()


def default_state_dir() -> Path:
    env = os.environ.get("AGENT_BROKER_STATE_DIR")
    if env:
        return Path(os.path.expanduser(env)).resolve()
    return (Path.home() / ".local" / "state" / "agent-broker").resolve()


_CLAUDE_VER_RE = re.compile(r"^\d+\.\d+\.\d+")
_WIN_PREFIX_RE = re.compile(r"^W\d")
_AGY_PARENS_RE = re.compile(r"\s*\([^)]*\)")
_AGY_SKIP_TOKENS = frozenset({"gemini", "claude", "gpt", "openai", "anthropic", "high", "low", "medium", "med", "thinking", "fast"})
_VERSION_TOKEN_RE = re.compile(r"^\d+(?:\.\d+)*$")
_CLAUDE_BRACKET_RE = re.compile(r"\[[^\]]*\]")
_SPINNER_GLYPHS = "✳✶✻✽✢· "


def _shorten_agy_model(raw_model: str) -> str:
    cleaned = _AGY_PARENS_RE.sub("", _sanitize_terminal_text(raw_model)).strip()
    if not cleaned:
        return "agy"
    tokens = [t for t in re.split(r"[\s\-_]+", cleaned) if t]
    meaningful = [
        t for t in tokens
        if t.lower() not in _AGY_SKIP_TOKENS and not _VERSION_TOKEN_RE.match(t)
    ]
    if meaningful:
        pick = meaningful[-1]
        return pick[:1].upper() + pick[1:] if pick.islower() else pick
    return cleaned


def _read_agy_planner_name() -> str:
    try:
        settings_path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
        if settings_path.is_file():
            data = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("model"):
                return _shorten_agy_model(str(data["model"]))
    except Exception:
        pass
    return "agy"


def _read_claude_planner_name() -> str:
    try:
        settings_path = Path.home() / ".claude" / "settings.json"
        if settings_path.is_file():
            data = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("model"):
                raw_m = _CLAUDE_BRACKET_RE.sub("", _sanitize_terminal_text(str(data["model"]))).strip()
                if raw_m:
                    if "-" in raw_m and raw_m.lower().startswith("claude-"):
                        parts = [
                            p for p in raw_m.split("-")
                            if p and p.lower() != "claude" and not _VERSION_TOKEN_RE.match(p)
                        ]
                        if parts:
                            return parts[0].capitalize()
                    return raw_m[:1].upper() + raw_m[1:]
    except Exception:
        pass
    return "Claude"


def _planner_from_command(cmd: str) -> str:
    base = Path(cmd.strip()).name.lower() if cmd and cmd.strip() else ""
    if not base:
        return ""
    if base == "agy" or base.startswith("agy-") or base == "antigravity":
        return _read_agy_planner_name()
    if base == "claude" or base.startswith("claude-") or _CLAUDE_VER_RE.match(base):
        return _read_claude_planner_name()
    if base == "codex" or base.startswith("codex-"):
        return "Codex"
    return ""


def _caller_pid() -> int:
    """PID whose command names the caller CLI in the caller label.

    ``AGENT_BROKER_PARENT_PID`` wins when it is a valid positive integer: the MCP shell injects the
    host CLI's PID (``agy`` / ``claude`` / ``codex``) for every stateless backend subprocess, whose
    own ``os.getppid()`` is only the resident python shell. Otherwise fall back to ``os.getppid()``.
    """
    raw = os.environ.get("AGENT_BROKER_PARENT_PID", "").strip()
    if raw.isascii() and raw.isdigit() and len(raw) <= 18 and int(raw) > 0:
        return int(raw)
    return os.getppid()


def _detect_caller(workdir: Path, explicit_caller: str | None) -> str:
    """Detect a concise caller label (e.g. ``W5:mcp(Neon)``) from tmux/ppid/workdir."""
    project = _sanitize_terminal_text(workdir.name)
    win_prefix = ""
    pane_title = ""
    pane_cmd = ""

    tmux_pane = os.environ.get("TMUX_PANE", "").strip()
    if tmux_pane:
        try:
            proc = subprocess.run(
                [
                    "tmux",
                    "display-message",
                    "-p",
                    "-t",
                    tmux_pane,
                    "#I\t#{pane_title}\t#{pane_current_command}",
                ],
                capture_output=True,
                text=True,
                timeout=0.3,
            )
            if proc.returncode == 0 and proc.stdout:
                parts = proc.stdout.rstrip("\r\n").split("\t")
                if len(parts) >= 1 and parts[0].strip().isdigit():
                    win_prefix = f"W{parts[0].strip()}:"
                if len(parts) >= 2:
                    raw_title = parts[1].strip().lstrip(_SPINNER_GLYPHS)
                    cleaned_title = _sanitize_terminal_text(raw_title)
                    if cleaned_title:
                        try:
                            host_full = socket.gethostname().strip()
                        except Exception:
                            host_full = ""
                        host_short = host_full.split(".", 1)[0] if host_full else ""
                        ignored_hosts = {h.lower() for h in (host_full, host_short) if h}
                        if cleaned_title.lower() not in ignored_hosts:
                            pane_title = cleaned_title
                if len(parts) >= 3:
                    pane_cmd = parts[2].strip()
        except Exception:
            pass

    cleaned_explicit = _sanitize_terminal_text(explicit_caller) if isinstance(explicit_caller, str) else ""
    if cleaned_explicit:
        if win_prefix and not _WIN_PREFIX_RE.match(cleaned_explicit):
            return f"{win_prefix}{cleaned_explicit}"
        return cleaned_explicit

    ppid_cmd = ""
    try:
        ps_proc = subprocess.run(
            ["ps", "-o", "comm=", "-p", str(_caller_pid())],
            capture_output=True,
            text=True,
            timeout=0.2,
        )
        if ps_proc.returncode == 0 and ps_proc.stdout:
            ppid_cmd = ps_proc.stdout.strip()
    except Exception:
        pass

    planner = ""
    for candidate_cmd in (ppid_cmd, pane_cmd):
        planner = _planner_from_command(candidate_cmd)
        if planner:
            break

    if pane_title:
        base = f"{win_prefix}{project}/{pane_title}" if project else f"{win_prefix}{pane_title}"
    else:
        base = f"{win_prefix}{project}"
    if planner:
        return f"{base}({planner})" if base else planner
    return base


def _emit_progress(task_id: str, title: str, message: str) -> None:
    try:
        ts = time.strftime("%H:%M:%S")
        sys.stderr.write(f"[{ts}] [{task_id}] {title} | {message}\n")
        sys.stderr.flush()
    except Exception:
        pass


class BrokerService:
    def __init__(
        self,
        *,
        config_path: Path | None = None,
        state_dir: Path | None = None,
        registry: AdapterRegistry | None = None,
    ) -> None:
        self.config_path = config_path or default_config_path()
        self.state_dir = state_dir or default_state_dir()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_dir, 0o700)
        except OSError:
            pass
        self.registry = registry or build_default_registry()
        self.db = BrokerDB(self.state_dir / "state.db")

    def ensure_default_config(self) -> Path:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.config_path.exists():
            self.config_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
            os.chmod(self.config_path, 0o600)
        return self.config_path

    def load_config(self) -> tuple[BrokerConfig, list[str]]:
        warnings: list[str] = []
        if not self.config_path.exists():
            self.ensure_default_config()
        perm_warn = check_config_file_permissions(self.config_path)
        if perm_warn:
            warnings.append(perm_warn)
        cfg, rej_warn = self.db.publish_config_from_file(
            self.config_path,
            self.state_dir / "config.lock",
            driver_buckets=self.registry.driver_buckets(),
        )
        if rej_warn:
            warnings.append(rej_warn)
        try:
            cfg = apply_tier_schedule(cfg, self.config_path)
        except Exception as exc:
            warnings.append(f"Rejected tier_schedule.yaml ({exc}); ignoring schedule overrides")
        cfg, acct_sched_warnings = apply_account_schedule(cfg, self.config_path, state_dir=self.state_dir)
        warnings.extend(acct_sched_warnings)
        try:
            cfg = apply_planner_policy(cfg, self.config_path)
        except Exception as exc:
            warnings.append(f"Rejected planner_policy.yaml ({exc}); planner role disabled")
        return cfg, warnings

    # --- 新审核要用到的两样东西（T9 的送审入口检查用） ---

    def plan_review_settings(self) -> PlanReviewSettings:
        """plan_review.yaml 里的设置（新审核专用；文件不在就用默认值）。"""
        settings, _warnings = load_plan_review_settings(plan_review_settings_path(self.config_path))
        return settings

    def plan_rules_repo(self) -> Path | None:
        """规则仓的位置（从 plan_gate.shared_rule_dictionary_path 推出来）。"""
        _enabled, shared_dict = self.db.get_plan_gate_settings()
        if not shared_dict:
            return None
        return rules_repo_from_dictionary_path(Path(shared_dict))

    # --- On-demand parallel quota refresh (outside SQLite claim tx) ---

    def _accounts_to_refresh(
        self,
        config: BrokerConfig,
        *,
        role_name: str | None = None,
        requested_worker: str | None = None,
        force: bool = False,
        now: float | None = None,
    ) -> list[str]:
        ts = time.time() if now is None else now
        include_fable_bucket = role_name == "planner"
        if requested_worker and requested_worker.strip():
            wids = resolve_requested_workers(config, requested_worker, role_name=role_name)
            if any(wid in config.workers and config.workers[wid].quota_bucket == "fable" for wid in wids):
                include_fable_bucket = True
            candidate_accts = {config.workers[wid].account for wid in wids if wid in config.workers}
            candidate_drivers = {config.accounts[aid].driver for aid in candidate_accts if aid in config.accounts}
            for aid, acfg in config.accounts.items():
                if acfg.enabled and acfg.is_planner_shared and acfg.driver in candidate_drivers:
                    candidate_accts.add(aid)
        elif role_name and role_name in config.roles:
            pool = config.pools[config.roles[role_name].pool]
            wids = [wid for t in pool.tiers for wid in t.workers]
            candidate_accts = {config.workers[wid].account for wid in wids if wid in config.workers}
            # Also include any enabled planner-shared account of the same drivers whose subject is unresolved!
            candidate_drivers = {config.accounts[aid].driver for aid in candidate_accts if aid in config.accounts}
            for aid, acfg in config.accounts.items():
                if acfg.enabled and acfg.is_planner_shared and acfg.driver in candidate_drivers:
                    candidate_accts.add(aid)
        else:
            candidate_accts = set(config.accounts.keys())

        with self.db.readonly() as conn:
            state = self.db.build_routing_state(conn, config, ts)

        due: list[str] = []
        for aid in sorted(candidate_accts):
            acfg = config.accounts.get(aid)
            if acfg is None or not acfg.enabled:
                continue
            dcfg = config.drivers.get(acfg.driver)
            if dcfg is None or not dcfg.enabled or not dcfg.probe.enabled:
                continue
            info = state.account_info.get(aid)
            if force or info is None or not info.subject_hash:
                due.append(aid)
                continue
            # Check if any bucket under this account is past TTL.
            # Skip planner-only `fable` bucket during non-planner checks so a missing
            # Fable snapshot never forces repeated probes on every regular Claude turn.
            buckets = {
                w.quota_bucket
                for w in config.workers.values()
                if w.account == aid and (include_fable_bucket or w.quota_bucket != "fable")
            } or {"default"}
            expired = False
            for b in buckets:
                scope_id = make_quota_scope_id(acfg.driver, info.subject_hash, b)
                snap = state.snapshots.get(scope_id)
                if snap is None or (ts - snap.observed_at) > config.quota_defaults.ttl_seconds:
                    expired = True
                    break
            if expired:
                due.append(aid)
        return due

    def refresh_quotas(
        self,
        config: BrokerConfig,
        *,
        role_name: str | None = None,
        requested_worker: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        due = self._accounts_to_refresh(
            config, role_name=role_name, requested_worker=requested_worker, force=force
        )
        if not due:
            return {"refreshed": [], "errors": {}, "skipped": {}}

        budget = float(config.quota_defaults.refresh_wait_budget_seconds)
        max_workers = max(1, min(len(due), config.quota_defaults.probe_max_concurrency))
        refreshed: list[str] = []
        errors: dict[str, str] = {}
        skipped: dict[str, str] = {}

        def _probe_one(aid: str) -> tuple[str, list[str], str | None, str | None]:
            acfg = config.accounts[aid]
            dcfg = config.drivers[acfg.driver]
            adapter = self.registry.get(acfg.driver)
            if adapter is None:
                return aid, [], f"no adapter registered for driver {acfg.driver}", None
            p_timeout = float(dcfg.probe.timeout_seconds or config.quota_defaults.probe_timeout_seconds)
            p_timeout = min(p_timeout, budget)
            # A manual refresh (force=True) ignores the post-error rest window: the operator
            # explicitly asked for a re-probe, so the account must not be silently skipped.
            # A cross-process hold owned by another live process is never taken.
            pseq = self.db.acquire_probe_lease(aid, lease_seconds=p_timeout + 2.0, ignore_backoff=force)
            if pseq is None:
                # Another process holds the lease or account is in backoff; wait briefly if lease active
                time.sleep(min(0.4, p_timeout / 4.0))
                return aid, [], None, self._probe_skip_reason(aid, force=force)

            started = time.time()
            res = adapter.probe_quota(dcfg, acfg, timeout_s=p_timeout)
            if res.error_code is not None or not res.account_subject:
                self.db.release_probe_lease_error(
                    aid,
                    res.error_detail or str(res.error_code),
                    float(config.quota_defaults.probe_error_backoff_seconds),
                )
                if res.error_code in (ErrorCode.AUTH_ERROR, ErrorCode.AUTH_IDENTITY_MISMATCH):
                    self.db.upsert_account_identity(
                        aid,
                        acfg.driver,
                        res.account_subject,
                        res.cred_fingerprint,
                        config.config_generation,
                        auth_error=res.error_code,
                    )
                return aid, [], res.error_detail or str(res.error_code), None

            updated = self.db.commit_probe_snapshot(
                config,
                aid,
                res.account_subject,
                res.cred_fingerprint,
                pseq,
                started,
                list(res.snapshots_by_bucket.values()),
            )
            return aid, updated, None, None

        deadline = time.monotonic() + budget
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(_probe_one, aid): aid for aid in due}
            for fut in as_completed(futs, timeout=max(0.5, deadline - time.monotonic())):
                try:
                    aid, updated, err, skip_reason = fut.result(timeout=0.1)
                    if updated:
                        refreshed.extend(updated)
                    if err:
                        errors[aid] = err
                    if skip_reason:
                        skipped[aid] = skip_reason
                except Exception as exc:
                    errors[futs[fut]] = str(exc)

        return {"refreshed": refreshed, "errors": errors, "skipped": skipped}

    def _probe_skip_reason(self, account_id: str, *, force: bool) -> str:
        """Explain why a due account was not probed this round.

        Two possible blockers: the post-error rest window and a cross-process hold that
        another live process still owns.
        """
        state = self.db.probe_block_seconds(account_id)
        held_left = float(state.get("held_left", 0.0))
        rest_left = float(state.get("rest_left", 0.0))
        if held_left > 0 and (force or rest_left <= 0):
            return f"别的进程正在探测，探测占用还剩 {int(math.ceil(held_left))} 秒"
        if rest_left > 0:
            return f"出错后歇息中，还剩 {int(math.ceil(rest_left))} 秒"
        if held_left > 0:
            return f"别的进程正在探测，探测占用还剩 {int(math.ceil(held_left))} 秒"
        return "未能取得探测占用"

    # --- Task management ---

    def create_task(
        self,
        *,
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
        origin: str | None = None,
    ) -> dict[str, Any]:
        config, warnings = self.load_config()
        if role not in config.roles:
            if role == "planner":
                raise BrokerDBError(
                    ErrorCode.CONFIG_ERROR,
                    "Planner role is not enabled (configure ~/.config/agent-broker/planner_policy.yaml)",
                )
            raise BrokerDBError(ErrorCode.CONFIG_ERROR, f"Unknown role {role!r}")
        rcfg = config.roles[role]

        clean_worker = worker.strip() or None if isinstance(worker, str) else None
        clean_plan_stage = plan_stage.strip() or None if isinstance(plan_stage, str) else None

        if role == "planner":
            if clean_plan_stage not in PLANNER_STAGES:
                raise BrokerDBError(
                    ErrorCode.CONFIG_ERROR,
                    f"role='planner' requires plan_stage in {sorted(PLANNER_STAGES)} (got {plan_stage!r}); "
                    "each planner call may handle only one stage (Part 1 logic OR Part 2 technical details).",
                )
            if clean_worker is None:
                raise BrokerDBError(
                    ErrorCode.CONFIG_ERROR,
                    "role='planner' requires an explicit user-chosen worker ('fable' or 'neon', or exact planner worker_id); "
                    "default model routing is disabled for planner.",
                )
            matched_wids = resolve_planner_workers(config, clean_worker)
            if not matched_wids:
                raise BrokerDBError(
                    ErrorCode.CONFIG_ERROR,
                    f"Planner role only allows explicitly configured Fable or Neon planner workers (got {clean_worker!r})",
                )
            if len(matched_wids) > 1:
                raise BrokerDBError(
                    ErrorCode.CONFIG_ERROR,
                    f"Ambiguous planner worker selector {clean_worker!r} matched {matched_wids}; specify exact worker_id",
                )
            capable = any(
                rcfg.mode in config.drivers[config.accounts[config.workers[wid].account].driver].capabilities
                for wid in matched_wids
            )
            if not capable:
                raise BrokerDBError(
                    ErrorCode.CAPABILITY_UNSUPPORTED,
                    f"Requested worker/driver {clean_worker!r} does not support mode {rcfg.mode.value!r}",
                )
            clean_worker = matched_wids[0]
        else:
            if clean_plan_stage is not None:
                raise BrokerDBError(
                    ErrorCode.CONFIG_ERROR,
                    f"plan_stage is only valid for role='planner' (not role={role!r})",
                )
            if clean_worker is not None:
                matched_wids = resolve_requested_workers(config, clean_worker, role_name=role)
                if not matched_wids:
                    if resolve_fable_workers(config, clean_worker):
                        raise BrokerDBError(
                            ErrorCode.CONFIG_ERROR,
                            f"Fable worker is only allowed when explicitly requested for roles "
                            f"{sorted(FABLE_EXPLICIT_ROLES)} (not role={role!r})",
                        )
                    raise BrokerDBError(
                        ErrorCode.CONFIG_ERROR,
                        f"Unknown worker or driver {clean_worker!r}",
                    )
                if all(is_fable_worker(config.workers[wid]) for wid in matched_wids):
                    if len(matched_wids) > 1:
                        raise BrokerDBError(
                            ErrorCode.CONFIG_ERROR,
                            f"Ambiguous Fable worker selector {clean_worker!r} matched {matched_wids}; specify exact worker_id",
                        )
                    clean_worker = matched_wids[0]
                capable = False
                for wid in matched_wids:
                    wcfg = config.workers[wid]
                    acfg = config.accounts[wcfg.account]
                    dcfg = config.drivers[acfg.driver]
                    if rcfg.mode in dcfg.capabilities:
                        capable = True
                        break
                if not capable:
                    raise BrokerDBError(
                        ErrorCode.CAPABILITY_UNSUPPORTED,
                        f"Requested worker/driver {clean_worker!r} does not support mode {rcfg.mode.value!r}",
                    )

        # Plan binding validation runs strictly AFTER worker validation above.
        if plan_path is not None and (not isinstance(plan_path, str) or not plan_path.strip()):
            raise BrokerDBError(ErrorCode.CONFIG_ERROR, "plan_path must be a non-empty file path")
        clean_plan_path = plan_path.strip() if isinstance(plan_path, str) else None
        validated_plan_part: int | None = None
        if role not in PLAN_REVIEW_ROLES:
            if clean_plan_path is not None or plan_part is not None:
                raise BrokerDBError(
                    ErrorCode.CONFIG_ERROR,
                    f"plan_path and plan_part are only valid for review roles {sorted(PLAN_REVIEW_ROLES)} "
                    f"(not role={role!r})",
                )
        else:
            if clean_plan_path is not None and plan_part is None:
                raise BrokerDBError(
                    ErrorCode.CONFIG_ERROR,
                    "plan_part (1 or 2) is required when plan_path is provided",
                )
            if clean_plan_path is None and plan_part is not None:
                raise BrokerDBError(
                    ErrorCode.CONFIG_ERROR,
                    "plan_path is required when plan_part is provided",
                )
            if clean_plan_path is not None:
                validated_plan_part = validate_plan_part(plan_part)

        wd = Path(os.path.expanduser(workdir)).resolve()
        baseline = inspect_repo_baseline(
            wd,
            require_clean=(rcfg.mode == RoleMode.WRITE and role != "planner"),
        )

        plan_binding: PlanReviewBinding | None = None
        if clean_plan_path is not None and validated_plan_part is not None:
            plan_binding = build_plan_review_binding(
                clean_plan_path,
                validated_plan_part,
                base_repo_root=baseline.repo_root,
            )

        src_turn: int | None = None
        src_sha: str | None = None
        if role in ("review", "code_review", "plan_review") and source_task_id:
            _, sturn = self.db.get_task_and_turn(source_task_id, source_turn_id)
            if sturn["status"] != AttemptStatus.COMPLETED.value or not sturn["patch_sha256"]:
                raise BrokerDBError(
                    ErrorCode.PERMISSION_ERROR,
                    f"source_task {source_task_id} turn {sturn['turn_id']} has no completed immutable patch artifact",
                )
            src_turn = int(sturn["turn_id"])
            src_sha = str(sturn["patch_sha256"])

        clean_title = _sanitize_terminal_text(title) or None if isinstance(title, str) else None
        resolved_caller = _detect_caller(wd, caller) or None
        clean_step = _sanitize_terminal_text(step) or None if isinstance(step, str) else None

        task_id, turn_id = self.db.create_task(
            role=role,
            mode=rcfg.mode.value,
            prompt=prompt,
            repo_root=str(baseline.repo_root),
            workdir=str(wd),
            target_branch=baseline.target_branch,
            base_oid=baseline.base_oid,
            source_task_id=source_task_id,
            source_turn_id=src_turn,
            source_patch_sha256=src_sha,
            title=clean_title,
            caller=resolved_caller,
            step=clean_step,
            requested_worker=clean_worker,
            plan_stage=clean_plan_stage,
            plan_review=plan_binding,
            origin=origin,
        )
        result: dict[str, Any] = {
            "task_id": task_id,
            "turn_id": turn_id,
            "role": role,
            "mode": rcfg.mode.value,
            "title": clean_title,
            "caller": resolved_caller,
            "step": clean_step,
            "requested_worker": clean_worker,
            "run_command": f"agent-broker run {task_id} {turn_id}",
            "base_oid": baseline.base_oid,
            "source_binding": (
                {"source_task_id": source_task_id, "source_turn_id": src_turn, "patch_sha256": src_sha}
                if src_sha
                else None
            ),
            "warnings": warnings,
        }
        if clean_plan_stage is not None:
            result["plan_stage"] = clean_plan_stage
        if plan_binding is not None:
            result["plan_binding"] = plan_binding.to_dict()
            # 送审入口检查（T9）：同样的结果也放进回执，调用方当场看得见。
            precheck = plan_submission.gate_submission(
                self.db,
                task={"task_id": task_id, "role": role, "parent_task_id": None},
                turn={"turn_id": turn_id},
                pr=self.db.get_plan_review(task_id, turn_id),
                settings=self.plan_review_settings(),
                rules_repo=self.plan_rules_repo(),
                record=False,
            )
            if precheck.applied:
                # 只有开着新审核的时候才多这一段；关着的时候，回执和从前逐字节相同。
                result["plan_precheck"] = {
                    "ok": precheck.ok,
                    "applied": precheck.applied,
                    "status": precheck.status,
                    "reason": precheck.reason,
                    "conclusion": precheck.conclusion,
                }
        return result

    def reply_task(self, task_id: str, expected_turn_id: int, prompt: str) -> dict[str, Any]:
        next_turn = self.db.reply_task(task_id, expected_turn_id, prompt)
        return {
            "task_id": task_id,
            "turn_id": next_turn,
            "run_command": f"agent-broker run {task_id} {next_turn}",
        }

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        try:
            config, _ = self.load_config()
            grace = float(config.execution_defaults.kill_grace_seconds)
        except Exception:
            # 运维紧急止损不被配置错误挡住：配置损坏（例如无 last_good 的坏 account_schedule.yaml）
            # 时退回内置默认 kill_grace_seconds，仍然完成任务取消。
            grace = float(ExecutionDefaults().kill_grace_seconds)
        res = self.db.request_cancel(task_id)
        if res["state"] == "cancelling" and res["attempt_id"]:
            aid = res["attempt_id"]
            if res["worker_pgid"] is not None:
                st = terminate_pgid(int(res["worker_pgid"]), str(res["worker_start_time"] or ""), aid, grace)
                if st == ProcessState.CONFIRMED_GONE:
                    self.db.cas_finalize_reaped(aid, expect_pgid_null=False, **self._reaped_usage_for(aid))
                    res["state"] = "cancelled"
            else:
                st = terminate_runner(int(res["runner_pid"]), str(res["runner_start_time"]), grace)
                if st == ProcessState.CONFIRMED_GONE:
                    self.db.cas_finalize_reaped(aid, expect_pgid_null=True, **self._reaped_usage_for(aid))
                    res["state"] = "cancelled"
        return res

    # --- Token usage capture on attempt end paths (plan §2.3); scans always run OUTSIDE immediate() ---

    def _agy_baseline(self, driver: str, task_id: str, turn_id: int) -> tuple[int, int, int, int] | None:
        if (driver or "").lower() != "agy" or int(turn_id) <= 1:
            return None
        with self.db.readonly() as conn:
            return agy_prior_baseline(conn, task_id, int(turn_id))

    def _collect_attempt_usage_for_reap(self, att: dict[str, Any]) -> tuple[LogUsage | None, str | None]:
        """``usage_collector`` for ``reap_stale_attempts`` / ``cancel_task``: ``(usage, log_path or None)``."""
        try:
            task_id, turn_id, aid = str(att["task_id"]), int(att["turn_id"]), str(att["attempt_id"])
            driver = str(att.get("driver") or "")
            path = Path(str(att["log_path"])) if att.get("log_path") else attempt_log_path(
                self.state_dir, task_id, turn_id, aid
            )
            if not path.is_file():
                return None, None
            prior = self._agy_baseline(driver, task_id, turn_id)
            return scan_log_usage(path, driver, prior, partial=True), str(path)
        except Exception:
            return None, None

    def _reaped_usage_for(self, attempt_id: str) -> dict[str, Any]:
        try:
            with self.db.readonly() as conn:
                row = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if row is None:
                return {}
            usage, log_path = self._collect_attempt_usage_for_reap(dict(row))
            return reaped_usage_kwargs(usage, log_path)
        except Exception:
            return {}

    def _scan_end_usage(self, task_id: str, turn_id: int, driver: str, stdout_log: Path) -> dict[str, Any]:
        """Failure-path kwargs (``usage_tokens`` / ``log_path`` / ``token_status`` / ``token_source``)."""
        try:
            if not stdout_log.is_file():
                return {"log_path": None, "token_status": "unknown", "token_source": TOKEN_SOURCE_LOG_MISSING}
            prior = self._agy_baseline(driver, task_id, turn_id)
            usage = scan_log_usage(stdout_log, driver, prior, partial=True)
        except Exception:
            usage = None
        tokens, status, source = usage_to_columns(usage)
        return {"usage_tokens": tokens, "log_path": str(stdout_log), "token_status": status, "token_source": source}

    def get_result(self, task_id: str, turn_id: int | None = None) -> dict[str, Any]:
        task, turn = self.db.get_task_and_turn(task_id, turn_id)
        summary = json.loads(turn["summary_json"]) if turn["summary_json"] else None
        sdict = summary if isinstance(summary, dict) else {}
        tid_str = str(task["task_id"])
        tnum = int(turn["turn_id"])
        out: dict[str, Any] = {
            "task_id": tid_str,
            "turn_id": tnum,
            "role": task["role"],
            "status": turn["status"],
            "apply_status": task["apply_status"],
            "worker_id": sdict.get("worker_id") or task["worker_id"],
            "account_id": sdict.get("account_id") or task["account_id"],
            "model_id": sdict.get("model_id") or task["model_id"],
            "session_id": sdict.get("session_id") or task["session_id"],
            "patch_sha256": turn["patch_sha256"],
            "error_code": turn["error_code"],
            "summary": summary,
        }
        pr = self.db.get_plan_review(tid_str, tnum)
        if pr is not None:
            lanes_parsed: list[Any] = []
            if pr.get("lanes_json"):
                try:
                    raw_lanes = json.loads(str(pr["lanes_json"]))
                    if isinstance(raw_lanes, list):
                        lanes_parsed = raw_lanes
                except Exception:
                    lanes_parsed = []
            out["plan_review"] = {
                "plan_repo_root": pr["plan_repo_root"],
                "plan_rel_path": pr["plan_rel_path"],
                "plan_part": int(pr["plan_part"]),
                "submitted_path": pr["submitted_path"],
                "submitted_body_sha256": pr["submitted_body_sha256"],
                "submitted_has_marker": bool(pr["submitted_has_marker"]),
                "completed_body_sha256": pr["completed_body_sha256"],
                "completed_has_marker": (
                    bool(pr["completed_has_marker"]) if pr["completed_has_marker"] is not None else None
                ),
                "review_mode": pr["review_mode"],
                "single_lane_reason": pr["single_lane_reason"],
                "status": pr["status"],
                "converged": bool(pr["converged"]),
                "reason": pr["reason"],
                "lanes": lanes_parsed,
                "created_at": pr["created_at"],
                "completed_at": pr["completed_at"],
            }
            if str(pr.get("scheme") or "") == REVIEW_SCHEME_TRIPLE and int(pr["plan_part"]) == 1:
                # 审第 1 部分的多路正反审核记录多返回几项（T12）；两路的记录一个字段都不多。
                from agent_broker.plan_triple import result_fields

                out["plan_review"].update(result_fields(self.db, dict(pr), sdict))
        rejs = self.db.list_plan_apply_rejections(tid_str, tnum)
        if rejs:
            formatted_rejs: list[dict[str, Any]] = []
            for r in rejs:
                plans_val: list[Any] = []
                code_files_val: list[Any] = []
                if r.get("plans_json"):
                    try:
                        pv = json.loads(str(r["plans_json"]))
                        if isinstance(pv, list):
                            plans_val = pv
                    except Exception:
                        pass
                if r.get("code_files_json"):
                    try:
                        cv = json.loads(str(r["code_files_json"]))
                        if isinstance(cv, list):
                            code_files_val = cv
                    except Exception:
                        pass
                formatted_rejs.append(
                    {
                        "id": int(r["id"]),
                        "task_id": r["task_id"],
                        "turn_id": int(r["turn_id"]),
                        "patch_sha256": r["patch_sha256"],
                        "reason_code": r["reason_code"],
                        "reason": r["reason"],
                        "plans": plans_val,
                        "code_files": code_files_val,
                        "created_at": r["created_at"],
                    }
                )
            out["plan_apply_rejections"] = formatted_rejs
        journal = self.db.get_latest_apply_journal_for_turn(tid_str, tnum, applied_only=True)
        if journal is not None:
            effective_category = journal.get("apply_category")
            if effective_category is None and journal.get("patch_sha256"):
                hc = self.db.get_latest_apply_hook_check(tid_str, tnum, str(journal["patch_sha256"]))
                if hc is not None:
                    effective_category = hc.get("apply_category")
            if effective_category:
                out["apply_exemption"] = {
                    "journal_id": journal["journal_id"],
                    "task_id": journal["task_id"],
                    "turn_id": int(journal["turn_id"]),
                    "apply_category": effective_category,
                    "status": journal["status"],
                    "patch_sha256": journal["patch_sha256"],
                    "created_at": journal["created_at"],
                    "updated_at": journal["updated_at"],
                }
        return out

    def worktree_action(
        self,
        task_id: str,
        action: str,
        *,
        expected_patch_sha256: str | None = None,
        require_review_match: bool = True,
        plan_paths: Sequence[str] | None = None,
        apply_category: str | None = None,
        resolution: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        if action == "diff":
            task, turn = self.db.get_task_and_turn(task_id)
            adir = Path(turn["artifact_dir"]) if turn["artifact_dir"] else None
            if adir is None or not (adir / "patch.diff").is_file():
                return {"task_id": task_id, "patch_sha256": turn["patch_sha256"], "diff": ""}
            diff_text = (adir / "patch.diff").read_text(encoding="utf-8", errors="replace")
            return {
                "task_id": task_id,
                "turn_id": turn["turn_id"],
                "patch_sha256": turn["patch_sha256"],
                "diff": diff_text[:32000],
                "truncated": len(diff_text) > 32000,
            }
        if action == "apply":
            require_plan_review, shared_rule_dictionary_path = self.db.get_plan_gate_settings()
            return apply_task(
                self.db,
                self.state_dir,
                task_id,
                expected_patch_sha256=expected_patch_sha256,
                require_review_match=require_review_match,
                require_plan_review=require_plan_review,
                shared_rule_dictionary_path=shared_rule_dictionary_path,
                plan_paths=plan_paths,
                apply_category=apply_category,
                note=note,
            )
        if action == "discard":
            return discard_task(self.db, self.state_dir, task_id)
        if action == "resolve_conflict":
            if resolution not in ("applied", "aborted"):
                raise BrokerDBError(ErrorCode.PERMISSION_ERROR, "resolution must be 'applied' or 'aborted'")
            return resolve_conflict(self.db, self.state_dir, task_id, resolution, note=note)
        raise BrokerDBError(ErrorCode.PERMISSION_ERROR, f"Unknown worktree_action {action!r}")

    # --- Turn execution (`agent-broker run <task_id> <turn_id>`) ---

    def _build_patch_review_section(self, task: dict[str, Any]) -> str | None:
        if not (task["role"] in ("review", "code_review", "plan_review") and task.get("source_task_id")):
            return None
        _, sturn = self.db.get_task_and_turn(task["source_task_id"], int(task["source_turn_id"]))
        adir = Path(sturn["artifact_dir"])
        patch_path = adir / "patch.diff"
        manifest_path = adir / "manifest.json"
        raw_diff_sha = (
            hashlib.sha256(patch_path.read_bytes()).hexdigest()
            if patch_path.exists()
            else "missing"
        )
        return (
            f"### Code Review Target (Immutable Artifact)\n"
            f"- source_task_id: `{task['source_task_id']}`\n"
            f"- source_turn_id: `{task['source_turn_id']}`\n"
            f"- artifact_bundle_sha256 (broker canonical hash over manifest + patch): `{task['source_patch_sha256']}`\n"
            f"- patch_diff_sha256 (`shasum -a 256` of patch.diff): `{raw_diff_sha}`\n"
            f"- immutable patch file: `{patch_path}`\n"
            f"- artifact manifest: `{manifest_path}`\n"
            f"Review this immutable patch strictly in read-only mode. At the end of your response, "
            f"you MUST output a JSON verdict line: "
            f'`{{"review_verdict": "approved" | "changes_requested" | "blocked"}}`.'
        )

    def _get_parent_current_plan_review(self, parent_task_id: str) -> dict[str, Any] | None:
        parent_task, _ = self.db.get_task_and_turn(parent_task_id)
        return self.db.get_plan_review(parent_task_id, int(parent_task["latest_turn_id"]))

    def _lane_context_for_task(self, task: dict[str, Any]) -> "plan_lanes.ReviewContext | None":
        """The context of the lane this child belongs to (from the frozen manifest)."""
        lane = str(task.get("review_lane") or "").strip()
        parent_id = task.get("parent_task_id")
        if not lane or not parent_id:
            return None
        try:
            pr_row = self._get_parent_current_plan_review(str(parent_id))
        except Exception:
            return None
        if not pr_row:
            return None
        manifest_path = (
            Path(self.state_dir) / "plan_inputs" / str(int(pr_row.get("id") or 0)) / "manifest.json"
        )
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        raw = manifest.get("lane_context")
        if not isinstance(raw, dict):
            return None
        try:
            return plan_lanes.ReviewContext.from_dict(raw)
        except Exception:
            return None

    def _lane_turn_plan(self, task: dict[str, Any], turn: dict[str, Any]) -> dict[str, Any] | None:
        """What this lane turn sends: the full taskbook, the next batch or a re-ask."""
        context = self._lane_context_for_task(task)
        if context is None:
            return None
        lane = str(task.get("review_lane") or "").strip()
        parent_id = task.get("parent_task_id")
        try:
            pr_row = self._get_parent_current_plan_review(str(parent_id))
            review_id = int(pr_row.get("id") or 0)
        except Exception:
            return None
        turn_no = int(turn.get("turn_id") or 1)
        rows = [
            row
            for row in self.db.get_lane_turns(review_id, lane)
            if str(row.get("task_id") or "") == str(task.get("task_id") or "")
            and int(row.get("turn_id") or 0) < turn_no
        ]
        try:
            return plan_lanes.lane_turn_prompt(
                context, lane, turn_no=turn_no, prior_turns=rows
            )
        except Exception:
            return None

    def _store_lane_reply(
        self,
        task: dict[str, Any],
        turn: dict[str, Any],
        reply_text: str | None,
    ) -> None:
        """A lane child stores its full final reply before it finishes (plan 4.3).

        The summary of a turn is cut down, so the whole reply has to be written
        into `plan_lane_turns` while the child still has it.
        """
        lane = str(task.get("review_lane") or "").strip()
        if not lane or not reply_text:
            return
        parent_tid = task.get("parent_task_id")
        if not parent_tid:
            return
        parent_pr = self._get_parent_current_plan_review(str(parent_tid))
        if parent_pr is None:
            return
        plan = self._lane_turn_plan(task, turn)
        batch_no = int(plan.get("batch_no") or 1) if plan else 1
        is_reask = 1 if (plan and int(plan.get("is_reask") or 0)) else 0
        try:
            self.db.save_lane_turn(
                review_id=int(parent_pr["id"]),
                task_id=str(task["task_id"]),
                turn_id=int(turn["turn_id"]),
                lane=lane,
                reply_text=reply_text,
                batch_no=batch_no,
                is_reask=is_reask,
            )
        except Exception:
            pass

    def ensure_plan_review_before_run(
        self,
        task: dict[str, Any],
        turn: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Bind or continue a top-level review turn's ``plan_reviews`` record immediately before run.

        Returns ``(plan_review_row, invalid_declaration_reason)``.
        """
        if task.get("parent_task_id") or task.get("role") not in PLAN_REVIEW_ROLES:
            return None, None

        task_id = str(task["task_id"])
        turn_id = int(turn["turn_id"])

        existing = self.db.get_plan_review(task_id, turn_id)
        if existing is not None:
            return existing, None

        if str(turn.get("status") or "") != AttemptStatus.QUEUED.value:
            return None, None

        decl = parse_review_prompt_declaration(
            turn.get("prompt"),
            base_repo_root=Path(str(task["repo_root"])),
        )
        now = time.time()

        if decl.present:
            if decl.valid and decl.identity is not None and decl.plan_part is not None:
                try:
                    fp = compute_plan_body_fingerprint(Path(decl.identity.submitted_path))
                except (BrokerDBError, OSError) as exc:
                    reason = f"开跑前无法读取计划文件 {decl.identity.submitted_path}：{exc}"
                    row = self.db.insert_plan_review_if_absent(
                        task_id=task_id,
                        turn_id=turn_id,
                        plan_repo_root=decl.identity.plan_repo_root,
                        plan_rel_path=decl.identity.plan_rel_path,
                        plan_part=int(decl.plan_part),
                        submitted_path=decl.identity.submitted_path,
                        submitted_body_sha256="",
                        submitted_has_marker=False,
                        status="plan_file_missing",
                        converged=False,
                        reason=reason,
                        now=now,
                        completed_at=now,
                    )
                    return row, None
                try:
                    step_detail = resolve_step_detail(
                        Path(decl.identity.submitted_path),
                        plan_repo_root=decl.identity.plan_repo_root,
                        plan_part=int(decl.plan_part),
                    )
                except StepDetailError as exc:
                    row = self.db.insert_plan_review_if_absent(
                        task_id=task_id,
                        turn_id=turn_id,
                        plan_repo_root=decl.identity.plan_repo_root,
                        plan_rel_path=decl.identity.plan_rel_path,
                        plan_part=int(decl.plan_part),
                        submitted_path=decl.identity.submitted_path,
                        submitted_body_sha256=fp.sha256,
                        submitted_has_marker=fp.has_marker,
                        status="invalid_declaration",
                        converged=False,
                        reason=str(exc),
                        now=now,
                        completed_at=now,
                    )
                    return row, None
                part1_sha256, body_norm_sha256 = fingerprints_to_store(Path(decl.identity.submitted_path))
                if step_detail is not None:
                    part1_sha256 = step_detail.step_sha256
                row = self.db.insert_plan_review_if_absent(
                    task_id=task_id,
                    turn_id=turn_id,
                    plan_repo_root=decl.identity.plan_repo_root,
                    plan_rel_path=decl.identity.plan_rel_path,
                    plan_part=int(decl.plan_part),
                    submitted_path=decl.identity.submitted_path,
                    submitted_body_sha256=fp.sha256,
                    submitted_has_marker=fp.has_marker,
                    part1_sha256=part1_sha256,
                    body_norm_sha256=body_norm_sha256,
                    status="pending",
                    converged=False,
                    now=now,
                )
                return row, None

            prev_pr = self.db.get_latest_plan_review_for_task(task_id) if turn_id > 1 else None
            if prev_pr is not None:
                row = self.db.insert_plan_review_if_absent(
                    task_id=task_id,
                    turn_id=turn_id,
                    plan_repo_root=str(prev_pr["plan_repo_root"]),
                    plan_rel_path=str(prev_pr["plan_rel_path"]),
                    plan_part=int(prev_pr["plan_part"]),
                    submitted_path=str(prev_pr["submitted_path"]),
                    submitted_body_sha256=str(prev_pr["submitted_body_sha256"]),
                    submitted_has_marker=bool(prev_pr["submitted_has_marker"]),
                    status="invalid_declaration",
                    converged=False,
                    reason=decl.reason,
                    now=now,
                    completed_at=now,
                )
                return row, None
            return None, decl.reason

        prev_pr = self.db.get_latest_plan_review_for_task(task_id)
        if prev_pr is None:
            return None, None

        sub_path = str(prev_pr["submitted_path"])
        try:
            fp = compute_plan_body_fingerprint(Path(sub_path))
        except (BrokerDBError, OSError) as exc:
            reason = f"续审开跑前无法读取计划文件 {sub_path}：{exc}"
            row = self.db.insert_plan_review_if_absent(
                task_id=task_id,
                turn_id=turn_id,
                plan_repo_root=str(prev_pr["plan_repo_root"]),
                plan_rel_path=str(prev_pr["plan_rel_path"]),
                plan_part=int(prev_pr["plan_part"]),
                submitted_path=sub_path,
                submitted_body_sha256="",
                submitted_has_marker=False,
                status="plan_file_missing",
                converged=False,
                reason=reason,
                now=now,
                completed_at=now,
            )
            return row, None

        try:
            step_detail = resolve_step_detail(
                Path(sub_path),
                plan_repo_root=str(prev_pr["plan_repo_root"]),
                plan_part=int(prev_pr["plan_part"]),
            )
        except StepDetailError as exc:
            row = self.db.insert_plan_review_if_absent(
                task_id=task_id,
                turn_id=turn_id,
                plan_repo_root=str(prev_pr["plan_repo_root"]),
                plan_rel_path=str(prev_pr["plan_rel_path"]),
                plan_part=int(prev_pr["plan_part"]),
                submitted_path=sub_path,
                submitted_body_sha256=fp.sha256,
                submitted_has_marker=fp.has_marker,
                status="invalid_declaration",
                converged=False,
                reason=str(exc),
                now=now,
                completed_at=now,
            )
            return row, None

        part1_sha256, body_norm_sha256 = fingerprints_to_store(Path(sub_path))
        if step_detail is not None:
            part1_sha256 = step_detail.step_sha256
        row = self.db.insert_plan_review_if_absent(
            task_id=task_id,
            turn_id=turn_id,
            plan_repo_root=str(prev_pr["plan_repo_root"]),
            plan_rel_path=str(prev_pr["plan_rel_path"]),
            plan_part=int(prev_pr["plan_part"]),
            submitted_path=sub_path,
            submitted_body_sha256=fp.sha256,
            submitted_has_marker=fp.has_marker,
            part1_sha256=part1_sha256,
            body_norm_sha256=body_norm_sha256,
            status="pending",
            converged=False,
            now=now,
        )
        return row, None

    def _build_plan_review_section(self, task: dict[str, Any], turn: dict[str, Any]) -> str | None:
        if task["role"] not in PLAN_REVIEW_ROLES:
            return None
        parent_tid = task.get("parent_task_id")
        if parent_tid:
            pr = self._get_parent_current_plan_review(str(parent_tid))
        else:
            pr = self.db.get_plan_review(str(task["task_id"]), int(turn.get("turn_id", 1)))
        if pr is None or str(pr.get("status") or "") != "pending":
            return None
        root, rel, part = str(pr["plan_repo_root"]), str(pr["plan_rel_path"]), int(pr["plan_part"])
        step_detail = None
        impl_questions: list[tuple[str, str]] = []
        if part == 2:
            try:
                step_detail = resolve_step_detail(
                    Path(str(pr["submitted_path"])),
                    plan_repo_root=root,
                    plan_part=part,
                )
            except StepDetailError:
                step_detail = None
            q_root = step_detail.main_plan_repo_root if step_detail is not None else root
            q_rel = step_detail.main_plan_rel_path if step_detail is not None else rel
            with self.db.readonly() as conn:
                triple_on = scheme_for_plan(conn, q_root, q_rel, 1) == REVIEW_SCHEME_TRIPLE
            if triple_on:
                # 第 1 部分各轮记下的实现问题，交给审第 2 部分的两路逐条核对（计划 4.8）；
                # 开关关着时不读新表，任务书和从前一样。
                from agent_broker.plan_triple import impl_questions_for_plan

                impl_questions = impl_questions_for_plan(self.db, q_root, q_rel)
        return build_plan_review_prompt_section(
            str(pr["submitted_path"]),
            part,
            impl_questions=impl_questions,
            step_detail=step_detail,
        )

    def _get_prior_turn_session_context(self, task_id: str, turn_id: int) -> dict[str, Any] | None:
        """Return turn ``turn_id - 1``'s persisted ``summary_json["session_context"]`` (best-effort)."""
        try:
            if int(turn_id) <= 1:
                return None
            _, prev_turn = self.db.get_task_and_turn(task_id, int(turn_id) - 1)
            raw_summary = prev_turn.get("summary_json")
            prev_summary = json.loads(raw_summary) if isinstance(raw_summary, str) and raw_summary else None
            prev_ctx = prev_summary.get("session_context") if isinstance(prev_summary, dict) else None
            return prev_ctx if isinstance(prev_ctx, dict) else None
        except Exception:
            return None

    def _build_full_prompt(self, task: dict[str, Any], turn: dict[str, Any], workdir: Path, driver_id: str) -> str:
        rules = discover_repo_rules(workdir, Path(task["repo_root"]), role=str(task["role"]))
        preamble = build_rules_preamble(rules, driver_id)
        parts = [preamble]

        patch_section = self._build_patch_review_section(task)
        if patch_section:
            parts.append(patch_section)

        if task["role"] in ("review", "code_review", "plan_review"):
            cur_turn = int(turn.get("turn_id", 1))
            is_reusing_session = cur_turn > 1 and bool(task.get("session_id"))
            parts.append(
                f"### Review Evidence Standard (Mandatory for P0/P1)\n"
                f"Before raising **any** `P0` or `P1`, you MUST first prove step-by-step how it is concretely triggered under real production conditions "
                f"(exact inputs/state/timing sequence, concrete code/design path, and actual production impact).\n"
                f"Any hypothetical or theoretical issue without a concrete, real-production trigger chain will be rejected outright — do NOT file unprovable \"fake\" issues as `P0` or `P1`.\n\n"
                f"### Review Session Hygiene (Required Closing Lines)\n"
                f"This is review turn #{cur_turn} of task `{task['task_id']}`"
                f"{' (reusing the same reviewer session — verify against current files on disk rather than prior-turn memory)' if is_reusing_session else ''}.\n"
                f"At the end of your review (immediately before any JSON verdict line if code review), "
                f"append a concise 2-line `### Review Context & Next-Round Advice` section:\n"
                f"1. **Context health**: briefly state whether your review context feels clean/complete or shows signs of compression, drift, or long-thread fatigue.\n"
                f"2. **Next-round recommendation**: explicitly recommend either `reuse_same_reviewer` "
                f"(continue this session via `reply_task` if only targeted fixes remain) OR `new_reviewer` "
                f"(open a fresh `review` task if structural changes occurred, multiple rounds dragged on, or a fresh pair of eyes is warranted), with a one-sentence reason."
            )
            if not str(task.get("review_lane") or "").strip():
                # A lane child gets its own taskbook (plan 4.8); the old section
                # would mix two taskbooks into one prompt.
                plan_section = self._build_plan_review_section(task, turn)
                if plan_section:
                    parts.append(plan_section)
        elif task["role"] in ("implement", "test"):
            cur_turn = int(turn.get("turn_id", 1))
            prior_ctx_note = ""
            prev_ctx = self._get_prior_turn_session_context(str(task["task_id"]), cur_turn)
            prev_tok = _positive_int(prev_ctx.get("latest_context_tokens")) if prev_ctx is not None else None
            if prev_tok is not None:
                prior_ctx_note = f" (prior turn context: ~{round(prev_tok / 1000)}k tokens)"
            parts.append(
                f"### Step Hygiene & Handoff (Required Opening Lines)\n"
                f"This is turn #{cur_turn} of `{task['task_id']}`{prior_ctx_note}. Work step-by-step: after finishing a discrete plan step and passing its verification, self-assess whether your context is still light and clean.\n"
                f"If your context feels heavy (large reads, many edits/tool calls, repeated debugging), you have used roughly ~60 tool calls in this turn, or the next step crosses into another module/repo, STOP cleanly at the step boundary with verified progress instead of plowing ahead.\n"
                f"Put a concise 2-line `### Context & Next-Step Advice` section at the **very top** of your final response (before details/tables so it is never truncated):\n"
                f"1. **Progress & handoff**: what is verified done vs remaining (key file paths/facts for the next step if stopping here).\n"
                f"2. **Next-step recommendation**: explicitly state `continue_same_task` (still light, safe to continue via `reply_task`) OR `start_new_task` (context is heavy — stop here and open a fresh `create_task` for the next step), with a one-sentence reason.\n\n"
                f"做了超出任务书的改动，请在回报里单独列出改了什么、为什么。\n\n"
                f"### Tool Efficiency\n"
                f"1. Avoid re-reading files already in your context; for large files, read targeted line ranges instead of whole files.\n"
                f"2. Batch related edits to the same file into 1–2 focused edits (no dozens of tiny edits, and do NOT rewrite entire files unnecessarily).\n"
                f"3. Run targeted tests/commands with short timeouts and trimmed output (e.g. `pytest -x`, tail the output); avoid writing multiple throwaway debug scripts."
            )
        elif task["role"] == "explore" and task.get("origin") != BENCHMARK_ORIGIN:
            parts.append(
                "### Read Efficiency\n"
                "- Locate the relevant line ranges (e.g. via search) before reading large files; read only those ranges.\n"
                "- Avoid re-reading files already in your context.\n"
                "- Keep command outputs concise (filter/trim instead of dumping full output)."
            )
        elif task["role"] == "planner":
            stage = str(task.get("plan_stage") or "").strip()
            if stage == "part1_logic":
                stage_rule = (
                    "**Assigned stage: `part1_logic` (Part 1 Logical Steps ONLY)**\n"
                    "- Given a complete, explicit Goal and Direction in the brief, produce/complete ONLY the logical steps (step-by-step logic pseudocode without code details) to finish Part 1.\n"
                    "- **FORBIDDEN**: Do NOT write Part 2 technical/code details (no file-by-file diffs, function signatures, commands, or code implementation plans)."
                )
            else:
                stage_rule = (
                    "**Assigned stage: `part2_tech` (Part 2 Technical Details ONLY)**\n"
                    "- Strictly follow the approved Part 1 Goal, Direction, and Logical Steps to write ONLY Part 2 pure technical details (exact files/lines, interfaces, deterministic steps, tests, and verification).\n"
                    "- **FORBIDDEN**: Do NOT rewrite or expand Part 1 Goal, Direction, or Logical Steps. If Part 1 is missing required decisions or has an unresolvable conflict, STOP and report the exact gap instead of silently altering Part 1."
                )

            dirty_lines: list[str] = []
            try:
                proc = subprocess.run(
                    ["git", "-C", str(task["repo_root"]), "status", "--porcelain", "-uall"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    dirty_lines = proc.stdout.splitlines()
            except Exception:
                dirty_lines = []

            dirty_note = ""
            if dirty_lines:
                shown = dirty_lines[:40]
                more = f"\n... (+{len(dirty_lines) - 40} more uncommitted paths)" if len(dirty_lines) > 40 else ""
                dirty_note = (
                    "\n- **Uncommitted files in live repo (NOT checked out in this worktree)**: "
                    "The live repo currently has uncommitted changes (e.g., `wip/` drafts) that are absent from this `HEAD` worktree. "
                    f"If you need to read any of them, read them read-only from `{task['repo_root']}`:\n"
                    "```\n"
                    + "\n".join(shown)
                    + more
                    + "\n```"
                )

            parts.append(
                "### Planner Role Contract & Guardrails (Mandatory)\n"
                "All plans follow a strict **two-part structure**:\n"
                "1. **Part 1 (Goal, Direction & Logical Steps)**: States the Goal (目的), thinking/action Direction (方向), and Logical Steps (logic-level pseudocode explaining how to reach the goal step by step, without code details).\n"
                "2. **Part 2 (Technical Details)**: Pure technical/code details strictly obeying Part 1's logical steps.\n\n"
                f"{stage_rule}\n\n"
                "**Mandatory Refusal Gate**:\n"
                "- Before doing ANY planning work, verify whether the brief provides a complete, unambiguous **Goal** and **Direction**.\n"
                "- If Goal or Direction is missing, incomplete, or ambiguous, you MUST **REFUSE** execution immediately: do NOT invent goals/direction and do NOT draft a plan. Clearly list every missing item and stop.\n"
                "- Never perform both Part 1 and Part 2 in the same invocation.\n\n"
                "**Isolated Worktree Workspace**:\n"
                f"- You are running inside an isolated `git worktree` (`{workdir}`) checked out from `HEAD` (`{task.get('base_oid', '')[:12]}`). You may freely read code, write temporary research/test scripts, run tests, and save drafts inside this worktree.\n"
                f"- The live repository root (`{task['repo_root']}`) is **READ-ONLY reference**: NEVER write directly to `{task['repo_root']}`, NEVER run `git commit`, and NEVER create symlinks pointing outside `{workdir}`."
                f"{dirty_note}\n"
                "- Include your complete deliverable (or refusal list) in your final response, and clearly list any draft files written inside the worktree."
            )

        lane_plan = self._lane_turn_plan(task, turn)
        if lane_plan is not None:
            # A lane child gets its taskbook from plan_lanes (plan 4.8):
            # the first turn gets the full taskbook, the next turns only the increment.
            parts.append(str(lane_plan.get("prompt") or ""))
        else:
            parts.append(f"### Task Brief\n{turn['prompt']}")
        return "\n\n---\n\n".join(parts)

    def run_turn(
        self,
        task_id: str,
        turn_id: int,
        *,
        worker: str | None = None,
        expect_review_verdict: bool = False,
    ) -> dict[str, Any]:
        try:
            return self._run_turn_impl(
                task_id,
                turn_id,
                worker=worker,
                expect_review_verdict=expect_review_verdict,
            )
        finally:
            try:
                self.maybe_auto_gc()
            except Exception:
                pass

    def _run_dual_review_turn(
        self,
        config: BrokerConfig,
        task: dict[str, Any],
        turn: dict[str, Any],
        selected_workers: tuple[str, ...],
        warnings: list[str],
        *,
        invalid_declaration_reason: str | None = None,
    ) -> dict[str, Any]:
        task_id = str(task["task_id"])
        turn_id = int(turn["turn_id"])
        has_patch = bool(task.get("source_task_id") and task.get("source_patch_sha256"))
        expect_verdict = has_patch or task["role"] == "code_review"
        patch_section = self._build_patch_review_section(task)
        child_prompt = f"{patch_section}\n\n---\n\n{turn['prompt']}" if patch_section else str(turn["prompt"])

        children = self.db.claim_dual_review_turn(
            task_id,
            turn_id,
            selected_workers,
            child_prompt_override=child_prompt,
        )

        title = (task.get("title") or "").strip() or derive_task_title(turn.get("prompt"))
        model_labels = [f"{config.workers[wid].model} ({wid})" for _, wid in children]
        _emit_progress(task_id, title, f"dual review started: {' + '.join(model_labels)}")

        child_env = dict(os.environ)
        child_env["AGENT_BROKER_CONFIG"] = str(self.config_path)
        child_env["AGENT_BROKER_STATE_DIR"] = str(self.state_dir)

        procs: list[tuple[str, str, subprocess.Popen[bytes]]] = []
        for child_tid, wid in children:
            cmd = [
                sys.executable,
                "-m",
                "agent_broker.cli",
                "run",
                child_tid,
                "1",
                "--worker",
                wid,
            ]
            if expect_verdict:
                cmd.append("--expect-review-verdict")
            p = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=None,
                env=child_env,
                start_new_session=True,
            )
            procs.append((child_tid, wid, p))

        cancelled = False

        def _on_cancel_signal(_signum: int, _frame: Any) -> None:
            nonlocal cancelled
            cancelled = True
            for _, _, proc in procs:
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except OSError:
                        pass

        prev_term = signal.getsignal(signal.SIGTERM)
        prev_int = signal.getsignal(signal.SIGINT)
        try:
            signal.signal(signal.SIGTERM, _on_cancel_signal)
            signal.signal(signal.SIGINT, _on_cancel_signal)
        except ValueError:
            prev_term = prev_int = None

        try:
            while any(proc.poll() is None for _, _, proc in procs):
                time.sleep(0.25)
            for _, _, proc in procs:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
        finally:
            if prev_term is not None:
                signal.signal(signal.SIGTERM, prev_term)
            if prev_int is not None:
                signal.signal(signal.SIGINT, prev_int)

        reports: list[dict[str, Any]] = []
        route_conclusions: dict[int, str] = {}
        succeeded: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for idx, (child_tid, wid, _) in enumerate(procs, start=1):
            wcfg = config.workers[wid]
            acfg = config.accounts[wcfg.account]
            res = self.get_result(child_tid, 1)
            csum = res.get("summary") if isinstance(res.get("summary"), dict) else {}
            st = str(res.get("status") or "failed")
            model_id = str(csum.get("model_id") or res.get("model_id") or wcfg.model)
            err_code = res.get("error_code") or csum.get("error_code")
            conclusion_txt = str(csum.get("conclusion") or csum.get("error") or "")
            verdict_val = csum.get("review_verdict")
            entry = {
                "route_index": idx,
                "child_task_id": child_tid,
                "worker_id": wid,
                "account_id": acfg.account_id,
                "driver": acfg.driver,
                "model_id": model_id,
                "effort": wcfg.effort,
                "status": st,
                "error_code": err_code,
                "review_verdict": verdict_val,
                "session_id": res.get("session_id") or csum.get("session_id"),
                "session_context": csum.get("session_context"),
                "log_path": csum.get("log_path"),
                "plan_review_lane": csum.get("plan_review_lane"),
            }
            route_conclusions[idx] = conclusion_txt
            reports.append(entry)
            if st == AttemptStatus.COMPLETED.value:
                succeeded.append(entry)
            else:
                failed.append(entry)

        total = len(reports)
        models_list = [r["model_id"] for r in reports]
        workers_list = [r["worker_id"] for r in reports]
        partial_failure = len(succeeded) >= 1 and len(failed) >= 1

        notice: str | None = None
        if cancelled:
            notice = "双路审核已取消。"
        elif partial_failure:
            fail_desc = "; ".join(
                f"{r['model_id']} ({r['worker_id']}): {r['error_code'] or r['status']}" for r in failed
            )
            notice = f"双路审核中 {len(failed)}/{total} 路失败（{fail_desc}），以下保留成功一路的完整审核报告，请注意风险或补跑。"
        elif not succeeded:
            fail_desc = "; ".join(
                f"{r['model_id']} ({r['worker_id']}): {r['error_code'] or r['status']}" for r in failed
            )
            notice = f"双路审核全部失败（{fail_desc}）。"

        dual_review_meta = {
            "mode": "dual",
            "requested_routes": 2,
            "launched_routes": total,
            "succeeded_routes": len(succeeded),
            "failed_routes": len(failed),
            "degraded_to_single": False,
            "partial_failure": partial_failure,
            "models": models_list,
            "workers": workers_list,
            "notice": notice,
        }

        header_models = " + ".join(f"{r['model_id']} ({r['worker_id']})" for r in reports)
        header_lines = [f"[双路审核 | 成功 {len(succeeded)}/{total} | 模型：{header_models}]"]
        if notice:
            header_lines.append(f"⚠️ 注意：{notice}")

        sections: list[str] = ["\n".join(header_lines)]
        for r in reports:
            verdict_tag = f" | verdict: {r['review_verdict']}" if r["review_verdict"] else ""
            sec_head = f"## 审核报告 {r['route_index']}/{total} — {r['model_id']} ({r['worker_id']}) [状态: {r['status']}{verdict_tag}]"
            route_body = route_conclusions.get(r["route_index"], "")
            if r["status"] == AttemptStatus.COMPLETED.value:
                body = route_body or "(无正文输出)"
            else:
                body = f"❌ 本路审核失败：{r['error_code'] or r['status']}"
                if route_body:
                    body += f"\n{route_body}"
            if r.get("log_path"):
                body += f"\n\n*(log: `{r['log_path']}`)*"
            sections.append(f"{sec_head}\n\n{body}")

        combined_conclusion = "\n\n---\n\n".join(sections)

        if cancelled:
            final_status = AttemptStatus.CANCELLED
            final_err: ErrorCode | None = None
            merged_verdict: ReviewVerdict | None = ReviewVerdict.CANCELLED if has_patch else None
        elif succeeded:
            final_status = AttemptStatus.COMPLETED
            final_err = None
            merged_verdict = None
            if expect_verdict:
                verdicts = [r["review_verdict"] for r in reports]
                if len(succeeded) == 2 and all(v == ReviewVerdict.APPROVED.value for v in verdicts):
                    merged_verdict = ReviewVerdict.APPROVED
                elif any(v == ReviewVerdict.BLOCKED.value for v in verdicts):
                    merged_verdict = ReviewVerdict.BLOCKED
                elif any(v == ReviewVerdict.CHANGES_REQUESTED.value for v in verdicts):
                    merged_verdict = ReviewVerdict.CHANGES_REQUESTED
                else:
                    merged_verdict = ReviewVerdict.FAILED
        else:
            final_status = AttemptStatus.FAILED
            first_err = failed[0]["error_code"] if failed else None
            try:
                final_err = ErrorCode(first_err) if first_err else ErrorCode.TASK_FAILED
            except ValueError:
                final_err = ErrorCode.TASK_FAILED
            merged_verdict = ReviewVerdict.FAILED if has_patch else None

        primary_entry = succeeded[0] if succeeded else reports[0]
        summary_obj = {
            "conclusion": combined_conclusion,
            "dual_review": dual_review_meta,
            "reports": reports,
            "worker_id": primary_entry["worker_id"],
            "account_id": primary_entry["account_id"],
            "driver": primary_entry["driver"],
            "model_id": primary_entry["model_id"],
            "session_id": primary_entry.get("session_id"),
            "review_verdict": merged_verdict.value if merged_verdict else None,
            "error_code": final_err.value if final_err else None,
            "log_path": primary_entry.get("log_path"),
        }

        plan_settlement: PlanReviewSettlement | None = None
        parent_pr = self.db.get_plan_review(task_id, turn_id)
        if parent_pr is not None:
            pr_status = str(parent_pr.get("status") or "")
            if pr_status == "pending":
                lane_entries: list[dict[str, Any]] = []
                for r in reports:
                    raw_lane = r.get("plan_review_lane")
                    if r["status"] == AttemptStatus.COMPLETED.value and isinstance(raw_lane, dict):
                        lane_item = dict(raw_lane)
                        lane_item.setdefault("worker_id", r["worker_id"])
                        lane_item.setdefault("model_id", r["model_id"])
                        lane_item["status"] = r["status"]
                        lane_item["child_task_id"] = r["child_task_id"]
                        lane_item["route_index"] = r["route_index"]
                        lane_entries.append(lane_item)
                    elif r["status"] == AttemptStatus.COMPLETED.value:
                        lane_entries.append(
                            {
                                "route_index": r["route_index"],
                                "child_task_id": r["child_task_id"],
                                "worker_id": r["worker_id"],
                                "model_id": r["model_id"],
                                "status": r["status"],
                                "valid": False,
                                "converged": False,
                                "error_code": "missing_result_line",
                                "reason": "Missing parsed plan_review_lane from child lane",
                            }
                        )
                    else:
                        lane_entries.append(
                            {
                                "route_index": r["route_index"],
                                "child_task_id": r["child_task_id"],
                                "worker_id": r["worker_id"],
                                "model_id": r["model_id"],
                                "status": r["status"],
                                "valid": False,
                                "converged": False,
                                "error_code": r["error_code"] or r["status"],
                                "reason": f"Lane {r['status']} ({r['error_code'] or r['status']})",
                            }
                        )
                plan_settlement = evaluate_plan_review_round(
                    review_mode="dual",
                    single_lane_reason=None,
                    lanes=lane_entries,
                    submitted_path=Path(str(parent_pr["submitted_path"])),
                    submitted_body_sha256=str(parent_pr["submitted_body_sha256"]),
                    submitted_has_marker=bool(parent_pr["submitted_has_marker"]),
                    turn_status=final_status,
                    plan_repo_root=str(parent_pr["plan_repo_root"]),
                    plan_part=int(parent_pr["plan_part"]),
                    submitted_part1_sha256=parent_pr.get("part1_sha256"),
                )
                summary_obj["plan_review"] = plan_settlement.to_summary_dict()
            elif pr_status in ("invalid_declaration", "plan_file_missing"):
                pr_reason = str(parent_pr.get("reason") or pr_status)
                summary_obj["plan_review"] = {
                    "status": pr_status,
                    "converged": False,
                    "reason": pr_reason,
                    "plan_repo_root": parent_pr.get("plan_repo_root"),
                    "plan_rel_path": parent_pr.get("plan_rel_path"),
                    "plan_part": int(parent_pr["plan_part"]),
                    "submitted_path": parent_pr.get("submitted_path"),
                    "review_mode": "dual",
                    "single_lane_reason": None,
                }
                summary_obj["plan_review_notice"] = pr_reason
        elif invalid_declaration_reason is not None:
            summary_obj["plan_review"] = {
                "status": "invalid_declaration",
                "converged": False,
                "reason": invalid_declaration_reason,
                "review_mode": "dual",
                "single_lane_reason": None,
            }
            summary_obj["plan_review_notice"] = invalid_declaration_reason

        self.db.finalize_dual_review_turn(
            task_id,
            turn_id,
            status=final_status,
            summary=summary_obj,
            primary_worker_info=primary_entry,
            error_code=final_err,
            review_verdict=merged_verdict,
            plan_review_settlement=plan_settlement,
        )
        _emit_progress(task_id, title, f"dual review finished status={final_status.value} ({len(succeeded)}/{total})")
        return {
            "task_id": task_id,
            "turn_id": turn_id,
            "status": final_status.value,
            "summary": summary_obj,
            "warnings": warnings,
        }

    def _run_turn_impl(
        self,
        task_id: str,
        turn_id: int,
        *,
        worker: str | None = None,
        expect_review_verdict: bool = False,
    ) -> dict[str, Any]:
        config, warnings = self.load_config()
        reap_stale_attempts(self.db, config, usage_collector=self._collect_attempt_usage_for_reap)

        task, turn = self.db.get_task_and_turn(task_id, turn_id)
        clean_worker = worker.strip() or None if isinstance(worker, str) else None
        if clean_worker is not None:
            matched_wids = resolve_requested_workers(config, clean_worker, role_name=task["role"])
            if not matched_wids:
                if resolve_fable_workers(config, clean_worker):
                    raise BrokerDBError(
                        ErrorCode.CONFIG_ERROR,
                        f"Fable worker is only allowed when explicitly requested for roles "
                        f"{sorted(FABLE_EXPLICIT_ROLES)} (not role={task['role']!r})",
                    )
                raise BrokerDBError(
                    ErrorCode.CONFIG_ERROR,
                    f"Unknown worker or driver {clean_worker!r}",
                )
            if task["role"] == "planner" or all(is_fable_worker(config.workers[wid]) for wid in matched_wids):
                if len(matched_wids) > 1:
                    raise BrokerDBError(
                        ErrorCode.CONFIG_ERROR,
                        f"Ambiguous worker selector {clean_worker!r} matched {matched_wids}; specify exact worker_id",
                    )
                clean_worker = matched_wids[0]
            req_mode = RoleMode(task["mode"])
            capable = any(
                req_mode in config.drivers[config.accounts[config.workers[wid].account].driver].capabilities
                for wid in matched_wids
            )
            if not capable:
                raise BrokerDBError(
                    ErrorCode.CAPABILITY_UNSUPPORTED,
                    f"Requested worker/driver {clean_worker!r} does not support mode {req_mode.value!r}",
                )
            if turn_id > 1 and task.get("worker_id") and task["worker_id"] not in matched_wids:
                raise BrokerDBError(
                    ErrorCode.PERMISSION_ERROR,
                    f"Task {task_id} is sticky to {task['worker_id']!r}; cannot override to {clean_worker!r} on turn {turn_id}",
                )
            if task.get("worker_id") is None:
                self.db.set_requested_worker(task_id, clean_worker)
                task["requested_worker"] = clean_worker

        pr_row, invalid_declaration_reason = self.ensure_plan_review_before_run(task, turn)

        # 送审入口检查（T9）：只有「新审核」开着时才生效，不分新旧计划；
        # 退回时不派任何模型，这一轮正常结束，结论写清每处命中的行、词、原因和两条出路。
        gate = plan_submission.gate_submission(
            self.db,
            task=task,
            turn=turn,
            pr=pr_row,
            settings=self.plan_review_settings(),
            rules_repo=self.plan_rules_repo(),
        )
        if not gate.ok:
            return plan_submission.finish_rejected_turn(
                self.db,
                task=task,
                turn=turn,
                pr=pr_row,
                result=gate,
            )

        self.refresh_quotas(
            config,
            role_name=task["role"],
            requested_worker=clean_worker or task.get("requested_worker"),
            force=False,
        )

        # Multi-lane forward/adversary review (plan T10, T31). Only for Part 1,
        # when the plan review row says so, nobody named a worker and there is no patch
        # to review; everything else (Part 2 and code reviews included) runs the two lanes.
        if (
            pr_row is not None
            and str(pr_row.get("scheme") or "") == REVIEW_SCHEME_TRIPLE
            and int(pr_row["plan_part"]) == 1
            and not task.get("source_task_id")
            and clean_worker is None
            and not task.get("requested_worker")
        ):
            from agent_broker.plan_triple import run_triple_turn

            return run_triple_turn(self, task, turn, pr_row, config=config, warnings=warnings)

        # Dual-model parallel review when review_policy.yaml sets fanout=2 (zero restart for legacy MCP sessions).
        policy = load_review_policy(self.config_path)
        rcfg = config.roles.get(task["role"])
        degraded_dual_notice: str | None = None
        if (
            policy.fanout == 2
            and clean_worker is None
            and not task.get("requested_worker")
            and not task.get("parent_task_id")
            and not (turn_id > 1 and task.get("session_id"))
            and rcfg is not None
            and rcfg.pool == "review"
            and rcfg.mode == RoleMode.READ_ONLY
        ):
            with self.db.readonly() as conn:
                rstate = self.db.build_routing_state(conn, config, time.time())
            fdec = route_turn_fanout(config, rstate, task["role"], fanout=2, subs=load_subscriptions_best_effort())
            if len(fdec.selected_worker_ids) >= 2:
                return self._run_dual_review_turn(
                    config,
                    task,
                    turn,
                    fdec.selected_worker_ids,
                    warnings,
                    invalid_declaration_reason=invalid_declaration_reason,
                )
            if len(fdec.selected_worker_ids) == 1:
                only_wid = fdec.selected_worker_ids[0]
                only_model = config.workers[only_wid].model
                self.db.set_requested_worker(task_id, only_wid)
                degraded_dual_notice = (
                    f"当前审核池仅 1 个不同模型可用（{only_model} / {only_wid}），本次已自动降级为单路审核。"
                )

        # Record actual single-lane reason BEFORE checking requested_worker on sticky resume,
        # so turn 2 resuming an earlier auto-degraded single-lane session is recorded as sticky_single_resume.
        single_lane_reason: str | None = None
        if not task.get("parent_task_id"):
            if degraded_dual_notice is not None:
                single_lane_reason = SINGLE_LANE_POOL_DEGRADED
            elif turn_id > 1 and bool(task.get("session_id")):
                single_lane_reason = SINGLE_LANE_STICKY_RESUME
            elif clean_worker is not None or bool(task.get("requested_worker")):
                single_lane_reason = SINGLE_LANE_EXPLICIT_WORKER
            else:
                single_lane_reason = SINGLE_LANE_CONFIG_SINGLE

        runner_pid = os.getpid()
        runner_start = get_process_start_time(runner_pid) or str(time.time())
        claim = self.db.claim_attempt(
            config, task_id, turn_id, runner_pid, runner_start, subs=load_subscriptions_best_effort()
        )
        if not claim.claimed or claim.attempt_id is None:
            return {
                "task_id": task_id,
                "turn_id": turn_id,
                "status": "failed",
                "error_code": (claim.error_code or ErrorCode.QUOTA_BLOCKED).value,
                "detail": claim.error_detail,
                "warnings": warnings,
            }

        attempt_id: str | None = claim.attempt_id
        last_output: dict[str, Any] = {}

        while attempt_id is not None:
            with self.db.readonly() as conn:
                att = dict(conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone())
            task, turn = self.db.get_task_and_turn(task_id, turn_id)
            wcfg = config.workers[att["worker_id"]]
            acfg = config.accounts[att["account_id"]]
            dcfg = config.drivers[att["driver"]]
            adapter = self.registry.get(att["driver"])
            if adapter is None:
                self.db.cas_cleanup_failed_start(attempt_id, error_code=ErrorCode.CONFIG_ERROR)
                return {"task_id": task_id, "turn_id": turn_id, "status": "failed", "error_code": "config_error"}

            role_mode = RoleMode(task["mode"])
            if role_mode == RoleMode.WRITE:
                wt_path = Path(task["worktree_path"]) if task["worktree_path"] else (
                    self.state_dir / "worktrees" / task_id
                )
                if not wt_path.exists():
                    create_worktree(Path(task["repo_root"]), task["base_oid"], wt_path)
                exec_workdir = wt_path
            else:
                wt_path = None
                exec_workdir = Path(task["workdir"])

            # Persistent per-(task, driver) session home so multi-turn `reply_task` resume
            # finds prior rollouts/transcripts at the exact same path; only 0400 credential
            # snapshots are copied per-attempt and unlinked in finally.
            pin_dir = self.state_dir / "task_sessions" / task_id / att["driver"]
            pin_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(pin_dir, 0o700)

            log_dir = self.state_dir / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            stdout_log = log_dir / f"{task_id}_t{turn_id}_{attempt_id}.log"
            stderr_log = log_dir / f"{task_id}_t{turn_id}_{attempt_id}.err.log"

            full_prompt = self._build_full_prompt(task, turn, exec_workdir, att["driver"])
            title = (task.get("title") or "").strip() or derive_task_title(turn.get("prompt"))
            session_id = task["session_id"] if turn_id > 1 else None
            cred_paths_to_clean: list[str] = []
            attempt_started_mono: float | None = None
            attempt_finished_emitted = False

            def _emit_finished(status_label: str) -> None:
                nonlocal attempt_finished_emitted
                if attempt_started_mono is not None and not attempt_finished_emitted:
                    attempt_finished_emitted = True
                    elapsed = time.monotonic() - attempt_started_mono
                    _emit_progress(task_id, title, f"finished status={status_label} ({elapsed:.1f}s)")

            try:
                plan = adapter.prepare_pinned_execution(
                    dcfg,
                    acfg,
                    wcfg,
                    role_mode,
                    exec_workdir,
                    full_prompt,
                    attempt_id,
                    pin_dir,
                    session_id=session_id,
                    repo_root=Path(task["repo_root"]),
                )
                cred_paths_to_clean = list(plan.cred_paths)
                gate_spec_obj: dict[str, Any] = {
                    "cmd": plan.cmd,
                    "cwd": plan.cwd,
                    "cred_paths": plan.cred_paths,
                    "expected_cred_fingerprint": plan.expected_cred_fingerprint,
                }
                if plan.ro_sandbox:
                    gate_spec_obj["ro_sandbox"] = plan.ro_sandbox
                gate_spec = json.dumps(gate_spec_obj)
                tailer = IncrementalLogTailer(stdout_log)
                with open(stdout_log, "wb") as out_f, open(stderr_log, "wb") as err_f:
                    os.chmod(stdout_log, 0o600)
                    os.chmod(stderr_log, 0o600)
                    helper = subprocess.Popen(
                        [sys.executable, "-m", "agent_broker.cli", "_exec-gate", gate_spec],
                        stdin=subprocess.PIPE,
                        stdout=out_f,
                        stderr=err_f,
                        env=plan.env,
                        start_new_session=True,
                    )
                    worker_pgid = helper.pid
                    worker_start = get_process_start_time(worker_pgid) or str(time.time())
                    ok_cas, turn_deadline = self.db.cas_start_running(
                        attempt_id,
                        worker_pgid,
                        worker_start,
                        config.execution_defaults.turn_timeout_seconds,
                    )
                    if not ok_cas:
                        if helper.stdin:
                            helper.stdin.close()
                        helper.wait(timeout=5)
                        self.db.cas_cleanup_failed_start(attempt_id, error_code=ErrorCode.TIMEOUT)
                        return {
                            "task_id": task_id,
                            "turn_id": turn_id,
                            "attempt_id": attempt_id,
                            "status": "failed",
                            "error_code": "timeout",
                            "detail": "starting->running CAS failed (cancelled or lease/deadline expired)",
                        }

                    # Release _exec-gate!
                    assert helper.stdin is not None
                    helper.stdin.write(
                        (json.dumps({"go": True, "turn_deadline_at": turn_deadline}) + "\n").encode("utf-8")
                    )
                    helper.stdin.flush()
                    helper.stdin.close()

                    attempt_started_mono = time.monotonic()
                    _emit_progress(task_id, title, f"worker={att['worker_id']} ({wcfg.model}) started")

                    # Supervise until completion, turn_deadline_at, or cancel_task
                    timed_out = False
                    while helper.poll() is None:
                        with self.db.readonly() as conn:
                            st_row = conn.execute(
                                "SELECT status, turn_deadline_at FROM attempts WHERE attempt_id=?",
                                (attempt_id,),
                            ).fetchone()
                        if st_row and st_row["turn_deadline_at"] is not None:
                            turn_deadline = float(st_row["turn_deadline_at"])
                        if turn_deadline is not None and time.time() >= turn_deadline:
                            timed_out = True
                            terminate_pgid(
                                worker_pgid,
                                worker_start,
                                attempt_id,
                                float(config.execution_defaults.kill_grace_seconds),
                            )
                            break
                        if st_row and st_row["status"] == "cancelling":
                            terminate_pgid(
                                worker_pgid,
                                worker_start,
                                attempt_id,
                                float(config.execution_defaults.kill_grace_seconds),
                            )
                            break
                        try:
                            for ev_msg in tailer.poll():
                                _emit_progress(task_id, title, ev_msg)
                        except Exception:
                            pass
                        time.sleep(0.25)

                    exit_code = helper.wait(timeout=5)

                try:
                    for ev_msg in tailer.drain(max_chunks=32, flush_partial=True):
                        _emit_progress(task_id, title, ev_msg)
                except Exception:
                    pass

                # Drain entire -worker_pgid process group before capturing patch or releasing slots (§3.2 item 3).
                # Since this runner owns worker_pgid and just reaped its leader (`helper.wait()`),
                # drain_owned_pgid also cleans up SIP-protected grandchildren (e.g. `/usr/bin/security -i`)
                # whose environment is hidden from `ps eww` on macOS.
                pg_state = drain_owned_pgid(
                    worker_pgid,
                    float(config.execution_defaults.kill_grace_seconds),
                )
                if pg_state == ProcessState.UNVERIFIABLE:
                    _emit_finished("unverifiable")
                    return {
                        "task_id": task_id,
                        "turn_id": turn_id,
                        "attempt_id": attempt_id,
                        "status": "unverifiable",
                        "detail": "Process group could not be drained; retained slot and skipped patch capture",
                    }

                # Truncate oversized logs for reading safety (preserve head init + tail result)
                max_b = config.execution_defaults.max_log_bytes
                stdout_text = _read_log_bounded(stdout_log, max_b)
                stderr_text = _read_log_bounded(stderr_log, max_b)

                # Defense-in-depth post-run credential fingerprint verification
                post_fp = compute_cred_fingerprint([Path(p) for p in plan.cred_paths])
                if post_fp != plan.expected_cred_fingerprint:
                    end_usage = self._scan_end_usage(task_id, turn_id, str(att["driver"] or ""), stdout_log)
                    self.db.cas_complete_attempt(
                        attempt_id,
                        status=AttemptStatus.FAILED,
                        summary={"error": "Pinned credential fingerprint changed mid-run"},
                        error_code=ErrorCode.AUTH_IDENTITY_MISMATCH,
                        **end_usage,
                    )
                    _emit_finished("failed")
                    return {
                        "task_id": task_id,
                        "turn_id": turn_id,
                        "status": "failed",
                        "error_code": ErrorCode.AUTH_IDENTITY_MISMATCH.value,
                    }

                if timed_out:
                    end_usage = self._scan_end_usage(task_id, turn_id, str(att["driver"] or ""), stdout_log)
                    self.db.cas_complete_attempt(
                        attempt_id,
                        status=AttemptStatus.FAILED,
                        summary={"error": "Turn deadline exceeded"},
                        error_code=ErrorCode.TIMEOUT,
                        **end_usage,
                    )
                    _emit_finished("timeout")
                    return {"task_id": task_id, "turn_id": turn_id, "status": "failed", "error_code": "timeout"}

                parsed = adapter.parse_turn_output(
                    stdout_text,
                    stderr_text,
                    exit_code,
                    wcfg.model,
                    config.safety_defaults.extra_forbidden_models,
                    is_code_review=(
                        expect_review_verdict
                        or task["role"] == "code_review"
                        or (task["role"] in ("review", "plan_review") and bool(task["source_task_id"]))
                    ),
                    allow_fable=_should_allow_fable_output(task, wcfg),
                )

                # 429 / quota_exceeded handling with atomic retry handoff
                if parsed.error_code == ErrorCode.QUOTA_EXCEEDED:
                    clean_for_retry = True
                    if wt_path is not None and wt_path.exists():
                        clean_for_retry = is_working_tree_clean(wt_path)
                    # Worker already exited and the log is flushed: scan before the 429 CAS (covers both
                    # the main branch and the cancelling branch inside cas_handle_429).
                    end_usage = self._scan_end_usage(task_id, turn_id, str(att["driver"] or ""), stdout_log)
                    won, next_att = self.db.cas_handle_429(
                        config,
                        attempt_id,
                        subs=load_subscriptions_best_effort(),
                        cooldown_until=parsed.retry_after_ts,
                        clean_baseline_for_retry=clean_for_retry,
                        runner_pid=runner_pid,
                        runner_start_time=runner_start,
                        **end_usage,
                    )
                    if won and next_att is not None:
                        _emit_finished("retrying")
                        attempt_id = next_att
                        continue
                    _emit_finished("failed")
                    return {
                        "task_id": task_id,
                        "turn_id": turn_id,
                        "status": "failed",
                        "error_code": ErrorCode.QUOTA_EXCEEDED.value,
                        "summary": parsed.summary_text[:1000],
                    }

                # Capture immutable artifact for completed write tasks
                patch_sha: str | None = None
                art_dir_str: str | None = None
                diff_stat = ""
                changed_files: list[str] = []
                final_status = AttemptStatus.COMPLETED if parsed.ok else AttemptStatus.FAILED
                final_err = parsed.error_code

                if parsed.ok and role_mode == RoleMode.WRITE and wt_path is not None:
                    art_dir = self.state_dir / "artifacts" / f"{task_id}_t{turn_id}"
                    try:
                        cap = capture_immutable_artifact(wt_path, task["base_oid"], art_dir)
                        patch_sha = cap.patch_sha256
                        art_dir_str = str(cap.artifact_dir)
                        diff_stat = cap.diff_stat
                        changed_files = list(cap.changed_files)
                    except BrokerDBError as exc:
                        final_status = AttemptStatus.FAILED
                        final_err = exc.code
                        parsed = type(parsed)(
                            ok=False,
                            summary_text=f"Artifact boundary check failed: {exc.message}",
                            session_id=parsed.session_id,
                            resolved_model=parsed.resolved_model,
                            error_code=exc.code,
                        )

                session_context: dict[str, Any] = {"turn_id": turn_id}
                if parsed.context_stats:
                    session_context.update(parsed.context_stats)
                _attach_context_advice(
                    session_context,
                    driver_id=att["driver"],
                    prev_session_context=self._get_prior_turn_session_context(task_id, turn_id),
                )

                resolved_model = parsed.resolved_model or att["model_id"]
                conclusion_body = parsed.summary_text[:3000]
                gate_verdict = parsed.review_verdict
                dual_meta: dict[str, Any] | None = None
                dual_reports: list[dict[str, Any]] | None = None
                if degraded_dual_notice is not None:
                    dual_meta = {
                        "mode": "single_degraded",
                        "requested_routes": 2,
                        "launched_routes": 1,
                        "succeeded_routes": 1 if final_status == AttemptStatus.COMPLETED else 0,
                        "failed_routes": 0 if final_status == AttemptStatus.COMPLETED else 1,
                        "degraded_to_single": True,
                        "partial_failure": False,
                        "models": [resolved_model],
                        "workers": [att["worker_id"]],
                        "notice": degraded_dual_notice,
                    }
                    dual_reports = [
                        {
                            "route_index": 1,
                            "worker_id": att["worker_id"],
                            "account_id": att["account_id"],
                            "driver": att["driver"],
                            "model_id": resolved_model,
                            "effort": wcfg.effort,
                            "status": final_status.value,
                            "error_code": final_err.value if final_err else None,
                            "review_verdict": parsed.review_verdict.value if parsed.review_verdict else None,
                            "session_id": parsed.session_id,
                            "session_context": session_context,
                            "log_path": str(stdout_log),
                        }
                    ]
                    conclusion_body = (
                        f"[双路审核（自动降级单路）| 成功 {dual_meta['succeeded_routes']}/1 | 模型：{resolved_model} ({att['worker_id']})]\n"
                        f"⚠️ 注意：{degraded_dual_notice}\n\n"
                        f"## 审核报告 1/1 — {resolved_model} ({att['worker_id']})\n\n"
                        f"{conclusion_body}"
                    )
                    if task.get("source_patch_sha256"):
                        gate_verdict = ReviewVerdict.FAILED

                summary_obj = {
                    "conclusion": conclusion_body,
                    "worker_id": att["worker_id"],
                    "account_id": att["account_id"],
                    "driver": att["driver"],
                    "model_id": resolved_model,
                    "session_id": parsed.session_id,
                    "session_context": session_context,
                    "announce_fallback": bool(att["announce_fallback"]),
                    "fallback_reason": att["fallback_reason"],
                    "changed_files": changed_files,
                    "diff_stat": diff_stat,
                    "patch_sha256": patch_sha,
                    "review_verdict": gate_verdict.value if gate_verdict else None,
                    "error_code": final_err.value if final_err else None,
                    "log_path": str(stdout_log),
                }
                if dual_meta is not None:
                    summary_obj["dual_review"] = dual_meta
                    summary_obj["reports"] = dual_reports

                plan_settlement: PlanReviewSettlement | None = None
                if task.get("parent_task_id"):
                    parent_pr = self._get_parent_current_plan_review(str(task["parent_task_id"]))
                    if parent_pr is not None and str(parent_pr.get("status") or "") == "pending":
                        if final_status == AttemptStatus.COMPLETED:
                            lane_parsed = parse_plan_review_result_line(
                                parsed.final_reply_text,
                                plan_part=int(parent_pr["plan_part"]),
                            )
                            summary_obj["plan_review_lane"] = lane_parsed.to_lane_dict(
                                worker_id=str(att["worker_id"]),
                                model_id=str(resolved_model),
                                status=final_status.value,
                            )
                            # A lane child stores its full final reply before it finishes (plan 4.3).
                            self._store_lane_reply(task, turn, parsed.final_reply_text)
                        else:
                            err_lbl = final_err.value if final_err else final_status.value
                            summary_obj["plan_review_lane"] = {
                                "worker_id": str(att["worker_id"]),
                                "model_id": str(resolved_model),
                                "status": final_status.value,
                                "valid": False,
                                "converged": False,
                                "error_code": err_lbl,
                                "reason": f"Lane {final_status.value} ({err_lbl})",
                            }
                else:
                    cur_pr = self.db.get_plan_review(task_id, turn_id)
                    if cur_pr is not None:
                        pr_status = str(cur_pr.get("status") or "")
                        if pr_status == "pending":
                            if final_status == AttemptStatus.COMPLETED:
                                lane_parsed = parse_plan_review_result_line(
                                    parsed.final_reply_text,
                                    plan_part=int(cur_pr["plan_part"]),
                                )
                                single_lane_dict = lane_parsed.to_lane_dict(
                                    worker_id=str(att["worker_id"]),
                                    model_id=str(resolved_model),
                                    status=final_status.value,
                                    route_index=1,
                                )
                            else:
                                err_lbl = final_err.value if final_err else final_status.value
                                single_lane_dict = {
                                    "route_index": 1,
                                    "worker_id": str(att["worker_id"]),
                                    "model_id": str(resolved_model),
                                    "status": final_status.value,
                                    "valid": False,
                                    "converged": False,
                                    "error_code": err_lbl,
                                    "reason": f"Lane {final_status.value} ({err_lbl})",
                                }
                            plan_settlement = evaluate_plan_review_round(
                                review_mode="single",
                                single_lane_reason=single_lane_reason,
                                lanes=[single_lane_dict],
                                submitted_path=Path(str(cur_pr["submitted_path"])),
                                submitted_body_sha256=str(cur_pr["submitted_body_sha256"]),
                                submitted_has_marker=bool(cur_pr["submitted_has_marker"]),
                                turn_status=final_status,
                                plan_repo_root=str(cur_pr["plan_repo_root"]),
                                plan_part=int(cur_pr["plan_part"]),
                                submitted_part1_sha256=cur_pr.get("part1_sha256"),
                            )
                            if (
                                str(cur_pr.get("scheme") or "") == REVIEW_SCHEME_TRIPLE
                                and int(cur_pr["plan_part"]) == 1
                            ):
                                # A named model does not run the multi-lane forward/adversary review; its answer is a
                                # reference opinion only: not a pass, not a round (plan 4.7).
                                plan_settlement = PlanReviewSettlement(
                                    review_mode="single",
                                    single_lane_reason=single_lane_reason,
                                    status="advisory",
                                    converged=False,
                                    reason="点名单模型的参考意见，只作参考，不算通过、不占轮次",
                                    completed_body_sha256=plan_settlement.completed_body_sha256,
                                    completed_has_marker=plan_settlement.completed_has_marker,
                                    lanes=plan_settlement.lanes,
                                )
                            summary_obj["plan_review"] = plan_settlement.to_summary_dict()
                        elif pr_status in ("invalid_declaration", "plan_file_missing"):
                            pr_reason = str(cur_pr.get("reason") or pr_status)
                            summary_obj["plan_review"] = {
                                "status": pr_status,
                                "converged": False,
                                "reason": pr_reason,
                                "plan_repo_root": cur_pr.get("plan_repo_root"),
                                "plan_rel_path": cur_pr.get("plan_rel_path"),
                                "plan_part": int(cur_pr["plan_part"]),
                                "submitted_path": cur_pr.get("submitted_path"),
                                "review_mode": "single",
                                "single_lane_reason": single_lane_reason,
                            }
                            summary_obj["plan_review_notice"] = pr_reason
                    elif invalid_declaration_reason is not None:
                        summary_obj["plan_review"] = {
                            "status": "invalid_declaration",
                            "converged": False,
                            "reason": invalid_declaration_reason,
                            "review_mode": "single",
                            "single_lane_reason": single_lane_reason,
                        }
                        summary_obj["plan_review_notice"] = invalid_declaration_reason

                usage_tokens = extract_attempt_tokens(
                    str(att["driver"] or ""),
                    session_context,
                    parsed.raw_usage,
                )
                driver_name = str(att["driver"] or "")
                if any(x is not None for x in usage_tokens):
                    # Unified agy cross-turn baseline: earlier completed rounds AND earlier failed rounds
                    # whose tokens already landed as recorded/backfilled (see log_usage.agy_prior_baseline).
                    prior = self._agy_baseline(driver_name, task_id, turn_id)
                    if prior is not None:
                        u_in, u_cr, u_cw, u_out = usage_tokens
                        usage_tokens = (
                            max(0, (u_in or 0) - prior[0]),
                            max(0, (u_cr or 0) - prior[1]),
                            u_cw,
                            max(0, (u_out or 0) - prior[3]),
                        )
                    end_usage: dict[str, Any] = {
                        "usage_tokens": usage_tokens,
                        "log_path": str(stdout_log),
                        "token_status": TOKEN_STATUS_RECORDED,
                        "token_source": TOKEN_SOURCE_PARSE,
                    }
                else:
                    # Parse found no usage: full-log streaming fallback (backfilled), else unknown (never 0).
                    end_usage = self._scan_end_usage(task_id, turn_id, driver_name, stdout_log)

                won = self.db.cas_complete_attempt(
                    attempt_id,
                    status=final_status,
                    summary=summary_obj,
                    session_id=parsed.session_id,
                    cred_fingerprint=plan.expected_cred_fingerprint,
                    patch_sha256=patch_sha,
                    artifact_dir=art_dir_str,
                    worktree_path=str(wt_path) if wt_path else None,
                    error_code=final_err,
                    review_verdict=gate_verdict,
                    plan_review_settlement=plan_settlement,
                    **end_usage,
                )
                out_status = final_status.value if won else "superseded"
                _emit_finished(out_status)
                last_output = {
                    "task_id": task_id,
                    "turn_id": turn_id,
                    "attempt_id": attempt_id,
                    "status": out_status,
                    "summary": summary_obj,
                }
                attempt_id = None
            finally:
                _emit_finished("error")
                for cp in cred_paths_to_clean:
                    try:
                        Path(cp).unlink(missing_ok=True)
                    except OSError:
                        pass

        return last_output

    # --- Observability (`engine_status`) & Garbage Collection (`gc`) ---

    def engine_status(self, *, refresh: bool = False) -> dict[str, Any]:
        config, warnings = self.load_config()
        reaped = reap_stale_attempts(self.db, config, usage_collector=self._collect_attempt_usage_for_reap)
        refresh_info = self.refresh_quotas(config, role_name=None, force=refresh) if refresh else None

        now = time.time()
        with self.db.readonly() as conn:
            state = self.db.build_routing_state(conn, config, now)
            lease_errors = {
                r["account_id"]: r["last_error"]
                for r in conn.execute("SELECT account_id, last_error FROM probe_leases")
            }

        shared_scopes, unresolved_drivers = aggregate_planner_shared_scopes(config, state)
        subs = load_subscriptions_best_effort()
        r_eff = compute_review_effective_reserved(config, state, shared_scopes, unresolved_drivers, subs=subs)

        # Identify quota_keys whose enabled workers only participate in review (and optional
        # fallback-only work tiers), never in a normal primary work tier. On the status bar
        # their remaining quota renders in the deeper reserve shade while routing stays unchanged.
        review_qkeys: set[str] = set()
        normal_work_qkeys: set[str] = set()
        for pname, pool in config.pools.items():
            if pname == "planner":
                continue
            for tier in pool.tiers:
                for twid in tier.workers:
                    tw = config.workers.get(twid)
                    if tw is None:
                        continue
                    ta = config.accounts.get(tw.account)
                    td = config.drivers.get(ta.driver) if ta else None
                    if not (tw.enabled and ta and ta.enabled and td and td.enabled):
                        continue
                    if pname == "review":
                        review_qkeys.add(tw.quota_key)
                    elif not tier.announce_fallback:
                        normal_work_qkeys.add(tw.quota_key)
        review_reserved_only_qkeys = review_qkeys - normal_work_qkeys

        workers_out: list[dict[str, Any]] = []
        sample_role = next(iter(config.roles.keys()))
        for wid, wcfg in config.workers.items():
            acfg = config.accounts[wcfg.account]
            dcfg = config.drivers[acfg.driver]
            ainfo = state.account_info.get(acfg.account_id)
            scope_id = (
                make_quota_scope_id(acfg.driver, ainfo.subject_hash, wcfg.quota_bucket)
                if (ainfo and ainfo.subject_hash)
                else None
            )
            snap = state.snapshots.get(scope_id) if scope_id else None
            cd = state.cooldowns.get(scope_id) if scope_id else None
            eval_role = sample_role
            for rname, rcfg in config.roles.items():
                if rcfg.mode not in dcfg.capabilities:
                    continue
                if wcfg.roles_allowed is not None and rname not in wcfg.roles_allowed:
                    continue
                eval_role = rname
                break
            ev = _evaluate_worker_base(
                config, state, wid, eval_role, shared_scopes, unresolved_drivers,
                check_concurrency=True, subs=subs,
            )
            freshness = ev.freshness
            if snap is not None and freshness == Freshness.UNKNOWN:
                freshness = _snapshot_freshness(config, snap.observed_at, now)
            windows_out = {}
            if snap:
                for wn, wu in snap.windows.items():
                    windows_out[wn] = {
                        "used_pct": round(wu.used_pct, 2),
                        "resets_at": wu.resets_at,
                    }
            # Planner-reserve policy for the status bar: maximum effective reserve %
            # across every active window/method of this worker.
            b5, b7, lbud = resolve_worker_thresholds(config, wcfg)
            reserve_policy = resolve_dynamic_reserve_policy(acfg, wcfg.quota_bucket, wcfg)
            max_reserve_5h = resolve_dynamic_reserve_5h_pct(acfg, wcfg.quota_bucket, wcfg)
            fable_used = (
                _companion_fable_used_pct(acfg.driver, wcfg.quota_bucket, ainfo.subject_hash, state.snapshots, now)
                if (ainfo and ainfo.subject_hash)
                else None
            )
            reserve_pct = 0.0
            review_reserved_full = wcfg.quota_key in review_reserved_only_qkeys
            if review_reserved_full:
                reserve_pct = 100.0
            elif snap:
                reserves: list[float] = []
                wu7 = snap.windows.get("7d")
                if wu7 is not None:
                    reserves.append(
                        max(
                            0.0,
                            min(
                                100.0,
                                100.0
                                - effective_window_threshold(
                                    b5,
                                    b7,
                                    reserve_policy,
                                    "7d",
                                    wu7,
                                    now,
                                    fable_used_pct=fable_used,
                                    max_reserve_5h_pct=max_reserve_5h,
                                ),
                            ),
                        )
                    )
                wu5 = snap.windows.get("5h")
                if (
                    wu5 is not None
                    and acfg.driver != "minimax"
                    and (wu5.used_pct > 0.0 or (wu5.resets_at is not None and wu5.resets_at > now))
                ):
                    reserves.append(
                        max(
                            0.0,
                            min(
                                100.0,
                                100.0
                                - effective_window_threshold(
                                    b5,
                                    b7,
                                    reserve_policy,
                                    "5h",
                                    wu5,
                                    now,
                                    fable_used_pct=fable_used,
                                    max_reserve_5h_pct=max_reserve_5h,
                                ),
                            ),
                        )
                    )
                if reserves:
                    reserve_pct = max(reserves)
            bw = account_in_blackout(acfg, now)
            bw_reason = (
                (bw.reason or ("fail-closed" if bw.always_blocked else f"{bw.hours} {bw.tz}"))
                if bw is not None
                else None
            )
            # Window-less sentinel snapshot (driver without a cloud quota API): expose the local rolling
            # window spend that actually gates routing, so the status bar renders rem/budget.
            local_window_out: dict[str, int] | None = None
            if snap is not None and snap.source == LOCAL_WINDOW_ONLY_SOURCE:
                local_used = state.scope_local_recent_runs.get(scope_id, 0) + state.scope_inflight.get(scope_id, 0)
                local_window_out = {"used": local_used, "budget": lbud}
            worker_out: dict[str, Any] = {
                "worker_id": wid,
                "enabled": bool(wcfg.enabled and acfg.enabled and dcfg.enabled),
                "in_blackout": bw is not None,
                "blackout_reason": bw_reason,
                "account": acfg.account_id,
                "account_subject": ainfo.account_subject if ainfo else None,
                "driver": acfg.driver,
                "capabilities": [c.value for c in dcfg.capabilities],
                "model": wcfg.model,
                "effort": wcfg.effort,
                "quota_key": wcfg.quota_key,
                "quota_scope_id": scope_id,
                "quota_source": snap.source if snap else None,
                "quota_policy": {
                    "block_above_5h_pct": round(b5, 2),
                    "block_above_7d_pct": round(b7, 2),
                    "max_reserve_5h_pct": round(max_reserve_5h, 2) if max_reserve_5h is not None else None,
                    "review_reserved_full": review_reserved_full,
                    "reserve_7d": (
                        {
                            "per_hour_pct": round(reserve_policy[0], 4),
                            "per_day_pct": round(reserve_policy[1], 4),
                            "max_reserve_pct": round(reserve_policy[2], 4),
                        }
                        if reserve_policy is not None
                        else None
                    ),
                },
                "reserve_pct": round(reserve_pct, 2),
                "planner_shared": bool(acfg.is_planner_shared or (scope_id in shared_scopes)),
                "freshness": freshness.value,
                "observed_at": snap.observed_at if snap else None,
                "probe_seq": snap.probe_seq if snap else None,
                "windows": windows_out,
                "last_probe_error": lease_errors.get(acfg.account_id),
                "inflight": state.scope_inflight.get(scope_id, 0) if scope_id else 0,
                "unreconciled_ended": state.scope_unreconciled_ended.get(scope_id, 0) if scope_id else 0,
                "cooldown_until": cd.cooldown_until if (cd and now < cd.cooldown_until) else None,
                "eligible": ev.eligible,
                "reject_reason": ev.reason.value if ev.reason else None,
                "detail": ev.detail,
            }
            if local_window_out is not None:
                worker_out["local_window"] = local_window_out
            if snap is not None and snap.balance_amount is not None:
                worker_out["balance"] = {
                    "amount": round(float(snap.balance_amount), 2),
                    "currency": snap.balance_currency or "CNY",
                }
            workers_out.append(worker_out)

        # Display-only quotas (e.g. Claude Fable weekly cap): exposed for status bar
        # observability only and never registered as routable subagent workers/pools.
        display_quotas_out: list[dict[str, Any]] = []
        for aid, acfg in config.accounts.items():
            dcfg = config.drivers.get(acfg.driver)
            if not acfg.enabled or dcfg is None or not dcfg.enabled:
                continue
            adapter = self.registry.get(acfg.driver)
            extra_buckets = getattr(adapter, "display_only_buckets", frozenset()) if adapter else frozenset()
            if not extra_buckets:
                continue
            ainfo = state.account_info.get(aid)
            if not ainfo or not ainfo.subject_hash:
                continue
            for bucket in sorted(extra_buckets):
                scope_id = make_quota_scope_id(acfg.driver, ainfo.subject_hash, bucket)
                snap = state.snapshots.get(scope_id)
                if snap is None:
                    continue
                windows_out = {
                    wn: {"used_pct": round(wu.used_pct, 2), "resets_at": wu.resets_at}
                    for wn, wu in snap.windows.items()
                }
                display_quotas_out.append(
                    {
                        "account": aid,
                        "account_subject": ainfo.account_subject,
                        "driver": acfg.driver,
                        "bucket": bucket,
                        "quota_key": f"{aid}:{bucket}",
                        "quota_scope_id": scope_id,
                        "planner_shared": bool(acfg.is_planner_shared),
                        "display_only": True,
                        "freshness": _snapshot_freshness(config, snap.observed_at, now).value,
                        "observed_at": snap.observed_at,
                        "probe_seq": snap.probe_seq,
                        "windows": windows_out,
                        "last_probe_error": lease_errors.get(aid),
                    }
                )

        review_pool = config.pools.get("review")
        return {
            "config_generation": config.config_generation,
            "global_in_use": state.global_in_use,
            "global_max_concurrency": config.execution_defaults.global_max_concurrency,
            "review_guaranteed_slots_configured": review_pool.guaranteed_slots if review_pool else 0,
            "review_guaranteed_slots_effective": r_eff,
            "review_inflight": state.review_inflight,
            "reaped_attempts": reaped,
            "refresh_info": refresh_info,
            "warnings": warnings,
            "workers": workers_out,
            "display_quotas": display_quotas_out,
        }

    def _write_last_gc_at(self, ts: float) -> None:
        marker = self.state_dir / "last_gc_at"
        try:
            marker.write_text(f"{ts:.3f}\n", encoding="utf-8")
            os.utime(marker, (ts, ts))
        except OSError:
            pass

    def maybe_auto_gc(self, *, now: float | None = None) -> dict[str, Any] | None:
        """Run throttled GC at most once per ``auto_gc_interval_seconds`` across processes.

        Uses a non-blocking ``flock`` on ``gc.lock`` so concurrent ``agent-broker run``
        exits or a concurrent manual ``agent-broker gc`` never double-trigger GC.
        """
        config, _ = self.load_config()
        interval = config.execution_defaults.auto_gc_interval_seconds
        if interval <= 0:
            return None
        ts = time.time() if now is None else float(now)
        marker = self.state_dir / "last_gc_at"
        try:
            if marker.is_file() and (ts - marker.stat().st_mtime) < interval:
                return None
        except OSError:
            pass

        lock_path = self.state_dir / "gc.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as lf:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return None
            try:
                try:
                    if marker.is_file() and (ts - marker.stat().st_mtime) < interval:
                        return None
                except OSError:
                    pass
                res = self._gc_unlocked(config, ts)
                self._write_last_gc_at(ts)
                return res
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def gc(self, *, now: float | None = None) -> dict[str, Any]:
        """Two-phase GC serialized by ``gc.lock``: Phase A reap_stale_attempts, Phase B prune."""
        config, _ = self.load_config()
        ts = time.time() if now is None else float(now)
        lock_path = self.state_dir / "gc.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                res = self._gc_unlocked(config, ts)
                self._write_last_gc_at(ts)
                return res
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def _gc_unlocked(self, config: BrokerConfig, ts: float) -> dict[str, Any]:
        reaped = reap_stale_attempts(
            self.db, config, now=ts, usage_collector=self._collect_attempt_usage_for_reap
        )

        ed = config.execution_defaults
        log_cutoff = ts - (ed.log_retention_days * 86400)
        sess_cutoff = ts - (ed.session_retention_hours * 3600)
        wt_cutoff = ts - (ed.worktree_retention_hours * 3600)

        in_use_tasks: set[str] = set()
        protected_tasks: set[str] = set()
        task_meta: dict[str, tuple[str | None, str | None, float | None]] = {}
        with self.db.readonly() as conn:
            for r in conn.execute("SELECT task_id, repo_root, apply_status, mode, updated_at FROM tasks"):
                tid = r["task_id"]
                updated_at = float(r["updated_at"]) if r["updated_at"] is not None else None
                task_meta[tid] = (r["repo_root"], r["apply_status"], updated_at)
                # Protect active apply/conflict states unconditionally; protect unapplied write tasks within retention window.
                if r["mode"] == "write":
                    if r["apply_status"] in ("applying", "conflict_manual"):
                        in_use_tasks.add(tid)
                    elif r["apply_status"] == "none" and (updated_at is None or updated_at >= wt_cutoff):
                        protected_tasks.add(tid)
            for r in conn.execute(
                "SELECT DISTINCT task_id FROM attempts WHERE status IN ('starting','running','cancelling')"
            ):
                in_use_tasks.add(r["task_id"])
            for r in conn.execute("SELECT DISTINCT task_id FROM turns WHERE status = 'queued'"):
                in_use_tasks.add(r["task_id"])
            for r in conn.execute(
                "SELECT DISTINCT task_id FROM apply_journals WHERE status IN ('applying','conflict_manual')"
            ):
                in_use_tasks.add(r["task_id"])
            for r in conn.execute("SELECT DISTINCT source_task_id FROM reviews WHERE verdict = 'pending'"):
                in_use_tasks.add(r["source_task_id"])
        protected_tasks |= in_use_tasks

        pruned_logs = 0
        log_dir = self.state_dir / "logs"
        if log_dir.is_dir():
            for p in log_dir.iterdir():
                if not p.is_file():
                    continue
                tid = p.name.split("_t", 1)[0]
                if tid in protected_tasks:
                    continue
                try:
                    if p.stat().st_mtime < log_cutoff:
                        p.unlink(missing_ok=True)
                        pruned_logs += 1
                except OSError:
                    pass

        pruned_artifacts = 0
        art_root = self.state_dir / "artifacts"
        if art_root.is_dir():
            for d in art_root.iterdir():
                if not d.is_dir():
                    continue
                tid = d.name.split("_t", 1)[0]
                if tid in protected_tasks:
                    continue
                meta = task_meta.get(tid)
                if _effective_mtime(d, meta[2] if meta else None) < log_cutoff:
                    shutil.rmtree(d, ignore_errors=True)
                    pruned_artifacts += 1

        pruned_worktrees = 0
        pruned_wt_tids: list[str] = []
        wt_root = self.state_dir / "worktrees"
        if wt_root.is_dir():
            for d in wt_root.iterdir():
                if not d.is_dir():
                    continue
                tid = d.name
                # Never touch non-broker sibling directories placed alongside worktrees (e.g. build deps).
                if tid not in task_meta and not _MANAGED_TASK_DIR_RE.match(tid):
                    continue
                if tid in protected_tasks:
                    continue
                meta = task_meta.get(tid)
                repo_root = meta[0] if meta else None
                apply_status = meta[1] if meta else None
                updated_at = meta[2] if meta else None
                should_prune = (
                    apply_status in ("applied", "discarded")
                    or _effective_mtime(d, updated_at) < wt_cutoff
                )
                if should_prune:
                    _safe_remove_worktree_dir(repo_root, d)
                    pruned_worktrees += 1
                    if tid in task_meta:
                        pruned_wt_tids.append(tid)

        if pruned_wt_tids:
            with self.db.immediate() as conn:
                conn.executemany(
                    "UPDATE tasks SET worktree_path = NULL WHERE task_id = ?",
                    [(tid,) for tid in pruned_wt_tids],
                )

        pruned_sessions = 0
        pruned_sessions_cap = 0
        sess_root = self.state_dir / "task_sessions"
        if sess_root.is_dir():
            remaining_sessions: list[tuple[float, int, Path, bool]] = []
            for d in sess_root.iterdir():
                if not d.is_dir():
                    continue
                tid = d.name
                if tid not in task_meta and not _MANAGED_TASK_DIR_RE.match(tid):
                    continue
                meta = task_meta.get(tid)
                eff_mtime = _effective_mtime(d, meta[2] if meta else None)
                is_prot = tid in protected_tasks
                if not is_prot and eff_mtime < sess_cutoff:
                    shutil.rmtree(d, ignore_errors=True)
                    pruned_sessions += 1
                    continue
                if ed.max_sessions_mb > 0:
                    remaining_sessions.append((eff_mtime, _dir_size_bytes(d), d, is_prot))

            if ed.max_sessions_mb > 0 and remaining_sessions:
                cap_bytes = ed.max_sessions_mb * 1024 * 1024
                total_bytes = sum(sz for _, sz, _, _ in remaining_sessions)
                if total_bytes > cap_bytes:
                    evictable = sorted(
                        (item for item in remaining_sessions if not item[3]),
                        key=lambda x: x[0],
                    )
                    for _, sz, d, _ in evictable:
                        if total_bytes <= cap_bytes:
                            break
                        shutil.rmtree(d, ignore_errors=True)
                        total_bytes -= sz
                        pruned_sessions_cap += 1

        pruned_worktrees_low_disk = 0
        low_disk_evicted_task_id: str | None = None
        if ed.min_free_disk_gb > 0 and wt_root.is_dir():
            free_bytes = _free_disk_bytes(wt_root)
            min_free_bytes = ed.min_free_disk_gb * (1024 ** 3)
            if free_bytes is not None and free_bytes <= min_free_bytes:
                low_disk_candidates: list[tuple[float, str, str | None, Path]] = []
                for d in wt_root.iterdir():
                    if not d.is_dir():
                        continue
                    tid = d.name
                    if tid not in task_meta and not _MANAGED_TASK_DIR_RE.match(tid):
                        continue
                    if tid in in_use_tasks:
                        continue
                    meta = task_meta.get(tid)
                    repo_root = meta[0] if meta else None
                    updated_at = meta[2] if meta else None
                    low_disk_candidates.append((_effective_mtime(d, updated_at), tid, repo_root, d))
                if low_disk_candidates:
                    low_disk_candidates.sort(key=lambda x: (x[0], x[1]))
                    _, evict_tid, evict_repo_root, evict_dir = low_disk_candidates[0]
                    _safe_remove_worktree_dir(evict_repo_root, evict_dir)
                    pruned_worktrees += 1
                    pruned_worktrees_low_disk = 1
                    low_disk_evicted_task_id = evict_tid
                    if evict_tid in task_meta:
                        with self.db.immediate() as conn:
                            conn.execute(
                                "UPDATE tasks SET worktree_path = NULL WHERE task_id = ?",
                                (evict_tid,),
                            )

        pruned_plan_inputs = 0
        plan_inputs_root = self.state_dir / "plan_inputs"
        if plan_inputs_root.is_dir():
            grouped: dict[tuple[Any, ...], list[tuple[Path, dict[str, Any]]]] = {}
            for d in plan_inputs_root.iterdir():
                if not d.is_dir():
                    continue
                if plan_inputs_root not in d.parents:
                    continue
                manifest: dict[str, Any] = {}
                try:
                    manifest = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    manifest = {}
                key = (
                    str(manifest.get("plan_repo_root") or ""),
                    str(manifest.get("plan_rel_path") or ""),
                    int(manifest.get("plan_part") or 0),
                )
                grouped.setdefault(key, []).append((d, manifest))

            def _copy_ts(item: tuple[Path, dict[str, Any]]) -> float:
                d, manifest = item
                try:
                    return float(manifest.get("created_at") or 0.0)
                except (TypeError, ValueError):
                    return 0.0

            for items in grouped.values():
                ordered = sorted(items, key=_copy_ts)
                keep: set[Path] = set()
                if ordered:
                    # The newest copy of this plan and part is always kept.
                    keep.add(ordered[-1][0])
                complete = [item for item in ordered if item[1].get("complete")]
                if complete:
                    # The last round that completed multi-lane forward/adversary review is always kept.
                    keep.add(complete[-1][0])
                for d, _manifest in ordered:
                    if d in keep:
                        continue
                    try:
                        if _effective_mtime(d, None) < log_cutoff:
                            shutil.rmtree(d, ignore_errors=True)
                            pruned_plan_inputs += 1
                    except OSError:
                        pass

        return {
            "reaped_attempts": reaped,
            "pruned_plan_inputs": pruned_plan_inputs,
            "pruned_logs": pruned_logs,
            "pruned_artifacts": pruned_artifacts,
            "pruned_sessions": pruned_sessions,
            "pruned_sessions_cap": pruned_sessions_cap,
            "pruned_worktrees": pruned_worktrees,
            "pruned_worktrees_low_disk": pruned_worktrees_low_disk,
            "low_disk_evicted_task_id": low_disk_evicted_task_id,
            "protected_tasks_count": len(protected_tasks),
        }
