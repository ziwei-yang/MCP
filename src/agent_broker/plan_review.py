"""Plan path canonicalization, body fingerprinting, and plan-review binding helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from typing import Any, Callable, Sequence, TYPE_CHECKING

from agent_broker import plan_text
from agent_broker.db import (
    BrokerDBError,
    PLAN_GATE_ENABLED_FLAG_KEY,
    PLAN_GATE_FIRST_ENABLED_AT_FLAG_KEY,
    PLAN_GATE_REVIEW_SCHEME_FLAG_KEY,
    query_latest_plan_review_for_plan,
)
from agent_broker.models import (
    ApplyStatus,
    AttemptStatus,
    BLOCKED_TASK_APPLY_STATUSES,
    ErrorCode,
    ReviewVerdict,
)
from agent_broker.principles import (
    _is_linked_worktree_gitdir,
    _read_gitfile_gitdir,
    _resolve_common_git_dir,
    _resolve_git_main_checkout,
)
from agent_broker.rule_book import incomplete_reason, load_rule_book
from agent_broker.rule_dict import classify_rel_path, load_dictionary_for_apply

if TYPE_CHECKING:  # pragma: no cover - typing only
    from agent_broker.config import PlanReviewSettings
    from agent_broker.db import BrokerDB

# Standalone marker line separating the reviewed plan body from post-body review records/status.
PLAN_BODY_END_MARKER = "<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->"
_PLAN_BODY_END_MARKER_BYTES = PLAN_BODY_END_MARKER.encode("utf-8")

VALID_PLAN_PARTS: frozenset[int] = frozenset({1, 2})
PLAN_REVIEW_ROLES: frozenset[str] = frozenset({"review", "code_review", "plan_review"})
APPLY_CATEGORY_MECHANICAL_BATCH = "mechanical_batch"
VALID_APPLY_CATEGORIES: frozenset[str] = frozenset({APPLY_CATEGORY_MECHANICAL_BATCH})

# Canonical single-lane reasons for plan reviews (persisted in plan_reviews.single_lane_reason).
SINGLE_LANE_POOL_DEGRADED = "pool_degraded"
SINGLE_LANE_STICKY_RESUME = "sticky_single_resume"
SINGLE_LANE_EXPLICIT_WORKER = "explicit_worker"
SINGLE_LANE_CONFIG_SINGLE = "config_single"

VALID_MANDATORY_ANSWERS: frozenset[str] = frozenset({"有", "没有", "不适用"})
VALID_OVERDO_ANSWERS: frozenset[str] = frozenset({"有", "没有"})
PLAN_REVIEW_RESULT_PREFIX = "PLAN_REVIEW_RESULT"

MALFORMED_PLAN_DECLARATION_CODE = "malformed_plan_declaration"

_DECL_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_DECL_BLOCKQUOTE_RE = re.compile(r"^\s*>")
_PROMPT_PLAN_PATH_RE = re.compile(r"^ {0,3}计划路径[：:](.*)$")
_PROMPT_PLAN_PART_RE = re.compile(r"^ {0,3}审核部分[：:](.*)$")

_FORMAL_DECL_USAGE = (
    "正确写法：传 plan_paths=[\"<计划路径>\", ...] 或 apply_category=\"mechanical_batch\"（二选一）。"
)
_NOTE_DECL_USAGE = (
    "正确写法：在 note 中写独立 token plan=<路径>（含空格用 plan=\"<路径>\"，多份计划重复写）"
    "或 category=mechanical_batch（二选一）。"
)
_PROMPT_APPLY_DECL_USAGE = (
    "正确写法：在任务书中独占一行写 `计划路径：<路径>`（兼容半角冒号，多份计划写多行，"
    "行首最多 3 空格，不要放在代码块或 `>` 引用中）。"
)
_PROMPT_REVIEW_DECL_USAGE = (
    "正确写法：在审计划任务书中各独占一行写 `计划路径：<主仓内单份计划路径>` 与 `审核部分：1` 或 `审核部分：2`"
    "（兼容半角冒号，行首最多 3 空格，不要放在代码块或 `>` 引用中）。"
)

_RESULT_LINE_RE = re.compile(
    r"^PLAN_REVIEW_RESULT\s+"
    r"P0=(?P<p0>\S+)\s+"
    r"P1=(?P<p1>\S+)\s+"
    r"P2=(?P<p2>\S+)\s+"
    r"同类问题=(?P<same_class>\S+)\s+"
    r"根源消灭=(?P<root_cause>\S+)"
    r"(?:\s+多做=(?P<overdo>\S+))?$"
)
_NONNEG_INT_RE = re.compile(r"^[0-9]+$")


@dataclass(frozen=True)
class CanonicalPlanIdentity:
    """Canonical two-part plan name plus the concrete file path submitted for review."""

    plan_repo_root: str
    plan_rel_path: str
    submitted_path: str


@dataclass(frozen=True)
class PlanBodyFingerprint:
    """SHA-256 fingerprint over the raw body bytes preceding ``PLAN_BODY_END_MARKER``."""

    sha256: str
    has_marker: bool
    body_bytes: int


@dataclass(frozen=True)
class PlanReviewBinding:
    """Immutable snapshot of a plan file recorded when a review turn is queued."""

    plan_repo_root: str
    plan_rel_path: str
    plan_part: int
    submitted_path: str
    body_sha256: str
    has_marker: bool
    part1_sha256: str | None = None
    body_norm_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_repo_root": self.plan_repo_root,
            "plan_rel_path": self.plan_rel_path,
            "plan_part": self.plan_part,
            "submitted_path": self.submitted_path,
            "body_sha256": self.body_sha256,
            "has_marker": self.has_marker,
            "part1_sha256": self.part1_sha256,
            "body_norm_sha256": self.body_norm_sha256,
        }


class StepDetailError(ValueError):
    """单步细节文件头非法、主计划路径无效、找不到唯一逻辑步骤，或把单步文件送审第 1 部分。"""


@dataclass(frozen=True)
class StepDetailBinding:
    """解析单步细节文件两行头并核对主计划后得到的归属信息与步骤指纹（T35b）。"""

    main_plan_repo_root: str
    main_plan_rel_path: str
    main_plan_path: str
    step_id: str
    step_sha256: str


def validate_plan_part(plan_part: Any) -> int:
    """Validate that ``plan_part`` is strictly integer 1 or 2 (rejecting bools/other types)."""
    if isinstance(plan_part, bool) or not isinstance(plan_part, int) or plan_part not in VALID_PLAN_PARTS:
        raise BrokerDBError(
            ErrorCode.CONFIG_ERROR,
            f"plan_part must be 1 or 2 (got {plan_part!r})",
        )
    return plan_part


def _find_git_workspace_root(start_dir: Path) -> Path | None:
    cur = start_dir.resolve()
    while True:
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def _resolve_plan_main_repo_root(ws_root: Path, raw_path: str) -> Path:
    dot_git = ws_root / ".git"
    if dot_git.is_dir():
        return ws_root.resolve()

    gitdir = _read_gitfile_gitdir(ws_root)
    if gitdir is None or not gitdir.is_dir():
        raise BrokerDBError(
            ErrorCode.CONFIG_ERROR,
            f"Invalid plan_path {raw_path!r}: worktree Git metadata at {dot_git} is unreadable or points to a "
            "missing repository. Use the plan's path inside its main Git repository.",
        )

    common_git_dir = _resolve_common_git_dir(gitdir)
    if not common_git_dir.is_dir():
        raise BrokerDBError(
            ErrorCode.CONFIG_ERROR,
            f"Invalid plan_path {raw_path!r}: Git common directory {common_git_dir} does not exist. "
            "Use the plan's path inside its main Git repository.",
        )

    if _is_linked_worktree_gitdir(gitdir, common_git_dir):
        main_checkout = _resolve_git_main_checkout(ws_root)
        if main_checkout is None or not main_checkout.is_dir():
            raise BrokerDBError(
                ErrorCode.CONFIG_ERROR,
                f"Invalid plan_path {raw_path!r}: linked worktree {ws_root} cannot resolve its main Git working tree. "
                "Use the plan's path inside its main Git repository.",
            )
        return main_checkout.resolve()

    # Non-linked .git file (e.g. submodule or --separate-git-dir): this checkout is its own repo root.
    return ws_root.resolve()


def resolve_plan_identity(raw_path: str, *, base_repo_root: Path) -> CanonicalPlanIdentity:
    """Resolve ``raw_path`` into a canonical ``(plan_repo_root, plan_rel_path)`` and ``submitted_path``.

    - Relative paths are resolved against ``base_repo_root`` (the task repo for review,
      or the target repo for apply).
    - Cross-repo plans must be passed as absolute paths.
    - Linked worktrees are mapped to their own main Git checkout via Git metadata;
      independent Git repos keep their own root (never following remote URLs).
    - Rejects repo-relative paths accidentally prefixed with ``/``, files outside any Git
      repository (including plain directory copies without Git metadata), and deleted
      worktree copies / missing files with explicit guidance to use the main repo path.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise BrokerDBError(ErrorCode.CONFIG_ERROR, "plan_path must be a non-empty file path")

    cleaned = raw_path.strip()
    expanded = os.path.expanduser(cleaned)
    base_root = base_repo_root.resolve()

    if os.path.isabs(expanded):
        candidate = Path(expanded)
        if not candidate.exists():
            rel_candidate_str = expanded.lstrip("/")
            if expanded.startswith("/") and rel_candidate_str and (base_root / rel_candidate_str).exists():
                suggested_root = _resolve_git_main_checkout(base_root) or base_root
                suggested_abs = suggested_root / rel_candidate_str
                raise BrokerDBError(
                    ErrorCode.CONFIG_ERROR,
                    f"Invalid plan_path {raw_path!r}: starts with '/' but does not exist; it looks like a "
                    f"repo-relative path with an accidental leading '/'. Use the main repository path "
                    f"'{suggested_abs}' or relative path '{rel_candidate_str}'.",
                )
            raise BrokerDBError(
                ErrorCode.CONFIG_ERROR,
                f"Invalid plan_path {raw_path!r}: file does not exist (plan file is missing or its worktree "
                "copy was deleted). Use the plan's absolute path inside its main Git repository.",
            )
    else:
        candidate = base_root / expanded
        if not candidate.exists():
            raise BrokerDBError(
                ErrorCode.CONFIG_ERROR,
                f"Invalid plan_path {raw_path!r}: file does not exist at {candidate}. "
                "Use a valid repository-relative path or the plan's absolute path inside its main Git repository.",
            )

    resolved = candidate.resolve()
    if not resolved.is_file():
        raise BrokerDBError(
            ErrorCode.CONFIG_ERROR,
            f"Invalid plan_path {raw_path!r}: {resolved} is not a regular file.",
        )

    ws_root = _find_git_workspace_root(resolved.parent)
    if ws_root is None:
        raise BrokerDBError(
            ErrorCode.CONFIG_ERROR,
            f"Invalid plan_path {raw_path!r}: {resolved} is outside any Git repository (or in a plain copy "
            "without Git metadata). Use the plan's path inside its main Git repository.",
        )

    try:
        rel_path = resolved.relative_to(ws_root).as_posix()
    except ValueError as exc:
        raise BrokerDBError(
            ErrorCode.CONFIG_ERROR,
            f"Invalid plan_path {raw_path!r}: cannot compute relative path under {ws_root}.",
        ) from exc

    if not rel_path or rel_path == ".git" or rel_path.startswith(".git/"):
        raise BrokerDBError(
            ErrorCode.CONFIG_ERROR,
            f"Invalid plan_path {raw_path!r}: path points inside Git metadata ({rel_path}).",
        )

    main_repo_root = _resolve_plan_main_repo_root(ws_root, raw_path)
    return CanonicalPlanIdentity(
        plan_repo_root=str(main_repo_root),
        plan_rel_path=rel_path,
        submitted_path=str(resolved),
    )


def compute_plan_body_fingerprint(path: Path) -> PlanBodyFingerprint:
    """Compute SHA-256 over the raw bytes preceding the first standalone ``PLAN_BODY_END_MARKER`` line.

    Only trailing ``\\r``/``\\n`` are stripped when checking whether a line matches the marker.
    If no standalone marker line exists, hashes the entire file and sets ``has_marker=False``.
    """
    hasher = hashlib.sha256()
    has_marker = False
    body_bytes = 0
    try:
        with open(path, "rb") as fh:
            for raw_line in fh:
                if raw_line.endswith(b"\r\n"):
                    line_content = raw_line[:-2]
                elif raw_line.endswith((b"\n", b"\r")):
                    line_content = raw_line[:-1]
                else:
                    line_content = raw_line
                if line_content == _PLAN_BODY_END_MARKER_BYTES:
                    has_marker = True
                    break
                hasher.update(raw_line)
                body_bytes += len(raw_line)
    except OSError as exc:
        raise BrokerDBError(
            ErrorCode.CONFIG_ERROR,
            f"Cannot read plan file {path}: {exc}. Use the plan's path inside its main Git repository.",
        ) from exc
    return PlanBodyFingerprint(
        sha256=hasher.hexdigest(),
        has_marker=has_marker,
        body_bytes=body_bytes,
    )


def resolve_step_detail(
    path: Path,
    *,
    plan_repo_root: str,
    plan_part: int | None = None,
) -> StepDetailBinding | None:
    """识别并核对单步细节文件的两行头及主计划对应逻辑步骤。

    - 无两行头（整份计划）或文件不可读/非 UTF-8 时返回 ``None``（留给原有整份路径处理）。
    - 两行头非法、单步文件传 ``plan_part=1``、主计划路径无效、或主计划第 1 部分「逻辑步骤」节
      找不到唯一对应步骤时抛 ``StepDetailError``（附带正确写法说明）。
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        header = plan_text.parse_step_detail_header(text)
    except plan_text.StepDetailHeaderError as exc:
        raise StepDetailError(str(exc)) from exc
    if header is None:
        return None

    if plan_part is not None and int(plan_part) == 1:
        raise StepDetailError(
            f"单步细节文件不能送审第 1 部分（plan_part=1），请改传 plan_part=2（或 `审核部分：2`）；"
            f"审第 1 部分请传主计划路径 `{header.main_plan_rel_path}`。{plan_text.STEP_DETAIL_HEADER_USAGE_ZH}"
        )

    base_root = Path(plan_repo_root).resolve()
    try:
        main_ident = resolve_plan_identity(header.main_plan_rel_path, base_repo_root=base_root)
    except BrokerDBError as exc:
        raise StepDetailError(
            f"单步细节文件的 `主计划：{header.main_plan_rel_path}` 无效：{exc.message} "
            f"{plan_text.STEP_DETAIL_HEADER_USAGE_ZH}"
        ) from exc

    if main_ident.plan_repo_root != str(base_root):
        raise StepDetailError(
            f"单步细节文件的 `主计划：{header.main_plan_rel_path}` 不在本仓根目录 {base_root} 内。"
            f"{plan_text.STEP_DETAIL_HEADER_USAGE_ZH}"
        )

    main_path = Path(main_ident.submitted_path)
    try:
        main_text = main_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise StepDetailError(
            f"无法读取主计划文件 `{main_ident.plan_rel_path}`：{exc}。{plan_text.STEP_DETAIL_HEADER_USAGE_ZH}"
        ) from exc

    step_sha = plan_text.logical_step_sha256(main_text, header.step_id)
    if step_sha is None:
        hint = (
            "该主计划按多小节各自编号，编号要写成「小节号.序号」。"
            if plan_text.uses_subsection_step_ids(main_text)
            else ""
        )
        raise StepDetailError(
            f"在主计划 `{main_ident.plan_rel_path}` 第 1 部分「逻辑步骤」节找不到唯一对应的步骤 "
            f"`{header.step_id}`。{hint}{plan_text.STEP_DETAIL_HEADER_USAGE_ZH}"
        )

    return StepDetailBinding(
        main_plan_repo_root=main_ident.plan_repo_root,
        main_plan_rel_path=main_ident.plan_rel_path,
        main_plan_path=main_ident.submitted_path,
        step_id=header.step_id,
        step_sha256=step_sha,
    )


def build_plan_review_binding(
    raw_path: str,
    plan_part: Any,
    *,
    base_repo_root: Path,
) -> PlanReviewBinding:
    """Validate ``plan_part``, canonicalize ``raw_path``, and snapshot the body fingerprint."""
    part = validate_plan_part(plan_part)
    ident = resolve_plan_identity(raw_path, base_repo_root=base_repo_root)
    submitted = Path(ident.submitted_path)
    fp = compute_plan_body_fingerprint(submitted)
    try:
        step_detail = resolve_step_detail(submitted, plan_repo_root=ident.plan_repo_root, plan_part=part)
    except StepDetailError as exc:
        raise BrokerDBError(ErrorCode.CONFIG_ERROR, str(exc)) from exc
    part1_sha256, body_norm_sha256 = fingerprints_to_store(submitted)
    if step_detail is not None:
        part1_sha256 = step_detail.step_sha256
    return PlanReviewBinding(
        plan_repo_root=ident.plan_repo_root,
        plan_rel_path=ident.plan_rel_path,
        plan_part=part,
        submitted_path=ident.submitted_path,
        body_sha256=fp.sha256,
        has_marker=fp.has_marker,
        part1_sha256=part1_sha256,
        body_norm_sha256=body_norm_sha256,
    )


def main_checkout_plan_path(plan_repo_root: str, plan_rel_path: str) -> Path:
    """Return the main-checkout file path corresponding to a canonical plan identity."""
    return Path(plan_repo_root) / plan_rel_path


def is_plan_review_converged(row: dict[str, Any] | None) -> bool:
    """Return True strictly when ``row`` represents a completed, converged plan review round."""
    if row is None:
        return False
    return str(row.get("status") or "") == "converged" and int(row.get("converged") or 0) == 1


@dataclass(frozen=True)
class ParsedPlanReviewLaneResult:
    """Structured parse outcome of a single reviewer lane's final reply."""

    valid: bool
    converged: bool
    p0: int | None = None
    p1: int | None = None
    p2: int | None = None
    same_class: str | None = None
    root_cause: str | None = None
    overdo: str | None = None
    error_code: str | None = None
    reason: str = ""

    def to_lane_dict(
        self,
        *,
        worker_id: str | None = None,
        model_id: str | None = None,
        status: str = "completed",
        child_task_id: str | None = None,
        route_index: int | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "worker_id": worker_id,
            "model_id": model_id,
            "status": status,
            "valid": self.valid,
            "converged": self.converged,
            "p0": self.p0,
            "p1": self.p1,
            "p2": self.p2,
            "same_class": self.same_class,
            "root_cause": self.root_cause,
            "error_code": self.error_code,
            "reason": self.reason,
        }
        if self.overdo is not None:
            out["overdo"] = self.overdo
        if child_task_id is not None:
            out["child_task_id"] = child_task_id
        if route_index is not None:
            out["route_index"] = route_index
        return out


@dataclass(frozen=True)
class PlanReviewSettlement:
    """Round-level plan review judgment persisted atomically with turn completion."""

    review_mode: str
    single_lane_reason: str | None
    status: str
    converged: bool
    reason: str
    completed_body_sha256: str | None
    completed_has_marker: bool | None
    lanes: tuple[dict[str, Any], ...]

    @property
    def lanes_json(self) -> str:
        return json.dumps(list(self.lanes), ensure_ascii=False)

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "review_mode": self.review_mode,
            "single_lane_reason": self.single_lane_reason,
            "status": self.status,
            "converged": self.converged,
            "reason": self.reason,
            "completed_body_sha256": self.completed_body_sha256,
            "completed_has_marker": self.completed_has_marker,
            "lanes": list(self.lanes),
        }


def parse_plan_review_result_line(
    final_reply_text: str | None,
    *,
    plan_part: int | None = None,
) -> ParsedPlanReviewLaneResult:
    """Parse the standalone ``PLAN_REVIEW_RESULT`` line from a lane's untruncated final reply.

    Requires exactly ONE standalone line starting with ``PLAN_REVIEW_RESULT``:
    - Part 1 / legacy: ``PLAN_REVIEW_RESULT P0=<n> P1=<n> P2=<n> 同类问题=<有|没有|不适用> 根源消灭=<有|没有|不适用>``
    - Part 2 (P34): adds required ``多做=<有|没有>`` at the end (``多做=有`` blocks convergence;
      missing ``多做`` fails with ``invalid_result_format``).
    When ``plan_part`` is ``None`` (legacy callers), ``多做`` is accepted if present and
    not required when absent so old and new callers stay compatible.
    """
    if not final_reply_text or not final_reply_text.strip():
        return ParsedPlanReviewLaneResult(
            valid=False,
            converged=False,
            error_code="missing_result_line",
            reason="Missing final reply text or PLAN_REVIEW_RESULT line",
        )

    candidates: list[str] = []
    for raw_line in final_reply_text.splitlines():
        stripped = raw_line.strip()
        if (
            stripped == PLAN_REVIEW_RESULT_PREFIX
            or stripped.startswith(PLAN_REVIEW_RESULT_PREFIX + " ")
            or stripped.startswith(PLAN_REVIEW_RESULT_PREFIX + "\t")
        ):
            candidates.append(stripped)

    if not candidates:
        return ParsedPlanReviewLaneResult(
            valid=False,
            converged=False,
            error_code="missing_result_line",
            reason="Missing standalone PLAN_REVIEW_RESULT line in final reply",
        )

    if len(candidates) > 1:
        return ParsedPlanReviewLaneResult(
            valid=False,
            converged=False,
            error_code="duplicate_result_line",
            reason=f"Expected exactly 1 PLAN_REVIEW_RESULT line, found {len(candidates)}",
        )

    line = candidates[0]
    m = _RESULT_LINE_RE.match(line)
    if not m:
        return ParsedPlanReviewLaneResult(
            valid=False,
            converged=False,
            error_code="invalid_result_format",
            reason=f"Malformed PLAN_REVIEW_RESULT line: {line!r}",
        )

    raw_counts = (m.group("p0"), m.group("p1"), m.group("p2"))
    for label, val in zip(("P0", "P1", "P2"), raw_counts):
        if not _NONNEG_INT_RE.match(val):
            return ParsedPlanReviewLaneResult(
                valid=False,
                converged=False,
                error_code="invalid_result_format",
                reason=f"Invalid {label} count {val!r} (must be non-negative integer)",
            )

    p0, p1, p2 = int(raw_counts[0]), int(raw_counts[1]), int(raw_counts[2])
    same_class = m.group("same_class")
    root_cause = m.group("root_cause")
    overdo = m.group("overdo")

    if same_class not in VALID_MANDATORY_ANSWERS:
        return ParsedPlanReviewLaneResult(
            valid=False,
            converged=False,
            error_code="invalid_result_format",
            reason=f"Invalid 同类问题 answer {same_class!r} (must be 有/没有/不适用)",
        )
    if root_cause not in VALID_MANDATORY_ANSWERS:
        return ParsedPlanReviewLaneResult(
            valid=False,
            converged=False,
            error_code="invalid_result_format",
            reason=f"Invalid 根源消灭 answer {root_cause!r} (must be 有/没有/不适用)",
        )
    if plan_part == 2 and overdo is None:
        return ParsedPlanReviewLaneResult(
            valid=False,
            converged=False,
            error_code="invalid_result_format",
            reason="Missing required 多做 answer in PLAN_REVIEW_RESULT line (must be 有/没有)",
        )
    if overdo is not None and overdo not in VALID_OVERDO_ANSWERS:
        return ParsedPlanReviewLaneResult(
            valid=False,
            converged=False,
            error_code="invalid_result_format",
            reason=f"Invalid 多做 answer {overdo!r} (must be 有/没有)",
        )

    reasons: list[str] = []
    if p0 > 0 or p1 > 0:
        reasons.append(f"blocking issues remain (P0={p0}, P1={p1})")
    if same_class == "没有":
        reasons.append("同类问题=没有")
    if root_cause == "没有":
        reasons.append("根源消灭=没有")
    if overdo == "有":
        reasons.append("多做=有")

    if reasons:
        return ParsedPlanReviewLaneResult(
            valid=True,
            converged=False,
            p0=p0,
            p1=p1,
            p2=p2,
            same_class=same_class,
            root_cause=root_cause,
            overdo=overdo,
            reason="; ".join(reasons),
        )

    return ParsedPlanReviewLaneResult(
        valid=True,
        converged=True,
        p0=p0,
        p1=p1,
        p2=p2,
        same_class=same_class,
        root_cause=root_cause,
        overdo=overdo,
        reason="converged",
    )


def evaluate_plan_review_round(
    *,
    review_mode: str,
    single_lane_reason: str | None,
    lanes: list[dict[str, Any]],
    submitted_path: Path,
    submitted_body_sha256: str,
    submitted_has_marker: bool,
    turn_status: AttemptStatus,
    plan_repo_root: str | None = None,
    plan_part: int | None = None,
    submitted_part1_sha256: str | None = None,
) -> PlanReviewSettlement:
    """Evaluate convergence for a completed/failed/cancelled plan review turn.

    Re-reads ``submitted_path`` at completion to detect mid-review body edits or missing files,
    validates all actually executed lanes (2 for dual, 1 for single), and returns a
    ``PlanReviewSettlement`` ready to persist atomically inside the completion transaction.
    """
    completed_sha: str | None = None
    completed_has_marker: bool | None = None
    file_read_error: str | None = None
    try:
        post_fp = compute_plan_body_fingerprint(submitted_path)
        completed_sha = post_fp.sha256
        completed_has_marker = post_fp.has_marker
    except (BrokerDBError, OSError) as exc:
        file_read_error = str(exc)

    lane_tuple = tuple(dict(x) for x in lanes)

    if turn_status == AttemptStatus.CANCELLED:
        return PlanReviewSettlement(
            review_mode=review_mode,
            single_lane_reason=single_lane_reason,
            status="cancelled",
            converged=False,
            reason="Plan review cancelled",
            completed_body_sha256=completed_sha,
            completed_has_marker=completed_has_marker,
            lanes=lane_tuple,
        )

    if turn_status != AttemptStatus.COMPLETED:
        fail_bits = [
            f"{ln.get('worker_id') or 'lane'}: {ln.get('reason') or ln.get('error_code') or ln.get('status')}"
            for ln in lane_tuple
        ]
        reason = "; ".join(fail_bits) if fail_bits else f"Plan review turn failed ({turn_status.value})"
        return PlanReviewSettlement(
            review_mode=review_mode,
            single_lane_reason=single_lane_reason,
            status="failed",
            converged=False,
            reason=reason,
            completed_body_sha256=completed_sha,
            completed_has_marker=completed_has_marker,
            lanes=lane_tuple,
        )

    if file_read_error is not None:
        return PlanReviewSettlement(
            review_mode=review_mode,
            single_lane_reason=single_lane_reason,
            status="not_converged",
            converged=False,
            reason=f"Submitted plan file unreadable at review completion: {file_read_error}",
            completed_body_sha256=None,
            completed_has_marker=None,
            lanes=lane_tuple,
        )

    if completed_sha != submitted_body_sha256:
        return PlanReviewSettlement(
            review_mode=review_mode,
            single_lane_reason=single_lane_reason,
            status="not_converged",
            converged=False,
            reason=(
                f"Plan body changed during review "
                f"(submitted={submitted_body_sha256[:12]}, completed={str(completed_sha)[:12]})"
            ),
            completed_body_sha256=completed_sha,
            completed_has_marker=completed_has_marker,
            lanes=lane_tuple,
        )

    if plan_repo_root is not None:
        try:
            step_detail = resolve_step_detail(
                submitted_path,
                plan_repo_root=plan_repo_root,
                plan_part=plan_part,
            )
        except StepDetailError as exc:
            return PlanReviewSettlement(
                review_mode=review_mode,
                single_lane_reason=single_lane_reason,
                status="not_converged",
                converged=False,
                reason=f"Step detail target invalid at review completion: {exc}",
                completed_body_sha256=completed_sha,
                completed_has_marker=completed_has_marker,
                lanes=lane_tuple,
            )
        if step_detail is not None:
            if not submitted_part1_sha256 or step_detail.step_sha256 != str(submitted_part1_sha256):
                return PlanReviewSettlement(
                    review_mode=review_mode,
                    single_lane_reason=single_lane_reason,
                    status="not_converged",
                    converged=False,
                    reason=(
                        f"Main plan logical step `{step_detail.step_id}` in `{step_detail.main_plan_rel_path}` "
                        f"changed during review "
                        f"(submitted={str(submitted_part1_sha256 or 'n/a')[:12]}, "
                        f"completed={step_detail.step_sha256[:12]})"
                    ),
                    completed_body_sha256=completed_sha,
                    completed_has_marker=completed_has_marker,
                    lanes=lane_tuple,
                )

    expected_lanes = 2 if review_mode == "dual" else 1
    lane_problems: list[str] = []
    if len(lane_tuple) != expected_lanes:
        lane_problems.append(f"expected {expected_lanes} lane(s), got {len(lane_tuple)}")

    for idx, ln in enumerate(lane_tuple, start=1):
        label = str(ln.get("worker_id") or f"lane#{idx}")
        if str(ln.get("status") or "") != AttemptStatus.COMPLETED.value:
            lane_problems.append(f"{label} failed ({ln.get('error_code') or ln.get('status')})")
            continue
        if not ln.get("valid"):
            lane_problems.append(f"{label}: {ln.get('reason') or ln.get('error_code') or 'invalid result'}")
            continue
        if not ln.get("converged"):
            lane_problems.append(f"{label}: {ln.get('reason') or 'not converged'}")

    if lane_problems:
        return PlanReviewSettlement(
            review_mode=review_mode,
            single_lane_reason=single_lane_reason,
            status="not_converged",
            converged=False,
            reason="; ".join(lane_problems),
            completed_body_sha256=completed_sha,
            completed_has_marker=completed_has_marker,
            lanes=lane_tuple,
        )

    ok_reason = (
        f"converged (single: {single_lane_reason})"
        if review_mode == "single" and single_lane_reason
        else "converged"
    )
    return PlanReviewSettlement(
        review_mode=review_mode,
        single_lane_reason=single_lane_reason,
        status="converged",
        converged=True,
        reason=ok_reason,
        completed_body_sha256=completed_sha,
        completed_has_marker=completed_has_marker,
        lanes=lane_tuple,
    )


def _impl_questions_section(
    impl_questions: Sequence[tuple[str, str]],
    *,
    single_step: bool = False,
) -> str:
    """第 1 部分留给第 2 部分核对的实现问题清单，和没解决的怎么举证、怎么定轻重（计划 4.8）。"""
    listed = "\n".join(f"- {qid}：{' '.join(str(text).split())}" for qid, text in impl_questions)
    step_note = "\n- 不属于本步的问题，写明归别的步骤即可，不挡本步。" if single_step else ""
    return (
        "\n\n### 第 1 部分留给第 2 部分核对的实现问题\n"
        "下面是审第 1 部分时记下、留给第 2 部分解决的实现问题。请逐条核对第 2 部分有没有解决，每一条都写到：\n"
        f"{listed}\n\n"
        "- **解决了的**：写上编号和第 2 部分哪一节解决的，一句话，不计数。\n"
        "- **没解决的**：照原有规则报 P0、P1、P2，问题里带上编号，写清三样：\n"
        "  - ① 查了第 2 部分哪几节；是压根没写，还是写了但不管用（引出那句原句）。\n"
        "  - ② 照第 2 部分现在的写法做出来，在什么输入、什么状态、什么先后次序下，会一步步走到这一条说的那个问题。\n"
        "  - ③ 实际后果是什么。\n"
        "- 三样都写得出的，按后果报 P0 或 P1；写不出第②样的，不许报成 P0、P1，降为 P2，并写明缺哪一步。"
        f"{step_note}"
    )


def build_plan_review_prompt_section(
    submitted_path: str,
    plan_part: int,
    *,
    impl_questions: Sequence[tuple[str, str]] = (),
    step_detail: StepDetailBinding | None = None,
) -> str:
    """Build the mandatory plan-review target, mandatory questions, and standalone result line instructions.

    Part 1 keeps the original two mandatory questions (``同类问题``, ``根源消灭``).
    Part 2 adds the fixed third mandatory check (``多做`` — checking whether Part 2 or the
    program it describes does more than the user's words quoted in the Principle Snapshot; P34).
    ``impl_questions`` (id, text) are the questions Part 1 left for Part 2.
    ``step_detail`` narrows a Part 2 review to a single logical step file referencing its main plan.
    """
    if int(plan_part) == 2:
        step_scope = ""
        if step_detail is not None:
            step_scope = (
                f"- **单步细节审核范围（只审本步）**：\n"
                f"  - **主计划文件**：`{step_detail.main_plan_path}`（相对路径：`{step_detail.main_plan_rel_path}`）\n"
                f"  - **逻辑步骤**：`{step_detail.step_id}`\n"
                f"  - **审核准绳**：本次只审本步细节文件，不要求审其他步骤；请以主计划第 1 部分对应逻辑步骤 `{step_detail.step_id}`（及其输入输出）和原则快照为准绳，核对本步细节与输入输出衔接。\n"
            )
        section = (
            f"### Plan Review Target & Mandatory Result Format\n"
            f"- **Plan file to review**: `{submitted_path}`\n"
            f"- **Plan part being reviewed**: 第 {plan_part} 部分 (`plan_part={plan_part}`)\n"
            f"{step_scope}\n"
            f"**三条必答项（独立于 P0/P1 举证要求，无需举证生产触发链）**：\n"
            f"1. **同类问题**：计划有没有交代同类问题在别处会不会出现？（答 `有` / `没有` / `不适用`；答 `没有` 本轮不算收敛）\n"
            f"2. **根源消灭**：计划有没有交代这个问题能不能从根源消灭？审问题修复/排障类计划时，须先核对第 1 部分「原因验证与逻辑推演」一节及推演是否成立，缺这一节或推演站不住脚同样答 `没有`。（答 `有` / `没有` / `不适用`；答 `没有` 本轮不算收敛）\n"
            f"3. **多做**：对照计划原则快照里引的使用者原话，查第 2 部分和它描述的程序有没有比原话多做（多出来的门槛、清单、机制、例外、步骤）；比原话多出来的要报出来，算引入了第 1 部分没写的决定，必须改。「多做」指第 1 部分没写的决定（改变已定的范围、对外行为或使用者要做的事），照第 1 部分写出来的实现细节不算；原则快照没引使用者原话时答 `没有`。（答 `有` / `没有`；答 `有` 本轮不算收敛）\n"
            f"- 新功能类的计划（不是为了解决某个已有问题）可在前两条必答项答 `不适用`；`多做` 只答 `有` 或 `没有`。\n\n"
            f"**最终回复中必须独占一行输出以下固定格式结果（位置不限，全文恰有一行）**：\n"
            f"```text\n"
            f"PLAN_REVIEW_RESULT P0=<非负整数> P1=<非负整数> P2=<非负整数> 同类问题=<有|没有|不适用> 根源消灭=<有|没有|不适用> 多做=<有|没有>\n"
            f"```\n"
            f"示例：`PLAN_REVIEW_RESULT P0=0 P1=0 P2=1 同类问题=有 根源消灭=不适用 多做=没有`"
        )
    else:
        section = (
            f"### Plan Review Target & Mandatory Result Format\n"
            f"- **Plan file to review**: `{submitted_path}`\n"
            f"- **Plan part being reviewed**: 第 {plan_part} 部分 (`plan_part={plan_part}`)\n\n"
            f"**两条必答项（独立于 P0/P1 举证要求，无需举证生产触发链）**：\n"
            f"1. **同类问题**：计划有没有交代同类问题在别处会不会出现？（答 `有` / `没有` / `不适用`；答 `没有` 本轮不算收敛）\n"
            f"2. **根源消灭**：计划有没有交代这个问题能不能从根源消灭？审问题修复/排障类计划时，须先核对第 1 部分「原因验证与逻辑推演」一节及推演是否成立，缺这一节或推演站不住脚同样答 `没有`。（答 `有` / `没有` / `不适用`；答 `没有` 本轮不算收敛）\n"
            f"- 新功能类的计划（不是为了解决某个已有问题）可在对应必答项答 `不适用`。\n\n"
            f"**最终回复中必须独占一行输出以下固定格式结果（位置不限，全文恰有一行）**：\n"
            f"```text\n"
            f"PLAN_REVIEW_RESULT P0=<非负整数> P1=<非负整数> P2=<非负整数> 同类问题=<有|没有|不适用> 根源消灭=<有|没有|不适用>\n"
            f"```\n"
            f"示例：`PLAN_REVIEW_RESULT P0=0 P1=0 P2=1 同类问题=有 根源消灭=不适用`"
        )
    return (
        section + _impl_questions_section(impl_questions, single_step=step_detail is not None)
        if impl_questions
        else section
    )


def validate_apply_plan_args(
    plan_paths: Sequence[str] | None,
    apply_category: str | None,
) -> tuple[tuple[str, ...], str | None]:
    """Validate and normalize ``plan_paths`` and ``apply_category`` for ``apply``."""
    cleaned_plans: list[str] = []
    if plan_paths is not None:
        if isinstance(plan_paths, (str, bytes)):
            raise BrokerDBError(
                ErrorCode.CONFIG_ERROR,
                "plan_paths must be a list of file paths, not a single string",
            )
        for item in plan_paths:
            if not isinstance(item, str) or not item.strip():
                raise BrokerDBError(
                    ErrorCode.CONFIG_ERROR,
                    f"Each entry in plan_paths must be a non-empty path string (got {item!r})",
                )
            cleaned_plans.append(item.strip())

    cleaned_category: str | None = None
    if apply_category is not None:
        if not isinstance(apply_category, str) or apply_category.strip() not in VALID_APPLY_CATEGORIES:
            raise BrokerDBError(
                ErrorCode.CONFIG_ERROR,
                f"Invalid apply_category {apply_category!r}; only {sorted(VALID_APPLY_CATEGORIES)} is allowed",
            )
        cleaned_category = apply_category.strip()

    if cleaned_plans and cleaned_category is not None:
        raise BrokerDBError(
            ErrorCode.CONFIG_ERROR,
            "plan_paths and apply_category are mutually exclusive; provide either plan_paths or apply_category='mechanical_batch'",
        )
    return tuple(cleaned_plans), cleaned_category


def canonical_repo_root_for_plan_match(repo_root: Path) -> str:
    """Resolve ``repo_root`` to its canonical main checkout path matching ``plan_reviews.plan_repo_root``."""
    resolved = Path(repo_root).resolve()
    main_co = _resolve_git_main_checkout(resolved)
    return str((main_co or resolved).resolve())


def format_reviewed_plans_summary(conn: sqlite3.Connection, *, limit: int = 20) -> str:
    """Format canonical reviewed plans (with their repos) currently recorded in ``plan_reviews``."""
    rows = conn.execute(
        "SELECT p.plan_repo_root, p.plan_rel_path, p.plan_part, p.status, p.converged "
        "FROM plan_reviews p "
        "INNER JOIN ("
        "  SELECT plan_repo_root, plan_rel_path, plan_part, MAX(id) AS max_id "
        "  FROM plan_reviews GROUP BY plan_repo_root, plan_rel_path, plan_part"
        ") latest ON p.id = latest.max_id "
        "ORDER BY p.id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    if not rows:
        return "Reviewed plans in DB: (none)."
    items = [
        f"repo={r['plan_repo_root']} plan={r['plan_rel_path']} part={int(r['plan_part'])} status={r['status']}"
        for r in rows
    ]
    return "Reviewed plans in DB: " + "; ".join(items) + "."


def find_matching_plan_body_edit_journal(
    conn: sqlite3.Connection,
    *,
    plan_repo_root: str,
    plan_rel_path: str,
    current_body_sha256: str | None,
    deleted: bool,
) -> dict[str, Any] | None:
    """Return the most recent applied journal whose recorded post-write state matches the plan's current state.

    When ``apply_journals.plan_body_edits_json`` is NULL (e.g. written by an older broker process)
    and ``plan_apply_hook_checks`` exists, supplements from the latest matching hook check row
    by ``(task_id, turn_id, patch_sha256)``.
    """
    has_hook_checks = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_apply_hook_checks'"
        ).fetchone()
        is not None
    )
    if has_hook_checks:
        rows = conn.execute(
            "SELECT aj.journal_id, aj.task_id, aj.turn_id, aj.status, aj.updated_at, "
            "COALESCE("
            "  aj.plan_body_edits_json, "
            "  ("
            "    SELECT hc.plan_body_edits_json "
            "    FROM plan_apply_hook_checks hc "
            "    WHERE hc.task_id = aj.task_id "
            "      AND hc.turn_id = aj.turn_id "
            "      AND hc.patch_sha256 = aj.patch_sha256 "
            "    ORDER BY hc.id DESC LIMIT 1"
            "  )"
            ") AS effective_plan_body_edits_json "
            "FROM apply_journals aj "
            "WHERE aj.status IN ('applied', 'resolved_applied') "
            "ORDER BY aj.updated_at DESC"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT journal_id, task_id, turn_id, status, updated_at, "
            "plan_body_edits_json AS effective_plan_body_edits_json "
            "FROM apply_journals "
            "WHERE status IN ('applied', 'resolved_applied') AND plan_body_edits_json IS NOT NULL "
            "ORDER BY updated_at DESC"
        ).fetchall()
    for r in rows:
        raw_edits = r["effective_plan_body_edits_json"]
        if not raw_edits:
            continue
        try:
            edits = json.loads(raw_edits)
        except Exception:
            continue
        if not isinstance(edits, list):
            continue
        for entry in edits:
            if not isinstance(entry, dict):
                continue
            if entry.get("plan_repo_root") != plan_repo_root or entry.get("plan_rel_path") != plan_rel_path:
                continue
            if deleted:
                if bool(entry.get("deleted")):
                    return {
                        "journal_id": r["journal_id"],
                        "task_id": r["task_id"],
                        "turn_id": int(r["turn_id"]),
                        "edit": entry,
                    }
            else:
                if not bool(entry.get("deleted")) and entry.get("after_body_sha256") == current_body_sha256:
                    return {
                        "journal_id": r["journal_id"],
                        "task_id": r["task_id"],
                        "turn_id": int(r["turn_id"]),
                        "edit": entry,
                    }
    return None


def compute_plan_body_edits_for_apply(
    conn: sqlite3.Connection,
    *,
    repo_root: Path,
    artifact_dir: Path,
    manifest: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compare pre-write and post-write plan bodies for any reviewed plan touched by ``manifest``."""
    if not manifest:
        return []
    canon_root = canonical_repo_root_for_plan_match(repo_root)
    reviewed_rel_rows = conn.execute(
        "SELECT DISTINCT plan_rel_path FROM plan_reviews WHERE plan_repo_root=?",
        (canon_root,),
    ).fetchall()
    if not reviewed_rel_rows:
        return []
    reviewed_rels = {str(r["plan_rel_path"]) for r in reviewed_rel_rows}
    post_root = artifact_dir / "post_files"

    edits: list[dict[str, Any]] = []
    for entry in manifest:
        rp = str(entry.get("path") or "")
        if rp not in reviewed_rels:
            continue
        before_path = repo_root / rp
        before_sha: str | None = None
        before_has_marker: bool | None = None
        if before_path.is_file():
            try:
                bfp = compute_plan_body_fingerprint(before_path)
                before_sha = bfp.sha256
                before_has_marker = bfp.has_marker
            except (BrokerDBError, OSError):
                before_sha = None
                before_has_marker = None

        if entry.get("post_hash") is None:
            edits.append(
                {
                    "plan_repo_root": canon_root,
                    "plan_rel_path": rp,
                    "before_body_sha256": before_sha,
                    "before_has_marker": before_has_marker,
                    "after_body_sha256": None,
                    "after_has_marker": None,
                    "deleted": True,
                }
            )
            continue

        after_path = post_root / rp
        if not after_path.is_file():
            continue
        afp = compute_plan_body_fingerprint(after_path)
        if afp.sha256 != before_sha or afp.has_marker != before_has_marker:
            edits.append(
                {
                    "plan_repo_root": canon_root,
                    "plan_rel_path": rp,
                    "before_body_sha256": before_sha,
                    "before_has_marker": before_has_marker,
                    "after_body_sha256": afp.sha256,
                    "after_has_marker": afp.has_marker,
                    "deleted": False,
                }
            )
    return edits


def _evaluate_part1_for_apply(
    conn: sqlite3.Connection,
    *,
    ident: CanonicalPlanIdentity,
    main_path: Path,
    plan_entry: dict[str, Any],
    prints: PlanFingerprints | None,
    reviewed_summary: str,
) -> tuple[str, str] | None:
    """开着新审核时，合入前先查第 1 部分（计划 T15、T28、T32g）。

    启用前已在途、且尚未在 ``scheme='triple'`` 下审出第 1 部分真实结果的旧计划照旧放行（1A），
    直接继续走原有第 2 部分合入检查，不倒回去补审第 1 部分（被程序当场退回、未派模型的记录不算）。
    启用后新建的计划与已在多路正反审核下审出第 1 部分结果的计划仍严格按 ``query_plan_part_state`` 拦。

    放行返回 ``None``，并把核对用的记录写进 ``plan_entry``；拦下返回 ``(原因代码, 提示文字)``。
    """
    root, rel = ident.plan_repo_root, ident.plan_rel_path
    if is_pre_enable_in_flight_plan(conn, root, rel):
        return None
    current_part1 = prints.part1_sha256[:12] if prints is not None else "unreadable"

    p1_label = f"{root} + {rel} (Part 1)"
    state1 = query_plan_part_state(conn, root, rel, 1, plan_path=main_path)
    rec1 = state1.record or {}
    stored1 = str(rec1.get("part1_sha256") or "")
    if state1.state == PART_STATE_NOT_REVIEWED:
        msg = (
            f"Plan {p1_label} has no Part 1 plan review verdict (没审过); reviews that are still running, "
            f"failed, cancelled, incomplete or advisory do not count. "
            f"Next step: run a plan_review task with plan_part=1 for {main_path} until it passes, "
            f"then run a plan_review task with plan_part=2 until it passes, then re-apply. "
            f"{reviewed_summary}"
        )
        return "part1_not_reviewed", msg

    plan_entry["part1_review_task_id"] = rec1.get("review_task_id")
    plan_entry["part1_review_turn_id"] = int(rec1.get("review_turn_id") or 0)
    plan_entry["reviewed_part1_sha256"] = rec1.get("part1_sha256")
    if state1.small_edit is not None:
        plan_entry["part1_small_edit_quote_id"] = state1.small_edit["quote_id"]
    review1 = f"{rec1.get('review_task_id')} turn {rec1.get('review_turn_id')}"

    unverifiable = state1.passed and not stored1 and rec1.get("scheme") == REVIEW_SCHEME_TRIPLE
    if state1.state == PART_STATE_CHANGED or unverifiable:
        cause1 = (
            f"Part 1 of plan {p1_label} changed after its latest Part 1 review "
            f"({review1}, status={rec1.get('status')}). "
            if stored1
            else f"Part 1 of plan {p1_label} cannot be matched to its latest Part 1 review "
            f"({review1}, status={rec1.get('status')}): that record has no Part 1 fingerprint. "
        )
        msg = (
            f"{cause1}"
            f"Reviewed Part 1 fingerprint={stored1[:12] or 'n/a'}; current Part 1 fingerprint={current_part1} "
            f"(from main checkout {main_path}; the status line is not counted). "
            f"Next step: re-submit the updated plan at {main_path} for Part 1 plan_review until it passes "
            f"(or, if Part 1 previously passed review and the user explicitly stated this is a small edit exempt from re-review / "
            f"若第 1 部分曾通过审核且使用者明确表示是小改动免重审，first run "
            f"`agent-broker plan-review small-edit --plan {main_path} --quote \"<使用者原话>\"`), "
            f"then re-run Part 2 plan_review if affected (e.g. whole-plan Part 2 or a step detail whose logical step text changed / "
            f"若受影响如整份第 2 部分或对应逻辑步骤原文被改的单步第 2 部分再重审第 2 部分), then re-apply. "
            f"{reviewed_summary}"
        )
        return "part1_changed_after_review", msg

    if not state1.passed:
        msg = (
            f"Plan {p1_label} latest Part 1 review ({review1}) did not pass "
            f"(没通过; status={rec1.get('status')}, reason={rec1.get('reason') or 'n/a'}); "
            f"a passed Part 2 review does not lift this. "
            f"Next step: address the Part 1 review findings and re-run Part 1 plan_review until it passes "
            f"(re-run Part 2 plan_review as well if the plan body changed), then re-apply. "
            f"{reviewed_summary}"
        )
        return "part1_not_converged", msg

    return None


@dataclass(frozen=True)
class Part2ReviewCheck:
    """Result of checking one plan or step detail file's latest Part 2 review against disk."""

    passed: bool
    reason_code: str | None
    record: dict[str, Any] | None
    current_body_sha256: str | None = None
    reviewed_body_sha256: str | None = None
    current_step_sha256: str | None = None
    reviewed_step_sha256: str | None = None
    missing_current_marker: bool = False


def evaluate_part2_review_state(
    conn: sqlite3.Connection,
    *,
    plan_repo_root: str,
    plan_rel_path: str,
    main_path: Path,
    current_fp: PlanBodyFingerprint | None = None,
    prints: PlanFingerprints | None = None,
    use_norm_body: bool | None = None,
    step_detail: StepDetailBinding | None = None,
) -> Part2ReviewCheck:
    """Shared Part 2 convergence, marker, body-fingerprint, and step-fingerprint check.

    Shared by ``evaluate_plans_for_apply`` and ``plan-review status`` so apply gating
    and status display follow the exact same rules.
    """
    latest_p2 = query_latest_plan_review_for_plan(conn, plan_repo_root, plan_rel_path, 2)
    step_sha = step_detail.step_sha256 if step_detail is not None else None
    if latest_p2 is None:
        return Part2ReviewCheck(
            passed=False,
            reason_code="part2_not_reviewed",
            record=None,
            current_body_sha256=current_fp.sha256 if current_fp is not None else None,
            current_step_sha256=step_sha,
        )

    rec = dict(latest_p2)
    reviewed_sha = str(rec.get("submitted_body_sha256") or "")
    completed_sha = str(rec.get("completed_body_sha256") or "")
    stored_step_sha = str(rec.get("part1_sha256") or "")

    if not is_plan_review_converged(rec):
        return Part2ReviewCheck(
            passed=False,
            reason_code="review_not_converged",
            record=rec,
            current_body_sha256=current_fp.sha256 if current_fp is not None else None,
            reviewed_body_sha256=reviewed_sha or None,
            current_step_sha256=step_sha,
            reviewed_step_sha256=stored_step_sha or None,
        )

    fp = current_fp
    if fp is None:
        if not main_path.is_file():
            return Part2ReviewCheck(
                passed=False,
                reason_code="plan_file_missing",
                record=rec,
                reviewed_body_sha256=reviewed_sha or None,
                current_step_sha256=step_sha,
                reviewed_step_sha256=stored_step_sha or None,
            )
        fp = compute_plan_body_fingerprint(main_path)

    if not fp.has_marker:
        return Part2ReviewCheck(
            passed=False,
            reason_code="missing_body_marker",
            record=rec,
            current_body_sha256=fp.sha256,
            reviewed_body_sha256=reviewed_sha or None,
            current_step_sha256=step_sha,
            reviewed_step_sha256=stored_step_sha or None,
            missing_current_marker=True,
        )

    if not int(rec.get("submitted_has_marker") or 0) or not int(rec.get("completed_has_marker") or 0):
        return Part2ReviewCheck(
            passed=False,
            reason_code="missing_body_marker",
            record=rec,
            current_body_sha256=fp.sha256,
            reviewed_body_sha256=reviewed_sha or None,
            current_step_sha256=step_sha,
            reviewed_step_sha256=stored_step_sha or None,
            missing_current_marker=False,
        )

    norm_prints = prints
    if norm_prints is None:
        should_norm = (
            scheme_for_plan(conn, plan_repo_root, plan_rel_path, 1) == REVIEW_SCHEME_TRIPLE
            if use_norm_body is None
            else bool(use_norm_body)
        )
        if should_norm:
            try:
                norm_prints = compute_plan_fingerprints(main_path)
            except (OSError, UnicodeDecodeError):
                norm_prints = None

    # 开着新审核时，只改了状态行、或者只补了一行第 1 部分结束标记的，不算改过正文：
    # 这两样都不进 body_norm_sha256。关着时 norm_prints 是空的，照旧只比原始字节。
    same_norm_body = norm_prints is not None and rec.get("body_norm_sha256") == norm_prints.body_norm_sha256
    if not same_norm_body and (fp.sha256 != reviewed_sha or fp.sha256 != completed_sha):
        return Part2ReviewCheck(
            passed=False,
            reason_code="body_changed_after_review",
            record=rec,
            current_body_sha256=fp.sha256,
            reviewed_body_sha256=reviewed_sha or None,
            current_step_sha256=step_sha,
            reviewed_step_sha256=stored_step_sha or None,
        )

    if step_detail is not None and (not stored_step_sha or stored_step_sha != step_detail.step_sha256):
        return Part2ReviewCheck(
            passed=False,
            reason_code="part1_step_changed_after_review",
            record=rec,
            current_body_sha256=fp.sha256,
            reviewed_body_sha256=reviewed_sha or None,
            current_step_sha256=step_detail.step_sha256,
            reviewed_step_sha256=stored_step_sha or None,
        )

    return Part2ReviewCheck(
        passed=True,
        reason_code=None,
        record=rec,
        current_body_sha256=fp.sha256,
        reviewed_body_sha256=reviewed_sha or None,
        current_step_sha256=step_sha,
        reviewed_step_sha256=stored_step_sha or None if step_detail is not None else None,
    )


def evaluate_plans_for_apply(
    conn: sqlite3.Connection,
    *,
    repo_root: Path,
    plan_paths: Sequence[str],
    code_files: Sequence[str],
) -> tuple[list[dict[str, Any]] | None, tuple[str, str, list[dict[str, Any]]] | None]:
    """Validate every plan in ``plan_paths`` against its latest Part 2 review and main-checkout body.

    Returns ``(validated_plans, None)`` when all plans pass, or
    ``(None, (reason_code, detail_message, involved_plans))`` on the first failure.
    """
    reviewed_summary = format_reviewed_plans_summary(conn)
    code_preview = ", ".join(list(code_files)[:8]) + (
        f" (+{len(code_files) - 8} more)" if len(code_files) > 8 else ""
    )

    if not plan_paths:
        msg = (
            f"Apply modifies code/config files ({code_preview}) without plan_paths or apply_category='mechanical_batch'. "
            f"Next step: pass plan_paths referencing a plan whose Part 2 review has converged (with {PLAN_BODY_END_MARKER}), "
            f"or pass apply_category='mechanical_batch' for mechanical batch work. {reviewed_summary}"
        )
        return None, ("missing_plan_path", msg, [])

    validated: list[dict[str, Any]] = []
    involved: list[dict[str, Any]] = []

    for raw_path in plan_paths:
        try:
            ident = resolve_plan_identity(raw_path, base_repo_root=repo_root)
        except BrokerDBError as exc:
            involved.append({"raw_path": raw_path, "error": exc.message})
            msg = (
                f"Cannot resolve plan_path {raw_path!r} (Part 2 check): {exc.message} "
                f"Next step: pass the plan's valid repo-relative path or absolute path inside its main Git repository. "
                f"{reviewed_summary}"
            )
            return None, ("invalid_plan_path", msg, involved)

        canon_label = f"{ident.plan_repo_root} + {ident.plan_rel_path} (Part 2)"
        main_path = main_checkout_plan_path(ident.plan_repo_root, ident.plan_rel_path)
        plan_entry: dict[str, Any] = {
            "raw_path": raw_path,
            "plan_repo_root": ident.plan_repo_root,
            "plan_rel_path": ident.plan_rel_path,
            "main_checkout_path": str(main_path),
        }
        involved.append(plan_entry)

        if not main_path.is_file():
            cause = find_matching_plan_body_edit_journal(
                conn,
                plan_repo_root=ident.plan_repo_root,
                plan_rel_path=ident.plan_rel_path,
                current_body_sha256=None,
                deleted=True,
            )
            cause_note = (
                f" This plan file was deleted by applied task {cause['task_id']} (journal {cause['journal_id']})."
                if cause is not None
                else ""
            )
            msg = (
                f"Plan {canon_label} file is missing at main checkout {main_path}.{cause_note} "
                f"Next step: restore/commit the plan in its main Git repository and complete a converged Part 2 review. "
                f"{reviewed_summary}"
            )
            return None, ("plan_file_missing", msg, involved)

        current_fp = compute_plan_body_fingerprint(main_path)
        plan_entry["current_body_sha256"] = current_fp.sha256
        plan_entry["current_has_marker"] = current_fp.has_marker

        try:
            step_detail = resolve_step_detail(
                main_path,
                plan_repo_root=ident.plan_repo_root,
                plan_part=2,
            )
        except StepDetailError as exc:
            msg = (
                f"Step detail file {canon_label} at {main_path} is invalid: {exc} "
                f"Next step: fix the step detail header or main plan logical step, "
                f"run Part 2 plan_review until converged, then re-apply. "
                f"{reviewed_summary}"
            )
            return None, ("invalid_step_detail", msg, involved)

        if step_detail is not None:
            plan_entry["step_detail"] = {
                "main_plan_repo_root": step_detail.main_plan_repo_root,
                "main_plan_rel_path": step_detail.main_plan_rel_path,
                "step_id": step_detail.step_id,
                "current_step_sha256": step_detail.step_sha256,
            }

        if not current_fp.has_marker:
            msg = (
                f"Plan {canon_label} at {main_path} is missing the standalone body-end marker line "
                f"'{PLAN_BODY_END_MARKER}'. "
                f"Next step: add the marker line after the plan body, then run a Part 2 plan_review until converged. "
                f"{reviewed_summary}"
            )
            return None, ("missing_body_marker", msg, involved)

        # 开着新审核：先查第 1 部分（单步文件查主计划第 1 部分），过了再照下面现有的两路检查查第 2 部分（计划 T28 / T35c）。
        # 关着：第 1 部分不查，下面的检查和原来一样。
        prints: PlanFingerprints | None = None
        if scheme_for_plan(conn, ident.plan_repo_root, ident.plan_rel_path, 1) == REVIEW_SCHEME_TRIPLE:
            try:
                prints = compute_plan_fingerprints(main_path)
            except (OSError, UnicodeDecodeError):
                prints = None
            plan_entry["scheme"] = REVIEW_SCHEME_TRIPLE
            if step_detail is not None:
                part1_ident = CanonicalPlanIdentity(
                    plan_repo_root=step_detail.main_plan_repo_root,
                    plan_rel_path=step_detail.main_plan_rel_path,
                    submitted_path=step_detail.main_plan_path,
                )
                part1_main_path = main_checkout_plan_path(
                    step_detail.main_plan_repo_root,
                    step_detail.main_plan_rel_path,
                )
                try:
                    part1_prints: PlanFingerprints | None = compute_plan_fingerprints(part1_main_path)
                except (OSError, UnicodeDecodeError):
                    part1_prints = None
                if part1_prints is not None:
                    plan_entry["current_part1_sha256"] = part1_prints.part1_sha256
                if prints is not None:
                    plan_entry["current_body_norm_sha256"] = prints.body_norm_sha256
            else:
                part1_ident = ident
                part1_main_path = main_path
                part1_prints = prints
                if prints is not None:
                    plan_entry["current_part1_sha256"] = prints.part1_sha256
                    plan_entry["current_body_norm_sha256"] = prints.body_norm_sha256
            part1_rejection = _evaluate_part1_for_apply(
                conn,
                ident=part1_ident,
                main_path=part1_main_path,
                plan_entry=plan_entry,
                prints=part1_prints,
                reviewed_summary=reviewed_summary,
            )
            if part1_rejection is not None:
                return None, (part1_rejection[0], part1_rejection[1], involved)

        p2_check = evaluate_part2_review_state(
            conn,
            plan_repo_root=ident.plan_repo_root,
            plan_rel_path=ident.plan_rel_path,
            main_path=main_path,
            current_fp=current_fp,
            prints=prints,
            use_norm_body=False,
            step_detail=step_detail,
        )
        latest_p2 = p2_check.record
        if p2_check.reason_code == "part2_not_reviewed" or latest_p2 is None:
            p1_row = conn.execute(
                "SELECT status, review_task_id, review_turn_id FROM plan_reviews "
                "WHERE plan_repo_root=? AND plan_rel_path=? AND plan_part=1 "
                "ORDER BY id DESC LIMIT 1",
                (ident.plan_repo_root, ident.plan_rel_path),
            ).fetchone()
            p1_note = (
                f" (Part 1 was reviewed by {p1_row['review_task_id']} turn {p1_row['review_turn_id']}, status={p1_row['status']}; Part 2 has not been reviewed.)"
                if p1_row is not None
                else ""
            )
            msg = (
                f"Plan {canon_label} has no Part 2 plan review record.{p1_note} "
                f"Next step: run a plan_review task with plan_part=2 for {main_path} until converged, then re-apply. "
                f"{reviewed_summary}"
            )
            return None, ("part2_not_reviewed", msg, involved)

        plan_entry["review_task_id"] = latest_p2["review_task_id"]
        plan_entry["review_turn_id"] = int(latest_p2["review_turn_id"])
        plan_entry["submitted_path"] = latest_p2["submitted_path"]
        plan_entry["reviewed_body_sha256"] = latest_p2["submitted_body_sha256"]

        if p2_check.reason_code == "review_not_converged":
            msg = (
                f"Plan {canon_label} latest Part 2 review ({latest_p2['review_task_id']} turn {latest_p2['review_turn_id']}) "
                f"did not converge (status={latest_p2['status']}, reason={latest_p2['reason'] or 'n/a'}). "
                f"Next step: address review findings in the plan and re-run Part 2 plan_review until converged, then re-apply. "
                f"{reviewed_summary}"
            )
            return None, ("review_not_converged", msg, involved)

        if p2_check.reason_code == "missing_body_marker":
            msg = (
                f"Plan {canon_label} latest Part 2 review ({latest_p2['review_task_id']} turn {latest_p2['review_turn_id']}) "
                f"was recorded without the standalone body-end marker '{PLAN_BODY_END_MARKER}'. "
                f"Next step: ensure the marker line is present and re-run Part 2 plan_review until converged. "
                f"{reviewed_summary}"
            )
            return None, ("missing_body_marker", msg, involved)

        reviewed_sha = str(latest_p2["submitted_body_sha256"] or "")
        if p2_check.reason_code == "body_changed_after_review":
            submitted_src = str(latest_p2["submitted_path"] or "")
            cause = find_matching_plan_body_edit_journal(
                conn,
                plan_repo_root=ident.plan_repo_root,
                plan_rel_path=ident.plan_rel_path,
                current_body_sha256=current_fp.sha256,
                deleted=False,
            )
            if cause is not None:
                reason_code = "body_changed_by_apply"
                cause_detail = (
                    f"Plan body for {canon_label} was modified by prior apply task {cause['task_id']} "
                    f"(turn {cause['turn_id']}, journal {cause['journal_id']}). "
                )
            else:
                reason_code = "body_changed_after_review"
                cause_detail = f"Plan body for {canon_label} changed after its latest Part 2 review. "

            diff_src_hint = (
                f" Note: reviewed copy ({submitted_src}) differs from main checkout ({main_path}); unify both before re-review."
                if submitted_src and submitted_src != str(main_path)
                else ""
            )
            msg = (
                f"{cause_detail}"
                f"Reviewed fingerprint={reviewed_sha[:12]} (from {submitted_src}, review {latest_p2['review_task_id']} turn {latest_p2['review_turn_id']}); "
                f"current fingerprint={current_fp.sha256[:12]} (from main checkout {main_path}).{diff_src_hint} "
                f"Next step: re-submit the updated plan at {main_path} for Part 2 plan_review until converged, then re-apply. "
                f"{reviewed_summary}"
            )
            return None, (reason_code, msg, involved)

        if step_detail is not None:
            stored_step_sha = str(latest_p2.get("part1_sha256") or "")
            plan_entry["step_detail"]["reviewed_step_sha256"] = latest_p2.get("part1_sha256")
            if p2_check.reason_code == "part1_step_changed_after_review":
                cause_detail = (
                    f"Logical step `{step_detail.step_id}` in main plan `{step_detail.main_plan_rel_path}` "
                    f"changed after step detail {canon_label} was reviewed "
                    f"({latest_p2['review_task_id']} turn {latest_p2['review_turn_id']}). "
                    if stored_step_sha
                    else f"Step detail {canon_label} latest Part 2 review "
                    f"({latest_p2['review_task_id']} turn {latest_p2['review_turn_id']}) "
                    f"has no recorded logical step fingerprint (part1_sha256 is empty) and cannot be matched "
                    f"against logical step `{step_detail.step_id}` in `{step_detail.main_plan_rel_path}`. "
                )
                msg = (
                    f"{cause_detail}"
                    f"Reviewed step fingerprint={stored_step_sha[:12] or 'n/a'}; "
                    f"current step fingerprint={step_detail.step_sha256[:12]} "
                    f"(from main plan {step_detail.main_plan_path}). "
                    f"Next step: update if needed and re-submit step detail {main_path} "
                    f"for Part 2 plan_review until converged, then re-apply. "
                    f"{reviewed_summary}"
                )
                return None, ("part1_step_changed_after_review", msg, involved)

        validated.append(plan_entry)

    return validated, None


# ---------------------------------------------------------------------------
# T10: Plan declaration parsing (prompt fixed lines, note key-values, 3-source priority)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PromptPlanDeclaration:
    """Parsed fixed-line declarations (``计划路径：`` / ``审核部分：``) from a single prompt."""

    has_plan_path: bool
    has_plan_part: bool
    plan_paths: tuple[str, ...] = ()
    plan_parts: tuple[int, ...] = ()
    plan_path_errors: tuple[str, ...] = ()
    plan_part_errors: tuple[str, ...] = ()

    @property
    def present(self) -> bool:
        return self.has_plan_path or self.has_plan_part

    @property
    def apply_valid(self) -> bool:
        return self.has_plan_path and not self.plan_path_errors and bool(self.plan_paths)


@dataclass(frozen=True)
class NotePlanDeclaration:
    """Parsed standalone ``plan=<path>`` / ``category=<val>`` tokens from a ``worktree_action`` note."""

    present: bool
    valid: bool
    plan_paths: tuple[str, ...] = ()
    apply_category: str | None = None
    error_code: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class ApplyPlanDeclaration:
    """Resolved apply-time declaration across ``formal`` > ``note`` > ``prompt`` priority."""

    present: bool
    valid: bool
    source: str | None = None  # "formal" | "note" | "prompt" | None
    source_turn_id: int | None = None  # populated when source == "prompt"
    plan_paths: tuple[str, ...] = ()
    apply_category: str | None = None
    error_code: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class ReviewPromptDeclaration:
    """Validated fixed-line plan-review declaration from a review turn's prompt."""

    present: bool
    valid: bool
    plan_path: str | None = None
    plan_part: int | None = None
    identity: CanonicalPlanIdentity | None = None
    error_code: str | None = None
    reason: str = ""


def _extract_active_lines(text: str) -> list[tuple[int, str]]:
    """Return ``(line_no, line)`` outside fenced code blocks and ``>`` blockquote lines.

    Fenced code block rules match ``rule_dict_check.py:79-94`` (``^ {0,3}(`{3,}|~{3,})``).
    """
    active: list[tuple[int, str]] = []
    fence: str | None = None
    for line_no, raw in enumerate(text.splitlines(), start=1):
        if fence is None:
            if _DECL_BLOCKQUOTE_RE.match(raw):
                continue
            m = _DECL_FENCE_RE.match(raw)
            if m:
                marker, info = m.group(1), m.group(2)
                if not (marker[0] == "`" and "`" in info):
                    fence = marker
                    continue
            active.append((line_no, raw))
        else:
            m = _DECL_FENCE_RE.match(raw)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not m.group(2).strip():
                fence = None
    return active


def _parse_prompt_plan_path_value(raw_value: str, line_no: int) -> tuple[str | None, str | None]:
    val = raw_value.strip()
    if not val:
        return None, f"第 {line_no} 行 `计划路径：` 后路径为空"
    if val[0] in ('"', "'"):
        quote = val[0]
        close = val.find(quote, 1)
        if close == -1:
            return None, f"第 {line_no} 行 `计划路径：` 存在未闭合引号 ({val!r})"
        if val[close + 1 :].strip():
            return None, f"第 {line_no} 行 `计划路径：` 闭合引号后存在多余内容 ({val!r})；多份计划请分多行书写"
        inner = val[1:close].strip()
        if not inner:
            return None, f"第 {line_no} 行 `计划路径：` 引号内路径为空"
        return inner, None
    if '"' in val:
        return None, f"第 {line_no} 行 `计划路径：` 存在多余或未闭合引号 ({val!r})"
    return val, None


def parse_prompt_plan_declarations(text: str | None) -> PromptPlanDeclaration:
    """Parse standalone ``计划路径：``/``计划路径:`` and ``审核部分：``/``审核部分:`` lines from prompt text.

    Excludes fenced code blocks and ``>`` blockquote lines; requires at most 3 leading ASCII spaces.
    """
    if not isinstance(text, str) or not text:
        return PromptPlanDeclaration(has_plan_path=False, has_plan_part=False)

    has_plan_path = False
    has_plan_part = False
    plan_paths: list[str] = []
    plan_parts: list[int] = []
    plan_path_errors: list[str] = []
    plan_part_errors: list[str] = []

    for line_no, line in _extract_active_lines(text):
        m_path = _PROMPT_PLAN_PATH_RE.match(line)
        if m_path is not None:
            has_plan_path = True
            val, err = _parse_prompt_plan_path_value(m_path.group(1), line_no)
            if err is not None:
                plan_path_errors.append(err)
            elif val is not None:
                plan_paths.append(val)
            continue

        m_part = _PROMPT_PLAN_PART_RE.match(line)
        if m_part is not None:
            has_plan_part = True
            raw_part = m_part.group(1).strip()
            if raw_part in ("1", "2"):
                plan_parts.append(int(raw_part))
            elif not raw_part:
                plan_part_errors.append(f"第 {line_no} 行 `审核部分：` 为空（必须为 1 或 2）")
            else:
                plan_part_errors.append(f"第 {line_no} 行 `审核部分：` 值 {raw_part!r} 非法（必须为 1 或 2）")

    return PromptPlanDeclaration(
        has_plan_path=has_plan_path,
        has_plan_part=has_plan_part,
        plan_paths=tuple(plan_paths),
        plan_parts=tuple(plan_parts),
        plan_path_errors=tuple(plan_path_errors),
        plan_part_errors=tuple(plan_part_errors),
    )


def _scan_note_kv_value(line: str, val_start: int, key: str) -> tuple[str | None, str | None, int]:
    """Scan the value immediately following ``plan=`` or ``category=`` in a note line."""
    n = len(line)
    if val_start >= n or line[val_start].isspace():
        return None, f"`{key}=` 缺少值", val_start
    ch = line[val_start]
    if ch == '"':
        close = line.find('"', val_start + 1)
        if close == -1:
            return None, f"`{key}=` 存在未闭合引号", n
        after = close + 1
        if after < n and not line[after].isspace():
            end = after
            while end < n and not line[end].isspace():
                end += 1
            return None, f"`{key}=` 闭合引号后存在非法尾随字符 ({line[val_start:end]!r})", end
        inner = line[val_start + 1 : close]
        if not inner.strip():
            return None, f"`{key}=` 引号内值为空", after
        return inner, None, after
    if ch == "'":
        close = line.find("'", val_start + 1)
        if close == -1:
            return None, f"`{key}=` 存在未闭合单引号（请使用双引号 {key}=\"<值>\"）", n
        end = close + 1
        while end < n and not line[end].isspace():
            end += 1
        return None, f"`{key}=` 不支持单引号（含空格请使用双引号 {key}=\"<值>\"）", end

    end = val_start
    while end < n and not line[end].isspace():
        end += 1
    val = line[val_start:end]
    if '"' in val:
        return None, f"`{key}=` 存在未闭合或位置错误的引号 ({val!r})", end
    return val, None, end


def parse_note_plan_declarations(note: str | None) -> NotePlanDeclaration:
    """Parse standalone ``plan=<path>`` / ``plan="<path>"`` and ``category=<val>`` tokens from ``note``.

    Excludes fenced code blocks and ``>`` blockquote lines; free text without those prefixes is ignored.
    """
    if not isinstance(note, str) or not note:
        return NotePlanDeclaration(present=False, valid=True)

    saw_plan = False
    saw_category = False
    plan_paths: list[str] = []
    categories: list[str] = []
    errors: list[str] = []

    for _, line in _extract_active_lines(note):
        i = 0
        n = len(line)
        while i < n:
            while i < n and line[i].isspace():
                i += 1
            if i >= n:
                break
            if line.startswith("plan=", i):
                saw_plan = True
                val, err, i = _scan_note_kv_value(line, i + 5, "plan")
                if err is not None:
                    errors.append(err)
                elif val is not None:
                    plan_paths.append(val)
            elif line.startswith("category=", i):
                saw_category = True
                val, err, i = _scan_note_kv_value(line, i + 9, "category")
                if err is not None:
                    errors.append(err)
                elif val is not None:
                    if val not in VALID_APPLY_CATEGORIES:
                        errors.append(
                            f"未知 category 值 {val!r}（仅允许 {APPLY_CATEGORY_MECHANICAL_BATCH}）"
                        )
                    else:
                        categories.append(val)
            else:
                while i < n and not line[i].isspace():
                    i += 1

    if not saw_plan and not saw_category:
        return NotePlanDeclaration(present=False, valid=True)

    if saw_plan and saw_category:
        errors.append("plan= 与 category= 不能混写（二选一）")
    if len(categories) > 1:
        errors.append(f"category= 只能声明一次（当前出现 {len(categories)} 次）")

    if errors:
        reason = f"备注 (note) 计划声明写错：{'；'.join(errors)}。{_NOTE_DECL_USAGE}"
        return NotePlanDeclaration(
            present=True,
            valid=False,
            error_code=MALFORMED_PLAN_DECLARATION_CODE,
            reason=reason,
        )

    if categories:
        return NotePlanDeclaration(
            present=True,
            valid=True,
            apply_category=categories[0],
        )
    return NotePlanDeclaration(
        present=True,
        valid=True,
        plan_paths=tuple(plan_paths),
    )


def resolve_apply_plan_declaration(
    *,
    plan_paths: Any = None,
    apply_category: Any = None,
    note: str | None = None,
    turn_prompts: Sequence[tuple[int, str | None]] | None = None,
) -> ApplyPlanDeclaration:
    """Resolve apply-time plan/category declaration with strict priority ``formal > note > prompt``.

    - Never merges across sources or across turns.
    - If the highest-priority matched source is malformed, returns ``valid=False`` with
      ``error_code='malformed_plan_declaration'`` and never falls back to lower-priority sources
      or earlier turns.
    - Pure function: does not read DB, config, or filesystem.
    """
    has_formal_plans = False
    if plan_paths is not None:
        if isinstance(plan_paths, (str, bytes)) or not isinstance(plan_paths, Sequence):
            has_formal_plans = True
        else:
            has_formal_plans = len(plan_paths) > 0
    has_formal_category = apply_category is not None

    if has_formal_plans or has_formal_category:
        formal_errors: list[str] = []
        cleaned_plans: list[str] = []
        cleaned_category: str | None = None

        if has_formal_plans:
            if isinstance(plan_paths, (str, bytes)) or not isinstance(plan_paths, Sequence):
                formal_errors.append("plan_paths 必须是路径列表，不能是单个字符串或非列表类型")
            else:
                for idx, item in enumerate(plan_paths, start=1):
                    if not isinstance(item, str) or not item.strip():
                        formal_errors.append(f"plan_paths 第 {idx} 项为空或非字符串 ({item!r})")
                    else:
                        cleaned_plans.append(item.strip())

        if has_formal_category:
            if not isinstance(apply_category, str) or not apply_category.strip():
                formal_errors.append(f"apply_category 为空或非字符串 ({apply_category!r})")
            elif apply_category.strip() not in VALID_APPLY_CATEGORIES:
                formal_errors.append(
                    f"未知 apply_category 值 {apply_category!r}（仅允许 {APPLY_CATEGORY_MECHANICAL_BATCH}）"
                )
            else:
                cleaned_category = apply_category.strip()

        if has_formal_plans and has_formal_category:
            formal_errors.append("plan_paths 与 apply_category 不能混写（二选一）")

        if formal_errors:
            reason = f"正式参数 (plan_paths / apply_category) 计划声明写错：{'；'.join(formal_errors)}。{_FORMAL_DECL_USAGE}"
            return ApplyPlanDeclaration(
                present=True,
                valid=False,
                source="formal",
                error_code=MALFORMED_PLAN_DECLARATION_CODE,
                reason=reason,
            )
        return ApplyPlanDeclaration(
            present=True,
            valid=True,
            source="formal",
            plan_paths=tuple(cleaned_plans),
            apply_category=cleaned_category,
        )

    note_decl = parse_note_plan_declarations(note)
    if note_decl.present:
        return ApplyPlanDeclaration(
            present=True,
            valid=note_decl.valid,
            source="note",
            plan_paths=note_decl.plan_paths,
            apply_category=note_decl.apply_category,
            error_code=note_decl.error_code,
            reason=note_decl.reason,
        )

    if turn_prompts:
        ordered_turns = sorted(turn_prompts, key=lambda pair: int(pair[0]), reverse=True)
        for turn_id, prompt_text in ordered_turns:
            p_decl = parse_prompt_plan_declarations(prompt_text)
            if p_decl.has_plan_path:
                tid = int(turn_id)
                if p_decl.apply_valid:
                    return ApplyPlanDeclaration(
                        present=True,
                        valid=True,
                        source="prompt",
                        source_turn_id=tid,
                        plan_paths=p_decl.plan_paths,
                    )
                reason = (
                    f"任务书固定行 (第 {tid} 轮) 计划声明写错："
                    f"{'；'.join(p_decl.plan_path_errors)}。{_PROMPT_APPLY_DECL_USAGE}"
                )
                return ApplyPlanDeclaration(
                    present=True,
                    valid=False,
                    source="prompt",
                    source_turn_id=tid,
                    error_code=MALFORMED_PLAN_DECLARATION_CODE,
                    reason=reason,
                )

    return ApplyPlanDeclaration(present=False, valid=True, source=None)


def parse_review_prompt_declaration(
    prompt: str | None,
    *,
    base_repo_root: Path | None = None,
) -> ReviewPromptDeclaration:
    """Parse and validate a plan-review prompt's fixed-line declaration (``计划路径：`` + ``审核部分：``).

    When ``base_repo_root`` is provided, also canonicalizes the path via ``resolve_plan_identity``
    and treats unresolvable paths as ``malformed_plan_declaration``.
    """
    parsed = parse_prompt_plan_declarations(prompt)
    if not parsed.present:
        return ReviewPromptDeclaration(present=False, valid=True)

    errors: list[str] = []
    errors.extend(parsed.plan_path_errors)
    errors.extend(parsed.plan_part_errors)

    if not parsed.has_plan_path:
        errors.append("写了 `审核部分：` 但缺少 `计划路径：` 行")
    elif len(parsed.plan_paths) > 1:
        errors.append(
            f"审计划任务书只能声明 1 份计划，当前声明了 {len(parsed.plan_paths)} 份（不可写多份）"
        )

    if not parsed.has_plan_part:
        errors.append("缺少 `审核部分：` 行（必须为 1 或 2）")
    elif len(parsed.plan_parts) > 1:
        errors.append(f"`审核部分：` 只能写一行，当前出现 {len(parsed.plan_parts)} 行")

    if errors:
        reason = f"审计划任务书固定行写错：{'；'.join(errors)}。{_PROMPT_REVIEW_DECL_USAGE}"
        return ReviewPromptDeclaration(
            present=True,
            valid=False,
            error_code=MALFORMED_PLAN_DECLARATION_CODE,
            reason=reason,
        )

    plan_path = parsed.plan_paths[0]
    plan_part = parsed.plan_parts[0]
    ident: CanonicalPlanIdentity | None = None
    if base_repo_root is not None:
        try:
            ident = resolve_plan_identity(plan_path, base_repo_root=base_repo_root)
        except BrokerDBError as exc:
            reason = (
                f"审计划任务书固定行写错：计划路径 {plan_path!r} 无法换算：{exc.message}。"
                f"{_PROMPT_REVIEW_DECL_USAGE}"
            )
            return ReviewPromptDeclaration(
                present=True,
                valid=False,
                plan_path=plan_path,
                plan_part=plan_part,
                error_code=MALFORMED_PLAN_DECLARATION_CODE,
                reason=reason,
            )

    return ReviewPromptDeclaration(
        present=True,
        valid=True,
        plan_path=plan_path,
        plan_part=plan_part,
        identity=ident,
    )


# ---------------------------------------------------------------------------
# T12: Shared apply plan-gate evaluation & read-only hook pre-checks
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ApplyPlanGateResult:
    """Outcome of evaluating the apply plan gate across formal/note/prompt declarations."""

    allowed: bool
    reason_code: str | None = None
    reason: str = ""
    declaration: ApplyPlanDeclaration | None = None
    apply_category: str | None = None
    validated_plans: list[dict[str, Any]] | None = None
    involved_plans: list[dict[str, Any]] = field(default_factory=list)
    code_files: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class HookApplyPrecheck:
    """Result of read-only hook pre-checks mirroring ``git_ops.apply_task`` Steps 1-4."""

    ready: bool
    skip_reason: str | None = None
    task_id: str = ""
    turn_id: int = 0
    repo_root: Path | None = None
    artifact_dir: Path | None = None
    patch_sha256: str = ""
    manifest: list[dict[str, Any]] = field(default_factory=list)
    turn_prompts: tuple[tuple[int, str | None], ...] = ()


def evaluate_apply_plan_gate(
    conn: sqlite3.Connection,
    *,
    repo_root: Path,
    manifest: list[dict[str, Any]],
    shared_rule_dictionary_path: str | Path | None = None,
    plan_paths: Any = None,
    apply_category: Any = None,
    note: str | None = None,
    turn_prompts: Sequence[tuple[int, str | None]] | None = None,
) -> ApplyPlanGateResult:
    """Evaluate apply-time plan gate using unified 3-source declaration resolution.

    - Empty manifests and docs-only changes always pass (even if a declaration is malformed).
    - Code/non-draft-config changes require either a valid ``mechanical_batch`` category or
      converged Part 2 reviews for every declared plan (malformed declarations reject without
      falling back to lower-priority sources).
    """
    decl = resolve_apply_plan_declaration(
        plan_paths=plan_paths,
        apply_category=apply_category,
        note=note,
        turn_prompts=turn_prompts,
    )
    if not manifest:
        rec_cat = (
            APPLY_CATEGORY_MECHANICAL_BATCH
            if (decl.valid and decl.apply_category == APPLY_CATEGORY_MECHANICAL_BATCH)
            else None
        )
        return ApplyPlanGateResult(allowed=True, declaration=decl, apply_category=rec_cat)

    rule_dict, _dict_src, dict_err = load_dictionary_for_apply(repo_root, shared_rule_dictionary_path)
    if rule_dict is None:
        reason = (
            f"Cannot classify modified files for apply plan check: {dict_err}. "
            "Configure a shared rule dictionary via `agent-broker plan-gate enable --shared-dict <path>` "
            "or add a repo rule dictionary (or disable via `agent-broker plan-gate disable`)."
        )
        return ApplyPlanGateResult(
            allowed=False,
            reason_code="dictionary_unavailable",
            reason=reason,
            declaration=decl,
            involved_plans=[],
            code_files=[str(e.get("path") or "") for e in manifest],
        )

    code_files = [
        str(e["path"]) for e in manifest if classify_rel_path(rule_dict, str(e.get("path") or ""))
    ]
    if not code_files:
        return ApplyPlanGateResult(
            allowed=True,
            declaration=decl,
            apply_category=None,
            validated_plans=None,
            code_files=[],
        )

    if not decl.valid:
        return ApplyPlanGateResult(
            allowed=False,
            reason_code=decl.error_code or MALFORMED_PLAN_DECLARATION_CODE,
            reason=decl.reason,
            declaration=decl,
            involved_plans=[],
            code_files=code_files,
        )

    if decl.apply_category == APPLY_CATEGORY_MECHANICAL_BATCH:
        return ApplyPlanGateResult(
            allowed=True,
            declaration=decl,
            apply_category=APPLY_CATEGORY_MECHANICAL_BATCH,
            validated_plans=None,
            code_files=code_files,
        )

    validated_plans, rejection = evaluate_plans_for_apply(
        conn,
        repo_root=repo_root,
        plan_paths=decl.plan_paths,
        code_files=code_files,
    )
    if rejection is not None:
        rcode, rmsg, involved = rejection
        return ApplyPlanGateResult(
            allowed=False,
            reason_code=rcode,
            reason=rmsg,
            declaration=decl,
            involved_plans=involved,
            code_files=code_files,
        )

    return ApplyPlanGateResult(
        allowed=True,
        declaration=decl,
        apply_category=None,
        validated_plans=validated_plans,
        code_files=code_files,
    )


def precheck_apply_for_hook(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    expected_patch_sha256: str | None = None,
    require_review_match: bool = False,
    remaining_s_fn: Callable[[], float] | None = None,
) -> HookApplyPrecheck:
    """Strictly read-only pre-checks mirroring ``git_ops.apply_task`` Steps 1-4 in exact order.

    Returns ``HookApplyPrecheck(ready=False, ...)`` whenever ``apply_task`` would exit early
    (recovery, idempotent replay, baseline drift, dirty tree, blocked status, patch mismatch,
    or failed code-review gate) so the hook never masks original broker errors or writes rows.
    """
    if not isinstance(task_id, str) or not task_id.strip():
        return HookApplyPrecheck(ready=False, skip_reason="empty_task_id")
    tid = task_id.strip()
    rem = remaining_s_fn if remaining_s_fn is not None else (lambda: 0.8)

    # Task & latest turn exist
    task_row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (tid,)).fetchone()
    if task_row is None:
        return HookApplyPrecheck(ready=False, skip_reason="task_not_found")
    turn_id = int(task_row["latest_turn_id"])
    turn_row = conn.execute(
        "SELECT * FROM turns WHERE task_id=? AND turn_id=?",
        (tid, turn_id),
    ).fetchone()
    if turn_row is None:
        return HookApplyPrecheck(ready=False, skip_reason="turn_not_found")
    repo_root_raw = task_row["repo_root"]
    if not repo_root_raw:
        return HookApplyPrecheck(ready=False, skip_reason="no_repo_root")
    repo_root = Path(str(repo_root_raw)).resolve()
    if not repo_root.is_dir():
        return HookApplyPrecheck(ready=False, skip_reason="repo_root_missing")

    # Step 1: Repo-wide unresolved applying | conflict_manual check FIRST
    unresolved = conn.execute(
        "SELECT task_id, status FROM apply_journals "
        "WHERE repo_root=? AND status IN ('applying','conflict_manual') "
        "ORDER BY created_at ASC LIMIT 1",
        (str(repo_root),),
    ).fetchone()
    if unresolved is not None:
        return HookApplyPrecheck(ready=False, skip_reason="unresolved_journal")

    # Step 2: Idempotent applied / resolved_applied check
    if task_row["apply_status"] in (ApplyStatus.APPLIED.value, ApplyStatus.RESOLVED_APPLIED.value):
        return HookApplyPrecheck(ready=False, skip_reason="already_applied")

    # Step 3: Baseline HEAD & branch (NOTE: HEAD MUST precede --abbrev-ref HEAD!) + clean tree
    r_git1 = rem()
    if r_git1 <= 0.1:
        return HookApplyPrecheck(ready=False, skip_reason="deadline_exceeded")
    try:
        proc_rev = subprocess.run(
            ["git", "rev-parse", "HEAD", "--abbrev-ref", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            check=True,
            timeout=min(0.8, r_git1),
        )
    except (subprocess.SubprocessError, OSError):
        return HookApplyPrecheck(ready=False, skip_reason="git_rev_parse_failed")
    rev_lines = proc_rev.stdout.decode("utf-8", errors="replace").splitlines()
    if len(rev_lines) < 2:
        return HookApplyPrecheck(ready=False, skip_reason="git_rev_parse_malformed")
    cur_head = rev_lines[0].strip()
    cur_branch = rev_lines[1].strip()
    if cur_branch != task_row["target_branch"] or cur_head != task_row["base_oid"]:
        return HookApplyPrecheck(ready=False, skip_reason="baseline_moved")

    r_git2 = rem()
    if r_git2 <= 0.1:
        return HookApplyPrecheck(ready=False, skip_reason="deadline_exceeded")
    try:
        proc_st = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=normal"],
            cwd=str(repo_root),
            capture_output=True,
            check=True,
            timeout=min(0.8, r_git2),
        )
    except (subprocess.SubprocessError, OSError):
        return HookApplyPrecheck(ready=False, skip_reason="git_status_failed")
    if proc_st.stdout.decode("utf-8", errors="replace").strip() != "":
        return HookApplyPrecheck(ready=False, skip_reason="working_tree_dirty")

    artifact_dir = Path(turn_row["artifact_dir"]) if turn_row["artifact_dir"] else None
    if artifact_dir is None or not (artifact_dir / "manifest.json").is_file():
        return HookApplyPrecheck(ready=False, skip_reason="manifest_missing")
    try:
        manifest = json.loads((artifact_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return HookApplyPrecheck(ready=False, skip_reason="manifest_unreadable")
    if not isinstance(manifest, list):
        return HookApplyPrecheck(ready=False, skip_reason="manifest_invalid")

    actual_sha = turn_row["patch_sha256"]
    target_sha = expected_patch_sha256 or actual_sha

    # Step 4: apply_status, latest turn completed, patch_sha256, optional code-review match
    try:
        cur_apply_status = ApplyStatus(task_row["apply_status"])
    except ValueError:
        return HookApplyPrecheck(ready=False, skip_reason="unknown_apply_status")
    if cur_apply_status in BLOCKED_TASK_APPLY_STATUSES:
        return HookApplyPrecheck(ready=False, skip_reason="blocked_apply_status")
    if turn_row["status"] != "completed":
        return HookApplyPrecheck(ready=False, skip_reason="turn_not_completed")
    if turn_row["patch_sha256"] != target_sha:
        return HookApplyPrecheck(ready=False, skip_reason="patch_mismatch")

    if require_review_match:
        any_rev = conn.execute(
            "SELECT 1 FROM reviews WHERE source_task_id=? LIMIT 1",
            (tid,),
        ).fetchone()
        if any_rev is not None:
            pend = conn.execute(
                "SELECT 1 FROM reviews WHERE source_task_id=? AND source_turn_id=? "
                "AND patch_sha256=? AND verdict='pending' LIMIT 1",
                (tid, turn_id, target_sha),
            ).fetchone()
            if pend is not None:
                return HookApplyPrecheck(ready=False, skip_reason="review_pending")
            latest_rev = conn.execute(
                "SELECT verdict, review_seq FROM reviews "
                "WHERE source_task_id=? AND source_turn_id=? AND patch_sha256=? AND review_seq IS NOT NULL "
                "ORDER BY review_seq DESC LIMIT 1",
                (tid, turn_id, target_sha),
            ).fetchone()
            if latest_rev is None or latest_rev["verdict"] != ReviewVerdict.APPROVED.value:
                return HookApplyPrecheck(ready=False, skip_reason="review_not_approved")

    prompt_rows = conn.execute(
        "SELECT turn_id, prompt FROM turns WHERE task_id=? AND turn_id <= ? ORDER BY turn_id DESC",
        (tid, turn_id),
    ).fetchall()
    turn_prompts = tuple((int(r["turn_id"]), r["prompt"]) for r in prompt_rows)

    return HookApplyPrecheck(
        ready=True,
        task_id=tid,
        turn_id=turn_id,
        repo_root=repo_root,
        artifact_dir=artifact_dir,
        patch_sha256=str(target_sha or ""),
        manifest=manifest,
        turn_prompts=turn_prompts,
    )


# ---------------------------------------------------------------------------
# Review scheme, fingerprints and part state (plan T8)
# ---------------------------------------------------------------------------

REVIEW_SCHEME_LEGACY = "legacy"
REVIEW_SCHEME_TRIPLE = "triple"

# Statuses that count as a verdict of the multi-lane forward/adversary review (plan 4.9):
# the review verdicts and the program verdicts. Waiting, failed, cancelled, lanes_incomplete
# and advisory rows are skipped wherever they sit.
VERDICT_REVIEW_STATUSES = (
    "converged",
    "not_converged",
    "needs_user",
    "precheck_rejected",
    "part1_not_passed",
)

PART_STATE_PASSED = "passed"
PART_STATE_NOT_PASSED = "not_passed"
PART_STATE_NOT_REVIEWED = "not_reviewed"
PART_STATE_CHANGED = "changed"

# The lanes the new review runs (plan 4.7).
REVIEW_LANES = ("forward1", "forward2", "adversary")

# The states an objection goes through (plan 4.3). The state of the plan review
# row does not change with them, and there is no "waiting for the user" state
# there: an objection that waits for the user waits on its own.
OBJECTION_STATUS_PENDING = "待核对"
OBJECTION_STATUS_TO_USER = "待使用者定"
OBJECTION_STATUS_SETTLED = "已定"
OBJECTION_STATUSES = (
    OBJECTION_STATUS_PENDING,
    OBJECTION_STATUS_TO_USER,
    OBJECTION_STATUS_SETTLED,
)


def plan_gate_enabled(conn: sqlite3.Connection) -> bool:
    """Whether the total switch is on. Off means: everything runs the old way."""
    try:
        row = conn.execute(
            "SELECT value FROM runtime_flags WHERE key=?", (PLAN_GATE_ENABLED_FLAG_KEY,)
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    if row is None:
        return False
    return str(row[0]).strip() == "1"


def current_scheme(conn: sqlite3.Connection) -> str:
    """The review scheme marker: legacy (old way) or triple (new way)."""
    try:
        row = conn.execute(
            "SELECT value FROM runtime_flags WHERE key=?", (PLAN_GATE_REVIEW_SCHEME_FLAG_KEY,)
        ).fetchone()
    except sqlite3.OperationalError:
        return REVIEW_SCHEME_LEGACY
    if row is None:
        return REVIEW_SCHEME_LEGACY
    value = str(row[0]).strip()
    return value if value in (REVIEW_SCHEME_LEGACY, REVIEW_SCHEME_TRIPLE) else REVIEW_SCHEME_LEGACY


def triple_enabled_at(conn: sqlite3.Connection) -> float | None:
    """Return the timestamp when ``plan_gate.review_scheme`` was enabled as ``'triple'``."""
    try:
        row = conn.execute(
            "SELECT value, updated_at FROM runtime_flags WHERE key=?",
            (PLAN_GATE_REVIEW_SCHEME_FLAG_KEY,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None or str(row[0] or "").strip() != REVIEW_SCHEME_TRIPLE:
        return None
    try:
        return float(row[1])
    except (TypeError, ValueError):
        return None


def triple_first_enabled_at(conn: sqlite3.Connection) -> float | None:
    """Return the moment the new review scheme was switched on for the first time.

    ``plan_gate.review_scheme`` is refreshed when the switch is turned off and on again; the
    extra ``plan_gate.review_scheme.first_enabled_at`` row keeps the original switch point, so
    "plans that were already in flight before the switch" stays anchored to it (plan T32g).
    Databases that never recorded that row fall back to the scheme marker's own timestamp.
    """
    try:
        row = conn.execute(
            "SELECT updated_at FROM runtime_flags WHERE key=?",
            (PLAN_GATE_FIRST_ENABLED_AT_FLAG_KEY,),
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    if row is not None and row[0] is not None:
        try:
            return float(row[0])
        except (TypeError, ValueError):
            pass
    return triple_enabled_at(conn)


def is_pre_enable_in_flight_plan(
    conn: sqlite3.Connection,
    plan_repo_root: str,
    plan_rel_path: str,
) -> bool:
    """Whether a plan was already in-flight before ``triple`` was enabled (plan T32g, 1A).

    True iff the plan has never received a real multi-lane review outcome
    (``status IN ('converged', 'not_converged', 'needs_user')``) under ``scheme='triple'``
    for Part 1 (program-rejected rows like ``precheck_rejected`` that dispatched no models
    do not count), AND either:
    1. ``plan_reviews`` has any pre-enable row with a real review outcome for
       ``(plan_repo_root, plan_rel_path)`` with ``created_at < enabled_at``,
       ``(scheme IS NULL OR scheme='legacy')``, and
       ``status IN ('converged', 'not_converged', 'needs_user')`` (or, when no ``enabled_at``
       timestamp is recorded in an older DB, any ``scheme IS NULL`` row with that status filter); or
    2. ``apply_journals`` has any row with ``created_at < enabled_at`` whose ``plan_paths_json``
       contains ``(plan_repo_root, plan_rel_path)``; or
    3. a task was already bound to this plan before the switch point (the *first* switch
       point, ``triple_first_enabled_at``): ``plan_reviews`` has any row with
       ``created_at < first_enabled_at`` for this plan (whatever the row's status is — the
       review task was dispatched even though it never produced a review outcome), or
       ``plan_apply_rejections`` has any row with ``created_at < first_enabled_at`` whose
       ``plans_json`` names this plan (a write task was bound to this plan and its apply was
       rejected, so there is no apply journal). See ``_has_pre_enable_task_binding``.
    """
    if not plan_repo_root or not plan_rel_path:
        return False

    has_triple_part1 = (
        conn.execute(
            "SELECT 1 FROM plan_reviews "
            "WHERE plan_repo_root=? AND plan_rel_path=? AND plan_part=1 AND scheme=? "
            "AND status IN ('converged', 'not_converged', 'needs_user') LIMIT 1",
            (plan_repo_root, plan_rel_path, REVIEW_SCHEME_TRIPLE),
        ).fetchone()
        is not None
    )
    if has_triple_part1:
        return False

    enabled_at = triple_enabled_at(conn)
    if enabled_at is not None:
        has_pre_review = (
            conn.execute(
                "SELECT 1 FROM plan_reviews "
                "WHERE plan_repo_root=? AND plan_rel_path=? "
                "AND created_at < ? AND (scheme IS NULL OR scheme=?) "
                "AND status IN ('converged', 'not_converged', 'needs_user') LIMIT 1",
                (plan_repo_root, plan_rel_path, enabled_at, REVIEW_SCHEME_LEGACY),
            ).fetchone()
            is not None
        )
    else:
        has_pre_review = (
            conn.execute(
                "SELECT 1 FROM plan_reviews "
                "WHERE plan_repo_root=? AND plan_rel_path=? AND scheme IS NULL "
                "AND status IN ('converged', 'not_converged', 'needs_user') LIMIT 1",
                (plan_repo_root, plan_rel_path),
            ).fetchone()
            is not None
        )
    if has_pre_review:
        return True

    if enabled_at is None:
        return False
    try:
        aj_rows = conn.execute(
            "SELECT plan_paths_json FROM apply_journals "
            "WHERE created_at < ? AND plan_paths_json IS NOT NULL",
            (enabled_at,),
        ).fetchall()
    except sqlite3.OperationalError:
        aj_rows = []
    for aj_row in aj_rows:
        raw_json = aj_row[0]
        if not raw_json:
            continue
        try:
            entries = json.loads(raw_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if (
                isinstance(entry, dict)
                and str(entry.get("plan_repo_root") or "") == plan_repo_root
                and str(entry.get("plan_rel_path") or "") == plan_rel_path
            ):
                return True
    # 3. 启用时间点之前就有绑定这份计划的任务记录（派过活、但没审过也没合过）。
    #    这里用「首次启用时间点」：先退回 legacy 再打开，不会把老计划的在途起点往后挪。
    first_enabled_at = triple_first_enabled_at(conn)
    if first_enabled_at is None:
        return False
    return _has_pre_enable_task_binding(conn, plan_repo_root, plan_rel_path, first_enabled_at)


def _has_pre_enable_task_binding(
    conn: sqlite3.Connection,
    plan_repo_root: str,
    plan_rel_path: str,
    enabled_at: float,
) -> bool:
    """Whether a task was already bound to this plan before ``enabled_at`` (plan T32g, 1A).

    Two kinds of records count as "a task was already bound to this plan":
    1. ``plan_reviews`` has any row with ``created_at < enabled_at`` for
       ``(plan_repo_root, plan_rel_path)`` — the review task was dispatched, whatever the row's
       status is (``pending`` / ``precheck_rejected`` / ``failed`` / ``cancelled`` / ...). A plan
       that was dispatched but never produced a review outcome was still in flight before the
       switch, so it stays released instead of having to go back for a Part 1 review.
    2. ``plan_apply_rejections`` has any row with ``created_at < enabled_at`` whose
       ``plans_json`` names ``(plan_repo_root, plan_rel_path)`` — a write task was bound to this
       plan and its apply was rejected, so there is no apply journal row either.
    """
    try:
        row = conn.execute(
            "SELECT 1 FROM plan_reviews "
            "WHERE plan_repo_root=? AND plan_rel_path=? AND created_at < ? LIMIT 1",
            (plan_repo_root, plan_rel_path, enabled_at),
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    if row is not None:
        return True

    try:
        rej_rows = conn.execute(
            "SELECT plans_json FROM plan_apply_rejections "
            "WHERE created_at < ? AND plans_json IS NOT NULL",
            (enabled_at,),
        ).fetchall()
    except sqlite3.OperationalError:
        return False
    for rej_row in rej_rows:
        raw_json = rej_row[0]
        if not raw_json:
            continue
        try:
            entries = json.loads(raw_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if (
                isinstance(entry, dict)
                and str(entry.get("plan_repo_root") or "") == plan_repo_root
                and str(entry.get("plan_rel_path") or "") == plan_rel_path
            ):
                return True
    return False


def scheme_for_plan(
    conn: sqlite3.Connection,
    plan_repo_root: str,
    plan_rel_path: str,
    plan_part: int | None = None,
) -> str:
    """Which way this part of this plan is reviewed (plan 4.2).

    Only Part 1 ever goes through the multi-lane forward/adversary review, and only while the switch is on;
    Part 2 always runs the two lanes. How the plan was reviewed before does not matter.
    """
    if not plan_gate_enabled(conn) or current_scheme(conn) != REVIEW_SCHEME_TRIPLE:
        return REVIEW_SCHEME_LEGACY
    if plan_part is not None and int(plan_part) != 1:
        return REVIEW_SCHEME_LEGACY
    return REVIEW_SCHEME_TRIPLE


@dataclass(frozen=True)
class PlanFingerprints:
    """The two fingerprints of a plan file: Part 1 and the whole body."""

    part1_sha256: str
    body_norm_sha256: str


def compute_plan_fingerprints(path: Path) -> PlanFingerprints:
    """Fingerprint a plan file: Part 1 (status line excluded) and Part 1 + Part 2."""
    raw = Path(path).read_bytes()
    return PlanFingerprints(
        part1_sha256=plan_text.part1_sha256(raw),
        body_norm_sha256=plan_text.body_norm_sha256(raw),
    )


def fingerprints_to_store(path: Path) -> tuple[str | None, str | None]:
    """送审时要存的两个指纹：（第 1 部分的, 整份正文的）。

    没有唯一合法的第 1 部分结束标记，第 1 部分的那个就不存：那时它把整份正文都算进去了，
    以后接着写第 2 部分会被当成「第 1 部分改过」。文件读不出来时两个都不存。
    """
    try:
        prints = compute_plan_fingerprints(path)
        marked = plan_text.has_unique_part1_end(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None, None
    return prints.part1_sha256 if marked else None, prints.body_norm_sha256


@dataclass(frozen=True)
class PlanPartState:
    """What one part of one plan is right now (plan 4.9)."""

    state: str
    record: dict[str, Any] | None
    reason: str
    small_edit: dict[str, Any] | None = None

    @property
    def passed(self) -> bool:
        return self.state == PART_STATE_PASSED

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "state": self.state,
            "passed": self.passed,
            "reason": self.reason,
            "record": self.record,
        }
        if self.small_edit is not None:
            out["small_edit"] = self.small_edit
        return out


def _is_pre_triple_row(record: dict[str, Any]) -> bool:
    """两路审的记录（旧库里升级上来的 ``scheme`` 是空的）。"""
    return (record.get("scheme") or REVIEW_SCHEME_LEGACY) == REVIEW_SCHEME_LEGACY


def latest_converged_part1_row(
    conn: sqlite3.Connection,
    plan_repo_root: str,
    plan_rel_path: str,
) -> dict[str, Any] | None:
    """该计划第 1 部分历史上最近一条真正通过（converged=1）的审核记录。"""
    row = conn.execute(
        "SELECT * FROM plan_reviews "
        "WHERE plan_repo_root=? AND plan_rel_path=? AND plan_part=1 "
        "AND status='converged' AND converged=1 "
        "AND (scheme=? OR scheme IS NULL OR scheme=?) "
        "ORDER BY id DESC LIMIT 1",
        (plan_repo_root, plan_rel_path, REVIEW_SCHEME_TRIPLE, REVIEW_SCHEME_LEGACY),
    ).fetchone()
    return dict(row) if row is not None else None


def latest_part1_small_edit_row(
    conn: sqlite3.Connection,
    plan_repo_root: str,
    plan_rel_path: str,
) -> dict[str, Any] | None:
    """user_quotes 中最新一条有效的第 1 部分小改动登记；旧库缺列时返回 None。"""
    try:
        row = conn.execute(
            "SELECT id, quote, source, quoted_at, created_at, part1_sha256, after_review_id "
            "FROM user_quotes "
            "WHERE purpose='small_edit' AND plan_repo_root=? AND plan_rel_path=? AND plan_part=1 "
            "AND part1_sha256 IS NOT NULL AND part1_sha256 <> '' "
            "ORDER BY id DESC LIMIT 1",
            (plan_repo_root, plan_rel_path),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return dict(row) if row is not None else None


def latest_part_verdict_row(
    conn: sqlite3.Connection,
    plan_repo_root: str,
    plan_rel_path: str,
    plan_part: int,
) -> dict[str, Any] | None:
    """这一部分最新一条判出结果的记录；还在审、没跑成、取消、缺路、参考意见的一律跳过。

    第 1 部分除了多路正反审核的，也认启用前两路判出结果的（收敛、没收敛）：两种放在一起看最新一条。
    """
    placeholders = ",".join("?" for _ in VERDICT_REVIEW_STATUSES)
    wanted = f"(scheme=? AND status IN ({placeholders}))"
    params: list[Any] = [REVIEW_SCHEME_TRIPLE, *VERDICT_REVIEW_STATUSES]
    if int(plan_part) == 1:
        wanted = f"({wanted} OR ((scheme IS NULL OR scheme=?) AND status IN ('converged', 'not_converged')))"
        params.append(REVIEW_SCHEME_LEGACY)
    # 停下以后被送审入口直接退回的重复送审（status='needs_user' 且 counts_round=0）不盖住前面真正判过的一轮，
    # 免得前面那一轮经放行或判异议重算解除拦停（或通过）以后，仍被那条退回记录盖着。
    row = conn.execute(
        "SELECT * FROM plan_reviews WHERE plan_repo_root=? AND plan_rel_path=? AND plan_part=? "
        f"AND {wanted} "
        "AND NOT (scheme=? AND status='needs_user' AND COALESCE(counts_round, 0)=0 "
        "AND EXISTS ("
        "SELECT 1 FROM plan_reviews prev "
        "WHERE prev.plan_repo_root=plan_reviews.plan_repo_root "
        "AND prev.plan_rel_path=plan_reviews.plan_rel_path "
        "AND prev.plan_part=plan_reviews.plan_part "
        "AND prev.scheme=? AND (prev.counts_round=1 OR prev.status='converged') "
        "AND prev.id < plan_reviews.id)) "
        "ORDER BY id DESC LIMIT 1",
        (
            plan_repo_root,
            plan_rel_path,
            int(plan_part),
            *params,
            REVIEW_SCHEME_TRIPLE,
            REVIEW_SCHEME_TRIPLE,
        ),
    ).fetchone()
    return dict(row) if row is not None else None


def query_plan_part_state(
    conn: sqlite3.Connection,
    plan_repo_root: str,
    plan_rel_path: str,
    plan_part: Any,
    *,
    plan_path: Path | None = None,
) -> PlanPartState:
    """The state of one part of one plan: passed, not passed, not reviewed or changed.

    Only the latest verdict row counts (``latest_part_verdict_row``). A Part 1 that
    converged under the two lanes before the switch was on is taken as passed; it is
    compared with the file only when it has a fingerprint.
    """
    part = validate_plan_part(plan_part)
    record = latest_part_verdict_row(conn, plan_repo_root, plan_rel_path, part)
    if record is None:
        return PlanPartState(PART_STATE_NOT_REVIEWED, None, f"第 {part} 部分没有判出结果的审核记录")
    if part == 1:
        se = latest_part1_small_edit_row(conn, plan_repo_root, plan_rel_path)
        if se is not None and int(se["after_review_id"] or 0) >= int(record["id"]):
            base_converged = latest_converged_part1_row(conn, plan_repo_root, plan_rel_path)
            if base_converged is not None:
                se_sha = str(se["part1_sha256"])
                effective_record = {
                    **base_converged,
                    "part1_sha256": se_sha,
                    "status": "converged",
                    "converged": 1,
                }
                se_meta = {
                    "quote_id": int(se["id"]),
                    "part1_sha256": se_sha,
                    "source": se["source"],
                    "quoted_at": se["quoted_at"],
                    "base_review_id": int(base_converged["id"]),
                    "after_review_id": int(se["after_review_id"] or 0),
                }
                target = (
                    Path(plan_path)
                    if plan_path is not None
                    else main_checkout_plan_path(plan_repo_root, plan_rel_path)
                )
                try:
                    raw = target.read_bytes()
                    text = raw.decode("utf-8")
                except (OSError, UnicodeDecodeError):
                    return PlanPartState(
                        PART_STATE_CHANGED,
                        effective_record,
                        "计划文件读不出来，没法核对指纹",
                        small_edit=se_meta,
                    )
                if not plan_text.has_unique_part1_end(text):
                    return PlanPartState(
                        PART_STATE_CHANGED,
                        effective_record,
                        "计划在登记小改动之后缺少唯一合法的第 1 部分结束标记",
                        small_edit=se_meta,
                    )
                current = plan_text.part1_sha256(raw)
                if current == se_sha:
                    return PlanPartState(
                        PART_STATE_PASSED,
                        effective_record,
                        f"已凭使用者原话登记第 1 部分小改动，免重审（原话 #{int(se['id'])}）",
                        small_edit=se_meta,
                    )
                return PlanPartState(
                    PART_STATE_CHANGED,
                    effective_record,
                    "计划在登记小改动之后又改过",
                    small_edit=se_meta,
                )
    passed = is_plan_review_converged(record)
    if not passed and _is_pre_triple_row(record):
        # 启用前最新一轮没收敛：就是没通过，不管文件后来改没改。
        return PlanPartState(PART_STATE_NOT_PASSED, record, "没通过")
    stored = record.get("part1_sha256") if part == 1 else record.get("body_norm_sha256")
    if stored:
        target = (
            Path(plan_path)
            if plan_path is not None
            else main_checkout_plan_path(plan_repo_root, plan_rel_path)
        )
        try:
            prints = compute_plan_fingerprints(target)
        except (OSError, UnicodeDecodeError):
            return PlanPartState(PART_STATE_CHANGED, record, "计划文件读不出来，没法核对指纹")
        current = prints.part1_sha256 if part == 1 else prints.body_norm_sha256
        if current != stored:
            return PlanPartState(PART_STATE_CHANGED, record, "计划在审核之后改过")
    if passed:
        return PlanPartState(PART_STATE_PASSED, record, "通过了")
    return PlanPartState(PART_STATE_NOT_PASSED, record, "没通过")




@dataclass(frozen=True)
class TripleEnableCheck:
    """Whether the multi-lane forward/adversary review may be switched on, and why not."""

    ok: bool
    blockers: tuple[str, ...]
    exam: dict[str, Any]


def check_triple_enable_preconditions(
    conn: sqlite3.Connection,
    *,
    rules_repo: Path | None,
    settings: "PlanReviewSettings",
    state_dir: Path | str | None = None,
) -> TripleEnableCheck:
    """启用多路正反审核前要满足的两项条件：规则库完整可读无 problems、检查表已定稿。

    按 T32e / P27 / P30 口径，启用检查不再卡考试成绩与能用名单；规则正文改字不会拦启用。
    """
    del conn, settings, state_dir
    blockers: list[str] = []
    if rules_repo is None:
        blockers.append("规则仓位置定不出来（plan_gate.shared_rule_dictionary_path 没设）")
    else:
        try:
            book = load_rule_book(rules_repo)
        except (FileNotFoundError, RuntimeError, OSError) as exc:
            blockers.append(f"规则仓读不出来：{exc}")
        else:
            # 只读到一部分也不许打开：打开以后每一轮都会因此停下，审不了。
            if book.problems:
                blockers.append(incomplete_reason(book))
            if not book.ready_for_triple:
                blockers.append("规则仓的检查表还没定稿（第一行要是「状态：使用者已定」）")
    return TripleEnableCheck(ok=not blockers, blockers=tuple(blockers), exam={})
