"""Tests for strict config validation, hot-reload generation, CLAUDE.md/AGENTS.md rules, and recursion guards."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from agent_broker.cli import main as cli_main
from agent_broker.config import ConfigValidationError, DEFAULT_CONFIG_YAML, parse_and_validate_config
from agent_broker.db import BrokerDB
from agent_broker.mcp_server import create_mcp_server
from agent_broker.rules import build_rules_preamble, discover_repo_rules


def _load_default_dict() -> dict:
    return yaml.safe_load(DEFAULT_CONFIG_YAML)


def test_default_config_is_valid() -> None:
    cfg = parse_and_validate_config(DEFAULT_CONFIG_YAML)
    assert cfg.schema_version == 1
    assert set(cfg.drivers.keys()) == {"agy", "claude", "codex"}
    assert set(cfg.accounts.keys()) == {"agy_acc01", "claude_acc01", "codex_acc01"}
    assert set(cfg.workers.keys()) == {"neo_acc01", "agy_opus_acc01", "opus_acc01", "codex_acc01"}
    assert cfg.execution_defaults.global_max_concurrency is None
    assert all(a.max_concurrency is None for a in cfg.accounts.values())
    assert cfg.pools["review"].guaranteed_slots == 0
    assert cfg.pools["execution"].spillover is not None
    assert cfg.pools["execution"].spillover.workers == ("codex_acc01",)
    assert cfg.pools["large_context"].spillover is None

    # Explicit spillover: null disables it; custom thresholds validate cleanly.
    d_off = _load_default_dict()
    d_off["pools"]["execution"]["spillover"] = None
    assert parse_and_validate_config(yaml.safe_dump(d_off)).pools["execution"].spillover is None

    d_custom = _load_default_dict()
    d_custom["pools"]["execution"]["spillover"] = {
        "workers": ["codex_acc01"],
        "when_primary_below_pct_per_hour": 0.45,
        "min_remaining_pct": 15,
        "max_hours_to_reset": 48,
    }
    sp_c = parse_and_validate_config(yaml.safe_dump(d_custom)).pools["execution"].spillover
    assert sp_c is not None and sp_c.max_hours_to_reset == 48.0 and sp_c.min_remaining_pct == 15.0


def test_optional_concurrency_accepts_null_zero_and_positive_rejects_negative() -> None:
    d = _load_default_dict()
    d["defaults"]["execution"]["global_max_concurrency"] = 0
    d["accounts"]["agy_acc01"]["max_concurrency"] = 0
    d["workers"]["neo_acc01"]["max_concurrency"] = 0
    cfg = parse_and_validate_config(yaml.safe_dump(d))
    assert cfg.execution_defaults.global_max_concurrency is None
    assert cfg.accounts["agy_acc01"].max_concurrency is None
    assert cfg.workers["neo_acc01"].max_concurrency is None

    d2 = _load_default_dict()
    d2["defaults"]["execution"]["global_max_concurrency"] = 6
    d2["accounts"]["agy_acc01"]["max_concurrency"] = 3
    d2["workers"]["neo_acc01"]["max_concurrency"] = 2
    cfg2 = parse_and_validate_config(yaml.safe_dump(d2))
    assert cfg2.execution_defaults.global_max_concurrency == 6
    assert cfg2.accounts["agy_acc01"].max_concurrency == 3
    assert cfg2.workers["neo_acc01"].max_concurrency == 2

    d3 = _load_default_dict()
    d3["defaults"]["execution"]["global_max_concurrency"] = -1
    with pytest.raises(ConfigValidationError, match="global_max_concurrency"):
        parse_and_validate_config(yaml.safe_dump(d3))

    d4 = _load_default_dict()
    d4["accounts"]["agy_acc01"]["max_concurrency"] = True
    with pytest.raises(ConfigValidationError, match="max_concurrency"):
        parse_and_validate_config(yaml.safe_dump(d4))


def test_rejects_duplicate_yaml_keys() -> None:
    bad = DEFAULT_CONFIG_YAML + "\nschema_version: 1\n"
    with pytest.raises(ConfigValidationError, match="Duplicate YAML key"):
        parse_and_validate_config(bad)


def test_rejects_unknown_fields() -> None:
    d = _load_default_dict()
    d["defaults"]["quota"]["block_above_7d"] = 90  # typo (missing _pct)
    with pytest.raises(ConfigValidationError, match="Unknown key"):
        parse_and_validate_config(yaml.safe_dump(d))


def test_builtin_fable_ban_cannot_be_bypassed() -> None:
    d = _load_default_dict()
    d["defaults"]["safety"]["extra_forbidden_models"] = []
    d["drivers"]["claude"]["allowed_models"].append("claude-fable-5-1")
    with pytest.raises(ConfigValidationError, match="forbidden model"):
        parse_and_validate_config(yaml.safe_dump(d))

    d2 = _load_default_dict()
    d2["drivers"]["codex"]["allowed_models"] = []
    d2["workers"]["codex_acc01"]["model"] = "fable"
    with pytest.raises(ConfigValidationError, match="forbidden"):
        parse_and_validate_config(yaml.safe_dump(d2))


def test_rejects_unknown_bucket() -> None:
    d = _load_default_dict()
    d["workers"]["neo_acc01"]["quota_bucket"] = "nonexistent_bucket"
    with pytest.raises(ConfigValidationError, match="quota_bucket"):
        parse_and_validate_config(yaml.safe_dump(d))


def test_rejects_same_driver_account_dir_collision(tmp_path: Path) -> None:
    shared_dir = str(tmp_path / "claude_shared")
    d = _load_default_dict()
    d["accounts"]["claude_acc01"]["auth_isolation"] = {"mode": "isolated", "env": {"CLAUDE_CONFIG_DIR": shared_dir}}
    d["accounts"]["claude_acc02"] = {
        "driver": "claude",
        "enabled": True,
        "auth_isolation": {"mode": "isolated", "env": {"CLAUDE_CONFIG_DIR": shared_dir}},
        "max_concurrency": 2,
    }
    with pytest.raises(ConfigValidationError, match="Account directory collision"):
        parse_and_validate_config(yaml.safe_dump(d))


def test_rejects_passive_cache_collision(tmp_path: Path) -> None:
    d = _load_default_dict()
    d["accounts"]["claude_acc02"] = {
        "driver": "claude",
        "enabled": True,
        "auth_isolation": {"mode": "isolated", "env": {"CLAUDE_CONFIG_DIR": str(tmp_path / "c2")}},
        "passive_quota_cache": "~/.cache/claude_usage/rate_limits.json",
        "max_concurrency": 2,
    }
    with pytest.raises(ConfigValidationError, match="passive_quota_cache collision"):
        parse_and_validate_config(yaml.safe_dump(d))


def test_rejects_invalid_guaranteed_slots_and_timeout_budget() -> None:
    d = _load_default_dict()
    d["pools"]["execution"]["guaranteed_slots"] = 1
    with pytest.raises(ConfigValidationError, match="only pools.review"):
        parse_and_validate_config(yaml.safe_dump(d))

    d2 = _load_default_dict()
    d2["pools"]["review"]["guaranteed_slots"] = 2
    with pytest.raises(ConfigValidationError, match="0 or 1"):
        parse_and_validate_config(yaml.safe_dump(d2))

    d3 = _load_default_dict()
    d3["drivers"]["claude"]["probe"]["timeout_seconds"] = 10
    with pytest.raises(ConfigValidationError, match="refresh_wait_budget_seconds"):
        parse_and_validate_config(yaml.safe_dump(d3))


def test_write_only_driver_allowed_when_pool_has_readonly_peer() -> None:
    d = _load_default_dict()
    d["drivers"]["claude"]["capabilities"] = ["write"]  # disable claude read_only only
    cfg = parse_and_validate_config(yaml.safe_dump(d))
    assert cfg.drivers["claude"].capabilities == ("write",)


def test_config_publish_atomic_and_rejects_bad_hot_reload(tmp_path: Path) -> None:
    db = BrokerDB(tmp_path / "state.db")
    cfg_path = tmp_path / "config.yaml"
    lock_path = tmp_path / "config.lock"
    cfg_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")

    cfg1, warn1 = db.publish_config_from_file(cfg_path, lock_path)
    assert cfg1.config_generation == 1 and warn1 is None

    # Re-publish identical content -> generation stays 1
    cfg1b, _ = db.publish_config_from_file(cfg_path, lock_path)
    assert cfg1b.config_generation == 1

    # Write invalid config -> keeps generation 1 with warning!
    cfg_path.write_text("schema_version: 999\n", encoding="utf-8")
    cfg_kept, warn2 = db.publish_config_from_file(cfg_path, lock_path)
    assert cfg_kept.config_generation == 1
    assert warn2 is not None and "Rejected invalid config" in warn2

    # Write valid modified config -> increments to generation 2
    d = _load_default_dict()
    d["workers"]["neo_acc01"]["weight"] = 1.5
    cfg_path.write_text(yaml.safe_dump(d), encoding="utf-8")
    cfg2, warn3 = db.publish_config_from_file(cfg_path, lock_path)
    assert cfg2.config_generation == 2 and warn3 is None
    assert cfg2.workers["neo_acc01"].weight == 1.5


def test_rules_discovery_precedence_and_large_file_outline(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sub = repo / "pkg"
    sub.mkdir(parents=True)
    rules_dir = repo / "rules"
    rules_dir.mkdir(parents=True)
    (rules_dir / "01_collab.md").write_text("# Collab\nRules here\n", encoding="utf-8")
    # Root has large CLAUDE.md (> 16384B)
    big_md = "# Architecture\n\n" + ("x" * 17000) + "\n## Testing\nDetails\n"
    (repo / "CLAUDE.md").write_text(big_md, encoding="utf-8")
    # Subdir has BOTH AGENTS.md and CLAUDE.md -> AGENTS.md wins and is INLINED for ALL drivers
    (sub / "AGENTS.md").write_text("Use agents rules strictly", encoding="utf-8")
    (sub / "CLAUDE.md").write_text("Should be skipped", encoding="utf-8")

    found = discover_repo_rules(sub, repo)
    assert len(found) == 3
    assert found[0].kind == "CLAUDE.md" and found[0].inline_content is None
    assert "# Architecture" in found[0].headings and "## Testing" in found[0].headings
    assert found[1].kind == "AGENTS.md" and found[1].skipped_native is False
    assert found[1].inline_content == "Use agents rules strictly"
    assert found[2].kind == "rules_doc" and found[2].path == rules_dir / "01_collab.md"

    for drv in ("claude", "agy", "codex"):
        pre = build_rules_preamble(found, driver=drv)
        assert "Large Repository Instructions" in pre
        assert "# Architecture" in pre
        assert "Use agents rules strictly" in pre
        assert "Should be skipped" not in pre
        assert "01_collab.md" in pre
        assert "MUST strictly obey AGENTS.md" in pre


def test_rules_discovery_inlines_14000_byte_entry_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo_14k"
    repo.mkdir(parents=True)
    header = "# Repository Rules\n\n"
    content = header + ("a" * (14000 - len(header.encode("utf-8"))))
    assert len(content.encode("utf-8")) == 14000
    (repo / "AGENTS.md").write_text(content, encoding="utf-8")

    found = discover_repo_rules(repo, repo)
    assert len(found) == 1
    assert found[0].kind == "AGENTS.md"
    assert found[0].size_bytes == 14000
    assert found[0].inline_content is not None
    assert found[0].inline_content == content

    pre = build_rules_preamble(found, driver="claude")
    assert "Large Repository Instructions" not in pre
    assert "### Mandatory Repository Rules" in pre


def test_worker_recursion_guard_blocks_cli_and_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BROKER_WORKER", "1")
    # CLI refuses scheduling commands
    rc = cli_main(["status"])
    assert rc == 2

    # MCP server registers ZERO tools when AGENT_BROKER_WORKER=1
    mcp = create_mcp_server()
    tools = mcp._tool_manager.list_tools()
    assert tools == []


def test_plan_apply_safety_config_rejects_removed_keys() -> None:
    cfg = parse_and_validate_config(DEFAULT_CONFIG_YAML)
    assert not hasattr(cfg.safety_defaults, "require_plan_review_on_apply")
    assert not hasattr(cfg.safety_defaults, "shared_rule_dictionary_path")

    for removed_key, val in (
        ("require_plan_review_on_apply", True),
        ("require_plan_review_on_apply", False),
        ("shared_rule_dictionary_path", "/tmp/shared/rule_dictionary.md"),
        ("shared_rule_dictionary_path", None),
    ):
        d = _load_default_dict()
        d["defaults"]["safety"][removed_key] = val
        with pytest.raises(ConfigValidationError, match=f"Unknown key\\(s\\) in defaults\\.safety.*{removed_key}"):
            parse_and_validate_config(yaml.safe_dump(d))


def test_plan_review_yaml_silently_ignores_removed_legacy_keys(tmp_path: Path) -> None:
    """已删的定期再考和日志回看配置项写在旧 plan_review.yaml 里时静默忽略，不报错也不出警告（T32e/T32h）。"""
    from agent_broker.config import PlanReviewSettings, load_plan_review_settings

    p = tmp_path / "plan_review.yaml"
    p.write_text(
        yaml.safe_dump(
            {
                "part1_char_limit": 2800,
                "periodic_exam_enabled": True,
                "exam_repeats_enable": 3,
                "exam_repeats_periodic": 2,
                "exam_interval_days": 30,
                "exam_recent_start_minutes": 15,
                "exam_max_failed_starts": 3,
                "quote_lookback_days": 14,
            }
        ),
        encoding="utf-8",
    )
    settings, warnings = load_plan_review_settings(p)
    assert settings == PlanReviewSettings(part1_char_limit=2800)
    assert warnings == []

