# 双路并行审核（Dual-Model Review）极简设计

## 目标与硬边界（严格只做使用者要求的功能，零冗余复杂度）
1. **自动双路不同模型**：`review`（含 `plan_review`/`code_review`）在 `review_policy.yaml` 开启 `fanout: 2` 且未显式指定 `--worker` 时，自动并行启动 2 个不同模型审核；仅剩 1 个模型可用时自动降级单路并明确提示。
2. **审核模型顺位**：`Codex (gpt-6.2-sol)` → `MiniMax-M4` → `Opus / Neon`（强制异族不同模型，优先最强 2 个）。
3. **清晰归属与 1 成 1 败感知**：回传两份独立报告，明确标明「双路审核」以及每份报告由哪个模型产出；1 路成功 + 1 路失败时仍回传 `completed`，同时在结构化字段与正文顶部醒目告知哪一路失败及原因；2 路全败才判失败；运行中途 429 直接算该路失败，不动态拉第 3 个替补。
4. **老会话免重启**：`config.yaml` 零新增键（仅按现行合法格式调整 `pools.review.tiers` 顺位），双路开关放独立文件 `~/.config/agent-broker/review_policy.yaml`（`fanout: 2`，改回 `1` 即回单路）。
5. **极简原则（零新锁、零线程、零无关功能）**：
   - 不加 `.report.md` 额外文件体系，不改各 adapter，不改 `proc.py`；
   - 不做旧任务中途 1↔2 路热切迁移，不做旧 MCP 冷门故障接管；
   - 数据库仅加 1 个可空列 `tasks.parent_task_id`（过滤 `list_tasks` 且子任务绝不写 `reviews` 行）。

## 实现清单（仅 4 个核心模块）
1. **`models.py` + `config.py`**：新增 `ReviewPolicy(fanout: int = 1)` 与 `load_review_policy(config_path)`（读同目录 `review_policy.yaml` 或 `AGENT_BROKER_REVIEW_POLICY`，仅接受 `fanout in (1, 2)`，缺失默认 `1`）。
2. **`router.py`**：新增 `canonical_model_family(model)`、修复 `_simulate_claim(..., is_review=True)` 递增 `review_inflight`，新增 `route_turn_fanout(config, state, role_name, fanout=2)`（非贪心枚举最优 2 个异族模型；无合法双路时降级选最优 1 路）。
3. **`db.py`**：
   - `tasks` 新增可空列 `parent_task_id TEXT`（幂等迁移）；`list_tasks` 过滤 `WHERE parent_task_id IS NULL`；`create_task(..., parent_task_id=None)` 在 `parent_task_id is not None` 时不写 `reviews` 表。
   - 新增 `claim_dual_review_turn`（校验 `queued`/最新轮，置父 `turns.status='running'` 并建 2 个子任务）与 `finalize_dual_review_turn`（原子写入父 `turns.status`、`summary_json`、`ended_at` 与 `reviews` 门禁 verdict）。
4. **`runner.py` + `cli.py`**：
   - `agent-broker run` 在 `review` 池 + `fanout == 2` + 未指定 `worker` + 非子任务时调用 `_run_dual_review_turn`：
     - 选出 1 个模型 → 直接走原有单路，仅在结果里附降级单路提示；
     - 选出 2 个不同模型 → 并行 `subprocess.Popen` 起 2 个 `agent-broker run <child_tid> 1 --worker <wid>`（加隐藏参数 `--expect-review-verdict` 仅用于补丁绑定评审解析 verdict），单线程 `while` 轮询等待结束（收到 `SIGTERM`/`SIGINT` 同步转发给 2 个子进程），汇总两份报告写回父 turn。
   - `get_result` 若当前 turn 的 `summary_json` 含该轮 `dual_review`/`reports`，直接透传返回。

## 部署与回滚
- 部署：更新 live `~/.config/agent-broker/config.yaml` 审核池顺位 + 写入 `~/.config/agent-broker/review_policy.yaml`（`fanout: 2`）+ 同步 `PLANNER_GUIDE.md` / `02_execution_and_git.md` / `GEMINI.md` / `CLAUDE.md`。
- 回滚：把 `review_policy.yaml` 改为 `fanout: 1`（或删除该文件）即刻热回单路。
