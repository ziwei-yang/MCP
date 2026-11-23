"""Tests for adapter error classification and read-only artifact permissions."""

from __future__ import annotations

import json
from pathlib import Path

from agent_broker.adapters.agy import AgyAdapter
from agent_broker.adapters.base import classify_common_error, classify_error_message
from agent_broker.adapters.claude import ClaudeAdapter
from agent_broker.adapters.codex import CodexAdapter
from agent_broker.models import (
    AccountConfig,
    AuthIsolationConfig,
    DriverConfig,
    ErrorCode,
    RoleMode,
    WorkerConfig,
)


def test_zero_exit_with_rate_limits_in_stdout_is_not_an_error() -> None:
    code, retry = classify_common_error(0, "", '{"rate_limits": {"seven_day": 98}, "status": 429, "auth": 401}')
    assert code is None
    assert retry is None


def test_nonzero_exit_with_headless_auto_denied_is_permission_error() -> None:
    stderr = 'jetski: no output produced — a tool required the "command" permission, so it was auto-denied.'
    stdout = '{"text": "rate_limits and quota exceeded in diff"}'
    code, _ = classify_common_error(1, stderr, stdout)
    assert code == ErrorCode.PERMISSION_ERROR


def test_nonzero_exit_real_rate_limit_or_429_is_quota_exceeded() -> None:
    for msg in ("HTTP 429 Too Many Requests", "Error: rate_limit_exceeded", "Quota exceeded for model"):
        code, _ = classify_common_error(1, msg, "")
        assert code == ErrorCode.QUOTA_EXCEEDED


def test_rate_limits_plural_identifier_is_not_quota_exceeded() -> None:
    code, _ = classify_error_message("KeyError: 'rate_limits'")
    assert code is None


def test_codex_parse_turn_output_allows_rate_limits_in_diff() -> None:
    adapter = CodexAdapter()
    stdout = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "type": "agent_message",
                        "text": 'Reviewed rate_limits handling and 429 tests.\n{"review_verdict": "approved"}',
                    },
                }
            ),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10}}),
        ]
    )
    res = adapter.parse_turn_output(stdout, "", 0, "gpt-6.2-sol", is_code_review=True)
    assert res.ok is True
    assert res.error_code is None
    assert res.review_verdict is not None
    assert res.review_verdict.value == "approved"


def test_agy_and_claude_parse_turn_output_allow_rate_limits_in_stdout() -> None:
    agy = AgyAdapter()
    agy_out = json.dumps(
        {
            "event": "result",
            "result": {
                "conversation_id": "c-1",
                "status": "SUCCESS",
                "response": "Fixed rate_limits merge and 429 test.",
            },
        }
    )
    ares = agy.parse_turn_output(agy_out, "", 0, "gemini-4-neon-high")
    assert ares.ok is True
    assert ares.error_code is None

    claude = ClaudeAdapter()
    claude_out = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init", "session_id": "s-1", "model": "claude-opus-5-5"}),
            json.dumps(
                {
                    "type": "result",
                    "session_id": "s-1",
                    "is_error": False,
                    "result": "Checked rate_limits cache.",
                }
            ),
        ]
    )
    cres = claude.parse_turn_output(claude_out, "", 0, "claude-opus-5-5")
    assert cres.ok is True
    assert cres.error_code is None


def test_agy_read_only_allows_artifact_reads_while_denying_writes(tmp_path: Path) -> None:
    home = tmp_path / "home"
    tok = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    tok.parent.mkdir(parents=True)
    tok.write_text("dummy-token", encoding="utf-8")

    state_dir = tmp_path / "state"
    artifacts_dir = state_dir / "artifacts"
    artifacts_dir.mkdir(parents=True)
    pin_dir = state_dir / "task_sessions" / "t-123" / "agy"
    pin_dir.mkdir(parents=True)

    driver = DriverConfig(driver_id="agy", binary="agy")
    account = AccountConfig(
        account_id="agy_acc01",
        driver="agy",
        auth_isolation=AuthIsolationConfig(mode="isolated", env={"HOME": str(home)}),
    )
    worker = WorkerConfig(worker_id="neo_acc01", account="agy_acc01", quota_bucket="gemini", model="gemini-4-neon-high")

    plan = AgyAdapter().prepare_pinned_execution(
        driver, account, worker, RoleMode.READ_ONLY, tmp_path, "review", "a-1", pin_dir
    )
    assert "--add-dir" in plan.cmd
    idx = plan.cmd.index("--add-dir")
    assert plan.cmd[idx + 1] == str(artifacts_dir)
    s_idx = plan.cmd.index("--settings")
    settings = json.loads(plan.cmd[s_idx + 1])
    assert "read_file(*)" in settings["permissions"]["allow"]
    assert "write_file(*)" in settings["permissions"]["deny"]
    assert "command(*)" in settings["permissions"]["deny"]
    assert "mcp(*)" in settings["permissions"]["deny"]
