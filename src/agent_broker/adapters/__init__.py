"""Pluggable CLI Adapter registry."""

from agent_broker.adapters.agy import AgyAdapter
from agent_broker.adapters.base import AdapterRegistry, CliAdapter, LaunchPlan, ParsedTurnResult
from agent_broker.adapters.claude import ClaudeAdapter
from agent_broker.adapters.codex import CodexAdapter
from agent_broker.adapters.glm import GlmAdapter
from agent_broker.adapters.kimi import KimiAdapter
from agent_broker.adapters.minimax import MiniMaxAdapter


def build_default_registry() -> AdapterRegistry:
    reg = AdapterRegistry()
    reg.register(AgyAdapter())
    reg.register(ClaudeAdapter())
    reg.register(CodexAdapter())
    reg.register(GlmAdapter())
    reg.register(KimiAdapter())
    reg.register(MiniMaxAdapter())
    return reg


__all__ = [
    "AdapterRegistry",
    "AgyAdapter",
    "ClaudeAdapter",
    "CliAdapter",
    "CodexAdapter",
    "GlmAdapter",
    "KimiAdapter",
    "LaunchPlan",
    "MiniMaxAdapter",
    "ParsedTurnResult",
    "build_default_registry",
]
