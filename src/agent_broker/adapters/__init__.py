"""Pluggable CLI Adapter registry."""

from pathlib import Path

from agent_broker.adapters.agy import AgyAdapter
from agent_broker.adapters.anthropic_compat import AnthropicCompatAdapter
from agent_broker.adapters.base import AdapterRegistry, CliAdapter, LaunchPlan, ParsedTurnResult
from agent_broker.adapters.claude import ClaudeAdapter
from agent_broker.adapters.codex import CodexAdapter
from agent_broker.adapters.glm import GlmAdapter
from agent_broker.adapters.kimi import KimiAdapter
from agent_broker.adapters.minimax import MiniMaxAdapter


#: Registered Anthropic-compatible presets. ``default_config_dir`` / ``default_base_url`` mirror
#: ``config.DEFAULT_DRIVER_DIRS``; ``default_auto_compact_window`` is injected as
#: ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` unless the account overrides it (``None`` = CLI default).
COMPAT_PRESETS: tuple[AnthropicCompatAdapter, ...] = (
    AnthropicCompatAdapter(
        driver_id="anthropic_compat",
        env_prefix="COMPAT",
        default_base_url="",
        default_config_dir=Path("~/.config/agent-broker/compat_acc01"),
        default_auto_compact_window=None,
    ),
    # 100k keeps DeepSeek's 128k-tier context from overflowing before the CLI's own auto-compact.
    AnthropicCompatAdapter(
        driver_id="deepseek",
        env_prefix="DEEPSEEK",
        default_base_url="https://api.deepseek.com/anthropic",
        default_config_dir=Path("~/.config/agent-broker/deepseek_acc01"),
        default_auto_compact_window="100000",
    ),
    AnthropicCompatAdapter(
        driver_id="bailian",
        env_prefix="BAILIAN",
        default_base_url="https://coding.dashscope.aliyuncs.com/apps/anthropic",
        default_config_dir=Path("~/.config/agent-broker/bailian_acc01"),
        default_auto_compact_window="200000",
    ),
    AnthropicCompatAdapter(
        driver_id="volcengine",
        env_prefix="VOLCENGINE",
        default_base_url="https://ark.cn-beijing.volces.com/api/coding",
        default_config_dir=Path("~/.config/agent-broker/volcengine_acc01"),
        default_auto_compact_window="200000",
    ),
)


def build_default_registry() -> AdapterRegistry:
    reg = AdapterRegistry()
    reg.register(AgyAdapter())
    reg.register(ClaudeAdapter())
    reg.register(CodexAdapter())
    reg.register(GlmAdapter())
    reg.register(KimiAdapter())
    reg.register(MiniMaxAdapter())
    for preset in COMPAT_PRESETS:
        reg.register(preset)
    return reg


__all__ = [
    "AdapterRegistry",
    "AgyAdapter",
    "AnthropicCompatAdapter",
    "ClaudeAdapter",
    "CliAdapter",
    "CodexAdapter",
    "COMPAT_PRESETS",
    "GlmAdapter",
    "KimiAdapter",
    "LaunchPlan",
    "MiniMaxAdapter",
    "ParsedTurnResult",
    "build_default_registry",
]
