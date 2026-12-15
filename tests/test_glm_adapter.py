"""Comprehensive tests for GLM Coding Plan adapter, account blackout schedule, and integrations."""

from __future__ import annotations

from datetime import datetime
from io import BytesIO
import json
import os
from pathlib import Path
import stat
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo

import pytest

from agent_broker.adapters import build_default_registry
from agent_broker.adapters import glm as glm_mod
from agent_broker.adapters.glm import GlmAdapter, parse_glm_quota_payload
from agent_broker.config import ConfigValidationError, apply_account_schedule, parse_and_validate_config
from agent_broker.log_usage import scan_log_usage
from agent_broker.models import (
    AccountConfig,
    AccountRuntimeInfo,
    AuthIsolationConfig,
    BlackoutWindow,
    DriverConfig,
    ErrorCode,
    QuotaSnapshot,
    RoleMode,
    RuntimeRoutingState,
    WindowUsage,
    WorkerConfig,
)
from agent_broker.router import (
    account_in_blackout,
    canonical_model_family,
    route_turn,
    route_turn_fanout,
)
from agent_broker.subscriptions import Subscriptions, price_for
from agent_broker.tmux_status import _short_model, render_tmux_status


def _ts_hkt(y: int, m: int, d: int, hh: int, mm: int, ss: int = 0) -> float:
    return datetime(y, m, d, hh, mm, ss, tzinfo=ZoneInfo("Asia/Hong_Kong")).timestamp()


def _minimal_glm_config_yaml(glm_dir: Path) -> str:
    return f"""
schema_version: 1
drivers:
  glm:
    binary: "claude"
    enabled: true
    capabilities: ["read_only", "write"]
    allowed_models: ["glm-5.4[1m]", "glm-5.4", "glm-5.3-flash"]
  codex:
    binary: "codex"
    enabled: true
    capabilities: ["read_only", "write"]
  minimax:
    binary: "mcode"
    enabled: true
    capabilities: ["read_only", "write"]
accounts:
  glm_acc01:
    driver: "glm"
    enabled: true
    max_concurrency: 2
    auth_isolation:
      mode: "isolated"
      env:
        GLM_CONFIG_DIR: "{glm_dir}"
        GLM_BASE_URL: "https://open.bigmodel.cn/api/anthropic"
    quota_overrides:
      default:
        block_above_5h_pct: 90
        block_above_7d_pct: 100
  codex_acc01:
    driver: "codex"
    enabled: true
  minimax_acc01:
    driver: "minimax"
    enabled: true
workers:
  glm_acc01:
    account: "glm_acc01"
    quota_bucket: "default"
    model: "glm-5.4[1m]"
    effort: "high"
  glm_work_acc01:
    account: "glm_acc01"
    quota_bucket: "default"
    model: "glm-5.4[1m]"
    effort: "high"
    quota_overrides:
      block_above_7d_pct: 85
  codex_acc01:
    account: "codex_acc01"
    quota_bucket: "default"
    model: "gpt-6.3-astra"
  minimax_acc01:
    account: "minimax_acc01"
    quota_bucket: "default"
    model: "MiniMax-M4"
roles:
  explore: {{ pool: "large_context", mode: "read_only" }}
  implement: {{ pool: "execution", mode: "write" }}
  review: {{ pool: "review", mode: "read_only" }}
pools:
  large_context:
    tiers:
      - name: "primary"
        workers: ["glm_work_acc01", "minimax_acc01"]
  execution:
    tiers:
      - name: "primary"
        workers: ["glm_work_acc01", "minimax_acc01"]
  review:
    tiers:
      - name: "primary"
        workers: ["codex_acc01"]
      - name: "secondary"
        workers: ["glm_acc01", "minimax_acc01"]
"""


def _routing_state(now: float, glm_used_7d: float = 10.0) -> RuntimeRoutingState:
    def _snap(drv: str, scope: str, u5: float, u7: float) -> QuotaSnapshot:
        return QuotaSnapshot(
            quota_scope_id=scope,
            driver=drv,
            bucket="default",
            windows={
                "5h": WindowUsage("5h", u5, now + 3600, required=False),
                "7d": WindowUsage("7d", u7, now + 86400 * 5, required=True),
            },
            ordinary_usage_allowed=True,
            probe_started_at=now - 5,
            observed_at=now - 1,
            source="test",
        )

    return RuntimeRoutingState(
        now=now,
        account_info={
            "glm_acc01": AccountRuntimeInfo("glm_acc01", "glm:abc@open.bigmodel.cn", "g1", None),
            "codex_acc01": AccountRuntimeInfo("codex_acc01", "codex:abc", "c1", None),
            "minimax_acc01": AccountRuntimeInfo("minimax_acc01", "minimax:abc", "m1", None),
        },
        snapshots={
            "glm:g1:default": _snap("glm", "glm:g1:default", 5.0, glm_used_7d),
            "codex:c1:default": _snap("codex", "codex:c1:default", 10.0, 20.0),
            "minimax:m1:default": _snap("minimax", "minimax:m1:default", 10.0, 30.0),
        },
        cooldowns={},
        sticky_blocks={},
        global_in_use=0,
        account_in_use={},
        worker_in_use={},
        scope_inflight={},
        scope_unreconciled_ended={},
        scope_local_recent_runs={},
        review_inflight=0,
        worker_last_dispatched={},
    )


# ---------------------------------------------------------------------------
# 1. Quota payload parsing & probe_quota error mapping
# ---------------------------------------------------------------------------


def test_parse_glm_quota_payload_live_pro_and_max() -> None:
    pro_payload = {
        "code": 200,
        "msg": "操作成功",
        "data": {
            "limits": [
                {
                    "type": "TIME_LIMIT",
                    "unit": 5,
                    "number": 1,
                    "usage": 1000,
                    "currentValue": 500,
                    "remaining": 500,
                    "percentage": 50,
                },
                {
                    "type": "CREDIT_LIMIT",
                    "unit": 3,
                    "number": 5,
                    "usage": 12000,
                    "currentValue": 0,
                    "remaining": 12000,
                    "percentage": 0,
                },
                {
                    "type": "CREDIT_LIMIT",
                    "unit": 6,
                    "number": 1,
                    "usage": 60000,
                    "currentValue": 1350,
                    "remaining": 58650,
                    "percentage": 2,
                    "nextResetTime": 1797878921999,
                },
            ],
            "level": "pro",
        },
        "success": True,
    }
    wins = parse_glm_quota_payload(pro_payload)
    assert set(wins.keys()) == {"5h", "7d"}
    assert wins["5h"].used_pct == 0.0
    assert wins["5h"].resets_at is None
    assert wins["5h"].required is False
    # Exact decimal calculation (1350/60000*100 = 2.25) instead of integer percentage 2
    assert wins["7d"].used_pct == pytest.approx(2.25)
    assert wins["7d"].resets_at == pytest.approx(1797878921.999)
    assert wins["7d"].required is True


def test_parse_glm_quota_payload_defensive_edge_cases() -> None:
    assert parse_glm_quota_payload({"code": 200, "data": None, "success": True}) == {}
    assert parse_glm_quota_payload({"code": 200, "data": {"limits": "bad"}}) == {}
    # NaN / Inf rejected; falls back cleanly to percentage; ignores non-dict limit items
    wins = parse_glm_quota_payload(
        {
            "code": "200",
            "data": {
                "limits": [
                    "stray",
                    {
                        "type": "CREDIT_LIMIT",
                        "unit": 6,
                        "number": 1,
                        "usage": float("nan"),
                        "currentValue": float("inf"),
                        "percentage": 42.5,
                        "nextResetTime": float("nan"),
                    },
                ]
            },
        }
    )
    assert wins["7d"].used_pct == pytest.approx(42.5)
    assert wins["7d"].resets_at is None
    # Synthesizes idle 5h when only 7d is present
    assert wins["5h"].used_pct == 0.0


def test_glm_probe_quota_error_codes_never_raise_attribute_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "glm_cfg"
    cfg_dir.mkdir()
    (cfg_dir / "api_key").write_text("id.secretkey\n", encoding="utf-8")

    drv = DriverConfig(driver_id="glm", binary="claude")
    acct = AccountConfig(
        account_id="glm_acc01",
        driver="glm",
        auth_isolation=AuthIsolationConfig(mode="isolated", env={"GLM_CONFIG_DIR": str(cfg_dir)}),
    )
    adapter = GlmAdapter()

    # 1. HTTP 401 -> AUTH_ERROR
    def _http(code: int):
        def _fake(req, timeout=6.0):
            raise HTTPError(req.full_url, code, "err", {}, BytesIO(b""))

        return _fake

    monkeypatch.setattr(glm_mod, "urlopen", _http(401))
    assert adapter.probe_quota(drv, acct, 5.0).error_code == ErrorCode.AUTH_ERROR

    # 2. HTTP 429 -> QUOTA_BLOCKED
    monkeypatch.setattr(glm_mod, "urlopen", _http(429))
    assert adapter.probe_quota(drv, acct, 5.0).error_code == ErrorCode.QUOTA_BLOCKED

    # 3. HTTP 502 -> PROTOCOL_ERROR (no AttributeError!)
    monkeypatch.setattr(glm_mod, "urlopen", _http(502))
    assert adapter.probe_quota(drv, acct, 5.0).error_code == ErrorCode.PROTOCOL_ERROR

    # 4. Direct TimeoutError & URLError(TimeoutError) -> TIMEOUT
    monkeypatch.setattr(glm_mod, "urlopen", lambda req, timeout=6.0: (_ for _ in ()).throw(TimeoutError("timed out")))
    assert adapter.probe_quota(drv, acct, 5.0).error_code == ErrorCode.TIMEOUT

    monkeypatch.setattr(
        glm_mod,
        "urlopen",
        lambda req, timeout=6.0: (_ for _ in ()).throw(URLError(TimeoutError("wrapped timeout"))),
    )
    assert adapter.probe_quota(drv, acct, 5.0).error_code == ErrorCode.TIMEOUT

    # 5. Network URLError -> PROTOCOL_ERROR
    monkeypatch.setattr(
        glm_mod, "urlopen", lambda req, timeout=6.0: (_ for _ in ()).throw(URLError("dns fail"))
    )
    assert adapter.probe_quota(drv, acct, 5.0).error_code == ErrorCode.PROTOCOL_ERROR

    # 6. JSON business error codes: string "1001" -> AUTH_ERROR, 1302 -> QUOTA_BLOCKED, 500 -> PROTOCOL_ERROR
    class _Resp:
        def __init__(self, body: dict):
            self._body = json.dumps(body).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self._body

    monkeypatch.setattr(glm_mod, "urlopen", lambda req, timeout=6.0: _Resp({"success": False, "code": "1001"}))
    assert adapter.probe_quota(drv, acct, 5.0).error_code == ErrorCode.AUTH_ERROR

    monkeypatch.setattr(glm_mod, "urlopen", lambda req, timeout=6.0: _Resp({"success": False, "code": 1302}))
    assert adapter.probe_quota(drv, acct, 5.0).error_code == ErrorCode.QUOTA_BLOCKED

    monkeypatch.setattr(glm_mod, "urlopen", lambda req, timeout=6.0: _Resp({"success": False, "code": 500}))
    assert adapter.probe_quota(drv, acct, 5.0).error_code == ErrorCode.PROTOCOL_ERROR


# ---------------------------------------------------------------------------
# 2. Adapter registration & isolated execution
# ---------------------------------------------------------------------------


def test_glm_adapter_registered_and_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg = build_default_registry()
    adapter = reg.get("glm")
    assert isinstance(adapter, GlmAdapter)

    cfg_dir = tmp_path / "glm_cfg"
    cfg_dir.mkdir()
    key_file = cfg_dir / "api_key"
    key_file.write_text("glm-test.secret\n", encoding="utf-8")
    os.chmod(key_file, 0o600)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-must-not-leak")
    drv = DriverConfig(driver_id="glm", binary="claude")
    acct = AccountConfig(
        account_id="glm_acc01",
        driver="glm",
        auth_isolation=AuthIsolationConfig(
            mode="isolated",
            env={
                "GLM_CONFIG_DIR": str(cfg_dir),
                "GLM_BASE_URL": "https://open.bigmodel.cn/api/anthropic",
            },
        ),
    )
    wrk = WorkerConfig(worker_id="glm_acc01", account="glm_acc01", quota_bucket="default", model="glm-5.4[1m]", effort="high")
    pin_dir = tmp_path / "pin_glm"
    plan = adapter.prepare_pinned_execution(
        drv, acct, wrk, RoleMode.WRITE, tmp_path, "hello", "a-1", pin_dir
    )
    assert plan.env["HOME"] == str(pin_dir)
    assert plan.env["CLAUDE_CONFIG_DIR"] == str(pin_dir)
    assert plan.env["ANTHROPIC_BASE_URL"] == "https://open.bigmodel.cn/api/anthropic"
    assert plan.env["ANTHROPIC_AUTH_TOKEN"] == "glm-test.secret"
    assert plan.env["ANTHROPIC_MODEL"] == "glm-5.4[1m]"
    assert plan.env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "glm-5.4[1m]"
    assert plan.env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "512000"
    assert "ANTHROPIC_API_KEY" not in plan.env
    assert stat.S_IMODE(os.stat(pin_dir / "api_key").st_mode) == 0o400
    # GLM efficiency system prompt injected exactly once in WRITE mode
    assert plan.cmd.count("--append-system-prompt") == 1
    sp_idx = plan.cmd.index("--append-system-prompt")
    assert glm_mod.GLM_EFFICIENCY_SYSTEM_PROMPT in plan.cmd[sp_idx + 1]

    # READ_ONLY with sandbox merges RO_READONLY_SYSTEM_PROMPT + GLM_EFFICIENCY_SYSTEM_PROMPT into one flag
    from types import SimpleNamespace

    fake_ro = SimpleNamespace(backend="landlock", seatbelt_profile=None, to_gate_dict=lambda: {"backend": "landlock"})
    monkeypatch.setattr(glm_mod, "prepare_ro_sandbox", lambda **kw: (fake_ro, {}))
    plan_ro_sb = adapter.prepare_pinned_execution(
        drv, acct, wrk, RoleMode.READ_ONLY, tmp_path, "hello", "a-2", tmp_path / "pin_ro_sb"
    )
    assert plan_ro_sb.cmd.count("--append-system-prompt") == 1
    ro_sp = plan_ro_sb.cmd[plan_ro_sb.cmd.index("--append-system-prompt") + 1]
    assert glm_mod.RO_READONLY_SYSTEM_PROMPT in ro_sp
    assert glm_mod.GLM_EFFICIENCY_SYSTEM_PROMPT in ro_sp

    # READ_ONLY fallback (no sandbox) still injects GLM_EFFICIENCY_SYSTEM_PROMPT once
    monkeypatch.setattr(glm_mod, "prepare_ro_sandbox", lambda **kw: (None, {}))
    plan_ro_plain = adapter.prepare_pinned_execution(
        drv, acct, wrk, RoleMode.READ_ONLY, tmp_path, "hello", "a-3", tmp_path / "pin_ro_plain"
    )
    assert plan_ro_plain.cmd.count("--append-system-prompt") == 1
    assert glm_mod.GLM_EFFICIENCY_SYSTEM_PROMPT in plan_ro_plain.cmd[plan_ro_plain.cmd.index("--append-system-prompt") + 1]


# ---------------------------------------------------------------------------
# 3. Account blackout schedule, fail-closed policy & routing integration
# ---------------------------------------------------------------------------


def test_account_blackout_boundaries_and_overnight() -> None:
    acct = AccountConfig(
        account_id="glm_acc01",
        driver="glm",
        blackout_windows=(
            BlackoutWindow(
                days=(0, 1, 2, 3, 4),
                hours="13:55-18:00",
                tz="Asia/Hong_Kong",
                reason="GLM peak buffer",
            ),
        ),
    )
    # 2026-12-18 is Friday (weekday=4); 2026-12-19 is Saturday (5); 2026-12-20 is Sunday (6)
    assert account_in_blackout(acct, _ts_hkt(2026, 12, 18, 13, 54, 59)) is None
    assert account_in_blackout(acct, _ts_hkt(2026, 12, 18, 13, 55, 0)) is not None
    assert account_in_blackout(acct, _ts_hkt(2026, 12, 18, 17, 59, 59)) is not None
    assert account_in_blackout(acct, _ts_hkt(2026, 12, 18, 18, 0, 0)) is None
    # Weekends all day open
    assert account_in_blackout(acct, _ts_hkt(2026, 12, 19, 15, 0, 0)) is None
    assert account_in_blackout(acct, _ts_hkt(2026, 12, 20, 15, 0, 0)) is None

    # Overnight wrap-around: Mon 23:00-02:00 covers Mon 23:30 & Tue 01:30, open Tue 02:00
    # 2026-12-14 is Monday (weekday=0), 2026-12-15 is Tuesday (weekday=1)
    night_acct = AccountConfig(
        account_id="night",
        driver="glm",
        blackout_windows=(BlackoutWindow(days=(0,), hours="23:00-02:00", tz="Asia/Hong_Kong"),),
    )
    assert account_in_blackout(night_acct, _ts_hkt(2026, 12, 14, 22, 59)) is None
    assert account_in_blackout(night_acct, _ts_hkt(2026, 12, 14, 23, 30)) is not None
    assert account_in_blackout(night_acct, _ts_hkt(2026, 12, 15, 1, 30)) is not None
    assert account_in_blackout(night_acct, _ts_hkt(2026, 12, 15, 2, 0)) is None


def test_apply_account_schedule_valid_comment_only_and_fail_closed(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    state_dir = tmp_path / "state"
    base_cfg = parse_and_validate_config(
        _minimal_glm_config_yaml(tmp_path / "glm"),
        driver_buckets=build_default_registry().driver_buckets(),
    )
    sched_path = tmp_path / "account_schedule.yaml"

    # 1. Comment-only file -> cleanly ignored (no fail-closed)
    sched_path.write_text("# temporarily commented out\n", encoding="utf-8")
    cfg0, w0 = apply_account_schedule(base_cfg, cfg_path, state_dir=state_dir)
    assert cfg0.accounts["glm_acc01"].blackout_windows == ()
    assert w0 == []

    # 2. Valid schedule -> applied & last-good saved
    sched_path.write_text(
        """
accounts:
  glm_acc01:
    blackout_windows:
      - days: ["mon", "tue", "wed", "thu", "fri"]
        hours: "13:55-18:00"
        tz: "Asia/Hong_Kong"
        reason: "GLM peak stop"
""",
        encoding="utf-8",
    )
    cfg1, w1 = apply_account_schedule(base_cfg, cfg_path, state_dir=state_dir)
    assert w1 == []
    assert len(cfg1.accounts["glm_acc01"].blackout_windows) == 1
    assert (state_dir / "account_schedule.last_good.yaml").is_file()

    # 3. Single-account typo (tz: "UTC+8" invalid IANA or hours: null) -> ONLY glm_acc01 fail-closed!
    sched_path.write_text(
        """
accounts:
  glm_acc01:
    blackout_windows:
      - days: ["mon"]
        hours: null
        tz: "UTC+8"
""",
        encoding="utf-8",
    )
    cfg2, w2 = apply_account_schedule(base_cfg, cfg_path, state_dir=state_dir)
    assert len(w2) == 1
    assert cfg2.accounts["glm_acc01"].blackout_windows[0].always_blocked is True
    assert account_in_blackout(cfg2.accounts["glm_acc01"], _ts_hkt(2026, 12, 19, 10, 0)) is not None
    # Unrelated account unaffected
    assert cfg2.accounts["minimax_acc01"].blackout_windows == ()

    # 4. File-level YAML error with last_good present -> falls back to last_good (NOT fail-open)
    sched_path.write_text("accounts:\n  glm_acc01: [unclosed\n", encoding="utf-8")
    cfg3, w3 = apply_account_schedule(base_cfg, cfg_path, state_dir=state_dir)
    assert any("last-good" in w for w in w3)
    assert cfg3.accounts["glm_acc01"].blackout_windows[0].hours == "13:55-18:00"

    # 5. File-level error with NO last_good -> fail-closed on mentioned account
    (state_dir / "account_schedule.last_good.yaml").unlink()
    cfg4, w4 = apply_account_schedule(base_cfg, cfg_path, state_dir=state_dir)
    assert any("fail-closed" in w for w in w4)
    assert cfg4.accounts["glm_acc01"].blackout_windows[0].always_blocked is True
    assert cfg4.accounts["minimax_acc01"].blackout_windows == ()

    # 6. Duplicate key rejected by _UniqueKeySafeLoader -> fail-closed on mentioned account
    sched_path.write_text(
        "accounts:\n  glm_acc01:\n    blackout_windows: []\n  glm_acc01:\n    blackout_windows: []\n",
        encoding="utf-8",
    )
    cfg5, w5 = apply_account_schedule(base_cfg, cfg_path, state_dir=state_dir)
    assert cfg5.accounts["glm_acc01"].blackout_windows[0].always_blocked is True

    # 7. Corrupt file mentioning NO configured accounts -> raises ConfigValidationError
    sched_path.write_text("not_accounts: [[[broken\n", encoding="utf-8")
    with pytest.raises(ConfigValidationError):
        apply_account_schedule(base_cfg, cfg_path, state_dir=state_dir)


def test_routing_skips_glm_in_blackout_and_blocks_explicit_and_sticky(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    base_cfg = parse_and_validate_config(
        _minimal_glm_config_yaml(tmp_path / "glm"),
        driver_buckets=build_default_registry().driver_buckets(),
    )
    (tmp_path / "account_schedule.yaml").write_text(
        """
accounts:
  glm_acc01:
    blackout_windows:
      - days: ["mon", "tue", "wed", "thu", "fri"]
        hours: "13:55-18:00"
        tz: "Asia/Hong_Kong"
        reason: "GLM peak stop"
""",
        encoding="utf-8",
    )
    cfg, _ = apply_account_schedule(base_cfg, cfg_path)

    # Friday 14:30 HKT (in blackout): auto-route skips GLM seamlessly and picks minimax
    peak_ts = _ts_hkt(2026, 12, 18, 14, 30, 0)
    dec_auto = route_turn(cfg, _routing_state(peak_ts, glm_used_7d=0.0), "explore")
    assert dec_auto.selected_worker_id == "minimax_acc01"

    # Dual-review fanout during blackout skips GLM and pairs codex + minimax
    fdec = route_turn_fanout(cfg, _routing_state(peak_ts, glm_used_7d=0.0), "review", fanout=2)
    assert set(fdec.selected_worker_ids) == {"codex_acc01", "minimax_acc01"}

    # Explicit worker="glm" during blackout is NOT blocked (manual override always allowed)
    dec_exp = route_turn(cfg, _routing_state(peak_ts, glm_used_7d=0.0), "explore", requested_worker="glm")
    assert dec_exp.selected_worker_id in ("glm_acc01", "glm_work_acc01")
    assert dec_exp.error_code is None

    # Sticky resume tier for an auto-routed task during blackout is still blocked with DISABLED + blackout detail
    from dataclasses import replace

    sticky_pool = cfg.pools["large_context"]
    sticky_cfg = replace(
        cfg,
        pools={
            **cfg.pools,
            "large_context": replace(
                sticky_pool,
                tiers=(replace(sticky_pool.tiers[0], name="sticky", workers=("glm_work_acc01",)),),
            ),
        },
    )
    dec_sticky = route_turn(sticky_cfg, _routing_state(peak_ts, glm_used_7d=0.0), "explore")
    assert dec_sticky.selected_worker_id is None
    assert dec_sticky.error_code == ErrorCode.DISABLED
    assert dec_sticky.fallback_reason is not None and "scheduled blackout" in dec_sticky.fallback_reason

    # Sticky resume for a manually pinned task (explicit_override=True) is allowed during blackout
    dec_sticky_exp = route_turn(
        sticky_cfg, _routing_state(peak_ts, glm_used_7d=0.0), "explore", explicit_override=True
    )
    assert dec_sticky_exp.selected_worker_id == "glm_work_acc01"

    # MiniMax daily peak blackout (08:55-23:00 HKT every day, including weekends)
    mm_acct = AccountConfig(
        account_id="minimax_acc01",
        driver="minimax",
        blackout_windows=(
            BlackoutWindow(hours="08:55-23:00", tz="Asia/Hong_Kong", reason="MiniMax peak stop"),
        ),
    )
    assert account_in_blackout(mm_acct, _ts_hkt(2026, 12, 19, 8, 54, 59)) is None
    assert account_in_blackout(mm_acct, _ts_hkt(2026, 12, 19, 8, 55, 0)) is not None
    assert account_in_blackout(mm_acct, _ts_hkt(2026, 12, 19, 22, 59, 59)) is not None
    assert account_in_blackout(mm_acct, _ts_hkt(2026, 12, 19, 23, 0, 0)) is None

    # Friday 18:00 HKT (off-peak): GLM has higher remaining (0% used vs 30%) -> selected!
    off_ts = _ts_hkt(2026, 12, 18, 18, 0, 0)
    dec_off = route_turn(cfg, _routing_state(off_ts, glm_used_7d=0.0), "explore")
    assert dec_off.selected_worker_id == "glm_work_acc01"


# ---------------------------------------------------------------------------
# 4. Model family, tmux_status, subscriptions, and log_usage integration
# ---------------------------------------------------------------------------


def test_glm_family_tmux_price_and_log_usage(tmp_path: Path) -> None:
    assert canonical_model_family("glm-5.4[1m]") == "glm"
    assert canonical_model_family("glm-5.3-flash") == "glm"
    assert _short_model("glm-5.4[1m]", driver="glm", effort="high") == "GLM:5.4:高"
    assert _short_model("glm-5.3-flash", driver="glm", effort="low") == "GLM:5.3-FLASH:低"

    p = price_for("glm-5.4[1m]", Subscriptions())
    assert p is not None and p["input"] == pytest.approx(0.6)

    # log_usage scans Claude stream-json format for glm driver
    log_file = tmp_path / "glm.log"
    log_file.write_text(
        json.dumps(
            {
                "type": "result",
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 5000,
                    "cache_creation_input_tokens": 200,
                    "output_tokens": 50,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    usage = scan_log_usage(log_file, "glm")
    assert usage is not None
    assert usage.input_tokens == 100
    assert usage.cache_read_tokens == 5000
    assert usage.cache_write_tokens == 200
    assert usage.output_tokens == 50

    # tmux_status renders lavender GLM pill with 15% review reserve merged from shared bucket
    now = 1_797_300_000.0
    status_payload = {
        "workers": [
            {
                "worker_id": "glm_acc01",
                "enabled": True,
                "account": "glm_acc01",
                "driver": "glm",
                "quota_key": "glm_acc01:default",
                "freshness": "fresh",
                "windows": {
                    "5h": {"used_pct": 0.0, "resets_at": None},
                    "7d": {"used_pct": 10.0, "resets_at": now + 86400 * 6},
                },
                "quota_policy": {"block_above_5h_pct": 90.0, "block_above_7d_pct": 100.0},
            },
            {
                "worker_id": "glm_work_acc01",
                "enabled": True,
                "account": "glm_acc01",
                "driver": "glm",
                "quota_key": "glm_acc01:default",
                "freshness": "fresh",
                "windows": {
                    "5h": {"used_pct": 0.0, "resets_at": None},
                    "7d": {"used_pct": 10.0, "resets_at": now + 86400 * 6},
                },
                "quota_policy": {"block_above_5h_pct": 90.0, "block_above_7d_pct": 85.0},
            },
        ]
    }
    out = render_tmux_status(status_payload, narrow=False, now=now)
    import re as _re

    plain = _re.sub(r"#\[[^\]]*\]", "", out)
    assert "GLM" in plain
    assert "colour183" in out
    assert "colour141" in out
