# T23 宿主全局文件补丁清单

基线：`~/.claude/CLAUDE.md`（md5 `2c9dd6dd34ab4ec748dced1c5465b2ee`）和 `~/.gemini/config/GEMINI.md`（md5 `4fb33ac93a8d430b66be29c664bbee0e`）的现内容。两个原文件都没动。

## sync.patch（跑 `sync_rules.sh` 产生的那一处改动）

- `.claude/CLAUDE.md` | 只改主线区块 | `backbone:start/end` 之间的一页主线换成新版（编号版）；标记行原样保留，区块以外一个字没动（58 行新增、34 行删除）

这份补丁只给使用者看和核对。上线时不要套它，由 U1、U2 在真机上跑 `01_shared_headers/rules/sync_rules.sh`，脚本会重写 `~/.claude/CLAUDE.md` 的主线区块，结果和这份一致（已逐字节比对过）。

## manual.patch（手写段落的改法，上线时在 U3 套）

- `.claude/CLAUDE.md` | 改同步后的第 86 行 | 「Plan review first」那条下的第 5 小条：原来只写「auto dual-review: Codex + MiniMax-M4, fallback Opus / Neon」，改成按「新计划（三路审核）/ 旧办法（两路审核）」两种写法，并写明三路用三个不同的模型、由 `agent-broker` 定、缺任何一路都不算通过
- `.gemini/config/GEMINI.md` | 改第 19 行 | 同一处改法（这个文件不由同步脚本管，只由这份补丁改）

两处都只动那一行，补丁里只有那一行和前后各三行上下文，没有别的内容，也没有凭证。

## 生效要主会话做的动作

1. 在真机上跑 `01_shared_headers/rules/sync_rules.sh`（会重写 `~/.claude/CLAUDE.md` 的主线区块），再跑 `sync_rules.sh --check` 确认通过。
2. 同步跑完以后套 `manual.patch`：在 `$HOME` 底下 `git apply`（补丁里的路径是 `.claude/CLAUDE.md` 和 `.gemini/config/GEMINI.md`）。
3. `~/.gemini/config/GEMINI.md` 不受同步脚本管，只有 `manual.patch` 会改它，别漏掉。
4. 改完以后新开一次会话，让两个宿主读到新的全局文件。
