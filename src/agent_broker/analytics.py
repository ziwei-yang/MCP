"""Read-only usage analytics engine (plan part 2, §2.4–§2.6 + §3).

Hard rules:
- Strictly read-only: ``sqlite3.connect("file:...?mode=ro", uri=True)``; never writes, never migrates,
  never takes a new lock. Unmigrated legacy DBs are probed via ``sqlite_master`` / ``PRAGMA table_info``
  and missing tables/columns degrade the affected metric to ``field_missing`` instead of raising.
- Never fills ``0`` for unknown token usage: attempts without any token column are counted separately.
- Never outputs prompt / conclusion / recommendation text — only enums, booleans, ids and numbers.

T5–T7 provide: shared helpers, early-reset detection (§2.5), structured-label extraction (§2.6), the
non-self-referential unattributed estimate (§2.4) and question 1. T8 adds questions 2–7 (§3.3);
``build_report`` always returns the seven sections in order.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import statistics
import time
from typing import Any, Iterable, Mapping, Sequence

import yaml

from . import router as _router
from .subscriptions import (
    DEFAULT_THRESHOLDS,
    Subscriptions,
    SubscriptionsValidationError,
    load_subscriptions,
    price_for,
)

STATUS_ORDER: tuple[str, ...] = ("ok", "insufficient_sample", "quota_saturated", "high_unattributed", "field_missing")
BENCHMARK_ORIGIN = "benchmark"

TOKEN_KEYS: tuple[str, ...] = ("input", "cache_read", "cache_write", "output")
TOKEN_COLS: tuple[str, ...] = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")

# §2.5 early reset detection
EARLY_DROP_PCT = 5.0
RESET_TOL_SECONDS = 300.0
PLAN_CHANGE_TOL_SECONDS = 86400.0
GENEROSITY_KINDS = frozenset({"early_clear", "partial_refill"})

# §2.4 unattributed estimate
SEGMENT_MIN_SECONDS = 5 * 3600.0
ANCHOR_MIN_SEGMENTS = 3
ANCHOR_MIN_DELTA_PCT = 1.0
# Main-chat rows are stored in exactly one scope_key; total buckets aggregate their sub-buckets at read time.
MAIN_CHAT_TOTAL_BUCKETS: Mapping[str, tuple[str, ...]] = {"claude:default": ("claude:default", "claude:fable")}
MAIN_CHAT_CHANNELS: tuple[str, ...] = ("main_chat", "native_subagent")

# §2.6 labels
HISTORICAL_MISSING = "historical_missing"
HISTORICAL_MISSING_DISPLAY = "历史缺失"
ADOPTION_WINDOW_SECONDS = 2 * 3600.0
ADOPTION_ROLES = ("implement", "test")

DEFAULT_PEAK_HOURS = "09:00-23:00"
DEFAULT_PEAK_TZ = "Asia/Hong_Kong"
DEFAULT_TIER_SCHEDULE_PATH = Path.home() / ".config" / "agent-broker" / "tier_schedule.yaml"

_WINDOW_RE = re.compile(r"^\s*(\d+)\s*([hdw])\s*$", re.IGNORECASE)
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$")


# ---------------------------------------------------------------------------
# data structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Metric:
    key: str
    value: float | int | None
    unit: str
    status: str  # one of STATUS_ORDER
    n: int
    window: tuple[float, float]
    note: str = ""


@dataclass(frozen=True)
class Section:
    question: int
    title: str
    status: str  # worst status among metrics
    metrics: tuple[Metric, ...]
    rows: list[dict[str, Any]] = field(default_factory=list)


def worst_status(statuses: Iterable[str | None]) -> str:
    """Most severe status per ``STATUS_ORDER`` (``ok`` when empty)."""
    idx = 0
    for s in statuses:
        if s in STATUS_ORDER:
            idx = max(idx, STATUS_ORDER.index(s))
    return STATUS_ORDER[idx]


def make_section(question: int, title: str, metrics: Sequence[Metric], rows: list[dict[str, Any]]) -> Section:
    return Section(question, title, worst_status(m.status for m in metrics), tuple(metrics), rows)


def section_to_dict(sec: Section) -> dict[str, Any]:
    return {
        "question": sec.question,
        "title": sec.title,
        "status": sec.status,
        "metrics": [{**asdict(m), "window": list(m.window)} for m in sec.metrics],
        "rows": sec.rows,
    }


# ---------------------------------------------------------------------------
# read-only DB helpers
# ---------------------------------------------------------------------------


def open_ro(db_path: Path | str) -> sqlite3.Connection | None:
    """Open ``db_path`` strictly read-only (no file creation, no migration). ``None`` if absent."""
    p = Path(db_path).expanduser()
    if not p.is_file():
        return None
    conn = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    return conn


class SchemaInfo:
    """Lazy table/column probe so analytics tolerates unmigrated legacy DBs."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        self._cols: dict[str, set[str]] = {}

    def cols(self, table: str) -> set[str]:
        if table not in self._cols:
            self._cols[table] = (
                {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})").fetchall()}
                if table in self.tables
                else set()
            )
        return self._cols[table]

    def has(self, table: str, *cols: str) -> bool:
        return table in self.tables and set(cols) <= self.cols(table)


def _cursor(conn: sqlite3.Connection) -> sqlite3.Cursor:
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    return cur


def _col(schema: SchemaInfo, table: str, col: str, alias: str = "") -> str:
    """``alias.col`` when the column exists, else ``NULL AS col`` (legacy DB tolerance)."""
    prefix = f"{alias}." if alias else ""
    return f"{prefix}{col}" if col in schema.cols(table) else f"NULL AS {col}"


def benchmark_filter_sql(schema: SchemaInfo, alias: str = "t") -> str:
    """SQL predicate excluding benchmark tasks (§3.2); ``1=1`` when ``tasks.origin`` is not migrated."""
    if "origin" in schema.cols("tasks"):
        return f"COALESCE({alias}.origin, '') != '{BENCHMARK_ORIGIN}'"
    return "1=1"


def _get(row: Any, key: str, default: Any = None) -> Any:
    try:
        val = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if val is None else val


def _load_json(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        val = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return val if isinstance(val, dict) else {}


def _f(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def sum_tokens(rows: Iterable[Any]) -> dict[str, Any]:
    """Sum token columns over rows; rows with all four NULL are ``unknown`` (never coerced to 0)."""
    tot = [0, 0, 0, 0]
    known = unknown = 0
    for r in rows:
        vals = [_get(r, c) for c in TOKEN_COLS]
        if all(v is None for v in vals):
            unknown += 1
            continue
        known += 1
        for i, v in enumerate(vals):
            tot[i] += int(v or 0)
    out: dict[str, Any] = {c: (tot[i] if known else None) for i, c in enumerate(TOKEN_COLS)}
    out.update({"token_status": "known" if known else "unknown", "known_attempts": known, "unknown_attempts": unknown})
    return out


def token_cost(tokens: Sequence[int | float | None], price: Mapping[str, float] | None) -> float | None:
    """Reference USD cost of ``(input, cache_read, cache_write, output)``; ``None`` when unpriced."""
    if price is None:
        return None
    return sum(float(t or 0) * float(price.get(k, 0.0)) for t, k in zip(tokens, TOKEN_KEYS)) / 1e6


# ---------------------------------------------------------------------------
# window / peak / thresholds
# ---------------------------------------------------------------------------


def parse_window(
    window: str | None = "30d", since: float | None = None, until: float | None = None, *, now: float | None = None
) -> tuple[float, float, str]:
    """Resolve ``(since, until, label)``; ``window`` is ``Nh`` / ``Nd`` / ``Nw`` / ``all``."""
    end = float(until) if until is not None else float(now if now is not None else time.time())
    label = (window or "30d").strip().lower()
    if since is not None:
        return float(since), end, "custom"
    if label == "all":
        return 0.0, end, label
    m = _WINDOW_RE.match(label)
    if not m:
        raise ValueError(f"Unsupported window: {window!r} (use e.g. 7d, 30d, 12h, 2w, all)")
    n, unit = int(m.group(1)), m.group(2).lower()
    return end - n * {"h": 3600.0, "d": 86400.0, "w": 7 * 86400.0}[unit], end, label


@dataclass(frozen=True)
class PeakWindow:
    active_hours: str
    tz: str
    source: str
    start_min: int
    end_min: int

    def is_peak(self, ts: float) -> bool:
        try:
            from zoneinfo import ZoneInfo

            local = datetime.fromtimestamp(ts, ZoneInfo(self.tz))
        except Exception:  # noqa: BLE001 - bad tz -> treat as UTC
            local = datetime.fromtimestamp(ts, timezone.utc)
        m = local.hour * 60 + local.minute
        if self.start_min < self.end_min:
            return self.start_min <= m < self.end_min
        return m >= self.start_min or m < self.end_min

    def as_dict(self) -> dict[str, str]:
        return {"active_hours": self.active_hours, "tz": self.tz, "source": self.source}


def _peak(active_hours: Any, tz: Any, source: str) -> PeakWindow | None:
    if not isinstance(active_hours, str):
        return None
    m = _HHMM_RE.match(active_hours.strip())
    if not m:
        return None
    h1, m1, h2, m2 = (int(x) for x in m.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59 or (h1, m1) == (h2, m2):
        return None
    tz_val = tz.strip() if isinstance(tz, str) and tz.strip() else DEFAULT_PEAK_TZ
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(tz_val)
    except Exception:  # noqa: BLE001
        tz_val = DEFAULT_PEAK_TZ
    return PeakWindow(active_hours.strip(), tz_val, source, h1 * 60 + m1, h2 * 60 + m2)


def load_peak_window(tier_schedule_path: Path | str | None = None, config: Any = None) -> PeakWindow:
    """Peak hours: explicit ``config['peak_hours']`` > ``tier_schedule.yaml`` > config tiers > 09:00–23:00 HKT."""
    if isinstance(config, Mapping) and config.get("peak_hours"):
        pw = _peak(config.get("peak_hours"), config.get("peak_tz"), "config")
        if pw is not None:
            return pw
    if tier_schedule_path is not None:
        sched = Path(tier_schedule_path).expanduser()
    else:
        env_path = os.environ.get("AGENT_BROKER_TIER_SCHEDULE", "").strip()
        sched = Path(os.path.expanduser(env_path)) if env_path else DEFAULT_TIER_SCHEDULE_PATH
    try:
        raw = yaml.safe_load(sched.read_text(encoding="utf-8")) if sched.is_file() else None
    except (OSError, yaml.YAMLError):
        raw = None
    tiers = raw.get("tiers") if isinstance(raw, dict) else None
    if isinstance(tiers, dict):
        for key in sorted(tiers, key=str):
            td = tiers[key]
            if isinstance(td, dict):
                pw = _peak(td.get("active_hours"), td.get("active_tz"), f"tier_schedule:{key}")
                if pw is not None:
                    return pw
    pools = getattr(config, "pools", None)
    if isinstance(pools, Mapping):
        for pname, pool in pools.items():
            for tier in getattr(pool, "tiers", ()) or ():
                pw = _peak(getattr(tier, "active_hours", None), getattr(tier, "active_tz", None),
                           f"config:{pname}.{getattr(tier, 'name', '?')}")
                if pw is not None:
                    return pw
    pw = _peak(DEFAULT_PEAK_HOURS, DEFAULT_PEAK_TZ, "default")
    assert pw is not None
    return pw


def resolve_thresholds(subs: Subscriptions | None, config: Any = None) -> dict[str, Any]:
    th = dict(DEFAULT_THRESHOLDS)
    if subs is not None:
        th.update(dict(subs.thresholds))
    if isinstance(config, Mapping) and isinstance(config.get("thresholds"), Mapping):
        th.update({k: v for k, v in config["thresholds"].items() if k in DEFAULT_THRESHOLDS})
    return th


def _jsonable(val: Any) -> Any:
    if isinstance(val, Mapping):
        return {str(k): _jsonable(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_jsonable(v) for v in val]
    return val


# ---------------------------------------------------------------------------
# scopes / accounts / plan segments
# ---------------------------------------------------------------------------


def scope_driver_bucket(scope_id: str, driver: Any = None, bucket: Any = None) -> tuple[str, str]:
    parts = str(scope_id).split(":")
    drv = str(driver) if driver else parts[0]
    bkt = str(bucket) if bucket else (parts[-1] if len(parts) > 1 else "default")
    return drv, bkt


def resolve_scope_accounts(conn: sqlite3.Connection, schema: SchemaInfo, scopes: Iterable[str]) -> dict[str, str]:
    """Map ``quota_scope_id`` -> ``account_id`` via attempts (most frequent) then ``account_identities``."""
    out: dict[str, str] = {}
    if schema.has("attempts", "quota_scope_id", "account_id"):
        for r in _cursor(conn).execute(
            "SELECT quota_scope_id, account_id, COUNT(*) AS n FROM attempts "
            "WHERE quota_scope_id IS NOT NULL AND account_id IS NOT NULL GROUP BY 1, 2 ORDER BY n DESC"
        ):
            out.setdefault(str(r["quota_scope_id"]), str(r["account_id"]))
    if schema.has("account_identities", "account_id", "driver", "subject_hash"):
        prefixes = {
            f"{r['driver']}:{r['subject_hash']}:": str(r["account_id"])
            for r in _cursor(conn).execute(
                "SELECT account_id, driver, subject_hash FROM account_identities WHERE subject_hash IS NOT NULL"
            )
        }
        for sid in scopes:
            if sid not in out:
                for pre, acct in prefixes.items():
                    if str(sid).startswith(pre):
                        out[sid] = acct
                        break
    return out


def plan_change_dates(subs: Subscriptions | None, account_id: str | None) -> list[float]:
    if subs is None or not account_id or account_id not in subs.accounts:
        return []
    return sorted(c.date for c in subs.accounts[account_id].changes if c.date is not None)


def plan_segment_label(ts: float, change_dates: Sequence[float]) -> str:
    """``base`` before the first plan change, else ``from:YYYY-MM-DD`` of the latest change <= ``ts``."""
    latest = None
    for d in change_dates:
        if d <= ts:
            latest = d
    if latest is None:
        return "base"
    return "from:" + datetime.fromtimestamp(latest, timezone.utc).strftime("%Y-%m-%d")


def _period_key(resets_7d: float | None, observed_at: float) -> str:
    """Reset-cycle key: the UTC date of the cycle's ``resets_7d``; ISO week when unknown."""
    if resets_7d is not None:
        return "cycle:" + datetime.fromtimestamp(resets_7d, timezone.utc).strftime("%Y-%m-%d")
    iso = datetime.fromtimestamp(observed_at, timezone.utc).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


# ---------------------------------------------------------------------------
# T5 — early reset detection (§2.5)
# ---------------------------------------------------------------------------


def detect_early_resets(
    quota_rows: Iterable[Any],
    subs: Subscriptions | None,
    *,
    scope_accounts: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Classify ``used_7d`` drops per weekly scope into early_clear / partial_refill / normal_reset / plan_change.

    Returns ``{"events": [...], "grayed_scopes": {scope: window_type}}``. Only ``window_type == 'weekly'``
    scopes produce events; ``rolling_5h_mapped`` / ``unknown`` (incl. no subscription) are grayed out.
    Only ``confirmed`` early_clear / partial_refill events count towards generosity.
    """
    by_scope: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for i, r in enumerate(quota_rows):
        sid, obs, used = _get(r, "quota_scope_id"), _f(_get(r, "observed_at")), _f(_get(r, "used_7d"))
        if sid is None or obs is None or used is None:
            continue
        by_scope[str(sid)].append(
            {
                "obs": obs,
                "used": used,
                "resets": _f(_get(r, "resets_7d")),
                "account": _get(r, "account_id"),
                "order": (_f(_get(r, "id")) or 0.0, i),
            }
        )

    events: list[dict[str, Any]] = []
    grayed: dict[str, str] = {}
    for sid in sorted(by_scope):
        samples = sorted(by_scope[sid], key=lambda s: (s["obs"], s["order"]))
        acct = (scope_accounts or {}).get(sid) or next((s["account"] for s in samples if s["account"]), None)
        sub = subs.accounts.get(str(acct)) if (subs is not None and acct) else None
        wtype = sub.window_type if sub is not None else "unknown"
        if wtype != "weekly":
            grayed[sid] = wtype
            continue
        changes = [c.date for c in sub.changes if c.date is not None]
        for j in range(1, len(samples)):
            a, b = samples[j - 1], samples[j]
            drop = a["used"] - b["used"]
            if drop < EARLY_DROP_PCT:
                continue
            reset_shift = b["resets"] - a["resets"] if (a["resets"] is not None and b["resets"] is not None) else None
            is_early = a["resets"] is not None and b["obs"] < a["resets"] - RESET_TOL_SECONDS
            plan_change = any(abs(b["obs"] - d) <= PLAN_CHANGE_TOL_SECONDS for d in changes)
            if plan_change:
                kind = "plan_change"
            elif not is_early:
                kind = "normal_reset"
            elif reset_shift is not None and abs(reset_shift) >= RESET_TOL_SECONDS:
                kind = "early_clear"
            else:
                kind = "partial_refill"
            if j + 1 < len(samples):
                confirmed = samples[j + 1]["used"] <= a["used"] - EARLY_DROP_PCT
                status, n_conf = ("confirmed", 2) if confirmed else ("rejected", 1)
            else:
                status, n_conf = "pending", 1
            counts = kind in GENEROSITY_KINDS and status == "confirmed"
            events.append(
                {
                    "scope": sid,
                    "account_id": str(acct) if acct else None,
                    "window_type": wtype,
                    "prev_observed_at": a["obs"],
                    "observed_at": b["obs"],
                    "prev_used_7d": a["used"],
                    "used_7d": b["used"],
                    "drop": drop,
                    "reset_shift": reset_shift,
                    "is_early": is_early,
                    "plan_change": plan_change,
                    "kind": kind,
                    "status": status,
                    "confirmed_samples": n_conf,
                    "gifted_pct": drop if kind in GENEROSITY_KINDS else 0.0,
                    "counts_for_generosity": counts,
                }
            )
    return {"events": events, "grayed_scopes": grayed}


# ---------------------------------------------------------------------------
# T6 — structured labels (§2.6)
# ---------------------------------------------------------------------------


def _tables(conn: sqlite3.Connection) -> SchemaInfo:
    return SchemaInfo(conn)


def _window_sql(expr: str, since: float | None, until: float | None) -> tuple[str, list[float]]:
    clauses, params = [], []
    if since is not None:
        clauses.append(f"{expr} >= ?")
        params.append(float(since))
    if until is not None:
        clauses.append(f"{expr} <= ?")
        params.append(float(until))
    return (" AND ".join(clauses) or "1=1"), params


def _turn_time_expr(schema: SchemaInfo, alias: str = "u") -> str:
    cols = schema.cols("turns")
    if "ended_at" in cols and "created_at" in cols:
        return f"COALESCE({alias}.ended_at, {alias}.created_at)"
    if "ended_at" in cols:
        return f"{alias}.ended_at"
    if "created_at" in cols:
        return f"{alias}.created_at"
    return "NULL"


def _attempt_tokens(
    conn: sqlite3.Connection, schema: SchemaInfo, task_id: str, turn_id: int | None = None
) -> dict[str, Any]:
    if not schema.has("attempts", "task_id", *TOKEN_COLS):
        return sum_tokens([])
    sql = f"SELECT {', '.join(TOKEN_COLS)} FROM attempts WHERE task_id = ?"
    params: list[Any] = [task_id]
    if turn_id is not None and "turn_id" in schema.cols("attempts"):
        sql += " AND turn_id = ?"
        params.append(turn_id)
    return sum_tokens(_cursor(conn).execute(sql, params).fetchall())


def extract_dual_review_routes(
    conn: sqlite3.Connection, *, since: float | None = None, until: float | None = None
) -> list[dict[str, Any]]:
    """Per dual-review parent turn: each route's verdict/status/model/worker/child + child-attempt tokens.

    Parents are turns whose ``summary_json`` carries ``reports`` / ``dual_review``, plus tasks that have
    child tasks (``tasks.parent_task_id``). Parents without ``reports`` are ``historical_missing``
    (「历史缺失」) with ``verdict_disagree=None`` — never treated as 0% disagreement.
    """
    schema = _tables(conn)
    if not schema.has("turns", "task_id", "turn_id") or "tasks" not in schema.tables:
        return []
    tcols = schema.cols("tasks")
    children: dict[str, set[str]] = defaultdict(set)
    if "parent_task_id" in tcols:
        for r in _cursor(conn).execute("SELECT task_id, parent_task_id FROM tasks WHERE parent_task_id IS NOT NULL"):
            children[str(r["parent_task_id"])].add(str(r["task_id"]))
    bench: set[str] = set()
    if "origin" in tcols:
        bench = {str(r[0]) for r in conn.execute("SELECT task_id FROM tasks WHERE origin = ?", (BENCHMARK_ORIGIN,))}

    wsql, params = _window_sql(_turn_time_expr(schema), since, until)
    turn_rows = _cursor(conn).execute(
        f"SELECT u.task_id, u.turn_id, {_col(schema, 'turns', 'summary_json', 'u')} "
        f"FROM turns u WHERE {wsql} ORDER BY u.task_id, u.turn_id",
        params,
    ).fetchall()

    parents: dict[tuple[str, int], dict[str, Any]] = {}
    first_turn: dict[str, tuple[int, dict[str, Any]]] = {}
    for r in turn_rows:
        tid, turn = str(r["task_id"]), int(r["turn_id"])
        if tid in bench:
            continue
        summ = _load_json(r["summary_json"])
        first_turn.setdefault(tid, (turn, summ))
        if isinstance(summ.get("reports"), list) or isinstance(summ.get("dual_review"), dict):
            parents[(tid, turn)] = summ
    for pid in children:
        if pid in first_turn and not any(k[0] == pid for k in parents):
            parents[(pid, first_turn[pid][0])] = first_turn[pid][1]

    out: list[dict[str, Any]] = []
    for (pid, turn), summ in sorted(parents.items()):
        dual = summ.get("dual_review") if isinstance(summ.get("dual_review"), dict) else {}
        degraded = bool(dual.get("degraded_to_single"))
        reports = summ.get("reports")
        if not isinstance(reports, list):
            out.append(
                {
                    "task_id": pid,
                    "turn_id": turn,
                    "label_status": HISTORICAL_MISSING,
                    "label_display": HISTORICAL_MISSING_DISPLAY,
                    "degraded_to_single": degraded,
                    "n_children": len(children.get(pid, ())),
                    "routes": [],
                    "verdict_disagree": None,
                }
            )
            continue
        routes: list[dict[str, Any]] = []
        for i, rep in enumerate(reports):
            if not isinstance(rep, dict):
                continue
            child = rep.get("child_task_id")
            child = str(child) if child else None
            if child is not None:
                toks = _attempt_tokens(conn, schema, child) if child in children.get(pid, ()) else sum_tokens([])
            else:
                toks = _attempt_tokens(conn, schema, pid, turn)
            routes.append(
                {
                    "route_index": rep.get("route_index", i + 1),
                    "child_task_id": child,
                    "worker_id": rep.get("worker_id"),
                    "model_id": rep.get("model_id"),
                    "status": rep.get("status"),
                    "review_verdict": rep.get("review_verdict"),
                    **{c: toks[c] for c in TOKEN_COLS},
                    "token_status": toks["token_status"],
                    "known_attempts": toks["known_attempts"],
                    "unknown_attempts": toks["unknown_attempts"],
                }
            )
        verdicts = [r["review_verdict"] for r in routes if r["status"] == "completed" and r["review_verdict"]]
        disagree = (len(set(verdicts)) > 1) if (not degraded and len(verdicts) >= 2) else None
        out.append(
            {
                "task_id": pid,
                "turn_id": turn,
                "label_status": "ok",
                "label_display": "",
                "degraded_to_single": degraded,
                "n_children": len(children.get(pid, ())),
                "routes": routes,
                "verdict_disagree": disagree,
            }
        )
    return out


def extract_empty_patches(
    conn: sqlite3.Connection,
    *,
    since: float | None = None,
    until: float | None = None,
    include_benchmark: bool = False,
) -> list[dict[str, Any]]:
    """``implement`` completed turns flagged ``empty_patch`` (no patch / no changed files and never applied)."""
    schema = _tables(conn)
    if not schema.has("turns", "task_id", "turn_id", "status") or not schema.has("tasks", "task_id", "role"):
        return []
    wsql, params = _window_sql(_turn_time_expr(schema), since, until)
    bench_sql = "1=1" if include_benchmark else benchmark_filter_sql(schema, "t")
    rows = _cursor(conn).execute(
        f"SELECT u.task_id, u.turn_id, {_col(schema, 'turns', 'patch_sha256', 'u')}, "
        f"{_col(schema, 'turns', 'summary_json', 'u')} "
        "FROM turns u JOIN tasks t ON t.task_id = u.task_id "
        f"WHERE t.role = 'implement' AND u.status = 'completed' AND {bench_sql} AND {wsql} "
        "ORDER BY u.task_id, u.turn_id",
        params,
    ).fetchall()
    applied: set[tuple[str, int]] = set()
    if schema.has("apply_journals", "task_id", "turn_id", "status"):
        applied = {
            (str(r[0]), int(r[1]))
            for r in conn.execute("SELECT DISTINCT task_id, turn_id FROM apply_journals WHERE status = 'applied'")
        }
    out: list[dict[str, Any]] = []
    for r in rows:
        key = (str(r["task_id"]), int(r["turn_id"]))
        summ = _load_json(r["summary_json"])
        cf = summ.get("changed_files")
        patch_missing = r["patch_sha256"] is None
        cf_empty = isinstance(cf, list) and len(cf) == 0
        is_applied = key in applied
        out.append(
            {
                "task_id": key[0],
                "turn_id": key[1],
                "empty_patch": (patch_missing or cf_empty) and not is_applied,
                "patch_missing": patch_missing,
                "changed_files_empty": cf_empty,
                "applied": is_applied,
            }
        )
    return out


def extract_start_new_task_adoptions(
    conn: sqlite3.Connection,
    *,
    since: float | None = None,
    until: float | None = None,
    window_seconds: float = ADOPTION_WINDOW_SECONDS,
) -> dict[str, Any]:
    """Strictly exclusive ``start_new_task`` adoption labels (§2.6).

    Population: ``role IN ('implement','test') AND parent_task_id IS NULL AND origin != 'benchmark'`` turns
    whose ``session_context.next_step_recommendation == 'start_new_task'``.
    1. same task produced ``turn_id + 1`` -> ``not_adopted``;
    2. else ``caller`` set and a new plain task (same caller + repo_root, no parent, not benchmark) was
       created within ``window_seconds`` after the turn ended -> ``adopted``;
    3. else ``caller IS NULL`` -> ``caller_missing`` (+ ``indeterminate``); otherwise ``indeterminate``.
    Only enums/booleans are returned; recommendation text is never read into the output.
    """
    counts = {"suggested": 0, "adopted": 0, "not_adopted": 0, "indeterminate": 0, "caller_missing": 0}
    empty = {"rows": [], "counts": counts, "adoption_rate": None}
    schema = _tables(conn)
    if not schema.has("turns", "task_id", "turn_id") or not schema.has("tasks", "task_id", "role"):
        return empty

    tasks: dict[str, dict[str, Any]] = {}
    for r in _cursor(conn).execute(
        f"SELECT t.task_id, t.role, {_col(schema, 'tasks', 'caller', 't')}, "
        f"{_col(schema, 'tasks', 'repo_root', 't')}, {_col(schema, 'tasks', 'parent_task_id', 't')}, "
        f"{_col(schema, 'tasks', 'origin', 't')}, {_col(schema, 'tasks', 'created_at', 't')} FROM tasks t"
    ):
        tasks[str(r["task_id"])] = dict(r)

    def _plain(t: dict[str, Any]) -> bool:
        return t.get("parent_task_id") is None and (t.get("origin") or "") != BENCHMARK_ORIGIN

    new_by_key: dict[tuple[str, str], list[tuple[float, str]]] = defaultdict(list)
    for tid, t in tasks.items():
        if _plain(t) and t.get("caller") is not None and t.get("created_at") is not None:
            new_by_key[(str(t["caller"]), str(t.get("repo_root")))].append((float(t["created_at"]), tid))
    for v in new_by_key.values():
        v.sort()

    turn_keys = {(str(r[0]), int(r[1])) for r in conn.execute("SELECT task_id, turn_id FROM turns")}
    texpr = _turn_time_expr(schema)
    wsql, params = _window_sql(texpr, since, until)
    rows_out: list[dict[str, Any]] = []
    for r in _cursor(conn).execute(
        f"SELECT u.task_id, u.turn_id, {_col(schema, 'turns', 'summary_json', 'u')}, {texpr} AS t_end "
        f"FROM turns u WHERE {wsql} ORDER BY u.task_id, u.turn_id",
        params,
    ):
        tid, turn = str(r["task_id"]), int(r["turn_id"])
        t = tasks.get(tid)
        if t is None or t.get("role") not in ADOPTION_ROLES or not _plain(t):
            continue
        ctx = _load_json(r["summary_json"]).get("session_context")
        if not isinstance(ctx, dict) or ctx.get("next_step_recommendation") != "start_new_task":
            continue
        end = _f(r["t_end"])
        caller = t.get("caller")
        caller_missing = False
        if (tid, turn + 1) in turn_keys:
            outcome = "not_adopted"
        elif caller is None:
            outcome, caller_missing = "indeterminate", True
        else:
            outcome = "indeterminate"
            if end is not None:
                cands = new_by_key.get((str(caller), str(t.get("repo_root"))), [])
                i = bisect_left(cands, (end, "￿"))
                for created, other in cands[i:]:
                    if created > end + window_seconds:
                        break
                    if other != tid and created > end:
                        outcome = "adopted"
                        break
        counts["suggested"] += 1
        counts[outcome] += 1
        counts["caller_missing"] += int(caller_missing)
        rows_out.append(
            {
                "task_id": tid,
                "turn_id": turn,
                "role": t.get("role"),
                "outcome": outcome,
                "caller_missing": caller_missing,
                "ended_at": end,
            }
        )
    denom = counts["adopted"] + counts["not_adopted"]
    return {"rows": rows_out, "counts": counts, "adoption_rate": (counts["adopted"] / denom) if denom else None}


# ---------------------------------------------------------------------------
# T7 — burn intervals, unattributed estimate (§2.4) and Q1
# ---------------------------------------------------------------------------


@dataclass
class _Agg:
    tokens: list[int] = field(default_factory=lambda: [0, 0, 0, 0])
    cost: float = 0.0
    known: int = 0
    unknown: int = 0
    benchmark: int = 0
    events: int = 0
    unpriced: set[str] = field(default_factory=set)

    def add(self, other: "_Agg") -> None:
        for i in range(4):
            self.tokens[i] += other.tokens[i]
        self.cost += other.cost
        self.known += other.known
        self.unknown += other.unknown
        self.benchmark += other.benchmark
        self.events += other.events
        self.unpriced |= other.unpriced

    @property
    def active(self) -> bool:
        return bool(self.known or self.unknown or self.events)

    @property
    def fully_priced(self) -> bool:
        return not self.unknown and not self.unpriced


@dataclass
class _Interval:
    start: float
    end: float
    delta: float
    period: str
    plan_segment: str
    peak: bool
    broker: _Agg = field(default_factory=_Agg)
    main: dict[str, _Agg] = field(default_factory=lambda: {c: _Agg() for c in MAIN_CHAT_CHANNELS})

    def attributed(self, include_main: bool) -> _Agg:
        tot = _Agg()
        tot.add(self.broker)
        if include_main:
            for a in self.main.values():
                tot.add(a)
        return tot


def burn_intervals(samples: Sequence[Any], *, peak: PeakWindow, change_dates: Sequence[float]) -> list[_Interval]:
    """Reset-aware per-sample ``used_7d`` increments (same rule as ``usage_report.build_usage_report``)."""
    pts = [
        (float(_get(s, "observed_at")), float(_get(s, "used_7d")), _f(_get(s, "resets_7d")))
        for s in samples
        if _f(_get(s, "observed_at")) is not None and _f(_get(s, "used_7d")) is not None
    ]
    out: list[_Interval] = []
    for (a_obs, a_u, a_r), (b_obs, b_u, b_r) in zip(pts, pts[1:]):
        reset = (b_r is not None and a_r is not None and b_r > a_r + RESET_TOL_SECONDS) or (b_u < a_u - EARLY_DROP_PCT)
        delta = max(0.0, b_u) if reset else max(0.0, b_u - a_u)
        out.append(
            _Interval(
                start=a_obs,
                end=b_obs,
                delta=delta,
                period=_period_key(b_r, b_obs),
                plan_segment=plan_segment_label(b_obs, change_dates),
                peak=peak.is_peak(b_obs),
            )
        )
    return out


def _locate(intervals: Sequence[_Interval], ends: Sequence[float], ts: float) -> _Interval | None:
    i = bisect_left(ends, ts)
    if i < len(intervals) and intervals[i].start < ts <= intervals[i].end:
        return intervals[i]
    return None


def max_saturation_streak(samples: Sequence[Any], used_pct: float) -> int:
    best = cur = 0
    for s in samples:
        u = _f(_get(s, "used_7d"))
        cur = cur + 1 if (u is not None and u >= used_pct) else 0
        best = max(best, cur)
    return best


@dataclass
class _Segment:
    delta: float
    attributed: _Agg
    period: str
    plan_segment: str


def coarse_segments(intervals: Sequence[_Interval], *, include_main: bool) -> list[_Segment]:
    """Merge consecutive intervals (same period & plan segment) into >= 5h segments to absorb end-time lag."""
    segs: list[_Segment] = []
    cur: _Segment | None = None
    cur_start = 0.0
    for iv in intervals:
        if cur is not None and (iv.period != cur.period or iv.plan_segment != cur.plan_segment):
            segs.append(cur)
            cur = None
        if cur is None:
            cur = _Segment(0.0, _Agg(), iv.period, iv.plan_segment)
            cur_start = iv.start
        cur.delta += iv.delta
        cur.attributed.add(iv.attributed(include_main))
        if iv.end - cur_start >= SEGMENT_MIN_SECONDS:
            segs.append(cur)
            cur = None
    if cur is not None:
        segs.append(cur)
    return segs


def _ref_anchor(ref: Any, keys: Sequence[str | None]) -> float | None:
    if ref is None:
        return None
    if isinstance(ref, Mapping):
        for k in keys:
            if k is not None and k in ref:
                v = _f(ref[k])
                return v if v is not None and v > 0 else None
        return None
    v = _f(ref)
    return v if v is not None and v > 0 else None


def estimate_anchor(segments: Sequence[_Segment], ref: Any, keys: Sequence[str | None]) -> tuple[float | None, str | None]:
    """Anchor ``k`` (USD per 1%): manual ``cost_per_1pct_ref`` first, else median over well-attributed segments."""
    k = _ref_anchor(ref, keys)
    if k is not None:
        return k, "ref"
    ratios = [
        s.attributed.cost / s.delta
        for s in segments
        if s.delta >= ANCHOR_MIN_DELTA_PCT and s.attributed.cost > 0 and s.attributed.fully_priced
    ]
    if len(ratios) >= ANCHOR_MIN_SEGMENTS:
        return float(statistics.median(ratios)), "median"
    return None, None


def unattributed_from_segments(segments: Sequence[_Segment], k: float | None) -> dict[str, Any]:
    """Non-self-referential unattributed share (§2.4).

    ``zero_activity_unattributed_pct`` = Σ Δ(no attributed activity) / Σ Δ — deterministic lower bound.
    ``unattributed_pct`` = clamp(Σ max(0, Δ − C/k) / Σ Δ, 0, 1) — conservative upper bound; falls back to
    the lower bound (``insufficient_sample``) when no anchor ``k`` exists. Never negative.
    """
    pos = [s for s in segments if s.delta > 0]
    total = sum(s.delta for s in pos)
    if total <= 0:
        return {"total_delta": 0.0, "zero_activity_unattributed_pct": None, "unattributed_pct": None,
                "residual_delta": 0.0, "zero_delta": 0.0, "status": "insufficient_sample"}
    zero = sum(s.delta for s in pos if not s.attributed.active)
    if k is not None and k > 0:
        residual = sum(max(0.0, s.delta - s.attributed.cost / k) for s in pos)
        status = "ok"
    else:
        residual = zero
        status = "insufficient_sample"
    return {
        "total_delta": total,
        "zero_delta": zero,
        "residual_delta": residual,
        "zero_activity_unattributed_pct": max(0.0, min(1.0, zero / total)),
        "unattributed_pct": max(0.0, min(1.0, residual / total)),
        "status": status,
    }


def _attempt_agg(row: Any, subs: Subscriptions | None) -> _Agg:
    agg = _Agg()
    vals = [_get(row, c) for c in TOKEN_COLS]
    if all(v is None for v in vals):
        agg.unknown = 1
        return agg
    agg.known = 1
    agg.tokens = [int(v or 0) for v in vals]
    model = _get(row, "model_id")
    price = price_for(model, subs)
    if price is None:
        agg.unpriced.add(str(model) if model else "<none>")
    else:
        agg.cost = token_cost(agg.tokens, price) or 0.0
    if _get(row, "origin") == BENCHMARK_ORIGIN:
        agg.benchmark = 1
    return agg


def _main_agg(row: Any, subs: Subscriptions | None) -> _Agg:
    agg = _Agg(events=max(1, int(_get(row, "events", 1) or 1)))
    agg.tokens = [int(_get(row, c, 0) or 0) for c in TOKEN_COLS]
    model = _get(row, "model")
    price = price_for(model, subs)
    if price is None:
        agg.unpriced.add(str(model) if model else "<none>")
    else:
        agg.cost = token_cost(agg.tokens, price) or 0.0
    return agg


def _main_scope_keys(driver: str, bucket: str) -> tuple[str, ...]:
    key = f"{driver}:{bucket}"
    return MAIN_CHAT_TOTAL_BUCKETS.get(key, (key,))


Q1_TITLE = "有没有偷偷缩水？（真实额度单价趋势）"


def _q1_row(
    *,
    scope: str,
    account_id: str | None,
    driver: str,
    bucket: str,
    channel: str,
    period: str,
    plan_segment: str,
    peak_offpeak: str,
    burned: float | None,
    agg: _Agg | None,
    unattr: Mapping[str, Any],
    anchor: tuple[float | None, str | None],
    saturated: bool,
    th: Mapping[str, Any],
    n_intervals: int,
    tokens_missing: bool,
    divide: bool,
    note: str = "",
) -> dict[str, Any]:
    min_burned = float(th["min_burned_pct"])
    flags: list[str] = []
    unpriced = sorted(agg.unpriced) if agg is not None else []
    if tokens_missing or agg is None:
        flags.append("field_missing")
    if unpriced:
        flags.append("field_missing")
    if burned is not None:
        if burned < min_burned:
            flags.append("insufficient_sample")
        if saturated:
            flags.append("quota_saturated")
        up = unattr.get("unattributed_pct")
        if up is not None and up > float(th["high_unattributed_pct"]):
            flags.append("high_unattributed")
        if unattr.get("status") == "insufficient_sample":
            flags.append("insufficient_sample")
    enough = burned is not None and burned >= min_burned and burned > 0
    tok = agg.tokens if (agg is not None and not tokens_missing) else None
    cost = agg.cost if (agg is not None and not tokens_missing) else None
    cost_per_1pct = cost / burned if (divide and enough and cost is not None and not unpriced) else None
    row: dict[str, Any] = {
        "period": period,
        "scope": scope,
        "account_id": account_id,
        "driver": driver,
        "bucket": bucket,
        "channel": channel,
        "peak_offpeak": peak_offpeak,
        "plan_segment": plan_segment,
        "burned_pct": burned,
        "cost_usd": cost,
        "cost_per_1pct": cost_per_1pct,
    }
    for i, k in enumerate(TOKEN_KEYS):
        row[f"tokens_per_1pct_{k}"] = (tok[i] / burned) if (divide and enough and tok is not None) else None
    for i, k in enumerate(TOKEN_KEYS):
        row[f"tokens_{k}"] = tok[i] if tok is not None else None
    row.update(
        {
            "attempts": agg.known if agg is not None else 0,
            "unknown_attempts": agg.unknown if agg is not None else 0,
            "benchmark_attempts": agg.benchmark if agg is not None else 0,
            "main_chat_events": agg.events if agg is not None else 0,
            "unpriced_models": unpriced,
            "unattributed_pct": unattr.get("unattributed_pct"),
            "zero_activity_unattributed_pct": unattr.get("zero_activity_unattributed_pct"),
            "unattributed_status": unattr.get("status"),
            "anchor_k": anchor[0],
            "anchor_source": anchor[1],
            "saturated": saturated,
            "n_intervals": n_intervals,
            "status": worst_status(flags),
            "note": note,
        }
    )
    return row


def compute_q1(
    conn: sqlite3.Connection,
    schema: SchemaInfo,
    *,
    since: float,
    until: float,
    subs: Subscriptions | None,
    peak: PeakWindow,
    th: Mapping[str, Any],
) -> Section:
    win = (since, until)
    if not schema.has("quota_history", "observed_at", "quota_scope_id", "used_7d"):
        return make_section(1, Q1_TITLE, [Metric("quota_history", None, "", "field_missing", 0, win,
                                                 "quota_history table/columns missing")], [])

    qcols = schema.cols("quota_history")
    order_id = ", id" if "id" in qcols else ""
    qrows = _cursor(conn).execute(
        f"SELECT observed_at, quota_scope_id, {_col(schema, 'quota_history', 'driver')}, "
        f"{_col(schema, 'quota_history', 'bucket')}, used_7d, {_col(schema, 'quota_history', 'resets_7d')} "
        "FROM quota_history WHERE observed_at >= ? AND observed_at <= ? AND used_7d IS NOT NULL "
        f"ORDER BY quota_scope_id, observed_at{order_id}",
        (since, until),
    ).fetchall()
    by_scope: dict[str, list[Any]] = defaultdict(list)
    meta: dict[str, tuple[str, str]] = {}
    for r in qrows:
        sid = str(r["quota_scope_id"])
        by_scope[sid].append(r)
        meta.setdefault(sid, scope_driver_bucket(sid, r["driver"], r["bucket"]))
    scope_accounts = resolve_scope_accounts(conn, schema, by_scope)

    # broker attempts (Q1 explicitly INCLUDES origin='benchmark', §3.2)
    tokens_missing = not schema.has("attempts", "quota_scope_id", "ended_at", "model_id", *TOKEN_COLS)
    attempts_by_scope: dict[str, list[Any]] = defaultdict(list)
    if not tokens_missing:
        join = ""
        origin_sel = "NULL AS origin"
        if schema.has("tasks", "task_id", "origin") and "task_id" in schema.cols("attempts"):
            join = " LEFT JOIN tasks t ON t.task_id = a.task_id"
            origin_sel = "t.origin AS origin"
        for r in _cursor(conn).execute(
            f"SELECT a.quota_scope_id, a.model_id, a.ended_at, {', '.join('a.' + c for c in TOKEN_COLS)}, "
            f"{origin_sel} FROM attempts a{join} "
            "WHERE a.ended_at IS NOT NULL AND a.ended_at >= ? AND a.ended_at <= ?",
            (since, until),
        ):
            attempts_by_scope[str(r["quota_scope_id"])].append(r)

    # main chat hourly (single-bucket storage; total buckets aggregated at read time)
    main_missing = not schema.has("main_chat_usage_hourly", "hour_bucket", "scope_key", "model", "origin", *TOKEN_COLS)
    main_rows: list[Any] = []
    if not main_missing:
        main_rows = _cursor(conn).execute(
            f"SELECT hour_bucket, scope_key, model, origin, {', '.join(TOKEN_COLS)}, "
            f"{_col(schema, 'main_chat_usage_hourly', 'events')} FROM main_chat_usage_hourly "
            "WHERE hour_bucket >= ? AND hour_bucket <= ?",
            (since, until),
        ).fetchall()

    scopes_per_key: dict[str, int] = defaultdict(int)
    for sid in by_scope:
        scopes_per_key["%s:%s" % meta[sid]] += 1

    ref = th.get("cost_per_1pct_ref")
    sat_n, sat_pct = int(th["saturation_streak"]), float(th["saturation_used_pct"])
    rows: list[dict[str, Any]] = []
    all_unpriced: set[str] = set()
    tot_delta = tot_zero = tot_resid = 0.0
    any_anchor = False
    n_attempts = n_unknown = 0
    saturated_scopes: list[str] = []
    attributed_cost = 0.0

    for sid in sorted(by_scope):
        driver, bucket = meta[sid]
        key = f"{driver}:{bucket}"
        acct = scope_accounts.get(sid)
        single = scopes_per_key[key] == 1
        intervals = burn_intervals(by_scope[sid], peak=peak, change_dates=plan_change_dates(subs, acct))
        ends = [iv.end for iv in intervals]
        for r in attempts_by_scope.get(sid, ()):
            iv = _locate(intervals, ends, float(r["ended_at"]))
            if iv is not None:
                iv.broker.add(_attempt_agg(r, subs))
        if single:
            keys = set(_main_scope_keys(driver, bucket))
            for r in main_rows:
                if r["scope_key"] in keys and r["origin"] in MAIN_CHAT_CHANNELS:
                    iv = _locate(intervals, ends, float(r["hour_bucket"]))
                    if iv is not None:
                        iv.main[str(r["origin"])].add(_main_agg(r, subs))

        segments = coarse_segments(intervals, include_main=single)
        anchor = estimate_anchor(segments, ref, (sid, key, acct))
        any_anchor = any_anchor or anchor[0] is not None
        saturated = max_saturation_streak(by_scope[sid], sat_pct) >= sat_n
        if saturated:
            saturated_scopes.append(sid)

        groups: dict[tuple[str, str], list[_Interval]] = defaultdict(list)
        for iv in intervals:
            groups[(iv.period, iv.plan_segment)].append(iv)
        for (period, seg), ivs in sorted(groups.items()):
            unattr = unattributed_from_segments(
                [s for s in segments if s.period == period and s.plan_segment == seg], anchor[0]
            )
            tot_delta += unattr["total_delta"]
            tot_zero += unattr["zero_delta"]
            tot_resid += unattr["residual_delta"]
            for po in ("all", "peak", "offpeak"):
                sub_ivs = ivs if po == "all" else [iv for iv in ivs if iv.peak == (po == "peak")]
                if not sub_ivs:
                    continue
                burned = sum(iv.delta for iv in sub_ivs)
                broker = _Agg()
                mains = {c: _Agg() for c in MAIN_CHAT_CHANNELS}
                for iv in sub_ivs:
                    broker.add(iv.broker)
                    for c in MAIN_CHAT_CHANNELS:
                        mains[c].add(iv.main[c])
                common = dict(scope=sid, account_id=acct, driver=driver, bucket=bucket, period=period,
                              plan_segment=seg, peak_offpeak=po, burned=burned, unattr=unattr, anchor=anchor,
                              saturated=saturated, th=th, n_intervals=len(sub_ivs))
                rows.append(_q1_row(channel="broker", agg=broker, tokens_missing=tokens_missing, divide=True,
                                    **common))
                if po == "all":
                    all_unpriced |= broker.unpriced
                    n_attempts += broker.known
                    n_unknown += broker.unknown
                    attributed_cost += broker.cost
                if single:
                    total = _Agg()
                    total.add(broker)
                    for c in MAIN_CHAT_CHANNELS:
                        if mains[c].events:
                            rows.append(_q1_row(channel=c, agg=mains[c], tokens_missing=False, divide=False,
                                                **common))
                        total.add(mains[c])
                        if po == "all":
                            all_unpriced |= mains[c].unpriced
                            attributed_cost += mains[c].cost
                    rows.append(_q1_row(channel="all", agg=total, tokens_missing=tokens_missing, divide=True,
                                        **common))

    # multi-account driver:bucket keys -> main chat shown separately, never divided by one account's burn
    for key, n_scopes in sorted(scopes_per_key.items()):
        if n_scopes == 1 or main_missing:
            continue
        driver, bucket = key.split(":", 1)
        keys = set(_main_scope_keys(driver, bucket))
        for po in ("all", "peak", "offpeak"):
            mains = {c: _Agg() for c in MAIN_CHAT_CHANNELS}
            for r in main_rows:
                if r["scope_key"] in keys and r["origin"] in MAIN_CHAT_CHANNELS:
                    if po != "all" and peak.is_peak(float(r["hour_bucket"])) != (po == "peak"):
                        continue
                    mains[str(r["origin"])].add(_main_agg(r, subs))
            for c in MAIN_CHAT_CHANNELS:
                if not mains[c].events:
                    continue
                if po == "all":
                    all_unpriced |= mains[c].unpriced
                    attributed_cost += mains[c].cost
                rows.append(
                    _q1_row(scope=key, account_id=None, driver=driver, bucket=bucket, channel=c, period="window",
                            plan_segment="all", peak_offpeak=po, burned=None, agg=mains[c], unattr={},
                            anchor=(None, None), saturated=False, th=th, n_intervals=0, tokens_missing=False,
                            divide=False, note=f"multi_account:{n_scopes} scopes; main chat not split per account")
                )

    # section metrics
    thr = float(th["high_unattributed_pct"])
    metrics: list[Metric] = [
        Metric("scopes", len(by_scope), "count", "ok" if by_scope else "insufficient_sample", len(by_scope), win,
               "" if by_scope else "no quota_history samples in window"),
    ]
    if tot_delta > 0:
        zero_pct = max(0.0, min(1.0, tot_zero / tot_delta))
        up_pct = max(0.0, min(1.0, tot_resid / tot_delta))
        metrics.append(Metric("zero_activity_unattributed_pct", zero_pct, "ratio",
                              "high_unattributed" if zero_pct > thr else "ok", len(by_scope), win,
                              "deterministic lower bound"))
        up_status = "high_unattributed" if up_pct > thr else ("ok" if any_anchor else "insufficient_sample")
        metrics.append(Metric("unattributed_pct", up_pct, "ratio", up_status, len(by_scope), win,
                              "conservative upper bound" + ("" if any_anchor else "; no anchor -> lower bound")))
    else:
        metrics.append(Metric("zero_activity_unattributed_pct", None, "ratio", "insufficient_sample", 0, win))
        metrics.append(Metric("unattributed_pct", None, "ratio", "insufficient_sample", 0, win))
    cpp = [r["cost_per_1pct"] for r in rows if r["channel"] == "broker" and r["peak_offpeak"] == "all"
           and r["cost_per_1pct"] is not None]
    metrics.append(Metric("cost_per_1pct_median", float(statistics.median(cpp)) if cpp else None, "usd_per_pct",
                          "ok" if cpp else "insufficient_sample", len(cpp), win, "broker channel"))
    metrics.append(Metric("attributed_cost_usd", None if tokens_missing else attributed_cost, "usd",
                          "field_missing" if tokens_missing else "ok", n_attempts, win,
                          f"unknown_token_attempts={n_unknown}"))
    metrics.append(Metric("unpriced_models", len(all_unpriced), "count",
                          "field_missing" if all_unpriced else "ok", len(all_unpriced), win,
                          ", ".join(sorted(all_unpriced))))
    metrics.append(Metric("broker_tokens", n_attempts, "attempts", "field_missing" if tokens_missing else "ok",
                          n_attempts, win, "attempts token columns missing (unmigrated DB)" if tokens_missing else ""))
    metrics.append(Metric("main_chat_coverage", len(main_rows), "hourly_rows",
                          "field_missing" if main_missing else "ok", len(main_rows), win,
                          "main_chat_usage_hourly missing (unmigrated DB)" if main_missing else ""))
    metrics.append(Metric("saturated_scopes", len(saturated_scopes), "count",
                          "quota_saturated" if saturated_scopes else "ok", len(saturated_scopes), win,
                          ", ".join(saturated_scopes)))
    return make_section(1, Q1_TITLE, metrics, rows)


# ---------------------------------------------------------------------------
# T8 — shared helpers for Q2–Q7
# ---------------------------------------------------------------------------

Q2_TITLE = "谁的 Token 使用效率最高？（双轨：自然双路 + 标定题）"
Q3_TITLE = "谁干活最快？（同角色耗时 + 同题配对速度）"
Q4_TITLE = "哪家厂商最大方？（免费提前 Reset 排行）"
Q5_TITLE = "调度参数拍得准不准？（inflight_hold 校准建议）"
Q6_TITLE = "钱和额度浪费在哪里？各订阅值不值？"
Q7_TITLE = "流程与习惯改进有没有生效？"
SECTION_TITLES: Mapping[int, str] = {1: Q1_TITLE, 2: Q2_TITLE, 3: Q3_TITLE, 4: Q4_TITLE, 5: Q5_TITLE, 6: Q6_TITLE,
                                     7: Q7_TITLE}

ANSWERED_BENCH = frozenset({"passed", "quality_fail"})
FAILED_STATUSES = ("failed", "cancelled")
HALFWAY_ERRORS = frozenset({"quota_exceeded", "timeout"})
WEEKS_PER_MONTH = 4.345
KEEP_DELTA_PCT = 2.0
MANUAL_CONFIRM_NOTE = "建议需人工确认（只出建议，绝不自动改写任何配置文件）"
QUANTILE_METHOD = "linear"


class CrossRoleAggregationError(ValueError):
    """Raised when durations of different roles would be aggregated together (Q3 hard rule)."""


def quantile_linear(values: Iterable[float | int | None], q: float) -> float | None:
    """Linear-interpolation quantile (numpy ``method='linear'``); ``None`` for an empty sample."""
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return None
    pos = (len(vals) - 1) * float(q)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)


def _median(values: Iterable[float | None]) -> float | None:
    vals = [float(v) for v in values if v is not None]
    return float(statistics.median(vals)) if vals else None


def _div(a: float | None, b: float | None) -> float | None:
    return a / b if (a is not None and b is not None and b != 0) else None


def _ceil_pct(x: float) -> int:
    return int(math.ceil(x - 1e-9))


def duration_stats(rows: Sequence[Mapping[str, Any]], *, role: str) -> dict[str, Any]:
    """P50/P90 of ``duration`` for exactly one role; any other/missing role raises (never mix roles)."""
    roles = {r.get("role") for r in rows}
    if roles - {role}:
        raise CrossRoleAggregationError(f"duration stats are per role only: expected {role!r}, got {sorted(map(str, roles))}")
    durs = [float(r["duration"]) for r in rows if r.get("duration") is not None]
    return {"role": role, "n": len(durs), "p50": quantile_linear(durs, 0.5), "p90": quantile_linear(durs, 0.9)}


def attempt_tokens_known(row: Any) -> bool:
    """Known usage: ``recorded`` / ``backfilled`` / legacy ``NULL`` status with any token value."""
    if _get(row, "token_status") == "unknown":
        return False
    return any(_get(row, c) is not None for c in TOKEN_COLS)


def _iso_week(ts: float) -> str:
    iso = datetime.fromtimestamp(ts, timezone.utc).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _date_label(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


@dataclass
class _Ctx:
    conn: sqlite3.Connection
    schema: SchemaInfo
    since: float
    until: float
    subs: Subscriptions | None
    peak: PeakWindow
    th: Mapping[str, Any]
    config: Any = None
    _attempts: list[dict[str, Any]] | None = None
    _quota: dict[str, list[Any]] | None = None
    _bench: list[dict[str, Any]] | None = None

    @property
    def win(self) -> tuple[float, float]:
        return (self.since, self.until)

    @property
    def min_n(self) -> int:
        return int(self.th["min_sample_n"])

    def attempts(self) -> list[dict[str, Any]]:
        if self._attempts is None:
            self._attempts = load_attempt_rows(self.conn, self.schema, since=self.since, until=self.until,
                                               subs=self.subs, peak=self.peak)
        return self._attempts

    def quota(self) -> dict[str, list[Any]]:
        if self._quota is None:
            self._quota = load_quota_rows(self.conn, self.schema, since=self.since, until=self.until)
        return self._quota

    def bench(self) -> list[dict[str, Any]]:
        if self._bench is None:
            self._bench = load_benchmark_runs(self.conn, self.schema, since=self.since, until=self.until,
                                              subs=self.subs)
        return self._bench


def load_attempt_rows(
    conn: sqlite3.Connection, schema: SchemaInfo, *, since: float, until: float, subs: Subscriptions | None,
    peak: PeakWindow,
) -> list[dict[str, Any]]:
    """Ended attempts in window, enriched with task role/origin/parent, known-token flag, cost and duration."""
    if not schema.has("attempts", "attempt_id", "task_id", "status", "ended_at"):
        return []
    acols = ("turn_id", "worker_id", "account_id", "driver", "quota_scope_id", "model_id", "effort",
             "config_generation", "running_started_at", "started_at", "error_code", "token_status", *TOKEN_COLS)
    sel = ["a.attempt_id", "a.task_id", "a.status", "a.ended_at"] + [_col(schema, "attempts", c, "a") for c in acols]
    join = ""
    if schema.has("tasks", "task_id"):
        join = " LEFT JOIN tasks t ON t.task_id = a.task_id"
        sel += [_col(schema, "tasks", c, "t") for c in ("role", "origin", "parent_task_id")]
        sel.append("t.model_id AS task_model_id" if "model_id" in schema.cols("tasks") else "NULL AS task_model_id")
    else:
        sel += ["NULL AS role", "NULL AS origin", "NULL AS parent_task_id", "NULL AS task_model_id"]
    out: list[dict[str, Any]] = []
    for r in _cursor(conn).execute(
        f"SELECT {', '.join(sel)} FROM attempts a{join} "
        "WHERE a.ended_at IS NOT NULL AND a.ended_at >= ? AND a.ended_at <= ? ORDER BY a.ended_at, a.attempt_id",
        (since, until),
    ):
        d = dict(r)
        known = attempt_tokens_known(d)
        toks = [int(d[c] or 0) for c in TOKEN_COLS] if known else None
        price = price_for(d.get("model_id"), subs) if known else None
        start = _f(d.get("running_started_at")) or _f(d.get("started_at"))
        end = _f(d.get("ended_at"))
        dur = end - start if (start is not None and end is not None and end >= start) else None
        d.update(
            known=known,
            tokens=toks,
            output=toks[3] if toks else None,
            cost=token_cost(toks, price) if (toks is not None and price is not None) else None,
            unpriced=bool(known and price is None),
            start=start,
            duration=dur,
            peak=peak.is_peak(start) if start is not None else None,
            benchmark=d.get("origin") == BENCHMARK_ORIGIN,
        )
        out.append(d)
    return out


def load_quota_rows(conn: sqlite3.Connection, schema: SchemaInfo, *, since: float, until: float) -> dict[str, list[Any]]:
    if not schema.has("quota_history", "observed_at", "quota_scope_id", "used_7d"):
        return {}
    q = "quota_history"
    cols = ", ".join(_col(schema, q, c) for c in ("id", "driver", "bucket", "resets_7d", "used_5h", "resets_5h"))
    order_id = ", id" if "id" in schema.cols(q) else ""
    by_scope: dict[str, list[Any]] = defaultdict(list)
    for r in _cursor(conn).execute(
        f"SELECT observed_at, quota_scope_id, used_7d, {cols} FROM quota_history "
        f"WHERE observed_at >= ? AND observed_at <= ? ORDER BY quota_scope_id, observed_at{order_id}",
        (since, until),
    ):
        by_scope[str(r["quota_scope_id"])].append(r)
    return dict(by_scope)


def load_benchmark_runs(
    conn: sqlite3.Connection, schema: SchemaInfo, *, since: float, until: float, subs: Subscriptions | None
) -> list[dict[str, Any]]:
    """Benchmark runs in window joined with their attempt (tokens / duration / config generation)."""
    if not schema.has("benchmark_runs", "prompt_sha256", "question_id", "model_id", "status", "started_at"):
        return []
    a_join = schema.has("attempts", "attempt_id") and "attempt_id" in schema.cols("benchmark_runs")
    asel = ", ".join(
        [_col(schema, "attempts", c, "a") for c in ("config_generation", "running_started_at", *TOKEN_COLS)]
        + [_col(schema, "attempts", "token_status", "a"),
           ("a.started_at AS a_started_at" if "started_at" in schema.cols("attempts") else "NULL AS a_started_at"),
           ("a.ended_at AS a_ended_at" if "ended_at" in schema.cols("attempts") else "NULL AS a_ended_at")]
    ) if a_join else ", ".join(f"NULL AS {c}" for c in ("config_generation", "running_started_at", *TOKEN_COLS,
                                                         "token_status", "a_started_at", "a_ended_at"))
    t_join = schema.has("tasks", "task_id", "role")
    sql = (
        f"SELECT b.*, {asel}, {'t.role AS role' if t_join else 'NULL AS role'} FROM benchmark_runs b"
        + (" LEFT JOIN attempts a ON a.attempt_id = b.attempt_id" if a_join else "")
        + (" LEFT JOIN tasks t ON t.task_id = b.task_id" if t_join else "")
        + " WHERE b.started_at >= ? AND b.started_at <= ? ORDER BY b.started_at"
    )
    out: list[dict[str, Any]] = []
    for r in _cursor(conn).execute(sql, (since, until)):
        d = dict(r)
        known = attempt_tokens_known(d)
        toks = [int(d[c] or 0) for c in TOKEN_COLS] if known else None
        price = price_for(d.get("model_id"), subs) if known else None
        start = _f(d.get("running_started_at")) or _f(d.get("a_started_at")) or _f(d.get("started_at"))
        end = _f(d.get("a_ended_at")) or _f(d.get("ended_at"))
        dur = end - start if (start is not None and end is not None and end > start) else None
        d.update(output=toks[3] if toks else None, duration=dur,
                 cost=token_cost(toks, price) if (toks is not None and price is not None) else None,
                 role=d.get("role") or "explore")
        out.append(d)
    return out


def _bench_effective(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Track-B speed: ``implied_speed`` (tok/s), objective ``pass_rate`` and ``effective_output_per_min``."""
    answered = [r for r in runs if r.get("status") in ANSWERED_BENCH]
    passed = sum(1 for r in answered if r.get("status") == "passed")
    pass_rate = passed / len(answered) if answered else None
    speeds = [r["output"] / r["duration"] for r in answered if r.get("output") is not None and r.get("duration")]
    speed = _median(speeds)
    eff = speed * 60.0 * pass_rate if (speed is not None and pass_rate is not None) else None
    return {"n": len(answered), "passed": passed, "pass_rate": pass_rate, "implied_speed": speed,
            "effective_output_per_min": eff}


def _window_intervals(samples: Sequence[Any], used_key: str, resets_key: str) -> list[tuple[float, float, float]]:
    """Reset-aware ``(start, end, delta_pct)`` increments for one window column (5h or 7d, never mixed)."""
    pts = [
        (float(_get(s, "observed_at")), float(_get(s, used_key)), _f(_get(s, resets_key)))
        for s in samples
        if _f(_get(s, "observed_at")) is not None and _f(_get(s, used_key)) is not None
    ]
    out: list[tuple[float, float, float]] = []
    for (a_obs, a_u, a_r), (b_obs, b_u, b_r) in zip(pts, pts[1:]):
        reset = (b_r is not None and a_r is not None and b_r > a_r + RESET_TOL_SECONDS) or (b_u < a_u - EARLY_DROP_PCT)
        out.append((a_obs, b_obs, max(0.0, b_u) if reset else max(0.0, b_u - a_u)))
    return out


def _window_anchor(
    intervals: Sequence[tuple[float, float, float]], attempts: Sequence[Mapping[str, Any]]
) -> float | None:
    """Median USD per 1% over >= 5h segments fully covered by known, priced attempt costs."""
    if not intervals:
        return None
    ends = [iv[1] for iv in intervals]
    cost = [0.0] * len(intervals)
    dirty = [False] * len(intervals)
    for a in attempts:
        end = _f(a.get("ended_at"))
        if end is None:
            continue
        i = bisect_left(ends, end)
        if i < len(intervals) and intervals[i][0] < end <= intervals[i][1]:
            if a.get("cost") is None:
                dirty[i] = True
            else:
                cost[i] += float(a["cost"])
    ratios: list[float] = []
    seg_delta = seg_cost = 0.0
    seg_dirty = False
    seg_start: float | None = None
    for i, (start, end, delta) in enumerate(intervals):
        if seg_start is None:
            seg_start = start
        seg_delta += delta
        seg_cost += cost[i]
        seg_dirty = seg_dirty or dirty[i]
        if end - seg_start >= SEGMENT_MIN_SECONDS or i == len(intervals) - 1:
            if seg_delta >= ANCHOR_MIN_DELTA_PCT and seg_cost > 0 and not seg_dirty:
                ratios.append(seg_cost / seg_delta)
            seg_delta = seg_cost = 0.0
            seg_dirty = False
            seg_start = None
    return float(statistics.median(ratios)) if len(ratios) >= ANCHOR_MIN_SEGMENTS else None


def _scope_meta(ctx: _Ctx) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    quota = ctx.quota()
    accounts = resolve_scope_accounts(ctx.conn, ctx.schema, quota)
    meta: dict[str, tuple[str, str]] = {}
    for sid, rows_ in quota.items():
        meta[sid] = scope_driver_bucket(sid, _get(rows_[0], "driver"), _get(rows_[0], "bucket"))
    return accounts, meta


def _window_type(subs: Subscriptions | None, account_id: str | None) -> str:
    if subs is None or not account_id or account_id not in subs.accounts:
        return "unknown"
    return subs.accounts[account_id].window_type


def _dual_pairs(ctx: _Ctx) -> list[dict[str, Any]]:
    """Natural dual-review parents with exactly two child routes (benchmark excluded on both levels)."""
    conn, schema = ctx.conn, ctx.schema
    if not schema.has("tasks", "task_id", "parent_task_id", "role"):
        return []
    tsel = ", ".join(_col(schema, "tasks", c, "t") for c in ("origin", "created_at", "model_id"))
    bench_sql = benchmark_filter_sql(schema, "t")
    children: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in _cursor(conn).execute(
        f"SELECT t.task_id, t.parent_task_id, t.role, {tsel} FROM tasks t "
        f"WHERE t.parent_task_id IS NOT NULL AND {bench_sql}"
    ):
        created = _f(r["created_at"])
        if created is not None and not (ctx.since <= created <= ctx.until):
            continue
        children[str(r["parent_task_id"])].append(dict(r))
    if not children:
        return []
    bench_parents: set[str] = set()
    if "origin" in schema.cols("tasks"):
        bench_parents = {str(x[0]) for x in conn.execute("SELECT task_id FROM tasks WHERE origin = ?",
                                                         (BENCHMARK_ORIGIN,))}
    final_status: dict[str, str] = {}
    reports: dict[str, dict[str, Any]] = {}
    has_reports: set[str] = set()
    if schema.has("turns", "task_id", "turn_id", "status"):
        for r in _cursor(conn).execute(
            f"SELECT task_id, turn_id, status, {_col(schema, 'turns', 'summary_json')} FROM turns ORDER BY task_id, turn_id"
        ):
            tid = str(r["task_id"])
            final_status[tid] = str(r["status"])
            if tid in children:
                reps = _load_json(r["summary_json"]).get("reports")
                if isinstance(reps, list):
                    has_reports.add(tid)
                    for rep in reps:
                        if isinstance(rep, dict) and rep.get("child_task_id"):
                            reports[str(rep["child_task_id"])] = rep
    by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for a in ctx.attempts():
        by_task[str(a["task_id"])].append(a)

    out: list[dict[str, Any]] = []
    for pid, kids in sorted(children.items()):
        if pid in bench_parents or len(kids) != 2:
            continue
        routes = []
        for k in kids:
            cid = str(k["task_id"])
            atts = by_task.get(cid, [])
            rep = reports.get(cid, {})
            last = atts[-1] if atts else {}
            known = [a for a in atts if a["known"]]
            completed = [a for a in atts if a["status"] == "completed"]
            routes.append({
                "task_id": cid,
                "role": k["role"],
                "model": last.get("model_id") or rep.get("model_id") or k.get("model_id") or "<unknown>",
                "status": final_status.get(cid) or last.get("status") or "unknown",
                "cost": (sum(a["cost"] for a in known) if known and all(a["cost"] is not None for a in known)
                         else None),
                "output": sum(a["output"] for a in known) if known else None,
                "duration": completed[-1]["duration"] if completed else None,
                "verdict": rep.get("review_verdict") if pid in has_reports else None,
            })
        routes.sort(key=lambda r: (str(r["model"]), r["task_id"]))
        out.append({"parent": pid, "a": routes[0], "b": routes[1], "has_reports": pid in has_reports})
    return out


def _pair_groups(pairs: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str], list[Mapping[str, Any]]]:
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for p in pairs:
        groups[(str(p["a"]["model"]), str(p["b"]["model"]))].append(p)
    return groups


def _verdict_stats(valid: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    judged = [p for p in valid if p["has_reports"] and p["a"]["verdict"] and p["b"]["verdict"]]
    missing = len(valid) - len(judged)
    rate = (sum(1 for p in judged if p["a"]["verdict"] != p["b"]["verdict"]) / len(judged)) if judged else None
    label = HISTORICAL_MISSING_DISPLAY if (rate is None and missing) else ""
    return {"disagree_rate": rate, "n_verdict_pairs": len(judged), "n_verdict_missing": missing,
            "verdict_label": label}


def _peak_label(flag: bool | None) -> str:
    return "peak" if flag else "offpeak"


# ---------------------------------------------------------------------------
# Q2 — efficiency & quality (dual track)
# ---------------------------------------------------------------------------


def _q2_row(**kw: Any) -> dict[str, Any]:
    base = {k: None for k in ("track", "pair_key", "prompt_sha256", "model_a", "model_b", "n_pairs", "cost_ratio",
                              "output_ratio", "disagree_rate", "fail_rate_a", "fail_rate_b", "segment")}
    base["weak_evidence"] = False
    base.update(kw)
    return base


def compute_q2(ctx: _Ctx) -> Section:
    win, min_pair, min_n = ctx.win, int(ctx.th["min_pair_n"]), ctx.min_n
    rows: list[dict[str, Any]] = []
    pairs = _dual_pairs(ctx)
    covered: set[tuple[str, str]] = set()
    total_pairs = total_missing = 0
    for (ma, mb), plist in sorted(_pair_groups(pairs).items()):
        role = plist[0]["a"]["role"]
        for p in plist:
            covered |= {(p["a"]["role"], str(p["a"]["model"])), (p["b"]["role"], str(p["b"]["model"]))}
        valid = [p for p in plist if p["a"]["status"] == "completed" and p["b"]["status"] == "completed"]
        cost_pairs = [p for p in valid if p["a"]["cost"] is not None and p["b"]["cost"] is not None]
        out_pairs = [p for p in valid if p["a"]["output"] is not None and p["b"]["output"] is not None]
        vs = _verdict_stats(valid)
        total_pairs += len(valid)
        total_missing += vs["n_verdict_missing"]
        n_kids = len(plist)
        rows.append(_q2_row(
            track="A", pair_key=f"{ma}|{mb}", model_a=ma, model_b=mb, role=role, n_pairs=len(valid),
            n_cost_pairs=len(cost_pairs),
            cost_ratio=_div(sum(p["a"]["cost"] for p in cost_pairs), sum(p["b"]["cost"] for p in cost_pairs))
            if cost_pairs else None,
            output_ratio=_div(sum(p["a"]["output"] for p in out_pairs), sum(p["b"]["output"] for p in out_pairs))
            if out_pairs else None,
            **vs,
            n_children_a=n_kids, n_children_b=n_kids,
            fail_rate_a=sum(1 for p in plist if p["a"]["status"] in FAILED_STATUSES) / n_kids,
            fail_rate_b=sum(1 for p in plist if p["b"]["status"] in FAILED_STATUSES) / n_kids,
            segment="all",
            status="insufficient_sample" if len(valid) < min_pair else "ok",
        ))

    # weak evidence: (role, model) without natural dual pairs, benchmark excluded, same role + same period
    pool = [a for a in ctx.attempts() if not a["benchmark"] and a.get("parent_task_id") is None and a.get("role")]
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for a in pool:
        for po in ("all", _peak_label(a["peak"]) if a["peak"] is not None else None):
            if po:
                groups[(str(a["role"]), str(a.get("model_id")), po)].append(a)
    role_medians: dict[tuple[str, str], float | None] = {}
    for (role, model, po), atts in groups.items():
        role_medians.setdefault((role, po), _median(
            x["cost"] for (r2, _m, p2), lst in groups.items() if r2 == role and p2 == po
            for x in lst if x["status"] == "completed"))
    for (role, model, po), atts in sorted(groups.items()):
        if (role, model) in covered:
            continue
        done = [a for a in atts if a["status"] == "completed"]
        med_cost = _median(a["cost"] for a in done)
        rows.append(_q2_row(
            track="A", weak_evidence=True, model_a=model, role=role, peak_offpeak=po, segment=po,
            n=len(done), n_unknown=sum(1 for a in done if not a["known"]),
            median_cost_usd=med_cost, median_output_tokens=_median(a["output"] for a in done),
            fail_rate_a=sum(1 for a in atts if a["status"] in FAILED_STATUSES) / len(atts),
            role_period_median_cost_usd=role_medians.get((role, po)),
            cost_vs_role_median=_div(med_cost, role_medians.get((role, po))),
            status="insufficient_sample" if len(done) < min_n else "ok",
            note="weak evidence: same role + same period distribution, not a controlled pair",
        ))

    # track B: benchmark, same prompt_sha256 only, segmented by cli / effort / config generation
    bench = ctx.bench()
    min_weeks = int(ctx.th["min_trend_periods"])
    series: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in bench:
        seg = f"cli={r.get('cli_version')}|effort={r.get('effort')}|gen={r.get('config_generation')}"
        series[(str(r["prompt_sha256"]), str(r["question_id"]), str(r["model_id"]), seg)].append(r)
    n_trend_ok = 0
    for (sha, qid, model, seg), runs in sorted(series.items()):
        answered = [r for r in runs if r["status"] in ANSWERED_BENCH]
        weeks: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in answered:
            weeks[_iso_week(float(r["started_at"]))].append(r)
        weekly = [{"week": w, "n": len(rs), "pass_rate": sum(1 for x in rs if x["status"] == "passed") / len(rs),
                   "median_cost_usd": _median(x["cost"] for x in rs)} for w, rs in sorted(weeks.items())]
        ok = len(weeks) >= min_weeks
        n_trend_ok += int(ok)
        rows.append(_q2_row(
            track="B", prompt_sha256=sha, question_id=qid, model_a=model, segment=seg, n_weeks=len(weeks),
            n_runs=len(answered), n_skipped=sum(1 for r in runs if r["status"] == "skipped"),
            n_not_answered=sum(1 for r in runs if r["status"] not in ANSWERED_BENCH and r["status"] != "skipped"),
            pass_rate=(sum(1 for r in answered if r["status"] == "passed") / len(answered)) if answered else None,
            median_cost_usd=_median(r["cost"] for r in answered), weekly=weekly,
            status="ok" if ok else "insufficient_sample",
        ))

    bench_missing = "benchmark_runs" not in ctx.schema.tables
    metrics = [
        Metric("track_a_pairs", total_pairs, "pairs", "ok" if total_pairs >= min_pair else "insufficient_sample",
               total_pairs, win, f"min_pair_n={min_pair}"),
        Metric("track_a_verdict_historical_missing", total_missing, "pairs", "ok", total_missing, win,
               HISTORICAL_MISSING_DISPLAY if total_missing else ""),
        Metric("track_b_series_ok", n_trend_ok, "series",
               "field_missing" if bench_missing else ("ok" if n_trend_ok else "insufficient_sample"),
               len(series), win, f"same prompt_sha256 only; min_weeks={min_weeks}"),
    ]
    return make_section(2, Q2_TITLE, metrics, rows)


# ---------------------------------------------------------------------------
# Q3 — speed
# ---------------------------------------------------------------------------


def compute_q3(ctx: _Ctx) -> Section:
    win, min_n, min_pair = ctx.win, ctx.min_n, int(ctx.th["min_pair_n"])
    rows: list[dict[str, Any]] = []
    pool = [a for a in ctx.attempts()
            if not a["benchmark"] and a["status"] == "completed" and a["duration"] is not None and a.get("role")]
    by_role: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for a in pool:
        by_role[str(a["role"])].append(a)
    for role, ratts in sorted(by_role.items()):
        by_model: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for a in ratts:
            by_model[str(a.get("model_id"))].append(a)
        for model, matts in sorted(by_model.items()):
            stats = {po: duration_stats([a for a in matts if po == "all" or (a["peak"] is not None
                                                                              and _peak_label(a["peak"]) == po)],
                                        role=role) for po in ("all", "peak", "offpeak")}
            for po, st in stats.items():
                if po != "all" and not st["n"]:
                    continue
                row = {"kind": "role_duration", "role": role, "model_id": model, "peak_offpeak": po, **st,
                       "unit": "seconds", "status": "insufficient_sample" if st["n"] < min_n else "ok"}
                if po == "all":
                    row["peak_offpeak_p50_ratio"] = _div(stats["peak"]["p50"], stats["offpeak"]["p50"])
                rows.append(row)

    # paired speed — natural dual pairs (no pass rate: agreement is never a per-route pass rate)
    pairs = _dual_pairs(ctx)
    n_dual = 0
    for (ma, mb), plist in sorted(_pair_groups(pairs).items()):
        valid = [p for p in plist if p["a"]["status"] == "completed" and p["b"]["status"] == "completed"]
        speed = [p for p in valid if all(p[k]["output"] is not None and p[k]["duration"] for k in ("a", "b"))]
        if not valid:
            continue
        n_dual += len(speed)
        sa = [p["a"]["output"] / p["a"]["duration"] for p in speed]
        sb = [p["b"]["output"] / p["b"]["duration"] for p in speed]
        rows.append({
            "kind": "paired_speed", "source": "dual", "role": plist[0]["a"]["role"], "model_a": ma, "model_b": mb,
            "pair_key": f"{ma}|{mb}", "n_pairs": len(speed), "implied_speed_a": _median(sa),
            "implied_speed_b": _median(sb), "speed_ratio": _median(x / y for x, y in zip(sa, sb) if y),
            "disagree_rate": _verdict_stats(valid)["disagree_rate"], "pass_rate": None,
            "effective_output_per_min": None, "tokens_per_second_stream": None, "unit": "tokens_per_second",
            "status": "insufficient_sample" if len(speed) < min_pair else "ok",
            "note": "effective_output_per_min only on benchmark (objective pass_rate); stream speed field_missing",
        })

    # paired speed — benchmark (objective pass rate)
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in ctx.bench():
        groups[(str(r["prompt_sha256"]), str(r["question_id"]), str(r["model_id"]))].append(r)
    for (sha, qid, model), runs in sorted(groups.items()):
        eff = _bench_effective(runs)
        if not eff["n"]:
            continue
        roles = {r["role"] for r in runs}
        rows.append({
            "kind": "paired_speed", "source": "benchmark", "role": roles.pop() if len(roles) == 1 else "explore",
            "prompt_sha256": sha, "question_id": qid, "model_a": model, "model_b": None, **eff,
            "tokens_per_second_stream": None, "unit": "tokens_per_second",
            "status": "insufficient_sample" if eff["n"] < min_pair else "ok",
        })

    metrics = [
        Metric("role_duration_attempts", len(pool), "attempts", "ok" if len(pool) >= min_n else "insufficient_sample",
               len(pool), win, "benchmark excluded; per-role only (cross-role aggregation is rejected)"),
        Metric("dual_speed_pairs", n_dual, "pairs", "ok" if n_dual >= min_pair else "insufficient_sample", n_dual,
               win),
        Metric("tokens_per_second_stream", None, "tokens_per_second", "field_missing", 0, win,
               "per-message stream timing not collected"),
    ]
    return make_section(3, Q3_TITLE, metrics, rows)


# ---------------------------------------------------------------------------
# Q4 — generosity ranking
# ---------------------------------------------------------------------------


def compute_q4(ctx: _Ctx) -> Section:
    win = ctx.win
    quota = ctx.quota()
    if not quota:
        status = "field_missing" if "quota_history" not in ctx.schema.tables else "insufficient_sample"
        return make_section(4, Q4_TITLE, [Metric("confirmed_early_resets", 0, "events", status, 0, win)], [])
    accounts, meta = _scope_meta(ctx)
    flat = [r for sid in sorted(quota) for r in quota[sid]]
    det = detect_early_resets(flat, ctx.subs, scope_accounts=accounts)
    by_scope: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ev in det["events"]:
        by_scope[ev["scope"]].append(ev)
    min_conf = int(ctx.th["min_early_reset_confirmed"])
    confirmed_total = sum(1 for ev in det["events"] if ev["counts_for_generosity"])
    enough = confirmed_total >= min_conf
    rows: list[dict[str, Any]] = []
    for sid in sorted(quota):
        acct = accounts.get(sid)
        grayed = sid in det["grayed_scopes"]
        evs = by_scope.get(sid, [])
        counted = [e for e in evs if e["counts_for_generosity"]]
        rows.append({
            "driver": meta[sid][0], "scope": sid, "account_id": acct,
            "window_type": det["grayed_scopes"].get(sid) or _window_type(ctx.subs, acct),
            "early_clear_count": sum(1 for e in counted if e["kind"] == "early_clear"),
            "partial_refill_count": sum(1 for e in counted if e["kind"] == "partial_refill"),
            "gifted_pct_total": sum(e["gifted_pct"] for e in counted),
            "last_event_at": max((e["observed_at"] for e in counted), default=None),
            "pending_count": sum(1 for e in evs if e["status"] == "pending" and e["kind"] in GENEROSITY_KINDS),
            "plan_change_count": sum(1 for e in evs if e["kind"] == "plan_change"),
            "normal_reset_count": sum(1 for e in evs if e["kind"] == "normal_reset"),
            "grayed": grayed, "rank": None,
            "status": "field_missing" if grayed else ("ok" if enough else "insufficient_sample"),
            "note": "window_type != weekly -> grayed" if grayed else "",
        })
    if enough:
        ranked = sorted((r for r in rows if not r["grayed"]), key=lambda r: (-r["gifted_pct_total"], r["scope"]))
        for i, r in enumerate(ranked, 1):
            r["rank"] = i
    metrics = [
        Metric("confirmed_early_resets", confirmed_total, "events", "ok" if enough else "insufficient_sample",
               confirmed_total, win, f"ranking requires >= {min_conf} confirmed events"),
        Metric("grayed_scopes", len(det["grayed_scopes"]), "scopes", "ok", len(det["grayed_scopes"]), win,
               ", ".join(sorted(det["grayed_scopes"]))),
    ]
    return make_section(4, Q4_TITLE, metrics, rows)


# ---------------------------------------------------------------------------
# Q5 — dispatch parameter calibration (suggestions only)
# ---------------------------------------------------------------------------


def _scope_anchors(ctx: _Ctx) -> dict[str, dict[str, Any]]:
    """Per scope: 7d and 5h USD-per-1% anchors computed strictly separately (no cross-window fallback)."""
    quota = ctx.quota()
    accounts, meta = _scope_meta(ctx)
    by_scope: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for a in ctx.attempts():  # all broker attempts consume quota (benchmark included for the anchor)
        by_scope[str(a.get("quota_scope_id"))].append(a)
    ref = ctx.th.get("cost_per_1pct_ref")
    out: dict[str, dict[str, Any]] = {}
    for sid, samples in quota.items():
        key = "%s:%s" % meta[sid]
        k7 = _ref_anchor(ref, (sid, key, accounts.get(sid)))
        src7 = "ref" if k7 is not None else None
        if k7 is None:
            k7 = _window_anchor(_window_intervals(samples, "used_7d", "resets_7d"), by_scope.get(sid, []))
            src7 = "median" if k7 is not None else None
        has_5h = any((_f(_get(s, "used_5h")) or 0.0) > 0 for s in samples)
        k5 = _window_anchor(_window_intervals(samples, "used_5h", "resets_5h"), by_scope.get(sid, [])) if has_5h else None
        out[sid] = {"k7": k7, "k7_source": src7, "k5": k5, "has_5h": has_5h}
    return out


def _current_holds(config: Any, worker_id: str | None) -> tuple[float | None, float | None]:
    workers = getattr(config, "workers", None)
    accounts = getattr(config, "accounts", None)
    if not isinstance(workers, Mapping) or not isinstance(accounts, Mapping) or worker_id not in workers:
        return None, None
    w = workers[worker_id]
    acct = accounts.get(w.account)
    if acct is None:
        return None, None
    h5, h7 = _router.resolve_inflight_hold_pcts(acct, w.quota_bucket, w)
    return float(h5), float(h7)


def _recommend(delta: float | None, *, n: int, min_n: int, unknown_flag: bool) -> str:
    if delta is None or abs(delta) < KEEP_DELTA_PCT or n < min_n or unknown_flag:
        return "keep"
    return "raise" if delta > 0 else "lower"


def compute_q5(ctx: _Ctx) -> Section:
    win, min_n = ctx.win, ctx.min_n
    gray = float(ctx.th["unknown_ratio_gray"])
    anchors = _scope_anchors(ctx)
    natural = [a for a in ctx.attempts() if not a["benchmark"]]
    groups: dict[tuple[str, str], dict[str, list[dict[str, Any]]]] = defaultdict(lambda: {"done": [], "waste": []})
    for a in natural:
        key = (str(a.get("model_id")), str(a.get("role")))
        if a["status"] == "completed":
            groups[key]["done"].append(a)
        elif a["status"] == "cancelled" or (a["status"] == "failed" and a.get("error_code") in HALFWAY_ERRORS):
            groups[key]["waste"].append(a)
    rows: list[dict[str, Any]] = []
    has_config = isinstance(getattr(ctx.config, "workers", None), Mapping)
    tot_known = tot_unknown = 0
    for (model, role), g in sorted(groups.items()):
        done, waste = g["done"], g["waste"]
        known = [a for a in done if a["known"]]
        unknown = len(done) - len(known)
        n = len(known)
        tot_known += n
        tot_unknown += unknown
        ratio = unknown / len(done) if done else None
        unknown_flag = ratio is not None and ratio > gray
        costs = [a["cost"] for a in known if a["cost"] is not None]
        outs = [a["output"] for a in known]
        task_cost: dict[str, float] = defaultdict(float)
        for a in known:
            if a["cost"] is not None:
                task_cost[str(a["task_id"])] += a["cost"]
        need7: list[float] = []
        need5: list[float] = []
        scopes = Counter(str(a.get("quota_scope_id")) for a in done + waste)
        any_5h = any(anchors.get(s, {}).get("has_5h") for s in scopes)
        for a in known:
            anc = anchors.get(str(a.get("quota_scope_id")), {})
            if a["cost"] is None:
                continue
            if anc.get("k7"):
                need7.append(a["cost"] / anc["k7"])
            if anc.get("k5"):
                need5.append(a["cost"] / anc["k5"])
        dom_scope = scopes.most_common(1)[0][0] if scopes else None
        dom_anc = anchors.get(dom_scope or "", {})
        workers = Counter(str(a.get("worker_id")) for a in done + waste)
        dom_worker = workers.most_common(1)[0][0] if workers else None
        cur5, cur7 = _current_holds(ctx.config, dom_worker)
        p90_5 = quantile_linear(need5, 0.9)
        p95_7 = quantile_linear(need7, 0.95)
        sug5 = _ceil_pct(p90_5) if (p90_5 is not None and any_5h) else None
        sug7 = _ceil_pct(p95_7) if p95_7 is not None else None
        d5 = float(sug5 - cur5) if (sug5 is not None and cur5 is not None) else None
        d7 = float(sug7 - cur7) if (sug7 is not None and cur7 is not None) else None
        rec5 = _recommend(d5, n=n, min_n=min_n, unknown_flag=unknown_flag)
        rec7 = _recommend(d7, n=n, min_n=min_n, unknown_flag=unknown_flag)
        rec = "raise" if "raise" in (rec5, rec7) else ("lower" if "lower" in (rec5, rec7) else "keep")
        status_5h = ("field_missing" if not any_5h else ("ok" if sug5 is not None else "insufficient_sample"))
        status_7d = "ok" if sug7 is not None else "insufficient_sample"
        flags = [status_7d]
        if n < min_n or unknown_flag:
            flags.append("insufficient_sample")
        if not has_config:
            flags.append("field_missing")
        w_known = [a for a in waste if a["known"]]
        rows.append({
            "model_id": model, "role": role, "n": n, "unknown_count": unknown, "unknown_ratio": ratio,
            "unknown_ratio_flag": unknown_flag, "quantile_method": QUANTILE_METHOD,
            "p50_cost_usd": quantile_linear(costs, 0.5), "p90_cost_usd": quantile_linear(costs, 0.9),
            "p95_cost_usd": quantile_linear(costs, 0.95),
            "p50_output_tokens": quantile_linear(outs, 0.5), "p90_output_tokens": quantile_linear(outs, 0.9),
            "p95_output_tokens": quantile_linear(outs, 0.95),
            "task_p50_cost_usd": quantile_linear(task_cost.values(), 0.5),
            "task_p90_cost_usd": quantile_linear(task_cost.values(), 0.9),
            "scope": dom_scope, "worker_id": dom_worker,
            "cost_per_1pct_7d": dom_anc.get("k7"), "cost_per_1pct_7d_source": dom_anc.get("k7_source"),
            "cost_per_1pct_5h": dom_anc.get("k5") if any_5h else None,
            "need_7d_n": len(need7), "need_5h_n": len(need5) if any_5h else 0,
            "p90_need_5h_pct": p90_5 if any_5h else None, "p95_need_7d_pct": p95_7,
            "need_5h_basis": "used_5h/resets_5h" if (any_5h and need5) else None,
            "need_7d_basis": "used_7d/resets_7d" if need7 else None,
            "current_5h": cur5, "current_7d": cur7, "suggest_5h": sug5, "suggest_7d": sug7,
            "delta_5h": d5, "delta_7d": d7, "recommendation_5h": rec5, "recommendation_7d": rec7,
            "recommendation": rec, "status_5h": status_5h, "status_7d": status_7d,
            "waste_extracted_n": len(w_known),
            "waste_extracted_cost_usd": sum(a["cost"] for a in w_known if a["cost"] is not None),
            "waste_unknown_n": len(waste) - len(w_known),
            "status": worst_status(flags),
            "note": MANUAL_CONFIRM_NOTE,
        })
    total = tot_known + tot_unknown
    overall_ratio = tot_unknown / total if total else None
    metrics = [
        Metric("groups", len(rows), "model_role", "ok" if rows else "insufficient_sample", len(rows), win,
               "benchmark excluded; attempt granularity"),
        Metric("unknown_ratio", overall_ratio, "ratio",
               "insufficient_sample" if (overall_ratio is None or overall_ratio > gray) else "ok", total, win,
               "unknown usage counted separately, never as 0"),
        Metric("current_values", None, "", "ok" if has_config else "field_missing", 0, win,
               "router.resolve_inflight_hold_pcts" if has_config else "broker config not provided"),
        Metric("manual_confirmation", None, "", "ok", 0, win, MANUAL_CONFIRM_NOTE),
    ]
    return make_section(5, Q5_TITLE, metrics, rows)


# ---------------------------------------------------------------------------
# Q6 — waste structure & ROI
# ---------------------------------------------------------------------------


def _context_snowball(ctx: _Ctx) -> list[dict[str, Any]]:
    schema = ctx.schema
    if not schema.has("turns", "task_id", "turn_id", "summary_json") or not schema.has("tasks", "task_id", "role"):
        return []
    wsql, params = _window_sql(_turn_time_expr(schema), ctx.since, ctx.until)
    per_task: dict[str, list[tuple[int, float]]] = defaultdict(list)
    roles: dict[str, str] = {}
    for r in _cursor(ctx.conn).execute(
        "SELECT u.task_id, u.turn_id, u.summary_json, t.role FROM turns u JOIN tasks t ON t.task_id = u.task_id "
        f"WHERE {benchmark_filter_sql(schema, 't')} AND {wsql} ORDER BY u.task_id, u.turn_id",
        params,
    ):
        sc = _load_json(r["summary_json"]).get("session_context")
        tok = _f(sc.get("latest_context_tokens")) if isinstance(sc, dict) else None
        if tok is not None:
            per_task[str(r["task_id"])].append((int(r["turn_id"]), tok))
            roles[str(r["task_id"])] = str(r["role"])
    growth: dict[str, list[tuple[float, float | None]]] = defaultdict(list)
    for tid, seq in per_task.items():
        for (t1, v1), (t2, v2) in zip(seq, seq[1:]):
            if t2 == t1 + 1:
                growth[roles[tid]].append((v2 - v1, _div(v2, v1)))
    out = []
    for role, gs in sorted(growth.items()):
        out.append({"kind": "context_snowball", "role": role, "n_turn_pairs": len(gs),
                    "median_growth_tokens": _median(g for g, _ in gs),
                    "p90_growth_tokens": quantile_linear([g for g, _ in gs], 0.9),
                    "median_growth_ratio": _median(r for _, r in gs),
                    "status": "insufficient_sample" if len(gs) < ctx.min_n else "ok"})
    return out


def _scope_quota_row(ctx: _Ctx, sid: str, samples: Sequence[Any], acct: str | None, driver: str) -> dict[str, Any]:
    wtype = _window_type(ctx.subs, acct)
    sat_pct, sat_n = float(ctx.th["saturation_used_pct"]), int(ctx.th["saturation_streak"])
    pts = [(float(_get(s, "observed_at")), float(_get(s, "used_7d")), _f(_get(s, "resets_7d")))
           for s in samples if _f(_get(s, "used_7d")) is not None]
    idle = sum(b[0] - a[0] for a, b in zip(pts, pts[1:]) if a[1] >= sat_pct) / 3600.0
    saturated = max_saturation_streak(samples, sat_pct) >= sat_n
    resets = [i + 1 for i, (a, b) in enumerate(zip(pts, pts[1:]))
              if (a[2] is not None and b[2] is not None and b[2] > a[2] + RESET_TOL_SECONDS)
              or b[1] < a[1] - EARLY_DROP_PCT]
    weekly = wtype == "weekly"
    wastes = [100.0 - pts[i - 1][1] for i in resets] if weekly else []
    eta = rate = eta_at = None
    fills_before_reset = None
    if weekly and pts and not saturated:
        cycle = pts[(resets[-1] if resets else 0):]
        cycle = [p for p in cycle if p[0] >= cycle[-1][0] - 7 * 86400.0]
        if len(cycle) >= 2 and cycle[-1][0] > cycle[0][0]:
            burned = sum(max(0.0, b[1] - a[1]) for a, b in zip(cycle, cycle[1:]))
            rate = burned / ((cycle[-1][0] - cycle[0][0]) / 3600.0)
            if rate > 0:
                eta = max(0.0, 100.0 - cycle[-1][1]) / rate
                eta_at = cycle[-1][0] + eta * 3600.0
                fills_before_reset = (eta_at < cycle[-1][2]) if cycle[-1][2] is not None else None
    if not weekly:
        status, note = "field_missing", f"window_type={wtype} -> reset waste / burn-down grayed"
    elif saturated:
        status, note = "quota_saturated", "saturated: no 'about to fill' forecast"
    else:
        status, note = ("ok" if eta is not None else "insufficient_sample"), ""
    return {
        "kind": "quota_scope", "scope": sid, "driver": driver, "account_id": acct, "window_type": wtype,
        "latest_used_7d": pts[-1][1] if pts else None, "reset_count": len(resets) if weekly else None,
        "reset_waste_pct": (sum(wastes) / len(wastes)) if wastes else None,
        "idle_hours_after_saturation": idle, "saturated": saturated,
        "burn_rate_pct_per_hour": rate, "eta_to_full_hours": eta, "eta_to_full_at": eta_at,
        "fills_before_reset": fills_before_reset, "status": status, "note": note,
    }


def _main_chat_rows(ctx: _Ctx) -> list[Any]:
    schema = ctx.schema
    if not schema.has("main_chat_usage_hourly", "hour_bucket", "scope_key", "model", "origin", *TOKEN_COLS):
        return []
    return _cursor(ctx.conn).execute(
        f"SELECT hour_bucket, scope_key, model, origin, {', '.join(TOKEN_COLS)}, "
        f"{_col(schema, 'main_chat_usage_hourly', 'events')} FROM main_chat_usage_hourly "
        "WHERE hour_bucket >= ? AND hour_bucket <= ?",
        (ctx.since, ctx.until),
    ).fetchall()


def compute_q6(ctx: _Ctx) -> Section:
    win, min_n = ctx.win, ctx.min_n
    atts = ctx.attempts()
    rows: list[dict[str, Any]] = []
    bench_cost = sum(a["cost"] for a in atts if a["benchmark"] and a["cost"] is not None)
    natural = [a for a in atts if not a["benchmark"]]
    failed = [a for a in natural if a["status"] in FAILED_STATUSES]
    failed_cost = sum(a["cost"] for a in failed if a["cost"] is not None)
    failed_unknown = sum(1 for a in failed if not a["known"])

    empties = extract_empty_patches(ctx.conn, since=ctx.since, until=ctx.until)
    empty_keys = {(e["task_id"], e["turn_id"]) for e in empties if e["empty_patch"]}
    empty_cost = sum(a["cost"] for a in natural if a["cost"] is not None
                     and (str(a["task_id"]), int(a.get("turn_id") or 0)) in empty_keys)
    empty_rate = len(empty_keys) / len(empties) if empties else None
    rows.extend(_context_snowball(ctx))

    accounts, meta = _scope_meta(ctx)
    for sid, samples in sorted(ctx.quota().items()):
        rows.append(_scope_quota_row(ctx, sid, samples, accounts.get(sid), meta[sid][0]))

    # ROI: all channels of an account (broker + main chat), benchmark excluded, claude:fable merged once
    acct_keys: dict[str, set[str]] = defaultdict(set)
    for a in atts:
        if a.get("account_id") and a.get("quota_scope_id"):
            drv, bkt = scope_driver_bucket(str(a["quota_scope_id"]), a.get("driver"))
            acct_keys[str(a["account_id"])] |= set(_main_scope_keys(drv, bkt))
    owners: Counter[str] = Counter(k for keys in acct_keys.values() for k in keys)
    main_rows = _main_chat_rows(ctx)
    acct_ids = sorted({str(a["account_id"]) for a in natural if a.get("account_id")}
                      | set((ctx.subs.accounts if ctx.subs is not None else {}).keys()))
    first_ts = min([a["ended_at"] for a in natural] + [float(r["hour_bucket"]) for r in main_rows], default=None)
    span_start = ctx.since if ctx.since > 0 else (first_ts if first_ts is not None else ctx.since)
    days = max((ctx.until - span_start) / 86400.0, 1.0 / 24)
    for acct in acct_ids:
        mine = [a for a in natural if a.get("account_id") == acct]
        broker_cost = sum(a["cost"] for a in mine if a["cost"] is not None)
        unpriced = sorted({str(a.get("model_id")) for a in mine if a["unpriced"]})
        keys = {k for k in acct_keys.get(acct, set()) if owners[k] == 1}
        shared = sorted(k for k in acct_keys.get(acct, set()) if owners[k] > 1)
        main_cost = 0.0
        for r in main_rows:
            if r["scope_key"] in keys and r["origin"] in MAIN_CHAT_CHANNELS:
                agg = _main_agg(r, ctx.subs)
                main_cost += agg.cost
                unpriced += sorted(agg.unpriced)
        total = broker_cost + main_cost
        weekly = total * 7.0 / days
        sub = ctx.subs.accounts.get(acct) if ctx.subs is not None else None
        monthly = sub.monthly_cost_usd if sub is not None else None
        roi = weekly * WEEKS_PER_MONTH / monthly if monthly else None
        rows.append({
            "kind": "roi", "account_id": acct, "plan": sub.plan if sub else None, "monthly_cost_usd": monthly,
            "broker_cost_usd": broker_cost, "main_chat_cost_usd": main_cost, "api_equiv_usd": total,
            "weekly_api_equiv_usd": weekly, "roi": roi, "main_chat_keys": sorted(keys),
            "unknown_attempts": sum(1 for a in mine if not a["known"]), "unpriced_models": sorted(set(unpriced)),
            "status": "field_missing" if (roi is None or unpriced) else "ok",
            "note": ("subscription/monthly cost missing" if roi is None else "")
            + (f"; shared main-chat keys not attributed: {shared}" if shared else ""),
        })

    snow = [r for r in rows if r["kind"] == "context_snowball"]
    metrics = [
        Metric("benchmark_cost", bench_cost, "usd", "ok", sum(1 for a in atts if a["benchmark"]), win,
               "calibration overhead, listed separately"),
        Metric("failed_cost", failed_cost, "usd", "ok", len(failed), win, "failed/cancelled, extracted usage only"),
        Metric("unknown_cost_count", failed_unknown, "attempts", "ok", failed_unknown, win,
               "failed/cancelled with unknown usage (never 0)"),
        Metric("empty_patch_rate", empty_rate, "ratio",
               "insufficient_sample" if len(empties) < min_n else "ok", len(empties), win),
        Metric("empty_patch_cost", empty_cost, "usd", "ok", len(empty_keys), win),
        Metric("context_snowball_median_growth", _median(r["median_growth_tokens"] for r in snow), "tokens",
               "ok" if sum(r["n_turn_pairs"] for r in snow) >= min_n else "insufficient_sample",
               sum(r["n_turn_pairs"] for r in snow), win),
    ]
    return make_section(6, Q6_TITLE, metrics, rows)


# ---------------------------------------------------------------------------
# Q7 — process & habit changes
# ---------------------------------------------------------------------------


def _segmenter(ctx: _Ctx) -> tuple[str, Any]:
    """Milestone dates (preferred) or ``config_generation`` change points -> segment labeller."""
    dates = sorted({m.date for m in (ctx.subs.milestones if ctx.subs is not None else ()) if m.date is not None})
    if dates:
        def by_time(ts: float | None, _gen: Any = None) -> str | None:
            if ts is None:
                return None
            latest = None
            for d in dates:
                if d <= ts:
                    latest = d
            return f"before:{_date_label(dates[0])}" if latest is None else f"from:{_date_label(latest)}"
        return "milestones", by_time
    firsts: dict[Any, float] = {}
    for a in ctx.attempts():
        gen = a.get("config_generation")
        if gen is not None and a.get("start") is not None:
            firsts[gen] = min(firsts.get(gen, a["start"]), a["start"])
    starts = sorted((t, g) for g, t in firsts.items())

    def by_gen(ts: float | None, gen: Any = None) -> str | None:
        if gen is not None:
            return f"config_generation:{gen}"
        if ts is None or not starts:
            return None
        cur = starts[0][1]
        for t, g in starts:
            if t <= ts:
                cur = g
        return f"config_generation:{cur}"
    return "config_generation", by_gen


def compute_q7(ctx: _Ctx) -> Section:
    win, min_n = ctx.win, ctx.min_n
    rows: list[dict[str, Any]] = []
    adopt = extract_start_new_task_adoptions(ctx.conn, since=ctx.since, until=ctx.until)
    c = adopt["counts"]
    rows.append({"kind": "adoption", **c, "adoption_rate": adopt["adoption_rate"],
                 "status": "insufficient_sample" if c["suggested"] < min_n else "ok"})

    source, seg_of = _segmenter(ctx)
    natural = [a for a in ctx.attempts() if not a["benchmark"] and a["status"] == "completed" and a.get("role")]
    seg_role: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    turn_seg: dict[tuple[str, int], str] = {}
    for a in natural:
        seg = seg_of(a["start"], a.get("config_generation"))
        if seg is None:
            continue
        seg_role[(seg, str(a["role"]))].append(a)
        turn_seg[(str(a["task_id"]), int(a.get("turn_id") or 0))] = seg
    empties = extract_empty_patches(ctx.conn, since=ctx.since, until=ctx.until)
    emp_by_seg: dict[str, list[bool]] = defaultdict(list)
    for e in empties:
        seg = turn_seg.get((e["task_id"], e["turn_id"]))
        if seg is not None:
            emp_by_seg[seg].append(bool(e["empty_patch"]))
    for (seg, role), lst in sorted(seg_role.items()):
        speeds = [a["output"] / a["duration"] for a in lst if a["output"] is not None and a["duration"]]
        emp = emp_by_seg.get(seg, []) if role == "implement" else []
        rows.append({
            "kind": "segment_role", "segment": seg, "segment_source": source, "role": role, "n": len(lst),
            "implied_speed": _median(speeds), "median_cost_usd": _median(a["cost"] for a in lst),
            "empty_patch_rate": (sum(emp) / len(emp)) if emp else None,
            "status": "insufficient_sample" if len(lst) < min_n else "ok",
        })

    # cost_per_1pct per (segment, scope): all broker attempts (quota consumption) / burned 7d pct
    by_scope_att: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for a in ctx.attempts():
        by_scope_att[str(a.get("quota_scope_id"))].append(a)
    min_burned = float(ctx.th["min_burned_pct"])
    for sid, samples in sorted(ctx.quota().items()):
        ivs = _window_intervals(samples, "used_7d", "resets_7d")
        acc: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        ends = [iv[1] for iv in ivs]
        for start, end, delta in ivs:
            seg = seg_of(end)
            if seg is not None:
                acc[seg][0] += delta
        for a in by_scope_att.get(sid, []):
            i = bisect_left(ends, float(a["ended_at"]))
            if i < len(ivs) and ivs[i][0] < a["ended_at"] <= ivs[i][1]:
                seg = seg_of(ivs[i][1])
                if seg is not None:
                    if a["cost"] is None:
                        acc[seg][2] += 1
                    else:
                        acc[seg][1] += a["cost"]
        for seg, (burned, cost, unknown) in sorted(acc.items()):
            ok = burned >= min_burned and not unknown
            rows.append({"kind": "segment_cost", "segment": seg, "segment_source": source, "scope": sid,
                         "burned_pct": burned, "cost_usd": cost, "unknown_attempts": int(unknown),
                         "cost_per_1pct": cost / burned if ok else None,
                         "status": "ok" if ok else "insufficient_sample"})

    # optional track-B attachment: same prompt_sha256 on both sides of a boundary
    bseg: dict[tuple[str, str, str], dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    seg_order: list[str] = []
    for r in ctx.bench():
        seg = seg_of(_f(r.get("started_at")), r.get("config_generation") if source == "config_generation" else None)
        if seg is None:
            continue
        if seg not in seg_order:
            seg_order.append(seg)
        bseg[(str(r["prompt_sha256"]), str(r["question_id"]), str(r["model_id"]))][seg].append(r)
    for (sha, qid, model), segs in sorted(bseg.items()):
        ordered = [s for s in seg_order if s in segs]
        for before, after in zip(ordered, ordered[1:]):
            eb, ea = _bench_effective(segs[before]), _bench_effective(segs[after])
            if not eb["n"] or not ea["n"]:
                continue
            rows.append({
                "kind": "segment_benchmark", "prompt_sha256": sha, "question_id": qid, "model_id": model,
                "segment_before": before, "segment_after": after,
                "effective_output_per_min_before": eb["effective_output_per_min"],
                "effective_output_per_min_after": ea["effective_output_per_min"],
                "n_before": eb["n"], "n_after": ea["n"],
                "status": "insufficient_sample" if min(eb["n"], ea["n"]) < min_n else "ok",
            })

    seg_names = sorted({r["segment"] for r in rows if r["kind"] == "segment_role"})
    metrics = [
        Metric("adoption_rate", adopt["adoption_rate"], "ratio",
               "insufficient_sample" if c["suggested"] < min_n else "ok", c["suggested"], win,
               f"caller_missing={c['caller_missing']}"),
        Metric("segments", len(seg_names), "segments", "ok" if len(seg_names) >= 2 else "insufficient_sample",
               len(seg_names), win, f"source={source}"),
    ]
    return make_section(7, Q7_TITLE, metrics, rows)


Q2_Q7 = (compute_q2, compute_q3, compute_q4, compute_q5, compute_q6, compute_q7)


# ---------------------------------------------------------------------------
# report entry point
# ---------------------------------------------------------------------------


def build_report(
    db_path: Path | str,
    *,
    window: str = "30d",
    since: float | None = None,
    until: float | None = None,
    subs: Subscriptions | None = None,
    tier_schedule_path: Path | str | None = None,
    config: Any = None,
) -> dict[str, Any]:
    """Build the read-only analytics report with sections for questions 1–7 (in order).

    ``config`` may be a mapping (``peak_hours`` / ``thresholds`` overrides) or a ``BrokerConfig``-like object;
    with the latter, Q5 reads current inflight holds via ``router.resolve_inflight_hold_pcts``.
    """
    w_since, w_until, label = parse_window(window, since, until)
    warnings: list[str] = []
    if subs is None:
        try:
            subs, sub_warnings = load_subscriptions()
            warnings.extend(sub_warnings)
        except SubscriptionsValidationError as exc:
            subs = Subscriptions.default()
            warnings.append(f"subscriptions_invalid:{exc}")
    th = resolve_thresholds(subs, config)
    peak = load_peak_window(tier_schedule_path, config)
    win = (w_since, w_until)
    p = Path(db_path).expanduser()

    sections: list[Section] = []
    conn = open_ro(p)
    if conn is None:
        warnings.append(f"db_missing:{p}")
        for q, title in SECTION_TITLES.items():
            sections.append(make_section(q, title, [Metric("state_db", None, "", "field_missing", 0, win,
                                                           "state.db not found")], []))
    else:
        try:
            schema = SchemaInfo(conn)
            sections.append(compute_q1(conn, schema, since=w_since, until=w_until, subs=subs, peak=peak, th=th))
            ctx = _Ctx(conn, schema, w_since, w_until, subs, peak, th, config)
            sections.extend(fn(ctx) for fn in Q2_Q7)
        finally:
            conn.close()

    return {
        "generated_at": time.time(),
        "db_path": str(p),
        "window": {"label": label, "since": w_since, "until": w_until},
        "status_order": list(STATUS_ORDER),
        "thresholds": _jsonable(th),
        "peak_window": peak.as_dict(),
        "subscriptions_loaded": bool(subs.loaded),
        "warnings": warnings,
        "sections": [section_to_dict(s) for s in sections],
    }
