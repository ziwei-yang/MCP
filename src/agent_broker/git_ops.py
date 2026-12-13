"""Git worktree lifecycle, immutable patch artifacts, and crash-recoverable apply (§4.2)."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import time
from typing import Any, Iterator, Sequence
import uuid

from agent_broker.db import BrokerDB, BrokerDBError
from agent_broker.models import ApplyStatus, BLOCKED_TASK_APPLY_STATUSES, ErrorCode, ReviewVerdict
from agent_broker.plan_review import (
    APPLY_CATEGORY_MECHANICAL_BATCH,
    compute_plan_body_edits_for_apply,
    evaluate_plans_for_apply,
    validate_apply_plan_args,
)
from agent_broker.rule_dict import classify_rel_path, load_dictionary_for_apply


@dataclass(frozen=True)
class RepoBaseline:
    repo_root: Path
    target_branch: str
    base_oid: str


@dataclass(frozen=True)
class CapturedArtifact:
    artifact_dir: Path
    patch_path: Path
    patch_sha256: str
    diff_stat: str
    changed_files: tuple[str, ...]
    per_path_manifest: list[dict[str, Any]]


def _git(cwd: Path, *args: str, check: bool = True, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        input=input_bytes,
        capture_output=True,
        check=check,
    )


def _git_text(cwd: Path, *args: str, check: bool = True) -> str:
    r = _git(cwd, *args, check=check)
    return r.stdout.decode("utf-8", errors="replace").strip()


def _file_hash_and_mode(path: Path) -> tuple[str | None, int | None]:
    if not path.exists() and not path.is_symlink():
        return None, None
    st = os.lstat(path)
    mode = stat.S_IMODE(st.st_mode)
    if stat.S_ISLNK(st.st_mode):
        target = os.readlink(path).encode("utf-8")
        return "symlink:" + hashlib.sha256(target).hexdigest(), mode
    if not stat.S_ISREG(st.st_mode):
        return f"special:{stat.S_IFMT(st.st_mode)}", mode
    return hashlib.sha256(path.read_bytes()).hexdigest(), mode


def is_working_tree_clean(repo_root: Path) -> bool:
    out = _git_text(repo_root, "status", "--porcelain", "--untracked-files=normal")
    return out == ""


def inspect_repo_baseline(workdir: Path, *, require_clean: bool) -> RepoBaseline:
    try:
        root_str = _git_text(workdir, "rev-parse", "--show-toplevel")
    except subprocess.CalledProcessError as exc:
        raise BrokerDBError(ErrorCode.PERMISSION_ERROR, f"Not a Git repository: {workdir}") from exc
    repo_root = Path(root_str).resolve()
    try:
        base_oid = _git_text(repo_root, "rev-parse", "--verify", "HEAD")
    except subprocess.CalledProcessError as exc:
        raise BrokerDBError(ErrorCode.PERMISSION_ERROR, f"Repository {repo_root} has no valid HEAD") from exc
    branch = _git_text(repo_root, "rev-parse", "--abbrev-ref", "HEAD")
    if require_clean and not is_working_tree_clean(repo_root):
        raise BrokerDBError(
            ErrorCode.PERMISSION_ERROR,
            f"Main working tree {repo_root} is dirty; commit or clean changes before creating write task",
        )
    return RepoBaseline(repo_root=repo_root, target_branch=branch, base_oid=base_oid)


def create_worktree(repo_root: Path, base_oid: str, worktree_path: Path) -> Path:
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    if worktree_path.exists():
        remove_worktree(repo_root, worktree_path)
    _git(repo_root, "worktree", "add", "--detach", str(worktree_path), base_oid)
    return worktree_path


def remove_worktree(repo_root: Path, worktree_path: Path) -> None:
    try:
        _git(repo_root, "worktree", "remove", "--force", str(worktree_path), check=False)
    finally:
        if worktree_path.exists():
            shutil.rmtree(worktree_path, ignore_errors=True)
        _git(repo_root, "worktree", "prune", check=False)


def _validate_rel_path(worktree: Path, rel_path: str) -> None:
    if os.path.isabs(rel_path) or ".." in Path(rel_path).parts:
        raise BrokerDBError(ErrorCode.PERMISSION_ERROR, f"Illegal path escape: {rel_path}")
    full = worktree / rel_path
    if full.is_symlink():
        target = Path(os.readlink(full))
        resolved = (full.parent / target).resolve()
        wt_resolved = worktree.resolve()
        try:
            resolved.relative_to(wt_resolved)
        except ValueError as exc:
            raise BrokerDBError(
                ErrorCode.PERMISSION_ERROR,
                f"Symlink {rel_path} points outside worktree ({resolved})",
            ) from exc


def capture_immutable_artifact(
    worktree_path: Path,
    base_oid: str,
    artifact_dir: Path,
) -> CapturedArtifact:
    """Verify worktree boundaries (HEAD == base_oid, no escapes/submodules) and capture immutable artifact."""
    head_oid = _git_text(worktree_path, "rev-parse", "HEAD")
    if head_oid != base_oid:
        raise BrokerDBError(
            ErrorCode.PERMISSION_ERROR,
            f"Worker violated redline by committing in worktree (HEAD={head_oid} != base_oid={base_oid})",
        )

    # Check submodule status changes
    diff_raw = _git_text(worktree_path, "diff", "--raw", base_oid)
    for line in diff_raw.splitlines():
        if line.startswith(":160000 ") or " 160000 " in line:
            raise BrokerDBError(ErrorCode.PERMISSION_ERROR, f"Submodule modification forbidden: {line}")

    # Collect tracked diffs + non-ignored untracked files (strictly honoring .gitignore)
    tracked_changed = [
        p for p in _git_text(worktree_path, "diff", "--name-only", base_oid).splitlines() if p
    ]
    untracked = [
        p
        for p in _git_text(worktree_path, "ls-files", "--others", "--exclude-standard").splitlines()
        if p
    ]
    all_paths = sorted(set(tracked_changed) | set(untracked))

    for rp in all_paths:
        _validate_rel_path(worktree_path, rp)

    artifact_dir.mkdir(parents=True, exist_ok=True)
    files_snapshot_dir = artifact_dir / "post_files"
    if files_snapshot_dir.exists():
        shutil.rmtree(files_snapshot_dir)
    files_snapshot_dir.mkdir(parents=True, exist_ok=True)

    # Build full manifest (pre_hash/pre_mode from base_oid, post_hash/post_mode from worktree)
    manifest: list[dict[str, Any]] = []
    for rp in all_paths:
        # Pre-image from git base_oid
        ls_tree = _git_text(worktree_path, "ls-tree", base_oid, "--", rp, check=False)
        if ls_tree:
            tree_mode_str = ls_tree.split()[0]
            pre_mode = int(tree_mode_str, 8) & 0o777
            pre_bytes = _git(worktree_path, "show", f"{base_oid}:{rp}").stdout
            if tree_mode_str == "120000":
                pre_hash = "symlink:" + hashlib.sha256(pre_bytes).hexdigest()
            else:
                pre_hash = hashlib.sha256(pre_bytes).hexdigest()
        else:
            pre_hash, pre_mode = None, None

        full = worktree_path / rp
        post_hash, post_mode = _file_hash_and_mode(full)
        is_symlink = full.is_symlink()
        if post_hash is not None:
            dest = files_snapshot_dir / rp
            dest.parent.mkdir(parents=True, exist_ok=True)
            if is_symlink:
                os.symlink(os.readlink(full), dest)
            else:
                shutil.copy2(full, dest)

        manifest.append(
            {
                "path": rp,
                "pre_hash": pre_hash,
                "pre_mode": pre_mode,
                "post_hash": post_hash,
                "post_mode": post_mode,
                "is_symlink": is_symlink,
            }
        )

    # Generate human-readable unified binary diff (using temporary intent-to-add in worktree index only)
    if untracked:
        _git(worktree_path, "add", "-N", "--", *untracked)
    patch_bytes = _git(worktree_path, "diff", "--binary", base_oid).stdout
    diff_stat = _git_text(worktree_path, "diff", "--stat", base_oid)
    if untracked:
        _git(worktree_path, "reset", "--quiet", "--", *untracked, check=False)

    patch_path = artifact_dir / "patch.diff"
    patch_path.write_bytes(patch_bytes)
    manifest_bytes = json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8")
    (artifact_dir / "manifest.json").write_bytes(manifest_bytes)

    # Immutable digest covers both patch bytes and exact per-path manifest (modes/binaries/deletions)
    h = hashlib.sha256()
    h.update(patch_bytes)
    h.update(b"\n--MANIFEST--\n")
    h.update(manifest_bytes)
    patch_sha256 = h.hexdigest()

    return CapturedArtifact(
        artifact_dir=artifact_dir,
        patch_path=patch_path,
        patch_sha256=patch_sha256,
        diff_stat=diff_stat,
        changed_files=tuple(all_paths),
        per_path_manifest=manifest,
    )


@contextmanager
def repo_lock(state_dir: Path, repo_root: Path) -> Iterator[None]:
    lock_dir = state_dir / "repo_locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(str(repo_root.resolve()).encode("utf-8")).hexdigest()[:16]
    lock_file = lock_dir / f"{key}.lock"
    with open(lock_file, "a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _index_tree_hash(repo_root: Path) -> str:
    return _git_text(repo_root, "write-tree")


def _list_dirty_paths(repo_root: Path) -> set[str]:
    out = _git(repo_root, "status", "--porcelain", "-z", "--untracked-files=normal").stdout.decode(
        "utf-8", errors="replace"
    )
    if not out:
        return set()
    dirty: set[str] = set()
    entries = out.split("\0")
    i = 0
    while i < len(entries):
        item = entries[i]
        if not item:
            i += 1
            continue
        code = item[:2]
        path = item[3:]
        dirty.add(path)
        if "R" in code or "C" in code:
            i += 2
            continue
        i += 1
    return dirty


def _write_manifest_to_working_tree(repo_root: Path, artifact_dir: Path, manifest: list[dict[str, Any]]) -> None:
    """Apply exact post-images (add/modify/delete/binary/symlink/exec-mode) without touching git index."""
    post_root = artifact_dir / "post_files"
    for entry in manifest:
        rp = entry["path"]
        target = repo_root / rp
        if entry["post_hash"] is None:
            if target.exists() or target.is_symlink():
                target.unlink()
        else:
            src = post_root / rp
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                target.unlink()
            if entry.get("is_symlink"):
                os.symlink(os.readlink(src), target)
            else:
                shutil.copy2(src, target)
                if entry["post_mode"] is not None:
                    os.chmod(target, int(entry["post_mode"]))


def _check_image_match(
    repo_root: Path,
    manifest: list[dict[str, Any]],
    *,
    expect_post: bool,
) -> bool:
    for entry in manifest:
        rp = entry["path"]
        h_key = "post_hash" if expect_post else "pre_hash"
        m_key = "post_mode" if expect_post else "pre_mode"
        cur_hash, cur_mode = _file_hash_and_mode(repo_root / rp)
        if cur_hash != entry[h_key]:
            return False
        if cur_hash is not None and entry[m_key] is not None and cur_mode != entry[m_key]:
            return False
    return True


def apply_task(
    db: BrokerDB,
    state_dir: Path,
    task_id: str,
    *,
    expected_patch_sha256: str | None = None,
    require_review_match: bool = True,
    require_plan_review: bool = False,
    shared_rule_dictionary_path: str | Path | None = None,
    plan_paths: Sequence[str] | None = None,
    apply_category: str | None = None,
    crash_after_write_hook: Any | None = None,  # test hook for fault injection
) -> dict[str, Any]:
    """Full 7-step crash-recoverable, review- & plan-gated, repo-locked apply (§4.2)."""
    norm_plan_paths, norm_category = validate_apply_plan_args(plan_paths, apply_category)
    task, latest_turn = db.get_task_and_turn(task_id)
    repo_root = Path(task["repo_root"]).resolve()

    with repo_lock(state_dir, repo_root):
        # Step 1: Repo-wide unresolved applying | conflict_manual check FIRST!
        with db.readonly() as conn:
            unresolved = conn.execute(
                "SELECT * FROM apply_journals WHERE repo_root=? AND status IN ('applying','conflict_manual') "
                "ORDER BY created_at ASC",
                (str(repo_root),),
            ).fetchall()

        own_applying = None
        for row in unresolved:
            if row["status"] == "conflict_manual":
                raise BrokerDBError(
                    ErrorCode.CONFLICT_MANUAL if row["task_id"] == task_id else ErrorCode.REPO_APPLY_RECOVERY_REQUIRED,
                    f"Repository {repo_root} has unresolved conflict_manual journal for task {row['task_id']}; "
                    f"run resolve_conflict first",
                )
            if row["task_id"] != task_id:
                raise BrokerDBError(
                    ErrorCode.REPO_APPLY_RECOVERY_REQUIRED,
                    f"Repository {repo_root} has unresolved applying journal for another task {row['task_id']}",
                )
            own_applying = dict(row)

        # Jump directly to Step 6 recovery if this task has its own unresolved applying journal!
        if own_applying is not None:
            if expected_patch_sha256 and expected_patch_sha256 != own_applying["patch_sha256"]:
                raise BrokerDBError(
                    ErrorCode.PATCH_MISMATCH,
                    f"Recovery expected_patch_sha256 {expected_patch_sha256} != journal {own_applying['patch_sha256']}",
                )
            return _recover_applying_journal(db, own_applying, crash_after_write_hook=crash_after_write_hook)

        # Step 2: Idempotent applied / resolved_applied check (with hash match!)
        task, latest_turn = db.get_task_and_turn(task_id)
        if task["apply_status"] in (ApplyStatus.APPLIED.value, ApplyStatus.RESOLVED_APPLIED.value):
            with db.readonly() as conn:
                j = conn.execute(
                    "SELECT patch_sha256 FROM apply_journals WHERE task_id=? AND status IN ('applied','resolved_applied') "
                    "ORDER BY updated_at DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
            if expected_patch_sha256 and j is not None and expected_patch_sha256 != j["patch_sha256"]:
                raise BrokerDBError(
                    ErrorCode.PATCH_MISMATCH,
                    f"Already applied patch {j['patch_sha256']} != expected {expected_patch_sha256}",
                )
            if task["worktree_path"] and Path(task["worktree_path"]).exists():
                remove_worktree(repo_root, Path(task["worktree_path"]))
            return {"status": task["apply_status"], "idempotent": True, "patch_sha256": j["patch_sha256"] if j else None}

        # Step 3: Normal apply pre-checks on working tree
        cur_branch = _git_text(repo_root, "rev-parse", "--abbrev-ref", "HEAD")
        cur_head = _git_text(repo_root, "rev-parse", "HEAD")
        if cur_branch != task["target_branch"] or cur_head != task["base_oid"]:
            raise BrokerDBError(
                ErrorCode.CONFLICT_MANUAL,
                f"Repo baseline moved: branch {cur_branch} (expected {task['target_branch']}), "
                f"HEAD {cur_head} (expected {task['base_oid']})",
            )
        if not is_working_tree_clean(repo_root):
            raise BrokerDBError(ErrorCode.CONFLICT_MANUAL, f"Target working tree {repo_root} is not clean")

        pre_index_tree = _index_tree_hash(repo_root)
        artifact_dir = Path(latest_turn["artifact_dir"]) if latest_turn["artifact_dir"] else None
        if artifact_dir is None or not (artifact_dir / "manifest.json").is_file():
            raise BrokerDBError(ErrorCode.TASK_FAILED, f"Task {task_id} has no captured immutable patch artifact")
        manifest = json.loads((artifact_dir / "manifest.json").read_text(encoding="utf-8"))
        actual_sha = latest_turn["patch_sha256"]
        target_sha = expected_patch_sha256 or actual_sha

        # Step 4: Atomically re-verify & create apply_journal (status='applying')
        ts = time.time()
        journal_id = f"j-{uuid.uuid4().hex[:10]}"
        plan_rejection_error: BrokerDBError | None = None
        recorded_category: str | None = None
        with db.immediate() as conn:
            trow = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if ApplyStatus(trow["apply_status"]) in BLOCKED_TASK_APPLY_STATUSES:
                raise BrokerDBError(ErrorCode.APPLY_IN_PROGRESS, f"Task apply_status={trow['apply_status']}")
            turn_id = int(trow["latest_turn_id"])
            turn_row = conn.execute(
                "SELECT * FROM turns WHERE task_id=? AND turn_id=?", (task_id, turn_id)
            ).fetchone()
            if turn_row["status"] != "completed":
                raise BrokerDBError(
                    ErrorCode.PERMISSION_ERROR,
                    f"Latest turn {turn_id} is not completed (status={turn_row['status']})",
                )
            if turn_row["patch_sha256"] != target_sha:
                raise BrokerDBError(
                    ErrorCode.PATCH_MISMATCH,
                    f"Latest turn patch_sha256 {turn_row['patch_sha256']} != expected {target_sha}",
                )
            # Re-verify no repo-wide unresolved journal
            other = conn.execute(
                "SELECT task_id, status FROM apply_journals WHERE repo_root=? AND status IN ('applying','conflict_manual')",
                (str(repo_root),),
            ).fetchone()
            if other is not None:
                raise BrokerDBError(ErrorCode.REPO_APPLY_RECOVERY_REQUIRED, "Concurrent apply journal detected")

            # Review gate (§4.2): check full triple (source_task_id, source_turn_id, patch_sha256)
            if require_review_match:
                any_rev = conn.execute(
                    "SELECT 1 FROM reviews WHERE source_task_id=? LIMIT 1", (task_id,)
                ).fetchone()
                if any_rev is not None:
                    pend = conn.execute(
                        "SELECT 1 FROM reviews WHERE source_task_id=? AND source_turn_id=? "
                        "AND patch_sha256=? AND verdict='pending' LIMIT 1",
                        (task_id, turn_id, target_sha),
                    ).fetchone()
                    if pend is not None:
                        raise BrokerDBError(
                            ErrorCode.REVIEW_NOT_APPROVED,
                            f"In-progress pending review exists for ({task_id}, turn {turn_id}, {target_sha[:10]})",
                        )
                    latest_rev = conn.execute(
                        "SELECT verdict, review_seq FROM reviews "
                        "WHERE source_task_id=? AND source_turn_id=? AND patch_sha256=? AND review_seq IS NOT NULL "
                        "ORDER BY review_seq DESC LIMIT 1",
                        (task_id, turn_id, target_sha),
                    ).fetchone()
                    if latest_rev is None or latest_rev["verdict"] != ReviewVerdict.APPROVED.value:
                        raise BrokerDBError(
                            ErrorCode.REVIEW_NOT_APPROVED,
                            f"No latest approved review for ({task_id}, turn {turn_id}, {target_sha[:10]})",
                        )

            validated_plans: list[dict[str, Any]] | None = None
            if require_plan_review and manifest:
                rule_dict, _dict_src, dict_err = load_dictionary_for_apply(
                    repo_root, shared_rule_dictionary_path
                )
                if rule_dict is None:
                    reason = (
                        f"Cannot classify modified files for apply plan check: {dict_err}. "
                        "Configure a shared rule dictionary via `agent-broker plan-gate enable --shared-dict <path>` "
                        "or add a repo rule dictionary (or disable via `agent-broker plan-gate disable`)."
                    )
                    conn.execute(
                        "INSERT INTO plan_apply_rejections("
                        "task_id, turn_id, repo_root, patch_sha256, reason_code, reason, "
                        "plans_json, code_files_json, created_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            task_id,
                            turn_id,
                            str(repo_root),
                            target_sha,
                            "dictionary_unavailable",
                            reason,
                            json.dumps([], ensure_ascii=False),
                            json.dumps([str(e.get("path") or "") for e in manifest], ensure_ascii=False),
                            ts,
                        ),
                    )
                    plan_rejection_error = BrokerDBError(ErrorCode.PLAN_REVIEW_REQUIRED, reason)
                else:
                    code_files = [
                        str(e["path"]) for e in manifest if classify_rel_path(rule_dict, str(e.get("path") or ""))
                    ]
                    if code_files:
                        if norm_category == APPLY_CATEGORY_MECHANICAL_BATCH:
                            recorded_category = APPLY_CATEGORY_MECHANICAL_BATCH
                        else:
                            vplans, rejection = evaluate_plans_for_apply(
                                conn,
                                repo_root=repo_root,
                                plan_paths=norm_plan_paths,
                                code_files=code_files,
                            )
                            if rejection is not None:
                                rcode, rmsg, involved = rejection
                                conn.execute(
                                    "INSERT INTO plan_apply_rejections("
                                    "task_id, turn_id, repo_root, patch_sha256, reason_code, reason, "
                                    "plans_json, code_files_json, created_at"
                                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                    (
                                        task_id,
                                        turn_id,
                                        str(repo_root),
                                        target_sha,
                                        rcode,
                                        rmsg,
                                        json.dumps(involved, ensure_ascii=False),
                                        json.dumps(code_files, ensure_ascii=False),
                                        ts,
                                    ),
                                )
                                plan_rejection_error = BrokerDBError(ErrorCode.PLAN_REVIEW_REQUIRED, rmsg)
                            else:
                                validated_plans = vplans
            elif norm_category == APPLY_CATEGORY_MECHANICAL_BATCH:
                recorded_category = APPLY_CATEGORY_MECHANICAL_BATCH

            if plan_rejection_error is None:
                plan_body_edits = compute_plan_body_edits_for_apply(
                    conn,
                    repo_root=repo_root,
                    artifact_dir=artifact_dir,
                    manifest=manifest,
                )
                conn.execute(
                    "INSERT INTO apply_journals("
                    "journal_id, task_id, turn_id, repo_root, target_branch, base_oid, pre_index_tree, "
                    "patch_sha256, per_path_hashes_json, status, created_at, updated_at, "
                    "apply_category, plan_paths_json, plan_body_edits_json"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'applying', ?, ?, ?, ?, ?)",
                    (
                        journal_id,
                        task_id,
                        turn_id,
                        str(repo_root),
                        trow["target_branch"],
                        trow["base_oid"],
                        pre_index_tree,
                        target_sha,
                        json.dumps(manifest),
                        ts,
                        ts,
                        recorded_category,
                        json.dumps(validated_plans, ensure_ascii=False) if validated_plans else None,
                        json.dumps(plan_body_edits, ensure_ascii=False) if plan_body_edits else None,
                    ),
                )
                conn.execute(
                    "UPDATE tasks SET apply_status='applying', updated_at=? WHERE task_id=?",
                    (ts, task_id),
                )

        if plan_rejection_error is not None:
            raise plan_rejection_error

        # Step 5: Write to main working tree & atomically commit applied
        _write_manifest_to_working_tree(repo_root, artifact_dir, manifest)
        if crash_after_write_hook is not None:
            crash_after_write_hook()

        ts2 = time.time()
        with db.immediate() as conn:
            conn.execute(
                "UPDATE apply_journals SET status='applied', updated_at=? WHERE journal_id=?",
                (ts2, journal_id),
            )
            conn.execute(
                "UPDATE tasks SET apply_status='applied', updated_at=? WHERE task_id=?",
                (ts2, task_id),
            )

        # Independent retryable post-step: clean worktree
        if task["worktree_path"] and Path(task["worktree_path"]).exists():
            remove_worktree(repo_root, Path(task["worktree_path"]))

        return {"status": "applied", "idempotent": False, "patch_sha256": target_sha, "journal_id": journal_id}


def _recover_applying_journal(
    db: BrokerDB,
    journal: dict[str, Any],
    *,
    crash_after_write_hook: Any | None = None,
) -> dict[str, Any]:
    """Step 6: Full pre/post image recovery for an interrupted `applying` journal."""
    repo_root = Path(journal["repo_root"])
    task_id = journal["task_id"]
    turn_id = int(journal["turn_id"])
    manifest: list[dict[str, Any]] = json.loads(journal["per_path_hashes_json"])
    manifest_paths = {e["path"] for e in manifest}

    cur_branch = _git_text(repo_root, "rev-parse", "--abbrev-ref", "HEAD")
    cur_head = _git_text(repo_root, "rev-parse", "HEAD")
    cur_index = _index_tree_hash(repo_root)
    dirty_paths = _list_dirty_paths(repo_root)
    extra_dirty = dirty_paths - manifest_paths

    baseline_ok = (
        cur_branch == journal["target_branch"]
        and cur_head == journal["base_oid"]
        and cur_index == journal["pre_index_tree"]
        and len(extra_dirty) == 0
    )

    ts = time.time()
    if baseline_ok and _check_image_match(repo_root, manifest, expect_post=True):
        # Full post-image match -> crash happened AFTER git write, BEFORE sqlite commit -> commit applied!
        with db.immediate() as conn:
            conn.execute(
                "UPDATE apply_journals SET status='applied', updated_at=? WHERE journal_id=?",
                (ts, journal["journal_id"]),
            )
            conn.execute(
                "UPDATE tasks SET apply_status='applied', updated_at=? WHERE task_id=?",
                (ts, task_id),
            )
        task, _ = db.get_task_and_turn(task_id, turn_id)
        if task["worktree_path"] and Path(task["worktree_path"]).exists():
            remove_worktree(repo_root, Path(task["worktree_path"]))
        return {
            "status": "applied",
            "recovered": "post_image_reconciled",
            "patch_sha256": journal["patch_sha256"],
        }

    if baseline_ok and _check_image_match(repo_root, manifest, expect_post=False):
        # Full pre-image match -> crash happened BEFORE git write -> safe replay!
        task, turn = db.get_task_and_turn(task_id, turn_id)
        artifact_dir = Path(turn["artifact_dir"])
        _write_manifest_to_working_tree(repo_root, artifact_dir, manifest)
        if crash_after_write_hook is not None:
            crash_after_write_hook()
        ts2 = time.time()
        with db.immediate() as conn:
            conn.execute(
                "UPDATE apply_journals SET status='applied', updated_at=? WHERE journal_id=?",
                (ts2, journal["journal_id"]),
            )
            conn.execute(
                "UPDATE tasks SET apply_status='applied', updated_at=? WHERE task_id=?",
                (ts2, task_id),
            )
        if task["worktree_path"] and Path(task["worktree_path"]).exists():
            remove_worktree(repo_root, Path(task["worktree_path"]))
        return {
            "status": "applied",
            "recovered": "pre_image_replayed",
            "patch_sha256": journal["patch_sha256"],
        }

    # Mixed / partial / moved HEAD / external dirty -> conflict_manual (preserve everything!)
    with db.immediate() as conn:
        conn.execute(
            "UPDATE apply_journals SET status='conflict_manual', updated_at=? WHERE journal_id=?",
            (ts, journal["journal_id"]),
        )
        conn.execute(
            "UPDATE tasks SET apply_status='conflict_manual', updated_at=? WHERE task_id=?",
            (ts, task_id),
        )
    raise BrokerDBError(
        ErrorCode.CONFLICT_MANUAL,
        f"Apply recovery detected mixed/diverged workspace for task {task_id}; marked conflict_manual and preserved artifacts",
    )


def resolve_conflict(
    db: BrokerDB,
    state_dir: Path,
    task_id: str,
    resolution: str,
    *,
    note: str = "",
) -> dict[str, Any]:
    """Step 7: Manual conflict unlock (`resolution='applied' | 'aborted'`)."""
    if resolution not in ("applied", "aborted"):
        raise BrokerDBError(ErrorCode.PERMISSION_ERROR, f"Invalid resolution {resolution!r}")
    task, _ = db.get_task_and_turn(task_id)
    repo_root = Path(task["repo_root"]).resolve()

    with repo_lock(state_dir, repo_root):
        if resolution == "aborted" and not is_working_tree_clean(repo_root):
            raise BrokerDBError(
                ErrorCode.CONFLICT_MANUAL,
                f"Cannot resolve_conflict(aborted): working tree {repo_root} is not clean yet",
            )
        cur_head = _git_text(repo_root, "rev-parse", "HEAD")
        final_status = (
            ApplyStatus.RESOLVED_APPLIED.value if resolution == "applied" else ApplyStatus.RESOLVED_ABORTED.value
        )
        ts = time.time()
        audit_note = json.dumps({"head": cur_head, "note": note, "resolved_at": ts}, ensure_ascii=False)
        with db.immediate() as conn:
            j = conn.execute(
                "SELECT journal_id FROM apply_journals WHERE task_id=? AND status='conflict_manual' "
                "ORDER BY updated_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if j is None:
                raise BrokerDBError(ErrorCode.PERMISSION_ERROR, f"Task {task_id} is not in conflict_manual")
            conn.execute(
                "UPDATE apply_journals SET status=?, resolution_note=?, updated_at=? WHERE journal_id=?",
                (final_status, audit_note, ts, j["journal_id"]),
            )
            conn.execute(
                "UPDATE tasks SET apply_status=?, updated_at=? WHERE task_id=?",
                (final_status, ts, task_id),
            )
        if task["worktree_path"] and Path(task["worktree_path"]).exists():
            remove_worktree(repo_root, Path(task["worktree_path"]))
        return {"status": final_status, "head": cur_head}


def discard_task(db: BrokerDB, state_dir: Path, task_id: str) -> dict[str, Any]:
    """Discard an unapplied, non-active task and clean up its worktree."""
    task, _ = db.get_task_and_turn(task_id)
    repo_root = Path(task["repo_root"]).resolve()
    ts = time.time()
    with db.immediate() as conn:
        trow = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if ApplyStatus(trow["apply_status"]) in BLOCKED_TASK_APPLY_STATUSES:
            raise BrokerDBError(
                ErrorCode.PERMISSION_ERROR,
                f"Cannot discard task {task_id} in apply_status={trow['apply_status']}",
            )
        act = conn.execute(
            "SELECT attempt_id FROM attempts WHERE task_id=? AND status IN ('starting','running','cancelling')",
            (task_id,),
        ).fetchone()
        if act is not None:
            raise BrokerDBError(ErrorCode.PERMISSION_ERROR, f"Cannot discard task {task_id} with active attempt")
        conn.execute(
            "UPDATE tasks SET apply_status='discarded', updated_at=? WHERE task_id=?",
            (ts, task_id),
        )
    if task["worktree_path"] and Path(task["worktree_path"]).exists():
        remove_worktree(repo_root, Path(task["worktree_path"]))
    return {"status": "discarded", "task_id": task_id}
