"""Antigravity (`agy` 1.5.14) CLI adapter locked to STAGE0_CONTRACT.md."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import tempfile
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
    RO_AGY_PLAN_ALLOWS_COMMAND,
    RO_READONLY_SYSTEM_PROMPT,
    prepare_ro_sandbox,
    wrap_cmd_seatbelt,
)


def _parse_iso_ts(val: str | None) -> float | None:
    if not val:
        return None
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _account_home_dir(account: AccountConfig) -> Path:
    if account.auth_isolation.mode == "isolated" and "HOME" in account.auth_isolation.env:
        return Path(os.path.expanduser(account.auth_isolation.env["HOME"])).resolve()
    return Path.home().resolve()


def _oauth_token_path(home_dir: Path) -> Path:
    return home_dir / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"


def _keychains_dir(home_dir: Path) -> Path:
    return home_dir / "Library" / "Keychains"


def _atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    """写临时文件 + fsync + os.replace：每轮重建的固定文件绝不留下半截内容。"""
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


class AgyAdapter:
    driver_id = "agy"
    declared_buckets = frozenset({"gemini", "3p", "argon"})

    def probe_quota(
        self,
        driver: DriverConfig,
        account: AccountConfig,
        timeout_s: float,
    ) -> ProbeResult:
        home_dir = _account_home_dir(account)
        token_path = _oauth_token_path(home_dir)
        if token_path.is_file():
            fp = compute_cred_fingerprint([token_path])
        elif account.auth_isolation.mode == "default":
            # In default mode, never pre-gate on internal CLI credential storage paths:
            # let `agy` authenticate natively (file, macOS Keychain, or future backends).
            fp = compute_cred_fingerprint([])
        else:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=None,
                cred_fingerprint=None,
                snapshots_by_bucket={},
                error_code=ErrorCode.AUTH_ERROR,
                error_detail=f"Missing agy oauth token at {token_path}",
            )
        env = build_isolated_env(account, pinned_overrides={"HOME": str(home_dir)}, worker_mode=False)

        with tempfile.TemporaryDirectory(prefix="broker_agy_probe_") as tmp:
            log_file = Path(tmp) / "agy_probe.log"
            started = time.time()
            rc, out, err = run_probe_subprocess(
                [driver.binary, "--log-file", str(log_file), "--output-format", "json", "-p=/usage"],
                env=env,
                timeout_s=timeout_s,
            )
            now = time.time()
            email: str | None = None
            if log_file.is_file():
                log_text = log_file.read_text(errors="replace")
                m = re.search(r"applyAuthResult:\s*email=([^\s,]+)", log_text)
                if not m:
                    m = re.search(r"authenticated successfully as\s+([^\s,]+)", log_text)
                if m:
                    email = m.group(1).strip()

        if rc != 0:
            code = ErrorCode.TIMEOUT if "PROBE_TIMEOUT" in err else ErrorCode.AUTH_ERROR
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=email,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=code,
                error_detail=f"agy /usage failed rc={rc}: {err[:300]}",
            )

        try:
            payload = json.loads(out)
            groups = payload.get("command", {}).get("data", {}).get("groups", [])
        except Exception as exc:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=email,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.PROTOCOL_ERROR,
                error_detail=f"agy /usage invalid JSON: {exc}",
            )

        if not email:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=None,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.AUTH_ERROR,
                error_detail="Could not extract email subject from agy log",
            )

        snapshots: dict[str, QuotaSnapshot] = {}
        group_to_bucket = {
            "gemini models": "gemini",
            "claude and gpt models": "3p",
            "gemini 4 argon": "argon",
        }
        for grp in groups:
            gname = str(grp.get("name", "")).strip().lower()
            bkey = group_to_bucket.get(gname)
            if not bkey:
                if "argon" in gname:
                    bkey = "argon"
                elif "claude" in gname or "gpt" in gname or "3p" in gname:
                    bkey = "3p"
                elif "gemini" in gname:
                    bkey = "gemini"
            if not bkey:
                continue
            windows: dict[str, WindowUsage] = {}
            for b in grp.get("buckets", []):
                wraw = str(b.get("window", "")).lower()
                wname = "5h" if wraw == "5h" else "7d" if wraw == "weekly" else None
                if not wname:
                    continue
                rem = float(b.get("remaining_fraction", 0.0))
                used_pct = max(0.0, min(100.0, (1.0 - rem) * 100.0))
                windows[wname] = WindowUsage(
                    window=wname,
                    used_pct=used_pct,
                    resets_at=_parse_iso_ts(b.get("reset_time")),
                    required=True,
                )
            if windows:
                snapshots[bkey] = QuotaSnapshot(
                    quota_scope_id="",
                    driver=self.driver_id,
                    bucket=bkey,
                    windows=windows,
                    ordinary_usage_allowed=True,
                    probe_started_at=started,
                    observed_at=now,
                    source="cli_probe",
                )

        return ProbeResult(
            account_id=account.account_id,
            driver=self.driver_id,
            account_subject=email,
            cred_fingerprint=fp,
            snapshots_by_bucket=snapshots,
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
        src_home = _account_home_dir(account)
        src_cli = src_home / ".gemini" / "antigravity-cli"
        src_tok = _oauth_token_path(src_home)

        pin_cli = pin_dir / ".gemini" / "antigravity-cli"
        pin_cfg = pin_dir / ".gemini" / "config"
        pin_cli.mkdir(parents=True, exist_ok=True)
        pin_cfg.mkdir(parents=True, exist_ok=True)

        # Pin credentials inside pin_dir:
        # 1) Legacy / isolated file token -> immutable 0400 copy.
        # 2) agy >= 1.5.18 macOS Keychain (`keyringAuth`) in default mode -> symlink ~/Library/Keychains
        #    so task session state & hooks stay isolated in pin_dir while keyringAuth can read Keychain.
        dst_tok = pin_cli / "antigravity-oauth-token"
        cred_paths: list[str] = []
        if src_tok.is_file():
            if dst_tok.exists() or dst_tok.is_symlink():
                dst_tok.unlink()
            shutil.copy2(src_tok, dst_tok)
            os.chmod(dst_tok, 0o400)
            cred_paths = [str(dst_tok)]
            fp = compute_cred_fingerprint([dst_tok])
        elif account.auth_isolation.mode == "default" and _keychains_dir(src_home).is_dir():
            pin_lib = pin_dir / "Library"
            pin_lib.mkdir(parents=True, exist_ok=True)
            dst_kc = pin_lib / "Keychains"
            if not dst_kc.exists() and not dst_kc.is_symlink():
                os.symlink(_keychains_dir(src_home), dst_kc)
            fp = compute_cred_fingerprint([])
        else:
            raise FileNotFoundError(f"Missing agy oauth token at {src_tok}")

        # Install Stage 0 verified PreToolUse hook denying nested delegation
        deny_script = pin_cfg / "deny_subagent.sh"
        _atomic_write_text(
            deny_script,
            '#!/bin/sh\nprintf \'{"decision":"deny","reason":"Nested delegation disabled in agent-broker worker"}\'\n',
            mode=0o755,
        )
        hooks_cfg: dict[str, Any] = {
            "broker-no-nest": {
                "PreToolUse": [
                    {
                        "matcher": "invoke_subagent|define_subagent|run_workflow|swarm",
                        # `/bin/sh <script>`, not `<script>`: a direct script exec leaks kernel memory on macOS
                        # (see issues/2026-11-28-macos-asp-script-exec-kernel-leak.md).
                        "hooks": [
                            {"type": "command", "command": f"/bin/sh {shlex.quote(str(deny_script))}", "timeout": 5}
                        ],
                    }
                ]
            }
        }
        hook_script = Path(__file__).resolve().parent.parent / "principle_hook.py"
        if hook_script.is_file():
            worker_cache = pin_dir / ".cache" / "principle-reminder"
            cmd_parts = [
                shlex.quote(sys.executable),
                shlex.quote(str(hook_script)),
                "agy-worker",
                "--cache-dir",
                shlex.quote(str(worker_cache)),
            ]
            if repo_root is not None:
                cmd_parts.extend(["--repo-root", shlex.quote(str(repo_root))])
            hooks_cfg["broker-principle-reminder"] = {
                "PreInvocation": [
                    {
                        "type": "command",
                        "command": " ".join(cmd_parts),
                        "timeout": 5,
                    }
                ]
            }
        _atomic_write_text(pin_cfg / "hooks.json", json.dumps(hooks_cfg))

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

        extra_dir_args: list[str] = []
        if role_mode == RoleMode.READ_ONLY and ro_spec is not None:
            # S0 实测：--mode plan 下放开 command 仍跑不了命令 -> 只读沙箱可用时走 --mode auto（分支 B）
            mode_args = [
                "--mode",
                "plan" if RO_AGY_PLAN_ALLOWS_COMMAND else "auto",
                "--dangerously-skip-permissions",
            ]
            settings_obj = {
                "toolPermission": "always-proceed",
                "enableTerminalSandbox": False,   # 保持关闭：避免与内核只读沙箱双重嵌套
                "allowNonWorkspaceAccess": True,
                "permissions": {
                    "allow": ["read_file(*)", "command(*)"],
                    "deny": ["write_file(*)", "mcp(*)"],
                },
            }
            if len(pin_dir.parents) >= 3:
                artifacts_dir = pin_dir.parents[2] / "artifacts"
                if artifacts_dir.is_dir():
                    extra_dir_args = ["--add-dir", str(artifacts_dir)]
        elif role_mode == RoleMode.READ_ONLY:
            mode_args = ["--mode", "plan", "--dangerously-skip-permissions"]
            settings_obj = {
                "toolPermission": "always-proceed",
                "enableTerminalSandbox": False,
                "allowNonWorkspaceAccess": True,
                "permissions": {
                    "allow": ["read_file(*)"],
                    "deny": ["write_file(*)", "command(*)", "mcp(*)"],
                },
            }
            if len(pin_dir.parents) >= 3:
                artifacts_dir = pin_dir.parents[2] / "artifacts"
                if artifacts_dir.is_dir():
                    extra_dir_args = ["--add-dir", str(artifacts_dir)]
        else:
            mode_args = ["--mode", "auto", "--dangerously-skip-permissions"]
            settings_obj = {
                "toolPermission": "always-proceed",
                "enableTerminalSandbox": False,
                "allowNonWorkspaceAccess": True,
                "permissions": {
                    "deny": ["mcp(*)"]
                },
            }

        cmd = [
            driver.binary,
            *mode_args,
            *extra_dir_args,
            "--model",
            worker.model,
            "--settings",
            json.dumps(settings_obj),
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
        ]
        if session_id:
            cmd.extend(["--conversation", session_id])
        if worker.effort:
            cmd.extend(["--effort", worker.effort])
        cmd.extend(driver.default_args)
        # Stage 0: attach prompt directly to -p=...（agy 无 system prompt 参数，只读规则前置到 prompt）
        if ro_spec is not None:
            cmd.append(f"-p={RO_READONLY_SYSTEM_PROMPT}\n\n{prompt}")
        else:
            cmd.append(f"-p={prompt}")

        if ro_spec is not None and ro_spec.backend == "seatbelt":
            cmd = wrap_cmd_seatbelt(cmd, ro_spec.seatbelt_profile or "")

        pinned_overrides: dict[str, str] = {"HOME": str(pin_dir)}
        env_interval = os.environ.get("PRINCIPLE_REMINDER_INTERVAL")
        if env_interval is not None and "PRINCIPLE_REMINDER_INTERVAL" not in account.auth_isolation.env:
            pinned_overrides["PRINCIPLE_REMINDER_INTERVAL"] = env_interval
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
            cred_paths=cred_paths,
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
        conv_id: str | None = None
        resolved_model: str | None = None
        response_text = ""
        error_text = ""
        status_str = ""
        raw_usage: dict[str, Any] = {}
        last_step_usage: dict[str, Any] = {}
        step_response_chunks: dict[int, list[str]] = {}
        single_json_response: str | None = None
        session_num_turns: int | None = None
        session_duration_s: int | None = None

        for line in stdout_text.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("event") == "init":
                conv_id = ev.get("conversation_id") or conv_id
                resolved_model = ev.get("init", {}).get("model") or resolved_model
            elif ev.get("event") == "step_update":
                su = ev.get("step_update") or {}
                if isinstance(su, dict):
                    if isinstance(su.get("usage"), dict) and su["usage"]:
                        last_step_usage = su["usage"]
                    td = su.get("text_delta")
                    si = safe_int(su.get("step_index"))
                    if su.get("step_type") == "agent_response" and si is not None and isinstance(td, str) and td:
                        step_response_chunks.setdefault(si, []).append(td)
            elif ev.get("event") == "result":
                res = ev.get("result", {})
                conv_id = res.get("conversation_id") or conv_id
                status_str = str(res.get("status", ""))
                response_text = str(res.get("response", ""))
                error_text = str(res.get("error", "") or "")
                u = res.get("usage")
                raw_usage = u if isinstance(u, dict) else {}
                session_num_turns = safe_int(res.get("num_turns"))
                session_duration_s = safe_int(res.get("duration_seconds"))
            elif "conversation_id" in ev and "response" in ev:
                # Single json envelope fallback
                conv_id = ev.get("conversation_id") or conv_id
                status_str = str(ev.get("status", ""))
                response_text = str(ev.get("response", ""))
                single_json_response = response_text
                error_text = str(ev.get("error", "") or "")
                u = ev.get("usage")
                raw_usage = u if isinstance(u, dict) else {}

        # Prefer the final agent_response step text over result.response, which concatenates
        # all intermediate progress/waiting lines and can push opening handoff advice past truncation.
        raw_full_response = response_text
        final_reply_text: str | None = None
        if step_response_chunks:
            last_step_raw = "".join(step_response_chunks[max(step_response_chunks)])
            last_step_text = last_step_raw.strip()
            if last_step_text:
                response_text = last_step_text
                final_reply_text = last_step_raw
        elif single_json_response is not None and single_json_response.strip():
            final_reply_text = single_json_response

        context_stats: dict[str, Any] = {}
        if last_step_usage:
            step_in = safe_int(last_step_usage.get("input_tokens")) or 0
            step_cache = safe_int(last_step_usage.get("cache_read_tokens")) or 0
            if step_in + step_cache > 0:
                context_stats["latest_context_tokens"] = step_in + step_cache
        if raw_usage:
            v_in = safe_int(raw_usage.get("input_tokens"))
            if v_in is not None:
                context_stats["session_input_tokens"] = v_in
            v_cache = safe_int(raw_usage.get("cache_read_tokens"))
            if v_cache is not None:
                context_stats["session_cache_read_tokens"] = v_cache
            v_out = safe_int(raw_usage.get("output_tokens"))
            if v_out is not None:
                context_stats["session_output_tokens"] = v_out
        if session_num_turns is not None:
            context_stats["session_turns"] = session_num_turns
        if session_duration_s is not None:
            context_stats["session_duration_seconds"] = session_duration_s

        if resolved_model and is_model_forbidden(resolved_model, extra_forbidden):
            return ParsedTurnResult(
                ok=False,
                summary_text=f"Forbidden model executed: {resolved_model}",
                session_id=None,
                resolved_model=resolved_model,
                error_code=ErrorCode.SAFETY_VIOLATION,
            )

        err_code, retry_after = classify_common_error(exit_code, stderr_text, stdout_text)
        is_err_status = bool(status_str and status_str.upper() != "SUCCESS")
        if err_code in (None, ErrorCode.TASK_FAILED, ErrorCode.PERMISSION_ERROR) and (
            is_err_status or error_text.strip()
        ):
            # Restrict PERMISSION_ERROR -> AUTH_ERROR override to structured diagnostics (stderr + result.error)
            # so a number like "line 401" in partial model response text never masks a real permission error.
            diag_text = (
                f"{stderr_text}\n{error_text}"
                if err_code == ErrorCode.PERMISSION_ERROR
                else f"{stderr_text}\n{error_text}\n{response_text}"
            )
            specific_code, specific_retry = classify_error_message(diag_text)
            if specific_code == ErrorCode.AUTH_ERROR or (
                specific_code is not None and err_code in (None, ErrorCode.TASK_FAILED)
            ):
                err_code, retry_after = specific_code, specific_retry
        if err_code is not None or is_err_status:
            agy_err_lines: list[str] = []
            other_err_lines: list[str] = []
            for ln in stderr_text.splitlines():
                stripped = ln.strip()
                if stripped.startswith("AGY_ERROR:"):
                    agy_err_lines.append(stripped)
                elif stripped.startswith(("error:", "ERROR:")):
                    other_err_lines.append(stripped)
            # Prioritize structured AGY_ERROR diagnostics before generic error lines so truncation never hides them.
            err_header_parts = [*agy_err_lines, *other_err_lines]
            if not err_header_parts and error_text.strip():
                err_header_parts.append(error_text.strip())
            if err_header_parts and response_text.strip():
                summary = "\n".join(err_header_parts) + "\n\n" + response_text.strip()
            elif err_header_parts:
                summary = "\n".join(err_header_parts)
            else:
                summary = response_text or stderr_text or stdout_text
            return ParsedTurnResult(
                ok=False,
                summary_text=summary[:2000],
                session_id=conv_id,
                resolved_model=resolved_model,
                error_code=err_code or ErrorCode.TASK_FAILED,
                retry_after_ts=retry_after,
                raw_usage=raw_usage,
                context_stats=context_stats,
            )

        verdict = (
            (parse_review_verdict_from_text(response_text) or parse_review_verdict_from_text(raw_full_response))
            if is_code_review
            else None
        )
        if is_code_review and verdict is None:
            return ParsedTurnResult(
                ok=False,
                summary_text=response_text[:2000],
                session_id=conv_id,
                resolved_model=resolved_model,
                error_code=ErrorCode.PROTOCOL_ERROR,
                review_verdict=None,
                raw_usage=raw_usage,
                context_stats=context_stats,
            )

        return ParsedTurnResult(
            ok=True,
            summary_text=response_text.strip()[:4000],
            session_id=conv_id,
            resolved_model=resolved_model,
            review_verdict=verdict,
            raw_usage=raw_usage,
            context_stats=context_stats,
            final_reply_text=final_reply_text,
        )
