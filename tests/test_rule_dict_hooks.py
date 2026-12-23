"""Hook-level tests for action-triggered rule dictionary reminders (``principle_hook.py``)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

import pytest

from _rule_dict_fixture import (
    FIXTURE_CONFIG,
    build_dict_text,
    make_dict_repo,
    make_numbered_dict_repo,
    make_realistic_dict_repo,
)
from agent_broker import principle_hook as ph
from agent_broker import rule_dict as rdm
from agent_broker.principle_hook import handle_hook
from agent_broker.principles import NEUTRAL_HEADER


AGY_QUIET = "{}\n"
AGY_PRE_ALLOW = '{"decision":"allow"}\n'
AGY_STOP_ALLOW = '{"decision":"allow"}\n'
PKG_DIR = Path(__file__).resolve().parent.parent / "src" / "agent_broker"
HOOK_SCRIPT = str(PKG_DIR / "principle_hook.py")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("RULE_DICT_DISABLED", "PRINCIPLE_REMINDER_MODE", "PRINCIPLE_REMINDER_INTERVAL", "PRINCIPLE_REMINDER_CACHE_DIR"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_dict_repo(tmp_path / "repo")


@pytest.fixture
def cache(tmp_path: Path) -> str:
    c = tmp_path / "cache"
    c.mkdir()
    return str(c)


def _enforce(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "enforce")


def _sha16(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def _state(cache: str) -> dict:
    return json.loads((Path(cache) / "state.json").read_text(encoding="utf-8"))


def agy_pre(tool: str, args: object, *, conv: str = "conv-1", cwd: Path | str | None = None) -> str:
    payload: dict = {"toolCall": {"id": "tc-1", "name": tool, "args": args}, "conversationId": conv, "stepIdx": 3}
    if cwd is not None:
        payload["cwd"] = str(cwd)
        payload["workspacePaths"] = [str(cwd)]
    return json.dumps(payload)


def agy_stop(*, conv: str = "conv-1", cont: bool = False, reason: str = "NO_TOOL_CALL", cwd: Path | None = None) -> str:
    payload: dict = {"conversationId": conv, "continuationActive": cont, "terminationReason": reason, "executionNum": 1}
    if cwd is not None:
        payload["cwd"] = str(cwd)
    return json.dumps(payload)


def cl_pre(tool: str, tool_input: dict, *, sid: str = "sess-1", cwd: Path | str | None = None) -> str:
    payload: dict = {"session_id": sid, "tool_name": tool, "tool_input": tool_input, "hook_event_name": "PreToolUse"}
    if cwd is not None:
        payload["cwd"] = str(cwd)
    return json.dumps(payload)


def cl_stop(*, sid: str = "sess-1", active: bool = False, cwd: Path | None = None) -> str:
    payload: dict = {"session_id": sid, "stop_hook_active": active, "hook_event_name": "Stop"}
    if cwd is not None:
        payload["cwd"] = str(cwd)
    return json.dumps(payload)


def cl_compact(*, sid: str = "sess-1", cwd: Path | None = None) -> str:
    payload: dict = {"session_id": sid, "source": "compact", "hook_event_name": "SessionStart"}
    if cwd is not None:
        payload["cwd"] = str(cwd)
    return json.dumps(payload)


def _agy_deny_reason(out: str) -> str:
    assert out.endswith("\n")
    obj = json.loads(out)
    assert set(obj) == {"decision", "reason"}
    assert obj["decision"] == "deny"
    return obj["reason"]


def _cl_deny_reason(out: str) -> str:
    assert out.endswith("\n")
    obj = json.loads(out)
    hso = obj["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert hso["permissionDecision"] == "deny"
    return hso["permissionDecisionReason"]


def _edit(repo: Path, rel: str = "src/a.py") -> dict:
    return {"Path": str(repo / rel), "CodeContent": "x = 1\n"}


# ---------------------------------------------------------------------------
# Mode resolution and quiet outputs
# ---------------------------------------------------------------------------


def test_mode_resolution_order(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    edit_in = agy_pre("edit_file", _edit(repo), cwd=repo)
    # Default legacy: silent, no state touched
    assert handle_hook("agy-pre-tool", edit_in, cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("claude-pre-tool", cl_pre("Write", {"file_path": str(repo / "src/a.py")}, cwd=repo), cache_dir=cache) == ""
    assert not (Path(cache) / "state.json").exists()

    # Mode file -> enforce
    (Path(cache) / "rule_dict_mode").write_text("enforce\n", encoding="utf-8")
    assert ph._resolve_rd_mode(cache) == "enforce"
    assert _agy_deny_reason(handle_hook("agy-pre-tool", edit_in, cache_dir=cache))

    # Env overrides file
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "observe")
    assert ph._resolve_rd_mode(cache) == "observe"
    # Invalid env value falls back to the file
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "bogus")
    assert ph._resolve_rd_mode(cache) == "enforce"
    # Kill switch beats everything
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "enforce")
    monkeypatch.setenv("RULE_DICT_DISABLED", "1")
    assert ph._resolve_rd_mode(cache) == "legacy"
    assert handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(repo, "src/b.py"), conv="other", cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW
    monkeypatch.delenv("RULE_DICT_DISABLED")
    monkeypatch.delenv("PRINCIPLE_REMINDER_MODE")
    # Garbage mode file -> legacy
    (Path(cache) / "rule_dict_mode").write_text("nonsense", encoding="utf-8")
    assert ph._resolve_rd_mode(cache) == "legacy"
    # Missing cache dir -> legacy
    assert ph._resolve_rd_mode(str(tmp_path / "nope")) == "legacy"


@pytest.mark.parametrize("rd_mode", ["legacy", "observe", "enforce"])
def test_agy_pre_tool_quiet_and_error_outputs_are_allow(
    rd_mode: str, repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", rd_mode)
    nodict = tmp_path / "nodict"
    (nodict / ".git").mkdir(parents=True)
    cases = [
        "",
        "{not-json",
        "[1,2]",
        json.dumps({"toolCall": {"name": "edit_file", "args": _edit(repo)}, "cwd": str(repo)}),  # no conv id
        agy_pre("view_file", {"AbsolutePath": str(repo / "src/a.py")}, cwd=repo),
        agy_pre("edit_file", _edit(nodict), cwd=nodict),
        agy_pre("edit_file", "garbage-args", cwd=repo),
        agy_pre("run_command", {"CommandLine": "git stash"}, cwd=nodict),
        agy_pre("call_mcp_tool", {"ServerName": "other", "ToolName": "create_task", "Arguments": "{}"}, cwd=repo),
    ]
    for raw in cases:
        out = handle_hook("agy-pre-tool", raw, cache_dir=cache)
        assert out == AGY_PRE_ALLOW, raw

    # Internal exception -> still the empty object
    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("agent_broker.rule_dict.load_dictionary_for", boom)
    assert handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(repo), conv="boom", cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW


@pytest.mark.parametrize("rd_mode", ["legacy", "observe", "enforce"])
def test_agy_stop_quiet_and_error_outputs_are_allow(
    rd_mode: str, repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", rd_mode)
    for raw in ("", "{oops", "[]", json.dumps({"cwd": str(repo)}), agy_stop(cwd=repo)):
        assert handle_hook("agy-stop", raw, cache_dir=cache) == AGY_STOP_ALLOW


def test_claude_modes_quiet_outputs_are_empty_string(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _enforce(monkeypatch)
    for raw in ("", "{oops", "[]", cl_pre("Read", {"file_path": str(repo / "src/a.py")}, cwd=repo)):
        assert handle_hook("claude-pre-tool", raw, cache_dir=cache) == ""
        assert handle_hook("claude-stop", raw, cache_dir=cache) == ""
    assert handle_hook("unknown-mode", cl_stop(cwd=repo), cache_dir=cache) == ""


# ---------------------------------------------------------------------------
# edit_code
# ---------------------------------------------------------------------------


def test_agy_edit_code_block_first_retry_fresh_and_expiry(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _enforce(monkeypatch)
    first = handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(repo), cwd=repo), cache_dir=cache)
    reason = _agy_deny_reason(first)
    assert reason.startswith("NOTE_BLOCK_SENTINEL")
    assert "EDIT_ENTRY_SENTINEL" in reason
    assert "TLDR_SENTINEL" in reason
    assert "rules/rule_dictionary.md#edit_code" in reason
    assert len(reason.encode("utf-8")) <= rdm.MAX_REMINDER_BYTES
    assert "allow" not in first

    # Retry passes and records `edited`
    assert handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(repo), cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW
    sess = _state(cache)["sessions"][f"rd:agy:{_sha16('conv-1')}"]
    assert sess["edited"] == str((repo / "rules" / "rule_dictionary.md").resolve())
    assert sess["count"] == 2

    # Notes / plans / drafts never block, even after expiry
    for rel in ("wip/plan.md", "README.md", "wip/draft.json", "issues/x.yaml", "doc/n.txt"):
        assert handle_hook("agy-pre-tool", agy_pre("write_file", {"Path": str(repo / rel)}, cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW
    # next call is count 8 (shown at 1): 8-1 >= 5 -> expired, so this code edit blocks again
    again = handle_hook("agy-pre-tool", agy_pre("write_file", {"Path": str(repo / "wip/tool.sh")}, cwd=repo), cache_dir=cache)
    assert "EDIT_ENTRY_SENTINEL" in _agy_deny_reason(again)

    # Exact freshness boundary: shown at count 8; counts 9..12 pass, count 13 blocks
    for i in range(3):
        assert handle_hook("agy-pre-tool", agy_pre("view_file", {"AbsolutePath": "/x"}, cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(repo, "src/c.cpp"), cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW
    assert _state(cache)["sessions"][f"rd:agy:{_sha16('conv-1')}"]["count"] == 12
    blocked = handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(repo, "src/c.cpp"), cwd=repo), cache_dir=cache)
    assert _agy_deny_reason(blocked)


def test_agy_edit_relative_path_and_new_file_in_new_dir(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _enforce(monkeypatch)
    out = handle_hook("agy-pre-tool", agy_pre("write_file", {"Path": "brand/new/dir/x.py"}, cwd=repo), cache_dir=cache)
    assert "EDIT_ENTRY_SENTINEL" in _agy_deny_reason(out)
    # Double-encoded args as a JSON string
    args = json.dumps(json.dumps({"Path": json.dumps(str(repo / "src/z.go"))}))
    assert handle_hook("agy-pre-tool", agy_pre("edit_file", args, conv="c-enc", cwd=repo), cache_dir=cache) != AGY_PRE_ALLOW


def test_claude_edit_code_block_retry_and_compact_refire(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _enforce(monkeypatch)
    w = cl_pre("Write", {"file_path": str(repo / "src/a.py"), "content": "x"}, cwd=repo)
    reason = _cl_deny_reason(handle_hook("claude-pre-tool", w, cache_dir=cache))
    assert "EDIT_ENTRY_SENTINEL" in reason and reason.startswith("NOTE_BLOCK_SENTINEL")
    assert handle_hook("claude-pre-tool", w, cache_dir=cache) == ""
    e = cl_pre("Edit", {"file_path": str(repo / "src/b.py"), "old_string": "a", "new_string": "b"}, cwd=repo)
    assert handle_hook("claude-pre-tool", e, cache_dir=cache) == ""
    nb = cl_pre("NotebookEdit", {"notebook_path": str(repo / "nb/a.ipynb")}, cwd=repo)
    assert handle_hook("claude-pre-tool", nb, cache_dir=cache) == ""
    md = cl_pre("MultiEdit", {"file_path": str(repo / "wip/plan.md")}, cwd=repo)
    assert handle_hook("claude-pre-tool", md, cache_dir=cache) == ""

    # Compaction clears `shown` (re-fires) but preserves `edited`
    comp = json.loads(handle_hook("claude-compact", cl_compact(cwd=repo), cache_dir=cache))
    ctx = comp["hookSpecificOutput"]["additionalContext"]
    assert comp["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "COMPACT_ENTRY_SENTINEL" in ctx
    assert NEUTRAL_HEADER not in ctx
    sess = _state(cache)["sessions"][f"rd:claude:{_sha16('sess-1')}"]
    assert sess.get("shown") in ({}, None)
    assert sess["edited"]
    assert "EDIT_ENTRY_SENTINEL" in _cl_deny_reason(handle_hook("claude-pre-tool", nb, cache_dir=cache))
    stop = json.loads(handle_hook("claude-stop", cl_stop(cwd=repo), cache_dir=cache))
    assert stop["decision"] == "block"
    assert "DELIVER_ENTRY_SENTINEL" in stop["reason"] and "WRITING_ENTRY_SENTINEL" in stop["reason"]
    assert stop["reason"].startswith("NOTE_STOP_SENTINEL")


# ---------------------------------------------------------------------------
# dispatch_subagent
# ---------------------------------------------------------------------------


def test_agy_dispatch_uses_workdir_then_cwd(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _enforce(monkeypatch)
    nodict = tmp_path / "nodict"
    (nodict / ".git").mkdir(parents=True)
    create = {"ServerName": "agent-broker", "ToolName": "create_task",
              "Arguments": json.dumps({"role": "implement", "workdir": str(repo / "src"), "prompt": "x"})}
    reason = _agy_deny_reason(handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", create, cwd=nodict), cache_dir=cache))
    assert "DISPATCH_ENTRY_SENTINEL" in reason and "rules/rule_dictionary.md#dispatch" in reason
    assert handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", create, cwd=nodict), cache_dir=cache) == AGY_PRE_ALLOW
    # reply_task has no workdir -> uses cwd; no dictionary at cwd -> quiet
    reply = {"ServerName": "agent-broker", "ToolName": "reply_task", "Arguments": {"task_id": "t-1", "prompt": "y"}}
    assert handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", reply, conv="c2", cwd=nodict), cache_dir=cache) == AGY_PRE_ALLOW
    assert "DISPATCH_ENTRY_SENTINEL" in _agy_deny_reason(
        handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", reply, conv="c3", cwd=repo), cache_dir=cache)
    )
    # Dispatch never marks `edited`
    assert handle_hook("agy-stop", agy_stop(conv="conv-1", cwd=repo), cache_dir=cache) == AGY_STOP_ALLOW


def test_claude_dispatch_tool_name_variants(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _enforce(monkeypatch)
    for i, name in enumerate(("mcp__agent-broker__create_task", "mcp__agent_broker__reply_task")):
        raw = cl_pre(name, {"role": "explore", "prompt": "p"}, sid=f"s-{i}", cwd=repo)
        assert "DISPATCH_ENTRY_SENTINEL" in _cl_deny_reason(handle_hook("claude-pre-tool", raw, cache_dir=cache))
        assert handle_hook("claude-pre-tool", raw, cache_dir=cache) == ""
    other = cl_pre("mcp__agent-broker__get_result", {"task_id": "t"}, sid="s-x", cwd=repo)
    assert handle_hook("claude-pre-tool", other, cache_dir=cache) == ""
    assert handle_hook("claude-stop", cl_stop(sid="s-x", cwd=repo), cache_dir=cache) == ""


# ---------------------------------------------------------------------------
# git_commit_push and danger commands
# ---------------------------------------------------------------------------


def test_git_commit_push_block_first_and_fresh(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _enforce(monkeypatch)
    commit = agy_pre("run_command", {"CommandLine": 'git commit -m "fix"', "Cwd": str(repo)}, cwd=repo)
    reason = _agy_deny_reason(handle_hook("agy-pre-tool", commit, cache_dir=cache))
    assert "GIT_ENTRY_SENTINEL" in reason and "rules/rule_dictionary.md#git_commit" in reason
    assert handle_hook("agy-pre-tool", commit, cache_dir=cache) == AGY_PRE_ALLOW
    push = agy_pre("run_command", {"CommandLine": "git -C /p push"}, cwd=repo)
    assert handle_hook("agy-pre-tool", push, cache_dir=cache) == AGY_PRE_ALLOW
    status = agy_pre("run_command", {"CommandLine": "git status"}, cwd=repo)
    assert handle_hook("agy-pre-tool", status, cache_dir=cache) == AGY_PRE_ALLOW
    # Commits do not mark `edited`
    assert handle_hook("agy-stop", agy_stop(cwd=repo), cache_dir=cache) == AGY_STOP_ALLOW
    # Claude Bash variant
    bash = cl_pre("Bash", {"command": "git push origin HEAD"}, cwd=repo)
    assert "GIT_ENTRY_SENTINEL" in _cl_deny_reason(handle_hook("claude-pre-tool", bash, cache_dir=cache))
    assert handle_hook("claude-pre-tool", bash, cache_dir=cache) == ""


def test_danger_commands_deny_every_time(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _enforce(monkeypatch)
    stash = agy_pre("run_command", {"CommandLine": "git stash"}, cwd=repo)
    for _ in range(3):
        reason = _agy_deny_reason(handle_hook("agy-pre-tool", stash, cache_dir=cache))
        assert reason.startswith("NOTE_DANGER_SENTINEL")
        assert "git_stash" in reason and "DEBUG_ENTRY_SENTINEL" in reason
    co = cl_pre("Bash", {"command": 'git commit -m "Co-Authored-By: X <x@y>"'}, cwd=repo)
    for _ in range(2):
        reason = _cl_deny_reason(handle_hook("claude-pre-tool", co, cache_dir=cache))
        assert "co_authored_by" in reason and "GIT_ENTRY_SENTINEL" in reason
    kill = cl_pre("Bash", {"command": "pkill -f mkt_archiverd"}, cwd=repo)
    assert "HOST_ENTRY_SENTINEL" in _cl_deny_reason(handle_hook("claude-pre-tool", kill, cache_dir=cache))
    rm = agy_pre("run_command", {"CommandLine": 'rm -rf "$DIR"/x'}, cwd=repo)
    assert "DELETE_ENTRY_SENTINEL" in _agy_deny_reason(handle_hook("agy-pre-tool", rm, cache_dir=cache))
    ok_rm = agy_pre("run_command", {"CommandLine": "rm -f /abs/x.log 2>/dev/null"}, cwd=repo)
    assert handle_hook("agy-pre-tool", ok_rm, cache_dir=cache) == AGY_PRE_ALLOW
    # Danger reason stays bounded
    assert len(reason.encode("utf-8")) <= rdm.MAX_REMINDER_BYTES


# ---------------------------------------------------------------------------
# verify_subagent and Stop
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["apply", "discard"])
def test_agy_worktree_action_marks_edited_without_blocking(action: str, repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _enforce(monkeypatch)
    wa = {"ServerName": "agent-broker", "ToolName": "worktree_action",
          "Arguments": json.dumps({"task_id": "t-1", "action": action})}
    assert handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", wa, cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW
    out = json.loads(handle_hook("agy-stop", agy_stop(cwd=repo), cache_dir=cache))
    assert out["decision"] == "continue"
    assert out["reason"].startswith("NOTE_STOP_SENTINEL")
    assert "DELIVER_ENTRY_SENTINEL" in out["reason"] and "WRITING_ENTRY_SENTINEL" in out["reason"]
    assert handle_hook("agy-stop", agy_stop(cwd=repo), cache_dir=cache) == AGY_STOP_ALLOW


def test_verify_subagent_variants_and_non_marking_tools(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _enforce(monkeypatch)
    # Shell `agent-broker apply`
    ap = agy_pre("run_command", {"CommandLine": "agent-broker apply t-1 1"}, conv="ap", cwd=repo)
    assert handle_hook("agy-pre-tool", ap, cache_dir=cache) == AGY_PRE_ALLOW
    assert json.loads(handle_hook("agy-stop", agy_stop(conv="ap", cwd=repo), cache_dir=cache))["decision"] == "continue"

    # worktree_action with a non-verify action does not mark
    st = {"ServerName": "agent-broker", "ToolName": "worktree_action", "Arguments": {"action": "status"}}
    assert handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", st, conv="st", cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("agy-stop", agy_stop(conv="st", cwd=repo), cache_dir=cache) == AGY_STOP_ALLOW

    # create_task (deny then retry-pass) and get_result NEVER mark edited
    ct = {"ServerName": "agent-broker", "ToolName": "create_task", "Arguments": {"workdir": str(repo)}}
    gr = {"ServerName": "agent-broker", "ToolName": "get_result", "Arguments": {"task_id": "t-1"}}
    handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", ct, conv="ct", cwd=repo), cache_dir=cache)
    assert handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", ct, conv="ct", cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", gr, conv="ct", cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("agy-stop", agy_stop(conv="ct", cwd=repo), cache_dir=cache) == AGY_STOP_ALLOW
    assert "edited" not in _state(cache)["sessions"][f"rd:agy:{_sha16('ct')}"]

    # Claude: worktree_action apply + Bash agent-broker apply mark edited
    for i, (tool, inp) in enumerate(
        (("mcp__agent-broker__worktree_action", {"task_id": "t", "action": "apply"}),
         ("Bash", {"command": "agent-broker apply t-1 2"}))
    ):
        assert handle_hook("claude-pre-tool", cl_pre(tool, inp, sid=f"v{i}", cwd=repo), cache_dir=cache) == ""
        out = json.loads(handle_hook("claude-stop", cl_stop(sid=f"v{i}", cwd=repo), cache_dir=cache))
        assert out["decision"] == "block"
    assert handle_hook("claude-pre-tool", cl_pre("mcp__agent-broker__get_result", {"task_id": "t"}, sid="g", cwd=repo), cache_dir=cache) == ""
    assert handle_hook("claude-stop", cl_stop(sid="g", cwd=repo), cache_dir=cache) == ""


def _edit_and_pass(cache: str, repo: Path, conv: str = "conv-1") -> None:
    raw = agy_pre("edit_file", _edit(repo), conv=conv, cwd=repo)
    handle_hook("agy-pre-tool", raw, cache_dir=cache)
    assert handle_hook("agy-pre-tool", raw, cache_dir=cache) == AGY_PRE_ALLOW


def test_agy_stop_fires_at_most_once_per_turn(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _enforce(monkeypatch)
    # No edits -> allow
    assert handle_hook("agy-stop", agy_stop(cwd=repo), cache_dir=cache) == AGY_STOP_ALLOW
    _edit_and_pass(cache, repo)
    first = handle_hook("agy-stop", agy_stop(cwd=repo), cache_dir=cache)
    assert first.endswith("\n")
    obj = json.loads(first)
    assert set(obj) == {"decision", "reason"} and obj["decision"] == "continue"
    assert len(obj["reason"].encode("utf-8")) <= rdm.MAX_REMINDER_BYTES
    # Continuation stop -> allow; next normal stop -> allow (edited already cleared)
    assert handle_hook("agy-stop", agy_stop(cont=True, cwd=repo), cache_dir=cache) == AGY_STOP_ALLOW
    assert handle_hook("agy-stop", agy_stop(cwd=repo), cache_dir=cache) == AGY_STOP_ALLOW

    # continuationActive with edited -> allow AND clears edited
    _edit_and_pass(cache, repo, conv="c-cont")
    assert handle_hook("agy-stop", agy_stop(conv="c-cont", cont=True, cwd=repo), cache_dir=cache) == AGY_STOP_ALLOW
    assert handle_hook("agy-stop", agy_stop(conv="c-cont", cwd=repo), cache_dir=cache) == AGY_STOP_ALLOW

    # terminationReason != NO_TOOL_CALL with edited -> allow AND clears edited
    _edit_and_pass(cache, repo, conv="c-term")
    assert handle_hook("agy-stop", agy_stop(conv="c-term", reason="MAX_STEPS", cwd=repo), cache_dir=cache) == AGY_STOP_ALLOW
    assert handle_hook("agy-stop", agy_stop(conv="c-term", cwd=repo), cache_dir=cache) == AGY_STOP_ALLOW


def test_claude_stop_hook_active_is_silent_and_clears(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _enforce(monkeypatch)
    w = cl_pre("Write", {"file_path": str(repo / "src/a.py")}, cwd=repo)
    handle_hook("claude-pre-tool", w, cache_dir=cache)
    assert handle_hook("claude-pre-tool", w, cache_dir=cache) == ""
    assert handle_hook("claude-stop", cl_stop(active=True, cwd=repo), cache_dir=cache) == ""
    assert handle_hook("claude-stop", cl_stop(cwd=repo), cache_dir=cache) == ""
    # Normal flow: block once, then silent
    assert handle_hook("claude-pre-tool", cl_pre("Edit", {"file_path": str(repo / "src/b.py")}, cwd=repo), cache_dir=cache) == ""
    out = handle_hook("claude-stop", cl_stop(cwd=repo), cache_dir=cache)
    assert out.endswith("\n") and json.loads(out)["decision"] == "block"
    assert handle_hook("claude-stop", cl_stop(cwd=repo), cache_dir=cache) == ""


def test_stop_with_dictionary_lacking_stop_entries_allows(tmp_path: Path, cache: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _enforce(monkeypatch)
    specs = [("edit_code", "edit_code", "implement", True, False, "EDIT_ONLY")]
    repo = make_dict_repo(tmp_path / "r2", dict_text=build_dict_text(specs=specs))
    _edit_and_pass(cache, repo)
    assert handle_hook("agy-stop", agy_stop(cwd=repo), cache_dir=cache) == AGY_STOP_ALLOW


# ---------------------------------------------------------------------------
# Legacy modes under enforce + un-restarted AGY session fallback
# ---------------------------------------------------------------------------


def test_legacy_agy_card_old_session_index_fallback(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_INTERVAL", "1")
    nodict = tmp_path / "nodict_repo"
    (nodict / ".git").mkdir(parents=True)
    (nodict / "AGENTS.md").write_text("Read `p.md`\n", encoding="utf-8")
    (nodict / "p.md").write_text("## TL;DR\n- NODICT_TLDR\n", encoding="utf-8")
    pre_inv = json.dumps({"conversationId": "old-conv", "cwd": str(repo)})

    # legacy & observe: classic card everywhere
    for mode in ("legacy", "observe"):
        monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", mode)
        card = json.loads(handle_hook("agy", pre_inv, cache_dir=cache))["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert NEUTRAL_HEADER in card and "TLDR_SENTINEL" in card

    _enforce(monkeypatch)
    # Old un-restarted AGY session (no rd:agy key yet) -> dictionary index instead of legacy card
    out = handle_hook("agy", pre_inv, cache_dir=cache)
    msg = json.loads(out)["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "INDEX_SENTINEL" in msg
    assert NEUTRAL_HEADER not in msg
    assert len(msg.encode("utf-8")) <= 4096
    # Once the new agy-pre-tool hook is active for this conversation -> silent
    handle_hook("agy-pre-tool", agy_pre("view_file", {"AbsolutePath": "/x"}, conv="old-conv", cwd=repo), cache_dir=cache)
    assert f"rd:agy:{_sha16('old-conv')}" in _state(cache)["sessions"]
    assert handle_hook("agy", pre_inv, cache_dir=cache) == AGY_QUIET
    # Repo without dictionary keeps the legacy card under enforce
    nd_out = json.loads(handle_hook("agy", json.dumps({"conversationId": "nd", "cwd": str(nodict)}), cache_dir=cache))
    assert "NODICT_TLDR" in nd_out["injectSteps"][0]["systemMessage"]["systemMessage"]
    # Off-cadence calls stay quiet
    monkeypatch.setenv("PRINCIPLE_REMINDER_INTERVAL", "100")
    assert handle_hook("agy", json.dumps({"conversationId": "fresh", "cwd": str(repo)}), cache_dir=cache) == AGY_QUIET


def test_legacy_claude_post_tool_and_compact_under_modes(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_INTERVAL", "1")
    nodict = tmp_path / "nodict_repo"
    (nodict / ".git").mkdir(parents=True)
    (nodict / "AGENTS.md").write_text("Read `p.md`\n", encoding="utf-8")
    (nodict / "p.md").write_text("## TL;DR\n- NODICT_TLDR\n", encoding="utf-8")
    post = cl_pre("Read", {}, cwd=repo)

    for mode in ("legacy", "observe"):
        monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", mode)
        pt = json.loads(handle_hook("claude-post-tool", post, cache_dir=cache))
        assert "TLDR_SENTINEL" in pt["hookSpecificOutput"]["additionalContext"]
        cp = json.loads(handle_hook("claude-compact", cl_compact(cwd=repo), cache_dir=cache))
        assert NEUTRAL_HEADER in cp["hookSpecificOutput"]["additionalContext"]

    _enforce(monkeypatch)
    assert handle_hook("claude-post-tool", post, cache_dir=cache) == ""
    nd_pt = json.loads(handle_hook("claude-post-tool", cl_pre("Read", {}, cwd=nodict), cache_dir=cache))
    assert "NODICT_TLDR" in nd_pt["hookSpecificOutput"]["additionalContext"]
    nd_cp = json.loads(handle_hook("claude-compact", cl_compact(cwd=nodict), cache_dir=cache))
    assert "NODICT_TLDR" in nd_cp["hookSpecificOutput"]["additionalContext"]
    cp = json.loads(handle_hook("claude-compact", cl_compact(cwd=repo), cache_dir=cache))
    assert "COMPACT_ENTRY_SENTINEL" in cp["hookSpecificOutput"]["additionalContext"]


# ---------------------------------------------------------------------------
# Observe mode
# ---------------------------------------------------------------------------


def _observe_lines(cache: str) -> list[dict]:
    p = Path(cache) / "observe.jsonl"
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_observe_mode_never_blocks_and_logs_redacted(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "observe")
    edit = agy_pre("edit_file", _edit(repo), cwd=repo)
    assert handle_hook("agy-pre-tool", edit, cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("agy-pre-tool", edit, cache_dir=cache) == AGY_PRE_ALLOW
    secret_cmd = 'API_TOKEN=supersecret123 curl -H "Authorization: Bearer tok_abc999" https://x.example | git stash'
    assert handle_hook("agy-pre-tool", agy_pre("run_command", {"CommandLine": secret_cmd}, cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("agy-pre-tool", agy_pre("view_file", {"AbsolutePath": "/etc/passwd"}, cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("claude-pre-tool", cl_pre("Bash", {"command": secret_cmd}, cwd=repo), cache_dir=cache) == ""
    assert handle_hook("claude-pre-tool", cl_pre("Write", {"file_path": str(repo / "src/q.py")}, cwd=repo), cache_dir=cache) == ""
    assert handle_hook("agy-stop", agy_stop(cwd=repo), cache_dir=cache) == AGY_STOP_ALLOW
    assert handle_hook("claude-stop", cl_stop(cwd=repo), cache_dir=cache) == ""

    sessions = _state(cache)["sessions"]
    assert f"rdobs:agy:{_sha16('conv-1')}" in sessions
    assert f"rdobs:claude:{_sha16('sess-1')}" in sessions
    assert not any(k.startswith("rd:") for k in sessions)

    log_path = Path(cache) / "observe.jsonl"
    assert stat.S_IMODE(os.stat(log_path).st_mode) == 0o600
    raw_log = log_path.read_text(encoding="utf-8")
    for leak in ("supersecret123", "tok_abc999", "Authorization", "API_TOKEN", "curl -H", "x.example", "/etc/passwd", "x = 1"):
        assert leak not in raw_log
    lines = _observe_lines(cache)
    for ln in lines:
        assert set(ln) >= {"ts", "engine", "event", "session", "tool", "trigger", "target", "dict", "would", "entries", "rule"}
        assert ln["session"] in (_sha16("conv-1"), _sha16("sess-1"))
    woulds = [(ln["engine"], ln["event"], ln["trigger"], ln["would"]) for ln in lines]
    assert ("agy", "pre_tool", "edit_code", "deny_first") in woulds
    assert ("agy", "pre_tool", "edit_code", "mark_edited") in woulds
    assert ("agy", "pre_tool", "danger", "deny_danger") in woulds
    assert ("claude", "pre_tool", "edit_code", "deny_first") in woulds
    assert ("agy", "stop", "stop_after_edit", "continue_stop") in woulds
    assert ("claude", "stop", "none", "none") in woulds or ("claude", "stop", "stop_after_edit", "none") in woulds
    danger = [ln for ln in lines if ln["trigger"] == "danger"]
    assert danger and danger[0]["rule"] == "git_stash" and danger[0]["target"] in ("git", "curl")
    edit_line = next(ln for ln in lines if ln["trigger"] == "edit_code")
    assert edit_line["target"] == "src/a.py"
    assert edit_line["entries"] == ["edit_code"]
    # Reads are not logged
    assert not any(ln["tool"] == "view_file" for ln in lines)


def test_observe_log_rotates_over_8_mib(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "observe")
    log_path = Path(cache) / "observe.jsonl"
    with open(log_path, "wb") as f:
        f.write(b"x" * (8 * 1024 * 1024 + 1))
    os.chmod(log_path, 0o600)
    handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(repo), cwd=repo), cache_dir=cache)
    rotated = Path(cache) / "observe.jsonl.1"
    assert rotated.is_file() and rotated.stat().st_size == 8 * 1024 * 1024 + 1
    assert log_path.stat().st_size < 4096
    assert stat.S_IMODE(os.stat(log_path).st_mode) == 0o600
    assert len(_observe_lines(cache)) == 1


# ---------------------------------------------------------------------------
# Failure handling, lock, latency
# ---------------------------------------------------------------------------


def test_no_dictionary_repo_new_modes_silent(cache: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _enforce(monkeypatch)
    plain = make_dict_repo(tmp_path / "plain", with_marker=False, with_dict=False)
    assert handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(plain), cwd=plain), cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("agy-pre-tool", agy_pre("run_command", {"CommandLine": "git stash"}, cwd=plain), cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("claude-pre-tool", cl_pre("Bash", {"command": "git commit -m x"}, cwd=plain), cache_dir=cache) == ""
    wa = {"ServerName": "agent-broker", "ToolName": "worktree_action", "Arguments": {"action": "apply"}}
    assert handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", wa, cwd=plain), cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("agy-stop", agy_stop(cwd=plain), cache_dir=cache) == AGY_STOP_ALLOW
    assert handle_hook("claude-stop", cl_stop(cwd=plain), cache_dir=cache) == ""


def test_corrupted_state_config_and_missing_entries_fail_open(cache: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _enforce(monkeypatch)
    # Corrupted state.json self-heals and enforcement continues
    good = make_dict_repo(tmp_path / "good")
    (Path(cache) / "state.json").write_text("{corrupt", encoding="utf-8")
    assert _agy_deny_reason(handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(good), cwd=good), cache_dir=cache))
    assert _state(cache)["sessions"][f"rd:agy:{_sha16('conv-1')}"]["count"] == 1
    # Corrupted session value (non-dict) is replaced cleanly
    st = _state(cache)
    st["sessions"][f"rd:agy:{_sha16('c-bad')}"] = "garbage"
    (Path(cache) / "state.json").write_text(json.dumps(st), encoding="utf-8")
    assert _agy_deny_reason(handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(good), conv="c-bad", cwd=good), cache_dir=cache))

    # Broken config: config-driven features silent, entries still usable (dispatch, compact)
    badcfg = make_dict_repo(tmp_path / "badcfg", dict_text=build_dict_text(raw_config="{bad"))
    assert handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(badcfg), conv="b1", cwd=badcfg), cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("agy-pre-tool", agy_pre("run_command", {"CommandLine": "git stash"}, conv="b1", cwd=badcfg), cache_dir=cache) == AGY_PRE_ALLOW
    ct = {"ServerName": "agent-broker", "ToolName": "create_task", "Arguments": {"workdir": str(badcfg)}}
    reason = _agy_deny_reason(handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", ct, conv="b1", cwd=badcfg), cache_dir=cache))
    assert "DISPATCH_ENTRY_SENTINEL" in reason
    cp = json.loads(handle_hook("claude-compact", cl_compact(sid="b2", cwd=badcfg), cache_dir=cache))
    assert "COMPACT_ENTRY_SENTINEL" in cp["hookSpecificOutput"]["additionalContext"]

    # Missing entries: edit_code entry and deny-target entries removed -> silent
    specs = [s for s in __import__("_rule_dict_fixture").ENTRY_SPECS if s[0] not in ("edit_code", "debug")]
    missing = make_dict_repo(tmp_path / "missing", dict_text=build_dict_text(specs=specs))
    assert handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(missing), conv="m1", cwd=missing), cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("agy-pre-tool", agy_pre("run_command", {"CommandLine": "git stash"}, conv="m1", cwd=missing), cache_dir=cache) == AGY_PRE_ALLOW
    # ...but the edit still marks `edited` so the Stop self-check fires
    assert json.loads(handle_hook("agy-stop", agy_stop(conv="m1", cwd=missing), cache_dir=cache))["decision"] == "continue"

    # Garbage dictionary file -> silent everywhere
    garbage = make_dict_repo(tmp_path / "garbage", dict_text="\x00\x01 not a dictionary")
    assert handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(garbage), conv="g1", cwd=garbage), cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("claude-compact", cl_compact(sid="g2", cwd=garbage), cache_dir=cache) == ""


def test_lock_inode_constant_and_no_new_lock_files(repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _enforce(monkeypatch)
    handle_hook("agy-pre-tool", agy_pre("view_file", {}, cwd=repo), cache_dir=cache)
    lock = Path(cache) / ".lock"
    inode = lock.stat().st_ino
    calls = [
        ("agy-pre-tool", agy_pre("edit_file", _edit(repo), cwd=repo)),
        ("agy-pre-tool", agy_pre("run_command", {"CommandLine": "git stash"}, cwd=repo)),
        ("agy-stop", agy_stop(cwd=repo)),
        ("claude-pre-tool", cl_pre("Write", {"file_path": str(repo / "src/a.py")}, cwd=repo)),
        ("claude-compact", cl_compact(cwd=repo)),
        ("claude-stop", cl_stop(cwd=repo)),
    ]
    for _ in range(3):
        for mode, raw in calls:
            handle_hook(mode, raw, cache_dir=cache)
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "observe")
    for mode, raw in calls:
        handle_hook(mode, raw, cache_dir=cache)
    assert lock.stat().st_ino == inode
    names = sorted(p.name for p in Path(cache).iterdir())
    assert [n for n in names if "lock" in n] == [".lock"]
    assert not [n for n in names if n.endswith(".tmp")]


def test_update_session_preserves_update_counter_semantics(cache: str) -> None:
    now = 1_750_000_000
    assert ph.update_counter(cache, "k", now=now) == 1
    assert ph.update_counter(cache, "k", now=now) == 2
    res = ph.update_session(cache, "rd:agy:x", lambda s: s.setdefault("shown", {}).update({"a": 1}) or "ok", now)
    assert res == "ok"
    st = _state(cache)
    assert st["sessions"]["k"] == {"count": 2, "updated_at": now}
    assert st["sessions"]["rd:agy:x"]["shown"] == {"a": 1}
    assert st["sessions"]["rd:agy:x"]["updated_at"] == now
    assert ph.update_counter(cache, "k", reset=True, now=now) == 0
    assert _state(cache)["sessions"]["k"] == {"count": 0, "updated_at": now}


def test_quiet_fast_path_latency_and_no_heavy_imports(repo: Path, tmp_path: Path) -> None:
    bench_cache = str(tmp_path / "bench_cache")
    env = dict(os.environ, PRINCIPLE_REMINDER_MODE="enforce")
    env.pop("RULE_DICT_DISABLED", None)
    agy_quiet = agy_pre("view_file", {"AbsolutePath": str(repo / "src/a.py")}, conv="bench", cwd=repo)
    cl_quiet = cl_pre("Read", {"file_path": str(repo / "src/a.py")}, sid="bench", cwd=repo)

    # Quiet unrelated tools never import the dictionary engine / principles
    res = subprocess.run(
        [sys.executable, "-X", "importtime", HOOK_SCRIPT, "agy-pre-tool", "--cache-dir", bench_cache],
        input=agy_quiet, text=True, capture_output=True, env=env, check=True,
    )
    assert res.stdout == AGY_PRE_ALLOW
    assert "rule_dict" not in res.stderr and "agent_broker.principles" not in res.stderr

    for mode, payload, expected in (("agy-pre-tool", agy_quiet, AGY_PRE_ALLOW), ("claude-pre-tool", cl_quiet, "")):
        subprocess.run([sys.executable, HOOK_SCRIPT, mode, "--cache-dir", bench_cache], input=payload, text=True, capture_output=True, env=env, check=True)
        samples: list[float] = []
        for _ in range(9):
            t0 = time.perf_counter()
            r = subprocess.run([sys.executable, HOOK_SCRIPT, mode, "--cache-dir", bench_cache], input=payload, text=True, capture_output=True, env=env, check=True)
            samples.append((time.perf_counter() - t0) * 1000)
            assert r.stdout == expected
        s = sorted(samples)
        assert s[4] < 100.0, f"{mode} quiet median {s[4]:.1f}ms ({s})"
        assert s[7] < 150.0, f"{mode} quiet p90 {s[7]:.1f}ms ({s})"


def test_hook_script_uses_its_own_package_tree(repo: Path, tmp_path: Path) -> None:
    """Running the hook by script path must resolve sibling modules from the same source tree."""
    env = dict(os.environ, PRINCIPLE_REMINDER_MODE="enforce")
    env.pop("PYTHONPATH", None)
    res = subprocess.run(
        [sys.executable, HOOK_SCRIPT, "agy-pre-tool", "--cache-dir", str(tmp_path / "c")],
        input=agy_pre("edit_file", _edit(repo), cwd=repo), text=True, capture_output=True, env=env, check=True,
    )
    assert "EDIT_ENTRY_SENTINEL" in _agy_deny_reason(res.stdout)


def test_repo_name_ban_covers_all_engine_modules() -> None:
    for fname in ("principles.py", "principle_hook.py", "rule_dict.py", "rules.py"):
        src = (PKG_DIR / fname).read_text(encoding="utf-8")
        for forbidden in ("hft_zwy", "websocket_pb", "01_shared_headers", "05_design_principles"):
            assert forbidden not in src, (fname, forbidden)


def test_fixture_config_matches_production_shape() -> None:
    assert set(FIXTURE_CONFIG) == {"version", "fresh_calls", "notes", "edit_code", "wrappers", "command_triggers", "deny"}


def test_agy_stop_skips_when_not_fully_idle_and_preserves_edited(
    repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enforce(monkeypatch)
    # Direct edit_code: 1st deny, 2nd pass -> marks edited (edit_code)
    e = agy_pre("edit_file", _edit(repo), conv="bg-wait", cwd=repo)
    assert _agy_deny_reason(handle_hook("agy-pre-tool", e, cache_dir=cache))
    assert handle_hook("agy-pre-tool", e, cache_dir=cache) == AGY_PRE_ALLOW

    # Turn ends with background task still running (fullyIdle=False): MUST allow AND keep edited!
    s_bg = json.dumps(
        {
            "conversationId": "bg-wait",
            "cwd": str(repo),
            "continuationActive": False,
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": False,
        }
    )
    assert handle_hook("agy-stop", s_bg, cache_dir=cache) == AGY_STOP_ALLOW

    # Later turn finishes with fullyIdle=True -> self-check fires ONCE!
    s_idle = json.dumps(
        {
            "conversationId": "bg-wait",
            "cwd": str(repo),
            "continuationActive": False,
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
        }
    )
    out = json.loads(handle_hook("agy-stop", s_idle, cache_dir=cache))
    assert out["decision"] == "continue"
    assert "DELIVER_ENTRY_SENTINEL" in out["reason"]
    # Subsequent stop is quiet (edited cleared)
    assert handle_hook("agy-stop", s_idle, cache_dir=cache) == AGY_STOP_ALLOW


@pytest.mark.parametrize("rd_mode", ["enforce", "observe"])
def test_verify_subagent_followed_by_dispatch_cancels_stop_self_check(
    rd_mode: str, repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", rd_mode)
    # AGY pipeline: worktree_action(apply) -> create_task (next step) -> Stop
    wa = {"ServerName": "agent-broker", "ToolName": "worktree_action", "Arguments": json.dumps({"action": "apply"})}
    ct = {"ServerName": "agent-broker", "ToolName": "create_task", "Arguments": json.dumps({"role": "implement", "workdir": str(repo)})}
    assert handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", wa, conv="pipe-agy", cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW
    # First create_task in enforce blocks once; retry passes and cancels verify_subagent edited
    out_ct1 = handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", ct, conv="pipe-agy", cwd=repo), cache_dir=cache)
    if rd_mode == "enforce":
        assert _agy_deny_reason(out_ct1)
        assert handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", ct, conv="pipe-agy", cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW
    else:
        assert out_ct1 == AGY_PRE_ALLOW
    assert handle_hook("agy-stop", agy_stop(conv="pipe-agy", cwd=repo), cache_dir=cache) == AGY_STOP_ALLOW

    # Claude pipeline: worktree_action(apply) -> create_task -> Stop
    assert handle_hook("claude-pre-tool", cl_pre("mcp__agent-broker__worktree_action", {"action": "apply"}, sid="pipe-cl", cwd=repo), cache_dir=cache) == ""
    out_c1 = handle_hook("claude-pre-tool", cl_pre("mcp__agent-broker__create_task", {"role": "implement", "workdir": str(repo)}, sid="pipe-cl", cwd=repo), cache_dir=cache)
    if rd_mode == "enforce":
        assert _cl_deny_reason(out_c1)
        assert handle_hook("claude-pre-tool", cl_pre("mcp__agent-broker__create_task", {"role": "implement", "workdir": str(repo)}, sid="pipe-cl", cwd=repo), cache_dir=cache) == ""
    else:
        assert out_c1 == ""
    assert handle_hook("claude-stop", cl_stop(sid="pipe-cl", cwd=repo), cache_dir=cache) == ""

    if rd_mode == "observe":
        obs_lines = [json.loads(l) for l in (Path(cache) / "observe.jsonl").read_text().splitlines() if l.strip()]
        stops = [r for r in obs_lines if r["event"] == "stop"]
        assert all(r["would"] == "none" for r in stops), stops


def test_direct_edit_code_not_cancelled_by_subsequent_dispatch(
    repo: Path, cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enforce(monkeypatch)
    e = agy_pre("edit_file", _edit(repo), conv="ed-then-rev", cwd=repo)
    assert _agy_deny_reason(handle_hook("agy-pre-tool", e, cache_dir=cache))
    assert handle_hook("agy-pre-tool", e, cache_dir=cache) == AGY_PRE_ALLOW
    ct = {"ServerName": "agent-broker", "ToolName": "create_task", "Arguments": json.dumps({"role": "review", "workdir": str(repo)})}
    assert _agy_deny_reason(handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", ct, conv="ed-then-rev", cwd=repo), cache_dir=cache))
    assert handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", ct, conv="ed-then-rev", cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW
    # Direct edit_code must still trigger self-check once idle!
    out = json.loads(handle_hook("agy-stop", agy_stop(conv="ed-then-rev", cwd=repo), cache_dir=cache))
    assert out["decision"] == "continue"


def test_dispatch_create_task_falls_back_to_session_cwd_when_workdir_has_no_dict(
    repo: Path, cache: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enforce(monkeypatch)
    clone_nodict = tmp_path / "isolated_clone"
    (clone_nodict / ".git").mkdir(parents=True)
    nodict_cwd = tmp_path / "plain_cwd"
    (nodict_cwd / ".git").mkdir(parents=True)

    # Case 1: workdir has no dict, session cwd HAS dict -> falls back to cwd dict and fires dispatch_subagent
    ct_agy = {
        "ServerName": "agent-broker",
        "ToolName": "create_task",
        "Arguments": json.dumps({"role": "implement", "workdir": str(clone_nodict)}),
    }
    reason = _agy_deny_reason(handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", ct_agy, conv="fb-1", cwd=repo), cache_dir=cache))
    assert "DISPATCH_ENTRY_SENTINEL" in reason
    assert handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", ct_agy, conv="fb-1", cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW

    # Case 2: Claude create_task with workdir lacking dict -> falls back to cwd dict
    reason_cl = _cl_deny_reason(
        handle_hook(
            "claude-pre-tool",
            cl_pre("mcp__agent-broker__create_task", {"role": "implement", "workdir": str(clone_nodict)}, sid="fb-cl", cwd=repo),
            cache_dir=cache,
        )
    )
    assert "DISPATCH_ENTRY_SENTINEL" in reason_cl

    # Case 3: Neither workdir nor session cwd has dict -> stays silent
    assert handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", ct_agy, conv="fb-none", cwd=nodict_cwd), cache_dir=cache) == AGY_PRE_ALLOW


# ---------------------------------------------------------------------------
# ask_user (AskUserQuestion / ask_question)
# ---------------------------------------------------------------------------


def _make_ask_user_repo(root: Path, *, fresh_calls: int = 50) -> Path:
    from _rule_dict_fixture import ENTRY_SPECS

    specs = list(ENTRY_SPECS) + [
        (
            "ask_user",
            "ask_user",
            "planner",
            True,
            False,
            "### Ask user for decision\n- **ASK_USER_ENTRY_SENTINEL** check 3 items before asking",
        )
    ]
    cfg = dict(FIXTURE_CONFIG, fresh_calls=fresh_calls)
    return make_dict_repo(root, dict_text=build_dict_text(config=cfg, specs=specs))


def _agy_ask_args(question: str = "Which option?") -> dict:
    return {
        "questions": [
            {
                "question": question,
                "options": ["(Recommended) Option A", "Option B"],
                "is_multi_select": False,
            }
        ]
    }


def _cl_ask_input(question: str = "Which option?") -> dict:
    return {
        "questions": [
            {
                "question": question,
                "header": "Choice",
                "options": [{"label": "Option A", "description": "A"}, {"label": "Option B", "description": "B"}],
                "multiSelect": False,
            }
        ]
    }


def test_ask_user_block_first_retry_pass_and_50_call_refire(
    tmp_path: Path, cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enforce(monkeypatch)
    ask_repo = _make_ask_user_repo(tmp_path / "ask_repo", fresh_calls=50)

    # --- AGY: ask_question ---
    agy_call = agy_pre("ask_question", _agy_ask_args(), conv="ask-agy-1", cwd=ask_repo)
    first_agy = handle_hook("agy-pre-tool", agy_call, cache_dir=cache)
    reason_agy = _agy_deny_reason(first_agy)
    assert reason_agy.startswith("NOTE_BLOCK_SENTINEL")
    assert "ASK_USER_ENTRY_SENTINEL" in reason_agy
    assert "rules/rule_dictionary.md#ask_user" in reason_agy
    assert len(reason_agy.encode("utf-8")) <= rdm.MAX_REMINDER_BYTES

    # 2nd call in the same session passes immediately
    assert handle_hook("agy-pre-tool", agy_call, cache_dir=cache) == AGY_PRE_ALLOW
    sess_agy = _state(cache)["sessions"][f"rd:agy:{_sha16('ask-agy-1')}"]
    assert sess_agy["count"] == 2
    assert "edited" not in sess_agy

    # Exact 50-call freshness boundary (shown at count 1):
    # Counts 3..49 via delivered hook calls (AGY counts only calls routed to the hook),
    # count 50 is another ask_question -> 50 - 1 = 49 < 50 -> still passes.
    delivered_agy = agy_pre("run_command", {"CommandLine": "git status"}, conv="ask-agy-1", cwd=ask_repo)
    for _ in range(47):
        assert handle_hook("agy-pre-tool", delivered_agy, cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("agy-pre-tool", agy_call, cache_dir=cache) == AGY_PRE_ALLOW
    assert _state(cache)["sessions"][f"rd:agy:{_sha16('ask-agy-1')}"]["count"] == 50

    # Count 51 -> 51 - 1 = 50 >= 50 -> blocks again!
    refire_agy = handle_hook("agy-pre-tool", agy_call, cache_dir=cache)
    assert "ASK_USER_ENTRY_SENTINEL" in _agy_deny_reason(refire_agy)
    assert handle_hook("agy-pre-tool", agy_call, cache_dir=cache) == AGY_PRE_ALLOW

    # --- Claude Code: AskUserQuestion ---
    cl_call = cl_pre("AskUserQuestion", _cl_ask_input(), sid="ask-cl-1", cwd=ask_repo)
    first_cl = handle_hook("claude-pre-tool", cl_call, cache_dir=cache)
    reason_cl = _cl_deny_reason(first_cl)
    assert reason_cl.startswith("NOTE_BLOCK_SENTINEL")
    assert "ASK_USER_ENTRY_SENTINEL" in reason_cl
    assert "rules/rule_dictionary.md#ask_user" in reason_cl
    assert len(reason_cl.encode("utf-8")) <= rdm.MAX_REMINDER_BYTES

    # 2nd call in the same session passes immediately
    assert handle_hook("claude-pre-tool", cl_call, cache_dir=cache) == ""
    sess_cl = _state(cache)["sessions"][f"rd:claude:{_sha16('ask-cl-1')}"]
    assert sess_cl["count"] == 2
    assert "edited" not in sess_cl

    # Exact 50-call freshness boundary (shown at count 1):
    # Counts 3..49 via ordinary Read tool calls, count 50 via AskUserQuestion -> still passes.
    cl_read = cl_pre("Read", {"file_path": str(ask_repo / "README.md")}, sid="ask-cl-1", cwd=ask_repo)
    for _ in range(47):
        assert handle_hook("claude-pre-tool", cl_read, cache_dir=cache) == ""
    assert handle_hook("claude-pre-tool", cl_call, cache_dir=cache) == ""
    assert _state(cache)["sessions"][f"rd:claude:{_sha16('ask-cl-1')}"]["count"] == 50

    # Count 51 -> 51 - 1 = 50 >= 50 -> blocks again!
    refire_cl = handle_hook("claude-pre-tool", cl_call, cache_dir=cache)
    assert "ASK_USER_ENTRY_SENTINEL" in _cl_deny_reason(refire_cl)
    assert handle_hook("claude-pre-tool", cl_call, cache_dir=cache) == ""


def test_ask_user_separate_sessions_and_engines(
    tmp_path: Path, cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enforce(monkeypatch)
    ask_repo = _make_ask_user_repo(tmp_path / "ask_repo")

    # AGY session A blocks then passes; session B still blocks on first call
    a_agy = agy_pre("ask_question", _agy_ask_args(), conv="shared-id", cwd=ask_repo)
    assert "ASK_USER_ENTRY_SENTINEL" in _agy_deny_reason(handle_hook("agy-pre-tool", a_agy, cache_dir=cache))
    assert handle_hook("agy-pre-tool", a_agy, cache_dir=cache) == AGY_PRE_ALLOW

    b_agy = agy_pre("ask_question", _agy_ask_args(), conv="other-agy", cwd=ask_repo)
    assert "ASK_USER_ENTRY_SENTINEL" in _agy_deny_reason(handle_hook("agy-pre-tool", b_agy, cache_dir=cache))
    assert handle_hook("agy-pre-tool", b_agy, cache_dir=cache) == AGY_PRE_ALLOW

    # Claude with the SAME session id as AGY session A still blocks independently, and session B is independent
    a_cl = cl_pre("AskUserQuestion", _cl_ask_input(), sid="shared-id", cwd=ask_repo)
    assert "ASK_USER_ENTRY_SENTINEL" in _cl_deny_reason(handle_hook("claude-pre-tool", a_cl, cache_dir=cache))
    assert handle_hook("claude-pre-tool", a_cl, cache_dir=cache) == ""

    b_cl = cl_pre("AskUserQuestion", _cl_ask_input(), sid="other-cl", cwd=ask_repo)
    assert "ASK_USER_ENTRY_SENTINEL" in _cl_deny_reason(handle_hook("claude-pre-tool", b_cl, cache_dir=cache))
    assert handle_hook("claude-pre-tool", b_cl, cache_dir=cache) == ""


def test_ask_user_no_dict_and_dict_without_ask_user_entry(
    repo: Path, tmp_path: Path, cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enforce(monkeypatch)
    # 1. Repository with NO rule dictionary -> both clients allow quietly
    plain = make_dict_repo(tmp_path / "plain", with_marker=False, with_dict=False)
    assert handle_hook("agy-pre-tool", agy_pre("ask_question", _agy_ask_args(), conv="nd-1", cwd=plain), cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("claude-pre-tool", cl_pre("AskUserQuestion", _cl_ask_input(), sid="nd-1", cwd=plain), cache_dir=cache) == ""
    assert "edited" not in _state(cache)["sessions"][f"rd:agy:{_sha16('nd-1')}"]
    assert "edited" not in _state(cache)["sessions"][f"rd:claude:{_sha16('nd-1')}"]

    # 2. Repository WITH a rule dictionary that has NO ask_user entry yet (pre-T5 / other repos):
    # ask_question / AskUserQuestion allow quietly, and other triggers (edit_code) still enforce normally.
    assert handle_hook("agy-pre-tool", agy_pre("ask_question", _agy_ask_args(), conv="pre-t5", cwd=repo), cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("claude-pre-tool", cl_pre("AskUserQuestion", _cl_ask_input(), sid="pre-t5", cwd=repo), cache_dir=cache) == ""
    assert "EDIT_ENTRY_SENTINEL" in _agy_deny_reason(
        handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(repo), conv="pre-t5", cwd=repo), cache_dir=cache)
    )
    assert "EDIT_ENTRY_SENTINEL" in _cl_deny_reason(
        handle_hook("claude-pre-tool", cl_pre("Write", {"file_path": str(repo / "src/a.py")}, sid="pre-t5", cwd=repo), cache_dir=cache)
    )


def test_ask_user_legacy_disabled_and_observe_modes(
    tmp_path: Path, cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ask_repo = _make_ask_user_repo(tmp_path / "ask_repo")
    secret_q = "PRIVATE_QUESTION_SECRET_999"
    agy_call = agy_pre("ask_question", _agy_ask_args(secret_q), conv="mode-agy", cwd=ask_repo)
    cl_call = cl_pre("AskUserQuestion", _cl_ask_input(secret_q), sid="mode-cl", cwd=ask_repo)

    # 1. Default legacy mode -> silent, does not create state.json
    assert handle_hook("agy-pre-tool", agy_call, cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("claude-pre-tool", cl_call, cache_dir=cache) == ""
    assert not (Path(cache) / "state.json").exists()

    # 2. RULE_DICT_DISABLED=1 overrides enforce -> silent
    _enforce(monkeypatch)
    monkeypatch.setenv("RULE_DICT_DISABLED", "1")
    assert handle_hook("agy-pre-tool", agy_call, cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("claude-pre-tool", cl_call, cache_dir=cache) == ""
    assert not (Path(cache) / "state.json").exists()
    monkeypatch.delenv("RULE_DICT_DISABLED")

    # 3. Observe mode -> never blocks, logs redacted records, keeps rd: state clean
    monkeypatch.setenv("PRINCIPLE_REMINDER_MODE", "observe")
    assert handle_hook("agy-pre-tool", agy_call, cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("agy-pre-tool", agy_call, cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("claude-pre-tool", cl_call, cache_dir=cache) == ""
    assert handle_hook("claude-pre-tool", cl_call, cache_dir=cache) == ""

    sessions = _state(cache)["sessions"]
    assert f"rdobs:agy:{_sha16('mode-agy')}" in sessions
    assert f"rdobs:claude:{_sha16('mode-cl')}" in sessions
    assert not any(k.startswith("rd:") for k in sessions)

    raw_log = (Path(cache) / "observe.jsonl").read_text(encoding="utf-8")
    assert secret_q not in raw_log
    assert "Option A" not in raw_log
    lines = _observe_lines(cache)
    summary = [(ln["engine"], ln["tool"], ln["trigger"], ln["would"], ln["entries"]) for ln in lines]
    assert summary == [
        ("agy", "ask_question", "ask_user", "deny_first", ["ask_user"]),
        ("agy", "ask_question", "ask_user", "pass_fresh", ["ask_user"]),
        ("claude", "AskUserQuestion", "ask_user", "deny_first", ["ask_user"]),
        ("claude", "AskUserQuestion", "ask_user", "pass_fresh", ["ask_user"]),
    ]


def test_ask_user_ordinary_tools_stop_behavior_and_payload_variants(
    tmp_path: Path, cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enforce(monkeypatch)
    ask_repo = _make_ask_user_repo(tmp_path / "ask_repo")

    # 1. Ordinary tools stay quiet and never fire ask_user
    assert handle_hook("agy-pre-tool", agy_pre("view_file", {"AbsolutePath": str(ask_repo / "src/a.py")}, conv="ord", cwd=ask_repo), cache_dir=cache) == AGY_PRE_ALLOW
    assert handle_hook("claude-pre-tool", cl_pre("Read", {"file_path": str(ask_repo / "src/a.py")}, sid="ord", cwd=ask_repo), cache_dir=cache) == ""
    assert handle_hook("claude-pre-tool", cl_pre("Grep", {"pattern": "ask"}, sid="ord", cwd=ask_repo), cache_dir=cache) == ""

    # 2. Asking a question (block + retry pass) NEVER sets edited -> Stop stays quiet
    agy_ask = agy_pre("ask_question", _agy_ask_args(), conv="stop-agy", cwd=ask_repo)
    assert "ASK_USER_ENTRY_SENTINEL" in _agy_deny_reason(handle_hook("agy-pre-tool", agy_ask, cache_dir=cache))
    assert handle_hook("agy-pre-tool", agy_ask, cache_dir=cache) == AGY_PRE_ALLOW
    assert "edited" not in _state(cache)["sessions"][f"rd:agy:{_sha16('stop-agy')}"]
    assert handle_hook("agy-stop", agy_stop(conv="stop-agy", cwd=ask_repo), cache_dir=cache) == AGY_STOP_ALLOW

    cl_ask = cl_pre("AskUserQuestion", _cl_ask_input(), sid="stop-cl", cwd=ask_repo)
    assert "ASK_USER_ENTRY_SENTINEL" in _cl_deny_reason(handle_hook("claude-pre-tool", cl_ask, cache_dir=cache))
    assert handle_hook("claude-pre-tool", cl_ask, cache_dir=cache) == ""
    assert "edited" not in _state(cache)["sessions"][f"rd:claude:{_sha16('stop-cl')}"]
    assert handle_hook("claude-stop", cl_stop(sid="stop-cl", cwd=ask_repo), cache_dir=cache) == ""

    # 3. Asking AFTER a code edit preserves `edited` so Stop still triggers self-check
    _edit_and_pass(cache, ask_repo, conv="ed-ask-agy")
    agy_ask_ed = agy_pre("ask_question", _agy_ask_args(), conv="ed-ask-agy", cwd=ask_repo)
    assert "ASK_USER_ENTRY_SENTINEL" in _agy_deny_reason(handle_hook("agy-pre-tool", agy_ask_ed, cache_dir=cache))
    assert handle_hook("agy-pre-tool", agy_ask_ed, cache_dir=cache) == AGY_PRE_ALLOW
    stop_agy = json.loads(handle_hook("agy-stop", agy_stop(conv="ed-ask-agy", cwd=ask_repo), cache_dir=cache))
    assert stop_agy["decision"] == "continue"

    cl_w = cl_pre("Write", {"file_path": str(ask_repo / "src/a.py")}, sid="ed-ask-cl", cwd=ask_repo)
    assert _cl_deny_reason(handle_hook("claude-pre-tool", cl_w, cache_dir=cache))
    assert handle_hook("claude-pre-tool", cl_w, cache_dir=cache) == ""
    cl_ask_ed = cl_pre("AskUserQuestion", _cl_ask_input(), sid="ed-ask-cl", cwd=ask_repo)
    assert "ASK_USER_ENTRY_SENTINEL" in _cl_deny_reason(handle_hook("claude-pre-tool", cl_ask_ed, cache_dir=cache))
    assert handle_hook("claude-pre-tool", cl_ask_ed, cache_dir=cache) == ""
    stop_cl = json.loads(handle_hook("claude-stop", cl_stop(sid="ed-ask-cl", cwd=ask_repo), cache_dir=cache))
    assert stop_cl["decision"] == "block"

    # 4. AGY workspacePaths-only (no cwd) + stringified args still recognized
    ws_only = json.dumps(
        {
            "toolCall": {"id": "tc-ws", "name": "ask_question", "args": json.dumps(_agy_ask_args())},
            "conversationId": "ws-only-agy",
            "workspacePaths": [str(ask_repo)],
        }
    )
    assert "ASK_USER_ENTRY_SENTINEL" in _agy_deny_reason(handle_hook("agy-pre-tool", ws_only, cache_dir=cache))
    assert handle_hook("agy-pre-tool", ws_only, cache_dir=cache) == AGY_PRE_ALLOW


# ---------------------------------------------------------------------------
# T5: Hook rule ID expansion, time budget degradation, and latency budget
# ---------------------------------------------------------------------------


def test_hook_reminder_expands_rule_ids_across_events(
    tmp_path: Path, cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enforce(monkeypatch)
    nrepo = make_numbered_dict_repo(tmp_path / "nrepo")

    # 1. PreToolUse (AGY + Claude) expands rule IDs into full rule bodies
    agy_out = handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(nrepo), conv="num-1", cwd=nrepo), cache_dir=cache)
    agy_reason = _agy_deny_reason(agy_out)
    assert "- 第 12 条：出现计划没预料到的问题先回原计划，改计划重新过审核后才合入。" in agy_reason
    assert "- 第 57 条：任何行为改动先写计划，失败测试先于修复落地。" in agy_reason
    assert "- 第 58 条：禁止筛选或躲避合法输入让测试变绿。" in agy_reason
    assert len(agy_reason.encode("utf-8")) <= rdm.MAX_REMINDER_BYTES
    assert len(agy_reason) <= rdm.MAX_REMINDER_CHARS

    cl_out = handle_hook(
        "claude-pre-tool",
        cl_pre("Write", {"file_path": str(nrepo / "src/a.py")}, sid="num-cl-1", cwd=nrepo),
        cache_dir=cache,
    )
    cl_reason = _cl_deny_reason(cl_out)
    assert "- 第 57 条：任何行为改动先写计划，失败测试先于修复落地。" in cl_reason
    assert len(cl_reason.encode("utf-8")) <= rdm.MAX_REMINDER_BYTES
    assert len(cl_reason) <= rdm.MAX_REMINDER_CHARS

    # 2. Retry passes and marks edited -> Stop expands deliver rule IDs (1, 2)
    assert handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(nrepo), conv="num-1", cwd=nrepo), cache_dir=cache) == AGY_PRE_ALLOW
    stop_obj = json.loads(handle_hook("agy-stop", agy_stop(conv="num-1", cwd=nrepo), cache_dir=cache))
    assert stop_obj["decision"] == "continue"
    assert "- 第 1 条：动手前先读项目的总设计原则和目标模块的设计文档，全程照做。" in stop_obj["reason"]
    assert "- 第 2 条：目的、方向、逻辑步骤由使用者定。" in stop_obj["reason"]

    # 3. Claude compact expands compact_resume rule IDs (12, 13)
    comp = json.loads(handle_hook("claude-compact", cl_compact(sid="num-cl-1", cwd=nrepo), cache_dir=cache))
    ctx = comp["hookSpecificOutput"]["additionalContext"]
    assert "- 第 12 条：出现计划没预料到的问题先回原计划，改计划重新过审核后才合入。" in ctx
    assert "- 第 13 条：没有特别原因绝不引入任何锁结构。" in ctx


def test_hook_expansion_time_budget_degrades_to_ids(
    tmp_path: Path, cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enforce(monkeypatch)
    nrepo = make_numbered_dict_repo(tmp_path / "nrepo_dl")
    real_mono = time.monotonic
    calls = 0

    def _expired_mono() -> float:
        nonlocal calls
        calls += 1
        base = real_mono()
        # First call sets deadline = base + 3.5; subsequent calls jump past deadline
        return base if calls == 1 else base + 10.0

    monkeypatch.setattr(ph.time, "monotonic", _expired_mono)
    from agent_broker import rule_dict as rdm
    monkeypatch.setattr(rdm.time, "monotonic", _expired_mono)

    out = handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(nrepo), conv="dl-1", cwd=nrepo), cache_dir=cache)
    reason = _agy_deny_reason(out)
    # Still denies safely, keeps the original rule IDs, and skips reading rule bodies when time budget is gone
    assert "第 12、57、58 条" in reason
    assert "失败测试先于修复落地" not in reason


def test_hook_expansion_latency_under_20ms(
    tmp_path: Path, cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance criterion: reading 5 realistic rule files adds <= 20ms on the hook path."""
    _enforce(monkeypatch)
    # Mirror real 5-file ~60KB / 460-rule library
    files = {
        "backbone.md": "# backbone.md\n主线。\n\n" + "\n".join(f"- 第 {i} 条：主线规则{i}，保持简洁清楚。" for i in range(1, 58)) + "\n",
        "01_collaboration_and_plan.md": "# 01\n协作。\n\n" + "\n".join(f"- 第 {i} 条：协作规则{i}，" + ("说明内容" * 8) for i in range(58, 263)) + "\n",
        "02_execution_and_git.md": "# 02\n执行。\n\n" + "\n".join(f"- 第 {i} 条：执行规则{i}，" + ("执行细节" * 6) for i in range(263, 375)) + "\n",
        "03_safety_principles.md": "# 03\n安全。\n\n" + "\n".join(f"- 第 {i} 条：安全规则{i}，" + ("安全要点" * 6) for i in range(375, 426)) + "\n",
        "writing_and_glossary.md": "# 04\n写作。\n\n" + "\n".join(f"- 第 {i} 条：写作规则{i}，" + ("表达规范" * 6) for i in range(426, 462)) + "\n",
    }
    specs = [
        ("edit_code", "edit_code", "implement,test", True, True,
         "### 准备改代码\n第 1、58、263、264、375、426 条"),
    ]
    nrepo = make_numbered_dict_repo(tmp_path / "lat_num", rule_files=files, include_registry=False, specs=specs)
    orepo = make_dict_repo(tmp_path / "lat_old")

    # Warm up imports/FS cache
    handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(orepo), conv="w-old", cwd=orepo), cache_dir=cache)
    handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(nrepo), conv="w-num", cwd=nrepo), cache_dir=cache)

    old_ms: list[float] = []
    num_ms: list[float] = []
    for i in range(9):
        t0 = time.perf_counter()
        handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(orepo), conv=f"old-{i}", cwd=orepo), cache_dir=cache)
        old_ms.append((time.perf_counter() - t0) * 1000.0)

        t1 = time.perf_counter()
        out = handle_hook("agy-pre-tool", agy_pre("edit_file", _edit(nrepo), conv=f"num-{i}", cwd=nrepo), cache_dir=cache)
        num_ms.append((time.perf_counter() - t1) * 1000.0)
        assert "- 第 263 条：执行规则263" in _agy_deny_reason(out)

    delta_median = sorted(num_ms)[4] - sorted(old_ms)[4]
    assert delta_median < 20.0, f"expansion added {delta_median:.2f}ms (old={sorted(old_ms)[4]:.2f}ms, num={sorted(num_ms)[4]:.2f}ms)"




# ---------------------------------------------------------------------------
# T5 rework: realistic-scale library, every trigger point pastes every body
# ---------------------------------------------------------------------------


def _pasted_rule_ids(text: str) -> list[int]:
    return [int(m.group(1)) for m in re.finditer(r"(?m)^- 第 ([0-9]+) 条：", text)]


def test_realistic_library_hook_pastes_every_body(
    tmp_path: Path, cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enforce(monkeypatch)
    repo = make_realistic_dict_repo(tmp_path / "real_repo")

    # 1. edit_code -> 34 bodies
    edit = agy_pre("edit_file", _edit(repo), conv="r-edit", cwd=repo)
    reason = _agy_deny_reason(handle_hook("agy-pre-tool", edit, cache_dir=cache))
    assert len(_pasted_rule_ids(reason)) == 34
    assert "（见" not in reason

    # 2. dispatch -> 46 bodies
    create = {"ServerName": "agent-broker", "ToolName": "create_task",
              "Arguments": json.dumps({"role": "implement", "workdir": str(repo / "src"), "prompt": "x"})}
    reason = _agy_deny_reason(handle_hook("agy-pre-tool", agy_pre("call_mcp_tool", create, conv="r-disp", cwd=repo), cache_dir=cache))
    assert len(_pasted_rule_ids(reason)) == 46

    # 3. ask_user -> 44 bodies
    reason = _agy_deny_reason(handle_hook("agy-pre-tool", agy_pre("ask_question", _agy_ask_args(), conv="r-ask", cwd=repo), cache_dir=cache))
    assert len(_pasted_rule_ids(reason)) == 44

    # 4. stop_after_edit (deliver + writing) -> 33 + 49 = 82 bodies
    handle_hook("agy-pre-tool", edit, cache_dir=cache)
    assert handle_hook("agy-pre-tool", edit, cache_dir=cache) == AGY_PRE_ALLOW
    stop_obj = json.loads(handle_hook("agy-stop", agy_stop(conv="r-edit", cwd=repo), cache_dir=cache))
    assert len(_pasted_rule_ids(stop_obj["reason"])) == 82

    # 5. git_commit_push -> 17 bodies
    commit = agy_pre("run_command", {"CommandLine": 'git commit -m "fix"', "Cwd": str(repo)}, conv="r-commit", cwd=repo)
    reason = _agy_deny_reason(handle_hook("agy-pre-tool", commit, cache_dir=cache))
    assert len(_pasted_rule_ids(reason)) == 17

    # 6. compact_resume -> 19 bodies
    comp = json.loads(handle_hook("claude-compact", cl_compact(sid="r-cl-1", cwd=repo), cache_dir=cache))
    ctx = comp["hookSpecificOutput"]["additionalContext"]
    assert len(_pasted_rule_ids(ctx)) == 19

    # 7. rejected commands: the violated rule's body comes first
    stash = agy_pre("run_command", {"CommandLine": "git stash"}, conv="r-stash", cwd=repo)
    reason = _agy_deny_reason(handle_hook("agy-pre-tool", stash, cache_dir=cache))
    assert len(_pasted_rule_ids(reason)) == 43
    assert _pasted_rule_ids(reason)[0] == 170

    kill = cl_pre("Bash", {"command": "pkill -f mkt_archiverd"}, sid="r-kill", cwd=repo)
    reason = _cl_deny_reason(handle_hook("claude-pre-tool", kill, cache_dir=cache))
    assert len(_pasted_rule_ids(reason)) == 63
    assert _pasted_rule_ids(reason)[0] == 200

    rm = agy_pre("run_command", {"CommandLine": 'rm -rf "$DIR"/x'}, conv="r-rm", cwd=repo)
    reason = _agy_deny_reason(handle_hook("agy-pre-tool", rm, cache_dir=cache))
    assert len(_pasted_rule_ids(reason)) == 13
    assert _pasted_rule_ids(reason)[0] == 5

    co = cl_pre("Bash", {"command": 'git commit -m "Co-Authored-By: X <x@y>"'}, sid="r-co", cwd=repo)
    reason = _cl_deny_reason(handle_hook("claude-pre-tool", co, cache_dir=cache))
    assert len(_pasted_rule_ids(reason)) == 17
    assert _pasted_rule_ids(reason)[0] == 480


def test_denied_command_pastes_violated_rule_first(
    tmp_path: Path, cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enforce(monkeypatch)
    repo = make_realistic_dict_repo(tmp_path / "deny_repo")
    stash = agy_pre("run_command", {"CommandLine": "git stash"}, conv="d-1", cwd=repo)
    reason = _agy_deny_reason(handle_hook("agy-pre-tool", stash, cache_dir=cache))
    ids = _pasted_rule_ids(reason)
    assert ids[0] == 170, "the violated rule must come first"
    # the rest keeps the entry's own order
    assert ids[1:] == sorted(ids[1:])



def test_deny_without_rule_field_keeps_entry_order(
    tmp_path: Path, cache: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enforce(monkeypatch)
    repo = make_realistic_dict_repo(tmp_path / "norule_repo", with_rule_field=False)
    stash = agy_pre("run_command", {"CommandLine": "git stash"}, conv="n-1", cwd=repo)
    reason = _agy_deny_reason(handle_hook("agy-pre-tool", stash, cache_dir=cache))
    ids = _pasted_rule_ids(reason)
    assert len(ids) == 43
    # No violated-rule field -> the entry's own order is kept, nothing raises
    assert ids == sorted(ids)
