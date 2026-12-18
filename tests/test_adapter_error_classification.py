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


def test_claude_probe_extracts_display_only_fable_weekly_and_falls_back_to_passive(
    tmp_path: Path, monkeypatch
) -> None:
    import agent_broker.adapters.claude as claude_mod
    from agent_broker.config import ConfigValidationError, DEFAULT_CONFIG_YAML, parse_and_validate_config
    import pytest
    import yaml

    src_cfg = tmp_path / "src_claude"
    src_cfg.mkdir(parents=True)
    (src_cfg / ".credentials.json").write_text('{"claudeAiOauth":{"accessToken":"tok-1"}}', encoding="utf-8")
    passive_path = tmp_path / "rate_limits.json"
    passive_path.write_text(
        json.dumps(
            {
                "ts": 9_999_999_999,
                "rate_limits": {"seven_day": {"used_percentage": 22, "resets_at": 1_800_500_000}},
            }
        ),
        encoding="utf-8",
    )

    driver = DriverConfig(driver_id="claude", binary="claude")
    account = AccountConfig(
        account_id="claude_acc01",
        driver="claude",
        is_planner_shared=True,
        auth_isolation=AuthIsolationConfig(mode="isolated", env={"CLAUDE_CONFIG_DIR": str(src_cfg)}),
        passive_quota_cache=str(passive_path),
    )

    usage_line = json.dumps(
        {
            "type": "user",
            "usage_report": {
                "rate_limits": {
                    "limits": [
                        {
                            "kind": "weekly_all",
                            "group": "weekly",
                            "percent": 20,
                            "resets_at": "2026-12-03T01:59:59+00:00",
                            "scope": None,
                        },
                        {
                            "kind": "weekly_scoped",
                            "group": "weekly",
                            "percent": 30,
                            "resets_at": "2026-12-03T01:59:59+00:00",
                            "scope": {"model": {"display_name": "Fable"}, "surface": None},
                        },
                    ]
                }
            },
        }
    )

    def _fake_probe_ok(cmd, env, timeout_s):
        if "auth" in cmd:
            return 0, json.dumps({"loggedIn": True, "email": "u@example.com", "orgId": "org-1"}), ""
        return 0, usage_line + "\n", ""

    monkeypatch.setattr(claude_mod, "run_probe_subprocess", _fake_probe_ok)
    adapter = ClaudeAdapter()
    assert adapter.declared_buckets == frozenset({"default"})
    assert adapter.display_only_buckets == frozenset({"fable"})

    res = adapter.probe_quota(driver, account, timeout_s=6.0)
    assert res.error_code is None
    assert set(res.snapshots_by_bucket.keys()) == {"default", "fable"}
    assert res.snapshots_by_bucket["default"].windows["7d"].used_pct == 20.0
    assert res.snapshots_by_bucket["fable"].windows["7d"].used_pct == 30.0
    assert "5h" not in res.snapshots_by_bucket["fable"].windows

    # Fallback to passive cache when CLI /usage probe fails
    def _fake_probe_fail(cmd, env, timeout_s):
        if "auth" in cmd:
            return 0, json.dumps({"loggedIn": True, "email": "u@example.com", "orgId": "org-1"}), ""
        return 1, "", "PROBE_TIMEOUT"

    monkeypatch.setattr(claude_mod, "run_probe_subprocess", _fake_probe_fail)
    res_fb = adapter.probe_quota(driver, account, timeout_s=6.0)
    assert res_fb.error_code is None
    assert list(res_fb.snapshots_by_bucket.keys()) == ["default"]
    assert res_fb.snapshots_by_bucket["default"].windows["7d"].used_pct == 22.0
    assert res_fb.snapshots_by_bucket["default"].source == "passive_cache"

    # Fable bucket MUST NOT be bindable to any subagent worker in config.yaml
    cfg_dict = yaml.safe_load(DEFAULT_CONFIG_YAML)
    cfg_dict["workers"]["opus_acc01"]["quota_bucket"] = "fable"
    with pytest.raises(ConfigValidationError, match="quota_bucket"):
        parse_and_validate_config(yaml.safe_dump(cfg_dict))


def test_agy_default_mode_supports_macos_keychain_without_legacy_token_file(
    tmp_path: Path, monkeypatch
) -> None:
    import agent_broker.adapters.agy as agy_mod
    from agent_broker.proc import compute_cred_fingerprint

    fake_home = tmp_path / "home"
    (fake_home / "Library" / "Keychains").mkdir(parents=True)
    monkeypatch.setattr(agy_mod, "_account_home_dir", lambda acct: fake_home)

    def _fake_probe(cmd, env, timeout_s):
        # Write applyAuthResult to the --log-file passed in cmd
        log_idx = cmd.index("--log-file")
        Path(cmd[log_idx + 1]).write_text(
            "I1128 04:18:10 keyring.go:64] keyringAuth: loaded token\n"
            "I1128 04:18:10 server_oauth.go:221] applyAuthResult: email=user@example.com, authMethod=consumer\n",
            encoding="utf-8",
        )
        payload = {
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"window": "weekly", "remaining_fraction": 0.72, "reset_time": "2026-12-03T07:03:39Z"},
                                {"window": "5h", "remaining_fraction": 0.99, "reset_time": "2026-11-28T00:50:12Z"},
                            ],
                        }
                    ]
                }
            }
        }
        return 0, json.dumps(payload), ""

    monkeypatch.setattr(agy_mod, "run_probe_subprocess", _fake_probe)

    drv = DriverConfig(driver_id="agy", binary="agy")
    acct_default = AccountConfig(
        account_id="agy_acc01",
        driver="agy",
        auth_isolation=AuthIsolationConfig(mode="default"),
    )
    wrk = WorkerConfig(worker_id="neo_acc01", account="agy_acc01", quota_bucket="gemini", model="gemini-4-neon-high")
    adapter = AgyAdapter()

    # 1. probe_quota succeeds via macOS Keychain when legacy token file is absent
    res = adapter.probe_quota(drv, acct_default, timeout_s=6.0)
    assert res.error_code is None
    assert res.account_subject == "user@example.com"
    assert "gemini" in res.snapshots_by_bucket
    assert round(res.snapshots_by_bucket["gemini"].windows["7d"].used_pct) == 28

    # 2. prepare_pinned_execution symlinks Library/Keychains and keeps cred_paths empty (never unlinks Keychain!)
    pin_dir = tmp_path / "pin"
    plan = adapter.prepare_pinned_execution(drv, acct_default, wrk, RoleMode.READ_ONLY, tmp_path, "hi", "a-1", pin_dir)
    assert (pin_dir / "Library" / "Keychains").is_symlink()
    assert plan.cred_paths == []
    assert plan.expected_cred_fingerprint == compute_cred_fingerprint([])

    # 3. isolated mode without token file MUST still fail closed (never fall back to Keychain)
    acct_iso = AccountConfig(
        account_id="agy_acc02",
        driver="agy",
        auth_isolation=AuthIsolationConfig(mode="isolated", env={"HOME": str(fake_home)}),
    )
    res_iso = adapter.probe_quota(drv, acct_iso, timeout_s=6.0)
    assert res_iso.error_code == ErrorCode.AUTH_ERROR

    # 4. default mode probe_quota works even without Library/Keychains or token file (delegates auth to CLI)
    #    and supports fallback email log format + renamed future group names (e.g. "Gemini 5 Models").
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    monkeypatch.setattr(agy_mod, "_account_home_dir", lambda acct: empty_home)

    def _fake_probe_future(cmd, env, timeout_s):
        log_idx = cmd.index("--log-file")
        Path(cmd[log_idx + 1]).write_text(
            "I1128 04:20:00 server_oauth.go:226] OAuth: authenticated successfully as future@example.com\n",
            encoding="utf-8",
        )
        payload = {
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini 5 Models",
                            "buckets": [
                                {"window": "weekly", "remaining_fraction": 0.60, "reset_time": "2026-12-03T07:03:39Z"},
                            ],
                        }
                    ]
                }
            }
        }
        return 0, json.dumps(payload), ""

    monkeypatch.setattr(agy_mod, "run_probe_subprocess", _fake_probe_future)
    res_fut = adapter.probe_quota(drv, acct_default, timeout_s=6.0)
    assert res_fut.error_code is None
    assert res_fut.account_subject == "future@example.com"
    assert round(res_fut.snapshots_by_bucket["gemini"].windows["7d"].used_pct) == 40


def test_claude_default_mode_uses_macos_keychain_instead_of_stale_credentials_file(
    tmp_path: Path, monkeypatch
) -> None:
    from agent_broker.proc import compute_cred_fingerprint

    fake_home = tmp_path / "home"
    (fake_home / "Library" / "Keychains").mkdir(parents=True)
    (fake_home / ".claude").mkdir(parents=True)
    (fake_home / ".claude" / ".credentials.json").write_text('{"stale":"revoked"}', encoding="utf-8")
    (fake_home / ".claude.json").write_text('{"oauthAccount":{"emailAddress":"u@example.com"}}', encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    drv = DriverConfig(driver_id="claude", binary="claude")
    acct = AccountConfig(
        account_id="claude_acc01",
        driver="claude",
        auth_isolation=AuthIsolationConfig(mode="default"),
    )
    wrk = WorkerConfig(worker_id="opus_acc01", account="claude_acc01", quota_bucket="default", model="claude-opus-5-5")
    pin_dir = tmp_path / "pin"
    plan = ClaudeAdapter().prepare_pinned_execution(drv, acct, wrk, RoleMode.READ_ONLY, tmp_path, "hi", "a-1", pin_dir)

    # Must symlink Library/Keychains, NOT copy stale .credentials.json, and NOT set CLAUDE_CONFIG_DIR
    assert (pin_dir / "Library" / "Keychains").is_symlink()
    assert not (pin_dir / ".credentials.json").exists()
    assert (pin_dir / ".claude" / "projects").is_dir()
    assert "CLAUDE_CONFIG_DIR" not in plan.env
    assert plan.env["HOME"] == str(pin_dir)
    assert plan.cred_paths == []
    assert plan.expected_cred_fingerprint == compute_cred_fingerprint([])


def test_agy_verification_required_classified_as_auth_error_with_stderr_summary() -> None:
    agy = AgyAdapter()
    stdout = json.dumps(
        {
            "event": "result",
            "result": {
                "conversation_id": "conv-36",
                "status": "ERROR",
                "response": "Partial progress before interruption.",
                "error": "Verification Required (response may be truncated)",
            },
        }
    )
    stderr = (
        "warning: --mode auto is not available for this account; continuing in the default mode.\n"
        "error: Verification Required (response may be truncated)\n"
        'AGY_ERROR: {"short_error":"PERMISSION_DENIED (code 403): Verify your account to continue.","status":"PERMISSION_DENIED","error_code":403}\n'
    )
    for rc in (1, 0):
        res = agy.parse_turn_output(stdout, stderr, rc, "gemini-4-neon-high")
        assert res.ok is False
        assert res.error_code == ErrorCode.AUTH_ERROR
        assert res.session_id == "conv-36"
        assert "AGY_ERROR:" in res.summary_text
        assert "Verify your account" in res.summary_text
        assert "Partial progress before interruption." in res.summary_text

    # Even if stderr is empty, result.error triggers AUTH_ERROR and appears in summary_text.
    res_no_err = agy.parse_turn_output(stdout, "", 0, "gemini-4-neon-high")
    assert res_no_err.ok is False
    assert res_no_err.error_code == ErrorCode.AUTH_ERROR
    assert res_no_err.summary_text.startswith("Verification Required")
    assert "Partial progress before interruption." in res_no_err.summary_text

    # Exit code 1 with warning-only stderr still inspects result.error -> AUTH_ERROR (not TASK_FAILED).
    res_warn_rc1 = agy.parse_turn_output(stdout, "warning: --mode auto unavailable\n", 1, "gemini-4-neon-high")
    assert res_warn_rc1.ok is False
    assert res_warn_rc1.error_code == ErrorCode.AUTH_ERROR
    assert res_warn_rc1.summary_text.startswith("Verification Required")

    # Message containing both "Permission denied" and "Verify your account" -> AUTH_ERROR (not PERMISSION_ERROR).
    code_both, _ = classify_error_message("Permission denied (code 403): Verify your account to continue.")
    assert code_both == ErrorCode.AUTH_ERROR

    # Long generic error line before AGY_ERROR must not crowd AGY_ERROR out of the 2000-char summary.
    long_stderr = f"error: {'X' * 2200}\nAGY_ERROR: {{\"status\":\"PERMISSION_DENIED\",\"short_error\":\"Verify your account\"}}\n"
    res_long = agy.parse_turn_output(stdout, long_stderr, 1, "gemini-4-neon-high")
    assert res_long.error_code == ErrorCode.AUTH_ERROR
    assert res_long.summary_text.startswith("AGY_ERROR:")

    # Exit code 1 with "Permission denied" on stderr + "Verification Required" in result.error -> AUTH_ERROR.
    res_perm_verify = agy.parse_turn_output(stdout, "error: Permission denied\n", 1, "gemini-4-neon-high")
    assert res_perm_verify.ok is False
    assert res_perm_verify.error_code == ErrorCode.AUTH_ERROR

    # Real write-permission error with "line 401" in partial response must stay PERMISSION_ERROR.
    stdout_perm_401 = json.dumps(
        {
            "event": "result",
            "result": {
                "conversation_id": "conv-perm",
                "status": "ERROR",
                "response": "Updated line 401 before the write failed.",
                "error": "Could not write file",
            },
        }
    )
    res_perm_401 = agy.parse_turn_output(stdout_perm_401, "error: Permission denied\n", 1, "gemini-4-neon-high")
    assert res_perm_401.ok is False
    assert res_perm_401.error_code == ErrorCode.PERMISSION_ERROR

    # Malformed usage metrics (non-dict usage, non-finite floats, bools, strings) must be skipped safely.
    bad_codex = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "th-bad"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "OK"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": "unknown", "output_tokens": True}}),
        ]
    )
    bad_res = CodexAdapter().parse_turn_output(bad_codex, "", 0, "gpt-6.2-sol")
    assert bad_res.ok is True
    # malformed usage yields no token stats; event-derived turn_steps is still recorded
    assert bad_res.context_stats == {"turn_steps": 1}

    bad_codex_str_usage = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "th-bad2"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "OK"}}),
            json.dumps({"type": "turn.completed", "usage": "unknown"}),
        ]
    )
    assert CodexAdapter().parse_turn_output(bad_codex_str_usage, "", 0, "gpt-6.2-sol").context_stats == {
        "turn_steps": 1
    }

    from agent_broker.adapters.base import safe_int

    assert safe_int(float("nan")) is None
    assert safe_int(float("inf")) is None
    assert safe_int(float("-inf")) is None
    assert safe_int(True) is None
    assert safe_int(12.6) == 13


def test_adapters_extract_context_stats_and_keep_verdict_parsing() -> None:
    review_body = (
        "Findings: 0 P0, 0 P1.\n\n"
        "### Review Context & Next-Round Advice\n"
        "1. **Context health**: Clean and complete.\n"
        "2. **Next-round recommendation**: `reuse_same_reviewer` — only tiny polish left.\n"
        '{"review_verdict": "approved"}'
    )

    # 1. AGY: per-step latest_context_tokens + session cumulative totals.
    agy_stdout = "\n".join(
        [
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "agent_response",
                        "usage": {"input_tokens": 2000, "cache_read_tokens": 120000, "output_tokens": 300},
                    },
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "agent_response",
                        "usage": {"input_tokens": 2644, "cache_read_tokens": 383215, "output_tokens": 614},
                    },
                }
            ),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "conv-agy",
                        "status": "SUCCESS",
                        "response": review_body,
                        "num_turns": 4,
                        "duration_seconds": 182.4,
                        "usage": {
                            "input_tokens": 50000,
                            "cache_read_tokens": 1200000,
                            "output_tokens": 8000,
                        },
                    },
                }
            ),
        ]
    )
    agy_res = AgyAdapter().parse_turn_output(agy_stdout, "", 0, "gemini-4-neon-high", is_code_review=True)
    assert agy_res.ok is True
    assert agy_res.review_verdict is not None and agy_res.review_verdict.value == "approved"
    assert agy_res.context_stats == {
        "latest_context_tokens": 385859,
        "session_input_tokens": 50000,
        "session_cache_read_tokens": 1200000,
        "session_output_tokens": 8000,
        "session_turns": 4,
        "session_duration_seconds": 182,
    }

    # 2. Claude: iterations[-1] latest_context_tokens + modelUsage.contextWindow.
    claude_stdout = json.dumps(
        {
            "type": "result",
            "session_id": "sid-cl",
            "is_error": False,
            "result": review_body,
            "num_turns": 7,
            "usage": {
                "input_tokens": 34,
                "cache_read_input_tokens": 900000,
                "output_tokens": 4100,
                "iterations": [
                    {"input_tokens": 10, "cache_read_input_tokens": 200000, "cache_creation_input_tokens": 1000},
                    {"input_tokens": 2, "cache_read_input_tokens": 476651, "cache_creation_input_tokens": 3103},
                ],
            },
            "modelUsage": {"claude-opus-5-5": {"contextWindow": 1000000}},
        }
    )
    cl_res = ClaudeAdapter().parse_turn_output(claude_stdout, "", 0, "claude-opus-5-5", is_code_review=True)
    assert cl_res.ok is True
    assert cl_res.review_verdict is not None and cl_res.review_verdict.value == "approved"
    assert cl_res.context_stats == {
        "latest_context_tokens": 479756,
        "context_window": 1000000,
        "turn_input_tokens": 34,
        "turn_cache_read_tokens": 900000,
        "turn_output_tokens": 4100,
        "turn_steps": 7,
    }

    # 3. Codex: turn-cumulative usage from turn.completed.
    codex_stdout = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "th-rev"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": review_body}}),
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 475819, "cached_input_tokens": 401664, "output_tokens": 4186},
                }
            ),
        ]
    )
    cx_res = CodexAdapter().parse_turn_output(codex_stdout, "", 0, "gpt-6.2-sol", is_code_review=True)
    assert cx_res.ok is True
    assert cx_res.review_verdict is not None and cx_res.review_verdict.value == "approved"
    assert cx_res.context_stats == {
        "turn_input_tokens": 475819,
        "turn_cached_input_tokens": 401664,
        "turn_output_tokens": 4186,
        "turn_steps": 1,
    }


def test_review_prompt_injection_only_for_review_roles(tmp_path: Path) -> None:
    from agent_broker.config import DEFAULT_CONFIG_YAML
    from agent_broker.runner import BrokerService

    cfg = tmp_path / "config.yaml"
    cfg.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
    svc = BrokerService(config_path=cfg, state_dir=tmp_path / "state")
    repo = tmp_path / "repo"
    repo.mkdir()

    for role in ("review", "plan_review", "code_review"):
        p1 = svc._build_full_prompt(
            {"task_id": "t-rev1", "role": role, "repo_root": str(repo), "source_task_id": None},
            {"turn_id": 1, "prompt": "Review the plan."},
            repo,
            "codex",
        )
        assert "### Review Evidence Standard (Mandatory for P0/P1)" in p1
        assert "real production conditions" in p1
        assert "### Review Session Hygiene (Required Closing Lines)" in p1
        assert "review turn #1 of task `t-rev1`" in p1
        assert "reuse_same_reviewer" in p1 and "new_reviewer" in p1
        assert "verify against current files on disk" not in p1

        p2_fresh = svc._build_full_prompt(
            {"task_id": "t-rev1", "role": role, "repo_root": str(repo), "source_task_id": None, "session_id": None},
            {"turn_id": 2, "prompt": "Re-review after failed turn 1 without session_id."},
            repo,
            "codex",
        )
        assert "review turn #2 of task `t-rev1`" in p2_fresh
        assert "verify against current files on disk" not in p2_fresh

        p2_reused = svc._build_full_prompt(
            {"task_id": "t-rev1", "role": role, "repo_root": str(repo), "source_task_id": None, "session_id": "sess-1"},
            {"turn_id": 2, "prompt": "Re-review after edits."},
            repo,
            "codex",
        )
        assert "review turn #2 of task `t-rev1`" in p2_reused
        assert "verify against current files on disk" in p2_reused

    for non_review_role in ("implement", "test", "explore"):
        p_other = svc._build_full_prompt(
            {"task_id": "t-imp1", "role": non_review_role, "repo_root": str(repo), "source_task_id": None},
            {"turn_id": 1, "prompt": "Do work."},
            repo,
            "agy",
        )
        assert "### Review Evidence Standard" not in p_other
        assert "### Review Session Hygiene" not in p_other


def test_adapters_expose_untruncated_final_reply_text_for_plan_reviews() -> None:
    from agent_broker.adapters.agy import AgyAdapter
    from agent_broker.adapters.claude import ClaudeAdapter
    from agent_broker.adapters.codex import CodexAdapter
    from agent_broker.plan_review import parse_plan_review_result_line

    result_line = "PLAN_REVIEW_RESULT P0=0 P1=0 P2=1 同类问题=有 根源消灭=不适用"
    long_pad = "A" * 4500

    # 1. Codex: intermediate message with result line MUST NOT count; final message past 4000-char summary truncation DOES count
    codex_intermediate_only = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"Draft\n{result_line}"}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Final summary without result line."}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}),
        ]
    )
    cx_mid = CodexAdapter().parse_turn_output(codex_intermediate_only, "", 0, "gpt-6.2-sol")
    assert cx_mid.ok is True
    assert cx_mid.final_reply_text == "Final summary without result line."
    assert parse_plan_review_result_line(cx_mid.final_reply_text).valid is False

    codex_long_final = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "th-2"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Checking files..."}}),
            json.dumps({
                "type": "item.completed",
                "item": {"type": "agent_message", "text": f"{long_pad}\n{result_line}\nClosing remarks."},
            }),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}),
        ]
    )
    cx_long = CodexAdapter().parse_turn_output(codex_long_final, "", 0, "gpt-6.2-sol")
    assert cx_long.ok is True
    assert len(cx_long.summary_text) <= 4000
    assert result_line not in cx_long.summary_text
    assert cx_long.final_reply_text is not None and result_line in cx_long.final_reply_text
    parsed_cx = parse_plan_review_result_line(cx_long.final_reply_text)
    assert parsed_cx.valid is True and parsed_cx.p0 == 0 and parsed_cx.p1 == 0 and parsed_cx.p2 == 1

    # 2. Claude: untruncated result.result past 4000 chars
    claude_long = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init", "session_id": "cl-1", "model": "claude-opus-5-5"}),
            json.dumps({
                "type": "result",
                "session_id": "cl-1",
                "is_error": False,
                "result": f"{long_pad}\n{result_line}\nTail.",
                "usage": {"input_tokens": 10, "output_tokens": 20},
            }),
        ]
    )
    cl_res = ClaudeAdapter().parse_turn_output(claude_long, "", 0, "claude-opus-5-5")
    assert cl_res.ok is True
    assert len(cl_res.summary_text) <= 4000
    assert cl_res.final_reply_text is not None and result_line in cl_res.final_reply_text
    assert parse_plan_review_result_line(cl_res.final_reply_text).valid is True

    # 3. AGY: multi-step agent_response — ONLY last step counts (untruncated); intermediate-only fails as missing line
    agy_multi_long = "\n".join(
        [
            json.dumps({"event": "init", "conversation_id": "ag-1", "init": {"model": "gemini-4-neon-high"}}),
            json.dumps({"event": "step_update", "step_update": {"step_index": 1, "step_type": "agent_response", "text_delta": "Working..."}}),
            json.dumps({"event": "step_update", "step_update": {"step_index": 2, "step_type": "agent_response", "text_delta": f"{long_pad}\n"}}),
            json.dumps({"event": "step_update", "step_update": {"step_index": 2, "step_type": "agent_response", "text_delta": f"{result_line}\nDone."}}),
            json.dumps({"event": "result", "result": {"conversation_id": "ag-1", "status": "SUCCESS", "response": f"Working...\n{long_pad}\n{result_line}\nDone."}}),
        ]
    )
    ag_ok = AgyAdapter().parse_turn_output(agy_multi_long, "", 0, "gemini-4-neon-high")
    assert ag_ok.ok is True
    assert len(ag_ok.summary_text) <= 4000
    assert ag_ok.final_reply_text is not None and result_line in ag_ok.final_reply_text
    assert parse_plan_review_result_line(ag_ok.final_reply_text).valid is True

    # AGY multi-step where ONLY intermediate step had result_line and result.response concatenated both steps
    agy_mid_only = "\n".join(
        [
            json.dumps({"event": "init", "conversation_id": "ag-2", "init": {"model": "gemini-4-neon-high"}}),
            json.dumps({"event": "step_update", "step_update": {"step_index": 1, "step_type": "agent_response", "text_delta": f"Intermediate\n{result_line}"}}),
            json.dumps({"event": "step_update", "step_update": {"step_index": 2, "step_type": "agent_response", "text_delta": "Final step without result line."}}),
            json.dumps({"event": "result", "result": {"conversation_id": "ag-2", "status": "SUCCESS", "response": f"Intermediate\n{result_line}\nFinal step without result line."}}),
        ]
    )
    ag_mid = AgyAdapter().parse_turn_output(agy_mid_only, "", 0, "gemini-4-neon-high")
    assert ag_mid.ok is True
    assert ag_mid.final_reply_text == "Final step without result line."
    assert parse_plan_review_result_line(ag_mid.final_reply_text).error_code == "missing_result_line"

    # AGY event="result" ONLY (no agent_response step_update) -> result.response stays display-only; final_reply_text is None
    agy_result_only = "\n".join(
        [
            json.dumps({"event": "init", "conversation_id": "ag-3", "init": {"model": "gemini-4-neon-high"}}),
            json.dumps({"event": "result", "result": {"conversation_id": "ag-3", "status": "SUCCESS", "response": f"Combined\n{result_line}"}}),
        ]
    )
    ag_res_only = AgyAdapter().parse_turn_output(agy_result_only, "", 0, "gemini-4-neon-high")
    assert ag_res_only.ok is True
    assert result_line in ag_res_only.summary_text
    assert ag_res_only.final_reply_text is None
    assert parse_plan_review_result_line(ag_res_only.final_reply_text).error_code == "missing_result_line"

    # AGY single-JSON envelope fallback -> standalone response IS final_reply_text (untruncated)
    agy_single_json = json.dumps(
        {"conversation_id": "ag-4", "status": "SUCCESS", "response": f"{long_pad}\n{result_line}"}
    )
    ag_single = AgyAdapter().parse_turn_output(agy_single_json, "", 0, "gemini-4-neon-high")
    assert ag_single.ok is True
    assert ag_single.final_reply_text is not None and result_line in ag_single.final_reply_text
    assert parse_plan_review_result_line(ag_single.final_reply_text).valid is True
