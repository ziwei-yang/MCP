"""T5 — early quota reset detection (plan §2.5). Pure function over quota_history rows."""

from __future__ import annotations

from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any

from agent_broker.analytics import detect_early_resets
from agent_broker.subscriptions import PlanChange, Subscription, Subscriptions

T0 = 1_796_800_000.0
H = 3600.0
D = 86400.0
SCOPE = "claude:h1:default"
ACCT = "claude_acc01"


def _sub(account_id: str = ACCT, window_type: str = "weekly", changes: tuple[float, ...] = ()) -> Subscription:
    return Subscription(
        account_id=account_id,
        plan="Max",
        monthly_cost_usd=200.0,
        currency="USD",
        effective_from=None,
        effective_to=None,
        window_type=window_type,
        notes=None,
        changes=tuple(PlanChange(date=d, kind="upgrade") for d in changes),
    )


def _subs(*subs: Subscription) -> Subscriptions:
    return Subscriptions(accounts=MappingProxyType({s.account_id: s for s in subs}), loaded=True)


def _row(obs: float, used: float | None, resets: float | None, scope: str = SCOPE, **extra: Any) -> dict[str, Any]:
    return {"quota_scope_id": scope, "observed_at": obs, "used_7d": used, "resets_7d": resets, **extra}


def _detect(rows: list[dict[str, Any]], subs: Subscriptions | None = None, **kw: Any) -> dict[str, Any]:
    return detect_early_resets(rows, _subs(_sub()) if subs is None else subs, scope_accounts={SCOPE: ACCT}, **kw)


R = T0 + 3 * D  # original weekly reset point


def test_early_clear_with_reanchored_reset_is_confirmed_after_second_sample() -> None:
    new_reset = T0 + H + 7 * D  # re-anchored to now + 7d -> reset_shift > 0
    out = _detect([_row(T0, 60.0, R), _row(T0 + H, 0.0, new_reset), _row(T0 + 2 * H, 1.0, new_reset)])
    assert out["grayed_scopes"] == {}
    (ev,) = out["events"]
    assert ev["kind"] == "early_clear"
    assert ev["status"] == "confirmed"
    assert ev["confirmed_samples"] >= 2
    assert ev["reset_shift"] > 0
    assert ev["drop"] == 60.0
    assert ev["gifted_pct"] == 60.0
    assert ev["counts_for_generosity"] is True
    assert ev["scope"] == SCOPE and ev["account_id"] == ACCT


def test_early_clear_with_earlier_reanchored_reset_also_counts() -> None:
    earlier = R - 2 * D  # new reset set earlier than before, still not the scheduled point
    out = _detect([_row(T0, 40.0, R), _row(T0 + H, 0.0, earlier), _row(T0 + 2 * H, 0.0, earlier)])
    (ev,) = out["events"]
    assert ev["kind"] == "early_clear" and ev["reset_shift"] < 0 and ev["status"] == "confirmed"


def test_partial_refill_when_reset_unchanged() -> None:
    out = _detect([_row(T0, 50.0, R), _row(T0 + H, 30.0, R), _row(T0 + 2 * H, 31.0, R)])
    (ev,) = out["events"]
    assert ev["kind"] == "partial_refill"
    assert ev["status"] == "confirmed"
    assert ev["gifted_pct"] == 20.0
    assert ev["counts_for_generosity"] is True


def test_single_sample_jitter_is_rejected_and_not_counted() -> None:
    out = _detect([_row(T0, 50.0, R), _row(T0 + H, 30.0, R), _row(T0 + 2 * H, 50.0, R)])
    (ev,) = out["events"]
    assert ev["kind"] == "partial_refill"
    assert ev["status"] == "rejected"
    assert ev["counts_for_generosity"] is False


def test_no_followup_sample_is_pending_and_not_counted() -> None:
    out = _detect([_row(T0, 50.0, R), _row(T0 + H, 30.0, R)])
    (ev,) = out["events"]
    assert ev["status"] == "pending"
    assert ev["confirmed_samples"] == 1
    assert ev["counts_for_generosity"] is False


def test_confirmation_threshold_boundary() -> None:
    ok = _detect([_row(T0, 50.0, R), _row(T0 + H, 30.0, R), _row(T0 + 2 * H, 45.0, R)])
    assert ok["events"][0]["status"] == "confirmed"  # 45 <= 50 - 5
    bad = _detect([_row(T0, 50.0, R), _row(T0 + H, 30.0, R), _row(T0 + 2 * H, 45.1, R)])
    assert bad["events"][0]["status"] == "rejected"


def test_normal_reset_at_scheduled_time_not_counted() -> None:
    new_reset = R + 7 * D
    out = _detect([_row(R - 100, 90.0, R), _row(R + 60, 0.0, new_reset), _row(R + 120, 0.5, new_reset)])
    (ev,) = out["events"]
    assert ev["kind"] == "normal_reset"
    assert ev["counts_for_generosity"] is False
    assert ev["gifted_pct"] == 0.0


def test_is_early_boundary_is_strict_300_seconds() -> None:
    new_reset = R + 7 * D
    at_edge = _detect([_row(R - 400, 80.0, R), _row(R - 300, 0.0, new_reset), _row(R - 200, 0.0, new_reset)])
    assert at_edge["events"][0]["kind"] == "normal_reset"
    early = _detect([_row(R - 400, 80.0, R), _row(R - 301, 0.0, new_reset), _row(R - 200, 0.0, new_reset)])
    assert early["events"][0]["kind"] == "early_clear"


def test_reset_shift_300_boundary_splits_clear_and_refill() -> None:
    clear = _detect([_row(T0, 50.0, R), _row(T0 + H, 10.0, R + 300), _row(T0 + 2 * H, 10.0, R + 300)])
    assert clear["events"][0]["kind"] == "early_clear"
    refill = _detect([_row(T0, 50.0, R), _row(T0 + H, 10.0, R + 299), _row(T0 + 2 * H, 10.0, R + 299)])
    assert refill["events"][0]["kind"] == "partial_refill"


def test_small_drop_below_five_is_ignored() -> None:
    out = _detect([_row(T0, 50.0, R), _row(T0 + H, 45.1, R), _row(T0 + 2 * H, 45.1, R)])
    assert out["events"] == []
    out5 = _detect([_row(T0, 50.0, R), _row(T0 + H, 45.0, R), _row(T0 + 2 * H, 45.0, R)])
    assert len(out5["events"]) == 1


def test_plan_change_within_one_day_is_excluded_from_generosity() -> None:
    b_obs = T0 + H
    for offset in (-D + 60, 0.0, D - 60):
        subs = _subs(_sub(changes=(b_obs + offset,)))
        out = _detect([_row(T0, 60.0, R), _row(b_obs, 0.0, b_obs + 7 * D), _row(T0 + 2 * H, 0.0, b_obs + 7 * D)], subs)
        (ev,) = out["events"]
        assert ev["kind"] == "plan_change", offset
        assert ev["status"] == "confirmed"
        assert ev["counts_for_generosity"] is False
        assert ev["gifted_pct"] == 0.0


def test_plan_change_outside_one_day_does_not_mask_early_clear() -> None:
    b_obs = T0 + H
    subs = _subs(_sub(changes=(b_obs + 2 * D,)))
    out = _detect([_row(T0, 60.0, R), _row(b_obs, 0.0, b_obs + 7 * D), _row(T0 + 2 * H, 0.0, b_obs + 7 * D)], subs)
    assert out["events"][0]["kind"] == "early_clear"


def test_plan_change_date_from_yaml_calendar_day() -> None:
    # 2026-12-01 00:00 UTC as parsed by subscriptions._parse_date; b observed later that day.
    day = datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp()
    subs = _subs(_sub(changes=(day,)))
    b_obs = day + 20 * H
    out = _detect([_row(b_obs - H, 70.0, b_obs + 2 * D), _row(b_obs, 5.0, b_obs + 7 * D), _row(b_obs + H, 5.0, b_obs + 7 * D)], subs)
    assert out["events"][0]["kind"] == "plan_change"


def test_rolling_5h_mapped_and_unknown_window_types_are_grayed() -> None:
    rows = [_row(T0, 50.0, R), _row(T0 + H, 10.0, R), _row(T0 + 2 * H, 10.0, R)]
    for wt in ("rolling_5h_mapped", "unknown"):
        out = _detect(rows, _subs(_sub(window_type=wt)))
        assert out["events"] == []
        assert out["grayed_scopes"] == {SCOPE: wt}


def test_scope_without_subscription_or_account_is_grayed_unknown() -> None:
    rows = [_row(T0, 50.0, R), _row(T0 + H, 10.0, R), _row(T0 + 2 * H, 10.0, R)]
    out = detect_early_resets(rows, None)
    assert out["events"] == [] and out["grayed_scopes"] == {SCOPE: "unknown"}
    out2 = detect_early_resets(rows, _subs(_sub(account_id="other")), scope_accounts={SCOPE: ACCT})
    assert out2["events"] == [] and out2["grayed_scopes"] == {SCOPE: "unknown"}


def test_account_can_come_from_row_and_rows_are_sorted_and_none_skipped() -> None:
    rows = [
        _row(T0 + 2 * H, 31.0, R, account_id=ACCT),
        _row(T0 + 0.5 * H, None, R, account_id=ACCT),
        _row(T0 + H, 30.0, R, account_id=ACCT),
        _row(T0, 50.0, R, account_id=ACCT),
    ]
    out = detect_early_resets(rows, _subs(_sub()))
    (ev,) = out["events"]
    assert ev["kind"] == "partial_refill" and ev["status"] == "confirmed"
    assert ev["prev_observed_at"] == T0 and ev["observed_at"] == T0 + H


def test_missing_resets_never_counts_as_generosity() -> None:
    out = _detect([_row(T0, 50.0, None), _row(T0 + H, 10.0, None), _row(T0 + 2 * H, 10.0, None)])
    (ev,) = out["events"]
    assert ev["counts_for_generosity"] is False


def test_multiple_scopes_independent() -> None:
    other = "codex:h2:default"
    subs = _subs(_sub(), _sub(account_id="codex_acc01"))
    rows = [
        _row(T0, 50.0, R),
        _row(T0, 80.0, R, scope=other),
        _row(T0 + H, 30.0, R),
        _row(T0 + H, 79.0, R, scope=other),
        _row(T0 + 2 * H, 30.0, R),
        _row(T0 + 2 * H, 78.0, R, scope=other),
    ]
    out = detect_early_resets(rows, subs, scope_accounts={SCOPE: ACCT, other: "codex_acc01"})
    assert [e["scope"] for e in out["events"]] == [SCOPE]
