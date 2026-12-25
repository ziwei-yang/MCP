# Agent Broker — Planner Quick Guide

Use `agent-broker` MCP to delegate subagent work across engines/accounts with real-time quota routing, git worktree isolation, and review gating.

## 计划审核：写计划、送审计划之前先看这一节

> **写计划第 1 部分，先记住这五条**
> 1. 第 1 部分只给人看。
> 2. 只有一页：原则快照之前不超过 3000 字。只数汉字、英文字母、数字，标点、空格、表格符号都不数；原则快照不算在内。
> 3. 不带技术细节：不写文件名、路径、命令、函数调用、运算符、正则或代码块（单独出现的名字以及反引号里的普通名称或短语不算）。
> 4. 把技术细节换成中文说一遍，也不行。
> 5. 审核提了意见，不准用「往第 1 部分里加细节」来回应。

**审计划第 1 部分走多路正反审核，审第 2 部分和代码评审一直是两路。** 所有计划都一样，不分新计划、老计划。

### 先看多路正反审核打开了没有

多路正反审核上线时由使用者点头打开一次。敲 `agent-broker plan-gate status`，看输出里的 `enabled` 和 `scheme`：

- `enabled` 是 `true`、`scheme` 是 `triple`：打开了，第 1 部分走多路正反审核，照下面四步做。
- 其余情况：还没打开，第 1 部分也先按两路审，做法和第 2 部分一样。计划文件仍照第一步的固定写法写，打开以后才认得出第 1 部分改没改过。

打开那一刻已经在走的计划：以前审过的结果照认；第 1 部分下一次送审走多路正反审核；第 1 部分从没审过或者最近一次没通过的，第 2 部分送不进去、代码也合入不了，要先走多路正反审核审通过。

送审时都要说明审的是哪份计划的哪一部分：调 `create_task` 时成对传 `plan_path` 和 `plan_part`，或者在任务说明里各占一行写 `计划路径：<计划路径>` 和 `审核部分：1`（审第 2 部分写 `审核部分：2`）。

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

- **原则快照标题**：一个二到六级的标题，标题里有「原则快照」四个字。必须有，而且只能有一个。它前面的全部内容（连标题和状态行）算第 1 部分的字数，快照本身不算。
- **快照里不能再起同级或更高级的标题**：快照标题之后、第 1 部分结束标记之前，只能用比快照标题低一级以上的小标题。正文不能挪到快照后面。
- **第 1 部分结束标记**：`<!-- plan-part1-end -->`，单独占一行，必须有，而且只能有一行，放在快照末尾。它后面是第 2 部分。
- **正文结束标记**：`<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->`，单独占一行。评审记录这类不送审的内容写在它后面。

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

写法只有一种：用装了 `agent-broker` 的那个 Python，加 `-B -m agent_broker.cli plan-count <计划文件>` 或 `-B -m agent_broker.cli plan-check <计划文件>`。

怎么找到那个 Python：`agent-broker` 入口脚本的第一行写着它的路径（`#!/…/python`），照那一行的解释器加 `-B -m agent_broker.cli` 就是这一种写法。

```bash
head -1 "$(command -v agent-broker)"                          # 第一行「#!」后面就是那个 Python
<那个 Python> -B -m agent_broker.cli plan-count <计划文件>    # 只数字数
<那个 Python> -B -m agent_broker.cli plan-check <计划文件>    # 字数、固定标记、文件名和命令和代码一起查
```

照 `python3 -B -m agent_broker.cli` 敲跑不起来：系统默认的 `python3` 里没有 `agent-broker` 这个包。

| 命令 | 查什么 | 会看到什么 |
| :--- | :--- | :--- |
| `plan-count` | 原则快照之前有多少字，超没超 3000 | 第一行 JSON（里面有 `count`、`limit`、`over_limit`），第二行一句中文，比如「原则快照之前 2987 字（上限 3000），没有超过一页。」 |
| `plan-check` | 字数、固定标记写对没有、有没有文件名、路径、命令、函数调用、运算符、正则或代码块（单独出现的名字以及反引号里的普通名称或短语不算） | 第一行 JSON（多一栏 `hits`，列出每处命中的行和词），第二行一句中文结论，退回时以「退回：」开头 |

退出码 0 是合格，1 是退回，2 是文件读不了。退回了就照结论改，改到合格再送审。送审入口用的是同一套检查，自己查过了，入口就不会因为这几样退回。这两个命令在子代理环境里也能敲。

#### 第三步：送审

- 先送第 1 部分，通过了再送第 2 部分（第 2 部分怎么审见下面「第 2 部分和代码评审」）。照常用 `create_task` 建 `review` 任务、后台跑、等通知、用 `get_result` 看结果。
- 程序检查通过后会跑多路正反审核（从使用者定的能用名单里由 `agent-broker` 照平常办法选路，不含 Fable，按模型家族算）：只有 1 个模型家族可用时跑正向一路 + 反方一路（两路用同一模型，不拿同一模型跑两路正向）；有 2 个或更多模型家族可用时跑正向两路（各用不同家族）+ 反方一路（可与正向共用，有第三个家族时优先用第三个）。审核模型第一次回答有漏答、引句对不上或格式不合要求时，程序会续同一个会话让它只补答缺漏的几条（每批最多 2 次），补答用完还不行才换别的模型重跑这一路（不占轮次）；反方重跑不成或正向一路都没有停下找使用者，正向重跑不成还剩一路照常判。
- 大规模的计划，送审第 1 部分时在自己写的任务说明里单独加一行 `计划规模：大规模`，轮次上限就按 6 轮算；没写按 3 轮。写过一次以后各轮沿用。到了上限之后才补写的不算，那时要多审只能请使用者说继续。
- 不要用 `worker` 点名单个模型送审第 1 部分：那样得到的只是参考意见，不算通过。

#### 第四步：看状态，照表做

多路正反审核审第 1 部分，`get_result` 的结果里有这一轮的状态、一句中文说明（`status_zh`）、要转告使用者的话（`user_notice`，本轮正向只跑了一路时会注明）、还没处理的问题清单（`open_findings`，每条带问题 ID）、第几轮（`round_no`）、算不算一轮（`counts_round`）。第 2 部分走两路，看的是状态和两份审核报告，没有问题 ID，也没有异议、放行、加一轮这几步。

| 状态 | 意思 | 接下来怎么办 |
| :--- | :--- | :--- |
| `converged` | 这一部分通过了 | 第 1 部分通过：送第 2 部分。第 2 部分通过：可以派实现任务、合入代码 |
| `not_converged` | 审完了，但没通过 | 第 1 部分：算一轮。照未处理清单逐条改，改完重新送审。不同意哪一条，用 `plan-review object` 对那一条提异议（复核没跑成用 `plan-review object --rerun` 重派），使用者定了以后用 `plan-review decide` 登记。使用者明确说过哪一条不用改，用 `plan-review waive` 登记他的原话。不准往第 1 部分里加技术细节来回应。第 2 部分：照两份报告改，要不要接着审看趋势，见下面「第 2 部分和代码评审」 |
| `needs_user` | 第 1 部分审到轮次上限还没通过 | 停下，把没处理的问题告诉使用者，问继续还是先停。使用者说继续，用 `plan-review continue` 登记他的原话，再送审。没登记就送审会被退回 |
| `precheck_rejected` | 程序检查没过，这一轮没有派任何模型，不算一轮 | 照结论里列的每一处（行、词、原因）改掉，用 `plan-check` 自己查到合格再送审。使用者明确说过某一处就该这样写，用 `plan-review waive` 登记他的原话 |
| `part1_not_passed` | 送的是第 2 部分，但第 1 部分没审过、没通过、或者审过之后改过 | 先把第 1 部分送审到通过，再送第 2 部分 |
| `lanes_incomplete` | 多路正反审核必跑的路没凑齐（反方不能缺，正向至少一路），这一轮不算数，不算一轮 | 结果里写了缺哪一路、试过哪些模型、各自为什么不行（含 `agent-broker` 选路报错原因），把这些告诉使用者。模型恢复以后不改内容重新送审，已经有效的那几路直接沿用，只跑缺的；规则库在这期间改过的，各路都重跑。结果里写的是规则库读不出来、读不全，或者没有要反方查的规则时，这一轮没派任何模型，先请使用者修好规则库再送审 |
| `advisory` | 点名单个模型审第 1 部分得到的参考意见，不算通过，不算一轮 | 要算数，就不点名模型重新送审 |
| `pending` | 这一轮还在审 | 等后台通知，不要轮询。想看各路进度敲 `agent-broker plan-review status --plan <计划路径>`；标着「父进程已不在」的不用等，直接重新送审 |
| `failed` | 这一轮没跑成，不算数 | 重新送审 |
| `cancelled` | 这一轮被取消了，不算数 | 还要审就重新送审 |

审第 1 部分的轮次由程序数：只有必跑的路都有效（反方有效、正向至少一路有效）、判为没通过的一轮才加 1；通过一次就清零；到了 3 轮（大规模 6 轮）还没通过，就停下找使用者。

### 第 2 部分和代码评审（两路）

- 照下面 Core Protocol 第 5 条送审：用 `review` 角色，自动两路，两路用不同的模型；只剩一个模型时降为一路并提示。
- 审第 1 部分时记下的实现问题，程序在送审第 2 部分时自动拼进两路的任务书，两路逐条核对，不用手工抄。没解决的，按后果报 `P0`、`P1`；写不出怎么一步步出问题的，只能报 `P2`。
- **审第 2 部分要不要接着审**：程序不判断、不拦，主对话照规则第 51、307 条看趋势。数每一轮两路合并、去掉重复以后剩下的 `P0`、`P1` 个数：
  - 比上一轮少，接着改、接着审，到了 3 轮、6 轮也一样，不找使用者。
  - 和上一轮一样多，或者反而变多，算看不出趋势，停下找使用者。
  - 第 1 轮没有上一轮可比，改完照常送下一轮。
  - 收敛过、之后又改了正文重新送审的，从头数，那一轮当第 1 轮。
  - 审出来要改第 1 部分的，不管还在不在收敛，都停下回使用者。
- **代码评审**：上限不变，常规 3 轮、大规模 6 轮，由主对话数，到了还没收敛就停下找使用者。

### 几个命令

下面的命令由主对话敲，子代理环境里敲不了。除了 `plan-review status` 和 `plan-review notice`，都只管第 1 部分。

```bash
agent-broker plan-review status   [--plan <计划路径>]                                                       # 只看，不改
agent-broker plan-review notice   --id <通知 ID>                                                            # 看一条通知的全文，只看，不改
agent-broker plan-review waive    --finding <问题 ID> --author-family <模型家族> --quote "<使用者原话>"     # 放行某一条意见
agent-broker plan-review continue --plan <计划路径> --part 1 --quote "<使用者原话>"                         # 到上限后多审一轮
agent-broker plan-review decide   --finding <问题 ID> --author-family <模型家族> [--quote "<使用者原话>"]   # 登记使用者对一条异议的决定
```

- **`plan-review status`**：带 `--plan` 看这份计划两个部分各自的状态、没处理的问题和没定的异议，第 1 部分跑过多路正反审核的还列出每一路的情况（单正向结案时未派的正向路标「未派（本轮正向只跑了一路）」）；只跑过两路的计划也查得到。不带就列出所有正在跑的第 1 部分多路正反审核。加 `--json` 输出 JSON。
- **`plan-review notice`**：自动提醒里贴出来的通知，末尾写着「略去 N 字，看全文用……」的，照着敲这条命令看全文，把完整的内容转告使用者。加 `--json` 输出 JSON。
- **`plan-review waive`**、**`plan-review continue`**、**`plan-review decide`** 都只认使用者的原话：
  - `--quote` 后面照抄使用者亲手打的那句话，一个字不改。不要写「使用者已同意」这类自己总结的话。
  - 原话要在对话记录里对得上。只认使用者在 Claude 主对话（或 Codex 的终端界面）里亲手打的字；贴进来的文字、提问框里点选或填写的回答、在 `agy` 里说的话都不算。
  - 只说「同意」「可以」「就这样」这类笼统的话，放行不了；同一句话只能给一份计划用。
  - `plan-review waive` 和 `plan-review decide` **必须**带 `--author-family <模型家族>`（写计划的那个模型的家族），不带直接报错（退出码 2），因为核对使用者原话的必须是作者以外的一方，程序不会从作者所在的模型家族里选核对模型。
  - 会看到一句结果：「放行了」「登记了」「定了」是成了，退出码 0；「原话存下了，等模型核对」是模型一时排不出来，之后不带 `--quote` 再敲一次 `plan-review decide`；「已转交使用者当面确认」是没成，退出码 1，这时请使用者在 Claude 主对话里直接打字回答，再登记。加 `--json` 输出 JSON。
- 放行和定下来的结论只对那一处有效。那一句后来改了、挪到别的小节了，或者对应的规则正文改了，要重新确认。
- 带规则编号的意见，规则库读不到或者只读到一部分时，放行、登记决定、提异议都不收，会写明原因；修好规则库再敲一次。那一号规则已经作废的照常收，回执写明「第 N 条已作废」；这时本轮不会因此转成通过，请再送审一轮。

### 不同意第 1 部分的某条意见：提异议

只有审第 1 部分有这一步，对第 2 部分的意见敲会被拒收。下面的命令由主对话敲（子代理环境里敲不了），加 `--json` 可输出 JSON。

```bash
agent-broker plan-review object --finding <问题 ID> --reason-file <文件> --author-family <模型家族>          # 对某条意见提异议并派复核
agent-broker plan-review object --rerun [--plan <计划路径>] --author-family <模型家族>                       # 复核没跑成时，照同一条再派一次
agent-broker plan-review decide --finding <问题 ID> --author-family <模型家族> [--quote "<使用者原话>"]      # 登记使用者对异议的决定
```

- **什么时候提、怎么写理由**：认为某一条必须改的意见判错了，先写一份理由文件——**第一行是一句不带实现细节的大白话**（会直接给使用者看，带文件名、路径、命令、代码会被拒收），后面写详细理由——再由主对话敲 `plan-review object` 提交。`--finding` 和 `--reason-file` 可以各给几次一一对应，也可以几条共用一个理由文件，同一次提的几条合并派一次复核。`--author-family` 写计划作者的模型家族，程序另派一个既不在原判家族、也不在作者家族里的模型复核，结论只有三种：同意原判、不同意原判、拿不准。不要靠改写理由反复提同一条。
- **会看到什么**：每条显示「异议已登记，现在是『…』（复核：…）」或「没有登记」及原因；全部登记退出码 0，有没登记的退出码 1，参数不对退出码 2。复核没跑成、停在「待核对」时，主对话敲 `plan-review object --rerun` 照同一条再派一次复核（不另记一条异议），加 `--plan` 可只重派这一份计划的。
- **每条异议都交使用者定**：复核结论只作参考。主对话把每条异议连同原判、作者理由、复核结论（以及双方各一句不带实现细节的大白话）转告使用者。使用者三选一：审核对（作者照改）、作者对（这条不再计入）、规则没管到或没写清（选这一种要同时说清规则库怎么改、这一条这次按哪边算、规则改动从哪一轮送审起管；最后一件不说就从下一轮起，说了当前这一轮、更早的，或者读不出是第几轮的，会再问一次）。使用者在 Claude 主对话（或 Codex 终端界面）里直接打字回答以后，主对话敲 `plan-review decide`（必带 `--author-family`）登记。
- **接下来怎么办**：提异议不改这一轮的状态，不退轮次，不拦接着送审。这一条没定之前仍然挡着通过；别的问题照改照送。被驳回过、内容没改的不能再提。

### 考试、能用名单和开关（只在使用者同意之后敲）

- 审核模型用真实已结案问题考一次，成绩按程度看、不设一票否决；哪些模型能用由使用者定名单决定，之后不再定期自动再考（`periodic_exam_enabled` 默认关），成绩过期或题库成绩不再让模型失去资格。Fable 即使记进能用名单也不参加正式审核。
- `plan-exam program`：跑程序题（20 份，不调模型）。规则库读不到、或者只读到一部分时报错不开考。
- `plan-exam approve` / `plan-exam revoke`：用 `agent-broker plan-exam approve --worker <worker 或家族> --quote "<使用者原话>"` 把模型记成能用（原话为空拒收），用 `agent-broker plan-exam revoke --worker <worker 或家族>` 移出名单；`plan-exam status` 查看能用名单、程序题结果和启用还缺什么。
- `plan-exam run`、`plan-exam import`：手动跑题库考试（默认不含 Fable，显式 `--worker` 点名 Fable 可考；支持 `--restart-period` 重考一整期）和导入隔离目录成绩文件的命令保留，供使用者需要时手动用。
- 启用检查只查三项：**程序题全过**、**检查表已定稿**、**规则库完整可读**（去掉凑三家要求；有没有可用模型由 `agent-broker` 照平常办法选路与报错）；不再要求任何模型的题库成绩或误判限度。
- `plan-gate enable` 与 `plan-gate set-scheme`：只要一条命令执行完会变成「总开关开着且 `scheme` 是 `triple`」——包括 `agent-broker plan-gate enable --scheme triple`、开着时敲 `agent-broker plan-gate set-scheme --scheme triple`、关掉总开关后库里仍记着 `triple` 再敲 `agent-broker plan-gate enable` 重新打开、以及开着时敲 `agent-broker plan-gate enable --shared-dict <共享字典路径>` 换规则字典——都会检查上述三项（规则库读不读得全、规则检查表定稿状态、程序题全过），缺条件就报「还不能开」并列出缺哪一条和用哪条命令补。总开关关着时敲 `agent-broker plan-gate set-scheme --scheme triple` 只记下来、不生效，等以后敲 `plan-gate enable` 时再检查。打开时输出里的 `part1_baseline` 列出哪几份老计划没能补记第 1 部分当时的内容，抄给使用者。
- `agent-broker plan-gate set-scheme --scheme legacy`：停用多路正反审核，立即生效。它只是整套退回的第一步，由使用者定了才敲，后面还要把规则、手写段落和代码一起退齐，不能只停在这一步。

每个参数的用法、启用和整套退回的完整顺序，见 [README.md](./README.md) 的「计划审核怎么走」一节。

## Core Protocol (Scheme B+)

1. **Do NOT use native subagent tools** (`Agent`, `Task`, `invoke_subagent`, `define_subagent`) when delegating work — they are blocked by PreToolUse hooks. Use `agent-broker` instead.
2. **Create a task** via MCP `create_task(role, prompt, workdir, title=..., caller=..., step=..., ...)`:
   - Read-only roles: `explore` (`large_context` pool: 1M-context Neon-High / Claude Opus / MiniMax-M4 first), `review` (`review` pool: automatic dual-model parallel review picking the top 2 distinct models in order **Codex → MiniMax-M4 → Opus / Neon**, gracefully degrading to 1 when only 1 model is available; once the multi-lane forward/adversary review switch is on, reviews of plan Part 1 run multi-lane forward/adversary review instead: 2 distinct forward lanes + 1 adversary when >=2 model families are available, or 1 forward + 1 adversary on the same model when only 1 family is available, see 「先看多路正反审核打开了没有」; legacy aliases `plan_review` / `code_review` route identically to `review`)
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
   - For non-trivial / multi-step tasks, run a `review` task (auto dual-review: **Codex + MiniMax-M4**, fallback Opus / Neon; plan Part 1 runs multi-lane forward/adversary review once switched on) during planning to lock down goals, architecture, and deterministic steps.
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
