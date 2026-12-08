# Discord_Service — 個人智慧生活與台股量化分析助理

這是一個部署於 **Google Cloud Platform (GCP) Compute Engine** 的全方位 Discord 機器人與台股自動化量化分析服務。系統整合了 **FinMind 台股技術面與基本面數據**、**Google Sheets 12 分頁智慧快取資料庫**、**台新證券 Nova API 個人帳務、AI 建倉記憶與開盤作戰中心 (獨立 Google Sheet 5 分頁)**、**隔夜美股與國際情勢自動觀測**、**Plotly 互動式看盤與財報戰情室自動發布 (GitHub Pages)** 以及 **Google Gemini AI 雙層模型智慧診斷**，透過 `systemd` 實現 24 小時常駐與每日自動化選股及帳務排程。

---

## ⏰ 助理的一天：自動化排程時間軸 (Asia/Taipei)

| 時間 / 頻率 | 任務名稱 | 觸發機制 | 執行內容與產出 |
| :--- | :--- | :--- | :--- |
| **週一至週五 07:30** | **台新盤前隔夜美股與嚴選持股兩階段開盤戰略簡報 (Vertex Batch)** | `systemd` (`taishin-morning-brief.timer`) | **SASD v6.5.1 兩階段 Vertex Batch 法人級開盤戰略簡報中心 (`morning-brief`)**：<br>1. **隔夜美股十大指標與共用新聞情報 (`taishin/macro_context.py` + `services/news_intel_service.py`)**：美股收盤後（冬令 05:00 / 夏令 04:00）即於 07:30 觸發，抓取費半 (`^SOX`)、那指 (`^IXIC`)、標普 (`^GSPC`)、台積電 ADR (`TSM`)、輝達 (`NVDA`)、台灣 ETF (`EWT`)、`^VIX` 恐慌指數、美債 10 年殖利率 (`^TNX`)、美元指數 (`DX-Y.NYB`) 與美元台幣 (`TWD=X`) 最新漲跌與近 3~5 日連續軌跡，結合共用新聞情報服務（免費輕量 AI 跨區事實摘要＋持股 FactSet／法說財測／事件日曆／量價反應）<br>2. **兩階段戰略管線（Stage 1 旗艦長文 Vertex Batch ➔ Stage 2 免費優先 / Vertex Batch 備援結構化萃取）**：讀取 `05_Position_Thesis_Memory` 鎖定錨點、三階藍圖、`wave_buy_log`、`wave_realized_log` / `wave_net_breakeven_price`（高出低進淨成本安全墊）、今日合法 Tick 漲跌停與排序價位階梯、近 5 日大盤融資與個股價量籌碼支撐包；由 **Stage 1 (`AI_MODEL_HIGH`, Vertex AI Batch 享 50% 折扣)** 撰寫無格式枷鎖之完整 Markdown《盤前實戰戰略書》（含文末決策錨點總表，落盤本機 `.md` 並加密發布至 `MY_STOCK private/` 閱讀窗；預設輪詢上限 60 分鐘 `MORNING_BRIEF_VERTEX_BATCH_TIMEOUT_SECONDS=3600`，異常或逾時自動降級 Online 確保 09:00 開盤前送達），再由 **Stage 2**（優先免費 Google AI Studio `AI_MODEL_BASE`，異常時依序降級 `AI_MODEL_MID` Vertex Batch ➔ Online，皆套用原生 `response_schema`）萃取結構化 JSON（多情境 `intraday_playbook`、換股 PK `capital_efficiency_verdict` 與不截斷之 `next_day_memory_digest` 寫入 `recent_battle_log`），最後推播精簡作戰卡片＋`private/` 連結至 Discord（無嚴選記憶持股時維持 0-Token 快報模式）。 |
| **週一至週五 13:15** | **0050 每週不定期定額智慧尋底評估** | `systemd` (`taishin-dca-0050.timer`) | **SASD v5.1.0 0050 智慧尋底引擎**：<br>1. 檢查本週 (`YYYY-Www`) 是否已買入 `0050`<br>2. **週一至週四**：若出現「跌破 17MA 負乖離 <= -1.5%」、「回踩 45MA 季線」、「RSI(14) <= 40 或 KD_K <= 30」、「近 10 日高點回落 >= 2.5%」任一低點訊號，立即觸發買進訊號<br>3. **週五 13:15**：若週一至週四皆未觸發，強制執行本週保底定投（依 `dip_score` 0~100 動態調整 `0.6x ~ 1.5x` 股數）<br>4. 預設 `TAISHIN_ENABLE_TRADING=false` 僅寫入 `04_DCA_0050_Tracker` 並推播 Discord 買入建議；開啟 `TAISHIN_ENABLE_TRADING=true` 且帶入 `--confirm-live-order` 時才呼叫 `sdk.stock.place_order` 下盤中零股 (`MarketType.IntradayOdd`)。 |
| **週一至週五 19:00** | **第一階段：台股五線均線＋四級流動性護欄＋本地資料湖秒級掃描＋早期潛伏雷達＋盤後審計回填** | `systemd` (`finmind-scan.timer`) | **全市場動態掃描與微結構審計回填（SASD v6.5.2）**：<br>1. **本地資料湖快路徑（`quant/market_lake.py`）**：當 `enable_market_lake=true` 時先以免費 TWSE/TPEx 官方 OpenAPI 同步當日全市場 OHLCV/筆數、T86 三大法人、個股資券、PE/PB/殖利率、除權息/減資與注意處置公告；若 `data/market_lake.sqlite3` 累積達 `>= 200` 個完整交易日，直接 ~10 秒完成 2,000+ 檔前複權本地掃描（**0 FinMind 額度**），並嚴格排除 `00xx` ETF；寫入 `prices.csv` 時保留 `0.7x` 量縮容許（供 22:00 回檔與 VCP 雷達使用），`alignment_signals` 另套 `1.0x` 完整當日量能。<br>2. **四級 `AND` 零股流動性護欄（`tiered_and`）與 2 年資料湖實證校準公式**：統一最低股價 `>= 30 元`，依 `30~100 / 100~300 / 300~1,000 / >=1,000 元（千金股）` 四級強制檢核 20 日量中位數（2,000 / 1,000 / 500 / 200 張）、20 日額中位數（1.2 / 2.0 / 2.5 / 3.0 億）、當日量（1,000 / 500 / 300 / 120 張）與成交筆數中位數（500 / 600 / 400 / 200 筆）；強制 `close >= max(MA17, MA45)`、`MA3 >= 各線`、`MA45 > MA117 > MA189`、對稱 `17/45MA` 斜率收斂與 `MA45 近5日斜率 >= -1.0%`、`bias17 <= +10.0%`、單日跌幅 `>= -3%`、收盤強度 `>= 0.30`、20 日相對大盤 `RS >= -2%` 與未複權異常跳空防呆（`>11%`，攔截減資/分割假訊號）。<br>3. **產出本地 CSV 與 Shadow 早期雷達**：產出 `daily/{date}_prices.csv`、`daily/{date}_alignment_signals.csv`、`daily/{date}_failures.csv`、`daily/{date}_market_regime.json`，並以 0 AI Token 執行三軌「起漲前」潛伏雷達（`quant/early_radar.py`：`FUND_CHIP_ACCUM` 含投信未倒貨防呆 / `VCP_COIL` / `STAGE1_TURNAROUND`）寫入 `daily/{date}_early_radar_signals.csv`。<br>4. 同步 `MA_Signal_Tracker`、回填 `data/signal_audit.db` / `Signal_Audit_Log`、先發布戰情總部網頁（`publish_portal_data`），再推播精簡卡片至 `ALIGNMENT_SIGNALS_CHANNEL_ID`。 |
| **週一至週五 21:30** | **第二階段：右側強勢股基本面特徵＋微結構紅藍軍審計＋AI 嚴選進場** | `systemd` (`finmind-ai-pick.timer`) | 讀取 19:00 產出之 `alignment_signals` 清單：<br>1. **事件驅動財報快取同步（Phase 2）**：每月 5 日起營收開獎窗口對落後標的自動觸發 Event-Driven Cache Bypass（含 6h 冷卻），補齊月營收、三大財報、衍生財務比率、股利與法人融資籌碼<br>2. **Stage 1 單股 Step 1~7 審計（`AI_MODEL_MID`）**：Stage 0 硬性攔截量額不足（日量 < 100 張，或 < 500 張且當日與 20 日中位成交額皆 < 1.5 億）、本業虧損無合約負債與籌碼斷頭硬傷股；注入三層防呆流通股數、春節豁免營收動能、本業前瞻 EPS 與同業中位數 PE 對齊、三率語意標籤<br>3. **Pass 1 紅藍軍審計與微結構硬攔截（Phase 1~3，`ai_picker_red_blue_audit`）**：Python 先行執行除權息前複權補償、ATR14／60 日量 POC／追價上限／硬停損／TP1／風報比確定性計算、處置股過熱預警、三層籌碼微結構（停資券窗口＋週集保大戶底氣＋日融資 K 線實體效率）、同細分產業資金共振度（`SectorBreadth`）、台新庫存曝險相關係數檢核與近 5 交易日新聞量價反應對齊；透過 Vertex AI Structured Output（`response_schema=BatchAuditResponse`，先找空頭破綻最後才評級）並行審計，再由 Python 執行風報比 `< 1.8`、處置禁追高、雙核心大盤配額（紅燈禁右側突破、黃燈限 PR85+、族群廣度與相對 PE 上限）硬攔截，並將 `S_TIER` / `A_TIER` / `REJECT_TRAP` 全數寫入 `data/signal_audit.db`（支援 Zero-Pick Veto 空手觀望）<br>4. **Stage 2 跨股總決策與大盤配額調控（`AI_MODEL_HIGH`）**：套用 `enforce_regime_quotas()` 嚴格控管右側突破與 Style B 低接檔數上限，且 `target_price_1` / `stop_loss_price` 強制鎖定 Python 確定性點位<br>5. **戰情室發布、Google Sheets 同步、戰情總部更新與精簡通知**：發布 GitHub Pages 個股戰情室與戰情總部網頁（`publish_portal_data`），寫入 `AI_Daily_Picks`（含 9 個確定性審計欄位）並同步 `Signal_Audit_Log`，最後推播單則精簡作戰摘要卡片至 `STOCK_CHANNEL_ID`（每逢**週五盤後自動附加「Weekly Quantitative Audit Summary」**；完整長文留存本機 `.md` 與戰情總部網頁）。 |
| **週一至週五 22:00** | **第三階段：左側「型態 A 高點回跌回踩長均線反彈」掃描與彈性 AI 診斷** | `systemd` (`finmind-rebound-ai.timer`) | 從當日 `daily/{date}_prices.csv` 套用 **SASD v6.5.2 實證校準雙劇本引擎**（沿用四級 `tiered_and` 流動性護欄，允許回檔量縮至 `0.7x`）：<br>1. **長均線支撐牆與連續波動度標準化濾網**：長線多頭（`MA45 >= MA117 > MA189` 或權值股深跌特例 `189MA` 上揚）、高點回跌 `>= 10%` 且 `>= 3.5 ATR14`、異常跳空防呆（`>11%`）；支撐牆僅採實證有效之 **`117MA`（半年線）與 `189MA`（年線）**（2 年全市場實證排除負期望假支撐 `45MA`）。<br>2. **R2 優先排序與 R1 止穩校準**：**R2 (`W_BOTTOM_PULLBACK_SETUP`，優先排序)** 左腳回測 `-5.0% ~ +2.0%`、`close_gap <= +7.0%`、KD 金叉＋MACD 改善且確定性 `R:R >= 1.2`；**R1 (`REBOUND_TOUCH_HOLD`)** 當日觸線止穩＋距 17MA `>= 3.0%`＋動能轉強（KD 金叉或 MACD 改善）＋回檔量縮＋拒單日重挫 `<= -4.5%`（不以單一 TP1 `R:R` 誤殺，交由 AI 算三階加權 R:R）；預篩計分採 `R2 (6分) > R1 (4分)` 並補齊冷啟動中性基準分與 `market_lake` 備援；Stage 0 流動性排雷改採量額雙軌（`<100 張` 或 `<500 張且當日與 20 日中位成交額皆 <1.5 億`）。<br>3. 產出 `daily/{date}_rebound_signals.csv`、同步 `Rebound_Watchlist`、推播 R2/R1 分區卡片，並視 `--run-ai` / `rebound_auto_run_ai` 啟動 AI 深度診斷。 |
| **每週六 10:00（選用）** | **本地量化資料湖週期維護與 Sheets 唯讀鏡像** | `systemd` (`market-lake-weekly.timer`) | 執行 `lake-sync-daily --with-monthly-rev --with-tdcc` 累積 TDCC 週集保大戶歷史、全市場月營收與近 30 日除權息／減資前複權重算，並透過 `lake-sync-sheets` 唯讀鏡像公用 Google Sheet 12 表與 `Signal_Audit_Log` 至 `data/market_lake.sqlite3`（不含個人帳務）。 |
| **週一至週五 22:45** | **第四階段：台新盤後對帳單同步與嚴選建倉記憶自動歸因鎖定** | `systemd` (`taishin-memory-sync.timer`) | **SASD v6.2.3 建倉記憶錨定與盤後事實驗證引擎 (`sync-memory`)**：<br>1. 同步近 7 日對帳單 (`account_statment`)、成交明細 (`filled_history`)、已實現損益與最新庫存至 `01_Account_Statement` 與 `03_Settlement_And_PnL`<br>2. **波段切分、三階藍圖繼承與客觀批次記帳 (`wave_buy_log`)**：由對帳單自動還原未平倉買進波段（同日多筆零股買單自動合併為同一批），回查買進日往前 5 個交易日內之 `21:30 AI_Daily_Picks (TOP_PICK)` ➔ `WATCHLIST` ➔ `22:00 Rebound_Watchlist`，自動建立/更新 `05_Position_Thesis_Memory` 並釘死買進當時的 `initial_tp1` / `initial_tp2` / `initial_sl`、進場論點及 **三階低接藍圖 (`Allocation_Weight_Pct`、`Tier1~3_Entry_Plan`)**（對既有 `OPEN` 記憶卡亦自動無縫回補三階計畫、批次帳本與戰略日記，絕不改動鎖死之初始目標價）<br>3. **0-Token 盤後事實自動寫入滾動戰略日記 (`recent_battle_log`)**：每日盤後自動將當日買賣動作（或「今日無買賣（續抱 N 股）」）、實際收盤價、漲跌幅、均線位階與外資/投信/融資單日變化寫入 `[YYYY-MM-DD 盤後事實]`，與早上 08:15 寫入之 `[YYYY-MM-DD 盤前晨報]` 成對保留近 5 交易日連續記憶<br>4. **靜默無干擾通知**：平時靜默寫表，**僅當日有新綁定建倉記憶、完成 TP1 分批減碼或清倉結案時**推播精簡歸因快訊至 `TAISHIN_ALERT_CHANNEL_ID`。 |

---

### 💬 Discord 互動斜線指令一覽 (Slash Commands)
 
| 指令 | 參數說明 | 功能與產出說明 |
| :--- | :--- | :--- |
| **`/stock_ai`** | `symbol` (單股如 `2357` 或多股如 `2357,2330`，最多 4 檔)<br>`prompt` (選填，特定問題)<br>`force_refresh` (選填，預設 `False`)<br>`tier` (選填：`標準 (3.8 Flash)`〔預設〕或 `大師 (3.8 Flash)`〔強制走 Vertex AI：`AI_MODEL_MID`〕) | **【📊 全方位投資戰情室（基本面財報 ＋ 技術面 K 線）】**<br>• **手機好讀一鍵複製**：以純文字 Markdown 發送（長按 1 秒即可複製轉傳他人），附「📈 玩股網技術線圖」與「📊 全方位戰情室」雙互動按鈕。<br>• **單股體質診斷（SASD v4.0 Step 1~7，先審計後評分）**：包含 0~100 體質評分、1~4 點動態亮點與風險、趨勢標籤，並附 **交易計畫 Embed**（戰術定位、進場觸發條件、第一/二目標價、嚴格停損價、紅軍失效退場條件）；日量 < 300 張或本業虧損無合約負債者以「🚨 系統硬傷警示」注入診斷（軟性警示，不擋股票）、三率/CCC/FCF 拆解、股利與法人籌碼、表 7 均線與量能結構、法說展望真實性佐證；並在首行顯示 **分析模型：{response.model_version}**。<br>• **二合一戰情室網頁**：發布全新戰情室 (`charts/{stock_id}_fund.html`)，頂部附 **玩股網技術線圖** 快捷鈕，內嵌**近半年技術面 K 線與均線 (17/45/117/189MA) + TP1/低接支撐區/硬停損標線 + 成交量 + KD + MACD**，以及**基本面六大財務趨勢圖（每張圖正上方皆有獨立圖例與白話名詞小抄）**；戰情室頁面亦顯示「分析模型」。<br>• **多股橫向比較 (`2357,2330`)**：改走付費 Vertex AI（`AI_MODEL_MID`）進行橫向比較與結論輸出（同樣顯示「分析模型」）。<br>• **專題追問 (`prompt`)**：改走付費 Vertex AI（`AI_MODEL_MID`）針對使用者問題引用財報數字精準解答（同樣顯示「分析模型」）。 |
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
| **`00_Watchlist_Master`** | **主控索引與 AI 快取表**：記錄股名、產業、各表最新資料水位 (`last_rev_ym`, `last_fin_qtr`, `max_div_raw_date`, `max_chip_raw_date`)、探測冷卻時間 (`last_probe_at`)、結構化 `ai_summary_json` 與 `war_room_url`。 | 每次 `/stock_ai` 或 21:30 / 22:00 批次分析時自動維護。 |
| **`01_Monthly_Revenue`** | **月營收動能表**：單月營收、`mom_pct` (月增率)、`yoy_pct` (年增率)。 | 依每月 10 日法定水位增量抓取（自動回頭重抓 1 期以吸收更正公告）。 |
| **`02_Income_Statement`** | **綜合損益表 (單季)**：營收、成本、毛利、營業費用、營業利益、業外收支、稅前/稅後淨利、母公司淨利、EPS。 | 依法定財報截止日（5/15、8/14、11/14、3/31）增量抓取（回補 1 季）。 |
| **`03_Balance_Sheet`** | **資產負債表 (季底)**：現金、金融資產、應收帳款、存貨、不動產廠房設備(PPE)、短長期借款、合約負債、應付帳款、股本、保留盈餘、權益總額（含資產=負債+權益自動驗算）。 | 同季報水位增量同步。 |
| **`04_Cash_Flow`** | **現金流量表 (自動累季轉單季)**：自動將 FinMind Q2/Q3/Q4 累計值拆解為**單季真實流量**（含折舊攤銷、AR/存貨/AP 營運資金變動、營業現金流 OCF、資本支出 CapEx、自由現金流 FCF）。 | 同季報水位增量同步。 |
| **`05_AI_Metrics_Wide`** | **AI 衍生財務比率寬表**：後端 Pandas 精確算妥之毛利率、費用率、營益率、業外佔比、淨利率、TTM EPS、年化 ROE、DIO/DSO/DPO/CCC 週轉天數、OCF/NI 含金量、EBITDA、淨負債比、流動/速動比、利息保障倍數。 | 每次季報更新時由系統後端自動重算寫入（嚴禁 AI 自行心算）。 |
| **`06_Dividend_Policy`** | **歷年股利政策表**：民國年自動轉西元年、現金股利、股票股利、總股利、現金股利總額(億)、年度 EPS、配息率 (`payout_ratio_pct`)、除息日。 | 30 天 TTL 增量更新。 |
| **`07_Chip_Summary`** | **三大法人與外資籌碼表**：外資持股比例、20 日持股變化、外資/投信/自營商及三大法人合計之近 5 日與近 20 日買賣超（張）。 | 每日 TTL（>= 1 天）增量更新。 |
| **`07_Chip_Summary`** | **三大法人、融資維持率與 TDCC 集保大戶籌碼表**：外資持股比例、20 日持股變化、外資/投信/自營商及三大法人合計之近 5 日與近 20 日買賣超（張）、融資使用率與維持率、資法人對作象限，以及 TDCC 官方免費 Open Data 之 400/1,000 張大戶持股比與總股東人數。 | 每日 TTL（>= 1 天）增量更新。 |
| **`08_Stock_Taxonomy`** | **細分產業與同業知識庫**（SASD v5.7.3）：`stock_id`、`stock_name`、`official_industry`、`sector_group`（互斥六大板塊）、`sub_industry`（細分次產業，供 21:30 同業限額分群）、`valuation_regime`（估值定價邏輯：`景氣循環股` / `穩健價值與高息股` / `成長型科技與利基股` / `高本益比/題材研發股`）、`component_nature`（主動/被動元件等）、`supply_chain_role`、`core_products`、`theme_tags`、`peers`（經 Python 真實代號防幻覺校驗）、`updated_at`。同步本地快取 `finmind_reports/.state/stock_taxonomy.json`。 | TTL 90 天；由 `AI_MODEL_BASE`（免費 flash-lite）搭配 Yahoo 業務簡介（自動過濾 SEO 空殼樣板字）產生，入榜訊號股與 `/stock_ai` 查詢時補齊並交接至 Stage 1 表頭。 |
| **`MA_Signal_Tracker`** | **19:00 均線與量能強勢股追蹤表**：記錄每日符合五線排列之個股、標註「🆕 是（新進榜）/ 🔄 否（持續符合）」、「連續天數」、「每日執行狀況」、「17MA 近期走勢」、**「成交量(張) / 5日均量(張) / 20日均量(張) / 量能狀態(量比)」**並自動套用條件格式底色（放量點火自動亮橘紅加粗、低量冷門灰字警示）。 | 每日 19:00 `scan-all` 自動同步。 |
| **`AI_Daily_Picks`** | **21:30 AI 嚴選進場歷史追蹤表**：記錄每日 AI 評選之 `TOP_PICK`、`WATCHLIST`、`AVOID` 清單、推薦當下收盤價、17MA/45MA 支撐價、單股財報分、總決策推薦分、法說展望評級、進場理由、結構化交易計畫與 **9 個確定性紅藍軍審計欄位**（`Audit_Grade`、`Execution_Tactic`、`Ideal_Buy_Or_Ref`、`Chase_Limit_Price`、`Hard_Stop_Loss`、`TP1_Target_Or_POC`、`Deterministic_RR`、`Bear_Case_Warning`、`Invalidation_Triggers`），供盤後建倉記憶鎖定目標價與長期回測勝率。 | 每日 21:30 `analyze-alignment` 自動寫入。 |
| **`Rebound_Watchlist`** | **22:00 型態 A 長均線回踩反彈清單**：記錄 `pk_key`、`stock_id`、`stock_name`、`industry_category`、`scan_date`、`close_price`、`high_60d`、`drop_amount`、`drop_pct`、`support_ma`、`support_price`、`target_ma17`、`potential_return_pct`、`volume_status`、`market_light`、`ai_summary_json`、`war_room_url`。 | 每日 22:00 `analyze-rebound` 自動同步。 |

> 💡 **事後審計輔助分頁（`Signal_Audit_Log`）**：由 [`quant/signal_audit_service.py`](/quant/signal_audit_service.py) 獨立維護本地 SQLite `data/signal_audit.db`（v6.2.0 支援多策略 `alignment_2130` / `rebound_2200`、三級名單 `TOP_PICK` / `WATCHLIST` / `AVOID`、三階 5 日低接加權成本、TP2 延伸觀察與期間高低價追蹤），並於 19:00 / 21:30 / `audit-signals` 執行時自動將無未來函數事後追蹤紀錄同步至同一試算表之 `Signal_Audit_Log` 分頁（不計入 `SHEET_SCHEMAS` 核心 12 表）。

---

## 🏦 台新證券個人帳務與 AI 建倉記憶專屬 Google Sheets 架構 (獨立 5 張工作表)

個人對帳單、庫存與建倉記憶完全隔離於獨立 Google Sheet（`TAISHIN_GSHEET_SPREADSHEET_ID`，定義於 [`taishin/taishin_config.py`](/taishin/taishin_config.py) 的 `TAISHIN_SHEET_SCHEMAS`），絕不污染公用 12 張財報快取表，且嚴禁以明文上傳至 GitHub Pages 或暴露於公開 Discord 斜線指令；僅允許透過 [`services/my_stock_publisher.py`](/services/my_stock_publisher.py) 以模式 B（`AES-256-GCM` + `PBKDF2 600K` + `Gzip` + `32 KB` 固定區塊填充 + `AAD`）端到端加密發布至 GitHub Pages `/private/`：

| 分頁名稱 | 定位與去重主鍵 (Unique Key) | 更新時機與策略 |
| :--- | :--- | :--- |
| **`01_Account_Statement`** | **全歷史交易對帳單與成交總表**<br>Key: `f"{trade_date}_{order_no}_{stock_no}_{action}_{filled_qty}_{filled_price}"` | `backfill-history` 30 天分塊全量回補（對帳單 `STATEMENT` ＋ 成交明細交叉補遺 `FILLED_HISTORY`）與每日 22:45 `sync-memory` 增量批次寫入（自動保護 ETF 如 `'0050` 前導零）。 |
| **`02_Portfolio_Holdings`** | **目前持股庫存與 07:30 開盤作戰建議表**<br>Key: `f"{stock_no}_{order_type}"` | 每日 07:30 `morning-brief`（或手動 `sync-daily`）整表覆寫最新庫存、買入均價（若 API 未帶則由 `01_Account_Statement` 加權回算）、五線均線與 AI 開盤掛單建議。 |
| **`03_Settlement_And_PnL`** | **交割紀錄與歷史已實現損益表**<br>Key: `f"{record_date}_{record_type}_{stock_no}_{qty}_{net_amount}_{realized_pnl}"` | `backfill-history` 回補歷史已實現損益與交割紀錄，每日 22:45 同步已實現損益與交割明細。 |
| **`04_DCA_0050_Tracker`** | **0050 每週不定期定額智慧尋底表**<br>Key: `eval_date` | 週一至週五 13:15 `eval-dca-0050` 評估寫入（記錄 `dip_score`、觸發原因、`DRY_RUN` / `LIVE_ORDER` 與建議股數）。 |
| **`05_Position_Thesis_Memory`** | **嚴選持股建倉記憶、三階分批進度與滾動戰略日記表**（SASD v6.2.3）<br>Key: `position_id = f"{opened_date}_{stock_no}"` | 每日 22:45 `sync-memory` 自動回查近 5 交易日嚴選榜單建立/維護波段記憶卡，鎖定買進當下 `initial_tp1`、`initial_tp2`、`initial_sl`、`entry_thesis`、`invalidation_rule`、**9 個確定性紅藍軍審計欄位**（`Audit_Grade`、`Execution_Tactic`、`Ideal_Buy_Or_Ref`、`Chase_Limit_Price`、`Hard_Stop_Loss`、`TP1_Target_Or_POC`、`Deterministic_RR`、`Bear_Case_Warning`、`Invalidation_Triggers`）以及 **v6.2.3 連續記憶 6 欄位**（`Allocation_Weight_Pct`、`Tier1_Entry_Plan`、`Tier2_Entry_Plan`、`Tier3_Entry_Plan`、`wave_buy_log` 波段分批買進紀錄、`recent_battle_log` 盤前晨報＋盤後事實雙軌滾動戰略日記），並由每日 07:30 `morning-brief` 更新單向棘輪 `trailing_stop`、`last_ai_summary` 與當日 `[YYYY-MM-DD 盤前晨報]`（`OPEN` ➔ `TP1_PARTIAL_TAKEN` ➔ `CLOSED`）。 |

---

## 📁 專案目錄結構

```text
Discord_Service/
├── bot_server.py                # [常駐主入口] 綁定伺服器 (Guild) 之 Discord 機器人入口（含 Slash 指令）
├── finmind_stock_scanner.py     # [量化主入口] 19:00 五線順勢掃描、21:30 AI 選股、22:00 型態A反彈掃描、大盤紅綠燈與 CLI 入口
├── taishin_portfolio_service.py # [帳務主入口] 07:30 開盤作戰晨報 (Vertex Batch)、13:15 0050 定投、22:45 建倉記憶歸因同步、歷史回補與 CLI 入口
├── .agent/skills/               # [Antigravity 本地專屬技能]
│   └── portfolio-advisor/       # 個人台新庫存與嚴選建倉記憶顧問 Skill (透過 dump-context 唯讀調閱個人持股與國際盤)
├── services/                    # [Discord 指令與共用外部服務層]
│   ├── __init__.py
│   ├── ai_service.py            # 雙軌 AI 服務：免費版 Google AI Studio 與付費版 Vertex AI 呼叫封裝與 /ai 指令
│   ├── news_intel_service.py    # 共用新聞情報服務：鉅亨網多區 JSON API＋Yahoo MOPS 去表頭＋差異化 TTL 快取＋免費輕量 AI 事實整理與 4 套 View Adapter（供 07:30/21:30/22:00//stock_ai 共用）
│   ├── github_uploader.py       # 透過 GitHub Contents API 與 Git Trees API 發布個股戰情室、公開戰情總部與私人加密戰情中心（雙向路徑隔離）
│   ├── my_stock_publisher.py    # MY_STOCK 私人戰情中心打包與模式 B 端到端加密發布器（Gzip+32KB填充+AES-256-GCM+AAD、知行合一紀律檢核、14日清理）
│   ├── portal_publisher.py      # 量化戰情總部打包器（近 30 交易日 JSON、manifest/audit_summary/robots.txt 重建、檔案鎖與 30 日過期清理）
│   ├── stock_ai_command.py      # /stock_ai 指令註冊（單股診斷、專題問答、多股比較與戰情室互動按鈕）
│   └── bot.py                   # /stock 技術面 K 線指令註冊與獨立啟動入口
├── web/                         # [量化戰情總部與 MY_STOCK 私人戰情中心靜態前端]
│   ├── index.html               # 公開純唯讀淺色戰情總部（首屏結論、大盤儀表、績效曲線、策略／Watchlist／Avoid 分頁、價位尺規、T+0/T+1 雙模式、資料透明度與免責聲明）
│   └── private/                 # MY_STOCK 私人加密戰情指揮中心（零個資唯讀殼檔 + PWA）
│       ├── index.html           # 模式 B IndexedDB 非可匯出金鑰解鎖、試撮/跳空模擬、三階子彈與法人VWAP尺規、掛單票匣、0050雷達與復盤帳本
│       └── manifest.webmanifest # PWA 主畫面安裝設定（零個資）
├── quant/                       # [台股量化分析、財報快取與 AI 選股核心引擎]
│   ├── __init__.py
│   ├── fundamental_config.py    # 12 張 Google Sheets Schema、會計科目錨點與法人級 AI Prompt 模板
│   ├── fundamental_cache.py     # Google Sheets 增量同步、事件驅動快取繞過、累季轉單季與衍生指標計算
│   ├── fundamental_analyzer.py  # 單股 Step 1~7 財報診斷、三層防呆股數、春節豁免營收動能、本業前瞻估值與戰情室發布
│   ├── alignment_ai_picker.py   # 21:30/22:00 訊號預篩（含冷啟動中性分與 lake 備援）、Pass 1 紅藍軍審計、大盤配額與 Vertex AI 總決策
│   ├── market_lake.py           # [v6.5.0] 本地 SQLite 全市場資料湖（免費官方 TWSE/TPEx/TDCC、減資前複權、Point-in-Time、斷點續傳與私人隔離鏡像）
│   ├── early_radar.py           # [v6.5.0] 三軌「起漲前」早期潛伏雷達（A 營收籌碼 / B VCP 壓縮 / C Stage1→2 底部翻揚，Shadow 模式）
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
│   ├── finmind-scan.service          # 19:00 均線掃描服務
│   ├── finmind-scan.timer            # 週一至週五 19:00 定時器
│   ├── finmind-ai-pick.service       # 21:30 AI 財報分析與選股服務
│   ├── finmind-ai-pick.timer         # 週一至週五 21:30 定時器
│   ├── finmind-rebound-ai.service    # 22:00 型態 A 長均線回踩反彈掃描與彈性 AI 診斷服務
│   ├── finmind-rebound-ai.timer      # 週一至週五 22:00 定時器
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
STOCK_CHANNEL_ID=每日21:30_AI嚴選股票推播頻道ID
ALIGNMENT_SIGNALS_CHANNEL_ID=每日19:00均線訊號與22:00反彈清單推播頻道ID

# 2. 雙軌 AI 設定（Google AI Studio 免費版 ＋ GCP Vertex AI 付費版）
GEMINI_API_KEY=你的_Gemini_API_Key

# 2-1. AI 模型分級設定（全系統統一 3 級：Base / 中級 / 高級）
# - AI_MODEL_BASE：基礎輕量（/ai 萬用問答、Stage 0 產業分類 TAXONOMY）
# - AI_MODEL_MID ：中級主力（/stock_ai 單股診斷/追問/比較、AI #1 單股財報、22:45 持股健診）
# - AI_MODEL_HIGH：高級旗艦（AI #2 績優選拔、AI #3 戰略低接、07:30 開盤作戰晨報）
AI_MODEL_BASE=gemini-flash-lite-latest
AI_MODEL_MID=gemini-3.8-flash
AI_MODEL_HIGH=gemini-4-argon
# 並且每次 AI 呼叫會把完整 Prompt/回覆寫入 finmind_reports/logs/YYYY-MM-DD_ai_calls.log

# 2-2. GCP Vertex AI（付費版）
# - VERTEX_LOCATION：AI 模型端點一律使用 global（避免特定模型如 gemini-4-argon / gemini-3.8-flash 於區域端點報 404 NOT_FOUND）
# - BQ_LOCATION / GOOGLE_CLOUD_LOCATION：BigQuery 永久表與 Batch 暫存表放置區域（預設 us-central1）
GOOGLE_CLOUD_PROJECT_ID=你的_GCP_Project_ID
GOOGLE_CLOUD_LOCATION=us-central1
VERTEX_LOCATION=global
BQ_LOCATION=us-central1
VERTEX_API_KEY=你的_Vertex_API_Key

# Vertex AI Batch 與 BigQuery 設定（SASD v5.3.0 / v6.5.1：07:30 晨報、21:30 / 22:00 AI 選股離線批次，享 50% 折扣）
VERTEX_BATCH_ENABLED=true
# Vertex AI 思考等級（Online 與 Batch 共用；Gemini 4 支援 LOW/MEDIUM/HIGH，設 auto 可恢復模型預設動態思考）
VERTEX_MID_THINKING_LEVEL=LOW
VERTEX_HIGH_THINKING_LEVEL=MEDIUM
GCS_BUCKET_NAME=nickchung_bucket
GCS_BATCH_PREFIX=vertex_batch
VERTEX_BATCH_POLL_SECONDS=60                      # Vertex Batch 狀態輪詢秒數（預設 60s）
VERTEX_BATCH_TIMEOUT_SECONDS=7200                 # Vertex Batch 單次輪詢超時秒數（預設 7200s = 2 小時）
MORNING_BRIEF_VERTEX_BATCH_TIMEOUT_SECONDS=3600   # 07:30 晨報專用 Vertex Batch 輪詢上限（預設 3600s = 60 分鐘；逾時自動降級 Online 確保 09:00 前送達）

# 3. FinMind 台股數據 API 設定
FINMIND_API_TOKEN=你的_FinMind_API_Token

# 4. GitHub Pages 圖表自動發布設定
GITHUB_TOKEN=你的_GitHub_PAT
GITHUB_REPO=你的帳號/你的儲存庫名稱
GITHUB_BRANCH=main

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
$env:UV_PROJECT_ENVIRONMENT = "C:\Users\Hung-PC\.venvs\Discord_Service"
$env:PYTHONIOENCODING = "utf-8"

# 執行完整單元測試
uv run python -m unittest discover -s tests

# 手動執行 19:00 全產業均線掃描
uv run python finmind_stock_scanner.py scan-all --config finmind_scanner.json

# 秒級重算（調參／回測用，不呼叫 FinMind）：讀當日 prices.csv 重新套用均線與量能規則
# 初始化全市場 stock_universe_registry.json（近 30 日日線、20 日均量、下市標記；支援斷點續傳，建議每季執行一次）
uv run python finmind_stock_scanner.py init-universe

uv run python finmind_stock_scanner.py recalc-signals --date YYYY-MM-DD --dry-run   # 只預覽名單
uv run python finmind_stock_scanner.py recalc-signals --date YYYY-MM-DD --no-discord # 覆寫 alignment_signals 與 MA_Signal_Tracker，不重發快報
uv run python finmind_stock_scanner.py recalc-signals --date YYYY-MM-DD              # 完整覆寫 alignment_signals／Sheets／Discord

# 手動預覽 21:30 AI 財報選股（--dry-run 不寫入 08 表、不推播 Discord，僅印在終端機）
uv run python finmind_stock_scanner.py analyze-alignment --date YYYY-MM-DD --dry-run

# 0-Token 全真預覽 AI #3 Prompt（完整重跑所有免費/快取資料流並匯出 .md，不呼叫任何 AI、不寫 Sheets、不發 Discord）
uv run python finmind_stock_scanner.py analyze-alignment --date YYYY-MM-DD --dump-prompt-only --stocks 3293,2207
uv run python finmind_stock_scanner.py analyze-rebound --date YYYY-MM-DD --dump-prompt-only --stocks 3293,2207

# 正式執行 21:30 AI 財報選股並推播至 Discord 與 Google Sheets
uv run python finmind_stock_scanner.py analyze-alignment --date YYYY-MM-DD

# v5.3.0：強制開啟 / 關閉 Vertex AI Batch（未指定時讀 finmind_scanner.json 的 ai_picker_use_vertex_batch 與 .env VERTEX_BATCH_ENABLED）
uv run python finmind_stock_scanner.py analyze-alignment --date YYYY-MM-DD --batch
uv run python finmind_stock_scanner.py analyze-alignment --date YYYY-MM-DD --no-batch
uv run python finmind_stock_scanner.py analyze-rebound --date YYYY-MM-DD --run-ai --batch

# ※ 21:30 單股診斷呼叫節流：ai_picker_call_interval_seconds 已調整為 13.0 秒（避免免費額度 429）

# 手動預覽 22:00 型態 A 長均線回踩反彈清單（--dry-run 僅在終端機印出標的數量與清單）
uv run python finmind_stock_scanner.py analyze-rebound --date YYYY-MM-DD --dry-run

# 正式執行 22:00 型態 A 反彈掃描（寫入 Rebound_Watchlist 並推播標的數量至 Discord）
uv run python finmind_stock_scanner.py analyze-rebound --date YYYY-MM-DD

# 強制對 22:00 型態 A 反彈清單啟動 AI 深度財報診斷與嚴選推播
uv run python finmind_stock_scanner.py analyze-rebound --date YYYY-MM-DD --run-ai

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
# 0. （若曾部署舊版 11:00 排程）先停用並移除已退役之 taishin-statement 定時器
sudo systemctl disable --now taishin-statement.timer || true
sudo rm -f /etc/systemd/system/taishin-statement.service /etc/systemd/system/taishin-statement.timer

# 1. 部署 07:30 開盤作戰晨報、13:15 0050 智慧定投、19:00 均線掃描、21:30 AI 順勢選股、22:00 型態 A 反彈與 22:45 建倉記憶歸因排程
sudo cp ~/Discord_Service/deploy/taishin-morning-brief.service /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/taishin-morning-brief.timer /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/taishin-dca-0050.service /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/taishin-dca-0050.timer /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/finmind-scan.service /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/finmind-scan.timer /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/finmind-ai-pick.service /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/finmind-ai-pick.timer /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/finmind-rebound-ai.service /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/finmind-rebound-ai.timer /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/taishin-memory-sync.service /etc/systemd/system/
sudo cp ~/Discord_Service/deploy/taishin-memory-sync.timer /etc/systemd/system/

sudo systemctl daemon-reload
sudo systemctl enable --now taishin-morning-brief.timer
sudo systemctl enable --now taishin-dca-0050.timer
sudo systemctl enable --now finmind-scan.timer
sudo systemctl enable --now finmind-ai-pick.timer
sudo systemctl enable --now finmind-rebound-ai.timer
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

## ☁️ Vertex AI Batch 離線批次（SASD v5.3.0）

* 每日 21:30 `analyze-alignment`（及 22:00 `analyze-rebound --run-ai`）的 **Stage 1 單股診斷** 與 **Stage 2 跨股總決策** 預設走 Vertex AI Batch API（50% Token 折扣），免除 `sleep(13s)` 與 429 限流；`/stock_ai`、`/ai`、08:15 晨報仍為即時 API。
* 流程：FinMind 同步與快取檢查 → 只把 Cache Miss 的股票打包成一份 JSONL 上傳 GCS → 建立 Batch Job 並每 60 秒輪詢 → 解析輸出（以 `custom_id` 對齊）→ 戰情室 / Sheets / Discord。全數命中快取時不會建立 Stage 1 Job。
* 開關優先序：CLI `--batch/--no-batch` > `finmind_scanner.json`（`ai_picker_use_vertex_batch`、`ai_picker_stage2_use_vertex_batch`、`vertex_batch_poll_interval_seconds`、`vertex_batch_timeout_seconds`）> `.env` `VERTEX_BATCH_ENABLED` / `VERTEX_BATCH_TIMEOUT_SECONDS`（預設 `7200` 秒 / 2 小時）。
* `deploy/finmind-ai-pick.service`、`deploy/finmind-rebound-ai.service` 已設 `TimeoutStartSec=infinity` 與 `PYTHONUNBUFFERED=1`；本地 JSONL 暫存於 `finmind_reports/.state/batch/`，依 `local_retention_days` 自動清理。
* 憑證：使用 ADC，自動探測 `GOOGLE_APPLICATION_CREDENTIALS` ➔ `certs/sheetbot.json` ➔ `./sheetbot.json`。

### AI 選股執行步驟與 BigQuery `task_type` 對照表

1. **標準執行順序（21:30 `ai-pick` 與 22:00 `rebound-ai` 皆依序執行）**：
   * **Step 1 — Stage 0 細分產業分類 (`TAXONOMY`)**：僅針對 `08_Stock_Taxonomy`（TTL 90 天）尚未快取或過期之個股呼叫 Gemini 補齊；若候選股皆已快取則 0 筆 AI 呼叫。
   * **Step 2 — 量化預篩與 FinMind 財報同步（無 AI 紀錄）**：執行日量 `< 300 張` 攔截、FinMind API 速率限制（`FinMindRequestLimiter`）下逐檔同步月營收／財報／股利／籌碼與 Google Sheets 快取檢查（約耗時 5~10 分鐘，視快取命中率與 API 速率而定）。
   * **Step 3 — AI #1：Stage 1 單股基本面與未來性深潛 (`STAGE1_DIAGNOSIS` / `STAGE1_GROUNDING`)**：僅將當期快取未命中（Cache Miss）的標的打包送出 Vertex AI Batch（移除 17MA 短線下彎對體質之扣分）；若該股稍早已於同一交易日完成診斷，會直接命中 `00_Watchlist_Master` 快取。
   * **Step 4 — AI #2：跨股績優股選拔委員會 (`AI_PICK_QUALITY_SELECT` / `REBOUND_QUALITY_SELECT`)**：由 `gemini-4-argon`（Vertex AI Batch 單一跨股請求）純審視基本面三率/FCF（45%）、法說未來性與話題催化劑（35%）及法人與集保大戶底氣（20%），**選股與擇時徹底解耦**（豁免大盤紅燈、短線正乖離與 17MA 下彎；21:30 驗證業績成長真實性、22:00 進行急跌賣壓錯殺歸因），精選出 **Top 3~5 檔真績優股**。
   * **Step 5 — Python 戰略武器庫組裝 ＋ AI #3：戰略低接點位與雙層籌碼分配軍師 (`AI_PICK_STRATEGIC_LAYOUT` / `REBOUND_STRATEGIC_LAYOUT`)**：僅針對入選之 Top 3~5 檔績優股，由 Python 提取「近 20 日 OHLC+影線+成交量+五線歷史均線+KD/RSI14/MACD+三大法人+個股融資逐日對齊大表」、「三大大量支撐定位器（現價下方分價量最大支撐區 Lower Support POC #1/#2、近60日爆量紅K/長下影承接防守低點、投信/外資 20d/60d 買超加權成本均價 VWAP）」、「台股大盤近 10 日價量均線與大盤融資趨勢」與「隔夜美股七大指標 (`SOX/IXIC/GSPC/TSM/NVDA/VIX/TWD`)」，交由 `gemini-4-argon`（Vertex AI Batch，21:30 順勢版與 22:00 反彈版專屬 Prompt 分流）輸出 **雙層資金配置（建議總持倉水位 % ＋ 各股權重 %）** 與 **三階金字塔回檔低接掛單（第1批 30% / 第2批 40% / 第3批 30%）**。

2. **BigQuery `ai_prompt_logs.task_type` 識別碼一覽**：

| 來源 / 排程 | `task_type` | 說明 |
| :--- | :--- | :--- |
| **21:30 `finmind-ai-pick`** | `AI_PICK_TAXONOMY` | Stage 0 細分產業分類補齊 |
| **21:30 `finmind-ai-pick`** | `AI_PICK_STAGE1_DIAGNOSIS` / `AI_PICK_STAGE1_GROUNDING` | AI #1：Stage 1 單股財報與未來性深潛（Batch / Online） |
| **21:30 `finmind-ai-pick`** | `AI_PICK_QUALITY_SELECT` | AI #2：跨股績優股選拔委員會（選出 Top 3~5 真績優股） |
| **21:30 `finmind-ai-pick`** | `AI_PICK_STRATEGIC_LAYOUT` | AI #3：戰略回檔低接點位與雙層籌碼分配軍師（順勢版） |
| **22:00 `finmind-rebound-ai`** | `REBOUND_TAXONOMY` | Stage 0 細分產業分類補齊 |
| **22:00 `finmind-rebound-ai`** | `REBOUND_STAGE1_DIAGNOSIS` / `REBOUND_STAGE1_GROUNDING` | AI #1：Stage 1 單股財報與未來性深潛（Batch / Online） |
| **22:00 `finmind-rebound-ai`** | `REBOUND_QUALITY_SELECT` | AI #2：型態 A 反彈跨股績優股選拔與賣壓歸因 |
| **22:00 `finmind-rebound-ai`** | `REBOUND_STRATEGIC_LAYOUT` | AI #3：型態 A 長均線三階回檔低接與雙層籌碼分配（反彈版） |
| **Discord `/stock_ai`** | `STOCK_AI_CMD_DIAGNOSIS` | 即時單股完整體質診斷（無 `prompt`） |
| **Discord `/stock_ai`** | `STOCK_AI_CMD_QUERY` | 即時單股專題追問（有 `prompt`） |
| **Discord `/stock_ai`** | `STOCK_AI_CMD_COMPARE` | 即時多股橫向比較（多代號） |
| **Discord `/stock_ai`** | `STOCK_AI_CMD_TAXONOMY` | 即時指令觸發之細分產業分類補齊 |
| **Discord `/ai`** | `GENERAL_QA` | 萬用 AI 問答 |
| **08:15 `taishin-morning-brief`** | `MORNING_BRIEF` | 台新盤前開盤作戰晨報 |
| **22:45 `taishin-memory-sync`** | `THESIS_SYNC` | 台新盤後持股健診與建倉記憶歸因 |
| **共用新聞情報服務** | `NEWS_INTEL_MACRO` / `NEWS_INTEL_STOCK` | 免費版輕量模型國際總經／單股事實整理（供 `morning-brief`、`ai-pick`、`rebound`、`/stock_ai` 共用；由 `NEWS_INTEL_LOG_PROMPTS` 開關控管，預設 `true`） |

## Phase 3 微結構模組 (v5.7.0)
- 新增頂層模組 `quant/signal_audit_service.py`（SQLite `data/signal_audit.db` 的 `signal_audit_log` 審計表）。
- 掃描新增「近 20 日成交金額中位數 < 5,000 萬」流動性護欄；`macro_context.evaluate_market_regime_quota` 與 `taxonomy_service.compute_sector_breadth` 為待接入排程的模組。
- 詳見 `CHANGELOG.md` v5.7.0。
