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


def test_claude_pinned_fingerprint_ignores_mutable_claude_json(tmp_path: Path) -> None:
    from agent_broker.proc import compute_cred_fingerprint

    src_cfg = tmp_path / "src_claude"
    src_cfg.mkdir(parents=True)
    (src_cfg / ".credentials.json").write_text('{"claudeAiOauth":{"accessToken":"tok-1"}}', encoding="utf-8")
    (src_cfg / ".claude.json").write_text('{"numStartups":1,"oauthAccount":{"emailAddress":"a@b.c"}}', encoding="utf-8")

    pin_dir = tmp_path / "pin"
    driver = DriverConfig(driver_id="claude", binary="claude")
    account = AccountConfig(
        account_id="claude_acc01",
        driver="claude",
        auth_isolation=AuthIsolationConfig(mode="isolated", env={"CLAUDE_CONFIG_DIR": str(src_cfg)}),
    )
    worker = WorkerConfig(worker_id="opus_acc01", account="claude_acc01", quota_bucket="default", model="claude-opus-5-5")

    plan = ClaudeAdapter().prepare_pinned_execution(
        driver, account, worker, RoleMode.READ_ONLY, tmp_path, "check", "a-1", pin_dir
    )
    dst_cred = pin_dir / ".credentials.json"
    dst_cjson = pin_dir / ".claude.json"
    assert dst_cjson.is_file()
    assert plan.cred_paths == [str(dst_cred)]

    # Simulating Claude Code rewriting .claude.json mid-run must NOT change the pinned fingerprint
    tmp_new = pin_dir / ".claude.json.tmp"
    tmp_new.write_text('{"numStartups":2,"oauthAccount":{"emailAddress":"a@b.c"}}', encoding="utf-8")
    tmp_new.replace(dst_cjson)
    assert compute_cred_fingerprint([Path(p) for p in plan.cred_paths]) == plan.expected_cred_fingerprint

    # Modifying the actual .credentials.json MUST still trigger a fingerprint mismatch
    dst_cred.chmod(0o600)
    dst_cred.write_text('{"claudeAiOauth":{"accessToken":"tok-tampered"}}', encoding="utf-8")
    assert compute_cred_fingerprint([Path(p) for p in plan.cred_paths]) != plan.expected_cred_fingerprint


def test_all_adapters_skip_permissions_for_write_and_preserve_readonly_guards(tmp_path: Path) -> None:
    # 1. Claude WRITE & READ_ONLY both pass --dangerously-skip-permissions (never acceptEdits)
    c_cfg = tmp_path / "claude_cfg"
    c_cfg.mkdir()
    (c_cfg / ".credentials.json").write_text('{"claudeAiOauth":{}}', encoding="utf-8")
    c_drv = DriverConfig(driver_id="claude", binary="claude")
    c_acct = AccountConfig(
        account_id="claude_acc01",
        driver="claude",
        auth_isolation=AuthIsolationConfig(mode="isolated", env={"CLAUDE_CONFIG_DIR": str(c_cfg)}),
    )
    c_wrk = WorkerConfig(worker_id="opus_acc01", account="claude_acc01", quota_bucket="default", model="claude-opus-5-5")
    c_w = ClaudeAdapter().prepare_pinned_execution(c_drv, c_acct, c_wrk, RoleMode.WRITE, tmp_path, "do", "a1", tmp_path / "pc_w")
    c_r = ClaudeAdapter().prepare_pinned_execution(c_drv, c_acct, c_wrk, RoleMode.READ_ONLY, tmp_path, "ro", "a2", tmp_path / "pc_r")
    assert "--dangerously-skip-permissions" in c_w.cmd and "acceptEdits" not in c_w.cmd
    assert "--dangerously-skip-permissions" in c_r.cmd and "Bash" in c_r.cmd[c_r.cmd.index("--disallowedTools") + 1]

    # 2. AGY WRITE uses --dangerously-skip-permissions without --sandbox; READ_ONLY keeps deny guards
    a_home = tmp_path / "agy_home"
    tok = a_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    tok.parent.mkdir(parents=True)
    tok.write_text("tok", encoding="utf-8")
    a_drv = DriverConfig(driver_id="agy", binary="agy")
    a_acct = AccountConfig(
        account_id="agy_acc01",
        driver="agy",
        auth_isolation=AuthIsolationConfig(mode="isolated", env={"HOME": str(a_home)}),
    )
    a_wrk = WorkerConfig(worker_id="neo_acc01", account="agy_acc01", quota_bucket="gemini", model="gemini-4-neon-high")
    a_w = AgyAdapter().prepare_pinned_execution(a_drv, a_acct, a_wrk, RoleMode.WRITE, tmp_path, "do", "a3", tmp_path / "pa_w")
    a_r = AgyAdapter().prepare_pinned_execution(a_drv, a_acct, a_wrk, RoleMode.READ_ONLY, tmp_path, "ro", "a4", tmp_path / "pa_r")
    assert "--dangerously-skip-permissions" in a_w.cmd and "--sandbox" not in a_w.cmd
    aw_s = json.loads(a_w.cmd[a_w.cmd.index("--settings") + 1])
    assert aw_s["toolPermission"] == "always-proceed" and aw_s["enableTerminalSandbox"] is False
    assert "--dangerously-skip-permissions" in a_r.cmd
    ar_s = json.loads(a_r.cmd[a_r.cmd.index("--settings") + 1])
    assert "write_file(*)" in ar_s["permissions"]["deny"] and "command(*)" in ar_s["permissions"]["deny"]

    # 3. Codex WRITE uses --dangerously-bypass-approvals-and-sandbox (fresh & resume); READ_ONLY keeps read-only
    x_home = tmp_path / "codex_home"
    x_home.mkdir()
    (x_home / "auth.json").write_text('{"tokens":{}}', encoding="utf-8")
    x_drv = DriverConfig(driver_id="codex", binary="codex")
    x_acct = AccountConfig(
        account_id="codex_acc01",
        driver="codex",
        auth_isolation=AuthIsolationConfig(mode="isolated", env={"CODEX_HOME": str(x_home)}),
    )
    x_wrk = WorkerConfig(worker_id="codex_acc01", account="codex_acc01", quota_bucket="default", model="gpt-6.2-sol")
    x_w = CodexAdapter().prepare_pinned_execution(x_drv, x_acct, x_wrk, RoleMode.WRITE, tmp_path, "do", "a5", tmp_path / "px_w")
    x_wr = CodexAdapter().prepare_pinned_execution(x_drv, x_acct, x_wrk, RoleMode.WRITE, tmp_path, "do2", "a6", tmp_path / "px_wr", session_id="th-1")
    x_r = CodexAdapter().prepare_pinned_execution(x_drv, x_acct, x_wrk, RoleMode.READ_ONLY, tmp_path, "ro", "a7", tmp_path / "px_r")
    assert "--dangerously-bypass-approvals-and-sandbox" in x_w.cmd and "workspace-write" not in x_w.cmd
    assert "--dangerously-bypass-approvals-and-sandbox" in x_wr.cmd
    assert "-s" in x_r.cmd and x_r.cmd[x_r.cmd.index("-s") + 1] == "read-only"
