"""Unit + real-sandbox tests for agent_broker.ro_sandbox (plan §2.6.1 / §2.6.3).

Unit tests are pure logic (monkeypatch, no real sandbox). The §2.6.3 group runs a
real macOS Seatbelt profile and therefore lives outside the `/tmp` + `$TMPDIR`
whitelist (pytest's `tmp_path` would be writable inside the sandbox).
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_broker import ro_sandbox as rs
from agent_broker.adapters import agy as agy_mod
from agent_broker.adapters import claude as claude_mod
from agent_broker.adapters import kimi as kimi_mod
from agent_broker.models import (
    AccountConfig,
    AuthIsolationConfig,
    DriverConfig,
    RoleMode,
    WorkerConfig,
)

SELFTEST_ROOT = Path.home() / ".cache" / "agent-broker-ro-selftest"

DARWIN = sys.platform == "darwin"
LINUX = sys.platform.startswith("linux")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _clean_probe_state(monkeypatch: pytest.MonkeyPatch):
    """每个用例都从"无缓存、无应急开关"开始。"""
    rs._BACKEND_CACHE.clear()
    monkeypatch.delenv("AGENT_BROKER_RO_SANDBOX", raising=False)
    yield
    rs._BACKEND_CACHE.clear()


def _patch_platform(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setattr(rs.sys, "platform", value)


def _fake_libc(*, fail_at: int | None = None, prctl_rc: int = 0) -> SimpleNamespace:
    """假 libc：记录 syscall 序号，可指定第 N 次调用返回 -1。"""
    calls: list[int] = []

    def _syscall(*args):
        n = int(getattr(args[0], "value", args[0]))
        calls.append(n)
        if fail_at is not None and len(calls) == fail_at:
            return -1
        if n == 444:
            # 必须返回真实 fd：实现会在 finally 里 os.close(ruleset_fd)
            return os.open(os.devnull, os.O_RDONLY)
        return 0

    def _prctl(*args):
        return prctl_rc

    return SimpleNamespace(syscall=_syscall, prctl=_prctl, calls=calls)


class _FakeCompleted:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _fake_run(fail_when):
    def _run(argv, *args, **kwargs):
        if fail_when(list(argv)):
            return _FakeCompleted(1, "", "boom")
        return _FakeCompleted(0, "ok\n", "")

    return _run


# --------------------------------------------------------------------------- #
# §2.6.1-1 能力探测
# --------------------------------------------------------------------------- #


def test_detect_backend_macos_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_platform(monkeypatch, "darwin")
    hits: list[int] = []
    monkeypatch.setattr(rs, "probe_macos_sandbox", lambda: hits.append(1) or True)
    assert rs.detect_ro_sandbox_backend() == "seatbelt"
    assert rs.detect_ro_sandbox_backend() == "seatbelt"
    assert len(hits) == 1  # 模块级缓存命中，不重复探测


def test_detect_backend_macos_probe_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_platform(monkeypatch, "darwin")
    monkeypatch.setattr(rs, "probe_macos_sandbox", lambda: False)
    assert rs.detect_ro_sandbox_backend() is None


def test_detect_backend_linux_abi_2_failclosed(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_platform(monkeypatch, "linux")
    monkeypatch.setattr(rs, "landlock_abi_version", lambda: 2)
    assert rs.detect_ro_sandbox_backend() is None


def test_detect_backend_linux_abi_8_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_platform(monkeypatch, "linux")
    monkeypatch.setattr(rs, "landlock_abi_version", lambda: 8)
    assert rs.detect_ro_sandbox_backend() == "landlock"


def test_detect_backend_unknown_arch_failclosed(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_platform(monkeypatch, "linux")
    monkeypatch.setattr(rs.platform, "machine", lambda: "mips64")
    assert rs.landlock_abi_version() == 0
    assert rs.detect_ro_sandbox_backend() is None


def test_detect_backend_env_switch_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_platform(monkeypatch, "darwin")
    monkeypatch.setattr(rs, "probe_macos_sandbox", lambda: True)
    assert rs.detect_ro_sandbox_backend() == "seatbelt"      # 先把缓存填上
    monkeypatch.setenv("AGENT_BROKER_RO_SANDBOX", "0")
    assert rs.detect_ro_sandbox_backend() is None            # 开关优先于缓存


def test_probe_macos_sandbox_rejects_non_darwin(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_platform(monkeypatch, "linux")
    assert rs.probe_macos_sandbox() is False


# --------------------------------------------------------------------------- #
# §2.6.1-2/3/4 Seatbelt profile
# --------------------------------------------------------------------------- #


def test_seatbelt_profile_contains_required_paths_and_denies_default_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin = tmp_path / "pin"
    pin.mkdir()
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    monkeypatch.setenv("TMPDIR", str(tmpdir))

    dirs, files = rs.macos_writable_paths(pin)
    profile = rs.build_seatbelt_profile(writable_dirs=dirs, writable_files=files)

    assert "(deny file-write*)" in profile
    assert profile.index("(deny file-write*)") < profile.index("(allow file-write*")
    for expected in ("/private/tmp", os.path.realpath(str(tmpdir)), os.path.realpath(str(pin))):
        assert expected in profile
    keychains = os.path.realpath(str(Path.home() / "Library" / "Keychains"))
    if os.path.isdir(keychains):
        assert keychains in profile
    assert "/dev/null" in profile
    assert "/dev/tty" in profile or not os.path.exists("/dev/tty")
    assert 'file-ioctl' in profile
    assert '(allow file-write* (regex #"^/dev/ttys[0-9]+$"))' in profile
    assert '(allow file-ioctl (regex #"^/dev/ttys[0-9]+$"))' in profile


def test_linux_writable_paths_includes_pty_devices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin = tmp_path / "pin"
    pin.mkdir()
    monkeypatch.setattr(rs.os.path, "exists", lambda p: True)
    _dirs, files = rs.linux_writable_paths(pin)
    for dev in ("/dev/null", "/dev/tty", "/dev/ptmx", "/dev/pts"):
        assert dev in files, dev


def test_seatbelt_path_escaping_and_rejection() -> None:
    assert rs._sbpl_str('/tmp/a"b\\c') == '"/tmp/a\\"b\\\\c"'
    for bad in ("/tmp/a\nb", "/tmp/a\x00b", "/tmp/a\x7fb"):
        with pytest.raises(rs.RoSandboxUnavailable):
            rs._sbpl_str(bad)
    with pytest.raises(rs.RoSandboxUnavailable):
        rs.build_seatbelt_profile(writable_dirs=["/tmp/bad\npath"], writable_files=[])


def test_seatbelt_uses_realpath_for_symlinked_pin_dir(tmp_path: Path) -> None:
    real_pin = tmp_path / "real_pin"
    real_pin.mkdir()
    link_pin = tmp_path / "link_pin"
    link_pin.symlink_to(real_pin)

    dirs, _files = rs.macos_writable_paths(link_pin)
    assert os.path.realpath(str(real_pin)) in dirs
    assert str(link_pin) not in dirs


def test_wrap_cmd_seatbelt_inlines_profile() -> None:
    profile = "(version 1)\n"
    cmd = rs.wrap_cmd_seatbelt(["claude", "--version"], profile)
    assert cmd[0] == rs.SANDBOX_EXEC
    assert cmd[1] == "-p"
    assert cmd[2] == profile
    assert cmd[3:] == ["claude", "--version"]


# --------------------------------------------------------------------------- #
# §2.6.1-5/6/7/8 Landlock
# --------------------------------------------------------------------------- #


def test_landlock_handled_mask_excludes_read_and_exec() -> None:
    assert rs.HANDLED_FS & (rs.LL_FS_READ_FILE | rs.LL_FS_READ_DIR | rs.LL_FS_EXECUTE) == 0
    for bit in (
        rs.LL_FS_WRITE_FILE,
        rs.LL_FS_REMOVE_DIR,
        rs.LL_FS_REMOVE_FILE,
        rs.LL_FS_MAKE_CHAR,
        rs.LL_FS_MAKE_DIR,
        rs.LL_FS_MAKE_REG,
        rs.LL_FS_MAKE_SOCK,
        rs.LL_FS_MAKE_FIFO,
        rs.LL_FS_MAKE_BLOCK,
        rs.LL_FS_MAKE_SYM,
        rs.LL_FS_REFER,
        rs.LL_FS_TRUNCATE,
    ):
        assert rs.HANDLED_FS & bit, bit


def test_landlock_dir_and_file_flags() -> None:
    assert rs.DIR_ALLOWED_FS == rs.HANDLED_FS
    assert rs.DIR_ALLOWED_FS & rs.LL_FS_REFER
    assert rs.DIR_ALLOWED_FS & rs.LL_FS_TRUNCATE
    assert rs.FILE_ALLOWED_FS == (rs.LL_FS_WRITE_FILE | rs.LL_FS_TRUNCATE)
    for bit in (
        rs.LL_FS_MAKE_REG,
        rs.LL_FS_MAKE_DIR,
        rs.LL_FS_REMOVE_FILE,
        rs.LL_FS_REMOVE_DIR,
        rs.LL_FS_REFER,
    ):
        assert not rs.FILE_ALLOWED_FS & bit, bit


def test_landlock_sysno_mapping() -> None:
    assert rs._LANDLOCK_SYSNO["x86_64"] == (444, 445, 446)
    assert rs._LANDLOCK_SYSNO["aarch64"] == (444, 445, 446)
    assert rs._LANDLOCK_SYSNO.get("mips64") is None


def test_landlock_rule_flags_reach_syscalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _fake_libc()
    created: list = []

    class _Recording(rs._PathBeneathAttr):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(rs, "landlock_abi_version", lambda: 8)
    monkeypatch.setattr(rs.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(rs.ctypes, "CDLL", lambda *a, **k: fake)
    monkeypatch.setattr(rs, "_PathBeneathAttr", _Recording)

    rs.apply_landlock_ro_rules([str(tmp_path)], ["/dev/null"])

    # create_ruleset -> add_rule(dir) -> add_rule(file) -> restrict_self
    assert fake.calls == [444, 445, 445, 446]
    assert [int(r.allowed_access) for r in created] == [rs.DIR_ALLOWED_FS, rs.FILE_ALLOWED_FS]
    assert all(int(r.parent_fd) >= 0 for r in created)


@pytest.mark.parametrize("fail_at", [1, 2, 3])
def test_apply_landlock_failclosed_on_syscall_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_at: int
) -> None:
    fake = _fake_libc(fail_at=fail_at)
    monkeypatch.setattr(rs, "landlock_abi_version", lambda: 8)
    monkeypatch.setattr(rs.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(rs.ctypes, "CDLL", lambda *a, **k: fake)
    with pytest.raises(rs.RoSandboxUnavailable):
        rs.apply_landlock_ro_rules([str(tmp_path)], ["/dev/null"])


def test_apply_landlock_failclosed_on_prctl_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _fake_libc(prctl_rc=1)
    monkeypatch.setattr(rs, "landlock_abi_version", lambda: 8)
    monkeypatch.setattr(rs.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(rs.ctypes, "CDLL", lambda *a, **k: fake)
    with pytest.raises(rs.RoSandboxUnavailable):
        rs.apply_landlock_ro_rules([str(tmp_path)], [])


def test_apply_landlock_rejects_low_abi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rs, "landlock_abi_version", lambda: 2)
    with pytest.raises(rs.RoSandboxUnavailable):
        rs.apply_landlock_ro_rules([str(tmp_path)], [])


def test_apply_ro_sandbox_in_gate_rejects_unknown_backend() -> None:
    with pytest.raises(rs.RoSandboxUnavailable):
        rs.apply_ro_sandbox_in_gate({"backend": "nope"})
    with pytest.raises(rs.RoSandboxUnavailable):
        rs.apply_ro_sandbox_in_gate({"backend": "seatbelt"}, cmd=["claude"])
    assert rs.apply_ro_sandbox_in_gate({"backend": "seatbelt"}, cmd=[rs.SANDBOX_EXEC, "-p", "x"]) is None


def test_apply_ro_sandbox_in_gate_landlock_calls_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple] = []
    monkeypatch.setattr(
        rs, "apply_landlock_ro_rules", lambda d, f: seen.append((tuple(d), tuple(f)))
    )
    rs.apply_ro_sandbox_in_gate(
        {"backend": "landlock", "writable_dirs": ["/tmp"], "writable_files": ["/dev/null"]}
    )
    assert seen == [(("/tmp",), ("/dev/null",))]


# --------------------------------------------------------------------------- #
# §2.6.1-9/10/11 防误推护栏
# --------------------------------------------------------------------------- #


def test_pre_push_hook_atomic_and_executable(tmp_path: Path) -> None:
    pin = tmp_path / "pin"
    pin.mkdir()
    env = rs.install_git_push_guard(pin)

    hooks_dir = pin / rs.RO_HOOKS_DIRNAME
    hook = hooks_dir / rs.PRE_PUSH_HOOK_NAME
    assert hook.is_file()
    text = hook.read_text(encoding="utf-8")
    assert "exit 1" in text
    assert "只读模式禁止推送" in text
    assert "Read-only mode" in text
    assert os.access(hook, os.X_OK)
    assert sorted(p.name for p in hooks_dir.iterdir()) == [rs.PRE_PUSH_HOOK_NAME]
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "core.hooksPath"
    assert env["GIT_CONFIG_VALUE_0"] == str(hooks_dir)


def test_git_env_injection_appends_index(tmp_path: Path) -> None:
    pin = tmp_path / "pin"
    pin.mkdir()
    existing = {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "a.b",
        "GIT_CONFIG_VALUE_0": "1",
        "GIT_CONFIG_KEY_1": "c.d",
        "GIT_CONFIG_VALUE_1": "2",
    }
    env = rs.install_git_push_guard(pin, existing_env=existing)
    assert env["GIT_CONFIG_COUNT"] == "3"
    assert env["GIT_CONFIG_KEY_2"] == "core.hooksPath"
    assert env["GIT_CONFIG_VALUE_2"] == str(pin / rs.RO_HOOKS_DIRNAME)
    assert "GIT_CONFIG_KEY_0" not in env
    assert "GIT_CONFIG_KEY_1" not in env


def test_git_env_injection_rejects_bad_count(tmp_path: Path) -> None:
    pin = tmp_path / "pin"
    pin.mkdir()
    with pytest.raises(rs.RoSandboxUnavailable):
        rs.install_git_push_guard(pin, existing_env={"GIT_CONFIG_COUNT": "not-a-number"})


def test_git_selfcheck_failclosed_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rs.subprocess, "run", _fake_run(lambda argv: argv[0] == "git"))
    with pytest.raises(rs.RoSandboxUnavailable):
        rs.install_git_push_guard(tmp_path)


def test_git_selfcheck_failclosed_not_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rs.os, "access", lambda *a, **k: False)
    with pytest.raises(rs.RoSandboxUnavailable):
        rs.install_git_push_guard(tmp_path)


def test_git_selfcheck_failclosed_sh_syntax(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rs.subprocess, "run", _fake_run(lambda argv: argv[0] == "/bin/sh"))
    with pytest.raises(rs.RoSandboxUnavailable):
        rs.install_git_push_guard(tmp_path)


# --------------------------------------------------------------------------- #
# §2.6.1-12 / 14c 统一入口
# --------------------------------------------------------------------------- #


def _patch_prepare(
    monkeypatch: pytest.MonkeyPatch,
    pin: Path,
    *,
    backend: str | None = "seatbelt",
    verify: bool = True,
    hook_raises: bool = False,
) -> None:
    monkeypatch.setattr(rs, "detect_ro_sandbox_backend", lambda: backend)
    # 注意：pytest 的 tmp_path 就在 /private/tmp 下，白名单只放 pin_dir，
    # 否则 prepare_ro_sandbox 的 workdir / canary fail-closed 检查会先命中。
    monkeypatch.setattr(
        rs,
        "macos_writable_paths",
        lambda p: ([os.path.realpath(str(p))], ["/dev/null"]),
    )
    monkeypatch.setattr(
        rs,
        "linux_writable_paths",
        lambda p: ([os.path.realpath(str(p))], ["/dev/null"]),
    )
    monkeypatch.setattr(rs, "verify_seatbelt_denies_write", lambda *a, **k: verify)
    monkeypatch.setattr(rs, "verify_landlock_ro_rules", lambda *a, **k: verify)
    if hook_raises:
        def _boom(*a, **k):
            raise rs.RoSandboxUnavailable("hook boom")

        monkeypatch.setattr(rs, "install_git_push_guard", _boom)


def test_prepare_ro_sandbox_happy_path_seatbelt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pin = tmp_path / "pin"
    pin.mkdir()
    workdir = tmp_path / "repo"
    workdir.mkdir()
    _patch_prepare(monkeypatch, pin)

    spec, env = rs.prepare_ro_sandbox(pin_dir=pin, workdir=workdir)
    assert spec is not None
    assert spec.backend == "seatbelt"
    assert spec.hooks_dir == str(pin / rs.RO_HOOKS_DIRNAME)
    assert spec.seatbelt_profile and "(deny file-write*)" in spec.seatbelt_profile
    assert env["GIT_CONFIG_KEY_0"] == "core.hooksPath"
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert (pin / rs.RO_HOOKS_DIRNAME / rs.PRE_PUSH_HOOK_NAME).is_file()
    gate = spec.to_gate_dict()
    assert gate["backend"] == "seatbelt"
    assert "seatbelt_profile" not in gate


def test_prepare_ro_sandbox_happy_path_landlock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pin = tmp_path / "pin"
    pin.mkdir()
    workdir = tmp_path / "repo"
    workdir.mkdir()
    _patch_prepare(monkeypatch, pin, backend="landlock")
    monkeypatch.setattr(rs, "landlock_abi_version", lambda: 8)

    spec, env = rs.prepare_ro_sandbox(pin_dir=pin, workdir=workdir)
    assert spec is not None and spec.backend == "landlock"
    assert spec.landlock_abi == 8
    assert env["GIT_OPTIONAL_LOCKS"] == "0"


@pytest.mark.parametrize("broken", ["detect", "hook", "verify", "exception"])
def test_prepare_ro_sandbox_returns_none_on_any_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    pin = tmp_path / "pin"
    pin.mkdir()
    workdir = tmp_path / "repo"
    workdir.mkdir()

    if broken == "detect":
        _patch_prepare(monkeypatch, pin, backend=None)
    elif broken == "hook":
        _patch_prepare(monkeypatch, pin, hook_raises=True)
    elif broken == "verify":
        _patch_prepare(monkeypatch, pin, verify=False)
    else:
        _patch_prepare(monkeypatch, pin)

        def _boom(*a, **k):
            raise RuntimeError("unexpected")

        monkeypatch.setattr(rs, "build_seatbelt_profile", _boom)

    spec, env = rs.prepare_ro_sandbox(pin_dir=pin, workdir=workdir)
    assert spec is None
    assert env == {}


def test_prepare_ro_sandbox_failclosed_when_workdir_in_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin = tmp_path / "pin"
    pin.mkdir()
    monkeypatch.setattr(rs, "detect_ro_sandbox_backend", lambda: "seatbelt")
    monkeypatch.setenv("TMPDIR", str(tmp_path))   # 保证 tmp_path 一定在白名单内

    for workdir in (Path("/tmp"), tmp_path):
        spec, env = rs.prepare_ro_sandbox(pin_dir=pin, workdir=workdir)
        assert (spec, env) == (None, {}), workdir

    # 白名单内 workdir 必须在装 hook 之前就 fail-closed（无副作用）
    assert not (pin / rs.RO_HOOKS_DIRNAME).exists()


def test_prepare_ro_sandbox_failclosed_when_canary_in_whitelist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin = tmp_path / "pin"
    pin.mkdir()
    workdir = tmp_path / "repo"
    workdir.mkdir()
    # 让 pin_dir 的父目录整体进入白名单 -> canary 落在白名单内
    monkeypatch.setattr(rs, "detect_ro_sandbox_backend", lambda: "seatbelt")
    monkeypatch.setattr(
        rs, "macos_writable_paths", lambda p: ([os.path.realpath(str(tmp_path))], [])
    )
    spec, env = rs.prepare_ro_sandbox(pin_dir=pin, workdir=workdir)
    assert (spec, env) == (None, {})


def test_ro_readonly_system_prompt_covers_hard_rules() -> None:
    text = rs.RO_READONLY_SYSTEM_PROMPT
    assert "git push" in text
    assert "mode=ro" in text
    assert "immutable=1" in text
    assert "只读沙箱" in text


def test_ro_agy_plan_allows_command_is_locked_to_branch_b() -> None:
    assert rs.RO_AGY_PLAN_ALLOWS_COMMAND is False


# --------------------------------------------------------------------------- #
# §2.6.1-14b Linux 真实 Landlock 子进程
# --------------------------------------------------------------------------- #


@pytest.mark.skipif(not LINUX, reason="landlock 仅 Linux")
def test_landlock_real_subprocess_on_linux(tmp_path: Path) -> None:
    if rs.landlock_abi_version() < rs.MIN_LANDLOCK_ABI:
        pytest.skip("kernel landlock ABI < 3")
    pin = tmp_path / "pin"
    pin.mkdir()
    canary = tmp_path / "canary"
    dirs, files = rs.linux_writable_paths(pin)
    assert rs.verify_landlock_ro_rules(dirs, files, canary, pin) is True
    assert not canary.exists()
    # PTY 分配必须可用（允许只读 ssh / 交互子命令）
    payload = json.dumps({"dirs": dirs, "files": files})
    code = (
        "import json, os, pty, sys\n"
        "from agent_broker.ro_sandbox import apply_landlock_ro_rules\n"
        "d = json.loads(sys.argv[1])\n"
        "apply_landlock_ro_rules(d['dirs'], d['files'])\n"
        "m, s = pty.openpty()\n"
        "os.write(s, b'ok')\n"
        "assert os.read(m, 2) == b'ok'\n"
        "os.close(m); os.close(s)\n"
    )
    p = subprocess.run([sys.executable, "-c", code, payload], capture_output=True, text=True, timeout=5)
    assert p.returncode == 0, p.stderr


# --------------------------------------------------------------------------- #
# §2.6.3 macOS 真实沙箱测试（白名单之外的专用目录）
# --------------------------------------------------------------------------- #

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "ro-selftest",
    "GIT_AUTHOR_EMAIL": "ro-selftest@example.invalid",
    "GIT_COMMITTER_NAME": "ro-selftest",
    "GIT_COMMITTER_EMAIL": "ro-selftest@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(repo), env=_GIT_ENV,
        capture_output=True, text=True, timeout=60, check=True,
    )


def _repo_snapshot(repo: Path) -> tuple[str, dict[str, str]]:
    status = _git(repo, "status", "--porcelain").stdout
    files = {}
    for p in sorted(repo.rglob("*")):
        if p.is_file() and ".git" not in p.relative_to(repo).parts:
            files[str(p.relative_to(repo))] = p.read_bytes().hex()
    return status, files


def _run_sandboxed(ctx: SimpleNamespace, argv: list[str], cwd: Path | None = None):
    cmd = rs.wrap_cmd_seatbelt(list(argv), ctx.spec.seatbelt_profile)
    return subprocess.run(
        cmd, cwd=str(cwd or ctx.repo), env={**_GIT_ENV, **ctx.env},
        capture_output=True, text=True, timeout=120,
    )


@pytest.fixture
def ro_real_env():
    if not DARWIN:
        pytest.skip("Seatbelt 仅 macOS")
    pid_dir = SELFTEST_ROOT / f"p-{os.getpid()}"
    base = pid_dir / f"t-{uuid.uuid4().hex[:8]}"
    assert str(base).startswith(str(SELFTEST_ROOT))
    try:
        base.mkdir(parents=True)
        repo = base / "repo"
        (repo / "other").mkdir(parents=True)
        (repo / "file.txt").write_text("hello\n", encoding="utf-8")
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "init")

        remote = base / "remote.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", str(remote)],
            env=_GIT_ENV, capture_output=True, text=True, timeout=60, check=True,
        )
        _git(repo, "remote", "add", "origin", str(remote))

        # WAL 模式 sqlite：把 db / -wal / -shm 三个文件一起放进仓库，保证只读可读
        src_db = base / "src.db"
        conn = sqlite3.connect(src_db)
        conn.execute("pragma journal_mode=wal")
        conn.execute("create table t(x integer)")
        conn.execute("insert into t values (1),(2)")
        conn.commit()
        for suffix in ("", "-wal", "-shm"):
            src = Path(str(src_db) + suffix)
            if src.exists():
                shutil.copy2(src, repo / f"wal.db{suffix}")
        conn.close()

        pin = base / "pin"
        pin.mkdir()
        spec, env = rs.prepare_ro_sandbox(pin_dir=pin, workdir=repo)
        assert spec is not None, "macOS 上真实沙箱必须可用（fail-closed 会退回无 Bash）"
        assert spec.backend == "seatbelt"

        yield SimpleNamespace(
            base=base, repo=repo, pin=pin, remote=remote, spec=spec, env=env,
            snapshot=_repo_snapshot(repo),
        )
    finally:
        if base.exists():
            shutil.rmtree(base, ignore_errors=True)
        for leftover in (pid_dir, SELFTEST_ROOT):
            try:
                leftover.rmdir()          # 仅在空目录时成功；其他进程在用则保留
            except OSError:
                pass


@pytest.mark.skipif(not DARWIN, reason="Seatbelt 仅 macOS")
def test_real_sandbox_allows_pty_allocation_while_denying_writes(ro_real_env) -> None:
    ctx = ro_real_env
    code = (
        "import os, pty\n"
        "m, s = pty.openpty()\n"
        "os.write(s, b'ok')\n"
        "assert os.read(m, 2) == b'ok'\n"
        "os.close(m); os.close(s)\n"
        "print('PTY_OK')\n"
    )
    r = _run_sandboxed(ctx, [sys.executable, "-c", code])
    assert r.returncode == 0 and "PTY_OK" in r.stdout, (r.returncode, r.stdout, r.stderr)
    # 仓库文件依然严格禁止写入
    r_w = _run_sandboxed(ctx, ["/bin/sh", "-c", f"echo bad >> {ctx.repo / 'file.txt'}"])
    assert r_w.returncode != 0
    assert _repo_snapshot(ctx.repo) == ctx.snapshot


@pytest.mark.skipif(not DARWIN, reason="Seatbelt 仅 macOS")
def test_real_sandbox_denies_six_write_classes(ro_real_env) -> None:
    ctx = ro_real_env
    repo = ctx.repo
    attempts = {
        "overwrite": ["/bin/sh", "-c", f"echo x > {repo}/file.txt"],
        "create": ["/usr/bin/touch", str(repo / "new.txt")],
        "delete": ["/bin/rm", str(repo / "file.txt")],
        "move": ["/bin/mv", str(repo / "file.txt"), str(repo / "other" / "file.txt")],
        "hardlink": ["/bin/ln", str(repo / "file.txt"), str(repo / "link.txt")],
        "truncate": ["/bin/sh", "-c", f": > {repo}/file.txt"],
    }
    for name, argv in attempts.items():
        p = _run_sandboxed(ctx, argv)
        assert p.returncode != 0, f"{name} 应被拒绝: {p.stdout} {p.stderr}"
        assert "not permitted" in (p.stderr + p.stdout).lower() or p.returncode != 0

    assert _repo_snapshot(repo) == ctx.snapshot
    assert not (repo / "new.txt").exists()
    assert not (repo / "link.txt").exists()
    assert (repo / "file.txt").read_text(encoding="utf-8") == "hello\n"


@pytest.mark.skipif(not DARWIN, reason="Seatbelt 仅 macOS")
def test_real_sandbox_denies_host_path_write(ro_real_env) -> None:
    ctx = ro_real_env
    canary = Path.home() / f"ro_sandbox_canary_{os.getpid()}"
    try:
        p = _run_sandboxed(ctx, ["/usr/bin/touch", str(canary)])
        assert p.returncode != 0
        assert not canary.exists()
    finally:
        canary.unlink(missing_ok=True)


@pytest.mark.skipif(not DARWIN, reason="Seatbelt 仅 macOS")
def test_real_sandbox_blocks_git_push(ro_real_env) -> None:
    ctx = ro_real_env
    p = _run_sandboxed(ctx, ["git", "push", "origin", "HEAD"])
    assert p.returncode != 0
    assert "只读模式禁止推送" in p.stderr
    refs = subprocess.run(
        ["git", "--git-dir", str(ctx.remote), "for-each-ref"],
        env=_GIT_ENV, capture_output=True, text=True, timeout=60,
    )
    assert refs.stdout.strip() == ""
    assert _repo_snapshot(ctx.repo) == ctx.snapshot


@pytest.mark.skipif(not DARWIN, reason="Seatbelt 仅 macOS")
def test_real_sandbox_allows_readonly_queries(ro_real_env) -> None:
    ctx = ro_real_env
    repo = ctx.repo

    st = _run_sandboxed(ctx, ["git", "status", "--porcelain"])
    assert st.returncode == 0, st.stderr
    assert "index.lock" not in st.stderr

    lg = _run_sandboxed(ctx, ["git", "log", "--oneline"])
    assert lg.returncode == 0 and "init" in lg.stdout

    df = _run_sandboxed(ctx, ["git", "diff"])
    assert df.returncode == 0

    sq = _run_sandboxed(ctx, ["sqlite3", "-readonly", "wal.db", "select count(*) from t"])
    assert sq.returncode == 0, sq.stderr
    assert sq.stdout.strip() == "2"

    pin_probe = ctx.pin / "write-ok"
    p = _run_sandboxed(ctx, ["/usr/bin/touch", str(pin_probe)])
    assert p.returncode == 0, p.stderr
    assert pin_probe.exists()
    pin_probe.unlink()

    tmp_probe = Path("/private/tmp") / f"ro-sandbox-selftest-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        p = _run_sandboxed(ctx, ["/usr/bin/touch", str(tmp_probe)])
        assert p.returncode == 0, p.stderr
        assert tmp_probe.exists()
    finally:
        tmp_probe.unlink(missing_ok=True)

    assert _repo_snapshot(repo) == ctx.snapshot


@pytest.mark.skipif(not DARWIN, reason="Seatbelt 仅 macOS")
def test_real_sandbox_canary_helper(ro_real_env) -> None:
    ctx = ro_real_env
    canary = ctx.pin.parent / f".ro-canary-{os.getpid()}"
    try:
        assert rs.verify_seatbelt_denies_write(ctx.spec.seatbelt_profile, canary, ctx.pin) is True
        assert not canary.exists()
    finally:
        canary.unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# §2.6.1-13 / 13c / 14  _exec-gate 沙箱施加（T6）
# --------------------------------------------------------------------------- #

_GATE_STDERR = "agent-broker: ro_sandbox enforcement failed"


def _run_gate(spec: dict, *, go: dict | None = None, timeout: int = 30):
    line = json.dumps(
        go if go is not None else {"go": True, "turn_deadline_at": time.time() + 60}
    ) + "\n"
    return subprocess.run(
        [sys.executable, "-m", "agent_broker.cli", "_exec-gate", json.dumps(spec)],
        input=line, text=True, capture_output=True, timeout=timeout,
    )


def _gate_base(tmp_path: Path, marker: Path) -> dict:
    return {
        "cmd": [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('RAN')"],
        "cwd": str(tmp_path),
    }


def test_exec_gate_applies_landlock_before_exec(tmp_path: Path) -> None:
    marker = tmp_path / "executed.txt"
    base = _gate_base(tmp_path, marker)

    # 1. Landlock 施加失败（路径不存在 / 非 Linux）-> 129，绝不 exec
    r = _run_gate(
        {
            **base,
            "ro_sandbox": {
                "backend": "landlock",
                "writable_dirs": ["/nonexistent_ro_path"],
                "writable_files": [],
            },
        }
    )
    assert r.returncode == 129, (r.returncode, r.stdout, r.stderr)
    assert _GATE_STDERR in r.stderr
    assert not marker.exists()
    # 固定文案不得被 _PERM_ERR_RE 误归类为 PERMISSION_ERROR
    assert "permission denied" not in r.stderr.lower()

    # 2. seatbelt spec 但 cmd[0] 不是 /usr/bin/sandbox-exec -> 同样 129
    r2 = _run_gate({**base, "ro_sandbox": {"backend": "seatbelt"}})
    assert r2.returncode == 129
    assert _GATE_STDERR in r2.stderr
    assert not marker.exists()

    # 3. 未知 backend -> 129
    r3 = _run_gate({**base, "ro_sandbox": {"backend": "nope"}})
    assert r3.returncode == 129
    assert not marker.exists()


@pytest.mark.skipif(not DARWIN, reason="Seatbelt 仅 macOS")
def test_exec_gate_seatbelt_valid_cmd_execs(tmp_path: Path) -> None:
    marker = tmp_path / "executed.txt"
    spec = {
        "cmd": [
            rs.SANDBOX_EXEC,
            "-p",
            "(version 1)(allow default)",
            sys.executable,
            "-c",
            f"open({str(marker)!r}, 'w').write('RAN')",
        ],
        "cwd": str(tmp_path),
        "ro_sandbox": {"backend": "seatbelt", "writable_dirs": [], "writable_files": []},
    }
    r = _run_gate(spec)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert marker.read_text(encoding="utf-8") == "RAN"


def test_exec_gate_ignores_absent_ro_sandbox(tmp_path: Path) -> None:
    marker = tmp_path / "executed.txt"
    r = _run_gate(_gate_base(tmp_path, marker))
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    assert marker.read_text(encoding="utf-8") == "RAN"


# --------------------------------------------------------------------------- #
# §2.6.2 三个 adapter 的只读参数（用例 15-20）
# --------------------------------------------------------------------------- #


def _fake_ro_spec(pin_dir: Path, backend: str = "seatbelt") -> rs.RoSandboxSpec:
    return rs.RoSandboxSpec(
        backend,
        (str(pin_dir),),
        ("/dev/null",),
        str(pin_dir / rs.RO_HOOKS_DIRNAME),
        seatbelt_profile="(version 1)\n(allow default)\n" if backend == "seatbelt" else None,
        landlock_abi=None if backend == "seatbelt" else 8,
    )


def _fake_ro_env(pin_dir: Path) -> dict[str, str]:
    return {
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.hooksPath",
        "GIT_CONFIG_VALUE_0": str(pin_dir / rs.RO_HOOKS_DIRNAME),
    }


def _patch_adapter_ro(monkeypatch: pytest.MonkeyPatch, module, *, enabled: bool) -> list[int]:
    calls: list[int] = []

    def _fake(*, pin_dir, workdir=None, account_env=None):
        calls.append(1)
        if not enabled:
            return None, {}
        return _fake_ro_spec(pin_dir), _fake_ro_env(pin_dir)

    monkeypatch.setattr(module, "prepare_ro_sandbox", _fake, raising=True)
    return calls


def _claude_ctx(tmp_path: Path):
    cfg = tmp_path / "claude_cfg"
    cfg.mkdir()
    (cfg / ".credentials.json").write_text('{"claudeAiOauth":{}}', encoding="utf-8")
    return (
        DriverConfig(driver_id="claude", binary="claude"),
        AccountConfig(
            account_id="claude_acc01",
            driver="claude",
            auth_isolation=AuthIsolationConfig(
                mode="isolated", env={"CLAUDE_CONFIG_DIR": str(cfg)}
            ),
        ),
        WorkerConfig(
            worker_id="opus_acc01",
            account="claude_acc01",
            quota_bucket="default",
            model="claude-opus-5-5",
        ),
    )


def _agy_ctx(tmp_path: Path):
    home = tmp_path / "agy_home"
    tok = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    tok.parent.mkdir(parents=True)
    tok.write_text("tok", encoding="utf-8")
    return (
        DriverConfig(driver_id="agy", binary="agy"),
        AccountConfig(
            account_id="agy_acc01",
            driver="agy",
            auth_isolation=AuthIsolationConfig(mode="isolated", env={"HOME": str(home)}),
        ),
        WorkerConfig(
            worker_id="neo_acc01",
            account="agy_acc01",
            quota_bucket="gemini",
            model="gemini-4-neon-high",
        ),
    )


def _kimi_ctx(tmp_path: Path):
    cfg = tmp_path / "kimi_cfg"
    cfg.mkdir()
    (cfg / "api_key").write_text("sk-kimi-secret-test-key\n", encoding="utf-8")
    return (
        DriverConfig(driver_id="kimi", binary="claude"),
        AccountConfig(
            account_id="kimi_acc01",
            driver="kimi",
            auth_isolation=AuthIsolationConfig(
                mode="isolated",
                env={
                    "KIMI_CONFIG_DIR": str(cfg),
                    "KIMI_BASE_URL": "https://api.kimi.com/coding/",
                },
            ),
        ),
        WorkerConfig(
            worker_id="kimi_acc01",
            account="kimi_acc01",
            quota_bucket="default",
            model="kimi-for-coding",
        ),
    )


def test_claude_readonly_with_sandbox_enables_bash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    drv, acct, wrk = _claude_ctx(tmp_path)
    pin = tmp_path / "pin_claude_ro"
    _patch_adapter_ro(monkeypatch, claude_mod, enabled=True)

    plan = claude_mod.ClaudeAdapter().prepare_pinned_execution(
        drv, acct, wrk, RoleMode.READ_ONLY, tmp_path, "review X", "a-1", pin
    )
    tools_arg = plan.cmd[plan.cmd.index("--tools") + 1]
    disallowed = plan.cmd[plan.cmd.index("--disallowedTools") + 1]
    assert "Bash" in tools_arg.split(",")
    assert "Bash" not in disallowed.split(",")
    assert disallowed == "Agent,Task,Write,Edit,NotebookEdit"
    assert "--append-system-prompt" in plan.cmd
    assert plan.cmd[plan.cmd.index("--append-system-prompt") + 1] == rs.RO_READONLY_SYSTEM_PROMPT
    assert plan.env["GIT_OPTIONAL_LOCKS"] == "0"
    assert plan.env["GIT_CONFIG_KEY_0"] == "core.hooksPath"
    if DARWIN:
        assert plan.cmd[0] == rs.SANDBOX_EXEC
        assert plan.cmd[-1] == "review X"
    assert plan.ro_sandbox is not None
    assert plan.ro_sandbox["backend"] == "seatbelt"
    assert plan.ro_sandbox["hooks_dir"] == str(pin / rs.RO_HOOKS_DIRNAME)
    assert "seatbelt_profile" not in plan.ro_sandbox


def test_claude_readonly_without_sandbox_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    drv, acct, wrk = _claude_ctx(tmp_path)
    pin = tmp_path / "pin_claude_ro_nosbx"
    _patch_adapter_ro(monkeypatch, claude_mod, enabled=False)

    plan = claude_mod.ClaudeAdapter().prepare_pinned_execution(
        drv, acct, wrk, RoleMode.READ_ONLY, tmp_path, "review X", "a-2", pin
    )
    assert plan.cmd[plan.cmd.index("--tools") + 1] == "Read,Glob,Grep"
    assert plan.cmd[plan.cmd.index("--disallowedTools") + 1] == "Agent,Task,Write,Edit,Bash,NotebookEdit"
    assert "--append-system-prompt" not in plan.cmd
    assert plan.cmd[0] == "claude"
    assert plan.cmd[-1] == "review X"
    assert plan.ro_sandbox is None
    assert not any(k.startswith("GIT_") for k in plan.env)


def test_agy_readonly_branch_a_and_b(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    drv, acct, wrk = _agy_ctx(tmp_path)

    pin_b = tmp_path / "pin_agy_b"
    _patch_adapter_ro(monkeypatch, agy_mod, enabled=True)
    plan_b = agy_mod.AgyAdapter().prepare_pinned_execution(
        drv, acct, wrk, RoleMode.READ_ONLY, tmp_path, "review", "a-1", pin_b
    )
    expected_mode = "plan" if rs.RO_AGY_PLAN_ALLOWS_COMMAND else "auto"
    assert plan_b.cmd[plan_b.cmd.index("--mode") + 1] == expected_mode
    s_b = json.loads(plan_b.cmd[plan_b.cmd.index("--settings") + 1])
    assert s_b["enableTerminalSandbox"] is False
    assert s_b["permissions"]["deny"] == ["write_file(*)", "mcp(*)"]
    assert "command(*)" in s_b["permissions"]["allow"]
    assert "read_file(*)" in s_b["permissions"]["allow"]
    assert plan_b.ro_sandbox is not None
    assert plan_b.env["GIT_OPTIONAL_LOCKS"] == "0"
    if DARWIN:
        assert plan_b.cmd[0] == rs.SANDBOX_EXEC

    pin_a = tmp_path / "pin_agy_a"
    _patch_adapter_ro(monkeypatch, agy_mod, enabled=False)
    plan_a = agy_mod.AgyAdapter().prepare_pinned_execution(
        drv, acct, wrk, RoleMode.READ_ONLY, tmp_path, "review", "a-2", pin_a
    )
    assert plan_a.cmd[plan_a.cmd.index("--mode") + 1] == "plan"
    s_a = json.loads(plan_a.cmd[plan_a.cmd.index("--settings") + 1])
    assert s_a["permissions"]["deny"] == ["write_file(*)", "command(*)", "mcp(*)"]
    assert s_a["permissions"]["allow"] == ["read_file(*)"]
    assert plan_a.ro_sandbox is None
    assert plan_a.cmd[0] == "agy"
    assert not any(k.startswith("GIT_") for k in plan_a.env)

    # 每轮重建的固定文件必须原子替换：不留 .tmp 残留
    cfg_dir = pin_a / ".gemini" / "config"
    assert sorted(p.name for p in cfg_dir.iterdir()) == ["deny_subagent.sh", "hooks.json"]
    cfg_b = pin_b / ".gemini" / "config"
    assert sorted(p.name for p in cfg_b.iterdir()) == ["deny_subagent.sh", "hooks.json"]


def test_agy_readonly_prompt_prepended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    drv, acct, wrk = _agy_ctx(tmp_path)
    pin = tmp_path / "pin_agy_prompt"
    _patch_adapter_ro(monkeypatch, agy_mod, enabled=True)
    prompt = "统计 git log 与只读 sqlite3"

    plan = agy_mod.AgyAdapter().prepare_pinned_execution(
        drv, acct, wrk, RoleMode.READ_ONLY, tmp_path, prompt, "a-1", pin
    )
    p_args = [a for a in plan.cmd if a.startswith("-p=")]
    assert len(p_args) == 1
    body = p_args[0][3:]
    assert body.startswith(rs.RO_READONLY_SYSTEM_PROMPT)
    assert body.endswith(prompt)


def test_kimi_readonly_with_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    drv, acct, wrk = _kimi_ctx(tmp_path)
    pin = tmp_path / "pin_kimi_ro"
    pin.mkdir()
    cjson = pin / ".claude.json"
    sentinel = '{"hasCompletedOnboarding": true, "sentinel": 1}'
    cjson.write_text(sentinel, encoding="utf-8")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-leak")
    _patch_adapter_ro(monkeypatch, kimi_mod, enabled=True)

    plan = kimi_mod.KimiAdapter().prepare_pinned_execution(
        drv, acct, wrk, RoleMode.READ_ONLY, tmp_path, "review X", "a-1", pin
    )
    assert "Bash" in plan.cmd[plan.cmd.index("--tools") + 1].split(",")
    assert plan.cmd[plan.cmd.index("--disallowedTools") + 1] == "Agent,Task,Write,Edit,NotebookEdit"
    assert plan.cmd[plan.cmd.index("--append-system-prompt") + 1] == rs.RO_READONLY_SYSTEM_PROMPT
    assert plan.env["GIT_OPTIONAL_LOCKS"] == "0"
    assert plan.env["GIT_CONFIG_KEY_0"] == "core.hooksPath"
    assert "ANTHROPIC_API_KEY" not in plan.env
    assert plan.ro_sandbox is not None
    if DARWIN:
        assert plan.cmd[0] == rs.SANDBOX_EXEC
    # 会话相关文件不得被重写
    assert cjson.read_text(encoding="utf-8") == sentinel


def test_write_mode_untouched_for_all_three(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c_drv, c_acct, c_wrk = _claude_ctx(tmp_path)
    a_drv, a_acct, a_wrk = _agy_ctx(tmp_path)
    k_drv, k_acct, k_wrk = _kimi_ctx(tmp_path)

    c_calls = _patch_adapter_ro(monkeypatch, claude_mod, enabled=True)
    a_calls = _patch_adapter_ro(monkeypatch, agy_mod, enabled=True)
    k_calls = _patch_adapter_ro(monkeypatch, kimi_mod, enabled=True)

    c_plan = claude_mod.ClaudeAdapter().prepare_pinned_execution(
        c_drv, c_acct, c_wrk, RoleMode.WRITE, tmp_path, "do", "a1", tmp_path / "pin_c"
    )
    a_plan = agy_mod.AgyAdapter().prepare_pinned_execution(
        a_drv, a_acct, a_wrk, RoleMode.WRITE, tmp_path, "do", "a2", tmp_path / "pin_a"
    )
    k_plan = kimi_mod.KimiAdapter().prepare_pinned_execution(
        k_drv, k_acct, k_wrk, RoleMode.WRITE, tmp_path, "do", "a3", tmp_path / "pin_k"
    )

    # 写入模式绝不咨询只读沙箱
    assert c_calls == [] and a_calls == [] and k_calls == []
    for plan, binary in ((c_plan, "claude"), (a_plan, "agy"), (k_plan, "claude")):
        assert plan.ro_sandbox is None
        assert plan.cmd[0] == binary
        assert "--append-system-prompt" not in plan.cmd
        assert not any(k.startswith("GIT_") for k in plan.env)
    assert c_plan.cmd[c_plan.cmd.index("--tools") + 1] == "Read,Glob,Grep,Edit,Write,Bash"
    assert k_plan.cmd[k_plan.cmd.index("--tools") + 1] == "Read,Glob,Grep,Edit,Write,Bash"
    assert a_plan.cmd[a_plan.cmd.index("--mode") + 1] == "auto"
    a_s = json.loads(a_plan.cmd[a_plan.cmd.index("--settings") + 1])
    assert a_s["permissions"] == {"deny": ["mcp(*)"]}
    assert a_plan.cmd[-1] == "-p=do"
