# 对照计划三问自查（T27）

写于 2026-12-24。`mcp` 仓查的是主功能分支的 `c870743`，规则仓查的是 `f51e016`。

规则仓那一半由另一个任务查完，结论在 `/Users/hft/Proj/mcp/wip/principle_enforcement/reviews/t27_rules_selfcheck_t-7dc6d44406.md`，下面叫「规则仓报告」。

## 一、结论

- **要求都做了吗**：第 1 部分 14 步和快照 P1–P29 都有实现，也都有测试或者规则条文对应。上线那几步（合入、登记名单、打开三路）还没做，本来就要等使用者点头。
- **有没有多做**：没有发现改了方向的多做。有一个配置项写了却不起作用，有一处输出没列进行为变化清单，见第四节。
- **有没有偏差**：有 6 处程序和计划对不上，都用临时库复现过，见第五节。它们都只在打开三路以后才起作用，**不影响先合入代码，但要在打开三路之前修好**。最要紧的是前两处：规则库读不到时照样判通过；规则改了以后，旧结果照样沿用。
- **留给使用者定的**：见第六节。

这 6 处都会改变程序行为，照任务书没有自己改，等主会话定。

## 二、查了几轮

| 轮 | 查什么 | 查出什么 | 怎么处理 |
|---|---|---|---|
| 1 | 计划点名的测试在不在；新增的行里有没有锁和凭证；开关、送审入口、分路、判定、异议、原话、合入、考试的代码逐段对计划 | 第五节的 6 处；第四节的 2 处；5 处注释过时；两份说明文档少一句；启用清单几处进度过时 | 注释、文档、清单直接改。6 处偏差写了一次性的小程序逐个复现，只列出 |
| 2 | 补丁对着 `f51e016` 重新生成，手写段落逐句对条文；贴正文的字节数重新量 | 两个兄弟仓的手写段落写着「只有……才回使用者」，和改过的第 472 条对不上；字节表有 6 档变了 | 手写段落改了，启用清单的表换了 |
| 3 | 改过的地方从头再查一遍：过时说法全文搜索，本文写到的测试名逐个核对在不在，补丁在另一份副本上再套一次，全量测试 | 没有查出新东西。全量 1693 个通过、2 个失败，这 2 个是子代理环境不许嵌套调用命令行造成的 | 由主会话重跑那 2 个 |

计划点名的测试一共 456 个名字。391 个在 `mcp` 仓，36 个在规则仓。剩下 29 个里，25 个是 T28 按计划删掉或改名的，1 个只是一组名字的开头，1 个是计划里写明不该有的；还有 2 个是规则仓改了名、计划没跟上的（第七节）。

## 三、逐条对照表

「证据」一栏写的是测试名，都在 `tests/` 下，除非写明是规则仓。标「规则仓报告」的，直接引用那份结论。

### 第 1 部分 14 步

| 要求 | 实现位置 | 证据 | 偏差 |
|---|---|---|---|
| 1 拆规则：一条原则一条 | 规则仓 `57673bc`、`11bfd84`（T3、T4） | 规则仓报告；规则仓 `test_lock_rule_is_one_rule` | 无 |
| 2 编号，去标题（规则仓） | 规则仓 `rule_registry.json`、`rule_ids.py`（T2、T4） | 规则仓报告；规则仓 `test_title_forbidden`、`test_void_id_cannot_be_reused` | 无。第 438 条的说明指错，已在 `f51e016` 改好 |
| 2 提醒里贴出规则正文（T5） | `rule_dict.py` 的 `expand_rule_ids`、`render_reminder`；`principle_hook.py`；`rules.py` | `test_realistic_library_hook_pastes_every_body`、`test_denied_command_pastes_violated_rule_first`；对 `f51e016` 实量 17 处，全部贴全、都在上限内（`test_real_rule_library_pasting_measurement`） | 无 |
| 3 改掉对不上的旧规则 | 规则仓 T6 和收口提交 | 规则仓报告 | 6 类条文打架的问题已在 `f51e016` 改好；第 159 条和第 168 条相撞还在，见第六节 |
| 3 说明文档、三处补丁（T20–T23、T29） | `README.md`、`PLANNER_GUIDE.md`、`patches/` | `test_documented_commands_exist`、`test_documented_statuses_exist`、`test_documented_plan_markers_match_code`；补丁在两份全新副本上生成和试套 | 无 |
| 4 定一张表 | 规则仓 `rule_checks.md`；`rule_book.py` 的 `load_rule_book`、`rules_for`（T7） | `test_unlisted_rule_defaults_to_adversary_must_fix_both_parts`、`test_approved_only_for_exact_status_line`；`f51e016` 实读 177 条、反方 31 条、必须改 29 条、第 2 部分反方 0 条 | 无。表还是「待使用者定」，符合计划 |
| 5 程序先查 | `plan_text.py` 的 `evaluate_part1`（T1）；`plan_submission.py` 的 `gate_submission`（T9）；`runner.py` 的 `_run_turn_impl` | `test_limit_3000_boundary`、`test_part1_over_limit_returned_without_running_reviewers`、`test_part1_with_filename_returned`、`test_precheck_runs_every_round`、`test_precheck_uses_same_counter_as_cli` | 偏差 6：计划文件不是 UTF-8 编码时不查 |
| 6 两路正向 | `router.py` 的 `route_lanes`（T10）；`plan_lanes.py` 的正向任务书和核对（T11） | `test_forward_prefers_opus_and_neon`、`test_p1_without_trigger_reasked`、`test_forward_violation_checked_same_way` | 无 |
| 7 反方查原则 | `plan_lanes.py` 的反方任务书、回答核对、补答（T11）；`rule_book.py` 的 `export_copy` | `test_adversary_brief_has_ids_and_paths_not_bodies`、`test_quote_from_other_rule_rejected`、`test_checked_sections_must_exist`、`test_reask_only_missing_items`、`test_reask_limit_then_lane_invalid`、`test_all_snapshot_items_listed` | 偏差 1：规则库读不到时，反方一条规则都不查 |
| 8 怎样算通过 | `plan_lanes.py` 的 `judge_finding`、`judge_round`；`plan_triple.py` 的 `run_triple_turn`、`settle_round`；`db.py` 的 `finalize_triple_round`（T10、T12） | `test_forward_reported_must_fix_blocks`、`test_missing_lane_never_converges`、`test_failed_lane_replaced_others_kept`、`test_round_cap_3_and_6`、`test_rounds_reset_after_converged` | 偏差 1、2 |
| 9 提异议 | `plan_objection.py`（T13） | `test_part1_objection_always_goes_to_user`、`test_rejected_objection_cannot_be_repeated`、`test_part2_finding_refused_for_objection` | 偏差 3：询问太长时使用者看不全 |
| 9 原话放行、定异议、继续审 | `user_quotes.py` 的 `waive`、`decide`、`continue_round`（T14） | `test_quote_found_in_human_message`、`test_generic_consent_rejected_for_waive`、`test_checker_is_not_author_nor_fable`、`test_continue_refused_when_message_predates_notice`、`test_decide_side_read_by_checker_not_author` | 偏差 4、5 |
| 10 实现问题留给第 2 部分 | `plan_triple.py` 的 `impl_questions_for_plan`；`runner.py` 的 `_build_plan_review_section`；`plan_review.py` 的 `build_plan_review_prompt_section`（T12、T28） | `test_impl_question_in_part1_recorded_not_blocking`、`test_part2_dual_prompt_receives_part1_impl_questions`、`test_part2_dual_prompt_unchanged_when_no_impl_questions` | 无 |
| 11 第 1 部分没通过，不收第 2 部分、不合入 | `plan_review.py` 的 `query_plan_part_state`、`evaluate_plans_for_apply`；`plan_submission.py` 的 `gate_submission`（T8、T9、T15、T28） | `test_part2_refused_when_part1_missing_or_not_passed_or_changed`、`test_triple_plan_apply_requires_part1_passed`、`test_implement_and_test_tasks_never_blocked`、`test_part2_accepted_after_status_only_edit` | 无。启用前审过、没存指纹的查不出改没改过，计划第十二节已写明 |
| 12 考试 | `plan_exam.py`、`periodic_exam.py`、`exam_data/`（T0、T16–T18）；`exam_report.md`（T25、T26） | `test_program_must_pass_and_be_complete`、`test_enable_requires_three_approved_families`、`test_exam_bank_scores_do_not_control_usability`、`test_periodic_exam_disabled_by_default_does_nothing` | 无。41 道题里 36 道的答案要照新条文重核，程序题 20 道都在内，计划排在 U2b |
| 13 启用 | `plan_review.py` 的 `scheme_for_plan`、`check_triple_enable_preconditions`、`backfill_part1_baseline`；`cli.py` 的 `_cmd_plan_gate`（T8、T28） | `test_default_scheme_is_legacy`、`test_every_route_to_triple_on_runs_the_enable_check`、`test_pre_enable_plan_next_part1_submission_uses_triple`、`test_enable_backfills_part1_baseline` | 无。还没打开，等使用者点头 |
| 14 三问自查 | 本文；规则仓报告 | — | 无 |

另外两个支撑步骤：

| 步骤 | 实现位置 | 证据 | 偏差 |
|---|---|---|---|
| T19 统计和展示 | `analytics.py`、`dashboard.py`、`cli.py` 的 `plan-review status` | `test_triple_rounds_counted_separately`、`test_dual_only_output_unchanged`、`test_status_finds_plan_without_triple_rows` | 无 |
| T24 整体验收 | `tests/test_plan_triple_e2e.py` | 15 个场景的用例；`test_s5_no_new_lock_in_added_lines` | 无。但这些场景没有盖到第五节的 6 处 |

### 任务书点名要核的几件事

| 核什么 | 结果 | 证据 |
|---|---|---|
| 三路开关默认关着，关着时两路照旧 | 对。没有这个设置时按两路算；关着时不查第 1 部分、不取实现问题清单、不读通知表 | `test_default_scheme_is_legacy`、`test_total_switch_off_means_legacy`、`test_legacy_plan_not_checked`、`test_legacy_plan_apply_unchanged`；`tests/test_dual_review.py` 从基线到现在一行没改 |
| 只有审第 1 部分走三路 | 对。五处入口都限定第 1 部分；代码里搜不到第 2 部分反方、自动核对、事后报告 | `test_part2_always_legacy_even_when_triple_enabled`、`test_run_triple_turn_only_takes_part1`、`test_code_review_with_source_task_still_dual` |
| 名字不算、文件名算 | 对，和第 168、152 条一致。实测：单写一个告警名不退回，写 `README.md` 退回 | `test_names_and_plain_inline_code_allowed`、`test_each_violation_kind_flagged` |
| 「原话」类命令都要附原话 | 对。放行、定异议、继续审都到对话记录里核对。登记能用的模型只查原话不为空，不去对话记录核对，这是计划写明的 | `test_program_brief_never_counts_in_waive_continue_decide`、`test_approve_rejects_empty_quote_and_revoke_removes_eligibility` |
| 没有新加锁 | 对。新增的行全搜过，没有 `mutex`、`threading.Lock`、文件锁或占用式写法。有一处要说明：真实宿主检查用的小脚本（`host_probe.py`）会用「文件不存在才新建」留一个标记，只为让它只触发一次，谁也不等谁，不是锁 | `test_s5_no_new_lock_in_added_lines` |
| 没有写进凭证 | 对。唯一像密钥的一处是过滤凭证的测试自己编的假样本 | 按常见凭证样式全搜；`test_credentials_filtered_before_storing_and_checking` |
| 定期再考默认关；启用不看考试成绩 | 对。启用只看三样：程序题全过、名单排得出三路、表已定稿 | `test_periodic_exam_disabled_by_default_does_nothing`、`test_enable_ignores_failed_or_unfinished_models_when_three_can_arrange`、`test_enable_triple_refused_without_exam_or_approved_table` |

### 快照 P1–P29

| 条 | 要求 | 实现位置 | 证据 | 偏差 |
|---|---|---|---|---|
| P1 | 技术细节出现一处就退回 | `plan_text.py` 的 `check_part1`；第 168 条 | `test_each_violation_kind_flagged`、`test_previous_draft_rejected` | 换成中文说的靠反方查，计划写明；偏差 6 |
| P2 | 实现问题不算没通过，留给第 2 部分 | 同第 10 步 | `test_impl_question_in_part1_recorded_not_blocking` | 无 |
| P3 | 规则只有编号和正文，反方自己读原文 | 规则仓；`plan_lanes.py` | `test_adversary_brief_has_ids_and_paths_not_bodies` | 偏差 1 |
| P4 | 一页 3000 字，用同一个工具数 | `plan_text.py` 的 `count_chars`；`plan-count` 命令 | `test_count_only_han_letters_digits`、`test_brief_word_count_from_same_counter`；本计划实数 3000 | 无 |
| P5 | 启用后使用者不用敲口令 | 检查都在送审、合入的流程里自动做 | `test_precheck_runs_every_round` | 无 |
| P6 | 三路分工固定，自动分路里没有 Fable | `router.py` 的 `route_lanes` | `test_fable_never_selected`、`test_three_distinct_families` | 无 |
| P7 | 逻辑问题要讲怎么发生，原则违反不用 | `plan_lanes.py` 的回答核对 | `test_p1_without_trigger_reasked`、`test_p1_without_trigger_not_counted` | 无 |
| P8 | 只有第 1 部分三路，不分新旧计划 | `plan_review.py` 的 `scheme_for_plan` | `test_part2_always_legacy_even_when_triple_enabled`、`test_apply_blocks_in_flight_plan_without_part1_review_after_enable` | 无 |
| P9 | 不加锁；不经批准不提交、不改全局文件 | 全部新代码；补丁只备好 | `test_s5_no_new_lock_in_added_lines`；原文件前后指纹一致 | 无 |
| P10 | 只拦合入，不拦派活 | `plan_submission.py`、`plan_review.py` | `test_implement_and_test_tasks_never_blocked` | 无 |
| P11 | 编号不改、不重用 | 规则仓 `rule_ids.py` | 规则仓报告 | 无 |
| P12 | 笼统的授权不能用来放行 | `user_quotes.py` 的 `is_generic_consent` | `test_generic_consent_rejected_for_waive` | 无 |
| P13 | 审第 1 部分以规则库为准 | `rule_book.py`；第 463 条 | `test_lane_context_and_brief_use_the_real_rule_book`；规则仓报告 | 偏差 1、2 |
| P14 | 轻重照表，作废重跑不占轮次 | `judge_round`、`finalize_triple_round` | `test_not_must_fix_violation_does_not_block`、`test_incomplete_round_not_counted` | 无 |
| P15 | 只改写法的作者直接改，动方向的回使用者 | 第 465、41 条 | 规则仓报告。由主会话照规则做，程序不判断，计划写明 | 无 |
| P16 | 原因要有证据 | 计划第 1 部分 | 不涉及代码 | 无 |
| P17 | 单列口径复述 | 计划第 1 部分；快照条目全交反方查 | `test_all_snapshot_items_listed` | 无 |
| P18 | 大白话 | 说明文档、启用清单、每种状态的说明 | `test_every_status_has_plain_words` | 无 |
| P19 | 程序数得出来的由程序查 | `plan-count`、`plan-check` 命令 | `test_cli_works_inside_worker_and_reads_workspace_source` | 无 |
| P20 | 表、规则、能用的模型由使用者定 | `plan_exam.py` 的 `approve_models`；启用检查 | `test_enable_triple_refused_without_exam_or_approved_table` | 无 |
| P21 | 第 1 部分的异议每条交使用者；第 2 部分还在收敛就不找 | `plan_objection.py`；第 51、307 条 | `test_part1_objection_always_goes_to_user`、`test_part2_does_not_hit_triple_round_cap` | 偏差 3、4、5 |
| P22 | 要有原话，并由作者以外的一方核对 | `user_quotes.py` | `test_checker_is_not_author_nor_fable`、`test_pasted_ai_handoff_saying_user_agreed_not_released` | 无 |
| P23 | 每道检查先写会失败的测试 | `tests/` | 计划点名的测试都在（第二节） | 第五节的 6 处没有测试，修的时候要先补 |
| P24 | 说明文档跟着改 | `README.md`、`PLANNER_GUIDE.md`、`patches/` | `test_documented_commands_exist` | 无 |
| P25 | 第 68 条只管代码里出错 | 第 68 条；认规则意思的结论单独记 | `test_rule_68_finding_treated_as_settled`、`test_meaning_binding_survives_text_change` | 无 |
| P26 | 名字不算，文件名算 | `plan_text.py`；第 168 条 | `test_names_and_plain_inline_code_allowed`、`test_inline_code_with_real_detail_still_rejected` | 无 |
| P27 | 用真实问题考一次，能用的由使用者定，不再自动考 | `plan_exam.py`、`periodic_exam.py`、`exam_report.md` | `test_new_model_id_unusable_until_approved`、`test_fable_approved_never_enters_routing_or_checkers` | 无 |
| P28 | 一条原则一条 | 规则仓 `57673bc`、`11bfd84` | 规则仓报告 | 无 |
| P29 | 条文不点名审核模型 | 规则仓 `150d4a4`、`6c73284`；补丁手写段落 | 规则仓报告 | 规则库内无；库外两个技能见第六节 |

## 四、多做的

| 在哪 | 是什么 | 建议 |
|---|---|---|
| `config.py` 的 `max_lane_families` | 计划第十节列了这个配置（每一路最多换几个家族），程序读了、也会检查写得对不对，但分路时从来不看它。写了不起作用 | 删掉，或者接上。不写时的效果和计划一致 |
| `runner.py` 的清理命令 | 输出多了一项 `pruned_plan_inputs`（清了几份送审副本），关着开关也有 | 有用，留着。计划第九节漏列，补一行 |

规则仓的多做见规则仓报告，结论是没有该删的。

## 五、偏差和没解决的问题

6 处都用临时库和假模型复现过，都只在打开三路以后才会碰到。建议在 U5 之前修好，每处先写会失败的测试。

1. **规则库读不到，照样判通过**（最要紧）
   - 在哪：`plan_triple.py` 的 `_load_rule_book`、`run_triple_turn`。
   - 怎么发生：打开三路以后，规则仓被搬走、改名，或者读的时候出错，程序只当「没有规则」。反方拿到的清单里一条规则都没有，只答原则快照，三路都算有效，结果是通过。没有任何提示。
   - 和计划哪里对不上：第 7 步要反方逐条查规则。
   - 为什么测试没发现：`tests/test_plan_triple.py` 的夹具本来就没配规则仓，里面断言通过的用例走的正是这条路。
   - 建议：读不到规则库，或者审第 1 部分的反方清单是空的，就不派模型，这一轮不算数，写通知告诉使用者。夹具要配上规则仓。

2. **规则改了，上一轮留下的旧结果照样沿用**
   - 在哪：`run_triple_turn` 存审核材料时，没有把规则仓的提交号和表的指纹存进去。库里 `rules_commit`、`table_sha256` 两栏一直是空的；`db.py` 的 `find_reusable_lanes` 碰到空的就不比。
   - 怎么发生：一轮三路没凑齐，正向第一路的结果留着；这时规则改了；同一份计划重新送审，程序只补跑缺的两路，正向第一路仍用照旧规则答的结果，整轮判通过。
   - 和计划哪里对不上：4.6「读到的提交号写进每一轮审核记录」，4.7「只从同规则提交的记录沿用」。
   - 建议：把两栏存上，沿用时提交号为空或不同都不沿用。

3. **通知太长会被截掉，却标成已经转告**
   - 在哪：`principle_hook.py` 的 `_take_plan_notices`。
   - 怎么发生：一次最多取 5 条通知，合起来只留前 4000 个字，但 5 条都标成已转告。几条异议合成一次询问时很容易超。后面的问题、后面的通知，使用者看不到，也不会再贴。
   - 和计划哪里对不上：P21「没有一条异议在使用者没看过的情况下结案」。提异议的命令当场会把询问全文打印给主会话，所以不是一定丢，但不能靠它。
   - 建议：放不下的那几条不标，留到下次；单独一条就超长的，写明还有多少、去哪里看全文。

4. **使用者没说「从哪一轮起管」，会被再问一次**
   - 在哪：`user_quotes.py` 的 `_verify_decide_quote`。
   - 怎么发生：使用者判「规则没管到或没写清」，照询问里写的「不说就从下一轮送审起管」没有提轮次。程序却当成没说全，请使用者再答一次。
   - 和计划哪里对不上：4.10「使用者没说的，按从下一轮送审算」。
   - 建议：这一项读出来是空的，就填下一轮。

5. **使用者说从当前这一轮起管，也收下了**
   - 在哪：同上，读出来的轮次只存文字，没有拿去和当前轮次比。
   - 怎么发生：审到第 1 轮时，回答里写「从第 1 轮送审起管」，照样登记成功。
   - 和计划哪里对不上：4.10「说了当前轮或更早的算读不出」。
   - 建议：让核对模型另给一个轮次数字，不晚于当前轮的就再问一次。

6. **计划文件不是 UTF-8 编码时，程序检查被跳过**（较轻）
   - 在哪：`plan_submission.py` 的 `gate_submission`，读不出来就按「不检查」放行。
   - 怎么发生：文件里混进一个坏字节，就不查字数和文件名，直接派模型。不会判通过，但实测白派了 14 次，最后报「三路凑不齐」，看不出真正原因。
   - 和计划哪里对不上：第 5 步「每一轮都查」。
   - 建议：读不出来就退回，写明文件编码不对。

**还没用真实模型跑过的**，计划本来就排在 U6 或者第一次用到时：三路完整跑一次、异议复核、原话核对。`agy` 结束时的提醒最多能送多长，也还没量到。

## 六、留给使用者定的

都写进了启用清单第八节：

- **第 159 条和第 168 条相撞**（第 16 项）：要改 `doc/` 的计划得在第 1 部分附改动表，表里写文件名会被程序退回。
- **第 168 条的范围**（第 11 项）：要不要写明只管原则快照之前。
- **第 216、379 条**（第 7 项）：机密放在哪里，以哪一条为准。
- **四条意思有变的规则**（第 17 项）：第 325、327、400、100 条，请使用者知道。
- **两个技能**（第 18 项）：`plan-cycle`、`plan-w-codex` 还写着交 Codex 审计划。
- **P21 里还没写进规则库的四条口径**（第 10 项）。

## 七、计划和规则仓里要跟着改的地方

由主会话处理，这一步没有动：

- 计划里「现在是 `11bfd84`」的地方顺延到 `f51e016`，收口提交从 5 个变 6 个，6.1 的取提交命令补上 `f51e016`。
- 计划 1.4、T5、T24、第九节的字节表，有 6 档变了：找使用者拍板 8,843；提交、推送前 3,922；压缩之后 3,801；写计划开场 34,059；只读调查开场 15,583；三种审核开场 14,122。被拒命令里 `pkill -f` 是 7,696，署名行是 3,908。
- 计划里的 `test_rules_scoped_by_scheme`、`test_no_ladder_wording_left_for_triple`，规则仓已改名为 `test_rules_scoped_by_review_step`、`test_part1_rules_have_no_two_lane_wording`。
- 计划第九节漏列 `pruned_plan_inputs`。
- 规则仓自己的 `AGENTS.md` 第 69 行还写着「只有要动……才回使用者」，和改过的第 472 条对不上，建议照补丁里的新写法改。
