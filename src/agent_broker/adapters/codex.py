"""OpenAI Codex (`codex` 0.171.0) CLI adapter locked to STAGE0_CONTRACT.md."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time
from typing import Any

from agent_broker.adapters.base import (
    LaunchPlan,
    ParsedTurnResult,
    build_isolated_env,
    classify_common_error,
    classify_error_message,
    parse_review_verdict_from_text,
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


def _inside_git_repo(workdir: Path) -> bool:
    """Whether the working directory sits inside a git repository.

    The codex CLI refuses to start outside a git repository unless
    --skip-git-repo-check is given; the plan review of a plan that lives outside
    a repository needs that flag.
    """
    try:
        current = Path(workdir).resolve()
    except OSError:
        return True
    for candidate in [current, *current.parents]:
        try:
            if (candidate / ".git").exists():
                return True
        except OSError:
            continue
    return False


def _codex_home_dir(account: AccountConfig) -> Path:
    if account.auth_isolation.mode == "isolated" and "CODEX_HOME" in account.auth_isolation.env:
        return Path(os.path.expanduser(account.auth_isolation.env["CODEX_HOME"])).resolve()
    return (Path.home() / ".codex").resolve()


class CodexAdapter:
    driver_id = "codex"
    declared_buckets = frozenset({"default"})

    def probe_quota(
        self,
        driver: DriverConfig,
        account: AccountConfig,
        timeout_s: float,
    ) -> ProbeResult:
        codex_home = _codex_home_dir(account)
        auth_file = codex_home / "auth.json"
        if auth_file.is_file():
            fp = compute_cred_fingerprint([auth_file])
        elif account.auth_isolation.mode == "default":
            # In default mode, let `codex` authenticate natively without pre-gating on auth.json path.
            fp = compute_cred_fingerprint([])
        else:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=None,
                cred_fingerprint=None,
                snapshots_by_bucket={},
                error_code=ErrorCode.AUTH_ERROR,
                error_detail=f"Missing Codex auth.json at {auth_file}",
            )
        env = build_isolated_env(
            account,
            pinned_overrides={"CODEX_HOME": str(codex_home)},
            worker_mode=False,
        )

        started = time.time()
        p = subprocess.Popen(
            [driver.binary, "app-server", "--stdio"],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        resp_msg: dict[str, Any] | None = None
        err_detail = ""
        try:
            assert p.stdin is not None and p.stdout is not None
            p.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"clientInfo": {"name": "agent-broker", "version": "0.1.0"}},
                    }
                )
                + "\n"
            )
            p.stdin.flush()
            deadline = time.monotonic() + timeout_s
            init_ok = False
            while time.monotonic() < deadline:
                line = p.stdout.readline()
                if not line:
                    break
                msg = json.loads(line)
                if msg.get("id") == 1:
                    init_ok = True
                    break
            if init_ok:
                p.stdin.write(
                    json.dumps(
                        {"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}}
                    )
                    + "\n"
                )
                p.stdin.flush()
                while time.monotonic() < deadline:
                    line = p.stdout.readline()
                    if not line:
                        break
                    msg = json.loads(line)
                    if msg.get("id") == 2:
                        resp_msg = msg
                        break
        except Exception as exc:
            err_detail = str(exc)
        finally:
            try:
                os.killpg(os.getpgid(p.pid), signal.SIGTERM)
                p.wait(timeout=2)
            except Exception:
                try:
                    os.killpg(os.getpgid(p.pid), signal.SIGKILL)
                except OSError:
                    pass
                p.wait()

        now = time.time()
        if resp_msg is None:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=None,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.TIMEOUT if not err_detail else ErrorCode.PROTOCOL_ERROR,
                error_detail=err_detail or "codex app-server probe timed out",
            )
        if "error" in resp_msg:
            emsg = str(resp_msg["error"].get("message", ""))
            code = (
                ErrorCode.AUTH_ERROR
                if ("401" in emsg or "authentication required" in emsg.lower() or "unauthorized" in emsg.lower())
                else ErrorCode.PROTOCOL_ERROR
            )
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=None,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=code,
                error_detail=emsg[:300],
            )

        res = resp_msg.get("result", {})
        account_id_subj = res.get("accountId")
        if not account_id_subj:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=None,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.AUTH_ERROR,
                error_detail="codex app-server did not return accountId",
            )

        rl = res.get("rateLimits", {})
        ordinary_allowed = bool(res.get("ordinaryUsageAllowed", True))
        windows: dict[str, WindowUsage] = {}
        primary = rl.get("primary")
        secondary = rl.get("secondary")
        if isinstance(primary, dict) and primary.get("usedPercent") is not None:
            windows["5h"] = WindowUsage(
                window="5h",
                used_pct=float(primary["usedPercent"]),
                resets_at=float(primary["resetsAt"]) if primary.get("resetsAt") is not None else None,
                required=True,
            )
        if isinstance(secondary, dict) and secondary.get("usedPercent") is not None:
            windows["7d"] = WindowUsage(
                window="7d",
                used_pct=float(secondary["usedPercent"]),
                resets_at=float(secondary["resetsAt"]) if secondary.get("resetsAt") is not None else None,
                required=True,
            )
        if "5h" not in windows or "7d" not in windows:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=str(account_id_subj),
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.PROTOCOL_ERROR,
                error_detail="Missing primary/secondary windows in codex rateLimits",
            )

        return ProbeResult(
            account_id=account.account_id,
            driver=self.driver_id,
            account_subject=str(account_id_subj),
            cred_fingerprint=fp,
            snapshots_by_bucket={
                "default": QuotaSnapshot(
                    quota_scope_id="",
                    driver=self.driver_id,
                    bucket="default",
                    windows=windows,
                    ordinary_usage_allowed=ordinary_allowed,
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
        repo_root: Path | None = None,
    ) -> LaunchPlan:
        _ = repo_root
        src_home = _codex_home_dir(account)
        src_auth = src_home / "auth.json"
        pin_dir.mkdir(parents=True, exist_ok=True)
        dst_auth = pin_dir / "auth.json"
        if dst_auth.exists() or dst_auth.is_symlink():
            dst_auth.unlink()
        shutil.copy2(src_auth, dst_auth)
        os.chmod(dst_auth, 0o400)
        fp = compute_cred_fingerprint([dst_auth])

        # Symlink read-only models_cache.json if present; keep sessions/state_5.sqlite isolated inside task_sessions
        src_mc = src_home / "models_cache.json"
        dst_mc = pin_dir / "models_cache.json"
        if src_mc.exists() and not dst_mc.exists() and not dst_mc.is_symlink():
            os.symlink(src_mc, dst_mc)

        if role_mode == RoleMode.READ_ONLY:
            # codex-cli >= 0.177 rejects the removed `-c sandbox_permissions=...` key;
            # read-only sandbox mode alone already enforces read-only isolation.
            perm_args_resume = ["-c", 'sandbox_mode="read-only"']
            perm_args_fresh = ["-s", "read-only"]
        else:
            perm_args_resume = ["--dangerously-bypass-approvals-and-sandbox"]
            perm_args_fresh = ["--dangerously-bypass-approvals-and-sandbox"]

        effort_args = ["-c", f'model_reasoning_effort="{worker.effort}"'] if worker.effort else []
        # Outside a git repository codex needs this flag, for a new session and for a
        # resumed one alike.
        git_args = [] if _inside_git_repo(workdir) else ["--skip-git-repo-check"]
        if session_id:
            cmd = [
                driver.binary,
                "exec",
                "resume",
                session_id,
                *perm_args_resume,
                *git_args,
                "--ignore-user-config",
                "-m",
                worker.model,
                *effort_args,
                "--json",
                *driver.default_args,
                prompt,
            ]
        else:
            cmd = [
                driver.binary,
                "exec",
                "-C",
                str(workdir),
                *perm_args_fresh,
                *git_args,
                "--ignore-user-config",
                "-m",
                worker.model,
                *effort_args,
                "--json",
                *driver.default_args,
                prompt,
            ]

        env = build_isolated_env(
            account,
            pinned_overrides={"CODEX_HOME": str(pin_dir)},
            attempt_id=attempt_id,
            worker_mode=True,
        )
        return LaunchPlan(
            cmd=cmd,
            cwd=str(workdir),
            env=env,
            cred_paths=[str(dst_auth)],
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
        allow_fable: bool = False,
    ) -> ParsedTurnResult:
        thread_id: str | None = None
        messages: list[str] = []
        raw_usage: dict[str, Any] = {}
        turn_failed_msg = ""
        # Count request "batches": consecutive item.started events (parallel tool
        # calls) form one step; reasoning items are excluded. ``open_started`` pairs
        # completions with prior starts so only truly unpaired completions (e.g. a
        # final agent_message) add a step.
        turn_steps = 0
        in_started_batch = False
        open_started = 0

        for line in stdout_text.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            etype = ev.get("type")
            if etype == "thread.started":
                thread_id = ev.get("thread_id") or thread_id
            elif etype == "item.started":
                item = ev.get("item")
                item = item if isinstance(item, dict) else {}
                if item.get("type") != "reasoning":
                    if not in_started_batch:
                        turn_steps += 1
                        in_started_batch = True
                    open_started += 1
            elif etype == "item.completed":
                item = ev.get("item")
                item = item if isinstance(item, dict) else {}
                if item.get("type") != "reasoning":
                    if open_started > 0:
                        open_started -= 1
                    else:
                        # Unpaired completed event (e.g. agent_message) is its own step.
                        turn_steps += 1
                    in_started_batch = False
                if item.get("type") == "agent_message" and item.get("text"):
                    messages.append(str(item["text"]))
            elif etype == "turn.completed":
                u = ev.get("usage")
                raw_usage = u if isinstance(u, dict) else {}
            elif etype in ("turn.failed", "error"):
                turn_failed_msg = str(ev.get("error") or ev.get("message") or ev)

        context_stats: dict[str, Any] = {}
        if raw_usage:
            v_in = safe_int(raw_usage.get("input_tokens"))
            if v_in is not None:
                context_stats["turn_input_tokens"] = v_in
            v_cache = safe_int(raw_usage.get("cached_input_tokens"))
            if v_cache is not None:
                context_stats["turn_cached_input_tokens"] = v_cache
            v_out = safe_int(raw_usage.get("output_tokens"))
            if v_out is not None:
                context_stats["turn_output_tokens"] = v_out
            v_reason = safe_int(raw_usage.get("reasoning_output_tokens"))
            if v_reason is not None:
                context_stats["turn_reasoning_output_tokens"] = v_reason
        if turn_steps > 0:
            context_stats["turn_steps"] = turn_steps

        if is_model_forbidden(expected_model, extra_forbidden):
            return ParsedTurnResult(
                ok=False,
                summary_text=f"Forbidden model: {expected_model}",
                session_id=None,
                resolved_model=expected_model,
                error_code=ErrorCode.SAFETY_VIOLATION,
            )

        final_text = "\n\n".join(messages).strip()
        err_code, retry_after = classify_common_error(exit_code, stderr_text, stdout_text)
        if err_code is None and turn_failed_msg:
            err_code, retry_after = classify_error_message(f"{stderr_text}\n{turn_failed_msg}")
        if err_code is not None or turn_failed_msg:
            return ParsedTurnResult(
                ok=False,
                summary_text=(turn_failed_msg or final_text or stderr_text)[:2000],
                session_id=thread_id,
                resolved_model=expected_model,
                error_code=err_code or ErrorCode.TASK_FAILED,
                retry_after_ts=retry_after,
                raw_usage=raw_usage,
                context_stats=context_stats,
            )

        verdict = parse_review_verdict_from_text(final_text) if is_code_review else None
        if is_code_review and verdict is None:
            return ParsedTurnResult(
                ok=False,
                summary_text=final_text[:2000],
                session_id=thread_id,
                resolved_model=expected_model,
                error_code=ErrorCode.PROTOCOL_ERROR,
                review_verdict=None,
                raw_usage=raw_usage,
                context_stats=context_stats,
            )

        last_nonempty_msg = next((m for m in reversed(messages) if m.strip()), None)
        return ParsedTurnResult(
            ok=True,
            summary_text=final_text[:4000],
            session_id=thread_id,
            resolved_model=expected_model,
            review_verdict=verdict,
            raw_usage=raw_usage,
            context_stats=context_stats,
            final_reply_text=last_nonempty_msg,
        )
