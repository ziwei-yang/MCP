"""Pluggable CLI Adapter registry."""

from agent_broker.adapters.agy import AgyAdapter
from agent_broker.adapters.base import AdapterRegistry, CliAdapter, LaunchPlan, ParsedTurnResult
from agent_broker.adapters.claude import ClaudeAdapter
from agent_broker.adapters.codex import CodexAdapter


def build_default_registry() -> AdapterRegistry:
    reg = AdapterRegistry()
    reg.register(AgyAdapter())
    reg.register(ClaudeAdapter())
    reg.register(CodexAdapter())
    return reg


__all__ = [
    "AdapterRegistry",
    "AgyAdapter",
    "ClaudeAdapter",
    "CliAdapter",
    "CodexAdapter",
    "LaunchPlan",
    "ParsedTurnResult",
    "build_default_registry",
]
