"""T20：`README.md` 和 `PLANNER_GUIDE.md` 里写到的命令、参数、状态名，都要在代码里真实存在。

怎么抽：只看行内代码（反引号包起来的）和代码块里的行。

- 出现 `agent-broker <词>` 或 `agent_broker.cli <词>` 的，`<词>` 起算一条命令；
- 行内代码以 `plan-` 开头的（`plan-exam run` 这种省掉前缀的写法），也算一条命令；
- 行内代码以 `--` 开头的（单独提一个参数），这个参数要在某个子命令里找得到。

每条命令对着 `cli.main` 里那个解析器核对：子命令、下一级子命令、带可选值的位置参数、
`--` 开头的参数、带可选值的参数的值。`<…>` 这样的占位符不查。
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Iterator

import pytest

from agent_broker import cli, plan_text, plan_triple

REPO = Path(__file__).resolve().parents[1]
DOCS = ("README.md", "PLANNER_GUIDE.md")

SKIP_HEADING_WORDS: tuple[str, ...] = ()

# 文档必须写到的新命令（T20、T29、T32h 的验收：现行计划审核命令都要教到）。
REQUIRED_COMMANDS = {
    ("plan-count",),
    ("plan-check",),
    ("plan-review", "status"),
    ("plan-review", "notice"),
    ("plan-review", "object"),
    ("plan-review", "waive"),
    ("plan-review", "continue"),
    ("plan-review", "decide"),
    ("plan-review", "small-edit"),
    ("plan-exam", "program"),
    ("plan-exam", "status"),
    ("plan-gate", "status"),
    ("plan-gate", "enable"),
    ("plan-gate", "disable"),
    ("plan-gate", "set-scheme"),
}
REQUIRED_OPTIONS = {
    "--finding",
    "--id",
    "--reason-file",
    "--decision",
    "--rule-gap",
    "--quote",
    "--source",
    "--plan",
    "--part",
    "--scheme",
    "--shared-dict",
    "--rules-ref",
    "--state-dir",
}

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_SPAN_RE = re.compile(r"`([^`\n]+)`")
_HEAD_RE = re.compile(r"(?:(?<![\w-])agent-broker|agent_broker\.cli)\s+(?=[a-z_])")
_OPTION_RE = re.compile(r"^--?[A-Za-z][\w-]*$")
_WORD_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_STOP_TOKENS = {"&&", "||", ";", "|", "-->"}
_MARKER_WORDS = ("plan-part1-end", "plan-body-end")


class _Captured(Exception):
    def __init__(self, parser: argparse.ArgumentParser) -> None:
        self.parser = parser


@pytest.fixture()
def cli_parser(monkeypatch: pytest.MonkeyPatch) -> argparse.ArgumentParser:
    """`cli.main` 里现建的那个解析器：让 `parse_args` 把解析器自己交出来，不真的执行任何命令。"""

    def _capture(self: argparse.ArgumentParser, args: object = None, namespace: object = None) -> None:
        raise _Captured(self)

    with monkeypatch.context() as m:
        m.delenv("AGENT_BROKER_WORKER", raising=False)
        m.setattr(argparse.ArgumentParser, "parse_args", _capture)
        with pytest.raises(_Captured) as info:
            cli.main(["status"])
    return info.value.parser


def _fragments(doc: str) -> Iterator[tuple[str, str, str]]:
    """(位置, 种类, 文字)：种类是 `span`（行内代码）或 `block`（代码块里的一行）。跳过还不查的小节。"""
    in_fence = False
    skip_level: int | None = None
    for no, line in enumerate((REPO / doc).read_text(encoding="utf-8").splitlines(), 1):
        where = f"{doc}:{no}"
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            heading = _HEADING_RE.match(line)
            if heading:
                level = len(heading.group(1))
                if skip_level is not None and level <= skip_level:
                    skip_level = None
                if skip_level is None and any(w in heading.group(2) for w in SKIP_HEADING_WORDS):
                    skip_level = level
        if skip_level is not None:
            continue
        if in_fence:
            yield where, "block", line
        else:
            for span in _SPAN_RE.findall(line):
                yield where, "span", span


def _tokens(segment: str) -> list[str]:
    out: list[str] = []
    for raw in segment.split():
        if raw in _STOP_TOKENS or raw.startswith("#"):
            break
        token = raw.strip("[]()\"'，。；、：,;").rstrip(".:")
        if token:
            out.append(token)
        if raw.rstrip("]").endswith(('"', "'")) and not raw.lstrip("[").startswith(('"', "'")) and "<" not in raw:
            break  # 引号在这里收住（比如流程图里 "… agent-broker run"），后面不是这条命令的内容
    return out


def _commands(doc: str) -> Iterator[tuple[str, list[str]]]:
    """(位置, 词列表)：词列表从顶层子命令起。"""
    for where, kind, text in _fragments(doc):
        heads = list(_HEAD_RE.finditer(text))
        for i, m in enumerate(heads):
            end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
            tokens = _tokens(text[m.end():end])
            if tokens:
                yield where, tokens
        if heads:
            continue
        first = text.split()[0] if text.split() else ""
        if first.startswith("plan-") and not any(w in text for w in _MARKER_WORDS):
            yield where, _tokens(text)


def _subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser] | None:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return None


def _option_actions(parser: argparse.ArgumentParser) -> dict[str, argparse.Action]:
    return {s: a for a in parser._actions for s in a.option_strings}


def _all_options(parser: argparse.ArgumentParser) -> set[str]:
    found = set(_option_actions(parser))
    for child in (_subparsers(parser) or {}).values():
        found |= _all_options(child)
    return found


def _alternatives(token: str) -> list[str]:
    return [t for t in re.split(r"[|/]", token) if t]


def _is_literal(token: str) -> bool:
    return all(_WORD_RE.match(t) for t in _alternatives(token)) and bool(_alternatives(token))


def _check_command(
    root: argparse.ArgumentParser, tokens: list[str], where: str, errors: list[str], seen: set[tuple[str, ...]],
    seen_options: set[str],
) -> None:
    shown = "agent-broker " + " ".join(tokens)
    parsers = [root]
    i = 0
    path: tuple[str, ...] = ()
    # 一级一级往下找子命令。
    while i < len(tokens):
        choices = _subparsers(parsers[0])
        if choices is None or not _is_literal(tokens[i]):
            break
        names = _alternatives(tokens[i])
        missing = [n for n in names if any(n not in (_subparsers(p) or {}) for p in parsers)]
        if missing:
            errors.append(f"{where}: `{shown}` 里的子命令 {missing} 在代码里找不到")
            return
        for n in names:
            seen.add(path + (n,))
        parsers = [(_subparsers(p) or {})[n] for p in parsers for n in names]
        path = path + (names[0],)
        i += 1
    if not path:
        return
    # 第一个位置参数有固定可选值的（plan-gate、plan-review 的动作），紧跟着的那个词要在可选值里。
    positional = next((a for a in parsers[0]._actions if not a.option_strings and a.choices
                       and not isinstance(a, argparse._SubParsersAction)), None)
    if positional is not None and i < len(tokens) and _is_literal(tokens[i]):
        allowed = {str(c) for c in positional.choices}
        bad = [t for t in _alternatives(tokens[i]) if t not in allowed]
        if bad:
            errors.append(f"{where}: `{shown}` 里的 {bad} 不在可选值 {sorted(allowed)} 里")
        for t in _alternatives(tokens[i]):
            seen.add(path + (t,))
        i += 1
    # 参数和参数的值。
    while i < len(tokens):
        token = tokens[i].split("=", 1)[0]
        i += 1
        if not _OPTION_RE.match(token):
            continue
        seen_options.add(token)
        if any(token not in _option_actions(p) for p in parsers):
            errors.append(f"{where}: `{shown}` 里的参数 {token} 在这个子命令里找不到")
            continue
        action = _option_actions(parsers[0])[token]
        if action.choices and i < len(tokens) and _is_literal(tokens[i]):
            allowed = {str(c) for c in action.choices}
            bad = [t for t in _alternatives(tokens[i]) if t not in allowed]
            if bad:
                errors.append(f"{where}: `{shown}` 里 {token} 的值 {bad} 不在可选值 {sorted(allowed)} 里")


def test_documented_commands_exist(cli_parser: argparse.ArgumentParser) -> None:
    errors: list[str] = []
    seen: set[tuple[str, ...]] = set()
    seen_options: set[str] = set()
    every_option = _all_options(cli_parser)
    for doc in DOCS:
        for where, tokens in _commands(doc):
            _check_command(cli_parser, tokens, where, errors, seen, seen_options)
        for where, kind, text in _fragments(doc):
            first = text.split()[0] if text.split() else ""
            if kind == "span" and first.startswith("--") and _OPTION_RE.match(first):
                seen_options.add(first)
                if first not in every_option:
                    errors.append(f"{where}: 单独提到的参数 `{first}` 在哪个子命令里都找不到")
    assert not errors, "文档里写到、代码里没有的：\n" + "\n".join(errors)
    assert seen, "一条命令都没抽出来，抽法坏了"
    assert not (REQUIRED_COMMANDS - seen), f"文档里还没教到这些命令：{sorted(REQUIRED_COMMANDS - seen)}"
    assert not (REQUIRED_OPTIONS - seen_options), f"文档里还没教到这些参数：{sorted(REQUIRED_OPTIONS - seen_options)}"


def _documented_statuses(doc: str) -> set[str]:
    """表头第一格是「状态」的表里，每行第一格的行内代码；再加紧跟在「状态」两个字后面的行内代码。"""
    found: set[str] = set()
    in_status_table = False
    for line in (REPO / doc).read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")] if line.lstrip().startswith("|") else []
        if not cells:
            in_status_table = False
        elif cells[0] == "状态":
            in_status_table = True
        elif in_status_table:
            found.update(_SPAN_RE.findall(cells[0]))
        found.update(re.findall(r"状态(?:为|是|名|值|停在)?\s*`([a-z][a-z0-9_]*)`", line))
    return found


def test_documented_statuses_exist() -> None:
    known = set(plan_triple.STATUS_EXPLAIN_ZH)
    for doc in DOCS:
        unknown = _documented_statuses(doc) - known
        assert not unknown, f"{doc} 里写到的状态名在代码里找不到：{sorted(unknown)}"
    missing = known - _documented_statuses("PLANNER_GUIDE.md")
    assert not missing, f"PLANNER_GUIDE.md 的状态表还缺这些状态该怎么办：{sorted(missing)}"


def test_plan_count_and_check_have_one_documented_form() -> None:
    """`plan-count`、`plan-check` 只教一种简化写法：`agent-broker plan-count/check <计划文件>`（对齐规则第 152 条）。"""
    one_form = re.compile(r"agent-broker\s+plan-(count|check)\s+<计划文件>")
    for doc in DOCS:
        taught: set[str] = set()
        for where, _kind, text in _fragments(doc):
            assert not re.search(r"-B\s+-m\s+agent_broker\.cli\s+plan-(count|check)", text), (
                f"{where}: 不再教 `-B -m agent_broker.cli plan-count/check` 这种冗长写法"
            )
            assert not re.search(r"python3?\s[^`]*agent_broker\.cli\s+plan-(count|check)", text), (
                f"{where}: 不教 `python3 … plan-count` 这种写法（默认的 python3 里没有这个包）"
            )
            taught.update(m.group(1) for m in one_form.finditer(text))
        assert taught == {"count", "check"}, f"{doc}: 还没按 `agent-broker plan-count/check <计划文件>` 教全（已有 {sorted(taught)}）"


def test_documented_plan_markers_match_code() -> None:
    """文档里教的固定标记、状态行的例子，照着写出来程序要认。"""
    for doc in DOCS:
        marker_seen = False
        for where, kind, text in _fragments(doc):
            if "plan-part1-end" in text:
                assert plan_text.PART1_END_MARKER in text, f"{where}: 第 1 部分结束标记写得和代码里不一样"
                marker_seen = True
            if "plan-body-end" in text:
                assert plan_text.PLAN_BODY_END_MARKER in text, f"{where}: 正文结束标记写得和代码里不一样"
            if kind == "block" and text.startswith("状态：") and "<" not in text:
                parts = plan_text.split_plan(f"# 标题\n\n{text}\n\n## 第 1 部分\n")
                assert parts.status_line == text, f"{where}: 这个状态行的例子不符合固定格式"
        assert marker_seen, f"{doc}: 还没写第 1 部分结束标记"


def test_documented_step_detail_header_matches_code() -> None:
    """文档里教的单步细节文件两行头，照着填真实值程序要认（T35d）。"""
    for doc in DOCS:
        text = (REPO / doc).read_text(encoding="utf-8")
        assert "主计划：" in text and "逻辑步骤：" in text, f"{doc}: 还没写单步细节文件的两行头写法"
        assert "plan-review status --plan <单步文件路径>" in text, f"{doc}: 还没写单步状态查看用法"
    sample = "主计划：wip/demo/plan.md\n逻辑步骤：1\n"
    header = plan_text.parse_step_detail_header(sample)
    assert header is not None
    assert header.main_plan_rel_path == "wip/demo/plan.md"
    assert header.step_id == "1"


def _walk_command_paths(
    parser: argparse.ArgumentParser, prefix: tuple[str, ...] = ()
) -> Iterator[tuple[str, ...]]:
    yield prefix
    for name, child in (_subparsers(parser) or {}).items():
        yield from _walk_command_paths(child, prefix + (name,))


def test_cli_help_all_commands_exit_zero(
    cli_parser: argparse.ArgumentParser, capsys: pytest.CaptureFixture[str]
) -> None:
    """顶层 `--help` 和所有子命令（含嵌套子命令）的 `--help` 都能正常打印并以 0 退出。"""
    checked: list[tuple[str, ...]] = []
    for path in _walk_command_paths(cli_parser):
        with pytest.raises(SystemExit) as exc:
            cli_parser.parse_args([*path, "--help"])
        assert exc.value.code == 0, f"`agent-broker {' '.join((*path, '--help'))}` 退出码为 {exc.value.code}"
        out = capsys.readouterr().out
        assert "usage:" in out, f"`agent-broker {' '.join((*path, '--help'))}` 没有打印 usage"
        checked.append(path)
    assert () in checked and len(checked) > 1
