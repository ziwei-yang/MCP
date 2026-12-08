"""Tests for minimal dual-model parallel review (Sub-Task Fanout)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any

import pytest
import yaml

from agent_broker.config import (
    ConfigValidationError,
    DEFAULT_CONFIG_YAML,
    load_review_policy,
    parse_and_validate_config,
)
from agent_broker.models import (
    AccountRuntimeInfo,
    AttemptStatus,
    ErrorCode,
    QuotaSnapshot,
    ReviewVerdict,
    RuntimeRoutingState,
    WindowUsage,
)
from agent_broker.router import (
    canonical_model_family,
    compute_subject_hash,
    make_quota_scope_id,
    route_turn_fanout,
)
from agent_broker.runner import BrokerService


def _build_review_cfg(tmp_path: Path, *, agy_max_c: int | None = None, global_max_c: int | None = 8) -> dict[str, Any]:
    d = yaml.safe_load(DEFAULT_CONFIG_YAML)
    d["defaults"]["execution"]["global_max_concurrency"] = global_max_c
    d["drivers"]["minimax"] = {
        "binary": "claude",
        "enabled": True,
        "capabilities": ["read_only", "write"],
        "probe": {"enabled": True, "timeout_seconds": 6},
        "allowed_models": ["MiniMax-M4"],
    }
    d["accounts"]["minimax_acc01"] = {
        "driver": "minimax",
        "enabled": True,
        "label": "MiniMax",
        "auth_isolation": {
            "mode": "isolated",
            "env": {"MINIMAX_CONFIG_DIR": str(tmp_path / "mm_cfg")},
        },
    }
    if agy_max_c is not None:
        d["accounts"]["agy_acc01"]["max_concurrency"] = agy_max_c
    d["workers"]["minimax_acc01"] = {
        "account": "minimax_acc01",
        "quota_bucket": "default",
        "model": "MiniMax-M4",
        "effort": "high",
        "enabled": True,
        "weight": 1.0,
    }
    d["pools"]["review"] = {
        "fallback_on_non_quota_error": False,
        "fallback_on_concurrency_full": False,
        "tiers": [
            {"name": "primary", "strategy": "remaining_weighted", "workers": ["codex_acc01"]},
            {"name": "secondary", "strategy": "remaining_weighted", "workers": ["minimax_acc01"], "announce_fallback": True},
            {
                "name": "fallback",
                "strategy": "remaining_weighted",
                "workers": ["agy_opus_acc01", "neo_acc01", "opus_acc01"],
                "announce_fallback": True,
            },
        ],
    }
    return d


def _make_state(now: float, active_used: dict[str, float], *, global_in_use: int = 0) -> RuntimeRoutingState:
    defs = {
        "codex_acc01": ("codex", "default", "codex@example.com"),
        "minimax_acc01": ("minimax", "default", "minimax:abc@api.minimaxi.com"),
        "agy_acc01": ("agy", "gemini", "agy@example.com"),
        "claude_acc01": ("claude", "default", "claude@example.com"),
    }
    acct_info: dict[str, AccountRuntimeInfo] = {}
    snaps: dict[str, QuotaSnapshot] = {}
    for aid, (drv, bkt, sub) in defs.items():
        sh = compute_subject_hash(sub)
        acct_info[aid] = AccountRuntimeInfo(aid, sub, sh)
        if aid == "agy_acc01":
            for abkt, k in (("gemini", "neo_acc01"), ("3p", "agy_opus_acc01")):
                if k in active_used:
                    sc = make_quota_scope_id("agy", sh, abkt)
                    snaps[sc] = QuotaSnapshot(
                        quota_scope_id=sc,
                        driver="agy",
                        bucket=abkt,
                        windows={"7d": WindowUsage("7d", active_used[k], now + 5 * 86400, required=True)},
                        ordinary_usage_allowed=True,
                        probe_started_at=now - 5,
                        observed_at=now - 1,
                        source="test",
                    )
        else:
            wmap = {"codex_acc01": "codex_acc01", "minimax_acc01": "minimax_acc01", "claude_acc01": "opus_acc01"}
            wk = wmap[aid]
            if wk in active_used:
                sc = make_quota_scope_id(drv, sh, bkt)
                snaps[sc] = QuotaSnapshot(
                    quota_scope_id=sc,
                    driver=drv,
                    bucket=bkt,
                    windows={"7d": WindowUsage("7d", active_used[wk], now + 5 * 86400, required=True)},
                    ordinary_usage_allowed=True,
                    probe_started_at=now - 5,
                    observed_at=now - 1,
                    source="test",
                )
    return RuntimeRoutingState(
        now=now,
        account_info=acct_info,
        snapshots=snaps,
        cooldowns={},
        sticky_blocks={},
        global_in_use=global_in_use,
        account_in_use={},
        worker_in_use={},
        scope_inflight={},
        scope_unreconciled_ended={},
        scope_local_recent_runs={},
        review_inflight=0,
        worker_last_dispatched={},
    )


def test_review_policy_loading_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_BROKER_REVIEW_POLICY", raising=False)
    cfg_path = tmp_path / "config.yaml"
    assert load_review_policy(cfg_path).fanout == 1

    pfile = tmp_path / "review_policy.yaml"
    pfile.write_text("fanout: 2\n", encoding="utf-8")
    assert load_review_policy(cfg_path).fanout == 2

    pfile.write_text("fanout: 3\n", encoding="utf-8")
    with pytest.raises(ConfigValidationError):
        load_review_policy(cfg_path)

    pfile.write_text("fanout: 2\nextra: true\n", encoding="utf-8")
    with pytest.raises(ConfigValidationError):
        load_review_policy(cfg_path)


def test_route_turn_fanout_priority_distinct_families_and_non_greedy(tmp_path: Path) -> None:
    now = time.time()
    assert canonical_model_family("claude-opus-5-5-high") == canonical_model_family("claude-opus-5-5") == "claude-opus"
    assert canonical_model_family("gemini-4-neon-high") == "gemini-neon"
    assert canonical_model_family("gpt-6.2-sol") == "gpt"
    assert canonical_model_family("MiniMax-M4") == "minimax"

    # 1. All healthy -> Codex (#1) + MiniMax (#2)
    cfg = parse_and_validate_config(yaml.safe_dump(_build_review_cfg(tmp_path)))
    st = _make_state(
        now,
        {"codex_acc01": 10.0, "minimax_acc01": 5.0, "agy_opus_acc01": 10.0, "neo_acc01": 10.0, "opus_acc01": 10.0},
    )
    dec = route_turn_fanout(cfg, st, "review", fanout=2)
    assert dec.selected_worker_ids == ("codex_acc01", "minimax_acc01")
    assert dec.degraded_to_single is False

    # 2. Codex exhausted -> MiniMax + fallback (Opus or Neon)
    st_no_cdx = _make_state(
        now,
        {"codex_acc01": 100.0, "minimax_acc01": 5.0, "agy_opus_acc01": 10.0, "neo_acc01": 20.0, "opus_acc01": 20.0},
    )
    dec2 = route_turn_fanout(cfg, st_no_cdx, "review", fanout=2)
    assert dec2.selected_worker_ids[0] == "minimax_acc01"
    assert len(dec2.selected_worker_ids) == 2
    assert canonical_model_family(cfg.workers[dec2.selected_worker_ids[1]].model) in ("claude-opus", "gemini-neon")

    # 3. Non-greedy pair test: Codex & MiniMax blocked, AGY has max_concurrency=1, AGY Opus has higher score than Neon
    # Greedy would pick agy_opus_acc01 (blocking AGY slot for neo_acc01) and reject opus_acc01 (same family) -> mis-degrade!
    # Non-greedy finds ("neo_acc01", "opus_acc01")!
    cfg_agy1 = parse_and_validate_config(yaml.safe_dump(_build_review_cfg(tmp_path, agy_max_c=1)))
    st_agy1 = _make_state(
        now,
        {"codex_acc01": 100.0, "minimax_acc01": 100.0, "agy_opus_acc01": 1.0, "neo_acc01": 20.0, "opus_acc01": 20.0},
    )
    dec_ng = route_turn_fanout(cfg_agy1, st_agy1, "review", fanout=2)
    assert set(dec_ng.selected_worker_ids) == {"neo_acc01", "opus_acc01"}
    assert dec_ng.degraded_to_single is False

    # 4. Only two Opus workers available (same model family) -> degrade to 1 worker!
    st_same_fam = _make_state(
        now,
        {"codex_acc01": 100.0, "minimax_acc01": 100.0, "agy_opus_acc01": 10.0, "neo_acc01": 100.0, "opus_acc01": 10.0},
    )
    dec_deg = route_turn_fanout(cfg, st_same_fam, "review", fanout=2)
    assert len(dec_deg.selected_worker_ids) == 1
    assert dec_deg.degraded_to_single is True

    # 5. Global concurrency leaves only 1 slot -> degrade cleanly to 1 worker!
    cfg_g4 = parse_and_validate_config(yaml.safe_dump(_build_review_cfg(tmp_path, global_max_c=4)))
    st_g3 = _make_state(now, {"codex_acc01": 10.0, "minimax_acc01": 10.0}, global_in_use=3)
    dec_g = route_turn_fanout(cfg_g4, st_g3, "review", fanout=2)
    assert dec_g.selected_worker_ids == ("codex_acc01",)
    assert dec_g.degraded_to_single is True


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


def test_dual_review_execution_both_ok_partial_failure_and_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(_build_review_cfg(tmp_path)), encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    (tmp_path / "review_policy.yaml").write_text("fanout: 2\n", encoding="utf-8")
    monkeypatch.delenv("AGENT_BROKER_REVIEW_POLICY", raising=False)

    svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")
    cfg_loaded, _ = svc.load_config()
    now = time.time()

    # Seed fresh snapshots for codex_acc01 and minimax_acc01
    for aid, drv, sub in (
        ("codex_acc01", "codex", "codex@example.com"),
        ("minimax_acc01", "minimax", "minimax:abc@api.minimaxi.com"),
    ):
        sh = compute_subject_hash(sub)
        sc = make_quota_scope_id(drv, sh, "default")
        svc.db.commit_probe_snapshot(
            cfg_loaded,
            aid,
            sub,
            None,
            probe_seq=1,
            probe_started_at=now - 2,
            snapshots=[
                QuotaSnapshot(
                    quota_scope_id=sc,
                    driver=drv,
                    bucket="default",
                    windows={"7d": WindowUsage("7d", 10.0, now + 5 * 86400, required=True)},
                    ordinary_usage_allowed=True,
                    probe_started_at=now - 2,
                    observed_at=now - 1,
                    source="test",
                )
            ],
            now=now,
        )

    monkeypatch.setattr(svc, "refresh_quotas", lambda *a, **kw: {"refreshed": [], "skipped": True})

    # Fake child execution via monkeypatching subprocess.Popen in runner to write child turn results into svc.db
    scenario: dict[str, dict[str, Any]] = {}

    orig_popen = subprocess.Popen

    class _FakeChildProc:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            self.pid = 99999
            child_tid = cmd[cmd.index("run") + 1]
            wid = cmd[cmd.index("--worker") + 1]
            spec = scenario[wid]
            wcfg = cfg_loaded.workers[wid]
            acfg = cfg_loaded.accounts[wcfg.account]
            st = spec["status"]
            summary = {
                "conclusion": spec["conclusion"],
                "worker_id": wid,
                "account_id": acfg.account_id,
                "driver": acfg.driver,
                "model_id": wcfg.model,
                "session_id": spec.get("session_id"),
                "review_verdict": spec.get("verdict"),
                "error_code": spec.get("error_code"),
                "log_path": f"/tmp/{child_tid}.log",
            }
            with svc.db.immediate() as conn:
                conn.execute(
                    "UPDATE turns SET status=?, summary_json=?, error_code=?, ended_at=? WHERE task_id=? AND turn_id=1",
                    (st, json.dumps(summary, ensure_ascii=False), spec.get("error_code"), time.time(), child_tid),
                )
                conn.execute(
                    "UPDATE tasks SET worker_id=?, account_id=?, driver=?, model_id=?, session_id=? WHERE task_id=?",
                    (wid, acfg.account_id, acfg.driver, wcfg.model, spec.get("session_id"), child_tid),
                )

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def _dispatch_popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and "agent_broker.cli" in cmd and "run" in cmd:
            return _FakeChildProc(cmd, **kwargs)
        return orig_popen(cmd, *args, **kwargs)

    monkeypatch.setattr("agent_broker.runner.subprocess.Popen", _dispatch_popen)

    # Case 1: Both routes succeed -> status=completed, 2 attributed reports, child tasks hidden from list_tasks
    scenario.clear()
    scenario["codex_acc01"] = {"status": "completed", "conclusion": "Codex found 0 P0", "session_id": "s-cdx"}
    scenario["minimax_acc01"] = {"status": "completed", "conclusion": "MiniMax found 1 P2", "session_id": "s-mmx"}
    t1 = svc.create_task(role="review", prompt="Review plan", workdir=str(repo), title="Plan review")
    res1 = svc.run_turn(t1["task_id"], 1)
    assert res1["status"] == "completed"
    dr1 = res1["summary"]["dual_review"]
    assert dr1["mode"] == "dual"
    assert dr1["succeeded_routes"] == 2
    assert dr1["failed_routes"] == 0
    assert dr1["partial_failure"] is False
    assert dr1["models"] == ["gpt-6.2-sol", "MiniMax-M4"]
    assert len(res1["summary"]["reports"]) == 2
    concl1 = res1["summary"]["conclusion"]
    assert "双路审核" in concl1
    assert "gpt-6.2-sol (codex_acc01)" in concl1
    assert "MiniMax-M4 (minimax_acc01)" in concl1
    assert "Codex found 0 P0" in concl1
    assert "MiniMax found 1 P2" in concl1
    # Parent-only in list_tasks
    listed_ids = [t["task_id"] for t in svc.db.list_tasks()]
    assert listed_ids == [t1["task_id"]]

    # Case 2: 1 succeeds + 1 fails -> still returns completed, WITH prominent failure notice!
    scenario.clear()
    scenario["codex_acc01"] = {"status": "completed", "conclusion": "Codex OK report", "session_id": "s-cdx2"}
    scenario["minimax_acc01"] = {"status": "failed", "conclusion": "quota hit", "error_code": "quota_exceeded"}
    t2 = svc.create_task(role="review", prompt="Review plan 2", workdir=str(repo))
    res2 = svc.run_turn(t2["task_id"], 1)
    assert res2["status"] == "completed"
    dr2 = res2["summary"]["dual_review"]
    assert dr2["succeeded_routes"] == 1
    assert dr2["failed_routes"] == 1
    assert dr2["partial_failure"] is True
    assert "MiniMax-M4" in (dr2["notice"] or "")
    assert "⚠️ 注意：" in res2["summary"]["conclusion"]
    assert "Codex OK report" in res2["summary"]["conclusion"]
    assert "本路审核失败" in res2["summary"]["conclusion"]

    # Case 3: Both fail -> overall failed
    scenario.clear()
    scenario["codex_acc01"] = {"status": "failed", "conclusion": "err1", "error_code": "timeout"}
    scenario["minimax_acc01"] = {"status": "failed", "conclusion": "err2", "error_code": "quota_exceeded"}
    t3 = svc.create_task(role="review", prompt="Review plan 3", workdir=str(repo))
    res3 = svc.run_turn(t3["task_id"], 1)
    assert res3["status"] == "failed"
    assert res3["summary"]["dual_review"]["succeeded_routes"] == 0

    # Case 4: Patch-bound code_review gate requires BOTH routes approved; 1 approved + 1 failed -> FAILED verdict
    src_tid, _ = svc.db.create_task(
        role="implement", mode="write", prompt="impl", repo_root=str(repo), workdir=str(repo), target_branch="main", base_oid="abc"
    )
    art = tmp_path / "art"
    art.mkdir()
    (art / "patch.diff").write_text("diff\n", encoding="utf-8")
    (art / "manifest.json").write_text("{}\n", encoding="utf-8")
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE turns SET status='completed', patch_sha256='sha123', artifact_dir=? WHERE task_id=? AND turn_id=1",
            (str(art), src_tid),
        )
    scenario.clear()
    scenario["codex_acc01"] = {"status": "completed", "conclusion": "LGTM", "verdict": "approved"}
    scenario["minimax_acc01"] = {"status": "failed", "conclusion": "timeout", "error_code": "timeout"}
    t4 = svc.create_task(role="code_review", prompt="Review patch", workdir=str(repo), source_task_id=src_tid, source_turn_id=1)
    res4 = svc.run_turn(t4["task_id"], 1)
    assert res4["status"] == "completed"
    assert res4["summary"]["review_verdict"] == ReviewVerdict.FAILED.value

    # Both approved -> APPROVED
    scenario["minimax_acc01"] = {"status": "completed", "conclusion": "LGTM2", "verdict": "approved"}
    t5 = svc.create_task(role="code_review", prompt="Review patch 2", workdir=str(repo), source_task_id=src_tid, source_turn_id=1)
    res5 = svc.run_turn(t5["task_id"], 1)
    assert res5["status"] == "completed"
    assert res5["summary"]["review_verdict"] == ReviewVerdict.APPROVED.value
    with svc.db.readonly() as conn:
        revs = conn.execute("SELECT review_task_id, verdict FROM reviews WHERE source_task_id=?", (src_tid,)).fetchall()
    # Only parent review tasks (t4, t5) ever wrote rows to `reviews` — ZERO child rows!
    assert {r["review_task_id"]: r["verdict"] for r in revs} == {
        t4["task_id"]: "failed",
        t5["task_id"]: "approved",
    }
