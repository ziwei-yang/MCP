# 规则字典：让主对话和子代理在动手前自动查到该守的原则

## 第 1 部分：目的、方向与逻辑步骤

### 目的（使用者已确认）

主对话（AGY、Claude Code）和 `agent-broker` 派出的所有子代理，在长会话、多次上下文压缩之后，或者碰到“只改几行的小脚本”时，仍然能在做每一类动作之前想到并查到这类动作该守的全部原则。覆盖五个规则家族：架构设计原则、协作与计划、实现测试交活与 Git、运维进程与密钥安全、说人话的表达规范。

### 方向（使用者已确认）与本计划的具体取舍

大方向不变：建一本**按“现在要做什么动作”反查的规则字典**，再配一套**到了关键动作节点自动把对应那一条送到模型眼前**的机制；规则正文仍只在 `01_shared_headers/rules/` 和人类文档 `doc/` 维护。下面是把这个方向具体化时做的取舍：

| 要定的事 | 选定做法 | 没选的做法和理由 |
|---|---|---|
| 字典按什么排 | **按动作排**（“准备改代码或脚本”“准备派 subagent”“准备交活汇报”……），每个动作一条 | 不按规则文件排（给四个规则文件各补一段 `TL;DR`）：现有提醒卡上限 1,800 字节，光设计原则的 `TL;DR` 就占了约 1,500 字节，再加四段只会被截掉；而且按文件排还是要模型自己想“这件事归哪个文件”，正是现在失效的地方 |
| 字典里写什么 | 每条只写四样：什么时候算这个动作、必守条款（**只抄原文自己的加粗小标题**）、去哪查全文（文件 + 关键词）、哪些 subagent 角色开场要带这一条 | 不另写一套精简说法：那等于多了一份要维护的规则正文，迟早和原文对不上 |
| 分几层 | **两层**：常驻的“动作目录”（约 2 KB，只有动作名、每个动作最要命的两三条、查字典的入口）+ 字典文件里的完整条目（每条几百字，到节点才贴） | 不把完整字典整份常驻：估算完整字典约 5～6 KB，加进 `hft_zwy/AGENTS.md`（现 7,914 字节）会超过 `agent-broker` 给子代理整份附上 `AGENTS.md` 的上限（12,288 字节），一超子代理反而只能看到标题 |
| 什么时候贴 | **按动作节点贴**：改代码或脚本前、派 subagent 前、交活汇报前、压缩恢复后、跑危险命令前 | 不再“每 8 次调用贴同一张固定卡”：一个 2,059 次调用的会话要贴约 257 张一模一样的卡（最多约 460 KB），既看麻木又和手上的事无关 |
| 怎么不看麻木 | 每个条目有一个**保鲜期**（贴过之后的若干次调用内，同一动作再出现不重复贴；过期或压缩之后再碰到这个动作才重新贴） | 不做“每次动作都贴”：同一轮里连改十个文件会贴十遍 |
| hook 里放不放规则文字 | **不放**。hook 只认“这是哪类动作”，然后去字典取那一条原样贴出；字典不存在的仓库保持安静 | 不把条款写进 hook 代码或配置：违反单一维护点，也违反上一期提醒机制已定的“不为任何特定仓库写特殊逻辑” |

### 本轮核实到的事实（都是这一轮亲自读文件或跑只读检查得到的）

1. **规则正文量**：四个规则文件加设计原则共约 2.7 万字（按字节约 63 KB）。出处：对五个文件数字数。
2. **现有提醒只认得带 `TL;DR` 或 `principle-card` 标记的文档**，四个规则文件都没有这两种标记，所以每次只贴出设计原则那一段。出处：`principles.py` 的摘取逻辑 + 对四个文件的检索。
3. **现有提醒只按次数触发，不看模型正要做什么**：AGY 是每次调用模型前数一次，Claude Code 是每次工具用完数一次，数到 8 就贴同一张卡。出处：`principle_hook.py`。
4. **长会话几乎都在 AGY**：计数文件里有 11 个会话，10 个是 AGY（调用次数 2,059、1,095、1,043、972……），Claude Code 只有 1 个且只有 4 次。出处：`~/.cache/agent-broker-hooks/state.json`。
5. **AGY 没有“压缩完成”这个事件**，可用的事件只有会话开始、工具执行前、工具执行后、调用模型前、调用模型后、结束时这六种。出处：AGY 自带的 `hooks.md`。
6. **AGY 在“工具执行前”这个节点只能回答放行、拒绝或问人**，文档列出的输出里没有“放行并附带一段提醒”；能往模型眼前贴文字的是“调用模型前”这个节点；“结束时”可以让模型多跑一轮并附一段话，且带有防止反复要求的标记。出处：同上。
7. **子代理开场只拿到规则文件的名字，没有正文**：`agent-broker` 给子代理整份附上 `AGENTS.md`（不超过 12,288 字节时）和最多 1,600 字节的 `TL;DR`，四个规则文件只列路径。出处：`rules.py`。
8. **`hft_zwy` 里脚本和 C++ 几乎一样多**：受版本管理的 `.py` 107 个、`.sh` 63 个，`.hpp` + `.cpp` 196 个。出处：对该仓文件清单按后缀计数。所以“改脚本”是日常主线动作，不是边角情况。
9. **三个仓的 `AGENTS.md` 里已经有一张“按任务路由表”**，但它只指到整个规则文件（单个最大约 21 KB），没有指到具体条款。出处：三个 `AGENTS.md`。字典相当于把这张表细化到条款一级。
10. **`hft_zwy/rules/` 现在和唯一维护点对不上**：同步脚本的检查模式报四个文件全部有差异（`websocket_pb` 是一致的）；唯一维护点里四个文件自身也有未提交的修改。出处：本轮跑同步脚本的只检查模式 + 两个仓的 `git status`。字典是靠同步送到各仓的，这个问题不解决，`hft_zwy` 查到的会是旧正文。
11. **`mcp` 仓库（`agent-broker` 自己的代码）根目录没有 `AGENTS.md`，也没有 `rules/`**，所以在这个仓里干活时现有提醒完全不出声，派出的子代理也拿不到任何仓库规则。出处：列目录。
12. **`agent-broker` 拉起的 Claude 子代理用的是任务专属的 `HOME`**（本会话亲见），主对话配置的 hook 对它不生效；它只能靠开场那段规则。

### S0 真机核实结果（已完成，均为本机实测证据）

| 核实项 | 实测结论 | 证据出处 |
|---|---|---|
| Claude Code `PreToolUse` 输入与拒绝格式 | stdin 含 `session_id`、`tool_name`、`tool_input`、`hook_event_name`、`cwd`、`transcript_path`；拒绝并附理由 = exit 0 输出 `{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"…"}}`（已在 `claude_block_native_agent.sh` 实跑生效） | `~/.local/share/claude/versions/2.1.341` 文档段；`hooks/claude_block_native_agent.sh:9`；`~/.claude/settings.json:88-92` |
| Claude Code `Stop` 与防循环 | stdin 含 `stop_hook_active`、`session_id`、`cwd`；要求自查一轮 = 输出 `{"decision":"block","reason":"…"}`；`stop_hook_active == true` 时必须直接放行不输出 block | 同上（内建 `CLAUDE_CODE_STOP_HOOK_BLOCK_CAP` 上限） |
| AGY `PreToolUse` 输入与拒绝格式 | stdin 含 `toolCall: {id, name, args}`、`stepIdx`、`conversationId`、`workspacePaths`、`cwd`；拒绝并附理由 = exit 0 输出 `{"decision":"deny","reason":"…"}`（strict protojson，无放行附文字字段）。`args` 字段值须同时兼容纯字符串和 JSON 转义字符串 | `agy-customizations/docs/hooks.md:164-227, 476-477`；`hooks/agy_block_native_subagent.sh:9`；实机 `transcript.jsonl` |
| AGY `Stop` 与防循环 | stdin 含 `continuationActive`、`executionNum`、`terminationReason`、`conversationId`、`cwd`；要求自查一轮 = 输出 `{"decision":"continue","reason":"…"}`；`continuationActive == true` 或 `terminationReason != "NO_TOOL_CALL"` 时必须返回 `{}` | `agy-customizations/docs/hooks.md:425-467` |
| AGY 压缩后 `AGENTS.md` 是否常驻 | 是：AGY 将 `AGENTS.md` 归入 always-on rules（位于对话历史之外）；实机压缩会话 `342e059e` 压缩前后输入 token 对比印证系统提示与规则在压缩后仍完整重发 | `agy-customizations/docs/rules.md:12-15, 36-42`；`brain/342e059e…/transcript_full.jsonl:2,406,407` |
| 两客户端精确工具名与参数键 | **Claude Code**：`Edit`/`Write`/`MultiEdit` → `file_path`，`NotebookEdit` → `notebook_path`，`Bash` → `command`，`mcp__agent-broker__create_task` / `reply_task`。<br>**AGY**：`edit_file`/`write_file` → `Path`，`run_command` → `CommandLine`，`call_mcp_tool` → `ServerName == "agent-broker"` + `ToolName in ("create_task", "reply_task")` | 两客户端实机 `transcript` 与 `.claude/projects/` 日志 |
| `hft_zwy/rules/` 与维护点差异原因 | Mac 本机 `01_shared_headers` 落后 `origin/main` 20 个 commit（最新规则 `1e218d4` 含说人话与 DPDK setcap 均在 `origin/main`），`websocket_pb` 已同步至 `455a873`，`hft_zwy` `origin/main` 停留在较旧的 `650327a`（且 Mac 上是 `nucsync` 镜像）。S1 须以 `01_shared_headers` 的 `origin/main` 为准读取最新规则正文，S2 经 `origin/main` 与 NUC 正本对齐 | `git log origin/main -- rules/` 三仓比对 |

### 做成之后怎么运作

**一、字典本身。** 在唯一维护点新增一个字典文件，随同步脚本送到各兄弟仓。动作清单初稿如下（最终清单和每条内容在 S1 出全文草稿后由你逐条审）：

| 动作（什么时候算） | 主要拉出的条款（举例，全部用原文的加粗小标题） | 正文在哪 |
|---|---|---|
| 接到新需求、准备提方案或写计划（包括“只是小改”） | 两阶段工作流、先读总设计原则并扫模块文档、禁虚构假设、只问意见就不动手、计划第 1 部分写法与原则快照、计划不放工具私有目录 | `rules/01` + 设计原则 `TL;DR` |
| 准备改代码或脚本（任何语言，哪怕一行） | 行为改动先写计划、先写 `failing test` 再修复、修一处把整类边界测全、禁止躲避合法输入、默认不加锁、拒收必须最小粒度、加兼容性前先停下问人、各仓的既有代码冻结 | `rules/01`、`rules/02`、设计原则、本仓 `AGENTS.md` |
| 修 bug、排障 | 先有证据再下根因结论、先追漏洞根因写不出才准谈弥补、连续 3 轮没过就停下对照设计原则、不按模块归属划界、不用 `git stash` 查旧状态 | `rules/01`、`rules/02` |
| 写测试、跑测试 | 纯函数可模拟就造输入测、接口两侧拆开测、不因环境限制悄悄削弱设计、每个评审决定配测试、并行任务各自隔离 | `rules/02`、设计原则“测试” |
| 准备派 subagent | 四类派活场景、brief 自包含（附原则快照、逐字复述删除红线、交付物）、分步派活读改分离、直接派不操心额度、验收后立即销毁隔离环境 | `rules/02` |
| 送评审、读评审结果 | 按原则快照审、P0/P1 必须举出生产触发过程、轮次上限、没收敛时怎么向使用者汇报 | `rules/01`、`rules/02` |
| 找使用者拍板 | 只给逻辑步骤 A/B、不摆假选择、发前自查抽象层、未验证假设先清零 | `rules/01` |
| 准备交活、汇报进度、说“做完了” | 交活前三问自检（实查不凭记忆）、自检记录、对外行为变化单列、进度图先翻上一张、后台没跑完不汇报 | `rules/02`、`rules/01` |
| 写给人看的任何文字（回复、计划、文档、进度图） | 说人话三条、coding 术语留英文、只写现状、README 只增不擅改、进度图版式 | `rules/01`、`rules/writing_and_glossary.md` |
| Git 操作 | 并入 `main` 与正式提交先获批、两项免审批例外、禁止署名行 | `rules/02` |
| 删除文件、清理 | 删除命令红线、先 `ls`、测试中途产物清理规则 | `rules/02` |
| 碰主机、进程、生产线、`sudo`、密钥 | 绝不擅动生产线、最小权限 `sudo`、监视后台只按 PID、交易所 API 密钥隔离 | `rules/03` |
| 压缩之后、接手会话 | 重读计划第 1 部分末尾的原则快照、翻上一张进度图、看 `wip/HANDOFF.md`，然后按手上的动作查字典 | `rules/01` |
| 被使用者指出问题 | 先查文档、拿设计文档把整份方案从头复查，不只回“收到” | `rules/01` |

另外，从字典里抽一段约 2 KB 的**动作目录**（只有动作名、每个动作最要命的两三条、查字典的入口），由同步脚本放进三个仓的 `AGENTS.md`。两个客户端启动时都会读 `AGENTS.md`，子代理开场也会整份拿到，所以这一段是“一直在眼前”的那一层。

**二、到节点自动贴。** hook 做三件事：认出模型正要做哪类动作 → 去字典取那一条 → 保鲜期内贴过就不再贴。

| 节点 | 贴哪一条 | Claude Code 怎么做到 | AGY 怎么做到 |
|---|---|---|---|
| 压缩恢复后 | “压缩之后、接手会话” | 已有的压缩后事件，换成贴这一条 | 没有压缩事件；靠保鲜期到期后下一次动作重新贴，所以不需要知道有没有压缩过 |
| 改代码或脚本前 | “准备改代码或脚本”（顺带设计原则 `TL;DR`） | 工具执行前认出是改文件，且文件是代码、脚本或配置 | 同左；提醒文字的送达方式见“拍板一” |
| 派 subagent 前 | “准备派 subagent” | 工具执行前认出是 `agent-broker` 的建任务或续任务 | 同左 |
| 交活汇报前 | “准备交活” + “写给人看的文字” | 这一轮改过代码或验收过子代理结果，准备结束时 | 同左（AGY 文档已写明可以让模型多跑一轮并附一段话） |
| 跑危险命令前 | 直接拒绝，并指出违反哪一条 | 工具执行前看命令原文 | 同左 |

危险命令只拦**机器能一眼判定、不会拦错**的那几种（例如 `git stash`、按命令行子串杀进程、删除命令的路径前缀里带变量），清单写在字典对应条目里，hook 读取，不在 hook 里另存。像“有没有先写 `failing test`”这种事 hook 判断不了（它看不出一次修改算不算行为改动），所以只负责在正确的时刻把条目送到眼前，不假装能替人检查。

**三、子代理开场。** `agent-broker` 按角色从字典里挑条目整段附上（例如 `implement` 带“改代码或脚本”“写测试”“交活”“删除”，`review` 带“评审”，`explore` 带“禁虚构假设”和安全条目，`planner` 带“写计划”和“写给人看的文字”），不再只列规则文件名。角色和条目的对应关系写在字典里，不写在 `agent-broker` 代码里。每一轮续任务照旧重新附一次。

**拿真实例子走一遍。** `hft_zwy` 里一个已经跑了上千次调用、压缩过几次的 AGY 会话，使用者说“把那个脚本里的 `> 18` 改成 `> 19`”。现在的情况：眼前只有 C++ 架构那张卡，模型直接改、只补一个测 19 的用例。做成之后：模型发出第一次改文件的请求时，hook 认出“这是在改脚本”，把“准备改代码或脚本”这一条送到它眼前——行为改动先写计划、先写 `failing test`、把 17/18/19/20 这一整类边界测全、不准躲合法输入；它准备结束这一轮时，再收到“交活前三问自检”和“说人话”这一条。整个过程不依赖它还记不记得规则正文。

### 逻辑步骤

| 步骤 | 做什么 | 输入 → 输出 | 怎么验收 | 怎么回滚 |
|---|---|---|---|---|
| S0 | 只读核实上面“还没核实的前提”，用两个客户端各做一次最小真机试验 | 待核实清单 → 一张事实表（每条：结论 + 证据） | 每一条都有真机证据；任何一条不成立且会改变下面步骤的做法，就回来改第 1 部分再继续 | 只读，不需要回滚 |
| S1 | 写字典全文草稿和动作目录草稿，交你逐条审（这是往 `rules/` 加新文件，必须你同意） | 四个规则文件、设计原则各节标题、三个 `AGENTS.md` 的路由表 → 字典草稿、动作目录草稿、一张“原文每条加粗条款归到哪个动作”的对照表 | (1) 字典引用的每个小标题在原文里一字不差找得到；(2) 原文每条加粗条款至少归到一个动作，确实不挂动作的单列并写原因；(3) 拿本计划背景里的四类实际故障，加上派活、评审、删文件、动生产机、写进度图、被指出问题共十个场景逐个查字典，只看查到的那一条就能说出该做什么；(4) 你审过 | 删掉草稿 |
| S2 | 字典放进唯一维护点；同步脚本多同步这一个文件，并负责把动作目录放进三个 `AGENTS.md`；检查模式加上 S1 的 (1)(2) 两项核对和体积核对；顺手把 `hft_zwy/rules/` 现有的差异清掉 | S1 定稿 → 三个仓都有同一份字典，三个 `AGENTS.md` 都有同一段动作目录 | 同步脚本检查模式在三个仓全部通过；三个 `AGENTS.md` 都低于 12,288 字节；在 `hft_zwy` 各开一个新的 AGY 和 Claude Code 会话，不让它读文件，直接问“改脚本前要守哪几条”，能答出动作目录里的内容 | 删掉字典文件和 `AGENTS.md` 里那一段，重新同步 |
| S3 | 改 hook：从“数到 8 贴固定卡”改成“认动作 → 取条目 → 看保鲜期 → 贴或拦”；加一个“只记录、不贴不拦”的观察模式；加一个总开关 | 一次 hook 事件 + 本会话已贴记录 + 字典 → 不出声 / 贴某一条 / 拦一次并附某一条 / 拒绝危险命令 | 先写 `failing test`，把整类情况造全：每类动作 × 两个客户端 × 第一次、保鲜期内、过期后、压缩后 × 字典不存在、条目缺失、内容损坏；危险命令每种都配“该拦的”和“长得像但不该拦的”（如字面绝对路径的删除必须放行）；不出声时的耗时不超过现有标准；不新增任何锁 | 撤回这次改动 |
| S4 | 改子代理开场：按角色从字典取条目整段附上 | 任务角色 + 字典 → 开场规则段 | 每个角色（含 `planner`）各一条测试；开场总长度有上限；没有字典的仓库和现在完全一样；在 `hft_zwy` 真派一个 `implement` 任务，开场里看得到“改代码或脚本”“写测试”“交活”三条 | 撤回这次改动 |
| S5 | 把新 hook 接到本机两个客户端（改之前先备份两份配置），先开观察模式跑真实会话至少一天；旧的每 8 次固定卡此时照常工作 | 真实会话 → 一份记录（每次认出了什么动作、本来会贴或拦什么） | 抽查 20 个真实节点，改代码、派活、交活都被认出来；把写笔记或写计划认成改代码之类的拦错次数为 0，否则回 S3；按记录估算贴出的总字数比现在少 | 把备份的配置放回去 |
| S6 | 正式打开，做真实场景验收，通过后停掉旧的每 8 次固定卡 | 观察期通过 → 新机制生效 | 逐个跑通并留下会话记录：①上面那个小脚本例子（先计划、先 `failing test`、整类边界都测、交活带自检记录）；②Claude Code 手动压缩后第一句回复前出现“压缩之后”条目，AGY 跑过保鲜期后下一次改代码重新出现条目；③派活前出现“派 subagent”条目，brief 里有原则快照的位置、步骤号和交付要求；④在临时目录试三种危险命令都被拒，正常删除放行；⑤关掉总开关重跑①，确认提醒消失（证明效果来自这套机制） | 关总开关即回到旧的固定卡；旧配置的备份保留到验收结束 |
| S7 | 收尾：全局 `GEMINI.md` 和 `CLAUDE.md` 各加一句“做事前按当前仓的动作目录查字典”；`mcp` 的 `README.md` 和 `PLANNER_GUIDE.md` 写明现状（`mcp` 仓本身保持独立，不纳入规则字典） | 已生效的机制 → 文档与现状一致 | 两个全局文件各只多一句，不抄任何条款；上线后一周内再出现同类遗忘，拿那次的会话记录查是哪一层没起作用（条目没送到、送到了没照做、字典缺条），对应去改字典，不再加零散补丁 | 删掉加的那一句 |
| S8 | 对照计划三问自查（要求都做了吗、有没有多做、实现有没有偏差） | 全部产出 → 自检记录 | 完整一轮零发现；未经你同意不提交 | — |

先后关系：S0 → S1（等你审）→ S2 → S3 和 S4 可以同时做 → S5 → S6 → S7 → S8。

### 已定案的两项取舍（使用者已拍板）

1. **关键动作节点处理方式（已定：方案 B — 保鲜期内第一次先拦一下）**：
   - 只对三类容易滑坡的动作这么做：**改代码或脚本**、**派 subagent**、**提交或推送**。保鲜期内第一次碰到时，该次操作退回一次，退回理由即为对应字典条目，模型对照后原样重试即可通过，保鲜期内后续同类操作不再拦。
   - 改过代码的那一轮准备结束时，要求先做一轮自查再结束（每轮最多触发一次）；写笔记、写计划（如 `wip/`）绝不拦。
2. **适用仓库范围（已定：方案 A — 仅覆盖 `01_shared_headers` / `hft_zwy` / `websocket_pb` 三仓）**：
   - `mcp` 仓库保持完全独立，不纳入规则字典与同步目标。

---

### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）

| 编号 | 类别 | 来源路径 + 关键词 | 在本计划中的具体口径与判定标准 | 旧代码冲突 |
|---|---|---|---|---|
| P1 | 协作 | `01_shared_headers/rules/01_collaboration_and_plan.md`（`SSOT（单一维护点）`） | 规则正文只在唯一维护点和人类文档 `doc/`；字典每条只引用原文加粗小标题 + 文件与关键词，不另写说法；hook、`agent-broker` 代码、客户端配置里不存任何条款文字；同步脚本检查模式核对“引用的小标题原文都有、原文条款都有归属” | 全局 `GEMINI.md` 与 `CLAUDE.md` 已手抄了说人话、不加锁等几段规则文字（既有现状，本计划只各加一句指路，不再扩大）；`hft_zwy/rules/` 当前与维护点不一致（S2 清掉） |
| P2 | 协作 | 同上（`禁虚构假设`、`先验证机制再断言`） | 客户端 hook 能做什么，一律以 S0 真机事实表为准；“还没核实的前提”表里的每一条在 S0 通过前不得当作已成立来写第 2 部分 | 无 |
| P3 | 协作 | 同上（`决定权分层`、`找使用者拍板只给逻辑步骤 A/B`、`不摆假选择`） | 只有拍板一、拍板二交使用者；字典全文属于规则文件，S1 必须使用者逐条审；其余技术细节第 2 部分自行定 | 无 |
| P4 | 协作 | 同上（`默认不加锁`） | 不新增任何锁；本会话已贴记录沿用现有计数文件和它已有的那一把文件锁；第 2 部分若发现需要新锁，退回第 1 部分交使用者审 | 现有计数文件的文件锁是上一期提醒机制计划定下的现状，本计划不改也不加 |
| P5 | 协作 | 同上（`紧盯目标，不造新问题补旧问题`、`先追漏洞根因`） | 目标只是“到节点查得到、送得到”；不顺手改规则正文内容、不重写三个 `AGENTS.md` 的其他段落、不改 `doc/`；遇到遗忘先查是哪一层没起作用再改字典，不加零散补丁 | 无 |
| P6 | 协作 | 同上（`拒收/跳过必须最小粒度`） | 危险命令只拦机器能一眼判定的最小范围，每种都要有“长得像但不该拦”的放行测试；“第一次拦一下”只限拍板一列出的三类动作，写笔记和写计划不拦 | 无 |
| P7 | 测试 | `01_shared_headers/rules/02_execution_and_git.md`（`先写 failing test 再修复`、`纯函数可模拟就造输入测`、`禁止筛选或躲避合法输入让测试变绿`） | hook 的判断做成“事件 + 已贴记录 + 字典 → 结果”，S3 按整类情况造输入测全（动作 × 客户端 × 时机 × 字典异常），不只测出过事的那一个点 | 无 |
| P8 | 交活 | 同上（`交活前三问自检循环`、`对外行为变化`） | S8 固定做三问自查；新增的“拦一次”和“结束前多跑一轮”属于主对话可见的行为变化，单列给使用者 | 无 |
| P9 | Git 与审批 | 同上（`Git 提交纪律`）；`hft_zwy/AGENTS.md`（`既有代码冻结`、`Mac 镜像红线`）；`01_shared_headers/AGENTS.md`（`共通 AI 原则同步`） | 改 `rules/`、三个 `AGENTS.md`、两份本机客户端配置、两个全局规则文件，动手前都要使用者同意；`hft_zwy` 按它自己的同步流程走；不自行提交，不写署名行 | 无 |
| P10 | 安全 | `01_shared_headers/rules/03_safety_principles.md`（`信任边界`）；`mcp/issues/2026-11-28-macos-asp-script-exec-kernel-leak.md` | 不做防恶意绕过的设计（模型重试即可通过是有意的）；hook 命令一律由解释器带脚本路径启动，不直接执行脚本文件；hook 出任何错都放行并保持安静 | 无 |
| P11 | 设计 | `mcp/issues/2026-12-08-periodic-principle-reminder-hooks.md`（原则快照 `P1`：不对任何特定仓库做特殊化） | hook 和 `agent-broker` 只按“入口文件引用的文档里带标记的条目”这一通用约定找字典；动作与条款、角色与条目的对应关系只写在字典里；没有字典的仓库保持安静 | `rules.py` 给子代理只列规则文件名不附内容；现有提醒卡只含设计原则一段（两者都是本计划要改的故障根因） |
| P12 | 表达 | `01_shared_headers/rules/01_collaboration_and_plan.md`（`说人话`）；`rules/writing_and_glossary.md`（`既有用语与替换表`） | 字典、动作目录、hook 贴出的每一段文字都是给模型和人一起看的，照说人话三条写；条款名直接用原文小标题，不为省字另起缩写 | 无 |
| P13 | 预算 | AGY 自带 `rules.md`（单文件 24 KB、规则总量 20k tokens）；`sync_rules.sh`（`AGENTS.md` 上限 16,384 字节）；`rules.py`（整份附上 `AGENTS.md` 的上限 12,288 字节） | 加了动作目录之后三个 `AGENTS.md` 都必须低于 12,288 字节；动作目录约 2 KB，单个条目几百字，具体上限第 2 部分按实测定并写进同步脚本检查 | 无 |

---

## 第 2 部分：执行技术细节

> 这一部分严格按第 1 部分的目的、方向、S1–S8 和已定的两项取舍（拍板一选 B，拍板二选 A）来写，不改第 1 部分。下面所有 `file:line` 都是这一轮读文件核实的。本轮没有 shell 可用，所以字节数和条款计数有一部分没法实测，已标成“待 T0 实测”，不当作已知事实使用。

### 2.1 本轮核实的代码事实

| # | 事实 | 出处 |
|---|---|---|
| F1 | 现有 hook 只认四种模式：`agy`、`agy-worker`、`claude-compact`、`claude-post-tool`，其他模式一律返回空串 | `src/agent_broker/principle_hook.py:170` |
| F2 | 状态文件结构是 `{"last_gc_at":int,"sessions":{key:{...}}}`；session key 写成 `f"{engine}_{sha256[:16]}"`；超过 7 天按 `updated_at` 清掉 | `principle_hook.py:56-58, 61-96, 33` |
| F3 | `update_counter` 每次会把整个 value 覆盖成 `{"count","updated_at"}`。锁文件是 `<cache>/.lock`，用 `fcntl.flock` 加锁，写入用 `os.replace`，原子替换 | `principle_hook.py:106-135`（锁在 `:119-120`） |
| F4 | AGY 不出声时输出 `"{}\n"`，Claude 不出声时输出 `""`；AGY 贴文字靠 `injectSteps[].systemMessage.systemMessage` | `principle_hook.py:157-158, 200-206` |
| F5 | hook 是按脚本路径启动的，所以 `sys.path[0]` 是 `src/agent_broker/`。新建模块不能和标准库同名（例如不能叫 `shlex.py` 或 `types.py`） | `principle_hook.py:3-4, 149-154` |
| F6 | 每个入口文件最多只取 16 个显式 `.md` 引用。`hft_zwy/AGENTS.md` 的前 16 个不重复引用到第 25 行就用完了，后面再追加的字典引用会被丢掉。**所以字典不能靠“引用扫描”去找，要在标记里显式写 `src=`（见 2.2）** | `principles.py:20, 251-274`；对 `hft_zwy/AGENTS.md` 检索 `.md` 引用的结果 |
| F7 | 旧提醒卡会从入口文件引用的文档里摘 `## TL;DR` 或 `principle-card`。字典文件里如果出现这两种标记，会被混进旧卡 | `principles.py:277-292, 324-394` |
| F8 | `rules.py` 会把 `rules/*.md` 全部列成必读清单，所以字典文件会自动出现在这个清单里（无害）。整份附上 `AGENTS.md` 的上限是 `INLINE_MAX_BYTES=12288`，`TL;DR` 是 1,600 字节 | `rules.py:17-18, 97-117, 187-194` |
| F9 | 子代理开场是在 `_build_full_prompt` 里调用 `discover_repo_rules(workdir, Path(task["repo_root"]))` 拼出来的，按角色的附加段落在 `:835-933`；每一轮（包括 `reply_task`）都会重建 | `runner.py:826-828, 835-933, 1332` |
| F10 | `create_task` 的参数里有 `role` 和 `workdir`；`reply_task` 的参数只有 `task_id`、`expected_turn_id`、`prompt`，没有 `workdir` | `mcp_server.py:36-47, 89` |
| F11 | AGY 子代理的 hook 只接了旧的 `agy-worker`（缓存放在 `<pin>/.cache/principle-reminder`）。本计划不改它 | `adapters/agy.py:268-288` |
| F12 | 同步脚本：同步目标是 `websocket_pb/rules`、`hft_zwy/rules`；同步文件清单 `FILES` 有 4 个；每个同步过去的文件开头加一行 `HEADER`；`AGENTS.md` 的检查上限现在是 **16,384**（比 P13 要求的 12,288 宽）；`--check` 发现漂移时退出码为 1 | `01_shared_headers/rules/sync_rules.sh:11-14, 15, 19-24, 33, 46-54, 56-58` |
| F13 | 规则文件把条款写成列表项开头的加粗，例如 `- **先写 \`failing test\` 再修复**`，加粗里可能带反引号。“交活前三问自检循环”是一个 `##` 标题，不是加粗 | `rules/02_execution_and_git.md:7-14, 16` |
| F14 | `origin/main` 上四个规则文件的加粗开头列表行数已实测：`01`=47（20,944B）、`02`=41（12,059B）、`03`=13（4,198B）、`writing`=19（7,104B），共 120 条；venv 内 `agent_broker` 为 editable 指向 `/Users/hft/Proj/mcp/src/agent_broker/__init__.py` | `git -C /Users/hft/Proj/01_shared_headers show origin/main:rules/<f>` 实测；`python -c 'import agent_broker;print(agent_broker.__file__)'` |
| F15 | 现有客户端配置：AGY 的旧提醒挂在 `PreInvocation`；工具执行前、执行后用 `"matcher":"*"` 已有先例。Claude 的 `SessionStart/compact`、`PostToolUse`、`PreToolUse`、`Stop` 都已有别的 hook | `~/.gemini/config/hooks.json:2-15, 31-42, 74-82`；`~/.claude/settings.json:4-22, 45-54, 67-75, 77-96` |
| F16 | 现有测试的约束：不出声时中位数 < 100 ms、p90 < 150 ms；`principles.py` 和 `principle_hook.py` 里禁止出现四个仓库名；锁文件的 inode 不能变；状态文件损坏要能自愈 | `tests/test_principles_and_hooks.py:483-525（:488）, 352-408, 291-344` |
| F17 | `origin/main` 上三个 `AGENTS.md` 字节数已实测：`01_shared_headers` = 4,949B、`hft_zwy` = 7,853B、`websocket_pb` = 7,579B（均距 12,288B 上限还有 ≥ 4,435B 余量，放 ~2 KB 动作目录完全安全） | `git show origin/main:AGENTS.md \| wc -c` |

### 2.2 字典的 Markdown 格式与标记

**位置**：唯一维护点是 `01_shared_headers/rules/rule_dictionary.md`，由同步脚本复制到 `hft_zwy/rules/` 和 `websocket_pb/rules/`，复制过去时开头会多一行 `HEADER`。`mcp` 不纳入（拍板二）。

**标记语法**（只认放在代码块外的标记，`config` 块除外）：

```text
<!-- rule-dict:sources files="01_collaboration_and_plan.md,02_execution_and_git.md,03_safety_principles.md,writing_and_glossary.md" extra="../../hft_zwy/doc/05_design_principles.md" -->
<!-- rule-dict:index:start -->               (字典里：动作目录的正文来源)
...约 2 KB 的动作目录...
<!-- rule-dict:index:end -->
<!-- rule-dict:entry id="edit_code" triggers="edit_code" roles="implement,test" block_first="true" attach_tldr="true" -->
### 准备改代码或脚本（任何语言，哪怕一行）
- **先写 `failing test` 再修复** — `rules/02_execution_and_git.md`（关键词：`failing test`）
...
<!-- rule-dict:entry:end -->
<!-- rule-dict:unmapped:start -->
- **<原文加粗条款>** — 不挂动作的原因
<!-- rule-dict:unmapped:end -->
<!-- rule-dict:config:start -->
```json
{ ...见下面的 config 规格... }
```
<!-- rule-dict:config:end -->
```

**entry 属性**（属性写成 `key="value"`，不认识的属性一律算 `--check` 失败）：

| 属性 | 取值 | 约束 |
|---|---|---|
| `id` | 匹配 `^[a-z0-9_]{1,40}$` | 在整本字典里唯一 |
| `triggers` | 逗号分隔，取值范围：`edit_code`、`dispatch_subagent`、`stop_after_edit`、`compact_resume`，加上 config 里 `command_triggers[].trigger` 定义的名字（例如 `git_commit_push`）；也可以为空（只供查阅的条目） | 同一个 trigger 可以挂多条，按文档顺序全部贴出 |
| `roles` | 逗号分隔的 broker 角色名（`explore`、`implement`、`test`、`review`、`code_review`、`plan_review`、`planner`） | 角色和条目的对应关系**只写在这里** |
| `block_first` | `true` 或 `false`，默认 `false` | 只对 `edit_code`、`dispatch_subagent`、`git_commit_push` 有效（hook 代码里固定白名单 `BLOCKABLE_TRIGGERS`）；写在其他 trigger 上，`--check` 失败 |
| `attach_tldr` | `true` 或 `false` | 为 `true` 时，贴出这一条时顺带附上现有的 `TL;DR` 摘要（用 `discover_referenced_principle_cards` 取，严格截断到 `<= 1,600` B，与 `PREAMBLE_TLDR_MAX_BYTES` 一致，确保 hook 总输出严格 `<= 4,096` B） |

**编写约束（对应 `--check` (a)）**：在字典的动作目录、条目正文和 `notes` 中，`**加粗**` 仅用于逐字引用来源文件的条款小标题；动作名、说明文字一律用标题（`###`）或普通文本，避免无意义加粗触发 `--check` (a) 误报。

**config JSON 规格**（`version` 必须是 1，否则整个 config 当作不存在，相关功能保持安静）：

```json
{
  "version": 1,
  "fresh_calls": 50,
  "notes": {"block": "<退回一次时放在最前面的一句>", "stop": "<结束前自查的开场句>", "danger": "<危险命令拒绝的开场句>"},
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
    {"id":"git_stash","entry":"<条目 id>","program":["git"],"subcommand":["stash"],"opts_with_value":["-C","-c","--git-dir","--work-tree"]},
    {"id":"kill_by_cmdline","entry":"<条目 id>","program":["pkill","pgrep"],"short_flag":"f","long_flags":["--full"]},
    {"id":"rm_literal_abs","entry":"<条目 id>","program":["rm"],"operands_must_match":"^/(?!\\.\\.(?:/|$))[^/$`~*?\\[{]+(/|$)"},
    {"id":"co_authored_by","entry":"<条目 id>","program":["git"],"subcommand":["commit"],"opts_with_value":["-C","-c","--git-dir","--work-tree"],"arg_line_regex":"(?i)^\\s*co-authored-by:\\s*\\S"}
  ]
}
```

**命令怎么拆和怎么匹配**（hook 只提供这套通用词汇，所有具体规则都在字典里）：

1. **按字符扫描、区分引号**。单引号、双引号、反斜杠里的内容原样保留。不在引号内且位于词首（行首或空白之后）的 `#` 直到行尾按 shell 注释剥离。遇到不在引号里的 `<<-?['"]?WORD['"]?`，把后面直到 `WORD` 那一行的内容当作 heredoc 数据：挂到当前这段命令上，但不当作命令来拆。不在引号里的换行换成 `;`。
2. 用 `shlex.shlex(text, posix=True, punctuation_chars=";&|")` 且显式设 `lexer.whitespace_split = True`、`lexer.commenters = ""` 切词（避免 `$`、`{`、`>`、`,` 等未引字符被拆成孤立 token，也避免换行改 `;` 后 `#` 吃掉后续命令段），遇到 `;`、`&`、`&&`、`|`、`||` 就分成新的一段。切词出任何错（例如引号没配对）都当作“不拦”。
3. 每一段：先去掉开头的 `VAR=val`；再剥掉 `wrappers` 里列出的包装命令，连同它们带值的选项一起剥（可以连续剥几层）；再在收集参数前剥离 shell 重定向 token（如 `>`、`>>`、`&>`、`&>>`、`<`、`<>`、`[0-9]+>`、`[0-9]+>>`、`[0-9]+<&`、`[0-9]+>&[0-9-]+`，连同紧跟其后的重定向目标路径一并跳过，如 `2>/dev/null` 或 `2> /dev/null`）；剩下 `argv[0]` 的 basename 就是 `program`。
4. `subcommand` 指的是：跳过所有以 `-` 开头的选项（`opts_with_value` 里列出的选项连同它后面那个词一起跳过）之后，遇到的第一个普通参数。
5. `short_flag`：只要有一个以单个 `-` 开头（不是 `--`）的参数里含这个字母就算命中，所以 `-lf` 也能命中；`long_flags` 要求完全相等。
6. `operands_must_match`：剥离重定向后的参数中，不以 `-` 开头的参数，加上 `--` 之后的所有参数，都算 operand；**只要有一个 operand 不能匹配这个正则（用 `re.match` / 前缀锚定 `^...`）**就拒绝。没有 operand 时不拒绝。对于 `rm_literal_abs`，正则 `^/(?!\.\.(?:/|$))[^/$`~*?\[{]+(/|$)` 要求第一个路径段必须是字面绝对前缀（不含 `$`、反引号、`~`、`*`、`?`、`[`、`{`，且不为 `..`），**前缀之后允许出现变量或大括号展开**（与 `02_execution_and_git.md:32`「变量只放前缀之后」完全一致）。
7. `arg_line_regex`：对这一段的每个参数，加上挂在这一段的 heredoc 正文，用多行模式（`re.M`）搜索。
8. 一条规则的所有条件都满足才算命中；`deny` 优先于 `command_triggers` 判断。`$(...)` 和反引号里面的命令不展开检查，宁可漏拦，也不拦错。

**哪些必须放行、哪些必须拦**（S3 每一条都要有测试）：

| 必须放行 | 必须拦 |
|---|---|
| `rm -f /Users/hft/tmp/a.log`、`rm -rf /tmp/x/*.o`、`rm -rf /tmp/check_chain_cb."${W#/tmp/check_chain_cb.}"`、`rm -f /dev/shm/hft/${TEST_PREFIX}foo`、`rm -f /abs/x.log 2>/dev/null`、`rm -f /abs/stage/Binance."$DAY".{usdm,spot}.bin.gz` | `rm -rf "$DIR"/x`、`rm -rf ./build`、`rm ~/x`、`rm -rf /*`、`rm -rf /$X/y`、`rm -rf /tmp*/x`、`rm -rf /../etc/x` |
| `grep -n "git stash" f.md`、`git log --grep stash`、`echo "pkill -f x"` | `git stash`、`git -C /p stash list`、`git --git-dir=/p/.git stash`、`sudo git stash pop` |
| `pgrep -l mkt`、`ps -ef \| grep -f pat` | `pkill -f mkt_archiverd`、`pgrep -lf x`、`pkill --full x` |
| `git commit -m "fix grep for Co-Authored-By: lines"`、`git log --grep Co-Authored-By` | `git commit -m "Co-Authored-By: X <x@y>"`、`git --git-dir=/p/.git commit -m "Co-Authored-By: X"`；heredoc 正文里有一行以 `Co-Authored-By:` 开头 |
| `git status`、`git diff`（不属于提交或推送） | 提交或推送（`git commit`、`git -C /p push`）：保鲜期内第一次退回 |

已知会多拦的一种情况：路径写成单引号包住的 `'$x'`，`shlex` 去掉引号后看起来像变量，会被拦。原文要求删除用字面路径，这种写法本来就罕见，这里明说，不特殊处理。

**`AGENTS.md` 里的动作目录标记**：只需要人工往三个 `AGENTS.md` 末尾一次性加两行标记，之后标记中间的内容全部由同步脚本写入：

```text
<!-- rule-dict:index:start src="rules/rule_dictionary.md" -->
<!-- rule-dict:index:end -->
```

hook 和 `rules.py` 通过 `src` 找到字典：路径相对入口文件所在目录；如果在 linked worktree 里找不到，再按 `origin_root` 解析，规则和 `principles.py:365-375` 一样。字典正文里禁止出现 `## TL;DR` 和 `principle-card` 标记（见 F7，`--check` 会查）。动作目录的标题也不能叫 `## TL;DR`。

**字节上限**：

| 对象 | 上限 | 由谁检查 |
|---|---|---|
| 动作目录正文 | ≤ 2,304 B | `--check` |
| 单个条目正文 | ≤ 2,048 B | `--check`；hook 截断兜底 |
| hook 每次输出的提醒文字（包括开场句和附上的 `TL;DR`） | ≤ 4,096 B，多条之间用 `_allocate_fair_budgets` 公平分配 | hook |
| config JSON | ≤ 8 KiB | `--check` |
| 整本字典 | ≤ 64 KiB（远低于 256 KiB 的扫描上限） | `--check` |
| 每个 `AGENTS.md` | **< 12,288 B** | `--check` |

### 2.3 hook 架构

**新增模块 `src/agent_broker/rule_dict.py`**（与仓库无关，纯函数）：

- `load_dictionary_for(start_dir: Path, repo_root: Path|None) -> RuleDict|None`：调用 `discover_entry_files`，从根到叶找第一个带 `index:start src=` 标记的入口文件，读取并解析字典（单个文件读取上限 256 KiB）；若在 linked worktree 内入口文件无该标记，允许只读回退检查 `origin_root` 下的 `AGENTS.md`（但 `RuleDict.workspace_root` **始终保持为当前 `workspace_root`**，确保相对路径判定不把 worktree 内修改误判为仓外）。
- `RuleDict` 包含：`path`、`workspace_root`、`entries: tuple[Entry]`、`config: Config|None`。提供 `entries_for_trigger(t)`、`entries_for_role(r)`。
- `classify_edit_path(d, abs_path) -> bool`：以 `d.workspace_root` 计算相对路径 `rel`，判断一次改文件算不算“改代码或脚本”，规则见下面的表。
- `split_command(cmd) -> list[Segment]`；`match_deny(d, cmd)`；`match_command_trigger(d, cmd)`。
- 出任何错误都返回 `None` 或 `[]`；config 解析失败只让 config 相关功能失效，条目本身照常可用。

**模式**：在 `principle_hook.py:170` 的白名单里加 4 个；`claude-compact` 沿用现有模式并扩展。同步更新 `_silent_output(mode)` 与异常处理分支：
- `agy-pre-tool` 安静或异常时**必须输出 `{"decision":"allow"}\n`**（真机实测 AGY `PreToolUse` 返回空 `{}` 会因缺少必填 `decision` 字段被当成拒绝而拦死所有工具），同时在 `hooks.json` 里把 `PreToolUse` 的 `matcher` 精确收窄为 `"edit_file|write_file|run_command|call_mcp_tool|create_task|reply_task|worktree_action"`（不碰 `invoke_subagent|define_subagent`、不碰只读与系统工具）；
- `agy-stop` 安静或异常时输出 `{"decision":"allow"}\n`（Stop 事件里非 `continue` 仅代表允许正常结束，不影响权限）；
- `agy`/`agy-worker` 保持 `"{}\n"`，Claude 模式保持 `""`。

| 模式 | 挂在哪个事件 | 输入字段 | 出声时的 stdout | 安静时 |
|---|---|---|---|---|
| `agy-pre-tool` | AGY `PreToolUse`，`matcher "*"` | `toolCall{name,args}`、`conversationId`、`cwd`/`workspacePaths[0]` | `{"decision":"deny","reason":"…"}` | `{}` |
| `agy-stop` | AGY `Stop` | `conversationId`、`continuationActive`、`terminationReason` | `{"decision":"continue","reason":"…"}` | `{"decision":"allow"}` |
| `claude-pre-tool` | Claude `PreToolUse`，不设 matcher | `session_id`、`tool_name`、`tool_input`、`cwd` | `{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"…"}}` | `""` |
| `claude-stop` | Claude `Stop` | `session_id`、`stop_hook_active` | `{"decision":"block","reason":"…"}` | `""` |
| `claude-compact`（扩展） | `SessionStart`，matcher `compact` | 同 `principle_hook.py:208-235` | 同现有格式：`additionalContext` 放 `compact_resume` 条目 | `""` |
| `agy`、`agy-worker`、`claude-post-tool` | 不变 | 不变 | 不变；只有在 `enforce` 且所在仓有字典时才静默（下文） | 不变 |

每种 stdout 都以 `"\n"` 结尾，用 `ensure_ascii=False`，退出码固定为 0。

**总开关和运行模式**：每次调用时按下面的顺序决定，只读文件，不加锁：

1. 环境变量 `RULE_DICT_DISABLED=1` → `legacy`；
2. 否则看环境变量 `PRINCIPLE_REMINDER_MODE`，取值为 `legacy`、`observe`、`enforce` 之一时用它；
3. 否则读 `<cache>/rule_dict_mode` 文件，内容同上。这个文件可以不重启会话就立即生效，S5、S6 和回滚都靠写这个文件；它是普通文件，不是锁；
4. 都没有 → `legacy`。

三种模式下的行为：

- `legacy`：4 个新模式全部安静；旧模式和现在完全一样。
- `observe`：新模式照常判断，但只记录、不拦、不贴。状态写在独立的 key 前缀 `rdobs:` 下，不污染以后 `enforce` 的记录；`claude-compact` 照旧贴旧卡；旧的每 8 次固定卡照常工作。
- `enforce`：新模式生效。旧的 `agy` 和 `claude-post-tool` 在到点要贴卡时，如果 cwd 所在仓有字典就静默，没有字典的仓照旧贴卡。`claude-compact` 也是：有字典贴 `compact_resume` 条目，没有字典贴旧卡。所以关总开关能立刻回到旧的固定卡，也不需要改客户端配置。

**状态文件与锁粒度**：沿用同一个 `state.json` 和同一把 `.lock`，不新增任何锁。**词典读取与解析一律在锁外完成**（纯只读文件 I/O），`.lock` 仅用于极短的 `state.json` 读改写（单次持有 `< 1 ms`）。

- 新增 `update_session(cache_dir, key, fn, now)`：在现有锁内完成“读 → 清过期 → 调 `fn(sess)` → 写回 `updated_at` → `os.replace`”。现有的 `update_counter` 改成调用它，行为完全不变（`:352-408` 的测试继续通过）。
- 新 key 写成 `rd:<agy|claude>:<sha16>`（观察模式用 `rdobs:` 前缀），不会和旧的 `agy_`、`claude_` 混。value 结构：

```json
{"count": 123, "updated_at": 1765400000,
 "shown": {"<sha8(dict_path)>:<entry_id>": 118},
 "edited": "/abs/repo/rules/rule_dictionary.md"}
```

- `count`：每次 PreToolUse 调用加 1，**只要事件带了 session id，所有工具都算**。
- 保鲜判断：`count - shown[k] < fresh_calls` 就算还在保鲜期内。`shown` 最多保留 64 个，超出时删掉最旧的。（注：若模型在单次回复里并行发出多个 `edit_file`，AGY 每个工具调用有独立 `stepIdx`，首个调用被退回并记下 `shown`，其余并行调用放行属已知有界边界，不做额外状态复杂度。）
- `edited`：本轮放行以下任一动作时记下对应字典的路径，并在 Stop 事件里清掉（满足第 1 部分「改过代码或验收过子代理结果」）：
  1. `edit_code`（直接改代码或脚本）；
  2. **验收子代理结果**（`verify_subagent`）：MCP `worktree_action`（`action in ("apply", "discard")`）或 shell `agent-broker apply ...`（注：**绝不在 `create_task` 或 `get_result` 记 `edited`**，避免主对话派活或轮询未完成任务后被 Stop 误拦；且 `worktree_action` 按当前会话 `cwd` 查找字典，在无字典仓如 `mcp` 中按拍板二不触发）。
- `claude-compact` 会清空 `shown`，让压缩之后再碰到动作时重新贴；**不清 `edited`**，因为可能是这一轮中途自动压缩的，清掉会漏掉结束前的自查。
- 旧的 7 天清理只看 `updated_at`，和新结构兼容。

**怎么认出动作**：工具名和参数键是两个客户端的协议常量，写在代码里，不算规则文字。

| 动作 | Claude | AGY | 往哪找字典 |
|---|---|---|---|
| `edit_code` | `Edit`、`Write`、`MultiEdit` 取 `file_path`；`NotebookEdit` 取 `notebook_path` | `edit_file`、`write_file` 取 `Path` | 从被改文件所在目录往上找；文件还不存在就用最近一层存在的父目录 |
| `dispatch_subagent` | 工具名匹配 `^mcp__agent[-_]broker__(create_task\|reply_task)$` | `call_mcp_tool`，且 `ServerName=="agent-broker"`、`ToolName ∈ {create_task, reply_task}` | `create_task` 从 `Arguments` dict 取 `workdir`，找不到就用 cwd；`reply_task` 用 cwd |
| `verify_subagent`（仅记 `edited`，不拦） | `mcp__agent[-_]broker__worktree_action`（`action in ("apply", "discard")`）或 `Bash` 的 `agent-broker apply` | `call_mcp_tool`（`ServerName=="agent-broker"`、`ToolName=="worktree_action"` 且 `Arguments.action in ("apply", "discard")`）或 `run_command` 的 `agent-broker apply` | 从事件的 `cwd` 往上找字典 |
| 危险命令拒绝、`command_triggers` | `Bash` 取 `command` | `run_command` 取 `CommandLine` | 用事件的 cwd |

**AGY 参数可能被 JSON 编码两层（含 `Arguments` 为 JSON 对象字符串），这样处理**（`_coerce_args`）：

- `args` 是字符串时，最多做 2 次 `json.loads`，直到得到 dict；
- 对 dict 内每个字符串值：若以 `"` 开头且以 `"` 结尾，尝试 `json.loads` 解出真实字符串；若以 `{` 开头且以 `}` 结尾（例如 `call_mcp_tool` 的 `Arguments`），尝试 `json.loads` 解出嵌套 dict（解析失败保持原样）；
- 取参数键时不区分大小写；
- 怎么都解析不出来就当作不认识，保持安静。

**改文件算不算“改代码或脚本”**：路径先算成相对 `RuleDict.workspace_root` 的相对路径 `rel`，再按下面的顺序判断。

| 顺序 | 条件 | 结果 |
|---|---|---|
| 1 | 文件在 `RuleDict.workspace_root` 之外 | 不算 |
| 2 | 文件名在 `code_names` 里，或者扩展名（转小写后）在 `code_exts` 里 | **算**，包括 `wip/` 里的 `.py`/`.sh` 脚本（如 `wip/21_live_signal_v4/plumb/live_test.sh`） |
| 3 | 扩展名在 `config_exts` 里，并且 `rel` 第一层目录不在 `draft_dirs`（`wip`、`issues`）里 | **算** |
| 4 | 其他情况，包括所有 `.md`、`.txt`、`.html`、`.svg`、`.csv`、无扩展名的文件 | 不算，所以写笔记和写计划永远不会被拦 |

通过 Bash 改文件（`sed -i`、`tee` 之类）认不出来。这是有意的：按 P6 只拦机器能一眼判定的，这里明说。

**处理流程**（`enforce` 模式下，单次加锁完成状态读写）：

1. 解析事件与工具类别。没有 session id 或明显无关且不需计数的错误直接安静返回。
2. 在**锁外**判断工具类别、并在需要时加载字典（普通读文件等无关工具不 import `rule_dict`、不读字典）。
3. 进入 `.lock` 单次临界区：
   - 把 `count` 加 1；
   - 若无关工具或字典不存在，写回 `count` 后释放锁、安静返回；
   - 先查 `deny` 规则，命中就释放锁并**每次都拒绝（不看保鲜期）**；理由 = `notes.danger` + 规则 `id` + 对应条目正文；
   - 若属于 `verify_subagent`，记下 `edited = str(d.path)`，写回并释放锁、安静放行；
   - 若属于 `edit_code`、`dispatch_subagent` 或某个 `command_trigger`，取出对应条目，看哪些不在保鲜期内：
     - 命中 `block_first=true` 且 trigger 在白名单内 → 在同一次加锁里记下 `shown`，写回释放锁，退回一次；理由 = `notes.block` + 这些条目（≤ 4,096 B）+ 出处 `rules/rule_dictionary.md#<id>`；
     - 其余情况放行，并在 `edit_code` 时记下 `edited = str(d.path)`，写回释放锁。

Stop 事件：

- **AGY**：只有在 `continuationActive != true`、`terminationReason == "NO_TOOL_CALL"`、并且 `edited` 有值时，才返回 `{"decision":"continue","reason":"…"}`，理由 = `notes.stop` + 所有 `stop_after_edit` 条目；否则返回 `{"decision":"allow"}`。任何情况都清掉 `edited`。
- **Claude**：`stop_hook_active == true` 时直接安静；否则只有 `edited` 有值时才返回 `{"decision":"block","reason":"…"}`。同样总是清掉 `edited`。
- **可见行为说明（对应 P8）**：触发这一次自查拦截时，客户端里并列挂载的其他 Stop hook（Claude 的 `nucsync-hook stop`、`tg_claude_notify.sh`；AGY 的 `tg_agy_notify.sh`、`agy_tmux_title.sh`）也会跑一次（可能提前发一次完成通知）；T10 切到 `enforce` 后第一步先做一次冒烟核实 AGY 在多个 named Stop hook 返回 `allow` 与 `continue` 时确实按 `continue` 合并（另注：AGY Stop 静默时返回 `{"decision":"allow"}` 与 S0 表中 `{}` 按 `hooks.md:464-465` 等价，均表示允许正常结束）。
- 一轮被中途打断、没有触发 Stop 时，`edited` 会留到下一轮，最坏多一次自查。

**观察记录（不含敏感命令正文，对应 P10 与密钥隔离）**：在**已经持有的同一把锁**里，往 `<cache>/observe.jsonl` 追加一行。文件权限 0600；超过 8 MiB 时用 `os.replace` 转存成 `.1`。只记改文件、命令、派活、验收、Stop、压缩这几类事件，不记读文件。**绝不记录原始命令行字符串或环境变量值**（防止带内联密钥的命令落入日志），每行仅记结构化脱敏字段：

```json
{"ts":0,"engine":"agy","event":"pre_tool","session":"<sha16>","tool":"edit_file","trigger":"edit_code|dispatch_subagent|verify_subagent|git_commit_push|danger|stop_after_edit|compact_resume|none","target":"<仓内相对路径 或 program名>","dict":"<abs>|null","would":"deny_first|deny_danger|continue_stop|block_stop|inject|mark_edited|pass_fresh|none","entries":["edit_code"],"rule":null}
```

**出错时一律放行**：最外层 `try/except` 返回安静输出；不访问网络；文件读取有大小上限；客户端设的超时沿用 5 s。

### 2.4 子代理开场按角色附条目（`rules.py` / `runner.py`）

- `rules.py:49`：签名改成 `discover_repo_rules(workdir, repo_root, role: str | None = None)`。当 `role` 有值，并且 `rule_dict.load_dictionary_for(workdir, repo_root)` 能找到字典时，对 `entries_for_role(role)` 的每一条追加一个 `DiscoveredRuleFile(kind="rule_dict_entry", path=<字典路径>, inline_content=f"[{id}]\n{body}")`。
- `rules.py:140` 的 `build_rules_preamble`：在入口文件那几段之后、`### Project Principles (TL;DR)` 之前，插入 `### Rule Dictionary Entries (role-specific)`。上限是 `ROLE_ENTRY_MAX_BYTES=2048`、`ROLE_ENTRIES_TOTAL_MAX_BYTES=8192`，用 `_allocate_fair_budgets` 和 `truncate_utf8` 分配。必读文件清单和固定红线段（`rules.py:20-27`、`:187-195`）不动。
- `runner.py:827`：改成 `discover_repo_rules(workdir, Path(task["repo_root"]), role=str(task["role"]))`，只改这一行。`reply_task` 每一轮会重建开场（见 F9），所以条目每轮都会重新附上。
- **没有字典的仓（包括 `mcp`）或 `role=None` 时，开场必须和现在逐字节完全一样**，S4 有测试钉住。
- 角色和条目的对应关系只在字典的 `roles=` 里，代码里不写任何角色名到条目的映射。

### 2.5 同步脚本 `sync_rules.sh` 的扩展

1. `FILES` 加上 `rule_dictionary.md`（沿用 `:33` 的加 `HEADER` 复制逻辑）。
2. 新增一个只用标准库的检查脚本 `01_shared_headers/rules/rule_dict_check.py`，由同步脚本用 `python3 -I` 调用；这个脚本本身不同步到兄弟仓。它有两个子命令：
   - `render-index <dict> <agents_md>`：把字典里 `index:start` 和 `index:end` 之间的内容，逐字节写到 `AGENTS.md` 对应标记之间。用 `os.replace` 原子写入。**`AGENTS.md` 里没有标记就报错退出，不自动插入**，避免改动其他段落（P5）。
   - `check <dict> <repo_root>...`，逐项检查：
     - (a) 字典里每个 `**X**` 都要逐字出现在来源文件里，可以是加粗开头的列表项，也可以是 `##`/`###` 标题的完整文本。来源文件 = `sources.files` 加上 `extra`。
     - (b) **仅扫描 `sources.files` 中列出的 4 个规则文件**（严禁 glob 整个 `rules/*.md`，避免把 `rule_dictionary.md` 自身扫进去导致自指失败）里每一条加粗开头的条款（F13 的正则，取第一个加粗段），要么被某个条目引用，要么出现在 `unmapped` 段里并写了原因。
     - (c) 各种标记、条目属性、`block_first` 白名单、`config` 结构合法，`id` 不重复；`deny[].entry` 和 `roles` 指向的条目都存在。
     - (d) 字典里没有 `## TL;DR` 和 `principle-card`。
     - (e) 各项字节上限（见 2.2）。
     - (f) 每个仓 `AGENTS.md` 标记中间的内容和字典的动作目录逐字节相同。
3. `:46-54` 的体积检查从 `-gt 16384` 改成 `-ge 12288`（脚本注释中明示依据：`agent-broker` `rules.py` 的 `INLINE_MAX_BYTES=12288`，超过该上限时子代理开场只能看到目录标题而非全文），报错信息相应改。
4. 写模式（不带 `--check`）：先复制文件，再对三个 `AGENTS.md` 各跑一次 `render-index`（`01_shared_headers` 自己的也要更新），最后跑一次 `check`。`--check` 模式跑原来的漂移检查，再加上第 2 点的 `check`（支持通过 `PROJ_ROOT` 环境变量指定三个仓的父目录，且 `--check` 模式下若任一预期目标仓目录或 `AGENTS.md` 缺失则直接退出码 1 报错，防止静默 `SKIP` 后假通过），任意一项失败退出码为 1。
5. `hft_zwy` 按 `hft_zwy/AGENTS.md:12` 的 Mac 镜像红线走：Mac 上脚本写出来的文件，要按它自己的镜像流程送到 NUC，再由使用者在 NUC 上提交。每次写都要先获使用者同意（P9）。

### 2.6 执行表

| T | 对应 S | 读/写 | 做什么 | 验证命令 | 回滚 |
|---|---|---|---|---|---|
| T0 | S0 补充 | 只读（已完成） | 已实测确认：(1) `origin/main` 三个 `AGENTS.md` 分别 4,949 / 7,853 / 7,579 B（距 12,288 B 均有 ≥ 4,435 B 余量）；(2) `origin/main` 四个规则文件共 120 条加粗条款（47/41/13/19）；(3) AGY `call_mcp_tool` 的 `Arguments` 为 JSON 对象字符串；(4) venv `agent_broker` 为 editable 指向 `src/` | 已验证通过 | R0：不需要 |
| T1 | S1 | 写草稿 | 在 `mcp/wip/rule_dictionary/` 里写 `rule_dictionary.draft.md`（严格以 `01_shared_headers` 的 `origin/main` 规则正文为准）、动作目录草稿、条款归属对照表，再走一遍 10 个场景。**等使用者逐条审（并同时确认 `wip/` 内 `.py`/`.sh` 脚本归入 `edit_code` 而 `.md`/笔记不拦）** | 用脚本核对草稿里每个 `**…**` 都能在 `origin/main` 原文逐字找到且 120 条全归属；场景走查结果写进计划 | R1：删除草稿文件 |
| T2 | S2 | 写测试 | 在 `01_shared_headers/rules/tests/test_rule_dict_check.py`（只用 `unittest`）里造齐各类情况：小标题缺失、条款漏归属、不自扫 `rule_dictionary.md` 自身、`unmapped` 合法、属性非法、`block_first` 越界、出现 `TL;DR`、超字节、动作目录不一致、`AGENTS.md` 没有标记。**先确认测试失败** | `python3 -I -m unittest discover -s <worktree>/rules/tests -v`（预期失败） | R2：删除这个测试目录 |
| T3 | S2 | 写实现 | 写 `rule_dict_check.py`，按 2.5 改 `sync_rules.sh` | 上面的 `unittest` 全部通过 | R3：撤回这两个文件 |
| T4 | S2 | 写并同步（要先获批） | (a) 先只读 `git -C /Users/hft/Proj/01_shared_headers diff origin/main -- rules/` 核查 Mac 本地未提交改动，区分“已入上游”与“仅本地”，将任何仅本地内容备份至 `/Users/hft/Proj/mcp/wip/rule_dictionary/backup_01_local_rules/`；(b) 经使用者确认方式后，基于 `origin/main` 干净工作树放入 `rule_dictionary.md` 与三仓 `AGENTS.md` 两行标记并跑同步；(c) `hft_zwy` 按镜像/NUC 正本流程同步对齐（清掉既有漂移） | `bash <01_wt>/rules/sync_rules.sh --check` 输出 OK；`wc -c` 三个 `AGENTS.md` 都 `< 12288`；在 `hft_zwy` 新开 AGY 和 Claude 会话，不让它读文件直接问“改脚本前要守哪几条”能答出动作目录 | R4：从备份恢复仅本地改动；删掉字典文件和三处标记段，重新跑同步 |
| T5 | S3 | 写测试 | `tests/test_rule_dict.py`：解析器、`classify_edit_path`（含 linked worktree 相对 `workspace_root`）、2.2 放行/拦截表每一行（含 `rm` 字面绝对前缀 + 后置变量/重定向/大括号放行、`rm -rf /*` 拒绝、git `--git-dir`、多行带 `#` 注释命令）、AGY 两层编码含 `Arguments` JSON 对象字符串。`tests/test_rule_dict_hooks.py`：4 类动作 + `verify_subagent`（`worktree_action(apply/discard)` / `agent-broker apply` 记 `edited`，`create_task`/`get_result` 绝不记 `edited`）× 2 客户端 × {第一次、保鲜期内、过期后、压缩后} × {无字典、条目缺失、config 损坏、状态损坏}；Stop 每轮最多一次；AGY `agy-pre-tool` 安静输出为 `{}`、`agy-stop` 安静输出为 `{"decision":"allow"}`；`observe.jsonl` 不含原始命令行；总开关三种来源；`enforce` 下旧模式在有字典仓静默、无字典仓照旧；锁 inode 不变；延迟预算；仓库名禁用检查覆盖 `rule_dict.py`/`rules.py`。**先确认测试失败** | `/Users/hft/Proj/mcp/.venv/bin/python -m pytest -q tests/test_rule_dict.py tests/test_rule_dict_hooks.py`（预期失败） | R5：删除这两个测试文件 |
| T6a | S3 | 写实现 | `src/agent_broker/rule_dict.py` | `pytest -q tests/test_rule_dict.py` 通过 | R6a：删除这个文件 |
| T6b | S3 | 写实现 | 按 2.3 改 `principle_hook.py`（`update_session`、4 个新模式、`_silent_output` 区分 `agy-pre-tool` 返回 `{}` 与 `agy-stop` 返回 `{"decision":"allow"}`、`verify_subagent`、运行模式判断、脱敏观察记录），更新文件头说明 | `pytest -q tests/test_rule_dict_hooks.py tests/test_principles_and_hooks.py` 通过 | R6b：撤回这个文件 |
| T7 | S4（T6a 完成后可以和 T6b 并行） | 写测试 | `tests/test_rule_dict_preamble.py`：每个角色（含 `planner`）各一条；linked worktree 下 `origin_root` 字典回退；总长度上限；无字典或 `role=None` 时与改动前逐字节一致；`reply_task` 第 2 轮也带条目。**先确认测试失败** | `pytest -q tests/test_rule_dict_preamble.py`（预期失败） | R7：删除这个测试文件 |
| T8 | S4 | 写实现 | 按 2.4 改 `rules.py` 和 `runner.py:827`；**前提**：若用 `hft_zwy` 真派 `implement` 验收，须在 T4 的字典与 `AGENTS.md` 标记已提交入 `HEAD`（或通过 `origin_root` 只读回退）且工作树干净后执行 | `pytest -q`（整套）通过；在 `hft_zwy` 真派只读/写入任务确认开场按角色带上对应条目 | R8：撤回这两个文件 |
| T9 | S5（要先获批） | 写配置 | 先把两份客户端配置备份成 `.bak.<日期>`。`hooks.json` 新增 `"rule-dictionary"`：`PreToolUse`（`"matcher":"*"`）调 `agy-pre-tool`，`Stop` 调 `agy-stop`。`settings.json` 新增 `PreToolUse` 调 `claude-pre-tool`、`Stop` 调 `claude-stop`。命令均用 `/Users/hft/Proj/mcp/.venv/bin/python /Users/hft/Proj/mcp/src/agent_broker/principle_hook.py <mode>`，`timeout` 5。往 `~/.cache/agent-broker-hooks/rule_dict_mode` 写 `observe`。旧配置不动。至少跑一天，并确认 AGY 正常权限弹窗与未安装新 hook 时行为一致 | 用 `jq` 按 `trigger`/`would` 汇总 `observe.jsonl`；抽 20 个节点；`.md`/`.txt` 等非代码笔记和计划文档（无论是否在 `wip/` 或 `issues/`）被拦次数必须是 0；`observe.jsonl` 无原始命令或密钥泄漏 | R9：放回备份配置，删掉 mode 文件 |
| T10 | S6 | 写开关 | 往 mode 文件写 `enforce`；先做一次 AGY 多 Stop hook 下 `continue` 合并冒烟（确认其他 named Stop hook 的 `allow` 不覆盖 `continue`），再跑完第 1 部分 S6 的 ①–⑤ 并留会话记录。第⑤项写 `legacy` 后重跑确认恢复旧卡 | 留存会话记录 | R10：写入 `legacy`（立即生效） |
| T11 | S7（要先获批） | 写文档 | 全局 `GEMINI.md` 和 `CLAUDE.md` 各加一句指路；`mcp/README.md` 和 `PLANNER_GUIDE.md` 写明现状 | `git diff --stat`；人工确认两个全局文件各只多一行 | R11：删掉加的那几行 |
| T12 | S8 | 只读 | 按三问自查，写自检记录；单列主对话可见行为变化：“保鲜期内第一次退回一次”“改代码或验收子代理后结束前多跑一轮自查（并列 Stop 通知 hook 也会触发一次）” | 完整一轮零发现 | — |

---

### 双路评审记录

- **收敛趋势**：
  - **R1**（`t-8bb164cc4a`：`MiniMax-M4` 0/3/5 + `claude-opus-5-5` 0/4/9，去重后 **0 P0 / 5 P1 / 12 P2**）→ 全部吸收写入 v2；
  - **R2**（`t-e7cb1f0cb1` `MiniMax-M4` **0/0/4 收敛** + `t-bba0de4f40` `claude-opus-5-5` **0/1/5**）→ 修复 AGY `agy-pre-tool` 安静输出改回 `{}` 及全部 R2 P2 写入 v3；
  - **R3**（`t-bba0de4f40` `claude-opus-5-5` **0/0/2 收敛**）→ 补完 2 处措辞同步，**双路评审 0 P0 / 0 P1 正式收敛**。

| 轮次 | 问题 | 分级 | 采纳 | 处理说明 |
|---|---|---|---|---|
| R1 | `rm_literal_abs` 正则 `^/[^$`]*$` 与缺少 `whitespace_split=True` 永久误拦合法的前置字面路径 + 后置变量/重定向（且漏拦 `rm -rf /*`） | P1 | 接受 | 改用 `whitespace_split=True` + 剥离 shell 重定向 + 仅约束首段字面绝对前缀 `^/(?!\.\.(?:/|$))[^/$`~*?\[{]+(/|$)`，补全正反例测试 |
| R1 | Stop 自查漏掉 Part 1 的“验收过子代理结果”（主对话只调 `worktree_action(apply)` / `get_result` 时不触发） | P1 | 接受 | 新增 `verify_subagent` 记 `edited`（收窄至 `worktree_action(apply/discard)` 与 `agent-broker apply`，绝不在 `create_task`/`get_result` 记 `edited`） |
| R1 | T9 验收写“`.md` 和 `wip/` 被拦 0 次”与分类器把 `wip/**/*.py`/`*.sh` 算代码矛盾 | P1 | 接受 | T9 修正为“`.md`/`.txt` 等非代码笔记计划被拦 0 次”，并在 S1 审稿时向使用者明示 `wip/` 下脚本按代码处理 |
| R1 | T4 未交代 Mac 本地 `01_shared_headers` 既有未提交修改与 `origin/main` 对齐步骤及回滚 | P1 | 接受 | T4 补齐 diff 分类 + 备份仅本地 hunk 到 `wip/` + 基于 `origin/main` 干净工作树同步 + R4 恢复备份 |
| R1 | linked worktree 子代理在未提交 `HEAD` 前看不到字典；且 `classify_edit_path` 应相对 `workspace_root` | P1 | 接受 | `load_dictionary_for` 补 `origin_root` 只读回退且保留 `workspace_root`；T8 明示真实 `implement` 验收前置提交条件 |
| R2 | AGY `agy-pre-tool` 静默输出 `{"decision":"allow"}` 会主动自动批准全部工具调用（绕过 AGY 权限弹窗并破坏 `legacy`/`observe`） | P1 | 接受 | `agy-pre-tool` 静默/异常输出改回 `{}`（仅 `agy-stop` 保留 `{"decision":"allow"}`），T9 增加权限等价检查 |
| R2 | T9 `observe` 期无法验证 Stop `continue` 合并；`get_result` 轮询会误置 `edited`；`shlex` 默认 `#` 注释吃掉后续命令；`sync_rules.sh --check` 缺仓会假通过；AGY `stepIdx` 独立无需 `blocked_step` | P2 | 全部接受 | 合并冒烟挪至 T10；`verify_subagent` 收窄为 `worktree_action(apply/discard)` + `agent-broker apply`；step-1 剥词首 `#` 且 `lexer.commenters=""`；`--check` 缺仓失败且支持 `PROJ_ROOT`；移除 `blocked_step` |
