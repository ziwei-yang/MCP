"""Tests for the three-lane plan review: routing, running, swapping models (plan T10).

No model is called: the drivers are replaced by a mock adapter and the lane
children run in the same process.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest
import yaml

from agent_broker.adapters.base import LaunchPlan, ParsedTurnResult
from agent_broker.config import DEFAULT_CONFIG_YAML
from agent_broker.models import ErrorCode, QuotaSnapshot, ReviewVerdict, WindowUsage
from agent_broker.proc import compute_cred_fingerprint
from agent_broker.router import compute_subject_hash, make_quota_scope_id
from agent_broker.runner import BrokerService

# The fake worker answers like the new taskbook asks: the snapshot item is
# answered with a plan quote, and the result line is there (plan 4.8).
OK_REPLY = (
    "看起来没问题。\n"
    'RULE_ANSWER {"id":"P1","verdict":"守住",'
    '"plan_quotes":["表达 ｜ 口径 ｜ 第一项口径。 ｜ 冲突。"]}\n'
    "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用"
)
P1_REPLY = "有一处 P1。\nPLAN_REVIEW_RESULT P0=0 P1=1 P2=0 同类问题=有 根源消灭=有"

PLAN_TEXT = (
    "# 计划标题\n"
    "\n"
    "状态：审核中。\n"
    "\n"
    "## 目的\n"
    "\n"
    "这一段是第 1 部分的正文。\n"
    "\n"
    "### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）\n"
    "\n"
    "- **P1** 表达 ｜ 口径 ｜ 第一项口径。 ｜ 冲突。\n"
    "\n"
    "<!-- plan-part1-end -->\n"
    "\n"
    "## 第 2 部分\n"
    "\n"
    "第 2 部分的正文。\n"
    "\n"
    "<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->\n"
)

SUBJECTS = {
    "agy_acc01": "agy@example.com",
    "claude_acc01": "claude@example.com",
    "claude_acc02": "claude2@example.com",
    "codex_acc01": "codex@example.com",
    "minimax_acc01": "minimax:abc@api.minimaxi.com",
    "glm_acc01": "glm:abc@open.bigmodel.cn",
    "deepseek_acc01": "deepseek:abc@api.deepseek.com",
}

DRIVERS = ("agy", "claude", "codex", "minimax", "glm", "deepseek")


def _build_cfg(tmp_path: Path) -> dict[str, Any]:
    d = yaml.safe_load(DEFAULT_CONFIG_YAML)
    d["drivers"]["claude"]["allowed_models"] = ["claude-opus-5-6"]
    d["drivers"]["minimax"] = {
        "binary": "claude",
        "enabled": True,
        "capabilities": ["read_only", "write"],
        "probe": {"enabled": True, "timeout_seconds": 6},
        "allowed_models": ["MiniMax-M4"],
    }
    d["drivers"]["glm"] = {
        "binary": "claude",
        "enabled": True,
        "capabilities": ["read_only", "write"],
        "probe": {"enabled": True, "timeout_seconds": 6},
        "allowed_models": ["glm-5.4[1m]"],
    }
    d["drivers"]["deepseek"] = {
        "binary": "claude",
        "enabled": True,
        "capabilities": ["read_only", "write"],
        "probe": {"enabled": True, "timeout_seconds": 6},
        "allowed_models": ["deepseek-v4-pro"],
    }
    d["accounts"]["claude_acc02"] = {
        "driver": "claude",
        "enabled": True,
        "label": "Anthropic 账户 02",
        "auth_isolation": {
            "mode": "isolated",
            "env": {"CLAUDE_CONFIG_DIR": str(tmp_path / "claude2")},
        },
    }
    d["accounts"]["minimax_acc01"] = {
        "driver": "minimax",
        "enabled": True,
        "label": "MiniMax",
        "auth_isolation": {"mode": "isolated", "env": {"MINIMAX_CONFIG_DIR": str(tmp_path / "mm")}},
    }
    d["accounts"]["glm_acc01"] = {
        "driver": "glm",
        "enabled": True,
        "label": "GLM",
        "auth_isolation": {"mode": "isolated", "env": {"GLM_CONFIG_DIR": str(tmp_path / "glm")}},
    }
    d["accounts"]["deepseek_acc01"] = {
        "driver": "deepseek",
        "enabled": True,
        "label": "DeepSeek",
        "auth_isolation": {"mode": "isolated", "env": {"DEEPSEEK_CONFIG_DIR": str(tmp_path / "ds")}},
    }
    d["workers"]["opus_acc01"]["model"] = "claude-opus-5-6"
    d["workers"]["opus_acc02"] = {
        "account": "claude_acc02",
        "quota_bucket": "default",
        "model": "claude-opus-5-6",
        "effort": "high",
        "enabled": True,
        "weight": 1.0,
    }
    d["workers"]["minimax_acc01"] = {
        "account": "minimax_acc01",
        "quota_bucket": "default",
        "model": "MiniMax-M4",
        "effort": "high",
        "enabled": True,
        "weight": 1.0,
    }
    d["workers"]["glm_acc01"] = {
        "account": "glm_acc01",
        "quota_bucket": "default",
        "model": "glm-5.4[1m]",
        "effort": "high",
        "enabled": True,
        "weight": 1.0,
    }
    d["workers"]["deepseek_acc01"] = {
        "account": "deepseek_acc01",
        "quota_bucket": "default",
        "model": "deepseek-v4-pro",
        "effort": "high",
        "enabled": True,
        "weight": 1.0,
    }
    d["pools"]["review"] = {
        "fallback_on_non_quota_error": False,
        "fallback_on_concurrency_full": False,
        "tiers": [
            {"name": "primary", "strategy": "remaining_weighted", "workers": ["opus_acc01", "neo_acc01"]},
            {
                "name": "secondary",
                "strategy": "remaining_weighted",
                "workers": ["opus_acc02", "minimax_acc01", "glm_acc01", "deepseek_acc01", "codex_acc01"],
                "announce_fallback": True,
            },
        ],
    }
    return d


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)


class _MockAdapter:
    """A driver that answers with a canned reply instead of calling a model."""

    def __init__(self, driver_id: str, behavior: dict[str, dict[str, Any]]) -> None:
        self.driver_id = driver_id
        self.declared_buckets = frozenset({"default", "gemini", "3p"})
        self._behavior = behavior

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
        spec = self._behavior.get(worker.worker_id, {"ok": True, "reply": OK_REPLY})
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
                summary_text=spec.get("summary", "这一路没跑成"),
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


def _setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    behavior: dict[str, dict[str, Any]],
    triple: bool = True,
    exam_lanes: dict[str, list[str]] | None = None,
) -> tuple[BrokerService, Path, Path, dict[str, list[str]]]:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    plan = repo / "wip" / "plan.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(PLAN_TEXT, encoding="utf-8")
    subprocess.run(["git", "add", "wip/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "plan"], cwd=repo, check=True)

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(_build_cfg(tmp_path)), encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    (tmp_path / "review_policy.yaml").write_text("fanout: 2\n", encoding="utf-8")
    monkeypatch.delenv("AGENT_BROKER_REVIEW_POLICY", raising=False)

    svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")
    cfg, _ = svc.load_config()
    now = time.time()
    for acc_id, subject in SUBJECTS.items():
        acct = cfg.accounts[acc_id]
        for bucket in {w.quota_bucket for w in cfg.workers.values() if w.account == acc_id}:
            scope = make_quota_scope_id(acct.driver, compute_subject_hash(subject), bucket)
            svc.db.commit_probe_snapshot(
                cfg,
                acc_id,
                subject,
                None,
                probe_seq=1,
                probe_started_at=now - 2,
                snapshots=[
                    QuotaSnapshot(
                        quota_scope_id=scope,
                        driver=acct.driver,
                        bucket=bucket,
                        windows={"7d": WindowUsage("7d", 10.0, now + 5 * 86400, required=True)},
                        ordinary_usage_allowed=True,
                        probe_started_at=now - 5,
                        observed_at=now - 1,
                        source="test",
                    )
                ],
                now=now,
            )
    monkeypatch.setattr(svc, "refresh_quotas", lambda *a, **kw: {"refreshed": [], "skipped": True})
    for driver_id in DRIVERS:
        svc.registry.register(_MockAdapter(driver_id, behavior))

    if triple:
        svc.db.set_plan_gate_settings(enabled=True, review_scheme="triple")
        _insert_exam_results(svc, exam_lanes)
    return svc, repo, plan, {}


def _insert_exam_results(
    svc: BrokerService,
    exam_lanes: dict[str, list[str]] | None = None,
) -> None:
    """Approve every configured model of the listed families as usable (P27).

    A finished exam period per lane and model id is written as well. Those results
    are for display only; the approved list decides who may enter a lane.
    """
    from agent_broker import plan_exam
    from agent_broker.router import canonical_model_family

    period = 1_700_000_000.0
    lanes = exam_lanes or {
        "forward1": ["claude-opus"],
        "forward2": ["gemini-neon"],
        "adversary": ["minimax", "glm", "deepseek", "gpt"],
    }
    cfg, _ = svc.load_config()
    models: dict[str, set[str]] = {}
    for worker in cfg.workers.values():
        models.setdefault(canonical_model_family(worker.model), set()).add(worker.model)
    approved_targets: list[str] = []
    for lane, families in lanes.items():
        for family in families:
            for model in sorted(models.get(family) or {f"{family}-model"}):
                if model not in approved_targets:
                    approved_targets.append(model)
                key = plan_exam.ExamKey(lane, family, model, plan_exam.taskbook_version())
                plan_exam.ensure_due_row(svc.db, key, now=period)
                plan_exam.write_result(svc.db, key, period, "q1", 1, passed=True, now=period)
                plan_exam.advance_period(svc.db, key, period, now=period, interval_s=14 * 86400.0)
    if approved_targets:
        plan_exam.approve_models(svc.state_dir, approved_targets, quote="测试批准模型", now=period)


def _fake_child_runner(
    svc: BrokerService,
    monkeypatch: pytest.MonkeyPatch,
    spawned: list[tuple[str, str]],
) -> None:
    """Run the lane children in this process instead of starting real processes."""
    orig_popen = subprocess.Popen

    class _InProcessChild:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            self.pid = os.getpid()
            child_tid = cmd[cmd.index("run") + 1]
            wid = cmd[cmd.index("--worker") + 1]
            with svc.db.readonly() as conn:
                row = conn.execute(
                    "SELECT review_lane FROM tasks WHERE task_id=?", (child_tid,)
                ).fetchone()
            lane = str(row["review_lane"]) if row and row["review_lane"] else ""
            spawned.append((lane, wid))
            svc.run_turn(child_tid, 1, worker=wid)

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def _dispatch(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and "agent_broker.cli" in cmd and "run" in cmd:
            return _InProcessChild(cmd)
        return orig_popen(cmd, *args, **kwargs)

    monkeypatch.setattr("agent_broker.plan_triple.subprocess.Popen", _dispatch)
    monkeypatch.setattr("agent_broker.runner.subprocess.Popen", _dispatch)


def test_failed_lane_replaced_others_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One lane fails: only that lane gets another model, the other two keep theirs."""
    behavior = {
        "opus_acc01": {"ok": True, "reply": OK_REPLY},
        "neo_acc01": {"ok": True, "reply": OK_REPLY},
        "minimax_acc01": {"ok": False, "summary": "超时了", "error_code": "timeout"},
        "glm_acc01": {"ok": True, "reply": OK_REPLY},
        "deepseek_acc01": {"ok": True, "reply": OK_REPLY},
        "codex_acc01": {"ok": True, "reply": OK_REPLY},
    }
    svc, repo, plan, _ = _setup(
        tmp_path,
        monkeypatch,
        behavior=behavior,
        exam_lanes={
            "forward1": ["claude-opus"],
            "forward2": ["gemini-neon"],
            "adversary": ["minimax", "glm", "deepseek", "gpt"],
        },
    )
    spawned: list[tuple[str, str]] = []
    _fake_child_runner(svc, monkeypatch, spawned)

    task = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分",
        workdir=str(repo),
        plan_path="wip/plan.md",
        plan_part=1,
    )
    res = svc.run_turn(task["task_id"], 1)
    assert res["status"] == "completed"

    lanes = [lane for lane, _wid in spawned]
    assert lanes.count("adversary") == 2, spawned
    assert lanes.count("forward1") == 1, spawned
    assert lanes.count("forward2") == 1, spawned
    # The failed lane moved to another model family, the other two did not run again.
    adversary_workers = [wid for lane, wid in spawned if lane == "adversary"]
    assert adversary_workers[0] != adversary_workers[1]

    row = svc.db.get_plan_review(task["task_id"], 1)
    assert row is not None
    assert row["scheme"] == "triple"
    assert row["status"] == "converged"
    assert row["converged"] == 1
    lane_rows = svc.db.get_lane_rows(int(row["id"]))
    assert {r["lane"] for r in lane_rows} == {"forward1", "forward2", "adversary"}
    # The full reply of every lane is stored.
    for lane in ("forward1", "forward2", "adversary"):
        turns = svc.db.get_lane_turns(int(row["id"]), lane)
        assert turns
        assert all(t["reply_text"] for t in turns)


def test_quota_error_tries_other_account_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A quota error tries another account of the same family first (plan 4.7)."""
    behavior = {
        "opus_acc01": {"ok": False, "summary": "额度用完了", "error_code": "quota_exceeded"},
        "opus_acc02": {"ok": True, "reply": OK_REPLY},
        "neo_acc01": {"ok": True, "reply": OK_REPLY},
        "minimax_acc01": {"ok": True, "reply": OK_REPLY},
        "glm_acc01": {"ok": True, "reply": OK_REPLY},
        "deepseek_acc01": {"ok": True, "reply": OK_REPLY},
        "codex_acc01": {"ok": True, "reply": OK_REPLY},
    }
    svc, repo, plan, _ = _setup(
        tmp_path,
        monkeypatch,
        behavior=behavior,
        exam_lanes={
            "forward1": ["gemini-neon"],
            "forward2": ["glm"],
            "adversary": ["claude-opus"],
        },
    )
    spawned: list[tuple[str, str]] = []
    _fake_child_runner(svc, monkeypatch, spawned)

    task = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分",
        workdir=str(repo),
        plan_path="wip/plan.md",
        plan_part=1,
    )
    svc.run_turn(task["task_id"], 1)

    opus_lanes = [(lane, wid) for lane, wid in spawned if wid.startswith("opus_")]
    assert [wid for _lane, wid in opus_lanes] == ["opus_acc01", "opus_acc02"], spawned
    assert len({lane for lane, _wid in opus_lanes}) == 1, spawned


def test_all_families_tried_stops_with_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When no family is left, the round stops and the user is told (plan 4.7)."""
    behavior = {
        "opus_acc01": {"ok": True, "reply": OK_REPLY},
        "neo_acc01": {"ok": True, "reply": OK_REPLY},
        "minimax_acc01": {"ok": False, "summary": "超时了", "error_code": "timeout"},
        "glm_acc01": {"ok": False, "summary": "超时了", "error_code": "timeout"},
        "deepseek_acc01": {"ok": False, "summary": "超时了", "error_code": "timeout"},
        "codex_acc01": {"ok": False, "summary": "超时了", "error_code": "timeout"},
    }
    svc, repo, plan, _ = _setup(tmp_path, monkeypatch, behavior=behavior)
    spawned: list[tuple[str, str]] = []
    _fake_child_runner(svc, monkeypatch, spawned)

    task = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分",
        workdir=str(repo),
        plan_path="wip/plan.md",
        plan_part=1,
    )
    res = svc.run_turn(task["task_id"], 1)
    assert res["status"] == "completed"

    row = svc.db.get_plan_review(task["task_id"], 1)
    assert row is not None
    assert row["status"] == "lanes_incomplete"
    assert row["converged"] == 0
    summary = res["summary"]["plan_review"]
    assert summary["missing_lanes"] == ["adversary"]
    assert summary["notice"]

    notices = svc.db.list_plan_notices()
    assert any(n["kind"] == "lanes_incomplete" for n in notices)


def test_resubmit_incomplete_round_only_runs_missing_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sending the same content again only runs the lane that is still missing."""
    behavior = {
        "opus_acc01": {"ok": True, "reply": OK_REPLY},
        "neo_acc01": {"ok": True, "reply": OK_REPLY},
        "minimax_acc01": {"ok": False, "summary": "超时了", "error_code": "timeout"},
        "glm_acc01": {"ok": False, "summary": "超时了", "error_code": "timeout"},
        "deepseek_acc01": {"ok": False, "summary": "超时了", "error_code": "timeout"},
        "codex_acc01": {"ok": False, "summary": "超时了", "error_code": "timeout"},
    }
    svc, repo, plan, _ = _setup(tmp_path, monkeypatch, behavior=behavior)
    spawned: list[tuple[str, str]] = []
    _fake_child_runner(svc, monkeypatch, spawned)

    first = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分",
        workdir=str(repo),
        plan_path="wip/plan.md",
        plan_part=1,
    )
    svc.run_turn(first["task_id"], 1)
    first_lanes = [lane for lane, _wid in spawned]
    assert first_lanes.count("forward1") == 1
    assert first_lanes.count("forward2") == 1
    assert first_lanes.count("adversary") == 4

    # The models work again: only the missing lane runs.
    behavior["minimax_acc01"] = {"ok": True, "reply": OK_REPLY}
    spawned.clear()
    second = svc.create_task(
        role="plan_review",
        prompt="再审第 1 部分",
        workdir=str(repo),
        plan_path="wip/plan.md",
        plan_part=1,
    )
    res = svc.run_turn(second["task_id"], 1)
    assert [lane for lane, _wid in spawned] == ["adversary"], spawned
    row = svc.db.get_plan_review(second["task_id"], 1)
    assert row is not None
    assert row["status"] == "converged"
    assert res["summary"]["plan_review"]["missing_lanes"] == []


def test_code_review_with_source_task_still_dual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A patch review keeps the old two-lane way, even with the new review on."""
    behavior = {
        "opus_acc01": {"ok": True, "reply": OK_REPLY},
        "neo_acc01": {"ok": True, "reply": OK_REPLY},
        "minimax_acc01": {"ok": True, "reply": OK_REPLY},
    }
    svc, repo, plan, _ = _setup(tmp_path, monkeypatch, behavior=behavior)
    spawned: list[tuple[str, str]] = []
    _fake_child_runner(svc, monkeypatch, spawned)

    src_tid, _ = svc.db.create_task(
        role="implement",
        mode="write",
        prompt="impl",
        repo_root=str(repo),
        workdir=str(repo),
        target_branch="main",
        base_oid="abc",
    )
    art = tmp_path / "art"
    art.mkdir()
    (art / "patch.diff").write_text("diff\n", encoding="utf-8")
    (art / "manifest.json").write_text("{}\n", encoding="utf-8")
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE turns SET status='completed', patch_sha256='sha123', artifact_dir=? "
            "WHERE task_id=? AND turn_id=1",
            (str(art), src_tid),
        )

    task = svc.create_task(
        role="code_review",
        prompt="审补丁",
        workdir=str(repo),
        source_task_id=src_tid,
        source_turn_id=1,
    )
    res = svc.run_turn(task["task_id"], 1)
    assert "dual_review" in res["summary"]
    assert "triple_review" not in res["summary"]


def test_plain_review_without_plan_still_dual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review without a plan keeps the old two-lane way."""
    behavior = {
        "opus_acc01": {"ok": True, "reply": OK_REPLY},
        "neo_acc01": {"ok": True, "reply": OK_REPLY},
        "minimax_acc01": {"ok": True, "reply": OK_REPLY},
    }
    svc, repo, plan, _ = _setup(tmp_path, monkeypatch, behavior=behavior)
    spawned: list[tuple[str, str]] = []
    _fake_child_runner(svc, monkeypatch, spawned)

    task = svc.create_task(role="review", prompt="随便看看", workdir=str(repo))
    res = svc.run_turn(task["task_id"], 1)
    assert "dual_review" in res["summary"]
    assert "triple_review" not in res["summary"]


def test_explicit_worker_is_advisory_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A named model does not run the three lanes; its answer is advisory only."""
    behavior = {
        "opus_acc01": {"ok": True, "reply": OK_REPLY},
        "neo_acc01": {"ok": True, "reply": OK_REPLY},
        "minimax_acc01": {"ok": True, "reply": OK_REPLY},
    }
    svc, repo, plan, _ = _setup(tmp_path, monkeypatch, behavior=behavior)
    spawned: list[tuple[str, str]] = []
    _fake_child_runner(svc, monkeypatch, spawned)

    task = svc.create_task(
        role="plan_review",
        prompt="点名审第 1 部分",
        workdir=str(repo),
        worker="opus_acc01",
        plan_path="wip/plan.md",
        plan_part=1,
    )
    svc.run_turn(task["task_id"], 1)
    row = svc.db.get_plan_review(task["task_id"], 1)
    assert row is not None
    assert row["scheme"] == "triple"
    assert row["status"] == "advisory"
    assert row["converged"] == 0
    # A point-named model does not take part in the three lanes.
    assert [lane for lane, _wid in spawned] == []


# ---------------------------------------------------------------- 审第 2 部分一直是两路（T28）


ALL_OK = {
    wid: {"ok": True, "reply": OK_REPLY}
    for wid in ("opus_acc01", "neo_acc01", "minimax_acc01", "glm_acc01", "deepseek_acc01", "codex_acc01")
}
IMPL_QUESTION = "验收用的数从哪里取还没说"


def _capture_prompts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """记下每个假模型真正收到的任务书。"""
    got: list[str] = []
    orig = _MockAdapter.prepare_pinned_execution

    def _wrapped(self: _MockAdapter, *args: Any, **kwargs: Any) -> LaunchPlan:
        got.append(args[5])
        return orig(self, *args, **kwargs)

    monkeypatch.setattr(_MockAdapter, "prepare_pinned_execution", _wrapped)
    return got


def _part2_rig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, impl: bool
) -> tuple[BrokerService, Path, Path, list[tuple[str, str]], list[str], str]:
    """开着新审核、第 1 部分三路通过，按需要留下一条实现问题。返回里最后一项是它的编号。"""
    svc, repo, plan, _ = _setup(tmp_path, monkeypatch, behavior=ALL_OK)
    spawned: list[tuple[str, str]] = []
    _fake_child_runner(svc, monkeypatch, spawned)
    prompts = _capture_prompts(monkeypatch)
    task = svc.create_task(
        role="plan_review", prompt="审第 1 部分", workdir=str(repo), plan_path="wip/plan.md", plan_part=1
    )
    svc.run_turn(task["task_id"], 1)
    row = svc.db.get_plan_review(task["task_id"], 1)
    assert row is not None and (row["scheme"], row["status"]) == ("triple", "converged"), row["reason"]
    qid = ""
    if impl:
        svc.db.insert_plan_findings(
            int(row["id"]),
            "forward2",
            [{"kind": "impl_question", "reason": IMPL_QUESTION, "must_fix": False, "status": "open", "locator": "x"}],
        )
        with svc.db.readonly() as conn:
            fid = conn.execute("SELECT MAX(id) FROM plan_findings").fetchone()[0]
        qid = f"Q{int(fid)}"
    spawned.clear()
    prompts.clear()
    return svc, repo, plan, spawned, prompts, qid


def _submit_part2(svc: BrokerService, repo: Path, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    task = svc.create_task(
        role="plan_review", prompt="审第 2 部分", workdir=str(repo), plan_path="wip/plan.md", plan_part=2, **kwargs
    )
    res = svc.run_turn(task["task_id"], 1)
    row = svc.db.get_plan_review(task["task_id"], 1)
    assert row is not None
    return res, dict(row)


def test_part2_runs_dual_review_not_triple_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, repo, _plan, spawned, _prompts, _qid = _part2_rig(tmp_path, monkeypatch, impl=False)
    res, row = _submit_part2(svc, repo)
    assert "dual_review" in res["summary"] and "triple_review" not in res["summary"]
    assert (row["scheme"], row["status"], row["review_mode"]) == ("legacy", "converged", "dual")
    # 两个子任务都不是三路里的哪一路：没有反方，也不写三路的表。
    assert [lane for lane, _wid in spawned] == ["", ""]
    assert svc.db.get_lane_rows(int(row["id"])) == []
    # 读结果也不多出三路的字段。
    assert "review_scheme" not in svc.get_result(row["review_task_id"], 1)["plan_review"]


def test_part2_named_worker_not_advisory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """点名单模型审第 2 部分照现有单路结算：能收敛，不落参考意见。"""
    svc, repo, _plan, spawned, _prompts, _qid = _part2_rig(tmp_path, monkeypatch, impl=False)
    _res, row = _submit_part2(svc, repo, worker="opus_acc01")
    assert (row["status"], row["converged"], row["review_mode"]) == ("converged", 1, "single")
    assert spawned == []


def test_run_triple_turn_only_takes_part1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_broker import plan_triple

    svc, repo, _plan, _spawned, _prompts, _qid = _part2_rig(tmp_path, monkeypatch, impl=False)
    task = svc.create_task(
        role="plan_review", prompt="审第 2 部分", workdir=str(repo), plan_path="wip/plan.md", plan_part=2
    )
    task_row, turn = svc.db.get_task_and_turn(task["task_id"], 1)
    row = svc.db.get_plan_review(task["task_id"], 1)
    with pytest.raises(ValueError):
        plan_triple.run_triple_turn(svc, task_row, turn, row)
    assert svc.db.get_task_and_turn(task["task_id"], 1)[1]["status"] == "queued"


def test_part2_dual_prompt_receives_part1_impl_questions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, repo, _plan, _spawned, prompts, qid = _part2_rig(tmp_path, monkeypatch, impl=True)
    _submit_part2(svc, repo)
    assert len(prompts) == 2
    for prompt in prompts:
        assert "第 1 部分留给第 2 部分核对的实现问题" in prompt
        assert f"- {qid}：{IMPL_QUESTION}" in prompt
        assert "IMPL_CHECK" not in prompt
    # 开关关着：任务书和从前一样，不带这份清单。
    svc.db.set_plan_gate_scheme("legacy")
    prompts.clear()
    _submit_part2(svc, repo)
    assert len(prompts) == 2 and all("实现问题" not in p for p in prompts)
    svc.db.set_plan_gate_scheme("triple")
    # 审第 1 部分的不带这一节。
    prompts.clear()
    task = svc.create_task(
        role="plan_review", prompt="再审第 1 部分", workdir=str(repo), plan_path="wip/plan.md", plan_part=1
    )
    svc.run_turn(task["task_id"], 1)
    assert prompts and all("第 1 部分留给第 2 部分核对的实现问题" not in p for p in prompts)


def test_part2_dual_prompt_unchanged_when_no_impl_questions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清单为空时，附加段和 T28 之前逐字节相同（指纹取自改之前的代码）。"""
    from agent_broker.plan_review import build_plan_review_prompt_section

    before = {1: "e7df2f59ad8c932159956a3f47268fabc22cc62838c519a13b928bd1d098891a", 2: "07cb437546c4be70a9b2767b276367ac4fec34c79fb613587e79cf227bddbda4"}
    for part, sha in before.items():
        assert hashlib.sha256(build_plan_review_prompt_section("/r/p.md", part).encode()).hexdigest() == sha
        assert build_plan_review_prompt_section("/r/p.md", part, impl_questions=()) == (
            build_plan_review_prompt_section("/r/p.md", part)
        )
    svc, repo, plan, _spawned, prompts, _qid = _part2_rig(tmp_path, monkeypatch, impl=False)
    _submit_part2(svc, repo)
    section = build_plan_review_prompt_section(str(plan.resolve()), 2)
    assert len(prompts) == 2
    for prompt in prompts:
        assert section in prompt and "实现问题" not in prompt


def test_part2_dual_prompt_tells_how_to_prove_unsolved_impl_question() -> None:
    from agent_broker.plan_review import build_plan_review_prompt_section

    base = build_plan_review_prompt_section("/r/p.md", 2)
    text = build_plan_review_prompt_section(
        "/r/p.md", 2, impl_questions=(("Q12", IMPL_QUESTION), ("Q15", "第一行\n第二行"))
    )
    assert text.startswith(base)
    extra = text[len(base):]
    assert f"- Q12：{IMPL_QUESTION}\n" in extra and "- Q15：第一行 第二行\n" in extra
    # 没解决的要写清三样；写不出第 ② 样的不许报成 P0、P1。
    for mark in ("①", "②", "③"):
        assert mark in extra
    assert "查了第 2 部分哪几节" in extra
    assert "什么输入、什么状态、什么先后次序" in extra and "一步步走到" in extra
    assert "实际后果" in extra
    assert "写不出第②样的，不许报成 P0、P1，降为 P2" in extra


# ---------------------------------------------------------------- adapters and GC


def test_every_adapter_returns_full_final_reply() -> None:
    """Every driver hands the whole final reply on (plan T10).

    The three-lane review stores the full reply of a lane, so a driver that
    cuts the reply short would break the review.
    """
    from agent_broker.adapters.agy import AgyAdapter
    from agent_broker.adapters.claude import ClaudeAdapter
    from agent_broker.adapters.codex import CodexAdapter
    from agent_broker.adapters.glm import GlmAdapter
    from agent_broker.adapters.kimi import KimiAdapter
    from agent_broker.adapters.minimax import MiniMaxAdapter

    reply = "第一行。\n第二行。\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用\n"

    claude_log = (
        json.dumps({"type": "system", "subtype": "init", "session_id": "s1", "model": "m1"}, ensure_ascii=False)
        + "\n"
        + json.dumps(
            {"type": "result", "session_id": "s1", "is_error": False, "result": reply, "usage": {}},
            ensure_ascii=False,
        )
        + "\n"
    )
    codex_log = (
        json.dumps({"type": "thread.started", "thread_id": "t1"}, ensure_ascii=False)
        + "\n"
        + json.dumps(
            {"type": "item.completed", "item": {"type": "agent_message", "text": reply}},
            ensure_ascii=False,
        )
        + "\n"
        + json.dumps({"type": "turn.completed", "usage": {}}, ensure_ascii=False)
        + "\n"
    )
    agy_log = (
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 0,
                    "step_type": "agent_response",
                    "text_delta": reply,
                },
            },
            ensure_ascii=False,
        )
        + "\n"
        + json.dumps(
            {"event": "result", "result": {"status": "SUCCESS", "conversation_id": "c1", "response": reply}},
            ensure_ascii=False,
        )
        + "\n"
    )
    mcode_log = (
        json.dumps({"type": "session.started", "sessionId": "m1"}, ensure_ascii=False)
        + "\n"
        + json.dumps(
            {"type": "item.completed", "item": {"type": "agent_message", "text": reply}},
            ensure_ascii=False,
        )
        + "\n"
        + json.dumps(
            {"type": "turn.completed", "model": {"modelId": "MiniMax-M4"}, "usage": {}},
            ensure_ascii=False,
        )
        + "\n"
    )

    samples = [
        ("claude", ClaudeAdapter(), claude_log, "m1"),
        ("glm", GlmAdapter(), claude_log, "m1"),
        ("kimi", KimiAdapter(), claude_log, "m1"),
        ("codex", CodexAdapter(), codex_log, "gpt-6.2-sol"),
        ("agy", AgyAdapter(), agy_log, "gemini-4-neon-high"),
        ("minimax", MiniMaxAdapter(), mcode_log, "MiniMax-M4"),
    ]
    for driver_id, adapter, log, model in samples:
        parsed = adapter.parse_turn_output(log, "", 0, model, ())
        assert parsed.ok, driver_id
        assert parsed.final_reply_text is not None, driver_id
        assert parsed.final_reply_text == reply, driver_id


def test_codex_driver_in_non_git_dir_gets_skip_flag(tmp_path: Path) -> None:
    """Outside a git repository codex needs --skip-git-repo-check (plan T10)."""
    from agent_broker.adapters.codex import CodexAdapter
    from agent_broker.models import AccountConfig, AuthIsolationConfig, DriverConfig, RoleMode, WorkerConfig

    codex_home = tmp_path / "codex_home"
    codex_home.mkdir(parents=True, exist_ok=True)
    (codex_home / "auth.json").write_text("{}", encoding="utf-8")

    driver = DriverConfig(driver_id="codex", binary="codex", capabilities=(RoleMode.READ_ONLY,))
    account = AccountConfig(
        account_id="codex_acc01",
        driver="codex",
        auth_isolation=AuthIsolationConfig(mode="isolated", env={"CODEX_HOME": str(codex_home)}),
    )
    worker = WorkerConfig(
        worker_id="codex_acc01",
        account="codex_acc01",
        quota_bucket="default",
        model="gpt-6.2-sol",
    )

    plain_dir = tmp_path / "not_a_repo"
    plain_dir.mkdir(parents=True, exist_ok=True)
    adapter = CodexAdapter()

    plan_new = adapter.prepare_pinned_execution(
        driver,
        account,
        worker,
        RoleMode.READ_ONLY,
        plain_dir,
        "prompt",
        "att-1",
        tmp_path / "pin1",
    )
    assert "--skip-git-repo-check" in plan_new.cmd

    plan_resume = adapter.prepare_pinned_execution(
        driver,
        account,
        worker,
        RoleMode.READ_ONLY,
        plain_dir,
        "prompt",
        "att-2",
        tmp_path / "pin2",
        session_id="sess-1",
    )
    assert "--skip-git-repo-check" in plan_resume.cmd

    # Inside a git repository the flag is not needed.
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo_dir, check=True)
    plan_in_repo = adapter.prepare_pinned_execution(
        driver,
        account,
        worker,
        RoleMode.READ_ONLY,
        repo_dir,
        "prompt",
        "att-3",
        tmp_path / "pin3",
    )
    assert "--skip-git-repo-check" not in plan_in_repo.cmd


def test_gc_keeps_latest_and_last_complete_plan_copies(tmp_path: Path) -> None:
    """The frozen copies keep the newest one and the last complete round."""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(_build_cfg(tmp_path)), encoding="utf-8")
    svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")
    svc.load_config()

    root = tmp_path / "state" / "plan_inputs"
    old = time.time() - 30 * 86400

    def _make_copy(
        name: str,
        *,
        created_at: float,
        complete: bool,
        rel_path: str = "wip/plan.md",
    ) -> Path:
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "plan.md").write_text("plan\n", encoding="utf-8")
        (d / "manifest.json").write_text(
            json.dumps(
                {
                    "review_id": name,
                    "plan_repo_root": "/repo",
                    "plan_rel_path": rel_path,
                    "plan_part": 1,
                    "created_at": created_at,
                    "complete": complete,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        os.utime(d, (old, old))
        return d

    first = _make_copy("r1", created_at=old + 1, complete=True)
    second = _make_copy("r2", created_at=old + 2, complete=False)
    third = _make_copy("r3", created_at=old + 3, complete=False)
    other_old = _make_copy("r4", created_at=old + 4, complete=False, rel_path="wip/other.md")
    other_new = _make_copy("r5", created_at=old + 5, complete=False, rel_path="wip/other.md")

    result = svc.gc()
    assert result["pruned_plan_inputs"] == 2
    # The newest copy and the last round that finished all three lanes stay.
    assert third.is_dir()
    assert first.is_dir()
    assert not second.exists()
    # Another plan keeps its newest copy, the older one goes.
    assert other_new.is_dir()
    assert not other_old.exists()
