# Issue 192：日检脚本 `check_bsd_mkt.sh` 跨重启重复计数（原 `check_merged.sh --link` 同类问题，目标调整为 BSD 行情接收程序及共用部分）

## 范围调整依据（使用者 2026-12-02）

- 使用者 2026-12-02 定：淘汰的只是合并版进程（新主版本上线后删除合并版入口与专属脚本），**BSD 行情接收程序、DPDK 行情接收程序本体保留、优化提升照做**，DPDK Link 试验程序保留作 DPDK Link 先遣试验板。
- 因共用日检脚本 `tools/ops/check_bsd_mkt.sh:61-75` 存在与 `check_merged.sh --link` 相同的跨重启全日志扫描未按本代截断问题，使用者 2026-12-02 定：**本 issue 不结案**，目标调整为修复 `check_bsd_mkt.sh`（及共用部分）的跨重启重复计数逻辑；`tools/ops/check_merged.sh --link` 仅属合并版专属脚本，随新主版本上线淘汰，不再单独修复。

## 现象与证据

- **原触发背景（合并版现场）**：2026-11-27 08:02 合并版换上每组 3 条连接的新件重启后，`check_merged.sh --link` 的 `link-groups` 行显示每组 `6/6`（当代实际 `3/3`），原因是直接对整份 `$LOG` 扫描连接恢复/断连事件，把同一日志文件内上一代进程的连接编号也计入（出处 `../<上游仓>/wip/HANDOFF.md:21`、`wip/HANDOFF.md:137`、`../<上游仓>/wip/28_rt_line_merge/analysis/backlog_two_weeks.md:17`）。
- **现行目标代码位置（BSD 行情接收程序及共用部分）**：`tools/ops/check_bsd_mkt.sh:61-75`：
  - 第 61–65 行（无 `ROLE`）与第 70–74 行（带 `ROLE`）的 `groups:` 检查直接对整份 `$LOG` 执行 `grep -o 'WS_FULLY_RESTORED ...\|RECONNECT_START ...\|WS_DEAD ...' "$LOG"`，再按 `conn` 编号累计 `last[c]` / `n[grp[c]]++` 与 `ngroups`，没有截取本代日志；跨重启（尤其连接数变化或新代连接未恢复时）旧代记录会混入统计、掩盖当代真实连接状态。
  - 同文件对照：`tools/ops/check_bsd_mkt.sh:85` 在计算 `gaps:` 时已按最后一条启动横幅 `gen_off=$(grep -ab 'Connections: ' "$LOG" | tail -1 | cut -d: -f1)` 截断到本代日志，而 `groups:`（61–75 行）与 `fatal:`（78 行）尚未按本代截断。
- **不再处理的合并版专属部分**：`tools/ops/check_merged.sh:83-93` 写死 `--role <合并版>`，随新主版本上线淘汰；过渡期下单链停机（`../<上游仓>/issues/017_prod_order_chain_switch_to_new_main.md:12`），不单独修改。

## 已做过的事

- 2026-11-27 08:02 合并版收尾验收时发现并登记进 HANDOFF（出处 `wip/HANDOFF.md:137`、`../<上游仓>/wip/HANDOFF.md:21`）。
- 2026-12-01 已在源码定位到 `tools/ops/check_merged.sh:84-93` 与 `tools/ops/check_bsd_mkt.sh:61-75` 均缺少按本代日志起点的截断。

## 下一步

1. 核实 BSD 行情接收程序日志在子进程每日重启与主进程重启时写入的代次分隔行（确认 `Connections: ` 或其他启动横幅在两种重启下均准确可用），并检查 `check_dpdk_mkt.sh` 等同类日检脚本是否共用或存在同类逻辑。
2. 在 `test/auto/test_check_bsd_mkt.sh`（或对应日检测试）先写 `failing test` 复现同一日志跨重启下 `groups:` 混入旧代连接导致重复计数或假绿。
3. 修复 `tools/ops/check_bsd_mkt.sh`（及确认需同步的共用逻辑）仅统计本代日志，跑通对应单测与 `make test NIC_MTU=1500`。

## 待使用者定（开工时再定）

- **`check_bsd_mkt.sh:78` 的 `fatal:` 计数是否随 `groups:` 一并按本代起点截断**：
  - **选项 A**：只把 `groups:`（`check_bsd_mkt.sh:61-75`）改成按本代起点 `gen_off` 截断；`fatal:` 维持扫整份日志，避免重启后漏掉旧代遗留的致命报错。
  - **选项 B**：`groups:` 与 `fatal:` 一并按本代起点 `gen_off` 截断，与 `gaps:`（第 85 行）保持完全一致的本代口径。
