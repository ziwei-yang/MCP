from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import time

from agent_broker import cli
from agent_broker.config import DEFAULT_CONFIG_YAML
from agent_broker.db import BrokerDB
from agent_broker.log_usage import attempt_log_path, run_usage_backfill
from agent_broker.models import AttemptStatus, QuotaSnapshot, WindowUsage
from agent_broker.runner import BrokerService
from agent_broker.usage_report import (
    build_usage_report,
    extract_attempt_tokens,
    format_usage_report,
)


def test_extract_attempt_tokens_across_drivers() -> None:
    # Codex: input_tokens includes cached_input_tokens -> must not double-count!
    assert extract_attempt_tokens(
        "codex",
        {"turn_input_tokens": 1_270_780, "turn_cached_input_tokens": 1_137_408, "turn_output_tokens": 5_961},
    ) == (133_372, 1_137_408, 0, 5_961)

    # MiniMax / mcode camelCase raw_usage fallback & context_stats
    assert extract_attempt_tokens(
        "minimax",
        {"turn_input_tokens": 133_356, "turn_cache_read_tokens": 3_869_056, "turn_output_tokens": 69_105},
    ) == (133_356, 3_869_056, 0, 69_105)
    assert extract_attempt_tokens(
        "minimax",
        {},
        {"inputTokens": 50_000, "cacheReadTokens": 1_400_000, "cacheWriteTokens": 2_000, "outputTokens": 20_000},
    ) == (50_000, 1_400_000, 2_000, 20_000)

    # Claude with cache_write
    assert extract_attempt_tokens(
        "claude",
        {
            "turn_input_tokens": 114,
            "turn_cache_read_tokens": 14_879_715,
            "turn_cache_write_tokens": 42_000,
            "turn_output_tokens": 37_013,
        },
    ) == (114, 14_879_715, 42_000, 37_013)

    # AGY session stats
    assert extract_attempt_tokens(
        "agy",
        {"session_input_tokens": 355_389, "session_cache_read_tokens": 6_019_949, "session_output_tokens": 38_394},
    ) == (355_389, 6_019_949, 0, 38_394)

    # Empty telemetry
    assert extract_attempt_tokens("minimax", {}, {}) == (None, None, None, None)


def test_quota_history_dedup_heartbeat_reset_and_usage_report(tmp_path: Path, capsys) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    state_dir = tmp_path / "state"
    svc = BrokerService(config_path=cfg_path, state_dir=state_dir)
    cfg, _ = svc.load_config()

    # Use a fixed timestamp in 2026-12 so period == "2026-12"
    base_ts = 1_796_800_000.0
    reset_w1 = base_ts + 5 * 86400
    reset_w2 = base_ts + 12 * 86400

    def _commit(ts: float, used_7d: float, resets_7d: float, used_fable: float = 10.0) -> None:
        pseq = svc.db.acquire_probe_lease("claude_acc01", 10.0, now=ts)
        assert pseq is not None
        svc.db.commit_probe_snapshot(
            cfg,
            "claude_acc01",
            "u@example.com:org-1",
            "fp1",
            pseq,
            ts - 1,
            [
                QuotaSnapshot(
                    "",
                    "claude",
                    "default",
                    {"7d": WindowUsage("7d", used_7d, resets_7d), "5h": WindowUsage("5h", 0.0, None, False)},
                    True,
                    pseq,
                    ts - 1,
                    ts,
                ),
                QuotaSnapshot(
                    "",
                    "claude",
                    "fable",
                    {"7d": WindowUsage("7d", used_fable, resets_7d)},
                    True,
                    pseq,
                    ts - 1,
                    ts,
                ),
            ],
            now=ts,
        )

    # 1. Initial sample -> recorded for both default and fable
    _commit(base_ts, 20.0, reset_w1, used_fable=10.0)
    # 2. 10 min later, unchanged % -> skipped!
    _commit(base_ts + 600, 20.0, reset_w1, used_fable=10.0)
    # 3. 20 min later, default increased +5% -> recorded for default only
    _commit(base_ts + 1200, 25.0, reset_w1, used_fable=10.0)
    # 4. 70 min after last fable sample, unchanged -> hourly heartbeat records fable (and default >=1h? 50m < 1h so default skipped)
    _commit(base_ts + 4200, 25.0, reset_w1, used_fable=10.0)
    # 5. Weekly reset: resets_at jumps to next week, used_7d = 3.0% -> burned delta = +3.0% (total +8.0%)
    _commit(base_ts + 10000, 3.0, reset_w2, used_fable=10.0)

    with sqlite3.connect(state_dir / "state.db") as conn:
        def_cnt = conn.execute("SELECT COUNT(*) FROM quota_history WHERE bucket='default'").fetchone()[0]
        fab_cnt = conn.execute("SELECT COUNT(*) FROM quota_history WHERE bucket='fable'").fetchone()[0]
        assert def_cnt == 3  # initial, +5%, weekly reset
        assert fab_cnt == 3  # initial, heartbeat at +4200, reset_w2 at +10000

    # Insert one completed attempt with structured tokens matching claude default scope
    with sqlite3.connect(state_dir / "state.db") as conn:
        scope_id = conn.execute(
            "SELECT quota_scope_id FROM quota_snapshots WHERE driver='claude' AND bucket='default'"
        ).fetchone()[0]
    tid, _ = svc.db.create_task(
        role="implement",
        mode="write",
        prompt="work",
        repo_root="/r",
        workdir="/r/p",
        target_branch="main",
        base_oid="abc",
        now=base_ts,
    )
    with sqlite3.connect(state_dir / "state.db") as conn:
        conn.execute(
            "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, quota_scope_id, "
            "model_id, pool_name, tier_name, config_generation, runner_pid, runner_start_time, lease_expires_at, started_at) "
            "VALUES ('a-tok', ?, 1, 'running', 'claude_acc01', 'claude_acc01', 'claude', ?, "
            "'claude-opus-5-5', 'execution', 'primary', 1, ?, '0', ?, ?)",
            (tid, scope_id, os.getpid(), base_ts + 60, base_ts + 10),
        )
        conn.execute("UPDATE turns SET active_attempt_id='a-tok' WHERE task_id=? AND turn_id=1", (tid,))
        conn.commit()

    won = svc.db.cas_complete_attempt(
        "a-tok",
        status=AttemptStatus.COMPLETED,
        summary={"conclusion": "ok"},
        usage_tokens=(100_000, 7_800_000, 50_000, 50_000),  # total = 8,000,000
        now=base_ts + 1500,
    )
    assert won is True

    rep = build_usage_report(state_dir / "state.db", group_by="month")
    def_row = next(r for r in rep["rows"] if r["service"] == "claude:default")
    assert def_row["used_7d_pct_burned"] == 8.0  # +5% + 3% after weekly reset
    assert def_row["attempts"] == 1
    assert def_row["total_tokens"] == 8_000_000
    assert def_row["tokens_per_1pct"] == 1_000_000.0
    assert def_row["est_weekly_pool_tokens"] == 100_000_000.0

    # CLI usage-report renders cleanly both as table and --json
    assert cli.main(["usage-report", "--state-dir", str(state_dir)]) == 0
    out_txt = capsys.readouterr().out
    assert "claude:default" in out_txt
    assert "8.0%" in out_txt
    assert "8.00M" in out_txt

    assert cli.main(["usage-report", "--state-dir", str(state_dir), "--by", "week", "--json"]) == 0
    out_json = json.loads(capsys.readouterr().out)
    assert out_json["group_by"] == "week"
    assert any(r["service"] == "claude:default" for r in out_json["rows"])


def test_usage_backfill_codex_log_idempotent(tmp_path: Path) -> None:
    """Migrated from the removed ``backfill_attempt_tokens``: codex cached input is not double counted."""
    db_path = tmp_path / "state.db"
    db = BrokerDB(db_path)
    now = time.time()
    tid, _ = db.create_task(
        role="explore",
        mode="read_only",
        prompt="x",
        repo_root="/r",
        workdir="/r/p",
        target_branch="main",
        base_oid="abc",
        now=now,
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, quota_scope_id, "
            "model_id, pool_name, tier_name, config_generation, runner_pid, runner_start_time, lease_expires_at, started_at, ended_at) "
            "VALUES ('a-bf', ?, 1, 'completed', 'codex_acc01', 'codex_acc01', 'codex', 'codex:s:default', "
            "'gpt-6.2-sol', 'review', 'primary', 1, 1, '0', ?, ?, ?)",
            (tid, now + 60, now, now + 5),
        )
        conn.execute(
            "UPDATE turns SET active_attempt_id='a-bf', status='completed' WHERE task_id=? AND turn_id=1",
            (tid,),
        )
        conn.commit()
    log = attempt_log_path(tmp_path, tid, 1, "a-bf")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(
        json.dumps(
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 500_000, "cached_input_tokens": 450_000, "output_tokens": 5_000},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert run_usage_backfill(db, tmp_path)["backfilled"] == 1
    assert run_usage_backfill(db, tmp_path)["backfilled"] == 0  # idempotent
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, token_status FROM attempts "
            "WHERE attempt_id='a-bf'"
        ).fetchone()
    assert row == (50_000, 450_000, 0, 5_000, "backfilled")
