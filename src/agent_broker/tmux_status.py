"""Render agent-broker quota status as a tmux status-line segment.

Use Case 1 (tmux status bar): every registered AI quota scope is rendered as a
distinct dual-layer background progress-bar "pill" (badge) showing remaining
quota ratio left-to-right instead of being separated by faint ``|`` dividers.
This module is the single source of truth for the formatting;
``agent-broker tmux-status`` and ``scripts/tmux-ai-usage`` both delegate here.

Input is the JSON payload produced by ``agent-broker status`` (``engine_status``).
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from typing import Any
import unicodedata

from agent_broker.adapters.anthropic_compat import LOCAL_WINDOW_ONLY_SOURCE
from agent_broker.models import WindowUsage
from agent_broker.progress import _sanitize_terminal_text, derive_task_title, extract_latest_progress
from agent_broker.router import effective_window_threshold

# ---------------------------------------------------------------------------
# Styling
# ---------------------------------------------------------------------------

BASE_FG = "colour235"
SUBTLE_FG = "colour243"

#: Gap inserted between two pills (1 visible space on the default background).
PILL_GAP = "#[bg=default]#[fg=default] "
#: Every pill ends with this reset sequence.
PILL_END = "#[bg=default]#[fg=default]#[nobright]"

STALE_MARK = f"#[fg={SUBTLE_FG}]~#[fg={BASE_FG}]"
UNKNOWN_MARK = f"#[fg={SUBTLE_FG}]?#[fg={BASE_FG}]"

#: Uniform soft light cool gray background for the drained/used portion of every AI pill.
EMPTY_BG = "colour253"
#: Fallback neutral background marking the planner-reserved portion when a pill has no same-hue pair.
RESERVE_BG = "colour250"
#: Same-hue richer background for the planner-reserved segment, paired by each pill's usable filled_bg.
_RESERVE_BG_BY_FILLED: dict[str, str] = {
    "colour116": "colour73",   # AGY-G teal -> deeper teal
    "colour117": "colour75",   # AGY-3P sky -> deeper sky
    "colour114": "colour71",   # AGY-A green -> deeper green
    "colour216": "colour209",  # Claude / Fable orange -> deeper orange
    "colour183": "colour141",  # lavender -> deeper lavender
    "colour111": "colour75",   # Codex blue -> deeper blue
    "colour151": "colour108",  # Kimi sage -> deeper sage
    "colour218": "colour211",  # MiniMax pink -> richer rose pink
    "colour159": "colour80",   # DeepSeek mint -> deeper mint
    "colour222": "colour179",  # Bailian apricot -> deeper apricot
    "colour153": "colour110",  # Volcengine sky blue -> deeper blue
    "colour187": "colour144",  # Compat sand -> deeper sand
}


def reserve_bg_for(filled_bg: str) -> str:
    """Return the paired same-hue reserve background for *filled_bg* (fallback: ``RESERVE_BG``)."""
    return _RESERVE_BG_BY_FILLED.get(filled_bg, RESERVE_BG)

# (driver, bucket) -> (wide label, narrow label, filled bg, empty bg, label fg)
_PALETTE: dict[tuple[str, str], tuple[str, str, str, str, str]] = {
    ("agy", "gemini"): ("AGY-G", "AGY", "colour116", EMPTY_BG, "colour23"),
    ("agy", "3p"): ("AGY-3P", "AGY-3P", "colour117", EMPTY_BG, "colour24"),
    ("agy", "argon"): ("AGY-A", "AGY-A", "colour114", EMPTY_BG, "colour22"),
    ("claude", "default"): ("Claude", "CL", "colour216", EMPTY_BG, "colour130"),
    ("claude", "fable"): ("Fable", "Fable", "colour216", EMPTY_BG, "colour130"),
    ("codex", "default"): ("Codex", "CX", "colour111", EMPTY_BG, "colour18"),
    ("glm", "default"): ("GLM", "GL", "colour183", EMPTY_BG, "colour54"),
    ("kimi", "default"): ("Kimi", "KM", "colour151", EMPTY_BG, "colour22"),
    ("minimax", "default"): ("MiniMax", "MM", "colour218", EMPTY_BG, "colour89"),
    ("deepseek", "default"): ("DeepSeek", "DS", "colour159", EMPTY_BG, "colour23"),
    ("bailian", "default"): ("Bailian", "BL", "colour222", EMPTY_BG, "colour94"),
    ("volcengine", "default"): ("Volc", "VC", "colour153", EMPTY_BG, "colour24"),
    ("anthropic_compat", "default"): ("Compat", "CP", "colour187", EMPTY_BG, "colour58"),
}
# Driver-level defaults for known drivers with an unlisted bucket.
_DRIVER_DEFAULT: dict[str, tuple[str, str, str, str, str]] = {
    "agy": ("AGY", "AGY", "colour116", EMPTY_BG, "colour23"),
    "claude": ("Claude", "CL", "colour216", EMPTY_BG, "colour130"),
    "codex": ("Codex", "CX", "colour111", EMPTY_BG, "colour18"),
    "glm": ("GLM", "GL", "colour183", EMPTY_BG, "colour54"),
    "kimi": ("Kimi", "KM", "colour151", EMPTY_BG, "colour22"),
    "minimax": ("MiniMax", "MM", "colour218", EMPTY_BG, "colour89"),
    "deepseek": ("DeepSeek", "DS", "colour159", EMPTY_BG, "colour23"),
    "bailian": ("Bailian", "BL", "colour222", EMPTY_BG, "colour94"),
    "volcengine": ("Volc", "VC", "colour153", EMPTY_BG, "colour24"),
    "anthropic_compat": ("Compat", "CP", "colour187", EMPTY_BG, "colour58"),
}
FALLBACK_BG = "colour250"
FALLBACK_LABEL_FG = "colour235"

#: Active subagent pill / per-subagent rows: soft warm apricot background, deep amber-ochre accent.
ACTIVE_BG = "colour223"
ACTIVE_ACCENT_FG = "colour130"
SUBAGENT_CALLER_FG = "colour24"
SUBAGENT_MODEL_FG = "colour89"
SUBAGENT_PROGRESS_FG = "colour23"
ACTIVE_TITLE_MAX = 20
ACTIVE_PROGRESS_MAX = 24
ACTIVE_NARROW_TITLE_MAX = 14
ACTIVE_NARROW_PROGRESS_MAX = 14
ACTIVE_MODEL_MAX = 32
#: Maximum number of dedicated subagent rows (tmux max `status` is 5: 3 subagents + 1 quota + 1 bottom).
MAX_SUBAGENT_LINES = 3
SUBAGENT_ROW_WIDE_CALLER_MAX = 96
SUBAGENT_ROW_STEP_MAX = 24
SUBAGENT_ROW_NARROW_STEP_MAX = 18
SUBAGENT_ROW_NARROW_MODEL_MAX = 22
SUBAGENT_ROW_NARROW_MAX_COLS = 88
SUBAGENT_GRID_CELL_COLS = 76
SUBAGENT_GRID_GAP = 2
SUBAGENT_ROW_ROLE_MAX = 20
ACTIVE_COLLECT_TITLE_MAX = 48
ACTIVE_STATUSES = ("starting", "running", "cancelling")
#: Upper bound on rows (and log tails) inspected per render.
ACTIVE_QUERY_LIMIT = 16

PROVIDER_SHORT: dict[str, str] = {
    "agy": "AGY",
    "claude": "CLD",
    "codex": "CDX",
    "glm": "GLM",
    "kimi": "KMI",
    "minimax": "MMX",
    "deepseek": "DSK",
    "bailian": "BLN",
    "volcengine": "VLC",
    "anthropic_compat": "CMP",
}

TIER_SHORT: dict[str, str] = {
    "low": "低",
    "medium": "中",
    "high": "高",
    "xhigh": "极高",
    "max": "最高",
    "ultra": "超高",
}

ROLE_SHORT: dict[str, str] = {
    "implement": "作业",
    "explore": "调研",
    "review": "审核",
    "code_review": "审核",
    "plan_review": "审核",
    "test": "测试",
    "planner": "计划",
}

_BUCKET_SHORT = {"gemini": "G", "3p": "3P", "argon": "A", "fable": "Fable"}

_TMUX_TAG_RE = re.compile(r"#\[[^\]]*\]")
_ISO_TZ_NOCOLON_RE = re.compile(r"([+-]\d{2})(\d{2})$")
_ISO_FRAC_RE = re.compile(r"^(.+?)\.(\d+)([+-]\d{2}:\d{2}|)$")

DEFAULT_CLAUDE_PASSIVE_CACHE = Path("~/.cache/claude_usage/rate_limits.json")


def strip_tmux_tags(s: str) -> str:
    """Remove ``#[...]`` style directives, leaving only visible text."""
    return _TMUX_TAG_RE.sub("", s)


def _char_width(ch: str) -> int:
    """Return terminal display column width of a single Unicode character."""
    if not ch or unicodedata.combining(ch):
        return 0
    if unicodedata.category(ch) in ("Cc", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def _display_width(s: str) -> int:
    """Return terminal display column width of *s* (wide/fullwidth CJK = 2, combining = 0)."""
    return sum(_char_width(ch) for ch in s)


def _clip_display_width(text: str, max_cols: int) -> str:
    """Clip *text* to at most *max_cols* terminal display columns, appending ``..`` if clipped."""
    if max_cols <= 0:
        return ""
    if _display_width(text) <= max_cols:
        return text
    if max_cols <= 2:
        out: list[str] = []
        w = 0
        for ch in text:
            cw = _char_width(ch)
            if w + cw > max_cols:
                break
            out.append(ch)
            w += cw
        return "".join(out)
    budget = max_cols - 2
    out = []
    w = 0
    for ch in text:
        cw = _char_width(ch)
        if w + cw > budget:
            break
        out.append(ch)
        w += cw
    return "".join(out).rstrip() + ".."


def visible_width(s: str) -> int:
    return _display_width(strip_tmux_tags(s).rstrip("\n").replace("##", "#"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _to_float(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        val = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return val if math.isfinite(val) else None


def _parse_timestamp(v: Any) -> float | None:
    """Parse a Unix epoch (int/float/numeric str) or ISO 8601 timestamp string."""
    num = _to_float(v)
    if num is not None:
        return num
    if not isinstance(v, str):
        return None
    s = v.strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    else:
        s = _ISO_TZ_NOCOLON_RE.sub(r"\1:\2", s)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        m = _ISO_FRAC_RE.match(s)
        if not m:
            return None
        frac = (m.group(2) + "000000")[:6]
        try:
            dt = datetime.fromisoformat(f"{m.group(1)}.{frac}{m.group(3)}")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ts = dt.timestamp()
    return ts if math.isfinite(ts) else None


def _remaining_pct(used_pct: float) -> float:
    """Convert ``used_pct`` into remaining quota percentage clamped to ``[0.0, 100.0]``."""
    return min(100.0, max(0.0, 100.0 - used_pct))


def pct_style(remaining_pct: float) -> str:
    """Colour a remaining-quota percentage for a light pastel pill without touching the background."""
    p = int(round(min(100.0, max(0.0, remaining_pct))))
    if p < 20:
        return f"#[fg=colour160]#[bright]{p}%#[nobright]#[fg={BASE_FG}]"
    if p < 50:
        return f"#[fg=colour130]{p}%#[fg={BASE_FG}]"
    return f"#[fg=colour22]{p}%#[fg={BASE_FG}]"


def fmt_left(resets_at: Any, now: float) -> str:
    """Compact countdown until reset: ``{d}D`` (>48h) / ``{h}H`` (1–48h) / ``<1H`` / ``""``."""
    r = _parse_timestamp(resets_at)
    if r is None:
        return ""
    delta = r - now
    if delta <= 0:
        return ""
    if delta > 48 * 3600:
        return f"{int(delta) // 86400}D"
    hours = int(delta) // 3600
    if hours > 0:
        return f"{hours}H"
    return "<1H"


def fmt_5h_left(resets_at: Any, now: float) -> str:
    """Compact remaining countdown for the 5h window: ``{h}H`` (>=100m) / ``{m}M`` (1–99m)."""
    r = _parse_timestamp(resets_at)
    if r is None:
        return ""
    delta = r - now
    if delta <= 0:
        return ""
    mins = int(delta // 60)
    if mins < 100:
        return f"{max(1, mins)}M"
    hours = max(2, int(round(delta / 3600.0)))
    return f"{hours}H"


def _window_pct(win: Any) -> float | None:
    if not isinstance(win, dict):
        return None
    return _to_float(win.get("used_pct"))


def has_active_5h(win5: Any, now: float) -> bool:
    used = _window_pct(win5)
    if used is None:
        return False
    if used > 0:
        return True
    r = _parse_timestamp(win5.get("resets_at"))
    return r is not None and r > now


def load_claude_passive_cache(path: Path | None = None) -> tuple[float, dict] | None:
    """Read Claude Code's passive ``rate_limits.json`` (``{"ts", "rate_limits"}``).

    Returns ``(ts, rate_limits)`` or ``None`` if missing / unreadable / malformed.
    """
    p = Path(path).expanduser() if path is not None else DEFAULT_CLAUDE_PASSIVE_CACHE.expanduser()
    try:
        if not p.is_file():
            return None
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    ts = _to_float(data.get("ts"))
    rlim = data.get("rate_limits")
    if ts is None or ts <= 0 or not isinstance(rlim, dict) or not rlim:
        return None
    return ts, rlim


def _merge_claude_passive(windows: dict, observed_at: float, passive: tuple[float, dict]) -> dict:
    base = windows if isinstance(windows, dict) else {}
    if not isinstance(passive, tuple) or len(passive) != 2:
        return base
    cts_raw, rlim = passive
    cts = _to_float(cts_raw)
    if cts is None or cts <= observed_at or not isinstance(rlim, dict):
        return base
    merged = dict(base)
    for src_key, dst_key in (("seven_day", "7d"), ("five_hour", "5h")):
        src = rlim.get(src_key)
        if not isinstance(src, dict):
            continue
        used = _to_float(src.get("used_percentage"))
        if used is None:
            continue
        merged[dst_key] = {"used_pct": used, "resets_at": _parse_timestamp(src.get("resets_at"))}
    return merged


def _window_usage(wname: str, win: Any) -> WindowUsage | None:
    """Build a :class:`WindowUsage` from a raw payload window dict (or None if unusable)."""
    pct = _window_pct(win)
    if pct is None:
        return None
    resets_at = _parse_timestamp(win.get("resets_at")) if isinstance(win, dict) else None
    return WindowUsage(window=wname, used_pct=pct, resets_at=resets_at)


def _fable_used_by_account(status_payload: Any, now: float) -> dict[str, float]:
    """Return active companion Fable ``7d`` usage % per Claude account from ``display_quotas``."""
    out: dict[str, float] = {}
    if not isinstance(status_payload, dict):
        return out
    raw = status_payload.get("display_quotas")
    items = raw if isinstance(raw, list) else []
    for dq in items:
        if not isinstance(dq, dict):
            continue
        if str(dq.get("driver") or "") != "claude":
            continue
        bucket = str(dq.get("bucket") or "")
        qkey = str(dq.get("quota_key") or "")
        if bucket != "fable" and not qkey.endswith(":fable"):
            continue
        account = str(dq.get("account") or (qkey.split(":", 1)[0] if ":" in qkey else ""))
        if not account:
            continue
        windows = dq.get("windows")
        w7 = windows.get("7d") if isinstance(windows, dict) else None
        pct = _window_pct(w7)
        if pct is None:
            continue
        resets_at = _parse_timestamp(w7.get("resets_at")) if isinstance(w7, dict) else None
        if resets_at is not None and resets_at <= now:
            continue  # expired window: no active companion Fable lock
        out[account] = max(0.0, min(100.0, pct))
    return out


def _balance_of(w: Any) -> dict[str, Any] | None:
    """Return ``{"amount": float, "currency": str}`` for a pay-as-you-go balance worker."""
    if not isinstance(w, dict):
        return None
    raw = w.get("balance")
    if not isinstance(raw, dict):
        return None
    amt = _to_float(raw.get("amount"))
    if amt is None:
        return None
    currency = str(raw.get("currency") or "CNY").strip().upper()
    return {"amount": amt, "currency": currency}


def _fmt_balance(amount: float, currency: str) -> str:
    """Render a compact colored currency balance (e.g. ``¥50.0``) for a pastel pill."""
    sym = "¥" if currency in ("CNY", "RMB") else ("$" if currency == "USD" else f"{currency} ")
    if amount <= 0.0:
        num = "0"
    elif amount < 10.0:
        num = f"{amount:.2f}"
    elif amount < 1000.0:
        num = f"{amount:.1f}"
    else:
        num = f"{amount:.0f}"
    txt = f"{sym}{num}"
    if amount <= 0.0 or amount < 10.0:
        return f"#[fg=colour160]#[bright]{txt}#[nobright]#[fg={BASE_FG}]"
    if amount < 20.0:
        return f"#[fg=colour130]{txt}#[fg={BASE_FG}]"
    return f"#[fg=colour22]{txt}#[fg={BASE_FG}]"


def _local_window_of(w: Any) -> dict[str, int] | None:
    """Return ``{"used", "budget"}`` for a ``local_window_only`` worker payload with a usable budget.

    Such workers have no cloud windows (``windows == {}``): routing gates them on the broker's local
    rolling window budget, so the pill must render those live counters instead of ``~ ?``.
    """
    if not isinstance(w, dict) or w.get("quota_source") != LOCAL_WINDOW_ONLY_SOURCE:
        return None
    raw = w.get("local_window")
    if not isinstance(raw, dict):
        return None
    budget = _to_float(raw.get("budget"))
    used = _to_float(raw.get("used"))
    if budget is None or budget <= 0.0 or used is None:
        return None
    return {"used": max(0, int(round(used))), "budget": int(round(budget))}


def _worker_reserve_pct(w: Any, windows: Any, now: float, fable_used_pct: float | None) -> float:
    """Return the maximum effective planner-reserve % across active windows/methods of *w*.

    Prefers the additive ``quota_policy`` payload (re-evaluated at *now* against *windows*,
    which may already include fresher ``_merge_claude_passive`` values); falls back to the
    precomputed ``reserve_pct`` field. Display-only quotas never reserve anything.
    """
    if not isinstance(w, dict):
        return 0.0
    if w.get("display_only") is True:
        return 0.0
    policy = w.get("quota_policy")
    if isinstance(policy, dict):
        if policy.get("review_reserved_full") is True:
            return 100.0
        b5 = _to_float(policy.get("block_above_5h_pct"))
        b7 = _to_float(policy.get("block_above_7d_pct"))
        b5 = 100.0 if b5 is None else b5
        b7 = 100.0 if b7 is None else b7
        max_reserve_5h = _to_float(policy.get("max_reserve_5h_pct"))
        if max_reserve_5h is not None and max_reserve_5h <= 0.0:
            max_reserve_5h = None
        reserve_policy: tuple[float, float, float] | None = None
        r7 = policy.get("reserve_7d")
        if isinstance(r7, dict):
            per_hour = _to_float(r7.get("per_hour_pct"))
            per_day = _to_float(r7.get("per_day_pct"))
            max_reserve = _to_float(r7.get("max_reserve_pct"))
            if max_reserve is not None and max_reserve > 0.0:
                reserve_policy = (
                    per_hour if per_hour is not None else 1.0,
                    per_day if per_day is not None else 15.0,
                    max_reserve,
                )
        wins = windows if isinstance(windows, dict) else {}
        driver = str(w.get("driver") or "")
        candidates: list[float] = []
        u7 = _window_usage("7d", wins.get("7d"))
        if u7 is not None:
            candidates.append(
                100.0
                - effective_window_threshold(
                    b5,
                    b7,
                    reserve_policy,
                    "7d",
                    u7,
                    now,
                    fable_used_pct=fable_used_pct,
                    max_reserve_5h_pct=max_reserve_5h,
                )
            )
        w5 = wins.get("5h")
        if driver != "minimax" and has_active_5h(w5, now):
            u5 = _window_usage("5h", w5)
            if u5 is not None:
                candidates.append(
                    100.0
                    - effective_window_threshold(
                        b5,
                        b7,
                        reserve_policy,
                        "5h",
                        u5,
                        now,
                        fable_used_pct=fable_used_pct,
                        max_reserve_5h_pct=max_reserve_5h,
                    )
                )
        if not candidates:
            return 0.0
        return max(0.0, min(100.0, max(candidates)))
    raw = _to_float(w.get("reserve_pct"))
    if raw is None:
        return 0.0
    return max(0.0, min(100.0, raw))


def _build_entries(
    status_payload: dict, now: float, claude_passive: tuple[float, dict] | None
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    raw_workers = status_payload.get("workers") if isinstance(status_payload, dict) else None
    workers = raw_workers if isinstance(raw_workers, list) else []
    raw_display = status_payload.get("display_quotas") if isinstance(status_payload, dict) else None
    display_items = raw_display if isinstance(raw_display, list) else []
    display_fable_qkeys: set[str] = set()
    for dq in display_items:
        if not isinstance(dq, dict):
            continue
        dq_driver = str(dq.get("driver") or "")
        dq_account = str(dq.get("account") or "")
        dq_bucket = str(dq.get("bucket") or "")
        dq_qkey = str(dq.get("quota_key") or (f"{dq_account}:{dq_bucket}" if dq_account and dq_bucket else ""))
        if dq_driver == "claude" and (dq_bucket == "fable" or dq_qkey.endswith(":fable")) and dq_qkey:
            display_fable_qkeys.add(dq_qkey)

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    entry_by_qkey: dict[str, dict[str, Any]] = {}
    driver_accounts: dict[str, list[str]] = {}
    fable_used_by_account = _fable_used_by_account(status_payload, now)
    for w in workers:
        if not isinstance(w, dict):
            continue
        if w.get("enabled") is False:
            continue
        qkey = str(w.get("quota_key") or w.get("worker_id") or "")
        if not qkey:
            continue
        w_driver = str(w.get("driver") or "")
        w_bucket = qkey.split(":", 1)[1] if ":" in qkey else "default"
        w_windows = w.get("windows") if isinstance(w.get("windows"), dict) else {}
        if w_driver == "claude" and w_bucket == "fable" and (qkey in display_fable_qkeys or not w_windows):
            # Let display_quotas insert the Fable pill right after its Claude pill
            # (and avoid emitting a stray trailing `Fable ?` pill before first probe).
            continue
        if qkey in seen:
            # Another enabled worker already owns this quota_key: surface the highest
            # active reserve across workers sharing the bucket (e.g. a work-pool worker
            # reserving 15% for review alongside a 100%-allowed review worker).
            existing = entry_by_qkey.get(qkey)
            if existing is not None and (
                isinstance(w.get("quota_policy"), dict) or "reserve_pct" in w
            ):
                fable_used = fable_used_by_account.get(existing["account"])
                w_res = _worker_reserve_pct(w, existing["windows"], now, fable_used)
                existing["reserve_pct"] = max(existing["reserve_pct"], w_res)
            continue
        seen.add(qkey)

        driver = str(w.get("driver") or "")
        account = str(w.get("account") or qkey.split(":", 1)[0])
        bucket = qkey.split(":", 1)[1] if ":" in qkey else "default"
        accts = driver_accounts.setdefault(driver, [])
        if account not in accts:
            accts.append(account)

        windows = w.get("windows") if isinstance(w.get("windows"), dict) else {}
        observed_at = _to_float(w.get("observed_at")) or 0.0
        if driver == "claude" and bucket == "default" and w.get("planner_shared") and claude_passive is not None:
            windows = _merge_claude_passive(windows, observed_at, claude_passive)
        if driver == "minimax" and "5h" in windows:
            # MiniMax does not enforce a 5h lock; omit 5h from status bar display.
            windows = {k: v for k, v in windows.items() if k != "5h"}

        fable_used = (
            fable_used_by_account.get(account) if (driver == "claude" and bucket == "default") else None
        )
        freshness = str(w.get("freshness") or "")
        balance = _balance_of(w)
        local_window = _local_window_of(w)
        if local_window is not None:
            # The pill shows live local rem/budget counters, so an empty (or aged) sentinel snapshot
            # must never grey it out: only a probe error or an unknown snapshot makes it stale.
            stale = bool(w.get("last_probe_error")) or freshness == "unknown"
        else:
            stale = freshness not in ("fresh", "") or bool(w.get("last_probe_error"))
        entry: dict[str, Any] = {
            "driver": driver,
            "account": account,
            "bucket": bucket,
            "windows": windows,
            "stale": stale,
            "reserve_pct": _worker_reserve_pct(w, windows, now, fable_used),
        }
        if balance is not None:
            entry["balance"] = balance
        if local_window is not None:
            entry["local_window"] = local_window
        entries.append(entry)
        entry_by_qkey[qkey] = entry

    # Insert display-only quotas (e.g. Claude Fable weekly cap) right after the matching
    # account's worker entry so related pills stay visually grouped.
    for dq in display_items:
        if not isinstance(dq, dict):
            continue
        driver = str(dq.get("driver") or "")
        account = str(dq.get("account") or "")
        bucket = str(dq.get("bucket") or "")
        qkey = str(dq.get("quota_key") or (f"{account}:{bucket}" if account and bucket else ""))
        if not qkey or qkey in seen:
            continue
        seen.add(qkey)
        if not bucket and ":" in qkey:
            bucket = qkey.split(":", 1)[1]
        if not account and ":" in qkey:
            account = qkey.split(":", 1)[0]
        accts = driver_accounts.setdefault(driver, [])
        if account and account not in accts:
            accts.append(account)
        windows = dq.get("windows") if isinstance(dq.get("windows"), dict) else {}
        freshness = str(dq.get("freshness") or "")
        entry = {
            "driver": driver,
            "account": account,
            "bucket": bucket or "default",
            "windows": windows,
            "stale": freshness not in ("fresh", "") or bool(dq.get("last_probe_error")),
            "reserve_pct": 0.0,
        }
        insert_at: int | None = None
        for idx, existing in enumerate(entries):
            if existing["driver"] == driver and existing["account"] == account:
                insert_at = idx + 1
        if insert_at is not None:
            entries.insert(insert_at, entry)
        else:
            entries.append(entry)

    return entries, driver_accounts


def _palette(driver: str, bucket: str) -> tuple[str, str, str, str, str]:
    if (driver, bucket) in _PALETTE:
        return _PALETTE[(driver, bucket)]
    if driver in _DRIVER_DEFAULT:
        wide, narrow, filled_bg, empty_bg, fg = _DRIVER_DEFAULT[driver]
        bs = _BUCKET_SHORT.get(bucket, bucket.upper()) if bucket != "default" else ""
        return (f"{wide}-{bs}" if bs else wide), narrow, filled_bg, empty_bg, fg
    name = driver.upper() or "?"
    bs = _BUCKET_SHORT.get(bucket, bucket.upper()) if bucket != "default" else ""
    return (
        (f"{name}-{bs}" if bs else name),
        (driver[:2].upper() or "?"),
        FALLBACK_BG,
        EMPTY_BG,
        FALLBACK_LABEL_FG,
    )


def _label(driver: str, bucket: str, suffix: str, narrow: bool) -> str:
    wide, short, _, _, _ = _palette(driver, bucket)
    if narrow:
        return f"{short}{suffix}"
    if not suffix:
        return wide
    # Insert the account suffix before the bucket part: "AGY#2-G".
    head, sep, tail = wide.partition("-")
    return f"{head}{suffix}{sep}{tail}"


def _remaining_ratio(windows: Any, now: float) -> float | None:
    """Return binding remaining quota ratio in ``[0.0, 1.0]``, or ``None`` if unknown."""
    if not isinstance(windows, dict):
        return None
    used_values: list[float] = []
    p7 = _window_pct(windows.get("7d"))
    if p7 is not None:
        used_values.append(p7)
    w5 = windows.get("5h")
    if has_active_5h(w5, now):
        p5 = _window_pct(w5)
        if p5 is not None:
            used_values.append(p5)
    if not used_values:
        return None
    effective_used = min(100.0, max(0.0, max(used_values)))
    rem_pct = _remaining_pct(effective_used)
    # Align 0% / 100% endpoints with pct_style() (int(round(rem_pct))):
    # e.g. 99.99% used (0.01% remaining) renders as "0%" and shows a fully drained bar,
    # while 0.01% used (99.99% remaining) renders as "100%" and shows a fully filled bar.
    rounded_rem = int(round(rem_pct))
    if rounded_rem <= 0:
        return 0.0
    if rounded_rem >= 100:
        return 1.0
    return rem_pct / 100.0


def _fmt_windows(windows: dict, now: float) -> str:
    if not isinstance(windows, dict):
        return UNKNOWN_MARK
    parts: list[str] = []
    w5 = windows.get("5h")
    if has_active_5h(w5, now):
        left5 = fmt_5h_left(w5.get("resets_at"), now)
        prefix5 = left5 if left5 else "5H"
        parts.append(f"{prefix5}{pct_style(_remaining_pct(_window_pct(w5)))}")  # type: ignore[arg-type]
    w7 = windows.get("7d")
    p7 = _window_pct(w7)
    if p7 is not None:
        left = fmt_left(w7.get("resets_at"), now)
        prefix = left if left else "7D"
        parts.append(f"{prefix}{pct_style(_remaining_pct(p7))}")
    return " ".join(parts) if parts else UNKNOWN_MARK


def _fmt_3p_inline(windows: dict, now: float) -> str:
    if not isinstance(windows, dict):
        return ""
    p7 = _window_pct(windows.get("7d"))
    if p7 is None:
        return ""
    open_ = f"#[fg={SUBTLE_FG}](#[fg=colour24]3P#[fg={BASE_FG}] "
    close = f"#[fg={SUBTLE_FG}])#[fg={BASE_FG}]"
    w5 = windows.get("5h")
    if has_active_5h(w5, now):
        p5 = _window_pct(w5)
        return (
            f" {open_}{pct_style(_remaining_pct(p5))}"  # type: ignore[arg-type]
            f"#[fg={SUBTLE_FG}]/#[fg={BASE_FG}]{pct_style(_remaining_pct(p7))}{close}"
        )
    return f" {open_}{pct_style(_remaining_pct(p7))}{close}"


def _fmt_fable_inline(windows: dict, now: float) -> str:
    if not isinstance(windows, dict):
        return ""
    p7 = _window_pct(windows.get("7d"))
    if p7 is None:
        return ""
    open_ = f"#[fg={SUBTLE_FG}](#[fg=colour130]F#[fg={BASE_FG}] "
    close = f"#[fg={SUBTLE_FG}])#[fg={BASE_FG}]"
    return f" {open_}{pct_style(_remaining_pct(p7))}{close}"


def _tokenize_tmux(s: str) -> list[tuple[str, int]]:
    """Tokenize *s* into ``(token, visible_cols)`` pairs.

    ``#[...]`` style tags occupy 0 visible columns, escaped ``##`` pairs occupy
    1 visible column (never split across a background transition), and regular
    single characters occupy 1 visible column each.
    """
    tokens: list[tuple[str, int]] = []
    i = 0
    n = len(s)
    while i < n:
        if s[i] == "#":
            if i + 1 < n and s[i + 1] == "#":
                tokens.append(("##", 1))
                i += 2
                continue
            if i + 1 < n and s[i + 1] == "[":
                end = s.find("]", i + 2)
                if end != -1:
                    tokens.append((s[i : end + 1], 0))
                    i = end + 1
                    continue
        tokens.append((s[i], 1))
        i += 1
    return tokens


def _apply_dual_bg(
    inner: str,
    filled_bg: str,
    empty_bg: str,
    remaining_ratio: float | None,
    *,
    reserve_bg: str = RESERVE_BG,
    reserve_ratio: float | None = None,
) -> str:
    """Wrap *inner* in a background progress bar for *remaining_ratio*.

    Three left-to-right segments: planner reserve (reserve_bg), service-usable quota
    (filled_bg) and drained quota (empty_bg). A zero-width segment never emits a
    transition tag.
    """
    tokens = _tokenize_tmux(inner)
    total = sum(cols for _, cols in tokens)
    if remaining_ratio is None or not math.isfinite(remaining_ratio) or remaining_ratio <= 0.0 or total == 0:
        fill_cols = 0
    elif remaining_ratio >= 1.0:
        fill_cols = total
    else:
        raw = int(round(remaining_ratio * total))
        fill_cols = max(1, min(total - 1, raw)) if total >= 2 else raw

    res_cols = 0
    if (
        fill_cols > 0
        and reserve_ratio is not None
        and math.isfinite(reserve_ratio)
        and reserve_ratio > 0.0
    ):
        r_res = min(1.0, max(0.0, reserve_ratio))
        r_rem = 1.0 if (remaining_ratio is not None and remaining_ratio >= 1.0) else (remaining_ratio or 0.0)
        if r_rem <= r_res:
            # Remaining quota already sits inside the planner reserve: no usable columns left.
            res_cols = fill_cols
        elif fill_cols >= 2:
            # Keep >= 1 column of each visible tone whenever both remain.
            res_cols = max(1, min(fill_cols - 1, int(round(r_res * total))))
        else:
            res_cols = 0

    transitions: list[tuple[int, str]] = []
    if 0 < res_cols < fill_cols:
        transitions.append((res_cols, filled_bg))
    if 0 < fill_cols < total:
        transitions.append((fill_cols, empty_bg))
    start_bg = reserve_bg if res_cols > 0 else (filled_bg if fill_cols > 0 else empty_bg)
    out: list[str] = [f"#[bg={start_bg}]#[fg={BASE_FG}]"]
    ti = 0
    col = 0
    for tok, cols in tokens:
        if cols > 0:
            while ti < len(transitions) and col >= transitions[ti][0]:
                out.append(f"#[bg={transitions[ti][1]}]")
                ti += 1
        out.append(tok)
        col += cols
    out.append(PILL_END)
    return "".join(out)


def _pill(
    filled_bg: str,
    empty_bg: str,
    label_fg: str,
    label: str,
    stale: bool,
    body: str,
    remaining_ratio: float | None = 1.0,
    reserve_ratio: float | None = None,
) -> str:
    inner = (
        f" #[fg={label_fg}]#[bright]{label}#[nobright]#[fg={BASE_FG}]"
        f"{STALE_MARK if stale else ''} {body} "
    )
    return _apply_dual_bg(
        inner,
        filled_bg,
        empty_bg,
        remaining_ratio,
        reserve_bg=reserve_bg_for(filled_bg),
        reserve_ratio=reserve_ratio,
    )


# ---------------------------------------------------------------------------
# Active subagent pill
# ---------------------------------------------------------------------------

_HASH_RUN_RE = re.compile(r"#+")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def escape_tmux(text: Any) -> str:
    """Neutralise tmux format directives in untrusted text.

    Every run of ``#`` is padded to an even length, so tmux only ever sees the
    ``##`` (literal ``#``) escape and can never parse ``#[``, ``#(`` or ``#{``.
    The transform is idempotent, so already-escaped text is left unchanged.
    """
    s = "" if text is None else str(text)
    return _HASH_RUN_RE.sub(lambda m: m.group(0) + ("#" if len(m.group(0)) % 2 else ""), s)


def _clean_text(text: Any) -> str:
    """Single-line, terminal-safe, ASCII-ellipsis text (no tmux escaping)."""
    if text is None:
        return ""
    return _sanitize_terminal_text(str(text)).replace("\u2026", "..").strip()


def _clip(text: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= 2:
        return text[:max_len]
    return text[: max_len - 2].rstrip() + ".."


def _clean_unescaped(text: Any) -> str:
    """Sanitize and undo a prior ``##`` escape so clipping measures true visible width."""
    return _clean_text(text).replace("##", "#")


def _active_field(text: Any, max_cols: int) -> str:
    """Sanitize, clip by display width (on unescaped text) and finally tmux-escape a display field."""
    raw = _clean_unescaped(text)
    return escape_tmux(_clip_display_width(raw, max_cols))


def _render_active_pill(active_subagents: list[dict[str, Any]], narrow: bool) -> str:
    items = [a for a in active_subagents if isinstance(a, dict)]
    if not items:
        return ""
    primary = items[0]
    n = len(items)
    prefix = ">" if n == 1 else f">{n}"
    model = _active_field(
        _short_model(
            primary.get("model_id") or primary.get("model") or primary.get("worker_id"),
            driver=primary.get("driver"),
            effort=primary.get("effort"),
        ),
        ACTIVE_MODEL_MAX,
    )
    model = model or "?"
    head = (
        f"#[bg={ACTIVE_BG}]#[fg={BASE_FG}] "
        f"#[fg={ACTIVE_ACCENT_FG}]#[bright]{prefix} {model}#[nobright]#[fg={BASE_FG}]"
    )
    if narrow:
        title = _active_field(primary.get("title"), ACTIVE_NARROW_TITLE_MAX) or "(untitled)"
        progress = _active_field(primary.get("latest_progress"), ACTIVE_NARROW_PROGRESS_MAX)
        body = f" {title}"
        if progress:
            body += f"#[fg={SUBTLE_FG}]:#[fg={BASE_FG}] {progress}"
    else:
        title = _active_field(primary.get("title"), ACTIVE_TITLE_MAX) or "(untitled)"
        progress = _active_field(primary.get("latest_progress"), ACTIVE_PROGRESS_MAX)
        body = f" #[fg={SUBTLE_FG}]|#[fg={BASE_FG}] {title}"
        if progress:
            body += f"#[fg={SUBTLE_FG}]:#[fg={BASE_FG}] {progress}"
    return f"{head}{body} {PILL_END}"


_CLAUDE_MODEL_RE = re.compile(
    r"^claude-(opus|sonnet|haiku|fable)-(\d+)(?:-(\d+))?(?:-(low|medium|high|xhigh|max|ultra))?$",
    re.IGNORECASE,
)
_GEMINI_MODEL_RE = re.compile(
    r"^gemini-\d+-(neon|argon)(?:-(low|medium|high|xhigh|max|ultra))?$",
    re.IGNORECASE,
)
_GPT_MODEL_RE = re.compile(
    r"^gpt-\d+(?:\.\d+)?-([a-z0-9]+)(?:-(low|medium|high|xhigh|max|ultra))?$",
    re.IGNORECASE,
)
_MINIMAX_MODEL_RE = re.compile(
    r"^minimax-([a-z0-9.-]+?)(?:-(low|medium|high|xhigh|max|ultra))?$",
    re.IGNORECASE,
)
_KIMI_MODEL_RE = re.compile(
    r"^kimi-(?:(for-coding)|([a-z0-9.]+))(?:-(low|medium|high|xhigh|max|ultra))?$",
    re.IGNORECASE,
)
_GLM_MODEL_RE = re.compile(
    r"^glm-([a-z0-9.-]+?)(?:\[[^\]]+\])?(?:-(low|medium|high|xhigh|max|ultra))?$",
    re.IGNORECASE,
)
# Anthropic-compatible vendors (DeepSeek / Bailian / Volcengine). Their ids never embed an effort
# tier (``qwen3-max`` is a model name!), so the worker's explicit ``effort`` is the only tier source.
_DEEPSEEK_MODEL_RE = re.compile(r"^deepseek-([a-z0-9.-]+)$", re.IGNORECASE)
_QWEN_MODEL_RE = re.compile(r"^qwen([a-z0-9.-]+)$", re.IGNORECASE)
_DOUBAO_MODEL_RE = re.compile(r"^doubao-([a-z0-9.-]+)$", re.IGNORECASE)
_ARK_MODEL_RE = re.compile(r"^ark-([a-z0-9.-]+)$", re.IGNORECASE)
_EP_MODEL_RE = re.compile(r"^ep-([a-z0-9-]+)$", re.IGNORECASE)
# Volcengine endpoint ids look like ``ep-20250206175531-c8sqx``: keep the unique trailing segment.
_ENDPOINT_ID_TAIL_MAX = 8
_GENERIC_TIER_RE = re.compile(
    r"^(.+?)-(low|medium|high|xhigh|max|ultra)$",
    re.IGNORECASE,
)


def _short_effort(effort: Any) -> str:
    raw = _clean_unescaped(effort)
    if not raw or raw == "-":
        return ""
    return TIER_SHORT.get(raw.lower(), "")


def _short_model(model: Any, *, driver: Any = None, effort: Any = None) -> str:
    """Shorten verbose model IDs and append ``:低/:中/:高/:极高/:最高`` effort tier.

    Examples:
      - ``claude-opus-5-5-high`` + ``driver="agy"``                 -> ``AGY:Opus:高``
      - ``claude-opus-5-5``      + ``driver="claude", effort="high"`` -> ``CLD:Opus:高``
      - ``gemini-4-neon-high``   + ``driver="agy"``                 -> ``Neon:高``
      - ``gpt-6.2-sol``          + ``driver="codex", effort="xhigh"`` -> ``GPT:SOL:极高``
      - ``MiniMax-M4``           + ``driver="minimax", effort="high"`` -> ``MNMX:M4:高``
      - ``kimi-for-coding``      + ``driver="kimi", effort="high"`` -> ``KIMI:CODE:高``
      - ``deepseek-reasoner``    + ``driver="deepseek", effort="high"`` -> ``DSK:REASONER:高``
      - ``qwen3-coder-plus``     + ``driver="bailian"`` -> ``BLN:QWEN3-CODER-PLUS``
      - ``doubao-seed-code``     + ``driver="volcengine"`` -> ``VOLC:DOUBAO-SEED-CODE``
      - ``ep-20250206175531-c8sqx`` + ``driver="volcengine"`` -> ``VOLC:EP-C8SQX``
    """
    raw = _clean_unescaped(model)
    if not raw:
        return "?"
    explicit_tier = _short_effort(effort)

    def _with_tier(base: str, embedded_tier: str | None) -> str:
        tier_zh = explicit_tier or (TIER_SHORT.get(embedded_tier.lower(), "") if embedded_tier else "")
        return f"{base}:{tier_zh}" if tier_zh else base

    m = _CLAUDE_MODEL_RE.match(raw)
    if m:
        family = m.group(1).title()
        short = _with_tier(family, m.group(4))
        drv = _clean_unescaped(driver)
        if drv and drv != "-":
            prov = PROVIDER_SHORT.get(drv.lower(), drv.upper())
            return f"{prov}:{short}"
        return short
    gm = _GEMINI_MODEL_RE.match(raw)
    if gm:
        return _with_tier(gm.group(1).title(), gm.group(2))
    gptm = _GPT_MODEL_RE.match(raw)
    if gptm:
        return _with_tier(f"GPT:{gptm.group(1).upper()}", gptm.group(2))
    mmm = _MINIMAX_MODEL_RE.match(raw)
    if mmm:
        return _with_tier(f"MNMX:{mmm.group(1).upper()}", mmm.group(2))
    km = _KIMI_MODEL_RE.match(raw)
    if km:
        variant = "CODE" if km.group(1) else km.group(2).upper()
        return _with_tier(f"KIMI:{variant}", km.group(3))
    glmm = _GLM_MODEL_RE.match(raw)
    if glmm:
        return _with_tier(f"GLM:{glmm.group(1).upper()}", glmm.group(2))
    dsm = _DEEPSEEK_MODEL_RE.match(raw)
    if dsm:
        return _with_tier(f"DSK:{dsm.group(1).upper()}", None)
    qwm = _QWEN_MODEL_RE.match(raw)
    if qwm:
        return _with_tier(f"BLN:QWEN{qwm.group(1).upper()}", None)
    dbm = _DOUBAO_MODEL_RE.match(raw)
    if dbm:
        return _with_tier(f"VOLC:DOUBAO-{dbm.group(1).upper()}", None)
    akm = _ARK_MODEL_RE.match(raw)
    if akm:
        return _with_tier(f"VOLC:{akm.group(1).upper()}", None)
    epm = _EP_MODEL_RE.match(raw)
    if epm:
        tail = epm.group(1).rsplit("-", 1)[-1]
        return _with_tier(f"VOLC:EP-{tail[:_ENDPOINT_ID_TAIL_MAX].upper()}", None)
    tm = _GENERIC_TIER_RE.match(raw)
    if tm:
        return _with_tier(tm.group(1), tm.group(2))
    return _with_tier(raw, None)


def _short_role(role: Any) -> str:
    """Map a broker role to its compact abbreviation (fallback: first 4 chars)."""
    raw = _clean_unescaped(role)
    if not raw or raw == "-":
        return ""
    key = raw.lower()
    if key in ROLE_SHORT:
        return ROLE_SHORT[key]
    return raw[:4]


def _strip_tool_prefix(progress: str) -> str:
    """Strip redundant leading ``tool: `` prefix for compact subagent row display."""
    if progress == "tool:":
        return ""
    if progress.startswith("tool: "):
        return progress[6:].strip()
    return progress


def _fmt_elapsed_minutes(started_at: Any, now: float) -> str:
    """Format subagent elapsed runtime in whole minutes (3-digit right-aligned, capped at 999m)."""
    ts = _parse_timestamp(started_at)
    if ts is None:
        return ""
    mins = int((now - ts) // 60)
    if mins < 0:
        mins = 0
    elif mins > 999:
        mins = 999
    return f"{mins:3d}m"


def render_subagent_row(
    subagent: dict[str, Any],
    *,
    narrow: bool = False,
    extra_count: int = 0,
    index: int | None = None,
    total: int | None = None,
    now: float | None = None,
    max_cols: int | None = None,
) -> str:
    """Render one active subagent as a dedicated full-row tmux status badge.

    Format:
      ``{index}/{total} {mins:3d}m {model}:{role_short} [{step}] {caller_or_title} ``
      (``{index}/{total}``, ``{mins}m``, and ``[{step}]`` are omitted when absent; ``{mins}`` is capped at 999).
    Shows optional highlighted ``[{step}]`` (omitted if already verbatim inside ``caller``/``title``)
    followed by the expanded ``caller`` topic (falling back to ``title`` only when ``caller``
    is empty); verbose task title suffixes and live tool progress are intentionally omitted.
    Narrow mode (or explicit ``max_cols``) budgets fields by terminal display width (CJK = 2 cols).
    """
    if not isinstance(subagent, dict):
        return ""
    now_ts = time.time() if now is None else float(now)
    raw_caller = _clean_unescaped(subagent.get("caller"))
    raw_model = _short_model(
        subagent.get("model_id") or subagent.get("model") or subagent.get("worker_id"),
        driver=subagent.get("driver"),
        effort=subagent.get("effort"),
    )
    role_short = _short_role(subagent.get("role"))
    raw_title = _clean_unescaped(subagent.get("title")) or "(untitled)"
    has_caller = bool(raw_caller)
    raw_topic = raw_caller if has_caller else raw_title
    raw_step = _clean_unescaped(subagent.get("step")).strip("[]").strip()
    if raw_step and raw_step.lower() in raw_topic.lower():
        raw_step = ""

    has_pos = (
        isinstance(index, int)
        and not isinstance(index, bool)
        and isinstance(total, int)
        and not isinstance(total, bool)
        and index > 0
        and total > 0
    )
    badge_text = f"{index}/{total}" if has_pos else ""
    elapsed_text = _fmt_elapsed_minutes(subagent.get("started_at"), now_ts)

    has_extra = isinstance(extra_count, int) and not isinstance(extra_count, bool) and extra_count > 0
    extra_text = f" (+{extra_count})" if has_extra else ""

    col_budget = max_cols if (isinstance(max_cols, int) and max_cols > 0) else (SUBAGENT_ROW_NARROW_MAX_COLS if narrow else None)
    if col_budget is not None:
        clipped_model = _clip_display_width(raw_model, SUBAGENT_ROW_NARROW_MODEL_MAX) or "?"
        model_role_raw = f"{clipped_model}:{role_short}" if role_short else clipped_model
        b_cols = (_display_width(badge_text) + 1) if badge_text else 0
        e_cols = (_display_width(elapsed_text) + 1) if elapsed_text else 0
        # [badge + " "] + [elapsed + " "] + model(role) + optional " (+N)" + trailing " " (1)
        base_cols = b_cols + e_cols + _display_width(model_role_raw) + _display_width(extra_text) + 1
        clipped_step = ""
        if raw_step:
            # Need at least " [x]" (3 cols + step width) inside col_budget
            max_step_cols = min(SUBAGENT_ROW_NARROW_STEP_MAX, col_budget - base_cols - 3)
            if max_step_cols >= 1:
                clipped_step = _clip_display_width(raw_step, max_step_cols)
        step_cols = (_display_width(clipped_step) + 3) if clipped_step else 0  # " [" + step + "]"
        topic_avail = col_budget - base_cols - step_cols - 1  # 1 col for space before topic
        clipped_topic = _clip_display_width(raw_topic, topic_avail) if topic_avail >= 1 else ""
    else:
        clipped_model = _clip_display_width(raw_model, ACTIVE_MODEL_MAX) or "?"
        model_role_raw = f"{clipped_model}:{role_short}" if role_short else clipped_model
        clipped_step = _clip_display_width(raw_step, SUBAGENT_ROW_STEP_MAX) if raw_step else ""
        clipped_topic = _clip_display_width(raw_topic, SUBAGENT_ROW_WIDE_CALLER_MAX)

    model_role = escape_tmux(model_role_raw)
    step = escape_tmux(clipped_step)
    topic = escape_tmux(clipped_topic)

    badge_part = f"#[fg={ACTIVE_ACCENT_FG}]#[bright]{badge_text}#[nobright] " if badge_text else ""
    elapsed_part = f"#[fg={SUBTLE_FG}]{elapsed_text}#[fg={BASE_FG}] " if elapsed_text else ""
    head = (
        f"#[bg={ACTIVE_BG}]#[fg={BASE_FG}]"
        f"{badge_part}"
        f"{elapsed_part}"
        f"#[fg={SUBAGENT_MODEL_FG}]#[bright]{model_role}#[nobright]#[fg={BASE_FG}]"
    )
    step_part = f" #[fg={ACTIVE_ACCENT_FG}]#[bright][{step}]#[nobright]#[fg={BASE_FG}]" if step else ""
    if topic and has_caller:
        topic_part = f" #[fg={SUBAGENT_CALLER_FG}]{topic}#[fg={BASE_FG}]"
    elif topic:
        topic_part = f" {topic}"
    else:
        topic_part = ""
    body = f"{step_part}{topic_part}"
    tail = (
        f" #[fg={ACTIVE_ACCENT_FG}]#[bright](+{extra_count})#[nobright]#[fg={BASE_FG}]"
        if has_extra
        else ""
    )
    return f"{head}{body}{tail} {PILL_END}"


def render_subagent_rows(
    active_subagents: list[dict[str, Any]] | None,
    *,
    narrow: bool = False,
    max_lines: int = MAX_SUBAGENT_LINES,
    total_active: int | None = None,
    now: float | None = None,
) -> list[str]:
    """Render up to ``max_lines`` dedicated per-subagent tmux status rows.

    Each row displays its 1-based position out of ``effective_total`` (e.g.
    ``1/5``, ``2/5``, ``3/5``) and elapsed runtime in minutes so overflow
    and long-running tasks are immediately visible on every row.
    """
    if not active_subagents or max_lines <= 0:
        return []
    items = [a for a in active_subagents if isinstance(a, dict)]
    if not items:
        return []
    now_ts = time.time() if now is None else float(now)
    visible = items[:max_lines]
    effective_total = len(items)
    if isinstance(total_active, int) and not isinstance(total_active, bool) and total_active > effective_total:
        effective_total = total_active
    rows: list[str] = []
    for idx, item in enumerate(visible):
        rows.append(
            render_subagent_row(
                item,
                narrow=narrow,
                index=idx + 1,
                total=effective_total,
                now=now_ts,
            )
        )
    return rows


def render_subagent_grid_rows(
    active_subagents: list[dict[str, Any]] | None,
    *,
    cols: int = 2,
    cell_cols: int = SUBAGENT_GRID_CELL_COLS,
    gap: int = SUBAGENT_GRID_GAP,
    max_lines: int = MAX_SUBAGENT_LINES,
    total_active: int | None = None,
    now: float | None = None,
) -> list[str]:
    """Pack active subagents into aligned multi-column tmux status rows (``cols`` per row).

    Each cell is bounded to ``cell_cols`` display columns, and the shared column width is
    dynamically set to the longest rendered cell (``max(visible_width(c))``) so columns stay
    tightly packed without excessive whitespace while remaining strictly left-aligned.
    """
    if not active_subagents or max_lines <= 0 or cols <= 1:
        return render_subagent_rows(
            active_subagents, narrow=False, max_lines=max_lines, total_active=total_active, now=now
        )
    items = [a for a in active_subagents if isinstance(a, dict)]
    if not items:
        return []
    now_ts = time.time() if now is None else float(now)
    actual_total = (
        max(len(items), total_active)
        if isinstance(total_active, int) and not isinstance(total_active, bool) and total_active > 0
        else len(items)
    )
    cells = [
        render_subagent_row(item, index=idx + 1, total=actual_total, now=now_ts, max_cols=cell_cols)
        for idx, item in enumerate(items)
    ]
    col_w = max((visible_width(c) for c in cells), default=0)
    rows: list[str] = []
    for start in range(0, len(cells), cols):
        if len(rows) >= max_lines:
            break
        chunk = cells[start : start + cols]
        parts: list[str] = []
        for c_idx, cell in enumerate(chunk):
            parts.append(cell)
            if c_idx + 1 < len(chunk):
                pad = max(0, col_w - visible_width(cell)) + gap
                parts.append(f"#[bg=default]#[fg=default]{' ' * pad}")
        rows.append("".join(parts))
    return rows


def subagent_grid_col_width(
    active_subagents: list[dict[str, Any]] | None,
    *,
    cell_cols: int = SUBAGENT_GRID_CELL_COLS,
    total_active: int | None = None,
    now: float | None = None,
) -> int:
    """Return the display width of the longest active subagent cell (capped at ``cell_cols``)."""
    if not active_subagents:
        return 0
    items = [a for a in active_subagents if isinstance(a, dict)]
    if not items:
        return 0
    now_ts = time.time() if now is None else float(now)
    actual_total = (
        max(len(items), total_active)
        if isinstance(total_active, int) and not isinstance(total_active, bool) and total_active > 0
        else len(items)
    )
    return max(
        visible_width(render_subagent_row(item, index=idx + 1, total=actual_total, now=now_ts, max_cols=cell_cols))
        for idx, item in enumerate(items)
    )


def _find_attempt_log(state_dir: Path, task_id: str, turn_id: Any, attempt_id: str) -> Path | None:
    """Return the exact stdout log of this attempt, or ``None`` if it does not exist yet.

    Deliberately no fallback to other turns/attempts of the same task: a new turn
    or retry (e.g. still ``starting``) must never show a prior attempt's progress.
    """
    if not (_SAFE_ID_RE.match(task_id or "") and _SAFE_ID_RE.match(attempt_id or "")):
        return None
    if isinstance(turn_id, bool) or not isinstance(turn_id, int):
        return None
    exact = state_dir / "logs" / f"{task_id}_t{turn_id}_{attempt_id}.log"
    try:
        return exact if exact.is_file() else None
    except OSError:
        return None


def _attempt_row_is_live(row: sqlite3.Row, now: float) -> bool:
    """Return False for obviously dead/expired attempts so stuck zombies never crowd the status bar."""
    try:
        cols = row.keys()
    except Exception:
        cols = ()
    if "turn_deadline_at" in cols:
        deadline = _to_float(row["turn_deadline_at"])
        if deadline is not None and now > deadline + 60.0:
            return False
    if "runner_pid" in cols:
        rpid = row["runner_pid"]
        if isinstance(rpid, int) and not isinstance(rpid, bool) and rpid > 1:
            try:
                os.kill(rpid, 0)
            except ProcessLookupError:
                return False
            except OSError:
                pass
    return True


def count_active_subagents(state_dir: Path) -> int:
    """Return total count of currently live active broker attempts (never raises)."""
    try:
        state_dir = Path(state_dir).expanduser()
        db_path = state_dir / "state.db"
        if not db_path.is_file():
            return 0
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=1000;")
            att_cols = {r["name"] for r in conn.execute("PRAGMA table_info(attempts)").fetchall()}
            sel = ["status"]
            if "runner_pid" in att_cols:
                sel.append("runner_pid")
            if "turn_deadline_at" in att_cols:
                sel.append("turn_deadline_at")
            sql = f"SELECT {', '.join(sel)} FROM attempts WHERE status IN ({placeholders})"
            rows = conn.execute(sql, ACTIVE_STATUSES).fetchall()
            now = time.time()
            return sum(1 for r in rows if _attempt_row_is_live(r, now))
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return 0


def collect_active_subagents(state_dir: Path, *, limit: int = ACTIVE_QUERY_LIMIT) -> list[dict[str, Any]]:
    """Return currently live active broker attempts (oldest first) for the tmux pill.

    Opens ``state_dir / "state.db"`` strictly read-only and never raises: a
    missing, locked or malformed database yields ``[]``. Every string field is
    terminal-sanitized and tmux-escaped (``#`` -> ``##``). Dead-runner or
    deadline-expired zombie rows are filtered out.
    """
    try:
        if limit <= 0:
            return []
        state_dir = Path(state_dir).expanduser()
        db_path = state_dir / "state.db"
        if not db_path.is_file():
            return []
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=1000;")
            task_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            att_cols = {r["name"] for r in conn.execute("PRAGMA table_info(attempts)").fetchall()}
            title_sel = "t.title AS task_title" if "title" in task_cols else "NULL AS task_title"
            caller_sel = "t.caller AS task_caller" if "caller" in task_cols else "NULL AS task_caller"
            step_sel = "t.step AS task_step" if "step" in task_cols else "NULL AS task_step"
            workdir_sel = "t.workdir AS workdir" if "workdir" in task_cols else "NULL AS workdir"
            rpid_sel = "a.runner_pid AS runner_pid" if "runner_pid" in att_cols else "NULL AS runner_pid"
            driver_sel = "a.driver AS driver" if "driver" in att_cols else "NULL AS driver"
            effort_sel = "a.effort AS effort" if "effort" in att_cols else "NULL AS effort"
            dead_sel = (
                "a.turn_deadline_at AS turn_deadline_at"
                if "turn_deadline_at" in att_cols
                else "NULL AS turn_deadline_at"
            )
            sql = (
                "SELECT a.attempt_id AS attempt_id, a.task_id AS task_id, a.turn_id AS turn_id, "
                f"a.status AS status, a.worker_id AS worker_id, {driver_sel}, a.model_id AS model_id, "
                f"{effort_sel}, a.started_at AS started_at, {rpid_sel}, {dead_sel}, t.role AS role, tu.prompt AS prompt, "
                f"{title_sel}, {caller_sel}, {step_sel}, {workdir_sel} "
                "FROM attempts a "
                "LEFT JOIN tasks t ON t.task_id = a.task_id "
                "LEFT JOIN turns tu ON tu.task_id = a.task_id AND tu.turn_id = a.turn_id "
                f"WHERE a.status IN ({placeholders}) "
                "ORDER BY a.started_at ASC, a.attempt_id ASC"
            )
            all_rows = conn.execute(sql, ACTIVE_STATUSES).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError):
        return []

    now = time.time()
    rows = [r for r in all_rows if _attempt_row_is_live(r, now)][:limit]

    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            task_id = str(row["task_id"] or "")
            attempt_id = str(row["attempt_id"] or "")
            turn_id = row["turn_id"]
            log_path = _find_attempt_log(state_dir, task_id, turn_id, attempt_id)
            progress = extract_latest_progress(log_path) if log_path is not None else None
            prompt = row["prompt"]
            explicit_title = _clean_text(row["task_title"]) if row["task_title"] else ""
            if explicit_title:
                title = explicit_title
            else:
                title = derive_task_title(
                    prompt if isinstance(prompt, str) else None,
                    max_len=ACTIVE_COLLECT_TITLE_MAX,
                )
            explicit_caller = _clean_text(row["task_caller"]) if row["task_caller"] else ""
            if explicit_caller:
                caller = explicit_caller
            elif row["workdir"]:
                caller = _clean_text(Path(str(row["workdir"])).name)
            else:
                caller = ""
            raw_driver = _clean_text(row["driver"])
            raw_model_id = _clean_text(row["model_id"])
            raw_effort = _clean_text(row["effort"])
            if not raw_effort and raw_driver.lower() == "minimax" and raw_model_id.lower().startswith("minimax-m4"):
                # MiniMax-M4 runs at server-side `max` reasoning effort when --effort is omitted.
                raw_effort = "max"
            out.append(
                {
                    "task_id": escape_tmux(_clean_text(task_id)),
                    "turn_id": turn_id if isinstance(turn_id, int) else None,
                    "attempt_id": escape_tmux(_clean_text(attempt_id)),
                    "role": escape_tmux(_clean_text(row["role"])) or "-",
                    "worker_id": escape_tmux(_clean_text(row["worker_id"])) or "-",
                    "driver": escape_tmux(raw_driver),
                    "model_id": escape_tmux(raw_model_id) or "-",
                    "effort": escape_tmux(raw_effort),
                    "status": escape_tmux(_clean_text(row["status"])),
                    "started_at": _to_float(row["started_at"]),
                    "caller": escape_tmux(caller),
                    "step": escape_tmux(_clean_text(row["task_step"])) if row["task_step"] else "",
                    "title": escape_tmux(_clip(_clean_text(title), ACTIVE_COLLECT_TITLE_MAX)),
                    "latest_progress": escape_tmux(_clean_text(progress)) or None,
                }
            )
        except Exception:
            continue
    return out


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def render_tmux_status(
    status_payload: dict,
    *,
    narrow: bool = False,
    now: float | None = None,
    claude_passive: tuple[float, dict] | None = None,
    active_subagents: list[dict[str, Any]] | None = None,
) -> str:
    """Render one tmux status segment (no trailing newline).

    When ``active_subagents`` (see :func:`collect_active_subagents`) is non-empty,
    a dark-amber pill showing the primary subagent's model / title / progress is
    appended; otherwise the output is identical to the quota-only rendering.
    """
    now = time.time() if now is None else float(now)
    entries, driver_accounts = _build_entries(status_payload, now, claude_passive)

    def suffix(e: dict[str, Any]) -> str:
        accts = driver_accounts.get(e["driver"]) or []
        return f"#{accts.index(e['account']) + 1}" if len(accts) > 1 else ""

    agy_gemini_accounts = {e["account"] for e in entries if e["driver"] == "agy" and e["bucket"] == "gemini"}
    agy_3p = {e["account"]: e for e in entries if e["driver"] == "agy" and e["bucket"] == "3p"}
    claude_default_accounts = {e["account"] for e in entries if e["driver"] == "claude" and e["bucket"] == "default"}
    claude_fable = {e["account"]: e for e in entries if e["driver"] == "claude" and e["bucket"] == "fable"}

    pills: list[str] = []
    for e in entries:
        d, b = e["driver"], e["bucket"]
        if narrow and d == "agy" and b == "3p" and e["account"] in agy_gemini_accounts:
            continue  # folded into the AGY gemini pill below
        if narrow and d == "claude" and b == "fable" and e["account"] in claude_default_accounts:
            continue  # folded into the Claude default pill below
        _, _, filled_bg, empty_bg, label_fg = _palette(d, b)
        balance = e.get("balance")
        local_window = e.get("local_window")
        if balance is not None:
            amt = float(balance["amount"])
            body = _fmt_balance(amt, str(balance.get("currency") or "CNY"))
            ratio = 1.0 if amt > 0.0 else 0.0
        elif local_window is not None:
            # Local rolling window: "rem/budget" text plus a bar filled by the remaining ratio.
            used, budget = int(local_window["used"]), int(local_window["budget"])
            body = f"{max(0, budget - used)}/{budget}"
            ratio = max(0.0, min(1.0, (budget - used) / float(budget)))
        else:
            body = _fmt_windows(e["windows"], now)
            ratio = _remaining_ratio(e["windows"], now)
        stale = e["stale"]
        if narrow and d == "agy" and b == "gemini" and e["account"] in agy_3p:
            e3 = agy_3p[e["account"]]
            body += _fmt_3p_inline(e3["windows"], now)
            stale = stale or e3["stale"]
        if narrow and d == "claude" and b == "default" and e["account"] in claude_fable:
            ef = claude_fable[e["account"]]
            body += _fmt_fable_inline(ef["windows"], now)
            stale = stale or ef["stale"]
        reserve_pct = _to_float(e.get("reserve_pct")) or 0.0
        reserve_ratio = min(1.0, max(0.0, reserve_pct / 100.0))
        pills.append(
            _pill(
                filled_bg,
                empty_bg,
                label_fg,
                _label(d, b, suffix(e), narrow),
                stale,
                body,
                ratio,
                reserve_ratio=reserve_ratio,
            )
        )

    if not pills:
        line = f"#[fg={SUBTLE_FG}]AI usage: no workers#[fg=default]"
    else:
        line = PILL_GAP.join(pills)
    if active_subagents:
        active = _render_active_pill(active_subagents, narrow)
        if active:
            line = f"{line}{PILL_GAP}{active}"
    return line


def render_tmux_pair(
    status_payload: dict,
    *,
    now: float | None = None,
    claude_passive: tuple[float, dict] | None = None,
    active_subagents: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Return ``(wide, narrow)`` renderings computed against the same ``now``."""
    now = time.time() if now is None else float(now)
    wide = render_tmux_status(
        status_payload, narrow=False, now=now, claude_passive=claude_passive, active_subagents=active_subagents
    )
    narrow = render_tmux_status(
        status_payload, narrow=True, now=now, claude_passive=claude_passive, active_subagents=active_subagents
    )
    return wide, narrow


def _atomic_write_text(path: Path, content: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_tmux_cache_files(
    cache_dir: Path,
    wide: str,
    narrow: str,
    *,
    has_active: bool = False,
    subagent_rows_wide: list[str] | None = None,
    subagent_rows_narrow: list[str] | None = None,
    subagent_rows_wide2: list[str] | None = None,
    subagent_rows_wide3: list[str] | None = None,
    subagent_rows_wide4: list[str] | None = None,
    subagent_col_width: int | None = None,
) -> tuple[Path, Path]:
    """Atomically write quota and per-subagent cache files in ``cache_dir``.

    Writes ``rendered_wide.txt`` and ``rendered_narrow.txt`` for the AI quota row,
    ``subagent_{i}_{wide,narrow,wide2,wide3,wide4}.txt`` for each active subagent row,
    ``active_count.txt`` with the row count, removes stale ``subagent_*_*.txt``
    files when the active count shrinks, and maintains the empty ``has_active``
    marker so ``scripts/tmux-ai-usage`` can switch to the fast re-render cadence.
    """
    cache_dir = Path(cache_dir).expanduser()
    cache_dir.mkdir(parents=True, exist_ok=True)
    wide_path = cache_dir / "rendered_wide.txt"
    narrow_path = cache_dir / "rendered_narrow.txt"
    _atomic_write_text(wide_path, wide + "\n")
    _atomic_write_text(narrow_path, narrow + "\n")
    _atomic_write_text(cache_dir / "wide_width.txt", f"{visible_width(wide)}\n")

    rows_w = list(subagent_rows_wide) if subagent_rows_wide is not None else []
    rows_n = list(subagent_rows_narrow) if subagent_rows_narrow is not None else []
    rows_w2 = list(subagent_rows_wide2) if subagent_rows_wide2 is not None else []
    rows_w3 = list(subagent_rows_wide3) if subagent_rows_wide3 is not None else []
    rows_w4 = list(subagent_rows_wide4) if subagent_rows_wide4 is not None else []
    count = max(len(rows_w), len(rows_n))

    written_subagent_names: set[str] = set()
    for suffix, rlist in (
        ("wide", rows_w),
        ("narrow", rows_n),
        ("wide2", rows_w2),
        ("wide3", rows_w3),
        ("wide4", rows_w4),
    ):
        for idx, row in enumerate(rlist):
            name = f"subagent_{idx}_{suffix}.txt"
            _atomic_write_text(cache_dir / name, row + "\n")
            written_subagent_names.add(name)

    for stale in cache_dir.glob("subagent_*_*.txt"):
        if stale.name not in written_subagent_names:
            try:
                stale.unlink()
            except FileNotFoundError:
                pass

    _atomic_write_text(cache_dir / "active_count.txt", f"{min(count, MAX_SUBAGENT_LINES)}\n")
    _atomic_write_text(cache_dir / "subagent_total.txt", f"{count}\n")
    if subagent_col_width is not None and subagent_col_width > 0:
        _atomic_write_text(cache_dir / "subagent_col_width.txt", f"{int(subagent_col_width)}\n")
    elif count == 0:
        try:
            (cache_dir / "subagent_col_width.txt").unlink()
        except FileNotFoundError:
            pass
    if count == 0:
        try:
            (cache_dir / "subagent_page.txt").unlink()
        except FileNotFoundError:
            pass

    marker = cache_dir / "has_active"
    if has_active or count > 0:
        marker.touch(mode=0o644, exist_ok=True)
    else:
        try:
            marker.unlink()
        except FileNotFoundError:
            pass
    return wide_path, narrow_path
