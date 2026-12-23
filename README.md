# Discord_Service — 個人智慧生活與台股量化分析助理

這是一個部署於 **Google Cloud Platform (GCP) Compute Engine** 的全方位 Discord 機器人與台股自動化量化分析服務。系統整合了 **FinMind 台股技術面與基本面數據**、**Google Sheets 12 分頁智慧快取資料庫**、**台新證券 Nova API 個人帳務、AI 建倉記憶與開盤作戰中心 (獨立 Google Sheet 5 分頁)**、**隔夜美股與國際情勢自動觀測**、**Plotly 互動式看盤與財報戰情室自動發布 (GitHub Pages)** 以及 **Google Gemini AI 雙層模型智慧診斷**，透過 `systemd` 實現 24 小時常駐與每日自動化選股及帳務排程。

---

## ⏰ 助理的一天：自動化排程時間軸 (Asia/Taipei)

| 時間 / 頻率 | 任務名稱 | 觸發機制 | 執行內容與產出 |
| :--- | :--- | :--- | :--- |
| **週一至週五 07:30** | **台新盤前四態統一開盤作戰戰略書（隔夜終審 × 防賣飛 × 兩階段 Vertex Batch）** | `systemd` (`taishin-morning-brief.timer`) | **SASD v7.2.0 07:30 私人統一盤前終審官 (`morning-brief`)**：<br>1. **0-Token 合流與確定性護欄 (`taishin/macro_context.py` + `services/news_intel_service.py` + `taishin_portfolio_service.py`)**：抓取隔夜美股十大指標＋近 3~5 日連續軌跡（僅保留晨間美股總經新聞，移除日常個股新聞搜尋），偵測**美股休市日防重複扣分**；統一注入**近 10 交易日**台股雙指數中長期結構卡（含近 120 日計算／近 5 轉折截斷自適應 ZigZag 波段轉折與道氏結構頸線判定、市場寬度、上市／上櫃拆分融資與有符號外資台指期淨未平倉）；對昨夜新星執行**最近台股交易日驗證**（含週一見週五，過期標為 `STALE_EXPIRED`）、依選股 `generated_at`＋標題去重，僅就**官方重大訊息（MOPS 重訊，不含媒體稿）**標註 `🆕隔夜新增` vs `☑️昨夜已消化`，並以**主動波段資金池（嚴格隔離 0050/長投）**試算總曝險。持有記憶股同步計算四項強勢豁免之 **防賣飛混合紀律 (`STRONG_ONE_THIRD` 1/3 鎖利 vs `STANDARD_TRIM` 50%+)** 與轉弱變臉紅旗。<br>2. **四態動態路由與單次統一兩階段推論（Vertex Batch 50% off，上限 4500s 至 08:45）**：<br>  • **State A (`UNIFIED`) / State B (`HOLDINGS_ONLY`) / State C (`EMPTY_PREOPEN_REVIEW`)**：有追蹤持股或有效昨夜新星時進入同一套兩階段戰略管線——Stage 1 (`AI_MODEL_HIGH`, `MORNING_BRIEF_USE_VERTEX_BATCH=true` 預設走 Vertex Batch，輪詢上限 `MORNING_BRIEF_VERTEX_BATCH_TIMEOUT_SECONDS=4500` 秒至 `08:45`，逾時/失敗自動降級 Online) 產出完整《盤前實戰戰略書》，再由 Stage 2（免費 `AI_MODEL_BASE` 優先 ➔ `AI_MODEL_MID` Batch/Online 備援）萃取 `portfolio_exposure_directive`、`pick_verdicts` 與 `positions`（含 `anti_early_exit_mode` / `red_flag_warning`）。<br>  • **三道確定性後置護欄 (`normalize_and_guard_pick_verdicts`)**：(1) 依 `overnight_sensitivity.transmission_type` 與 `beta_60d >= 0.85` 分流隔夜閘門（局部科技震盪不誤殺低 Beta 內需/避險股，`VIX >= 30` 全局降檔）；(2) 1 批 `DOWNGRADE_DEEP` 單價夾緊 `limit_down <= price < orig_T1`；(3) Stage 2 漏萃即轉 `UNVERIFIED_MANUAL_CHECK` 鎖出掛單票匣；之後再由 `enforce_cross_pool_exposure_caps()` 依 AI 跨池優先序，將兩池新星裁減至系統燈號總曝險與同產業上限內（歸零轉 `SKIP_FULL_EXPOSURE`），並記錄隔夜契約觸發與 AI 推翻 (`override`) 旗標。<br>  • **State D (`ZERO_TOKEN_WATCH`)**：空手且無有效昨夜新星時維持 **0-Token 總經觀望簡報**。<br>3. **反事實審計與 MY_STOCK 防手滑**：將 `morning_verdict` 回寫 `data/signal_audit.db` 供「訊號級事後 T+10 反事實統計」檢驗；加密發布 `MY_STOCK private/`（顯示 07:30 裁決徽章、總曝險令、`🚀 防賣飛 1/3`、`🚩 變臉預警`，並將 `VETO_WATCH` / `SKIP_FULL_EXPOSURE` / `UNVERIFIED_MANUAL_CHECK` / `STALE_EXPIRED` 移出可掛單票匣）與推播 Discord。 |
| **週一至週五 13:15** | **0050 每週不定期定額智慧尋底評估** | `systemd` (`taishin-dca-0050.timer`) | **SASD v5.1.0 0050 智慧尋底引擎**：<br>1. 檢查本週 (`YYYY-Www`) 是否已買入 `0050`<br>2. **週一至週四**：若出現「跌破 17MA 負乖離 <= -1.5%」、「回踩 45MA 季線」、「RSI(14) <= 40 或 KD_K <= 30」、「近 10 日高點回落 >= 2.5%」任一低點訊號，立即觸發買進訊號<br>3. **週五 13:15**：若週一至週四皆未觸發，強制執行本週保底定投（依 `dip_score` 0~100 動態調整 `0.6x ~ 1.5x` 股數）<br>4. 預設 `TAISHIN_ENABLE_TRADING=false` 僅寫入 `04_DCA_0050_Tracker` 並推播 Discord 買入建議；開啟 `TAISHIN_ENABLE_TRADING=true` 且帶入 `--confirm-live-order` 時才呼叫 `sdk.stock.place_order` 下盤中零股 (`MarketType.IntradayOdd`)。 |
| **週一至週五 19:00** | **第一階段：台股五線均線＋型態 A 反彈清單＋四級流動性護欄＋本地資料湖秒級掃描＋早期潛伏雷達＋非對稱獨立清單＋盤後審計回填** | `systemd` (`finmind-scan.timer`) | **全市場動態掃描、反彈清單初篩、非對稱平行清單與微結構審計回填（SASD v7.6.0）**：<br>1. **本地資料湖快路徑（`quant/market_lake.py`）**：當 `enable_market_lake=true` 時先以免費 TWSE/TPEx 官方 OpenAPI 同步當日全市場 OHLCV/筆數、T86 三大法人、個股資券、PE/PB/殖利率、除權息/減資與注意處置公告；若 `data/market_lake.sqlite3` 累積達 `>= 200` 個完整交易日，直接 ~10 秒完成 2,000+ 檔前複權本地掃描（**0 FinMind 額度**），並嚴格排除 `00xx` ETF；寫入 `prices.csv` 時保留 `0.7x` 量縮容許（供反彈掃描與 VCP 雷達使用），`alignment_signals` 另套 `1.0x` 完整當日量能。<br>2. **四級 `AND` 零股流動性護欄（`tiered_and`）與 2 年資料湖實證校準公式**：統一最低股價 `>= 30 元`，依 `30~100 / 100~300 / 300~1,000 / >=1,000 元（千金股）` 四級強制檢核 20 日量中位數（2,000 / 1,000 / 500 / 200 張）、20 日額中位數（1.2 / 2.0 / 2.5 / 3.0 億）、當日量（1,000 / 500 / 300 / 120 張）與成交筆數中位數（500 / 600 / 400 / 200 筆）；強制 `close >= max(MA17, MA45)`、`MA3 >= 各線`、`MA45 > MA117 > MA189`、對稱 `17/45MA` 斜率收斂與 `MA45 近5日斜率 >= -1.0%`、`bias17 <= +10.0%`、單日跌幅 `>= -3%`、收盤強度 `>= 0.30`、20 日相對大盤 `RS >= -2%` 與未複權異常跳空防呆（`>11%`，攔截減資/分割假訊號）。<br>3. **接續執行型態 A 反彈量化清單（`enable_rebound_in_scan_all=true`）**：於多頭掃描落盤 `prices.csv` 後立即接跑 `scan_rebound_from_prices()`（允許回檔量縮至 `0.7x`、長均線支撐牆僅採 `117MA` / `189MA`、高點回跌 `>= 10%` 且 `>= 3.5 ATR14`，依 `R2` W 底右腳預掛 ➔ `R1` 觸線止穩排序），產出 `daily/{date}_rebound_signals.csv` 與 `rebound_failures.csv`。<br>4. **產出本地 CSV、早期雷達、非對稱平行清單與雙表同步**：除 `prices.csv`、`alignment_signals.csv`、`rebound_signals.csv`、`failures.csv` 與 `market_regime.json` 外，以 0 AI Token 執行三軌「起漲前」潛伏雷達（`quant/early_radar.py`）寫入 `daily/{date}_early_radar_signals.csv`，並於啟用 `enable_asymmetry_track=true` 時以錯誤隔離模式執行非對稱波段平行線（`quant/asymmetry_engine.py` + `quant/asymmetry_ledger.py`），產出獨立 `daily/{date}_asymmetry_watchlist.{csv,json,md}` 並回填隔離之本地紙上帳本 `data/asymmetry_ledger.sqlite3`（僅供自行複盤，不影響現有主線、Sheets 與公開網頁）；主線接續同步 `08_Stock_Taxonomy`、`MA_Signal_Tracker`、初版 `Rebound_Watchlist`、回填 `data/signal_audit.db` / `Signal_Audit_Log`、單次發布戰情總部網頁，再推播多頭與反彈清單卡片至 `ALIGNMENT_SIGNALS_CHANNEL_ID`。 |
| **週一至週五 21:15** | **第二階段：SASD v7.1.0 夜間雙軌純台股四棒多 Agent 投委會（順勢完畢自動接跑反彈）** | `systemd` (`finmind-ai-pick.timer` ➔ `analyze-all`) | 待 TWSE / FinMind 個股與大盤融資於 ~21:00 更新完畢後啟動，依序循序執行（錯誤隔離，順勢失敗仍不阻斷反彈；原有 `analyze-alignment` 與 `analyze-rebound` / `finmind-rebound-ai.service` 仍可單獨手動執行）：<br>• **棒次 1 — 均線順勢突破 AI 嚴選 (`analyze-alignment`)**：讀取 19:00 產出之 `alignment_signals` 清單，執行 **純台股 4-Agent 投委會架構**（[`quant/ai_committee_schemas.py`](/quant/ai_committee_schemas.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)），夜間移除隔夜美股與國際新聞呼叫（防與次日 07:30 雙重扣分），100% 專注台股基本面、籌碼與結構藍圖：<br>  1. **Agent 1 基本面審計師（`AI_MODEL_MID` Batch，ISO 週快取＋四重防過期護欄）**：完成 Step 1~7 審計並統一回填 `stage1_valuation_band_twd` 與 `stage1_catalyst_timeline`。<br>  2. **Agent 2 跨股產業研究總監（`AI_MODEL_HIGH` Batch，原生 `response_schema`）**：知悉台股大盤紅綠燈背景並交棒 `cross_stock_pk_reasoning` 與 `assumptions_for_red_team`（單股候選具 Stage 1 `score >= 70` 快速通道）。<br>  3. **Agent 3 獨立紅軍風控官（`AI_MODEL_MID` Batch 方案 A2，30 分鐘逾時自動降級 Online，`AI_RED_TEAM_MODE=batch|online|off`）**：獨立上下文執行反方壓力測試與「踏空 vs 接刀」節奏診斷。<br>  4. **Agent 4 首席投資長 CIO（`AI_MODEL_HIGH` Batch，原生 `response_schema`）**：匯流前三棒情報、20 日量價籌碼、三大大量支撐定位器與台股大盤紅綠燈（歷史審計統計預設僅供自行複盤，不餵入 AI Prompt，可由 `AI_INJECT_AUDIT_CALIBRATION_MEMO=true` 選用開啟），自主擇優於 **5 種動態劇本**，輸出基準建議權重（佔主動波段池 %）、`target_price_1/2_basis`、`stop_loss_basis` 與 **`overnight_sensitivity`** 交棒契約供次日 07:30 終審，並寫入 `AI_Daily_Picks`、戰情總部與 `STOCK_CHANNEL_ID`。<br>• **棒次 2 — 型態 A 長均線回踩反彈 AI 嚴選 (`analyze-rebound`)**：於順勢 AI 結束後自動無縫接棒，**預設直接沿用 19:00 已產出之 `daily/{date}_rebound_signals.csv`**（不重複重掃、不重發純量化清單；加 `--rescan` 可強制重掃），共用同一套純台股 4-Agent 投委會管線（`rebound` 模式：停損上限 `-8%`、以 `17MA` 為 TP1 上方反壓、產出定價依據與 `overnight_sensitivity` 交棒 07:30），更新 `Rebound_Watchlist` 之 AI／審計欄位、刷新戰情總部並僅推播 AI 嚴選報告至 `STOCK_CHANNEL_ID`。 |
| **每週六 10:00（選用）** | **本地量化資料湖週期維護與 Sheets 唯讀鏡像** | `systemd` (`market-lake-weekly.timer`) | 執行 `lake-sync-daily --with-monthly-rev --with-tdcc` 累積 TDCC 週集保大戶歷史、全市場月營收與近 30 日除權息／減資前複權重算，並透過 `lake-sync-sheets` 唯讀鏡像公用 Google Sheet 12 表與 `Signal_Audit_Log` 至 `data/market_lake.sqlite3`（不含個人帳務）。 |
| **週一至週五 22:45** | **第四階段：台新盤後對帳單同步與嚴選建倉記憶自動歸因鎖定** | `systemd` (`taishin-memory-sync.timer`) | **SASD v6.2.3 0-Token 建倉記憶錨定與盤後事實驗證引擎 (`sync-memory`)**：<br>1. 同步近 7 日對帳單 (`account_statment`)、成交明細 (`filled_history`)、已實現損益與最新庫存至 `01_Account_Statement` 與 `03_Settlement_And_PnL`<br>2. **波段切分、三階藍圖繼承與客觀批次記帳 (`wave_buy_log`)**：由對帳單自動還原未平倉買進波段（同日多筆零股買單自動合併為同一批），回查買進日往前 5 個交易日內之 `21:30 AI_Daily_Picks (TOP_PICK)` ➔ `WATCHLIST` ➔ `22:00 Rebound_Watchlist`，自動建立/更新 `05_Position_Thesis_Memory` 並釘死買進當時的 `initial_tp1` / `initial_tp2` / `initial_sl`、進場論點及 **三階低接藍圖 (`Allocation_Weight_Pct`、`Tier1~3_Entry_Plan`)**（對既有 `OPEN` 記憶卡亦自動無縫回補三階計畫、批次帳本與戰略日記，絕不改動鎖死之初始目標價）<br>3. **0-Token 盤後事實自動寫入滾動戰略日記 (`recent_battle_log`)**：每日盤後自動將當日買賣動作（或「今日無買賣（續抱 N 股）」）、實際收盤價、漲跌幅、均線位階與外資/投信/融資單日變化寫入 `[YYYY-MM-DD 盤後事實]`，與早上 07:30 寫入之 `[YYYY-MM-DD 盤前晨報]` 成對保留近 5 交易日連續記憶<br>4. **靜默無干擾通知**：平時靜默寫表，**僅當日有新綁定建倉記憶、完成 TP1 分批減碼或清倉結案時**推播精簡歸因快訊至 `TAISHIN_ALERT_CHANNEL_ID`。 |

---

### 💬 Discord 互動斜線指令一覽 (Slash Commands)
 
| 指令 | 參數說明 | 功能與產出說明 |
| :--- | :--- | :--- |
| **`/stock_ai`** | `symbol` (單股如 `2357` 或多股比較如 `2357,2330`，最多 6 檔)<br>`online_mode` (選填，預設 `False` 走 Vertex AI Batch API 省 50%，約 15~45 分鐘；`True` 走即時 Online 模式約 1~3 分鐘)<br>`force_refresh` (選填，預設 `False` 沿用當期財報快取；`True` 強制重抓財報並重審) | **【🎯 自選單股／多股完整投資委員會分析（對齊夜間四棒管線）】**<br>• **完整四棒投資委員會**：依序執行「基本面審計師 ➔ 跨股產業研究總監（多股 PK，單股直通）➔ 獨立紅軍風控官 ➔ 首席投資長動態劇本與單價分批掛單」，三層本地優先補齊任意標的日線（資料湖 ➔ 最新 `prices.csv` ➔ FinMind）。<br>• **非同步背景執行避開 Discord 15 分鐘逾時**：立即回覆受理進度卡並以 Bot Token 動態編輯階段進度，完成後於原頻道標記發起人推播精簡 PK 決策快報與直達按鈕。<br>• **戰情總部「自選健診」獨立頁籤**：獨立存於 `finmind_reports/custom_reports/` 與 `data/custom_reports.json`（近 30 日／最多 50 筆），提供多股橫向比較總表、跨股 PK 總評、SVG 價位尺規、內嵌 K 線財報抽屜、`📋 複製盤中複核包` 與搜尋框點擊跳轉；**嚴格隔離**於每日官方榜單、`signal_audit.db` 與個人台新庫存曝險。 |
| **`/ai`** | `prompt` (問題內容) | **【Gemini AI 萬用問答】**<br>呼叫 Google Gemini 模型回答各式投資、程式或日常問題（超過 2,000 字自動分段回覆）。 |
| **`/card`** | 無 | **【系統狀態卡片】** 顯示機器人名稱、API 延遲 (ms) 與伺服器成員數。 |
| **`/ping`** | 無 | **【連線延遲測試】** 回應 `Pong! 🏓` 與毫秒延遲（或在頻道直接輸入文字 `ping`）。 |
| **`/say`** | `message` | **【文字複誦】** 讓機器人代為發送指定訊息。 |
| **`/roll`** | `max_number` (預設 100) | **【隨機擲骰】** 擲出 `1 ~ max_number` 之間的隨機數字。 |
| **`/buttons`** | 無 | **【互動按鈕測試】** 發送包含按讚與警告按鈕之互動元件。 |

---

## 🗄️ Google Sheets 智慧快取資料庫架構 (共 12 張工作表)

系統採用 Google Sheets 作為雲端結構化資料庫（定義於 [`quant/fundamental_config.py`](/quant/fundamental_config.py) 的 `SHEET_SCHEMAS`），自動建立並維護以下 12 張分頁：

| 分頁名稱 | 定位與儲存內容 | 更新時機與快取策略 |
| :--- | :--- | :--- |
| **`00_Watchlist_Master`** | **主控索引與 AI 快取表**：記錄股名、產業、各表最新資料水位 (`last_rev_ym`, `last_fin_qtr`, `max_div_raw_date`, `max_chip_raw_date`)、探測冷卻時間 (`last_probe_at`)、結構化 `ai_summary_json` 與 `war_room_url`。 | 每次 `/stock_ai` 或 21:15 夜間雙軌批次分析時自動維護。 |
| **`01_Monthly_Revenue`** | **月營收動能表**：單月營收、`mom_pct` (月增率)、`yoy_pct` (年增率)。 | 依每月 10 日法定水位增量抓取（自動回頭重抓 1 期以吸收更正公告）。 |
| **`02_Income_Statement`** | **綜合損益表 (單季)**：營收、成本、毛利、營業費用、營業利益、業外收支、稅前/稅後淨利、母公司淨利、EPS。 | 依法定財報截止日（5/15、8/14、11/14、3/31）增量抓取（回補 1 季）。 |
| **`03_Balance_Sheet`** | **資產負債表 (季底)**：現金、金融資產、應收帳款、存貨、不動產廠房設備(PPE)、短長期借款、合約負債、應付帳款、股本、保留盈餘、權益總額（含資產=負債+權益自動驗算）。 | 同季報水位增量同步。 |
| **`04_Cash_Flow`** | **現金流量表 (自動累季轉單季)**：自動將 FinMind Q2/Q3/Q4 累計值拆解為**單季真實流量**（含折舊攤銷、AR/存貨/AP 營運資金變動、營業現金流 OCF、資本支出 CapEx、自由現金流 FCF）。 | 同季報水位增量同步。 |
| **`05_AI_Metrics_Wide`** | **AI 衍生財務比率寬表**：後端 Pandas 精確算妥之毛利率、費用率、營益率、業外佔比、淨利率、TTM EPS、年化 ROE、DIO/DSO/DPO/CCC 週轉天數、OCF/NI 含金量、EBITDA、淨負債比、流動/速動比、利息保障倍數。 | 每次季報更新時由系統後端自動重算寫入（嚴禁 AI 自行心算）。 |
| **`06_Dividend_Policy`** | **歷年股利政策表**：民國年自動轉西元年、現金股利、股票股利、總股利、現金股利總額(億)、年度 EPS、配息率 (`payout_ratio_pct`)、除息日。 | 30 天 TTL 增量更新。 |
| **`07_Chip_Summary`** | **三大法人、融資維持率與 TDCC 集保大戶籌碼表**：外資持股比例、20 日持股變化、外資/投信/自營商及三大法人合計之近 5 日與近 20 日買賣超（張）、融資使用率與維持率、資法人對作象限，以及 TDCC 官方免費 Open Data 之 400/1,000 張大戶持股比與總股東人數。 | 每日 TTL（>= 1 天）增量更新。 |
| **`08_Stock_Taxonomy`** | **Taxonomy 2.0 細分產業與同業知識庫**（v7.2.0）：`stock_id`、`stock_name`、`official_industry`、`sector_group`（互斥六大板塊）、`sub_industry`（細分次產業）、`valuation_regime`（估值定價邏輯：`景氣循環股` / `穩健價值與高息股` / `成長型科技與利基股` / `高本益比/題材研發股`）、`component_nature`、`supply_chain_role`、`core_products`、`theme_tags`、`peers`（經 Python 真實代號防幻覺校驗）、`updated_at`、以及 **v7.2.0 擴充 5 欄**（`canonical_sector_key`、`revenue_mix`、`ic_chain_tags`、`hist_pe_range`、`peer_avg_pe`）。同步本地快取 `finmind_reports/.state/stock_taxonomy.json`。 | TTL 90 天；由 `AI_MODEL_BASE`（免費 flash-lite）結合 **TPEx 官方產業鏈 (`ic.tpex.org.tw`)**、**MoneyDJ 產品營收比重與真實同業 PE** 與 Yahoo 業務簡介產生（既有快取股亦支援低頻靜態回補），入榜訊號股與 `/stock_ai` 查詢時補齊並交接至 Stage 1／紅軍／CIO。 |
| **`MA_Signal_Tracker`** | **19:00 均線與量能強勢股追蹤表**：記錄每日符合五線排列之個股、標註「🆕 是（新進榜）/ 🔄 否（持續符合）」、「連續天數」、「每日執行狀況」、「17MA 近期走勢」、**「成交量(張) / 5日均量(張) / 20日均量(張) / 量能狀態(量比)」**並自動套用條件格式底色（放量點火自動亮橘紅加粗、低量冷門灰字警示）。 | 每日 19:00 `scan-all` 自動同步。 |
| **`AI_Daily_Picks`** | **21:15 順勢 AI 嚴選進場歷史追蹤表**：記錄每日 AI 評選之 `TOP_PICK`、`WATCHLIST`、`AVOID` 清單、推薦當下收盤價、17MA/45MA 支撐價、單股財報分、總決策推薦分、法說展望評級、進場理由、結構化交易計畫與 **9 個確定性紅藍軍審計欄位**（`Audit_Grade`、`Execution_Tactic`、`Ideal_Buy_Or_Ref`、`Chase_Limit_Price`、`Hard_Stop_Loss`、`TP1_Target_Or_POC`、`Deterministic_RR`、`Bear_Case_Warning`、`Invalidation_Triggers`），供盤後建倉記憶鎖定目標價與長期回測勝率。 | 每日 21:15 `analyze-all`（或單獨 `analyze-alignment`）自動寫入。 |
| **`Rebound_Watchlist`** | **19:00 掃描／21:15 接棒 AI 型態 A 長均線回踩反彈清單**：記錄 `pk_key`、`stock_id`、`stock_name`、`industry_category`、`scan_date`、`close_price`、`high_60d`、`drop_amount`、`drop_pct`、`support_ma`、`support_price`、`target_ma17`、`potential_return_pct`、`volume_status`、`market_light`、`ai_summary_json`、`war_room_url`。 | 每日 19:00 `scan-all` 初版同步，21:15 接棒（或單獨 `analyze-rebound`）執行 AI 嚴選後自動回填 AI／審計欄位。 |

> 💡 **事後審計輔助分頁（`Signal_Audit_Log`）**：由 [`quant/signal_audit_service.py`](/quant/signal_audit_service.py) 獨立維護本地 SQLite `data/signal_audit.db`（v6.2.0 支援多策略 `alignment_2130` / `rebound_2200`、三級名單 `TOP_PICK` / `WATCHLIST` / `AVOID`、三階 5 日低接加權成本、TP2 延伸觀察與期間高低價追蹤），並於 19:00 / 21:15 夜間 AI / `audit-signals` 執行時自動將無未來函數事後追蹤紀錄同步至同一試算表之 `Signal_Audit_Log` 分頁（不計入 `SHEET_SCHEMAS` 核心 12 表）。

---

## 🏦 台新證券個人帳務與 AI 建倉記憶專屬 Google Sheets 架構 (獨立 5 張工作表)

個人對帳單、庫存與建倉記憶完全隔離於獨立 Google Sheet（`TAISHIN_GSHEET_SPREADSHEET_ID`，定義於 [`taishin/taishin_config.py`](/taishin/taishin_config.py) 的 `TAISHIN_SHEET_SCHEMAS`），絕不污染公用 12 張財報快取表，且嚴禁以明文上傳至 GitHub Pages 或暴露於公開 Discord 斜線指令；僅允許透過 [`services/my_stock_publisher.py`](/services/my_stock_publisher.py) 以模式 B（`AES-256-GCM` + `PBKDF2 600K` + `Gzip` + `32 KB` 固定區塊填充 + `AAD`）端到端加密發布至 GitHub Pages `/private/`：

| 分頁名稱 | 定位與去重主鍵 (Unique Key) | 更新時機與策略 |
| :--- | :--- | :--- |
| **`01_Account_Statement`** | **全歷史交易對帳單與成交總表**<br>Key: `f"{trade_date}_{order_no}_{stock_no}_{action}_{filled_qty}_{filled_price}"` | `backfill-history` 30 天分塊全量回補（對帳單 `STATEMENT` ＋ 成交明細交叉補遺 `FILLED_HISTORY`）與每日 22:45 `sync-memory` 增量批次寫入（自動保護 ETF 如 `'0050` 前導零）。 |
| **`02_Portfolio_Holdings`** | **目前持股庫存與 07:30 開盤作戰建議表**<br>Key: `f"{stock_no}_{order_type}"` | 每日 07:30 `morning-brief`（或手動 `sync-daily`）整表覆寫最新庫存、買入均價（若 API 未帶則由 `01_Account_Statement` 加權回算）、五線均線與 AI 開盤掛單建議。 |
| **`03_Settlement_And_PnL`** | **交割紀錄與歷史已實現損益表**<br>Key: `f"{record_date}_{record_type}_{stock_no}_{qty}_{net_amount}_{realized_pnl}"` | `backfill-history` 回補歷史已實現損益與交割紀錄，每日 22:45 同步已實現損益與交割明細。 |
| **`04_DCA_0050_Tracker`** | **0050 每週不定期定額智慧尋底表**<br>Key: `eval_date` | 週一至週五 13:15 `eval-dca-0050` 評估寫入（記錄 `dip_score`、觸發原因、`DRY_RUN` / `LIVE_ORDER` 與建議股數）。 |
| **`05_Position_Thesis_Memory`** | **嚴選持股建倉記憶、動態 1~3 批進度與滾動戰略日記表**（SASD v7.0.2）<br>Key: `position_id = f"{opened_date}_{stock_no}"` | 每日 22:45 `sync-memory` 自動回查近 5 交易日嚴選榜單（並以本地 JSON 補齊 v7.0 結構化批次與辯證紀要）建立/維護波段記憶卡，鎖定買進當下 `initial_tp1`、`initial_tp2`、`initial_sl`、`entry_thesis`、`invalidation_rule`、**9 個確定性紅藍軍審計欄位**、**連續記憶 6 欄位**（`Allocation_Weight_Pct`、`Tier1~3_Entry_Plan`、`wave_buy_log`、`recent_battle_log`）以及 **v7.0.2 動態劇本 3 欄位**（`Execution_Playbook`、`Entry_Tranches_Json`、`Committee_Debate_Summary`），並由每日 07:30 `morning-brief` 更新單向棘輪 `trailing_stop`、`last_ai_summary` 與當日 `[YYYY-MM-DD 盤前晨報]`（`OPEN` ➔ `TP1_PARTIAL_TAKEN` ➔ `CLOSED`）。 |

---

## 📁 專案目錄結構

```text
Discord_Service/
├── bot_server.py                # [常駐主入口] 綁定伺服器 (Guild) 之 Discord 機器人入口（含 Slash 指令）
├── finmind_stock_scanner.py     # [量化主入口] 19:00 五線順勢＋型態A反彈掃描、21:15 夜間雙軌AI整合 (`analyze-all`)、大盤紅綠燈與 CLI 入口
├── taishin_portfolio_service.py # [帳務主入口] 07:30 開盤作戰晨報 (Vertex Batch)、13:15 0050 定投、22:45 建倉記憶歸因同步、歷史回補與 CLI 入口
├── .agent/skills/               # [Antigravity 本地專屬技能]
│   ├── portfolio-advisor/       # 個人台新庫存與嚴選建倉記憶顧問 Skill (透過 dump-context 唯讀調閱個人持股與國際盤)
│   └── gcp-vm-ops/              # GCP VM 遠端維運與檔案傳輸 Skill (plink/pscp 一鍵部署、服務重啟、日誌查詢、SQLite 熱備份與報表下載)
├── services/                    # [Discord 指令與共用外部服務層]
│   ├── __init__.py
│   ├── ai_service.py            # 雙軌 AI 服務：免費版 Google AI Studio 與付費版 Vertex AI 呼叫封裝與 /ai 指令
│   ├── news_intel_service.py    # 共用情報服務：僅保留晨間鉅亨網美股/外匯總經新聞＋行事曆精準過濾（v7.2.0 移除日常個股新聞搜尋）；改為漏斗末端 14 天法說會摘要快取（7天無紀錄負向快取）支援 Stage 1 與獨立紅軍風控
│   ├── github_uploader.py       # 透過 GitHub Contents API 與 Git Trees API 發布個股戰情室、公開戰情總部與私人加密戰情中心（雙向路徑隔離）
│   ├── my_stock_publisher.py    # MY_STOCK 私人戰情中心打包與模式 B 端到端加密發布器（Gzip+32KB填充+AES-256-GCM+AAD、知行合一紀律檢核、14日清理）
│   ├── portal_publisher.py      # 量化戰情總部打包器（近 30 交易日 JSON、manifest/audit_summary/robots.txt 重建、檔案鎖與 30 日過期清理）
│   ├── stock_ai_command.py      # /stock_ai 指令註冊（單股診斷、專題問答、多股比較與戰情室互動按鈕）
│   └── bot.py                   # /stock 技術面 K 線指令註冊與獨立啟動入口
├── web/                         # [量化戰情總部與 MY_STOCK 私人戰情中心靜態前端]
│   ├── index.html               # 公開純唯讀淺色戰情總部（分頁：個股／自選健診／盤勢／績效／方法；「自選健診」提供近 30 日 `/stock_ai` 多股橫向比較總表、跨股 PK 總評、價位尺規與搜尋跳轉；個股清單依嚴選／觀察／避開分組並附詳情、價位尺規、T+0/T+1 雙模式與「📋 複製盤中複核包」；盤勢含均線價格階梯與轉燈條件；`?date=…#stock=代號` 與 `?tab=custom&run=…` 深連結；深色模式跟隨系統，弱網路或離線時先顯示上次資料；常駐模擬追蹤聲明、「目前追蹤中」跨日彙總、訊號編號與統計口徑／名詞說明）
│   └── private/                 # MY_STOCK 私人加密戰情指揮中心（零個資唯讀殼檔 + PWA）
│       ├── index.html           # 模式 B IndexedDB 非可匯出金鑰解鎖；首屏為警示與「今日要動作」（持股＋可進場新星），總經為頂部標籤、跳空試算收在持股總表、盤勢與 0050／績效與風控為獨立畫面；動態 1~3 批子彈、新星單價掛單票匣與復盤帳本
│       └── manifest.webmanifest # PWA 主畫面安裝設定（零個資）
├── quant/                       # [台股量化分析、財報快取與 AI 選股核心引擎]
│   ├── __init__.py
│   ├── ai_committee_schemas.py  # [v7.2.0] 4-Agent 自回歸 Pydantic Schema、Tick 對齊、chase_limit_price R/R 自動夾緊、規劃/執行分離、匿名曝險與客觀風控護欄
│   ├── fundamental_config.py    # 12 張 Google Sheets Schema、會計科目錨點與 4-Agent 法人級 Prompt 模板
│   ├── fundamental_cache.py     # Google Sheets 增量同步、MOPS OpenAPI 2 小時營收疊加、事件驅動快取繞過、累季轉單季與衍生指標計算
│   ├── fundamental_analyzer.py  # 單股 Step 1~7 財報診斷、金融股共用規則、>30% 負債跳升警示、Stage 1 均線複製與 SL 防重疊驗證、戰情室發布
│   ├── alignment_ai_picker.py   # 21:15 雙軌預篩、14 天法說快取注入、4-Agent 投委會管線與組合層確定性總控（紅15%/黃30%/綠50% 標準產業上限）
│   ├── market_lake.py           # [v7.2.0] 本地 SQLite 全市場資料湖（TWSE/TPEx/TDCC、減資前複權、上市/上櫃市場寬度 get_market_breadth_snapshot、Point-in-Time 與私人隔離鏡像）
│   ├── early_radar.py           # [v6.5.0] 三軌「起漲前」早期潛伏雷達（A 營收籌碼 / B VCP 壓縮 / C Stage1→2 底部翻揚，Shadow 模式）
│   ├── asymmetry_engine.py      # [v7.6.0] 非對稱／高凸性獨立策略線核心引擎（雙模式進場、-2.5%~-6% 凍結硬停損、兩階右側加碼閉式公式、5 態無上限棘輪狀態機與共用均線燈號純函式）
│   ├── asymmetry_ledger.py      # [v7.6.0] 非對稱獨立紙上複盤帳本（data/asymmetry_ledger.sqlite3 雙表、冪等補填、除權息 EX_DIV_ADJUST 換算與每日獨立清單產出）
│   ├── asymmetry_backtest.py    # [v7.6.0] 非對稱策略無未來函數回測實驗室（全訊號 R 分佈、兩階加碼 vs 單筆消融、三色燈分層與 100% 曝險模擬資金池）
│   ├── backtest_lab.py          # [v6.5.0] 無未來函數量化回測（T+5/10/20/40）、飆股指紋逆向工程 (Cohen's d) 與 AI／行為審計實驗室
│   ├── signal_audit_service.py  # 無未來函數事後審計閉環（SQLite signal_audit.db、T+1~T+10 悲觀路徑回填、Signal_Audit_Log 同步與週報）
│   ├── taxonomy_service.py      # TWSE/TPEx 盤後快照（含 OHLCV/筆數）、分級 AND 流動性預篩、下市偵測、08_Stock_Taxonomy 與族群廣度
│   └── chart_generator.py       # FinMind 日 K + Yahoo 成交量 + MA/KD/MACD Plotly 互動圖表生成器
├── taishin/                     # [台新證券 Nova API 與總經觀測內部模組]
│   ├── __init__.py
│   ├── taishin_config.py        # 個人帳務 Google Sheet Schema (5張表)、風格 B 棘輪參數與 07:30 開盤作戰 Prompt 模板
│   ├── taishin_client.py        # TaishinSDK 登入、PyO3 物件正規化、動態日期簽章探測、30天分塊與 0050 下單安全閘門
│   └── macro_context.py         # 隔夜美股總經觀測器 ＋ 加權/櫃買(OTC)/外資台指期雙核心策略路由器 (RegimeRouter)
├── docs/                        # [開發參考文件]
│   └── llms.txt                 # 台新/富果 Nova API 參考文件索引
├── scripts/                     # [開發與診斷輔助腳本]
│   └── test_log.py              # 本地 Google AI Studio / Vertex AI 連線測試腳本
├── certs/                       # [憑證與金鑰目錄] 存放台新 .pfx 憑證與 Google sheetbot.json (列入 .gitignore 嚴禁版控)
├── finmind_scanner.json         # [掃描設定檔] 掃描市場/產業、排除清單、API 速率限制、19:00 / 21:30 / 22:00 排程開關設定
├── deploy/                      # [systemd 部署] Linux 常駐與定時排程設定檔
│   ├── taishin-morning-brief.service # 07:30 台新盤前交割預警、隔夜美股與嚴選持股開盤作戰晨報服務 (Vertex Batch)
│   ├── taishin-morning-brief.timer   # 週一至週五 07:30 定時器
│   ├── taishin-dca-0050.service      # 13:15 0050 智慧尋底定投評估服務
│   ├── taishin-dca-0050.timer        # 週一至週五 13:15 定時器
│   ├── finmind-scan.service          # 19:00 均線與型態 A 反彈量化掃描服務
│   ├── finmind-scan.timer            # 週一至週五 19:00 定時器
│   ├── finmind-ai-pick.service       # 21:15 夜間雙軌 AI 投委會服務（analyze-all：順勢完畢接跑反彈）
│   ├── finmind-ai-pick.timer         # 週一至週五 21:15 定時器
│   ├── finmind-rebound-ai.service    # 保留供手動單獨執行之型態 A 反彈掃描與 AI 診斷服務
│   ├── taishin-memory-sync.service   # 22:45 台新盤後對帳單同步與嚴選建倉記憶自動歸因服務
│   ├── taishin-memory-sync.timer     # 週一至週五 22:45 定時器
│   ├── market-lake-weekly.service    # [v6.5.0 選用] 週六 10:00 本地資料湖 TDCC/月營收/Sheets 唯讀鏡像維護
│   └── market-lake-weekly.timer      # [v6.5.0 選用] 每週六 10:00 定時器
├── tests/                       # [單元測試] 涵蓋 AI、均線與反彈掃描、大盤紅綠燈、財報快取、AI 選股與台新模組之自動化測試
├── pyproject.toml               # [套件定義] uv 專案依賴設定檔
├── uv.lock                      # [套件鎖定] uv 環境版本鎖定檔
├── CHANGELOG.md                 # [變更日誌] 記錄每次功能迭代與架構演進歷史
└── AGENTS.md                    # [AI 開發守則] 記錄本地 uv 環境路徑與文件自動同步規範
```

---

## ⚙️ 環境變數設定 (`.env`)

```ini
# 1. Discord Bot 與頻道設定
BOT_TOKEN=你的_Discord_Bot_Token
DISCORD_TOKEN=你的_Discord_Bot_Token
GUILD_ID=你的_Discord_伺服器_ID
STOCK_CHANNEL_ID=每日21:15_夜間雙軌AI嚴選股票推播頻道ID
ALIGNMENT_SIGNALS_CHANNEL_ID=每日19:00均線訊號與型態A反彈清單推播頻道ID

# 2. 雙軌 AI 設定（Google AI Studio 免費版 ＋ GCP Vertex AI 付費版）
GEMINI_API_KEY=你的_Gemini_API_Key

# 2-1. AI 模型分級設定（全系統統一 3 級：Base / 中級 / 高級）
# - AI_MODEL_BASE：基礎輕量（/ai 萬用問答、Stage 0 產業分類 TAXONOMY、共用新聞整理、07:30 晨報 Stage 2 優先）
# - AI_MODEL_MID ：中級主力（/stock_ai 單股診斷/追問/比較、Agent 1 單股財報、Agent 3 獨立紅軍質疑 A2、22:45 持股健診備援）
# - AI_MODEL_HIGH：高級旗艦（Agent 2 跨股研究總監、Agent 4 CIO 動態劇本決策、07:30 開盤作戰晨報 Stage 1）
AI_MODEL_BASE=gemini-flash-lite-latest
AI_MODEL_MID=gemini-helium
AI_MODEL_HIGH=gemini-4-neon
# 並且每次 AI 呼叫會把完整 Prompt/回覆與 thought_tokens/total_tokens 寫入 finmind_reports/logs/YYYY-MM-DD_ai_calls.log

# 2-2. GCP Vertex AI（付費版）
# - VERTEX_LOCATION：AI 模型端點一律使用 global（避免 gemini-4-neon / gemini-helium 等新世代模型於區域端點報 404 NOT_FOUND）
# - BQ_LOCATION / GOOGLE_CLOUD_LOCATION：BigQuery 永久表與 Batch 暫存表放置區域（預設 us-central1）
GOOGLE_CLOUD_PROJECT_ID=你的_GCP_Project_ID
GOOGLE_CLOUD_LOCATION=us-central1
VERTEX_LOCATION=global
BQ_LOCATION=us-central1
VERTEX_API_KEY=你的_Vertex_API_Key

# Vertex AI Batch、BigQuery 與 SASD v7.0 投委會設定（07:30 晨報、21:30 / 22:00 投委會離線批次，享 50% 折扣）
VERTEX_BATCH_ENABLED=true
# Vertex AI 思考等級（Online 與 Batch 共用；Gemini Helium / Gemini 4 支援 LOW/MEDIUM/HIGH，設 auto 可恢復模型預設動態思考）
VERTEX_MID_THINKING_LEVEL=LOW
VERTEX_HIGH_THINKING_LEVEL=MEDIUM
# SASD v7.0 投委會與獨立紅軍開關（AI_RED_TEAM_MODE: batch=方案A2省50% | online | off；AI_RED_TEAM_THINKING_LEVEL 控制獨立紅軍思考等級，預設 MEDIUM）
AI_RED_TEAM_MODE=batch
AI_RED_TEAM_THINKING_LEVEL=MEDIUM
AI_RED_TEAM_BATCH_TIMEOUT_SECONDS=1800
AI_SINGLE_CANDIDATE_FASTPATH=true
# 歷史審計統計僅供自行複盤，預設不餵入 AI Prompt（設 true 才注入近 30 日校準備忘錄）
AI_INJECT_AUDIT_CALIBRATION_MEMO=false
# AI_AGENT2_THINKING_LEVEL=LOW
BQ_STAGING_DATASET=vertex_batch_staging
BQ_PERM_DATASET=discord_service
BQ_PERM_TABLE=ai_prompt_logs
BQ_LOG_ENABLED=true
VERTEX_BATCH_POLL_SECONDS=60                      # Vertex Batch 狀態輪詢秒數（預設 60s）
VERTEX_BATCH_TIMEOUT_SECONDS=7200                 # Vertex Batch 單次輪詢超時秒數（預設 7200s = 2 小時）
MORNING_BRIEF_USE_VERTEX_BATCH=true               # 07:30 晨報 Stage 1 是否優先走 Vertex Batch（true=Batch 50% 折扣；設 false 改走 Online 直出）
MORNING_BRIEF_VERTEX_BATCH_TIMEOUT_SECONDS=4500   # 07:30 晨報專用 Vertex Batch 輪詢上限（預設 4500s = 75 分鐘至 08:45；逾時自動降級 Online 確保 09:00 前送達）

# 3. FinMind 台股數據 API 設定
FINMIND_API_TOKEN=你的_FinMind_API_Token

# 4. GitHub Pages 圖表自動發布設定
GITHUB_TOKEN=你的_GitHub_PAT
GITHUB_REPO=你的帳號/你的儲存庫名稱
GITHUB_BRANCH=gh-pages

# 5. Google Sheets 財報快取資料庫設定
GOOGLE_APPLICATION_CREDENTIALS=certs/sheetbot.json
GSHEET_SPREADSHEET_ID=你的_Google_Sheet_ID
FINMIND_PROBE_COOLDOWN_HOURS=6
AI_WINDOW_QUARTERS=8
AI_WINDOW_MONTHS=12
CHART_WINDOW_QUARTERS=16
CHART_WINDOW_MONTHS=36

# 6. 台新證券 Nova API 與個人帳務中心設定 (SASD v5.2.0)
TAISHIN_PERSON_ID=你的身分證字號
TAISHIN_PASSWORD=你的台新登入密碼
TAISHIN_CERT_PASSWORD=你的憑證密碼
TAISHIN_CERT_PATH=certs/taishin_cert.pfx
TAISHIN_ACCOUNT_NO=

# 個人對帳單與庫存專屬 Google Sheet ID (與公用財報 GSHEET_SPREADSHEET_ID 徹底分離)
TAISHIN_GSHEET_SPREADSHEET_ID=你的個人帳務專用_Google_Sheet_ID

# 帳務與持股健診推播頻道 ID (若未填則 fallback 至 STOCK_CHANNEL_ID)
TAISHIN_ALERT_CHANNEL_ID=

# 交易安全開關與 0050 每週不定期定額設定 (預設 false 僅推播訊號不真下單)
TAISHIN_ENABLE_TRADING=false
DCA_0050_WEEKLY_BUDGET_TWD=10000
# 選填：若台新非分戶帳導致 API 無法查交割餘額 (OA0022)，可手動填入目前手頭可用現金（新台幣）供 07:30 晨報 AI 評估資金水位
TAISHIN_AVAILABLE_CASH_TWD=

# 7. MY_STOCK 私人加密戰情指揮中心設定 (SASD v6.3.0，模式 B 端到端加密)
MY_STOCK_PUBLISH_ENABLED=true
MY_STOCK_ENC_PASSPHRASE=請透過 gen-my-stock-secret 產生至少16字元隨機高強度密碼
MY_STOCK_KDF_SALT=請透過 gen-my-stock-secret 產生32字元隨機Hex
MY_STOCK_RETENTION_TRADING_DAYS=14
```

---

## 🚀 常用執行與測試指令

### 1. 本機 Windows PowerShell 開發與測試

```powershell
# 設定此專案的 uv 虛擬環境與 UTF-8 輸出編碼
$env:UV_PROJECT_ENVIRONMENT = "${env:USERPROFILE}\.venvs\Discord_Service"
$env:PYTHONIOENCODING = "utf-8"

# 執行完整單元測試
uv run python -m unittest discover -s tests

# 手動執行 19:00 全產業均線掃描（含型態 A 反彈清單初篩、Rebound_Watchlist 同步與清單推播）
uv run python finmind_stock_scanner.py scan-all --config finmind_scanner.json

# 秒級重算（調參／回測用，不呼叫 FinMind）：讀當日 prices.csv 重新套用均線與量能規則
# 初始化全市場 stock_universe_registry.json（近 30 日日線、20 日均量、下市標記；支援斷點續傳，建議每季執行一次）
uv run python finmind_stock_scanner.py init-universe

uv run python finmind_stock_scanner.py recalc-signals --date YYYY-MM-DD --dry-run   # 只預覽名單
uv run python finmind_stock_scanner.py recalc-signals --date YYYY-MM-DD --no-discord # 覆寫 alignment_signals 與 MA_Signal_Tracker，不重發快報
uv run python finmind_stock_scanner.py recalc-signals --date YYYY-MM-DD              # 完整覆寫 alignment_signals／Sheets／Discord

# 手動執行 21:15 夜間雙軌 AI 整合排程（順勢完畢後自動接跑反彈，兩者錯誤隔離）
uv run python finmind_stock_scanner.py analyze-all --date YYYY-MM-DD --dry-run
uv run python finmind_stock_scanner.py analyze-all --date YYYY-MM-DD
uv run python finmind_stock_scanner.py analyze-all --date YYYY-MM-DD --skip-alignment   # 僅單跑反彈 AI
uv run python finmind_stock_scanner.py analyze-all --date YYYY-MM-DD --skip-rebound     # 僅單跑順勢 AI

# 手動單獨預覽／執行順勢突破 AI 財報選股（保留獨立執行能力）
uv run python finmind_stock_scanner.py analyze-alignment --date YYYY-MM-DD --dry-run

# 0-Token 全真預覽 Agent 4 CIO Prompt（完整重跑所有免費/快取資料流與匿名曝險並匯出 .md，不呼叫任何 AI、不寫 Sheets、不發 Discord）
uv run python finmind_stock_scanner.py analyze-alignment --date YYYY-MM-DD --dump-prompt-only --stocks 3293,2207
uv run python finmind_stock_scanner.py analyze-rebound --date YYYY-MM-DD --dump-prompt-only --stocks 3293,2207

# 手動單獨執行順勢突破 AI 財報選股並推播至 Discord 與 Google Sheets
uv run python finmind_stock_scanner.py analyze-alignment --date YYYY-MM-DD

# v5.3.0：強制開啟 / 關閉 Vertex AI Batch（未指定時讀 finmind_scanner.json 的 ai_picker_use_vertex_batch 與 .env VERTEX_BATCH_ENABLED）
uv run python finmind_stock_scanner.py analyze-alignment --date YYYY-MM-DD --batch
uv run python finmind_stock_scanner.py analyze-alignment --date YYYY-MM-DD --no-batch
uv run python finmind_stock_scanner.py analyze-rebound --date YYYY-MM-DD --run-ai --batch

# ※ 單股診斷呼叫節流：ai_picker_call_interval_seconds 已調整為 13.0 秒（避免免費額度 429）

# 手動單獨預覽／執行型態 A 反彈流程（預設沿用 19:00 已產出之 rebound_signals.csv 並略過重複清單推播；加 --rescan 強制重算，加 --post-scan-list 強制重發清單）
uv run python finmind_stock_scanner.py analyze-rebound --date YYYY-MM-DD --dry-run
uv run python finmind_stock_scanner.py analyze-rebound --date YYYY-MM-DD --rescan --dry-run

# 手動單獨執行型態 A 反彈流程（沿用 CSV 並啟動 AI 嚴選；或加 --rescan --post-scan-list 完整重跑）
uv run python finmind_stock_scanner.py analyze-rebound --date YYYY-MM-DD
uv run python finmind_stock_scanner.py analyze-rebound --date YYYY-MM-DD --run-ai --rescan --post-scan-list

# v5.7.0：無未來函數事後審計回填（T+1~T+10 悲觀路徑結算、同步 Signal_Audit_Log、產出 Weekly Quantitative Audit Summary）
uv run python finmind_stock_scanner.py audit-signals --date YYYY-MM-DD --dry-run
uv run python finmind_stock_scanner.py audit-signals --date YYYY-MM-DD --weekly-summary
uv run python finmind_stock_scanner.py audit-signals --date YYYY-MM-DD --weekly-summary --post-to-discord

# v6.2.0：量化戰情總部資料打包與 GitHub Pages 單次發布（自動清理超過 30 交易日之每日 JSON，charts/ HTML 永久保留）
uv run python finmind_stock_scanner.py publish-portal --dry-run
uv run python finmind_stock_scanner.py publish-portal --date YYYY-MM-DD

# --- v6.5.0：本地全市場量化資料湖、三軌「起漲前」早期雷達與回測實驗室 ---
# 檢視資料湖水位與秒級掃描就緒狀態（data/ 已列入 .gitignore 嚴禁進版控）
uv run python finmind_stock_scanner.py lake-status

# 單日免費同步全市場（TWSE/TPEx OHLCV+筆數、T86法人、個股資券、PE/PB/殖利率、除權息/減資、注意處置；0 FinMind 額度）
uv run python finmind_stock_scanner.py lake-sync-daily --with-monthly-rev --with-tdcc

# 一次性斷點續傳回補 2 年歷史全市場數據（約 25~45 分鐘，隨時 Ctrl+C 下次續跑）
uv run python finmind_stock_scanner.py lake-backfill --years 2

# 唯讀鏡像公用 Google Sheet 12 表 + Signal_Audit_Log（加 --include-private 另存獨立隔離之 data/private_trades_local.sqlite3）
uv run python finmind_stock_scanner.py lake-sync-sheets
uv run python finmind_stock_scanner.py lake-sync-sheets --include-private

# 三軌「起漲前」早期潛伏雷達（A 營收籌碼 / B VCP 壓縮 / C 底部翻揚，0 AI Token）
uv run python finmind_stock_scanner.py early-radar --date YYYY-MM-DD --dry-run

# 無未來函數量化回測與研究報告（輸出至 finmind_reports/research/*.md）
uv run python finmind_stock_scanner.py backtest-lab audit-ai
uv run python finmind_stock_scanner.py backtest-lab audit-ai --include-private
uv run python finmind_stock_scanner.py backtest-lab mine-winners
uv run python finmind_stock_scanner.py backtest-lab compare-strategies

# --- v7.6.0：非對稱／高凸性獨立策略線（0 Token，完全隔離於既有主線與 AI 投委會） ---
# 產出單日非對稱波段潛伏獨立清單並回填本地紙上複盤帳本（--dry-run 零副作用預覽）
uv run python finmind_stock_scanner.py asymmetry-scan --date YYYY-MM-DD --dry-run
uv run python finmind_stock_scanner.py asymmetry-scan --date YYYY-MM-DD

# 補填本地紙上複盤帳本並產出個人達標複盤總表（finmind_reports/asymmetry/ledger_review.md）
uv run python finmind_stock_scanner.py asymmetry-review --date YYYY-MM-DD --dry-run
uv run python finmind_stock_scanner.py asymmetry-review --date YYYY-MM-DD

# 無未來函數非對稱策略離線回測（輸出全訊號 R 分佈、加碼消融、三色燈分層與模擬資金池淨值至 finmind_reports/research/）
uv run python finmind_stock_scanner.py asymmetry-backtest
uv run python finmind_stock_scanner.py asymmetry-backtest --from-date YYYY-MM-DD --to-date YYYY-MM-DD

# --- 台新證券 Nova API 個人帳務、建倉記憶與開盤作戰指令 (SASD v5.2.0) ---
# 1. 探測已安裝之 taishin_sdk 所有方法簽章；加 --live 則實際登入印出各 API 原始回傳欄位結構
uv run python taishin_portfolio_service.py inspect-sdk
uv run python taishin_portfolio_service.py inspect-sdk --live

# 2. 首次開通台新 API 認證 (執行 login + register_api_auth，收到開通通知 15 日內執行一次)
uv run python taishin_portfolio_service.py auth-init

# 3. 【全歷史對帳單大回補】分段撈取歷史所有對帳單、歷史成交與已實現損益並寫入個人 Google Sheet
uv run python taishin_portfolio_service.py backfill-history --from-date 2020-01-01 --dry-run
uv run python taishin_portfolio_service.py backfill-history --from-date 2020-01-01

# 4. 【週一至週五 22:45 排程主任務】同步盤後對帳單與庫存 + 自動回查近 5 交易日嚴選榜單建立/更新 05_Position_Thesis_Memory
uv run python taishin_portfolio_service.py sync-memory --dry-run
uv run python taishin_portfolio_service.py sync-memory
uv run python taishin_portfolio_service.py sync-memory --no-discord  # 僅寫入 Sheet，不發送新綁定/減碼/平倉快訊

# 5. 【週一至週五 07:30 排程主任務】隔夜美股國際盤 + AI_MODEL_HIGH 嚴選記憶持股開盤作戰晨報（預設走 Vertex AI Batch，異常自動降級 Online）
uv run python taishin_portfolio_service.py morning-brief --dry-run
uv run python taishin_portfolio_service.py morning-brief --dump-prompt-only  # 0-Token 匯出完整 Stage 1 Prompt (.md)，不呼叫 AI、不寫 Sheet/Discord
uv run python taishin_portfolio_service.py morning-brief
uv run python taishin_portfolio_service.py morning-brief --batch      # 強制走 Vertex AI Batch
uv run python taishin_portfolio_service.py morning-brief --no-batch   # 強制改走即時 Vertex AI Online API
uv run python taishin_portfolio_service.py morning-brief --no-ai      # 純 Python 快報（不呼叫 AI）
uv run python taishin_portfolio_service.py morning-brief --no-discord # 僅寫入 Sheet，不推播 Discord

# 6. 【本地 Antigravity portfolio-advisor Skill 專用】唯讀匯出完整持股均價、建倉記憶卡、均線財報與國際盤 JSON
uv run python taishin_portfolio_service.py dump-context
uv run python taishin_portfolio_service.py dump-context --refresh-live # 即時登入台新 API 刷新最新庫存

# 7. 【週一至週五 13:15 排程任務】0050 每週不定期定額低點評估（啟用 MY_STOCK 時同步刷新加密頁）
uv run python taishin_portfolio_service.py eval-dca-0050 --dry-run
uv run python taishin_portfolio_service.py eval-dca-0050

# 8. 【SASD v6.3.0 MY_STOCK 私人加密戰情指揮中心】安全產生金鑰、乾跑預覽、手動發布與緊急全裝置金鑰輪換
uv run python taishin_portfolio_service.py gen-my-stock-secret
uv run python taishin_portfolio_service.py publish-my-stock --dry-run
uv run python taishin_portfolio_service.py publish-my-stock
uv run python taishin_portfolio_service.py publish-my-stock --rotate-all  # 更換 .env 密碼與 Salt 後全量重加密撤銷舊裝置

# （向下相容手動單次健診指令）
uv run python taishin_portfolio_service.py sync-daily --dry-run

# --- 共用新聞情報服務 MVP CLI（國際盤 + 個股即時/FactSet/180日法說展望，走免費版 Gemini AI） ---
uv run python -m services.news_intel_service --macro --stocks "2006:東和鋼鐵,3034:聯詠,3293:鈊象,6526:達發" --force-refresh
uv run python -m services.news_intel_service --macro --stocks "2006:東和鋼鐵,6526:達發" --no-ai --force-refresh  # 純爬蟲清洗測試
```

> ⚠️ **部署與套件同步重要提醒 (`uv sync --inexact`)**：`taishin_sdk` 係直接透過 `pip` 安裝於 Python 虛擬環境中，在更新環境或執行 `uv sync` 時，請務必加上 `--inexact`（即 `uv sync --inexact`），避免 `uv` 自動移除手動安裝之 `taishin_sdk`。

### 2. GCP Linux VM 部署與 `systemd` 排程管理

```bash
# 0. 停用並移除已退役之舊版排程（11:00 taishin-statement 與獨立 22:00 finmind-rebound-ai.timer 已整合進 21:15 analyze-all）
sudo systemctl disable --now taishin-statement.timer || true
sudo rm -f /etc/systemd/system/taishin-statement.service /etc/systemd/system/taishin-statement.timer
sudo systemctl disable --now finmind-rebound-ai.timer || true
sudo rm -f /etc/systemd/system/finmind-rebound-ai.timer

# 1. 部署 07:30 開盤作戰晨報、13:15 0050 智慧定投、19:00 均線與反彈掃描、21:15 夜間雙軌 AI 整合與 22:45 建倉記憶歸因排程
#    （finmind-rebound-ai.service 保留供手動單獨執行型態 A 反彈流程）
sudo cp ~/Discord_Service/deploy/taishin-morning-brief.service /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/taishin-morning-brief.timer /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/taishin-dca-0050.service /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/taishin-dca-0050.timer /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/finmind-scan.service /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/finmind-scan.timer /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/finmind-ai-pick.service /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/finmind-ai-pick.timer /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/finmind-rebound-ai.service /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/taishin-memory-sync.service /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/taishin-memory-sync.timer /etc/systemd/system/

sudo systemctl daemon-reload
sudo systemctl enable --now taishin-morning-brief.timer
sudo systemctl enable --now taishin-dca-0050.timer
sudo systemctl enable --now finmind-scan.timer
sudo systemctl enable --now finmind-ai-pick.timer
sudo systemctl enable --now taishin-memory-sync.timer

# 2. 檢查所有排程下次觸發時間
systemctl list-timers --all | grep -E "finmind|taishin"

# 3. 查看排程執行日誌
journalctl -u taishin-morning-brief.service -n 50 -f
journalctl -u taishin-memory-sync.service -n 50 -f
journalctl -u taishin-dca-0050.service -n 50 -f
journalctl -u finmind-scan.service -n 50 -f
journalctl -u finmind-ai-pick.service -n 50 -f
journalctl -u finmind-rebound-ai.service -n 50 -f
```

### 手動測試觸發一次掃描或帳務任務
```bash
sudo systemctl start taishin-morning-brief.service
sudo systemctl start taishin-memory-sync.service
sudo systemctl start taishin-dca-0050.service
sudo systemctl start finmind-scan.service
sudo systemctl start finmind-ai-pick.service
sudo systemctl start finmind-rebound-ai.service
```

### 3. 常用 Discord Bot 常駐服務管理指令

若已將 `bot_server.py` 配置為系統常駐服務（如 `discordbot.service`），可使用以下指令維護：

```bash
# 查看機器人運行狀態
sudo systemctl status discordbot.service

# 修改程式碼或 .env 後重啟機器人
sudo systemctl restart discordbot.service

# 查看即時執行日誌
journalctl -u discordbot.service -f
```
# 一鍵更新改版部署（使用 --inexact 保留手動 pip 安裝之 taishin_sdk）
```bash
cd ~/Discord_Service && git pull && uv sync --inexact && sudo systemctl restart discordbot
```
# 停止機器人服務
```bash
sudo systemctl stop discordbot
```

### 4. 與 GCP VM 檔案傳輸 (PSCP)

#### 4.1 從 GCP VM 下載檔案至本地 Windows (Download)

```powershell
# 下載單一檔案
pscp -i "G:\我的雲端硬碟\Google cloud platform\Hung-PC.ppk" nick_chung0725@8.229.251.176:/home/nick_chung0725/Discord_Service/finmind_reports/logs/2026-10-30_ai_calls.log "C:\Users\Hung-PC\Downloads"

# 下載整個資料夾（加 -r）
pscp -i "G:\我的雲端硬碟\Google cloud platform\Hung-PC.ppk" -r nick_chung0725@8.229.251.176:/home/nick_chung0725/Discord_Service/certs "C:\Users\Hung-PC\Downloads\certs"
```

#### 4.2 從本地 Windows 上傳檔案至 GCP VM (Upload)

將「本地路徑」放在前面、「遠端目的地路徑」放在後面即可：

```powershell
# 上傳單一檔案至 VM 的專案目錄
pscp -i "G:\我的雲端硬碟\Google cloud platform\Hung-PC.ppk" "C:\path\to\local_file.ext" nick_chung0725@8.229.251.176:/home/nick_chung0725/Discord_Service/

# 上傳整個資料夾（加 -r，例如上傳憑證或資料庫）
pscp -i "G:\我的雲端硬碟\Google cloud platform\Hung-PC.ppk" -r "C:\path\to\certs" nick_chung0725@8.229.251.176:/home/nick_chung0725/Discord_Service/certs
```


---

## ☁️ Vertex AI Batch 離線批次與 BigQuery 日誌（SASD v7.0.1）

* 每日 **07:30 `morning-brief` Stage 1**、**21:15 `analyze-all`（先 `analyze-alignment` 後接棒 `analyze-rebound`）** 預設全面走 Vertex AI Batch API（享 50% Token 折扣，改採 BigQuery `vertex_batch_staging` 作為交換媒介，免去 GCS 依賴）；`/stock_ai`、`/ai` 與共用新聞事實整理走即時 API。
* **BigQuery 永久日誌表（`discord_service.ai_prompt_logs`）**：採用 14 欄位 Schema（含 `thought_tokens`、`total_tokens`，並啟用 `SchemaUpdateOption.ALLOW_FIELD_ADDITION` 自動擴欄），將 Batch 與 Online 呼叫完整歸檔；本機同步輸出至 `finmind_reports/logs/YYYY-MM-DD_ai_calls.log`。
* 開關優先序：CLI `--batch/--no-batch` > `finmind_scanner.json`（`ai_picker_use_vertex_batch`、`ai_picker_stage2_use_vertex_batch`、`vertex_batch_poll_interval_seconds`、`vertex_batch_timeout_seconds`）> `.env` `VERTEX_BATCH_ENABLED` / `VERTEX_BATCH_TIMEOUT_SECONDS`（預設 `7200` 秒 / 2 小時）；紅軍開關為 `AI_RED_TEAM_MODE=batch|online|off`（預設 `batch`，30 分鐘逾時降級 Online）。
* `deploy/finmind-ai-pick.service`、`deploy/finmind-rebound-ai.service`、`deploy/taishin-morning-brief.service` 已設 `TimeoutStartSec=infinity` 與 `PYTHONUNBUFFERED=1`；本地 JSONL 暫存於 `finmind_reports/.state/batch/`，依 `local_retention_days` 自動清理。
* 憑證：使用 ADC，自動探測 `GOOGLE_APPLICATION_CREDENTIALS` ➔ `certs/sheetbot.json` ➔ `./sheetbot.json`。

### AI 選股執行步驟與 BigQuery `task_type` 對照表

1. **標準執行順序（21:15 `analyze-all` 循序驅動順勢與反彈雙軌共用 v7.0 4-Agent 投委會管線）**：
   * **Step 1 — Stage 0 細分產業分類 (`*_TAXONOMY`)**：僅針對 `08_Stock_Taxonomy`（TTL 90 天）尚未快取或過期之個股呼叫 `AI_MODEL_BASE` 補齊；若候選股皆已快取則 0 筆 AI 呼叫。
   * **Step 2 — 量化預篩與 FinMind / 資料湖快取同步（無 AI 紀錄）**：執行流動性／財報硬傷預篩與快取同步。
   * **Step 3 — Agent 1：單股基本面深潛（`*_STAGE1_DIAGNOSIS` / `*_STAGE1_GROUNDING`）**：僅針對當週快取未命中（或觸發四重失效條件）之標的送出 `AI_MODEL_MID` Vertex Batch；產出 Step 1~7 評分與交棒給委員會之 `handoff_for_committee`（催化時程、估值帶、疑點）。
   * **Step 4 — Agent 2：跨股產業研究總監（`AI_PICK_QUALITY_SELECT` / `REBOUND_QUALITY_SELECT`）**：由 `AI_MODEL_HIGH`（原生 Structured Output `QualitySelectionResponse`）知悉大盤背景但**不誤殺好公司**，輸出 `cross_stock_pk_reasoning` 與每檔需查核之 `assumptions_for_red_team`（單股候選且 Stage 1 `score >= 70` 支援快速通道）。
   * **Step 5 — Python 戰略武器庫 ＋ 匿名曝險**：組裝 20 日價量籌碼均線大表、三大大量支撐定位器（Lower Support POC #1/#2 / 爆量紅K / 法人 VWAP）與台股大盤結構，並透過 `anonymize_exposure_for_prompt()` 將個人持股去識別化（歷史審計統計預設僅供自行複盤，不注入 AI Prompt）。
   * **Step 6 — Agent 3：獨立紅軍風控官（`AI_PICK_RED_TEAM` / `REBOUND_RED_TEAM`，方案 A2）**：預設走 `AI_MODEL_MID` Vertex Batch（50% off，30 分鐘逾時自動降級 Online），以獨立上下文執行反方壓力測試與「踏空 vs 接刀」微結構節奏診斷。
   * **Step 7 — Agent 4 CIO：動態 5 劇本作戰總司令（`AI_PICK_STRATEGIC_LAYOUT` / `REBOUND_STRATEGIC_LAYOUT`）**：由 `AI_MODEL_HIGH`（原生 `CIOExecutionResponse`）匯流前三棒情報，自主擇優於 5 種劇本（`DIRECT_MARKET_ENTRY` / `SINGLE_SNIPER_PULLBACK` / `TWO_TIER_CORE` / `THREE_TIER_LADDER` / `VETO_DEMOTE`），輸出單一精確 Tick 限價（下檔不受當日 `-10%` 跌停限制），並通過客觀風控護欄（19:00 停損 `-12%` / 22:00 `-8%`、最低 `R/R` 底線與風險權重上限）後寫入戰情總部、加密 `MY_STOCK`、`AI_Daily_Picks` / `Rebound_Watchlist` 與 `Signal_Audit_Log`（含 0-Token 反事實對照）。

2. **BigQuery `ai_prompt_logs.task_type` 識別碼一覽**：

| 來源 / 排程 | `task_type` | 說明 |
| :--- | :--- | :--- |
| **21:15 `finmind-ai-pick` (順勢)** | `AI_PICK_TAXONOMY` | Stage 0 細分產業分類補齊 |
| **21:15 `finmind-ai-pick` (順勢)** | `AI_PICK_STAGE1_DIAGNOSIS` / `AI_PICK_STAGE1_GROUNDING` | Agent 1：單股財報與未來性深潛（Batch / Online） |
| **21:15 `finmind-ai-pick` (順勢)** | `AI_PICK_QUALITY_SELECT` | Agent 2：跨股產業研究總監（選拔績優股並交棒脆弱假設） |
| **21:15 `finmind-ai-pick` (順勢)** | `AI_PICK_RED_TEAM` | Agent 3：獨立紅軍風控與踏空/接刀節奏質疑官（Batch A2 / Online） |
| **21:15 `finmind-ai-pick` (順勢)** | `AI_PICK_STRATEGIC_LAYOUT` | Agent 4 CIO：順勢版 5 種動態作戰劇本、單一限價與倉位裁決 |
| **21:15 接棒 / 單獨 `finmind-rebound-ai`** | `REBOUND_TAXONOMY` | Stage 0 細分產業分類補齊 |
| **21:15 接棒 / 單獨 `finmind-rebound-ai`** | `REBOUND_STAGE1_DIAGNOSIS` / `REBOUND_STAGE1_GROUNDING` | Agent 1：單股財報與未來性深潛（Batch / Online） |
| **21:15 接棒 / 單獨 `finmind-rebound-ai`** | `REBOUND_QUALITY_SELECT` | Agent 2：型態 A 反彈跨股績優股選拔與賣壓歸因 |
| **21:15 接棒 / 單獨 `finmind-rebound-ai`** | `REBOUND_RED_TEAM` | Agent 3：獨立紅軍反方壓力測試與反彈接刀風險診斷（Batch A2 / Online） |
| **21:15 接棒 / 單獨 `finmind-rebound-ai`** | `REBOUND_STRATEGIC_LAYOUT` | Agent 4 CIO：反彈版 5 種動態劇本、單一限價與倉位裁決（`-8%` SL 上限） |
| **Discord `/stock_ai`** | `STOCK_AI_CMD_DIAGNOSIS` | 即時單股完整體質診斷（無 `prompt`） |
| **Discord `/stock_ai`** | `STOCK_AI_CMD_QUERY` | 即時單股專題追問（有 `prompt`） |
| **Discord `/stock_ai`** | `STOCK_AI_CMD_COMPARE` | 即時多股橫向比較（多代號） |
| **Discord `/stock_ai`** | `STOCK_AI_CMD_TAXONOMY` | 即時指令觸發之細分產業分類補齊 |
| **Discord `/ai`** | `GENERAL_QA` | 萬用 AI 問答 |
| **07:30 `taishin-morning-brief`** | `MORNING_BRIEF_STRATEGY` | 晨報 Stage 1：台新開盤作戰戰略書（`AI_MODEL_HIGH` Vertex Batch / Online 備援） |
| **07:30 `taishin-morning-brief`** | `MORNING_BRIEF_EXTRACT` | 晨報 Stage 2：戰略 JSON 結構化萃取（免費 `AI_MODEL_BASE` 優先，Batch/Online 備援） |
| **22:45 `taishin-memory-sync`** | `THESIS_SYNC` | （向下相容保留標籤；目前 22:45 記憶對帳與盤後事實寫入採 0-Token 純 Python 運作） |
| **共用新聞情報服務** | `NEWS_INTEL_MACRO` / `NEWS_INTEL_STOCK` | 免費版輕量模型國際總經／單股事實整理（供 `morning-brief`、`ai-pick`、`rebound`、`/stock_ai` 共用；由 `NEWS_INTEL_LOG_PROMPTS` 開關控管，預設 `true`） |
