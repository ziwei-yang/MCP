"""Terminal summary + self-contained offline HTML dashboard for ``analytics.build_report`` (plan §5 / T10).

Pure presentation: every number shown comes from the report's ``Section.metrics`` / ``Section.rows``.
Sections whose status is not ``ok`` are always grayed out with their reason and never get a conclusion.

* ``render_terminal(report)`` – 3–6 lines per question.
* ``render_html(report)`` – one HTML file with inline CSS, plain JS (sort / filter / status toggle) and inline
  SVG charts. It references nothing outside itself: no CDN, no external font/JS/CSS, no ``http(s)://``.
* ``write_snapshot(report, out_dir, today=...)`` – writes ``dashboard-YYYY-MM-DD.html`` and the matching
  ``dashboard-YYYY-MM-DD.json`` into ``out_dir`` and returns ``(html_path, json_path)``.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime
import html
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Callable, Iterable, Mapping, Sequence

from .analytics import MANUAL_CONFIRM_NOTE, SECTION_TITLES, STATUS_ORDER

STATUS_LABELS: Mapping[str, str] = {
    "ok": "正常",
    "insufficient_sample": "样本不足",
    "quota_saturated": "额度饱和",
    "high_unattributed": "未归因占比高",
    "field_missing": "缺字段或缺数据源",
}
MAX_TABLE_ROWS = 500
MAX_REASONS = 3
_FORBIDDEN_RE = re.compile(r"https?://|//cdn", re.IGNORECASE)
_PALETTE = ("#3b6fd8", "#e07b39", "#2e9e6b", "#b44fc4", "#d14b5a", "#6b8e23", "#1f9bb3", "#8a6d3b")


# ---------------------------------------------------------------------------
# shared helpers
# ---------------------------------------------------------------------------


def _num(v: Any) -> float | None:
    """Finite float or ``None`` (bools, strings, NaN and inf are not numbers here)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _ts(v: Any) -> str:
    f = _num(v)
    if f is None:
        return "—"
    if f <= 0:
        return "开始"
    try:
        return datetime.fromtimestamp(f).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "—"


def _compact_tokens(f: float) -> str:
    """Token counts in K / M / B so huge weekly-capacity numbers stay readable."""
    a = abs(f)
    if a >= 1e9:
        return f"{f / 1e9:.2f}B"
    if a >= 1e6:
        return f"{f / 1e6:.2f}M"
    if a >= 1e3:
        return f"{f / 1e3:.1f}K"
    return f"{f:,.0f}"


def _fmt(v: Any, unit: str = "", key: str = "") -> str:
    """Human-friendly value text; ``—`` for missing / non-finite values."""
    if v is None:
        return "—"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, (int, float)):
        f = _num(v)
        if f is None:
            return "—"
        if key.endswith("_at") and f > 1e8:
            return _ts(f)
        if unit == "ratio":
            return f"{f * 100:.1f}%"
        if unit == "usd":
            return f"${f:,.2f}"
        if unit == "usd_per_pct":
            return f"${f:,.4g}/1%"
        if unit == "usd4":
            return f"${f:,.4f}"
        if unit == "seconds":
            return f"{f:,.0f}s"
        if unit == "pct":
            return f"{f:.2f}%"
        if unit == "x":
            return f"{f:.3f}×"
        if unit == "per_hour":
            return f"{f:.2f}/h"
        if unit == "tps":
            return f"{f:.1f} tok/s"
        if unit == "hours":
            return f"{f:.1f}h"
        if unit == "days":
            return f"{f:.1f}天"
        if unit == "tokens":
            return _compact_tokens(f)
        if isinstance(v, int):
            return f"{v:,}"
        return f"{f:.4g}"
    if isinstance(v, (list, tuple, dict)):
        text = json.dumps(_sanitize(v), ensure_ascii=False, default=str, separators=(",", ":"))
        return text if len(text) <= 120 else text[:117] + "..."
    return str(v)


def _sanitize(obj: Any) -> Any:
    """Recursively replace non-finite floats with ``None`` so the JSON stays strictly valid."""
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    if isinstance(obj, Mapping):
        return {str(k): _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize(v) for v in obj]
    return obj


def report_to_json(report: Mapping[str, Any]) -> str:
    """Strict JSON text of ``report`` (non-finite numbers -> ``null``)."""
    return json.dumps(_sanitize(report), ensure_ascii=False, indent=2, default=str, allow_nan=False)


def _sections(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    secs = [s for s in (report.get("sections") or []) if isinstance(s, Mapping)]
    return sorted(secs, key=lambda s: (_num(s.get("question")) or 0))


def _status(v: Any) -> str:
    return v if v in STATUS_ORDER else "field_missing"


def _metrics(sec: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [m for m in (sec.get("metrics") or []) if isinstance(m, Mapping)]


def _rows(sec: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [r for r in (sec.get("rows") or []) if isinstance(r, Mapping)]


def _gray_reasons(sec: Mapping[str, Any]) -> list[str]:
    """One short reason per non-``ok`` metric; falls back to row-level status counts."""
    out: list[str] = []
    for m in _metrics(sec):
        st = m.get("status")
        if st in (None, "ok"):
            continue
        part = f"{m.get('key', '?')}: {st}"
        n = m.get("n")
        if isinstance(n, int) and not isinstance(n, bool):
            part += f" n={n}"
        if m.get("note"):
            part += f" ({m['note']})"
        out.append(part)
    if not out:
        counts = Counter(str(r.get("status")) for r in _rows(sec) if r.get("status") not in (None, "ok"))
        out = [f"rows {k}×{v}" for k, v in counts.most_common()]
    if not out:
        st = _status(sec.get("status"))
        out = [f"{st}（{STATUS_LABELS.get(st, st)}）"]
    return out


def _window_text(report: Mapping[str, Any]) -> str:
    w = report.get("window") or {}
    if not isinstance(w, Mapping):
        w = {}
    return f"window={w.get('label', '?')} {_ts(w.get('since'))} → {_ts(w.get('until'))}"


# ---------------------------------------------------------------------------
# terminal
# ---------------------------------------------------------------------------


def _pct(v: Any) -> str:
    f = _num(v)
    return "—" if f is None else f"{f:g}%"


def _q5_line(sec: Mapping[str, Any], gray: bool) -> str:
    """v2 Q5: measured per-task % against the current inflight hold, per scope / window."""
    rows = _rows(sec)
    parts: list[str] = []
    for r in rows[:3]:
        tag = f"{_label(r, 'scope')}/{r.get('window', '?')}"
        if r.get("window_observable") is False:
            parts.append(f"{tag}: {r.get('window_note') or '缺窗口观测'}")
            continue
        parts.append(
            f"{tag}: 实占 {_fmt(r.get('avg_pct_per_task'), 'pct')} vs 预扣 "
            f"{_fmt(r.get('current_hold_pct'), 'pct')} ({r.get('recommendation', 'keep')})"
        )
    if not parts:
        return "  建议：暂无可用分组"
    extra = len(rows) - len(parts)
    text = "; ".join(parts) + (f"; 另有 {extra} 组" if extra > 0 else "")
    return ("  参考数值（置灰，仅列出不采纳）：" if gray else "  建议值：") + text


def _v2_line(sec: Mapping[str, Any]) -> str | None:
    """One line of v2 headline numbers per question (everything read from ``Section.rows``)."""
    q = sec.get("question")
    rows = _rows(sec)
    if q == 1:
        ok = [r for r in rows if _num(r.get("weekly_capacity_tokens")) is not None]
        if not ok:
            return "  v2：暂无 burned_pct ≥ 10% 的达标周期，仅展示原始观测"
        r = ok[-1]
        return (f"  v2：{_label(r, 'scope')} {r.get('period')} 满周容量 "
                f"{_fmt(r.get('weekly_capacity_tokens'), 'tokens')} Token（burned "
                f"{_pct(r.get('burned_pct'))}，cache_read 占比 "
                f"{_fmt(r.get('cache_read_share'), 'ratio')}）")
    if q == 2:
        pairs = [r for r in rows if r.get("kind") in ("dual_pair", "same_model_pair")
                 and _num(r.get("token_ratio_avg")) is not None]
        if not pairs:
            return "  v2：暂无有效双路同题配对"
        r = max(pairs, key=lambda x: _num(x.get("n_pairs_token")) or 0)
        return (f"  v2：{_label(r, 'model_a')} vs {_label(r, 'model_b')} 同题 Token 比 "
                f"{_fmt(r.get('token_ratio_avg'), 'x')}（n={r.get('n_pairs_token')}，失败率 "
                f"{_fmt(r.get('fail_rate_a'), 'ratio')}/{_fmt(r.get('fail_rate_b'), 'ratio')}）")
    if q == 3:
        ds = [r for r in rows if r.get("kind") == "dual_speed"
              and _num(r.get("duration_ratio")) is not None]
        if not ds:
            return "  v2：暂无有效双路耗时配对"
        r = max(ds, key=lambda x: _num(x.get("n_pairs_duration")) or 0)
        return (f"  v2：{_label(r, 'model_a')} vs {_label(r, 'model_b')} 中位耗时 "
                f"{_fmt(r.get('median_sec_a'), 'seconds')}/{_fmt(r.get('median_sec_b'), 'seconds')}，"
                f"有效任务/小时 {_fmt(r.get('effective_tasks_per_hour_a'), 'per_hour')}/"
                f"{_fmt(r.get('effective_tasks_per_hour_b'), 'per_hour')}")
    if q == 4:
        ranked = [r for r in rows if r.get("kind") == "scope_rank"]
        if not ranked:
            return "  v2：暂无周额度历史观测"
        r = ranked[0]
        return (f"  v2：{_label(r, 'scope')} 确认 {r.get('confirmed_total')} 次、白送 "
                f"{_fmt(r.get('gifted_pct_total'), 'pct')}，观测 "
                f"{_fmt(r.get('observed_days'), 'days')}")
    if q == 6:
        st = [r for r in rows if r.get("kind") == "same_task_sub_cost"]
        if not st:
            return "  v2：暂无同题真实月费行"
        r = st[0]
        note = str(r.get("cost_note_a") or r.get("cost_note_b") or "")
        tail = f"（{note}）" if note else ""
        return (f"  v2：{_label(r, 'model_a')} vs {_label(r, 'model_b')} 同题真实月费 "
                f"{_fmt(r.get('real_sub_cost_usd_a'), 'usd4')} / "
                f"{_fmt(r.get('real_sub_cost_usd_b'), 'usd4')}{tail}")
    if q == 7:
        ba = [r for r in rows if r.get("kind") == "before_after_tokens"]
        if not ba:
            return "  v2：暂无前后对比行"
        r = max(ba, key=lambda x: min(_num(x.get("n_before")) or 0, _num(x.get("n_after")) or 0))
        return (f"  v2：{_label(r, 'role', 'model_id')} 中位 Token 变化 "
                f"{_fmt(r.get('delta_median_pct'), 'pct')}（n={r.get('n_before')}→"
                f"{r.get('n_after')}，{r.get('verdict')}）")
    return None


def _explain_lines(sec: Mapping[str, Any]) -> list[str]:
    """Terminal ``--explain`` block: 评估方式 / 计算公式 / 怎么看 / 注意事项."""
    m = sec.get("methodology")
    if not isinstance(m, Mapping):
        m = {}
    how = str(m.get("how") or "")
    formulas = [str(x) for x in (m.get("formulas") or []) if x not in (None, "")]
    explain = str(m.get("explain") or "")
    caveats = [str(x) for x in (m.get("caveats") or []) if x not in (None, "")]
    if not (how or formulas or explain or caveats):
        return ["  评估方式：本报告未附带评估方式说明（旧版 JSON 无 methodology 字段）"]
    out = [f"  评估方式：{how or '—'}", "  计算公式："]
    out.extend(f"    · {f}" for f in formulas)
    out.append(f"  怎么看：{explain or '—'}")
    out.append("  注意事项：")
    out.extend(f"    · {c}" for c in caveats)
    return out


def _terminal_block(sec: Mapping[str, Any], explain: bool = False) -> list[str]:
    q = sec.get("question")
    st = _status(sec.get("status"))
    gray = st != "ok"
    title = sec.get("title") or SECTION_TITLES.get(q, "")  # type: ignore[arg-type]
    lines = [f"Q{q} {title}  [{st}]"]
    if gray:
        reasons = _gray_reasons(sec)
        more = f"；另有 {len(reasons) - MAX_REASONS} 项" if len(reasons) > MAX_REASONS else ""
        lines.append(f"  置灰：{st}（{STATUS_LABELS.get(st, st)}）— {'; '.join(reasons[:MAX_REASONS])}{more}；暂不下结论")
    else:
        lines.append("  状态：ok，数据可参考")
    shown = []
    for m in _metrics(sec):
        if m.get("key") == "manual_confirmation":
            continue
        val = m.get("value")
        if val is None or (isinstance(val, float) and not math.isfinite(val)):
            continue
        shown.append(f"{m.get('key')}={_fmt(val, str(m.get('unit') or ''), str(m.get('key') or ''))}")
    lines.append("  指标：" + (", ".join(shown[:4]) if shown else "暂无可用数值"))
    rows = _rows(sec)
    if rows:
        kinds = Counter(str(r.get("kind") or r.get("track") or "") for r in rows)
        kinds.pop("", None)
        kind_txt = (" · " + ", ".join(f"{k}×{v}" for k, v in kinds.most_common(4))) if kinds else ""
        lines.append(f"  明细：{len(rows)} 行{kind_txt}（完整表格见 --json 或 HTML 快照）")
    else:
        lines.append("  明细：暂无数据行")
    v2 = _v2_line(sec)
    if v2:
        lines.append(v2)
    if q == 5:
        lines.append(_q5_line(sec, gray))
    if explain:
        lines.extend(_explain_lines(sec))
    if q == 5:
        lines.append(f"  {MANUAL_CONFIRM_NOTE}")
    return lines


def render_terminal(report: dict[str, Any], *, explain: bool = False) -> str:
    """Plain-text summary: a header plus a few lines per question.

    Non-``ok`` questions are grayed with reasons; ``explain=True`` appends each question's
    「评估方式 / 计算公式 / 怎么看 / 注意事项」 block.
    """
    out = [f"agent-broker dashboard | {_window_text(report)} | db={report.get('db_path', '?')}"]
    warnings = [str(w) for w in (report.get("warnings") or [])]
    if warnings:
        out.append("warnings: " + "; ".join(warnings[:5]) + (f"; +{len(warnings) - 5}" if len(warnings) > 5 else ""))
    out.append("")
    for sec in _sections(report):
        out.extend(_terminal_block(sec, explain))
        out.append("")
    return "\n".join(out).rstrip("\n") + "\n"


# ---------------------------------------------------------------------------
# HTML building blocks
# ---------------------------------------------------------------------------


def _esc(v: Any) -> str:
    """HTML-escape any dynamic text and defang ``//`` so data can never inject a link-like ``scheme://``."""
    return html.escape("" if v is None else str(v), quote=True).replace("//", "/&#47;")


def _pill(st: str) -> str:
    return f'<span class="pill s-{_esc(st)}">{_esc(st)} · {_esc(STATUS_LABELS.get(st, st))}</span>'


def _sort_value(v: Any) -> str:
    f = _num(v)
    if f is not None:
        return repr(f)
    if v is None or isinstance(v, float):
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    return _fmt(v)


# column -> display unit, so v2 rows read as "12.50%" / "0.742×" instead of raw floats
_EXACT_UNITS: Mapping[str, str] = {
    "cache_read_share": "ratio", "zero_activity_unattributed_pct": "ratio", "unattributed_pct": "ratio",
    "fail_rate_a": "ratio", "fail_rate_b": "ratio", "disagree_rate": "ratio", "adoption_rate": "ratio",
    "empty_patch_before": "ratio", "empty_patch_after": "ratio", "empty_patch_rate": "ratio",
    "token_ratio_avg": "x", "token_ratio_median": "x", "output_ratio_avg": "x", "duration_ratio": "x",
    "q2_token_ratio_avg": "x", "peak_duration_ratio": "x", "offpeak_duration_ratio": "x",
    "peak_offpeak_p50_ratio": "x", "median_growth_ratio": "x", "fills_before_reset": "x",
    "gifted_pct_total": "pct", "burned_pct": "pct", "start_used_7d": "pct", "end_used_7d": "pct",
    "latest_used_7d": "pct", "reset_waste_pct": "pct", "burn_rate_pct_per_hour": "pct",
    "avg_pct_per_task": "pct", "parallel_avg_pct_per_task": "pct", "clean_avg_pct_per_task": "pct",
    "current_hold_pct": "pct", "parallel_expected_pct": "pct", "parallel_current_hold_total": "pct",
    "sum_delta_pct": "pct", "delta_median_pct": "pct", "delta_avg_pct": "pct",
    "median_sec_a": "seconds", "median_sec_b": "seconds", "avg_sec_a": "seconds",
    "avg_sec_b": "seconds", "p50": "seconds", "p90": "seconds",
    "effective_tasks_per_hour_a": "per_hour", "effective_tasks_per_hour_b": "per_hour",
    "raw_output_tps_a": "tps", "raw_output_tps_b": "tps",
    "observed_hours": "hours", "idle_hours_after_saturation": "hours", "eta_to_full_hours": "hours",
    "observed_days": "days",
    "weekly_capacity_tokens": "tokens", "tokens_total": "tokens", "avg_tokens_a": "tokens",
    "avg_tokens_b": "tokens", "median_tokens_a": "tokens", "median_tokens_b": "tokens",
    "q1_tokens_per_1pct_a": "tokens", "q1_tokens_per_1pct_b": "tokens",
    "median_tok_before": "tokens", "median_tok_after": "tokens", "avg_tok_before": "tokens",
    "avg_tok_after": "tokens", "median_growth_tokens": "tokens", "p90_growth_tokens": "tokens",
    "real_sub_cost_usd_a": "usd4", "real_sub_cost_usd_b": "usd4",
    "sub_cost_per_1pct_a": "usd_per_pct", "sub_cost_per_1pct_b": "usd_per_pct",
}


def _col_unit(col: str) -> str:
    """Display unit for a row column name (empty string = plain number)."""
    unit = _EXACT_UNITS.get(col)
    if unit is not None:
        return unit
    if col.startswith(("tokens_", "median_input_", "median_cache_read_", "median_cache_write_",
                       "median_output_")):
        return "tokens"
    if col.endswith(("_usd", "_usd_a", "_usd_b")):
        return "usd"
    if col.endswith(("_pct", "_7d")) or col.startswith("pct_per_task"):
        return "pct"
    return ""


def _table(tid: str, columns: Sequence[str], rows: Sequence[Mapping[str, Any]], *,
           units: Callable[[Mapping[str, Any], str], str] | None = None,
           cell_cls: Callable[[Mapping[str, Any], str], str] | None = None) -> str:
    num_cols = {
        c for c in columns
        if any(r.get(c) is not None for r in rows)
        and all(_num(r.get(c)) is not None or r.get(c) is None or (isinstance(r.get(c), float)) for r in rows)
        and not any(isinstance(r.get(c), bool) for r in rows)
    }
    head = "".join(
        f'<th data-sort="{"num" if c in num_cols else "str"}" title="点击排序">{_esc(c)}</th>' for c in columns
    )
    body: list[str] = []
    for r in rows[:MAX_TABLE_ROWS]:
        st = r.get("status")
        cls = ' class="row-gray"' if st not in (None, "ok") else ""
        cells = []
        for c in columns:
            v = r.get(c)
            unit = units(r, c) if units else _col_unit(c)
            cls = cell_cls(r, c) if cell_cls else ""
            attr = f' class="{_esc(cls)}"' if cls else ""
            cells.append(f'<td{attr} data-v="{_esc(_sort_value(v))}">{_esc(_fmt(v, unit, c))}</td>')
        body.append(f"<tr{cls}>{''.join(cells)}</tr>")
    more = ""
    if len(rows) > MAX_TABLE_ROWS:
        more = f'<p class="muted">仅显示前 {MAX_TABLE_ROWS} 行，共 {len(rows)} 行（完整数据见同名 .json）。</p>'
    return (
        f'<div class="tbl-scroll"><table class="data" id="{_esc(tid)}"><thead><tr>{head}</tr></thead>'
        f"<tbody>{''.join(body)}</tbody></table></div>{more}"
    )


def _filter_box(tid: str) -> str:
    return f'<input class="filter" type="search" placeholder="筛选这张表…" data-filter="{_esc(tid)}" aria-label="filter">'


def _columns(rows: Iterable[Mapping[str, Any]], skip: Iterable[str] = ("kind",)) -> list[str]:
    cols: dict[str, None] = {}
    skip_set = set(skip)
    for r in rows:
        for k in r:
            if k not in skip_set:
                cols.setdefault(str(k), None)
    return list(cols)


def _trunc(s: str, n: int = 28) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def _empty_chart(title: str, reason: str = "暂无数据") -> str:
    return f'<div class="chart-empty"><strong>{_esc(title)}</strong><span>{_esc(reason)}，图表暂不显示。</span></div>'


def _figure(kind: str, title: str, svg: str, legend: str, gray: bool) -> str:
    cls = f"chart {kind}" + (" chart-gray" if gray else "")
    note = '<span class="chart-note">置灰：数值仅供核对，不下结论</span>' if gray else ""
    return (
        f'<figure class="{cls}"><figcaption>{_esc(title)}{note}</figcaption>{svg}'
        f"{legend}</figure>"
    )


def _axis_ticks(lo: float, hi: float, n: int = 4) -> list[float]:
    if hi <= lo:
        return [lo]
    step = (hi - lo) / n
    return [lo + i * step for i in range(n + 1)]


def _line_chart(title: str, points: Sequence[tuple[str, str, float]], gray: bool) -> str:
    """``points`` = ``(series, x_category, y)``; x categories are sorted lexically (period keys are ISO-like)."""
    if not points:
        return _empty_chart(title)
    xs = sorted({p[1] for p in points})
    by_series: dict[str, dict[str, float]] = {}
    for s, x, y in points:
        by_series.setdefault(s, {})[x] = y
    series = sorted(by_series, key=lambda s: -len(by_series[s]))[: len(_PALETTE)]
    ys = [y for s in series for y in by_series[s].values()]
    lo, hi = min(0.0, min(ys)), max(ys)
    if hi <= lo:
        hi = lo + 1.0
    W, H, L, R, T, B = 640, 240, 56, 16, 14, 40
    pw, ph = W - L - R, H - T - B

    def px(i: int) -> float:
        return L + (pw * i / (len(xs) - 1) if len(xs) > 1 else pw / 2)

    def py(y: float) -> float:
        return T + ph - (y - lo) / (hi - lo) * ph

    parts = [f'<svg class="chart-svg" viewBox="0 0 {W} {H}" role="img" aria-label="{_esc(title)}">']
    for t in _axis_ticks(lo, hi):
        y = py(t)
        parts.append(f'<line class="grid" x1="{L}" y1="{y:.1f}" x2="{W - R}" y2="{y:.1f}"/>')
        parts.append(f'<text class="tick" x="{L - 6}" y="{y + 4:.1f}" text-anchor="end">{_esc(f"{t:.3g}")}</text>')
    step = max(1, math.ceil(len(xs) / 6))
    for i, x in enumerate(xs):
        if i % step == 0 or i == len(xs) - 1:
            parts.append(
                f'<text class="tick" x="{px(i):.1f}" y="{H - B + 18}" text-anchor="middle">{_esc(_trunc(x, 18))}</text>'
            )
    legend = []
    for si, s in enumerate(series):
        color = _PALETTE[si % len(_PALETTE)]
        pts = [(px(i), py(by_series[s][x]), x, by_series[s][x]) for i, x in enumerate(xs) if x in by_series[s]]
        coords = " ".join(f"{a:.1f},{b:.1f}" for a, b, _, _ in pts)
        parts.append(f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{coords}"/>')
        for a, b, x, y in pts:
            parts.append(
                f'<circle cx="{a:.1f}" cy="{b:.1f}" r="3" fill="{color}"><title>{_esc(s)} {_esc(x)}: '
                f"{_esc(f'{y:.4g}')}</title></circle>"
            )
        legend.append(f'<span class="lg"><i style="background:{color}"></i>{_esc(s)}</span>')
    parts.append("</svg>")
    return _figure("line", title, "".join(parts), f'<div class="legend">{"".join(legend)}</div>', gray)


def _bar_chart(title: str, bars: Sequence[tuple[str, float]], gray: bool, unit: str = "") -> str:
    if not bars:
        return _empty_chart(title)
    bars = list(bars)[:20]
    lo = min(0.0, min(v for _, v in bars))
    hi = max(0.0, max(v for _, v in bars))
    if hi <= lo:
        hi = lo + 1.0
    W, L, R, row = 640, 190, 70, 24
    H = len(bars) * row + 16
    pw = W - L - R

    def px(v: float) -> float:
        return L + (v - lo) / (hi - lo) * pw

    zero = px(0.0)
    parts = [f'<svg class="chart-svg" viewBox="0 0 {W} {H}" role="img" aria-label="{_esc(title)}">']
    parts.append(f'<line class="axis" x1="{zero:.1f}" y1="4" x2="{zero:.1f}" y2="{H - 8}"/>')
    for i, (label, v) in enumerate(bars):
        y = 8 + i * row
        x0, x1 = sorted((zero, px(v)))
        color = _PALETTE[i % len(_PALETTE)]
        val = _fmt(v, unit)
        parts.append(f'<text class="lbl" x="{L - 8}" y="{y + 13}" text-anchor="end">{_esc(_trunc(label))}</text>')
        parts.append(
            f'<rect x="{x0:.1f}" y="{y}" width="{max(x1 - x0, 1.0):.1f}" height="{row - 8}" rx="3" fill="{color}">'
            f"<title>{_esc(label)}: {_esc(val)}</title></rect>"
        )
        parts.append(f'<text class="val" x="{max(x1, zero) + 6:.1f}" y="{y + 13}">{_esc(val)}</text>')
    parts.append("</svg>")
    return _figure("bar", title, "".join(parts), "", gray)


def _quantile_chart(title: str, items: Sequence[tuple[str, Sequence[tuple[str, float]]]], gray: bool,
                    unit: str = "") -> str:
    """Each item = ``(label, [(quantile_name, value), ...])`` drawn as a range line with one dot per quantile."""
    items = [(lab, qs) for lab, qs in items if qs][:20]
    if not items:
        return _empty_chart(title)
    vals = [v for _, qs in items for _, v in qs]
    lo, hi = min(0.0, min(vals)), max(vals)
    if hi <= lo:
        hi = lo + 1.0
    W, L, R, row = 640, 190, 90, 26
    H = len(items) * row + 34
    pw = W - L - R
    names = list(dict.fromkeys(n for _, qs in items for n, _ in qs))
    colors = {n: _PALETTE[i % len(_PALETTE)] for i, n in enumerate(names)}

    def px(v: float) -> float:
        return L + (v - lo) / (hi - lo) * pw

    parts = [f'<svg class="chart-svg" viewBox="0 0 {W} {H}" role="img" aria-label="{_esc(title)}">']
    for t in _axis_ticks(lo, hi):
        x = px(t)
        parts.append(f'<line class="grid" x1="{x:.1f}" y1="4" x2="{x:.1f}" y2="{H - 26}"/>')
        parts.append(f'<text class="tick" x="{x:.1f}" y="{H - 10}" text-anchor="middle">{_esc(_fmt(t, unit))}</text>')
    for i, (label, qs) in enumerate(items):
        y = 14 + i * row
        xs = [px(v) for _, v in qs]
        parts.append(f'<text class="lbl" x="{L - 8}" y="{y + 4}" text-anchor="end">{_esc(_trunc(label))}</text>')
        parts.append(f'<line class="range" x1="{min(xs):.1f}" y1="{y}" x2="{max(xs):.1f}" y2="{y}"/>')
        for (name, v), x in zip(qs, xs):
            parts.append(
                f'<circle cx="{x:.1f}" cy="{y}" r="4.5" fill="{colors[name]}"><title>{_esc(label)} {_esc(name)}: '
                f"{_esc(_fmt(v, unit))}</title></circle>"
            )
        parts.append(f'<text class="val" x="{max(xs) + 8:.1f}" y="{y + 4}">{_esc(_fmt(qs[-1][1], unit))}</text>')
    parts.append("</svg>")
    legend = "".join(f'<span class="lg"><i style="background:{c}"></i>{_esc(n)}</span>' for n, c in colors.items())
    return _figure("quantile", title, "".join(parts), f'<div class="legend">{legend}</div>', gray)


# ---------------------------------------------------------------------------
# per-question chart selection (all values read from Section.rows)
# ---------------------------------------------------------------------------


def _label(r: Mapping[str, Any], *keys: str) -> str:
    parts = [str(r.get(k)) for k in keys if r.get(k) not in (None, "", "all")]
    return "/".join(parts) or "?"


def _bars(rows: Iterable[Mapping[str, Any]], value_key: str, *label_keys: str) -> list[tuple[str, float]]:
    out = []
    for r in rows:
        v = _num(r.get(value_key))
        if v is not None:
            out.append((_label(r, *label_keys), v))
    return out


def _quantiles(rows: Iterable[Mapping[str, Any]], keys: Sequence[tuple[str, str]],
               *label_keys: str) -> list[tuple[str, list[tuple[str, float]]]]:
    out = []
    for r in rows:
        qs = [(name, _num(r.get(k))) for name, k in keys]
        clean = [(n, v) for n, v in qs if v is not None]
        if clean:
            out.append((_label(r, *label_keys), clean))
    return out


def _kind(rows: Iterable[Mapping[str, Any]], kind: str) -> list[Mapping[str, Any]]:
    return [r for r in rows if r.get("kind") == kind]


def _dual_bars(rows: Sequence[Mapping[str, Any]], key_fmt: str,
                *, model_key: str = "model") -> list[tuple[str, float]]:
    """One bar per side (A / B) of a dual-review row; ``key_fmt`` uses ``{}`` for the side letter."""
    out: list[tuple[str, float]] = []
    for r in rows:
        for side in ("a", "b"):
            v = _num(r.get(key_fmt.format(side)))
            if v is None:
                continue
            name = _label(r, model_key + "_" + side)
            out.append((f"{side.upper()}: {name}", v))
    return out


def _charts(q: int, rows: list[dict[str, Any]], gray: bool) -> list[str]:
    """Inline-SVG charts for the v2 row shapes (every value comes from ``Section.rows``)."""
    if q == 1:
        base = [r for r in rows if r.get("kind") in (None, "weekly_capacity")] or rows
        pts = []
        for r in base:
            y = _num(r.get("weekly_capacity_tokens"))
            if y is not None and r.get("period") is not None:
                pts.append((_label(r, "scope"), str(r.get("period")), y))
        per_pct = []
        for r in base:
            v = _num(r.get("tokens_per_1pct_total"))
            if v is not None:
                per_pct.append((f"{_label(r, 'scope')} {r.get('period')}", v))
        return [
            _line_chart("推算满周 100% Token 容量（按重置周期）", pts, gray),
            _bar_chart("每 1% 额度对应 Token（总量）", per_pct, gray, "tokens"),
        ]
    if q == 2:
        pairs = [r for r in rows if r.get("kind") in ("dual_pair", "same_model_pair")]
        ratio = []
        for r in pairs:
            v = _num(r.get("token_ratio_avg"))
            if v is not None:
                ratio.append((f"{_label(r, 'model_a')} vs {_label(r, 'model_b')}", v))
        return [
            _bar_chart("同题总 Token 比 token_ratio_avg（A ÷ B，< 1 = A 更省）", ratio, gray, "x"),
            _bar_chart("双路同题平均总 Token", _dual_bars(pairs, "avg_tokens_{}"), gray, "tokens"),
        ]
    if q == 3:
        ds = _kind(rows, "dual_speed")
        out = [
            _bar_chart("有效干活速率（等价任务/小时，越高越快）",
                       _dual_bars(ds, "effective_tasks_per_hour_{}"), gray, "per_hour"),
            _bar_chart("同题中位端到端耗时（秒，越低越快）",
                       _dual_bars(ds, "median_sec_{}"), gray, "seconds"),
        ]
        rd = _kind(rows, "role_duration")
        if rd:
            out.append(_quantile_chart(
                "同角色端到端耗时 p50 / p90（秒）",
                _quantiles(rd, (("p50", "p50"), ("p90", "p90")), "role", "model_id", "peak_offpeak"),
                gray, "seconds"))
        return out
    if q == 4:
        base = [r for r in rows if r.get("kind") in ("scope_rank", "no_history")] or rows
        conf: list[tuple[str, float]] = []
        gift: list[tuple[str, float]] = []
        for r in base:
            label = _label(r, "scope")
            if r.get("kind") == "no_history":
                label += "（缺历史观测）"
            v = _num(r.get("confirmed_total"))
            if v is not None:
                conf.append((label, v))
            g = _num(r.get("gifted_pct_total"))
            if g is not None:
                gift.append((label, g))
        return [
            _bar_chart("提前免费重置确认次数", conf, gray),
            _bar_chart("累计白送周额度 %", gift, gray, "pct"),
        ]
    if q == 5:
        base = _kind(rows, "hold_calibration") or rows
        meas: list[tuple[str, float]] = []
        par: list[tuple[str, float]] = []
        for r in base:
            tag = f"{_label(r, 'scope')}/{r.get('window', '?')}"
            for key, name in (("avg_pct_per_task", "实占"), ("current_hold_pct", "预扣")):
                v = _num(r.get(key))
                if v is not None:
                    meas.append((f"{tag} {name}", v))
            for key, name in (("parallel_expected_pct", "并行实占"),
                              ("parallel_current_hold_total", "并行预扣")):
                v = _num(r.get(key))
                if v is not None:
                    par.append((f"{tag} {name}", v))
        return [
            _bar_chart("每任务实占% vs 当前预扣%", meas, gray, "pct"),
            _bar_chart("并行同尺度：k_max × 实占% vs k_max × 预扣%", par, gray, "pct"),
        ]
    if q == 6:
        st = _kind(rows, "same_task_sub_cost")
        eff = _bars(_kind(rows, "effective_task_cost"), "cost_per_effective_task", "account_id", "role")
        waste = _bars(_kind(rows, "quota_scope"), "idle_hours_after_saturation", "scope")
        return [
            _bar_chart("同题单次真实月费（USD，越低越省）", _dual_bars(st, "real_sub_cost_usd_{}"), gray, "usd4"),
            _bar_chart("有效任务真实月费（按活跃日折算，USD）", eff, gray, "usd"),
            _bar_chart("打满后空等小时数（浪费结构）", waste, gray, "hours"),
        ]
    if q == 7:
        ba = _kind(rows, "before_after_tokens")
        delta: list[tuple[str, float]] = []
        for r in ba:
            v = _num(r.get("delta_median_pct"))
            if v is not None:
                delta.append((f"{_label(r, 'role', 'model_id')} {r.get('effort') or '—'}", v))
        return [_bar_chart("改动前后中位 Token 变化%（负 = 省 Token）", delta, gray, "pct")]
    return []


# ---------------------------------------------------------------------------
# HTML page
# ---------------------------------------------------------------------------

_CSS = """
:root{--bg:#f4f6fa;--card:#fff;--ink:#1d2433;--muted:#667085;--line:#e3e8ef;--accent:#3b6fd8;
--ok:#1f8a5b;--okbg:#e5f5ec;--warn:#9a6a00;--warnbg:#fff4d6;--bad:#b42318;--badbg:#fde8e7;--gray:#8a94a6;--graybg:#eef0f4}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",
"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif}
header.top{padding:24px 32px 12px}
header.top h1{margin:0 0 6px;font-size:22px}
.meta{color:var(--muted);font-size:13px;display:flex;flex-wrap:wrap;gap:6px 18px}
.warnings{margin:10px 0 0;padding:8px 12px;border-radius:8px;background:var(--warnbg);color:var(--warn);font-size:13px}
.warnings ul{margin:4px 0 0 18px;padding:0}
.toolbar{position:sticky;top:0;z-index:5;display:flex;gap:8px;align-items:center;padding:10px 32px;
background:rgba(244,246,250,.94);border-bottom:1px solid var(--line)}
.toolbar span{color:var(--muted);font-size:13px;margin-right:4px}
.toolbar button{border:1px solid var(--line);background:var(--card);color:var(--ink);padding:5px 12px;border-radius:999px;
cursor:pointer;font:inherit;font-size:13px}
.toolbar button.active{background:var(--accent);border-color:var(--accent);color:#fff}
main{padding:16px 32px 40px;max-width:1280px}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:12px;margin-bottom:22px}
.card{display:block;text-decoration:none;color:inherit;background:var(--card);border:1px solid var(--line);
border-radius:12px;padding:12px 14px;box-shadow:0 1px 2px rgba(16,24,40,.04)}
.card .qn{font-weight:700;color:var(--accent)}
.card .t{display:block;margin:4px 0 8px;font-size:13px}
.card.grayed{background:var(--graybg);color:var(--gray)}
section.q{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 20px;margin:0 0 18px;
box-shadow:0 1px 3px rgba(16,24,40,.05)}
section.q h2{margin:0 0 10px;font-size:17px;display:flex;flex-wrap:wrap;align-items:center;gap:8px}
section.q h2 .qn{color:var(--accent)}
section.q.grayed{background:#f8f9fb}
section.q.grayed h2,section.q.grayed .tbl-scroll,section.q.grayed .charts{filter:grayscale(1);opacity:.78}
section.q h3{font-size:14px;margin:0}
.pill{display:inline-block;font-size:12px;font-weight:600;padding:2px 9px;border-radius:999px;white-space:nowrap}
.s-ok{background:var(--okbg);color:var(--ok)}
.s-insufficient_sample,.s-quota_saturated{background:var(--warnbg);color:var(--warn)}
.s-high_unattributed,.s-field_missing{background:var(--badbg);color:var(--bad)}
.gray-reason{border-left:4px solid var(--gray);background:var(--graybg);padding:8px 12px;border-radius:6px;margin:0 0 12px;
font-size:13px}
.gray-reason ul{margin:4px 0 0 18px;padding:0}
.manual{margin:12px 0 0;padding:8px 12px;border-radius:8px;background:#eaf1ff;color:#24448f;font-weight:600}
.charts{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:14px;margin:6px 0 14px}
figure.chart{margin:0;border:1px solid var(--line);border-radius:10px;padding:10px 12px;background:#fcfdff}
figure.chart figcaption{font-size:13px;font-weight:600;margin-bottom:6px;display:flex;gap:8px;flex-wrap:wrap}
.chart-note{font-weight:500;color:var(--gray)}
.chart-svg{width:100%;height:auto;display:block}
.chart-svg .grid{stroke:var(--line);stroke-width:1}
.chart-svg .axis{stroke:#98a2b3;stroke-width:1}
.chart-svg .range{stroke:#98a2b3;stroke-width:3;stroke-linecap:round}
.chart-svg text{font-size:11px;fill:#475467}
.chart-svg .val{fill:var(--ink);font-weight:600}
.chart-empty{border:1px dashed var(--line);border-radius:10px;padding:18px;color:var(--muted);display:flex;flex-direction:column;
gap:4px;background:#fafbfc}
.legend{display:flex;flex-wrap:wrap;gap:6px 14px;margin-top:6px;font-size:12px;color:var(--muted)}
.lg i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:-1px}
.tbl-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin:14px 0 6px}
input.filter{border:1px solid var(--line);border-radius:8px;padding:5px 10px;font:inherit;font-size:13px;min-width:200px}
.tbl-scroll{overflow:auto;max-height:420px;border:1px solid var(--line);border-radius:10px}
table.data{border-collapse:collapse;width:100%;font-size:12.5px;font-variant-numeric:tabular-nums}
table.data th,table.data td{padding:6px 10px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
table.data th{position:sticky;top:0;background:#f2f4f8;cursor:pointer;user-select:none;font-weight:600}
table.data th[data-dir=asc]::after{content:" \\25B2";font-size:10px}
table.data th[data-dir=desc]::after{content:" \\25BC";font-size:10px}
table.data tbody tr:hover{background:#f6f9ff}
tr.row-gray td{color:var(--gray);background:#fafafa}
.muted{color:var(--muted);font-size:12px}
.strip-wrap{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-bottom:12px}
.chart-svg .strip-q{fill:#fff;font-size:12px;font-weight:700}
footer{color:var(--muted);font-size:12px;padding:0 32px 30px}
body[data-view=ok] section.q.grayed,body[data-view=ok] .card.grayed{display:none}
body[data-view=gray] section.q:not(.grayed),body[data-view=gray] .card:not(.grayed){display:none}
@media (max-width:720px){main,header.top,.toolbar{padding-left:14px;padding-right:14px}.charts{grid-template-columns:1fr}}
.method-box{margin:0 0 12px;padding:12px 14px;border:1px solid #cfe0ff;background:#f5f9ff;border-radius:10px}
.method-box h3{margin:0 0 8px;font-size:14px;color:#24448f}
.method-box .m-row{display:flex;gap:10px;margin:6px 0;align-items:flex-start}
.method-box .m-label{flex:0 0 72px;font-weight:600;color:#24448f;font-size:12.5px}
.method-box .m-body{flex:1;min-width:0}
.method-box p{margin:0}
.method-box .m-fallback{margin:0;color:var(--muted)}
.method-box .m-formulas{display:flex;flex-direction:column;gap:4px}
.method-box code.formula{display:block;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
font-size:12.5px;background:#fff;border:1px solid var(--line);border-radius:6px;padding:4px 8px;
white-space:pre-wrap;word-break:break-word}
.method-box ul{margin:0;padding-left:18px}
td.cell-good{color:var(--ok);font-weight:600}
td.cell-bad{color:var(--bad);font-weight:600}
td.cell-flat{color:var(--muted)}
td.cell-muted{color:var(--muted)}
"""

_JS = """
(function () {
  function val(td, type) {
    var v = td ? td.getAttribute('data-v') : '';
    if (type === 'num') { var f = parseFloat(v); return isNaN(f) ? null : f; }
    return (v || '').toLowerCase();
  }
  Array.prototype.forEach.call(document.querySelectorAll('table.data'), function (tbl) {
    var ths = tbl.querySelectorAll('th[data-sort]');
    Array.prototype.forEach.call(ths, function (th, idx) {
      th.addEventListener('click', function () {
        var type = th.getAttribute('data-sort');
        var dir = th.getAttribute('data-dir') === 'asc' ? 'desc' : 'asc';
        Array.prototype.forEach.call(ths, function (o) { o.removeAttribute('data-dir'); });
        th.setAttribute('data-dir', dir);
        var body = tbl.tBodies[0];
        var rows = Array.prototype.slice.call(body.rows);
        rows.sort(function (a, b) {
          var x = val(a.cells[idx], type), y = val(b.cells[idx], type);
          if (x === null && y === null) { return 0; }
          if (x === null) { return 1; }
          if (y === null) { return -1; }
          var r = x < y ? -1 : (x > y ? 1 : 0);
          return dir === 'asc' ? r : -r;
        });
        rows.forEach(function (r) { body.appendChild(r); });
      });
    });
  });
  Array.prototype.forEach.call(document.querySelectorAll('input[data-filter]'), function (inp) {
    inp.addEventListener('input', function () {
      var tbl = document.getElementById(inp.getAttribute('data-filter'));
      if (!tbl) { return; }
      var q = inp.value.trim().toLowerCase();
      Array.prototype.forEach.call(tbl.tBodies[0].rows, function (r) {
        r.hidden = q !== '' && r.textContent.toLowerCase().indexOf(q) < 0;
      });
    });
  });
  var btns = document.querySelectorAll('button[data-show]');
  Array.prototype.forEach.call(btns, function (btn) {
    btn.addEventListener('click', function () {
      document.body.setAttribute('data-view', btn.getAttribute('data-show'));
      Array.prototype.forEach.call(btns, function (b) { b.classList.toggle('active', b === btn); });
    });
  });
})();
"""


def _metric_units(r: Mapping[str, Any], col: str) -> str:
    return str(r.get("unit") or "") if col == "value" else ""


_ROW_SKIP: Mapping[int, tuple[str, ...]] = {5: ("kind", "segments")}


def _method_box(sec: Mapping[str, Any]) -> str:
    """Always-expanded 「评估方式与计算公式」 card; tolerates legacy JSON without ``methodology``."""
    m = sec.get("methodology")
    if not isinstance(m, Mapping):
        m = {}
    how = m.get("how")
    formulas = [str(x) for x in (m.get("formulas") or []) if x not in (None, "")]
    explain = m.get("explain")
    caveats = [str(x) for x in (m.get("caveats") or []) if x not in (None, "")]
    parts = ['<div class="method-box">', "<h3>评估方式与计算公式</h3>"]
    if not (how or formulas or explain or caveats):
        parts.append('<p class="m-fallback">本报告未附带评估方式说明（旧版 JSON 无 methodology 字段）。</p>')
        parts.append("</div>")
        return "".join(parts)
    parts.append(
        '<div class="m-row"><span class="m-label">怎么评估</span>'
        f'<div class="m-body"><p>{_esc(how) if how else "—"}</p></div></div>'
    )
    f_html = "".join(f'<code class="formula">{_esc(f)}</code>' for f in formulas)
    parts.append(
        '<div class="m-row"><span class="m-label">计算公式</span>'
        f'<div class="m-body"><div class="m-formulas">{f_html}</div></div></div>'
    )
    parts.append(
        '<div class="m-row"><span class="m-label">怎么看</span>'
        f'<div class="m-body"><p>{_esc(explain) if explain else "—"}</p></div></div>'
    )
    c_html = "".join(f"<li>{_esc(c)}</li>" for c in caveats)
    parts.append(
        '<div class="m-row"><span class="m-label">注意事项</span>'
        f'<div class="m-body"><ul>{c_html}</ul></div></div>'
    )
    parts.append("</div>")
    return "".join(parts)


def _q7_cell_cls(q: int) -> Callable[[Mapping[str, Any], str], str] | None:
    """Q7 verdict cell colour: green / red only when both sides have n >= 10."""
    if q != 7:
        return None

    def _cls(r: Mapping[str, Any], col: str) -> str:
        if col != "verdict":
            return ""
        n_before, n_after = r.get("n_before"), r.get("n_after")
        enough = (isinstance(n_before, int) and not isinstance(n_before, bool) and n_before >= 10
                  and isinstance(n_after, int) and not isinstance(n_after, bool) and n_after >= 10)
        if not enough:
            return "cell-muted"
        return {"improved": "cell-good", "regressed": "cell-bad", "flat": "cell-flat"}.get(
            str(r.get("verdict")), "")

    return _cls


def _section_html(sec: Mapping[str, Any]) -> str:
    q_raw = sec.get("question")
    q = int(q_raw) if isinstance(q_raw, int) and not isinstance(q_raw, bool) else 0
    st = _status(sec.get("status"))
    gray = st != "ok"
    title = sec.get("title") or SECTION_TITLES.get(q, "")
    rows = _rows(sec)
    parts = [
        f'<section class="q{" grayed" if gray else ""}" id="q{q}" data-status="{_esc(st)}">',
        f'<h2><span class="qn">Q{q}</span><span>{_esc(title)}</span>{_pill(st)}</h2>',
        _method_box(sec),
    ]
    if gray:
        items = "".join(f"<li>{_esc(r)}</li>" for r in _gray_reasons(sec))
        parts.append(
            f'<div class="gray-reason"><strong>置灰原因（{_esc(STATUS_LABELS.get(st, st))}）</strong>：'
            f"数据条件不满足，本问暂不下结论。<ul>{items}</ul></div>"
        )
    parts.append(f'<div class="charts">{"".join(_charts(q, rows, gray))}</div>')

    mets = [{"key": m.get("key"), "value": m.get("value"), "unit": m.get("unit"), "status": m.get("status"),
             "n": m.get("n"), "note": m.get("note")} for m in _metrics(sec)]
    if mets:
        tid = f"q{q}-metrics"
        parts.append(f'<div class="tbl-head"><h3>指标（{len(mets)}）</h3>{_filter_box(tid)}</div>')
        parts.append(_table(tid, ["key", "value", "unit", "status", "n", "note"], mets, units=_metric_units))

    groups: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault(str(r.get("kind") or (f"track {r['track']}" if r.get("track") else "rows")), []).append(r)
    if not groups:
        parts.append('<p class="muted">明细：暂无数据行。</p>')
    for gi, (name, grows) in enumerate(groups.items()):
        tid = f"q{q}-rows-{gi}"
        parts.append(f'<div class="tbl-head"><h3>明细 · {_esc(name)}（{len(grows)}）</h3>{_filter_box(tid)}</div>')
        parts.append(_table(tid, _columns(grows, skip=_ROW_SKIP.get(q, ("kind",))), grows,
                            cell_cls=_q7_cell_cls(q)))
    if q == 5:
        parts.append(f'<p class="manual">{_esc(MANUAL_CONFIRM_NOTE)}</p>')
    parts.append("</section>")
    return "".join(parts)


def _card_html(sec: Mapping[str, Any]) -> str:
    q = sec.get("question")
    st = _status(sec.get("status"))
    title = sec.get("title") or SECTION_TITLES.get(q, "")  # type: ignore[arg-type]
    gray = " grayed" if st != "ok" else ""
    return (
        f'<a class="card{gray}" href="#q{_esc(q)}"><span class="qn">Q{_esc(q)}</span>'
        f'<span class="t">{_esc(title)}</span>{_pill(st)}</a>'
    )


_STATUS_COLORS: Mapping[str, str] = {
    "ok": "#2e9e6b",
    "insufficient_sample": "#e0a526",
    "quota_saturated": "#d9822b",
    "high_unattributed": "#d14b5a",
    "field_missing": "#98a2b3",
}


def _status_strip(secs: Sequence[Mapping[str, Any]]) -> str:
    """Inline SVG overview: one cell per question colored by its data status (always drawn, even when empty)."""
    n = max(len(secs), 1)
    W, H, gap = 640, 46, 6
    cw = (W - gap * (n - 1)) / n
    parts = [f'<svg class="chart-svg status-strip" viewBox="0 0 {W} {H}" role="img" aria-label="status overview">']
    if not secs:
        parts.append(f'<rect x="0" y="0" width="{W}" height="28" rx="6" fill="#eef0f4"/>')
        parts.append(f'<text class="tick" x="{W / 2}" y="18" text-anchor="middle">暂无数据</text>')
    for i, s in enumerate(secs):
        st = _status(s.get("status"))
        x = i * (cw + gap)
        parts.append(
            f'<rect x="{x:.1f}" y="0" width="{cw:.1f}" height="28" rx="6" fill="{_STATUS_COLORS[st]}">'
            f"<title>Q{_esc(s.get('question'))} {_esc(st)}</title></rect>"
        )
        parts.append(
            f'<text class="strip-q" x="{x + cw / 2:.1f}" y="18" text-anchor="middle">Q{_esc(s.get("question"))}</text>'
        )
        parts.append(
            f'<text class="tick" x="{x + cw / 2:.1f}" y="42" text-anchor="middle">{_esc(STATUS_LABELS.get(st, st))}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _assert_offline(page: str) -> str:
    m = _FORBIDDEN_RE.search(page)
    if m:  # pragma: no cover - dynamic text is defanged by _esc; this guards the static template
        raise ValueError(f"dashboard HTML contains an external reference near {page[max(0, m.start() - 40):m.end()]!r}")
    return page


def render_html(report: dict[str, Any]) -> str:
    """Single-file offline HTML dashboard (inline CSS/JS/SVG, zero external references)."""
    secs = _sections(report)
    pw = report.get("peak_window") if isinstance(report.get("peak_window"), Mapping) else {}
    meta = [
        _window_text(report),
        f"generated_at={_ts(report.get('generated_at'))}",
        f"db={report.get('db_path', '?')}",
        f"subscriptions_loaded={'yes' if report.get('subscriptions_loaded') else 'no'}",
        f"peak={pw.get('active_hours', '?')} {pw.get('tz', '')}",
    ]
    warnings = [str(w) for w in (report.get("warnings") or [])]
    warn_html = ""
    if warnings:
        warn_html = (
            '<div class="warnings"><strong>warnings</strong><ul>'
            + "".join(f"<li>{_esc(w)}</li>" for w in warnings)
            + "</ul></div>"
        )
    legend = " ".join(_pill(s) for s in STATUS_ORDER)
    n_gray = sum(1 for s in secs if _status(s.get("status")) != "ok")
    page = "".join([
        '<!DOCTYPE html>\n<html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>agent-broker 用量回顾 Dashboard</title>",
        f"<style>{_CSS}</style></head>",
        '<body data-view="all">',
        '<header class="top"><h1>agent-broker 用量回顾 Dashboard</h1>',
        f'<div class="meta">{"".join(f"<span>{_esc(m)}</span>" for m in meta)}</div>{warn_html}</header>',
        '<nav class="toolbar"><span>显示：</span>',
        '<button type="button" class="active" data-show="all">全部</button>',
        '<button type="button" data-show="ok">只看 ok</button>',
        f'<button type="button" data-show="gray">只看置灰（{n_gray}）</button></nav>',
        f'<main><div class="strip-wrap">{_status_strip(secs)}</div>',
        f'<div class="cards">{"".join(_card_html(s) for s in secs)}</div>',
        "".join(_section_html(s) for s in secs),
        "</main>",
        f"<footer><p>状态说明：{legend}</p><p>非 ok 的问题一律置灰并列出原因，不下结论；"
        "所有数字都来自报告里的 metrics / rows。本页是离线单文件，不加载任何外部资源。</p></footer>",
        f"<script>{_JS}</script></body></html>\n",
    ])
    return _assert_offline(page)


# ---------------------------------------------------------------------------
# snapshot
# ---------------------------------------------------------------------------


def default_reports_dir(state_dir: Path) -> Path:
    """``{state_dir}/reports`` (default state dir: ``~/.local/state/agent-broker``)."""
    return Path(state_dir) / "reports"


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_snapshot(report: dict[str, Any], out_dir: Path, *, today: date | None = None) -> tuple[Path, Path]:
    """Write ``dashboard-YYYY-MM-DD.html`` + same-name ``.json`` into ``out_dir`` (created if needed).

    Returns ``(html_path, json_path)``. Same-day reruns overwrite atomically (temp file + ``os.replace``).
    """
    day = today or date.today()
    out = Path(out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    stem = f"dashboard-{day.isoformat()}"
    html_path, json_path = out / f"{stem}.html", out / f"{stem}.json"
    _atomic_write(html_path, render_html(report))
    _atomic_write(json_path, report_to_json(report) + "\n")
    return html_path, json_path
