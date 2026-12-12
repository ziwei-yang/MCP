# 计划任务背景与职责（阶段一：补全第 1 部分逻辑步骤）

## 一、明确目的（Goal — 已由使用者确认）

解决 AI（包括 AGY / Claude Code 主对话，以及 `agent-broker` 派出的所有子代理）在长会话和上下文压缩（compaction）之后，**反复遗忘各类做事原则**的问题。

覆盖范围不是某一条单一规则，而是全部规则家族：
1. 架构设计原则（`hft_zwy/doc/05_design_principles.md`）
2. 协作、思考与计划原则（`rules/01_collaboration_and_plan.md`，含 Python/Shell 脚本与 C++ 同等待遇、先查证据、先追根因、拒收最小粒度、不擅自加锁、进度图衔接上一张）
3. 实现、测试、交活与 Git 原则（`rules/02_execution_and_git.md`，含先写 `failing test`、修一处 bug 时把整类边界测全、禁止找一个改一个/点状补测、禁止跳过合法输入、交活前实查做三问自检）
4. 运维、进程与密钥安全原则（`rules/03_safety_principles.md`）
5. 语言表达与写作规范（`rules/writing_and_glossary.md`，说人话、coding/系统术语留英文、不自造缩写怪词）

最终目标：即使会话跑了上千轮、经历多次上下文压缩，或者面对看似“只改几行的小脚本”，主对话和子代理在做每一类具体动作前，都能可靠地想到并查到该动作对应的全部原则，不再滑坡。

## 二、明确方向（Direction — 已由使用者确认）

核心方向：**建立一个「像字典一样的规则目录」（按“当前要做什么动作/场景”反查规则）+ 配套的触发与防遗忘机制**，让主对话在做事时自动想到去查这本字典，看这件事该遵循哪些规则，然后再动手：

1. **按动作/场景组织的“规则字典目录”**（核心理念）：
   - 不是把 2.7 万字全文硬塞进上下文（会导致注意力稀释），也不是靠出一次事补一条零散补丁。
   - 而是像字典目录一样，把常驻在眼前的部分压缩成极简的「动作 → 必守核心条款 + 查表入口」索引，把几万字正文留在原单一维护点按需精确查阅。
2. **让主对话在做事时“自动想到去查”的机制保障**：
   - 结合客户端常驻规则、现有 `agent-broker` 的 `principle_hook.py` 提醒机制（AGY `PreInvocation` / `PreToolUse` / `Stop`、Claude Code `SessionStart(compact)` / `PreToolUse` / `PostToolUse` / `Stop`）以及子代理开场规则注入（`rules.py`），解决：
     - 上下文压缩后规则正文蒸发；
     - 现有 hook 只提醒了 `doc/05_design_principles.md` 而完全漏掉 `rules/01..03` 和表达规范；
     - 固定长文本反复贴容易看麻木，需要研究如何在关键动作节点（例如改代码/脚本前、派 subagent 前、压缩恢复后、交活汇报前）精准触发查字典或拦截明显红线。
3. **尊重现有仓库单一维护点与设计纪律**：
   - 原则正文唯一维护点仍是 `/Users/hft/Proj/01_shared_headers/rules/`（经 `sync_rules.sh` 单向同步到 `hft_zwy/rules/` 和 `websocket_pb/rules/`），架构设计仍只放在人类文档 `doc/`，不复制冗余真相源。
   - 不增加多余的维护负担，改动要清晰、可验证、可回滚。
   - 默认不引入新锁结构；非共享私人团队环境不防恶意破坏（交易所 API 密钥除外）。

## 三、已核实的现状背景（只读参考路径）

你可以在自己的隔离 worktree 内检查 `/Users/hft/Proj/mcp` 代码，并**只读**参考以下本机真实路径核实细节（严禁直接写入任何原仓库路径）：

1. **全局常驻规则（永不随压缩消失）**：
   - `/Users/hft/.gemini/config/GEMINI.md`（6.6 KB，AGY 全局规则；AGY 单文件上限 24 KB，总规则预算 20k tokens）
   - `/Users/hft/.claude/CLAUDE.md`（7.4 KB，Claude Code 全局规则）
2. **现有客户端 Hooks 配置**：
   - AGY：`/Users/hft/.gemini/config/hooks.json`（已配 `PreToolUse` 拦原生 subagent、`PreInvocation` 跑 `principle_hook.py agy` 每 8 次调用提醒、TG 通知、tmux 标题）
   - Claude Code：`/Users/hft/.claude/settings.json`（已配 `SessionStart(compact)` 跑 `principle_hook.py claude-compact`、`PostToolUse` 跑 `principle_hook.py claude-post-tool` 每 8 次提醒、`PreToolUse` 拦原生 Agent/Task）
   - AGY Hooks 与 Rules 能力说明：`/Users/hft/.gemini/antigravity-cli/builtin/skills/agy-customizations/docs/hooks.md` 与 `docs/rules.md`
3. **`agent-broker` 现有原则发现与提醒实现（在当前 worktree 内）**：
   - `src/agent_broker/principle_hook.py`（hook 入口，支持 `agy`、`agy-worker`、`claude-compact`、`claude-post-tool`）
   - `src/agent_broker/principles.py`（从 `AGENTS.md` 提取最多 16 个 `.md` 引用，抓取其中的 `<!-- principle-card:start/end -->` 或 `## TL;DR`，当前 `MAX_CARD_BYTES = 1800`）
   - `src/agent_broker/rules.py`（给每个子代理拼接开场规则头：内联 `AGENTS.md` + 最多 `PREAMBLE_TLDR_MAX_BYTES = 1600` 的 `principle_tldr` + 只列 `rules/*.md` 文件名列表而不内联正文）
4. **已实测确认的 4 个故障根因**：
   - `rules/01_collaboration_and_plan.md`（8.8 KB）、`02_execution_and_git.md`（5.2 KB）、`03_safety_principles.md`（2.0 KB）、`writing_and_glossary.md`（3.5 KB）在 `AGENTS.md` 里只是纯文字路径，启动和压缩后**不会自动进上下文**。
   - 整个三仓里**只有 `/Users/hft/Proj/hft_zwy/doc/05_design_principles.md` 有 `## TL;DR`（1,506 B）**，`rules/01..03` 全都没有 `## TL;DR` 或 `principle-card` 标记，导致 `principle_hook.py` 跑了上千次，每一次都只提醒了 C++ 架构原则，一次都没提醒过做事/计划/测试/安全原则。
   - `~/.cache/agent-broker-hooks/state.json` 显示 `hft_zwy` 长会话常跑到 900～2,000 次调用，经历多次上下文压缩，压缩后 `rules/01..03` 原文已清空。
   - 遇到 Python/Shell 脚本小修（如 `> 18` 改 `> 19`、修 `<UTC>` 误报），眼前只有 C++ 架构提醒，模型多次跳过计划直接动手，且只针对单个报错点补测试而非排查整类边界。
5. **兄弟仓库入口文件（只读参考）**：
   - `/Users/hft/Proj/01_shared_headers/rules/`（唯一维护源 + `sync_rules.sh`）
   - `/Users/hft/Proj/01_shared_headers/AGENTS.md`（2.5 KB）
   - `/Users/hft/Proj/hft_zwy/AGENTS.md`（4.5 KB）、`CLAUDE.md`（`@AGENTS.md`）
   - `/Users/hft/Proj/websocket_pb/AGENTS.md`（4.2 KB）、`CLAUDE.md`（`@AGENTS.md`）

## 四、本轮唯一职责与交付要求（`part1_logic`）

请你**只完成计划第 1 部分（目的、方向、逻辑步骤 + 末尾原则快照）**：
1. 核对以上目的与方向是否完整清晰；确认完整后，围绕「像字典一样的规则目录 + 让主对话与子代理在做事前自动想到去查」的大方向，设计出清晰、可落地的 **Part 1 逻辑步骤**（逻辑层面的分步流程与设计取舍，说明每一步做什么、输入输出是什么、怎么用实际场景验收、怎么回滚，如果有需要使用者拍板的逻辑分叉明确列出 A/B 选项与优缺点）。
2. 全文必须用**自然通俗的简体中文大白话**（“说人话”，不自造生僻两三字缩写怪词，coding/系统术语如 `hook`、`compact`、`PreToolUse`、`failing test`、`glob`、`diff`、`worktree`、`SSOT` 等直接保留英文原文）。
3. **严格禁止写第 2 部分技术代码细节**（不写具体函数签名、代码 diff、正则表达式、具体行号改动计划或命令行实现脚本）。
4. 在第 1 部分最末尾附上简洁的「本计划原则快照（AI 缓存，人可略过）」，列出本计划需要遵守的核心原则条目。
5. 请在最终回复中直接给出完整的第 1 部分正文（如果也在 worktree 里存了草稿文件，一并报出路径）。
