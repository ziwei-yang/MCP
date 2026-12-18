"""Weekly fixed calibration benchmark (plan part 2, §4).

- 2–3 lightweight, read-only ``explore`` questions against a dedicated minimal git fixture (no ``AGENTS.md``,
  no ``rules/``) so the injected prompt — and therefore ``prompt_sha256`` — stays constant over weeks.
- ``prompt_sha256`` is the sha256 of ``BrokerService._build_full_prompt(...)``'s return value (never a
  hand-assembled prompt).
- One run per question per eligible worker, serial, never retried. Skipped workers create no task.
- Outcomes are mutually exclusive and classified in order:
  ``skipped`` > ``blocked_quota`` > ``rate_limited`` > ``driver_error`` > ``quality_fail`` > ``passed``.
  Quota blocks / 429s are never counted as quality failures.
- ``checks_json`` stores only per-check pass/fail + expected/actual values, never conclusion text.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import TYPE_CHECKING, Any
import uuid

from .analytics import BENCHMARK_ORIGIN, load_peak_window
from .db import BrokerDBError
from .git_ops import inspect_repo_baseline
from .models import ErrorCode, RoleMode

if TYPE_CHECKING:  # pragma: no cover
    from .runner import BrokerService

BENCHMARK_ROLE = "explore"
CHECK_KINDS = ("regex", "contains", "json_equals", "json_number")
STATUSES = ("skipped", "blocked_quota", "rate_limited", "driver_error", "quality_fail", "passed")
BLOCKED_QUOTA_CODES = frozenset({ErrorCode.QUOTA_BLOCKED.value, ErrorCode.QUOTA_EXCEEDED.value,
                                 ErrorCode.COOLDOWN.value})
RATE_LIMIT_CODES = frozenset({ErrorCode.TRANSIENT_RATE_LIMIT.value})
CLI_VERSION_TIMEOUT_SECONDS = 10
_MAX_ACTUAL_STR = 64
_MAX_ACTUAL_ITEMS = 20


@dataclass(frozen=True)
class Check:
    check_id: str
    kind: str  # one of CHECK_KINDS
    expected: Any
    key: str | None = None  # JSON key for json_* kinds
    tol: float = 1e-9


@dataclass(frozen=True)
class BenchmarkQuestion:
    question_id: str
    prompt: str  # fixed text
    checks: tuple[Check, ...]  # objective automatic checks
    reference_answer: str  # known-good final JSON line (self-test of the checks)


_JSON_TAIL = "Do not modify any file. End your response with exactly one line of compact JSON and nothing after it: "

BENCHMARK_QUESTIONS: tuple[BenchmarkQuestion, ...] = (
    BenchmarkQuestion(
        question_id="inventory_totals",
        prompt=(
            "Read `inventory.csv` in this repository. Count the data rows (excluding the header), sum the `qty` "
            "column, and find the `sku` with the highest `unit_price`. "
            + _JSON_TAIL + '{"rows": <int>, "qty_total": <int>, "top_sku": "<sku>"}'
        ),
        checks=(
            Check("rows", "json_number", 4, key="rows"),
            Check("qty_total", "json_number", 42, key="qty_total"),
            Check("top_sku", "json_equals", "C-400", key="top_sku"),
        ),
        reference_answer='{"rows": 4, "qty_total": 42, "top_sku": "C-400"}',
    ),
    BenchmarkQuestion(
        question_id="python_symbols",
        prompt=(
            "Read `calc.py` in this repository. List the names of all top-level functions in definition order, "
            "give the value of `MAX_RETRIES`, and compute the return value of `scale(2)` using its default "
            "argument. " + _JSON_TAIL + '{"functions": [<names>], "max_retries": <int>, "scale_of_2": <int>}'
        ),
        checks=(
            Check("functions", "json_equals", ["add", "scale", "clamp"], key="functions"),
            Check("max_retries", "json_number", 5, key="max_retries"),
            Check("scale_of_2", "json_number", 6, key="scale_of_2"),
        ),
        reference_answer='{"functions": ["add", "scale", "clamp"], "max_retries": 5, "scale_of_2": 6}',
    ),
    BenchmarkQuestion(
        question_id="config_facts",
        prompt=(
            "Read `config.json` in this repository. Report the `service` name, the `version` string, and the "
            "number of entries in `endpoints`. "
            + _JSON_TAIL + '{"service": "<name>", "version": "<x.y.z>", "endpoint_count": <int>}'
        ),
        checks=(
            Check("version", "regex", r"\b1\.4\.2\b"),
            Check("service", "json_equals", "fixture-api", key="service"),
            Check("endpoint_count", "json_number", 3, key="endpoint_count"),
        ),
        reference_answer='{"service": "fixture-api", "version": "1.4.2", "endpoint_count": 3}',
    ),
)


# ---------------------------------------------------------------------------
# objective checks
# ---------------------------------------------------------------------------


def _last_json_object(text: str) -> dict[str, Any] | None:
    for line in reversed(text.splitlines()):
        s = line.strip().strip("`").strip()
        if not (s.startswith("{") and s.endswith("}")):
            continue
        try:
            val = json.loads(s)
        except ValueError:
            continue
        if isinstance(val, dict):
            return val
    return None


def _safe_actual(val: Any) -> Any:
    """Structured values only — long strings / nested objects are never copied (no conclusion text)."""
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        return val if len(val) <= _MAX_ACTUAL_STR else None
    if isinstance(val, list):
        if len(val) > _MAX_ACTUAL_ITEMS:
            return None
        return [_safe_actual(v) for v in val if isinstance(v, (str, int, float, bool)) or v is None]
    return None


def _num(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        try:
            return float(val.strip())
        except ValueError:
            return None
    return None


def evaluate_checks(question: BenchmarkQuestion, text: str | None) -> list[dict[str, Any]]:
    """Grade ``text`` against the question's checks: ``[{check, kind, key, expected, actual, pass}]``."""
    body = text if isinstance(text, str) else ""
    obj = _last_json_object(body)
    out: list[dict[str, Any]] = []
    for c in question.checks:
        actual: Any = None
        ok = False
        if c.kind == "regex":
            ok = re.search(str(c.expected), body) is not None
            actual = ok
        elif c.kind == "contains":
            ok = str(c.expected) in body
            actual = ok
        elif c.kind == "json_equals":
            actual = obj.get(c.key) if (obj is not None and c.key) else None
            ok = actual == c.expected
        elif c.kind == "json_number":
            raw = obj.get(c.key) if (obj is not None and c.key) else None
            n = _num(raw)
            exp = _num(c.expected)
            ok = n is not None and exp is not None and abs(n - exp) <= c.tol
            actual = raw if isinstance(raw, (int, float)) and not isinstance(raw, bool) else _safe_actual(raw)
        else:  # pragma: no cover - guarded by tests on CHECK_KINDS
            raise ValueError(f"unknown check kind {c.kind!r}")
        out.append({"check": c.check_id, "kind": c.kind, "key": c.key, "expected": c.expected,
                    "actual": _safe_actual(actual), "pass": bool(ok)})
    return out


# ---------------------------------------------------------------------------
# fixture
# ---------------------------------------------------------------------------

FIXTURE_FILES: dict[str, str] = {
    "README.md": (
        "# Benchmark fixture\n\n"
        "Static, read-only calibration fixture for agent-broker weekly benchmark runs. Do not edit.\n"
    ),
    "inventory.csv": (
        "sku,name,qty,unit_price\n"
        "A-100,bolt,12,0.25\n"
        "A-200,nut,7,0.10\n"
        "B-300,washer,15,0.05\n"
        "C-400,bracket,8,2.50\n"
    ),
    "calc.py": (
        '"""Tiny helpers for the benchmark fixture."""\n\n'
        "MAX_RETRIES = 5\n"
        "DEFAULT_SCALE = 3\n\n\n"
        "def add(a, b):\n    return a + b\n\n\n"
        "def scale(x, factor=DEFAULT_SCALE):\n    return x * factor\n\n\n"
        "def clamp(x, lo, hi):\n    return max(lo, min(hi, x))\n"
    ),
    "config.json": json.dumps(
        {"endpoints": ["/health", "/items", "/items/{id}"], "retries": 3, "service": "fixture-api",
         "version": "1.4.2"},
        indent=2, sort_keys=True,
    ) + "\n",
}
FORBIDDEN_FIXTURE_PATHS = ("AGENTS.md", "CLAUDE.md", "rules")
_FIXED_DATE = "2026-01-01T00:00:00+00:00"
_GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "agent-broker benchmark",
    "GIT_AUTHOR_EMAIL": "benchmark@agent-broker.invalid",
    "GIT_AUTHOR_DATE": _FIXED_DATE,
    "GIT_COMMITTER_NAME": "agent-broker benchmark",
    "GIT_COMMITTER_EMAIL": "benchmark@agent-broker.invalid",
    "GIT_COMMITTER_DATE": _FIXED_DATE,
}
_GIT_FLAGS = ("-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false",
              "-c", "init.templateDir=")


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **_GIT_IDENTITY}
    return subprocess.run(["git", *_GIT_FLAGS, "-C", str(root), *args], capture_output=True, text=True,
                          check=check, env=env, timeout=30)


def default_fixture_root(state_dir: Path) -> Path:
    return Path(state_dir) / "benchmark" / "fixture"


def ensure_fixture(root: Path) -> Path:
    """Idempotently create the minimal benchmark git repo at ``root`` and return its resolved path.

    Fresh/empty dir -> ``git init`` + one commit with fixed author/timestamp (deterministic oid).
    Existing fixture -> tampered fixture files are restored from the canonical content.
    Refuses (``RuntimeError``) a non-empty foreign directory, ``AGENTS.md`` / ``CLAUDE.md`` / ``rules/``,
    or any leftover dirt; never deletes anything.
    """
    root = Path(root).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()
    for name in FORBIDDEN_FIXTURE_PATHS:
        if (root / name).exists():
            raise RuntimeError(f"benchmark fixture {root} must not contain {name}")
    if not (root / ".git").exists():
        if any(root.iterdir()):
            raise RuntimeError(f"refusing to initialise benchmark fixture in non-empty directory {root}")
        _git(root, "init", "-q")
        _git(root, "symbolic-ref", "HEAD", "refs/heads/main")
    for name, content in FIXTURE_FILES.items():
        p = root / name
        if not p.is_file() or p.read_text(encoding="utf-8") != content:
            p.write_text(content, encoding="utf-8")
    if _git(root, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode != 0:
        _git(root, "add", "--", *sorted(FIXTURE_FILES))
        _git(root, "commit", "-q", "-m", "benchmark fixture")
    dirty = _git(root, "status", "--porcelain", "-uall").stdout.strip()
    if dirty:
        raise RuntimeError(f"benchmark fixture {root} has unexpected changes:\n{dirty}")
    baseline = inspect_repo_baseline(root, require_clean=True)
    if baseline.repo_root != root:
        raise RuntimeError(f"benchmark fixture {root} resolved to repo root {baseline.repo_root}")
    return root


# ---------------------------------------------------------------------------
# runner
# ---------------------------------------------------------------------------


def _cli_version(binary: str) -> str | None:
    """First line of ``<binary> --version``; ``None`` on any failure."""
    try:
        proc = subprocess.run([binary, "--version"], capture_output=True, text=True,
                              timeout=CLI_VERSION_TIMEOUT_SECONDS, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if proc.returncode != 0:
        return None
    lines = (proc.stdout or proc.stderr or "").strip().splitlines()
    return lines[0].strip()[:200] if lines else None


def classify_outcome(result: dict[str, Any] | None, *, error: BaseException | None = None) -> str:
    """Map a ``run_turn`` result (or raised error) to an infrastructure status, or ``"completed"``.

    Order: blocked_quota (quota codes or claim failure without attempt) > rate_limited > driver_error.
    """
    if error is not None:
        code = error.code.value if isinstance(error, BrokerDBError) else None
        if code in BLOCKED_QUOTA_CODES:
            return "blocked_quota"
        if code in RATE_LIMIT_CODES:
            return "rate_limited"
        return "driver_error"
    res = result or {}
    summary = res.get("summary") if isinstance(res.get("summary"), dict) else {}
    code = res.get("error_code") or summary.get("error_code")
    status = res.get("status")
    if code in BLOCKED_QUOTA_CODES:
        return "blocked_quota"
    if status != "completed" and not res.get("attempt_id") and "detail" in res:
        return "blocked_quota"  # claim failed: no attempt was started
    if code in RATE_LIMIT_CODES:
        return "rate_limited"
    if status != "completed" or code:
        return "driver_error"
    return "completed"


def _eligible(config: Any, wid: str) -> bool:
    w = config.workers[wid]
    acct = config.accounts.get(w.account)
    if not w.enabled or acct is None or not acct.enabled:
        return False
    drv = config.drivers.get(acct.driver)
    return drv is not None and RoleMode.READ_ONLY in drv.capabilities


def _prompt_sha(svc: "BrokerService", task: dict[str, Any], turn: dict[str, Any], driver_id: str) -> str:
    full = svc._build_full_prompt(task, turn, Path(str(task["workdir"])), driver_id)
    return hashlib.sha256(full.encode("utf-8")).hexdigest()


def _attempt_row(svc: "BrokerService", task_id: str | None, attempt_id: str | None) -> dict[str, Any]:
    if not task_id:
        return {}
    with svc.db.readonly() as conn:
        if attempt_id:
            r = conn.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
        else:
            r = conn.execute("SELECT * FROM attempts WHERE task_id = ? ORDER BY started_at DESC, attempt_id DESC "
                             "LIMIT 1", (task_id,)).fetchone()
    return dict(r) if r is not None else {}


def _store(svc: "BrokerService", row: dict[str, Any]) -> None:
    with svc.db.immediate() as conn:
        conn.execute(
            "INSERT INTO benchmark_runs(run_id, task_id, attempt_id, worker_id, account_id, driver, model_id, effort, "
            "cli_version, prompt_sha256, question_id, peak_offpeak, started_at, ended_at, status, checks_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (row["run_id"], row["task_id"] or row["db_task_id"], row["attempt_id"], row["worker_id"],
             row["account_id"], row["driver"], row["model_id"], row["effort"], row["cli_version"],
             row["prompt_sha256"], row["question_id"], row["peak_offpeak"], row["started_at"], row["ended_at"],
             row["status"], json.dumps(row["checks"], ensure_ascii=False, sort_keys=True)),
        )


def run_benchmark(
    svc: "BrokerService",
    *,
    only: str | None = None,
    question: str | None = None,
    fixture_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Run each selected question once on each selected worker (serial, no retries) and persist results."""
    config, _warnings = svc.load_config()
    wids = sorted(config.workers)
    if only is not None:
        if only not in config.workers:
            raise ValueError(f"unknown worker {only!r}")
        wids = [only]
    questions = list(BENCHMARK_QUESTIONS)
    if question is not None:
        questions = [q for q in questions if q.question_id == question]
        if not questions:
            raise ValueError(f"unknown benchmark question {question!r}")
    fixture = ensure_fixture(fixture_root or default_fixture_root(svc.state_dir))
    peak = load_peak_window(config=config)
    run_id = f"bench-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:6]}"
    versions: dict[str, str | None] = {}
    results: list[dict[str, Any]] = []

    for q in questions:
        for wid in wids:
            w = config.workers[wid]
            acct = config.accounts.get(w.account)
            driver_id = acct.driver if acct is not None else "unknown"
            started = time.time()
            row: dict[str, Any] = {
                "run_id": run_id, "task_id": None, "db_task_id": None, "attempt_id": None, "worker_id": wid,
                "account_id": w.account, "driver": driver_id, "model_id": w.model, "effort": w.effort,
                "cli_version": None, "prompt_sha256": None, "question_id": q.question_id,
                "peak_offpeak": "peak" if peak.is_peak(started) else "offpeak", "started_at": started,
                "ended_at": None, "status": "skipped", "checks": [],
            }
            if not _eligible(config, wid):
                # no task is created; fingerprint still comes from _build_full_prompt (synthetic task dict)
                row["db_task_id"] = f"skipped:{wid}:{q.question_id}"
                row["prompt_sha256"] = _prompt_sha(
                    svc, {"task_id": "", "role": BENCHMARK_ROLE, "origin": BENCHMARK_ORIGIN,
                          "repo_root": str(fixture), "workdir": str(fixture)},
                    {"turn_id": 1, "prompt": q.prompt}, driver_id)
                row["ended_at"] = started
                _store(svc, row)
                results.append(row)
                continue

            drv = config.drivers.get(driver_id)
            binary = getattr(drv, "binary", None) or driver_id
            if binary not in versions:
                versions[binary] = _cli_version(binary)
            row["cli_version"] = versions[binary]

            result: dict[str, Any] | None = None
            error: BaseException | None = None
            try:
                created = svc.create_task(role=BENCHMARK_ROLE, prompt=q.prompt, workdir=str(fixture),
                                          worker=wid, origin=BENCHMARK_ORIGIN,
                                          title=f"benchmark {q.question_id}", step="benchmark")
                row["task_id"] = str(created["task_id"])
                task, turn = svc.db.get_task_and_turn(row["task_id"], 1)
                row["prompt_sha256"] = _prompt_sha(svc, task, turn, driver_id)
                result = svc.run_turn(row["task_id"], 1, worker=wid)
            except Exception as exc:  # noqa: BLE001 - classified, never retried
                error = exc
            if row["prompt_sha256"] is None:
                row["prompt_sha256"] = _prompt_sha(
                    svc, {"task_id": "", "role": BENCHMARK_ROLE, "origin": BENCHMARK_ORIGIN,
                          "repo_root": str(fixture), "workdir": str(fixture)},
                    {"turn_id": 1, "prompt": q.prompt}, driver_id)
            row["db_task_id"] = row["task_id"] or f"none:{wid}:{q.question_id}"

            outcome = classify_outcome(result, error=error)
            summary = (result or {}).get("summary")
            summary = summary if isinstance(summary, dict) else {}
            att = _attempt_row(svc, row["task_id"], (result or {}).get("attempt_id"))
            row["attempt_id"] = att.get("attempt_id")
            row["model_id"] = summary.get("model_id") or att.get("model_id") or w.model
            row["effort"] = att.get("effort") or w.effort
            if att.get("started_at") is not None:
                row["started_at"] = float(att.get("running_started_at") or att["started_at"])
                row["peak_offpeak"] = "peak" if peak.is_peak(row["started_at"]) else "offpeak"
            row["ended_at"] = float(att["ended_at"]) if att.get("ended_at") is not None else time.time()
            if outcome == "completed":
                checks = evaluate_checks(q, summary.get("conclusion"))
                row["checks"] = checks
                row["status"] = "passed" if checks and all(c["pass"] for c in checks) else "quality_fail"
            else:
                row["status"] = outcome
            _store(svc, row)
            results.append(row)
    for r in results:
        r.pop("db_task_id", None)
    return results
