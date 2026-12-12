"""Read-only incremental scanner for local *main-chat* token usage (plan §2.4).

Sources (all opened read-only):

- ``mcode``  : ``~/.minimax/v2/sqlite/runtime-state.sqlite`` → ``local_runtime_token_usage``
- ``claude`` : ``~/.claude/projects/**/*.jsonl``
- ``codex``  : ``~/.codex/sessions/**/*.jsonl``
- ``agy``    : ``~/.gemini/antigravity-cli/**`` (probe only; no per-event usage → ``field_missing``)

Hard rules:

- Writes ONLY ``main_chat_usage_hourly`` / ``main_chat_scan_state`` / ``main_chat_seen_ids`` and only
  through ``BrokerDB.immediate()``; never touches ``tasks`` / ``attempts``; no new locks.
- Broker-owned sessions are excluded via the three-way union ``S`` (``tasks.session_id`` ∪
  ``turns.summary_json.session_id`` ∪ session ids from the head of ``{state_dir}/logs/*.log``).
- mcode cursor never passes ``inflight_min_ts - 60`` of a starting/running minimax attempt.
- File sources advance ``(inode, byte_offset)`` only up to the last complete ``\\n``; global
  ``main_chat_seen_ids`` makes re-reads (cursor loss, inode change, ``--resume`` copies) idempotent.
- Claude: one ``scope_key`` per event (``claude-fable-*`` → ``claude:fable``, else ``claude:default``).
- Codex: only per-event ``info.last_token_usage``; ``total_token_usage`` and the duplicate
  ``token_usage_record`` carrier are never read.
- Privacy: only numeric token fields, ids, timestamps and model names are extracted; bodies,
  prompts, paths-in-content and credentials are dropped at parse time and never logged or stored.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import time
from typing import Any, BinaryIO, Iterable, Iterator

from agent_broker.db import BrokerDB

log = logging.getLogger(__name__)

SOURCES: tuple[str, ...] = ("mcode", "claude", "codex", "agy")
ORIGIN_MAIN = "main_chat"
ORIGIN_SUBAGENT = "native_subagent"
MCODE_SAFETY_MARGIN_S = 60.0
MCODE_SUBAGENT_NAMES = frozenset({"explore", "worker"})
CODEX_HASH_BYTES = 512
_HOUR = 3600
_LOG_HEAD_BYTES = 64 * 1024
_LOG_HEAD_LINES = 200
_INIT_SESSION_KEYS = ("session_id", "sessionId", "thread_id", "conversation_id")
_SEEN_CHUNK = 400
_AGY_PROBE_MAX_FILES = 200
_TOKEN_KEYS = frozenset(
    {
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "cached_input_tokens",
        "inputTokens",
        "outputTokens",
    }
)


def _default_paths() -> dict[str, Path]:
    home = Path.home()
    return {
        "mcode": home / ".minimax" / "v2" / "sqlite" / "runtime-state.sqlite",
        "claude": home / ".claude" / "projects",
        "codex": home / ".codex" / "sessions",
        "agy": home / ".gemini" / "antigravity-cli",
    }


# ---------------------------------------------------------------------------
# result types
# ---------------------------------------------------------------------------


@dataclass
class SourceScanStats:
    source: str
    status: str = "ok"  # ok | missing | field_missing | detected_unsupported | error
    events_ingested: int = 0
    events_excluded_broker: int = 0
    events_duplicate: int = 0
    native_subagent_events: int = 0
    events_skipped: int = 0  # malformed / no id / no timestamp
    files_scanned: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass
class MainChatScanResult:
    scanned_at: float
    broker_session_count: int
    sources: dict[str, SourceScanStats]


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _num(v: Any) -> int:
    if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
        return 0
    return int(v) if v > 0 else 0


def _has_tokens(*vals: Any) -> bool:
    return any(v is not None and not isinstance(v, bool) and isinstance(v, (int, float)) for v in vals)


def _str_id(v: Any) -> str | None:
    return v if isinstance(v, str) and v.strip() else None


def _parse_iso(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v) / 1000.0 if v > 1e11 else float(v)
    if not isinstance(v, str) or not v:
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def _bucket(ts: float) -> int:
    return int(ts // _HOUR) * _HOUR


class _Agg:
    """In-memory hourly aggregate keyed by the table primary key (numbers only)."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.rows: dict[tuple[int, str, str, str], list[Any]] = {}

    def add(
        self,
        ts: float,
        scope_key: str,
        model: str,
        origin: str,
        inp: int,
        cr: int,
        cw: int,
        out: int,
        reasoning: int = 0,
        cost: float | None = None,
    ) -> None:
        key = (_bucket(ts), scope_key, model, origin)
        r = self.rows.get(key)
        if r is None:
            r = self.rows[key] = [0, 0, 0, 0, 0, None, 0]
        r[0] += inp
        r[1] += cr
        r[2] += cw
        r[3] += out
        r[4] += reasoning
        if cost is not None:
            r[5] = (r[5] or 0.0) + float(cost)
        r[6] += 1

    def flush(self, conn: sqlite3.Connection) -> None:
        for (hour, scope_key, model, origin), r in self.rows.items():
            conn.execute(
                "INSERT INTO main_chat_usage_hourly(hour_bucket, source, scope_key, model, origin, input_tokens, "
                "cache_read_tokens, cache_write_tokens, output_tokens, reasoning_tokens, cost_usd, events) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(hour_bucket, source, scope_key, model, origin) DO UPDATE SET "
                "input_tokens = input_tokens + excluded.input_tokens, "
                "cache_read_tokens = cache_read_tokens + excluded.cache_read_tokens, "
                "cache_write_tokens = cache_write_tokens + excluded.cache_write_tokens, "
                "output_tokens = output_tokens + excluded.output_tokens, "
                "reasoning_tokens = reasoning_tokens + excluded.reasoning_tokens, "
                "cost_usd = CASE WHEN cost_usd IS NULL AND excluded.cost_usd IS NULL THEN NULL "
                "ELSE COALESCE(cost_usd, 0) + COALESCE(excluded.cost_usd, 0) END, "
                "events = events + excluded.events",
                (hour, self.source, scope_key, model, origin, r[0], r[1], r[2], r[3], r[4], r[5], r[6]),
            )
        self.rows.clear()


def _load_cursor(db: BrokerDB, source: str) -> dict[str, Any]:
    with db.readonly() as conn:
        row = conn.execute("SELECT cursor FROM main_chat_scan_state WHERE source=?", (source,)).fetchone()
    if not row or not row["cursor"]:
        return {}
    try:
        cur = json.loads(row["cursor"])
    except ValueError:
        return {}
    return cur if isinstance(cur, dict) else {}


def _save_state(
    conn: sqlite3.Connection, source: str, cursor: dict[str, Any] | None, now: float, error: str | None
) -> None:
    conn.execute(
        "INSERT INTO main_chat_scan_state(source, cursor, last_scan_at, last_error) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(source) DO UPDATE SET cursor = COALESCE(excluded.cursor, cursor), "
        "last_scan_at = excluded.last_scan_at, last_error = excluded.last_error",
        (source, json.dumps(cursor, sort_keys=True) if cursor is not None else None, now, error),
    )


def _filter_unseen(conn: sqlite3.Connection, source: str, ids: list[str]) -> set[str]:
    seen: set[str] = set()
    for i in range(0, len(ids), _SEEN_CHUNK):
        chunk = ids[i : i + _SEEN_CHUNK]
        q = "SELECT dedup_id FROM main_chat_seen_ids WHERE source=? AND dedup_id IN (%s)" % ",".join("?" * len(chunk))
        seen.update(r[0] for r in conn.execute(q, (source, *chunk)))
    return set(ids) - seen


def _mark_seen(conn: sqlite3.Connection, source: str, ids: Iterable[str], now: float) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO main_chat_seen_ids(source, dedup_id, seen_at) VALUES (?, ?, ?)",
        [(source, i, now) for i in ids],
    )


def _iter_complete_lines(fh: BinaryIO) -> Iterator[bytes]:
    """Yield only newline-terminated lines; a trailing partial line is left for the next scan."""
    for raw in fh:
        if not raw.endswith(b"\n"):
            return
        yield raw


def _loads(raw: bytes) -> dict[str, Any] | None:
    s = raw.strip()
    if not s.startswith(b"{"):
        return None
    try:
        ev = json.loads(s)
    except (ValueError, RecursionError):
        return None
    return ev if isinstance(ev, dict) else None


def _file_start_offset(entry: Any, st_ino: int, st_size: int) -> int:
    if not isinstance(entry, dict):
        return 0
    off = entry.get("offset")
    if entry.get("inode") != st_ino or not isinstance(off, int) or off < 0 or off > st_size:
        return 0
    return off


# ---------------------------------------------------------------------------
# broker session set S
# ---------------------------------------------------------------------------


def _log_head_session_ids(path: Path) -> set[str]:
    """Session ids from the leading (init) events of a broker stdout log; whitelisted keys only."""
    out: set[str] = set()
    budget = _LOG_HEAD_BYTES
    try:
        with open(path, "rb") as fh:
            for n, raw in enumerate(fh):
                if n >= _LOG_HEAD_LINES or budget <= 0:
                    break
                budget -= len(raw)
                if budget < 0 and not raw.endswith(b"\n"):
                    break
                ev = _loads(raw)
                if ev is None:
                    continue
                for k in _INIT_SESSION_KEYS:
                    sid = _str_id(ev.get(k))
                    if sid:
                        out.add(sid)
                res = ev.get("result")
                if isinstance(res, dict):
                    for k in ("sessionId", "session_id", "conversation_id"):
                        sid = _str_id(res.get(k))
                        if sid:
                            out.add(sid)
                if out:
                    break
    except OSError:
        return set()
    return out


def collect_broker_session_ids(db: BrokerDB, state_dir: Path | None) -> set[str]:
    """Three-way union: tasks.session_id ∪ turns.summary_json.session_id ∪ log-init session ids."""
    s: set[str] = set()
    with db.readonly() as conn:
        for (sid,) in conn.execute("SELECT session_id FROM tasks WHERE session_id IS NOT NULL AND session_id != ''"):
            if isinstance(sid, str):
                s.add(sid)
        # json_extract keeps summary bodies inside SQLite: only the id crosses into Python.
        for (sid,) in conn.execute(
            "SELECT json_extract(summary_json, '$.session_id') FROM turns "
            "WHERE summary_json IS NOT NULL AND json_valid(summary_json)"
        ):
            if isinstance(sid, str) and sid.strip():
                s.add(sid)
    if state_dir is not None:
        logs_dir = Path(state_dir) / "logs"
        if logs_dir.is_dir():
            for p in sorted(logs_dir.glob("*.log")):
                if p.name.endswith(".err.log"):
                    continue
                s.update(_log_head_session_ids(p))
    return s


# ---------------------------------------------------------------------------
# mcode
# ---------------------------------------------------------------------------


def _mcode_ts(v: Any) -> float | None:
    if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) / 1000.0 if v > 1e11 else float(v)


def _scan_mcode(db: BrokerDB, path: Path, S: set[str], now: float, stats: SourceScanStats) -> None:
    if not path.is_file():
        stats.status = "missing"
        with db.immediate() as conn:
            _save_state(conn, "mcode", None, now, "source_missing")
        return
    cursor = _load_cursor(db, "mcode")
    last_id = cursor.get("last_id") if isinstance(cursor.get("last_id"), int) else 0
    with db.readonly() as conn:
        row = conn.execute(
            "SELECT MIN(started_at) FROM attempts WHERE status IN ('starting','running') AND driver='minimax'"
        ).fetchone()
    inflight_min_ts = row[0] if row else None
    limit_ts = float(inflight_min_ts) - MCODE_SAFETY_MARGIN_S if inflight_min_ts is not None else None

    agg = _Agg("mcode")
    new_last = last_id
    src = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
    try:
        cur = src.execute(
            "SELECT id, session_id, agent_name, model, ts, input_tokens, output_tokens, reasoning_tokens, "
            "cache_read_tokens, cache_write_tokens, cost_usd FROM local_runtime_token_usage WHERE id > ? ORDER BY id",
            (last_id,),
        )
        for rid, sid, agent, model, ts, inp, out, reason, cr, cw, cost in cur:
            ts_s = _mcode_ts(ts)
            if limit_ts is not None and (ts_s is None or ts_s >= limit_ts):
                break  # in-flight safety watermark: never settle rows a running broker task may own
            new_last = int(rid)
            if isinstance(sid, str) and sid in S:
                stats.events_excluded_broker += 1
                continue
            if ts_s is None:
                stats.events_skipped += 1
                continue
            origin = ORIGIN_SUBAGENT if agent in MCODE_SUBAGENT_NAMES else ORIGIN_MAIN
            if origin == ORIGIN_SUBAGENT:
                stats.native_subagent_events += 1
            c = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
            agg.add(
                ts_s,
                "minimax:default",
                model if isinstance(model, str) and model else "unknown",
                origin,
                _num(inp),
                _num(cr),
                _num(cw),
                _num(out),
                _num(reason),
                c,
            )
            stats.events_ingested += 1
    finally:
        src.close()
    with db.immediate() as conn:
        agg.flush(conn)
        _save_state(conn, "mcode", {"last_id": new_last}, now, None)


# ---------------------------------------------------------------------------
# file sources (claude / codex)
# ---------------------------------------------------------------------------


def _iter_pending_files(root: Path, files_cur: dict[str, Any], max_files: int | None) -> Iterator[tuple[Path, Any, int]]:
    """Yield ``(path, stat, start_offset)`` for files with unread bytes (bounded by ``max_files``)."""
    taken = 0
    for p in sorted(root.rglob("*.jsonl")):
        if max_files is not None and taken >= max_files:
            return
        try:
            st = p.stat()
        except OSError:
            continue
        if not p.is_file():
            continue
        start = _file_start_offset(files_cur.get(str(p)), st.st_ino, st.st_size)
        if st.st_size <= start:
            continue
        taken += 1
        yield p, st, start


def _claude_scope(model: str) -> str:
    return "claude:fable" if model.startswith("claude-fable") else "claude:default"


def _claude_event(ev: dict[str, Any]) -> tuple[str | None, str | None, bool, str, float | None, tuple[int, ...]] | None:
    if ev.get("type") != "assistant":
        return None
    msg = ev.get("message")
    if not isinstance(msg, dict):
        return None
    u = msg.get("usage")
    if not isinstance(u, dict):
        return None
    vals = (
        u.get("input_tokens"),
        u.get("cache_read_input_tokens"),
        u.get("cache_creation_input_tokens"),
        u.get("output_tokens"),
    )
    if not _has_tokens(*vals):
        return None
    dedup = _str_id(msg.get("id")) or _str_id(ev.get("requestId"))
    sid = _str_id(ev.get("sessionId")) or _str_id(ev.get("session_id"))
    model = msg.get("model") if isinstance(msg.get("model"), str) and msg.get("model") else "unknown"
    return dedup, sid, ev.get("isSidechain") is True, model, _parse_iso(ev.get("timestamp")), tuple(_num(v) for v in vals)


def _scan_claude(
    db: BrokerDB, root: Path, S: set[str], now: float, stats: SourceScanStats, max_files: int | None
) -> None:
    if not root.is_dir():
        stats.status = "missing"
        with db.immediate() as conn:
            _save_state(conn, "claude", None, now, "source_missing")
        return
    cursor = _load_cursor(db, "claude")
    files_cur: dict[str, Any] = cursor.get("files") if isinstance(cursor.get("files"), dict) else {}
    for p, st, start in _iter_pending_files(root, files_cur, max_files):
        stats.files_scanned += 1
        offset = start
        batch: dict[str, tuple[str | None, bool, str, float, tuple[int, ...]]] = {}
        excluded = 0
        try:
            with open(p, "rb") as fh:
                fh.seek(start)
                for raw in _iter_complete_lines(fh):
                    offset += len(raw)
                    if b'"usage"' not in raw:
                        continue
                    ev = _loads(raw)
                    parsed = _claude_event(ev) if ev is not None else None
                    del ev
                    if parsed is None:
                        continue
                    dedup, sid, side, model, ts, toks = parsed
                    if sid is not None and sid in S:
                        excluded += 1
                        continue
                    if dedup is None or ts is None:
                        stats.events_skipped += 1
                        continue
                    batch.pop(dedup, None)
                    batch[dedup] = (sid, side, model, ts, toks)  # streaming re-sends: last occurrence wins
        except OSError as exc:
            stats.warnings.append(f"file_unreadable:{type(exc).__name__}")
            continue
        stats.events_excluded_broker += excluded
        agg = _Agg("claude")
        with db.immediate() as conn:
            fresh = _filter_unseen(conn, "claude", list(batch))
            stats.events_duplicate += len(batch) - len(fresh)
            for dedup, (_sid, side, model, ts, toks) in batch.items():
                if dedup not in fresh:
                    continue
                origin = ORIGIN_SUBAGENT if side else ORIGIN_MAIN
                if side:
                    stats.native_subagent_events += 1
                agg.add(ts, _claude_scope(model), model, origin, *toks)
                stats.events_ingested += 1
            _mark_seen(conn, "claude", [d for d in batch if d in fresh], now)
            agg.flush(conn)
            files_cur[str(p)] = {"inode": st.st_ino, "offset": offset}
            _save_state(conn, "claude", {"files": files_cur}, now, None)
    with db.immediate() as conn:
        _save_state(conn, "claude", {"files": files_cur}, now, None)


def _codex_prefix(path: Path) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read(CODEX_HASH_BYTES)).hexdigest()[:16]


def _scan_codex(
    db: BrokerDB, root: Path, S: set[str], now: float, stats: SourceScanStats, max_files: int | None
) -> None:
    if not root.is_dir():
        stats.status = "missing"
        with db.immediate() as conn:
            _save_state(conn, "codex", None, now, "source_missing")
        return
    cursor = _load_cursor(db, "codex")
    files_cur: dict[str, Any] = cursor.get("files") if isinstance(cursor.get("files"), dict) else {}
    for p, st, start in _iter_pending_files(root, files_cur, max_files):
        stats.files_scanned += 1
        prev = files_cur.get(str(p)) if start > 0 else None
        sid: str | None = _str_id(prev.get("sid")) if isinstance(prev, dict) else None
        model: str | None = _str_id(prev.get("model")) if isinstance(prev, dict) else None
        line_no = prev.get("line", 0) if isinstance(prev, dict) and isinstance(prev.get("line"), int) else 0
        offset = start
        # (dedup_id, ts, sid_at_event, model_at_event, (inp, cr, cw, out, reasoning))
        events: list[tuple[str, float, str | None, str | None, tuple[int, ...]]] = []
        try:
            prefix = _codex_prefix(p)
            with open(p, "rb") as fh:
                fh.seek(start)
                for raw in _iter_complete_lines(fh):
                    offset += len(raw)
                    ordinal_fallback = line_no
                    line_no += 1
                    if b'"token_count"' not in raw and b'"session_meta"' not in raw and b'"turn_context"' not in raw:
                        continue
                    ev = _loads(raw)
                    if ev is None:
                        continue
                    etype = ev.get("type")
                    payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                    if etype == "session_meta":
                        sid = sid or _str_id(payload.get("id"))
                    elif etype == "turn_context":
                        model = _str_id(payload.get("model")) or model
                    elif etype == "event_msg" and payload.get("type") == "token_count":
                        info = payload.get("info")
                        last = info.get("last_token_usage") if isinstance(info, dict) else None
                        if not isinstance(last, dict):
                            continue
                        raw_in = last.get("input_tokens")
                        cached = last.get("cached_input_tokens")
                        cw = last.get("cache_write_input_tokens")
                        out = last.get("output_tokens")
                        if not _has_tokens(raw_in, cached, out):
                            continue
                        ts_raw = ev.get("timestamp")
                        ts = _parse_iso(ts_raw)
                        if ts is None:
                            stats.events_skipped += 1
                            continue
                        ordinal = ev.get("ordinal")
                        if not isinstance(ordinal, int) or isinstance(ordinal, bool):
                            ordinal = ordinal_fallback
                        dedup = f"{prefix}:{ts_raw}:{ordinal}"
                        uncached = max(0, _num(raw_in) - _num(cached) - _num(cw))
                        events.append(
                            (dedup, ts, sid, model, (uncached, _num(cached), _num(cw), _num(out),
                                                     _num(last.get("reasoning_output_tokens"))))
                        )
                    del ev, payload
        except OSError as exc:
            stats.warnings.append(f"file_unreadable:{type(exc).__name__}")
            continue
        agg = _Agg("codex")
        with db.immediate() as conn:
            kept = [e for e in events if not (e[2] is not None and e[2] in S)]
            stats.events_excluded_broker += len(events) - len(kept)
            uniq: dict[str, tuple[str, float, str | None, str | None, tuple[int, ...]]] = {e[0]: e for e in kept}
            fresh = _filter_unseen(conn, "codex", list(uniq))
            stats.events_duplicate += len(uniq) - len(fresh)
            for dedup, (_d, ts, _sid, mdl, toks) in uniq.items():
                if dedup not in fresh:
                    continue
                agg.add(ts, "codex:default", mdl or "unknown", ORIGIN_MAIN, *toks)
                stats.events_ingested += 1
            _mark_seen(conn, "codex", [d for d in uniq if d in fresh], now)
            agg.flush(conn)
            files_cur[str(p)] = {"inode": st.st_ino, "offset": offset, "line": line_no, "sid": sid, "model": model}
            _save_state(conn, "codex", {"files": files_cur}, now, None)
    with db.immediate() as conn:
        _save_state(conn, "codex", {"files": files_cur}, now, None)


# ---------------------------------------------------------------------------
# agy (probe only)
# ---------------------------------------------------------------------------


def _probe_agy(root: Path, stats: SourceScanStats) -> None:
    """Look for any per-event usage carrier; never writes, never logs content."""
    if not root.is_dir():
        stats.status = "field_missing"
        stats.warnings.append("agy_dir_missing")
        return
    checked = 0
    for p in sorted(root.rglob("*")):
        if p.suffix not in (".jsonl", ".json") or not p.is_file():
            continue
        checked += 1
        if checked > _AGY_PROBE_MAX_FILES:
            break
        try:
            with open(p, "rb") as fh:
                head = fh.read(_LOG_HEAD_BYTES)
        except OSError:
            continue
        if b'"usage"' not in head:
            continue
        for raw in head.splitlines():
            ev = _loads(raw)
            u = ev.get("usage") if ev is not None else None
            if isinstance(u, dict) and set(u) & _TOKEN_KEYS:
                stats.status = "detected_unsupported"
                stats.warnings.append("agy_usage_detected_schema_unconfirmed")
                return
    stats.status = "field_missing"
    stats.warnings.append("agy_per_event_usage_not_found")


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------


def scan_main_chat(
    db: BrokerDB,
    *,
    sources: tuple[str, ...] = SOURCES,
    now: float | None = None,
    state_dir: Path | None = None,
    mcode_db_path: Path | None = None,
    claude_dir: Path | None = None,
    codex_dir: Path | None = None,
    agy_dir: Path | None = None,
    max_files: int | None = None,
) -> MainChatScanResult:
    """Incrementally ingest local main-chat usage into ``main_chat_usage_hourly`` (idempotent)."""
    unknown = [s for s in sources if s not in SOURCES]
    if unknown:
        raise ValueError(f"unknown main-chat source(s): {unknown}; allowed: {list(SOURCES)}")
    if max_files is not None and max_files < 1:
        raise ValueError("max_files must be >= 1")
    ts_now = float(now) if now is not None else time.time()
    defaults = _default_paths()
    sdir = Path(state_dir) if state_dir is not None else db.db_path.parent
    S = collect_broker_session_ids(db, sdir)

    result = MainChatScanResult(scanned_at=ts_now, broker_session_count=len(S), sources={})
    for source in dict.fromkeys(sources):
        stats = SourceScanStats(source=source)
        result.sources[source] = stats
        try:
            if source == "mcode":
                _scan_mcode(db, Path(mcode_db_path or defaults["mcode"]), S, ts_now, stats)
            elif source == "claude":
                _scan_claude(db, Path(claude_dir or defaults["claude"]), S, ts_now, stats, max_files)
            elif source == "codex":
                _scan_codex(db, Path(codex_dir or defaults["codex"]), S, ts_now, stats, max_files)
            else:
                _probe_agy(Path(agy_dir or defaults["agy"]), stats)
        except Exception as exc:  # one broken source must not abort the others
            stats.status = "error"
            err = f"error:{type(exc).__name__}"
            stats.warnings.append(err)
            log.warning("main-chat scan source=%s failed: %s", source, type(exc).__name__)
            if source != "agy":
                try:
                    with db.immediate() as conn:
                        _save_state(conn, source, None, ts_now, err)
                except Exception:
                    pass
        log.info(
            "main-chat scan source=%s status=%s ingested=%d excluded_broker=%d duplicate=%d files=%d",
            source,
            stats.status,
            stats.events_ingested,
            stats.events_excluded_broker,
            stats.events_duplicate,
            stats.files_scanned,
        )
    return result
