"""Subscription profile sidecar + reference model price table (plan §2.1).

Loads ``~/.config/agent-broker/subscriptions.yaml`` — an independent sidecar, deliberately NOT
part of the broker's main config file (whose schema and publisher stay untouched).

Rules:
- Missing / empty file never raises: an empty default profile plus structured warning strings.
- Strict structure: unknown top-level or nested keys, bad enums (``window_type`` / ``changes[].kind``),
  wrong types and broken YAML raise :class:`SubscriptionsValidationError`.
- Unparseable dates are NOT fatal: the field becomes ``None`` and is listed in ``field_missing``
  plus a ``field_missing:<path>`` warning (raw values never appear in warnings).
- Prices are public *reference* list prices (USD per 1M tokens), not billing data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import math
import os
from pathlib import Path
import stat
from types import MappingProxyType
from typing import Any, Mapping

import yaml

SCHEMA_VERSION = 1
DEFAULT_SUBSCRIPTIONS_PATH = Path.home() / ".config" / "agent-broker" / "subscriptions.yaml"

WINDOW_TYPES: tuple[str, ...] = ("weekly", "rolling_5h_mapped", "unknown")
CHANGE_KINDS: tuple[str, ...] = ("upgrade", "downgrade", "same")
PRICE_KEYS: tuple[str, ...] = ("input", "cache_read", "cache_write", "output")

# Baseline monthly cost (USD) that the builtin ``inflight_hold_*_pct`` values were calibrated against.
# ``monthly_cost_usd / baseline`` is the capacity multiplier used to auto-scale per-inflight holds.
DEFAULT_PLAN_BASELINE_USD: Mapping[str, float] = MappingProxyType(
    {
        "codex": 20.0,
        "claude": 200.0,
        "agy": 200.0,
        "minimax": 185.0,
        "glm": 75.0,
    }
)

# Reference list prices, USD / 1M tokens. 参考价，非账单 — calibrate via ``price_overrides``.
# Keys are model ids or model-family prefixes; matching is exact first, then the longest prefix
# that ends on a token boundary ("-", ".", "@", ":" or end of string).
DEFAULT_PRICE_REFERENCE: dict[str, dict[str, float]] = {
    # Anthropic
    "claude-fable-5": {"input": 15.0, "cache_read": 1.5, "cache_write": 18.75, "output": 75.0},
    "claude-opus-5-5": {"input": 15.0, "cache_read": 1.5, "cache_write": 18.75, "output": 75.0},
    "claude-opus": {"input": 15.0, "cache_read": 1.5, "cache_write": 18.75, "output": 75.0},
    "claude-sonnet": {"input": 3.0, "cache_read": 0.3, "cache_write": 3.75, "output": 15.0},
    "claude-haiku": {"input": 1.0, "cache_read": 0.1, "cache_write": 1.25, "output": 5.0},
    # OpenAI / Codex (no cache-write surcharge)
    "gpt-6": {"input": 1.25, "cache_read": 0.125, "cache_write": 0.0, "output": 10.0},
    "gpt-5": {"input": 1.25, "cache_read": 0.125, "cache_write": 0.0, "output": 10.0},
    # MiniMax
    "MiniMax-M4": {"input": 0.8, "cache_read": 0.08, "cache_write": 1.0, "output": 3.2},
    "MiniMax-M3.1-Flash": {"input": 0.24, "cache_read": 0.024, "cache_write": 0.3, "output": 0.96},
    "MiniMax-M3": {"input": 0.4, "cache_read": 0.04, "cache_write": 0.5, "output": 1.6},
    "MiniMax-M2": {"input": 0.3, "cache_read": 0.03, "cache_write": 0.375, "output": 1.2},
    # Zhipu GLM
    "glm-5.4": {"input": 0.6, "cache_read": 0.14, "cache_write": 0.6, "output": 2.2},
    "glm-5.3-flash": {"input": 0.3, "cache_read": 0.07, "cache_write": 0.3, "output": 1.1},
    "glm-5.3": {"input": 0.9, "cache_read": 0.22, "cache_write": 0.9, "output": 3.3},
    # Anthropic-compatible vendors. Approximate public list prices (not billing data), rounded;
    # CNY list prices converted at ~7.2 CNY/USD. Verify against the vendor price page and calibrate
    # via `price_overrides` for cost estimates.
    "deepseek-chat": {"input": 0.27, "cache_read": 0.07, "cache_write": 0.27, "output": 1.10},
    "deepseek-reasoner": {"input": 0.55, "cache_read": 0.14, "cache_write": 0.55, "output": 2.19},
    "deepseek-v4": {"input": 0.66, "cache_read": 0.022, "cache_write": 0.66, "output": 1.98},
    "deepseek-flash": {"input": 0.15, "cache_read": 0.003, "cache_write": 0.15, "output": 0.60},
    "qwen3": {"input": 0.21, "cache_read": 0.05, "cache_write": 0.21, "output": 0.83},
    "doubao": {"input": 0.11, "cache_read": 0.03, "cache_write": 0.11, "output": 0.28},
    # Google
    "gemini-4-neon": {"input": 1.25, "cache_read": 0.31, "cache_write": 1.25, "output": 10.0},
    "gemini-2.5-pro": {"input": 1.25, "cache_read": 0.31, "cache_write": 1.25, "output": 10.0},
    "gemini-2.5-flash": {"input": 0.3, "cache_read": 0.075, "cache_write": 0.3, "output": 2.5},
}

# Analysis thresholds (plan §3.1); every key may be overridden under ``thresholds:``.
DEFAULT_THRESHOLDS: Mapping[str, Any] = MappingProxyType(
    {
        "min_sample_n": 20,  # quantiles
        "min_pair_n": 10,  # dual-route pairs
        "min_trend_periods": 3,  # complete periods for a trend
        "min_early_reset_confirmed": 3,  # Q4 confirmed early resets
        "saturation_streak": 6,  # consecutive samples ...
        "saturation_used_pct": 99.5,  # ... at/above this used_7d
        "high_unattributed_pct": 0.20,
        "min_burned_pct": 10.0,  # below -> no cost_per_1pct
        "unknown_ratio_gray": 0.20,
        "cost_per_1pct_ref": None,  # USD per 1% quota; float or {scope_key: float}
    }
)
_INT_THRESHOLDS = frozenset({"min_sample_n", "min_pair_n", "min_trend_periods", "min_early_reset_confirmed",
                             "saturation_streak"})

_TOP_KEYS = frozenset({"schema_version", "accounts", "milestones", "price_overrides", "price_reference", "thresholds"})
_ACCOUNT_KEYS = frozenset(
    {
        "plan",
        "monthly_cost_usd",
        "capacity_scale",
        "currency",
        "effective_from",
        "effective_to",
        "window_type",
        "notes",
        "changes",
    }
)
_CHANGE_KEYS = frozenset({"date", "kind", "from_plan", "to_plan", "notes"})
_MILESTONE_KEYS = frozenset({"date", "label", "notes"})
_BOUNDARY = ("-", ".", "@", ":", "_", "[")


class SubscriptionsValidationError(ValueError):
    """Raised when subscriptions.yaml is structurally invalid (unknown keys, bad enums, bad types)."""


@dataclass(frozen=True)
class PlanChange:
    date: float | None
    kind: str | None
    from_plan: str | None = None
    to_plan: str | None = None
    notes: str | None = None
    field_missing: tuple[str, ...] = ()


@dataclass(frozen=True)
class Milestone:
    date: float | None
    label: str | None
    notes: str | None = None
    field_missing: tuple[str, ...] = ()


@dataclass(frozen=True)
class Subscription:
    account_id: str
    plan: str | None
    monthly_cost_usd: float | None
    currency: str
    effective_from: float | None
    effective_to: float | None
    window_type: str
    notes: str | None
    changes: tuple[PlanChange, ...]
    field_missing: tuple[str, ...] = ()
    capacity_scale: float | None = None


@dataclass(frozen=True)
class Subscriptions:
    schema_version: int = SCHEMA_VERSION
    accounts: Mapping[str, Subscription] = field(default_factory=lambda: MappingProxyType({}))
    milestones: tuple[Milestone, ...] = ()
    price_overrides: Mapping[str, Mapping[str, float]] = field(default_factory=lambda: MappingProxyType({}))
    thresholds: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType(dict(DEFAULT_THRESHOLDS)))
    source_path: str | None = None
    loaded: bool = False

    @classmethod
    def default(cls, source_path: Path | None = None) -> "Subscriptions":
        return cls(source_path=str(source_path) if source_path else None)

    def price_for(self, model_id: str | None) -> dict[str, float] | None:
        return price_for(model_id, self)


# ---------------------------------------------------------------------------
# price lookup
# ---------------------------------------------------------------------------


def _match_price(model: str, table: Mapping[str, Mapping[str, float]]) -> dict[str, float] | None:
    lowered = {k.lower(): k for k in table}
    if model in lowered:
        return dict(table[lowered[model]])
    best: str | None = None
    for lk in lowered:
        if model.startswith(lk) and model[len(lk)] in _BOUNDARY:
            if best is None or len(lk) > len(best):
                best = lk
    return dict(table[lowered[best]]) if best is not None else None


def price_for(model_id: str | None, subs: Subscriptions | None = None) -> dict[str, float] | None:
    """Reference price for ``model_id``: ``price_overrides`` first, then the builtin table; else ``None``.

    Provider prefixes such as ``minimax/`` are stripped; matching is case-insensitive.
    """
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    model = model_id.strip().rsplit("/", 1)[-1].lower()
    if not model:
        return None
    if subs is not None and subs.price_overrides:
        hit = _match_price(model, subs.price_overrides)
        if hit is not None:
            return hit
    return _match_price(model, DEFAULT_PRICE_REFERENCE)


# ---------------------------------------------------------------------------
# YAML loading / validation
# ---------------------------------------------------------------------------


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    out: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in out:
            raise SubscriptionsValidationError(f"Duplicate key in subscriptions.yaml: {key!r}")
        out[key] = loader.construct_object(value_node, deep=deep)
    return out


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)


def _reject_unknown(obj: Mapping[str, Any], allowed: frozenset[str], ctx: str) -> None:
    unknown = set(obj) - allowed
    if unknown:
        raise SubscriptionsValidationError(f"Unknown key(s) in {ctx}: {sorted(map(str, unknown))}")


def _mapping(val: Any, ctx: str) -> dict[str, Any]:
    if not isinstance(val, dict):
        raise SubscriptionsValidationError(f"{ctx} must be a mapping")
    for k in val:
        if not isinstance(k, str):
            raise SubscriptionsValidationError(f"{ctx} keys must be strings")
    return val


def _opt_str(val: Any, ctx: str) -> str | None:
    if val is None:
        return None
    if not isinstance(val, str):
        raise SubscriptionsValidationError(f"{ctx} must be a string or null")
    return val


def _non_neg_number(val: Any, ctx: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
        raise SubscriptionsValidationError(f"{ctx} must be a non-negative number")
    return float(val)


def _pos_finite_number(val: Any, ctx: str) -> float:
    """Strictly positive finite number: rejects bool / str / NaN / Inf / <= 0."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise SubscriptionsValidationError(f"{ctx} must be a finite number > 0")
    f = float(val)
    if not math.isfinite(f) or f <= 0:
        raise SubscriptionsValidationError(f"{ctx} must be a finite number > 0")
    return f


def _parse_date(val: Any) -> float | None:
    """Return UTC epoch seconds or ``None`` when absent/unparseable."""
    if isinstance(val, datetime):
        dt = val if val.tzinfo else val.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(val, date):
        return datetime(val.year, val.month, val.day, tzinfo=timezone.utc).timestamp()
    if isinstance(val, str) and val.strip():
        s = val.strip()
        try:
            if len(s) == 10:
                d = date.fromisoformat(s)
                return datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
        except ValueError:
            return None
    return None


def _parse_changes(raw: Any, ctx: str, missing: list[str], warnings: list[str]) -> tuple[PlanChange, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SubscriptionsValidationError(f"{ctx}.changes must be a list")
    out: list[PlanChange] = []
    for i, item in enumerate(raw):
        ictx = f"{ctx}.changes[{i}]"
        item = _mapping(item, ictx)
        _reject_unknown(item, _CHANGE_KEYS, ictx)
        kind = item.get("kind")
        if kind is not None and kind not in CHANGE_KINDS:
            raise SubscriptionsValidationError(f"{ictx}.kind must be one of {list(CHANGE_KINDS)}")
        d = _parse_date(item.get("date"))
        fm: tuple[str, ...] = ()
        if d is None:
            fm = ("date",)
            missing.append(f"changes[{i}].date")
            warnings.append(f"field_missing:{ictx}.date")
        out.append(
            PlanChange(
                date=d,
                kind=kind,
                from_plan=_opt_str(item.get("from_plan"), f"{ictx}.from_plan"),
                to_plan=_opt_str(item.get("to_plan"), f"{ictx}.to_plan"),
                notes=_opt_str(item.get("notes"), f"{ictx}.notes"),
                field_missing=fm,
            )
        )
    return tuple(out)


def _parse_account(account_id: str, raw: Any, warnings: list[str]) -> Subscription:
    ctx = f"accounts.{account_id}"
    acc = _mapping(raw, ctx)
    _reject_unknown(acc, _ACCOUNT_KEYS, ctx)
    window_type = acc.get("window_type", "unknown")
    if window_type is None:
        window_type = "unknown"
    if window_type not in WINDOW_TYPES:
        raise SubscriptionsValidationError(f"{ctx}.window_type must be one of {list(WINDOW_TYPES)}")
    cost = acc.get("monthly_cost_usd")
    monthly = None if cost is None else _non_neg_number(cost, f"{ctx}.monthly_cost_usd")
    cap = acc.get("capacity_scale")
    capacity_scale = None if cap is None else _pos_finite_number(cap, f"{ctx}.capacity_scale")
    currency = _opt_str(acc.get("currency"), f"{ctx}.currency") or "USD"

    missing: list[str] = []
    eff_from = None
    if "effective_from" in acc and acc["effective_from"] is not None:
        eff_from = _parse_date(acc["effective_from"])
        if eff_from is None:
            missing.append("effective_from")
            warnings.append(f"field_missing:{ctx}.effective_from")
    eff_to = None
    if "effective_to" in acc and acc["effective_to"] is not None:
        eff_to = _parse_date(acc["effective_to"])
        if eff_to is None:
            missing.append("effective_to")
            warnings.append(f"field_missing:{ctx}.effective_to")
    changes = _parse_changes(acc.get("changes"), ctx, missing, warnings)
    return Subscription(
        account_id=account_id,
        plan=_opt_str(acc.get("plan"), f"{ctx}.plan"),
        monthly_cost_usd=monthly,
        currency=currency,
        effective_from=eff_from,
        effective_to=eff_to,
        window_type=window_type,
        notes=_opt_str(acc.get("notes"), f"{ctx}.notes"),
        changes=changes,
        field_missing=tuple(missing),
        capacity_scale=capacity_scale,
    )


def _parse_milestones(raw: Any, warnings: list[str]) -> tuple[Milestone, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SubscriptionsValidationError("milestones must be a list")
    out: list[Milestone] = []
    for i, item in enumerate(raw):
        ctx = f"milestones[{i}]"
        item = _mapping(item, ctx)
        _reject_unknown(item, _MILESTONE_KEYS, ctx)
        d = _parse_date(item.get("date"))
        fm: tuple[str, ...] = ()
        if d is None:
            fm = ("date",)
            warnings.append(f"field_missing:{ctx}.date")
        out.append(
            Milestone(
                date=d,
                label=_opt_str(item.get("label"), f"{ctx}.label"),
                notes=_opt_str(item.get("notes"), f"{ctx}.notes"),
                field_missing=fm,
            )
        )
    return tuple(out)


def _parse_prices(raw: Any, ctx: str) -> dict[str, Mapping[str, float]]:
    if raw is None:
        return {}
    prices = _mapping(raw, ctx)
    out: dict[str, Mapping[str, float]] = {}
    for model, entry in prices.items():
        ectx = f"{ctx}.{model}"
        entry = _mapping(entry, ectx)
        _reject_unknown(entry, frozenset(PRICE_KEYS), ectx)
        absent = [k for k in PRICE_KEYS if k not in entry]
        if absent:
            raise SubscriptionsValidationError(f"{ectx} missing required key(s): {absent}")
        out[model] = MappingProxyType({k: _non_neg_number(entry[k], f"{ectx}.{k}") for k in PRICE_KEYS})
    return out


def _parse_thresholds(raw: Any) -> dict[str, Any]:
    merged = dict(DEFAULT_THRESHOLDS)
    if raw is None:
        return merged
    th = _mapping(raw, "thresholds")
    _reject_unknown(th, frozenset(DEFAULT_THRESHOLDS), "thresholds")
    for k, v in th.items():
        ctx = f"thresholds.{k}"
        if k in _INT_THRESHOLDS:
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise SubscriptionsValidationError(f"{ctx} must be a positive integer")
            merged[k] = v
        elif k == "cost_per_1pct_ref":
            if v is None:
                merged[k] = None
            elif isinstance(v, dict):
                vv = _mapping(v, ctx)
                merged[k] = MappingProxyType({s: _non_neg_number(x, f"{ctx}.{s}") for s, x in vv.items()})
            else:
                merged[k] = _non_neg_number(v, ctx)
        else:
            merged[k] = _non_neg_number(v, ctx)
    return merged


def load_subscriptions(
    path: Path | None = None, *, accounts: Mapping[str, Any] | None = None
) -> tuple[Subscriptions, list[str]]:
    """Load the subscriptions sidecar.

    Returns ``(Subscriptions, warnings)``. Missing/empty file -> default profile + warning (never raises).
    ``accounts`` (e.g. ``config.accounts``) restricts known account ids: others -> warning + ignored.
    Raises :class:`SubscriptionsValidationError` on structural problems.
    """
    p = Path(path).expanduser() if path is not None else DEFAULT_SUBSCRIPTIONS_PATH
    warnings: list[str] = []
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Subscriptions.default(p), [f"file_missing:{p}"]
    except OSError as exc:
        return Subscriptions.default(p), [f"file_unreadable:{p}:{type(exc).__name__}"]

    try:
        mode = os.stat(p).st_mode
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            warnings.append(f"insecure_permissions:{p}:{oct(stat.S_IMODE(mode))}")
    except OSError:
        pass

    try:
        root = yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
    except SubscriptionsValidationError:
        raise
    except yaml.YAMLError as exc:
        raise SubscriptionsValidationError(f"subscriptions.yaml is not valid YAML: {type(exc).__name__}") from exc
    if root is None:
        warnings.append(f"empty_file:{p}")
        return Subscriptions.default(p), warnings
    root = _mapping(root, "subscriptions.yaml root")
    _reject_unknown(root, _TOP_KEYS, "subscriptions.yaml")

    version = root.get("schema_version", SCHEMA_VERSION)
    if isinstance(version, bool) or version != SCHEMA_VERSION:
        raise SubscriptionsValidationError(f"schema_version must be {SCHEMA_VERSION}")

    parsed_accounts: dict[str, Subscription] = {}
    raw_accounts = root.get("accounts")
    if raw_accounts is not None:
        for account_id, raw in _mapping(raw_accounts, "accounts").items():
            sub = _parse_account(account_id, raw, warnings)
            if accounts is not None and account_id not in accounts:
                warnings.append(f"unknown_account:{account_id}")
                continue
            parsed_accounts[account_id] = sub

    if "price_overrides" in root and "price_reference" in root:
        raise SubscriptionsValidationError("use either price_overrides or price_reference, not both")
    price_key = "price_overrides" if "price_overrides" in root else "price_reference"
    prices = _parse_prices(root.get(price_key), price_key)

    return (
        Subscriptions(
            schema_version=SCHEMA_VERSION,
            accounts=MappingProxyType(parsed_accounts),
            milestones=_parse_milestones(root.get("milestones"), warnings),
            price_overrides=MappingProxyType(prices),
            thresholds=MappingProxyType(_parse_thresholds(root.get("thresholds"))),
            source_path=str(p),
            loaded=True,
        ),
        warnings,
    )

# ---------------------------------------------------------------------------
# plan capacity scaling for builtin inflight holds
# ---------------------------------------------------------------------------


def plan_capacity_scale(subs: Subscriptions | None, account_id: str, driver: str) -> float:
    """Capacity multiplier ``S`` for ``account_id`` (``1.0`` == the plan the builtin holds were calibrated for).

    Resolution order:
    1. explicit ``capacity_scale`` (non-price-linear plans, e.g. Claude Max 20x -> 5x => ``0.25``);
    2. ``monthly_cost_usd / DEFAULT_PLAN_BASELINE_USD[driver]``;
    3. ``1.0`` (missing file, unparsed account, unknown driver, or any non-finite / <= 0 value).

    Never raises: routing must never be blocked by a sidecar problem.
    """
    if subs is None:
        return 1.0
    try:
        acc = subs.accounts.get(account_id)
    except Exception:  # noqa: BLE001 - defensive: never break routing
        return 1.0
    if acc is None:
        return 1.0

    cap = getattr(acc, "capacity_scale", None)
    if cap is not None:
        try:
            f = float(cap)
        except (TypeError, ValueError):
            return 1.0
        return f if (math.isfinite(f) and f > 0) else 1.0

    baseline = DEFAULT_PLAN_BASELINE_USD.get(driver)
    cost = getattr(acc, "monthly_cost_usd", None)
    if baseline is None or cost is None:
        return 1.0
    try:
        c = float(cost)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(c) or c <= 0:
        return 1.0
    s = c / baseline
    return s if (math.isfinite(s) and s > 0) else 1.0


def scale_inflight_hold_pct(
    base_pct: float, scale: float, *, min_pct: float = 0.05, max_pct: float = 50.0
) -> float:
    """Scale a builtin per-inflight hold by the plan capacity multiplier ``scale``.

    ``base_pct <= 0`` stays ``0.0`` (a window without a builtin hold never gets an invented one);
    an unusable ``scale`` returns ``base_pct`` unchanged; otherwise ``base_pct / scale`` clamped to
    ``[min_pct, max_pct]`` and rounded to 2 decimals.
    """
    try:
        b = float(base_pct)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(b) or b <= 0.0:
        return 0.0
    try:
        s = float(scale)
    except (TypeError, ValueError):
        return b
    if not math.isfinite(s) or s <= 0:
        return b
    return round(min(max_pct, max(min_pct, b / s)), 2)


def load_subscriptions_best_effort(path: Path | None = None) -> Subscriptions:
    """Load the sidecar for routing paths; any failure silently falls back to the default profile.

    Honours ``AGENT_BROKER_SUBSCRIPTIONS_PATH`` when ``path`` is not given. Never raises.
    """
    p = path
    if p is None:
        env_path = os.environ.get("AGENT_BROKER_SUBSCRIPTIONS_PATH")
        p = Path(env_path).expanduser() if (env_path and env_path.strip()) else DEFAULT_SUBSCRIPTIONS_PATH
    else:
        p = Path(p)
    try:
        subs, _warnings = load_subscriptions(p)
        return subs
    except (OSError, SubscriptionsValidationError, UnicodeDecodeError):
        return Subscriptions.default(p)
