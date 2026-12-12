# 用量分析与 Dashboard v2 改造计划（按用户实测反馈重构 7 题口径 + 每题内嵌公式说明）

> 状态：第 1 部分 v2（已结合双路审阅在真实 `state.db` 上发现的 5 处口径边界完成修订）

---

## 一、目的

解决初版 Dashboard 在真实数据验收时暴露的两个核心问题：
1. **多题口径偏复杂或失真**：初版引入了公开 API 美元标价折算（导致 Q6 出现“越啰嗦、标价越贵反而 ROI 越高”的失真），以及把 Q2/Q3 的主指标绑在尚未运行的标定题或流式时间戳上导致明明有上百轮真实双路数据却整块置灰。
2. **每道题缺少透明的计算说明**：用户无法在网页上直接看到每一题「怎么评估、用什么公式、数字怎么解读」，不方便逐题核对和提出修正。

---

## 二、改造方向与 7 题新口径（全部回归最直接、可核对的真实数据）

### 通用要求（覆盖 Q1–Q7 每一题）
- **网页 Dashboard（HTML）与终端报表（可选 `--explain`）每道题正下方，都必须展示一块「评估方式与计算公式」说明卡片**，固定包含三段：
  1. **怎么评估**：一句话说清这一题只比什么、不比什么；
  2. **计算公式**：用人一眼能看懂的公式写出分子、分母与单位；
  3. **怎么看 & 边界提示**：数字高/低代表什么，什么情况下会有偏差或暂不下结论。
- **不再“因次要附加项缺失就把主数据整块置灰”**：只要某一题的主数据源有有效样本，就正常展示已观测数字；某个子列（例如无独立 verdict、某额度桶样本不够、缺少主对话记录）只在对应指标/单元格标明原因，绝不误导、也不藏掉已有事实。
- **关键数据对齐硬规则（实测线上 `state.db` 暴露出的边界）**：
  1. **双路配对必须先落到「父审核轮次」**：按同一 `parent_task_id` 下属于**同一父轮**的两条子任务配对（优先从父轮 `turns.summary_json.reports` 的 `child_task_id` 读取；老数据回退按同一 `parent_task_id` 且同批次 `created_at` 配对），每条子任务只取对应那一轮的实际执行，**严禁只按 `parent_task_id` 做跨轮混配或笛卡尔积**；配好真实同题后再按无序模型对 `(min(mA, mB), max(mA, mB))` 合并（实测线上 `MiniMax-M4 vs claude-opus-5-5` 为 96 轮，同模型自配对单列或过滤）。
  2. **周重置时间去抖**：同一次周重置 `resets_7d` 存在 ±1 秒抖动（如 `10:00:00` 与 `09:59:59`），按 ±300 秒归并到同一周周期，不把一周切成两段。
  3. **过滤 `<synthetic>` 占位行**：解析/统计时忽略 Claude CLI 产生的 `<synthetic>` 系统占位行，避免无意义的 `unpriced_models` 干扰。

---

### 逐题口径定义

#### Q1：有没有偷偷缩水？（每周总 Token 容量趋势）
- **核心思路**：不再用虚构的 API 美元单价绕弯子；直接盯住**每个重置周期（每周）100% 额度能换到多少 Token**（以及每 1% 额度对应多少 Token），跨周看有没有变少。
- **公式（分子分母严格对齐到同一观测窗口）**：
  - 对每个 `(quota_scope_id, 周重置周期)`，只截取**同一观测窗口** `[win_start, win_end]`（`win_start = max(周期起点, 该周期首个配额采样时间)`，`win_end = 该周期最后一次配额采样时间`）内的已归因 Token 与该窗口内云端 `used_7d` 实涨增量 `burned_pct`（绝不拿窗口外 3 天前的 Token 去除以窗口内增量）。
  - `每 1% 额度对应 Token` = `窗口内已归因 Token ÷ 窗口内 burned_pct`（仅 `burned_pct ≥ 10%` 时计算）。
  - `推算满周 100% Token 容量` = `每 1% 额度对应 Token × 100`。
  - **四类 Token 必须分列**（`input / cache_read / cache_write / output` 各自算每 1% 对应 Token，总和一并列出）：因线上实测 `cache_read` 占总 Token 的 **96.5%**，单看总和容易把用户自己改变上下文习惯（缓存减少）误判成厂商缩水。
- **判读护栏**：
  - 始终展示已观测到的原始数字；
  - 满足以下全部条件才允许下「缩水 / 扩容」趋势结论：① 至少有 `≥ 2` 个可比周期（均观测到完整窗口且 `burned_pct ≥ 10%`）；② 未饱和钉死（未连续 ≥6 次 `used_7d ≥ 99.5%`）；③ 未归因比例 `≤ 20%`（AGY 缺主对话记录等情况明标「仅含子代理，低估总容量」）；④ 四类 Token 呈现同向变化（而非仅 `cache_read` 占比变动）。否则仅展示观测值并标明原因，不下缩水结论。

#### Q2：谁的效率与质量更高？（直接比双路审核）
- **核心思路**：直接比**双路审核里干同一份任务**的两个引擎（严格按父审核轮次配好同题，再合并无序模型对）。
- **公式**：
  - `同题总 Token 比 (A ÷ B)` = `平均/中位(A 总 Token) ÷ 平均/中位(B 总 Token)`（同步列出 `output_tokens` 比；`< 1` 说明 A 干同一件事更省 Token）。
  - `各自失败率` = `该路失败双路轮次数 ÷ 该路全部已结束双路轮次数`（覆盖所有已结束轮次，防幸存者偏差）。
  - `结论分歧率` = `两路 verdict 不一致轮次 ÷ 两路均有独立 verdict 的轮次`（无独立 verdict 的老数据诚实标「历史缺失」，仅反映一致性而非绝对对错）。
  - `token`、`耗时`、`verdict` 各自标出自己的有效配对数 `n`。
- **展示原则**：只要双路有效配对 `n ≥ 10` 就正常展示；每周标定题若有数据则作附表，绝不拖累 Q2 整块置灰。

#### Q3：谁干活最快？（双路同题完成耗时为主，拆解「吐字速度 × Q2 Token 效率」）
- **核心思路**：**绝不拿裸 `token/秒` 判谁最快**（例如 A 模型 `5000 tok/s` 但要花 `3 倍` Token 才能干完同一件事，实际比 `3000 tok/s` 的 B 模型更慢）。直接拿**双路审核里干同一份任务谁先高质量干完**作为主指标，同时把耗时拆成「原始速度 × Q2 同题 Token 效率」两项因子，让人一眼看清快/慢的原因。
- **公式**（严格复用 Q2 的父轮次同题配对）：
  - `单次端到端耗时` = `ended_at - running_started_at`（缺 `running_started_at` 回退 `started_at`）。
  - **主指标 1 — 同题完成耗时比 `(A ÷ B)`** = `中位耗时(A) ÷ 中位耗时(B)`（比值 `< 1` 说明干完同一份活 A 更快，天然包含吐字速度与 Token 啰嗦程度的综合结果）。
  - **主指标 2 — 有效干活速率（等价任务/小时）** = `(1 - 失败率) × 3600 ÷ 中位耗时(秒)`（合并耗时与成功率，避免“失败得快反而排第一”）。
  - **原因拆解（联动 Q2）**：并排展示 `原始产出速度 (output_tokens ÷ 秒)` 与 `Q2 同题 Token 倍数 (A ÷ B)`，并支持高峰/低谷分组对比。
- **展示原则**：只要双路配对 `n ≥ 10` 就正常展示；同角色全量耗时作为补充附表，不因缺少逐条流式时间戳把 Q3 整块置灰。

#### Q4：哪家厂商最大方？（直接比免费提前重置的次数与送出额度）
- **核心思路**：直接比各家**提前免费重置（early clear / partial refill）的确认次数**和**累计白送的周额度%**。
- **公式**：
  - 提前重置判定：`b.observed_at < a.resets_7d - 300`（比原定重置时间提前 ≥5 分钟）且 `a.used_7d - b.used_7d ≥ 5%`，排除换套餐日 ±1 天，经连续 ≥2 次采样确认。
  - `慷慨排行`：先按 `确认次数` 降序，次数相同再按 `累计白送额度%` 降序。
- **展示原则**：只要 `weekly` scope 有历史观测就直接展示真实次数（当前 Codex 1 次送 100%、MiniMax 1 次送 98%、其余 0 次），不再因总次数 `< 3` 藏进置灰里，仅文字标注「当前观测天数 N 天，持续累积中」；只有快照、无历史采样的 bucket（如 `agy:argon`）独立标为「缺历史观测」。

#### Q5：预扣准不准？（完整并发段实占额度 vs 当前预扣设置）
- **核心思路**：不绕道美元单价，直接对比**并行跑完完整任务时云端实际涨了多少额度**与当前 `inflight_hold_pct` 设置，同时避开“半途未完任务 + 1% 整数跳变 + 丢掉 0 增量段 + 适配器 5h 占位零值 + 跨重置截断”五种统计伪影。
- **公式**（按 `quota_scope_id` 分别处理 7d 与 5h 窗口）：
  1. **窗口可观测性前置判定**：仅当该窗口在配额历史上存在真实观测（对 5h 窗口必须有 `resets_5h IS NOT NULL` 或出现过 `used_5h > 0`）时才纳入统计；像 Claude / MiniMax 适配器在无 5h 窗口时写入的占位 `used_5h = 0, resets_5h = NULL` 直接标为「缺 5h 观测」，**绝不当成实测零消耗**。
  2. **合并为完整活跃/并发段（绝不丢弃真实 `Δpct == 0` 的活跃区间，且严格排除跨重置段）**：把连续有归属该 scope 子代理在跑的相邻采样合并，一直覆盖到**该批次在跑任务全部结束后的下一次配额采样**，算出整段的：
     - `整段云端实涨 Δpct`（含中间真实 0 增量段，消除 1% 量化阶梯和未完长任务截断误差）；
     - **跨重置排除**：若整段内相邻采样发生重置（`resets_*` 跳变 ≥300 秒或 `used_*` 回落 ≥5%），重置前最后一次采样到清零间的消耗不可恢复，该跨重置段仅作原始观测展示并标「跨重置」，**严禁计入每任务实占均值与预扣建议**；
     - `整段内完成的归属该 scope 子代理任务数 N_done`；
     - `段内最大并行数 k_max`。
  3. **核心对照指标（同时间尺度对齐）**：
     - `平均每完成 1 个任务实占额度%` = `所有合规完整段的 ΣΔpct ÷ ΣN_done`（另单列 `k_max ≥ 2` 并行段平均值）；
     - 并行同尺度对照：`k_max × 实测单任务实占%` 直接对比 `k_max × 当前 inflight_hold_pct`（避免拿整段累计 Δpct 去比瞬时峰值预扣）。
  4. **主对话混入护栏与建议规则**：
     - 结合主对话扫描覆盖时间窗判断：若某整段期间该 scope 有本机主对话活动，或该源扫描覆盖不足（无法证明无主对话），标注「含主对话混入/覆盖不足（实占% 为上界）」并排除在“自动调低预扣”建议之外；
     - `raise / lower` 建议仅由合规干净完整段（`N_done ≥ 20`）的每任务实占% 驱动，否则输出实测均值供参考并给 `keep`；**绝不自动改任何配置文件**，固定注明「建议需人工确认」。

#### Q6：浪费在哪里？各订阅值不值？（按额度桶的同题真实月费 + 浪费结构）
- **核心思路**：彻底废除“公开 API 标价 × Token ÷ 月费”作为“值不值”主指标；改按**干同一件事，烧掉哪家订阅的真实月费更少**来比划算程度。
- **公式**：
  1. **同题单次真实月费成本（核心主指标，严格按实际消耗的 `quota_scope_id` 额度桶匹配 Q1）**：
     - `每 1% 周额度真实月费` = `该订阅月费 ÷ 4.345 ÷ 100`（若同一订阅含多个独立周桶，如 `agy:gemini` 与 `agy:3p`、`claude:default` 与 `claude:fable`，在卡片中明确注明该桶共享订阅月费、不跨桶合并未归因涨幅）。
     - `单题消耗周额度%` = `该模型在双路同题下的平均 Token ÷ 该模型实际所耗 quota_scope_id 在 Q1 的每 1% 对应 Token`。
     - `同题单次真实月费成本` = `每 1% 周额度真实月费 × 单题消耗周额度%`。
     - **护栏**：仅当该额度桶在 Q1 达到分母门槛（`burned_pct ≥ 10%`）且归因充分（未归因 `≤ 20%`、无缺主对话）时展示真实月费估计；若该桶不满足（例如 `agy:3p` 目前只烧 `4.99%` 或 `agy` 缺主对话），**仍正常展示该对双路的「同题平均 Token、耗时、失败率」**，仅把“折算美元成本”一列标为「该桶样本/归因不足，暂不折算」，绝不把别的桶的未归因涨幅摊过来。
  2. **全盘单次有效任务真实月费成本（辅助主指标）**：
     - 只统计**成功完成且非空补丁**的任务，按 `(account_id, role)` 统计，并按**该账号实际有数据的活跃天数**折算对应月费（`月费 × (账号活跃天数 ÷ 30.4) ÷ 有效完成任务数`），绝不拿 70 天跨度去错摊只有 9 天数据的账号。
  3. **浪费结构（保留并精简）**：
     - `空补丁率`（`implement` 已完成但无有效改动占比）、`失败/取消/超时消耗 Token 占比`、`上下文每轮膨胀倍数`、`重置前未用完额度%（100 - used_7d）`、`打满后空等小时数`。

#### Q7：流程改进有没有效？（同模型同档位的前后 Token 用量对比）
- **核心思路**：直接按配置变更点（`config_generation`）或手工里程碑（`milestones`），对比**改动前 vs 改动后**单任务 Token 用量有没有降下来，但**必须固定同一 `(role, model_id, effort)` 分层比较**，防止把“换了更贵/更啰嗦的模型”错当成“流程改坏了”（线上实测 `gen 25 → 26` 按 role 混看是涨 `+64%`，固定 `MiniMax-M4` 同档后其实是降 `-16.6%`）。若早期记录的 `effort` 为空串（未记录字段而非切换档位），且对比两侧仅差记录状态，允许回退到 `(role, model_id)` 对比并在行内注明「早期未记录 effort」。
- **公式**（剔除标定题，按 `(变动前后分段, role, model_id, effort)` 分层，空 `effort` 回退见上）：
  - 并排展示改动前后的**样本数（`n_before / n_after`）、中位总 Token、平均总 Token**（附 `input / cache_read / cache_write / output` 构成）；
  - `中位 Token 变化%` = `(改动后中位 Token - 改动前中位 Token) ÷ 改动前中位 Token × 100%`（同步给均值变化%）；
  - **打标护栏**：仅当同 `(role, model_id, effort)` 两侧样本数均 `≥ 10` 时才给绿/红效果标记（负值省 Token 绿标、正值变费红标）；样本不足或跨段无可比模型时照常列出描述数字，不误打红绿。
  - 附带 `start_new_task` 建议采纳率与空补丁率变化，用于交叉确认省 Token 不是靠偷工减料。

---

## 三、逻辑步骤（严格按先审后写、先红后绿推进）

1. **第 1 部分审阅与确认**：双路复核 v2 口径收敛（0 P0 / 0 P1），并与用户确认上述修正。
2. **第 2 部分技术设计并审阅**：落实到 [analytics.py](file:///Users/hft/Proj/mcp/src/agent_broker/analytics.py) 与 [dashboard.py](file:///Users/hft/Proj/mcp/src/agent_broker/dashboard.py) 的具体函数、每题 `methodology`（`how / formula / explain / caveats`）数据结构、父轮次配对算法、完整并发段合并算法、前端公式卡片渲染与测试清单，走审阅收敛。
3. **先写 failing test 再修改代码**：按步更新单元测试（覆盖全部 7 题新公式与双路审阅提出的真实边界用例），先红后绿，全量 pytest 通过。
4. **线上库验收与刷新 ZeroTier 网页**：用真实 `state.db` 跑通新 Dashboard，核对每题数值与公式卡片，直接刷新 `http://10.147.19.149:18787/` 供用户检视，确认后再提交推送。

---

## 四、明确红线

- 不新增任何锁；不改 `config.yaml` schema；不改 `turn_timeout_seconds`（保持 `59940`）。
- Dashboard 保持纯只读、单文件零外链离线 HTML。
- Q5 只出建议、绝不自动改配置文件。
- 过滤 `<synthetic>` 占位行，不编造任何缺失数据。


---

# 第 2 部分：技术细节设计（严格遵守第 1 部分口径）

> 本部分不改数据库表结构、不新增锁、不改 `config.yaml` schema、不改 `turn_timeout_seconds`。所有改动仅落在分析层、展示层、CLI 与测试文件。

## 五、涉及文件与接口设计

| 文件 | 改动职责 |
|---|---|
| `src/agent_broker/analytics.py` | 1) `Section` 新增可选字段 `methodology: dict[str, Any]`（`how` / `formulas` / `explain` / `caveats`）；2) 新增重置时间 ±300s 聚类、`<synthetic>` 过滤、父轮次双路配对 `extract_dual_review_pairs`、完整并发段合并 `merge_active_segments`；3) 按第 1 部分重构 `compute_q1`–`compute_q7` 与对应 `METHODOLOGY_DOCS[1..7]` |
| `src/agent_broker/dashboard.py` | 1) HTML 每题标题下方渲染「评估方式与计算公式」说明卡片（固定展开、清晰排版、`html.escape` + 防外链）；2) 按 v2 主指标更新 Q1–Q7 内联 SVG 图表与表格列；3) 终端 `render_terminal(report, *, explain=False)` 支持可选打印每题公式说明 |
| `src/agent_broker/cli.py` | `agent-broker dashboard` 新增可选开关 `--explain`（透传给 `render_terminal(..., explain=args.explain)`），保持在 `BrokerService()` 前 early-return、纯只读 |
| `tests/test_analytics_q1.py` / `tests/test_analytics_q2_q7.py` / `tests/test_dashboard.py` | 先红后绿更新与补充覆盖所有 v2 口径与真实边界的单测 |

---

## 六、核心模块技术规格

### 6.1 `Section.methodology` 与基础辅助函数（`analytics.py`）

```python
@dataclass(frozen=True)
class Section:
    question: int
    title: str
    status: str
    metrics: tuple[Metric, ...]
    rows: list[dict[str, Any]]
    methodology: dict[str, Any] = field(default_factory=dict)
    # keys: {"how": str, "formulas": list[str], "explain": str, "caveats": list[str]}
```
- `section_to_dict(sec)` 透传 `"methodology"` 字段；旧测试若未传入 `methodology` 默认为空 dict，不破坏向后兼容。
- **过滤系统占位模型**：`SYNTHETIC_MODELS = frozenset({"<synthetic>"})`；读取 `attempts` 时过滤 `attempts.model_id in SYNTHETIC_MODELS`，读取 `main_chat_usage_hourly` 时过滤 **`main_chat_usage_hourly.model in SYNTHETIC_MODELS`**（真实列名为 `model`，非 `model_id`）。
- **周重置周期聚类** `_assign_reset_clusters(samples: Sequence[dict]) -> list[str]`：
  - 按 `observed_at` 升序扫描，仅在真正跨重置周期时切新簇：① 发生用量回落（`b.used_7d <= a.used_7d - 5.0`），或 ② 非空置漂移下的重置时间跳变（`a.used_7d > 0` 且 `|b.resets_7d - a.resets_7d| > 3600` 秒）；**忽略 `used_7d == 0` 空置期间 `resets_7d` 随时间前移几百秒的滚动漂移**，也自动合并 `10:00:00` 与 `09:59:59` 这种 ±1 秒抖动；并且固定钳位 `win_start = min(max(period_start, first_sample_ts), win_end)` 确保 `win_start <= win_end` 恒成立。

### 6.2 父轮次双路配对器 `extract_dual_review_pairs`（Q2 / Q3 / Q6 共用）

1. **配对源与轮次对齐（严格对齐现网 `runner.py:1141` 与真实表结构）**：
   - 遍历全部 `role IN ('review', 'plan_review', 'code_review')` 的父审核 `turns`（不只查有子任务的父轮，从而同时捕获 `turns.summary_json.dual_review.degraded_to_single == True` 的单路降级记录，线上共 56 条）：
     - **优先路径**：读取父轮 `turns.summary_json -> reports[]`（真实库有 `child_task_id`、无 `child_turn_id`，`turns` 表也无 `started_at`）；按现网 `runner.py:1141` 语义，每个父轮新建独立子任务并只读子任务 **`turn_id = 1`**，因此严格按 **`(child_task_id, turn_id=1)`** 定位子轮，并按该子轮的 `active_attempt_id`（缺失回退子轮 1 最新 attempt）取该轮实际执行，彻底隔离后续人工追加的子任务第 2+ 轮。
     - **回退路径（老数据无 `reports` 时）**：按 `(parent_task_id, round(created_at))` 把同秒创建的 2 条子任务归为同一轮，同样严格取各自 `turn_id = 1` 的 `active_attempt_id`。
   - 只接受恰好 2 路已结束子任务构成的一轮配对；单路降级单独计数 `degraded_single_count`，不混进两两配对。
2. **模型对归一化**：
   - 两路模型记为 `(m1, m2)`；若任一为 `None`/空跳过（单计 `missing_model_pairs`）。
   - 若 `m1 == m2`，标记 `same_model_pair=True`（放入辅助行，不和跨模型对比混在一起）。
   - 跨模型按无序规范键 `model_a, model_b = (m1, m2) if m1 <= m2 else (m2, m1)` 归并，同步翻转对应统计量（token、duration、status、verdict、quota_scope_id）。
3. **分项有效计数（防幸存者偏差）**：
   - `n_rounds_total`：该模型对全部已结束双路轮数 → 用于算 `fail_rate_a` / `fail_rate_b`。
   - `n_pairs_token`：双侧均 `completed` 且双侧均有非 NULL token 的轮数 → 用于算 `avg_tokens_a/b`、`median_tokens_a/b`、`token_ratio_avg`、`token_ratio_median`、`output_ratio_avg`。
   - `n_pairs_duration`：双侧均 `completed` 且双侧均有有效 `ended_at` 且 `duration > 0` 的轮数 → 用于算 Q3 `median_sec_a/b`、`duration_ratio`、`effective_tasks_per_hour_a/b`、`raw_output_tps_a/b`。
   - `n_pairs_verdict`：双侧均有非空 `review_verdict`（来自父轮 `reports[].review_verdict`）的轮数 → 用于算 `disagree_rate`；其余计为 `verdict_missing_pairs`（明确显示「历史/字段缺失 N 轮」）。

### 6.3 Q1–Q7 精确实现口径（`analytics.py`）

#### Q1 `compute_q1`（每周 Token 容量趋势）
- 按 `(quota_scope_id, reset_cluster)` 分组：
  - `period_start = cluster_reset_ts - 7 * 86400`（`weekly`）；
  - **严格同窗口裁剪**：`win_start = min(max(period_start, first_sample_ts_in_cluster), win_end)`、`win_end = last_sample_ts_in_cluster`、`observed_hours = (win_end - win_start) / 3600`。
  - 分子：仅累加落入 `[win_start, win_end]` 内归属该 `quota_scope_id` 的 `attempts`（按 `ended_at`，过滤 `attempts.model_id in SYNTHETIC_MODELS`）+ 对应 `main_chat_usage_hourly`（过滤 `model in SYNTHETIC_MODELS`）：
    - **小时桶边界防高估**：对 `main_chat_usage_hourly`，严格只把**完全落在窗口内的整小时桶**（`hour_start >= win_start and hour_start + 3600 <= win_end`）计入确定值，首尾跨界半小时桶的 Token 单独记录为 `boundary_hour_tokens` 并在行备注标明不确定范围（绝不把窗口前 546 万 Token 的跨界整桶硬塞进窗口内）；
    - `claude:default` 总桶动态聚合 `scope_key IN ('claude:default', 'claude:fable')` 时在行内明标 `is_combined_bucket=True`，任何跨行求和严禁把 `claude:default` 总桶与 `claude:fable` 子桶重复相加。
  - 分母：`burned_pct = max(0.0, cluster_end_used - cluster_start_used)`（单重置聚类内的净涨幅，与 Q5 及第 1 部分「实涨增量」完全一致，彻底消除 `agy:gemini` 周期内 59 次小幅回落导致正向累加把 `25.33%` 虚夸成 `109.85%` 4.34 倍的失真；补一条该振荡形态的先红后绿用例）。
  - 仅当 `burned_pct >= 10.0` 时计算：`tokens_per_1pct_{total,input,cache_read,cache_write,output}` 与 `weekly_capacity_tokens = tokens_per_1pct_total * 100`。
  - **未归因检测（保留非自指下限）**：保留 `zero_activity_unattributed_pct = Σ(Δpct_i where C_tok_i == 0) / ΣΔpct_i`（用 Token 零活动区间判断，直接抓住 `agy:gemini` 涨 24.52% 但 0 活动！），外加保守上界；`cache_read_share = cache_read / total_tokens` 显式输出到每行。
  - **四重趋势判读护栏**：单周期始终展示观测值；跨周期下「缩水/扩容」结论要求同时满足：① 同 scope 至少 2 个可比周期（均 `burned_pct >= 10` 且 `observed_hours >= 24`）；② 非饱和（连续 ≥6 次 `used_7d >= 99.5` 为饱和）；③ `zero_activity_unattributed_pct <= 0.20` 且无缺主对话源；④ 四类分项（至少 `output` 与 `input`/`cache_read` 同向）同向变化。不满足时 `trend_verdict = "observing"`（展示数据、不下缩水结论），**section 状态按主观测是否有数据判定**：只要存在有效周期观测行，section 可正常展示并在指标备注说明「样本积累中/含未归因」。

#### Q2 `compute_q2`（双路效率与质量）
- 主表 `kind="dual_pair"` 直接来自 `extract_dual_review_pairs`（跨模型对为主，同模型自配对 `kind="same_model_pair"` 单列）。
- 每行含：`model_a, model_b, n_rounds_total, n_pairs_token, avg_tokens_a, avg_tokens_b, median_tokens_a, median_tokens_b, token_ratio_avg, token_ratio_median, output_ratio_avg, fail_rate_a, fail_rate_b, n_pairs_verdict, verdict_missing_pairs, disagree_rate`。
- 若有 `benchmark_runs` 记录，附带 `kind="track_b"` 附表；**`benchmark` 为空绝不拖累 Q2 整体状态**——只要跨模型主表最大 `n_pairs_token >= 10`，Q2 主状态即为 `ok`！

#### Q3 `compute_q3`（双路同题完成耗时 + 拆解 Q2 效率因子）
- 主表 `kind="dual_speed"` 复用 `extract_dual_review_pairs`：
  - 每行含：`model_a, model_b, n_pairs_duration, median_sec_a, median_sec_b, avg_sec_a, avg_sec_b, duration_ratio (median_a / median_b), fail_rate_a, fail_rate_b, effective_tasks_per_hour_a, effective_tasks_per_hour_b, raw_output_tps_a, raw_output_tps_b, q2_token_ratio_avg, peak_duration_ratio, offpeak_duration_ratio`。
  - 严格公式：`effective_tasks_per_hour = (1.0 - fail_rate) * 3600.0 / median_sec`（`median_sec > 0`）。
  - 同角色全量耗时表保留为 `kind="role_duration"` 附表（继续禁止跨 role 聚合，`CrossRoleAggregationError` 护栏保留）；**不再因缺少流式逐条时间把 Q3 置灰**——只要 `n_pairs_duration >= 10`，Q3 主状态即为 `ok`！

#### Q4 `compute_q4`（提前免费重置次数排行）
- 沿用 `detect_early_resets`（仅 `confirmed`）；为每个 scope 额外统计 `observed_days = (max_obs - min_obs) / 86400`。
- 额外扫描 `quota_snapshots` 中存在但 `quota_history` 中无行的 scope（如 `agy:…:argon`），输出 `status="no_history"` 行独立标注「仅快照、缺历史观测」。
- 排行排序键：`(-confirmed_total, -gifted_pct_total, scope)`；只要有 `weekly` scope 存在历史观测，直接输出真实次数与 `rank`（section 主状态为 `ok`，当总确认次数 `< 3` 时在 note 明注「当前观测 N 天、确认 M 次，持续累积中」）。

#### Q5 `compute_q5`（完整并发段实占% vs 当前预扣）
- **专用 attempt 查询（绝不复用过滤掉在跑任务的 `load_attempt_rows`！）**：为 Q5 单独查与配额采样区间 `[samples[0].observed_at, samples[-1].observed_at]` 相交的全部归属该 scope 的 `attempts`（`started_at <= last_sample AND (ended_at IS NULL OR ended_at >= first_sample)`），**完整包含 `ended_at IS NULL` 的在跑任务**。
- 新增纯函数 `merge_active_segments(samples, attempts, *, window_kind, mainchat_hours, mainchat_scan_covered_until)`:
  1. **窗口可观测性判定（修正 MiniMax 占位 5h 零值）**：对 `window_kind == "5h"`，沿用现网 `analytics.py:1938` 语义——**仅当该 scope 至少出现过一次 `used_5h > 0` 时才判为 `window_observable=True`**（`resets_5h IS NOT NULL` 不作为可观测证据，从而对 MiniMax `used_5h` 恒 0 且 `resets_5h` 推进、以及 Claude `used_5h=0/resets_5h=NULL` 均准确判为「缺 5h 观测」，绝不算 `0%`）。
  2. **合并完整活跃/并发段（首尾双端校验 + 保留真实 0 增量段）**：
     - **起点基线校验**：若在首条采样 `samples[0].observed_at` 时刻已有任务在跑（`started_at < samples[0].observed_at < COALESCE(ended_at, ∞)`），说明该批次缺少起点前基线，标记首段 `incomplete_start=True`（排除出均值与建议，防只看半段涨幅低估每任务实占%）。
     - 对相邻采样间隔 `[t_i, t_{i+1}]`，只要有归属该 scope 的活跃任务相交就并入当前段，直到出现首个 `active == 0` 的间隔才封口（**完整保留段内真实 `Δpct == 0` 间隔**）；若直到末条采样仍有活跃/在跑任务（含 `ended_at IS NULL`），该尾段标 `incomplete_end=True`（排除出均值与建议）。
  3. **跨重置判定**：段内任一相邻采样若 `|resets_{w}_b - resets_{w}_a| >= 300` 或 `used_{w}_a - used_{w}_b >= 5.0` → 标 `crossed_reset=True`，仅作原始观测展示，**排除出均值与建议**。
  4. **主对话混入/覆盖水位判定**：覆盖水位直接取 `main_chat_scan_state` 对应该源且 `last_error IS NULL` 的 **`last_scan_at`**（真实列为 `source / cursor / last_scan_at / last_error`，绝无 `updated_at`！`agy` 无扫描源记为 `None`）；若该段期间 `mainchat_hours` 有非零记录，或 `mainchat_scan_covered_until is None`、或存在 `last_error`、或 `mainchat_scan_covered_until < seg_end + 60`（兼容 `mcode` 因在途任务提前停止游标推进的保守情形）→ 标 `has_mainchat_or_unscanned=True`（实占% 标为上界，**禁止据此下调预扣**）。
  5. **段内统计与汇总**：
     - 合规段（`not incomplete_start and not incomplete_end and not crossed_reset`）：`N_done` = 段内完成归属该 scope 的任务数，`Δpct` = `end_used - start_used`（非负），`k_max` = 段内最大瞬时并发数。
     - `avg_pct_per_task = ΣΔpct / ΣN_done`（另算 `k_max >= 2` 的并行段子集 `parallel_avg_pct_per_task`）。
     - **并行同尺度对比**：`parallel_expected_pct = avg_k_max * avg_pct_per_task` 对比 `parallel_current_hold_total = avg_k_max * current_hold_pct`（读取 `router.resolve_inflight_hold_pcts`）。
     - **建议驱动规则**：仅由**干净合规段**（`not has_mainchat_or_unscanned` 且 `ΣN_done >= 20`）的 `avg_pct_per_task` 驱动 `raise / lower`（差距 `>= 2%`）；否则 `recommendation = "keep"` 并正常展示实测数字。末尾固定保留 `MANUAL_CONFIRM_NOTE`。

#### Q6 `compute_q6`（按额度桶的同题真实月费 + 全盘有效单价 + 浪费结构）
- **主表 1 `kind="same_task_sub_cost"`**（直接对应用户“Fable 300 万 vs MiniMax 600 万”场景）：
  - 遍历 Q2 跨模型双路配对 `(model_a, model_b)`，为两侧分别定位实际消耗的 `quota_scope_id`（取该配对样本里 `attempts.quota_scope_id` 众数）、对应 `account_id` 的 `monthly_cost_usd`，以及该 `quota_scope_id` 在 Q1 中**最近一个达标可比周期**（若存在多个达标周期取最近期并注明周期标签；均未达标则取最新观测周期并标原因）的 `tokens_per_1pct_total`：
    - `sub_cost_per_1pct = monthly_cost_usd / 4.345 / 100`
    - 仅当该具体 `quota_scope_id` 满足 `q1_burned_pct >= 10` 且 `q1_attribution_clean`（`zero_activity_unattributed_pct <= 0.20` 且非缺主对话源）时计算 `pct_per_task = avg_tokens / q1_tokens_per_1pct_total` 与 `real_sub_cost_usd = sub_cost_per_1pct * pct_per_task`；
    - 否则 `real_sub_cost_usd = None` 并填 `cost_note`（如「`agy:3p` 周耗仅 4.99% < 10%」或「`agy` 缺主对话记录」），**同行的 `avg_tokens_a/b`、`median_sec_a/b`、`fail_rate_a/b` 照常展示**！
- **主表 2 `kind="effective_task_cost"`**（全盘有效产出真实月费，严格与第 1 部分「活跃天数」对齐）：
  - 按 `(account_id, role)` 统计 `status='completed'` 且非空补丁的普通任务数 `n_effective`；
  - **`active_days` 精确定义**：统计该 `account_id` 在查询窗口内所有已完成普通 `attempts` 按本机时区（`Asia/Hong_Kong`，与峰谷一致）去重后的**有活动自然日个数**（`>= 1`），而非首尾时间跨度（避免无活动空窗日把单价虚抬 47%）；
  - `prorated_cost_usd = monthly_cost_usd * (active_days / 30.4375)`；`cost_per_effective_task = prorated_cost_usd / n_effective`。
- **附表 3（浪费结构）**：保留 `empty_patch_rate`、`failed_token_share`、`context_snowball`、`reset_waste_pct`（仅 `weekly`）、`idle_hours_after_saturation`；彻底移除旧版“公开 API 账面倍率 ROI”作为主结论。

#### Q7 `compute_q7`（同模型同档位的前后 Token 对比）
- 分段依据：`subscriptions.milestones`（若配置）优先，否则按相邻 `config_generation` 成对切段（保留每对相邻段 `gen_prev -> gen_next`，不跨档混并）。
- 按 `(role, model_id, effort_norm)` 分层对比 `before` vs `after`：
  - **兼容真实库 SQL `NULL` effort**：把 `effort IS NULL OR effort == ""` 统一归一化为 `None`（未记录）；若同一相邻段内同一 `(role, model_id)` 仅存在记录状态差异（一侧全为 `None`，另一侧全为单一具体 `effort` 如 `'high'`，不存在多档混杂），允许回退配对并打上 `effort_note = "早期未记录 effort"`；
  - 每行输出：`segment_pair, role, model_id, effort, effort_note, n_before, n_after, median_tok_before, median_tok_after, delta_median_pct, avg_tok_before, avg_tok_after, delta_avg_pct, empty_patch_before, empty_patch_after, verdict`；
  - `verdict`：仅当 `n_before >= 10 and n_after >= 10` 时按中位变化打标（`delta_median_pct <= -5% -> "improved"`、`>= +5% -> "regressed"`、中间 `(-5%, +5%) -> "flat"`，减少小波动误报警；该 ±5% 噪声带宽同步写进 Q7 公式说明卡片）；样本不足则 `verdict = "insufficient_sample"`（照常展示描述数字，不打红绿）。
  - 保留 `kind="adoption"`（`start_new_task` 建议采纳率与 `caller_missing`）。

---

### 6.4 HTML 公式说明卡片与图表升级（`dashboard.py` + `cli.py`）

- 在 `_section_html(sec)` 中，紧跟题目标题与状态胶囊之后，渲染 `<div class="method-box">`：
  - 标题「评估方式与计算公式」；
  - **怎么评估**：`methodology["how"]`；
  - **计算公式**：逐条 `<code class="formula">...</code>` 展示；
  - **怎么看 & 注意事项**：`methodology["explain"]` + `methodology["caveats"]` 列表。
- 所有文本继续经 `_esc(...)`（含 `//` 转义防外链），`_assert_offline` 零外链正则继续强制生效。
- 更新 `_charts(q, rows, gray)` 为 7 题主指标画内联 SVG（Q1 每周 Token 容量柱/折线、Q2 双路同题 Token 比柱状、Q3 双路耗时与有效任务/小时对比、Q4 提前重置次数与白送% 柱状、Q5 实占% vs 当前预扣对比、Q6 同题真实月费成本与浪费柱状、Q7 改动前后中位 Token 变化% 双向柱状）。
- `cli.py`：`dashboard` 子命令增加 `--explain` 参数，终端模式开启时在每题下方打印对应公式与解释。

---

## 七、分步实施与测试清单（先红后绿）

| 步 | 范围 | 先写 failing test | 验收标准 |
|---|---|---|---|
| **V2-T1** | `src/agent_broker/analytics.py` + `tests/test_analytics_q1.py` + `tests/test_analytics_q2_q7.py` | 新增覆盖：±300s 重置聚类、`<synthetic>` 过滤、Q1 同窗口裁剪与 `cache_read` 四类护栏、Q2/Q3 父轮次对齐（构造多轮父任务复现原反转陷阱并验证修复）、Q3 有效干活速率、Q4 次数排行 + `no_history` 桶、Q5 完整并发段含 0 增量 + 过滤占位 5h 零值 + 排除跨重置段 + 主对话盲区护栏、Q6 按具体额度桶分母防 AGY 跨桶污染 + 账号活跃天数折算、Q7 `(role, model_id, effort)` 分层 + 空 effort 回退 + `n>=10` 才打红绿、全部 7 题 `methodology` 字段非空 | 新单测先红后绿；全量 pytest 全绿；线上 `state.db` 只读冒烟验证 Q2/Q3/Q4/Q6 正常出数 |
| **V2-T2** | `src/agent_broker/dashboard.py` + `src/agent_broker/cli.py` + `tests/test_dashboard.py` | 新增覆盖：HTML 7 题均渲染 `.method-box` 含「评估方式与计算公式」与每题公式文本、零外链断言通过、Q1–Q7 新 SVG 图表对正常/空/部分缺失数据均正常渲染、CLI `dashboard --explain` 输出公式且仍在 `BrokerService()` 前 early-return | 新单测先红后绿；全量 pytest 全绿；生成线上新版快照刷新到 `http://10.147.19.149:18787/` |
