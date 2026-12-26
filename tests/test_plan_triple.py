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
from agent_broker.router import canonical_model_family, compute_subject_hash, make_quota_scope_id
from agent_broker.runner import BrokerService

# The one rule of the temporary rule repo (see make_rules_repo below).
RULE_ID = 7
RULE_BODY = "计划里的每一句话都要让外行看得懂不能夹带技术细节。"

# The fake worker answers like the new taskbook asks: the snapshot item is
# answered with a plan quote, the rule with a rule quote, and the result line
# is there (plan 4.8).
OK_REPLY = (
    "看起来没问题。\n"
    'RULE_ANSWER {"id":"P1","verdict":"守住",'
    '"plan_quotes":["表达 ｜ 口径 ｜ 第一项口径。 ｜ 冲突。"]}\n'
    f'RULE_ANSWER {{"id":"{RULE_ID}","verdict":"守住","checked":["目的"],"rule_quote":"{RULE_BODY}"}}\n'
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


def _rule_table(*, reviewer: str = "是") -> str:
    return (
        "状态：使用者已定\n\n"
        "| 编号 | 方案 | 第 1 部分 | 第 2 部分 | 程序查 | 审核查 | 违反必须改 |\n"
        "|---|---|---|---|---|---|---|\n"
        f"| {RULE_ID} | 两者 | 是 | 否 | 否 | {reviewer} | 是 |\n"
    )


def _commit_rules(rules_repo: Path, files: dict[str, str | bytes], msg: str = "rules") -> str:
    """Write files into the temporary rule repo, commit them on main, return the commit."""
    for rel, content in files.items():
        path = rules_repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    subprocess.run(["git", "add", "-A"], cwd=rules_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", msg], cwd=rules_repo, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=rules_repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def make_rules_repo(root: Path) -> Path:
    """A temporary rule repo: one rule the adversary checks in Part 1, and a final table."""
    _init_git_repo(root)
    _commit_rules(
        root,
        {
            "rules/01_rules.md": f"- 第 {RULE_ID} 条：{RULE_BODY}\n",
            "rules/rule_checks.md": _rule_table(),
            "rules/rule_dictionary.md": "# 规则字典\n",
        },
    )
    return root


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
    enabled_families: set[str] | None = None,
) -> tuple[BrokerService, Path, Path, dict[str, list[str]]]:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    plan = repo / "wip" / "plan.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(PLAN_TEXT, encoding="utf-8")
    subprocess.run(["git", "add", "wip/plan.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "plan"], cwd=repo, check=True)

    cfg_dict = _build_cfg(tmp_path)
    if enabled_families is not None:
        tiers = []
        for tier in cfg_dict["pools"]["review"]["tiers"]:
            kept = [
                wid
                for wid in tier["workers"]
                if canonical_model_family(cfg_dict["workers"][wid]["model"]) in enabled_families
            ]
            if kept:
                tiers.append({**tier, "workers": kept})
        cfg_dict["pools"]["review"]["tiers"] = tiers
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg_dict), encoding="utf-8")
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
        rules_repo = make_rules_repo(tmp_path / "triple_rules_repo")
        svc.db.set_plan_gate_settings(
            enabled=True,
            review_scheme="triple",
            shared_rule_dictionary_path=str(rules_repo / "rules" / "rule_dictionary.md"),
        )
    return svc, repo, plan, {}


def _fake_child_runner(
    svc: BrokerService,
    monkeypatch: pytest.MonkeyPatch,
    spawned: list[tuple[str, str]],
    on_before_run: Any = None,
) -> None:
    """Run the lane children in this process instead of starting real processes."""
    orig_popen = subprocess.Popen

    class _InProcessChild:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            self.pid = os.getpid()
            child_tid, child_turn = cmd[cmd.index("run") + 1], int(cmd[cmd.index("run") + 2])
            wid = cmd[cmd.index("--worker") + 1]
            with svc.db.readonly() as conn:
                row = conn.execute(
                    "SELECT review_lane FROM tasks WHERE task_id=?", (child_tid,)
                ).fetchone()
            lane = str(row["review_lane"]) if row and row["review_lane"] else ""
            spawned.append((lane, wid))
            if on_before_run is not None:
                on_before_run(lane, wid)
            svc.run_turn(child_tid, child_turn, worker=wid)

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
    """When adversary fails on every available model, the round stops and the user is told (plan 4.7, T31)."""
    behavior: dict[str, dict[str, Any]] = {}
    svc, repo, plan, _ = _setup(tmp_path, monkeypatch, behavior=behavior)
    spawned: list[tuple[str, str]] = []

    def _fail_adv(lane: str, wid: str) -> None:
        if lane == "adversary":
            behavior[wid] = {"ok": False, "summary": "超时了", "error_code": "timeout"}
        else:
            behavior[wid] = {"ok": True, "reply": OK_REPLY}

    _fake_child_runner(svc, monkeypatch, spawned, on_before_run=_fail_adv)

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
    """Sending the same content again only runs the lane that is still missing (T31)."""
    behavior: dict[str, dict[str, Any]] = {}
    svc, repo, plan, _ = _setup(tmp_path, monkeypatch, behavior=behavior)
    spawned: list[tuple[str, str]] = []
    adv_should_fail = {"flag": True}

    def _toggle_adv(lane: str, wid: str) -> None:
        if lane == "adversary" and adv_should_fail["flag"]:
            behavior[wid] = {"ok": False, "summary": "超时了", "error_code": "timeout"}
        else:
            behavior[wid] = {"ok": True, "reply": OK_REPLY}

    _fake_child_runner(svc, monkeypatch, spawned, on_before_run=_toggle_adv)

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
    assert first_lanes.count("adversary") >= 4

    # The models work again: only the missing lane runs, reusing both forward lanes.
    adv_should_fail["flag"] = False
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
    behavior = dict(ALL_OK)
    svc, repo, plan, _ = _setup(tmp_path, monkeypatch, behavior=behavior)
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
    # 第 2 部分审完回复需带「多做=没有」（P34 / T34）。
    part2_reply = OK_REPLY + " 多做=没有"
    for wid in list(behavior):
        behavior[wid] = {"ok": True, "reply": part2_reply}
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
    """第 1 部分附加段与 T28 之前逐字节相同；第 2 部分多固定必答项「多做」，清单为空时不追加工实现问题小节。"""
    from agent_broker.plan_review import build_plan_review_prompt_section

    assert (
        hashlib.sha256(build_plan_review_prompt_section("/r/p.md", 1).encode()).hexdigest()
        == "e7df2f59ad8c932159956a3f47268fabc22cc62838c519a13b928bd1d098891a"
    )
    for part in (1, 2):
        assert build_plan_review_prompt_section("/r/p.md", part, impl_questions=()) == (
            build_plan_review_prompt_section("/r/p.md", part)
        )
    assert "多做" not in build_plan_review_prompt_section("/r/p.md", 1)
    assert "多做=<有|没有>" in build_plan_review_prompt_section("/r/p.md", 2)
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


# ---------------------------------------------------------------- T30：规则库、指纹、非 pending 记录


def _rig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, behavior: dict[str, dict[str, Any]] | None = None
) -> tuple[BrokerService, Path, Path, Path, list[tuple[str, str]]]:
    """开着新审核、假模型都能跑通的一套；返回里第四项是临时规则仓。"""
    tmp_path.mkdir(parents=True, exist_ok=True)
    svc, repo, plan, _ = _setup(tmp_path, monkeypatch, behavior=dict(ALL_OK) if behavior is None else behavior)
    spawned: list[tuple[str, str]] = []
    _fake_child_runner(svc, monkeypatch, spawned)
    return svc, repo, plan, tmp_path / "triple_rules_repo", spawned


def _new_part1_task(svc: BrokerService, repo: Path) -> str:
    """建一个新的送审任务；任务说明每次不同，免得被并进上一个任务当续审。"""
    with svc.db.readonly() as conn:
        count = int(conn.execute("SELECT COUNT(*) FROM plan_reviews").fetchone()[0])
    task = svc.create_task(
        role="plan_review", prompt=f"审第 1 部分，第 {count + 1} 次送审", workdir=str(repo),
        plan_path="wip/plan.md", plan_part=1,
    )
    assert task["turn_id"] == 1, task
    return str(task["task_id"])


def _submit_part1(svc: BrokerService, repo: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    task = {"task_id": _new_part1_task(svc, repo)}
    res = svc.run_turn(task["task_id"], 1)
    row = svc.db.get_plan_review(task["task_id"], 1)
    assert row is not None
    return res, dict(row)


def _part1_state(svc: BrokerService, repo: Path) -> Any:
    from agent_broker.plan_review import query_plan_part_state

    with svc.db.readonly() as conn:
        return query_plan_part_state(conn, str(repo.resolve()), "wip/plan.md", 1)


def _assert_stopped(
    svc: BrokerService, res: dict[str, Any], row: dict[str, Any], spawned: list[tuple[str, str]], *whys: str
) -> None:
    """没派任何模型：停在 lanes_incomplete，不占轮次，原因写给使用者，并留一条通知。"""
    assert spawned == [], spawned
    assert (row["status"], row["converged"]) == ("lanes_incomplete", 0), row["reason"]
    assert (row["counts_round"], row["round_no"]) == (0, None)
    assert svc.db.get_lane_rows(int(row["id"])) == []
    bodies = [n["body"] for n in svc.db.list_plan_notices() if n["kind"] == "lanes_incomplete"]
    assert len(bodies) == 1
    for why in whys:
        assert why in str(row["user_notice"]), row["user_notice"]
        assert why in bodies[0]
        assert why in res["summary"]["plan_review"]["user_notice"]


def test_missing_or_unreadable_rule_book_stops_without_running_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """规则库读不出来：一个模型都不派，也不盖住以前判出的结果。"""

    def not_configured(svc: BrokerService, _rules: Path) -> None:
        with svc.db.immediate() as conn:
            conn.execute("DELETE FROM runtime_flags WHERE key='plan_gate.shared_rule_dictionary_path'")

    def moved_away(_svc: BrokerService, rules: Path) -> None:
        rules.rename(rules.with_name("moved_rules_repo"))

    def no_main_branch(_svc: BrokerService, rules: Path) -> None:
        subprocess.run(["git", "branch", "-m", "main", "other"], cwd=rules, check=True)

    for name, breaks, why in (
        ("unset", not_configured, "shared_rule_dictionary_path"),
        ("moved", moved_away, "规则"),
        ("no_main", no_main_branch, "规则仓读不出来"),
    ):
        svc, repo, _plan, rules, spawned = _rig(tmp_path / name, monkeypatch)
        _res, first = _submit_part1(svc, repo)
        assert first["status"] == "converged", first["reason"]
        spawned.clear()
        breaks(svc, rules)
        res, row = _submit_part1(svc, repo)
        _assert_stopped(svc, res, row, spawned, "规则库读不出来", why)
        state = _part1_state(svc, repo)
        assert state.passed and int(state.record["id"]) == int(first["id"])


def test_partial_unreadable_rule_book_stops_without_running_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """规则库只读到一部分（文件读不出、编号重复、表写坏、编号记录坏了）：同样一个模型都不派。"""
    for name, files, why in (
        ("bad_file", {"rules/02_more.md": b"\xff\xfe\x00bad"}, "02_more.md"),
        ("twice", {"rules/02_more.md": f"- 第 {RULE_ID} 条：同一个编号又写了一遍。\n"}, f"第 {RULE_ID} 条"),
        ("table", {"rules/rule_checks.md": _rule_table(reviewer="也许")}, "审核查"),
        ("registry", {"rules/rule_registry.json": "{"}, "rule_registry.json"),
    ):
        svc, repo, _plan, rules, spawned = _rig(tmp_path / name, monkeypatch)
        _commit_rules(rules, files)
        res, row = _submit_part1(svc, repo)
        _assert_stopped(svc, res, row, spawned, "读不出来的部分", why)


def test_empty_adversary_rule_list_stops_without_running_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """表里没有一条要反方在第 1 部分查的规则：反方等于没查，不派模型。"""
    svc, repo, _plan, rules, spawned = _rig(tmp_path, monkeypatch)
    _commit_rules(rules, {"rules/rule_checks.md": _rule_table(reviewer="否")})
    res, row = _submit_part1(svc, repo)
    _assert_stopped(svc, res, row, spawned, "反方要查的规则一条都没有")


def test_triple_round_stores_rules_commit_and_table_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_broker import plan_review

    svc, repo, _plan, rules, _spawned = _rig(tmp_path, monkeypatch)
    commit = _commit_rules(rules, {"rules/02_more.md": "这个文件只有说明，没有编号的规则。\n"})
    table_sha = hashlib.sha256(_rule_table().encode("utf-8")).hexdigest()
    _res, row = _submit_part1(svc, repo)
    assert (row["rules_commit"], row["table_sha256"]) == (commit, table_sha)

    # 算计划指纹出错也不连带漏写这两栏。
    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise OSError("算不出指纹")

    monkeypatch.setattr(plan_review, "compute_plan_fingerprints", _boom)
    _res, row = _submit_part1(svc, repo)
    assert (row["rules_commit"], row["table_sha256"]) == (commit, table_sha)


_ADVERSARY_DOWN = {
    **ALL_OK,
    **{
        wid: {"ok": False, "summary": "超时了", "error_code": "timeout"}
        for wid in ("minimax_acc01", "glm_acc01", "deepseek_acc01", "codex_acc01")
    },
}


def _unfinished_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[BrokerService, Path, Path, list[tuple[str, str]], dict[str, Any]]:
    """两路正向有效、反方全没跑成的一轮；之后反方恢复（T31：反方可复用正向家族，故按 lane 模拟反方全败）。"""
    behavior = dict(ALL_OK)
    adv_down = {"flag": True}
    svc, repo, _plan, rules, spawned = _rig(tmp_path, monkeypatch, behavior)

    def _toggle_adv(lane: str, wid: str) -> None:
        if lane == "adversary" and adv_down["flag"]:
            behavior[wid] = {"ok": False, "summary": "超时了", "error_code": "timeout"}
        else:
            behavior[wid] = {"ok": True, "reply": OK_REPLY}

    _fake_child_runner(svc, monkeypatch, spawned, on_before_run=_toggle_adv)
    _res, row = _submit_part1(svc, repo)
    assert row["status"] == "lanes_incomplete", row["reason"]
    assert {r["lane"] for r in svc.db.get_lane_rows(int(row["id"])) if r["status"] == "valid"} == {
        "forward1", "forward2",
    }
    adv_down["flag"] = False
    behavior.update(ALL_OK)
    spawned.clear()
    return svc, repo, rules, spawned, row


def _reusable(svc: BrokerService, row: dict[str, Any], **over: Any) -> set[str]:
    from agent_broker.plan_triple import TASKBOOK_VERSION

    args = {
        "content_sha256": row["submitted_body_sha256"],
        "rules_commit": row["rules_commit"],
        "taskbook_version": TASKBOOK_VERSION,
        **over,
    }
    return {
        str(r["lane"])
        for r in svc.db.find_reusable_lanes(
            plan_repo_root=row["plan_repo_root"], plan_rel_path=row["plan_rel_path"], plan_part=1, **args
        )
    }


def test_resubmit_does_not_reuse_lanes_when_rules_commit_changed_or_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, repo, rules, spawned, _row = _unfinished_round(tmp_path / "changed", monkeypatch)
    _commit_rules(rules, {"rules/01_rules.md": f"- 第 {RULE_ID} 条：{RULE_BODY}\n\n说明又加了一句。\n"})
    _submit_part1(svc, repo)
    assert sorted(lane for lane, _wid in spawned) == ["adversary", "forward1", "forward2"], spawned

    svc, repo, rules, spawned, row = _unfinished_round(tmp_path / "missing", monkeypatch)
    assert _reusable(svc, row) == {"forward1", "forward2"}
    assert _reusable(svc, row, rules_commit=None) == set()
    with svc.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET rules_commit=NULL WHERE id=?", (int(row["id"]),))
    _submit_part1(svc, repo)
    assert sorted(lane for lane, _wid in spawned) == ["adversary", "forward1", "forward2"], spawned


def test_resubmit_does_not_reuse_lanes_when_content_sha_or_taskbook_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, repo, _rules, spawned, row = _unfinished_round(tmp_path, monkeypatch)
    review_id = int(row["id"])
    for over in ({"content_sha256": None}, {"content_sha256": "other"}, {"taskbook_version": None},
                 {"taskbook_version": "other"}):
        assert _reusable(svc, row, **over) == set(), over
    with svc.db.immediate() as conn:
        conn.execute("UPDATE plan_reviews SET submitted_body_sha256='' WHERE id=?", (review_id,))
    assert _reusable(svc, row) == set()
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET submitted_body_sha256=? WHERE id=?", (row["submitted_body_sha256"], review_id)
        )
    assert _reusable(svc, row) == {"forward1", "forward2"}
    # 旧路没记任务书版本：不沿用，三路重跑。
    with svc.db.immediate() as conn:
        for lane in conn.execute("SELECT id, result_json FROM plan_lanes WHERE review_id=?", (review_id,)).fetchall():
            result = json.loads(lane["result_json"] or "{}")
            result.pop("taskbook_version", None)
            conn.execute("UPDATE plan_lanes SET result_json=? WHERE id=?", (json.dumps(result), int(lane["id"])))
    _submit_part1(svc, repo)
    assert sorted(lane for lane, _wid in spawned) == ["adversary", "forward1", "forward2"], spawned


def _assert_entry_refused(
    svc: BrokerService, res: dict[str, Any], tid: str, turn_id: int, status: str, reason: str
) -> dict[str, Any]:
    """入口退回：库里保留原状态、原原因，不占轮次；小结写原状态和原原因。"""
    row = dict(svc.db.get_plan_review(tid, turn_id))
    assert (row["status"], row["reason"]) == (status, reason)
    assert not row["counts_round"] and row["round_no"] is None
    assert res["status"] == "completed"
    summary = res["summary"]["plan_review"]
    assert (summary["status"], summary["converged"], summary["reason"]) == (status, False, reason)
    assert res["summary"]["precheck"]["applied"] is True and "triple_review" not in res["summary"]
    assert svc.db.get_task_and_turn(tid, turn_id)[1]["status"] == "completed"
    return row


def test_invalid_declaration_part1_rejected_without_running_triple(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_broker.plan_review import _PROMPT_REVIEW_DECL_USAGE

    svc, repo, _plan, _rules, spawned = _rig(tmp_path, monkeypatch)
    _res, first = _submit_part1(svc, repo)
    tid = str(first["review_task_id"])
    spawned.clear()
    svc.reply_task(tid, expected_turn_id=1, prompt="请再审一轮。\n计划路径：wip/plan.md\n审核部分：第一部分（改过了）\n")
    res = svc.run_turn(tid, 2)
    assert spawned == [], spawned
    stored = dict(svc.db.get_plan_review(tid, 2))
    assert stored["status"] == "invalid_declaration" and stored["scheme"] == "triple"
    _assert_entry_refused(svc, res, tid, 2, "invalid_declaration", str(stored["reason"]))
    notice = str(res["summary"]["plan_review_notice"])
    assert str(stored["reason"]) in notice and _PROMPT_REVIEW_DECL_USAGE in notice
    assert "`审核部分：1`" in notice and "括号" in notice


def test_plan_file_missing_part1_rejected_without_running_triple(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, repo, plan, _rules, spawned = _rig(tmp_path, monkeypatch)
    _res, first = _submit_part1(svc, repo)
    tid = str(first["review_task_id"])
    spawned.clear()
    svc.reply_task(tid, expected_turn_id=1, prompt="请继续复审")
    plan.rename(plan.with_name("moved.md"))
    res = svc.run_turn(tid, 2)
    assert spawned == [], spawned
    stored = dict(svc.db.get_plan_review(tid, 2))
    assert stored["status"] == "plan_file_missing" and stored["scheme"] == "triple"
    _assert_entry_refused(svc, res, tid, 2, "plan_file_missing", str(stored["reason"]))
    notice = str(res["summary"]["plan_review_notice"])
    assert str(stored["reason"]) in notice and str(stored["submitted_path"]) in notice and "存在" in notice


def test_other_non_pending_part1_review_does_not_enter_triple(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """崩溃残留的别的状态（这一轮还排着队）：入口退回，不改库；直接调三路也被挡下。"""
    from agent_broker import plan_triple

    svc, repo, _plan, _rules, spawned = _rig(tmp_path, monkeypatch)
    for status in (
        "precheck_rejected", "needs_user", "lanes_incomplete", "converged", "not_converged", "failed",
        "cancelled", "advisory", "part1_not_passed",
    ):
        tid = _new_part1_task(svc, repo)
        with svc.db.immediate() as conn:
            conn.execute(
                "UPDATE plan_reviews SET status=?, reason='上次留下的原因' WHERE review_task_id=?", (status, tid)
            )
        task_row, turn = svc.db.get_task_and_turn(tid, 1)
        direct = plan_triple.run_triple_turn(svc, task_row, turn, dict(svc.db.get_plan_review(tid, 1)))
        assert direct["status"] == "failed" and direct["error_code"] == ErrorCode.PERMISSION_ERROR.value
        assert svc.db.get_task_and_turn(tid, 1)[1]["status"] == "queued"
        res = svc.run_turn(tid, 1)
        assert spawned == [], (status, spawned)
        _assert_entry_refused(svc, res, tid, 1, status, "上次留下的原因")


def _db_dump(svc: BrokerService) -> list[str]:
    with svc.db.readonly() as conn:
        return list(conn.iterdump())


def test_finished_part1_round_rerun_fails_without_running_models_or_db_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已经跑完的一轮又被敲了一次：返回失败，不派模型、不改库，也不说成「退回」。"""
    svc, repo, _plan, _rules, spawned = _rig(tmp_path, monkeypatch)
    _res, row = _submit_part1(svc, repo)
    tid = str(row["review_task_id"])
    assert row["status"] == "converged", row["reason"]
    assert svc.db.get_task_and_turn(tid, 1)[1]["status"] == "completed"
    assert spawned
    spawned.clear()
    before = _db_dump(svc)

    res = svc.run_turn(tid, 1)
    assert (res["status"], res.get("error_code")) == ("failed", ErrorCode.PERMISSION_ERROR.value), res
    assert spawned == [], spawned
    assert _db_dump(svc) == before  # 整个库逐行比，审核记录、轮次、各路、通知都在里面
    said = json.dumps(res, ensure_ascii=False)
    for word in ("退回", "没通过", "未通过"):
        assert word not in said, said


# ---------------------------------------------------------------------------
# T31：不用凑齐三家模型、改名「多路正反审核」
# ---------------------------------------------------------------------------


def test_single_model_part1_runs_one_forward_and_adversary_and_converges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只有 1 个可用模型家族时，正向只跑 forward1 一路、反方一路，正常通过，两处 missing_lanes 同为空。"""
    behavior = {"opus_acc01": {"ok": True, "reply": OK_REPLY}, "opus_acc02": {"ok": True, "reply": OK_REPLY}}
    svc, repo, _plan, _ = _setup(
        tmp_path,
        monkeypatch,
        behavior=behavior,
        enabled_families={"claude-opus"},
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
    row = svc.db.get_plan_review(task["task_id"], 1)
    assert row is not None and row["status"] == "converged" and row["converged"] == 1
    assert {lane for lane, _wid in spawned} == {"forward1", "adversary"}, spawned
    assert "forward2" not in {lane for lane, _wid in spawned}
    # 两处 missing_lanes 统一为空，不矛盾。
    assert res["summary"]["triple_review"]["missing_lanes"] == []
    assert res["summary"]["plan_review"]["missing_lanes"] == []
    assert "正向一路、反方一路" in str(row["reason"])
    assert "本轮正向一路、反方一路" in str(row["user_notice"])


def test_two_models_part1_runs_two_forwards_and_adversary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2 个可用模型家族时，正向两路各用不同家族，反方共用其中一家，正常通过。"""
    behavior = {
        "opus_acc01": {"ok": True, "reply": OK_REPLY},
        "opus_acc02": {"ok": True, "reply": OK_REPLY},
        "neo_acc01": {"ok": True, "reply": OK_REPLY},
    }
    svc, repo, _plan, _ = _setup(
        tmp_path,
        monkeypatch,
        behavior=behavior,
        enabled_families={"claude-opus", "gemini-neon"},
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
    row = svc.db.get_plan_review(task["task_id"], 1)
    assert row is not None and row["status"] == "converged" and row["converged"] == 1
    assert {lane for lane, _wid in spawned} == {"forward1", "forward2", "adversary"}
    cfg, _ = svc.load_config()
    from agent_broker.router import canonical_model_family

    by_lane = {lane: canonical_model_family(cfg.workers[wid].model) for lane, wid in spawned}
    assert by_lane["forward1"] != by_lane["forward2"]
    assert by_lane["adversary"] in {by_lane["forward1"], by_lane["forward2"]}


def test_forward2_retry_exhausted_still_judges_with_forward1_and_adversary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """正向第二路重跑不成，还剩 forward1 和 adversary 有效时照常判，不落 lanes_incomplete。"""
    behavior = {
        "opus_acc01": {"ok": True, "reply": OK_REPLY},
        "opus_acc02": {"ok": True, "reply": OK_REPLY},
        "neo_acc01": {"ok": False, "summary": "超时了", "error_code": "timeout"},
    }
    svc, repo, _plan, _ = _setup(
        tmp_path,
        monkeypatch,
        behavior=behavior,
        enabled_families={"claude-opus", "gemini-neon"},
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
    row = svc.db.get_plan_review(task["task_id"], 1)
    assert row is not None and row["status"] == "converged" and row["converged"] == 1
    assert res["summary"]["triple_review"]["missing_lanes"] == []
    assert res["summary"]["plan_review"]["missing_lanes"] == []
    assert "正向一路、反方一路" in str(row["reason"])
    assert "本轮正向一路、反方一路" in str(row["user_notice"])


def test_missing_adversary_stops_as_lanes_incomplete_even_with_two_forwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两路正向都跑成了，但反方全部失败：停在 lanes_incomplete，不算通过，只报缺 adversary。"""
    behavior: dict[str, dict[str, Any]] = {}
    svc, repo, _plan, _ = _setup(
        tmp_path,
        monkeypatch,
        behavior=behavior,
        enabled_families={"claude-opus", "gemini-neon", "minimax"},
    )
    spawned: list[tuple[str, str]] = []

    def _fail_adv(lane: str, wid: str) -> None:
        if lane == "adversary":
            behavior[wid] = {"ok": False, "summary": "超时了", "error_code": "timeout"}
        else:
            behavior[wid] = {"ok": True, "reply": OK_REPLY}

    _fake_child_runner(svc, monkeypatch, spawned, on_before_run=_fail_adv)

    task = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分",
        workdir=str(repo),
        plan_path="wip/plan.md",
        plan_part=1,
    )
    res = svc.run_turn(task["task_id"], 1)
    row = svc.db.get_plan_review(task["task_id"], 1)
    assert row is not None and row["status"] == "lanes_incomplete" and row["converged"] == 0
    assert res["summary"]["plan_review"]["missing_lanes"] == ["adversary"]
    assert res["summary"]["triple_review"]["missing_lanes"] == ["adversary"]
    assert "多路正反审核必跑的路没凑齐" in str(row["reason"]) and "adversary" in str(row["reason"])


def test_no_forward_succeeded_stops_as_lanes_incomplete_even_with_adversary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """反方跑成了，但正向一路都没跑成：停在 lanes_incomplete，不算通过。"""
    behavior: dict[str, dict[str, Any]] = {}
    svc, repo, _plan, _ = _setup(
        tmp_path,
        monkeypatch,
        behavior=behavior,
        enabled_families={"claude-opus", "minimax"},
    )
    spawned: list[tuple[str, str]] = []

    def _fail_fwd(lane: str, wid: str) -> None:
        if lane in ("forward1", "forward2"):
            behavior[wid] = {"ok": False, "summary": "超时了", "error_code": "timeout"}
        else:
            behavior[wid] = {"ok": True, "reply": OK_REPLY}

    _fake_child_runner(svc, monkeypatch, spawned, on_before_run=_fail_fwd)

    task = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分",
        workdir=str(repo),
        plan_path="wip/plan.md",
        plan_part=1,
    )
    res = svc.run_turn(task["task_id"], 1)
    row = svc.db.get_plan_review(task["task_id"], 1)
    assert row is not None and row["status"] == "lanes_incomplete" and row["converged"] == 0
    assert res["summary"]["plan_review"]["missing_lanes"] == ["forward1"]
    assert "正向一路都没有" in str(row["reason"])


def test_no_available_model_stops_with_broker_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """审核池所有模型都因额度不可用时，停在 lanes_incomplete，结果和通知带出 broker 选路错误码与原因。"""
    behavior = {"minimax_acc01": {"ok": True, "reply": OK_REPLY}}
    svc, repo, _plan, _ = _setup(
        tmp_path,
        monkeypatch,
        behavior=behavior,
        enabled_families={"minimax"},
    )
    cfg, _ = svc.load_config()
    now = time.time()
    acct = cfg.accounts["minimax_acc01"]
    scope = make_quota_scope_id(acct.driver, compute_subject_hash(SUBJECTS["minimax_acc01"]), "default")
    svc.db.commit_probe_snapshot(
        cfg,
        "minimax_acc01",
        SUBJECTS["minimax_acc01"],
        None,
        probe_seq=2,
        probe_started_at=now - 1,
        snapshots=[
            QuotaSnapshot(
                quota_scope_id=scope,
                driver=acct.driver,
                bucket="default",
                windows={"7d": WindowUsage("7d", 100.0, now + 5 * 86400, required=True)},
                ordinary_usage_allowed=False,
                probe_started_at=now - 2,
                observed_at=now,
                source="test",
            )
        ],
        now=now,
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
    assert spawned == []
    row = svc.db.get_plan_review(task["task_id"], 1)
    assert row is not None and row["status"] == "lanes_incomplete" and row["converged"] == 0
    assert "quota" in str(row["reason"]).lower() or "minimax_acc01" in str(row["reason"])
    notices = svc.db.list_plan_notices()
    assert any(n["kind"] == "lanes_incomplete" and "minimax_acc01" in n["body"] for n in notices)


def test_resubmit_after_single_model_incomplete_reuses_valid_lane_with_same_fingerprints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """单模型首轮 forward1 成功、反方失败落 lanes_incomplete，不改内容重送沿用 forward1 只跑 adversary 并通过。"""
    # 让 opus_acc01 跑 forward1 成功，agy_opus_acc01/opus_acc02 跑 adversary 失败。
    calls = {"n": 0}
    behavior = {
        "opus_acc01": {"ok": True, "reply": OK_REPLY},
        "opus_acc02": {"ok": False, "summary": "反方超时", "error_code": "timeout"},
    }
    svc, repo, _plan, _ = _setup(
        tmp_path,
        monkeypatch,
        behavior=behavior,
        enabled_families={"claude-opus"},
    )
    # 屏蔽 agy_opus_acc01 使只有 opus_acc01/opus_acc02
    spawned: list[tuple[str, str]] = []
    orig_load = svc.load_config

    def _load_one_worker() -> Any:
        cfg, w = orig_load()
        from dataclasses import replace

        workers = {
            wid: (replace(wk, enabled=False) if wid in ("agy_opus_acc01", "opus_acc02") else wk)
            for wid, wk in cfg.workers.items()
        }
        return replace(cfg, workers=workers), w

    monkeypatch.setattr(svc, "load_config", _load_one_worker)

    # 第一次跑：forward1 成功，adversary 超时。
    def _toggle_single(lane: str, wid: str) -> None:
        if lane == "adversary" and calls["n"] == 0:
            behavior[wid] = {"ok": False, "summary": "反方超时", "error_code": "timeout"}
        else:
            behavior[wid] = {"ok": True, "reply": OK_REPLY}

    _fake_child_runner(svc, monkeypatch, spawned, on_before_run=_toggle_single)

    first = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分",
        workdir=str(repo),
        plan_path="wip/plan.md",
        plan_part=1,
    )
    svc.run_turn(first["task_id"], 1)
    r1 = svc.db.get_plan_review(first["task_id"], 1)
    assert r1 is not None and r1["status"] == "lanes_incomplete"
    # 确认结果字段只报缺 adversary，不误报缺 forward2。
    rf1 = svc.get_result(first["task_id"], 1)["plan_review"]
    assert any("adversary" in item for item in rf1["missing"])
    assert not any("forward2" in item for item in rf1["missing"])

    # 模型恢复，不改内容重送：沿用 forward1，只跑 adversary 并正常通过。
    calls["n"] = 1
    spawned.clear()
    second = svc.create_task(
        role="plan_review",
        prompt="再审第 1 部分",
        workdir=str(repo),
        plan_path="wip/plan.md",
        plan_part=1,
    )
    svc.run_turn(second["task_id"], 1)
    assert [lane for lane, _wid in spawned] == ["adversary"], spawned
    r2 = svc.db.get_plan_review(second["task_id"], 1)
    assert r2 is not None and r2["status"] == "converged" and r2["converged"] == 1


def test_single_forward_failure_does_not_retry_same_model_on_other_forward_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """单模型正向第一路非账号错误失败后，绝不把同一个模型再派到 forward2 白重跑；通知也不谎报 forward2 试过（P2-4）。"""
    behavior = {
        "opus_acc01": {"ok": False, "summary": "超时了", "error_code": "timeout"},
        "opus_acc02": {"ok": False, "summary": "超时了", "error_code": "timeout"},
    }
    svc, repo, _plan, _ = _setup(
        tmp_path,
        monkeypatch,
        behavior=behavior,
        enabled_families={"claude-opus"},
    )
    orig_load = svc.load_config

    def _load_one_worker() -> Any:
        cfg, w = orig_load()
        from dataclasses import replace

        workers = {
            wid: (replace(wk, enabled=False) if wid in ("agy_opus_acc01", "opus_acc02") else wk)
            for wid, wk in cfg.workers.items()
        }
        return replace(cfg, workers=workers), w

    monkeypatch.setattr(svc, "load_config", _load_one_worker)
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
    # 只派了 forward1 和 adversary 各一次，绝不派 forward2。
    assert [lane for lane, _wid in spawned if lane in ("forward1", "forward2")] == ["forward1"], spawned
    assert "forward2" not in [lane for lane, _wid in spawned], spawned
    row = svc.db.get_plan_review(task["task_id"], 1)
    assert row is not None and row["status"] == "lanes_incomplete"
    # P2-4：通知和原因里不谎报 forward2 试过模型。
    assert "forward2 试过" not in str(row["reason"])
    assert "forward2 试过" not in str(row["user_notice"])


def test_run_triple_turn_passes_subs_to_route_lanes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_triple_turn 调用 route_lanes 时补传 load_subscriptions_best_effort() 返回的 subs，不再传 passed（T32f）。"""
    from agent_broker import plan_triple as ptr
    from agent_broker.subscriptions import Subscriptions

    subs_file = tmp_path / "subscriptions.yaml"
    subs_file.write_text("accounts:\n  codex_acc01:\n    monthly_cost_usd: 200.0\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_BROKER_SUBSCRIPTIONS_PATH", str(subs_file))

    behavior = {
        "opus_acc01": {"ok": True, "reply": OK_REPLY},
        "neo_acc01": {"ok": True, "reply": OK_REPLY},
        "minimax_acc01": {"ok": True, "reply": OK_REPLY},
    }
    svc, repo, _plan, _ = _setup(tmp_path, monkeypatch, behavior=behavior)
    spawned: list[tuple[str, str]] = []
    _fake_child_runner(svc, monkeypatch, spawned)

    seen_kwargs: list[dict[str, Any]] = []
    orig_route_lanes = ptr.route_lanes

    def _spy_route_lanes(*args: Any, **kwargs: Any) -> Any:
        seen_kwargs.append(dict(kwargs))
        return orig_route_lanes(*args, **kwargs)

    monkeypatch.setattr(ptr, "route_lanes", _spy_route_lanes)

    task = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分",
        workdir=str(repo),
        plan_path="wip/plan.md",
        plan_part=1,
    )
    res = svc.run_turn(task["task_id"], 1)
    assert res["status"] == "completed"
    assert seen_kwargs, "route_lanes was not called"
    for kw in seen_kwargs:
        assert "passed" not in kw
        assert isinstance(kw.get("subs"), Subscriptions)
        assert kw["subs"].loaded is True
        assert "codex_acc01" in kw["subs"].accounts


def test_two_consecutive_incomplete_rounds_reuse_both_forward_lanes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连续两次 lanes_incomplete（第 1 轮 forward1 有效、第 2 轮沿用 forward1 且 forward2 有效但反方又败），
    第 3 轮不改内容重送应同时沿用 forward1 与 forward2，只跑 adversary，不重复跑一路正向（T32h）。"""
    round_no = {"n": 1}
    behavior: dict[str, dict[str, Any]] = {
        "opus_acc01": {"ok": True, "reply": OK_REPLY},
        "neo_acc01": {"ok": True, "reply": OK_REPLY},
        "minimax_acc01": {"ok": True, "reply": OK_REPLY},
    }
    svc, repo, _plan, _ = _setup(
        tmp_path,
        monkeypatch,
        behavior=behavior,
        enabled_families={"claude-opus", "gemini-neon", "minimax"},
    )
    spawned: list[tuple[str, str]] = []

    def _on_before_run(lane: str, wid: str) -> None:
        n = round_no["n"]
        if n == 1:
            # 第 1 轮：仅 forward1 成功，forward2 和 adversary 均失败。
            if lane == "forward1":
                behavior[wid] = {"ok": True, "reply": OK_REPLY}
            else:
                behavior[wid] = {"ok": False, "summary": "超时", "error_code": "timeout"}
        elif n == 2:
            # 第 2 轮：沿用 forward1，只跑 forward2 和 adversary；forward2 成功，adversary 又失败。
            if lane == "forward2":
                behavior[wid] = {"ok": True, "reply": OK_REPLY}
            else:
                behavior[wid] = {"ok": False, "summary": "反方又超时", "error_code": "timeout"}
        else:
            # 第 3 轮：全部正常。
            behavior[wid] = {"ok": True, "reply": OK_REPLY}

    _fake_child_runner(svc, monkeypatch, spawned, on_before_run=_on_before_run)

    # 第 1 轮：forward1 成功，forward2 / adversary 失败 -> lanes_incomplete
    t1 = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分（第 1 次）",
        workdir=str(repo),
        plan_path="wip/plan.md",
        plan_part=1,
    )
    svc.run_turn(t1["task_id"], 1)
    r1 = svc.db.get_plan_review(t1["task_id"], 1)
    assert r1 is not None and r1["status"] == "lanes_incomplete"

    # 第 2 轮：沿用 forward1，跑 forward2（成功）和 adversary（失败）-> 再次 lanes_incomplete
    round_no["n"] = 2
    spawned.clear()
    t2 = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分（第 2 次）",
        workdir=str(repo),
        plan_path="wip/plan.md",
        plan_part=1,
    )
    svc.run_turn(t2["task_id"], 1)
    assert "forward1" not in [lane for lane, _wid in spawned], spawned
    assert "forward2" in [lane for lane, _wid in spawned], spawned
    r2 = svc.db.get_plan_review(t2["task_id"], 1)
    assert r2 is not None and r2["status"] == "lanes_incomplete"

    # 第 3 轮：同时沿用第 1 轮的 forward1 和第 2 轮的 forward2，只跑 adversary 并通过
    round_no["n"] = 3
    spawned.clear()
    t3 = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分（第 3 次）",
        workdir=str(repo),
        plan_path="wip/plan.md",
        plan_part=1,
    )
    svc.run_turn(t3["task_id"], 1)
    assert [lane for lane, _wid in spawned] == ["adversary"], spawned
    r3 = svc.db.get_plan_review(t3["task_id"], 1)
    assert r3 is not None and r3["status"] == "converged" and r3["converged"] == 1

# ---------------------------------------------------------------------------
# P33：收敛趋势用的条数和判定（不跑模型）
# ---------------------------------------------------------------------------


def test_round_failing_count_is_none_when_the_count_cannot_be_told() -> None:
    """条数算不出来（缺一路、计划文件在审核期间改过）就是 None，不是 0（第十二节）。"""
    from agent_broker import plan_lanes as pl
    from agent_broker import plan_triple as ptr

    items = (
        pl.FindingJudgment(
            finding_id=1,
            row=pl.ROW_NEW_REPORT,
            status="open",
            blocks=True,
            code=pl.BLOCK_CODE_MUST_FIX,
            reason=pl.BLOCK_REASON_MUST_FIX,
        ),
    )
    normal = pl.RoundJudgment(False, (pl.BLOCK_CODE_MUST_FIX,), "没通过", items, failing=1)
    assert ptr.round_failing_count(normal) == 1
    # 这一轮没判出结果（必跑的路没凑齐）→ 条数算不出来。
    assert ptr.round_failing_count(None) is None
    # 挡着的东西里有不带条数的两种 → 条数也算不出来。
    changed = pl.RoundJudgment(
        False, (pl.BLOCK_CODE_FILE,), "没通过：计划文件在审核期间改过", items, failing=1
    )
    assert ptr.round_failing_count(changed) is None
    lane = pl.RoundJudgment(
        False, (pl.BLOCK_CODE_LANE,), "没通过：有一路的回答没通过核对（1 路）", items, failing=1
    )
    assert ptr.round_failing_count(lane) is None


def test_trend_from_counts_compares_with_the_previous_round() -> None:
    """第 3 轮起：还在收敛就接着审，条数持平或变多才停；这一轮或前面算不出来都不停。"""
    from agent_broker import plan_triple as ptr

    # 线上已有记录：38、11、3、1 → 一路接着审；下一轮 7 → 停下。
    history = [(1, 38), (2, 11), (3, 3), (4, 1)]
    trend = ptr.trend_from_counts(history, round_no=5, current_count=7)
    assert trend.previous == 1 and trend.previous_round_no == 4 and trend.current == 7
    assert trend.converging is False and trend.stopped is True
    assert trend.history_zh() == "第 1 轮 38 条、第 2 轮 11 条、第 3 轮 3 条、第 4 轮 1 条、第 5 轮 7 条"

    trend_ok = ptr.trend_from_counts(history[:3], round_no=4, current_count=1)
    assert trend_ok.converging is True and trend_ok.stopped is False

    # 紧邻上一轮算不出来（例如审核期间改了计划文件）：跟最近一轮算得出来的比。
    trend_skip_one = ptr.trend_from_counts([(1, 5), (2, 4), (3, None)], round_no=4, current_count=1)
    assert trend_skip_one.previous == 4 and trend_skip_one.previous_round_no == 2
    assert trend_skip_one.converging is True and trend_skip_one.stopped is False

    trend_skip_flat = ptr.trend_from_counts([(1, 5), (2, 4), (3, None)], round_no=4, current_count=4)
    assert trend_skip_flat.previous == 4 and trend_skip_flat.previous_round_no == 2
    assert trend_skip_flat.converging is False and trend_skip_flat.stopped is True

    # 前面一轮都算不出来 → 没法比出趋势，不是趋势没了，不停。
    trend_all_unknown = ptr.trend_from_counts([(1, None), (2, None)], round_no=3, current_count=1)
    assert trend_all_unknown.previous is None and trend_all_unknown.previous_round_no is None
    assert trend_all_unknown.converging is False and trend_all_unknown.stopped is False

    # 这一轮的条数算不出来（例如只因为文件在审核期间变了而失败）→ 不是趋势没了，不停，下一轮跳过它。
    trend_no_current = ptr.trend_from_counts([(2, 3)], round_no=3, current_count=None)
    assert trend_no_current.current is None
    assert trend_no_current.converging is False and trend_no_current.stopped is False


def test_failing_count_counts_the_blocking_items() -> None:
    """这一轮没通过的条数 = 照 4.9 那张表判下来还挡着的条数。"""
    from agent_broker import plan_lanes as pl
    from agent_broker import plan_triple as ptr

    items = (
        pl.FindingJudgment(
            finding_id=1,
            row=pl.ROW_NEW_REPORT,
            status="open",
            blocks=True,
            code=pl.BLOCK_CODE_MUST_FIX,
            reason=pl.BLOCK_REASON_MUST_FIX,
        ),
        pl.FindingJudgment(
            finding_id=2,
            row=pl.ROW_NEW_REPORT,
            status="open",
            blocks=True,
            code=pl.BLOCK_CODE_MUST_FIX,
            reason=pl.BLOCK_REASON_MUST_FIX,
        ),
        pl.FindingJudgment(finding_id=3, row=pl.ROW_NOT_MUST_FIX, status="open"),
    )
    judgment = pl.RoundJudgment(False, (pl.BLOCK_CODE_MUST_FIX,), "没通过", items)
    assert ptr.failing_count(judgment) == 2
    assert ptr.failing_count(None) == 0


def test_failing_count_counts_one_problem_reported_by_two_lanes() -> None:
    """同一个问题被几路或几行重复报的只算一条（4.9 的条数口径）。"""
    from agent_broker import plan_lanes as pl
    from agent_broker import plan_text as pt
    from agent_broker import plan_triple as ptr

    quoted = pt.quote_place("168", "第 1 部分写了命令", "逻辑步骤")
    same_place = pt.quote_place("168", "第 1 部分写了命令", "逻辑步骤")
    other_place = pt.quote_place("152", "第 1 部分超了一页", "逻辑步骤")
    views = (
        pl.FindingView(
            id=1, review_id=9, source="forward1", rule_id=168,
            plan_quote="第 1 部分写了命令", must_fix=True, locator=quoted, reason="写了命令",
        ),
        pl.FindingView(
            id=2, review_id=9, source="forward2", rule_id=168,
            plan_quote="第 1 部分写了命令", must_fix=True, locator=same_place, reason="写了命令",
        ),
        pl.FindingView(
            id=3, review_id=9, source="forward2", rule_id=152,
            plan_quote="第 1 部分超了一页", must_fix=True, locator=other_place, reason="超了一页",
        ),
    )
    lanes = {"forward1": (True, ""), "forward2": (True, ""), "adversary": (True, "")}
    judgment = pl.judge_round(pl.JudgeInput(review_id=9, lanes=lanes, findings=views))
    assert not judgment.passed
    # 同一处报了两遍只算一条，另一处另算一条。
    assert judgment.failing == 2
    assert ptr.failing_count(judgment) == 2
    assert "（2 条）" in judgment.reason


def test_failing_count_counts_one_problem_without_a_place_by_reason() -> None:
    """认不出「同一处」的（没有定位串）按同一条理由归并。"""
    from agent_broker import plan_lanes as pl
    from agent_broker import plan_triple as ptr

    views = (
        pl.FindingView(
            id=1, review_id=9, source="forward1", kind=pl.KIND_P0,
            must_fix=True, locator="程序退回的第一条", reason="第 1 部分里写了命令",
        ),
        pl.FindingView(
            id=2, review_id=9, source="forward2", kind=pl.KIND_P0,
            must_fix=True, locator="程序退回的第一条", reason="第 1 部分里写了命令",
        ),
        pl.FindingView(
            id=3, review_id=9, source="forward2", kind=pl.KIND_P0,
            must_fix=True, locator="程序退回的第二条", reason="第 1 部分里写了命令",
        ),
    )
    lanes = {"forward1": (True, ""), "forward2": (True, ""), "adversary": (True, "")}
    judgment = pl.judge_round(pl.JudgeInput(review_id=9, lanes=lanes, findings=views))
    assert judgment.failing == 1
    assert ptr.failing_count(judgment) == 1


def test_round_breakdown_counts_p0_p1_p2_and_must_fix_violations() -> None:
    """规则第 469 条每轮分项：同一问题去重后分别计 P0、P1、P2 和必须改的违反，不含不必改违反与实现问题。"""
    from agent_broker import plan_lanes as pl
    from agent_broker import plan_text as pt
    from agent_broker import plan_triple as ptr

    p1_loc = pt.quote_place("", "同一个逻辑漏洞", "逻辑步骤")
    v_loc = pt.quote_place("168", "第 1 部分写了命令", "逻辑步骤")
    views = (
        pl.FindingView(
            id=1, review_id=9, source="forward1", kind=pl.KIND_P0,
            must_fix=True, locator=pt.quote_place("", "结构性缺口", "方向"), reason="结构性缺口",
        ),
        pl.FindingView(
            id=2, review_id=9, source="forward1", kind=pl.KIND_P1,
            must_fix=True, locator=p1_loc, reason="逻辑漏洞",
        ),
        pl.FindingView(
            id=3, review_id=9, source="forward2", kind=pl.KIND_P1,
            must_fix=True, locator=p1_loc, reason="逻辑漏洞",
        ),
        pl.FindingView(
            id=4, review_id=9, source="forward1", kind=pl.KIND_P2,
            must_fix=False, locator=pt.quote_place("", "措辞小建议", "目的"), reason="措辞小建议",
        ),
        pl.FindingView(
            id=5, review_id=9, source="forward2", kind=pl.KIND_P2,
            must_fix=False, locator=pt.quote_place("", "措辞小建议", "目的"), reason="措辞小建议",
        ),
        pl.FindingView(
            id=6, review_id=9, source="adversary", kind=pl.KIND_VIOLATION, rule_id=168,
            must_fix=True, locator=v_loc, reason="写了命令",
        ),
        pl.FindingView(
            id=7, review_id=9, source="adversary", kind=pl.KIND_VIOLATION, rule_id=131,
            must_fix=False, locator=pt.quote_place("131", "不必改的措辞", "目的"), reason="不必改",
        ),
        pl.FindingView(
            id=8, review_id=9, source="forward1", kind=pl.KIND_IMPL_QUESTION,
            must_fix=False, locator="", reason="留给第 2 部分的实现问题",
        ),
    )
    lanes = {"forward1": (True, ""), "forward2": (True, ""), "adversary": (True, "")}
    judgment = pl.judge_round(pl.JudgeInput(review_id=9, lanes=lanes, findings=views))
    assert judgment.failing == 3
    bd = ptr.round_breakdown(judgment)
    assert bd == pl.RoundBreakdown(p0=1, p1=1, p2=1, must_fix_violations=1)
    trend = ptr.trend_from_counts(
        [(1, 3)],
        round_no=2,
        current_count=3,
        breakdowns=[(1, bd)],
        current_breakdown=bd,
    )
    assert (
        trend.history_zh()
        == "第 1 轮 3 条（P0 1、P1 1、P2 1、必须改的违反 1）、第 2 轮 3 条（P0 1、P1 1、P2 1、必须改的违反 1）"
    )


def test_failing_count_groups_multi_quote_forward_finding_before_cross_lane_dedup() -> None:
    """同一条正向意见引了多处原文被拆成多行时，先归成一条再做跨路去重；各处证据照常保留。"""
    from agent_broker import plan_lanes as pl
    from agent_broker import plan_text as pt
    from agent_broker import plan_triple as ptr

    q_steps = "第 3 步括号里写着问题一轮比一轮少。"
    q_snap = "原则快照写明审第 2 部分不按个数死公式数。"
    loc_steps = pt.quote_place("", q_steps, "逻辑步骤")
    loc_snap = pt.quote_place("", q_snap, "原则快照")
    p2_loc1 = pt.quote_place("", "目的段第一句偏长", "目的")
    p2_loc2 = pt.quote_place("", "方向段第二句偏长", "方向")

    # 模拟线上第 640 轮：forward1 和 forward2 各报一条跨小节的逻辑矛盾 P1（各自引了两处原文、拆成两行），
    # 理由措辞不同；另附一条跨两处引文的 P2。
    views = (
        pl.FindingView(
            id=65, review_id=640, source="forward1", kind=pl.KIND_P1,
            plan_quote=q_steps, must_fix=True, locator=loc_steps, reason="第 3 步括号和原则快照相撞",
        ),
        pl.FindingView(
            id=66, review_id=640, source="forward1", kind=pl.KIND_P1,
            plan_quote=q_snap, must_fix=True, locator=loc_snap, reason="第 3 步括号和原则快照相撞",
        ),
        pl.FindingView(
            id=77, review_id=640, source="forward2", kind=pl.KIND_P1,
            plan_quote=q_steps, must_fix=True, locator=loc_steps, reason="逻辑步骤与原则快照口径冲突",
        ),
        pl.FindingView(
            id=78, review_id=640, source="forward2", kind=pl.KIND_P1,
            plan_quote=q_snap, must_fix=True, locator=loc_snap, reason="逻辑步骤与原则快照口径冲突",
        ),
        pl.FindingView(
            id=79, review_id=640, source="forward1", kind=pl.KIND_P2,
            plan_quote="目的段第一句偏长", must_fix=False, locator=p2_loc1, reason="两处措辞可精简",
        ),
        pl.FindingView(
            id=80, review_id=640, source="forward1", kind=pl.KIND_P2,
            plan_quote="方向段第二句偏长", must_fix=False, locator=p2_loc2, reason="两处措辞可精简",
        ),
        pl.FindingView(
            id=81, review_id=640, source="forward2", kind=pl.KIND_P2,
            plan_quote="方向段第二句偏长", must_fix=False, locator=p2_loc2, reason="文字略显冗长",
        ),
    )
    lanes = {"forward1": (True, ""), "forward2": (True, ""), "adversary": (True, "")}
    judgment = pl.judge_round(pl.JudgeInput(review_id=640, lanes=lanes, findings=views))
    assert not judgment.passed
    # 四行 P1 证据与三行 P2 证据全部保留，但计数归并成 1 个 P1、1 个 P2。
    assert len(judgment.items) == 7
    assert sum(1 for item in judgment.items if item.blocks) == 4
    assert judgment.failing == 1
    assert ptr.failing_count(judgment) == 1
    assert "（1 条）" in judgment.reason
    assert ptr.round_breakdown(judgment) == pl.RoundBreakdown(p0=0, p1=1, p2=1, must_fix_violations=0)

    # 端到端验证 finding_rows_from_check 拆出多行证据后，judge_round 同样只计 1 条。
    sample_plan = f"### 逻辑步骤\n{q_steps}\n\n### 原则快照\n{q_snap}\n"
    f = pl.Finding(
        level="P1",
        plan_quotes=(q_steps, q_snap),
        what="第 3 步括号和原则快照相撞",
        trigger="送审第 2 部分时按两个相反口径判。",
        effect="审核结论前后打架。",
        raw={"level": "P1", "plan_quotes": [q_steps, q_snap], "what": "第 3 步括号和原则快照相撞"},
    )
    check = pl.LaneCheck(lane="forward1", state=pl.LaneState(lane="forward1"), findings={f.key: f})
    rows = ptr.finding_rows_from_check("forward1", check, plan_text=sample_plan, book=None)
    assert len(rows) == 2
    built_views = [
        pl.FindingView.from_row({**row, "id": idx, "review_id": 641, "source": "forward1"})
        for idx, row in enumerate(rows, 1)
    ]
    j2 = pl.judge_round(pl.JudgeInput(review_id=641, lanes=lanes, findings=built_views))
    assert j2.failing == 1 and len(j2.items) == 2


