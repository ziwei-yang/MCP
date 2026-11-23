#!/usr/bin/env bash
# Antigravity (agy) PreToolUse hook: block native invoke_subagent and redirect to agent-broker MCP.
# Set AGENT_BROKER_ALLOW_NATIVE_SUBAGENT=1 in trusted debug sessions to bypass.
set -euo pipefail
if [ "${AGENT_BROKER_ALLOW_NATIVE_SUBAGENT:-0}" = "1" ]; then
  printf '%s\n' '{"decision":"allow"}'
  exit 0
fi
printf '%s\n' '{"decision":"deny","reason":"Native invoke_subagent is disabled by agent-broker. Use MCP tool create_task + background `agent-broker run <task_id> <turn_id>` instead (set AGENT_BROKER_ALLOW_NATIVE_SUBAGENT=1 to bypass for debugging)."}'
