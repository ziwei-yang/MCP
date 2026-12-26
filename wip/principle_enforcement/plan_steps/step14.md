# 第 14 步的技术细节：技术细节按逻辑步骤拆开

主计划：wip/principle_enforcement/plan.md
逻辑步骤：14

- **口径与边界**：照第 1 部分第 14 步与 P36 做，不多加门槛、数字、清单、例外或新机制。「多少算太多」由作者估，不设数字；照旧走两路审核，不加程序数第 2 部分轮次的机制；不写回滚步骤；零新增锁；不改 `mcp_server.py` 现有工具参数含义；不选模型；零新增数据库表与列（复用 `plan_reviews` 现有列）。上线后新发起的调用都读新代码；上线时照现有办法先等在途的审核跑完。
- **已知边界**：同一个补丁里既改主计划第 1 部分又改代码时，合入检查读的是写入之前的主仓文件，这是现有整份计划就有的行为，T35 不改它。

##### 一、现状与要动的地方

现在程序把第 2 部分当成整份计划的一个整体来登记、送审与验收，改动只涉五处：

- `src/agent_broker/plan_text.py`：新增识别单步两行头、提取主计划第 1 部分逻辑步骤原文与单步指纹的纯函数。
- `src/agent_broker/plan_review.py`：`build_plan_review_binding`、`evaluate_plan_review_round`、`evaluate_plans_for_apply` 支持按单步绑定、结算与合入放行。
- `src/agent_broker/plan_submission.py`：`gate_submission` 收到单步细节文件 `plan_part=2` 时改查主计划第 1 部分状态与步骤存在。
- `src/agent_broker/runner.py`：`create_task`、`ensure_plan_review_before_run`、`_build_plan_review_section` 与两路结算支持单步文件。
- `src/agent_broker/user_quotes.py`：`status_overview`、`_part2_state` 支持对单步文件查状态看这一步过没过。
- **不用改**：`db.py`（零新增表与列）、`mcp_server.py`（参数不变）、`git_ops.py` 与 `principle_hook.py`（共用 `evaluate_plans_for_apply`，改一处两边生效）。

##### 二、设计做法

1. **一步一份细节文件**：一个逻辑步骤只对应一份独立 `.md` 文件（一步太大就拆第 1 部分的逻辑步骤），建议放 `<主计划同目录>/<主计划文件名去后缀>_steps/<步骤名>.md`，末尾照旧单独一行写 `<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->`。若出现指向同一主计划、同一步骤编号的第二份细节文件，程序不另做跨文件查重，按提交路径各自处理，由作者删掉多余文件只保留一份。
2. **两行文件头认归属**：在正文里（代码块外、`<!-- plan-body-end -->` 之前）各独占一行写：
   ```text
   主计划：<相对本仓根目录的主计划路径>
   逻辑步骤：<主计划第 1 部分逻辑步骤里的步骤编号>
   ```
   两行都没有按现有整份计划处理；主计划路径只认相对本仓根目录一种写法。单步头认不出、主计划路径无效、在主计划第 1 部分 `逻辑步骤` 节找不到唯一对应步骤、或把单步文件送审 `plan_part=1`，一律退回并说明正确写法。
3. **送审与两路审核**：照旧传 `plan_path=<该步细节文件路径>`、`plan_part=2`（或任务书固定行 `计划路径：<该步细节文件路径>`、`审核部分：2`），不另附主计划路径。送审入口改查主计划第 1 部分通过状态（启用前已在途旧计划照旧放行）并核对逻辑步骤存在。两路任务书写明只审本步细节、以主计划第 1 部分对应步骤和原则快照为准绳；主计划第 1 部分记下的遗留实现问题照现有办法附给两路，不加新要求；照旧保留 `同类问题`、`根源消灭`、`多做` 三条必答项和 `PLAN_REVIEW_RESULT` 行。
4. **记通过与按步失效（零新增表与列）**：复用 `plan_reviews` 现有列，`(plan_repo_root, plan_rel_path)` 存本步细节文件规范路径，`plan_part=2`。
   - `submitted_body_sha256`、`completed_body_sha256` 存本步细节文件的原始正文指纹，现行两路结算比的是这两列原始正文指纹；`body_norm_sha256` 照旧存归一化正文指纹供合入检查使用（两行头在正文中，改头会让正文指纹变化）。
   - `part1_sha256` 存主计划第 1 部分对应逻辑步骤原文的 SHA-256。带 `<!-- plan-part1-end -->` 分隔标记的整份计划登记第 2 部分时也会写这一列，所以认单步记录靠文件头、不靠 `part1_sha256` 非空；合入核对单步记录时 `part1_sha256` 为空按不一致处理。
   - 改本步细节只让本步失效；改主计划第 1 部分并重过第 1 部分后，只让原文变了的步骤失效（`part1_step_changed_after_review`），其余步骤定住；审核期间改本步原始正文或主计划对应步骤，结算判 `not_converged`。
5. **一步通过就可做与旧记录照旧有效**：派实现活（`role="implement"`）照旧不拦，任务书 `计划路径：` 写该步细节文件。合入检查（`apply` 与合入前 hook）对单步文件只查三件事：① 主计划第 1 部分已通过（启用前已在途旧计划照旧放行）；② 本步细节第 2 部分已收敛且正文未改；③ 主计划第 1 部分对应步骤原文与 `part1_sha256` 一致（为空按不一致处理），不查其他步骤。无两行头的整份计划走原路径，已整份通过的记录照旧放行、不迁移不重审。

##### 三、规则仓与 `claude/skills/` 待改清单（T35d 执行，本步不动规则仓）

只改现有条文正文与 skill 说明，不改编号、不新开编号、不改 `rules/rule_checks.md`：

| 文件 | 编号 / 位置 | 改法 |
|---|---|---|
| `rules/backbone.md` | 第 3、4 条 | 第 3 条写明第 1 部分收敛后按逻辑步骤拆成一步一份细节、一次审一步、一步收敛就可做；第 4 条补明改某一步只重审那一步，其余步骤定住（红线第 11 条原文不动） |
| `rules/01_collaboration_and_plan.md` | 第 18、150、154、175、185、194、43、49、468、73、56 条 | 第 154 条补「各写明输入和输出，太多就再拆步骤（由作者估，不设数字）」；第 175 条改为一步一份独立细节文件（写两行头，写清做什么、输入、输出、动哪些文件与验收，已整份通过的照旧有效）；其余条文同步为一步一审、审过定住、一步通过就可做、改哪步只重审哪步 |
| `rules/02_execution_and_git.md` | 第 296、297、313、503 条 | 第 296 条补明审单步细节时 `计划路径：` 填该步细节文件路径、`审核部分：2`；第 297 条补明按步审只审本步与输入输出衔接；第 313 条补明评审记录写在该步文件末尾 `<!-- plan-body-end -->` 之后；第 503 条覆盖单步细节 |
| `rules/rule_dictionary.md` | `dispatch`、`review` 条目底部说明 | `dispatch` 补明单步送审、派实现活与合入路径直接写该步细节文件；`review` 补注按步审以主计划第 1 部分对应步骤与原则快照为准 |
| `AGENTS.md`（及三仓同步手写段） | 「计划存放与两阶段工作流」 | 同步为第 1 部分收敛后按步写细节、一步一审、审过定住、一步通过就可做、已整份通过照旧有效 |
| `claude/skills/plan-review/SKILL.md` | 输入、送审前检查、任务书要点、执行步骤第 1/2/4 步 | 补两行头写法（`主计划：`、`逻辑步骤：`）、`计划路径：` 填步骤文件、一步收敛即直接执行、评审记录写在该步文件末尾 |
| `claude/skills/plan-cycle/` | `SKILL.md`、`review_focus.md`、`state.md`、两份模板 | 逻辑步骤补输入输出；第 3 步改为一步一份细节、一步一审、一步通过就可做（兼容整份）；改第 1 部分某步只让受影响步骤失效；模板补输入输出与两行头写法 |

##### 四、拆小步（T35a–T35d，彼此只靠输入输出衔接，可分开审、分开做）

###### T35a：单步细节文件头解析与第 1 部分逻辑步骤切分、按步算指纹（纯函数）
- **做什么**：在纯函数层支持识别单步细节文件的两行头（`主计划：`、`逻辑步骤：`），并从主计划第 1 部分 `逻辑步骤` 节提取各步骤原文与单步指纹。
- **输入**：主计划原文文本、单步细节文件原文文本（纯内存字符串，不读库、不调外部命令）。
- **输出**：`plan_text.py` 新增 `parse_step_detail_header`、`extract_logical_steps`、`logical_step_sha256` 与单元测试。
- **动哪些文件**：`src/agent_broker/plan_text.py`、`tests/test_plan_text.py`。
- **怎么算做完**：先写失败测试再实现；覆盖无两行头（按整份）、正常两行头（代码块内忽略）、认不出单步头报错、只改步骤 A 不改变步骤 B 指纹；认「逻辑步骤」那一节时不要把「第 1 部分：目的、方向、逻辑步骤」这个总标题也当成逻辑步骤节，单元测试用一份带这两个标题的真实样例；`pytest` 对应测试全绿。

###### T35b：单步第 2 部分登记、送审入口检查、两路任务书与结算
- **做什么**：支持单步细节文件以 `plan_path=<步骤文件>, plan_part=2` 走现有两路审核——登记时按文件头绑定并把对应逻辑步骤指纹存入 `plan_reviews.part1_sha256`；送审入口查主计划第 1 部分状态与步骤存在；两路任务书明确只审本步并照现有办法附主计划遗留实现问题；结算同时校验审核期间本步原始正文与主计划对应步骤未改。
- **输入**：T35a 的纯函数接口 + 现有 `plan_reviews` 表与两路评审流程。
- **输出**：单步文件送审 `plan_part=2` 落库与两路结算（零新增表与列）；单步头认不出、步骤不存在、单步文件送 `plan_part=1` 或主计划第 1 部分未通过时退回并说明正确写法；续审（`reply_task`）保持一致；整份第 2 部分送审行为不变。
- **动哪些文件**：`src/agent_broker/plan_review.py`、`src/agent_broker/plan_submission.py`、`src/agent_broker/runner.py`、`tests/test_plan_reviews.py`、`tests/test_plan_submission.py`、`tests/test_dual_review.py`。
- **怎么算做完**：先写失败测试再实现；覆盖单步两路收敛（含 `多做=没有` 与续审）、主计划第 1 部分未过或改过退回、启用前已在途旧主计划放行、单步头非法或送 `plan_part=1` 退回、审核期间改本步原始正文或主计划对应步骤判 `not_converged`、主计划遗留实现问题照现有办法传入两路、整份第 2 部分回归全绿。

###### T35c：合入检查按步放行与按步失效（`git_ops` 与 hook 共用）
- **做什么**：在 `evaluate_plans_for_apply` 中靠文件头区分整份计划与单步文件：对单步文件只查主计划第 1 部分通过（含启用前已在途旧计划放行）、本步细节第 2 部分收敛且正文未改、主计划对应步骤原文与 `part1_sha256` 一致（`part1_sha256` 为空按不一致处理），不查其他步骤；整份计划走原路径。
- **输入**：T35a 的纯函数接口 + T35b 落库的单步 `plan_reviews` 记录 + `apply` 传入的 `plan_paths` / `note` / 任务书 `计划路径：`。
- **输出**：`git_ops.apply_task` 与 `principle_hook._check_apply_plan_gate` 自动按步放行与按步失效；改第 1 部分某步并重过第 1 部分后只拦受影响步骤（`part1_step_changed_after_review`），未改步骤照旧放行；改某步细节只拦该步；不新增派活拦截。
- **动哪些文件**：`src/agent_broker/plan_review.py`、`tests/test_plan_apply.py`、`tests/test_plan_gate_hook.py`。
- **怎么算做完**：先写失败测试再实现；覆盖第 1 步过审即可合入（第 2 步未写不拦）、改某步细节只拦该步、改第 1 部分某步并重过第 1 部分后只拦受影响步骤、`part1_sha256` 为空按不一致拦下、单步头非法拦下、已整份通过的旧计划原样放行、`plan_paths`/`note`/`计划路径：` 与 hook 行为一致；`pytest` 对应测试全绿。

###### T35d：单步状态查看、说明文档、规则仓与 skills 对齐及三问自查
- **做什么**：让 `plan-review status --plan <单步文件>` 能看到这一步过没过及主计划第 1 部分状态（查主计划行为不变，不新增 JSON 输出）；对齐 `README.md` 与 `PLANNER_GUIDE.md` 写法；按第三节清单修改规则仓条文、`AGENTS.md` 与 `claude/skills/{plan-review,plan-cycle}/` 并在使用者点头后同步；全部完成后对照计划做三问自查。
- **输入**：T35a–T35c 实测通过的文件格式与对外行为口径 + 现有说明文档、规则仓条文与 skills。
- **输出**：`plan-review status --plan <单步文件>` 能看本步过没过；`README.md` 与 `PLANNER_GUIDE.md` 对齐；规则仓更新并同步兄弟仓，规则校验与 `sync_rules.sh --check` 全通；产出对照计划三问自查记录。
- **动哪些文件**：`src/agent_broker/user_quotes.py`、`README.md`、`PLANNER_GUIDE.md`、`tests/test_user_quotes.py`、`tests/test_docs_commands.py`、`/Users/hft/Proj/01_shared_headers/rules/{backbone.md,01_collaboration_and_plan.md,02_execution_and_git.md,rule_dictionary.md}`、`/Users/hft/Proj/01_shared_headers/AGENTS.md`（及同步副本）、`/Users/hft/Proj/01_shared_headers/claude/skills/{plan-review,plan-cycle}/`、规则仓对应测试。
- **怎么算做完**：先写失败测试再实现单步状态查看；文档核对测试通过且 `mcp_server.py` 工具参数未变；规则仓改动经使用者点头，`rule_ids.py check`、`rule_dict_check.py`、规则仓单元测试与 `sync_rules.sh --check` 全通；`mcp` 仓计划审核回归测试与 `plan-check` 全过；完成对照计划三问自查，未经批准不提交推送。

##### 五、T35 对外行为变化清单（须交使用者逐条审，P9 / 规则第 244 条）

| # | 对象 | 改之前 | 改之后 |
|---|---|---|---|
| 1 | `create_task`（MCP 工具与 `runner.py`） | `plan_path` / `plan_part` 只按整份计划绑定 | 工具参数名与含义不变；`plan_path` 传入带 `主计划：` + `逻辑步骤：` 两行头的单步文件且 `plan_part=2` 时按单步绑定并记第 1 部分对应步骤指纹；单步文件传 `plan_part=1` 退回并说明正确写法 |
| 2 | 送审入口退回说法（`plan_submission.py`、`plan_review.py`） | 第 2 部分送审只查同一份文件的第 1 部分状态 | 单步文件送审第 2 部分改查主计划第 1 部分状态与对应步骤：主计划第 1 部分未通过或已改退回（`part1_not_passed`）；单步头认不出、主计划路径无效或找不到唯一对应步骤时退回（`invalid_declaration`）并说明正确写法 |
| 3 | 审第 2 部分任务书与结算（`plan_review.py`、`runner.py`） | 两路每次审整份第 2 部分；结算只比整份文件原始正文指纹 | 单步文件送审时，两路任务书写明只审本步细节、以主计划第 1 部分对应步骤和原则快照为准绳，主计划遗留实现问题照现有办法附上不加新要求；结算同时校验审核期间主计划对应步骤未改，被改判 `not_converged`；整份送审不变 |
| 4 | `worktree_action(action="apply")` 与合入前 hook（`git_ops.py`、`principle_hook.py`） | 只查整份计划的第 2 部分收敛与正文指纹 | 工具参数不变；指向单步文件时只查主计划第 1 部分通过、本步细节收敛且正文未改、主计划对应步骤原文与 `part1_sha256` 一致（为空按不一致处理），不查其他步骤；步骤改过或 `part1_sha256` 为空新增退回理由 `part1_step_changed_after_review`，单步头非法新增 `invalid_step_detail`；无两行头的整份计划照旧放行 |
| 5 | `agent-broker plan-review status`（命令行） | `--plan <路径>` 只按单份计划显示第 1、2 部分状态 | `--plan <单步文件>` 能看到这一步过没过（含本步或第 1 部分对应步骤是否改过）与主计划第 1 部分状态；`--plan <主计划>` 行为不变，不新增 JSON 输出 |
| 6 | 规则仓与 `claude/skills/`（T35d 经使用者点头后生效） | 规则第 154、175 条未要求逻辑步骤写明输入输出及第 2 部分按步拆文件；skills 按整份第 2 部分流转 | 第 1 部分逻辑步骤写明输入和输出，第 2 部分按步拆成一步一份独立细节文件、一步一审、审过定住、一步通过就可做、改第 1 部分某步只让受影响步骤失效，已整份通过的照旧有效 |

<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->
