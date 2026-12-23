# T21 hft_zwy 补丁清单

基线：`hft_zwy` 仓已提交的内容（`HEAD` = `bf06616b4bee7b98805af900b8f0550ca1b48a76`）。补丁在临时副本上生成，`hft_zwy` 仓里的文件一个字没动。

## sync.patch（跑 `sync_rules.sh` 产生的改动）

- `rules/backbone.md` | 新增 | 同步过来的「一页主线」，本仓原来没有这个文件（62 行）
- `rules/01_collaboration_and_plan.md` | 覆盖 | 同步脚本覆盖写入，文件头带 `AUTO-SYNCED` 标记；改成带编号的新版正文
- `rules/02_execution_and_git.md` | 覆盖 | 同上
- `rules/03_safety_principles.md` | 覆盖 | 同上
- `rules/writing_and_glossary.md` | 覆盖 | 同上
- `rules/rule_dictionary.md` | 覆盖 | 同步脚本覆盖写入；字典条目改成只写规则编号
- `AGENTS.md` | 只改两个同步区块 | `backbone:start/end` 之间的一页主线、`rule-dict:index:start/end` 之间的动作目录；手写的部分一个字没动

这份补丁只给使用者看和核对。上线时不要套它，由 U1、U2 在真仓里跑 `01_shared_headers/rules/sync_rules.sh`，跑出来的结果和这份一致（已逐文件比对过）。

## manual.patch（手写段落的改法，上线时在 U3 套）

- `AGENTS.md` | 改同步后的第 74 行 | 「计划存放与两阶段闭环工作流」这一行里和审核流程有关的那一段：两阶段流程和模型顺位改成按「新计划（三路审核）/ 旧办法（两路审核）」两种写法。这一行以外一个字没动。

## 生效要主会话做的动作

1. 跑同步之前先定 `hft_zwy` 仓里已有的未提交改动怎么办：`AGENTS.md` 路由表有一行改过、`rules/01_collaboration_and_plan.md` 有两行改过。补丁是对着已提交内容生成的；`rules/01_collaboration_and_plan.md` 会被同步脚本整个覆盖掉，工作区里那两行改动要不要留，由使用者定（U1、U3）。
2. 在 `hft_zwy` 仓里跑 `01_shared_headers/rules/sync_rules.sh`，再跑 `sync_rules.sh --check` 确认通过。
3. 同步跑完以后再套 `manual.patch`（在 `hft_zwy` 仓根目录 `git apply`）。
4. `hft_zwy` 的 `.git` 只读，提交由主会话经 NUC 处理。
