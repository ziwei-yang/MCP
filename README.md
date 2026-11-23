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
