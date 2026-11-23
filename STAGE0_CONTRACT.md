# 阶段 0 本机实测锁定契约（Intel Mac, macOS 15.7.7）

实测日期：2026-11-23  
实测环境：Intel Mac (`x86_64`), macOS 15.7.7, Git `/usr/local/bin/git`, Homebrew `>=4.3.0`

> **环境待补齐项（阶段 1 开工前）**：当前系统默认 `/usr/bin/python3` 为 `3.9.6`，尚未安装 `uv` 与 `Python 3.12+`；阶段 1 开工前需通过 `brew install uv`（或官方脚本）安装 `uv` 并创建 `~/Proj/mcp/.venv`（Python 3.12+）。

---

## 1. 三套 CLI 版本与核心契约总表（全部实测通过）

| 项目 | `agy` (`1.5.14`) | `claude` (`2.1.330`) | `codex` (`0.171.0`) |
| :--- | :--- | :--- | :--- |
| **二进制路径** | `~/.local/bin/agy` | `~/.local/bin/claude` | `~/.local/bin/codex` |
| **0-token 用量探针** | `agy --log-file <tmp> --output-format json -p="/usage"`（~3.0s） | `claude -p --safe-mode --no-session-persistence --output-format stream-json --verbose "/usage"`（~3.8s） | `codex app-server --stdio` → JSON-RPC `initialize` + `account/rateLimits/read`（~0.8s） |
| **真实主体 `account_subject`** | `--log-file` 中 `applyAuthResult: email=<email>`（如 `user@example.com`） | `claude auth status` 输出 JSON 的 `email` + `orgId`（需同时提供 `.credentials.json` 与 `.claude.json`） | `account/rateLimits/read` 返回 `result.accountId`（如 `<account-uuid>`） |
| **多账号隔离机制（零 Keychain 回退）** | 独立 `HOME`（认证文件 `$HOME/.gemini/antigravity-cli/antigravity-oauth-token`） | `CLAUDE_CONFIG_DIR` + 独立 `HOME`（认证文件 `.credentials.json` + `.claude.json`） | `CODEX_HOME`（认证文件 `$CODEX_HOME/auth.json`） |
| **固定只读凭据快照 (`0400`)** | **实测通过**：仅复制 `antigravity-oauth-token`（`0400`）至独立 `HOME` 可完整完成 `/usage`、执行与 `resume`；空 `HOME` 绝不回退默认目录/Keychain（注意空 `HOME` 需加超时拦截） | **实测通过**：空 `CLAUDE_CONFIG_DIR` 返回 `loggedIn: false`（零 Keychain 回退）；固定 `0400` `.credentials.json` + `.claude.json` 后即使删改原目录仍正常锁定原主体 | **实测通过**：空 `CODEX_HOME` 返回 `Not logged in` / `authentication required`；固定 `0400` `auth.json` 后即使原目录损坏仍以原主体运行（注意：`codex login status` 只校验文件存在，真实验证必须走 `app-server`） |
| **非交互结构化输出** | `--output-format stream-json` / `json` | `-p --output-format stream-json --verbose` | `codex exec --json` |
| **会话 ID 提取** | `init` / `result` 事件中的 `conversation_id` | `system/init` 事件中的 `session_id` | `thread.started` 事件中的 `thread_id` |
| **多轮续接命令** | `--conversation <conversation_id>`（实测找回 turn 1 令牌 `GAMMA77`） | `--resume <session_id> --model <locked_model>`（实测找回 turn 1 令牌 `BETA99` 且模型仍锁定） | `codex exec resume <thread_id> -m <locked_model> --json`（实测找回 turn 1 令牌 `ALPHA42`） |
| **显式模型锁定** | `--model <id>`；实测锁定 `gemini-3.8-flash-low` 与 **3P 独立桶 `claude-opus-5-5-low`**，`init.model` 精确匹配 | `--model <id>`；实测锁定 `claude-sonnet-5-5`，`init.model` 与 `modelUsage` 均为 `claude-sonnet-5-5`，绝不落回 Fable | `-m <slug>`；本机可用模型含 `gpt-6.2-sol`（默认推荐）、`gpt-6.2-astra`、`gpt-6.1-sol` 等 |
| **只读模式强制边界** | `--mode plan --settings '{"toolPermission":"request-review","enableTerminalSandbox":true,"allowNonWorkspaceAccess":false,"permissions":{"deny":["write_file(*)","command(*)","mcp(*)"]}}'`（实测创建文件被硬阻断） | `--tools Read,Glob,Grep --disallowedTools Agent,Task,Write,Edit,Bash --strict-mcp-config --safe-mode --permission-mode dontAsk`（实测 `init.tools=['Glob','Grep','Read']`, `mcp=[]`） | 首轮：`-s read-only --ignore-user-config`；续轮：`-c 'sandbox_mode="read-only"' --ignore-user-config`（首轮与续轮实测均 OS 级拦截写入 `Operation not permitted`） |
| **写入模式边界** | `--mode accept-edits --sandbox --settings '{"toolPermission":"proceed-in-sandbox","enableTerminalSandbox":true,"allowNonWorkspaceAccess":false,"permissions":{"deny":["mcp(*)","command(sudo *)","command(git commit*)","command(git push*)"]}}'`（实测成功写入 worktree） | `--tools Read,Glob,Grep,Edit,Write,Bash --disallowedTools Agent,Task,EnterWorktree,ExitWorktree,CronCreate,ScheduleWakeup --strict-mcp-config --permission-mode acceptEdits` | `-s workspace-write --ignore-user-config` |
| **防嵌套委派（防套娃）** | 在 per-attempt 固定 `$HOME/.gemini/config/hooks.json` 注入 `PreToolUse` Hook，匹配 `invoke_subagent\|define_subagent\|run_workflow\|swarm` 返回 `{"decision":"deny",...}`（**实测成功硬拦截 `invoke_subagent`**） | `--disallowedTools Agent,Task,...` + `--strict-mcp-config` + `AGENT_BROKER_WORKER=1` | `--ignore-user-config`（隔离用户 MCP）+ `AGENT_BROKER_WORKER=1` |
| **macOS `ps eww` 环境标记可见性** | **实测通过**：`ps eww -p <pid>` 完整可见 `AGENT_BROKER_ATTEMPT_ID` | **实测通过**：`ps eww -p <pid>` 完整可见 `AGENT_BROKER_ATTEMPT_ID` | **实测通过**：`ps eww -p <pid>` 完整可见 `AGENT_BROKER_ATTEMPT_ID` |

---

## 2. 阶段 0 发现的关键实现注意事项（直接指导阶段 1 编码）

1. **macOS `ps eww` 与 Apple SIP 二进制行为**：
   - `agy`、`claude`、`codex` 三个用户态 CLI 二进制均在 `ps eww -p <pid>` 中完整保留并可读取 `AGENT_BROKER_ATTEMPT_ID=<attempt_id>`（注意：macOS 上**不可**同时加 `-o pid=,command=`，必须单独调用 `ps eww -p <pid>` 才能输出环境变量，再用 `ps -g <pgid> -o pid=,pgid=,uid=,lstart=,ppid=,comm=` 拿元数据）。
   - Apple SIP 保护的系统二进制（如 `/bin/zsh`、`/bin/sleep`）在 macOS 上会被内核隐藏环境变量；因此 PGID 存活成员识别逻辑须满足：若同 `worker_pgid` 下存在带 `AGENT_BROKER_ATTEMPT_ID` 的 CLI 主进程或用户态子进程，则确认同组存活；若仅剩 `/bin/*` SIP 子进程且无法读 env，按 §3.2 三态规则判为 `unverifiable` 或结合父子链/组长状态谨慎处理（绝不盲目判 `pgid_gone` 提前采集补丁）。
2. **`agy` 命令行参数细节**：
   - `-p` 必须紧接提示词（如 `-p="/usage"` 或 `--print=...`），不可写成 `-p --output-format json "/usage"`（否则会把 `--output-format` 当成提示词）。
   - 空 `HOME` 未登录时 `agy -p="/usage"` 会挂起等待认证，Broker 探针 6s 超时机制必须以进程组强杀收尾，避免残留等待进程。
3. **`claude` 凭据快照须包含两个文件**：
   - 仅复制 `.credentials.json` 可登录但 `claude auth status` 的 `email`/`orgId` 为 `null`；必须同时将对应账号目录的 `.claude.json` 一并纳入隔离目录，才能稳定提取 `email` 与 `orgId` 作为 `account_subject`。
4. **`codex` 身份校验须走 `app-server` 而非 `login status`**：
   - `codex login status` 对损坏的 `auth.json` 仍返回退出码 0；真实身份与额度校验必须通过 `codex app-server --stdio` 的 `account/rateLimits/read`（损坏凭据立即返回 `401 Unauthorized`）。
   - `codex exec resume` 不接受 `-s` 参数，只读续轮须改传 `-c 'sandbox_mode="read-only"'`（已实测生效）。
5. **双主脑自动唤醒实测状态**：
   - **Antigravity（`agy`）端**：已在本机多轮后台 `run_command` 任务中全程实测通过——后台命令结束后系统主动以高优先级消息唤醒主脑并携带完整退出码与输出日志，无需轮询。
   - **Claude Code（Fable）端**：`Bash(run_in_background=true)` 在 Claude Code 原生运行时具备完成通知回调；阶段 1 集成联调时在真实 Claude TUI 会话中再跑一次端到端验收（空闲 / 连续对话 / 取消三场景），并保留 `get_result` MCP 工具作为防漏读兜底。
