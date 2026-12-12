"""Kimi Code (Anthropic-compatible) CLI adapter.

Executes Kimi Code through the local ``claude`` CLI binary inside a completely
isolated ``pin_dir`` (own ``HOME`` and ``CLAUDE_CONFIG_DIR``, never touching
``~/.claude`` or macOS Keychain) so it can NEVER interfere with native
``claude_acc01`` credentials, session state, or quota.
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
)
from agent_broker.proc import compute_cred_fingerprint
from agent_broker.ro_sandbox import (
    RO_READONLY_SYSTEM_PROMPT,
    prepare_ro_sandbox,
    wrap_cmd_seatbelt,
)


DEFAULT_KIMI_BASE_URL = "https://api.kimi.com/coding"
DEFAULT_KIMI_CONFIG_DIR = Path("~/.config/agent-broker/kimi_acc01")


def _kimi_config_dir(account: AccountConfig) -> Path:
    if account.auth_isolation.mode == "isolated" and "KIMI_CONFIG_DIR" in account.auth_isolation.env:
        return Path(os.path.expanduser(account.auth_isolation.env["KIMI_CONFIG_DIR"])).resolve()
    return DEFAULT_KIMI_CONFIG_DIR.expanduser().resolve()


def _kimi_base_url(account: AccountConfig, cfg_dir: Path) -> str:
    env_url = account.auth_isolation.env.get("KIMI_BASE_URL", "").strip()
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
    return DEFAULT_KIMI_BASE_URL


def _read_kimi_api_key(cfg_dir: Path) -> tuple[Path, str]:
    key_path = cfg_dir / "api_key"
    if not key_path.is_file():
        raise FileNotFoundError(
            f"Missing Kimi Code API key file at {key_path} "
            "(create it with chmod 600 containing your Kimi Code key)"
        )
    key = key_path.read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError(f"Kimi Code API key file {key_path} is empty")
    return key_path, key


def _parse_reset_ts(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        ts = float(val)
        return ts / 1000.0 if ts > 1e12 else ts
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            ts = float(s)
            return ts / 1000.0 if ts > 1e12 else ts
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


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _compute_used_pct(item: dict[str, Any]) -> float | None:
    for pct_key in ("used_pct", "used_percentage", "percent", "percentage"):
        v = _to_float(item.get(pct_key))
        if v is not None:
            return min(100.0, max(0.0, v))
    detail = item.get("detail") if isinstance(item.get("detail"), dict) else {}
    limit = _to_float(item.get("limit") if item.get("limit") is not None else detail.get("limit"))
    used = _to_float(item.get("used") if item.get("used") is not None else detail.get("used"))
    remaining = _to_float(item.get("remaining") if item.get("remaining") is not None else detail.get("remaining"))
    if limit is not None and limit > 0:
        if used is not None:
            return min(100.0, max(0.0, (used / limit) * 100.0))
        if remaining is not None:
            return min(100.0, max(0.0, ((limit - remaining) / limit) * 100.0))
    return None


def _extract_reset(item: dict[str, Any]) -> float | None:
    detail = item.get("detail") if isinstance(item.get("detail"), dict) else {}
    for src in (item, detail):
        for k in ("resetTime", "reset_time", "resetsAt", "resets_at", "nextResetTime"):
            ts = _parse_reset_ts(src.get(k))
            if ts is not None:
                return ts
    return None


def _classify_window_name(item: dict[str, Any]) -> str | None:
    win_obj = item.get("window")
    if isinstance(win_obj, dict):
        dur = safe_int(win_obj.get("duration"))
        unit = str(win_obj.get("timeUnit") or win_obj.get("unit") or "").lower()
        if dur is not None:
            if "hour" in unit and dur <= 6:
                return "5h"
            if "minute" in unit and dur <= 360:
                return "5h"
            if ("day" in unit and dur >= 5) or ("week" in unit) or ("month" in unit) or ("hour" in unit and dur >= 120):
                return "7d"
    name_parts = " ".join(
        str(item.get(k) or "")
        for k in ("window", "name", "scope", "type", "kind", "period", "label")
        if not isinstance(item.get(k), dict)
    ).lower()
    if any(tok in name_parts for tok in ("5h", "5-hour", "5_hour", "five_hour", "session", "rate")):
        return "5h"
    if any(tok in name_parts for tok in ("7d", "7-day", "week", "month", "total", "overall", "quota", "plan")):
        return "7d"
    return None


def parse_kimi_usages_payload(payload: dict[str, Any]) -> dict[str, WindowUsage]:
    """Parse Kimi Code ``/v1/usages`` JSON into broker ``5h`` / ``7d`` windows."""
    windows: dict[str, WindowUsage] = {}

    # 1. Top-level overall/monthly `usage` object (maps to required `7d` long-term window)
    top_usage = payload.get("usage")
    if isinstance(top_usage, dict):
        pct = _compute_used_pct(top_usage)
        if pct is not None:
            windows["7d"] = WindowUsage(
                window="7d",
                used_pct=pct,
                resets_at=_extract_reset(top_usage),
                required=True,
            )

    # 2. List of limit/window entries under `limits` or `data`
    items: list[dict[str, Any]] = []
    for list_key in ("limits", "data"):
        raw = payload.get(list_key)
        if isinstance(raw, list):
            items.extend(x for x in raw if isinstance(x, dict))

    unclassified: list[tuple[float, float | None]] = []
    for item in items:
        pct = _compute_used_pct(item)
        if pct is None:
            continue
        resets_at = _extract_reset(item)
        wname = _classify_window_name(item)
        if wname == "5h":
            windows["5h"] = WindowUsage(window="5h", used_pct=pct, resets_at=resets_at, required=False)
        elif wname == "7d":
            windows["7d"] = WindowUsage(window="7d", used_pct=pct, resets_at=resets_at, required=True)
        else:
            unclassified.append((pct, resets_at))

    # If a single unclassified window was returned, bind it safely so quota stays observable
    if "7d" not in windows and unclassified:
        pct, resets_at = unclassified[0]
        windows["7d"] = WindowUsage(window="7d", used_pct=pct, resets_at=resets_at, required=True)
    elif "7d" not in windows and "5h" in windows:
        # Kimi Plus tracks 5h rolling limits; mirror binding 5h when no separate 7d/monthly field exists
        w5 = windows["5h"]
        windows["7d"] = WindowUsage(window="7d", used_pct=w5.used_pct, resets_at=w5.resets_at, required=True)

    if "7d" in windows and "5h" not in windows:
        windows["5h"] = WindowUsage(window="5h", used_pct=0.0, resets_at=None, required=False)

    return windows


class KimiAdapter:
    """Isolated Kimi Code adapter backed by the local ``claude`` CLI harness."""

    driver_id = "kimi"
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
        cfg_dir = _kimi_config_dir(account)
        base_url = _kimi_base_url(account, cfg_dir)
        try:
            key_path, api_key = _read_kimi_api_key(cfg_dir)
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
        host = urlparse(base_url).netloc or "api.kimi.com"
        subject = f"kimi:{hashlib.sha256(api_key.encode('utf-8')).hexdigest()[:12]}@{host}"
        usages_url = f"{base_url}/v1/usages"

        req = Request(
            usages_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "User-Agent": "claude-code/2.1",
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
                error_detail=f"Kimi usages HTTP {exc.code}",
            )
        except (URLError, TimeoutError, OSError) as exc:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=subject,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.PROBE_TIMEOUT if isinstance(exc, TimeoutError) else ErrorCode.PROBE_ERROR,
                error_detail=f"Kimi usages probe failed: {exc}",
            )

        try:
            payload = json.loads(raw_body)
            if not isinstance(payload, dict):
                raise ValueError("Kimi usages response is not a JSON object")
        except Exception as exc:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=subject,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.PROTOCOL_ERROR,
                error_detail=f"Malformed Kimi usages JSON: {exc}",
            )

        windows = parse_kimi_usages_payload(payload)
        if "7d" not in windows:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=subject,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.PROTOCOL_ERROR,
                error_detail="Kimi usages response contained no recognizable quota window",
            )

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
                    windows=windows,
                    ordinary_usage_allowed=True,
                    probe_started_at=started,
                    observed_at=now,
                    source="kimi_usages_api",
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
        cfg_dir = _kimi_config_dir(account)
        base_url = _kimi_base_url(account, cfg_dir)
        src_key, api_key = _read_kimi_api_key(cfg_dir)

        pin_dir.mkdir(parents=True, exist_ok=True)
        (pin_dir / "projects").mkdir(parents=True, exist_ok=True)

        # Pin an immutable 0400 snapshot of api_key inside pin_dir (unlinked in runner finally).
        dst_key = pin_dir / "api_key"
        if dst_key.exists() or dst_key.is_symlink():
            dst_key.unlink()
        shutil.copy2(src_key, dst_key)
        os.chmod(dst_key, 0o400)
        fp = compute_cred_fingerprint([dst_key])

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

        pinned_overrides: dict[str, str] = {
            "HOME": str(pin_dir),
            "CLAUDE_CONFIG_DIR": str(pin_dir),
            "ANTHROPIC_BASE_URL": base_url,
            "ANTHROPIC_AUTH_TOKEN": api_key,
            "ANTHROPIC_MODEL": worker.model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": worker.model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": worker.model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": worker.model,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        pinned_overrides.update(ro_env)
        env = build_isolated_env(
            account,
            pinned_overrides=pinned_overrides,
            attempt_id=attempt_id,
            worker_mode=True,
        )
        # Never leak Anthropic API keys into Kimi worker env.
        env.pop("ANTHROPIC_API_KEY", None)

        return LaunchPlan(
            cmd=cmd,
            cwd=str(workdir),
            env=env,
            cred_paths=[str(dst_key)],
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
        return self._claude_parser.parse_turn_output(
            stdout_text,
            stderr_text,
            exit_code,
            expected_model,
            extra_forbidden,
            is_code_review=is_code_review,
            allow_fable=allow_fable,
        )
