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

from agent_broker.progress import _sanitize_terminal_text, derive_task_title, extract_latest_progress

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

#: Uniform dark charcoal background for the drained/used portion of every AI pill.
EMPTY_BG = "colour235"

# (driver, bucket) -> (wide label, narrow label, filled bg, empty bg, label fg)
_PALETTE: dict[tuple[str, str], tuple[str, str, str, str, str]] = {
    ("agy", "gemini"): ("AGY-G", "AGY", "colour30", EMPTY_BG, "colour87"),
    ("agy", "3p"): ("AGY-3P", "AGY-3P", "colour31", EMPTY_BG, "colour117"),
    ("agy", "argon"): ("AGY-A", "AGY-A", "colour28", EMPTY_BG, "colour120"),
    ("claude", "default"): ("Claude", "CL", "colour90", EMPTY_BG, "colour213"),
    ("codex", "default"): ("Codex", "CX", "colour25", EMPTY_BG, "colour75"),
}
# Driver-level defaults for known drivers with an unlisted bucket.
_DRIVER_DEFAULT: dict[str, tuple[str, str, str, str, str]] = {
    "agy": ("AGY", "AGY", "colour30", EMPTY_BG, "colour87"),
    "claude": ("Claude", "CL", "colour90", EMPTY_BG, "colour213"),
    "codex": ("Codex", "CX", "colour25", EMPTY_BG, "colour75"),
}
FALLBACK_BG = "colour240"
FALLBACK_LABEL_FG = "colour255"

#: Active subagent pill: dark amber background, bright yellow accent.
ACTIVE_BG = "colour94"
ACTIVE_ACCENT_FG = "colour220"
ACTIVE_TITLE_MAX = 20
ACTIVE_PROGRESS_MAX = 24
ACTIVE_NARROW_TITLE_MAX = 14
ACTIVE_NARROW_PROGRESS_MAX = 14
ACTIVE_MODEL_MAX = 32
ACTIVE_STATUSES = ("starting", "running", "cancelling")
#: Upper bound on rows (and log tails) inspected per render.
ACTIVE_QUERY_LIMIT = 16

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
    return (100.0 - effective_used) / 100.0


def _fmt_windows(windows: dict, now: float) -> str:
    if not isinstance(windows, dict):
        return UNKNOWN_MARK
    parts: list[str] = []
    w5 = windows.get("5h")
    if has_active_5h(w5, now):
        parts.append(f"5H{pct_style(_window_pct(w5))}")  # type: ignore[arg-type]
    w7 = windows.get("7d")
    p7 = _window_pct(w7)
    if p7 is not None:
        left = fmt_left(w7.get("resets_at"), now)
        prefix = left if left else "7D"
        parts.append(f"{prefix}{pct_style(p7)}")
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
) -> str:
    """Wrap *inner* in a two-tone background progress bar for *remaining_ratio*."""
    tokens = _tokenize_tmux(inner)
    total = sum(cols for _, cols in tokens)
    if remaining_ratio is None or not math.isfinite(remaining_ratio) or remaining_ratio <= 0.0 or total == 0:
        fill_cols = 0
    elif remaining_ratio >= 1.0:
        fill_cols = total
    else:
        raw = int(round(remaining_ratio * total))
        fill_cols = max(1, min(total - 1, raw)) if total >= 2 else raw

    start_bg = filled_bg if fill_cols > 0 else empty_bg
    out: list[str] = [f"#[bg={start_bg}]#[fg={BASE_FG}]"]
    need_split = 0 < fill_cols < total
    col = 0
    for tok, cols in tokens:
        if need_split and cols > 0 and col == fill_cols:
            out.append(f"#[bg={empty_bg}]")
            need_split = False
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
) -> str:
    inner = (
        f" #[fg={label_fg}]#[bright]{label}#[nobright]#[fg={BASE_FG}]"
        f"{STALE_MARK if stale else ''} {body} "
    )
    return _apply_dual_bg(inner, filled_bg, empty_bg, remaining_ratio)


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


def _active_field(text: Any, max_len: int) -> str:
    """Sanitize, clip (on unescaped text) and finally tmux-escape a display field."""
    raw = _clean_text(text)
    # Undo a prior ``##`` escape (e.g. from collect_active_subagents) before
    # clipping so a pair is never split and lengths reflect visible width.
    raw = raw.replace("##", "#")
    return escape_tmux(_clip(raw, max_len))


def _render_active_pill(active_subagents: list[dict[str, Any]], narrow: bool) -> str:
    items = [a for a in active_subagents if isinstance(a, dict)]
    if not items:
        return ""
    primary = items[0]
    n = len(items)
    prefix = ">" if n == 1 else f">{n}"
    model = _active_field(primary.get("model_id") or primary.get("model") or primary.get("worker_id"), ACTIVE_MODEL_MAX)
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


def collect_active_subagents(state_dir: Path) -> list[dict[str, Any]]:
    """Return currently active broker attempts (oldest first) for the tmux pill.

    Opens ``state_dir / "state.db"`` strictly read-only and never raises: a
    missing, locked or malformed database yields ``[]``. Every string field is
    terminal-sanitized and tmux-escaped (``#`` -> ``##``).
    """
    try:
        state_dir = Path(state_dir).expanduser()
        db_path = state_dir / "state.db"
        if not db_path.is_file():
            return []
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        sql = (
            "SELECT a.attempt_id AS attempt_id, a.task_id AS task_id, a.turn_id AS turn_id, "
            "a.status AS status, a.worker_id AS worker_id, a.model_id AS model_id, "
            "a.started_at AS started_at, t.role AS role, tu.prompt AS prompt "
            "FROM attempts a "
            "LEFT JOIN tasks t ON t.task_id = a.task_id "
            "LEFT JOIN turns tu ON tu.task_id = a.task_id AND tu.turn_id = a.turn_id "
            f"WHERE a.status IN ({placeholders}) "
            "ORDER BY a.started_at ASC, a.attempt_id ASC "
            "LIMIT ?"
        )
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=1000;")
            rows = conn.execute(sql, (*ACTIVE_STATUSES, ACTIVE_QUERY_LIMIT)).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError):
        return []

    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            task_id = str(row["task_id"] or "")
            attempt_id = str(row["attempt_id"] or "")
            turn_id = row["turn_id"]
            log_path = _find_attempt_log(state_dir, task_id, turn_id, attempt_id)
            progress = extract_latest_progress(log_path) if log_path is not None else None
            prompt = row["prompt"]
            title = derive_task_title(prompt if isinstance(prompt, str) else None, max_len=24)
            out.append(
                {
                    "task_id": escape_tmux(_clean_text(task_id)),
                    "turn_id": turn_id if isinstance(turn_id, int) else None,
                    "attempt_id": escape_tmux(_clean_text(attempt_id)),
                    "role": escape_tmux(_clean_text(row["role"])) or "-",
                    "worker_id": escape_tmux(_clean_text(row["worker_id"])) or "-",
                    "model_id": escape_tmux(_clean_text(row["model_id"])) or "-",
                    "status": escape_tmux(_clean_text(row["status"])),
                    "started_at": _to_float(row["started_at"]),
                    "title": escape_tmux(_clip(_clean_text(title), 24)),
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

    pills: list[str] = []
    for e in entries:
        d, b = e["driver"], e["bucket"]
        if narrow and d == "agy" and b == "3p" and e["account"] in agy_gemini_accounts:
            continue  # folded into the AGY gemini pill below
        _, _, filled_bg, empty_bg, label_fg = _palette(d, b)
        body = _fmt_windows(e["windows"], now)
        stale = e["stale"]
        if narrow and d == "agy" and b == "gemini" and e["account"] in agy_3p:
            e3 = agy_3p[e["account"]]
            body += _fmt_3p_inline(e3["windows"], now)
            stale = stale or e3["stale"]
        ratio = _remaining_ratio(e["windows"], now)
        pills.append(_pill(filled_bg, empty_bg, label_fg, _label(d, b, suffix(e), narrow), stale, body, ratio))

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


def write_tmux_cache_files(cache_dir: Path, wide: str, narrow: str, *, has_active: bool = False) -> tuple[Path, Path]:
    """Atomically write ``rendered_wide.txt`` / ``rendered_narrow.txt`` in ``cache_dir``.

    Also creates (``has_active=True``) or removes the empty ``has_active`` marker
    so ``scripts/tmux-ai-usage`` can switch to the fast re-render cadence in bash.
    """
    cache_dir = Path(cache_dir).expanduser()
    cache_dir.mkdir(parents=True, exist_ok=True)
    wide_path = cache_dir / "rendered_wide.txt"
    narrow_path = cache_dir / "rendered_narrow.txt"
    _atomic_write_text(wide_path, wide + "\n")
    _atomic_write_text(narrow_path, narrow + "\n")
    marker = cache_dir / "has_active"
    if has_active:
        marker.touch(mode=0o644, exist_ok=True)
    else:
        try:
            marker.unlink()
        except FileNotFoundError:
            pass
    return wide_path, narrow_path
