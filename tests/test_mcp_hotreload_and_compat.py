"""MCP thin-shell hot reload + lock-free subprocess dispatch, the generic ``anthropic_compat`` adapter and its
``local_window_only`` closed loop, and the commit ``29cf1e8`` P2 follow-ups.

Every subprocess test pins ``PYTHONPATH`` to ``<temp code dir> : <this checkout's src>`` so the backend can never
fall back to another checkout's editable install, and all broker state lives under ``tmp_path``: nothing here
writes the real ``~/.config/agent-broker``.
"""

from __future__ import annotations

import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import textwrap
import threading
import time
from types import MappingProxyType, SimpleNamespace
from typing import Any, Iterator
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import pytest
import yaml

from agent_broker import _mcp_backend
from agent_broker import mcp_server
from agent_broker import runner as runner_mod
from agent_broker import ro_sandbox as rs
from agent_broker import tmux_status as ts
from agent_broker.adapters import COMPAT_PRESETS, ClaudeAdapter, build_default_registry
from agent_broker.adapters import anthropic_compat as compat_mod
from agent_broker.adapters.anthropic_compat import (
    COMPAT_BASE_URL_ENV,
    COMPAT_CONFIG_DIR_ENV,
    LOCAL_WINDOW_ONLY_SOURCE,
    AnthropicCompatAdapter,
)
from agent_broker.config import (
    COMPAT_DRIVERS,
    DEFAULT_DRIVER_BUCKETS,
    DEFAULT_DRIVER_DIRS,
    ConfigValidationError,
    _parse_blackout_days,
    _resolve_account_dir,
    _save_last_good_account_schedule,
    apply_account_schedule,
    parse_and_validate_config,
)
from agent_broker.dashboard import _vendor
from agent_broker.log_usage import scan_log_usage
from agent_broker.models import (
    AccountConfig,
    AttemptStatus,
    AuthIsolationConfig,
    DriverConfig,
    ErrorCode,
    ExecutionDefaults,
    ProcessState,
    ProbeResult,
    QuotaSnapshot,
    RoleMode,
    WindowUsage,
    WorkerConfig,
)
from agent_broker.db import BrokerDB
from agent_broker.proc import compute_cred_fingerprint, get_process_start_time
from agent_broker.router import (
    account_in_blackout,
    canonical_model_family,
    compute_subject_hash,
    make_quota_scope_id,
    route_turn,
)
from agent_broker.runner import BrokerService, _caller_pid, _detect_caller
from agent_broker.subscriptions import DEFAULT_PRICE_REFERENCE, Subscriptions, price_for

WORKTREE_SRC = Path(__file__).resolve().parents[1] / "src"
BACKEND_MODULE = "agent_broker._mcp_backend"
MCP_TOOL_NAMES = {
    "create_task",
    "reply_task",
    "get_result",
    "list_tasks",
    "cancel_task",
    "worktree_action",
    "engine_status",
}
COMPAT_DRIVER_IDS = ("anthropic_compat", "deepseek", "bailian", "volcengine")
#: driver -> (env prefix, default base url, default config dir, default auto compact window)
COMPAT_PRESET_SPECS = {
    "anthropic_compat": ("COMPAT", "", "~/.config/agent-broker/compat_acc01", None),
    "deepseek": ("DEEPSEEK", "https://api.deepseek.com/anthropic", "~/.config/agent-broker/deepseek_acc01", "100000"),
    "bailian": (
        "BAILIAN",
        "https://coding.dashscope.aliyuncs.com/apps/anthropic",
        "~/.config/agent-broker/bailian_acc01",
        "200000",
    ),
    "volcengine": (
        "VOLCENGINE",
        "https://ark.cn-beijing.volces.com/api/coding",
        "~/.config/agent-broker/volcengine_acc01",
        "200000",
    ),
}
#: driver -> (wide label, narrow label, filled bg, label fg, reserve bg, provider short)
COMPAT_PALETTE = {
    "deepseek": ("DeepSeek", "DS", "colour159", "colour23", "colour80", "DSK"),
    "bailian": ("Bailian", "BL", "colour222", "colour94", "colour179", "BLN"),
    "volcengine": ("Volc", "VC", "colour153", "colour24", "colour110", "VLC"),
    "anthropic_compat": ("Compat", "CP", "colour187", "colour58", "colour144", "CMP"),
}
DEFAULT_TIMEOUT_S = 120.0
APPLY_TIMEOUT_S = 600.0
TERM_GRACE_S = 1.0
GENERIC_BASE_URL = "https://compat.example/anthropic"
VENDOR_KEY = "sk-vendor-unit-test-key"
TMUX_NOW = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _no_tmux(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep caller auto-detection off the real tmux server (it would only slow tests down)."""
    monkeypatch.delenv("TMUX_PANE", raising=False)


# ---------------------------------------------------------------------------
# helpers: environment, plugins, MCP calls, backend
# ---------------------------------------------------------------------------


def _use_worktree_pythonpath(monkeypatch: pytest.MonkeyPatch, *extra_dirs: Path) -> None:
    """``PYTHONPATH = <extra dirs> : <this checkout's src> : <pre-existing entries>``.

    The checkout under test always wins over any editable install (e.g. a main-repo venv) and the
    extra dir (a temp plugin) wins over the checkout.
    """
    parts = [str(d) for d in extra_dirs] + [str(WORKTREE_SRC)]
    existing = os.environ.get("PYTHONPATH", "")
    parts.extend(p for p in existing.split(os.pathsep) if p)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(dict.fromkeys(parts)))


def _write_plugin(hot_dir: Path, body: str) -> Path:
    """Write the temp plugin: ``sitecustomize.py`` is auto-loaded by every backend subprocess."""
    hot_dir.mkdir(parents=True, exist_ok=True)
    path = hot_dir / "sitecustomize.py"
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")
    # The interpreter caches bytecode by (mtime seconds, size); a rewrite within the same second would
    # otherwise reuse the previous .pyc. Drop that cache so the test exercises the shell, not the pyc rule.
    shutil.rmtree(hot_dir / "__pycache__", ignore_errors=True)
    return path


def _install_plugin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str) -> Path:
    """Put *body* in the per-test temp plugin dir: first ``PYTHONPATH`` entry, ahead of this checkout's src."""
    path = _write_plugin(tmp_path / "hot", body)
    _use_worktree_pythonpath(monkeypatch, path.parent)
    return path


def _tag_plugin(version: str) -> str:
    """A plugin that tags ``engine_status`` with its own version and where the code was loaded from."""
    return f"""
        import agent_broker
        import agent_broker.runner as _runner
        _ORIG = _runner.BrokerService.engine_status
        def _engine_status(self, *, refresh=False):
            out = _ORIG(self, refresh=refresh)
            out["hot_plugin"] = {{
                "version": "{version}",
                "broker_file": agent_broker.__file__,
                "plugin_file": __file__,
            }}
            return out
        _runner.BrokerService.engine_status = _engine_status
    """


_NOISY_PLUGIN = r"""
import os
import subprocess
import sys
import agent_broker.runner as _runner
_ORIG = _runner.BrokerService.engine_status
def _engine_status(self, *, refresh=False):
    os.write(1, b"NOISE:raw-fd1\n")
    os.write(2, b"NOISE:raw-fd2\n")
    print("NOISE:print")
    sys.stdout.write("NOISE:sys-stdout\n")
    sys.stdout.flush()
    subprocess.run(["sh", "-c", "echo NOISE:child-stdout; echo NOISE:child-stderr >&2"], check=False)
    return _ORIG(self, refresh=refresh)
_runner.BrokerService.engine_status = _engine_status
"""
_NOISE_MARKERS = (
    "NOISE:raw-fd1",
    "NOISE:raw-fd2",
    "NOISE:print",
    "NOISE:sys-stdout",
    "NOISE:child-stdout",
    "NOISE:child-stderr",
)

_HANG_PLUGIN = r"""
import time
import agent_broker.runner as _runner
_ORIG = _runner.BrokerService.engine_status
def _engine_status(self, *, refresh=False):
    time.sleep(60)
    return _ORIG(self, refresh=refresh)
_runner.BrokerService.engine_status = _engine_status
"""

# Ignores SIGTERM (inherited by its child) and parks a child in the same process group.
_STUBBORN_PLUGIN = r"""
import os
import signal
import subprocess
import time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
import agent_broker.runner as _runner
_ORIG = _runner.BrokerService.engine_status
def _engine_status(self, *, refresh=False):
    child = subprocess.Popen(["sleep", "60"])
    with open(os.environ["MCP_TEST_CHILD_PID_FILE"], "w") as fh:
        fh.write(str(child.pid))
    time.sleep(60)
    return _ORIG(self, refresh=refresh)
_runner.BrokerService.engine_status = _engine_status
"""

_BOOT_DEATH_PLUGIN = r"""
import os
os.write(2, b"plugin: fatal boot failure\n")
os._exit(7)
"""

_BOOT_NOISE_PLUGIN = r"""
import os
os.write(1, b"NOISE:pre-entry\n")
"""


def _call_tool(mcp: Any, name: str, arguments: dict[str, Any]) -> Any:
    raw = asyncio.run(mcp.call_tool(name, arguments))
    blocks = raw.content if hasattr(raw, "content") else (raw[0] if isinstance(raw, tuple) else raw)
    text = blocks[0].text if isinstance(blocks, list) else str(blocks)
    return json.loads(text)


def _run_backend(payload: Any, *, env: dict[str, str] | None = None, timeout: float = 60.0) -> subprocess.CompletedProcess:
    """Run the real backend module once (stdin JSON -> stdout JSON), exactly like the shell does."""
    return subprocess.run(
        [sys.executable, "-m", BACKEND_MODULE],
        input=payload if isinstance(payload, str) else json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def _imported_modules(source: str) -> list[str]:
    """Every module name imported anywhere in *source* (top level or nested)."""
    names: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    return names


def _record_killpg(monkeypatch: pytest.MonkeyPatch, *, raises: bool = False) -> list[tuple[int, int]]:
    """Replace ``os.killpg`` with a recorder (no real signal is ever sent)."""
    calls: list[tuple[int, int]] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        calls.append((pgid, sig))
        if raises:
            raise ProcessLookupError(3, "No such process")

    monkeypatch.setattr(os, "killpg", _fake_killpg)
    return calls


def _record_spawns(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen]:
    """Wrap the real spawner so tests can inspect the ``Popen`` objects the shell created."""
    real_spawn = mcp_server._spawn_backend
    procs: list[subprocess.Popen] = []

    def _spawn(env: dict[str, str]) -> subprocess.Popen:
        proc = real_spawn(env)
        procs.append(proc)
        return proc

    monkeypatch.setattr(mcp_server, "_spawn_backend", _spawn)
    return procs


def _assert_gone(pid: int, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        if time.monotonic() > deadline:  # pragma: no cover - only on a real leak
            raise AssertionError(f"pid {pid} is still alive")
        time.sleep(0.05)


class _FakePipe:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FakeProc:
    """Scripted stand-in for the backend ``Popen`` (no real process is started)."""

    pid = 424243

    def __init__(
        self,
        *,
        stdout_text: str = "",
        stderr_text: str = "",
        returncode: int = 0,
        comm_error: BaseException | None = None,
        ignore_sigterm: bool = False,
    ) -> None:
        self.stdout_text = stdout_text
        self.stderr_text = stderr_text
        self.returncode: int | None = returncode if comm_error is None else None
        self.comm_error = comm_error
        self.ignore_sigterm = ignore_sigterm
        self.communicate_calls: list[tuple[str | None, float | None]] = []
        self.wait_timeouts: list[float | None] = []
        self.kills = 0
        self.stdin = self.stdout = self.stderr = _FakePipe()

    def communicate(self, input: str | None = None, timeout: float | None = None) -> tuple[str, str]:
        self.communicate_calls.append((input, timeout))
        if self.comm_error is not None:
            raise self.comm_error
        return self.stdout_text, self.stderr_text

    def wait(self, timeout: float | None = None) -> int:
        self.wait_timeouts.append(timeout)
        if self.ignore_sigterm and len(self.wait_timeouts) == 1:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
        self.returncode = -signal.SIGKILL if self.ignore_sigterm else -signal.SIGTERM
        return self.returncode

    def kill(self) -> None:
        self.kills += 1


# ---------------------------------------------------------------------------
# helpers: broker config / service fixtures
# ---------------------------------------------------------------------------


def _broker_config(
    *,
    deepseek_dir: Path,
    bailian_dir: Path,
    local_window_budget: int | None = None,
    kill_grace_seconds: int | None = None,
) -> dict[str, Any]:
    """Minimal broker config: one probe-able compat account plus two cloud-style accounts (probe off)."""
    deepseek_account: dict[str, Any] = {
        "driver": "deepseek",
        "enabled": True,
        "auth_isolation": {"mode": "isolated", "env": {"DEEPSEEK_CONFIG_DIR": str(deepseek_dir)}},
    }
    if local_window_budget is not None:
        deepseek_account["quota_overrides"] = {"default": {"local_window_budget": local_window_budget}}
    config: dict[str, Any] = {
        "schema_version": 1,
        "drivers": {
            "codex": {
                "binary": "codex",
                "enabled": True,
                "capabilities": ["read_only", "write"],
                "probe": {"enabled": False},
            },
            "bailian": {
                "binary": "claude",
                "enabled": True,
                "capabilities": ["read_only", "write"],
                "probe": {"enabled": False},
            },
            "deepseek": {
                "binary": "claude",
                "enabled": True,
                "capabilities": ["read_only", "write"],
                "allowed_models": ["deepseek-chat", "deepseek-reasoner"],
            },
        },
        "accounts": {
            "codex_acc01": {"driver": "codex", "enabled": True},
            "bailian_acc01": {
                "driver": "bailian",
                "enabled": True,
                "auth_isolation": {"mode": "isolated", "env": {"BAILIAN_CONFIG_DIR": str(bailian_dir)}},
            },
            "deepseek_acc01": deepseek_account,
        },
        "workers": {
            "codex_acc01": {"account": "codex_acc01", "quota_bucket": "default", "model": "gpt-6.3-astra"},
            "bailian_acc01": {"account": "bailian_acc01", "quota_bucket": "default", "model": "qwen3-coder-plus"},
            "deepseek_acc01": {
                "account": "deepseek_acc01",
                "quota_bucket": "default",
                "model": "deepseek-chat",
                "effort": "high",
            },
        },
        "roles": {
            "explore": {"pool": "large_context", "mode": "read_only"},
            "implement": {"pool": "execution", "mode": "write"},
        },
        "pools": {
            "large_context": {"tiers": [{"name": "primary", "workers": ["deepseek_acc01"]}]},
            "execution": {"tiers": [{"name": "primary", "workers": ["deepseek_acc01"]}]},
        },
    }
    if kill_grace_seconds is not None:
        config["defaults"] = {"execution": {"kill_grace_seconds": kill_grace_seconds}}
    return config


def _make_config_dirs(root: Path) -> dict[str, Path]:
    dirs = {"deepseek": root / "deepseek_cfg", "bailian": root / "bailian_cfg"}
    dirs["deepseek"].mkdir(parents=True)
    (dirs["deepseek"] / "api_key").write_text("sk-deepseek-unit-test-key\n", encoding="utf-8")
    dirs["bailian"].mkdir(parents=True)
    return dirs


def _write_broker_config(cfg_path: Path, dirs: dict[str, Path], **config_kwargs: Any) -> Path:
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        yaml.safe_dump(_broker_config(deepseek_dir=dirs["deepseek"], bailian_dir=dirs["bailian"], **config_kwargs)),
        encoding="utf-8",
    )
    os.chmod(cfg_path, 0o600)
    return cfg_path


@pytest.fixture
def shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Isolated broker state for thin-shell (``create_mcp_server()`` without a service) tests."""
    for var in ("AGENT_BROKER_WORKER", "AGENT_BROKER_PARENT_PID"):
        monkeypatch.delenv(var, raising=False)
    dirs = _make_config_dirs(tmp_path / "acct")
    cfg_path = _write_broker_config(tmp_path / "cfg" / "config.yaml", dirs)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setenv("AGENT_BROKER_CONFIG", str(cfg_path))
    monkeypatch.setenv("AGENT_BROKER_STATE_DIR", str(state_dir))
    _use_worktree_pythonpath(monkeypatch)
    return SimpleNamespace(config_path=cfg_path, state_dir=state_dir)


def _init_git_repo(path: Path) -> Path:
    """Throwaway fixture repo (same helper shape as the other broker test modules)."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _install_clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """Freeze ``time.time()`` broker-wide so leases, TTLs, cooldowns and attempts share one clock."""
    clock = _Clock(1_800_000_000.0)
    monkeypatch.setattr(time, "time", clock)
    return clock


def _compat_service(tmp_path: Path, *, registry: Any = None, **config_kwargs: Any) -> tuple[BrokerService, Any]:
    dirs = _make_config_dirs(tmp_path / "acct")
    cfg_path = _write_broker_config(tmp_path / "cfg" / "config.yaml", dirs, **config_kwargs)
    svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state", registry=registry)
    cfg, warnings = svc.load_config()
    assert warnings == []
    return svc, cfg


def _rows(svc: BrokerService, table: str) -> list[dict[str, Any]]:
    with svc.db.readonly() as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]


def _routing_state(svc: BrokerService, cfg: Any, now: float) -> Any:
    with svc.db.readonly() as conn:
        return svc.db.build_routing_state(conn, cfg, now)


def _claim_and_run(
    svc: BrokerService, cfg: Any, task_id: str, now: float, runner: SimpleNamespace | None = None
) -> str:
    """Claim turn 1 and move it to `running`. Pass *runner* when the attempt must look genuinely in flight."""
    pid, start_time = (runner.pid, runner.start_time) if runner else (os.getpid(), "0")
    claim = svc.db.claim_attempt(cfg, task_id, 1, pid, start_time, now=now)
    assert claim.claimed and claim.attempt_id
    assert svc.db.cas_start_running(claim.attempt_id, pid, start_time, 3600, now=now)[0]
    return claim.attempt_id


@pytest.fixture
def live_runner() -> Iterator[SimpleNamespace]:
    """A real, alive stand-in runner process: `reap_stale_attempts` then treats an attempt as in flight.

    Attempts never point at the test process itself, so no reaper code path can ever signal pytest.
    """
    proc = subprocess.Popen(["sleep", "120"])
    start_time = get_process_start_time(proc.pid)
    assert start_time
    try:
        yield SimpleNamespace(pid=proc.pid, start_time=start_time)
    finally:
        proc.kill()
        proc.wait(timeout=10)


def _new_explore_task(svc: BrokerService, repo: Path) -> dict[str, Any]:
    return svc.create_task(role="explore", prompt="unit-test prompt", workdir=str(repo))


def _worker(status: dict[str, Any], worker_id: str) -> dict[str, Any]:
    return next(w for w in status["workers"] if w["worker_id"] == worker_id)


def _compat_account(
    adapter: AnthropicCompatAdapter,
    cfg_dir: Path,
    *,
    env: dict[str, str] | None = None,
    mode: str = "isolated",
) -> AccountConfig:
    iso_env: dict[str, str] = {}
    if mode == "isolated":
        iso_env[f"{adapter.env_prefix}_CONFIG_DIR"] = str(cfg_dir)
    if not adapter.default_base_url:
        iso_env[COMPAT_BASE_URL_ENV] = GENERIC_BASE_URL
    iso_env.update(env or {})
    return AccountConfig(
        account_id=f"{adapter.driver_id}_acc01",
        driver=adapter.driver_id,
        auth_isolation=AuthIsolationConfig(mode=mode, env=iso_env),
    )


def _lw_worker(
    driver: str,
    *,
    used: int,
    budget: int,
    freshness: str = "stale",
    error: str | None = None,
) -> dict[str, Any]:
    """An ``engine_status`` worker entry exactly as ``runner.engine_status`` emits it for a compat driver."""
    return {
        "worker_id": f"{driver}_acc01",
        "enabled": True,
        "account": f"{driver}_acc01",
        "driver": driver,
        "quota_key": f"{driver}_acc01:default",
        "quota_source": LOCAL_WINDOW_ONLY_SOURCE,
        "freshness": freshness,
        "windows": {},
        "local_window": {"used": used, "budget": budget},
        "last_probe_error": error,
    }


# ===========================================================================
# 1. MCP hot reload + lock-free stateless subprocess dispatch
# ===========================================================================


def test_backend_never_imports_mcp_and_the_shell_imports_no_backend_nor_locks() -> None:
    backend_src = (WORKTREE_SRC / "agent_broker" / "_mcp_backend.py").read_text(encoding="utf-8")
    shell_src = (WORKTREE_SRC / "agent_broker" / "mcp_server.py").read_text(encoding="utf-8")

    # 1) backend source: no `mcp` SDK and no `mcp_server` import anywhere (incl. nested imports)
    imported = _imported_modules(backend_src)
    assert not [m for m in imported if m == "mcp" or m.startswith("mcp.") or m.endswith("mcp_server")]
    assert sorted(_mcp_backend.WHITELISTED_METHODS) == sorted(MCP_TOOL_NAMES)

    # 2) dispatch layer introduces no locks (no threading/fcntl/Lock anywhere)
    for src in (backend_src, shell_src):
        assert not [m for m in _imported_modules(src) if m in ("threading", "fcntl", "_thread", "multiprocessing")]
        assert not re.search(r"\bLock\(|\bflock\(", src)
    assert mcp_server.MCP_DEFAULT_TIMEOUT_S == DEFAULT_TIMEOUT_S
    assert mcp_server.MCP_APPLY_TIMEOUT_S == APPLY_TIMEOUT_S
    assert mcp_server.MCP_TERM_GRACE_SECONDS == TERM_GRACE_S


def test_backend_answers_without_ever_loading_the_mcp_sdk(shell: SimpleNamespace) -> None:
    probe = (
        "import json, sys\n"
        "from agent_broker import _mcp_backend as b\n"
        "out = json.loads(b.handle(b'{\"method\": \"list_tasks\"}'))\n"
        "print(json.dumps({'out': out, "
        "'mcp': [m for m in sys.modules if m == 'mcp' or m.startswith('mcp.')], "
        "'mcp_server': 'agent_broker.mcp_server' in sys.modules}))\n"
    )
    res = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == {"out": {"tasks": []}, "mcp": [], "mcp_server": False}

    # importing the shell itself loads no backend module at all
    probe = (
        "import json, sys\n"
        "import agent_broker.mcp_server\n"
        "print(json.dumps(sorted(m for m in sys.modules if m.startswith('agent_broker.'))))\n"
    )
    res = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == ["agent_broker.mcp_server"]


def test_hot_reload_picks_up_new_code_and_config_without_rebuilding_mcp_server(
    shell: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hot_dir = tmp_path / "hot"
    _install_plugin(monkeypatch, tmp_path, _tag_plugin("v1"))  # temp plugin dir, then this checkout's src
    mcp = mcp_server.create_mcp_server()  # built ONCE; never rebuilt below
    assert {t.name for t in mcp._tool_manager.list_tools()} == MCP_TOOL_NAMES

    first = _call_tool(mcp, "engine_status", {})
    assert first["hot_plugin"]["version"] == "v1"
    # The backend loads THIS checkout (never another checkout's editable install) plus the temp plugin.
    assert Path(first["hot_plugin"]["broker_file"]).resolve() == (WORKTREE_SRC / "agent_broker" / "__init__.py").resolve()
    assert Path(first["hot_plugin"]["plugin_file"]).resolve().parent == hot_dir.resolve()

    # 1) code change on disk -> visible on the very next call through the same MCP instance
    _write_plugin(hot_dir, _tag_plugin("v2-rewritten"))
    assert _call_tool(mcp, "engine_status", {})["hot_plugin"]["version"] == "v2-rewritten"

    # 2) config change on disk -> likewise (published as a new config generation)
    cfg = yaml.safe_load(shell.config_path.read_text(encoding="utf-8"))
    cfg["workers"]["deepseek_acc01"]["effort"] = "low"
    shell.config_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    third = _call_tool(mcp, "engine_status", {})
    assert third["hot_plugin"]["version"] == "v2-rewritten"
    assert _worker(first, "deepseek_acc01")["effort"] == "high"
    assert _worker(third, "deepseek_acc01")["effort"] == "low"
    assert third["config_generation"] == first["config_generation"] + 1


def test_eight_threads_share_one_mcp_server_without_locks_or_frame_mixing(
    shell: SimpleNamespace, tmp_path: Path
) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    mcp = mcp_server.create_mcp_server()
    errors: list[BaseException] = []

    def _one(thread_idx: int) -> list[dict[str, Any]]:
        try:
            created_all = []
            for round_idx in range(2):
                title = f"conc-{thread_idx}-{round_idx}"
                created = _call_tool(
                    mcp,
                    "create_task",
                    {"role": "explore", "prompt": "p", "workdir": str(repo), "title": title, "caller": f"CT{thread_idx}"},
                )
                assert created["title"] == title and created["caller"] == f"CT{thread_idx}", created
                got = _call_tool(mcp, "get_result", {"task_id": created["task_id"]})
                assert got["task_id"] == created["task_id"] and got["turn_id"] == 1, got
                created_all.append(created)
            return created_all
        except BaseException as exc:  # pragma: no cover - reported through `errors`
            errors.append(exc)
            return []

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_one, range(8)))
    assert errors == []

    created = [c for batch in results for c in batch]
    assert len(created) == 16
    # Zero frame mixing: ids and markers are unique and every response carried its own request's markers.
    assert len({c["task_id"] for c in created}) == 16 and len({c["title"] for c in created}) == 16
    listed = {t["task_id"]: t["title"] for t in _call_tool(mcp, "list_tasks", {"limit": 100})["tasks"]}
    assert listed == {c["task_id"]: c["title"] for c in created}


def test_backend_os_fd1_noise_never_pollutes_json(
    shell: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hot_dir = _install_plugin(monkeypatch, tmp_path, _NOISY_PLUGIN).parent

    # (a) raw backend protocol: stdout is exactly one JSON document, every noise line went to stderr
    res = _run_backend({"method": "engine_status", "kwargs": {}})
    assert res.returncode == 0
    parsed = json.loads(res.stdout)  # strict: the WHOLE stdout must be one JSON document
    assert "workers" in parsed and "NOISE" not in res.stdout
    for marker in _NOISE_MARKERS:
        assert marker in res.stderr, marker

    # (b) same guarantee end to end through the MCP shell
    status = _call_tool(mcp_server.create_mcp_server(), "engine_status", {})
    assert "workers" in status and "NOISE" not in json.dumps(status)


def test_dispatch_forwards_parent_pid_and_timeouts_are_tiered(
    shell: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeProc(stdout_text='{"ok": true}\n')
    envs: list[dict[str, str]] = []

    def _spawn(env: dict[str, str]) -> _FakeProc:
        envs.append(env)
        return fake

    monkeypatch.setattr(mcp_server, "_spawn_backend", _spawn)
    monkeypatch.setattr(os, "getppid", lambda: 424242)  # the "host CLI" as seen by the shell
    mcp = mcp_server.create_mcp_server()

    assert _call_tool(mcp, "worktree_action", {"task_id": "t-0000000000", "action": "apply"}) == {"ok": True}
    assert fake.communicate_calls[-1][1] == APPLY_TIMEOUT_S
    assert _call_tool(mcp, "worktree_action", {"task_id": "t-0000000000", "action": "diff"}) == {"ok": True}
    assert fake.communicate_calls[-1][1] == DEFAULT_TIMEOUT_S
    assert _call_tool(mcp, "engine_status", {}) == {"ok": True}
    assert fake.communicate_calls[-1][1] == DEFAULT_TIMEOUT_S

    # The request rides on stdin (never on the command line); the host CLI's PID is forwarded.
    request = json.loads(fake.communicate_calls[0][0] or "{}")
    assert request["method"] == "worktree_action"
    assert request["kwargs"]["action"] == "apply" and request["kwargs"]["task_id"] == "t-0000000000"
    assert fake.communicate_calls[2][0] == '{"method": "engine_status", "kwargs": {"refresh": false}}'
    assert len(envs) == 3
    assert all(env["AGENT_BROKER_PARENT_PID"] == "424242" for env in envs)  # == os.getppid() inside the shell
    assert all(env["AGENT_BROKER_CONFIG"] == os.environ["AGENT_BROKER_CONFIG"] for env in envs)  # env passed through


def test_dispatch_spawn_failure_and_unexpected_errors_return_task_failed(
    shell: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) OSError while spawning (interpreter path is gone) -> structured task_failed, never an exception
    gone = str(tmp_path / "no-such-python")
    with pytest.raises(OSError) as caught:
        subprocess.Popen([gone])
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(mcp_server, "_backend_command", lambda: [gone])
        assert json.loads(mcp_server._dispatch_subprocess("engine_status", {})) == {
            "error_code": "task_failed",
            "detail": f"MCP backend spawn failed: {caught.value}",
        }

    # 2) an I/O OSError while talking to the backend -> task_failed, and the orphan is killed + reaped
    fake = _FakeProc(comm_error=OSError("broken pipe"))
    monkeypatch.setattr(mcp_server, "_spawn_backend", lambda env: fake)
    killpg = _record_killpg(monkeypatch)
    assert json.loads(mcp_server._dispatch_subprocess("engine_status", {})) == {
        "error_code": "task_failed",
        "detail": "MCP backend I/O failed: broken pipe",
    }
    assert killpg == [(fake.pid, signal.SIGTERM)] and fake.wait_timeouts == [TERM_GRACE_S]
    assert fake.returncode == -signal.SIGTERM
    assert fake.stdin.closed and fake.stdout.closed and fake.stderr.closed

    # 3) anything else unexpected inside the dispatch layer is still structured JSON (never raises)
    fake = _FakeProc(comm_error=RuntimeError("unexpected"))
    monkeypatch.setattr(mcp_server, "_spawn_backend", lambda env: fake)
    assert json.loads(mcp_server._dispatch_subprocess("engine_status", {})) == {
        "error_code": "task_failed",
        "detail": "MCP backend dispatch failed: unexpected",
    }
    assert json.loads(mcp_server._dispatch_subprocess("engine_status", object()))["error_code"] == "task_failed"

    # 4) a non-dict kwargs is sent as an empty argument set instead of failing the call
    fake = _FakeProc(stdout_text='{"tasks": []}\n')
    monkeypatch.setattr(mcp_server, "_spawn_backend", lambda env: fake)
    assert json.loads(mcp_server._dispatch_subprocess("list_tasks", None)) == {"tasks": []}  # type: ignore[arg-type]
    assert fake.communicate_calls[-1][0] == '{"method": "list_tasks", "kwargs": {}}'


def test_dispatch_nonzero_exit_and_invalid_stdout_return_task_failed(
    shell: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) the backend dies before it can answer -> task_failed carrying a stderr excerpt
    _install_plugin(monkeypatch, tmp_path, _BOOT_DEATH_PLUGIN)
    assert _call_tool(mcp_server.create_mcp_server(), "engine_status", {}) == {
        "error_code": "task_failed",
        "detail": "MCP backend engine_status exited with code 7: plugin: fatal boot failure",
    }

    # 2) Known boundary: a write FLUSHED to the real stdout BEFORE the backend's entry redirect
    #    (interpreter startup) can reach the JSON channel. The strict one-JSON-document contract turns
    #    it into a loud task_failed instead of silently returning garbage.
    _install_plugin(monkeypatch, tmp_path, _BOOT_NOISE_PLUGIN)
    res = _call_tool(mcp_server.create_mcp_server(), "engine_status", {})
    assert res["error_code"] == "task_failed"
    assert "returned invalid JSON" in res["detail"] and "NOISE:pre-entry" in res["detail"]

    # 3) scripted variants: long stderr is truncated to its tail; non-object stdout is rejected
    monkeypatch.setattr(mcp_server, "MCP_STDERR_SUMMARY_MAX", 40)
    long_stderr = "E" * 31 + "-tail-of-traceback"
    fake = _FakeProc(returncode=3, stderr_text=long_stderr)
    monkeypatch.setattr(mcp_server, "_spawn_backend", lambda env: fake)
    assert json.loads(mcp_server._dispatch_subprocess("engine_status", {})) == {
        "error_code": "task_failed",
        "detail": "MCP backend engine_status exited with code 3: ..." + long_stderr[-40:],
    }
    for bad_stdout in ("not json at all", "[]", "null", '"a string"'):
        fake = _FakeProc(stdout_text=bad_stdout, stderr_text="Traceback: boom")
        monkeypatch.setattr(mcp_server, "_spawn_backend", lambda env: fake)
        res = json.loads(mcp_server._dispatch_subprocess("engine_status", {}))
        assert res["error_code"] == "task_failed", bad_stdout
        assert "returned invalid JSON" in res["detail"] and "Traceback: boom" in res["detail"], bad_stdout

    # 4) a valid document is returned minus the pipe-framing newline: byte-identical to the in-process path
    document = _mcp_backend.dumps({"tasks": []})
    fake = _FakeProc(stdout_text=document + "\n")
    monkeypatch.setattr(mcp_server, "_spawn_backend", lambda env: fake)
    assert mcp_server._dispatch_subprocess("list_tasks", {"limit": 5}) == document


def test_dispatch_timeout_sequence_is_sigterm_wait_sigkill_reap(
    shell: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    timeout_json = {"error_code": "timeout", "detail": "MCP backend 'engine_status' timed out after 120s"}

    # 1) backend ignores SIGTERM: SIGTERM -> wait(grace) -> SIGKILL -> wait(reap bound); pipes closed
    fake = _FakeProc(comm_error=subprocess.TimeoutExpired(cmd="fake", timeout=1.0), ignore_sigterm=True)
    monkeypatch.setattr(mcp_server, "_spawn_backend", lambda env: fake)
    killpg = _record_killpg(monkeypatch)
    assert json.loads(mcp_server._dispatch_subprocess("engine_status", {})) == timeout_json
    assert killpg == [(fake.pid, signal.SIGTERM), (fake.pid, signal.SIGKILL)]
    assert fake.wait_timeouts == [TERM_GRACE_S, mcp_server.MCP_REAP_TIMEOUT_S]
    assert fake.returncode == -signal.SIGKILL and fake.kills == 1
    assert fake.stdin.closed and fake.stdout.closed and fake.stderr.closed

    # 2) backend honours SIGTERM: reaped within the grace, no SIGKILL escalation
    fake = _FakeProc(comm_error=subprocess.TimeoutExpired(cmd="fake", timeout=1.0))
    monkeypatch.setattr(mcp_server, "_spawn_backend", lambda env: fake)
    killpg = _record_killpg(monkeypatch)
    assert json.loads(mcp_server._dispatch_subprocess("list_tasks", {"limit": 1}))["error_code"] == "timeout"
    assert killpg == [(fake.pid, signal.SIGTERM)]
    assert fake.wait_timeouts == [TERM_GRACE_S] and fake.returncode == -signal.SIGTERM and fake.kills == 0

    # 3) killpg fails (group already gone): falls back to killing the leader, still reaps
    fake = _FakeProc(comm_error=subprocess.TimeoutExpired(cmd="fake", timeout=1.0))
    monkeypatch.setattr(mcp_server, "_spawn_backend", lambda env: fake)
    killpg = _record_killpg(monkeypatch, raises=True)
    assert json.loads(mcp_server._dispatch_subprocess("engine_status", {})) == timeout_json
    assert len(killpg) == 1 and fake.kills == 1 and fake.returncode == -signal.SIGTERM

    # 4) `wait` itself failing (OSError) never surfaces as an exception either
    def _wait_boom(timeout: float | None = None) -> int:
        raise OSError("wait failed")

    fake = _FakeProc(comm_error=subprocess.TimeoutExpired(cmd="fake", timeout=1.0))
    fake.wait = _wait_boom  # type: ignore[method-assign]
    monkeypatch.setattr(mcp_server, "_spawn_backend", lambda env: fake)
    assert json.loads(mcp_server._dispatch_subprocess("engine_status", {})) == timeout_json
    assert fake.stdin.closed and fake.stdout.closed and fake.stderr.closed


def test_dispatch_reaps_the_whole_process_group_on_real_timeout(
    shell: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) polite backend: SIGTERM to the group is enough; the leader is reaped (no zombie) afterwards
    _install_plugin(monkeypatch, tmp_path, _HANG_PLUGIN)
    monkeypatch.setattr(mcp_server, "MCP_DEFAULT_TIMEOUT_S", 1.0)
    spawned = _record_spawns(monkeypatch)
    started = time.monotonic()
    res = _call_tool(mcp_server.create_mcp_server(), "engine_status", {})
    assert time.monotonic() - started < 30  # never waited for the 60 s hang
    assert res == {"error_code": "timeout", "detail": "MCP backend 'engine_status' timed out after 1s"}
    polite = spawned[0]
    assert polite.returncode == -signal.SIGTERM  # negative => died from that signal, and was reaped
    with pytest.raises(ChildProcessError):
        os.waitpid(polite.pid, os.WNOHANG)  # already reaped: no zombie left behind
    with pytest.raises(ProcessLookupError):
        os.killpg(polite.pid, 0)  # ... and its process group is gone

    # 2) stubborn backend (ignores SIGTERM, exactly like its parked child): SIGTERM -> 1.0 s -> SIGKILL
    child_pid_file = tmp_path / "child.pid"
    monkeypatch.setenv("MCP_TEST_CHILD_PID_FILE", str(child_pid_file))
    _install_plugin(monkeypatch, tmp_path, _STUBBORN_PLUGIN)
    monkeypatch.setattr(mcp_server, "MCP_DEFAULT_TIMEOUT_S", 1.5)
    started = time.monotonic()
    res = _call_tool(mcp_server.create_mcp_server(), "engine_status", {})
    elapsed = time.monotonic() - started
    stubborn = spawned[1]
    assert res["error_code"] == "timeout"
    assert stubborn.returncode == -signal.SIGKILL
    assert elapsed >= 1.5 + TERM_GRACE_S - 0.3  # the SIGTERM grace was honoured first...
    assert elapsed < 1.5 + TERM_GRACE_S + 5.0  # ...but never the 60 s hang
    child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    _assert_gone(stubborn.pid)
    _assert_gone(child_pid)  # the whole group was signalled, so the parked child died too


def test_backend_worker_guard_and_request_validation(
    shell: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) AGENT_BROKER_WORKER=1 -> permission_error with exit code 0 (in a real backend process) ...
    guard_json = {"error_code": "permission_error", "detail": "MCP backend disabled inside worker"}
    res = _run_backend({"method": "list_tasks"}, env=dict(os.environ, AGENT_BROKER_WORKER="1"))
    assert res.returncode == 0 and res.stderr == ""
    assert json.loads(res.stdout) == guard_json

    # ... and in process, before anything is even parsed
    monkeypatch.setenv("AGENT_BROKER_WORKER", "1")
    assert json.loads(_mcp_backend.handle(b"garbage that is not even JSON")) == guard_json
    # the resident shell keeps its own guard: ZERO tools inside a worker
    assert mcp_server.create_mcp_server()._tool_manager.list_tools() == []
    monkeypatch.delenv("AGENT_BROKER_WORKER")

    # 2) unknown method / malformed request -> config_error (the whitelist is the only way in)
    for raw, fragment in (
        (b"not json", "invalid request JSON"),
        (b"", "invalid request JSON"),
        (b"[]", "must be a JSON object"),
        (b"{}", "unknown method None"),
        (b'{"method": "rm_rf"}', "unknown method 'rm_rf'"),
        (b'{"method": "__init__"}', "unknown method"),
        (b'{"method": "list_tasks", "kwargs": []}', "kwargs must be a JSON object"),
        (b'{"method": "list_tasks", "kwargs": "limit=1"}', "kwargs must be a JSON object"),
    ):
        out = json.loads(_mcp_backend.handle(raw))
        assert out["error_code"] == "config_error" and fragment in out["detail"], raw
    allowed = (
        "unknown method 'rm_rf'; allowed: cancel_task, create_task, engine_status, get_result, "
        "list_tasks, reply_task, worktree_action"
    )
    assert _run_backend({"method": "rm_rf"}).stdout == _mcp_backend.dumps(
        {"error_code": "config_error", "detail": allowed}
    ) + "\n"

    # 3) exception mapping in process (the `shell` fixture keeps the default BrokerService on tmp state)
    assert json.loads(_mcp_backend.handle(b'{"method": "list_tasks", "kwargs": null}')) == {"tasks": []}
    assert json.loads(_mcp_backend.handle(b'{"method": "list_tasks", "kwargs": {"limit": 1}}')) == {"tasks": []}
    out = json.loads(_mcp_backend.handle(b'{"method": "get_result", "kwargs": {"task_id": "t-0000000000"}}'))
    assert out == {"error_code": "task_failed", "detail": "Task t-0000000000 not found"}  # BrokerDBError.code
    out = json.loads(_mcp_backend.handle(b'{"method": "create_task", "kwargs": {}}'))
    assert out["error_code"] == "task_failed" and "create_task" in out["detail"]  # any other Exception


def test_broker_db_error_keeps_its_error_code_through_the_subprocess(
    shell: SimpleNamespace, tmp_path: Path
) -> None:
    mcp = mcp_server.create_mcp_server()
    repo = _init_git_repo(tmp_path / "repo")
    assert _call_tool(mcp, "create_task", {"role": "no_such_role", "prompt": "p", "workdir": str(repo)}) == {
        "error_code": "config_error",
        "detail": "Unknown role 'no_such_role'",
    }
    assert _call_tool(mcp, "worktree_action", {"task_id": "t-0000000000", "action": "bogus"}) == {
        "error_code": "permission_error",
        "detail": "Unknown worktree_action 'bogus'",
    }
    not_found = {"error_code": "task_failed", "detail": "Task t-0000000000 not found"}
    assert _call_tool(mcp, "cancel_task", {"task_id": "t-0000000000"}) == not_found
    assert _call_tool(mcp, "get_result", {"task_id": "t-0000000000"}) == not_found

    # success: both dispatch modes emit the same document shape, 2-space indented like before
    arguments = {"role": "explore", "prompt": "p", "workdir": str(repo), "title": "both modes"}
    via_subprocess = _call_tool(mcp, "create_task", arguments)
    svc = BrokerService(config_path=shell.config_path, state_dir=shell.state_dir)
    in_process = _call_tool(mcp_server.create_mcp_server(svc), "create_task", arguments)
    stable = ("turn_id", "role", "mode", "title", "caller", "step", "requested_worker", "run_command")
    assert set(via_subprocess) == set(in_process) >= set(stable)
    assert {k: via_subprocess[k] for k in stable if k != "run_command"} == {
        k: in_process[k] for k in stable if k != "run_command"
    }
    assert via_subprocess["run_command"] == f"agent-broker run {via_subprocess['task_id']} 1"
    raw = asyncio.run(mcp.call_tool("get_result", {"task_id": via_subprocess["task_id"]}))
    again = _call_tool(mcp, "get_result", {"task_id": via_subprocess["task_id"]})
    assert raw.content[0].text == json.dumps(again, ensure_ascii=False, indent=2)  # byte-identical to in-process


def test_parent_pid_is_forwarded_and_names_the_real_caller(
    shell: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A stand-in for the host CLI: `ps -o comm=` reports its executable path, whose basename names the planner.
    host_cli = tmp_path / "hostbin" / "codex"
    host_cli.parent.mkdir()
    host_cli.symlink_to(shutil.which("sleep") or "/bin/sleep")
    host = subprocess.Popen([str(host_cli), "60"])
    try:
        monkeypatch.setattr(os, "getppid", lambda: host.pid)  # what the shell sees as ITS parent
        repo = _init_git_repo(tmp_path / "repo")
        created = _call_tool(
            mcp_server.create_mcp_server(),
            "create_task",
            {"role": "explore", "prompt": "p", "workdir": str(repo), "title": "pid probe"},
        )
        # Inside the backend os.getppid() is only the python shell; the label still names the host CLI.
        assert created["caller"] == "repo(Codex)"
    finally:
        host.kill()
        host.wait(timeout=10)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("4242", 4242),
        (" 4242 ", 4242),
        ("007", 7),
        ("", 111),
        ("abc", 111),
        ("0", 111),
        ("-5", 111),
        ("1.5", 111),
        ("12px", 111),
        ("９" * 5000, 111),
    ],
)
def test_caller_pid_prefers_a_valid_parent_pid_env_otherwise_getppid(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: int
) -> None:
    monkeypatch.setattr(os, "getppid", lambda: 111)
    monkeypatch.setenv("AGENT_BROKER_PARENT_PID", raw)
    assert _caller_pid() == expected
    monkeypatch.delenv("AGENT_BROKER_PARENT_PID")
    assert _caller_pid() == 111


def test_detect_caller_queries_ps_for_the_forwarded_parent_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        asked.append(cmd)
        return SimpleNamespace(returncode=0, stdout="claude\n")

    monkeypatch.delenv("AGENT_BROKER_PARENT_PID", raising=False)
    monkeypatch.setattr(os, "getppid", lambda: 111)
    monkeypatch.setattr(runner_mod, "_read_claude_planner_name", lambda: "Claude")
    monkeypatch.setattr(runner_mod.subprocess, "run", _fake_run)

    assert _detect_caller(Path("/tmp/proj"), None) == "proj(Claude)"
    monkeypatch.setenv("AGENT_BROKER_PARENT_PID", "4242")
    assert _detect_caller(Path("/tmp/proj"), None) == "proj(Claude)"
    monkeypatch.setenv("AGENT_BROKER_PARENT_PID", "not-a-pid")
    assert _detect_caller(Path("/tmp/proj"), None) == "proj(Claude)"
    assert asked == [
        ["ps", "-o", "comm=", "-p", "111"],
        ["ps", "-o", "comm=", "-p", "4242"],
        ["ps", "-o", "comm=", "-p", "111"],
    ]
    # an explicit caller label wins outright: no process inspection at all
    assert _detect_caller(Path("/tmp/proj"), "topic") == "topic"
    assert len(asked) == 3


# ===========================================================================
# 2. AnthropicCompatAdapter: presets, resolution, probe, isolated execution
# ===========================================================================


def test_compat_presets_are_registered_with_the_plan_defaults() -> None:
    reg = build_default_registry()
    assert tuple(a.driver_id for a in COMPAT_PRESETS) == COMPAT_DRIVER_IDS
    for driver_id, (prefix, base_url, config_dir, auto_compact) in COMPAT_PRESET_SPECS.items():
        adapter = reg.get(driver_id)
        assert isinstance(adapter, AnthropicCompatAdapter)
        assert (adapter.driver_id, adapter.env_prefix) == (driver_id, prefix)
        assert adapter.default_base_url == base_url
        assert adapter.default_config_dir == Path(config_dir)
        assert adapter.default_auto_compact_window == auto_compact
        assert adapter.declared_buckets == frozenset({"default"}) == reg.driver_buckets()[driver_id]
    # config.py mirrors the adapter defaults and marks exactly these drivers as compat drivers
    assert COMPAT_DRIVERS == frozenset(COMPAT_DRIVER_IDS)
    for driver_id, (prefix, _base_url, config_dir, _auto_compact) in COMPAT_PRESET_SPECS.items():
        assert DEFAULT_DRIVER_BUCKETS[driver_id] == frozenset({"default"})
        assert DEFAULT_DRIVER_DIRS[driver_id] == (f"{prefix}_CONFIG_DIR", config_dir)
    assert (COMPAT_CONFIG_DIR_ENV, COMPAT_BASE_URL_ENV) == ("COMPAT_CONFIG_DIR", "COMPAT_BASE_URL")


def test_compat_builtin_holds_are_inert_placeholders(tmp_path: Path) -> None:
    dirs = _make_config_dirs(tmp_path)
    text = yaml.safe_dump(_broker_config(deepseek_dir=dirs["deepseek"], bailian_dir=dirs["bailian"]))
    # the built-in bucket table alone (no adapter registry) already knows the compat drivers
    cfg = parse_and_validate_config(text)
    assert cfg == parse_and_validate_config(text, driver_buckets=build_default_registry().driver_buckets())
    override = cfg.accounts["deepseek_acc01"].quota_overrides["default"]
    assert (override.inflight_hold_5h_pct, override.inflight_hold_7d_pct) == (0.0, 0.0)  # no measured hold
    assert override.inflight_hold_5h_explicit is False and override.inflight_hold_7d_explicit is False
    assert override.local_window_budget is None  # -> defaults.quota.local_window_budget
    assert (cfg.quota_defaults.local_window_budget, cfg.quota_defaults.local_window_seconds) == (20, 18000)


@pytest.mark.parametrize("driver_id", COMPAT_DRIVER_IDS)
def test_compat_config_dir_resolution_matches_the_config_validator(driver_id: str, tmp_path: Path) -> None:
    adapter = build_default_registry().get(driver_id)
    own, shared = tmp_path / "own", tmp_path / "shared"
    own_key, default_dir = f"{adapter.env_prefix}_CONFIG_DIR", adapter.default_config_dir.expanduser().resolve()

    def _account(mode: str, env: dict[str, str]) -> AccountConfig:
        return AccountConfig(
            account_id="a1", driver=driver_id, auth_isolation=AuthIsolationConfig(mode=mode, env=env)
        )

    def _both_keys(own_value: str, shared_value: str) -> dict[str, str]:
        # For the generic driver the "own" key IS the shared key: the own value then simply wins.
        return {COMPAT_CONFIG_DIR_ENV: shared_value, own_key: own_value}

    # isolated: the vendor's own key wins over the shared one, which wins over the built-in default
    assert adapter.config_dir(_account("isolated", _both_keys(str(own), str(shared)))) == own
    assert adapter.config_dir(_account("isolated", {COMPAT_CONFIG_DIR_ENV: str(shared)})) == shared
    assert adapter.config_dir(_account("isolated", {"UNRELATED": "x"})) == default_dir
    # default mode ignores both env keys, exactly like config._resolve_account_dir
    assert adapter.config_dir(_account("default", _both_keys(str(own), str(shared)))) == default_dir
    # the adapter directory and the validator's collision-check directory are always the same real path
    for env in (
        {own_key: str(own)},
        {COMPAT_CONFIG_DIR_ENV: str(shared)},
        _both_keys(str(own), str(shared)),
        {own_key: str(own), f"{adapter.env_prefix}_BASE_URL": "https://ignored.example"},
    ):
        iso = AuthIsolationConfig(mode="isolated", env=env)
        assert _resolve_account_dir(driver_id, iso) == os.path.realpath(
            str(adapter.config_dir(AccountConfig(account_id="a1", driver=driver_id, auth_isolation=iso)))
        )


def _two_deepseek_accounts_config(env_a: dict[str, str], env_b: dict[str, str]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "drivers": {"deepseek": {"binary": "claude", "enabled": True, "capabilities": ["read_only", "write"]}},
        "accounts": {
            "deepseek_acc01": {
                "driver": "deepseek",
                "enabled": True,
                "auth_isolation": {"mode": "isolated", "env": env_a},
            },
            "deepseek_acc02": {
                "driver": "deepseek",
                "enabled": True,
                "auth_isolation": {"mode": "isolated", "env": env_b},
            },
        },
        "workers": {
            "deepseek_acc01": {"account": "deepseek_acc01", "quota_bucket": "default", "model": "deepseek-chat"},
            "deepseek_acc02": {"account": "deepseek_acc02", "quota_bucket": "default", "model": "deepseek-reasoner"},
        },
        "roles": {"explore": {"pool": "p", "mode": "read_only"}},
        "pools": {"p": {"tiers": [{"name": "primary", "workers": ["deepseek_acc01", "deepseek_acc02"]}]}},
    }


def test_compat_config_dir_collision_is_detected_across_shared_and_own_keys(tmp_path: Path) -> None:
    same, other = tmp_path / "same", tmp_path / "other"
    same.mkdir()
    other.mkdir()
    adapter = build_default_registry().get("deepseek")

    def _parse(env_a: dict[str, str], env_b: dict[str, str]) -> Any:
        return parse_and_validate_config(
            yaml.safe_dump(_two_deepseek_accounts_config(env_a, env_b)),
            driver_buckets=build_default_registry().driver_buckets(),
        )

    def _dirs(env_a: dict[str, str], env_b: dict[str, str]) -> tuple[Path, Path]:
        accounts = (
            AccountConfig(account_id="a", driver="deepseek", auth_isolation=AuthIsolationConfig("isolated", env_a)),
            AccountConfig(account_id="b", driver="deepseek", auth_isolation=AuthIsolationConfig("isolated", env_b)),
        )
        return adapter.config_dir(accounts[0]), adapter.config_dir(accounts[1])

    # Two accounts mixing the vendor key and the shared key over ONE directory: this is the case the
    # config validator used to miss (the shared-key account resolved to a synthetic key).
    for env_a, env_b in (
        ({"DEEPSEEK_CONFIG_DIR": str(same)}, {COMPAT_CONFIG_DIR_ENV: str(same)}),
        ({"COMPAT_CONFIG_DIR": str(same)}, {COMPAT_CONFIG_DIR_ENV: str(same)}),
        (
            {"DEEPSEEK_CONFIG_DIR": str(same), COMPAT_CONFIG_DIR_ENV: str(other)},
            {COMPAT_CONFIG_DIR_ENV: str(same)},
        ),
    ):
        with pytest.raises(
            ConfigValidationError,
            match=r"Account directory collision for driver 'deepseek': 'deepseek_acc02' and 'deepseek_acc01'",
        ):
            _parse(env_a, env_b)
        assert _dirs(env_a, env_b) == (same, same)  # ...and the adapter really would share that directory

    # distinct directories stay legal; the vendor key keeps precedence over the shared one
    cfg = _parse({"DEEPSEEK_CONFIG_DIR": str(same)}, {COMPAT_CONFIG_DIR_ENV: str(other)})
    assert cfg.accounts["deepseek_acc02"].auth_isolation.env == {COMPAT_CONFIG_DIR_ENV: str(other)}
    assert _dirs({"DEEPSEEK_CONFIG_DIR": str(same), COMPAT_CONFIG_DIR_ENV: str(other)}, {}) == (
        same,
        adapter.default_config_dir.expanduser().resolve(),  # no key at all -> built-in default directory
    )


@pytest.mark.parametrize("driver_id", COMPAT_DRIVER_IDS)
def test_compat_base_url_resolution_priority(driver_id: str, tmp_path: Path) -> None:
    adapter = build_default_registry().get(driver_id)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    own_url_key = f"{adapter.env_prefix}_BASE_URL"

    def _account(env: dict[str, str]) -> AccountConfig:
        return AccountConfig(
            account_id="a", driver=driver_id, auth_isolation=AuthIsolationConfig(mode="isolated", env=env)
        )

    # 1) preset default ("" for the generic driver: no implicit endpoint at all)
    assert adapter.base_url(_account({}), cfg_dir) == adapter.default_base_url
    # 2) <cfg_dir>/base_url file
    (cfg_dir / "base_url").write_text("https://file.example/v1/\n", encoding="utf-8")
    assert adapter.base_url(_account({}), cfg_dir) == "https://file.example/v1"
    # 3) the shared env key beats the file
    assert adapter.base_url(_account({COMPAT_BASE_URL_ENV: " https://shared.example/anthropic/ "}), cfg_dir) == (
        "https://shared.example/anthropic"
    )
    # 4) the vendor's own env key beats the shared one (for the generic driver both are the same key)
    assert adapter.base_url(
        _account({COMPAT_BASE_URL_ENV: "https://shared.example/a", own_url_key: "https://own.example/a"}), cfg_dir
    ) == "https://own.example/a"
    # the file is only honoured inside the account's own config dir
    elsewhere = tmp_path / "elsewhere"
    assert adapter.base_url(_account({f"{adapter.env_prefix}_CONFIG_DIR": str(elsewhere)}), elsewhere) == (
        adapter.default_base_url
    )


@pytest.mark.parametrize("driver_id", COMPAT_DRIVER_IDS)
def test_compat_probe_quota_returns_local_window_only_sentinel_without_network(
    driver_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_network(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("probe_quota must never touch the network")

    monkeypatch.setattr(socket.socket, "connect", _no_network)
    monkeypatch.setattr(socket, "create_connection", _no_network)

    adapter = build_default_registry().get(driver_id)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    key_path = cfg_dir / "api_key"
    key_path.write_text(f"  {VENDOR_KEY}\n", encoding="utf-8")  # surrounding whitespace is stripped
    account = _compat_account(adapter, cfg_dir)
    base_url = adapter.default_base_url or GENERIC_BASE_URL

    before = time.time()
    res = adapter.probe_quota(DriverConfig(driver_id=driver_id, binary="claude"), account, 5.0)
    after = time.time()

    assert res.error_code is None and res.error_detail == ""
    assert (res.account_id, res.driver) == (account.account_id, driver_id)
    assert res.cred_fingerprint == compute_cred_fingerprint([key_path])
    digest = hashlib.sha256(VENDOR_KEY.encode("utf-8")).hexdigest()[:12]
    assert res.account_subject == f"{driver_id}:{digest}@{urlparse(base_url).netloc}"
    assert list(res.snapshots_by_bucket) == ["default"]
    snapshot = res.snapshots_by_bucket["default"]
    assert before <= snapshot.probe_started_at <= snapshot.observed_at <= after
    assert snapshot == QuotaSnapshot(
        quota_scope_id="",
        driver=driver_id,
        bucket="default",
        windows={},
        ordinary_usage_allowed=True,
        probe_started_at=snapshot.probe_started_at,
        observed_at=snapshot.observed_at,
        source=LOCAL_WINDOW_ONLY_SOURCE,
        last_error=None,
    )
    assert LOCAL_WINDOW_ONLY_SOURCE == "local_window_only"


@pytest.mark.parametrize("driver_id", COMPAT_DRIVER_IDS)
def test_compat_probe_quota_maps_config_and_auth_errors(driver_id: str, tmp_path: Path) -> None:
    adapter = build_default_registry().get(driver_id)
    driver = DriverConfig(driver_id=driver_id, binary="claude")
    with_key, without_key, empty_key = (tmp_path / name for name in ("with_key", "without_key", "empty_key"))
    for directory in (with_key, without_key, empty_key):
        directory.mkdir()
    (with_key / "api_key").write_text(VENDOR_KEY + "\n", encoding="utf-8")
    (empty_key / "api_key").write_text("   \n", encoding="utf-8")

    def _probe(cfg_dir: Path, env: dict[str, str] | None = None) -> ProbeResult:
        iso_env = {f"{adapter.env_prefix}_CONFIG_DIR": str(cfg_dir), **(env or {})}
        account = AccountConfig(
            account_id="a", driver=driver_id, auth_isolation=AuthIsolationConfig(mode="isolated", env=iso_env)
        )
        return adapter.probe_quota(driver, account, 5.0)

    def _probe_error(cfg_dir: Path, env: dict[str, str] | None = None) -> ProbeResult:
        res = _probe(cfg_dir, env)
        # a failed probe resolves nothing: no subject, no fingerprint, no snapshot, but a spoken reason
        assert res.error_code is not None and res.error_detail != ""
        assert res.snapshots_by_bucket == {} and res.account_subject is None and res.cred_fingerprint is None
        return res

    # a malformed endpoint is a config error for every driver, key or no key
    for bad_url in ("not a url", "https://", "api.deepseek.com/anthropic"):
        res = _probe_error(with_key, {COMPAT_BASE_URL_ENV: bad_url})
        assert res.error_code == ErrorCode.CONFIG_ERROR, bad_url
        assert "is not an absolute http(s) URL" in res.error_detail and adapter.driver_id in res.error_detail

    if adapter.default_base_url:
        # healthy endpoint: a missing or empty key file is an auth error
        assert "Missing" in _probe_error(without_key).error_detail
        assert _probe_error(without_key).error_code == ErrorCode.AUTH_ERROR
        assert _probe_error(empty_key).error_code == ErrorCode.AUTH_ERROR
        assert "empty" in _probe_error(empty_key).error_detail
        return

    # generic driver: no implicit endpoint, so a missing endpoint is the more fundamental config error
    res = _probe_error(with_key)
    assert res.error_code == ErrorCode.CONFIG_ERROR and "base_url is not configured" in res.error_detail
    assert _probe_error(without_key).error_code == ErrorCode.CONFIG_ERROR
    # the shared env key unlocks it (plain http is legal, e.g. a local proxy); credentials in the URL
    # never reach the account subject line
    res = _probe(with_key, {COMPAT_BASE_URL_ENV: "http://127.0.0.1:8787/v1"})
    assert res.error_code is None and res.account_subject.endswith("@127.0.0.1:8787")
    res = _probe(with_key, {COMPAT_BASE_URL_ENV: "https://user:secret@proxy.example/v1"})
    assert res.error_code is None and res.account_subject.endswith("@proxy.example")
    assert "secret" not in res.account_subject
    # ...and so does the <cfg_dir>/base_url file (looked up in the account's OWN config dir)
    (with_key / "base_url").write_text("https://file.example/anthropic\n", encoding="utf-8")
    res = _probe(with_key)
    assert res.error_code is None and res.account_subject.endswith("@file.example")
    assert _probe_error(empty_key).error_code == ErrorCode.CONFIG_ERROR  # other dir: still no endpoint
    (empty_key / "base_url").write_text("https://file.example/anthropic\n", encoding="utf-8")
    assert _probe_error(empty_key).error_code == ErrorCode.AUTH_ERROR  # endpoint found -> only the key is missing


@pytest.mark.parametrize("driver_id", COMPAT_DRIVER_IDS)
def test_compat_pinned_execution_is_strongly_isolated(
    driver_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = build_default_registry().get(driver_id)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "api_key").write_text(VENDOR_KEY + "\n", encoding="utf-8")
    # secrets of the host environment must never leak into the worker env
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-must-not-leak")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "sk-ant-host-token")
    account = _compat_account(adapter, cfg_dir)
    worker = WorkerConfig(
        worker_id="w1", account=account.account_id, quota_bucket="default", model="deepseek-chat", effort="high"
    )
    driver = DriverConfig(driver_id=driver_id, binary="claude")

    def _pin(acct: AccountConfig, pin_name: str, mode: RoleMode = RoleMode.WRITE) -> tuple[Any, Path]:
        pin_dir = tmp_path / pin_name
        plan = adapter.prepare_pinned_execution(driver, acct, worker, mode, tmp_path, "hello", "a-1", pin_dir)
        return plan, pin_dir

    plan, pin_dir = _pin(account, "pin")
    base_url = adapter.default_base_url or GENERIC_BASE_URL
    assert plan.env["HOME"] == plan.env["CLAUDE_CONFIG_DIR"] == str(pin_dir)  # never ~/.claude / Keychain
    assert plan.env["ANTHROPIC_BASE_URL"] == base_url and plan.env["ANTHROPIC_AUTH_TOKEN"] == VENDOR_KEY
    for key in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL"):
        assert plan.env[key] == "deepseek-chat"
    assert plan.env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert plan.env["AGENT_BROKER_WORKER"] == "1" and plan.env["AGENT_BROKER_ATTEMPT_ID"] == "a-1"
    # CLAUDE_CODE_AUTO_COMPACT_WINDOW is injected only when non-empty (never as "")
    if adapter.default_auto_compact_window:
        assert plan.env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == adapter.default_auto_compact_window
    else:
        assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in plan.env
    # no host secret survives: the Anthropic key is dropped and the host token is replaced
    assert "ANTHROPIC_API_KEY" not in plan.env
    assert "sk-ant-must-not-leak" not in plan.env.values() and "sk-ant-host-token" not in plan.env.values()
    assert plan.env["ANTHROPIC_AUTH_TOKEN"] == VENDOR_KEY
    # immutable 0400 pinned key + minimal onboarding file + credentials recorded for cleanup
    assert stat.S_IMODE(os.stat(pin_dir / "api_key").st_mode) == 0o400
    assert json.loads((pin_dir / ".claude.json").read_text(encoding="utf-8")) == {"hasCompletedOnboarding": True}
    assert plan.cred_paths == [str(pin_dir / "api_key")]
    assert plan.expected_cred_fingerprint == compute_cred_fingerprint([pin_dir / "api_key"])
    assert plan.cwd == str(tmp_path) and plan.pinned_dir == str(pin_dir) and plan.ro_sandbox is None
    # same claude-CLI harness as the GLM adapter
    assert plan.cmd[0] == "claude" and plan.cmd[-1] == "hello"
    for flag in ("-p", "--strict-mcp-config", "--safe-mode", "--output-format", "--verbose"):
        assert flag in plan.cmd
    assert "--dangerously-skip-permissions" in plan.cmd
    assert plan.cmd[plan.cmd.index("--model") + 1] == "deepseek-chat"
    assert plan.cmd[plan.cmd.index("--effort") + 1] == "high"
    assert plan.cmd[plan.cmd.index("--tools") + 1] == "Read,Glob,Grep,Edit,Write,Bash"
    assert plan.cmd[plan.cmd.index("--disallowedTools") + 1] == (
        "Agent,Task,EnterWorktree,ExitWorktree,CronCreate,ScheduleWakeup"
    )

    # per-account overrides: vendor key > shared key for the endpoint, explicit auto-compact window wins
    overridden, _ = _pin(
        _compat_account(
            adapter,
            cfg_dir,
            env={
                COMPAT_BASE_URL_ENV: "https://shared.example/a",
                f"{adapter.env_prefix}_BASE_URL": "https://own.example/a",  # same key as above for `anthropic_compat`
                "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "33000",
            },
        ),
        "pin_override",
    )
    assert overridden.env["ANTHROPIC_BASE_URL"] == "https://own.example/a"
    assert overridden.env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "33000"
    shared, _ = _pin(
        _compat_account(adapter, cfg_dir, env={COMPAT_BASE_URL_ENV: "https://shared.example/a"}), "pin_shared"
    )
    assert shared.env["ANTHROPIC_BASE_URL"] == "https://shared.example/a"


def _patch_compat_ro_sandbox(monkeypatch: pytest.MonkeyPatch, *, enabled: bool) -> list[Path]:
    """Deterministic stand-in for the platform sandbox probe (mirrors tests/test_ro_sandbox.py)."""
    calls: list[Path] = []

    def _fake(*, pin_dir: Path, workdir: Any = None, account_env: Any = None) -> tuple[Any, dict[str, str]]:
        calls.append(pin_dir)
        if not enabled:
            return None, {}
        hooks_dir = pin_dir / rs.RO_HOOKS_DIRNAME
        spec = rs.RoSandboxSpec(
            "seatbelt", (str(pin_dir),), ("/dev/null",), str(hooks_dir), seatbelt_profile="(version 1)\n(allow default)\n"
        )
        return spec, {
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": str(hooks_dir),
        }

    monkeypatch.setattr(compat_mod, "prepare_ro_sandbox", _fake)
    return calls


@pytest.mark.parametrize("driver_id", COMPAT_DRIVER_IDS)
def test_compat_readonly_uses_ro_sandbox_and_write_mode_never_does(
    driver_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = build_default_registry().get(driver_id)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "api_key").write_text(VENDOR_KEY + "\n", encoding="utf-8")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-must-not-leak")
    account = _compat_account(adapter, cfg_dir)
    worker = WorkerConfig(worker_id="w1", account=account.account_id, quota_bucket="default", model="deepseek-chat")
    driver = DriverConfig(driver_id=driver_id, binary="claude")

    def _plan(mode: RoleMode, pin_name: str) -> tuple[Any, Path]:
        pin_dir = tmp_path / pin_name
        plan = adapter.prepare_pinned_execution(driver, account, worker, mode, tmp_path, "review X", "a-1", pin_dir)
        return plan, pin_dir

    def _tools(plan: Any) -> list[str]:
        return plan.cmd[plan.cmd.index("--tools") + 1].split(",")

    calls = _patch_compat_ro_sandbox(monkeypatch, enabled=True)
    ro, pin_ro = _plan(RoleMode.READ_ONLY, "pin_ro")
    assert calls == [pin_ro]
    assert "Bash" in _tools(ro)  # sandboxed read-only keeps Bash
    assert ro.cmd[ro.cmd.index("--disallowedTools") + 1] == "Agent,Task,Write,Edit,NotebookEdit"
    assert ro.cmd[ro.cmd.index("--append-system-prompt") + 1] == rs.RO_READONLY_SYSTEM_PROMPT
    assert ro.env["GIT_OPTIONAL_LOCKS"] == "0" and ro.env["GIT_CONFIG_KEY_0"] == "core.hooksPath"
    assert ro.env["GIT_CONFIG_VALUE_0"] == str(pin_ro / rs.RO_HOOKS_DIRNAME)
    assert ro.ro_sandbox == {
        "backend": "seatbelt",
        "writable_dirs": [str(pin_ro)],
        "writable_files": ["/dev/null"],
        "hooks_dir": str(pin_ro / rs.RO_HOOKS_DIRNAME),
        "landlock_abi": None,
    }
    assert "ANTHROPIC_API_KEY" not in ro.env

    # write mode never consults the sandbox
    calls.clear()
    write, _ = _plan(RoleMode.WRITE, "pin_write")
    assert calls == [] and write.ro_sandbox is None
    assert "--append-system-prompt" not in write.cmd
    assert not any(key.startswith("GIT_") for key in write.env)
    assert _tools(write) == ["Read", "Glob", "Grep", "Edit", "Write", "Bash"]

    # sandbox unavailable -> fail-closed back to the bash-less read-only mode
    _patch_compat_ro_sandbox(monkeypatch, enabled=False)
    plain, _ = _plan(RoleMode.READ_ONLY, "pin_plain")
    assert _tools(plain) == ["Read", "Glob", "Grep"] and "Bash" not in _tools(plain)
    assert "Bash" in plain.cmd[plain.cmd.index("--disallowedTools") + 1].split(",")
    assert plain.ro_sandbox is None and "--append-system-prompt" not in plain.cmd
    assert not any(key.startswith("GIT_") for key in plain.env)


def test_compat_prepare_fails_closed_without_a_base_url(tmp_path: Path) -> None:
    adapter = build_default_registry().get("anthropic_compat")
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "api_key").write_text(VENDOR_KEY + "\n", encoding="utf-8")
    worker = WorkerConfig(worker_id="w1", account="a", quota_bucket="default", model="deepseek-chat")
    driver = DriverConfig(driver_id="anthropic_compat", binary="claude")
    pin_dir = tmp_path / "pin"

    def _account(env: dict[str, str]) -> AccountConfig:
        env = {COMPAT_CONFIG_DIR_ENV: str(cfg_dir), **env}
        return AccountConfig(account_id="a", driver="anthropic_compat", auth_isolation=AuthIsolationConfig("isolated", env))

    # Without a pinned endpoint the CLI would send this vendor's token to the public Anthropic API.
    with pytest.raises(ValueError, match="base_url is not configured"):
        adapter.prepare_pinned_execution(driver, _account({}), worker, RoleMode.WRITE, tmp_path, "p", "a-1", pin_dir)
    assert not (pin_dir / "api_key").exists()  # nothing pinned, so nothing can launch
    with pytest.raises(ValueError, match="is not an absolute http"):
        adapter.prepare_pinned_execution(
            driver, _account({COMPAT_BASE_URL_ENV: "not a url"}), worker, RoleMode.WRITE, tmp_path, "p", "a-1", pin_dir
        )


def test_compat_parse_turn_output_delegates_to_the_claude_parser() -> None:
    adapter = build_default_registry().get("deepseek")
    claude_parser = ClaudeAdapter()
    stdout = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "done",
            "session_id": "s-1",
            "usage": {
                "input_tokens": 10,
                "cache_read_input_tokens": 20,
                "cache_creation_input_tokens": 5,
                "output_tokens": 7,
            },
        }
    ) + "\n"
    for expected_model in ("deepseek-chat", "some-other-model"):
        for kwargs in ({}, {"is_code_review": True}, {"allow_fable": True}):
            assert adapter.parse_turn_output(stdout, "", 0, expected_model, **kwargs) == claude_parser.parse_turn_output(
                stdout, "", 0, expected_model, **kwargs
            )
    broken_run = ("partial", "boom", 1, "deepseek-chat", ("forbidden",))
    assert adapter.parse_turn_output(*broken_run) == claude_parser.parse_turn_output(*broken_run)


# ===========================================================================
# 3. `local_window_only` closed loop: db / runner / tmux_status
# ===========================================================================


def test_local_window_probe_hits_ttl_cache_and_writes_no_quota_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _install_clock(monkeypatch)
    registry = build_default_registry()
    probed: list[str] = []
    real_probe = registry.get("deepseek").probe_quota

    def _counting_probe(driver: Any, account: AccountConfig, timeout_s: float) -> Any:
        probed.append(account.account_id)
        return real_probe(driver, account, timeout_s)

    monkeypatch.setattr(registry.get("deepseek"), "probe_quota", _counting_probe)
    svc, cfg = _compat_service(tmp_path, registry=registry)
    write_txs: list[int] = []
    real_immediate = svc.db.immediate

    @contextmanager
    def _counting_immediate() -> Iterator[Any]:
        write_txs.append(1)
        with real_immediate() as conn:
            yield conn

    monkeypatch.setattr(svc.db, "immediate", _counting_immediate)
    t0 = clock.now
    ttl = cfg.quota_defaults.ttl_seconds

    # 1) first refresh: one real probe, the sentinel is committed, quota_history stays empty
    first = svc.refresh_quotas(cfg)
    assert first["errors"] == {} and len(first["refreshed"]) == 1
    scope = first["refreshed"][0]
    assert scope.startswith("deepseek:") and scope.endswith(":default")
    assert probed == ["deepseek_acc01"] and write_txs
    (snapshot,) = _rows(svc, "quota_snapshots")
    assert (snapshot["quota_scope_id"], snapshot["windows_json"], snapshot["source"]) == (
        scope,
        "{}",
        LOCAL_WINDOW_ONLY_SOURCE,
    )
    assert snapshot["ordinary_usage_allowed"] == 1 and snapshot["observed_at"] == t0
    assert _rows(svc, "quota_history") == []  # never an all-NULL garbage row

    # 2) inside the TTL: cache hit -> skipped, i.e. neither another probe nor another write transaction
    clock.now = t0 + ttl - 1
    write_txs.clear()
    assert svc.refresh_quotas(cfg) == {"refreshed": [], "errors": {}, "skipped": {}}
    assert probed == ["deepseek_acc01"] and write_txs == []

    # 3) past the TTL (the probe lease has lapsed too): re-probed and re-committed, still no history rows
    clock.now = t0 + ttl + 1
    assert svc.refresh_quotas(cfg) == {"refreshed": [scope], "errors": {}, "skipped": {}}
    assert probed == ["deepseek_acc01", "deepseek_acc01"] and write_txs
    assert _rows(svc, "quota_history") == []

    # control: a real window reading IS history-worthy
    cloud = QuotaSnapshot(
        "",
        "codex",
        "default",
        {"5h": WindowUsage("5h", 1.0, clock.now + 3600, required=False), "7d": WindowUsage("7d", 2.0, clock.now + 86400)},
        True,
        1,
        clock.now - 1,
        clock.now,
        "cli_probe",
    )
    svc.db.commit_probe_snapshot(cfg, "codex_acc01", "codex:abc", None, 1, clock.now - 1, [cloud], now=clock.now)
    cloud_scope = make_quota_scope_id("codex", compute_subject_hash("codex:abc"), "default")
    assert [(r["quota_scope_id"], r["used_5h"], r["used_7d"]) for r in _rows(svc, "quota_history")] == [
        (cloud_scope, 1.0, 2.0)
    ]


def test_429_cooldown_then_local_window_probe_restores_eligibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _install_clock(monkeypatch)
    svc, cfg = _compat_service(tmp_path)
    repo = _init_git_repo(tmp_path / "repo")
    t0 = clock.now

    def _route() -> Any:
        return route_turn(cfg, _routing_state(svc, cfg, clock.now), "explore")

    # 1) first probe commits the sentinel snapshot; the account resolves and routes on the local budget
    first = svc.refresh_quotas(cfg)
    assert first["errors"] == {} and len(first["refreshed"]) == 1
    scope = first["refreshed"][0]
    snapshot = _routing_state(svc, cfg, clock.now).snapshots[scope]
    assert snapshot.windows == {} and snapshot.source == LOCAL_WINDOW_ONLY_SOURCE
    assert snapshot.ordinary_usage_allowed is True
    assert _route().selected_worker_id == "deepseek_acc01"

    # 2) a running turn hits a real 429: cooldowns + sticky_blocks are written for the scope
    task = _new_explore_task(svc, repo)
    attempt_id = _claim_and_run(svc, cfg, task["task_id"], clock.now)
    won, retry_id = svc.db.cas_handle_429(
        cfg,
        attempt_id,
        cooldown_until=t0 + 100,
        clean_baseline_for_retry=False,
        runner_pid=os.getpid(),
        runner_start_time="0",
        now=clock.now,
    )
    assert (won, retry_id) == (True, None)
    assert [r["quota_scope_id"] for r in _rows(svc, "cooldowns")] == [scope]
    assert [r["quota_scope_id"] for r in _rows(svc, "sticky_blocks")] == [scope]

    # 3) inside the cooldown window: blocked (COOLDOWN)
    clock.now = t0 + 10
    decision = _route()
    assert decision.selected_worker_id is None and decision.error_code == ErrorCode.COOLDOWN

    # 4) cooldown served but no newer probe yet: the sticky block keeps the account fail-closed
    clock.now = t0 + 300  # > cooldown_until (t0 + 100) and > snapshot TTL (180 s)
    decision = _route()
    assert decision.selected_worker_id is None and decision.error_code == ErrorCode.QUOTA_BLOCKED
    assert decision.evaluations[0].detail == "sticky hard-block cannot be cleared without fresh cloud snapshot"
    assert [r["quota_scope_id"] for r in _rows(svc, "sticky_blocks")] == [scope]

    # 5) the next routine probe (TTL expired, lease free) is newer than the 429: it clears the stale
    #    sticky block and the account is routable again -> no permanent deadlock
    assert svc.refresh_quotas(cfg) == {"refreshed": [scope], "errors": {}, "skipped": {}}
    assert _rows(svc, "sticky_blocks") == []
    assert [r["quota_scope_id"] for r in _rows(svc, "cooldowns")] == [scope]  # the 429 record itself is kept
    assert _route().selected_worker_id == "deepseek_acc01"
    worker = _worker(svc.engine_status(), "deepseek_acc01")
    assert worker["eligible"] is True and worker["quota_source"] == LOCAL_WINDOW_ONLY_SOURCE


def test_sticky_block_is_cleared_only_by_windows_or_local_window_sentinel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _install_clock(monkeypatch)
    svc, cfg = _compat_service(tmp_path)
    now = clock.now
    cloud_scope = make_quota_scope_id("codex", compute_subject_hash("codex:abc"), "default")
    local_scope = make_quota_scope_id("deepseek", compute_subject_hash("deepseek:abc"), "default")

    def _commit(account_id: str, subject: str, seq: int, snapshot: QuotaSnapshot) -> list[str]:
        return svc.db.commit_probe_snapshot(cfg, account_id, subject, f"fp-{seq}", seq, now - 1, [snapshot], now=now)

    def _cloud(windows: dict[str, WindowUsage], *, allowed: bool = True) -> QuotaSnapshot:
        return QuotaSnapshot("", "codex", "default", windows, allowed, 0, now - 1, now, "cli_probe")

    def _sentinel(*, allowed: bool = True) -> QuotaSnapshot:
        return QuotaSnapshot("", "deepseek", "default", {}, allowed, 0, now - 1, now, LOCAL_WINDOW_ONLY_SOURCE)

    def _sticky(scope: str) -> list[int]:
        return [r["blocked_seq"] for r in _rows(svc, "sticky_blocks") if r["quota_scope_id"] == scope]

    def _seed_stale_sticky(scope: str, blocked_seq: int) -> None:
        """What a real 429 leaves behind (written here directly; the live path is covered end to end above)."""
        with svc.db.immediate() as conn:
            conn.execute(
                "INSERT INTO sticky_blocks(quota_scope_id, blocked_seq, blocked_at, resets_at) VALUES (?, ?, ?, NULL) "
                "ON CONFLICT(quota_scope_id) DO UPDATE SET blocked_seq=excluded.blocked_seq",
                (scope, blocked_seq, now),
            )

    hot = {"5h": WindowUsage("5h", 99.0, now + 3600, required=False), "7d": WindowUsage("7d", 99.5, now + 86400)}
    cool = {"5h": WindowUsage("5h", 1.0, now + 3600, required=False), "7d": WindowUsage("7d", 2.0, now + 86400)}

    # a cloud reading above threshold arms the sticky block at that probe's seq
    assert _commit("codex_acc01", "codex:abc", 10, _cloud(hot)) == [cloud_scope]
    assert _sticky(cloud_scope) == [10]

    # (a) newer WINDOW-LESS cloud reading: fail-closed -> the sticky block must survive untouched
    assert _commit("codex_acc01", "codex:abc", 11, _cloud({})) == [cloud_scope]
    assert _sticky(cloud_scope) == [10]
    # (b) window-less and usage disallowed -> still blocked, re-armed at the newer seq
    assert _commit("codex_acc01", "codex:abc", 12, _cloud({}, allowed=False)) == [cloud_scope]
    assert _sticky(cloud_scope) == [12]
    # (c) only a real, healthy window reading clears it
    assert _commit("codex_acc01", "codex:abc", 13, _cloud(cool)) == [cloud_scope]
    assert _sticky(cloud_scope) == []
    # (d) ...and a reading above threshold arms it again (cloud contract unchanged)
    assert _commit("codex_acc01", "codex:abc", 14, _cloud(hot)) == [cloud_scope]
    assert _sticky(cloud_scope) == [14]
    # only the real window readings ever reached quota_history
    assert [(r["quota_scope_id"], r["used_7d"]) for r in _rows(svc, "quota_history")] == [
        (cloud_scope, 99.5),
        (cloud_scope, 2.0),
        (cloud_scope, 99.5),
    ]

    # local_window_only sentinel: a stale 429 sticky block is cleared once a newer probe succeeds ...
    _seed_stale_sticky(local_scope, 10)
    assert _commit("deepseek_acc01", "deepseek:abc", 11, _sentinel()) == [local_scope]
    assert _sticky(local_scope) == []
    # ... but never while ordinary usage is disallowed
    _seed_stale_sticky(local_scope, 20)
    assert _commit("deepseek_acc01", "deepseek:abc", 21, _sentinel(allowed=False)) == [local_scope]
    assert _sticky(local_scope) == [21]
    # a LATE probe (acquired before the block, seq <= the last applied one) is dropped and clears nothing
    _seed_stale_sticky(local_scope, 30)
    assert _commit("deepseek_acc01", "deepseek:abc", 20, _sentinel()) == []
    assert _sticky(local_scope) == [30]
    assert _commit("deepseek_acc01", "deepseek:abc", 31, _sentinel()) == [local_scope]
    assert _sticky(local_scope) == []
    assert len(_rows(svc, "quota_history")) == 3  # sentinels never add rows


def test_engine_status_exposes_quota_source_and_local_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live_runner: SimpleNamespace
) -> None:
    clock = _install_clock(monkeypatch)
    svc, cfg = _compat_service(tmp_path, local_window_budget=7)
    repo = _init_git_repo(tmp_path / "repo")

    # before any probe there is no snapshot: no quota_source and no local_window at all
    worker = _worker(svc.engine_status(), "deepseek_acc01")
    assert worker["quota_source"] is None and "local_window" not in worker and worker["windows"] == {}

    svc.refresh_quotas(cfg)
    worker = _worker(svc.engine_status(), "deepseek_acc01")
    assert worker["quota_source"] == LOCAL_WINDOW_ONLY_SOURCE
    assert worker["local_window"] == {"used": 0, "budget": 7}  # account quota_overrides.default.local_window_budget
    assert worker["windows"] == {} and worker["eligible"] is True and worker["freshness"] == "fresh"

    # every run inside the local window counts, finished or in flight
    for _ in range(2):
        attempt_id = _claim_and_run(svc, cfg, _new_explore_task(svc, repo)["task_id"], clock.now)
        assert svc.db.cas_complete_attempt(
            attempt_id, status=AttemptStatus.COMPLETED, summary={"conclusion": "ok"}, session_id="s", now=clock.now
        )
    inflight = _claim_and_run(svc, cfg, _new_explore_task(svc, repo)["task_id"], clock.now, runner=live_runner)
    worker = _worker(svc.engine_status(), "deepseek_acc01")
    # A running attempt counts both as a run inside the window and as in flight -- exactly the accounting
    # the router applies (`local_used = recent + inflight (+1 for the candidate)`), minus the +1.
    assert worker["local_window"] == {"used": 4, "budget": 7} and worker["inflight"] == 1
    assert worker["eligible"] is True
    assert svc.db.cas_complete_attempt(
        inflight, status=AttemptStatus.COMPLETED, summary={"conclusion": "ok"}, session_id="s", now=clock.now
    )
    for _ in range(4):  # 7 finished runs = the whole budget
        attempt_id = _claim_and_run(svc, cfg, _new_explore_task(svc, repo)["task_id"], clock.now)
        assert svc.db.cas_complete_attempt(
            attempt_id, status=AttemptStatus.COMPLETED, summary={"conclusion": "ok"}, session_id="s", now=clock.now
        )
    worker = _worker(svc.engine_status(), "deepseek_acc01")
    assert worker["local_window"] == {"used": 7, "budget": 7}
    assert worker["eligible"] is False and worker["reject_reason"] == "quota_blocked"
    assert worker["detail"] == "local window budget exhausted (8/7)"
    assert "DeepSeek 0/7" in ts.strip_tmux_tags(ts.render_tmux_status({"workers": [worker]}, now=clock.now))

    # cloud-style workers keep reporting their snapshot source and never get a local_window block
    cloud = QuotaSnapshot(
        "",
        "codex",
        "default",
        {"5h": WindowUsage("5h", 1.0, clock.now + 3600, required=False), "7d": WindowUsage("7d", 2.0, clock.now + 86400)},
        True,
        1,
        clock.now - 1,
        clock.now,
        "cli_probe",
    )
    svc.db.commit_probe_snapshot(cfg, "codex_acc01", "codex:abc", None, 1, clock.now - 1, [cloud], now=clock.now)
    status = svc.engine_status()
    worker = _worker(status, "codex_acc01")
    assert worker["quota_source"] == "cli_probe" and "local_window" not in worker
    assert set(worker["windows"]) == {"5h", "7d"}
    worker = _worker(status, "bailian_acc01")  # never probed (probe disabled)
    assert worker["quota_source"] is None and "local_window" not in worker


def test_shell_engine_status_reports_local_window_end_to_end(shell: SimpleNamespace) -> None:
    """Real adapter probe -> db commit -> engine_status, all inside backend subprocesses."""
    mcp = mcp_server.create_mcp_server()
    worker = _worker(_call_tool(mcp, "engine_status", {}), "deepseek_acc01")
    assert worker["quota_source"] is None and "local_window" not in worker

    status = _call_tool(mcp, "engine_status", {"refresh": True})
    worker = _worker(status, "deepseek_acc01")
    assert worker["quota_source"] == LOCAL_WINDOW_ONLY_SOURCE
    assert worker["local_window"] == {"used": 0, "budget": 20}  # defaults.quota.local_window_budget
    assert worker["windows"] == {} and worker["eligible"] is True
    refreshed = status["refresh_info"]["refreshed"]
    assert len(refreshed) == 1 and refreshed[0].startswith("deepseek:") and refreshed[0].endswith(":default")

    # persisted by the backend in the broker DB: one sentinel row, still zero quota_history rows
    db = BrokerDB(shell.state_dir / "state.db")
    with db.readonly() as conn:
        snapshots = [dict(r) for r in conn.execute("SELECT quota_scope_id, windows_json, source FROM quota_snapshots")]
        history_rows = conn.execute("SELECT COUNT(*) FROM quota_history").fetchone()[0]
    assert snapshots == [
        {"quota_scope_id": refreshed[0], "windows_json": "{}", "source": LOCAL_WINDOW_ONLY_SOURCE}
    ]
    assert history_rows == 0

    # the next (non-forced) call re-reads the committed sentinel
    worker = _worker(_call_tool(mcp, "engine_status", {}), "deepseek_acc01")
    assert worker["quota_source"] == LOCAL_WINDOW_ONLY_SOURCE and worker["local_window"] == {"used": 0, "budget": 20}


def test_tmux_registers_palette_for_compat_drivers() -> None:
    for driver, (wide, narrow, filled, fg, reserve, short) in COMPAT_PALETTE.items():
        palette = (wide, narrow, filled, ts.EMPTY_BG, fg)
        assert ts._palette(driver, "default") == palette == ts._DRIVER_DEFAULT[driver]
        assert ts.reserve_bg_for(filled) == reserve
        assert ts.PROVIDER_SHORT[driver] == short
    # the new fill colours and their reserve shades are distinct from every pre-existing one
    existing_fills = {v[2] for k, v in ts._PALETTE.items() if k[0] not in COMPAT_PALETTE}
    new_fills = [v[2] for v in COMPAT_PALETTE.values()]
    assert not existing_fills & set(new_fills) and len(set(new_fills)) == len(new_fills)
    new_reserves = {ts.reserve_bg_for(fill) for fill in new_fills}
    assert not new_reserves & {ts.reserve_bg_for(fill) for fill in existing_fills}
    assert len(new_reserves) == len(new_fills)


def test_tmux_renders_colored_local_window_pill_instead_of_grey_unknown() -> None:
    plain = ts.strip_tmux_tags

    # snapshot older than the TTL ("stale") + empty windows: still a live, fully coloured pill
    wide = ts.render_tmux_status({"workers": [_lw_worker("deepseek", used=3, budget=20)]}, now=TMUX_NOW)
    assert "DeepSeek 17/20" in plain(wide)
    assert "~" not in plain(wide) and "?" not in plain(wide)  # neither the stale nor the unknown mark
    assert "#[bg=colour159]" in wide and "colour80" not in wide  # DeepSeek fill, nothing reserved
    # the bar is filled by exactly (budget - used) / budget: 14 of 16 columns
    head, sep, tail = wide.partition("#[bg=colour253]")
    assert sep and plain(head) == " DeepSeek 17/2" and plain(tail) == "0 "
    narrow = ts.render_tmux_status(
        {"workers": [_lw_worker("deepseek", used=3, budget=20)]}, narrow=True, now=TMUX_NOW
    )
    assert "DS 17/20" in plain(narrow)

    # every compat driver renders with its own colour
    payload = {"workers": [_lw_worker(driver, used=0, budget=20) for driver in COMPAT_PALETTE]}
    wide = ts.render_tmux_status(payload, now=TMUX_NOW)
    for driver, (label, _narrow, filled, _fg, _reserve, _short) in COMPAT_PALETTE.items():
        assert f"{label} 20/20" in plain(wide) and f"#[bg={filled}]" in wide
    assert "?" not in plain(wide) and "~" not in plain(wide)

    # full budget -> completely filled bar; exhausted -> completely drained bar (still never "stale")
    full = ts.render_tmux_status({"workers": [_lw_worker("bailian", used=0, budget=20)]}, now=TMUX_NOW)
    assert "Bailian 20/20" in plain(full) and "#[bg=colour222]" in full and "#[bg=colour253]" not in full
    drained = ts.render_tmux_status({"workers": [_lw_worker("volcengine", used=25, budget=20)]}, now=TMUX_NOW)
    assert "Volc 0/20" in plain(drained) and "~" not in plain(drained)
    assert "#[bg=colour153]" not in drained and "#[bg=colour253]" in drained


def test_tmux_local_window_staleness_rules_and_legacy_fallback() -> None:
    plain = ts.strip_tmux_tags

    def _render(worker: dict[str, Any]) -> str:
        return plain(ts.render_tmux_status({"workers": [worker]}, now=TMUX_NOW))

    # only a probe error or an unknown snapshot greys a local-window pill out
    for kwargs in ({"freshness": "unknown"}, {"error": "probe boom"}):
        out = _render(_lw_worker("deepseek", used=3, budget=20, **kwargs))
        assert "~" in out and "17/20" in out, kwargs
    for freshness in ("fresh", "stale"):  # an aged sentinel is fine: the counters are live
        assert "~" not in _render(_lw_worker("deepseek", used=3, budget=20, freshness=freshness))

    # cloud-style worker without windows: unchanged legacy rendering (grey `?`, no fill)
    legacy = {
        "worker_id": "glm_acc01",
        "enabled": True,
        "account": "glm_acc01",
        "driver": "glm",
        "quota_key": "glm_acc01:default",
        "freshness": "fresh",
        "windows": {},
    }
    out = _render(legacy)
    assert "GLM ?" in out and "#[bg=colour183]" not in _render_colored(legacy)

    # quota_source / local_window must both be exactly what engine_status emits; anything else falls
    # back to the legacy rendering
    for broken in (
        {**_lw_worker("deepseek", used=3, budget=20, freshness="fresh"), "quota_source": "cli_probe"},
        {**_lw_worker("deepseek", used=3, budget=20, freshness="fresh"), "quota_source": None},
        {**_lw_worker("deepseek", used=3, budget=20, freshness="fresh"), "local_window": {"used": 1, "budget": 0}},
        {**_lw_worker("deepseek", used=3, budget=20, freshness="fresh"), "local_window": {"budget": 20}},
        {**_lw_worker("deepseek", used=3, budget=20, freshness="fresh"), "local_window": None},
    ):
        out = _render(broken)
        assert "?" in out and "17/20" not in out and "~" not in out, broken


def _render_colored(worker: dict[str, Any]) -> str:
    return ts.render_tmux_status({"workers": [worker]}, now=TMUX_NOW)


@pytest.mark.parametrize(
    ("model", "driver", "effort", "expected"),
    [
        ("deepseek-chat", "deepseek", "high", "DSK:CHAT:高"),
        ("deepseek-reasoner", "deepseek", None, "DSK:REASONER"),
        ("deepseek-v4-pro", "deepseek", None, "DSK:V4-PRO"),
        ("qwen3-coder-plus", "bailian", None, "BLN:QWEN3-CODER-PLUS"),
        ("qwen3.5-plus", "bailian", None, "BLN:QWEN3.5-PLUS"),
        # `max` is part of the model name here, never an effort tier
        ("qwen3-max", "bailian", "low", "BLN:QWEN3-MAX:低"),
        ("doubao-seed-code", "volcengine", None, "VOLC:DOUBAO-SEED-CODE"),
        ("ark-doubao-seed-code", "volcengine", "high", "VOLC:DOUBAO-SEED-CODE:高"),
        ("ep-20250206175531-c8sqx", "volcengine", None, "VOLC:EP-C8SQX"),
        ("ep-20250206175531-c8sqx", "volcengine", "xhigh", "VOLC:EP-C8SQX:极高"),
        ("ep-20250206", "volcengine", None, "VOLC:EP-20250206"),
        ("claude-sonnet-4-5", "anthropic_compat", "high", "CMP:Sonnet:高"),
    ],
)
def test_short_model_supports_compat_vendors(model: str, driver: str, effort: str | None, expected: str) -> None:
    assert ts._short_model(model, driver=driver, effort=effort) == expected


def test_compat_model_family_log_usage_prices_and_dashboard_names(tmp_path: Path) -> None:
    assert canonical_model_family("deepseek-chat") == canonical_model_family("deepseek-reasoner-high") == "deepseek"
    assert canonical_model_family("qwen3-coder-plus") == canonical_model_family("qwen3.5-plus[1m]") == "qwen"
    for model in ("doubao-seed-code", "doubao-seed-1-8-high", "ark-doubao-seed-code", "ep-20250206175531-c8sqx"):
        assert canonical_model_family(model) == "volcengine", model
    assert canonical_model_family("glm-5.4[1m]") == "glm"
    assert canonical_model_family("claude-opus-5-5") == "claude-opus"

    # every Anthropic-compatible driver runs the `claude` CLI, so all share its stream-json log format
    log = tmp_path / "turn.log"
    log.write_text(
        json.dumps(
            {
                "type": "result",
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 5000,
                    "cache_creation_input_tokens": 200,
                    "output_tokens": 50,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    for driver in ("claude", "glm", "kimi", *COMPAT_DRIVER_IDS):
        usage = scan_log_usage(log, driver)
        assert usage is not None, driver
        assert usage.as_tuple() == (100, 5000, 200, 50), driver
    assert scan_log_usage(log, "agy") is None and scan_log_usage(log, "unknown-driver") is None

    for model, key in (
        ("deepseek-chat", "deepseek-chat"),
        ("deepseek-reasoner", "deepseek-reasoner"),
        ("deepseek-v4", "deepseek-v4"),
        ("deepseek-v4-pro", "deepseek-v4"),  # family prefix
        ("qwen3-coder-plus", "qwen3"),
        ("qwen3.5-plus", "qwen3"),
        ("doubao-seed-code", "doubao"),
    ):
        assert price_for(model, Subscriptions()) == DEFAULT_PRICE_REFERENCE[key], model
    assert {"deepseek-chat", "deepseek-reasoner", "deepseek-v4", "qwen3", "doubao"} <= set(DEFAULT_PRICE_REFERENCE)
    override = MappingProxyType({"deepseek-chat": {"input": 9.0, "cache_read": 9.0, "cache_write": 9.0, "output": 9.0}})
    assert price_for("deepseek-chat", Subscriptions(price_overrides=override))["input"] == 9.0  # user calibration wins

    assert _vendor("deepseek:abc:default") == "DeepSeek"
    assert _vendor("bailian:abc:default") == "Bailian"
    assert _vendor("volcengine:abc:default") == "Volcengine"
    assert _vendor("anthropic_compat:abc:default") == "Compat"


# ===========================================================================
# 4. commit 29cf1e8 P2 follow-ups: account_schedule.yaml + cancel_task
# ===========================================================================

MONDAY_NOON_HKT = datetime(2026, 12, 14, 12, 0, tzinfo=ZoneInfo("Asia/Hong_Kong")).timestamp()
SUNDAY_NIGHT_HKT = datetime(2026, 12, 20, 23, 30, tzinfo=ZoneInfo("Asia/Hong_Kong")).timestamp()


def _schedule_env(tmp_path: Path) -> SimpleNamespace:
    dirs = _make_config_dirs(tmp_path / "acct")
    cfg_path = _write_broker_config(tmp_path / "cfg" / "config.yaml", dirs)
    base = parse_and_validate_config(
        cfg_path.read_text(encoding="utf-8"), driver_buckets=build_default_registry().driver_buckets()
    )
    state_dir = tmp_path / "state"
    return SimpleNamespace(
        base=base,
        cfg_path=cfg_path,
        state_dir=state_dir,
        sched=cfg_path.parent / "account_schedule.yaml",
        last_good=state_dir / "account_schedule.last_good.yaml",
    )


def test_account_schedule_unknown_account_warns_and_keeps_last_good(tmp_path: Path) -> None:
    env = _schedule_env(tmp_path)
    weekend = (
        "accounts:\n"
        "  deepseek_acc01:\n"
        "    blackout_windows:\n"
        '      - days: ["sat", "sun"]\n'
        '        hours: "09:00-18:00"\n'
    )
    env.sched.write_text(weekend, encoding="utf-8")
    cfg, warnings = apply_account_schedule(env.base, env.cfg_path, state_dir=env.state_dir)
    assert warnings == [] and len(cfg.accounts["deepseek_acc01"].blackout_windows) == 1
    assert env.last_good.read_text(encoding="utf-8") == weekend

    # a typo'd account id: warn + ignore that entry, still apply the valid one, DO NOT overwrite last_good
    env.sched.write_text(
        "accounts:\n"
        "  deepseek_ac01:  # typo: the real id is deepseek_acc01\n"
        "    blackout_windows:\n"
        '      - days: ["mon"]\n'
        '        hours: "00:00-23:59"\n'
        "  codex_acc01:\n"
        "    blackout_windows:\n"
        '      - days: ["sun"]\n'
        '        hours: "00:00-01:00"\n',
        encoding="utf-8",
    )
    cfg, warnings = apply_account_schedule(env.base, env.cfg_path, state_dir=env.state_dir)
    assert len(warnings) == 1 and "unknown account deepseek_ac01 (" in warnings[0]
    assert len(cfg.accounts["codex_acc01"].blackout_windows) == 1  # valid entries still apply
    assert cfg.accounts["deepseek_acc01"].blackout_windows == ()  # the typo'd entry touched nothing
    assert env.last_good.read_text(encoding="utf-8") == weekend  # last-good snapshot NOT overwritten

    # why it matters: a later broken file falls back to the REAL last-good schedule, not the typo'd one
    env.sched.write_text("accounts:\n  deepseek_acc01: [unclosed\n", encoding="utf-8")
    cfg, warnings = apply_account_schedule(env.base, env.cfg_path, state_dir=env.state_dir)
    assert any("keeping last-good" in warning for warning in warnings)
    restored = cfg.accounts["deepseek_acc01"].blackout_windows
    assert len(restored) == 1 and restored[0].days == (5, 6)  # the weekend window survived
    assert cfg.accounts["codex_acc01"].blackout_windows == ()  # ...and the typo'd file's entries did not


def test_account_schedule_explicit_empty_days_is_rejected_fail_closed(tmp_path: Path) -> None:
    env = _schedule_env(tmp_path)
    env.sched.write_text(
        "accounts:\n"
        "  deepseek_acc01:\n"
        "    blackout_windows:\n"
        "      - days: []\n"
        '        hours: "09:00-18:00"\n'
        "  codex_acc01:\n"
        "    blackout_windows:\n"
        '      - hours: "09:00-18:00"\n',  # omitted days == all 7 days
        encoding="utf-8",
    )
    cfg, warnings = apply_account_schedule(env.base, env.cfg_path, state_dir=env.state_dir)
    assert len(warnings) == 1
    assert "Rejected account_schedule.yaml entry for deepseek_acc01" in warnings[0]
    assert "must not be empty" in warnings[0] and "fail-closed" in warnings[0]
    blocked = cfg.accounts["deepseek_acc01"].blackout_windows
    assert len(blocked) == 1 and blocked[0].always_blocked is True
    # fail-closed: blocked on a Monday noon and on a Sunday night alike
    assert account_in_blackout(cfg.accounts["deepseek_acc01"], MONDAY_NOON_HKT) is not None
    assert account_in_blackout(cfg.accounts["deepseek_acc01"], SUNDAY_NIGHT_HKT) is not None
    assert cfg.accounts["codex_acc01"].blackout_windows[0].days == ()  # the other entry is fine
    assert not env.last_good.exists()  # a file with a rejected entry never becomes the last-good snapshot

    # only an omitted or `null` `days` means "all 7 days"
    assert _parse_blackout_days(None, "ctx") == ()
    with pytest.raises(ConfigValidationError, match=r"ctx\.days must not be empty"):
        _parse_blackout_days([], "ctx")


def test_last_good_temp_file_name_is_unique_per_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_dir = tmp_path / "state"
    replaced: list[tuple[str, int]] = []
    real_replace = os.replace

    def _recording_replace(src: Any, dst: Any, **kwargs: Any) -> None:
        replaced.append((os.path.basename(os.fspath(src)), threading.get_ident()))
        real_replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", _recording_replace)

    _save_last_good_account_schedule(state_dir, "single writer\n")
    ((name, ident),) = replaced
    assert name == f".account_schedule.last_good.{os.getpid()}.{threading.get_ident()}.tmp"
    assert ident == threading.get_ident()

    # 8 threads of one process writing at once: each thread gets its OWN temp file (nothing is clobbered)
    replaced.clear()
    barrier = threading.Barrier(8)

    def _write(idx: int) -> None:
        barrier.wait()
        _save_last_good_account_schedule(state_dir, f"writer-{idx}\n" * 200)

    threads = [threading.Thread(target=_write, args=(idx,)) for idx in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(replaced) == 8
    assert len({name for name, _ in replaced}) == 8 and len({ident for _, ident in replaced}) == 8
    for name, ident in replaced:
        assert name == f".account_schedule.last_good.{os.getpid()}.{ident}.tmp"
    final = (state_dir / "account_schedule.last_good.yaml").read_text(encoding="utf-8")
    assert final in {f"writer-{idx}\n" * 200 for idx in range(8)}  # never a torn mix of two writers
    assert stat.S_IMODE(os.stat(state_dir / "account_schedule.last_good.yaml").st_mode) == 0o600
    assert not [p for p in state_dir.iterdir() if p.name.endswith(".tmp")]  # no temp leftovers


def _record_terminate_pgid(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Replace the worker terminator with a recorder (no real signal is sent) that reports success."""
    graces: list[float] = []

    def _fake_terminate(pgid: int, start_time: str, attempt_id: str, grace: float) -> ProcessState:
        graces.append(grace)
        return ProcessState.CONFIRMED_GONE

    monkeypatch.setattr(runner_mod, "terminate_pgid", _fake_terminate)
    return graces


def test_cancel_task_still_cancels_when_the_account_schedule_is_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, cfg = _compat_service(tmp_path)
    repo = _init_git_repo(tmp_path / "repo")
    svc.refresh_quotas(cfg)  # resolve the account so the claim below can route
    queued = _new_explore_task(svc, repo)
    running = _new_explore_task(svc, repo)
    attempt_id = _claim_and_run(svc, cfg, running["task_id"], time.time())
    graces = _record_terminate_pgid(monkeypatch)

    # no last-good snapshot + a file-level corruption that names no configured account -> load_config() raises
    (svc.config_path.parent / "account_schedule.yaml").write_text("not_accounts: [[[broken\n", encoding="utf-8")
    with pytest.raises(ConfigValidationError):
        svc.load_config()

    # ...yet the emergency stop still works, with the built-in default kill grace
    assert svc.cancel_task(queued["task_id"]) == {"state": "cancelled", "attempt_id": None}
    res = svc.cancel_task(running["task_id"])
    assert res["state"] == "cancelled" and res["attempt_id"] == attempt_id
    assert graces == [float(ExecutionDefaults().kill_grace_seconds)] == [5.0]
    with svc.db.readonly() as conn:
        statuses = {
            r["task_id"]: r["status"]
            for r in conn.execute(
                "SELECT t.task_id, tr.status FROM tasks t JOIN turns tr "
                "ON tr.task_id=t.task_id AND tr.turn_id=t.latest_turn_id"
            )
        }
    assert statuses == {queued["task_id"]: "cancelled", running["task_id"]: "cancelled"}


def test_cancel_task_uses_the_configured_grace_when_config_is_healthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, cfg = _compat_service(tmp_path, kill_grace_seconds=9)
    repo = _init_git_repo(tmp_path / "repo")
    svc.refresh_quotas(cfg)  # resolve the account so the claim below can route
    task = _new_explore_task(svc, repo)
    _claim_and_run(svc, cfg, task["task_id"], time.time())
    graces = _record_terminate_pgid(monkeypatch)
    assert svc.cancel_task(task["task_id"])["state"] == "cancelled"
    assert graces == [9.0]  # the tolerant path is only taken when loading the config actually fails


def test_shell_cancel_task_survives_a_broken_account_schedule(
    shell: SimpleNamespace, tmp_path: Path
) -> None:
    mcp = mcp_server.create_mcp_server()
    repo = _init_git_repo(tmp_path / "repo")
    created = _call_tool(
        mcp, "create_task", {"role": "explore", "prompt": "p", "workdir": str(repo), "title": "to cancel"}
    )
    (shell.config_path.parent / "account_schedule.yaml").write_text("not_accounts: [[[broken\n", encoding="utf-8")
    # every tool that needs the config reports the breakage as structured JSON ...
    res = _call_tool(mcp, "engine_status", {})
    assert res["error_code"] == "task_failed" and "Invalid account_schedule.yaml" in res["detail"]
    # ... while the emergency stop keeps working
    assert _call_tool(mcp, "cancel_task", {"task_id": created["task_id"]}) == {"state": "cancelled", "attempt_id": None}


# ---------------------------------------------------------------------------
# Pay-as-you-go balance API probe, routing & tmux CNY display (DeepSeek)
# ---------------------------------------------------------------------------


def test_deepseek_balance_probe_routing_db_and_tmux_cny(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    from urllib.error import HTTPError

    from agent_broker.adapters.anthropic_compat import (
        BALANCE_API_SOURCE,
        _parse_balance_payload,
    )
    from agent_broker.models import RoleMode

    # 1. Pure payload parsing: prefers CNY over USD, handles unavailable/empty/bad payloads.
    assert _parse_balance_payload(
        {
            "is_available": True,
            "balance_infos": [
                {"currency": "USD", "total_balance": "0.00"},
                {"currency": "CNY", "total_balance": "49.99"},
            ],
        }
    ) == (True, 49.99, "CNY")
    assert _parse_balance_payload(
        {"is_available": False, "balance_infos": [{"currency": "CNY", "total_balance": "0.00"}]}
    ) == (False, 0.0, "CNY")
    assert _parse_balance_payload({"is_available": True, "balance_infos": []}) is None

    # 2. Live-shaped probe via monkeypatched urlopen: CNY balance -> balance_api snapshot,
    #    persisted in DB, bypasses local_window_budget, and renders ¥ in wide & narrow tmux pills.
    cfg_dir = tmp_path / "ds_cfg"
    cfg_dir.mkdir()
    (cfg_dir / "api_key").write_text("sk-unit-test-ds\n", encoding="utf-8")
    bal_payload = {
        "is_available": True,
        "balance_infos": [
            {"currency": "USD", "total_balance": "0.00"},
            {"currency": "CNY", "total_balance": "50.00"},
        ],
    }

    class _FakeResp:
        def __init__(self, body: str) -> None:
            self._body = body.encode("utf-8")

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

    seen_urls: list[str] = []

    def _fake_urlopen(req: Any, timeout: float = 0.0) -> _FakeResp:
        seen_urls.append(req.full_url)
        return _FakeResp(json.dumps(bal_payload))

    monkeypatch.setattr("agent_broker.adapters.anthropic_compat.urlopen", _fake_urlopen)

    adapter = build_default_registry().get("deepseek")
    drv = DriverConfig(driver_id="deepseek", binary="claude", capabilities=frozenset({RoleMode.READ_ONLY, RoleMode.WRITE}))
    acct = AccountConfig(
        account_id="deepseek_acc01",
        driver="deepseek",
        auth_isolation=AuthIsolationConfig(
            mode="isolated",
            env={
                "DEEPSEEK_CONFIG_DIR": str(cfg_dir),
                "DEEPSEEK_BASE_URL": "https://api.deepseek.com/anthropic",
                "DEEPSEEK_BALANCE_URL": "https://api.deepseek.com/user/balance",
            },
        ),
    )
    pr = adapter.probe_quota(drv, acct, timeout_s=5.0)
    assert seen_urls == ["https://api.deepseek.com/user/balance"]
    assert pr.error_code is None
    snap = pr.snapshots_by_bucket["default"]
    assert snap.source == BALANCE_API_SOURCE
    assert snap.ordinary_usage_allowed is True
    assert snap.balance_amount == 50.0 and snap.balance_currency == "CNY"

    # Zero balance -> ordinary_usage_allowed=False (router blocks cleanly).
    bal_payload["balance_infos"][1]["total_balance"] = "0.00"
    pr_zero = adapter.probe_quota(drv, acct, timeout_s=5.0)
    assert pr_zero.snapshots_by_bucket["default"].ordinary_usage_allowed is False
    assert pr_zero.snapshots_by_bucket["default"].balance_amount == 0.0

    # HTTP 401 -> AUTH_ERROR
    def _fake_401(req: Any, timeout: float = 0.0) -> Any:
        raise HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))

    monkeypatch.setattr("agent_broker.adapters.anthropic_compat.urlopen", _fake_401)
    assert adapter.probe_quota(drv, acct, timeout_s=5.0).error_code == ErrorCode.AUTH_ERROR

    # 3. End-to-end DB round-trip + router bypass of local_window_budget + tmux CNY pill.
    monkeypatch.setattr("agent_broker.adapters.anthropic_compat.urlopen", _fake_urlopen)
    bal_payload["balance_infos"][1]["total_balance"] = "50.00"
    svc, cfg = _compat_service(tmp_path / "svc", local_window_budget=1)
    # Attach DEEPSEEK_BALANCE_URL to the generated config and reload.
    raw_cfg = yaml.safe_load(svc.config_path.read_text(encoding="utf-8"))
    raw_cfg["accounts"]["deepseek_acc01"]["auth_isolation"]["env"]["DEEPSEEK_BALANCE_URL"] = (
        "https://api.deepseek.com/user/balance"
    )
    svc.config_path.write_text(yaml.safe_dump(raw_cfg), encoding="utf-8")
    cfg, _ = svc.load_config()
    svc.refresh_quotas(cfg)
    status = svc.engine_status()
    w = _worker(status, "deepseek_acc01")
    assert w["quota_source"] == BALANCE_API_SOURCE
    assert w["balance"] == {"amount": 50.0, "currency": "CNY"}
    assert w["eligible"] is True
    assert "local_window" not in w

    wide = ts.render_tmux_status(status, now=TMUX_NOW)
    narrow = ts.render_tmux_status(status, narrow=True, now=TMUX_NOW)
    assert "DeepSeek ¥50" in ts.strip_tmux_tags(wide)
    assert "DS ¥50" in ts.strip_tmux_tags(narrow)
    assert "#[bg=colour159]" in wide

    # Low & zero balance formatting + drained bar when balance == 0
    low_out = ts.render_tmux_status(
        {
            "workers": [
                {
                    "worker_id": "deepseek_acc01",
                    "enabled": True,
                    "driver": "deepseek",
                    "account": "deepseek_acc01",
                    "quota_key": "deepseek_acc01:default",
                    "quota_source": BALANCE_API_SOURCE,
                    "freshness": "fresh",
                    "windows": {},
                    "balance": {"amount": 8.5, "currency": "CNY"},
                }
            ]
        },
        now=TMUX_NOW,
    )
    assert "DeepSeek ¥8" in ts.strip_tmux_tags(low_out)
    assert "#[fg=colour160]" in low_out

    zero_out = ts.render_tmux_status(
        {
            "workers": [
                {
                    "worker_id": "deepseek_acc01",
                    "enabled": True,
                    "driver": "deepseek",
                    "account": "deepseek_acc01",
                    "quota_key": "deepseek_acc01:default",
                    "quota_source": BALANCE_API_SOURCE,
                    "freshness": "fresh",
                    "windows": {},
                    "balance": {"amount": 0.0, "currency": "CNY"},
                }
            ]
        },
        now=TMUX_NOW,
    )
    assert "DeepSeek ¥0" in ts.strip_tmux_tags(zero_out)
    assert "#[bg=colour253]" in zero_out


def test_driver_name_explicit_override_picks_role_matched_worker(tmp_path: Path) -> None:
    """Explicit driver-name override (e.g. worker='deepseek') prefers role-dedicated workers."""
    from agent_broker.router import resolve_requested_workers

    ds_dir = tmp_path / "deepseek_acc01"
    ds_dir.mkdir()
    raw = {
        "schema_version": 1,
        "drivers": {"deepseek": {"binary": "claude", "enabled": True, "capabilities": ["read_only", "write"]}},
        "accounts": {
            "deepseek_acc01": {
                "driver": "deepseek",
                "enabled": True,
                "auth_isolation": {"mode": "isolated", "env": {"DEEPSEEK_CONFIG_DIR": str(ds_dir)}},
            }
        },
        "workers": {
            "deepseek_acc01": {
                "account": "deepseek_acc01",
                "quota_bucket": "default",
                "model": "deepseek-v4-pro",
                "roles_allowed": ["review", "plan_review", "code_review"],
            },
            "deepseek_flash_acc01": {
                "account": "deepseek_acc01",
                "quota_bucket": "default",
                "model": "deepseek-flash",
                "roles_allowed": ["explore", "implement", "test"],
            },
        },
        "roles": {
            "explore": {"pool": "p", "mode": "read_only"},
            "implement": {"pool": "p", "mode": "write"},
            "test": {"pool": "p", "mode": "write"},
            "review": {"pool": "r", "mode": "read_only"},
            "plan_review": {"pool": "r", "mode": "read_only"},
            "code_review": {"pool": "r", "mode": "read_only"},
        },
        "pools": {
            "p": {"tiers": [{"name": "primary", "workers": ["deepseek_flash_acc01"]}]},
            "r": {"tiers": [{"name": "primary", "workers": ["deepseek_acc01"]}]},
        },
    }
    cfg = parse_and_validate_config(yaml.safe_dump(raw), driver_buckets=build_default_registry().driver_buckets())

    for r in ("review", "plan_review", "code_review"):
        assert resolve_requested_workers(cfg, "deepseek", role_name=r) == ["deepseek_acc01"]
    for r in ("explore", "implement", "test"):
        assert resolve_requested_workers(cfg, "deepseek", role_name=r) == ["deepseek_flash_acc01"]
    # Exact worker_id override still bypasses driver-level narrowing.
    assert resolve_requested_workers(cfg, "deepseek_acc01", role_name="explore") == ["deepseek_acc01"]
    assert resolve_requested_workers(cfg, "deepseek_flash_acc01", role_name="review") == ["deepseek_flash_acc01"]
