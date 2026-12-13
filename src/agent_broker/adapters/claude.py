"""Claude Code (`claude` 2.1.330) CLI adapter locked to STAGE0_CONTRACT.md."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import time
from typing import Any

from agent_broker.adapters.base import (
    LaunchPlan,
    ParsedTurnResult,
    build_isolated_env,
    classify_common_error,
    classify_error_message,
    parse_review_verdict_from_text,
    run_probe_subprocess,
    safe_int,
)
from agent_broker.models import (
    AccountConfig,
    DriverConfig,
    ErrorCode,
    ProbeResult,
    QuotaSnapshot,
    RoleMode,
    WindowUsage,
    WorkerConfig,
    is_model_forbidden,
)
from agent_broker.proc import compute_cred_fingerprint
from agent_broker.ro_sandbox import (
    RO_READONLY_SYSTEM_PROMPT,
    prepare_ro_sandbox,
    wrap_cmd_seatbelt,
)


def _parse_iso_ts(val: str | float | int | None) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    try:
        return datetime.fromisoformat(str(val).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _claude_config_dir(account: AccountConfig) -> Path:
    if account.auth_isolation.mode == "isolated" and "CLAUDE_CONFIG_DIR" in account.auth_isolation.env:
        return Path(os.path.expanduser(account.auth_isolation.env["CLAUDE_CONFIG_DIR"])).resolve()
    return (Path.home() / ".claude").resolve()


def _claude_json_source(account: AccountConfig, cfg_dir: Path) -> Path:
    in_cfg = cfg_dir / ".claude.json"
    if in_cfg.is_file():
        return in_cfg
    return (Path.home() / ".claude.json").resolve()


def _read_passive_quota_cache(account: AccountConfig, started: float) -> QuotaSnapshot | None:
    if not account.passive_quota_cache:
        return None
    pcache = Path(os.path.expanduser(account.passive_quota_cache))
    if not pcache.is_file():
        return None
    try:
        cdata = json.loads(pcache.read_text(encoding="utf-8"))
        cts = float(cdata.get("ts", 0))
        rlim = cdata.get("rate_limits", {})
        if (time.time() - cts) <= 120 and "seven_day" in rlim:
            windows: dict[str, WindowUsage] = {
                "7d": WindowUsage(
                    window="7d",
                    used_pct=float(rlim["seven_day"]["used_percentage"]),
                    resets_at=_parse_iso_ts(rlim["seven_day"].get("resets_at")),
                    required=True,
                )
            }
            if "five_hour" in rlim and rlim["five_hour"].get("used_percentage") is not None:
                windows["5h"] = WindowUsage(
                    window="5h",
                    used_pct=float(rlim["five_hour"]["used_percentage"]),
                    resets_at=_parse_iso_ts(rlim["five_hour"].get("resets_at")),
                    required=False,
                )
            else:
                windows["5h"] = WindowUsage(window="5h", used_pct=0.0, resets_at=None, required=False)
            return QuotaSnapshot(
                quota_scope_id="",
                driver="claude",
                bucket="default",
                windows=windows,
                ordinary_usage_allowed=True,
                probe_started_at=started,
                observed_at=cts,
                source="passive_cache",
            )
    except Exception:
        return None
    return None


class ClaudeAdapter:
    driver_id = "claude"
    declared_buckets = frozenset({"default"})
    # Probed & displayed in status bar only — never bindable to any subagent worker/pool.
    display_only_buckets = frozenset({"fable"})

    def probe_quota(
        self,
        driver: DriverConfig,
        account: AccountConfig,
        timeout_s: float,
    ) -> ProbeResult:
        cfg_dir = _claude_config_dir(account)
        cred_file = cfg_dir / ".credentials.json"
        if cred_file.is_file():
            # Fingerprint only .credentials.json, not mutable runtime state in .claude.json.
            fp = compute_cred_fingerprint([cred_file])
        elif account.auth_isolation.mode == "default":
            # In default mode, let `claude` authenticate natively without pre-gating on file paths.
            fp = compute_cred_fingerprint([])
        else:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=None,
                cred_fingerprint=None,
                snapshots_by_bucket={},
                error_code=ErrorCode.AUTH_ERROR,
                error_detail=f"Missing Claude credentials at {cred_file}",
            )
        # In default mode, do NOT override CLAUDE_CONFIG_DIR so Claude reads ~/.claude.json alongside ~/.claude/.credentials.json.
        pinned_ov = {"CLAUDE_CONFIG_DIR": str(cfg_dir)} if account.auth_isolation.mode == "isolated" else None
        env = build_isolated_env(
            account,
            pinned_overrides=pinned_ov,
            worker_mode=False,
        )

        started = time.time()
        # 1. Verify subject via `claude auth status`
        rc_a, out_a, err_a = run_probe_subprocess([driver.binary, "auth", "status"], env=env, timeout_s=min(timeout_s, 5.0))
        if rc_a != 0:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=None,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.AUTH_ERROR,
                error_detail=f"claude auth status failed rc={rc_a}: {err_a[:200]}",
            )
        try:
            auth_data = json.loads(out_a)
        except Exception as exc:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=None,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.PROTOCOL_ERROR,
                error_detail=f"Invalid claude auth status JSON: {exc}",
            )
        if not auth_data.get("loggedIn"):
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=None,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.AUTH_ERROR,
                error_detail="Claude account not logged in",
            )
        email = auth_data.get("email") or ""
        org_id = auth_data.get("orgId") or ""
        subject = f"{email}:{org_id}".strip(":") or None
        if not subject:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=None,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.AUTH_ERROR,
                error_detail="Missing email/orgId in claude auth status (ensure .claude.json present)",
            )

        # 2. Active 0-token CLI probe: claude -p --safe-mode --no-session-persistence --output-format stream-json --verbose "/usage"
        # Runs before passive cache so scoped weekly limits (e.g. Fable) are captured; passive cache acts as fallback on error.
        rc_u, out_u, err_u = run_probe_subprocess(
            [
                driver.binary,
                "-p",
                "--safe-mode",
                "--no-session-persistence",
                "--output-format",
                "stream-json",
                "--verbose",
                "/usage",
            ],
            env=env,
            timeout_s=timeout_s,
        )
        now = time.time()
        if rc_u != 0:
            passive_snap = _read_passive_quota_cache(account, started)
            if passive_snap is not None:
                return ProbeResult(
                    account_id=account.account_id,
                    driver=self.driver_id,
                    account_subject=subject,
                    cred_fingerprint=fp,
                    snapshots_by_bucket={"default": passive_snap},
                )
            code = ErrorCode.TIMEOUT if "PROBE_TIMEOUT" in err_u else ErrorCode.PROTOCOL_ERROR
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=subject,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=code,
                error_detail=f"claude /usage failed rc={rc_u}: {err_u[:300]}",
            )

        limits_list: list[dict[str, Any]] = []
        for line in out_u.splitlines():
            if "usage_report" not in line:
                continue
            try:
                ev = json.loads(line)
                rl = ev.get("usage_report", {}).get("rate_limits", {})
                if isinstance(rl.get("limits"), list):
                    limits_list = rl["limits"]
                    break
            except Exception:
                continue

        windows: dict[str, WindowUsage] = {}
        fable_window: WindowUsage | None = None
        for item in limits_list:
            kind = str(item.get("kind", "")).lower()
            grp = str(item.get("group", "")).lower()
            pct = item.get("percent")
            if pct is None:
                continue
            scope = item.get("scope")
            if kind == "weekly_all" or (grp == "weekly" and scope is None):
                windows["7d"] = WindowUsage(
                    window="7d",
                    used_pct=float(pct),
                    resets_at=_parse_iso_ts(item.get("resets_at")),
                    required=True,
                )
            elif "five_hour" in kind or grp in ("five_hour", "5h", "session"):
                windows["5h"] = WindowUsage(
                    window="5h",
                    used_pct=float(pct),
                    resets_at=_parse_iso_ts(item.get("resets_at")),
                    required=False,
                )
            elif grp == "weekly" and isinstance(scope, dict):
                model_info = scope.get("model")
                model_name = ""
                if isinstance(model_info, dict):
                    model_name = str(
                        model_info.get("display_name") or model_info.get("name") or model_info.get("id") or ""
                    )
                elif isinstance(model_info, str):
                    model_name = model_info
                if "fable" in model_name.lower():
                    fable_window = WindowUsage(
                        window="7d",
                        used_pct=float(pct),
                        resets_at=_parse_iso_ts(item.get("resets_at")),
                        required=True,
                    )

        if "7d" not in windows:
            passive_snap = _read_passive_quota_cache(account, started)
            if passive_snap is not None:
                return ProbeResult(
                    account_id=account.account_id,
                    driver=self.driver_id,
                    account_subject=subject,
                    cred_fingerprint=fp,
                    snapshots_by_bucket={"default": passive_snap},
                )
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=subject,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.PROTOCOL_ERROR,
                error_detail="Missing required weekly_all window in claude /usage output",
            )
        if "5h" not in windows:
            # Optional unactivated 5h window defaults to 0% (§4.1.1)
            windows["5h"] = WindowUsage(window="5h", used_pct=0.0, resets_at=None, required=False)

        snapshots_by_bucket: dict[str, QuotaSnapshot] = {
            "default": QuotaSnapshot(
                quota_scope_id="",
                driver=self.driver_id,
                bucket="default",
                windows=windows,
                ordinary_usage_allowed=True,
                probe_started_at=started,
                observed_at=now,
                source="cli_probe",
            )
        }
        if fable_window is not None:
            snapshots_by_bucket["fable"] = QuotaSnapshot(
                quota_scope_id="",
                driver=self.driver_id,
                bucket="fable",
                windows={"7d": fable_window},
                ordinary_usage_allowed=True,
                probe_started_at=started,
                observed_at=now,
                source="cli_probe",
            )

        return ProbeResult(
            account_id=account.account_id,
            driver=self.driver_id,
            account_subject=subject,
            cred_fingerprint=fp,
            snapshots_by_bucket=snapshots_by_bucket,
        )

    def prepare_pinned_execution(
        self,
        driver: DriverConfig,
        account: AccountConfig,
        worker: WorkerConfig,
        role_mode: RoleMode,
        workdir: Path,
        prompt: str,
        attempt_id: str,
        pin_dir: Path,
        *,
        session_id: str | None = None,
        repo_root: Path | None = None,
    ) -> LaunchPlan:
        _ = repo_root
        src_cfg = _claude_config_dir(account)
        src_cred = src_cfg / ".credentials.json"
        src_cjson = _claude_json_source(account, src_cfg)
        src_keychains = Path.home() / "Library" / "Keychains"
        use_macos_keychain = account.auth_isolation.mode == "default" and src_keychains.is_dir()

        pin_dir.mkdir(parents=True, exist_ok=True)
        cred_paths: list[Path] = []
        if use_macos_keychain:
            # On macOS, Claude Code stores its live auto-refreshed OAuth token in
            # macOS Keychain (`Claude Code-credentials`); ~/.claude/.credentials.json
            # may be a stale/revoked leftover file. Keep HOME isolated in pin_dir and
            # leave CLAUDE_CONFIG_DIR unset so Claude reads Keychain natively while
            # isolating session state under pin_dir/.claude/projects.
            pin_lib = pin_dir / "Library"
            pin_lib.mkdir(parents=True, exist_ok=True)
            dst_kc = pin_lib / "Keychains"
            if not dst_kc.exists() and not dst_kc.is_symlink():
                os.symlink(src_keychains, dst_kc)
            (pin_dir / ".claude" / "projects").mkdir(parents=True, exist_ok=True)
            pinned_overrides: dict[str, str] = {"HOME": str(pin_dir)}
        else:
            dst_cred = pin_dir / ".credentials.json"
            if dst_cred.exists() or dst_cred.is_symlink():
                dst_cred.unlink()
            shutil.copy2(src_cred, dst_cred)
            os.chmod(dst_cred, 0o400)
            cred_paths = [dst_cred]
            (pin_dir / "projects").mkdir(parents=True, exist_ok=True)
            pinned_overrides = {"CLAUDE_CONFIG_DIR": str(pin_dir), "HOME": str(pin_dir)}

        if src_cjson.is_file():
            dst_cjson = pin_dir / ".claude.json"
            if dst_cjson.exists() or dst_cjson.is_symlink():
                dst_cjson.unlink()
            shutil.copy2(src_cjson, dst_cjson)
            os.chmod(dst_cjson, 0o600)

        # Pin only .credentials.json (empty list for macOS Keychain): Claude Code
        # atomically rewrites .claude.json on every startup, which must not trip
        # post-run auth_identity_mismatch.
        fp = compute_cred_fingerprint(cred_paths)
        # Expose user's ~/.ssh inside isolated HOME so non-interactive ssh/nucsync works.
        src_ssh = Path.home() / ".ssh"
        dst_ssh = pin_dir / ".ssh"
        if src_ssh.is_dir() and not dst_ssh.exists() and not dst_ssh.is_symlink():
            os.symlink(src_ssh, dst_ssh)

        # 只读沙箱 + 防误推护栏：任何一环失败都返回 (None, {})，退回原无 Bash 只读模式
        ro_spec, ro_env = (None, {})
        if role_mode == RoleMode.READ_ONLY:
            ro_spec, ro_env = prepare_ro_sandbox(
                pin_dir=pin_dir,
                workdir=workdir,
                account_env=account.auth_isolation.env,
            )

        if role_mode == RoleMode.READ_ONLY and ro_spec is not None:
            tool_args = [
                "--tools",
                "Read,Glob,Grep,Bash",
                "--disallowedTools",
                "Agent,Task,Write,Edit,NotebookEdit",
                "--append-system-prompt",
                RO_READONLY_SYSTEM_PROMPT,
                "--dangerously-skip-permissions",
            ]
        elif role_mode == RoleMode.READ_ONLY:
            tool_args = [
                "--tools",
                "Read,Glob,Grep",
                "--disallowedTools",
                "Agent,Task,Write,Edit,Bash,NotebookEdit",
                "--dangerously-skip-permissions",
            ]
        else:
            tool_args = [
                "--tools",
                "Read,Glob,Grep,Edit,Write,Bash",
                "--disallowedTools",
                "Agent,Task,EnterWorktree,ExitWorktree,CronCreate,ScheduleWakeup",
                "--dangerously-skip-permissions",
            ]

        cmd = [
            driver.binary,
            "-p",
            "--model",
            worker.model,
            "--strict-mcp-config",
            "--safe-mode",
            *tool_args,
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        if session_id:
            cmd.extend(["--resume", session_id])
        if worker.effort:
            cmd.extend(["--effort", worker.effort])
        cmd.extend(driver.default_args)
        cmd.append(prompt)

        if ro_spec is not None and ro_spec.backend == "seatbelt":
            cmd = wrap_cmd_seatbelt(cmd, ro_spec.seatbelt_profile or "")

        pinned_overrides.update(ro_env)
        env = build_isolated_env(
            account,
            pinned_overrides=pinned_overrides,
            attempt_id=attempt_id,
            worker_mode=True,
        )
        return LaunchPlan(
            cmd=cmd,
            cwd=str(workdir),
            env=env,
            cred_paths=[str(p) for p in cred_paths],
            expected_cred_fingerprint=fp,
            pinned_dir=str(pin_dir),
            ro_sandbox=ro_spec.to_gate_dict() if ro_spec else None,
        )

    def parse_turn_output(
        self,
        stdout_text: str,
        stderr_text: str,
        exit_code: int,
        expected_model: str,
        extra_forbidden: tuple[str, ...] = (),
        *,
        is_code_review: bool = False,
        allow_fable: bool = False,
    ) -> ParsedTurnResult:
        sid: str | None = None
        resolved_model: str | None = None
        result_text = ""
        is_error = False
        model_usage_keys: list[str] = []
        raw_usage: dict[str, Any] = {}
        last_msg_usage: dict[str, Any] = {}
        context_window: int | None = None
        num_steps: int | None = None

        for line in stdout_text.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("type") == "system" and ev.get("subtype") == "init":
                sid = ev.get("session_id") or sid
                resolved_model = ev.get("model") or resolved_model
            elif ev.get("type") == "assistant":
                msg = ev.get("message") or {}
                u_msg = msg.get("usage") if isinstance(msg, dict) else None
                if isinstance(u_msg, dict) and u_msg:
                    msg_ctx = (
                        (safe_int(u_msg.get("input_tokens")) or 0)
                        + (safe_int(u_msg.get("cache_read_input_tokens")) or 0)
                        + (safe_int(u_msg.get("cache_creation_input_tokens")) or 0)
                    )
                    if msg_ctx > 0:
                        last_msg_usage = u_msg
            elif ev.get("type") == "result":
                sid = ev.get("session_id") or sid
                is_error = bool(ev.get("is_error"))
                result_text = str(ev.get("result", ""))
                mu = ev.get("modelUsage") or {}
                if isinstance(mu, dict):
                    model_usage_keys = list(mu.keys())
                    for m_info in mu.values():
                        if isinstance(m_info, dict):
                            cw = safe_int(m_info.get("contextWindow"))
                            if cw is not None:
                                context_window = cw
                                break
                u = ev.get("usage")
                raw_usage = u if isinstance(u, dict) else {}
                num_steps = safe_int(ev.get("num_turns"))

        context_stats: dict[str, Any] = {}
        iter_usage: dict[str, Any] = {}
        iters = raw_usage.get("iterations") if isinstance(raw_usage, dict) else None
        if isinstance(iters, list) and iters and isinstance(iters[-1], dict):
            iter_usage = iters[-1]
        latest_u = iter_usage or last_msg_usage
        if latest_u:
            latest_ctx = (
                (safe_int(latest_u.get("input_tokens")) or 0)
                + (safe_int(latest_u.get("cache_read_input_tokens")) or 0)
                + (safe_int(latest_u.get("cache_creation_input_tokens")) or 0)
            )
            if latest_ctx > 0:
                context_stats["latest_context_tokens"] = latest_ctx
        if context_window:
            context_stats["context_window"] = context_window
        if raw_usage:
            v_in = safe_int(raw_usage.get("input_tokens"))
            if v_in is not None:
                context_stats["turn_input_tokens"] = v_in
            v_cache = safe_int(raw_usage.get("cache_read_input_tokens"))
            if v_cache is not None:
                context_stats["turn_cache_read_tokens"] = v_cache
            v_cwrite = safe_int(raw_usage.get("cache_creation_input_tokens"))
            if v_cwrite is not None:
                context_stats["turn_cache_write_tokens"] = v_cwrite
            v_out = safe_int(raw_usage.get("output_tokens"))
            if v_out is not None:
                context_stats["turn_output_tokens"] = v_out
        if num_steps is not None:
            context_stats["turn_steps"] = num_steps

        # Strict anti-Fable check on BOTH init.model AND every modelUsage key (bypassed ONLY for role="planner")!
        for m in [resolved_model, *model_usage_keys]:
            if m and is_model_forbidden(m, extra_forbidden, allow_fable=allow_fable):
                return ParsedTurnResult(
                    ok=False,
                    summary_text=f"SAFETY VIOLATION: forbidden model used ({m})",
                    session_id=None,
                    resolved_model=m,
                    error_code=ErrorCode.SAFETY_VIOLATION,
                )

        err_code, retry_after = classify_common_error(exit_code, stderr_text, stdout_text)
        if err_code is None and is_error:
            err_code, retry_after = classify_error_message(f"{stderr_text}\n{result_text}")
        if err_code is not None or is_error:
            return ParsedTurnResult(
                ok=False,
                summary_text=(result_text or stderr_text or stdout_text)[:2000],
                session_id=sid,
                resolved_model=resolved_model,
                error_code=err_code or ErrorCode.TASK_FAILED,
                retry_after_ts=retry_after,
                raw_usage=raw_usage,
                context_stats=context_stats,
            )

        verdict = parse_review_verdict_from_text(result_text) if is_code_review else None
        if is_code_review and verdict is None:
            return ParsedTurnResult(
                ok=False,
                summary_text=result_text[:2000],
                session_id=sid,
                resolved_model=resolved_model,
                error_code=ErrorCode.PROTOCOL_ERROR,
                review_verdict=None,
                raw_usage=raw_usage,
                context_stats=context_stats,
            )

        return ParsedTurnResult(
            ok=True,
            summary_text=result_text.strip()[:4000],
            session_id=sid,
            resolved_model=resolved_model,
            review_verdict=verdict,
            raw_usage=raw_usage,
            context_stats=context_stats,
            final_reply_text=result_text if result_text.strip() else None,
        )
