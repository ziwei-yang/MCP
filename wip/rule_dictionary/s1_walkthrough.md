---

## Part B — Checks, clause mapping, and the 10-scenario walkthrough

### B1. Check items (a)–(e) as written; byte counts are hand estimates

| Check | Result |
|---|---|
| (a) Bold text | Every bold phrase is the first bold phrase of a source list item. I bolded no headings, nothing from `AGENTS.md`, nothing from `doc/05`, and nothing in `notes`. Quoted excerpts in 「」 have the source's inner bold removed. |
| (b) Coverage | 120 of 120 clauses are mapped (table B2), so `unmapped` is empty. |
| (c) Attributes | Each entry uses only `id`, `triggers`, `roles`, `block_first` and `attach_tldr`. `block_first="true"` appears only on `edit_code`, `dispatch` and `git_commit`. Each `deny[].entry` points to a real id. |
| (d) Forbidden markers | No `## TL;DR`, no `principle-card`, and the string `TL;DR` doesn't appear anywhere. |
| (e) Sizes | Index about 1.8 KB (limit 2,200). Largest entries: `writing` about 1.6 KB, `plan_request` about 1.5 KB, `host_safety` about 1.5 KB; the rest are under 1.4 KB (limit 1,900). Biggest per-role total: `implement` / `test` have 4 entries, about 5.5 KB (limit 8,192). |

**Things for you to decide:**
1. `roles=""` is empty on `dispatch`, `git_commit`, `compact_resume` and `user_correction`. §2.2 only says an empty value is allowed for `triggers`, so the checker needs to accept an empty `roles` too, or drop the attribute on those entries.
2. "The four real failure types" in S1 (3) aren't listed anywhere in the plan. I used four from Part 1: the small-script edit, forgetting after compaction, subagents getting no rule text, and saying "done" without the self-check.
3. Line numbers in B2 are `websocket_pb` line numbers. Subtract 2 for `01_shared_headers`.

### B2. Where each of the 120 clauses goes (source line → entry id)

**`01_collaboration_and_plan.md` (47)**
- 19, 20, 24, 31 → `plan_request`
- 28 → `review`, `ask_user`; 29, 30 → `review`
- 35 → `debug`, `dispatch`, `user_correction`
- 36 → `plan_request`, `debug`, `ask_user`, `compact_resume`
- 37 → `plan_request`, `user_correction`; 38 → `debug`, `user_correction`
- 39 → `edit_code`, `write_test`; 40 → `edit_code`, `ask_user`; 41 → `edit_code`
- 42, 44 → `ask_user`; 43 → `plan_request`, `ask_user`; 45 → `plan_request`
- 46 → `plan_request`, `git_commit`, `compact_resume`
- 50 → `user_correction`; 51 → `compact_resume`; 52 → `deliver`, `compact_resume`
- 53 → `debug`, `deliver`; 54 → `debug`
- 58, 59, 60, 61, 62, 65 → `writing`; 66 → `writing`, `deliver`; 64 → `plan_request`, `ask_user`
- 70–77, 81, 82 → `plan_request`
- 78 → `edit_code`, `writing`; 79 → `writing`; 80 → `review`
- 86 → `user_correction`; 87 → `host_safety`, `compact_resume`, `user_correction`

**`02_execution_and_git.md` (41)**
- 9 → `edit_code`, `debug`, `write_test`; 10, 11 → `edit_code`, `write_test`
- 12 → `write_test`, `user_correction`; 13 → `write_test`
- 14 → `edit_code`, `write_test`, `host_safety`; 15 → `edit_code`
- 16 → `debug`, `git_commit`
- 22, 23, 24 → `deliver`
- 30 → `debug`, `write_test`, `dispatch`, `git_commit`
- 31 → `dispatch`, `deliver`, `delete`; 32 → `write_test`, `deliver`, `delete`; 33 → `dispatch`, `delete`
- 39–43, 45–51 → `dispatch`
- 52–61 → `review`
- 62 → `write_test`, `deliver`, `host_safety`
- 70, 71, 74 → `git_commit`

**`03_safety_principles.md` (13)**
- 9–27, all 13 → `host_safety`
- also: 25 → `debug`; 26 → `debug`, `deliver`; 9 → `delete`

**`writing_and_glossary.md` (19)**
- 11–14, 25–35 → `writing`
- 18–21 → `plan_request`
- 27 → also `compact_resume`

### B3. Ten scenarios, looking up only the entry that fires

| # | Scenario | What delivers the entry | What the entry alone tells the AI to do | Enough? |
|---|---|---|---|---|
| 1 | Failure 1: change `> 18` to `> 19` in a script | `edit_code` (rejected once on first edit, with the design-principles summary attached) | Behavior change, so write a plan first and the `failing test` before the fix. Build edge-case inputs densely around the boundary (17 / 18 / 19 / 20), not just 19. Don't make tests pass by avoiding legal inputs. | Yes |
| 2 | Failure 2: long AGY or Claude session after compaction | Claude: `compact_resume` on the compact event. AGY: the index is always loaded in `AGENTS.md`, and the next action re-shows its entry once the reshow window has passed. | Re-read the plan's principle snapshot. Look back at the last progress diagram or `wip/HANDOFF.md`. Re-verify anything without a source. Then look up the action at hand. | Yes |
| 3 | Failure 3: subagent starts with only rule file names | Role preamble: `implement` / `test` get `edit_code`, `write_test`, `deliver`, `delete` | The subagent has the bold clauses and file pointers for editing, testing, delivering and deleting. | Yes |
| 4 | Failure 4: says "done" without self-checking | `stop_after_edit` → `deliver` + `writing` | Run the three questions against code, test output and disk until a full round finds nothing. Attach the self-check record. List outward behavior changes separately. Don't report while background jobs are still running. Remove isolated workspaces. Use plain wording. | Yes |
| 5 | Dispatching a subagent | `dispatch` (rejected once) | Confirm it fits one of the 4 allowed cases. Brief must include the principle snapshot, hard rules and deliverables. Copy the delete red-line text word for word. One step per task, reads separate from edits. Dispatch directly without checking quota. | Yes |
| 6 | Sending for review or reading review results | No hook. Main session finds it in the index; review roles get `review` in their preamble. | Review against the principle snapshot. Any P0 or P1 must show how it would trigger in production. Converged means 0 P0 and 0 P1. Round limit is 3, or 6 for large changes. If not converged, report the trend and ask the user. | Yes, but depends on the index |
| 7 | Deleting: `rm -rf "$DIR"/x` | `deny` `rm_literal_abs` → `delete` | Path must start with a literal absolute prefix, variables only after it. `ls` the target first. Never inside `bash -c`, a function or a loop. | Yes |
| 8 | Touching a production host: `pkill -f mkt_archiverd` | `deny` `kill_by_cmdline` → `host_safety` | Target only by PID or exact unit name. Never touch production without approval. Don't use `sudo` on your own. | Yes for commands. Other prod actions (for example restarting over ssh) only have the index. |
| 9 | Drawing a progress diagram | `stop_after_edit` → `writing` (or via the index) | Look back at the last diagram first. Fixed layout and 4 status icons. No wide trees inside code blocks. | Yes |
| 10 | User points out a problem | No hook; index → `user_correction` | Check the docs first. Review the whole plan from the top against the design doc, not just reply "got it". Find the root cause. Pin the decision with a test. | Yes, but depends on the index |

**Remaining gap:** scenarios 6, 10, and production actions that aren't plain commands rely only on the always-loaded index; no hook fires for them. That fits the plan's scope (P6 only blocks commands a machine can identify), but it should be shown to you as a known limit when you review.
