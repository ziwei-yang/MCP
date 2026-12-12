<!-- rule-dict:sources files="01_collaboration_and_plan.md,02_execution_and_git.md,03_safety_principles.md,writing_and_glossary.md" extra="../../hft_zwy/doc/05_design_principles.md" -->
# 规则字典：按“现在要做什么动作”查该守的条款

用法：动手前先在动作目录里找到对应动作，再读下面同 id 的条目。条目里的加粗字是原文条款小标题，一字不改照抄；全文在条目标明的文件里，按小标题或「」里的原文片段搜索。规则正文只在 `01_shared_headers/rules/` 和 `../hft_zwy/doc/05_design_principles.md` 维护，本字典不另写说法。

<!-- rule-dict:index:start -->
### 动作目录（动手前按动作查 `rules/rule_dictionary.md` 同 id 条目）
- 提方案、写计划（含小改）`plan_request`：**只问意见就不动手**、**禁虚构假设（无出处即假设，先核实再决策）**
- 改代码或脚本（哪怕一行）`edit_code`：**先写 `failing test` 再修复**、**禁止筛选或躲避合法输入让测试变绿**
- 修 bug、排障 `debug`：**先验证机制再断言**、**先追漏洞根因，写不出才准谈弥补**
- 写测试、跑测试 `write_test`：**纯函数可模拟就造输入测**、**接口两侧拆开测**
- 派 subagent `dispatch`：**Brief 自包含**、**删除命令红线（subagent brief 必逐字复述）**
- 送评审、读评审 `review`：**P0/P1 举证红线（无生产触发链条一律拒收）**、**收敛标准与轮次上限**
- 找使用者拍板 `ask_user`：**找使用者拍板只给逻辑步骤 A/B，发前自查抽象层**、**不摆假选择**
- 交活、报进度、说做完了 `deliver`：**要求都做了吗？**、**有没有多做？**、**实现了有没有偏差？**
- 写给人看的文字 `writing`：**严禁为了省字自己生造两三字缩写怪词**、**只写现状，不留过时记录**
- Git 提交、推送 `git_commit`：**并入 `main` 与正式提交必先获批**、**禁止署名行**
- 删除、清理 `delete`：**删除命令红线（subagent brief 必逐字复述）**
- 碰主机、进程、生产线、`sudo`、密钥 `host_safety`：**绝不擅动生产线**、**绝不自行使用 sudo**、**监视后台只按 PID**
- 压缩之后、接手会话 `compact_resume`：**防上下文压缩失忆**
- 被使用者指出问题 `user_correction`：**被指出结构/原则问题时先查文档，绝不只回「收到」**
<!-- rule-dict:index:end -->

## 动作条目

<!-- rule-dict:entry id="plan_request" triggers="" roles="planner" block_first="false" attach_tldr="false" -->
### 接到新需求、准备提方案或写计划（包括“只是小改”）
什么时候算：使用者提出新需求、问题或想法，准备给方向、方案、步骤，或在 `wip/`、`issues/` 写计划；凡涉及代码或行为改动，小改也算。
`rules/01_collaboration_and_plan.md`：
- **只问意见就不动手**
- **先读总设计原则 + 扫模块设计文档**
- **禁虚构假设（无出处即假设，先核实再决策）**
- **先看决定价值再加活**
- **紧盯目标，不造新问题补旧问题**
- **阶段一：与使用者定案「目的与方向 -> 逻辑步骤 + 原则快照」（不拉 Codex）**
- **阶段二：规划执行技术细节并拉 Codex 评审**
- **重新定案后再次循环**
- **已批准的工作一路做到底**
- **两段式计划（所有计划一律遵守，不混排，与两阶段工作流一一对应）**：**第 1 部分「目的 / 方向 / 逻辑步骤 + 原则快照」**、**第 2 部分「执行技术细节」**（**读改分离**、**按独立可验收交付切步 + 交接自检**、**控住单轮内吞吐**）、**固定最后一步**
- **计划全文按工作流程把大方向和每一步讲透**
- **禁止放进工具私有目录**
- **手工操作自动化边界**
- **专项计划与图表细则**
`rules/writing_and_glossary.md`：**口径复述**、**文档类计划**、**运维类计划**、**实盘相关计划**
设计原则：`../hft_zwy/doc/05_design_principles.md`（「G. 怎么做事」）。
<!-- rule-dict:entry:end -->

<!-- rule-dict:entry id="edit_code" triggers="edit_code" roles="implement,test" block_first="true" attach_tldr="true" -->
### 准备改代码或脚本（任何语言，哪怕一行）
什么时候算：改任何代码、脚本或配置文件（`.py`、`.sh`、C++、`.toml`/`.yaml`/`.json` 等），包括 `wip/` 里的脚本；只改一个数字也算。写 `.md` 笔记和计划不算。
`rules/02_execution_and_git.md`：
- **先写 `failing test` 再修复**（「任何行为改动先写计划，失败测试先于修复落地」）
- **纯函数可模拟就造输入测**（「边角情况直接造输入密集测试」）
- **禁止筛选或躲避合法输入让测试变绿**
- **照伪代码实现后逐行核对**
- **不因环境限制悄悄削弱设计**
`rules/01_collaboration_and_plan.md`：
- **默认不加锁（加锁必须进计划第 1 部分并经人工审核）**
- **加兼容性前先停下问人**
- **拒收/跳过必须最小粒度，禁止一刀切连坐无关数据**
- **只写现状，不留过时记录**（代码注释也算）
本仓 `AGENTS.md`：改既有文件前看审批范围（`hft_zwy` 关键词：`既有代码冻结`）。
设计原则：`../hft_zwy/doc/05_design_principles.md`（本条贴出时附开头摘要表）。
<!-- rule-dict:entry:end -->

<!-- rule-dict:entry id="debug" triggers="" roles="explore" block_first="false" attach_tldr="false" -->
### 修 bug、排障、查根因
什么时候算：出现失败、报错或预期外现象，准备查原因、下根因结论或提修复方案；返修子代理结果也算。
`rules/02_execution_and_git.md`：
- **先写 `failing test` 再修复**（「没有日志/调试证据加能在未改动代码上精确复现失败的测试，就不下根因结论」）
- **绝不用 `git stash` 查旧状**（「用 `git diff HEAD` / `git show HEAD:<file>`」）
- **并行任务各自隔离**
`rules/01_collaboration_and_plan.md`：
- **先验证机制再断言**
- **禁虚构假设（无出处即假设，先核实再决策）**
- **先追漏洞根因，写不出才准谈弥补**
- **找到项目本身的设计原则，时时刻刻遵守（禁返修空转）**（关键词：禁止继续机械续派空转）
- **不按模块归属划界**
`rules/03_safety_principles.md`：**避免僵尸死等**、**不轻信工具/平台返回的任务完成通知**
设计原则：`../hft_zwy/doc/05_design_principles.md`（「F. 运行与安全」：时序竞态、只守约定前提）。
<!-- rule-dict:entry:end -->

<!-- rule-dict:entry id="write_test" triggers="" roles="implement,test" block_first="false" attach_tldr="false" -->
### 写测试、跑测试
什么时候算：新增或修改测试、设计测试用例、跑编译或回归、判断测试过没过。
`rules/02_execution_and_git.md`：
- **先写 `failing test` 再修复**
- **纯函数可模拟就造输入测**（「测试通过但没真正验到那条要求不算通过」）
- **禁止筛选或躲避合法输入让测试变绿**
- **每个评审决定配测试钉住**
- **接口两侧拆开测**
- **不因环境限制悄悄削弱设计**
- **并行任务各自隔离**（「测试用独立共享内存、锁与日志环」）
- **测试中途产物直接清理**
- **Shell 命令朴素原则**（「不在编译或测试仍于后台运行时结束汇报」）
`rules/01_collaboration_and_plan.md`：**拒收/跳过必须最小粒度，禁止一刀切连坐无关数据**（「禁止把偷懒的粗粒度守卫直接写死成单测预期」）
`rules/03_safety_principles.md`：**大任务加内存上限与礼让**
设计原则：`../hft_zwy/doc/05_design_principles.md`（「C. 测试」）。
<!-- rule-dict:entry:end -->

<!-- rule-dict:entry id="dispatch" triggers="dispatch_subagent" roles="" block_first="true" attach_tldr="false" -->
### 准备派 subagent（`create_task` / `reply_task`）
什么时候算：主对话要通过 `agent-broker` 新建或续一个子代理任务。子代理自己不再派子代理。
`rules/02_execution_and_git.md`：
- **派活边界（4 类适用场景，均免 Codex 审计划）**：**只读研究、取证与验证**、**隔离环境定位根因**、**主计划拆出的实现/测试子任务**、**机械性批量活**
- **直接派活、不操心额度与容量**
- **Brief 自包含**（关键词：本计划原则快照、硬规则、交付物）
- **删除命令红线（subagent brief 必逐字复述）**（brief 里逐字抄 `rules/02_execution_and_git.md` 三、里的两条原文）
- **分步派活、步末自评与上下文换新**：**按计划分步推进，读改分离**、**派前敲定边界**、**子代理步末自评、主动交棒**、**主会话按回报轻决策**
- **并行任务各自隔离**
- **子代理任务结束即销毁整个隔离环境**
`rules/01_collaboration_and_plan.md`：**找到项目本身的设计原则，时时刻刻遵守（禁返修空转）**（返修连续 3 轮没过先停派、对照设计原则）
设计原则：`../hft_zwy/doc/05_design_principles.md`（「H. 子代理做事的规则」）。
<!-- rule-dict:entry:end -->

<!-- rule-dict:entry id="review" triggers="" roles="review,code_review,plan_review" block_first="false" attach_tldr="false" -->
### 送评审、读评审结果
什么时候算：把计划第 2 部分或代码送 `review` 池评审，拿到评审报告准备处理，或决定要不要跑下一轮。
`rules/02_execution_and_git.md`：
- **评审执行细则（仅用于主会话阶段二及必要时的代码评审，整体流程见 `rules/01`）**
- **评审模型顺位与双路并行**
- **送审与按原则快照审查（增改原则须落回使用场景并回第 1 部分由人审定）**
- **问题分级**：**P0（结构性问题）**、**P1（重要问题）**、**P2（次要问题）**
- **P0/P1 举证红线（无生产触发链条一律拒收）**
- **收敛标准与轮次上限**
- **评审记录格式（写在计划末尾）**
`rules/01_collaboration_and_plan.md`：
- **收敛直行 / 无法收敛交使用者拍板**：**收敛（0 个 P0 且 0 个 P1）**、**无法收敛（跑完多轮如常规 3 轮或大型 6 轮仍未达成共识，或确信改技术绕不开、涉及目的/方向/逻辑步骤/原则快照增补冲突）**
- **靠代码审查不是残留风险**
评审准绳：计划第 1 部分逻辑步骤和末尾「本计划原则快照」，加 `../hft_zwy/doc/05_design_principles.md`。
<!-- rule-dict:entry:end -->

<!-- rule-dict:entry id="ask_user" triggers="" roles="planner" block_first="false" attach_tldr="false" -->
### 找使用者拍板、向使用者提选项
什么时候算：要请使用者在两个以上做法里选一个，或评审没收敛要交使用者决定。
`rules/01_collaboration_and_plan.md`：
- **找使用者拍板只给逻辑步骤 A/B，发前自查抽象层**
- **不摆假选择**
- **禁虚构假设（无出处即假设，先核实再决策）**（还有未验证假设就先派 `explore` 核实，不出选项）
- **加兼容性前先停下问人**
- **先看决定价值再加活**
- **计划全文按工作流程把大方向和每一步讲透**
- **收敛直行 / 无法收敛交使用者拍板**
设计原则：`../hft_zwy/doc/05_design_principles.md`（「G. 怎么做事」：决定权分层）。
<!-- rule-dict:entry:end -->

<!-- rule-dict:entry id="deliver" triggers="stop_after_edit" roles="implement,test" block_first="false" attach_tldr="false" -->
### 准备交活、汇报进度、说“做完了”
什么时候算：这一轮改过代码或验收过子代理结果、准备结束回复；或准备向使用者报完成、报进度。
`rules/02_execution_and_git.md`（「二、交活前三问自检循环（强制）」：对照原始需求查看代码、测试输出与磁盘文件，不凭记忆，循环到完整一轮零发现）：
- **要求都做了吗？**
- **有没有多做？**
- **实现了有没有偏差？**
- 同一节：交活附自检记录；对外行为变化单列清单交使用者逐条审
- **Shell 命令朴素原则**（「不在编译或测试仍于后台运行时结束汇报」）
- **子代理任务结束即销毁整个隔离环境**（验收完、汇报完成之前）
- **测试中途产物直接清理**
`rules/01_collaboration_and_plan.md`：
- **进度汇报与并行进度图必先翻上一张（一环串一环防遗漏）**
- **结论先行与省 Token**
- **先验证机制再断言**
`rules/03_safety_principles.md`：**不轻信工具/平台返回的任务完成通知**
<!-- rule-dict:entry:end -->

<!-- rule-dict:entry id="writing" triggers="stop_after_edit" roles="planner" block_first="false" attach_tldr="false" -->
### 写给人看的任何文字（回复、计划、文档、进度图）
什么时候算：写使用者会读的任何内容，包括回复、进度汇报、计划、`doc/`、README、代码注释、进度图。
`rules/01_collaboration_and_plan.md`（三、语言与表达纪律）：
- **说人话（禁止自造词与生硬翻译，覆盖每一句回复、进度汇报、进度图、计划与文档）**：**严禁为了省字自己生造两三字缩写怪词**、**代码与系统术语一律保留英文原文，绝不硬翻中文**、**严禁使用平时口头不说的生僻/装腔词**
- **简中叙述、coding 术语一律保留英文原文**
- **问机制讲平实逻辑**、**结论先行与省 Token**
- **只写现状，不留过时记录**、**README 只增不擅改**
`rules/writing_and_glossary.md`：
- **禁止硬翻的 coding / 测试 / 系统术语（一律直接用英文原文，不要生硬直译）**
- **禁止使用的生造缩写与怪词（一律换大白话，绝不为了省字自造让人猜的两三字词）**
- **已定业务词替换表**、**保留既有用语（可用中文）**
- **原理/结构示意图**
- **并行任务进度图（兼顾手机阅读，多任务大工作开工与重大节点后整张重画；派给 subagent 的任务不画）**：**重绘前必先翻上一张图（一环串一环）**、**不用代码块画宽 ASCII 树、禁横向多列分栏、禁拿大段空格向右对齐依赖**、**固定 4 个状态图标（基础 UTF-8，禁用彩色 emoji 与 `FE0F` 变体符）**、**固定版式**：**顶行**、**置顶区**、**主体分节**、**时间与依赖**、**底部**
<!-- rule-dict:entry:end -->

<!-- rule-dict:entry id="git_commit" triggers="git_commit_push" roles="" block_first="true" attach_tldr="false" -->
### Git 提交、推送、并入 `main`
什么时候算：要跑 `git commit`、`git push`、merge、amend、rebase，或在生产仓库 `git pull`。
`rules/02_execution_and_git.md`（五、Git 提交纪律）：
- **并入 `main` 与正式提交必先获批**（「申请提交时每个文件列一行（路径 / 是什么 / 改了什么）」）
- **两项免审批例外**（只有这两种情况可以不问直接提交）
- **禁止署名行**（提交信息绝不写 `Co-Authored-By`）
- **绝不用 `git stash` 查旧状**
- **并行任务各自隔离**（「同树多会话时别人改同批文件前先提交自己改动，不拆分别人半成品 hunk」）
`rules/01_collaboration_and_plan.md`：**已批准的工作一路做到底**（需要 commit 或并入 `main` 授权时停下问）
Mac 上的 `hft_zwy`：本地 `.git` 只读，见该仓 `AGENTS.md`（关键词：`Mac 镜像红线`）。
<!-- rule-dict:entry:end -->

<!-- rule-dict:entry id="delete" triggers="" roles="implement,test" block_first="false" attach_tldr="false" -->
### 删除文件、清理目录
什么时候算：要跑 `rm`、`rm -rf`、`find -delete`、`git clean`（包括写进脚本里的），或清理测试产物、worktree、临时分支。
`rules/02_execution_and_git.md`（三、隔离工作区与删除红线）：
- **删除命令红线（subagent brief 必逐字复述）**：「每条 `rm` / `rm -rf` / `find -delete` / `git clean`（含脚本内）必须以一眼能认出目标目录的字面绝对路径前缀开头，前缀里绝不出现变量、`~`、通配符或命令替换（变量只放前缀之后）。」「删除前先 `ls` 确切目标；绝不放进 `bash -c`、shell 函数或循环里；优先采用无需临时文件的设计。」
- **测试中途产物直接清理**（「不在任何生产线 + 不是备份 + 本测试线自己产生」）
- **子代理任务结束即销毁整个隔离环境**（关键词：`worktree_action(apply/discard)`）
`rules/03_safety_principles.md`：**绝不擅动生产线**（关键词：线上 shm ring）
<!-- rule-dict:entry:end -->

<!-- rule-dict:entry id="host_safety" triggers="" roles="explore" block_first="false" attach_tldr="false" -->
### 碰主机、进程、生产线、`sudo`、密钥
什么时候算：要在 NUC 或生产机上操作，起停或监视进程、systemd unit，用 `sudo`，绑核、碰 hugepages 或网卡，碰交易所 API key 或其他凭证。
`rules/03_safety_principles.md`：
- **绝不擅动生产线**
- **绝不手工绑卡 / 设 hugepages**
- **网络路由隔离**
- **CPU 核位唯一真源与隔离热核保护**
- **大任务加内存上限与礼让**
- **绝不自行使用 sudo**、**无免密 sudo 主机**、**有免密 sudo 主机**
- **监视后台只按 PID**（绝不用 `pgrep -f` / `pkill -f`）
- **停 systemd 任务只按确切 unit 名**
- **避免僵尸死等**
- **不轻信工具/平台返回的任务完成通知**
- **信任边界与交易所 API 密钥隔离**
`rules/02_execution_and_git.md`：**不因环境限制悄悄削弱设计**（「经授权去目标机跑」）、**Shell 命令朴素原则**（「远端跑脚本先写成文件再 `scp` 过去单独执行」）
`rules/01_collaboration_and_plan.md`：**禁止写入任何 AI 工具私有记忆**（「非 git 机密只放本机 `~/.config/hft/`」）
机器与核位现状：`01_shared_headers/deploy/machines/`、`01_shared_headers/hft_config.toml`。
<!-- rule-dict:entry:end -->

<!-- rule-dict:entry id="compact_resume" triggers="compact_resume" roles="" block_first="false" attach_tldr="false" -->
### 压缩之后、接手会话
什么时候算：上下文刚被压缩，或接手之前的会话，准备继续设计、编码或汇报。
`rules/01_collaboration_and_plan.md`：
- **防上下文压缩失忆**（先重读当前计划第 1 部分末尾的「本计划原则快照」）
- **进度汇报与并行进度图必先翻上一张（一环串一环防遗漏）**（翻 `transcript.jsonl` 或 `wip/HANDOFF.md` 里最近一次）
- **禁止写入任何 AI 工具私有记忆**（跨会话进度只在各仓 `wip/HANDOFF.md`）
- **禁虚构假设（无出处即假设，先核实再决策）**（「写不出出处的，一律视为未验证假设」）
- **已批准的工作一路做到底**
`rules/writing_and_glossary.md`：**重绘前必先翻上一张图（一环串一环）**
然后按手上正要做的动作，回动作目录查对应条目。
<!-- rule-dict:entry:end -->

<!-- rule-dict:entry id="user_correction" triggers="" roles="" block_first="false" attach_tldr="false" -->
### 被使用者指出问题或纠正
什么时候算：使用者指出设计、结构、原则或做法有问题，或说“不对”“又忘了”。
`rules/01_collaboration_and_plan.md`：
- **被指出结构/原则问题时先查文档，绝不只回「收到」**（「拿设计文档把整份方案从头全量复查一遍」）
- **找到项目本身的设计原则，时时刻刻遵守（禁返修空转）**
- **先追漏洞根因，写不出才准谈弥补**
- **紧盯目标，不造新问题补旧问题**
- **SSOT（单一维护点）**
- **禁止写入任何 AI 工具私有记忆**（新的做事原则提案进 `01_shared_headers/rules/`）
`rules/02_execution_and_git.md`：**每个评审决定配测试钉住**（使用者拍板的行为先加测试固定）
设计原则：`../hft_zwy/doc/05_design_principles.md` 全文，加目标模块的 `doc/`。
<!-- rule-dict:entry:end -->

## 未归属条款

<!-- rule-dict:unmapped:start -->
<!-- rule-dict:unmapped:end -->

## 配置

<!-- rule-dict:config:start -->
```json
{
  "version": 1,
  "fresh_calls": 50,
  "notes": {
    "block": "这类动作在最近一段工具调用里第一次出现，先退回一次。请对照下面的字典条目逐条确认已经照做，然后原样重试即可通过。",
    "stop": "这一轮改过代码或验收过子代理结果。结束前请按下面的条目做一轮交活自查，把自检记录写进回复，再结束。",
    "danger": "这条命令违反了下面条目里的红线，已拒绝。请按条目改写成合规的命令再执行，不要原样重试。"
  },
  "edit_code": {
    "code_exts": [".py",".sh",".bash",".zsh",".c",".cc",".cpp",".cxx",".h",".hh",".hpp",".hxx",".ipp",".rs",".go",".js",".mjs",".cjs",".ts",".tsx",".pl",".rb",".lua",".sql",".cmake",".mk",".ipynb",".service"],
    "code_names": ["Makefile","GNUmakefile","CMakeLists.txt","Dockerfile"],
    "config_exts": [".toml",".yaml",".yml",".ini",".cfg",".conf",".json"],
    "draft_dirs": ["wip","issues"]
  },
  "wrappers": {"sudo":["-u","-g","-C","-D"],"env":["-u"],"nice":["-n"],"nohup":[],"time":[],"command":[]},
  "command_triggers": [
    {"trigger":"git_commit_push","program":["git"],"subcommand":["commit","push"],"opts_with_value":["-C","-c","--git-dir","--work-tree"]}
  ],
  "deny": [
    {"id":"git_stash","entry":"debug","program":["git"],"subcommand":["stash"],"opts_with_value":["-C","-c","--git-dir","--work-tree"]},
    {"id":"kill_by_cmdline","entry":"host_safety","program":["pkill","pgrep"],"short_flag":"f","long_flags":["--full"]},
    {"id":"rm_literal_abs","entry":"delete","program":["rm"],"operands_must_match":"^/(?!\\.\\.(?:/|$))[^/$`~*?\\[{]+(/|$)"},
    {"id":"co_authored_by","entry":"git_commit","program":["git"],"subcommand":["commit"],"opts_with_value":["-C","-c","--git-dir","--work-tree"],"arg_line_regex":"(?i)^\\s*co-authored-by:\\s*\\S"}
  ]
}
```
<!-- rule-dict:config:end -->
