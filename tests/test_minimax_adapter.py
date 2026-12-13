"""Tests for isolated MiniMaxAdapter, inverted remains parsing, PAYG mode, implement-only + concurrency routing."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import time
from urllib.error import HTTPError

import pytest
import yaml

from agent_broker.adapters import build_default_registry
from agent_broker.adapters.minimax import MiniMaxAdapter, parse_minimax_remains_payload
from agent_broker.config import DEFAULT_CONFIG_YAML, parse_and_validate_config
from agent_broker.models import (
    AccountConfig,
    AccountRuntimeInfo,
    AuthIsolationConfig,
    DriverConfig,
    ErrorCode,
    QuotaSnapshot,
    RoleMode,
    RuntimeRoutingState,
    WindowUsage,
    WorkerConfig,
)
from agent_broker.router import compute_subject_hash, make_quota_scope_id, route_turn
from agent_broker.tmux_status import render_tmux_status, strip_tmux_tags


def test_minimax_adapter_registered_and_isolated_from_claude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = build_default_registry()
    adapter = reg.get("minimax")
    assert isinstance(adapter, MiniMaxAdapter)

    cfg_dir = tmp_path / "mm_cfg"
    cfg_dir.mkdir()
    key_file = cfg_dir / "api_key"
    key_file.write_text("sk-cp-minimax-secret-key\n", encoding="utf-8")
    os.chmod(key_file, 0o600)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-leak")

    drv = DriverConfig(driver_id="minimax", binary="claude", capabilities=(RoleMode.WRITE,))
    acct = AccountConfig(
        account_id="minimax_acc01",
        driver="minimax",
        max_concurrency=2,
        auth_isolation=AuthIsolationConfig(
            mode="isolated",
            env={
                "MINIMAX_CONFIG_DIR": str(cfg_dir),
                "MINIMAX_BASE_URL": "https://api.minimaxi.com/anthropic/",
            },
        ),
    )
    wrk = WorkerConfig(
        worker_id="minimax_acc01",
        account="minimax_acc01",
        quota_bucket="default",
        model="MiniMax-M4",
        max_concurrency=2,
        roles_allowed=("implement",),
    )
    pin_dir = tmp_path / "pin_mm"
    plan = adapter.prepare_pinned_execution(
        drv, acct, wrk, RoleMode.WRITE, tmp_path, "implement feature", "a-1", pin_dir
    )

    assert not (pin_dir / "Library" / "Keychains").exists()
    assert (pin_dir / ".claude.json").is_file()
    assert plan.env["HOME"] == str(pin_dir)
    assert plan.env["CLAUDE_CONFIG_DIR"] == str(pin_dir)
    assert plan.env["ANTHROPIC_BASE_URL"] == "https://api.minimaxi.com/anthropic"
    assert plan.env["ANTHROPIC_AUTH_TOKEN"] == "sk-cp-minimax-secret-key"
    assert plan.env["ANTHROPIC_MODEL"] == "MiniMax-M4"
    assert plan.env["ANTHROPIC_SMALL_FAST_MODEL"] == "MiniMax-M4"
    assert plan.env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert "ANTHROPIC_API_KEY" not in plan.env

    pinned_key = pin_dir / "api_key"
    assert pinned_key.is_file()
    assert stat.S_IMODE(pinned_key.stat().st_mode) == 0o400
    assert plan.cred_paths == [str(pinned_key)]
    assert plan.expected_cred_fingerprint


def test_parse_minimax_remains_inverts_usage_count_as_remaining() -> None:
    now = 1_800_000_000.0
    payload = {
        "base_resp": {"status_code": 0, "status_msg": "success"},
        "model_remains": [
            {"model_name": "speech-02", "current_interval_total_count": 100, "current_interval_usage_count": 10},
            {
                "model_name": "MiniMax-M4",
                "current_interval_total_count": 1500,
                "current_interval_usage_count": 1444,  # REMAINING count! Used = 56 -> 3.733%
                "end_time": int((now + 7200) * 1000),
                "current_weekly_total_count": 10000,
                "current_weekly_usage_count": 8000,  # REMAINING count! Used = 2000 -> 20.0%
                "weekly_end_time": int((now + 5 * 86400) * 1000),
            },
        ],
    }
    w = parse_minimax_remains_payload(payload, now=now)
    assert w["5h"].used_pct == pytest.approx((56 / 1500) * 100.0)
    assert w["5h"].resets_at == pytest.approx(now + 7200)
    assert w["7d"].used_pct == pytest.approx(20.0)
    assert w["7d"].resets_at == pytest.approx(now + 5 * 86400)

    # 5h-only (e.g. Go plan without weekly count) mirrors into required 7d
    p_5h_only = {
        "model_remains": [
            {
                "model_name": "MiniMax-M4",
                "current_interval_total_count": 100,
                "current_interval_usage_count": 75,  # 75 remaining -> 25% used
                "remains_time": 3600_000,  # 1 hour in ms
            }
        ]
    }
    w2 = parse_minimax_remains_payload(p_5h_only, now=now)
    assert w2["5h"].used_pct == pytest.approx(25.0)
    assert w2["7d"].used_pct == pytest.approx(25.0)
    assert w2["5h"].resets_at == pytest.approx(now + 3600.0)

    # New M4 Token Plan schema (total_count=0, explicit remaining_percent fields, model_name="general")
    p_m4 = {
        "model_remains": [
            {
                "start_time": int(now * 1000),
                "end_time": int((now + 18000) * 1000),
                "current_interval_total_count": 0,
                "current_interval_usage_count": 0,
                "model_name": "general",
                "current_weekly_total_count": 0,
                "current_weekly_usage_count": 0,
                "weekly_end_time": int((now + 7 * 86400) * 1000),
                "current_interval_remaining_percent": 100,
                "current_weekly_remaining_percent": 82,
            }
        ],
        "base_resp": {"status_code": 0, "status_msg": "success"},
    }
    w3 = parse_minimax_remains_payload(p_m4, now=now)
    assert w3["5h"].used_pct == pytest.approx(0.0)
    assert w3["5h"].resets_at is None  # rolling unstarted 5h stays inactive
    assert w3["7d"].used_pct == pytest.approx(18.0)
    assert w3["7d"].resets_at == pytest.approx(now + 7 * 86400)


def test_minimax_probe_quota_plan_payg_and_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = MiniMaxAdapter()
    drv = DriverConfig(driver_id="minimax", binary="claude", capabilities=(RoleMode.WRITE,))
    cfg_dir = tmp_path / "mm_cfg"
    cfg_dir.mkdir()
    acct = AccountConfig(
        account_id="minimax_acc01",
        driver="minimax",
        auth_isolation=AuthIsolationConfig(mode="isolated", env={"MINIMAX_CONFIG_DIR": str(cfg_dir)}),
    )

    # Missing key -> AUTH_ERROR
    assert adapter.probe_quota(drv, acct, 5.0).error_code == ErrorCode.AUTH_ERROR

    (cfg_dir / "api_key").write_text("sk-cp-secret-mm", encoding="utf-8")

    # PAYG mode succeeds locally without hitting remains endpoint
    acct_payg = AccountConfig(
        account_id="minimax_acc01",
        driver="minimax",
        auth_isolation=AuthIsolationConfig(
            mode="isolated",
            env={"MINIMAX_CONFIG_DIR": str(cfg_dir), "MINIMAX_BILLING_MODE": "payg"},
        ),
    )
    r_payg = adapter.probe_quota(drv, acct_payg, 5.0)
    assert r_payg.error_code is None
    assert r_payg.account_subject is not None and "sk-cp-secret-mm" not in r_payg.account_subject
    assert r_payg.snapshots_by_bucket["default"].windows["7d"].used_pct == 0.0
    assert r_payg.snapshots_by_bucket["default"].source == "payg_local"

    # Plan mode: status_code=1004 -> AUTH_ERROR
    class FakeResp:
        def __init__(self, obj: dict) -> None:
            self._obj = obj

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps(self._obj).encode("utf-8")

    monkeypatch.setattr(
        "agent_broker.adapters.minimax.urlopen",
        lambda req, timeout=5: FakeResp({"base_resp": {"status_code": 1004, "status_msg": "cookie missing"}}),
    )
    assert adapter.probe_quota(drv, acct, 5.0).error_code == ErrorCode.AUTH_ERROR

    # Plan mode: valid response
    monkeypatch.setattr(
        "agent_broker.adapters.minimax.urlopen",
        lambda req, timeout=5: FakeResp(
            {
                "base_resp": {"status_code": 0, "status_msg": "success"},
                "model_remains": [
                    {
                        "model_name": "MiniMax-M4",
                        "current_interval_total_count": 1000,
                        "current_interval_usage_count": 900,
                        "current_weekly_total_count": 5000,
                        "current_weekly_usage_count": 3500,
                    }
                ],
            }
        ),
    )
    r_ok = adapter.probe_quota(drv, acct, 5.0)
    assert r_ok.error_code is None
    assert r_ok.snapshots_by_bucket["default"].windows["5h"].used_pct == pytest.approx(10.0)
    assert r_ok.snapshots_by_bucket["default"].windows["7d"].used_pct == pytest.approx(30.0)

    # HTTP 429 -> QUOTA_BLOCKED
    def _raise_429(req, timeout=5):
        raise HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b""))

    monkeypatch.setattr("agent_broker.adapters.minimax.urlopen", _raise_429)
    assert adapter.probe_quota(drv, acct, 5.0).error_code == ErrorCode.QUOTA_BLOCKED


def test_minimax_implement_only_and_max_concurrency_2_routing(tmp_path: Path) -> None:
    d = yaml.safe_load(DEFAULT_CONFIG_YAML)
    d["drivers"]["minimax"] = {
        "binary": "claude",
        "enabled": True,
        "capabilities": ["write"],
        "probe": {"enabled": True, "timeout_seconds": 6},
        "allowed_models": ["MiniMax-M4", "MiniMax-M2.7", "MiniMax-M2.5"],
    }
    d["accounts"]["minimax_acc01"] = {
        "driver": "minimax",
        "enabled": True,
        "label": "MiniMax Token Plan",
        "max_concurrency": 2,
        "auth_isolation": {
            "mode": "isolated",
            "env": {
                "MINIMAX_CONFIG_DIR": str(tmp_path / "mm_cfg"),
                "MINIMAX_BASE_URL": "https://api.minimaxi.com/anthropic",
            },
        },
    }
    d["workers"]["minimax_acc01"] = {
        "account": "minimax_acc01",
        "quota_bucket": "default",
        "model": "MiniMax-M4",
        "enabled": True,
        "weight": 1.0,
        "max_concurrency": 2,
        "roles_allowed": ["implement"],
    }
    d["pools"]["execution"]["tiers"][0]["workers"].append("minimax_acc01")
    cfg = parse_and_validate_config(yaml.safe_dump(d))

    now = time.time()
    mm_sub = compute_subject_hash("minimax:abc@api.minimaxi.com")
    mm_scope = make_quota_scope_id("minimax", mm_sub, "default")
    neo_sub = compute_subject_hash("agy@example.com")
    neo_scope = make_quota_scope_id("agy", neo_sub, "gemini")

    snaps = {
        mm_scope: QuotaSnapshot(
            quota_scope_id=mm_scope,
            driver="minimax",
            bucket="default",
            windows={
                "5h": WindowUsage("5h", 5.0, now + 3600, required=False),
                "7d": WindowUsage("7d", 10.0, now + 5 * 86400, required=True),
            },
            ordinary_usage_allowed=True,
            probe_started_at=now - 5,
            observed_at=now - 2,
            source="minimax_remains_api",
        ),
        neo_scope: QuotaSnapshot(
            quota_scope_id=neo_scope,
            driver="agy",
            bucket="gemini",
            windows={
                "5h": WindowUsage("5h", 30.0, now + 3600, required=False),
                "7d": WindowUsage("7d", 30.0, now + 5 * 86400, required=True),
            },
            ordinary_usage_allowed=True,
            probe_started_at=now - 5,
            observed_at=now - 2,
            source="cli_probe",
        ),
    }
    acct_info = {
        "minimax_acc01": AccountRuntimeInfo("minimax_acc01", "minimax:abc@api.minimaxi.com", mm_sub),
        "agy_acc01": AccountRuntimeInfo("agy_acc01", "agy@example.com", neo_sub),
    }

    def _rt(in_use: int = 0) -> RuntimeRoutingState:
        return RuntimeRoutingState(
            now=now,
            account_info=acct_info,
            snapshots=snaps,
            cooldowns={},
            sticky_blocks={},
            global_in_use=in_use,
            account_in_use={"minimax_acc01": in_use} if in_use else {},
            worker_in_use={"minimax_acc01": in_use} if in_use else {},
            scope_inflight={mm_scope: in_use} if in_use else {},
            scope_unreconciled_ended={},
            scope_local_recent_runs={},
            review_inflight=0,
            worker_last_dispatched={},
        )

    # 1. role="implement" picks minimax_acc01
    assert route_turn(cfg, _rt(0), "implement").selected_worker_id == "minimax_acc01"

    # 2. role="test" NEVER picks minimax_acc01
    dec_test = route_turn(cfg, _rt(0), "test")
    assert dec_test.selected_worker_id != "minimax_acc01"
    mm_test_eval = [e for e in dec_test.evaluations if e.worker_id == "minimax_acc01"][0]
    assert mm_test_eval.eligible is False
    assert mm_test_eval.reason == ErrorCode.CAPABILITY_UNSUPPORTED

    # 3. 3rd concurrent implement blocked by max_concurrency=2
    dec_3rd = route_turn(cfg, _rt(2), "implement")
    assert dec_3rd.selected_worker_id != "minimax_acc01"
    mm_eval = [e for e in dec_3rd.evaluations if e.worker_id == "minimax_acc01"][0]
    assert mm_eval.reason == ErrorCode.CONCURRENCY_FULL


def test_tmux_renders_minimax_pill_remaining_pct() -> None:
    now = 1_800_000_000.0
    payload = {
        "workers": [
            {
                "worker_id": "minimax_acc01",
                "driver": "minimax",
                "account": "minimax_acc01",
                "quota_key": "minimax_acc01:default",
                "freshness": "fresh",
                "observed_at": now - 10,
                "windows": {
                    "5h": {"used_pct": 10, "resets_at": now + 3 * 3600},
                    "7d": {"used_pct": 20, "resets_at": now + 5 * 86400},
                },
            }
        ]
    }
    wide = render_tmux_status(payload, now=now)
    narrow = render_tmux_status(payload, narrow=True, now=now)
    assert "#[bg=colour218]" in wide
    assert strip_tmux_tags(wide) == " MiniMax 5D80% "
    assert strip_tmux_tags(narrow) == " MM 5D80% "

    # Disabled standby workers do not clutter tmux status bar
    payload_disabled = {"workers": [dict(payload["workers"][0], enabled=False)]}
    assert "MiniMax" not in strip_tmux_tags(render_tmux_status(payload_disabled, now=now))


def test_engine_status_reports_fresh_for_implement_only_minimax(tmp_path: Path) -> None:
    from agent_broker.runner import BrokerService

    d = yaml.safe_load(DEFAULT_CONFIG_YAML)
    d["drivers"]["minimax"] = {
        "binary": "claude",
        "enabled": True,
        "capabilities": ["write"],
        "probe": {"enabled": True, "timeout_seconds": 6},
        "allowed_models": ["MiniMax-M4"],
    }
    d["accounts"]["minimax_acc01"] = {
        "driver": "minimax",
        "enabled": True,
        "label": "MiniMax Explore",
        "auth_isolation": {
            "mode": "isolated",
            "env": {"MINIMAX_CONFIG_DIR": str(tmp_path / "mm_cfg")},
        },
    }
    d["workers"]["minimax_acc01"] = {
        "account": "minimax_acc01",
        "quota_bucket": "default",
        "model": "MiniMax-M4",
        "enabled": True,
        "weight": 1.0,
        "roles_allowed": ["implement"],
    }
    d["pools"]["execution"]["tiers"][0]["workers"].append("minimax_acc01")

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(d), encoding="utf-8")
    os.chmod(cfg_path, 0o600)

    svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")
    cfg_loaded, _ = svc.load_config()

    now = time.time()
    sub = "minimax:test@api.minimaxi.com"
    sub_hash = compute_subject_hash(sub)
    scope_id = make_quota_scope_id("minimax", sub_hash, "default")
    snap = QuotaSnapshot(
        quota_scope_id=scope_id,
        driver="minimax",
        bucket="default",
        windows={"7d": WindowUsage("7d", 1.0, now + 6 * 86400, required=True)},
        ordinary_usage_allowed=True,
        probe_started_at=now - 2,
        observed_at=now - 1,
        source="minimax_remains_api",
    )
    svc.db.commit_probe_snapshot(
        cfg_loaded,
        "minimax_acc01",
        sub,
        None,
        probe_seq=1,
        probe_started_at=now - 2,
        snapshots=[snap],
        now=now,
    )

    status = svc.engine_status(refresh=False)
    mm = [w for w in status["workers"] if w["worker_id"] == "minimax_acc01"][0]
    assert mm["enabled"] is True
    assert mm["freshness"] == "fresh"
    assert mm["eligible"] is True
    assert mm["reject_reason"] is None

    rendered = strip_tmux_tags(render_tmux_status({"workers": [mm]}, now=now))
    assert "MiniMax~" not in rendered
    assert "MiniMax 6D99%" in rendered


def test_minimax_default_implement_only_but_explicit_worker_override_allows_any_role(tmp_path: Path) -> None:
    import subprocess
    from agent_broker.db import BrokerDBError
    from agent_broker.models import AttemptStatus
    from agent_broker.runner import BrokerService

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    d = yaml.safe_load(DEFAULT_CONFIG_YAML)
    d["drivers"]["minimax"] = {
        "binary": "claude",
        "enabled": True,
        "capabilities": ["read_only", "write"],
        "probe": {"enabled": True, "timeout_seconds": 6},
        "allowed_models": ["MiniMax-M4"],
    }
    d["accounts"]["minimax_acc01"] = {
        "driver": "minimax",
        "enabled": True,
        "label": "MiniMax Explore",
        "auth_isolation": {
            "mode": "isolated",
            "env": {"MINIMAX_CONFIG_DIR": str(tmp_path / "mm_cfg")},
        },
    }
    d["workers"]["minimax_acc01"] = {
        "account": "minimax_acc01",
        "quota_bucket": "default",
        "model": "MiniMax-M4",
        "effort": "high",
        "enabled": True,
        "weight": 1.0,
        "roles_allowed": ["implement"],
    }
    d["pools"]["execution"]["tiers"][0]["workers"].append("minimax_acc01")

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(d), encoding="utf-8")
    os.chmod(cfg_path, 0o600)

    svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")
    cfg_loaded, _ = svc.load_config()

    now = time.time()
    mm_sub = "minimax:test@api.minimaxi.com"
    mm_hash = compute_subject_hash(mm_sub)
    mm_scope = make_quota_scope_id("minimax", mm_hash, "default")
    svc.db.commit_probe_snapshot(
        cfg_loaded,
        "minimax_acc01",
        mm_sub,
        None,
        probe_seq=1,
        probe_started_at=now - 2,
        snapshots=[
            QuotaSnapshot(
                quota_scope_id=mm_scope,
                driver="minimax",
                bucket="default",
                windows={"7d": WindowUsage("7d", 1.0, now + 6 * 86400, required=True)},
                ordinary_usage_allowed=True,
                probe_started_at=now - 2,
                observed_at=now - 1,
                source="minimax_remains_api",
            )
        ],
        now=now,
    )

    # 1. Default automatic routing (worker=None): explore/review/test NEVER pick minimax_acc01.
    with svc.db.readonly() as conn:
        state = svc.db.build_routing_state(conn, cfg_loaded, now)
    assert route_turn(cfg_loaded, state, "implement").selected_worker_id == "minimax_acc01"
    for other_role in ("explore", "review", "test"):
        dec = route_turn(cfg_loaded, state, other_role)
        assert dec.selected_worker_id != "minimax_acc01"

    # 2. Explicit driver ("minimax") or worker_id ("minimax_acc01") allows explore / review / test!
    for role_name, req_w in (("explore", "minimax"), ("review", "minimax_acc01"), ("test", "minimax")):
        created = svc.create_task(role=role_name, prompt="Evaluate MiniMax", workdir=str(repo), worker=req_w)
        assert created["requested_worker"] == req_w
        claim = svc.db.claim_attempt(cfg_loaded, created["task_id"], 1, os.getpid(), "0", now=now)
        assert claim.claimed is True
        assert claim.decision.selected_worker_id == "minimax_acc01"
        assert claim.decision.selected_tier_name == "explicit"
        assert claim.decision.announce_fallback is False
        # Clean up attempt so subsequent claims don't hit concurrency
        assert svc.db.cas_start_running(claim.attempt_id, os.getpid(), "0", 60, now=now + 0.5)[0]
        assert svc.db.cas_complete_attempt(
            claim.attempt_id,
            status=AttemptStatus.COMPLETED,
            summary={"conclusion": "ok"},
            session_id=f"sess-{role_name}",
            now=now + 1,
        )
        # Turn 2 sticky resume on explicitly requested non-implement role ALSO succeeds!
        t2 = svc.reply_task(created["task_id"], 1, "Follow up")
        claim2 = svc.db.claim_attempt(cfg_loaded, created["task_id"], t2["turn_id"], os.getpid(), "0", now=now + 2)
        assert claim2.claimed is True
        assert claim2.decision.selected_worker_id == "minimax_acc01"
        assert svc.db.cas_start_running(claim2.attempt_id, os.getpid(), "0", 60, now=now + 2.5)[0]
        assert svc.db.cas_complete_attempt(
            claim2.attempt_id,
            status=AttemptStatus.COMPLETED,
            summary={"conclusion": "ok2"},
            session_id=f"sess-{role_name}",
            now=now + 3,
        )

    # 3. Unknown requested worker fails fast at create_task with CONFIG_ERROR.
    with pytest.raises(BrokerDBError) as ei:
        svc.create_task(role="explore", prompt="x", workdir=str(repo), worker="nonexistent_engine")
    assert ei.value.code == ErrorCode.CONFIG_ERROR

    # 4. _accounts_to_refresh includes minimax_acc01 when requested_worker="minimax" even on role="explore".
    due = svc._accounts_to_refresh(cfg_loaded, role_name="explore", requested_worker="minimax", force=True, now=now)
    assert "minimax_acc01" in due

    # 5. Legacy MCP sessions (create_task WITHOUT worker) can pin via CLI `agent-broker run <tid> 1 --worker minimax`!
    legacy_created = svc.create_task(role="review", prompt="Legacy MCP session review", workdir=str(repo))
    assert legacy_created["requested_worker"] is None
    svc.db.set_requested_worker(legacy_created["task_id"], "minimax", now=now + 5)
    claim_cli = svc.db.claim_attempt(cfg_loaded, legacy_created["task_id"], 1, os.getpid(), "0", now=now + 6)
    assert claim_cli.claimed is True
    assert claim_cli.decision.selected_worker_id == "minimax_acc01"
    assert claim_cli.decision.selected_tier_name == "explicit"

    # CLI parser accepts `agent-broker run <tid> 1 --worker minimax` and forwards worker to run_turn.
    import agent_broker.cli as cli_mod

    captured: list[tuple[str, int, str | None]] = []

    class _FakeSvc:
        def run_turn(self, tid: str, turn_id: int, *, worker: str | None = None) -> dict:
            captured.append((tid, turn_id, worker))
            return {"task_id": tid, "turn_id": turn_id, "status": "completed"}

    orig_cls = cli_mod.BrokerService
    cli_mod.BrokerService = lambda: _FakeSvc()  # type: ignore[assignment,misc]
    try:
        rc = cli_mod.main(["run", "t-1234567890", "1", "--worker", "minimax"])
    finally:
        cli_mod.BrokerService = orig_cls  # type: ignore[assignment]
    assert rc == 0
    assert captured == [("t-1234567890", 1, "minimax")]


def test_minimax_mcode_launch_and_parse(tmp_path: Path) -> None:
    from agent_broker.progress import _format_claude_or_codex_event

    cfg_dir = tmp_path / "mm_cfg"
    cfg_dir.mkdir()
    (cfg_dir / "api_key").write_text("sk-cp-test-key-123456\n", encoding="utf-8")

    driver = DriverConfig(
        driver_id="minimax",
        binary="/Users/hft/.minimax-code/bin/mcode",
        enabled=True,
        capabilities=("read_only", "write"),
        allowed_models=("MiniMax-M4",),
    )
    account = AccountConfig(
        account_id="minimax_acc01",
        driver="minimax",
        auth_isolation=AuthIsolationConfig(mode="isolated", env={"MINIMAX_CONFIG_DIR": str(cfg_dir)}),
    )
    worker = WorkerConfig(
        worker_id="minimax_acc01",
        account="minimax_acc01",
        model="MiniMax-M4",
        quota_bucket="default",
        effort="high",
    )
    adapter = MiniMaxAdapter()

    # 1. WRITE launch with mvs_ session resume
    pin1 = tmp_path / "pin1"
    plan_w = adapter.prepare_pinned_execution(
        driver, account, worker, RoleMode.WRITE, tmp_path, "Do T1", "a-1", pin1, session_id="mvs_abc123"
    )
    assert plan_w.cmd[:4] == ["/Users/hft/.minimax-code/bin/mcode", "exec", "--cwd", str(tmp_path)]
    assert "--model" in plan_w.cmd and "minimax/MiniMax-M4" in plan_w.cmd
    assert "--effort" in plan_w.cmd and "high" in plan_w.cmd
    assert "--permission" in plan_w.cmd and "full" in plan_w.cmd
    assert "--session" in plan_w.cmd and "mvs_abc123" in plan_w.cmd
    assert plan_w.cmd[-2:] == ["--", "Do T1"]
    assert "ANTHROPIC_API_KEY" not in plan_w.env
    assert "ANTHROPIC_AUTH_TOKEN" not in plan_w.env

    # 2. READ_ONLY launch ignores legacy non-mvs_ Claude UUID session and appends read-only instruction
    pin2 = tmp_path / "pin2"
    plan_ro = adapter.prepare_pinned_execution(
        driver, account, worker, RoleMode.READ_ONLY, tmp_path, "Review X", "a-2", pin2, session_id="1eb682a0-0d7a-4035"
    )
    assert "--session" not in plan_ro.cmd
    assert "--permission" in plan_ro.cmd and "smart" in plan_ro.cmd
    assert "--append-system-prompt" in plan_ro.cmd

    # 3. Parse mcode stream-json (with tool_call + code review verdict)
    lines = [
        json.dumps({"schemaVersion": 1, "runId": "r1", "sessionId": "mvs_xyz", "type": "exec.started"}),
        json.dumps({
            "schemaVersion": 1, "runId": "r1", "sessionId": "mvs_xyz", "type": "item.completed",
            "item": {"type": "tool_call", "toolCall": {"name": "read", "input": {"path": "/a/b/foo.py"}}},
        }),
        json.dumps({
            "schemaVersion": 1, "runId": "r1", "sessionId": "mvs_xyz", "type": "item.completed",
            "item": {"type": "agent_message", "content": 'Looks good.\n{"review_verdict": "approved"}'},
        }),
        json.dumps({
            "schemaVersion": 1, "runId": "r1", "sessionId": "mvs_xyz", "type": "exec.completed",
            "result": {
                "sessionId": "mvs_xyz",
                "status": "succeeded",
                "output": 'Looks good.\n{"review_verdict": "approved"}',
                "model": {"providerId": "minimax", "modelId": "MiniMax-M4"},
                "usage": {"inputTokens": 12000, "cacheReadTokens": 30000, "outputTokens": 250, "totalTokens": 42250},
            },
        }),
    ]
    parsed = adapter.parse_turn_output("\n".join(lines), "", 0, "MiniMax-M4", is_code_review=True)
    assert parsed.ok is True
    assert parsed.session_id == "mvs_xyz"
    assert parsed.resolved_model == "MiniMax-M4"
    assert parsed.review_verdict is not None and parsed.review_verdict.value == "approved"
    assert parsed.context_stats["turn_input_tokens"] == 12000
    assert parsed.context_stats["turn_cache_read_tokens"] == 30000
    assert parsed.context_stats["turn_output_tokens"] == 250
    assert parsed.context_stats["context_window"] == 400_000

    # 4. Progress formatting for mcode events
    assert _format_claude_or_codex_event(json.loads(lines[0])) == "mcode exec started"
    assert _format_claude_or_codex_event(json.loads(lines[1])) == "tool: read b/foo.py"
    assert _format_claude_or_codex_event(json.loads(lines[2])).startswith("agent: Looks good.")


def test_minimax_mcode_and_legacy_expose_untruncated_final_reply_text() -> None:
    from agent_broker.adapters.minimax import MiniMaxAdapter
    from agent_broker.plan_review import parse_plan_review_result_line

    adapter = MiniMaxAdapter()
    result_line = "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=有"
    long_pad = "M" * 4500

    # mcode path with untruncated exec.completed.result.output
    mcode_lines = "\n".join(
        [
            json.dumps({"schemaVersion": 1, "runId": "r1", "sessionId": "mvs_1", "type": "exec.started"}),
            json.dumps({
                "schemaVersion": 1, "runId": "r1", "sessionId": "mvs_1", "type": "item.completed",
                "item": {"type": "agent_message", "content": "Intermediate draft."},
            }),
            json.dumps({
                "schemaVersion": 1, "runId": "r1", "sessionId": "mvs_1", "type": "exec.completed",
                "result": {
                    "sessionId": "mvs_1",
                    "status": "succeeded",
                    "output": f"{long_pad}\n{result_line}\nEnd.",
                    "model": {"providerId": "minimax", "modelId": "MiniMax-M4"},
                },
            }),
        ]
    )
    res_out = adapter.parse_turn_output(mcode_lines, "", 0, "MiniMax-M4")
    assert res_out.ok is True
    assert len(res_out.summary_text) <= 4000
    assert res_out.final_reply_text is not None and result_line in res_out.final_reply_text
    assert parse_plan_review_result_line(res_out.final_reply_text).valid is True

    # mcode path with empty result.output -> falls back to last non-empty agent_message (untruncated)
    mcode_fallback = "\n".join(
        [
            json.dumps({"schemaVersion": 1, "runId": "r2", "sessionId": "mvs_2", "type": "exec.started"}),
            json.dumps({
                "schemaVersion": 1, "runId": "r2", "sessionId": "mvs_2", "type": "item.completed",
                "item": {"type": "agent_message", "content": f"Intermediate\n{result_line}"},
            }),
            json.dumps({
                "schemaVersion": 1, "runId": "r2", "sessionId": "mvs_2", "type": "item.completed",
                "item": {"type": "agent_message", "content": f"{long_pad}\n{result_line}"},
            }),
            json.dumps({
                "schemaVersion": 1, "runId": "r2", "sessionId": "mvs_2", "type": "exec.completed",
                "result": {
                    "sessionId": "mvs_2",
                    "status": "succeeded",
                    "output": "",
                    "model": {"providerId": "minimax", "modelId": "MiniMax-M4"},
                },
            }),
        ]
    )
    res_fb = adapter.parse_turn_output(mcode_fallback, "", 0, "MiniMax-M4")
    assert res_fb.ok is True
    assert res_fb.final_reply_text is not None and result_line in res_fb.final_reply_text
    assert parse_plan_review_result_line(res_fb.final_reply_text).valid is True

    # Legacy claude-harness path inherits Claude parser's untruncated final_reply_text
    legacy_stdout = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init", "session_id": "leg-1", "model": "MiniMax-M4"}),
            json.dumps({"type": "result", "session_id": "leg-1", "is_error": False, "result": f"{long_pad}\n{result_line}"}),
        ]
    )
    res_leg = adapter.parse_turn_output(legacy_stdout, "", 0, "MiniMax-M4")
    assert res_leg.ok is True
    assert res_leg.final_reply_text is not None and result_line in res_leg.final_reply_text
    assert parse_plan_review_result_line(res_leg.final_reply_text).valid is True
