"""Comprehensive tests for repo-agnostic principles discovery, hooks, concurrency, and broker wiring."""

from __future__ import annotations

import fcntl
import json
import multiprocessing
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

import pytest

from agent_broker.adapters.agy import AgyAdapter
from agent_broker.models import AccountConfig, AuthIsolationConfig, DriverConfig, RoleMode, WorkerConfig
from agent_broker.principle_hook import handle_hook, update_counter
from agent_broker.principles import (
    MAX_CARD_BYTES,
    discover_entry_files,
    extract_explicit_md_refs,
    extract_principle_snippet,
    render_principle_card,
    resolve_workspace_roots,
)
from agent_broker.rules import build_rules_preamble, discover_repo_rules


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _init_git_repo(repo_dir: Path, files: dict[str, str]) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init")
    _git(repo_dir, "config", "user.name", "Tester")
    _git(repo_dir, "config", "user.email", "tester@example.com")
    for rel, content in files.items():
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "initial")


def test_in_tree_tldr_and_principle_card_marker(tmp_path: Path) -> None:
    repo = tmp_path / "alpha_repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "AGENTS.md").write_text(
        "# Rules\nRead `docs/core.md` and [Arch](docs/custom.md).\n"
        "```md\nIgnore `docs/fenced.md`\n```\n"
        "Also ignore https://example.com/foo.md and `docs/*.md`.\n",
        encoding="utf-8",
    )
    (repo / "docs").mkdir()
    (repo / "docs" / "core.md").write_text(
        "# Core\n\n## TL;DR\n- Rule Alpha: pure functions only\n- Rule Beta: no hidden cache\n\n## Details\nLong text\n",
        encoding="utf-8",
    )
    (repo / "docs" / "custom.md").write_text(
        "# Custom\n<!-- principle-card:start -->\n- Custom Marker Rule\n<!-- principle-card:end -->\n",
        encoding="utf-8",
    )
    (repo / "docs" / "fenced.md").write_text("## TL;DR\nMUST NOT APPEAR\n", encoding="utf-8")

    refs = extract_explicit_md_refs((repo / "AGENTS.md").read_text(encoding="utf-8"))
    assert refs == ["docs/core.md", "docs/custom.md"]

    card = render_principle_card(repo)
    assert card is not None
    assert "Rule Alpha: pure functions only" in card
    assert "Custom Marker Rule" in card
    assert "MUST NOT APPEAR" not in card
    assert len(card.encode("utf-8")) <= MAX_CARD_BYTES


def test_linked_worktree_sibling_precedence_and_colliding_store_sibling(tmp_path: Path) -> None:
    # Real origin repo + sibling principles repo
    projects = tmp_path / "proj"
    sibling = projects / "shared_principles"
    sibling.mkdir(parents=True)
    (sibling / "guide.md").write_text(
        "# Guide\n\n## TL;DR\n- ORIGIN_SIBLING_PRINCIPLE\n",
        encoding="utf-8",
    )

    origin = projects / "svc_repo"
    _init_git_repo(
        origin,
        {
            "AGENTS.md": "# Service\nFollow `../shared_principles/guide.md` and `doc/local.md`.\n",
            "doc/local.md": "# Local\n\n## TL;DR\n- LOCAL_ORIGIN_V1\n",
            "rules/01_rule.md": "# Rule 01\nContent\n",
        },
    )

    # Create a detached broker worktree in an unrelated store that ALSO has a colliding sibling!
    wt_store = tmp_path / "broker_worktrees"
    colliding_sibling = wt_store / "shared_principles"
    colliding_sibling.mkdir(parents=True)
    (colliding_sibling / "guide.md").write_text(
        "# Colliding\n\n## TL;DR\n- WRONG_COLLIDING_SIBLING\n",
        encoding="utf-8",
    )
    wt1 = wt_store / "t-111"
    _git(origin, "worktree", "add", "--detach", str(wt1), "HEAD")

    # Modify in-tree file in wt1 -> in-tree edits MUST win over origin!
    (wt1 / "doc" / "local.md").write_text("# Local\n\n## TL;DR\n- LOCAL_WT1_EDITED\n", encoding="utf-8")

    # Case A: normal detached worktree with origin passed as repo_root
    card_a = render_principle_card(wt1, repo_root=origin)
    assert card_a is not None
    assert "ORIGIN_SIBLING_PRINCIPLE" in card_a
    assert "WRONG_COLLIDING_SIBLING" not in card_a
    assert "LOCAL_WT1_EDITED" in card_a
    assert "LOCAL_ORIGIN_V1" not in card_a

    # Case B: task opened FROM existing linked worktree wt1 (git rev-parse --show-toplevel == wt1!)
    wt2 = wt_store / "t-222"
    _git(wt1, "worktree", "add", "--detach", str(wt2), "HEAD")
    ws_root, orig_root = resolve_workspace_roots(wt2, repo_root=wt1)
    assert ws_root == wt2.resolve()
    assert orig_root == origin.resolve()

    card_b = render_principle_card(wt2, repo_root=wt1)
    assert card_b is not None
    assert "ORIGIN_SIBLING_PRINCIPLE" in card_b
    assert "WRONG_COLLIDING_SIBLING" not in card_b

    # Case C: rules.py stops at wt2 root (never walks above wt_store) and inlines sibling TL;DR
    (wt_store / "AGENTS.md").write_text("UNRELATED_PARENT_STORE_AGENTS\n", encoding="utf-8")
    discovered = discover_repo_rules(wt2, wt1)
    pre = build_rules_preamble(discovered, driver="codex")
    assert "UNRELATED_PARENT_STORE_AGENTS" not in pre
    assert "### Project Principles (TL;DR)" in pre
    assert "ORIGIN_SIBLING_PRINCIPLE" in pre
    assert "WRONG_COLLIDING_SIBLING" not in pre
    assert "01_rule.md" in pre


def test_bare_and_separate_git_dir_resolution(tmp_path: Path) -> None:
    # 1. Bare repo linked worktree -> origin_root is None, sibling lookup safely skipped
    bare = tmp_path / "bare_repo.git"
    bare.mkdir()
    _git(bare, "init", "--bare")
    # Create a commit via a temporary clone and push to bare
    seed = tmp_path / "seed"
    _init_git_repo(seed, {"AGENTS.md": "Read `../sib/p.md`\n"})
    _git(seed, "remote", "add", "origin", str(bare))
    _git(seed, "push", "origin", "HEAD:refs/heads/main")
    wt_bare = tmp_path / "wt_from_bare"
    _git(bare, "worktree", "add", str(wt_bare), "main")
    _, orig_bare = resolve_workspace_roots(wt_bare)
    assert orig_bare is None

    # 2. Separate git dir with core.worktree -> resolves to main checkout
    meta = tmp_path / "meta_store" / "repo.git"
    meta.parent.mkdir(parents=True)
    main_chk = tmp_path / "workspaces" / "main_chk"
    sib = tmp_path / "workspaces" / "sib"
    sib.mkdir(parents=True)
    (sib / "p.md").write_text("## TL;DR\n- SEPARATE_GIT_SIBLING\n", encoding="utf-8")
    subprocess.run(
        ["git", "init", "--separate-git-dir", str(meta), str(main_chk)],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    _git(main_chk, "config", "user.name", "T")
    _git(main_chk, "config", "user.email", "t@t")
    (main_chk / "AGENTS.md").write_text("See `../sib/p.md`\n", encoding="utf-8")
    _git(main_chk, "add", ".")
    _git(main_chk, "commit", "-m", "init")
    wt_sep = tmp_path / "wt_sep"
    _git(main_chk, "worktree", "add", "--detach", str(wt_sep), "HEAD")

    # 2a. With explicit repo_root=main_chk (even without core.worktree!)
    _, orig_sep_explicit = resolve_workspace_roots(wt_sep, repo_root=main_chk)
    assert orig_sep_explicit == main_chk.resolve()
    card_sep = render_principle_card(wt_sep, repo_root=main_chk)
    assert card_sep is not None and "SEPARATE_GIT_SIBLING" in card_sep

    # 2b. With core.worktree configured (no explicit repo_root needed)
    _git(main_chk, "config", "core.worktree", str(main_chk))
    _, orig_sep_cfg = resolve_workspace_roots(wt_sep)
    assert orig_sep_cfg == main_chk.resolve()


def test_claude_md_only_fallback_and_no_entry_noop(tmp_path: Path) -> None:
    # Ancestor above .git has AGENTS.md -> MUST NOT leak into child git repo
    (tmp_path / "AGENTS.md").write_text("ANCESTOR_LEAK\n", encoding="utf-8")

    # Repo with CLAUDE.md only, no TL;DR
    repo_c = tmp_path / "ios_app"
    (repo_c / ".git").mkdir(parents=True)
    (repo_c / "CLAUDE.md").write_text(
        "# App Manual\n\n## Mission\nStay in background.\n\n## Hard Rules\n1. Never jump foreground.\n",
        encoding="utf-8",
    )
    card = render_principle_card(repo_c)
    assert card is not None
    assert "# App Manual" in card
    assert "## Mission" in card
    assert "## Hard Rules" in card
    assert "ANCESTOR_LEAK" not in card

    # Repo with no AGENTS.md / CLAUDE.md -> strict no-op
    repo_empty = tmp_path / "plain_repo"
    (repo_empty / ".git").mkdir(parents=True)
    (repo_empty / "README.md").write_text("# Plain\n", encoding="utf-8")
    assert render_principle_card(repo_empty) is None


def test_nested_fair_budget_long_paths_multibyte_and_oversized_skip(tmp_path: Path) -> None:
    repo = tmp_path / "very_long_repository_directory_name_for_testing_source_label_folding"
    sub = repo / "deeply" / "nested" / "subpackage_with_very_long_name_segment"
    sub.mkdir(parents=True)
    (repo / ".git").mkdir()

    # Root has concise Chinese TL;DR + oversized file ref (> 256 KiB, should be skipped)
    (repo / "AGENTS.md").write_text(
        "Read `root_principles.md` and `huge.md`.\n",
        encoding="utf-8",
    )
    (repo / "root_principles.md").write_text(
        "## TL;DR\n- 根原则核心：绝对不能被子目录挤掉的顶层规则。\n",
        encoding="utf-8",
    )
    (repo / "huge.md").write_text("## TL;DR\n" + ("H" * 300_000), encoding="utf-8")

    # Child has a huge > 2500B multibyte TL;DR and multiple long-path refs
    child_refs = []
    for i in range(6):
        fname = f"very_long_subdir_document_name_number_{i}_principles.md"
        child_refs.append(f"`{fname}`")
        (sub / fname).write_text(
            f"## TL;DR\n- 子目录规则{i}：" + ("中文长段内容测试预算公平分配" * 20) + "\n",
            encoding="utf-8",
        )
    (sub / "AGENTS.md").write_text("See " + ", ".join(child_refs) + "\n", encoding="utf-8")

    card = render_principle_card(sub, max_bytes=1800)
    assert card is not None
    raw_bytes = card.encode("utf-8")
    assert len(raw_bytes) <= 1800
    # Root principle MUST survive despite verbose child docs and many long paths!
    assert "根原则核心" in card
    assert "子目录规则0" in card
    assert "HHHHHH" not in card
    assert "Sources:" in card
    # Must be valid UTF-8 with no replacement/broken chars
    assert raw_bytes.decode("utf-8") == card


def test_rules_dedup_only_actually_inlined_entries(tmp_path: Path) -> None:
    # 1. Small AGENTS.md with its own ## TL;DR -> NOT duplicated in Project Principles (TL;DR)
    small_repo = tmp_path / "small"
    (small_repo / ".git").mkdir(parents=True)
    (small_repo / "AGENTS.md").write_text(
        "# Small\n\n## TL;DR\n- SMALL_SELF_TLDR\n",
        encoding="utf-8",
    )
    r_small = discover_repo_rules(small_repo, small_repo)
    assert not any(r.kind == "principle_tldr" for r in r_small)
    pre_small = build_rules_preamble(r_small, driver="agy")
    assert pre_small.count("SMALL_SELF_TLDR") == 1

    # 2. Oversized (> 12288B) AGENTS.md with its own ## TL;DR -> IS extracted into Project Principles (TL;DR)!
    big_repo = tmp_path / "big"
    (big_repo / ".git").mkdir(parents=True)
    (big_repo / "AGENTS.md").write_text(
        "# Big\n\n## TL;DR\n- BIG_SELF_TLDR_MUST_SURVIVE\n\n## Body\n" + ("B" * 14000) + "\n",
        encoding="utf-8",
    )
    r_big = discover_repo_rules(big_repo, big_repo)
    assert any(r.kind == "principle_tldr" for r in r_big)
    pre_big = build_rules_preamble(r_big, driver="claude")
    assert "Large Repository Instructions" in pre_big
    assert "### Project Principles (TL;DR)" in pre_big
    assert "BIG_SELF_TLDR_MUST_SURVIVE" in pre_big


def test_hook_all_four_modes_cadence_compact_reset_and_disable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "demo_repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "AGENTS.md").write_text("See `p.md`\n", encoding="utf-8")
    (repo / "p.md").write_text("## TL;DR\n- SENTINEL_PRINCIPLE_XYZ\n", encoding="utf-8")
    cache = str(tmp_path / "cache")

    monkeypatch.delenv("PRINCIPLE_REMINDER_INTERVAL", raising=False)

    # 1. AGY main chat: 1..7 silent, 8 triggers
    agy_in = json.dumps({"conversationId": "conv-1", "cwd": str(repo)})
    for step in range(1, 8):
        assert json.loads(handle_hook("agy", agy_in, cache_dir=cache)) == {}
    out8 = json.loads(handle_hook("agy", agy_in, cache_dir=cache))
    assert "SENTINEL_PRINCIPLE_XYZ" in out8["injectSteps"][0]["systemMessage"]["systemMessage"]

    # 2. AGY worker: 1..11 silent, 12 triggers
    w_in = json.dumps({"conversationId": "conv-w", "workspacePaths": [str(repo)]})
    for step in range(1, 12):
        assert json.loads(handle_hook("agy-worker", w_in, cache_dir=cache)) == {}
    out12 = json.loads(handle_hook("agy-worker", w_in, cache_dir=cache))
    assert "SENTINEL_PRINCIPLE_XYZ" in out12["injectSteps"][0]["systemMessage"]["systemMessage"]

    # 3. Claude PostToolUse (1..7 silent, 8 triggers) + compact resets cadence
    cl_in = json.dumps({"session_id": "s-1", "cwd": str(repo), "tool_name": "Read"})
    for _ in range(5):
        assert handle_hook("claude-post-tool", cl_in, cache_dir=cache) == ""
    # Compact fires immediately and resets counter from 5 -> 0
    cmp_in = json.dumps({"session_id": "s-1", "cwd": str(repo), "source": "compact"})
    cmp_out = json.loads(handle_hook("claude-compact", cmp_in, cache_dir=cache))
    assert cmp_out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "SENTINEL_PRINCIPLE_XYZ" in cmp_out["hookSpecificOutput"]["additionalContext"]
    # After reset, 7 more tool calls are silent, 8th triggers
    for _ in range(7):
        assert handle_hook("claude-post-tool", cl_in, cache_dir=cache) == ""
    pt8 = json.loads(handle_hook("claude-post-tool", cl_in, cache_dir=cache))
    assert pt8["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "SENTINEL_PRINCIPLE_XYZ" in pt8["hookSpecificOutput"]["additionalContext"]

    # 4. INTERVAL=0 disables all
    monkeypatch.setenv("PRINCIPLE_REMINDER_INTERVAL", "0")
    assert json.loads(handle_hook("agy", agy_in, cache_dir=cache)) == {}
    assert handle_hook("claude-post-tool", cl_in, cache_dir=cache) == ""
    assert handle_hook("claude-compact", cmp_in, cache_dir=cache) == ""

    # 5. Fail-open on bad JSON and no-entry dir
    monkeypatch.setenv("PRINCIPLE_REMINDER_INTERVAL", "1")
    assert json.loads(handle_hook("agy", "{not-json", cache_dir=cache)) == {}
    assert handle_hook("claude-post-tool", "{not-json", cache_dir=cache) == ""
    empty = tmp_path / "empty_dir"
    empty.mkdir()
    assert json.loads(handle_hook("agy", json.dumps({"conversationId": "c2", "cwd": str(empty)}), cache_dir=cache)) == {}


def _worker_inc(cache_dir: str, key: str, count: int, now: int) -> None:
    for _ in range(count):
        update_counter(cache_dir, key, reset=False, now=now)


def test_concurrent_counter_and_gc_with_waiting_writer_and_corrupt_self_heal(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    now = 1_750_000_000
    old_ts = now - 8 * 86400

    # Seed state with an expired session and an old last_gc_at so next write triggers in-memory GC
    (cache / "state.json").write_text(
        json.dumps(
            {
                "last_gc_at": now - 2 * 86400,
                "sessions": {
                    "stale_old": {"count": 99, "updated_at": old_ts},
                    "active_k": {"count": 1, "updated_at": now - 10},
                },
            }
        ),
        encoding="utf-8",
    )

    # Create permanent lock, hold it while spawning a waiting writer, verify inode never changes
    lock_path = cache / ".lock"
    with open(lock_path, "a+", encoding="utf-8") as lf:
        inode_before = os.fstat(lf.fileno()).st_ino
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        p_waiter = multiprocessing.Process(target=_worker_inc, args=(str(cache), "active_k", 5, now))
        p_waiter.start()
        time.sleep(0.08)  # let waiter open .lock and block on flock
        # Spawn 3 more concurrent writers too
        others = [
            multiprocessing.Process(target=_worker_inc, args=(str(cache), "active_k", 5, now))
            for _ in range(3)
        ]
        for p in others:
            p.start()
        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    p_waiter.join(timeout=10)
    assert p_waiter.exitcode == 0
    for p in others:
        p.join(timeout=10)
        assert p.exitcode == 0

    inode_after = os.stat(lock_path).st_ino
    assert inode_after == inode_before

    final_state = json.loads((cache / "state.json").read_text(encoding="utf-8"))
    assert "stale_old" not in final_state["sessions"]
    assert final_state["sessions"]["active_k"]["count"] == 1 + 4 * 5

    # Corrupt state.json -> must self-heal under lock and resume counting cleanly
    (cache / "state.json").write_text("{corrupt truncated json", encoding="utf-8")
    c1 = update_counter(str(cache), "heal_k", reset=False, now=now)
    c2 = update_counter(str(cache), "heal_k", reset=False, now=now)
    assert (c1, c2) == (1, 2)
    healed = json.loads((cache / "state.json").read_text(encoding="utf-8"))
    assert healed["sessions"]["heal_k"]["count"] == 2


def test_agy_adapter_wires_worker_hook_and_forwards_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "agy_home"
    tok_dir = fake_home / ".gemini" / "antigravity-cli"
    tok_dir.mkdir(parents=True)
    (tok_dir / "antigravity-oauth-token").write_text('{"token":"x"}', encoding="utf-8")

    drv = DriverConfig(driver_id="agy", binary="/usr/bin/true")
    acct = AccountConfig(
        account_id="agy_acc01",
        driver="agy",
        auth_isolation=AuthIsolationConfig(mode="isolated", env={"HOME": str(fake_home)}),
    )
    wrk = WorkerConfig(
        worker_id="neo_acc01",
        account="agy_acc01",
        model="gemini-4-neon-high",
        quota_bucket="gemini",
    )

    repo = tmp_path / "orig_repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "AGENTS.md").write_text("See `p.md`\n", encoding="utf-8")
    (repo / "p.md").write_text("## TL;DR\n- WORKER_HOOK_OK\n", encoding="utf-8")

    pin_dir = tmp_path / "pin"
    monkeypatch.setenv("PRINCIPLE_REMINDER_INTERVAL", "0")

    plan = AgyAdapter().prepare_pinned_execution(
        drv, acct, wrk, RoleMode.WRITE, repo, "do work", "a-1", pin_dir, repo_root=repo
    )
    assert plan.env.get("PRINCIPLE_REMINDER_INTERVAL") == "0"

    hooks_json = json.loads((pin_dir / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
    assert "broker-no-nest" in hooks_json
    assert "broker-principle-reminder" in hooks_json
    cmd_str = hooks_json["broker-principle-reminder"]["PreInvocation"][0]["command"]
    argv = shlex.split(cmd_str)
    # Must invoke via Mach-O interpreter binary (sys.executable), never direct shebang exec
    assert argv[0] == sys.executable
    assert argv[1].endswith("principle_hook.py")
    assert argv[2] == "agy-worker"
    assert "--cache-dir" in argv and "--repo-root" in argv

    # Execute generated command with LaunchPlan.env (INTERVAL=0 -> silent)
    res0 = subprocess.run(
        argv,
        input=json.dumps({"conversationId": "w1", "cwd": str(repo)}),
        text=True,
        capture_output=True,
        env=plan.env,
        check=True,
    )
    assert json.loads(res0.stdout) == {}

    # Execute generated command with INTERVAL=1 -> injects card into worker cache
    env1 = dict(plan.env)
    env1["PRINCIPLE_REMINDER_INTERVAL"] = "1"
    res1 = subprocess.run(
        argv,
        input=json.dumps({"conversationId": "w1", "cwd": str(repo)}),
        text=True,
        capture_output=True,
        env=env1,
        check=True,
    )
    out1 = json.loads(res1.stdout)
    assert "WORKER_HOOK_OK" in out1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert (pin_dir / ".cache" / "principle-reminder" / "state.json").is_file()


def test_hook_full_path_latency_and_repo_agnostic_source(tmp_path: Path) -> None:
    # 1. Verify zero hardcoded specific repository names in principles.py / principle_hook.py
    pkg_dir = Path(__file__).resolve().parent.parent / "src" / "agent_broker"
    for fname in ("principles.py", "principle_hook.py"):
        src = (pkg_dir / fname).read_text(encoding="utf-8")
        for forbidden in ("hft_zwy", "websocket_pb", "01_shared_headers", "05_design_principles"):
            assert forbidden not in src

    # 2. Measure warm full quiet & inject subprocess paths
    repo = tmp_path / "bench_repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "AGENTS.md").write_text("Read `p.md`\n", encoding="utf-8")
    (repo / "p.md").write_text("## TL;DR\n- BENCH_RULE_1\n", encoding="utf-8")
    cache = str(tmp_path / "bench_cache")
    script = str(pkg_dir / "principle_hook.py")
    payload = json.dumps({"conversationId": "bench-1", "cwd": str(repo)})

    env_quiet = dict(os.environ, PRINCIPLE_REMINDER_INTERVAL="100")
    env_inject = dict(os.environ, PRINCIPLE_REMINDER_INTERVAL="1")

    # Warmup 1 run
    subprocess.run([sys.executable, script, "agy", "--cache-dir", cache], input=payload, text=True, capture_output=True, env=env_quiet, check=True)

    quiet_ms: list[float] = []
    for _ in range(9):
        t0 = time.perf_counter()
        res = subprocess.run([sys.executable, script, "agy", "--cache-dir", cache], input=payload, text=True, capture_output=True, env=env_quiet, check=True)
        quiet_ms.append((time.perf_counter() - t0) * 1000)
        assert json.loads(res.stdout) == {}

    inject_ms: list[float] = []
    for _ in range(9):
        t0 = time.perf_counter()
        res = subprocess.run([sys.executable, script, "agy", "--cache-dir", cache], input=payload, text=True, capture_output=True, env=env_inject, check=True)
        inject_ms.append((time.perf_counter() - t0) * 1000)
        assert "BENCH_RULE_1" in json.loads(res.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]

    quiet_sorted = sorted(quiet_ms)
    inject_sorted = sorted(inject_ms)
    assert quiet_sorted[4] < 100.0, f"quiet median {quiet_sorted[4]:.1f}ms >= 100ms ({quiet_sorted})"
    assert quiet_sorted[7] < 150.0, f"quiet p90 {quiet_sorted[7]:.1f}ms >= 150ms ({quiet_sorted})"
    assert inject_sorted[4] < 150.0, f"inject median {inject_sorted[4]:.1f}ms >= 150ms ({inject_sorted})"
    assert inject_sorted[7] < 250.0, f"inject p90 {inject_sorted[7]:.1f}ms >= 250ms ({inject_sorted})"
