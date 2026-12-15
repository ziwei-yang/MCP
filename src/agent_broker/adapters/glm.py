"""Zhipu BigModel GLM Coding Plan (Anthropic-compatible) CLI adapter.

Executes GLM-5.4 / GLM-5.3-Flash through the local ``claude`` CLI binary inside a
completely isolated ``pin_dir`` (own ``HOME`` and ``CLAUDE_CONFIG_DIR``, never touching
``~/.claude`` or macOS Keychain) so it can NEVER interfere with native ``claude_acc01``
credentials, session state, or quota.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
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


DEFAULT_GLM_BASE_URL = "https://open.bigmodel.cn/api/anthropic"
DEFAULT_GLM_QUOTA_URL = "https://open.bigmodel.cn/api/monitor/usage/quota/limit"
DEFAULT_GLM_CONFIG_DIR = Path("~/.config/agent-broker/glm_acc01")
DEFAULT_GLM_AUTO_COMPACT_WINDOW = "512000"

GLM_EFFICIENCY_SYSTEM_PROMPT = (
    "【GLM 高效执行约束】"
    "1. 思考保持精炼、直奔结论，不要反复复述已读代码，不要对已核实的事实反复自我确认；"
    "2. 合并工具调用：并行一次性读完所需上下文，每个文件尽量整块写入或 1～2 次改完，禁止对同一文件做几十次碎步小改；"
    "3. 跑测试与排错直接使用带短超时的定向命令定位（如 pytest -x），禁止连续编写多个临时调试脚本反复试探。"
)

_GLM_CREDIT_TYPES = frozenset({"CREDIT_LIMIT", "TOKENS_LIMIT"})
_GLM_AUTH_BIZ_CODES = frozenset({401, 403, 1001, 1002, 1003, 1004})
_GLM_QUOTA_BIZ_CODES = frozenset({429, 1302, 1305})


def _glm_config_dir(account: AccountConfig) -> Path:
    if account.auth_isolation.mode == "isolated" and "GLM_CONFIG_DIR" in account.auth_isolation.env:
        return Path(os.path.expanduser(account.auth_isolation.env["GLM_CONFIG_DIR"])).resolve()
    return DEFAULT_GLM_CONFIG_DIR.expanduser().resolve()


def _glm_base_url(account: AccountConfig, cfg_dir: Path) -> str:
    env_url = account.auth_isolation.env.get("GLM_BASE_URL", "").strip()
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
    return DEFAULT_GLM_BASE_URL


def _glm_quota_url(account: AccountConfig, base_url: str) -> str:
    env_url = account.auth_isolation.env.get("GLM_QUOTA_URL", "").strip()
    if env_url:
        return env_url
    parsed = urlparse(base_url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}/api/monitor/usage/quota/limit"
    return DEFAULT_GLM_QUOTA_URL


def _read_glm_api_key(cfg_dir: Path) -> tuple[Path, str]:
    key_path = cfg_dir / "api_key"
    if not key_path.is_file():
        raise FileNotFoundError(
            f"Missing GLM Coding Plan API key file at {key_path} "
            "(create it with chmod 600 containing your BigModel Coding Plan key)"
        )
    key = key_path.read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError(f"GLM Coding Plan API key file {key_path} is empty")
    return key_path, key


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _parse_reset_ts(val: Any) -> float | None:
    num = _to_float(val)
    if num is not None:
        return num / 1000.0 if num > 1e12 else num
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _compute_used_pct(item: dict[str, Any]) -> float | None:
    usage = _to_float(item.get("usage"))
    current = _to_float(item.get("currentValue"))
    remaining = _to_float(item.get("remaining"))
    if usage is not None and usage > 0.0:
        if current is not None:
            return min(100.0, max(0.0, (current / usage) * 100.0))
        if remaining is not None:
            return min(100.0, max(0.0, ((usage - remaining) / usage) * 100.0))
    pct = _to_float(item.get("percentage"))
    if pct is not None:
        return min(100.0, max(0.0, pct))
    return None


def _classify_glm_window(item: dict[str, Any]) -> str | None:
    unit = safe_int(item.get("unit"))
    number = safe_int(item.get("number"))
    if unit == 3 and number == 5:
        return "5h"
    if (unit == 6 and number == 1) or (unit == 4 and number == 7) or (unit == 3 and number == 168):
        return "7d"
    return None


def parse_glm_quota_payload(payload: dict[str, Any]) -> dict[str, WindowUsage]:
    """Parse BigModel ``/api/monitor/usage/quota/limit`` JSON into broker ``5h`` / ``7d`` windows."""
    data = payload.get("data")
    if not isinstance(data, dict):
        return {}
    limits = data.get("limits")
    if not isinstance(limits, list):
        return {}

    windows: dict[str, WindowUsage] = {}
    for item in limits:
        if not isinstance(item, dict):
            continue
        ltype = str(item.get("type") or "").strip().upper()
        if ltype not in _GLM_CREDIT_TYPES:
            continue
        wname = _classify_glm_window(item)
        if wname is None:
            continue
        pct = _compute_used_pct(item)
        if pct is None:
            continue
        resets_at = _parse_reset_ts(item.get("nextResetTime"))
        windows[wname] = WindowUsage(
            window=wname,
            used_pct=pct,
            resets_at=resets_at,
            required=(wname == "7d"),
        )

    if "7d" in windows and "5h" not in windows:
        windows["5h"] = WindowUsage(window="5h", used_pct=0.0, resets_at=None, required=False)

    return windows


class GlmAdapter:
    """Isolated GLM Coding Plan adapter backed by the local ``claude`` CLI harness."""

    driver_id = "glm"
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
        cfg_dir = _glm_config_dir(account)
        base_url = _glm_base_url(account, cfg_dir)
        try:
            key_path, api_key = _read_glm_api_key(cfg_dir)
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
        host = urlparse(base_url).netloc or "open.bigmodel.cn"
        subject = f"glm:{hashlib.sha256(api_key.encode('utf-8')).hexdigest()[:12]}@{host}"
        quota_url = _glm_quota_url(account, base_url)

        req = Request(
            quota_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
            },
            method="GET",
        )
        try:
            with urlopen(req, timeout=max(1.0, float(timeout_s))) as resp:
                raw_body = resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            if exc.code in (401, 403):
                code = ErrorCode.AUTH_ERROR
            elif exc.code == 429:
                code = ErrorCode.QUOTA_BLOCKED
            else:
                code = ErrorCode.PROTOCOL_ERROR
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=subject,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=code,
                error_detail=f"GLM quota HTTP {exc.code}",
            )
        except (URLError, TimeoutError, OSError) as exc:
            is_timeout = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=subject,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.TIMEOUT if is_timeout else ErrorCode.PROTOCOL_ERROR,
                error_detail=f"GLM quota probe failed: {exc}",
            )

        try:
            payload = json.loads(raw_body)
            if not isinstance(payload, dict):
                raise ValueError("GLM quota response is not a JSON object")
        except Exception as exc:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=subject,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.PROTOCOL_ERROR,
                error_detail=f"Malformed GLM quota JSON: {exc}",
            )

        biz_code = safe_int(payload.get("code"))
        if payload.get("success") is False or (payload.get("code") is not None and biz_code != 200):
            if biz_code in _GLM_AUTH_BIZ_CODES:
                err_code = ErrorCode.AUTH_ERROR
            elif biz_code in _GLM_QUOTA_BIZ_CODES:
                err_code = ErrorCode.QUOTA_BLOCKED
            else:
                err_code = ErrorCode.PROTOCOL_ERROR
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=subject,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=err_code,
                error_detail=f"GLM quota API error code={biz_code}",
            )

        windows = parse_glm_quota_payload(payload)
        if "7d" not in windows:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=subject,
                cred_fingerprint=fp,
                snapshots_by_bucket={},
                error_code=ErrorCode.PROTOCOL_ERROR,
                error_detail="GLM quota response contained no recognizable 7d credit window",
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
                    source="glm_quota_api",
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
        cfg_dir = _glm_config_dir(account)
        base_url = _glm_base_url(account, cfg_dir)
        src_key, api_key = _read_glm_api_key(cfg_dir)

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
            append_prompt = f"{RO_READONLY_SYSTEM_PROMPT}\n\n{GLM_EFFICIENCY_SYSTEM_PROMPT}"
            tool_args = [
                "--tools",
                "Read,Glob,Grep,Bash",
                "--disallowedTools",
                "Agent,Task,Write,Edit,NotebookEdit",
                "--append-system-prompt",
                append_prompt,
                "--dangerously-skip-permissions",
            ]
        elif role_mode == RoleMode.READ_ONLY:
            tool_args = [
                "--tools",
                "Read,Glob,Grep",
                "--disallowedTools",
                "Agent,Task,Write,Edit,Bash,NotebookEdit",
                "--append-system-prompt",
                GLM_EFFICIENCY_SYSTEM_PROMPT,
                "--dangerously-skip-permissions",
            ]
        else:
            tool_args = [
                "--tools",
                "Read,Glob,Grep,Edit,Write,Bash",
                "--disallowedTools",
                "Agent,Task,EnterWorktree,ExitWorktree,CronCreate,ScheduleWakeup",
                "--append-system-prompt",
                GLM_EFFICIENCY_SYSTEM_PROMPT,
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

        auto_compact = (
            account.auth_isolation.env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "").strip()
            or DEFAULT_GLM_AUTO_COMPACT_WINDOW
        )
        pinned_overrides: dict[str, str] = {
            "HOME": str(pin_dir),
            "CLAUDE_CONFIG_DIR": str(pin_dir),
            "ANTHROPIC_BASE_URL": base_url,
            "ANTHROPIC_AUTH_TOKEN": api_key,
            "ANTHROPIC_MODEL": worker.model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": worker.model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": worker.model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": worker.model,
            "ANTHROPIC_DEFAULT_FABLE_MODEL": worker.model,
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW": auto_compact,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        pinned_overrides.update(ro_env)
        env = build_isolated_env(
            account,
            pinned_overrides=pinned_overrides,
            attempt_id=attempt_id,
            worker_mode=True,
        )
        # Never leak Anthropic API keys into GLM worker env.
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
