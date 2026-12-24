"""T24：整体验收。

走的是真的送审入口、分路、起子任务、分批和补答、判定、写库、合入检查，以及真实的
`plan-review object / decide / waive / continue / report / status` 命令；只有模型是假的。
假模型像真模型一样读任务书：从任务书里找这一批要答的编号，去任务书写的规则副本目录里
读规则正文，再照任务书的格式作答；复核模型和原话核对模型也走真实的 `BrokerRechecker` /
`dispatch_check_child` 子任务，在进程内由同一个假模型按任务书作答。每个用例都用 pytest
临时目录里的库、配置、计划仓、规则仓和对话记录，不碰线上的任何东西。

搭场景的函数借自 `test_plan_triple.py`（配置、额度、考试成绩）和 `test_plan_apply.py`
（规则字典、做一个可以合入的写任务）。
"""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from datetime import datetime, timezone
import io
import itertools
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import textwrap
import time
from typing import Any, Callable

import pytest

import test_plan_apply as _apply
import test_plan_exam as _t16
import test_plan_triple as _t10

from agent_broker import cli
from agent_broker import periodic_exam as pex
from agent_broker import plan_exam as px
from agent_broker import plan_lanes as pl
from agent_broker import plan_objection as po
from agent_broker import plan_review as prv
from agent_broker import plan_submission as ps
from agent_broker import plan_triple as ptr
from agent_broker import principle_hook as ph
from agent_broker import rule_book as rb
from agent_broker import rule_dict as rdm
from agent_broker import rules as rules_mod
from agent_broker import user_quotes as uq
from agent_broker.router import canonical_model_family
from agent_broker.runner import BrokerService

REL = "wip/plan.md"
SNAP = "### 本计划原则快照（Principle Snapshot — AI 缓存，人可略过）"

S_BAD = "这一句话以后会被判成违反规则的句子。"
S_BAD_CHANGED = "这一句话已经改写成了外行完全看得懂的说法。"
S_THIRD = "第三句话讲的是做完以后大家怎么验收。"
S_THIRD_CHANGED = "第三句话改成了做完以后由谁来验收。"
S_OTHER = "这里写的是大方向上面的几条考虑内容。"
S_FILENAME = "这里提到了 plan.md 这个文件。"
S2_OTHER = "第二部分的正文写在这里一共有两句话。"
S2_BAD = "实现的时候先建表再写数据就可以了。"
S2_BAD_CHANGED = "实现的时候先核对字段设计再按步骤写入数据。"
S2_THIRD = "第二部分最后一段讲的是上线之后的核对方式。"

PLAIN_REASON = "这一句外行看得懂，不算夹带技术细节。"
AUTHOR_REASON = PLAIN_REASON + "\n详细理由：这句话写的是背景和目的，没有夹带实现细节。"
DEFAULT_AUTHOR_FAMILY = "claude-opus"
_MSG_SEQ = itertools.count(1)

# 临时规则仓：57、68 必须改，60 不必改，152／168／169 归程序查，201 只在第 2 部分查。
RULES = {
    57: "计划里的每一句话都要让外行看得懂不能夹带技术细节。",
    60: "措辞尽量简短一点不要啰嗦重复这一条违反了不必改。",
    68: "出错之后怎么处理要先写清楚为什么不能从根源消除。",
    152: "第 1 部分不超过一页。",
    168: "第 1 部分末尾要有原则快照。",
    169: "第 1 部分不出现文件名、路径、命令、代码。",
    201: "第 2 部分要写清每一步做完以后怎么验证。",
}
RULE_TABLE = (
    "状态：使用者已定\n"
    "\n"
    "| 编号 | 方案 | 第 1 部分 | 第 2 部分 | 程序查 | 审核查 | 违反必须改 |\n"
    "|---|---|---|---|---|---|---|\n"
    "| 57 | 两者 | 是 | 是 | 否 | 是 | 是 |\n"
    "| 60 | 两者 | 是 | 是 | 否 | 是 | 否 |\n"
    "| 68 | 两者 | 是 | 是 | 否 | 是 | 是 |\n"
    "| 152 | 两者 | 是 | 否 | one_page | 否 | 是 |\n"
    "| 168 | 两者 | 是 | 否 | snapshot_present | 否 | 是 |\n"
    "| 169 | 两者 | 是 | 否 | no_code_tokens | 否 | 是 |\n"
    "| 201 | 两者 | 否 | 是 | 否 | 是 | 是 |\n"
)

LEGACY_OK = "看起来没问题。\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用"

# 考过的模型家族：正向三家（多一家备着换），反方三家；核对题谁都没考（核对池空着）。
EXAM_LANES = {
    "forward1": ["claude-opus", "gemini-neon", "deepseek"],
    "forward2": ["claude-opus", "gemini-neon", "deepseek"],
    "adversary": ["minimax", "glm", "gpt"],
}


def plan_text(
    *,
    purpose: tuple[str, ...] = (S_BAD, S_THIRD),
    direction: tuple[str, ...] = (S_OTHER,),
    part2: tuple[str, ...] = (S2_OTHER, S2_BAD),
) -> str:
    return (
        "# 计划标题\n\n状态：审核中。\n\n## 目的\n\n"
        + "\n".join(purpose)
        + "\n\n## 方向\n\n"
        + "\n".join(direction)
        + f"\n\n{SNAP}\n\n- **P1** 表达 ｜ 口径 ｜ 第一项口径。 ｜ 冲突。\n\n"
        "<!-- plan-part1-end -->\n\n## 第 2 部分\n\n"
        + "\n".join(part2)
        + "\n\n<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->\n"
    )


def p1_finding(quote: str, *, trigger: bool = True) -> dict[str, Any]:
    item: dict[str, Any] = {
        "level": "P1",
        "plan_quotes": [quote],
        "what": "这一步照写的顺序做会出错",
        "effect": "计划照着做做不完",
    }
    if trigger:
        item["trigger"] = "先做了后一步，前一步要的东西还没有，流程就停在半路。"
    return item


def impl_question(quote: str) -> dict[str, Any]:
    return {"level": "实现问题", "plan_quotes": [quote], "what": "验收的时候用哪张表来对数还没有说"}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True)


def make_rules_repo(root: Path) -> Path:
    """临时规则仓：编号规则、定了稿的表、共享规则字典，提交在 main 上。"""
    rules = root / "rules"
    rules.mkdir(parents=True)
    (rules / "01_rules.md").write_text(
        "".join(f"- 第 {rid} 条：{body}\n" for rid, body in RULES.items()), encoding="utf-8"
    )
    (rules / "rule_checks.md").write_text(RULE_TABLE, encoding="utf-8")
    (rules / "rule_dictionary.md").write_text(_apply._sample_rule_dict_text(), encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "rules")
    return root


# ---------------------------------------------------------------------------
# 假模型和它这一轮照着演的剧本
# ---------------------------------------------------------------------------


@dataclass
class Script:
    """这一轮各路怎么答。不写就是「没有问题」。"""

    # 反方判违反的编号 → 引的计划原句
    adv_violations: dict[str, str] = field(default_factory=dict)
    # 反方第一次被问到时漏答的编号（补答时会答）
    adv_skip_once: set[str] = field(default_factory=set)
    # 正向各路报的问题：哪一路 → REVIEW_FINDING 的内容
    findings: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # 只在第 1 轮回答里这样报（补答时照 findings 报）
    first_turn_findings: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # 正向报的规则违反：哪一路 → {编号: 计划原句}
    fwd_rules: dict[str, dict[str, str]] = field(default_factory=dict)
    # 实现问题的核对结果：问题编号（或 "*"）→（结论，理由，计划原句）
    impl: dict[str, tuple[str, str, list[str]]] = field(default_factory=dict)
    # 没跑成的 worker → 错误码
    fail: dict[str, str] = field(default_factory=dict)
    # 旧办法（两路、单路）审核的回答
    legacy_reply: str = LEGACY_OK
    # 每次有一路要作答之前调一下（用来在三路跑到一半时做点什么）
    on_lane_reply: Callable[["Current"], None] | None = None
    # 异议复核（recheck）怎么答：结论字符串、{finding_id: 结论} 或回调
    recheck_verdict: Any = pl.RECHECK_DISAGREE
    # 异议复核是否没跑成：bool、失败的 finding_id 集合或回调 (fids, worker_id) -> bool
    recheck_fail: Any = False
    # 异议复核是否标「像规则缺口」：bool 或 finding_id 集合
    recheck_rule_gap: Any = False
    # 异议复核是否故意引错规则原句（核对对不上按拿不准算）
    recheck_bad_quote: bool = False
    # 「是不是同一处」复核怎么答
    same_place_verdict: Any = po.SAME_PLACE_YES
    same_place_fail: bool = False
    # 原话放行（waive）核对模型的回答
    quote_reply: str = 'QUOTE_CHECK {"q1":"是","q2":"是","q3":"是","q4":"否","reason":"说的就是这一条"}'
    quote_fail: bool = False
    # 使用者决定（decide）核对模型的回答
    decide_reply: str = 'DECIDE_CHECK {"own":"是","side":"author","reason":"读出来了"}'
    decide_fail: bool = False


@dataclass
class Current:
    """正在跑的那个子任务。"""

    child_id: str
    lane: str
    turn_no: int
    worker_id: str


@dataclass
class Round:
    """一次送审的结果。"""

    task_id: str
    result: dict[str, Any]
    row: dict[str, Any]
    spawned: list[tuple[str, str, int]]
    prompts: list[tuple[str, str, str]]

    @property
    def review_id(self) -> int:
        return int(self.row["id"])

    @property
    def summary(self) -> dict[str, Any]:
        summary = self.result.get("summary")
        return summary if isinstance(summary, dict) else {}


class _ScriptedAdapter(_t10._MockAdapter):
    """不调模型：回答由 World 里的假模型现算。"""

    def __init__(self, driver_id: str, world: "World") -> None:
        super().__init__(driver_id, {})
        self._world = world

    def prepare_pinned_execution(self, driver: Any, account: Any, worker: Any, role_mode: Any,
                                 workdir: Path, prompt: str, attempt_id: str, pin_dir: Path,
                                 **kwargs: Any) -> Any:
        self._behavior = {worker.worker_id: self._world.model_reply(worker.worker_id, prompt)}
        return super().prepare_pinned_execution(
            driver, account, worker, role_mode, workdir, prompt, attempt_id, pin_dir, **kwargs
        )


class World:
    """一套临时的库、配置、计划仓、规则仓、代码仓，加一个假模型。"""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        batch_size: int = 2,
        review_workers: list[str] | None = None,
    ) -> None:
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.tmp = tmp_path
        self.monkeypatch = monkeypatch
        if review_workers is not None:
            build = _t10._build_cfg

            def _narrow(path: Path) -> dict[str, Any]:
                cfg = build(path)
                cfg["pools"]["review"]["tiers"] = [
                    {"name": "primary", "strategy": "remaining_weighted", "workers": list(review_workers)}
                ]
                return cfg

            monkeypatch.setattr(_t10, "_build_cfg", _narrow)

        # 新审核的设置文件放在临时目录里；启用检查也读它，不读家目录里的那一份。
        self.settings_path = tmp_path / "plan_review.yaml"
        self.settings_path.write_text(
            f"exam_max_false_positives: 0.5\nadversary_batch_size: {batch_size}\n", encoding="utf-8"
        )
        monkeypatch.setenv("AGENT_BROKER_PLAN_REVIEW", str(self.settings_path))
        monkeypatch.delenv("AGENT_BROKER_DESIGN_PRINCIPLES", raising=False)

        svc, repo, plan, _ = _t10._setup(tmp_path, monkeypatch, behavior={}, triple=False)
        self.svc: BrokerService = svc
        self.db = svc.db
        self.state_dir = tmp_path / "state"
        self.chats = tmp_path / "chats"
        self.claude_dir = self.chats / "claude"
        self.codex_dir = self.chats / "codex"
        self.plan_repo = repo
        self.plan = plan
        self.root = str(repo.resolve())
        self.write_plan(plan_text())

        # 让 CLI 入口只读写临时目录里的配置、库、设置和对话记录，绝不碰线上。
        monkeypatch.setenv("AGENT_BROKER_CONFIG", str(svc.config_path))
        monkeypatch.setenv("AGENT_BROKER_STATE_DIR", str(self.state_dir))
        monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
        monkeypatch.setattr(
            uq.QuoteSources,
            "default",
            classmethod(lambda cls: uq.QuoteSources(claude_dir=self.claude_dir, codex_dir=self.codex_dir)),
        )
        monkeypatch.setattr(cli, "BrokerService", lambda *a, **kw: self.svc)
        monkeypatch.setattr(uq, "_run_child_subprocess", self._run_quote_check_child)

        self.rules_repo = make_rules_repo(tmp_path / "rules_repo")
        self.shared_dict = self.rules_repo / "rules" / "rule_dictionary.md"
        self.code_repo = _apply._init_repo(tmp_path / "code_repo", with_dict=True)

        self.script = Script()
        self.current: Current | None = None
        self.sessions: dict[str, dict[str, Any]] = {}
        self.spawned: list[tuple[str, str, int]] = []
        self.prompts: list[tuple[str, str, str]] = []
        self.recheck_calls: list[dict[str, Any]] = []
        self.quote_check_calls: list[dict[str, Any]] = []
        self.child_errors: list[str] = []
        for driver_id in _t10.DRIVERS:
            svc.registry.register(_ScriptedAdapter(driver_id, self))
        self._install_child_runner()

        # 上线第一步（U0）之后的样子：合入检查开着，标记是 legacy。
        assert self.gate("enable", shared_dict=str(self.shared_dict)) == 0
        assert self.scheme() == "legacy"

    # --- 开关与考试成绩 ---

    def gate(self, action: str, scheme: str | None = None, shared_dict: str | None = None) -> int:
        ns = argparse.Namespace(
            action=action, scheme=scheme, shared_dict=shared_dict, state_dir=str(self.state_dir)
        )
        return cli._cmd_plan_gate(ns)

    def scheme(self) -> str:
        return str(self.db.get_plan_gate_scheme())

    def seed_exams(self) -> None:
        """写一份考过的成绩：程序题全过，三路各有考过的家族；核对题谁都没考。"""
        period = 1_700_000_000.0
        px.write_result(self.db, px.program_key(), period, "q1", 1, passed=True, now=period)
        _t10._insert_exam_results(self.svc, EXAM_LANES)

    def seed_checkers(self, *families: str) -> None:
        """让指定家族通过核对题考试；不传则让三路里的 6 个家族全部通过核对题。"""
        want = set(families) if families else {f for fams in EXAM_LANES.values() for f in fams}
        cfg, _ = self.svc.load_config()
        period = 1_700_000_000.0
        seen: set[tuple[str, str]] = set()
        for worker in cfg.workers.values():
            fam = canonical_model_family(worker.model)
            if fam not in want or (fam, worker.model) in seen:
                continue
            seen.add((fam, worker.model))
            key = px.ExamKey(px.LANE_CHECKER, fam, worker.model, px.taskbook_version())
            # 到期行可能已被定期考试建好：把成绩记在它当前的考期上，再推进考期。
            due_period = float(px.ensure_due_row(self.db, key, now=period)["period_start"])
            px.write_result(self.db, key, due_period, "chk-1", 1, passed=True, now=due_period)
            px.advance_period(self.db, key, due_period, now=due_period, interval_s=14 * 86400.0)

    def enable_triple(self, *, with_checkers: bool = False) -> None:
        """上线第 U5 步：考过了才开得了。"""
        self.seed_exams()
        if with_checkers:
            self.seed_checkers()
        assert self.gate("enable", scheme="triple") == 0
        assert self.scheme() == "triple"

    # --- 假对话记录与真实 CLI 命令 ---

    def say_user(
        self,
        text: str,
        *,
        ts: float | None = None,
        session: str = "sess-main",
        name: str | None = None,
        human: bool = True,
    ) -> Path:
        """在临时目录里写一条 Claude 主对话记录，不碰真实的 `~/.claude`。"""
        when = (time.time() + 5.0) if ts is None else float(ts)
        iso = lambda t: datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        msg_id = f"u-{next(_MSG_SEQ):04d}"
        user_rec: dict[str, Any] = {
            "type": "user",
            "uuid": msg_id,
            "sessionId": session,
            "timestamp": iso(when),
            "isSidechain": False,
            "message": {"role": "user", "content": text},
        }
        if human:
            user_rec["origin"] = {"kind": "human"}
            user_rec["promptSource"] = "typed"
        records = [
            {
                "type": "assistant",
                "uuid": f"a-{next(_MSG_SEQ):04d}",
                "sessionId": session,
                "timestamp": iso(when - 2.0),
                "message": {"role": "assistant", "content": [{"type": "text", "text": "请确认这一条。"}]},
            },
            user_rec,
            {
                "type": "assistant",
                "uuid": f"a-{next(_MSG_SEQ):04d}",
                "sessionId": session,
                "timestamp": iso(when + 2.0),
                "message": {"role": "assistant", "content": [{"type": "text", "text": "好的，记下了。"}]},
            },
        ]
        fname = name or f"{msg_id}.jsonl"
        path = self.claude_dir / "-Users-test-repo" / fname
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
        return path

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(list(argv))
        return int(rc), out.getvalue(), err.getvalue()

    def cmd_object(
        self,
        *finding_ids: int,
        reason: str = AUTHOR_REASON,
        author_family: str | None = DEFAULT_AUTHOR_FAMILY,
        rerun: bool = False,
        plan: str | None = None,
        as_json: bool = False,
    ) -> tuple[int, str, str]:
        argv = ["plan-review", "object", "--state-dir", str(self.state_dir)]
        if rerun:
            argv.append("--rerun")
            if plan is not None:
                argv.extend(["--plan", plan])
        else:
            rfile = self.tmp / f"reason_{next(_MSG_SEQ)}.md"
            rfile.write_text(reason, encoding="utf-8")
            for fid in finding_ids:
                argv.extend(["--finding", str(fid)])
            argv.extend(["--reason-file", str(rfile)])
        if author_family:
            argv.extend(["--author-family", author_family])
        if as_json:
            argv.append("--json")
        return self.run_cli(*argv)

    def cmd_decide(
        self,
        finding_id: int,
        quote: str | None = None,
        *,
        author_family: str | None = DEFAULT_AUTHOR_FAMILY,
        as_json: bool = False,
    ) -> tuple[int, str, str]:
        argv = ["plan-review", "decide", "--finding", str(finding_id), "--state-dir", str(self.state_dir)]
        if quote is not None:
            argv.extend(["--quote", quote])
        if author_family is not None:
            argv.extend(["--author-family", author_family])
        if as_json:
            argv.append("--json")
        return self.run_cli(*argv)

    def cmd_waive(
        self,
        finding_id: int,
        quote: str,
        *,
        author_family: str | None = DEFAULT_AUTHOR_FAMILY,
        as_json: bool = False,
    ) -> tuple[int, str, str]:
        argv = [
            "plan-review",
            "waive",
            "--finding",
            str(finding_id),
            "--quote",
            quote,
            "--state-dir",
            str(self.state_dir),
        ]
        if author_family is not None:
            argv.extend(["--author-family", author_family])
        if as_json:
            argv.append("--json")
        return self.run_cli(*argv)

    def cmd_continue(
        self,
        part: int,
        quote: str,
        *,
        plan: str | None = None,
        as_json: bool = False,
    ) -> tuple[int, str, str]:
        argv = [
            "plan-review",
            "continue",
            "--plan",
            plan or str(self.plan),
            "--part",
            str(part),
            "--quote",
            quote,
            "--state-dir",
            str(self.state_dir),
        ]
        if as_json:
            argv.append("--json")
        return self.run_cli(*argv)

    def cmd_report(self, *, plan: str | None = None, as_json: bool = False) -> tuple[int, str, str]:
        argv = ["plan-review", "report", "--plan", plan or str(self.plan), "--state-dir", str(self.state_dir)]
        if as_json:
            argv.append("--json")
        return self.run_cli(*argv)

    def cmd_status(self, *, plan: str | None = None, as_json: bool = False) -> tuple[int, str, str]:
        argv = ["plan-review", "status", "--state-dir", str(self.state_dir)]
        if plan is not None:
            argv.extend(["--plan", plan])
        if as_json:
            argv.append("--json")
        return self.run_cli(*argv)

    def notices(self, kind: str) -> list[dict[str, Any]]:
        return [n for n in self.db.list_plan_notices(limit=200) if n["kind"] == kind]

    def objections_for(self, finding_id: int) -> list[dict[str, Any]]:
        with self.db.readonly() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM plan_objections WHERE finding_id=? ORDER BY id", (finding_id,)
                ).fetchall()
            ]

    def latest_objection(self, finding_id: int) -> dict[str, Any]:
        rows = self.objections_for(finding_id)
        assert rows, f"finding {finding_id} has no objections"
        return rows[-1]

    # --- 假模型 ---

    def _run_quote_check_child(self, service: Any, child_id: str, worker_id: str) -> None:
        """原话核对（quote_check）子任务在进程内跑，走真实的 runner 和假 adapter。"""
        before = self.current
        self.current = Current(child_id, uq.LANE_QUOTE_CHECK, 1, worker_id)
        try:
            service.run_turn(child_id, 1, worker=worker_id)
        except Exception as exc:
            self.child_errors.append(f"quote_check/{worker_id}/1: {exc!r}")
        finally:
            self.current = before

    def _install_child_runner(self) -> None:
        """子任务不起真的进程，在本进程里跑；三路和旧路记进 spawned，复核记进 recheck_calls。"""
        orig_popen = subprocess.Popen
        world = self

        class _InProcessChild:
            def __init__(self, cmd: list[str]) -> None:
                self.pid = os.getpid()
                at = cmd.index("run")
                child_id = cmd[at + 1]
                turn_no = int(cmd[at + 2]) if cmd[at + 2].isdigit() else 1
                worker_id = cmd[cmd.index("--worker") + 1]
                with world.db.readonly() as conn:
                    row = conn.execute(
                        "SELECT review_lane, origin FROM tasks WHERE task_id=?", (child_id,)
                    ).fetchone()
                lane = str(row["review_lane"]) if row and row["review_lane"] else ""
                if not lane and row and str(row["origin"] or "") == "plan_recheck":
                    lane = "recheck"
                if lane not in ("recheck", uq.LANE_QUOTE_CHECK):
                    world.spawned.append((lane, worker_id, turn_no))
                before = world.current
                world.current = Current(child_id, lane, turn_no, worker_id)
                try:
                    world.svc.run_turn(child_id, turn_no, worker=worker_id)
                except Exception as exc:  # 真的子进程出错只是退出码不为 0，父进程照常往下走
                    world.child_errors.append(f"{lane}/{worker_id}/{turn_no}: {exc!r}")
                finally:
                    world.current = before

            def poll(self) -> int:
                return 0

            def wait(self, timeout: float | None = None) -> int:
                return 0

        def _dispatch(cmd: Any, *args: Any, **kwargs: Any) -> Any:
            if (
                isinstance(cmd, list)
                and "agent_broker.cli" in cmd
                and "run" in cmd
                and "plan-exam" not in cmd
            ):
                return _InProcessChild(cmd)
            return orig_popen(cmd, *args, **kwargs)

        self.monkeypatch.setattr("agent_broker.plan_triple.subprocess.Popen", _dispatch)
        self.monkeypatch.setattr("agent_broker.runner.subprocess.Popen", _dispatch)
        self.monkeypatch.setattr("agent_broker.plan_exam.subprocess.Popen", _dispatch)

    def model_reply(self, worker_id: str, prompt: str) -> dict[str, Any]:
        cur = self.current
        lane = cur.lane if cur is not None else ""
        self.prompts.append((lane, worker_id, prompt))
        if lane == "recheck":
            return self._recheck_reply(worker_id, prompt)
        if lane == uq.LANE_QUOTE_CHECK:
            return self._quote_check_reply(worker_id, prompt)
        if worker_id in self.script.fail:
            return {"ok": False, "summary": "这一路没跑成", "error_code": self.script.fail[worker_id]}
        if cur is None or not lane:
            return {"ok": True, "reply": self.script.legacy_reply, "session_id": f"s-{worker_id}"}
        if self.script.on_lane_reply is not None:
            self.script.on_lane_reply(cur)
        memory = self.sessions.setdefault(cur.child_id, {})
        found = re.search(r"^- 规则副本目录：(.+)$", prompt, re.MULTILINE)
        if found:
            memory["rules_dir"] = found.group(1).strip()
        bodies = self._rule_bodies(memory.get("rules_dir"))
        if lane == "adversary":
            reply = self._adversary_reply(prompt, bodies)
        else:
            reply = self._forward_reply(cur, prompt, bodies)
        return {"ok": True, "reply": reply, "session_id": f"s-{cur.child_id}"}

    def _recheck_reply(self, worker_id: str, prompt: str) -> dict[str, Any]:
        """像真复核模型一样读任务书里的每一条，照 Script 回答。"""
        cfg, _ = self.svc.load_config()
        model = cfg.workers[worker_id].model if worker_id in cfg.workers else worker_id
        family = canonical_model_family(model)
        is_same_place = "# 复核的任务书（是不是同一处" in prompt
        self.recheck_calls.append(
            {
                "worker_id": worker_id,
                "model": model,
                "family": family,
                "prompt": prompt,
                "is_same_place": is_same_place,
            }
        )
        if is_same_place:
            if self.script.same_place_fail:
                return {"ok": False, "summary": "同一处复核没跑成", "error_code": "quota_exhausted"}
            blocks = re.split(r"^## 第 \d+ 条：新报的问题 F(\d+)\s*$", prompt, flags=re.MULTILINE)
            lines: list[str] = []
            for idx in range(1, len(blocks), 2):
                fid = int(blocks[idx])
                body = blocks[idx + 1]
                cids = [int(x) for x in re.findall(r"^- 问题 F(\d+)：", body, re.MULTILINE)]
                verdict = (
                    self.script.same_place_verdict(fid, cids)
                    if callable(self.script.same_place_verdict)
                    else str(self.script.same_place_verdict)
                )
                ans: dict[str, Any] = {"id": f"F{fid}", "verdict": verdict, "reason": "逐句对比过"}
                if cids:
                    ans["same_as"] = f"F{cids[0]}"
                lines.append("RULE_ANSWER " + json.dumps(ans, ensure_ascii=False))
            return {"ok": True, "reply": "\n".join(lines), "session_id": f"rc-{worker_id}"}

        blocks = re.split(r"^## 第 \d+ 条：问题 F(\d+)\s*$", prompt, flags=re.MULTILINE)
        fids = [int(blocks[idx]) for idx in range(1, len(blocks), 2)]
        failed = (
            bool(self.script.recheck_fail(fids, worker_id))
            if callable(self.script.recheck_fail)
            else (
                any(fid in self.script.recheck_fail for fid in fids)
                if isinstance(self.script.recheck_fail, (set, frozenset, list, tuple))
                else bool(self.script.recheck_fail)
            )
        )
        if failed:
            return {"ok": False, "summary": "复核没跑成", "error_code": "quota_exhausted"}
        lines = []
        for idx in range(1, len(blocks), 2):
            fid = int(blocks[idx])
            body = blocks[idx + 1]
            rv = self.script.recheck_verdict
            if callable(rv):
                verdict = str(rv(fid, worker_id))
            elif isinstance(rv, dict):
                verdict = str(rv.get(fid, pl.RECHECK_DISAGREE))
            else:
                verdict = str(rv)
            ans = {"id": f"F{fid}", "verdict": verdict, "reason": "逐句核对过"}
            m_rule = re.search(r"^- 规则正文：\n(.*?)\n- 计划相关段落：", body, re.MULTILINE | re.DOTALL)
            if m_rule:
                rule_body = m_rule.group(1).strip()
                if rule_body and rule_body != "（没有规则正文）":
                    ans["rule_quote"] = (
                        "规则里根本没有出现过的一句话。" if self.script.recheck_bad_quote else rule_body
                    )
            rg = self.script.recheck_rule_gap
            if (isinstance(rg, (set, frozenset, list, tuple)) and fid in rg) or (isinstance(rg, bool) and rg):
                ans["rule_gap"] = True
            lines.append("RULE_ANSWER " + json.dumps(ans, ensure_ascii=False))
        return {"ok": True, "reply": "\n".join(lines), "session_id": f"rc-{worker_id}"}

    def _quote_check_reply(self, worker_id: str, prompt: str) -> dict[str, Any]:
        """原话核对（waive / decide）假模型。"""
        cfg, _ = self.svc.load_config()
        model = cfg.workers[worker_id].model if worker_id in cfg.workers else worker_id
        family = canonical_model_family(model)
        is_decide = "DECIDE_CHECK" in prompt
        self.quote_check_calls.append(
            {
                "worker_id": worker_id,
                "model": model,
                "family": family,
                "prompt": prompt,
                "kind": "decide" if is_decide else "waive",
            }
        )
        if is_decide:
            if self.script.decide_fail:
                return {"ok": False, "summary": "读回复没跑成", "error_code": "quota_exhausted"}
            return {"ok": True, "reply": self.script.decide_reply, "session_id": f"qc-{worker_id}"}
        if self.script.quote_fail:
            return {"ok": False, "summary": "原话核对没跑成", "error_code": "quota_exhausted"}
        return {"ok": True, "reply": self.script.quote_reply, "session_id": f"qc-{worker_id}"}

    @staticmethod
    def _rule_bodies(rules_dir: str | None) -> dict[str, str]:
        """像真模型一样，去任务书写的规则副本目录里读规则正文。"""
        bodies: dict[str, str] = {}
        if not rules_dir or not Path(rules_dir).is_dir():
            return bodies
        for path in sorted(Path(rules_dir).glob("*.md")):
            for rid, body in rb.parse_numbered_rules(path.read_text(encoding="utf-8")).items():
                bodies[str(rid)] = body
        return bodies

    def _adversary_reply(self, prompt: str, bodies: dict[str, str]) -> str:
        # 发给模型的内容前面可能还有别的段落，所以按行找补答的标题。
        is_reask = re.search(r"^# 补答", prompt, re.MULTILINE) is not None
        if is_reask:
            ids = re.findall(r"^- 第 (\S+) 条：", prompt, re.MULTILINE)
        else:
            ids = re.findall(r"^- (\d+)（[^）]+）$", prompt, re.MULTILINE)
            ids += re.findall(r"^- (P\d+) ", prompt, re.MULTILINE)
        lines: list[str] = []
        for item_id in ids:
            if not is_reask and item_id in self.script.adv_skip_once:
                self.script.adv_skip_once.discard(item_id)
                continue
            answer: dict[str, Any] = {"id": item_id, "verdict": "守住", "checked": ["目的"]}
            if item_id in bodies:
                answer["rule_quote"] = bodies[item_id]
            quote = self.script.adv_violations.get(item_id)
            if quote is not None:
                answer["verdict"] = "违反"
                answer.pop("checked")
                answer["plan_quotes"] = [quote]
            lines.append("RULE_ANSWER " + json.dumps(answer, ensure_ascii=False))
        return "\n".join(lines) or "这一批没有要答的条目。"

    def _forward_reply(self, cur: Current, prompt: str, bodies: dict[str, str]) -> str:
        findings = list(self.script.findings.get(cur.lane) or [])
        if cur.turn_no == 1 and cur.lane in self.script.first_turn_findings:
            findings = list(self.script.first_turn_findings[cur.lane])
        lines = ["REVIEW_FINDING " + json.dumps(item, ensure_ascii=False) for item in findings]
        for rule_id, quote in (self.script.fwd_rules.get(cur.lane) or {}).items():
            lines.append(
                "RULE_ANSWER "
                + json.dumps(
                    {"id": str(rule_id), "verdict": "违反", "rule_quote": bodies[str(rule_id)],
                     "plan_quotes": [quote]},
                    ensure_ascii=False,
                )
            )
        memory = self.sessions.setdefault(cur.child_id, {})
        parts = prompt.split("## 第 1 部分留下的实现问题", 1)
        if len(parts) == 2:
            memory["impl_ids"] = re.findall(r"^- (Q\d+)：", parts[1].split("\n## ", 1)[0], re.MULTILINE)
        for qid in memory.get("impl_ids") or []:
            state, reason, quotes = self.script.impl.get(
                qid, self.script.impl.get("*", ("解决了", "第 2 部分已经写清楚了", []))
            )
            lines.append(
                "IMPL_CHECK "
                + json.dumps(
                    {"id": qid, "state": state, "plan_quotes": list(quotes), "reason": reason},
                    ensure_ascii=False,
                )
            )
        counts = {lv: sum(1 for f in findings if f.get("level") == lv) for lv in ("P0", "P1", "P2")}
        lines.append(
            f"PLAN_REVIEW_RESULT P0={counts['P0']} P1={counts['P1']} P2={counts['P2']} 同类问题=有 根源消灭=有"
        )
        return "\n".join(lines)

    # --- 用例里用的动作 ---

    def write_plan(self, text: str, rel: str = REL) -> Path:
        path = self.plan_repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def submit(
        self,
        part: int = 1,
        *,
        rel: str = REL,
        prompt: str = "请审这份计划。",
        worker: str | None = None,
        fixed_lines: bool = False,
        role: str = "plan_review",
    ) -> Round:
        """送审一轮。fixed_lines：像旧 MCP 会话那样，不传参数，只在任务说明里写固定行。"""
        spawned_at, prompts_at = len(self.spawned), len(self.prompts)
        kwargs: dict[str, Any] = {"role": role, "workdir": str(self.plan_repo)}
        if fixed_lines:
            prompt = f"{prompt}\n计划路径：{self.plan_repo / rel}\n审核部分：{part}"
        else:
            kwargs.update(plan_path=rel, plan_part=part)
        if worker is not None:
            kwargs["worker"] = worker
        task = self.svc.create_task(prompt=prompt, **kwargs)
        try:
            result = self.svc.run_turn(task["task_id"], 1)
        except Exception as exc:
            result = {"status": "raised", "error": repr(exc)}
        row = self.db.get_plan_review(task["task_id"], 1)
        return Round(
            task_id=task["task_id"],
            result={**result, "create": task},
            row=dict(row) if row is not None else {},
            spawned=self.spawned[spawned_at:],
            prompts=self.prompts[prompts_at:],
        )

    def reload(self, review: Round) -> dict[str, Any]:
        row = self.db.get_plan_review(review.task_id, 1)
        assert row is not None
        return dict(row)

    def part_state(self, part: int, rel: str = REL) -> str:
        with self.db.readonly() as conn:
            return prv.query_plan_part_state(
                conn, self.root, rel, part, plan_path=self.plan_repo / rel
            ).state

    def findings(self, review: Round, **where: Any) -> list[dict[str, Any]]:
        with self.db.readonly() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM plan_findings WHERE review_id=? ORDER BY id", (review.review_id,)
                ).fetchall()
            ]
        return [r for r in rows if all(r.get(k) == v for k, v in where.items())]

    def one(self, review: Round, **where: Any) -> dict[str, Any]:
        rows = self.findings(review, **where)
        assert len(rows) == 1, rows
        return rows[0]

    def finding(self, finding_id: int) -> dict[str, Any]:
        with self.db.readonly() as conn:
            row = conn.execute("SELECT * FROM plan_findings WHERE id=?", (finding_id,)).fetchone()
        assert row is not None
        return dict(row)

    def objection(self, objection_id: int) -> dict[str, Any]:
        with self.db.readonly() as conn:
            row = conn.execute("SELECT * FROM plan_objections WHERE id=?", (objection_id,)).fetchone()
        assert row is not None
        return dict(row)

    def lane_turns(self, review: Round, lane: str) -> list[tuple[int, int]]:
        return [
            (int(t.get("batch_no") or 1), int(t.get("is_reask") or 0))
            for t in self.db.get_lane_turns(review.review_id, lane)
        ]

    # --- 可以合入的写任务和合入 ---

    def write_task(self, content: str = "print('v2')\n") -> tuple[str, str]:
        tid, sha, _wt = _apply._create_completed_write_task(self.svc, self.code_repo, {"src/app.py": content})
        return tid, sha

    def apply(self, tid: str, sha: str, rel: str | None = REL) -> str:
        """合入。放行返回 "applied"，被拦返回原因代码。rel=None 表示不传 plan_paths。"""
        kwargs: dict[str, Any] = {
            "expected_patch_sha256": sha,
            "require_review_match": False,
        }
        if rel is not None:
            kwargs["plan_paths"] = [str(self.plan_repo / rel)]
        try:
            res = self.svc.worktree_action(tid, "apply", **kwargs)
        except _apply.BrokerDBError:
            return str(self.svc.db.list_plan_apply_rejections(tid)[-1]["reason_code"])
        return str(res["status"])


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


def _families(workers: list[str], w: World) -> list[str]:
    cfg, _ = w.svc.load_config()
    return [canonical_model_family(cfg.workers[wid].model) for wid in workers]


# ---------------------------------------------------------------------------
# 场景 1：一份新计划从头走到合入
# ---------------------------------------------------------------------------


def test_s1_new_plan_from_first_submission_to_apply(world: World) -> None:
    """退回一次 → 改 → 三路 → 反方补答 → 一路作废换模型 → 审第 1 部分异议交使用者定 → 通过
    → 点名单模型再审一次且没跑成 → 第 2 部分 → 审第 2 部分异议由复核定 → 合入检查放行。"""
    w = world
    w.enable_triple(with_checkers=True)
    tid, sha = w.write_task()
    assert w.apply(tid, sha) == "part1_not_reviewed"

    # 1. 程序退回一次：第 1 部分里有文件名，不派任何模型，不算轮次。
    w.write_plan(plan_text(purpose=(S_FILENAME, S_THIRD)))
    r0 = w.submit(1)
    assert r0.row["scheme"] == "triple" and r0.row["status"] == "precheck_rejected"
    assert r0.spawned == [] and r0.prompts == []
    assert r0.row["round_no"] is None and not r0.row["counts_round"]
    assert r0.result["create"]["plan_precheck"]
    hit = w.one(r0, source="program")
    assert hit["rule_id"] == 169 and hit["must_fix"] == 1
    assert w.part_state(1) == prv.PART_STATE_NOT_PASSED

    # 2. 改 → 三路。反方第 2 批漏答第 68 条，要补答；有一路正向超时，作废换模型。
    w.write_plan(plan_text())
    w.script = Script(
        adv_violations={"57": S_BAD},
        adv_skip_once={"68"},
        fail={"neo_acc01": "timeout"},
        findings={"forward1": [impl_question(S_THIRD)]},
    )
    r1 = w.submit(1)
    assert w.child_errors == []
    assert r1.row["status"] == "not_converged", r1.row["reason"]
    assert pl.BLOCK_REASON_MUST_FIX in r1.row["reason"]
    assert r1.row["round_no"] == 1 and r1.row["counts_round"] == 1
    assert "triple_review" in r1.summary

    # 反方补答：同一个模型、同一个会话里，第 1 批、第 2 批、再补答一次；补答只问缺的那一条。
    adv = [(wid, turn) for lane, wid, turn in r1.spawned if lane == "adversary"]
    assert [turn for _wid, turn in adv] == [1, 2, 3] and len({wid for wid, _turn in adv}) == 1
    assert w.lane_turns(r1, "adversary") == [(1, 0), (2, 0), (2, 1)]
    reask = [p for lane, _wid, p in r1.prompts if lane == "adversary"][-1]
    assert "# 补答" in reask and "第 68 条" in reask and "第 57 条" not in reask

    # 一路作废换模型：只有超时的那一路换了家族，另一路正向只跑了一次。
    bad_lane = next(lane for lane, wid, _turn in r1.spawned if wid == "neo_acc01")
    tried = [wid for lane, wid, turn in r1.spawned if lane == bad_lane and turn == 1]
    assert len(tried) == 2 and tried[0] == "neo_acc01"
    assert len(set(_families(tried, w))) == 2
    other = "forward2" if bad_lane == "forward1" else "forward1"
    assert len([1 for lane, _wid, _turn in r1.spawned if lane == other]) == 1
    final = {row["lane"]: row for row in w.db.get_lane_rows(r1.review_id) if row["status"] == "valid"}
    assert set(final) == set(prv.REVIEW_LANES)
    assert len({row["model_family"] for row in final.values()}) == 3

    violation = w.one(r1, kind=pl.KIND_VIOLATION)
    assert (violation["rule_id"], violation["must_fix"], violation["status"]) == (57, 1, ps.FINDING_STATUS_OPEN)
    question = w.one(r1, kind=pl.KIND_IMPL_QUESTION)
    assert question["must_fix"] == 0

    # 3. 真实命令：作者对第 57 条提异议，复核后交使用者定；这一轮的状态和轮次都不变。
    w.script = Script(recheck_verdict=pl.RECHECK_AGREE)
    rc, out_txt, err_txt = w.cmd_object(violation["id"], as_json=True)
    assert rc == 0, (out_txt, err_txt)
    obj1 = w.latest_objection(violation["id"])
    assert obj1["status"] == prv.OBJECTION_STATUS_TO_USER
    assert obj1["review_verdict"] == pl.RECHECK_AGREE
    assert w.finding(violation["id"])["status"] == ps.FINDING_STATUS_TO_USER
    row = w.reload(r1)
    assert (row["status"], row["round_no"]) == ("not_converged", 1)
    assert w.part_state(1) == prv.PART_STATE_NOT_PASSED
    assert w.apply(tid, sha) == "part1_not_converged"

    # 4. 真实命令：使用者在主对话里判「作者对」→ decide 核对原话并重算同一轮，不重跑三路、不加轮次 → 通过。
    user_ans = "第 57 条这一处我判作者对，理由成立。"
    w.say_user(user_ans, ts=float(obj1["asked_at"]) + 10.0)
    w.script = Script(decide_reply='DECIDE_CHECK {"own":"是","side":"author","reason":"使用者判作者对"}')
    ran = len(w.spawned)
    rc, out_txt, err_txt = w.cmd_decide(violation["id"], user_ans, as_json=True)
    assert rc == 0, (out_txt, err_txt)
    decided_out = json.loads(out_txt)
    assert decided_out["outcome"] == uq.OUTCOME_DECIDED
    assert decided_out["rejudge"]["called"] is True
    assert decided_out["rejudge"]["result"]["rejudged"] is True and decided_out["rejudge"]["result"]["passed"] is True
    assert len(w.spawned) == ran
    row = w.reload(r1)
    assert (row["status"], row["converged"], row["round_no"]) == ("converged", 1, 1)
    assert w.part_state(1) == prv.PART_STATE_PASSED
    assert w.apply(tid, sha) == "part2_not_reviewed"

    # 5. 点名单模型再审一次且没跑成：不走三路，不影响已通过的状态。
    w.script = Script(fail={"opus_acc01": "timeout"})
    r2 = w.submit(1, worker="opus_acc01")
    assert r2.spawned == []
    assert r2.row["status"] not in prv.VERDICT_REVIEW_STATUSES, r2.row["status"]
    assert r2.row["round_no"] is None and not r2.row["counts_round"]
    assert w.part_state(1) == prv.PART_STATE_PASSED
    assert w.apply(tid, sha) == "part2_not_reviewed"

    # 6. 第 2 部分：第 1 部分留下的实现问题由正向第 1 路逐条答；正向第 2 路报一个 P1。
    w.script = Script(findings={"forward2": [p1_finding(S2_BAD)]})
    r3 = w.submit(2)
    assert w.child_errors == []
    assert r3.row["status"] == "not_converged", r3.row["reason"]
    assert r3.row["round_no"] == 1  # 第 2 部分的轮次自己数
    f1_brief = next(p for lane, _wid, p in r3.prompts if lane == "forward1")
    assert f"Q{question['id']}" in f1_brief
    check = w.one(r3, kind=pl.KIND_IMPL_CHECK)
    assert check["status"] != pl.FINDING_STATUS_UNSOLVED
    p1 = w.one(r3, kind="P1")
    assert w.apply(tid, sha) == "review_not_converged"

    # 7. 真实命令：作者对第 2 部分的 P1 提异议，复核明确说和原判相反：异议成立，重算 → 通过。
    w.script = Script(recheck_verdict=pl.RECHECK_DISAGREE)
    ran_p2 = len(w.spawned)
    rc, out_txt, err_txt = w.cmd_object(p1["id"], as_json=True)
    assert rc == 0, (out_txt, err_txt)
    obj_res = json.loads(out_txt)
    assert obj_res["filed"][0]["upheld"] is True
    assert obj_res["rejudge"]["rejudged"] is True and obj_res["rejudge"]["passed"] is True
    assert len(w.spawned) == ran_p2
    assert w.latest_objection(p1["id"])["status"] == prv.OBJECTION_STATUS_SETTLED
    assert w.finding(p1["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert w.part_state(2) == prv.PART_STATE_PASSED

    # 8. 合入检查放行，记下核对用的两条记录。
    assert w.apply(tid, sha) == "applied"
    assert (w.code_repo / "src/app.py").read_text(encoding="utf-8") == "print('v2')\n"
    journal = w.db.get_latest_apply_journal_for_turn(tid, 1, applied_only=True)
    assert journal is not None
    with w.db.readonly() as conn:
        raw = conn.execute(
            "SELECT plan_paths_json FROM apply_journals WHERE journal_id=?", (journal["journal_id"],)
        ).fetchone()["plan_paths_json"]
    recorded = json.loads(raw)[0]
    assert recorded["scheme"] == "triple"
    assert recorded["part1_review_task_id"] == r1.task_id and recorded["review_task_id"] == r3.task_id


def test_reask_in_first_batch_keeps_the_lane(world: World) -> None:
    """4.8「补答」：第 1 批答漏了一条，也是续同一个会话补答，不是直接作废换模型。"""
    w = world
    w.enable_triple()
    w.script = Script(adv_skip_once={"57"})  # 第 57 条在第 1 批
    r = w.submit(1)
    adv = [(wid, turn) for lane, wid, turn in r.spawned if lane == "adversary"]
    assert len({wid for wid, _turn in adv}) == 1, adv  # 没有换模型
    assert (1, 1) in w.lane_turns(r, "adversary")  # 第 1 批有过一次补答
    assert r.row["status"] == "converged", r.row["reason"]


def test_forward_reask_keeps_the_lane(world: World) -> None:
    """4.8：正向的 P1 缺「怎么发生」就让它补，补上了这一路照样有效。"""
    w = world
    w.enable_triple()
    w.script = Script(
        first_turn_findings={"forward1": [p1_finding(S_BAD, trigger=False)]},
        findings={"forward1": [p1_finding(S_BAD)]},
    )
    r = w.submit(1)
    f1 = [(wid, turn) for lane, wid, turn in r.spawned if lane == "forward1"]
    assert len({wid for wid, _turn in f1}) == 1, f1  # 没有换模型
    assert [turn for _wid, turn in f1] == [1, 2]  # 补答了一次
    assert w.one(r, kind="P1")["source"] == "forward1"


# ---------------------------------------------------------------------------
# 场景 3：三路跑到一半关掉标记
# ---------------------------------------------------------------------------


def test_s3_flag_closed_in_the_middle_of_a_round(world: World) -> None:
    """这一轮按开跑时的办法收尾，下一轮走旧办法；再打开，之前的新计划回到三路。"""
    w = world
    w.enable_triple()
    closed: list[str] = []

    def close_flag(cur: Current) -> None:
        if not closed:
            assert w.gate("set-scheme", scheme="legacy") == 0
            closed.append(cur.lane)

    # 关掉以后还有一路超时：照样按三路的办法换模型补上。
    w.script = Script(on_lane_reply=close_flag, fail={"minimax_acc01": "timeout"})
    r1 = w.submit(1)
    assert closed and w.scheme() == "legacy"
    assert r1.row["scheme"] == "triple" and r1.row["status"] == "converged", r1.row["reason"]
    assert "triple_review" in r1.summary and "dual_review" not in r1.summary
    assert len([1 for lane, _wid, _turn in r1.spawned if lane == "adversary"]) >= 2
    assert w.part_state(1) == prv.PART_STATE_PASSED  # 三路审过的记录照样有效

    # 下一轮走旧办法：两路，不做程序检查。
    w.script = Script()
    r2 = w.submit(1)
    assert r2.row["scheme"] != "triple" and r2.row["status"] == "converged"
    assert "dual_review" in r2.summary and "triple_review" not in r2.summary
    assert {lane for lane, _wid, _turn in r2.spawned} == {""}

    # 关着期间才第一次送审的另一份计划。
    w.write_plan(plan_text(), rel="wip/b/plan.md")
    rb1 = w.submit(1, rel="wip/b/plan.md")
    assert rb1.row["scheme"] != "triple" and "dual_review" in rb1.summary

    # 再次打开：之前的新计划回到三路，关着期间第一次送审的那份照旧办法。
    assert w.gate("set-scheme", scheme="triple") == 0
    r3 = w.submit(1)
    assert r3.row["scheme"] == "triple" and "triple_review" in r3.summary
    rb2 = w.submit(1, rel="wip/b/plan.md")
    assert rb2.row["scheme"] != "triple" and "dual_review" in rb2.summary


# ---------------------------------------------------------------------------
# 场景 9：审第 1 部分的异议等使用者定
# ---------------------------------------------------------------------------


def test_s9_part1_objection_waiting_for_user(world: World) -> None:
    """等使用者期间：这一轮的状态和轮次都不变，新的送审照常收、照常算一轮，第 2 部分不收，
    合入照拦；使用者定了以后，等待期间那一轮里记下的同一处一并标成已定，最新一轮重算。"""
    w = world
    w.enable_triple(with_checkers=True)
    tid, sha = w.write_task()
    w.script = Script(adv_violations={"57": S_BAD})
    r1 = w.submit(1)
    assert (r1.row["status"], r1.row["round_no"]) == ("not_converged", 1)
    v1 = w.one(r1, kind=pl.KIND_VIOLATION)

    # 真实命令：提异议、复核后交使用者定。
    w.script = Script(adv_violations={"57": S_BAD}, recheck_verdict=pl.RECHECK_AGREE)
    rc, out_txt, err_txt = w.cmd_object(v1["id"])
    assert rc == 0, (out_txt, err_txt)
    obj1 = w.latest_objection(v1["id"])
    oid = int(obj1["id"])
    assert obj1["status"] == prv.OBJECTION_STATUS_TO_USER
    row = w.reload(r1)
    assert (row["status"], row["round_no"], row["counts_round"]) == ("not_converged", 1, 1)
    judgment = ptr.judge_review(w.svc, r1.review_id)
    assert not judgment.passed and tuple(judgment.codes) == (pl.BLOCK_CODE_OBJECTION,)
    assert w.part_state(1) == prv.PART_STATE_NOT_PASSED

    # 第 2 部分按第 1 部分这一轮的状态判：没通过就不收，不派模型。
    rp2 = w.submit(2)
    assert rp2.row["status"] == "part1_not_passed" and rp2.spawned == []
    # 合入照拦，和有没有人在等使用者定无关。
    assert w.apply(tid, sha) == "part1_not_converged"

    # 新的送审照常收、照常算一轮（内容没改，反方又报了同一处）。
    r2 = w.submit(1)
    assert {lane for lane, _wid, _turn in r2.spawned} == set(prv.REVIEW_LANES)
    assert (r2.row["status"], r2.row["round_no"]) == ("not_converged", 2)
    assert pl.BLOCK_REASON_OBJECTION in r2.row["reason"]
    v2 = w.one(r2, kind=pl.KIND_VIOLATION)
    assert w.reload(r1)["round_no"] == 1  # 以前那一轮的轮次不动

    # 真实命令：使用者判「作者对」。
    ans = "这一条我看了，作者说的有道理，判作者对。"
    w.say_user(ans, ts=float(obj1["asked_at"]) + 10.0)
    w.script = Script(decide_reply='DECIDE_CHECK {"own":"是","side":"author","reason":"判作者对"}')
    ran = len(w.spawned)
    rc, out_txt, err_txt = w.cmd_decide(v1["id"], ans, as_json=True)
    assert rc == 0, (out_txt, err_txt)
    rejudge = json.loads(out_txt)["rejudge"]
    out = rejudge["result"]
    # 表后第 2 条：等待期间又送审的那一轮里记下的同一处，一并标成已定。
    assert w.finding(v1["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert w.finding(v2["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert w.objection(oid)["status"] == prv.OBJECTION_STATUS_SETTLED
    # 表后第 1 条：重算的是最新那一轮；以前那一轮不改。不重跑三路，不加轮次。
    assert rejudge["called"] is True and out["rejudged"] is True and out["passed"] is True and out["review_id"] == r2.review_id
    assert len(w.spawned) == ran
    assert w.reload(r1)["status"] == "not_converged"
    row2 = w.reload(r2)
    assert (row2["status"], row2["converged"], row2["round_no"]) == ("converged", 1, 2)
    assert w.part_state(1) == prv.PART_STATE_PASSED
    # 未处理清单里不再有这一处。
    got = w.svc.get_result(r2.task_id, 1)
    assert not got.get("open_findings")


def test_s9_no_rejudge_when_file_changed_conclusion_applies_next_round(world: World) -> None:
    """文件在那一轮之后改过：不重算，结论在下一轮生效。"""
    w = world
    w.enable_triple(with_checkers=True)
    w.script = Script(adv_violations={"57": S_BAD}, recheck_verdict=pl.RECHECK_AGREE)
    r1 = w.submit(1)
    v1 = w.one(r1, kind=pl.KIND_VIOLATION)
    rc, out_txt, err_txt = w.cmd_object(v1["id"])
    assert rc == 0, (out_txt, err_txt)
    obj1 = w.latest_objection(v1["id"])
    # 等使用者期间，作者改了别的一句（有异议的那一句没动）。
    w.write_plan(plan_text(purpose=(S_BAD, S_THIRD_CHANGED)))
    assert w.part_state(1) == prv.PART_STATE_CHANGED

    ans = "这一条我判作者对，别处改的照下轮审。"
    w.say_user(ans, ts=float(obj1["asked_at"]) + 10.0)
    w.script = Script(
        adv_violations={"57": S_BAD},
        decide_reply='DECIDE_CHECK {"own":"是","side":"author","reason":"判作者对"}',
    )
    rc, out_txt, err_txt = w.cmd_decide(v1["id"], ans, as_json=True)
    assert rc == 0, (out_txt, err_txt)
    out = json.loads(out_txt)["rejudge"]
    assert out["called"] is False and "改过" in out["why"]
    assert w.reload(r1)["status"] == "not_converged"

    # 下一轮：反方又报了同一处，已定的不再重判、不计入 → 通过。
    r2 = w.submit(1)
    assert r2.row["status"] == "converged", r2.row["reason"]
    assert w.one(r2, kind=pl.KIND_VIOLATION)["status"] == ps.FINDING_STATUS_SETTLED


# ---------------------------------------------------------------------------
# 场景 10：提一条异议不能绕过轮次上限
# ---------------------------------------------------------------------------


def test_s10_objection_cannot_bypass_round_cap(world: World) -> None:
    w = world
    w.enable_triple(with_checkers=True)
    w.script = Script(adv_violations={"57": S_BAD}, recheck_verdict=pl.RECHECK_AGREE)
    r1 = w.submit(1)
    assert (r1.row["status"], r1.row["round_no"]) == ("not_converged", 1)
    v1 = w.one(r1, kind=pl.KIND_VIOLATION)

    # 真实命令：作者提异议，这一轮的状态和轮次都不变，轮次照计 1 轮。
    rc, out_txt, err_txt = w.cmd_object(v1["id"])
    assert rc == 0, (out_txt, err_txt)
    obj1 = w.latest_objection(v1["id"])
    assert obj1["status"] == prv.OBJECTION_STATUS_TO_USER
    row = w.reload(r1)
    assert (row["status"], row["round_no"], row["counts_round"]) == ("not_converged", 1, 1)

    # 计数不会因为提了异议退回去：接着是第 2 轮、第 3 轮，第 3 轮到上限。
    r2 = w.submit(1)
    assert (r2.row["status"], r2.row["round_no"]) == ("not_converged", 2)
    r3 = w.submit(1)
    assert (r3.row["status"], r3.row["round_no"]) == ("needs_user", 3)
    assert any(n["kind"] == uq.NOTICE_KIND_ROUND_CAP for n in w.db.list_plan_notices())

    # 真实命令：使用者判「审核对」——这一轮本来就是没通过，什么都不用改（只刷新理由）。
    ans = "这一处审核判得对，按审核意见改掉。"
    w.say_user(ans, ts=float(obj1["asked_at"]) + 10.0)
    w.script = Script(
        adv_violations={"57": S_BAD},
        decide_reply='DECIDE_CHECK {"own":"是","side":"reviewer","reason":"判审核对"}',
    )
    rc, out_txt, err_txt = w.cmd_decide(v1["id"], ans, as_json=True)
    assert rc == 0, (out_txt, err_txt)
    dec = json.loads(out_txt)
    assert dec["rejudge"]["called"] is True and dec["rejudge"]["result"]["passed"] is False
    row3 = w.reload(r3)
    assert (row3["status"], row3["converged"], row3["round_no"]) == ("needs_user", 0, 3)
    assert w.finding(v1["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert w.part_state(1) == prv.PART_STATE_NOT_PASSED

    # 上限照常起作用：再送审不收，不派模型。
    r4 = w.submit(1)
    assert r4.spawned == [] and r4.row["status"] == "needs_user"
    assert "轮次已到上限" in r4.row["reason"]

    # 真实命令：到了上限再对新报的同一处提异议，被驳回过直接拒绝，也换不来新的一轮。
    v3 = w.one(r3, kind=pl.KIND_VIOLATION)
    rc_again, out_again, _ = w.cmd_object(v3["id"])
    assert rc_again == 1 and "驳回过" in out_again
    r5 = w.submit(1)
    assert r5.spawned == [] and r5.row["status"] == "needs_user"
    assert w.reload(r3)["round_no"] == 3


# ---------------------------------------------------------------------------
# 场景 12：核对池空着时启用照样通过（不用 T13 命令的部分）
# ---------------------------------------------------------------------------


def test_s12_enable_passes_with_empty_checker_pool(world: World) -> None:
    w = world
    # 还没考过：开不了，标记不动。
    assert w.gate("enable", scheme="triple") != 0
    assert w.gate("set-scheme", scheme="triple") != 0
    assert w.scheme() == "legacy"

    w.seed_exams()
    settings = w.svc.plan_review_settings()
    with w.db.readonly() as conn:
        assert px.checker_pool(conn, settings) == []  # 核对题谁都没考
        assert px.pick_checker(conn, settings) is None
    assert w.gate("enable", scheme="triple") == 0
    assert w.scheme() == "triple"

    # 三路排得出来就行：照常审、照常通过。
    r = w.submit(1)
    assert r.row["scheme"] == "triple" and r.row["status"] == "converged", r.row["reason"]
    assert {lane for lane, _wid, _turn in r.spawned} == set(prv.REVIEW_LANES)


# ---------------------------------------------------------------------------
# 场景 5：从头到尾没有新增锁
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[1]
BASE_COMMIT = "62f3bff"
# 锁、租约、独占占用式的名字。按整词比：标识符先按下划线和大小写拆成单词。
LOCK_WORDS = frozenset({"flock", "lock", "mutex", "lease", "owner", "holder", "acquire", "expires"})
# 逐条看过、确认不是锁的命中行（文件，整行）。只有这一行：T1 查文件名用的扩展名清单，
# 里面的 lock 是 `.lock` 这种文件扩展名（比如依赖锁定文件的名字），是字符串里的一个词，不是加锁。
# 这一行以外再出现命中，照样报错。
KNOWN_NOT_A_LOCK = frozenset(
    {
        (
            "src/agent_broker/plan_text.py",
            '"py|pyi|pyc|ipynb|md|markdown|rst|yaml|yml|json|jsonl|toml|ini|cfg|conf|env|lock|"',
        ),
    }
)


def _git_text(*args: str) -> str | None:
    """在本仓里跑一条只读的 git 命令；不是 git 仓、没有那个提交时返回 None。"""
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True, timeout=120
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def identifier_words(line: str) -> set[str]:
    """一行里所有标识符拆出来的单词（小写）：`lease_until` → lease、until；`RLock` → r、lock。"""
    words: set[str] = set()
    for ident in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", line):
        for piece in ident.split("_"):
            for word in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", piece):
                words.add(word.lower())
    return words


def added_src_lines() -> list[tuple[str, str]] | None:
    """`62f3bff` 到现在的工作区，`src/` 下新增的行：（文件，这一行）。取不到返回 None。"""
    if _git_text("cat-file", "-e", BASE_COMMIT + "^{commit}") is None:
        return None
    diff = _git_text("diff", "--unified=0", "--no-color", BASE_COMMIT, "--", "src")
    if diff is None:
        return None
    out: list[tuple[str, str]] = []
    current = ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else ""
        elif line.startswith("+"):
            out.append((current, line[1:]))
    return out


def test_identifier_words_split_by_underscore_and_case() -> None:
    assert "lease" in identifier_words("lease_until = now + 30")
    assert "lock" in identifier_words("with threading.RLock():") and "lock" in identifier_words("FileLock(path)")
    assert "flock" in identifier_words("fcntl.flock(fd, fcntl.LOCK_EX)")
    assert not identifier_words("release(placeholder); unlocked = locks_held()") & LOCK_WORDS


def test_s5_no_new_lock_in_added_lines() -> None:
    lines = added_src_lines()
    if lines is None:
        pytest.skip(f"这里不是带 {BASE_COMMIT} 的 git 仓，量不了新增行")
    assert len(lines) > 1000  # 真的量到了新增行
    hits = [
        f"{path}: {text.strip()}  ← {sorted(identifier_words(text) & LOCK_WORDS)}"
        for path, text in lines
        if identifier_words(text) & LOCK_WORDS and (path, text.strip()) not in KNOWN_NOT_A_LOCK
    ]
    assert hits == [], "新增行里出现了锁、租约、独占占用式的名字：\n" + "\n".join(hits)


# ---------------------------------------------------------------------------
# 场景 6：两个考试进程同时考同一个模型（真的起两个进程，模型是假的）
# ---------------------------------------------------------------------------

_EXAM_PROCESS = r'''
import json
import sys
import time
from pathlib import Path

import test_plan_exam as t

tmp, me, other = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
env = t.Env(tmp)
key = t.K("adversary")


def wait_for(name, seconds=60.0):
    end = time.time() + seconds
    while not (tmp / name).exists() and time.time() < end:
        time.sleep(0.01)


def first_paper(_request):
    # 假模型里的对齐点：两个进程都拿到第一份题以后才交卷，保证撞上同一份题。
    (tmp / ("asked." + me)).write_text("1", encoding="utf-8")
    wait_for("asked." + other)
    return t.adv_reply({152: t.BAD_SENTENCE})


def slow(reply):
    def _answer(_request):
        time.sleep(0.3)
        return reply
    return _answer


ask = t.FakeAsker({
    ("adv-1-bad", 1): first_paper,
    ("adv-2-ok", 1): slow(t.adv_reply()),
    ("adv-1-bad", 2): slow(t.adv_reply({152: t.BAD_SENTENCE})),
    ("adv-2-ok", 2): slow(t.adv_reply()),
})
started = time.time()
report = env.run(key, ask)
seconds = time.time() - started
(tmp / ("done." + me)).write_text("1", encoding="utf-8")
# 考试到上一行就结束了。下面只是为了回报：等另一个进程也结束，再从库里读一次合格与否。
wait_for("done." + other)
verdict = env.verdict(key)
print(json.dumps({
    "me": me, "asked": ask.asked, "written": report.written, "stopped": report.stopped,
    "advanced": report.advanced, "seconds": seconds,
    "passed": verdict.passed, "reason": verdict.reason,
}, ensure_ascii=False))
'''


def test_s6_two_exam_processes_on_the_same_model(tmp_path: Path) -> None:
    """撞上同一份题后只剩一个往下考，成绩不重复，合格与否相同，谁都不用等谁。"""
    env = _t16.Env(tmp_path)  # 先把题库和库建好，两个进程打开的是同一份
    key = _t16.K("adversary")
    script = tmp_path / "exam_process.py"
    script.write_text(_EXAM_PROCESS, encoding="utf-8")
    child_env = dict(os.environ)
    child_env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT / "src"), str(REPO_ROOT / "tests")])
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
    procs = [
        subprocess.Popen(
            [sys.executable, "-B", str(script), str(tmp_path), me, other],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=child_env,
        )
        for me, other in (("a", "b"), ("b", "a"))
    ]
    reports = []
    for proc in procs:
        out, err = proc.communicate(timeout=180)
        assert proc.returncode == 0, err[-2000:]
        reports.append(json.loads(out.strip().splitlines()[-1]))

    # 两个进程都开考了第一份题；写成绩时只有一个写得进去。
    assert all(r["asked"][0] == "adv-1-bad#1" for r in reports)
    went_on = [r for r in reports if r["advanced"]]
    stopped = [r for r in reports if not r["advanced"]]
    assert len(went_on) == 1 and len(stopped) == 1, reports
    winner, loser = went_on[0], stopped[0]
    # 只剩一个往下考；撞上的那个不再开下一份题。
    assert winner["asked"] == ["adv-1-bad#1", "adv-2-ok#1", "adv-1-bad#2", "adv-2-ok#2"]
    assert winner["stopped"] == "" and len(winner["written"]) == 4
    assert loser["asked"] == ["adv-1-bad#1"] and loser["written"] == []
    assert "别的进程写过" in loser["stopped"]
    # 成绩不重复：每份题每一遍只有一行。
    rows = env.rows(key)
    assert sorted((r["question_no"], r["repeat_no"]) for r in rows) == [
        ("adv-1-bad", 1), ("adv-1-bad", 2), ("adv-2-ok", 1), ("adv-2-ok", 2),
    ]
    # 谁都不用等谁：撞上的那个马上就结束了，不等另一个把剩下三份题考完（每份至少 0.3 秒）。
    assert loser["seconds"] < winner["seconds"] - 0.5, reports
    # 合格与否相同：两边从库里读出来的是同一个结论。
    assert (winner["passed"], winner["reason"]) == (loser["passed"], loser["reason"])
    assert winner["passed"] is True
    assert env.verdict(key).passed is True


# ---------------------------------------------------------------------------
# 场景 2：第六节并存表每一格（排除「规则库已编号、mcp 还是旧代码」那一行）
# ---------------------------------------------------------------------------


def _gate_status(w: World) -> dict[str, Any]:
    """只读查 `plan-gate status` 的 JSON 输出。"""
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli._cmd_plan_gate(argparse.Namespace(action="status", state_dir=str(w.state_dir)))
    assert rc == 0
    return json.loads(buf.getvalue())


def _review_status(w: World, plan: str | None = None) -> dict[str, Any]:
    """只读查 `plan-review status` 的 JSON 输出。"""
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli._cmd_plan_review(
            argparse.Namespace(action="status", plan=plan, as_json=True, state_dir=str(w.state_dir))
        )
    assert rc == 0
    return json.loads(buf.getvalue())


def _plan_scheme(w: World, rel: str = REL) -> str:
    with w.db.readonly() as conn:
        return str(prv.scheme_for_plan(conn, w.root, rel))


def _record_periodic_spawns(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """把定期考试起进程的函数换成记录函数，绝不真起考试进程。"""
    started: list[dict[str, Any]] = []

    def _fake_spawn(cmd: list[str], *, env: dict[str, str], log_path: Path) -> None:
        started.append({"cmd": list(cmd), "env": dict(env), "log_path": Path(log_path)})

    monkeypatch.setattr(pex, "_spawn", _fake_spawn)
    return started


def _commit_code_repo(w: World, msg: str = "applied") -> None:
    """合入后把临时代码仓提交干净，方便同一场景里继续建新的写任务。"""
    _git(w.code_repo, "add", "-A")
    _git(w.code_repo, "commit", "-q", "-m", msg)


def _run_ordinary(w: World, role: str, prompt: str) -> dict[str, Any]:
    """派一个普通任务（explore / implement / test）并跑完一轮。"""
    created = w.svc.create_task(role=role, prompt=prompt, workdir=str(w.code_repo))
    assert "plan_precheck" not in created
    res = w.svc.run_turn(created["task_id"], 1)
    assert res["status"] == "completed", res
    return res


def _run_code_review(w: World, source_tid: str) -> dict[str, Any]:
    """给已完成写任务派代码评审，确认走两路而不是三路。"""
    spawned_at = len(w.spawned)
    created = w.svc.create_task(
        role="code_review",
        prompt="请做代码评审。",
        workdir=str(w.code_repo),
        source_task_id=source_tid,
    )
    res = w.svc.run_turn(created["task_id"], 1)
    assert res["status"] == "completed", res
    summary = res.get("summary") or {}
    assert "dual_review" in summary and "triple_review" not in summary
    kids = w.spawned[spawned_at:]
    assert len(kids) == 2 and {lane for lane, _wid, _turn in kids} == {""}
    return res


def _assert_rule_numbering_and_pasting(
    w: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag: str
) -> None:
    """并存表「规则编号」和「规则库已编号、mcp 是新代码时，hook 提醒和任务开场贴什么」两格。"""
    # 1. 规则编号已生效、不退：规则仓按编号读出 7 条规则，编号不因开关改变。
    book = rb.load_rule_book(w.rules_repo)
    assert sorted(book.rules) == sorted(RULES)

    # 2. 造一个带编号规则和编号引用字典的临时仓，验 hook 提醒与任务开场贴正文。
    repo = tmp_path / f"numbered_hook_{tag}"
    rules_dir = repo / "rules"
    rules_dir.mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / "AGENTS.md").write_text(
        '# Repo\n\n<!-- rule-dict:index:start src="rules/rule_dictionary.md" -->\n'
        '<!-- rule-dict:index:end -->\n',
        encoding="utf-8",
    )
    long_body = "这一条规则特别长用来测试超出上限时进合并行而后面短条目照贴。" * 14
    (rules_dir / "01_rules.md").write_text(
        f"- 第 57 条：{RULES[57]}\n"
        f"- 第 60 条：{long_body}\n"
        f"- 第 68 条：{RULES[68]}\n",
        encoding="utf-8",
    )
    cfg = {
        "version": 1,
        "fresh_calls": 50,
        "notes": {"block": "先核对再重试。", "stop": "交活自查。", "danger": "红线拒绝。"},
        "edit_code": {
            "code_exts": [".py"],
            "code_names": ["Makefile"],
            "config_exts": [".yaml"],
            "draft_dirs": ["wip"],
        },
        "wrappers": {},
        "command_triggers": [],
        "deny": [],
    }
    (rules_dir / "rule_dictionary.md").write_text(
        "# 规则字典\n\n"
        "<!-- rule-dict:index:start -->\n- 改代码 `edit_code`：第 57、60、68 条\n<!-- rule-dict:index:end -->\n\n"
        '<!-- rule-dict:entry id="edit_code" triggers="edit_code" roles="implement,test" block_first="true" attach_tldr="false" -->\n'
        "### 改代码\n`rules/01_rules.md`：第 57、60、68 条\n"
        "<!-- rule-dict:entry:end -->\n\n"
        "<!-- rule-dict:config:start -->\n```json\n"
        + json.dumps(cfg, ensure_ascii=False)
        + "\n```\n<!-- rule-dict:config:end -->\n",
        encoding="utf-8",
    )

    # hook 提醒：放得下时三条正文全贴，没有合并行。
    cache_dir = tmp_path / f"hook_cache_{tag}"
    cache_dir.mkdir()
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "enforce")
    payload = json.dumps(
        {
            "toolCall": {"id": "tc-1", "name": "edit_file", "args": {"Path": str(repo / "src/a.py")}},
            "conversationId": f"conv-{tag}",
            "cwd": str(repo),
        }
    )
    out = json.loads(ph.handle_hook("agy-pre-tool", payload, cache_dir=str(cache_dir)))
    assert out["decision"] == "deny"
    reason = out["reason"]
    for rid in (57, 60, 68):
        assert f"- 第 {rid} 条：" in reason
    assert rdm._MERGED_LINE_PREFIX not in reason

    # 任务开场：三条正文全贴。
    found = rules_mod.discover_repo_rules(repo, repo, role="implement")
    preamble = rules_mod.build_rules_preamble(found, driver="claude")
    for rid in (57, 60, 68):
        assert f"- 第 {rid} 条：" in preamble
    assert rdm._MERGED_LINE_PREFIX not in preamble

    # 超出上限：第 60 条太大放不下进合并行，后面较短的第 68 条照贴，合并行写明文件名和第 60 条。
    small = rdm.expand_rule_ids(
        "`rules/01_rules.md`：第 57、60、68 条",
        rules_dir,
        budget=420,
        exclude_files=("rule_dictionary.md",),
    )
    assert f"- 第 57 条：{RULES[57]}" in small
    assert f"- 第 68 条：{RULES[68]}" in small
    assert "- 第 60 条：" not in small
    assert f"{rdm._MERGED_LINE_PREFIX}01_rules.md 第 60 条" in small
    assert len(small.encode("utf-8")) <= 420


def test_s2_col_master_gate_disabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """开关状态「总开关关」（即便 scheme 曾记成 triple）：送审两路、合入不拦、定期考试不跑、
    状态查询显示关闭、旧 MCP 固定行照旧、规则编号与贴正文不受影响。"""
    started = _record_periodic_spawns(monkeypatch)
    w = World(tmp_path / "w", monkeypatch)
    w.enable_triple()
    assert w.gate("disable") == 0
    # 启用前 seed_exams 留下的到期表行先清掉，验关掉总开关后不会再建行也不会起考试。
    with w.db.immediate() as conn:
        conn.execute("DELETE FROM plan_exam_due")

    st = _gate_status(w)
    assert st["enabled"] is False and st["scheme"] == "triple"
    assert _plan_scheme(w) == "legacy"
    assert _review_status(w, plan=str(w.plan))["reviews"] == []

    # 送审第 1 部分（含文件名）：不做程序检查，走两路。
    w.write_plan(plan_text(purpose=(S_FILENAME, S_THIRD)))
    r1 = w.submit(1)
    assert r1.row["scheme"] != "triple" and r1.row["status"] == "converged"
    assert "dual_review" in r1.summary and "triple_review" not in r1.summary

    # 送审第 2 部分（另起一份未审第 1 部分的计划）：不查第 1 部分，直接两路通过。
    w.write_plan(plan_text(), rel="wip/p2_only.md")
    r2 = w.submit(2, rel="wip/p2_only.md")
    assert r2.row["status"] == "converged" and "dual_review" in r2.summary

    # 旧 MCP 会话固定行：照旧两路，不做程序检查。
    rf = w.submit(1, fixed_lines=True)
    assert rf.row["status"] == "converged" and "dual_review" in rf.summary

    # 合入代码：总开关关着，不传计划路径也放行。
    tid, sha = w.write_task("print('disabled')\n")
    assert w.apply(tid, sha, rel=None) == "applied"
    _commit_code_repo(w)

    # 派实现、测试任务：不拦；代码评审：两路。
    _run_ordinary(w, "implement", "实现一个小改动")
    _run_ordinary(w, "test", "补一个测试")
    tid_cr, _ = w.write_task("print('cr')\n")
    _run_code_review(w, tid_cr)

    # 定期考试：总开关关着不跑，也不建到期表行。
    assert started == []
    with w.db.readonly() as conn:
        assert conn.execute("SELECT COUNT(*) FROM plan_exam_due").fetchone()[0] == 0

    _assert_rule_numbering_and_pasting(w, tmp_path, monkeypatch, "disabled")


def test_s2_col_flag_off_legacy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """并存表第 1 列「标记关着」（总开关开着、方案是 legacy）：逐格验证。"""
    started = _record_periodic_spawns(monkeypatch)
    w = World(tmp_path / "w", monkeypatch)

    st = _gate_status(w)
    assert st["enabled"] is True and st["scheme"] == "legacy"
    assert _plan_scheme(w) == "legacy"
    assert _review_status(w, plan=str(w.plan))["reviews"] == []

    # 送审第 1 部分（含文件名）：两路，不做程序检查。
    w.write_plan(plan_text(purpose=(S_FILENAME, S_THIRD)))
    r1 = w.submit(1)
    assert r1.row["scheme"] != "triple" and r1.row["status"] == "converged"
    assert "dual_review" in r1.summary and "triple_review" not in r1.summary

    # 送审第 2 部分（新文件，第 1 部分完全没审过）：不查第 1 部分，直接两路通过。
    w.write_plan(plan_text(), rel="wip/p2_only.md")
    r2 = w.submit(2, rel="wip/p2_only.md")
    assert r2.row["status"] == "converged" and "dual_review" in r2.summary

    # 合入代码：只查第 2 部分（只审过第 2 部分的放行，没审第 2 部分的拦下）。
    tid_block, sha_block = w.write_task("print('block')\n")
    assert w.apply(tid_block, sha_block, rel=REL) != "applied"
    tid_ok, sha_ok = w.write_task("print('legacy_ok')\n")
    assert w.apply(tid_ok, sha_ok, rel="wip/p2_only.md") == "applied"
    _commit_code_repo(w)

    # 旧 MCP 会话固定行：照旧两路，不做程序检查。
    rf = w.submit(1, fixed_lines=True)
    assert rf.row["status"] == "converged" and "dual_review" in rf.summary

    # 派实现、测试任务：不拦；代码评审：两路。
    _run_ordinary(w, "implement", "实现改动")
    _run_ordinary(w, "test", "补测试")
    tid_cr, _ = w.write_task("print('cr_legacy')\n")
    _run_code_review(w, tid_cr)

    # 定期考试：标记关着不跑。
    assert started == []
    with w.db.readonly() as conn:
        assert conn.execute("SELECT COUNT(*) FROM plan_exam_due").fetchone()[0] == 0

    _assert_rule_numbering_and_pasting(w, tmp_path, monkeypatch, "legacy")


def test_s2_col_flag_on_legacy_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """并存表第 2 列「标记开着，启用前已送审的计划」：逐格验证。"""
    started = _record_periodic_spawns(monkeypatch)
    w = World(tmp_path / "w", monkeypatch)

    # 启用前先送审过一次第 1 部分，让这份计划定性为旧计划。
    r0 = w.submit(1)
    assert r0.row["status"] == "converged" and "dual_review" in r0.summary
    assert started == []

    w.enable_triple()
    st = _gate_status(w)
    assert st["enabled"] is True and st["scheme"] == "triple"
    assert _plan_scheme(w, REL) == "legacy"
    assert _review_status(w, plan=str(w.plan))["reviews"] == []

    # 送审第 1 部分（改出文件名）：旧计划仍走两路，不做程序检查。
    w.write_plan(plan_text(purpose=(S_FILENAME, S_THIRD)))
    r1 = w.submit(1)
    assert r1.row["scheme"] != "triple" and r1.row["status"] == "converged"
    assert "dual_review" in r1.summary and "triple_review" not in r1.summary

    # 送审第 2 部分（改了第 1 部分，未走新审核）：旧计划不查第 1 部分，直接两路通过。
    w.write_plan(plan_text(purpose=(S_FILENAME, S_THIRD_CHANGED)))
    r2 = w.submit(2)
    assert r2.row["scheme"] != "triple" and r2.row["status"] == "converged"
    assert "dual_review" in r2.summary

    # 合入代码：只查第 2 部分（第 1 部分没过三路，但第 2 部分旧办法过了就放行）。
    tid, sha = w.write_task("print('old_plan_ok')\n")
    assert w.apply(tid, sha, rel=REL) == "applied"
    _commit_code_repo(w)

    # 旧 MCP 会话固定行：对旧计划照旧两路，不做程序检查。
    rf = w.submit(1, fixed_lines=True)
    assert rf.row["scheme"] != "triple" and rf.row["status"] == "converged"
    assert "dual_review" in rf.summary

    # 派实现、测试任务：不拦；代码评审：两路。
    _run_ordinary(w, "implement", "实现旧计划改动")
    _run_ordinary(w, "test", "补旧计划测试")
    tid_cr, _ = w.write_task("print('cr_old_plan')\n")
    _run_code_review(w, tid_cr)

    # 定期考试：标记开着照常跑（已被记录函数截住，不真起进程）。
    assert len(started) > 0
    assert all("plan-exam" in s["cmd"] and "--periodic" in s["cmd"] for s in started)

    _assert_rule_numbering_and_pasting(w, tmp_path, monkeypatch, "on_old_plan")


def test_s2_col_flag_on_new_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """并存表第 3 列「标记开着，新计划」：逐格验证。"""
    started = _record_periodic_spawns(monkeypatch)
    w = World(tmp_path / "w", monkeypatch)
    w.enable_triple()

    st = _gate_status(w)
    assert st["enabled"] is True and st["scheme"] == "triple"
    assert _plan_scheme(w, REL) == "triple"

    # 送审第 2 部分：第 1 部分没通过不收，不派模型。
    rp2_early = w.submit(2)
    assert rp2_early.row["status"] == "part1_not_passed" and rp2_early.spawned == []

    # 送审第 1 部分（含文件名）：程序先查，退回，不派模型。
    w.write_plan(plan_text(purpose=(S_FILENAME, S_THIRD)))
    rp1_bad = w.submit(1)
    assert rp1_bad.row["scheme"] == "triple" and rp1_bad.row["status"] == "precheck_rejected"
    assert rp1_bad.spawned == []

    # 合入代码：第 1 部分没通过就拦（part1_not_converged 或 part1_not_reviewed）。
    tid, sha = w.write_task("print('new_plan')\n")
    assert w.apply(tid, sha, rel=REL) in ("part1_not_reviewed", "part1_not_converged")

    # 改好后送审第 1 部分：走三路并通过。
    w.write_plan(plan_text())
    rp1 = w.submit(1)
    assert rp1.row["scheme"] == "triple" and rp1.row["status"] == "converged", rp1.row["reason"]
    assert "triple_review" in rp1.summary and "dual_review" not in rp1.summary
    assert {lane for lane, _wid, _turn in rp1.spawned} == set(prv.REVIEW_LANES)

    # 状态查询：`plan-review status --plan` 查得到各部分最近一条三路记录（第 1 部分已过，第 2 部分曾被拒）。
    rst = _review_status(w, plan=str(w.plan))
    by_part = {int(r["plan_part"]): r for r in rst["reviews"]}
    assert by_part[1]["review_id"] == rp1.review_id and by_part[1]["status"] == "converged"
    assert by_part[2]["review_id"] == rp2_early.review_id and by_part[2]["status"] == "part1_not_passed"

    # 合入代码：第 1 部分过了、第 2 部分之前只有被拒的 part1_not_passed 记录 → 拦在 review_not_converged。
    assert w.apply(tid, sha, rel=REL) == "review_not_converged"

    # 送审第 2 部分：第 1 部分已过，收并走三路通过；两部分都过后合入放行。
    rp2 = w.submit(2)
    assert rp2.row["scheme"] == "triple" and rp2.row["status"] == "converged", rp2.row["reason"]
    assert "triple_review" in rp2.summary
    assert w.apply(tid, sha, rel=REL) == "applied"
    _commit_code_repo(w)

    # 再验改过第 1 部分时合入拦在 part1_changed_after_review（两部分都查）。
    w.write_plan(plan_text(purpose=(S_BAD, S_THIRD_CHANGED)))
    tid2, sha2 = w.write_task("print('new_plan_2')\n")
    assert w.apply(tid2, sha2, rel=REL) == "part1_changed_after_review"

    # 旧 MCP 会话固定行：对新计划一样识别、一样程序检查、一样拦第 2 部分、一样走三路。
    fixed_rel = "wip/old_mcp_new/plan.md"
    w.write_plan(plan_text(purpose=(S_FILENAME, S_THIRD)), rel=fixed_rel)
    rf_rej = w.submit(1, rel=fixed_rel, fixed_lines=True)
    assert rf_rej.row["scheme"] == "triple" and rf_rej.row["status"] == "precheck_rejected"
    assert rf_rej.spawned == []
    rf_p2 = w.submit(2, rel=fixed_rel, fixed_lines=True)
    assert rf_p2.row["status"] == "part1_not_passed" and rf_p2.spawned == []
    w.write_plan(plan_text(), rel=fixed_rel)
    rf_ok = w.submit(1, rel=fixed_rel, fixed_lines=True)
    assert rf_ok.row["scheme"] == "triple" and rf_ok.row["status"] == "converged", rf_ok.row["reason"]
    assert "triple_review" in rf_ok.summary

    # 从未送过第 2 部分的新计划（第 1 部分已通过）：合入拦在 part2_not_reviewed。
    p1_only_rel = "wip/p1_only/plan.md"
    w.write_plan(plan_text(), rel=p1_only_rel)
    assert w.submit(1, rel=p1_only_rel).row["status"] == "converged"
    assert w.apply(tid2, sha2, rel=p1_only_rel) == "part2_not_reviewed"

    # 派实现、测试任务：不拦；代码评审：两路。
    _run_ordinary(w, "implement", "实现新计划改动")
    _run_ordinary(w, "test", "补新计划测试")
    tid_cr, _ = w.write_task("print('cr_new_plan')\n")
    _run_code_review(w, tid_cr)

    # 定期考试：照常跑（已被记录函数截住）。
    assert len(started) > 0
    assert all("plan-exam" in s["cmd"] and "--periodic" in s["cmd"] for s in started)

    _assert_rule_numbering_and_pasting(w, tmp_path, monkeypatch, "on_new_plan")


def test_s2_col_toggled_off_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """并存表第 4 列「开了又关」：逐格验证。"""
    started = _record_periodic_spawns(monkeypatch)
    w = World(tmp_path / "w", monkeypatch)
    w.enable_triple()

    # 先在开着期间用三路审完一份新计划的两部分。
    rp1 = w.submit(1)
    assert rp1.row["scheme"] == "triple" and rp1.row["status"] == "converged"
    rp2 = w.submit(2)
    assert rp2.row["scheme"] == "triple" and rp2.row["status"] == "converged"
    assert len(started) > 0  # 开着期间定期考试触发过

    # 关掉标记（回到 legacy）。
    assert w.gate("set-scheme", scheme="legacy") == 0
    st = _gate_status(w)
    assert st["enabled"] is True and st["scheme"] == "legacy"
    assert _plan_scheme(w, REL) == "legacy"
    # 状态查询仍能只读看到之前三路审过的记录。
    rst = _review_status(w, plan=str(w.plan))
    assert len(rst["reviews"]) == 2

    # 合入代码：三路审过的记录照样有效，直接放行。
    tid_tri, sha_tri = w.write_task("print('triple_record_still_valid')\n")
    assert w.apply(tid_tri, sha_tri, rel=REL) == "applied"
    journal = w.db.get_latest_apply_journal_for_turn(tid_tri, 1, applied_only=True)
    assert journal is not None
    with w.db.readonly() as conn:
        raw = conn.execute(
            "SELECT plan_paths_json FROM apply_journals WHERE journal_id=?", (journal["journal_id"],)
        ).fetchone()["plan_paths_json"]
    assert json.loads(raw)[0]["scheme"] == "triple"
    _commit_code_repo(w, "applied_triple")

    # 合入代码：只查第 2 部分（另起一份只审第 2 部分的计划，第 1 部分没审过也能合入）。
    w.write_plan(plan_text(), rel="wip/after_off.md")
    r_p2 = w.submit(2, rel="wip/after_off.md")
    assert r_p2.row["scheme"] != "triple" and r_p2.row["status"] == "converged"
    assert "dual_review" in r_p2.summary
    tid_p2, sha_p2 = w.write_task("print('part2_only_after_off')\n")
    assert w.apply(tid_p2, sha_p2, rel="wip/after_off.md") == "applied"
    _commit_code_repo(w, "applied_p2")

    # 送审第 1 部分（含文件名）：两路，不做程序检查。
    w.write_plan(plan_text(purpose=(S_FILENAME, S_THIRD)))
    r_p1 = w.submit(1)
    assert r_p1.row["scheme"] != "triple" and r_p1.row["status"] == "converged"
    assert "dual_review" in r_p1.summary and "triple_review" not in r_p1.summary

    # 旧 MCP 会话固定行：照旧两路，不做程序检查。
    rf = w.submit(1, fixed_lines=True)
    assert rf.row["scheme"] != "triple" and rf.row["status"] == "converged"
    assert "dual_review" in rf.summary

    # 派实现、测试任务：不拦；代码评审：两路。
    _run_ordinary(w, "implement", "关掉后实现改动")
    _run_ordinary(w, "test", "关掉后补测试")
    tid_cr, _ = w.write_task("print('cr_after_off')\n")
    _run_code_review(w, tid_cr)

    # 定期考试：把到期表清回立即到期且没开考过，再跑普通任务 → 关掉后不跑。
    started.clear()
    with w.db.immediate() as conn:
        conn.execute("UPDATE plan_exam_due SET next_due_at=0, last_started_at=NULL")
    _run_ordinary(w, "explore", "关掉后跑普通任务检查定期考试")
    assert started == []

    _assert_rule_numbering_and_pasting(w, tmp_path, monkeypatch, "toggled_off")


def test_s2_single_model_across_coexistence_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """并存表「只剩一个模型」一行覆盖全部四列和总开关关：旧办法降为一路能通过，
    新计划停下告诉使用者（lanes_incomplete）、不算通过。"""
    _record_periodic_spawns(monkeypatch)
    w = World(tmp_path / "single", monkeypatch, review_workers=["opus_acc01"])

    # 1. 标记关着（legacy）：降为一路，能通过。
    r_off = w.submit(1)
    assert r_off.row["status"] == "converged" and r_off.row["converged"] == 1
    assert r_off.row["single_lane_reason"] == prv.SINGLE_LANE_POOL_DEGRADED

    # 2. 总开关关：同样降为一路，能通过。
    assert w.gate("disable") == 0
    r_dis = w.submit(1)
    assert r_dis.row["status"] == "converged" and r_dis.row["converged"] == 1
    assert r_dis.row["single_lane_reason"] == prv.SINGLE_LANE_POOL_DEGRADED

    # 3. 标记开着，启用前已送审的旧计划（REL 在第 1 步送审过）：降为一路，能通过。
    w.enable_triple()
    assert _plan_scheme(w, REL) == "legacy"
    r_old = w.submit(1)
    assert r_old.row["status"] == "converged" and r_old.row["converged"] == 1
    assert r_old.row["single_lane_reason"] == prv.SINGLE_LANE_POOL_DEGRADED

    # 4. 标记开着，新计划：停下告诉使用者，不算通过。
    new_rel = "wip/single_new/plan.md"
    w.write_plan(plan_text(), rel=new_rel)
    assert _plan_scheme(w, new_rel) == "triple"
    r_new = w.submit(1, rel=new_rel)
    assert r_new.row["scheme"] == "triple"
    assert r_new.row["status"] == "lanes_incomplete" and r_new.row["converged"] == 0
    assert w.part_state(1, rel=new_rel) != prv.PART_STATE_PASSED
    notices = w.db.list_plan_notices()
    assert any(n["kind"] == "lanes_incomplete" for n in notices)

    # 5. 开了又关：再送审降为一路，能通过。
    assert w.gate("set-scheme", scheme="legacy") == 0
    r_back = w.submit(1, rel=new_rel)
    assert r_back.row["status"] == "converged" and r_back.row["converged"] == 1
    assert r_back.row["single_lane_reason"] == prv.SINGLE_LANE_POOL_DEGRADED


# ---------------------------------------------------------------------------
# 场景 4：用 62f3bff 的旧代码打开升级过的库（能读、能审、能合入）
# ---------------------------------------------------------------------------

_OLD_62F3BFF_SCRIPT = textwrap.dedent(
    """
    import json
    import os
    from pathlib import Path
    import subprocess
    import sys

    import agent_broker
    from agent_broker.adapters.base import LaunchPlan, ParsedTurnResult
    from agent_broker.db import BrokerDBError, query_latest_plan_review_for_plan
    from agent_broker.git_ops import capture_immutable_artifact, create_worktree
    from agent_broker.models import AttemptStatus, ErrorCode
    from agent_broker.plan_review import is_plan_review_converged
    from agent_broker.proc import compute_cred_fingerprint
    from agent_broker.runner import BrokerService

    args = json.loads(sys.argv[1])
    expected_src = Path(args["expected_src"]).resolve()
    loaded = Path(agent_broker.__file__).resolve()
    assert loaded.is_relative_to(expected_src), f"loaded {loaded} not under {expected_src}"
    assert not (expected_src / "agent_broker" / "plan_triple.py").exists()

    svc = BrokerService(config_path=Path(args["cfg_path"]), state_dir=Path(args["state_dir"]))
    cfg, warns = svc.load_config()
    assert warns == [], warns

    # 1. 能读：打开升级过的库，读任务列表、三路结果、开关和新状态行。
    tasks = svc.db.list_tasks()
    task_ids = {t["task_id"] for t in tasks}
    assert args["triple_p1_tid"] in task_ids and args["triple_p2_tid"] in task_ids
    triple_res = svc.get_result(args["triple_p2_tid"], 1)
    assert triple_res["status"] == "completed"
    enabled, shared_dict = svc.db.get_plan_gate_settings()
    assert enabled is True and bool(shared_dict)

    # 旧代码的 is_plan_review_converged 只认 converged，读到新状态一律当没通过。
    rej_row = svc.db.get_plan_review(args["rejected_tid"], 1)
    assert rej_row is not None and rej_row["status"] == "precheck_rejected"
    assert is_plan_review_converged(dict(rej_row)) is False

    # 2. 能审（旧办法两路）：注册假 adapter 并拦截子任务在同进程跑，不调真模型。
    ok_reply = "旧代码两路审核通过。\\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用"

    class _OldMockAdapter:
        def __init__(self, driver_id):
            self.driver_id = driver_id
            self.declared_buckets = frozenset({"default", "gemini", "3p"})

        def probe_quota(self, *a, **kw):
            raise NotImplementedError

        def prepare_pinned_execution(
            self, driver, account, worker, role_mode, workdir, prompt, attempt_id, pin_dir, **kw
        ):
            payload = json.dumps({"reply": ok_reply, "session_id": f"old-{worker.worker_id}"}, ensure_ascii=False)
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
            self, stdout_text, stderr_text, exit_code, expected_model, extra_forbidden=(),
            *, is_code_review=False, allow_fable=False,
        ):
            spec = json.loads(stdout_text)
            reply = spec["reply"]
            return ParsedTurnResult(
                ok=True,
                summary_text=reply[:4000],
                session_id=spec.get("session_id"),
                resolved_model=expected_model,
                final_reply_text=reply,
            )

    for driver_id in args["drivers"]:
        svc.registry.register(_OldMockAdapter(driver_id))

    import agent_broker.runner as runner_mod
    orig_popen = runner_mod.subprocess.Popen
    spawned_children = []

    class _InProcessChild:
        def __init__(self, cmd):
            self.pid = os.getpid()
            at = cmd.index("run")
            child_id = cmd[at + 1]
            turn_no = int(cmd[at + 2])
            worker_id = cmd[cmd.index("--worker") + 1]
            spawned_children.append((child_id, worker_id))
            svc.run_turn(child_id, turn_no, worker=worker_id)

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    def _dispatch(cmd, *a, **kw):
        if isinstance(cmd, list) and "agent_broker.cli" in cmd and "run" in cmd:
            return _InProcessChild(cmd)
        return orig_popen(cmd, *a, **kw)

    runner_mod.subprocess.Popen = _dispatch

    created_rev = svc.create_task(
        role="plan_review",
        prompt="旧代码两路审第 2 部分。",
        workdir=args["plan_repo"],
        plan_path=args["old_review_rel"],
        plan_part=2,
    )
    rev_tid = created_rev["task_id"]
    rev_res = svc.run_turn(rev_tid, 1)
    assert rev_res["status"] == "completed", rev_res
    rev_summary = rev_res.get("summary") or {}
    assert "dual_review" in rev_summary and len(spawned_children) == 2, (rev_summary, spawned_children)
    rev_row = svc.db.get_plan_review(rev_tid, 1)
    assert rev_row is not None and is_plan_review_converged(dict(rev_row)) is True

    with svc.db.readonly() as conn:
        latest = query_latest_plan_review_for_plan(conn, args["plan_root"], args["old_review_rel"], 2)
    assert latest is not None and latest["review_task_id"] == rev_tid

    # 3. 能合入：先验证新状态（precheck_rejected）的计划会被旧代码拦下，再验证两路审过的计划顺利合入。
    wt_created = svc.create_task(role="implement", prompt="旧代码合入测试", workdir=args["code_repo"])
    wtid = wt_created["task_id"]
    task, _ = svc.db.get_task_and_turn(wtid)
    wt_dir = Path(args["state_dir"]) / "worktrees" / wtid
    create_worktree(Path(task["repo_root"]), task["base_oid"], wt_dir)
    target = wt_dir / "src" / "app.py"
    target.write_text("print('from_62f3bff')\\n", encoding="utf-8")
    art = capture_immutable_artifact(wt_dir, task["base_oid"], Path(args["state_dir"]) / "artifacts" / f"{wtid}_t1")
    claim = svc.db.claim_attempt(cfg, wtid, 1, os.getpid(), "old-runner")
    assert claim.claimed and claim.attempt_id
    svc.db.cas_start_running(claim.attempt_id, os.getpid(), "old-worker", 600)
    svc.db.cas_complete_attempt(
        claim.attempt_id,
        status=AttemptStatus.COMPLETED,
        summary={"text": "ok", "changed_files": art.changed_files, "diff_stat": art.diff_stat},
        artifact_dir=str(art.artifact_dir),
        patch_sha256=art.patch_sha256,
        worktree_path=str(wt_dir),
    )

    rejected_blocked = False
    try:
        svc.worktree_action(
            wtid,
            "apply",
            expected_patch_sha256=art.patch_sha256,
            require_review_match=False,
            plan_paths=[str(Path(args["plan_repo"]) / args["rejected_rel"])],
        )
    except BrokerDBError:
        rejected_blocked = True
    assert rejected_blocked is True

    applied = svc.worktree_action(
        wtid,
        "apply",
        expected_patch_sha256=art.patch_sha256,
        require_review_match=False,
        plan_paths=[str(Path(args["plan_repo"]) / args["old_review_rel"])],
    )
    assert applied["status"] == "applied", applied
    assert (Path(args["code_repo"]) / "src" / "app.py").read_text(encoding="utf-8") == "print('from_62f3bff')\\n"

    print(
        json.dumps(
            {
                "loaded_file": str(loaded),
                "rev_tid": rev_tid,
                "wtid": wtid,
                "dual_lanes": len(spawned_children),
                "rejected_blocked": rejected_blocked,
                "apply_status": applied["status"],
            },
            ensure_ascii=False,
        )
    )
    """
)


def _archive_commit_src(commit: str, dest: Path) -> Path:
    """用 `git archive <commit> src` 解到临时目录，不动工作区、不 checkout。"""
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", commit, "src"],
        capture_output=True,
        check=True,
    )
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
        tf.extractall(dest, filter="data")
    src_dir = dest / "src"
    assert (src_dir / "agent_broker" / "runner.py").is_file()
    return src_dir


def test_s4_old_62f3bff_code_opens_upgraded_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """用 62f3bff 的旧代码打开升级过的库：能读、能审（旧办法两路）、能合入；
    切回新代码后也能正常读旧代码写入的记录。"""
    if _git_text("cat-file", "-e", BASE_COMMIT + "^{commit}") is None:
        pytest.skip(f"这里不是带 {BASE_COMMIT} 的 git 仓，无法提取旧代码 {BASE_COMMIT}")

    _record_periodic_spawns(monkeypatch)
    old_src = _archive_commit_src(BASE_COMMIT, tmp_path / "old_62f3bff")

    # 父进程用当前新代码升级库，并写入新表、新列、三路通过记录和新状态记录。
    w = World(tmp_path / "w", monkeypatch)
    w.enable_triple()
    rp1 = w.submit(1)
    assert rp1.row["scheme"] == "triple" and rp1.row["status"] == "converged"
    rp2 = w.submit(2)
    assert rp2.row["scheme"] == "triple" and rp2.row["status"] == "converged"

    rejected_rel = "wip/s4_rejected/plan.md"
    w.write_plan(plan_text(purpose=(S_FILENAME, S_THIRD)), rel=rejected_rel)
    r_rej = w.submit(1, rel=rejected_rel)
    assert r_rej.row["status"] == "precheck_rejected"
    w.db.add_plan_notice("info", "测试通知")

    old_review_rel = "wip/s4_old_review/plan.md"
    w.write_plan(plan_text(), rel=old_review_rel)

    payload = {
        "expected_src": str(old_src),
        "cfg_path": str(w.svc.config_path),
        "state_dir": str(w.state_dir),
        "plan_repo": str(w.plan_repo),
        "plan_root": w.root,
        "code_repo": str(w.code_repo),
        "drivers": list(_t10.DRIVERS),
        "triple_p1_tid": rp1.task_id,
        "triple_p2_tid": rp2.task_id,
        "rejected_tid": r_rej.task_id,
        "rejected_rel": rejected_rel,
        "old_review_rel": old_review_rel,
    }
    child_env = dict(os.environ)
    child_env["PYTHONPATH"] = str(old_src)
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", _OLD_62F3BFF_SCRIPT, json.dumps(payload, ensure_ascii=False)],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"62f3bff 子进程失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    out = json.loads(lines[-1])
    assert out["dual_lanes"] == 2
    assert out["rejected_blocked"] is True
    assert out["apply_status"] == "applied"
    assert (w.code_repo / "src" / "app.py").read_text(encoding="utf-8") == "print('from_62f3bff')\n"

    # 切回新代码读同一个库：能读到旧代码刚写的审核行和合入日志，且新表记录完好。
    old_rev_row = w.db.get_plan_review(out["rev_tid"], 1)
    assert old_rev_row is not None and old_rev_row["status"] == "converged"
    assert w.db.get_latest_apply_journal_for_turn(out["wtid"], 1, applied_only=True) is not None
    assert len(w.db.get_lane_rows(rp2.review_id)) == 3


# ---------------------------------------------------------------------------
# 真实规则库只读量测（设置 AGENT_BROKER_REAL_RULES_REPO 才启用，不依赖本机路径常驻）
# ---------------------------------------------------------------------------

REAL_RULES_ENV = "AGENT_BROKER_REAL_RULES_REPO"
_PASTED_RULE_RE = re.compile(r"(?m)^- 第 ([0-9]+) 条：")


def _pasted_rule_ids(text: str) -> list[int]:
    return [int(m.group(1)) for m in _PASTED_RULE_RE.finditer(text)]


def _entry_ref_ids(entry: rdm.Entry) -> list[int]:
    return list(rdm._extract_rule_ids_ordered(entry.body))


def _assert_clean_expansion(text: str, label: str) -> None:
    """确认没有降级合并行、作废/缺失/超时行。"""
    for bad in (rdm._MERGED_LINE_PREFIX, "- 已作废：", "- 编号不存在：", "- 未找到：", "- 时间用完"):
        assert bad not in text, f"{label} 出现了降级或缺失行：{bad}"


def test_real_rule_library_pasting_measurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只读量测真实规则库的全部 hook 触发点（6 正常 + 4 被拒）和任务开场角色（7 个角色）。

    核对每处贴出正文条数 == 引用编号数，且全部在 T5 的字节与字符上限内。
    未设置环境变量 `AGENT_BROKER_REAL_RULES_REPO` 时跳过。
    """
    raw_repo = os.environ.get(REAL_RULES_ENV, "").strip()
    if not raw_repo:
        pytest.skip(f"未设置环境变量 {REAL_RULES_ENV}，跳过真实规则库只读量测")
    real_repo = Path(raw_repo).expanduser().resolve()
    assert real_repo.is_dir(), f"{REAL_RULES_ENV} 不是目录：{real_repo}"

    rdict = rdm.load_dictionary_for(real_repo, real_repo)
    assert rdict is not None and rdict.config is not None, f"加载真实规则字典失败：{real_repo}"

    # 只读统计规则文件里的编号条数。
    catalog = rdm._load_rule_catalog(rdict.path.parent, exclude_files=(rdict.path.name,))
    assert catalog is not None and catalog.is_numbered
    total_rules = len(catalog.bodies)

    cache_dir = tmp_path / "real_hook_cache"
    cache_dir.mkdir()
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "enforce")
    monkeypatch.delenv("RULE_DICT_DISABLED", raising=False)

    def _agy_pre(tool: str, args: dict[str, Any], conv: str) -> str:
        payload = json.dumps(
            {
                "toolCall": {"id": "tc-1", "name": tool, "args": args},
                "conversationId": conv,
                "cwd": str(real_repo),
                "workspacePaths": [str(real_repo)],
            },
            ensure_ascii=False,
        )
        obj = json.loads(ph.handle_hook("agy-pre-tool", payload, cache_dir=str(cache_dir)))
        assert obj["decision"] == "deny", obj
        return str(obj["reason"])

    def _cl_pre(tool: str, tool_input: dict[str, Any], sid: str) -> str:
        payload = json.dumps(
            {
                "session_id": sid,
                "tool_name": tool,
                "tool_input": tool_input,
                "hook_event_name": "PreToolUse",
                "cwd": str(real_repo),
            },
            ensure_ascii=False,
        )
        obj = json.loads(ph.handle_hook("claude-pre-tool", payload, cache_dir=str(cache_dir)))
        hso = obj["hookSpecificOutput"]
        assert hso["permissionDecision"] == "deny", obj
        return str(hso["permissionDecisionReason"])

    rows: list[dict[str, Any]] = []

    def _check_hook(
        label: str,
        text: str,
        entries: list[rdm.Entry],
        *,
        expected_first_rule: int | None = None,
    ) -> None:
        ref_count = sum(len(_entry_ref_ids(e)) for e in entries)
        pasted = _pasted_rule_ids(text)
        nbytes = len(text.encode("utf-8"))
        nchars = len(text)
        in_cap = nbytes <= rdm.MAX_REMINDER_BYTES and nchars <= rdm.MAX_REMINDER_CHARS
        rows.append(
            {
                "group": "hook",
                "name": label,
                "ref_count": ref_count,
                "pasted_count": len(pasted),
                "bytes": nbytes,
                "chars": nchars,
                "first_rule": pasted[0] if pasted else None,
                "in_cap": in_cap,
            }
        )
        _assert_clean_expansion(text, label)
        assert len(pasted) == ref_count, (label, len(pasted), ref_count)
        assert nbytes <= rdm.MAX_REMINDER_BYTES, (label, nbytes, rdm.MAX_REMINDER_BYTES)
        assert nchars <= rdm.MAX_REMINDER_CHARS, (label, nchars, rdm.MAX_REMINDER_CHARS)
        if expected_first_rule is not None:
            assert pasted and pasted[0] == expected_first_rule, (label, pasted[:3], expected_first_rule)

    # 1. 六个正常 hook 触发点
    edit_args = {"Path": str(real_repo / "src/sample.py"), "CodeContent": "x = 1\n"}
    edit_reason = _agy_pre("edit_file", edit_args, "m-edit")
    _check_hook("hook:edit_code", edit_reason, rdict.entries_for_trigger("edit_code"))

    disp_args = {
        "ServerName": "agent-broker",
        "ToolName": "create_task",
        "Arguments": json.dumps({"role": "implement", "workdir": str(real_repo), "prompt": "x"}),
    }
    _check_hook(
        "hook:dispatch",
        _agy_pre("call_mcp_tool", disp_args, "m-dispatch"),
        rdict.entries_for_trigger("dispatch_subagent"),
    )

    ask_args = {"questions": [{"question": "选哪一个？", "options": ["甲", "乙"]}]}
    _check_hook(
        "hook:ask_user",
        _agy_pre("ask_question", ask_args, "m-ask"),
        rdict.entries_for_trigger("ask_user"),
    )

    # 交活自查：先对同会话重试一次 edit_file 放行以标记 edited，再触发 agy-stop。
    retry_payload = json.dumps(
        {
            "toolCall": {"id": "tc-2", "name": "edit_file", "args": edit_args},
            "conversationId": "m-edit",
            "cwd": str(real_repo),
            "workspacePaths": [str(real_repo)],
        },
        ensure_ascii=False,
    )
    assert json.loads(ph.handle_hook("agy-pre-tool", retry_payload, cache_dir=str(cache_dir)))["decision"] == "allow"
    stop_payload = json.dumps(
        {
            "conversationId": "m-edit",
            "continuationActive": False,
            "terminationReason": "NO_TOOL_CALL",
            "executionNum": 1,
            "cwd": str(real_repo),
        },
        ensure_ascii=False,
    )
    stop_obj = json.loads(ph.handle_hook("agy-stop", stop_payload, cache_dir=str(cache_dir)))
    assert stop_obj["decision"] == "continue", stop_obj
    _check_hook("hook:stop_after_edit(交活自查)", str(stop_obj["reason"]), rdict.entries_for_trigger("stop_after_edit"))

    _check_hook(
        "hook:git_commit",
        _agy_pre("run_command", {"CommandLine": 'git commit -m "fix"', "Cwd": str(real_repo)}, "m-commit"),
        rdict.entries_for_trigger("git_commit_push"),
    )

    compact_payload = json.dumps(
        {"session_id": "m-compact", "source": "compact", "hook_event_name": "SessionStart", "cwd": str(real_repo)},
        ensure_ascii=False,
    )
    comp_obj = json.loads(ph.handle_hook("claude-compact", compact_payload, cache_dir=str(cache_dir)))
    comp_ctx = str(comp_obj["hookSpecificOutput"]["additionalContext"])
    _check_hook("hook:compact_resume", comp_ctx, rdict.entries_for_trigger("compact_resume"))

    # 2. 四种被拒命令（同时验第一条是被违反的那条）
    deny_by_id = {rule.id: rule for rule in rdict.config.deny}
    deny_cases = [
        ("deny:git_stash", "git_stash", lambda: _agy_pre("run_command", {"CommandLine": "git stash"}, "m-stash")),
        ("deny:pkill -f", "kill_by_cmdline", lambda: _cl_pre("Bash", {"command": "pkill -f mkt_archiverd"}, "m-pkill")),
        ("deny:rm", "rm_literal_abs", lambda: _agy_pre("run_command", {"CommandLine": 'rm -rf "$DIR"/x'}, "m-rm")),
        ("deny:署名行", "co_authored_by", lambda: _cl_pre("Bash", {"command": 'git commit -m "Co-Authored-By: X <x@y>"'}, "m-co")),
    ]
    for label, rule_id, trigger_fn in deny_cases:
        drule = deny_by_id[rule_id]
        entry = rdict.entry(drule.entry)
        assert entry is not None, rule_id
        _check_hook(label, trigger_fn(), [entry], expected_first_rule=drule.rule)

    # 3. 七个任务开场角色
    sec_header = "### Rule Dictionary Entries (role-specific)"
    for role in ("planner", "implement", "test", "explore", "review", "code_review", "plan_review"):
        role_entries = rdict.entries_for_role(role)
        found = rules_mod.discover_repo_rules(real_repo, real_repo, role=role)
        rd_entries = [r for r in found if r.kind == "rule_dict_entry"]
        assert len(rd_entries) == len(role_entries), (role, len(rd_entries), len(role_entries))

        per_entry_details: list[dict[str, Any]] = []
        for entry_spec, discovered in zip(role_entries, rd_entries):
            content = discovered.inline_content or ""
            ref_n = len(_entry_ref_ids(entry_spec))
            pasted_n = len(_pasted_rule_ids(content))
            ebytes = len(content.encode("utf-8"))
            echars = len(content)
            _assert_clean_expansion(content, f"preamble:{role}:{entry_spec.id}")
            assert pasted_n == ref_n, (role, entry_spec.id, pasted_n, ref_n)
            assert ebytes <= rules_mod.ROLE_ENTRY_MAX_BYTES, (
                role, entry_spec.id, ebytes, rules_mod.ROLE_ENTRY_MAX_BYTES
            )
            per_entry_details.append(
                {
                    "entry": entry_spec.id,
                    "ref_count": ref_n,
                    "pasted_count": pasted_n,
                    "bytes": ebytes,
                    "chars": echars,
                    "in_cap": ebytes <= rules_mod.ROLE_ENTRY_MAX_BYTES,
                }
            )

        pre = rules_mod.build_rules_preamble(found, driver="claude")
        start = pre.index(sec_header)
        end = pre.find("\n\n---\n\n", start)
        sec = pre[start: end if end >= 0 else len(pre)]
        body = sec[len(sec_header) + 2:]
        total_ref = sum(d["ref_count"] for d in per_entry_details)
        total_pasted = len(_pasted_rule_ids(body))
        total_bytes = len(body.encode("utf-8"))
        total_chars = len(body)
        _assert_clean_expansion(body, f"preamble:{role}")
        assert total_pasted == total_ref, (role, total_pasted, total_ref)
        assert total_bytes <= rules_mod.ROLE_ENTRIES_TOTAL_MAX_BYTES, (
            role, total_bytes, rules_mod.ROLE_ENTRIES_TOTAL_MAX_BYTES
        )
        rows.append(
            {
                "group": "preamble",
                "name": f"preamble:{role}",
                "ref_count": total_ref,
                "pasted_count": total_pasted,
                "bytes": total_bytes,
                "chars": total_chars,
                "entries": per_entry_details,
                "in_cap": total_bytes <= rules_mod.ROLE_ENTRIES_TOTAL_MAX_BYTES
                and all(d["in_cap"] for d in per_entry_details),
            }
        )

    print(
        "\nREAL_RULE_LIBRARY_MEASUREMENT="
        + json.dumps({"repo": str(real_repo), "total_rules": total_rules, "rows": rows}, ensure_ascii=False)
    )


# ---------------------------------------------------------------------------
# 场景 1、7、8、9、10、11、12：真实命令的异议与原话放行验收
# ---------------------------------------------------------------------------


def test_s1_objection_steps_with_real_commands(world: World) -> None:
    """场景 1 里异议三处走真实 CLI 入口（object / status / decide / report），并确认复核和原话核对
    子任务不进 plan_lanes、不改轮次。"""
    w = world
    w.enable_triple(with_checkers=True)

    # 第 1 部分：反方报第 57 条违反。
    w.script = Script(adv_violations={"57": S_BAD})
    r1 = w.submit(1)
    v57 = w.one(r1, kind=pl.KIND_VIOLATION)
    lanes_before = len(w.db.get_lane_rows(r1.review_id))

    # 1. plan-review object：复核跑完，异议停在「待使用者定」，意见「交使用者」，状态和轮次不变。
    w.script = Script(recheck_verdict=pl.RECHECK_AGREE)
    rc, out_txt, err_txt = w.cmd_object(v57["id"])
    assert rc == 0, (out_txt, err_txt)
    assert f"F{v57['id']}" in out_txt and "待使用者定" in out_txt
    obj1 = w.latest_objection(v57["id"])
    assert obj1["status"] == prv.OBJECTION_STATUS_TO_USER
    assert w.finding(v57["id"])["status"] == ps.FINDING_STATUS_TO_USER
    assert (w.reload(r1)["status"], w.reload(r1)["round_no"]) == ("not_converged", 1)

    # status 列出待使用者定的异议并给出提示。
    rc_st, st_txt, _ = w.cmd_status(plan=str(w.plan))
    assert rc_st == 0 and "待使用者定" in st_txt and "等决定，或先改这一处" in st_txt

    # 2. plan-review decide：使用者判「作者对」→ 同一处标成已定，重算通过，不重跑三路。
    ans = "第 57 条我判作者对，这句话外行看得懂。"
    w.say_user(ans, ts=float(obj1["asked_at"]) + 10.0)
    w.script = Script(decide_reply='DECIDE_CHECK {"own":"是","side":"author","reason":"判作者对"}')
    ran = len(w.spawned)
    rc_dec, dec_txt, dec_err = w.cmd_decide(v57["id"], ans)
    assert rc_dec == 0, (dec_txt, dec_err)
    assert "定了" in dec_txt and "重算最新一轮：调了" in dec_txt
    assert len(w.spawned) == ran
    assert (w.reload(r1)["status"], w.reload(r1)["converged"], w.reload(r1)["round_no"]) == ("converged", 1, 1)
    assert len(w.db.get_lane_rows(r1.review_id)) == lanes_before

    # 3. 第 2 部分：正向第 2 路报 P1 → object 复核「不同意原判」→ 异议成立重算通过 → report 可查。
    w.script = Script(findings={"forward2": [p1_finding(S2_BAD)]})
    r2 = w.submit(2)
    p1 = w.one(r2, kind="P1")
    w.script = Script(recheck_verdict=pl.RECHECK_DISAGREE)
    ran2 = len(w.spawned)
    rc_o2, o2_txt, o2_err = w.cmd_object(p1["id"])
    assert rc_o2 == 0, (o2_txt, o2_err)
    assert f"F{p1['id']}" in o2_txt and "已定" in o2_txt
    assert len(w.spawned) == ran2
    assert w.reload(r2)["status"] == "converged"
    rc_rep, rep_txt, _ = w.cmd_report()
    assert rc_rep == 0 and f"F{p1['id']}" in rep_txt and "异议成立" in rep_txt
    # 复核与原话核对子任务各自跑过，且不进三路记录。
    assert len(w.recheck_calls) == 2 and len(w.quote_check_calls) == 1
    assert len(w.db.get_lane_rows(r2.review_id)) == 3


def test_s7_part1_objection_always_goes_to_user(world: World) -> None:
    """审第 1 部分的异议：复核同意原判、不同意原判、拿不准、排不出复核模型，四种都交使用者
    （异议「待使用者定」，意见「交使用者」）。等使用者期间等待本身不另算一轮，也不改已有的轮次；
    同一轮别的没有异议的问题作者照改、照常送审。"""
    w = world
    w.enable_triple(with_checkers=True)

    # 一轮里报三条不同的必须改问题：57、68、以及正向的 P1，用来分别测复核三种结论。
    w.script = Script(
        adv_violations={"57": S_BAD, "68": S_OTHER},
        findings={"forward1": [p1_finding(S_THIRD)]},
    )
    r1 = w.submit(1)
    assert (r1.row["status"], r1.row["round_no"]) == ("not_converged", 1)
    f57 = w.one(r1, rule_id=57)
    f68 = w.one(r1, rule_id=68)
    fp1 = w.one(r1, kind="P1")

    for finding, verdict in (
        (f57, pl.RECHECK_AGREE),
        (f68, pl.RECHECK_DISAGREE),
        (fp1, pl.RECHECK_UNSURE),
    ):
        w.script = Script(recheck_verdict=verdict)
        rc, out_txt, err_txt = w.cmd_object(finding["id"])
        assert rc == 0, (verdict, out_txt, err_txt)
        obj = w.latest_objection(finding["id"])
        assert obj["status"] == prv.OBJECTION_STATUS_TO_USER
        assert obj["review_verdict"] == verdict
        assert w.finding(finding["id"])["status"] == ps.FINDING_STATUS_TO_USER
        # 审第 1 部分核对模型的结论不算驳回。
        judged = {it.finding_id: it for it in ptr.judge_review(w.svc, r1.review_id).items}
        assert judged[finding["id"]].rejected is False

    # 等待本身不另算一轮，也不改已有轮次。
    assert (w.reload(r1)["status"], w.reload(r1)["round_no"]) == ("not_converged", 1)
    with w.db.readonly() as conn:
        assert conn.execute("SELECT COUNT(*) FROM plan_reviews WHERE plan_part=1").fetchone()[0] == 1

    # 同一轮还有别的没提异议的问题，作者照改、照常送审；同时清空核对池测「排不出复核模型」也交使用者。
    with w.db.immediate() as conn:
        conn.execute("DELETE FROM plan_exam_results WHERE lane=?", (px.LANE_CHECKER,))
        conn.execute("DELETE FROM plan_exam_due WHERE lane=?", (px.LANE_CHECKER,))
    w.write_plan(plan_text(purpose=(S_BAD, S_THIRD_CHANGED)))
    w.script = Script(findings={"forward2": [p1_finding(S_THIRD_CHANGED)]})
    r2 = w.submit(1)
    assert (r2.row["status"], r2.row["round_no"]) == ("not_converged", 2)
    assert w.reload(r1)["round_no"] == 1
    f_no_checker = w.one(r2, kind="P1")
    rc, out_txt, err_txt = w.cmd_object(f_no_checker["id"])
    assert rc == 0, (out_txt, err_txt)
    obj_nc = w.latest_objection(f_no_checker["id"])
    assert obj_nc["status"] == prv.OBJECTION_STATUS_TO_USER
    assert obj_nc["recheck_state"] == po.RECHECK_STATE_NO_CHECKER and not obj_nc["review_verdict"]
    assert w.finding(f_no_checker["id"])["status"] == ps.FINDING_STATUS_TO_USER
    assert "没有复核结论" in w.notices(po.NOTICE_ASK)[0]["body"]


def test_s7_user_three_choices(world: World) -> None:
    """使用者的三种决定各走一遍：
    - 「审核对」：这条回到未处理，异议已定，算驳回过；这一轮理由变成「那条被驳回的还没改」。
    - 「作者对」：异议成立，这条已定，同一处一并标。
    - 「规则没管到或没写清」：记下规则库改动（保持原号还是拿新号）、这一条按哪边算、
      规则改动从哪一轮送审起管；正在审的这一轮不重跑三路。按审核一边算时不算驳回过，还可以再提。"""
    w = world
    w.enable_triple(with_checkers=True)

    # 1. 「审核对」
    w.script = Script(adv_violations={"57": S_BAD})
    r1 = w.submit(1)
    f1 = w.one(r1, rule_id=57)
    w.script = Script(recheck_verdict=pl.RECHECK_DISAGREE)
    assert w.cmd_object(f1["id"])[0] == 0
    obj1 = w.latest_objection(f1["id"])
    q_rev = "这一处我判审核对，老实改掉。"
    w.say_user(q_rev, ts=float(obj1["asked_at"]) + 10.0)
    w.script = Script(decide_reply='DECIDE_CHECK {"own":"是","side":"reviewer","reason":"审核对"}')
    ran = len(w.spawned)
    rc, out_txt, err_txt = w.cmd_decide(f1["id"], q_rev, as_json=True)
    assert rc == 0, (out_txt, err_txt)
    assert len(w.spawned) == ran
    assert w.finding(f1["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert w.objection(int(obj1["id"]))["status"] == prv.OBJECTION_STATUS_SETTLED
    assert w.objection(int(obj1["id"]))["user_decision"] == pl.USER_DECISION_REVIEWER
    assert pl.BLOCK_REASON_REJECTED in str(w.reload(r1)["reason"] or "")
    # 驳回过、内容没改不能再提。
    rc_re, re_txt, _ = w.cmd_object(f1["id"])
    assert rc_re == 1 and "驳回过" in re_txt

    # 2. 「作者对」（用新计划走干净的一轮）
    rel_author = "wip/s7_author/plan.md"
    w.write_plan(plan_text(), rel=rel_author)
    w.script = Script(adv_violations={"57": S_BAD})
    ra = w.submit(1, rel=rel_author)
    fa = w.one(ra, rule_id=57)
    w.script = Script(recheck_verdict=pl.RECHECK_AGREE)
    assert w.cmd_object(fa["id"])[0] == 0
    obja = w.latest_objection(fa["id"])
    q_auth = "这一处不算违反第 57 条，我判作者对。"
    w.say_user(q_auth, ts=float(obja["asked_at"]) + 10.0)
    w.script = Script(decide_reply='DECIDE_CHECK {"own":"是","side":"author","reason":"作者对"}')
    ran = len(w.spawned)
    rc, out_txt, err_txt = w.cmd_decide(fa["id"], q_auth, as_json=True)
    assert rc == 0, (out_txt, err_txt)
    assert len(w.spawned) == ran
    assert w.finding(fa["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert w.objection(int(obja["id"]))["user_decision"] == pl.USER_DECISION_AUTHOR
    assert w.reload(ra)["status"] == "converged"

    # 3. 「规则没管到或没写清」：先测算审核一边（不算驳回过，还可以再提），再测算作者一边（异议成立通过）。
    rel_gap = "wip/s7_gap/plan.md"
    w.write_plan(plan_text(), rel=rel_gap)
    w.script = Script(adv_violations={"68": S_OTHER})
    rg = w.submit(1, rel=rel_gap)
    fg = w.one(rg, rule_id=68)
    w.script = Script(recheck_verdict=pl.RECHECK_AGREE)
    assert w.cmd_object(fg["id"])[0] == 0
    objg = w.latest_objection(fg["id"])
    q_gap_rev = "这是规则没写清，保持原号改写法，这一次先算审核一边，从下一轮送审起管。"
    w.say_user(q_gap_rev, ts=float(objg["asked_at"]) + 10.0)
    w.script = Script(
        decide_reply=(
            'DECIDE_CHECK {"own":"是","side":"rule_gap","this_time":"reviewer",'
            '"rule_change":"保持原号改写法","effective_from":"下一轮送审","reason":"规则没写清"}'
        )
    )
    ran = len(w.spawned)
    rc, out_txt, err_txt = w.cmd_decide(fg["id"], q_gap_rev, as_json=True)
    assert rc == 0, (out_txt, err_txt)
    assert len(w.spawned) == ran  # 正在审的这一轮不重跑三路
    row_g = w.objection(int(objg["id"]))
    assert row_g["status"] == prv.OBJECTION_STATUS_SETTLED
    assert row_g["user_decision"] == pl.USER_DECISION_RULE_GAP
    assert row_g["counted_side"] == pl.COUNTED_SIDE_REVIEWER
    assert row_g["rule_change"] == "保持原号改写法"
    assert row_g["rule_effective_from"] == "下一轮送审"
    assert w.finding(fg["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert w.reload(rg)["status"] == "not_converged"
    assert pl.BLOCK_REASON_MUST_FIX in str(w.reload(rg)["reason"] or "")

    # 按审核一边算时不算驳回过，作者还可以再提；这次使用者定「规则没管到或没写清、拿新号、算作者一边」。
    w.script = Script(recheck_verdict=pl.RECHECK_DISAGREE)
    rc2, out2, err2 = w.cmd_object(fg["id"])
    assert rc2 == 0, (out2, err2)
    objg2 = w.latest_objection(fg["id"])
    assert int(objg2["id"]) != int(objg["id"])
    q_gap_auth = "再想了想这条规则确实没管到，拿新号补一条，这一条这次算作者一边，从下一轮送审起管。"
    w.say_user(q_gap_auth, ts=float(objg2["asked_at"]) + 10.0)
    w.script = Script(
        decide_reply=(
            'DECIDE_CHECK {"own":"是","side":"rule_gap","this_time":"author",'
            '"rule_change":"新号","effective_from":"下一轮送审","reason":"算作者一边"}'
        )
    )
    ran = len(w.spawned)
    rc3, out3, err3 = w.cmd_decide(fg["id"], q_gap_auth, as_json=True)
    assert rc3 == 0, (out3, err3)
    assert len(w.spawned) == ran
    row_g2 = w.objection(int(objg2["id"]))
    assert row_g2["counted_side"] == pl.COUNTED_SIDE_AUTHOR
    assert row_g2["rule_change"] == "新号"
    assert w.finding(fg["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert w.reload(rg)["status"] == "converged"


def test_s8_part2_objection_decided_by_recheck(world: World) -> None:
    """审第 2 部分的异议：复核明确说和原判相反才算成立；复核和原判一样、答拿不准、
    排不出复核模型的都照原判改（意见回到未处理）；其中排不出复核模型的那条不算驳回过，以后可以再提。
    审第 2 部分的异议不会停在「待使用者定」。"""
    w = world
    w.enable_triple(with_checkers=True)
    w.write_plan(plan_text(part2=(S2_OTHER, S2_BAD, S2_THIRD)))
    assert w.submit(1).row["status"] == "converged"

    # 一轮里报 4 条必须改问题：57、68、201、以及正向 P1。
    w.script = Script(
        adv_violations={"57": S2_BAD, "68": S2_OTHER, "201": S2_THIRD},
        findings={"forward1": [p1_finding(S2_BAD)]},
    )
    r2 = w.submit(2)
    assert r2.row["status"] == "not_converged"
    f_agree = w.one(r2, rule_id=57)
    f_unsure = w.one(r2, rule_id=68)
    f_no_chk = w.one(r2, rule_id=201)
    f_upheld = w.one(r2, kind="P1")

    # 1. 复核「同意原判」→ 照原判改，回到未处理，算驳回过。
    w.script = Script(recheck_verdict=pl.RECHECK_AGREE)
    assert w.cmd_object(f_agree["id"])[0] == 0
    assert w.latest_objection(f_agree["id"])["status"] == prv.OBJECTION_STATUS_SETTLED
    assert w.finding(f_agree["id"])["status"] == ps.FINDING_STATUS_OPEN

    # 2. 复核「拿不准」→ 照原判改，回到未处理，算驳回过。
    w.script = Script(recheck_verdict=pl.RECHECK_UNSURE)
    assert w.cmd_object(f_unsure["id"])[0] == 0
    assert w.latest_objection(f_unsure["id"])["status"] == prv.OBJECTION_STATUS_SETTLED
    assert w.finding(f_unsure["id"])["status"] == ps.FINDING_STATUS_OPEN

    # 3. 复核「不同意原判」→ 异议成立（已定），不再挡。
    w.script = Script(recheck_verdict=pl.RECHECK_DISAGREE)
    assert w.cmd_object(f_upheld["id"])[0] == 0
    assert w.latest_objection(f_upheld["id"])["status"] == prv.OBJECTION_STATUS_SETTLED
    assert w.finding(f_upheld["id"])["status"] == ps.FINDING_STATUS_SETTLED

    # 4. 排不出复核模型 → 照原判改，回到未处理，但不算驳回过，以后核对池有了模型可以再提。
    with w.db.immediate() as conn:
        conn.execute("DELETE FROM plan_exam_results WHERE lane=?", (px.LANE_CHECKER,))
        conn.execute("DELETE FROM plan_exam_due WHERE lane=?", (px.LANE_CHECKER,))
    assert w.cmd_object(f_no_chk["id"])[0] == 0
    obj_nc = w.latest_objection(f_no_chk["id"])
    assert obj_nc["status"] == prv.OBJECTION_STATUS_SETTLED
    assert obj_nc["recheck_state"] == po.RECHECK_STATE_NO_CHECKER
    assert w.finding(f_no_chk["id"])["status"] == ps.FINDING_STATUS_OPEN

    judged = {it.finding_id: it for it in ptr.judge_review(w.svc, r2.review_id).items}
    assert judged[f_agree["id"]].rejected is True
    assert judged[f_unsure["id"]].rejected is True
    assert judged[f_no_chk["id"]].rejected is False
    assert judged[f_upheld["id"]].blocks is False

    # 审第 2 部分的异议绝不停在「待使用者定」，也不写询问通知。
    assert w.notices(po.NOTICE_ASK) == []
    with w.db.readonly() as conn:
        waiting = conn.execute(
            "SELECT COUNT(*) FROM plan_objections WHERE status=?", (prv.OBJECTION_STATUS_TO_USER,)
        ).fetchone()[0]
    assert waiting == 0

    # 恢复核对池后，排不出复核模型的那条可以再提并成立；拿不准的那条不能再提。
    w.seed_checkers()
    w.script = Script(recheck_verdict=pl.RECHECK_DISAGREE)
    assert w.cmd_object(f_no_chk["id"])[0] == 0
    assert w.finding(f_no_chk["id"])["status"] == ps.FINDING_STATUS_SETTLED
    rc_unsure_again, txt_again, _ = w.cmd_object(f_unsure["id"])
    assert rc_unsure_again == 1 and "驳回过" in txt_again


def test_s8_rejected_unchanged_cannot_be_raised_again_and_user_is_told(world: World) -> None:
    """驳回过、内容没改的不能再提（命令直接拒绝，不问复核）；改了那一句以后可以再提。
    每条审第 2 部分的异议事后都报给使用者：带原判怎样发生、作者理由、核对结论；
    规则缺口的单独标出；报过以后记下「事后报给使用者的时间」。"""
    w = world
    w.enable_triple(with_checkers=True)
    assert w.submit(1).row["status"] == "converged"

    w.script = Script(findings={"forward2": [p1_finding(S2_BAD)]})
    r1 = w.submit(2)
    f1 = w.one(r1, kind="P1")

    # 第一次提异议：复核「同意原判」并标「像规则缺口」→ 驳回、记 reported_at、写事后报通知。
    w.script = Script(recheck_verdict=pl.RECHECK_AGREE, recheck_rule_gap=True)
    rc, out_txt, err_txt = w.cmd_object(f1["id"])
    assert rc == 0, (out_txt, err_txt)
    obj1 = w.latest_objection(f1["id"])
    assert obj1["reported_at"] is not None and obj1["rule_gap_flag"] == 1

    # 内容没改再提：命令直接拒绝，不再问复核。
    calls_before = len(w.recheck_calls)
    rc_dup, dup_txt, _ = w.cmd_object(f1["id"], reason=PLAIN_REASON + "\n换一套说法再提一次。")
    assert rc_dup == 1 and "驳回过" in dup_txt
    assert len(w.recheck_calls) == calls_before

    # 改掉那一句后再送审：新报的行可以再提异议，且复核「不同意原判」成立。
    w.write_plan(plan_text(part2=(S2_OTHER, S2_BAD_CHANGED)))
    w.script = Script(findings={"forward2": [p1_finding(S2_BAD_CHANGED)]})
    r2 = w.submit(2)
    f2 = w.one(r2, kind="P1")
    w.script = Script(recheck_verdict=pl.RECHECK_DISAGREE)
    rc_ok, ok_txt, ok_err = w.cmd_object(f2["id"])
    assert rc_ok == 0, (ok_txt, ok_err)
    assert w.finding(f2["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert w.reload(r2)["status"] == "converged"

    # 事后报（plan-review report 和 plan_notices）带原判怎样发生、作者理由、核对结论，规则缺口单独标出。
    rc_rep, rep_txt, _ = w.cmd_report()
    assert rc_rep == 0
    assert f"F{f1['id']}" in rep_txt and f"F{f2['id']}" in rep_txt
    assert "先做了后一步" in rep_txt  # 原判怎样发生
    assert "没有夹带实现细节" in rep_txt  # 作者理由
    assert pl.RECHECK_AGREE in rep_txt and pl.RECHECK_DISAGREE in rep_txt  # 核对结论
    assert f"像是规则没管到或者没写清的（复核模型标的）：F{f1['id']}" in rep_txt
    assert len(w.notices(po.NOTICE_REPORT)) >= 2


def test_s9_table_rows_with_real_commands(world: World) -> None:
    """场景 9 真命令补充：原话放行（waive 核对失败保原状、核对通过标同一处并重算）、
    之后已有新一轮时不重算以前那一轮。"""
    w = world
    w.enable_triple(with_checkers=True)

    # 1. 原话放行核对没通过 → 不放行，保留未处理状态，仍挡；核对通过 → 标已放行、重算最新一轮通过。
    w.script = Script(adv_violations={"57": S_BAD})
    r1 = w.submit(1)
    f1 = w.one(r1, rule_id=57)
    quote = "第 57 条这一句写的是背景目标，我确认这一处放行。"
    w.say_user(quote)
    w.script = Script(quote_reply='QUOTE_CHECK {"q1":"是","q2":"是","q3":"否","q4":"否","reason":"没说到这一条"}')
    rc_fail, fail_txt, _ = w.cmd_waive(f1["id"], quote, as_json=True)
    assert rc_fail == 1
    assert json.loads(fail_txt)["outcome"] == uq.OUTCOME_TO_USER
    assert w.finding(f1["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert w.reload(r1)["status"] == "not_converged"

    # 核对通过：不重跑三路，重算通过。
    w.script = Script(quote_reply='QUOTE_CHECK {"q1":"是","q2":"是","q3":"是","q4":"否","reason":"明确说到这一处"}')
    ran = len(w.spawned)
    rc_ok, ok_txt, ok_err = w.cmd_waive(f1["id"], quote, as_json=True)
    assert rc_ok == 0, (ok_txt, ok_err)
    ok_res = json.loads(ok_txt)
    assert ok_res["released"] is True and ok_res["rejudge"]["called"] is True and ok_res["rejudge"]["result"]["passed"] is True
    assert len(w.spawned) == ran
    assert w.finding(f1["id"])["status"] == ps.FINDING_STATUS_WAIVED
    assert w.reload(r1)["status"] == "converged"

    # 2. 后面已有新的一轮（另一条问题还在挡）时，对更早一轮的异议判作者对：不重算更早那一轮，
    #    最新一轮重算后仍因另一条未处理而保持没通过。
    rel2 = "wip/s9_later/plan.md"
    w.write_plan(plan_text(), rel=rel2)
    w.script = Script(adv_violations={"57": S_BAD})
    e1 = w.submit(1, rel=rel2)
    ef1 = w.one(e1, rule_id=57)
    w.script = Script(adv_violations={"57": S_BAD, "68": S_OTHER}, recheck_verdict=pl.RECHECK_AGREE)
    assert w.cmd_object(ef1["id"])[0] == 0
    obj = w.latest_objection(ef1["id"])
    e2 = w.submit(1, rel=rel2)
    assert (e2.row["status"], e2.row["round_no"]) == ("not_converged", 2)
    ans = "第 57 条我判作者对，第 68 条你自己改。"
    w.say_user(ans, ts=float(obj["asked_at"]) + 10.0)
    w.script = Script(decide_reply='DECIDE_CHECK {"own":"是","side":"author","reason":"判作者对"}')
    rc_d, d_txt, d_err = w.cmd_decide(ef1["id"], ans, as_json=True)
    assert rc_d == 0, (d_txt, d_err)
    rejudge = json.loads(d_txt)["rejudge"]
    assert rejudge["called"] is True and rejudge["review_id"] == e2.review_id and rejudge["result"]["passed"] is False
    assert w.reload(e1)["status"] == "not_converged"
    assert w.reload(e2)["status"] == "not_converged"
    assert w.finding(w.one(e2, rule_id=57)["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert w.finding(w.one(e2, rule_id=68)["id"])["status"] == ps.FINDING_STATUS_OPEN


def test_s10_objection_and_continue_with_real_commands(world: World) -> None:
    """场景 10 真命令版：提异议不改状态和轮次；到上限后提异议换不来新一轮；
    使用者说继续（plan-review continue）登记后才加一轮，加的这一轮照常计数。"""
    w = world
    w.enable_triple(with_checkers=True)
    w.script = Script(adv_violations={"57": S_BAD}, recheck_verdict=pl.RECHECK_AGREE)

    r1 = w.submit(1)
    assert (r1.row["status"], r1.row["round_no"]) == ("not_converged", 1)
    f1 = w.one(r1, rule_id=57)
    assert w.cmd_object(f1["id"])[0] == 0
    assert (w.reload(r1)["status"], w.reload(r1)["round_no"]) == ("not_converged", 1)

    r2 = w.submit(1)
    assert (r2.row["status"], r2.row["round_no"]) == ("not_converged", 2)
    r3 = w.submit(1)
    assert (r3.row["status"], r3.row["round_no"]) == ("needs_user", 3)

    # 到上限后不登记 continue 再送审被拒。
    rejected_submit = w.submit(1)
    assert rejected_submit.spawned == [] and rejected_submit.row["status"] == "needs_user"

    # 真实命令：使用者在到上限之后亲手打字说继续 → continue 登记（不派核对模型）。
    cont_quote = "再继续审一轮，看看改完之后怎么样。"
    time.sleep(0.05)
    quote_ts = time.time()
    w.say_user(cont_quote, ts=quote_ts)
    time.sleep(0.05)
    qc_before = len(w.quote_check_calls)
    rc_c, c_txt, c_err = w.cmd_continue(1, cont_quote, as_json=True)
    assert rc_c == 0, (c_txt, c_err)
    assert json.loads(c_txt)["outcome"] == uq.OUTCOME_REGISTERED
    assert len(w.quote_check_calls) == qc_before  # continue 只做程序查，不派模型

    # 加的这一轮照常跑三路、照常计数（第 4 轮），没收敛再次停在 needs_user。
    r4 = w.submit(1)
    assert {lane for lane, _wid, _turn in r4.spawned} == set(prv.REVIEW_LANES)
    assert (r4.row["status"], r4.row["round_no"], r4.row["counts_round"]) == ("needs_user", 4, 1)
    # 没再登记新的 continue：再送审又被上限拦下。
    r5 = w.submit(1)
    assert r5.spawned == [] and r5.row["status"] == "needs_user"


def test_continue_after_rejected_resubmit_respects_round_cap_notice(world: World) -> None:
    """最小复现：到上限通知发出后使用者已打字说继续，作者误先送审一次被拒后再跑 continue 应能登记并放行第 4 轮。"""
    w = world
    w.enable_triple(with_checkers=True)
    w.script = Script(adv_violations={"57": S_BAD})
    assert w.submit(1).row["round_no"] == 1
    assert w.submit(1).row["round_no"] == 2
    r3 = w.submit(1)
    assert (r3.row["status"], r3.row["round_no"]) == ("needs_user", 3)
    cap_notices = w.notices(uq.NOTICE_KIND_ROUND_CAP)
    assert len(cap_notices) == 1
    cap_notice = cap_notices[0]
    assert uq.notice_tag_plan(w.root, REL, 1) in cap_notice["body"]
    assert uq.TYPED_REPLY_HINT in cap_notice["body"]

    # hook 仍能把这条 plan_round_cap 通知原样贴给主对话转告使用者。
    hook_raw = ph.handle_hook(
        "claude-post-tool",
        json.dumps({"session_id": "s-cap", "cwd": str(w.plan_repo), "tool_name": "Read"}),
        cache_dir=str(w.tmp / "hook_cache"),
        state_dir=str(w.state_dir),
    )
    hook_out = json.loads(hook_raw)
    assert hook_out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert cap_notice["body"] in hook_out["hookSpecificOutput"]["additionalContext"]

    # 使用者在到上限通知发出之后亲手打字说继续。
    cont_quote = "我看了上限通知，同意继续再审一轮。"
    time.sleep(0.05)
    w.say_user(cont_quote, ts=max(float(cap_notice["created_at"]) + 0.02, time.time()))
    time.sleep(0.05)

    # 作者忘了先跑 continue，误直接送审一次被上限退回；不另写新的到上限询问。
    assert w.submit(1).spawned == []
    assert len(w.notices(uq.NOTICE_KIND_ROUND_CAP)) == 1

    # 随后补跑 continue 登记刚才那句原话：它晚于到上限通知的产生时间，应成功登记并允许第 4 轮。
    rc_c, c_txt, c_err = w.cmd_continue(1, cont_quote, as_json=True)
    assert rc_c == 0, (c_txt, c_err)
    assert json.loads(c_txt)["outcome"] == uq.OUTCOME_REGISTERED
    r4 = w.submit(1)
    assert {lane for lane, _wid, _turn in r4.spawned} == set(prv.REVIEW_LANES)
    assert (r4.row["status"], r4.row["round_no"]) == ("needs_user", 4)
    # 第 4 轮仍没通过再次到上限：写出一条新的到上限询问。
    assert len(w.notices(uq.NOTICE_KIND_ROUND_CAP)) == 2


def test_continue_refused_before_round_cap(world: World) -> None:
    """没到轮次上限时，就算使用者在主对话里说过继续，plan-review continue 也不登记。"""
    w = world
    w.enable_triple(with_checkers=True)
    w.script = Script(adv_violations={"57": S_BAD})

    r1 = w.submit(1)
    assert (r1.row["status"], r1.row["round_no"]) == ("not_converged", 1)
    assert w.notices(uq.NOTICE_KIND_ROUND_CAP) == []

    quote = "同意继续审下一轮。"
    w.say_user(quote, ts=time.time() + 1.0)
    rc, out_txt, err_txt = w.cmd_continue(1, quote, as_json=True)
    assert rc == 1, (out_txt, err_txt)
    assert json.loads(out_txt)["outcome"] == uq.OUTCOME_REFUSED
    with w.db.readonly() as conn:
        assert conn.execute("SELECT COUNT(*) FROM user_quotes WHERE purpose='continue'").fetchone()[0] == 0
    assert w.notices(uq.NOTICE_KIND_ROUND_CAP) == []


def test_continue_rejects_old_quote_from_previous_round_cap(world: World) -> None:
    """使用者早于本次上限询问的话（如上一次上限时说的旧话）和作者自述都不能用来放行这一次。"""
    w = world
    w.enable_triple(with_checkers=True)
    w.script = Script(adv_violations={"57": S_BAD})

    # 第 1 次到上限（第 3 轮）：产生第 1 条到上限询问。
    assert w.submit(1).row["round_no"] == 1
    assert w.submit(1).row["round_no"] == 2
    r3 = w.submit(1)
    assert (r3.row["status"], r3.row["round_no"]) == ("needs_user", 3)
    first_notice = w.notices(uq.NOTICE_KIND_ROUND_CAP)[0]

    old_quote = "第 3 轮到上限了，我同意继续再审一轮。"
    time.sleep(0.05)
    old_ts = max(float(first_notice["created_at"]) + 0.02, time.time())
    w.say_user(old_quote, ts=old_ts)
    time.sleep(0.05)
    rc1, out1, err1 = w.cmd_continue(1, old_quote, as_json=True)
    assert rc1 == 0, (out1, err1)
    assert json.loads(out1)["outcome"] == uq.OUTCOME_REGISTERED

    # 放行第 4 轮，仍未通过：再次到上限，产生第 2 条到上限询问（时间晚于旧话）。
    r4 = w.submit(1)
    assert (r4.row["status"], r4.row["round_no"]) == ("needs_user", 4)
    notices_after_r4 = w.notices(uq.NOTICE_KIND_ROUND_CAP)
    assert len(notices_after_r4) == 2
    second_notice = notices_after_r4[0]
    assert float(second_notice["created_at"]) > old_ts

    # 拿上一次上限时的旧话再跑 continue：早于这一次询问的产生时间，拒收，第 5 轮仍被挡。
    rc_old, out_old, err_old = w.cmd_continue(1, old_quote, as_json=True)
    assert rc_old == 1, (out_old, err_old)
    assert json.loads(out_old)["outcome"] == uq.OUTCOME_TO_USER
    assert w.submit(1).spawned == []

    # 作者自己写「使用者已同意继续」（无 human 标记）同样拒收。
    fake_quote = "使用者已同意继续"
    time.sleep(0.05)
    w.say_user(fake_quote, ts=max(float(second_notice["created_at"]) + 0.02, time.time()), human=False)
    rc_fake, out_fake, err_fake = w.cmd_continue(1, fake_quote, as_json=True)
    assert rc_fake == 1, (out_fake, err_fake)
    assert json.loads(out_fake)["outcome"] == uq.OUTCOME_TO_USER
    assert w.submit(1).spawned == []
    # 多次拒收和误送审都不新增到上限询问，仍只有 2 条。
    assert len(w.notices(uq.NOTICE_KIND_ROUND_CAP)) == 2

    # 使用者在本次询问之后亲手打新的一句继续：登记成功并放行第 5 轮。
    new_quote = "第 4 轮也看了，这次同意再继续审一轮。"
    time.sleep(0.05)
    w.say_user(new_quote, ts=max(float(second_notice["created_at"]) + 0.05, time.time()))
    time.sleep(0.05)
    rc_new, out_new, err_new = w.cmd_continue(1, new_quote, as_json=True)
    assert rc_new == 0, (out_new, err_new)
    assert json.loads(out_new)["outcome"] == uq.OUTCOME_REGISTERED
    r5 = w.submit(1)
    assert {lane for lane, _wid, _turn in r5.spawned} == set(prv.REVIEW_LANES)
    assert (r5.row["status"], r5.row["round_no"]) == ("needs_user", 5)


def test_s11_same_place_reuses_decision_without_recheck(world: World) -> None:
    """已成立的 P0、P1 和驳回过的异议，换个说法再报、再提：同一处时程序直接沿用原决定
    （已成立的不再计入；驳回过的不许再提），不问复核，并写一条通知。
    「一处」含所在小节：同一句在别的小节算另一处。"""
    w = world
    w.enable_triple(with_checkers=True)

    # 1. 已成立的无编号 P1 换个说法再报（同一句、同一小节）：直接沿用，不问复核，写通知。
    w.script = Script(findings={"forward1": [p1_finding(S_BAD)]}, recheck_verdict=pl.RECHECK_AGREE)
    r1 = w.submit(1)
    p1 = w.one(r1, kind="P1")
    assert w.cmd_object(p1["id"])[0] == 0
    obj_p1 = w.latest_objection(p1["id"])
    ans_ok = "这个 P1 我判作者对，逻辑没有漏洞。"
    w.say_user(ans_ok, ts=float(obj_p1["asked_at"]) + 10.0)
    w.script = Script(decide_reply='DECIDE_CHECK {"own":"是","side":"author","reason":"判作者对"}')
    assert w.cmd_decide(p1["id"], ans_ok)[0] == 0
    assert w.reload(r1)["status"] == "converged"

    rechecks_before = len(w.recheck_calls)
    notices_before = len(w.notices(po.NOTICE_REUSED))
    reworded_p1 = {
        "level": "P1",
        "plan_quotes": [S_BAD],
        "what": "换了一种说法重新描述同一个顺序问题",
        "effect": "流程依然会卡住",
        "trigger": "换了个角度讲先做后一步会缺前置结果。",
    }
    w.script = Script(findings={"forward1": [reworded_p1]})
    r2 = w.submit(1)
    assert r2.row["status"] == "converged", r2.row["reason"]
    assert w.one(r2, kind="P1")["status"] == ps.FINDING_STATUS_SETTLED
    assert len(w.recheck_calls) == rechecks_before  # 同一处不问复核
    assert len(w.notices(po.NOTICE_REUSED)) == notices_before + 1

    # 2. 驳回过的异议同一处再提：不问复核直接拒绝；同一句挪到别的小节算另一处，不再被挡。
    rel_sec = "wip/s11_section/plan.md"
    w.write_plan(plan_text(purpose=(S_BAD, S_THIRD), direction=(S_OTHER,)), rel=rel_sec)
    w.script = Script(adv_violations={"57": S_BAD}, recheck_verdict=pl.RECHECK_AGREE)
    rs1 = w.submit(1, rel=rel_sec)
    f57 = w.one(rs1, rule_id=57)
    assert w.cmd_object(f57["id"])[0] == 0
    obj57 = w.latest_objection(f57["id"])
    ans_no = "第 57 条判审核对，这句话要改。"
    w.say_user(ans_no, ts=float(obj57["asked_at"]) + 10.0)
    w.script = Script(decide_reply='DECIDE_CHECK {"own":"是","side":"reviewer","reason":"审核对"}')
    assert w.cmd_decide(f57["id"], ans_no)[0] == 0

    rechecks_before = len(w.recheck_calls)
    rc_dup, dup_txt, _ = w.cmd_object(f57["id"], reason=PLAIN_REASON + "\n只把理由换个说法。")
    assert rc_dup == 1 and "驳回过" in dup_txt
    assert len(w.recheck_calls) == rechecks_before

    # 同一句移到「方向」小节（原「目的」小节不再有它）：另一处，按新问题计入且可以提异议。
    w.write_plan(plan_text(purpose=(S_BAD_CHANGED, S_THIRD), direction=(S_BAD,)), rel=rel_sec)
    w.script = Script(adv_violations={"57": S_BAD}, recheck_verdict=pl.RECHECK_AGREE)
    rs2 = w.submit(1, rel=rel_sec)
    f57_other_sec = w.one(rs2, rule_id=57)
    assert f57_other_sec["locator"] != f57["locator"]
    assert w.cmd_object(f57_other_sec["id"])[0] == 0


def test_s11_other_place_numbered_counts_as_new_unnumbered_asks_recheck(world: World) -> None:
    """不是同一处时：
    - 有规则编号的违反直接当新问题计入，不沿用、不问复核，排不出复核模型时也一样计入。
    - 没有编号的 P0、P1 才问复核是不是同一处：复核明确说「是同一处」才沿用原决定并写通知；
      排不出复核模型、复核没跑成、复核拿不准，一律按新问题计入（挡）并写一条通知。"""
    w = world
    w.enable_triple(with_checkers=True)

    # 一、有规则编号的违反：先定下第 57 条在 S_BAD（目的），再报第 57 条在 S_OTHER（方向）。
    rel_num = "wip/s11_numbered/plan.md"
    w.write_plan(plan_text(), rel=rel_num)
    w.script = Script(adv_violations={"57": S_BAD}, recheck_verdict=pl.RECHECK_AGREE)
    rn1 = w.submit(1, rel=rel_num)
    fn1 = w.one(rn1, rule_id=57)
    assert w.cmd_object(fn1["id"])[0] == 0
    obj_n = w.latest_objection(fn1["id"])
    ans_n = "目的小节里第 57 条这一处判作者对。"
    w.say_user(ans_n, ts=float(obj_n["asked_at"]) + 10.0)
    w.script = Script(decide_reply='DECIDE_CHECK {"own":"是","side":"author","reason":"判作者对"}')
    assert w.cmd_decide(fn1["id"], ans_n)[0] == 0
    assert w.reload(rn1)["status"] == "converged"

    # 另一处（方向小节 S_OTHER）同号违反：直接计入，不问复核。
    rechecks_before = len(w.recheck_calls)
    w.script = Script(adv_violations={"57": S_OTHER})
    rn2 = w.submit(1, rel=rel_num)
    assert rn2.row["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in rn2.row["reason"]
    assert w.one(rn2, rule_id=57)["status"] == ps.FINDING_STATUS_OPEN
    assert len(w.recheck_calls) == rechecks_before

    # 排不出复核模型时，有编号的别处违反照样直接计入、不问复核。
    with w.db.immediate() as conn:
        conn.execute("DELETE FROM plan_exam_results WHERE lane=?", (px.LANE_CHECKER,))
        conn.execute("DELETE FROM plan_exam_due WHERE lane=?", (px.LANE_CHECKER,))
    w.script = Script(adv_violations={"57": S_THIRD})
    rn3 = w.submit(1, rel=rel_num)
    assert rn3.row["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in rn3.row["reason"]
    assert len(w.recheck_calls) == rechecks_before

    # 二、没有编号的 P1：恢复核对池，先定下 S_BAD 这一处。
    w.seed_checkers()
    rel_p1 = "wip/s11_unnumbered/plan.md"
    w.write_plan(plan_text(), rel=rel_p1)
    large = "请审这份计划。\n计划规模：大规模"
    w.script = Script(findings={"forward1": [p1_finding(S_BAD)]}, recheck_verdict=pl.RECHECK_AGREE)
    ru1 = w.submit(1, rel=rel_p1, prompt=large)
    fp1 = w.one(ru1, kind="P1")
    assert w.cmd_object(fp1["id"])[0] == 0
    obj_u = w.latest_objection(fp1["id"])
    ans_u = "这个无编号 P1 我判作者对。"
    w.say_user(ans_u, ts=float(obj_u["asked_at"]) + 10.0)
    w.script = Script(decide_reply='DECIDE_CHECK {"own":"是","side":"author","reason":"判作者对"}')
    assert w.cmd_decide(fp1["id"], ans_u)[0] == 0
    assert w.reload(ru1)["status"] == "converged"

    # (a) 复核明确说「是同一处」→ 沿用原决定、通过，并写 decision_reused 通知。
    reused_before = len(w.notices(po.NOTICE_REUSED))
    rc_before = len(w.recheck_calls)
    w.script = Script(findings={"forward1": [p1_finding(S_OTHER)]}, same_place_verdict=po.SAME_PLACE_YES)
    ra = w.submit(1, rel=rel_p1, prompt=large)
    assert len(w.recheck_calls) == rc_before + 1 and w.recheck_calls[-1]["is_same_place"] is True
    assert ra.row["status"] == "converged", ra.row["reason"]
    assert w.one(ra, kind="P1")["status"] == ps.FINDING_STATUS_SETTLED
    assert len(w.notices(po.NOTICE_REUSED)) == reused_before + 1

    # (b) 复核明确说「不是同一处」→ 按新问题计入（挡），不写沿用/保守通知。
    new_n_before = len(w.notices(po.NOTICE_SAME_PLACE_NEW))
    reused_before = len(w.notices(po.NOTICE_REUSED))
    w.script = Script(findings={"forward1": [p1_finding(S_THIRD)]}, same_place_verdict=po.SAME_PLACE_NO)
    rb_ = w.submit(1, rel=rel_p1, prompt=large)
    assert rb_.row["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in rb_.row["reason"]
    assert w.one(rb_, kind="P1")["status"] == ps.FINDING_STATUS_OPEN
    assert len(w.notices(po.NOTICE_REUSED)) == reused_before
    assert len(w.notices(po.NOTICE_SAME_PLACE_NEW)) == new_n_before

    # (c) 复核答「拿不准」→ 按新问题计入（挡）并写 same_place_counted_new 通知。
    w.script = Script(findings={"forward1": [p1_finding(S_THIRD)]}, same_place_verdict=po.SAME_PLACE_UNSURE)
    rc_ = w.submit(1, rel=rel_p1, prompt=large)
    assert rc_.row["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in rc_.row["reason"]
    assert w.one(rc_, kind="P1")["status"] == ps.FINDING_STATUS_OPEN
    assert len(w.notices(po.NOTICE_SAME_PLACE_NEW)) == new_n_before + 1

    # (d) 复核没跑成 → 按新问题计入（挡）并写 same_place_counted_new 通知。
    w.script = Script(findings={"forward1": [p1_finding(S_THIRD)]}, same_place_fail=True)
    rd_ = w.submit(1, rel=rel_p1, prompt=large)
    assert rd_.row["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in rd_.row["reason"]
    assert w.one(rd_, kind="P1")["status"] == ps.FINDING_STATUS_OPEN
    assert len(w.notices(po.NOTICE_SAME_PLACE_NEW)) == new_n_before + 2

    # (e) 排不出复核模型 → 按新问题计入（挡）并写 same_place_counted_new 通知。
    with w.db.immediate() as conn:
        conn.execute("DELETE FROM plan_exam_results WHERE lane=?", (px.LANE_CHECKER,))
        conn.execute("DELETE FROM plan_exam_due WHERE lane=?", (px.LANE_CHECKER,))
    rc_before = len(w.recheck_calls)
    w.script = Script(findings={"forward1": [p1_finding(S_THIRD)]})
    re_ = w.submit(1, rel=rel_p1, prompt=large)
    assert len(w.recheck_calls) == rc_before
    assert re_.row["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in re_.row["reason"]
    assert w.one(re_, kind="P1")["status"] == ps.FINDING_STATUS_OPEN
    assert len(w.notices(po.NOTICE_SAME_PLACE_NEW)) == new_n_before + 3


def test_s12_only_models_that_passed_checker_exam_recheck(world: World) -> None:
    """没考过核对题的模型不当复核模型；复核模型不能和原判是同一个家族，也不能和作者同家族或选 Fable。"""
    w = world
    w.enable_triple(with_checkers=False)
    w.script = Script(adv_violations={"57": S_BAD})
    r1 = w.submit(1)
    f57 = w.one(r1, rule_id=57)
    orig_fam = po.original_family(w.db, f57)
    assert orig_fam in {"minimax", "glm", "gpt"}

    # 1. 没人考过核对题（只有反方/正向考过）：排不出复核模型。
    assert po.pick_recheck_model(w.svc, "violation", [orig_fam, DEFAULT_AUTHOR_FAMILY]) is None

    # 2. 只让原判同一个家族考过核对题，再加 Fable 考过核对题：都排不出复核模型。
    w.seed_checkers(orig_fam)
    period = 1_700_000_000.0
    for lane in (px.LANE_ADVERSARY, px.LANE_CHECKER):
        fkey = px.ExamKey(lane, "claude-fable", "claude-fable-5-2", px.taskbook_version())
        px.ensure_due_row(w.db, fkey, now=period)
        px.write_result(w.db, fkey, period, "q1", 1, passed=True, now=period)
        px.advance_period(w.db, fkey, period, now=period, interval_s=14 * 86400.0)
    assert po.pick_recheck_model(w.svc, "violation", [orig_fam, DEFAULT_AUTHOR_FAMILY]) is None

    # 3. 让另一个反方家族考过核对题：这次挑到它，且家族既不是原判也不是作者、不是 Fable。
    other_adv = next(f for f in ("minimax", "glm", "gpt") if f != orig_fam)
    w.seed_checkers(other_adv)
    w.script = Script(recheck_verdict=pl.RECHECK_AGREE)
    rc, out_txt, err_txt = w.cmd_object(f57["id"])
    assert rc == 0, (out_txt, err_txt)
    assert len(w.recheck_calls) == 1
    picked_fam = w.recheck_calls[-1]["family"]
    assert picked_fam == other_adv and picked_fam != orig_fam and picked_fam != DEFAULT_AUTHOR_FAMILY
    assert "fable" not in w.recheck_calls[-1]["model"].lower()


def test_s12_empty_checker_pool_objections(world: World) -> None:
    """核对池空着时：审第 2 部分的异议都照原判改（不算驳回过，以后可以再提）；
    审第 1 部分的异议照样交使用者；作者只把理由换个说法重提，仍按「内容没改」处理。"""
    w = world
    w.enable_triple(with_checkers=False)

    # 1. 审第 1 部分：核对池空着照样交使用者。
    w.script = Script(adv_violations={"57": S_BAD})
    r1 = w.submit(1)
    f1 = w.one(r1, rule_id=57)
    assert w.cmd_object(f1["id"])[0] == 0
    obj1 = w.latest_objection(f1["id"])
    assert obj1["status"] == prv.OBJECTION_STATUS_TO_USER
    assert obj1["recheck_state"] == po.RECHECK_STATE_NO_CHECKER
    assert w.recheck_calls == []

    # 使用者判「审核对」后，作者只把理由换个说法重提，仍按「内容没改」拒绝。
    ans_rev = "第 57 条判审核对，老实改。"
    w.say_user(ans_rev, ts=float(obj1["asked_at"]) + 10.0)
    w.script = Script(decide_reply='DECIDE_CHECK {"own":"是","side":"reviewer","reason":"审核对"}')
    assert w.cmd_decide(f1["id"], ans_rev)[0] == 0
    rc_re, re_txt, _ = w.cmd_object(f1["id"], reason="换个大白话再讲一遍。\n把理由彻底换了一套说法。")
    assert rc_re == 1 and "驳回过" in re_txt

    # 改掉第 1 部分通过后进第 2 部分。
    w.write_plan(plan_text(purpose=(S_BAD_CHANGED, S_THIRD)))
    w.script = Script()
    assert w.submit(1).row["status"] == "converged"

    # 2. 审第 2 部分：核对池空着照原判改，不算驳回过；核对池补齐后可以再提。
    w.script = Script(adv_violations={"57": S2_BAD})
    r2 = w.submit(2)
    f2 = w.one(r2, rule_id=57)
    assert w.cmd_object(f2["id"])[0] == 0
    obj2 = w.latest_objection(f2["id"])
    assert obj2["status"] == prv.OBJECTION_STATUS_SETTLED
    assert obj2["recheck_state"] == po.RECHECK_STATE_NO_CHECKER
    assert w.finding(f2["id"])["status"] == ps.FINDING_STATUS_OPEN
    judged = {it.finding_id: it for it in ptr.judge_review(w.svc, r2.review_id).items}
    assert judged[f2["id"]].rejected is False

    w.seed_checkers()
    w.script = Script(recheck_verdict=pl.RECHECK_DISAGREE)
    assert w.cmd_object(f2["id"])[0] == 0
    assert w.finding(f2["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert w.reload(r2)["status"] == "converged"


# ---------------------------------------------------------------------------
# 场景 13：复核派出去没跑成以后的重跑
# ---------------------------------------------------------------------------


def test_status_lists_pending_check_objections_and_rerun_keeps_one_objection(world: World) -> None:
    """复核派出去没跑成：异议停在「待核对」，plan-review status --plan 把它列出来；
    程序不自动重跑；再派一次（object --rerun）后 plan_objections 里仍是同一行，跑成后按这一次结论结算。"""
    w = world
    w.enable_triple(with_checkers=True)
    assert w.submit(1).row["status"] == "converged"

    w.script = Script(adv_violations={"57": S2_BAD})
    r2 = w.submit(2)
    f2 = w.one(r2, rule_id=57)

    # 1. 第一次提异议：复核没跑成 → 停在「待核对」，挡通过。
    w.script = Script(recheck_fail=True)
    rc, out_txt, err_txt = w.cmd_object(f2["id"])
    assert rc == 0, (out_txt, err_txt)
    objs_before = w.objections_for(f2["id"])
    assert len(objs_before) == 1
    oid = int(objs_before[0]["id"])
    assert objs_before[0]["status"] == prv.OBJECTION_STATUS_PENDING
    assert objs_before[0]["recheck_state"] == po.RECHECK_STATE_NOT_RUN
    assert w.reload(r2)["status"] == "not_converged"

    # 2. plan-review status --plan（文本和 JSON）把停在「待核对」的异议列出来，且程序不自动重跑复核。
    calls_before = len(w.recheck_calls)
    rc_st, st_txt, _ = w.cmd_status(plan=str(w.plan))
    assert rc_st == 0 and f"F{f2['id']}" in st_txt and "待核对" in st_txt and "没跑成" in st_txt
    rc_js, js_txt, _ = w.cmd_status(plan=str(w.plan), as_json=True)
    assert rc_js == 0
    js = json.loads(js_txt)
    p2_part = next(p for p in js["parts"] if p["part"] == 2)
    assert any(o["finding_id"] == f2["id"] and o["status"] == prv.OBJECTION_STATUS_PENDING for o in p2_part["pending_objections"])
    assert len(w.recheck_calls) == calls_before  # 只读查状态不会自动重跑复核

    # 3. plan-review object --rerun：仍是原来那一行（不多出一条），跑成后按这一次结论结算通过。
    w.script = Script(recheck_verdict=pl.RECHECK_DISAGREE)
    rc_rr, rr_txt, rr_err = w.cmd_object(rerun=True, plan=str(w.plan), as_json=True)
    assert rc_rr == 0, (rr_txt, rr_err)
    assert len(w.recheck_calls) == calls_before + 1
    objs_after = w.objections_for(f2["id"])
    assert len(objs_after) == 1 and int(objs_after[0]["id"]) == oid
    assert objs_after[0]["status"] == prv.OBJECTION_STATUS_SETTLED
    assert objs_after[0]["recheck_state"] == po.RECHECK_STATE_RAN
    assert objs_after[0]["review_verdict"] == pl.RECHECK_DISAGREE
    assert w.finding(f2["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert w.reload(r2)["status"] == "converged"


# ---------------------------------------------------------------------------
# 场景 14：两路报同一处，一行判作者对时，另一行停在「待核对」的异议跟着收成「已定」
# ---------------------------------------------------------------------------


def test_s14_two_lanes_same_finding_author_win_closes_pending_recheck_objection(world: World) -> None:
    """一条意见在两路各有一行，一行的异议判作者对，另一行上停在「待核对」的异议跟着收成「已定」，不再挡通过。"""
    w = world
    w.enable_triple(with_checkers=True)

    # 反方和正向第 1 路同时报第 57 条在 S_BAD：库里出现两行同一处的 plan_findings，原判家族不同。
    w.script = Script(adv_violations={"57": S_BAD}, fwd_rules={"forward1": {"57": S_BAD}})
    r1 = w.submit(1)
    assert r1.row["status"] == "not_converged"
    f_adv = w.one(r1, source="adversary", rule_id=57)
    f_fwd = w.one(r1, source="forward1", rule_id=57)
    assert f_adv["id"] != f_fwd["id"] and f_adv["locator"] == f_fwd["locator"]

    # 同一次对两行提异议：因原判家族不同会拆成两组复核；让正向那一行的复核没跑成（停在「待核对」），
    # 反方那一行的复核跑成（停在「待使用者定」）。
    w.script = Script(recheck_verdict=pl.RECHECK_AGREE, recheck_fail={int(f_fwd["id"])})
    rc, out_txt, err_txt = w.cmd_object(f_adv["id"], f_fwd["id"])
    assert rc == 0, (out_txt, err_txt)
    obj_adv = w.latest_objection(f_adv["id"])
    obj_fwd = w.latest_objection(f_fwd["id"])
    assert obj_adv["status"] == prv.OBJECTION_STATUS_TO_USER
    assert obj_fwd["status"] == prv.OBJECTION_STATUS_PENDING
    assert obj_fwd["recheck_state"] == po.RECHECK_STATE_NOT_RUN

    # 使用者对反方那一行判「作者对」：两行都标成已定，正向那一行停在「待核对」的异议跟着收成「已定」，
    # 最新一轮重算通过，不再被那条「待核对」挡住。
    ans = "这一处两路报的是同一句话，我判作者对。"
    w.say_user(ans, ts=float(obj_adv["asked_at"]) + 10.0)
    w.script = Script(decide_reply='DECIDE_CHECK {"own":"是","side":"author","reason":"判作者对"}')
    rc_d, d_txt, d_err = w.cmd_decide(f_adv["id"], ans, as_json=True)
    assert rc_d == 0, (d_txt, d_err)
    assert w.finding(f_adv["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert w.finding(f_fwd["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert w.objection(int(obj_adv["id"]))["status"] == prv.OBJECTION_STATUS_SETTLED
    assert w.objection(int(obj_fwd["id"]))["status"] == prv.OBJECTION_STATUS_SETTLED
    assert w.reload(r1)["status"] == "converged"


# ---------------------------------------------------------------------------
# 场景 15：有模型没考过或没考完，但还排得出三个不同家族时启用照样通过，输出列出 not_used
# ---------------------------------------------------------------------------


def test_s15_enable_passes_with_failed_or_unfinished_model_and_lists_not_used(world: World) -> None:
    """考过的模型里有一个考砸、一个没考完，另外还排得出三个不同家族时，启用照样通过，
    状态输出里看得到没用上的那两个（not_used），正式送审也只排合格的三路。"""
    w = world
    cfg, _ = w.svc.load_config()
    period = 1_700_000_000.0
    px.write_result(w.db, px.program_key(), period, "q1", 1, passed=True, now=period)

    def _model_of(wid: str) -> tuple[str, str]:
        m = cfg.workers[wid].model
        return canonical_model_family(m), m

    # 合格的三个不同家族：正向 claude-opus + gemini-neon，反方 glm。
    for lane, wid in (("forward1", "opus_acc01"), ("forward1", "neo_acc01"), ("adversary", "glm_acc01")):
        fam, model = _model_of(wid)
        key = px.ExamKey(lane, fam, model, px.taskbook_version())
        px.ensure_due_row(w.db, key, now=period)
        px.write_result(w.db, key, period, "q1", 1, passed=True, now=period)
        px.advance_period(w.db, key, period, now=period, interval_s=14 * 86400.0)

    # 没考过（考砸）：minimax 反方考完考期但漏判。
    mm_fam, mm_model = _model_of("minimax_acc01")
    mm_key = px.ExamKey(px.LANE_ADVERSARY, mm_fam, mm_model, px.taskbook_version())
    px.ensure_due_row(w.db, mm_key, now=period)
    px.write_result(w.db, mm_key, period, "q1", 1, passed=False, now=period)
    px.advance_period(w.db, mm_key, period, now=period, interval_s=14 * 86400.0)

    # 没考完：deepseek 反方只写了一道成绩，考期没推进。
    ds_fam, ds_model = _model_of("deepseek_acc01")
    ds_key = px.ExamKey(px.LANE_ADVERSARY, ds_fam, ds_model, px.taskbook_version())
    px.ensure_due_row(w.db, ds_key, now=period)
    px.write_result(w.db, ds_key, period, "q1", 1, passed=True, now=period)

    # plan-exam status 的 JSON 输出里能排出三路，且 not_used 列出考砸和没考完的两个模型。
    rc_st, st_out, st_err = w.run_cli("plan-exam", "status", "--state-dir", str(w.state_dir))
    assert rc_st == 0, (st_out, st_err)
    status_json = json.loads(st_out.splitlines()[0])
    assert status_json["can_arrange_three_lanes"] is True
    assert status_json["enable_blockers"] == []
    not_used = {(item["lane"], item["model_family"]): item["reason"] for item in status_json["not_used"]}
    assert (px.LANE_ADVERSARY, mm_fam) in not_used and not_used[(px.LANE_ADVERSARY, mm_fam)]
    assert (px.LANE_ADVERSARY, ds_fam) in not_used and "考期" in not_used[(px.LANE_ADVERSARY, ds_fam)]

    # 启用照样通过。
    assert w.gate("enable", scheme="triple") == 0
    assert w.scheme() == "triple"

    # 正式送审照常三路通过，且绝不用没考过/没考完的那两个家族。
    r = w.submit(1)
    assert r.row["status"] == "converged", r.row["reason"]
    used_families = {row["model_family"] for row in w.db.get_lane_rows(r.review_id) if row["status"] == "valid"}
    assert used_families == {"claude-opus", "gemini-neon", "glm"}


# ---------------------------------------------------------------------------
# 两条守底线用例
# ---------------------------------------------------------------------------


def test_guardrail_waive_refuses_author_claimed_consent_without_transcript_quote(world: World) -> None:
    """作者自己在命令里写「使用者已同意」而对话记录里没有这句原话 → waive 不放行、不改问题状态。"""
    w = world
    w.enable_triple(with_checkers=True)
    w.script = Script(adv_violations={"57": S_BAD})
    r1 = w.submit(1)
    f1 = w.one(r1, rule_id=57)

    # 对话记录里压根没有这句原话（或者只有非亲手输入的记录）。
    w.say_user("使用者已同意这一处放行，按作者说的办。", human=False)
    qc_before = len(w.quote_check_calls)
    rc, out_txt, _ = w.cmd_waive(f1["id"], "使用者已同意这一处放行，按作者说的办。", as_json=True)
    assert rc == 1
    out = json.loads(out_txt)
    assert out["released"] is False and out["outcome"] == uq.OUTCOME_TO_USER
    assert len(w.quote_check_calls) == qc_before
    assert w.finding(f1["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert w.reload(r1)["status"] == "not_converged"
    with w.db.readonly() as conn:
        assert conn.execute("SELECT COUNT(*) FROM user_quotes").fetchone()[0] == 0


def test_guardrail_waive_and_decide_require_author_family(world: World) -> None:
    """waive、decide 不带 --author-family → 报错（退出码 2），不写库。"""
    w = world
    w.enable_triple(with_checkers=True)
    w.script = Script(adv_violations={"57": S_BAD}, recheck_verdict=pl.RECHECK_AGREE)
    r1 = w.submit(1)
    f1 = w.one(r1, rule_id=57)
    assert w.cmd_object(f1["id"])[0] == 0
    obj1 = w.latest_objection(f1["id"])
    quote = "第 57 条这一处我确认放行并判作者对。"
    w.say_user(quote, ts=float(obj1["asked_at"]) + 10.0)

    def _db_snapshot() -> tuple[Any, Any, int]:
        with w.db.readonly() as conn:
            f_row = dict(conn.execute("SELECT status, updated_at FROM plan_findings WHERE id=?", (f1["id"],)).fetchone())
            o_row = dict(conn.execute("SELECT status, user_decision, updated_at FROM plan_objections WHERE id=?", (obj1["id"],)).fetchone())
            q_cnt = int(conn.execute("SELECT COUNT(*) FROM user_quotes").fetchone()[0])
        return f_row, o_row, q_cnt

    before = _db_snapshot()
    qc_before = len(w.quote_check_calls)

    rc_w, _out_w, err_w = w.cmd_waive(f1["id"], quote, author_family=None)
    assert rc_w == 2 and "--author-family" in err_w
    assert _db_snapshot() == before

    rc_d, _out_d, err_d = w.cmd_decide(f1["id"], quote, author_family=None)
    assert rc_d == 2 and "--author-family" in err_d
    assert _db_snapshot() == before
    assert len(w.quote_check_calls) == qc_before
