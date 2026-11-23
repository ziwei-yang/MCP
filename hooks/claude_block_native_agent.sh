#!/usr/bin/env bash
# Claude Code PreToolUse hook: block native Agent/Task tool and redirect to agent-broker MCP.
# Set AGENT_BROKER_ALLOW_NATIVE_SUBAGENT=1 in trusted debug sessions to bypass.
set -euo pipefail
if [ "${AGENT_BROKER_ALLOW_NATIVE_SUBAGENT:-0}" = "1" ]; then
  exit 0
fi
cat <<'EOF'
{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"Native Agent/Task subagent is disabled by agent-broker. Use MCP tool create_task + background `agent-broker run <task_id> <turn_id>` instead (set AGENT_BROKER_ALLOW_NATIVE_SUBAGENT=1 to bypass for debugging)."}}
EOF
