# agent-broker

Local, vendor-agnostic, **multi-engine × multi-account Subagent Broker** (MCP + native background shell auto-wakeup) for Claude Code, Antigravity (`agy` / Neo), Codex, and future CLI planners/workers.

- Architecture & spec: [REQUIREMENTS.md](./REQUIREMENTS.md)
- Verified CLI contracts: [STAGE0_CONTRACT.md](./STAGE0_CONTRACT.md)
- Concise prompt card for Planner AIs: [PLANNER_GUIDE.md](./PLANNER_GUIDE.md)

## How It Works (Scheme B+)

1. **MCP Server (`agent-broker-mcp`)** exposes 7 lightweight control-plane tools (`create_task`, `reply_task`, `get_result`, `list_tasks`, `cancel_task`, `worktree_action`, `engine_status`). `create_task` accepts optional `title` (concise task goal shown in tmux/logs) and `caller` (override for the auto-detected tmux/planner caller label such as `W5:mcp(Neon)`). When running inside a worker (`AGENT_BROKER_WORKER=1`), it exposes **0 tools** to prevent recursive nesting.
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

- Each quota scope gets its own dual-layer background progress-bar pill styled in a light-terminal soft pastel palette whose left-to-right filled portion reflects the binding remaining quota (`100% − max(active 5h, 7d)`) in a distinct pastel hue (AGY-G soft aqua `colour116`/deep teal `colour23`, AGY-3P soft sky blue `colour117`/deep steel-blue `colour24`, AGY-A soft sage `colour114`/deep forest `colour22`, Claude soft rose-pink `colour218`/deep plum `colour89`, Codex soft periwinkle `colour111`/deep navy `colour18`, unknown drivers `colour250`) over a uniform soft light cool gray drained background (`colour253`) with deep charcoal text (`colour235`) and no extra width; percentages are deep forest green (≤50%, `colour22`), deep amber-ochre (51–80%, `colour130`) or bold crimson red (>80%, `colour160`); a subtle `~` (`colour243`) after the label marks stale data or a failed probe; `#2`, `#3`… are appended only when a driver has multiple accounts.
- `--narrow` uses short labels (`AGY`, `CL`, `CX`) and folds AGY's 3P bucket inline as `(3P 5h%/7d%)` to fit ~88 columns.
- Fresher passive Claude Code data from `~/.cache/claude_usage/rate_limits.json` is merged into the planner-shared Claude account.
- While one or more agent-broker subagents are running (`starting`/`running`/`cancelling` attempts in `state.db`), each active subagent gets its own dedicated soft warm apricot (`colour223`, deep amber-ochre accent `colour130`) status row (up to 3 rows above the AI quota row and original bottom row, scaling tmux `status` dynamically between `2` and `5`), keeping the AI quota row clean and strictly dedicated to quota pills. Rows render compactly as `subagt {model}({role_short}) {caller}-{title} {progress}` (or `subagt {model}({role_short}) {title} {progress}` when no caller is recorded), with bold plum `{model}({role_short})` (`colour89`, using `impl`/`expl`/`crev`/`prev`/`test`), steel-blue `{caller}` (`colour24`), charcoal `{title}` (`colour235`, preferring explicit `create_task(..., title=...)`), and teal live `{progress}` (`colour23`, stripping redundant `tool: ` prefix); narrow mode dynamically budgets full CJK display columns within ≤88 cols. When >3 subagents are active, `(+N)` is appended to the 3rd row. Worker text is terminal-sanitized and `#` is escaped as `##` so untrusted text can never inject tmux directives. Use `--show-subagents` to print active subagent rows one per line, `--state-dir DIR` to point at another broker state dir (default `$AGENT_BROKER_STATE_DIR` or `~/.local/state/agent-broker`), `--inline-active` for the legacy inline pill on the quota row, or `--no-active` to hide active subagents.
- Formatting lives in `src/agent_broker/tmux_status.py` (single source of truth).

```bash
# Render quota row directly (wide by default; --narrow for small screens)
agent-broker tmux-status [--wide|--narrow] [--refresh]

# Inspect dedicated per-subagent rows one per line
agent-broker tmux-status --show-subagents [--wide|--narrow]

# Render from a pre-fetched `agent-broker status` JSON and atomically write
# rendered_{wide,narrow}.txt, subagent_{0..2}_{wide,narrow}.txt, and active_count.txt
agent-broker tmux-status --from-json status.json --write-cache-dir ~/.cache/agent-broker-tmux --quiet
```

The cached wrapper [`scripts/tmux-ai-usage`](./scripts/tmux-ai-usage) prints pre-rendered lines with plain `cat` (~2 ms, no Python per tick — including `tmux-ai-usage subagent <0|1|2> <wide|narrow>`) and refreshes in the background under a lock (quota probe every 180 s, re-render every 60 s or when `state.db` / Claude's `rate_limits.json` changes; while a subagent is active — marker `~/.cache/agent-broker-tmux/has_active` — it re-renders every 3 s locally without extra quota probes). When both `@ai_quota_format` and `@ai_bottom_format` are configured in `~/.tmux.conf`, it atomically scales tmux `status` between `2` (0 active subagents) and `5` (3+ active subagents), placing subagents in `status-format[0..k-1]`, `@ai_quota_format` in `status-format[k]` (2nd-to-last row), and `@ai_bottom_format` in `status-format[k+1]` (last row). Set `TMUX_AI_SYNC_LAYOUT=0` to disable dynamic row syncing.

`~/.tmux.conf` snippet:

```tmux
set -g status 2
set -g status-interval 1

# Dynamic 2..5 status rows (0..3 active subagent rows + AI quota row + bottom row).
# Substitute your existing status-format[0] into @ai_bottom_format if customized.
set -g @ai_quota_format '#[align=left]#{?#{e|<:#{client_width},105},#(~/.local/bin/tmux-ai-usage narrow),#(~/.local/bin/tmux-ai-usage wide)}'
set -g @ai_bottom_format '#[align=left]#{T:status-left}#[align=centre]#{W:#{T:window-status-format},#{T:window-status-current-format}}#[align=right]#{T:status-right}'
set -g status-format[0] '#[align=left]#{?#{e|<:#{client_width},105},#(~/.local/bin/tmux-ai-usage narrow),#(~/.local/bin/tmux-ai-usage wide)}'
set -g status-format[1] '#[align=left]#{T:status-left}#[align=centre]#{W:#{T:window-status-format},#{T:window-status-current-format}}#[align=right]#{T:status-right}'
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
