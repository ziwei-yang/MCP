# Agent Broker — Planner Quick Guide

Use `agent-broker` MCP to delegate subagent work across engines/accounts with real-time quota routing, git worktree isolation, and review gating.

## Core Protocol (Scheme B+)

1. **Do NOT use native subagent tools** (`Agent`, `Task`, `invoke_subagent`, `define_subagent`) when delegating work — they are blocked by PreToolUse hooks. Use `agent-broker` instead.
2. **Create a task** via MCP `create_task(role, prompt, workdir, title=..., caller=..., step=..., ...)`:
   - Read-only roles: `explore` (`large_context` pool: 1M-context Neon-High / Claude Opus / MiniMax-M4 first), `review` (`review` pool: automatic dual-model parallel review picking the top 2 distinct models in order **Codex → MiniMax-M4 → Opus / Neon**, gracefully degrading to 1 when only 1 model is available; legacy aliases `plan_review` / `code_review` route identically to `review`)
   - Write roles (isolated git worktree): `implement`, `test`
   - Explicit user-invoked planning role (isolated git worktree, **NEVER auto-invoked by main conversation**): `planner` — only call when the user explicitly asks to spawn a Planner subagent. Must pass both an explicit user-chosen `worker` (`"fable"` or `"neon"`, effort `high`; default routing disabled) and a single `plan_stage` (`"part1_logic"` for Part 1 logical steps only OR `"part2_tech"` for Part 2 technical details only — never both in one call). Ignores all planner reserve lines (stops only at 100% exhausted or 429 cooldown), allows dirty main working trees, and enforces a mandatory refusal gate if Goal or Direction is incomplete. Configured via `~/.config/agent-broker/planner_policy.yaml`. Already-running legacy MCP sessions can launch it without restarting via CLI `agent-broker create-task --role planner --worker fable|neon --plan-stage part1_logic|part2_tech --workdir <repo> --prompt-file <brief.md>` (then run the returned `agent-broker run` and read results via MCP `get_result`).
   - Optional `title`: concise human-readable goal/topic displayed in progress logs and as fallback when `caller` is empty.
   - Optional `caller`: parent conversation topic shown directly in the tmux subagent status bar (up to 96 cols; auto-detected as `W{win}:{project}` if omitted), e.g. `採樣層 Issue 030` or `hft_zwy/026`.
   - Optional `step`: technical plan step and total progress highlighted as `[step]` in the tmux status bar, e.g. `T4 4/6` or `S2 2/12`. **Always pass `step` for `implement` tasks** (and for `review`/`test` tied to a plan step); if calling from an older MCP session without `step`, include `T4(4/6)` inside `caller` (automatically de-duplicated if both contain the same token).
   - Optional `worker`: explicitly pin routing to a `worker_id` (e.g. `minimax_acc01`, `codex_acc01`) or `driver` name (e.g. `minimax`, `codex`, `claude`, `kimi`, `agy`). Passing `worker="..."` (or CLI `agent-broker run <task_id> <turn_id> --worker <driver|worker_id>`, which also works from pre-existing MCP sessions without restarting) overrides default `roles_allowed`/pool filters so you can explicitly run or evaluate any capable worker on any role (still enforcing read-only tool isolation, quota, and concurrency checks). Explicit `worker="fable"` (or `"fable_planner_acc01"`) is also allowed on `review` (incl. `plan_review`/`code_review`), `explore`, and `test` **ONLY when explicitly requested by the user** (NEVER auto-invoked by the main conversation or default routing; bypasses reserve lines and stops only at 100% or 429; `implement` stays strictly forbidden for Fable).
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
   - For non-trivial / multi-step tasks, run a `review` task (auto dual-review: **Codex + MiniMax-M4**, fallback Opus / Neon) during planning to lock down goals, architecture, and deterministic steps.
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
