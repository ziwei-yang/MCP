"""Full-log streaming token usage scanner + one-shot ``usage_backfill`` logic (plan §2.3).

Design rules (see ``wip/usage_analytics_dashboard/plan.md`` §2.3):

- Stream the WHOLE stdout log line by line; never use ``runner._read_log_bounded`` (it drops the
  middle of oversized logs, which is exactly where usage events live).
- Only numeric token fields are read from a fixed key whitelist; message/prompt/result bodies are
  discarded at parse time and never enter any returned structure.
- No usage at all -> ``None`` (callers write ``token_status='unknown'``), NEVER zero-filled values.
- Any ``OSError`` / decode problem is swallowed and yields ``None`` so attempt finalisation is never
  affected.
- Normalisation always goes through ``usage_report.extract_attempt_tokens`` so codex cached input is
  not double counted.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from agent_broker.usage_report import extract_attempt_tokens

# token_status / token_source vocabulary (plan §2.2)
TOKEN_STATUS_RECORDED = "recorded"
TOKEN_STATUS_BACKFILLED = "backfilled"
TOKEN_STATUS_UNKNOWN = "unknown"
TOKEN_SOURCE_PARSE = "parse"
TOKEN_SOURCE_LOG_AGGREGATE = "log_aggregate"
TOKEN_SOURCE_LOG_MESSAGES = "log_messages"
TOKEN_SOURCE_LOG_STEPS = "log_steps"
TOKEN_SOURCE_LOG_MISSING = "log_missing"

# Relative difference above which deduped per-message sums vs ``result.usage`` are flagged.
USAGE_MISMATCH_RATIO = 0.20

# Privacy whitelist: the only usage keys ever copied out of a log event.
_USAGE_KEYS = frozenset(
    {
        # claude / agy / codex snake_case
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "cache_read_tokens",
        "cached_input_tokens",
        # mcode camelCase
        "inputTokens",
        "outputTokens",
        "cacheReadTokens",
        "cacheWriteTokens",
        "cachedInputTokens",
        "cacheCreationInputTokens",
    }
)

Tokens4 = tuple[int | None, int | None, int | None, int | None]


@dataclass(frozen=True)
class LogUsage:
    input_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    output_tokens: int | None
    source: str | None  # log_aggregate | log_messages | log_steps
    events: int  # number of usage records that contributed
    partial: bool = False  # True = failure-path partial consumption
    usage_mismatch: bool = False  # claude: deduped per-message sum differs from result.usage by > 20%

    def as_tuple(self) -> Tokens4:
        return (self.input_tokens, self.cache_read_tokens, self.cache_write_tokens, self.output_tokens)


def _num(v: Any) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        iv = int(v)
        return iv if iv >= 0 else None
    return None


def _safe_usage(u: Any) -> dict[str, int]:
    """Copy only whitelisted numeric token keys (drops every body/text field)."""
    if not isinstance(u, dict):
        return {}
    out: dict[str, int] = {}
    for k in _USAGE_KEYS:
        if k in u:
            n = _num(u.get(k))
            if n is not None:
                out[k] = n
    return out


def _iter_events(path: Path) -> Iterator[dict[str, Any]]:
    """Stream JSON object lines from the whole file (no size cap, no head/tail truncation)."""
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if not s.startswith("{"):
                continue
            try:
                ev = json.loads(s)
            except (ValueError, RecursionError):
                continue
            if isinstance(ev, dict):
                yield ev


def _sum_usages(usages: list[dict[str, int]]) -> dict[str, int]:
    total: dict[str, int] = {}
    for u in usages:
        for k, v in u.items():
            total[k] = total.get(k, 0) + v
    return total


def _normalise(driver: str, raw: dict[str, int]) -> Tokens4:
    return extract_attempt_tokens(driver, {}, raw)


def _total(t: Tokens4) -> int:
    return sum(x or 0 for x in t)


def _build(t: Tokens4, source: str, events: int, partial: bool, mismatch: bool = False) -> LogUsage | None:
    if all(x is None for x in t):
        return None
    return LogUsage(t[0], t[1], t[2], t[3], source, events, partial, mismatch)


def _scan_claude(events: Iterator[dict[str, Any]], partial: bool) -> LogUsage | None:
    per_msg: dict[str, dict[str, int]] = {}
    ordinal = 0
    result_usage: dict[str, int] | None = None
    for ev in events:
        et = ev.get("type")
        if et == "assistant":
            msg = ev.get("message")
            if not isinstance(msg, dict):
                continue
            u = _safe_usage(msg.get("usage"))
            if not u:
                continue
            key = msg.get("id") or ev.get("request_id") or ev.get("requestId") or ev.get("uuid")
            if not isinstance(key, str) or not key:
                ordinal += 1
                key = f"#ordinal:{ordinal}"
            # Same id re-sent while streaming -> keep the LAST occurrence (dict preserves first position).
            per_msg[key] = u
        elif et == "result":
            u = _safe_usage(ev.get("usage"))
            if u:
                result_usage = u
    msg_tokens = _normalise("claude", _sum_usages(list(per_msg.values()))) if per_msg else (None, None, None, None)
    if result_usage is not None:
        agg = _normalise("claude", result_usage)
        mismatch = False
        if per_msg:
            a_tot, m_tot = _total(agg), _total(msg_tokens)
            denom = max(a_tot, m_tot, 1)
            mismatch = abs(a_tot - m_tot) / denom > USAGE_MISMATCH_RATIO
        built = _build(agg, TOKEN_SOURCE_LOG_AGGREGATE, max(1, len(per_msg)), partial, mismatch)
        if built is not None:
            return built
    if per_msg:
        return _build(msg_tokens, TOKEN_SOURCE_LOG_MESSAGES, len(per_msg), partial)
    return None


def _scan_minimax(path: Path, partial: bool) -> LogUsage | None:
    exec_usage: dict[str, int] | None = None
    turn_usage: dict[str, int] | None = None
    mcode_format = False
    for ev in _iter_events(path):
        et = ev.get("type")
        if isinstance(et, str) and (et.startswith("exec.") or et.startswith("session.") or et.startswith("turn.")):
            mcode_format = True
        if et == "exec.completed":
            res = ev.get("result")
            u = _safe_usage(res.get("usage")) if isinstance(res, dict) else {}
            if u:
                exec_usage = u
        elif et == "turn.completed":
            u = _safe_usage(ev.get("usage"))
            if u:
                turn_usage = u
    # Both are aggregates of the same run: prefer exec.completed, NEVER add them together.
    chosen = exec_usage if exec_usage is not None else turn_usage
    if chosen is not None:
        return _build(_normalise("minimax", chosen), TOKEN_SOURCE_LOG_AGGREGATE, 1, partial)
    if mcode_format:
        return None
    # MiniMax through the claude CLI harness emits claude stream-json.
    return _scan_claude(_iter_events(path), partial)


def _scan_codex(events: Iterator[dict[str, Any]], partial: bool) -> LogUsage | None:
    usage: dict[str, int] | None = None
    for ev in events:
        if ev.get("type") == "turn.completed":
            u = _safe_usage(ev.get("usage"))
            if u:
                usage = u
    if usage is None:
        return None
    return _build(_normalise("codex", usage), TOKEN_SOURCE_LOG_AGGREGATE, 1, partial)


def _scan_agy(events: Iterator[dict[str, Any]], partial: bool, prior: Tokens4 | None) -> LogUsage | None:
    steps: dict[int, dict[str, int]] = {}
    result_usage: dict[str, int] | None = None
    for ev in events:
        name = ev.get("event")
        if name == "step_update":
            su = ev.get("step_update")
            if not isinstance(su, dict):
                continue
            u = _safe_usage(su.get("usage"))
            idx = _num(su.get("step_index"))
            if u and idx is not None:
                steps[idx] = u  # same step re-emitted -> last wins
        elif name == "result":
            res = ev.get("result")
            u = _safe_usage(res.get("usage")) if isinstance(res, dict) else {}
            if u:
                result_usage = u
    if result_usage is not None:
        # result.usage is the SESSION cumulative -> cross-turn diff against prior landed rounds.
        cum = _normalise("agy", result_usage)
        if prior is not None and not all(x is None for x in cum):
            cum = tuple(  # type: ignore[assignment]
                None if c is None else max(0, c - int(p or 0)) for c, p in zip(cum, prior)
            )
        return _build(cum, TOKEN_SOURCE_LOG_AGGREGATE, max(1, len(steps)), partial)
    if steps:
        # step usages are per-call deltas of THIS run only -> no cross-turn subtraction.
        return _build(_normalise("agy", _sum_usages(list(steps.values()))), TOKEN_SOURCE_LOG_STEPS, len(steps), partial)
    return None


def scan_log_usage(
    path: Path,
    driver: str,
    prior_cumulative: Tokens4 | None = None,
    *,
    partial: bool = False,
) -> LogUsage | None:
    """Stream ``path`` fully and extract the attempt's token usage; ``None`` when nothing is found."""
    drv = (driver or "").lower()
    p = Path(path)
    try:
        # Anthropic-compatible drivers all run through the `claude` CLI (stream-json log format).
        if drv in ("claude", "glm", "kimi", "anthropic_compat", "deepseek", "bailian", "volcengine"):
            return _scan_claude(_iter_events(p), partial)
        if drv == "minimax":
            return _scan_minimax(p, partial)
        if drv == "codex":
            return _scan_codex(_iter_events(p), partial)
        if drv == "agy":
            return _scan_agy(_iter_events(p), partial, prior_cumulative)
    except (OSError, UnicodeError, ValueError):
        return None
    return None


def attempt_log_path(state_dir: Path, task_id: str, turn_id: int, attempt_id: str) -> Path:
    """Runner naming convention ``{state_dir}/logs/{task_id}_t{turn_id}_{attempt_id}.log``."""
    return Path(state_dir) / "logs" / f"{task_id}_t{int(turn_id)}_{attempt_id}.log"


def scan_attempt_log(
    state_dir: Path,
    task_id: str,
    turn_id: int,
    attempt_id: str,
    driver: str,
    *,
    prior_cumulative: Tokens4 | None = None,
    partial: bool = False,
) -> LogUsage | None:
    return scan_log_usage(
        attempt_log_path(state_dir, task_id, turn_id, attempt_id),
        driver,
        prior_cumulative,
        partial=partial,
    )


def agy_prior_baseline(conn: sqlite3.Connection, task_id: str, turn_id: int) -> Tokens4 | None:
    """Unified agy cross-turn baseline: token sums of earlier turns of the same task that already landed.

    Includes completed rounds and any round whose tokens were landed as ``recorded`` / ``backfilled``
    (e.g. a timed-out / 429 turn), so a later cumulative ``result.usage`` never double counts them.
    Returns ``None`` for turn 1 (nothing to subtract).
    """
    if int(turn_id) <= 1:
        return None
    row = conn.execute(
        "SELECT COALESCE(SUM(input_tokens), 0), COALESCE(SUM(cache_read_tokens), 0), "
        "COALESCE(SUM(cache_write_tokens), 0), COALESCE(SUM(output_tokens), 0) "
        "FROM attempts WHERE task_id=? AND turn_id < ? "
        "AND (status='completed' OR token_status IN ('recorded', 'backfilled'))",
        (task_id, int(turn_id)),
    ).fetchone()
    if row is None:
        return None
    return (int(row[0] or 0), int(row[1] or 0), int(row[2] or 0), int(row[3] or 0))


def usage_to_columns(usage: LogUsage | None) -> tuple[Tokens4 | None, str, str | None]:
    """Map a log scan result to ``(usage_tokens, token_status, token_source)`` for the CAS writers."""
    if usage is None:
        return None, TOKEN_STATUS_UNKNOWN, None
    return usage.as_tuple(), TOKEN_STATUS_BACKFILLED, usage.source


_ENDED_STATUSES = ("completed", "failed", "cancelled")
_BATCH = 200


def run_usage_backfill(db: Any, state_dir: Path, *, batch_size: int = _BATCH) -> dict[str, int]:
    """One-shot historical normalisation + disk-log backfill (plan §2.3 ``usage-backfill``).

    1. Rows that already carry any token value and ``token_status IS NULL`` -> ``recorded`` / ``parse``.
    2. Every ENDED row with all four token columns NULL and ``token_status IS NULL``: if its stdout log
       still exists on disk (no ``ended_at`` cutoff) scan it -> ``backfilled``; log present but without
       usage -> ``unknown``; log gone -> ``unknown`` / ``log_missing``. Never writes 0.

    Writes go only through ``BrokerDB.immediate()`` in ``executemany`` batches guarded by
    ``token_status IS NULL`` so re-running is a no-op.
    """
    sd = Path(state_dir)
    counts = {"recorded": 0, "backfilled": 0, "unknown": 0, "log_missing": 0}

    with db.immediate() as conn:
        cur = conn.execute(
            "UPDATE attempts SET token_status='recorded', token_source='parse' "
            "WHERE token_status IS NULL AND (input_tokens IS NOT NULL OR output_tokens IS NOT NULL "
            "OR cache_read_tokens IS NOT NULL OR cache_write_tokens IS NOT NULL)"
        )
        counts["recorded"] = int(cur.rowcount or 0)

    placeholders = ",".join("?" for _ in _ENDED_STATUSES)
    with db.readonly() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT attempt_id, task_id, turn_id, driver, log_path FROM attempts "
                "WHERE token_status IS NULL AND input_tokens IS NULL AND output_tokens IS NULL "
                "AND cache_read_tokens IS NULL AND cache_write_tokens IS NULL "
                f"AND status IN ({placeholders}) "
                "ORDER BY task_id ASC, turn_id ASC, started_at ASC, attempt_id ASC",
                _ENDED_STATUSES,
            ).fetchall()
        ]

    updates: list[tuple[Any, ...]] = []

    def _flush() -> None:
        if not updates:
            return
        with db.immediate() as wconn:
            wconn.executemany(
                "UPDATE attempts SET input_tokens=?, cache_read_tokens=?, cache_write_tokens=?, output_tokens=?, "
                "token_status=?, token_source=?, log_path=COALESCE(?, log_path) "
                "WHERE attempt_id=? AND token_status IS NULL",
                updates,
            )
        updates.clear()

    for r in rows:
        tid, turn, aid, drv = str(r["task_id"]), int(r["turn_id"]), str(r["attempt_id"]), str(r["driver"] or "")
        candidates = []
        if r.get("log_path"):
            candidates.append(Path(str(r["log_path"])))
        candidates.append(attempt_log_path(sd, tid, turn, aid))
        log = next((c for c in candidates if c.is_file()), None)
        if log is None:
            updates.append((None, None, None, None, TOKEN_STATUS_UNKNOWN, TOKEN_SOURCE_LOG_MISSING, None, aid))
            counts["log_missing"] += 1
        else:
            prior: Tokens4 | None = None
            if drv.lower() == "agy" and turn > 1:
                _flush()  # make earlier same-run rounds visible to the shared baseline query
                with db.readonly() as rconn:
                    prior = agy_prior_baseline(rconn, tid, turn)
            usage = scan_log_usage(log, drv, prior, partial=True)
            tokens, status, source = usage_to_columns(usage)
            t4 = tokens or (None, None, None, None)
            updates.append((*t4, status, source, str(log), aid))
            counts["backfilled" if usage is not None else "unknown"] += 1
        if len(updates) >= batch_size:
            _flush()
    _flush()
    return counts
