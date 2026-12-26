> **【已作废】** 本补丁清单及同目录 `sync.patch`、`manual.patch` 已作废，不再套用、不再刷新；上线规则同步改走 `01_shared_headers/rules/sync_rules.sh` 与 T32i 规定的手写段落流程（见 `wip/principle_enforcement/plan.md` T32i）。

# T23 宿主全局文件补丁清单（T29 做，T27 刷新，T31 对着规则仓 `ff5857e` 重新生成）

基线：`~/.claude/CLAUDE.md`（md5 `2c9dd6dd34ab4ec748dced1c5465b2ee`）和 `~/.gemini/config/GEMINI.md`（md5 `4fb33ac93a8d430b66be29c664bbee0e`）的现内容。
规则仓：`01_shared_headers` 的 `feat/rule-numbers` 分支，提交 `ff5857e`（有效 177 条，下一个新号 501）。规则以后再改，两份补丁都要对着新的最后一个提交重新生成。
补丁在临时副本上生成，两个原文件都没动。

## sync.patch（跑 `sync_rules.sh` 产生的那一处改动）

- `.claude/CLAUDE.md` | 只改主线区块 | `backbone:start/end` 之间的一页主线换成新版（编号版）；标记行原样保留，区块以外一个字没动（32 行新增、34 行删除）

这份补丁只给使用者看和核对。上线时不要套它，由 U2 跑 `01_shared_headers/rules/sync_rules.sh` 产生。在另一份全新副本上重跑过一次，结果和这份逐字节一致。

## manual.patch（手写段落的改法，使用者看过 diff 以后在 U3 套）

- `.claude/CLAUDE.md` | 改同步后的第 60 行 | 「Plan review first」那条下的第一小条，改名「多路正反审核」并对齐 P30 口径：两个部分都交子代理评审，不点名审核模型；审第 1 部分走多路正反审核（有两个或更多可用模型时正向两路各用一个、只有一个可用模型时正向只跑一路、不拿同一个模型跑两路正向，一路反方查原则可与正向共用、有第三个模型优先用第三个，反方不能缺，一路缺席或作废只重跑该路，反方重跑不成或正向一路都没有才停下找使用者，正向剩一路照常判）；审第 2 部分和代码评审一直是两路；何时停下找使用者，审第 2 部分和代码评审分开写。引用第 291、477、472、51、307 条，都在编号记录里核对过，有效
- `.gemini/config/GEMINI.md` | 改第 19 行 | 同一处，改法一样（这个文件不由同步脚本管，只由这份补丁改）

两处都只动那一行，补丁里只有那一行和前后各三行上下文，没有凭证。

## 生效要主会话做的动作

1. 先把 `manual.patch` 给使用者看，同意了才往下做。
2. 在规则仓 `main` 上跑一次 `rules/sync_rules.sh`（会重写 `~/.claude/CLAUDE.md` 的主线区块），再跑 `rules/sync_rules.sh --check` 确认通过（U2）。
3. 同步跑完以后，在 `$HOME` 底下先 `git apply --check` 再 `git apply` 套 `manual.patch`（补丁里的路径是 `.claude/CLAUDE.md` 和 `.gemini/config/GEMINI.md`），套不上就停下；套完再跑一次 `sync_rules.sh --check`（U3）。
4. 改完以后新开一次会话，让两个宿主读到新的全局文件。
