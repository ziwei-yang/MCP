# 分步交棒与上下文换新 — 改前基线记录

- **切换生效时间（Cutoff）**：`2026-12-09 06:38:30 +08:00`（`unix_ts = 1796769510`）
- **对应提交**：
  - `MCP` (`master`): `f34eaca`（`agent-broker` 步末自评注入 + `session_context.next_step_recommendation`）
  - `01_shared_headers` (`main`): `84ddc4b`
  - `websocket_pb` (`main`): `e171a91`
  - `hft_zwy` (`main`): `423576d`
  - 全局系统规则：`~/.gemini/config/GEMINI.md`、`~/.claude/CLAUDE.md`

## 改前 24h 基线（`2026-12-08 07:00` ~ `2026-12-09 06:38:30`，已完成 turns）

| Driver | Role | Tasks | Attempts | Avg Turns/Task | Context 中位数 | Context 峰值 | `>= 180k` 占比 | Turn Total Tokens |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `minimax` | `implement` | 14 | 23 | 1.64 | **315.3k** | **523.3k** | **16/21 (76%)** | 338.0M（含取消任务全量 455.8M） |
| `minimax` | `review` | 20 | 27 | 1.35 | 180.4k | 334.1k | 12/23 (52%) | 99.2M |
| `agy` (Neon/Opus) | `implement` | 15 | 41 | **3.27** | **260.4k** | **511.1k** | **25/41 (61%)** | (记在 `session_*_tokens`) |
| `agy` | `explore` | 11 | 17 | 1.55 | 211.2k | 479.4k | 10/17 (59%) | — |
| `agy` | `review` | 19 | 28 | 1.47 | 265.1k | 506.1k | 20/28 (71%) | — |
| `agy` | `test` | 3 | 3 | 1.00 | 204.3k | 256.2k | 2/3 (67%) | — |

## Cutoff 时刻配额快照（`2026-12-09 06:49`）
- `minimax` (`default`): 7d `99.0%`（重置 `12-15 13:42`）
- `agy` (`gemini`/Neon): 7d `62.4%`, 5h `16.6%`
- `agy` (`3p`/Opus): 7d `40.3%`, 5h `80.6%`
- `codex` (`default`): 7d `83.0%`, 5h `100.0%`
- `claude` (`default`): 7d `100.0%`

## 1–2 天后对比指标
按 `started_at > 1796769510`（`2026-12-09 06:38:30 +08:00`）拉取同样口径：
1. `implement` 的 `latest_context_tokens` 中位数、峰值、`>= 180k` 占比；
2. 单任务平均 `turns` 与单 `implement` 任务平均消耗 tokens；
3. `next_step_recommendation == "start_new_task"` 触发次数与实际采纳率。
