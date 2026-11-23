"""Unit tests for progress title derivation, NDJSON pretty formatting, log tailing, and CLI tail --pretty."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_broker.progress import (
    IncrementalLogTailer,
    derive_task_title,
    extract_latest_progress,
    format_event_pretty,
)


# --- derive_task_title ---


def test_derive_task_title_empty_and_none() -> None:
    assert derive_task_title(None) == "(untitled)"
    assert derive_task_title("") == "(untitled)"
    assert derive_task_title("   \n\t\n  --- \n###  ") == "(untitled)"


def test_derive_task_title_strips_markdown_and_collapses_whitespace() -> None:
    prompt = "\n\n  ###  - *  Add   live   progress\tstreaming \nMore details on line 2\n"
    assert derive_task_title(prompt) == "Add live progress streaming"


def test_derive_task_title_truncates_with_ellipsis() -> None:
    long_line = "# " + "Implement a very comprehensive multi-engine progress streaming pipeline for workers"
    title = derive_task_title(long_line, max_len=30)
    assert len(title) <= 30
    assert title.endswith("…")
    assert title.startswith("Implement a very")


def test_derive_task_title_skips_boilerplate_lines() -> None:
    prompt_zh = (
        "注意：沙盒禁止讀取工作目錄以外的路徑，請勿修改外部檔案\n"
        "優化子代理 tmux 狀態列格式\n"
        "更多細節..."
    )
    assert derive_task_title(prompt_zh) == "優化子代理 tmux 狀態列格式"

    prompt_en = (
        "Note: Do not touch production configs.\n"
        "WARNING: sandbox enabled\n"
        "IMPORTANT: read carefully\n"
        "Do not run git push\n"
        "===\n"
        "### Fix agy tool_info argument parsing\n"
        "Extra details"
    )
    assert derive_task_title(prompt_en) == "Fix agy tool_info argument parsing"

    # All lines match boilerplate -> fall back to line 1
    only_boilerplate = "Note: single boilerplate line only\nWarning: another warning"
    assert derive_task_title(only_boilerplate) == "Note: single boilerplate line only"


# --- format_event_pretty: agy ---


def test_format_event_pretty_agy_events() -> None:
    assert (
        format_event_pretty(json.dumps({"event": "init", "init": {"model": "gemini-3.8-flash"}}))
        == "init model=gemini-3.8-flash"
    )
    assert (
        format_event_pretty(
            json.dumps(
                {
                    "event": "step_update",
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "tool_name": "read_file",
                    "tool_args": {"Path": "/repo/src/agent_broker/cli.py"},
                }
            )
        )
        == "tool: read_file agent_broker/cli.py"
    )
    assert (
        format_event_pretty(
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "state": "ACTIVE",
                        "tool_name": "write_file",
                        "tool_args": {"Path": "/repo/src/agent_broker/progress.py"},
                    },
                }
            )
        )
        == "tool: write_file agent_broker/progress.py"
    )
    assert (
        format_event_pretty(
            json.dumps(
                {
                    "event": "step_update",
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "tool_name": "edit_file",
                    "tool_args": {"Path": "/repo/src/agent_broker/runner.py"},
                }
            )
        )
        == "tool: edit_file agent_broker/runner.py"
    )
    cmd_line = "pytest -v tests/test_progress.py && echo " + ("x" * 80)
    pretty_cmd = format_event_pretty(
        json.dumps(
            {
                "event": "step_update",
                "step_type": "tool",
                "state": "ACTIVE",
                "tool_name": "run_command",
                "tool_args": {"CommandLine": cmd_line},
            }
        )
    )
    assert pretty_cmd is not None
    assert pretty_cmd.startswith("tool: run_command pytest -v tests/test_progress.py")
    assert pretty_cmd.endswith("…")

    assert (
        format_event_pretty(
            json.dumps(
                {
                    "event": "step_update",
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "tool_name": "search_web",
                }
            )
        )
        == "tool: search_web"
    )
    # Non-ACTIVE tool step is skipped
    assert (
        format_event_pretty(
            json.dumps(
                {
                    "event": "step_update",
                    "step_type": "tool",
                    "state": "DONE",
                    "tool_name": "read_file",
                }
            )
        )
        is None
    )
    assert (
        format_event_pretty(
            json.dumps(
                {
                    "event": "step_update",
                    "step_type": "agent_response",
                    "state": "DONE",
                    "duration_s": 2.34,
                }
            )
        )
        == "thinking/response (2.3s)"
    )
    assert (
        format_event_pretty(json.dumps({"event": "result", "result": {"status": "SUCCESS"}}))
        == "result status=SUCCESS"
    )


def test_format_event_pretty_agy_tool_info_parameters() -> None:
    assert (
        format_event_pretty(
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "state": "ACTIVE",
                        "tool_name": "edit_file",
                        "tool_info": {
                            "name": "edit_file",
                            "parameters": {"Path": "/repo/src/agent_broker/tmux_status.py"},
                        },
                    },
                }
            )
        )
        == "tool: edit_file agent_broker/tmux_status.py"
    )
    assert (
        format_event_pretty(
            json.dumps(
                {
                    "event": "step_update",
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "tool_info": {
                        "name": "run_command",
                        "parameters": {"CommandLine": "pytest -v"},
                    },
                }
            )
        )
        == "tool: run_command pytest -v"
    )
    assert (
        format_event_pretty(
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "state": "ACTIVE",
                        "tool_name": "edit_file",
                        "tool_info": {
                            "parameters": {"Path": "tmux_status.py"},
                        },
                    },
                }
            )
        )
        == "tool: edit_file tmux_status.py"
    )


# --- format_event_pretty: claude ---


def test_format_event_pretty_claude_events() -> None:
    assert (
        format_event_pretty(json.dumps({"type": "system", "subtype": "init", "model": "claude-sonnet-5-5"}))
        == "init model=claude-sonnet-5-5"
    )
    assert (
        format_event_pretty(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "text", "text": "Let me inspect the file."},
                            {
                                "type": "tool_use",
                                "name": "Read",
                                "input": {"file_path": "/workspace/src/agent_broker/runner.py"},
                            },
                        ]
                    },
                }
            )
        )
        == "tool: Read agent_broker/runner.py"
    )
    assert (
        format_event_pretty(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "Bash",
                                "input": {"command": "pytest -q tests/"},
                            }
                        ]
                    },
                }
            )
        )
        == "tool: Bash pytest -q tests/"
    )
    assert (
        format_event_pretty(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "tool_use", "name": "Grep", "input": {"pattern": "run_turn"}}
                        ]
                    },
                }
            )
        )
        == "tool: Grep run_turn"
    )
    # Assistant text-only message returns None
    assert (
        format_event_pretty(
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "hello"}]}})
        )
        is None
    )
    assert (
        format_event_pretty(json.dumps({"type": "result", "is_error": False}))
        == "result is_error=False"
    )
    assert (
        format_event_pretty(json.dumps({"type": "result", "is_error": True}))
        == "result is_error=True"
    )


# --- format_event_pretty: codex & malformed ---


def test_format_event_pretty_codex_events() -> None:
    assert format_event_pretty(json.dumps({"type": "thread.started", "thread_id": "th_1"})) == "thread started"
    assert (
        format_event_pretty(
            json.dumps(
                {
                    "type": "item.started",
                    "item": {"type": "command_execution", "command": "git status --short"},
                }
            )
        )
        == "cmd: git status --short"
    )
    assert (
        format_event_pretty(
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "command_execution", "command": "pytest", "exit_code": 0},
                }
            )
        )
        == "cmd done (exit=0): pytest"
    )
    assert (
        format_event_pretty(
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "type": "file_change",
                        "status": "completed",
                        "changes": [{"path": "/repo/src/agent_broker/cli.py", "kind": "update"}],
                    },
                }
            )
        )
        == "file_change (completed): agent_broker/cli.py"
    )
    long_msg = "Implemented everything cleanly " + ("details " * 20)
    pretty_msg = format_event_pretty(
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": long_msg}})
    )
    assert pretty_msg is not None
    assert pretty_msg.startswith("agent: Implemented everything cleanly")
    assert pretty_msg.endswith("…")
    assert len(pretty_msg) <= len("agent: ") + 80

    assert format_event_pretty(json.dumps({"type": "turn.completed"})) == "turn completed"
    assert (
        format_event_pretty(json.dumps({"type": "turn.failed", "error": {"message": "rate limit hit"}}))
        == "turn failed: rate limit hit"
    )
    assert (
        format_event_pretty(json.dumps({"type": "error", "message": "connection reset"}))
        == "error: connection reset"
    )


def test_format_event_pretty_malformed_and_irrelevant() -> None:
    assert format_event_pretty("") is None
    assert format_event_pretty("not json at all") is None
    assert format_event_pretty("{broken json") is None
    assert format_event_pretty("[1, 2, 3]") is None
    assert format_event_pretty(json.dumps({"unrelated": True})) is None


# --- IncrementalLogTailer ---


def test_incremental_log_tailer_appends_partial_lines_and_dedup(tmp_path: Path) -> None:
    log_file = tmp_path / "t-abc1234567_t1_a-1.log"
    tailer = IncrementalLogTailer(log_file)

    # Missing file -> empty
    assert tailer.poll() == []

    ev_init = json.dumps({"event": "init", "init": {"model": "gemini-3.8-flash"}})
    ev_read = json.dumps(
        {
            "event": "step_update",
            "step_type": "tool",
            "state": "ACTIVE",
            "tool_name": "read_file",
            "tool_args": {"Path": "/repo/src/a.py"},
        }
    )
    ev_res = json.dumps({"event": "result", "result": {"status": "SUCCESS"}})

    # Write init + duplicate read + partial result line (no trailing newline)
    half = len(ev_res) // 2
    with open(log_file, "w", encoding="utf-8") as f:
        f.write(ev_init + "\n")
        f.write(ev_read + "\n")
        f.write(ev_read + "\n")  # consecutive duplicate -> deduplicated!
        f.write(ev_res[:half])

    batch1 = tailer.poll()
    assert batch1 == ["init model=gemini-3.8-flash", "tool: read_file src/a.py"]
    assert tailer.partial == ev_res[:half]

    # Polling again with no new data yields nothing
    assert tailer.poll() == []

    # Finish the partial line + append another duplicate of ev_res
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(ev_res[half:] + "\n")
        f.write(ev_res + "\n")

    batch2 = tailer.poll()
    assert batch2 == ["result status=SUCCESS"]
    assert tailer.partial == ""


# --- extract_latest_progress ---


def test_extract_latest_progress(tmp_path: Path) -> None:
    missing = tmp_path / "missing.log"
    assert extract_latest_progress(missing) is None

    log_file = tmp_path / "worker.log"
    lines = [
        json.dumps({"type": "thread.started"}),
        json.dumps({"type": "item.started", "item": {"type": "command_execution", "command": "ls -la"}}),
        "some non-json trailing noise",
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "All checks passed"}}),
        "{truncated",
    ]
    log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert extract_latest_progress(log_file) == "agent: All checks passed"

    # Also test small max_tail_bytes window slicing
    assert extract_latest_progress(log_file, max_tail_bytes=200) == "agent: All checks passed"


# --- CLI tail --pretty & watch ---


def test_cli_tail_pretty(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_broker import cli as broker_cli

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    tid = "t-abc1234567"
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True)
    stdout_log = log_dir / f"{tid}_t1_a-1111111111.log"
    stderr_log = log_dir / f"{tid}_t1_a-1111111111.err.log"
    stdout_log.write_text(
        "\n".join(
            [
                json.dumps({"type": "system", "subtype": "init", "model": "claude-sonnet-5-5"}),
                "noisy non-json line",
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "content": [
                                {
                                    "type": "tool_use",
                                    "name": "Edit",
                                    "input": {"file_path": "/repo/src/agent_broker/cli.py"},
                                }
                            ]
                        },
                    }
                ),
                json.dumps({"type": "result", "is_error": False}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    stderr_log.write_text("stderr noise\n", encoding="utf-8")

    fake_db = SimpleNamespace(
        get_task_and_turn=lambda task_id: (
            {
                "task_id": task_id,
                "role": "implement",
                "worker_id": "opus_acc01",
                "model_id": "claude-sonnet-5-5",
            },
            {
                "turn_id": 1,
                "prompt": "### Implement tail --pretty mode\nDetailed instructions here.",
                "active_attempt_id": None,
            },
        )
    )
    fake_svc = SimpleNamespace(state_dir=tmp_path, db=fake_db)

    with patch.object(broker_cli, "BrokerService", return_value=fake_svc):
        rc = broker_cli.main(["tail", tid, "--pretty"])

    assert rc == 0
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert len(lines) == 4
    assert tid in lines[0]
    assert "role=implement" in lines[0]
    assert "opus_acc01" in lines[0]
    assert "claude-sonnet-5-5" in lines[0]
    assert "Implement tail --pretty mode" in lines[0]
    assert lines[1] == "init model=claude-sonnet-5-5"
    assert lines[2] == "tool: Edit agent_broker/cli.py"
    assert lines[3] == "result is_error=False"


def test_cli_watch_displays_title_and_latest_progress(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_broker import cli as broker_cli

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    tid = "t-abc1234567"
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True)
    (log_dir / f"{tid}_t1_a-2222222222.log").write_text(
        json.dumps({"event": "init", "init": {"model": "gemini-3.8-flash"}})
        + "\n"
        + json.dumps(
            {
                "event": "step_update",
                "step_type": "tool",
                "state": "ACTIVE",
                "tool_name": "run_command",
                "tool_args": {"CommandLine": "pytest -q"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    fake_db = SimpleNamespace(
        list_tasks=lambda limit=20: [
            {
                "task_id": tid,
                "latest_turn_id": 1,
                "role": "implement",
                "latest_turn_status": "running",
                "apply_status": "none",
                "worker_id": "neo_acc01",
            }
        ],
        get_task_and_turn=lambda task_id: (
            {
                "task_id": task_id,
                "role": "implement",
                "worker_id": "neo_acc01",
                "model_id": "gemini-3.8-flash",
            },
            {
                "turn_id": 1,
                "prompt": "## Refactor runner progress output\nBody",
                "active_attempt_id": None,
            },
        ),
    )
    fake_svc = SimpleNamespace(state_dir=tmp_path, db=fake_db)

    with (
        patch.object(broker_cli, "BrokerService", return_value=fake_svc),
        patch.object(broker_cli.time, "sleep", side_effect=KeyboardInterrupt),
    ):
        rc = broker_cli.main(["watch", "--interval", "0.1"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "Refactor runner progress output" in out
    assert "model=gemini-3.8-flash" in out
    assert "tool: run_command pytest -q" in out


def test_format_event_pretty_overflow_and_non_finite_duration() -> None:
    huge_int = int("9" * 401)
    line_401 = (
        '{"event": "step_update", "step_type": "agent_response", "state": "DONE", "duration_s": '
        + str(huge_int)
        + "}"
    )
    assert format_event_pretty(line_401) == "thinking/response"

    line_401_ms = (
        '{"event": "step_update", "step_type": "agent_response", "state": "DONE", "duration_ms": '
        + str(huge_int)
        + "}"
    )
    assert format_event_pretty(line_401_ms) == "thinking/response"

    for bad_dur in ("NaN", "Infinity", "-Infinity", "-5.0", "true"):
        line_bad = (
            '{"event": "step_update", "step_type": "agent_response", "state": "DONE", "duration_s": '
            + bad_dur
            + "}"
        )
        assert format_event_pretty(line_bad) == "thinking/response"


def test_sanitize_ansi_and_control_characters() -> None:
    # Title with ANSI CSI, OSC (BEL & ST), and ASCII control chars
    dirty_prompt = "\x1b[31m### \x1b]0;pwned\x07Fix\x00 \x1b]52;c;YWJj\x1b\\auth\x07 bug\x1b[0m\x7f\nline 2"
    title = derive_task_title(dirty_prompt)
    assert title == "Fix auth bug"
    assert "\x1b" not in title
    assert "\x07" not in title
    assert "\x00" not in title
    assert "\x7f" not in title

    # Progress event with ANSI CSI/OSC and control chars
    dirty_ev = json.dumps(
        {
            "type": "item.completed",
            "item": {
                "type": "agent_message",
                "text": "\x1b[2J\x1b[H\x1b]0;evil\x07Done\x00 checking\x1b[32m OK\x1b[0m\x7f",
            },
        }
    )
    pretty = format_event_pretty(dirty_ev)
    assert pretty == "agent: Done checking OK"
    assert "\x1b" not in pretty
    assert "\x07" not in pretty
    assert "\x00" not in pretty
    assert "\x7f" not in pretty


def test_sanitize_extended_csi_charset_c1_and_control_strings() -> None:
    # Private-param CSI (ESC[>0c), charset designator (ESC(B), 8-bit C1 CSI (\x9b31m, \x9b2J),
    # 8-bit OSC (\x9d...\x9c), DCS/APC (\x1bP...\x1b\\, \x1b_...\x1b\\), and leftover C1 (\x80-\x9f)
    dirty_title_prompt = (
        "\x1b[>0c\x1b(B### \x9b31mClean\x9b2J "
        "\x9d0;evil\x9c\x1bPdcs\x1b\\\x1b_apc\x1b\\title\x80\x9ftext\nBody"
    )
    title = derive_task_title(dirty_title_prompt)
    assert title == "Clean titletext"
    for ch in title:
        assert not (0x00 <= ord(ch) <= 0x1F or 0x7F <= ord(ch) <= 0x9F)

    dirty_event = json.dumps(
        {
            "type": "item.completed",
            "item": {
                "type": "agent_message",
                "text": (
                    "\x1b[>0c\x1b(B\x9b31mSafe\x9b2J "
                    "\x1bXsos\x1b\\\x1b^pm\x1b\\\x9d0;t\x9cmsg\x80\x9f"
                ),
            },
        }
    )
    pretty = format_event_pretty(dirty_event)
    assert pretty == "agent: Safe msg"
    for ch in pretty:
        assert not (0x00 <= ord(ch) <= 0x1F or 0x7F <= ord(ch) <= 0x9F)


def test_derive_task_title_strips_multiline_osc_and_c1_nel_and_all_8bit_ctrl_strings() -> None:
    # 1. OSC string containing \x85 and \n must be stripped whole before line selection
    osc_prompt = "\x1b]0;secret\x85hidden\npayload\x07### Visible Title\nSecond line"
    assert derive_task_title(osc_prompt) == "Visible Title"

    # 2. C1 NEL (\x85) inside title is stripped (not treated as line break)
    assert derive_task_title("Clean\x85Title\nSecond line") == "CleanTitle"

    # 3. All 8-bit control-string introducers (\x90 DCS, \x98 SOS, \x9d OSC, \x9e PM, \x9f APC)
    # terminated by 8-bit ST (\x9c) or 7-bit ST (\x1b\\), including multiline payloads
    all_8bit_prompt = (
        "\x90dcs\npayload\x9c"
        "\x98sos\x85payload\x1b\\"
        "\x9d0;osc\npayload\x9c"
        "\x9epm\npayload\x1b\\"
        "\x9fapc\x85payload\x9c"
        "### Real Title\nIgnored body"
    )
    assert derive_task_title(all_8bit_prompt) == "Real Title"

    all_8bit_ev = json.dumps(
        {
            "type": "item.completed",
            "item": {
                "type": "agent_message",
                "text": (
                    "\x90dcs\x9c\x98sos\x1b\\\x9d0;osc\x9c\x9epm\x1b\\\x9fapc\x9c"
                    "Clean\x85Msg"
                ),
            },
        }
    )
    assert format_event_pretty(all_8bit_ev) == "agent: CleanMsg"


def test_incremental_tailer_and_extract_handle_u2028_inside_json(tmp_path: Path) -> None:
    log_file = tmp_path / "u2028.log"
    # Raw U+2028 and U+2029 embedded directly inside a valid JSON string
    raw_line = (
        '{"type": "item.completed", "item": {"type": "agent_message", "text": "partA\u2028partB\u2029partC"}}\n'
    )
    log_file.write_text(raw_line, encoding="utf-8")

    tailer = IncrementalLogTailer(log_file)
    assert tailer.poll() == ["agent: partA partB partC"]
    assert extract_latest_progress(log_file) == "agent: partA partB partC"


def test_incremental_tailer_chunk_and_partial_bounds(tmp_path: Path) -> None:
    log_file = tmp_path / "bounded.log"
    ev1 = json.dumps({"event": "init", "init": {"model": "gemini-3.8-flash"}}) + "\n"
    ev2 = json.dumps({"event": "result", "result": {"status": "SUCCESS"}}) + "\n"
    oversized_prefix = '{"noise": "' + ("A" * 500)
    oversized_end = '"}' + "\n"

    # 1. Bound each poll() read to max_chunk_bytes
    log_file.write_text(ev1 + ev2, encoding="utf-8")
    t_chunk = IncrementalLogTailer(log_file, max_chunk_bytes=20)
    first = t_chunk.poll()
    assert t_chunk.offset == 20
    assert first == []
    rest = t_chunk.drain()
    assert rest == ["init model=gemini-3.8-flash", "result status=SUCCESS"]

    # 2. Cap partial buffer and cleanly discard oversized unterminated line, then recover on next '\n'
    log_file2 = tmp_path / "oversized.log"
    log_file2.write_text(oversized_prefix, encoding="utf-8")
    t_cap = IncrementalLogTailer(log_file2, max_chunk_bytes=128, max_partial_bytes=100)
    assert t_cap.poll() == []
    assert len(t_cap.partial.encode("utf-8")) <= 100
    assert t_cap.drain(flush_partial=False) == []
    assert t_cap.partial == ""

    # Finish oversized line with '\n' followed by a valid event -> recovers cleanly!
    with open(log_file2, "a", encoding="utf-8") as f:
        f.write(oversized_end + ev2)
    assert t_cap.drain(flush_partial=True) == ["result status=SUCCESS"]


def test_cli_tail_raw_preserves_newest_err_log_selection(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from agent_broker import cli as broker_cli

    monkeypatch.delenv("AGENT_BROKER_WORKER", raising=False)
    tid = "t-abc1234567"
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True)
    stdout_log = log_dir / f"{tid}_t1_a-1111111111.log"
    stderr_log = log_dir / f"{tid}_t1_a-1111111111.err.log"

    stdout_log.write_text(
        json.dumps({"event": "init", "init": {"model": "gemini-3.8-flash"}}) + "\n",
        encoding="utf-8",
    )
    stderr_log.write_text("STDERR_NEWEST_CONTENT\n", encoding="utf-8")
    # Make stderr_log strictly newer than stdout_log
    os.utime(stdout_log, (1000, 1000))
    os.utime(stderr_log, (2000, 2000))

    fake_db = SimpleNamespace(
        get_task_and_turn=lambda task_id: (
            {
                "task_id": task_id,
                "role": "implement",
                "worker_id": "neo_acc01",
                "model_id": "gemini-3.8-flash",
            },
            {"turn_id": 1, "prompt": "Test title", "active_attempt_id": None},
        )
    )
    fake_svc = SimpleNamespace(state_dir=tmp_path, db=fake_db)

    # Default raw tail selects newest matching log (including .err.log)
    with patch.object(broker_cli, "BrokerService", return_value=fake_svc):
        rc_raw = broker_cli.main(["tail", tid])
    assert rc_raw == 0
    assert capsys.readouterr().out == "STDERR_NEWEST_CONTENT\n"

    # --pretty prefers non-.err.log stdout NDJSON log even when .err.log is newer
    with patch.object(broker_cli, "BrokerService", return_value=fake_svc):
        rc_pretty = broker_cli.main(["tail", tid, "--pretty"])
    assert rc_pretty == 0
    out_pretty = capsys.readouterr().out
    assert "init model=gemini-3.8-flash" in out_pretty
