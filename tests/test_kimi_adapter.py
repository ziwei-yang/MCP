"""Tests for isolated KimiAdapter, 2-concurrency & implement-only routing, quota parsing, and tmux pill."""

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
from agent_broker.adapters.kimi import KimiAdapter, parse_kimi_usages_payload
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


def test_kimi_adapter_registered_and_isolated_from_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = build_default_registry()
    adapter = reg.get("kimi")
    assert isinstance(adapter, KimiAdapter)

    cfg_dir = tmp_path / "kimi_cfg"
    cfg_dir.mkdir()
    key_file = cfg_dir / "api_key"
    key_file.write_text("sk-kimi-secret-test-key\n", encoding="utf-8")
    os.chmod(key_file, 0o600)

    # Even if parent env has ANTHROPIC_API_KEY, Kimi worker must NOT inherit it.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-leak")

    drv = DriverConfig(driver_id="kimi", binary="claude", capabilities=(RoleMode.WRITE,))
    acct = AccountConfig(
        account_id="kimi_acc01",
        driver="kimi",
        max_concurrency=2,
        auth_isolation=AuthIsolationConfig(
            mode="isolated",
            env={
                "KIMI_CONFIG_DIR": str(cfg_dir),
                "KIMI_BASE_URL": "https://api.kimi.com/coding/",
            },
        ),
    )
    wrk = WorkerConfig(
        worker_id="kimi_acc01",
        account="kimi_acc01",
        quota_bucket="default",
        model="kimi-for-coding",
        max_concurrency=2,
        roles_allowed=("implement",),
    )
    pin_dir = tmp_path / "pin_kimi"
    plan = adapter.prepare_pinned_execution(
        drv, acct, wrk, RoleMode.WRITE, tmp_path, "implement feature", "a-1", pin_dir
    )

    # Zero Keychain symlink, zero ~/.claude sharing
    assert not (pin_dir / "Library" / "Keychains").exists()
    assert (pin_dir / ".claude.json").is_file()
    assert plan.env["HOME"] == str(pin_dir)
    assert plan.env["CLAUDE_CONFIG_DIR"] == str(pin_dir)
    assert plan.env["ANTHROPIC_BASE_URL"] == "https://api.kimi.com/coding"
    assert plan.env["ANTHROPIC_AUTH_TOKEN"] == "sk-kimi-secret-test-key"
    assert plan.env["ANTHROPIC_MODEL"] == "kimi-for-coding"
    assert plan.env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert "ANTHROPIC_API_KEY" not in plan.env

    # Pinned key file is 0400 and fingerprinted for runner cleanup
    pinned_key = pin_dir / "api_key"
    assert pinned_key.is_file()
    assert stat.S_IMODE(pinned_key.stat().st_mode) == 0o400
    assert plan.cred_paths == [str(pinned_key)]
    assert plan.expected_cred_fingerprint


def test_parse_kimi_usages_payload_variants() -> None:
    # Variant 1: top-level overall usage + 5h rate limit list
    p1 = {
        "usage": {"limit": "100", "used": "25", "remaining": "75", "resetTime": "2026-12-15T00:00:00Z"},
        "limits": [
            {
                "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                "detail": {"limit": "100", "used": "10", "remaining": "90", "resetTime": "2026-12-08T10:00:00Z"},
            }
        ],
    }
    w1 = parse_kimi_usages_payload(p1)
    assert w1["7d"].used_pct == pytest.approx(25.0)
    assert w1["5h"].used_pct == pytest.approx(10.0)
    assert w1["7d"].resets_at is not None and w1["5h"].resets_at is not None

    # Variant 2: data list with only 5-hour window -> mirrored to required 7d
    p2 = {
        "object": "list",
        "data": [
            {
                "window": "5-hour",
                "limit": "100",
                "remaining": "60",
                "detail": {"resetTime": "2026-12-08T12:00:00Z"},
            }
        ],
    }
    w2 = parse_kimi_usages_payload(p2)
    assert w2["5h"].used_pct == pytest.approx(40.0)
    assert w2["7d"].used_pct == pytest.approx(40.0)


def test_kimi_probe_quota_auth_and_http_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = KimiAdapter()
    drv = DriverConfig(driver_id="kimi", binary="claude", capabilities=(RoleMode.WRITE,))
    cfg_dir = tmp_path / "kimi_cfg"
    cfg_dir.mkdir()
    acct = AccountConfig(
        account_id="kimi_acc01",
        driver="kimi",
        auth_isolation=AuthIsolationConfig(mode="isolated", env={"KIMI_CONFIG_DIR": str(cfg_dir)}),
    )

    # 1. Missing key file -> AUTH_ERROR
    r_miss = adapter.probe_quota(drv, acct, 5.0)
    assert r_miss.error_code == ErrorCode.AUTH_ERROR

    # 2. Valid key + mocked 200 JSON -> clean snapshot without leaking raw key in subject
    (cfg_dir / "api_key").write_text("sk-kimi-very-secret", encoding="utf-8")

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps(
                {
                    "usage": {"limit": 100, "used": 20, "resetTime": "2026-12-15T00:00:00Z"},
                    "limits": [{"window": "5-hour", "limit": 100, "used": 5, "resetTime": "2026-12-08T12:00:00Z"}],
                }
            ).encode("utf-8")

    monkeypatch.setattr("agent_broker.adapters.kimi.urlopen", lambda req, timeout=5: FakeResp())
    r_ok = adapter.probe_quota(drv, acct, 5.0)
    assert r_ok.error_code is None
    assert r_ok.account_subject is not None
    assert "sk-kimi-very-secret" not in r_ok.account_subject
    assert r_ok.snapshots_by_bucket["default"].windows["7d"].used_pct == pytest.approx(20.0)
    assert r_ok.snapshots_by_bucket["default"].windows["5h"].used_pct == pytest.approx(5.0)

    # 3. HTTP 401 -> AUTH_ERROR, HTTP 429 -> QUOTA_BLOCKED
    def _raise_401(req, timeout=5):
        raise HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))

    def _raise_429(req, timeout=5):
        raise HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b""))

    monkeypatch.setattr("agent_broker.adapters.kimi.urlopen", _raise_401)
    assert adapter.probe_quota(drv, acct, 5.0).error_code == ErrorCode.AUTH_ERROR

    monkeypatch.setattr("agent_broker.adapters.kimi.urlopen", _raise_429)
    assert adapter.probe_quota(drv, acct, 5.0).error_code == ErrorCode.QUOTA_BLOCKED


def test_kimi_implement_only_and_max_concurrency_2_routing(tmp_path: Path) -> None:
    d = yaml.safe_load(DEFAULT_CONFIG_YAML)
    d["drivers"]["kimi"] = {
        "binary": "claude",
        "enabled": True,
        "capabilities": ["write"],
        "probe": {"enabled": True, "timeout_seconds": 6},
        "allowed_models": ["kimi-for-coding", "k3.1-pro"],
    }
    d["accounts"]["kimi_acc01"] = {
        "driver": "kimi",
        "enabled": True,
        "label": "Kimi Plus",
        "max_concurrency": 2,
        "auth_isolation": {
            "mode": "isolated",
            "env": {
                "KIMI_CONFIG_DIR": str(tmp_path / "kimi_cfg"),
                "KIMI_BASE_URL": "https://api.kimi.com/coding",
            },
        },
    }
    d["workers"]["kimi_acc01"] = {
        "account": "kimi_acc01",
        "quota_bucket": "default",
        "model": "kimi-for-coding",
        "enabled": True,
        "weight": 1.0,
        "max_concurrency": 2,
        "roles_allowed": ["implement"],
    }
    d["pools"]["execution"]["tiers"][0]["workers"].append("kimi_acc01")
    cfg = parse_and_validate_config(yaml.safe_dump(d))

    now = time.time()
    # Give kimi_acc01 plenty of quota (95% remaining) and exhaust AGY/Claude so Kimi is top choice when eligible
    kimi_sub = compute_subject_hash("kimi:abc@api.kimi.com")
    kimi_scope = make_quota_scope_id("kimi", kimi_sub, "default")
    neo_sub = compute_subject_hash("agy@example.com")
    neo_scope = make_quota_scope_id("agy", neo_sub, "gemini")

    snaps = {
        kimi_scope: QuotaSnapshot(
            quota_scope_id=kimi_scope,
            driver="kimi",
            bucket="default",
            windows={
                "5h": WindowUsage("5h", 5.0, now + 3600, required=False),
                "7d": WindowUsage("7d", 5.0, now + 5 * 86400, required=True),
            },
            ordinary_usage_allowed=True,
            probe_started_at=now - 5,
            observed_at=now - 2,
            source="kimi_usages_api",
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
        "kimi_acc01": AccountRuntimeInfo("kimi_acc01", "kimi:abc@api.kimi.com", kimi_sub),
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
            account_in_use={"kimi_acc01": in_use} if in_use else {},
            worker_in_use={"kimi_acc01": in_use} if in_use else {},
            scope_inflight={kimi_scope: in_use} if in_use else {},
            scope_unreconciled_ended={},
            scope_local_recent_runs={},
            review_inflight=0,
            worker_last_dispatched={},
        )

    # 1. role="implement" picks kimi_acc01 (higher remaining quota)
    dec_impl = route_turn(cfg, _rt(0), "implement")
    assert dec_impl.selected_worker_id == "kimi_acc01"

    # 2. role="test" (same execution pool!) NEVER picks kimi_acc01
    dec_test = route_turn(cfg, _rt(0), "test")
    assert dec_test.selected_worker_id != "kimi_acc01"
    kimi_test_eval = [e for e in dec_test.evaluations if e.worker_id == "kimi_acc01"][0]
    assert kimi_test_eval.eligible is False
    assert kimi_test_eval.reason == ErrorCode.CAPABILITY_UNSUPPORTED

    # 3. With 2 inflight on kimi_acc01, 3rd implement task cannot pick kimi_acc01 (max_concurrency=2)
    dec_3rd = route_turn(cfg, _rt(2), "implement")
    assert dec_3rd.selected_worker_id != "kimi_acc01"
    kimi_eval = [e for e in dec_3rd.evaluations if e.worker_id == "kimi_acc01"][0]
    assert kimi_eval.reason == ErrorCode.CONCURRENCY_FULL


def test_tmux_renders_kimi_pill_remaining_pct() -> None:
    now = 1_800_000_000.0
    payload = {
        "workers": [
            {
                "worker_id": "kimi_acc01",
                "driver": "kimi",
                "account": "kimi_acc01",
                "quota_key": "kimi_acc01:default",
                "freshness": "fresh",
                "observed_at": now - 10,
                "windows": {
                    "5h": {"used_pct": 15, "resets_at": now + 3 * 3600},
                    "7d": {"used_pct": 25, "resets_at": now + 5 * 86400},
                },
            }
        ]
    }
    wide = render_tmux_status(payload, now=now)
    narrow = render_tmux_status(payload, narrow=True, now=now)
    assert "#[bg=colour151]" in wide
    assert strip_tmux_tags(wide) == " Kimi 3H85% 5D75% "
    assert strip_tmux_tags(narrow) == " KM 3H85% 5D75% "


def test_kimi_adapter_exposes_untruncated_final_reply_text() -> None:
    from agent_broker.adapters.kimi import KimiAdapter
    from agent_broker.plan_review import parse_plan_review_result_line

    result_line = "PLAN_REVIEW_RESULT P0=0 P1=0 P2=2 同类问题=不适用 根源消灭=不适用"
    long_body = "K" * 4500 + "\n" + result_line
    stdout = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init", "session_id": "km-1", "model": "kimi-k2.5"}),
            json.dumps({"type": "result", "session_id": "km-1", "is_error": False, "result": long_body}),
        ]
    )
    res = KimiAdapter().parse_turn_output(stdout, "", 0, "kimi-k2.5")
    assert res.ok is True
    assert len(res.summary_text) <= 4000
    assert res.final_reply_text == long_body
    parsed = parse_plan_review_result_line(res.final_reply_text)
    assert parsed.valid is True and parsed.p2 == 2 and parsed.same_class == "不适用"
