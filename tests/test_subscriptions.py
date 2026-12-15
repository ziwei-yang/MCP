"""T3: ``subscriptions.yaml`` sidecar loader + reference price table (plan §2.1 / §6 T3)."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path

import pytest

from types import MappingProxyType

from agent_broker import subscriptions as subs_mod
from agent_broker.subscriptions import (
    DEFAULT_PLAN_BASELINE_USD,
    DEFAULT_PRICE_REFERENCE,
    DEFAULT_SUBSCRIPTIONS_PATH,
    DEFAULT_THRESHOLDS,
    WINDOW_TYPES,
    Subscription,
    Subscriptions,
    SubscriptionsValidationError,
    load_subscriptions,
    load_subscriptions_best_effort,
    plan_capacity_scale,
    price_for,
    scale_inflight_hold_pct,
)


def _write(tmp_path: Path, text: str, *, mode: int = 0o600) -> Path:
    p = tmp_path / "subscriptions.yaml"
    p.write_text(text, encoding="utf-8")
    os.chmod(p, mode)
    return p


def _utc(y: int, m: int, d: int) -> float:
    return datetime(y, m, d, tzinfo=timezone.utc).timestamp()


FULL_YAML = """
schema_version: 1
accounts:
  claude_acc01:
    plan: "Claude Max 20x"
    monthly_cost_usd: 200.0
    currency: "USD"
    effective_from: "2026-10-01"
    effective_to: null
    window_type: "weekly"
    notes: "7d window"
    changes:
      - date: "2026-11-15"
        kind: "upgrade"
        from_plan: "Claude Max 5x"
        to_plan: "Claude Max 20x"
  minimax_acc01:
    plan: "MiniMax Coding Plan"
    monthly_cost_usd: 60
    window_type: "rolling_5h_mapped"
milestones:
  - date: 2026-12-01
    label: "thin context rules v2"
price_overrides:
  claude-opus-5-5: {input: 10.0, cache_read: 1.0, cache_write: 12.5, output: 50.0}
  my-custom-model: {input: 0.5, cache_read: 0.05, cache_write: 0.6, output: 2.0}
thresholds:
  min_sample_n: 7
  cost_per_1pct_ref: 1.25
"""


# ---------------------------------------------------------------------------
# defaults / missing file
# ---------------------------------------------------------------------------


def test_default_path_is_sidecar_not_config_yaml() -> None:
    assert DEFAULT_SUBSCRIPTIONS_PATH.name == "subscriptions.yaml"
    assert DEFAULT_SUBSCRIPTIONS_PATH.parent.name == "agent-broker"
    assert ".config" in DEFAULT_SUBSCRIPTIONS_PATH.parts


def test_missing_file_returns_defaults_and_warning_never_raises(tmp_path: Path) -> None:
    missing = tmp_path / "nope" / "subscriptions.yaml"
    subs, warnings = load_subscriptions(missing)
    assert isinstance(subs, Subscriptions)
    assert subs.loaded is False
    assert dict(subs.accounts) == {}
    assert subs.milestones == ()
    assert dict(subs.price_overrides) == {}
    assert dict(subs.thresholds) == dict(DEFAULT_THRESHOLDS)
    assert len(warnings) == 1
    assert warnings[0].startswith("file_missing:")
    assert all(isinstance(w, str) for w in warnings)


def test_empty_file_returns_defaults_with_warning(tmp_path: Path) -> None:
    subs, warnings = load_subscriptions(_write(tmp_path, ""))
    assert dict(subs.accounts) == {}
    assert any(w.startswith("empty_file:") for w in warnings)


def test_insecure_permissions_warn_only(tmp_path: Path) -> None:
    subs, warnings = load_subscriptions(_write(tmp_path, FULL_YAML, mode=0o644))
    assert subs.loaded is True
    assert any(w.startswith("insecure_permissions:") for w in warnings)


# ---------------------------------------------------------------------------
# full parse
# ---------------------------------------------------------------------------


def test_full_parse(tmp_path: Path) -> None:
    subs, warnings = load_subscriptions(_write(tmp_path, FULL_YAML))
    assert warnings == []
    assert subs.loaded is True
    assert subs.schema_version == 1
    claude = subs.accounts["claude_acc01"]
    assert claude.account_id == "claude_acc01"
    assert claude.plan == "Claude Max 20x"
    assert claude.monthly_cost_usd == 200.0
    assert claude.currency == "USD"
    assert claude.effective_from == _utc(2026, 10, 1)
    assert claude.effective_to is None
    assert claude.window_type == "weekly"
    assert claude.field_missing == ()
    assert len(claude.changes) == 1
    ch = claude.changes[0]
    assert ch.date == _utc(2026, 11, 15)
    assert (ch.kind, ch.from_plan, ch.to_plan) == ("upgrade", "Claude Max 5x", "Claude Max 20x")

    mm = subs.accounts["minimax_acc01"]
    assert mm.window_type == "rolling_5h_mapped"
    assert mm.monthly_cost_usd == 60.0
    assert mm.currency == "USD"
    assert mm.changes == ()

    # YAML native (unquoted) dates are accepted too
    assert len(subs.milestones) == 1
    assert subs.milestones[0].date == _utc(2026, 12, 1)
    assert subs.milestones[0].label == "thin context rules v2"

    assert subs.thresholds["min_sample_n"] == 7
    assert subs.thresholds["cost_per_1pct_ref"] == 1.25
    # non-overridden thresholds keep defaults
    for k, v in DEFAULT_THRESHOLDS.items():
        if k not in ("min_sample_n", "cost_per_1pct_ref"):
            assert subs.thresholds[k] == v


def test_window_type_defaults_to_unknown(tmp_path: Path) -> None:
    subs, _ = load_subscriptions(_write(tmp_path, "accounts:\n  a1:\n    plan: x\n"))
    assert subs.accounts["a1"].window_type == "unknown"
    assert set(WINDOW_TYPES) == {"weekly", "rolling_5h_mapped", "unknown"}


def test_plan_sample_price_reference_alias_accepted(tmp_path: Path) -> None:
    subs, _ = load_subscriptions(
        _write(tmp_path, "price_reference:\n  MiniMax-M4: {input: 0.9, cache_read: 0.09, cache_write: 1.1, output: 3.3}\n")
    )
    assert price_for("MiniMax-M4", subs) == {"input": 0.9, "cache_read": 0.09, "cache_write": 1.1, "output": 3.3}


def test_price_overrides_and_price_reference_together_rejected(tmp_path: Path) -> None:
    text = (
        "price_overrides:\n  a: {input: 1, cache_read: 1, cache_write: 1, output: 1}\n"
        "price_reference:\n  b: {input: 1, cache_read: 1, cache_write: 1, output: 1}\n"
    )
    with pytest.raises(SubscriptionsValidationError):
        load_subscriptions(_write(tmp_path, text))


# ---------------------------------------------------------------------------
# strict validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "bogus_top: 1\n",
        "accounts:\n  a1:\n    plan: x\n    secret_field: y\n",
        "accounts:\n  a1:\n    changes:\n      - date: '2026-01-01'\n        kind: upgrade\n        surprise: 1\n",
        "milestones:\n  - date: '2026-01-01'\n    label: x\n    extra: 1\n",
        "price_overrides:\n  m: {input: 1, cache_read: 1, cache_write: 1, output: 1, discount: 0.5}\n",
        "thresholds:\n  not_a_threshold: 3\n",
    ],
)
def test_unknown_keys_rejected(tmp_path: Path, text: str) -> None:
    with pytest.raises(SubscriptionsValidationError, match="[Uu]nknown"):
        load_subscriptions(_write(tmp_path, text))


def test_window_type_enum_rejected(tmp_path: Path) -> None:
    with pytest.raises(SubscriptionsValidationError, match="window_type"):
        load_subscriptions(_write(tmp_path, "accounts:\n  a1:\n    window_type: monthly\n"))


def test_change_kind_enum_rejected(tmp_path: Path) -> None:
    with pytest.raises(SubscriptionsValidationError, match="kind"):
        load_subscriptions(
            _write(tmp_path, "accounts:\n  a1:\n    changes:\n      - date: '2026-01-01'\n        kind: sideways\n")
        )


@pytest.mark.parametrize(
    "text",
    [
        "schema_version: 2\n",
        "accounts: [1, 2]\n",
        "accounts:\n  a1: 5\n",
        "accounts:\n  a1:\n    monthly_cost_usd: -1\n",
        "accounts:\n  a1:\n    monthly_cost_usd: true\n",
        "accounts:\n  a1:\n    changes: {date: x}\n",
        "milestones: {date: x}\n",
        "price_overrides:\n  m: {input: 1, cache_read: 1, output: 1}\n",
        "price_overrides:\n  m: {input: -1, cache_read: 1, cache_write: 1, output: 1}\n",
        "thresholds:\n  min_sample_n: 0\n",
        "thresholds:\n  min_sample_n: 2.5\n",
        "thresholds:\n  cost_per_1pct_ref: -3\n",
        "- just\n- a list\n",
        "accounts: {a1: {plan: x}\n",  # broken YAML
        "accounts:\n  a1:\n    plan: x\n  a1:\n    plan: y\n",  # duplicate key
    ],
)
def test_structural_errors_rejected(tmp_path: Path, text: str) -> None:
    with pytest.raises(SubscriptionsValidationError):
        load_subscriptions(_write(tmp_path, text))


def test_date_parse_failures_mark_field_missing_not_raise(tmp_path: Path) -> None:
    text = """
accounts:
  a1:
    effective_from: "not-a-date"
    effective_to: "2026-13-45"
    window_type: weekly
    changes:
      - date: "yesterday"
        kind: upgrade
      - date: "2026-11-15"
        kind: same
milestones:
  - date: "someday"
    label: "m1"
  - label: "m2-no-date"
"""
    subs, warnings = load_subscriptions(_write(tmp_path, text))
    a1 = subs.accounts["a1"]
    assert a1.effective_from is None and a1.effective_to is None
    assert "effective_from" in a1.field_missing
    assert "effective_to" in a1.field_missing
    assert "changes[0].date" in a1.field_missing
    assert a1.changes[0].date is None
    assert a1.changes[0].field_missing == ("date",)
    assert a1.changes[1].date == _utc(2026, 11, 15)
    assert a1.changes[1].field_missing == ()
    assert subs.milestones[0].date is None and subs.milestones[0].field_missing == ("date",)
    assert subs.milestones[1].date is None and subs.milestones[1].field_missing == ("date",)
    fm = [w for w in warnings if w.startswith("field_missing:")]
    assert "field_missing:accounts.a1.effective_from" in fm
    assert "field_missing:accounts.a1.effective_to" in fm
    assert "field_missing:accounts.a1.changes[0].date" in fm
    assert "field_missing:milestones[0].date" in fm
    assert "field_missing:milestones[1].date" in fm
    # warnings never leak raw values
    assert not any("not-a-date" in w or "yesterday" in w or "someday" in w for w in warnings)


def test_unknown_account_vs_config_accounts_is_warning_and_ignored(tmp_path: Path) -> None:
    subs, warnings = load_subscriptions(_write(tmp_path, FULL_YAML), accounts={"claude_acc01": object()})
    assert set(subs.accounts) == {"claude_acc01"}
    assert "unknown_account:minimax_acc01" in warnings


def test_accounts_mapping_is_read_only(tmp_path: Path) -> None:
    subs, _ = load_subscriptions(_write(tmp_path, FULL_YAML))
    with pytest.raises(TypeError):
        subs.accounts["x"] = None  # type: ignore[index]
    with pytest.raises(TypeError):
        subs.thresholds["min_sample_n"] = 1  # type: ignore[index]


# ---------------------------------------------------------------------------
# price table
# ---------------------------------------------------------------------------


def test_builtin_price_table_shape() -> None:
    assert DEFAULT_PRICE_REFERENCE
    for model, p in DEFAULT_PRICE_REFERENCE.items():
        assert set(p) == {"input", "cache_read", "cache_write", "output"}, model
        assert all(isinstance(v, float) and v >= 0 for v in p.values()), model


def test_price_for_builtin_exact_prefix_and_provider_prefix() -> None:
    p = price_for("claude-opus-5-5")
    assert p is not None and set(p) == {"input", "cache_read", "cache_write", "output"}
    # dated / suffixed variant falls back to longest matching family prefix
    assert price_for("claude-opus-5-5-20261101") == p
    # provider-prefixed model id (mcode rows look like "minimax/MiniMax-M4")
    assert price_for("minimax/MiniMax-M4") == price_for("MiniMax-M4")
    assert price_for("MiniMax-M4") is not None
    # active GPT-6 / Gemini 4 Neon variants covered via family prefix
    assert price_for("gpt-6") is not None
    assert price_for("gpt-6.1-sol") == price_for("gpt-6")
    assert price_for("gpt-6.2-sol") == price_for("gpt-6")
    assert price_for("gemini-4-neon") is not None
    assert price_for("gemini-4-neon-high") == price_for("gemini-4-neon")
    assert price_for("minimax/MiniMax-M3.1-Flash") == price_for("MiniMax-M3.1-Flash")
    assert price_for("MiniMax-M3.1-Flash") is not None
    # unknown model returns None
    assert price_for("minimax/MiniMax-Unknown-99") is None


def test_price_for_unknown_returns_none() -> None:
    assert price_for("totally-unknown-model-x") is None
    assert price_for("") is None
    assert price_for(None) is None  # type: ignore[arg-type]
    # a family prefix must end on a token boundary: "gpt-5x..." must not match "gpt-5"
    assert price_for("gpt-5") is not None
    assert price_for("gpt-5x-not-real") is None
    assert Subscriptions.default().price_for("gpt-5x-not-real") is None


def test_price_override_order(tmp_path: Path) -> None:
    builtin = price_for("claude-opus-5-5")
    subs, _ = load_subscriptions(_write(tmp_path, FULL_YAML))
    over = price_for("claude-opus-5-5", subs)
    assert over == {"input": 10.0, "cache_read": 1.0, "cache_write": 12.5, "output": 50.0}
    assert over != builtin
    assert subs.price_for("claude-opus-5-5") == over
    # override applies to suffixed variant before the builtin family
    assert price_for("claude-opus-5-5-20261101", subs) == over
    # custom model only in overrides
    assert price_for("my-custom-model", subs) == {"input": 0.5, "cache_read": 0.05, "cache_write": 0.6, "output": 2.0}
    # non-overridden models still use builtin
    assert price_for("MiniMax-M4", subs) == price_for("MiniMax-M4")
    # unknown stays None
    assert price_for("totally-unknown-model-x", subs) is None


def test_price_for_returns_copy() -> None:
    p = price_for("claude-opus-5-5")
    assert p is not None
    p["input"] = 999.0
    assert price_for("claude-opus-5-5")["input"] != 999.0  # type: ignore[index]
    assert DEFAULT_PRICE_REFERENCE["claude-opus-5-5"]["input"] != 999.0


def test_module_never_imports_config_publisher() -> None:
    """The sidecar loader must not import / call the config.yaml parser or publisher."""
    src = Path(subs_mod.__file__).read_text(encoding="utf-8")
    assert "from agent_broker.config" not in src
    assert "from agent_broker import config" not in src

# ---------------------------------------------------------------------------
# plan capacity scaling (inflight_hold auto-scaling)
# ---------------------------------------------------------------------------


def _acc(account_id: str, *, monthly: float | None = None, capacity_scale: float | None = None) -> Subscription:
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


def _mk_subs(*accs: Subscription) -> Subscriptions:
    return Subscriptions(accounts=MappingProxyType({a.account_id: a for a in accs}), loaded=True)


def test_default_plan_baseline_usd_table() -> None:
    assert dict(DEFAULT_PLAN_BASELINE_USD) == {
        "codex": 20.0,
        "claude": 200.0,
        "agy": 200.0,
        "minimax": 185.0,
        "glm": 75.0,
    }


def test_capacity_scale_valid_value_parses(tmp_path: Path) -> None:
    subs, warnings = load_subscriptions(_write(tmp_path, "accounts:\n  a1:\n    capacity_scale: 0.25\n"))
    assert warnings == []
    assert subs.accounts["a1"].capacity_scale == 0.25
    subs2, _ = load_subscriptions(_write(tmp_path, "accounts:\n  a1:\n    capacity_scale: 4\n"))
    assert subs2.accounts["a1"].capacity_scale == 4.0


@pytest.mark.parametrize(
    "value",
    ["0", "-0.5", "true", "'0.5'", ".nan", ".inf", "-.inf", "[1]", "{a: 1}"],
)
def test_capacity_scale_invalid_rejected(tmp_path: Path, value: str) -> None:
    with pytest.raises(SubscriptionsValidationError, match="capacity_scale"):
        load_subscriptions(_write(tmp_path, f"accounts:\n  a1:\n    capacity_scale: {value}\n"))


def test_plan_capacity_scale_price_ratio_and_explicit_override() -> None:
    assert plan_capacity_scale(None, "codex_acc01", "codex") == 1.0
    assert plan_capacity_scale(Subscriptions.default(), "codex_acc01", "codex") == 1.0
    assert plan_capacity_scale(_mk_subs(_acc("codex_acc01", monthly=20.0)), "codex_acc01", "codex") == 1.0
    assert plan_capacity_scale(_mk_subs(_acc("codex_acc01", monthly=200.0)), "codex_acc01", "codex") == 10.0
    # explicit capacity_scale wins over the price ratio (non-linear plans)
    assert plan_capacity_scale(_mk_subs(_acc("codex_acc01", monthly=200.0, capacity_scale=0.25)), "codex_acc01", "codex") == 0.25
    # unknown account / unknown driver / missing cost all fall back to 1.0
    assert plan_capacity_scale(_mk_subs(_acc("codex_acc01", monthly=200.0)), "other", "codex") == 1.0
    assert plan_capacity_scale(_mk_subs(_acc("codex_acc01", monthly=200.0)), "codex_acc01", "kimi") == 1.0
    assert plan_capacity_scale(_mk_subs(_acc("codex_acc01")), "codex_acc01", "codex") == 1.0
    # defensive: non-finite / <= 0 never breaks routing
    assert plan_capacity_scale(_mk_subs(_acc("codex_acc01", monthly=float("nan"))), "codex_acc01", "codex") == 1.0
    assert plan_capacity_scale(_mk_subs(_acc("codex_acc01", monthly=0.0)), "codex_acc01", "codex") == 1.0
    assert plan_capacity_scale(_mk_subs(_acc("codex_acc01", monthly=20.0, capacity_scale=float("inf"))), "codex_acc01", "codex") == 1.0
    assert plan_capacity_scale(_mk_subs(_acc("codex_acc01", monthly=20.0, capacity_scale=float("nan"))), "codex_acc01", "codex") == 1.0
    assert plan_capacity_scale(_mk_subs(_acc("codex_acc01", monthly=20.0, capacity_scale=-1.0)), "codex_acc01", "codex") == 1.0


def test_scale_inflight_hold_pct_clamps_and_preserves_zero() -> None:
    assert scale_inflight_hold_pct(10.0, 10.0) == 1.0
    assert scale_inflight_hold_pct(1.5, 10.0) == 0.15
    # a window with no builtin hold never gets an invented hold
    assert scale_inflight_hold_pct(0.0, 0.25) == 0.0
    assert scale_inflight_hold_pct(0.3, 0.25) == 1.2
    # clamps
    assert scale_inflight_hold_pct(0.3, 1000.0) == 0.05
    assert scale_inflight_hold_pct(15.0, 0.1) == 50.0
    # invalid scale -> base value untouched
    assert scale_inflight_hold_pct(10.0, float("nan")) == 10.0
    assert scale_inflight_hold_pct(10.0, float("inf")) == 10.0
    assert scale_inflight_hold_pct(10.0, 0.0) == 10.0
    assert scale_inflight_hold_pct(10.0, -2.0) == 10.0


def test_load_subscriptions_best_effort_never_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_BROKER_SUBSCRIPTIONS_PATH", raising=False)
    missing = load_subscriptions_best_effort(tmp_path / "nope" / "subscriptions.yaml")
    assert missing.loaded is False
    assert dict(missing.accounts) == {}
    broken = load_subscriptions_best_effort(_write(tmp_path, "accounts: {a1: {plan: x}\n"))
    assert broken.loaded is False
    assert dict(broken.accounts) == {}
    good = load_subscriptions_best_effort(_write(tmp_path, "accounts:\n  a1:\n    monthly_cost_usd: 200.0\n"))
    assert good.loaded is True
    assert good.accounts["a1"].monthly_cost_usd == 200.0


def test_load_subscriptions_best_effort_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    good = _write(tmp_path, "accounts:\n  a1:\n    monthly_cost_usd: 42.0\n")
    monkeypatch.setenv("AGENT_BROKER_SUBSCRIPTIONS_PATH", str(good))
    subs = load_subscriptions_best_effort()
    assert subs.loaded is True
    assert subs.accounts["a1"].monthly_cost_usd == 42.0
    monkeypatch.setenv("AGENT_BROKER_SUBSCRIPTIONS_PATH", str(tmp_path / "gone.yaml"))
    assert load_subscriptions_best_effort().loaded is False
