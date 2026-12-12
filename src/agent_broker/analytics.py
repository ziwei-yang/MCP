"""Read-only usage analytics engine (plan part 2, §2.4–§2.6 + §3).

Hard rules:
- Strictly read-only: ``sqlite3.connect("file:...?mode=ro", uri=True)``; never writes, never migrates,
  never takes a new lock. Unmigrated legacy DBs are probed via ``sqlite_master`` / ``PRAGMA table_info``
  and missing tables/columns degrade the affected metric to ``field_missing`` instead of raising.
- Never fills ``0`` for unknown token usage: attempts without any token column are counted separately.
- Never outputs prompt / conclusion / recommendation text — only enums, booleans, ids and numbers.

This step (T5–T7) provides: shared helpers, early-reset detection (§2.5), structured-label extraction
(§2.6), the non-self-referential unattributed estimate (§2.4) and question 1. ``build_report`` returns a
``sections`` list so that T8 can append Q2–Q7 sections reusing the helpers below.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import statistics
import time
from typing import Any, Iterable, Mapping, Sequence

import yaml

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
    """Build the read-only analytics report. T7 provides Q1; T8 appends Q2–Q7 to ``sections``."""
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
        sections.append(make_section(1, Q1_TITLE, [Metric("state_db", None, "", "field_missing", 0, win,
                                                          "state.db not found")], []))
    else:
        try:
            schema = SchemaInfo(conn)
            sections.append(compute_q1(conn, schema, since=w_since, until=w_until, subs=subs, peak=peak, th=th))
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
