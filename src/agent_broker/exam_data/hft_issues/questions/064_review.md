# 064 连接在任何相位看到延迟标记都回到 DEFERRED（listenKey 过期、停账户）

## 第一部分：目的 / 方向 / 步骤

### 目的

handler 07 有两种情况会把连接标成「延迟」：推送流收到 `listenKeyExpired`（推送连接等新的 listenKey），以及自身请求出了账户 / key
层面的错误时停账户（该账户的连接一直断开到重启）。issue 060 的连接状态机只在启动和 DEFERRED 相位看这个标记：已经 ACTIVE 的推送
连接照常挂在过期的 listenKey 上；停账户时的「标延迟 + 请求重连」反而会把连接重新连回来。060 当时因为 DPDK 生产接收程序也没有这个行为而记为待办
B1。使用者 2026-10-04 定：在状态机里补上——ACTIVE 时看到延迟标记就拆连接、回到 DEFERRED。

做完之后：任何相位（不只 ACTIVE：建连中、握手中、等 101、等重试也一样）看到延迟标记，都先拆掉连接、回到 DEFERRED，等标记清掉
（07 拿到新 listenKey）再按激活建连；停账户的连接停在 DEFERRED 不再回来。Link 收件箱里，被拆掉的已打开会话补一笔 CLOSED。

### 方向（已定）

- 纯函数 `step_control`：非 DEFERRED 相位、延迟标记为 1 -> TEARDOWN、发 CONN_DEFERRED 事件、相位改为 DEFERRED（有 REPORT）、尝试次数清零，
  截断本轮。它排在重连请求与对端关闭之前（同一轮里一起到的请求随这次拆连接一起处理掉，不再另外重连）。
- hook 的 `phase_step`：传输层报的 SUBSCRIBING（DEFERRED，没有 WebSocket）到来时若会话是打开的，先补 CLOSED；07 报的 SUBSCRIBING 不变。
- DPDK 生产接收程序 / DPDK 不受影响（状态机只在 BSD 传输里用）。
- 文档：issue 060 的转移表、order_ring README d-link-conn 的转移表加这一行。

### 步骤

| 步 | 做什么 | 何时生效 | 怎么验收 | 回滚 |
|---|---|---|---|---|
| T1 | 先改测试：状态机穷举（原不变式「非 DEFERRED 相位与延迟标记无关」改为新规则）、驱动序列、hook 的 `phase_step`；在现在的代码上看它们红 | 只改测试 | 红 | 撤回 |
| T2 | 改 `conn_sm_logic.hpp`、`link_transport_hook.hpp` | 只影响开发机上的 Link 测试程序 | 单测绿；Link 验证块；BSD 下单链路测试实连 | 撤回提交 |
| T3 | 假 WS 加「listenKey 过期」场景：推送连接被拆、回 DEFERRED、拿到新 key 后重连、新连接上的消息照常进收件箱 | 同上 | 场景自动判定 PASS | 撤回提交 |
| T4 | 文档（issue 060、README d-link-conn、`doc/policies.md` 不涉及）、进度表；两周期真单 | 不部署 | PASS | — |
