"""Pure-function tests for the repo-agnostic rule dictionary engine (``rule_dict.py``)."""

from __future__ import annotations

import json
from pathlib import Path
import re

import pytest

from _rule_dict_fixture import (
    FIXTURE_CONFIG,
    build_dict_text,
    git,
    init_git,
    make_dict_repo,
    make_numbered_dict_repo,
)
from agent_broker import rule_dict as rd
from agent_broker.principle_hook import _arg, _coerce_args


REAL_DRAFT = Path("/Users/hft/Proj/mcp/wip/rule_dictionary/rule_dictionary.draft.md")
REAL_ONLINE_RULES_DIR = Path("/Users/hft/Proj/01_shared_headers/rules")


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def test_parse_index_entries_and_config() -> None:
    index, entries, config = rd.parse_dictionary(build_dict_text())
    assert index is not None
    assert "INDEX_SENTINEL" in index
    assert "rule-dict:" not in index
    ids = [e.id for e in entries]
    assert ids == [
        "plan_request", "edit_code", "debug", "write_test", "dispatch", "review", "deliver",
        "writing", "git_commit", "delete", "host_safety", "compact_resume", "user_correction",
    ]
    by_id = {e.id: e for e in entries}
    # Markers inside fenced code blocks are ignored
    assert "fake_fenced" not in by_id
    assert all("FAKE_FENCED_SENTINEL" not in e.body for e in entries)
    # Empty triggers / roles become empty tuples
    assert by_id["plan_request"].triggers == ()
    assert by_id["plan_request"].roles == ("planner",)
    assert by_id["dispatch"].roles == ()
    assert by_id["dispatch"].triggers == ("dispatch_subagent",)
    assert by_id["edit_code"].block_first is True
    assert by_id["edit_code"].attach_tldr is True
    assert by_id["debug"].block_first is False
    assert by_id["edit_code"].roles == ("implement", "test")
    body = by_id["edit_code"].body
    assert "EDIT_ENTRY_SENTINEL" in body
    assert body.startswith("### Edit code")
    assert "rule-dict:" not in body

    assert config is not None
    assert config.version == 1
    assert config.fresh_calls == 5
    assert config.notes["block"].startswith("NOTE_BLOCK_SENTINEL")
    assert ".py" in config.code_exts and ".json" in config.config_exts
    assert "Makefile" in config.code_names
    assert config.draft_dirs == frozenset({"wip", "issues"})
    assert config.wrappers["sudo"] == ("-u", "-g", "-C", "-D")
    assert config.wrappers["nohup"] == ()
    assert [r.id for r in config.deny] == ["git_stash", "kill_by_cmdline", "rm_literal_abs", "co_authored_by"]
    assert [r.trigger for r in config.command_triggers] == ["git_commit_push"]


def test_entries_for_trigger_and_role_preserve_document_order(tmp_path: Path) -> None:
    repo = make_dict_repo(tmp_path / "repo")
    d = rd.load_dictionary_for(repo)
    assert d is not None
    assert [e.id for e in d.entries_for_trigger("stop_after_edit")] == ["deliver", "writing"]
    assert [e.id for e in d.entries_for_trigger("edit_code")] == ["edit_code"]
    assert [e.id for e in d.entries_for_trigger("unknown")] == []
    assert [e.id for e in d.entries_for_role("implement")] == ["edit_code", "write_test", "deliver", "delete"]
    assert [e.id for e in d.entries_for_role("planner")] == ["plan_request", "writing"]
    assert [e.id for e in d.entries_for_role("code_review")] == ["review"]
    assert [e.id for e in d.entries_for_role("nobody")] == []
    assert d.entry("git_commit") is not None and d.entry("missing") is None


def test_ask_user_trigger_is_builtin_and_blockable(tmp_path: Path) -> None:
    assert "ask_user" in rd.BUILTIN_TRIGGERS
    assert "ask_user" in rd.BLOCKABLE_TRIGGERS
    specs = [("ask_user", "ask_user", "planner", True, False, "### Ask user\n- **ASK_USER_ENTRY_SENTINEL**")]
    repo = make_dict_repo(tmp_path / "ask_repo", dict_text=build_dict_text(specs=specs))
    d = rd.load_dictionary_for(repo)
    assert d is not None
    entries = d.entries_for_trigger("ask_user")
    assert [e.id for e in entries] == ["ask_user"]
    assert entries[0].block_first is True
    assert "ASK_USER_ENTRY_SENTINEL" in entries[0].body


@pytest.mark.parametrize(
    "raw",
    [
        "{bad json",
        json.dumps(dict(FIXTURE_CONFIG, version=2)),
        json.dumps(dict(FIXTURE_CONFIG, version="1")),
        json.dumps(dict(FIXTURE_CONFIG, version=True)),
        json.dumps(dict(FIXTURE_CONFIG, fresh_calls=0)),
        json.dumps(dict(FIXTURE_CONFIG, deny=[{"id": "x", "entry": "debug", "program": ["rm"], "operands_must_match": "(["}])),
        json.dumps(dict(FIXTURE_CONFIG, wrappers=["sudo"])),
        "[]",
    ],
)
def test_bad_config_disables_config_only(raw: str) -> None:
    index, entries, config = rd.parse_dictionary(build_dict_text(raw_config=raw))
    assert config is None
    assert index is not None and "INDEX_SENTINEL" in index
    assert len(entries) == 13


def test_missing_config_block_and_duplicate_or_invalid_ids() -> None:
    _, entries, config = rd.parse_dictionary(build_dict_text(include_config=False))
    assert config is None and len(entries) == 13

    specs = [
        ("dup", "edit_code", "", False, False, "FIRST_DUP"),
        ("dup", "edit_code", "", False, False, "SECOND_DUP"),
        ("Bad-Id", "edit_code", "", False, False, "BAD_ID"),
        ("ok_one", "edit_code", "implement", True, False, "OK_ONE"),
    ]
    _, entries2, _ = rd.parse_dictionary(build_dict_text(specs=specs))
    assert [(e.id, e.body) for e in entries2] == [("dup", "FIRST_DUP"), ("ok_one", "OK_ONE")]

    # Unterminated entry is dropped; garbage text yields no entries/no index
    assert rd.parse_dictionary("<!-- rule-dict:entry id=\"x\" triggers=\"\" -->\nno end")[1] == ()
    assert rd.parse_dictionary("garbage only") == (None, (), None)


@pytest.mark.skipif(not REAL_DRAFT.is_file(), reason="production draft dictionary not present on this machine")
def test_real_production_draft_is_fully_compatible() -> None:
    index, entries, config = rd.parse_dictionary(REAL_DRAFT.read_text(encoding="utf-8"))
    assert index is not None and len(index.encode("utf-8")) <= 2304
    ids = [e.id for e in entries]
    assert len(ids) == len(set(ids)) == 14
    assert config is not None and config.version == 1 and config.fresh_calls == 50
    assert [r.id for r in config.deny] == ["git_stash", "kill_by_cmdline", "rm_literal_abs", "co_authored_by"]
    assert all(r.entry in ids for r in config.deny)
    for trig in ("edit_code", "dispatch_subagent", "stop_after_edit", "compact_resume", "git_commit_push"):
        assert any(trig in e.triggers for e in entries), trig
    assert all(len(e.body.encode("utf-8")) <= 2048 for e in entries)


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


def test_load_dictionary_for_plain_repo_subdir_and_absent(tmp_path: Path) -> None:
    repo = make_dict_repo(tmp_path / "repo")
    sub = repo / "src" / "pkg"
    sub.mkdir(parents=True)
    d = rd.load_dictionary_for(sub)
    assert d is not None
    assert d.path == (repo / "rules" / "rule_dictionary.md").resolve()
    assert d.workspace_root == repo.resolve()
    assert d.config is not None and len(d.entries) == 13

    # No marker -> None; marker but missing dictionary file -> None
    assert rd.load_dictionary_for(make_dict_repo(tmp_path / "nomarker", with_marker=False)) is None
    assert rd.load_dictionary_for(make_dict_repo(tmp_path / "nodict", with_dict=False)) is None
    plain = tmp_path / "plain"
    (plain / ".git").mkdir(parents=True)
    assert rd.load_dictionary_for(plain) is None


def test_load_dictionary_for_nested_entry_relative_src(tmp_path: Path) -> None:
    repo = make_dict_repo(tmp_path / "repo", with_marker=False, with_dict=False)
    mod = repo / "mod"
    (mod / "docs").mkdir(parents=True)
    (mod / "AGENTS.md").write_text(
        '<!-- rule-dict:index:start src="docs/dict.md" -->\n<!-- rule-dict:index:end -->\n', encoding="utf-8"
    )
    (mod / "docs" / "dict.md").write_text(build_dict_text(), encoding="utf-8")
    d = rd.load_dictionary_for(mod)
    assert d is not None and d.path == (mod / "docs" / "dict.md").resolve()
    assert d.workspace_root == repo.resolve()
    # Marker inside a fenced block of the entry file is ignored
    (mod / "AGENTS.md").write_text(
        '```text\n<!-- rule-dict:index:start src="docs/dict.md" -->\n```\n', encoding="utf-8"
    )
    assert rd.load_dictionary_for(mod) is None


def test_load_dictionary_for_linked_worktree_origin_fallback(tmp_path: Path) -> None:
    # Origin commits only plain AGENTS.md; dictionary + marker exist uncommitted in the main checkout.
    origin = make_dict_repo(tmp_path / "proj" / "origin_repo", with_marker=False, with_dict=False, fake_git=False)
    init_git(origin)
    (origin / "src" / "keep.py").write_text("x = 1\n", encoding="utf-8")
    git(origin, "add", ".")
    git(origin, "commit", "-q", "-m", "init")
    make_dict_repo(origin, fake_git=False)  # adds marker + dictionary to the live checkout only

    wt = tmp_path / "store" / "t-abc"
    git(origin, "worktree", "add", "-q", "--detach", str(wt), "HEAD")
    assert not (wt / "rules" / "rule_dictionary.md").exists()

    d = rd.load_dictionary_for(wt, repo_root=origin)
    assert d is not None
    assert d.path == (origin / "rules" / "rule_dictionary.md").resolve()
    # workspace_root stays the worktree so in-worktree edits are NOT treated as outside the repo
    assert d.workspace_root == wt.resolve()
    assert rd.classify_edit_path(d, wt / "src" / "keep.py") is True
    assert rd.classify_edit_path(d, origin / "src" / "keep.py") is False

    # Marker committed in AGENTS.md but dictionary file only in origin -> still found via origin
    git(origin, "add", "AGENTS.md")
    git(origin, "commit", "-q", "-m", "marker")
    wt2 = tmp_path / "store" / "t-def"
    git(origin, "worktree", "add", "-q", "--detach", str(wt2), "HEAD")
    assert "rule-dict:index:start" in (wt2 / "AGENTS.md").read_text(encoding="utf-8")
    d2 = rd.load_dictionary_for(wt2 / "src", repo_root=origin)
    assert d2 is not None
    assert d2.path == (origin / "rules" / "rule_dictionary.md").resolve()
    assert d2.workspace_root == wt2.resolve()


# ---------------------------------------------------------------------------
# classify_edit_path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rel", "expected"),
    [
        ("src/a.py", True),
        ("scripts/run.sh", True),
        ("wip/foo.py", True),
        ("wip/bar.sh", True),
        ("wip/21_live/plumb/live_test.sh", True),
        ("issues/repro.py", True),
        ("cpp/x.HPP", True),
        ("Makefile", True),
        ("sub/CMakeLists.txt", True),
        ("deploy/Dockerfile", True),
        ("svc/unit.service", True),
        ("nb/analysis.ipynb", True),
        ("config/app.toml", True),
        ("x.json", True),
        ("ci/pipeline.YAML", True),
        ("wip/draft.json", False),
        ("issues/notes.yaml", False),
        ("wip/plan.toml", False),
        ("README.md", False),
        ("wip/plan.md", False),
        ("doc/notes.txt", False),
        ("doc/page.html", False),
        ("doc/fig.svg", False),
        ("data/table.csv", False),
        ("LICENSE", False),
        ("notes/no_ext", False),
    ],
)
def test_classify_edit_path_table(tmp_path: Path, rel: str, expected: bool) -> None:
    repo = make_dict_repo(tmp_path / "repo")
    d = rd.load_dictionary_for(repo)
    assert d is not None
    assert rd.classify_edit_path(d, repo / rel) is expected


def test_classify_edit_path_outside_repo_and_no_config(tmp_path: Path) -> None:
    repo = make_dict_repo(tmp_path / "repo")
    d = rd.load_dictionary_for(repo)
    assert d is not None
    assert rd.classify_edit_path(d, tmp_path / "elsewhere" / "a.py") is False
    assert rd.classify_edit_path(d, repo / ".." / "escape.py") is False
    assert rd.classify_edit_path(d, Path("relative/a.py")) is False
    bad = make_dict_repo(tmp_path / "bad", dict_text=build_dict_text(raw_config="{bad"))
    d_bad = rd.load_dictionary_for(bad)
    assert d_bad is not None and d_bad.config is None
    assert rd.classify_edit_path(d_bad, bad / "src" / "a.py") is False


# ---------------------------------------------------------------------------
# Command splitter & matcher
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def fixture_dict(tmp_path_factory: pytest.TempPathFactory) -> rd.RuleDict:
    repo = make_dict_repo(tmp_path_factory.mktemp("cmd") / "repo")
    d = rd.load_dictionary_for(repo)
    assert d is not None
    return d


MUST_PASS = [
    "rm -f /Users/hft/tmp/a.log",
    "rm -rf /tmp/x/*.o",
    'rm -rf /tmp/check_chain_cb."${W#/tmp/check_chain_cb.}"',
    "rm -f /dev/shm/hft/${TEST_PREFIX}foo",
    "rm -f /abs/x.log 2>/dev/null",
    "rm -f /abs/x.log 2> /dev/null",
    "rm -f /abs/x.log >/dev/null 2>&1",
    "rm -f /abs/x.log &>/dev/null",
    'rm -f /abs/stage/Binance."$DAY".{usdm,spot}.bin.gz',
    "rm -rf /tmp/build_dir",
    "rm -- /abs/-weird-name",
    'grep -n "git stash" f.md',
    "git log --grep stash",
    'echo "pkill -f x"',
    "pgrep -l mkt",
    "ps -ef | grep -f pat",
    'git commit -m "fix grep for Co-Authored-By: lines"',
    "git log --grep Co-Authored-By",
    "git status",
    "git diff",
    "echo ok # rm -rf $DIR",
    "ls\n# git stash\n",
    'echo "$(git stash list)"',
    "cat > /tmp/notes.md <<'EOF'\nrm -rf $DIR\ngit stash\npkill -f x\nEOF\n",
    'rm -rf "$DIR',  # unbalanced quote -> tokenizer error -> never block
    "",
]

MUST_DENY = [
    ('rm -rf "$DIR"/x', "rm_literal_abs"),
    ("rm -rf ./build", "rm_literal_abs"),
    ("rm ~/x", "rm_literal_abs"),
    ("rm -rf /*", "rm_literal_abs"),
    ("rm -rf /$X/y", "rm_literal_abs"),
    ("rm -rf /tmp*/x", "rm_literal_abs"),
    ("rm -rf /../etc/x", "rm_literal_abs"),
    ("rm -rf /", "rm_literal_abs"),
    ("rm -f /abs/ok.log relative.log", "rm_literal_abs"),
    ("# clean the build dir\nrm -rf $DIR", "rm_literal_abs"),
    ("cd /x && rm -rf ./build", "rm_literal_abs"),
    ("echo hi; rm -rf ~/x", "rm_literal_abs"),
    ("nohup rm -rf build", "rm_literal_abs"),
    ("rm -rf /a \\\n  $DIR", "rm_literal_abs"),
    ("git stash", "git_stash"),
    ("git -C /p stash list", "git_stash"),
    ("git --git-dir=/p/.git stash", "git_stash"),
    ("sudo git stash pop", "git_stash"),
    ("sudo -u root git stash", "git_stash"),
    ("env -u X FOO=1 git stash", "git_stash"),
    ("git -c core.x=1 stash", "git_stash"),
    ("FOO=bar /usr/bin/git stash", "git_stash"),
    ("pkill -f mkt_archiverd", "kill_by_cmdline"),
    ("pgrep -lf x", "kill_by_cmdline"),
    ("pkill --full x", "kill_by_cmdline"),
    ("nice -n 5 pkill -f x", "kill_by_cmdline"),
    ('git commit -m "Co-Authored-By: X <x@y>"', "co_authored_by"),
    ('git --git-dir=/p/.git commit -m "Co-Authored-By: X"', "co_authored_by"),
    ("git commit -F - <<'EOF'\nsubject line\n\nCo-Authored-By: X <x@y>\nEOF\n", "co_authored_by"),
    ("git commit -F - <<-EOF\n\tsubject\n\tco-authored-by: X\n\tEOF\n", "co_authored_by"),
    ('git commit -m "$(cat <<\'EOF\'\nsubject\n\nCo-Authored-By: X <x@y>\nEOF\n)"', "co_authored_by"),
]


@pytest.mark.parametrize("cmd", MUST_PASS)
def test_command_must_pass(fixture_dict: rd.RuleDict, cmd: str) -> None:
    assert rd.match_deny(fixture_dict, cmd) is None


@pytest.mark.parametrize(("cmd", "rule_id"), MUST_DENY)
def test_command_must_deny(fixture_dict: rd.RuleDict, cmd: str, rule_id: str) -> None:
    hit = rd.match_deny(fixture_dict, cmd)
    assert hit is not None, cmd
    assert hit.id == rule_id


@pytest.mark.parametrize(
    ("cmd", "trigger"),
    [
        ("git commit", "git_commit_push"),
        ('git commit -m "fix: x"', "git_commit_push"),
        ("git -C /p push", "git_commit_push"),
        ("git --work-tree /w --git-dir /p/.git push origin main", "git_commit_push"),
        ("cd /repo && git add -A && git commit -m x", "git_commit_push"),
        ("git status", None),
        ("git diff", None),
        ("git log --grep commit", None),
        ("echo git commit", None),
        ("git -C commit status", None),
    ],
)
def test_command_triggers(fixture_dict: rd.RuleDict, cmd: str, trigger: str | None) -> None:
    assert rd.match_command_trigger(fixture_dict, cmd) == trigger


def test_split_command_segments_heredoc_and_comments() -> None:
    segs = rd.split_command("FOO=1 git status; echo a && echo b | wc -l # trailing\nls -la")
    assert [s.argv for s in segs] == [
        ("FOO=1", "git", "status"),
        ("echo", "a"),
        ("echo", "b"),
        ("wc", "-l"),
        ("ls", "-la"),
    ]
    segs2 = rd.split_command("cat <<EOF > /tmp/x\nhello # not a comment\nworld\nEOF\necho done")
    assert len(segs2) == 2
    assert segs2[0].argv[0] == "cat"
    assert segs2[0].heredocs == ("hello # not a comment\nworld",)
    assert segs2[1].argv == ("echo", "done")
    assert rd.split_command('echo "unterminated') == []


def test_normalize_segment_strips_assignments_wrappers_and_redirections(fixture_dict: rd.RuleDict) -> None:
    assert fixture_dict.config is not None
    wrappers = fixture_dict.config.wrappers
    seg = rd.split_command("A=1 sudo -u root env -u X B=2 nice -n 5 /bin/rm -f /abs/x 2>/dev/null >> /tmp/log")[0]
    assert rd.normalize_segment(seg, wrappers) == ("rm", ("-f", "/abs/x"))
    seg2 = rd.split_command("echo '<html>' \"a > b\"")[0]
    assert rd.normalize_segment(seg2, wrappers) == ("echo", ("<html>", "a > b"))
    seg3 = rd.split_command("sort data.txt>out.txt")[0]
    assert rd.normalize_segment(seg3, wrappers) == ("sort", ("data.txt",))


def test_is_broker_apply() -> None:
    assert rd.is_broker_apply("agent-broker apply t-1234567890 1") is True
    assert rd.is_broker_apply("/Users/x/.venv/bin/agent-broker apply t-1 1 --yes") is True
    assert rd.is_broker_apply("cd /r && agent-broker apply t-1 1") is True
    assert rd.is_broker_apply("agent-broker get-result t-1") is False
    assert rd.is_broker_apply("echo agent-broker apply") is False
    assert rd.is_broker_apply('grep "agent-broker apply" README.md') is False


def test_matcher_without_config_never_matches(tmp_path: Path) -> None:
    bad = make_dict_repo(tmp_path / "bad", dict_text=build_dict_text(raw_config="{bad"))
    d = rd.load_dictionary_for(bad)
    assert d is not None
    assert rd.match_deny(d, "git stash") is None
    assert rd.match_command_trigger(d, "git commit -m x") is None


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def test_render_reminder_bounded_with_tldr_and_source(tmp_path: Path) -> None:
    repo = make_dict_repo(tmp_path / "repo")
    d = rd.load_dictionary_for(repo)
    assert d is not None
    edit = d.entries_for_trigger("edit_code")
    text = rd.render_reminder(d, "NOTE_X", edit)
    assert text.startswith("NOTE_X")
    assert "EDIT_ENTRY_SENTINEL" in text
    assert "TLDR_SENTINEL" in text
    assert "rules/rule_dictionary.md#edit_code" in text

    huge_specs = [
        (f"big{i}", "stop_after_edit", "implement", False, True, f"### Big {i}\nBIG{i}_HEAD " + ("长" * 3000))
        for i in range(4)
    ]
    big_repo = make_dict_repo(tmp_path / "big", dict_text=build_dict_text(specs=huge_specs))
    (big_repo / "doc" / "principles.md").write_text("## TL;DR\n- " + ("T" * 5000) + "\n", encoding="utf-8")
    d_big = rd.load_dictionary_for(big_repo)
    assert d_big is not None
    out = rd.render_reminder(d_big, "NOTE " * 50, d_big.entries_for_trigger("stop_after_edit"))
    raw = out.encode("utf-8")
    assert len(raw) <= rd.MAX_REMINDER_BYTES == 20480
    assert len(out) <= rd.MAX_REMINDER_CHARS == 9500
    assert raw.decode("utf-8") == out
    for i in range(4):
        assert f"BIG{i}_HEAD" in out


def test_render_index_bounded(tmp_path: Path) -> None:
    repo = make_dict_repo(tmp_path / "repo")
    d = rd.load_dictionary_for(repo)
    assert d is not None
    idx = rd.render_index(d)
    assert idx is not None and "INDEX_SENTINEL" in idx
    assert "rules/rule_dictionary.md" in idx
    assert len(idx.encode("utf-8")) <= 4096


# ---------------------------------------------------------------------------
# AGY argument coercion
# ---------------------------------------------------------------------------


def test_coerce_args_double_encoding_and_nested_arguments() -> None:
    assert _coerce_args({"Path": "/r/a.py"}) == {"Path": "/r/a.py"}
    assert _coerce_args(json.dumps({"Path": "/r/a.py"})) == {"Path": "/r/a.py"}
    assert _coerce_args(json.dumps(json.dumps({"Path": "/r/a.py"}))) == {"Path": "/r/a.py"}
    # String values that are themselves JSON-encoded strings
    assert _coerce_args({"Path": json.dumps("/r/a.py")}) == {"Path": "/r/a.py"}
    assert _coerce_args(json.dumps({"CommandLine": json.dumps("git stash")})) == {"CommandLine": "git stash"}
    # call_mcp_tool Arguments given as a JSON object string
    coerced = _coerce_args(
        {"ServerName": "agent-broker", "ToolName": "create_task", "Arguments": "{\"workdir\":\"/repo\"}"}
    )
    assert coerced == {"ServerName": "agent-broker", "ToolName": "create_task", "Arguments": {"workdir": "/repo"}}
    coerced2 = _coerce_args(json.dumps(json.dumps({"Arguments": json.dumps({"action": "apply"})})))
    assert coerced2 == {"Arguments": {"action": "apply"}}
    # Unparseable nested values stay as-is; unparseable top-level -> None
    assert _coerce_args({"Arguments": "{oops}"}) == {"Arguments": "{oops}"}
    assert _coerce_args({"Path": '"unterminated'}) == {"Path": '"unterminated'}
    assert _coerce_args("not json") is None
    assert _coerce_args(None) is None
    assert _coerce_args(json.dumps([1, 2])) is None
    # Case-insensitive key lookup
    assert _arg({"commandline": "ls"}, "CommandLine") == "ls"
    assert _arg({"Path": "/x"}, "path") == "/x"
    assert _arg({"Path": "/x"}, "Missing") is None


def test_rule_dict_module_is_repo_agnostic() -> None:
    pkg_dir = Path(__file__).resolve().parent.parent / "src" / "agent_broker"
    for fname in ("principles.py", "principle_hook.py", "rule_dict.py", "rules.py"):
        src = (pkg_dir / fname).read_text(encoding="utf-8")
        for forbidden in ("hft_zwy", "websocket_pb", "01_shared_headers", "05_design_principles"):
            assert forbidden not in src, (fname, forbidden)


# ---------------------------------------------------------------------------
# T5: Rule ID expansion
# ---------------------------------------------------------------------------


def test_reminder_expands_rule_ids(tmp_path: Path) -> None:
    repo = make_numbered_dict_repo(tmp_path / "repo")
    d = rd.load_dictionary_for(repo)
    assert d is not None
    entries = d.entries_for_trigger("edit_code")
    out = rd.render_reminder(d, "NOTE_EXPAND", entries)
    assert out.startswith("NOTE_EXPAND")
    assert "- 第 12 条：出现计划没预料到的问题先回原计划，改计划重新过审核后才合入。" in out
    assert "- 第 57 条：任何行为改动先写计划，失败测试先于修复落地。" in out
    assert "- 第 58 条：禁止筛选或躲避合法输入让测试变绿。" in out
    # Appearance order preserved: 12 -> 57 -> 58
    assert out.index("- 第 12 条：") < out.index("- 第 57 条：") < out.index("- 第 58 条：")
    assert "TLDR_SENTINEL" in out
    assert "rules/rule_dictionary.md#edit_code" in out
    assert len(out.encode("utf-8")) <= rd.MAX_REMINDER_BYTES


def test_old_title_dictionary_renders_unchanged(tmp_path: Path) -> None:
    # 1. Synthetic old title-based fixture: byte-identical to raw entry rendering
    repo = make_dict_repo(tmp_path / "old_repo")
    d = rd.load_dictionary_for(repo)
    assert d is not None
    edit = d.entries_for_trigger("edit_code")
    before_body = edit[0].body.strip()
    assert rd.expand_rule_ids(before_body, repo / "rules", rd.MAX_ENTRY_BYTES) == before_body
    reminder = rd.render_reminder(d, "NOTE_OLD", edit)
    expected = (
        f"NOTE_OLD\n\n{before_body}\n(source: `{d.source_label()}#edit_code`)\n\n"
        f"{rd._tldr_text(d)}"
    )
    assert reminder == expected

    # 2. Unnumbered rule files + empty shell registry: even a prose mention of 第 2 条 stays unchanged
    unnumbered = make_dict_repo(tmp_path / "unnumbered")
    (unnumbered / "rules" / "backbone.md").write_text("1. **旧写法主线**：第一条。\n2. **第二条**：正文。\n", encoding="utf-8")
    (unnumbered / "rules" / "rule_registry.json").write_text(
        json.dumps({"version": 1, "next_id": 1, "rules": {}, "dropped_clauses": [], "single_ref_ok": []}),
        encoding="utf-8",
    )
    prose = "按第 2 条执行，不要改动旧行为。"
    assert rd.expand_rule_ids(prose, unnumbered / "rules", 2048) == prose

    # 3. Read-only regression sample against the live online unnumbered rule library
    online_dict_path = REAL_ONLINE_RULES_DIR / "rule_dictionary.md"
    if online_dict_path.is_file():
        online_d = rd.load_dictionary_file(online_dict_path, workspace_root=REAL_ONLINE_RULES_DIR.parent)
        assert online_d is not None and len(online_d.entries) > 0
        for ent in online_d.entries:
            assert rd.expand_rule_ids(ent.body, REAL_ONLINE_RULES_DIR, rd.MAX_ENTRY_BYTES) == ent.body
        # Even prose with 第 2 条 stays untouched when rules are unnumbered
        assert rd.expand_rule_ids(prose, REAL_ONLINE_RULES_DIR, 2048) == prose
        # render_reminder on online edit_code entry matches exact unexpanded rendering
        online_edit = online_d.entries_for_trigger("edit_code")
        assert online_edit
        got = rd.render_reminder(online_d, "NOTE_ONLINE", online_edit)
        assert online_edit[0].body.strip() in got
        assert "- 第 " not in got


def test_missing_rule_file_falls_back_to_ids(tmp_path: Path) -> None:
    # 1. One rule file deleted while registry knows its filename: present file expands, missing falls back to ID + file
    repo = make_numbered_dict_repo(tmp_path / "partial")
    (repo / "rules" / "02_b.md").unlink()
    d = rd.load_dictionary_for(repo)
    assert d is not None
    out = rd.render_reminder(d, "", d.entries_for_trigger("edit_code"))
    assert "- 第 12 条：出现计划没预料到的问题先回原计划，改计划重新过审核后才合入。" in out
    # The rules whose file is gone are merged into one line naming the file
    assert "（见" not in out
    merged = [ln for ln in out.splitlines() if ln.startswith("- 下面这些没贴出正文")]
    assert len(merged) == 1
    assert "02_b.md" in merged[0]
    assert "第 57、58 条" in merged[0]

    # 2. All rule files missing, registry present -> falls back to ID + filename without crashing
    repo_all_missing = make_numbered_dict_repo(tmp_path / "all_missing", rule_files={})
    text = "第 12、57 条"
    out_reg = rd.expand_rule_ids(text, repo_all_missing / "rules", 2048)
    merged_reg = [ln for ln in out_reg.splitlines() if ln.startswith("- 下面这些没贴出正文")]
    assert len(merged_reg) == 1
    assert "01_a.md 第 12 条" in merged_reg[0]
    assert "02_b.md 第 57 条" in merged_reg[0]

    # 3. Missing rule file AND missing registry -> present rule expands, missing falls back to ID
    repo_noreg = make_numbered_dict_repo(tmp_path / "partial_noreg", include_registry=False)
    (repo_noreg / "rules" / "02_b.md").unlink()
    out_noreg = rd.expand_rule_ids("第 12、57 条", repo_noreg / "rules", 2048)
    assert "- 第 12 条：出现计划没预料到的问题先回原计划，改计划重新过审核后才合入。" in out_noreg
    # No registry and no file -> the number was not found at all
    assert "- 未找到：第 57 条" in out_noreg

    # 4. Nonexistent rules_dir -> falls back cleanly to original text with IDs
    assert rd.expand_rule_ids("第 12、57 条", tmp_path / "no_such_dir", 2048) == "第 12、57 条"


def test_expand_rule_ids_nonexistent_and_void_ids(tmp_path: Path) -> None:
    # Even if a stale body for voided rule 60 somehow exists in a file, registry status=void MUST win
    rule_files = {
        "01_a.md": "- 第 12 条：正常规则十二。\n- 第 60 条：绝不该贴出的作废残留正文。\n",
    }
    repo = make_numbered_dict_repo(tmp_path / "void_repo", rule_files=rule_files)
    out = rd.expand_rule_ids("第 12、60、999 条", repo / "rules", 2048)
    assert "- 第 12 条：正常规则十二。" in out
    assert "- 已作废：第 60 条" in out
    assert "绝不该贴出的作废残留正文" not in out
    assert "已经作废的旧规则原文" not in out
    assert "- 编号不存在：第 999 条" in out


@pytest.mark.parametrize(
    ("ref_text", "expected_ids"),
    [
        ("第 1 条", [1]),
        ("第1条", [1]),
        ("第 1、2、3 条", [1, 2, 3]),
        ("第 1, 2，3 条", [1, 2, 3]),
        ("第 1 和 3 条", [1, 3]),
        ("第 1 与 3 条", [1, 3]),
        ("第 1 及 3 条", [1, 3]),
        ("第 1 和第 3 条", [1, 3]),
        ("第 1-3 条", [1, 2, 3]),
        ("第 1–3 条", [1, 2, 3]),
        ("第 1—3 条", [1, 2, 3]),
        ("第 1~3 条", [1, 2, 3]),
        ("第 1～3 条", [1, 2, 3]),
        ("第 1 至 3 条", [1, 2, 3]),
        ("第 1 到 3 条", [1, 2, 3]),
        ("第 1 至第 3 条", [1, 2, 3]),
        ("第 1 条至第 3 条", [1, 2, 3]),
        ("第 1 条-第 3 条", [1, 2, 3]),
        ("第 1、3-5、7 和 8 条", [1, 3, 4, 5, 7, 8]),
        ("第 4-2 条", [4, 2]),
        ("第 1-5000 条", [1, 5000]),
    ],
)
def test_expand_rule_ids_range_and_list_variants(tmp_path: Path, ref_text: str, expected_ids: list[int]) -> None:
    files = {"01_a.md": "\n".join(f"- 第 {i} 条：规则{i}内容。" for i in range(1, 9)) + "\n"}
    repo = make_numbered_dict_repo(tmp_path / "variants", rule_files=files, include_registry=False)
    out = rd.expand_rule_ids(ref_text, repo / "rules", 4096)
    positions: list[int] = []
    for n in expected_ids:
        if 1 <= n <= 8:
            needle = f"- 第 {n} 条：规则{n}内容。"
        else:
            # Not in the library: listed in the merged summary line
            needle = f"第 {n} 条"
        assert needle in out, (ref_text, n, out)
        positions.append(out.index(needle))
    assert positions == sorted(positions)


def test_expand_rule_ids_ignores_fenced_refs_and_deduplicates_duplicates(tmp_path: Path) -> None:
    repo = make_numbered_dict_repo(tmp_path / "dup_repo")
    text = (
        "先看第 12、57 条，再看第 57、58、12 条。\n"
        "```text\n"
        "代码块里的第 13 条不展开\n"
        "```\n"
    )
    out = rd.expand_rule_ids(text, repo / "rules", 4096)
    assert out.count("- 第 12 条：") == 1
    assert out.count("- 第 57 条：") == 1
    assert out.count("- 第 58 条：") == 1
    assert "- 第 13 条：" not in out
    assert out.index("- 第 12 条：") < out.index("- 第 57 条：") < out.index("- 第 58 条：")


@pytest.mark.parametrize(
    "bad_registry",
    [
        None,               # missing rule_registry.json (e.g. sibling repos)
        "{not valid json",  # corrupted JSON syntax
        "[]",               # wrong top-level type
        '{"version": 1, "rules": "not-a-dict"}',
        '{"version": 1, "rules": {"12": "bad-entry"}}',
    ],
)
def test_expand_rule_ids_missing_or_corrupt_registry(tmp_path: Path, bad_registry: str | None) -> None:
    repo = make_numbered_dict_repo(
        tmp_path / "reg_case",
        include_registry=bad_registry is not None,
        registry=bad_registry if bad_registry is not None else None,
    )
    out = rd.expand_rule_ids("第 12、57 条", repo / "rules", 4096)
    assert "- 第 12 条：出现计划没预料到的问题先回原计划，改计划重新过审核后才合入。" in out
    assert "- 第 57 条：任何行为改动先写计划，失败测试先于修复落地。" in out


def test_expand_rule_ids_body_with_pipes_and_code_blocks(tmp_path: Path) -> None:
    tricky = {
        "01_a.md": (
            "# 01_a.md\n"
            "含表格和代码块的规则。\n\n"
            "- 第 20 条：对照表与示例：\n"
            "  | 输入 | 输出 |\n"
            "  |---|---|\n"
            "  | `a | b` | 保留竖线 |\n"
            "  ```bash\n"
            "  echo \"a | b\"\n"
            "  - 第 99 条：代码块里的假规则行\n"
            "  ```\n"
            "  尾部说明仍属于第 20 条。\n"
            "- 第 21 条：紧随其后的正常规则。\n"
        )
    }
    repo = make_numbered_dict_repo(tmp_path / "tricky", rule_files=tricky, include_registry=False)
    out = rd.expand_rule_ids("第 20、21、99 条", repo / "rules", 4096)
    assert "| `a | b` | 保留竖线 |" in out
    assert 'echo "a | b"' in out
    assert "尾部说明仍属于第 20 条。" in out
    assert "- 第 21 条：紧随其后的正常规则。" in out
    # Fake rule line inside code block was NOT parsed as rule 99
    assert "- 未找到：第 99 条" in out


def test_expand_rule_ids_time_budget_degrades_gracefully(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    repo = make_numbered_dict_repo(tmp_path / "deadline_repo")
    text = "第 12、57 条"
    # Already-expired deadline -> skips disk reads and returns original text with IDs
    called = False
    orig_read = rd._read_text_bounded

    def _spy_read(*args: object, **kwargs: object) -> object:
        nonlocal called
        called = True
        return orig_read(*args, **kwargs)

    monkeypatch.setattr(rd, "_read_text_bounded", _spy_read)
    out = rd.expand_rule_ids(text, repo / "rules", 2048, deadline=time.monotonic() - 1.0)
    assert out == text
    assert called is False


# ---------------------------------------------------------------------------
# T5 rework: paste every body, merge the leftovers, char cap, violated rule first
# ---------------------------------------------------------------------------


def _pasted_bodies(text: str) -> list[int]:
    """Rule numbers whose full body was pasted (one ``- 第 N 条：`` line each)."""
    return [int(m.group(1)) for m in re.finditer(r"(?m)^- 第 ([0-9]+) 条：", text)]


def _leftover_ids(text: str) -> list[int]:
    """Rule numbers listed in the merged 'body not pasted' line."""
    out: list[int] = []
    for line in text.splitlines():
        if not line.startswith("- 下面这些没贴出正文"):
            continue
        for chunk in line.split("：", 1)[1].split("；"):
            m = re.search(r"第 ([0-9、]+) 条", chunk)
            if m:
                out.extend(int(x) for x in m.group(1).split("、"))
    return out


def test_expansion_respects_byte_budget(tmp_path: Path) -> None:
    long_rules = {
        "01_a.md": "\n".join(
            f"- 第 {i} 条：规则{i}正文_" + ("字" * 80) for i in range(1, 7)
        ) + "\n"
    }
    repo = make_numbered_dict_repo(
        tmp_path / "budget_repo",
        rule_files=long_rules,
        include_registry=False,
        specs=[("edit_code", "edit_code", "implement", True, False, "### Edit\n第 1、2、3、4、5、6 条")],
    )
    text = "### Edit\n第 1、2、3、4、5、6 条"
    budget = 650
    out = rd.expand_rule_ids(text, repo / "rules", budget)
    raw = out.encode("utf-8")
    assert len(raw) <= budget
    assert raw.decode("utf-8") == out

    # Bodies come first, in reference order; the rest is merged into ONE line naming the file
    pasted = _pasted_bodies(out)
    leftover = _leftover_ids(out)
    assert pasted == sorted(pasted)
    assert pasted + leftover == [1, 2, 3, 4, 5, 6]
    assert pasted, "at least one full body must be pasted"
    for rule_no in pasted:
        assert f"- 第 {rule_no} 条：规则{rule_no}正文_" + ("字" * 80) in out
    # No per-number placeholder lines, no truncated half body
    assert "（见" not in out
    assert "规则6正文_" not in out
    summary = [ln for ln in out.splitlines() if ln.startswith("- 下面这些没贴出正文")]
    assert len(summary) == 1
    assert "01_a.md" in summary[0]

    # A huge first rule cannot be pasted whole: it goes into the merged line,
    # and the short rule behind it is still pasted in full.
    mixed_rules = {
        "01_a.md": (
            "- 第 10 条：超长规则_" + ("甲" * 400) + "\n"
            "- 第 11 条：简短规则正文。\n"
        )
    }
    repo_mix = make_numbered_dict_repo(tmp_path / "mix_repo", rule_files=mixed_rules, include_registry=False)
    out_mix = rd.expand_rule_ids("第 10、11 条", repo_mix / "rules", 300)
    assert len(out_mix.encode("utf-8")) <= 300
    assert "（见" not in out_mix
    assert "超长规则_" not in out_mix
    # The rule that does not fit is merged; the ones after it are still pasted.
    assert _pasted_bodies(out_mix) == [11]
    assert _leftover_ids(out_mix) == [10]
    assert "01_a.md" in out_mix

    # render_reminder also obeys tight max_bytes
    d = rd.load_dictionary_for(repo)
    assert d is not None
    rem = rd.render_reminder(d, "NOTE_B", d.entries_for_trigger("edit_code"), max_bytes=700)
    assert len(rem.encode("utf-8")) <= 700
    assert rem.encode("utf-8").decode("utf-8") == rem
    assert "（见" not in rem
    rem_pasted = _pasted_bodies(rem)
    rem_leftover = _leftover_ids(rem)
    assert rem_pasted + rem_leftover == [1, 2, 3, 4, 5, 6]
    assert rem_pasted


def test_large_entry_skipped_but_later_small_entries_still_pasted(tmp_path: Path) -> None:
    """A rule that does not fit goes into the merged line; the rules after it are still pasted."""
    rules = {
        "01_a.md": (
            "- 第 10 条：超长规则_" + ("甲" * 400) + "\n"
            "- 第 11 条：简短规则正文。\n"
            "- 第 12 条：另一条短规则。\n"
        )
    }
    repo = make_numbered_dict_repo(tmp_path / "skip_repo", rule_files=rules, include_registry=False)
    out = rd.expand_rule_ids("第 10、11、12 条", repo / "rules", 400)
    raw = out.encode("utf-8")
    assert len(raw) <= 400
    assert raw.decode("utf-8") == out
    # The huge rule is not pasted and is listed in the merged line
    assert "超长规则_" not in out
    assert _pasted_bodies(out) == [11, 12]
    assert _leftover_ids(out) == [10]
    # The bodies that are pasted keep the reference order
    assert out.index("- 第 11 条：") < out.index("- 第 12 条：")
    summary = [ln for ln in out.splitlines() if ln.startswith("- 下面这些没贴出正文")]
    assert len(summary) == 1
    assert "01_a.md" in summary[0]
    assert "第 10 条" in summary[0]

    # Two rule files: the merged line names both of them and still fits next to
    # the bodies that are pasted.
    two_files = {
        "01_a.md": (
            "- 第 10 条：超长规则_" + ("甲" * 400) + "\n"
            "- 第 11 条：简短规则正文。\n"
            "- 第 12 条：另一条短规则。\n"
        ),
        "02_b.md": (
            "- 第 20 条：超长规则_" + ("甲" * 400) + "\n"
            "- 第 21 条：第三条短规则。\n"
        ),
    }
    repo_two = make_numbered_dict_repo(tmp_path / "two_files", rule_files=two_files, include_registry=False)
    out_two = rd.expand_rule_ids("第 10、11、12、20、21 条", repo_two / "rules", 250)
    raw_two = out_two.encode("utf-8")
    assert len(raw_two) <= 250
    assert raw_two.decode("utf-8") == out_two
    # The bodies that fit are pasted, every other number is listed in the merged line
    assert _pasted_bodies(out_two) == [11, 12]
    assert _leftover_ids(out_two) == [10, 20, 21]
    summary_two = [ln for ln in out_two.splitlines() if ln.startswith("- 下面这些没贴出正文")]
    assert len(summary_two) == 1
    assert "01_a.md" in summary_two[0]
    assert "02_b.md" in summary_two[0]


def test_reminder_respects_char_cap(tmp_path: Path) -> None:
    # Pure ASCII bodies: 1 byte per character, so the character cap binds before the byte cap
    ascii_rules = {"01_a.md": "\n".join(f"- 第 {i} 条：{'x' * 300}" for i in range(1, 7)) + "\n"}
    repo = make_numbered_dict_repo(
        tmp_path / "char_repo",
        rule_files=ascii_rules,
        include_registry=False,
        specs=[("edit_code", "edit_code", "implement", True, False, "### Edit\n第 1、2、3、4、5、6 条")],
    )
    d = rd.load_dictionary_for(repo)
    assert d is not None
    out = rd.render_reminder(d, "NOTE_C", d.entries_for_trigger("edit_code"), max_bytes=20480, max_chars=900)
    assert len(out) <= 900
    assert len(out.encode("utf-8")) <= 20480
    assert "（见" not in out
    pasted = _pasted_bodies(out)
    leftover = _leftover_ids(out)
    assert pasted + leftover == [1, 2, 3, 4, 5, 6]
    assert pasted
    for rule_no in pasted:
        assert f"- 第 {rule_no} 条：{'x' * 300}" in out


def test_denied_entry_pastes_violated_rule_first(tmp_path: Path) -> None:
    repo = make_numbered_dict_repo(
        tmp_path / "deny_repo",
        rule_files={"01_a.md": "\n".join(f"- 第 {i} 条：正文{i}。" for i in range(1, 7)) + "\n"},
        include_registry=False,
        specs=[("debug", "", "explore", False, False, "### Debug\n第 1、2、3、4 条")],
    )
    d = rd.load_dictionary_for(repo)
    assert d is not None
    debug = d.entry("debug")
    assert debug is not None
    out = rd.render_reminder(d, "NOTE_DENY", [debug], first_rule_id=3)
    assert _pasted_bodies(out)[0] == 3
    assert _pasted_bodies(out) == [3, 1, 2, 4]
    # Without the field the entry order is kept
    out_plain = rd.render_reminder(d, "NOTE_DENY", [debug])
    assert _pasted_bodies(out_plain) == [1, 2, 3, 4]

    # With a tight budget the violated rule still leads
    out_tight = rd.expand_rule_ids("第 1、2、3、4 条", repo / "rules", 60, first_rule_id=3)
    assert _pasted_bodies(out_tight)[0] == 3
    assert len(out_tight.encode("utf-8")) <= 60
