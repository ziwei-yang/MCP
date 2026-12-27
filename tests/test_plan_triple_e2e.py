"""T24：整体验收。

走的是真的送审入口、分路、起子任务、分批和补答、判定、写库、合入检查，以及真实的
`plan-review object / decide / waive / continue / status` 命令；只有模型是假的。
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
import test_plan_triple as _t10

from agent_broker import cli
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
S_FILENAME = "这里提到了 plan.md:12 这个位置。"
S2_OTHER = "第二部分的正文写在这里一共有两句话。"
S2_BAD = "实现的时候先建表再写数据就可以了。"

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

LEGACY_OK = "看起来没问题。\nPLAN_REVIEW_RESULT P0=0 P1=0 P2=0 同类问题=有 根源消灭=不适用 多做=没有"
LEGACY_P1 = "有一处 P1。\nPLAN_REVIEW_RESULT P0=0 P1=1 P2=0 同类问题=有 根源消灭=不适用 多做=没有"
END_LINE = "<!-- plan-part1-end -->\n"

# 记进能用名单的模型家族：正向三家（多一家备着换），反方三家；核对题谁都没考（不影响核对池）。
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
    # 没跑成的 worker → 错误码
    fail: dict[str, str] = field(default_factory=dict)
    # 两路、单路审核的回答
    legacy_reply: str = LEGACY_OK
    # 两路每次要作答之前调一下（用来在两路跑到一半时做点什么）
    on_legacy_reply: Callable[[], None] | None = None
    # 每次有一路要作答之前调一下（用来在三路跑到一半时做点什么）
    on_lane_reply: Callable[["Current"], None] | None = None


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
        monkeypatch.setattr(cli, "BrokerService", lambda *a, **kw: self.svc)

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
        """T32e：启用多路正反审核不再依赖考试成绩或能用名单。"""
        return

    def seed_checkers(self, *families: str) -> None:
        """T32e：不再维护能用名单与核对题成绩。"""
        del families
        return

    def clear_approved(self) -> None:
        """T32e：已撤掉 approved_models.json 能用名单。"""
        return

    def enable_triple(self, *, with_checkers: bool = False) -> None:
        """启用多路正反审核：规则库完整且检查表已定稿即可直接打开。"""
        del with_checkers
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
        as_json: bool = False,
    ) -> tuple[int, str, str]:
        argv = ["plan-review", "object", "--state-dir", str(self.state_dir)]
        rfile = self.tmp / f"reason_{next(_MSG_SEQ)}.md"
        rfile.write_text(reason, encoding="utf-8")
        for fid in finding_ids:
            argv.extend(["--finding", str(fid)])
        argv.extend(["--reason-file", str(rfile)])
        if as_json:
            argv.append("--json")
        return self.run_cli(*argv)

    def cmd_decide(
        self,
        finding_id: int,
        quote: str | None = None,
        *,
        decision: str | None = "author",
        rule_gap: bool = False,
        source: str | None = None,
        as_json: bool = False,
    ) -> tuple[int, str, str]:
        argv = ["plan-review", "decide", "--finding", str(finding_id), "--state-dir", str(self.state_dir)]
        if decision is not None:
            argv.extend(["--decision", decision])
        if rule_gap:
            argv.append("--rule-gap")
        if quote is not None:
            argv.extend(["--quote", quote])
        if source is not None:
            argv.extend(["--source", source])
        if as_json:
            argv.append("--json")
        return self.run_cli(*argv)

    def cmd_waive(
        self,
        finding_id: int,
        quote: str,
        *,
        source: str | None = None,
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
        if source is not None:
            argv.extend(["--source", source])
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

    def model_reply(self, worker_id: str, prompt: str) -> dict[str, Any]:
        cur = self.current
        lane = cur.lane if cur is not None else ""
        self.prompts.append((lane, worker_id, prompt))
        if worker_id in self.script.fail:
            return {"ok": False, "summary": "这一路没跑成", "error_code": self.script.fail[worker_id]}
        if cur is None or not lane:
            if self.script.on_legacy_reply is not None:
                self.script.on_legacy_reply()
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
    → 点名单模型再审一次且没跑成 → 第 2 部分走两路（带着第 1 部分留下的实现问题）→ 合入检查放行。"""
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

    # 3. 真实命令：作者对第 57 条提异议，直接交使用者定；这一轮的状态和轮次都不变。
    w.script = Script()
    rc, out_txt, err_txt = w.cmd_object(violation["id"], as_json=True)
    assert rc == 0, (out_txt, err_txt)
    obj1 = w.latest_objection(violation["id"])
    assert obj1["status"] == prv.OBJECTION_STATUS_TO_USER
    assert obj1["review_verdict"] is None
    assert w.finding(violation["id"])["status"] == ps.FINDING_STATUS_TO_USER
    row = w.reload(r1)
    assert (row["status"], row["round_no"]) == ("not_converged", 1)
    assert w.part_state(1) == prv.PART_STATE_NOT_PASSED
    assert w.apply(tid, sha) == "part1_not_converged"

    # 4. 真实命令：使用者判「作者对」→ decide 直接登记并重算同一轮，不重跑三路、不加轮次 → 通过。
    user_ans = "第 57 条这一处我判作者对，理由成立。"
    ran = len(w.spawned)
    rc, out_txt, err_txt = w.cmd_decide(violation["id"], user_ans, decision="author", as_json=True)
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

    # 6. 第 2 部分走两路：没有反方，两路都收到第 1 部分留下的实现问题；有一轮没收敛，合入拦着。
    w.script = Script(legacy_reply=LEGACY_P1)
    r3 = w.submit(2)
    assert w.child_errors == []
    assert (r3.row["scheme"], r3.row["status"]) == ("legacy", "not_converged"), r3.row["reason"]
    assert "dual_review" in r3.summary and "triple_review" not in r3.summary
    assert [lane for lane, _wid, _turn in r3.spawned] == ["", ""]
    assert len(r3.prompts) == 2
    for _lane, _wid, prompt in r3.prompts:
        assert f"- Q{question['id']}：" in prompt and "不许报成 P0、P1，降为 P2" in prompt
        assert "IMPL_CHECK" not in prompt and "反方" not in prompt
    # 两路不写三路的表，也不数三路的轮次。
    assert w.findings(r3) == [] and w.db.get_lane_rows(r3.review_id) == []
    assert r3.row["round_no"] is None and not r3.row["counts_round"]
    assert w.apply(tid, sha) == "review_not_converged"

    # 7. 第 2 部分再审一轮，两路收敛。
    w.script = Script()
    r3 = w.submit(2)
    assert (r3.row["scheme"], r3.row["status"]) == ("legacy", "converged"), r3.row["reason"]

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
    """这一轮按开跑时的办法收尾，下一轮走两路；再打开，所有计划的第 1 部分都回到三路。"""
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

    # 下一轮走两路，不做程序检查。
    w.script = Script()
    r2 = w.submit(1)
    assert r2.row["scheme"] != "triple" and r2.row["status"] == "converged"
    assert "dual_review" in r2.summary and "triple_review" not in r2.summary
    assert {lane for lane, _wid, _turn in r2.spawned} == {""}

    # 关着期间才第一次送审的另一份计划。
    w.write_plan(plan_text(), rel="wip/b/plan.md")
    rb1 = w.submit(1, rel="wip/b/plan.md")
    assert rb1.row["scheme"] != "triple" and "dual_review" in rb1.summary

    # 再次打开：不分新旧计划，两份的第 1 部分都走三路。
    assert w.gate("set-scheme", scheme="triple") == 0
    r3 = w.submit(1)
    assert r3.row["scheme"] == "triple" and "triple_review" in r3.summary
    rb2 = w.submit(1, rel="wip/b/plan.md")
    assert rb2.row["scheme"] == "triple" and "triple_review" in rb2.summary


def test_s3_before_enable_both_parts_run_dual(world: World) -> None:
    """启用前（标记 legacy）：第 1、2 部分都走两路，照旧能合入。"""
    w = world
    tid, sha = w.write_task()
    for part in (1, 2):
        r = w.submit(part)
        assert (r.row["scheme"], r.row["status"]) == ("legacy", "converged")
        assert "dual_review" in r.summary and "plan_precheck" not in r.result["create"]
    assert w.apply(tid, sha) == "applied"


# ---------------------------------------------------------------------------
# 场景 9：审第 1 部分的异议等使用者定
# ---------------------------------------------------------------------------


def test_s9_part1_objection_waiting_for_user(world: World) -> None:
    """等使用者期间：这一轮的状态和轮次都不变，新的送审照常收、照常算一轮，第 2 部分不收，
    合入照拦；使用者只定 v1 时只改 v1，不连带改等待期间新报的 v2；对 v2 带着原话再登记后最新一轮重算通过。"""
    w = world
    w.enable_triple(with_checkers=True)
    tid, sha = w.write_task()
    w.script = Script(adv_violations={"57": S_BAD})
    r1 = w.submit(1)
    assert (r1.row["status"], r1.row["round_no"]) == ("not_converged", 1)
    v1 = w.one(r1, kind=pl.KIND_VIOLATION)

    # 真实命令：提异议直接交使用者定。
    w.script = Script(adv_violations={"57": S_BAD})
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

    # 真实命令：使用者只判 v1「作者对」——只改 v1，不连带改等待期间新报的 v2。
    ans = "这一条我看了，作者说的有道理，判作者对。"
    ran = len(w.spawned)
    rc, out_txt, err_txt = w.cmd_decide(v1["id"], ans, decision="author", as_json=True)
    assert rc == 0, (out_txt, err_txt)
    rejudge = json.loads(out_txt)["rejudge"]
    out = rejudge["result"]
    assert w.finding(v1["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert w.finding(v2["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert w.objection(oid)["status"] == prv.OBJECTION_STATUS_SETTLED
    # v2 仍是未处理，所以最新一轮重算后仍不通过。
    assert rejudge["called"] is True and out["rejudged"] is True and out["passed"] is False and out["review_id"] == r2.review_id
    assert len(w.spawned) == ran
    assert w.reload(r1)["status"] == "not_converged"
    assert w.reload(r2)["status"] == "not_converged"

    # 主会话带着同一句原话对新的问题 ID（v2）再登记一次：最新一轮重算通过，不重跑、不加轮次。
    rc_w, w_txt, w_err = w.cmd_waive(v2["id"], ans, as_json=True)
    assert rc_w == 0, (w_txt, w_err)
    w_rejudge = json.loads(w_txt)["rejudge"]
    assert w_rejudge["called"] is True and w_rejudge["result"]["passed"] is True
    assert len(w.spawned) == ran
    row2 = w.reload(r2)
    assert (row2["status"], row2["converged"], row2["round_no"]) == ("converged", 1, 2)
    assert w.part_state(1) == prv.PART_STATE_PASSED
    # 未处理清单里不再有这一条。
    got = w.svc.get_result(r2.task_id, 1)
    assert not got.get("open_findings")


def test_s9_no_rejudge_when_file_changed_and_next_round_is_new(world: World) -> None:
    """文件在那一轮之后改过：不重算；下一轮审核方再报是新的一条，不自动沿用，需要带着原话对新 ID 再登记。"""
    w = world
    w.enable_triple(with_checkers=True)
    w.script = Script(adv_violations={"57": S_BAD})
    r1 = w.submit(1)
    v1 = w.one(r1, kind=pl.KIND_VIOLATION)
    rc, out_txt, err_txt = w.cmd_object(v1["id"])
    assert rc == 0, (out_txt, err_txt)
    # 等使用者期间，作者改了别的一句（有异议的那一句没动）。
    w.write_plan(plan_text(purpose=(S_BAD, S_THIRD_CHANGED)))
    assert w.part_state(1) == prv.PART_STATE_CHANGED

    ans = "这一条我判作者对，别处改的照下轮审。"
    w.script = Script(adv_violations={"57": S_BAD})
    rc, out_txt, err_txt = w.cmd_decide(v1["id"], ans, decision="author", as_json=True)
    assert rc == 0, (out_txt, err_txt)
    out = json.loads(out_txt)["rejudge"]
    assert out["called"] is False and "改过" in out["why"]
    assert w.reload(r1)["status"] == "not_converged"
    assert w.finding(v1["id"])["status"] == ps.FINDING_STATUS_SETTLED

    # 下一轮：反方又报了同一句，不自动沿用 → 仍未通过，带着原话对新 ID 登记后才通过。
    r2 = w.submit(1)
    assert r2.row["status"] == "not_converged", r2.row["reason"]
    v2 = w.one(r2, kind=pl.KIND_VIOLATION)
    assert v2["status"] == ps.FINDING_STATUS_OPEN
    rc_w, w_txt, w_err = w.cmd_waive(v2["id"], ans, as_json=True)
    assert rc_w == 0, (w_txt, w_err)
    assert w.reload(r2)["status"] == "converged"


# ---------------------------------------------------------------------------
# 场景 10：提一条异议不能绕过轮次上限
# ---------------------------------------------------------------------------


def test_s10_objection_cannot_bypass_stop(world: World) -> None:
    w = world
    w.enable_triple(with_checkers=True)
    w.script = Script(adv_violations={"57": S_BAD})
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

    # 计数不会因为提了异议退回去：第 2 轮照常没通过；第 3 轮起看收敛趋势（P33），
    # 这一轮没通过的条数和上一轮持平（都是 1 条），没有变少 → 停下找使用者。
    r2 = w.submit(1)
    assert (r2.row["status"], r2.row["round_no"]) == ("not_converged", 2)
    r3 = w.submit(1)
    assert (r3.row["status"], r3.row["round_no"]) == ("needs_user", 3)
    assert "没有变少" in str(r3.row["user_notice"])
    assert any(n["kind"] == uq.NOTICE_KIND_ROUND_CAP for n in w.db.list_plan_notices())

    # 真实命令：使用者判「审核对」——这一轮本来就是没通过，什么都不用改（只刷新理由）。
    ans = "这一处审核判得对，按审核意见改掉。"
    w.script = Script(adv_violations={"57": S_BAD})
    rc, out_txt, err_txt = w.cmd_decide(v1["id"], ans, decision="reviewer", as_json=True)
    assert rc == 0, (out_txt, err_txt)
    dec = json.loads(out_txt)
    assert dec["rejudge"]["called"] is True and dec["rejudge"]["result"]["passed"] is False
    row3 = w.reload(r3)
    assert (row3["status"], row3["converged"], row3["round_no"]) == ("needs_user", 0, 3)
    assert w.finding(v1["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert w.part_state(1) == prv.PART_STATE_NOT_PASSED

    # 停下以后照常不收新的送审，不派模型。
    r4 = w.submit(1)
    assert r4.spawned == [] and r4.row["status"] == "needs_user"
    assert "停下等使用者定" in r4.row["reason"]

    # 真实命令：T32c 允许重提异议，但提异议照样换不来新的一轮。
    v3 = w.one(r3, kind=pl.KIND_VIOLATION)
    rc_again, out_again, _ = w.cmd_object(v3["id"])
    assert rc_again == 0, out_again
    r5 = w.submit(1)
    assert r5.spawned == [] and r5.row["status"] == "needs_user"
    assert w.reload(r3)["round_no"] == 3


# ---------------------------------------------------------------------------
# 场景 12：无需考试成绩与能用名单即可启用多路正反审核（T32e）
# ---------------------------------------------------------------------------


def test_s12_enable_passes_without_exam_or_approved_models(world: World) -> None:
    w = world
    # 规则库可读且检查表已定稿，不考任何题、不建能用名单就能直接启用。
    assert w.gate("enable", scheme="triple") == 0
    assert w.scheme() == "triple"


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
#
# 追加两条（2026-12-27「手动刷新绕开出错后的歇息时间」那次改动）：探针的跨进程租约是
# 4.1.1 早就定下的既有机制，这次只是给它的申请加一个「手动刷新可以忽略歇息窗口」的参数，
# 并且只读地查一次租约/歇息的截止时间——没有新增任何互斥、文件锁或线程锁。下面两行是对
# 既有机制的引用，不是新加的锁。
KNOWN_NOT_A_LOCK = frozenset(
    {
        (
            "src/agent_broker/plan_text.py",
            '"py|pyi|pyc|ipynb|md|markdown|rst|yaml|yml|json|jsonl|toml|ini|cfg|conf|env|lock|"',
        ),
        (
            "src/agent_broker/db.py",
            '"SELECT lease_until, backoff_until FROM probe_leases WHERE account_id=?",',
        ),
        (
            "src/agent_broker/runner.py",
            "pseq = self.db.acquire_probe_lease(aid, lease_seconds=p_timeout + 2.0, ignore_backoff=force)",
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
# 场景 2：开关各种状态逐格验证，加上在途计划（6.2）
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
    """开关状态「总开关关」（即便 scheme 曾记成 triple）：送审两路、合入不拦、
    状态查询显示关闭、旧 MCP 固定行照旧、规则编号与贴正文不受影响。"""
    w = World(tmp_path / "w", monkeypatch)
    w.enable_triple()
    assert w.gate("disable") == 0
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

    # 定期考试已删除，不建到期表行。
    with w.db.readonly() as conn:
        assert conn.execute("SELECT COUNT(*) FROM plan_exam_due").fetchone()[0] == 0

    _assert_rule_numbering_and_pasting(w, tmp_path, monkeypatch, "disabled")


def test_s2_col_flag_off_legacy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """并存表第 1 列「标记关着」（总开关开着、方案是 legacy）：逐格验证。"""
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

    # 定期考试已删除，不建到期表行。
    with w.db.readonly() as conn:
        assert conn.execute("SELECT COUNT(*) FROM plan_exam_due").fetchone()[0] == 0

    _assert_rule_numbering_and_pasting(w, tmp_path, monkeypatch, "legacy")


def _enable_now(w: World) -> dict[str, Any]:
    """打开新审核，返回启用命令输出的 JSON（T32g 后不再含 part1_baseline）。"""
    w.seed_exams()
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert w.gate("enable", scheme="triple") == 0
    payload = json.loads(buf.getvalue())
    assert "part1_baseline" not in payload
    return payload


def test_s2_in_flight_1_both_parts_passed_before_enable(world: World) -> None:
    """状态 1：第 1、2 部分启用前都已通过，启用后直接合入放行，不用重审。"""
    w = world
    for part in (1, 2):
        assert w.submit(part).row["status"] == "converged"
    tid, sha = w.write_task()
    _enable_now(w)
    assert w.apply(tid, sha) == "applied"


def test_s2_in_flight_2_part1_passed_part2_under_review(world: World) -> None:
    """状态 2：第 1 部分启用前通过、第 2 部分正在审。跑到一半启用不影响这一轮；下一轮还是两路，审完放行。"""
    w = world
    assert w.submit(1).row["status"] == "converged"
    enabled: list[bool] = []

    def _open_once() -> None:
        if not enabled:
            enabled.append(True)
            _enable_now(w)

    w.script = Script(legacy_reply=LEGACY_P1, on_legacy_reply=_open_once)
    r1 = w.submit(2)
    assert enabled and w.scheme() == "triple"
    assert (r1.row["scheme"], r1.row["status"]) == ("legacy", "not_converged")
    w.script = Script()
    r2 = w.submit(2)
    assert (r2.row["scheme"], r2.row["status"]) == ("legacy", "converged")
    assert "dual_review" in r2.summary and [lane for lane, _w, _t in r2.spawned] == ["", ""]
    tid, sha = w.write_task()
    assert w.apply(tid, sha) == "applied"


def test_s2_in_flight_3_part1_never_reviewed(world: World) -> None:
    """状态 3（T32g 1A）：第 1 部分没审过、启用前已在做第 2 部分的老计划照旧放行：
    合入只查第 2 部分（未收敛仍拦 review_not_converged），第 2 部分照常送审两路并合入，不倒追第 1 部分。"""
    w = world
    w.script = Script(legacy_reply=LEGACY_P1)
    assert w.submit(2).row["status"] == "not_converged"
    w.script = Script()
    tid, sha = w.write_task()
    _enable_now(w)
    assert w.apply(tid, sha) == "review_not_converged"
    r2 = w.submit(2)
    assert (r2.row["scheme"], r2.row["status"]) == ("legacy", "converged")
    assert w.apply(tid, sha) == "applied"


@pytest.mark.parametrize("last_round_converges", [True, False])
def test_s2_in_flight_4_part1_under_review(world: World, last_round_converges: bool) -> None:
    """状态 4（T32g 1A）：第 1 部分审到一半。正在跑的两路照常跑完；未进 triple 前送第 2 部分和合入
    照旧放行；一旦主动送审第 1 部分进入 triple（轮次从 1 数）且未通过，再送第 2 部分与合入按新门禁拦。"""
    w = world
    w.script = Script(legacy_reply=LEGACY_P1)
    assert w.submit(1).row["status"] == "not_converged"
    enabled: list[bool] = []

    def _open_once() -> None:
        if not enabled:
            enabled.append(True)
            _enable_now(w)

    w.script = Script(legacy_reply=LEGACY_OK if last_round_converges else LEGACY_P1, on_legacy_reply=_open_once)
    r1 = w.submit(1)
    assert enabled and r1.row["scheme"] == "legacy"
    assert "dual_review" in r1.summary and "triple_review" not in r1.summary
    w.script = Script()
    if last_round_converges:
        assert w.part_state(1) == prv.PART_STATE_PASSED
        r2 = w.submit(2)
        assert (r2.row["scheme"], r2.row["status"]) == ("legacy", "converged")
        tid, sha = w.write_task()
        assert w.apply(tid, sha) == "applied"
    else:
        assert w.part_state(1) == prv.PART_STATE_NOT_PASSED
        # 尚未走过 scheme='triple' 审第 1 部分：1A 放行第 2 部分送审与合入。
        r2 = w.submit(2)
        assert (r2.row["scheme"], r2.row["status"]) == ("legacy", "converged")
        tid, sha = w.write_task()
        assert w.apply(tid, sha) == "applied"
        # 一旦主动送审第 1 部分进入 triple 且未通过，第 2 部分送审和合入按新门禁拦截，通过后放行。
        w.script = Script(adv_violations={"57": S_BAD})
        t1 = w.submit(1)
        assert (t1.row["scheme"], t1.row["status"], t1.row["round_no"]) == ("triple", "not_converged", 1)
        assert w.submit(2).row["status"] == "part1_not_passed"
        _apply._commit_all(w.code_repo)
        tid2, sha2 = w.write_task("print('after_triple_p1')\n")
        assert w.apply(tid2, sha2) == "part1_not_converged"
        w.script = Script()
        assert w.submit(1).row["status"] == "converged"
        assert w.apply(tid2, sha2) == "applied"


def test_unmarked_part1_converged_after_u0_then_part2_added_passes_after_enable(world: World) -> None:
    """在途 5：U0 之后、没有结束标记的第 1 部分两路收敛，再追加第 2 部分；启用后送审第 2 部分和合入都放行。"""
    w = world
    unmarked = plan_text().replace(END_LINE, "")
    body_end = unmarked[unmarked.index("<!-- plan-body-end"):]
    w.write_plan(unmarked.split("## 第 2 部分")[0] + body_end)
    r1 = w.submit(1)
    assert r1.row["status"] == "converged" and r1.row["part1_sha256"] is None
    w.write_plan(unmarked)
    _enable_now(w)
    r2 = w.submit(2)
    assert (r2.row["scheme"], r2.row["status"]) == ("legacy", "converged"), r2.row["reason"]
    tid, sha = w.write_task()
    assert w.apply(tid, sha) == "applied"


def test_s2_in_flight_6_refused_part2_does_not_void_converged_part2(world: World) -> None:
    """在途 6：第 2 部分启用前已收敛，启用后走过 triple 第 1 部分未通过时误送一次第 2 部分被退回；
    补审通过第 1 部分、正文没变时，原来那条第 2 部分收敛记录还算数。"""
    w = world
    r2 = w.submit(2)
    assert r2.row["status"] == "converged"
    _enable_now(w)
    w.script = Script(adv_violations={"57": S_BAD})
    assert w.submit(1).row["status"] == "not_converged"
    w.script = Script()
    assert w.submit(2).row["status"] == "part1_not_passed"
    assert w.submit(1).row["status"] == "converged"
    tid, sha = w.write_task()
    assert w.apply(tid, sha) == "applied"
    rc, txt, _ = w.cmd_status(plan=str(w.plan), as_json=True)
    part2 = json.loads(txt)["parts"][1]
    assert rc == 0 and (part2["state"], part2["verdict_review_id"]) == (prv.PART_STATE_PASSED, r2.review_id)


def test_s2_in_flight_7_baseline_catches_part1_change_after_enable(world: World) -> None:
    """在途 7（T32g 1A）：启用前两路审过、旧代码没存指纹的计划，启用时不再补记基线；
    启用后改了正文时合入由第 2 部分正文核对拦住（body_changed_after_review），第 2 部分照常可送审。"""
    w = world
    for part in (1, 2):
        assert w.submit(part).row["status"] == "converged"
    with w.db.immediate() as conn:  # U0 之前旧代码审的：没有方案、没有指纹
        conn.execute("UPDATE plan_reviews SET scheme=NULL, part1_sha256=NULL, body_norm_sha256=NULL")
    _enable_now(w)
    assert w.part_state(1) == prv.PART_STATE_PASSED
    w.write_plan(plan_text(purpose=(S_BAD_CHANGED, S_THIRD)))
    tid, sha = w.write_task()
    assert w.apply(tid, sha) == "body_changed_after_review"
    assert w.submit(2).row["status"] == "converged"


def test_s2_col_flag_on_new_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """标记开着、第一次送审的计划：逐格验证。"""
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

    # 状态查询：第 1 部分最近一轮三路，第 2 部分被退回的那条不算审过。
    rst = _review_status(w, plan=str(w.plan))
    assert [(r["plan_part"], r["review_id"], r["status"]) for r in rst["reviews"]] == [(1, rp1.review_id, "converged")]
    assert [(p["part"], p["state"]) for p in rst["parts"]] == [
        (1, prv.PART_STATE_PASSED),
        (2, prv.PART_STATE_NOT_REVIEWED),
    ]

    # 合入代码：第 1 部分过了、第 2 部分还没审过 → 拦在 part2_not_reviewed。
    assert w.apply(tid, sha, rel=REL) == "part2_not_reviewed"

    # 送审第 2 部分：第 1 部分已过，收并走两路；两部分都过后合入放行。
    rp2 = w.submit(2)
    assert rp2.row["scheme"] == "legacy" and rp2.row["status"] == "converged", rp2.row["reason"]
    assert "dual_review" in rp2.summary and "triple_review" not in rp2.summary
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

    _assert_rule_numbering_and_pasting(w, tmp_path, monkeypatch, "on_new_plan")


def test_s2_col_toggled_off_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """并存表第 4 列「开了又关」：逐格验证。"""
    w = World(tmp_path / "w", monkeypatch)
    w.enable_triple()

    # 先在开着期间审完一份计划的两部分：第 1 部分三路，第 2 部分两路。
    rp1 = w.submit(1)
    assert rp1.row["scheme"] == "triple" and rp1.row["status"] == "converged"
    rp2 = w.submit(2)
    assert rp2.row["scheme"] == "legacy" and rp2.row["status"] == "converged"

    # 关掉标记（回到 legacy）。
    assert w.gate("set-scheme", scheme="legacy") == 0
    st = _gate_status(w)
    assert st["enabled"] is True and st["scheme"] == "legacy"
    assert _plan_scheme(w, REL) == "legacy"
    # 状态查询仍能只读看到之前三路审过的记录。
    rst = _review_status(w, plan=str(w.plan))
    assert [r["review_id"] for r in rst["reviews"]] == [rp1.review_id]
    assert [(p["part"], p["state"]) for p in rst["parts"]] == [
        (1, prv.PART_STATE_PASSED),
        (2, prv.PART_STATE_PASSED),
    ]

    # 合入代码：第 2 部分两路审过的记录照样有效，直接放行。
    tid_tri, sha_tri = w.write_task("print('triple_record_still_valid')\n")
    assert w.apply(tid_tri, sha_tri, rel=REL) == "applied"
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

    _assert_rule_numbering_and_pasting(w, tmp_path, monkeypatch, "toggled_off")


def test_s2_single_model_across_coexistence_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只剩一个模型：两路审核降为一路、能通过；开着多路正反审核时审第 1 部分跑 1 正 1 反照常通过，
    只有反方失败或无可用模型时才停在 lanes_incomplete；第 2 部分照旧降为一路（T31）。"""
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

    # 3. 标记开着，启用前审过的计划再送第 1 部分：走多路正反审核，1 正 1 反正常通过；第 2 部分照旧降为一路。
    w.enable_triple()
    r_old = w.submit(1)
    assert (r_old.row["scheme"], r_old.row["status"]) == ("triple", "converged")
    assert {ln["lane"] for ln in w.db.get_lane_rows(r_old.review_id) if ln["status"] == "valid"} == {
        "forward1",
        "adversary",
    }
    assert w.part_state(1) == prv.PART_STATE_PASSED
    r_p2 = w.submit(2)
    assert (r_p2.row["scheme"], r_p2.row["status"]) == ("legacy", "converged")
    assert r_p2.row["single_lane_reason"] == prv.SINGLE_LANE_POOL_DEGRADED

    # 4. 标记开着，第一次送审的新计划：单模型跑 1 正 1 反正常通过；反方失败或无可用模型才落 lanes_incomplete。
    new_rel = "wip/single_new/plan.md"
    w.write_plan(plan_text(), rel=new_rel)
    assert _plan_scheme(w, new_rel) == "triple"
    r_new = w.submit(1, rel=new_rel)
    assert r_new.row["scheme"] == "triple"
    assert r_new.row["status"] == "converged" and r_new.row["converged"] == 1
    assert w.part_state(1, rel=new_rel) == prv.PART_STATE_PASSED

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

    old_src = _archive_commit_src(BASE_COMMIT, tmp_path / "old_62f3bff")

    # 父进程用当前新代码升级库，并写入新表、新列、三路通过记录和新状态记录。
    w = World(tmp_path / "w", monkeypatch)
    w.enable_triple()
    rp1 = w.submit(1)
    assert rp1.row["scheme"] == "triple" and rp1.row["status"] == "converged"
    rp2 = w.submit(2)
    assert rp2.row["scheme"] == "legacy" and rp2.row["status"] == "converged"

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
    assert len(w.db.get_lane_rows(rp1.review_id)) == 3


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
    """场景 1 里异议三处走真实 CLI 入口（object / status / decide），不派复核或原话核对模型、不改轮次。"""
    w = world
    w.enable_triple(with_checkers=True)

    # 第 1 部分：反方报第 57 条违反。
    w.script = Script(adv_violations={"57": S_BAD})
    r1 = w.submit(1)
    v57 = w.one(r1, kind=pl.KIND_VIOLATION)
    lanes_before = len(w.db.get_lane_rows(r1.review_id))

    # 1. plan-review object：直接停在「待使用者定」，意见「交使用者」，状态和轮次不变。
    w.script = Script()
    ran = len(w.spawned)
    rc, out_txt, err_txt = w.cmd_object(v57["id"])
    assert rc == 0, (out_txt, err_txt)
    assert f"F{v57['id']}" in out_txt and "待使用者定" in out_txt
    assert len(w.spawned) == ran
    obj1 = w.latest_objection(v57["id"])
    assert obj1["status"] == prv.OBJECTION_STATUS_TO_USER
    assert w.finding(v57["id"])["status"] == ps.FINDING_STATUS_TO_USER
    assert (w.reload(r1)["status"], w.reload(r1)["round_no"]) == ("not_converged", 1)

    # status 列出待使用者定的异议并给出提示。
    rc_st, st_txt, _ = w.cmd_status(plan=str(w.plan))
    assert rc_st == 0 and "待使用者定" in st_txt and "plan-review decide" in st_txt

    # 2. plan-review decide：使用者判「作者对」→ 同一处标成已定，重算通过，不重跑三路。
    ans = "第 57 条我判作者对，这句话外行看得懂。"
    rc_dec, dec_txt, dec_err = w.cmd_decide(v57["id"], ans, decision="author")
    assert rc_dec == 0, (dec_txt, dec_err)
    assert "定了" in dec_txt and "重算最新一轮：调了" in dec_txt
    assert len(w.spawned) == ran
    assert (w.reload(r1)["status"], w.reload(r1)["converged"], w.reload(r1)["round_no"]) == ("converged", 1, 1)
    assert len(w.db.get_lane_rows(r1.review_id)) == lanes_before


def test_s7_part1_objection_always_goes_to_user(world: World) -> None:
    """审第 1 部分的异议：每条直接交使用者定（异议「待使用者定」，意见「交使用者」），不派复核模型。
    等使用者期间等待本身不另算一轮，也不改已有的轮次；同一轮别的没有异议的问题作者照改、照常送审。"""
    w = world
    w.enable_triple(with_checkers=True)

    w.script = Script(
        adv_violations={"57": S_BAD, "68": S_OTHER},
        findings={"forward1": [p1_finding(S_THIRD)]},
    )
    r1 = w.submit(1)
    assert (r1.row["status"], r1.row["round_no"]) == ("not_converged", 1)
    f57 = w.one(r1, rule_id=57)
    f68 = w.one(r1, rule_id=68)
    fp1 = w.one(r1, kind="P1")

    ran = len(w.spawned)
    for finding in (f57, f68, fp1):
        rc, out_txt, err_txt = w.cmd_object(finding["id"])
        assert rc == 0, (out_txt, err_txt)
        obj = w.latest_objection(finding["id"])
        assert obj["status"] == prv.OBJECTION_STATUS_TO_USER
        assert obj["review_verdict"] is None and obj["recheck_state"] is None
        assert w.finding(finding["id"])["status"] == ps.FINDING_STATUS_TO_USER
        judged = {it.finding_id: it for it in ptr.judge_review(w.svc, r1.review_id).items}
        assert judged[finding["id"]].rejected is False
    assert len(w.spawned) == ran

    # 等待本身不另算一轮，也不改已有轮次。
    assert (w.reload(r1)["status"], w.reload(r1)["round_no"]) == ("not_converged", 1)
    with w.db.readonly() as conn:
        assert conn.execute("SELECT COUNT(*) FROM plan_reviews WHERE plan_part=1").fetchone()[0] == 1

    # 同一轮还有别的没提异议的问题，作者照改、照常送审。
    w.write_plan(plan_text(purpose=(S_BAD, S_THIRD_CHANGED)))
    w.script = Script(findings={"forward2": [p1_finding(S_THIRD_CHANGED)]})
    r2 = w.submit(1)
    assert (r2.row["status"], r2.row["round_no"]) == ("not_converged", 2)
    assert w.reload(r1)["round_no"] == 1


def test_s7_user_three_choices(world: World) -> None:
    """T32c 使用者定案：只有必填的 author / reviewer，加可选 --rule-gap 标记；不禁止判审核对后重提。"""
    w = world
    w.enable_triple(with_checkers=True)

    # 1. 「审核对」：回到 open，按 BLOCK_REASON_MUST_FIX 挡通过，且允许重提异议。
    w.script = Script(adv_violations={"57": S_BAD})
    r1 = w.submit(1)
    f1 = w.one(r1, rule_id=57)
    assert w.cmd_object(f1["id"])[0] == 0
    obj1 = w.latest_objection(f1["id"])
    q_rev = "这一处我判审核对，老实改掉。"
    ran = len(w.spawned)
    rc, out_txt, err_txt = w.cmd_decide(f1["id"], q_rev, decision="reviewer", as_json=True)
    assert rc == 0, (out_txt, err_txt)
    assert len(w.spawned) == ran
    assert w.finding(f1["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert w.objection(int(obj1["id"]))["status"] == prv.OBJECTION_STATUS_SETTLED
    assert w.objection(int(obj1["id"]))["user_decision"] == pl.USER_DECISION_REVIEWER
    assert pl.BLOCK_REASON_MUST_FIX in str(w.reload(r1)["reason"] or "")
    # 撤掉驳回禁重提：允许再提。
    rc_re, re_txt, _ = w.cmd_object(f1["id"])
    assert rc_re == 0, re_txt

    # 2. 「作者对」
    rel_author = "wip/s7_author/plan.md"
    w.write_plan(plan_text(), rel=rel_author)
    w.script = Script(adv_violations={"57": S_BAD})
    ra = w.submit(1, rel=rel_author)
    fa = w.one(ra, rule_id=57)
    assert w.cmd_object(fa["id"])[0] == 0
    obja = w.latest_objection(fa["id"])
    q_auth = "这一处不算违反第 57 条，我判作者对。"
    ran = len(w.spawned)
    rc, out_txt, err_txt = w.cmd_decide(fa["id"], q_auth, decision="author", as_json=True)
    assert rc == 0, (out_txt, err_txt)
    assert len(w.spawned) == ran
    assert w.finding(fa["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert w.objection(int(obja["id"]))["user_decision"] == pl.USER_DECISION_AUTHOR
    assert w.reload(ra)["status"] == "converged"

    # 3. 带可选 --rule-gap 标记：先测 reviewer + --rule-gap，再测 author + --rule-gap。
    rel_gap = "wip/s7_gap/plan.md"
    w.write_plan(plan_text(), rel=rel_gap)
    w.script = Script(adv_violations={"68": S_OTHER})
    rg = w.submit(1, rel=rel_gap)
    fg = w.one(rg, rule_id=68)
    assert w.cmd_object(fg["id"])[0] == 0
    objg = w.latest_objection(fg["id"])
    q_gap_rev = "这条先按审核对改，另外规则没写清回头补。"
    ran = len(w.spawned)
    rc, out_txt, err_txt = w.cmd_decide(fg["id"], q_gap_rev, decision="reviewer", rule_gap=True, as_json=True)
    assert rc == 0, (out_txt, err_txt)
    assert len(w.spawned) == ran
    row_g = w.objection(int(objg["id"]))
    assert row_g["status"] == prv.OBJECTION_STATUS_SETTLED
    assert row_g["user_decision"] == pl.USER_DECISION_RULE_GAP
    assert row_g["counted_side"] == pl.COUNTED_SIDE_REVIEWER
    assert row_g["rule_gap_flag"] == 1
    assert w.finding(fg["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert w.reload(rg)["status"] == "not_converged"
    assert pl.BLOCK_REASON_MUST_FIX in str(w.reload(rg)["reason"] or "")

    rc2, out2, err2 = w.cmd_object(fg["id"])
    assert rc2 == 0, (out2, err2)
    objg2 = w.latest_objection(fg["id"])
    assert int(objg2["id"]) != int(objg["id"])
    q_gap_auth = "再想了想这一条不用改，规则没管到。"
    ran = len(w.spawned)
    rc3, out3, err3 = w.cmd_decide(fg["id"], q_gap_auth, decision="author", rule_gap=True, as_json=True)
    assert rc3 == 0, (out3, err3)
    assert len(w.spawned) == ran
    row_g2 = w.objection(int(objg2["id"]))
    assert row_g2["counted_side"] == pl.COUNTED_SIDE_AUTHOR
    assert row_g2["rule_gap_flag"] == 1
    assert w.finding(fg["id"])["status"] == ps.FINDING_STATUS_SETTLED
    assert w.reload(rg)["status"] == "converged"


def test_s8_part2_has_no_objection_step(world: World) -> None:
    """审第 2 部分走两路，不走异议自动处理：object、waive、decide 对第 2 部分的问题直接拒收，
    continue --part 2 直接拒收，都不派模型、不改库里的状态；report 这个动作没有了。"""
    w = world
    w.enable_triple(with_checkers=True)
    assert w.submit(1).row["status"] == "converged"
    w.script = Script(legacy_reply=LEGACY_P1)
    r2 = w.submit(2)
    assert "dual_review" in r2.summary and w.findings(r2) == []

    # 两路自己不写 plan_findings；库里真有第 2 部分的问题时，三个命令也都不收。
    w.db.insert_plan_findings(
        r2.review_id,
        "forward1",
        [{"kind": "P1", "plan_quote": S2_BAD, "reason": "顺序不对", "must_fix": True, "locator": "x"}],
    )
    fid = int(w.one(r2, kind="P1")["id"])
    quote = "第 2 部分这一条我判作者对，放行。"
    w.say_user(quote)
    for run in (
        lambda: w.cmd_object(fid),
        lambda: w.cmd_waive(fid, quote),
        lambda: w.cmd_decide(fid, quote, decision="author"),
    ):
        rc, txt, _err = run()
        assert rc == 1 and "第 2 部分走两路" in txt, txt
    for argv in (
        ["continue", "--plan", str(w.plan), "--part", "2", "--quote", quote],
        ["report", "--plan", str(w.plan)],
    ):
        with pytest.raises(SystemExit):
            w.run_cli("plan-review", *argv, "--state-dir", str(w.state_dir))
    assert w.recheck_calls == [] and w.quote_check_calls == []
    assert w.objections_for(fid) == [] and w.finding(fid)["status"] == ps.FINDING_STATUS_OPEN
    assert w.notices(po.NOTICE_ASK) == [] and w.notices("objection_report") == []


def test_s9_table_rows_with_real_commands(world: World) -> None:
    """场景 9 真命令补充：原话放行（waive 核对失败保原状、核对通过标同一处并重算）、
    之后已有新一轮时不重算以前那一轮。"""
    w = world
    w.enable_triple(with_checkers=True)

    # 1. 原话放行 AI 转述句被拒 → 不放行，保留未处理状态，仍挡；附上原话 → 标已放行、重算最新一轮通过。
    w.script = Script(adv_violations={"57": S_BAD})
    r1 = w.submit(1)
    f1 = w.one(r1, rule_id=57)
    rc_fail, fail_txt, _ = w.cmd_waive(f1["id"], "使用者已同意", as_json=True)
    assert rc_fail == 1
    assert json.loads(fail_txt)["outcome"] == uq.OUTCOME_REFUSED
    assert w.finding(f1["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert w.reload(r1)["status"] == "not_converged"

    # 附上使用者原话：不重跑多路审核、不派第三模型，直接重算通过。
    quote = "第 57 条这一句写的是背景目标，我确认这一处放行。"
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
    w.script = Script(adv_violations={"57": S_BAD, "68": S_OTHER})
    assert w.cmd_object(ef1["id"])[0] == 0
    e2 = w.submit(1, rel=rel2)
    assert (e2.row["status"], e2.row["round_no"]) == ("not_converged", 2)
    ans = "第 57 条我判作者对，第 68 条你自己改。"
    rc_d, d_txt, d_err = w.cmd_decide(ef1["id"], ans, decision="author", as_json=True)
    assert rc_d == 0, (d_txt, d_err)
    rejudge = json.loads(d_txt)["rejudge"]
    assert rejudge["called"] is True and rejudge["review_id"] == e2.review_id and rejudge["result"]["passed"] is False
    assert w.reload(e1)["status"] == "not_converged"
    assert w.reload(e2)["status"] == "not_converged"
    assert w.finding(ef1["id"])["status"] == ps.FINDING_STATUS_SETTLED
    # 只改 ef1，不连带改下一轮 e2 里新报的第 57 条。
    assert w.finding(w.one(e2, rule_id=57)["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert w.finding(w.one(e2, rule_id=68)["id"])["status"] == ps.FINDING_STATUS_OPEN


def test_s10_objection_and_continue_with_real_commands(world: World) -> None:
    """场景 10 真命令版：提异议不改状态和轮次；第 3 轮起趋势没了就停下，
    使用者说继续（plan-review continue）登记后才加一轮，加的这一轮照常照这条判。"""
    w = world
    w.enable_triple(with_checkers=True)
    w.script = Script(adv_violations={"57": S_BAD})

    r1 = w.submit(1)
    assert (r1.row["status"], r1.row["round_no"]) == ("not_converged", 1)
    f1 = w.one(r1, rule_id=57)
    assert w.cmd_object(f1["id"])[0] == 0
    assert (w.reload(r1)["status"], w.reload(r1)["round_no"]) == ("not_converged", 1)

    # 第 2 轮照常没通过；第 3 轮条数持平 → 停下找使用者。
    r2 = w.submit(1)
    assert (r2.row["status"], r2.row["round_no"]) == ("not_converged", 2)
    r3 = w.submit(1)
    assert (r3.row["status"], r3.row["round_no"]) == ("needs_user", 3)

    # 停下后不登记 continue 再送审被拒。
    rejected_submit = w.submit(1)
    assert rejected_submit.spawned == [] and rejected_submit.row["status"] == "needs_user"

    # 真实命令：使用者说继续 → continue 登记（不派模型）。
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

    # 加的这一轮照常跑多路正反审核、照常计数（第 4 轮）；条数还是持平 → 再次停在 needs_user。
    r4 = w.submit(1)
    assert {lane for lane, _wid, _turn in r4.spawned} == set(prv.REVIEW_LANES)
    assert (r4.row["status"], r4.row["round_no"], r4.row["counts_round"]) == ("needs_user", 4, 1)
    # 没再登记新的 continue：再送审又被拦下。
    r5 = w.submit(1)
    assert r5.spawned == [] and r5.row["status"] == "needs_user"


def test_continue_after_rejected_resubmit_respects_stop_notice(world: World) -> None:
    """最小复现：停下等使用者定（收敛趋势没了）的通知发出后，使用者已打字说继续，
    作者误先送审一次被拒后再跑 continue 应能登记并放行下一轮。"""
    w = world
    w.enable_triple(with_checkers=True)
    w.script = Script(adv_violations={"57": S_BAD})
    r1 = w.submit(1)
    assert (r1.row["status"], r1.row["round_no"]) == ("not_converged", 1)
    r2 = w.submit(1)
    assert (r2.row["status"], r2.row["round_no"]) == ("not_converged", 2)
    r3 = w.submit(1)
    assert (r3.row["status"], r3.row["round_no"]) == ("needs_user", 3)
    stop_notices = w.notices(uq.NOTICE_KIND_ROUND_CAP)
    assert len(stop_notices) == 1
    stop_notice = stop_notices[0]
    assert uq.notice_tag_plan(w.root, REL, 1) in stop_notice["body"]
    assert "请在主对话里直接打字回答" not in stop_notice["body"]
    # 通知里写明各轮没通过的条数（P33）。
    assert "各轮没通过的条数" in stop_notice["body"]

    # hook 仍能把这条通知原样贴给主对话转告使用者。
    hook_raw = ph.handle_hook(
        "claude-post-tool",
        json.dumps({"session_id": "s-cap", "cwd": str(w.plan_repo), "tool_name": "Read"}),
        cache_dir=str(w.tmp / "hook_cache"),
        state_dir=str(w.state_dir),
    )
    hook_out = json.loads(hook_raw)
    assert hook_out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert stop_notice["body"] in hook_out["hookSpecificOutput"]["additionalContext"]

    # 使用者在停下通知发出之后亲手打字说继续。
    cont_quote = "我看了通知，同意继续再审一轮。"
    time.sleep(0.05)
    w.say_user(cont_quote, ts=max(float(stop_notice["created_at"]) + 0.02, time.time()))
    time.sleep(0.05)

    # 作者忘了先跑 continue，误直接送审一次被退回；不另写新的询问。
    assert w.submit(1).spawned == []
    assert len(w.notices(uq.NOTICE_KIND_ROUND_CAP)) == 1

    # 随后补跑 continue 登记刚才那句原话：它晚于通知的产生时间，应成功登记并允许第 4 轮。
    rc_c, c_txt, c_err = w.cmd_continue(1, cont_quote, as_json=True)
    assert rc_c == 0, (c_txt, c_err)
    assert json.loads(c_txt)["outcome"] == uq.OUTCOME_REGISTERED
    r4 = w.submit(1)
    assert {lane for lane, _wid, _turn in r4.spawned} == set(prv.REVIEW_LANES)
    assert (r4.row["status"], r4.row["round_no"]) == ("needs_user", 4)
    # 这一轮还是持平：又停下，写出一条新的询问。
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


def test_continue_rejects_old_quote_from_previous_stop(world: World) -> None:
    """使用者早于本次询问的话（如上一次停下时说的旧话）和作者自述都不能用来放行这一次。"""
    w = world
    w.enable_triple(with_checkers=True)
    w.script = Script(adv_violations={"57": S_BAD})

    # 第 1 次停下（第 3 轮：条数持平，没有变少）：产生第 1 条询问。
    assert w.submit(1).row["round_no"] == 1
    assert w.submit(1).row["round_no"] == 2
    r3 = w.submit(1)
    assert (r3.row["status"], r3.row["round_no"]) == ("needs_user", 3)
    first_notice = w.notices(uq.NOTICE_KIND_ROUND_CAP)[0]

    old_quote = "第 3 轮停下了，我同意继续再审一轮。"
    time.sleep(0.05)
    old_ts = max(float(first_notice["created_at"]) + 0.02, time.time())
    w.say_user(old_quote, ts=old_ts)
    time.sleep(0.05)
    rc1, out1, err1 = w.cmd_continue(1, old_quote, as_json=True)
    assert rc1 == 0, (out1, err1)
    assert json.loads(out1)["outcome"] == uq.OUTCOME_REGISTERED

    # 放行第 4 轮，仍未通过：条数还是持平 → 又停下，产生第 2 条询问（时间晚于旧话）。
    r4 = w.submit(1)
    assert (r4.row["status"], r4.row["round_no"]) == ("needs_user", 4)
    notices_after_r4 = w.notices(uq.NOTICE_KIND_ROUND_CAP)
    assert len(notices_after_r4) == 2
    second_notice = notices_after_r4[0]
    assert float(second_notice["created_at"]) > old_ts

    # AI 转述句拒收，第 5 轮仍被挡。
    rc_fake, out_fake, err_fake = w.cmd_continue(1, "使用者已同意", as_json=True)
    assert rc_fake == 1, (out_fake, err_fake)
    assert json.loads(out_fake)["outcome"] == uq.OUTCOME_REFUSED
    assert w.submit(1).spawned == []
    # 多次拒收和误送审都不新增询问，仍只有 2 条。
    assert len(w.notices(uq.NOTICE_KIND_ROUND_CAP)) == 2

    # 附上使用者原话：登记成功并放行第 5 轮。
    new_quote = "第 4 轮也看了，这次同意再继续审一轮。"
    time.sleep(0.05)
    rc_new, out_new, err_new = w.cmd_continue(1, new_quote, as_json=True)
    assert rc_new == 0, (out_new, err_new)
    assert json.loads(out_new)["outcome"] == uq.OUTCOME_REGISTERED
    r5 = w.submit(1)
    assert {lane for lane, _wid, _turn in r5.spawned} == set(prv.REVIEW_LANES)
    assert (r5.row["status"], r5.row["round_no"]) == ("needs_user", 5)


# ---------------------------------------------------------------------------
# 场景 13：收敛趋势（P33）——第 3 轮起看「没通过的条数」有没有比上一轮少
# ---------------------------------------------------------------------------


def _trend_p1(quote: str, no: int) -> dict[str, Any]:
    """一条 P1 意见：每一句都要有自己的一段「这是什么」，不然程序当成同一条合并掉。"""
    return {
        "level": "P1",
        "plan_quotes": [quote],
        "what": f"第 {no} 句话这一步照写的顺序做会出错",
        "effect": "计划照着做做不完",
        "trigger": "先做了后一步，前一步要的东西还没有，流程就停在半路。",
    }


def test_p33_trend_38_11_3_1_keeps_going_and_7_stops(world: World) -> None:
    """各轮没通过的条数 38、11、3、1 一路接着审；下一轮变成 7，立刻停下找使用者。"""
    w = world
    w.enable_triple(with_checkers=True)
    sentences = [f"第 {i} 句话写的是这一步要做什么。" for i in range(1, 39)]
    w.write_plan(plan_text(purpose=tuple(sentences)))
    rounds = [38, 11, 3, 1, 7]
    for idx, n in enumerate(rounds):
        w.script = Script(
            findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:n])]}
        )
        rn = w.submit(1)
        assert rn.row["round_no"] == idx + 1, (idx, rn.row)
        if idx < 4:
            # 38、11、3、1：每轮都比上一轮少（或还没到第 3 轮），还在收敛，直接接着审。
            assert rn.row["status"] == "not_converged", (idx, rn.row["status"], rn.row["reason"])
            if idx >= 2:
                assert "还在收敛" in str(rn.row["user_notice"])
        else:
            # 7：比上一轮的 1 多，收敛趋势没了 → 这一轮就停下找使用者。
            assert rn.row["status"] == "needs_user", (idx, rn.row["status"], rn.row["reason"])
            assert "没有变少" in str(rn.row["user_notice"])
            assert "各轮没通过的条数" in str(rn.row["user_notice"])
            # 通知里写明各轮没通过的条数。
            for n in rounds:
                assert f"{n} 条" in str(rn.row["user_notice"])


def test_p33_round3_flat_count_stops_for_the_user(world: World) -> None:
    """第 3 轮起：这一轮没通过的条数和上一轮持平，就停下找使用者，不等到第 6 轮。"""
    w = world
    w.enable_triple(with_checkers=True)
    sentences = [f"第 {i} 句话写的是这一步要做什么。" for i in range(1, 6)]
    w.write_plan(plan_text(purpose=tuple(sentences)))
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:3])]})
    r1 = w.submit(1)
    assert (r1.row["status"], r1.row["round_no"]) == ("not_converged", 1)
    r2 = w.submit(1)
    assert (r2.row["status"], r2.row["round_no"]) == ("not_converged", 2)
    r3 = w.submit(1)
    assert (r3.row["status"], r3.row["round_no"]) == ("needs_user", 3)
    assert "没有变少" in str(r3.row["user_notice"])
    assert any(n["kind"] == uq.NOTICE_KIND_ROUND_CAP for n in w.db.list_plan_notices())


def test_p33_after_continue_converging_keeps_going_without_asking_again(world: World) -> None:
    """使用者说继续后再审一轮：条数比上一轮少就继续审，不用再找使用者。"""
    w = world
    w.enable_triple(with_checkers=True)
    sentences = [f"第 {i} 句话写的是这一步要做什么。" for i in range(1, 6)]
    w.write_plan(plan_text(purpose=tuple(sentences)))
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:3])]})
    assert w.submit(1).row["status"] == "not_converged"
    assert w.submit(1).row["status"] == "not_converged"
    r3 = w.submit(1)
    assert (r3.row["status"], r3.row["round_no"]) == ("needs_user", 3)

    # 使用者说继续：登记成功（第 4 轮照常跑）。
    cont_quote = "再审一轮看看。"
    time.sleep(0.05)
    w.say_user(cont_quote, ts=time.time())
    time.sleep(0.05)
    rc_c, c_txt, c_err = w.cmd_continue(1, cont_quote, as_json=True)
    assert rc_c == 0, (c_txt, c_err)
    assert json.loads(c_txt)["outcome"] == uq.OUTCOME_REGISTERED

    # 第 4 轮只剩 1 条：比上一轮的 3 条少 → 还在收敛，不用再找使用者。
    w.script = Script(findings={"forward1": [_trend_p1(sentences[0], 1)]})
    r4 = w.submit(1)
    assert (r4.row["status"], r4.row["round_no"]) == ("not_converged", 4)
    assert "还在收敛" in str(r4.row["user_notice"])

    # 不用再登记 continue：第 5 轮照收照跑。
    w.script = Script(findings={"forward1": [_trend_p1(sentences[0], 1)]})
    r5 = w.submit(1)
    assert {lane for lane, _wid, _turn in r5.spawned} == set(prv.REVIEW_LANES)
    # 第 5 轮还是 1 条，和上一轮持平 → 又停下找使用者。
    assert (r5.row["status"], r5.row["round_no"]) == ("needs_user", 5)
    assert "没有变少" in str(r5.row["user_notice"])


def test_p33_previous_round_count_is_recomputed_with_the_same_counting_rule(world: World) -> None:
    """上一轮的条数也按去重后的数法从库里存的意见重算，不读旧理由里的总数。

    旧记录里那个数是按行数写的：同一个问题被两路各报一次，旧口径写 2 条，
    去重以后只算 1 条。前后两轮用同一种数法比：第 3 轮时上一轮是 1 条、这一轮也是 1 条，
    持平就停下找使用者（照旧理由里的 2 条会误判成还在收敛）。
    """
    w = world
    w.enable_triple(with_checkers=True)
    sentences = [f"第 {i} 句话写的是这一步要做什么。" for i in range(1, 6)]
    w.write_plan(plan_text(purpose=tuple(sentences)))

    # 第 1 轮：一条问题。
    w.script = Script(findings={"forward1": [_trend_p1(sentences[0], 1)]})
    r1 = w.submit(1)
    assert (r1.row["status"], r1.row["round_no"]) == ("not_converged", 1)

    # 第 2 轮：同一个问题被两路各报一次 → 去重以后只算 1 条。
    same = _trend_p1(sentences[0], 1)
    w.script = Script(findings={"forward1": [same], "forward2": [dict(same)]})
    r2 = w.submit(1)
    assert (r2.row["status"], r2.row["round_no"]) == ("not_converged", 2)
    assert "（1 条）" in str(r2.row["reason"])

    # 把这一轮记下的理由改成旧口径（按行数写的 2 条），模拟旧记录。
    with w.db.immediate() as conn:
        conn.execute(
            "UPDATE plan_reviews SET reason=? WHERE id=?",
            ("没通过：还有必须改的问题没改（2 条）", r2.review_id),
        )

    # 第 3 轮：还是一条问题。上一轮按同一数法重算是 1 条，这一轮也是 1 条 → 持平 → 停下。
    w.script = Script(findings={"forward1": [_trend_p1(sentences[0], 1)]})
    r3 = w.submit(1)
    assert (r3.row["status"], r3.row["round_no"]) == ("needs_user", 3)
    assert "没有变少" in str(r3.row["user_notice"])
    assert "第 2 轮 1 条" in str(r3.row["user_notice"])


def test_p33_round_with_file_changed_does_not_stop_and_is_skipped_next_round(world: World) -> None:
    """这一轮只因为计划文件在审核期间改过而失败：条数算不出来（不是 0），不停、照常记没通过，下一轮跳过它比。"""
    w = world
    w.enable_triple(with_checkers=True)
    sentences = [f"第 {i} 句话写的是这一步要做什么。" for i in range(1, 7)]
    w.write_plan(plan_text(purpose=tuple(sentences[:5])))

    w.script = Script(findings={"forward1": [_trend_p1(sentences[0], 1)]})
    assert w.submit(1).row["status"] == "not_converged"
    assert w.submit(1).row["status"] == "not_converged"

    # 第 3 轮：审核期间把计划文件改了 → 这一轮的条数算不出来（不记成 0，也不停下找使用者）。
    def _change(cur: Any) -> None:
        w.write_plan(plan_text(purpose=tuple(sentences[:6])))

    w.script = Script(on_lane_reply=_change)
    r3 = w.submit(1)
    assert r3.row["round_no"] == 3, r3.row
    assert r3.row["status"] == "not_converged", (r3.row["status"], r3.row["reason"])
    assert "计划文件在审核期间改过" in str(r3.row["reason"])
    assert r3.summary["plan_review"]["settled_failing_count"] is None
    assert w.notices(uq.NOTICE_KIND_ROUND_CAP) == []

    # 第 4 轮不用 continue，直接送审：跳过算不出来的第 3 轮，跟第 2 轮（1 条）比 → 1 == 1 持平才停。
    w.script = Script(findings={"forward1": [_trend_p1(sentences[0], 1)]})
    r4 = w.submit(1)
    assert (r4.row["status"], r4.row["round_no"]) == ("needs_user", 4), r4.row
    assert "最近算得出来的第 2 轮" in str(r4.row["user_notice"])


def test_p33_stop_notice_includes_rule_469_per_round_breakdown(world: World) -> None:
    """规则第 469 条：第 3 轮起停审时，入库通知与 user_notice 带每轮 P0/P1/P2 和必须改的违反分项。"""
    w = world
    w.enable_triple(with_checkers=True)
    sentences = [f"第 {i} 句话写的是这一步要做什么。" for i in range(1, 6)]
    w.write_plan(plan_text(purpose=tuple(sentences)))

    p0_item = {
        "level": "P0",
        "plan_quotes": [sentences[0]],
        "what": "第 1 句存在结构性缺口",
        "effect": "流程无法闭环",
        "trigger": "按当前步骤执行会在第一步中断。",
    }
    p1_item = _trend_p1(sentences[1], 2)
    p2_a = {
        "level": "P2",
        "plan_quotes": [sentences[2]],
        "what": "措辞建议一",
        "effect": "可读性略差",
        "trigger": "",
    }
    p2_b = {
        "level": "P2",
        "plan_quotes": [sentences[3]],
        "what": "措辞建议二",
        "effect": "略微冗长",
        "trigger": "",
    }

    # 第 1 轮：1 个 P0 + 1 个 P1 + 1 个 P2 + 1 条必须改的违反（规则 57）→ 挡着 3 条。
    w.script = Script(
        findings={"forward1": [p0_item, p1_item, p2_a]},
        adv_violations={"57": sentences[4]},
    )
    r1 = w.submit(1)
    assert (r1.row["status"], r1.row["round_no"]) == ("not_converged", 1)

    # 第 2 轮：0 个 P0 + 1 个 P1 + 2 个 P2 + 1 条必须改的违反 → 挡着 2 条。
    w.script = Script(
        findings={"forward1": [p1_item, p2_a, p2_b]},
        adv_violations={"57": sentences[4]},
    )
    r2 = w.submit(1)
    assert (r2.row["status"], r2.row["round_no"]) == ("not_converged", 2)

    # 第 3 轮：0 个 P0 + 1 个 P1 + 0 个 P2 + 1 条必须改的违反 → 挡着 2 条（持平 → 停审）。
    w.script = Script(
        findings={"forward1": [p1_item]},
        adv_violations={"57": sentences[4]},
    )
    r3 = w.submit(1)
    assert (r3.row["status"], r3.row["round_no"]) == ("needs_user", 3)

    stop_notices = w.notices(uq.NOTICE_KIND_ROUND_CAP)
    assert stop_notices
    body = str(stop_notices[-1]["body"])
    for expected in (
        "第 1 轮 3 条（P0 1、P1 1、P2 1、必须改的违反 1）",
        "第 2 轮 2 条（P0 0、P1 1、P2 2、必须改的违反 1）",
        "第 3 轮 2 条（P0 0、P1 1、P2 0、必须改的违反 1）",
    ):
        assert expected in body, body
        assert expected in str(r3.row["user_notice"])

    breakdowns = r3.summary["plan_review"]["trend"]["breakdowns"]
    assert breakdowns == [
        {"round_no": 1, "p0": 1, "p1": 1, "p2": 1, "must_fix_violations": 1},
        {"round_no": 2, "p0": 0, "p1": 1, "p2": 2, "must_fix_violations": 1},
        {"round_no": 3, "p0": 0, "p1": 1, "p2": 0, "must_fix_violations": 1},
    ]


def test_p33_skips_uncountable_previous_round_and_compares_with_latest_countable(world: World) -> None:
    """上一轮审核期间文件改过导致条数算不出来时，不停；下一轮跳过它、跟最近一轮算得出来的比，持平或变多才停。"""
    w = world
    w.enable_triple(with_checkers=True)
    sentences = [f"第 {i} 句话写的是这一步要做什么。" for i in range(1, 8)]
    w.write_plan(plan_text(purpose=tuple(sentences[:6])))

    # 第 1 轮 5 条、第 2 轮 4 条。
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:5])]})
    assert (w.submit(1).row["status"], 1) == ("not_converged", 1)
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:4])]})
    assert (w.submit(1).row["status"], 2) == ("not_converged", 2)

    # 第 3 轮审核期间改了计划文件 → 条数算不出来 → 不停，照常记 not_converged（不用使用者说继续）。
    def _change_r3(_cur: Any) -> None:
        w.write_plan(plan_text(purpose=tuple(sentences[:7])))

    w.script = Script(on_lane_reply=_change_r3)
    r3 = w.submit(1)
    assert (r3.row["status"], r3.row["round_no"]) == ("not_converged", 3)
    assert w.notices(uq.NOTICE_KIND_ROUND_CAP) == []

    # 第 4 轮不用 continue，直接送审只剩 1 条：跳过算不出来的第 3 轮，跟最近算得出来的第 2 轮（4 条）比，1 < 4 → 还在收敛，不停。
    w.script = Script(findings={"forward1": [_trend_p1(sentences[0], 1)]})
    r4 = w.submit(1)
    assert (r4.row["status"], r4.row["round_no"]) == ("not_converged", 4), r4.row
    assert "还在收敛" in str(r4.row["user_notice"])
    assert "最近算得出来的第 2 轮" in str(r4.row["user_notice"])

    # 另开一份计划：第 1、2 轮审核期间都改了文件（前面一轮都算不出来）→ 第 3 轮 1 条不是持平或变多，不停；
    # 第 4 轮还是 1 条（跟第 3 轮 1 条持平）→ 才停下。
    rel_none = "wip/p33_all_uncountable/plan.md"
    w.write_plan(plan_text(purpose=tuple(sentences[:5])), rel=rel_none)

    def _change_a(_cur: Any) -> None:
        w.write_plan(plan_text(purpose=tuple(sentences[:6])), rel=rel_none)

    def _change_b(_cur: Any) -> None:
        w.write_plan(plan_text(purpose=tuple(sentences[:7])), rel=rel_none)

    w.script = Script(on_lane_reply=_change_a)
    assert (w.submit(1, rel=rel_none).row["status"], 1) == ("not_converged", 1)
    w.script = Script(on_lane_reply=_change_b)
    assert (w.submit(1, rel=rel_none).row["status"], 2) == ("not_converged", 2)
    w.script = Script(findings={"forward1": [_trend_p1(sentences[0], 1)]})
    r3_none = w.submit(1, rel=rel_none)
    assert (r3_none.row["status"], r3_none.row["round_no"]) == ("not_converged", 3), r3_none.row
    r4_none = w.submit(1, rel=rel_none)
    assert (r4_none.row["status"], r4_none.row["round_no"]) == ("needs_user", 4), r4_none.row
    assert "没有变少" in str(r4_none.row["user_notice"])


def test_p33_previous_round_baseline_stays_at_settlement_count_after_waive_and_decide(
    world: World,
) -> None:
    """上一轮结算时的条数作为基线，不跟着后来使用者的放行和异议决定变小（4→1 仍在收敛，不停）。"""
    w = world
    w.enable_triple(with_checkers=True)
    sentences = [f"第 {i} 句话写的是这一步要做什么。" for i in range(1, 7)]

    # 路径一：第 2 轮结算时 4 条，使用者放行其中 3 条（触发第 2 轮重算到 1 条），第 3 轮报 1 条 → 对比基线 4，1 < 4 不停。
    rel_w = "wip/p33_baseline_waive/plan.md"
    w.write_plan(plan_text(purpose=tuple(sentences)), rel=rel_w)
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:5])]})
    assert w.submit(1, rel=rel_w).row["status"] == "not_converged"
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:4])]})
    r2_w = w.submit(1, rel=rel_w)
    assert (r2_w.row["status"], r2_w.row["round_no"]) == ("not_converged", 2)
    r2_findings = [f for f in w.findings(r2_w) if f["kind"] == "P1"]
    assert len(r2_findings) == 4
    for f in r2_findings[:3]:
        assert w.cmd_waive(f["id"], f"第 {f['id']} 条我确认放行。")[0] == 0
    # 第 2 轮被重算为还剩 1 条，但结算基线仍保持 4 条。
    assert w.reload(r2_w)["status"] == "not_converged"

    w.script = Script(findings={"forward1": [_trend_p1(sentences[4], 5)]})
    r3_w = w.submit(1, rel=rel_w)
    assert (r3_w.row["status"], r3_w.row["round_no"]) == ("not_converged", 3), r3_w.row
    assert "还在收敛" in str(r3_w.row["user_notice"])
    assert "上一轮的 4 条少" in str(r3_w.row["user_notice"])

    # 路径二：第 2 轮结算时 4 条，作者对其中 3 条提异议且使用者判「作者对」，第 3 轮报 1 条 → 对比基线 4，1 < 4 不停。
    rel_d = "wip/p33_baseline_decide/plan.md"
    w.write_plan(plan_text(purpose=tuple(sentences)), rel=rel_d)
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:5])]})
    assert w.submit(1, rel=rel_d).row["status"] == "not_converged"
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:4])]})
    r2_d = w.submit(1, rel=rel_d)
    r2_d_findings = [f for f in w.findings(r2_d) if f["kind"] == "P1"]
    for f in r2_d_findings[:3]:
        assert w.cmd_object(f["id"])[0] == 0
        assert w.cmd_decide(f["id"], f"第 {f['id']} 条作者对。", decision="author")[0] == 0
    assert w.reload(r2_d)["status"] == "not_converged"

    w.script = Script(findings={"forward1": [_trend_p1(sentences[4], 5)]})
    r3_d = w.submit(1, rel=rel_d)
    assert (r3_d.row["status"], r3_d.row["round_no"]) == ("not_converged", 3), r3_d.row
    assert "还在收敛" in str(r3_d.row["user_notice"])
    assert "上一轮的 4 条少" in str(r3_d.row["user_notice"])


def test_p33_rejudge_after_flat_stop_unblocks_next_submission_when_converging(world: World) -> None:
    """持平停在 needs_user 后，使用者放行或判异议使本轮条数变少 → 重算改回 not_converged，下次送审不再拦。"""
    w = world
    w.enable_triple(with_checkers=True)
    sentences = [f"第 {i} 句话写的是这一步要做什么。" for i in range(1, 6)]

    # 路径一：放行同处重复问题（mark_same_place 会一并把第 2 轮同处也标 waived，基线仍为 2，重算第 3 轮 1 < 2 → 解锁）。
    rel_w = "wip/p33_unblock_waive/plan.md"
    w.write_plan(plan_text(purpose=tuple(sentences)), rel=rel_w)
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:3])]})
    assert w.submit(1, rel=rel_w).row["status"] == "not_converged"
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:2])]})
    assert w.submit(1, rel=rel_w).row["status"] == "not_converged"
    # 第 3 轮仍 2 条（持平）→ needs_user。
    r3 = w.submit(1, rel=rel_w)
    assert (r3.row["status"], r3.row["round_no"]) == ("needs_user", 3)

    r3_findings = [f for f in w.findings(r3) if f["kind"] == "P1"]
    assert len(r3_findings) == 2
    rc_w, out_w, err_w = w.cmd_waive(r3_findings[0]["id"], "第一条不用改，放行。", as_json=True)
    assert rc_w == 0, (out_w, err_w)
    reloaded = w.reload(r3)
    assert reloaded["status"] == "not_converged", reloaded
    assert "还在收敛" in str(reloaded["user_notice"])
    assert "请使用者定" not in str(reloaded["user_notice"])

    # 不登记 continue，直接再送第 4 轮：送审入口不再拦，正常派模型通过。
    w.script = Script()
    r4 = w.submit(1, rel=rel_w)
    assert r4.row["status"] == "converged", r4.row
    assert {lane for lane, _wid, _turn in r4.spawned} == set(prv.REVIEW_LANES)

    # 路径二：通过异议 decide(author) 降条数，且先降一次仍持平（3→2 对比上一轮 2 仍停），再降一次（2→1 < 2）才解锁。
    rel_d = "wip/p33_unblock_decide/plan.md"
    w.write_plan(plan_text(purpose=tuple(sentences)), rel=rel_d)
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:3])]})
    assert w.submit(1, rel=rel_d).row["status"] == "not_converged"
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:2])]})
    assert w.submit(1, rel=rel_d).row["status"] == "not_converged"
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:3])]})
    r3_d = w.submit(1, rel=rel_d)
    assert (r3_d.row["status"], r3_d.row["round_no"]) == ("needs_user", 3)

    r3_d_findings = [f for f in w.findings(r3_d) if f["kind"] == "P1"]
    assert len(r3_d_findings) == 3
    # 判掉第 1 条：3 → 2（与第 2 轮基线 2 持平）→ 仍停在 needs_user。
    assert w.cmd_object(r3_d_findings[0]["id"])[0] == 0
    assert w.cmd_decide(r3_d_findings[0]["id"], "第一条作者对。", decision="author")[0] == 0
    assert w.reload(r3_d)["status"] == "needs_user"

    # 再判掉第 2 条：2 → 1（< 第 2 轮基线 2）→ 恢复收敛，改回 not_converged，不需 continue 就能送第 4 轮。
    assert w.cmd_object(r3_d_findings[1]["id"])[0] == 0
    assert w.cmd_decide(r3_d_findings[1]["id"], "第二条作者对。", decision="author")[0] == 0
    reloaded_d = w.reload(r3_d)
    assert reloaded_d["status"] == "not_converged", reloaded_d
    assert "还在收敛" in str(reloaded_d["user_notice"])

    w.script = Script()
    r4_d = w.submit(1, rel=rel_d)
    assert r4_d.row["status"] == "converged", r4_d.row
    assert {lane for lane, _wid, _turn in r4_d.spawned} == set(prv.REVIEW_LANES)


def test_p33_rejudge_after_gate_rejected_resubmit_still_unblocks_and_passes(world: World) -> None:
    """停下以后作者误又送了一次审被入口退回，不算「又送过审」；随后放行仍重算并解除拦停或直接通过。"""
    w = world
    w.enable_triple(with_checkers=True)
    sentences = [f"第 {i} 句话写的是这一步要做什么。" for i in range(1, 6)]

    # 路径一：停下 → 入口退回一次 → 放行 1 条使条数变少（2→1 < 2）→ 重算改回 not_converged、下次送审不再拦。
    rel_unblock = "wip/p33_gate_reject_unblock/plan.md"
    w.write_plan(plan_text(purpose=tuple(sentences)), rel=rel_unblock)
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:3])]})
    assert w.submit(1, rel=rel_unblock).row["status"] == "not_converged"
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:2])]})
    assert w.submit(1, rel=rel_unblock).row["status"] == "not_converged"
    r3 = w.submit(1, rel=rel_unblock)
    assert (r3.row["status"], r3.row["round_no"]) == ("needs_user", 3)

    rejected = w.submit(1, rel=rel_unblock)
    assert rejected.spawned == [] and rejected.row["status"] == "needs_user"
    assert int(rejected.row["counts_round"] or 0) == 0

    r3_findings = [f for f in w.findings(r3) if f["kind"] == "P1"]
    rc_w, out_w, err_w = w.cmd_waive(r3_findings[0]["id"], "第一条不用改，放行。", as_json=True)
    assert rc_w == 0, (out_w, err_w)
    payload_w = json.loads(out_w)
    assert payload_w["rejudge"]["called"] is True and payload_w["rejudge"]["result"]["unblocked"] is True
    assert w.reload(r3)["status"] == "not_converged"

    # 不需要 continue，再送第 4 轮不再被退回的那条记录拦住。
    w.script = Script()
    r4 = w.submit(1, rel=rel_unblock)
    assert r4.row["status"] == "converged", r4.row
    assert {lane for lane, _wid, _turn in r4.spawned} == set(prv.REVIEW_LANES)

    # 路径二：停下 → 入口退回一次 → 两条全部放行 → 重算直接改成 converged，第 1 部分状态就是通过。
    rel_pass = "wip/p33_gate_reject_pass/plan.md"
    w.write_plan(plan_text(purpose=tuple(sentences)), rel=rel_pass)
    w.script = Script(findings={"forward1": [_trend_p1(s, i + 1) for i, s in enumerate(sentences[:2])]})
    assert w.submit(1, rel=rel_pass).row["status"] == "not_converged"
    assert w.submit(1, rel=rel_pass).row["status"] == "not_converged"
    r3_p = w.submit(1, rel=rel_pass)
    assert (r3_p.row["status"], r3_p.row["round_no"]) == ("needs_user", 3)
    rej_p = w.submit(1, rel=rel_pass)
    assert rej_p.spawned == [] and rej_p.row["status"] == "needs_user"

    for f in [f for f in w.findings(r3_p) if f["kind"] == "P1"]:
        assert w.cmd_waive(f["id"], f"放行问题 {f['id']}。")[0] == 0
    assert w.reload(r3_p)["status"] == "converged"
    with w.db.readonly() as conn:
        st = prv.query_plan_part_state(conn, w.root, rel_pass, 1, plan_path=w.plan_repo / rel_pass)
    assert st.passed is True and int(st.record["id"]) == r3_p.review_id


def test_s11_next_round_report_is_new_finding_never_auto_reused(world: World) -> None:
    """下一轮再报一律按新的一条计入并照常挡，不自动沿用、不写沿用通知；要放行时由主会话对新 ID 带原话登记。"""
    w = world
    w.enable_triple(with_checkers=True)

    # 1. 已成立的无编号 P1 下一轮再报（就算同一句、同一小节）：不自动沿用，照常挡，也不写通知。
    w.script = Script(findings={"forward1": [p1_finding(S_BAD)]})
    r1 = w.submit(1)
    p1 = w.one(r1, kind="P1")
    assert w.cmd_object(p1["id"])[0] == 0
    ans_ok = "这个 P1 我判作者对，逻辑没有漏洞。"
    assert w.cmd_decide(p1["id"], ans_ok, decision="author")[0] == 0
    assert w.reload(r1)["status"] == "converged"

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
    assert r2.row["status"] == "not_converged", r2.row["reason"]
    p1_r2 = w.one(r2, kind="P1")
    assert p1_r2["status"] == ps.FINDING_STATUS_OPEN
    assert len(w.notices(po.NOTICE_REUSED)) == notices_before
    # 主会话带着同一句原话对新 ID 登记后通过。
    assert w.cmd_waive(p1_r2["id"], ans_ok)[0] == 0
    assert w.reload(r2)["status"] == "converged"

    # 2. 有编号违反换到另一小节再报同样按新问题计入、可独立提异议。
    rel_sec = "wip/s11_section/plan.md"
    w.write_plan(plan_text(purpose=(S_BAD, S_THIRD), direction=(S_OTHER,)), rel=rel_sec)
    w.script = Script(adv_violations={"57": S_BAD})
    rs1 = w.submit(1, rel=rel_sec)
    f57 = w.one(rs1, rule_id=57)
    assert w.cmd_object(f57["id"])[0] == 0
    assert w.cmd_decide(f57["id"], "第 57 条判作者对。", decision="author")[0] == 0

    w.write_plan(plan_text(purpose=(S_BAD_CHANGED, S_THIRD), direction=(S_BAD,)), rel=rel_sec)
    w.script = Script(adv_violations={"57": S_BAD})
    rs2 = w.submit(1, rel=rel_sec)
    f57_other_sec = w.one(rs2, rule_id=57)
    assert f57_other_sec["locator"] != f57["locator"]
    assert rs2.row["status"] == "not_converged"
    assert w.cmd_object(f57_other_sec["id"])[0] == 0


def test_s11_other_place_counts_as_new_without_same_place_recheck(world: World) -> None:
    """T32c：不是同一处时，无论有规则编号还是无编号 P0/P1，一律直接按新问题计入，不再派 same_place 复核。"""
    w = world
    w.enable_triple(with_checkers=True)

    # 一、有规则编号的违反：先定下第 57 条在 S_BAD（目的），再报第 57 条在 S_OTHER（方向）。
    rel_num = "wip/s11_numbered/plan.md"
    w.write_plan(plan_text(), rel=rel_num)
    w.script = Script(adv_violations={"57": S_BAD})
    rn1 = w.submit(1, rel=rel_num)
    fn1 = w.one(rn1, rule_id=57)
    assert w.cmd_object(fn1["id"])[0] == 0
    assert w.cmd_decide(fn1["id"], "目的小节里第 57 条这一处判作者对。", decision="author")[0] == 0
    assert w.reload(rn1)["status"] == "converged"

    w.script = Script(adv_violations={"57": S_OTHER})
    rn2 = w.submit(1, rel=rel_num)
    assert rn2.row["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in rn2.row["reason"]
    assert w.one(rn2, rule_id=57)["status"] == ps.FINDING_STATUS_OPEN

    # 二、无编号 P1：定下 S_BAD 后，换一句（S_OTHER）直接按新问题计入，不派模型猜。
    rel_p1 = "wip/s11_unnumbered/plan.md"
    w.write_plan(plan_text(), rel=rel_p1)
    w.script = Script(findings={"forward1": [p1_finding(S_BAD)]})
    ru1 = w.submit(1, rel=rel_p1)
    fp1 = w.one(ru1, kind="P1")
    assert w.cmd_object(fp1["id"])[0] == 0
    assert w.cmd_decide(fp1["id"], "这个无编号 P1 我判作者对。", decision="author")[0] == 0
    assert w.reload(ru1)["status"] == "converged"

    w.script = Script(findings={"forward1": [p1_finding(S_OTHER)]})
    ru2 = w.submit(1, rel=rel_p1)
    assert ru2.row["status"] == "not_converged" and pl.BLOCK_REASON_MUST_FIX in ru2.row["reason"]
    assert w.one(ru2, kind="P1")["status"] == ps.FINDING_STATUS_OPEN


# ---------------------------------------------------------------------------
# 两条守底线用例
# ---------------------------------------------------------------------------


def test_guardrail_waive_refuses_author_claimed_consent_without_transcript_quote(world: World) -> None:
    """AI 转述短句「使用者已同意」→ waive 拒收、不改问题状态、不写库。"""
    w = world
    w.enable_triple(with_checkers=True)
    w.script = Script(adv_violations={"57": S_BAD})
    r1 = w.submit(1)
    f1 = w.one(r1, rule_id=57)

    rc, out_txt, _ = w.cmd_waive(f1["id"], "使用者已同意", as_json=True)
    assert rc == 1
    out = json.loads(out_txt)
    assert out["released"] is False and out["outcome"] == uq.OUTCOME_REFUSED
    assert w.finding(f1["id"])["status"] == ps.FINDING_STATUS_OPEN
    assert w.reload(r1)["status"] == "not_converged"
    with w.db.readonly() as conn:
        assert conn.execute("SELECT COUNT(*) FROM user_quotes").fetchone()[0] == 0


def test_guardrail_waive_and_decide_require_author_family(world: World) -> None:
    """T32b/T32c：waive 不再要求 --author-family，不带也能放行。"""
    w = world
    w.enable_triple(with_checkers=True)
    w.script = Script(adv_violations={"57": S_BAD})
    r1 = w.submit(1)
    f1 = w.one(r1, rule_id=57)
    quote = "第 57 条这一处我确认放行。"

    rc_w, out_w, err_w = w.cmd_waive(f1["id"], quote, as_json=True)
    assert rc_w == 0, (out_w, err_w)
    assert json.loads(out_w)["released"] is True
    assert w.finding(f1["id"])["status"] == ps.FINDING_STATUS_WAIVED
    assert w.reload(r1)["status"] == "converged"


def test_single_model_part1_converges_without_three_families(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T31 端到端：只有一个模型（opus_acc01），启用通过并跑 1 正 1 反收敛，状态命令标明单正向。"""
    w = World(tmp_path / "single_e2e", monkeypatch, review_workers=["opus_acc01"])

    assert w.gate("enable", scheme="triple") == 0
    assert w.scheme() == "triple"

    r = w.submit(1)
    assert r.row["status"] == "converged", r.row["reason"]
    assert r.row["converged"] == 1
    lanes = w.db.get_lane_rows(r.review_id)
    assert {ln["lane"] for ln in lanes if ln["status"] == "valid"} == {"forward1", "adversary"}
    assert "forward2" not in {ln["lane"] for ln in lanes}
    assert "正向一路、反方一路" in str(r.row["reason"])
    assert "本轮正向一路、反方一路" in str(r.row["user_notice"])

    rc_st, st_out, st_err = w.run_cli("plan-review", "status", "--plan", str(w.plan), "--state-dir", str(w.state_dir))
    assert rc_st == 0, (st_out, st_err)
    assert "forward2 正向第二路：未派（本轮正向只跑了一路）" in st_out
