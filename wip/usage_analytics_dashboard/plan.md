# 计划：AI 用量数据补全、效率评估与定期回顾 Dashboard（v3）

> 状态：第 1 部分 v3（已彻底收口 R1 + R2 双路评审全部 P0/P1/P2，第 1 部分已收敛，第 2 部分已起草待双路评审）  
> 仓库：`/Users/hft/Proj/mcp`（`agent-broker`）

---

## 第 1 部分：目的、核心问题、方向与逻辑步骤

### 一、目的
把多引擎、多账号的真实用量与产出数据完整沉淀下来，做成一套**标准化、可定期回顾的量化分析流程与可视化 Dashboard**，用来持续支撑三类核心决策：
1. **防厂商暗亏**：用可复核的客观数据抓出“额度偷偷缩水”“后台暗调效率变慢/变啰嗦”“回答质量悄悄下降”，同时统计各家“免费提前重置”的慷慨度。
2. **用数据校准调度参数**：用历史真实单任务消耗分布反推并校准拍脑袋定下的参数（如 `inflight_hold_5h_pct` / `inflight_hold_7d_pct`、主对话预留、权重与错峰策略），减少任务跑到一半额度耗尽白费整段思路的情况。
3. **指导订阅花钱与角色分工**：看清每个订阅的真实有效产出与性价比（ROI），知道哪个角色该派给谁、哪些订阅该升级、保留或缩减。

### 二、必须回答的 7 大核心问题（含防误判口径）
1. **有没有偷偷缩水？（真实额度单价趋势）**
   - 合并**子代理（含标定题）+ 本机主对话**（严格去重，绝不重复计算子代理），按**官方 API 价格加权等值成本 / 1%**（保留 `input`/`cache_read`/`cache_write`/`output` 原始分量，样本充足后可反推厂商隐含权重），分白天高峰 vs 夜间离峰、分调用通道，按完整重置周期画趋势线。
   - **防误判护栏**：① 单独计算“**未归因 / 外部百分比增量**”（如网页端、手机端或暂未采集的主对话用量），未归因占比高时禁止判“缩水”；② 结合手工维护的**订阅信息配置**，在换套餐/升级/降级节点分段统计，防止把换套餐误判为缩水；③ 配额表长期钉死在 100%（饱和）或累计燃烧 `< 10%` 时直接置灰不判缩水。
2. **谁的 Token 使用效率最高？厂商有没有暗调效率或偷偷降质量？**
   - **双轨证据体系**：
     - **轨道 A（自然双路受控对比）**：利用相同 `parent_task_id` 的双路审核任务，仅在两路均成功的配对样本上对比单位消耗与单路结构化结论分歧率，同时并排展示各自失败率以防幸存者偏差；明确标注自然双路主要覆盖审核（无自然双路的模型/角色在**剔除标定题后**的同角色同时段分布下对比，标为弱证据）。
     - **轨道 B（每周固定小型标定题，用户已拍板加入）**：每周（或手动触发）用 2–3 道固定的轻量标定题（带客观标准检查点），固定使用 `explore` 只读角色与专用极简目录（不含会随业务变动的 `AGENTS.md`/`rules/` 规则注入），逐一针对**当前已启用的模型**各跑一次（未启用账号如 `kimi` 标“未启用”直接跳过）。
     - **标定题严格隔离与防误判规则**：
       1. 每道标定任务必带专用标记（与普通任务及双路降级任务明确区分）：**只进入轨道 B 趋势与问题 3 同题配对速度**；统计问题 3 同角色耗时、问题 5 单任务分位数（`inflight_hold`）、问题 6 浪费结构与 ROI、问题 7 换新采纳率及轨道 A 弱证据分布时**一律剔除标定任务**；同时其真实消耗仍计入问题 1 的已归因用量，并在问题 6 单独列为“**标定开销**”，避免抬高未归因占比。
       2. 标定运行结果严格区分“答题通过 / 答题质量不达标”与“未跑 / 额度阻断 / 429 / 驱动异常”，绝不把额度不足算成模型降质。
       3. 每次标定记录当时的最终完整注入 prompt 的 `prompt_sha256`、`model_id`、`effort`、CLI 版本与峰谷时段；轨道 B 跨周趋势**只在同一 `prompt_sha256` 样本上对比**，多周滚动看趋势（单周不下结论），prompt、版本或配置变更时像换套餐一样分段标注。
3. **谁干活最快？高峰和低谷速度差多少？**
   - 严格区分两个指标，绝不混比：
     - **同角色端到端耗时**：剔除标定题后，只在同角色内部比较（避免 `implement`/`test` 里跑编译测试的长耗时与只读 `review` 混比误伤模型），拆出高峰期与低谷期分布。
     - **同题配对速度**：在双路同题和固定标定题的受控样本上，对比隐含速度（及可行时的逐条消息生成速度），结合 Token 效率算出单位时间真实有效产出。
4. **哪家厂商最大方？（免费提前 Reset 排行）**
   - 自动检测 `used_7d` 异常回落事件，严格拆为三类，且要求**连续 ≥2 次采样确认**以排除单次探测抖动：
     1. **提前清零 / 重新定锚**（早于原 `resets_7d` 归零且重置点前移/重设，且未命中换套餐记录）→ 计入慷慨度；
     2. **部分回血**（`resets_7d` 不变但 `used_7d` 明显下降，且未命中换套餐记录）→ 计入慷慨度；
     3. **换套餐 / 套餐变更**（命中订阅信息配置中的变更日期）→ 排除，不计入免费赠送。
   - 对已知将 5h 滚动窗口映射到 7d 字段（或窗口口径未确认）的 scope，在确认窗口类型前置灰问题 4，防止滚动窗口自然回落被误判为“部分回血”。
   - 汇总各家免费赠送次数与白送百分比，排出厂商慷慨度榜单。
5. **我们的调度参数拍得准不准？（防半途断气浪费）**
   - 剔除标定题后，按“模型 × 角色”统计单次任务的真实消耗分位数（中位数、P90、P95），对照当前内置/配置的 `inflight_hold_5h_pct`、`inflight_hold_7d_pct` 与主对话预留线，统计因中途额度耗尽/429 导致的半途失败浪费量，输出带数据支撑的参数校准建议（仅提建议，不自动改写线上配置）。
   - **防失真护栏**：对确实拿不到 token 的记录（含失败/超时/取消、超过 `log_retention_days` 已清理日志，以及 12-03 之前无 token 字段的历史已完成记录），一律单独列为**“消耗未知”**，绝不当作 `0` 混入单价、分位数或浪费统计。
6. **钱和额度到底浪费在哪里？各订阅值不值？**
   - 分解浪费结构（剔除标定题并单列“标定开销”）：多轮上下文滚雪球（各 turn 涨幅）、`implement` 空补丁占比（运维/部署活混进写代码池）、失败/取消/超时任务的隐形消耗（含已提取与消耗未知两栏）、周期重置时到期未用完浪费百分比、打满后被迫空窗的小时数。
   - 读取**订阅信息配置**中的月费，计算每个订阅的**每周 API 等值产出 vs 订阅成本（ROI）**，并输出当前周期的**燃尽预测**（按现速预计何时打满、是否提前空窗；饱和钉死时置灰不误报）。
7. **流程与习惯改进到底有没有生效？**
   - 剔除标定题后，追踪“建议开新任务（`start_new_task`）”后的真实采纳率，以及瘦上下文/规则调整前后的有效产出变化。

### 三、总体方向与边界
1. **先补准数据，再谈分析与告警**：对每个指标显式附带**数据状态标签**（正常 / 样本不足 / 配额饱和钉死 / 未归因占比过高 / 字段或历史窗口暂缺），不达门槛一律置灰，绝不出假结论。
2. **只读旁路分析，绝不影响线上调度**：历史汇总、统计计算与 Dashboard 渲染都在独立命令中离线完成，对 `agent-broker` 正常派活零额外阻塞。
3. **隐私与凭据红线**：扫描本机主对话日志时，**只读取时间戳、会话 ID、消息/请求 ID、模型名与 token 数值**，绝不读取、存储或输出任何对话正文、提示词或凭据。
4. **保留现有运行底线（不收紧 `turn_timeout_seconds`）**：保留当前超长任务容忍度，绝不收紧超时配置；所有调度参数微调均由报告输出建议，由人工确认后再改。
5. **双端输出**：同时提供**本地静态离线 HTML Dashboard**（交互图表 + 对比表，浏览器打开即看）和**终端简洁摘要报表**（支持按周/按月/自定义窗口定期回顾）。
6. **不新增锁**：统计与导出全走 SQLite 只读视图或现有事务写入路径，不引入新锁。
7. **信任边界**：本机为团队私有非共享环境，不做防恶意篡改类过度防御。

### 四、逻辑步骤（先逻辑，不写代码细节）
1. **第一步：补全数据采集底座与订阅信息配置**
   - **订阅信息配置**：建立一份轻量、人工维护的订阅档案（账号、套餐名、月费/周期价、生效起止日期、窗口类型标注），作为 ROI 分母、换套餐识别与滚动窗口排除依据。
   - **配额历史与提前 Reset 记录**：保持 `quota_history` 长期留存不清理，新增提前重置判定逻辑（区分提前清零、部分回血与换套餐，连续 ≥2 次采样确认）。
   - **失败/取消/超时任务即时补采（不受 3 天日志 GC 截断）**：在任务以失败、取消、429 或超时结束的当场（或在 GC 清理 3 天日志之前），对支持逐条消息 `usage` 的引擎从全日志累加已消耗 token 持久化落库；对日志完全无 `usage` 或超过 3 天历史已清理的记录明确标记为“消耗未知”，绝不填 0 污染统计。
   - **主对话只读增量汇总（严格防重）**：扫描本机主对话数据源（Claude `projects/*.jsonl` 按消息/请求 ID 去重、mcode 本机库实测字段后按 broker 会话 ID 剔除子代理并区分原生子代理、以及可行时的 Codex/AGY 本地元数据），只存聚合数值，并显式计算未归因百分比。
   - **结局与双路结构化标签**：补齐双路审核每路的独立结构化结论（老数据缺该字段时如实标“历史缺失”，不假装 0% 分歧）、`implement` 是否空补丁标记，以及换新建议采纳判定。
2. **第二步：建设统一口径、7 大指标引擎与固定标定题机制**
   - 维护官方 API 参考单价表与加权等值计算引擎，实现上述 7 大核心问题的标准化统计、标定题隔离口径、数据状态标签与参数校准建议生成。
   - 设计并实现 2–3 道轻量的**固定小型标定题**（只读角色、带专用标记与客观自动检查点、跳过未启用账号、区分额度阻断与答题失败、记录模型/effort/CLI 版本，支持一键手动或周度定时执行）。
3. **第三步：建设终端报表 + 本地 HTML Dashboard 定期回顾流程**
   - 提供单条 CLI 命令，一键输出终端摘要并生成自包含的本地 HTML Dashboard（覆盖 7 大主题：缩水曲线与未归因占比、同题双路与标定题效率/质量趋势、同角色耗时与峰谷速度、厂商慷慨度排行、单任务分位数与 `inflight_hold` 校准表、浪费分解与 ROI/燃尽预测、流程采纳率）。
   - 支持保存带日期的历史报告快照，便于每周定期复盘对比。
4. **第四步：用真实历史数据与首轮标定题跑通基线体检**
   - 在已有 19 天执行数据 + 9 天 token 数据 + 最近 3 天可回捞失败日志 + 持续积累的配额曲线上验证全套统计与去重逻辑（历史超出可回捞窗口的部分如实标“消耗未知”），跑通第一轮固定标定题，向用户交付第一版基线 Dashboard 并由用户拍板后续调参动作。

---

## 第 2 部分：技术方案（纯技术细节）

> 严格遵循第 1 部分 v3 的目的、7 大问题口径、边界与四步逻辑步骤；本部分只写「文件 / SQLite 迁移 / YAML 配置 / 模块接口 / 分步实施 / 验收测试」。
> 全部行号基于当前仓库实测（`/Users/hft/Proj/mcp`）。

---

## 0. 硬约束复核清单（每一步都必须满足）

| 约束 | 落地方式 |
|---|---|
| 不新增锁 | 只读分析一律 `sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)`（沿用 `usage_report.py:109` 既有做法）；写入只走 `BrokerDB.immediate()`（`db.py:314` 现有 `BEGIN IMMEDIATE`）。不引入新文件锁、新事务类型、新连接池。 |
| 不收紧 `turn_timeout_seconds` | 不触碰 `config.py:326`（默认 `59940`）与 `runner.py:1418` 的调用；T0 加回归断言锁死该默认值。 |
| 不破坏 `config.yaml` 向后兼容 | `schema_version` 保持 `1`（`config.py:238`），不新增任何必填键；新配置全部走独立 sidecar（沿用 `planner_policy.yaml` / `tier_schedule.yaml` / `review_policy.yaml` 的既有约定）。 |
| 只读旁路、零阻塞 | 只读报表子命令（`dashboard`、`usage-report`）在 `svc = BrokerService()` 之前 early-return（沿用 `cli.py:320` 模式），不触发 config publish、不触发任何锁；写入/执行类子命令（`usage-backfill`、`mainchat-scan`、`benchmark`）复用既有 `BrokerDB.immediate()` / `BrokerService`，同样不新增锁。 |
| 隐私红线 | 主对话扫描只读白名单键：时间戳、session id、message/request id、模型名、token 数值；正文/提示词/凭据字段在解析层直接丢弃，不进内存结构、不落盘、不进日志。 |
| 绝不填 0 | 无 usage 一律 `token_status='unknown'`，四列保持 `NULL`；所有统计把 `unknown` 单列，不进单价/分位数/浪费。 |
| 不自动改线上配置 | 参数校准只产出 `suggest_*` + `current_*` + `delta_*`，报告末尾固定打印「需人工确认」。 |

---

## 1. 实测现状（写方案前已逐条核实）

### 1.1 `state.db`（`~/.local/state/agent-broker/state.db`，只读实测）

| 项 | 实测值 |
|---|---|
| `attempts` 总量 | 2927（`completed` 2618 / `failed` 267 / `cancelled` 35 / `running` 7） |
| driver 分布 | agy 791 / claude 834 / codex 803 / minimax 499 |
| 四列 token 全 `NULL` | **1212 条（41.4%）**；其中 `completed` 909 / `failed` 261 / `cancelled` 35 / `running` 7 |
| `attempts.log_path` 非 NULL | **0 条**（列已存在于 `db.py:182`，但 `cas_complete_attempt` / `cas_handle_429` / `cas_finalize_reaped` 三条写入路径都没写它） |
| token 最早出现时间 | `1796245401`（≈12-03），与「12-03 前无 token 字段」一致 |
| `tasks` / 有 `session_id` | 1745 / 1556 |
| `turns` | 3105 |
| 双路评审 | 115 个父任务、246 个子任务（`tasks.parent_task_id`） |
| `quota_history` | 998 行 / 6 个 scope，**仅覆盖约 2.3 天**（最早 `1796837382`） |
| `quota_snapshots` 里的 scope | 比 history 多一个 `agy:…:argon`（无 history 行） |
| `reviews` / `apply_journals` | 40 条（approved 9 / changes_requested 27 / blocked 1 / failed 2 / cancelled 1）；`applied` 109 |
| 失败 error_code 分布 | `protocol_error` 144 / `task_failed` 44 / `timeout` 42 / `quota_exceeded` 16 / `permission_error` 9 / `auth_error` 6 / `auth_identity_mismatch` 6 / NULL 42 |

### 1.2 日志（`{state_dir}/logs/`）

- 命名实测为 `{task_id}_t{turn_id}_{attempt_id}.log`（`runner.py:1361`），stderr 为同名 `.err.log`。
- 磁盘现有 **742 份 stdout 日志，全部能按命名匹配到 `attempts.attempt_id`（未匹配 0）**；最老 12-05 11:33、最新 12-12 08:49，仅 6 份超过 3 天。
- **可回捞窗口实测**：1212 条 NULL-token 记录中，只有 **29 条**日志仍在磁盘；其余 ~1183 条已被 GC 或早于留存期。
- ⚠️ 现有解析走 `_read_log_bounded`（`runner.py:133`），超 `max_log_bytes`（10MB）时只保留 head 64KB + tail，**中段 usage 事件会被丢弃** → 补采必须整文件流式扫描，不能复用该函数。

**各驱动日志的 usage 载体（实测）**：

| driver | 逐条载体 | 聚合载体 | 去重键 | 备注 |
|---|---|---|---|---|
| claude | `type=="assistant"` 的 `message.usage` | `type=="result"` 的 `usage` | `message.id`（缺失回退 `request_id` → `uuid`） | 实测样本 28 个 id 中 **19 个重复**（流式重发），必须去重且同 id 取最后一次 |
| minimax | 无 | `turn.completed.usage` **与** `exec.completed.result.usage` | — | 两者是同一轮的聚合，**绝不相加**，优先 `exec.completed` |
| codex | 无 | 仅 `turn.completed.usage` | — | 失败/超时无该事件 → 必然 `unknown` |
| agy | `step_update.usage` | `result.usage`（会话累计） | `step_index` | 多轮必须做跨轮差分（与 `runner.py:1674-1700`、`usage_report.py:267` 一致） |

**29 条可回捞记录的可得性（实测逐条）**：claude `cancelled` 6 条全部有逐条 message usage（13–73 个唯一 message id）；agy `quota_exceeded`（429）1 条有 33 条 `step_update` usage；minimax 多数有 `exec.completed.result.usage`；**codex `task_failed` 3 条、minimax `timeout` 1 条无任何 usage → 必须 `unknown`**。

### 1.3 主对话数据源

| 源 | 实测 |
|---|---|
| mcode `~/.minimax/v2/sqlite/runtime-state.sqlite` → `local_runtime_token_usage` | 10257 行 / 344 个 session；列与任务书一致；`agent_name` 取值 `mavis` 9923 / `explore` 325 / `worker` 9；`ts` 仅覆盖约 2.9 天；**94.4% 的行（9683）其 `session_id` 命中 broker `tasks.session_id`**（313/344 个 session）→ 必须剔除 |
| Claude `~/.claude/projects/*/*.jsonl` | 顶层含 `sessionId`/`session_id`/`messageId`/`requestId`/`uuid`/`isSidechain`/`timestamp`/`version`；`message.usage` 含 `input_tokens`/`cache_read_input_tokens`/`cache_creation_input_tokens`/`output_tokens`/`iterations` 等 |
| broker 子代理 claude 会话隔离 | `claude.py:365-381` 把 `HOME`/`CLAUDE_CONFIG_DIR` 钉到 `state_dir/task_sessions/{task_id}/{driver}` → `~/.claude/projects` 主要是主对话；仍按 `sessionId ∈ S` 兜底剔除 |
| Codex `~/.codex/sessions/**/*.jsonl` | 266 个 rollout 文件；`payload.usage`（逐事件）与 `payload.info.total_token_usage`（累计）→ **绝不相加** |
| agy | `~/.gemini/antigravity-cli/` 存在，但**未确认逐条 usage 字段** → 探测式接入，探测失败标 `field_missing` 并计入未归因 |

### 1.4 提前 Reset 基线

`quota_history` 全量扫描：`resets_7d` 不变但 `used_7d` 下降 >5% 的事件 **0 次**；`resets_7d` 变化且 `used_7d` 下降 **3 次**（均为正常重置）→ 首版问题 4 必然 `insufficient_sample`，不得硬出榜单。

---

## 2. 数据底座补全

### 2.1 订阅档案与参考单价（独立 sidecar，不动 `config.yaml`）

新增 `~/.config/agent-broker/subscriptions.yaml`（0600）：

```yaml
schema_version: 1
accounts:
  claude_acc01:
    plan: "Claude Max 20x"
    monthly_cost_usd: 200.0
    currency: "USD"
    effective_from: "2026-10-01"
    effective_to: null            # null = 至今
    window_type: "weekly"         # weekly | rolling_5h_mapped | unknown
    notes: "7d 字段为周窗口"
    changes:                      # 换套餐节点（问题 4 排除依据、问题 1 分段依据）
      - date: "2026-11-15"
        kind: "upgrade"           # upgrade | downgrade | same
        from_plan: "Claude Max 5x"
        to_plan: "Claude Max 20x"
  minimax_acc01:
    plan: "MiniMax Coding Plan"
    monthly_cost_usd: 60.0
    window_type: "rolling_5h_mapped"   # 5h 滚动映射到 7d 字段 → 问题 4 置灰
milestones:                       # 可选：流程/规则调整节点（问题 7 分段）
  - date: "2026-12-01"
    label: "瘦上下文规则 v2"
price_reference:                  # 可覆盖内置参考单价（USD / 1M tokens）
  claude-opus-5-5: {input: 15.0, cache_read: 1.5, cache_write: 18.75, output: 75.0}
  MiniMax-M4:    {input: 0.8,  cache_read: 0.08, cache_write: 1.0,  output: 3.2}
```

新增模块 `src/agent_broker/subscriptions.py`：

```python
DEFAULT_PRICE_REFERENCE: dict[str, dict[str, float]]   # 内置参考价，注释标明"参考价，非账单"

@dataclass(frozen=True)
class Subscription:
    account_id: str; plan: str | None; monthly_cost_usd: float | None
    effective_from: float | None; effective_to: float | None
    window_type: str            # weekly | rolling_5h_mapped | unknown
    changes: tuple[PlanChange, ...]

def load_subscriptions(path: Path | None = None, *, accounts: dict[str, Any] | None = None
                       ) -> tuple[Subscriptions, list[str]]:
    """缺文件 → 空档案 + warning（绝不抛错）；未知键按 config.py 的 _reject_unknown_keys 风格拒绝；
    account_id 不在 config.accounts 中 → warning + 忽略；日期解析失败 → 该账号 field_missing。"""

def price_for(model_id: str, subs: Subscriptions) -> dict[str, float] | None:
    """覆盖顺序：subscriptions.yaml.price_reference > DEFAULT_PRICE_REFERENCE；匹配不到返回 None。"""
```

### 2.2 SQLite 增量迁移（全部 additive，复用现有迁移模式）

在 `BrokerDB._init_schema`（`db.py:281-311`）**既有的 `_immediate_on` / `PRAGMA table_info` 迁移块内部**追加新列（避免多进程同时初始化触发 duplicate column），再在其**之后**执行 `EXTRA_SCHEMA_SQL`（因为 `idx_tasks_origin` 依赖 `tasks.origin` 列）；只读分析在查新列前先探测 `PRAGMA table_info` 兼容尚未迁移的老库，**不引入新锁、不改已有列定义**。

```python
# db.py::_init_schema 既有迁移块内部（在既有 token 列循环之后）
for col in ("token_status", "token_source"):
    if col not in att_cols:
        conn.execute(f"ALTER TABLE attempts ADD COLUMN {col} TEXT")
if "origin" not in task_cols:
    conn.execute("ALTER TABLE tasks ADD COLUMN origin TEXT")

EXTRA_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS main_chat_usage_hourly (
    hour_bucket INTEGER NOT NULL,       -- epoch 秒，floor 到小时
    source TEXT NOT NULL,               -- mcode | claude | codex | agy
    scope_key TEXT NOT NULL,            -- driver:bucket 映射键（例：claude:default、claude:fable、minimax:default）
    model TEXT NOT NULL,
    origin TEXT NOT NULL,               -- main_chat | native_subagent
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    events INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour_bucket, source, scope_key, model, origin)
);

CREATE TABLE IF NOT EXISTS main_chat_scan_state (
    source TEXT PRIMARY KEY,
    cursor TEXT,                        -- JSON：mcode=安全水位 id；文件源=各文件 (inode, byte_offset)
    last_scan_at REAL,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS main_chat_seen_ids (
    source TEXT NOT NULL,
    dedup_id TEXT NOT NULL,             -- 全局去重 ID（message.id / requestId / mcode row id），不含任何正文
    seen_at REAL NOT NULL,
    PRIMARY KEY (source, dedup_id)
);

CREATE TABLE IF NOT EXISTS benchmark_runs (
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_id TEXT,
    worker_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    driver TEXT NOT NULL,
    model_id TEXT NOT NULL,
    effort TEXT,
    cli_version TEXT,
    prompt_sha256 TEXT NOT NULL,
    question_id TEXT NOT NULL,
    peak_offpeak TEXT,                  -- peak | offpeak
    started_at REAL NOT NULL,
    ended_at REAL,
    status TEXT NOT NULL,               -- passed | quality_fail | blocked_quota | rate_limited | driver_error | skipped
    checks_json TEXT,                   -- 只存检查点 pass/fail + 期望/实际值，不存结论文本
    PRIMARY KEY (run_id, task_id)
);
CREATE INDEX IF NOT EXISTS idx_benchmark_prompt
    ON benchmark_runs(prompt_sha256, question_id, started_at);
CREATE INDEX IF NOT EXISTS idx_tasks_origin ON tasks(origin) WHERE origin IS NOT NULL;
"""
conn.executescript(EXTRA_SCHEMA_SQL)   # 放在 ALTER 列迁移之后，确保 idx_tasks_origin 依赖列已存在
```

**刻意不加的表（保持精简）**：

- 不建 `early_resets` 落盘表 → 提前重置直接由 `analytics.py` 纯函数基于 `quota_history` + `subscriptions.yaml` 实时幂等计算，杜绝“有表无写入方”或重复写入风险。
- 不建 `attempt_token_status` 表 → 用 `attempts.token_status` / `token_source` 两列。
- 不建 `review_route_verdicts` 表 → 双路每路 verdict 已落在 `turns.summary_json.reports[i].review_verdict`（`runner.py:1076-1110`、降级单路 `runner.py:1613-1660`），分析期只读提取即可；老数据无 `reports` → 标「历史缺失」。
- 双路降级任务不需要新列 → `summary_json.dual_review.degraded_to_single=true` 可识别。

**列语义**：

| 列 | 取值 |
|---|---|
| `attempts.token_status` | `recorded`（走现有 parse）/ `backfilled`（日志补采）/ `unknown`（无 usage 或日志已 GC）；`NULL` = 历史未迁移（分析期视同规则：有任一 token 非 NULL → 视同 `recorded`，全 NULL → 视同 `unknown`） |
| `attempts.token_source` | `parse` / `log_aggregate` / `log_messages` / `log_steps` / `log_missing` |
| `attempts.log_path` | 现有列（`db.py:182`），本次开始真正写入 |
| `tasks.origin` | `NULL` 普通任务 / `benchmark` 标定题（`create_task` 与 `db.create_task` 同一条 `INSERT` 原子写入，禁止先建后 UPDATE） |

**写入路径（不新增事务）**：给三个既有 CAS 各加**可选** kwargs `log_path`、`token_status`、`token_source`，写进它们**已经存在的 `UPDATE attempts SET ...`**（429 / 取消 / 被回收路径的 `session_id` 归属由 2.4 的日志 init 扫描覆盖，不额外往 `attempts` 加列、也不让这两个 CAS 去改 `tasks`）：

- `cas_complete_attempt`（`db.py:1355`）：正常完成 / 失败 / 超时 / 凭据指纹不匹配失败（`runner.py:1513`）；保持 `WHERE attempt_id=? AND status='running'` 的 CAS 语义不变。
- `cas_handle_429`（`db.py:1449`）：覆盖主分支（`db.py:1501`）与 `cancelling` 分支（`db.py:1482`）的既有 `UPDATE attempts`。
- `cas_finalize_reaped`（`db.py:1661`）：取消 / 被回收路径。
- `cas_cleanup_failed_start`（`db.py:1310`）**不改**（此时 worker 未启动，无日志）。

### 2.3 失败 / 取消 / 429 / 超时即时补采

新增模块 `src/agent_broker/log_usage.py`：

```python
@dataclass(frozen=True)
class LogUsage:
    input_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    output_tokens: int | None
    source: str | None          # log_aggregate | log_messages | log_steps
    events: int                 # 参与累加的 usage 条数
    partial: bool               # True = 失败路径的部分消耗

def scan_log_usage(path: Path, driver: str) -> LogUsage | None: ...
def scan_attempt_log(state_dir: Path, task_id: str, turn_id: int, attempt_id: str,
                     driver: str) -> LogUsage | None: ...
```

**扫描规则（严格按 1.2 实测口径）**：

1. 整文件流式逐行读（`open(path, "r", errors="replace")`），只解析 `{` 开头的行；**不使用 `_read_log_bounded`**。
2. claude：收集 `type=="assistant"` 且 `message.usage` 的事件，按 `message.id`（回退 `request_id` → `uuid`）去重、**同 id 取最后一次**；若存在 `type=="result"` 的 `usage` → 用它作 `log_aggregate`（权威），逐条求和仅作交叉校验（差异 >20% 记 `usage_mismatch` 计数，**不改值**）。
3. minimax：`exec.completed.result.usage` 优先，其次 `turn.completed.usage`；**二者绝不相加**。
4. codex：仅 `turn.completed.usage`；无则 `None`。
5. agy：按 `step_index` 去重取最后一次并求和（`log_steps`）；存在 `result.usage` 时优先用它；`scan_log_usage` 新增可选参数 `prior_cumulative: tuple[int, int, int, int] | None = None` 做跨轮差分（负值截 0），并统一 `runner.py:1689` 跨轮基线口径同时减去同 task 前序已落库轮次（含 `recorded`/`backfilled` 的失败轮，避免后续完成轮重复计算）。
6. 四个分量全 `None` → 返回 `None`（调用方写 `unknown`，**绝不写 0**）。
7. 归一化统一走 `usage_report.extract_attempt_tokens`（`usage_report.py:21`），保证 codex 的 `input - cached` 不重复计数；同时在 T2 明确**废弃/删除**全仓无调用点且含旧差分 bug 的 `usage_report.backfill_attempt_tokens`（`usage_report.py:267`）。
8. 只读数值白名单键；`text` / `content` / `result` 等正文字段在解析层直接丢弃。
9. 任何 `OSError` / JSON 解析异常一律吞掉返回 `None`，**绝不影响任务收尾**。

**五条路径接入（扫描在 `immediate()` 事务之外，结果带入现有事务）**：

| 路径 | 接入点 | 做法 |
|---|---|---|
| 正常结束 | `runner.py:1674-1716` | 保留现有 `extract_attempt_tokens(...)`；四元组全 `None` 时调 `scan_attempt_log(...)` 兜底（`backfilled`）；仍 `None` → `unknown`。同时首次把 `log_path=str(stdout_log)` 落库。 |
| 凭据不匹配失败 | `runner.py:1513` | 在 `cas_complete_attempt` 之前扫描日志并带入三列。 |
| 超时 | `runner.py:1527-1537` | 在 `cas_complete_attempt(status=FAILED, error_code=TIMEOUT)` **之前**扫描，带入 `usage_tokens` + 三列。 |
| 429 | `runner.py:1551-1575` | worker 已退出、日志已 flush → 在 `cas_handle_429` **之前**扫描（覆盖主分支与 `cancelling` 分支），带入新 kwargs。 |
| 取消 / 被回收 | `runner.py:749-766`（`cancel_task`）与 `proc.py:360`（`reap_stale_attempts` 两条 Branch） | `terminate_*` 返回 `CONFIRMED_GONE` 之后、`cas_finalize_reaped` **之前**扫描；`proc.py` 通过新增可选参数 `usage_collector: Callable[[dict], tuple[LogUsage | None, str]] | None = None` 注入，避免 `proc.py` 反向依赖 `runner`。未注入时行为不变（`token_status` 留 `NULL`，分析期按规则判定）。 |

**一次性只读回捞命令 `agent-broker usage-backfill`**：

- **第一步先标准化已有历史 token 行**：`UPDATE attempts SET token_status='recorded', token_source='parse' WHERE token_status IS NULL AND (input_tokens IS NOT NULL OR output_tokens IS NOT NULL OR cache_read_tokens IS NOT NULL OR cache_write_tokens IS NOT NULL)`，确保历史 9 天已有约 1715 条数据全部纳入后续分析。
- **第二步回捞空 token 行**：遍历 `token_status IS NULL AND input_tokens IS NULL AND output_tokens IS NULL AND cache_read_tokens IS NULL AND cache_write_tokens IS NULL` 的全部已结束 attempt——**只要对应日志文件在磁盘上存在**就尝试补采（不按 `ended_at` 截断，避免漏掉因未 apply 而被 GC 保护留存的更早日志）；日志不存在则写 `token_status='unknown', token_source='log_missing'`（绝不写 0）。
- 写入：走 `BrokerDB.immediate()`，每批 200 条 `executemany`；幂等条件 `WHERE attempt_id=? AND token_status IS NULL`。
- 实测预期：约 1715 条老记录标 `recorded`；约 **29 条**有日志空行可回捞；其余 ~1183 条落 `unknown` / `log_missing`。

### 2.4 本机主对话只读增量扫描器

新增模块 `src/agent_broker/mainchat.py`：

```python
def scan_main_chat(db: BrokerDB, *, sources: tuple[str, ...] = ("mcode", "claude", "codex", "agy"),
                   now: float | None = None) -> MainChatScanResult: ...
```

- **只读源、只写** `main_chat_usage_hourly` / `main_chat_scan_state` / `main_chat_seen_ids`；绝不写 `tasks` / `attempts`。
- **防漏剔除的 broker 会话集合 `S`**：由三路并集构成——`{tasks.session_id} ∪ {turns.summary_json.session_id} ∪ {扫描 {state_dir}/logs/*.log 首段 init 事件的 session_id（只读白名单字段）}`，彻底覆盖超时/429/取消/未回写 `tasks.session_id` 的所有 broker 会话。
- **逐源严格防重与在飞安全水位**：

| 源 | 增量游标与防重 | 剔除 / `scope_key` 映射 |
|---|---|---|
| mcode | 查询当前 `attempts` 中 `status IN ('starting','running') AND driver='minimax'` 的最早 `started_at`（记为 `inflight_min_ts`）；只推进游标 `id` 到 `ts < inflight_min_ts - 60` 的已定型行（无在跑任务则推到 `MAX(id)`），**绝不把正在跑的 broker 任务永久错记成主对话** | `session_id ∈ S` 的行整行丢弃；`agent_name ∈ ('explore','worker')` 且不在 `S` → `origin='native_subagent'`；其余 `origin='main_chat'`；`scope_key='minimax:default'` |
| claude | **按文件 `(inode, byte_offset)` 增量读取新增字节**（若文件截断或 inode 变更则重置为 0；**`byte_offset` 只推进到最后一个完整 `\n`，末尾未写完的半行留待下次扫描，绝不丢行**），并用 `main_chat_seen_ids` 表按**全局 `dedup_id = message.id or requestId`** 去重（不拼 `sessionId`，防 `--resume` 跨文件复制历史消息导致双计；已处理过的 `dedup_id` 跳过，绝不重复累加） | `sessionId ∈ S` 丢弃；`isSidechain=true` → `native_subagent`；按 `model` **单桶写入** `scope_key`（`claude-fable-*` **只写 `claude:fable` 一行**，其余 Claude 模型写 `claude:default`；在 `analytics.py` 计算 `claude:default` 总桶时动态聚合 `scope_key IN ('claude:fable', 'claude:default')`，跨 scope 求和（`C_i` / Q6 ROI）永不双计） |
| codex | 同上：按 `(inode, byte_offset)` 增量读（同样只推进到最后一个完整 `\n`）+ `main_chat_seen_ids` 按全局事件键 `(first_512b_sha256_prefix, timestamp, ordinal)` 去重（只哈希文件前 512 字节，append 下恒定不变）；**绝不使用/累加 `payload.info.total_token_usage`** | `session_id ∈ S` 丢弃；`scope_key='codex:default'` |
| agy | 探测 `~/.gemini/antigravity-cli/**` | 探测不到逐条 usage → 该源 `field_missing`，不写表，计入未归因说明 |

- 聚合粒度 `(hour_bucket, source, scope_key, model, origin)`，含 `reasoning_tokens` 与 `cost_usd`（仅 mcode 有，其它源 `NULL`）。
- 隐私：解析层白名单键；正文/提示词/凭据字段直接丢弃，不进内存结构、不落盘、不进日志（`main_chat_seen_ids` 只存纯 ID 字符串）。
- **未归因百分比（非自指独立口径，问题 1 护栏）**：
  - 将同一重置窗口内的 `quota_history` 合并为粗粒度区间（每段 ≥5 小时或按自然日，吸收长任务 token 集中在 `ended_at` 的边界滞后），对每段 `i` 算云端增量 `Δpct_i > 0` 与区间内已归因加权等值成本 `C_i`（`broker + main_chat`）：
    1. **确定性下限（永远不依赖 `k`）**：`zero_activity_unattributed_pct = Σ(Δpct_i where C_i == 0) / Σ Δpct_i`（直接抓住像 `agy:gemini` 两天涨 `19%` 但区间内 0 活动这类确定性外部消耗）。
    2. **保守上界估算**：从已归因活动充足的区间（或 `subscriptions.yaml` 手工标定的参考 `cost_per_1pct_ref`）的中位数估计锚点 `k`（`USD / 1%`），再算 `unattributed_pct = clamp(Σ max(0, Δpct_i - C_i / k) / Σ Δpct_i, 0.0, 1.0)`；若无合格锚点区间（或周期样本不足），直接输出 `zero_activity_unattributed_pct` 并标 `insufficient_sample`，**绝不自指循环、绝不输出负数**。说明：`unattributed_pct` 是保守上界估计（偏保守只会导致多置灰、不会误判缩水），`zero_activity_unattributed_pct` 才是确定性下限，报表并排展示且不混用。

### 2.5 提前 Reset 探测（纯函数，分析期实时计算）

对每个 `window_type == 'weekly'` 的 scope 按 `observed_at` 升序遍历相邻采样 `a → b`：

```
drop        = a.used_7d - b.used_7d
reset_shift = b.resets_7d - a.resets_7d
plan_change = b.observed_at 落在 subscriptions.changes[].date ±1 天内
is_early    = b.observed_at < a.resets_7d - 300    # 早于原定重置时间点（不管新 resets_7d 重设更晚还是更早）
early_clear     = drop >= 5.0 且 is_early 且 |reset_shift| >= 300 且 not plan_change
partial_refill  = drop >= 5.0 且 is_early 且 |reset_shift| < 300  且 not plan_change
normal_reset    = drop >= 5.0 且 (not is_early)
```

- **连续 ≥2 次采样确认**：若紧随 `b` 的下一次采样 `c` 仍保持 `c.used_7d <= a.used_7d - 5.0` → `status='confirmed'`（`confirmed_samples >= 2`）；否则 `rejected`；无后续采样则 `pending`（不计入慷慨度）。
- `plan_change` 单独标为 `kind='plan_change'`，**不计入慷慨度**。
- **置灰**：`window_type != 'weekly'`（如 `rolling_5h_mapped`）或 `unknown` → 该 scope 问题 4 整体置灰，不产生事件。
- 实测基线：当前 `partial_refill` 候选 0 次、正常重置 3 次 → 首版必为 `insufficient_sample`。

### 2.6 双路每路结论 / `implement` 空补丁 / 换新采纳

| 项 | 提取方式（分析期只读，不落正文） |
|---|---|
| 双路每路 verdict | `turns.summary_json.reports[i]` 的 `review_verdict` / `status` / `model_id` / `worker_id` / `child_task_id`（`runner.py:1076-1110`）；每路 token 取子任务自己的 `attempts` 行（`tasks.parent_task_id = 父 task_id`）。老数据无 `reports` → **「历史缺失」，绝不当作 0% 分歧**。 |
| `implement` 空补丁 | `role='implement' AND status='completed'` 且（`turns.patch_sha256 IS NULL` 或 `summary_json.changed_files == []`），且无 `apply_journals.status='applied'` → `empty_patch=true`。 |
| 换新采纳（严格互斥） | 仅统计 `role IN ('implement', 'test') AND parent_task_id IS NULL AND COALESCE(origin, '') != 'benchmark'` 中收到 `start_new_task` 建议的轮次；**优先级 1（互斥优先）**：若原任务随后产生了 `turn_id + 1` → 直接判 `not_adopted`；**优先级 2**：否则若原任务 `caller IS NOT NULL` 且 2 小时内同 `caller`（且同 `repo_root`）出现新普通任务（`created_at > turn.ended_at`、`parent_task_id IS NULL`）→ 判 `adopted`；若 `caller IS NULL`（仅统计未被优先级 1 `turn+1` 判定的 NULL-caller 行）→ 单列 `caller_missing` 计数（并归入 `indeterminate`，不进分母，绝不静默丢样本）；其余判 `indeterminate`。**只存枚举/布尔，不存建议原文。** |

---

## 3. 分析引擎 `src/agent_broker/analytics.py`

### 3.1 统一数据结构与数据状态标签

```python
STATUS_ORDER = ("ok", "insufficient_sample", "quota_saturated", "high_unattributed", "field_missing")

@dataclass(frozen=True)
class Metric:
    key: str; value: float | int | None; unit: str
    status: str                 # STATUS_ORDER 之一
    n: int
    window: tuple[float, float]
    note: str = ""

@dataclass(frozen=True)
class Section:
    question: int; title: str
    status: str                 # 取各 Metric 中最差状态
    metrics: tuple[Metric, ...]
    rows: list[dict[str, Any]]  # 终端与 HTML 共用

def build_report(db_path: Path, *, window: str = "30d",
                 subs: Subscriptions | None = None) -> dict[str, Any]: ...
```

阈值常量（可被 `subscriptions.yaml` 覆盖）：

| 状态 | 判定 |
|---|---|
| `insufficient_sample` | 分位数 `n < 20`；配对 `n < 10`；趋势 `< 3` 个完整周期；Q4 `confirmed < 3` |
| `quota_saturated` | 窗口内该 scope 连续 ≥6 次采样 `used_7d >= 99.5` |
| `high_unattributed` | `unattributed_pct > 0.20` |
| `field_missing` | 依赖列/源缺失（`token_status` 全 NULL、agy 主对话未采集、订阅档案缺该账号、单价表匹配不到模型） |

展示层：**非 `ok` 一律置灰 + 显示原因，不出结论**。

### 3.2 标定题严格隔离（SQL 层强制）

所有查询统一带 `WHERE COALESCE(tasks.origin, '') != 'benchmark'`（常量 `BENCHMARK_ORIGIN`）。只有四类查询显式**包含** `origin='benchmark'`：问题 1 已归因总量、问题 3 同题配对速度、问题 6「标定开销」单列、轨道 B 跨周趋势。

| 统计 | 标定题 |
|---|---|
| 问题 1 已归因总量 | **包含** |
| 问题 3 同题配对速度 | **包含** |
| 轨道 B 趋势 | **包含**（且仅同 `prompt_sha256`） |
| 问题 6「标定开销」 | **单列** |
| 同角色耗时 / 单任务分位数 / 浪费结构 / ROI / 换新采纳率 / 轨道 A 弱证据分布 | **一律剔除** |

### 3.3 问题 1–7 的精确公式与输出字段

**Q1 有没有偷偷缩水**

- 等值成本：`cost = Σ(input*p_in + cache_read*p_cr + cache_write*p_cw + output*p_out) / 1e6`，单价按 `attempts.model_id` 查 `price_for()`；匹配不到 → `field_missing` + 单列 `unpriced_models`。
- 燃烧百分比：沿用 `usage_report.build_usage_report`（`usage_report.py:109`）的 reset-aware 增量口径，按 `(scope, period)` 求 `burned_pct`。
- 指标：`cost_per_1pct = cost / burned_pct`，**仅 `burned_pct >= 10` 的周期**；主对话成本按 `driver:bucket` 粒度聚合，多账号场景下 `cost_per_1pct` 分子按 `channel='broker'` 单算，主对话走 `channel='main_chat'` 单列展示（单账号 scope 才允许并算总和），避免分子跨账号、分母单账号错配；同时输出 `tokens_per_1pct_{input,cache_read,cache_write,output}`（样本充足后可反推厂商隐含权重）。
- 维度：`peak|offpeak`（优先按 `tier_schedule.yaml` 的 `active_hours` 反查，缺省 09:00–23:00 Asia/Hong_Kong）、`driver`、`quota_scope_id`、`channel`（`broker` / `main_chat` / `native_subagent`）。
- 分段：`plan_segment` 按 `subscriptions.changes[].date` 切，**换套餐前后不跨段比较**。
- 输出字段：`period, scope, driver, channel, peak_offpeak, burned_pct, cost_usd, cost_per_1pct, tokens_per_1pct_*, unattributed_pct, plan_segment, status`。
- 护栏：`unattributed_pct > 20%` → `high_unattributed`；scope 饱和 → `quota_saturated`；`burned_pct < 10` → `insufficient_sample`。

**Q2 效率与质量（双轨）**

- 轨道 A（自然双路）：配对样本 = 同一 `parent_task_id` 下两路均 `completed` 的子任务对。
  - `cost_ratio = cost_a / cost_b`、`output_ratio = out_a / out_b`
  - `disagree_rate = P(verdict_a != verdict_b)`
  - **并排输出两路各自失败率** `fail_rate_a` / `fail_rate_b`（分母为全部子任务）防幸存者偏差。
- 轨道 A 弱证据：无自然双路的模型/角色 → 剔除标定题后同角色同时段分布对比，标 `weak_evidence=true`。
- 轨道 B（标定题）：**仅在同一 `prompt_sha256` 样本上跨周比较**；`n_weeks < 3` → `insufficient_sample`（单周不下结论）；prompt / CLI 版本 / 配置变更 → 像换套餐一样分段标注。
- 输出字段：`track(A|B), pair_key|prompt_sha256, model_a, model_b, n_pairs, cost_ratio, output_ratio, disagree_rate, fail_rate_a, fail_rate_b, weak_evidence, segment, status`。

**Q3 谁干活最快**

- 同角色端到端耗时：`duration = ended_at - running_started_at`（缺失回退 `started_at`），**剔除标定题、只在同 role 内比较**；输出 P50/P90 + `peak`/`offpeak` 分组 + `n`。
- 同题配对速度（双路同题 + 标定题）：`implied_speed = output_tokens / duration`；可行时用日志逐条时间戳算 `tokens_per_second_stream`（claude 逐 message、agy 逐 step；codex/minimax 无逐条时间 → `field_missing`）。
- `effective_output_per_min`：**仅在标定题（轨道 B，带客观 `pass_rate`）上计算** `(output_tokens / duration_min) * pass_rate`；自然双路不拿配对级一致率冒充单路通过率（双路只输出 `implied_speed` 与独立配对指标 `disagree_rate`）。
- **严禁跨角色混比**：所有输出强制带 `role`，跨 role 聚合在代码层禁止。

**Q4 哪家厂商最大方**

- 输入：2.5 纯函数从 `quota_history` + `subscriptions.yaml` 实时算出的 `early_resets`（**仅 `confirmed`**）+ `subscriptions.window_type`。
- 输出：`driver, scope, window_type, early_clear_count, partial_refill_count, gifted_pct_total, last_event_at, status`。
- 排行：按 `gifted_pct_total` 降序；`confirmed < 3` → `insufficient_sample`（不排行）；`window_type != weekly` → 置灰。

**Q5 调度参数校准（只出建议）**

- 剔除标定题；按 `(model_id, role)` 统计**单次执行（attempt/turn 粒度，匹配每并发在跑的预扣语义；task 级总消耗仅作辅助展示列）**真实消耗，纳入 `token_status IN ('recorded','backfilled')` 以及**历史已有任意非 NULL token 列（`token_status IS NULL`）**的记录；`unknown` 单独计数并算 `unknown_ratio`（若 `unknown_ratio > 0.20` 置灰或醒目标注样本偏差，绝不填 0）。
- 分位数：P50 / P90 / P95（固定线性插值，方法名 `linear`）。
- **5h 与 7d 严格分开换算（绝不混用分母）**：
  - `need_7d_pct = attempt_cost / cost_per_1pct_7d_median(scope)`（基于 `used_7d`/`resets_7d`）；
  - `need_5h_pct = attempt_cost / cost_per_1pct_5h_median(scope)`（基于 `used_5h`/`resets_5h` 单独计算；像 Claude/MiniMax 这种 `used_5h` 恒 0 或无 5h 窗的 scope，5h 建议直接标 `field_missing`，**绝不用 7d 分母代算**）。
- 建议：
  - `suggest_inflight_hold_5h_pct = ceil(P90_need_5h)`、`suggest_inflight_hold_7d_pct = ceil(P95_need_7d)`
  - 当前值统一调用 `router.resolve_inflight_hold_pcts(acct, bucket, worker)`（`router.py:162-180`）读取真实生效值（含 `config.py` 内置兜底），**不手写重复解析、不写死**；并列输出 `current_*` / `delta_*` / `unknown_ratio` / `recommendation ∈ {raise, lower, keep}`。
  - `keep` 条件：`|delta| < 2` 或 `n < 20` 或 `unknown_ratio > 0.20`。
- 半途浪费：`status='failed' AND error_code IN ('quota_exceeded','timeout')` + `cancelled`，按 `token_status` 分「已提取浪费」/「消耗未知浪费」两栏。
- **不改任何配置文件**；报告末尾固定打印「建议需人工确认」。

**Q6 浪费结构与 ROI**

- 浪费分解（剔除标定题，**单列 `benchmark_cost`**）：
  - `context_snowball`：同 task 内 turn N vs N-1 的 `summary_json.session_context.latest_context_tokens` 涨幅
  - `empty_patch_rate` + 其 token 成本
  - `failed_cost` / `unknown_cost_count`
  - `reset_waste_pct = 100 - used_7d`（**仅 `window_type='weekly'`**）
  - `idle_hours_after_saturation`：`used_7d >= 99.5` 持续时长
- ROI：`weekly_api_equiv_usd = Σ cost`（该账号全部通道，含主对话）；`roi = weekly_api_equiv_usd * 4.345 / monthly_cost_usd`；缺订阅信息 → `field_missing`。
- 燃尽预测：`eta_to_full = (100 - used_7d) / burn_rate_pct_per_hour`（最近 7 天线性外推）；`quota_saturated` → 置灰，**不报「即将打满」**。

**Q7 流程与习惯改进**

- `start_new_task` 建议数 / 采纳数 / 采纳率 / `caller_missing` 计数（定义见 2.6），剔除标定题。
- 前后对比：以 `subscriptions.milestones[].date`（或 `config_meta.config_generation` 变化点）分段，比较自然任务同 role 下的 `implied_speed`、`empty_patch_rate` 与 `cost_per_1pct`（若里程碑前后均有同 `prompt_sha256` 标定题，额外附带轨道 B 的 `effective_output_per_min`）。
- `n < 20` → `insufficient_sample`。

---

## 4. 每周固定小型标定题 `src/agent_broker/benchmark.py`

```python
BENCHMARK_QUESTIONS: tuple[BenchmarkQuestion, ...]   # 2–3 道
@dataclass(frozen=True)
class BenchmarkQuestion:
    question_id: str
    prompt: str                 # 固定文本
    checks: tuple[Check, ...]   # 客观自动检查点

def ensure_fixture(root: Path) -> Path: ...          # 幂等生成专用极简目录
def run_benchmark(svc: BrokerService, *, only: str | None = None,
                  question: str | None = None) -> list[dict]: ...
```

- **专用极简 Git 仓库目录**：`~/.local/state/agent-broker/benchmark/fixture/`，由 `ensure_fixture()` 幂等初始化为最小独立 git 仓库（`git init` + 固定作者/时间戳的 1 次初始提交，仅含 3–5 个极简测试文件，**绝不含 `AGENTS.md`、绝不含 `rules/`**）→ 既满足 `create_task` 的 `inspect_repo_baseline` 检查，又让 `discover_repo_rules` 停在 fixture 自身仓库根，确保 `prompt_sha256` 长期恒定。
- **prompt 指纹**：必须复用 `BrokerService._build_full_prompt`（`runner.py:852`）的**返回值**算 `sha256` 落 `benchmark_runs.prompt_sha256`，禁止自行拼 prompt。
- **执行**：遍历 `config.workers` 中 `enabled=True`、其 `account.enabled=True` **且** `RoleMode.READ_ONLY in driver.capabilities` 的 worker，逐一 `create_task(role='explore', workdir=fixture, origin='benchmark')`（`origin` 在单条 `INSERT` 内原子写入）+ `run_turn(task_id, 1, worker=wid)`。实测 `kimi_acc01` 账号 `enabled: false`（以及任何不支持 `READ_ONLY` 的 worker）→ `status='skipped'`，**不产生任务**。
- **结果分类（互斥、按序判定）**：
  1. `skipped`（账号/worker 未启用）
  2. `blocked_quota`（`quota_blocked` / `quota_exceeded` 或 claim 失败）
  3. `rate_limited`（`transient_rate_limit` 或 429 重试后仍失败）
  4. `driver_error`（`auth_error` / `protocol_error` / `timeout` / `config_error`）
  5. `quality_fail`（completed 但客观检查点未全过）
  6. `passed`
  - **额度阻断 / 429 绝不计入质量失败。**
- **客观检查点**：只对 `summary.conclusion` 做结构化判定（正则 / 包含 / JSON 解析 / 数值等式）；结果存 `checks_json`（`[{"check": "...", "expected": 3, "actual": 3, "pass": true}]`），**不存结论文本**。
- **记录**：`model_id`（用 `resolved_model`）、`effort`、`cli_version`（`claude/codex/agy/mcode --version` 首行，失败记 `NULL`）、`peak_offpeak`。
- **触发**：`agent-broker benchmark run [--only worker_id] [--question id] [--json]`（手动）；周度定时由用户自行决定（代码只提供 `--json`，**不自动安装定时器**）。
- **成本护栏**：每题每 worker 一次、**不重试**、默认串行（`--max-parallel 1`），避免污染配额曲线。

---

## 5. 终端摘要 + 自包含离线 HTML `src/agent_broker/dashboard.py`

```python
def render_terminal(report: dict[str, Any]) -> str: ...
def render_html(report: dict[str, Any]) -> str: ...     # 单文件、零外链
def write_snapshot(report: dict[str, Any], out_dir: Path, *, today: date | None = None) -> Path: ...
```

- **终端**：每问 3–6 行摘要 + 置灰原因；`--json` 输出完整 `Section` 结构。
- **HTML**：纯 Python 生成**单文件自包含**（无 CDN、无外链字体/JS/CSS）；内嵌 CSS + 原生 JS + **内联 SVG** 图表（折线 / 柱状 / 分位点）；表格用 `data-*` + 少量 JS 做排序与筛选；所有数字来自 `Section.rows`。
- **自检**：生成后正则断言 HTML 中不含 `http://` / `https://` / `//cdn`（写进测试）。
- **快照**：`--snapshot` 写 `~/.local/state/agent-broker/reports/dashboard-YYYY-MM-DD.html` + 同名 `.json`；`--out DIR` 覆盖目录。
- **CLI 新增子命令**（只读命令 `dashboard` 在 `svc = BrokerService()` 之前 early-return 零锁零 publish；写入/执行命令复用既有 `BrokerDB.immediate()` / `BrokerService`，不新增锁）：

| 命令 | 作用 | 读写 |
|---|---|---|
| `agent-broker usage-backfill` | 历史 token 状态标准化 + 磁盘现存日志一次性补采 | 写（`BrokerDB.immediate()`） |
| `agent-broker mainchat-scan [--sources ...]` | 主对话增量扫描（按 byte_offset + seen_ids + 在飞安全水位防重） | 写（仅三张主对话表） |
| `agent-broker benchmark run\|list` | 标定题（固定极简 git 仓库 + 原子 `origin='benchmark'`） | 写（`BrokerService` + `benchmark_runs`） |
| `agent-broker dashboard [--window 7d\|30d\|all] [--from/--to] [--json] [--snapshot] [--out DIR]` | 终端摘要 + 离线自包含 HTML | 只读（`BrokerService()` 前 early-return） |

---

## 6. 分步实施清单（T0..T11，每步先写 failing test 再实现）

| 步 | 范围 | 先写的 failing test | 验收标准 |
|---|---|---|---|
| **T0** 基线冻结 | 不改行为，只加护栏 | `tests/test_analytics_guards.py::test_defaults_unchanged` | 断言 `turn_timeout_seconds` 默认 `59940`、`config.py` 允许键白名单快照未新增必填键、既有表列集合不变、`extract_attempt_tokens` 现有用例全绿 |
| **T1** 迁移 + 五条写入路径 | `db.py` 迁移（`_immediate_on` 块内加列 + 块后建表建索引）与三个 CAS 的可选 kwargs；`runner.py` 五条路径接入 | `tests/test_token_status_migration.py`（老库升级幂等、五种结束路径 `token_status` 与 `log_path` 落库、`create_task(..., origin='benchmark')` 单条 INSERT 原子写入） | 对 tmp 库跑 `_init_schema` 两次幂等；覆盖 completed / cred_mismatch / timeout / 429(含 cancelling) / cancelled；`cas_*` 原有 CAS 语义全绿 |
| **T2** `log_usage.py` + `usage-backfill` | 全日志流式扫描器与回捞命令（废弃旧 `usage_report.backfill_attempt_tokens`） | `tests/test_log_usage_scan.py`（四驱动 fixture：claude 重复 message id 去重、minimax 两个聚合不相加、codex 无 usage → `None`、agy 跨轮含失败轮差分、已有 token 历史行标 `recorded`、缺日志标 `log_missing`） | 去重后偏差 <20%；无 usage 时四列仍 `NULL` 且 `token_status='unknown'`；回捞按磁盘日志存在而非 `ended_at` 截断且幂等 |
| **T3** `subscriptions.py` | sidecar 加载 + 单价表 | `tests/test_subscriptions.py` | 缺文件不抛错只 warning；未知键被拒；`window_type` 枚举校验；单价覆盖顺序正确；日期解析失败 → `field_missing` |
| **T4** `mainchat.py` | 四源增量扫描 + `scope_key` 单桶映射 | `tests/test_mainchat_scan.py` | broker `session_id`（含从日志 init 扫描到的 429/超时会话）100% 剔除；mcode 在飞任务不推过游标；claude 活跃追加 jsonl 走 byte_offset + 全局 `seen_ids` 重跑零双计、**末尾未完成半行不推进 offset**、`claude-fable-*` 只写 `claude:fable` 单行防跨 scope 双计；codex 用前 512 字节哈希且不累加 `total_token_usage`；产物表无任何正文字段 |
| **T5** 提前 Reset 探测 | 分析期纯函数（不建死表） | `tests/test_early_reset.py` | 验证 `b.observed_at < a.resets_7d - 300` 且新 `resets_7d = now + 7d`（`reset_shift > 0`）正确判 `early_clear`；单次抖动 `pending`、二次确认才 `confirmed`；`plan_change` 不计入慷慨度；`rolling_5h_mapped` 置灰 |
| **T6** 结构化标签提取 | route verdict / 空补丁 / 换新采纳 | `tests/test_structured_labels.py` | 老数据无 `reports` → 「历史缺失」；空补丁判定正确；换新采纳严格互斥（`turn+1` 优先 `not_adopted`、2h 同 `caller` 且 `role in {implement,test}` 才 `adopted`、未被 `turn+1` 命中的 `caller IS NULL` 记入 `caller_missing`） |
| **T7** `analytics.py` 骨架 + Q1 | 状态标签、标定隔离、非自指未归因公式、问题 1 | `tests/test_analytics_q1.py` | 模拟外部消耗 40% 确认 `zero_activity_unattributed_pct` 与 `unattributed_pct` 正确触发 `high_unattributed` 且永不为负；`burned_pct < 10` 不出 `cost_per_1pct`；`origin='benchmark'` 计入 Q1 |
| **T8** Q2–Q7 | 六个问题的公式与输出字段 | `tests/test_analytics_q2_q7.py` | 双路配对并排输出失败率；Q3 不拿配对一致率乘单路速度、跨 role 被拒；Q5 按 attempt 粒度统计含历史 `token_status IS NULL` 有值行、5h/7d 分开换算、调 `router.resolve_inflight_hold_pcts`、`unknown_ratio > 20%` 置灰；Q6/Q7 口径一致 |
| **T9** `benchmark.py` | 标定题模块 | `tests/test_benchmark.py` | `ensure_fixture` 生成合法极简 git 仓库（无 `AGENTS.md`/`rules/`）并通过 `inspect_repo_baseline`；未启用或不支持 READ_ONLY 的 worker → `skipped`；额度阻断/429 不落 `quality_fail`；`prompt_sha256` 来自 `_build_full_prompt` |
| **T10** `dashboard.py` + CLI | 终端 + HTML + 快照 + 四个子命令 | `tests/test_dashboard.py` | HTML 零外链断言通过；离线可开；快照带日期；`dashboard` 在 `BrokerService()` 前 early-return 且兼容未迁移老库 |
| **T11** 基线体检 | 用真实数据跑通 | 手工验收（无新测试） | 产出首版终端摘要 + HTML；历史 9 天 token 全部纳入 Q5、`unattributed_pct >= 0`、Q4 `insufficient_sample` 等结论与 1.1–1.4 实测一致；交付用户拍板调参 |

---

## 7. 风险与回滚

- **迁移只 additive** → 回滚 = 不跑新代码即失效；**不提供自动 down migration**，避免误删数据。
- **补采值与 parse 值冲突** → 以 `recorded` 为准，`backfilled` 仅在原值为空时写；冲突率单列 `usage_mismatch`。
- **主对话扫描性能** → 游标 + 单文件流式 + `--max-files` 上限；claude jsonl 总量未知时先跑 `--sources mcode`。
- **标定题消耗真实额度** → 默认手动触发、串行、每题一次、不重试。
- **配额历史窗口短（实测仅 ~2.3 天）** → Q1 趋势与 Q4 在样本积累前一律置灰，不硬出结论。

---

## 8. 附录：首版基线的预期数字（用于 T11 对账）

| 指标 | 预期值 |
|---|---|
| `attempts` 总量 / token 全 NULL | 2927 / 1212（41.4%） |
| 日志可回捞条数 | 29（其余 ~1183 落 `unknown`） |
| mcode 行中属 broker 会话（须剔除） | 94.4%（9683 / 10257） |
| `quota_history` 覆盖 | 998 行 / 6 scope / ~2.3 天 |
| 提前 Reset 候选 | `partial_refill` 0 次、reset 变化 3 次（正常重置）→ Q4 `insufficient_sample` |
| 标定题 | 跳过 `kimi_acc01`（账号 `enabled: false`） |
