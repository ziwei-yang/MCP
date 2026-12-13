# 用工具把住「改动合入主仓」这一关（计划）

状态：T0–T6 的代码和隔离环境验收已做完，在功能分支上，没有并入主分支。使用者 2026-12-13 定下「新旧两个版本同时正常工作」的原则；第 1 部分「上线方式」一节三轮审核收敛；第 2 部分新增 T9–T15 一节，正在送审。收敛后实现、测试，并入主分支和打开开关前回使用者批准。

## 第 1 部分：目的、方向、逻辑步骤

### 目的

原则库里已经写了「代码改动合入主仓之前先有计划、计划先过审核」「问使用者之前先想三件事」，但这些都靠主会话自己想起来，实际发生过没有照做的情况。

这份计划要做到：到了那一步，由 `agent-broker` 和 hook 直接拦住或自动补上，不再依赖主会话自觉。

### 使用者定的原则

子代理在自己的隔离工作区里可以不按计划改代码、做各种测试，这没有问题。要管的是改动离开隔离工作区、合入主仓的那一刻（使用者 2026-12-13）。

由此定下：派任务时不做任何检查；检查放在合入改动的时候。

### 方向

在现有的 `agent-broker` 和规则字典 hook 上加四样东西，不另起新工具：

1. 合入子代理的改动时，如果改动里有代码文件，必须有一份审核收敛的计划，否则 `agent-broker` 不让合入。
2. `agent-broker` 自动往实现、测试任务的任务书里加一句：超出任务书的改动，在回报里单独列出。
3. 主会话调用提问工具问使用者时，hook 先退回一次，要求先确认三件事。
4. `agent-broker` 自动往审核计划的任务书里加两条必答项：计划有没有交代同类问题、有没有交代问题能不能从根源消灭。

没有采用的做法：

- **只加文字条文**：已经加过，实际没拦住。
- **派任务时按任务角色检查**：这是上一版的做法，审核四轮没有收敛。原因是实现任务这个角色还被用来合并推送、只改计划文档、做只读检查，每一种都要单独写例外。它也和使用者的原则不符：隔离工作区里怎么改都可以，不该在派任务时拦。
- **让程序读计划末尾的评审记录来判断是否收敛**：现有计划的评审记录有四种不同写法，程序读不准。改为由 `agent-broker` 自己记录每次审核的结果。

### 现状（已核实）

- 子代理的改动先留在它自己的隔离工作区里，主会话验收后调用 `agent-broker` 的合入动作，才进主仓。合入动作现在只有一个可选的检查：改动是否通过了代码审核（主会话通过 MCP 调用时默认关闭，命令行调用时默认打开）。没有任何和计划有关的检查。
- `agent-broker` 保存的审核结果只是一个状态（通过、要求修改、阻塞、失败等）加上一段文字，没有 P0、P1、P2 的个数；审核记录绑的是代码改动，不是计划文件，所以现在查不出「某份计划最近一次审核有没有收敛」。
- 任务书的自动补充已经有现成的位置：审核任务会自动加 P0/P1 举证要求，实现和测试任务会自动加步骤交接要求。
- 「哪些文件算代码」的清单写在规则字典文件里（`01_shared_headers/rules/rule_dictionary.md`，按文件后缀和文件名分；配置文件放在 `wip/`、`issues/` 这类草稿目录下时不算代码，代码文件放在哪里都算代码），hook 加载到字典后才用得上。目标仓没有规则字典时，hook 完全不分类。近三周 126 次合入里，有 79 次的目标仓今天加载不到规则字典（`mcp`、`00_hft_system`、各种临时工作副本等）。
- 同一份计划在真实任务书里有多种路径写法：绝对路径、仓内相对路径、计划被复制到临时工作副本里的路径。近三周约有 6 份计划各有两种以上写法。
- hook 现在只认改文件、跑命令、派子代理、验收子代理这几类动作，认不出「提问」这个动作。规则字典里已经有「找使用者拍板」这一条，但没有接到任何触发点上，主会话实际上从来读不到它。
- 「退回一次」的实际含义是：最近 50 次工具调用里第一次出现时退回，不是每个会话只退一次。哪些触发点可以退回，写死在两处名单里：`mcp` 仓的 hook 代码和 `01_shared_headers` 的字典检查脚本；现在只有改代码、派子代理、提交推送三种。
- 最近三周的任务记录里，`agent-broker` 记下了 126 次合入，全部来自实现任务。同期的约 600 个实现任务里有 22 个没有任何计划直接改代码，38 个只改计划文档，15 个是使用者已批准的合并推送（这类任务自己执行 git 命令，不经过 `agent-broker` 的合入动作）。
- 126 次合入按改到的文件分：只有代码 78 次，代码加文档或配置 43 次，只有配置文件 2 次，只有计划文档 3 次；其中 3 次在改代码的同时也改了计划文档本身。测试任务的改动近三周全部被放弃，没有一次合入。
- 合入被拒绝的调用，现在不留任何记录。
- `agent-broker` 现有 664 个测试（上次实测 663 个通过、1 个跳过），规则字典检查脚本现有 61 个测试；动手前在第 2 部分的第一步重新跑一遍确认。

### 逻辑步骤

**步骤 1：审核任务记下它审的是哪份计划、审的结果。**

- 派审核任务时带上计划文件路径，并说明审的是第 1 部分还是第 2 部分，`agent-broker` 就把这次审核的结果记到这份计划名下。`agent-broker` 不去读计划内容判断它是不是计划、有没有分两部分，只认派任务时给的这两项。
- 一份计划只有一个名字：它所在主仓的根目录，加上它在仓内的相对路径。派审核任务和合入时给的路径不管是绝对路径、相对路径，还是临时工作副本或隔离工作区里的那一份，`agent-broker` 都先换算成这个名字再记、再查。这里的主仓指计划文件自己所在的那个 git 仓，不顺着远端地址去找。送审的那一份如果和主仓里的那一份内容不一样（例如送审的是临时工作副本里的），合入时会被判成「审后改过」，拒绝信息里要写出指纹取自哪一份；送审前先把两份统一。换算不出来的直接拒绝并说明，真实会遇到三种：以 `/` 开头但其实是仓内相对路径的写法、计划放在不是 git 仓的目录里、计划所在的工作副本已经删掉；这三种都改用主仓里那份计划的路径。
- 专门审计划的任务角色（`plan_review`）不带计划路径就拒绝建任务。其他审核任务（审代码改动、审文档、回答某个技术问题等）照旧，不带路径也能建，只是结果不记到任何计划名下。
- 审核方的报告必须有一行固定格式的结果，写明 P0、P1、P2 各几个，以及步骤 4 两条必答项的答案。`agent-broker` 读这一行并保存。
- 双路审核时，两路都是 0 个 P0 且 0 个 P1，才记为收敛。只跑了一路的审核，这一路 0 个 P0 且 0 个 P1 也记为收敛，但记录里标明「单路」和原因，并在任务结果和用量页面里显示。只跑一路的真实情况有下面几种，都按这条算：审核池只剩一个模型可用而自动降级；主会话在一个本来就是单路的审核任务里续审下一轮；派任务时指定了某个模型；配置成只跑一路。在双路审核任务里续审下一轮，跑几路要看实际运行：第 1 轮两路都跑了的，续审仍然跑双路，按双路算，两路都 0 个 P0 且 0 个 P1 才收敛；第 1 轮因为只剩一个模型而降成单路的，续审会沿用那一路的会话只跑一路，按单路算。跑了几路一律以实际运行为准，`agent-broker` 不为这份计划改动现有的分路规则。
- 计划正文的指纹在派出审核任务那一刻记下，保存审核结果时再比一次；审核期间正文变过的，这一轮记为未收敛。
- 哪些算正文，用计划文件里的一行固定标记来分：标记之前是正文，标记之后（评审记录、状态、做完后写回的现状）不算正文。`agent-broker` 只找这一行标记，不靠章节标题猜。没有标记的计划，整份文件都算正文，这时在末尾追加评审记录也会被当成改了正文；所以送审之前先加好这一行标记。
- 验收：造一份计划，分别用「收敛」「有 P1」「缺结果行」「必答项答没有」「单路降级收敛」「同一任务续审收敛」「审核期间正文被改」「双路一成一败」这几种情况去试，保存的结果和预期一致；不带计划路径的 `plan_review` 任务被拒，不带计划路径的其他审核任务照常建立；只在标记之后追加内容不改变指纹，标记之前改一个字指纹就变，没有标记时整份文件算正文；同一份计划分别用绝对路径、相对路径、工作副本里的路径去记和查，落在同一个名字下。

**步骤 2：合入改动时检查计划。**

- 派任务时不做任何和计划有关的检查。子代理在隔离工作区里怎么改、怎么试都可以。
- 主会话调用合入动作时，`agent-broker` 先看这次改动碰了哪些文件，用规则字典里那份「哪些文件算代码」的清单来分。这个检查对所有仓都生效，不管目标仓自己有没有规则字典：目标仓有字典就用它的，没有就用 `01_shared_headers/rules/` 里的那一份（它在本机的位置由 `agent-broker` 的配置给出），这时路径仍然按目标仓来算（不能因为文件不在 `01_shared_headers` 底下就判成不算代码）；两处都读不到时不让合入，并说明原因（这时可以用步骤 6 的开关关掉检查）。分类结果：
  - 改动里没有代码文件（只改了计划、文档，或者没有改动）：直接合入。
  - 改动里有代码文件：合入时必须带上所属计划的路径。`agent-broker` 查这份计划名下「第 2 部分」最近一次审核：没审过、没收敛、审核之后正文改过、计划里没有正文标记行，都不让合入，并在拒绝信息里分清是哪一种原因、下一步该做什么，同时写出查的是哪份计划（换算后的名字）的第 2 部分、有审核记录的计划有哪些（按计划的名字列，写明各自属于哪个仓；计划常常不在合入的目标仓里）。
  - 这次合入的改动本身就改了计划正文的：合入照常按上面的规则判断；合入之后这份计划的正文和审核时不一样了，下一次合入会被拒，拒绝信息单独说明是这一种，需要把改过的计划重新送审。
- 被拒绝合入的改动不会丢，仍留在隔离工作区里。主会话回去写计划或改计划、过审核，收敛后再合入；或者放弃这次改动。
- 收敛后怎么合入，分两种。`agent-broker` 现有的规矩是：主仓从派任务那一刻起没变过、工作区也干净，原任务才能合入。计划放在别的仓、目标仓没动过的，原任务直接再合入一次即可。计划就写在目标仓里的（最常见），新写的计划文件不管提交没提交，都会让原任务合不进去；这时按现有做法另派一个实现任务，任务书写明所属计划，把隔离工作区里试出来的改动照计划搬过来，由新任务合入。不为这种情况放松现有的「主仓没变过、工作区干净」检查。这项现有检查排在计划检查之前，所以计划写在目标仓时，原任务再合入看到的拒绝原因是「工作区不干净」或「主仓已变」，看不到「计划审后改过」这一条；这是预期的，处理办法同上。
- 一次改动同时属于几份计划的，可以带多个计划路径，每一份都要通过检查。
- 验收：五种情况各一个测试——只改文档的改动直接合入；有代码文件但没带计划被拒；计划没收敛被拒；计划审后改过被拒；计划收敛且没改过放行。被拒之后隔离工作区里的改动原样还在。另加：目标仓没有规则字典时照样分类、照样检查；两处字典都读不到时被拒；被拒后不改任何东西再试一次仍然被拒；计划放在别的仓时补审收敛后原任务再合入放行；计划写在目标仓时原任务合不进去、另派的实现任务带着计划合入放行；改动里同时有代码和计划正文的那一种。
- 每次被拒都留一条记录（哪个任务、哪种原因），在任务结果里看得到。

**步骤 3：没有计划的机械性批量工作怎么合入。**

- 原则库允许「机械性批量活」（例如同步全景页、改监控页面）不走主计划，但它改的文件有些算代码。近三周这类一共 2 个。
- 做法：合入时不带计划路径，改为写明这是机械性批量工作。`agent-broker` 放行，但把这次免检查记下来，在任务结果和用量页面里单独显示，方便使用者事后抽查。
- 验收：写明类别的合入放行并留下记录；改动里有代码文件、既不带计划也不写明类别的被拒。

**步骤 4：任务书自动补充。**

- 所有实现、测试任务的任务书自动加一句：做了超出任务书的改动，在回报里单独列出改了什么、为什么。子代理可以在隔离工作区里放开试，这句话只是让主会话在合入之前看得见。
- 审核计划的任务书（带了计划路径的审核任务）自动加两条必答项：计划有没有交代同类问题在别处会不会出现；计划有没有交代这个问题能不能从根源消灭。每条答「有 / 没有 / 不适用」。答「没有」的，这一轮不算收敛，主会话补上后重审。这两条不需要审核方举证生产环境怎么触发，因为它查的是计划有没有想到，不是代码有没有错。新功能类的计划（不是为了解决某个问题）可以答「不适用」。
- 验收：生成的任务书里各自有对应的文字，其他角色的任务书没有；造「必答项答没有」的报告，保存结果为未收敛。

**步骤 5：提问工具接上 hook。**

- 让 hook 认得「向使用者提问」这个动作（Claude Code 和 AGY 各自的提问工具），并把它加进「可以退回一次」的触发点名单。这份名单写死在两处，要一起改：`mcp` 仓的 hook 代码，和 `01_shared_headers` 的字典检查脚本。这是跨两个仓的改动，分成两个任务做，各自先写会失败的测试。
- 修改规则字典里「找使用者拍板」这一条，把它接到这个触发点上并设为第一次退回；字典只在 `01_shared_headers/rules/` 改，改完跑 `sync_rules.sh` 同步到另外两个仓并跑 `--check`。
- 生效范围：只在有规则字典的三个仓（`01_shared_headers`、`hft_zwy`、`websocket_pb`）生效。`mcp` 仓按之前的决定不纳入规则字典，在 `mcp` 仓里这一条仍然只靠条文。
- 「最近 50 次工具调用」怎么数，沿用现在的数法，不为这一条改动：只数送到规则字典 hook 的那些调用。AGY 只把几类工具送给 hook，所以在 AGY 里这 50 次数的是这几类工具的调用；这次只把提问工具加进送给 hook 的名单，不扩大到所有工具，已有触发点的数法不变。
- 提问这个动作不算「改过代码」，不会触发改代码之后才有的那些自查。
- 做不到的部分：主会话不用提问工具、直接在回复里列选项的情况，hook 拦不住，这部分仍然靠条文。
- 验收：模拟提问工具调用，第一次被退回并显示条目，第二次放行；其他工具不受影响；字典检查脚本认这个新触发点，`--check` 通过。

**步骤 6：开启和回退。**

- 步骤 2 的检查带一个配置开关。上线时直接打开。
- 上线前已经在做的计划，没有审核记录，第一次合入代码改动时会被拒，需要补一次审核。补审之前先给计划加上正文标记行。
- 回退：把开关关掉，合入动作恢复到不检查计划；步骤 4 的补充文字和步骤 5 的 hook 触发各自可以单独去掉。
- 开关只管步骤 2 的合入检查。步骤 1 里「`plan_review` 不带计划路径就拒绝」不受开关影响。现有测试里有一处用不带计划路径的 `plan_review` 建任务并断言成功，这一处改成带上一份有效的计划路径（另有一处同样不带路径、但断言的是别的配置错误，新检查排在那项校验之后，所以它不受影响），另加一个「不带路径被拒」的测试；这是对预期的明确修改，不是让测试躲开这种输入。
- 验收：开关关闭时，合入动作的行为和现在完全一样（成功、被拒、恢复、重复调用、清理、手工解决冲突逐项复测）；现有测试除上面明确修改的那一处外全部照旧通过。

**步骤 7：实际走一遍。**

- 前提：「开工前提」里的提交已获使用者批准并做完，主工作区干净。

- 用一个真实的小改动走完整流程：没有计划派出实现任务（应当能派出）；做完后合入被拒；写计划送审核，收敛后合入放行。
- 只改一份计划文档的任务，做完直接合入。

**步骤 8：对照计划三问自查。**

### 上线方式：新旧两个版本同时正常工作（2026-12-13 使用者定的原则；本节取代前面各步骤里与它冲突的写法）

使用者的原则（2026-12-13）：

- **不关旧会话，要让旧会话直接生效。**
- **旧会话既要能直接照原来的方式用，也不能出错。**
- **之后的修复都要考虑连续两个版本内的兼容性问题**：改动上线时上一个版本的进程还在跑，新旧两个版本要能同时正常工作；范围是相邻两个版本，不是无限往前兼容。其他决定都围绕这一条来做，使用者不再逐项决定。

背景（两轮可行性核实，都在临时库里用新旧两版代码实测，任务 `t-5077a8d1d4`）：

- 这台机器上有 10 个会话各开着一个 `agent-broker` 的 MCP 服务进程，加载的是旧版代码。已经在跑的进程没法从外面换掉它加载的代码。
- 每次都新起进程、因而总是跑当前代码的地方有两处：命令行（`agent-broker run` 等）和两个客户端的 hook（每次工具调用之前都会跑）。
- 旧进程里做的合入动作跑的是旧代码，不做计划检查。
- 原来把开关写成配置文件里的新配置项。实测：开关一打开，旧会话的派任务、取消任务、查额度当场全部失败，合入却照常成功、绕过检查。
- 曾考虑让数据库挡住旧进程的合入、再提示改用命令行。使用者否定：那就是旧会话出错。

做法：**所有和检查有关的事，都放到每次新起进程的地方去跑；旧进程只照原样执行。**

1. **合入检查放进 hook。** 两个客户端每次调用合入之前都会跑 hook。hook 按步骤 2、3 的规则查这次改动：只改文档的放行；碰到代码文件的要有审核收敛、正文没变的计划，或者写明是机械性批量工作；不满足就在 hook 里拒绝并说明原因，同时留一条拒绝记录。通过的，旧进程照原样合入。新版进程里原有的检查保留，两处规则相同。
2. **hook 只在这次调用真的会走到写主仓那一步时才查。** hook 先只读地照原有合入流程的全部前置条件过一遍，一条不漏，顺序和原流程相同：动作是不是合入、任务在不在、同一个仓有没有没收尾的合入、这个任务是不是已经合入、已放弃或已按放弃收尾、主仓有没有变、工作区干不干净、有没有改动清单、最新一轮是不是已完成、调用方给的改动指纹对不对、调用方要求先过代码审核时代码审核是不是已通过。上面是摘要，先后和每一条的确切条件以原流程的代码为准（例如原流程是在查完主仓、工作区和改动清单之后才查已放弃；要求先过代码审核但这个任务从没有过代码审核记录时，原流程是继续的）。第 2 部分对着原流程的代码逐条对照，原流程有而这里没列到的也算在内。任何一条不满足，hook 不插手、也不留记录，交给原有流程照旧报它原来的错。全部满足才做计划检查。这样旧会话不会看到以前没有的拒绝，原有的报错也不会被盖掉。合入检查由数据库里的开关单独控制，不受规则字典的模式影响，目标仓没有规则字典时照样查。
3. **所属计划怎么告诉检查，三种写法都认**：新会话用正式参数；任务书里写一行固定格式的计划路径；合入时在备注里写计划路径或机械性批量工作的类别（旧会话的合入动作本来就有备注这个参数）。先试、后补计划的情况用备注。三种写法的规矩：
   - 只认专门的固定写法：任务书里是独占一行、以固定前缀开头的声明，备注里是固定的键值写法。正文里顺带提到的路径、代码块和引用里的内容都不算。
   - 同时出现时只用一种，先后是：正式参数，其次备注，再次任务书里的固定行。后面的不和前面的合并。
   - 一次合入可以声明多份计划，逐份检查。
   - 实现任务续了几轮的，取最近一次写了声明的那一轮；那一轮写错了就按写错处理，不再往更早的轮次找。
   - **合入时声明写错了，不往后找别的写法。** 用了专门写法但格式不对、路径找不到、或者计划和机械性批量工作混着写的：只改文档的合入照常放行；碰到代码文件的，这一次合入直接拒绝，原因里写明是哪一处写错、正确写法是什么。不退回去用优先级更低的那种写法里的计划；声明了多份计划的，任何一份写错就整次拒绝，不跳过写错的那一份。没有审核通过的计划就合入代码本来就该被拒，这不算旧会话多出来的报错。新版进程里的检查和 hook 用同一套规矩。
4. **审计划的任务同样认任务书里的固定行。** 旧会话照旧通过 MCP 派审核任务，任务书里写明计划路径和审的是第几部分；新版在开跑这一轮之前取出来，建立审核记录和指纹。旧会话续审时，新版在开跑前补上这一轮的记录。任务书里写了多份计划或写错的，这一轮照常审，只是不算作某份计划的审核，结果里写明原因（这一轮的时间和额度会白花，接受这个代价，不为此新增报错）。续审那一轮写了声明但写错的，这一轮算作这份计划最近的一轮审核、结果不是收敛，不能让上一轮的收敛接着算数。双路审核时两路都按父任务实际的这一轮来取计划，第一次在续审那一轮才写明计划的也算数。
   - **「最近一次审核」按任务实际的轮次算，不只看审核记录。** 旧会话续了一轮又在开跑前取消、或者这一轮失败了，这一轮没有审核记录，但它是这份计划最近的一轮审核，结果不是收敛；合入检查不能越过它去认上一轮的收敛。
5. **「审计划的任务不带计划路径就拒绝」这一条取消**（原步骤 1 里的规定）。旧会话以前这样派是不报错的，按新旧同时正常工作的原则不能让它开始报错。不带路径的审核照常跑，只是不算作某份计划的审核；之后合入代码被拒时，拒绝原因里写明怎么带路径送审。
6. **开关和共享字典的路径存在数据库里**，用命令行的一条命令打开和关闭，不写进配置文件。配置文件的格式不变。实测旧进程的全部工具动作都照常、没有一个报错。
7. **数据库不拒绝任何旧进程的写入。**
8. **通过 hook 检查的合入，由 hook 记下它的判断**（哪份计划、是不是机械性批量工作、有没有改到计划正文）。这份记录只是补充说明，自己不算一次合入：合入有没有发生、发生了几次，一律以合入记录表里已生效的记录为准。旧进程写的合入记录缺这些说明时，才按任务、轮次和改动指纹去找 hook 的记录补上。所以 hook 放行之后旧进程又被原有检查拒了，不会多算；新会话里 hook 和新版进程各查一次，也不会算成两次。
9. **旧会话看结果的动作不变。** 审核结论它照样看得到；新版加在最外层的几个字段和拒绝历史它看不到，不报错。拒绝原因由 hook 在拒绝的那一刻直接给出。
10. **数据库加表、加列由新版命令行做**，打开开关的那条命令先确认已经加好再打开。hook 读开关时表还没有就当作开关关着。hook 已经判定要拒绝、但写拒绝记录时出错的，仍然拒绝，不因为记录没写成就放行。

新旧两个版本同时在跑时，每一种动作会怎样（实测或由实测推出，实现后逐项再测）：

| 动作 | 旧会话 | 新会话 |
|---|---|---|
| 派实现任务、放弃任务、处理冲突、看结果、查额度、列任务、看改动、取消任务 | 和现在一样 | 和现在一样 |
| 重复合入已合入的任务、崩溃后恢复、改动指纹不对、任务还在跑时合入 | 和现在一样，报原来的错或走原来的恢复 | 和现在一样 |
| 派审核任务、续审 | 和现在一样；任务书里写了计划路径的才算这份计划的审核 | 同左，另可用正式参数 |
| 合入只改文档的改动 | 和现在一样 | 和现在一样 |
| 合入有审核通过的计划的代码改动 | 和现在一样；任务书或备注里要有计划路径 | 同左，另可用正式参数 |
| 合入机械性批量工作 | 和现在一样；备注里写明类别 | 同左，另可用正式参数 |
| 合入没有审核通过的计划的代码改动 | 被拒，说明原因和补救办法（这是本计划的目的） | 同左 |

上线顺序：`mcp` 并入主分支 → `01_shared_headers` 并入主分支并同步 → 改 AGY 的 hook 配置 → 核对所有开着的会话的 hook 都在起作用（hook 的运行记录里能看到每个开着的会话最近都触发过；发现有会话的 hook 没在起作用的，先不打开开关，报给使用者决定）→ 用命令打开开关。没有换会话这一步。

回退：用命令把开关关掉，新旧会话的合入都立刻恢复原样。配置文件里没有新配置项，不存在换回旧版读不了配置的问题。

管不到的地方（补充下一节）：hook 自己出错或超时的时候，两个客户端都是放行。这时旧进程的那一次合入不受检查。检查实测一次 0.3 到 0.5 秒，客户端给的时限是 5 秒。本计划是防忘记，不是防恶意绕过，这一点接受，不为它加数据库层的拦截。没有配置 hook 的客户端不受管；现在接了 `agent-broker` 的只有 Claude Code 和 AGY，两个都有 hook。

### 这个检查管不到的地方

- **不经过 `agent-broker` 合入动作的改动**：子代理通过 ssh 直接在远端机器上改的东西；任务自己执行 git 命令做的合并和推送；主会话自己直接在主仓里改文件；合入起冲突后由主会话手工解决、再标记为已合入的那条路（近三周没有发生过）。这些 `agent-broker` 看不到。其中合并、推送、动生产线本来就要使用者逐次批准，属于红线。
- **改动内容和计划对不对得上**：`agent-broker` 只查「有没有审核收敛的计划」，查不出「合入的改动是不是计划里写的那些」。这一点靠主会话验收，以及步骤 4 让子代理把超出任务书的改动单独列出来。

### 开工前提

开工前需要使用者批准提交。`agent-broker` 要求派实现任务时主工作区干净。`mcp` 仓和 `01_shared_headers` 仓现在都有未提交的改动。按使用者的安排，等几份计划的审核全部做完后，提交清单一次列给使用者批。

### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）

| 编号 | 类别 | 来源 + 关键词 | 本计划的具体口径 | 旧代码冲突 |
|---|---|---|---|---|
| P1 | 设计 | 使用者 2026-12-13 当场定的原则 | 隔离工作区里可以不按计划改代码；检查只放在改动合入主仓的那一刻，派任务时不查 | 无 |
| P2 | 开发 | `rules/01`「出现计划没预料到的问题先回原计划，改计划重新过审核后才合入（隔离工作区里可以先试）」 | 步骤 2 是这一条的工具化；拒绝信息要指向「回原计划改计划、重新过审核」 | 无 |
| P3 | 开发 | `rules/01`「审核顺利收敛就自动往前推进」 | 收敛标准固定为 0 个 P0 且 0 个 P1；步骤 1 保存的结果是唯一判定依据 | 现有代码只存状态，无个数 |
| P4 | 开发 | `rules/02`「P0/P1 举证红线」 | 步骤 4 的两条必答项不属于 P0/P1，不要求举证，但「没有」算未收敛 | 无 |
| P5 | 设计 | `rules/03`「信任边界」、全局 `CLAUDE.md` Trust Boundary | 不为防恶意篡改加复杂度；检查是防忘记，不是防故意绕过；计划指纹只用来发现「审后又改了」，不做防伪 | 无 |
| P6 | 设计 | 全局 `CLAUDE.md` No Locks | 不新增任何锁 | 无 |
| P7 | 设计 | `mcp/wip/rule_dictionary/plan.md` S4 与 T7「无字典仓开场逐字节不变」 | 步骤 4 的补充文字加在按角色追加的固定段里，不改规则开场部分；相关测试要保持通过或显式更新预期 | 待第 2 部分核实 |
| P8 | 测试 | `rules/02`「先写 failing test 再修复」「纯函数可模拟就造输入测」 | 每个步骤先写会失败的测试再实现；拒绝与放行的每种情况各有测试 | 无 |
| P9 | 测试 | `rules/02`「禁止筛选或躲避合法输入让测试变绿」 | 双路审核一成一败、结果行缺失、计划文件不存在、改动里代码和文档混在一起等真实会出现的情况都要测 | 无 |
| P10 | 开发 | `rules/02`「Git 提交纪律」 | 提交、并入主分支先获批；提交信息不写署名行 | 无 |
| P11 | 开发 | `rules/02`「派活边界（4 类适用场景）」 | 步骤 3 的免检查类别只对应原则库列出的「机械性批量活」，不新增 | 无 |
| P12 | 开发 | `rules/01`「加兼容性前先停下问人」 | 不为上线前的旧计划做兼容通道，补审一次即可（步骤 6） | 无 |
| P13 | 设计 | `rules/01`「SSOT」 | 「哪些文件算代码」只用规则字典里那一份清单，不另写一份；目标仓没有字典时用 `01_shared_headers/rules/` 里的那份 | 现有 hook 在无字典仓里完全不分类，步骤 2 要补上 |

---

## 第 2 部分：执行技术细节

本部分放在第 1 部分原则快照之后、现有正文结束标记之前。本轮只读取证，未修改仓库、配置或数据库。测试基线和同步核对见 T0。

### 已核实的事实

| 项目 | 本轮核实结果 |
|---|---|
| 合入入口 | MCP `worktree_action` 和 CLI `apply` 都走 `BrokerService.worktree_action`，再进 `git_ops.apply_task`。MCP 的 `require_review_match` 默认关，CLI 默认开，`--no-review-check` 只改变这项。代码审核检查在合入事务内，按源任务、轮次和 patch SHA 查询，只在该源任务有审核记录时要求匹配。拒绝发生在写 apply journal 和目标工作区之前，隔离工作区的清理在合入成功之后。 [MCP](/Users/hft/Proj/mcp/src/agent_broker/mcp_server.py:119) · [CLI](/Users/hft/Proj/mcp/src/agent_broker/cli.py:596) · [服务](/Users/hft/Proj/mcp/src/agent_broker/runner.py:845) · [合入](/Users/hft/Proj/mcp/src/agent_broker/git_ops.py:315) |
| 合入基线和旧工作区 | 普通合入先比对分支和 `HEAD`，再要求目标工作区干净。未提交的同仓计划使工作区变脏，提交后则改变 `HEAD`。拒绝分支保留旧工作区和 artifact，仍受既有 GC 期限约束。实现任务在各自的 `state_dir/worktrees/<task_id>` 工作，同机新任务可按 brief 只读查看旧工作区。现有 `source_task_id` 绑定只用于审核。`worktree_action(diff)` 可看原 patch，但返回内容可能截断。 [基线](/Users/hft/Proj/mcp/src/agent_broker/git_ops.py:379) · [工作区位置](/Users/hft/Proj/mcp/src/agent_broker/runner.py:1399) · [GC](/Users/hft/Proj/mcp/src/agent_broker/runner.py:2120) · [审核绑定](/Users/hft/Proj/mcp/src/agent_broker/runner.py:698) · [查看 patch](/Users/hft/Proj/mcp/src/agent_broker/runner.py:855) |
| 文件清单 | 写任务完结时，用 `git diff --name-only <base_oid>` 和未忽略的未跟踪文件生成 `manifest.json`，其中有路径、改动前后的 hash、mode 和 symlink 信息。合入按这份 manifest 及其 `post_files` 写入。新检查应看这份实际要合入的文件清单。 [采集](/Users/hft/Proj/mcp/src/agent_broker/git_ops.py:126) · [写入](/Users/hft/Proj/mcp/src/agent_broker/git_ops.py:275) |
| 恢复和手工处理冲突 | `apply_task` 先处理已有 journal，再处理已合入的重试，然后才走普通合入。`resolve_conflict` 是单独入口，用于人工已解决冲突后更新状态和清理工作区。计划检查接在普通合入创建 journal 前，恢复仍根据已有 journal 完成。 [入口](/Users/hft/Proj/mcp/src/agent_broker/git_ops.py:315) · [恢复](/Users/hft/Proj/mcp/src/agent_broker/git_ops.py:503) · [手工处理](/Users/hft/Proj/mcp/src/agent_broker/git_ops.py:591) |
| 创建审核任务 | MCP 和 CLI 将参数交给 `BrokerService.create_task`，由 `BrokerDB.create_task` 在同一事务写 `tasks` 和首轮 `turns`。默认配置把 `review`、`plan_review`、`code_review` 都配到只读审核池，数据库仍保存原角色名。`plan_stage` 已由 `planner` 使用。现有 `reviews` 表绑定的是 patch。 [MCP](/Users/hft/Proj/mcp/src/agent_broker/mcp_server.py:36) · [CLI](/Users/hft/Proj/mcp/src/agent_broker/cli.py:559) · [服务](/Users/hft/Proj/mcp/src/agent_broker/runner.py:590) · [数据库](/Users/hft/Proj/mcp/src/agent_broker/db.py:829) · [角色配置](/Users/hft/Proj/mcp/src/agent_broker/config.py:1287) |
| 双路与续审 | `_run_dual_review_turn` 当前只把 patch 段和父轮 prompt 交给子任务，子任务保存 `parent_task_id`。父任务汇总两份结果，一成一败时普通任务状态仍可能为 `completed`。双路父轮完成会保存首选 worker 等信息，`tasks.session_id` 仍为空，所以正常 `reply_task` 后仍会进入现有双路选择。单路完成可保存会话，续审时沿用它。 [子任务提示词](/Users/hft/Proj/mcp/src/agent_broker/runner.py:1052) · [子任务建表写入](/Users/hft/Proj/mcp/src/agent_broker/db.py:1877) · [双路汇总](/Users/hft/Proj/mcp/src/agent_broker/runner.py:1135) · [分路](/Users/hft/Proj/mcp/src/agent_broker/runner.py:1342) · [双路保存](/Users/hft/Proj/mcp/src/agent_broker/db.py:1935) · [单路会话](/Users/hft/Proj/mcp/src/agent_broker/db.py:1491) |
| 回复与摘要 | Codex 拼接多条 `item.completed` 的 `agent_message` 后取前 4000 字符。MiniMax 的 mcode 路径取 `exec.completed.result.output`，空时取最后一条 `agent_message`，旧 harness 走 Claude parser。Claude 取 `result.result`。AGY 优先拼接最后一个 `agent_response` step 的片段，汇总 `result.response` 可带中间消息。各 adapter 都会截断展示摘要，`runner` 在 `:1678` 再取前 3000 字符。 [Codex 事件](/Users/hft/Proj/mcp/src/agent_broker/adapters/codex.py:342) · [Codex 拼接](/Users/hft/Proj/mcp/src/agent_broker/adapters/codex.py:384) · [mcode](/Users/hft/Proj/mcp/src/agent_broker/adapters/minimax.py:298) · [MiniMax 旧 harness](/Users/hft/Proj/mcp/src/agent_broker/adapters/minimax.py:729) · [Claude](/Users/hft/Proj/mcp/src/agent_broker/adapters/claude.py:523) · [AGY](/Users/hft/Proj/mcp/src/agent_broker/adapters/agy.py:479) · [摘要](/Users/hft/Proj/mcp/src/agent_broker/runner.py:1678) |
| 数据库和已有锁 | 新表沿用 `SCHEMA_SQL` 的 `CREATE TABLE IF NOT EXISTS`。新增列沿用 `_init_schema` 中的 `PRAGMA table_info` 和 `ALTER TABLE`。合入已有 `repo_lock` 和 SQLite `BEGIN IMMEDIATE`，配置发布已有 `config.lock`，hook 已有会话状态 `.lock`。计划工作中需要查现场库时，用 SQLite 的 `-readonly` 和只读 URI。代码里的 `BrokerDB.readonly()` 仍使用会执行 WAL pragma 的连接。 [建表及升级](/Users/hft/Proj/mcp/src/agent_broker/db.py:317) · [事务及读取](/Users/hft/Proj/mcp/src/agent_broker/db.py:374) · [合入锁](/Users/hft/Proj/mcp/src/agent_broker/git_ops.py:234) · [配置读取](/Users/hft/Proj/mcp/src/agent_broker/runner.py:418) · [hook 状态](/Users/hft/Proj/mcp/src/agent_broker/principle_hook.py:146) |
| 计划路径 | 规则读取已有 `resolve_workspace_roots`，能根据 Git 元数据找 linked worktree 的主工作区。本轮在 `.worktrees/feat-dashboard-v2` 实测，Git 返回的共同目录是主仓的 `/Users/hft/Proj/mcp/.git`。该 helper 在非 Git 目录也可能返回一个目录，所以计划路径入口仍要确认 Git 归属。 [现有 helper](/Users/hft/Proj/mcp/src/agent_broker/principles.py:166) |
| 任务书开场 | `_build_full_prompt` 先调用 `build_rules_preamble`，再追加审核举证、实现／测试交接等角色固定段。字典计划 S4、T7 的逐字节回归对应 `test_no_dictionary_or_no_role_is_byte_identical`，首轮和续轮对应 `test_runner_passes_role_on_turn1_and_reply_turn2`。 [拼装](/Users/hft/Proj/mcp/src/agent_broker/runner.py:911) · [S4、T7](/Users/hft/Proj/mcp/wip/rule_dictionary/plan.md:416) · [现有测试](/Users/hft/Proj/mcp/tests/test_rule_dict_preamble.py:115) |
| 字典与分类 | 唯一清单在字典 JSON 的 `edit_code`。`load_dictionary_for` 从入口文件标记找字典，linked worktree 可回主工作区查找，找不到返回 `None`。`classify_edit_path` 要求绝对路径且在 `RuleDict.workspace_root` 内。`load_dictionary_file` 已可明确传入 `workspace_root`，因此可以读共享字典、按目标仓路径分类。 [字典清单](/Users/hft/Proj/01_shared_headers/rules/rule_dictionary.md:270) · [直接读字典](/Users/hft/Proj/mcp/src/agent_broker/rule_dict.py:364) · [发现字典](/Users/hft/Proj/mcp/src/agent_broker/rule_dict.py:402) · [分类](/Users/hft/Proj/mcp/src/agent_broker/rule_dict.py:487) |
| 提问 hook | 运行时名单是 `rule_dict.py` 的 `BUILTIN_TRIGGERS`、`BLOCKABLE_TRIGGERS`，检查脚本对应 `BASE_TRIGGERS`、`BLOCKABLE_TRIGGERS`。现有 hook 分别读 Claude Code 的 `tool_name` 和 AGY 的 `toolCall.name`。本机调用记录确认工具名是 `AskUserQuestion` 和 `ask_question`。Claude Code 的规则字典 `PreToolUse` 没有限定 matcher。AGY 要给规则字典的 matcher 接入提问工具，真实退回需用两客户端验证。 [运行时名单](/Users/hft/Proj/mcp/src/agent_broker/rule_dict.py:50) · [检查器名单](/Users/hft/Proj/01_shared_headers/rules/rule_dict_check.py:34) · [事件解析](/Users/hft/Proj/mcp/src/agent_broker/principle_hook.py:330) · [Claude 调用记录](/Users/hft/.claude/projects/-Users-hft-Proj-tmp/68a98a89-084f-4db5-90ef-dbe264660d00.jsonl:20) · [AGY 调用记录](/Users/hft/.gemini/antigravity-cli/brain/41026254-8ebb-4a9a-a82d-7658e3ec6126/.system_generated/logs/transcript_full.jsonl:2548) · [Claude 配置](/Users/hft/.claude/settings.json:106) · [AGY 配置](/Users/hft/.gemini/config/hooks.json:83) |
| 配置与显示 | 主配置来自 `AGENT_BROKER_CONFIG` 或 `~/.config/agent-broker/config.yaml`。`load_config` 校验后把 YAML 发布到 `config_meta.raw_yaml`，遇到无效文件会回读该行。旧版校验拒绝 `defaults.safety` 的未知键。任务结果从 `turns.summary_json` 读。`dashboard` 从 `analytics.build_report` 只读打开 `state.db`，同一份数据供终端、JSON 和离线 HTML 使用。`usage-report` 是单独的用量汇总命令。 [配置路径](/Users/hft/Proj/mcp/src/agent_broker/runner.py:222) · [旧校验](/Users/hft/Proj/mcp/src/agent_broker/config.py:355) · [发布](/Users/hft/Proj/mcp/src/agent_broker/db.py:460) · [回读](/Users/hft/Proj/mcp/src/agent_broker/db.py:524) · [任务结果](/Users/hft/Proj/mcp/src/agent_broker/runner.py:826) · [页面入口](/Users/hft/Proj/mcp/src/agent_broker/cli.py:205) · [数据入口](/Users/hft/Proj/mcp/src/agent_broker/analytics.py:2381) · [旧汇总命令](/Users/hft/Proj/mcp/src/agent_broker/cli.py:519) |

### 执行顺序

| 步骤 | 仓库及交付 | 依赖 | 对应第 1 部分 |
|---|---|---|---|
| T0 | 只读取证，复跑两套基线，核对同步状态 | 开工前 | 步骤 1、5、6。P6、P8、P9、P10 |
| T1 | `mcp` 接入计划审核参数、路径、指纹和数据库记录 | T0 | 步骤 1。P3、P5、P6、P8、P9、P12 |
| T2 | `mcp` 补任务书、判审核结果、保存单双路信息 | T1 | 步骤 1、4。P3、P4、P6–P9 |
| T3 | `mcp` 检查实际合入文件、记录拒绝和机械性批量工作、接入显示和开关 | T1、T2 | 步骤 2、3、6。P1、P2、P5、P6、P8、P9、P11–P13 |
| T4 | `mcp` 识别两客户端的提问事件 | T0 | 步骤 5。P6、P8、P9 |
| T5 | `01_shared_headers` 更新检查脚本和规则字典 | T4 的触发点名称和测试定下 | 步骤 5。P8、P9、P13 |
| T6 | 主会话接收两仓成果，逐项验收回退，批准后同步和启用 | T3–T5 | 步骤 5、6。P6、P10、P12 |
| T7 | 主会话在获准的开发仓实际走一遍 | T6 及第 1 部分「开工前提」 | 步骤 7。P1、P2、P10 |
| T8 | 对照计划三问自查 | T7 | 步骤 8。P1–P13 |

#### T0 只读核对基线

- 起草时 `mcp` 实际收集到 **664 项**。全量执行在 pytest 初始化捕获输出时因只读环境没有可写临时目录而退出，未取得通过数。第 1 部分的 **663 通过、1 跳过**是上次结果。实施前在获准的隔离测试环境运行 `.venv/bin/python -B -m pytest -q -p no:cacheprovider`，记录实际通过、跳过和失败数。收集命令为 `.venv/bin/python -B -m pytest --collect-only -q -s -p no:cacheprovider`。
- 起草时字典检查脚本启动了 **61 项**，都在 `TemporaryDirectory` 的 fixture 设置阶段报错。实施前用现有测试原样复跑。验收命令为 `python3 -I -B -m unittest discover -s /Users/hft/Proj/01_shared_headers/rules/tests -q`。两次复跑都使用隔离 fixture。
- 三个仓的原则文件已同步。主会话重跑 `sync_rules.sh --check` 得到退出码 **0** 和 `OK`。本轮沙箱中的 `diff` 读取脚本的 `/dev/fd` 时返回 `Operation not permitted`，脚本因此把文件报成漂移。改用逐字节比对核实 `hft_zwy`、`websocket_pb` 的十份同步文件，规定的同步头和正文全部一致。结构检查也报告 14 个条目、3 个 `AGENTS.md` 通过。 [同步脚本](/Users/hft/Proj/01_shared_headers/rules/sync_rules.sh:56) · [主会话复跑记录](/Users/hft/Proj/mcp/wip/principle_gates/plan.md:332)

#### T1 记下审核的是哪一份计划

- 在 `mcp_server.py`、`cli.py`、`runner.py` 的建任务入口加 `plan_path` 和 `plan_part`。CLI 对应 `--plan-path`、`--plan-part {1,2}`。审核任务带路径时两项一起给。`plan_review` 缺路径直接拒绝，不受合入检查开关影响。普通审核照原接口运行，`implement`、`test` 建任务照常进行。现有 patch 审核字段继续按原方式传递。
- 在 `plan_review.py` 实现路径和指纹。相对路径从调用所指的仓根解析，审核用任务所在仓，合入用目标仓。跨仓计划给绝对路径。用计划文件所在的 Git 工作区确定归属，linked worktree 通过 Git 元数据换算成主工作区。数据库里的计划名为「主工作区绝对路径、仓内相对路径」两项。独立 Git 仓按自己的仓根识别。路径开头误写 `/`、在 Git 仓外，或副本已不存在时，给出明确原因及主仓路径的用法。没有 Git 元数据能证明属于原仓的副本，直接使用原仓那份计划的路径。
- 逐行读原始 bytes，遇到第一行与现有完整标记 `<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->` 相同的内容就结束。只为匹配该行去掉换行符，前面正文的原始 bytes 用 SHA-256。没有标记时算全文件，并记下 `has_marker=false`。记录实际送审路径和统一后的计划名，审核方读实际送审路径，合入时读主工作区里的文件。
- 在 `db.py` 新建 `plan_reviews`，每个顶层审核任务的每轮一条，保存计划名、部分、送审路径、送审指纹和标记状态、审核方式、各路结果及判定原因。任务及其首轮记录沿用建任务事务一起写。每次 `reply_task` 在排队时重算指纹，按沿用的计划名、送审路径和部分写一条新记录。用派出时生成的递增主键查最近一轮，旧轮晚结束也不能盖过新轮。待审、取消、失败的最新轮都不能给出已收敛结论。
- **先写 failing tests。** 覆盖参数从 MCP 和 CLI 传到数据库、无路径 `plan_review` 与普通审核、三种有效路径归到同一名字、跨仓、三种错误写法、缺文件、标记前后改动和没有标记。用旧库 fixture 连续初始化两次，确认旧记录保留且不会补出审核记录。验收用 `.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_plan_reviews.py tests/test_planner_role.py`。 「`plan_review` 缺计划路径就拒绝」这项检查排在现有的 worker 校验（`runner.py:658-690`）之后，`tests/test_planner_role.py:262` 那一处断言 `CONFIG_ERROR` 的用例保持原样通过。

#### T2 补上任务书，保存每一路审核的结论

- 在 `_build_full_prompt` 的实现／测试固定段追加「做了超出任务书的改动，请在回报里单独列出改了什么、为什么」。在绑定计划的审核固定段写明实际路径、审核第几部分和两条必答项。照旧保留 P0/P1 举证段，必答项独立填写。两条分别问计划是否交代同类问题会不会在别处出现、能否从根源消灭。新功能按第 1 部分允许答「不适用」。
- 双路子任务沿用 `parent_task_id`，读取父任务首轮 `plan_reviews` 里固定的实际送审路径和审核部分。单路从本轮记录读同两项。两者都在 `_build_full_prompt` 的审核固定段调用同一段拼装逻辑，得到实际路径、第几部分、两条必答项和结果行格式。子任务各自只保存本路解析结果，父任务用当前父轮的指纹与两路结果作判定。数据库继续只为顶层审核轮次建 `plan_reviews` 记录。
- 约定审核方在**最终回复中独占一行**写下结果，位置不限。`runner.py` 从 adapter 单独交出的未截断回复中逐行匹配，要求恰有一条有效结果行。缺行、重复、格式错或答案越界都给出可重审的原因。

  ```text
  PLAN_REVIEW_RESULT P0=0 P1=0 P2=1 同类问题=有 根源消灭=不适用
  ```

- 在 `adapters/base.py` 的 `ParsedTurnResult` 加可选 `final_reply_text`。在 `codex.py` 收集 `item.completed` 消息的成功分支，把最后一条有内容的 `agent_message` 单独返回。`minimax.py` 的 mcode 成功分支交出未截断的最终 `output`，为空时用已有的最后一条消息。`claude.py` 交出未截断的 `result.result`，MiniMax 旧 harness 和 Kimi 共用该 parser。`agy.py` 交出最后一个 `agent_response` step 拼出的完整文本，已有单 JSON 回复格式沿用其独立的 `response`，包含中间消息的 `result.response` 继续供旧展示逻辑使用。缺少可识别的最终回复时，本轮记为缺结果行。各 adapter 的展示摘要、原有代码审核结果和错误处理保持原样。 [Codex](/Users/hft/Proj/mcp/src/agent_broker/adapters/codex.py:342) · [MiniMax](/Users/hft/Proj/mcp/src/agent_broker/adapters/minimax.py:329) · [Claude](/Users/hft/Proj/mcp/src/agent_broker/adapters/claude.py:611) · [AGY](/Users/hft/Proj/mcp/src/agent_broker/adapters/agy.py:451) · [Kimi](/Users/hft/Proj/mcp/src/agent_broker/adapters/kimi.py:474)
- 计数必须是非负整数，答案只认「有／没有／不适用」。一路须执行成功、结果有效、P0/P1 都为 0、两问均未答「没有」。双路按实际启动的两路判定，一成一败时保留成功报告，本轮未收敛。双路父任务正常续审仍沿用现有分路，实际跑双路就按两路算。只跑一路并满足条件时可收敛，记录其实际原因：审核池自动降级、已有单路会话续审、指定模型或配置成只跑一路。在现有分支处记录原因，续审时依据实际复用的会话，避免把此前自动降级留下的 worker 标记读成使用者指定。审核结束时再读送审文件并比对指纹，文件读不到或正文变了均记为未收敛。结果与轮次状态在现有完成事务内一起保存。
- **先写 failing tests。** 覆盖双路子任务实际发出的任务书，两路都须有路径、第几部分、两条必答项和格式。用真实父任务 `reply_task` 续审，测双路两路均 `0/0` 收敛、一路 `0/0` 另一路失败或有 P1 未收敛。另测自动降级、单路父任务续审、指定模型、配置为一路，四种都断言 `0/0` 收敛且保存「单路」及正确原因。 另加一例：双路父任务第 1 轮因只剩一个模型降成单路（`runner.py:1358-1366` 会写入 `requested_worker`，完成时保存 `session_id`），`reply_task` 第 2 轮实际只跑一路；断言这一轮按单路判定、0/0 即收敛，原因记为续审沿用已有会话，不记成「指定模型」。
- **先写输出和任务书 failing tests。** 用真实事件形状造多条消息，测 Codex 中间消息里的结果行不能算数，最终消息中间或超过摘要截断点的结果行仍能读到。对应测 mcode、Claude、AGY 的最终回复和截断，AGY 再测多个 step 的汇总里只有中间消息带结果行时判为缺行。保留 P0/P1 非零、只有 P2、缺行、错格式、任一必答项答「没有」、新功能「不适用」、审中改正文、仅追加评审记录和新旧轮反序结束用例。实现／测试首轮和续轮都带补充，`explore`、`planner` 均无该句，未绑定计划的审核没有两问，规则开场逐字节一致。
- 验收用 `.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_plan_reviews.py tests/test_dual_review.py tests/test_rule_dict_preamble.py tests/test_adapter_error_classification.py tests/test_minimax_adapter.py tests/test_kimi_adapter.py`。

#### T3 在真正合入之前检查计划

- 在 `mcp_server.py`、`cli.py`、`runner.py` 的 `apply` 入口加 `plan_paths` 和 `apply_category`。CLI 用可重复的 `--plan-path` 及 `--apply-category mechanical_batch`。`mechanical_batch` 是唯一免检类别，与计划路径二选一。开关用严格布尔值 `defaults.safety.require_plan_review_on_apply`，由 `config.py`、`models.py` 和现有配置读取方式承接，缺省关闭，由 T6 正式启用。既有 `require_review_match` 仍独立生效。
- 在 `git_ops.apply_task` 的普通路径里，使用实际合入的 manifest。空 manifest 直接走旧路径。非空时先读目标仓字典。目标仓没有可用分类清单时，从可选配置 `defaults.safety.shared_rule_dictionary_path` 读取当前部署的 `01_shared_headers/rules/rule_dictionary.md`，把目标仓传作 `workspace_root`。主会话在启用时填共享源的绝对路径。两处均没有可读且有效的清单时，拒绝并说明查过的位置或共享路径未配置。`rule_dict.py` 复用现有分类规则，合入端以 manifest 的仓内路径分类，覆盖新增和删除。文档或草稿配置的改动直接走既有合入。代码文件、草稿目录里的代码和非草稿配置进入计划检查。
- 普通合入的现有事务中，确认最新轮次和 patch SHA 后，按每份计划的统一名字查第 2 部分最近一轮。先读主仓当前正文，核对标记、审核结论和指纹。每份计划都须通过。分别返回缺路径、路径无法换算、缺标记、没审过第 2 部分、未收敛、审后改过等原因及下一步。错误给出查的是哪一个 `仓根 + 仓内路径`，并列出已有审核记录的计划及所属仓。没有代码的新旧 task 结果仍按既有路径走。
- 每次被**计划检查**拒绝，在现有合入事务里只写一条 `plan_apply_rejections`，含任务、轮次、patch SHA、时间、原因和涉及计划。事务正常结束后再向调用方返回拒绝，避免把拒绝记录一起回滚。该分支在创建 apply journal、写目标工作区和清理隔离工作区前结束。相同调用再次被拒再留一条记录。通过后仍由旧流程完成合入。
- 机械性批量工作把类别记到同一条 apply journal。对所有通过的普通合入，用 manifest 的路径与目标工作区里已有审核记录的计划匹配，纯文档分支也走这一步，因而无需调用者额外传计划参数。在创建 journal 前比较计划当前正文和 artifact 中的写入后正文，记录计划名、前后指纹或删除状态。只用已生效且记录的写入结果与当前正文相符的 journal 解释变化。这样混合改动第一次按写入前的计划判定，纯文档改动直接合入，两种情况下下一次代码合入都能指出是哪次合入改了计划正文，并要求重审。只写评审记录时正文指纹不变。恢复和重复成功调用复用原 journal。
- 在 `get_result` 显示当前轮次的计划审核、合入拒绝及免检记录。`analytics.py` 按页面已有时间范围读取审核和免检记录，`dashboard.py` 在终端、JSON、离线 HTML 中单独显示单路审核及其原因和机械性批量工作，按顶层审核轮次或 journal 计一次。旧库缺表或列时，页面保持只读并照常展示旧数据。
- **先写普通合入 failing tests。** 覆盖空改动、仅文档、代码缺计划、仅审过第 1 部分、未收敛、缺标记、审后变化、计划有效、多计划有一份未过、目标仓字典优先、配置的共享字典回退、两处不可用、草稿目录的代码和配置、代码删除、新旧代码审核开关互不替代。对拒绝比较目标工作区、隔离工作区、patch 和 apply 状态，验证原样重试仍被拒且新增一条记录。
- **先写真实 Git fixture 的补审和搬运 failing tests。** 从干净目标仓派出并完成一个小代码任务，先因缺计划被拒。计划写在别的仓并补审收敛后，断言目标仓 `HEAD` 和工作区未动，原 task 带原 patch SHA 合入成功。另用同仓计划走两次拒绝，未提交时命中目标工作区不干净，提交后命中 `HEAD` 与原基线不符，原工作区和 artifact 均保留。再从新的干净基线实际建一个 `implement` 任务，brief 给所属计划、旧任务 ID、经确认仍存在的旧工作区绝对路径和要搬的文件范围。fixture worker 从旧工作区读取改动，只写自己的新工作区。新 task 带计划路径合入，核对最终文件和新 patch。现有机制是独立 worktree、任务书传路径和 `worktree_action(diff)` 辅助核对。实际任务可照计划搬运或重做，沿用原基线检查。
- **先写记录与显示 failing tests。** 测代码和计划正文一起合入，也测纯文档任务不带计划参数就能改已审核计划正文。后者合入后，fixture 按现有要求取得干净基线，再派代码任务。两个用例都断言下次拒绝指明改正文的 task 或 journal，并要求重审。另测只改标记后内容、机械性批量工作有记录、未声明类别则拒、恢复不重复记、关开关走旧路径、旧库页面。对自动降级、单路续审、指定模型和配置一路，分别断言 `get_result` 及终端、JSON、离线 HTML 显示正确原因，且每轮只计一次。验收用 `.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_worktree_and_apply.py tests/test_plan_apply.py tests/test_config_and_rules.py tests/test_dashboard.py`。

#### T4 接上两客户端的提问事件

- 在 `principle_hook.py` 识别 `AskUserQuestion` 和 `ask_question`，根据调用的 `cwd` 查字典，触发 `ask_user`。在 `rule_dict.py` 加入内建和可首次退回的名单。复用会话计数、首次退回文案及两客户端各自的响应格式。提问事件不写「改过代码」状态，字典范围沿用现有 hook 的查找规则。AGY 的 50 次只数送达规则字典 hook 的调用。
- **先写 failing tests。** 用两客户端的事件形状测第一次退回、同一会话第二次放行、满 50 次已送达调用后重新退回、不同会话、无字典、关闭和观察模式、普通工具以及提问后 Stop 行为。验收用 `.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_rule_dict.py tests/test_rule_dict_hooks.py tests/test_principles_and_hooks.py`。

#### T5 更新唯一维护点

- 在 `01_shared_headers/rules/rule_dict_check.py` 的两处名单加入 `ask_user`。在 `rules/rule_dictionary.md` 把现有 `ask_user` 条目接到这个触发点，设 `block_first="true"`，保留原角色配置。退回时显示原原则里的三项确认：同类问题能否一起处理、能否从根源解决且限制条件是否可动、现有原则是否已给出答案。
- **先写 failing tests。** 在 `rules/tests/test_rule_dict_check.py` 测 `ask_user` 可以作为内建触发点和首次退回触发点，无关触发点仍会被拒。先跑 `python3 -I -B -m unittest discover -s rules/tests -q`，再由主会话在同步后运行 `bash /Users/hft/Proj/01_shared_headers/rules/sync_rules.sh --check`。

#### 实现中发现的两处情况（2026-12-13 写回，只改第 2 部分）

- **正在使用的命令直接读 `mcp` 主工作区的源码。** `agent-broker` 命令入口用的是 `/Users/hft/Proj/mcp/.venv`，装的是可编辑安装，`import agent_broker` 读的就是 `/Users/hft/Proj/mcp/src`。所以改动一进 `mcp` 主工作区，之后每一次新起的命令（`agent-broker run`、`create-task`、`apply`）当场就是新版；已经开着的会话里的 MCP 服务进程仍是旧版，直到换会话。T6 里「先更新 CLI 入口」实际就是「把改动并入 `master`」这一个动作，没有另外的安装步骤。
- **因此 T1–T5 都在功能分支上做，不逐步合入主分支。** 两个仓各开分支 `feat/principle-gates`，工作副本在 `/Users/hft/Proj/mcp_principle_gates` 和 `/Users/hft/Proj/01_shared_headers_principle_gates`。子代理的改动合入这两个工作副本并提交在分支上；功能分支上的改动在 T6 的正式切换之前不进两个仓的主分支。`01_shared_headers` 的 `main` 没有动过；`mcp` 的 `master` 在开分支之后由别的工作前进了一个提交（`6a82d57`，只改 `ro_sandbox.py` 和它的测试，和本计划改的文件不重叠），所以并入前先把 `master` 合进功能分支，在合并后的代码上重跑一次全套测试，T6 的验收也在合并后的代码上做。T6 的验收（关开关复测旧行为、整版回退）也在功能分支的工作副本上做，测试一律用临时目录和临时库。
- **正式切换的先后**（补充下面 T6 第 4 条，不改它的顺序）：使用者批准后，先暂停发起合入；把 `mcp` 的功能分支并入 `master`（这一刻新命令生效；新开关默认关闭，合入检查不生效；审计划任务必须带计划路径这一条不受开关管，当场生效）；换掉仍开着的旧会话；再把 `01_shared_headers` 的功能分支并入 `main` 并运行同步（旧版 hook 不认识提问动作，字典先上也只是不触发、不会出错；先并 `mcp` 是为了让新 hook 先就位，这个先后不是硬约束）；改 AGY 的 hook 配置；最后发布配置打开开关。回退不是简单倒过来做，按「回退」一节的 R6：先暂停合入，按 R3 关闭检查并处理没做完的 journal；用**仍在运行的新版**发布去掉 `require_plan_review_on_apply` 和 `shared_rule_dictionary_path` 两个键的旧格式配置，核对磁盘上的配置文件和数据库里存的那一份都已是旧格式（旧版读到这两个键会报配置错误，之后每条命令都会失败）；恢复 AGY 的 hook 配置；`01_shared_headers` 退回并同步（`hft_zwy` 走 NUC 流程）；`mcp` 的 `master` 退回；最后才换掉会话（先换会话的话，新起的 MCP 服务进程加载的还是新版）。
- **`tests/test_analytics_guards.py` 的白名单。** 这个测试文件是本计划起草之后别的工作加进来的，它要求数据库的新表、新列和 `defaults.safety` 的新配置键都登记在白名单里，否则全套测试不过。T1、T3 实现时已在隔离工作区里补了名字（见文件清单），只加名字，没有改检查逻辑。

#### T6 接收、回退验收和启用

- 子代理的代码交付每步限一个仓。两仓代码验收后，主会话在本机运行现有的 `bash /Users/hft/Proj/01_shared_headers/rules/sync_rules.sh`，另跑 `--check`。写模式会更新两个兄弟仓的同步文件，并渲染三个工作区的动作目录，包含本机 `hft_zwy` 镜像。`hft_zwy` 的这批文件由使用者或主会话按现有 `nucsync` 流程传到 NUC 正本，经批准在 NUC 提交，再由使用者或主会话在本机执行 `git align`。子代理不调用 `nucsync`，也不在本机 `hft_zwy` 执行会改文件的 Git 命令。正向和回退都走同一路径。AGY 的 matcher 只加 `ask_question`，Claude Code 用现有 matcher。 [同步脚本](/Users/hft/Proj/01_shared_headers/rules/sync_rules.sh:56) · [镜像红线](/Users/hft/Proj/hft_zwy/AGENTS.md:12) · [子代理限制](/Users/hft/Proj/hft_zwy/wip/HANDOFF.md:1326)
- 先用关闭开关的配置跑 `mcp` 全套，并逐项复测旧合入的成功、拒绝、恢复、重复调用、清理和手工处理冲突。无路径 `plan_review` 的那一处现有测试改成带有效计划路径，另保留「不带路径被拒」的独立测试。再以打开开关的配置执行 T3 的新增用例。单双路、任务书和 hook 各自验收。
- 整版回退在同一份升级过的隔离测试库里实测。先用新版发布含新键的配置并产生记录，再用新版发布完全去掉本次新键的旧格式 YAML。确认磁盘文件和 `config_meta.raw_yaml` 都是旧格式，换回旧版后用这份库实际建任务、生成 artifact 并合入。核对新增表、列和已有记录保留。
- 正式切换期间，主会话先暂停用旧入口发起合入，保持检查关闭。先更新 CLI 入口和 MCP 服务，换掉仍持有旧签名的会话，确认所有使用中的入口均已加载新版。再用既有恢复和手工处理流程处理旧的 `applying`、`conflict_manual` journal。核对旧 journal 已处理、共享字典可读及新签名已生效，随后发布配置打开检查，再恢复正常合入。
- 本计划自身如果在新开关生效后作为合入依据，也按同一流程送审第 2 部分。此前的文字评审记录不导入数据库。

#### T7 实际走一遍

- 主会话在第 1 部分的开工前提满足后，分跨仓计划和同仓计划各走一个获准的小代码改动。从干净目标基线建 `implement`，建任务时都不给计划参数。首次 `apply` 应被拒，`get_result` 能读到计划检查的原因，原 patch 和隔离工作区仍在。
- **跨仓计划。** 在另一获准的 Git 仓写计划，第 2 部分放在正文标记之前。结构化审核收敛后，确认原目标分支、`HEAD` 和工作区保持原基线。用原 task、原 patch SHA 和跨仓计划的绝对路径再次 `apply`，核对改动合入。
- **同仓计划。** 在目标仓写计划并补审，未提交时用原 task 试一次，确认命中工作区不干净。计划经使用者批准提交后再试原 task，确认命中基线移动。目标仓干净后另派实现任务，任务书给计划路径、仍存在的旧工作区绝对路径、旧 task ID 和文件范围。按计划在新隔离工作区搬运或重做。验收新 patch，用新 task 带计划路径合入，确认成功后再按现有流程放弃旧任务。
- **只改计划文档。** 另选获准的干净开发工作区，确认已有计划文档在该工作区的 `HEAD` 里，且目标工作区未被前两个演练写脏。派出独立文档修改任务，合入时不传计划参数，核对直接放行。保留各次任务结果、实际文件清单及两类基线拒绝的原文。
- 在有字典的仓，用 Claude Code 和 AGY 各走一次真实提问工具调用，确认第一次显示三项要求，紧接着第二次放行。再在 `mcp` 验证同一调用沿用无字典行为。真实客户端测试由主会话执行。

#### T8 对照计划三问自查

1. **要求都做了吗？** 对照步骤 1–8 的每条验收，附实跑结果，确认两仓都先有 failing test，两客户端都验证过。
2. **有没有多做？** 对照授权与文件清单，确认派实现任务的入口照常、只增加约定的免检类别、未增加锁。
3. **实现了有没有偏差？** 用任务结果、数据库里的轮次和实际合入文件核对双路、四种单路、失败、重试及关开关的行为。一轮还有发现就按任务边界处理，查到整轮无新增问题再交付。

### 按「新旧两个版本同时正常工作」改上线方式（T9–T15）

> 下面这一节按第 1 部分「上线方式：新旧两个版本同时正常工作」写，取代本部分 T6、T7、R3、R6、文件清单和「实现中发现的两处情况」里与它冲突的句子（冲突对照表在本节内）。原文暂时保留以便对照，实现以本节为准。

本节在功能分支已实现的 T0–T6 代码上增量改造，落实第 1 部分「上线方式：新旧两个版本同时正常工作」。**硬约束**：不新增任何锁（含文件锁；沿用既有 `repo_lock`、SQLite `BEGIN IMMEDIATE`、`config.lock`、hook `.lock` 不算）；不为防恶意篡改加复杂度；数据库不加触发器、不拒绝旧进程任何写入；`config.yaml` 格式不变；不改分流与额度算法、不改 `rules.py` 规则开场；旧会话除「无审核收敛计划合入代码」和「专门声明写错且改动碰到代码」外全部行为照旧、不新增报错。

#### 已核实的事实（增量）

| 项目 | 核实结果（路径:行号） |
|---|---|
| `apply_task` 前置条件与确切先后 | 入口 `worktree_action` 仅 `action=="apply"` 进 `apply_task`（旧 [runner.py:846-883](file:///Users/hft/Proj/mcp/src/agent_broker/runner.py#L846-L883)，新 [runner.py:1006-1051](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/runner.py#L1006-L1051)）。`apply_task` 先后为（旧 [git_ops.py:315-454](file:///Users/hft/Proj/mcp/src/agent_broker/git_ops.py#L315-L454)，新 [git_ops.py:322-468](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/git_ops.py#L322-L468)）：(0) 新版 `:336` 过早调用 `validate_apply_plan_args`（T13 后移）；(1) `get_task_and_turn` 查任务和最新轮（旧 `:325`/新 `:337`）；(2) Step 1 查同仓未决 `applying`/`conflict_manual` journal，本任务 `applying` 进恢复（旧 `:330-359`/新 `:342-371`）；(3) Step 2 `apply_status in ('applied','resolved_applied')` 走幂等或报 `PATCH_MISMATCH`（旧 `:362-377`/新 `:374-389`）；(4) Step 3 查分支与 `HEAD`、工作区干净、`manifest.json` 存在并读出（旧 `:380-397`/新 `:392-409`）；(5) Step 4 事务内依次查 `apply_status in BLOCKED_TASK_APPLY_STATUSES`（含 `discarded`/`resolved_aborted`，[models.py:123-132](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/models.py#L123-L132)）、最新轮 `status=="completed"`、`patch_sha256==target_sha`、重查同仓未决 journal、若 `require_review_match=True`（MCP 默认 `False`，旧 [mcp_server.py:123](file:///Users/hft/Proj/mcp/src/agent_broker/mcp_server.py#L123)/新 [mcp_server.py:132](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/mcp_server.py#L132)）且 `reviews` 有该源任务记录则查无 `pending` 且最新 `review_seq` 为 `approved`（旧 `:402-454`/新 `:416-468`）。之后才到新版计划检查（新 `:470-536`）。 |
| hook 参数解析、早退与异常 | Claude 读 `tool_name`（匹配 `^mcp__agent[-_]broker__worktree_action$`）与 `tool_input` dict（[principle_hook.py:63,364-385](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/principle_hook.py#L364-L385)）；AGY 读 `toolCall.name=="call_mcp_tool"` 及 `_coerce_args` 解码后的 `ServerName=="agent-broker"`、`ToolName`、`Arguments`（[principle_hook.py:272-306,330-361](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/principle_hook.py#L272-L361)），现有 `_maybe_json_value` 只解带引号字符串和 `{...}`，不解 `"true"`/`"false"`/`[...]`；`hooks.json:86` matcher 亦含直接 `worktree_action`。`rd_mode=="legacy"` 在 [principle_hook.py:723-725](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/principle_hook.py#L723-L725) 早退；异常在 `:733-734` 吞成放行；两客户端拒绝 JSON 在 `:591-601`。客户端超时均为 5 秒（[settings.json:111](file:///Users/hft/.claude/settings.json#L111)、[hooks.json:91](file:///Users/hft/.gemini/config/hooks.json#L91)）。快路径零重导入与延迟测试在 [test_rule_dict_hooks.py:682-708](file:///Users/hft/Proj/mcp_principle_gates/tests/test_rule_dict_hooks.py#L682-L708)。 |
| `_run_turn_impl`、结算与双路子任务 | `_run_turn_impl` 在 [runner.py:1534](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/runner.py#L1534) 开头即取 `task, turn`（早于 `:1586` 双路分叉）。双路子任务拼任务书（[runner.py:1085](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/runner.py#L1085)）和结算（[runner.py:2000](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/runner.py#L2000)）均写死 `get_plan_review(parent_tid, 1)`，且 `:1088,1453,2001,2022` 只判 `pr is not None` 不判 `status=='pending'`，而 [db.py:536](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/db.py#L536) 仅更新 `status='pending'` 行。`claim_dual_review_turn` 校验 `parent.latest_turn_id==turn_id`（[db.py:2151](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/db.py#L2151)）且父轮运行中禁止 `reply_task`（[db.py:1114](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/db.py#L1114)），故子任务执行期间父 `latest_turn_id` 恒等于本次父轮次。新版 `reply_task` 在 [runner.py:821-834](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/runner.py#L821-L834)、[db.py:1075-1089](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/db.py#L1075-L1089) 排队时即读盘算指纹。 |
| 最近一次审核查询 | `get_latest_plan_review_for_plan`（[db.py:1197-1210](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/db.py#L1197-L1210)）和 `evaluate_plans_for_apply`（[plan_review.py:893-905](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/plan_review.py#L893-L905)）只查 `plan_reviews`，未核对 `turns` 中同任务更新的取消/失败/未跑轮次。 |
| 两个旧配置键出现位置 | 源码：[config.py:361,367-381](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/config.py#L361-L381)、[models.py:198-199](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/models.py#L198-L199)、[runner.py:1032-1041](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/runner.py#L1032-L1041)、[git_ops.py:330,473,478-479](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/git_ops.py#L473-L479)、[rule_dict.py:520](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/rule_dict.py#L520)。测试：[test_analytics_guards.py:57-58](file:///Users/hft/Proj/mcp_principle_gates/tests/test_analytics_guards.py#L57-L58)、[test_config_and_rules.py:240-268](file:///Users/hft/Proj/mcp_principle_gates/tests/test_config_and_rules.py#L240-L268)、[test_worktree_and_apply.py:247](file:///Users/hft/Proj/mcp_principle_gates/tests/test_worktree_and_apply.py#L247)、[test_plan_apply.py:156-179](file:///Users/hft/Proj/mcp_principle_gates/tests/test_plan_apply.py#L156-L179) 等、[test_plan_gate_rollback.py:68,189-198,348-410](file:///Users/hft/Proj/mcp_principle_gates/tests/test_plan_gate_rollback.py#L189-L198)。 |
| `plan_review` 无路径拒绝与子代理防递归 | 拒绝在 [runner.py:722-733](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/runner.py#L722-L733)（文档 [mcp_server.py:82](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/mcp_server.py#L82)、CLI 帮助 [cli.py:369](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/cli.py#L369)）；测试在 [test_plan_reviews.py:188-204](file:///Users/hft/Proj/mcp_principle_gates/tests/test_plan_reviews.py#L188-L204) 与 [test_planner_role.py:753-763](file:///Users/hft/Proj/mcp_principle_gates/tests/test_planner_role.py#L753-L763)。[cli.py:323-328](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/cli.py#L323-L328) 在 `AGENT_BROKER_WORKER=1` 时禁止调 CLI 主入口。 |
| 统计、展示与改计划归因 | [analytics.py:3970-4028](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/analytics.py#L3970-L4028) 按 `apply_journals.apply_category='mechanical_batch'` 统计（`:676-679` 另查 `status='applied'`）；[dashboard.py:581-636,1243-1305](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/dashboard.py#L581-L636) 渲染；[runner.py:992-1003](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/runner.py#L992-L1003) 构造 `get_result.apply_exemption`；[plan_review.py:694-737](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/plan_review.py#L694-L737) `find_matching_plan_body_edit_journal` 只查 `apply_journals.plan_body_edits_json`。 |
| 白名单与回退测试现状 | [test_analytics_guards.py](file:///Users/hft/Proj/mcp_principle_gates/tests/test_analytics_guards.py) 三份白名单：`_ALLOWED_KEYS_SNAPSHOT["defaults.safety"]`（`:55-59`）、`_APPROVED_NEW_COLUMNS`（`:80-84`）、`_APPROVED_NEW_TABLES`（`:85-94`）。[test_plan_gate_rollback.py:136-542](file:///Users/hft/Proj/mcp_principle_gates/tests/test_plan_gate_rollback.py#L136-L542) 现测两配置键发布、旧版报未知键、改回旧 YAML 后旧版恢复。 |
| 本机会话记录、hook 状态与规则字典 | `~/.claude/settings.json` 修改时间 `2026-12-11 04:49:04`，`~/.gemini/config/hooks.json` 修改时间 `2026-12-11 05:03:39`；`~/.cache/agent-broker-hooks/rule_dict_mode` 为 `enforce`，`state.json` 存 7 天 TTL 的 `sha256(session_id)[:16]` 计数（无存活标记，[principle_hook.py:48,68-96,156](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/principle_hook.py#L68-L96)），`observe.jsonl` 仅 `observe` 模式写。Claude 会话元数据在 `~/.claude/sessions/<pid>.json`（含 `pid`/`sessionId`/`procStart`/`cwd`/`tmux`，本机有 `71593.json` `procStart` 为 `Dec 6 20:27:03` 且不在 `state.json`）；AGY 会话 UUID 在 `~/.gemini/antigravity-cli/brain/<uuid>` 与 `conversations/<uuid>.db`（`state.json` 中 12/12 `agy_*` 均可精确反查）。`01_shared_headers_principle_gates/rules/rule_dictionary.md` 中 `dispatch` 1336 B（余 712 B，`block_first="true"`）、`review` 1275 B（`roles="review,code_review,plan_review"`，由 [rules.py:145](file:///Users/hft/Proj/mcp_principle_gates/src/agent_broker/rules.py#L145) 注入审稿子代理）；上限 `ENTRY_MAX=2048`（[rule_dict_check.py:12,42](file:///Users/hft/Proj/01_shared_headers_principle_gates/rules/rule_dict_check.py#L12-L42)）。 |

#### 执行顺序（T9–T15）

调整说明：`mcp` 侧保持 T9–T14 六步；`01_shared_headers` 规则字典提示按「每步只动一仓」单拆为 T15（仅依赖 T10 敲定前缀）。

| 步骤 | 仓库及交付 | 依赖 | 对应第 1 部分「上线方式」 |
|---|---|---|---|
| T9 | `mcp` 开关与共享字典路径搬到库表，撤两配置键，加 `plan-gate` 子命令，同步改写 `test_plan_gate_rollback.py` 保持全套为绿 | T0–T6 | 第 6、7、10 条 |
| T10 | `mcp` 实现声明解析与三来源优先级（任务书固定行、备注键值、正式参数） | T9 | 第 3、4 条 |
| T11 | `mcp` 审计划绑定与续审统一挪到开跑前、仅 `pending` 注入和结算、双路按父任务实际轮次取、撤无路径拒绝、最近审核按实际轮次算 | T10 | 第 4、5、9 条 |
| T12 | `mcp` 合入检查进 `principle_hook.py`（纯 stdlib 快路径、单调总截止裁剪、只读预判、AGY 布尔/列表解码、记录与异常策略） | T9–T11 | 第 1、2、3、8、10 条 |
| T13 | `mcp` 新版合入进程同步三来源与检查顺序，`analytics`/`dashboard`/`get_result`/归因补读 hook 记录 | T10–T12 | 第 1、3、8、9 条 |
| T14 | `mcp` 新旧两版同库全矩阵验收 + 读锁/写锁两类并发测试 + 完善 `test_plan_gate_rollback.py` | T13 | 动作表、三轮评审触发链、回退 |
| T15 | `01_shared_headers` 在 `rule_dictionary.md` 的 `dispatch` 条目补固定行写法提示 | T10 | 第 3、4 条（让会话派任务被退回时看到写法） |

#### T9 开关与共享字典路径搬到库表，撤配置键

- **改/加/撤**：在 `db.py` `SCHEMA_SQL` 新增 `runtime_flags(key TEXT PRIMARY KEY, value TEXT, updated_at REAL NOT NULL)` 和 `plan_apply_hook_checks(id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, turn_id INTEGER NOT NULL, repo_root TEXT NOT NULL, patch_sha256 TEXT NOT NULL, apply_category TEXT, plan_paths_json TEXT, plan_body_edits_json TEXT, created_at REAL NOT NULL)`（索引 `(task_id, turn_id, patch_sha256, id DESC)`），不加触发器。新增 `BrokerDB.get_plan_gate_settings()`/`set_plan_gate_settings(...)` 及纯只读函数 `read_plan_gate_settings_readonly(db_path, busy_timeout_ms=800)`（缺库或缺表返回 `(False, None)`）。在 `cli.py` 新增 `agent-broker plan-gate {status,enable,disable} [--shared-dict PATH] [--state-dir DIR]`（拆出独立处理函数 `_cmd_plan_gate(ns)`，不调 `load_config()`）：`enable` 先初始化 `BrokerDB` 并核对四张新表及 `apply_journals` 三列就位，校验 `--shared-dict` 可读且含有效 `edit_code` 分类后再置 `'1'`；`disable` 置 `'0'`；`status` 只读不建表。撤掉 `config.py:361,367-381`、`models.py:198-199` 两键；`runner.py:1031-1044` 改读 `self.db.get_plan_gate_settings()`；改 `git_ops.py:478-479`、`rule_dict.py:520` 文案；更新 `test_analytics_guards.py`（`defaults.safety` 恢复仅 `extra_forbidden_models`，`_APPROVED_NEW_TABLES` 补两新表）、`test_config_and_rules.py`、`test_worktree_and_apply.py`、`test_plan_apply.py`，并**在本步先按无新配置键的新做法改写 `test_plan_gate_rollback.py`**（旧格式 YAML + 库内开关开/关 + 旧版全工具零报错与合入），确保 T9–T13 中间每步全套测试均为绿。
- **先写会失败的测试**：在 `tests/test_plan_gate_settings.py`（直接调 `_cmd_plan_gate(ns)` 兼容 `AGENT_BROKER_WORKER=1`）和改写后的 `test_plan_gate_rollback.py` 覆盖：旧库 `status` 只读返回关且不建表；`enable` 先完成升级再开并存共享字典路径；无效 `--shared-dict` 拒绝打开；`disable` 置 `'0'` 保留路径与历史记录；`defaults.safety` 含旧两键被 `parse_and_validate_config` 拒绝；`worktree_action("apply")` 随库内开关生效；升级后旧版同库 `load_config`/`create_task`/`apply` 正常。
- **验收命令**：`.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_plan_gate_settings.py tests/test_analytics_guards.py tests/test_config_and_rules.py tests/test_worktree_and_apply.py tests/test_plan_apply.py tests/test_plan_gate_rollback.py`

#### T10 声明解析与三来源优先级

- **写法与规矩**（放进 `plan_review.py`，供 `runner.py`、`git_ops.py`、`principle_hook.py` 共用）：
  - **任务书固定行**：排除围栏代码块（`^ {0,3}(`{3,}|~{3,})`，同 `rule_dict_check.py:79-94`）和 `>` 引用行后，只认独占一行、行首最多 3 空格、以 `计划路径：` 或 `计划路径:` 开头的路径行（多份计划写多行），以及审计划的 `审核部分：1` / `审核部分：2`（兼容半角冒号）；正文顺带提路径不算。
  - **备注键值**（`worktree_action` 的 `note`）：排除代码块和 `>` 引用后，只认独立 token `plan=<路径>`（含空格用 `plan="<路径>"`，可重复）和 `category=<值>`（仅认 `mechanical_batch`）；自由文本备注不算声明。
  - **三来源先后（不合并）**：正式参数（`plan_paths` 或 `apply_category` 非空）> 备注（含 `plan=` 或 `category=` 前缀）> 任务书固定行（从 `latest_turn_id` 往 `1` 取最近一轮含 `计划路径：` 的轮次；只看这一轮，不往前翻）。
  - **写错判定**：命中的最高优先级来源出现空值、未闭合引号、未知 `category`、计划与 `category` 混写，即返回 `malformed_plan_declaration`（写明来源、错因、正确写法），绝不回退低优先级或更早轮次；多份计划中任一份写错或路径空，整次判错不跳过。审计划任务书多份计划、缺 `审核部分：`、有部分缺路径、部分非 `1`/`2`、路径无法换算均判声明写错。
- **先写会失败的测试**：`tests/test_plan_declarations.py` 覆盖：中英文冒号单/多计划；代码块与 `>` 引用忽略；正文路径与自由文本备注忽略；`note` 带空格引号与多 `plan=`；**多份计划一份有效一份写错（如 `note="plan=a.md plan="` 或两行 `计划路径：` 其一为空）整次判错不跳过**；三来源先后不合并；高优先级写错不回退低优先级；多轮实现任务取最近一轮声明、最近一轮写错不回退更早轮次；审计划缺部分/多计划/非法部分报错明确。
- **验收命令**：`.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_plan_declarations.py`

#### T11 审计划绑定挪到开跑前与按实际轮次判定

- **改/加/撤**：
  - 撤掉 `runner.py:722-733` 对 `role=="plan_review"` 缺路径的拒绝；同步更新 `mcp_server.py:82` 和 `cli.py:369`（去掉 `required for role=plan_review`）。正式参数仍要求 `plan_path` 与 `plan_part` 成对提供。
  - **统一续审绑定到开跑前**：`runner.py:821-842` 和 `db.py:1075-1089` 的 `reply_task` 不再提前读盘算指纹或插入 `plan_reviews` 行（彻底消除「计划文件已删时 `reply_task` 排队当场报错」；未开跑前若取消或未跑，已由下方按 `turns` 判最近轮次覆盖）。
  - 在 `_run_turn_impl`（`runner.py:1534` 后、`:1586` 双路分叉前），仅对顶层审核任务（`not task.get("parent_task_id") and task["role"] in PLAN_REVIEW_ROLES`）调 `ensure_plan_review_before_run`：本轮已有 `plan_reviews` 行则保留；否则解析 `turn["prompt"]` 固定行——(a) 合法单计划则算此刻指纹建 `status='pending'` 行；(b) 有声明前缀但写错/多计划/路径无效：若无历史绑定则照常跑并在完结时写 `summary_obj["plan_review"]={"status":"invalid_declaration","converged":False,"reason":<原因>}` 与 `summary_obj["plan_review_notice"]=<原因>`；若 `turn_id > 1` 且该任务已有历史 `plan_reviews`，插入 `status='invalid_declaration', converged=0, reason=<原因>` 行（沿用上轮计划名和部分，使上轮收敛失效）；(c) 无声明前缀且有历史 `plan_reviews`（续审）则重算 `submitted_path` 指纹插 `status='pending'` 行，文件读不到时插 `status='plan_file_missing', converged=0, reason=<原因>` 行且不报错中断。
  - **仅 `status == 'pending'` 才注入和结算**：`_build_plan_review_section`（`runner.py:1080-1090`）、双路结算（`:1452-1503`）、子任务结算（`:1999-2019`）和单路结算（`:2021-2052`）全部先校验 `pr["status"] == "pending"`。双路子任务在 `:1085` 和 `:2000` 改为按父任务 `latest_turn_id` 读 `get_plan_review(parent_tid, parent_latest_turn_id)`。对 `pr["status"] in ("invalid_declaration", "plan_file_missing")`：跳过任务书必答段注入、跳过子任务 `plan_review_lane` 解析和 `evaluate_plan_review_round`，完结时直接往 `summary_obj["plan_review"]` 写入 `{"status": pr["status"], "converged": False, "reason": pr["reason"], ...}` 与 `summary_obj["plan_review_notice"] = pr["reason"]`，保证新旧会话看到的都是「未收敛」和真实原因。
  - `get_latest_plan_review_for_plan`（`db.py:1197`）与 `evaluate_plans_for_apply`（`plan_review.py:893`）改按实际轮次判定：取最新 `plan_reviews` 行 `latest_pr` 后，查所有曾绑定该 `(plan_repo_root, plan_rel_path, plan_part)` 的任务在 `turns` 里是否存在「`turn_id > 该任务最大绑定轮次` 且 `NOT EXISTS` 对应 `plan_reviews` 行 且 `created_at >= latest_pr.created_at`」的轮次（排队/取消/失败/运行中）；若存在，该轮次为最近一轮且非收敛。
- **先写会失败的测试**：更新 `test_planner_role.py:753-763`、`test_plan_reviews.py:188-193`（无路径 `plan_review` 正常建任务）及 `test_plan_reviews.py:502-571`（`reply_task` 不提前建行、删文件后 `reply_task` 仍可排队且该排队轮使上轮收敛失效、开跑后才重算指纹或写 `plan_file_missing`）；新增用例：旧会话固定行开跑后建行收敛；首轮声明写错完结 `summary["plan_review"]["converged"] is False` 且带原因；**续审声明写错（含审核方模拟输出 `PLAN_REVIEW_RESULT P0=0 P1=0`）时任务书不注入计划段、单路与双路完结的 `summary["plan_review"]["converged"]` 均为 `False` 且带写错原因、库行保持 `invalid_declaration`**；续审时计划文件已删完结 `summary["plan_review"]["converged"] is False` 且带 `plan_file_missing`；续审后开跑前取消/失败/排队判未收敛，新开晚于它的任务收敛后放行；双路第 2 轮首次固定行声明两子任务均拿到任务书并按双路收敛。
- **验收命令**：`.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_plan_reviews.py tests/test_dual_review.py tests/test_planner_role.py`

#### T12 合入检查进 hook

- **实现位置与快路径**：在 `plan_review.py` 新增共享函数 `evaluate_apply_plan_gate(...)` 与只读预判 `precheck_apply_for_hook(...)`。在 `principle_hook.py` 的 `handle_hook`（`:721` 之后、**:723 `rd_mode == "legacy"` 之前**）先用**纯标准库**判定是否为 MCP `worktree_action(action="apply")`（Claude 匹配 `_CLAUDE_WORKTREE_ACTION_RE`；AGY 兼容 `call_mcp_tool` `agent-broker`/`worktree_action` 与直接 `worktree_action`；解 `worktree_action` 参数时把 AGY 字符串化的 `"true"`/`"false"` 解为布尔值、`"[...]"` 解为列表、`"null"` 解为 `None`，`require_review_match` 缺省按 MCP 默认值 `False`）。非合入调用不导入 `sqlite3`/`plan_review`/`rule_dict`，保持 [test_rule_dict_hooks.py:682](file:///Users/hft/Proj/mcp_principle_gates/tests/test_rule_dict_hooks.py#L682) 延迟与零重导入测试通过。未传 `state_dir` 时用纯标准库读 `AGENT_BROKER_STATE_DIR` 或 `~/.local/state/agent-broker`（与 `runner.py:245-249` 一致）。
- **单调总截止时间与逐段预算（核对最坏情况 < 5.0s）**：
  - `handle_hook` 入口即记录 `deadline = time.monotonic() + 3.5`（留 1.5s 给进程冷启 ~0.3–0.5s、规则字典与客户端 5.0s 上限余量）；定义 `rem() = deadline - time.monotonic()`。
  - **读库开关与只读预判**：若 `rem() <= 0.1` 直接 fail-open；以只读 URI `file:<db>?mode=ro` 打开，`read_s = min(0.8, rem())`（`timeout=read_s`、`PRAGMA busy_timeout=int(read_s*1000)`）。缺库/缺 `runtime_flags` 表/开关为关则直接走后续规则字典逻辑。
  - **只读预判（严格照 `git_ops.py` 顺序）**：任务/最新轮存在 → Step 1 同仓无未决 `applying`/`conflict_manual` → Step 2 非 `applied`/`resolved_applied` → Step 3 分支与 `HEAD`（合用 1 次 `git rev-parse HEAD --abbrev-ref HEAD`：第 1 行是 40 位的提交号，第 2 行是分支名；参数顺序不能反，反过来两行都是分支名，预判会一直以为 `HEAD` 变了、检查永远不触发）和工作区干净（1 次 `git status --porcelain --untracked-files=normal`），每次 `git` 均用 `timeout=min(0.8, rem())`（`rem() <= 0.1` 或超时则 fail-open）→ `manifest.json` 存在 → Step 4 非 `BLOCKED_TASK_APPLY_STATUSES`、最新轮 `completed`、`patch_sha256` 一致、`require_review_match=True` 且 `reviews` 有记录时无 `pending` 且最新为 `approved`。任一条不满足即不插手、零库写入。
  - **共享检查与写记录**：调 `evaluate_apply_plan_gate`。
    - **判拒绝**：重算 `r = rem()`；**若 `r <= 0.15`，直接跳过写 `plan_apply_rejections` 立刻返回拒绝**；否则在独立 `try/except` 中用 `write_s = min(0.4, r - 0.1)` 写 `plan_apply_rejections`，**写入失败也仍然返回拒绝**（AGY `{"decision":"deny","reason":...}`，Claude `permissionDecision:"deny"`），不标 `edited`。
    - **判放行**：计算 `plan_body_edits`（纯文档也算），若 `rem() > 0.15` 在独立 `try/except` 中用 `write_s = min(0.4, rem() - 0.1)` 写 `plan_apply_hook_checks`，再走既有规则字典流程。
  - **最坏耗时核对**：冷启（≤ 0.5s）+ `handle_hook` 全程受同一 `deadline = t0 + 3.5s` 约束（最后一次写库最多用到 `deadline - 0.1s` 且超时即跳过）≤ **4.0s < 5.0s**（至少留 1.0s 余量，不会被客户端强杀成放行）。得出拒绝结论前的意外异常沿用外层 fail-open；不受 `rule_dict_mode` 影响，目标仓无字典也查。
- **先写会失败的测试**：`tests/test_plan_gate_hook.py` 覆盖：Claude/AGY payload、AGY 字符串化 `"false"`/`"true"`/`'["wip/p.md"]'` 解码与拒绝 JSON；`rd_mode="legacy"` 与无字典仓仍拦截；开关关/缺表放行；全部前置条件逐条不满足时放行且零拒绝记录（含 `require_review_match=True` 无审核记录继续查、有未过审核放行）；有代码无计划拒且记 `plan_apply_rejections`；**多份计划一份收敛一份写错/路径无效整次拒绝**；备注/任务书固定行/纯文档含改计划正文放行并记 `plan_apply_hook_checks`；已判拒但写记录抛锁错或 `remaining <= 0.15s` 仍立刻返回拒绝；读阶段遇锁在预算内 fail-open；非合入调用零重导入（复跑 `test_rule_dict_hooks.py:682`）。
- **验收命令**：`.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_plan_gate_hook.py tests/test_rule_dict_hooks.py`

- **记下客户端进程，供上线核对用**：**只在做合入检查的那一种 hook 里记**，也就是两个客户端的 `PreToolUse` 入口（`agy-pre-tool`、`claude-pre-tool`）的 `_pre_tool`，并且只写进 `rd:<engine>:<hash16>`（或 `rdobs:<engine>:<hash16>`）条目的 `client_pids` 和 `client_pids_at` 两个字段。旧的周期提醒那一套 hook（AGY 的 `PreInvocation`、Claude Code 的 `PostToolUse`，写的是 `agy_*`、`claude_*` 条目，走 `update_counter`）不记、不改，`rd_mode` 是 `legacy` 时提前返回的那条路也不记、不建文件。原因：一个只挂了周期提醒、没挂 `PreToolUse` 的旧会话，合入检查对它不起作用，不能让它留下的记录被当成「hook 在起作用」。做法：用一次 `LC_ALL=C ps -axo pid=,ppid=,lstart=` 找出自己往上最多 6 层的祖先进程号和启动时间；`client_pids_at` 不到一天的不重查、不重写；`ps` 失败时也写 `client_pids_at`（`client_pids` 为空），免得每次调用都重跑 `ps`。这一步放在所有判断之后、只在还有剩余时间时做，出任何错都忽略，不影响 hook 的放行或拒绝结果，单独给 0.3 秒上限。沿用 `state.json` 现有的写法，不新增锁。测试：假的进程表下能记到父进程和祖父进程；一天内不重记；`ps` 失败时 hook 的输出不变且留下空记录；周期提醒那一套和 `legacy` 路径下 `state.json` 的内容与现在逐字段相同（`tests/test_rule_dict_hooks.py` 里整份比较和断言不建文件的现有用例照旧通过）。

#### T13 新版合入进程与统计/归因同步

- **改/加**：`runner.py:1034` 传 `note=note` 给 `apply_task`（CLI `apply` 加可选 `--note`）；`git_ops.py` 撤 `:336` 提前校验，在 Step 4 前置条件全部通过且 `require_plan_review` 为开时调用共享 `evaluate_apply_plan_gate`（纯文档即使带错声明也放行；有代码且声明写错写 `plan_apply_rejections` 并抛 `PLAN_REVIEW_REQUIRED`）；通过后照旧把三列写入 `apply_journals`。更新 `analytics.py:3970-4028`、`runner.py:992-1003`、`plan_review.py:694-737`：一律以 `apply_journals` 中 `status IN ('applied','resolved_applied')` 为准，仅当其对应列为 `NULL` 且 `plan_apply_hook_checks` 表存在时，按 `(task_id, turn_id, patch_sha256)` 补读最新一条 hook 记录。更新 `test_plan_apply.py:689-703,1070-1075` 预期。
- **先写会失败的测试**：`test_plan_apply.py` 与 `test_dashboard.py` 覆盖：新版认三来源与 hook 同规矩；写错声明纯文档放行、代码拒且留记录；旧进程 `apply_journals` 新列为 `NULL` 配 hook 记录时 `analytics`/`dashboard`/`get_result` 计 1 次免检、归因指出改计划正文的旧进程任务；hook 放行后无生效 journal 计 0 次且不误归因；新会话 hook + 新进程各查一次仍只计 1 次。
- **验收命令**：`.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_plan_apply.py tests/test_dashboard.py`

#### T14 新旧两版同库验收与并发/回退测试

- **做法**：在隔离临时库上用子进程分别加载 `OLD_SRC=/Users/hft/Proj/mcp/src` 与 `NEW_SRC` 直调 Python 接口（因环境带 `AGENT_BROKER_WORKER=1`，不调 CLI 入口），完善 `tests/test_plan_gate_rollback.py` 并新增 `tests/test_plan_gate_compat.py`，覆盖：
  1. 第 1 部分动作表每一行（旧会话与新会话全部 7 行）。
  2. 评审记录全部具体触发链：续审后开跑前取消；双路续审首次声明；`require_review_match=True` 且代码审核未过（hook 放行、旧进程报 `review_not_approved`）；声明写错不回退（代码拒、纯文档放行）；**多份计划一份收敛一份写错/无效整次拒**；hook 放行后旧进程被原检查拒绝（不多算）；新会话 hook 与新版进程各查一次（不算两次）。
  3. **拆成两类真实触发的数据库占用测试**：(a) **读阶段等不到**——独立隔离库切 `PRAGMA journal_mode=DELETE` 后由另一连接持 `BEGIN EXCLUSIVE`，调 hook 验证读阶段真实触发 `SQLITE_BUSY` 并在预算内 fail-open 放行（实测耗时 < 3.0s < 5.0s）；(b) **写记录阶段等不到**——正常 WAL 库由另一连接持 `BEGIN IMMEDIATE`，调 hook 验证只读预判与检查正常完成、判拒后写 `plan_apply_rejections` 真实遇锁但**仍然返回拒绝**（耗时 < 3.0s），以及判放行后写 `plan_apply_hook_checks` 遇锁仍正常放行。
  4. 关开关后新旧进程均恢复原样，配置始终旧格式，新增表/列与历史记录保留。
- **先写会失败的测试**：上述全矩阵用例先落测试确认缺项失败再修绿。
- **验收命令**：`.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_plan_gate_rollback.py tests/test_plan_gate_compat.py` 及全套 `.venv/bin/python -B -m pytest -q -p no:cacheprovider`。

#### T15 `01_shared_headers` 规则字典补充写法提示

- **对应与做法**：对应第 1 部分第 3、4 条，让会话派任务被规则字典首次退回时直接看到任务书固定行与备注的写法。仅在 `/Users/hft/Proj/01_shared_headers_principle_gates/rules/rule_dictionary.md` 的 `dispatch` 条目末尾追加一行非加粗提示（约 170 B，总长约 1510 B ≤ 2048 B）：写明 `计划路径：<路径>`、`审核部分：1` / `2`、`plan=<路径>`、`category=mechanical_batch`。不改 `review` 条目（避免注入审稿子代理开场）。
- **先写会失败的测试**：`rules/tests/test_rule_dict_check.py` 校验 `dispatch` 含 `计划路径：` 提示、总字节 ≤ 2048 且全字典 `check` 通过。
- **验收命令**：`python3 -I -B -m unittest discover -s /Users/hft/Proj/01_shared_headers_principle_gates/rules/tests -q`（并入后由主会话跑 `sync_rules.sh --check`）。

#### 原第 2 部分冲突句修订对照（按当前行号，供主会话更新原文）

| 原文位置 | 原文冲突点 | 应改为 |
|---|---|---|
| [plan.md:239,242-243](file:///Users/hft/Proj/mcp_principle_gates/wip/principle_gates/plan.md#L239-L243)（T1） | `plan_review` 缺路径拒绝；`reply_task` 排队重算指纹建行；测试测无路径被拒 | 撤无路径拒绝；续审绑定统一挪到开跑前；测试改测无路径正常建任务 |
| [plan.md:248](file:///Users/hft/Proj/mcp_principle_gates/wip/principle_gates/plan.md#L248)（T2） | 双路子任务「读取父任务首轮 `plan_reviews`」 | 改按父任务 `latest_turn_id` 读且仅 `status=='pending'` 才注入与结算 |
| [plan.md:263-264](file:///Users/hft/Proj/mcp_principle_gates/wip/principle_gates/plan.md#L263-L264)（T3） | 开关与共享字典路径放 `defaults.safety` 配置键 | 改存库表 `runtime_flags`，由 `agent-broker plan-gate` 管理，`config.yaml` 不新增键 |
| [plan.md:285](file:///Users/hft/Proj/mcp_principle_gates/wip/principle_gates/plan.md#L285)（发现情况） | 旧 MCP 进程「直到换会话」 | 补明不换会话，合入检查进 hook、审计划绑定进 `agent-broker run` |
| [plan.md:287](file:///Users/hft/Proj/mcp_principle_gates/wip/principle_gates/plan.md#L287)（发现情况） | 审计划必带路径生效、换旧会话、发配置开开关、回退改 YAML 再换会话 | 改为撤无路径拒绝、不换会话、核对活会话 hook、用 `plan-gate enable/disable` |
| [plan.md:288](file:///Users/hft/Proj/mcp_principle_gates/wip/principle_gates/plan.md#L288)（发现情况） | `defaults.safety` 新配置键进白名单 | 撤两配置键，白名单改为 `runtime_flags` 与 `plan_apply_hook_checks` 两表 |
| [plan.md:293-295](file:///Users/hft/Proj/mcp_principle_gates/wip/principle_gates/plan.md#L293-L295)（T6） | 关开关配置跑测试、改无路径用例、发新旧 YAML 测回退、换会话再开开关 | 改为按 T9/T14 双版本验收；上线不换会话不改配置，走 `plan-gate enable` |
| [plan.md:300-303](file:///Users/hft/Proj/mcp_principle_gates/wip/principle_gates/plan.md#L300-L303)（T7） | 仅按新版 `plan_paths` 与 `get_result` 走查 | 补入真实开着的旧会话走查（hook 拒、`note`/任务书固定行放行、固定行审计划与续审） |
| 本部分「R3」 | 「把 `require_plan_review_on_apply` 设为 `false`，确认配置已生效」 | 改为执行 `agent-broker plan-gate disable` 并用 `plan-gate status` 确认 |
| 本部分「R6」 | 「用新版发布旧格式配置去掉两键……换回旧 CLI、MCP 服务和会话」 | 改为先 `plan-gate disable` 并处理未决 journal；无需改配置或换会话，退代码直接退仓同步 |
| 本部分「不由子代理做」 | 「发布配置、切换 CLI 和 MCP 服务或会话」 | 改为「执行 `plan-gate enable/disable`、核对活会话 hook 状态」（无发布配置、无换会话） |
| 本部分「需使用者批准」 | 「启用配置」 | 改为「`plan-gate` 开关启用、声明写法及有未挂 hook 会话时的决定」 |
| 本部分「文件清单」 | 列两配置键、`test_planner_role.py` 改无路径用例、主会话改 broker 配置 | 新增补 5 个测试文件；修改撤两配置键与 `test_planner_role` 改动，白名单改两新表；主会话去掉改 broker 配置、改为跑 `plan-gate enable/disable` |

#### 上线步骤与回退步骤（主会话清单）

**上线顺序**：
1. 把 `mcp` `master` 合进 `feat/principle-gates`，重跑 `mcp` 与 `01_shared_headers` 全套测试。
2. 获使用者批准后，先将 `mcp` 功能分支并入 `master`（库内开关默认关闭，新旧会话合入行为不变）。并入后主会话马上单独跑一次 `agent-broker plan-gate disable`（开关本来就是关的），让数据库的升级由这一条命令独自完成，再跑 `agent-broker plan-gate status` 确认；原因见文末「T9–T13 实现记录」里并发初始化那个偶发失败。
3. 获使用者批准后，将 `01_shared_headers` 功能分支并入 `main`，本机跑 `bash /Users/hft/Proj/01_shared_headers/rules/sync_rules.sh` 与 `--check`（`hft_zwy` 走 `nucsync` → NUC 获准提交 → 本机 `git align`）。
4. 修改 `~/.gemini/config/hooks.json:86` 的 `rule-dictionary` `PreToolUse` matcher 加入 `ask_question`（先记下修改前时间 `2026-12-11 05:03:39`；Claude Code 无 matcher 不动）。
5. **核对每个开着会话的 hook 都在起作用**（由主会话做；能逐个对应才算通过，按个数和时间对上不算）：
   - 依据是 T12 让 hook 留下的进程记录：hook 每次被调用时，把自己往上的祖先进程号（到客户端进程为止，最多取 6 层）和各自的启动时间记进 `state.json` 里这个会话的条目（字段 `client_pids`，条目已有且不到一天的不重记）。hook 是客户端起的子进程，它的祖先里一定有那个客户端进程；`agent-broker-mcp` 也是同一个客户端进程起的。所以「某个开着的会话的 hook 在起作用」就等于「这个会话的 `agent-broker-mcp` 的父进程号，连同启动时间，出现在某条 `rd:` 或 `rdobs:` 条目的 `client_pids` 里，且 `client_pids_at` 在 `mcp` 并入主分支之后」。只认这两类条目：它们是做合入检查的那种 hook 写的；`agy_*`、`claude_*` 条目是周期提醒写的，不算数。这样两种客户端都能逐个对应，不需要知道会话号。
   - 做法：`mcp` 并入主分支后等各会话照常使用一段时间；主会话运行 `LC_ALL=C ps -axo pid=,ppid=,lstart=,command=` 列出全部活着的 `agent-broker-mcp` 及其父进程，逐个到 `state.json` 的 `client_pids` 里找（进程号和启动时间都要对上，防进程号被重用）。
   - **通过标准**：每一个活着的 `agent-broker-mcp` 的父进程都找到了并入之后的 hook 记录。
   - **还没找到的**分两种：并入之后这个会话还没有调用过任何工具（它在闲着，闲着的会话也做不了合入）——等它下一次用工具后再查，或请使用者在那个会话里随便说一句让它动一下；用过工具却仍然没有记录——说明这个会话的 hook 没在起作用。只要还有一个没找到，就不打开开关，把进程号、启动时间和属于哪种客户端报给使用者决定。
   - `claude bg-spare` 这类不是会话的后台进程：它如果带着 `agent-broker-mcp` 子进程，同样按上面的标准算；确认它不是会话、不会发起合入的依据要写明（例如它没有会话记录文件、没有对应的终端），拿不准就报给使用者。
   - 先核对 `~/.cache/agent-broker-hooks/rule_dict_mode` 存在且不是关闭状态；合入检查本身不看这个模式，但 hook 脚本要被客户端调用到才行。
6. 确认无未决 `applying`/`conflict_manual` journal 后执行：`agent-broker plan-gate enable --shared-dict /Users/hft/Proj/01_shared_headers/rules/rule_dictionary.md`，并跑 `agent-broker plan-gate status` 核对开启。
7. 真实会话验收（不关旧会话）：旧会话走「无计划代码合入被 hook 拒 → 任务书固定行审计划与续审收敛 → 备注 `plan=` 合入放行」「备注 `category=mechanical_batch` 合入并在 `dashboard` 计 1 次」「纯文档直接合入」；新会话走正式参数合入；有字典仓两客户端各测一次提问工具首次退回与第二次放行。

**主会话 2026-12-13 已做过一次核对（只读，供上线第 5 步参考，上线当时要重做）**：`ps` 列出 11 个 `agent-broker-mcp` 进程，属于 10 个父进程——7 个 AGY 会话（其中 5 个在 hook 配置改动的 12 月 11 日之前就开着：11 月 30 日 3 个、12 月 2 日 1 个、12 月 7 日 1 个）和 3 个 Claude Code 进程。`~/.cache/agent-broker-hooks/state.json` 的 `sessions` 里，最近 36 小时内有 `rd:agy:*` 触发记录的 AGY 会话正好 7 个，其中 4 个在 12 月 11、12 日还留有 `rdobs:agy:*` 记录，说明 11 月底开的 AGY 会话在配置改动之后也在跑新配置的 hook（AGY 不用重开就读到了新的 hook 配置）。3 个 Claude Code 进程里，两个会话（`~/.claude/sessions/<pid>.json` 的 `sessionId` 取 `sha256` 前 16 位）都有当天的 `rd:claude:*` 记录；第三个是 12 月 7 日起的 `claude bg-spare` 后台备用进程，没有任何 hook 记录，是不是一个真的会话未核实，上线时要先弄清。AGY 进程用 `lsof` 找不到会话号，只能按个数和时间对上，不能逐个对应。

**回退步骤**：
- 紧急关闭：`agent-broker plan-gate disable` + `agent-broker plan-gate status` 核对关闭，新旧会话合入立刻恢复原样，不改配置文件、不换会话。
- 整版退回代码（若需）：先 `plan-gate disable` 并处理未决 journal → 恢复 `~/.gemini/config/hooks.json` 原 matcher → 退回 `01_shared_headers` 并同步（`hft_zwy` 走 NUC 流程）→ 退回 `mcp` `master`；库内新表/列和历史记录保留。

#### 需要使用者批准的事项 / 不由子代理做的事

- **需要使用者批准**：第 1 部分开工前提及后续正式提交、两仓并入主分支、共享规则同步与 `hft_zwy` 送 NUC 提交；新拒绝条件、声明固定写法、`plan-gate` 开关启用及（第 5 步发现未挂 hook 会话时的）处置决定。
- **不由子代理做的事**：更新 `plan.md` 与冲突句、组织评审、正式提交/合并/推送、修改 `~/.gemini/config/hooks.json`、运行 `sync_rules.sh` 写模式与 `nucsync`/`git align`、用 `ps` 核对线上活会话 hook 状态、执行 `plan-gate enable/disable` 及真实会话验收。

### 回退

| 步骤 | 做法及验证 |
|---|---|
| R0 | 基线取证没有写入。若全量测试或同步基线有意外差异，保留退出码和失败片段，上报主会话。 |
| R1 | 回退计划审核入口时，与仍要读取它的 T2、T3 调用一并退回，整版顺序见 R6。新增 SQLite 表、列和历史记录保留。按 T6 用升级过的同一份测试库验证旧版建任务和合入。 |
| R2 | 任务书补充可单独退回角色固定段。若撤掉计划审核结果行或解析，先关闭合入检查，避免要求一份后续无法产生的审核结果。用原有开场 golden 测试和普通审核测试验证。 |
| R3 | 把 `require_plan_review_on_apply` 设为 `false`，确认配置已生效，再跑 T6 的旧合入验收。已有 apply journal 继续按旧恢复方式收尾。`get_result`、`analytics.py`、`dashboard.py` 的新增展示只读已有记录，关开关后仍显示旧记录，旧数据照常读取。 |
| R4 | 单独回退提问时，撤下 `ask_user` 条目的触发设置，恢复 AGY 原 matcher，由主会话在本机同步并运行 `--check`。`hft_zwy` 按 T6 走 NUC 正本、获准提交及本机 `git align`。验证其他触发点继续工作，两客户端提问照常。 |
| R5 | 如需退回整版字典检查器，先恢复原字典触发设置，再恢复原检查脚本。由主会话沿用 R4 的同步和 NUC 流程，运行 `--check`。 |
| R6 | 整版回退时主会话暂停合入，先按 R3 关闭检查并处理未完成的 journal。用**仍在运行的新版**发布旧格式配置，从磁盘 YAML 和 `config_meta.raw_yaml` 的生效配置中去掉 `require_plan_review_on_apply`、`shared_rule_dictionary_path`。核对两处都能由旧版解析后，再换回旧 CLI、MCP 服务和会话，验证旧签名、建任务和合入。 |
| R7–R8 | 实走任务的待处理工作区按既有 `worktree_action` 收尾。已合入的验收改动按原批准范围处理，最后重做三问。 |

### 不由子代理做的事

- 主会话把本节放进计划、组织评审、决定既有未提交内容如何处理，执行获准的提交、合并或推送。
- 主会话或使用者发布配置、切换 CLI 和 MCP 服务或会话、修改 AGY hook 配置。主会话执行本机三仓同步。`hft_zwy` 的 NUC 正本传送、获准提交和本机 `git align` 由使用者或主会话执行。主会话实际走 T7 并验收。
- 实施中碰到计划没预料到的情况，子代理只上报。涉及第 1 部分的决定带回原计划，按相应流程处理。

### 需要使用者批准的事项

- 第 1 部分开工前提里的提交清单，以及后续每次正式提交、并入主分支或推送。
- 对外行为变动逐项确认，包括审核和合入接口、新拒绝条件、机械性批量工作免检、启用配置和两客户端提问首次退回。
- 批准共享规则同步涉及的具体文件、`hft_zwy` 送往 NUC 正本的改动和提交。AGY 本机配置及服务切换由主会话按已批准的范围执行。

### 文件清单

| 类别 | 文件 |
|---|---|
| 新增 | `mcp/src/agent_broker/plan_review.py`、`mcp/tests/test_plan_reviews.py`、`mcp/tests/test_plan_apply.py`。 |
| 修改 | `mcp/src/agent_broker/{mcp_server,cli,runner,db,git_ops,config,models,analytics,dashboard,rule_dict,principle_hook}.py` 及 `adapters/{base,codex,minimax,claude,agy}.py`。在对应现有测试文件中加用例，补 adapter、续审、配置和显示回归。`tests/test_planner_role.py` 里无路径 `plan_review` 的那一处改成带有效计划路径。`tests/test_analytics_guards.py` 的三份白名单里补入本计划新增的表（`plan_reviews`、`plan_apply_rejections`）、`apply_journals` 的三个新列（`apply_category`、`plan_paths_json`、`plan_body_edits_json`）和 `defaults.safety` 的两个新配置键（`require_plan_review_on_apply`、`shared_rule_dictionary_path`），只加名字，不改那个文件的检查逻辑。 |
| 修改 | `01_shared_headers/rules/rule_dict_check.py`、`rules/rule_dictionary.md`、`rules/tests/test_rule_dict_check.py`。两兄弟仓的 `rules/rule_dictionary.md` 由同步产生，三个工作区的 `AGENTS.md` 动作目录由脚本按现有方式渲染。 |
| 主会话处理 | `mcp/wip/principle_gates/plan.md`、实际使用的 `agent-broker` 配置、`~/.gemini/config/hooks.json`。 |
| 明确不动 | 分流与额度算法、规则开场生成 `rules.py`、现有 patch 审核的数据及判定、三个仓的原则正文、`sync_rules.sh`、Claude Code hook 配置、独立的 `usage-report` 命令。 |

<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->

## 评审记录

状态：第 1 部分按使用者 2026-12-13 给的原则重写后已审核收敛；之后按现有原则补了几处没写清的地方（见评审记录最后几张表，待使用者过目）。第 2 部分第 3 轮审核收敛。实现前需要使用者批准提交。

上一版（派任务时按任务角色检查）的收敛趋势：四轮分别是 0 个 P0 / 7、3、3、2 个 P1（审核池当时只有 MiniMax-M4 可用，四轮都是单路）。四轮没有收敛，问题都集中在同一件事上：实现任务这个角色被用来做很多种不改代码的事（合并推送、只改计划文档、只读检查），每一轮都翻出新的一种需要单独写例外。主会话停审并报告使用者，使用者给出上面的原则后改为在合入时按改动的文件检查。

上一版审核中已经核实、这一版继续沿用的结论：

- 审核计划的任务怎么认：只认派任务时给的计划路径；只有 `plan_review` 角色强制带路径（近三周有 63 个审核任务既不审计划也不审代码改动）。
- 单路降级时单路 0/0 记为收敛并标明单路（`rules/02` 已允许降级单路并明示）。
- 指纹在派出审核任务时记、保存结果时再比；正文与非正文用一行固定标记分，不靠标题（现有计划的评审记录标题有四种写法）。
- 提问工具的 hook 只在有规则字典的三个仓生效；要同时改规则字典并同步。
- 测试任务不做计划检查：近三周 119 个测试任务只有 1 个改过被测代码且已还原。

本版评审记录从下面开始。

重写版第 1 轮（新审核方，单路 MiniMax-M4）：0 个 P0 / 3 个 P1 / 5 个 P2。审核方把近三周全部 126 次合入按改到的文件分了类，除下面几条外都走得通；上一版要单独写例外的那几类（只改计划文档、合并推送、只读检查）这一版都不需要例外。

| 问题 | 分级 | 接受或拒绝 | 应对或理由 |
|---|---|---|---|
| 「哪些文件算代码」的清单在没有规则字典的仓里取不到，126 次合入里有 79 次是这种仓 | P1 | 接受 | 步骤 2 写明检查对所有仓生效：目标仓没有字典就用 `01_shared_headers/rules/` 里的那份，两处都读不到就拒绝并说明；加验收 |
| 同一份计划有多种路径写法，记和查会对不上 | P1 | 接受 | 步骤 1 写明一份计划只有一个名字（主仓根目录加仓内相对路径），各种写法先换算；拒绝信息写出查的是哪个名字、有记录的有哪些 |
| 提问动作不在「可以退回一次」的名单里，名单写死在两个仓的两处 | P1 | 接受 | 步骤 5 写明两处一起改，分两个任务 |
| 拒绝信息没说查的是哪份计划的第 2 部分 | P2 | 接受 | 并入上面第二条 |
| 合入的改动自己改了计划正文，之后指纹对不上 | P2 | 接受 | 步骤 2 写明：下一次合入被拒并单独说明，改过的计划重新送审 |
| 被拒不留记录、没有重试的验收 | P2 | 接受 | 步骤 2 加记录和验收 |
| 管不到的地方漏了手工解决冲突后标记已合入 | P2 | 接受 | 已补 |
| 步骤 7 没写依赖开工前提 | P2 | 接受 | 已补 |

「现状」一节按审核方核对的结果更正了：代码审核检查的默认值分 MCP 和命令行两种；清单在字典文件里而不是 hook 里；`wip/` 下的代码文件仍算代码；实现任务个数改成约数；补了合入记录的分类数字。

重写版第 2 轮（同一审核方，单路）：0 个 P0 / 0 个 P1 / 4 个 P2，收敛。第 1 轮的 3 个 P1 逐条确认已解决。

| 问题 | 分级 | 接受或拒绝 | 应对或理由 |
|---|---|---|---|
| 换用 `01_shared_headers` 的清单时没写按哪个仓算路径 | P2 | 接受 | 步骤 2 写明仍按目标仓算 |
| 拒绝信息里「有记录的计划」按目标仓列，但计划常在别的仓 | P2 | 接受 | 改成按计划的名字列并写明所属的仓 |
| 三种真实写法换算不出来；「主仓」指什么没写明 | P2 | 接受 | 步骤 1 写明主仓是计划文件自己所在的 git 仓，并列出三种被拒的写法和改法 |
| 现状里两个数字不准 | P2 | 接受 | 已更正；测试个数在第 2 部分第一步重新跑确认 |

起草第 2 部分时提出的三个「第 1 部分没写清」的问题，主会话按现有原则补进了第 1 部分：

| 问题 | 补在哪 | 怎么定的、依据 |
|---|---|---|
| 关掉开关后，现有测试要保持到什么程度（有一处现有测试用不带路径的 `plan_review` 建任务） | 步骤 6 | 开关只管合入检查；那一处测试改成带有效计划路径，另加被拒的测试。依据：步骤 6 原文写的回退就是「合入动作恢复到不检查计划」；P7 允许显式更新预期；P9 不准躲开真实输入 |
| 除了自动降级，其他只跑一路的审核算不算收敛（续审、指定模型、配置成一路） | 步骤 1 | 都算，记录里写明单路和原因。依据：`rules/02` 允许单路并明示；同一任务续审是平时复审的常规做法，不算的话修完问题后拿不到可用于合入的结果；P5 不防故意绕过 |
| AGY 里「最近 50 次工具调用」怎么数 | 步骤 5 | 沿用现在的数法，只把提问工具加进送给 hook 的名单。依据：不改已有触发点的行为，改动范围最小 |

第 2 部分第 1 轮（双路：Codex 0 个 P0 / 5 个 P1 / 2 个 P2；MiniMax-M4 0 个 P0 / 3 个 P1 / 5 个 P2），没有收敛。两路去重后 7 个 P1：

| 问题 | 谁提的 | 接受或拒绝 | 应对或理由 |
|---|---|---|---|
| 计划写在目标仓时，被拒后补了计划，原任务也合不进去（工作区不干净，或主仓已变） | 两路都提 | 接受 | 属于第 1 部分没写清：步骤 2 补上两种情况怎么合入，不放松现有检查；第 2 部分补真实 git 仓的测试，步骤 7 的实际走一遍两种都走 |
| 双路审核的两个子任务拿不到计划路径和必答项，报告里不会有结果行 | MiniMax | 接受 | 第 2 部分修订 |
| 在双路审核任务里续审，现有代码仍跑双路，不是单路 | Codex | 接受 | 属于第 1 部分写错了事实：步骤 1 改成以实际跑了几路为准，不改现有分路规则；第 2 部分补测试 |
| Codex 的输出是多条消息拼起来再截断的，按首行取结果行会取错或被截掉 | Codex | 接受 | 第 2 部分修订：从最终那条消息里取 |
| 上线和整版回退的先后顺序会出问题（先开开关再换会话；旧版本读不了带新配置项的配置） | Codex | 接受 | 第 2 部分修订顺序 |
| 同步脚本会直接写 `hft_zwy` 的本机镜像，传到 NUC 正本的步骤没写 | Codex | 接受 | 第 2 部分写明由主会话或使用者用现有流程传到 NUC；子代理不调 `nucsync` |
| 续审、指定模型、配置成一路这三种单路没有测试 | 两路都提 | 接受 | 第 2 部分补测试和显示 |

两路对「三个仓的原则文件现在是否同步」说法不一：主会话重新跑了 `sync_rules.sh --check`，结果是已同步（退出码 0）。第 2 部分里「两仓各有 5 份漂移」是过时的，修订时更正。P2 一并交修订处理。

第 2 部分审核带出来、主会话按现有原则补进第 1 部分的两处：

| 补在哪 | 怎么定的、依据 |
|---|---|
| 步骤 2：收敛后怎么合入 | 计划在别的仓时原任务直接再合入；计划在目标仓时另派实现任务把改动照计划搬过来。依据：不为这份计划放松 `agent-broker` 现有的安全检查，也不新造「让旧任务跟上主仓」的功能（改动范围最小）；主仓变过就要重派，本来就是现在的做法 |
| 步骤 1：续审算几路 | 以实际跑了几路为准。依据：原来写的「续审是单路」和代码不符；不改现有分路规则 |

第 2 部分已按上表修订（整节替换），修订时没有提出需要回第 1 部分的问题。

第 2 部分第 2 轮（新审核方；本应双路，Codex 一路中途用完额度没有交出结论，实际只有 MiniMax-M4 一路）：1 个 P0 / 1 个 P1 / 3 个 P2。上一轮 7 个 P1 逐条确认已解决；四条真实路径（正常流程、先试后补计划、审后又改、有问题后续审）走查，除下面的 P1 外都不卡。

| 问题 | 分级 | 接受或拒绝 | 应对或理由 |
|---|---|---|---|
| 正文里残留上一版第 2 部分的大段副本，两套说法互相矛盾 | P0 | 接受 | 这是主会话替换第 2 部分时出的错：第 2 部分正文里引用了标记行的文字，替换脚本把它当成了真正的标记行，只换掉了前半截。残留的旧段已删，现在正文里只有一套 T 步，标记行只有一处独占一行 |
| 双路父任务第 1 轮降成单路后，续审实际只跑一路，步骤 1 写的「仍跑双路」不对 | P1 | 接受 | 步骤 1 改成两种情况分开写，一律以实际跑了几路为准；T2 补一例测试 |
| 共享字典的位置，步骤 2 和 T3 说法不同 | P2 | 接受 | 步骤 2 补「位置由配置给出」 |
| 不带路径的 `plan_review` 现有测试其实有两处 | P2 | 接受 | 步骤 6 和 T1 写明新检查排在 worker 校验之后，第二处不受影响 |
| 「提问不算改过代码」是第 1 部分没写的决定 | P2 | 接受 | 步骤 5 补上这一句 |

第 2 部分第 3 轮（新审核方；Codex 额度未恢复，单路 MiniMax-M4）：0 个 P0 / 0 个 P1 / 4 个 P2，收敛。上一轮的 P0、P1 确认已解决；四条真实路径（含三种续审）走查都不卡；没有新增锁，没有引入第 1 部分没写的决定。

| 问题 | 分级 | 接受或拒绝 | 应对或理由 |
|---|---|---|---|
| 步骤 1 写「四种」，实际列了五种 | P2 | 接受 | 不写个数 |
| 计划在目标仓时，原任务再合入看到的是「工作区不干净」，看不到「审后改过」 | P2 | 接受 | 步骤 2 写明这个先后顺序是预期的 |
| 送审的是工作副本里那一份、和主仓不一样时，会被判成「审后改过」，拒绝信息会误导 | P2 | 接受 | 步骤 1 写明拒绝信息要写出指纹取自哪一份，送审前先统一 |
| 事实表里五处行号偏了（内容无误） | P2 | 接受 | 不逐个改：T0 本来就要按当时的代码重新核一遍行号，以 T0 实测为准 |

实现中补写第 2 部分一节后的审核（双路：MiniMax-M4 0/0/3，Neon 0/1/1；合并去重后 1 个 P1、2 个 P2）。两路都核实：命令入口直接读主工作区源码；新开关默认关闭；审计划任务必须带路径不受开关管；从并入 `master` 到打开开关之间，新旧版本混用不会当场出错（增量升级只加表和可空列，旧版按列名读写）；白名单只加了名字且与实现一一对应；改动都在文件清单内、没有碰「明确不动」的东西、没有新增锁；合入检查排在现有基线和干净检查之后，被拒时不建 journal、不写目标工作区、不清理隔离工作区；建 `implement`、`test` 任务没有计划检查。

| 问题 | 来源 | 分级 | 接受或拒绝 | 应对或理由 |
|---|---|---|---|---|
| 「回退按相反顺序」照字面做会出错：配置里留着新键时旧版每条命令都报配置错误；先换会话再退代码会让新会话仍加载新版 | 两路 | P1 | 接受 | 改成按 R6 的明确顺序 |
| 「必须先并 `mcp`」的理由不成立，旧版遇到新触发点只是不触发 | 两路 | P2 | 接受 | 改措辞，写明不是硬约束 |
| `mcp` 的 `master` 已前进一个提交，「主分支不变」不成立；合并后的组合没一起跑过全套 | MiniMax | P2 | 接受 | 改成现状；并入前先把 `master` 合进功能分支并重跑全套 |

上面那一节修改后的复审（双路：MiniMax-M4 0/0/3，Neon 0/0/0），收敛。两路都确认：回退顺序照着做走得通；把 `master` 合进功能分支的合并提交 `097a6bc` 只带进了 `ro_sandbox.py` 和它的测试，功能分支上的实现文件逐字节没变；合并后的代码全套 744 通过、1 跳过。3 个 P2 都是文字订正（去重后的个数、`6a82d57` 还改了一个测试文件、回退顺序里补上「按 R3 关闭检查并处理没做完的 journal」），已改。

第 1 部分「上线方式：新旧两个版本同时正常工作」一节的审核第 1 轮（双路：Codex 0/2/6，Neon 0/3/4；合并去重后 5 个 P1）。两路都逐行对着新旧代码核了动作表，确认：两个客户端现有的 hook 配置都会在合入前触发；开关存库后旧进程的全部动作不报错；这台机器上 hook 不会经常超时（冷启 0.3–0.5 秒，数据库事务都很短）。

| 问题 | 来源 | 分级 | 接受或拒绝 | 应对或理由 |
|---|---|---|---|---|
| 续审一轮后在开跑前取消，合入检查会越过它认上一轮的收敛 | Codex | P1 | 接受 | 第 4 条：最近一次审核按任务实际轮次算 |
| 双路审核第一次在续审那一轮才写明计划，两路都取不到 | 两路 | P1 | 接受 | 第 4 条：两路按父任务实际的这一轮取 |
| hook 的记录如果单独计数，失败的合入多算、新会话的合入算两次 | Neon | P1 | 接受 | 第 8 条：只以合入记录表为准，hook 记录只做补充 |
| hook 的预先判断漏了原流程的几种拒绝情况，会盖掉原来的报错并留下假的拒绝记录 | 两路 | P1 | 接受 | 第 2 条：照原流程的全部前置条件、相同顺序过一遍 |
| 固定行和备注没有边界、先后和多份计划的规矩 | 两路 | P1 | 部分接受 | 第 3 条补了三条规矩。写错时「开跑前直接报错」不采纳：按使用者原则不新增报错，改为当作没有声明并写明原因 |
| 动作表漏了列任务、看改动、取消任务和几种重复、恢复情况 | 两路 | P2 | 接受 | 已补进表 |
| 合入检查要独立于规则字典的模式；没挂 hook 的旧会话怎么办 | 两路 | P2 | 接受 | 第 2 条、上线顺序 |
| 谁来给数据库加表；hook 写记录出错不能变成放行 | 两路 | P2 | 接受 | 新增第 10 条 |
| 旧会话其实看得到审核结论 | 两路 | P2 | 接受 | 第 9 条改准 |
| 现有数据判断不了上线后的超时率 | Codex | P2 | 接受 | 留到第 2 部分：打开开关前在隔离库里测数据库被占着时的情况 |

「上线方式」一节审核第 2 轮（双路：Neon 0/1/2，Codex 0/1/1）。上一轮 5 个 P1 中 4 个两路都确认已解决；剩 2 个 P1（各一路提出，另一路列为 P2 或未提）。

| 问题 | 来源 | 分级 | 接受或拒绝 | 应对或理由 |
|---|---|---|---|---|
| 合入时声明写错「当作没有声明」，会退回去用优先级更低的写法里的旧计划，把没审过的代码放进主仓；多份计划时跳过写错的那份同理 | Neon（Codex 列为 P2） | P1 | 接受 | 第 3 条：合入时写错不往后找，碰到代码就整次拒绝；续审写错不让上一轮收敛接着算数 |
| hook 的预先判断还漏了「调用方要求先过代码审核」这一条，顺序也和原流程不一致，会盖掉原来的 `review_not_approved` | Codex（Neon 列为 P2） | P1 | 接受 | 第 2 条：补全并按原流程的顺序；第 2 部分以原流程代码逐条对照 |
| 审核任务声明写错仍跑完一轮，白花一轮额度 | Neon | P2 | 接受现状 | 不新增报错，接受这个代价，已写明 |
| 实现任务续轮没重写固定行时用哪一轮 | Codex | P2 | 接受 | 取最近一次写了声明的那一轮 |

「上线方式」一节审核第 3 轮（双路：Codex 0/0/1，Neon 0/0/1），收敛。三轮的 P1 个数是 5、2、0，都没有 P0。两路都确认上一轮 2 个 P1 已解决，没有和使用者三条原则冲突的地方。2 个 P2 是措辞（前置条件摘要的先后写准；续轮写错不往更早轮次找），已改。接下来按这一节改第 2 部分。

第 2 部分 T9–T15 审核第 1 轮（单路 Neon，另一路未返回报告）：0 个 P0 / 3 个 P1 / 4 个 P2。事实表抽查属实；评审记录里的 9 个触发过程逐个对照过。

| 问题 | 分级 | 接受或拒绝 | 应对或理由 |
|---|---|---|---|
| 续审声明写错后，任务书注入和结算仍只判有没有记录，旧会话会在结果里看到假的收敛；`reply_task` 排队时读不到计划文件会当场报错 | P1 | 接受 | T11：只在待审状态时注入和结算；写错时结果写明不算收敛和原因；绑定统一挪到开跑前 |
| hook 各段时限相加超过客户端 5 秒，已判拒绝后写记录遇到库被占会变成放行；原测试触发不了读等待 | P1 | 接受 | T12：进来就定总截止时间，各段按剩余时间裁剪，判拒后时间不够就不写记录直接拒；T14 拆成两种能真正触发的测法（读等待的测法按起草方核实的 SQLite 行为改，不照审核方原建议） |
| 只看 hook 运行记录核对不了每个开着的会话 | P1 | 接受 | 上线第 5 步改成从活着的进程出发逐个对应；主会话已实际核对一次，结果写在该步后面 |
| 冲突句对照表行号有误、漏 5 处 | P2 | 接受 | 已更正补全 |
| 缺「多份计划一份有效一份写错整次拒绝」的用例 | P2 | 接受 | T10、T12、T14 各补一例 |
| T12 几处细节没写明（AGY 字符串参数、快速判断只用标准库、默认状态目录） | P2 | 接受 | 已写明 |
| T15 是不是多做；T9 之后回退测试会暂时失败；帮助语 | P2 | 接受 | T15 保留并写明对应第 1 部分第 3、4 条（让会话知道固定行的写法）；回退测试在 T9 里一并改；帮助语在 T11 改 |

第 2 部分 T9–T15 审核第 2 轮（单路 Neon）：0 个 P0 / 2 个 P1 / 1 个 P2。上一轮 3 个 P1 中两个确认已解决；审核方确认 T14 两种占库的测法是对的。

| 问题 | 分级 | 接受或拒绝 | 应对或理由 |
|---|---|---|---|
| 修订时把取提交号和分支名合成一条 `git` 命令，参数顺序写反，实际两行都是分支名；照做的话 hook 永远以为 `HEAD` 变了，检查一次都不触发 | P1 | 接受 | 改成正确的参数顺序并写明原因 |
| 上线核对仍把已经证实行不通的 `lsof` 写成主办法；按个数和时间对上不能算通过 | P1 | 接受 | 换办法：T12 让 hook 记下自己的祖先进程号，上线时拿每个活着的 `agent-broker-mcp` 的父进程号去对，两种客户端都能逐个对应；对不上的不打开开关、报使用者 |
| 冲突句对照表里的行号又漂了 | P2 | 接受 | 改成只写小节名 |

第 2 部分 T9–T15 审核第 3 轮（单路 Neon）：0 个 P0 / 1 个 P1 / 1 个 P2。上一轮 2 个 P1 都确认已解决。三轮的 P1 个数是 3、2、1。

| 问题 | 分级 | 接受或拒绝 | 应对或理由 |
|---|---|---|---|
| 记客户端进程号没有限定在做合入检查的那种 hook 里：只挂了周期提醒、没挂 `PreToolUse` 的旧会话也会留下记录，被误判成 hook 在起作用；还会破坏现有的几个测试 | P1 | 接受 | T12 和上线第 5 步：只在 `PreToolUse` 入口记，只写、只查 `rd:`、`rdobs:` 条目 |
| `ps` 的输出格式受语言环境影响；`ps` 失败时会每次重跑；一处残留的 `lsof` | P2 | 接受 | 加 `LC_ALL=C`；失败也记时间；残留已删 |

连续三轮没有收敛，按「连续 3 轮没过先停下对照方向」做了一次对照：三轮里第 1 部分的做法没有被质疑，T9–T14 的主体（开关存库、声明解析、开跑前绑定、hook 里的检查、统计、验收）第 1 轮之后没有再出 P1；第 2、3 轮的 P1 都出在同一件事上——上线时怎么确认每个开着的会话的 hook 在起作用——以及修订时新带进来的一处笔误。这件事的办法换过三次（看记录的个数、`lsof` 取会话号、hook 记祖先进程号），现在的办法两种客户端都能逐个对应，对不上时是不打开开关（往安全的方向失败）。方向不用改，再审一轮；这一轮还不收敛就停下交使用者决定。

第 2 部分 T9–T15 审核第 4 轮（单路 Neon；四轮都只有这一路返回报告）：0 个 P0 / 0 个 P1 / 1 个 P2，收敛。四轮的 P1 个数是 3、2、1、0。剩下的 P2（一处残留的 `lsof`）已删。

### T9–T13 实现记录（2026-12-13）

| 步 | 提交 | 主会话环境全套测试 | 超出本步小节的改动 |
|---|---|---|---|
| T9 | `71bae7d` | 753 通过、1 跳过 | 无 |
| T10 | `b99452d` | 789 通过、1 跳过 | 无 |
| T11 | `9fb8549` | 795 通过、1 跳过（连跑 4 次；之前有 1 次没留下名字的偶发失败） | 无 |
| T12 | `1af844e` | 806 通过、1 跳过（连跑 2 次） | 无 |
| T13 | 见下一个提交 | 810 通过、1 跳过；另一次 809 通过、1 个偶发失败（见下） | `db.py` 加了一个只读查询 `get_latest_apply_hook_check`，`get_latest_apply_journal_for_turn` 加可选参数 `applied_only`；`cli.py` 的 `apply` 加可选 `--note`。都是为了让 `get_result` 和命令行能读到 hook 记录、传备注，属于 T13 要做的事，只是小节里没点名这几个函数 |

实现中抓到两个时过时不过的测试，都不是这份计划的改动带来的，这份计划里不修：

- `tests/test_token_status_migration.py::test_concurrent_init_on_legacy_db_never_duplicates_columns`：报错是 `sqlite3.OperationalError: database is locked`。单独连跑 25 次，主仓旧版（`master` `6a82d57`）失败 1 次，功能分支失败 2 次，两边都有。它测的是多个进程同时初始化一份旧数据库。上线时新版命令行第一次升级正在使用的数据库就是这种情形，所以上线第 2 步（`mcp` 并入 `master`）之后，主会话要马上单独跑一条会升级数据库的新版命令（`agent-broker plan-gate disable`，开关本来就是关的，不改变行为），确认升级完成，再去做后面的步骤，避免由几个会话同时碰上第一次升级；这句已加在上线第 2 步后面。根因没有查，这份计划里不修，做完后另开 issue 报给使用者。
- `tests/test_rule_dict_hooks.py::test_quiet_fast_path_latency_and_no_heavy_imports`：全套一起跑、机器忙的时候 hook 耗时的中间值偶尔超过 100 毫秒的门槛（子代理见到 113.8 毫秒），单独跑通过。T12 实测不是合入的工具调用约 53 毫秒。

### T14、T15 实现记录（2026-12-13）

- T14：新增 `tests/test_plan_gate_compat.py`（16 个用例）、`tests/test_plan_gate_rollback.py` 加 1 个用例；没有改任何实现代码。第 1 部分动作表 7 行、评审记录里举过的每个出错过程、两种占库情形、回退和没升级的旧库，各有对应测试并通过。占库实测：读阶段等不到 0.886 秒后放行；写记录阶段判拒遇锁仍拒 0.491 秒、判放行遇锁仍放行 0.476 秒。主会话环境全套连跑 2 次：827 通过、1 跳过。整个分支相对 `master` 没有新增锁和数据库触发器。
- T15：`01_shared_headers` 功能分支 `68682ac`，`rule_dictionary.md` 的 `dispatch` 条目末尾加一行所属计划的写法（改后 1611 字节，上限 2048）；97 个测试通过，字典检查通过。
- 还没做、要等使用者批准的：两个仓并入主分支、同步规则到三个仓、改 AGY 的 hook 配置、核对每个开着的会话、打开开关、T7 在真实会话里走一遍。

并发初始化那个偶发失败的根因已查清（取证任务 `t-4e7f31564f`）：只在库还不是 WAL 模式时、几个连接同时执行 `PRAGMA journal_mode=WAL;` 才会出错；正在使用的库已经是 WAL 模式，日常使用和这份计划的上线（加表、加列）都不走这条路，这份计划的改动也没有让它更糟。上线第 2 步里「并入后先单独跑一条命令完成升级」那句保留，只是多一层小心，不是必须。这个问题另开了 issue：`issues/2026-12-13-concurrent-wal-switch-database-locked.md`。
