"""Adapter protocol, strict env allowlist, pinned credential helpers, and registry."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
from typing import Any, Protocol

from agent_broker.models import (
    AccountConfig,
    DriverConfig,
    ErrorCode,
    ProbeResult,
    ReviewVerdict,
    RoleMode,
    WorkerConfig,
)


# Strict allowlist of non-credential base environment variables (§4.1.1, §4.3).
ENV_ALLOWLIST_EXACT: frozenset[str] = frozenset(
    {"PATH", "HOME", "USER", "LOGNAME", "LANG", "TERM", "TMPDIR", "SHELL"}
)


def build_isolated_env(
    account: AccountConfig,
    *,
    pinned_overrides: dict[str, str] | None = None,
    attempt_id: str | None = None,
    worker_mode: bool = False,
) -> dict[str, str]:
    """Construct a clean allowlisted environment with zero inherited secret vars."""
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if k in ENV_ALLOWLIST_EXACT or k.startswith("LC_"):
            env[k] = v
    for k, v in account.auth_isolation.env.items():
        env[k] = os.path.expanduser(v)
    if pinned_overrides:
        for k, v in pinned_overrides.items():
            env[k] = v
    if worker_mode:
        env["AGENT_BROKER_WORKER"] = "1"
    if attempt_id:
        env["AGENT_BROKER_ATTEMPT_ID"] = attempt_id
    return env


def run_probe_subprocess(
    cmd: list[str],
    env: dict[str, str],
    timeout_s: float,
    *,
    stdin_text: str | None = None,
) -> tuple[int, str, str]:
    """Run a probe in its own process group so timeout kills the entire group cleanly."""
    p = subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = p.communicate(input=stdin_text, timeout=timeout_s)
        return p.returncode, out, err
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
        except OSError:
            p.kill()
        out, err = p.communicate()
        return -1, out or "", (err or "") + "\nPROBE_TIMEOUT"


def parse_review_verdict_from_text(text: str) -> ReviewVerdict | None:
    """Extract structured review verdict JSON or tagged line from code_review response."""
    if not text:
        return None
    # Try JSON fenced block or inline JSON object with review_verdict / verdict key
    for m in re.finditer(r"\{[^{}]*\"(?:review_verdict|verdict)\"[^{}]*\}", text, re.S):
        try:
            obj = json.loads(m.group(0))
            val = str(obj.get("review_verdict") or obj.get("verdict") or "").strip().lower()
            if val in ("approved", "changes_requested", "blocked"):
                return ReviewVerdict(val)
        except Exception:
            continue
    m2 = re.search(r"(?:review_verdict|verdict)\s*[:=]\s*[\"']?(approved|changes_requested|blocked)[\"']?", text, re.I)
    if m2:
        return ReviewVerdict(m2.group(1).lower())
    return None


_QUOTA_ERR_RE = re.compile(
    r"\b429\b|too many requests|rate limit(?!s\b)|rate_limit_(?:exceeded|error)|"
    r"quota exceeded|usage limit|limit reached",
    re.IGNORECASE,
)
_AUTH_ERR_RE = re.compile(
    r"\b401\b|unauthorized|not logged in|authentication required|invalid_api_key|"
    r"verification required|verify your account",
    re.IGNORECASE,
)
_PERM_ERR_RE = re.compile(
    r"auto-denied|permission check failed|permission denied",
    re.IGNORECASE,
)


def safe_int(val: Any) -> int | None:
    """Safely convert a telemetry counter to int (returns None for bool/malformed values)."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(round(val)) if math.isfinite(val) else None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def classify_error_message(text: str) -> tuple[ErrorCode | None, float | None]:
    """Classify structured error messages (stderr or CLI error envelopes) without scanning code diffs."""
    if not text or not text.strip():
        return None, None
    if _AUTH_ERR_RE.search(text):
        return ErrorCode.AUTH_ERROR, None
    if _PERM_ERR_RE.search(text):
        return ErrorCode.PERMISSION_ERROR, None
    if _QUOTA_ERR_RE.search(text):
        return ErrorCode.QUOTA_EXCEEDED, None
    return None, None


def classify_common_error(exit_code: int, stderr: str, stdout: str) -> tuple[ErrorCode | None, float | None]:
    """Classify common 429/quota/auth/permission errors from CLI exit status and stderr."""
    if exit_code == 0:
        return None, None
    # Prefer stderr to avoid false positives from code diffs/JSON fields (e.g. `rate_limits`) in stdout.
    primary = stderr if (stderr and stderr.strip()) else stdout
    code, retry_after = classify_error_message(primary)
    if code is not None:
        return code, retry_after
    if exit_code == 124:
        return ErrorCode.TIMEOUT, None
    if exit_code == 126:
        return ErrorCode.AUTH_IDENTITY_MISMATCH, None
    return ErrorCode.TASK_FAILED, None


@dataclass(frozen=True)
class LaunchPlan:
    cmd: list[str]
    cwd: str
    env: dict[str, str]
    cred_paths: list[str]
    expected_cred_fingerprint: str
    pinned_dir: str
    extra_meta: dict[str, Any] = field(default_factory=dict)
    # 只读沙箱 gate 规格（None = 旧行为：不启用只读沙箱）
    ro_sandbox: dict[str, Any] | None = None


@dataclass(frozen=True)
class ParsedTurnResult:
    ok: bool
    summary_text: str
    session_id: str | None
    resolved_model: str | None
    error_code: ErrorCode | None = None
    retry_after_ts: float | None = None
    review_verdict: ReviewVerdict | None = None
    needs_input_question: str | None = None
    raw_usage: dict[str, Any] = field(default_factory=dict)
    context_stats: dict[str, Any] = field(default_factory=dict)
    final_reply_text: str | None = None


class CliAdapter(Protocol):
    driver_id: str
    declared_buckets: frozenset[str]

    def probe_quota(
        self,
        driver: DriverConfig,
        account: AccountConfig,
        timeout_s: float,
    ) -> ProbeResult: ...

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
    ) -> LaunchPlan: ...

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
    ) -> ParsedTurnResult: ...


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, CliAdapter] = {}

    def register(self, adapter: CliAdapter) -> None:
        self._adapters[adapter.driver_id] = adapter

    def get(self, driver_id: str) -> CliAdapter | None:
        return self._adapters.get(driver_id)

    def driver_buckets(self) -> dict[str, frozenset[str]]:
        return {k: v.declared_buckets for k, v in self._adapters.items()}

    def driver_ids(self) -> list[str]:
        return sorted(self._adapters.keys())
