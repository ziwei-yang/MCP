# 计划评审提速

编号：005

状态：已结案（已合并并推送各仓主分支，Mac 与 NUC 全部同步更新）。

计划：`wip/005_review_speedup/plan.md`

## 背景

隔壁交易系统仓 072 号计划只删旧代码，写代码 26 分钟，评审却跑了 27 轮、约 5.7 小时。需要去掉计划编写、评审与测试中不必要的评审轮次和等待时间。

## 使用者定的 6 条需求

1. 第 2 部分技术细节不强制按步骤拆。拆不拆由写计划的主会话自己估，不要问使用者。
2. 估下来要拆的，各步细节同时送审。哪一步审核收敛就直接做那一步，不用等别的步骤。
3. 第 1 部分过审后又改的：是不是小改动由使用者自己说。使用者说了不用重审，附上使用者原话登记，就不重审；没说的照旧整份重审。AI 不判断、不定义什么算小改动。
4. NUC 上跑测试用 4 到 8 核，不要单核跑。
5. 写计划第 1 部分之前，把涉及的机器现状一次查清。
6. 默认不考虑兼容，除非使用者特别指定。

## 改动范围与审批节点

- **规则库与配套入口**：修改 `01_shared_headers/rules/` 相关条文，并同步更新三仓 `AGENTS.md`、`~/.claude/CLAUDE.md`、计划审核 skill 与规则测试。规则条文改前改后全文交使用者看过再提交。
- **`agent-broker` 程序与文档**：在 `mcp` 仓新增「附使用者原话登记第 1 部分小改动」的命令行入口，补齐边界测试并更新 `PLANNER_GUIDE.md`、`README.md`。程序并入前将对外行为变化逐条交使用者审阅。
- 不经使用者同意不提交到主分支、不合并、不推送。

## 最终提交号（2026-12-29）

- `mcp`：`7b82c9a`（已推送 `origin/master`，含原旧提交 `5edb3cb`）
- `01_shared_headers`：`3be6138`（已推送 `origin/main`）
- `websocket_pb`：`ca5ac65`（已推送 `origin/main`）
- `hft_zwy`：`2b11405`（NUC 隔离克隆以 `ziwei yang <yangziwei@me.com>` 提交并已推送 `origin/main`；已同步更新 Mac `/Users/hft/Proj/hft_zwy` 与 NUC `/home/hft/Proj/hft_zwy` 的 `AGENTS.md` 和 `rules/*.md`，并对齐 Mac `git align` 至 `2b11405`；NUC `/home/hft/Proj/{01_shared_headers,websocket_pb}` 与 `/home/hft/hft_run/src/{01_shared_headers,websocket_pb,hft_zwy}` 已快进至远端最新主干）
- `/Users/hft/.claude/CLAUDE.md`：已更新手写段并同步 `backbone`
- 本机默认 `sync_rules.sh --check` 已无漂移通过
