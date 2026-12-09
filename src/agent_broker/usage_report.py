from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from typing import Any


def _as_int(v: Any) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        iv = int(v)
    except (TypeError, ValueError):
        return None
    return iv if iv >= 0 else None


def extract_attempt_tokens(
    driver: str,
    context_stats: dict[str, Any] | None,
    raw_usage: dict[str, Any] | None = None,
) -> tuple[int | None, int | None, int | None, int | None]:
    """Normalize per-attempt token telemetry into ``(input, cache_read, cache_write, output)``.

    ``input`` is always **uncached** input tokens so ``input + cache_read + cache_write + output``
    equals total billed tokens without double-counting OpenAI/Codex cached input tokens.
    """
    cs = context_stats if isinstance(context_stats, dict) else {}
    ru = raw_usage if isinstance(raw_usage, dict) else {}
    drv = (driver or "").lower()

    if drv == "codex":
        raw_in = _as_int(cs.get("turn_input_tokens"))
        if raw_in is None:
            raw_in = _as_int(ru.get("input_tokens"))
        cr = _as_int(cs.get("turn_cached_input_tokens"))
        if cr is None:
            cr = _as_int(ru.get("cached_input_tokens"))
        out = _as_int(cs.get("turn_output_tokens"))
        if out is None:
            out = _as_int(ru.get("output_tokens"))
        if raw_in is None and cr is None and out is None:
            return (None, None, None, None)
        uncached_in = max(0, (raw_in or 0) - (cr or 0)) if raw_in is not None else 0
        return (uncached_in, cr or 0, 0, out or 0)

    if drv == "agy":
        v_in = _as_int(cs.get("session_input_tokens"))
        if v_in is None:
            v_in = _as_int(ru.get("input_tokens"))
        v_cr = _as_int(cs.get("session_cache_read_tokens"))
        if v_cr is None:
            v_cr = _as_int(ru.get("cache_read_tokens"))
        v_out = _as_int(cs.get("session_output_tokens"))
        if v_out is None:
            v_out = _as_int(ru.get("output_tokens"))
        if v_in is None and v_cr is None and v_out is None:
            return (None, None, None, None)
        return (v_in or 0, v_cr or 0, 0, v_out or 0)

    # Claude / MiniMax (both mcode camelCase & claude snake_case) / Kimi / generic
    v_in = _as_int(cs.get("turn_input_tokens"))
    if v_in is None:
        v_in = _as_int(ru.get("input_tokens") if ru.get("input_tokens") is not None else ru.get("inputTokens"))
    v_cr = _as_int(cs.get("turn_cache_read_tokens"))
    if v_cr is None:
        for k in ("cache_read_input_tokens", "cacheReadTokens", "cachedInputTokens", "cache_read_tokens"):
            v_cr = _as_int(ru.get(k))
            if v_cr is not None:
                break
    v_cw = _as_int(cs.get("turn_cache_write_tokens"))
    if v_cw is None:
        for k in ("cache_creation_input_tokens", "cacheWriteTokens", "cacheCreationInputTokens"):
            v_cw = _as_int(ru.get(k))
            if v_cw is not None:
                break
    v_out = _as_int(cs.get("turn_output_tokens"))
    if v_out is None:
        v_out = _as_int(ru.get("output_tokens") if ru.get("output_tokens") is not None else ru.get("outputTokens"))
    if v_in is None and v_cr is None and v_cw is None and v_out is None:
        return (None, None, None, None)
    return (v_in or 0, v_cr or 0, v_cw or 0, v_out or 0)


def _period_key(ts: float, group_by: str) -> str:
    dt = datetime.fromtimestamp(ts)
    if group_by == "week":
        iso = dt.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    return dt.strftime("%Y-%m")


def _fmt_tokens(n: float | int | None) -> str:
    if n is None:
        return "-"
    val = float(n)
    if val >= 1e9:
        return f"{val / 1e9:.2f}B"
    if val >= 1e6:
        return f"{val / 1e6:.2f}M"
    if val >= 1e3:
        return f"{val / 1e3:.1f}k"
    return f"{int(round(val))}"


def build_usage_report(db_path: Path, *, group_by: str = "month") -> dict[str, Any]:
    """Aggregate ``quota_history`` 7d% burn and ``attempts`` token totals per period & service."""
    if group_by not in ("month", "week"):
        raise ValueError(f"Unsupported group_by: {group_by!r}")
    p = Path(db_path).expanduser()
    if not p.is_file():
        return {"group_by": group_by, "rows": []}

    conn = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    try:
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        att_cols = (
            {r["name"] for r in conn.execute("PRAGMA table_info(attempts)").fetchall()}
            if "attempts" in tables
            else set()
        )

        # 1. Compute 7d% burned per (period, quota_scope_id) from quota_history
        scope_meta: dict[str, tuple[str, str]] = {}
        pct_burned: dict[tuple[str, str], float] = defaultdict(float)
        hist_samples: dict[tuple[str, str], int] = defaultdict(int)
        first_hist_ts: dict[str, float] = {}
        if "quota_history" in tables:
            hrows = conn.execute(
                "SELECT id, observed_at, quota_scope_id, driver, bucket, used_7d, resets_7d "
                "FROM quota_history ORDER BY quota_scope_id ASC, observed_at ASC, id ASC"
            ).fetchall()
            prev_by_scope: dict[str, sqlite3.Row] = {}
            for r in hrows:
                sid = str(r["quota_scope_id"])
                obs = float(r["observed_at"])
                first_hist_ts.setdefault(sid, obs)
                scope_meta[sid] = (str(r["driver"]), str(r["bucket"]))
                pkey = _period_key(obs, group_by)
                hist_samples[(pkey, sid)] += 1
                prev = prev_by_scope.get(sid)
                prev_by_scope[sid] = r
                u7 = r["used_7d"]
                if u7 is None:
                    continue
                curr_u7 = float(u7)
                if prev is None or prev["used_7d"] is None:
                    continue
                prev_u7 = float(prev["used_7d"])
                curr_r7 = float(r["resets_7d"]) if r["resets_7d"] is not None else None
                prev_r7 = float(prev["resets_7d"]) if prev["resets_7d"] is not None else None
                reset_happened = (
                    (curr_r7 is not None and prev_r7 is not None and curr_r7 > prev_r7 + 300.0)
                    or (curr_u7 < prev_u7 - 5.0)
                )
                delta = max(0.0, curr_u7) if reset_happened else max(0.0, curr_u7 - prev_u7)
                if delta > 0.0:
                    pct_burned[(pkey, sid)] += delta

        # Also fill scope_meta from quota_snapshots if available
        if "quota_snapshots" in tables:
            for r in conn.execute("SELECT quota_scope_id, driver, bucket FROM quota_snapshots").fetchall():
                scope_meta.setdefault(str(r["quota_scope_id"]), (str(r["driver"]), str(r["bucket"])))

        # 2. Aggregate attempt token counts per (period, quota_scope_id)
        #    Track both all attempts and history-aligned attempts (ended_at >= first quota_history sample)
        #    so Tok/1% and Est100% never divide pre-history tokens by partial-month % burn.
        tok_agg: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0, 0, 0])  # n, in, cr, cw, out
        aligned_tok: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])  # total, output
        if "attempts" in tables and "input_tokens" in att_cols:
            arows = conn.execute(
                "SELECT quota_scope_id, driver, ended_at, started_at, "
                "input_tokens, cache_read_tokens, cache_write_tokens, output_tokens "
                "FROM attempts "
                "WHERE ended_at IS NOT NULL "
                "  AND (input_tokens IS NOT NULL OR cache_read_tokens IS NOT NULL "
                "       OR cache_write_tokens IS NOT NULL OR output_tokens IS NOT NULL)"
            ).fetchall()
            for r in arows:
                sid = str(r["quota_scope_id"])
                if sid not in scope_meta:
                    bucket = sid.rsplit(":", 1)[-1] if ":" in sid else "default"
                    scope_meta[sid] = (str(r["driver"]), bucket)
                ts = float(r["ended_at"] or r["started_at"])
                pkey = _period_key(ts, group_by)
                v_in = int(r["input_tokens"] or 0)
                v_cr = int(r["cache_read_tokens"] or 0)
                v_cw = int(r["cache_write_tokens"] or 0)
                v_out = int(r["output_tokens"] or 0)
                agg = tok_agg[(pkey, sid)]
                agg[0] += 1
                agg[1] += v_in
                agg[2] += v_cr
                agg[3] += v_cw
                agg[4] += v_out
                fh = first_hist_ts.get(sid)
                if fh is not None and ts >= fh:
                    al = aligned_tok[(pkey, sid)]
                    al[0] += v_in + v_cr + v_cw + v_out
                    al[1] += v_out
    finally:
        conn.close()

    keys = sorted(set(pct_burned.keys()) | set(hist_samples.keys()) | set(tok_agg.keys()))
    rows: list[dict[str, Any]] = []
    for pkey, sid in keys:
        drv, bkt = scope_meta.get(sid, ("?", "default"))
        burned = round(pct_burned.get((pkey, sid), 0.0), 2)
        samples = hist_samples.get((pkey, sid), 0)
        n_att, v_in, v_cr, v_cw, v_out = tok_agg.get((pkey, sid), [0, 0, 0, 0, 0])
        total = v_in + v_cr + v_cw + v_out
        al_total, al_out = aligned_tok.get((pkey, sid), [0, 0])
        tok_per_1pct = round(al_total / burned, 1) if (burned > 0 and al_total > 0) else None
        est_weekly_pool = round(tok_per_1pct * 100.0, 1) if tok_per_1pct is not None else None
        out_per_1pct = round(al_out / burned, 1) if (burned > 0 and al_out > 0) else None
        rows.append(
            {
                "period": pkey,
                "service": f"{drv}:{bkt}",
                "driver": drv,
                "bucket": bkt,
                "quota_scope_id": sid,
                "quota_samples": samples,
                "used_7d_pct_burned": burned,
                "attempts": n_att,
                "input_tokens": v_in,
                "cache_read_tokens": v_cr,
                "cache_write_tokens": v_cw,
                "output_tokens": v_out,
                "total_tokens": total,
                "tokens_per_1pct": tok_per_1pct,
                "output_per_1pct": out_per_1pct,
                "est_weekly_pool_tokens": est_weekly_pool,
            }
        )
    return {"group_by": group_by, "rows": rows}


def format_usage_report(report: dict[str, Any]) -> str:
    rows = report.get("rows") or []
    if not rows:
        return "No usage history recorded yet."
    lines = [
        f"Agent Broker Usage Report (grouped by {report.get('group_by', 'month')})",
        f"{'Period':<9} {'Service':<16} {'7d%Burn':>8} {'Samples':>7} {'Att':>5} "
        f"{'Input':>8} {'CacheRd':>9} {'Output':>8} {'Total':>9} {'Tok/1%':>9} {'Est100%':>9}",
        "-" * 108,
    ]
    for r in rows:
        burn_s = f"{r['used_7d_pct_burned']:.1f}%" if r["quota_samples"] > 0 else "-"
        lines.append(
            f"{r['period']:<9} {r['service']:<16} {burn_s:>8} {r['quota_samples']:>7d} {r['attempts']:>5d} "
            f"{_fmt_tokens(r['input_tokens']) if r['attempts'] else '-':>8} "
            f"{_fmt_tokens(r['cache_read_tokens']) if r['attempts'] else '-':>9} "
            f"{_fmt_tokens(r['output_tokens']) if r['attempts'] else '-':>8} "
            f"{_fmt_tokens(r['total_tokens']) if r['attempts'] else '-':>9} "
            f"{_fmt_tokens(r['tokens_per_1pct']):>9} "
            f"{_fmt_tokens(r['est_weekly_pool_tokens']):>9}"
        )
    return "\n".join(lines)


def backfill_attempt_tokens(db_path: Path) -> int:
    """Idempotently populate missing token columns on historical attempts from ``turns.summary_json``."""
    p = Path(db_path).expanduser()
    if not p.is_file():
        return 0
    conn = sqlite3.connect(str(p), timeout=5.0)
    conn.row_factory = sqlite3.Row
    updated = 0
    try:
        att_cols = {r["name"] for r in conn.execute("PRAGMA table_info(attempts)").fetchall()}
        if "input_tokens" not in att_cols:
            return 0
        rows = conn.execute(
            "SELECT a.attempt_id, a.task_id, a.turn_id, a.driver, tu.summary_json "
            "FROM attempts a "
            "JOIN turns tu ON tu.task_id=a.task_id AND tu.turn_id=a.turn_id AND tu.active_attempt_id=a.attempt_id "
            "WHERE a.input_tokens IS NULL AND a.output_tokens IS NULL AND tu.summary_json IS NOT NULL "
            "ORDER BY a.task_id ASC, a.turn_id ASC"
        ).fetchall()
        agy_prev: dict[str, tuple[int, int, int]] = {}
        updates: list[tuple[int | None, int | None, int | None, int | None, str]] = []
        for r in rows:
            try:
                summary = json.loads(r["summary_json"])
            except Exception:
                continue
            if not isinstance(summary, dict):
                continue
            sc = summary.get("session_context")
            v_in, v_cr, v_cw, v_out = extract_attempt_tokens(str(r["driver"]), sc)
            if v_in is None and v_cr is None and v_cw is None and v_out is None:
                continue
            if str(r["driver"]).lower() == "agy":
                tid = str(r["task_id"])
                p_in, p_cr, p_out = agy_prev.get(tid, (0, 0, 0))
                d_in = max(0, (v_in or 0) - p_in)
                d_cr = max(0, (v_cr or 0) - p_cr)
                d_out = max(0, (v_out or 0) - p_out)
                agy_prev[tid] = (v_in or 0, v_cr or 0, v_out or 0)
                v_in, v_cr, v_out = d_in, d_cr, d_out
            updates.append((v_in, v_cr, v_cw, v_out, str(r["attempt_id"])))
        if updates:
            with conn:
                conn.executemany(
                    "UPDATE attempts SET input_tokens=?, cache_read_tokens=?, cache_write_tokens=?, output_tokens=? "
                    "WHERE attempt_id=? AND input_tokens IS NULL AND output_tokens IS NULL",
                    updates,
                )
            updated = len(updates)
    finally:
        conn.close()
    return updated
