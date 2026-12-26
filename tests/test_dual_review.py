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
    for rep in res1["summary"]["reports"]:
        assert "conclusion" not in rep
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
    for rep in res2["summary"]["reports"]:
        assert "conclusion" not in rep

    # Case 3: Both fail -> overall failed
    scenario.clear()
    scenario["codex_acc01"] = {"status": "failed", "conclusion": "err1", "error_code": "timeout"}
    scenario["minimax_acc01"] = {"status": "failed", "conclusion": "err2", "error_code": "quota_exceeded"}
    t3 = svc.create_task(role="review", prompt="Review plan 3", workdir=str(repo))
    res3 = svc.run_turn(t3["task_id"], 1)
    assert res3["status"] == "failed"
    assert res3["summary"]["dual_review"]["succeeded_routes"] == 0
    for rep in res3["summary"]["reports"]:
        assert "conclusion" not in rep
    assert "err1" in res3["summary"]["conclusion"]
    assert "err2" in res3["summary"]["conclusion"]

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


def test_dual_plan_review_child_prompts_reply_convergence_partial_failure_and_single_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from agent_broker.adapters.base import LaunchPlan, ParsedTurnResult
    from agent_broker.proc import compute_cred_fingerprint
    from agent_broker.plan_review import (
        PLAN_BODY_END_MARKER,
        SINGLE_LANE_CONFIG_SINGLE,
        SINGLE_LANE_EXPLICIT_WORKER,
        SINGLE_LANE_POOL_DEGRADED,
        SINGLE_LANE_STICKY_RESUME,
        is_plan_review_converged,
    )

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    plan = repo / "wip" / "t2_dual" / "plan.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(f"# T2 Dual Plan\n\nBody v1.\n{PLAN_BODY_END_MARKER}\n## 评审记录\n", encoding="utf-8")
    subprocess.run(["git", "add", "wip/t2_dual/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add plan"], cwd=repo, check=True)

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(_build_review_cfg(tmp_path)), encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    policy_path = tmp_path / "review_policy.yaml"
    policy_path.write_text("fanout: 2\n", encoding="utf-8")
    monkeypatch.delenv("AGENT_BROKER_REVIEW_POLICY", raising=False)

    svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")
    cfg_loaded, _ = svc.load_config()
    now = time.time()

    def _seed_worker(aid: str, drv: str, sub: str, used_7d: float) -> None:
        sh = compute_subject_hash(sub)
        sc = make_quota_scope_id(drv, sh, "default")
        svc.db.commit_probe_snapshot(
            cfg_loaded,
            aid,
            sub,
            None,
            probe_seq=int(time.time() * 1000) % 1000000,
            probe_started_at=now - 2,
            snapshots=[
                QuotaSnapshot(
                    quota_scope_id=sc,
                    driver=drv,
                    bucket="default",
                    windows={"7d": WindowUsage("7d", used_7d, now + 5 * 86400, required=True)},
                    ordinary_usage_allowed=True,
                    probe_started_at=now - 2,
                    observed_at=now - 1,
                    source="test",
                )
            ],
            now=now,
        )

    _seed_worker("codex_acc01", "codex", "codex@example.com", 10.0)
    _seed_worker("minimax_acc01", "minimax", "minimax:abc@api.minimaxi.com", 10.0)
    monkeypatch.setattr(svc, "refresh_quotas", lambda *a, **kw: {"refreshed": [], "skipped": True})

    captured_prompts: list[tuple[str, str]] = []
    lane_behavior: dict[str, dict[str, Any]] = {}

    class _MockAdapter:
        def __init__(self, driver_id: str) -> None:
            self.driver_id = driver_id
            self.declared_buckets = frozenset({"default"})

        def probe_quota(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

        def prepare_pinned_execution(
            self,
            driver: Any,
            account: Any,
            worker: Any,
            role_mode: Any,
            workdir: Path,
            prompt: str,
            attempt_id: str,
            pin_dir: Path,
            *,
            session_id: str | None = None,
            repo_root: Path | None = None,
        ) -> LaunchPlan:
            captured_prompts.append((worker.worker_id, prompt))
            spec = lane_behavior[worker.worker_id]
            payload = json.dumps(spec, ensure_ascii=False)
            env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.environ.get("PYTHONPATH", "")}
            return LaunchPlan(
                cmd=[sys.executable, "-c", f"import sys; sys.stdout.write({payload!r})"],
                cwd=str(workdir),
                env=env,
                cred_paths=[],
                expected_cred_fingerprint=compute_cred_fingerprint([]),
                pinned_dir=str(pin_dir),
            )

        def parse_turn_output(
            self,
            stdout_text: str,
            stderr_text: str,
            exit_code: int,
            expected_model: str,
            extra_forbidden: tuple[str, ...] = (),
            *,
            is_code_review: bool = False,
            allow_fable: bool = False,
        ) -> ParsedTurnResult:
            spec = json.loads(stdout_text)
            if not spec.get("ok", True):
                return ParsedTurnResult(
                    ok=False,
                    summary_text=spec.get("summary", "lane failed"),
                    session_id=spec.get("session_id"),
                    resolved_model=expected_model,
                    error_code=ErrorCode(spec.get("error_code", "task_failed")),
                )
            reply = spec["reply"]
            return ParsedTurnResult(
                ok=True,
                summary_text=reply[:4000],
                session_id=spec.get("session_id"),
                resolved_model=expected_model,
                final_reply_text=reply,
            )

    svc.registry.register(_MockAdapter("codex"))
    svc.registry.register(_MockAdapter("minimax"))

    orig_popen = subprocess.Popen

    class _InProcessChildRunner:
        def __init__(self, cmd: list[str]) -> None:
            self.pid = os.getpid()
            child_tid = cmd[cmd.index("run") + 1]
            wid = cmd[cmd.index("--worker") + 1]
            svc.run_turn(child_tid, 1, worker=wid)

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def _dispatch_popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and "agent_broker.cli" in cmd and "run" in cmd:
            return _InProcessChildRunner(cmd)
        return orig_popen(cmd, *args, **kwargs)

    monkeypatch.setattr("agent_broker.runner.subprocess.Popen", _dispatch_popen)

    # --- Case 1: Dual review turn 1 (one 0/0, one P1=1 -> not converged), then real reply_task turn 2 (both 0/0 -> converged) ---
    ok_reply = "Looks clean.\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用 多做=没有"
    p1_reply = "Found 1 P1.\nPLAN_REVIEW_RESULT P0=0 P1=1 P2=0 同类问题=有 根源消灭=有 多做=没有"
    lane_behavior["codex_acc01"] = {"ok": True, "reply": ok_reply, "session_id": "cx-s1"}
    lane_behavior["minimax_acc01"] = {"ok": True, "reply": p1_reply, "session_id": "mm-s1"}

    t_dual = svc.create_task(
        role="plan_review",
        prompt="Review part 2",
        workdir=str(repo),
        plan_path="wip/t2_dual/plan.md",
        plan_part=2,
    )
    tid_dual = t_dual["task_id"]
    res1 = svc.run_turn(tid_dual, 1)
    assert res1["status"] == "completed"

    # Both dual-lane child tasks MUST have received actual path, part 2, both mandatory questions, and result line format
    assert len(captured_prompts) == 2
    for wid, full_p in captured_prompts:
        assert str(plan.resolve()) in full_p, wid
        assert "第 2 部分" in full_p, wid
        assert "同类问题" in full_p and "根源消灭" in full_p and "不适用" in full_p, wid
        assert "PLAN_REVIEW_RESULT" in full_p, wid
        assert "### Review Evidence Standard (Mandatory for P0/P1)" in full_p, wid

    # Child tasks NEVER create rows in plan_reviews
    with svc.db.readonly() as conn:
        all_pr = conn.execute("SELECT review_task_id, review_turn_id FROM plan_reviews").fetchall()
    assert [(r["review_task_id"], r["review_turn_id"]) for r in all_pr] == [(tid_dual, 1)]

    pr1 = svc.db.get_plan_review(tid_dual, 1)
    assert pr1 is not None
    assert pr1["review_mode"] == "dual"
    assert pr1["single_lane_reason"] is None
    assert pr1["status"] == "not_converged"
    assert pr1["converged"] == 0
    assert is_plan_review_converged(pr1) is False

    # Reply turn 2 on dual parent -> still runs dual; both 0/0 -> converged!
    captured_prompts.clear()
    lane_behavior["codex_acc01"] = {"ok": True, "reply": ok_reply, "session_id": "cx-s2"}
    lane_behavior["minimax_acc01"] = {"ok": True, "reply": ok_reply, "session_id": "mm-s2"}
    svc.reply_task(tid_dual, expected_turn_id=1, prompt="Round 2 after fixing P1")
    res2 = svc.run_turn(tid_dual, 2)
    assert res2["status"] == "completed"
    assert len(captured_prompts) == 2
    pr2 = svc.db.get_plan_review(tid_dual, 2)
    assert pr2 is not None
    assert pr2["review_mode"] == "dual"
    assert pr2["single_lane_reason"] is None
    assert pr2["status"] == "converged"
    assert pr2["converged"] == 1
    assert is_plan_review_converged(pr2) is True

    # Reply turn 3: one lane 0/0, other lane fails -> keeps successful report, round NOT converged
    lane_behavior["codex_acc01"] = {"ok": True, "reply": ok_reply, "session_id": "cx-s3"}
    lane_behavior["minimax_acc01"] = {"ok": False, "summary": "timeout", "error_code": "timeout"}
    svc.reply_task(tid_dual, expected_turn_id=2, prompt="Round 3 partial failure")
    res3 = svc.run_turn(tid_dual, 3)
    assert res3["status"] == "completed"
    assert "Looks clean." in res3["summary"]["conclusion"]
    pr3 = svc.db.get_plan_review(tid_dual, 3)
    assert pr3 is not None
    assert pr3["review_mode"] == "dual"
    assert pr3["status"] == "not_converged"
    assert pr3["converged"] == 0

    # --- Case 2: Dual parent turn 1 auto-degrades (only codex left) -> pool_degraded;
    #             reply_task turn 2 reuses single session -> sticky_single_resume (NEVER explicit_worker!) ---
    _seed_worker("minimax_acc01", "minimax", "minimax:abc@api.minimaxi.com", 100.0)
    lane_behavior["codex_acc01"] = {"ok": True, "reply": ok_reply, "session_id": "cx-deg-sess"}
    t_deg = svc.create_task(
        role="plan_review", prompt="Degraded dual", workdir=str(repo), plan_path="wip/t2_dual/plan.md", plan_part=2
    )
    res_deg1 = svc.run_turn(t_deg["task_id"], 1)
    assert res_deg1["summary"]["dual_review"]["mode"] == "single_degraded"
    assert len(res_deg1["summary"]["reports"]) == 1
    assert "conclusion" not in res_deg1["summary"]["reports"][0]
    assert "双路审核（自动降级单路）" in res_deg1["summary"]["conclusion"]
    assert "Looks clean." in res_deg1["summary"]["conclusion"]
    pr_deg1 = svc.db.get_plan_review(t_deg["task_id"], 1)
    assert pr_deg1 is not None
    assert pr_deg1["review_mode"] == "single"
    assert pr_deg1["single_lane_reason"] == SINGLE_LANE_POOL_DEGRADED
    assert pr_deg1["status"] == "converged" and pr_deg1["converged"] == 1

    # Verify turn 1 left requested_worker + session_id on the task, yet turn 2 MUST record sticky_single_resume!
    deg_task, _ = svc.db.get_task_and_turn(t_deg["task_id"], 1)
    assert deg_task["requested_worker"] == "codex_acc01"
    assert deg_task["session_id"] == "cx-deg-sess"

    svc.reply_task(t_deg["task_id"], expected_turn_id=1, prompt="Round 2 after degraded turn 1")
    svc.run_turn(t_deg["task_id"], 2)
    pr_deg2 = svc.db.get_plan_review(t_deg["task_id"], 2)
    assert pr_deg2 is not None
    assert pr_deg2["review_mode"] == "single"
    assert pr_deg2["single_lane_reason"] == SINGLE_LANE_STICKY_RESUME
    assert pr_deg2["status"] == "converged" and pr_deg2["converged"] == 1

    # --- Case 3: Explicit worker on turn 1 -> explicit_worker ---
    _seed_worker("minimax_acc01", "minimax", "minimax:abc@api.minimaxi.com", 10.0)
    t_exp = svc.create_task(
        role="plan_review",
        prompt="Explicit codex",
        workdir=str(repo),
        worker="codex_acc01",
        plan_path="wip/t2_dual/plan.md",
        plan_part=1,
    )
    svc.run_turn(t_exp["task_id"], 1)
    pr_exp = svc.db.get_plan_review(t_exp["task_id"], 1)
    assert pr_exp is not None
    assert pr_exp["review_mode"] == "single"
    assert pr_exp["single_lane_reason"] == SINGLE_LANE_EXPLICIT_WORKER
    assert pr_exp["status"] == "converged" and pr_exp["converged"] == 1

    # --- Case 4: Config fanout=1 -> config_single on turn 1, sticky_single_resume on reply turn 2 ---
    policy_path.write_text("fanout: 1\n", encoding="utf-8")
    t_cfg1 = svc.create_task(
        role="plan_review",
        prompt="Config single",
        workdir=str(repo),
        plan_path="wip/t2_dual/plan.md",
        plan_part=1,
    )
    svc.run_turn(t_cfg1["task_id"], 1)
    pr_cfg1 = svc.db.get_plan_review(t_cfg1["task_id"], 1)
    assert pr_cfg1 is not None
    assert pr_cfg1["review_mode"] == "single"
    assert pr_cfg1["single_lane_reason"] == SINGLE_LANE_CONFIG_SINGLE
    assert pr_cfg1["status"] == "converged" and pr_cfg1["converged"] == 1

    svc.reply_task(t_cfg1["task_id"], expected_turn_id=1, prompt="Single parent round 2")
    svc.run_turn(t_cfg1["task_id"], 2)
    pr_cfg2 = svc.db.get_plan_review(t_cfg1["task_id"], 2)
    assert pr_cfg2 is not None
    assert pr_cfg2["review_mode"] == "single"
    assert pr_cfg2["single_lane_reason"] == SINGLE_LANE_STICKY_RESUME
    assert pr_cfg2["status"] == "converged" and pr_cfg2["converged"] == 1


def test_t11_dual_review_turn2_first_declaration_followup_invalid_and_legacy_no_decl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T11 dual review: legacy no-decl, turn 2 first-time fixed-line decl, follow-up malformed decl, deleted file, turn 1 malformed."""
    import sys

    from agent_broker.adapters.base import LaunchPlan, ParsedTurnResult
    from agent_broker.plan_review import PLAN_BODY_END_MARKER, is_plan_review_converged
    from agent_broker.proc import compute_cred_fingerprint

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    plan = repo / "wip" / "t11_dual" / "plan.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(f"# T11 Dual Plan\n\nBody.\n{PLAN_BODY_END_MARKER}\n## 评审记录\n", encoding="utf-8")
    subprocess.run(["git", "add", "wip/t11_dual/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add plan"], cwd=repo, check=True)

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(_build_review_cfg(tmp_path)), encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    (tmp_path / "review_policy.yaml").write_text("fanout: 2\n", encoding="utf-8")
    monkeypatch.delenv("AGENT_BROKER_REVIEW_POLICY", raising=False)

    svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")
    cfg_loaded, _ = svc.load_config()
    now = time.time()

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

    captured_prompts: list[tuple[str, str]] = []
    ok_reply = "Looks clean.\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用 多做=没有"
    lane_reply: dict[str, str] = {"codex_acc01": ok_reply, "minimax_acc01": ok_reply}

    class _MockAdapter:
        def __init__(self, driver_id: str) -> None:
            self.driver_id = driver_id
            self.declared_buckets = frozenset({"default"})

        def probe_quota(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

        def prepare_pinned_execution(
            self,
            driver: Any,
            account: Any,
            worker: Any,
            role_mode: Any,
            workdir: Path,
            prompt: str,
            attempt_id: str,
            pin_dir: Path,
            *,
            session_id: str | None = None,
            repo_root: Path | None = None,
        ) -> LaunchPlan:
            captured_prompts.append((worker.worker_id, prompt))
            payload = json.dumps({"reply": lane_reply[worker.worker_id]}, ensure_ascii=False)
            env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.environ.get("PYTHONPATH", "")}
            return LaunchPlan(
                cmd=[sys.executable, "-c", f"import sys; sys.stdout.write({payload!r})"],
                cwd=str(workdir),
                env=env,
                cred_paths=[],
                expected_cred_fingerprint=compute_cred_fingerprint([]),
                pinned_dir=str(pin_dir),
            )

        def parse_turn_output(
            self,
            stdout_text: str,
            stderr_text: str,
            exit_code: int,
            expected_model: str,
            extra_forbidden: tuple[str, ...] = (),
            *,
            is_code_review: bool = False,
            allow_fable: bool = False,
        ) -> ParsedTurnResult:
            reply = json.loads(stdout_text)["reply"]
            return ParsedTurnResult(
                ok=True,
                summary_text=reply[:4000],
                session_id=None,
                resolved_model=expected_model,
                final_reply_text=reply,
            )

    svc.registry.register(_MockAdapter("codex"))
    svc.registry.register(_MockAdapter("minimax"))

    orig_popen = subprocess.Popen

    class _InProcessChildRunner:
        def __init__(self, cmd: list[str]) -> None:
            self.pid = os.getpid()
            child_tid = cmd[cmd.index("run") + 1]
            wid = cmd[cmd.index("--worker") + 1]
            svc.run_turn(child_tid, 1, worker=wid)

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def _dispatch_popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and "agent_broker.cli" in cmd and "run" in cmd:
            return _InProcessChildRunner(cmd)
        return orig_popen(cmd, *args, **kwargs)

    monkeypatch.setattr("agent_broker.runner.subprocess.Popen", _dispatch_popen)

    # 1) Turn 1: legacy plan_review without formal params and without fixed lines -> runs cleanly, no plan section
    t = svc.create_task(role="plan_review", prompt="Initial freeform discussion", workdir=str(repo))
    tid = t["task_id"]
    res1 = svc.run_turn(tid, 1)
    assert res1["status"] == "completed"
    assert len(captured_prompts) == 2
    for _, full_p in captured_prompts:
        assert "Plan Review Target & Mandatory Result Format" not in full_p
    assert svc.db.get_plan_review(tid, 1) is None
    assert "plan_review" not in res1["summary"]

    # 2) Turn 2: FIRST-TIME fixed-line plan declaration on dual follow-up -> BOTH children get plan prompt & converge!
    captured_prompts.clear()
    svc.reply_task(
        tid,
        expected_turn_id=1,
        prompt="现在正式按计划送审：\n计划路径：wip/t11_dual/plan.md\n审核部分：2",
    )
    assert svc.db.get_plan_review(tid, 2) is None
    res2 = svc.run_turn(tid, 2)
    assert res2["status"] == "completed"
    assert len(captured_prompts) == 2
    for wid, full_p in captured_prompts:
        assert str(plan.resolve()) in full_p, wid
        assert "第 2 部分" in full_p, wid
        assert "同类问题" in full_p and "根源消灭" in full_p, wid
        assert "PLAN_REVIEW_RESULT" in full_p, wid
    pr2 = svc.db.get_plan_review(tid, 2)
    assert pr2 is not None
    assert pr2["review_mode"] == "dual"
    assert pr2["status"] == "converged"
    assert pr2["converged"] == 1
    assert is_plan_review_converged(pr2) is True
    assert res2["summary"]["plan_review"]["converged"] is True

    # 3) Turn 3: Follow-up writes malformed declaration (two plans), BOTH lanes output P0=0 P1=0 ->
    #    NEITHER child gets plan prompt, NEITHER child parses plan_review_lane, parent writes invalid_declaration
    #    converged=False + plan_review_notice, and DB row stays invalid_declaration!
    captured_prompts.clear()
    svc.reply_task(
        tid,
        expected_turn_id=2,
        prompt="计划路径：wip/t11_dual/plan.md\n计划路径：wip/second/plan.md\n审核部分：2",
    )
    res3 = svc.run_turn(tid, 3)
    assert res3["status"] == "completed"
    assert len(captured_prompts) == 2
    for wid, full_p in captured_prompts:
        assert "Plan Review Target & Mandatory Result Format" not in full_p, wid
    for rep in res3["summary"]["reports"]:
        assert rep.get("plan_review_lane") is None
    assert res3["summary"]["plan_review"]["status"] == "invalid_declaration"
    assert res3["summary"]["plan_review"]["converged"] is False
    assert res3["summary"]["plan_review"]["reason"]
    assert res3["summary"]["plan_review_notice"] == res3["summary"]["plan_review"]["reason"]
    pr3 = svc.db.get_plan_review(tid, 3)
    assert pr3 is not None
    assert pr3["status"] == "invalid_declaration"
    assert pr3["converged"] == 0
    latest_after_3 = svc.db.get_latest_plan_review_for_plan(str(repo.resolve()), "wip/t11_dual/plan.md", 2)
    assert latest_after_3 is not None
    assert latest_after_3["review_turn_id"] == 3
    assert is_plan_review_converged(latest_after_3) is False

    # 4) Turn 4: Plan file deleted before reply_task -> reply_task succeeds, dual run records plan_file_missing
    captured_prompts.clear()
    plan.unlink()
    svc.reply_task(tid, expected_turn_id=3, prompt="再审一轮")
    res4 = svc.run_turn(tid, 4)
    assert res4["status"] == "completed"
    assert len(captured_prompts) == 2
    for wid, full_p in captured_prompts:
        assert "Plan Review Target & Mandatory Result Format" not in full_p, wid
    assert res4["summary"]["plan_review"]["status"] == "plan_file_missing"
    assert res4["summary"]["plan_review"]["converged"] is False
    assert res4["summary"]["plan_review_notice"] == res4["summary"]["plan_review"]["reason"]
    pr4 = svc.db.get_plan_review(tid, 4)
    assert pr4 is not None
    assert pr4["status"] == "plan_file_missing"
    assert pr4["converged"] == 0

    # 5) Turn 1 dual review with malformed declaration (no prior binding) -> runs cleanly, zero DB rows, notice set
    captured_prompts.clear()
    t_bad1 = svc.create_task(
        role="plan_review",
        prompt="计划路径：wip/nonexistent/plan.md\n审核部分：2",
        workdir=str(repo),
    )
    res_bad1 = svc.run_turn(t_bad1["task_id"], 1)
    assert res_bad1["status"] == "completed"
    assert svc.db.get_plan_review(t_bad1["task_id"], 1) is None
    assert res_bad1["summary"]["plan_review"]["status"] == "invalid_declaration"
    assert res_bad1["summary"]["plan_review"]["converged"] is False
    assert res_bad1["summary"]["plan_review_notice"] == res_bad1["summary"]["plan_review"]["reason"]


def test_dual_part2_review_blocks_when_overdo_is_yes_or_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P34 / T34：两路审第 2 部分时，任一路答 多做=有 或漏答 多做，本轮不收敛；两路都答 多做=没有 才收敛。"""
    import sys

    from agent_broker.adapters.base import LaunchPlan, ParsedTurnResult
    from agent_broker.plan_review import PLAN_BODY_END_MARKER, is_plan_review_converged
    from agent_broker.proc import compute_cred_fingerprint

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    plan = repo / "wip" / "p34_dual" / "plan.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(f"# P34 Dual Plan\n\n{PLAN_BODY_END_MARKER}\n", encoding="utf-8")
    subprocess.run(["git", "add", "wip/p34_dual/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add plan"], cwd=repo, check=True)

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(_build_review_cfg(tmp_path)), encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    (tmp_path / "review_policy.yaml").write_text("fanout: 2\n", encoding="utf-8")
    monkeypatch.delenv("AGENT_BROKER_REVIEW_POLICY", raising=False)

    svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")
    cfg_loaded, _ = svc.load_config()
    now = time.time()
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

    ok_p2 = "No overdoing.\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用 多做=没有"
    overdo_yes = "Added extra step.\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用 多做=有"
    missing_overdo = "Old format.\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用"
    lane_reply: dict[str, str] = {"codex_acc01": ok_p2, "minimax_acc01": overdo_yes}
    captured: list[tuple[str, str]] = []

    class _MockAdapter:
        def __init__(self, driver_id: str) -> None:
            self.driver_id = driver_id
            self.declared_buckets = frozenset({"default"})

        def probe_quota(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

        def prepare_pinned_execution(
            self,
            driver: Any,
            account: Any,
            worker: Any,
            role_mode: Any,
            workdir: Path,
            prompt: str,
            attempt_id: str,
            pin_dir: Path,
            *,
            session_id: str | None = None,
            repo_root: Path | None = None,
        ) -> LaunchPlan:
            captured.append((worker.worker_id, prompt))
            payload = json.dumps({"reply": lane_reply[worker.worker_id]}, ensure_ascii=False)
            env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.environ.get("PYTHONPATH", "")}
            return LaunchPlan(
                cmd=[sys.executable, "-c", f"import sys; sys.stdout.write({payload!r})"],
                cwd=str(workdir),
                env=env,
                cred_paths=[],
                expected_cred_fingerprint=compute_cred_fingerprint([]),
                pinned_dir=str(pin_dir),
            )

        def parse_turn_output(
            self,
            stdout_text: str,
            stderr_text: str,
            exit_code: int,
            expected_model: str,
            extra_forbidden: tuple[str, ...] = (),
            *,
            is_code_review: bool = False,
            allow_fable: bool = False,
        ) -> ParsedTurnResult:
            reply = json.loads(stdout_text)["reply"]
            return ParsedTurnResult(
                ok=True,
                summary_text=reply[:4000],
                session_id=None,
                resolved_model=expected_model,
                final_reply_text=reply,
            )

    svc.registry.register(_MockAdapter("codex"))
    svc.registry.register(_MockAdapter("minimax"))

    orig_popen = subprocess.Popen

    class _InProcessChildRunner:
        def __init__(self, cmd: list[str]) -> None:
            self.pid = os.getpid()
            child_tid = cmd[cmd.index("run") + 1]
            wid = cmd[cmd.index("--worker") + 1]
            svc.run_turn(child_tid, 1, worker=wid)

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def _dispatch_popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and "agent_broker.cli" in cmd and "run" in cmd:
            return _InProcessChildRunner(cmd)
        return orig_popen(cmd, *args, **kwargs)

    monkeypatch.setattr("agent_broker.runner.subprocess.Popen", _dispatch_popen)

    t = svc.create_task(
        role="plan_review",
        prompt="审第 2 部分",
        workdir=str(repo),
        plan_path="wip/p34_dual/plan.md",
        plan_part=2,
    )
    tid = t["task_id"]

    # Turn 1: one lane answers 多做=有 -> NOT converged
    res1 = svc.run_turn(tid, 1)
    assert res1["status"] == "completed"
    assert len(captured) == 2 and all("多做=<有|没有>" in p for _w, p in captured)
    pr1 = svc.db.get_plan_review(tid, 1)
    assert pr1 is not None and pr1["status"] == "not_converged" and not is_plan_review_converged(pr1)
    assert "多做=有" in str(pr1["reason"])

    # Turn 2: one lane omits 多做 -> NOT converged (invalid_result_format)
    lane_reply["minimax_acc01"] = missing_overdo
    svc.reply_task(tid, expected_turn_id=1, prompt="第 2 轮复审")
    res2 = svc.run_turn(tid, 2)
    assert res2["status"] == "completed"
    pr2 = svc.db.get_plan_review(tid, 2)
    assert pr2 is not None and pr2["status"] == "not_converged" and not is_plan_review_converged(pr2)
    assert "多做" in str(pr2["reason"])

    # Turn 3: both lanes answer 多做=没有 -> converged
    lane_reply["minimax_acc01"] = ok_p2
    svc.reply_task(tid, expected_turn_id=2, prompt="第 3 轮复审")
    res3 = svc.run_turn(tid, 3)
    assert res3["status"] == "completed"
    pr3 = svc.db.get_plan_review(tid, 3)
    assert pr3 is not None and pr3["status"] == "converged" and is_plan_review_converged(pr3)
    lanes = res3["summary"]["plan_review"]["lanes"]
    assert len(lanes) == 2 and all(ln.get("overdo") == "没有" for ln in lanes)


def _run_cli_with_result(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    res: dict[str, Any],
    extra_args: list[str] | None = None,
) -> tuple[int, str]:
    import agent_broker.cli as cli_mod

    calls: list[tuple[Any, ...]] = []

    class _FakeSvc:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def run_turn(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            calls.append((args, kwargs))
            return res

    monkeypatch.setattr(cli_mod, "BrokerService", _FakeSvc)
    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    argv = ["run", "t-abc123", "1", *(extra_args or [])]
    rc = cli_mod.main(argv)
    return rc, capsys.readouterr().out


def test_cli_run_default_compact_receipt_omits_large_bodies(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    big_conclusion = "R" * 3000
    res: dict[str, Any] = {
        "task_id": "t-abc123",
        "turn_id": 1,
        "role": "review",
        "status": "completed",
        "apply_status": "pending",
        "worker_id": "codex_acc01",
        "model_id": "gpt-6.2-sol",
        "patch_sha256": "sha256:abc",
        "error_code": None,
        "summary": {
            "conclusion": big_conclusion,
            "diff_stat": "diff --git a/x b/x\n" + ("+" * 2000),
            "reports": [
                {"route_index": 1, "conclusion": "route-1-body"},
                {"route_index": 2, "conclusion": "route-2-body"},
            ],
            "review_verdict": "approved",
            "changed_files": ["src/a.py", "src/b.py"],
            "dual_review": {
                "mode": "dual",
                "succeeded_routes": 2,
                "failed_routes": 0,
                "degraded_to_single": False,
                "partial_failure": False,
                "models": ["gpt-6.2-sol", "MiniMax-M4"],
                "workers": ["codex_acc01", "minimax_acc01"],
                "notice": "heads up",
            },
            "session_context": {"next_step_recommendation": "start_new_task"},
            "plan_review": {
                "status": "converged",
                "converged": True,
                "reason": "no P0/P1",
                "lanes": [{"body": "x" * 500}],
            },
            "fallback_reason": "primary exhausted",
            "log_path": "/tmp/t-abc123.log",
        },
        "plan_review": {"status": "converged", "converged": True, "reason": "no P0/P1"},
    }
    rc, out = _run_cli_with_result(monkeypatch, capsys, res)
    assert rc == 0
    assert len(out.encode("utf-8")) < 1500
    receipt = json.loads(out)
    assert "conclusion" not in receipt
    assert "summary" not in receipt
    assert "diff_stat" not in receipt
    assert "reports" not in receipt
    assert "route-1-body" not in out
    assert big_conclusion[:100] not in out
    assert receipt["status"] == "completed"
    assert receipt["worker_id"] == "codex_acc01"
    assert receipt["model_id"] == "gpt-6.2-sol"
    assert receipt["review_verdict"] == "approved"
    assert receipt["changed_files_count"] == 2
    assert receipt["next_step_recommendation"] == "start_new_task"
    assert receipt["dual_review"] == {
        "mode": "dual",
        "succeeded_routes": 2,
        "failed_routes": 0,
        "degraded_to_single": False,
        "partial_failure": False,
        "models": ["gpt-6.2-sol", "MiniMax-M4"],
        "notice": "heads up",
    }
    assert receipt["plan_review"] == {"status": "converged", "converged": True, "reason": "no P0/P1"}
    assert receipt["fallback_reason"] == "primary exhausted"
    assert receipt["log_path"] == "/tmp/t-abc123.log"
    assert receipt["next_action"] == "call get_result(task_id) for full conclusion"


def test_cli_run_failed_compact_receipt_includes_capped_error_preview(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    res: dict[str, Any] = {
        "task_id": "t-abc123",
        "turn_id": 1,
        "role": "review",
        "status": "failed",
        "apply_status": "none",
        "worker_id": "codex_acc01",
        "model_id": "gpt-6.2-sol",
        "patch_sha256": None,
        "error_code": "task_failed",
        "summary": {
            "error": "E" * 900,
            "conclusion": "C" * 900,
            "dual_review": {
                "mode": "dual",
                "succeeded_routes": 0,
                "failed_routes": 2,
                "degraded_to_single": False,
                "partial_failure": False,
                "models": ["gpt-6.2-sol"],
            },
        },
    }
    rc, out = _run_cli_with_result(monkeypatch, capsys, res)
    assert rc == 1
    receipt = json.loads(out)
    preview = receipt["error_preview"]
    assert len(preview) <= 303
    assert preview == ("E" * 300) + "..."
    assert len(out.encode("utf-8")) < 1500
    assert "conclusion" not in receipt


def test_cli_run_failed_compact_receipt_uses_top_level_detail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    res: dict[str, Any] = {
        "task_id": "t-abc123",
        "turn_id": 1,
        "status": "failed",
        "error_code": "quota_blocked",
        "detail": "  quota blocked: peak blackout " + ("D" * 700) + "  ",
    }
    rc, out = _run_cli_with_result(monkeypatch, capsys, res)
    assert rc == 1
    receipt = json.loads(out)
    preview = receipt["error_preview"]
    assert preview.startswith("quota blocked: peak blackout ")
    assert preview.endswith("...")
    assert len(preview) <= 303
    assert receipt["error_code"] == "quota_blocked"
    assert "summary" not in receipt


def test_cli_run_failed_compact_receipt_uses_plain_string_summary(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    res: dict[str, Any] = {
        "task_id": "t-abc123",
        "turn_id": 1,
        "status": "failed",
        "error_code": "task_failed",
        "summary": "  plain failure reason " + ("S" * 700) + "  ",
    }
    rc, out = _run_cli_with_result(monkeypatch, capsys, res)
    assert rc == 1
    receipt = json.loads(out)
    preview = receipt["error_preview"]
    assert preview.startswith("plain failure reason ")
    assert preview.endswith("...")
    assert len(preview) <= 303
    assert "summary" not in receipt


def test_cli_run_full_prints_complete_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    res: dict[str, Any] = {
        "task_id": "t-abc123",
        "turn_id": 1,
        "role": "review",
        "status": "completed",
        "apply_status": "pending",
        "worker_id": "codex_acc01",
        "model_id": "gpt-6.2-sol",
        "patch_sha256": None,
        "error_code": None,
        "summary": {
            "conclusion": "FULL CONCLUSION BODY " + ("Z" * 3000),
            "diff_stat": "1 file changed",
        },
    }
    rc, out = _run_cli_with_result(monkeypatch, capsys, res, extra_args=["--full"])
    assert rc == 0
    parsed = json.loads(out)
    assert parsed == res
    assert parsed["summary"]["conclusion"] == res["summary"]["conclusion"]


# ---------------------------------------------------------------------------
# T35b: Step detail dual-lane review (convergence, reply_task, impl_questions, mid-review edits)
# ---------------------------------------------------------------------------

_T35B_DUAL_MAIN_PLAN = (
    "# 联合主计划\n\n"
    "状态：第 1 部分已通过。\n\n"
    "## 第 1 部分：目的、方向、逻辑步骤\n\n"
    "### 逻辑步骤\n\n"
    "1. 步骤一：建立解析层。输入：原始文本；输出：结构化结果。\n"
    "2. 步骤二：接入落库层。输入：结构化结果；输出：库记录。\n\n"
    "### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）\n\n"
    "- **P1** 口径 ｜ 使用者原话：「一步一份细节，不要多做。」 ｜ 第 1 步。\n\n"
    "<!-- plan-part1-end -->\n\n"
    "## 第 2 部分\n\n"
    "拆成独立步骤文件。\n\n"
    "<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->\n"
)


def _setup_t35b_dual_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    lane_reply: dict[str, str],
    on_prepare: Any = None,
) -> tuple[BrokerService, Path, list[tuple[str, str]]]:
    import sys
    from agent_broker.adapters.base import LaunchPlan, ParsedTurnResult
    from agent_broker.db import PLAN_GATE_ENABLED_FLAG_KEY, PLAN_GATE_REVIEW_SCHEME_FLAG_KEY
    from agent_broker.proc import compute_cred_fingerprint

    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(_build_review_cfg(tmp_path), sort_keys=False), encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    (tmp_path / "review_policy.yaml").write_text("fanout: 2\n", encoding="utf-8")
    monkeypatch.delenv("AGENT_BROKER_REVIEW_POLICY", raising=False)

    svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")
    cfg_loaded, _ = svc.load_config()
    now = time.time()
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

    with svc.db.immediate() as conn:
        for key, value in (
            (PLAN_GATE_ENABLED_FLAG_KEY, "1"),
            (PLAN_GATE_REVIEW_SCHEME_FLAG_KEY, "triple"),
        ):
            conn.execute(
                "INSERT OR REPLACE INTO runtime_flags(key, value, updated_at) VALUES (?, ?, ?)",
                (key, value, now),
            )

    captured: list[tuple[str, str]] = []

    class _MockAdapter:
        def __init__(self, driver_id: str) -> None:
            self.driver_id = driver_id
            self.declared_buckets = frozenset({"default"})

        def probe_quota(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

        def prepare_pinned_execution(
            self,
            driver: Any,
            account: Any,
            worker: Any,
            role_mode: Any,
            workdir: Path,
            prompt: str,
            attempt_id: str,
            pin_dir: Path,
            *,
            session_id: str | None = None,
            repo_root: Path | None = None,
        ) -> LaunchPlan:
            captured.append((worker.worker_id, prompt))
            if on_prepare is not None:
                on_prepare(worker.worker_id, prompt)
            payload = json.dumps({"reply": lane_reply[worker.worker_id]}, ensure_ascii=False)
            env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.environ.get("PYTHONPATH", "")}
            return LaunchPlan(
                cmd=[sys.executable, "-c", f"import sys; sys.stdout.write({payload!r})"],
                cwd=str(workdir),
                env=env,
                cred_paths=[],
                expected_cred_fingerprint=compute_cred_fingerprint([]),
                pinned_dir=str(pin_dir),
            )

        def parse_turn_output(
            self,
            stdout_text: str,
            stderr_text: str,
            exit_code: int,
            expected_model: str,
            extra_forbidden: tuple[str, ...] = (),
            *,
            is_code_review: bool = False,
            allow_fable: bool = False,
        ) -> ParsedTurnResult:
            reply = json.loads(stdout_text)["reply"]
            return ParsedTurnResult(
                ok=True,
                summary_text=reply[:4000],
                session_id=None,
                resolved_model=expected_model,
                final_reply_text=reply,
            )

    svc.registry.register(_MockAdapter("codex"))
    svc.registry.register(_MockAdapter("minimax"))

    orig_popen = subprocess.Popen

    class _InProcessChildRunner:
        def __init__(self, cmd: list[str]) -> None:
            self.pid = os.getpid()
            child_tid = cmd[cmd.index("run") + 1]
            wid = cmd[cmd.index("--worker") + 1]
            svc.run_turn(child_tid, 1, worker=wid)

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def _dispatch_popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and "agent_broker.cli" in cmd and "run" in cmd:
            return _InProcessChildRunner(cmd)
        return orig_popen(cmd, *args, **kwargs)

    monkeypatch.setattr("agent_broker.runner.subprocess.Popen", _dispatch_popen)
    return svc, repo, captured


def _seed_main_plan_part1_passed(
    svc: BrokerService,
    repo: Path,
    main_rel: str,
    main_path: Path,
    *,
    impl_question: str | None = None,
) -> None:
    from agent_broker import plan_text

    now = time.time()
    repo_root = str(repo.resolve())
    p1_sha = plan_text.part1_sha256(main_path.read_bytes())
    norm_sha = plan_text.body_norm_sha256(main_path.read_bytes())
    with svc.db.immediate() as conn:
        conn.execute(
            "INSERT INTO tasks(task_id, role, mode, repo_root, workdir, target_branch, base_oid, created_at, updated_at) "
            "VALUES ('t-main-p1', 'plan_review', 'read_only', ?, ?, 'main', 'abc', ?, ?)",
            (repo_root, repo_root, now, now),
        )
        conn.execute(
            "INSERT INTO turns(task_id, turn_id, prompt, status, created_at) VALUES ('t-main-p1', 1, 'p1', 'completed', ?)",
            (now,),
        )
        cur = conn.execute(
            "INSERT INTO plan_reviews(review_task_id, review_turn_id, plan_repo_root, plan_rel_path, plan_part, "
            "submitted_path, submitted_body_sha256, submitted_has_marker, scheme, status, converged, "
            "part1_sha256, body_norm_sha256, created_at, completed_at) "
            "VALUES ('t-main-p1', 1, ?, ?, 1, ?, 'p1raw', 1, 'triple', 'converged', 1, ?, ?, ?, ?)",
            (repo_root, main_rel, str(main_path.resolve()), p1_sha, norm_sha, now, now),
        )
        if impl_question is not None:
            conn.execute(
                "INSERT INTO plan_findings(review_id, source, kind, reason, must_fix, locator, status, created_at) "
                "VALUES (?, 'forward1', 'impl_question', ?, 0, 'impl:q1', 'open', ?)",
                (int(cur.lastrowid), impl_question, now),
            )


def test_t35b_dual_step_detail_review_converges_with_impl_questions_and_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Single-step dual review passes main plan impl_questions to both lanes, checks 多做=没有, and converges via reply_task."""
    from agent_broker import plan_text
    from agent_broker.plan_review import PLAN_BODY_END_MARKER, is_plan_review_converged

    ok_p2 = "Step looks clean.\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用 多做=没有"
    overdo_yes = "Step added extra guard.\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用 多做=有"
    lane_reply = {"codex_acc01": ok_p2, "minimax_acc01": overdo_yes}
    svc, repo, captured = _setup_t35b_dual_env(tmp_path, monkeypatch, lane_reply=lane_reply)

    main_rel = "wip/t35b_dual/plan.md"
    step_rel = "wip/t35b_dual/plan_steps/s1.md"
    main_path = repo / main_rel
    main_path.parent.mkdir(parents=True, exist_ok=True)
    main_path.write_text(_T35B_DUAL_MAIN_PLAN, encoding="utf-8")
    _seed_main_plan_part1_passed(
        svc, repo, main_rel, main_path, impl_question="确认解析失败时的错误提示是否包含正确写法"
    )

    step_path = repo / step_rel
    step_path.parent.mkdir(parents=True, exist_ok=True)
    step_path.write_text(
        f"主计划：{main_rel}\n逻辑步骤：1\n\n## 步骤一细节\n\n完成解析层。\n{PLAN_BODY_END_MARKER}\n",
        encoding="utf-8",
    )

    t = svc.create_task(
        role="plan_review",
        prompt="审步骤一细节",
        workdir=str(repo),
        plan_path=step_rel,
        plan_part=2,
    )
    tid = t["task_id"]
    assert t.get("plan_precheck", {}).get("ok") is True

    # Turn 1: both lanes get single-step scope + main plan impl_question; 多做=有 blocks convergence
    res1 = svc.run_turn(tid, 1)
    assert res1["status"] == "completed"
    assert len(captured) == 2
    for _w, p in captured:
        assert "只审本步" in p
        assert main_rel in p
        assert "原则快照" in p
        assert "多做=<有|没有>" in p
        assert "确认解析失败时的错误提示是否包含正确写法" in p
        assert "不属于本步的问题，写明归别的步骤即可，不挡本步。" in p
    pr1 = svc.db.get_plan_review(tid, 1)
    assert pr1 is not None and pr1["status"] == "not_converged" and not is_plan_review_converged(pr1)
    assert "多做=有" in str(pr1["reason"])

    # Turn 2 (reply_task): author updates step file, both lanes reply 多做=没有 -> converged
    step_path.write_text(
        f"主计划：{main_rel}\n逻辑步骤：1\n\n## 步骤一细节\n\n去掉多余检查，只做解析层。\n{PLAN_BODY_END_MARKER}\n",
        encoding="utf-8",
    )
    lane_reply["minimax_acc01"] = ok_p2
    svc.reply_task(tid, expected_turn_id=1, prompt="已去掉多做项，请复审")
    res2 = svc.run_turn(tid, 2)
    assert res2["status"] == "completed"
    pr2 = svc.db.get_plan_review(tid, 2)
    assert pr2 is not None and pr2["status"] == "converged" and is_plan_review_converged(pr2)
    assert pr2["part1_sha256"] == plan_text.logical_step_sha256(main_path.read_text(encoding="utf-8"), "1")
    lanes = res2["summary"]["plan_review"]["lanes"]
    assert len(lanes) == 2 and all(ln.get("overdo") == "没有" for ln in lanes)


def test_t35b_dual_step_detail_mid_review_edits_not_converged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Editing either step detail raw body or main plan's logical step during dual review settles as not_converged."""
    from agent_broker.plan_review import PLAN_BODY_END_MARKER, is_plan_review_converged

    ok_p2 = "All clear.\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用 多做=没有"
    lane_reply = {"codex_acc01": ok_p2, "minimax_acc01": ok_p2}
    edit_action: dict[str, Any] = {"fn": None}

    def _on_prepare(worker_id: str, _prompt: str) -> None:
        if worker_id == "codex_acc01" and edit_action["fn"] is not None:
            fn = edit_action["fn"]
            edit_action["fn"] = None
            fn()

    svc, repo, _captured = _setup_t35b_dual_env(
        tmp_path, monkeypatch, lane_reply=lane_reply, on_prepare=_on_prepare
    )

    main_rel = "wip/t35b_mid/plan.md"
    step_rel = "wip/t35b_mid/plan_steps/s1.md"
    main_path = repo / main_rel
    main_path.parent.mkdir(parents=True, exist_ok=True)
    main_path.write_text(_T35B_DUAL_MAIN_PLAN, encoding="utf-8")
    _seed_main_plan_part1_passed(svc, repo, main_rel, main_path)

    step_path = repo / step_rel
    step_path.parent.mkdir(parents=True, exist_ok=True)
    step_v1 = f"主计划：{main_rel}\n逻辑步骤：1\n\n## 步骤一细节\n\n初版。\n{PLAN_BODY_END_MARKER}\n"
    step_path.write_text(step_v1, encoding="utf-8")

    # Case A: step detail raw body modified mid-review -> not_converged
    t1 = svc.create_task(role="plan_review", prompt="审步骤一", workdir=str(repo), plan_path=step_rel, plan_part=2)
    edit_action["fn"] = lambda: step_path.write_text(step_v1.replace("初版", "审中改了"), encoding="utf-8")
    r1 = svc.run_turn(t1["task_id"], 1)
    assert r1["status"] == "completed"
    pr1 = svc.db.get_plan_review(t1["task_id"], 1)
    assert pr1 is not None and pr1["status"] == "not_converged" and not is_plan_review_converged(pr1)
    assert "Plan body changed during review" in str(pr1["reason"])

    # Case B: main plan's logical step 1 modified mid-review -> not_converged
    step_path.write_text(step_v1, encoding="utf-8")
    t2 = svc.create_task(role="plan_review", prompt="再审步骤一", workdir=str(repo), plan_path=step_rel, plan_part=2)
    edit_action["fn"] = lambda: main_path.write_text(
        _T35B_DUAL_MAIN_PLAN.replace("建立解析层", "审中改了主计划步骤一"), encoding="utf-8"
    )
    r2 = svc.run_turn(t2["task_id"], 1)
    assert r2["status"] == "completed"
    pr2 = svc.db.get_plan_review(t2["task_id"], 1)
    assert pr2 is not None and pr2["status"] == "not_converged" and not is_plan_review_converged(pr2)
    assert "changed during review" in str(pr2["reason"])
