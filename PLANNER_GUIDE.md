# Agent Broker — Planner Quick Guide

Use `agent-broker` MCP to delegate subagent work across engines/accounts with real-time quota routing, git worktree isolation, and review gating.

## Core Protocol (Scheme B+)

1. **Do NOT use native subagent tools** (`Agent`, `Task`, `invoke_subagent`, `define_subagent`) when delegating work — they are blocked by PreToolUse hooks. Use `agent-broker` instead.
2. **Create a task** via MCP `create_task(role, prompt, workdir, title=..., caller=..., ...)`:
   - Read-only roles: `explore` (`large_context` pool: 1M-context Neon-High / Claude Opus / MiniMax-M4 first), `review` (`review` pool: automatic dual-model parallel review picking the top 2 distinct models in order **Codex → MiniMax-M4 → Opus / Neon**, gracefully degrading to 1 when only 1 model is available; legacy aliases `plan_review` / `code_review` route identically to `review`)
   - Write roles (isolated git worktree): `implement`, `test`
   - Optional `title`: concise human-readable goal/topic displayed in tmux subagent rows and progress logs (recommended whenever the prompt starts with context or instructions; otherwise derived from the first non-boilerplate prompt line).
   - Optional `caller`: override the auto-detected caller label (by default auto-detected from `$TMUX_PANE` window index/title, `workdir` project name, and parent planner process/model, e.g. `W5:mcp(Neon)`).
   - Optional `worker`: explicitly pin routing to a `worker_id` (e.g. `minimax_acc01`, `codex_acc01`) or `driver` name (e.g. `minimax`, `codex`, `claude`, `kimi`, `agy`). Passing `worker="..."` (or CLI `agent-broker run <task_id> <turn_id> --worker <driver|worker_id>`, which also works from pre-existing MCP sessions without restarting) overrides default `roles_allowed`/pool filters so you can explicitly run or evaluate any capable worker on any role (still enforcing read-only tool isolation, quota, and concurrency checks).
   - For `code_review` of a write task, pass `source_task_id` (and optional `source_turn_id`) so the review binds to the immutable patch artifact.
3. **Run asynchronously in background shell (NO polling)**:
   - Execute the returned `run_command` (`agent-broker run <task_id> <turn_id>`) using your native background shell / task runner.
   - End your turn or continue other work; wait for the background completion notification. Never sleep/poll in a loop.
4. **Read result / continue / cancel**:
   - Call `get_result(task_id)` for structured summary (`conclusion`, `worker_id`, `session_context`, `changed_files`, `patch_sha256`, `review_verdict`, `log_path`).
   - For `review` tasks, `agent-broker` injects a closing hygiene prompt asking the reviewer to report context health and recommend `reuse_same_reviewer` vs `new_reviewer`; use that advice together with `summary.session_context` to decide whether to continue with `reply_task` or open a fresh `create_task(role="review")`.
   - Call `reply_task(task_id, expected_turn_id, prompt)` to continue the same worker session, then run the returned `agent-broker run <task_id> <next_turn_id>` in the background.
   - Call `cancel_task(task_id)` to abort a stuck or unneeded task.
5. **Merge write tasks (Plan Review First, Optional Code Review)**:
   - Write tasks never modify the user's main working tree directly.
   - For non-trivial / multi-step tasks, run a `review` task (auto dual-review: **Codex + MiniMax-M4**, fallback Opus / Neon) during planning to lock down goals, architecture, and deterministic steps.
   - After `implement` / `test` completes and tests pass, `code_review` is **optional and OFF by default** — call `worktree_action(task_id, action="apply", require_review_match=False)` to merge to the main repo (or `action="discard"` to drop it).
   - For critical / HFT production code or whenever the user explicitly asks for code review, run a `code_review` task bound to `source_task_id`, wait for `review_verdict == "approved"`, and enforce `worktree_action(task_id, action="apply", require_review_match=True)`.
   - If `apply` reports a conflict, inspect and resolve it, then call `worktree_action(task_id, action="resolve_conflict", resolution="applied" | "aborted")`.

## Quota, Safety & Hygiene

- **Dispatch directly — never worry about quota or capacity**: only focus on choosing the right `role` and calling `create_task`; do NOT pre-check `engine_status` or self-throttle. `agent-broker` handles quota protection, load-balancing, and fallback automatically. Only call `engine_status(refresh=True)` (0-token cloud probe) if routing actually returns `quota_blocked` or `auth_error`, and report the exact status to the user.
- Never paste raw secrets/tokens into task prompts, and never bypass the review gate unless the user explicitly instructs you to.
- You may launch multiple independent read-only tasks (`explore` / `review`) in parallel via separate `create_task` + background `agent-broker run` calls.
