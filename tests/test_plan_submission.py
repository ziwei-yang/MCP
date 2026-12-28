"""T9：送审入口检查。

每个用例都用临时目录里的库、配置和计划文件，不碰线上的库和配置。
新审核的总开关默认是关的；关着的时候旧行为一个字节都不变，这条由
test_legacy_plan_not_checked 管住。
"""

from __future__ import annotations

import argparse
import io
import itertools
import json
import os
from pathlib import Path
import subprocess
import time
from contextlib import redirect_stdout
from typing import Any

import pytest

import agent_broker.cli as cli_mod
from agent_broker import plan_submission as ps
from agent_broker import plan_text as pt
from agent_broker.config import DEFAULT_CONFIG_YAML, PlanReviewSettings
from agent_broker.db import (
    BrokerDB,
    PLAN_GATE_ENABLED_FLAG_KEY,
    PLAN_GATE_REVIEW_SCHEME_FLAG_KEY,
)
from agent_broker.runner import BrokerService

REL = "wip/plan.md"
_SEQ = itertools.count(1)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


def _make_service(tmp_path: Path) -> BrokerService:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    return BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")


def _enable_new_review(db: BrokerDB) -> None:
    """打开总开关，方案记成 triple（新审核）。"""
    ts = time.time()
    with db.immediate() as conn:
        for key, value in (
            (PLAN_GATE_ENABLED_FLAG_KEY, "1"),
            (PLAN_GATE_REVIEW_SCHEME_FLAG_KEY, "triple"),
        ):
            conn.execute(
                "INSERT OR REPLACE INTO runtime_flags(key, value, updated_at) VALUES (?, ?, ?)",
                (key, value, ts),
            )


def _plan_text(*, status: str = "审核中", front: str = "", pad: str = "") -> str:
    """一份第 1 部分没有技术词的计划（front/pad 用来塞进违规内容）。"""
    return (
        "# 计划标题\n"
        "\n"
        f"状态：{status}。\n"
        "\n"
        "## 目的\n"
        "\n"
        f"{front}{pad}\n"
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


def _write_plan(repo: Path, text: str) -> Path:
    path = repo / REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _insert_review(
    db: BrokerDB,
    *,
    repo_root: str,
    part: int = 1,
    status: str = "pending",
    converged: int = 0,
    part1_sha256: str | None = None,
    body_norm_sha256: str | None = None,
    reason: str | None = None,
    scheme: str = "triple",
    created_at: float | None = None,
    submitted_path: str | None = None,
) -> dict[str, Any]:
    ts = created_at if created_at is not None else time.time()
    tid = f"t-review-{next(_SEQ):04d}"
    path = submitted_path if submitted_path is not None else f"{repo_root}/{REL}"
    with db.immediate() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO tasks(task_id, role, mode, repo_root, workdir, target_branch,"
            " base_oid, created_at, updated_at) VALUES (?, 'plan_review', 'read_only', ?, ?, 'main',"
            " 'abc', ?, ?)",
            (tid, repo_root, repo_root, ts, ts),
        )
        conn.execute(
            "INSERT OR IGNORE INTO turns(task_id, turn_id, prompt, status, created_at)"
            " VALUES (?, 1, 'p', 'queued', ?)",
            (tid, ts),
        )
        conn.execute(
            "INSERT INTO plan_reviews(review_task_id, review_turn_id, plan_repo_root, plan_rel_path,"
            " plan_part, submitted_path, submitted_body_sha256, submitted_has_marker, scheme, status,"
            " converged, reason, part1_sha256, body_norm_sha256, created_at)"
            " VALUES (?, 1, ?, ?, ?, ?, 'deadbeef', 1, ?, ?, ?, ?, ?, ?, ?)",
            (
                tid,
                repo_root,
                REL,
                part,
                path,
                scheme,
                status,
                converged,
                reason,
                part1_sha256,
                body_norm_sha256,
                ts,
            ),
        )
        row = conn.execute(
            "SELECT * FROM plan_reviews WHERE review_task_id=? AND review_turn_id=1", (tid,)
        ).fetchone()
    assert row is not None
    return dict(row)


def _set_review_status(db: BrokerDB, review_id: int, *, status: str, reason: str | None = None) -> None:
    with db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET status=?, reason=? WHERE id=?",
            (status, reason, review_id),
        )


def _findings(db: BrokerDB, review_id: int) -> list[dict[str, Any]]:
    with db.readonly() as conn:
        rows = conn.execute(
            "SELECT * FROM plan_findings WHERE review_id=? ORDER BY id", (review_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def _set_finding_status(db: BrokerDB, review_id: int, status: str) -> None:
    with db.immediate() as conn:
        conn.execute(
            "UPDATE plan_findings SET status=? WHERE review_id=?", (status, review_id)
        )


def _insert_objection(db: BrokerDB, finding_id: int) -> int:
    ts = time.time()
    with db.immediate() as conn:
        cur = conn.execute(
            "INSERT INTO plan_objections(finding_id, author_reason, created_at) VALUES (?, ?, ?)",
            (finding_id, "作者不同意这一条。", ts),
        )
    return int(cur.lastrowid)


def _insert_continue_quote(db: BrokerDB, *, repo_root: str, part: int, quoted_at: float) -> None:
    with db.immediate() as conn:
        conn.execute(
            "INSERT INTO user_quotes(purpose, plan_repo_root, plan_rel_path, plan_part, quote,"
            " quoted_at, created_at) VALUES ('continue', ?, ?, ?, '继续', ?, ?)",
            (repo_root, REL, part, quoted_at, quoted_at),
        )


def _gate(
    db: BrokerDB,
    pr: dict[str, Any],
    *,
    role: str = "plan_review",
    settings: PlanReviewSettings | None = None,
) -> ps.SubmissionGateResult:
    return ps.gate_submission(
        db,
        task={"task_id": pr["review_task_id"], "role": role, "parent_task_id": None},
        turn={"turn_id": int(pr["review_turn_id"])},
        pr=pr,
        settings=settings or PlanReviewSettings(),
    )


def _setup_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[BrokerService, Path, list[str], dict[str, Any]]:
    """起一个跑得起来的 runner：模型用假的，只看有没有派模型。"""
    import sys

    from agent_broker.adapters.base import LaunchPlan, ParsedTurnResult
    from agent_broker.models import QuotaSnapshot, WindowUsage
    from agent_broker.proc import compute_cred_fingerprint
    from agent_broker.router import compute_subject_hash, make_quota_scope_id

    repo = _init_git_repo(tmp_path / "repo")
    svc = _make_service(tmp_path)
    (tmp_path / "review_policy.yaml").write_text("fanout: 1\n", encoding="utf-8")
    monkeypatch.delenv("AGENT_BROKER_REVIEW_POLICY", raising=False)
    monkeypatch.delenv("AGENT_BROKER_PLAN_REVIEW", raising=False)
    cfg_loaded, _ = svc.load_config()
    now = time.time()
    sh = compute_subject_hash("codex@example.com")
    sc = make_quota_scope_id("codex", sh, "default")
    svc.db.commit_probe_snapshot(
        cfg_loaded,
        "codex_acc01",
        "codex@example.com",
        None,
        probe_seq=1,
        probe_started_at=now - 2,
        snapshots=[
            QuotaSnapshot(
                quota_scope_id=sc,
                driver="codex",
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

    captured_prompts: list[str] = []
    mock_spec: dict[str, Any] = {
        "ok": True,
        "reply": "PLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=无 根源消灭=不适用",
        "session_id": "sess-1",
    }

    class _MockCodexAdapter:
        driver_id = "codex"
        declared_buckets = frozenset({"default"})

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
            captured_prompts.append(prompt)
            payload = json.dumps(mock_spec, ensure_ascii=False)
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
            reply = spec["reply"]
            return ParsedTurnResult(
                ok=bool(spec.get("ok", True)),
                summary_text=reply[:4000],
                session_id=spec.get("session_id"),
                resolved_model=expected_model,
                final_reply_text=reply,
            )

    svc.registry.register(_MockCodexAdapter())
    return svc, repo, captured_prompts, mock_spec


# ---------------------------------------------------------------------------
# 1. 第 1 部分的程序检查
# ---------------------------------------------------------------------------


def test_part1_over_limit_returned_without_running_reviewers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第 1 部分超过一页就退回，退回的时候一个模型都不派。"""
    svc, repo, captured_prompts, _spec = _setup_runner(tmp_path, monkeypatch)
    _enable_new_review(svc.db)
    plan = _write_plan(repo, _plan_text(pad="字" * 3100))

    created = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分",
        workdir=str(repo),
        worker="codex_acc01",
        plan_path=str(plan),
        plan_part=1,
    )
    # 回执里带着同样的结果（总开关开着才多这一段）。
    assert created["plan_precheck"]["ok"] is False
    assert created["plan_precheck"]["status"] == "precheck_rejected"

    res = svc.run_turn(created["task_id"], 1)

    assert captured_prompts == [], "退回的时候不该派任何模型"
    assert res["status"] == "completed"
    row = svc.db.get_plan_review(created["task_id"], 1)
    assert row is not None
    assert row["status"] == "precheck_rejected"
    assert row["converged"] == 0
    assert "超过上限" in str(row["reason"])
    notice = str(res["summary"]["plan_review_notice"])
    assert "退回" in notice
    assert "两条出路" in notice


def test_part1_with_filename_returned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第 1 部分里有带行号的文件位置就退回，程序查到的问题写进 plan_findings；单独文件名不退回。"""
    svc, repo, captured_prompts, _spec = _setup_runner(tmp_path, monkeypatch)
    _enable_new_review(svc.db)
    plan = _write_plan(repo, _plan_text(front="这里提到了 plan.md:12 这个位置。\n\n"))

    created = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分",
        workdir=str(repo),
        worker="codex_acc01",
        plan_path=str(plan),
        plan_part=1,
    )
    res = svc.run_turn(created["task_id"], 1)

    assert captured_prompts == []
    row = svc.db.get_plan_review(created["task_id"], 1)
    assert row is not None
    assert row["status"] == "precheck_rejected"
    assert "plan.md:12" in str(row["reason"])
    assert "文件名、路径" not in str(res["summary"]["plan_review_notice"])
    assert "带行号的文件位置" in str(res["summary"]["plan_review_notice"])

    findings = _findings(svc.db, int(row["id"]))
    assert len(findings) == 1
    assert findings[0]["source"] == "program"
    assert "plan.md:12" in str(findings[0]["locator"])
    assert str(findings[0]["plan_quote"]).startswith("这里提到了")
    assert findings[0]["status"] == "open"
    assert res["summary"]["plan_review"]["status"] == "precheck_rejected"

    # 单独文件名和不带行号路径不再退回。
    plan.write_text(_plan_text(front="这里提到了 plan.md 和 doc/05_design_principles.md。\n\n"), encoding="utf-8")
    created_ok = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分",
        workdir=str(repo),
        worker="codex_acc01",
        plan_path=str(plan),
        plan_part=1,
    )
    assert created_ok["plan_precheck"]["ok"] is True


def test_precheck_runs_every_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """每一轮送审都跑一遍程序检查，不只是第一轮。"""
    svc, repo, captured_prompts, _spec = _setup_runner(tmp_path, monkeypatch)
    _enable_new_review(svc.db)
    plan = _write_plan(repo, _plan_text(pad="字" * 3100))

    created = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分",
        workdir=str(repo),
        worker="codex_acc01",
        plan_path=str(plan),
        plan_part=1,
    )
    tid = created["task_id"]
    r1 = svc.run_turn(tid, 1)
    assert r1["summary"]["plan_review"]["status"] == "precheck_rejected"

    # 作者把字数压回去，但又写进了文件名：第 2 轮照样要退回。
    plan.write_text(_plan_text(front="这里提到了 plan.md:12 这个位置。\n\n"), encoding="utf-8")
    svc.reply_task(tid, expected_turn_id=1, prompt="改好了，再看一遍")
    r2 = svc.run_turn(tid, 2)
    assert captured_prompts == []
    assert r2["summary"]["plan_review"]["status"] == "precheck_rejected"

    # 第 3 轮干净了，才轮到模型。
    plan.write_text(_plan_text(), encoding="utf-8")
    svc.reply_task(tid, expected_turn_id=2, prompt="又改好了")
    r3 = svc.run_turn(tid, 3)
    assert len(captured_prompts) == 1
    assert r3["status"] == "completed"
    assert r3["summary"]["plan_review"]["status"] != "precheck_rejected"


def test_precheck_uses_same_counter_as_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """程序检查和 plan-check 用同一个计数器；上限取 plan_review.yaml 的值。"""
    svc, repo, captured_prompts, _spec = _setup_runner(tmp_path, monkeypatch)
    _enable_new_review(svc.db)
    plan = _write_plan(repo, _plan_text(pad="字" * 3100))

    ns = argparse.Namespace(cmd="plan-check", path=str(plan))
    out = io.StringIO()
    with redirect_stdout(out):
        cli_mod._cmd_plan_text(ns)
    cli_payload = json.loads(out.getvalue().splitlines()[0])

    created = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分",
        workdir=str(repo),
        worker="codex_acc01",
        plan_path=str(plan),
        plan_part=1,
    )
    res = svc.run_turn(created["task_id"], 1)
    assert captured_prompts == []
    reason = str(res["summary"]["plan_review"]["reason"])
    assert f"{cli_payload['count']} 字" in reason
    assert f"上限 {cli_payload['limit']}" in reason

    # 上限改了（plan_review.yaml），同一个计数器、新的上限。
    (tmp_path / "plan_review.yaml").write_text(
        "plan_review:\n  part1_char_limit: 10\n", encoding="utf-8"
    )
    plan.write_text(_plan_text(), encoding="utf-8")
    svc.reply_task(created["task_id"], expected_turn_id=1, prompt="再看一遍")
    res2 = svc.run_turn(created["task_id"], 2)
    reason2 = str(res2["summary"]["plan_review"]["reason"])
    small = pt.evaluate_part1(plan.read_text(encoding="utf-8"))
    assert f"{small.count} 字" in reason2
    assert "上限 10" in reason2


# ---------------------------------------------------------------------------
# 2. 旧办法的计划不检查
# ---------------------------------------------------------------------------


def test_legacy_plan_not_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """总开关关着不跑程序检查；开着以后，启用前送审过的计划下一次送审第 1 部分照样检查。"""
    svc, repo, captured_prompts, _spec = _setup_runner(tmp_path, monkeypatch)
    plan = _write_plan(repo, _plan_text(front="这里提到了 plan.md:12 这个位置。\n\n"))

    # 总开关关着（默认）。
    created = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分",
        workdir=str(repo),
        worker="codex_acc01",
        plan_path=str(plan),
        plan_part=1,
    )
    # 总开关关着的时候，回执和从前逐字节相同：没有多出来的键。
    assert "plan_precheck" not in created

    res = svc.run_turn(created["task_id"], 1)
    assert len(captured_prompts) == 1, "旧办法照旧跑审核"
    row = svc.db.get_plan_review(created["task_id"], 1)
    assert row is not None
    assert row["status"] != "precheck_rejected"

    # 开关开着：不分新旧计划，启用前就送审过、收敛过的，再送第 1 部分也要过程序检查。
    captured_prompts.clear()
    _enable_new_review(svc.db)
    _insert_review(
        svc.db,
        repo_root=str(repo.resolve()),
        part=1,
        status="converged",
        converged=1,
        scheme="legacy",
    )
    created2 = svc.create_task(
        role="plan_review",
        prompt="审第 1 部分",
        workdir=str(repo),
        worker="codex_acc01",
        plan_path=str(plan),
        plan_part=1,
    )
    assert created2["plan_precheck"]

    svc.run_turn(created2["task_id"], 1)
    assert captured_prompts == []
    row2 = svc.db.get_plan_review(created2["task_id"], 1)
    assert row2 is not None
    assert (row2["scheme"], row2["status"]) == ("triple", "precheck_rejected")


def test_part2_accepted_when_pre_enable_part1_converged(tmp_path: Path) -> None:
    """启用前两路收敛的第 1 部分照认，第 2 部分照收；启用前已在途且未进 triple 的仍放行，
    一旦走过 triple 第 1 部分且没通过就退回 part1_not_passed。"""
    db = BrokerDB(tmp_path / "state.db")
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo, _plan_text())
    repo_root = str(repo.resolve())
    _insert_review(
        db, repo_root=repo_root, part=1, status="converged", converged=1, scheme="legacy", submitted_path=str(plan)
    )
    _enable_new_review(db)

    pr = _insert_review(db, repo_root=repo_root, part=2, scheme="legacy", submitted_path=str(plan))
    res = _gate(db, pr)
    assert (res.ok, res.applied, res.reason) == (True, True, "第 1 部分通过了，可以送第 2 部分")

    # 启用前已在途且未进过 triple 第 1 部分：即便有两路未收敛记录，1A 下第 2 部分仍放行。
    _insert_review(
        db, repo_root=repo_root, part=1, status="not_converged", scheme="legacy", submitted_path=str(plan)
    )
    pr = _insert_review(db, repo_root=repo_root, part=2, scheme="legacy", submitted_path=str(plan))
    res = _gate(db, pr)
    assert (res.ok, res.status) == (True, "")

    # 一旦进入 scheme='triple' 审第 1 部分且未通过，送第 2 部分就必须退回。
    _insert_review(
        db, repo_root=repo_root, part=1, status="not_converged", scheme="triple", submitted_path=str(plan)
    )
    pr = _insert_review(db, repo_root=repo_root, part=2, scheme="legacy", submitted_path=str(plan))
    res = _gate(db, pr)
    assert (res.ok, res.status) == (False, "part1_not_passed")


def test_part2_submission_allows_pre_enable_in_flight_plan_without_part1(tmp_path: Path) -> None:
    """T32g（1A）：启用前已在途（仅有第 2 部分审核记录或早期合入记录）的老计划送审第 2 部分放行；
    启用后新建且没审过第 1 部分的计划仍退回 part1_not_passed。"""
    db = BrokerDB(tmp_path / "state.db")
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo, _plan_text())
    repo_root = str(repo.resolve())

    # 场景 A：启用前仅有第 2 部分审核记录（从没审过第 1 部分）。
    _insert_review(
        db,
        repo_root=repo_root,
        part=2,
        status="not_converged",
        scheme="legacy",
        created_at=time.time() - 60.0,
        submitted_path=str(plan),
    )
    _enable_new_review(db)
    pr = _insert_review(db, repo_root=repo_root, part=2, scheme="legacy", submitted_path=str(plan))
    res = _gate(db, pr)
    assert (res.ok, res.applied, res.status) == (True, True, "")

    # 场景 B：启用前仅有 apply_journals 合入记录，无 plan_reviews 记录。
    rel_aj = "wip/pre_from_journal.md"
    plan_aj = repo / rel_aj
    plan_aj.write_text(_plan_text(), encoding="utf-8")
    early_ts = time.time() - 120.0
    with db.immediate() as conn:
        conn.execute(
            "INSERT INTO apply_journals(journal_id, task_id, turn_id, repo_root, target_branch, "
            "base_oid, pre_index_tree, patch_sha256, per_path_hashes_json, status, created_at, "
            "updated_at, plan_paths_json) "
            "VALUES ('j-sub-1', 't-sub-1', 1, ?, 'main', 'abc', 'tree', 'sha', '[]', 'applied', ?, ?, ?)",
            (
                repo_root,
                early_ts,
                early_ts,
                json.dumps([{"plan_repo_root": repo_root, "plan_rel_path": rel_aj}]),
            ),
        )
    pr_aj = _insert_review(db, repo_root=repo_root, part=2, scheme="legacy", submitted_path=str(plan_aj))
    with db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET plan_rel_path=? WHERE review_task_id=? AND review_turn_id=1",
            (rel_aj, pr_aj["review_task_id"]),
        )
    pr_aj["plan_rel_path"] = rel_aj
    res_aj = _gate(db, pr_aj)
    assert (res_aj.ok, res_aj.applied, res_aj.status) == (True, True, "")

    # 场景 C：启用后新建、第 1 部分没审过的计划仍拦在 part1_not_passed。
    rel_new = "wip/post_new_plan.md"
    plan_new = repo / rel_new
    plan_new.write_text(_plan_text(), encoding="utf-8")
    pr_new = _insert_review(db, repo_root=repo_root, part=2, scheme="legacy", submitted_path=str(plan_new))
    with db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET plan_rel_path=? WHERE review_task_id=? AND review_turn_id=1",
            (rel_new, pr_new["review_task_id"]),
        )
    pr_new["plan_rel_path"] = rel_new
    res_new = _gate(db, pr_new)
    assert (res_new.ok, res_new.status) == (False, "part1_not_passed")


def test_part2_submission_allows_pre_enable_plan_with_only_dispatched_task(tmp_path: Path) -> None:
    """T32g 补充认定：启用前派过活、但没审过也没合过的旧计划，送审第 2 部分照旧放行（1A）。

    启用前为这份计划建过审核记录行（这一轮没审出结果，比如被程序当场退回），
    就是"启用前已在途"；启用以后新建的计划没有这种记录，仍然退回 part1_not_passed。
    """
    db = BrokerDB(tmp_path / "state.db")
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo, _plan_text())
    repo_root = str(repo.resolve())

    # 启用前派过活：审核记录行建了，但这一轮没审出结果。
    _insert_review(
        db,
        repo_root=repo_root,
        part=1,
        status="precheck_rejected",
        scheme="legacy",
        created_at=time.time() - 60.0,
        submitted_path=str(plan),
    )
    _enable_new_review(db)
    pr = _insert_review(db, repo_root=repo_root, part=2, scheme="legacy", submitted_path=str(plan))
    res = _gate(db, pr)
    assert (res.ok, res.applied, res.status) == (True, True, "")

    # 启用以后新建、没有任何启用前任务记录的计划（另一个仓，路径对不上）：仍然退回。
    repo2 = _init_git_repo(tmp_path / "repo_after_enable")
    new_plan = _write_plan(repo2, _plan_text())
    pr_new = _insert_review(
        db,
        repo_root=str(repo2.resolve()),
        part=2,
        scheme="legacy",
        created_at=time.time(),
        submitted_path=str(new_plan),
    )
    res_new = _gate(db, pr_new)
    assert (res_new.ok, res_new.status) == (False, "part1_not_passed")


def test_part2_submission_still_blocks_new_plan_without_part1(tmp_path: Path) -> None:
    """T32g：启用后新建、没审第 1 部分的计划送第 2 部分被拦；重复启用或退回 legacy 再启用后仍被拦。"""
    db = BrokerDB(tmp_path / "state.db")
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo, _plan_text())
    repo_root = str(repo.resolve())

    t0 = time.time() - 60.0
    db.set_plan_gate_settings(enabled=True, review_scheme="triple", now=t0)

    # 1. 初次送审第 2 部分：被退回并写入 status='part1_not_passed'。
    pr1 = _insert_review(
        db, repo_root=repo_root, part=2, scheme="legacy", created_at=t0 + 10.0, submitted_path=str(plan)
    )
    res1 = _gate(db, pr1)
    assert (res1.ok, res1.status) == (False, "part1_not_passed")

    # 2. 重复执行启用命令后，启用时间不漂移，新计划仍被拦。
    db.set_plan_gate_settings(enabled=True, review_scheme="triple", now=t0 + 20.0)
    pr2 = _insert_review(
        db, repo_root=repo_root, part=2, scheme="legacy", created_at=t0 + 25.0, submitted_path=str(plan)
    )
    res2 = _gate(db, pr2)
    assert (res2.ok, res2.status) == (False, "part1_not_passed")

    # 3. 退回 legacy 再重新启用 triple：退回记录不算有效历史，新计划仍被拦。
    db.set_plan_gate_scheme("legacy", now=t0 + 30.0)
    db.set_plan_gate_settings(enabled=True, review_scheme="triple", now=t0 + 40.0)
    pr3 = _insert_review(
        db, repo_root=repo_root, part=2, scheme="legacy", created_at=t0 + 45.0, submitted_path=str(plan)
    )
    res3 = _gate(db, pr3)
    assert (res3.ok, res3.status) == (False, "part1_not_passed")

    # 4. 仅留下 legacy/NULL precheck_rejected 的新计划，退回重开后同样不被误判为旧计划。
    rel_pre = "wip/post_precheck_only.md"
    plan_pre = repo / rel_pre
    plan_pre.write_text(_plan_text(), encoding="utf-8")
    pr_pre = _insert_review(
        db,
        repo_root=repo_root,
        part=1,
        status="precheck_rejected",
        scheme="legacy",
        created_at=t0 + 15.0,
        submitted_path=str(plan_pre),
    )
    with db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET plan_rel_path=? WHERE review_task_id=? AND review_turn_id=1",
            (rel_pre, pr_pre["review_task_id"]),
        )
    pr_pre_p2 = _insert_review(
        db, repo_root=repo_root, part=2, scheme="legacy", created_at=t0 + 50.0, submitted_path=str(plan_pre)
    )
    with db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET plan_rel_path=? WHERE review_task_id=? AND review_turn_id=1",
            (rel_pre, pr_pre_p2["review_task_id"]),
        )
    pr_pre_p2["plan_rel_path"] = rel_pre
    res_pre = _gate(db, pr_pre_p2)
    assert (res_pre.ok, res_pre.status) == (False, "part1_not_passed")


def test_part2_does_not_hit_triple_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """第 2 部分两路连着 7 轮没收敛，第 8 轮送审照收、照样派两路，不记轮次、不写到上限的通知。"""
    import test_plan_triple as _t10

    workers = ("opus_acc01", "neo_acc01", "minimax_acc01", "glm_acc01", "deepseek_acc01", "codex_acc01")
    svc, repo, plan, _ = _t10._setup(
        tmp_path, monkeypatch, behavior={wid: {"ok": True, "reply": _t10.P1_REPLY} for wid in workers}
    )
    spawned: list[tuple[str, str]] = []
    _t10._fake_child_runner(svc, monkeypatch, spawned)
    _insert_review(
        svc.db,
        repo_root=str(repo.resolve()),
        part=1,
        status="converged",
        converged=1,
        part1_sha256=pt.part1_sha256(plan.read_bytes()),
        submitted_path=str(plan),
    )
    for round_no in range(1, 9):
        spawned.clear()
        created = svc.create_task(
            role="plan_review", prompt="审第 2 部分", workdir=str(repo), plan_path=REL, plan_part=2
        )
        res = svc.run_turn(created["task_id"], 1)
        row = svc.db.get_plan_review(created["task_id"], 1)
        assert row is not None
        assert row["status"] == "not_converged", (round_no, row["status"], row["reason"])
        assert "dual_review" in res["summary"] and len(spawned) == 2, round_no
        assert row["round_no"] is None and not row["counts_round"]
    assert [n for n in svc.db.list_plan_notices(limit=50) if n["kind"] == ps.NOTICE_KIND_ROUND_CAP] == []


# ---------------------------------------------------------------------------
# 3. 旧 MCP 会话送审的固定行也照查
# ---------------------------------------------------------------------------


def test_old_mcp_session_fixed_lines_also_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧 MCP 会话用固定行（计划路径：/审核部分：）送审的，一样要过入口检查。"""
    svc, repo, captured_prompts, _spec = _setup_runner(tmp_path, monkeypatch)
    _enable_new_review(svc.db)
    _write_plan(repo, _plan_text(front="这里提到了 plan.md:12 这个位置。\n\n"))

    created = svc.create_task(
        role="plan_review",
        prompt="请审核以下计划：\n计划路径：wip/plan.md\n审核部分：1\n重点看第 1 部分。",
        workdir=str(repo),
        worker="codex_acc01",
    )
    res = svc.run_turn(created["task_id"], 1)

    assert captured_prompts == []
    row = svc.db.get_plan_review(created["task_id"], 1)
    assert row is not None
    assert row["status"] == "precheck_rejected"
    assert "plan.md:12" in str(row["reason"])


# ---------------------------------------------------------------------------
# 4. 送第 2 部分之前看第 1 部分的状态
# ---------------------------------------------------------------------------


def test_part2_refused_when_part1_missing_or_not_passed_or_changed(tmp_path: Path) -> None:
    """第 1 部分没审过、没通过、改过，第 2 部分都送不进去。"""
    db = BrokerDB(tmp_path / "state.db")
    _enable_new_review(db)
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo, _plan_text())
    repo_root = str(repo.resolve())

    # 第 1 部分没有记录。
    pr = _insert_review(db, repo_root=repo_root, part=2, submitted_path=str(plan))
    res = _gate(db, pr)
    assert res.ok is False
    assert res.status == "part1_not_passed"
    assert "还没有审过" in res.reason

    # 第 1 部分没通过。
    _insert_review(
        db,
        repo_root=repo_root,
        part=1,
        status="not_converged",
        reason="还有必须改的问题没改",
        submitted_path=str(plan),
    )
    pr = _insert_review(db, repo_root=repo_root, part=2, submitted_path=str(plan))
    res = _gate(db, pr)
    assert res.ok is False
    assert res.status == "part1_not_passed"
    assert "没通过" in res.reason

    # 第 1 部分审完之后又改过。
    _insert_review(
        db,
        repo_root=repo_root,
        part=1,
        status="converged",
        converged=1,
        part1_sha256="0" * 64,
        submitted_path=str(plan),
    )
    pr = _insert_review(db, repo_root=repo_root, part=2, submitted_path=str(plan))
    res = _gate(db, pr)
    assert res.ok is False
    assert res.status == "part1_not_passed"
    assert "改过" in res.reason


def test_part2_accepted_after_status_only_edit(tmp_path: Path) -> None:
    """只改状态行，第 1 部分还是通过，第 2 部分照收。"""
    db = BrokerDB(tmp_path / "state.db")
    _enable_new_review(db)
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo, _plan_text(status="审核中"))
    repo_root = str(repo.resolve())

    before = plan.read_bytes()
    _insert_review(
        db,
        repo_root=repo_root,
        part=1,
        status="converged",
        converged=1,
        part1_sha256=pt.part1_sha256(before),
        body_norm_sha256=pt.body_norm_sha256(before),
        submitted_path=str(plan),
    )

    # 只改状态行，正文一个字没动。
    plan.write_text(_plan_text(status="执行中"), encoding="utf-8")
    assert pt.part1_sha256(plan.read_bytes()) == pt.part1_sha256(before)

    pr = _insert_review(db, repo_root=repo_root, part=2, submitted_path=str(plan))
    res = _gate(db, pr)
    assert res.ok is True
    assert res.applied is True


# ---------------------------------------------------------------------------
# 5. 同一处已经定了或者放行了，不再退回
# ---------------------------------------------------------------------------


def _reject_once_then_settle(db: BrokerDB, repo_root: str, plan: Path, status: str) -> None:
    """先被程序退回一次，把这一处记成给定状态。"""
    pr = _insert_review(db, repo_root=repo_root, part=1, submitted_path=str(plan))
    res = _gate(db, pr)
    assert res.ok is False
    assert res.status == "precheck_rejected"
    findings = _findings(db, int(pr["id"]))
    assert len(findings) == 1
    _set_finding_status(db, int(pr["id"]), status)


def test_precheck_hit_waived_is_not_returned_again(tmp_path: Path) -> None:
    """原话放行过的那一处，程序不再退回。"""
    db = BrokerDB(tmp_path / "state.db")
    _enable_new_review(db)
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo, _plan_text(front="这里提到了 plan.md:12 这个位置。\n\n"))
    repo_root = str(repo.resolve())

    _reject_once_then_settle(db, repo_root, plan, ps.FINDING_STATUS_WAIVED)

    pr = _insert_review(db, repo_root=repo_root, part=1, submitted_path=str(plan))
    res = _gate(db, pr)
    assert res.ok is True
    assert res.status == ""
    assert _findings(db, int(pr["id"])) == []


def test_precheck_hit_settled_is_not_returned_again(tmp_path: Path) -> None:
    """异议成立、记成已定的那一处，程序不再退回。"""
    db = BrokerDB(tmp_path / "state.db")
    _enable_new_review(db)
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo, _plan_text(front="这里提到了 plan.md:12 这个位置。\n\n"))
    repo_root = str(repo.resolve())

    _reject_once_then_settle(db, repo_root, plan, ps.FINDING_STATUS_SETTLED)

    pr = _insert_review(db, repo_root=repo_root, part=1, submitted_path=str(plan))
    res = _gate(db, pr)
    assert res.ok is True
    assert res.status == ""


# ---------------------------------------------------------------------------
# 6. 有异议没定，不拦送审
# ---------------------------------------------------------------------------


def test_resubmit_while_objection_pending_is_normal_round(tmp_path: Path) -> None:
    """异议待使用者定时，作者改别的问题再送：第 1 部分照常收，轮次照计。"""
    db = BrokerDB(tmp_path / "state.db")
    _enable_new_review(db)
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo, _plan_text(front="这里提到了 plan.md:12 这个位置。\n\n"))
    repo_root = str(repo.resolve())

    pr1 = _insert_review(db, repo_root=repo_root, part=1, submitted_path=str(plan))
    res1 = _gate(db, pr1)
    assert res1.ok is False
    findings = _findings(db, int(pr1["id"]))
    assert len(findings) == 1

    # 作者提了异议，这条交使用者定；这一轮结算成「没通过」，理由是「还有异议没定」。
    _insert_objection(db, int(findings[0]["id"]))
    _set_finding_status(db, int(pr1["id"]), ps.FINDING_STATUS_TO_USER)
    _set_review_status(db, int(pr1["id"]), status="not_converged", reason="还有异议没定")

    # 作者改别的问题再送。
    pr2 = _insert_review(db, repo_root=repo_root, part=1, submitted_path=str(plan))
    res2 = _gate(db, pr2)
    assert res2.ok is True, "异议等不等使用者不拦送审"

    # 提异议那一轮的状态和轮次都不因为提异议而变。
    row1 = db.get_plan_review(pr1["review_task_id"], 1)
    assert row1 is not None
    assert row1["status"] == "not_converged"
    assert row1["reason"] == "还有异议没定"
    assert row1["counts_round"] is None


def test_objection_pending_does_not_change_part2_reason(tmp_path: Path) -> None:
    """第 1 部分有异议待使用者定时，第 2 部分按第 1 部分这一轮的状态判，理由写「没通过」。"""
    db = BrokerDB(tmp_path / "state.db")
    _enable_new_review(db)
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo, _plan_text())
    repo_root = str(repo.resolve())

    pr1 = _insert_review(
        db,
        repo_root=repo_root,
        part=1,
        status="not_converged",
        reason="还有异议没定",
        submitted_path=str(plan),
    )
    with db.immediate() as conn:
        conn.execute(
            "INSERT INTO plan_findings(review_id, source, kind, reason, must_fix, locator, status, created_at)"
            " VALUES (?, 'program', 'violation', '程序退回', 1, 'x', ?, ?)",
            (int(pr1["id"]), ps.FINDING_STATUS_TO_USER, time.time()),
        )
        row = conn.execute(
            "SELECT id FROM plan_findings WHERE review_id=? ORDER BY id DESC LIMIT 1",
            (int(pr1["id"]),),
        ).fetchone()
    _insert_objection(db, int(row["id"]))

    pr2 = _insert_review(db, repo_root=repo_root, part=2, submitted_path=str(plan))
    res = _gate(db, pr2)
    assert res.ok is False
    assert res.status == "part1_not_passed"
    assert "没通过" in res.reason
    assert "等使用者定异议" not in res.reason
    assert "等使用者定异议" not in res.conclusion


# ---------------------------------------------------------------------------
# 7. 实现和测试的任务永远不拦
# ---------------------------------------------------------------------------


def test_implement_and_test_tasks_never_blocked(tmp_path: Path) -> None:
    """implement / test 的任务不送审，入口检查不拦它们。"""
    db = BrokerDB(tmp_path / "state.db")
    _enable_new_review(db)
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo, _plan_text(front="这里提到了 plan.md:12 这个位置。\n\n"))
    repo_root = str(repo.resolve())

    for role in ("implement", "test"):
        pr = _insert_review(db, repo_root=repo_root, part=1, submitted_path=str(plan))
        res = ps.gate_submission(
            db,
            task={"task_id": pr["review_task_id"], "role": role, "parent_task_id": None},
            turn={"turn_id": 1},
            pr=pr,
            settings=PlanReviewSettings(),
        )
        assert res.ok is True
        assert res.applied is False
        assert res.status == ""


# ---------------------------------------------------------------------------
# 8. 停下等使用者说继续
# ---------------------------------------------------------------------------


def test_submission_after_stop_refused_until_continue(tmp_path: Path) -> None:
    """上一轮停下等使用者定（收敛趋势没了）以后再送审要退回；使用者登记过 continue 以后照常收。"""
    db = BrokerDB(tmp_path / "state.db")
    _enable_new_review(db)
    repo = _init_git_repo(tmp_path / "repo")
    plan = _write_plan(repo, _plan_text())
    repo_root = str(repo.resolve())

    cap = _insert_review(
        db,
        repo_root=repo_root,
        part=1,
        status="needs_user",
        reason="这一轮没通过，而且没比上一轮少（收敛趋势没了）",
        submitted_path=str(plan),
    )

    pr = _insert_review(db, repo_root=repo_root, part=1, submitted_path=str(plan))
    res = _gate(db, pr)
    assert res.ok is False
    assert "停下等使用者定" in res.reason
    assert "要使用者说继续" in res.reason
    assert res.status == ps.GATE_STATUS_NEEDS_USER

    # 使用者登记过 continue 以后再送，照常收。
    _insert_continue_quote(
        db, repo_root=repo_root, part=1, quoted_at=float(cap["created_at"]) + 1.0
    )
    pr2 = _insert_review(db, repo_root=repo_root, part=1, submitted_path=str(plan))
    res2 = _gate(db, pr2)
    assert res2.ok is True


# ---------------------------------------------------------------------------
# 9. 程序问题对应的规则编号照 T7 读到的表登记
# ---------------------------------------------------------------------------


def _write_rules_repo(root: Path) -> Path:
    """一个最小规则仓：表里写明程序查 one_page / snapshot_present / no_code_tokens。"""
    repo = root / "rules_repo"
    (repo / "rules").mkdir(parents=True, exist_ok=True)
    (repo / "rules" / "rule_checks.md").write_text(
        "状态：使用者已定\n"
        "\n"
        "| 编号 | 方案 | 第 1 部分 | 第 2 部分 | 程序查 | 审核查 | 违反必须改 |\n"
        "|---|---|---|---|---|---|---|\n"
        "| 152 | 两者 | 是 | 否 | one_page | 否 | 是 |\n"
        "| 168 | 两者 | 是 | 否 | snapshot_present | 是 | 是 |\n"
        "| 169 | 两者 | 是 | 否 | no_code_tokens | 否 | 是 |\n",
        encoding="utf-8",
    )
    (repo / "rules" / "backbone.md").write_text(
        "- 第 152 条：第 1 部分不超过一页。\n"
        "- 第 168 条：第 1 部分末尾要有原则快照。\n"
        "- 第 169 条：第 1 部分不出现文件名、路径、命令、代码。\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "rules"], cwd=repo, check=True)
    return repo


def test_program_findings_register_rule_ids_from_table(tmp_path: Path) -> None:
    """程序查到的问题写进 plan_findings，规则编号照规则仓的表登记。"""
    db = BrokerDB(tmp_path / "state.db")
    _enable_new_review(db)
    repo = _init_git_repo(tmp_path / "repo")
    rules_repo = _write_rules_repo(tmp_path)
    plan = _write_plan(repo, _plan_text(front="这里提到了 plan.md:12 这个位置。\n\n"))
    repo_root = str(repo.resolve())

    pr = _insert_review(db, repo_root=repo_root, part=1, submitted_path=str(plan))
    res = ps.gate_submission(
        db,
        task={"task_id": pr["review_task_id"], "role": "plan_review", "parent_task_id": None},
        turn={"turn_id": 1},
        pr=pr,
        settings=PlanReviewSettings(),
        rules_repo=rules_repo,
    )
    assert res.ok is False

    findings = _findings(db, int(pr["id"]))
    assert len(findings) == 1
    assert findings[0]["rule_id"] == 169
    assert findings[0]["rule_quote"] == "第 1 部分不出现文件名、路径、命令、代码。"
    assert findings[0]["must_fix"] == 1
    assert findings[0]["source"] == "program"

    # 字数超限的那一条登记的是 one_page 那条规则。
    plan.write_text(_plan_text(pad="字" * 3100), encoding="utf-8")
    pr2 = _insert_review(db, repo_root=repo_root, part=1, submitted_path=str(plan))
    ps.gate_submission(
        db,
        task={"task_id": pr2["review_task_id"], "role": "plan_review", "parent_task_id": None},
        turn={"turn_id": 1},
        pr=pr2,
        settings=PlanReviewSettings(),
        rules_repo=rules_repo,
    )
    findings2 = _findings(db, int(pr2["id"]))
    assert len(findings2) == 1
    assert findings2[0]["rule_id"] == 152


# ---------------------------------------------------------------------------
# 10. T30：文件读不出来、规则库读不到
# ---------------------------------------------------------------------------


def _assert_unreadable_rejected(svc: BrokerService, res: dict[str, Any], tid: str, prompts: list[str], why: str) -> None:
    assert prompts == [], "读不出来的时候不该派任何模型"
    row = svc.db.get_plan_review(tid, 1)
    assert row is not None
    assert (row["status"], row["converged"]) == ("precheck_rejected", 0)
    assert why in str(row["reason"])
    assert _findings(svc.db, int(row["id"])) == []
    assert res["summary"]["plan_review"]["status"] == "precheck_rejected"
    assert why in str(res["summary"]["plan_review_notice"])


def test_non_utf8_part1_file_rejected_without_running_reviewers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """计划文件不是有效的 UTF-8：程序检查做不了，当场退回。"""
    svc, repo, prompts, _spec = _setup_runner(tmp_path, monkeypatch)
    _enable_new_review(svc.db)
    plan = _write_plan(repo, _plan_text(front="这一段没有别的问题。\n"))
    plan.write_bytes(plan.read_bytes().replace("别的".encode(), b"\xff\xfe"))
    created = svc.create_task(
        role="plan_review", prompt="审第 1 部分", workdir=str(repo), worker="codex_acc01",
        plan_path=str(plan), plan_part=1,
    )
    assert created["plan_precheck"]["ok"] is False
    res = svc.run_turn(created["task_id"], 1)
    _assert_unreadable_rejected(svc, res, created["task_id"], prompts, "不是有效的 UTF-8")


def test_unreadable_part1_file_rejected_without_running_reviewers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """建了任务以后计划文件读不出来：同样当场退回。"""
    svc, repo, prompts, _spec = _setup_runner(tmp_path, monkeypatch)
    _enable_new_review(svc.db)
    plan = _write_plan(repo, _plan_text(front="这一段没有别的问题。\n"))
    created = svc.create_task(
        role="plan_review", prompt="审第 1 部分", workdir=str(repo), worker="codex_acc01",
        plan_path=str(plan), plan_part=1,
    )
    assert created["plan_precheck"]["ok"] is True
    plan.rename(plan.with_name("moved.md"))
    res = svc.run_turn(created["task_id"], 1)
    _assert_unreadable_rejected(svc, res, created["task_id"], prompts, "读不出来")


def test_submission_gate_does_not_skip_hit_when_rule_book_unreadable(tmp_path: Path) -> None:
    """放行过的命中绑着规则正文：规则库读不到或只读到一部分，没法确认还算不算数，照样退回并写明原因。"""
    from agent_broker import plan_triple

    db = BrokerDB(tmp_path / "state.db")
    _enable_new_review(db)
    repo = _init_git_repo(tmp_path / "repo")
    rules_repo = _write_rules_repo(tmp_path)
    plan = _write_plan(repo, _plan_text(front="这里提到了 plan.md:12 这个位置。\n\n"))
    repo_root = str(repo.resolve())

    def gate(rules: Path | None) -> ps.SubmissionGateResult:
        pr = _insert_review(db, repo_root=repo_root, part=1, submitted_path=str(plan))
        return ps.gate_submission(
            db,
            task={"task_id": pr["review_task_id"], "role": "plan_review", "parent_task_id": None},
            turn={"turn_id": 1},
            pr=pr,
            settings=PlanReviewSettings(),
            rules_repo=rules,
        )

    first = gate(rules_repo)
    assert first.ok is False and "没法确认" not in first.reason
    with db.readonly() as conn:
        fid = int(conn.execute("SELECT MAX(id) FROM plan_findings").fetchone()[0])
    body_hash = ps.rb.load_rule_book(rules_repo).rules[169].body_hash
    plan_triple.mark_same_place(
        db, fid, ps.FINDING_STATUS_WAIVED, binding=pt.BINDING_TEXT, rule_body_hash=body_hash
    )
    assert gate(rules_repo).ok is True  # 规则库读得到、正文没改：放行照样算数

    unread = "规则库读不到，原来的放行没法确认"
    for rules in (None, tmp_path / "no_such_repo"):
        res = gate(rules)
        assert res.ok is False and res.status == "precheck_rejected"
        assert unread in res.reason and unread in res.conclusion

    # 只读到一部分：写明是哪一处读不出来，不笼统说读不到。
    (rules_repo / "rules" / "02_more.md").write_bytes(b"\xff\xfe\x00")
    subprocess.run(["git", "add", "."], cwd=rules_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "bad"], cwd=rules_repo, check=True)
    res = gate(rules_repo)
    assert res.ok is False
    for text in (res.reason, res.conclusion):
        assert "02_more.md" in text and "原来的放行没法确认" in text and "规则库读不到" not in text

    # 没放行过的命中照常退回，不带这一句。
    plan.write_text(_plan_text(front="这里提到了 other.md:9 这个位置。\n\n"), encoding="utf-8")
    assert "没法确认" not in gate(None).reason


def test_precheck_code_block_waiver_requires_exact_full_text(tmp_path: Path) -> None:
    """代码块放行后：原文一字未改照旧不退回；只改第二行仍退回；旧记录缺完整原文指纹也照常退回。"""
    db = BrokerDB(tmp_path / "state.db")
    _enable_new_review(db)
    repo = _init_git_repo(tmp_path / "repo")
    repo_root = str(repo.resolve())

    block_v1 = "```python\nalpha = 1\nbeta = 2\n```"
    block_v2 = "```python\nalpha = 1\nbeta = 999\n```"
    plan = _write_plan(repo, _plan_text(front=f"说明如下：\n\n{block_v1}\n\n"))

    # 1. 首次送审被程序退回，detail_json 记下完整原文指纹。
    pr1 = _insert_review(db, repo_root=repo_root, part=1, submitted_path=str(plan))
    res1 = _gate(db, pr1)
    assert res1.ok is False and res1.status == "precheck_rejected"
    findings = _findings(db, int(pr1["id"]))
    assert len(findings) == 1
    detail = json.loads(findings[0]["detail_json"])
    assert detail["check"] == ps.CHECK_NO_CODE_TOKENS
    assert detail["matched_text_sha256"] == ps.program_spot_sha256(block_v1)

    # 2. 放行这一处；原文一字未改再送审，照旧不退回。
    _set_finding_status(db, int(pr1["id"]), ps.FINDING_STATUS_WAIVED)
    pr2 = _insert_review(db, repo_root=repo_root, part=1, submitted_path=str(plan))
    res2 = _gate(db, pr2)
    assert res2.ok is True and res2.status == ""

    # 3. 只改代码块第二行（开栏标记与第一行非空内容都不变），再送审仍被退回。
    plan.write_text(_plan_text(front=f"说明如下：\n\n{block_v2}\n\n"), encoding="utf-8")
    pr3 = _insert_review(db, repo_root=repo_root, part=1, submitted_path=str(plan))
    res3 = _gate(db, pr3)
    assert res3.ok is False and res3.status == "precheck_rejected"

    # 4. 改回原文，且把已放行记录改成旧格式（detail_json 里没有完整原文指纹）：按不一致处理，照常退回。
    plan.write_text(_plan_text(front=f"说明如下：\n\n{block_v1}\n\n"), encoding="utf-8")
    with db.immediate() as conn:
        conn.execute(
            "UPDATE plan_findings SET detail_json=? WHERE id=?",
            (json.dumps({"check": ps.CHECK_NO_CODE_TOKENS}), int(findings[0]["id"])),
        )
    pr4 = _insert_review(db, repo_root=repo_root, part=1, submitted_path=str(plan))
    res4 = _gate(db, pr4)
    assert res4.ok is False and res4.status == "precheck_rejected"


# ---------------------------------------------------------------------------
# T35b: 单步细节文件送审入口检查
# ---------------------------------------------------------------------------

_T35B_MAIN_TEXT = (
    "# 主计划\n\n"
    "状态：第 1 部分已通过。\n\n"
    "## 第 1 部分：目的、方向、逻辑步骤\n\n"
    "### 逻辑步骤\n\n"
    "1. 步骤一：解析请求。输入：原文；输出：结构化对象。\n"
    "2. 步骤二：保存结果。输入：结构化对象；输出：状态。\n\n"
    "### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）\n\n"
    "- **P1** 口径 ｜ 原话：「按步拆分。」 ｜ 第 1 步。\n\n"
    "<!-- plan-part1-end -->\n\n"
    "## 第 2 部分\n\n"
    "按步骤拆分。\n\n"
    "<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->\n"
)


def _insert_review_for_rel(
    db: BrokerDB,
    *,
    repo_root: str,
    rel_path: str,
    part: int,
    status: str = "pending",
    converged: int = 0,
    part1_sha256: str | None = None,
    body_norm_sha256: str | None = None,
    scheme: str = "triple",
    created_at: float | None = None,
    submitted_path: str | None = None,
) -> dict[str, Any]:
    ts = created_at if created_at is not None else time.time()
    tid = f"t-step-{next(_SEQ):04d}"
    path = submitted_path if submitted_path is not None else f"{repo_root}/{rel_path}"
    with db.immediate() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO tasks(task_id, role, mode, repo_root, workdir, target_branch,"
            " base_oid, created_at, updated_at) VALUES (?, 'plan_review', 'read_only', ?, ?, 'main',"
            " 'abc', ?, ?)",
            (tid, repo_root, repo_root, ts, ts),
        )
        conn.execute(
            "INSERT OR IGNORE INTO turns(task_id, turn_id, prompt, status, created_at)"
            " VALUES (?, 1, 'p', 'queued', ?)",
            (tid, ts),
        )
        conn.execute(
            "INSERT INTO plan_reviews(review_task_id, review_turn_id, plan_repo_root, plan_rel_path,"
            " plan_part, submitted_path, submitted_body_sha256, submitted_has_marker, scheme, status,"
            " converged, part1_sha256, body_norm_sha256, created_at)"
            " VALUES (?, 1, ?, ?, ?, ?, 'deadbeef', 1, ?, ?, ?, ?, ?, ?)",
            (tid, repo_root, rel_path, part, path, scheme, status, converged, part1_sha256, body_norm_sha256, ts),
        )
        row = conn.execute(
            "SELECT * FROM plan_reviews WHERE review_task_id=? AND review_turn_id=1", (tid,)
        ).fetchone()
    assert row is not None
    return dict(row)


def _write_step_file(repo: Path, rel: str, content: str) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_t35b_step_detail_gate_checks_main_plan_part1_status_and_changes(tmp_path: Path) -> None:
    """单步文件送审第 2 部分改查主计划第 1 部分状态：未过或改过退回 part1_not_passed，通过则放行。"""
    db = BrokerDB(tmp_path / "state.db")
    _enable_new_review(db)
    repo = _init_git_repo(tmp_path / "repo")
    repo_root = str(repo.resolve())

    main_rel = "wip/demo/plan.md"
    step_rel = "wip/demo/plan_steps/s1.md"
    main_path = _write_step_file(repo, main_rel, _T35B_MAIN_TEXT)
    step_path = _write_step_file(
        repo,
        step_rel,
        f"主计划：{main_rel}\n逻辑步骤：1\n\n步骤一细节。\n{pt.PLAN_BODY_END_MARKER}\n",
    )

    # 1) 主计划第 1 部分未审过 -> part1_not_passed
    pr1 = _insert_review_for_rel(db, repo_root=repo_root, rel_path=step_rel, part=2, scheme="legacy", submitted_path=str(step_path))
    res1 = _gate(db, pr1)
    assert res1.ok is False and res1.status == ps.GATE_STATUS_PART1_NOT_PASSED
    assert main_rel in res1.reason

    # 2) 主计划第 1 部分没通过 -> part1_not_passed
    p1_sha = pt.part1_sha256(main_path.read_bytes())
    _insert_review_for_rel(
        db,
        repo_root=repo_root,
        rel_path=main_rel,
        part=1,
        status="not_converged",
        converged=0,
        part1_sha256=p1_sha,
        scheme="triple",
        submitted_path=str(main_path),
    )
    pr2 = _insert_review_for_rel(db, repo_root=repo_root, rel_path=step_rel, part=2, scheme="legacy", submitted_path=str(step_path))
    res2 = _gate(db, pr2)
    assert res2.ok is False and res2.status == ps.GATE_STATUS_PART1_NOT_PASSED

    # 3) 主计划第 1 部分通过 -> 放行
    _insert_review_for_rel(
        db,
        repo_root=repo_root,
        rel_path=main_rel,
        part=1,
        status="converged",
        converged=1,
        part1_sha256=p1_sha,
        scheme="triple",
        submitted_path=str(main_path),
    )
    pr3 = _insert_review_for_rel(db, repo_root=repo_root, rel_path=step_rel, part=2, scheme="legacy", submitted_path=str(step_path))
    res3 = _gate(db, pr3)
    assert res3.ok is True and res3.applied is True

    # 4) 主计划第 1 部分通过后被修改 -> part1_not_passed
    main_path.write_text(_T35B_MAIN_TEXT.replace("解析请求", "改过请求"), encoding="utf-8")
    pr4 = _insert_review_for_rel(db, repo_root=repo_root, rel_path=step_rel, part=2, scheme="legacy", submitted_path=str(step_path))
    res4 = _gate(db, pr4)
    assert res4.ok is False and res4.status == ps.GATE_STATUS_PART1_NOT_PASSED
    assert "改过" in res4.reason


def test_t35b_step_detail_gate_allows_pre_enable_in_flight_main_plan(tmp_path: Path) -> None:
    """启用前已在途的旧主计划，其单步细节文件送审第 2 部分照旧放行。"""
    db = BrokerDB(tmp_path / "state.db")
    repo = _init_git_repo(tmp_path / "repo")
    repo_root = str(repo.resolve())

    main_rel = "wip/old/plan.md"
    step_rel = "wip/old/plan_steps/s1.md"
    main_path = _write_step_file(repo, main_rel, _T35B_MAIN_TEXT)
    step_path = _write_step_file(
        repo,
        step_rel,
        f"主计划：{main_rel}\n逻辑步骤：1\n\n步骤一细节。\n{pt.PLAN_BODY_END_MARKER}\n",
    )

    # 先在启用时间点之前登记一条旧两路记录（在途旧主计划），再打开新审核
    before_ts = time.time() - 60.0
    _insert_review_for_rel(
        db,
        repo_root=repo_root,
        rel_path=main_rel,
        part=2,
        status="not_converged",
        converged=0,
        scheme="legacy",
        created_at=before_ts,
        submitted_path=str(main_path),
    )
    _enable_new_review(db)

    pr = _insert_review_for_rel(db, repo_root=repo_root, rel_path=step_rel, part=2, scheme="legacy", submitted_path=str(step_path))
    res = _gate(db, pr)
    assert res.ok is True and res.applied is True
    assert res.detail.get("pre_enable_in_flight") is True


def test_t35b_step_detail_gate_rejects_invalid_header_missing_step_and_part1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """单步头非法、主计划或步骤不存在、或单步文件送 plan_part=1 一律退回 invalid_declaration 且不派模型。"""
    svc = _make_service(tmp_path)
    _enable_new_review(svc.db)
    repo = _init_git_repo(tmp_path / "repo")
    repo_root = str(repo.resolve())

    main_rel = "wip/demo/plan.md"
    main_path = _write_step_file(repo, main_rel, _T35B_MAIN_TEXT)
    _insert_review_for_rel(
        svc.db,
        repo_root=repo_root,
        rel_path=main_rel,
        part=1,
        status="converged",
        converged=1,
        part1_sha256=pt.part1_sha256(main_path.read_bytes()),
        scheme="triple",
        submitted_path=str(main_path),
    )

    bad_header = _write_step_file(repo, "wip/demo/plan_steps/bad_h.md", f"主计划：{main_rel}\n\n缺步骤行。\n{pt.PLAN_BODY_END_MARKER}\n")
    bad_step = _write_step_file(repo, "wip/demo/plan_steps/bad_s.md", f"主计划：{main_rel}\n逻辑步骤：99\n\n不存在。\n{pt.PLAN_BODY_END_MARKER}\n")
    good_step = _write_step_file(repo, "wip/demo/plan_steps/s1.md", f"主计划：{main_rel}\n逻辑步骤：1\n\n步骤一。\n{pt.PLAN_BODY_END_MARKER}\n")

    for path, part in ((bad_header, 2), (bad_step, 2), (good_step, 1)):
        rel = path.relative_to(repo).as_posix()
        pr = _insert_review_for_rel(svc.db, repo_root=repo_root, rel_path=rel, part=part, scheme="triple" if part == 1 else "legacy", submitted_path=str(path))
        res = _gate(svc.db, pr)
        assert res.ok is False and res.status == "invalid_declaration"
        assert "主计划：" in res.reason and "逻辑步骤：" in res.reason
        row = svc.db.get_plan_review(pr["review_task_id"], 1)
        assert row is not None and row["status"] == "invalid_declaration"

    # 端到端通过固定行把单步文件送审第 1 部分或非法单步头：run_turn 直接退回，不派任何模型
    monkeypatch.setattr(svc, "refresh_quotas", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not dispatch")))
    for prompt in (
        "计划路径：wip/demo/plan_steps/s1.md\n审核部分：1",
        "计划路径：wip/demo/plan_steps/bad_h.md\n审核部分：2",
    ):
        created = svc.create_task(role="plan_review", prompt=prompt, workdir=str(repo))
        out = svc.run_turn(created["task_id"], 1)
        assert out["status"] == "completed"
        assert out["summary"]["plan_review"]["status"] == "invalid_declaration"
        assert out["summary"]["plan_review"]["converged"] is False
        assert "主计划：" in out["summary"]["plan_review"]["reason"]


def test_small_edit_submission_gate_whole_step_concurrent_and_round_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """步骤 2（T2.1）：small-edit 放行整份/单步/并发多步第 2 部分送审、二次改动再拦、覆写 needs_user 并重置轮次。"""
    from agent_broker import plan_review as pr
    from agent_broker import plan_triple as ptr
    from agent_broker import user_quotes as uq

    svc = _make_service(tmp_path)
    _enable_new_review(svc.db)
    repo = _init_git_repo(tmp_path / "repo")
    repo_root = str(repo.resolve())

    main_rel = "wip/demo/plan.md"
    step1_rel = "wip/demo/plan_steps/s1.md"
    step2_rel = "wip/demo/plan_steps/s2.md"
    main_path = _write_step_file(repo, main_rel, _T35B_MAIN_TEXT)
    step1_path = _write_step_file(
        repo, step1_rel, f"主计划：{main_rel}\n逻辑步骤：1\n\n步骤一细节。\n{pt.PLAN_BODY_END_MARKER}\n"
    )
    step2_path = _write_step_file(
        repo, step2_rel, f"主计划：{main_rel}\n逻辑步骤：2\n\n步骤二细节。\n{pt.PLAN_BODY_END_MARKER}\n"
    )

    # 第 1 部分先通过一次
    p1_sha0 = pt.part1_sha256(main_path.read_bytes())
    _insert_review_for_rel(
        svc.db,
        repo_root=repo_root,
        rel_path=main_rel,
        part=1,
        status="converged",
        converged=1,
        part1_sha256=p1_sha0,
        scheme="triple",
        submitted_path=str(main_path),
    )

    # 修改第 1 部分 -> create_task 预检和 run_turn 均拦在 part1_not_passed，且提示带 small-edit 及「若第 1 部分曾通过审核」
    main_path.write_text(_T35B_MAIN_TEXT.replace("解析请求", "解析微调请求"), encoding="utf-8")
    monkeypatch.setattr(svc, "refresh_quotas", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not dispatch")))

    for rel_target in (main_rel, step1_rel):
        created = svc.create_task(
            role="plan_review", prompt="审第 2 部分", workdir=str(repo), plan_path=rel_target, plan_part=2
        )
        assert created["plan_precheck"]["ok"] is False
        assert created["plan_precheck"]["status"] == ps.GATE_STATUS_PART1_NOT_PASSED
        assert "plan-review small-edit" in created["plan_precheck"]["conclusion"]
        assert "若第 1 部分曾通过审核" in created["plan_precheck"]["conclusion"]
        out = svc.run_turn(created["task_id"], 1)
        assert out["summary"]["plan_review"]["status"] == ps.GATE_STATUS_PART1_NOT_PASSED
        notice = str(out["summary"]["plan_review_notice"])
        assert "plan-review small-edit" in notice and "若第 1 部分曾通过审核" in notice

    # 登记 small-edit 后：整份第 2 部分 + 并发同时送审多步第 2 部分（step1 + step2 同时入队）均通过预检与 gate_submission
    env = uq.QuoteEnv(now=time.time())
    reg = uq.small_edit(
        svc.db, env, plan_repo_root=repo_root, plan_rel_path=main_rel, plan_path=main_path, quote="小改动不用重审"
    )
    assert reg.outcome == uq.OUTCOME_REGISTERED

    t_whole = svc.create_task(role="plan_review", prompt="审整份", workdir=str(repo), plan_path=main_rel, plan_part=2)
    t_s1 = svc.create_task(role="plan_review", prompt="审步一", workdir=str(repo), plan_path=step1_rel, plan_part=2)
    t_s2 = svc.create_task(role="plan_review", prompt="审步二", workdir=str(repo), plan_path=step2_rel, plan_part=2)
    for created in (t_whole, t_s1, t_s2):
        assert created["plan_precheck"]["ok"] is True
        pr_row = svc.db.get_plan_review(created["task_id"], 1)
        assert pr_row is not None
        g = _gate(svc.db, pr_row)
        assert g.ok is True and g.applied is True

    # 二次改动第 1 部分 -> 预检与 run_turn 再次拦截并提示 small-edit
    main_path.write_text(_T35B_MAIN_TEXT.replace("解析请求", "第二次微调请求"), encoding="utf-8")
    t_again = svc.create_task(role="plan_review", prompt="审步一", workdir=str(repo), plan_path=step1_rel, plan_part=2)
    assert t_again["plan_precheck"]["ok"] is False
    assert t_again["plan_precheck"]["status"] == ps.GATE_STATUS_PART1_NOT_PASSED
    out_again = svc.run_turn(t_again["task_id"], 1)
    assert out_again["summary"]["plan_review"]["status"] == ps.GATE_STATUS_PART1_NOT_PASSED
    assert "plan-review small-edit" in str(out_again["summary"]["plan_review_notice"])

    # needs_user 被 small-edit 覆盖后：
    # 1) rejudge_ready 拒绝重算已被覆盖旧轮；2) continue_round 拒收；
    # 3) 再次改稿重审第 1 部分不被旧 needs_user 拦，且 counted_triple_rounds 归零（新轮从 1 起算），旧轮历史不动
    sha_fail = pt.part1_sha256(main_path.read_bytes())
    r2 = _insert_review_for_rel(
        svc.db, repo_root=repo_root, rel_path=main_rel, part=1, status="not_converged",
        part1_sha256=sha_fail, scheme="triple", submitted_path=str(main_path),
    )
    r3 = _insert_review_for_rel(
        svc.db, repo_root=repo_root, rel_path=main_rel, part=1, status="not_converged",
        part1_sha256=sha_fail, scheme="triple", submitted_path=str(main_path),
    )
    r4 = _insert_review_for_rel(
        svc.db, repo_root=repo_root, rel_path=main_rel, part=1, status="needs_user",
        part1_sha256=sha_fail, scheme="triple", submitted_path=str(main_path),
    )
    with svc.db.immediate() as conn:
        for idx, r in enumerate((r2, r3, r4), start=1):
            conn.execute("UPDATE plan_reviews SET counts_round=1, round_no=? WHERE id=?", (idx, r["id"]))

    reg2 = uq.small_edit(
        svc.db, env, plan_repo_root=repo_root, plan_rel_path=main_rel, plan_path=main_path, quote="覆盖失败轮免重审"
    )
    assert reg2.outcome == uq.OUTCOME_REGISTERED and reg2.after_review_id == r4["id"]

    rj = ptr.rejudge_ready(svc.db, repo_root, main_rel, 1)
    assert rj["ok"] is False and "小改动" in rj["reason"]

    cont = uq.continue_round(
        svc.db, env, plan_repo_root=repo_root, plan_rel_path=main_rel, plan_part=1, quote="再审一轮"
    )
    assert cont.outcome == uq.OUTCOME_REFUSED

    # 改稿 H3 正常重审第 1 部分：不被旧 needs_user 拦，且新轮 counted_triple_rounds 为空（round_no 重置从 1 起算）
    main_path.write_text(_T35B_MAIN_TEXT.replace("解析请求", "第三次改稿正式重审"), encoding="utf-8")
    r5 = _insert_review_for_rel(
        svc.db, repo_root=repo_root, rel_path=main_rel, part=1, status="pending",
        part1_sha256=pt.part1_sha256(main_path.read_bytes()), scheme="triple", submitted_path=str(main_path),
    )
    g5 = _gate(svc.db, r5)
    assert g5.ok is True
    with svc.db.readonly() as conn:
        counted = BrokerDB.counted_triple_rounds(conn, r5)
        hist = [
            (row["round_no"], row["counts_round"])
            for row in conn.execute(
                "SELECT round_no, counts_round FROM plan_reviews WHERE id IN (?, ?, ?) ORDER BY id",
                (r2["id"], r3["id"], r4["id"]),
            ).fetchall()
        ]
    assert counted == []
    assert hist == [(1, 1), (2, 1), (3, 1)]
    assert pr.query_plan_part_state(svc.db._connect(), repo_root, main_rel, 1, plan_path=main_path).state == pr.PART_STATE_CHANGED


def test_regression_existing_whole_plan_and_concurrent_multistep_first_pass_apply(
    tmp_path: Path,
) -> None:
    """T2.6 回归验证：既有整份第 2 部分与多步同时送审（先过先合、不等其他步骤）无退化。"""
    from agent_broker import plan_review as pr

    svc = _make_service(tmp_path)
    _enable_new_review(svc.db)
    repo = _init_git_repo(tmp_path / "repo")
    repo_root = str(repo.resolve())

    main_rel = "wip/reg/plan.md"
    step1_rel = "wip/reg/plan_steps/s1.md"
    step2_rel = "wip/reg/plan_steps/s2.md"
    main_path = _write_step_file(repo, main_rel, _T35B_MAIN_TEXT)
    step1_path = _write_step_file(
        repo, step1_rel, f"主计划：{main_rel}\n逻辑步骤：1\n\n步骤一实现细节。\n{pt.PLAN_BODY_END_MARKER}\n"
    )
    step2_path = _write_step_file(
        repo, step2_rel, f"主计划：{main_rel}\n逻辑步骤：2\n\n步骤二实现细节。\n{pt.PLAN_BODY_END_MARKER}\n"
    )

    # 主计划第 1 部分通过
    p1_sha = pt.part1_sha256(main_path.read_bytes())
    _insert_review_for_rel(
        svc.db,
        repo_root=repo_root,
        rel_path=main_rel,
        part=1,
        status="converged",
        converged=1,
        part1_sha256=p1_sha,
        scheme="triple",
        submitted_path=str(main_path),
    )

    # 1) 多步同时送审：step1 与 step2 同时 create_task 入队，均通过预检与 gate_submission
    t_s1 = svc.create_task(role="plan_review", prompt="审步一", workdir=str(repo), plan_path=step1_rel, plan_part=2)
    t_s2 = svc.create_task(role="plan_review", prompt="审步二", workdir=str(repo), plan_path=step2_rel, plan_part=2)
    assert t_s1["plan_precheck"]["ok"] is True and t_s2["plan_precheck"]["ok"] is True
    pr_s1 = svc.db.get_plan_review(t_s1["task_id"], 1)
    pr_s2 = svc.db.get_plan_review(t_s2["task_id"], 1)
    assert pr_s1 is not None and pr_s2 is not None
    assert _gate(svc.db, pr_s1).ok is True and _gate(svc.db, pr_s2).ok is True

    # 2) step1 先收敛（step2 仍在 pending），step1 立即满足合入检查，不等 step2
    b_s1 = pr.build_plan_review_binding(str(step1_path), 2, base_repo_root=repo)
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET status='converged', converged=1, completed_body_sha256=?, "
            "completed_has_marker=1, body_norm_sha256=?, part1_sha256=? WHERE id=?",
            (b_s1.body_sha256, b_s1.body_norm_sha256, b_s1.part1_sha256, pr_s1["id"]),
        )
    with svc.db.readonly() as conn:
        val_s1, rej_s1 = pr.evaluate_plans_for_apply(
            conn, repo_root=repo, plan_paths=[step1_rel], code_files=["src/app.py"]
        )
        _, rej_s2 = pr.evaluate_plans_for_apply(
            conn, repo_root=repo, plan_paths=[step2_rel], code_files=["src/app.py"]
        )
    assert rej_s1 is None and val_s1 is not None
    assert rej_s2 is not None and rej_s2[0] == "review_not_converged"

    # 3) 既有整份第 2 部分送审并收敛后照常放行
    t_whole = svc.create_task(role="plan_review", prompt="审整份", workdir=str(repo), plan_path=main_rel, plan_part=2)
    assert t_whole["plan_precheck"]["ok"] is True
    pr_w = svc.db.get_plan_review(t_whole["task_id"], 1)
    assert pr_w is not None and _gate(svc.db, pr_w).ok is True
    b_w = pr.build_plan_review_binding(str(main_path), 2, base_repo_root=repo)
    with svc.db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET status='converged', converged=1, completed_body_sha256=?, "
            "completed_has_marker=1, body_norm_sha256=? WHERE id=?",
            (b_w.body_sha256, b_w.body_norm_sha256, pr_w["id"]),
        )
    with svc.db.readonly() as conn:
        val_w, rej_w = pr.evaluate_plans_for_apply(
            conn, repo_root=repo, plan_paths=[main_rel], code_files=["src/app.py"]
        )
    assert rej_w is None and val_w is not None


