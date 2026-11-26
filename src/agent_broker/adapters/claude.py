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


class ClaudeAdapter:
    driver_id = "claude"
    declared_buckets = frozenset({"default"})

    def probe_quota(
        self,
        driver: DriverConfig,
        account: AccountConfig,
        timeout_s: float,
    ) -> ProbeResult:
        cfg_dir = _claude_config_dir(account)
        cred_file = cfg_dir / ".credentials.json"
        if not cred_file.is_file():
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=None,
                cred_fingerprint=None,
                snapshots_by_bucket={},
                error_code=ErrorCode.AUTH_ERROR,
                error_detail=f"Missing Claude credentials at {cred_file}",
            )
        # Fingerprint only .credentials.json, not mutable runtime state in .claude.json.
        fp = compute_cred_fingerprint([cred_file])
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

        # 2. Check verified per-account passive_quota_cache if fresh & has required seven_day
        if account.passive_quota_cache:
            pcache = Path(os.path.expanduser(account.passive_quota_cache))
            if pcache.is_file():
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
                        return ProbeResult(
                            account_id=account.account_id,
                            driver=self.driver_id,
                            account_subject=subject,
                            cred_fingerprint=fp,
                            snapshots_by_bucket={
                                "default": QuotaSnapshot(
                                    quota_scope_id="",
                                    driver=self.driver_id,
                                    bucket="default",
                                    windows=windows,
                                    ordinary_usage_allowed=True,
                                    probe_started_at=started,
                                    observed_at=cts,
                                    source="passive_cache",
                                )
                            },
                        )
                except Exception:
                    pass

        # 3. Active 0-token CLI probe: claude -p --safe-mode --no-session-persistence --output-format stream-json --verbose "/usage"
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

        windows = {}
        for item in limits_list:
            kind = str(item.get("kind", "")).lower()
            grp = str(item.get("group", "")).lower()
            pct = item.get("percent")
            if pct is None:
                continue
            if kind == "weekly_all" or (grp == "weekly" and item.get("scope") is None):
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

        if "7d" not in windows:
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

        return ProbeResult(
            account_id=account.account_id,
            driver=self.driver_id,
            account_subject=subject,
            cred_fingerprint=fp,
            snapshots_by_bucket={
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
            },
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
    ) -> LaunchPlan:
        src_cfg = _claude_config_dir(account)
        src_cred = src_cfg / ".credentials.json"
        src_cjson = _claude_json_source(account, src_cfg)

        pin_dir.mkdir(parents=True, exist_ok=True)
        dst_cred = pin_dir / ".credentials.json"
        if dst_cred.exists() or dst_cred.is_symlink():
            dst_cred.unlink()
        shutil.copy2(src_cred, dst_cred)
        os.chmod(dst_cred, 0o400)
        cred_paths = [dst_cred]

        if src_cjson.is_file():
            dst_cjson = pin_dir / ".claude.json"
            if dst_cjson.exists() or dst_cjson.is_symlink():
                dst_cjson.unlink()
            shutil.copy2(src_cjson, dst_cjson)
            os.chmod(dst_cjson, 0o600)

        # Pin only .credentials.json: Claude Code atomically rewrites .claude.json on
        # every startup (numStartups, statsig cache, projects), which must not trip
        # post-run auth_identity_mismatch.
        fp = compute_cred_fingerprint(cred_paths)
        (pin_dir / "projects").mkdir(parents=True, exist_ok=True)
        # Expose user's ~/.ssh inside isolated HOME so non-interactive ssh/nucsync works.
        src_ssh = Path.home() / ".ssh"
        dst_ssh = pin_dir / ".ssh"
        if src_ssh.is_dir() and not dst_ssh.exists() and not dst_ssh.is_symlink():
            os.symlink(src_ssh, dst_ssh)

        if role_mode == RoleMode.READ_ONLY:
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

        env = build_isolated_env(
            account,
            pinned_overrides={"CLAUDE_CONFIG_DIR": str(pin_dir), "HOME": str(pin_dir)},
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
    ) -> ParsedTurnResult:
        sid: str | None = None
        resolved_model: str | None = None
        result_text = ""
        is_error = False
        model_usage_keys: list[str] = []
        raw_usage: dict[str, Any] = {}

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
            elif ev.get("type") == "result":
                sid = ev.get("session_id") or sid
                is_error = bool(ev.get("is_error"))
                result_text = str(ev.get("result", ""))
                mu = ev.get("modelUsage") or {}
                if isinstance(mu, dict):
                    model_usage_keys = list(mu.keys())
                raw_usage = ev.get("usage", {}) or {}

        # Strict anti-Fable check on BOTH init.model AND every modelUsage key!
        for m in [resolved_model, *model_usage_keys]:
            if m and is_model_forbidden(m, extra_forbidden):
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
            )

        return ParsedTurnResult(
            ok=True,
            summary_text=result_text.strip()[:4000],
            session_id=sid,
            resolved_model=resolved_model,
            review_verdict=verdict,
            raw_usage=raw_usage,
        )
