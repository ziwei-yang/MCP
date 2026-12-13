"""Read-only sandbox + anti-push guard (single maintenance point, fail-closed).

macOS: inline Seatbelt profile wrapped around the CLI command.
Linux: Landlock ABI >= 3 rules applied in the _exec-gate process before exec.

Any detection / assembly failure must make the caller fall back to the
conservative "no Bash" read-only mode; nothing half-assembled is ever leaked.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import ctypes
import json
import os
import platform
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
MIN_LANDLOCK_ABI = 3            # 强制门槛：低于 3 一律不支持
RO_HOOKS_DIRNAME = "ro-hooks"
PRE_PUSH_HOOK_NAME = "pre-push"
GIT_OPTIONAL_LOCKS_ENV = {"GIT_OPTIONAL_LOCKS": "0"}

# S0 实测结论：agy --mode plan 下放开 command 仍无法跑命令 -> 只读沙箱启用时走分支 B（--mode auto）
RO_AGY_PLAN_ALLOWS_COMMAND = False

# --- Landlock 文件访问位（ABI v1/v2/v3）---
LL_FS_EXECUTE = 1 << 0
LL_FS_WRITE_FILE = 1 << 1
LL_FS_READ_FILE = 1 << 2
LL_FS_READ_DIR = 1 << 3
LL_FS_REMOVE_DIR = 1 << 4
LL_FS_REMOVE_FILE = 1 << 5
LL_FS_MAKE_CHAR = 1 << 6
LL_FS_MAKE_DIR = 1 << 7
LL_FS_MAKE_REG = 1 << 8
LL_FS_MAKE_SOCK = 1 << 9
LL_FS_MAKE_FIFO = 1 << 10
LL_FS_MAKE_BLOCK = 1 << 11
LL_FS_MAKE_SYM = 1 << 12
LL_FS_REFER = 1 << 13    # ABI v2：跨目录重命名 / 硬链接
LL_FS_TRUNCATE = 1 << 14  # ABI v3：`> file` 截断

# handled：凡是被 ruleset "接管" 的位，未显式放行即拒绝
HANDLED_FS = (
    LL_FS_WRITE_FILE | LL_FS_REMOVE_DIR | LL_FS_REMOVE_FILE
    | LL_FS_MAKE_CHAR | LL_FS_MAKE_DIR | LL_FS_MAKE_REG | LL_FS_MAKE_SOCK
    | LL_FS_MAKE_FIFO | LL_FS_MAKE_BLOCK | LL_FS_MAKE_SYM
    | LL_FS_REFER | LL_FS_TRUNCATE
)
# 关键：EXECUTE / READ_FILE / READ_DIR **不**进 handled —— 全盘读与执行不受限，
# 否则子代理读不了仓库、也跑不了任何二进制（只读取证直接废掉）。
DIR_ALLOWED_FS = HANDLED_FS                          # 放行目录：同步带 REFER + TRUNCATE
FILE_ALLOWED_FS = LL_FS_WRITE_FILE | LL_FS_TRUNCATE  # 设备节点：只给写 + 截断

_LANDLOCK_SYSNO = {                      # x86_64 与 aarch64 都走通用系统调用表
    "x86_64": (444, 445, 446),
    "aarch64": (444, 445, 446),
    "arm64": (444, 445, 446),
}
# O_PATH 仅 Linux 有；非 Linux 平台永远走不到 apply_landlock_ro_rules
# （landlock_abi_version() 先返回 0 → fail-closed），这里只是让跨平台单元测试能覆盖该路径。
_O_PATH = getattr(os, "O_PATH", 0)
_LANDLOCK_CREATE_RULESET_VERSION = 1 << 0
_LANDLOCK_RULE_PATH_BENEATH = 1
_PR_SET_NO_NEW_PRIVS = 38


class RoSandboxUnavailable(RuntimeError):
    """沙箱或护栏不可用 / 装配失败 —— 调用方必须 fail-closed（退回无 Bash）。"""


@dataclass(frozen=True)
class RoSandboxSpec:
    backend: str                      # "seatbelt" | "landlock"
    writable_dirs: tuple[str, ...]    # 全部为 realpath 后的真实路径
    writable_files: tuple[str, ...]   # 设备节点等单文件
    hooks_dir: str
    seatbelt_profile: str | None = None
    landlock_abi: int | None = None

    def to_gate_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "writable_dirs": list(self.writable_dirs),
            "writable_files": list(self.writable_files),
            "hooks_dir": self.hooks_dir,
            "landlock_abi": self.landlock_abi,
        }


# --------------------------------------------------------------------------- #
# 2.1.2 能力探测（不猜测、实际试）
# --------------------------------------------------------------------------- #

_BACKEND_CACHE: dict[str, str | None] = {}   # 模块级缓存，**不加锁**（单进程写，GIL 下原子）


def detect_ro_sandbox_backend() -> str | None:
    """返回 "seatbelt" / "landlock" / None；None 表示不支持，调用方必须 fail-closed。"""
    if os.environ.get("AGENT_BROKER_RO_SANDBOX", "").strip() == "0":
        return None       # 应急关闭开关（始终优先于缓存，进程内实时生效）
    key = sys.platform
    if key in _BACKEND_CACHE:
        return _BACKEND_CACHE[key]
    backend: str | None = None
    if sys.platform == "darwin":
        backend = "seatbelt" if probe_macos_sandbox() else None
    elif sys.platform.startswith("linux"):
        backend = "landlock" if landlock_abi_version() >= MIN_LANDLOCK_ABI else None
    _BACKEND_CACHE[key] = backend
    return backend


def probe_macos_sandbox() -> bool:
    """实际试跑（不是查文件是否存在）：`sandbox-exec -p '(version 1)(allow default)' /usr/bin/true`。"""
    if sys.platform != "darwin" or not os.path.isfile(SANDBOX_EXEC):
        return False
    try:
        p = subprocess.run(
            [SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
        )
    except Exception:
        return False
    return p.returncode == 0


def landlock_abi_version() -> int:
    """`landlock_create_ruleset(NULL, 0, LANDLOCK_CREATE_RULESET_VERSION)`；不支持返回 0。"""
    if not sys.platform.startswith("linux"):
        return 0
    sysno = _LANDLOCK_SYSNO.get(platform.machine())
    if sysno is None:
        return 0                      # 未知架构 → 视作不支持（fail-closed）
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.restype = ctypes.c_long
        rc = libc.syscall(
            ctypes.c_long(sysno[0]),
            ctypes.c_void_p(None),
            ctypes.c_size_t(0),
            ctypes.c_uint32(_LANDLOCK_CREATE_RULESET_VERSION),
        )
    except Exception:
        return 0
    return int(rc) if rc > 0 else 0


# --------------------------------------------------------------------------- #
# 2.1.3 macOS：内联 Seatbelt profile 构造
# --------------------------------------------------------------------------- #


def _sbpl_str(path: str) -> str:
    """Seatbelt 字符串安全转义：拒绝控制字符/换行，转义 \\ 与 "，再包双引号。"""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        raise RoSandboxUnavailable(f"unsafe path for seatbelt profile: {path!r}")
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_seatbelt_profile(*, writable_dirs: Sequence[str], writable_files: Sequence[str]) -> str:
    lines = ["(version 1)", "(allow default)", "(deny file-write*)"]
    for d in writable_dirs:
        lines.append(f"(allow file-write* (subpath {_sbpl_str(d)}))")
    for f in writable_files:
        lines.append(f"(allow file-write* (literal {_sbpl_str(f)}))")
        lines.append(f"(allow file-ioctl (literal {_sbpl_str(f)}))")
    # 允许分配伪终端从设备（/dev/ttys000 等），避免 agy run_command 与只读 ssh 因 PTY 被拒
    lines.append('(allow file-write* (regex #"^/dev/ttys[0-9]+$"))')
    lines.append('(allow file-ioctl (regex #"^/dev/ttys[0-9]+$"))')
    return "\n".join(lines) + "\n"


def macos_writable_paths(pin_dir: Path) -> tuple[list[str], list[str]]:
    dirs: list[str] = []
    for cand in (
        "/private/tmp",
        os.environ.get("TMPDIR", ""),                 # runner 的 TMPDIR 会被白名单原样传给 worker
        str(pin_dir),
        str(Path.home() / "Library" / "Keychains"),   # OAuth 令牌过夜刷新必须能写回
    ):
        if not cand:
            continue
        real = os.path.realpath(cand)                 # 软链一律按真实路径写规则
        if os.path.isdir(real) and real not in dirs:
            dirs.append(real)
    files = [p for p in ("/dev/null", "/dev/tty", "/dev/stdout", "/dev/stderr",
                         "/dev/ptmx", "/dev/urandom", "/dev/random") if os.path.exists(p)]
    return dirs, files


def wrap_cmd_seatbelt(cmd: list[str], profile: str) -> list[str]:
    """每轮内联传策略，不落盘、不复用。"""
    return [SANDBOX_EXEC, "-p", profile, *cmd]


def verify_seatbelt_denies_write(profile: str, canary: Path, pin_dir: Path) -> bool:
    """装配期双端自检：既验证白名单外探针必须被拒，也正向验证 profile 语法有效且 pin_dir 可写。"""
    ok_probe = pin_dir / f".ro-ok-{os.getpid()}"
    try:
        p_ok = subprocess.run(
            [SANDBOX_EXEC, "-p", profile, "/bin/sh", "-c",
             f"/usr/bin/true && /usr/bin/touch {shlex.quote(str(ok_probe))}"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
        )
        ok_created = ok_probe.exists()
    except Exception:
        ok_created = False
        p_ok = None
    finally:
        ok_probe.unlink(missing_ok=True)
    if p_ok is None or p_ok.returncode != 0 or not ok_created:
        return False

    try:
        p_deny = subprocess.run(
            [SANDBOX_EXEC, "-p", profile, "/usr/bin/touch", str(canary)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
        )
    except Exception:
        return False
    if canary.exists():
        canary.unlink(missing_ok=True)      # 策略失效 → 清理脏文件并判失败
        return False
    return p_deny.returncode != 0


# --------------------------------------------------------------------------- #
# 2.1.4 Linux：Landlock ABI >= 3 规则施加（在 os.execvp 之前）
# --------------------------------------------------------------------------- #


class _RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]      # 只传 fs，不接管网络


class _PathBeneathAttr(ctypes.Structure):
    _fields_ = [("allowed_access", ctypes.c_uint64),
                ("parent_fd", ctypes.c_int32),
                ("reserved", ctypes.c_uint32)]


def apply_landlock_ro_rules(writable_dirs: Sequence[str], writable_files: Sequence[str]) -> None:
    """在**当前进程**施加只读规则（子进程与 exec 后自动继承）。任何一步失败抛 RoSandboxUnavailable。"""
    abi = landlock_abi_version()
    if abi < MIN_LANDLOCK_ABI:
        raise RoSandboxUnavailable(f"landlock ABI {abi} < {MIN_LANDLOCK_ABI}")
    sysno = _LANDLOCK_SYSNO.get(platform.machine())
    if sysno is None:
        raise RoSandboxUnavailable(f"unsupported arch: {platform.machine()}")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long

    def _sc(n: int, *args: Any) -> int:
        ctypes.set_errno(0)
        rc = libc.syscall(ctypes.c_long(n), *args)
        if rc < 0:
            raise RoSandboxUnavailable(f"landlock syscall {n} failed: errno={ctypes.get_errno()}")
        return int(rc)

    ruleset_fd: int | None = None
    try:
        attr = _RulesetAttr(handled_access_fs=HANDLED_FS)
        ruleset_fd = _sc(
            sysno[0], ctypes.byref(attr),
            ctypes.c_size_t(ctypes.sizeof(attr)), ctypes.c_uint32(0),
        )

        def _add(path: str, allowed: int, flags: int) -> None:
            fd = os.open(path, flags)
            try:
                rule = _PathBeneathAttr(allowed_access=allowed, parent_fd=fd, reserved=0)
                _sc(sysno[1], ctypes.c_int(ruleset_fd), ctypes.c_long(_LANDLOCK_RULE_PATH_BENEATH),
                    ctypes.byref(rule), ctypes.c_uint32(0))
            finally:
                os.close(fd)

        for d in writable_dirs:
            _add(d, DIR_ALLOWED_FS, _O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)   # 目录：含 REFER + TRUNCATE
        for f in writable_files:
            _add(f, FILE_ALLOWED_FS, _O_PATH | os.O_CLOEXEC)                   # 设备节点：只给 WRITE_FILE | TRUNCATE

        # restrict_self 前必须先 no_new_privs（内核要求），之后不能再加规则
        if libc.prctl(ctypes.c_int(_PR_SET_NO_NEW_PRIVS), ctypes.c_ulong(1),
                      ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0)) != 0:
            raise RoSandboxUnavailable("prctl(PR_SET_NO_NEW_PRIVS) failed")
        _sc(sysno[2], ctypes.c_int(ruleset_fd), ctypes.c_uint32(0))
    finally:
        if ruleset_fd is not None:
            os.close(ruleset_fd)


def verify_landlock_ro_rules(writable_dirs: Sequence[str], writable_files: Sequence[str],
                             canary: Path, pin_dir: Path) -> bool:
    """Linux 对称子进程自检：起子进程实际施加 Landlock，验证 pin_dir 可写且白名单外 canary 写失败。"""
    ok_probe = pin_dir / f".ro-ok-{os.getpid()}"
    payload = json.dumps({"dirs": list(writable_dirs), "files": list(writable_files),
                          "ok": str(ok_probe), "canary": str(canary)})
    code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from agent_broker.ro_sandbox import apply_landlock_ro_rules\n"
        "d = json.loads(sys.argv[1])\n"
        "apply_landlock_ro_rules(d['dirs'], d['files'])\n"
        "Path(d['ok']).write_text('ok')\n"
        "try:\n"
        "    Path(d['canary']).write_text('bad')\n"
        "    sys.exit(2)\n"
        "except PermissionError:\n"
        "    sys.exit(0)\n"
    )
    try:
        p = subprocess.run([sys.executable, "-c", code, payload],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
        ok_created = ok_probe.exists()
    except Exception:
        return False
    finally:
        ok_probe.unlink(missing_ok=True)
        canary.unlink(missing_ok=True)
    return p.returncode == 0 and ok_created


def linux_writable_paths(pin_dir: Path) -> tuple[list[str], list[str]]:
    dirs: list[str] = []
    for cand in (str(pin_dir), "/tmp", os.environ.get("TMPDIR", "")):
        if not cand:
            continue
        real = os.path.realpath(cand)
        if os.path.isdir(real) and real not in dirs:
            dirs.append(real)
    files = [
        p
        for p in ("/dev/null", "/dev/tty", "/dev/ptmx", "/dev/pts",
                  "/dev/stdout", "/dev/stderr", "/dev/urandom", "/dev/random")
        if os.path.exists(p)
    ]
    return dirs, files


def apply_ro_sandbox_in_gate(spec: Mapping[str, Any], *, cmd: Sequence[str] = ()) -> None:
    """gate 侧唯一入口：macOS 复核 cmd[0]==SANDBOX_EXEC；Linux 施加 Landlock；未知 backend 一律拒绝。"""
    backend = spec.get("backend")
    if backend == "seatbelt":
        if not cmd or cmd[0] != SANDBOX_EXEC:
            raise RoSandboxUnavailable("seatbelt spec requires cmd[0] == /usr/bin/sandbox-exec")
        return
    if backend != "landlock":
        raise RoSandboxUnavailable(f"unknown ro sandbox backend: {backend!r}")
    apply_landlock_ro_rules(spec.get("writable_dirs") or [], spec.get("writable_files") or [])


# --------------------------------------------------------------------------- #
# 2.1.5 防误推护栏（原子写 + 装配自检）
# --------------------------------------------------------------------------- #

PRE_PUSH_SCRIPT = (
    "#!/bin/sh\n"
    "echo '只读模式禁止推送（agent-broker read-only sandbox）：不要重试或绕过。' >&2\n"
    "echo 'Read-only mode: git push is blocked. Do NOT retry or bypass.' >&2\n"
    "exit 1\n"
)


def _next_git_config_index(existing: Mapping[str, str] | None) -> int:
    raw = (existing or {}).get("GIT_CONFIG_COUNT", "")
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError as exc:
        raise RoSandboxUnavailable(f"invalid GIT_CONFIG_COUNT: {raw!r}") from exc


def install_git_push_guard(pin_dir: Path, *, existing_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """原子写入 <pin_dir>/ro-hooks/pre-push（恒 exit 1），返回要注入的 env 覆盖；自检失败抛异常。"""
    hooks_dir = pin_dir / RO_HOOKS_DIRNAME
    hooks_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(hooks_dir, 0o700)
    hook = hooks_dir / PRE_PUSH_HOOK_NAME
    tmp = hooks_dir / f".{PRE_PUSH_HOOK_NAME}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(PRE_PUSH_SCRIPT)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o755)
    os.replace(tmp, hook)                      # 原子替换：绝不会留下半截 hook

    idx = _next_git_config_index(existing_env)
    env = {
        "GIT_CONFIG_COUNT": str(idx + 1),
        f"GIT_CONFIG_KEY_{idx}": "core.hooksPath",
        f"GIT_CONFIG_VALUE_{idx}": str(hooks_dir),
        **GIT_OPTIONAL_LOCKS_ENV,               # git status/diff 不再尝试写 .git/index.lock
    }
    _selfcheck_git_push_guard(hook, hooks_dir, env, existing_env)
    return env


def _selfcheck_git_push_guard(hook: Path, hooks_dir: Path, env: Mapping[str, str],
                              existing_env: Mapping[str, str] | None) -> None:
    if not os.access(hook, os.X_OK):
        raise RoSandboxUnavailable(f"pre-push hook not executable: {hook}")
    chk = subprocess.run(["/bin/sh", "-n", str(hook)], capture_output=True, text=True, timeout=5)
    if chk.returncode != 0:
        raise RoSandboxUnavailable(f"pre-push hook syntax error: {chk.stderr[:200]}")
    probe_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(hooks_dir.parent),
        **{k: v for k, v in (existing_env or {}).items() if k.startswith("GIT_CONFIG_")},
        **env,
    }
    r = subprocess.run(["git", "config", "--get", "core.hooksPath"], env=probe_env,
                       cwd=str(hooks_dir.parent), capture_output=True, text=True, timeout=5)
    if r.returncode != 0 or r.stdout.strip() != str(hooks_dir):
        raise RoSandboxUnavailable(f"core.hooksPath self-check failed: rc={r.returncode} out={r.stdout!r}")


# --------------------------------------------------------------------------- #
# 2.1.6 统一入口（adapter 只调这一个）
# --------------------------------------------------------------------------- #


def _is_under_any(path: Path, roots: Sequence[str]) -> bool:
    real = os.path.realpath(str(path))
    for r in roots:
        rr = os.path.realpath(r).rstrip("/")
        if real == rr or real.startswith(rr + "/"):
            return True
    return False


def prepare_ro_sandbox(
    *,
    pin_dir: Path,
    workdir: Path | None = None,
    account_env: Mapping[str, str] | None = None,
) -> tuple[RoSandboxSpec | None, dict[str, str]]:
    """探测 + 装配护栏。成功返回 (spec, env 覆盖)；**任何失败**返回 (None, {}) —— 调用方必须走无 Bash 分支。"""
    try:
        backend = detect_ro_sandbox_backend()
        if backend is None:
            return None, {}
        if backend == "seatbelt":
            dirs, files = macos_writable_paths(pin_dir)
        else:
            dirs, files = linux_writable_paths(pin_dir)
        # 若只读任务 workdir 本身落在可写白名单目录内（例如 /tmp 或 $TMPDIR），fail-closed 退回无 Bash
        if workdir is not None and _is_under_any(workdir, dirs):
            return None, {}
        env = install_git_push_guard(pin_dir, existing_env=account_env)
        canary = pin_dir.parent / f".ro-canary-{os.getpid()}"   # pin_dir 的兄弟目录，须不在白名单内
        if _is_under_any(canary, dirs):
            return None, {}
        if backend == "seatbelt":
            profile = build_seatbelt_profile(writable_dirs=dirs, writable_files=files)
            if not verify_seatbelt_denies_write(profile, canary, pin_dir):
                return None, {}
            spec = RoSandboxSpec("seatbelt", tuple(dirs), tuple(files),
                                 str(pin_dir / RO_HOOKS_DIRNAME), seatbelt_profile=profile)
        else:
            if not verify_landlock_ro_rules(dirs, files, canary, pin_dir):
                return None, {}
            spec = RoSandboxSpec("landlock", tuple(dirs), tuple(files),
                                 str(pin_dir / RO_HOOKS_DIRNAME), landlock_abi=landlock_abi_version())
        return spec, env
    except Exception:
        return None, {}      # fail-closed：绝不把半成品 env / 策略漏给调用方


# --------------------------------------------------------------------------- #
# 2.1.7 只读系统提示词常量（三个 adapter 共用）
# --------------------------------------------------------------------------- #

RO_READONLY_SYSTEM_PROMPT = (
    "你处于 agent-broker 只读模式（read-only）。硬性规则：\n"
    "1. 严禁创建、修改、删除、移动、截断任何本地或远端文件；只允许只读命令（git log/diff/status、rg、sed -n、只读 sqlite3 等）。\n"
    "2. 严禁 git push（包括 --no-verify、-c core.hooksPath=...、git send-pack 等任何绕过方式）。\n"
    "3. 读取 WAL 模式 SQLite 数据库时：优先 `sqlite3 -readonly <db>` 或 URI `file:<db>?mode=ro`（能读到最新未 checkpoint 的 WAL 数据）；"
    "仅当报错无法创建 -shm / 'unable to open database file' 时，才退回 `file:<db>?immutable=1`，并在结论里注明"
    "\"该结果基于 immutable 快照，可能不包含最新未 checkpoint 的 WAL 数据\"。\n"
    "4. 若命令被只读沙箱拒绝（Operation not permitted / Permission denied），不要重试、不要换路径、不要尝试绕过，"
    "直接在结论里写明\"被只读沙箱拒绝\"即可。"
)
