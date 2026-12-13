"""Plan path canonicalization, body fingerprinting, and plan-review binding helpers."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any

from agent_broker.db import BrokerDBError
from agent_broker.models import AttemptStatus, ErrorCode
from agent_broker.principles import (
    _is_linked_worktree_gitdir,
    _read_gitfile_gitdir,
    _resolve_common_git_dir,
    _resolve_git_main_checkout,
)

# Standalone marker line separating the reviewed plan body from post-body review records/status.
PLAN_BODY_END_MARKER = "<!-- plan-body-end：这一行之前是送审的正文，之后的内容不算正文 -->"
_PLAN_BODY_END_MARKER_BYTES = PLAN_BODY_END_MARKER.encode("utf-8")

VALID_PLAN_PARTS: frozenset[int] = frozenset({1, 2})
PLAN_REVIEW_ROLES: frozenset[str] = frozenset({"review", "code_review", "plan_review"})

# Canonical single-lane reasons for plan reviews (persisted in plan_reviews.single_lane_reason).
SINGLE_LANE_POOL_DEGRADED = "pool_degraded"
SINGLE_LANE_STICKY_RESUME = "sticky_single_resume"
SINGLE_LANE_EXPLICIT_WORKER = "explicit_worker"
SINGLE_LANE_CONFIG_SINGLE = "config_single"

VALID_MANDATORY_ANSWERS: frozenset[str] = frozenset({"有", "没有", "不适用"})
PLAN_REVIEW_RESULT_PREFIX = "PLAN_REVIEW_RESULT"

_RESULT_LINE_RE = re.compile(
    r"^PLAN_REVIEW_RESULT\s+"
    r"P0=(?P<p0>\S+)\s+"
    r"P1=(?P<p1>\S+)\s+"
    r"P2=(?P<p2>\S+)\s+"
    r"同类问题=(?P<same_class>\S+)\s+"
    r"根源消灭=(?P<root_cause>\S+)$"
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_repo_root": self.plan_repo_root,
            "plan_rel_path": self.plan_rel_path,
            "plan_part": self.plan_part,
            "submitted_path": self.submitted_path,
            "body_sha256": self.body_sha256,
            "has_marker": self.has_marker,
        }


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


def build_plan_review_binding(
    raw_path: str,
    plan_part: Any,
    *,
    base_repo_root: Path,
) -> PlanReviewBinding:
    """Validate ``plan_part``, canonicalize ``raw_path``, and snapshot the body fingerprint."""
    part = validate_plan_part(plan_part)
    ident = resolve_plan_identity(raw_path, base_repo_root=base_repo_root)
    fp = compute_plan_body_fingerprint(Path(ident.submitted_path))
    return PlanReviewBinding(
        plan_repo_root=ident.plan_repo_root,
        plan_rel_path=ident.plan_rel_path,
        plan_part=part,
        submitted_path=ident.submitted_path,
        body_sha256=fp.sha256,
        has_marker=fp.has_marker,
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


def parse_plan_review_result_line(final_reply_text: str | None) -> ParsedPlanReviewLaneResult:
    """Parse the standalone ``PLAN_REVIEW_RESULT`` line from a lane's untruncated final reply.

    Requires exactly ONE standalone line starting with ``PLAN_REVIEW_RESULT``:
    ``PLAN_REVIEW_RESULT P0=<n> P1=<n> P2=<n> 同类问题=<有|没有|不适用> 根源消灭=<有|没有|不适用>``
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

    reasons: list[str] = []
    if p0 > 0 or p1 > 0:
        reasons.append(f"blocking issues remain (P0={p0}, P1={p1})")
    if same_class == "没有":
        reasons.append("同类问题=没有")
    if root_cause == "没有":
        reasons.append("根源消灭=没有")

    if reasons:
        return ParsedPlanReviewLaneResult(
            valid=True,
            converged=False,
            p0=p0,
            p1=p1,
            p2=p2,
            same_class=same_class,
            root_cause=root_cause,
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


def build_plan_review_prompt_section(submitted_path: str, plan_part: int) -> str:
    """Build the mandatory plan-review target, two questions, and standalone result line instructions."""
    return (
        f"### Plan Review Target & Mandatory Result Format\n"
        f"- **Plan file to review**: `{submitted_path}`\n"
        f"- **Plan part being reviewed**: 第 {plan_part} 部分 (`plan_part={plan_part}`)\n\n"
        f"**两条必答项（独立于 P0/P1 举证要求，无需举证生产触发链）**：\n"
        f"1. **同类问题**：计划有没有交代同类问题在别处会不会出现？（答 `有` / `没有` / `不适用`；答 `没有` 本轮不算收敛）\n"
        f"2. **根源消灭**：计划有没有交代这个问题能不能从根源消灭？（答 `有` / `没有` / `不适用`；答 `没有` 本轮不算收敛）\n"
        f"- 新功能类的计划（不是为了解决某个已有问题）可在对应必答项答 `不适用`。\n\n"
        f"**最终回复中必须独占一行输出以下固定格式结果（位置不限，全文恰有一行）**：\n"
        f"```text\n"
        f"PLAN_REVIEW_RESULT P0=<非负整数> P1=<非负整数> P2=<非负整数> 同类问题=<有|没有|不适用> 根源消灭=<有|没有|不适用>\n"
        f"```\n"
        f"示例：`PLAN_REVIEW_RESULT P0=0 P1=0 P2=1 同类问题=有 根源消灭=不适用`"
    )
