# Agent Broker — Planner Quick Guide

Use `agent-broker` MCP to delegate subagent work across engines/accounts with real-time quota routing, git worktree isolation, and review gating.

## 计划审核：写计划、送审计划之前先看这一节

> **写计划第 1 部分，先记住这五条**
> 1. 第 1 部分只给人看。
> 2. 只有一页：原则快照之前不超过 3000 字。只数汉字、英文字母、数字，标点、空格、表格符号都不数；原则快照不算在内。
> 3. 不带技术细节：程序直接退回带行号的文件位置、代码、命令、正则（单独的文件名、不带行号的路径、名字本身不算）；其余由反方照规则判。
> 4. 把技术细节换成中文说一遍，也不行。
> 5. 审核提了意见，不准用「往第 1 部分里加细节」来回应。

**审计划第 1 部分走多路正反审核，审第 2 部分和代码评审一直是两路。** 所有计划都一样，不分新计划、老计划。

### 先看多路正反审核打开了没有

多路正反审核上线时由使用者点头打开一次。敲 `agent-broker plan-gate status`，看输出里的 `enabled` 和 `scheme`：

- `enabled` 是 `true`、`scheme` 是 `triple`：打开了，第 1 部分走多路正反审核，照下面四步做。
- 其余情况：还没打开，第 1 部分也先按两路审，做法和第 2 部分一样。计划文件仍照第一步的固定写法写，打开以后才认得出第 1 部分改没改过。

打开那一刻已经在走的计划：以前审过的结果照认；**启用前已经在做的旧计划（尚未走过 `triple` 审第 1 部分的）照旧放行，不倒回去补审第 1 部分**；第 1 部分下一次送审走多路正反审核；启用后新建的计划必须先通过第 1 部分，才能送第 2 部分和合入代码。

送审时都要说明审的是哪份计划的哪一部分：调 `create_task` 时成对传 `plan_path` 和 `plan_part`，或者在任务说明里各占一行写 `计划路径：<计划路径>` 和 `审核部分：1`（审第 2 部分写 `审核部分：2`）。审单步细节文件时，路径直接填该步细节文件、审核部分填 `2`，不用另附主计划路径。

### 写第 1 部分、送审第 1 部分（多路正反审核）

#### 第一步：计划文件照固定写法写

```text
# <计划标题>

状态：第 1 部分审核中。

## 第 1 部分：目的、方向、逻辑步骤
（给人看的正文，一页以内）

### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）
（快照内容，不算字数）
<!-- plan-part1-end -->

## 第 2 部分：执行技术细节
（技术细节）
<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->
（评审记录等，不算送审的正文）
```

固定标记：

- **原则快照标题**：一个二到六级的标题，标题里有「原则快照」四个字。必须有，而且只能有一个。它前面的全部内容（连标题和状态行）算第 1 部分的字数，快照本身不算。第 1 部分的逻辑步骤要各写明输入和输出，一步太大就再拆逻辑步骤（多少算太多由作者估，不设数字）。
- **快照里不能再起同级或更高级的标题**：快照标题之后、第 1 部分结束标记之前，只能用比快照标题低一级以上的小标题。正文不能挪到快照后面。
- **第 1 部分结束标记**：`<!-- plan-part1-end -->`，单独占一行，必须有，而且只能有一行，放在快照末尾。它后面是第 2 部分。
- **正文结束标记**：`<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->`，单独占一行。评审记录这类不送审的内容写在它后面。
- **单步第 2 部分细节文件两行头**：把第 2 部分按逻辑步骤拆成一步一份独立 `.md` 文件时（建议放 `<主计划同目录>/<主计划文件名去后缀>_steps/<步骤名>.md`），在正文里（代码块外、正文结束标记之前）各独占一行写两行文件头，末尾照旧单独一行写正文结束标记：

```text
主计划：<相对本仓根目录的主计划路径>
逻辑步骤：<主计划第 1 部分逻辑步骤里的步骤编号>
```

  两行都没有按整份计划处理；主计划路径只认相对本仓根目录一种写法。单步头认不出、主计划路径无效、找不到唯一对应步骤，或把单步文件送审第 1 部分，程序直接退回并说明正确写法。

状态行：

- 位置：计划标题之后、第一个二级标题之前，第一条以「状态：」开头的行。
- 写法：「状态：」后面跟一个或几个短句，短句之间用全角逗号隔开，末尾用全角句号。
- 短句只能是这些：`第 1 部分` 或 `第 2 部分` 后面接 `起草中`、`待定案`、`已定案`、`审核中`、`第 n 轮审核中`、`已通过`、`撰写中` 之一；`审核中`；`执行中`；`T<数字>进行中`、`T<数字>已完成`；`已完成`；`已停`；`已上线`；日期（如 `2026-01-05`）；时间（如 `14:30`）。
- 照这个格式写，改状态行不算改了计划内容，审过的部分不用重审。写了别的内容，这一行就当普通正文，改了就算计划改过。

```text
状态：第 1 部分已通过，第 2 部分第 2 轮审核中。
状态：第 2 部分已通过，T3 进行中，2026-01-05。
```

#### 第二步：送审第 1 部分之前自己查一遍

```bash
agent-broker plan-count <计划文件>    # 只数字数
agent-broker plan-check <计划文件>    # 字数、固定标记、带行号的文件位置、代码、命令、正则一起查
```

| 命令 | 查什么 | 会看到什么 |
| :--- | :--- | :--- |
| `plan-count` | 原则快照之前有多少字，超没超 3000 | 第一行 JSON（里面有 `count`、`limit`、`over_limit`），第二行一句中文，比如「原则快照之前 2987 字（上限 3000），没有超过一页。」 |
| `plan-check` | 字数、固定标记写对没有、有没有带行号的文件位置、代码（代码块、多词 SQL、含真实细节的反引号行内代码）、命令或正则（单独的文件名、不带行号的路径、名字本身不算） | 第一行 JSON（多一栏 `hits`，列出每处命中的行和词），第二行一句中文结论，退回时以「退回：」开头 |

退出码 0 是合格，1 是退回，2 是文件读不了。退回了就照结论改，改到合格再送审。送审入口用的是同一套检查，自己查过了，入口就不会因为这几样退回。这两个命令在子代理环境里也能敲。

#### 第三步：送审

- 先送第 1 部分，通过了再送第 2 部分（第 2 部分怎么审见下面「第 2 部分和代码评审」）。照常用 `create_task` 建 `review` 任务、后台跑、等通知、用 `get_result` 看结果。
- 程序检查通过后会跑多路正反审核（哪些模型参加审核、用哪个、有没有可用，全由 `agent-broker` 照平常办法选定，不含 Fable，按模型家族算）：只有 1 个模型家族可用时跑正向一路 + 反方一路（两路用同一模型，不拿同一模型跑两路正向）；有 2 个或更多模型家族可用时跑正向两路（各用不同家族）+ 反方一路（可与正向共用，有第三个家族时优先用第三个）。审核模型第一次回答有漏答、引句对不上或格式不合要求时，程序会续同一个会话让它只补答缺漏的几条（每批最多 2 次），补答用完还不行才换别的模型重跑这一路（不占轮次）；反方重跑不成或正向一路都没有停下找使用者，正向重跑不成还剩一路照常判。
- 不要用 `worker` 点名单个模型送审第 1 部分：那样得到的只是参考意见，不算通过。

#### 第四步：看状态，照表做

多路正反审核审第 1 部分，`get_result` 的结果里有这一轮的状态、一句中文说明（`status_zh`）、要转告使用者的话（`user_notice`，本轮正向只跑了一路时会注明）、还没处理的问题清单（`open_findings`，每条带问题 ID）、第几轮（`round_no`）、算不算一轮（`counts_round`）。第 2 部分走两路，看的是状态和两份审核报告，没有问题 ID，也没有异议、放行、加一轮这几步。

| 状态 | 意思 | 接下来怎么办 |
| :--- | :--- | :--- |
| `converged` | 这一部分通过了 | 第 1 部分通过：第 2 部分整份还是按步拆由主会话自己估，不问使用者；拆步时各步同时送审，哪一步通过就直接做并合入，不等别的步骤。第 2 部分通过：可以派实现任务、合入代码；单步通过就可直接做这一步并合入，不用等别的步骤 |
| `not_converged` | 审完了，但没通过 | 第 1 部分：算一轮。照未处理清单逐条改，改完重新送审。不同意哪一条，用 `plan-review object` 对那一条提异议（直接交使用者定），使用者定了以后用 `plan-review decide` 登记。使用者明确说过哪一条不用改，用 `plan-review waive` 登记他的原话。不准往第 1 部分里加技术细节来回应。第 2 部分：照两份报告改，要不要接着审看趋势，见下面「第 2 部分和代码评审」 |
| `needs_user` | 第 1 部分这一轮没通过，而且没比前面少（收敛趋势没了） | 停下，通知里写明各轮没通过的条数及每轮 `P0`、`P1`、`P2`、必须改的违反分项，把没处理的问题告诉使用者，问继续还是先停。若使用者放行或判了其中几条、重算后条数已经变少，状态会改回 `not_converged`、下次送审不再拦（停下后被入口退回的重复送审不算又送过审）；否则要使用者说继续，用 `plan-review continue` 登记他的原话再送审，没登记就送审会被退回 |
| `precheck_rejected` | 程序检查没过，这一轮没有派任何模型，不算一轮 | 照结论里列的每一处（行、词、原因）改掉，用 `plan-check` 自己查到合格再送审。使用者明确说过某一处就该这样写，用 `plan-review waive` 登记他的原话 |
| `part1_not_passed` | 送的是第 2 部分，但第 1 部分（单步文件查的是主计划第 1 部分）没审过、没通过、或者审过之后改过 | 先把第 1 部分送审到通过，再送第 2 部分；若第 1 部分曾过审、审后仅作小改动且使用者明说不用重审，可先用 `plan-review small-edit` 附原话登记后再送第 2 部分；未说仍须重审第 1 部分 |
| `lanes_incomplete` | 多路正反审核必跑的路没凑齐（反方不能缺，正向至少一路），这一轮不算数，不算一轮 | 结果里写了缺哪一路、试过哪些模型、各自为什么不行（含 `agent-broker` 选路报错原因），把这些告诉使用者。模型恢复以后不改内容重新送审，已经有效的那几路直接沿用，只跑缺的；规则库在这期间改过的，各路都重跑。结果里写的是规则库读不出来、读不全，或者没有要反方查的规则时，这一轮没派任何模型，先请使用者修好规则库再送审 |
| `advisory` | 点名单个模型审第 1 部分得到的参考意见，不算通过，不算一轮 | 要算数，就不点名模型重新送审 |
| `pending` | 这一轮还在审 | 等后台通知，不要轮询。想看各路进度敲 `agent-broker plan-review status --plan <计划路径>`；标着「父进程已不在」的不用等，直接重新送审 |
| `failed` | 这一轮没跑成，不算数 | 重新送审 |
| `cancelled` | 这一轮被取消了，不算数 | 还要审就重新送审 |

审第 1 部分的轮次由程序数：只有必跑的路都有效（反方有效、正向至少一路有效）、判为没通过的一轮才加 1；通过一次就清零（通过以后又改再送审的，轮次重新算）。什么时候停由收敛趋势定，口径只有一条——**还在收敛就接着审，条数持平或变多才停**：没有轮次上限，也不分常规／大规模。第 1、2 轮没通过照常；第 3 轮起每一轮判完看「没通过的条数」（通知里已经在数的那个数，「还有必须改的问题没改（N 条）」那一类，同一条正向意见多处引文先归成一条再跨路去重；前面各轮用结算时的条数当基线，不跟着后来的放行和异议决定变；这一轮或上一轮算不出来都不停，照常记没通过、下一轮跳过它比）有没有比前面少：还在收敛就接着审，不用使用者说继续；只有条数持平或变多才记 `needs_user` 停下找使用者，通知里写明各轮没通过的条数以及每轮 `P0`、`P1`、`P2` 和必须改的违反各多少（规则第 469 条）。停下后经放行或判异议重算已经变少的，状态改回 `not_converged`、下次送审不再拦（停下后被入口退回的重复送审不算又送过审）；否则使用者说继续（`plan-review continue`）以后再送一轮，之后每一轮照同一条判。

### 第 2 部分和代码评审（两路）

- 照下面 Core Protocol 第 5 条送审：用 `review` 角色，自动两路，审核模型由 `agent-broker` 自动选定；只剩一个模型时降为一路并提示。
- **整份或按步拆由主会话自己估（不问使用者）、拆步时各步同时送审、哪步通过先做哪步**：
  - 第 1 部分逻辑步骤写明输入和输出，第 2 部分写整份还是按步拆成一步一份独立细节文件（带 `主计划：`、`逻辑步骤：` 两行头和正文结束标记）由主会话自己估，不问使用者；拆步时各步细节同时送审，哪一步审核通过就直接派实现任务并合入，不用等别的步骤。
  - 送审直接传该步细节文件和 `plan_part=2`（或 `计划路径：<该步细节文件>`、`审核部分：2`），程序自动查主计划第 1 部分状态和对应步骤存在，两路只审本步细节并以主计划第 1 部分对应步骤和原则快照为准绳。
  - 改本步细节只让本步失效；改主计划第 1 部分并凭 `plan-review small-edit` 登记（或重过第 1 部分）后，单步未改步骤定住放行、对应逻辑步骤原文被改的步骤失效重审，整份已审第 2 部分因含第 1 部分仍需重审第 2 部分；审核期间改本步正文或主计划对应步骤，本轮不算收敛。
  - 一步通过就可直接派实现任务并合入（任务书 `计划路径：` 或合入 `plan_paths` 填该步细节文件，只查主计划第 1 部分、本步细节及对应步骤未改，不查其他步骤）。已整份通过的计划照旧有效，不用重审。新增功能默认不考虑兼容，除非使用者特别指定。
- **审第 2 部分固定必查「有没有比使用者原话多做」**：两路任务书在 `同类问题`、`根源消灭` 之外固定多一条必答项 `多做`（对照原则快照里引的使用者原话，查第 2 部分和它描述的程序有没有比原话多做——多出来的门槛、清单、机制、例外、步骤；比原话多出来的要报出来，算引入了第 1 部分没写的决定，必须改，不自行定级；「多做」指第 1 部分没写的决定，即改变已定的范围、对外行为或使用者要做的事，照第 1 部分写出来的实现细节不算，原则快照没引使用者原话时答 `没有`），结果行必填 `多做=<有|没有>`（答 `有` 或漏答这一栏本轮不算收敛）。审第 1 部分和代码评审不加这一栏；旧记录和升级前在途的旧版子任务没有这一栏照常兼容。
- 审第 1 部分时记下的实现问题，程序在送审第 2 部分时自动拼进两路的任务书，两路逐条核对，不用手工抄。没解决的，按后果报 `P0`、`P1`；写不出怎么一步步出问题的，只能报 `P2`。
- **审第 2 部分要不要接着审**：程序不判断、不拦，主对话照规则第 51、307 条看趋势。每一轮都在收敛、看得出趋势就接着审，不找使用者（到了 3 轮、6 轮也一样）；不收敛或看不出趋势才停下找使用者。审出来要改第 1 部分的，不管还在不在收敛，都停下回使用者。
- **代码评审**：上限不变，常规 3 轮、大规模 6 轮，由主对话数，到了还没收敛就停下找使用者。

### 几个命令

下面的命令由主对话敲，子代理环境里敲不了。除了 `plan-review status` 和 `plan-review notice`，都只管第 1 部分。

```bash
agent-broker plan-review status     [--plan <计划路径>]                                                                         # 只看，不改
agent-broker plan-review notice     --id <通知 ID>                                                                              # 看一条通知的全文，只看，不改
agent-broker plan-review waive      --finding <问题 ID> --quote "<使用者原话>" [--source "<出处>"]                              # 放行某一条意见
agent-broker plan-review continue   --plan <计划路径> --part 1 --quote "<使用者原话>" [--source "<出处>"]                       # 停下等使用者说继续后多审一轮
agent-broker plan-review decide     --finding <问题 ID> --decision author|reviewer --quote "<使用者原话>" [--source "<出处>"] [--rule-gap]  # 登记使用者对一条异议的决定
agent-broker plan-review small-edit --plan <计划路径> --quote "<使用者原话>" [--source "<出处>"] [--json]                       # 第 1 部分过审后小改动附原话登记免重审
```

- **`plan-review status`**：带 `--plan` 看这份计划两个部分各自的状态、没处理的问题和没定的异议，第 1 部分跑过多路正反审核的还列出每一路的情况（单正向结案时未派的正向路标「未派（本轮正向只跑了一路）」），已登记小改动免重审的会标明对应原话 ID，整份第 2 部分审后正文改过或文件丢失会同步显示「内容变过」；传入单步细节文件（`agent-broker plan-review status --plan <单步文件路径>`）时，显示主计划第 1 部分状态和这一步过没过（含本步正文或主计划对应步骤审后是否改过），查主计划行为不变；只跑过两路的计划也查得到。不带就列出所有正在跑的第 1 部分多路正反审核。加 `--json` 输出 JSON。
- **`plan-review notice`**：自动提醒里贴出来的通知，末尾写着「略去 N 字，看全文用……」的，照着敲这条命令看全文，把完整的内容转告使用者。加 `--json` 输出 JSON。
- **`plan-review waive`**、**`plan-review continue`**、**`plan-review decide`**、**`plan-review small-edit`** 都必须附使用者的原话：
  - `--quote` 后面照抄使用者本人的原话（任何渠道都认，可加可选的 `--source <出处>`，默认 `user_reply`）。空内容或「使用者已同意」「user approved」这类 AI 转述句会被拒收。
  - **`plan-review small-edit`**：仅主会话可用（子代理调用直接报错退码 2），不判断改动大小、不设字数/行数门槛；只管主计划第 1 部分（须历史曾通过第 1 部分审核、当前未通过/有改，且有唯一合法的 `<!-- plan-part1-end -->`；传单步文件、未过首次审核或当前已通过无改动含只改固定格式状态行均拒收）；登记仅对当刻第 1 部分指纹生效，后续再改自动重新拦截；只免第 1 部分重审，不跳过受影响第 2 部分（单步对应逻辑步骤原文被改或整份已审第 2 部分仍需重审）；默认不做旧版兼容。
  - `plan-review decide` 必填 `--decision author`（作者对，不用改）或 `--decision reviewer`（审核对，要不要改照轻重表），无默认值；可选 `--rule-gap` 只记下「规则没管到或没写清」标记并提醒另走规则库流程，不改变这一条算谁对。
  - 命令成功退出码 0（「放行了」「登记了」「定了」），拒收退出码 1，参数不对退出码 2。加 `--json` 输出 JSON。
- **使用者定的是哪一条就只算哪一条，不连带；要全部的，逐条带原话登记**：`decide` 和 `waive` 只改被点名的那一个问题 ID，不连带同轮别路、同句或以前各轮的任何行；下一轮审核方再报一律按新的一条照常计入、照常挡（要把使用者以前说过的话用到新一条上，由主会话带着原话对新的问题 ID 再登记一次）；对应的规则正文改了要重新确认。
- 带规则编号的意见，规则库读不到或者只读到一部分时，放行、登记决定、提异议都不收，会写明原因；修好规则库再敲一次。那一号规则已经作废的照常收，回执写明「第 N 条已作废」；这时本轮不会因此转成通过，请再送审一轮。

### 不同意第 1 部分的某条意见：提异议

只有审第 1 部分有这一步，对第 2 部分的意见敲会被拒收。下面的命令由主对话敲（子代理环境里敲不了），加 `--json` 可输出 JSON。

```bash
agent-broker plan-review object --finding <问题 ID> --reason-file <文件>                                                                    # 对某条意见提异议，直接交使用者定
agent-broker plan-review decide --finding <问题 ID> --decision author|reviewer --quote "<使用者原话>" [--source "<出处>"] [--rule-gap]      # 登记使用者对异议的决定
```

- **什么时候提、怎么写理由**：认为某一条意见判错了（不论是否必须改，包括 P2 与标了不必改的违反），写一份理由文件（第一行写一句概括理由，后面写详细理由），再由主对话敲 `plan-review object` 提交。`--finding` 和 `--reason-file` 可以各给几次一一对应，也可以几条共用一个理由文件。提交后直接记为「待使用者定」，生成交使用者定的询问通知；意见挡不挡通过仍照轻重表不变。
- **会看到什么**：每条显示「异议已登记，现在是『待使用者定』」或「没有登记」及原因；全部登记退出码 0，有没登记的退出码 1，参数不对退出码 2。
- **每条异议直接交使用者定**：主对话把每条异议连同原判和作者理由转告使用者。使用者二选一：作者对（`--decision author`，这条不用改）或审核对（`--decision reviewer`，要不要改照轻重表；对不必改的意见回执只写「审核对」），不设默认值；如果同时看出规则没管到或没写清，登记时加上 `--rule-gap`（只记标记并提醒另走规则库流程）。
- **接下来怎么办**：提异议不改这一轮的状态，不退轮次，不拦接着送审。这一条没定之前仍然挡着通过；别的问题照改照送。

### 考试和开关（只在使用者同意之后敲）

- 审核模型已在启用前用真实已结案问题考过一次，之后不再定期自动再考（除非使用者要求）。哪些模型参加审核由 `agent-broker` 照平常办法管（不含 Fable）。
- `plan-exam program`：本地跑 20 份程序题诊断（不调模型，不拦启用）；`plan-exam status` 只读查看程序题记录与历史考试成绩。
- `plan-gate enable` 与 `plan-gate set-scheme`：只要一条命令执行完会变成「总开关开着且 `scheme` 是 `triple`」——包括 `agent-broker plan-gate enable --scheme triple`、开着时敲 `agent-broker plan-gate set-scheme --scheme triple`、关掉总开关后库里仍记着 `triple` 再敲 `agent-broker plan-gate enable` 重新打开、以及开着时敲 `agent-broker plan-gate enable --shared-dict <共享字典路径>` 换规则字典——都会检查两项：**规则库完整可读**、**检查表已定稿**（不再卡考试成绩，也不再查模型名单）；缺条件就报「还不能开」并列出缺哪一条。总开关关着时敲 `agent-broker plan-gate set-scheme --scheme triple` 只记下来、不生效，等以后敲 `plan-gate enable` 时再检查。
- `agent-broker plan-gate set-scheme --scheme legacy`：停用多路正反审核，立即生效。它只是整套退回的第一步，由使用者定了才敲，后面还要把规则、手写段落和代码一起退齐，不能只停在这一步。

每个参数的用法、启用和整套退回的完整顺序，见 [README.md](./README.md) 的「计划审核怎么走」一节。

## Core Protocol (Scheme B+)

1. **Do NOT use native subagent tools** (`Agent`, `Task`, `invoke_subagent`, `define_subagent`) when delegating work — they are blocked by PreToolUse hooks. Use `agent-broker` instead.
2. **Create a task** via MCP `create_task(role, prompt, workdir, title=..., caller=..., step=..., ...)`:
   - Read-only roles: `explore` (`large_context` pool, automatically chosen by `agent-broker`), `review` (`review` pool: automatic dual-model parallel review with models chosen automatically by `agent-broker`, gracefully degrading to 1 when only 1 model is available; once the multi-lane forward/adversary review switch is on, reviews of plan Part 1 run multi-lane forward/adversary review instead: 2 distinct forward lanes + 1 adversary when >=2 model families are available, or 1 forward + 1 adversary on the same model when only 1 family is available, see 「先看多路正反审核打开了没有」; legacy aliases `plan_review` / `code_review` route identically to `review`)
   - Write roles (isolated git worktree): `implement`, `test`
   - Explicit user-invoked planning role (isolated git worktree, **NEVER auto-invoked by main conversation**): `planner` — only call when the user explicitly asks to spawn a Planner subagent. Must pass both an explicit user-chosen `worker` (`"fable"` or `"neon"`, effort `high`; default routing disabled) and a single `plan_stage` (`"part1_logic"` for Part 1 logical steps only OR `"part2_tech"` for Part 2 technical details only — never both in one call). Ignores all planner reserve lines (stops only at 100% exhausted or 429 cooldown), allows dirty main working trees, and enforces a mandatory refusal gate if Goal or Direction is incomplete. Configured via `~/.config/agent-broker/planner_policy.yaml`. Already-running legacy MCP sessions can launch it without restarting via CLI `agent-broker create-task --role planner --worker fable|neon --plan-stage part1_logic|part2_tech --workdir <repo> --prompt-file <brief.md>` (then run the returned `agent-broker run` and read results via MCP `get_result`).
   - Optional `title`: concise human-readable goal/topic displayed in progress logs and as fallback when `caller` is empty.
   - Optional `caller`: parent conversation topic shown directly in the tmux subagent status bar (up to 96 cols; auto-detected as `W{win}:{project}` if omitted), e.g. `採樣層 Issue 030` or `hft_zwy/026`.
   - Optional `step`: technical plan step and total progress highlighted as `[step]` in the tmux status bar, e.g. `T4 4/6` or `S2 2/12`. **Always pass `step` for `implement` tasks** (and for `review`/`test` tied to a plan step); if calling from an older MCP session without `step`, include `T4(4/6)` inside `caller` (automatically de-duplicated if both contain the same token).
   - Optional `worker`: explicitly pin routing to a `worker_id` (e.g. `minimax_acc01`, `codex_acc01`) or `driver` name (e.g. `minimax`, `codex`, `claude`, `kimi`, `agy`). Passing `worker="..."` (or CLI `agent-broker run <task_id> <turn_id> --worker <driver|worker_id>`, which also works from pre-existing MCP sessions without restarting) overrides default `roles_allowed`/pool filters so you can explicitly run or evaluate any capable worker on any role (still enforcing read-only tool isolation, quota, and concurrency checks). Explicit `worker="fable"` (or `"fable_planner_acc01"`) is also allowed on all roles (`review` incl. `plan_review`/`code_review`, `explore`, `test`, and `implement`) **ONLY when explicitly requested by the user** (NEVER auto-invoked by the main conversation or default routing; bypasses reserve lines and stops only at 100% or 429).
   - For `code_review` of a write task, pass `source_task_id` (and optional `source_turn_id`) so the review binds to the immutable patch artifact.
3. **Run asynchronously in background shell (NO polling)**:
   - Execute the returned `run_command` (`agent-broker run <task_id> <turn_id>`) using your native background shell / task runner.
   - End your turn or continue other work; wait for the background completion notification. Never sleep/poll in a loop.
4. **Read result / continue / cancel**:
   - Call `get_result(task_id)` for structured summary (`conclusion`, `worker_id`, `session_context`, `changed_files`, `patch_sha256`, `review_verdict`, `log_path`).
   - **Step-by-step handoff & context advice (all roles)**:
     - Every turn with token telemetry populates `summary.session_context.next_step_recommendation` (`continue_same_task` vs `start_new_task`, threshold `min(180k, 50% context_window)`); for dual-review parent tasks, per-route telemetry lives under `summary.reports[i].session_context`.
     - For `implement` / `test` tasks, `agent-broker` injects a `Step Hygiene & Handoff` prompt asking the subagent to self-assess at step boundaries, stop cleanly if context gets heavy, and place its 2-line `### Context & Next-Step Advice` at the **opening** of its response. For `review` tasks, it injects `Review Session Hygiene` (`reuse_same_reviewer` vs `new_reviewer`).
     - If either the subagent or `next_step_recommendation` suggests starting fresh, finish/apply the completed step and open a fresh `create_task` with a brief handoff summary (for consecutive write steps in the same git repo, ensure the prior step is committed on an isolated feature branch or approved commit so the working tree is clean; if uncommitted work cannot be committed yet, continue via `reply_task` with a tight step-only slice).
   - Call `reply_task(task_id, expected_turn_id, prompt)` to continue the same worker session when context is still light, then run the returned `agent-broker run <task_id> <next_turn_id>` in the background.
   - Call `cancel_task(task_id)` to abort a stuck or unneeded task.
5. **Merge write tasks (Plan Review First, Optional Code Review)**:
   - Write tasks never modify the user's main working tree directly.
   - For non-trivial / multi-step tasks, run a `review` task (auto dual-review with models chosen automatically by `agent-broker`; plan Part 1 runs multi-lane forward/adversary review once switched on) during planning to lock down goals, architecture, and deterministic steps.
   - **P0/P1 production-trigger proof**: every review brief must explicitly require (and `agent-broker` also injects) that before raising any `P0`/`P1`, the reviewer must prove a concrete trigger chain under real production conditions; reject any hypothetical `P0`/`P1` lacking a provable trigger chain outright.
   - After `implement` / `test` completes and tests pass, `code_review` is **optional and OFF by default** — call `worktree_action(task_id, action="apply", require_review_match=False)` to merge to the main repo (or `action="discard"` to drop it).
   - For critical / HFT production code or whenever the user explicitly asks for code review, run a `code_review` task bound to `source_task_id`, wait for `review_verdict == "approved"`, and enforce `worktree_action(task_id, action="apply", require_review_match=True)`.
   - If `apply` reports a conflict, inspect and resolve it, then call `worktree_action(task_id, action="resolve_conflict", resolution="applied" | "aborted")`.

## Quota, Safety & Hygiene

- **Dispatch directly — never worry about quota or capacity**: only focus on choosing the right `role` and calling `create_task`; do NOT pre-check `engine_status` or self-throttle. `agent-broker` handles quota protection, load-balancing, and fallback automatically. Only call `engine_status(refresh=True)` (0-token cloud probe) if routing actually returns `quota_blocked` or `auth_error`, and report the exact status to the user.
- Never paste raw secrets/tokens into task prompts, and never bypass the review gate unless the user explicitly instructs you to.
- You may launch multiple independent read-only tasks (`explore` / `review`) in parallel via separate `create_task` + background `agent-broker run` calls.

## Rule Dictionary Hooks & Subagent Preamble

- `src/agent_broker/rule_dict.py` and `src/agent_broker/principle_hook.py` are completely repo-agnostic: they activate only in repositories containing `rules/rule_dictionary.md` (silencing legacy periodic cards there) and stay silent in repositories without one.
- Hook modes: `agy-pre-tool`, `agy-stop`, `claude-pre-tool`, `claude-stop`, and `claude-compact` (invoked via `/Users/hft/Proj/mcp/.venv/bin/python /Users/hft/Proj/mcp/src/agent_broker/principle_hook.py <mode>`).
- Runtime mode switch (`~/.cache/agent-broker-hooks/rule_dict_mode`, mode `0600`): `legacy` (disabled) | `observe` (redacted audit to `observe.jsonl`) | `enforce` (first-time deny-with-reason on configured triggers, once-per-turn end-of-turn Stop self-check after edits, and hard-deny on configured danger commands). Set `RULE_DICT_DISABLED=1` or write `legacy` to roll back immediately.
- Subagents spawned by `agent-broker` (`rules.py` / `runner.py`) automatically receive role-matched entries from the target repository's `rules/rule_dictionary.md` when present.
