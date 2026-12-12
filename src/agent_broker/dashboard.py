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
        if unit == "seconds":
            return f"{f:,.0f}s"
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
    parts: list[str] = []
    for r in _rows(sec)[:2]:
        p = f"{r.get('model_id', '?')}/{r.get('role', '?')}: 7d {_pct(r.get('current_7d'))}→{_pct(r.get('suggest_7d'))}"
        if r.get("suggest_5h") is not None or r.get("current_5h") is not None:
            p += f", 5h {_pct(r.get('current_5h'))}→{_pct(r.get('suggest_5h'))}"
        p += f" ({r.get('recommendation', 'keep')})"
        parts.append(p)
    if not parts:
        return "  建议：暂无可用分组"
    extra = len(_rows(sec)) - len(parts)
    text = "; ".join(parts) + (f"; 另有 {extra} 组" if extra > 0 else "")
    return ("  参考数值（置灰，仅列出不采纳）：" if gray else "  建议值：") + text


def _terminal_block(sec: Mapping[str, Any]) -> list[str]:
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
    if q == 5:
        lines.append(_q5_line(sec, gray))
        lines.append(f"  {MANUAL_CONFIRM_NOTE}")
    return lines


def render_terminal(report: dict[str, Any]) -> str:
    """Plain-text summary: a header plus 3–6 lines per question; non-``ok`` questions are grayed with reasons."""
    out = [f"agent-broker dashboard | {_window_text(report)} | db={report.get('db_path', '?')}"]
    warnings = [str(w) for w in (report.get("warnings") or [])]
    if warnings:
        out.append("warnings: " + "; ".join(warnings[:5]) + (f"; +{len(warnings) - 5}" if len(warnings) > 5 else ""))
    out.append("")
    for sec in _sections(report):
        out.extend(_terminal_block(sec))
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


def _table(tid: str, columns: Sequence[str], rows: Sequence[Mapping[str, Any]], *,
           units: Callable[[Mapping[str, Any], str], str] | None = None) -> str:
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
            unit = units(r, c) if units else ""
            cells.append(f'<td data-v="{_esc(_sort_value(v))}">{_esc(_fmt(v, unit, c))}</td>')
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


def _charts(q: int, rows: list[dict[str, Any]], gray: bool) -> list[str]:
    if q == 1:
        pts = []
        base = [r for r in rows if r.get("peak_offpeak") in (None, "all")] or rows
        for r in base:
            y = _num(r.get("cost_per_1pct"))
            if y is not None and r.get("period") is not None:
                pts.append((_label(r, "scope", "channel"), str(r.get("period")), y))
        return [_line_chart("cost_per_1pct 趋势（按重置周期，USD / 1%）", pts, gray)]
    if q == 2:
        track_a = [r for r in rows if r.get("track") == "A"]
        return [_bar_chart("Track A 单位消耗比 cost_ratio（a ÷ b）", _bars(track_a, "cost_ratio", "pair_key", "role",
                                                                          "segment"), gray)]
    if q == 3:
        rd = _kind(rows, "role_duration")
        return [_quantile_chart("同角色端到端耗时 p50 / p90（秒）",
                                _quantiles(rd, (("p50", "p50"), ("p90", "p90")), "role", "model_id", "peak_offpeak"),
                                gray, "seconds")]
    if q == 4:
        return [_bar_chart("免费提前 Reset 次数（early_clear）", _bars(rows, "early_clear_count", "scope"), gray)]
    if q == 5:
        return [_quantile_chart("单任务成本分位 p50 / p90 / p95（USD）",
                                _quantiles(rows, (("p50", "p50_cost_usd"), ("p90", "p90_cost_usd"),
                                                  ("p95", "p95_cost_usd")), "model_id", "role"), gray, "usd")]
    if q == 6:
        return [
            _bar_chart("订阅 ROI（API 等值成本 ÷ 月费）", _bars(_kind(rows, "roi"), "roi", "account_id"), gray),
            _bar_chart("各额度 scope 最新 7d 已用 %", _bars(_kind(rows, "quota_scope"), "latest_used_7d", "scope"), gray),
        ]
    if q == 7:
        return [_bar_chart("各阶段同角色中位成本（USD）",
                           _bars(_kind(rows, "segment_role"), "median_cost_usd", "segment", "role"), gray, "usd")]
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
        parts.append(_table(tid, _columns(grows), grows))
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
