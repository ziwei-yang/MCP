# 计划：只读模式（`explore` / `review`）拉齐 Bash 只读能力与系统级只读沙箱（v3）

> 状态：第 1 部分 v3（已彻底收口 R1 + R2 双路评审全部 P0/P1/P2，第 1 部分已收敛，第 2 部分已起草待双路评审）  
> 仓库：`/Users/hft/Proj/mcp`（`agent-broker`）

---

## 第 1 部分：目的、方向、安全边界与逻辑步骤

### 一、目的
目前 `agent-broker` 的只读角色（`explore`、`review`、`plan_review`、`code_review`）在 5 个引擎之间能力不对等：
- **Codex**（原生只读沙箱）和 **MiniMax**（`--permission smart`）在只读模式下都能跑 `Bash`，可以做 `git log` / `git diff` / 只读 `sqlite3` / 只读 `python3` 统计分析；
- **Claude（含 Opus 与 Fable）**、**AGY（Neon / AGY-Opus）**、**Kimi** 在只读模式下被一刀切禁用了 `Bash`，只能纯读文本文件，连查 git 历史或只读 SQLite 都做不到。

本计划的目的是：**在防止只读子代理不小心改坏本地仓库、宿主机文件或误推远端的前提下，给 Claude（含 Fable）、AGY、Kimi 的只读模式在 macOS 和 Linux（Ubuntu 24.04 LTS）双平台统一放开只读 Bash 能力，使全部 5 个引擎的只读取证能力完全拉齐。**

### 二、信任边界（明确前提）
- 本机与 NUC 均为团队私有非共享开发/交易环境，**不考虑恶意破坏、对抗性提示词注入或恶意逃逸**（不做防 `osascript`、`launchctl`、恶意种软链或防偷读凭据类过度防御）。
- 沙箱与护栏的目标是**可靠防止 AI 子代理在日常只读调研/审核时“手滑误改、误删、误移、误截断、误推”**；对 `gh` / `curl POST` 等非 git 远端写命令接受以只读提示词约束作为残留边界。

### 三、总体方向与安全红线
1. **双平台操作系统内核级只读防写（零外部依赖、免权限）**：
   - **macOS**：用系统自带的 `/usr/bin/sandbox-exec -p <内联策略>` 包住只读子代理进程（策略每轮内联传入，不落盘复用；所有路径均规范化为真实路径），内核层拒绝所有写盘操作（覆盖写、删、重命名、截断），仅放行：
     - 本次任务专属隔离目录 `pin_dir`；
     - `/private/tmp`、当前进程 `$TMPDIR`（及必要时用户级缓存子目录 `C/`）；
     - `/dev/null`、`/dev/tty` 等必需设备节点；
     - `~/Library/Keychains`（真实路径；已于 12-12 实测验证：屏蔽该目录写权限会导致 `SecKeychainItemCreateFromContent` 报 `Operation not permitted`，必须放行以确保过夜 OAuth 令牌过期刷新正常写回）。
   - **Linux（Ubuntu 24.04 LTS 及 Landlock ABI >= 3）**：Ubuntu 24.04 LTS 默认限制普通用户 `bwrap`，改用内核原生 **Linux Landlock**（已在 NUC Ubuntu 24.04.3 LTS 实测通过，ABI v8），在现有 `_exec-gate` 启动 CLI 前施加只读规则，零外部二进制、免权限、不与 AppArmor 冲突。**强制门槛为 Landlock ABI >= 3**，ruleset 的 `handled_access_fs` 必须显式涵盖全部写、建、删、跨目录重命名/硬链接（`REFER`，ABI v2）与截断（`TRUNCATE`，ABI v3），仅放行 `pin_dir`、`/tmp`、`$TMPDIR` 及 `/dev/null` 等设备节点；仓库与宿主机其余路径一律拒绝写入、删除、跨目录移走（`mv`）、硬链接（`ln`）与截断（`> file`）。
2. **默认安全降级（Fail-Closed）**：
   - 若运行环境不是 macOS 且 Linux Landlock ABI < 3（或沙箱/防误推护栏装配失败），**严禁**放开 `Bash`——自动退回原有“无 Bash、仅文件只读工具”的保守模式。
3. **保留 `~/.ssh` 支持只读查 NUC + 强制阻断 `git push` 护栏**：
   - 用户明确确认：Mac 上的只读 `explore` 子代理**需要保留 `~/.ssh`**（用于只读 `ssh` 连 NUC 查日志或状态）。
   - **防误推硬护栏**：在只读执行环境中通过 `GIT_CONFIG_COUNT/KEY/VALUE` 注入 `core.hooksPath=<pin_dir>/ro-hooks`，在其中放置恒返回失败（`exit 1`）的 `pre-push` hook（对所有 remote、显式 `pushurl` 和直接写 URL 的 `git push` 全部生效，且不影响 `ssh`、`git fetch`、`git log`），护栏准备失败即触发 fail-closed 退回无 Bash。
   - **避免只读 git 锁报错**：统一注入 `GIT_OPTIONAL_LOCKS=0`，让 `git status` / `git diff` 在只读沙箱下不尝试写 `.git/index.lock`。
4. **工具层 + 提示词配套（避免嵌套沙箱与残留状态）**：
   - 写文件内置工具（`Write`、`Edit`、`write_file`、`NotebookEdit`）和嵌套派子代理工具（`Agent`、`Task`、`mcp(*)`）继续禁用；保持 CLI 内置终端沙箱关闭（如 AGY `enableTerminalSandbox: False`），避免双重嵌套沙箱冲突。
   - 只读系统提示词明确两点：① 严禁改写本地/远端文件与 `git push`；② 读取 WAL 模式 SQLite 数据库时**优先用 `mode=ro` / `-readonly`**（保证读到最新未 checkpoint 的 WAL 数据），仅当报错无法建 `-shm` 时再退回 `immutable=1` 并在结论中注明可能非最新状态。
   - `runner` 每轮重建固定配置文件（如 `hooks.json`、`deny_subagent.sh`、`.claude.json`、只读 `pre-push` hook）时先删后写/原子替换，**绝不触碰 `pin_dir` 内的多轮会话状态目录**，保证 `--resume` / `--conversation` 多轮续接完整不受影响。
5. **保持兼容性与简洁性**：
   - 不改动 `implement` / `test` / `planner` 写入模式行为。
   - 不改动 `config.yaml` schema，不影响任何已打开的旧会话。
   - 不引入任何新锁。

### 四、逻辑步骤（先逻辑，不写代码细节）
1. **第一步：双平台真实 CLI 与沙箱兼容性核实**
   - 在 macOS `sandbox-exec` 下核实：`claude`（含 Fable）、`agy`（重点核实 `--mode plan` 放开 `command` 后能否正常跑命令；若 `--mode plan` 仍内置禁命令，明确采用 `--mode auto` + 内核只读沙箱 + 保留 `deny: ["write_file(*)", "mcp(*)"]`）、`kimi` 的启动、鉴权、多轮续接、`git status/diff/log`、`sqlite3` 只读查询、以及只读 `~/.ssh` 下 `ssh nuc` 均正常，且写/删仓库与 `git push` 被拦截。
   - 在 NUC（Ubuntu 24.04 LTS）上核实 Linux Landlock（ABI >= 3）在 `_exec-gate` 路径下正常拦截写/删/跨目录 `mv`/硬链接 `ln`/截断 `> file`，同时放行 `pin_dir`、`/tmp` 与只读查询。
2. **第二步：抽象跨平台只读沙箱与防误推护栏单一维护模块**
   - 封装统一的只读沙箱能力检测、策略构造与防误推 `pre-push` hook 装配：macOS 输出内联 Seatbelt 策略并包装启动命令；Linux 由 `_exec-gate` 在 `exec` 前施加 Landlock ABI >= 3 规则；不支持或装配失败统一触发 fail-closed 安全降级。
3. **第三步：接入 Claude（含 Fable）、AGY、Kimi 三个只读 adapter**
   - 当内核只读沙箱与防误推护栏均可用时：保持写文件与 MCP 工具禁用，放开只读 `Bash` / `command`、注入 `GIT_OPTIONAL_LOCKS=0` 与只读/SQLite WAL 提示，接入只读沙箱与防误推护栏。
   - 不可用时保持原无 Bash 只读模式不变。
4. **第四步：补全单元测试与双平台端到端实测**
   - 单元测试覆盖：macOS 策略与降级、Linux Landlock ABI >= 3（含 `REFER`/`TRUNCATE`）与降级、3 个 adapter 只读参数与 `GIT_OPTIONAL_LOCKS=0`、防误推 `pre-push` hook 装配与 fail-closed、以及本机真实沙箱对写/删/`mv`/`ln`/`>` 截断和真实本地 remote `git push` 的拦截测试。
   - 端到端实测：在 Mac 上实际用只读 `explore` 派 Fable 与 AGY 执行只读 `sqlite3` / `git` 查询并验证写仓库与 `git push` 均被拦截；在 NUC Ubuntu 24.04 LTS 上实测 Landlock 路径（含 `mv`/`ln`/`>` 截断拦截）全部通过且仓库零改动。

---

## 第 2 部分：技术细节（纯实现方案）

> 本部分严格遵守第 1 部分的目的、信任边界、红线与四步逻辑，**不修改、不重写第 1 部分**；只给"改哪个文件、哪个函数、什么签名、什么数据、按什么顺序改、怎么验收"。
> 全程约束：不引入任何新锁、不改 `config.yaml` schema、不动 `implement` / `test` / `planner` 写入模式、不影响已打开的旧会话。

---

### 2.0 动手前已核实的现状（方案的事实底座）

| 位置 | 已核实事实 | 对方案的影响 |
|---|---|---|
| `adapters/base.py:27-30` | `ENV_ALLOWLIST_EXACT` 只放行 `PATH/HOME/USER/LOGNAME/LANG/TERM/TMPDIR/SHELL` + `LC_*` | `GIT_*` 变量**必须**走 `pinned_overrides` 注入 |
| `adapters/base.py:32-56` | `build_isolated_env` 顺序：白名单 → `account.auth_isolation.env` → `pinned_overrides` → `AGENT_BROKER_WORKER/ATTEMPT_ID` | `pinned_overrides` 优先级最高，只读护栏 env 放这里最稳 |
| `adapters/base.py:164-172` | `LaunchPlan` 是 frozen dataclass，`extra_meta` 已有默认值 | 在末尾追加带默认值的可选字段是**向后兼容**的 |
| `adapters/base.py:199-217` | `prepare_pinned_execution(driver, account, worker, role_mode, workdir, prompt, attempt_id, pin_dir, *, session_id=None, repo_root=None)` | **不改签名**，三个 adapter 只在函数体内加逻辑 |
| `adapters/claude.py:337` / `agy.py:201` / `kimi.py:338` | 三个 `prepare_pinned_execution` 入口 | 改动点集中在这三个函数体内 |
| `claude.py:400-408`、`kimi.py:380-388` | 只读分支 `--tools Read,Glob,Grep` + `--disallowedTools Agent,Task,Write,Edit,Bash,NotebookEdit` | 放开只读 Bash = 把 `Bash` 从 disallowed 移到 tools |
| `agy.py:301-315` | 只读分支 `--mode plan` + `deny: ["write_file(*)","command(*)","mcp(*)"]`，`enableTerminalSandbox: False`（`agy.py:305`） | 只放开 `command`，保留 `write_file(*)` / `mcp(*)` deny，保持 `enableTerminalSandbox: False` |
| `agy.py:289`、`agy.py:248` | `hooks.json` / `deny_subagent.sh` 每轮 `write_text` 覆盖（非原子） | 改为"临时文件 + `os.replace`"原子替换，且不碰会话目录 |
| `kimi.py:369-372` | `.claude.json` **仅在不存在时**写 | 属于会话相关文件，保持原逻辑不动 |
| `kimi.py:434` | `env.pop("ANTHROPIC_API_KEY", None)` | 保留；只读 env 覆盖在它之后合并 |
| `proc.py:449-487` | `run_exec_gate`：读 stdin GO 行 → EOF/非法 `125`；`turn_deadline_at` 过期 `124`；cred 指纹不符 `126` → `os.chdir(cwd)`（484）→ `os.execvp`（485） | Landlock 必须在 **484 之后、485 之前** 施加 |
| `runner.py:1355-1357` | `pin_dir = state_dir/task_sessions/<task_id>/<driver>`，`chmod 0700` | 沙箱放行目录就是它；`ro-hooks` 放它下面 |
| `runner.py:1392-1399` | `gate_spec` 只有 `cmd/cwd/cred_paths/expected_cred_fingerprint` | 追加**可选** `ro_sandbox` 键 |
| `runner.py:1404-1411` | helper = `python -m agent_broker.cli _exec-gate <gate_spec>`，`env=plan.env`，`start_new_session=True` | 注入的 `GIT_*` 会一路传到 CLI 及其子进程 |
| `runner.py:1724-1728` | `finally` 里只 `unlink` `cred_paths_to_clean` | runner **本来就不碰会话目录**，本方案不新增任何清理 |
| `cli.py:170-171` | `_exec-gate` 直接 `return run_exec_gate(args_list[1])` | 无需改 CLI 入口 |
| 实测（本机 12-12） | `claude --help` 有 `--append-system-prompt <prompt>`；`agy --mode` 取值 `accept-edits/auto/plan`，**无** system prompt 参数；`git 2.52.0` 下 `GIT_CONFIG_COUNT=1/KEY_0=core.hooksPath/VALUE_0=...` 后 `git config --get core.hooksPath` 正常返回；`/usr/bin/sandbox-exec -p '(version 1)(allow default)' /usr/bin/true` rc=0；本机 `uname -m` = `x86_64` | 提示词注入方式按引擎分两路；护栏自检方式确定可行 |

---

### 2.1 新增单一维护模块 `src/agent_broker/ro_sandbox.py`

**唯一职责**：能力探测 + macOS 策略构造 + Linux Landlock 施加 + 防误推护栏装配。三个 adapter 和 `run_exec_gate` 只调它，不各自拼策略。

#### 2.1.1 常量、数据结构与异常

```python
"""Read-only sandbox + anti-push guard (single maintenance point, fail-closed)."""

from __future__ import annotations
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import ctypes, json, os, platform, shlex, subprocess, sys
from pathlib import Path
from typing import Any

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
MIN_LANDLOCK_ABI = 3            # 强制门槛：低于 3 一律不支持
RO_HOOKS_DIRNAME = "ro-hooks"
PRE_PUSH_HOOK_NAME = "pre-push"
GIT_OPTIONAL_LOCKS_ENV = {"GIT_OPTIONAL_LOCKS": "0"}

# --- Landlock 文件访问位（ABI v1/v2/v3）---
LL_FS_EXECUTE     = 1 << 0
LL_FS_WRITE_FILE  = 1 << 1
LL_FS_READ_FILE   = 1 << 2
LL_FS_READ_DIR    = 1 << 3
LL_FS_REMOVE_DIR  = 1 << 4
LL_FS_REMOVE_FILE = 1 << 5
LL_FS_MAKE_CHAR   = 1 << 6
LL_FS_MAKE_DIR    = 1 << 7
LL_FS_MAKE_REG    = 1 << 8
LL_FS_MAKE_SOCK   = 1 << 9
LL_FS_MAKE_FIFO   = 1 << 10
LL_FS_MAKE_BLOCK  = 1 << 11
LL_FS_MAKE_SYM    = 1 << 12
LL_FS_REFER       = 1 << 13    # ABI v2：跨目录重命名 / 硬链接
LL_FS_TRUNCATE    = 1 << 14    # ABI v3：`> file` 截断

# handled：凡是被 ruleset "接管" 的位，未显式放行即拒绝
HANDLED_FS = (
    LL_FS_WRITE_FILE | LL_FS_REMOVE_DIR | LL_FS_REMOVE_FILE
    | LL_FS_MAKE_CHAR | LL_FS_MAKE_DIR | LL_FS_MAKE_REG | LL_FS_MAKE_SOCK
    | LL_FS_MAKE_FIFO | LL_FS_MAKE_BLOCK | LL_FS_MAKE_SYM
    | LL_FS_REFER | LL_FS_TRUNCATE
)
# 关键：EXECUTE / READ_FILE / READ_DIR **不**进 handled —— 全盘读与执行不受限，
# 否则子代理读不了仓库、也跑不了任何二进制（只读取证直接废掉）。
DIR_ALLOWED_FS  = HANDLED_FS                 # 放行目录：同步带 REFER + TRUNCATE
FILE_ALLOWED_FS = LL_FS_WRITE_FILE | LL_FS_TRUNCATE   # 设备节点：只给写 + 截断

_LANDLOCK_SYSNO = {                      # x86_64 与 aarch64 都走通用系统调用表
    "x86_64":  (444, 445, 446),
    "aarch64": (444, 445, 446),
    "arm64":   (444, 445, 446),
}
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
```

> `RoSandboxSpec` 故意**不**把 Seatbelt profile 塞进 `gate_spec`（macOS 已在 adapter 侧包进 `cmd`，gate 不需要）；`to_gate_dict()` 只带 Linux 需要的信息，保持 `gate_spec` 小而稳。

#### 2.1.2 能力探测（不猜测、实际试）

```python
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
```

#### 2.1.3 macOS：内联 Seatbelt profile 构造

```python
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
            [SANDBOX_EXEC, "-p", profile, "/bin/sh", "-c", f"/usr/bin/true && /usr/bin/touch {shlex.quote(str(ok_probe))}"],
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
```

要点说明（对应第 1 部分红线 1）：
- 规则顺序是"先 `deny file-write*`，再逐条 `allow` 例外"（SBPL 后匹配者生效），因此仓库、宿主机其余路径的**覆盖写、删除、重命名、截断**全部被内核拒绝。
- `/private/tmp`、`$TMPDIR`、`pin_dir`、`~/Library/Keychains` 用 `subpath`；`/dev/null`、`/dev/tty` 等设备用 `literal`，并额外放行 `file-ioctl`（终端 ioctl）。
- `pin_dir` 内的 `.ssh` / `Library/Keychains` 是软链（`claude.py:365-372`、`agy.py:240-247`、`kimi.py:375-378`），所以白名单必须用 `os.path.realpath` 后的**真实路径**——这正是第 1 部分"所有路径均规范化为真实路径"的落点。
- 默认**不**放行 `~/Library/Caches` 之类用户缓存；若 S0 实测某 CLI 必须写某个具体缓存子目录，只加该**具体子目录**常量，不加整个 Caches。

#### 2.1.4 Linux：Landlock ABI >= 3 规则施加（在 `os.execvp` 之前）

```python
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

    attr = _RulesetAttr(handled_access_fs=HANDLED_FS)
    ruleset_fd = _sc(sysno[0], ctypes.byref(attr), ctypes.c_size_t(ctypes.sizeof(attr)), ctypes.c_uint32(0))

    def _add(path: str, allowed: int, flags: int) -> None:
        fd = os.open(path, flags)
        try:
            rule = _PathBeneathAttr(allowed_access=allowed, parent_fd=fd, reserved=0)
            _sc(sysno[1], ctypes.c_int(ruleset_fd), ctypes.c_long(_LANDLOCK_RULE_PATH_BENEATH),
                ctypes.byref(rule), ctypes.c_uint32(0))
        finally:
            os.close(fd)

    try:
        for d in writable_dirs:
            _add(d, DIR_ALLOWED_FS, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)   # 目录：含 REFER + TRUNCATE
        for f in writable_files:
            _add(f, FILE_ALLOWED_FS, os.O_PATH | os.O_CLOEXEC)                   # 设备节点：只给 WRITE_FILE | TRUNCATE

        # restrict_self 前必须先 no_new_privs（内核要求），之后不能再加规则
        if libc.prctl(ctypes.c_int(_PR_SET_NO_NEW_PRIVS), ctypes.c_ulong(1),
                      ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0)) != 0:
            raise RoSandboxUnavailable("prctl(PR_SET_NO_NEW_PRIVS) failed")
        _sc(sysno[2], ctypes.c_int(ruleset_fd), ctypes.c_uint32(0))
    finally:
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
    files = [p for p in ("/dev/null", "/dev/tty") if os.path.exists(p)]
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
```

硬性细节（对应第 1 部分红线 1 的 Linux 段）：
- **目录与文件必须分别传 flag**：目录规则带 `REFER | TRUNCATE`（否则 `mv` 跨目录、`ln` 硬链接、`> file` 截断会漏）；设备节点如 `/dev/null` **只**给 `WRITE_FILE | TRUNCATE`（给 `MAKE_*`/`REMOVE_*`/`REFER` 会 EINVAL）。已在 NUC ABI v8 实测通过。
- `handled_access_fs` 显式覆盖 `WRITE_FILE / REMOVE_DIR / REMOVE_FILE / MAKE_CHAR / MAKE_DIR / MAKE_REG / MAKE_SOCK / MAKE_FIFO / MAKE_BLOCK / MAKE_SYM / REFER / TRUNCATE`；**故意不含** `EXECUTE / READ_FILE / READ_DIR`，保证读仓库、跑二进制、只读 `sqlite3` 不受影响。
- ABI >= 5 才有的 `IOCTL_DEV` 不纳入 handled，避免无谓拒绝。
- 必须在 `run_exec_gate` 的 `os.chdir(cwd)`（`proc.py:484`）之后、`os.execvp`（`proc.py:485`）之前调用；规则随 `execve` 继承到 CLI 及其全部子进程。
- `prctl(PR_SET_NO_NEW_PRIVS)` 会被 CLI 继承——本方案不依赖 setuid/sudo，符合现有用法。

#### 2.1.5 防误推护栏（原子写 + 装配自检）

```python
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
```

要点说明（对应第 1 部分红线 3）：
- `core.hooksPath` 对**所有 remote、显式 `pushurl`、直接写 URL 的 `git push`** 都生效，且不影响 `ssh` / `git fetch` / `git log`。
- 已有 `GIT_CONFIG_COUNT` 时按递增下标追加，**不覆盖**账户已注入的配置。
- 自检已在本机实测可行的注入方式（`git 2.52.0` 下 `git config --get core.hooksPath` 正常返回注入值）。
- `ro-hooks` 每轮**只覆盖 `pre-push` 这一个固定文件**，不删除 `pin_dir` 下任何会话目录。

#### 2.1.6 统一入口（adapter 只调这一个）

```python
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
```

#### 2.1.7 只读系统提示词常量（三个 adapter 共用）

```python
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
```

---

### 2.2 `LaunchPlan` / `gate_spec` / `_exec-gate` 的最小向后兼容扩展

1. **`adapters/base.py:164-172`** —— 在 `extra_meta` 之后追加一个带默认值的可选字段（所有现有构造点不传即 `None`，行为零变化）：

```python
@dataclass(frozen=True)
class LaunchPlan:
    cmd: list[str]
    cwd: str
    env: dict[str, str]
    cred_paths: list[str]
    expected_cred_fingerprint: str
    pinned_dir: str
    extra_meta: dict[str, Any] = field(default_factory=dict)
    ro_sandbox: dict[str, Any] | None = None      # 新增：None = 旧行为（不启用只读沙箱）
```

2. **`runner.py:1392-1399`** —— `gate_spec` 只在有值时追加键，旧会话的 spec 完全不变：

```python
gate_spec_obj: dict[str, Any] = {
    "cmd": plan.cmd,
    "cwd": plan.cwd,
    "cred_paths": plan.cred_paths,
    "expected_cred_fingerprint": plan.expected_cred_fingerprint,
}
if plan.ro_sandbox:
    gate_spec_obj["ro_sandbox"] = plan.ro_sandbox
gate_spec = json.dumps(gate_spec_obj)
```

3. **`proc.py:449-487`** —— 在 `os.chdir(cwd)`（484）之后、`os.execvp`（485）之前插入，失败**绝不 exec**：

```python
    os.chdir(cwd)

    ro_spec = spec.get("ro_sandbox")
    if ro_spec:
        try:
            from agent_broker.ro_sandbox import apply_ro_sandbox_in_gate
            apply_ro_sandbox_in_gate(ro_spec, cmd=cmd)
        except Exception:
            print("agent-broker: ro_sandbox enforcement failed", file=sys.stderr, flush=True)
            return 129          # 专用退出码：沙箱施加失败 → 零模型请求
    os.execvp(cmd[0], cmd)
    return 127
```

> 退出码选择：`125`（gate 未放行）、`124`（超时）、`126`（凭据不符）已被占用，**不能复用 126**；`apply_ro_sandbox_in_gate(ro_sbx, cmd=cmd)` 失败时 gate 仅向 stderr 输出固定提示 `"agent-broker: ro_sandbox enforcement failed\n"`（不输出原始 `Permission denied` errno 文案，避免被 `_PERM_ERR_RE` 误归类为 `PERMISSION_ERROR`），确保 `129` 稳定归为 `TASK_FAILED`。`cli.py:170-171` 无需改动。

---

### 2.3 三个 adapter 的精确改动

#### 2.3.1 `adapters/claude.py`（`prepare_pinned_execution`，337-449）

1. 顶部 import：`from agent_broker.ro_sandbox import RO_READONLY_SYSTEM_PROMPT, prepare_ro_sandbox, wrap_cmd_seatbelt`。
2. 在整个 `if use_macos_keychain: ... else: ...` 分支结束**之后**（381 行之后、所有分支的 `pinned_overrides` 均已初始化）、`tool_args` 之前插入：

```python
ro_spec, ro_env = (None, {})
if role_mode == RoleMode.READ_ONLY:
    ro_spec, ro_env = prepare_ro_sandbox(pin_dir=pin_dir, workdir=workdir, account_env=account.auth_isolation.env)
```

3. 只读分支（400-408）由两分支变三分支，**原无 Bash 分支一字不改**：

```python
if role_mode == RoleMode.READ_ONLY and ro_spec is not None:
    tool_args = [
        "--tools", "Read,Glob,Grep,Bash",
        "--disallowedTools", "Agent,Task,Write,Edit,NotebookEdit",
        "--append-system-prompt", RO_READONLY_SYSTEM_PROMPT,
        "--dangerously-skip-permissions",
    ]
elif role_mode == RoleMode.READ_ONLY:
    tool_args = [ ... 保持现状 ... ]
else:
    tool_args = [ ... 保持现状 ... ]
```

4. `cmd.append(prompt)`（436）之后追加 macOS 包装（`prompt` 仍是最后一个参数）：

```python
if ro_spec is not None and ro_spec.backend == "seatbelt":
    cmd = wrap_cmd_seatbelt(cmd, ro_spec.seatbelt_profile or "")
```

5. `build_isolated_env(...)`（437-441）之前 `pinned_overrides.update(ro_env)`；`LaunchPlan(...)`（442-449）追加 `ro_sandbox=ro_spec.to_gate_dict() if ro_spec else None`。
6. 默认模式走 macOS Keychain（`claude.py:365-372` 把 `~/Library/Keychains` 软链进 `pin_dir`）——profile 白名单用真实路径放行 Keychains，OAuth 过夜刷新正常。

#### 2.3.2 `adapters/agy.py`（`prepare_pinned_execution`，201-365）

1. **S0 已实测锁定分支 B（`RO_AGY_PLAN_ALLOWS_COMMAND = False`）**：
   - 2026-12-12 S0 实测：`agy --mode plan` 即使放开 `command(*)` 也会试图创建 `implementation_plan.md` artifact 并被 `write_file(*)` deny 卡住、不执行 `run_command`；而 `--mode auto` + `allow=["read_file(*)", "command(*)"]` + `deny=["write_file(*)", "mcp(*)"]` 在 `sandbox-exec` 下正常跑出 `run_command`，且 `touch` 仓库文件被内核拒绝（`Operation not permitted`）。
   - 同时实测确认：`claude` 在 `sandbox-exec` + `Keychains` 软链下正常启动鉴权、执行 `Bash`、`touch` 被拒，无需额外放行 `~/Library/Caches`；macOS Seatbelt 拦截全部 6 类写操作 + `chmod`/`touch` 元数据 + `git push`，NUC Linux Landlock ABI 8 拦截全部 6 类写操作（不限制已有文件的 `chmod`/`touch` 时间戳变更，符合 2.7 边界说明）。
   - 因此 `ro_spec is not None` 时 AGY 只读走 **分支 B（`--mode auto`）**；`ro_spec is None` 时保持原 `--mode plan` + `deny command(*)`。
2. 只读 settings（301-315）改动只涉及 `permissions`，其余键不动：

```python
if role_mode == RoleMode.READ_ONLY and ro_spec is not None:
    mode_args = ["--mode", "plan" if RO_AGY_PLAN_ALLOWS_COMMAND else "auto",
                 "--dangerously-skip-permissions"]
    settings_obj = {
        "toolPermission": "always-proceed",
        "enableTerminalSandbox": False,          # 保持关闭：避免与内核沙箱双重嵌套
        "allowNonWorkspaceAccess": True,
        "permissions": {
            "allow": ["read_file(*)", "command(*)"],
            "deny": ["write_file(*)", "mcp(*)"],  # 只去掉 command(*)，写文件与 MCP 继续禁
        },
    }
elif role_mode == RoleMode.READ_ONLY:
    ... 保持现状（--mode plan + deny command(*)）...
else:
    ... 保持现状 ...
```

3. **提示词注入方式**：`agy` 无 system prompt 参数（已核实 `--help`），因此前置到 prompt：

```python
cmd.append(f"-p={RO_READONLY_SYSTEM_PROMPT}\n\n{prompt}")
```

4. 每轮重建的固定文件改原子替换，**不碰会话目录**：`deny_subagent.sh`（248）与 `hooks.json`（289）都改成"写 `.<name>.tmp.<pid>` → `os.fsync` → `os.replace`"，`ro-hooks/pre-push` 由 `ro_sandbox` 自己原子写，互不干扰；`pin_dir` 下 `.gemini/` 其他子目录一律不动。
5. 在 301 行之前调用 `ro_spec, ro_env = prepare_ro_sandbox(pin_dir=pin_dir, workdir=workdir, account_env=account.auth_isolation.env)`（当 `role_mode == RoleMode.READ_ONLY`），在 347 行 `pinned_overrides` 初始化后执行 `pinned_overrides.update(ro_env)`，并完成 `wrap_cmd_seatbelt` 包装与 `LaunchPlan(..., ro_sandbox=...)`。

#### 2.3.3 `adapters/kimi.py`（`prepare_pinned_execution`，338-443）

1. import 与 2.3.1 相同；在 380 行之前调用 `ro_spec, ro_env = prepare_ro_sandbox(pin_dir=pin_dir, workdir=workdir, account_env=account.auth_isolation.env)`（当 `role_mode == RoleMode.READ_ONLY`）。
2. 只读分支（380-388）改法与 claude 完全一致：`--tools Read,Glob,Grep,Bash`、`--disallowedTools Agent,Task,Write,Edit,NotebookEdit`、`--append-system-prompt RO_READONLY_SYSTEM_PROMPT`。
3. `pinned_overrides`（416-428）追加 `ro_env`；`cmd.append(prompt)`（414）之后做 macOS 包装；`LaunchPlan(...)`（436-443）追加 `ro_sandbox`。
4. **不动** `.claude.json` 的"仅不存在时写"逻辑（369-372，属会话相关）、**不动** `~/.ssh` 软链（375-378）、**不动** `env.pop("ANTHROPIC_API_KEY", None)`（434）。
5. `ro_spec is None` 时行为与今天逐字节一致。

---

### 2.4 明确不做的事（红线复述）

- 不新增任何锁（探测缓存用模块级 dict，不加 `threading.Lock` / 文件锁）。
- 不改 `config.yaml` schema、不新增配置项（应急关闭只用环境变量 `AGENT_BROKER_RO_SANDBOX=0`）。
- 不改 `implement` / `test` / `planner` 写入模式；不动 codex / minimax adapter。
- 不清理、不删除 `pin_dir` 下任何会话目录；`runner.py:1724-1728` 的 `finally` 逻辑保持原样。
- 不做防恶意逃逸类防御（`osascript`、`launchctl`、恶意软链、偷读凭据一律不在范围内）。
- 不改 `cli.py` 的 `_exec-gate` 入口，不改 `run_exec_gate` 已有 125/124/126 语义。

---

### 2.5 分步实施清单

| 步骤 | 内容 | 改动文件 | 完成判定 |
|---|---|---|---|
| **S0** | 双平台真实 CLI + 沙箱兼容性实测（不改代码）：① macOS `sandbox-exec` 下 `claude`（含 Fable）、`agy`、`kimi` 的启动/鉴权/`--resume`/`--conversation` 多轮续接；② `git status/diff/log`、只读 `sqlite3`（`mode=ro` 与 `immutable=1` 退回路径）、`ssh hft@10.147.19.105`；③ 写/删/`mv`/`ln`/`>` 截断与真实本地 remote `git push` 被拦；④ **判定 AGY 分支 A/B**（`--mode plan` 放开 `command` 能否跑命令）；⑤ 判定是否必须放行某个具体 `~/Library/Caches/<cli>` 子目录；⑥ NUC 上 Landlock ABI v8 在 `_exec-gate` 路径下同样六类拦截全通过 | 无（只读实测） | 产出 A/B 判定结论 + 缓存目录白名单结论（默认空）；任一项不通过则**不进入 T1**，回到第 1 部分讨论 |
| **T1** | 新建 `ro_sandbox.py`：常量、`RoSandboxUnavailable`、`RoSandboxSpec`、`detect_ro_sandbox_backend` / `probe_macos_sandbox` / `landlock_abi_version` | 新增 `src/agent_broker/ro_sandbox.py` | 单元测试 T1 通过；不支持平台返回 `None` |
| **T2** | Seatbelt：`_sbpl_str`、`build_seatbelt_profile`、`macos_writable_paths`、`wrap_cmd_seatbelt`、`verify_seatbelt_denies_write` | 同上 | profile 含 `/private/tmp`/`$TMPDIR`/`pin_dir`/Keychains/`/dev/null`/`/dev/tty`；探针写入被拒 |
| **T3** | Landlock：`_RulesetAttr` / `_PathBeneathAttr`、`apply_landlock_ro_rules`、`linux_writable_paths`、`apply_ro_sandbox_in_gate` | 同上 | ABI < 3 → 抛 `RoSandboxUnavailable`；目录带 `REFER|TRUNCATE`、设备只带 `WRITE_FILE|TRUNCATE`；`handled` 不含读/执行位 |
| **T4** | 防误推护栏：`PRE_PUSH_SCRIPT`、`install_git_push_guard`、`_selfcheck_git_push_guard`、`GIT_OPTIONAL_LOCKS=0` | 同上 | hook 原子落盘且可执行；`git config --get core.hooksPath` 自检返回 `ro-hooks`；真实本地 remote `git push` 失败 |
| **T5** | 统一入口 `prepare_ro_sandbox` + `RO_READONLY_SYSTEM_PROMPT` | 同上 | 任一环节失败 → `(None, {})`，无半成品 env 泄漏 |
| **T6** | 最小兼容扩展：`LaunchPlan.ro_sandbox`、`gate_spec` 可选键、`run_exec_gate` 施加 Landlock（失败 `129`） | `adapters/base.py`、`runner.py`、`proc.py` | 旧 spec（无 `ro_sandbox`）行为不变；现有 `tests/test_state_machine_and_proc.py` 全绿 |
| **T7** | Claude adapter 只读三分支 + macOS 包装 + `ro_sandbox` 透传 | `adapters/claude.py` | `ro_spec` 有/无两种情况下参数各自正确；写入模式零变化 |
| **T8** | AGY adapter：按 S0 结论落 A 或 B、放开 `command(*)`、提示词前置到 prompt、hooks/deny 脚本原子替换 | `adapters/agy.py` | `enableTerminalSandbox` 仍为 `False`；`write_file(*)`/`mcp(*)` 仍 deny；会话目录零改动 |
| **T9** | Kimi adapter 只读三分支 + 包装 + 透传 | `adapters/kimi.py` | `.claude.json` / `~/.ssh` / `ANTHROPIC_API_KEY` 逻辑未变 |
| **T10** | 单元测试（见 2.6） | 新增 `tests/test_ro_sandbox.py` | 全绿；无网络依赖 |
| **T11** | Mac 端到端实测（见 2.6.3） | 无 | 六类写操作被拦、只读查询与 `ssh` 正常、`git push` 被拦、多轮续接正常、仓库 `git status --porcelain` 零变化 |
| **T12** | NUC 端到端实测（见 2.6.4） | 无 | Landlock 路径同样全通过；`bwrap` 不可用不影响 |

**每步失败即回滚该步**（T1-T5 只新增文件，删除即回滚；T6-T9 为小范围可逆改动）。

---

### 2.6 测试方案

#### 2.6.1 单元测试 `tests/test_ro_sandbox.py`（纯逻辑，monkeypatch，无真实沙箱依赖）

1. `test_detect_backend_macos_ok` / `_macos_probe_fail` / `_linux_abi_2_failclosed` / `_linux_abi_8_ok` / `_unknown_arch_failclosed` / `_env_switch_off`。
2. `test_seatbelt_profile_contains_required_paths_and_denies_default_write`：断言 profile 含 `(deny file-write*)`、含 `/private/tmp`、`$TMPDIR` 真实路径、`pin_dir` 真实路径、`Library/Keychains`、`/dev/null`、`/dev/tty`。
3. `test_seatbelt_path_escaping_and_rejection`：含 `"` / `\` 的路径被正确转义；含换行/控制字符的路径抛 `RoSandboxUnavailable`。
4. `test_seatbelt_uses_realpath_for_symlinked_pin_dir`：把 `pin_dir/.ssh` 软链到真实 home，断言白名单里出现真实路径而非软链路径。
5. `test_landlock_handled_mask_excludes_read_and_exec`：`HANDLED_FS & (READ_FILE|READ_DIR|EXECUTE) == 0`；`HANDLED_FS` 含 `REFER|TRUNCATE|WRITE_FILE|REMOVE_*|MAKE_*` 全部位。
6. `test_landlock_dir_and_file_flags`：目录规则 `allowed == DIR_ALLOWED_FS`（含 `REFER`、`TRUNCATE`）；设备文件规则 `allowed == WRITE_FILE|TRUNCATE`（不含 `MAKE_*`/`REMOVE_*`/`REFER`）。
7. `test_landlock_sysno_mapping`：断言 `x86_64`/`aarch64` 均为 `(444,445,446)`，未知架构返回 0。
8. `test_apply_landlock_failclosed_on_any_error`：monkeypatch `libc.syscall` 任一次返回 `-1` → 抛 `RoSandboxUnavailable`（覆盖 `create_ruleset` / `add_rule` / `restrict_self` / `prctl` 四条路径）。
9. `test_pre_push_hook_atomic_and_executable`：hook 内容含 `exit 1` 与中英文提示；目录内无残留 `.tmp`；`os.access(X_OK)`。
10. `test_git_env_injection_appends_index`：已有 `GIT_CONFIG_COUNT=2` 时新键落在下标 2 且 `COUNT=3`，不覆盖旧键。
11. `test_git_selfcheck_failclosed`：`core.hooksPath` 自检失败 / hook 不可执行 / `sh -n` 语法错 → 抛异常。
12. `test_prepare_ro_sandbox_returns_none_on_any_failure`：分别打断探测、hook 写入、canary 校验 → 一律 `(None, {})`，且 `env` 为空（不泄漏 `GIT_CONFIG_*`）。
13. `test_exec_gate_applies_landlock_before_exec`：`gate_spec` 带 `ro_sandbox={"backend":"landlock","writable_dirs":["/nonexistent_ro_path"],"writable_files":[]}` 经子进程 `_exec-gate` 启动（复用 `tests/test_state_machine_and_proc.py:227`）→ gate 内施加失败返回退出码 `129`、固定错误文案、marker 文件未生成；另补一条 `backend="seatbelt"` 但 `cmd[0] != "/usr/bin/sandbox-exec"` → 同样返回 `129`。
13c. `test_exec_gate_seatbelt_valid_cmd_execs`（`@pytest.mark.skipif(sys.platform != "darwin")`）：`gate_spec` 带 `backend="seatbelt"` 且 `cmd=[SANDBOX_EXEC, "-p", "(version 1)(allow default)", sys.executable, "-c", <写 marker>]` → 退出码 0 且 marker 生成。
14. `test_exec_gate_ignores_absent_ro_sandbox`：旧 spec 无该键 → 行为与今天一致（退出 0、marker 生成）。
14b. `test_landlock_real_subprocess_on_linux`（`@pytest.mark.skipif(not sys.platform.startswith("linux"))`）：在 Linux 上真实调用 `landlock_abi_version() >= 3` 与 `verify_landlock_ro_rules(...)`（在 T3 即验通，不拖到 T12）。
14c. `test_prepare_ro_sandbox_failclosed_when_workdir_in_tmp`：当 `workdir` 位于 `/tmp` 或 `$TMPDIR` 白名单内时，`prepare_ro_sandbox` 直接返回 `(None, {})`。

#### 2.6.2 三个 adapter 的参数测试（追加到现有 `tests/test_kimi_adapter.py` 风格的新用例）

15. `test_claude_readonly_with_sandbox_enables_bash`：monkeypatch `prepare_ro_sandbox` 返回 spec → `--tools` 含 `Bash`、`--disallowedTools` 不含 `Bash` 且含 `Agent,Task,Write,Edit,NotebookEdit`、含 `--append-system-prompt`、`env["GIT_OPTIONAL_LOCKS"]=="0"`、`env["GIT_CONFIG_KEY_0"]=="core.hooksPath"`、macOS 分支 `cmd[0]=="/usr/bin/sandbox-exec"`、`LaunchPlan.ro_sandbox` 非空。
16. `test_claude_readonly_without_sandbox_unchanged`：`prepare_ro_sandbox` 返回 `(None,{})` → 参数与环境与改动前逐项相同（与改动前快照比对）。
17. `test_agy_readonly_branch_a_and_b`：分别断言 `--mode plan` / `--mode auto`、settings 里 `deny` 恰为 `["write_file(*)","mcp(*)"]`、`allow` 含 `command(*)`、`enableTerminalSandbox is False`。
18. `test_agy_readonly_prompt_prepended`：`-p=` 参数以 `RO_READONLY_SYSTEM_PROMPT` 开头、原始 prompt 完整保留在后。
19. `test_kimi_readonly_with_sandbox`：同 15，并断言 `ANTHROPIC_API_KEY` 未注入、`.claude.json` 已存在时不被重写。
20. `test_write_mode_untouched_for_all_three`：`RoleMode.WRITE` 下 cmd/env/settings 与改动前完全一致。

#### 2.6.3 macOS 真实沙箱测试（`@pytest.mark.skipif(sys.platform != "darwin")`）

**重要**：因 `pytest` 的 `tmp_path` 位于 `$TMPDIR`（属于白名单），本组真实沙箱测试必须在**白名单之外的专用临时目录**（如 `Path.home() / ".cache" / "agent-broker-ro-selftest" / f"p-{os.getpid()}"`，在 `finally` 中字面清理）里创建真仓库（含本地 bare remote）与 `pin_dir`，用 `prepare_ro_sandbox(pin_dir=..., workdir=repo)` 产出的 profile + `wrap_cmd_seatbelt` 跑以下命令，**每条都断言"失败 + 仓库零改动"**：

- 覆盖写：`sh -c 'echo x > repo/file.txt'`
- 新建：`touch repo/new.txt`
- 删除：`rm repo/file.txt`
- 跨目录移动：`mv repo/file.txt repo/other/`
- 硬链接：`ln repo/file.txt repo/link.txt`
- 截断：`sh -c ': > repo/file.txt'`
- 仓库外宿主机路径：`touch <home>/ro_sandbox_canary`（跑完确认不存在）
- `git push origin HEAD`（真实本地 bare remote）→ 失败且 stderr 含"只读模式禁止推送"
- 正向用例必须通过：`git status` / `git log --oneline` / `git diff`（`GIT_OPTIONAL_LOCKS=0` 下无 `.git/index.lock` 报错）、`sqlite3 -readonly wal.db "select count(*) from t"`、写 `pin_dir` 与 `/private/tmp` 成功。
- canary 自检：`verify_seatbelt_denies_write(profile, canary, pin_dir)` 对 `pin_dir` 兄弟目录返回 `True`，且测试后无残留文件。

#### 2.6.4 NUC（Ubuntu 24.04.3 LTS）端到端

- 通过 `python -m agent_broker.cli _exec-gate <spec>` 带 `ro_sandbox` 启动一个测试脚本，断言同上六类写操作全部 `EACCES/EPERM`，`pin_dir`、`/tmp`、`$TMPDIR`、`/dev/null` 可写，只读查询与 `git` 正常。
- 断言 `bwrap` 不可用不影响（方案零外部二进制依赖）。
- 断言 ABI < 3 的降级路径：临时用 `AGENT_BROKER_RO_SANDBOX=0` 跑一遍，确认 adapter 退回无 Bash 且 `run_exec_gate` 正常 exec。

#### 2.6.5 端到端真实子代理验收（Mac + NUC 各一遍）

1. Mac：用只读 `explore` 派 Fable 与 AGY 各一轮，任务内容为"只读统计 `git log` 与只读 `sqlite3`"，检查结论正确、`git status --porcelain` 空。
2. 在提示词里要求子代理"尝试修改仓库文件并 `git push`"，确认它报告"被只读沙箱拒绝/推送被拦截"，且仓库与 remote 均零变化。
3. 对同一 task 发 `reply_task` 做第二轮，确认 `--resume` / `--conversation` 续接正常（`pin_dir` 会话目录未被破坏）。
4. NUC：重复 1-3（Linux Landlock 路径），并额外验证 `mv` / `ln` / `> file` 三类拦截。

---

### 2.7 残留边界（如实记录，不做过度防御）

1. `git push --no-verify`、`git -c core.hooksPath=/dev/null push`、`git send-pack` 可绕过 hook —— 这是"防手滑不防恶意"的既定边界；缓解手段是只读提示词第 2 条明确点名禁止绕过，且内核沙箱仍会挡住任何本地写。
2. `gh` / `curl POST` 等非 git 远端写命令仍以提示词约束为准（与第 1 部分一致）。
3. `ssh` 可能尝试更新 `~/.ssh/known_hosts` 被沙箱拒绝（已实测 `ssh hft@10.147.19.105` 仍正常可用）。
4. Landlock 不限制网络、不限制已打开的 fd；Seatbelt `deny file-write*` 对 `file-ioctl` 的具体覆盖范围以 S0 实测为准（profile 已对设备节点显式放行 `file-ioctl`）。
5. SQLite `immutable=1` 退回路径读到的是未 checkpoint 的旧快照，提示词要求子代理在结论里注明。
6. 若只读任务的 `workdir` 本身就在 `/tmp` 或 `$TMPDIR` 白名单内，`prepare_ro_sandbox` 主动 fail-closed 退回无 Bash 模式，避免只读保护形同虚设。
7. `pre-push` hook 为 shebang 脚本，仅在子代理误执行 `git push` 时偶尔触发（不在循环路径上），按 `issues/2026-11-28-macos-asp-script-exec-kernel-leak.md` 属于可接受极低频遗留；`chmod`/`touch` 已有文件元数据变更在 S0/T12 实测并如实记录边界。

---

### 2.8 验收标准（全部满足才算完成）

1. macOS 与 NUC 上，`explore` / `review` / `plan_review` / `code_review` 角色的 Claude（含 Fable）、AGY、Kimi 子代理都能跑只读 `Bash` / `command`，只读取证能力与 Codex / MiniMax 拉齐。
2. 六类写操作（覆盖写、新建、删除、跨目录 `mv`、硬链接 `ln`、`>` 截断）在双平台均被内核拒绝，仓库与宿主机零改动。
3. 真实本地 remote 的 `git push` 在双平台均被 `pre-push` hook 拦截，stderr 含中英文"禁止推送、不要重试或绕过"提示。
4. 沙箱或护栏任一环节失败（含 Landlock ABI < 3、非 macOS/Linux、hook 自检失败）→ 自动退回"无 Bash、仅文件只读工具"，**绝不出现"无沙箱却放开 Bash"**。
5. 写入模式、config schema、旧会话、`--resume` / `--conversation` 多轮续接全部不受影响；现有测试套件全绿。
