# agent-broker

Local, vendor-agnostic, **multi-engine × multi-account Subagent Broker** (MCP + native background shell auto-wakeup) for Claude Code, Antigravity (`agy` / Neo), Codex, and future CLI planners/workers.

- Architecture & spec: [REQUIREMENTS.md](./REQUIREMENTS.md)
- Verified CLI contracts: [STAGE0_CONTRACT.md](./STAGE0_CONTRACT.md)
- Concise prompt card for Planner AIs: [PLANNER_GUIDE.md](./PLANNER_GUIDE.md)

## How It Works (Scheme B+)

1. **MCP Server (`agent-broker-mcp`)** exposes 7 lightweight control-plane tools (`create_task`, `reply_task`, `get_result`, `list_tasks`, `cancel_task`, `worktree_action`, `engine_status`). When running inside a worker (`AGENT_BROKER_WORKER=1`), it exposes **0 tools** to prevent recursive nesting.
2. **CLI Runner (`agent-broker run <task_id> <turn_id>`)** is launched by the Planner via its native background shell so the host automatically wakes the Planner on completion (no polling).
3. **Real-Time 0-Token Quota Routing** probes cloud remaining quotas (`agy`, `claude`, `codex`) with 3-minute TTL caching, fail-closed planner protection, hardcoded Fable ban, 429 cooldown fallback, and guaranteed review slots.
4. **Isolated Git Worktree + Review Gate**: every write task runs in a clean worktree pinned to `base_oid`, produces an immutable patch artifact (`patch.diff` + `manifest.json` + `post_files/`), and requires a matching `approved` `code_review` before `worktree_action("apply")` merges it into the main repo with crash-recoverable journaling.

## Daily Commands

```bash
# Check real-time remaining quota & worker eligibility (0 tokens)
agent-broker status --refresh

# List recent tasks
agent-broker list

# Garbage-collect expired logs, worktrees, and artifacts
agent-broker gc

# Temporarily bypass native-subagent PreToolUse block in a debug session
AGENT_BROKER_ALLOW_NATIVE_SUBAGENT=1 claude
AGENT_BROKER_ALLOW_NATIVE_SUBAGENT=1 agy
```

## Installed Locations

- Binaries (symlinks to `.venv/bin/`):
  - `~/.local/bin/agent-broker`
  - `~/.local/bin/agent-broker-mcp`
- Config (mode `0600`): `~/.config/agent-broker/config.yaml`
- State / SQLite / worktrees / artifacts / logs: `~/.local/state/agent-broker/`
- MCP registrations:
  - Claude Code: `~/.claude.json` (`claude mcp list`)
  - Antigravity (`agy`): `~/.gemini/config/mcp_config.json` (`agy mcp list`)
- Anti-native-subagent `PreToolUse` hooks:
  - Claude Code: `~/.claude/settings.json` → `hooks/claude_block_native_agent.sh`
  - Antigravity (`agy`): `~/.gemini/config/hooks.json` → `hooks/agy_block_native_subagent.sh`
- Global Planner rules:
  - Claude Code: `~/.claude/CLAUDE.md`
  - Antigravity (`agy`): `~/.gemini/config/GEMINI.md`

## Use Cases

### Use Case 1: tmux Status Bar

Show every registered AI's compact 5h (only while active, e.g. `5H11%`) and 7d quota (reset countdown glued directly to usage: whole days `6D12%` when >48h, hours `48H98%` / `<1H98%` when ≤48h, or `7D12%` when reset time is absent) as distinct colored pills in tmux, e.g. `AGY-G 5H11% 6D12%` · `AGY-3P 6D0%` · `Claude 5H34% 48H98%` · `Codex 5H5% 5D60%`.

- Each quota scope gets its own dual-layer background progress-bar pill whose left-to-right filled portion reflects the binding remaining quota (`100% − max(active 5h, 7d)`) in a distinct color (AGY-G teal, AGY-3P steel-blue, AGY-A forest green, Claude plum, Codex royal blue, unknown drivers slate) over a uniform dark charcoal drained background (`colour235`) without adding extra width; percentages are green (≤50%), yellow (51–80%) or bold coral-red (>80%); a subtle `~` after the label marks stale data or a failed probe; `#2`, `#3`… are appended only when a driver has multiple accounts.
- `--narrow` uses short labels (`AGY`, `CL`, `CX`) and folds AGY's 3P bucket inline as `(3P 5h%/7d%)` to fit ~88 columns.
- Fresher passive Claude Code data from `~/.cache/claude_usage/rate_limits.json` is merged into the planner-shared Claude account.
- While one or more agent-broker subagents are running (`starting`/`running`/`cancelling` attempts in `state.db`), a dark-amber pill is appended showing the primary subagent's **model**, task title and latest activity from its own attempt's NDJSON log (never a prior attempt's), e.g. `> gpt-6.2-sol | Fix tmux bar: tool: read_file src/app.py` (`>2 …` when several are active; `--narrow` shows model + short title + compact progress, each ≤14 chars). It disappears once no subagent is active; worker text is sanitized and `#` is escaped as `##` so it can never inject tmux directives. Use `--state-dir DIR` to point at another broker state dir (default `$AGENT_BROKER_STATE_DIR` or `~/.local/state/agent-broker`, same as the wrapper) or `--no-active` to hide it.
- Formatting lives in `src/agent_broker/tmux_status.py` (single source of truth).

```bash
# Render directly (wide by default; --narrow for small screens)
agent-broker tmux-status [--wide|--narrow] [--refresh]

# Render from a pre-fetched `agent-broker status` JSON and atomically write
# rendered_wide.txt / rendered_narrow.txt (what the wrapper does in the background)
agent-broker tmux-status --from-json status.json --write-cache-dir ~/.cache/agent-broker-tmux --quiet
```

The cached wrapper [`scripts/tmux-ai-usage`](./scripts/tmux-ai-usage) prints the pre-rendered line with plain `cat` (~2 ms, no Python per tick) and refreshes in the background under a lock (quota probe every 180 s, re-render every 60 s or when `state.db` / Claude's `rate_limits.json` changes; while a subagent is active — marker `~/.cache/agent-broker-tmux/has_active` — it re-renders every 3 s locally, without extra quota probes, so model/progress stay live). `~/.tmux.conf` snippet:

```tmux
set -g status 2
set -g status-interval 1
# Picks narrow (<105 cols) or wide automatically from the client width
set -g status-format[1] '#(/path/to/agent-broker/scripts/tmux-ai-usage #{client_width})'
```

Force an immediate quota probe and print the result: `scripts/tmux-ai-usage --refresh [wide|narrow|<width>]`.

## Extending: Adding Another Account (`acc02`) or New Engine

### Add a second account (config-only, zero code changes)
Edit `~/.config/agent-broker/config.yaml`:
1. Add a new entry under `accounts:` (e.g. `claude_acc02` or `codex_acc02`) with `auth_isolation.mode: isolated` and a dedicated directory (e.g. `~/.config/agent-broker/auth/claude_acc02` with `0700` permissions containing its credentials).
2. Add a corresponding worker under `workers:` (e.g. `opus_acc02`).
3. Add that worker ID into the desired `pools.<pool>.tiers` list.
4. Run `agent-broker status --refresh` to validate config and verify the new account's `account_subject` and quota.

### Add a new AI CLI engine
1. Implement a `CliAdapter` subclass in `src/agent_broker/adapters/` (`probe_quota`, `prepare_pinned_execution`, `parse_output`).
2. Register it in `src/agent_broker/adapters/__init__.py`.
3. Add its `drivers`, `accounts`, and `workers` entries in `~/.config/agent-broker/config.yaml`.

### Connect a new Planner (e.g. Codex / Cursor / Windsurf)
1. Register `~/.local/bin/agent-broker-mcp` as a stdio MCP server in that Planner.
2. Include or reference [PLANNER_GUIDE.md](./PLANNER_GUIDE.md) in its system/global rules.

## Development & Tests

```bash
cd /Users/hft/Proj/mcp
~/.local/bin/uv run pytest -v
```
