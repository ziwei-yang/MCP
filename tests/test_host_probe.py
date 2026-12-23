"""真实宿主长度检查的准备脚本与判定脚本的测试（T5 返修补做的准备部分）。

覆盖三件事：
1. 理由文本的构造：头记号、中文正文、尾记号，长度和字节上限都对。
2. 准备脚本：在临时目录里建 git 仓和工作区级 hook 配置，不碰两份全局配置。
3. 判定脚本：会话记录里完整送到、被截短、被转存成文件只留路径、完全没有，四种情况。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_broker import host_probe as hp


# --------------------------------------------------------------------------
# 1. 理由文本
# --------------------------------------------------------------------------


@pytest.mark.parametrize("chars", [2000, 7300, 9500])
def test_reason_has_head_body_tail_and_expected_size(chars: int) -> None:
    reason = hp.build_reason(chars)
    assert reason.startswith(hp.head_marker(chars))
    assert reason.endswith(hp.tail_marker(chars))
    body = reason[len(hp.head_marker(chars)) : len(reason) - len(hp.tail_marker(chars))]
    assert len(body) == hp.body_length(chars)
    assert len(reason) == chars
    assert len(reason.encode("utf-8")) <= hp.MAX_REASON_BYTES


def test_reason_body_is_numbered_chinese_lines() -> None:
    reason = hp.build_reason(2000)
    body = reason[len(hp.head_marker(2000)) : len(reason) - len(hp.tail_marker(2000))]
    units = [body[i : i + hp.LINE_CHARS] for i in range(0, len(body) - hp.LINE_CHARS + 1, hp.LINE_CHARS)]
    full = [u for u in units if len(u) == hp.LINE_CHARS]
    assert len(full) == hp.body_length(2000) // hp.LINE_CHARS
    assert full[0] == "0000|" + hp.BODY_FILLER_CN + hp.BODY_FILLER_EN
    assert full[-1].startswith("%04d|" % (len(full) - 1))
    assert hp.BODY_FILLER_CN in full[0]


def test_reason_markers_are_unique_to_the_probe() -> None:
    assert hp.TRIGGER in hp.PROMPT
    assert "HOSTPROBE-HEAD" in hp.head_marker(100)
    assert "HOSTPROBE-TAIL" in hp.tail_marker(100)
    assert hp.head_marker(100) != hp.head_marker(200)


# --------------------------------------------------------------------------
# 2. 准备脚本
# --------------------------------------------------------------------------


def test_prepare_creates_one_git_repo_per_tier(tmp_path: Path) -> None:
    tiers = hp.prepare(root=tmp_path / "root")
    assert [t.chars for t in tiers] == [2000, 7300, 9500]
    for tier in tiers:
        assert tier.repo.is_dir()
        assert (tier.repo / ".git").exists()
        assert (tier.repo / ".claude" / "settings.json").is_file()
        assert (tier.repo / ".agents" / "hooks.json").is_file()
        assert (tier.repo / ".hostcheck" / "hook.py").is_file()
        assert (tier.repo / ".hostcheck" / "reason.txt").read_text(encoding="utf-8") == hp.build_reason(tier.chars)
        assert tier.reason_bytes <= hp.MAX_REASON_BYTES


def test_prepare_writes_valid_host_configs(tmp_path: Path) -> None:
    tier = hp.prepare(root=tmp_path / "root")[0]
    claude = json.loads((tier.repo / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert "PreToolUse" in claude["hooks"]
    assert "Stop" in claude["hooks"]
    agy = json.loads((tier.repo / ".agents" / "hooks.json").read_text(encoding="utf-8"))
    names = list(agy.keys())
    assert len(names) == 1
    assert "PreToolUse" in agy[names[0]]
    assert "Stop" in agy[names[0]]
    # 两个宿主的 hook 命令都要指向临时仓里那个脚本，不能指向全局配置
    for cmd in (
        claude["hooks"]["PreToolUse"][0]["hooks"][0]["command"],
        claude["hooks"]["Stop"][0]["hooks"][0]["command"],
        agy[names[0]]["PreToolUse"][0]["hooks"][0]["command"],
        agy[names[0]]["Stop"][0]["command"],
    ):
        assert str(tier.repo) in cmd
        assert ".claude/settings.json" not in cmd
        assert ".gemini/config/hooks.json" not in cmd


def test_prepare_never_writes_outside_the_given_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    hp.prepare(root=root)
    written = {p.resolve() for p in root.rglob("*") if p.is_file()}
    assert written
    for path in written:
        assert root.resolve() in path.parents


def test_prepare_output_mentions_the_commands_to_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    hp.prepare(root=tmp_path / "root")
    out = capsys.readouterr().out
    assert "claude" in out
    assert "agy" in out
    assert hp.TRIGGER in out
    assert str((tmp_path / "root").resolve()) in out
    # Claude Code 的那条命令要显式带上项目里那份配置（文件夹没被信任时也能用）
    assert "--settings" in out
    assert ".claude/settings.json" in out


# --------------------------------------------------------------------------
# 3. hook 脚本的行为
# --------------------------------------------------------------------------


def _run_hook(tier: hp.PreparedTier, host: str, payload: dict, extra: list[str] | None = None) -> str:
    hook = tier.repo / ".hostcheck" / "hook.py"
    cmd = [sys.executable, "-B", str(hook), "--host", host, "--chars", str(tier.chars)]
    if extra:
        cmd.extend(extra)
    res = subprocess.run(cmd, input=json.dumps(payload), text=True, capture_output=True, check=False)
    assert res.returncode == 0, res.stderr
    return res.stdout


def test_claude_hook_denies_the_trigger_command_with_the_full_reason(tmp_path: Path) -> None:
    tier = hp.prepare(root=tmp_path / "root")[0]
    out = _run_hook(
        tier,
        "claude",
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": f"echo {hp.TRIGGER}"}},
    )
    obj = json.loads(out)
    reason = obj["hookSpecificOutput"]["permissionDecisionReason"]
    assert obj["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert reason == hp.build_reason(tier.chars)


def test_agy_hook_denies_the_trigger_command_with_the_full_reason(tmp_path: Path) -> None:
    tier = hp.prepare(root=tmp_path / "root")[0]
    out = _run_hook(
        tier,
        "agy",
        {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": f"echo {hp.TRIGGER}"}}},
    )
    obj = json.loads(out)
    assert obj["decision"] == "deny"
    assert obj["reason"] == hp.build_reason(tier.chars)


def test_hook_allows_other_commands(tmp_path: Path) -> None:
    tier = hp.prepare(root=tmp_path / "root")[0]
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}}
    assert _run_hook(tier, "claude", payload).strip() == ""
    agy_out = _run_hook(
        tier, "agy", {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}
    )
    assert json.loads(agy_out)["decision"] == "allow"


def test_stop_hook_fires_only_once(tmp_path: Path) -> None:
    tier = hp.prepare(root=tmp_path / "root")[0]
    stop = {"hook_event_name": "Stop", "stop_hook_active": False}
    first = json.loads(_run_hook(tier, "claude", stop))
    assert first["decision"] == "block"
    assert first["reason"] == hp.build_reason(tier.chars)
    second_raw = _run_hook(tier, "claude", stop)
    second = json.loads(second_raw) if second_raw.strip() else {}
    assert "decision" not in second or second["decision"] != "block"


def test_agy_stop_hook_uses_continue_and_fires_once(tmp_path: Path) -> None:
    tier = hp.prepare(root=tmp_path / "root")[0]
    stop = {"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL"}
    first = json.loads(_run_hook(tier, "agy", stop))
    assert first["decision"] == "continue"
    assert first["reason"] == hp.build_reason(tier.chars)
    second = json.loads(_run_hook(tier, "agy", stop))
    assert second["decision"] == "allow"


# --------------------------------------------------------------------------
# 4. 判定脚本
# --------------------------------------------------------------------------


def _write_transcript(path: Path, chunks: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for chunk in chunks:
            fh.write(json.dumps({"type": "api-request-blob", "content": chunk}, ensure_ascii=False) + "\n")
    return path


def test_judge_reports_complete_transcript(tmp_path: Path) -> None:
    reason = hp.build_reason(2000)
    path = _write_transcript(tmp_path / "claude" / "s.jsonl", [reason])
    verdict = hp.judge(path, 2000)
    assert verdict.complete
    assert not verdict.truncated
    assert verdict.conclusion() == "完整送到"
    assert verdict.body_chars == hp.body_length(2000)


def test_judge_reports_truncated_transcript(tmp_path: Path) -> None:
    reason = hp.build_reason(2000)
    cut = reason[: len(hp.head_marker(2000)) + 1000]
    path = _write_transcript(tmp_path / "claude" / "s.jsonl", [cut])
    verdict = hp.judge(path, 2000)
    assert verdict.truncated
    assert not verdict.complete
    assert verdict.conclusion() == "被截短到 1000 个字符"
    assert verdict.body_chars == 1000


def test_judge_reports_transcript_that_only_has_a_file_path(tmp_path: Path) -> None:
    reason = hp.build_reason(2000)
    stored = tmp_path / "session" / "blockingError"
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_text(reason, encoding="utf-8")
    path = _write_transcript(tmp_path / "claude" / "s.jsonl", [f"output too long, see {stored}"])
    verdict = hp.judge(path, 2000)
    assert not verdict.complete
    assert not verdict.truncated
    assert verdict.conclusion() == "没找到"
    assert verdict.stored_file == str(stored)
    assert "blockingError" in verdict.render()


def test_judge_reports_transcript_without_the_reason(tmp_path: Path) -> None:
    path = _write_transcript(tmp_path / "claude" / "s.jsonl", ["跟这次检查没关系的一段话"])
    verdict = hp.judge(path, 2000)
    assert verdict.conclusion() == "没找到"
    assert verdict.head_count == 0
    assert verdict.tail_count == 0


def test_judge_finds_the_newest_file_when_given_a_directory(tmp_path: Path) -> None:
    reason = hp.build_reason(7300)
    older = _write_transcript(tmp_path / "proj" / "old.jsonl", [reason])
    newer = _write_transcript(tmp_path / "proj" / "new.jsonl", [reason])
    os.utime(older, (1, 1))
    verdict = hp.judge(tmp_path / "proj", 7300)
    assert verdict.transcript == newer


def test_judge_renders_the_three_conclusions(tmp_path: Path) -> None:
    reason = hp.build_reason(2000)
    full = _write_transcript(tmp_path / "a.jsonl", [reason])
    cut = _write_transcript(tmp_path / "b.jsonl", [reason[: len(hp.head_marker(2000)) + 1000]])
    empty = _write_transcript(tmp_path / "c.jsonl", ["nothing here"])
    assert hp.judge(full, 2000).render().rstrip().splitlines()[-1] == "结论: 完整送到"
    assert hp.judge(cut, 2000).render().rstrip().splitlines()[-1] == "结论: 被截短到 1000 个字符"
    assert hp.judge(empty, 2000).render().rstrip().splitlines()[-1] == "结论: 没找到"


def test_judge_infers_expected_length_from_the_marker(tmp_path: Path) -> None:
    reason = hp.build_reason(7300)
    path = _write_transcript(tmp_path / "s.jsonl", [reason])
    verdict = hp.judge(path, None)
    assert verdict.expected_chars == 7300
    assert verdict.complete


# --------------------------------------------------------------------------
# 5. 守卫
# --------------------------------------------------------------------------


def test_module_source_has_no_hardcoded_home_directory() -> None:
    src = Path(hp.__file__).read_text(encoding="utf-8")
    assert "/Users/" not in src
    assert "/home/" not in src


def test_module_source_has_no_specific_repository_names() -> None:
    src = Path(hp.__file__).read_text(encoding="utf-8")
    for forbidden in ("hft_zwy", "websocket_pb", "01_shared_headers", "05_design_principles"):
        assert forbidden not in src
