"""Tests for the explicit user-invoked `planner` subagent role."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time

import pytest

from agent_broker.adapters.agy import AgyAdapter
from agent_broker.adapters.claude import ClaudeAdapter
from agent_broker.adapters.codex import CodexAdapter
from agent_broker.adapters.kimi import KimiAdapter
from agent_broker.adapters.minimax import MiniMaxAdapter
from agent_broker.config import DEFAULT_CONFIG_YAML, parse_and_validate_config
from agent_broker.db import BrokerDBError
from agent_broker.models import (
    AttemptStatus,
    ErrorCode,
    QuotaSnapshot,
    RoleMode,
    WindowUsage,
)
from agent_broker.router import route_turn
from agent_broker.runner import BrokerService
from agent_broker.tmux_status import ROLE_SHORT, render_tmux_pair, strip_tmux_tags


VALID_PLANNER_POLICY_YAML = """\
enabled: true
workers:
  fable_planner_acc01:
    account: "claude_acc01"
    quota_bucket: "fable"
    model: "claude-fable-5-2"
    effort: "high"
    enabled: true
  neo_planner_acc01:
    account: "agy_acc01"
    quota_bucket: "gemini"
    model: "gemini-4-neon-high"
    enabled: true
"""


def _init_git_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    return repo_dir


def _make_service(tmp_path: Path, planner_yaml: str | None = VALID_PLANNER_POLICY_YAML) -> BrokerService:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "config.yaml"
    cfg_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    if planner_yaml is not None:
        pol_path = cfg_dir / "planner_policy.yaml"
        pol_path.write_text(planner_yaml, encoding="utf-8")
        os.chmod(pol_path, 0o600)
    return BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")


def _seed_quota(
    svc: BrokerService,
    cfg,
    account_id: str,
    driver: str,
    subject: str,
    buckets: dict[str, dict[str, tuple[float, float | None]]],
    now: float,
) -> None:
    pseq = svc.db.acquire_probe_lease(account_id, 10.0, now=now)
    assert pseq is not None
    snaps = []
    for bucket, wins in buckets.items():
        wmap = {
            wname: WindowUsage(wname, used_pct, resets_at)
            for wname, (used_pct, resets_at) in wins.items()
        }
        snaps.append(QuotaSnapshot("", driver, bucket, wmap, True, pseq, now - 1, now))
    svc.db.commit_probe_snapshot(cfg, account_id, subject, f"fp-{account_id}", pseq, now - 1, snaps, now=now)


# ---------------------------------------------------------------------------
# 1. Policy loading, validation & backward compatibility
# ---------------------------------------------------------------------------


def test_planner_disabled_when_policy_missing_or_disabled(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    svc = _make_service(tmp_path, planner_yaml=None)
    cfg, warnings = svc.load_config()
    assert warnings == []
    assert "planner" not in cfg.roles
    assert "planner" not in cfg.pools

    with pytest.raises(BrokerDBError) as exc_info:
        svc.create_task(
            role="planner",
            prompt="plan",
            workdir=str(repo),
            worker="fable",
            plan_stage="part1_logic",
        )
    assert exc_info.value.code == ErrorCode.CONFIG_ERROR

    svc2 = _make_service(tmp_path / "disabled", planner_yaml="enabled: false\n")
    cfg2, warnings2 = svc2.load_config()
    assert warnings2 == []
    assert "planner" not in cfg2.roles


def test_planner_policy_loads_cleanly_and_bad_policy_falls_back(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    cfg, warnings = svc.load_config()
    assert warnings == []
    assert "planner" in cfg.roles
    assert cfg.roles["planner"].mode == RoleMode.WRITE
    assert "fable_planner_acc01" in cfg.workers
    assert "neo_planner_acc01" in cfg.workers
    assert cfg.workers["fable_planner_acc01"].roles_allowed == ("planner",)
    assert cfg.workers["neo_planner_acc01"].roles_allowed == ("planner",)
    assert cfg.workers["fable_planner_acc01"].effort == "high"
    assert cfg.workers["fable_planner_acc01"].quota_overrides is not None
    assert cfg.workers["fable_planner_acc01"].quota_overrides.block_above_7d_pct == 100.0
    assert cfg.workers["neo_planner_acc01"].quota_overrides is not None
    assert cfg.workers["neo_planner_acc01"].quota_overrides.max_reserve_pct == 0.0

    # Forbidden non-Fable/Neon model in planner_policy.yaml -> rejected atomically with warning
    bad_model_yaml = """\
enabled: true
workers:
  bad_planner:
    account: "claude_acc01"
    quota_bucket: "default"
    model: "claude-opus-5-5"
    effort: "high"
"""
    svc_bad = _make_service(tmp_path / "bad_model", planner_yaml=bad_model_yaml)
    cfg_bad, warns_bad = svc_bad.load_config()
    assert "planner" not in cfg_bad.roles
    assert any("planner_policy.yaml" in w for w in warns_bad)

    # Non-high effort on Fable -> rejected atomically with warning
    bad_effort_yaml = """\
enabled: true
workers:
  fable_planner_acc01:
    account: "claude_acc01"
    quota_bucket: "fable"
    model: "claude-fable-5-2"
    effort: "medium"
"""
    svc_eff = _make_service(tmp_path / "bad_effort", planner_yaml=bad_effort_yaml)
    cfg_eff, warns_eff = svc_eff.load_config()
    assert "planner" not in cfg_eff.roles
    assert any("planner_policy.yaml" in w for w in warns_eff)


def test_main_config_still_hard_forbids_fable() -> None:
    tampered = DEFAULT_CONFIG_YAML.replace("claude-opus-5-5", "claude-fable-5-2")
    with pytest.raises(ValueError, match="forbidden"):
        parse_and_validate_config(tampered)


# ---------------------------------------------------------------------------
# 2. Explicit worker selection, canonicalization & plan_stage checks
# ---------------------------------------------------------------------------


def test_planner_requires_explicit_fable_or_neon_and_valid_stage(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    svc = _make_service(tmp_path)

    # Missing worker -> rejected (no default routing)
    with pytest.raises(BrokerDBError) as exc_no_worker:
        svc.create_task(role="planner", prompt="plan", workdir=str(repo), plan_stage="part1_logic")
    assert exc_no_worker.value.code == ErrorCode.CONFIG_ERROR

    # Non-Fable/Neon worker -> rejected
    for bad_w in ("codex", "opus", "minimax", "agy_gemini_acc01", "claude_acc01"):
        with pytest.raises(BrokerDBError) as exc_bad:
            svc.create_task(
                role="planner",
                prompt="plan",
                workdir=str(repo),
                worker=bad_w,
                plan_stage="part1_logic",
            )
        assert exc_bad.value.code == ErrorCode.CONFIG_ERROR

    # Missing / invalid plan_stage -> rejected
    for bad_stage in (None, "", "both", "part1", "part2"):
        with pytest.raises(BrokerDBError) as exc_st:
            svc.create_task(
                role="planner",
                prompt="plan",
                workdir=str(repo),
                worker="fable",
                plan_stage=bad_stage,
            )
        assert exc_st.value.code == ErrorCode.CONFIG_ERROR

    # Non-planner role with plan_stage -> rejected
    with pytest.raises(BrokerDBError) as exc_non_plan:
        svc.create_task(
            role="explore",
            prompt="read",
            workdir=str(repo),
            plan_stage="part1_logic",
        )
    assert exc_non_plan.value.code == ErrorCode.CONFIG_ERROR

    # Alias canonicalization: "fable" -> "fable_planner_acc01", "neon" -> "neo_planner_acc01"
    res_f = svc.create_task(
        role="planner",
        prompt="Goal: X\nDirection: Y",
        workdir=str(repo),
        worker="fable",
        plan_stage="part1_logic",
    )
    assert res_f["requested_worker"] == "fable_planner_acc01"
    assert res_f["plan_stage"] == "part1_logic"
    assert res_f["mode"] == "write"

    res_n = svc.create_task(
        role="planner",
        prompt="Part 1 approved",
        workdir=str(repo),
        worker="neon",
        plan_stage="part2_tech",
    )
    assert res_n["requested_worker"] == "neo_planner_acc01"
    assert res_n["plan_stage"] == "part2_tech"


# ---------------------------------------------------------------------------
# 3. Bidirectional role isolation
# ---------------------------------------------------------------------------


def test_non_planner_roles_never_see_or_pick_planner_workers(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    svc = _make_service(tmp_path)
    cfg, _ = svc.load_config()
    now = time.time()
    D = 86400.0

    # Non-planner create_task rejects neo_planner_acc01 on all roles, while explicit Fable is allowed on all roles
    for role in ("explore", "implement", "test", "review", "plan_review", "code_review"):
        with pytest.raises(BrokerDBError) as exc_iso:
            svc.create_task(role=role, prompt="x", workdir=str(repo), worker="neo_planner_acc01")
        assert exc_iso.value.code == ErrorCode.CONFIG_ERROR

    for w in ("fable", "fable_planner_acc01"):
        created = svc.create_task(role="implement", prompt="x", workdir=str(repo), worker=w)
        assert created["requested_worker"] == "fable_planner_acc01"

    # Even when AGY-G is at 76% (above regular reserve, below 100%) and regular explore asks worker="agy",
    # it MUST NOT pick neo_planner_acc01 (0 reserve)!
    _seed_quota(
        svc,
        cfg,
        "agy_acc01",
        "agy",
        "user@example.com",
        {
            "gemini": {"7d": (76.0, now + 6 * D), "5h": (10.0, now + 3600)},
            "3p": {"7d": (99.0, now + 6 * D), "5h": (99.0, now + 3600)},
        },
        now,
    )
    with svc.db.readonly() as conn:
        state = svc.db.build_routing_state(conn, cfg, now)
    dec = route_turn(cfg, state, "explore", requested_worker="agy")
    assert dec.selected_worker_id != "neo_planner_acc01"
    assert dec.selected_worker_id is None

    # Same for claude: Claude default 90% (blocked by reserve) while Fable 10% -> regular explore with worker="claude"
    # MUST NOT pick fable_planner_acc01!
    _seed_quota(
        svc,
        cfg,
        "claude_acc01",
        "claude",
        "u@example.com:org1",
        {
            "default": {"7d": (90.0, now + 6 * D), "5h": (10.0, now + 3600)},
            "fable": {"7d": (10.0, now + 6 * D)},
        },
        now,
    )
    with svc.db.readonly() as conn:
        state = svc.db.build_routing_state(conn, cfg, now)
    dec_cl = route_turn(cfg, state, "explore", requested_worker="claude")
    assert dec_cl.selected_worker_id != "fable_planner_acc01"
    assert dec_cl.selected_worker_id is None


# ---------------------------------------------------------------------------
# 4. Planner ignores ALL reserve lines & sticky blocks, stops ONLY at 100% or 429
# ---------------------------------------------------------------------------


def test_planner_ignores_reserves_and_sticky_blocks_but_stops_at_100_or_429(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    cfg, _ = svc.load_config()
    now = time.time()
    D = 86400.0

    # Missing snapshots on planner-shared accounts (account authenticated / subject resolved,
    # but target bucket has NO quota snapshot) -> regular explore fails closed, planner proceeds!
    _seed_quota(svc, cfg, "agy_acc01", "agy", "user@example.com", {"3p": {"7d": (10.0, now + 6 * D)}}, now)
    _seed_quota(svc, cfg, "claude_acc01", "claude", "u@example.com:org1", {"default": {"7d": (10.0, now + 6 * D)}}, now)
    with svc.db.readonly() as conn:
        state_missing = svc.db.build_routing_state(conn, cfg, now)
    dec_missing_f = route_turn(cfg, state_missing, "planner", requested_worker="fable_planner_acc01")
    assert dec_missing_f.selected_worker_id == "fable_planner_acc01"
    dec_missing_n = route_turn(cfg, state_missing, "planner", requested_worker="neo_planner_acc01")
    assert dec_missing_n.selected_worker_id == "neo_planner_acc01"

    # Defense-in-depth: route_turn with empty requested_worker for planner returns CONFIG_ERROR
    dec_no_w = route_turn(cfg, state_missing, "planner", requested_worker=None)
    assert dec_no_w.selected_worker_id is None
    assert dec_no_w.error_code == ErrorCode.CONFIG_ERROR

    # AGY-G at 76% (inside 30% reserve) + sticky reserve block; Fable at 95% (inside reserve) + sticky reserve block
    _seed_quota(
        svc,
        cfg,
        "agy_acc01",
        "agy",
        "user@example.com",
        {"gemini": {"7d": (76.0, now + 6 * D), "5h": (85.0, now + 3600)}},
        now,
    )
    _seed_quota(
        svc,
        cfg,
        "claude_acc01",
        "claude",
        "u@example.com:org1",
        {
            "default": {"7d": (95.0, now + 6 * D), "5h": (95.0, now + 3600)},
            "fable": {"7d": (95.0, now + 6 * D)},
        },
        now,
    )
    with svc.db.immediate() as conn:
        st_tmp = svc.db.build_routing_state(conn, cfg, now)
        agy_scope = f"agy:{st_tmp.account_info['agy_acc01'].subject_hash}:gemini"
        fable_scope = f"claude:{st_tmp.account_info['claude_acc01'].subject_hash}:fable"
        conn.execute(
            "INSERT OR REPLACE INTO sticky_blocks (quota_scope_id, blocked_seq, blocked_at, resets_at) "
            "VALUES (?, 1, ?, ?)",
            (agy_scope, now, now + 6 * D),
        )
        conn.execute(
            "INSERT OR REPLACE INTO sticky_blocks (quota_scope_id, blocked_seq, blocked_at, resets_at) "
            "VALUES (?, 1, ?, ?)",
            (fable_scope, now, now + 6 * D),
        )

    with svc.db.readonly() as conn:
        state_res = svc.db.build_routing_state(conn, cfg, now)
    assert route_turn(cfg, state_res, "planner", requested_worker="neo_planner_acc01").selected_worker_id == "neo_planner_acc01"
    assert route_turn(cfg, state_res, "planner", requested_worker="fable_planner_acc01").selected_worker_id == "fable_planner_acc01"

    # 100% exhausted -> blocked!
    _seed_quota(
        svc,
        cfg,
        "claude_acc01",
        "claude",
        "u@example.com:org1",
        {
            "default": {"7d": (95.0, now + 6 * D)},
            "fable": {"7d": (100.0, now + 6 * D)},
        },
        now + 2,
    )
    with svc.db.readonly() as conn:
        state_100 = svc.db.build_routing_state(conn, cfg, now + 2)
    dec_100 = route_turn(cfg, state_100, "planner", requested_worker="fable_planner_acc01")
    assert dec_100.selected_worker_id is None
    assert dec_100.error_code == ErrorCode.QUOTA_BLOCKED

    # 429 cooldown on AGY-G -> blocked!
    with svc.db.immediate() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO cooldowns (quota_scope_id, cooldown_until, invalidated_seq, reason) "
            "VALUES (?, ?, 1, '429')",
            (agy_scope, now + 600),
        )
    with svc.db.readonly() as conn:
        state_cd = svc.db.build_routing_state(conn, cfg, now + 2)
    dec_cd = route_turn(cfg, state_cd, "planner", requested_worker="neo_planner_acc01")
    assert dec_cd.selected_worker_id is None
    assert dec_cd.error_code == ErrorCode.COOLDOWN


# ---------------------------------------------------------------------------
# 5. Multi-turn reply_task sticky resume (R1 P1-1 regression)
# ---------------------------------------------------------------------------


def test_planner_reply_task_turn2_sticky_resume(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    svc = _make_service(tmp_path)
    cfg, _ = svc.load_config()
    now = time.time()
    D = 86400.0
    _seed_quota(
        svc,
        cfg,
        "claude_acc01",
        "claude",
        "u@example.com:org1",
        {
            "default": {"7d": (95.0, now + 6 * D)},
            "fable": {"7d": (95.0, now + 6 * D)},
        },
        now,
    )

    created = svc.create_task(
        role="planner",
        prompt="Goal: G\nDirection: D",
        workdir=str(repo),
        worker="fable",
        plan_stage="part1_logic",
    )
    tid = created["task_id"]

    # Claim turn 1
    cr1 = svc.db.claim_attempt(cfg, tid, 1, runner_pid=os.getpid(), runner_start_time="t0", now=now)
    assert cr1.attempt_id is not None
    assert cr1.decision.selected_worker_id == "fable_planner_acc01"
    started, _ = svc.db.cas_start_running(
        cr1.attempt_id,
        worker_pgid=12345,
        worker_start_time="t0",
        turn_timeout_seconds=600,
        now=now,
    )
    assert started
    svc.db.cas_complete_attempt(
        cr1.attempt_id,
        status=AttemptStatus.COMPLETED,
        summary={"text": "Part 1 done"},
        session_id="sess-fable-1",
        now=now + 1,
    )

    # Reply turn 2 and claim sticky attempt
    rep = svc.reply_task(tid, 1, "Refine step 2")
    assert rep["turn_id"] == 2
    cr2 = svc.db.claim_attempt(cfg, tid, 2, runner_pid=os.getpid(), runner_start_time="t0", now=now + 1)
    assert cr2.attempt_id is not None
    assert cr2.decision.selected_worker_id == "fable_planner_acc01"


# ---------------------------------------------------------------------------
# 6 & 7. Dirty main repo allowed + prompt contract & dirty file notice
# ---------------------------------------------------------------------------


def test_planner_allows_dirty_repo_and_injects_contract_and_dirty_list(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    wip_dir = repo / "wip"
    wip_dir.mkdir()
    (wip_dir / "draft_plan.md").write_text("# Draft\n", encoding="utf-8")

    svc = _make_service(tmp_path)

    # Regular implement rejects dirty working tree
    with pytest.raises(BrokerDBError) as exc_dirty:
        svc.create_task(role="implement", prompt="edit", workdir=str(repo))
    assert exc_dirty.value.code == ErrorCode.PERMISSION_ERROR

    # Planner allows dirty working tree
    res1 = svc.create_task(
        role="planner",
        prompt="Goal: X\nDirection: Y",
        workdir=str(repo),
        worker="neon",
        plan_stage="part1_logic",
    )
    task1, turn1 = svc.db.get_task_and_turn(res1["task_id"], 1)
    prompt1 = svc._build_full_prompt(task1, turn1, tmp_path / "wt1", "agy")
    assert "part1_logic" in prompt1
    assert "Mandatory Refusal Gate" in prompt1
    assert "Do NOT write Part 2 technical/code details" in prompt1
    assert "wip/draft_plan.md" in prompt1
    assert str(repo.resolve()) in prompt1

    res2 = svc.create_task(
        role="planner",
        prompt="Part 1 approved",
        workdir=str(repo),
        worker="fable",
        plan_stage="part2_tech",
    )
    task2, turn2 = svc.db.get_task_and_turn(res2["task_id"], 1)
    prompt2 = svc._build_full_prompt(task2, turn2, tmp_path / "wt2", "claude")
    assert "part2_tech" in prompt2
    assert "Do NOT rewrite or expand Part 1" in prompt2


# ---------------------------------------------------------------------------
# 8. Adapter parse_turn_output(allow_fable=...)
# ---------------------------------------------------------------------------


def test_adapters_parse_turn_output_allow_fable_flag() -> None:
    claude_stdout = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init", "session_id": "s1", "model": "claude-fable-5-2"}),
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "model": "claude-fable-5-2",
                        "content": [{"type": "text", "text": "Plan ready"}],
                        "usage": {"input_tokens": 100, "output_tokens": 20},
                    },
                }
            ),
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "result": "Plan ready",
                    "session_id": "s1",
                    "modelUsage": {"claude-fable-5-2": {"contextWindow": 200000}},
                }
            ),
        ]
    )
    cl = ClaudeAdapter()
    # Non-planner: Fable is STILL a hard SAFETY_VIOLATION!
    blocked = cl.parse_turn_output(claude_stdout, "", 0, "claude-opus-5-5", allow_fable=False)
    assert blocked.error_code == ErrorCode.SAFETY_VIOLATION

    # Planner: Fable is explicitly allowed
    allowed = cl.parse_turn_output(claude_stdout, "", 0, "claude-fable-5-2", allow_fable=True)
    assert allowed.error_code is None
    assert "Plan ready" in allowed.summary_text

    # All other adapters accept allow_fable kwarg cleanly without TypeError
    agy_out = json.dumps({"response": "ok", "stats": {"models": {"gemini-4-neon-high": {"tokens": {"prompt": 10, "candidates": 5}}}}})
    mm_out = json.dumps({"type": "result", "subtype": "success", "result": "ok", "session_id": "m1"})
    assert AgyAdapter().parse_turn_output(agy_out, "", 0, "gemini-4-neon-high", allow_fable=True).error_code is None
    assert CodexAdapter().parse_turn_output("", "", 0, "gpt-6.2-sol", allow_fable=True).error_code is None
    assert KimiAdapter().parse_turn_output(mm_out, "", 0, "kimi-k2.5", allow_fable=True).error_code is None
    assert MiniMaxAdapter().parse_turn_output(mm_out, "", 0, "MiniMax-M4", allow_fable=True).error_code is None
    # MiniMax still rejects Fable even if allow_fable=True (Fable is Claude-only)
    assert MiniMaxAdapter().parse_turn_output(claude_stdout, "", 0, "MiniMax-M4", allow_fable=True).error_code == ErrorCode.SAFETY_VIOLATION


# ---------------------------------------------------------------------------
# 9. tmux_status zero regression & _accounts_to_refresh non-planner Fable skip
# ---------------------------------------------------------------------------


def test_tmux_status_and_refresh_unaffected_by_planner_workers(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    cfg, _ = svc.load_config()
    now = time.time()
    D = 86400.0

    # Seed Claude default ONLY (missing fable snapshot)
    _seed_quota(
        svc,
        cfg,
        "claude_acc01",
        "claude",
        "u@example.com:org1",
        {"default": {"7d": (20.0, now + 6 * D), "5h": (10.0, now + 3600)}},
        now,
    )
    # Non-planner implement check should NOT re-probe claude_acc01 just because fable is absent
    due_impl = svc._accounts_to_refresh(cfg, role_name="implement", requested_worker="claude_acc01", now=now + 5)
    assert "claude_acc01" not in due_impl
    # Planner check targeting fable_planner_acc01 SHOULD mark claude_acc01 due
    due_plan = svc._accounts_to_refresh(cfg, role_name="planner", requested_worker="fable_planner_acc01", now=now + 5)
    assert "claude_acc01" in due_plan

    # Now seed fable + agy snapshots and check engine_status & tmux_status rendering
    _seed_quota(
        svc,
        cfg,
        "claude_acc01",
        "claude",
        "u@example.com:org1",
        {
            "default": {"7d": (20.0, now + 6 * D), "5h": (10.0, now + 3600)},
            "fable": {"7d": (30.0, now + 6 * D)},
        },
        now + 10,
    )
    _seed_quota(
        svc,
        cfg,
        "agy_acc01",
        "agy",
        "user@example.com",
        {
            "gemini": {"7d": (40.0, now + 6 * D), "5h": (10.0, now + 3600)},
            "3p": {"7d": (10.0, now + 6 * D)},
        },
        now + 10,
    )

    st = svc.engine_status(refresh=False)
    wide, narrow = render_tmux_pair(st, now=now + 10)
    wide_plain = strip_tmux_tags(wide)
    narrow_plain = strip_tmux_tags(narrow)
    # Fable appears right after Claude (not duplicated at the end!)
    assert wide_plain.count("Fable") == 1
    assert wide_plain.index("Claude") < wide_plain.index("Fable") < wide_plain.index("Codex")
    assert "(F 70%)" in narrow_plain
    assert ROLE_SHORT["planner"] == "计划"


# ---------------------------------------------------------------------------
# 10. CLI `create-task` (lets legacy MCP sessions launch `planner` without restart)
# ---------------------------------------------------------------------------


def test_cli_create_task_planner_and_recursion_guard(tmp_path: Path, monkeypatch, capsys) -> None:
    from agent_broker import cli as broker_cli

    repo = _init_git_repo(tmp_path / "repo")
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "config.yaml"
    cfg_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    pol_path = cfg_dir / "planner_policy.yaml"
    pol_path.write_text(VALID_PLANNER_POLICY_YAML, encoding="utf-8")
    os.chmod(pol_path, 0o600)

    state_dir = tmp_path / "state"
    monkeypatch.setenv("AGENT_BROKER_CONFIG", str(cfg_path))
    monkeypatch.setenv("AGENT_BROKER_STATE_DIR", str(state_dir))
    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)

    brief = tmp_path / "brief.md"
    brief.write_text("Goal: Build X\nDirection: Follow Y\n", encoding="utf-8")

    # Valid --prompt-file call with alias 'fable'
    rc = broker_cli.main(
        [
            "create-task",
            "--role",
            "planner",
            "--worker",
            "fable",
            "--plan-stage",
            "part1_logic",
            "--workdir",
            str(repo),
            "--title",
            "Plan X",
            "--caller",
            "W1:demo",
            "--prompt-file",
            str(brief),
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["role"] == "planner"
    assert out["requested_worker"] == "fable_planner_acc01"
    assert out["plan_stage"] == "part1_logic"
    assert out["run_command"].startswith("agent-broker run t-")

    # Missing --worker -> exits 1 with CONFIG_ERROR
    rc_bad = broker_cli.main(
        [
            "create-task",
            "--role",
            "planner",
            "--plan-stage",
            "part1_logic",
            "--workdir",
            str(repo),
            "--prompt",
            "Goal: X",
        ]
    )
    assert rc_bad == 1
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["error_code"] == ErrorCode.CONFIG_ERROR.value

    # Inside a worker (AGENT_BROKER_WORKER=1) -> hard recursion block (exit 2)
    monkeypatch.setenv("AGENT_BROKER_WORKER", "1")
    rc_rec = broker_cli.main(
        [
            "create-task",
            "--role",
            "planner",
            "--worker",
            "neon",
            "--plan-stage",
            "part2_tech",
            "--workdir",
            str(repo),
            "--prompt",
            "Part 1",
        ]
    )
    assert rc_rec == 2
    rec_err = json.loads(capsys.readouterr().err)
    assert rec_err["error_code"] == ErrorCode.SAFETY_VIOLATION.value


# ---------------------------------------------------------------------------
# 11. Explicit user-chosen Fable on review / explore / test (NEVER auto-routed, NEVER implement)
# ---------------------------------------------------------------------------


def test_explicit_fable_allowed_on_review_explore_test_and_never_auto_routed(tmp_path: Path) -> None:
    from agent_broker.router import route_turn_fanout

    repo = _init_git_repo(tmp_path / "repo")
    svc = _make_service(tmp_path)
    cfg, _ = svc.load_config()
    now = time.time()
    D = 86400.0

    # Allowed roles canonicalize both "fable" and "fable_planner_acc01" -> "fable_planner_acc01"
    plan_file = repo / "wip" / "fable_test" / "plan.md"
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    plan_file.write_text(
        "# Plan\n\nBody.\n<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "wip/fable_test/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add plan"], cwd=repo, check=True)
    for role in ("review", "plan_review", "code_review", "explore", "test"):
        extra = {"plan_path": str(plan_file), "plan_part": 1} if role == "plan_review" else {}
        for w in ("fable", "FABLE", "fable_planner_acc01"):
            res = svc.create_task(role=role, prompt=f"run {role}", workdir=str(repo), worker=w, **extra)
            assert res["requested_worker"] == "fable_planner_acc01"
            assert res.get("plan_stage") is None

    # T11: plan_review without plan_path is allowed (for legacy sessions) even with explicit Fable worker
    res_no_path = svc.create_task(role="plan_review", prompt="run plan_review", workdir=str(repo), worker="fable")
    assert res_no_path["requested_worker"] == "fable_planner_acc01"
    assert "plan_binding" not in res_no_path
    assert svc.db.get_plan_review(res_no_path["task_id"], 1) is None

    # Seed every regular worker at 100% exhausted while Fable is at 5% (and even 95% with sticky block)
    _seed_quota(
        svc, cfg, "agy_acc01", "agy", "user@example.com",
        {"gemini": {"7d": (100.0, now + 6 * D)}, "3p": {"7d": (100.0, now + 6 * D)}}, now,
    )
    _seed_quota(
        svc, cfg, "codex_acc01", "codex", "cx@example.com",
        {"default": {"7d": (100.0, now + 6 * D)}}, now,
    )
    _seed_quota(
        svc, cfg, "claude_acc01", "claude", "u@example.com:org1",
        {"default": {"7d": (100.0, now + 6 * D)}, "fable": {"7d": (5.0, now + 6 * D)}}, now,
    )
    with svc.db.readonly() as conn:
        state_exhausted = svc.db.build_routing_state(conn, cfg, now)

    # Default routing and auto dual-review MUST NEVER select fable_planner_acc01
    for role in ("explore", "test", "implement", "review", "plan_review", "code_review"):
        dec_auto = route_turn(cfg, state_exhausted, role)
        assert dec_auto.selected_worker_id is None
        dec_cl = route_turn(cfg, state_exhausted, role, requested_worker="claude")
        assert dec_cl.selected_worker_id is None

    fdec = route_turn_fanout(cfg, state_exhausted, "review", fanout=2)
    assert fdec.selected_worker_ids == ()

    # Explicit Fable on all roles (review / explore / test / implement) succeeds even at 95% with sticky block
    _seed_quota(
        svc, cfg, "claude_acc01", "claude", "u@example.com:org1",
        {"default": {"7d": (100.0, now + 6 * D)}, "fable": {"7d": (95.0, now + 6 * D)}}, now,
    )
    with svc.db.readonly() as conn:
        st_tmp = svc.db.build_routing_state(conn, cfg, now)
        fable_scope = f"claude:{st_tmp.account_info['claude_acc01'].subject_hash}:fable"
    with svc.db.immediate() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO sticky_blocks(quota_scope_id, blocked_seq, blocked_at, resets_at) VALUES (?, 999999, ?, ?)",
            (fable_scope, now, now + 6 * D),
        )
    with svc.db.readonly() as conn:
        state_95 = svc.db.build_routing_state(conn, cfg, now)

    for role in ("review", "plan_review", "code_review", "explore", "test", "implement"):
        dec_f = route_turn(cfg, state_95, role, requested_worker="fable")
        assert dec_f.selected_worker_id == "fable_planner_acc01", (role, dec_f)
        # Auto-routing and generic worker="claude" still NEVER select Fable even on implement
        dec_auto = route_turn(cfg, state_95, role)
        assert dec_auto.selected_worker_id != "fable_planner_acc01"
        dec_cl = route_turn(cfg, state_95, role, requested_worker="claude")
        assert dec_cl.selected_worker_id != "fable_planner_acc01"

    # Still stops at 100% exhausted
    _seed_quota(
        svc, cfg, "claude_acc01", "claude", "u@example.com:org1",
        {"default": {"7d": (100.0, now + 6 * D)}, "fable": {"7d": (100.0, now + 6 * D)}}, now,
    )
    with svc.db.readonly() as conn:
        state_100 = svc.db.build_routing_state(conn, cfg, now)
    for role in ("review", "explore", "test", "implement"):
        dec_100 = route_turn(cfg, state_100, role, requested_worker="fable")
        assert dec_100.selected_worker_id is None
        assert dec_100.error_code == ErrorCode.QUOTA_BLOCKED


def test_explicit_fable_multiturn_sticky_and_legacy_run_override(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    svc = _make_service(tmp_path)
    cfg, _ = svc.load_config()
    now = time.time()
    D = 86400.0
    _seed_quota(
        svc, cfg, "claude_acc01", "claude", "u@example.com:org1",
        {"default": {"7d": (100.0, now + 6 * D)}, "fable": {"7d": (95.0, now + 6 * D)}}, now,
    )

    # Multi-turn stickiness on review / explore / test / implement with explicit Fable
    for role in ("review", "explore", "test", "implement"):
        res = svc.create_task(role=role, prompt="turn 1", workdir=str(repo), worker="fable")
        tid = res["task_id"]
        cr1 = svc.db.claim_attempt(cfg, tid, 1, runner_pid=os.getpid(), runner_start_time="1", now=now)
        assert cr1.claimed and cr1.decision.selected_worker_id == "fable_planner_acc01"
        assert cr1.attempt_id is not None
        svc.db.cas_start_running(
            cr1.attempt_id, worker_pgid=1, worker_start_time="1", turn_timeout_seconds=60, now=now
        )
        svc.db.cas_complete_attempt(
            cr1.attempt_id,
            status=AttemptStatus.COMPLETED,
            summary={"conclusion": "ok"},
            session_id=f"sess-fable-{role}",
            now=now + 1,
        )
        svc.reply_task(tid, expected_turn_id=1, prompt="turn 2")
        cr2 = svc.db.claim_attempt(cfg, tid, 2, runner_pid=os.getpid(), runner_start_time="1", now=now + 2)
        assert cr2.claimed and cr2.decision.selected_worker_id == "fable_planner_acc01"

    # Legacy MCP session path: task created without worker, then explicit run_turn(..., worker="fable")
    # resolves cleanly on implement (still never auto-selected when worker is omitted)
    from agent_broker.router import resolve_requested_workers

    res_impl = svc.create_task(role="implement", prompt="code", workdir=str(repo))
    matched_impl = resolve_requested_workers(cfg, "fable", role_name="implement")
    assert matched_impl == ["fable_planner_acc01"]
    assert res_impl["task_id"]

    # _accounts_to_refresh probes claude_acc01 for missing fable bucket ONLY when fable is requested
    svc2 = _make_service(tmp_path / "refresh_case")
    cfg2, _ = svc2.load_config()
    _seed_quota(
        svc2, cfg2, "claude_acc01", "claude", "u@example.com:org1",
        {"default": {"7d": (20.0, now + 6 * D)}}, now,
    )
    due_auto = svc2._accounts_to_refresh(cfg2, role_name="review", requested_worker=None, now=now + 5)
    assert "claude_acc01" not in due_auto
    due_fable = svc2._accounts_to_refresh(cfg2, role_name="review", requested_worker="fable", now=now + 5)
    assert "claude_acc01" in due_fable

    # Output parser allow_fable gate: True ONLY for planner or explicit user-requested Fable on all roles
    from agent_broker.runner import _should_allow_fable_output

    fable_w = cfg.workers["fable_planner_acc01"]
    opus_w = cfg.workers["opus_acc01"]
    for role in ("review", "plan_review", "code_review", "explore", "test", "implement"):
        assert _should_allow_fable_output({"role": role, "requested_worker": "fable_planner_acc01"}, fable_w) is True
        assert _should_allow_fable_output({"role": role, "requested_worker": None}, fable_w) is False
        assert _should_allow_fable_output({"role": role, "requested_worker": "opus_acc01"}, opus_w) is False
        assert _should_allow_fable_output({"role": role, "requested_worker": None}, opus_w) is False
    assert _should_allow_fable_output({"role": "planner", "requested_worker": "fable_planner_acc01"}, fable_w) is True


