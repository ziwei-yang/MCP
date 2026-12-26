> **【已作废】** 本补丁清单及同目录 `sync.patch`、`manual.patch` 已作废，不再套用、不再刷新；上线规则同步改走 `01_shared_headers/rules/sync_rules.sh` 与 T32i 规定的手写段落流程（见 `wip/principle_enforcement/plan.md` T32i）。

# T22 websocket_pb 补丁清单（T29 做，T27 刷新，T31 对着规则仓 `ff5857e` 重新生成）

基线：`websocket_pb` 仓已提交的内容（`HEAD` = `5d18e5335850f1ab28ddc042d105a8bf9fb77181`）。
规则仓：`01_shared_headers` 的 `feat/rule-numbers` 分支，提交 `ff5857e`（有效 177 条，下一个新号 501）。规则以后再改，两份补丁都要对着新的最后一个提交重新生成。
补丁在临时副本上生成，`websocket_pb` 仓里的文件一个字没动。

## sync.patch（跑 `sync_rules.sh` 产生的改动）

- `rules/backbone.md` | 新增 | 同步过来的「一页主线」，本仓原来没有这个文件（36 行）
- `rules/01_collaboration_and_plan.md` | 覆盖 | 同步脚本覆盖写入，文件头带 `AUTO-SYNCED` 标记；改成带编号的新版正文，分「通用」「第 1 部分」「第 2 部分」三节
- `rules/02_execution_and_git.md` | 覆盖 | 同步脚本覆盖写入；改成带编号的新版正文
- `rules/03_safety_principles.md` | 覆盖 | 同步脚本覆盖写入；改成带编号的新版正文
- `rules/writing_and_glossary.md` | 覆盖 | 同步脚本覆盖写入；改成带编号的新版正文
- `rules/rule_dictionary.md` | 覆盖 | 同步脚本覆盖写入；字典条目改成只写规则编号
- `AGENTS.md` | 只改两个同步区块 | `backbone:start/end` 之间的一页主线、`rule-dict:index:start/end` 之间的动作目录；手写的部分一个字没动

这份补丁只给使用者看和核对。上线时不要套它，由 U2 跑 `01_shared_headers/rules/sync_rules.sh` 产生。在另一份全新副本上重跑过一次，结果和这份逐字节一致。

## manual.patch（手写段落的改法，上线时在 U3 套）

- `AGENTS.md` | 改同步后的第 48 行 | 「计划存放与两阶段闭环工作流」这一行里讲审核流程的那一段，改名「多路正反审核」并对齐 P30 口径：审第 1 部分走多路正反审核（有两个或更多可用模型时正向两路各用一个、只有一个可用模型时正向只跑一路、不拿同一个模型跑两路正向，一路反方查原则可与正向共用、有第三个模型优先用第三个，反方不能缺，一路缺席或作废只重跑该路，反方重跑不成或正向一路都没有才停下找使用者，正向剩一路照常判）；审第 2 部分和代码评审一直是两路；何时停下找使用者，审第 2 部分和代码评审分开写；不点名审核模型，写「交子代理评审」。要动目的、方向、逻辑步骤或使用者定的口径的，和作者提的每条异议，都回使用者，别的要停下的情况指到第 472 条。引用第 291、477、472、51、307 条，都在编号记录里核对过，有效。标题、计划存放位置和这一行其余的话没动

## 生效要主会话做的动作

1. 跑同步之前先定 `websocket_pb` 仓里已有的未提交改动怎么办：`rules/01_collaboration_and_plan.md` 有改动。补丁是对着已提交内容生成的；`rules/01_collaboration_and_plan.md` 会被同步脚本整个覆盖掉，工作区里的改动要不要留，由使用者定（U2）。
2. 在规则仓 `main` 上跑一次 `rules/sync_rules.sh`，再跑 `rules/sync_rules.sh --check` 确认通过（U2，一次就同步到两个兄弟仓和 `~/.claude/CLAUDE.md`）。
3. 同步跑完以后，在 `websocket_pb` 仓根目录先 `git apply --check` 再 `git apply` 套 `manual.patch`，套不上就停下；套完再跑一次 `sync_rules.sh --check`（U3）。
4. `websocket_pb` 的提交同样由主会话处理。
