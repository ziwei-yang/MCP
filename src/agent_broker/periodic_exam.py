"""定期再考的到期检查（计划 T18，4.11「什么时候开考」「少重复」「停派窗口」）。默认停用。

考试只在启用前用真实已结案问题考一次，之后不再定期自动考：`plan_review.yaml` 的
`periodic_exam_enabled` 默认是 false，这时 `maybe_start_periodic_exam` 一进来就返回，不查到期、
不起进程。模型能不能用由使用者定的名单决定（`plan-exam approve`），成绩到期、过期都不影响。

只有显式把 `periodic_exam_enabled` 设成 true，下面这一套才生效：普通任务的一轮跑完，
`runner.py` 的 `run_turn` 收尾处调 `maybe_start_periodic_exam` 看一眼。
判断顺序，有一条不满足就停，后面的都不做：

1. 总开关开着，方案是 `triple`（只读两个标记；不满足时别的什么都不读、不写）。
2. 这一轮不是考试来源（`origin` 是 `plan_exam` 的不看，考试进程不会自己再起考试进程）。
3. 审核池里的每个型号，逐个看它的三路（反方、正向、核对）：
   a. 到期表里没有对应的行就补建一行，立即算到期（换了型号或任务书版本）；
   b. 有哪一路已到期；
   c. 这个型号最近没有开考过（只读 `last_started_at`；`exam_recent_start_minutes`，默认 60 分钟）；
   d. 这个型号的账号不在停派时段——在的话只把到期的几路推迟到窗口结束，不起进程；
   e. 起一个独立的考试进程，开考时间由考试进程自己记（`plan_exam.mark_started`），这里只读不写。

没有加锁。「最近开考过就不再起」只是省额度的提示：不记是哪个进程考的，不阻止别的进程考，
手动跑 `plan-exam run` 不看它。两个到期检查碰巧同时到，会各起一个考试进程——计划接受这一点
（第九节第 17 条）：多花一点额度，成绩不受影响；两个进程撞上同一份题后，同一个键只认第一次
写入（T16），后写的那个停下，两边读到的成绩一样。

起的是一个普通的后台子进程：自成一个会话，父进程退出不影响它；不等它结束，不绑核，
不调优先级，不写 systemd unit。
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Mapping, Sequence

SCHEME_TRIPLE = "triple"
LOG_FILE_NAME = "periodic.log"


def start_detached(cmd: Sequence[str], *, env: Mapping[str, str], log_path: Path) -> None:
    """起一个不用等的后台子进程，它的输出追加到记录文件里。"""
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log:
        subprocess.Popen(
            list(cmd),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=dict(env),
            start_new_session=True,
        )


# 起进程只走这个名字。测试的公共夹具把它换成不起进程的，免得测试里真的起考试。
_spawn = start_detached


def build_command(
    worker_id: str,
    lanes: Sequence[str],
    *,
    rules_repo: Path | str,
    rules_ref: str,
    state_dir: Path | str,
) -> list[str]:
    """考试进程的命令行：`plan-exam run --worker <wid> --periodic`，只考到期的几路。"""
    return [
        sys.executable, "-B", "-m", "agent_broker.cli", "plan-exam", "run",
        "--worker", str(worker_id), "--periodic",
        "--rules-ref", str(rules_ref), "--rules-repo", str(rules_repo),
        "--state-dir", str(state_dir), "--lanes", ",".join(lanes),
    ]


def _rules_source(shared_dict: str | None) -> tuple[Path, str] | None:
    """考试读哪份规则：规则仓的主分支，和正式审核读的是同一份。定不出来就返回 None。"""
    from agent_broker import rule_book as rb

    if not shared_dict:
        return None
    repo = rb.rules_repo_from_dictionary_path(Path(shared_dict))
    if repo is None:
        return None
    try:
        ref, _commit = rb._resolve_ref(repo, None)
    except (FileNotFoundError, RuntimeError, OSError):
        return None
    return repo, ref


def _child_env(service: Any) -> dict[str, str]:
    from agent_broker.config import PLAN_REVIEW_SETTINGS_ENV, plan_review_settings_path

    env = dict(os.environ)
    env["AGENT_BROKER_CONFIG"] = str(service.config_path)
    env["AGENT_BROKER_STATE_DIR"] = str(service.state_dir)
    # 考试进程读的 plan_review.yaml 要和这里读的是同一份。
    env.setdefault(PLAN_REVIEW_SETTINGS_ENV, str(plan_review_settings_path(service.config_path)))
    return env


def maybe_start_periodic_exam(
    service: Any,
    task_id: str,
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """到期检查。默认关闭（P27）：入口处直接返回，不读不写，不起后台考试进程。

    只有在 plan_review.yaml 里显式把 periodic_exam_enabled 设为 true 时才继续检查；
    手动命令 `plan-exam run` 始终保留。
    """
    settings = service.plan_review_settings()
    if not bool(getattr(settings, "periodic_exam_enabled", False)):
        return []

    db = service.db
    enabled, shared_dict = db.get_plan_gate_settings()
    if not enabled or db.get_plan_gate_scheme() != SCHEME_TRIPLE:
        return []

    from agent_broker import plan_exam as px

    with db.readonly() as conn:
        task = conn.execute("SELECT origin FROM tasks WHERE task_id=?", (str(task_id),)).fetchone()
    if task is None or str(task["origin"] or "") == px.EXAM_ORIGIN:
        return []

    ts = time.time() if now is None else float(now)
    recent_s = float(int(getattr(settings, "exam_recent_start_minutes", 60))) * 60.0
    config, _warnings = service.load_config()
    version = px.taskbook_version()
    started: list[dict[str, Any]] = []
    rules: tuple[Path, str] | None = None
    env: dict[str, str] | None = None

    for worker_id, family, model in px.exam_candidates(config):
        rows: dict[str, dict[str, Any]] = {}
        with db.readonly() as conn:
            for lane in px.MODEL_LANES:
                row = px.read_due(conn, px.ExamKey(lane, family, model, version))
                if row is not None:
                    rows[lane] = row
        for lane in px.MODEL_LANES:
            if lane not in rows:
                # 换了型号或任务书版本：补建一行（已有就不动），立即算到期。
                rows[lane] = px.ensure_due_row(db, px.ExamKey(lane, family, model, version), now=ts)

        due_lanes = [
            lane for lane in px.MODEL_LANES
            if rows[lane].get("next_due_at") is None or float(rows[lane]["next_due_at"]) <= ts
        ]
        if not due_lanes:
            continue
        if any(
            row.get("last_started_at") is not None and float(row["last_started_at"]) > ts - recent_s
            for row in rows.values()
        ):
            continue  # 最近开考过（只读 last_started_at，这里不写）：先不起新的考试进程

        until = px.blackout_until_for(config, worker_id)(px.ExamKey(due_lanes[0], family, model, version), ts)
        if until is not None:
            # 停派时段：只推迟触发，取现值和窗口结束里较晚的那个；考期不变。
            for lane in due_lanes:
                key = px.ExamKey(lane, family, model, version)
                px.defer_due_until(db, key, float(rows[lane]["period_start"]), float(until), now=ts)
            continue

        if rules is None:
            rules = _rules_source(shared_dict)
            if rules is None:
                return started  # 规则仓定不出来，考试没法起

        cmd = build_command(worker_id, due_lanes, rules_repo=rules[0], rules_ref=rules[1], state_dir=service.state_dir)
        if env is None:
            env = _child_env(service)
        try:
            _spawn(cmd, env=env, log_path=px.exam_state_dir(service.state_dir) / LOG_FILE_NAME)
        except Exception:
            continue  # 这一个没起成：这里只读不写，没起成不留「开考过」的痕迹，下次收尾再试
        started.append({"worker": worker_id, "lanes": list(due_lanes), "cmd": cmd})
    return started
