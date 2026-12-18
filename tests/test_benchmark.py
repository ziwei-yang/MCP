"""T9 — weekly calibration benchmark (plan §4)."""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from agent_broker import benchmark
from agent_broker.benchmark import (
    BENCHMARK_QUESTIONS,
    BenchmarkQuestion,
    Check,
    ensure_fixture,
    evaluate_checks,
    run_benchmark,
)
from agent_broker.db import BrokerDB, BrokerDBError
from agent_broker.git_ops import inspect_repo_baseline
from agent_broker.models import AccountConfig, DriverConfig, ErrorCode, RoleMode, WorkerConfig
from agent_broker.runner import BrokerService

SECRET = "SECRET-NARRATIVE-TEXT"


# ---------------------------------------------------------------------------
# questions & checks
# ---------------------------------------------------------------------------


def test_questions_are_two_or_three_objective_explore_questions() -> None:
    assert 2 <= len(BENCHMARK_QUESTIONS) <= 3
    ids = [q.question_id for q in BENCHMARK_QUESTIONS]
    assert len(set(ids)) == len(ids)
    for q in BENCHMARK_QUESTIONS:
        assert isinstance(q, BenchmarkQuestion)
        assert q.checks and all(isinstance(c, Check) for c in q.checks)
        assert {c.kind for c in q.checks} <= {"regex", "contains", "json_equals", "json_number"}
        assert any(c.kind.startswith("json") for c in q.checks)
        res = evaluate_checks(q, q.reference_answer)
        assert all(r["pass"] for r in res), res
        assert not any(r["pass"] for r in evaluate_checks(q, "I could not find it."))


def test_reference_answers_match_fixture_contents(tmp_path: Path) -> None:
    root = ensure_fixture(tmp_path / "fx")
    with (root / "inventory.csv").open(encoding="utf-8") as fh:
        inv = list(csv.DictReader(fh))
    cfg = json.loads((root / "config.json").read_text(encoding="utf-8"))
    ref = {q.question_id: json.loads(q.reference_answer.strip().splitlines()[-1]) for q in BENCHMARK_QUESTIONS}
    inv_ref = ref["inventory_totals"]
    assert inv_ref["rows"] == len(inv)
    assert inv_ref["qty_total"] == sum(int(r["qty"]) for r in inv)
    assert inv_ref["top_sku"] == max(inv, key=lambda r: float(r["unit_price"]))["sku"]
    assert ref["config_facts"]["endpoint_count"] == len(cfg["endpoints"])
    assert ref["config_facts"]["service"] == cfg["service"]
    ns: dict[str, Any] = {}
    exec(compile((root / "calc.py").read_text(encoding="utf-8"), "calc.py", "exec"), ns)  # noqa: S102 - own fixture
    assert ref["python_symbols"]["max_retries"] == ns["MAX_RETRIES"]
    assert ref["python_symbols"]["scale_of_2"] == ns["scale"](2)


def test_evaluate_checks_records_values_never_text() -> None:
    q = next(q for q in BENCHMARK_QUESTIONS if q.question_id == "inventory_totals")
    text = f"{SECRET} lots of prose\n```json\n{{\"rows\": 4, \"qty_total\": 41, \"top_sku\": \"C-400\"}}\n```"
    res = evaluate_checks(q, text)
    by = {r["check"]: r for r in res}
    assert by["rows"]["pass"] is True and by["rows"]["actual"] == 4
    assert by["qty_total"]["pass"] is False and by["qty_total"]["expected"] == 42 and by["qty_total"]["actual"] == 41
    assert SECRET not in json.dumps(res)
    for r in res:
        assert set(r) >= {"check", "expected", "actual", "pass"}


# ---------------------------------------------------------------------------
# fixture
# ---------------------------------------------------------------------------


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout.strip()


def test_ensure_fixture_minimal_git_repo_idempotent_and_deterministic(tmp_path: Path) -> None:
    root = ensure_fixture(tmp_path / "fx")
    assert root == (tmp_path / "fx").resolve()
    files = sorted(p.name for p in root.iterdir() if p.name != ".git")
    assert 3 <= len(files) <= 5
    assert not (root / "AGENTS.md").exists() and not (root / "rules").exists()
    assert not (root / "CLAUDE.md").exists()
    assert _git(root, "rev-list", "--count", "HEAD") == "1"
    assert _git(root, "status", "--porcelain") == ""
    assert _git(root, "log", "-1", "--format=%an <%ae> %at")  # fixed author
    base = inspect_repo_baseline(root, require_clean=True)
    assert base.repo_root == root
    head = _git(root, "rev-parse", "HEAD")
    assert ensure_fixture(root) == root  # idempotent
    assert _git(root, "rev-parse", "HEAD") == head
    other = ensure_fixture(tmp_path / "fx2")
    assert _git(other, "rev-parse", "HEAD") == head  # fixed author/timestamp -> identical commit


def test_ensure_fixture_restores_modified_file_and_refuses_foreign_dirs(tmp_path: Path) -> None:
    root = ensure_fixture(tmp_path / "fx")
    orig = (root / "inventory.csv").read_text(encoding="utf-8")
    (root / "inventory.csv").write_text("tampered\n", encoding="utf-8")
    ensure_fixture(root)
    assert (root / "inventory.csv").read_text(encoding="utf-8") == orig
    assert _git(root, "status", "--porcelain") == ""

    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("user data\n", encoding="utf-8")
    with pytest.raises(RuntimeError):
        ensure_fixture(foreign)
    assert (foreign / "keep.txt").read_text(encoding="utf-8") == "user data\n"

    (root / "AGENTS.md").write_text("rules\n", encoding="utf-8")
    with pytest.raises(RuntimeError):
        ensure_fixture(root)


# ---------------------------------------------------------------------------
# run_benchmark
# ---------------------------------------------------------------------------


def _cfg() -> Any:
    ro_rw = (RoleMode.READ_ONLY, RoleMode.WRITE)
    drivers = {
        "claude": DriverConfig("claude", "claude", capabilities=ro_rw),
        "codex": DriverConfig("codex", "codex", capabilities=ro_rw),
        "writeonly": DriverConfig("writeonly", "wo", capabilities=(RoleMode.WRITE,)),
        "kimi": DriverConfig("kimi", "kimi", capabilities=ro_rw),
    }
    accounts = {
        "acc_c": AccountConfig("acc_c", "claude"),
        "acc_x": AccountConfig("acc_x", "codex"),
        "acc_wo": AccountConfig("acc_wo", "writeonly"),
        "kimi_acc01": AccountConfig("kimi_acc01", "kimi", enabled=False),
    }
    workers = {
        "w_ok": WorkerConfig("w_ok", "acc_c", "default", "claude-opus-5-5", effort="high"),
        "w_bad": WorkerConfig("w_bad", "acc_c", "default", "claude-opus-5-5"),
        "w_quota": WorkerConfig("w_quota", "acc_x", "default", "gpt-5"),
        "w_429": WorkerConfig("w_429", "acc_x", "default", "gpt-5"),
        "w_proto": WorkerConfig("w_proto", "acc_x", "default", "gpt-5"),
        "w_exc": WorkerConfig("w_exc", "acc_x", "default", "gpt-5"),
        "w_off": WorkerConfig("w_off", "acc_c", "default", "claude-opus-5-5", enabled=False),
        "w_kimi": WorkerConfig("w_kimi", "kimi_acc01", "default", "kimi-k2"),
        "w_wo": WorkerConfig("w_wo", "acc_wo", "default", "wo-model"),
    }
    return SimpleNamespace(drivers=drivers, accounts=accounts, workers=workers, pools={})


class FakeSvc(BrokerService):
    """Real ``_build_full_prompt``; scripted ``run_turn``; ``create_task`` writes through ``BrokerDB``."""

    def __init__(self, tmp_path: Path, behaviours: dict[str, Callable[["FakeSvc", str, str], dict[str, Any]]]):
        self.state_dir = tmp_path / "state"
        self.state_dir.mkdir(parents=True)
        self.config_path = tmp_path / "config.yaml"
        self.db = BrokerDB(self.state_dir / "state.db")
        self.cfg = _cfg()
        self.behaviours = behaviours
        self.created: list[dict[str, Any]] = []
        self.ran: list[tuple[str, int, str | None]] = []
        self.prompts: list[str] = []
        self.create_error: dict[str, Exception] = {}

    def load_config(self) -> tuple[Any, list[str]]:
        return self.cfg, []

    def create_task(self, *, role: str, prompt: str, workdir: str, origin: str | None = None,
                    worker: str | None = None, **kw: Any) -> dict[str, Any]:
        if worker in self.create_error:
            raise self.create_error[worker]
        self.created.append({"role": role, "workdir": workdir, "origin": origin, "worker": worker, **kw})
        base = inspect_repo_baseline(Path(workdir), require_clean=False)
        tid, turn = self.db.create_task(role=role, mode="read_only", prompt=prompt, repo_root=str(base.repo_root),
                                        workdir=str(Path(workdir).resolve()), target_branch=base.target_branch,
                                        base_oid=base.base_oid, origin=origin, requested_worker=worker)
        return {"task_id": tid, "turn_id": turn}

    def _build_full_prompt(self, task: dict[str, Any], turn: dict[str, Any], workdir: Path, driver_id: str) -> str:
        out = super()._build_full_prompt(task, turn, workdir, driver_id)
        self.prompts.append(out)
        return out

    def run_turn(self, task_id: str, turn_id: int, *, worker: str | None = None, **kw: Any) -> dict[str, Any]:
        self.ran.append((task_id, turn_id, worker))
        assert worker is not None
        return self.behaviours[worker](self, task_id, worker)

    def maybe_auto_gc(self) -> None:  # pragma: no cover - never reached
        raise AssertionError


def _insert_attempt(svc: FakeSvc, task_id: str, worker: str, *, status: str, model: str, effort: str | None,
                    error_code: str | None = None, out: int | None = 500) -> str:
    aid = f"att-{task_id}"
    w = svc.cfg.workers[worker]
    drv = svc.cfg.accounts[w.account].driver
    with svc.db.immediate() as conn:
        conn.execute(
            "INSERT INTO attempts(attempt_id, task_id, turn_id, status, worker_id, account_id, driver, quota_scope_id, "
            "model_id, effort, pool_name, tier_name, config_generation, runner_pid, runner_start_time, "
            "lease_expires_at, started_at, ended_at, error_code, output_tokens) "
            "VALUES (?,?,1,?,?,?,?,?,?,?,'p','t',1,1,'x',0,?,?,?,?)",
            (aid, task_id, status, worker, w.account, drv, f"{drv}:h:default", model, effort, 1_796_176_800.0,
             1_796_176_860.0, error_code, out),
        )
    return aid


def _answer(q: BenchmarkQuestion, good: bool) -> str:
    line = q.reference_answer.strip().splitlines()[-1]
    if not good:
        line = json.dumps({k: "wrong" for k in json.loads(line)})
    return f"{SECRET}\nAnalysis...\n{line}"


def _completed(good: bool, resolved: str = "claude-opus-5-5-20261101") -> Callable[..., dict[str, Any]]:
    def run(svc: FakeSvc, task_id: str, worker: str) -> dict[str, Any]:
        task, turn = svc.db.get_task_and_turn(task_id, 1)
        q = next(q for q in BENCHMARK_QUESTIONS if q.prompt == turn["prompt"])
        aid = _insert_attempt(svc, task_id, worker, status="completed", model="claude-opus-5-5", effort="high")
        return {"task_id": task_id, "turn_id": 1, "attempt_id": aid, "status": "completed",
                "summary": {"conclusion": _answer(q, good), "model_id": resolved, "error_code": None}}
    return run


def _claim_fail(svc: FakeSvc, task_id: str, worker: str) -> dict[str, Any]:
    return {"task_id": task_id, "turn_id": 1, "status": "failed", "error_code": "quota_blocked", "detail": "x"}


def _rate_limited(svc: FakeSvc, task_id: str, worker: str) -> dict[str, Any]:
    _insert_attempt(svc, task_id, worker, status="failed", model="gpt-5", effort=None,
                    error_code="transient_rate_limit")
    return {"task_id": task_id, "turn_id": 1, "status": "failed", "error_code": "transient_rate_limit",
            "summary": f"{SECRET} 429"}


def _protocol_error(svc: FakeSvc, task_id: str, worker: str) -> dict[str, Any]:
    task, turn = svc.db.get_task_and_turn(task_id, 1)
    q = next(q for q in BENCHMARK_QUESTIONS if q.prompt == turn["prompt"])
    aid = _insert_attempt(svc, task_id, worker, status="failed", model="gpt-5", effort=None,
                          error_code="protocol_error")
    # even a correct-looking conclusion must not be graded when the driver failed
    return {"task_id": task_id, "turn_id": 1, "attempt_id": aid, "status": "failed",
            "summary": {"conclusion": _answer(q, True), "model_id": "gpt-5", "error_code": "protocol_error"}}


def _quota_exceeded_429(svc: FakeSvc, task_id: str, worker: str) -> dict[str, Any]:
    _insert_attempt(svc, task_id, worker, status="failed", model="gpt-5", effort=None, error_code="quota_exceeded")
    return {"task_id": task_id, "turn_id": 1, "status": "failed", "error_code": "quota_exceeded", "summary": "s"}


def _raise_rate(svc: FakeSvc, task_id: str, worker: str) -> dict[str, Any]:
    raise BrokerDBError(ErrorCode.TRANSIENT_RATE_LIMIT, "429")


@pytest.fixture()
def svc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeSvc:
    monkeypatch.setattr(benchmark, "_cli_version", lambda binary: {"claude": "claude 9.9.9"}.get(binary))
    return FakeSvc(
        tmp_path,
        {
            "w_ok": _completed(True),
            "w_bad": _completed(False),
            "w_quota": _claim_fail,
            "w_429": _rate_limited,
            "w_proto": _protocol_error,
            "w_exc": _raise_rate,
        },
    )


def _db_rows(svc: FakeSvc) -> list[dict[str, Any]]:
    with svc.db.readonly() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM benchmark_runs ORDER BY worker_id, question_id")]


def test_run_benchmark_classification_and_skips(svc: FakeSvc, tmp_path: Path) -> None:
    q = BENCHMARK_QUESTIONS[0]
    res = run_benchmark(svc, question=q.question_id, fixture_root=tmp_path / "fx")
    by = {r["worker_id"]: r for r in res}
    assert set(by) == set(svc.cfg.workers)
    assert by["w_ok"]["status"] == "passed"
    assert by["w_bad"]["status"] == "quality_fail"
    assert by["w_quota"]["status"] == "blocked_quota"
    assert by["w_429"]["status"] == "rate_limited"
    assert by["w_proto"]["status"] == "driver_error"
    assert by["w_exc"]["status"] == "rate_limited"
    for wid in ("w_off", "w_kimi", "w_wo"):
        assert by[wid]["status"] == "skipped"
    # skipped workers never create a task and are never run
    ran_workers = {w for _, _, w in svc.ran}
    assert ran_workers == {"w_ok", "w_bad", "w_quota", "w_429", "w_proto", "w_exc"}
    with svc.db.readonly() as conn:
        n_tasks = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        origins = {r[0] for r in conn.execute("SELECT origin FROM tasks")}
    assert n_tasks == 6 and origins == {"benchmark"}
    # one task per (question, worker), run once on turn 1, no retries
    assert len(svc.ran) == 6 and all(t == 1 for _, t, _ in svc.ran)
    assert all(c["role"] == "explore" and c["origin"] == "benchmark" for c in svc.created)
    assert {Path(c["workdir"]).resolve() for c in svc.created} == {(tmp_path / "fx").resolve()}
    # quota / 429 are never quality failures; checks only graded for completed answers
    for wid in ("w_quota", "w_429", "w_proto", "w_exc"):
        assert by[wid]["checks"] == []
    assert all(c["pass"] for c in by["w_ok"]["checks"])
    assert not all(c["pass"] for c in by["w_bad"]["checks"])
    stored = _db_rows(svc)
    assert len(stored) == len(svc.cfg.workers)
    assert {r["status"] for r in stored} >= {"passed", "quality_fail", "blocked_quota", "rate_limited",
                                              "driver_error", "skipped"}
    blob = json.dumps(stored) + json.dumps(res, default=str)
    assert SECRET not in blob


def test_run_benchmark_records_prompt_sha_from_build_full_prompt(svc: FakeSvc, tmp_path: Path) -> None:
    q = BENCHMARK_QUESTIONS[1]
    res = run_benchmark(svc, only="w_ok", question=q.question_id, fixture_root=tmp_path / "fx")
    (r,) = [x for x in res if x["worker_id"] == "w_ok"]
    assert svc.prompts, "_build_full_prompt must be used"
    assert r["prompt_sha256"] == hashlib.sha256(svc.prompts[-1].encode("utf-8")).hexdigest()
    assert q.prompt in svc.prompts[-1]
    (row,) = [x for x in _db_rows(svc) if x["worker_id"] == "w_ok"]
    assert row["prompt_sha256"] == r["prompt_sha256"]
    assert row["model_id"] == "claude-opus-5-5-20261101"  # resolved model, not the configured one
    assert row["effort"] == "high"
    assert row["cli_version"] == "claude 9.9.9"
    assert row["peak_offpeak"] in ("peak", "offpeak")
    assert row["attempt_id"] == f"att-{row['task_id']}"
    checks = json.loads(row["checks_json"])
    assert checks and all(set(c) >= {"check", "expected", "actual", "pass"} for c in checks)
    # same fixture + same question -> stable fingerprint across runs
    res2 = run_benchmark(svc, only="w_ok", question=q.question_id, fixture_root=tmp_path / "fx")
    assert res2[0]["prompt_sha256"] == r["prompt_sha256"]
    assert res2[0]["run_id"] != r["run_id"]


def test_run_benchmark_skipped_and_executed_prompt_sha_match(svc: FakeSvc, tmp_path: Path) -> None:
    q = BENCHMARK_QUESTIONS[0]
    res = run_benchmark(svc, question=q.question_id, fixture_root=tmp_path / "fx")
    by = {r["worker_id"]: r for r in res}
    # w_ok (executed) and w_off (skipped, disabled) share the same claude driver
    assert by["w_off"]["status"] == "skipped" and by["w_ok"]["status"] == "passed"
    assert by["w_off"]["prompt_sha256"] == by["w_ok"]["prompt_sha256"]
    # benchmark prompts never carry the non-benchmark explore efficiency block
    assert svc.prompts and all("### Read Efficiency" not in p for p in svc.prompts)


def test_run_benchmark_filters_and_failed_cli_version(svc: FakeSvc, tmp_path: Path) -> None:
    res = run_benchmark(svc, only="w_429", fixture_root=tmp_path / "fx")
    assert {r["worker_id"] for r in res} == {"w_429"}
    assert {r["question_id"] for r in res} == {q.question_id for q in BENCHMARK_QUESTIONS}
    assert all(r["status"] == "rate_limited" for r in res)
    assert all(r["cli_version"] is None for r in res)  # codex --version failed -> None
    with pytest.raises(ValueError):
        run_benchmark(svc, only="nope", fixture_root=tmp_path / "fx")
    with pytest.raises(ValueError):
        run_benchmark(svc, question="nope", fixture_root=tmp_path / "fx")
    # skipped-only selection creates no task at all
    before = len(svc.ran)
    res_skip = run_benchmark(svc, only="w_kimi", fixture_root=tmp_path / "fx")
    assert all(r["status"] == "skipped" for r in res_skip) and len(svc.ran) == before


def test_run_benchmark_create_task_quota_error_and_429_after_attempt(tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(benchmark, "_cli_version", lambda binary: None)
    svc = FakeSvc(tmp_path, {"w_quota": _quota_exceeded_429})
    svc.create_error["w_429"] = BrokerDBError(ErrorCode.QUOTA_BLOCKED, "blocked")
    q = BENCHMARK_QUESTIONS[0].question_id
    a = run_benchmark(svc, only="w_quota", question=q, fixture_root=tmp_path / "fx")
    b = run_benchmark(svc, only="w_429", question=q, fixture_root=tmp_path / "fx")
    assert a[0]["status"] == "blocked_quota"
    assert b[0]["status"] == "blocked_quota"
    assert b[0]["task_id"] is None
    assert len(_db_rows(svc)) == 2


def test_cli_version_helper_returns_none_on_failure() -> None:
    assert benchmark._cli_version("definitely-not-a-real-binary-xyz") is None
