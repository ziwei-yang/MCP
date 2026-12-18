"""MiniMax (Anthropic-compatible) CLI adapter.

Executes MiniMax (e.g. ``MiniMax-M4``, ``MiniMax-M2.7``, ``MiniMax-M2.5``)
through the local ``claude`` CLI binary inside a completely isolated ``pin_dir``
(own ``HOME`` and ``CLAUDE_CONFIG_DIR``, never touching ``~/.claude`` or macOS
Keychain) so it can NEVER interfere with native ``claude_acc01`` credentials,
session state, or quota.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from agent_broker.adapters.base import (
    LaunchPlan,
    ParsedTurnResult,
    build_isolated_env,
    classify_common_error,
    classify_error_message,
    parse_review_verdict_from_text,
    safe_int,
)
from agent_broker.adapters.claude import ClaudeAdapter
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


DEFAULT_MINIMAX_BASE_URL = "https://api.minimaxi.com/anthropic"
DEFAULT_MINIMAX_REMAINS_URL_CN = "https://www.minimaxi.com/v1/api/openplatform/coding_plan/remains"
DEFAULT_MINIMAX_REMAINS_URL_INTL = "https://www.minimax.io/v1/api/openplatform/coding_plan/remains"
DEFAULT_MINIMAX_CONFIG_DIR = Path("~/.config/agent-broker/minimax_acc01")


def _minimax_config_dir(account: AccountConfig) -> Path:
    if account.auth_isolation.mode == "isolated" and "MINIMAX_CONFIG_DIR" in account.auth_isolation.env:
        return Path(os.path.expanduser(account.auth_isolation.env["MINIMAX_CONFIG_DIR"])).resolve()
    return DEFAULT_MINIMAX_CONFIG_DIR.expanduser().resolve()


def _minimax_base_url(account: AccountConfig, cfg_dir: Path) -> str:
    env_url = account.auth_isolation.env.get("MINIMAX_BASE_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    url_file = cfg_dir / "base_url"
    if url_file.is_file():
        try:
            raw = url_file.read_text(encoding="utf-8").strip()
            if raw:
                return raw.rstrip("/")
        except OSError:
            pass
    return DEFAULT_MINIMAX_BASE_URL


def _minimax_remains_url(account: AccountConfig, base_url: str) -> str:
    override = account.auth_isolation.env.get("MINIMAX_REMAINS_URL", "").strip()
    if override:
        return override
    host = (urlparse(base_url).netloc or "").lower()
    if "minimax.io" in host:
        return DEFAULT_MINIMAX_REMAINS_URL_INTL
    return DEFAULT_MINIMAX_REMAINS_URL_CN


def _read_minimax_api_key(cfg_dir: Path) -> tuple[Path, str]:
    key_path = cfg_dir / "api_key"
    if not key_path.is_file():
        raise FileNotFoundError(
            f"Missing MiniMax API key file at {key_path} "
            "(create it with chmod 600 containing your MiniMax Coding/Token Plan or API key)"
        )
    key = key_path.read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError(f"MiniMax API key file {key_path} is empty")
    return key_path, key


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _parse_ts(val: Any, *, now: float) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        ts = float(val)
        if ts <= 0:
            return None
        if ts > 1e12:
            return ts / 1000.0
        # Small positive durations (e.g. remains_time in seconds or ms <= 30 days)
        if ts < 1e9:
            # Heuristic: remains_time from MiniMax is typically in milliseconds (e.g. 18000000 for 5h)
            sec = ts / 1000.0 if ts > 30 * 86400 else ts
            return now + sec
        return ts
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return _parse_ts(float(s), now=now)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _used_pct_from_remaining(total: float | None, remaining: float | None) -> float | None:
    if total is None or remaining is None or total <= 0:
        return None
    used = total - remaining
    return min(100.0, max(0.0, (used / total) * 100.0))


def parse_minimax_remains_payload(
    payload: dict[str, Any],
    *,
    now: float | None = None,
) -> dict[str, WindowUsage]:
    """Parse MiniMax ``coding_plan/remains`` / ``token_plan/remains`` JSON.

    IMPORTANT: MiniMax's ``current_interval_usage_count`` and
    ``current_weekly_usage_count`` report **remaining** quota, NOT consumed
    quota. We convert them via ``used_pct = (total - remaining) / total * 100``.
    """
    ts_now = time.time() if now is None else float(now)
    raw_items = payload.get("model_remains")
    if isinstance(raw_items, dict):
        items = [raw_items]
    elif isinstance(raw_items, list):
        items = [x for x in raw_items if isinstance(x, dict)]
    else:
        items = []

    if not items:
        return {}

    # Prefer general / text / coding model entry if multiple modalities appear
    chosen: dict[str, Any] = items[0]
    for it in items:
        mname = str(it.get("model_name") or it.get("model") or "").lower()
        if mname == "general" or "minimax-m" in mname or "m4" in mname or "m2" in mname or "text" in mname:
            chosen = it
            break

    windows: dict[str, WindowUsage] = {}

    # 1. 5h interval window: prefer new Token Plan `current_interval_remaining_percent`,
    #    falling back to legacy count ratio (`current_interval_usage_count` = remaining).
    int_rem_pct = _to_float(chosen.get("current_interval_remaining_percent"))
    if int_rem_pct is not None:
        pct_5h: float | None = min(100.0, max(0.0, 100.0 - int_rem_pct))
    else:
        int_total = _to_float(chosen.get("current_interval_total_count"))
        int_rem = _to_float(
            chosen.get("current_interval_remaining_count")
            if chosen.get("current_interval_remaining_count") is not None
            else chosen.get("current_interval_usage_count")
        )
        pct_5h = _used_pct_from_remaining(int_total, int_rem)
    reset_5h = _parse_ts(chosen.get("end_time"), now=ts_now) or _parse_ts(chosen.get("remains_time"), now=ts_now)
    # Only pass resets_at for 5h when usage > 0 (or non-rolling active window); when M4 has no 5h limit
    # and reports remaining=100% with start_time==now, avoid showing a phantom 5H100% pill.
    if pct_5h is not None:
        start_5h = _parse_ts(chosen.get("start_time"), now=ts_now)
        rolling_unstarted = pct_5h <= 0.0 and start_5h is not None and abs(start_5h - ts_now) <= 5.0
        windows["5h"] = WindowUsage(
            window="5h",
            used_pct=pct_5h,
            resets_at=None if rolling_unstarted else reset_5h,
            required=False,
        )

    # 2. 7d weekly window: prefer new Token Plan `current_weekly_remaining_percent`,
    #    falling back to legacy count ratio (`current_weekly_usage_count` = remaining).
    wk_rem_pct = _to_float(chosen.get("current_weekly_remaining_percent"))
    if wk_rem_pct is not None:
        pct_7d: float | None = min(100.0, max(0.0, 100.0 - wk_rem_pct))
    else:
        wk_total = _to_float(chosen.get("current_weekly_total_count"))
        wk_rem = _to_float(
            chosen.get("current_weekly_remaining_count")
            if chosen.get("current_weekly_remaining_count") is not None
            else chosen.get("current_weekly_usage_count")
        )
        pct_7d = _used_pct_from_remaining(wk_total, wk_rem)
    reset_7d = _parse_ts(chosen.get("weekly_end_time"), now=ts_now) or _parse_ts(
        chosen.get("weekly_remains_time"), now=ts_now
    )
    if pct_7d is not None:
        windows["7d"] = WindowUsage(window="7d", used_pct=pct_7d, resets_at=reset_7d, required=True)

    # Fallback: if only 5h interval is present (e.g. Go tier), mirror it into required 7d
    if "7d" not in windows and "5h" in windows:
        w5 = windows["5h"]
        windows["7d"] = WindowUsage(window="7d", used_pct=w5.used_pct, resets_at=w5.resets_at, required=True)
    elif "7d" in windows and "5h" not in windows:
        windows["5h"] = WindowUsage(window="5h", used_pct=0.0, resets_at=None, required=False)

    return windows


def _is_mcode_binary(binary: str) -> bool:
    return Path(binary).name.lower() in ("mcode", "mcode.exe")


def _looks_like_mcode_stdout(stdout_text: str) -> bool:
    for line in stdout_text.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        et = ev.get("type")
        if et in ("exec.started", "exec.completed", "exec.failed", "session.started", "session.resumed"):
            return True
        if "schemaVersion" in ev and "runId" in ev:
            return True
    return False


def _parse_mcode_output(
    stdout_text: str,
    stderr_text: str,
    exit_code: int,
    expected_model: str,
    extra_forbidden: tuple[str, ...] = (),
    *,
    is_code_review: bool = False,
) -> ParsedTurnResult:
    session_id: str | None = None
    resolved_model: str | None = None
    output_text = ""
    last_agent_msg = ""
    status_str = ""
    error_text = ""
    raw_usage: dict[str, Any] = {}
    tool_calls = 0
    agent_msgs = 0

    for line in stdout_text.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("sessionId"):
            session_id = str(ev["sessionId"])
        et = ev.get("type")
        if et == "item.completed":
            item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
            itype = item.get("type")
            if itype == "tool_call":
                tc = item.get("toolCall") if isinstance(item.get("toolCall"), dict) else {}
                # Count top-level tool calls only (exclude nested ptc child events)
                if not tc.get("parentToolCallId"):
                    tool_calls += 1
            elif itype == "agent_message":
                agent_msgs += 1
                c = item.get("content") or item.get("text")
                if isinstance(c, str) and c.strip():
                    last_agent_msg = c
        elif et == "turn.completed":
            m_obj = ev.get("model") if isinstance(ev.get("model"), dict) else {}
            if m_obj.get("modelId"):
                resolved_model = str(m_obj["modelId"])
            if isinstance(ev.get("usage"), dict):
                raw_usage = ev["usage"]
        elif et == "exec.completed":
            res = ev.get("result") if isinstance(ev.get("result"), dict) else {}
            if res.get("sessionId"):
                session_id = str(res["sessionId"])
            status_str = str(res.get("status") or "")
            if isinstance(res.get("output"), str) and res["output"].strip():
                output_text = res["output"]
            if res.get("error"):
                error_text = str(res["error"])
            m_obj = res.get("model") if isinstance(res.get("model"), dict) else {}
            if m_obj.get("modelId"):
                resolved_model = str(m_obj["modelId"])
            if isinstance(res.get("usage"), dict):
                raw_usage = res["usage"]
        elif et in ("exec.failed", "turn.failed", "error"):
            status_str = "failed"
            err_val = ev.get("error") or ev.get("message") or (ev.get("result") or {}).get("error")
            if err_val:
                error_text = str(err_val)

    final_text = (output_text or last_agent_msg).strip()
    model_used = resolved_model or expected_model

    context_stats: dict[str, Any] = {}
    if raw_usage:
        v_in = safe_int(raw_usage.get("inputTokens"))
        v_cr = safe_int(raw_usage.get("cacheReadTokens") if raw_usage.get("cacheReadTokens") is not None else raw_usage.get("cachedInputTokens"))
        v_cw = safe_int(raw_usage.get("cacheWriteTokens") if raw_usage.get("cacheWriteTokens") is not None else raw_usage.get("cacheCreationInputTokens"))
        v_out = safe_int(raw_usage.get("outputTokens"))
        v_tot = safe_int(raw_usage.get("totalTokens"))
        if v_in is not None:
            context_stats["turn_input_tokens"] = v_in
        if v_cr is not None:
            context_stats["turn_cache_read_tokens"] = v_cr
        if v_cw is not None:
            context_stats["turn_cache_write_tokens"] = v_cw
        if v_out is not None:
            context_stats["turn_output_tokens"] = v_out
        if v_tot is not None:
            context_stats["turn_total_tokens"] = v_tot
        # Single-step turn (no tool round-trips): inputTokens + cacheReadTokens equals exact latest context.
        if tool_calls == 0 and ((v_in or 0) + (v_cr or 0)) > 0:
            context_stats["latest_context_tokens"] = (v_in or 0) + (v_cr or 0)
    if tool_calls + agent_msgs > 0:
        context_stats["turn_steps"] = tool_calls + agent_msgs
    if model_used and "m4" in model_used.lower():
        context_stats["context_window"] = 400_000
    if model_used and "flash" in model_used.lower():
        context_stats["context_window"] = 1_000_000

    if model_used and is_model_forbidden(model_used, extra_forbidden):
        return ParsedTurnResult(
            ok=False,
            summary_text=f"SAFETY VIOLATION: forbidden model used ({model_used})",
            session_id=None,
            resolved_model=model_used,
            error_code=ErrorCode.SAFETY_VIOLATION,
            raw_usage=raw_usage,
            context_stats=context_stats,
        )

    err_code, retry_after = classify_common_error(exit_code, stderr_text, stdout_text)
    is_err_status = bool(status_str and status_str.lower() != "succeeded")
    if err_code in (None, ErrorCode.TASK_FAILED) and (is_err_status or error_text.strip()):
        specific_code, specific_retry = classify_error_message(f"{stderr_text}\n{error_text}\n{final_text}")
        if specific_code is not None:
            err_code, retry_after = specific_code, specific_retry
    if err_code is not None or is_err_status:
        summary = error_text.strip() or final_text or stderr_text.strip() or stdout_text.strip()
        return ParsedTurnResult(
            ok=False,
            summary_text=summary[:2000],
            session_id=session_id,
            resolved_model=model_used,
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
            session_id=session_id,
            resolved_model=model_used,
            error_code=ErrorCode.PROTOCOL_ERROR,
            review_verdict=None,
            raw_usage=raw_usage,
            context_stats=context_stats,
        )

    raw_final_reply = output_text if output_text.strip() else (last_agent_msg if last_agent_msg.strip() else None)
    return ParsedTurnResult(
        ok=True,
        summary_text=final_text[:4000],
        session_id=session_id,
        resolved_model=model_used,
        review_verdict=verdict,
        raw_usage=raw_usage,
        context_stats=context_stats,
        final_reply_text=raw_final_reply,
    )


class MiniMaxAdapter:
    """Isolated MiniMax adapter backed by the local ``claude`` CLI harness."""

    driver_id = "minimax"
    declared_buckets = frozenset({"default"})

    def __init__(self) -> None:
        self._claude_parser = ClaudeAdapter()

    def probe_quota(
        self,
        driver: DriverConfig,
        account: AccountConfig,
        timeout_s: float,
    ) -> ProbeResult:
        _ = driver
        started = time.time()
        cfg_dir = _minimax_config_dir(account)
        base_url = _minimax_base_url(account, cfg_dir)
        try:
            key_path, api_key = _read_minimax_api_key(cfg_dir)
        except (FileNotFoundError, ValueError, OSError) as exc:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=None,
                cred_fingerprint=None,
                snapshots_by_bucket={},
                error_code=ErrorCode.AUTH_ERROR,
                error_detail=str(exc),
            )

        fp = compute_cred_fingerprint([key_path])
        host = urlparse(base_url).netloc or "api.minimaxi.com"
        subject = f"minimax:{hashlib.sha256(api_key.encode('utf-8')).hexdigest()[:12]}@{host}"

        # Pay-as-you-go API keys have no 5h/7d subscription quota endpoint; report healthy 0% and
        # rely on max_concurrency + 429 cooldown protection.
        billing_mode = account.auth_isolation.env.get("MINIMAX_BILLING_MODE", "plan").strip().lower()
        if billing_mode == "payg":
            now = time.time()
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
                        windows={
                            "5h": WindowUsage("5h", 0.0, None, required=False),
                            "7d": WindowUsage("7d", 0.0, None, required=True),
                        },
                        ordinary_usage_allowed=True,
                        probe_started_at=started,
                        observed_at=now,
                        source="payg_local",
                    )
                },
            )

        remains_url = _minimax_remains_url(account, base_url)
        req = Request(
            remains_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            method="GET",
        )
        try:
            with urlopen(req, timeout=max(1.0, float(timeout_s))) as resp:
                raw_body = resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            code = ErrorCode.AUTH_ERROR if exc.code in (401, 403) else (
                ErrorCode.QUOTA_BLOCKED if exc.code == 429 else ErrorCode.PROBE_ERROR
            )
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=subject,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=code,
                error_detail=f"MiniMax remains HTTP {exc.code}",
            )
        except (URLError, TimeoutError, OSError) as exc:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=subject,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.PROBE_TIMEOUT if isinstance(exc, TimeoutError) else ErrorCode.PROBE_ERROR,
                error_detail=f"MiniMax remains probe failed: {exc}",
            )

        try:
            payload = json.loads(raw_body)
            if not isinstance(payload, dict):
                raise ValueError("MiniMax remains response is not a JSON object")
        except Exception as exc:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=subject,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.PROTOCOL_ERROR,
                error_detail=f"Malformed MiniMax remains JSON: {exc}",
            )

        base_resp = payload.get("base_resp")
        if isinstance(base_resp, dict):
            sc = base_resp.get("status_code")
            if isinstance(sc, int) and sc != 0:
                msg = str(base_resp.get("status_msg") or "")
                code = ErrorCode.AUTH_ERROR if sc in (1004, 1005, 2049) else ErrorCode.PROBE_ERROR
                return ProbeResult(
                    account_id=account.account_id,
                    driver=self.driver_id,
                    account_subject=subject,
                    cred_fingerprint=fp,
                    snapshots_by_bucket={},
                    error_code=code,
                    error_detail=f"MiniMax remains status_code={sc}: {msg}",
                )

        now = time.time()
        windows = parse_minimax_remains_payload(payload, now=now)
        if "7d" not in windows:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=subject,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.PROTOCOL_ERROR,
                error_detail="MiniMax remains response contained no recognizable quota window",
            )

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
                    source="minimax_remains_api",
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
        cfg_dir = _minimax_config_dir(account)
        base_url = _minimax_base_url(account, cfg_dir)
        src_key, api_key = _read_minimax_api_key(cfg_dir)

        pin_dir.mkdir(parents=True, exist_ok=True)
        (pin_dir / "projects").mkdir(parents=True, exist_ok=True)

        # Pin an immutable 0400 snapshot of api_key inside pin_dir (unlinked in runner finally).
        dst_key = pin_dir / "api_key"
        if dst_key.exists() or dst_key.is_symlink():
            dst_key.unlink()
        shutil.copy2(src_key, dst_key)
        os.chmod(dst_key, 0o400)
        fp = compute_cred_fingerprint([dst_key])

        if _is_mcode_binary(driver.binary):
            model_arg = worker.model if "/" in worker.model else f"minimax/{worker.model}"
            cmd = [
                driver.binary,
                "exec",
                "--cwd",
                str(workdir),
                "--model",
                model_arg,
                "--prompt-mode",
                "coding",
                "--output-format",
                "stream-json",
                "--permission",
                "smart" if role_mode == RoleMode.READ_ONLY else "full",
            ]
            if worker.effort:
                cmd.extend(["--effort", worker.effort])
            if session_id and session_id.startswith("mvs_"):
                cmd.extend(["--session", session_id])
            if role_mode == RoleMode.READ_ONLY:
                cmd.extend([
                    "--append-system-prompt",
                    "STRICT READ-ONLY MODE: Do NOT create, edit, or delete any files and do NOT run mutating commands.",
                ])
            cmd.extend(driver.default_args)
            cmd.extend(["--", prompt])

            env = build_isolated_env(
                account,
                pinned_overrides={"HOME": str(Path.home())},
                attempt_id=attempt_id,
                worker_mode=True,
            )
            env.pop("ANTHROPIC_API_KEY", None)
            env.pop("ANTHROPIC_AUTH_TOKEN", None)
            env.pop("ANTHROPIC_BASE_URL", None)

            return LaunchPlan(
                cmd=cmd,
                cwd=str(workdir),
                env=env,
                cred_paths=[str(dst_key)],
                expected_cred_fingerprint=fp,
                pinned_dir=str(pin_dir),
            )

        # Minimal isolated .claude.json so Claude CLI never prompts or touches ~/.claude or Keychain.
        dst_cjson = pin_dir / ".claude.json"
        if not dst_cjson.is_file():
            dst_cjson.write_text(json.dumps({"hasCompletedOnboarding": True}), encoding="utf-8")
            os.chmod(dst_cjson, 0o600)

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

        pinned_overrides: dict[str, str] = {
            "HOME": str(pin_dir),
            "CLAUDE_CONFIG_DIR": str(pin_dir),
            "ANTHROPIC_BASE_URL": base_url,
            "ANTHROPIC_AUTH_TOKEN": api_key,
            "ANTHROPIC_MODEL": worker.model,
            "ANTHROPIC_SMALL_FAST_MODEL": worker.model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": worker.model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": worker.model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": worker.model,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        env = build_isolated_env(
            account,
            pinned_overrides=pinned_overrides,
            attempt_id=attempt_id,
            worker_mode=True,
        )
        # Never leak Anthropic API keys into MiniMax worker env.
        env.pop("ANTHROPIC_API_KEY", None)

        return LaunchPlan(
            cmd=cmd,
            cwd=str(workdir),
            env=env,
            cred_paths=[str(dst_key)],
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
        if _looks_like_mcode_stdout(stdout_text):
            return _parse_mcode_output(
                stdout_text,
                stderr_text,
                exit_code,
                expected_model,
                extra_forbidden,
                is_code_review=is_code_review,
            )
        return self._claude_parser.parse_turn_output(
            stdout_text,
            stderr_text,
            exit_code,
            expected_model,
            extra_forbidden,
            is_code_review=is_code_review,
        )
