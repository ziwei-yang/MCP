"""Unit tests for quota routing, fail-closed planner protection, monotonic snapshots, and review.guaranteed_slots."""

from __future__ import annotations

from pathlib import Path
import time
from types import MappingProxyType

import yaml

from agent_broker.config import DEFAULT_CONFIG_YAML, parse_and_validate_config
from agent_broker.db import BrokerDB
from agent_broker.models import (
    AccountRuntimeInfo,
    CooldownState,
    ErrorCode,
    QuotaSnapshot,
    RuntimeRoutingState,
    StickyBlockState,
    WindowUsage,
)
from agent_broker.router import (
    _evaluate_worker_base,
    aggregate_planner_shared_scopes,
    compute_subject_hash,
    make_quota_scope_id,
    resolve_inflight_hold_pcts,
    route_turn,
    route_turn_fanout,
)
from agent_broker.subscriptions import Subscription, Subscriptions


def _base_state(now: float = 1000.0) -> tuple:
    cfg = parse_and_validate_config(DEFAULT_CONFIG_YAML)
    h_agy = compute_subject_hash("agy@example.com")
    h_cl = compute_subject_hash("claude@example.com")
    h_cx = compute_subject_hash("codex-acct-1")
    sc_gem = make_quota_scope_id("agy", h_agy, "gemini")
    sc_3p = make_quota_scope_id("agy", h_agy, "3p")
    sc_cl = make_quota_scope_id("claude", h_cl, "default")
    sc_cx = make_quota_scope_id("codex", h_cx, "default")

    def snap(sc: str, drv: str, b: str, u5: float, u7: float, seq: int = 1, obs: float = now) -> QuotaSnapshot:
        return QuotaSnapshot(
            quota_scope_id=sc,
            driver=drv,
            bucket=b,
            windows={"5h": WindowUsage("5h", u5), "7d": WindowUsage("7d", u7)},
            ordinary_usage_allowed=True,
            probe_seq=seq,
            probe_started_at=obs - 1.0,
            observed_at=obs,
        )

    state = RuntimeRoutingState(
        now=now,
        account_info={
            "agy_acc01": AccountRuntimeInfo("agy_acc01", "agy@example.com", h_agy),
            "claude_acc01": AccountRuntimeInfo("claude_acc01", "claude@example.com", h_cl),
            "codex_acc01": AccountRuntimeInfo("codex_acc01", "codex-acct-1", h_cx),
        },
        snapshots={
            sc_gem: snap(sc_gem, "agy", "gemini", 10.0, 50.0),
            sc_3p: snap(sc_3p, "agy", "3p", 5.0, 10.0),
            sc_cl: snap(sc_cl, "claude", "default", 10.0, 30.0),
            sc_cx: snap(sc_cx, "codex", "default", 1.0, 2.0),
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
    return cfg, state, {"gem": sc_gem, "3p": sc_3p, "cl": sc_cl, "cx": sc_cx}


def test_routes_to_highest_remaining_quota_and_lru_tie_break() -> None:
    cfg, state, scopes = _base_state()
    # agy_opus_acc01 (3p bucket) has 90% remaining (85% after +1 penalty) -> highest in tier 1!
    dec = route_turn(cfg, state, "implement")
    assert dec.selected_worker_id == "agy_opus_acc01"
    assert dec.announce_fallback is False

    # Equalize 3p (threshold=95%, used=15% -> 80% disposable) and gemini (threshold=90%, used=10% -> 80% disposable)
    # -> LRU breaks tie!
    state.snapshots[scopes["3p"]] = QuotaSnapshot(
        scopes["3p"], "agy", "3p", {"5h": WindowUsage("5h", 5.0), "7d": WindowUsage("7d", 15.0)},
        True, 1, 999.0, 1000.0
    )
    state.snapshots[scopes["gem"]] = QuotaSnapshot(
        scopes["gem"], "agy", "gemini", {"5h": WindowUsage("5h", 5.0), "7d": WindowUsage("7d", 10.0)},
        True, 1, 999.0, 1000.0
    )
    state.worker_last_dispatched["agy_opus_acc01"] = 500.0
    state.worker_last_dispatched["neo_acc01"] = 100.0
    dec2 = route_turn(cfg, state, "implement")
    assert dec2.selected_worker_id == "neo_acc01"


def test_planner_shared_fail_closed_and_alias_aggregation(tmp_path: Path) -> None:
    d = yaml.safe_load(DEFAULT_CONFIG_YAML)
    # Add second claude config account NOT marked is_planner_shared, but resolving to SAME real subject!
    d["accounts"]["claude_acc02"] = {
        "driver": "claude",
        "enabled": True,
        "is_planner_shared": False,
        "auth_isolation": {"mode": "isolated", "env": {"CLAUDE_CONFIG_DIR": str(tmp_path / "c2")}},
        "max_concurrency": 2,
    }
    d["workers"]["opus_acc02"] = {
        "account": "claude_acc02",
        "quota_bucket": "default",
        "model": "claude-opus-5-5",
        "enabled": True,
        "weight": 1.0,
    }
    d["pools"]["execution"]["tiers"][0]["workers"] = ["opus_acc02"]
    cfg = parse_and_validate_config(yaml.safe_dump(d))

    now = 2000.0
    h_same = compute_subject_hash("same-sub@example.com")
    h_cx = compute_subject_hash("codex-1")
    sc_cx = make_quota_scope_id("codex", h_cx, "default")
    # Missing snapshot (unknown) for same-sub -> MUST fail-closed even via unmarked alias claude_acc02!
    state = RuntimeRoutingState(
        now=now,
        account_info={
            "claude_acc01": AccountRuntimeInfo("claude_acc01", "same-sub@example.com", h_same),
            "claude_acc02": AccountRuntimeInfo("claude_acc02", "same-sub@example.com", h_same),
            "codex_acc01": AccountRuntimeInfo("codex_acc01", "codex-1", h_cx),
        },
        snapshots={
            sc_cx: QuotaSnapshot(sc_cx, "codex", "default", {"5h": WindowUsage("5h", 1.0), "7d": WindowUsage("7d", 1.0)}, True, 1, now - 1, now)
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
    dec = route_turn(cfg, state, "implement")
    # opus_acc02 blocked by fail-closed -> falls back to codex_acc01!
    assert dec.selected_worker_id == "codex_acc01"
    assert dec.announce_fallback is True
    op2_eval = next(e for e in dec.evaluations if e.worker_id == "opus_acc02")
    assert op2_eval.reason == ErrorCode.QUOTA_BLOCKED


def test_unlimited_concurrency_by_default() -> None:
    cfg, state, _ = _base_state()
    busy = RuntimeRoutingState(
        **{
            **state.__dict__,
            "global_in_use": 20,
            "account_in_use": {"agy_acc01": 10, "claude_acc01": 10, "codex_acc01": 10},
            "worker_in_use": {"neo_acc01": 10, "agy_opus_acc01": 10, "opus_acc01": 10, "codex_acc01": 10},
            "review_inflight": 0,
        }
    )
    for role in ("implement", "explore", "plan_review", "code_review"):
        dec = route_turn(cfg, busy, role)
        assert dec.selected_worker_id is not None
        assert dec.error_code is None
        assert dec.review_effective_reserved == 0
        assert all(ev.reason != ErrorCode.CONCURRENCY_FULL for ev in dec.evaluations)


def test_review_guaranteed_slots_protects_global_and_codex_capacity() -> None:
    _, state, _ = _base_state()
    d = yaml.safe_load(DEFAULT_CONFIG_YAML)
    d["defaults"]["execution"]["global_max_concurrency"] = 4
    d["pools"]["review"]["guaranteed_slots"] = 1
    cfg = parse_and_validate_config(yaml.safe_dump(d))
    # Global max = 4, review.guaranteed_slots = 1. Put 3 execution tasks in use.
    state_3 = RuntimeRoutingState(**{**state.__dict__, "global_in_use": 3, "review_inflight": 0})
    dec_exec = route_turn(cfg, state_3, "implement")
    # 4th execution task MUST be rejected with concurrency_full to protect review slot!
    assert dec_exec.selected_worker_id is None
    assert dec_exec.error_code == ErrorCode.CONCURRENCY_FULL
    assert dec_exec.review_effective_reserved == 1

    # Meanwhile a review task CAN claim that 4th global slot!
    dec_rev = route_turn(cfg, state_3, "code_review")
    assert dec_rev.selected_worker_id == "codex_acc01"

    # Once 1 review IS running, review_inflight=1 -> R_eff=0, so execution can use remaining slots if global < 4
    state_rev_running = RuntimeRoutingState(**{**state.__dict__, "global_in_use": 3, "review_inflight": 1})
    dec_exec2 = route_turn(cfg, state_rev_running, "implement")
    assert dec_exec2.selected_worker_id is not None
    assert dec_exec2.review_effective_reserved == 0


def test_sticky_hard_block_not_cleared_by_stale_or_local_fallback() -> None:
    cfg, state, scopes = _base_state(now=5000.0)
    # Mark all tier 1 except neo_acc01 as cooled; give neo_acc01 a sticky block at seq 10 and stale snapshot at seq 9
    state.cooldowns[scopes["3p"]] = CooldownState(scopes["3p"], 9999.0, 10)
    state.cooldowns[scopes["cl"]] = CooldownState(scopes["cl"], 9999.0, 10)
    state.sticky_blocks[scopes["gem"]] = StickyBlockState(scopes["gem"], blocked_seq=10, blocked_at=4000.0)
    state.snapshots[scopes["gem"]] = QuotaSnapshot(
        scopes["gem"], "agy", "gemini", {"5h": WindowUsage("5h", 10.0), "7d": WindowUsage("7d", 10.0)},
        True, probe_seq=9, probe_started_at=4500.0, observed_at=4500.0  # stale & older seq
    )
    dec = route_turn(cfg, state, "implement")
    assert dec.selected_worker_id == "codex_acc01"  # degraded because neo_acc01 still sticky-blocked

    # Now fresh snapshot with seq=11 clears sticky block!
    state.snapshots[scopes["gem"]] = QuotaSnapshot(
        scopes["gem"], "agy", "gemini", {"5h": WindowUsage("5h", 10.0), "7d": WindowUsage("7d", 10.0)},
        True, probe_seq=11, probe_started_at=4998.0, observed_at=4999.0
    )
    dec2 = route_turn(cfg, state, "implement")
    assert dec2.selected_worker_id == "neo_acc01"


def test_late_probe_cannot_overwrite_429_invalidated_seq(tmp_path: Path) -> None:
    db = BrokerDB(tmp_path / "state.db")
    cfg = db.publish_config_text(DEFAULT_CONFIG_YAML)
    now = time.time()

    # Probe 1 acquires seq=1
    seq1 = db.acquire_probe_lease("codex_acc01", 10.0, now=now)
    assert seq1 is not None
    # Initial commit seq=1 so account subject is known
    db.commit_probe_snapshot(
        cfg,
        "codex_acc01",
        "codex-sub-1",
        "fp1",
        seq1,
        now - 1,
        [QuotaSnapshot("", "codex", "default", {"5h": WindowUsage("5h", 5.0), "7d": WindowUsage("7d", 5.0)}, True, seq1, now - 1, now)],
        now=now,
    )

    # Probe 2 acquires seq=2 (will return late!)
    seq2 = db.acquire_probe_lease("codex_acc01", 10.0, now=now + 15)
    assert seq2 is not None and seq2 > seq1

    # Meanwhile a non-retryable turn 2 hits 429 -> writes cooldown + invalidated_seq=3!
    tid, _ = db.create_task(
        role="code_review", mode="read_only", prompt="r1",
        repo_root="/tmp", workdir="/tmp", target_branch="main", base_oid="0" * 40, now=now + 16
    )
    claim1 = db.claim_attempt(cfg, tid, 1, 100, "t0", now=now + 16)
    assert claim1.claimed and claim1.attempt_id
    db.cas_start_running(claim1.attempt_id, 101, "t1", 900, now=now + 16)
    db.cas_complete_attempt(
        claim1.attempt_id, status=db.list_tasks()[0] and __import__("agent_broker.models", fromlist=["AttemptStatus"]).AttemptStatus.COMPLETED,
        summary={"ok": True}, session_id="sess-1", now=now + 17
    )
    t2 = db.reply_task(tid, 1, "r2", now=now + 18)
    claim2 = db.claim_attempt(cfg, tid, t2, 100, "t0", now=now + 18)
    assert claim2.claimed and claim2.attempt_id
    db.cas_start_running(claim2.attempt_id, 102, "t2", 900, now=now + 18)

    won, retry_id = db.cas_handle_429(
        cfg, claim2.attempt_id, cooldown_until=now + 1800,
        clean_baseline_for_retry=True, runner_pid=100, runner_start_time="t0", now=now + 19
    )
    assert won is True
    assert retry_id is None  # turn 2 is NOT retryable, yet cooldown + invalidated_seq MUST be written!

    # Now late probe seq2 tries to commit 5% usage -> MUST BE DROPPED because seq2 <= invalidated_seq!
    updated = db.commit_probe_snapshot(
        cfg,
        "codex_acc01",
        "codex-sub-1",
        "fp1",
        seq2,
        now + 15,
        [QuotaSnapshot("", "codex", "default", {"5h": WindowUsage("5h", 5.0), "7d": WindowUsage("7d", 5.0)}, True, seq2, now + 15, now + 20)],
        now=now + 20,
    )
    assert updated == []


def test_deterministic_mixed_rejection_order() -> None:
    _, state, scopes = _base_state()
    d = yaml.safe_load(DEFAULT_CONFIG_YAML)
    d["accounts"]["agy_acc01"]["max_concurrency"] = 2
    cfg = parse_and_validate_config(yaml.safe_dump(d))
    # In execution tier 1: neo=concurrency_full (via account_in_use), agy_opus=concurrency_full, opus=auth_error
    state.account_in_use["agy_acc01"] = 2
    state.account_info["claude_acc01"] = AccountRuntimeInfo(
        "claude_acc01", None, None, auth_error=ErrorCode.AUTH_ERROR
    )
    # fallback_on_concurrency_full=False -> step 3(ii) stops with concurrency_full (does NOT burn codex!)
    dec = route_turn(cfg, state, "implement")
    assert dec.selected_worker_id is None
    assert dec.error_code == ErrorCode.CONCURRENCY_FULL

    # Now enable fallback_on_concurrency_full=True while fallback_on_non_quota_error=False -> step 3(iii) stops with auth_error!
    d["pools"]["execution"]["fallback_on_concurrency_full"] = True
    cfg2 = parse_and_validate_config(yaml.safe_dump(d))
    dec2 = route_turn(cfg2, state, "implement")
    assert dec2.selected_worker_id is None
    assert dec2.error_code == ErrorCode.AUTH_ERROR

    # Now if opus is quota_blocked instead of auth_error, pure concurrency_full + quota_blocked degrades to tier 2!
    state.account_info["claude_acc01"] = AccountRuntimeInfo(
        "claude_acc01", "claude@example.com", compute_subject_hash("claude@example.com")
    )
    state.snapshots[scopes["cl"]] = QuotaSnapshot(
        scopes["cl"], "claude", "default", {"5h": WindowUsage("5h", 95.0), "7d": WindowUsage("7d", 95.0)}, True, 1, 999.0, 1000.0
    )
    dec3 = route_turn(cfg2, state, "implement")
    assert dec3.selected_worker_id == "codex_acc01"
    assert dec3.announce_fallback is True


def test_explore_uses_large_context_and_reviews_prefer_codex() -> None:
    cfg, state, scopes = _base_state()
    assert cfg.roles["explore"].pool == "large_context"
    assert cfg.roles["review"].pool == "review"
    assert cfg.roles["plan_review"].pool == "review"
    assert cfg.roles["code_review"].pool == "review"

    # Even when codex has the highest remaining quota (98%), explore picks 1M-context tier 1!
    dec_expl = route_turn(cfg, state, "explore")
    assert dec_expl.selected_worker_id in {"neo_acc01", "agy_opus_acc01", "opus_acc01"}
    assert dec_expl.selected_tier_name == "primary"
    assert dec_expl.announce_fallback is False

    # Unified `review` and legacy aliases (`plan_review`, `code_review`) all route to review pool -> codex_acc01 primary
    for role in ("review", "plan_review", "code_review"):
        dec_rev = route_turn(cfg, state, role)
        assert dec_rev.selected_worker_id == "codex_acc01"
        assert dec_rev.selected_tier_name == "primary"
        assert dec_rev.announce_fallback is False

    # If codex is cooled/quota-blocked, review/plan_review fall back to Opus / Neon
    state.cooldowns[scopes["cx"]] = CooldownState(scopes["cx"], 9999.0, 10)
    for role in ("review", "plan_review"):
        dec_pr_fb = route_turn(cfg, state, role)
        assert dec_pr_fb.selected_worker_id in {"agy_opus_acc01", "neo_acc01", "opus_acc01"}
        assert dec_pr_fb.selected_tier_name == "fallback"
        assert dec_pr_fb.announce_fallback is True
    state.cooldowns.pop(scopes["cx"], None)

    # If all 1M-context workers are quota-blocked/cooled, explore falls back to codex_acc01
    state.cooldowns[scopes["gem"]] = CooldownState(scopes["gem"], 9999.0, 10)
    state.cooldowns[scopes["3p"]] = CooldownState(scopes["3p"], 9999.0, 10)
    state.cooldowns[scopes["cl"]] = CooldownState(scopes["cl"], 9999.0, 10)
    dec_fb = route_turn(cfg, state, "explore")
    assert dec_fb.selected_worker_id == "codex_acc01"
    assert dec_fb.selected_tier_name == "fallback"
    assert dec_fb.announce_fallback is True


def test_inflight_penalty_only_affects_score_not_hard_block_and_codex_threshold_is_100() -> None:
    cfg, state, scopes = _base_state()
    # Codex at 42% 5h with 5 inflight + 2 unreconciled -> hold=50% (projected 92% < 100%),
    # inflight_penalty only affects score, so code_review MUST still route to codex_acc01!
    state.snapshots[scopes["cx"]] = QuotaSnapshot(
        scopes["cx"], "codex", "default",
        {"5h": WindowUsage("5h", 42.0), "7d": WindowUsage("7d", 53.0)},
        True, 1, 999.0, 1000.0,
    )
    state.scope_inflight[scopes["cx"]] = 5
    state.scope_unreconciled_ended[scopes["cx"]] = 2

    dec = route_turn(cfg, state, "code_review")
    assert dec.selected_worker_id == "codex_acc01"
    assert dec.error_code is None

    # At 99.5% real usage with 5 still inflight, Codex projected 114.5% >= 100% -> deflected to fallback!
    state.snapshots[scopes["cx"]] = QuotaSnapshot(
        scopes["cx"], "codex", "default",
        {"5h": WindowUsage("5h", 99.5), "7d": WindowUsage("7d", 53.0)},
        True, 2, 999.0, 1000.0,
    )
    dec_99_busy = route_turn(cfg, state, "code_review")
    assert dec_99_busy.selected_worker_id != "codex_acc01"

    # Once inflight drops to 0, 99.5% real usage is still allowed (< 100%)
    state.scope_inflight[scopes["cx"]] = 0
    dec_99 = route_turn(cfg, state, "code_review")
    assert dec_99.selected_worker_id == "codex_acc01"

    # At 100.0% real usage, Codex is exhausted and degrades to fallback tier
    state.snapshots[scopes["cx"]] = QuotaSnapshot(
        scopes["cx"], "codex", "default",
        {"5h": WindowUsage("5h", 100.0), "7d": WindowUsage("7d", 53.0)},
        True, 3, 999.0, 1000.0,
    )
    dec_100 = route_turn(cfg, state, "code_review")
    cx_ev = next(e for e in dec_100.evaluations if e.worker_id == "codex_acc01")
    assert cx_ev.eligible is False
    assert cx_ev.reason == ErrorCode.QUOTA_BLOCKED
    assert dec_100.selected_worker_id != "codex_acc01"


def test_hourly_remaining_score_prefers_soon_resetting_worker_and_attenuates_tight_5h() -> None:
    cfg, state, scopes = _base_state(now=10_000.0)
    H = 3600.0
    # Block agy_opus_acc01 so neo_acc01 vs opus_acc01 compete cleanly.
    state.snapshots[scopes["3p"]] = QuotaSnapshot(
        scopes["3p"], "agy", "3p", {"7d": WindowUsage("7d", 98.0, 10_000.0 + 70 * H)}, True, 1, 9999.0, 10_000.0
    )
    # neo_acc01 has LOWER disposable remaining (90-65=25%) than opus_acc01 (50-10=40%),
    # BUT neo resets in 24h ((25-5)/24 = 0.833%/h) vs opus in 100h ((40-5)/100 * 0.5 = 0.175%/h) -> neo MUST win!
    state.snapshots[scopes["gem"]] = QuotaSnapshot(
        scopes["gem"], "agy", "gemini",
        {"5h": WindowUsage("5h", 5.0, 10_000.0 + 3 * H), "7d": WindowUsage("7d", 65.0, 10_000.0 + 24 * H)},
        True, 1, 9999.0, 10_000.0,
    )
    state.snapshots[scopes["cl"]] = QuotaSnapshot(
        scopes["cl"], "claude", "default",
        {"5h": WindowUsage("5h", 0.0, None, False), "7d": WindowUsage("7d", 10.0, 10_000.0 + 100 * H)},
        True, 1, 9999.0, 10_000.0,
    )
    dec = route_turn(cfg, state, "implement")
    assert dec.selected_worker_id == "neo_acc01"

    # Now push neo_acc01's 5h window to 89% used (still eligible <90%, rem_5h after 5% penalty = 6% -> headroom = 6/30 = 0.20 -> 0.167%/h < 0.175%/h)
    # -> opus_acc01 wins to avoid tripping neo's tight 5h window!
    state.snapshots[scopes["gem"]] = QuotaSnapshot(
        scopes["gem"], "agy", "gemini",
        {"5h": WindowUsage("5h", 89.0, 10_000.0 + 3 * H), "7d": WindowUsage("7d", 65.0, 10_000.0 + 24 * H)},
        True, 2, 9999.0, 10_000.0,
    )
    dec2 = route_turn(cfg, state, "implement")
    assert dec2.selected_worker_id == "opus_acc01"


def test_codex_execution_spillover_requires_both_low_primary_and_expiring_codex() -> None:
    cfg, state, scopes = _base_state(now=20_000.0)
    H = 3600.0
    # Primary tight (Neo 40%/104.6h=0.38%/h < 0.55%/h & eligible under 70% reserve threshold; Opus & 3P blocked)
    # AND Codex has 31% remaining resetting in 30h (1.03%/h)!
    state.snapshots[scopes["3p"]] = QuotaSnapshot(
        scopes["3p"], "agy", "3p", {"7d": WindowUsage("7d", 98.4, 20_000.0 + 71.5 * H)}, True, 1, 19999.0, 20_000.0
    )
    state.snapshots[scopes["gem"]] = QuotaSnapshot(
        scopes["gem"], "agy", "gemini",
        {"5h": WindowUsage("5h", 6.0, 20_000.0 + 3 * H), "7d": WindowUsage("7d", 60.0, 20_000.0 + 104.6 * H)},
        True, 1, 19999.0, 20_000.0,
    )
    state.snapshots[scopes["cl"]] = QuotaSnapshot(
        scopes["cl"], "claude", "default",
        {"5h": WindowUsage("5h", 0.0, None, False), "7d": WindowUsage("7d", 53.0, 20_000.0 + 99.5 * H)},
        True, 1, 19999.0, 20_000.0,
    )
    state.snapshots[scopes["cx"]] = QuotaSnapshot(
        scopes["cx"], "codex", "default",
        {"5h": WindowUsage("5h", 27.0, 20_000.0 + 4 * H), "7d": WindowUsage("7d", 69.0, 20_000.0 + 30.1 * H)},
        True, 1, 19999.0, 20_000.0,
    )

    # 1. Both conditions met -> when primary has active load, `implement` gently spills over 1 task to codex_acc01,
    #    and the 2nd concurrent `implement` does NOT pile onto $20 Codex (max_inflight=1)!
    state.scope_inflight[scopes["cl"]] = 5
    state.scope_inflight[scopes["gem"]] = 3
    dec_impl = route_turn(cfg, state, "implement")
    assert dec_impl.selected_worker_id == "codex_acc01"
    assert dec_impl.fallback_reason and "spillover:" in dec_impl.fallback_reason

    # With 1 Codex task already running, next `implement` goes back to primary (never hammers $20 Codex)
    state.scope_inflight[scopes["cx"]] = 1
    dec_impl2 = route_turn(cfg, state, "implement")
    assert dec_impl2.selected_worker_id in {"opus_acc01", "neo_acc01"}
    state.scope_inflight[scopes["cx"]] = 0

    # 2. `large_context` role (`explore`) NEVER spills over to Codex when primary is eligible!
    dec_lc = route_turn(cfg, state, "explore")
    assert dec_lc.selected_worker_id in {"opus_acc01", "neo_acc01"}

    # 3. Condition 2b fails (Codex resets in 72h > 36h) -> NO spillover!
    state.snapshots[scopes["cx"]] = QuotaSnapshot(
        scopes["cx"], "codex", "default",
        {"5h": WindowUsage("5h", 10.0, 20_000.0 + 4 * H), "7d": WindowUsage("7d", 20.0, 20_000.0 + 72.0 * H)},
        True, 2, 19999.0, 20_000.0,
    )
    assert route_turn(cfg, state, "implement").selected_worker_id in {"opus_acc01", "neo_acc01"}

    # 4. Condition 2a fails (Codex only 15% remaining < 20%, even resetting in 12h) -> NO spillover!
    state.snapshots[scopes["cx"]] = QuotaSnapshot(
        scopes["cx"], "codex", "default",
        {"5h": WindowUsage("5h", 10.0, 20_000.0 + 4 * H), "7d": WindowUsage("7d", 85.0, 20_000.0 + 12.0 * H)},
        True, 3, 19999.0, 20_000.0,
    )
    assert route_turn(cfg, state, "implement").selected_worker_id in {"opus_acc01", "neo_acc01"}

    # 5. Condition 1 fails (Opus has plenty: 75% rem / 99.5h = 0.75%/h >= 0.55%/h) -> NO spillover!
    state.snapshots[scopes["cx"]] = QuotaSnapshot(
        scopes["cx"], "codex", "default",
        {"5h": WindowUsage("5h", 10.0, 20_000.0 + 4 * H), "7d": WindowUsage("7d", 69.0, 20_000.0 + 30.1 * H)},
        True, 4, 19999.0, 20_000.0,
    )
    state.snapshots[scopes["cl"]] = QuotaSnapshot(
        scopes["cl"], "claude", "default",
        {"5h": WindowUsage("5h", 0.0, None, False), "7d": WindowUsage("7d", 25.0, 20_000.0 + 99.5 * H)},
        True, 2, 19999.0, 20_000.0,
    )
    assert route_turn(cfg, state, "implement").selected_worker_id in {"opus_acc01", "neo_acc01"}


def test_claude_dynamic_reserve_hourly_daily_and_50pct_cap() -> None:
    from agent_broker.router import compute_dynamic_reserve_pct

    # Exact piecewise curve: 1%/h within each 24h day, capped at 15%/day, overall capped at 50%
    assert compute_dynamic_reserve_pct(5.0, 1.0, 15.0, 50.0) == 5.0
    assert compute_dynamic_reserve_pct(15.0, 1.0, 15.0, 50.0) == 15.0
    assert compute_dynamic_reserve_pct(20.0, 1.0, 15.0, 50.0) == 15.0
    assert compute_dynamic_reserve_pct(24.0, 1.0, 15.0, 50.0) == 15.0
    assert compute_dynamic_reserve_pct(30.0, 1.0, 15.0, 50.0) == 21.0
    assert compute_dynamic_reserve_pct(48.0, 1.0, 15.0, 50.0) == 30.0
    assert compute_dynamic_reserve_pct(70.7, 1.0, 15.0, 50.0) == 45.0
    assert compute_dynamic_reserve_pct(77.0, 1.0, 15.0, 50.0) == 50.0
    assert compute_dynamic_reserve_pct(168.0, 1.0, 15.0, 50.0) == 50.0

    cfg, state, scopes = _base_state(now=30_000.0)
    H = 3600.0
    # Block peers in primary so we inspect opus_acc01 directly
    state.snapshots[scopes["gem"]] = QuotaSnapshot(
        scopes["gem"], "agy", "gemini", {"7d": WindowUsage("7d", 95.0, 30_000.0 + 100 * H)}, True, 1, 29999.0, 30_000.0
    )
    state.snapshots[scopes["3p"]] = QuotaSnapshot(
        scopes["3p"], "agy", "3p", {"7d": WindowUsage("7d", 98.0, 30_000.0 + 50 * H)}, True, 1, 29999.0, 30_000.0
    )

    for hours_left, used_ok, used_block in [
        (168.0, 49.0, 50.0),  # cap 50% -> block >= 50%
        (70.7, 54.0, 55.0),   # 2*15 + 15 = 45% -> block >= 55%
        (30.0, 78.0, 79.0),   # 1*15 + 6 = 21% -> block >= 79%
        (20.0, 84.0, 85.0),   # min(20, 15) = 15% -> block >= 85%
        (5.0, 94.0, 95.0),    # min(5, 15) = 5% -> block >= 95%
    ]:
        state.snapshots[scopes["cl"]] = QuotaSnapshot(
            scopes["cl"], "claude", "default",
            {"5h": WindowUsage("5h", 0.0, None, False), "7d": WindowUsage("7d", used_ok, 30_000.0 + hours_left * H)},
            True, 10, 29999.0, 30_000.0,
        )
        assert route_turn(cfg, state, "implement").selected_worker_id == "opus_acc01"

        state.snapshots[scopes["cl"]] = QuotaSnapshot(
            scopes["cl"], "claude", "default",
            {"5h": WindowUsage("5h", 0.0, None, False), "7d": WindowUsage("7d", used_block, 30_000.0 + hours_left * H)},
            True, 11, 29999.0, 30_000.0,
        )
        dec_b = route_turn(cfg, state, "implement")
        op_ev = next(e for e in dec_b.evaluations if e.worker_id == "opus_acc01")
        assert op_ev.eligible is False and op_ev.reason == ErrorCode.QUOTA_BLOCKED


def test_claude_fable_share_reserve_and_disposable_scoring_with_half_weight() -> None:
    cfg, state, scopes = _base_state(now=40_000.0)
    H = 3600.0
    assert cfg.workers["opus_acc01"].weight == 0.5
    fable_scope = make_quota_scope_id("claude", compute_subject_hash("claude@example.com"), "fable")

    # Block AGY peers first to verify exact Fable-aware Claude thresholds across all scenarios
    state.snapshots[scopes["gem"]] = QuotaSnapshot(
        scopes["gem"], "agy", "gemini", {"7d": WindowUsage("7d", 95.0, 40_000.0 + 100 * H)}, True, 1, 39999.0, 40_000.0
    )
    state.snapshots[scopes["3p"]] = QuotaSnapshot(
        scopes["3p"], "agy", "3p", {"7d": WindowUsage("7d", 98.0, 40_000.0 + 50 * H)}, True, 1, 39999.0, 40_000.0
    )

    for fable_used, hours_left, used_ok, used_block in [
        (0.0, 168.0, 49.0, 50.0),    # Fable 0% -> reserve 50% -> block >= 50%
        (40.0, 100.0, 69.0, 70.0),   # Fable 40% (20% of total) -> reserve 30% -> block >= 70%
        (80.0, 70.0, 84.0, 85.0),    # Fable 80% -> reserve_fable 10%, floor 15% -> block >= 85%
        (100.0, 52.0, 84.0, 85.0),   # Fable 100% -> floor 15% -> block >= 85%
        (100.0, 5.0, 94.0, 95.0),    # Fable 100%, 5h left -> floor 5% -> block >= 95%
    ]:
        state.snapshots[fable_scope] = QuotaSnapshot(
            fable_scope, "claude", "fable",
            {"7d": WindowUsage("7d", fable_used, 40_000.0 + hours_left * H)},
            True, 10, 39999.0, 40_000.0,
        )
        state.snapshots[scopes["cl"]] = QuotaSnapshot(
            scopes["cl"], "claude", "default",
            {"5h": WindowUsage("5h", 0.0, None, False), "7d": WindowUsage("7d", used_ok, 40_000.0 + hours_left * H)},
            True, 10, 39999.0, 40_000.0,
        )
        assert route_turn(cfg, state, "implement").selected_worker_id == "opus_acc01"

        state.snapshots[scopes["cl"]] = QuotaSnapshot(
            scopes["cl"], "claude", "default",
            {"5h": WindowUsage("5h", 0.0, None, False), "7d": WindowUsage("7d", used_block, 40_000.0 + hours_left * H)},
            True, 11, 39999.0, 40_000.0,
        )
        dec_b = route_turn(cfg, state, "implement")
        op_ev = next(e for e in dec_b.evaluations if e.worker_id == "opus_acc01")
        assert op_ev.eligible is False and op_ev.reason == ErrorCode.QUOTA_BLOCKED

    # Week start: all 0% used, 168h left, Fable 0% -> AGY-3P ((95-5)/168) > AGY-G ((70-5)/168) >
    # Claude ((50-5)/168 * 0.5) so subagents prefer AGY first!
    state.snapshots[fable_scope] = QuotaSnapshot(
        fable_scope, "claude", "fable", {"7d": WindowUsage("7d", 0.0, 40_000.0 + 168 * H)}, True, 20, 39999.0, 40_000.0
    )
    state.snapshots[scopes["cl"]] = QuotaSnapshot(
        scopes["cl"], "claude", "default",
        {"5h": WindowUsage("5h", 0.0, None, False), "7d": WindowUsage("7d", 0.0, 40_000.0 + 168 * H)},
        True, 20, 39999.0, 40_000.0,
    )
    state.snapshots[scopes["gem"]] = QuotaSnapshot(
        scopes["gem"], "agy", "gemini",
        {"5h": WindowUsage("5h", 0.0, 40_000.0 + 5 * H), "7d": WindowUsage("7d", 0.0, 40_000.0 + 168 * H)},
        True, 20, 39999.0, 40_000.0,
    )
    state.snapshots[scopes["3p"]] = QuotaSnapshot(
        scopes["3p"], "agy", "3p",
        {"5h": WindowUsage("5h", 0.0, 40_000.0 + 5 * H), "7d": WindowUsage("7d", 0.0, 40_000.0 + 168 * H)},
        True, 20, 39999.0, 40_000.0,
    )
    dec_start = route_turn(cfg, state, "implement")
    assert dec_start.selected_worker_id == "agy_opus_acc01"
    scores = {e.worker_id: e.score for e in dec_start.evaluations if e.eligible}
    assert scores["agy_opus_acc01"] > scores["neo_acc01"] > scores["opus_acc01"] * 2.5

    # Near reset (10h left), Fable 100%, Claude only 50% used (threshold 90% -> 40% disposable / 10h * 0.5 = 1.75)
    # beats freshly reset AGY-G (70/168) so surplus Claude quota is not wasted!
    state.snapshots[fable_scope] = QuotaSnapshot(
        fable_scope, "claude", "fable", {"7d": WindowUsage("7d", 100.0, 40_000.0 + 10 * H)}, True, 21, 39999.0, 40_000.0
    )
    state.snapshots[scopes["cl"]] = QuotaSnapshot(
        scopes["cl"], "claude", "default",
        {"5h": WindowUsage("5h", 0.0, None, False), "7d": WindowUsage("7d", 50.0, 40_000.0 + 10 * H)},
        True, 21, 39999.0, 40_000.0,
    )
    state.snapshots[scopes["3p"]] = QuotaSnapshot(
        scopes["3p"], "agy", "3p",
        {"5h": WindowUsage("5h", 0.0, 40_000.0 + 5 * H), "7d": WindowUsage("7d", 96.0, 40_000.0 + 100 * H)},
        True, 21, 39999.0, 40_000.0,
    )
    assert route_turn(cfg, state, "implement").selected_worker_id == "opus_acc01"


def test_agy_gemini_dynamic_reserve_30_pct_piecewise_and_3p_unchanged() -> None:
    from agent_broker.router import resolve_dynamic_reserve_policy

    cfg, state, scopes = _base_state(now=50_000.0)
    H = 3600.0
    agy_acct = cfg.accounts["agy_acc01"]

    # Default config enables piecewise 30% dynamic reserve on AGY-G (gemini) only; AGY-3P (3p) stays static 95%.
    assert resolve_dynamic_reserve_policy(agy_acct, "gemini", cfg.workers["neo_acc01"]) == (1.0, 15.0, 30.0)
    assert resolve_dynamic_reserve_policy(agy_acct, "3p", cfg.workers["agy_opus_acc01"]) is None

    # Verify exact AGY-G hard-block threshold curve: min(30%, 15%/day + 1%/hour) -> 100% - reserve.
    for hours_left, expected_threshold in (
        (168.0, 70.0),
        (48.0, 70.0),
        (36.0, 73.0),
        (24.0, 85.0),
        (15.0, 85.0),
        (10.0, 90.0),
        (3.0, 97.0),
    ):
        state.snapshots[scopes["gem"]] = QuotaSnapshot(
            scopes["gem"],
            "agy",
            "gemini",
            {"5h": WindowUsage("5h", 0.0, 50_000.0 + 5 * H), "7d": WindowUsage("7d", expected_threshold - 0.5, 50_000.0 + hours_left * H)},
            True,
            30,
            49999.0,
            50_000.0,
        )
        ev_ok = next(e for e in route_turn(cfg, state, "implement").evaluations if e.worker_id == "neo_acc01")
        assert ev_ok.eligible is True, f"expected neo_acc01 eligible at {hours_left}h, used={expected_threshold - 0.5}"

        state.snapshots[scopes["gem"]] = QuotaSnapshot(
            scopes["gem"],
            "agy",
            "gemini",
            {"5h": WindowUsage("5h", 0.0, 50_000.0 + 5 * H), "7d": WindowUsage("7d", expected_threshold, 50_000.0 + hours_left * H)},
            True,
            31,
            49999.0,
            50_000.0,
        )
        ev_blk = next(e for e in route_turn(cfg, state, "implement").evaluations if e.worker_id == "neo_acc01")
        assert ev_blk.eligible is False and ev_blk.reason == ErrorCode.QUOTA_BLOCKED, (
            f"expected neo_acc01 blocked at {hours_left}h, used={expected_threshold}"
        )

    # Without resets_at, AGY-G falls back to static block_above_7d_pct = 90%.
    state.snapshots[scopes["gem"]] = QuotaSnapshot(
        scopes["gem"], "agy", "gemini", {"5h": WindowUsage("5h", 0.0), "7d": WindowUsage("7d", 89.0, None)}, True, 32, 49999.0, 50_000.0
    )
    assert next(e for e in route_turn(cfg, state, "implement").evaluations if e.worker_id == "neo_acc01").eligible is True
    state.snapshots[scopes["gem"]] = QuotaSnapshot(
        scopes["gem"], "agy", "gemini", {"5h": WindowUsage("5h", 0.0), "7d": WindowUsage("7d", 90.0, None)}, True, 33, 49999.0, 50_000.0
    )
    assert next(e for e in route_turn(cfg, state, "implement").evaluations if e.worker_id == "neo_acc01").reason == ErrorCode.QUOTA_BLOCKED

    # AGY-3P stays static 95% on 7d and 90% on 5h even near reset.
    state.snapshots[scopes["3p"]] = QuotaSnapshot(
        scopes["3p"], "agy", "3p", {"5h": WindowUsage("5h", 89.0, 50_000.0 + 1 * H), "7d": WindowUsage("7d", 94.0, 50_000.0 + 168 * H)}, True, 34, 49999.0, 50_000.0
    )
    assert next(e for e in route_turn(cfg, state, "implement").evaluations if e.worker_id == "agy_opus_acc01").eligible is True
    state.snapshots[scopes["3p"]] = QuotaSnapshot(
        scopes["3p"], "agy", "3p", {"5h": WindowUsage("5h", 90.0, 50_000.0 + 1 * H), "7d": WindowUsage("7d", 10.0, 50_000.0 + 168 * H)}, True, 35, 49999.0, 50_000.0
    )
    assert next(e for e in route_turn(cfg, state, "implement").evaluations if e.worker_id == "agy_opus_acc01").reason == ErrorCode.QUOTA_BLOCKED
    state.snapshots[scopes["3p"]] = QuotaSnapshot(
        scopes["3p"], "agy", "3p", {"5h": WindowUsage("5h", 0.0, 50_000.0 + 5 * H), "7d": WindowUsage("7d", 95.0, 50_000.0 + 168 * H)}, True, 36, 49999.0, 50_000.0
    )
    assert next(e for e in route_turn(cfg, state, "implement").evaluations if e.worker_id == "agy_opus_acc01").reason == ErrorCode.QUOTA_BLOCKED


def test_agy_gemini_dynamic_5h_reserve_10_pct_linear_decay() -> None:
    from agent_broker.router import resolve_dynamic_reserve_5h_pct

    cfg, state, scopes = _base_state(now=60_000.0)
    H = 3600.0
    agy_acct = cfg.accounts["agy_acc01"]

    assert resolve_dynamic_reserve_5h_pct(agy_acct, "gemini", cfg.workers["neo_acc01"]) == 10.0
    assert resolve_dynamic_reserve_5h_pct(agy_acct, "3p", cfg.workers["agy_opus_acc01"]) is None

    # Linear decay over 5h: reserve_5h = min(10%, 2% * hours_left) -> threshold = 100% - reserve_5h.
    for hours_left, expected_threshold in (
        (5.0, 90.0),
        (4.0, 92.0),
        (2.5, 95.0),
        (1.0, 98.0),
        (0.5, 99.0),
    ):
        state.snapshots[scopes["gem"]] = QuotaSnapshot(
            scopes["gem"],
            "agy",
            "gemini",
            {"5h": WindowUsage("5h", expected_threshold - 0.5, 60_000.0 + hours_left * H), "7d": WindowUsage("7d", 10.0, 60_000.0 + 100 * H)},
            True,
            40,
            59999.0,
            60_000.0,
        )
        ev_ok = next(e for e in route_turn(cfg, state, "implement").evaluations if e.worker_id == "neo_acc01")
        assert ev_ok.eligible is True, f"expected neo_acc01 5h eligible at {hours_left}h, used={expected_threshold - 0.5}"

        state.snapshots[scopes["gem"]] = QuotaSnapshot(
            scopes["gem"],
            "agy",
            "gemini",
            {"5h": WindowUsage("5h", expected_threshold, 60_000.0 + hours_left * H), "7d": WindowUsage("7d", 10.0, 60_000.0 + 100 * H)},
            True,
            41,
            59999.0,
            60_000.0,
        )
        ev_blk = next(e for e in route_turn(cfg, state, "implement").evaluations if e.worker_id == "neo_acc01")
        assert ev_blk.eligible is False and ev_blk.reason == ErrorCode.QUOTA_BLOCKED, (
            f"expected neo_acc01 5h blocked at {hours_left}h, used={expected_threshold}"
        )

    # Missing resets_at falls back to static block_above_5h_pct = 90%.
    state.snapshots[scopes["gem"]] = QuotaSnapshot(
        scopes["gem"], "agy", "gemini", {"5h": WindowUsage("5h", 89.0, None), "7d": WindowUsage("7d", 10.0, 60_000.0 + 100 * H)}, True, 42, 59999.0, 60_000.0
    )
    assert next(e for e in route_turn(cfg, state, "implement").evaluations if e.worker_id == "neo_acc01").eligible is True
    state.snapshots[scopes["gem"]] = QuotaSnapshot(
        scopes["gem"], "agy", "gemini", {"5h": WindowUsage("5h", 90.0, None), "7d": WindowUsage("7d", 10.0, 60_000.0 + 100 * H)}, True, 43, 59999.0, 60_000.0
    )
    assert next(e for e in route_turn(cfg, state, "implement").evaluations if e.worker_id == "neo_acc01").reason == ErrorCode.QUOTA_BLOCKED


def test_inflight_quota_hold_blocks_excess_parallel_near_threshold() -> None:
    from agent_broker.router import resolve_inflight_hold_pcts

    cfg, state, scopes = _base_state(now=70_000.0)
    H = 3600.0

    # Verify built-in empirical per-bucket inflight holds (calibrated from Q5 live data).
    assert resolve_inflight_hold_pcts(cfg.accounts["agy_acc01"], "gemini", cfg.workers["neo_acc01"]) == (1.0, 0.5)
    assert resolve_inflight_hold_pcts(cfg.accounts["agy_acc01"], "3p", cfg.workers["agy_opus_acc01"]) == (10.0, 15.0)
    assert resolve_inflight_hold_pcts(cfg.accounts["claude_acc01"], "default", cfg.workers["opus_acc01"]) == (0.0, 0.3)
    assert resolve_inflight_hold_pcts(cfg.accounts["codex_acc01"], "default", cfg.workers["codex_acc01"]) == (10.0, 1.5)

    # 1. Codex near 5h=100% (used=80%, hold=10%): inflight=0 (80%) ok, inflight=1 (90%) ok, inflight=2 (100%) blocked -> review falls back!
    state.snapshots[scopes["cx"]] = QuotaSnapshot(
        scopes["cx"], "codex", "default",
        {"5h": WindowUsage("5h", 80.0, 70_000.0 + 2 * H), "7d": WindowUsage("7d", 50.0, 70_000.0 + 100 * H)},
        True, 50, 69999.0, 70_000.0,
    )
    for inflight_n, expect_codex in ((0, True), (1, True), (2, False)):
        state.scope_inflight[scopes["cx"]] = inflight_n
        dec = route_turn(cfg, state, "review")
        cx_ev = next(e for e in dec.evaluations if e.worker_id == "codex_acc01")
        assert cx_ev.eligible is expect_codex
        if expect_codex:
            assert dec.selected_worker_id == "codex_acc01"
        else:
            assert cx_ev.reason == ErrorCode.QUOTA_BLOCKED
            assert "projected 100.0%" in cx_ev.detail
            assert dec.selected_worker_id != "codex_acc01"  # deflected to fallback tier
    state.scope_inflight[scopes["cx"]] = 0

    # 2. AGY-3P near 7d=95% (used=75%, hold=15%): inflight=0 (75%) ok, inflight=1 (90%) ok, inflight=2 (105%) blocked!
    state.snapshots[scopes["3p"]] = QuotaSnapshot(
        scopes["3p"], "agy", "3p",
        {"5h": WindowUsage("5h", 10.0, 70_000.0 + 3 * H), "7d": WindowUsage("7d", 75.0, 70_000.0 + 100 * H)},
        True, 51, 69999.0, 70_000.0,
    )
    for inflight_n, expect_ok in ((0, True), (1, True), (2, False)):
        state.scope_inflight[scopes["3p"]] = inflight_n
        ev = next(e for e in route_turn(cfg, state, "implement").evaluations if e.worker_id == "agy_opus_acc01")
        assert ev.eligible is expect_ok
    state.scope_inflight[scopes["3p"]] = 0

    # 3. AGY-G near 5h=90% (5h left -> threshold 90%, used=88%, hold=1%): inflight=0/1 ok, inflight=2 (90%) blocked!
    state.snapshots[scopes["gem"]] = QuotaSnapshot(
        scopes["gem"], "agy", "gemini",
        {"5h": WindowUsage("5h", 88.0, 70_000.0 + 5 * H), "7d": WindowUsage("7d", 20.0, 70_000.0 + 100 * H)},
        True, 52, 69999.0, 70_000.0,
    )
    for inflight_n, expect_ok in ((0, True), (1, True), (2, False)):
        state.scope_inflight[scopes["gem"]] = inflight_n
        ev = next(e for e in route_turn(cfg, state, "implement").evaluations if e.worker_id == "neo_acc01")
        assert ev.eligible is expect_ok
    state.scope_inflight[scopes["gem"]] = 0

    # 4. Explicit inflight_hold_*_pct: 0 disables hold cleanly.
    d = yaml.safe_load(DEFAULT_CONFIG_YAML)
    d["accounts"]["codex_acc01"]["quota_overrides"]["default"]["inflight_hold_5h_pct"] = 0
    cfg_off = parse_and_validate_config(yaml.safe_dump(d))
    state.scope_inflight[scopes["cx"]] = 10
    ev_off = next(e for e in route_turn(cfg_off, state, "review").evaluations if e.worker_id == "codex_acc01")
    assert ev_off.eligible is True


def test_db_claim_attempt_enforces_inflight_quota_hold_across_concurrent_claims(tmp_path: Path) -> None:
    from agent_broker.models import AttemptStatus

    db = BrokerDB(tmp_path / "state.db")
    cfg = db.publish_config_text(DEFAULT_CONFIG_YAML)
    now = 80_000.0
    H = 3600.0

    # Seed real cloud snapshots in SQLite:
    # - Codex: 5h=80% (threshold 100%, hold 10% -> allows 2 concurrent, 3rd deflected)
    # - AGY-G: 5h=88% with 5h left (threshold 90%, hold 1% -> allows 2 concurrent, 3rd blocked)
    # - AGY-3P & Claude: already exhausted on 7d
    for aid, subj, snaps in (
        (
            "codex_acc01",
            "codex-sub",
            [
                QuotaSnapshot(
                    "", "codex", "default",
                    {"5h": WindowUsage("5h", 80.0, now + 2 * H), "7d": WindowUsage("7d", 40.0, now + 100 * H)},
                    True, 1, now - 1, now,
                )
            ],
        ),
        (
            "agy_acc01",
            "agy-sub",
            [
                QuotaSnapshot(
                    "", "agy", "gemini",
                    {"5h": WindowUsage("5h", 88.0, now + 5 * H + 60), "7d": WindowUsage("7d", 20.0, now + 100 * H)},
                    True, 1, now - 1, now,
                ),
                QuotaSnapshot(
                    "", "agy", "3p",
                    {"5h": WindowUsage("5h", 0.0, now + 5 * H), "7d": WindowUsage("7d", 99.0, now + 100 * H)},
                    True, 1, now - 1, now,
                ),
            ],
        ),
        (
            "claude_acc01",
            "claude-sub",
            [
                QuotaSnapshot(
                    "", "claude", "default",
                    {"7d": WindowUsage("7d", 99.0, now + 100 * H)},
                    True, 1, now - 1, now,
                )
            ],
        ),
    ):
        seq = db.acquire_probe_lease(aid, 10.0, now=now)
        assert seq is not None
        db.commit_probe_snapshot(cfg, aid, subj, f"fp-{aid}", seq, now - 1, snaps, now=now)

    def _new_review_and_claim(idx: int):
        tid, _ = db.create_task(
            role="review",
            mode="read_only",
            prompt=f"review #{idx}",
            repo_root="/tmp",
            workdir="/tmp",
            target_branch="main",
            base_oid="0" * 40,
            now=now + idx,
        )
        return tid, db.claim_attempt(cfg, tid, 1, 1000 + idx, f"t{idx}", now=now + idx)

    # Claims 1 & 2 -> codex_acc01 (94% + 0*3% = 94%, 94% + 1*3% = 97%)
    _, c1 = _new_review_and_claim(1)
    assert c1.claimed and c1.decision.selected_worker_id == "codex_acc01" and c1.attempt_id
    db.cas_start_running(c1.attempt_id, 2001, "s1", 900, now=now + 1)

    _, c2 = _new_review_and_claim(2)
    assert c2.claimed and c2.decision.selected_worker_id == "codex_acc01" and c2.attempt_id
    db.cas_start_running(c2.attempt_id, 2002, "s2", 900, now=now + 2)

    # Claims 3 & 4 -> Codex now 94% + 2*3% = 100% (blocked!) -> deflected to fallback neo_acc01 (86% -> 88%)
    _, c3 = _new_review_and_claim(3)
    assert c3.claimed and c3.decision.selected_worker_id == "neo_acc01" and c3.attempt_id
    db.cas_start_running(c3.attempt_id, 2003, "s3", 900, now=now + 3)

    _, c4 = _new_review_and_claim(4)
    assert c4.claimed and c4.decision.selected_worker_id == "neo_acc01" and c4.attempt_id
    db.cas_start_running(c4.attempt_id, 2004, "s4", 900, now=now + 4)

    # Claim 5 -> BOTH Codex (2 inflight -> 100%) and AGY-G (2 inflight -> 90%) are at hold limit -> QUOTA_BLOCKED!
    _, c5 = _new_review_and_claim(5)
    assert not c5.claimed
    assert c5.error_code == ErrorCode.QUOTA_BLOCKED

    # Completing 1 Codex attempt drops Codex inflight from 2 -> 1 -> Claim 6 succeeds on codex_acc01 again!
    db.cas_complete_attempt(
        c1.attempt_id, status=AttemptStatus.COMPLETED, summary={"ok": True}, session_id="s1", now=now + 6
    )
    _, c6 = _new_review_and_claim(6)
    assert c6.claimed and c6.decision.selected_worker_id == "codex_acc01"

# ---------------------------------------------------------------------------
# plan-scaled inflight_hold (subscriptions.yaml capacity scaling)
# ---------------------------------------------------------------------------


def _sub_entry(account_id: str, *, monthly: float | None = None, capacity_scale: float | None = None) -> Subscription:
    return Subscription(
        account_id=account_id,
        plan=None,
        monthly_cost_usd=monthly,
        currency="USD",
        effective_from=None,
        effective_to=None,
        window_type="unknown",
        notes=None,
        changes=(),
        capacity_scale=capacity_scale,
    )


def _subs_map(*entries: Subscription) -> Subscriptions:
    return Subscriptions(accounts=MappingProxyType({e.account_id: e for e in entries}), loaded=True)


def test_inflight_hold_auto_scales_with_plan_capacity() -> None:
    cfg, _state, _scopes = _base_state()

    # subs=None must keep today's behaviour exactly (never reads $HOME in pure unit tests)
    assert resolve_inflight_hold_pcts(cfg.accounts["codex_acc01"], "default", cfg.workers["codex_acc01"]) == (10.0, 1.5)

    # Codex $20 -> $200 == 10x capacity => 10% -> 1.0%, 1.5% -> 0.15%
    up = _subs_map(_sub_entry("codex_acc01", monthly=200.0))
    assert resolve_inflight_hold_pcts(cfg.accounts["codex_acc01"], "default", cfg.workers["codex_acc01"], subs=up) == (1.0, 0.15)

    # Claude Max 20x -> 5x (non-linear): explicit capacity_scale 0.25 => 0.0 stays 0.0, 0.3 * 4 = 1.2
    down = _subs_map(_sub_entry("claude_acc01", monthly=200.0, capacity_scale=0.25))
    assert resolve_inflight_hold_pcts(cfg.accounts["claude_acc01"], "default", cfg.workers["opus_acc01"], subs=down) == (0.0, 1.2)

    # clamps: tiny -> 0.05 floor, huge -> 50.0 ceiling
    tiny = _subs_map(_sub_entry("agy_acc01", capacity_scale=1000.0))
    assert resolve_inflight_hold_pcts(cfg.accounts["agy_acc01"], "gemini", cfg.workers["neo_acc01"], subs=tiny) == (0.05, 0.05)
    huge = _subs_map(_sub_entry("agy_acc01", capacity_scale=0.001))
    assert resolve_inflight_hold_pcts(cfg.accounts["agy_acc01"], "3p", cfg.workers["agy_opus_acc01"], subs=huge) == (50.0, 50.0)


def test_config_explicit_inflight_hold_override_survives_rebuild_branches() -> None:
    d = yaml.safe_load(DEFAULT_CONFIG_YAML)
    # claude_acc01 is planner-shared -> hits the planner-shared QuotaOverride rebuild branch
    d["accounts"]["claude_acc01"]["quota_overrides"]["default"]["inflight_hold_7d_pct"] = 2.0
    # agy_acc01:gemini -> hits the max_reserve_5h_pct rebuild branch
    d["accounts"]["agy_acc01"]["quota_overrides"]["gemini"]["inflight_hold_7d_pct"] = 2.0
    cfg = parse_and_validate_config(yaml.safe_dump(d))

    ov_cl = cfg.accounts["claude_acc01"].quota_overrides["default"]
    assert ov_cl.inflight_hold_7d_explicit is True
    assert ov_cl.inflight_hold_5h_explicit is False
    ov_ag = cfg.accounts["agy_acc01"].quota_overrides["gemini"]
    assert ov_ag.inflight_hold_7d_explicit is True
    assert ov_ag.inflight_hold_5h_explicit is False

    # a 10x capacity bump must NOT scale manually pinned values
    ten_x = _subs_map(_sub_entry("claude_acc01", capacity_scale=10.0), _sub_entry("agy_acc01", capacity_scale=10.0))
    assert resolve_inflight_hold_pcts(cfg.accounts["claude_acc01"], "default", cfg.workers["opus_acc01"], subs=ten_x) == (0.0, 2.0)
    assert resolve_inflight_hold_pcts(cfg.accounts["agy_acc01"], "gemini", cfg.workers["neo_acc01"], subs=ten_x) == (0.1, 2.0)


def test_fanout_and_429_retry_use_plan_scaled_holds(tmp_path: Path) -> None:
    cfg, state, scopes = _base_state(now=70_000.0)
    H = 3600.0
    # Codex 5h threshold is 100%: used 89% + 2 inflight * 10% hold = 109% (blocked), but 2 * 1.0% = 91% (ok).
    state.snapshots[scopes["cx"]] = QuotaSnapshot(
        scopes["cx"], "codex", "default",
        {"5h": WindowUsage("5h", 89.0, 70_000.0 + 2 * H), "7d": WindowUsage("7d", 50.0, 70_000.0 + 100 * H)},
        True, 50, 69999.0, 70_000.0,
    )
    state.scope_inflight[scopes["cx"]] = 2
    up = _subs_map(_sub_entry("codex_acc01", monthly=200.0))

    # engine_status / _evaluate_worker_base path
    shared, unresolved = aggregate_planner_shared_scopes(cfg, state)
    assert _evaluate_worker_base(cfg, state, "codex_acc01", "review", shared, unresolved).eligible is False
    assert _evaluate_worker_base(cfg, state, "codex_acc01", "review", shared, unresolved, subs=up).eligible is True

    # dual-review fanout=2 path
    f0 = route_turn_fanout(cfg, state, "review", fanout=2)
    assert "codex_acc01" not in f0.selected_worker_ids
    assert next(e for e in f0.evaluations if e.worker_id == "codex_acc01").eligible is False
    f1 = route_turn_fanout(cfg, state, "review", fanout=2, subs=up)
    assert "codex_acc01" in f1.selected_worker_ids
    assert next(e for e in f1.evaluations if e.worker_id == "codex_acc01").eligible is True

    # 429 retry path (db.cas_handle_429) must scale identically
    def _seed(name: str):
        db = BrokerDB(tmp_path / f"{name}.db")
        c = db.publish_config_text(DEFAULT_CONFIG_YAML)
        now = 90_000.0
        for aid, subj, snaps in (
            (
                "codex_acc01",
                "codex-sub",
                [
                    QuotaSnapshot(
                        "", "codex", "default",
                        {"5h": WindowUsage("5h", 89.0, now + 2 * H), "7d": WindowUsage("7d", 40.0, now + 100 * H)},
                        True, 1, now - 1, now,
                    )
                ],
            ),
            (
                "agy_acc01",
                "agy-sub",
                [
                    QuotaSnapshot(
                        "", "agy", "gemini",
                        {"5h": WindowUsage("5h", 1.0, now + 5 * H), "7d": WindowUsage("7d", 99.0, now + 100 * H)},
                        True, 1, now - 1, now,
                    ),
                    QuotaSnapshot(
                        "", "agy", "3p",
                        {"5h": WindowUsage("5h", 1.0, now + 5 * H), "7d": WindowUsage("7d", 99.0, now + 100 * H)},
                        True, 1, now - 1, now,
                    ),
                ],
            ),
            (
                "claude_acc01",
                "claude-sub",
                [
                    QuotaSnapshot(
                        "", "claude", "default",
                        {"5h": WindowUsage("5h", 10.0, now + 5 * H), "7d": WindowUsage("7d", 30.0, now + 100 * H)},
                        True, 1, now - 1, now,
                    )
                ],
            ),
        ):
            seq = db.acquire_probe_lease(aid, 10.0, now=now)
            assert seq is not None
            db.commit_probe_snapshot(c, aid, subj, f"fp-{aid}", seq, now - 1, snaps, now=now)

        def _claim(role: str, idx: int):
            tid, _ = db.create_task(
                role=role,
                mode="read_only" if role == "review" else "write",
                prompt=f"{role} #{idx}",
                repo_root="/tmp",
                workdir="/tmp",
                target_branch="main",
                base_oid="0" * 40,
                now=now + idx,
            )
            cl = db.claim_attempt(c, tid, 1, 1000 + idx, f"t{idx}", now=now + idx)
            assert cl.claimed and cl.attempt_id is not None, (role, idx, cl.error_code)
            db.cas_start_running(cl.attempt_id, 2000 + idx, f"s{idx}", 900, now=now + idx)
            return cl

        # 2 running Codex review attempts -> codex inflight = 2
        c1 = _claim("review", 1)
        c2 = _claim("review", 2)
        assert (c1.decision.selected_worker_id, c2.decision.selected_worker_id) == ("codex_acc01", "codex_acc01")
        # the attempt that will hit 429 lands on Claude (Codex already at the unscaled hold limit)
        c3 = _claim("implement", 3)
        assert c3.decision.selected_worker_id == "opus_acc01"
        return db, c, c3.attempt_id, now

    db_a, cfg_a, att_a, now_a = _seed("unscaled")
    won_a, retry_a = db_a.cas_handle_429(
        cfg_a, att_a, cooldown_until=now_a + 1800,
        clean_baseline_for_retry=True, runner_pid=100, runner_start_time="t0", now=now_a + 10,
    )
    assert won_a is True
    assert retry_a is None  # unscaled 10% hold still blocks the Codex retry

    db_b, cfg_b, att_b, now_b = _seed("scaled")
    won_b, retry_b = db_b.cas_handle_429(
        cfg_b, att_b, cooldown_until=now_b + 1800,
        clean_baseline_for_retry=True, runner_pid=100, runner_start_time="t0", now=now_b + 10, subs=up,
    )
    assert won_b is True
    assert retry_b is not None  # scaled 1.0% hold lets the retry through
    with db_b.readonly() as conn:
        row = conn.execute(
            "SELECT worker_id FROM attempts WHERE attempt_id = ?", (retry_b,)
        ).fetchone()
    assert row["worker_id"] == "codex_acc01"
