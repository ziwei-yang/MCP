# T0 核对结果（摘自 t-422a0a95a5 的回报；子代理写的原件在被忽略的目录里，随隔离工作区清掉了）

## 产出
- `src/agent_broker/exam_data/questions/previous_draft_round7.md`（指纹前缀 703ae204262d）、`previous_draft_round6.md`（9fb28d8672ff），从审核日志逐字节还原，与线上库记录一致，无凭证。不要改这两份文件。文件里没有正文结束标记行，需要时在副本上补。
- 字数预期：当前第 1 部分 2997；第 7 轮草稿 8650；第 6 轮草稿 8042。
- 基线测试：996 个里 976 通过、18 跳过、2 个现有失败（`test_minimax_adapter.py::test_minimax_default_implement_only_but_explicit_worker_override_allows_any_role`、`test_usage_history.py::test_quota_history_dedup_heartbeat_reset_and_usage_report`），原因是 worker 环境带 `AGENT_BROKER_WORKER=1`，`cli.py:502` 不许在 worker 里再调 CLI。与本计划无关。

## 和计划不一样的地方
- 原则快照 P2、P3 引的使用者原话各有一句和原消息差几个字；T14 验证用的句子要选逐字一致的。
- 审核用时：GLM 首轮最长 47.2 分钟，Neon 最长 30.2 分钟；T10、T11、T18 定超时按这个数。
- 规则库 `01` 有 7 条、`02` 有 9 条没有加粗标题；T3、T4 拆条不能只按标题找。
- `hft_zwy` 的规则副本也有未提交改动，不只是 `websocket_pb`。
- 线上库 `?mode=ro` 有时打不开，要用 `?immutable=1`（可能看不到最新几条）。
- 第 2 部分收敛的计划现在 74 份，其中缺第 1 部分审核的仍是 34 份；`01_shared_headers` 本地特性分支 18 个。

## 给 T14 的提醒（影响较大）
- 使用者在 AI 忙时输入的消息，Claude 多数只存成 `queued_command` 附件（534 条里 531 条没有普通使用者记录），只查 `type="user"` 会漏。
- `agy` 的 `USER_EXPLICIT`、Codex 的 `user.text` 也可能是程序发的任务书，不能直接当使用者原话。
- Telegram 发来的消息和键盘输入在记录上分不出来。
- Codex 的答提问、Telegram、压缩记录、MiniMax 的答提问，本机没有样本。

## 环境提醒
- worker 里 `HOME` 被改过，路径一律写 `/Users/hft/...`。
- 跑测试加 `PYTHONDONTWRITEBYTECODE=1`。
