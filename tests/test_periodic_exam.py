"""定期再考的测试（计划 T18，4.11）。定期再考默认停用，验到期检查的用例在临时配置里显式开着它。

不调任何模型，也不起真的考试进程：到期检查里起进程的那一步换成记录命令行的假函数，
考试本身用假的提问函数直接调。库、配置、规则仓都在临时目录里。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest
import yaml

import test_plan_exam as tpe
import test_plan_triple as tpt
from agent_broker import plan_exam as px

HOUR = 3600.0
ALL_LANES = "adversary,forward1,checker"


class Rig:
    """一套带假模型的调度服务，新审核开着；起考试进程的那一步只记命令行。"""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        triple: bool = True,
        enable_periodic: bool = True,
    ) -> None:
        from agent_broker import periodic_exam as pe

        self.pe = pe
        monkeypatch.delenv("AGENT_BROKER_PLAN_REVIEW", raising=False)
        monkeypatch.delenv("AGENT_BROKER_ACCOUNT_SCHEDULE", raising=False)
        monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
        self.tmp_path = tmp_path
        self.svc, self.repo, _plan, _ = tpt._setup(tmp_path, monkeypatch, behavior={}, triple=triple)
        if enable_periodic:
            (self.svc.config_path.parent / "plan_review.yaml").write_text(
                "periodic_exam_enabled: true\n", encoding="utf-8"
            )
        # 规则仓：只要是个 git 仓、主分支上有一次提交就够，考试进程不会真的起。
        self.rules = tmp_path / "rules_repo"
        tpt._init_git_repo(self.rules)
        (self.rules / "rules").mkdir()
        dictionary = self.rules / "rules" / "rule_dictionary.md"
        dictionary.write_text("# 字典\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=self.rules, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "rules"], cwd=self.rules, check=True)
        self.svc.db.set_plan_gate_settings(shared_rule_dictionary_path=str(dictionary))
        self.started: list[dict[str, Any]] = []
        monkeypatch.setattr(pe, "_spawn", self._record)

    def _record(self, cmd: list[str], *, env: dict[str, str], log_path: Path) -> None:
        with self.svc.db.readonly() as conn:
            running = conn.execute("SELECT COUNT(*) FROM turns WHERE status='running'").fetchone()[0]
        self.started.append({"cmd": list(cmd), "env": dict(env), "log_path": Path(log_path), "running": running})

    # ---- 起了哪些

    def workers(self) -> list[str]:
        return sorted(s["cmd"][s["cmd"].index("--worker") + 1] for s in self.started)

    def cmd_for(self, worker_id: str) -> list[str]:
        return next(s["cmd"] for s in self.started if s["cmd"][s["cmd"].index("--worker") + 1] == worker_id)

    def candidates(self) -> list[str]:
        cfg, _ = self.svc.load_config()
        return sorted(c[0] for c in px.exam_candidates(cfg))

    # ---- 跑一轮

    def turn(self, prompt: str = "看一下这个目录里有什么") -> dict[str, Any]:
        """一个普通任务跑完一轮。"""
        task = self.svc.create_task(role="explore", prompt=prompt, workdir=str(self.repo))
        return self.svc.run_turn(task["task_id"], 1)

    def check(self, now: float | None = None) -> list[dict[str, Any]]:
        """不跑任务，直接做一次到期检查（当成某个普通任务刚跑完）。"""
        task = self.svc.create_task(role="explore", prompt="到期检查", workdir=str(self.repo))
        return self.pe.maybe_start_periodic_exam(self.svc, task["task_id"], now=now)

    # ---- 到期表

    def due_rows(self) -> list[dict[str, Any]]:
        with self.svc.db.readonly() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM plan_exam_due ORDER BY lane, model_family, model")]

    def set_due(self, where: str = "1=1", params: tuple[Any, ...] = (), **cols: Any) -> None:
        sets = ", ".join(f"{name}=?" for name in cols)
        with self.svc.db.immediate() as conn:
            conn.execute(f"UPDATE plan_exam_due SET {sets} WHERE {where}", (*cols.values(), *params))

    def settle(self) -> None:
        """把现有的行都改成没到期、没开考过，并清掉记录。"""
        self.set_due(next_due_at=time.time() + 10 * tpe.DAY, last_started_at=None)
        self.started.clear()


@pytest.fixture()
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(tmp_path, monkeypatch)


@pytest.fixture()
def env(tmp_path: Path) -> tpe.Env:
    return tpe.Env(tmp_path / "exam", adv_ok=2)


def _new_bodies() -> dict[int, str]:
    bodies = dict(tpe.RULES)
    bodies[152] = "给人审的部分不放代码、命令、正则，也不放文件名。"
    return bodies


def _changed_book() -> Any:
    """第 152 条的正文改过的规则版本：引用它的答案指纹对不上。"""
    return tpe._book(_new_bodies(), commit="c-changed")


def _due_now(env: tpe.Env, key: px.ExamKey) -> float:
    """先考完一个考期，再把钟拨到下一期刚到期；返回这一期的考期。"""
    env.seed_done(key)
    due = env.due(key)
    env.clock.t = float(due["next_due_at"]) + 1
    return float(due["period_start"])


# ------------------------------------------------------------------ 什么时候起考试进程


def test_due_check_runs_after_every_ordinary_turn(rig: Rig) -> None:
    result = rig.turn()
    assert isinstance(result, dict) and result
    # 审核池里每个型号起一个进程（同一型号的第二个账号不重复起）。
    assert rig.workers() == rig.candidates() and "glm_acc01" in rig.workers()
    assert "opus_acc02" not in rig.workers()
    assert rig.cmd_for("glm_acc01") == [
        sys.executable, "-B", "-m", "agent_broker.cli", "plan-exam", "run",
        "--worker", "glm_acc01", "--periodic",
        "--rules-ref", "refs/heads/main", "--rules-repo", str(rig.rules),
        "--state-dir", str(rig.svc.state_dir), "--lanes", ALL_LANES,
    ]
    first = rig.started[0]
    assert first["env"]["AGENT_BROKER_STATE_DIR"] == str(rig.svc.state_dir)
    assert first["env"]["AGENT_BROKER_CONFIG"] == str(rig.svc.config_path)
    assert first["log_path"].parent == Path(rig.svc.state_dir) / "plan_exam"
    # 起进程时这一轮已经收尾，没有哪一轮还占着。
    assert all(s["running"] == 0 for s in rig.started)

    # 每个普通任务收尾都看一眼：离上次开考过了一个钟头以上，下一轮收尾又起。
    count = len(rig.started)
    rig.set_due(last_started_at=time.time() - 2 * HOUR)
    rig.turn("再看一眼")
    assert len(rig.started) == 2 * count


def test_due_check_skipped_when_scheme_not_triple(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Rig(tmp_path, monkeypatch, triple=False)
    tpt._insert_exam_results(rig.svc)  # 这些行的考期早就过了：已到期，也从没开考过
    before = rig.due_rows()
    assert before and all(r["next_due_at"] < time.time() and r["last_started_at"] is None for r in before)

    rig.svc.db.set_plan_gate_settings(enabled=True)  # 总开关开着，但没有方案这个键
    assert rig.svc.db.get_plan_gate_scheme() == "legacy"
    rig.turn("没有方案这个键")
    rig.svc.db.set_plan_gate_settings(enabled=True, review_scheme="legacy")
    rig.turn("方案是 legacy")
    rig.svc.db.set_plan_gate_settings(enabled=False, review_scheme="triple")
    rig.turn("总开关关着")
    assert rig.started == []
    assert rig.due_rows() == before  # 一行没补建，一个字没改
    assert not (Path(rig.svc.state_dir) / "plan_exam" / "periodic.log").exists()

    rig.svc.db.set_plan_gate_settings(enabled=True, review_scheme="triple")
    rig.turn("都开着")
    assert rig.workers() == rig.candidates()  # 对照：同样的库，开着就起


def test_exam_turn_end_does_not_check_due(rig: Rig) -> None:
    rig.set_due(last_started_at=time.time() - 2 * HOUR)  # 已到期，离上次开考超过 60 分钟
    workdir = rig.tmp_path / "exam_inputs"
    workdir.mkdir()
    exam_task = rig.svc.db.create_exam_task(workdir=str(workdir), prompt="请作答。", worker_id="glm_acc01")
    with rig.svc.db.readonly() as conn:
        origin = conn.execute("SELECT origin FROM tasks WHERE task_id=?", (exam_task,)).fetchone()[0]
    assert origin == px.EXAM_ORIGIN
    rig.svc.run_turn(exam_task, 1, worker="glm_acc01")
    assert rig.started == []  # 考试进程不会自己再起一个考试进程
    assert all(r["last_started_at"] < time.time() - HOUR for r in rig.due_rows())

    rig.turn()
    assert rig.workers() == rig.candidates()  # 对照：换成普通任务就起


def test_recent_start_skips_new_exam_process(rig: Rig, env: tpe.Env) -> None:
    now = time.time()
    rig.set_due("model_family=?", ("glm",), last_started_at=now - 10 * 60)  # 10 分钟前开考过一份题
    rig.turn()
    others = [w for w in rig.candidates() if w != "glm_acc01"]
    assert rig.workers() == others

    # 起出来的考试进程开考时自己把时间记上（plan_exam.mark_started，这里直接写库当它记过了）；
    # 到期检查只读这个时间：时限内上一轮起过的都不再起。
    rig.set_due(last_started_at=time.time() - 10 * 60)
    rig.turn("紧接着的下一轮")
    assert rig.workers() == others

    # 两个进程碰巧同时到期：各自都起一个考试进程（4.11 第九节 17 条：多花一点额度，成绩不受影响）。
    rig.started.clear()
    rig.set_due("model_family=?", ("glm",), last_started_at=now - 2 * HOUR)
    first = rig.check(now=now)
    second = rig.check(now=now)
    assert [s["worker"] for s in first] == ["glm_acc01"]
    assert [s["worker"] for s in second] == ["glm_acc01"]

    # 起出来的两个进程考同一个模型：成绩不重复（同一个键只认第一次写入），合格与否相同。
    report_a, report_b, _ask_a, _ask_b = tpe._two_processes(env)
    key = tpe.K("adversary")
    rows = env.rows(key)
    assert len({(r["period_start"], r["question_no"], r["repeat_no"]) for r in rows}) == len(rows)
    assert report_a.verdict is not None and report_b.verdict is not None
    assert report_b.verdict.passed == report_a.verdict.passed is True
    assert report_b.verdict.reason == report_a.verdict.reason

    # 「多近算刚开考过」读配置 exam_recent_start_minutes。
    rig.started.clear()
    rig.set_due(last_started_at=time.time())  # 各进程开考时都记上了
    rig.set_due("model_family=?", ("glm",), last_started_at=time.time() - 10 * 60)
    assert rig.check() == []
    (rig.svc.config_path.parent / "plan_review.yaml").write_text(
        "periodic_exam_enabled: true\nexam_recent_start_minutes: 5\n", encoding="utf-8"
    )
    started = rig.check()
    assert [s["worker"] for s in started] == ["glm_acc01"] and rig.workers() == ["glm_acc01"]


def test_due_model_not_judged_failed_when_skipped(rig: Rig) -> None:
    key = px.ExamKey("adversary", "glm", "glm-5.4[1m]", px.taskbook_version())
    limits = px.FalsePositiveLimits.from_settings(rig.svc.plan_review_settings())

    def snapshot() -> tuple[bool, dict[str, Any]]:
        with rig.svc.db.readonly() as conn:
            row = px.read_due(conn, key)
            assert row is not None
            return px.model_verdict(conn, key, limits).passed, row

    passed, before = snapshot()
    assert passed is True and before["next_due_at"] < time.time()  # 考过，现在到期了
    rig.set_due("model_family=?", ("glm",), last_started_at=time.time() - 10 * 60)
    _, before = snapshot()
    rig.turn()
    assert "glm_acc01" not in rig.workers()  # 最近开考过，这次没起

    passed, after = snapshot()
    assert passed is True  # 到期了没考，不算没考过
    assert after == before  # 考期、到期时间、没跑成的次数都没动
    with rig.svc.db.readonly() as conn:
        assert "glm-5.4[1m]" in px.passed_models_by_lane(conn, rig.svc.plan_review_settings())["adversary"]
    assert rig.svc.db.list_plan_notices() == []


def test_version_change_due_immediately(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.turn()  # 先让每个型号每一路都有一行
    rig.settle()
    rig.turn("都没到期")
    assert rig.started == []

    # 任务书版本变了：到期表里没有对应的行，补建一行，立即算到期。
    old_version = px.taskbook_version()
    monkeypatch.setattr(px, "taskbook_version", lambda: "v-next")
    rig.turn("任务书换了版本")
    assert rig.workers() == rig.candidates()
    assert rig.cmd_for("glm_acc01")[-2:] == ["--lanes", ALL_LANES]
    new_rows = [r for r in rig.due_rows() if r["taskbook_version"] == "v-next"]
    assert len(new_rows) == 3 * len(rig.candidates())
    assert all(r["last_done_start"] is None and r["next_due_at"] <= time.time() for r in new_rows)
    old_rows = [r for r in rig.due_rows() if r["taskbook_version"] == old_version]
    assert old_rows and all(r["last_started_at"] is None for r in old_rows)  # 旧版本的行不动

    # 模型换了型号：同样补建一行，立即到期；别的型号不受影响。
    monkeypatch.setattr(px, "taskbook_version", lambda: old_version)
    rig.settle()
    cfg = yaml.safe_load(rig.svc.config_path.read_text(encoding="utf-8"))
    cfg["drivers"]["glm"]["allowed_models"] = ["glm-6"]
    cfg["workers"]["glm_acc01"]["model"] = "glm-6"
    rig.svc.config_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    os.chmod(rig.svc.config_path, 0o600)
    rig.turn("换了型号")
    assert rig.workers() == ["glm_acc01"]
    assert sorted(r["lane"] for r in rig.due_rows() if r["model"] == "glm-6") == sorted(px.MODEL_LANES)


def test_due_check_in_blackout_only_defers(rig: Rig) -> None:
    """验收：不在停派窗口时真的起进程，在窗口时只推迟触发。"""
    rig.turn()
    rig.settle()
    now = time.time()
    rig.set_due("model_family IN (?, ?)", ("glm", "deepseek"), next_due_at=now - 60)
    stamp = "%H:%M"
    window = time.strftime(stamp, time.gmtime(now - HOUR)) + "-" + time.strftime(stamp, time.gmtime(now + HOUR))
    (rig.svc.config_path.parent / "account_schedule.yaml").write_text(
        yaml.safe_dump({"accounts": {"glm_acc01": {"blackout_windows": [{"hours": window, "tz": "UTC"}]}}}),
        encoding="utf-8",
    )
    periods = {(r["lane"], r["model_family"]): r["period_start"] for r in rig.due_rows()}
    rig.turn("有一个模型在停派时段")
    assert rig.workers() == ["deepseek_acc01"]  # 不在窗口的照起
    glm = [r for r in rig.due_rows() if r["model_family"] == "glm" and r["lane"] in px.MODEL_LANES]
    assert len(glm) == 3
    for row in glm:
        assert now + 50 * 60 < row["next_due_at"] < now + 62 * 60  # 触发时间改到窗口结束
        assert row["period_start"] == periods[(row["lane"], "glm")]  # 考期不变
        assert row["last_started_at"] is None and row["failed_starts"] == 0
    # 起出来的考试进程开考时自己记时间（这里直接写库当它记过了）；记上后不再到期重起。
    rig.set_due("model_family IN (?, ?)", ("glm", "deepseek"), last_started_at=time.time())
    rig.turn("还在窗口里")
    assert rig.workers() == ["deepseek_acc01"]  # 已经推迟过、最近开考过，不再起


def test_due_check_error_never_breaks_turn(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("起不了进程")

    monkeypatch.setattr(rig.pe, "_spawn", boom)
    assert rig.turn()  # 起进程出错，这一轮照常返回
    # 进程没起成，不留下任何「开考过」的痕迹：不占住 60 分钟的时限。
    assert rig.started == []
    assert all(r["last_started_at"] is None for r in rig.due_rows())

    monkeypatch.setattr(rig.pe, "_spawn", rig._record)
    rig.turn("下一轮再试")
    assert rig.workers() == rig.candidates()  # 起不成的下一轮照常再起

    monkeypatch.setattr(rig.pe, "maybe_start_periodic_exam", boom)
    assert rig.turn("到期检查整个出错")


def test_spawn_is_plain_detached_background_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_broker import periodic_exam as pe

    calls: list[tuple[list[str], dict[str, Any]]] = []

    class FakeProc:
        pid = 4242

        def wait(self, *_a: Any, **_k: Any) -> int:
            raise AssertionError("不许等考试进程")

        communicate = wait

    def fake_popen(cmd: list[str], **kwargs: Any) -> FakeProc:
        calls.append((list(cmd), kwargs))
        return FakeProc()

    monkeypatch.setattr(pe.subprocess, "Popen", fake_popen)
    log_path = tmp_path / "state" / "plan_exam" / "periodic.log"
    pe.start_detached(["python", "-B", "-m", "agent_broker.cli", "plan-exam"], env={"A": "1"}, log_path=log_path)
    (cmd, kwargs), = calls
    assert cmd[0] == "python"  # 不套 nice、taskset、systemd-run 之类
    assert kwargs["start_new_session"] is True  # 自成一个会话，父进程退出不影响它
    assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["env"] == {"A": "1"}
    assert kwargs["stderr"] == subprocess.STDOUT and log_path.is_file()  # 输出进记录文件，不接父进程的管道
    assert not {"preexec_fn", "shell", "process_group", "user", "group"} & set(kwargs)


# ------------------------------------------------------------------ 停派时段


def test_blackout_never_moves_due_earlier(env: tpe.Env) -> None:
    key = tpe.K("adversary")
    env.seed_done(key)
    due = env.due(key)
    period, base = float(due["period_start"]), float(due["next_due_at"])

    assert px.defer_due_until(env.db, key, period, base - HOUR, now=base - 2 * HOUR) is True
    assert env.due(key)["next_due_at"] == base  # 窗口结束比现值早：不改早
    px.defer_due_until(env.db, key, period, base + HOUR, now=base)
    assert env.due(key)["next_due_at"] == base + HOUR  # 比现值晚：改到窗口结束
    px.defer_due_until(env.db, key, period, base + 60, now=base)
    assert env.due(key)["next_due_at"] == base + HOUR  # 已经推后的日期不会被改早
    # 别的进程已经进入下一期的，不再往回改。
    assert px.defer_due_until(env.db, key, period - 1, base + 9 * HOUR, now=base) is False
    after = env.due(key)
    assert after["next_due_at"] == base + HOUR and after["period_start"] == period


def test_exam_respects_blackout_windows(env: tpe.Env) -> None:
    key = tpe.K("adversary")
    period = _due_now(env, key)
    window_end = env.clock() + 2 * HOUR
    checked: list[float] = []

    def blackout(_key: px.ExamKey, now: float) -> float | None:
        checked.append(now)
        # 第一份题开考时还不在窗口里，考第二份之前进了窗口。
        return window_end if len(checked) >= 2 and now < window_end else None

    ask = tpe.FakeAsker()
    report = env.run(key, ask, trigger=px.TRIGGER_PERIODIC, blackout_until=blackout)
    assert ask.asked == ["adv-1-bad#1"] and len(checked) == 2  # 每份题开考前查一次
    assert "停派" in report.stopped and report.advanced is False and report.postponed is False
    due = env.due(key)
    assert due["next_due_at"] == window_end and due["period_start"] == period  # 触发时间改到窗口结束，考期不变
    assert due["failed_starts"] == 0 and due["failed_paper"] is None  # 不算没跑成
    assert env.verdict(key).passed is True and env.notices() == []  # 不判不及格，不换模型

    again = tpe.FakeAsker()
    env.run(key, again, trigger=px.TRIGGER_PERIODIC, blackout_until=blackout)
    assert again.asked == [] and env.due(key)["next_due_at"] == window_end  # 窗口里再来也不考

    env.clock.t = window_end + 1
    later = tpe.FakeAsker()
    report = env.run(key, later, trigger=px.TRIGGER_PERIODIC, blackout_until=blackout)
    assert later.asked == ["adv-2-ok#1", "adv-3-ok#1"]  # 窗口后只考剩下的题
    assert report.advanced is True
    assert sorted(r["question_no"] for r in env.rows(key, period)) == ["adv-1-bad", "adv-2-ok", "adv-3-ok"]
    assert env.due(key)["last_done_start"] == period


# ------------------------------------------------------------------ 待重新核对的题


def _run_with_changed_rules(env: tpe.Env, key: px.ExamKey) -> tuple[px.ModelRunReport, tpe.FakeAsker]:
    ok = tpe.adv_reply(bodies=_new_bodies())
    ask = tpe.FakeAsker({"adv-2-ok": ok, "adv-3-ok": ok})
    report = env.run(key, ask, trigger=px.TRIGGER_PERIODIC, book=_changed_book())
    return report, ask


def test_pending_recheck_papers_not_run(env: tpe.Env) -> None:
    key = tpe.K("adversary")
    _due_now(env, key)
    report, ask = _run_with_changed_rules(env, key)
    assert ask.asked == ["adv-2-ok#1", "adv-3-ok#1"]  # 到期了，指纹对不上的那道也不开考
    assert list(report.pending_recheck) == ["adv-1-bad"]
    assert list(px.read_pending_recheck(env.state_dir)) == ["adv-1-bad"]

    # 核对这一路同样：三道核对题都引用改过的那一条，一道都不开考。
    checker = tpe.K("checker")
    _due_now(env, checker)
    ask = tpe.FakeAsker()
    report = env.run(checker, ask, trigger=px.TRIGGER_PERIODIC, book=_changed_book())
    assert ask.asked == [] and sorted(report.pending_recheck) == ["chk-1-uphold", "chk-2-overturn", "chk-3-half"]


def test_pending_recheck_papers_not_counted_as_failed(env: tpe.Env) -> None:
    key = tpe.K("adversary")
    period = _due_now(env, key)
    old_done = env.due(key)["last_done_start"]
    report, _ask = _run_with_changed_rules(env, key)

    # 不算这考期考过：没有它的成绩，考期不往下走。
    assert sorted(r["question_no"] for r in env.rows(key, period)) == ["adv-2-ok", "adv-3-ok"]
    due = env.due(key)
    assert report.advanced is False and due["period_start"] == period and due["last_done_start"] == old_done
    # 不判不及格：合格与否照旧。不算没跑成：次数没动，没有推后的通知。
    assert env.verdict(key).passed is True
    assert due["failed_starts"] == 0 and due["failed_paper"] is None
    assert env.notices(px.NOTICE_POSTPONED) == [] and env.notices(px.NOTICE_SHORTAGE) == []

    # 剩下的只有待重新核对的题：推后一个考期，别让每个任务收尾都起一个没题可考的进程。
    report, ask = _run_with_changed_rules(env, key)
    assert ask.asked == [] and report.postponed is True
    due = env.due(key)
    assert due["next_due_at"] == env.clock() + tpe.INTERVAL and due["period_start"] == period
    assert env.verdict(key).passed is True and env.notices(px.NOTICE_POSTPONED) == []

    # 这一考期里已经有成绩的题后来变成待重新核对：考期同样不往下走，也推后，不空转。
    other = tpe.K("adversary", "deepseek", "ds-1")
    other_period = _due_now(env, other)
    env.run(other, tpe.FakeAsker({"adv-2-ok": None}), trigger=px.TRIGGER_PERIODIC)  # 只考成第一份
    assert [r["question_no"] for r in env.rows(other, other_period)] == ["adv-1-bad"]
    report, ask = _run_with_changed_rules(env, other)
    assert ask.asked == ["adv-2-ok#1", "adv-3-ok#1"] and report.advanced is False
    assert env.due(other)["period_start"] == other_period
    report, ask = _run_with_changed_rules(env, other)
    assert ask.asked == [] and report.advanced is False and report.postponed is True
    assert env.due(other)["next_due_at"] == env.clock() + tpe.INTERVAL
    assert env.verdict(other).passed is True


def test_pending_recheck_writes_notice(env: tpe.Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_broker import principle_hook as hook

    key = tpe.K("adversary")
    _due_now(env, key)
    assert env.notices(px.NOTICE_RECHECK) == []
    _run_with_changed_rules(env, key)
    notices = env.notices(px.NOTICE_RECHECK)
    assert len(notices) == 1 and "adv-1-bad" in notices[0]["body"] and "停考" in notices[0]["body"]
    _run_with_changed_rules(env, key)
    assert len(env.notices(px.NOTICE_RECHECK)) == 1  # 还没转告的同一条不重复写

    # 走缺模型那条 hook 贴出来。
    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    env.db.set_plan_gate_settings(enabled=True, review_scheme="triple")
    out = hook.handle_hook(
        "claude-post-tool",
        json.dumps({"session_id": "s-1", "cwd": str(env.tmp_path), "tool_name": "Read"}),
        cache_dir=str(env.tmp_path / "cache"),
        state_dir=str(env.state_dir),
    )
    text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert "adv-1-bad" in text and "转告使用者" in text
    assert env.notices(px.NOTICE_RECHECK)[0]["delivered_at"] is not None


# ------------------------------------------------------------------ 核对这一路


def test_checker_exam_renewed_periodically(env: tpe.Env, rig: Rig) -> None:
    # 到期检查：只有核对这一路到期，也起考试进程，只考这一路。
    rig.turn()
    rig.settle()
    rig.set_due("lane=? AND model_family=?", ("checker", "glm"), next_due_at=time.time() - 60)
    rig.turn("核对这一路到期")
    assert rig.workers() == ["glm_acc01"]
    assert rig.cmd_for("glm_acc01")[-2:] == ["--lanes", "checker"] and "--periodic" in rig.cmd_for("glm_acc01")

    # 考试：核对题判分逻辑仍保留；但核对池改由能用名单决定，题库成绩不影响核对池。
    key = tpe.K("checker")
    env.run(key, tpe.FakeAsker())
    keeper = tpe.K("checker", "deepseek", "ds-1")
    env.run(keeper, tpe.FakeAsker())
    px.approve_models(env.state_dir, ["deepseek", "glm-5"], quote="两个都能用")
    with env.db.readonly() as conn:
        assert sorted(px.checker_pool(conn, tpe.SETTINGS)) == [("deepseek", "deepseek"), ("glm", "glm-5")]
    period = float(env.due(key)["period_start"])
    env.clock.t = float(env.due(key)["next_due_at"]) + 1

    ask = tpe.FakeAsker({"chk-1-uphold": tpe.chk_reply(px.CHECKER_UNSURE),
                         "chk-3-half": tpe.chk_reply(px.CHECKER_DISAGREE)})
    report = env.run(key, ask, trigger=px.TRIGGER_PERIODIC)
    assert ask.asked == ["chk-1-uphold#1", "chk-2-overturn#1", "chk-3-half#1"]  # 定期也是 3 道题考 1 遍
    assert report.advanced is True and env.due(key)["last_done_start"] == period
    assert env.verdict(key).passed is False
    with env.db.readonly() as conn:
        # 新口径（P27）：题库成绩不把能用名单里的模型换下。
        assert sorted(px.checker_pool(conn, tpe.SETTINGS)) == [("deepseek", "deepseek"), ("glm", "glm-5")]

    again = env.run(keeper, tpe.FakeAsker(), trigger=px.TRIGGER_PERIODIC)
    assert again.advanced is True and env.verdict(keeper).passed is True


# ------------------------------------------------------------------ 把一个考期重考一次


def test_restart_period_reexamines_whole_period(env: tpe.Env) -> None:
    key = tpe.K("adversary")
    env.run(key, tpe.FakeAsker(), trigger=px.TRIGGER_PERIODIC)
    done = env.due(key)
    first_period = float(done["last_done_start"])
    env.clock.t += HOUR
    ask = tpe.FakeAsker()
    env.run(key, ask, trigger=px.TRIGGER_PERIODIC)
    assert ask.asked == []  # 考完了、没到期：照常不会再考

    assert px.restart_periods_for_model(env.db, "glm", "glm-5", ["adversary"], now=env.clock()) == ["adversary"]
    due = env.due(key)
    assert due["period_start"] == due["next_due_at"] == env.clock()  # 另开一个考期，立即到期
    assert due["last_done_start"] == first_period and env.verdict(key).passed is True  # 重考完之前照旧
    assert len(env.rows(key, first_period)) == 3  # 旧考期的成绩都留着

    ask = tpe.FakeAsker()
    report = env.run(key, ask, trigger=px.TRIGGER_PERIODIC)
    assert ask.asked == ["adv-1-bad#1", "adv-2-ok#1", "adv-3-ok#1"] and report.advanced is True
    assert env.due(key)["last_done_start"] == env.clock.t and len(env.rows(key)) == 6

    # 还没有行的型号也能用：补建一行，立即到期。
    fresh = tpe.K("adversary", "deepseek", "ds-9")
    assert px.restart_period(env.db, fresh, now=env.clock()) is True
    assert env.due(fresh)["period_start"] == env.due(fresh)["next_due_at"] == env.clock()


def test_cli_run_restart_period(rig: Rig, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    from agent_broker import cli

    monkeypatch.setenv("AGENT_BROKER_CONFIG", str(rig.svc.config_path))
    key = px.ExamKey("adversary", "glm", "glm-5.4[1m]", px.taskbook_version())
    with rig.svc.db.readonly() as conn:
        before = px.read_due(conn, key)
    assert before is not None
    seen: list[dict[str, Any]] = []

    def fake_run(_db: Any, **kwargs: Any) -> dict[str, Any]:
        with rig.svc.db.readonly() as conn:
            seen.append({"kwargs": kwargs, "due": px.read_due(conn, key)})
        return {"model_family": kwargs["family"], "model": kwargs["model"], "lanes": [], "quote_samples": []}

    monkeypatch.setattr(px, "run_exam_for_model", fake_run)
    monkeypatch.setattr(px, "load_exam_book", lambda _repo, _ref: tpe._book())
    exam_dir = tpe._exam_dir(rig.tmp_path / "papers")
    base = ["plan-exam", "run", "--worker", "glm_acc01", "--rules-ref", "main", "--rules-repo", str(rig.rules),
            "--state-dir", str(rig.svc.state_dir), "--exam-dir", str(exam_dir), "--lanes", "adversary"]

    assert cli.main([*base, "--restart-period", "--papers", "adv-1-bad"]) == 2  # 小样不换考期
    assert seen == []
    assert cli.main(base) == 0
    assert seen[-1]["due"]["period_start"] == before["period_start"]  # 不带这个开关，考期不动
    started = time.time()
    assert cli.main([*base, "--restart-period"]) == 0
    capsys.readouterr()
    due = seen[-1]["due"]
    assert due["period_start"] == due["next_due_at"] >= started  # 开考前已经另开了一个考期
    assert due["last_done_start"] == before["last_done_start"]
    assert seen[-1]["kwargs"]["trigger"] == px.TRIGGER_ENABLE and seen[-1]["kwargs"]["blackout_until"] is None


# ------------------------------------------------------------------ 默认停用定期再考（P27）


def test_periodic_exam_disabled_by_default_does_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """任务结束时不触发定期再考：默认关，入口处直接返回，不起进程、不读不写到期表、不建标记。"""
    from agent_broker.config import PlanReviewSettings

    assert PlanReviewSettings().periodic_exam_enabled is False
    rig = Rig(tmp_path, monkeypatch, triple=True, enable_periodic=False)
    with rig.svc.db.immediate() as conn:
        conn.execute("DELETE FROM plan_exam_due")
    # 即使所有模型都已过期或没有到期行，默认也不起进程、不写到期表、不建 plan_exam 目录。
    result = rig.turn("默认停用定期再考")
    assert isinstance(result, dict) and result
    assert rig.started == []
    assert rig.due_rows() == []
    assert not (Path(rig.svc.state_dir) / "plan_exam" / "periodic.log").exists()

    # 成绩过期／到期不让能用名单里的模型失去资格。
    px.approve_models(rig.svc.state_dir, ["opus", "neon", "glm"], quote="三个都能用")
    key = px.ExamKey("adversary", "glm", "glm-5.4[1m]", px.taskbook_version())
    px.ensure_due_row(rig.svc.db, key, now=1.0)
    rig.set_due(next_due_at=1.0, last_done_start=None)
    assert rig.check(now=time.time()) == []
    assert rig.started == []
    with rig.svc.db.readonly() as conn:
        assert "glm" in px.passed_models_by_lane(conn, rig.svc.plan_review_settings())["adversary"]
        assert any(f == "glm" for f, _m in px.checker_pool(conn, rig.svc.plan_review_settings()))
