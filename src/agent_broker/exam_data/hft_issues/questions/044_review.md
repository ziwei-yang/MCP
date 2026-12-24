# Issue #044: latency-outlier 偵測的 500ms 丟樣盲區 — 越慢越隱形 + 凍結 EMA 污染基準 + all-ACTIVE 連坐閘門

**原始分析（2026-08-14，修復前）：**
發現脈絡：2026-08-14 15:00-15:38 網路劣化事件，測試環境行情接收程序行情延遲升至
0.7~5.4s（`svr` lag 實測），期間 latency-outlier 偵測全程靜默，僅
liveness watchdog 以 ~90 殺/分循環重連。事後檢視機制設計，確認以下
結構性缺口。全域壅塞時「殺線無益」的靜默屬合理取捨，不在本 issue
範圍；本 issue 記錄的是機制在**正常網路**下也存在的盲區。

## 機制概要（核實過的現行行為）

取樣（`src/pipeline/21_ws_core.hpp:1958-1971`）：每個完成解析的行情
frame 以 `本地 CLOCK_REALTIME − 交易所事件時間` 得 latency 樣本
（來源 `saved_exchange_event_time_us`，:1646 handler parse state /
:1683 handler override，:1731 呼叫），進 per-conn EMA
（`src/policy/watchdog.hpp:137-163`，α=1/8，`WARMUP_SAMPLES=8`，
`OUTLIER_MIN_SAMPLES=64` 才有資格參賽）。

判定（`21_ws_core.hpp:1973-2021` + `watchdog.hpp:181-206`）：每秒最
多一次，全部連線 ACTIVE 時，EMA > 2×全場最快 EMA 且絕對差 >50ms →
判離群 → 斷線重連，10s 冷卻。

tracker 生命週期：**僅**在 `reset_watchdog_state`（:1890-1894）歸
零，呼叫點只有兩處——斷線（`on_tcp_disconnected` :621）與重連完成
（WS_FULLY_RESTORED :823，同時設 10s grace :824-828）。

## 缺口 1（核心）：`STALE_REJECT_NS` 丟樣造成「越慢越隱形」＋凍結 EMA 污染基準

`21_ws_core.hpp:1969`：

```cpp
if (latency_ns > STALE_REJECT_NS) return;   // 500ms — 樣本直接丟棄
```

丟棄是無聲的：無計數器、無狀態變更、無事件發佈。配合 LatencyTracker
**沒有任何時效欄位**（只有 `ema_ns`/`last_sample_ns`/`sample_count`；
`is_outlier_eligible()` 只看 `sample_count >= 64`，`watchdog.hpp:159-160`），
產生兩個後果：

```
conn A 正常期累積 64+ 樣本 (EMA=30ms), 之後劣化為持續 >500ms:

  新樣本全數被 :1969 丟棄
      |
      +-> EMA 永久凍結在 30ms, sample_count 不變 -> 永久保有參賽資格
      |
      +-> 後果1 [隱形]: A 實際 2s 慢, 但比較用的是凍結的 30ms
      |                 -> A 永遠不會被判 outlier
      |
      +-> 後果2 [幽靈基準]: A 凍結的 30ms 可能成為全場 min,
                真實活線 (例如實際最快的 90ms) 被拿去和幽靈比:
                90 > 2x30 且 90-30 > 50ms -> 誤殺實際上最快的活線
```

**數學上可證的嚴重度反轉**：`on_sample` 只收 ≤500ms 的值，EMA 是這
些值的凸組合，故 **EMA 恆 ≤500ms——偵測器在結構上不可能回報任何慢
於 500ms 的連線**。實測 log 佐證：全 log 57,164 次
`[WS-LATENCY-OUTLIER]` 觸發的 EMA 均 <500ms（如 8/14 風暴後
conn 17 EMA=258ms、conn 49 EMA=444ms）；而 8/14 期間 svr lag 5.4s
的連線零觸發。中度慢線（300-450ms）會被殺，重度慢線（>500ms）免死。

## 缺口 2：all-ACTIVE 閘門全隊連坐

`21_ws_core.hpp:1993-1995`：

```cpp
// Require all connections ACTIVE
for (size_t i = 0; i < n_active_; ++i)
    if (conn_[i].ws_phase != WsConnPhase::ACTIVE) return;   // 整隊停擺
```

任一連線非 ACTIVE → 全隊偵測提前 return。測試環境行情接收程序基線攪動 ~300 重
連/小時（平均每 12s 有連線在循環），偵測覆蓋窗口實際上高度碎片化；
遇 #037 stale-IP pinning（單條連線永久重連循環）時偵測可停擺數天。

此閘門近乎冗餘：重連中/剛重連的連線 tracker 已被 reset（0 樣本）+
10s grace，本來就無參賽資格。唯一需要它的情境是 DISCONNECTED 瞬間
（:621 reset 前）tracker 短暫殘留舊值——改為 per-conn 過濾
（跳過非 ACTIVE 連線的 tracker）即可等價替代，無須全隊 return。

## 缺口 3：liveness 殺線與 latency 偵測疊加產生滾動空窗

每次 liveness watchdog 殺線 → `reset_watchdog_state`（tracker 歸零）
→ 重連後 10s grace（:827）→ 再累積 64 個**合格**樣本才恢復資格。
網路稍差時 liveness 越活躍，latency 偵測越常失格——恰在最需要時
失效。8/14 風暴中四層（丟樣/閘門/資格/相對基準）同時封死即為極端案例。

## 缺口 4（功能空白）：全域 stale 無任何降級訊號

樣本被 :1969 丟棄時無聲；唯一 latency 相關的對外發佈是殺線當下的
`TransportEventType::LATENCY_OUTLIER`（:2004）。全場皆慢時（8/14
案例：資料帶 5.4s 延遲照常入 MktEvent ring）下游策略端無從得知行情
已 stale，只能自行以 evt ts 對時。

## 影響評估

- 正常網路 + 單條中度劣化（<500ms）：機制運作良好（57k 次觸發紀錄）。
- 單條重度劣化（>500ms 持續）且 liveness 未殺它（資料流不中斷、PONG
  遲到但未逾時）：該線隱形 + 充當幽靈基準，dedup 靠其他快線掩蓋資料
  面影響，但該線浪費頻寬/CPU 且可能誤殺健康線。
- 全域劣化：偵測靜默（部分屬設計取捨），無降級訊號屬實際空白。

## 修法方向（未實作，供規劃）

1. 缺口 1：丟樣時計數 `stale_reject_count`；「連續 N 秒有資料但零合
   格樣本」→ EMA 失格（防幽靈基準）＋視為 outlier 候選（防隱形）。
2. 缺口 2：全隊 return 改 per-conn 過濾非 ACTIVE tracker。
3. 缺口 4：stale-reject 比率超閾值時發 TransportEvent /
   STATUS 降級旗標，讓 ring 下游可感知全域 stale。

相關：#037（stale-IP pinning 令閘門長期封死）、#038（AUTO_RESTART
緩解）。機制程式碼另存在鏡像於 `src/pipeline/20_ws_process.hpp:1887-1951`
（多進程 WS 路徑），修法需同步兩處。
