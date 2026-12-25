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
    plan_capacity_scale,
    price_for,
)

STATUS_ORDER: tuple[str, ...] = ("ok", "insufficient_sample", "quota_saturated", "high_unattributed", "field_missing")
BENCHMARK_ORIGIN = "benchmark"
# Exam tasks of the plan review (plan 4.11) are left out of the same statistics as benchmark tasks.
PLAN_EXAM_ORIGIN = "plan_exam"
# The one set of task origins every statistic leaves out; all filters below use it.
EXCLUDED_ORIGINS: frozenset[str] = frozenset({BENCHMARK_ORIGIN, PLAN_EXAM_ORIGIN})
_EXCLUDED_ORIGINS_SQL = ", ".join(f"'{o}'" for o in sorted(EXCLUDED_ORIGINS))
_EXCLUDED_TASK_IDS_SQL = f"SELECT task_id FROM tasks WHERE origin IN ({_EXCLUDED_ORIGINS_SQL})"


def is_excluded_origin(origin: Any) -> bool:
    """True for tasks the statistics leave out (benchmark runs and plan-review exams)."""
    return str(origin or "") in EXCLUDED_ORIGINS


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
    methodology: dict[str, Any] = field(default_factory=dict)


def worst_status(statuses: Iterable[str | None]) -> str:
    """Most severe status per ``STATUS_ORDER`` (``ok`` when empty)."""
    idx = 0
    for s in statuses:
        if s in STATUS_ORDER:
            idx = max(idx, STATUS_ORDER.index(s))
    return STATUS_ORDER[idx]


def make_section(
    question: int,
    title: str,
    metrics: Sequence[Metric],
    rows: list[dict[str, Any]],
    methodology: Mapping[str, Any] | None = None,
) -> Section:
    return Section(question, title, worst_status(m.status for m in metrics), tuple(metrics), list(rows),
                   dict(methodology) if methodology else {})


def section_to_dict(sec: Section) -> dict[str, Any]:
    return {
        "question": sec.question,
        "title": sec.title,
        "status": sec.status,
        "metrics": [{**asdict(m), "window": list(m.window)} for m in sec.metrics],
        "rows": sec.rows,
        "methodology": sec.methodology,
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
    """SQL predicate excluding benchmark and exam tasks (§3.2); ``1=1`` when ``tasks.origin`` is not migrated."""
    if "origin" in schema.cols("tasks"):
        return f"COALESCE({alias}.origin, '') NOT IN ({_EXCLUDED_ORIGINS_SQL})"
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
        bench = {str(r[0]) for r in conn.execute(_EXCLUDED_TASK_IDS_SQL)}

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
        return t.get("parent_task_id") is None and not is_excluded_origin(t.get("origin"))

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
    if is_excluded_origin(_get(row, "origin")):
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


def _v1_compute_q1(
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

Q2_TITLE = "谁最省钱、谁最省 Token？（双路同题隐含花费 + Token 效率）"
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
    _q1_section: Section | None = None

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

    def q1(self) -> Section:
        """Q1 满周容量结果：``build_report`` 预置则直接复用，否则按同参数懒加载一次并缓存（Q2 / Q6 共用）。"""
        if self._q1_section is None:
            self._q1_section = compute_q1(self.conn, self.schema, since=self.since, until=self.until,
                                          subs=self.subs, peak=self.peak, th=self.th)
        return self._q1_section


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
        if str(d.get("model_id") or "") in SYNTHETIC_MODELS:
            continue  # Claude CLI 占位行，绝不进入任何统计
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
            benchmark=is_excluded_origin(d.get("origin")),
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
        bench_parents = {str(x[0]) for x in conn.execute(_EXCLUDED_TASK_IDS_SQL)}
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

    # 多路正反审核的子任务：每一轮只取两路正向最终有效的当一对；反方和被换下的不参与。
    lane_kids: set[str] = set()
    if "review_lane" in schema.cols("tasks"):
        lane_kids = {str(x[0]) for x in conn.execute(
            "SELECT task_id FROM tasks WHERE COALESCE(review_lane, '') != ''")}
    triple_fwd: dict[str, list[set[str]]] = defaultdict(list)
    if lane_kids:
        for (tp, _turn), tr in extract_triple_rounds(conn, schema).items():
            ids = {str(tr["final"][lane]["child_task_id"]) for lane in TRIPLE_PAIR_LANES if lane in tr["final"]}
            if tr["review_mode"] == "triple" and len(ids) == 2:
                triple_fwd[tp].append(ids)
    candidates: list[tuple[str, list[dict[str, Any]]]] = []
    for pid, kids in sorted(children.items()):
        if any(str(k["task_id"]) in lane_kids for k in kids):
            candidates.extend((pid, [k for k in kids if str(k["task_id"]) in ids]) for ids in triple_fwd.get(pid, []))
        else:
            candidates.append((pid, kids))

    out: list[dict[str, Any]] = []
    for pid, kids in candidates:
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


def _v1_compute_q2(ctx: _Ctx) -> Section:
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


def _v1_compute_q3(ctx: _Ctx) -> Section:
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


def _v1_compute_q4(ctx: _Ctx) -> Section:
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


def _current_holds(
    config: Any, worker_id: str | None, subs: Subscriptions | None = None
) -> tuple[float | None, float | None]:
    workers = getattr(config, "workers", None)
    accounts = getattr(config, "accounts", None)
    if not isinstance(workers, Mapping) or not isinstance(accounts, Mapping) or worker_id not in workers:
        return None, None
    w = workers[worker_id]
    acct = accounts.get(w.account)
    if acct is None:
        return None, None
    h5, h7 = _router.resolve_inflight_hold_pcts(acct, w.quota_bucket, w, subs=subs)
    return float(h5), float(h7)


def _plan_scale_for_worker(
    config: Any, worker_id: str | None, subs: Subscriptions | None, account_id: str | None, driver: str
) -> float:
    """Capacity multiplier behind the hold shown by :func:`_current_holds` (same account/driver pair)."""
    workers = getattr(config, "workers", None)
    accounts = getattr(config, "accounts", None)
    if isinstance(workers, Mapping) and isinstance(accounts, Mapping) and worker_id in workers:
        acct = accounts.get(workers[worker_id].account)
        if acct is not None:
            return plan_capacity_scale(subs, acct.account_id, acct.driver)
    return plan_capacity_scale(subs, str(account_id) if account_id else "", driver)


def _recommend(delta: float | None, *, n: int, min_n: int, unknown_flag: bool) -> str:
    if delta is None or abs(delta) < KEEP_DELTA_PCT or n < min_n or unknown_flag:
        return "keep"
    return "raise" if delta > 0 else "lower"


def _v1_compute_q5(ctx: _Ctx) -> Section:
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


def _v1_compute_q6(ctx: _Ctx) -> Section:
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


def _v1_compute_q7(ctx: _Ctx) -> Section:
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


# ===========================================================================
# V2 口径（plan_v2.md 第 1 部分 + 第 2 部分 §6）
# ===========================================================================

SYNTHETIC_MODELS = frozenset({"<synthetic>"})  # Claude CLI 系统占位行，过滤掉不参与任何统计

V2_MIN_BURNED_PCT = 10.0
V2_MIN_PAIRS = 10
V2_MIN_Q7_N = 10
V2_TREND_BAND_PCT = 5.0
V2_SAT_STREAK = 6
V2_SAT_USED_PCT = 99.5
V2_UNATTRIBUTED_MAX = 0.20
V2_MAX_ZERO_UNATTR_FOR_IMPLIED = 0.95  # Q2 隐含单价：零活动未归因 ≥ 95% 的残留空周期不参与（会把单价放大数十倍）
V2_MIN_OBSERVED_HOURS = 24.0
V2_RESET_JUMP_SECONDS = 3600.0
V2_SCAN_SLACK_SECONDS = 60.0
DAYS_PER_MONTH = 30.4375
DUAL_PARENT_ROLES = ("review", "plan_review", "code_review")
UNFINISHED_STATUSES = ("queued", "starting", "running", "cancelling")
METHODOLOGY_DOCS: Mapping[int, dict[str, Any]] = {
    1: {
        "how": "只盯一件事：同一个周额度周期里，烧掉 1% 额度能换到多少 Token，跨周比有没有变少。"
               "不再用公开 API 美元标价绕弯子，也不比任何账单金额。",
        "formulas": [
            "观测窗口 = [win_start, win_end]，win_start = min(max(周期起点, 该周期第一次采样时间), win_end)",
            "burned_pct（分母）= 周期末 used_7d − 周期初 used_7d（净涨幅，周期内的小回落不重复累加）",
            "每 1% 额度对应 Token = 窗口内已归因 Token ÷ burned_pct（仅 burned_pct ≥ 10% 才算）",
            "推算满周 100% 容量 = 每 1% 额度对应 Token × 100",
            "cache_read 占比 = cache_read Token ÷ 总 Token",
        ],
        "explain": "每 1% 额度对应 Token 变小，说明同样的额度换到的活变少了（可能是缩水）；变大说明换到更多。"
                   "因为线上 cache_read 占总 Token 的绝大多数，四类 Token（input / cache_read / cache_write / output）"
                   "必须分列看，否则会把『自己少用缓存』误判成『厂商缩水』。",
        "caveats": [
            "只有 burned_pct ≥ 10% 的周期才折算每 1% 对应 Token，分母太小不算。",
            "主对话小时桶只有完全落在窗口内的整小时才计入；跨界的首尾小时桶单独记在 boundary_hour_tokens，不硬塞进窗口。",
            "缺主对话记录的额度桶（未归因比例高）只能算上界，行内会标明。",
            "跨周期下『缩水 / 扩容』结论需要同时满足：≥2 个可比周期、未饱和、未归因 ≤20%、四类 Token 同向；否则只展示数字不下结论。",
        ],
    },
    2: {
        "how": "直接比双路审核里干同一份任务的两个引擎：先按父审核轮次配好同题，再按无序模型对合并；"
               "再把同题平均 Token 乘以各自账号的隐含 Token 单价，折成同题隐含花费看谁真正最省钱。不比不同题的样本。",
        "formulas": [
            "同题总 Token 比 (A ÷ B) = A 平均总 Token ÷ B 平均总 Token（同步给中位数比与 output 比）",
            "订阅隐含单价（$/1M）= (月费 ÷ 4.345) ÷ (Q1 活跃可比周满额容量 ÷ 1e6)，"
            "满额容量 = 活跃可比周期 Token 合计 ÷ (burned_pct 合计 ÷ 100)",
            "同题隐含花费 = 同题平均总 Token × 隐含单价（按量 API 按公开参考价逐轮直算后取平均）",
            "同题花费比 (A ÷ B) = A 同题隐含花费 ÷ B 同题隐含花费",
            "各自失败率 = 该路失败的双路轮次数 ÷ 该路全部已结束双路轮次数",
            "结论分歧率 = 两路 verdict 不一致的轮次 ÷ 两路都有 verdict 的轮次",
        ],
        "explain": "花费比 < 1 说明 A 干同一件事更省钱；Token 比 < 1 只说明 A 更省 Token——Token 少但单价贵，"
                   "或单价低但同题烧更多 Token，都可能让两者结论相反。失败率覆盖全部已结束轮次，避免只挑成功的比。"
                   "verdict 只反映两路一致性，不代表绝对对错。",
        "caveats": [
            "缺主对话记录或未归因 > 20% 时单价与花费标 ≤（上界，实际更便宜）；只有双侧精确或胜方上界、败方精确时"
            "才下『省钱 / 至少省钱』结论，败方或双侧为上界时只展示上界估价、不判严格胜负。",
            "自动排除零活动未归因 ≥ 95% 的残留空周期；全部周期都被排除、已订阅但缺 Q1 数据、或既无月费又无参考价时"
            "花费留空（绝不填 0），结论回退为同题 Token 对比。",
            "多个额度桶共用一张月卡（如 AGY gemini + 3p、Claude default + fable）时各桶按整份月费保守计上界，"
            "副桶单价会偏高。",
            "Q2 合并活跃可比周期并允许上界参考；Q6 取最新周期且只对归因干净的桶折算，两题口径故意区分。",
            "无独立 verdict 的老数据诚实标『历史缺失』，绝不当成 0% 分歧。",
            "同模型自配对单独列在 same_model_pair 行，不和跨模型对比混在一起。",
            "只要有效配对 n ≥ 10 就正常展示；没有标定题数据不影响本题。",
        ],
    },
    3: {
        "how": "直接比双路审核里干同一份任务谁先干完，并把耗时拆成『原始吐字速度 × Q2 同题 Token 效率』两项原因。",
        "formulas": [
            "单次端到端耗时 = ended_at − running_started_at（缺 running_started_at 回退 started_at）",
            "同题完成耗时比 (A ÷ B) = 中位耗时(A) ÷ 中位耗时(B)",
            "有效干活速率（等价任务/小时）= (1 − 失败率) × 3600 ÷ 中位耗时(秒)",
            "原始产出速度 = output_tokens ÷ 秒",
        ],
        "explain": "耗时比 < 1 说明干完同一份活 A 更快。有效干活速率把成功率和耗时合成一个数，"
                   "避免『失败得快反而排第一』。裸 token/秒 单独列出来只作原因拆解，不当主指标。",
        "caveats": [
            "只要双路配对 n ≥ 10 就正常展示，缺逐条流式时间戳不影响本题。",
            "同角色全量耗时只作附表，跨角色聚合被硬性禁止。",
            "高峰 / 低谷分组按本机时区（Asia/Hong_Kong）切分。",
        ],
    },
    4: {
        "how": "直接比各家免费提前重置（early clear / partial refill）的确认次数和累计白送的周额度%。",
        "formulas": [
            "提前重置判定 = 观测时间早于原定重置时间 ≥5 分钟，且 used_7d 回落 ≥5%，并经连续 ≥2 次采样确认",
            "排行 = 先按确认次数降序，次数相同再按累计白送额度% 降序",
            "观测天数 = (最后一次采样 − 第一次采样) ÷ 86400",
        ],
        "explain": "确认次数多、累计白送额度高 = 这家厂商最大方。次数为 0 也是事实，照常展示。",
        "caveats": [
            "只有快照、没有历史采样的额度桶单独标『缺历史观测』。",
            "非周窗口（滚动 5h 映射）不参与排行，行内标明原因。",
            "总确认次数少时只在备注写明『当前观测 N 天，持续累积中』，不藏数字。",
        ],
    },
    5: {
        "how": "直接对比：并行跑完整批任务时云端实际涨了多少额度，和当前 inflight_hold 预扣设置差多少。只出建议，绝不改配置。",
        "formulas": [
            "整段实涨 Δpct = 段末 used − 段初 used（段内真实的 0 增量间隔照样保留）",
            "平均每完成 1 个任务实占% = ΣΔpct ÷ ΣN_done（只算首尾都闭合、未跨重置的完整段）",
            "并行同尺度对照 = 平均最大并行数 × 每任务实占% 对比 平均最大并行数 × 当前预扣%",
        ],
        "explain": "每任务实占% 明显高于当前预扣 = 预扣偏低，容易把额度打超；明显低于 = 预扣偏高，白白压住并发。",
        "caveats": [
            "首采样时已有任务在跑（缺起点基线）、末采样时仍有任务在跑（缺终点）、段内跨重置的段，全部排除出均值与建议。",
            "5h 窗口只有真的观测到 used_5h > 0 才算可观测；恒为 0 的占位值绝不当成实测零消耗。",
            "段内有主对话活动、或主对话扫描覆盖不到段末的，实占% 只是上界，禁止据此下调预扣。",
            "raise / lower 建议只由干净完整段且完成任务数 ≥ 20 驱动；建议需人工确认。",
        ],
    },
    6: {
        "how": "不再用公开 API 标价折算『值不值』；改按干同一件事烧掉哪家订阅的真实月费更少来比，并保留浪费结构。",
        "formulas": [
            "每 1% 周额度真实月费 = 该订阅月费 ÷ 4.345 ÷ 100",
            "单题消耗周额度% = 双路同题平均 Token ÷ 该额度桶在 Q1 的每 1% 对应 Token",
            "同题单次真实月费 = 每 1% 周额度真实月费 × 单题消耗周额度%",
            "活跃日有效任务单价 = 月费 × (账号有活动自然日数 ÷ 30.4375) ÷ 成功且非空补丁任务数",
        ],
        "explain": "同题真实月费低 = 干同样的活更省钱。有效任务单价按账号真实有活动的自然日折算，"
                   "避免把没跑任务的空窗日摊进成本。",
        "caveats": [
            "只有该额度桶在 Q1 达到 burned_pct ≥ 10% 且归因干净时才折算美元；否则成本列留空并写明原因，同题 Token / 耗时 / 失败率照常展示。",
            "同一订阅下的多个周桶各自独立折算，绝不把别的桶的未归因涨幅摊过来。",
            "活跃日按本机时区（Asia/Hong_Kong）去重，只数真正有完成任务的日子。",
        ],
    },
    7: {
        "how": "按配置变更点或手工里程碑，对比改动前后同一 (角色, 模型, effort 档位) 的单任务 Token 用量。",
        "formulas": [
            "中位 Token 变化% = (改动后中位 Token − 改动前中位 Token) ÷ 改动前中位 Token × 100%",
            "均值变化% 同理，用平均 Token 计算",
            "打标带宽 = ±5%（负值省 Token 标绿，正值变费标红，落在带宽内标持平）",
        ],
        "explain": "固定同一 (角色, 模型, effort) 才能看出流程改进本身有没有省 Token；"
                   "混着换模型看会把『换了更啰嗦的模型』错当成『流程改坏了』。",
        "caveats": [
            "只有改动前后两侧样本数都 ≥ 10 才打绿 / 红标，否则标『样本不足』并照常展示描述数字。",
            "早期未记录 effort（空串或 NULL）且两侧只差记录状态时，允许回退对比并注明『早期未记录 effort』。",
            "标定题不参与本题对比。",
        ],
    },
}


def _v2_quota_rows(
    conn: sqlite3.Connection, schema: SchemaInfo, since: float, until: float
) -> dict[str, list[dict[str, Any]]]:
    if not schema.has("quota_history", "observed_at", "quota_scope_id", "used_7d"):
        return {}
    cols = ", ".join(_col(schema, "quota_history", c) for c in ("driver", "bucket", "resets_7d", "used_5h", "resets_5h"))
    order = ", id" if "id" in schema.cols("quota_history") else ""
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in _cursor(conn).execute(
        f"SELECT observed_at, quota_scope_id, used_7d, {cols} FROM quota_history "
        f"WHERE observed_at >= ? AND observed_at <= ? ORDER BY quota_scope_id, observed_at{order}",
        (since, until),
    ):
        out[str(r["quota_scope_id"])].append(dict(r))
    return dict(out)


def _v2_attempt_rows(
    conn: sqlite3.Connection, schema: SchemaInfo, since: float, until: float
) -> dict[str, list[dict[str, Any]]] | None:
    """已结束 attempts（按 quota_scope_id 分组）；返回 None 表示列缺失（未迁移老库）。"""
    if not schema.has("attempts", "quota_scope_id", "ended_at", "model_id", *TOKEN_COLS):
        return None
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in _cursor(conn).execute(
        f"SELECT quota_scope_id, model_id, ended_at, {', '.join(TOKEN_COLS)} FROM attempts "
        "WHERE ended_at IS NOT NULL AND ended_at >= ? AND ended_at <= ?",
        (since, until),
    ):
        if str(_get(r, "model_id") or "") in SYNTHETIC_MODELS:
            continue
        out[str(r["quota_scope_id"])].append(dict(r))
    return dict(out)


def _v2_main_rows(
    conn: sqlite3.Connection, schema: SchemaInfo, since: float, until: float
) -> list[dict[str, Any]]:
    if not schema.has("main_chat_usage_hourly", "hour_bucket", "scope_key", "model", "origin", *TOKEN_COLS):
        return []
    rows = _cursor(conn).execute(
        f"SELECT hour_bucket, scope_key, model, origin, {', '.join(TOKEN_COLS)}, "
        f"{_col(schema, 'main_chat_usage_hourly', 'events')} FROM main_chat_usage_hourly "
        "WHERE hour_bucket >= ? AND hour_bucket <= ?",
        (since, until),
    ).fetchall()
    return [dict(r) for r in rows if str(_get(r, "model") or "") not in SYNTHETIC_MODELS]


def _v2_scan_state(conn: sqlite3.Connection, schema: SchemaInfo) -> dict[str, float | None]:
    """source -> last_scan_at；有 last_error 的源记为 None（覆盖不足）。"""
    if not schema.has("main_chat_scan_state", "source", "last_scan_at", "last_error"):
        return {}
    out: dict[str, float | None] = {}
    for r in _cursor(conn).execute("SELECT source, last_scan_at, last_error FROM main_chat_scan_state"):
        out[str(r["source"])] = None if _get(r, "last_error") is not None else _f(_get(r, "last_scan_at"))
    return out


def _assign_reset_clusters(samples: Sequence[Any]) -> list[str]:
    """把配额采样按「同一次周重置」聚成簇，返回与输入等长的簇标签。

    只有两种情况才切新簇：① 用量回落 ≥5%；② used_7d > 0 时重置时间跳变 >3600 秒。
    used_7d == 0 空置期间 resets_7d 随时间前移几百秒的滚动漂移不算重置，±1 秒抖动也自动合并。
    """
    pts: list[tuple[float, int, float, float | None]] = []
    for i, s in enumerate(samples):
        obs, used, resets = _f(_get(s, "observed_at")), _f(_get(s, "used_7d")), _f(_get(s, "resets_7d"))
        if obs is None or used is None:
            continue
        pts.append((obs, i, used, resets))
    pts.sort(key=lambda p: (p[0], p[1]))

    labels: dict[int, int] = {}
    cluster_info: dict[int, tuple[float | None, float]] = {}
    cluster_no = -1
    prev: tuple[float, float, float | None] | None = None
    for obs, i, used, resets in pts:
        if prev is None:
            cluster_no += 1
        else:
            p_used, p_resets = prev[1], prev[2]
            drop = p_used - used
            jump = p_resets is not None and resets is not None and abs(resets - p_resets) > V2_RESET_JUMP_SECONDS
            if drop >= EARLY_DROP_PCT or (p_used > 0 and jump):
                cluster_no += 1
        cluster_info.setdefault(cluster_no, (resets, obs))
        labels[i] = cluster_no
        prev = (obs, used, resets)

    names: dict[int, str] = {}
    seen: set[str] = set()
    for no in sorted(cluster_info):
        resets, obs = cluster_info[no]
        base = _period_key(resets, obs)
        name = base
        n = 2
        while name in seen:
            name = f"{base}#{n}"
            n += 1
        seen.add(name)
        names[no] = name
    return [names[labels[i]] if i in labels else "unknown" for i in range(len(samples))]


def _q1_cluster_row(
    *,
    scope: str,
    account_id: str | None,
    driver: str,
    bucket: str,
    period: str,
    cluster: Sequence[Any],
    attempts: Sequence[Any],
    main_rows: Sequence[Any],
    scope_keys: set[str],
    tokens_missing: bool,
    mainchat_source_present: bool,
    saturated: bool,
    is_combined_bucket: bool,
) -> dict[str, Any]:
    """单个 (额度桶, 重置周期) 的同窗口分子 / 分母。"""
    first_ts = float(_get(cluster[0], "observed_at"))
    last_ts = float(_get(cluster[-1], "observed_at"))
    reset_ts = _f(_get(cluster[-1], "resets_7d"))
    if reset_ts is None:
        reset_ts = _f(_get(cluster[0], "resets_7d"))
    period_start = reset_ts - 7 * 86400.0 if reset_ts is not None else first_ts
    win_end = last_ts
    win_start = min(max(period_start, first_ts), win_end)
    observed_hours = (win_end - win_start) / 3600.0
    start_used = float(_get(cluster[0], "used_7d"))
    end_used = float(_get(cluster[-1], "used_7d"))
    burned = max(0.0, end_used - start_used)

    broker_tok = [0, 0, 0, 0]
    n_att = n_unknown = 0
    for a in attempts:
        end = _f(_get(a, "ended_at"))
        if end is None or end < win_start or end > win_end:
            continue
        vals = [_get(a, c) for c in TOKEN_COLS]
        if all(v is None for v in vals):
            n_unknown += 1
            continue
        n_att += 1
        for i, v in enumerate(vals):
            broker_tok[i] += int(v or 0)

    main_tok = [0, 0, 0, 0]
    boundary_hour_tokens = 0
    for r in main_rows:
        if str(_get(r, "scope_key")) not in scope_keys or str(_get(r, "origin")) not in MAIN_CHAT_CHANNELS:
            continue
        hour = float(_get(r, "hour_bucket"))
        vals = [int(_get(r, c, 0) or 0) for c in TOKEN_COLS]
        if hour >= win_start and hour + 3600.0 <= win_end:
            for i, v in enumerate(vals):
                main_tok[i] += v
        elif hour < win_end and hour + 3600.0 > win_start:
            boundary_hour_tokens += sum(vals)

    tot = [broker_tok[i] + main_tok[i] for i in range(4)]
    total_tokens = sum(tot)

    zero_delta = tot_delta = 0.0
    for a_s, b_s in zip(cluster, cluster[1:]):
        d = max(0.0, float(_get(b_s, "used_7d")) - float(_get(a_s, "used_7d")))
        if d <= 0:
            continue
        tot_delta += d
        t0, t1 = float(_get(a_s, "observed_at")), float(_get(b_s, "observed_at"))
        has = False
        for x in attempts:
            e = _f(_get(x, "ended_at"))
            if e is not None and t0 < e <= t1 and any(_get(x, c) is not None for c in TOKEN_COLS):
                has = True
                break
        if not has:
            for r in main_rows:
                if str(_get(r, "scope_key")) in scope_keys and str(_get(r, "origin")) in MAIN_CHAT_CHANNELS:
                    hour = float(_get(r, "hour_bucket"))
                    if hour >= t0 and hour + 3600.0 <= t1 and sum(int(_get(r, c, 0) or 0) for c in TOKEN_COLS) > 0:
                        has = True
                        break
        if not has:
            zero_delta += d

    zero_pct = (zero_delta / tot_delta) if tot_delta > 0 else None
    upper_pct = 1.0 if not mainchat_source_present else zero_pct
    comparable = burned >= V2_MIN_BURNED_PCT and observed_hours >= V2_MIN_OBSERVED_HOURS

    row: dict[str, Any] = {
        "kind": "weekly_capacity",
        "scope": scope,
        "account_id": account_id,
        "driver": driver,
        "bucket": bucket,
        "channel": "all",
        "peak_offpeak": "all",
        "period": period,
        "period_start": period_start,
        "reset_ts": reset_ts,
        "win_start": win_start,
        "win_end": win_end,
        "observed_hours": observed_hours,
        "burned_pct": burned,
        "start_used_7d": start_used,
        "end_used_7d": end_used,
        "attempts": n_att,
        "unknown_attempts": n_unknown,
        "boundary_hour_tokens": boundary_hour_tokens,
        "is_combined_bucket": is_combined_bucket,
        "mainchat_source_present": mainchat_source_present,
        "saturated": saturated,
        "comparable": comparable,
        "zero_activity_unattributed_pct": zero_pct,
        "unattributed_pct": upper_pct,
        "cache_read_share": (tot[1] / total_tokens) if total_tokens else None,
        "tokens_total": None if tokens_missing else total_tokens,
        "trend_verdict": "observing",
        "note": "",
    }
    for i, k in enumerate(TOKEN_KEYS):
        row[f"tokens_{k}"] = None if tokens_missing else tot[i]
    for i, k in enumerate(TOKEN_KEYS):
        row[f"tokens_per_1pct_{k}"] = (tot[i] / burned) if (not tokens_missing and burned >= V2_MIN_BURNED_PCT) else None
    row["tokens_per_1pct_total"] = (total_tokens / burned) if (not tokens_missing and burned >= V2_MIN_BURNED_PCT) else None
    row["weekly_capacity_tokens"] = (row["tokens_per_1pct_total"] * 100.0) if row["tokens_per_1pct_total"] is not None else None

    flags: list[str] = []
    if tokens_missing:
        flags.append("field_missing")
    if not mainchat_source_present:
        flags.append("high_unattributed")
    if burned < V2_MIN_BURNED_PCT:
        flags.append("insufficient_sample")
    if saturated:
        flags.append("quota_saturated")
    if zero_pct is not None and zero_pct > V2_UNATTRIBUTED_MAX:
        flags.append("high_unattributed")
    row["status"] = worst_status(flags)
    notes = []
    if boundary_hour_tokens:
        notes.append(f"跨界小时桶 {boundary_hour_tokens} Token 未计入（不确定范围）")
    if not mainchat_source_present:
        notes.append("缺主对话记录：实占为上界，仅含子代理")
    row["note"] = "; ".join(notes)
    return row


def _q1_trend_verdict(cluster_rows: Sequence[Mapping[str, Any]], *, saturated: bool, mainchat_source_present: bool) -> str:
    """四重护栏：≥2 可比周期 + 未饱和 + 未归因 ≤20% + 四类 Token 同向，才允许下趋势结论。"""
    comp = [r for r in cluster_rows if r["comparable"]]
    if len(comp) < 2 or saturated or not mainchat_source_present:
        return "observing"
    if any((r["zero_activity_unattributed_pct"] or 0.0) > V2_UNATTRIBUTED_MAX for r in comp):
        return "observing"
    first, last = comp[0], comp[-1]

    def _chg(k: str) -> float | None:
        a, b = first.get(k), last.get(k)
        if a is None or b is None or not a:
            return None
        return (b - a) / abs(a)

    out_c = _chg("tokens_per_1pct_output")
    ref_c = _chg("tokens_per_1pct_input")
    if ref_c is None:
        ref_c = _chg("tokens_per_1pct_cache_read")
    total_c = _chg("weekly_capacity_tokens")
    if out_c is None or ref_c is None or total_c is None:
        return "observing"
    if (out_c < 0) != (ref_c < 0):
        return "observing"
    if total_c <= -V2_TREND_BAND_PCT / 100.0:
        return "shrinking"
    if total_c >= V2_TREND_BAND_PCT / 100.0:
        return "expanding"
    return "flat"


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
    """Q1 v2：每周总 Token 容量趋势（分子分母严格同窗口，分母用单周期净涨幅）。"""
    win = (since, until)
    if not schema.has("quota_history", "observed_at", "quota_scope_id", "used_7d"):
        return make_section(1, Q1_TITLE, [Metric("quota_history", None, "", "field_missing", 0, win,
                                                 "quota_history table/columns missing")], [], METHODOLOGY_DOCS[1])
    quota = _v2_quota_rows(conn, schema, since, until)
    attempts_by_scope = _v2_attempt_rows(conn, schema, since, until)
    tokens_missing = attempts_by_scope is None
    attempts_by_scope = attempts_by_scope or {}
    main_rows = _v2_main_rows(conn, schema, since, until)
    scan = _v2_scan_state(conn, schema)
    accounts = resolve_scope_accounts(conn, schema, quota)

    rows: list[dict[str, Any]] = []
    saturated_scopes: list[str] = []
    for sid in sorted(quota):
        samples = quota[sid]
        driver, bucket = scope_driver_bucket(sid, _get(samples[0], "driver"), _get(samples[0], "bucket"))
        key = f"{driver}:{bucket}"
        scope_keys = set(_main_scope_keys(driver, bucket))
        acct = accounts.get(sid)
        mainchat_present = (driver in scan) or any(str(_get(r, "scope_key")) in scope_keys for r in main_rows)
        clusters = _assign_reset_clusters(samples)
        grouped: dict[str, list[Any]] = defaultdict(list)
        for s, c in zip(samples, clusters):
            grouped[c].append(s)
        ordered = sorted(grouped.items(), key=lambda kv: float(_get(kv[1][0], "observed_at")))
        saturated = max_saturation_streak(samples, V2_SAT_USED_PCT) >= V2_SAT_STREAK
        if saturated:
            saturated_scopes.append(sid)
        atts = attempts_by_scope.get(sid, [])
        crows = [
            _q1_cluster_row(
                scope=sid, account_id=acct, driver=driver, bucket=bucket, period=label, cluster=cl,
                attempts=atts, main_rows=main_rows, scope_keys=scope_keys, tokens_missing=tokens_missing,
                mainchat_source_present=mainchat_present, saturated=saturated,
                is_combined_bucket=key in MAIN_CHAT_TOTAL_BUCKETS,
            )
            for label, cl in ordered
        ]
        verdict = _q1_trend_verdict(crows, saturated=saturated, mainchat_source_present=mainchat_present)
        for r in crows:
            r["trend_verdict"] = verdict
        rows.extend(crows)

    comp = [r for r in rows if r["comparable"] and r["weekly_capacity_tokens"] is not None]
    tot_delta = sum(r["burned_pct"] for r in rows)
    zero_share = None
    if tot_delta > 0:
        zero_share = sum((r["zero_activity_unattributed_pct"] or 0.0) * r["burned_pct"] for r in rows) / tot_delta
    shares = [r["cache_read_share"] for r in rows if r["cache_read_share"] is not None]
    metrics = [
        Metric("weekly_capacity_rows", len(rows), "rows", "ok" if rows else "insufficient_sample", len(rows), win,
               "" if rows else "no quota_history samples in window"),
        Metric("comparable_rows", len(comp), "rows", "ok" if comp else "insufficient_sample", len(comp), win,
               f"burned_pct >= {V2_MIN_BURNED_PCT} and observed_hours >= {V2_MIN_OBSERVED_HOURS}"),
        Metric("zero_activity_unattributed_pct", zero_share, "ratio",
               "insufficient_sample" if zero_share is None else
               ("high_unattributed" if zero_share > V2_UNATTRIBUTED_MAX else "ok"), len(rows), win,
               "非自指下限：Token 零活动区间的额度涨幅占比"),
        Metric("weekly_capacity_tokens_median",
               float(statistics.median([r["weekly_capacity_tokens"] for r in comp])) if comp else None,
               "tokens", "ok" if comp else "insufficient_sample", len(comp), win, "仅可比周期"),
        Metric("cache_read_share_median", float(statistics.median(shares)) if shares else None, "ratio",
               "ok" if shares else "insufficient_sample", len(shares), win, "cache_read ÷ 总 Token"),
        Metric("saturated_scopes", len(saturated_scopes), "count",
               "quota_saturated" if saturated_scopes else "ok", len(saturated_scopes), win, ", ".join(saturated_scopes)),
        Metric("broker_tokens", sum(r["attempts"] for r in rows), "attempts",
               "field_missing" if tokens_missing else "ok", sum(r["attempts"] for r in rows), win,
               "attempts token columns missing (unmigrated DB)" if tokens_missing else ""),
    ]
    return make_section(1, Q1_TITLE, metrics, rows, METHODOLOGY_DOCS[1])


def _dual_side(
    child_id: str,
    rep: Mapping[str, Any],
    *,
    child_turn1: Mapping[str, Mapping[str, Any]],
    attempts_by_id: Mapping[str, Mapping[str, Any]],
    attempts_by_turn: Mapping[tuple[str, int], Sequence[Mapping[str, Any]]],
) -> dict[str, Any]:
    """子任务第 1 轮（turn_id = 1）的实际执行：优先 active_attempt_id，缺失回退该轮最新 attempt。"""
    t1 = child_turn1.get(child_id) or {}
    aid = _get(t1, "active_attempt_id")
    att = attempts_by_id.get(str(aid)) if aid else None
    if att is None:
        cands = attempts_by_turn.get((child_id, 1), ())
        att = cands[-1] if cands else None
    att = att or {}
    model = _get(att, "model_id") or rep.get("model_id")
    status = _get(att, "status") or _get(t1, "status") or rep.get("status")
    ended = _f(_get(att, "ended_at")) is not None or (status is not None and str(status) not in UNFINISHED_STATUSES)
    vals = [_get(att, c) for c in TOKEN_COLS]
    tokens = [int(v or 0) for v in vals] if any(v is not None for v in vals) else None
    start = _f(_get(att, "running_started_at")) or _f(_get(att, "started_at"))
    end = _f(_get(att, "ended_at"))
    duration = (end - start) if (start is not None and end is not None and end > start) else None
    return {
        "task_id": child_id,
        "model": str(model) if model else None,
        "status": str(status) if status else None,
        "ended": bool(ended),
        "tokens": tokens,
        "total_tokens": sum(tokens) if tokens else None,
        "output": tokens[3] if tokens else None,
        "duration": duration,
        "start": start,
        "quota_scope_id": _get(att, "quota_scope_id"),
        "account_id": _get(att, "account_id"),
        "verdict": rep.get("review_verdict") if isinstance(rep, Mapping) else None,
    }


TRIPLE_LANES = ("forward1", "forward2", "adversary")
# 两路正向的任务书一样，能当一对比；反方的任务不同，不参与配对。
TRIPLE_PAIR_LANES = ("forward1", "forward2")
_LANE_UNFINISHED = frozenset({"running", "pending"})


def _triple_lane_rows(lanes_json: Any, lane_rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """一轮多路正反审核里每一路的每一次执行，各标一个 state。

    final：这一路最终有效的那一次。先看这一轮结算时记下的 lanes_json，没记的看 plan_lanes 里最后一个 valid。
    replaced：被换下的（没跑成或回答没通过核对，后面换了模型，或这一路另有最终有效的一次）。
    failed：没跑成，后面也没有模型顶上。running：还在跑。
    沿用上一次没跑完那一轮的路，在这一轮的 plan_lanes 里没有行，只出现在 lanes_json 里，标 reused。
    """
    try:
        items = json.loads(lanes_json) if isinstance(lanes_json, str) and lanes_json else []
    except ValueError:
        items = []
    settled: dict[str, Mapping[str, Any]] = {}
    for it in items if isinstance(items, list) else []:
        if isinstance(it, dict) and it.get("lane") in TRIPLE_LANES and it.get("valid"):
            settled[str(it["lane"])] = it
    by_lane: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in lane_rows:
        child = _load_json(_get(r, "result_json")).get("child_task_id")
        by_lane[str(_get(r, "lane") or "")].append({
            "lane": str(_get(r, "lane") or ""),
            "model_index": int(_get(r, "model_index") or 1),
            "model_family": _get(r, "model_family"),
            "model": _get(r, "model"),
            "child_task_id": str(child) if child else None,
            "status": str(_get(r, "status") or ""),
            "reask_count": int(_get(r, "reask_count") or 0),
            "reused": False,
        })
    out: list[dict[str, Any]] = []
    for lane in TRIPLE_LANES:
        rows = sorted(by_lane.get(lane, []), key=lambda d: d["model_index"])
        want = str(settled[lane].get("child_task_id") or "") if lane in settled else ""
        final = next((d for d in rows if want and d["child_task_id"] == want), None)
        if final is None and want:
            st = settled[lane]
            final = {
                "lane": lane, "model_index": int(st.get("model_index") or 1), "model_family": st.get("model_family"),
                "model": st.get("model_id") or st.get("model"), "child_task_id": want, "status": "valid",
                "reask_count": 0, "reused": True,
            }
            rows.insert(0, final)
        if final is None:
            final = next((d for d in reversed(rows) if d["status"] == "valid"), None)
        for i, d in enumerate(rows):
            if d is final:
                d["state"] = "final"
            elif d["status"] in _LANE_UNFINISHED:
                d["state"] = "running"
            elif final is not None or i < len(rows) - 1:
                d["state"] = "replaced"
            else:
                d["state"] = "failed"
        out.extend(rows)
    return out


def extract_triple_rounds(conn: sqlite3.Connection, schema: SchemaInfo) -> dict[tuple[str, int], dict[str, Any]]:
    """多路正反审核的每一轮，按（父任务，父轮次）取：各路每次执行的情况、最终有效的各路、被换下几路。

    只读。判出结果的轮次 review_mode 是 triple；还没判出结果的看 scheme 是 triple。
    旧库没有这些列和表时返回空，调用方照旧办法算。
    """
    out: dict[tuple[str, int], dict[str, Any]] = {}
    if not schema.has("plan_reviews", "id", "review_task_id", "review_turn_id", "review_mode"):
        return out
    where = "p.review_mode = 'triple'"
    if "scheme" in schema.cols("plan_reviews"):
        where += " OR (p.scheme = 'triple' AND p.review_mode IS NULL)"
    info_cols = ("scheme", "status", "lanes_json", "plan_repo_root", "plan_rel_path", "plan_part", "created_at",
                 "completed_at")
    sel = ", ".join(_col(schema, "plan_reviews", c, "p") for c in info_cols)
    reviews = _cursor(conn).execute(
        f"SELECT p.id, p.review_task_id, p.review_turn_id, p.review_mode, {sel} FROM plan_reviews p "
        f"WHERE {where} ORDER BY p.id"
    ).fetchall()
    if not reviews:
        return out
    lane_rows: dict[int, list[Any]] = defaultdict(list)
    if schema.has("plan_lanes", "review_id", "lane", "status"):
        lsel = ", ".join(_col(schema, "plan_lanes", c, "l")
                         for c in ("model_index", "model_family", "model", "reask_count", "result_json"))
        for r in _cursor(conn).execute(f"SELECT l.review_id, l.lane, l.status, {lsel} FROM plan_lanes l"):
            lane_rows[int(r["review_id"])].append(r)
    for p in reviews:
        lanes = _triple_lane_rows(p["lanes_json"], lane_rows.get(int(p["id"]), ()))
        out[(str(p["review_task_id"]), int(p["review_turn_id"]))] = {
            "review_id": int(p["id"]),
            "review_task_id": str(p["review_task_id"]),
            "review_turn_id": int(p["review_turn_id"]),
            "review_mode": p["review_mode"],
            **{c: p[c] for c in info_cols if c != "lanes_json"},
            "lanes": lanes,
            "final": {d["lane"]: d for d in lanes if d["state"] == "final"},
            "replaced_lanes": sum(1 for d in lanes if d["state"] == "replaced"),
        }
    return out


def plan_lane_status(
    conn: sqlite3.Connection, schema: SchemaInfo, *, plan: str | None = None
) -> list[dict[str, Any]]:
    """`plan-review status` 要显示的各路情况。只读，不改库。

    带 plan（计划的相对路径或文件路径）：这份计划每个部分最近一轮多路正反审核。
    不带：全部还没判出结果（正在跑）的多路正反审核。
    """
    rounds = sorted(extract_triple_rounds(conn, schema).values(), key=lambda r: r["review_id"])
    if plan is None:
        picked = [r for r in rounds if str(r["status"] or "") == "pending"]
    else:
        want = str(plan)
        try:
            want_abs: Path | None = Path(want).expanduser().resolve()
        except OSError:
            want_abs = None
        latest: dict[tuple[str, str, Any], dict[str, Any]] = {}
        for r in rounds:
            root, rel = str(r["plan_repo_root"] or ""), str(r["plan_rel_path"] or "")
            if want != rel and (want_abs is None or want_abs != Path(root, rel)):
                continue
            latest[(root, rel, r["plan_part"])] = r
        picked = [latest[k] for k in sorted(latest, key=lambda k: (k[0], k[1], int(k[2] or 0)))]
    return [{k: v for k, v in r.items() if k != "final"} for r in picked]


def extract_dual_review_pairs(
    conn: sqlite3.Connection, schema: SchemaInfo, *, since: float | None = None, until: float | None = None
) -> dict[str, Any]:
    """父轮次双路配对（Q2 / Q3 / Q6 共用）。

    先按父审核轮次把两条子任务配成同题（优先父轮 summary_json.reports[].child_task_id，
    老数据回退同 parent_task_id 且同秒 created_at），每条子任务严格只取 turn_id = 1 的实际执行；
    配好之后再按无序模型对归一化。绝不跨轮混配。

    多路正反审核的轮次取两路正向最终有效的子任务当一对（任务书一样）；反方任务不同，不参与；
    被换下的子任务不进配对，单独计数（triple_replaced_lanes）。
    """
    out: dict[str, Any] = {"pairs": [], "degraded_single_count": 0, "missing_model_pairs": 0, "parent_rounds": 0,
                           "triple_rounds": 0, "triple_unpaired_rounds": 0, "triple_replaced_lanes": 0}
    if not schema.has("turns", "task_id", "turn_id") or not schema.has("tasks", "task_id", "role"):
        return out
    tcols = schema.cols("tasks")
    bench_sql = benchmark_filter_sql(schema, "t")

    children: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if "parent_task_id" in tcols:
        for r in _cursor(conn).execute(
            f"SELECT task_id, parent_task_id, {_col(schema, 'tasks', 'created_at')}, "
            f"{_col(schema, 'tasks', 'model_id')}, {_col(schema, 'tasks', 'review_lane')} "
            "FROM tasks WHERE parent_task_id IS NOT NULL"
        ):
            children[str(r["parent_task_id"])].append(dict(r))
    triple = {k: v for k, v in extract_triple_rounds(conn, schema).items() if v["review_mode"] == "triple"}
    seen_triple_pairs: set[frozenset[str]] = set()

    bench_tasks: set[str] = set()
    if "origin" in tcols:
        bench_tasks = {str(x[0]) for x in conn.execute(_EXCLUDED_TASK_IDS_SQL)}

    attempts_by_id: dict[str, dict[str, Any]] = {}
    attempts_by_turn: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    if schema.has("attempts", "attempt_id", "task_id", "turn_id"):
        sel = ", ".join(_col(schema, "attempts", c, "a") for c in (
            "status", "model_id", "quota_scope_id", "account_id", "worker_id", "running_started_at",
            "started_at", "ended_at", *TOKEN_COLS))
        for r in _cursor(conn).execute(f"SELECT a.attempt_id, a.task_id, a.turn_id, {sel} FROM attempts a"):
            d = dict(r)
            if str(d.get("model_id") or "") in SYNTHETIC_MODELS:
                continue
            attempts_by_id[str(d["attempt_id"])] = d
            attempts_by_turn[(str(d["task_id"]), int(d["turn_id"] or 0))].append(d)
    for v in attempts_by_turn.values():
        v.sort(key=lambda d: (_f(d.get("running_started_at")) or _f(d.get("started_at")) or 0.0,
                             str(d["attempt_id"])))

    child_turn1: dict[str, dict[str, Any]] = {}
    if schema.has("turns", "active_attempt_id"):
        for r in _cursor(conn).execute(
            "SELECT task_id, turn_id, status, active_attempt_id FROM turns WHERE turn_id = 1"
        ):
            child_turn1[str(r["task_id"])] = dict(r)

    texpr = _turn_time_expr(schema)
    wsql, params = _window_sql(texpr, since, until)
    parents = _cursor(conn).execute(
        f"SELECT u.task_id, u.turn_id, {_col(schema, 'turns', 'summary_json', 'u')}, {texpr} AS t_end "
        f"FROM turns u JOIN tasks t ON t.task_id = u.task_id "
        f"WHERE t.role IN ({', '.join('?' for _ in DUAL_PARENT_ROLES)}) AND {bench_sql} AND {wsql} "
        "ORDER BY u.task_id, u.turn_id",
        [*DUAL_PARENT_ROLES, *params],
    ).fetchall()

    for p in parents:
        pid, pturn = str(p["task_id"]), int(p["turn_id"])
        if pid in bench_tasks:
            continue
        summ = _load_json(p["summary_json"])
        rounds: list[list[tuple[str, Mapping[str, Any]]]] = []
        tr = triple.get((pid, pturn))
        if tr is not None:
            out["triple_rounds"] += 1
            out["triple_replaced_lanes"] += tr["replaced_lanes"]
            fwd = [tr["final"].get(lane) for lane in TRIPLE_PAIR_LANES]
            ids = [str(f["child_task_id"]) for f in fwd if f and f.get("child_task_id")]
            # 缺一路正向凑不成一对；两路都是沿用上一轮的，那一对已经算过，不重复算。
            if len(ids) != 2 or frozenset(ids) in seen_triple_pairs:
                out["triple_unpaired_rounds"] += 1
                continue
            seen_triple_pairs.add(frozenset(ids))
            rounds.append([(str(f["child_task_id"]), {"model_id": f.get("model")}) for f in fwd if f])
        elif isinstance(summ.get("triple_review"), dict):
            continue  # 摘要说是多路正反审核，但没有判出结果的记录：不能按两路的老办法去猜
        dual = summ.get("dual_review") if isinstance(summ.get("dual_review"), dict) else {}
        if bool(dual.get("degraded_to_single")):
            out["degraded_single_count"] += 1
            continue
        reps = summ.get("reports") if isinstance(summ.get("reports"), list) else None
        if reps is not None and not rounds:
            items = [(str(rp["child_task_id"]), rp) for rp in reps
                     if isinstance(rp, dict) and rp.get("child_task_id")]
            if items:
                rounds.append(items)
        if not rounds:
            groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
            for k in children.get(pid, []):
                c = _f(k.get("created_at"))
                if c is None or k.get("review_lane"):  # 多路正反审核的子任务不按「同一秒建的两个」去配
                    continue
                groups[int(round(c))].append(k)
            for g in sorted(groups):
                rounds.append([(str(k["task_id"]), {}) for k in sorted(groups[g], key=lambda x: str(x["task_id"]))])
        for ri, rnd in enumerate(rounds):
            if len(rnd) == 1:
                out["degraded_single_count"] += 1
                continue
            if len(rnd) != 2:
                continue
            sides = [
                _dual_side(cid, rep, child_turn1=child_turn1, attempts_by_id=attempts_by_id,
                           attempts_by_turn=attempts_by_turn)
                for cid, rep in rnd
            ]
            m1, m2 = sides[0]["model"], sides[1]["model"]
            if not m1 or not m2:
                out["missing_model_pairs"] += 1
                continue
            same = m1 == m2
            if not same and m2 < m1:
                sides = [sides[1], sides[0]]
            out["pairs"].append({
                "parent_task_id": pid,
                "parent_turn_id": pturn,
                "round_index": ri,
                "same_model_pair": same,
                "a": sides[0],
                "b": sides[1],
            })
            out["parent_rounds"] += 1
    return out


def _dual_groups(pairs: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str, bool], list[Mapping[str, Any]]]:
    groups: dict[tuple[str, str, bool], list[Mapping[str, Any]]] = defaultdict(list)
    for p in pairs:
        groups[(str(p["a"]["model"]), str(p["b"]["model"]), bool(p["same_model_pair"]))].append(p)
    return groups


def _dual_pair_stats(plist: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """分项有效计数：全部已结束轮 / token 配对 / 耗时配对 / verdict 配对。"""
    ended = [p for p in plist if p["a"]["ended"] and p["b"]["ended"]]
    n_total = len(ended)
    tok_pairs = [p for p in ended
                 if p["a"]["status"] == "completed" and p["b"]["status"] == "completed"
                 and p["a"]["tokens"] is not None and p["b"]["tokens"] is not None]
    dur_pairs = [p for p in ended
                 if p["a"]["status"] == "completed" and p["b"]["status"] == "completed"
                 and p["a"]["duration"] and p["b"]["duration"]]
    ver_pairs = [p for p in ended if p["a"]["verdict"] and p["b"]["verdict"]]
    fail_a = sum(1 for p in ended if p["a"]["status"] in FAILED_STATUSES)
    fail_b = sum(1 for p in ended if p["b"]["status"] in FAILED_STATUSES)
    avg_a = _mean([p["a"]["total_tokens"] for p in tok_pairs])
    avg_b = _mean([p["b"]["total_tokens"] for p in tok_pairs])
    med_a = _median([p["a"]["total_tokens"] for p in tok_pairs])
    med_b = _median([p["b"]["total_tokens"] for p in tok_pairs])
    out_a = _mean([p["a"]["output"] for p in tok_pairs])
    out_b = _mean([p["b"]["output"] for p in tok_pairs])
    disagree = sum(1 for p in ver_pairs if p["a"]["verdict"] != p["b"]["verdict"])
    return {
        "n_rounds_total": n_total,
        "n_pairs_token": len(tok_pairs),
        "n_pairs_duration": len(dur_pairs),
        "n_pairs_verdict": len(ver_pairs),
        "verdict_missing_pairs": n_total - len(ver_pairs),
        "avg_tokens_a": avg_a,
        "avg_tokens_b": avg_b,
        "median_tokens_a": med_a,
        "median_tokens_b": med_b,
        "token_ratio_avg": _div(avg_a, avg_b),
        "token_ratio_median": _div(med_a, med_b),
        "output_ratio_avg": _div(out_a, out_b),
        "fail_rate_a": (fail_a / n_total) if n_total else None,
        "fail_rate_b": (fail_b / n_total) if n_total else None,
        "disagree_rate": (disagree / len(ver_pairs)) if ver_pairs else None,
        "_tok_pairs": tok_pairs,
        "_dur_pairs": dur_pairs,
    }


def _mean(values: Iterable[float | None]) -> float | None:
    vals = [float(v) for v in values if v is not None]
    return (sum(vals) / len(vals)) if vals else None


def _scope_implied_usd_per_1m(
    q1_rows: Sequence[Mapping[str, Any]], subs: Subscriptions | None, scope_id: str | None, account_id: str | None,
) -> dict[str, Any]:
    """某额度桶的订阅隐含 Token 单价（$/1M）与口径；不可计算一律留 ``None``（绝不填 0）。

    只取 Q1 中同桶、可比、burned_pct > 0 且 tokens_total > 0 的周期，并排除零活动未归因 ≥ 95% 的残留空周期；
    已订阅但缺有效 Q1 数据时 ``is_subscribed=True`` 且单价为 ``None``（调用方据此绝不回退到 ``api_list``）。
    ``cost_basis``：主对话齐全且 burned 加权未归因 ≤ 20%（过滤前后取较大值）为 ``sub_implied``，否则 ``sub_implied_upper``。
    """
    same = [r for r in q1_rows if scope_id is not None and r.get("scope") == scope_id]
    comp = [r for r in same
            if r.get("comparable") is True and r.get("tokens_per_1pct_total") is not None
            and (_f(r.get("burned_pct")) or 0.0) > 0 and (_f(r.get("tokens_total")) or 0.0) > 0]
    acct = account_id or next((str(r["account_id"]) for r in (*comp, *same) if r.get("account_id")), None)
    sub = subs.accounts.get(acct) if (subs is not None and acct) else None
    monthly = sub.monthly_cost_usd if sub is not None else None
    out: dict[str, Any] = {
        "is_subscribed": bool(monthly is not None and monthly > 0), "account_id": acct, "monthly_cost_usd": monthly,
        "weekly_capacity_tokens": None, "implied_usd_per_1m": None, "cost_basis": None,
    }
    if not out["is_subscribed"] or not comp:
        return out
    active = [r for r in comp if r.get("zero_activity_unattributed_pct") is None
              or float(r["zero_activity_unattributed_pct"]) < V2_MAX_ZERO_UNATTR_FOR_IMPLIED]
    if not active:
        return out
    sum_tokens = sum(float(r["tokens_total"]) for r in active)
    sum_burn = sum(float(r["burned_pct"]) for r in active)
    capacity = sum_tokens / (sum_burn / 100.0)

    def _weighted_unattr(rs: Sequence[Mapping[str, Any]]) -> float:
        burn = sum(float(r["burned_pct"]) for r in rs)
        return sum(float(r.get("zero_activity_unattributed_pct") or 0.0) * float(r["burned_pct"]) for r in rs) / burn

    unattr = max(_weighted_unattr(active), _weighted_unattr(comp))
    clean = all(bool(r.get("mainchat_source_present")) for r in active) and unattr <= V2_UNATTRIBUTED_MAX
    out["weekly_capacity_tokens"] = capacity
    out["implied_usd_per_1m"] = (float(monthly) / WEEKS_PER_MONTH) / (capacity / 1e6)
    out["cost_basis"] = "sub_implied" if clean else "sub_implied_upper"
    return out


def _classify_cost_verdict(cost_a: float | None, cost_b: float | None, basis_a: str | None, basis_b: str | None) -> str:
    """同题花费对比结论档位：``exact`` / ``at_least`` / ``upper_bound_only`` / ``unpriced``。

    只有数学上严格成立时才给胜负：双侧精确 -> exact；胜方（较便宜，相等取 A）为上界、败方精确 -> at_least；
    败方为上界（含双侧上界）-> upper_bound_only（方向不作严格保证）。
    """
    if cost_a is None or cost_b is None or cost_a <= 0 or cost_b <= 0:
        return "unpriced"
    up_a, up_b = basis_a == "sub_implied_upper", basis_b == "sub_implied_upper"
    if not up_a and not up_b:
        return "exact"
    lose_upper = up_b if cost_a <= cost_b else up_a
    return "upper_bound_only" if lose_upper else "at_least"


def _q2_side_cost(st: Mapping[str, Any], side: str, model: str, q1_rows: Sequence[Mapping[str, Any]],
                  subs: Subscriptions | None) -> dict[str, Any]:
    """一侧的同题隐含花费：已订阅走 Q1 隐含单价；非订阅按量 API 逐轮按公开参考价直算。"""
    tok_pairs = st["_tok_pairs"]
    scopes = Counter(str(p[side]["quota_scope_id"]) for p in tok_pairs if p[side]["quota_scope_id"])
    accts = Counter(str(p[side]["account_id"]) for p in tok_pairs if p[side]["account_id"])
    sid = scopes.most_common(1)[0][0] if scopes else None
    acct = accts.most_common(1)[0][0] if accts else None
    info = _scope_implied_usd_per_1m(q1_rows, subs, sid, acct)
    avg = st[f"avg_tokens_{side}"]
    unit = basis = cost = None
    if info["is_subscribed"]:
        unit, basis = info["implied_usd_per_1m"], info["cost_basis"]
        if unit is not None and avg is not None:
            cost = (float(avg) / 1e6) * unit
    elif tok_pairs:
        costs = [token_cost(p[side]["tokens"], price_for(p[side]["model"] or model, subs)) for p in tok_pairs]
        if all(c is not None for c in costs):
            cost = _mean(costs)
            unit = (cost / (float(avg) / 1e6)) if (cost is not None and avg) else None
            basis = "api_list"
    return {
        "scope": sid, "account": info["account_id"], "monthly_cost_usd": info["monthly_cost_usd"],
        "weekly_capacity_tokens": info["weekly_capacity_tokens"], "implied_usd_per_1m": unit,
        "implied_cost_usd": cost, "cost_basis": basis,
    }


def _q2_cost_fields(st: Mapping[str, Any], ma: str, mb: str, q1_rows: Sequence[Mapping[str, Any]],
                    subs: Subscriptions | None) -> dict[str, Any]:
    sa, sb = _q2_side_cost(st, "a", ma, q1_rows, subs), _q2_side_cost(st, "b", mb, q1_rows, subs)
    ca, cb = sa["implied_cost_usd"], sb["implied_cost_usd"]
    out: dict[str, Any] = {}
    for key in ("implied_usd_per_1m", "implied_cost_usd", "cost_basis", "scope", "account", "monthly_cost_usd",
                "weekly_capacity_tokens"):
        out[f"{key}_a"], out[f"{key}_b"] = sa[key], sb[key]
    out["cost_ratio_avg"] = _div(ca, cb) if (ca is not None and cb is not None and ca > 0 and cb > 0) else None
    out["cost_verdict"] = _classify_cost_verdict(ca, cb, sa["cost_basis"], sb["cost_basis"])
    return out


def compute_q2(ctx: "_Ctx") -> Section:
    """Q2 v2：双路同题效率与质量（主表来自父轮次双路配对）+ 同题隐含美元花费。"""
    win = ctx.win
    res = extract_dual_review_pairs(ctx.conn, ctx.schema, since=ctx.since, until=ctx.until)
    q1_rows = ctx.q1().rows
    rows: list[dict[str, Any]] = []
    max_tok = 0
    for (ma, mb, same), plist in sorted(_dual_groups(res["pairs"]).items()):
        st = _dual_pair_stats(plist)
        max_tok = max(max_tok, st["n_pairs_token"])
        rows.append({
            "kind": "same_model_pair" if same else "dual_pair",
            "track": "A",
            "pair_key": f"{ma}|{mb}",
            "model_a": ma,
            "model_b": mb,
            "same_model_pair": same,
            "n_rounds_total": st["n_rounds_total"],
            "n_pairs_token": st["n_pairs_token"],
            "n_pairs_duration": st["n_pairs_duration"],
            "n_pairs_verdict": st["n_pairs_verdict"],
            "verdict_missing_pairs": st["verdict_missing_pairs"],
            "avg_tokens_a": st["avg_tokens_a"],
            "avg_tokens_b": st["avg_tokens_b"],
            "median_tokens_a": st["median_tokens_a"],
            "median_tokens_b": st["median_tokens_b"],
            "token_ratio_avg": st["token_ratio_avg"],
            "token_ratio_median": st["token_ratio_median"],
            "output_ratio_avg": st["output_ratio_avg"],
            "fail_rate_a": st["fail_rate_a"],
            "fail_rate_b": st["fail_rate_b"],
            "disagree_rate": st["disagree_rate"],
            "verdict_label": HISTORICAL_MISSING_DISPLAY if (st["disagree_rate"] is None
                                                            and st["verdict_missing_pairs"]) else "",
            "weak_evidence": False,
            "segment": "all",
            "status": "ok" if st["n_pairs_token"] >= V2_MIN_PAIRS else "insufficient_sample",
            "note": "",
            **_q2_cost_fields(st, ma, mb, q1_rows, ctx.subs),
        })
    bench = ctx.bench()
    series: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in bench:
        seg = f"cli={r.get('cli_version')}|effort={r.get('effort')}|gen={r.get('config_generation')}"
        series[(str(r["prompt_sha256"]), str(r["question_id"]), str(r["model_id"]), seg)].append(r)
    for (sha, qid, model, seg), runs in sorted(series.items()):
        answered = [r for r in runs if r["status"] in ANSWERED_BENCH]
        weeks: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in answered:
            weeks[_iso_week(float(r["started_at"]))].append(r)
        weekly = [{"week": w, "n": len(rs),
                   "pass_rate": sum(1 for x in rs if x["status"] == "passed") / len(rs),
                   "median_tokens": _median(x["output"] for x in rs)} for w, rs in sorted(weeks.items())]
        rows.append({
            "kind": "track_b", "track": "B", "prompt_sha256": sha, "question_id": qid, "model_a": model,
            "segment": seg, "n_weeks": len(weeks), "n_runs": len(answered), "weekly": weekly,
            "pass_rate": (sum(1 for r in answered if r["status"] == "passed") / len(answered)) if answered else None,
            "status": "ok" if len(weeks) >= int(ctx.th["min_trend_periods"]) else "insufficient_sample",
            "note": "标定题附表，不影响 Q2 主表状态",
        })
    metrics = [
        Metric("dual_pair_max_token_pairs", max_tok, "pairs", "ok" if max_tok >= V2_MIN_PAIRS else "insufficient_sample",
               max_tok, win, f"跨模型主表最大有效配对数；n >= {V2_MIN_PAIRS} 即为 ok"),
        Metric("dual_rounds_total", res["parent_rounds"], "rounds", "ok", res["parent_rounds"], win,
               "父审核轮次已配对数"),
        Metric("degraded_single_count", res["degraded_single_count"], "rounds", "ok",
               res["degraded_single_count"], win, "单路降级，单独计数不混进两两配对"),
        Metric("missing_model_pairs", res["missing_model_pairs"], "pairs", "ok", res["missing_model_pairs"], win,
               "缺 model_id 无法归一化"),
        Metric("track_b_series", len(series), "series", "ok", len(series), win,
               "标定题附表；缺失绝不影响 Q2 主表状态"),
    ]
    if res["triple_rounds"]:  # 没有多路正反审核数据时不加这几项，输出和以前一样
        metrics.extend([
            Metric("triple_rounds_total", res["triple_rounds"], "rounds", "ok", res["triple_rounds"], win,
                   "多路正反审核轮次；正向两路当一对进主表，反方不参与"),
            Metric("triple_unpaired_rounds", res["triple_unpaired_rounds"], "rounds", "ok",
                   res["triple_unpaired_rounds"], win, "本轮正向只跑了一路，或正向两路都是沿用上一轮的，没有新的一对"),
            Metric("triple_replaced_lanes", res["triple_replaced_lanes"], "lanes", "ok",
                   res["triple_replaced_lanes"], win, "多路正反审核里被换下的子任务，不进配对，单独计数"),
        ])
    return make_section(2, Q2_TITLE, metrics, rows, METHODOLOGY_DOCS[2])


def compute_q3(ctx: "_Ctx") -> Section:
    """Q3 v2：双路同题完成耗时为主，拆解为原始吐字速度 × Q2 同题 Token 效率。"""
    win, min_n = ctx.win, ctx.min_n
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

    res = extract_dual_review_pairs(ctx.conn, ctx.schema, since=ctx.since, until=ctx.until)
    max_dur = 0
    for (ma, mb, same), plist in sorted(_dual_groups(res["pairs"]).items()):
        st = _dual_pair_stats(plist)
        dur_pairs = st["_dur_pairs"]
        if not dur_pairs:
            continue
        max_dur = max(max_dur, len(dur_pairs))
        sa = [float(p["a"]["duration"]) for p in dur_pairs]
        sb = [float(p["b"]["duration"]) for p in dur_pairs]
        med_a, med_b = _median(sa), _median(sb)
        tps_a = _median([p["a"]["output"] / p["a"]["duration"] for p in dur_pairs if p["a"]["output"] is not None])
        tps_b = _median([p["b"]["output"] / p["b"]["duration"] for p in dur_pairs if p["b"]["output"] is not None])

        def _ratio(sub: Sequence[Mapping[str, Any]]) -> float | None:
            if not sub:
                return None
            return _div(_median([float(p["a"]["duration"]) for p in sub]),
                        _median([float(p["b"]["duration"]) for p in sub]))

        peak_sub = [p for p in dur_pairs if p["a"]["start"] is not None and ctx.peak.is_peak(float(p["a"]["start"]))]
        off_sub = [p for p in dur_pairs if p["a"]["start"] is not None and not ctx.peak.is_peak(float(p["a"]["start"]))]
        rows.append({
            "kind": "dual_speed",
            "model_a": ma, "model_b": mb, "same_model_pair": same,
            "n_pairs_duration": len(dur_pairs),
            "n_rounds_total": st["n_rounds_total"],
            "median_sec_a": med_a, "median_sec_b": med_b,
            "avg_sec_a": _mean(sa), "avg_sec_b": _mean(sb),
            "duration_ratio": _div(med_a, med_b),
            "fail_rate_a": st["fail_rate_a"], "fail_rate_b": st["fail_rate_b"],
            "effective_tasks_per_hour_a": ((1.0 - st["fail_rate_a"]) * 3600.0 / med_a)
            if (med_a and st["fail_rate_a"] is not None) else None,
            "effective_tasks_per_hour_b": ((1.0 - st["fail_rate_b"]) * 3600.0 / med_b)
            if (med_b and st["fail_rate_b"] is not None) else None,
            "raw_output_tps_a": tps_a, "raw_output_tps_b": tps_b,
            "q2_token_ratio_avg": st["token_ratio_avg"],
            "peak_duration_ratio": _ratio(peak_sub),
            "offpeak_duration_ratio": _ratio(off_sub),
            "unit": "seconds",
            "status": "ok" if len(dur_pairs) >= V2_MIN_PAIRS else "insufficient_sample",
            "note": "",
        })
    metrics = [
        Metric("role_duration_attempts", len(pool), "attempts", "ok" if len(pool) >= min_n else "insufficient_sample",
               len(pool), win, "benchmark excluded; per-role only (cross-role aggregation is rejected)"),
        Metric("dual_speed_pairs", max_dur, "pairs", "ok" if max_dur >= V2_MIN_PAIRS else "insufficient_sample",
               max_dur, win, f"n >= {V2_MIN_PAIRS} 即为 ok，不因缺流式时间戳置灰"),
    ]
    return make_section(3, Q3_TITLE, metrics, rows, METHODOLOGY_DOCS[3])


def compute_q4(ctx: "_Ctx") -> Section:
    """Q4 v2：提前免费重置次数排行（有 weekly 观测即亮 ok；仅快照的桶标 no_history）。"""
    win = ctx.win
    quota = ctx.quota()
    if not quota and "quota_history" not in ctx.schema.tables:
        return make_section(4, Q4_TITLE, [Metric("confirmed_early_resets", 0, "events", "field_missing", 0, win,
                                                 "quota_history missing")], [], METHODOLOGY_DOCS[4])
    accounts, meta = _scope_meta(ctx) if quota else ({}, {})
    flat = [r for sid in sorted(quota) for r in quota[sid]]
    det = detect_early_resets(flat, ctx.subs, scope_accounts=accounts)
    by_scope: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ev in det["events"]:
        by_scope[ev["scope"]].append(ev)

    rows: list[dict[str, Any]] = []
    for sid in sorted(quota):
        samples = quota[sid]
        obs = [float(_get(s, "observed_at")) for s in samples if _f(_get(s, "observed_at")) is not None]
        observed_days = ((max(obs) - min(obs)) / 86400.0) if len(obs) >= 2 else 0.0
        acct = accounts.get(sid)
        grayed = sid in det["grayed_scopes"]
        evs = by_scope.get(sid, [])
        counted = [e for e in evs if e["counts_for_generosity"]]
        rows.append({
            "kind": "scope_rank",
            "driver": meta[sid][0], "scope": sid, "account_id": acct,
            "window_type": det["grayed_scopes"].get(sid) or _window_type(ctx.subs, acct),
            "confirmed_total": len(counted),
            "early_clear_count": sum(1 for e in counted if e["kind"] == "early_clear"),
            "partial_refill_count": sum(1 for e in counted if e["kind"] == "partial_refill"),
            "gifted_pct_total": sum(e["gifted_pct"] for e in counted),
            "last_event_at": max((e["observed_at"] for e in counted), default=None),
            "pending_count": sum(1 for e in evs if e["status"] == "pending" and e["kind"] in GENEROSITY_KINDS),
            "plan_change_count": sum(1 for e in evs if e["kind"] == "plan_change"),
            "normal_reset_count": sum(1 for e in evs if e["kind"] == "normal_reset"),
            "observed_days": observed_days,
            "grayed": grayed, "rank": None,
            "status": "field_missing" if grayed else "ok",
            "note": "window_type != weekly -> grayed" if grayed else "",
        })
    if ctx.schema.has("quota_snapshots", "quota_scope_id"):
        for r in _cursor(ctx.conn).execute(
            f"SELECT quota_scope_id, {_col(ctx.schema, 'quota_snapshots', 'driver')}, "
            f"{_col(ctx.schema, 'quota_snapshots', 'bucket')} FROM quota_snapshots"
        ):
            sid = str(r["quota_scope_id"])
            if sid in quota:
                continue
            rows.append({
                "kind": "no_history", "driver": r["driver"], "bucket": r["bucket"], "scope": sid,
                "account_id": accounts.get(sid), "window_type": _window_type(ctx.subs, accounts.get(sid)),
                "confirmed_total": 0, "early_clear_count": 0, "partial_refill_count": 0, "gifted_pct_total": 0.0,
                "last_event_at": None, "pending_count": 0, "plan_change_count": 0, "normal_reset_count": 0,
                "observed_days": 0.0, "grayed": False, "rank": None, "status": "no_history",
                "note": "仅快照、缺历史观测",
            })
    ranked = sorted((r for r in rows if r["kind"] == "scope_rank" and not r["grayed"]),
                    key=lambda r: (-r["confirmed_total"], -r["gifted_pct_total"], r["scope"]))
    for i, r in enumerate(ranked, 1):
        r["rank"] = i
    weekly_ok = [r for r in rows if r["kind"] == "scope_rank" and not r["grayed"]]
    confirmed_total = sum(r["confirmed_total"] for r in weekly_ok)
    if confirmed_total < int(ctx.th["min_early_reset_confirmed"]):
        for r in weekly_ok:
            r["note"] = (r["note"] + "; " if r["note"] else "") + \
                f"当前观测 {max((x['observed_days'] for x in weekly_ok), default=0.0):.1f} 天、确认 {confirmed_total} 次，持续累积中"
    metrics = [
        Metric("confirmed_early_resets", confirmed_total, "events", "ok" if weekly_ok else "insufficient_sample",
               confirmed_total, win, "有 weekly 历史观测即正常展示"),
        Metric("no_history_scopes", sum(1 for r in rows if r["kind"] == "no_history"), "scopes", "ok",
               len(rows), win, "仅快照、缺历史观测"),
    ]
    return make_section(4, Q4_TITLE, metrics, rows, METHODOLOGY_DOCS[4])


def _q5_scope_attempts(
    conn: sqlite3.Connection, schema: SchemaInfo, sid: str, first_ts: float, last_ts: float
) -> list[dict[str, Any]]:
    """与配额采样区间相交的全部 attempts（完整包含 ended_at IS NULL 的在跑任务）。"""
    if not schema.has("attempts", "quota_scope_id", "started_at"):
        return []
    cols = ", ".join(_col(schema, "attempts", c) for c in (
        "attempt_id", "status", "model_id", "worker_id", "account_id", "running_started_at", "started_at",
        "ended_at"))
    out: list[dict[str, Any]] = []
    for r in _cursor(conn).execute(
        f"SELECT {cols} FROM attempts WHERE quota_scope_id = ? "
        "AND COALESCE(running_started_at, started_at) <= ? AND (ended_at IS NULL OR ended_at >= ?)",
        (sid, last_ts, first_ts),
    ):
        d = dict(r)
        if str(d.get("model_id") or "") in SYNTHETIC_MODELS:
            continue
        out.append(d)
    return out


def merge_active_segments(
    samples: Sequence[Any],
    attempts: Sequence[Mapping[str, Any]],
    *,
    window_kind: str,
    mainchat_hours: Sequence[Any],
    mainchat_scan_covered_until: float | None,
) -> list[dict[str, Any]]:
    """把相邻有活跃任务的采样间隔合并成完整并发段（首尾双端校验 + 跨重置判定）。"""
    used_key = "used_7d" if window_kind == "7d" else "used_5h"
    resets_key = "resets_7d" if window_kind == "7d" else "resets_5h"
    pts = [
        (float(_get(s, "observed_at")), float(_get(s, used_key)), _f(_get(s, resets_key)))
        for s in samples
        if _f(_get(s, "observed_at")) is not None and _f(_get(s, used_key)) is not None
    ]
    if len(pts) < 2:
        return []
    spans: list[tuple[float, float | None, Mapping[str, Any]]] = []
    for a in attempts:
        st = _f(a.get("running_started_at")) or _f(a.get("started_at"))
        if st is None:
            continue
        spans.append((st, _f(a.get("ended_at")), a))

    def _active(t0: float, t1: float) -> bool:
        return any(st < t1 and (en is None or en > t0) for st, en, _ in spans)

    intervals = [(pts[i], pts[i + 1], _active(pts[i][0], pts[i + 1][0])) for i in range(len(pts) - 1)]
    runs: list[tuple[int, int]] = []
    cur: list[int] | None = None
    for i, (_a, _b, act) in enumerate(intervals):
        if act:
            if cur is None:
                cur = [i, i]
            else:
                cur[1] = i
        elif cur is not None:
            runs.append((cur[0], cur[1]))
            cur = None
    if cur is not None:
        runs.append((cur[0], cur[1]))

    out: list[dict[str, Any]] = []
    for i0, i1 in runs:
        start_ts, start_used = pts[i0][0], pts[i0][1]
        end_ts, end_used = pts[i1 + 1][0], pts[i1 + 1][1]
        incomplete_start = any(st < start_ts and (en is None or en > start_ts) for st, en, _ in spans)
        incomplete_end = any(st < end_ts and (en is None or en > end_ts) for st, en, _ in spans)
        crossed = False
        for j in range(i0, i1 + 1):
            a_pt, b_pt = pts[j], pts[j + 1]
            if (a_pt[2] is not None and b_pt[2] is not None and abs(b_pt[2] - a_pt[2]) >= RESET_TOL_SECONDS) \
                    or (a_pt[1] - b_pt[1] >= EARLY_DROP_PCT):
                crossed = True
                break
        n_done = sum(1 for _st, en, a in spans
                     if en is not None and start_ts < en <= end_ts and str(a.get("status")) == "completed")
        events: list[tuple[float, int]] = []
        for st, en, _a in spans:
            if st >= end_ts or (en is not None and en <= start_ts):
                continue
            events.append((max(st, start_ts), 1))
            events.append((min(en if en is not None else end_ts, end_ts), -1))
        events.sort(key=lambda e: (e[0], e[1]))
        cur_n = k_max = 0
        for _ts, d in events:
            cur_n += d
            k_max = max(k_max, cur_n)
        has_mainchat = any(
            float(_get(h, "hour_bucket")) < end_ts and float(_get(h, "hour_bucket")) + 3600.0 > start_ts
            and sum(int(_get(h, c, 0) or 0) for c in TOKEN_COLS) > 0
            for h in mainchat_hours
        )
        unscanned = (mainchat_scan_covered_until is None) or (
            mainchat_scan_covered_until < end_ts + V2_SCAN_SLACK_SECONDS)
        out.append({
            "start_ts": start_ts,
            "end_ts": end_ts,
            "start_used": start_used,
            "end_used": end_used,
            "delta_pct": max(0.0, end_used - start_used),
            "n_done": n_done,
            "k_max": k_max,
            "incomplete_start": incomplete_start,
            "incomplete_end": incomplete_end,
            "crossed_reset": crossed,
            "has_mainchat": has_mainchat,
            "unscanned": unscanned,
            "has_mainchat_or_unscanned": has_mainchat or unscanned,
            "eligible": not (incomplete_start or incomplete_end or crossed),
        })
    return out


def compute_q5(ctx: "_Ctx") -> Section:
    """Q5 v2：完整并发段实占% vs 当前预扣（只出建议）。"""
    win = ctx.win
    quota = ctx.quota()
    if not quota:
        return make_section(5, Q5_TITLE, [Metric("scopes", 0, "scopes", "insufficient_sample", 0, win,
                                                 "no quota_history samples in window")], [], METHODOLOGY_DOCS[5])
    accounts, meta = _scope_meta(ctx)
    scan = _v2_scan_state(ctx.conn, ctx.schema)
    main_rows = _v2_main_rows(ctx.conn, ctx.schema, ctx.since, ctx.until)
    rows: list[dict[str, Any]] = []
    n_eligible_total = 0
    for sid in sorted(quota):
        samples = quota[sid]
        driver, bucket = meta[sid]
        account_id = accounts.get(sid)
        # 换套餐后只统计新套餐时期的采样段（旧套餐的占比不能混进新套餐的校准）。
        change_dates = [d for d in plan_change_dates(ctx.subs, account_id) if d <= ctx.until]
        latest_change = max(change_dates) if change_dates else None
        change_note = ""
        if latest_change is not None:
            trimmed = [s for s in samples if (_f(_get(s, "observed_at")) or 0.0) >= latest_change]
            if trimmed:
                samples = trimmed
                change_note = "仅统计换套餐后（%s 起）的采样段" % _date_label(latest_change)
        keys = set(_main_scope_keys(driver, bucket))
        obs = [float(_get(s, "observed_at")) for s in samples if _f(_get(s, "observed_at")) is not None]
        if len(obs) < 2:
            continue
        first_ts, last_ts = min(obs), max(obs)
        atts = _q5_scope_attempts(ctx.conn, ctx.schema, sid, first_ts, last_ts)
        hours = [r for r in main_rows if str(_get(r, "scope_key")) in keys]
        covered = scan.get(driver)
        workers = Counter(str(a.get("worker_id")) for a in atts if a.get("worker_id"))
        dom_worker = workers.most_common(1)[0][0] if workers else None
        cur5, cur7 = _current_holds(ctx.config, dom_worker, subs=ctx.subs)
        plan_scale = _plan_scale_for_worker(ctx.config, dom_worker, ctx.subs, account_id, driver)
        for window_kind, cur_hold in (("7d", cur7), ("5h", cur5)):
            if window_kind == "5h":
                observable = any((_f(_get(s, "used_5h")) or 0.0) > 0 for s in samples)
            else:
                observable = any(_f(_get(s, "used_7d")) is not None for s in samples)
            base = {
                "kind": "hold_calibration", "scope": sid, "account_id": accounts.get(sid),
                "worker_id": dom_worker, "window": window_kind, "window_observable": observable,
                "current_hold_pct": cur_hold, "plan_scale": plan_scale, "note": MANUAL_CONFIRM_NOTE,
            }
            if not observable:
                rows.append({**base, "segments_total": 0, "segments_eligible": 0, "avg_pct_per_task": None,
                             "recommendation": "keep", "status": "field_missing",
                             "window_note": "缺该窗口真实观测（占位零值不算实测）"})
                continue
            segs = merge_active_segments(samples, atts, window_kind=window_kind, mainchat_hours=hours,
                                         mainchat_scan_covered_until=covered)
            eligible = [s for s in segs if s["eligible"]]
            n_eligible_total += len(eligible)
            sum_delta = sum(s["delta_pct"] for s in eligible)
            sum_n = sum(s["n_done"] for s in eligible)
            avg = (sum_delta / sum_n) if sum_n else None
            par = [s for s in eligible if s["k_max"] >= 2]
            par_delta = sum(s["delta_pct"] for s in par)
            par_n = sum(s["n_done"] for s in par)
            par_avg = (par_delta / par_n) if par_n else None
            avg_k = _mean([float(s["k_max"]) for s in par])
            clean = [s for s in eligible if not s["has_mainchat_or_unscanned"]]
            clean_n = sum(s["n_done"] for s in clean)
            clean_delta = sum(s["delta_pct"] for s in clean)
            clean_avg = (clean_delta / clean_n) if clean_n else None
            rec = "keep"
            if clean_n >= 20 and clean_avg is not None and cur_hold is not None:
                diff = clean_avg - cur_hold
                if diff >= KEEP_DELTA_PCT:
                    rec = "raise"
                elif diff <= -KEEP_DELTA_PCT:
                    rec = "lower"
            rows.append({
                **base,
                "segments_total": len(segs),
                "segments_eligible": len(eligible),
                "segments_incomplete_start": sum(1 for s in segs if s["incomplete_start"]),
                "segments_incomplete_end": sum(1 for s in segs if s["incomplete_end"]),
                "segments_crossed_reset": sum(1 for s in segs if s["crossed_reset"]),
                "segments_unscanned_or_mainchat": sum(1 for s in segs if s["has_mainchat_or_unscanned"]),
                "sum_delta_pct": sum_delta,
                "sum_n_done": sum_n,
                "avg_pct_per_task": avg,
                "parallel_avg_pct_per_task": par_avg,
                "avg_k_max": avg_k,
                "parallel_expected_pct": (avg_k * avg) if (avg_k is not None and avg is not None) else None,
                "parallel_current_hold_total": (avg_k * cur_hold) if (avg_k is not None and cur_hold is not None) else None,
                "clean_sum_n_done": clean_n,
                "clean_avg_pct_per_task": clean_avg,
                "recommendation": rec,
                "segments": segs,
                "status": "ok" if eligible else "insufficient_sample",
                "window_note": change_note,
            })
    has_config = isinstance(getattr(ctx.config, "workers", None), Mapping)
    metrics = [
        Metric("scopes", len({r["scope"] for r in rows}), "scopes", "ok" if rows else "insufficient_sample",
               len(rows), win, "按额度桶 × 窗口分别统计"),
        Metric("eligible_segments", n_eligible_total, "segments", "ok" if n_eligible_total else "insufficient_sample",
               n_eligible_total, win, "首尾闭合且未跨重置的完整段"),
        Metric("current_values", None, "", "ok" if has_config else "field_missing", 0, win,
               "router.resolve_inflight_hold_pcts" if has_config else "broker config not provided"),
        Metric("manual_confirmation", None, "", "ok", 0, win, MANUAL_CONFIRM_NOTE),
    ]
    return make_section(5, Q5_TITLE, metrics, rows, METHODOLOGY_DOCS[5])


def _local_date(ts: float) -> str:
    try:
        from zoneinfo import ZoneInfo

        return datetime.fromtimestamp(ts, ZoneInfo(DEFAULT_PEAK_TZ)).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def compute_q6(ctx: "_Ctx") -> Section:
    """Q6 v2：按具体额度桶的同题真实月费 + 活跃日有效任务单价 + 浪费结构。"""
    win, min_n = ctx.win, ctx.min_n
    q1 = ctx.q1()
    q1_by_scope: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in q1.rows:
        q1_by_scope[str(r["scope"])].append(r)

    def _q1_ref(sid: str) -> tuple[dict[str, Any] | None, bool]:
        rs = q1_by_scope.get(sid, [])
        if not rs:
            return None, False
        comp = [r for r in rs if r["comparable"] and r["tokens_per_1pct_total"]]
        if comp:
            r = max(comp, key=lambda x: x["win_end"])
            clean = (r["zero_activity_unattributed_pct"] or 0.0) <= V2_UNATTRIBUTED_MAX and r["mainchat_source_present"]
            return r, clean
        enough = [r for r in rs if r["burned_pct"] >= V2_MIN_BURNED_PCT]
        if enough:
            return max(enough, key=lambda x: x["win_end"]), False
        return max(rs, key=lambda x: x["win_end"]), False

    rows: list[dict[str, Any]] = []
    res = extract_dual_review_pairs(ctx.conn, ctx.schema, since=ctx.since, until=ctx.until)
    for (ma, mb, same), plist in sorted(_dual_groups(res["pairs"]).items()):
        if same:
            continue
        st = _dual_pair_stats(plist)
        row: dict[str, Any] = {
            "kind": "same_task_sub_cost", "model_a": ma, "model_b": mb,
            "n_pairs_token": st["n_pairs_token"], "n_pairs_duration": st["n_pairs_duration"],
            "n_rounds_total": st["n_rounds_total"],
            "avg_tokens_a": st["avg_tokens_a"], "avg_tokens_b": st["avg_tokens_b"],
            "median_sec_a": _median([p["a"]["duration"] for p in st["_dur_pairs"]]),
            "median_sec_b": _median([p["b"]["duration"] for p in st["_dur_pairs"]]),
            "fail_rate_a": st["fail_rate_a"], "fail_rate_b": st["fail_rate_b"],
            "status": "ok" if st["n_pairs_token"] >= V2_MIN_PAIRS else "insufficient_sample",
            "note": "",
        }
        for side in ("a", "b"):
            scopes = Counter(str(p[side]["quota_scope_id"]) for p in st["_tok_pairs"] if p[side]["quota_scope_id"])
            accts = Counter(str(p[side]["account_id"]) for p in st["_tok_pairs"] if p[side]["account_id"])
            sid = scopes.most_common(1)[0][0] if scopes else None
            acct = accts.most_common(1)[0][0] if accts else None
            sub = ctx.subs.accounts.get(acct) if (ctx.subs is not None and acct) else None
            monthly = sub.monthly_cost_usd if sub is not None else None
            avg_tok = st[f"avg_tokens_{side}"]
            ref, clean = _q1_ref(sid) if sid else (None, False)
            per_1pct = (monthly / WEEKS_PER_MONTH / 100.0) if monthly else None
            pct_per_task = real = None
            note = ""
            if sid is None:
                note = "该侧缺 quota_scope_id，无法定位额度桶"
            elif ref is None:
                note = f"{sid} 在 Q1 无观测"
            elif ref["burned_pct"] < V2_MIN_BURNED_PCT or ref["tokens_per_1pct_total"] is None:
                note = f"{sid} 周耗仅 {ref['burned_pct']:.2f}% < {V2_MIN_BURNED_PCT}%，暂不折算"
            elif not ref["comparable"]:
                note = f"{sid} 观测窗口仅 {ref['observed_hours']:.1f} 小时 < {V2_MIN_OBSERVED_HOURS} 小时，暂不折算"
            elif not clean:
                note = f"{sid} 归因不足（缺主对话记录或未归因比例 > 20%），暂不折算"
            elif monthly is None:
                note = f"{sid} 缺订阅月费，暂不折算"
            else:
                pct_per_task = avg_tok / ref["tokens_per_1pct_total"] if (avg_tok and ref["tokens_per_1pct_total"]) else None
                real = (per_1pct * pct_per_task) if (per_1pct is not None and pct_per_task is not None) else None
            row[f"scope_{side}"] = sid
            row[f"account_{side}"] = acct
            row[f"monthly_cost_usd_{side}"] = monthly
            row[f"sub_cost_per_1pct_{side}"] = per_1pct
            row[f"q1_tokens_per_1pct_{side}"] = ref["tokens_per_1pct_total"] if ref else None
            row[f"pct_per_task_{side}"] = pct_per_task
            row[f"real_sub_cost_usd_{side}"] = real
            row[f"cost_note_{side}"] = note
        rows.append(row)

    empties = extract_empty_patches(ctx.conn, since=ctx.since, until=ctx.until)
    empty_keys = {(e["task_id"], e["turn_id"]) for e in empties if e["empty_patch"]}
    natural = [a for a in ctx.attempts() if not a["benchmark"] and a["status"] == "completed"]
    days_by_acct: dict[str, set[str]] = defaultdict(set)
    for a in natural:
        if a.get("account_id") and a.get("ended_at") is not None:
            days_by_acct[str(a["account_id"])].add(_local_date(float(a["ended_at"])))
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for a in natural:
        if a.get("account_id") and a.get("role"):
            groups[(str(a["account_id"]), str(a["role"]))].append(a)
    for (acct, role), lst in sorted(groups.items()):
        eff = [a for a in lst if (str(a["task_id"]), int(a.get("turn_id") or 0)) not in empty_keys]
        sub = ctx.subs.accounts.get(acct) if ctx.subs is not None else None
        monthly = sub.monthly_cost_usd if sub is not None else None
        active_days = len(days_by_acct.get(acct, ()))
        prorated = (monthly * active_days / DAYS_PER_MONTH) if (monthly is not None and active_days) else None
        rows.append({
            "kind": "effective_task_cost", "account_id": acct, "role": role,
            "n_effective": len(eff), "active_days": active_days,
            "monthly_cost_usd": monthly, "prorated_cost_usd": prorated,
            "cost_per_effective_task": (prorated / len(eff)) if (prorated is not None and eff) else None,
            "status": "ok" if (eff and prorated is not None) else "insufficient_sample",
            "note": "" if monthly is not None else "缺订阅月费",
        })

    rows.extend(_context_snowball(ctx))
    accounts, meta = _scope_meta(ctx)
    for sid, samples in sorted(ctx.quota().items()):
        rows.append(_scope_quota_row(ctx, sid, samples, accounts.get(sid), meta[sid][0]))

    failed = [a for a in ctx.attempts() if not a["benchmark"] and a["status"] in FAILED_STATUSES]
    def _tok(a: Mapping[str, Any]) -> int:
        return sum(a["tokens"]) if a.get("tokens") else 0
    total_tok = sum(_tok(a) for a in ctx.attempts() if not a["benchmark"])
    failed_tok = sum(_tok(a) for a in failed)
    empty_rate = (len(empty_keys) / len(empties)) if empties else None
    snow = [r for r in rows if r["kind"] == "context_snowball"]
    metrics = [
        Metric("same_task_cost_rows", sum(1 for r in rows if r["kind"] == "same_task_sub_cost"), "rows",
               "ok" if any(r["kind"] == "same_task_sub_cost" for r in rows) else "insufficient_sample",
               len(res["pairs"]), win, "按实际消耗的 quota_scope_id 匹配 Q1 分母"),
        Metric("effective_task_cost_rows", sum(1 for r in rows if r["kind"] == "effective_task_cost"), "rows",
               "ok" if any(r["kind"] == "effective_task_cost" for r in rows) else "insufficient_sample",
               len(groups), win, "按账号有活动自然日折算月费"),
        Metric("empty_patch_rate", empty_rate, "ratio",
               "insufficient_sample" if len(empties) < min_n else "ok", len(empties), win, "implement 已完成但无有效改动"),
        Metric("failed_token_share", (failed_tok / total_tok) if total_tok else None, "ratio",
               "ok" if total_tok else "insufficient_sample", len(failed), win, "失败/取消消耗 Token 占比"),
        Metric("context_snowball_median_growth", _median(r["median_growth_tokens"] for r in snow), "tokens",
               "ok" if sum(r["n_turn_pairs"] for r in snow) >= min_n else "insufficient_sample",
               sum(r["n_turn_pairs"] for r in snow), win, "上下文每轮膨胀"),
    ]
    return make_section(6, Q6_TITLE, metrics, rows, METHODOLOGY_DOCS[6])


def _effort_norm(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s or None


def _q7_segments(ctx: "_Ctx", attempts: Sequence[Mapping[str, Any]]) -> tuple[str, Any, list[str]]:
    dates = sorted({m.date for m in (ctx.subs.milestones if ctx.subs is not None else ()) if m.date is not None})
    if dates:
        def seg_of(a: Mapping[str, Any]) -> str | None:
            ts = a.get("start")
            if ts is None:
                return None
            latest = None
            for d in dates:
                if d <= ts:
                    latest = d
            return f"before:{_date_label(dates[0])}" if latest is None else f"from:{_date_label(latest)}"
        order = [f"before:{_date_label(dates[0])}"] + [f"from:{_date_label(d)}" for d in dates]
        return "milestones", seg_of, order
    firsts: dict[Any, float] = {}
    for a in attempts:
        gen = a.get("config_generation")
        if gen is not None and a.get("start") is not None:
            firsts[gen] = min(firsts.get(gen, a["start"]), a["start"])
    order = [f"config_generation:{g}" for _t, g in sorted((t, g) for g, t in firsts.items())]

    def seg_of_gen(a: Mapping[str, Any]) -> str | None:
        gen = a.get("config_generation")
        return f"config_generation:{gen}" if gen is not None else None
    return "config_generation", seg_of_gen, order


def _q7_row(
    pair_label: str, role: str, model: str, effort: str | None, before: Sequence[Mapping[str, Any]],
    after: Sequence[Mapping[str, Any]], *, effort_note: str, emp_before: float | None, emp_after: float | None,
) -> dict[str, Any]:
    def _tot(a: Mapping[str, Any]) -> float:
        return float(sum(a["tokens"])) if a.get("tokens") else 0.0
    tb = [_tot(a) for a in before]
    ta = [_tot(a) for a in after]
    med_b, med_a = _median(tb), _median(ta)
    avg_b, avg_a = _mean(tb), _mean(ta)
    d_med = ((med_a - med_b) / med_b * 100.0) if (med_b and med_a is not None) else None
    d_avg = ((avg_a - avg_b) / avg_b * 100.0) if (avg_b and avg_a is not None) else None
    n_b, n_a = len(before), len(after)
    if n_b >= V2_MIN_Q7_N and n_a >= V2_MIN_Q7_N and d_med is not None:
        verdict = "improved" if d_med <= -V2_TREND_BAND_PCT else ("regressed" if d_med >= V2_TREND_BAND_PCT else "flat")
    else:
        verdict = "insufficient_sample"
    row: dict[str, Any] = {
        "kind": "before_after_tokens", "segment_pair": pair_label, "role": role, "model_id": model,
        "effort": effort, "effort_note": effort_note,
        "n_before": n_b, "n_after": n_a,
        "median_tok_before": med_b, "median_tok_after": med_a,
        "avg_tok_before": avg_b, "avg_tok_after": avg_a,
        "delta_median_pct": d_med, "delta_avg_pct": d_avg,
        "empty_patch_before": emp_before, "empty_patch_after": emp_after,
        "verdict": verdict,
        "status": "ok" if verdict != "insufficient_sample" else "insufficient_sample",
        "note": effort_note,
    }
    for i, k in enumerate(TOKEN_KEYS):
        row[f"median_{k}_before"] = _median([a["tokens"][i] for a in before if a.get("tokens")])
        row[f"median_{k}_after"] = _median([a["tokens"][i] for a in after if a.get("tokens")])
    return row


def compute_q7(ctx: "_Ctx") -> Section:
    """Q7 v2：同模型同档位（role, model_id, effort）改动前后 Token 对比。"""
    win, min_n = ctx.win, ctx.min_n
    rows: list[dict[str, Any]] = []
    adopt = extract_start_new_task_adoptions(ctx.conn, since=ctx.since, until=ctx.until)
    c = adopt["counts"]
    rows.append({"kind": "adoption", **c, "adoption_rate": adopt["adoption_rate"],
                 "status": "insufficient_sample" if c["suggested"] < min_n else "ok"})

    natural = [a for a in ctx.attempts()
               if not a["benchmark"] and a["status"] == "completed" and a.get("role") and a.get("tokens") is not None]
    source, seg_of, order = _q7_segments(ctx, natural)
    by_seg: dict[str, list[dict[str, Any]]] = defaultdict(list)
    turn_seg: dict[tuple[str, int], str] = {}
    for a in natural:
        seg = seg_of(a)
        if seg is None:
            continue
        by_seg[seg].append(a)
        turn_seg[(str(a["task_id"]), int(a.get("turn_id") or 0))] = seg
    empties = extract_empty_patches(ctx.conn, since=ctx.since, until=ctx.until)
    emp_by_seg: dict[str, list[bool]] = defaultdict(list)
    for e in empties:
        seg = turn_seg.get((e["task_id"], e["turn_id"]))
        if seg is not None:
            emp_by_seg[seg].append(bool(e["empty_patch"]))

    present = [s for s in order if s in by_seg]
    n_pairs = 0
    for before, after in zip(present, present[1:]):
        n_pairs += 1
        bg: dict[tuple[str, str, str | None], list[dict[str, Any]]] = defaultdict(list)
        ag: dict[tuple[str, str, str | None], list[dict[str, Any]]] = defaultdict(list)
        for a in by_seg[before]:
            bg[(str(a["role"]), str(a.get("model_id")), _effort_norm(a.get("effort")))].append(a)
        for a in by_seg[after]:
            ag[(str(a["role"]), str(a.get("model_id")), _effort_norm(a.get("effort")))].append(a)
        label = f"{before} -> {after}"
        matched = sorted(k for k in bg if k in ag)
        for key in matched:
            eb = emp_by_seg.get(before)
            ea = emp_by_seg.get(after)
            rows.append(_q7_row(label, key[0], key[1], key[2], bg[key], ag[key], effort_note="",
                                emp_before=(sum(eb) / len(eb)) if eb else None,
                                emp_after=(sum(ea) / len(ea)) if ea else None))
        role_models = {(k[0], k[1]) for k in bg} & {(k[0], k[1]) for k in ag}
        for rm in sorted(role_models):
            if any(k[0] == rm[0] and k[1] == rm[1] for k in matched):
                continue
            b_eff = {k[2] for k in bg if k[0] == rm[0] and k[1] == rm[1]}
            a_eff = {k[2] for k in ag if k[0] == rm[0] and k[1] == rm[1]}
            if len(b_eff) != 1 or len(a_eff) != 1:
                continue
            bk = (rm[0], rm[1], next(iter(b_eff)))
            ak = (rm[0], rm[1], next(iter(a_eff)))
            if (bk[2] is None) == (ak[2] is None):
                continue
            eb = emp_by_seg.get(before)
            ea = emp_by_seg.get(after)
            rows.append(_q7_row(label, rm[0], rm[1], ak[2] or bk[2], bg[bk], ag[ak],
                                effort_note="早期未记录 effort",
                                emp_before=(sum(eb) / len(eb)) if eb else None,
                                emp_after=(sum(ea) / len(ea)) if ea else None))
    metrics = [
        Metric("adoption_rate", adopt["adoption_rate"], "ratio",
               "insufficient_sample" if c["suggested"] < min_n else "ok", c["suggested"], win,
               f"caller_missing={c['caller_missing']}"),
        Metric("segment_pairs", n_pairs, "pairs", "ok" if n_pairs else "insufficient_sample", n_pairs, win,
               f"source={source}"),
        Metric("compared_rows", sum(1 for r in rows if r["kind"] == "before_after_tokens"), "rows",
               "ok" if any(r["kind"] == "before_after_tokens" for r in rows) else "insufficient_sample",
               len(rows), win, f"n >= {V2_MIN_Q7_N} 才打绿 / 红标"),
    ]
    return make_section(7, Q7_TITLE, metrics, rows, METHODOLOGY_DOCS[7])


Q2_Q7 = (compute_q2, compute_q3, compute_q4, compute_q5, compute_q6, compute_q7)

SINGLE_LANE_REASON_LABELS: Mapping[str, str] = {
    "pool_degraded": "审核池自动降级",
    "sticky_single_resume": "单路会话续审",
    "explicit_worker": "指定模型",
    "config_single": "配置为单路",
}


def compute_plan_gates(
    conn: sqlite3.Connection | None,
    schema: SchemaInfo | None,
    *,
    since: float,
    until: float,
) -> dict[str, Any]:
    """Read-only summary of top-level single-lane plan reviews, mechanical_batch applies, and rejections."""
    result: dict[str, Any] = {
        "window": {"since": since, "until": until},
        "plan_reviews_available": False,
        "apply_exemptions_available": False,
        "rejections_available": False,
        "plan_reviews": {
            "total_rounds": 0,
            "dual_rounds": 0,
            "single_lane_rounds": 0,
            "single_lane_by_reason": {},
            "single_lane_rows": [],
        },
        "mechanical_batch_applies": {
            "total": 0,
            "rows": [],
        },
        "plan_apply_rejections": {
            "total": 0,
            "by_reason_code": {},
            "rows": [],
        },
    }
    if conn is None or schema is None:
        return result

    # 1. Plan reviews (strictly one row per top-level review round)
    if schema.has("plan_reviews", "review_task_id", "review_turn_id", "created_at"):
        result["plan_reviews_available"] = True
        pr_cols = schema.cols("plan_reviews")
        time_expr = (
            "COALESCE(p.completed_at, p.created_at)" if "completed_at" in pr_cols else "p.created_at"
        )
        parent_join = ""
        parent_where = "1=1"
        if schema.has("tasks", "task_id", "parent_task_id"):
            parent_join = "LEFT JOIN tasks t ON t.task_id = p.review_task_id"
            parent_where = "(t.parent_task_id IS NULL OR t.task_id IS NULL)"
        sel_cols = ", ".join(
            _col(schema, "plan_reviews", c, "p")
            for c in (
                "review_task_id",
                "review_turn_id",
                "plan_repo_root",
                "plan_rel_path",
                "plan_part",
                "review_mode",
                "single_lane_reason",
                "status",
                "converged",
                "created_at",
                "completed_at",
            )
        )
        pr_rows = _cursor(conn).execute(
            f"SELECT {sel_cols} FROM plan_reviews p {parent_join} "
            f"WHERE {parent_where} AND {time_expr} >= ? AND {time_expr} <= ? "
            f"ORDER BY {time_expr} DESC, p.review_task_id ASC, p.review_turn_id ASC",
            (since, until),
        ).fetchall()

        seen_rounds: set[tuple[str, int]] = set()
        reason_counts: Counter[str] = Counter()
        single_rows: list[dict[str, Any]] = []
        total_rounds = 0
        dual_rounds = 0
        single_rounds = 0
        triple_keys: list[tuple[str, int]] = []
        for r in pr_rows:
            key = (str(r["review_task_id"]), int(r["review_turn_id"]))
            if key in seen_rounds:
                continue
            seen_rounds.add(key)
            total_rounds += 1
            mode = str(r["review_mode"] or "")
            if mode == "dual":
                dual_rounds += 1
            elif mode == "triple":
                triple_keys.append(key)
            elif mode == "single":
                single_rounds += 1
                reason_key = str(r["single_lane_reason"] or "unspecified")
                reason_counts[reason_key] += 1
                single_rows.append(
                    {
                        "review_task_id": key[0],
                        "review_turn_id": key[1],
                        "plan_repo_root": str(r["plan_repo_root"] or ""),
                        "plan_rel_path": str(r["plan_rel_path"] or ""),
                        "plan_part": int(r["plan_part"]) if r["plan_part"] is not None else None,
                        "review_mode": "single",
                        "single_lane_reason": reason_key,
                        "single_lane_reason_label": SINGLE_LANE_REASON_LABELS.get(reason_key, reason_key),
                        "status": str(r["status"] or ""),
                        "converged": bool(r["converged"]),
                        "created_at": r["created_at"],
                        "completed_at": r["completed_at"],
                    }
                )
        result["plan_reviews"] = {
            "total_rounds": total_rounds,
            "dual_rounds": dual_rounds,
            "single_lane_rounds": single_rounds,
            "single_lane_by_reason": dict(sorted(reason_counts.items())),
            "single_lane_rows": single_rows,
        }
        if triple_keys:  # 没有多路正反审核数据时不加这两项，输出和以前一样
            tri = extract_triple_rounds(conn, schema)
            result["plan_reviews"]["triple_rounds"] = len(triple_keys)
            result["plan_reviews"]["triple_replaced_lanes"] = sum(
                tri[k]["replaced_lanes"] for k in triple_keys if k in tri
            )

    # 2. Mechanical batch applies (strictly one row per applied journal; hook check supplements NULL apply_category)
    has_aj_base = schema.has("apply_journals", "journal_id", "task_id", "turn_id", "status")
    aj_cols = schema.cols("apply_journals") if has_aj_base else set()
    has_aj_cat = has_aj_base and ("apply_category" in aj_cols)
    has_hook_checks = schema.has(
        "plan_apply_hook_checks", "id", "task_id", "turn_id", "patch_sha256", "apply_category"
    )
    if has_aj_cat or (has_aj_base and has_hook_checks and "patch_sha256" in aj_cols):
        result["apply_exemptions_available"] = True
        if "updated_at" in aj_cols and "created_at" in aj_cols:
            aj_time = "COALESCE(aj.updated_at, aj.created_at)"
        elif "updated_at" in aj_cols:
            aj_time = "aj.updated_at"
        elif "created_at" in aj_cols:
            aj_time = "aj.created_at"
        else:
            aj_time = None
        aj_cat_expr = "aj.apply_category" if has_aj_cat else "NULL"
        if has_hook_checks and "patch_sha256" in aj_cols:
            eff_cat_expr = (
                f"COALESCE({aj_cat_expr}, ("
                "SELECT hc.apply_category FROM plan_apply_hook_checks hc "
                "WHERE hc.task_id = aj.task_id "
                "AND hc.turn_id = aj.turn_id "
                "AND hc.patch_sha256 = aj.patch_sha256 "
                "ORDER BY hc.id DESC LIMIT 1"
                "))"
            )
        else:
            eff_cat_expr = aj_cat_expr
        aj_sel = ", ".join(
            _col(schema, "apply_journals", c, "aj")
            for c in (
                "journal_id",
                "task_id",
                "turn_id",
                "repo_root",
                "status",
                "patch_sha256",
                "created_at",
                "updated_at",
            )
        )
        if aj_time is not None:
            aj_rows = _cursor(conn).execute(
                f"SELECT {aj_sel}, {eff_cat_expr} AS effective_apply_category "
                f"FROM apply_journals aj "
                f"WHERE {eff_cat_expr} = 'mechanical_batch' "
                f"AND aj.status IN ('applied', 'resolved_applied') "
                f"AND {aj_time} >= ? AND {aj_time} <= ? "
                f"ORDER BY {aj_time} DESC, aj.journal_id ASC",
                (since, until),
            ).fetchall()
        else:
            aj_rows = _cursor(conn).execute(
                f"SELECT {aj_sel}, {eff_cat_expr} AS effective_apply_category "
                f"FROM apply_journals aj "
                f"WHERE {eff_cat_expr} = 'mechanical_batch' "
                f"AND aj.status IN ('applied', 'resolved_applied') "
                f"ORDER BY aj.journal_id ASC"
            ).fetchall()
        mech_rows = [
            {
                "journal_id": str(r["journal_id"]),
                "task_id": str(r["task_id"]),
                "turn_id": int(r["turn_id"]),
                "repo_root": str(r["repo_root"] or ""),
                "apply_category": str(r["effective_apply_category"]),
                "status": str(r["status"]),
                "patch_sha256": str(r["patch_sha256"] or ""),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in aj_rows
        ]
        result["mechanical_batch_applies"] = {
            "total": len(mech_rows),
            "rows": mech_rows,
        }

    # 3. Plan apply rejections
    if schema.has("plan_apply_rejections", "id", "task_id", "turn_id", "reason_code", "created_at"):
        result["rejections_available"] = True
        rej_sel = ", ".join(
            _col(schema, "plan_apply_rejections", c)
            for c in ("id", "task_id", "turn_id", "repo_root", "patch_sha256", "reason_code", "created_at")
        )
        rej_rows_raw = _cursor(conn).execute(
            f"SELECT {rej_sel} FROM plan_apply_rejections "
            f"WHERE created_at >= ? AND created_at <= ? "
            f"ORDER BY created_at DESC, id DESC",
            (since, until),
        ).fetchall()
        rej_counts: Counter[str] = Counter()
        rej_rows: list[dict[str, Any]] = []
        for r in rej_rows_raw:
            rc = str(r["reason_code"] or "unknown")
            rej_counts[rc] += 1
            rej_rows.append(
                {
                    "id": int(r["id"]),
                    "task_id": str(r["task_id"]),
                    "turn_id": int(r["turn_id"]),
                    "repo_root": str(r["repo_root"] or ""),
                    "patch_sha256": str(r["patch_sha256"] or ""),
                    "reason_code": rc,
                    "created_at": r["created_at"],
                }
            )
        result["plan_apply_rejections"] = {
            "total": len(rej_rows),
            "by_reason_code": dict(sorted(rej_counts.items())),
            "rows": rej_rows,
        }

    return result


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
    plan_gates = compute_plan_gates(None, None, since=w_since, until=w_until)
    conn = open_ro(p)
    if conn is None:
        warnings.append(f"db_missing:{p}")
        for q, title in SECTION_TITLES.items():
            sections.append(make_section(q, title, [Metric("state_db", None, "", "field_missing", 0, win,
                                                           "state.db not found")], [], METHODOLOGY_DOCS.get(q, {})))
    else:
        try:
            schema = SchemaInfo(conn)
            q1 = compute_q1(conn, schema, since=w_since, until=w_until, subs=subs, peak=peak, th=th)
            sections.append(q1)
            ctx = _Ctx(conn, schema, w_since, w_until, subs, peak, th, config, _q1_section=q1)
            sections.extend(fn(ctx) for fn in Q2_Q7)
            plan_gates = compute_plan_gates(conn, schema, since=w_since, until=w_until)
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
        "plan_gates": plan_gates,
    }
