"""Terminal summary + self-contained offline HTML dashboard for `analytics.build_report` (plan §5 / T10).

Pure presentation: every number shown comes from the report's `Section.metrics` / `Section.rows`.
Sections whose status is not `ok` are always grayed out with their reason and never get a conclusion.

Page layout (v3, "one glance"):

* every `<section class="q">` holds exactly three things, in this order —
  (1) `<div class="takeaways">` plain-language conclusions (winner first, multiple already computed),
  (2) `<div class="chart-single">` with exactly **one** inline SVG comparison chart,
  (3) `<div class="method-box">` 评估方式与计算公式 (always expanded);
* all raw metrics tables and detail row tables live in one collapsed
  `<details class="raw-appendix" id="raw-appendix">` at the very bottom of the page;
* `render_html(report)` is one HTML file with inline CSS, plain JS (sort / filter / status toggle) and inline
  SVG charts. It references nothing outside itself: no CDN, no external font/JS/CSS, no `http(s)://`.
* `render_terminal(report)` – a few lines per question, same plain-language conclusions.
* `write_snapshot(report, out_dir, today=...)` – writes `dashboard-YYYY-MM-DD.html` and the matching
  `dashboard-YYYY-MM-DD.json` into `out_dir` and returns `(html_path, json_path)`.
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

from .analytics import MANUAL_CONFIRM_NOTE, SECTION_TITLES, SINGLE_LANE_REASON_LABELS, STATUS_ORDER
from .analytics import _classify_cost_verdict

STATUS_LABELS: Mapping[str, str] = {
    "ok": "正常",
    "insufficient_sample": "样本不足",
    "quota_saturated": "额度饱和",
    "high_unattributed": "未归因占比高",
    "field_missing": "缺字段或缺数据源",
}
MAX_TABLE_ROWS = 500
MAX_REASONS = 3
MAX_TAKEAWAYS = 3
_FORBIDDEN_RE = re.compile(r"https?://|//cdn", re.IGNORECASE)
_A_COLOR = "#3b6fd8"
_B_COLOR = "#e07b39"
_GOOD = "#1f8a5b"
_BAD = "#b42318"
_GRAY = "#98a2b3"
_VENDORS: Mapping[str, str] = {
    "claude": "Claude", "codex": "Codex", "glm": "GLM", "minimax": "MiniMax", "agy": "Agy",
    "gemini": "Gemini", "openai": "OpenAI",
    "anthropic_compat": "Compat", "deepseek": "DeepSeek", "bailian": "Bailian",
    "volcengine": "Volcengine",
}
_GEN_RE = re.compile(r"config_generation:(\d+)\s*->\s*config_generation:(\d+)")


# ---------------------------------------------------------------------------
# shared helpers
# ---------------------------------------------------------------------------


def _num(v: Any) -> float | None:
    """Finite float or `None` (bools, strings, NaN and inf are not numbers here)."""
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
    """Human-friendly value text; `—` for missing / non-finite values."""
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
            return "$" + f"{f:,.2f}"
        if unit == "usd_per_pct":
            return "$" + f"{f:,.4g}" + "/1%"
        if unit == "usd4":
            return "$" + f"{f:,.4f}"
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
    """Recursively replace non-finite floats with `None` so the JSON stays strictly valid."""
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    if isinstance(obj, Mapping):
        return {str(k): _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize(v) for v in obj]
    return obj


def report_to_json(report: Mapping[str, Any]) -> str:
    """Strict JSON text of `report` (non-finite numbers -> `null`)."""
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


def _metric_value(sec: Mapping[str, Any], key: str) -> float | None:
    for m in _metrics(sec):
        if m.get("key") == key:
            return _num(m.get("value"))
    return None


def _gray_reasons(sec: Mapping[str, Any]) -> list[str]:
    """One short reason per non-`ok` metric; falls back to row-level status counts."""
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


def _label(r: Mapping[str, Any], *keys: str) -> str:
    parts = [str(r.get(k)) for k in keys if r.get(k) not in (None, "", "all")]
    return "/".join(parts) or "?"


def _kind(rows: Iterable[Mapping[str, Any]], kind: str) -> list[Mapping[str, Any]]:
    return [r for r in rows if r.get("kind") == kind]


def _vendor(scope: Any) -> str:
    """`claude:abc:default` -> `Claude` (friendly vendor name for plain-language lines)."""
    head = str(scope or "").split(":")[0].strip()
    if not head:
        return "?"
    return _VENDORS.get(head.lower(), head[:1].upper() + head[1:])


def _acct_name(r: Mapping[str, Any]) -> str:
    name = _vendor(r.get("driver") or r.get("scope"))
    bucket = r.get("bucket")
    if bucket not in (None, "", "all"):
        name += f" ({bucket})"
    return name


def _rate(v: Any) -> str:
    f = _num(v)
    return "—" if f is None else f"{f * 100:.1f}%"


def _plain_num(v: Any, digits: int = 1) -> str:
    f = _num(v)
    return "—" if f is None else f"{f:.{digits}f}"


def _usd(v: Any) -> str:
    f = _num(v)
    return "—" if f is None else "$" + f"{f:.3f}"


def _gen_label(segment_pair: Any) -> str:
    text = str(segment_pair or "")
    m = _GEN_RE.search(text)
    if m:
        return f"gen{m.group(1)}→{m.group(2)}"
    return text[:24] if text else "—"


# ---------------------------------------------------------------------------
# plain-language conclusions (shared by the terminal and the HTML takeaways)
# ---------------------------------------------------------------------------

# a conclusion line is [(lead_text, bold), (tail_text, bold)] — the lead is the bolded verdict
Line = list[tuple[str, bool]]


def _line(lead: str, tail: str = "") -> Line:
    return [(lead, True), (tail, False)]


def _plain(line: Line) -> str:
    return "".join(t for t, _ in line)


def _rich(line: Line) -> str:
    return "".join(f"<strong>{_esc(t)}</strong>" if bold else _esc(t) for t, bold in line if t)


def _pairs(rows: Sequence[Mapping[str, Any]], kinds: tuple[str, ...], n_key: str) -> list[Mapping[str, Any]]:
    """Real dual-review pairs (same-model self pairs dropped), richest sample first."""
    out = [r for r in rows
           if r.get("kind") in kinds and not r.get("same_model_pair") and _num(r.get(n_key)) is not None]
    return sorted(out, key=lambda r: -(_num(r.get(n_key)) or 0.0))


def _q1_latest(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Latest period per scope that actually has a projected full-week capacity, biggest first."""
    latest: dict[str, Mapping[str, Any]] = {}
    for r in rows:
        if r.get("kind") not in (None, "weekly_capacity"):
            continue
        if _num(r.get("weekly_capacity_tokens")) is None:
            continue
        scope = _label(r, "scope")
        prev = latest.get(scope)
        if prev is None or str(r.get("period") or "") >= str(prev.get("period") or ""):
            latest[scope] = r
    return sorted(latest.values(), key=lambda r: -(_num(r.get("weekly_capacity_tokens")) or 0.0))


def _q1_lines(rows: Sequence[Mapping[str, Any]]) -> list[Line]:
    lines: list[Line] = []
    for r in _q1_latest(rows)[:MAX_TAKEAWAYS]:
        cap = _num(r.get("weekly_capacity_tokens")) or 0.0
        burned = _num(r.get("burned_pct"))
        tail = f"（已用 {burned:.0f}%）" if burned is not None else ""
        lines.append(_line(f"{_acct_name(r)} 满周约 {cap / 1e8:.1f} 亿 Token{tail}"))
    if not lines:
        lines.append(_line("暂无满周推算容量", "（还没有 burned_pct ≥ 10% 的达标周期，原始观测见附录）。"))
    pending = {_label(r, "scope") for r in rows
               if r.get("kind") in (None, "weekly_capacity") and _num(r.get("weekly_capacity_tokens")) is None}
    pending -= {_label(r, "scope") for r in _q1_latest(rows)}
    if pending:
        lines.append(_line(f"另有 {len(pending)} 个账号暂未推算", "（还在积累或未归因，原始观测见附录）。"))
    return lines


_COST_BASES = frozenset({"sub_implied", "sub_implied_upper", "api_list"})
_PRICED_VERDICTS = frozenset({"exact", "at_least", "upper_bound_only"})


def _q2_cost(r: Mapping[str, Any]) -> tuple[str, float, float] | None:
    """`(cost_verdict, cost_a, cost_b)` when both sides carry a valid implied cost, else `None` (= unpriced).

    Old JSON without `cost_verdict` derives it from `cost_basis_a/b`; missing basis, half fields or a verdict that
    contradicts the numbers all fall back to the Token-only wording.
    """
    ca, cb = _num(r.get("implied_cost_usd_a")), _num(r.get("implied_cost_usd_b"))
    if ca is None or cb is None or ca <= 0 or cb <= 0:
        return None
    verdict = r.get("cost_verdict")
    if verdict is None:
        ba, bb = r.get("cost_basis_a"), r.get("cost_basis_b")
        if ba not in _COST_BASES or bb not in _COST_BASES:
            return None
        verdict = _classify_cost_verdict(ca, cb, ba, bb)
    return (str(verdict), ca, cb) if verdict in _PRICED_VERDICTS else None


def _q2_usd(v: Any, upper: bool) -> str:
    f = _num(v)
    return "—" if f is None else ("≤" if upper else "") + "$" + f"{f:.4f}"


def _q2_cost_view(r: Mapping[str, Any], verdict: str, ca: float, cb: float) -> dict[str, Any]:
    """Winner-first view of one priced pair (ties go to A, matching `_classify_cost_verdict`)."""
    sides = []
    for s, c in (("a", ca), ("b", cb)):
        basis = r.get(f"cost_basis_{s}")
        upper = basis == "sub_implied_upper"
        tok = _num(r.get(f"avg_tokens_{s}"))
        sides.append({"name": _label(r, f"model_{s}"), "cost": c, "c": _q2_usd(c, upper),
                      "u": _q2_usd(r.get(f"implied_usd_per_1m_{s}"), upper),
                      "t": _compact_tokens(tok) if tok is not None else "—",
                      "f": _rate(r.get(f"fail_rate_{s}")), "api": basis == "api_list"})
    w, l = (sides[0], sides[1]) if ca <= cb else (sides[1], sides[0])
    pct = (l["cost"] - w["cost"]) / l["cost"] * 100.0
    if verdict == "exact":
        badge = f"{w['name']} 省钱 {pct:.0f}%"
    elif verdict == "at_least":
        badge = f"{w['name']} 至少省钱 {math.floor(pct + 1e-9)}%"
    else:
        badge = f"上界估 · {w['name']} 低 {pct:.0f}%"
    return {"win": w, "lose": l, "pct": pct, "badge": badge, "api": w["api"] or l["api"], "sides": sides}


def _q2_lines(rows: Sequence[Mapping[str, Any]]) -> list[Line]:
    lines: list[Line] = []
    for r in _pairs(rows, ("dual_pair", "same_model_pair"), "n_pairs_token")[:MAX_TAKEAWAYS]:
        ta, tb = _num(r.get("avg_tokens_a")), _num(r.get("avg_tokens_b"))
        if not ta or not tb:
            continue
        na, nb = _label(r, "model_a"), _label(r, "model_b")
        fa, fb = _rate(r.get("fail_rate_a")), _rate(r.get("fail_rate_b"))
        n = int(_num(r.get("n_pairs_token")) or 0)
        cost = _q2_cost(r)
        if cost is not None:
            verdict, ca, cb = cost
            v = _q2_cost_view(r, verdict, ca, cb)
            w, l = v["win"], v["lose"]
            api = "；含按量API参考价" if v["api"] else ""
            tail_rest = f"失败率 {w['f']} vs {l['f']}{api}）"
            if verdict == "upper_bound_only":
                lines.append(_line(
                    f"{w['name']} vs {l['name']}（按上界估：{w['c']} vs {l['c']}）",
                    f"（同题 {n} 次，上界差 {v['pct']:.0f}%，含未归因上界方向仅供参考；"
                    f"Token {w['t']} vs {l['t']}，单价 {w['u']} vs {l['u']}/1M；" + tail_rest,
                ))
                continue
            lead = (f"{w['name']} 比 {l['name']} 省钱 {v['pct']:.0f}%" if verdict == "exact"
                    else f"{w['name']} 比 {l['name']} 至少省钱 {math.floor(v['pct'] + 1e-9)}%")
            lines.append(_line(lead, f"（同题 {n} 次：{w['c']} vs {l['c']}；Token {w['t']} vs {l['t']}，"
                                     f"隐含单价 {w['u']} vs {l['u']}/1M；" + tail_rest))
            continue
        if ta <= tb:
            win, lose, wv, lv, fw, fl = na, nb, ta, tb, fa, fb
        else:
            win, lose, wv, lv, fw, fl = nb, na, tb, ta, fb, fa
        pct = (lv - wv) / lv * 100.0
        lines.append(_line(
            f"{win} 比 {lose} 省 {pct:.0f}% Token",
            f"（同题 {n} 次：平均 {_compact_tokens(wv)} vs {_compact_tokens(lv)}；失败率 {fw} vs {fl}）",
        ))
    if not lines:
        lines.append(_line("暂无有效双路同题配对", "，无法比较谁更省 Token。"))
    return lines


def _q3_lines(rows: Sequence[Mapping[str, Any]]) -> list[Line]:
    lines: list[Line] = []
    for r in _pairs(rows, ("dual_speed",), "n_pairs_duration")[:MAX_TAKEAWAYS]:
        sa, sb = _num(r.get("median_sec_a")), _num(r.get("median_sec_b"))
        if not sa or not sb:
            continue
        na, nb = _label(r, "model_a"), _label(r, "model_b")
        ra = _plain_num(r.get("effective_tasks_per_hour_a"))
        rb = _plain_num(r.get("effective_tasks_per_hour_b"))
        n = int(_num(r.get("n_pairs_duration")) or 0)
        if sa <= sb:
            fast, slow, fv, sv, rf, rs = na, nb, sa, sb, ra, rb
        else:
            fast, slow, fv, sv, rf, rs = nb, na, sb, sa, rb, ra
        ratio = sv / fv
        lines.append(_line(
            f"{fast} 比 {slow} 快 {ratio:.2f} 倍",
            f"（同题 {n} 次：中位 {fv / 60:.1f} 分钟 vs {sv / 60:.1f} 分钟；有效速率 {rf} vs {rs} 任务/小时）",
        ))
    if not lines:
        lines.append(_line("暂无有效双路耗时配对", "，无法比较谁更快。"))
    return lines


def _q4_vendors(rows: Sequence[Mapping[str, Any]]) -> list[tuple[str, float, float, float]]:
    """`(vendor, early_reset_count, gifted_pct, observed_days)` aggregated per vendor."""
    agg: dict[str, list[float]] = {}
    for r in rows:
        if r.get("kind") not in ("scope_rank", "no_history"):
            continue
        vendor = _vendor(_label(r, "scope"))
        cnt = _num(r.get("early_clear_count"))
        if cnt is None:
            cnt = _num(r.get("confirmed_total")) or 0.0
        gift = _num(r.get("gifted_pct_total")) or 0.0
        days = _num(r.get("observed_days")) or 0.0
        cur = agg.setdefault(vendor, [0.0, 0.0, 0.0])
        cur[0] += cnt
        cur[1] += gift
        cur[2] = max(cur[2], days)
    out = [(v, a[0], a[1], a[2]) for v, a in agg.items()]
    return sorted(out, key=lambda x: (-x[1], -x[2], x[0]))


def _q4_lines(rows: Sequence[Mapping[str, Any]]) -> list[Line]:
    vendors = _q4_vendors(rows)
    if not vendors:
        return [_line("暂无周额度历史观测", "，无法判断谁更慷慨。")]
    winners = [v for v in vendors if v[1] > 0]
    zeros = [v[0] for v in vendors if v[1] <= 0]
    days = max((v[3] for v in vendors), default=0.0)
    if not winners:
        return [_line("当前观测内没有任何厂商提前免费重置", f"（全部 0 次，观测 {days:.1f} 天）。")]
    lead = "、".join(f"{v[0]} 提前免费重置 {v[1]:.0f} 次（白送 {v[2]:.0f}%）" for v in winners[:MAX_TAKEAWAYS])
    tail = f"；其余 {'、'.join(zeros) if zeros else '无'} 0 次（当前观测 {days:.1f} 天）"
    return [_line(lead, tail)]


def _q5_rows(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    out = [r for r in _kind(rows, "hold_calibration") if _num(r.get("avg_pct_per_task")) is not None]
    return sorted(out, key=lambda r: -(_num(r.get("avg_pct_per_task")) or 0.0))


_REC_WORDS: Mapping[str, str] = {"keep": "合理", "raise": "偏低", "lower": "偏高"}


def _q5_lines(rows: Sequence[Mapping[str, Any]]) -> list[Line]:
    items = _q5_rows(rows)
    lines: list[Line] = []
    for r in items[:MAX_TAKEAWAYS]:
        meas = _num(r.get("avg_pct_per_task")) or 0.0
        hold = _num(r.get("current_hold_pct"))
        rec = str(r.get("recommendation") or "keep")
        word = _REC_WORDS.get(rec, rec)
        tag = f"{_vendor(_label(r, 'scope'))} ({r.get('window', '?')})"
        if hold is None:
            lines.append(_line(f"{tag} 实测单任务占 {meas:.2f}%", "，当前预扣未配置。"))
        else:
            tail = f"（{word}）" if rec == "keep" else f"（{word}，建议 {rec}）"
            lines.append(_line(f"{tag} 实测单任务占 {meas:.2f}%，当前预扣 {hold:.2f}%", tail))
    if not lines:
        lines.append(_line("暂无实测单任务占比", "（没有可用的窗口观测）。"))
    if len(items) > MAX_TAKEAWAYS:
        lines.append(_line(f"另有 {len(items) - MAX_TAKEAWAYS} 组实测值", "，完整数值见附录。"))
    return lines


def _q6_rows(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    out = [r for r in _kind(rows, "same_task_sub_cost") if _num(r.get("n_pairs_token")) is not None]
    return sorted(out, key=lambda r: -(_num(r.get("n_pairs_token")) or 0.0))


def _q6_lines(sec: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> list[Line]:
    lines: list[Line] = []
    for r in _q6_rows(rows)[:MAX_TAKEAWAYS]:
        na, nb = _label(r, "model_a"), _label(r, "model_b")
        ca, cb = _num(r.get("real_sub_cost_usd_a")), _num(r.get("real_sub_cost_usd_b"))
        if ca and cb:
            if ca <= cb:
                cheap, other, cv, ov = na, nb, ca, cb
            else:
                cheap, other, cv, ov = nb, na, cb, ca
            pct = (ov - cv) / ov * 100.0
            lines.append(_line(
                f"做同一道双路题，{cheap} 更省钱（单次真实月费 {_usd(cv)} vs {other} {_usd(ov)}，便宜 {pct:.0f}%）",
            ))
        else:
            ta, tb = _num(r.get("avg_tokens_a")), _num(r.get("avg_tokens_b"))
            note = str(r.get("cost_note_a") or r.get("cost_note_b") or "")
            tail = f"；暂未折算美元（{note}）" if note else "；暂未折算美元"
            lines.append(_line(
                f"{na} vs {nb} 同题 Token {_compact_tokens(ta or 0.0)} vs {_compact_tokens(tb or 0.0)}",
                tail,
            ))
    if not lines:
        lines.append(_line("暂无同题真实月费行", "，无法比较谁更省钱。"))
    empty = _metric_value(sec, "empty_patch_rate")
    failed = _metric_value(sec, "failed_token_share")
    if empty is not None or failed is not None:
        bits = []
        if empty is not None:
            bits.append(f"空补丁率 {empty * 100:.1f}%")
        if failed is not None:
            bits.append(f"失败/取消消耗 Token 占 {failed * 100:.1f}%")
        lines.append(_line("浪费：" + "、".join(bits)))
    return lines


def _q7_enough(r: Mapping[str, Any]) -> bool:
    for key in ("n_before", "n_after"):
        v = r.get(key)
        if not isinstance(v, int) or isinstance(v, bool) or v < 10:
            return False
    return True


def _q7_sig(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    sig = [r for r in _kind(rows, "before_after_tokens")
           if _q7_enough(r) and r.get("verdict") in ("improved", "regressed")
           and _num(r.get("delta_median_pct")) is not None]
    return sorted(sig, key=lambda r: (0 if r.get("verdict") == "improved" else 1,
                                      -min(int(r.get("n_before") or 0), int(r.get("n_after") or 0))))


def _q7_lines(rows: Sequence[Mapping[str, Any]]) -> list[Line]:
    ba = _kind(rows, "before_after_tokens")
    sig = _q7_sig(rows)
    lines: list[Line] = []
    for r in sig[:MAX_TAKEAWAYS]:
        d = _num(r.get("delta_median_pct")) or 0.0
        word, tail = ("下降", "省了") if d < 0 else ("上涨", "变费了")
        lines.append(_line(
            f"{_label(r, 'role', 'model_id')}（{_gen_label(r.get('segment_pair'))}）："
            f"中位 Token {word} {abs(d):.1f}%",
            f"（{tail}，n={r.get('n_before')}→{r.get('n_after')}）",
        ))
    if not lines:
        lines.append(_line("暂无两侧样本均 ≥10 的显著变化", f"（现有 {len(ba)} 组前后对比样本不足）。"))
    for r in _kind(rows, "adoption"):
        rate = _num(r.get("adoption_rate"))
        if rate is None:
            continue
        lines.append(_line(
            f"start_new_task 建议采纳率 {rate * 100:.0f}%",
            f"（建议 {r.get('suggested')} 次：采纳 {r.get('adopted')}、未采纳 {r.get('not_adopted')}、"
            f"待定 {r.get('indeterminate')}）",
        ))
    return lines


def _conclusions(q: int, sec: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], gray: bool) -> list[Line]:
    """Plain-language conclusions for one question; gray sections never get a verdict."""
    if gray:
        st = _status(sec.get("status"))
        return [_line(f"数据条件不满足（{STATUS_LABELS.get(st, st)}）", "，本问暂不下结论；原始数值仅供核对。")]
    if q == 1:
        return _q1_lines(rows)
    if q == 2:
        return _q2_lines(rows)
    if q == 3:
        return _q3_lines(rows)
    if q == 4:
        return _q4_lines(rows)
    if q == 5:
        return _q5_lines(rows)
    if q == 6:
        return _q6_lines(sec, rows)
    if q == 7:
        return _q7_lines(rows)
    return [_line("本问暂无可展示的结论")]


# ---------------------------------------------------------------------------
# terminal
# ---------------------------------------------------------------------------


def _explain_lines(sec: Mapping[str, Any]) -> list[str]:
    """Terminal `--explain` block: 评估方式 / 计算公式 / 怎么看 / 注意事项."""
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
    qn = q if isinstance(q, int) and not isinstance(q, bool) else 0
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
    rows = _rows(sec)
    for line in _conclusions(qn, sec, rows, gray)[:MAX_TAKEAWAYS]:
        lines.append("  结论：" + _plain(line))
    lines.append(f"  明细：{len(rows)} 行（完整表格见 --json 或 HTML 快照）")
    if explain:
        lines.extend(_explain_lines(sec))
    if q == 5:
        lines.append(f"  {MANUAL_CONFIRM_NOTE}")
    return lines


def _triple_rounds_text(pr: Mapping[str, Any]) -> str:
    """多路正反审核的轮次单独报，不算进双路和单路；没有多路正反审核数据时是空串，页面和以前一样。"""
    triple_r = int(_num(pr.get("triple_rounds")) or 0)
    if triple_r <= 0:
        return ""
    replaced = int(_num(pr.get("triple_replaced_lanes")) or 0)
    return f"，多路正反审核 {triple_r} 轮" + (f"（其中被换下 {replaced} 路）" if replaced > 0 else "")


def _terminal_plan_gates(pg: Mapping[str, Any]) -> list[str]:
    lines = ["Plan Gates | 计划审核与合入治理"]
    pr = pg.get("plan_reviews") if isinstance(pg.get("plan_reviews"), Mapping) else {}
    mb = pg.get("mechanical_batch_applies") if isinstance(pg.get("mechanical_batch_applies"), Mapping) else {}
    rj = pg.get("plan_apply_rejections") if isinstance(pg.get("plan_apply_rejections"), Mapping) else {}

    if not pg.get("plan_reviews_available"):
        lines.append("  单路计划审核：旧库无 plan_reviews 表，已只读跳过")
    else:
        total_r = int(_num(pr.get("total_rounds")) or 0)
        dual_r = int(_num(pr.get("dual_rounds")) or 0)
        single_r = int(_num(pr.get("single_lane_rounds")) or 0)
        by_reason = pr.get("single_lane_by_reason") if isinstance(pr.get("single_lane_by_reason"), Mapping) else {}
        if by_reason:
            parts = [
                f"{k}({SINGLE_LANE_REASON_LABELS.get(str(k), str(k))})={int(_num(v) or 0)}"
                for k, v in sorted(by_reason.items())
            ]
            reason_txt = " — " + "、".join(parts)
        else:
            reason_txt = ""
        lines.append(
            f"  单路计划审核：{single_r} 轮（总计划审核 {total_r} 轮，双路 {dual_r} 轮{_triple_rounds_text(pr)}）{reason_txt}"
        )
        for row in (pr.get("single_lane_rows") or [])[:20]:
            if not isinstance(row, Mapping):
                continue
            rk = str(row.get("single_lane_reason") or "unspecified")
            lbl = str(row.get("single_lane_reason_label") or SINGLE_LANE_REASON_LABELS.get(rk, rk))
            lines.append(
                f"    · {row.get('review_task_id', '?')} t{row.get('review_turn_id', '?')} "
                f"[{rk} / {lbl}] {row.get('plan_rel_path', '?')} part={row.get('plan_part', '?')} "
                f"status={row.get('status', '?')}"
            )

    if not pg.get("apply_exemptions_available"):
        lines.append("  机械性批量合入：旧库无 apply_journals.apply_category 列，已只读跳过")
    else:
        mb_total = int(_num(mb.get("total")) or 0)
        lines.append(f"  机械性批量合入（mechanical_batch）：{mb_total} 次（按 journal 计）")
        for row in (mb.get("rows") or [])[:20]:
            if not isinstance(row, Mapping):
                continue
            lines.append(
                f"    · {row.get('journal_id', '?')} {row.get('task_id', '?')} t{row.get('turn_id', '?')} "
                f"[mechanical_batch] status={row.get('status', '?')} repo={row.get('repo_root', '?')}"
            )

    if pg.get("rejections_available"):
        rj_total = int(_num(rj.get("total")) or 0)
        by_code = rj.get("by_reason_code") if isinstance(rj.get("by_reason_code"), Mapping) else {}
        code_txt = (
            " — " + "、".join(f"{k}={int(_num(v) or 0)}" for k, v in sorted(by_code.items()))
            if by_code
            else ""
        )
        lines.append(f"  合入计划拒绝：{rj_total} 次{code_txt}")
    return lines


def render_terminal(report: dict[str, Any], *, explain: bool = False) -> str:
    """Plain-text summary: a header plus a few lines per question.

    Non-`ok` questions are grayed with reasons; `explain=True` appends each question's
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
    pg = report.get("plan_gates")
    if isinstance(pg, Mapping):
        out.extend(_terminal_plan_gates(pg))
        out.append("")
    return "\n".join(out).rstrip("\n") + "\n"


# ---------------------------------------------------------------------------
# HTML building blocks
# ---------------------------------------------------------------------------


def _esc(v: Any) -> str:
    """HTML-escape any dynamic text and defang `//` so data can never inject a link-like `scheme://`."""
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
    "implied_cost_usd_a": "usd4", "implied_cost_usd_b": "usd4",
    "implied_usd_per_1m_a": "usd4", "implied_usd_per_1m_b": "usd4", "cost_ratio_avg": "x",
    "weekly_capacity_tokens_a": "tokens", "weekly_capacity_tokens_b": "tokens",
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
        row_cls = ' class="row-gray"' if st not in (None, "ok") else ""
        cells = []
        for c in columns:
            v = r.get(c)
            unit = units(r, c) if units else _col_unit(c)
            cls = cell_cls(r, c) if cell_cls else ""
            attr = f' class="{_esc(cls)}"' if cls else ""
            cells.append(f'<td{attr} data-v="{_esc(_sort_value(v))}">{_esc(_fmt(v, unit, c))}</td>')
        body.append(f"<tr{row_cls}>{''.join(cells)}</tr>")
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


def _metric_units(r: Mapping[str, Any], col: str) -> str:
    return str(r.get("unit") or "") if col == "value" else ""


_ROW_SKIP: Mapping[int, tuple[str, ...]] = {5: ("kind", "segments")}


# ---------------------------------------------------------------------------
# charts — exactly one inline SVG per question
# ---------------------------------------------------------------------------

_W = 780
_L = 210
_R = 190


def _svg_open(title: str, w: int, h: int) -> str:
    return f'<svg class="chart-svg" viewBox="0 0 {w} {h}" role="img" aria-label="{_esc(title)}">'


def _figure(kind: str, title: str, svg: str, caption: str, gray: bool) -> str:
    cls = f"chart {kind}" + (" chart-gray" if gray else "")
    cap = f'<span class="chart-cap">{_esc(caption)}</span>' if caption else ""
    note = '<span class="chart-note">置灰：数值仅供核对，不下结论</span>' if gray else ""
    return (
        f'<div class="chart-single"><figure class="{cls}"><figcaption>{_esc(title)}{cap}{note}</figcaption>'
        f"{svg}</figure></div>"
    )


def _empty_chart(title: str, reason: str = "暂无数据") -> str:
    """Placeholder that is still exactly one inline SVG (so every question keeps one chart slot)."""
    return (
        f'<div class="chart-single"><figure class="chart chart-empty"><figcaption>{_esc(title)}</figcaption>'
        f'<svg class="chart-svg" viewBox="0 0 {_W} 70" role="img" aria-label="{_esc(title)}">'
        f'<rect x="1" y="1" width="{_W - 2}" height="68" rx="8" fill="#fafbfc" stroke="#e3e8ef" '
        f'stroke-dasharray="5 5"/>'
        f'<text class="tick" x="{_W // 2}" y="40" text-anchor="middle">{_esc(reason)}，图表暂不显示</text>'
        f"</svg></figure></div>"
    )


def _simple_bar_chart(title: str, items: Sequence[tuple[str, float, str, str]], gray: bool,
                      caption: str = "") -> str:
    """One horizontal bar per row: `(label, value, value_text, color)`."""
    items = [it for it in items if _num(it[1]) is not None][:12]
    if not items:
        return _empty_chart(title)
    row = 30
    h = len(items) * row + 16
    pw = _W - _L - _R
    hi = max([float(v) for _, v, _, _ in items] + [0.0]) or 1.0
    parts = [_svg_open(title, _W, h)]
    parts.append(f'<line class="axis" x1="{_L}" y1="6" x2="{_L}" y2="{h - 8}"/>')
    for i, (label, v, text, color) in enumerate(items):
        y = 10 + i * row
        w = max(2.0, pw * max(float(v), 0.0) / hi)
        parts.append(f'<text class="lbl" x="{_L - 10}" y="{y + 15}" text-anchor="end">'
                     f"{_esc(_trunc(label, 26))}</text>")
        parts.append(f'<rect x="{_L}" y="{y}" width="{w:.1f}" height="{row - 12}" rx="4" fill="{color}">'
                     f"<title>{_esc(label)}: {_esc(text)}</title></rect>")
        parts.append(f'<text class="val" x="{_W - 12}" y="{y + 15}" text-anchor="end">{_esc(text)}</text>')
    parts.append("</svg>")
    return _figure("bar", title, "".join(parts), caption, gray)


def _paired_chart(title: str, groups: Sequence[Mapping[str, Any]], gray: bool, caption: str = "") -> str:
    """Paired horizontal bars: one group = one comparison, two thin bars + a verdict badge."""
    groups = [g for g in groups if g.get("bars")][:6]
    if not groups:
        return _empty_chart(title)
    bar_h, gap, head, foot = 22, 8, 28, 18
    pw = _W - _L - _R
    heights = [head + len(g["bars"]) * (bar_h + gap) + foot for g in groups]
    h = sum(heights) + 10
    parts = [_svg_open(title, _W, h)]
    y = 6
    for g, gh in zip(groups, heights):
        parts.append(f'<text class="ttl" x="10" y="{y + 15}">{_esc(_trunc(str(g.get("title", "")), 46))}</text>')
        badge = str(g.get("badge") or "")
        if badge:
            parts.append(f'<text class="badge" x="{_W - 12}" y="{y + 15}" text-anchor="end">{_esc(badge)}</text>')
        vals = [float(b[1]) for b in g["bars"] if _num(b[1]) is not None]
        hi = max(vals + [0.0]) or 1.0
        by = y + head
        for i, bar in enumerate(g["bars"]):
            label, v, text = bar[0], bar[1], bar[2]
            tip = bar[3] if len(bar) > 3 else text
            vv = float(v) if _num(v) is not None and float(v) > 0 else 0.0
            w = max(2.0, pw * vv / hi)
            color = _A_COLOR if i == 0 else _B_COLOR
            parts.append(f'<text class="lbl" x="{_L - 10}" y="{by + 15}" text-anchor="end">'
                         f"{_esc(_trunc(str(label), 26))}</text>")
            parts.append(f'<rect x="{_L}" y="{by}" width="{w:.1f}" height="{bar_h}" rx="4" fill="{color}">'
                         f"<title>{_esc(label)}: {_esc(tip)}</title></rect>")
            parts.append(f'<text class="val" x="{_W - 12}" y="{by + 15}" text-anchor="end">{_esc(text)}</text>')
            by += bar_h + gap
        y += gh
    parts.append("</svg>")
    return _figure("paired", title, "".join(parts), caption, gray)


def _diverging_chart(title: str, items: Sequence[tuple[str, float, str]], gray: bool,
                     caption: str = "") -> str:
    """Green bars to the left = saved, red bars to the right = got more expensive."""
    items = [(l, float(v), t) for l, v, t in items if _num(v) is not None][:8]
    if not items:
        return _empty_chart(title)
    row = 30
    h = len(items) * row + 34
    left = 250
    pw = _W - left - _R
    vals = [v for _, v, _ in items]
    lo, hi = min(vals + [0.0]), max(vals + [0.0])
    if hi - lo <= 0:
        hi = lo + 1.0

    def px(v: float) -> float:
        return left + (v - lo) / (hi - lo) * pw

    zero = px(0.0)
    parts = [_svg_open(title, _W, h)]
    parts.append(f'<line class="axis" x1="{zero:.1f}" y1="6" x2="{zero:.1f}" y2="{h - 24}"/>')
    for i, (label, v, text) in enumerate(items):
        y = 10 + i * row
        x0, x1 = sorted((zero, px(v)))
        color = _GOOD if v < 0 else _BAD
        parts.append(f'<text class="lbl" x="{left - 10}" y="{y + 15}" text-anchor="end">'
                     f"{_esc(_trunc(str(label), 32))}</text>")
        parts.append(f'<rect x="{x0:.1f}" y="{y}" width="{max(x1 - x0, 2.0):.1f}" height="{row - 12}" rx="4" '
                     f'fill="{color}"><title>{_esc(label)}: {_esc(text)}</title></rect>')
        parts.append(f'<text class="val" x="{_W - 12}" y="{y + 15}" text-anchor="end">{_esc(text)}</text>')
    parts.append(f'<text class="tick" x="{left}" y="{h - 8}">← 省 Token</text>')
    parts.append(f'<text class="tick" x="{_W - _R}" y="{h - 8}" text-anchor="end">变费 Token →</text>')
    parts.append("</svg>")
    return _figure("diverging", title, "".join(parts), caption, gray)


def _pair_group(r: Mapping[str, Any], va: float | None, vb: float | None, na: str, nb: str,
                text_a: str, text_b: str, badge: str) -> dict[str, Any]:
    bars: list[tuple[str, float | None, str]] = []
    if va is not None:
        bars.append((na, va, text_a))
    if vb is not None:
        bars.append((nb, vb, text_b))
    n = int(_num(r.get("n_pairs_token")) or _num(r.get("n_pairs_duration")) or 0)
    return {"title": f"{na} vs {nb} · 同题 {n} 次", "badge": badge, "bars": bars}


def _main_chart(q: int, sec: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], gray: bool) -> str:
    """Exactly one chart per question; every value comes from `Section.rows`."""
    if q == 1:
        items = []
        for r in _q1_latest(rows):
            cap = _num(r.get("weekly_capacity_tokens")) or 0.0
            items.append((_acct_name(r), cap, f"{cap / 1e8:.1f} 亿 Token", _A_COLOR))
        return _simple_bar_chart("各账号满周推算容量", items, gray, "横条越长 = 满周能用的 Token 越多")
    if q == 2:
        pairs = _pairs(rows, ("dual_pair", "same_model_pair"), "n_pairs_token")
        priced = [(r, c) for r in pairs for c in (_q2_cost(r),) if c is not None][:6]
        if priced:
            # cost mode: only pairs with a valid implied cost on BOTH sides (no misleading $0 bars)
            cost_groups = []
            for r, (verdict, ca, cb) in priced:
                v = _q2_cost_view(r, verdict, ca, cb)
                bars = [(s["name"], s["cost"], f"{s['c']} · {s['t']} Token",
                         f"{s['c']} · {s['t']} Token · 隐含单价 {s['u']}/1M" + ("（按量API）" if s["api"] else ""))
                        for s in v["sides"]]
                n = int(_num(r.get("n_pairs_token")) or 0)
                cost_groups.append({"title": f"{bars[0][0]} vs {bars[1][0]} · 同题 {n} 次", "badge": v["badge"],
                                    "bars": bars})
            return _paired_chart("同题隐含花费：谁更省钱", cost_groups, gray,
                                 "每组按该组较大花费归一；条越短越省钱；≤ 为上界（实际更便宜）；只画双侧都有隐含花费的配对")
        groups = []
        for r in pairs[:4]:
            ta, tb = _num(r.get("avg_tokens_a")), _num(r.get("avg_tokens_b"))
            na, nb = _label(r, "model_a"), _label(r, "model_b")
            if ta and tb:
                win, pct = (na, (tb - ta) / tb * 100.0) if ta <= tb else (nb, (ta - tb) / ta * 100.0)
                badge = f"{win} 省 {pct:.0f}%"
            else:
                badge = "样本不足"
            groups.append(_pair_group(r, ta, tb, na, nb, f"{_compact_tokens(ta or 0.0)} Token",
                                      f"{_compact_tokens(tb or 0.0)} Token", badge))
        return _paired_chart("同题 Token：谁更省", groups, gray, "每组按该组较大值归一；条越短越省")
    if q == 3:
        groups = []
        for r in _pairs(rows, ("dual_speed",), "n_pairs_duration")[:4]:
            sa, sb = _num(r.get("median_sec_a")), _num(r.get("median_sec_b"))
            na, nb = _label(r, "model_a"), _label(r, "model_b")
            if sa and sb:
                fast, ratio = (na, sb / sa) if sa <= sb else (nb, sa / sb)
                badge = f"{fast} 快 {ratio:.2f}×"
            else:
                badge = "样本不足"
            groups.append(_pair_group(r, sa, sb, na, nb, f"{(sa or 0.0) / 60:.1f} 分钟",
                                      f"{(sb or 0.0) / 60:.1f} 分钟", badge))
        return _paired_chart("同题中位耗时：谁更快", groups, gray, "每组按该组较大值归一；条越短越快")
    if q == 4:
        items = []
        for vendor, cnt, gift, _days in _q4_vendors(rows):
            items.append((vendor, cnt, f"{cnt:.0f} 次 · 白送 {gift:.0f}%", _GOOD if cnt > 0 else _GRAY))
        return _simple_bar_chart("各厂商提前免费重置次数", items, gray, "条越长 = 白送得越多")
    if q == 5:
        groups = []
        for r in _q5_rows(rows)[:4]:
            meas = _num(r.get("avg_pct_per_task"))
            hold = _num(r.get("current_hold_pct"))
            tag = f"{_vendor(_label(r, 'scope'))} ({r.get('window', '?')})"
            badge = (f"实占 {meas:.2f}% vs 预扣 {hold:.2f}%" if hold is not None and meas is not None
                     else "预扣未配置")
            bars = [("实测单任务", meas if meas is not None else 0.0, f"{(meas or 0.0):.2f}%")]
            bars.append(("当前预扣", hold if hold is not None else 0.0,
                         f"{hold:.2f}%" if hold is not None else "未配置"))
            groups.append({"title": tag, "badge": badge, "bars": bars})
        return _paired_chart("实测单任务占比 vs 当前预扣", groups, gray, "每组按该组较大值归一")
    if q == 6:
        groups = []
        for r in _q6_rows(rows)[:4]:
            ca, cb = _num(r.get("real_sub_cost_usd_a")), _num(r.get("real_sub_cost_usd_b"))
            na, nb = _label(r, "model_a"), _label(r, "model_b")
            if ca and cb:
                cheap, pct = (na, (cb - ca) / cb * 100.0) if ca <= cb else (nb, (ca - cb) / ca * 100.0)
                badge = f"{cheap} 便宜 {pct:.0f}%"
            else:
                badge = "另一侧暂未折算"
            groups.append(_pair_group(r, ca, cb, na, nb, _usd(ca), _usd(cb), badge))
        if not groups:
            return _empty_chart("同题单次真实月费", "暂无可折算美元的双路")
        return _paired_chart("同题单次真实月费：谁更省钱", groups, gray, "每组按该组较大值归一；条越短越省")
    if q == 7:
        ba = [r for r in _kind(rows, "before_after_tokens") if _num(r.get("delta_median_pct")) is not None]
        sig = _q7_sig(rows)
        sig_ids = {id(r) for r in sig}
        rest = sorted([r for r in ba if id(r) not in sig_ids],
                      key=lambda r: -min(int(_num(r.get("n_before")) or 0), int(_num(r.get("n_after")) or 0)))
        items = []
        for r in (sig + rest)[:8]:
            d = _num(r.get("delta_median_pct")) or 0.0
            label = f"{_label(r, 'role', 'model_id')}（{_gen_label(r.get('segment_pair'))}）"
            items.append((label, d, f"{d:+.1f}%"))
        return _diverging_chart("改动前后中位 Token 变化", items, gray, "绿 = 省了，红 = 变费了")
    return _empty_chart(f"Q{q}", "暂无数据")


# ---------------------------------------------------------------------------
# HTML page
# ---------------------------------------------------------------------------

_CSS = """
:root{--bg:#f4f6fa;--card:#fff;--ink:#1d2433;--muted:#667085;--line:#e3e8ef;--accent:#3b6fd8;
--ok:#1f8a5b;--okbg:#e5f5ec;--warn:#9a6a00;--warnbg:#fff4d6;--bad:#b42318;--badbg:#fde8e7;--gray:#8a94a6;--graybg:#eef0f4}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",
"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif}
header.top{padding:22px 32px 8px}
header.top h1{margin:0 0 6px;font-size:21px}
.meta{color:var(--muted);font-size:12.5px;display:flex;flex-wrap:wrap;gap:4px 18px}
.warnings{margin:10px 0 0;padding:8px 12px;border-radius:8px;background:var(--warnbg);color:var(--warn);font-size:13px}
.warnings ul{margin:4px 0 0 18px;padding:0}
.toolbar{position:sticky;top:0;z-index:5;display:flex;gap:12px;align-items:center;justify-content:space-between;
flex-wrap:wrap;padding:10px 32px;background:rgba(244,246,250,.94);border-bottom:1px solid var(--line)}
.pills{display:flex;flex-wrap:wrap;gap:6px}
a.pill-nav{display:inline-block;text-decoration:none;border:1px solid var(--line);background:var(--card);
color:var(--ink);padding:4px 11px;border-radius:999px;font-size:12.5px;max-width:230px;overflow:hidden;
text-overflow:ellipsis;white-space:nowrap}
a.pill-nav:hover{border-color:var(--accent);color:var(--accent)}
.views{display:flex;gap:8px;align-items:center}
.views span{color:var(--muted);font-size:13px}
.views button{border:1px solid var(--line);background:var(--card);color:var(--ink);padding:5px 12px;
border-radius:999px;cursor:pointer;font:inherit;font-size:13px}
.views button.active{background:var(--accent);border-color:var(--accent);color:#fff}
main{padding:16px 32px 40px;max-width:1180px}
section.q,section.panel{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 22px;margin:0 0 18px;
box-shadow:0 1px 3px rgba(16,24,40,.05)}
section.q h2,section.panel h2{margin:0 0 12px;font-size:17px;display:flex;flex-wrap:wrap;align-items:center;gap:8px}
section.q h2 .qn{color:var(--accent)}
section.q.grayed{background:#f8f9fb}
section.q.grayed h2,section.q.grayed .chart-single{filter:grayscale(1);opacity:.78}
.pill{display:inline-block;font-size:12px;font-weight:600;padding:2px 9px;border-radius:999px;white-space:nowrap}
.s-ok{background:var(--okbg);color:var(--ok)}
.s-insufficient_sample,.s-quota_saturated{background:var(--warnbg);color:var(--warn)}
.s-high_unattributed,.s-field_missing{background:var(--badbg);color:var(--bad)}
.takeaways{margin:0 0 14px;padding:14px 18px;border-radius:12px;background:#f6f9ff;border:1px solid #dbe7ff}
.takeaways ul{margin:0;padding-left:20px}
.takeaways li{margin:5px 0;font-size:16px;line-height:1.55}
.takeaways strong{font-weight:700;color:#12233f}
.gray-reason{border-left:4px solid var(--gray);background:var(--graybg);padding:8px 12px;border-radius:6px;margin:0 0 12px;
font-size:13px}
.gray-reason ul{margin:4px 0 0 18px;padding:0}
.manual{margin:12px 0 0;padding:8px 12px;border-radius:8px;background:#eaf1ff;color:#24448f;font-weight:600}
.chart-single{margin:0 0 14px}
figure.chart{margin:0;border:1px solid var(--line);border-radius:12px;padding:12px 16px;background:#fcfdff}
figure.chart figcaption{font-size:13.5px;font-weight:600;margin-bottom:8px;display:flex;gap:10px;flex-wrap:wrap;
align-items:baseline}
.chart-cap{font-weight:500;color:var(--muted);font-size:12px}
.chart-note{font-weight:500;color:var(--gray)}
.chart-svg{width:100%;height:auto;display:block}
.chart-svg .axis{stroke:#98a2b3;stroke-width:1}
.chart-svg text{font-size:12px;fill:#475467}
.chart-svg .lbl{fill:#475467}
.chart-svg .ttl{font-size:13px;font-weight:700;fill:#1d2433}
.chart-svg .val{font-size:12.5px;font-weight:700;fill:#1d2433}
.chart-svg .badge{font-size:13px;font-weight:700;fill:#1f8a5b}
.chart-svg .tick{fill:#667085}
.chart-empty{background:#fafbfc}
.method-box{margin:0;padding:12px 14px;border:1px solid #cfe0ff;background:#f5f9ff;border-radius:10px}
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
details.raw-appendix{margin:18px 0 0;border:1px solid var(--line);border-radius:12px;background:var(--card)}
details.raw-appendix>summary{cursor:pointer;padding:12px 16px;font-weight:600;font-size:13.5px;color:var(--muted)}
details.raw-appendix[open]>summary{color:var(--ink);border-bottom:1px solid var(--line)}
details.raw-appendix .apx{padding:4px 16px 16px}
details.raw-appendix h3.apx-q{margin:16px 0 4px;font-size:14px;color:var(--accent)}
.tbl-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin:12px 0 6px}
.tbl-head h4{margin:0;font-size:13px}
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
footer{color:var(--muted);font-size:12px;padding:0 32px 30px}
body[data-view=ok] section.q.grayed{display:none}
body[data-view=gray] section.q:not(.grayed){display:none}
@media (max-width:720px){main,header.top,.toolbar{padding-left:14px;padding-right:14px}}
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


def _method_box(sec: Mapping[str, Any]) -> str:
    """Always-expanded 「评估方式与计算公式」 card; tolerates legacy JSON without `methodology`."""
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
        if not _q7_enough(r):
            return "cell-muted"
        return {"improved": "cell-good", "regressed": "cell-bad", "flat": "cell-flat"}.get(
            str(r.get("verdict")), "")

    return _cls


def _q_num(sec: Mapping[str, Any]) -> int:
    q_raw = sec.get("question")
    return q_raw if isinstance(q_raw, int) and not isinstance(q_raw, bool) else 0


def _section_html(sec: Mapping[str, Any]) -> str:
    """One question card: takeaways -> exactly one chart -> 评估方式与计算公式 (no raw tables here)."""
    q = _q_num(sec)
    st = _status(sec.get("status"))
    gray = st != "ok"
    title = sec.get("title") or SECTION_TITLES.get(q, "")
    rows = _rows(sec)
    lines = _conclusions(q, sec, rows, gray)
    parts = [
        f'<section class="q{" grayed" if gray else ""}" id="q{q}" data-status="{_esc(st)}">',
        f'<h2><span class="qn">Q{q}</span><span>{_esc(title)}</span>{_pill(st)}</h2>',
        '<div class="takeaways"><ul>' + "".join(f"<li>{_rich(line)}</li>" for line in lines) + "</ul></div>",
    ]
    if gray:
        items = "".join(f"<li>{_esc(r)}</li>" for r in _gray_reasons(sec))
        parts.append(
            f'<div class="gray-reason"><strong>置灰原因（{_esc(STATUS_LABELS.get(st, st))}）</strong>：'
            f"数据条件不满足，本问暂不下结论。<ul>{items}</ul></div>"
        )
    parts.append(_main_chart(q, sec, rows, gray))
    parts.append(_method_box(sec))
    if q == 5:
        parts.append(f'<p class="manual">{_esc(MANUAL_CONFIRM_NOTE)}</p>')
    parts.append("</section>")
    return "".join(parts)


def _plan_gates_html(pg: Mapping[str, Any] | None) -> str:
    """Standalone governance card for single-lane plan reviews and mechanical_batch applies (no raw tables here)."""
    if not isinstance(pg, Mapping):
        return ""
    pr = pg.get("plan_reviews") if isinstance(pg.get("plan_reviews"), Mapping) else {}
    mb = pg.get("mechanical_batch_applies") if isinstance(pg.get("mechanical_batch_applies"), Mapping) else {}
    rj = pg.get("plan_apply_rejections") if isinstance(pg.get("plan_apply_rejections"), Mapping) else {}

    items: list[str] = []
    if not pg.get("plan_reviews_available"):
        items.append("<li><strong>单路计划审核</strong>：旧库无 plan_reviews 表，保持只读并照常展示旧数据。</li>")
    else:
        total_r = int(_num(pr.get("total_rounds")) or 0)
        dual_r = int(_num(pr.get("dual_rounds")) or 0)
        single_r = int(_num(pr.get("single_lane_rounds")) or 0)
        by_reason = pr.get("single_lane_by_reason") if isinstance(pr.get("single_lane_by_reason"), Mapping) else {}
        if by_reason:
            bits = "、".join(
                f"{_esc(k)}（{_esc(SINGLE_LANE_REASON_LABELS.get(str(k), str(k)))}）× {int(_num(v) or 0)}"
                for k, v in sorted(by_reason.items())
            )
            reason_tail = f"：{bits}"
        else:
            reason_tail = "（窗口内无单路记录）"
        items.append(
            f"<li><strong>单路计划审核：{single_r} 轮</strong>"
            f"（共 {total_r} 轮，双路 {dual_r} 轮{_triple_rounds_text(pr)}，按顶层审核轮次计一次）{reason_tail}</li>"
        )

    if not pg.get("apply_exemptions_available"):
        items.append("<li><strong>机械性批量合入</strong>：旧库无 apply_journals.apply_category 列，保持只读并照常展示旧数据。</li>")
    else:
        mb_total = int(_num(mb.get("total")) or 0)
        mb_rows = [r for r in (mb.get("rows") or []) if isinstance(r, Mapping)]
        if mb_rows:
            preview = "、".join(
                f"{_esc(r.get('task_id', '?'))} ({_esc(r.get('journal_id', '?'))})" for r in mb_rows[:6]
            )
            more = f" 等共 {mb_total} 次" if mb_total > 6 else ""
            mb_tail = f"：{preview}{more}"
        else:
            mb_tail = "（窗口内无免检记录）"
        items.append(
            f"<li><strong>机械性批量合入（mechanical_batch）：{mb_total} 次</strong>（按 journal 计一次）{mb_tail}</li>"
        )

    if pg.get("rejections_available"):
        rj_total = int(_num(rj.get("total")) or 0)
        by_code = rj.get("by_reason_code") if isinstance(rj.get("by_reason_code"), Mapping) else {}
        code_tail = (
            "：" + "、".join(f"{_esc(k)} × {int(_num(v) or 0)}" for k, v in sorted(by_code.items()))
            if by_code
            else ""
        )
        items.append(f"<li><strong>合入计划拒绝：{rj_total} 次</strong>{code_tail}</li>")

    return (
        '<section class="panel" id="plan-gates">'
        '<h2><span>计划审核与合入治理（Plan Gates）</span></h2>'
        f'<div class="takeaways"><ul>{"".join(items)}</ul></div>'
        '<p class="muted">单路审核逐轮明细与机械性批量合入逐 journal 明细收在底部「原始指标与完整明细表」附录中。</p>'
        "</section>"
    )


def _appendix_html(secs: Sequence[Mapping[str, Any]], *, plan_gates: Mapping[str, Any] | None = None) -> str:
    """All raw metrics / detail tables, collapsed by default, at the very bottom of the page."""
    parts = [
        '<details class="raw-appendix" id="raw-appendix">',
        "<summary>原始指标与完整明细表（供排查对账用，日常无需展开）</summary>",
        '<div class="apx">',
    ]
    for sec in secs:
        q = _q_num(sec)
        title = sec.get("title") or SECTION_TITLES.get(q, "")
        parts.append(f'<h3 class="apx-q">Q{q} {_esc(title)}</h3>')
        mets = [{"key": m.get("key"), "value": m.get("value"), "unit": m.get("unit"), "status": m.get("status"),
                 "n": m.get("n"), "note": m.get("note")} for m in _metrics(sec)]
        if mets:
            tid = f"q{q}-metrics"
            parts.append(f'<div class="tbl-head"><h4>指标（{len(mets)}）</h4>{_filter_box(tid)}</div>')
            parts.append(_table(tid, ["key", "value", "unit", "status", "n", "note"], mets, units=_metric_units))
        groups: dict[str, list[dict[str, Any]]] = {}
        for r in _rows(sec):
            groups.setdefault(str(r.get("kind") or (f"track {r['track']}" if r.get("track") else "rows")),
                              []).append(r)
        if not groups:
            parts.append('<p class="muted">明细：暂无数据行。</p>')
        for gi, (name, grows) in enumerate(groups.items()):
            tid = f"q{q}-rows-{gi}"
            parts.append(f'<div class="tbl-head"><h4>明细 · {_esc(name)}（{len(grows)}）</h4>'
                         f"{_filter_box(tid)}</div>")
            parts.append(_table(tid, _columns(grows, skip=_ROW_SKIP.get(q, ("kind",))), grows,
                                cell_cls=_q7_cell_cls(q)))
    if isinstance(plan_gates, Mapping):
        pr = plan_gates.get("plan_reviews") if isinstance(plan_gates.get("plan_reviews"), Mapping) else {}
        mb = (
            plan_gates.get("mechanical_batch_applies")
            if isinstance(plan_gates.get("mechanical_batch_applies"), Mapping)
            else {}
        )
        rj = (
            plan_gates.get("plan_apply_rejections")
            if isinstance(plan_gates.get("plan_apply_rejections"), Mapping)
            else {}
        )
        sl_rows = [r for r in (pr.get("single_lane_rows") or []) if isinstance(r, Mapping)]
        mb_rows = [r for r in (mb.get("rows") or []) if isinstance(r, Mapping)]
        rj_rows = [r for r in (rj.get("rows") or []) if isinstance(r, Mapping)]
        parts.append('<h3 class="apx-q">Plan Gates · 单路计划审核与机械性批量合入</h3>')
        if sl_rows:
            tid = "pg-single-lane"
            parts.append(f'<div class="tbl-head"><h4>单路计划审核（{len(sl_rows)} 轮）</h4>{_filter_box(tid)}</div>')
            parts.append(_table(tid, _columns(sl_rows, skip=()), sl_rows))
        if mb_rows:
            tid = "pg-mechanical-batch"
            parts.append(f'<div class="tbl-head"><h4>机械性批量合入（{len(mb_rows)} 次）</h4>{_filter_box(tid)}</div>')
            parts.append(_table(tid, _columns(mb_rows, skip=()), mb_rows))
        if rj_rows:
            tid = "pg-apply-rejections"
            parts.append(f'<div class="tbl-head"><h4>合入计划拒绝（{len(rj_rows)} 次）</h4>{_filter_box(tid)}</div>')
            parts.append(_table(tid, _columns(rj_rows, skip=()), rj_rows))
        if not (sl_rows or mb_rows or rj_rows):
            parts.append('<p class="muted">Plan Gates 明细：窗口内暂无记录。</p>')
    parts.append("</div></details>")
    return "".join(parts)


def _nav_pill(sec: Mapping[str, Any]) -> str:
    q = sec.get("question")
    st = _status(sec.get("status"))
    title = sec.get("title") or SECTION_TITLES.get(q, "")  # type: ignore[arg-type]
    return (f'<a class="pill-nav s-{_esc(st)}" href="#q{_esc(q)}" title="{_esc(title)}">'
            f"Q{_esc(q)} {_esc(title)}</a>")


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
    n_gray = sum(1 for s in secs if _status(s.get("status")) != "ok")
    page = "".join([
        '<!DOCTYPE html>\n<html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>agent-broker 用量回顾 Dashboard</title>",
        f"<style>{_CSS}</style></head>",
        '<body data-view="all">',
        '<header class="top"><h1>agent-broker 用量回顾 Dashboard</h1>',
        f'<div class="meta">{"".join(f"<span>{_esc(m)}</span>" for m in meta)}</div>{warn_html}</header>',
        '<nav class="toolbar"><div class="pills">',
        "".join(_nav_pill(s) for s in secs),
        '</div><div class="views"><span>显示：</span>',
        '<button type="button" class="active" data-show="all">全部</button>',
        '<button type="button" data-show="ok">只看 ok</button>',
        f'<button type="button" data-show="gray">只看置灰（{n_gray}）</button></div></nav>',
        "<main>",
        "".join(_section_html(s) for s in secs),
        _plan_gates_html(report.get("plan_gates") if isinstance(report.get("plan_gates"), Mapping) else None),
        _appendix_html(
            secs,
            plan_gates=report.get("plan_gates") if isinstance(report.get("plan_gates"), Mapping) else None,
        ),
        "</main>",
        "<footer><p>非 ok 的问题一律置灰并列出原因，不下结论；所有数字都来自报告里的 metrics / rows，"
        "原始指标与明细表收在页面底部的折叠附录里。本页是离线单文件，不加载任何外部资源。</p></footer>",
        f"<script>{_JS}</script></body></html>\n",
    ])
    return _assert_offline(page)


# ---------------------------------------------------------------------------
# snapshot
# ---------------------------------------------------------------------------


def default_reports_dir(state_dir: Path) -> Path:
    """`{state_dir}/reports` (default state dir: `/.local/state/agent-broker`)."""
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
    """Write `dashboard-YYYY-MM-DD.html` + same-name `.json` into `out_dir` (created if needed).

    Returns `(html_path, json_path)`. Same-day reruns overwrite atomically (temp file + `os.replace`).
    """
    day = today or date.today()
    out = Path(out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    stem = f"dashboard-{day.isoformat()}"
    html_path, json_path = out / f"{stem}.html", out / f"{stem}.json"
    _atomic_write(html_path, render_html(report))
    _atomic_write(json_path, report_to_json(report) + "\n")
    return html_path, json_path
