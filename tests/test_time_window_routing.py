from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from agent_broker.config import ConfigValidationError, parse_and_validate_config
from agent_broker.models import AccountRuntimeInfo, QuotaSnapshot, RuntimeRoutingState, TierConfig, WindowUsage
from agent_broker.router import compute_subject_hash, make_quota_scope_id, route_turn, route_turn_fanout, tier_is_active

HKT = ZoneInfo("Asia/Hong_Kong")

TIME_WINDOW_YAML = """
schema_version: 1
defaults:
  quota:
    block_above_5h_pct: 90
    block_above_7d_pct: 92
drivers:
  agy:
    binary: "agy"
    enabled: true
    capabilities: ["read_only", "write"]
  claude:
    binary: "claude"
    enabled: true
    capabilities: ["read_only", "write"]
  codex:
    binary: "codex"
    enabled: true
    capabilities: ["read_only", "write"]
  minimax:
    binary: "mcode"
    enabled: true
    capabilities: ["read_only", "write"]
accounts:
  agy_acc01:
    driver: "agy"
    enabled: true
    quota_overrides:
      3p: { block_above_5h_pct: 100, block_above_7d_pct: 100 }
  claude_acc01:
    driver: "claude"
    enabled: true
  codex_acc01:
    driver: "codex"
    enabled: true
    quota_overrides:
      default: { block_above_5h_pct: 100, block_above_7d_pct: 100 }
  minimax_acc01:
    driver: "minimax"
    enabled: true
    quota_overrides:
      default: { block_above_5h_pct: 100, block_above_7d_pct: 100 }
workers:
  neo_acc01:
    account: "agy_acc01"
    quota_bucket: "gemini"
    model: "gemini-4-neon-high"
    enabled: true
  agy_opus_acc01:
    account: "agy_acc01"
    quota_bucket: "3p"
    model: "claude-opus-5-5-high"
    enabled: true
  opus_acc01:
    account: "claude_acc01"
    quota_bucket: "default"
    model: "claude-opus-5-5"
    enabled: true
  codex_acc01:
    account: "codex_acc01"
    quota_bucket: "default"
    model: "gpt-6.2-sol"
    enabled: true
  minimax_acc01:
    account: "minimax_acc01"
    quota_bucket: "default"
    model: "MiniMax-M4"
    enabled: true
roles:
  explore:     { pool: "large_context", mode: "read_only" }
  implement:   { pool: "execution",     mode: "write" }
  test:        { pool: "execution",     mode: "write" }
  review:      { pool: "review",        mode: "read_only" }
pools:
  large_context:
    tiers:
      - name: "offpeak_minimax"
        active_hours: "23:00-09:00"
        active_tz: "Asia/Hong_Kong"
        workers: ["minimax_acc01"]
      - name: "primary"
        workers: ["neo_acc01", "agy_opus_acc01", "opus_acc01"]
      - name: "fallback_codex"
        workers: ["codex_acc01"]
        announce_fallback: true
      - name: "fallback_minimax"
        workers: ["minimax_acc01"]
        announce_fallback: true
  execution:
    tiers:
      - name: "offpeak_minimax"
        active_hours: "23:00-09:00"
        active_tz: "Asia/Hong_Kong"
        workers: ["minimax_acc01"]
      - name: "primary"
        workers: ["neo_acc01", "agy_opus_acc01", "opus_acc01"]
      - name: "fallback_codex"
        workers: ["codex_acc01"]
        announce_fallback: true
      - name: "fallback_minimax"
        workers: ["minimax_acc01"]
        announce_fallback: true
  review:
    tiers:
      - name: "offpeak_minimax"
        active_hours: "23:00-09:00"
        active_tz: "Asia/Hong_Kong"
        workers: ["minimax_acc01"]
      - name: "primary"
        workers: ["codex_acc01"]
      - name: "secondary"
        workers: ["minimax_acc01"]
        announce_fallback: true
      - name: "fallback"
        workers: ["agy_opus_acc01", "neo_acc01", "opus_acc01"]
        announce_fallback: true
"""


def _ts_hkt(hour: int, minute: int = 0, second: int = 0) -> float:
    return datetime(2026, 12, 10, hour, minute, second, tzinfo=HKT).timestamp()


def _make_state(
    now: float,
    *,
    used_7d: dict[str, float] | None = None,
) -> RuntimeRoutingState:
    u7 = used_7d or {}
    accts = {
        "agy_acc01": ("agy", "agy@test"),
        "claude_acc01": ("claude", "claude@test"),
        "codex_acc01": ("codex", "codex@test"),
        "minimax_acc01": ("minimax", "mm@test"),
    }
    account_info: dict[str, AccountRuntimeInfo] = {}
    snapshots: dict[str, QuotaSnapshot] = {}
    for aid, (drv, subj) in accts.items():
        sh = compute_subject_hash(subj)
        account_info[aid] = AccountRuntimeInfo(aid, subj, sh, None, "fp")
        buckets = ("gemini", "3p") if drv == "agy" else ("default",)
        for bkt in buckets:
            sid = make_quota_scope_id(drv, sh, bkt)
            key = f"{aid}:{bkt}"
            pct = float(u7.get(key, 10.0))
            snapshots[sid] = QuotaSnapshot(
                sid,
                drv,
                bkt,
                {
                    "5h": WindowUsage("5h", 0.0, now + 3600, required=False),
                    "7d": WindowUsage("7d", pct, now + 4 * 86400, required=True),
                },
                ordinary_usage_allowed=(pct < 100.0),
                probe_seq=1,
                probe_started_at=now - 2,
                observed_at=now - 1,
            )
    return RuntimeRoutingState(
        now=now,
        account_info=account_info,
        snapshots=snapshots,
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


def test_tier_is_active_hkt_boundaries() -> None:
    overnight = TierConfig("offpeak", ("minimax_acc01",), active_hours="23:00-09:00", active_tz="Asia/Hong_Kong")
    assert tier_is_active(overnight, _ts_hkt(22, 59, 59)) is False
    assert tier_is_active(overnight, _ts_hkt(23, 0, 0)) is True
    assert tier_is_active(overnight, _ts_hkt(0, 0, 0)) is True
    assert tier_is_active(overnight, _ts_hkt(2, 45, 0)) is True
    assert tier_is_active(overnight, _ts_hkt(8, 59, 59)) is True
    assert tier_is_active(overnight, _ts_hkt(9, 0, 0)) is False
    assert tier_is_active(overnight, _ts_hkt(15, 30, 0)) is False

    daytime = TierConfig("day", ("neo_acc01",), active_hours="09:00-23:00", active_tz="Asia/Hong_Kong")
    assert tier_is_active(daytime, _ts_hkt(8, 59, 59)) is False
    assert tier_is_active(daytime, _ts_hkt(9, 0, 0)) is True
    assert tier_is_active(daytime, _ts_hkt(22, 59, 59)) is True
    assert tier_is_active(daytime, _ts_hkt(23, 0, 0)) is False

    always = TierConfig("always", ("neo_acc01",))
    assert tier_is_active(always, _ts_hkt(3, 0, 0)) is True
    assert tier_is_active(always, _ts_hkt(15, 0, 0)) is True


def test_offpeak_hkt_23_to_09_prioritizes_minimax_and_pairs_dual_review() -> None:
    cfg = parse_and_validate_config(TIME_WINDOW_YAML)
    for ts in (_ts_hkt(23, 0, 0), _ts_hkt(2, 30, 0), _ts_hkt(8, 59, 0)):
        # All workers have ample quota (even 10% used on others, 60% used on MiniMax) -> MiniMax STILL wins!
        st = _make_state(ts, used_7d={"minimax_acc01:default": 60.0})
        for role in ("explore", "implement", "test"):
            dec = route_turn(cfg, st, role)
            assert dec.selected_worker_id == "minimax_acc01", (role, ts, dec)
            assert dec.selected_tier_name == "offpeak_minimax"
            assert dec.announce_fallback is False

        # Dual review at night MUST pair MiniMax with another distinct model (Codex first)!
        fan = route_turn_fanout(cfg, st, "review", fanout=2)
        assert fan.selected_worker_ids == ("minimax_acc01", "codex_acc01")
        assert fan.degraded_to_single is False

        # When Codex is out of quota at night, dual review pairs MiniMax with AGY/Claude (never MiniMax+MiniMax)!
        st_no_codex = _make_state(ts, used_7d={"codex_acc01:default": 100.0, "minimax_acc01:default": 60.0})
        fan2 = route_turn_fanout(cfg, st_no_codex, "review", fanout=2)
        assert len(fan2.selected_worker_ids) == 2
        assert fan2.selected_worker_ids[0] == "minimax_acc01"
        assert fan2.selected_worker_ids[1] in ("agy_opus_acc01", "neo_acc01", "opus_acc01")

        # When MiniMax is exhausted at night -> falls back cleanly to primary pool!
        st_no_mm = _make_state(ts, used_7d={"minimax_acc01:default": 100.0})
        dec_fb = route_turn(cfg, st_no_mm, "implement")
        assert dec_fb.selected_worker_id in ("neo_acc01", "agy_opus_acc01", "opus_acc01")
        assert dec_fb.selected_tier_name == "primary"


def test_daytime_hkt_09_to_23_reserves_minimax_for_review_and_last_resort_only() -> None:
    cfg = parse_and_validate_config(TIME_WINDOW_YAML)
    for ts in (_ts_hkt(9, 0, 0), _ts_hkt(14, 0, 0), _ts_hkt(22, 59, 0)):
        # 1. All pools have quota -> explore/implement/test NEVER pick MiniMax!
        st_all = _make_state(ts, used_7d={"minimax_acc01:default": 5.0, "agy_acc01:3p": 50.0})
        for role in ("explore", "implement", "test"):
            dec = route_turn(cfg, st_all, role)
            assert dec.selected_worker_id in ("neo_acc01", "agy_opus_acc01", "opus_acc01")
            assert dec.selected_tier_name == "primary"
            assert dec.announce_fallback is False

        # 2. Primary pool exhausted, Codex still has quota -> picks Codex, STILL not MiniMax!
        st_only_codex_mm = _make_state(
            ts,
            used_7d={
                "agy_acc01:gemini": 100.0,
                "agy_acc01:3p": 100.0,
                "claude_acc01:default": 100.0,
                "codex_acc01:default": 50.0,
                "minimax_acc01:default": 5.0,
            },
        )
        for role in ("explore", "implement", "test"):
            dec = route_turn(cfg, st_only_codex_mm, role)
            assert dec.selected_worker_id == "codex_acc01"
            assert dec.selected_tier_name == "fallback_codex"

        # 3. ALL other pools (primary + codex) exhausted -> ONLY THEN falls back to MiniMax!
        st_only_mm = _make_state(
            ts,
            used_7d={
                "agy_acc01:gemini": 100.0,
                "agy_acc01:3p": 100.0,
                "claude_acc01:default": 100.0,
                "codex_acc01:default": 100.0,
                "minimax_acc01:default": 50.0,
            },
        )
        for role in ("explore", "implement", "test"):
            dec = route_turn(cfg, st_only_mm, role)
            assert dec.selected_worker_id == "minimax_acc01"
            assert dec.selected_tier_name == "fallback_minimax"
            assert dec.announce_fallback is True

        # 4. Daytime dual review STILL uses Codex + MiniMax normally!
        fan = route_turn_fanout(cfg, st_all, "review", fanout=2)
        assert fan.selected_worker_ids == ("codex_acc01", "minimax_acc01")
        assert fan.degraded_to_single is False


def test_config_rejects_invalid_active_hours_or_tz() -> None:
    bad_fmt = TIME_WINDOW_YAML.replace('active_hours: "23:00-09:00"', 'active_hours: "25:00-09:00"', 1)
    with pytest.raises(ConfigValidationError, match="active_hours"):
        parse_and_validate_config(bad_fmt)

    bad_same = TIME_WINDOW_YAML.replace('active_hours: "23:00-09:00"', 'active_hours: "09:00-09:00"', 1)
    with pytest.raises(ConfigValidationError, match="identical"):
        parse_and_validate_config(bad_same)

    bad_tz = TIME_WINDOW_YAML.replace('active_tz: "Asia/Hong_Kong"', 'active_tz: "Mars/Olympus"', 1)
    with pytest.raises(ConfigValidationError, match="active_tz"):
        parse_and_validate_config(bad_tz)


def test_companion_tier_schedule_yaml_overlays_legacy_config(tmp_path) -> None:
    import os
    from agent_broker.runner import BrokerService

    # Legacy config.yaml with NO active_hours / active_tz keys at all (so old MCP parsers accept it).
    legacy_yaml = "\n".join(
        ln for ln in TIME_WINDOW_YAML.splitlines() if "active_hours:" not in ln and "active_tz:" not in ln
    )
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(legacy_yaml, encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    (tmp_path / "tier_schedule.yaml").write_text(
        'tiers:\n  offpeak_minimax:\n    active_hours: "23:00-09:00"\n    active_tz: "Asia/Hong_Kong"\n',
        encoding="utf-8",
    )

    svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")
    cfg, warnings = svc.load_config()
    assert warnings == []
    assert cfg.pools["execution"].tiers[0].active_hours == "23:00-09:00"
    assert cfg.pools["execution"].tiers[0].active_tz == "Asia/Hong_Kong"
    assert cfg.pools["large_context"].tiers[0].active_hours == "23:00-09:00"
    assert cfg.pools["review"].tiers[0].active_hours == "23:00-09:00"

    # Off-peak -> MiniMax wins; Daytime -> primary wins.
    assert route_turn(cfg, _make_state(_ts_hkt(2, 30)), "implement").selected_worker_id == "minimax_acc01"
    assert route_turn(cfg, _make_state(_ts_hkt(14, 0)), "implement").selected_worker_id in (
        "neo_acc01",
        "agy_opus_acc01",
        "opus_acc01",
    )

