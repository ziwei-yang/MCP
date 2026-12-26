# macOS 内核泄漏：直接执行脚本文件导致 kernel panic（zone map exhausted）

编号：001（旧文件名 `2026-11-28-macos-asp-script-exec-kernel-leak`，2026-12-27 改成三位数编号）

- 日期：2026-11-28
- 状态：已规避（循环来源全部改为经解释器调用）；内核 bug 本身只能等 Apple 修复
- 影响：本仓库的 tmux 状态栏脚本、`agent-broker` 入口脚本、hooks
- 完整调查记录与原始 panic 信息：`~/Proj/tmp/macos_panic.md`

## 现象

Mac mini（Macmini8,1，Intel，64 GB，macOS 15.7.7 / 24G720）连续运行约 23.9 天后，于 2026-11-28 02:30 HKT 发生 kernel panic：

```
panic(cpu 4 caller 0xffffff801dc49263): zalloc[3]: zone map exhausted while allocating from zone [data.kalloc.1024],
likely due to memory leak in zone [data.kalloc.1024] (20G, 21359684 elements allocated) @zalloc.c:4574
```

泄漏报告的 backtrace 指向 `com.apple.AppleSystemPolicy(2.0)`（Gatekeeper 的执行检查），调用路径在 exec 流程中。机器上没有第三方 kext，SIP 与 Gatekeeper 均开启。

## 根因

Apple 的 `AppleSystemPolicy` 内核扩展在每次**直接执行脚本文件**（shebang 方式）时，在内核区 `data.kalloc.1024` 泄漏 1 KB，只有重启才释放。累积到 20 GB 后 zone map 耗尽，系统崩溃。

实测（用 `zprint` 读取该区的 in-use 元素数，无需 sudo）：

```sh
g(){ zprint 2>/dev/null | awk '$1=="data.kalloc.1024"{print $7}'; }
```

| 执行方式 | 是否泄漏 |
|---|---|
| `./t.sh`（`#!/bin/bash` 或 `#!/bin/sh`，直接执行） | 泄漏，每次 1 个元素 |
| `.venv/bin/agent-broker`（venv 生成的入口脚本，shebang 指向 venv python） | 泄漏，每次 1 个元素 |
| `bash t.sh` / `python -m agent_broker.cli`（经解释器调用） | 不泄漏 |
| `/bin/bash -c :`、`/usr/bin/true`、`/usr/local/bin/git`（Mach-O） | 不泄漏 |

为什么只有脚本会触发没有进一步追查；从 kext 内的字符串看，泄漏的是一个 1024 字节的路径缓冲区。

## 为什么本仓库是主要来源

tmux 配置 `status-interval 1`，状态栏每秒执行：

- `#(~/.local/bin/tmux-ai-usage narrow|wide)` 以及动态生成的 `#(... subagent N ...)`：tmux 通过 `sh -c` 直接执行脚本。
- `tmux-ai-usage` 内部调用 `agent-broker tmux-status` / `agent-broker status`：入口脚本被直接执行（有子代理运行时每 3 秒一次）。

加上机器上其他状态栏脚本和 hooks，修复前闲置时约 6.4 次/秒，崩溃前平均约 10.3 次/秒。

## 修复

原则：不直接执行脚本文件，一律经解释器调用。

本仓库（未 commit）：

- `scripts/tmux-ai-usage`
  - `sync_tmux_layout` 生成的子代理行改为 `#(bash <脚本> subagent N ...)`。
  - 新增 `run_broker`：读取 `$BROKER_BIN` 的 shebang，以「解释器 + 脚本路径」方式运行；4 处调用全部改用它。真正的二进制（无 shebang）照常直接执行。
  - 文件头加了说明。
- `tests/test_tmux_status.py`：期望字符串同步为 `#(bash ...)`。全部 133 个测试通过。
- `README.md`：tmux 配置示例改为 `#(bash ~/.local/bin/tmux-ai-usage ...)`，加了「macOS 内核泄漏」说明，并要求 hooks 用 `bash /路径/hooks/xxx.sh` 方式注册。

本机配置（仓库之外，原文件均有 `*.bak-20261128` 备份）：

- `~/.tmux.conf`、`~/.local/bin/tmux-temps`：状态栏命令和内部调用改为 `bash ...`。
- `~/.claude/settings.json`、`~/.gemini/config/hooks.json`：hook 命令加 `bash` / `python3` 前缀（包括本仓库的 `hooks/claude_block_native_agent.sh`、`hooks/agy_block_native_subagent.sh`、`hooks/agy_tmux_title.sh`）。
- `~/.claude/hooks/tg_claude_notify.sh`、`~/bin/nucsync-hook`、`~/Library/LaunchAgents/com.nucsync.auto.plist`：同样处理。

## 验证

| 阶段 | `data.kalloc.1024` 增长 |
|---|---|
| 修复前（闲置 60 秒） | +384（约 6.4/秒） |
| 只改 tmux 状态栏后（闲置 60 秒） | +47（约 0.8/秒） |
| 全部改完后（闲置 5 分钟） | 6679 → 6701 → 6716 → 6625 → 6672 → 6697，±50 内波动，无上升趋势 |

## 遗留

- 一次性的直接执行仍然每次泄漏 1 KB：`agent-broker run <task> <turn>`（每个任务一次）、`agent-broker-mcp`（每个会话启动一次）、手动 `./xxx.sh`、git hooks、测试/构建脚本。量级很小（每天 1 万次也只有 10 MB，累积到 20 GB 需 5 年以上）。
- 若要连这部分也消除，可把 MCP 注册和 `run_command` 改为 `.venv/bin/python -m agent_broker.cli ...` / `-m agent_broker.mcp_server` 形式；目前未做。
- 独立审核（任务 `t-9ddb795731`，只读，实际由 Claude Opus 5.5 执行，不是 Codex）找到的遗漏及处理：
  - `src/agent_broker/adapters/agy.py`：每个 agy worker 的 `deny_subagent.sh` 以直接执行方式注册为 hook → 已改为 `/bin/sh <脚本>`。
  - `~/.gemini/config/hooks.json` 的 `hft-tg-agy` 组（4 个 `tg_agy_*.sh`，每次 agy 工具调用触发）→ 已加 `bash` 前缀。
  - `~/.gemini/antigravity-cli/settings.json` 的 `statusLine.command`（`statusline.py`）→ 已加 `/usr/bin/python3` 前缀。
  - 同文件的 `title.command`（`tg_agy_title.sh`）和 `hft_zwy/tools/agy_env/install.sh` → 已一并修改（2026-11-29）：安装脚本现在写入 `bash <脚本>` 形式；卸载时同时识别新旧两种形式；安装时不会把自己的旧命令当成「用户 title」去链式调用；卸载的符号链接引用判断支持 `<shell> <绝对路径脚本> [参数]`。`selftest_agy.py` 140 项全部通过，并已用新安装脚本重写本机配置。
  - `run_broker` 中 `"${first#'#!'}"` 在 bash 3.2 下实测无误，仍按建议改为更稳妥的 `"${first:2}"`。
  - 审核确认其余已应用的修复正确；broker 的所有子进程调用（`claude` / `codex` / `agy` / `git` / `ps` / `tmux`）都是 Mach-O，不泄漏。
  - 审核的局限：该 worker 没有 shell，只能读文件，未检查实时进程表、cron 和 zwyang 账号的 LaunchAgents（后者我另行确认过只有 `tv_mirror.sh`，开机时一次）。
- 开机时各执行一次脚本的 launchd 任务：`com.hft.tvmirror`（`tv_mirror.sh`）、`com.zerotier.one`（`launch.sh`）；仅在崩溃重启时才会重复。
- 长时间复测（2026-11-29 06:42，开机 27 小时后）：计数 12727；第二轮修复完成时（11-28 约 04:35）为 6697。约 26 小时净增 6030，即约 0.064 个/秒、约 6 MB/天，比修复前（约 10 个/秒、约 880 MB/天）下降 99% 以上，累积到 20 GB 需约 10 年。
- 测量注意：该计数在几分钟内会上下摆动 ±300（该区还有其他内核用途的短期分配），几分钟的读数只能看出「每秒几个」级别的泄漏；低速泄漏要比较相隔数小时以上的读数。此前「几分钟 +380」的读数属于这种摆动。
- 监控：`zprint | grep data.kalloc.1024`；若持续上涨，说明又出现了循环的直接脚本执行。
- 以后在本仓库新增状态栏命令、hook、轮询循环时，不要直接执行脚本文件。
