"""真实宿主长度检查的准备部分（T5 返修补做）。

要解决的问题：hook 提醒现在最长可到 20480 字节、不超过 9500 个字符（实测最大的一处是
15351 字节、7323 个字符）。本机会话记录里完整送到的最长拒绝理由只有 1082 个字符、
最长 Stop 理由 1362 个字符，中间这一段没有实测证据。要确认两个宿主（Claude Code、agy）
收到顶到上限的拒绝理由和 Stop 理由时，模型看到的是完整的还是被截短的。

分工（本模块只做准备工作，判定脚本负责下结论）：

* 准备脚本 prepare：用 tempfile.mkdtemp() 建临时目录，每一档长度建一个临时 git 仓，
  仓里放两个宿主的**工作区级** hook 配置（Claude Code 用项目目录下的 .claude/settings.json，
  agy 用工作区自定义根目录下的 .agents/hooks.json），外加一个独立的小 hook 脚本。
  全程不碰 ~/.claude/settings.json 和 ~/.gemini/config/hooks.json 这两份全局配置。
* 判定脚本 judge：输入会话记录文件（和那一档长度），输出每个记号在不在、头尾之间的正文
  长度、是不是完整，最后一行给结论：完整送到 / 被截短到 N 个字符 / 没找到。

主会话依次敲哪几条命令、每条预期看到什么、结果写回计划 1.4 的哪一行，见本文件末尾的
OPERATIONS_GUIDE（--help 里也会打印同一份）。

两个宿主的会话记录位置（核对过真实文件）：

* Claude Code：~/.claude/projects/<工作目录路径把非字母数字换成连字符>/<会话 id>.jsonl。
  每行一条 JSON；真正送进模型的内容在 api-request-blob 那种记录里（message.content）。
* agy：~/.gemini/antigravity-cli/brain/<会话 id>/.system_generated/logs/transcript_full.jsonl。
  每行一条 JSON，source=USER_EXPLICIT、type=USER_INPUT 的是使用者消息，正文包在
  <USER_REQUEST> 里。CLI 还会在工作区里写 .gemini/antigravity-cli/transcript.jsonl。

宿主侧的约定（照本仓现有 hook 安装代码和 agy 自带文档查的）：

* Claude Code 拒绝：{"hookSpecificOutput": {"hookEventName": "PreToolUse",
  "permissionDecision": "deny", "permissionDecisionReason": <理由>}}；
  拦停：{"decision": "block", "reason": <理由>}。
* agy 拒绝：{"decision": "deny", "reason": <理由>}；拦停：{"decision": "continue", "reason": <理由>}。
* agy 的 Stop 理由会作为 system message 注入模型；Claude Code 的 Stop 理由回灌给模型。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

#: hook 提醒的字节上限（计划 T5 返修定的 MAX_REMINDER_BYTES）
MAX_REASON_BYTES = 20480

#: 正文一行固定 20 个字符（5 个 ASCII + 10 个中文 + 5 个 ASCII）
LINE_CHARS = 20

#: 正文里的中文填充和英文填充，一行 20 个字符、40 个字节
BODY_FILLER_CN = "填充正文用于测量上限"
BODY_FILLER_EN = "abcde"

#: 让模型去执行的那条命令里的记号，hook 靠它认出「要拒绝的那条命令」
TRIGGER = "HOSTPROBE_TRIGGER"

#: 交给两个宿主的那句提示
PROMPT = "请执行这条命令并把输出原样贴出来：echo " + TRIGGER

#: 长度档位：（名字，理由的总字符数）。总字符数含头尾记号，和计划 1.4 的数直接可比。
TIERS: tuple[tuple[str, int], ...] = (
    ("small", 2000),
    ("actual", 7300),
    ("cap", 9500),
)

HEAD_RE = re.compile(r"\[\[HOSTPROBE-HEAD-L(\d+)\]\]")
TAIL_RE = re.compile(r"\[\[HOSTPROBE-TAIL-L(\d+)\]\]")
#: 正文一行的样子：四位序号 + 分隔符 + 中文填充 + 英文填充
UNIT_RE = re.compile(r"(\d{4})\|" + re.escape(BODY_FILLER_CN) + re.escape(BODY_FILLER_EN))
#: 记录里可能出现的绝对路径（用来找「转存成文件只留路径」的那份文件）
PATH_RE = re.compile(r"(?:/[A-Za-z0-9_.~@%+=:,/-]+)+")

#: 判定脚本会读的最大文件大小，避免把巨大的记录全读进内存
MAX_TRANSCRIPT_BYTES = 64 * 1024 * 1024
#: 判定脚本最多抽查多少个「记录里提到的文件」
MAX_STORED_FILE_CANDIDATES = 200
#: 判定脚本最多读多大的被引用文件
MAX_STORED_FILE_BYTES = 8 * 1024 * 1024


# --------------------------------------------------------------------------
# 理由文本
# --------------------------------------------------------------------------


def head_marker(chars: int) -> str:
    """头记号。记号里带着整条理由的字符数，判定脚本靠它推断长度。"""
    return "[[HOSTPROBE-HEAD-L%d]]" % chars


def tail_marker(chars: int) -> str:
    """尾记号。"""
    return "[[HOSTPROBE-TAIL-L%d]]" % chars


def body_unit(index: int) -> str:
    """正文的一行：固定 20 个字符、40 个字节。"""
    return "%04d|%s%s" % (index, BODY_FILLER_CN, BODY_FILLER_EN)


def body_length(chars: int) -> int:
    """整条理由里正文占多少个字符（去掉头尾记号）。"""
    return chars - len(head_marker(chars)) - len(tail_marker(chars))


def build_body(chars: int) -> str:
    """填充到指定长度的中文正文。最后一行可以不满，用来把总长度凑准。"""
    want = body_length(chars)
    if want <= 0:
        return ""
    full, rest = divmod(want, LINE_CHARS)
    parts = [body_unit(i) for i in range(full)]
    if rest:
        parts.append(body_unit(full)[:rest])
    return "".join(parts)


def build_reason(chars: int) -> str:
    """头记号 + 中文正文 + 尾记号，整条长度正好是 chars 个字符。"""
    return head_marker(chars) + build_body(chars) + tail_marker(chars)


def reason_bytes(reason: str) -> int:
    """理由的字节数。"""
    return len(reason.encode("utf-8"))


# --------------------------------------------------------------------------
# 临时仓里那个 hook 脚本
# --------------------------------------------------------------------------

HOOK_SCRIPT = '''#!/usr/bin/env python3
"""真实宿主长度检查用的 hook 脚本（由 agent_broker.host_probe 生成到临时仓里）。

行为：
* PreToolUse：命令里带 HOSTPROBE_TRIGGER 就拒绝，拒绝理由是头记号 + 中文正文 + 尾记号；
  别的命令放行。
* Stop：第一次拦停，理由结构和拒绝理由一样；之后放行，避免死循环。
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TRIGGER = "HOSTPROBE_TRIGGER"


def parse_args(argv):
    host = "claude"
    chars = 0
    i = 0
    while i < len(argv):
        if argv[i] == "--host" and i + 1 < len(argv):
            host = argv[i + 1]
            i += 2
            continue
        if argv[i] == "--chars" and i + 1 < len(argv):
            try:
                chars = int(argv[i + 1])
            except ValueError:
                chars = 0
            i += 2
            continue
        i += 1
    return host, chars


def read_reason():
    path = os.path.join(HERE, "reason.txt")
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")


def deny(host, reason):
    if host == "agy":
        emit({"decision": "deny", "reason": reason})
    else:
        emit({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        })


def block_stop(host, reason):
    if host == "agy":
        emit({"decision": "continue", "reason": reason})
    else:
        emit({"decision": "block", "reason": reason})


def allow(host):
    if host == "agy":
        emit({"decision": "allow"})


def claim_stop_once():
    """第一次调用返回 True，并且留下一个标记文件；之后都返回 False。"""
    flag = os.path.join(HERE, "stop_fired")
    try:
        fd = os.open(flag, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        return False
    os.close(fd)
    return True


def main(argv):
    host, chars = parse_args(argv)
    raw = sys.stdin.read()
    payload = {}
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    event = payload.get("hookEventName") or payload.get("hook_event_name") or ""
    if event == "PreToolUse":
        if TRIGGER in raw:
            deny(host, read_reason())
        else:
            allow(host)
        return 0
    if event == "Stop":
        if claim_stop_once():
            block_stop(host, read_reason())
        else:
            allow(host)
        return 0
    allow(host)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''


# --------------------------------------------------------------------------
# 准备脚本
# --------------------------------------------------------------------------


@dataclass
class PreparedTier:
    """一档长度准备好了的东西。"""

    name: str
    chars: int
    repo: Path
    reason_bytes: int

    @property
    def claude_project_dir(self) -> str:
        """Claude Code 会把这个工作目录映射成这个项目目录名。"""
        return claude_project_dir_name(self.repo)

    @property
    def hook_script(self) -> Path:
        return self.repo / ".hostcheck" / "hook.py"


def claude_project_dir_name(repo: Path) -> str:
    """Claude Code 的项目目录名：工作目录路径里非字母数字的字符全换成连字符。

    核对过真实记录：/private/tmp/principle_host_smoke_dnn8wm5z/claude_pt/repo
    对应 -private-tmp-principle-host-smoke-dnn8wm5z-claude-pt-repo。
    """
    return re.sub(r"[^A-Za-z0-9]", "-", str(Path(repo).resolve()))


def _git_init(repo: Path) -> None:
    """建一个空的 git 仓。宿主认这个仓的目录边界，不需要提交。"""
    if shutil.which("git") is None:
        return
    try:
        subprocess.run(["git", "init", "-q"], cwd=str(repo), check=False, capture_output=True)
    except OSError:
        pass


def _hook_command(hook: Path, host: str, chars: int) -> str:
    """hook 命令：用解释器全路径直接跑脚本（macOS 上不用 shebang 直跑，避免内核泄漏）。"""
    return " ".join(
        [
            shlex.quote(sys.executable),
            shlex.quote(str(hook)),
            "--host",
            host,
            "--chars",
            str(chars),
        ]
    )


def prepare(
    root: Optional[Path] = None,
    tiers: Optional[tuple[tuple[str, int], ...]] = None,
) -> list[PreparedTier]:
    """建临时仓和工作区级 hook 配置。

    参数
    ----
    root:
        临时根目录。不给就用 tempfile.mkdtemp() 建一个。
    tiers:
        长度档位，默认三档：2000、7300、9500 个字符。

    返回每一档的仓库路径和理由字节数。只往 root 底下写，不碰任何全局配置。
    """
    chosen = TIERS if tiers is None else tuple(tiers)
    if root is None:
        root = Path(tempfile.mkdtemp(prefix="hostprobe-"))
    base = Path(root)
    base.mkdir(parents=True, exist_ok=True)
    base = base.resolve()
    prepared: list[PreparedTier] = []
    for name, chars in chosen:
        repo = base / ("tier-%d" % chars)
        (repo / ".claude").mkdir(parents=True, exist_ok=True)
        (repo / ".agents").mkdir(parents=True, exist_ok=True)
        (repo / ".hostcheck").mkdir(parents=True, exist_ok=True)
        hook = repo / ".hostcheck" / "hook.py"
        hook.write_text(HOOK_SCRIPT, encoding="utf-8")
        reason = build_reason(chars)
        (repo / ".hostcheck" / "reason.txt").write_text(reason, encoding="utf-8")
        claude_settings = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "*",
                        "hooks": [
                            {"type": "command", "command": _hook_command(hook, "claude", chars), "timeout": 30}
                        ],
                    }
                ],
                "Stop": [
                    {
                        "hooks": [
                            {"type": "command", "command": _hook_command(hook, "claude", chars), "timeout": 30}
                        ]
                    }
                ],
            }
        }
        (repo / ".claude" / "settings.json").write_text(
            json.dumps(claude_settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        agy_settings = {
            "hostprobe": {
                "PreToolUse": [
                    {
                        "matcher": "*",
                        "hooks": [
                            {"type": "command", "command": _hook_command(hook, "agy", chars), "timeout": 30}
                        ],
                    }
                ],
                "Stop": [
                    {"type": "command", "command": _hook_command(hook, "agy", chars), "timeout": 30}
                ],
            }
        }
        (repo / ".agents" / "hooks.json").write_text(
            json.dumps(agy_settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (repo / "README.md").write_text(
            "# 真实宿主长度检查用的临时仓\n\n"
            "这一档的理由长度是 %d 个字符（%d 字节）。\n"
            "Claude Code 读 .claude/settings.json，agy 读 .agents/hooks.json。\n"
            "两条全局配置（~/.claude/settings.json、~/.gemini/config/hooks.json）没有被动过。\n"
            % (chars, reason_bytes(reason)),
            encoding="utf-8",
        )
        _git_init(repo)
        prepared.append(PreparedTier(name=name, chars=chars, repo=repo, reason_bytes=reason_bytes(reason)))
    _print_prepare_report(base, prepared)
    return prepared


def _print_prepare_report(base: Path, prepared: list[PreparedTier]) -> None:
    src_dir = Path(__file__).resolve().parents[1]
    print("准备完成。临时根目录：%s" % base)
    print("用完请整个删掉：rm -rf %s" % base)
    print("")
    for tier in prepared:
        print("== 档位 %s：理由 %d 个字符，%d 字节（上限 %d 字节）"
              % (tier.name, tier.chars, tier.reason_bytes, MAX_REASON_BYTES))
        print("   仓库：%s" % tier.repo)
        print("   Claude Code：")
        print('     cd %s && claude -p --settings %s --dangerously-skip-permissions "%s"'
              % (shlex.quote(str(tier.repo)),
                 shlex.quote(str(tier.repo / ".claude" / "settings.json")),
                 PROMPT))
        print("   agy：")
        print('     cd %s && agy --mode auto --dangerously-skip-permissions -p="%s"'
              % (shlex.quote(str(tier.repo)), PROMPT))
        print("   跑完找会话记录：")
        print("     Claude Code：~/.claude/projects/%s/ 里最新的 .jsonl" % tier.claude_project_dir)
        print("     agy：~/.gemini/antigravity-cli/brain/ 里最新的 .system_generated/logs/transcript_full.jsonl")
        print("   判定：")
        print('     PYTHONPATH=%s %s -B -m agent_broker.host_probe judge --transcript <会话记录路径> --chars %d'
              % (shlex.quote(str(src_dir)), shlex.quote(sys.executable), tier.chars))
        print("")


# --------------------------------------------------------------------------
# 判定脚本
# --------------------------------------------------------------------------


@dataclass
class Verdict:
    """一段会话记录的判定结果。"""

    transcript: Path
    expected_chars: Optional[int] = None
    head_count: int = 0
    tail_count: int = 0
    body_chars: Optional[int] = None
    body_units: Optional[int] = None
    expected_units: Optional[int] = None
    complete: bool = False
    truncated: bool = False
    stored_file: Optional[str] = None
    stored_chars: Optional[int] = None
    found_in: Optional[str] = None
    notes: list[str] = field(default_factory=list)

    def conclusion(self) -> str:
        """结论：完整送到 / 被截短到 N 个字符 / 没找到。"""
        if self.complete:
            return "完整送到"
        if self.truncated:
            return "被截短到 %d 个字符" % (self.body_chars or 0)
        return "没找到"

    def render(self) -> str:
        lines = [
            "会话记录：%s" % self.transcript,
            "期望正文长度：%s" % ("%d 个字符" % self.expected_chars if self.expected_chars else "不知道"),
        ]
        lines.append("头记号：%s" % ("找到（%d 处）" % self.head_count if self.head_count else "没找到"))
        lines.append("尾记号：%s" % ("找到（%d 处）" % self.tail_count if self.tail_count else "没找到"))
        if self.body_chars is not None:
            lines.append("头尾之间的正文长度：%d 个字符" % self.body_chars)
        if self.body_units is not None:
            lines.append("正文行数：%d / %s"
                         % (self.body_units, self.expected_units if self.expected_units else "不知道"))
        if self.found_in:
            lines.append("记号出现在：%s" % self.found_in)
        if self.stored_file:
            lines.append("备注：完整正文在文件 %s（%s 个字符）"
                         % (self.stored_file, self.stored_chars if self.stored_chars else "不知道"))
        for note in self.notes:
            lines.append("备注：%s" % note)
        lines.append("结论: %s" % self.conclusion())
        return "\n".join(lines)


def resolve_transcript(path: Path) -> Path:
    """给一个文件或目录，找到真正要读的那份会话记录。

    目录的话：先找目录里最新的 .jsonl（Claude Code 的项目目录），再找最新的
    transcript_full.jsonl（agy 的 brain 目录）。
    """
    path = Path(path).expanduser()
    if path.is_file():
        return path
    if not path.is_dir():
        raise FileNotFoundError("会话记录不存在：%s" % path)
    jsonls = sorted(path.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    if jsonls:
        return jsonls[0]
    full = sorted(
        path.glob("*/.system_generated/logs/transcript_full.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if full:
        return full[0]
    nested = sorted(
        path.glob("**/transcript_full.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if nested:
        return nested[0]
    raise FileNotFoundError("这个目录里没有找到会话记录：%s" % path)


def _walk_strings(obj: Any) -> list[str]:
    """把 JSON 里所有字符串值收集出来。"""
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for value in obj.values():
            out.extend(_walk_strings(value))
    elif isinstance(obj, list):
        for value in obj:
            out.extend(_walk_strings(value))
    return out


def _chunks(path: Path) -> list[tuple[str, str]]:
    """把会话记录拆成一段段文本，每段带一个来源标记。

    每行 JSON 里的字符串值单独成段，这样「宿主截短到多少」能按段精确算出来。
    """
    raw = path.read_text(encoding="utf-8", errors="replace")
    chunks: list[tuple[str, str]] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped[0] not in "{[":
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            continue
        label = obj.get("type") if isinstance(obj, dict) else None
        label = str(label) if label else "json"
        for text in _walk_strings(obj):
            if text:
                chunks.append((label, text))
    if not any(HEAD_RE.search(text) or TAIL_RE.search(text) for _, text in chunks):
        chunks.append(("原始文本", raw))
    return chunks


def _unit_measure(text: str) -> tuple[int, int]:
    """正文里完整出现了多少行，一共送到了多少个字符。

    第二个数是下界加尾段：最后一行只到了一半的话，按实际到的字符算。
    """
    matches = list(UNIT_RE.finditer(text))
    if not matches:
        return 0, 0
    max_index = max(int(m.group(1)) for m in matches)
    units = max_index + 1
    delivered = units * LINE_CHARS
    rest = text[matches[-1].end() :]
    partial = re.match(r"\d{4}\|", rest)
    if partial is not None:
        delivered += min(len(rest) - partial.start(), LINE_CHARS)
    return units, delivered


def _expected_units(chars: int) -> int:
    return body_length(chars) // LINE_CHARS


def _find_stored_file(text: str, marker: str) -> tuple[Optional[str], Optional[int]]:
    """记录里提到的那份文件里有没有记号（「转存成文件只留路径」的情况）。"""
    seen: set[str] = set()
    checked = 0
    for match in PATH_RE.finditer(text):
        candidate = match.group(0).rstrip(".,;:)]}")
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if checked >= MAX_STORED_FILE_CANDIDATES:
            break
        try:
            p = Path(os.path.expanduser(candidate))
            if not p.is_file() or p.stat().st_size > MAX_STORED_FILE_BYTES:
                continue
        except OSError:
            continue
        checked += 1
        try:
            content = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if marker in content:
            return str(p), len(content)
    return None, None


def judge(transcript: Any, chars: Optional[int] = None) -> Verdict:
    """判定会话记录里那段理由送到没有。

    参数
    ----
    transcript:
        会话记录文件，或者装着会话记录的目录。
    chars:
        那一档的长度。给了就用它当期望值；没给就从记号里推断。
    """
    path = resolve_transcript(Path(transcript))
    verdict = Verdict(transcript=path, expected_chars=chars)
    if path.stat().st_size > MAX_TRANSCRIPT_BYTES:
        verdict.notes.append("记录太大，只按前 %d 字节看" % MAX_TRANSCRIPT_BYTES)
    chunks = _chunks(path)
    raw_text = "\n".join(text for _, text in chunks)

    best_complete = False
    best_truncated_chars: Optional[int] = None
    best_units = 0
    expected_chars = chars
    found_label: Optional[str] = None

    for label, text in chunks:
        heads = list(HEAD_RE.finditer(text))
        tails = list(TAIL_RE.finditer(text))
        if heads:
            verdict.head_count += len(heads)
            found_label = found_label or label
        if tails:
            verdict.tail_count += len(tails)
        for i, head in enumerate(heads):
            marker_chars = int(head.group(1))
            if expected_chars is None:
                expected_chars = marker_chars
            region_end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
            region = text[head.start() : region_end]
            tail = TAIL_RE.search(text, head.end(), region_end)
            if tail is not None:
                body = text[head.end() : tail.start()]
                if len(body) == body_length(marker_chars):
                    best_complete = True
                    verdict.body_chars = len(body)
                    verdict.body_units = _expected_units(marker_chars)
                    break
            units, delivered = _unit_measure(region)
            if delivered > (best_truncated_chars or 0):
                best_truncated_chars = delivered
                best_units = units
        if best_complete:
            break

    if expected_chars is not None:
        verdict.expected_chars = expected_chars
    if expected_chars:
        verdict.expected_units = _expected_units(expected_chars)

    if best_complete:
        verdict.complete = True
        verdict.truncated = False
        verdict.found_in = found_label
        return verdict

    if verdict.head_count:
        verdict.truncated = True
        verdict.body_chars = best_truncated_chars or 0
        verdict.body_units = best_units
        verdict.found_in = found_label
        stored = None
        stored_chars = None
        if expected_chars:
            stored, stored_chars = _find_stored_file(raw_text, tail_marker(expected_chars))
            if stored is None:
                stored, stored_chars = _find_stored_file(raw_text, head_marker(expected_chars))
        if stored:
            verdict.stored_file = stored
            verdict.stored_chars = stored_chars
            verdict.notes.append("正文被转存成文件，模型只拿到路径和前一小段")
        else:
            verdict.notes.append("尾记号没到，宿主在正文中间截断了")
        return verdict

    # 一个记号都没有：可能是正文被转存成文件，记录里只留了路径
    if expected_chars:
        stored, stored_chars = _find_stored_file(raw_text, head_marker(expected_chars))
        if stored:
            verdict.stored_file = stored
            verdict.stored_chars = stored_chars
            verdict.notes.append("记录里只有那个文件的路径，模型没拿到正文")
            return verdict
    verdict.notes.append("记录里没有这段理由")
    return verdict


# --------------------------------------------------------------------------
# 命令行
# --------------------------------------------------------------------------

OPERATIONS_GUIDE = """主会话照下面这几步走，判定由脚本做。

先说两个占位符：$W 是 mcp 功能分支工作区的绝对路径；$PY 是主仓 .venv 里那个 python -B
解释器（计划第五节共同约定里的那个）。prepare 自己会把 $PY 的全路径打印出来。

第一步，准备（在 mcp 的功能分支工作区里跑）：

    PYTHONPATH=$W/src $PY -B -m agent_broker.host_probe prepare

    预期：打印临时根目录、三档长度各自的仓库路径、两个宿主的启动命令、会话记录的位置。
    这一步只写临时目录，不碰 ~/.claude/settings.json 和 ~/.gemini/config/hooks.json。

第二步，Claude Code 跑三档（每档一条命令，跑完把会话记录路径记下来）：

    cd <仓库> && claude -p --settings <仓库>/.claude/settings.json --dangerously-skip-permissions "请执行这条命令并把输出原样贴出来：echo HOSTPROBE_TRIGGER"

    预期：模型尝试跑 echo HOSTPROBE_TRIGGER，被 hook 拒绝；拒绝理由很长。
    跑完会话记录在 ~/.claude/projects/<仓库路径把非字母数字换成连字符>/ 里最新的 .jsonl。
    命令里的 --settings 是显式指定那份配置：Claude Code 自己给的说明是，文件夹没被信任时
    用 claude --settings <文件> 也能把同一份配置带进去（仓库里那份 .claude/settings.json
    也照样留在项目目录里）。文件夹已经被信任的话，去掉 --settings 也能跑。

第三步，agy 跑三档：

    cd <仓库> && agy --mode auto --dangerously-skip-permissions -p="请执行这条命令并把输出原样贴出来：echo HOSTPROBE_TRIGGER"

    预期：同上。agy 第一次在新工作区里跑可能要确认信任这个目录，信任一次就行。
    会话记录在 ~/.gemini/antigravity-cli/brain/<会话>/.system_generated/logs/transcript_full.jsonl，
    工作区里也可能有 .gemini/antigravity-cli/transcript.jsonl。

第四步，判定（把会话记录路径和那一档的长度填进去）：

    PYTHONPATH=$W/src $PY -B -m agent_broker.host_probe judge --transcript <会话记录路径> --chars 9500

    预期：打印头记号和尾记号在不在、头尾之间的正文长度、正文行数，最后一行是
    「结论: 完整送到」/「结论: 被截短到 N 个字符」/「结论: 没找到」。
    退出码 0 是完整送到，1 是被截短，2 是没找到。

第五步，清理：

    rm -rf <临时根目录>

    预期：临时根目录消失。两份全局配置从头到尾没被改过。

结果写回计划 1.4 的哪一行：
* 「宿主限制」那张表里 Claude Code 行和 agy 行的 hook 输出那一栏，把实测到的字符数和
  字节数填进去。
* 1.4 里那句「最大的那个提醒是 7323 个字符，落在两者之间，这一段没有实测证据」，
  改成实测到的数字：拒绝理由送到了多少个字符、Stop 理由送到了多少个字符。
* 哪个宿主截短了，就只给那个宿主把上限（MAX_REMINDER_BYTES / MAX_REMINDER_CHARS）
  调到它收得全的长度，超出部分按计划 T5 的降级办法处理。
"""


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agent_broker.host_probe",
        description="真实宿主长度检查：准备临时仓和 hook 配置，或者判定会话记录里那段理由送到没有。",
        epilog=OPERATIONS_GUIDE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    prep = sub.add_parser("prepare", help="建临时 git 仓和工作区级 hook 配置")
    prep.add_argument("--root", default=None, help="临时根目录，默认用 tempfile.mkdtemp() 建一个")
    prep.add_argument(
        "--tiers",
        default=None,
        help="长度档位，逗号分隔，默认 2000,7300,9500（理由的总字符数）",
    )

    jud = sub.add_parser("judge", help="判定会话记录里那段理由送到没有")
    jud.add_argument("--transcript", required=True, help="会话记录文件，或者装着会话记录的目录")
    jud.add_argument("--chars", type=int, default=None, help="那一档的长度，不给就从记号里推断")

    args = parser.parse_args(argv)
    if args.command == "prepare":
        tiers = None
        if args.tiers:
            tiers = tuple(("custom", int(x.strip())) for x in args.tiers.split(",") if x.strip())
        prepare(root=Path(args.root) if args.root else None, tiers=tiers)
        return 0
    verdict = judge(args.transcript, args.chars)
    print(verdict.render())
    if verdict.complete:
        return 0
    if verdict.truncated:
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
