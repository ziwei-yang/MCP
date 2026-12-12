# tmux 配额进度条三色背景（主对话预留色）极简设计

## 目标与硬边界（严格按需求实现，零新锁、零多余改动）
1. **三色背景进度条（从左到右）**：
   - **`RESERVE_BG = "colour228"`**（柔和鹅黄 `#ffff87`）：主对话预留额度（`[0 .. res_cols)`）。与已用浅灰 `colour253`（`#dadada`）、各服务底色（`AGY-G` 青 `#87d7d7`、`Claude` 粉 `#ffafd7`、`MiniMax` 橙粉 `#ffaf87` 等）以及上方子代理行 `colour223`（`#ffd7af`）区分明显，且深色文字对比度 `4.9:1 ~ 14.5:1`。
   - **服务原色 `filled_bg`**：扣除预留后、子代理可自由使用的剩余额度（`[res_cols .. fill_cols)`）。子代理消耗额度时，这一段从右往左缩短；一旦总剩余 `<= 预留比例`，服务原色降为 `0` 列完全消失，只剩左侧预留色 + 右侧已用浅灰，一眼就能看出子代理已停派、剩下的全是主对话预留。
   - **已用底色 `EMPTY_BG = "colour253"`**（浅灰 `#dadada`）：已消耗额度（`[fill_cols .. total)`）。
2. **最大生效预留比例口径（单一真源复用 `router.effective_window_threshold`）**：
   - 单个 worker 在其活跃窗口上分别用 `router.effective_window_threshold` 算预留比例 `100% - threshold`（`7d` 窗口动态时间衰减 / Claude `Fable` 份额 + 保底 / 静态上限；`5h` 窗口仅在 `driver != "minimax"` 且 `has_active_5h(w5, now)` 为真时参与），**取所有方法与活跃窗口中的最大值 `max`**，即真正卡住子代理的预留比例。
   - 同一 `quota_key` 挂多个启用 worker 时（例如 `minimax_acc01:default` 同时挂 `review` 用到 `100%` 的 `minimax_acc01` 与日常停在 `85%` 的 `minimax_work_acc01`），桶级对全部子代理锁死的主对话预留取各启用 worker 预留的 `min`（因此 `AGY-G` 取 `max(5h, 7d)` 最高 `30%`，`Claude` 取 `max(5h, 7d)` 最高 `50%`，不跑主对话的 `AGY-3P`、`Codex`、`MiniMax` 及只看项 `Fable` 均为 `0%`，与 `README.md` 完全一致）。
3. **快路径零额外开销与向后兼容**：
   - `agent-broker tmux-status --from-json` 不实例化 `BrokerService`、不重读 `config.yaml`；由 `runner.py:engine_status()` 在每个 worker 上输出 `quota_policy` 与预计算的 `reserve_pct`，`tmux_status.py` 在本地 3s/60s 重绘或合并 `claude_passive` 时直接按当前 `now` 与最新 `Fable` 用量调用 `effective_window_threshold` 动态重算。
   - 未带 `quota_policy` / `reserve_pct` 的旧缓存或单测合成输入默认 `reserve_ratio = 0.0`，保持原有双色输出不变。

## 修改文件清单
1. `src/agent_broker/runner.py`：`engine_status()` 为每个 worker 输出 `quota_policy`（`block_above_5h_pct`、`block_above_7d_pct`、`max_reserve_5h_pct`、`reserve_7d`）与当前 `reserve_pct`。
2. `src/agent_broker/tmux_status.py`：新增 `RESERVE_BG = "colour228"`、桶级最大预留比例聚合与 `_apply_dual_bg(..., reserve_bg=RESERVE_BG, reserve_ratio=None)` 三段式列宽切分。
3. `tests/test_tmux_status.py`：补齐三色切分几何边界、`##` 转义与样式标签不拆断、`5h`/`7d`/`Fable`/被动缓存最大预留选择、同桶多 worker 聚合及 `engine_status -> render_tmux_status` 端到端单测。
4. `docs/tmux-preview.svg` 与 `README.md`：更新示意图与进度条一行说明，展示三色预留效果。
