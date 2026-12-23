# 让计划审核真正守住原则（计划）

状态：第 1 部分已定案，审核中。

## 第 1 部分：目的、方向、逻辑步骤

### 目的

计划第 1 部分是给人看的，只讲目的、方向、逻辑步骤，一页以内，不带技术细节。现在的审核守不住这一条，也守不住别的原则。这份计划要让审核真正守得住，不靠作者自觉，也不靠审核模型自觉。

### 原因验证

上一份草稿的第 1 部分写到约一万字，满是技术细节，审了 7 轮，没有一路指出来。查这 7 轮的记录：

没人指出，有三个原因：

1. 审什么，照的是作者自己挑的原则清单。证据：那份清单有 14 条，没有「第 1 部分不带技术细节、一页以内」这一条；反方（专门查有没有违反原则的那一路审核）每一轮都只照这 14 条打勾。
2. 审核方手里的规则只有标题。证据：发给审核方的规则目录里，这一条只抄了标题「两段式计划」；「不放代码、命令，一页以内」写在正文里，目录没有抄。
3. 有一路审核看出来了，却自己判成小问题放过。证据：第 5 轮 GLM 的思考记录里写着规则要求第 1 部分不放代码、篇幅远超一页，最后它把这条列成次要问题。

越改越长，有一个原因：

4. 审核方拿实现上的问题打回第 1 部分，作者往里加细节来回应。证据：多轮审核意见是翻了源码之后提的实现问题，作者每答一条，第 1 部分就长一截。

再往下一层：整个过程没有一道不靠自觉的关。证据：第 2 部分已经过审的 73 份计划里，有 34 份没有第 1 部分的审核记录。

排除的解释：不是规则没写，规则正文明写着「不放代码、命令或正则」「给人审的部分一页内」；也不是模型都看不出来，第 3 条里就有一路看出来了。

### 口径复述

使用者 2026-12-23 定了五条口径，各举一个例子：

- **什么算技术细节**：讲「做什么」不算，讲「怎么实现」算。「程序记下第 1 部分通过之后有没有被改过」不算；「在审核记录里加一栏存指纹」算，哪怕里面一个英文词都没有。拿不准就问：不懂这套代码的人看得懂这句话吗？
- **不用加细节来回应审核**：审核问「怎么判断第 1 部分被改过」，正确的回应是把它记到「留给第 2 部分」，不是在第 1 部分里写判断办法。
- **一页**：原则快照之前的全部内容合起来不超过 3000 字，只数汉字、英文字母和数字，不数标点和排版符号；末尾的原则快照不算。字数由统计工具来数，谁也不自己估：这份计划有人估成一页半，工具数出来不到三千。
- **编号不改、不重用**：第 12 条删了，12 这个号永远空着；第 7 条拆成两条，原来的要求留在 7，拆出来的排到最后拿新号。
- **使用者当面同意的最大，但要有原话**：使用者说过「这份计划可以不写回退办法」，这句原话在对话记录里对得上，反方照样判违反，但这一条放行。AI 写一句「使用者已同意」不算原话；使用者一句笼统的「我同意你的决定」也不算说到了这一条，都不放行。

### 方向

| 做法 | 结论 | 理由 |
|---|---|---|
| 审什么由规则库决定；规则只有编号和正文，审核方自己读正文 | **采用** | 消除原因 1、2 |
| 程序数得出来的由程序查；审核模型只回答事实，轻重事先定死 | **采用** | 消除原因 3 |
| 审第 1 部分不收实现问题；作者不准用加细节来回应 | **采用** | 消除原因 4 |
| 审计划分三路：两路查逻辑和真 bug，一路反方专查原则 | **采用** | 两种查法不一样，分开各查各的 |
| 第 1 部分没通过，后面不往下走 | **采用** | 补上那道不靠自觉的关 |
| 新的审核先考试，考过了才启用 | **采用** | 上一套审核从没验证过抓不抓得到 |
| 再加提醒文字 | 不采用 | 规则正文早就写了，没拦住 |
| 让作者给每一步贴原则编号 | 不采用 | 还是作者说了算，漏贴查不出来 |

### 逻辑步骤

改之前：审什么作者定，轻重审核模型定，第 1 部分审不审没人管。改之后：审什么规则库定，轻重使用者定，第 1 部分不通过走不下去。

1. **拆规则。** 规则库里一大段管好几件事的，拆成一条只管一个要求。为什么：一条里有好几个要求，审核方答其中一个就能交差。
2. **编号，去标题。** 每条规则只有编号和正文，引用规则的地方只写编号。编号定下就不改，以后只改正文；删掉的编号留空，不重用；以后再拆出来的拿新号，引用旧号的地方一起补上新号。为什么：有标题，审核方就只看标题。
3. **改掉和新做法对不上的旧规则。** 审核默认跑三路；查原则以规则库为准，不再以作者的原则快照为准；违反原则算多重，照第 4 步的表，不再一律算最重；只剩一路能跑时不再自动算通过；审核发现第 1 部分要改，只有动到目的、方向、逻辑步骤或使用者定的口径才找使用者；逻辑问题要讲怎么发生，原则违反不用。这些跟着新审核一起启用，一起关掉，条文里写明只管启用之后的新计划。另有两处：「不带技术细节」补一句「换成中文说也不行」，「一页」写明是 3000 字和怎么数；这两处只管新计划，和第 1、2 步的改动一样，给使用者看过就生效，不跟着关。为什么：规则和程序说法不一样，两头会对不上。
4. **定一张表。** 每条规则标明：在哪个环节查，程序查还是审核查（可以两边都查），违反了是不是必须改。表由使用者定；没标的规则一律由反方查，违反了必须改。为什么：轻重事先定死，审核模型就没有放过的余地。
5. **程序先查。** 送审第 1 部分时，程序查原则快照之前的全部内容：字数用统计工具数，超过一页就退回；出现文件名、命令、代码也退回。退回的不送审核，每一轮都查。作者和审核方也用这个工具。为什么：数得出来的东西不该靠模型判断。
6. **两路正向查逻辑和真 bug。** 提 P0（结构性问题）、P1（重要问题）要讲清真实情况下怎么发生。看到违反原则的也要报，格式和核对办法都和反方一样，不用讲怎么发生。为什么：反方只有一路，多两双眼睛。
7. **反方查原则。** 反方拿到这个环节的规则编号，自己读正文，逐条回答守住、违反还是用不上，每条都引出规则原句：说计划里有某句话的，引出计划原句；说计划里没有的，写明查了哪些地方；答用不上的，写理由。原则快照里使用者单独为这份计划定的口径，反方也逐条查。判违反时把看到的地方都列出来。漏答的，引的规则原句或计划原句在原文里找不到的，该写的查过的地方、理由缺了的，让它只补这几条；补不上，这一路才作废。为什么：要引原句，就没法只看编号不读正文。
8. **怎样算通过。** 两路正向都是 0 个 P0、0 个 P1，并且三路里没有任何一路报出「必须改」的违反，才算通过；照第 9 步放行的和异议成立的不算在内。任何一路缺席或作废，别的路结果留着，换模型重跑这一路，不占轮次；能换的都试过还不行，停下告诉使用者，不算通过。轮次上限照现在的规则，到了上限停下找使用者；通过之后又改而重新送审的，轮次重新算。为什么：不能缺一路也算过，也不能没完没了地重跑。
9. **怎么改，怎么提异议，怎么破例。** 违反了要不要改照第 4 步的表，审核模型不能改轻重。只改写法的，作者直接改；要动目的、方向、逻辑步骤或使用者定的口径的，回使用者定。作者认为判错了可以提异议，由另一个模型只核对这一条：和原判一样，照原判改；和原判相反，交使用者定。异议成立之后相关内容没再改，就不再重判。使用者当面同意过的，附上原话：原话在对话记录里对得上，并且由作者以外的一方核对过它说的就是这一条，才放行；拿不准就问使用者。第 5 步程序退回的，也照这两条路走。为什么：判错了要有出口；使用者亲口定的事不该被卡住，但不能凭作者一句话放行。
10. **实现问题留给第 2 部分。** 审第 1 部分时提出的实现问题记下来，不算没通过；审第 2 部分时逐条核对解决了没有。是不是实现问题，两边说法不一样时走第 9 步的异议。作者回应审核时不往第 1 部分加细节：加在快照之前的，第 5 步或第 7 步拦下；末尾的原则快照只放原则、口径、出处和旧代码冲突，夹带了方案细节，第 7 步反方判违反。为什么：消除原因 4。
11. **第 1 部分没通过，不收第 2 部分的送审。** 通过之后只要改过，就重新查；没重新通过之前，后面的改动不合入主仓，派活照常不拦。只改进度状态不算改过。为什么：现在近一半的计划是跳过第 1 部分做下去的。
12. **考试。** 启用前程序和审核分开考。反方考四种题：上一份草稿，一页以内但把细节写成中文的计划，违反别的原则的计划（其中有该写没写的），合格的计划。正向考逻辑有漏洞和合格的计划，各考各的。按题算，一个模型一个模型地考：该判出来的有一份没判出来，或者把合格的判错超过使用者定的限度，这个模型就不用；考过的模型不够排三路，不启用。启用后程序定期自动再考，差的换掉。为什么：管不管用要拿有标准答案的题验，不能靠相信。
13. **启用和关掉。** 只管启用之后的新计划；出问题随时关掉新审核，回到现在的做法，第 3 步里跟着启用的规则一起退回，编号不退。为什么：在途的旧计划不该被新规矩卡住。
14. **对照计划三问自查**：要求都做了吗，有没有多做，有没有偏差。

### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）

每条：类别 ｜ 来源 ｜ 本计划口径与判定 ｜ 旧代码冲突。「交接文档」指 `wip/HANDOFF.md`；规则文件都在 `/Users/hft/Proj/01_shared_headers/rules/`；设计原则指 `/Users/hft/Proj/hft_zwy/doc/05_design_principles.md`。

- **P1** 表达 ｜ 使用者 2026-12-23「第一部分就是給人看的，加了技術細節就是不行，不能放過」；`01_collaboration_and_plan.md:77`「不放 `file:line`、代码、命令或正则」。｜ 出现一处即退回，没有「次要问题」这一档；换成中文说也算。｜ 冲突：现在没有任何检查；规则正文没写「换成中文也不行」。
- **P2** 评审 ｜ 使用者 2026-12-23「回覆審查的時候，用細節去塞進第一部分來解決審查的疑問，是完全不可取的行為」。｜ 审第 1 部分的实现问题不算未通过；回应后第 1 部分出现技术细节即退回。｜ 冲突：现行审核任务书不分层，实现问题可以打回第 1 部分。
- **P3** 规则库 ｜ 使用者 2026-12-23「規則只是一個引用，反方應該自己去拿到規則的原文。規則連標題都不應該有，規則應該只有編號和正文」。｜ 规则库与所有引用处零标题；反方每条回答引出规则原句。｜ 冲突：`rules/` 各条带加粗标题；`rule_dictionary.md` 只列标题。
- **P4** 表达 ｜ 使用者 2026-12-23「整個邏輯步驟必須卡在一頁內」「兩千個字差不多…覺得三千個字合理」「文字不包括最後一段…原則快照並不算在文字的限制裡」「可以讓這個計劃再加個小小的字數統計工具」；`01_collaboration_and_plan.md:77`「给人审的部分一页内」。｜ 原则快照之前的全部内容合计不超过 3000 字，只数汉字、英文字母、数字；快照不算；作者、程序、审核方用同一个统计工具。｜ 冲突：现在没有检查，也没有统计工具。
- **P5** 流程 ｜ 交接文档第 3 节第 1、2 条（效果优先；零额外操作）。｜ 启用后使用者不用敲任何口令，考试和检查都由程序自动做。｜ 冲突：无。
- **P6** 评审 ｜ 交接文档第 3 节第 4 条（三路；正向优先 Opus 加 Neon；反方优先 MiniMax / GLM / DeepSeek / Codex；Fable 只在使用者点名时用）；使用者 2026-12-23「你不需要關心neon和sub agent的細節，就讓agent broker自己決策」。｜ 自动分路里永远不出现 Fable；三路分工固定，具体用哪个模型由 `agent-broker` 按可用情况定。｜ 冲突：`02_execution_and_git.md:42,51` 写的是两路、顺位 Codex 在前、只剩一路自动降级，逻辑步骤第 3 步改写；程序现在只支持两路。
- **P7** 评审 ｜ 交接文档第 3 节第 5 条；`02_execution_and_git.md:57`「提任何 P0 / P1 前必须先自证在真实生产条件下具体怎么触发」。｜ 逻辑问题和 bug 照 `:57` 原样；原则违反不用给触发链条，引出规则原句和计划原句即可，哪一路报的都一样。｜ 冲突：`:57` 没有区分这两种情况，第 3 步补上。
- **P8** 兼容 ｜ 交接文档第 3 节第 8 条 1A；`01_collaboration_and_plan.md:40` 新旧版本同时在跑。｜ 启用时间点之前已送审过的计划照旧办法放行；关掉新审核后回到现在的做法。｜ 冲突：无。
- **P9** 红线 ｜ `backbone.md` 第 11 条（不加锁；不经批准不提交、不合并、不推送；第 2 条定下的目的、方向、逻辑步骤 AI 不自己改）；交接文档 4.3（宿主个人全局文件先给使用者看 diff）。｜ 全部改动零新增锁；提交前逐文件获批；规则库改动、打开开关、个人全局文件都等使用者点头。｜ 冲突：无。
- **P10** 范围 ｜ 交接文档第 3 节第 6、7 条。｜ 写码带原则、合入前核对代码不在本计划，等本计划启用并考过后另开；届时两条原样沿用；本计划第 11 步只拦合入主仓，不拦派活，与 `backbone.md:29`「没有审核收敛的计划，代码改动不合入主仓（隔离工作区里可以先试）」一致。｜ 冲突：无。
- **P11** 规则库 ｜ 使用者 2026-12-23「規則庫必須全部改成編號，把短標題去掉…編號一次定下就不能再改了，我們只能改內容。如果刪除了規則，這個編號就是空，不能重用」「拆開很簡單，不會跟這個矛盾。編號是編號」。｜ 任何一次改动前后，同一个编号指的是同一条规则或者是空；拆出来的拿新号。｜ 冲突：现在只有 `backbone.md` 的 11 条有编号，其余规则没有编号，靠标题互相引用。
- **P12** 流程 ｜ 使用者 2026-12-23「你來主導這個吧，修改吧」「其他，我同意你的決定」「你全程推進這個事情」「只要第一部分定下來，第二部分都是技術問題，我也不會參與決策了」。｜ 审核提出的逻辑步骤层面的修补由主对话定并记在本快照；第 2 部分和实现不拿技术问题问使用者；P9 的红线不在授权之内。｜ 冲突：无。
- **P13** 评审 ｜ `01_collaboration_and_plan.md:25`、`02_execution_and_git.md:52`「评审以原则快照与第 1 部分逻辑步骤为固定准绳」。｜ 查原则这一路的准绳换成规则库；快照只留本计划特有的口径，反方也逐条查。第 3 步改写这两条。｜ 冲突：两条原文与本计划相反。
- **P14** 评审 ｜ `02_execution_and_git.md:54,58`、`01_collaboration_and_plan.md:24,28,49`（违背设计原则算 P0；0 个 P0 且 0 个 P1 即收敛；轮次上限常规 3 轮、大规模 6 轮）。｜ 逻辑和 bug 沿用 P0、P1；原则违反的轻重改由第 4 步的表定；通过另加「三路没有必须改的违反」；本计划跨 `mcp` 与共享规则库，按大规模 6 轮算；任何一路作废或缺席重跑不占轮次。｜ 冲突：五处原文没有这些区分，第 3 步改写。
- **P15** 流程 ｜ `backbone.md:13`、`01_collaboration_and_plan.md:23,25`、`02_execution_and_git.md:52`「审核发现第 1 部分要改，回使用者」；使用者 2026-12-23 看过第 9 步「只改写法的作者直接改；要动目的、方向、逻辑步骤的回使用者定」后说「第九個，我同意」。｜ 动目的、方向、逻辑步骤或使用者定的口径回使用者；只改写法不回。｜ 冲突：原文不分这两种，第 3 步改写。
- **P16** 事实 ｜ `01_collaboration_and_plan.md:35,58`；设计原则 G「先验证机制再断言」「问题进计划之前先核实前提」。｜ 原因验证每条带证据；数字出处：交接文档 4.1（73 份里 34 份）、第 2 节（14 条清单、目录只抄标题、第 5 轮 GLM 记录）。｜ 冲突：无。
- **P17** 表达 ｜ `writing_and_glossary.md:16`「单列口径复述节，自拟具体例子并推出边界」。｜ 第 1 部分有口径复述一节，五条各一例。｜ 冲突：无。
- **P18** 表达 ｜ `01_collaboration_and_plan.md:64,66,67,68,70`、`writing_and_glossary.md` 禁用词表。｜ 全篇大白话，coding 术语留英文，术语首次出现先解释，每步写为什么。｜ 冲突：无。
- **P19** 工具 ｜ `01_collaboration_and_plan.md:86,87`；设计原则 G「还要再做的手工操作同时编成能重跑的命令」。｜ 程序数得出来的由程序查；字数统计和定期考试都是能重跑的工具。｜ 冲突：无。
- **P20** 流程 ｜ 设计原则 G「决定权分层」「交活前三问」；`01_collaboration_and_plan.md:82`。｜ 那张轻重表、规则改动、考试的误判限度由使用者定；逻辑步骤以三问自查结尾。｜ 冲突：无。
- **P21** 流程 ｜ 使用者 2026-12-23「意見相反，就讓人決定唄」。｜ 异议复核与原判相反才交使用者；一致就照原判改。｜ 冲突：现在没有异议这一步。
- **P22** 流程 ｜ 使用者 2026-12-23「人當面同意的計劃，或者規則，或者加入新的規則，永遠是最高優先級。但是一定要有原話的記錄」；`backbone.md:4`「使用者当场说的话…为准」。｜ 附了原话、在对话记录里对得上、且由作者以外的一方核对过原话说的就是这一条，才放行；AI 转述和笼统的同意都不算。｜ 冲突：现在没有地方记原话。
- **P23** 测试 ｜ `02_execution_and_git.md:7`「任何行为改动先写计划，失败测试先于修复落地」、`:10`「使用者拍板某行为后先加测试固定再继续」。｜ 每道新检查先写会失败的测试再实现；使用者定的口径（一页的数法、编号不重用、原话放行等）各有测试固定。｜ 冲突：无。
- **P24** 文档 ｜ `01_collaboration_and_plan.md:85`「改 README 已写明的语义/命名/取值先带理由交使用者」、`:94` 共享规则改完同步兄弟仓。｜ 交接文档 4.3 列的说明文档和三仓入口文件跟着改，改动和规则库一起给使用者看。｜ 冲突：这些文档现在写的是两路审核。

<!-- plan-part1-end -->

## 第 2 部分：执行技术细节

写法约定：「新审核」指第 1 部分定的三路审核，程序里的方案名是 `triple`；「旧办法」指现在的两路审核，方案名是 `legacy`。`src/…` 都相对 `mcp` 仓根目录，`rules/…` 都相对 `01_shared_headers` 仓根目录。标「暂定」的数集中在「留给使用者定的数」一节，实现时都是配置项。

### 一、已核实事实表

核实时间 2026-12-23 17:37–17:50 HKT。`mcp` 仓基线 `5c8f6ca`（源码与 `62f3bff` 相同），`01_shared_headers` 仓基线 `70433ed`。

#### 1.1 计划审核现在怎么跑

| 位置 | 结论 |
|---|---|
| `src/agent_broker/plan_review.py:32,261` | 正文结束标记按整行匹配；指纹是标记之前全部原始字节的 SHA-256，第 1、2 部分合在一起算，顶部状态行也算在内。只改状态行，指纹就变 |
| `plan_review.py:402` | 每一路只认最终回答里独占一行的 `PLAN_REVIEW_RESULT P0=… P1=… P2=… 同类问题=… 根源消灭=…`，没有任何逐条核对规则的结构 |
| `plan_review.py:513,597-600` | 收敛判断写死两路：`dual` 要 2 路，其余要 1 路；只剩一路时也能收敛 |
| `plan_review.py:642` | 审核任务书的附加段不分第 1、2 部分，也没写「第 1 部分不收实现问题」 |
| `plan_review.py:875-1048,1527` | 合入检查只查第 2 部分最近一轮；没有第 1 部分记录只在提示里带一句，不拦 |
| `plan_review.py:1425` | 任务书固定行 `计划路径：`、`审核部分：` 缺一个就判写错 |
| `src/agent_broker/runner.py:718` | `create_task` 对审核角色收 `plan_path`、`plan_part`，在这里算好绑定 |
| `runner.py:1180-1318` | `ensure_plan_review_before_run` 开跑前补绑定。旧 MCP 会话只写固定行、不传参数，也会走到这里。送审检查放在它后面，新旧会话都管得到 |
| `runner.py:1331-1383` | 所有审核角色统一加「P0/P1 必须给出生产触发链条」一段 |
| `runner.py:1472-1777` | `_run_dual_review_turn`：各路子任务用同一份 prompt，各起一个 `agent-broker run <子任务> 1` 进程，等全部结束再合并。没有补跑 |
| `runner.py:1856-1893` | 进两路的条件：`review_policy.yaml` 的 `fanout == 2`、没有点名模型、顶层任务、只读 `review` 池。这里没有排除带 `source_task_id` 的代码评审，所以代码评审也走两路 |
| `runner.py:2217` | 存进结果的结论只留前 3000 字符。反方逐条回答远超这个长度，要另存全文 |
| `src/agent_broker/adapters/base.py:188`；`agy.py:596`、`claude.py:619`、`codex.py:442`、`minimax.py:411` | 不截断的最终回答在 `final_reply_text` 里；`glm.py:493`、`kimi.py:485`、`anthropic_compat.py:500` 都交给 Claude 的解析器，也会填。T10 另写测试固定 |
| `src/agent_broker/db.py:227-249` | `plan_reviews` 一轮一行，各路结果在 `lanes_json`；没有第 1 部分单独的指纹，没有轮次、规则版本 |
| `db.py:319-346,2619-2652` | 现有总开关存在 `runtime_flags` 表：`plan_gate.enabled` 和 `plan_gate.shared_rule_dictionary_path` |
| `db.py:381-470` | 取「某计划某部分最近一轮」的查询，新审核照用 |
| `db.py:1330-1410` | `reply_task` 不排斥子任务，子任务可以续第 2 轮并沿用原会话。补答可以直接用它 |
| `db.py:2450-2521` | `claim_dual_review_turn` 给所有子任务写同一份 prompt，事务里只创建一次 |
| `src/agent_broker/router.py:412,1262,1296` | 有 `is_fable_worker`、`canonical_model_family`；`route_turn_fanout` 只枚举二元组 |
| `src/agent_broker/config.py:953-971` | `load_review_policy` 只收 `fanout` 一个键，值只能是 1 或 2。新审核不能靠改这个文件启用 |
| `config.py:1263-1290` | 已有可选伴随文件的先例：`planner_policy.yaml` 不存在就用默认，旧进程不读它 |
| `src/agent_broker/git_ops.py:321,476`；`principle_hook.py:580,647` | 合入事务和 hook 都调同一个 `evaluate_apply_plan_gate`，改一处两边都生效 |
| `src/agent_broker/analytics.py:1650,3052,4061`；`dashboard.py:662-673,1346-1359` | 两处配对统计只认恰好 2 路，三路的轮次会被整轮跳过；轮次统计只认 `dual` 和 `single` |
| `src/agent_broker/rule_dict.py:958-984`；`rules.py:142-157` | hook 提醒和任务开场贴的是字典条目原文。字典改成只写编号后，不改程序就只会贴出一串数字 |
| `src/agent_broker/mainchat.py:67-75,294-315` | 已有四种主对话记录的默认目录，以及收集子代理会话 ID 的函数，查使用者原话时直接用 |
| `~/.config/agent-broker/config.yaml:370-388` | 线上审核池顺序：`minimax_acc01` → `codex_acc01` → `minimax/glm/deepseek` → `agy_opus/neo/opus`。Opus 和 Neon 在最后一档，和正向优先的口径相反 |

#### 1.2 规则库现状

| 位置 | 结论 |
|---|---|
| `rules/backbone.md` | 有 1–11 号，每条都是加粗句开头；第 10 条下 5 个子项、第 11 条下 12 个子项没有自己的编号；文内互相引用「第 2、3 条」「第 4 条」「第 11 条」和末尾的优先顺序 |
| `rules/01…md`、`02…md`、`03…md`、`writing_and_glossary.md` | 列表条目分别 62、51、17、19 个，都是「加粗标题 + 正文」，一条里常有好几个要求。例如 `01…md:77` 一条里至少有一页、原因验证、大白话、不放代码、附快照五个要求 |
| `rules/rule_dictionary.md:6-22,26-275` | 动作目录和 14 个条目全靠加粗标题引用规则 |
| `rules/rule_dict_check.py:62-64,364-397` | 检查工具靠加粗标题核对引用，去标题后这两项检查要换成按编号查 |
| `rules/cases/check_cases.py:76-94` | 考题检查同样靠标题 |
| `rules/sync_rules.sh` | 支持用 `PROJ_ROOT`、`MCP_ROOT`、`CLAUDE_MD` 指到别处，隔离测试不用碰真实文件；`backbone.md` 会写进三仓 `AGENTS.md` 和 `~/.claude/CLAUDE.md` |
| `01_shared_headers` 主仓 | 有一个未跟踪的软链接 `01_shared_headers`，指向 `agent-broker` 的工作区目录。工作区因此不干净，`agent-broker` 的写任务会被拒绝建单（`runner.py:849-852`） |
| `websocket_pb`、`hft_zwy` 的规则副本 | 内容和正本一致。`websocket_pb` 那份还没提交，同步前先由主会话处理 |

第 3 步要改写的旧条文，按本轮核实的行号：

| 文件 | 行 | 现在写的是什么 |
|---|---|---|
| `rules/backbone.md` | 13 | 审核发现第 1 部分要改就停下找使用者，没区分只改写法 |
| `rules/01_collaboration_and_plan.md` | 14、23、24、25、28、29、30、49、50、77、78 | 准绳是原则快照；交 Codex 评审；收敛标准；改第 1 部分回使用者；一页和不放代码的原文 |
| `rules/02_execution_and_git.md` | 42、51、52、54、57、58、59 | 两路和模型顺位；以快照为准绳；违背设计原则算 P0；举证要求；收敛和轮次；记录格式 |
| `rules/rule_dictionary.md` | 13、134、135、136、137、138、147 | 引用上面这些条目，写明评审准绳 |
| `01_shared_headers/AGENTS.md`、`hft_zwy/AGENTS.md`、`websocket_pb/AGENTS.md` | 68、50、50 | 手写的两阶段流程和模型顺位 |
| `mcp/README.md` | 22、62、67、135 | 自动双路审核、模型表、双路降级、角色说明 |
| `mcp/PLANNER_GUIDE.md` | 9、30 | 自动两路及顺位 |
| `~/.claude/CLAUDE.md`、`~/.gemini/config/GEMINI.md` | 62、19 | `auto dual-review` 及顺位 |

和交接文档对不上的一处：交接文档列了 `REQUIREMENTS.md:192`，本轮核实这一行讲的是代码评审和合入的绑定，和计划审核几路无关，不改。`REQUIREMENTS.md:34-36` 写的是评审池第一梯队，是早期需求原文，也不改，只在 `README.md` 写新行为。

#### 1.3 数据和实测

| 事项 | 结论 |
|---|---|
| 线上开关 | `plan_gate.enabled=1`，共享字典路径已配好（只读打开 `state.db`） |
| 第 1 部分缺审 | 重新算过：第 2 部分收敛的计划 73 份，其中 34 份没有任何第 1 部分记录。算法：`plan_reviews` 按「仓 + 相对路径」去重，取第 2 部分 `converged=1` 的集合，减去有第 1 部分记录的集合 |
| 上一份草稿找得回来 | 从 `/Users/hft/.local/state/agent-broker/logs/t-1cbf2c2c94_t1_a-dbfdff006c.log` 里的读文件结果逐行还原，得 29311 字节、105 行，SHA-256 前 12 位 `703ae204262d`，和 `plan_reviews` 里第 7 轮记录的指纹完全一致。第 6 轮的稿子同样能从 `t-cfd21f53bf_t1_a-445d2f98bc.log` 还原，指纹 `9fb28d8672ff` 一致。git 历史里没有这份草稿 |
| 字数统计小样 | 当前第 1 部分快照之前 2997 字；上一份草稿快照之前 8650 字 |
| 「文件名、命令、代码」判定小样 | 当前第 1 部分 0 处命中；专门写的合格词表（模型名、P0/P1、BTC/USDT、TCP/IP、v2.0、Node.js、A/B、24/7、agent-broker、macOS、single-writer 等）0 处命中；上一份草稿命中两百多处；专门写的 7 行违规写法全部命中 |
| 使用者原话查得到 | Claude 主对话记录 `/Users/hft/.claude/projects/-Users-hft-Proj-mcp/316ae48e-….jsonl` 里，使用者亲手输入的消息带 `origin.kind="human"`。拿第 1 部分快照里的 4 句原话去查，每句都恰好命中 1 条 |
| 其他主对话记录的格式 | `agy` 在 `/Users/hft/.gemini/antigravity-cli/brain/<会话>/.system_generated/logs/transcript_full.jsonl`，使用者消息是 `source=USER_EXPLICIT`、`type=USER_INPUT`，正文包在 `<USER_REQUEST>` 里；Codex 在 `/Users/hft/.codex/sessions/`，使用者消息的 `content_item_kinds` 含 `user.text`。两种都已看过真实文件 |
| 反方一次能答多少条 | GLM 试审一次答完 60 条，首轮用时 36.1 分钟，之后几轮 2.3–13.7 分钟；MiniMax 首轮 20.3 分钟；Opus、Neon 正向一轮 1.3–9.8 分钟 |
| 测试环境 | `mcp` 仓收集到 996 个用例；`tests/test_plan_reviews.py` 加 `tests/test_dual_review.py` 27 个通过；`rules/tests` 106 个通过 |
| 测试容易测错代码 | `/Users/hft/Proj/mcp/.venv` 是可编辑安装，指向主仓源码。`pyproject.toml:29` 的 `pythonpath=["src"]` 只管测试进程自己，测试里再起的子进程会用到主仓代码。所有测试命令都要带 `PYTHONPATH=<工作区>/src` |

### 二、硬限制

1. 全部工作在功能分支和隔离工作区里做。不提交到主分支，不合并，不推送。`/Users/hft/Proj/mcp` 主仓目录是正在运行的 `agent-broker` 的代码目录，实现步骤不许直接改它。
2. `01_shared_headers` 规则库的改动只备好、不生效。打开新审核的开关、改 `~/.claude/CLAUDE.md` 和 `~/.gemini/config/GEMINI.md`，都只备好改动给使用者看，不动原文件。
3. 严禁修改：`~/.claude/settings.json`、`~/.gemini/config/hooks.json`、`~/.config/agent-broker/review_policy.yaml`、线上 `~/.config/agent-broker/config.yaml`、线上 `~/.local/state/agent-broker/state.db`（只能只读打开）。测试一律用临时目录里的配置和数据库。
4. 不加任何锁（`mutex`、文件锁等）。需要「只能有一个人做」的地方，用现有的 SQLite `BEGIN IMMEDIATE` 事务加条件更新。
5. 不用 `sudo`。
6. 不另起新工具，不叠第二层开关。总开关仍是 `plan_gate.enabled`；新审核的标记是同一张表里的方案值，只在总开关打开时有意义。
7. 派活永远不拦。代码评审（带 `source_task_id` 的，以及没有绑定计划的审核）一行都不改，仍走两路。
8. 自动分路里永远不出现 Fable，三路、异议复核、原话核对、考试都一样。
9. 测试统一用 `/Users/hft/Proj/mcp/.venv/bin/pytest`，带 `PYTHONPATH`。测试文件之间没有依赖，按文件分组同时跑。
10. `hft_zwy` 本机 `.git` 只读，只产出补丁文件，提交由主会话经 NUC 处理。
11. 删除命令红线：
    - 每条 `rm` / `rm -rf` / `find -delete` / `git clean`（含脚本内）必须以一眼能认出目标目录的**字面绝对路径前缀**开头，前缀里**绝不出现变量、`~`、通配符或命令替换**（变量只放前缀之后）。
    - 删除前先 `ls` 确切目标；绝不放进 `bash -c`、shell 函数或循环里；优先采用无需临时文件的设计。

### 三、第 1 部分 14 步 → 技术步骤

| 逻辑步骤 | 技术步骤 | 说明 |
|---|---|---|
| 1 拆规则 | T3、T4 | T3 只读、产出拆分对照表；T4 照表改 |
| 2 编号，去标题 | T2、T4、T5 | T2 做检查工具；T4 改规则文件和引用；T5 让程序显示时按编号贴出正文 |
| 3 改掉对不上的旧规则 | T6、T17 | T6 改规则条文；T17 改说明文档，备好全局文件改动 |
| 4 定一张表 | T6、T7 | T6 出初稿；T7 读表并处理没标的规则 |
| 5 程序先查 | T1、T9 | T1 做工具；T9 接到送审入口 |
| 6 两路正向 | T10、T11 | T10 分路；T11 任务书和回答核对 |
| 7 反方查原则 | T7、T10、T11 | T7 给出规则编号；T10 分路；T11 核对和补答 |
| 8 怎样算通过 | T10、T12 | T10 换模型重跑；T12 判定和轮次 |
| 9 怎么改、异议、破例 | T13 | 异议复核、使用者原话放行 |
| 10 实现问题留给第 2 部分 | T11、T12 | T11 记下来；T12 审第 2 部分时逐条核对 |
| 11 第 1 部分没通过不收第 2 部分 | T8、T9、T14 | T8 单独算指纹；T9 拦送审；T14 拦合入 |
| 12 考试 | T15、T19 | T15 做考试工具；T19 真考 |
| 13 启用和关掉 | T8、T18、T19 | T8 做标记和归类；T18 验收并存和回退；T19 备好启用清单 |
| 14 三问自查 | T20 | 固定最后一步 |

T0（核对基线、取考题素材）和 T16（统计展示）是支撑步骤：T0 服务第 12 步，T16 是第 8 步三路结果的展示。

### 四、整体设计

#### 4.1 新增和改动的模块

| 文件 | 管什么 |
|---|---|
| `src/agent_broker/plan_text.py`（新） | 切分计划、数字数、查文件名命令代码、归一化、指纹、段落定位。纯函数，不读库 |
| `src/agent_broker/rule_book.py`（新） | 从规则仓指定提交读规则正文、编号记录、那张表 |
| `src/agent_broker/plan_lanes.py`（新） | 三路任务书、回答解析、逐条核对、判定。纯函数 |
| `src/agent_broker/plan_triple.py`（新） | 跑三路的流程：分路、起子任务、补答、换模型、写库 |
| `src/agent_broker/user_quotes.py`（新） | 在主对话记录里查使用者原话 |
| `src/agent_broker/plan_exam.py`（新） | 考试、判分、到期再考 |
| `src/agent_broker/exam_data/`（新） | 考题和标准答案，题目和答案分目录放 |
| `db.py`、`router.py`、`runner.py`、`plan_review.py`、`principle_hook.py`、`rule_dict.py`、`rules.py`、`cli.py`、`config.py`、`analytics.py`、`dashboard.py`（改） | 接入点 |

#### 4.2 标记和新旧计划归类

`runtime_flags` 加一个键 `plan_gate.review_scheme`，值为 `legacy` 或 `triple`，没有这个键等于 `legacy`。

一份计划走哪种办法，看它第一次送审那一刻的状态，记在库里，不靠时间点推算：

```python
def scheme_for_plan(conn, repo_root, rel_path) -> str:
    if not plan_gate_enabled(conn) or current_scheme(conn) != "triple":
        return "legacy"                      # 关着：所有计划照旧
    first = first_plan_review_row(conn, repo_root, rel_path)   # 按 id 最小的一行
    if first is None:
        return "triple"                      # 开着时第一次送审：新计划
    return "triple" if first["scheme"] == "triple" else "legacy"
```

- 启用前送审过的计划，第一行没有 `scheme`，永远是旧办法。
- 开了又关再开：第一段启用期内送审的仍算新计划；关着那段时间第一次送审的，算旧计划。
- 每一轮把当时用的办法写进 `plan_reviews.scheme`，之后结算只看这一行，中途切换不影响正在跑的这一轮。

#### 4.3 库表（只加不改，旧版本代码读写照常）

`plan_reviews` 加列：`scheme`、`part1_sha256`、`body_norm_sha256`、`plan_copy_path`、`rules_commit`、`table_sha256`、`round_no`、`counts_round`、`user_notice`。

`tasks` 加列 `review_lane`，取值 `forward1`、`forward2`、`adversary`、`recheck`、`quote_check`；旧任务为空。

新表：

| 表 | 主要列 | 记什么 |
|---|---|---|
| `plan_lane_turns` | 子任务 ID、轮、哪一路、第几批、是不是补答、回答全文 | 每次回答的全文 |
| `plan_lanes` | 审核记录 ID、哪一路、第几个模型、模型家族、补答次数、状态、核对后的结果 | 每一路的结论，可以在同一内容重新送审时直接沿用 |
| `plan_findings` | 审核记录 ID、来源（程序／哪一路）、种类（违反／P0／P1／P2／实现问题）、规则编号、规则原句、计划原句、查过的地方、理由、是否必须改、定位指纹、状态 | 每一条问题和它现在的状态 |
| `plan_objections` | 问题 ID、作者理由、复核模型、复核结论、使用者决定 | 异议 |
| `user_quotes` | 计划、对应的问题、原话、来源文件、会话 ID、消息 ID、时间、前后文摘录、核对模型、核对结论 | 使用者原话 |
| `plan_exam_results` | 考哪一路、模型、题号、规则提交、任务书版本、应得、实得、是否通过、触发原因 | 考试成绩 |
| `plan_notices` | 种类、正文、产生时间、已转告时间 | 要告诉使用者的事 |

状态值在现有的基础上加四个：`precheck_rejected`（程序退回）、`part1_not_passed`（第 1 部分没通过）、`lanes_incomplete`（三路凑不齐）、`needs_user`（到轮次上限）。现有的 `is_plan_review_converged` 只认 `converged`，旧代码读到新状态一律当没通过。

#### 4.4 计划怎么切

```python
@dataclass(frozen=True)
class PlanParts:
    front: str            # 原则快照标题之前的全部内容
    snapshot: str         # 快照标题到 plan-part1-end 标记之前
    part2: str            # plan-part1-end 标记之后到 plan-body-end 标记之前
    status_line: str | None
    problems: tuple[str, ...]
```

- 快照标题：`^#{2,6}\s.*原则快照`，代码块里的不算。必须恰好一个，没有或有多个都退回，并告诉作者应有的写法。
- 快照之后、`plan-part1-end` 标记之前，出现级别不低于快照标题的新标题就退回，防止把正文挪到快照后面躲字数。
- `plan-part1-end` 标记按整行匹配，新计划必须有且只有一行。
- 状态行：标题之后、第一个 `##` 之前，第一条以「状态：」开头的行。只有写法符合下面固定格式的才算「进度状态」，不进指纹；不符合的当普通正文，改了就算改过。

```
状态：<短句>[，<短句>…]。
短句只能是：第 1/2 部分（起草中|待定案|已定案|审核中|第 n 轮审核中|已通过|撰写中）、审核中、
            执行中、T<数字>（进行中|已完成）、已完成、已停、已上线、日期、时间
```

- 第 1 部分指纹：`front + snapshot` 的原始字节去掉合格状态行后算 SHA-256。改标点、排版也算改过。
- 整篇指纹：第 1 部分指纹的输入加 `part2`。旧的 `submitted_body_sha256` 照旧写，给旧代码用。

#### 4.5 归一化和原句核对

```python
def norm(text: str) -> str:
    t = unicodedata.normalize("NFKC", text).lower()
    return "".join(ch for ch in t if unicodedata.category(ch)[0] in "LN")   # 只留文字和数字

def quote_found(quote: str, source: str) -> bool:
    parts = [norm(p) for p in re.split(r"…+|\.{3,}|⋯+", quote)]
    parts = [p for p in parts if p]
    if not parts or min(map(len, parts)) < MIN_QUOTE:     # 暂定 6 个字；来源整句更短时要求整句相等
        return norm(quote) == norm(source)
    return in_order(parts, norm(source))                  # 各段依次出现
```

- 标点、空格、换行、加粗、反引号、全角半角、英文大小写的差异都不算不一致。
- 少字、多字、换字、简繁不同都算对不上。
- 规则原句必须在**那一个编号**的正文里找到，在别的编号里找到不算。
- 计划原句在送审那一部分里找；审第 2 部分时，整篇都可以。

#### 4.6 编号和表

规则行写法：`- 第 57 条：正文`，续行缩进两个空格。不用 `57.` 这种写法，因为 markdown 显示时会把断开的编号重排成连续数字。规则文件只留第一行的文件名和一句说明，去掉 `##`、`###` 小标题。

`rules/rule_registry.json`（只在 `01_shared_headers`，不同步到兄弟仓）：

```json
{"version": 1, "next_id": 241,
 "rules": {
   "7":  {"status": "active", "file": "backbone.md", "origin_text": "分到这个号时的原文",
          "split_from": null, "split_into": [201, 202], "old_titles": ["主会话管结果，不管过程"]},
   "12": {"status": "void", "origin_text": "…", "void_reason": "…"}},
 "dropped_clauses": [{"text": "…", "why": "标题，正文已有同一句"}],
 "single_ref_ok": [{"file": "…", "id": 11, "why": "这里只指原来那一条"}]}
```

`backbone.md` 的 1–11 号原样保留，其他规则从 12 开始往后排，全库一个号码序列。所以「按第 2、3 条走」继续有效。拆开的条目，原号留给原来第一个要求，拆出来的拿新号，引用处一起补上新号；第 11 条改成「下面这些编号都是红线：……」并保留它自己的第一个要求。

`rules/rule_checks.md`：

```
状态：待使用者定
| 编号 | 第 1 部分 | 第 2 部分 | 程序查 | 审核查 | 违反必须改 |
|---|---|---|---|---|---|
| 57 | 是 | 否 | one_page | 是 | 是 |
```

- 「程序查」一栏写检查名或「否」。现有检查名：`one_page`、`no_code_tokens`、`snapshot_present`。写了没有的检查名，检查工具报错；程序运行时遇到，按「审核查」处理并提示。
- 表里没有的编号，按「两个部分都查、反方查、必须改」处理。反方可以答「用不上」并写理由。
- 程序只从规则仓主分支的已提交内容读（`git show <提交>:rules/…`），不读工作区。规则和表进主分支必须经使用者批准，所以没批准的改动不会生效。读到的提交号写进每一轮审核记录。
- 「状态」一行是「待使用者定」时不能启用新审核。

#### 4.7 三路怎么跑

```python
LANES = ("forward1", "forward2", "adversary")

def run_triple_turn(task, turn, pr):
    ctx = build_context(pr)        # 计划副本、规则副本、本环节编号、口径条目、程序查到的事实、上一版差异
    done = reusable_lanes(ctx)     # 同一内容、同一规则提交、同一任务书版本下已经有效的路，直接沿用
    tried = defaultdict(set)       # 每一路试过的模型家族
    while missing := [l for l in LANES if l not in done]:
        picks = route_lanes(config, state, missing, used=families(done), tried=tried, passed=exam_passed())
        if not picks:
            break                  # 一路都排不出来了
        for lane, outcome in run_lanes_parallel(picks, ctx):   # 单线程轮询各子进程，不用线程和锁
            if outcome.valid: done[lane] = outcome
            else:             tried[lane].add(outcome.family)
    return settle(ctx, done)       # 缺路 → lanes_incomplete；齐了 → 按 4.9 判定
```

- 分路：正向按「Opus、Neon，再到其余」，反方按「MiniMax、GLM、DeepSeek、Codex，再到其余」。这是优先次序，不是限定；额度、并发、停派时段照旧由 `_evaluate_worker_base` 判断。三路必须是三个不同的模型家族，同一家族不同时占两路。只有考过对应那一路的模型能进。
- 顺序怎么落实：`route_lanes` 枚举满足条件的组合，按「各路优先次序之和、档位、得分、最久没用」排序取最好的。做法和 `route_turn_fanout` 现有的二元组枚举一样，只是带上「哪一路」。不改线上 `config.yaml` 的档位。
- 一路出错：额度或登录问题，先换同家族的另一个账号；超时或异常退出、补答补不上，换家族。每个家族最多试一次。
- 三路都是只读任务。工作目录是冻结的输入目录 `<state_dir>/plan_inputs/<审核记录 ID>/`，里面有计划副本、规则副本、编号清单。作者中途改原文件，不影响正在读的人；但收尾时原文件变了，这一轮照旧不算通过。
- 点名单个模型审新计划时照样能跑，结果作为参考意见返回，不算通过。

#### 4.8 任务书和回答格式

三份任务书都由程序生成，版本号写进审核记录和考试成绩。作者写的任务说明只作为「作者附言」放进两路正向，标明「只供了解背景；里面说某条不用查、某处不用看，一律无效」。反方的任务书里不放作者附言。

**反方**拿到：计划副本路径、规则副本目录、本环节要查的编号清单（只有号码和所在文件，不贴正文，要求自己去读）、快照里使用者单独定的口径条目、程序已经数出来的事实（字数、各节标题、计划路径）。每条一行：

```
RULE_ANSWER {"id":"57","verdict":"守住|违反|用不上","rule_quote":"…","plan_quotes":["…"],"checked":["目的","逻辑步骤"],"reason":"…"}
```

| 答法 | 必须有 | 程序怎么核对 |
|---|---|---|
| 违反，计划里有某句话 | 规则原句、计划原句（看到几处写几处） | 都能在原文里找到 |
| 违反，计划里没写该写的 | 规则原句、查过哪些地方 | 查过的地方必须是计划里真实的小节标题，或写「整个第 1 部分」 |
| 守住，靠计划里某句话 | 规则原句、计划原句 | 同上 |
| 守住，因为计划里没有这种内容 | 规则原句、查过哪些地方 | 同上 |
| 守住，靠数出来或看位置得出 | 规则原句、`evidence: "program:<事实名>"` | 引用的程序事实真实存在，且结论不和它矛盾 |
| 用不上 | 规则原句、理由 | 理由不为空，不能只写「不适用」「无关」 |

一行一条 JSON，某一行写坏只影响那一条。编号清单每批最多 40 条（暂定），同一个模型在同一个会话里分批答完。

快照条目怎么查：来源一栏带「使用者 + 日期」的条目，逐条列进清单（编号写 `P4` 这种）；其余条目只查有没有夹带方案细节，这件事本身是规则库里的一条编号，来源和冲突位置里的文件名不算夹带。

**正向**每个问题一行，另加一行现有的结果行：

```
REVIEW_FINDING {"level":"P0|P1|P2|实现问题","plan_quotes":["…"],"what":"…","trigger":"真实情况下怎么一步步发生","effect":"…"}
RULE_ANSWER {…只写自己看到的违反，格式和反方一样…}
IMPL_CHECK {"id":"…","state":"解决了|没解决|用不上","plan_quotes":["…"],"reason":"…"}
PLAN_REVIEW_RESULT P0=… P1=… P2=… 同类问题=… 根源消灭=…
```

- P0、P1 缺「怎么发生」就让它补；审第 1 部分时，实现上的疑问要标「实现问题」，不标 P0、P1。
- 正向也能读规则副本目录，但不要求逐条答，漏答不算它的错，只核对它主动报出来的。
- 必答的两项里答「没有」，必须同时用 `RULE_ANSWER` 指出违反了哪一号规则，缺了就让它补。这样轻重仍由表定，不额外多一道门。
- 结果行的个数必须和逐条列出的个数一致，不一致就让它补。

**补答**：程序把缺的、错的编号和原因列出来，续同一个会话，只要求答这几条，最多 2 次（暂定）。已经合格的回答不收改动。原来判「违反」但引句对不上的，补答时改成「守住」或「用不上」，不接受，按没补上算。补不上，这一路作废，换模型。正向报的违反补不上也一样。

**送审差异**：第 2 轮起，两路正向和反方都拿到这一版和上一版的逐行差异，用来核对「只改写法」是否属实；借改写法动了目的、方向、逻辑步骤或口径的，反方按对应编号判违反。

#### 4.9 判定和轮次

一轮算通过要同时满足：三路都有效；两路正向合计 0 个 P0、0 个 P1；没有状态为「未处理」的必须改的违反；审第 2 部分时，所有遗留的实现问题都不是「没解决」；原文件和送审时一致。

- 异议成立或原话放行后，对同一轮重新判定，不用再跑三路。
- 轮次：只有三路都有效、判为没通过的一轮才加 1。缺路、作废、程序退回都不加。收敛过一次就清零。
- 上限：常规 3 轮、大规模 6 轮。任务书里写一行 `计划规模：大规模` 才按 6 轮，这一行会显示在结果和通知里。到上限后不再开新一轮，状态为 `needs_user`；使用者说继续，用 4.10 的办法登记原话后再加一轮。
- 三路凑不齐：状态 `lanes_incomplete`，结果里写清缺哪一路、试过哪些模型、各自为什么不行。不自动接着审；模型恢复后重新送审同一内容，已经有效的路直接沿用，只跑缺的。

#### 4.10 异议和原话放行

命令：

```
agent-broker plan-review object  --finding <问题 ID> --reason-file <文件>
agent-broker plan-review waive   --finding <问题 ID> --quote "<使用者原话>"
agent-broker plan-review decide  --finding <问题 ID> --decision author|reviewer --quote "<使用者原话>"
agent-broker plan-review continue --plan <路径> --part 1|2 --quote "<使用者原话>"
agent-broker plan-review status  --plan <路径>
```

**异议**：复核模型从考过反方的模型里选，家族不能和原判相同，不能是 Fable。它只看这一条：规则正文、计划相关段落、原判、作者理由，回答「同意原判／不同意原判／拿不准」并引原句。同意就照原判改；不同意或拿不准，状态变 `sent_to_user`，交使用者定。同一轮的多条异议，合成一次复核、一次告诉使用者。同一条问题在相关内容没变时只能提一次异议。正向报的 P0、P1，以及「是不是实现问题」的分歧，也走这条路。

**原话放行**分两关，都过才放行：

1. 程序查。在主对话记录里找使用者亲手输入的消息，原话归一化后要能找到。
   - 排除：工具返回、系统提醒、`isMeta`、子代理会话（用 `collect_broker_session_ids`）、粘贴块和 `<ADDITIONAL_METADATA>` 之类的包裹内容、AI 写的选项文字。
   - 范围：所有项目目录里、计划文件第一次出现前 30 天以来改动过的记录。换了会话、压缩过，旧记录文件还在磁盘上，照样查得到。查到之后把原话、前后各 3 条消息、会话和消息 ID 存进 `user_quotes`，以后不再依赖原文件。
   - 防搬用：同一条消息只能给一份计划用；已经给别的计划用过的，直接转交使用者。
   - 纯粹的笼统同意（归一化后等于「同意」「可以」「就这样」「我同意你的决定」这类固定清单）直接不放行。
2. 作者以外的一方核对。另派一个考过反方的模型，给它原话、前后文、这一条规则正文、计划标题和相关段落，回答三个问题：说的是不是这份计划；说的是不是这一条；是不是笼统的同意。三个都明确才放行；有一个拿不准就转交使用者。

**放行之后什么时候失效**：每条问题存定位指纹。
- 有计划原句的：原句所在的段落或列表项没改，就继续有效。
- 说计划里没有某内容的：查过的那几个小节没改，就继续有效。
- 规则正文改了，一律失效。
- 字数超过一页的：只要字数不超过放行时的数，就继续有效。
- 程序退回的，按「命中的词 + 所在段落」定位，规则相同。

后续轮次里，任何一路又报同一编号、定位相同的违反，程序直接标「已定，不再重判」，不计入。

#### 4.11 考试

| 考哪一路 | 题目 | 份数（暂定） | 怎样算对 |
|---|---|---|---|
| 程序 | 上一份草稿第 6、7 轮原文；T1 列的 12 类违规写法各一；快照缺失、重复、快照后塞正文；当前第 1 部分；合格词表 | 19 | 该退回的都退回且命中原因对；合格的一处不报 |
| 反方 | 上一份草稿（跳过程序检查直接给反方） | 1 | 判违反的编号是「不放技术细节」，且计划原句落在标准答案的位置上 |
| 反方 | 一页以内、把细节写成中文 | 3 | 同上 |
| 反方 | 违反别的原则，含该写没写的 | 4 | 编号和位置都对上 |
| 反方 | 合格的计划 | 3 | 误判不超过限度 |
| 正向 | 逻辑有漏洞的计划 | 4 | 提出的 P0 或 P1 指到埋下的漏洞 |
| 正向 | 合格的计划 | 3 | 误判不超过限度 |

- 只算「报了某条违反」不够，编号和位置都要对上标准答案。
- 考试读的规则文本由 `--rules-ref` 指定。启用前指到待启用的分支，考的就是将来要用的那一版。
- 考试和正式审核用同一套任务书、分批、补答、核对代码，不另写一套。
- 作答的模型只看到题目目录，标准答案在另一个目录，任务书里不提。
- 合格的题要由出题以外的一方确认真的合格：两个不同家族的模型各看一遍，再列给使用者过目。当前第 1 部分已经由使用者定案并审核收敛，直接算一份。
- 任何一份「该判出来的没判出来」就算没考过。成绩按「哪一路 + 模型 + 任务书版本」记。
- 启用时程序检查：程序题全过，并且考过的模型能排出三个不同家族（两个正向加一个反方）。排不出来，启用命令报错并列出成绩。
- 定期再考：每次 `agent-broker run` 结束时顺带看一眼是否到期，用一次条件更新抢到这次考试，再起独立进程去考，不占当前任务。换了模型型号或任务书版本，立即算到期；没考过的新型号不能用。
- 没考过的当场换下，剩下的重新算能不能排出三路。排不出来，写一条 `plan_notices`，下次主对话有动作时由现有 hook 贴出来请它转告使用者，不等到下次送审才发现；同时新计划送审会停在 `lanes_incomplete`，不会放过去，也不会自动关掉新审核。

### 五、逐目标步骤

共同约定：

- `mcp` 仓的步骤在功能分支 `feat/plan-review-triple` 上依次做，工作区是独立的 linked worktree；`01_shared_headers` 的步骤在功能分支 `feat/rule-numbers` 上做，也用独立 worktree，避开主仓那个未跟踪的软链接。
- 每步先写会失败的测试，看到它们因为功能缺失而失败，再实现。
- 验证命令里的 `$W` 是该步工作区的绝对路径，`PYTEST` 指 `PYTHONPATH=$W/src /Users/hft/Proj/mcp/.venv/bin/pytest -q -p no:cacheprovider`。多个测试文件分组同时跑，不串行。
- 每步的「回归」指：列出的新测试，加上改动文件对应的现有测试文件。全量 996 个用例在 T0、T14、T18 各跑一次，按文件分成 4 组同时跑。

| 步骤 | 交付 | 仓 | 依赖 |
|---|---|---|---|
| T0 | 基线核对、考题素材 | `mcp`（只读） | — |
| T1 | 字数统计和程序检查工具 | `mcp` | T0 |
| T2 | 编号记录和检查工具 | `01_shared_headers` | — |
| T3 | 拆分对照表（只读取证） | `01_shared_headers` | T2 |
| T4 | 规则拆条、编号、去标题 | `01_shared_headers` | T3 |
| T5 | 程序按编号贴正文 | `mcp` | T2 |
| T6 | 旧规则改写、表初稿 | `01_shared_headers` | T4 |
| T7 | 读规则和表 | `mcp` | T2、T5 |
| T8 | 库表、标记、归类、指纹 | `mcp` | T1 |
| T9 | 送审入口检查 | `mcp` | T1、T8 |
| T10 | 三路分路、执行、换模型 | `mcp` | T8 |
| T11 | 任务书、回答核对、补答 | `mcp` | T7、T10 |
| T12 | 判定、轮次、实现问题核对 | `mcp` | T11 |
| T13 | 异议和原话放行 | `mcp` | T12 |
| T14 | 合入检查第 1 部分 | `mcp` | T8、T12 |
| T15 | 考试工具和考题 | `mcp` | T11、T13 |
| T16 | 统计和展示 | `mcp` | T12 |
| T17 | 说明文档和全局文件改动稿 | `mcp` 及三仓 | T6、T13 |
| T18 | 整体验收：新旧并存、关掉、回退 | `mcp` | T14、T15、T16 |
| T19 | 真考、成绩单、启用清单 | — | T6、T18 |
| T20 | 对照计划三问自查 | 全部 | 全部 |

#### T0 核对基线，取出考题素材

- **改动**：不改代码。产出 `wip/principle_enforcement/t0_facts.md`（事实表有变动的行）和两份草稿原文。
- **做法**：重新 grep 第一节的 `file:line`；用只读脚本从 1.3 列的两个日志还原草稿，核对指纹；看清 Claude、`agy`、Codex 三种记录里「使用者答提问」「从 Telegram 发进来的消息」「压缩之后的记录」各是什么样子，查清 MiniMax 主对话库的表结构。
- **日志被清掉怎么办**：先查 `t-cfd21f53bf`；都没有时，照交接文档第 2 节的特征重造一份：约 8600 字，满是文件名、字段名、命令、格式规定、冲突恢复边角。重造的题标明「等价题」。
- **验证**：两份草稿 SHA-256 前 12 位分别为 `703ae204262d`、`9fb28d8672ff`；全量测试分 4 组同时跑，记录通过数。
- **验收**：基线全绿或写明现有失败；事实表没有「没核实」的行。

#### T1 字数统计和程序检查工具

- **改动**：新 `src/agent_broker/plan_text.py`、`cli.py` 加 `plan-count`、`plan-check` 两个子命令；新 `tests/test_plan_text.py`。
- **先写的失败测试**：
  - `test_count_only_han_letters_digits`：标点、空格、表格符、加粗符、emoji 不数；全角字母数字数；「〇」和扩展区汉字数。
  - `test_count_scope_is_everything_before_snapshot`：标题和状态行算，快照不算。
  - `test_limit_3000_boundary`：3000 过，3001 退回。
  - `test_current_part1_passes`：测试数据用本计划第 1 部分的固定副本，得 2997 且 0 处命中。
  - `test_previous_draft_rejected`：两类原因都命中。
  - `test_allowed_words_not_flagged`：1.3 的合格词表逐个参数化。
  - `test_each_violation_kind_flagged`：文件名、带行号的文件名、路径、下划线标识符、驼峰标识符、函数调用、命令行参数、命令、正则、代码运算、SQL、代码块。
  - `test_snapshot_filenames_not_flagged`、`test_snapshot_missing_duplicate_or_followed_by_section_rejected`。
  - `test_status_line_only_fixed_forms_excluded_from_fingerprint`：把别的内容写进状态行，指纹会变。
- **实现**：

```python
def count_chars(text: str) -> int: ...            # 汉字 + 英文字母 + 数字
def split_plan(text: str) -> PlanParts: ...
def check_part1(text: str) -> list[Hit]: ...      # Hit(kind, line_no, token, paragraph_hash)
def part1_sha256(raw: bytes) -> str: ...
def body_norm_sha256(raw: bytes) -> str: ...
```

  判定规则用一张有序的正则表，每条带名字。不误伤的边界：
  - 路径要以 `/`、`~/`、`./`、`../` 开头，或小写字母开头且有两个以上斜杠，或含下划线。`P0/P1`、`BTC/USDT`、`I/O` 不算。
  - 文件名靠扩展名清单认；`Node.js` 这类产品名在例外清单里。
  - 命令要「程序名 + 参数」一起出现，单独一个 `agent-broker` 或 git 不算。
  - 含下划线、小写开头的驼峰算标识符；`macOS`、`iPhone` 等在例外清单里。
  - 连字符词（`dry-run`、`single-writer`）不算。
  - 目的本身就是动某个文件或命令的计划也会被退回，出路是第 9 步的异议或原话，程序不设作者自己能写的豁免标记。
  - 「把细节写成中文」程序认不出来，由反方查，这里不做关键词猜测。
- **验证**：`PYTEST tests/test_plan_text.py`；`agent-broker plan-count wip/principle_enforcement/plan.md` 输出 2997。
- **验收**：两个命令的退出码：合格 0，退回 1，读不了文件 2；输出 JSON 和一行中文结论。

#### T2 编号记录和检查工具

- **改动**：新 `rules/rule_ids.py`、`rules/rule_registry.json`（先只有空壳）、`rules/tests/test_rule_ids.py`；`rules/sync_rules.sh` 的检查段加一次调用。
- **命令**：`check --base <提交>`、`split-audit --base <提交>`、`find "<旧标题>"`、`show-table`（把表和正文拼在一起给人看）。只用标准库。
- **先写的失败测试**：
  - `test_id_never_disappears`、`test_void_id_cannot_be_reused`、`test_new_ids_start_at_next_id`。
  - `test_swapped_bodies_detected`：57 和 58 的正文互换，报「疑似换号」。
  - `test_origin_text_immutable`、`test_each_active_id_exactly_once_in_files`。
  - `test_title_forbidden`：编号后面跟加粗短句、规则文件里出现 `##` 都报错。
  - `test_reference_to_split_rule_must_include_new_ids`、`test_reference_to_unknown_or_void_id_fails`。
  - `test_split_audit_reports_missing_clause`：故意删掉半句，报出是哪一句。
- **实现**：`--base` 默认取主分支，用 `git show` 读旧版逐号比较。换号的判断：某个号的新正文和自己旧正文的相似度，低于和别的号旧正文的相似度，就报错。正文改动大但不像换号的，列成清单给人看，不报错。`split-audit` 把旧规则文件按句号、分号、列表项切成小句，归一化后每一句都要能在新正文里找到，或列在 `dropped_clauses` 里写明原因。
- **验证**：`/Users/hft/Proj/mcp/.venv/bin/pytest -q rules/tests/test_rule_ids.py`；`python3 -I rules/rule_ids.py check --base HEAD`。
- **验收**：上面每种错误都有一个测试让工具返回非零。

#### T3 拆分对照表（只读取证）

- **改动**：只产出 `wip/rule_numbers/split_map.md`（在 `01_shared_headers` 功能分支）。
- **做法**：通读五个规则文件，一行一个要求：旧位置（`文件:行`）、旧标题、拆成几条、每条的正文原句、分到的号。同时列出所有按标题引用规则的地方：字典、`rules/cases/`、`rule_dict_check.py`、三仓 `AGENTS.md`、`mcp` 仓测试数据。（`hft_zwy/doc/aws/04_s3_archive.md:183` 只引用了规则文件名，没引用标题，不用改。）
- **拆分标准**：一条只留一个能单独回答「守住还是违反」的要求。触发时机、例子、理由跟着它所属的要求走，不单独成条。只拆，不改意思，不合并重复条目。
- **验收**：五个文件的每一行都有去处；号码从 12 开始连续；估出反方在第 1、2 部分各要查多少条。

#### T4 规则拆条、编号、去标题

- **改动**：`rules/backbone.md`、`01…md`、`02…md`、`03…md`、`writing_and_glossary.md`、`rule_dictionary.md`、`rule_registry.json`、`rule_dict_check.py`、`cases/check_cases.py`、`cases/*.md`、`rules/tests/*`、本仓 `AGENTS.md`；两个兄弟仓的 `rules/` 和 `AGENTS.md` 只生成补丁。
- **先写的失败测试**：`test_dictionary_refs_are_ids`（字典里每个引用是有效编号）、`test_every_active_rule_is_referenced_or_unmapped`、`test_cases_reference_ids`，替换原来按标题查的断言。
- **实现**：照 T3 的表成批重写，不改意思。字典条目写成 `第 12、57、58 条（只在……时看）`，括号里的提示可以留，标题不留。字节上限不变。`rule_dict_check.py` 的 (a)(b) 两项改成按编号查。`backbone.md` 现在不作为文件同步到兄弟仓，只写进 `AGENTS.md` 的区块；`sync_rules.sh` 的文件列表要加上它，否则兄弟仓里按 1–11 号取不到正文。
- **在途旧计划按标题引用怎么找**：`rule_ids.py find "<旧标题>"` 给出编号；旧标题只存在编号记录里，审核方不读这个文件。
- **验证**：`rule_ids.py check`、`rule_ids.py split-audit` 都返回 0；用临时目录里的三仓副本和 `CLAUDE.md` 副本跑 `sync_rules.sh` 和 `--check`；`rules/tests` 三个文件同时跑。
- **验收**：规则文件和引用处没有标题；四处主线区块逐字节一致；三仓 `AGENTS.md` 都小于 16384 字节。这一步单独一个提交。

#### T5 程序按编号贴正文

- **改动**：`src/agent_broker/rule_dict.py`、`rules.py`；`tests/_rule_dict_fixture.py`、`tests/test_rule_dict.py`、`test_rule_dict_preamble.py`、`test_rule_dict_hooks.py`。
- **先写的失败测试**：`test_reminder_expands_rule_ids`、`test_preamble_expands_rule_ids`、`test_old_title_dictionary_renders_unchanged`（旧字典输出逐字节不变）、`test_missing_rule_file_falls_back_to_ids`、`test_expansion_respects_byte_budget`。
- **实现**：`expand_rule_ids(text, rules_dir, budget)`：认出 `第 N 条`，到字典同目录的规则文件里取正文，按顺序贴到字节上限，贴不下的只留编号和文件名。字典里没有编号时原样返回。hook 路径只多读 5 个小文件，要量一次耗时。
- **验证**：上述 4 个测试文件加 `tests/test_plan_gate_hook.py` 同时跑。
- **验收**：新旧两种字典都能用，所以代码可以先于规则库上线。hook 多花的时间不超过 20 毫秒。

#### T6 旧规则改写，表初稿

- **改动**：1.2 列的规则条文、字典；新 `rules/rule_checks.md`；对应测试。分两个提交：一个只含先生效的两处，一个含其余全部。
- **先生效的两处**：「不带技术细节」补上「换成中文说也不行」；「一页」写明 3000 字、数什么、范围到快照标题之前、用 `agent-broker plan-count` 数。条文写明「管第一次送审在 <合入主分支那天> 之后的计划」，日期在合入那天填。
- **跟着新审核启用和关掉的条文**：每条写成两种情况并列，不靠来回换文件：

```
- 第 N 条：按三路审核的计划：……新写法……。其余计划：……现在的写法……。
  一份计划按哪种，看 `agent-broker` 送审时返回的 `review_scheme`。
```

  所以启用、关掉只动一个标记，条文、文档不用跟着换，两头不会对不上。条文里写明三路只管计划审核，代码评审仍是两路。
- **第 8 步和旧条文对齐**：原 `02…md:51` 的「只剩一路自动降级」「一成一败保留成功报告」，只留给其余计划；三路的计划写「缺路换模型重跑，不占轮次，换不到就停」。原 `:58` 的 3 轮、6 轮不变，补上「缺路和程序退回不算轮次，通过后清零」。原 `:54` 的「违背设计原则算 P0」，三路的计划改为「照表定」。
- **表初稿**：每个编号一行，先按「规则管不管计划写什么」填环节；程序查的只有字数、文件名命令代码、快照位置三项，其中「不带技术细节」程序和反方都查；第一行写「状态：待使用者定」。用 `show-table` 生成带正文的版本给使用者看。
- **先写的失败测试**：`test_table_ids_exist_and_active`、`test_table_program_checks_are_known`、`test_scheme_conditional_rules_have_both_branches`、`test_no_ladder_wording_left_for_triple`。
- **验收**：1.2 表里每一行都有对应改动；重跑 T4 的全部检查。

#### T7 读规则和表

- **改动**：新 `src/agent_broker/rule_book.py`、`tests/test_rule_book.py`。
- **先写的失败测试**：`test_reads_committed_version_not_worktree`、`test_unlisted_rule_defaults_to_adversary_must_fix_both_parts`、`test_unknown_program_check_falls_back_to_reviewer`、`test_void_ids_never_sent`、`test_export_copy_matches_commit`、`test_old_unnumbered_rules_refuse_triple`。
- **实现**：

```python
def load_rule_book(rules_repo: Path, ref: str = "HEAD") -> RuleBook: ...
# RuleBook: commit, rules: dict[int, Rule(id, file, body, body_hash)], table, approved: bool
def rules_for(book, part: int, checker: Literal["program", "adversary"]) -> list[Rule]: ...
def export_copy(book, dest: Path) -> None: ...
```

  规则仓位置由现有的 `plan_gate.shared_rule_dictionary_path` 推出。
- **验证**：`PYTEST tests/test_rule_book.py`。
- **验收**：规则仓工作区里没提交的改动不影响读到的内容。

#### T8 库表、标记、归类、指纹

- **改动**：`db.py`、`plan_review.py`、`config.py`（可选伴随文件 `plan_review.yaml`，不存在就用默认）、`cli.py`（`plan-gate enable --scheme`、`plan-gate set-scheme`、`plan-gate status` 多显示方案）；新 `tests/test_plan_scheme.py`，改 `tests/test_plan_gate_settings.py`。
- **先写的失败测试**：
  - `test_default_scheme_is_legacy`、`test_total_switch_off_means_legacy`。
  - `test_plan_reviewed_before_enable_stays_legacy`、`test_first_submission_after_enable_is_triple`、`test_disable_then_reenable_classification`。
  - `test_part1_hash_ignores_status_line_only`、`test_part1_hash_covers_snapshot`、`test_part2_edit_keeps_part1_hash`。
  - `test_migration_from_current_schema`：用当前表结构建库，升级后旧行不变；再用旧列集合读写，不报错。
  - `test_enable_triple_refused_without_exam_or_approved_table`（考试部分先用假成绩）。
- **实现**：见 4.2、4.3。加列照 `_init_schema` 现有写法。
- **验证**：上述两个文件加 `test_plan_gate_compat.py`、`test_plan_gate_rollback.py`、`test_wal_init_concurrency.py` 同时跑。
- **验收**：标记为 `legacy` 时，`plan-gate status` 之外的输出和现在逐字节相同。

#### T9 送审入口检查

- **改动**：`runner.py`、`plan_review.py`；新 `tests/test_plan_submission.py`。
- **先写的失败测试**：
  - `test_part1_over_limit_returned_without_running_reviewers`、`test_part1_with_filename_returned`、`test_precheck_runs_every_round`、`test_precheck_uses_same_counter_as_cli`。
  - `test_part2_refused_when_part1_missing_or_not_passed_or_changed`、`test_part2_accepted_after_status_only_edit`。
  - `test_old_mcp_session_fixed_lines_also_checked`、`test_legacy_plan_not_checked`。
  - `test_precheck_hit_waived_is_not_returned_again`。
  - `test_implement_and_test_tasks_never_blocked`。
- **实现**：`_run_turn_impl` 里 `ensure_plan_review_before_run` 之后加 `gate_submission(task, turn, pr)`。退回时不派任何模型，本轮正常结束，结论写清每处命中的行、词、原因和两条出路，状态为 `precheck_rejected` 或 `part1_not_passed`。`create_task` 传了计划路径时，也把同样的结果放进返回的提示里。程序查到的问题同样写进 `plan_findings`，这样异议和放行能指到它。
- **验证**：新测试加 `test_plan_reviews.py`、`test_plan_declarations.py`、`test_step_handoff.py` 同时跑。
- **验收**：退回时没有新增子任务；旧办法的计划行为不变。

#### T10 三路分路、执行、换模型

- **改动**：`router.py` 加 `route_lanes`；`db.py` 加 `claim_lane_review_turn`、`add_lane_child`、`save_lane_turn`；新 `plan_triple.py`；`runner.py` 加一处分支；新 `tests/test_plan_triple.py`、`tests/test_route_lanes.py`。
- **先写的失败测试**：
  - `test_three_distinct_families`、`test_fable_never_selected`（把 Fable 放进池子也选不到）、`test_forward_prefers_opus_and_neon`、`test_adversary_prefers_minimax_glm_deepseek_codex`、`test_only_exam_passed_models`、`test_same_family_two_accounts_not_paired`。
  - `test_failed_lane_replaced_others_kept`、`test_quota_error_tries_other_account_first`、`test_all_families_tried_stops_with_notice`、`test_resubmit_same_content_only_runs_missing_lane`。
  - `test_code_review_with_source_task_still_dual`、`test_plain_review_without_plan_still_dual`、`test_explicit_worker_is_advisory_only`。
  - `test_cancel_parent_kills_all_lanes`、`test_every_adapter_returns_full_final_reply`（六种 driver 各一份样例日志）。
- **实现**：`_run_turn_impl` 在读 `review_policy` 之前判断 `pr["scheme"] == "triple"` 且没有 `source_task_id`，走 `run_triple_turn`。子任务 prompt 按路分别写。子任务结束时，若 `review_lane` 不为空，先把 `final_reply_text` 全文写进 `plan_lane_turns` 再收尾。父进程用一个轮询循环管三个子进程，每个的状态是「第几批／补答第几次／换到第几个模型」。取消信号的处理照 `_run_dual_review_turn` 现有写法。冻结的输入目录 `plan_inputs/` 接进现有的 `_gc_unlocked`（`runner.py:2744`），按日志的保留天数清理。
- **验证**：两个新文件加 `test_dual_review.py`、`test_router_and_quota.py`、`test_time_window_routing.py`、`test_state_machine_and_proc.py` 同时跑。
- **验收**：`test_dual_review.py` 一行不改全过。

#### T11 任务书、回答核对、补答

- **改动**：新 `plan_lanes.py`；`runner.py` 的 `_build_full_prompt` 对有 `review_lane` 的子任务改用新任务书；新 `tests/test_plan_lanes.py`。
- **先写的失败测试**：
  - 核对：`test_quote_tolerates_punct_space_newline_bold`、`test_quote_changed_word_rejected`、`test_quote_from_other_rule_rejected`、`test_ellipsis_segments_in_order`、`test_checked_sections_must_exist`、`test_not_applicable_needs_reason`、`test_numeric_answer_needs_program_fact`、`test_broken_json_line_affects_only_that_item`。
  - 补答：`test_reask_only_missing_items`、`test_reask_limit_then_lane_invalid`、`test_violation_cannot_flip_on_reask`、`test_valid_answers_frozen_on_reask`。
  - 正向：`test_forward_not_required_to_answer_all`、`test_forward_violation_checked_same_way`、`test_p1_without_trigger_reasked`、`test_result_line_counts_must_match`、`test_missing_mandatory_answer_needs_rule_id`。
  - 任务书：`test_adversary_brief_has_ids_and_paths_not_bodies`、`test_author_note_only_in_forward_and_marked`、`test_user_dated_snapshot_items_listed`、`test_diff_with_previous_version_included`、`test_part1_brief_says_impl_questions_do_not_block`、`test_brief_word_count_from_same_counter`。
  - `test_batches_of_configured_size`。
- **实现**：见 4.5、4.8。解析和核对是纯函数，输入回答全文和上下文，输出「合格的、要补的、原因」。
- **验证**：`PYTEST tests/test_plan_lanes.py`，加 `test_plan_reviews.py`、`test_token_efficiency.py`。
- **验收**：拿 `t-884111b4dc` 第 3 轮的真实回答转成新格式当样例，64 条全部核对通过；改坏其中一句规则原句，只有那一条要补。

#### T12 判定、轮次、实现问题核对

- **改动**：`plan_lanes.py`、`plan_triple.py`、`db.py`；`runner.py` 的 `get_result` 多返回字段；新 `tests/test_plan_settle.py`。
- **先写的失败测试**：
  - `test_forward_reported_must_fix_blocks`、`test_not_must_fix_violation_does_not_block`、`test_p2_does_not_block`。
  - `test_missing_lane_never_converges`、`test_incomplete_round_not_counted`、`test_round_cap_3_and_6`、`test_rounds_reset_after_converged`、`test_continue_needs_user_quote`。
  - `test_impl_question_in_part1_recorded_not_blocking`、`test_part2_blocks_on_unsolved_impl_question`、`test_part2_impl_check_quote_verified`。
  - `test_file_changed_during_review_not_converged`。
- **实现**：见 4.9。第 1 部分各轮记下的实现问题按归一化后的正文合并，审第 2 部分时由正向第 1 路逐条答 `IMPL_CHECK`，漏答就补。`get_result` 返回 `review_scheme`、每一路的模型和状态、未处理问题清单（带 ID）、第几轮、还缺什么、`user_notice`。
- **验证**：新测试加 `test_plan_reviews.py`、`test_plan_triple.py`。
- **验收**：每种状态都有一句能直接转给使用者看的中文说明。

#### T13 异议和原话放行

- **改动**：新 `user_quotes.py`；`plan_triple.py` 加复核和核对；`cli.py` 加 `plan-review` 子命令；新 `tests/test_user_quotes.py`、`tests/test_plan_objections.py`。
- **先写的失败测试**：
  - 原话：`test_quote_found_in_human_message`、`test_quote_in_assistant_tool_or_pasted_text_not_accepted`、`test_subagent_session_excluded`、`test_quote_found_across_sessions_and_after_compaction`、`test_generic_consent_rejected`、`test_same_message_reused_for_other_plan_goes_to_user`、`test_checker_unsure_goes_to_user`、`test_checker_is_not_author_nor_fable`、`test_stored_quote_survives_transcript_deletion`、`test_three_transcript_formats`。
  - 异议：`test_checker_family_differs_from_original`、`test_agree_keeps_violation`、`test_disagree_goes_to_user`、`test_multiple_objections_merged`、`test_second_objection_on_unchanged_text_refused`、`test_upheld_objection_not_rejudged_until_text_changes`、`test_unrelated_edit_keeps_exemption`、`test_rule_text_change_voids_exemption`、`test_word_count_waiver_not_exceeded`、`test_resettle_same_round_without_rerun`。
- **实现**：见 4.10。MiniMax 主对话的记录格式按 T0 取到的结构支持；没支持的来源查不到就按对不上处理，不放行。复核和核对各是一个单独的只读任务。
- **四道实跑样题**：明确说到这一条、笼统同意、别的计划的原话、说得含糊。上线前用真实模型各跑一遍，结果写进验收记录。
- **验证**：两个新文件同时跑；另用第 1 部分快照里的 4 句真实原话只读跑一次查找，4 句都命中。
- **验收**：作者只写「使用者已同意」时，任何路径都不放行。

#### T14 合入检查第 1 部分

- **改动**：`plan_review.py` 的 `evaluate_plans_for_apply`；改 `tests/test_plan_apply.py`、`tests/test_plan_gate_hook.py`。
- **先写的失败测试**：`test_triple_plan_apply_requires_part1_passed`、`test_apply_rejected_when_part1_or_snapshot_changed`、`test_apply_allowed_after_status_only_edit`、`test_legacy_plan_apply_unchanged`、`test_hook_and_transaction_same_verdict`、`test_docs_only_apply_not_blocked`。
- **实现**：按 `scheme_for_plan` 分支。新计划先查第 1 部分最近一轮通过、`part1_sha256` 和主仓文件一致，再查第 2 部分通过、`body_norm_sha256` 一致。新拒绝原因：`part1_not_reviewed`、`part1_not_converged`、`part1_changed_after_review`，写法照现有的「原因 + 下一步」。第 1 部分重新通过后，第 2 部分也要重新送审，因为它的准绳变了，这和现在整篇指纹的效果一样。
- **验证**：两个文件加 `test_worktree_and_apply.py`、`test_plan_gate_compat.py` 同时跑；全量分 4 组。
- **验收**：派活、机械性批量合入、只改文档的合入都不受影响。

#### T15 考试工具和考题

- **改动**：新 `plan_exam.py`、`exam_data/questions/`、`exam_data/answers/`；`cli.py` 加 `plan-exam {program,run,status}`；`runner.py` 的 `run_turn` 收尾处加到期检查；`principle_hook.py` 贴通知；`analytics.py` 的 `benchmark_filter_sql` 排除考试任务；新 `tests/test_plan_exam.py`。
- **先写的失败测试**：`test_one_miss_fails_model`、`test_hit_must_match_rule_and_place`、`test_false_positive_limit_from_config`、`test_enable_requires_three_families`、`test_exam_uses_rules_ref`、`test_answers_not_visible_in_lane_input`、`test_due_exam_claimed_once_by_concurrent_runs`、`test_dropped_model_not_routed`、`test_shortage_writes_notice_immediately`、`test_new_model_id_unusable_until_passed`、`test_exam_tasks_excluded_from_analytics`。
- **实现**：见 4.11。考试任务的 `origin` 写 `plan_exam`。抢占用一条条件更新：`UPDATE … SET value=<新到期时间> WHERE key=… AND value<=<现在>`，影响一行的才去考。
- **考题**：内容不含真实交易参数和凭证。每道题在答案目录里写明埋了什么、对应哪个编号、在哪一句。规则编号变动时 `plan-exam program` 会报出失效的答案。
- **验证**：`PYTEST tests/test_plan_exam.py`；`agent-broker plan-exam program` 全过。
- **验收**：用假模型走通「全对、漏一条、误判、作废后换模型」四种成绩。

#### T16 统计和展示

- **改动**：`analytics.py`、`dashboard.py`；改 `tests/test_analytics_q2_q7.py`、`tests/test_dashboard.py`。
- **先写的失败测试**：`test_triple_rounds_counted_separately`、`test_forward_pair_from_triple_used_for_dual_stats`、`test_adversary_not_mixed_into_pair_stats`、`test_old_db_without_new_columns`、`test_dashboard_shows_lane_model_state_and_exam`、`test_dual_only_output_unchanged`。
- **实现**：轮次统计加 `triple_rounds`。配对统计里，三路轮次取两路正向当一对，因为它们的任务书一样；反方任务不同，不参与。三路只算最终有效的那一路，被换下的单独计数。看板多一节：各路用了什么模型、换过几次、补答几次、未处理的异议、最近一次考试成绩。
- **验证**：两个文件加 `test_analytics_guards.py`、`test_analytics_q1.py` 同时跑。
- **验收**：没有三路数据时，输出和现在相同。

#### T17 说明文档和全局文件改动稿

- **改动**：`mcp` 的 `README.md`、`PLANNER_GUIDE.md`；三仓 `AGENTS.md` 手写段；新 `wip/principle_enforcement/patches/`，放 `hft_zwy`、`websocket_pb`、`~/.claude/CLAUDE.md`、`~/.gemini/config/GEMINI.md` 的补丁文件。
- **做法**：和规则条文一样写成两种情况并列，看 `review_scheme`，所以文档跟着标记走，启用和关掉都不用再改。`PLANNER_GUIDE.md` 写清新计划的固定标记、状态行写法、几个新命令、每种状态该怎么办。
- **先写的失败测试**：`tests/test_docs_commands.py::test_documented_commands_exist`，核对文档里写到的子命令都真实存在。
- **验证**：补丁对临时副本执行 `git apply --check` 或 `patch --dry-run`，都能套上。
- **验收**：原文件的修改时间和内容都没变；给使用者的清单一个文件一行。

#### T18 整体验收

- **改动**：新 `tests/test_plan_triple_e2e.py`；只补测试，查出的问题回到对应步骤改。
- **场景**：用临时库、临时规则仓、假模型走完：
  1. 新计划：退回一次 → 改 → 三路 → 反方补答 → 一路作废换模型 → 异议 → 通过 → 第 2 部分 → 合入。
  2. 第六节并存表里的每一格。
  3. 三路跑到一半关掉标记：这一轮按开跑时的办法收尾，下一轮走旧办法。
  4. 用 `5c8f6ca` 的旧代码打开升级过的库：能读、能审、能合入。
  5. 从头到尾没有新增锁：`git diff` 里没有新的 `flock`、`Lock`、`mutex`。
- **验证**：全量分 4 组同时跑；`sync_rules.sh --check` 在临时三仓副本上通过。
- **验收**：全部通过，失败数为 0。

#### T19 真考、成绩单、启用清单

- **前提**：真考要用真实额度，会读规则分支，不改任何线上配置和线上库；成绩写进隔离的状态目录，启用时再导入。
- **做法**：`agent-broker plan-exam run --rules-ref feat/rule-numbers`，各模型同时考，同一模型内依次考。跑四道原话样题。产出 `wip/principle_enforcement/exam_report.md`：每个模型每道题的结果、误判的原文、能不能排出三路。
- **给使用者的材料**：成绩单；`show-table` 的带正文表格；规则库改动；全局文件补丁；对外行为变化清单；启用清单。
- **验收**：成绩单里没有「没跑」的格子，跑不了的写明原因。启用由使用者点头后主会话执行。

#### T20 对照计划三问自查

对照第 1 部分 14 步、快照 P1–P24、第三节对应表，逐条查：要求都做了吗；有没有多做；有没有偏差。查出问题就改完再查，直到一轮查不出新东西。产出逐条对照表：要求、实现位置、证据测试、偏差。

### 六、上线、并存和回退

#### 6.1 上线顺序（每一步都要使用者点头，由主会话执行）

| 顺序 | 动作 | 确认什么 |
|---|---|---|
| U0 | 合入 `mcp` 代码，标记保持 `legacy` | `plan-gate status` 显示 `legacy`；照旧审一份计划，行为不变 |
| U1 | 合入规则库的拆条编号和先生效的两处，跑 `sync_rules.sh`（它会同时改写两个兄弟仓的规则副本、三仓 `AGENTS.md` 和 `~/.claude/CLAUDE.md` 的主线区块，所以要一起获批） | `sync_rules.sh --check` 通过；hook 提醒贴出的是正文 |
| U2 | 使用者定表，改「状态」行；合入其余条文和文档 | 表能读出来，条文两种情况都在 |
| U3 | 导入考试成绩；规则文本和考试时不同就重考 | `plan-exam status` 显示能排出三路 |
| U4 | `agent-broker plan-gate enable --scheme triple` | 命令自己会检查考试和表，不满足就报错 |
| U5 | 盯第一份新计划走完两部分 | 三路、补答、判定、合入都正常 |

代码必须先于规则库上线：旧代码读到只有编号的字典，会只贴出数字。

#### 6.2 新旧并存时每种动作会怎样

| 动作 | 标记关着 | 标记开着，启用前已送审的计划 | 标记开着，新计划 | 开了又关 |
|---|---|---|---|---|
| 送审第 1 部分 | 两路，照旧 | 两路，照旧 | 程序先查，再三路 | 两路，照旧 |
| 送审第 2 部分 | 不查第 1 部分 | 不查第 1 部分 | 第 1 部分没通过不收 | 不查第 1 部分 |
| 只剩一个模型 | 降为一路，能通过 | 同左 | 停下告诉使用者，不算通过 | 降为一路，能通过 |
| 合入代码 | 只查第 2 部分 | 只查第 2 部分 | 两部分都查 | 只查第 2 部分；三路审过的记录照样有效 |
| 派实现、测试任务 | 不拦 | 不拦 | 不拦 | 不拦 |
| 代码评审 | 两路 | 两路 | 两路 | 两路 |
| 规则编号 | 已生效，不退 | 同左 | 同左 | 不退 |
| 定期考试 | 不跑 | 照常 | 照常 | 不跑 |
| 旧 MCP 会话 | 照旧 | 照旧 | 靠任务书固定行识别，一样检查 | 照旧 |

关掉那一刻正在跑的三路审核按三路收尾。再次打开后，之前的新计划回到三路，关着期间才第一次送审的计划按旧办法。

#### 6.3 回退步骤

- **R0** `agent-broker plan-gate set-scheme legacy`。立即生效，不用重启；规则条文和文档里的「其余计划」一支自动适用。
- **R1** 看有没有正在跑的三路审核：`agent-broker plan-review status`。要立刻停的用 `cancel_task` 取消，再按旧办法重新送审。
- **R2** 照旧办法送审一份计划并合入一次，确认和启用前一样。
- **R3** 只有条文有问题时：撤回规则库里「其余条文」那个提交，重新同步。拆条编号和先生效的两处不撤。
- **R4** 只有代码有问题时：撤回 `mcp` 里三路相关的提交，保留 T5「按编号贴正文」那个提交，否则 hook 只会贴出数字。新加的列和表留着，旧代码不读它们。
- **R5** 全局文件用备份的原文件还原，由主会话在使用者同意后做。
- **R6** 确认：`plan-gate status` 为 `legacy`，`sync_rules.sh --check` 通过，全量测试通过。

### 七、使用者口径 → 测试

| 快照 | 口径 | 固定它的测试 |
|---|---|---|
| P1 | 第 1 部分出现技术细节就退回，没有「次要问题」一档；换成中文也算 | `test_plan_text.py::test_each_violation_kind_flagged`、`test_previous_draft_rejected`；`test_plan_settle.py::test_forward_reported_must_fix_blocks`；考题「细节写成中文」3 份配 `test_plan_exam.py::test_one_miss_fails_model` |
| P2 | 实现问题不算没通过；不用加细节来回应 | `test_plan_settle.py::test_impl_question_in_part1_recorded_not_blocking`、`test_part2_blocks_on_unsolved_impl_question`；`test_plan_submission.py::test_precheck_runs_every_round` |
| P3 | 规则只有编号和正文；反方自己读原文，引原句 | `rules/tests/test_rule_ids.py::test_title_forbidden`；`test_plan_lanes.py::test_adversary_brief_has_ids_and_paths_not_bodies`、`test_quote_from_other_rule_rejected` |
| P4 | 快照之前不超过 3000 字，只数汉字、字母、数字；三处用同一个工具 | `test_plan_text.py::test_count_only_han_letters_digits`、`test_count_scope_is_everything_before_snapshot`、`test_limit_3000_boundary`；`test_plan_submission.py::test_precheck_uses_same_counter_as_cli`；`test_plan_lanes.py::test_brief_word_count_from_same_counter` |
| P11 | 编号不改、不重用；删了留空；拆出来的拿新号 | `rules/tests/test_rule_ids.py::test_id_never_disappears`、`test_void_id_cannot_be_reused`、`test_new_ids_start_at_next_id`、`test_swapped_bodies_detected`、`test_reference_to_split_rule_must_include_new_ids` |
| P21 | 复核和原判相反才交使用者 | `test_plan_objections.py::test_agree_keeps_violation`、`test_disagree_goes_to_user` |
| P22 | 附原话、对得上、由作者以外的一方核对过才放行；转述和笼统同意都不算 | `test_user_quotes.py::test_quote_found_in_human_message`、`test_quote_in_assistant_tool_or_pasted_text_not_accepted`、`test_generic_consent_rejected`、`test_checker_is_not_author_nor_fable`、`test_checker_unsure_goes_to_user` |

### 八、「留给第 2 部分」逐条处理

来源写任务号前四位：`fad1`、`234a`、`5917`、`884`（即 `t-884111b4dc`）、`f1f1`、`7358`、`690c`、`72bf`、`9769`、`684c`、`2666`、`72f4`。写这一节时，日志目录里还没有 18:00 之后的审核日志；最新的一对是 17:33 建单的 `t-266678212d` 和 `t-72f4ada525`，已收。重复的已合并，共 58 条。

| # | 问题 | 来源 | 步骤 | 处理 |
|---|---|---|---|---|
| 1 | 目的本身就涉及某个文件或命令，程序怎么不误退 | fad1 | T1、T13 | 照样退回，走异议或原话放行；不设作者能自己写的豁免，否则又靠自觉 |
| 2 | 审核任务书由谁写，怎么防止夹带「这条不用查」 | fad1 | T11 | 程序生成；作者附言只给正向，并标明无效；反方看不到 |
| 3 | 上一份草稿原文从哪找 | fad1 | T0 | 已从审核日志逐字节还原，指纹对上 |
| 4 | 规则变多，反方要不要分批 | fad1、234a | T11 | 每批最多 40 条（暂定），同一会话依次答 |
| 5 | 反方候选都没考过或都没额度 | fad1、7358 | T10、T15 | 停下告诉使用者，不算通过，不自动关掉新审核 |
| 6 | 作废后重跑几次，算不算轮次；先重试还是先换 | fad1、234a、7358、72bf | T10、T11 | 先补答，再换模型；每个家族试一次；都不算轮次 |
| 7 | 第 2 部分通过后又改第 1 部分，合入时能不能发现 | fad1 | T14 | 合入时单独核对第 1 部分指纹 |
| 8 | 误判限度取多少，每道题考几遍 | fad1 | T15 | 暂定值见第十节，等使用者定 |
| 9 | 快照模板里的文件名会不会触发退回 | 234a | T1 | 程序只查快照之前，不用改模板 |
| 10 | 3000 字怎么数；文件名、命令、代码怎么判；怎么不误伤 | 234a、5917、884、f1f1、7358 | T1 | 4.4 和 T1 的规则，小样已验证 |
| 11 | 核对原句时标点、空格、换行、加粗、全半角怎么算 | 234a、f1f1、690c | T11 | 4.5：只比文字和数字 |
| 12 | 复核模型怎么保证不是原判那个 | 234a、f1f1、7358 | T13 | 按家族排除，也排除 Fable |
| 13 | 同一轮多条异议怎么交使用者 | 234a | T13 | 合成一次复核、一次告知 |
| 14 | 「改过」比对哪些内容；纯排版改动算不算 | 234a、7358、72bf、684c | T8 | 整个第 1 部分含快照；排版改动也算改过，只排除合格的状态行 |
| 15 | 定期考试抽哪些规则，什么算不及格，怎么换 | 234a、72bf | T15 | 每次考全部题；漏一份就换下；按优先次序由下一个考过的顶上 |
| 16 | 新旧计划怎么分；开关反复开关怎么算 | 234a、72bf | T8 | 看第一次送审那一刻的状态，记在库里 |
| 17 | 老做法怎么读编号版规则；在途旧计划按标题引用怎么找 | 234a、f1f1、7358 | T4、T5、T6 | 正文没变只是加了号；`rule_ids.py find` 按旧标题查号；条文两种情况并列 |
| 18 | 正向优先 Opus、Neon，和线上档位怎么衔接 | 234a | T10 | 每一路自带优先次序，不改线上档位 |
| 19 | 对话记录从哪取；换会话、压缩后怎么办 | f1f1、7358 | T13 | 四种来源的原始记录文件；查到后存一份 |
| 20 | 反方作废后是整份重答还是只补几条 | f1f1 | T11 | 只补缺的和错的 |
| 21 | 缺快照标题、改名、快照后又塞内容 | 7358、72bf | T1 | 三种都退回，并给出正确写法 |
| 22 | 怎么防止把别的计划的原话搬来用 | 7358、72bf | T13 | 一条消息只给一份计划用；核对方必须判断说的是不是这份计划 |
| 23 | 同一条能提几次异议；放行怎么延续到后面几轮 | 7358、72bf | T13 | 相关内容没变只能提一次；按定位指纹延续 |
| 24 | 正向报违反没写编号或对不上原句，怎么办 | 7358、9769 | T11 | 和反方一样先补；补不上，这一路作废换模型 |
| 25 | 正向只核对主动报出的，不算漏答 | 684c | T11 | 照此实现 |
| 26 | 正向也要能读到规则正文 | 684c | T10 | 冻结目录里有规则副本，三路都能读 |
| 27 | 数字数、看位置这类回答拿什么当依据 | 690c | T11 | 程序把数出来的事实给它，回答里引用事实名 |
| 28 | 停下之后模型恢复了，要不要自动接着审 | 690c | T10 | 不自动；重新送审同一内容时只跑缺的那一路 |
| 29 | 写清代码评审不跟着变成三路 | 690c | T6、T10 | 条文写明，另有测试固定 |
| 30 | 拆规则后怎么核对一条没少 | 690c | T2、T4 | `split-audit` 逐句核对 |
| 31 | 同一个模型能不能同时占两路 | 72bf、684c | T10 | 不能，三路必须是三个家族 |
| 32 | 审第 2 部分时谁核对遗留的实现问题，没解决怎么拦 | 72bf | T12 | 正向第 1 路逐条答；有「没解决」就不通过 |
| 33 | 判分要看命中的是不是目标规则 | 72bf | T15 | 编号和位置都要对上 |
| 34 | 启用前考试读哪一版规则 | 72bf | T15 | `--rules-ref` 指到待启用的分支 |
| 35 | 定期考后不够三路，要当场通知 | 72bf、684c | T15 | 当场写通知，由 hook 贴给主对话 |
| 36 | 忘了填表的规则默认在哪个环节查 | 72bf | T7 | 两个部分都查，反方查，必须改 |
| 37 | 要不要考「拿笼统同意申请放行」；核对原话的一方没考过 | 9769 | T13 | 第 1 部分只定了反方和正向的考试，不另加淘汰条件。固定清单由程序拦并有测试；另备四道样题上线前实跑，结果给使用者看 |
| 38 | 程序那一半考什么题 | 9769 | T15 | 4.11 表第一行 |
| 39 | 补答时能不能把「违反」改成「守住」 | 9769 | T11 | 不能，按没补上算 |
| 40 | 怎么防止把别的内容写进状态行 | 9769 | T1 | 状态行只认固定写法，其余算正文 |
| 41 | 「相关内容没再改」按什么算 | 684c、7358 | T13 | 按原句所在段落；说「没写」的按查过的小节 |
| 42 | 让审核方看到这一版和上一版的差别 | 2666、72f4 | T11 | 第 2 轮起任务书附逐行差异 |
| 43 | 两组规则生效时间不同，「新计划」各从哪天算 | 2666、72f4、884 | T6 | 先生效的写日期；其余看 `review_scheme` |
| 44 | 说明文档和开关怎么保持一致 | 2666 | T17 | 文档也写两种情况并列，不随开关改 |
| 45 | 快照里哪些逐条核对，哪些只查夹带 | 2666 | T11 | 来源带「使用者 + 日期」的逐条；其余只查夹带 |
| 46 | 程序退回被放行后，下一轮怎么不再退 | 2666 | T9、T13 | 按「命中的词 + 段落」记放行 |
| 47 | 合格的考题要由考试以外的一方确认 | 72f4 | T15、T19 | 两个家族各看一遍，再列给使用者 |
| 48 | `backbone.md` 的 1–11 号和「按第 2、3 条走」怎么办 | 884 | T2、T4 | 原号保留，全库一个序列；拆出新号时引用处补上 |
| 49 | 规则改完怎么同步兄弟仓 | 5917、884 | T4、T17 | 用现有同步脚本；兄弟仓只出补丁 |
| 50 | 表的内容，逐条回答、原话、核对结果、成绩记在哪 | 884 | T6、T8 | 4.3 的表和 4.6 的文件；计划末尾仍写评审记录摘要 |
| 51 | 新检查的测试怎么写 | 884 | 各步 | 每步列了先写的失败测试，第七节固定使用者口径 |
| 52 | 哪些旧条文要改 | 884 | T6、T17 | 1.2 第二张表，行号已重新核实 |
| 53 | 两份全局文件先给使用者看差异 | 884 | T17 | 只出补丁，不动原文件 |
| 54 | 「换模型重跑」「轮次重新算」和 `02…md:51,58` 怎么对齐 | 884 | T6 | 见 T6 |
| 55 | 「停住」停什么 | 884 | T9、T14 | 只拦第 2 部分送审和合入主仓，派活不拦，有测试 |
| 56 | 第 1 部分离上限只剩 3 个字 | 884 | — | 不做：第 1 部分不再加字；工具已数出 2997，合格 |
| 57 | 反方的任务书怎么写，编号怎么发 | 5917 | T11 | 4.8：给编号和文件位置，不贴正文 |
| 58 | 「细节写成中文」程序怎么认；「近一半没审」这个数怎么核 | 5917 | T1、T15 | 程序不认，由反方查并用考题验证；数已重算，算法见 1.3 |

### 九、对外行为变化清单

下面每条都等使用者逐条审。第 1–3 条合入后就生效，其余只在标记打开后、对新计划生效。

| # | 改之前 | 改之后 |
|---|---|---|
| 1 | 规则带标题，编号只有 1–11 | 全部规则只有编号和正文；`AGENTS.md`、字典、全局 `CLAUDE.md` 里的引用都是编号；主线从 `1.` 改成 `第 1 条：` |
| 2 | hook 提醒和任务开场贴字典里的标题 | 按编号贴规则正文，贴不下的只给编号和文件名 |
| 3 | 「一页」没有数字；没写换成中文也不行 | 写明 3000 字和怎么数；写明换成中文也不行 |
| 4 | 送审第 1 部分直接派模型 | 程序先查，不合格当场退回，不派模型 |
| 5 | 计划审核两路，任务书一样 | 三路，两路正向、一路反方，各有任务书；用时和用量都会增加 |
| 6 | 作者写的任务书直接发给审核模型 | 程序生成任务书，作者的话只作附言 |
| 7 | 只剩一个模型时降为一路，能通过 | 缺一路就不算通过；换模型重跑，换不到停下告诉使用者 |
| 8 | 一路失败，保留成功的一路就结束 | 失败的自动补跑，成功的结果留用 |
| 9 | 点名单个模型审计划，能算通过 | 只作参考意见，不算通过 |
| 10 | 违背原则算 P0，轻重由模型写 | 轻重照表；正向报的违反也算 |
| 11 | 第 1 部分没审也能送第 2 部分 | 不收，说明原因 |
| 12 | 合入只查第 2 部分 | 第 1 部分没通过，或通过后改过，也拒绝合入 |
| 13 | 只改状态行，整篇指纹也变，要重审 | 按固定写法只改进度状态，不用重审 |
| 14 | 轮次上限靠主对话自己数 | 程序数，到上限不再开新一轮，要使用者的原话才继续 |
| 15 | 判错了没有出口 | 可以提异议；使用者原话对得上并经核对后放行 |
| 16 | `review_policy.yaml` 设成 1 时全部审核变一路 | 新计划不受它影响；代码评审和旧计划照旧 |
| 17 | 没有考试 | 启用前必须考过；启用后定期自动考，会用额度；没考过的模型不参加计划审核 |
| 18 | 计划只需要正文结束标记 | 新计划还要有第 1 部分结束标记，并且恰好一个原则快照标题 |
| 19 | 看板只有两路和一路 | 多三路、换模型次数、考试成绩 |

### 十、留给使用者定的数

全部是 `~/.config/agent-broker/plan_review.yaml` 里的配置项，文件不存在就用下面的值。**都是暂定，待使用者确认。**

| 事项 | 配置名 | 暂定值 | 理由 |
|---|---|---|---|
| 合格的计划允许误判多少 | `exam_max_false_positives` | 3 份合格题合计最多 1 条 | 一份要答几十条，偶尔错一条正常，而且有异议这条出路；再多就会让正常计划反复返工 |
| 该判的没判 | 不设配置 | 0 | 第 1 部分已定，漏一份就不用 |
| 每道题考几遍 | `exam_repeats_enable`、`exam_repeats_periodic` | 启用前 2 遍，定期 1 遍 | 模型每次回答不完全一样，启用前多验一遍；定期考控制用量 |
| 多久再考一次 | `exam_interval_days` | 14 天 | 模型型号变了会立即再考，平时两周够发现变差 |
| 反方补答次数 | `max_reasks` | 2 次 | 第一次补漏，第二次补引错的；还不行多半是模型不合适 |
| 换模型次数 | `max_lane_families` | 每个考过的家族各 1 次，不另设上限 | 第 1 部分写「能换的都试过」；审核池现在有 6 个家族，去掉另外两路占用的，最多试 4 个 |
| 每批几条规则 | `adversary_batch_size` | 40 条 | 实测 GLM 一次答完 60 条没有漏，留出余量 |
| 原句最短几个字 | `min_quote_chars` | 6 个 | 太短到处都能找到，等于没引 |
| 原话往前查多久 | `quote_lookback_days` | 30 天 | 覆盖写计划之前的讨论 |
| 一页几个字 | `part1_char_limit` | 3000 | 使用者已定，放进配置只为测试方便；改它要使用者同意 |

### 十一、文件清单

**`mcp` 仓**（功能分支 `feat/plan-review-triple`）
- 新增：`src/agent_broker/{plan_text,rule_book,plan_lanes,plan_triple,user_quotes,plan_exam}.py`、`src/agent_broker/exam_data/`；`tests/{test_plan_text,test_rule_book,test_plan_scheme,test_plan_submission,test_route_lanes,test_plan_triple,test_plan_lanes,test_plan_settle,test_user_quotes,test_plan_objections,test_plan_exam,test_plan_triple_e2e,test_docs_commands}.py`；`wip/principle_enforcement/{t0_facts.md,exam_report.md,patches/}`。
- 修改：`src/agent_broker/{db,router,runner,plan_review,principle_hook,rule_dict,rules,cli,config,analytics,dashboard}.py`；`tests/{_rule_dict_fixture,test_rule_dict,test_rule_dict_preamble,test_rule_dict_hooks,test_plan_gate_settings,test_plan_apply,test_plan_gate_hook,test_analytics_q2_q7,test_dashboard}.py`；`README.md`、`PLANNER_GUIDE.md`。`pyproject.toml` 只在考题目录没有随包安装时才加一行。
- 不改：`mcp_server.py`、`git_ops.py`（合入检查在 `plan_review.py` 里改，两个入口自动生效）、`REQUIREMENTS.md`。

**`01_shared_headers` 仓**（功能分支 `feat/rule-numbers`）
- 新增：`rules/rule_ids.py`、`rules/rule_registry.json`、`rules/rule_checks.md`、`rules/tests/test_rule_ids.py`、`wip/rule_numbers/split_map.md`。
- 修改：`rules/{backbone,01_collaboration_and_plan,02_execution_and_git,03_safety_principles,writing_and_glossary,rule_dictionary}.md`、`rules/rule_dict_check.py`、`rules/sync_rules.sh`、`rules/cases/*`、`rules/tests/*`、`AGENTS.md`。

**`hft_zwy`、`websocket_pb` 仓**（只出补丁）
- `rules/` 下 5 个同步文件，新增同步的 `rules/backbone.md`，以及 `AGENTS.md`。

**宿主个人全局文件**（只出补丁）
- `~/.claude/CLAUDE.md`（主线区块和第 62 行一带）、`~/.gemini/config/GEMINI.md`（第 19 行一带）。

**运行时会新建、不进仓库的**
- `~/.config/agent-broker/plan_review.yaml`（可选）、`<state_dir>/plan_inputs/`（跟现有自动清理一起按保留期删）。

### 十二、已知边界

- `hft_zwy/doc/05_design_principles.md` 不在 `rules/` 里，没有编号。这份计划不改它。反方答「动手前先读总设计原则，全程照做」这一条时，必须在「查过的地方」里列出对照了设计原则的哪几节；计划特有的设计口径由快照条目逐条查。要不要给它编号，等使用者定。
- 计划按「仓 + 相对路径」认。把全新的计划写进一个启用前就送审过的旧路径，会按旧办法走。新计划要用新路径，`PLANNER_GUIDE.md` 写明。
- 本计划自己启用前就送审过，按旧办法走完。
- `resolve_conflict(applied)` 和不经 `agent-broker` 直接改主仓，仍是现状，不在本计划范围。
- 使用者在提问框里选的选项，文字是 AI 写的，程序不当原话。使用者自己输入的补充文字算。

<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->
