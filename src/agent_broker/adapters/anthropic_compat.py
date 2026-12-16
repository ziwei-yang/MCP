"""Generic Anthropic-compatible API adapter (DeepSeek / Bailian / Volcengine / any custom endpoint).

Runs any Anthropic ``/v1/messages``-compatible model through the local ``claude`` CLI binary inside a
completely isolated ``pin_dir`` (own ``HOME`` and ``CLAUDE_CONFIG_DIR``, never touching ``~/.claude``
or macOS Keychain), exactly like :class:`GlmAdapter`. Onboarding a vendor needs no Python: point an
account at one of the registered presets (or at the generic ``anthropic_compat`` driver with
per-account ``COMPAT_BASE_URL`` / ``COMPAT_CONFIG_DIR``), drop an ``api_key`` file into its config
dir and go.

These vendors expose no cloud quota API, so :meth:`AnthropicCompatAdapter.probe_quota` never touches
the network: it only validates the endpoint and the credential, then returns a *sentinel* snapshot
(``source="local_window_only"``, ``windows={}``). The sentinel is still committed to
``quota_snapshots`` (so the TTL probe cache works and ``quota_history`` stays free of all-NULL rows)
and routing enforces the broker's local rolling window budget (``local_window_budget`` runs per
``local_window_seconds``) instead of cloud windows.
"""

from __future__ import annotations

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
)
from agent_broker.adapters.claude import ClaudeAdapter
from agent_broker.config import COMPAT_BASE_URL_ENV, COMPAT_CONFIG_DIR_ENV
from agent_broker.models import (
    AccountConfig,
    DriverConfig,
    ErrorCode,
    ProbeResult,
    QuotaSnapshot,
    RoleMode,
    WorkerConfig,
)
from agent_broker.proc import compute_cred_fingerprint
from agent_broker.ro_sandbox import (
    RO_READONLY_SYSTEM_PROMPT,
    prepare_ro_sandbox,
    wrap_cmd_seatbelt,
)


#: ``QuotaSnapshot.source`` sentinel: the driver has no cloud quota API and the snapshot carries no
#: windows; routing uses the local rolling window budget instead (see router ``local_window_budget``).
LOCAL_WINDOW_ONLY_SOURCE = "local_window_only"
#: ``QuotaSnapshot.source`` for pay-as-you-go balance API accounts (e.g. DeepSeek ``/user/balance``):
#: no 5h/7d percentage cap; routing gates on positive available balance and status bar shows currency.
BALANCE_API_SOURCE = "balance_api"
COMPAT_BALANCE_URL_ENV = "COMPAT_BALANCE_URL"

__all__ = [
    "BALANCE_API_SOURCE",
    "COMPAT_BALANCE_URL_ENV",
    "COMPAT_BASE_URL_ENV",
    "COMPAT_CONFIG_DIR_ENV",
    "LOCAL_WINDOW_ONLY_SOURCE",
    "AnthropicCompatAdapter",
]


def _is_valid_base_url(url: str) -> bool:
    """True for an absolute ``scheme://host[:port][/path]`` endpoint URL."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return bool(parsed.scheme) and bool(parsed.netloc)


def _read_api_key(cfg_dir: Path, driver_id: str) -> tuple[Path, str]:
    key_path = cfg_dir / "api_key"
    if not key_path.is_file():
        raise FileNotFoundError(
            f"Missing {driver_id} API key file at {key_path} "
            f"(create it with chmod 600 containing your {driver_id} API key)"
        )
    key = key_path.read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError(f"{driver_id} API key file {key_path} is empty")
    return key_path, key


def _parse_balance_payload(data: Any, preferred_currency: str = "CNY") -> tuple[bool, float, str] | None:
    """Parse DeepSeek-style ``/user/balance`` JSON -> ``(is_available, amount, currency)``.

    Prefers *preferred_currency* (CNY) when present; falls back to the first valid currency entry.
    """
    if not isinstance(data, dict):
        return None
    is_available = bool(data.get("is_available", True))
    infos = data.get("balance_infos")
    if isinstance(infos, list) and infos:
        parsed: list[tuple[str, float]] = []
        for item in infos:
            if not isinstance(item, dict):
                continue
            cur = str(item.get("currency") or "").strip().upper()
            raw_amt = item.get("total_balance")
            if raw_amt is None:
                continue
            try:
                amt = float(raw_amt)
            except (TypeError, ValueError):
                continue
            if cur:
                parsed.append((cur, amt))
        if not parsed:
            return None
        pref = preferred_currency.upper()
        for cur, amt in parsed:
            if cur == pref:
                return is_available, amt, cur
        cur, amt = parsed[0]
        return is_available, amt, cur
    return None


class AnthropicCompatAdapter:
    """Isolated Anthropic-compatible adapter backed by the local ``claude`` CLI harness.

    One instance per registered driver preset (``driver_id``); ``env_prefix`` names the vendor
    specific env keys (``<PREFIX>_CONFIG_DIR`` / ``<PREFIX>_BASE_URL``) that take precedence over the
    shared ``COMPAT_*`` keys and the built-in defaults.
    """

    declared_buckets = frozenset({"default"})

    def __init__(
        self,
        driver_id: str,
        env_prefix: str,
        default_base_url: str,
        default_config_dir: Path,
        default_auto_compact_window: str | None = None,
    ) -> None:
        self.driver_id = driver_id
        self.env_prefix = env_prefix
        self.default_base_url = default_base_url
        self.default_config_dir = default_config_dir
        self.default_auto_compact_window = default_auto_compact_window
        self._claude_parser = ClaudeAdapter()

    # --- resolution (must stay aligned with config._resolve_account_dir) ---

    def config_dir(self, account: AccountConfig) -> Path:
        """``<PREFIX>_CONFIG_DIR`` -> ``COMPAT_CONFIG_DIR`` -> ``default_config_dir``.

        The env keys are only honoured in ``isolated`` mode, exactly like
        ``config._resolve_account_dir`` (which performs the same two-key fallback for compat drivers
        so a shared-directory collision can never go undetected).
        """
        iso = account.auth_isolation
        if iso.mode == "isolated":
            for key in (f"{self.env_prefix}_CONFIG_DIR", COMPAT_CONFIG_DIR_ENV):
                if key in iso.env:
                    return Path(os.path.expanduser(iso.env[key])).resolve()
        return self.default_config_dir.expanduser().resolve()

    def base_url(self, account: AccountConfig, cfg_dir: Path) -> str:
        """``<PREFIX>_BASE_URL`` -> ``COMPAT_BASE_URL`` -> ``<cfg_dir>/base_url`` -> default (may be ``""``)."""
        for key in (f"{self.env_prefix}_BASE_URL", COMPAT_BASE_URL_ENV):
            env_url = account.auth_isolation.env.get(key, "").strip()
            if env_url:
                return env_url.rstrip("/")
        url_file = cfg_dir / "base_url"
        if url_file.is_file():
            try:
                raw = url_file.read_text(encoding="utf-8").strip()
            except OSError:
                raw = ""
            if raw:
                return raw.rstrip("/")
        return self.default_base_url.rstrip("/")

    def auto_compact_window(self, account: AccountConfig) -> str:
        """Effective ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` (``""`` = not injected / CLI default)."""
        override = account.auth_isolation.env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "").strip()
        return override or (self.default_auto_compact_window or "").strip()

    def balance_url(self, account: AccountConfig) -> str:
        """Optional ``<PREFIX>_BALANCE_URL`` -> ``COMPAT_BALANCE_URL`` (``""`` = disabled)."""
        for key in (f"{self.env_prefix}_BALANCE_URL", COMPAT_BALANCE_URL_ENV):
            val = account.auth_isolation.env.get(key, "").strip()
            if val:
                return val
        return ""

    def _base_url_error(self, base_url: str, cfg_dir: Path) -> str:
        if not base_url:
            return (
                f"{self.driver_id} base_url is not configured: set auth_isolation.env["
                f"{self.env_prefix}_BASE_URL] or {COMPAT_BASE_URL_ENV}, or write {cfg_dir / 'base_url'}"
            )
        return f"{self.driver_id} base_url {base_url!r} is not an absolute http(s) URL"

    # --- quota ---

    def probe_quota(
        self,
        driver: DriverConfig,
        account: AccountConfig,
        timeout_s: float,
    ) -> ProbeResult:
        """Validate endpoint + credential and return the ``local_window_only`` sentinel snapshot.

        No network access (these vendors have no quota API). ``CONFIG_ERROR`` for a missing/invalid
        base URL, ``AUTH_ERROR`` for a missing or empty ``api_key`` file.
        """
        _ = driver, timeout_s
        started = time.time()
        cfg_dir = self.config_dir(account)
        base_url = self.base_url(account, cfg_dir)

        def _error(code: ErrorCode, detail: str) -> ProbeResult:
            return ProbeResult(
                account_id=account.account_id,
                driver=self.driver_id,
                account_subject=None,
                cred_fingerprint=None,
                snapshots_by_bucket={},
                error_code=code,
                error_detail=detail,
            )

        if not _is_valid_base_url(base_url):
            return _error(ErrorCode.CONFIG_ERROR, self._base_url_error(base_url, cfg_dir))
        try:
            key_path, api_key = _read_api_key(cfg_dir, self.driver_id)
        except (FileNotFoundError, ValueError, OSError) as exc:
            return _error(ErrorCode.AUTH_ERROR, str(exc))

        fp = compute_cred_fingerprint([key_path])
        # Strip any userinfo so credentials embedded in a URL never reach the subject line.
        host = urlparse(base_url).netloc.rsplit("@", 1)[-1]
        subject = f"{self.driver_id}:{hashlib.sha256(api_key.encode('utf-8')).hexdigest()[:12]}@{host}"

        bal_url = self.balance_url(account)
        if bal_url:
            if not _is_valid_base_url(bal_url):
                return _error(ErrorCode.CONFIG_ERROR, f"{self.driver_id} balance_url {bal_url!r} is invalid")
            req = Request(
                bal_url,
                headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
                method="GET",
            )
            try:
                with urlopen(req, timeout=max(1.0, float(timeout_s))) as resp:
                    raw_body = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw_body)
            except HTTPError as exc:
                code = ErrorCode.AUTH_ERROR if exc.code in (401, 403) else ErrorCode.PROTOCOL_ERROR
                return ProbeResult(
                    account_id=account.account_id,
                    driver=self.driver_id,
                    account_subject=subject,
                    cred_fingerprint=fp,
                    snapshots_by_bucket={},
                    error_code=code,
                    error_detail=f"{self.driver_id} balance probe HTTP {exc.code}",
                )
            except (URLError, TimeoutError, OSError) as exc:
                return ProbeResult(
                    account_id=account.account_id,
                    driver=self.driver_id,
                    account_subject=subject,
                    cred_fingerprint=fp,
                    snapshots_by_bucket={},
                    error_code=ErrorCode.TIMEOUT,
                    error_detail=f"{self.driver_id} balance probe failed: {exc}",
                )
            except ValueError as exc:
                return ProbeResult(
                    account_id=account.account_id,
                    driver=self.driver_id,
                    account_subject=subject,
                    cred_fingerprint=fp,
                    snapshots_by_bucket={},
                    error_code=ErrorCode.PROTOCOL_ERROR,
                    error_detail=f"{self.driver_id} balance probe invalid JSON: {exc}",
                )
            parsed = _parse_balance_payload(data)
            if parsed is None:
                return ProbeResult(
                    account_id=account.account_id,
                    driver=self.driver_id,
                    account_subject=subject,
                    cred_fingerprint=fp,
                    snapshots_by_bucket={},
                    error_code=ErrorCode.PROTOCOL_ERROR,
                    error_detail=f"{self.driver_id} balance probe missing balance_infos",
                )
            is_avail, amount, currency = parsed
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
                        windows={},
                        ordinary_usage_allowed=bool(is_avail and amount > 0.0),
                        probe_started_at=started,
                        observed_at=now,
                        source=BALANCE_API_SOURCE,
                        balance_amount=amount,
                        balance_currency=currency,
                    )
                },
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
                    windows={},
                    ordinary_usage_allowed=True,
                    probe_started_at=started,
                    observed_at=now,
                    source=LOCAL_WINDOW_ONLY_SOURCE,
                )
            },
        )

    # --- execution ---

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
        cfg_dir = self.config_dir(account)
        base_url = self.base_url(account, cfg_dir)
        # Fail closed: without a pinned endpoint the CLI would send this vendor's token to the
        # public Anthropic API instead of the configured compatible endpoint.
        if not _is_valid_base_url(base_url):
            raise ValueError(self._base_url_error(base_url, cfg_dir))
        src_key, api_key = _read_api_key(cfg_dir, self.driver_id)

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
            "ANTHROPIC_DEFAULT_FABLE_MODEL": worker.model,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        # Only inject when non-empty: an empty value would override the CLI's own auto-compact default.
        auto_compact = self.auto_compact_window(account)
        if auto_compact:
            pinned_overrides["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = auto_compact
        pinned_overrides.update(ro_env)
        env = build_isolated_env(
            account,
            pinned_overrides=pinned_overrides,
            attempt_id=attempt_id,
            worker_mode=True,
        )
        # Never leak Anthropic API keys into a third-party worker env.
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
