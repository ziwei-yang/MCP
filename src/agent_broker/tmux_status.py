"""Render agent-broker quota status as a tmux status-line segment.

Use Case 1 (tmux status bar): every registered AI quota scope is rendered as a
distinct dark background "pill" (badge) instead of being separated by faint
``|`` dividers. This module is the single source of truth for the formatting;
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
import tempfile
import time
from typing import Any

# ---------------------------------------------------------------------------
# Styling
# ---------------------------------------------------------------------------

BASE_FG = "colour255"
SUBTLE_FG = "colour246"

#: Gap inserted between two pills (1 visible space on the default background).
PILL_GAP = "#[bg=default]#[fg=default] "
#: Every pill ends with this reset sequence.
PILL_END = "#[bg=default]#[fg=default]#[nobright]"

STALE_MARK = f"#[fg={SUBTLE_FG}]~#[fg={BASE_FG}]"
UNKNOWN_MARK = f"#[fg={SUBTLE_FG}]?#[fg={BASE_FG}]"

# (driver, bucket) -> (wide label, narrow label, pill bg, label fg)
_PALETTE: dict[tuple[str, str], tuple[str, str, str, str]] = {
    ("agy", "gemini"): ("AGY-G", "AGY", "colour23", "colour87"),
    ("agy", "3p"): ("AGY-3P", "AGY-3P", "colour24", "colour117"),
    ("agy", "argon"): ("AGY-A", "AGY-A", "colour22", "colour120"),
    ("claude", "default"): ("Claude", "CL", "colour53", "colour213"),
    ("codex", "default"): ("Codex", "CX", "colour17", "colour75"),
}
# Driver-level defaults for known drivers with an unlisted bucket.
_DRIVER_DEFAULT: dict[str, tuple[str, str, str, str]] = {
    "agy": ("AGY", "AGY", "colour23", "colour87"),
    "claude": ("Claude", "CL", "colour53", "colour213"),
    "codex": ("Codex", "CX", "colour17", "colour75"),
}
FALLBACK_BG = "colour236"
FALLBACK_LABEL_FG = "colour255"

_BUCKET_SHORT = {"gemini": "G", "3p": "3P", "argon": "A"}

_TMUX_TAG_RE = re.compile(r"#\[[^\]]*\]")
_ISO_TZ_NOCOLON_RE = re.compile(r"([+-]\d{2})(\d{2})$")
_ISO_FRAC_RE = re.compile(r"^(.+?)\.(\d+)([+-]\d{2}:\d{2}|)$")

DEFAULT_CLAUDE_PASSIVE_CACHE = Path("~/.cache/claude_usage/rate_limits.json")


def strip_tmux_tags(s: str) -> str:
    """Remove ``#[...]`` style directives, leaving only visible text."""
    return _TMUX_TAG_RE.sub("", s)


def visible_width(s: str) -> int:
    return len(strip_tmux_tags(s).rstrip("\n"))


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


def pct_style(pct: float) -> str:
    """Colour a percentage for a dark pill without touching the background."""
    p = int(round(pct))
    if p > 80:
        return f"#[fg=colour203]#[bright]{p}%#[nobright]#[fg={BASE_FG}]"
    if p > 50:
        return f"#[fg=colour226]{p}%#[fg={BASE_FG}]"
    return f"#[fg=colour82]{p}%#[fg={BASE_FG}]"


def fmt_left(resets_at: Any, now: float) -> str:
    """Countdown until reset: ``{d}D{h}H`` / ``{h}H`` / ``<1H`` / ``""``."""
    r = _parse_timestamp(resets_at)
    if r is None:
        return ""
    secs = int(r - now)
    if secs <= 0:
        return ""
    d = secs // 86400
    h = (secs % 86400) // 3600
    if d > 0:
        return f"{d}D{h}H"
    if h > 0:
        return f"{h}H"
    return "<1H"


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


def _build_entries(
    status_payload: dict, now: float, claude_passive: tuple[float, dict] | None
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    raw_workers = status_payload.get("workers") if isinstance(status_payload, dict) else None
    workers = raw_workers if isinstance(raw_workers, list) else []
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    driver_accounts: dict[str, list[str]] = {}
    for w in workers:
        if not isinstance(w, dict):
            continue
        qkey = str(w.get("quota_key") or w.get("worker_id") or "")
        if not qkey or qkey in seen:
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
        if driver == "claude" and w.get("planner_shared") and claude_passive is not None:
            windows = _merge_claude_passive(windows, observed_at, claude_passive)

        freshness = str(w.get("freshness") or "")
        entries.append(
            {
                "driver": driver,
                "account": account,
                "bucket": bucket,
                "windows": windows,
                "stale": freshness not in ("fresh", "") or bool(w.get("last_probe_error")),
            }
        )
    return entries, driver_accounts


def _palette(driver: str, bucket: str) -> tuple[str, str, str, str]:
    if (driver, bucket) in _PALETTE:
        return _PALETTE[(driver, bucket)]
    if driver in _DRIVER_DEFAULT:
        wide, narrow, bg, fg = _DRIVER_DEFAULT[driver]
        bs = _BUCKET_SHORT.get(bucket, bucket.upper()) if bucket != "default" else ""
        return (f"{wide}-{bs}" if bs else wide), narrow, bg, fg
    name = driver.upper() or "?"
    bs = _BUCKET_SHORT.get(bucket, bucket.upper()) if bucket != "default" else ""
    return (f"{name}-{bs}" if bs else name), (driver[:2].upper() or "?"), FALLBACK_BG, FALLBACK_LABEL_FG


def _label(driver: str, bucket: str, suffix: str, narrow: bool) -> str:
    wide, short, _, _ = _palette(driver, bucket)
    if narrow:
        return f"{short}{suffix}"
    if not suffix:
        return wide
    # Insert the account suffix before the bucket part: "AGY#2-G".
    head, sep, tail = wide.partition("-")
    return f"{head}{suffix}{sep}{tail}"


def _fmt_windows(windows: dict, now: float) -> str:
    if not isinstance(windows, dict):
        return UNKNOWN_MARK
    parts: list[str] = []
    w5 = windows.get("5h")
    if has_active_5h(w5, now):
        parts.append(f"5h {pct_style(_window_pct(w5))}")  # type: ignore[arg-type]
    w7 = windows.get("7d")
    p7 = _window_pct(w7)
    if p7 is not None:
        s = f"7d {pct_style(p7)}"
        left = fmt_left(w7.get("resets_at"), now)
        if left:
            s += f" {left}"
        parts.append(s)
    return " ".join(parts) if parts else UNKNOWN_MARK


def _fmt_3p_inline(windows: dict, now: float) -> str:
    if not isinstance(windows, dict):
        return ""
    p7 = _window_pct(windows.get("7d"))
    if p7 is None:
        return ""
    open_ = f"#[fg={SUBTLE_FG}](#[fg=colour117]3P#[fg={BASE_FG}] "
    close = f"#[fg={SUBTLE_FG}])#[fg={BASE_FG}]"
    w5 = windows.get("5h")
    if has_active_5h(w5, now):
        p5 = _window_pct(w5)
        return f" {open_}{pct_style(p5)}#[fg={SUBTLE_FG}]/#[fg={BASE_FG}]{pct_style(p7)}{close}"  # type: ignore[arg-type]
    return f" {open_}{pct_style(p7)}{close}"


def _pill(bg: str, label_fg: str, label: str, stale: bool, body: str) -> str:
    return (
        f"#[bg={bg}]#[fg={BASE_FG}] "
        f"#[fg={label_fg}]#[bright]{label}#[nobright]#[fg={BASE_FG}]"
        f"{STALE_MARK if stale else ''} {body} "
        f"{PILL_END}"
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def render_tmux_status(
    status_payload: dict,
    *,
    narrow: bool = False,
    now: float | None = None,
    claude_passive: tuple[float, dict] | None = None,
) -> str:
    """Render one tmux status segment (no trailing newline)."""
    now = time.time() if now is None else float(now)
    entries, driver_accounts = _build_entries(status_payload, now, claude_passive)

    def suffix(e: dict[str, Any]) -> str:
        accts = driver_accounts.get(e["driver"]) or []
        return f"#{accts.index(e['account']) + 1}" if len(accts) > 1 else ""

    agy_gemini_accounts = {e["account"] for e in entries if e["driver"] == "agy" and e["bucket"] == "gemini"}
    agy_3p = {e["account"]: e for e in entries if e["driver"] == "agy" and e["bucket"] == "3p"}

    pills: list[str] = []
    for e in entries:
        d, b = e["driver"], e["bucket"]
        if narrow and d == "agy" and b == "3p" and e["account"] in agy_gemini_accounts:
            continue  # folded into the AGY gemini pill below
        _, _, bg, label_fg = _palette(d, b)
        body = _fmt_windows(e["windows"], now)
        stale = e["stale"]
        if narrow and d == "agy" and b == "gemini" and e["account"] in agy_3p:
            e3 = agy_3p[e["account"]]
            body += _fmt_3p_inline(e3["windows"], now)
            stale = stale or e3["stale"]
        pills.append(_pill(bg, label_fg, _label(d, b, suffix(e), narrow), stale, body))

    if not pills:
        return f"#[fg={SUBTLE_FG}]AI usage: no workers#[fg=default]"
    return PILL_GAP.join(pills)


def render_tmux_pair(
    status_payload: dict,
    *,
    now: float | None = None,
    claude_passive: tuple[float, dict] | None = None,
) -> tuple[str, str]:
    """Return ``(wide, narrow)`` renderings computed against the same ``now``."""
    now = time.time() if now is None else float(now)
    wide = render_tmux_status(status_payload, narrow=False, now=now, claude_passive=claude_passive)
    narrow = render_tmux_status(status_payload, narrow=True, now=now, claude_passive=claude_passive)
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


def write_tmux_cache_files(cache_dir: Path, wide: str, narrow: str) -> tuple[Path, Path]:
    """Atomically write ``rendered_wide.txt`` / ``rendered_narrow.txt`` in ``cache_dir``."""
    cache_dir = Path(cache_dir).expanduser()
    cache_dir.mkdir(parents=True, exist_ok=True)
    wide_path = cache_dir / "rendered_wide.txt"
    narrow_path = cache_dir / "rendered_narrow.txt"
    _atomic_write_text(wide_path, wide + "\n")
    _atomic_write_text(narrow_path, narrow + "\n")
    return wide_path, narrow_path
