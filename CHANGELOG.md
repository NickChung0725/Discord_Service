# Changelog — 個人智慧助理版本演進與修改紀錄

本文件記錄 `Discord_Service` 的所有重要功能迭代、架構升級與錯誤修正，方便隨時回顧「目前助理新增了哪些能力」。

---

## [v7.6.2] - 2026-12-23
中級模型升級 `gemini-helium` 相容識別防呆 × 獨立紅軍風控官思考等級參數化升級至 `MEDIUM`。

### 🔧 優化與修正
- **`gemini-helium` 思考等級識別防呆（[`services/ai_service.py`](/services/ai_service.py)、[`tests/test_ai_service.py`](/tests/test_ai_service.py)）**：
  - 擴充 `_model_uses_thinking_level()` 以識別無數字版本號之次世代元素命名模型（如 `gemini-helium` / `publishers/google/models/gemini-helium`），避免傳入舊版 `thinking_budget` 覆寫時誤送不相容之 `thinkingBudget` 參數；`VALID_VERTEX_THINKING_LEVELS` 同步納入 `XHIGH`。
- **獨立紅軍思考等級參數化並預設升級至 `MEDIUM`（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`.env.example`](/.env.example)、[`README.md`](/README.md)）**：
  - 解除紅軍（`run_red_team_challenge`）原寫死之 `thinking_level="LOW"`，改由環境變數 `AI_RED_TEAM_THINKING_LEVEL` 控制（預設 `MEDIUM`），強化 20 日逐日量價、高檔爆量換手與微結構破綻之反方壓力測試深度；`.env.example` 與本機／GCP VM `.env` 同步將 `AI_MODEL_MID` 預設切換為 `gemini-helium` 並統一變數格式與說明。

---

## [v7.6.1] - 2026-12-22
晨報實測四項數據與新聞萃取升級：上櫃融資缺值防覆寫與 5 日增減跳過缺值日 × 全站 RSI(14) 統一 Wilder EMA × 波段淨損益兩平價計入買進手續費與賣出稅費 × 總經新聞摘要擴充深度與原物料／跨資產區塊。

### 🔧 優化與修正
- **大盤融資缺值防呆與自動修復（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`tests/test_margin_features.py`](/tests/test_margin_features.py)）**：
  - 新增 `_parse_positive_margin()`、`_sanitize_margin_record()` 與 `_resolve_margin_window_base()`：單一市場抓取失敗或回傳 `<= 0` 時不再強轉 `0.0` 或覆寫 `market_margin_history.json` 既有合法餘額，亦不將單市餘額偽裝為兩市合計 `total_margin_yi`；次日官方帶回前日餘額時自動修補前一日單邊缺漏。
  - `build_market_daily_trend_block()` 對單邊 `<= 0` 或缺值列改標 `N/A` 並於單日／5 日差值計算跳過缺值日（防止邊界日切到缺值日導致 5 日融資假暴增）；`evaluate_market_regime()` 拆市顯示條件收緊為 `twse_yi > 0 and tpex_yi > 0`。
- **全站 `RSI(14)` 統一為 Wilder EMA 口徑（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py)）**：
  - 新增 `_compute_wilder_rsi14()`，將 `load_local_technical_context()`（持股技術快取）與 `compute_0050_technical_indicators()`（0050 每週定投觸發）原採用的 14 日簡單移動平均（SMA）統一改為與 `add_momentum_indicators()` 一致的 Wilder EMA（`ewm(alpha=1/14, adjust=False)`）。
  - `build_strategic_tech_and_chip_package()` 同步輸出 `rsi_14`，晨報持股區在有 `strategic_tech_pkg`（含除權息還原序列）時優先對齊同口徑數值，徹底消除快取與 5 日逐日表落差。
- **波段淨損益兩平價計入買進手續費與賣出稅費（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py)）**：
  - `compute_holding_waves_from_statements()` 買進累計成本 `running_cost` 計入對帳單實際 `fee`（缺值時以 `STANDARD_FEE_RATE` 估算），減碼損益計算不再重複扣除買進費；`wave_net_breakeven_price` 改按 `(running_cost - wave_realized_pnl) / (running_qty * (1 - STANDARD_FEE_RATE - tax_rate))`（個股 `0.3%`、ETF `0.1%`）換算真實淨保本賣價，修正未減碼時兩平價低於券商買入均價的矛盾，並維持 `wave_buy_log` 顯示原始成交單價不變。
- **近 48 小時國際總經新聞摘要擴充深度與原物料／跨資產欄位（[`services/news_intel_service.py`](/services/news_intel_service.py)、[`tests/test_news_intel_service.py`](/tests/test_news_intel_service.py)）**：
  - `fetch_macro_articles()` 單篇正文上限由 `900` 字放寬至 `1,400` 字，避免〈美股盤後〉等綜合總覽報導尾段指數與商品報價被截斷。
  - `MacroIntelAIOutput`、`MacroIntelCard`（向下相容舊快取）與 `render_macro_prompt_block()` 新增 `commodities_and_cross_asset`（`【原物料、能源與跨資產動向】`，0~3 條），並將其餘三區上限擴充為 `core_drivers` 3~5 條、`unresolved_risks` 3~4 條、`sector_impacts` 3~4 條，單條字數由 45 字放寬至 50~90 字；強化 `_MACRO_SYSTEM_INSTRUCTION` 要求拆解高密度盤後總覽並保留原油、美債、FedWatch 機率、央行利率、關鍵個股異動與非科技類股輪動等量化事實。
- **BigQuery `ai_prompt_logs` 自動擴充 `system_instruction` 第 15 欄與解析輸出（[`services/ai_service.py`](/services/ai_service.py)、[`scripts/parser_ai_prompt.py`](/scripts/parser_ai_prompt.py)、[`scripts/export_prompt_logs_to_csv.py`](/scripts/export_prompt_logs_to_csv.py)、[`tests/test_bq_ai_logging.py`](/tests/test_bq_ai_logging.py)）**：
  - `save_to_permanent_logs()` 新增 `system_instruction`（`NULLABLE STRING`，搭配既有 `ALLOW_FIELD_ADDITION` 自動擴表），`call_google_ai_structured()`、`ask_vertex_ai_with_meta()`、`_archive_online_call()` 與 `extract_prompt_log_record()` 全面透傳與萃取 `system_instruction`；`scripts/export_prompt_logs_to_csv.py` 同步納入匯出。
  - `scripts/parser_ai_prompt.py` 於每份匯出 `.md` 最上方（`PROMPT:` 之前）新增 `SYSTEM_INSTRUCTION:` 區塊（有內容則完整顯示，無則留空）。

---

## [v7.6.0] - 2026-12-17
新增完全隔離之「非對稱／高凸性獨立策略線」（Stage 1 MVP，0 AI Token）：核心幾何與 5 態無上限追蹤引擎 × 本地紙上複盤帳本 × 無未來函數回測與右側加碼消融實驗室。

### ✨ 新增功能
- **非對稱幾何與 5 態無上限追蹤核心（[`quant/asymmetry_engine.py`](/quant/asymmetry_engine.py)）**：
  - 整合 `early_radar` 三軌（`VCP_COIL` / `FUND_CHIP_ACCUM` / `STAGE1_TURNAROUND`）與 19:00 順勢訊號，採前置去重（先排除處置股、觀察中、持倉中與 10 日冷卻股）後依多軌共振 ➔ 停損窄度 ➔ 20 日 RS 確定性排序取每日 Top 5。
  - 實作雙模式凍結進場（潛伏型近 10 日高點樞紐突破 `T+1~T+5`、已表態型 `T+1` 開盤限價試單）、單一無矛盾硬停損 `SL_1 = clamp(low_10d * 0.995, 0.94 * plan, 0.975 * plan)`（且強制 `SL_1 < close_T`）、大盤三色燈動態風險縮放（綠 `1.0R` / 黃 `0.75R` / 紅 `0.5R` 且紅燈僅放行多軌共振或 `RS >= +5%`）。
  - 統一精簡 5 態狀態機（`PENDING -> EXPIRED | HALF -> TRAIL -> CLOSED`）：含盤中左尾硬停損（跳空開低以開盤價算、跌停鎖死自動順延至打開日）、10 交易日未摸 `+0.5R` 死錢停損、收盤確認 `+1R` 且站上 `17MA` 後次日開盤優先執行閉式右側加碼（防分母 `<= 0` 與 100% 總曝險／25% 單股上限裁切），以及取消固定 TP1/TP2 之無上限單向棘輪 `max(SL_prev, BE, MA45, PeakClose - 3*ATR14)`；並預留 `AsymmetryGatekeeperProtocol` 擴充介面。
- **獨立本地紙上複盤帳本與日報輸出（[`quant/asymmetry_ledger.py`](/quant/asymmetry_ledger.py)）**：
  - 建立實體隔離之 `data/asymmetry_ledger.sqlite3`（僅 `asymmetry_watchlist` 與 `asymmetry_paper_positions` 兩張表，以 `(strategy_id, stock_id, signal_date)` 唯一鍵確保冪等），支援漏跑逐日補填、停牌日凍結、除權息 `corporate_actions` 同步換算 `EX_DIV_ADJUST` 防假停損，以及每日 `daily/{date}_asymmetry_watchlist.{csv,json,md}` 與 `asymmetry/ledger_review.md` 純業務語意報表（純供自行複盤，絕不寫入 `signal_audit.db`／Sheets／公開網頁，亦不餵入任何 AI；支援選填獨立 Discord 頻道推播）。
- **無未來函數非對稱回測實驗室（[`quant/asymmetry_backtest.py`](/quant/asymmetry_backtest.py)）**：
  - 複用資料湖含下市股日線、`0.585%` 雙邊摩擦成本與共用 `classify_ma_regime_light()` 均線燈號純函式，輸出四節研究報告：各來源全訊號 R 分佈（含前 10% 右尾獲利佔比）、兩階右側加碼 vs 單筆 100% 不加碼消融、綠／黃／紅燈三層對照與 100% 總曝險模擬資金池淨值及最大回撤；資料湖交易日不足時友善提示不崩潰。
- **排程錯誤隔離掛接與獨立 CLI（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`finmind_scanner.json`](/finmind_scanner.json)）**：
  - `evaluate_market_regime()` 委派共用 `classify_ma_regime_light()` 確保實盤與回測均線燈號 100% 同口徑；19:00 `scan-all` 尾端新增 `enable_asymmetry_track` 錯誤隔離掛接（同步納入 30 日日報清理）；新增 `asymmetry-scan`、`asymmetry-backtest`、`asymmetry-review` 三支 CLI 與 10 個精簡設定鍵。
- **離線單元測試（[`tests/test_asymmetry_track.py`](/tests/test_asymmetry_track.py)）**：新增 11 項 100% 離線測試覆蓋均線燈號一致性、停損夾緊與除零防呆、跳空／跌停鎖死、加碼優先權與無上限棘輪、死錢停損、停牌凍結、帳本冪等與除權息換算、以及合成多月完整回測。

---

## [v7.5.1] - 2026-12-16
跨市場除權息還原全面補洞：美股／海外 ETF（EWT、TSM、NVDA）美東時區含息還原＋私人戰情頁除息標註＋台股資料湖補齊 TPEx 上櫃除權息前複權。

### 🔧 優化與修正
- **Yahoo Finance 除息還原漲跌幅與美東時區對齊（[`taishin/macro_context.py`](/taishin/macro_context.py)、[`tests/test_phase05_data_fixes.py`](/tests/test_phase05_data_fixes.py)）**：
  - `fetch_yahoo_quote_snapshot()` 請求 Yahoo v8 Chart API 新增 `events="div,split"`，新增 `_calc_dividend_adjusted_return()` 與 `_ts_to_market_date()`：除息日優先讀取 `events.dividends` 以 `((今日收盤 + 當日除息金額) - 昨日收盤) / 昨日收盤` 計算真實含息漲跌幅（無 `events.dividends` 時以 `indicators.adjclose` 自動備援），同時保留原始市價作為顯示收盤價。
  - 所有美股交易日與除息日鍵值改採 `America/New_York`（或 `meta.exchangeTimezoneName`），避免美東盤後跨 UTC 午夜導致除息日期錯位漏配；改採美東交易日優先比對當日 K 棒是否已入列（取代原 3% 價差猜測）。
  - 單日與近 3~5 日連續軌跡同步套用含息還原，並於除息日透明標註 `（除息 $X.XX 已還原）`／`除息$X.XX`。
- **私人戰情總部除息徽章連動（[`services/my_stock_publisher.py`](/services/my_stock_publisher.py)、[`web/private/index.html`](/web/private/index.html)）**：`us_indices` 補傳 `ex_dividend`，前端 `renderUsPill()` 於除息日顯示 `(除息)` 提示（向下相容舊 JSON）。
- **本地資料湖補齊 TPEx 上櫃除權息前複權（[`quant/market_lake.py`](/quant/market_lake.py)、[`tests/test_market_lake.py`](/tests/test_market_lake.py)）**：新增 `parse_tpex_exright()`（相容新版 `www/zh-tw/exright/dailyQry` `tables` 與舊版 `exDailyQ_result.php` `aaData` 備援），納入 `sync_corporate_actions_range()` 自動重算上櫃個股前複權價格，消除 19:00 資料湖快路徑掃描時上櫃股除息假跳空。
- **歷史審計校準備忘錄改為僅供自行複盤、預設不餵入 AI Prompt（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`quant/fundamental_config.py`](/quant/fundamental_config.py)、[`quant/ai_committee_schemas.py`](/quant/ai_committee_schemas.py)、[`finmind_scanner.json`](/finmind_scanner.json)、[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`.env.example`](/.env.example)、[`tests/test_ai_committee_v70.py`](/tests/test_ai_committee_v70.py)）**：
  - 新增 `should_inject_audit_calibration_memo()`（對應 `.env` `AI_INJECT_AUDIT_CALIBRATION_MEMO` 與 `finmind_scanner.json` `ai_inject_audit_calibration_memo`，皆預設 `false`），預設不再將過去 30 日勝率／踏空率備忘錄注入 Agent 3 紅軍與 Agent 4 CIO Prompt（`signal_audit.db`、`Signal_Audit_Log` 與戰情總部複盤紀錄維持正常寫入供投資人自行核對）。
  - 同步淨化紅軍與 CIO Prompt 模板及 Pydantic Schema 欄位說明，移除對「近 30 日校準統計」的預期描述，並將兩段 Prompt 的中文段號改為動態連續遞增避免缺號。

---

## [v7.5.0] - 2026-12-15
`/stock_ai` 升級完整投資委員會分析管線（支援單股與最多 6 檔橫向比較、預設 Vertex Batch API 與 `online_mode` 即時切換）並於戰情總部新增「🔍 自選健診」獨立頁籤。

### ✨ 新增功能
- **自選單股／多股完整投委會管線（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：新增 `load_custom_prices_dataframe()`（三層本地優先日線載入：資料湖 ➔ 最新 `prices.csv` ➔ FinMind）、`build_custom_candidates_frame()` 與 `run_custom_committee_pipeline()`，完整複用夜間四棒投委會（含專屬自選研究視角 `_QUALITY_LENS_CUSTOM`），並獨立以 `STOCK_AI_*` 任務前綴歸檔 BigQuery。
- **`/stock_ai` 極簡 3 參數與背景非同步推播（[`services/stock_ai_command.py`](/services/stock_ai_command.py)）**：移除 `prompt` 與 `tier`，保留 `symbol`（上限放寬至 6 檔）、`online_mode`（預設 `False` 走 Batch API 省 50%；`True` 走 Vertex Online 即時直出）與 `force_refresh`。改以背景 `asyncio.create_task` 執行並透過 Bot Token 驅動之 `channel.get_partial_message().edit()` 動態更新階段進度，徹底避開 Discord 15 分鐘 Webhook 逾時限制，完成後推播精簡 PK 決策快報與戰情頁按鈕。
- **戰情總部「自選健診」獨立頁籤與橫向比較表（[`services/portal_publisher.py`](/services/portal_publisher.py)、[`services/github_uploader.py`](/services/github_uploader.py)、[`web/index.html`](/web/index.html)）**：新增 `custom_reports/` 本地儲存、`data/custom_reports.json` 與 `data/custom/{run_id}.json` 打包及過期清理；`web/index.html` 新增「自選健診」主分頁（支援 `/?tab=custom&run=<run_id>` 深連結、近 30 日歷史切換、多股橫向比較總表、價位尺規、內嵌 K 線抽屜與「複製盤中複核包」），並打通搜尋框點擊 `/stock_ai` 紀錄直接跳轉至對應分析報告。

### 🔧 優化與修正
- **自選健診手機版蓋版修復與 Discord 行內連結格式修正（[`web/index.html`](/web/index.html)、[`services/stock_ai_command.py`](/services/stock_ai_command.py)）**：修正手機版（`<= 767px`）開啟「自選健診」頁籤時 `#customDetailPane` 預設展開全螢幕 `.detail-pane` 蓋住跨股比較總表與多股清單之問題，改為預設顯示總結論、橫向比較表與標的清單，點選標的後才開啟詳情並補上「‹ 返回清單」與「上一檔／下一檔」導覽列及 `Escape` 關閉；同步調整 Discord 快報行內連結將表情符號移至方括號外並加 `<...>` 避免 iOS 客戶端無法解析與產生多餘預覽框。
- **自選護欄與隱私隔離（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：自選模式放寬同產業雙閘門（Stage 2 `enforce_sector_cap_enabled=False` ＋ Stage 4 `enforce_cio_portfolio_constraints(..., enforce_sector_weight_cap=False)` 改軟提醒不歸零權重）、單股低於 70 分評級分流 `B_TIER_CAUTION` 並放行紅軍／CIO 審查、公開自選報告 `include_personal_exposure=False` 嚴格不載入個人台新庫存，且 `record_signal_audit=False` 絕不寫入官方榜單與 `signal_audit.db`。
- **測試**：更新 [`tests/test_stock_ai_command.py`](/tests/test_stock_ai_command.py) 並新增 [`tests/test_custom_committee_pipeline.py`](/tests/test_custom_committee_pipeline.py) 驗證離線管線、雙閘門放寬、個人曝險隔離、單股低分評級與戰情總部打包。

---

## [v7.4.4] - 2026-12-15
夜間投委會三項純 Python 補洞：補傳反彈初篩子型態、修復單股快速通道防禦評級分流、補印 Stage 1 表頭同業參考 PE。

### 🔧 優化與修正
- **紅軍與 CIO 補印當日反彈量化初篩子型態（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：新增 `_format_rebound_subtype_line()`，於長均線反彈模式之標的資料卡補印當日客觀初篩型態（`當日回踩長均線止穩 (REBOUND_TOUCH_HOLD)` 或 `W底左腳已成・反彈遇壓待右腳回測預掛 (W_BOTTOM_PULLBACK_SETUP)`）與量化防守均線距收盤乖離，零新增 Prompt 規則且無跨日狀態耦合。
- **單股快速通道防禦股評級分流修復（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：新增 `_resolve_single_fastpath_quality_grade()`，修正單股通過門檻（`70 <= score < 82`）時一律硬寫 `A_TIER_GROWTH` 之 Bug，對金融金控、`穩健價值與高息股` 與長線價值標的正確分流至 `A_TIER_DEFENSIVE`。
- **Stage 1 產業表頭補印同業參考 PE（[`quant/taxonomy_service.py`](/quant/taxonomy_service.py)）**：`format_stage1_taxonomy_header()` 補印合法範圍內之 `peer_avg_pe`（`同業參考PE：{x}x`），使 Stage 1 歷史／同業 PE 定錨在欠缺 `hist_pe_range` 時仍可完整運作。
- **測試**：於 [`tests/test_rebound_v6.py`](/tests/test_rebound_v6.py) 補齊單股快速通道防禦評級、反彈子型態交棒紅軍／CIO 與表頭 `peer_avg_pe` 離線單元測試。

---

## [v7.4.3] - 2026-12-15
實盤晨報回饋階段 1 修正：期貨淨空單方向修正、防賣飛嚴格 4/4、各價位獨立 R/R、盤後新聞時戳防誤判與 Prompt 校準。

### ✨ 新增功能
- **各價位獨立投報比 (`compute_per_price_rr_summary`)（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：於盤前昨夜新星交棒卡中，由 Python 直接計算並印出每個進場批次與 `chase_limit_price` 對應 `TP1`／`SL` 的獨立 R/R（低於 `1.3` 自動加註 `⚠️<1.3`）。
- **新聞發布時段標記與盤後防誤判（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`services/news_intel_service.py`](/services/news_intel_service.py)）**：`stock_card_to_alignable_items()` 改優先保留含時分之 `pub_date`；`align_news_with_price_action()` 依發布時間自動標記 `盤前／盤中／盤後`，盤後（`>= 13:30`）新聞嚴格對齊次一交易日 K 線，尚未開盤則標註 `【🕒 盤後發布：待次日開盤驗證量價】`，消除盤後新聞誤判盤中量價。

### 🔧 優化與修正
- **外資台指期淨空單單日增減正負號修正（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)）**：修正 `build_market_structure_summary_lines()` 顯示淨空單時未將有號日變動變號之 Bug，改為 `short_chg = -c_oi` 並明寫中文方向詞（`單日空單 -4,721 口／回補` vs `單日空單 +2,400 口／加空`；淨多單亦明寫 `加多／減多`）。
- **防賣飛豁免改嚴為 4/4 並移除零股股數微管理（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`taishin/taishin_config.py`](/taishin/taishin_config.py)）**：`compute_anti_early_exit_profile()` 由 `>= 3/4` 收緊為嚴格 `== 4/4` 以對齊憲法；晨報持股提示改為結構定性與鎖利比例（1/3 或 50%~100%），不再代算盤中零股股數。
- **憲法動態總曝險指引與 Stage 1 歷史 PE 優先校準（[`taishin/taishin_config.py`](/taishin/taishin_config.py)、[`quant/fundamental_config.py`](/quant/fundamental_config.py)）**：移除晨報憲法殘留之靜態 `🔴紅燈 <= 25%` 範例改指向標頭動態總持倉上限，並明定不得僅因同產業重疊拒絕給出合理進場價位；Stage 1 估值倍數改優先採用個股「近一年真實 PE 區間」與同業 PE 定錨，解除靜態 `10~15x` 上限死鎖。
- **ZigZag 未確認段四象限文案中性化（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)）**：將「現正回測右腳／現正反彈推升」等文案統一改為 `下行尋底中，暫定低點`、`破底下探中，暫定低點`、`反彈上行中，暫定高點`、`創高推進中，暫定高點`，避免將未確認極值誤解為已成形支撐或壓力。
- **測試**：擴充 [`tests/test_market_zigzag.py`](/tests/test_market_zigzag.py) 覆蓋上述全數情境。

---

## [v7.4.2] - 2026-12-14
台股大盤中長期結構卡升級：新增近 120 日計算／近 5 轉折截斷自適應 ZigZag 波段轉折與道氏結構判定（僅 +2 行）。

### ✨ 新增功能
- **大盤自適應 ZigZag 波段轉折與道氏結構判定（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`tests/test_market_zigzag.py`](/tests/test_market_zigzag.py)）**：
  - 新增 `_format_twd_turnover()`、`_fmt_zigzag_price()`、`compute_market_zigzag_structure()` 與 `format_market_zigzag_lines()`，採「**計算拉長（近 120 交易日）、輸出截斷（最近 5 個已確認轉折＋進行中末段）**」策略，以 `min(12%, max(4%, 2.5 × ATR14 / Close))` 自適應門檻過濾劇烈洗盤雜訊且防單日寬幅反轉棒（Outside Bar）同日雙切換。
  - 明確區分已鎖定波段轉折（含關鍵腳位成交額與 RSI）與末段「未確認」進行中極值，自動判定道氏 5 態（多頭 `HH+HL`、空頭 `LH+LL`、收斂整理 `LH+HL`、擴張震盪 `HH+LL`、轉折不足降級）、翻多／轉空頸線與破底警戒線、即時越線感知（區分收盤跌破與盤中破底翻）及量縮／RSI 背離偵測。
  - 直接串入 `build_market_structure_summary_lines()`，僅增加 2 行文字即零額外 API 同步賦能產業研究總監、獨立紅軍風控官、CIO 與盤前終審官（個股資料卡維持現有 POC／爆量紅 K／VWAP 規格不加 ZigZag）。

---

## [v7.4.1] - 2026-12-14
早晨作戰大盤融資摘要文案正名。

### 🔧 優化與修正
- **上市櫃總融資用語對齊（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`tests/test_margin_features.py`](/tests/test_margin_features.py)）**：將 `evaluate_market_regime()` 與 `build_market_structure_summary_lines()` 中指稱「上市＋上櫃合計」的 fallback 文案 `大盤融資` 改為 `上市櫃總融資`，並於 `fetch_or_load_market_regime()` 與 `load_local_technical_context()` 載入舊快取時自動正規化 `💳 大盤融資 ` ➔ `💳 上市櫃總融資 `，避免與純上市融資混淆。

---

## [v7.4.0] - 2026-12-13
公開與私人戰情總部：訊號模擬追蹤的資訊透明度改版。

### ✨ 新增功能
- **模擬追蹤聲明（[`web/index.html`](/web/index.html)）**：導覽列下方常駐提示條（手機全螢幕詳情亦顯示）；日期頁範圍說明。
- **目前追蹤中**：`manifest.json` 新增 `active_signals`（尚未結案之嚴選訊號），個股分頁提供折疊彙總表並連回推薦日（[`services/portal_publisher.py`](/services/portal_publisher.py)）。
- **訊號編號** `signal_id`（`YYYYMMDD-代號`，同日跨策略重複時加流水號）、**晉升標記** `promoted_from_date`（回看 10 個交易日）、**進場方式** `predicted_plan.entry_mode`、固定**策略名稱**（順勢突破、長均線反彈；畫面不顯示代號與版本號）。
- **報價基準日**：`signal_audit_log` 新增 `latest_price_date` 欄位，現價標示收盤日（[`quant/signal_audit_service.py`](/quant/signal_audit_service.py)）。
- **說明**：統計口徑（獨立訊號筆數、不去重）、評分用途、名單定義與名詞短註。
- **私人戰情總部比照辦理（[`web/private/index.html`](/web/private/index.html)）**：新星區標示「尚未實際下單」（持股區為真實部位，不加模擬聲明）、固定策略名稱、訊號編號、進場方式、現價收盤日、觀察名單晉升標記（[`services/my_stock_publisher.py`](/services/my_stock_publisher.py) 新增 `promoted_from_date`）與名詞短註。

### 🔧 優化與修正
- 狀態詞改為「模擬持有追蹤中／模擬掛單未觸發／追蹤結案」；觀察名單與未成交標的不再顯示「持有觀察中」。
- 方法說明不再寫死三批 30/40/30。
- 私人頁畫面上的內部代號（進場劇本代碼、國際風向代碼）改為中文；「投委會」統一為「投資委員會」。
- **測試**：[`tests/test_v62_step3_portal_publisher.py`](/tests/test_v62_step3_portal_publisher.py)、[`tests/test_my_stock_publisher.py`](/tests/test_my_stock_publisher.py)。

---

## [v7.3.0] - 2026-12-13
戰情總部改版（個股優先），分步驟上線。

### ✨ 步驟 5 — 公開頁深色模式與弱網路體驗
- **深色模式（[`web/index.html`](/web/index.html)）**：跟隨系統設定。
- **載入**：以骨架畫面取代「載入中」文字。
- **離線暫存**：以 Cache Storage 保留上次讀到的資料；網路回應超過 0.6 秒或失敗時先顯示並標示「離線資料」，連線恢復後自動更新。
- **修正**：大盤「紅燈」標籤在深色模式下的底色；均線階梯在電腦版的比例。
- **文件**：[`README.md`](/README.md) 的公開頁與私人頁畫面說明。

### ✨ 步驟 4 — 私人頁改為「今日要動作」優先
- **頂部固定列（[`web/private/index.html`](/web/private/index.html)）**：總經條縮成一顆燈號／倉位標籤（點開才展開）；跳空模擬或試撮覆寫中固定顯示提示，點一下即清除。
- **個股作戰**：4 張指標卡縮成摘要條（市值、未實現、波段市值、今日上限，不在前端推算曝險百分比）；行動清單在 P2 後新增「新星可進場」組，非綠燈日附晨報總曝險指示；本週 0050 低點觸發且未買進時於清單上方提示。
- **版面**：新增「盤勢與 0050」畫面；本年已實現、勝率、族群集中度移至「績效與風控」；跳空試算收進持股總表工具列；其餘新星收在持股表下方。手機底部分頁改為行動／持股／新星／更多。
- **個股抽屜**：上一檔／下一檔與左右滑；新星也可開啟；返回鍵只關閉抽屜，歷史紀錄與網址不含股票代號。

### ✨ 步驟 3 — 轉燈條件、適用日、價格階梯與績效說明
- **大盤燈號（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)）**：`evaluate_market_regime()` 回傳值新增 `ma17_up`、`ma45_down`。
- **發布資料（[`services/portal_publisher.py`](/services/portal_publisher.py)）**：`market_overview.metrics` 帶入均線方向；每日 JSON 新增 `applies_to_date`／`applies_to_estimated`（資料湖有後續交易日時直接採用，最新一日以下一個平日推估）；`manifest.json` 新增 `date_lights`。
- **公開頁（[`web/index.html`](/web/index.html)）**：日期選單燈號圓點、轉燈條件、均線價格階梯、倉位兩層說明；績效分「近 30 日／週統計／各策略」，指標附 ⓘ 說明，累計曲線加 Y 軸刻度與點擊提示。舊日期缺欄位時略過轉燈條件。
- **測試**：[`tests/test_v62_step3_portal_publisher.py`](/tests/test_v62_step3_portal_publisher.py)、[`tests/test_finmind_stock_scanner.py`](/tests/test_finmind_stock_scanner.py)。

### ✨ 步驟 2 — 公開頁單一清單 × 個股詳情
- **單一清單（[`web/index.html`](/web/index.html)）**：原本四個並列分頁改為「全部／各策略」篩選標籤，依「嚴選 → 等待審計 → 觀察 → 避開」分組，組內先策略、再分數；避開預設收合（手機上有嚴選時觀察也收合），0 檔嚴選另有說明列。
- **個股詳情**：≥1024px 左清單右詳情；768–1023px 於清單內展開；手機全螢幕詳情。分頁為計畫／AI 理由／對答案／K 線財報（電腦版嵌入），上一檔／下一檔、左右滑、手機長按價位複製。
- **網址與返回鍵**：`#stock=代號` 深層連結、`&s=rebound` 策略篩選；返回鍵只關閉詳情或戰情室抽屜，深層連結進入時先補一筆清單頁。
- **鍵盤**：`/` 搜尋、← → 切交易日、↑ ↓ 切個股（電腦版）、Esc 關閉。
- **搜尋**：點上榜紀錄直接打開該日該股詳情，並顯示近 30 日上榜次數。
- **歷史日期**：清單列顯示「計畫 → 結果」。

### ✨ 步驟 1 — 公開頁改為「個股優先」四分頁
- **分頁（[`web/index.html`](/web/index.html)）**：個股（預設）／盤勢／績效／方法，網址以 `#market`、`#perf`、`#method` 直接開啟；手機為底部分頁列，含 `role="tablist"` 無障礙屬性。
- **情境標籤**：首屏大卡縮成固定頁首的「燈號 · 倉位上限」標籤，點開為摘要面板（手機由底部拉起），完整內容移至盤勢分頁。
- **防守提示**：非綠燈日於清單頂部與個股建議權重旁固定顯示總倉位上限。
- **信任資訊**：個股分頁保留近 30 日績效一行與免責一行，完整聲明在方法分頁；資料來源表移至盤勢分頁。
- **分享預覽**：加入固定的站台簡介（`description`／Open Graph）。

### 🔧 步驟 0 — 兩頁顏色語意統一
- **公開頁（[`web/index.html`](/web/index.html)）**：改用台股慣例「紅漲綠跌」，漲跌百分比固定帶 ▲▼（原本為「綠＝有利、紅＝風險」，與私人頁相反，容易誤判）。跌破均線、融資警示、停損、失效條件、避開、錯殺等警戒一律改為琥珀色標籤加圖示，不再借用紅綠。
- **私人頁（[`web/private/index.html`](/web/private/index.html)）**：漲跌百分比與損益金額補上 ▲▼；距停損、族群超限、高相關等警戒改用琥珀色。

---

## [v7.2.2] - 2026-12-11
### ✨ 新增功能 — 公開戰情總部「📋 複製盤中複核包」

- **用途**：盤中猶豫是否照計畫執行時，一鍵複製該檔夜間原定計畫＋固定中立提問範本，貼到外部對話 AI（如自有訂閱之網頁版）並附上即時盤中截圖複核，不新增系統 AI 呼叫與盤中報價來源。
- **前端（[`web/index.html`](/web/index.html)）**：每張嚴選卡片新增 `📋 複製盤中複核包` 按鈕（`buildIntradayReviewPack()`；`navigator.clipboard` 失敗時退回 `execCommand`）。範本僅允許「維持計畫／減碼／取消未成交掛單／依停損出場」四選一，明文禁止加碼、追價、提高掛單價與下移停損；截圖無法判讀時須寫「無法判讀」；未觸及任何預設條件之單純波動應判維持計畫。計畫錨點含推薦日收盤、追高上限、分批價位與權重、TP1／TP2 與依據、停損與依據、進場理由、失效條件、隔夜否決條件、投資委員會辯證摘要（各欄截斷，全文約 600～1,500 字）及推薦後至今之成交狀態；末段保留「我的補充」供手動貼上盤前終審結論與實際成交。
- **資料（[`services/portal_publisher.py`](/services/portal_publisher.py)）**：嚴選個股 `details` 新增 `sl_basis`、`tp1_basis`、`overnight_contract`（`format_overnight_contract_conditions()`，經 `sanitize_public_text()`）。盤前終審結論可能含個人資金與持股脈絡，刻意不進入公開 JSON。
- **測試**：[`tests/test_exposure_caps_and_overnight_contract.py`](/tests/test_exposure_caps_and_overnight_contract.py) 新增公開欄位與「只准減、不准加」範本斷言。

---

## [v7.2.1] - 2026-12-11
### 🔧 優化與修正 — 倉位上限改由程式確定性執行 × 隔夜契約結構化（僅記錄） × 推翻前提寫入持股記憶

#### 1. 燈號倉位上限單一數值來源與確定性執行
- **單一來源（[`quant/ai_committee_schemas.py`](/quant/ai_committee_schemas.py)）**：新增 `regime_exposure_caps()`／`parse_exposure_cap_pct()`，總曝險取系統燈號×融資 `recommended_max_exposure_pct` 之區間上緣（紅燈＋融資斷頭宣洩 `35% ~ 50%` → 50；紅燈＋散戶凹單 `<= 25%` → 25），缺融資資料退回紅 25／黃 50／綠 80；同產業上限維持紅 15／黃 30／綠 50。淘汰盤前 25/55/100 舊表與私人戰情室預設 60（[`services/my_stock_publisher.py`](/services/my_stock_publisher.py)）。
- **夜間（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：新增 `resolve_effective_total_exposure_pct()`，首席投資長自填之 `recommended_total_exposure_pct` 與系統上限取小（未填則採系統上限），決策新增 `exposure_guard_note`；`enforce_cio_portfolio_constraints()` 改讀共用產業上限。
- **盤前跨池（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`taishin/taishin_config.py`](/taishin/taishin_config.py)）**：決策錨點總表每檔新星新增「跨池優先序」，抽取 schema 新增 `priority_rank`；新增 `enforce_cross_pool_exposure_caps()` 於終審後合併順勢＋反彈兩池，依 AI 優先序（缺值退回夜間權重）由後往前裁減同標準產業合計與總曝險（有可用現金時扣除現有波段水位），歸零轉 `SKIP_FULL_EXPOSURE` 移出票匣，Discord 晨報附裁減說明。

#### 2. 隔夜傳導契約結構化（本階段僅記錄，不改盤前 AI 裁決規則）
- **Schema（[`quant/ai_committee_schemas.py`](/quant/ai_committee_schemas.py)）**：`watch_factors` 限定 10 項監測指標；`veto_trigger_hint` 改為 `veto_triggers: [{factor, op, threshold}]`（任一成立即觸發；VIX／TNX／DXY／USDTWD 比水位，其餘比單日漲跌 %）與選填 `news_condition`；舊文字 hint 仍可顯示。
- **判定與旗標**：新增 `evaluate_overnight_contract()`（未監測指標或缺資料自動略過）與 `format_overnight_contract_conditions()`；`normalize_and_guard_pick_verdicts()` 於契約觸發、AI 原始裁決仍為 `EXECUTE`／`NO_CHASE_HIGH` 且未被分流閘門降檔時標記 `override=True`（不改裁決），並寫入晨報狀態 JSON 與 `signal_audit_log.morning_override`（[`quant/signal_audit_service.py`](/quant/signal_audit_service.py)）。
- **Prompt 精簡（[`quant/fundamental_config.py`](/quant/fundamental_config.py)）**：順勢與反彈首席投資長 prompt 以結構化欄位說明取代冗長之 10 項指標清單。

#### 3. 推翻前提寫入持股記憶
- `reconcile_position_memory()` 建卡時，若對應晨報裁決 `override=True`，將裁決依據附加於不覆寫之 `invalidation_rule`（「盤前推翻隔夜契約之前提」），每日追蹤以「當時設定失效紅線」逐日檢驗，不再因戰略日記滾動而遺失。

#### 4. 測試
- 新增 [`tests/test_exposure_caps_and_overnight_contract.py`](/tests/test_exposure_caps_and_overnight_contract.py)（上限解析與退回、夜間調降、跨池依優先序裁減、契約判定、`override` 排除分流閘門降檔、稽核欄位、記憶卡前提）；更新 [`tests/test_rebound_v6.py`](/tests/test_rebound_v6.py) 紅燈總曝險斷言與 [`tests/test_stage1_dual_morning_brief.py`](/tests/test_stage1_dual_morning_brief.py) 結構化契約。

---

## [v7.2.0] - 2026-12-11
### ✨ 新增功能 & 🔧 優化與修正 — 結構數據校準 × 夜間／晨間 10 日大盤結構卡統一 × Taxonomy 2.0 × 停用日常個股新聞改接法說摘要 × 組合確定性風控護欄

#### 1. 第一階段：技術微結構公式與大盤／市場寬度／營收即時性修復
- **公式與標籤校準（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)）**：
  - 修正 R2 反彈候選 `potential_return_pct` 分母為 `room_from_close_pct`（基準改用最近收盤價而非預掛買點）。
  - 修正 `compute_rebound_trade_setup` 支撐#1 為嚴格過濾低於現價均線（`<= close_t * 1.005`），未命中時誠實標示為「現價／短線整數關卡」。
  - `w60_for_bull` 補註「⚠️曾收盤跌破後站回（支撐效力減弱）」；`_classify_candle_shadow` 優先偵測漲停／跌停 (`pct_chg`)，避免誤標為避雷針或破線。
  - `fundamental_analyzer.py` 修正 `17MA與45MA差距` 分母為 `ma45_f`（對齊負乖離口徑）。
- **晨間／夜間統一 10 日大盤結構卡、上市／上櫃融資拆分與市場寬度（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`quant/market_lake.py`](/quant/market_lake.py)、[`taishin/macro_context.py`](/taishin/macro_context.py)、[`taishin/taishin_config.py`](/taishin/taishin_config.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  - 新增 `build_market_structure_summary_lines()` 與 `build_market_daily_trend_block()` 4 行中長期結構卡，於夜間選股與 `07:30 morning-brief` 統一提供**近 10 交易日**台股雙指數、市場寬度（`get_market_breadth_snapshot()` 排除 `00%` ETF 計算上市／上櫃漲跌與漲跌停家數）、上市／上櫃拆分融資（90 日歷史保留、單日增減／`上櫃單日(億)` 與高點回落 %）及有符號外資台指期淨未平倉（`fetch_foreign_tx_futures_net_oi()`，並於 `run_rebound_pipeline()` 與 `RegimeRouter.fetch_live_dual_regime()` 消弭重複查詢），並保留 `daily_trend_block_5d` 別名向後相容。
- **MOPS OpenAPI 月營收 2 小時記憶體疊加（[`quant/fundamental_cache.py`](/quant/fundamental_cache.py)）**：
  - 新增 `_fetch_mops_monthly_revenue_rows()` 與 `_get_mops_monthly_revenue_for_stock()`（失敗空結果冷卻 10 分鐘），於 `_stitch_monthly_revenue()` 優先以官方實績覆蓋 `yoy_pct`／`mom_pct`（解決公告空窗與更正延遲）。

#### 1.5 二次複審修正（價格抽取、法說偵測、金融股／產業碼誤判、盤前官方重訊）
- **🔴 法說抓取函式名稱錯誤（[`services/news_intel_service.py`](/services/news_intel_service.py)）**：`fetch_earnings_call_articles()` 原呼叫不存在之 `_fetch_cnyes_stock_list`／`_fetch_yahoo_stock_rss`（NameError 被例外吞掉，法說摘要實際從未抓到），改為 `_fetch_cnyes_stock_raw`／`_fetch_yahoo_stock_rss_raw`；鉅亨列表每頁上限 30 筆，新增 `max_pages` 分頁回溯（法說抓取最多 4 頁）；純開會通知過濾補上「本公司受邀參加」寫法。
- **新法說偵測（護欄 D）**：`has_newer_stock_intel_event(probe_network=True, stock_name=...)` 於法說快取逾 1 天時，以與法說抓取共用之 `_filter_earnings_call_items()` 僅比對標題（不抓內文、不呼叫 AI，含股名比對與開會通知過濾）；命中時作廢 `earnings_call_{sid}.json`，重審時重新濃縮新法說。AI 失敗之 `fallback_excerpt` 快取改為 6 小時。
- **盤前官方重訊（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：新增輕量 `fetch_overnight_mops_filings()`（單次 Yahoo RSS、僅 `substantive_mops`、不抓內文／不寫快取）取代完整 `get_stock_intel()`；`_hydrate()` 保留 `_kind`／`_is_risk`。
- **🔴 `enrich_with_taxonomy()` 中斷（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：修正無效之 `result.at[idx].get(...)`（TypeError 會使後續所有股票產業欄位留空），補寫 `canonical_sector_key`；`enforce_cio_portfolio_constraints()` 重算產業碼時補傳 `ic_chain_tags`。
- **停損／進場價格抽取（[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)）**：`_NON_PRICE_TOKEN_RE` 改用非英數 lookbehind（中文緊貼「189MA」「20天」不再漏清）；`_extract_twd_prices_from_text()` 支援千分位、排除天／批／根等單位、日期與年度季別（2026-Q3）、`10-20%` 區間與 PE／RSI／EPS 指標數字，並優先只取緊鄰「元」或價格區間之錨定數字。
- **金融股／標準產業碼（[`quant/taxonomy_service.py`](/quant/taxonomy_service.py)）**：新增共用 `strip_non_financial_terms()`（保險絲／金融科技／銀行核心系統等），`is_financial_entity()` 與 `normalize_canonical_sector()` 共用；28 開頭須核對官方產業別；獨立 `IP` 僅於半導體語境歸 IC設計（排除遊戲 IP、IP Cam）；電源管理IC／航空零組件／電信設備改用精確關鍵字；`ic_chain_tags` JSON 字串改經 `_parse_str_list` 解析。
- **追價上限（[`quant/ai_committee_schemas.py`](/quant/ai_committee_schemas.py)）**：新增 `floor_tw_tick()`，R/R 鎖低改無條件捨去 tick。
- **回歸測試（[`tests/test_review1211_fixes.py`](/tests/test_review1211_fixes.py)）**：以 `patch.object` 依真實函式名替換最底層抓取，函式名錯誤會直接失敗而非被吞掉。

#### 2. 第二階段：Taxonomy 2.0 產業定錨 × 移除日常個股新聞改接 14 天法說摘要 × 金融股規則對齊
- **Taxonomy 2.0 升級（[`quant/taxonomy_service.py`](/quant/taxonomy_service.py)、[`quant/fundamental_config.py`](/quant/fundamental_config.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  - 串接 TPEx 官方產業鏈（`fetch_tpex_industry_chain()`）與 MoneyDJ 產品營收比重／歷史與同業本益比（`fetch_moneydj_revenue_mix()`），`SHEET_SCHEMAS["08_Stock_Taxonomy"]` 同步擴充 `canonical_sector_key`、`revenue_mix`、`ic_chain_tags`、`hist_pe_range`、`peer_avg_pe` 五欄（支援既有快取低頻靜態回補與紅軍／CIO 資料卡顯示）；`normalize_canonical_sector()` 支援比對 `ic_chain_tags` 與 `60xx` 券商；`compute_fundamental_features()` 當本地同業 `< 3` 檔時優先退回 MoneyDJ 真實 `peer_avg_pe`。
- **全面移除日常個股新聞搜尋，僅保留晨間美股總經新聞與 14 天法說摘要快取（[`services/news_intel_service.py`](/services/news_intel_service.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)）**：
  - 切斷夜間選股與晨間庫存／新星之日常個股新聞搜尋與新聞／量價對齊雜訊（晨報對無新聞標的略過新聞標題列），僅保留晨間美股總經新聞；新增 `get_earnings_call_intel()`（14 天法說會摘要快取＋7 天無紀錄負向快取，鉅亨回溯擴至 60 篇）與 `render_earnings_call_stage1_block()`／`render_earnings_call_red_team_block()` 支援 Stage 1 與獨立紅軍風控，並讓 Stage 1 護欄 D `has_newer_stock_intel_event()` 同步監看 `earnings_call_{sid}.json`；同步修復行事曆主旨／公司名精準匹配、保留 `HH:MM` 時間與 `[盤後發布，尚未反映於今日 K 線]` 標記。
- **金融股全鏈路規則對齊、資產負債跳升告警與被動 ETF 籌碼提示（[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)）**：
  - 抽出共用 `is_financial_entity()`，在 Stage 1 與 Stage 2 統一免除金融金控製造業 FCF 與 `20x PE` 硬性門檻（改標 `FINANCIAL_PROFITABILITY`／`FINANCIAL_DIVIDEND_CASHFLOW` 並改用歷史本益比區間與 `BVPS/PB`），新增季增 `>30%` 負債／合約負債跳升警示及被動 ETF 對作籌碼標註。

#### 3. 第三階段：Prompt 契約精煉 × 確定性後置風控護欄 × 單元測試驗證
- **Prompt 與 Schema 契約對齊（[`quant/fundamental_config.py`](/quant/fundamental_config.py)、[`quant/ai_committee_schemas.py`](/quant/ai_committee_schemas.py)）**：
  - 對齊 Stage 1 資產負債異動檢核／`close > 3MA` 條件／免除金融股 PE 天花板、Stage 2 金融股與防守型分級、以及 CIO 單層主動波段資金池唯一口徑與禁止於 `LIMIT_PULLBACK` 混入收盤／尾盤觸發條件。
- **Python 確定性後置驗證護欄（[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)、[`quant/ai_committee_schemas.py`](/quant/ai_committee_schemas.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：
  - Stage 1 `sanitize_stage1_json()` 新增估值帶直接抄寫均線偵測、停損與進場區間重疊修正及 Markdown 程式碼區塊剝離。
  - CIO 層 `validate_and_normalize_cio_plan()` 新增 `chase_limit_price` 自動依 R/R 底線夾緊與第 1 批獨立 R/R 警告；`enforce_cio_portfolio_constraints()` 實施紅／黃／綠燈單一標準產業曝險上限（15%／30%／50%）與總權重 `<= recommended_total_exposure_pct` 強制總控（並於降載歸零後同步 `audit_records` 且重新排序 `rank`）。
- **回歸測試覆蓋（[`tests/test_review1210_upgrades.py`](/tests/test_review1210_upgrades.py)、[`tests/test_stage_guards.py`](/tests/test_stage_guards.py)、[`tests/test_rebound_v6.py`](/tests/test_rebound_v6.py)）**：
  - 新增升級單元測試涵蓋技術公式修正、10 日大盤結構與市場寬度、`上櫃單日(億)` 表格、Taxonomy 2.0 Schema／解析／回補／標準產業正規化、`peer_avg_pe` 備援、法說會 14 天／負向快取與護欄 D、MOPS 負向冷卻、金融股規則與三大確定性後置護欄／再排序。

---

## [v7.1.2] - 2026-12-10
### ✨ 新增功能 & 🔧 優化與修正 — 19:00 雙軌清單一次落盤 × 21:15 夜間 AI 循序接棒（保留獨立執行）
* **19:00 `scan-all` 接續產出型態 A 反彈量化清單（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`finmind_scanner.json`](/finmind_scanner.json)）**：
  * `finmind_scanner.json` 新增 `"enable_rebound_in_scan_all": true`；`scan_configured_universe()` 於產出 `prices.csv` 與 `alignment_signals.csv` 後立即以 0 額外 FinMind 額度執行 `scan_rebound_from_prices()`，寫出 `daily/{date}_rebound_signals.csv` 與 `rebound_failures.csv`（具備錯誤隔離，反彈失敗不影響多頭主流程）。
  * 同步將反彈標的納入 Stage 3 `08_Stock_Taxonomy` 補齊、初版同步寫入 `Rebound_Watchlist`、隨同單次 `publish_portal_data()` 一次亮出兩策略待審計分頁，並於多頭快報後推播型態 A 反彈清單卡片至 `ALIGNMENT_SIGNALS_CHANNEL_ID`。
* **夜間 AI 21:15 循序接棒（`analyze-all`）與預計算清單沿用（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)）**：
  * `run_rebound_pipeline()` 預設優先讀取 19:00 已產出之 `{date}_rebound_signals.csv`（免重複重掃），並於沿用模式自動略過重複的純量化清單 Discord 推播與無 AI 時的重複寫表（AI 啟動後仍完整回寫 `Rebound_Watchlist`、更新戰情總部並推播 AI 嚴選報告）；同時保留 `--rescan` 與 `--post-scan-list` 參數支援強制重掃與重發。
  * 新增 `run_nightly_ai_from_cli()` 與 CLI 子命令 `analyze-all`（支援 `--skip-alignment`、`--skip-rebound`、`--rescan-rebound`、`--post-rebound-scan-list` 等），先執行順勢突破 AI 嚴選，完成後自動接跑型態 A 反彈 AI 嚴選（兩者錯誤隔離，順勢異常仍不阻斷反彈）。
  * 保留獨立 CLI `analyze-alignment`、`analyze-rebound` 與 [`deploy/finmind-rebound-ai.service`](/deploy/finmind-rebound-ai.service) 供隨時單獨執行。
* **排程整併（[`deploy/finmind-ai-pick.timer`](/deploy/finmind-ai-pick.timer)、[`deploy/finmind-ai-pick.service`](/deploy/finmind-ai-pick.service)）**：
  * `finmind-ai-pick.timer` 改為週一至週五 **21:15**（避開 TWSE/FinMind ~21:00 融資更新空窗並徹底消除舊 21:30/22:00 Vertex Batch 撞車）；`finmind-ai-pick.service` 改執行 `analyze-all`；退役並移除 `deploy/finmind-rebound-ai.timer`。
* **單元測試與文件同步（[`tests/test_finmind_stock_scanner.py`](/tests/test_finmind_stock_scanner.py)、[`tests/test_rebound_v6.py`](/tests/test_rebound_v6.py)、[`README.md`](/README.md)、[`discord_service_sasd.md`](/discord_service_sasd.md)）**：
  * 新增測試驗證 19:00 雙清單落盤與錯誤隔離、`run_rebound_pipeline()` 沿用預計算 CSV 與略過重複清單推播、`run_nightly_ai_from_cli()` 循序接棒與錯誤隔離，以及 `analyze-all` / `analyze-alignment` / `analyze-rebound` CLI 解析。

---

## [v7.1.1] - 2026-12-10
### 🔧 優化與修正 — 實戰全鏈路 Review 修復：真 189MA 年線對齊 × 量價支撐/套牢自動分流 × 金融股審計分流 × 隔夜契約對齊與盤前零重跑
* **根治 `189MA` 雙重失真（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：
  * `evaluate_market_regime()` 與 `backfill_market_regime_ma189()` 改為優先保留 6 個月截留版 `prices.csv` 內已預計算之真實 `MA189` 欄位（不再被 `add_moving_averages(min_periods=189)` 洗成 `NaN` 導致夜間仍顯示 `189MA 資料不足`），同時於 `--dump-prompt-only` 補齊回填。
  * `taishin_portfolio_service.py` 計算 `tech_map` 各股與大盤 `ma3/17/45/117/189` 時優先取用 `prices.csv` 既有非空均線欄位，徹底消除晨報標頭把 120 日均線誤當 `189MA`（與逐日表相差 2,230 點）以及全持股 `ma189` 失真的問題。
* **量價結構定位器語意分流、防重疊與低 Beta 解耦（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)）**：
  * 60 日分價量下檔節點新增 `< 5%` 門檻，佔比不足時標示 `⚠️ 下檔量能真空／Support POC 空洞`（不再把 1% 單日量誤標「大量支撐區」）；近 60 日爆量紅 K 依現價自動分流為 `【下檔支撐】` 與 `【上方已跌破套牢反壓牆】`。
  * `compute_rebound_trade_setup()` 修正支撐#2/#3 區間重疊並移除與下跌反彈波衝突之 `0.786深度回檔` 標籤；`compute_relative_strength_and_beta()` 解耦 `Beta <= 0.65` 與 `rs_5d >= 1.0`（消除 `Beta=0.34` 誤標「隨大盤同步」）；無 `forward_eps` 之標的（如金融股）新增 `bvps` / `PB` 價值底參考。
* **金融股審計分流、隔夜傳導契約鎖定與交棒修復（[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)、[`quant/fundamental_config.py`](/quant/fundamental_config.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  * 針對細分產業／代號屬金融金控之標的（排除「金融、航運與內需服務」大類對航空／電信之誤判）注入金融業財報判讀聲明與 Step 2/7 分流指引，嚴禁以製造業 FCF／負淨負債比誤加高分，並於 `compute_fundamental_features()` 補算 `bvps` 供下游使用。
  * CIO Prompt（順勢／反彈）鎖定 `overnight_sensitivity.watch_factors` 與 `veto_trigger_hint` 於盤前實際監測之 10 項指標與隔夜新聞（杜絕開出未抓取之 `XLF`／`台指期夜盤`），反彈版增補「上方跳空缺口／跌破套牢牆防反殺與第一反壓保本檢查」指引；修正估值區間標籤為 `保守支撐/合理中樞/樂觀`（不再誤標「現價」）、修復夜間 CIO 段落編號跳號（`【一】~【五】`）、單股舊快取風險重複行與 `news_txt[:450]` 按行截斷防殘字。
* **盤前增量新聞零重跑、國際摘要強化、外殼防呆與文案淨化（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`taishin/taishin_config.py`](/taishin/taishin_config.py)、[`services/news_intel_service.py`](/services/news_intel_service.py)、[`quant/signal_audit_service.py`](/quant/signal_audit_service.py)、[`scripts/parser_ai_prompt.py`](/scripts/parser_ai_prompt.py)）**：
  * `_fetch_overnight_stock_news_delta()` 改以 `enable_ai=False` 僅擷取最新原始新聞做增量比對，`get_stock_intel()` 於 `enable_ai=False` 時完整保留既有 AI 快取不覆寫（省下 07:30 無謂 LLM 呼叫且保住昨夜 `risk_flags`）；國際新聞提煉指引納入日銀／套利平倉與重要半導體財報（博通／美光）。
  * 晨報 Stage 1 改採正向 Markdown 指示並於後端補上意外程式碼區塊外殼自動剝離防呆；修正 `scripts/parser_ai_prompt.py` 僅對合法 JSON 套用 ```` ```json ````；補淨化校準備忘錄策略顯示名、移除 Prompt 中殘留之 `TAISHIN_AVAILABLE_CASH_TWD`／`Google Sheets`／`prices.csv`／`Python`／`免費輕量 AI` 開發詞。
* **單元測試（[`tests/test_phase05_data_fixes.py`](/tests/test_phase05_data_fixes.py)、[`tests/test_rebound_v6.py`](/tests/test_rebound_v6.py)、[`tests/test_stage_guards.py`](/tests/test_stage_guards.py)）**：新增 `PostStage1ReviewFixTests` 涵蓋 120 列 `prices.csv` 真 `189MA` 保留、破線套牢牆／量能空洞／BVPS 底、低 Beta 標籤、金融股不誤判航空股、`enable_ai=False` 保留 AI 快取與 `parser_ai_prompt.py` 純 Markdown 呈現。

---

## [v7.1.0] - 2026-12-09
### ✨ 新增功能 & 🔧 優化與修正 — 階段 1：夜間純台股藍圖 × 07:30 私人統一盤前終審官 × 防賣飛混合紀律 × 反事實審計閉環
* **夜間 4-Agent 職責純化與無損交棒契約（[`quant/ai_committee_schemas.py`](/quant/ai_committee_schemas.py)、[`quant/fundamental_config.py`](/quant/fundamental_config.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：
  * **方案 2 夜間去美股化**：`execute_v61_quality_and_strategic_pipeline()` 與 `--dump-prompt-only` 移除夜間 `fetch_global_macro_context()` 呼叫與殘留 `extreme_meltdown` 死碼；Agent 3 / Agent 4 Prompt 刪除美股／費半段落並於公開版文首加註純台股藍圖聲明（`Allocation_Weight_Pct` 統一定義為佔主動波段資金池權重）。
  * **單點 `OvernightSensitivity` 交棒與多股估值帶回填**：`CIOStrategicPick` 新增 `overnight_sensitivity`（`HIGH_TECH_BETA` / `MACRO_RATE_FX` / `DOMESTIC_INSULATED` / `DEFENSIVE_ROTATION`、`watch_factors`、`veto_trigger_hint`）與 `target_price_1/2_basis`、`stop_loss_basis`；多股模式同步從 `stage1_results` 回填 `stage1_valuation_band_twd` 與 `stage1_catalyst_timeline`；本地 JSON 持久化 `Generated_At`、`Sub_Industry`、`Beta_60d` 等欄位供 07:30 無損承接。
* **07:30 四態統一盤前戰略書、Batch 至 08:45 上限與三道確定性護欄（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`taishin/taishin_config.py`](/taishin/taishin_config.py)、[`.env.example`](/.env.example)）**：
  * **Batch 設定與四態統一單次呼叫**：維持 `MORNING_BRIEF_USE_VERTEX_BATCH=true`（預設 `DEFAULT_MORNING_BRIEF_BATCH_TIMEOUT_SECONDS = 4500.0` 秒 / 1 小時 15 分直到 08:45，設 `false` 可切 Online）；`run_morning_brief()` 依持倉與昨夜新星組合切換 State A (`UNIFIED`) / State B (`HOLDINGS_ONLY`) / State C (`EMPTY_PREOPEN_REVIEW`) 單次統一兩階段呼叫，或 State D (`ZERO_TOKEN_WATCH`) 0-Token 觀望簡報。
  * **0-Token 前置檢核**：新增 `_resolve_latest_tw_trade_date()`（週一認週五新星、逾 1 交易日標 `STALE_EXPIRED` 隔離）、`_build_us_holiday_notice()`（美股休市防重複扣分）、`_fetch_overnight_stock_news_delta()`（依 `generated_at`＋標題去重標示 `🆕隔夜新增` vs `☑️昨夜已消化`）與主動波段池母數隔離（排除 0050／長投庫存）。
  * **防賣飛混合紀律 & 記憶閉環**：擴充 `compute_style_b_trim_plan()` 計算 1/3 鎖利股數；新增 `compute_anti_early_exit_profile()` 依四項強勢條件判定 `STRONG_ONE_THIRD`（1/3 鎖利、餘 2/3 上移停利）或 `STANDARD_TRIM`（50%+ 鎖利與紅旗預警）；`reconcile_position_memory()` 建卡時回溯近 3 交易日晨報終審並寫入 `[YYYY-MM-DD 晨報終審]` 至 `recent_battle_log`（不覆寫原始 `Allocation_Weight_Pct` 與 `[建倉]` 行，且於 `_upsert_battle_log_entries()` 豁免 pre-entry `晨報終審` 日期過濾）。
  * **三道後置確定性護欄 (`normalize_and_guard_pick_verdicts`)**：(1) 依 `transmission_type` 與 `beta_60d >= 0.85` 分流 `evaluate_preopen_direct_entry_gate()`（局部科技震盪豁免低 Beta 避險股，`VIX >= 30` 全局強制降檔）；(2) 1 批 `DOWNGRADE_DEEP` 單價夾緊 `limit_down <= price < orig_T1`；(3) Stage 2 漏萃安全預設為 `UNVERIFIED_MANUAL_CHECK` 並鎖出掛單票匣（已在庫存股豁免誤鎖）。
* **反事實審計與 `MY_STOCK` 私人戰情室連動（[`quant/signal_audit_service.py`](/quant/signal_audit_service.py)、[`services/my_stock_publisher.py`](/services/my_stock_publisher.py)、[`web/private/index.html`](/web/private/index.html)）**：
  * `signal_audit_log` 自動遷移新增 `morning_verdict`、`morning_adjusted_alloc_pct`、`morning_rationale` 並新增 `record_morning_pick_verdicts()`，於 30 日校準備忘錄補列「07:30 隔夜 VETO 訊號級反事實表現（非實盤損益）」。
  * `save_morning_brief_state()` 同步落地 `daily/{date}_morning_brief_state.json` 快照；`MY_STOCK` 前端新增晨報模式徽章、總曝險指令橫幅、`🚀 防賣飛 1/3 鎖利`／`🚩 變臉預警` 徽章、機會池 07:30 終審徽章與依據，並將 `VETO_WATCH`／`SKIP_FULL_EXPOSURE`／`UNVERIFIED_MANUAL_CHECK`／`STALE_EXPIRED` 移出「今日掛單票匣」改列摺疊警示區；`DOWNGRADE_DEEP` 支援 2~3 批隱藏 T1 或 1 批替換深支撐限價。
* **單元測試與 Bug 修正（[`tests/test_stage1_dual_morning_brief.py`](/tests/test_stage1_dual_morning_brief.py)）**：補齊 `ai_committee_schemas.py` (`Literal`) 與 `signal_audit_service.py` (`date`) 匯入，新增 11 項 Stage 1 雙軌測試並同步更新 5 項既有 v7.0 測試斷言。
* **Prompt 與使用者介面文案純淨化＋團隊規範（[`AGENTS.md`](/AGENTS.md)）**：全面掃除 AI Prompts、Pydantic Schema 欄位說明、Discord 推播卡片與公開／私人戰情室網頁（[`web/index.html`](/web/index.html)、[`web/private/index.html`](/web/private/index.html)）中殘留之開發代號（如版本號、`SASD`、`4-Agent` / `Agent 1~4` / `AI #2~#3`、`Stage 0/1/2`、`State A~D`、`方案 2`、`0-Token`、`ZERO_TOKEN_WATCH` 及內部排程時刻），改以專業投資與業務語意呈現；並於 `AGENTS.md` 新增「Prompt 與 UI 文案純淨規範」及「Commit Message 繁體中文規範」。

---

## [v7.0.3] - 2026-12-09
### ✨ 新增功能 & 🔧 優化與修正 — 階段 0.5：Prompt 數據地基修復 × 新聞路線 A「排雷＋硬事實雷達」× 美股盤中不再誤標收盤 × 去季節化前瞻 EPS
* **新聞路線 A：確定性正則先行、AI 只做事實萃取（[`services/news_intel_service.py`](/services/news_intel_service.py)）**：
  * **個股端三道規則門**：①排雷關鍵字（現增／私募／可轉債／`CB`／`ECB`／處置／注意股／董監轉讓減持／裁罰／訴訟／下修／砍單／資產減損／停工…，排除 `PCB` 與董監增持買超利多誤殺）命中者標記高優先，涵蓋一般媒體稿與 MOPS 官方實質重訊並一律優先置頂；②公關稿黑名單（參展／論壇／受邀／獲獎／攜手／MOU／賦能…）且無數字者剔除；③一般媒體稿須標題含硬事實關鍵字（營收／獲利／毛利／訂單／產能／財測／目標價／股利…）才放行，MOPS 實質重訊、法說日曆與 FactSet 不受影響。
  * **國際端**：移除 `鉅亨網國際 (wd_macro)` 社會／政治雜訊來源，保留美股＋外匯，並新增「社會雜訊黑名單＋財經科技白名單」雙閘（保留半導體／台積電強震停機與總經關鍵詞）；提煉 Prompt 補上 Fed／半導體與 AI 龍頭／信用風險優先序與排雷事件必列 `risk_flags` 指示。
* **`macro_context` 美股盤中不再誤標「收盤」且嚴防盤前誤砍（[`taishin/macro_context.py`](/taishin/macro_context.py)）**：以 Yahoo `currentTradingPeriod.regular` 完整區間（`reg_start <= reg_ts < reg_end - 300` 且 `reg_start <= now_ts < reg_end`）精準判讀盤中，丟棄當日未完成 K 棒並回退至最近完整收盤日，同時確保美股盤前（台灣冬令 21:30／22:00）與週末完整保留昨日收盤不退回 T-2，連帶恢復「時間軸防重複計價提醒」。
* **去季節化前瞻 EPS 通用公式升級（[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)）**：
  * `_analyze_revenue_momentum()` 具備完整 12 個月營收與 YoY 時，採 `min(近2月×12, 近12月實績 × (1 + 近期年增率))` 作為旺季防灌水上限，消除電信／消費電子／營建在旺季月份浮報全年營收失真，同時 100% 保留結構性高成長股與景氣見頂股的靈敏度。
  * `_compute_forward_valuation()` 升級智慧 OPM 視窗（最新 2 季全面擴張時保留近 2 季均值不誤傷轉機股，淡旺季震盪則改採近 4 季均值）與近 4 季 `parent_net_margin / op_margin` 中位數稅後轉化率（限幅 `[0.65, 0.85]`，免疫單季業外一次性損益並反映結構性利息費用）。
* **Prompt 數據與籌碼分段摘要修復（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：新增 `backfill_market_regime_ma189()` 修 `189MA 資料不足` 與逐日表矛盾；反彈買區上緣鎖定不高於現價（連帶修正 `支撐#1 > 現價` 與 `TP1參考` 失真）；黃金分割依高低點時序區分「上漲拉回／下跌後反彈波」；K 棒長紅長黑新增實體 ≥2% 門檻；法人大買日改標「當日低~高（收）」；新增 Forward PE 口徑標示與「融資結構分段變化（近5日／10日／20日＋20日區間低點水位與中段急升接刀警示）」。
* **其他**：`taxonomy_service` 細分產業 PE 中位數門檻放寬為 3 檔（修電信三雄回退 13x）；`signal_audit_service` 校準備忘錄補印「到期結算」筆數；單股快速通道消除 Agent 2 風險重複行並補傳 Stage 1 `valuation_band_twd`／`catalyst_timeline`。
* **測試**：新增 [`tests/test_phase05_data_fixes.py`](/tests/test_phase05_data_fixes.py)（含盤前防誤砍、CB/PCB/董監買超邊界、去季節化前瞻 EPS 與分段融資警示測試）。

---
## [v7.0.2] - 2026-12-08
### ✨ 新增功能 & 🔧 優化與修正 — 階段 0：4-Agent 動態劇本貫通持倉記憶 × 空手日 07:30 隔夜閘門修復 × `MY_STOCK` 介面簡潔升級
* **4-Agent 動態 1~3 批劇本與投委會辯證貫通持倉記憶鏈路（[`taishin/taishin_config.py`](/taishin/taishin_config.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`services/my_stock_publisher.py`](/services/my_stock_publisher.py)）**：
  * `05_Position_Thesis_Memory` 尾端新增 3 欄（`Execution_Playbook`、`Entry_Tranches_Json`、`Committee_Debate_Summary`，由 `TaishinSheetManager.ensure_schema()` 自動無痛擴欄），並於 `taishin_portfolio_service.py` 新增 `resolve_dynamic_tranches_from_record()` 統一解析 1～3 批動態劇本與真實權重，徹底取代寫死 3 批 `(30%/40%/30%)` 之舊假設。
  * `load_public_picks_for_attribution()` 改為讀取並以本地 `*_ai_recommendations.json` 與 `*_rebound_ai_recommendations.json` **原地補齊（enrich）** Google Sheets 紀錄（不再略過已存在列），完整保留 v7.0 `Execution_Playbook`、`Entry_Tranches`、`Red_Team_Severity` 與 `Committee_Debate_Summary`；`match_entry_to_picks()` 與 `reconcile_position_memory()` 同步繼承與自動回補既有 `OPEN` 記憶卡。
  * 移除 [`taishin/taishin_config.py`](/taishin/taishin_config.py) 已停用之舊版單階段模板 `TAISHIN_MORNING_BATTLE_PROMPT`（-86 行），並更新 `TAISHIN_MORNING_STRATEGY_PROMPT` 支援 1～3 批動態劇本語意。
* **修復 `evaluate_preopen_direct_entry_gate()` 正式資料格式 Bug 與空手日 07:30 隔夜休克閘門盲區（[`quant/ai_committee_schemas.py`](/quant/ai_committee_schemas.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  * 修復 `evaluate_preopen_direct_entry_gate()` 過往僅查 `macro_ctx["metrics"]` 而漏讀 `fetch_global_macro_context()` 真實輸出之 `macro_ctx["quotes"]`，並改以 `price` / `close` 精準判讀 `VIX` 絕對水位（避免誤讀 VIX 單日漲跌幅）。
  * `run_morning_brief()` 改於無論 `active_memories` 是否為空皆執行 `evaluate_preopen_direct_entry_gate()`、隔夜強漲追價上限提醒（`_evaluate_overnight_gap_up_warning()`）與 `build_fresh_top_picks_block()`；空手日於 07:30 Discord 晨報與 `MY_STOCK` 同步呈現隔夜閘門紅牌警示與「🌟 昨夜 4-Agent 嚴選新星 — 今早開盤前校準」單價限價清單。
* **`MY_STOCK` 私人戰情中心版面簡潔化與 v7.0 全面接軌（[`services/my_stock_publisher.py`](/services/my_stock_publisher.py)、[`web/private/index.html`](/web/private/index.html)）**：
  * 後端 `_build_macro_section()` 補齊全部 10 項國際指標與 `preopen_gate` / `gap_up_warnings`；`_build_tier_blueprint()` 與 `_classify_priority_and_ticket()` 全面改採動態 1～3 批子彈進度；`_build_exposure_and_opportunities()` 完整匯出 `preopen_gate_downgraded`、`order_tranches`（含 `orderability_today` 與觸發理由）及 `committee_debate_summary`。
  * 前端 [`web/private/index.html`](/web/private/index.html) 精簡化改版：深色高對比留白排版、首屏精簡 5 大國際指標條（點擊展開全部 10 指標與要聞）、新增頂部 `#preopen-gate-banner` 隔夜閘門紅牌與跳空試算快速按鈕（`-3% / -1.5% / 0% / +1.5% / +3%`）、持股表與抽屜動態渲染 `1~3` 格真實子彈進度與投委會辯證、機會池卡片與「📋 今日掛單票匣」全面呈現 v7.0 動態劇本徽章、單價限價按鈕（`READY_TO_ORDER` vs `⏳暫緩`）與摺疊式紅軍辯證明細。
* **單元測試補齊（[`tests/test_ai_committee_v70.py`](/tests/test_ai_committee_v70.py)、[`tests/test_my_stock_publisher.py`](/tests/test_my_stock_publisher.py)）**：新增真實 `quotes` 格式隔夜閘門、JSON 原地補齊與反彈動態批次繼承、空手日 07:30 隔夜閘門觸發與 `MY_STOCK` 動態子彈／前端安全結構測試。

---

## [v7.0.1] - 2026-12-08
### 🧹 舊版 v5 死碼清理
* **移除已停用之 v5 選股與 Pass 1 舊流程（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`quant/fundamental_config.py`](/quant/fundamental_config.py)）**：
  * 刪除 `quant/alignment_ai_picker.py` 中 16 個無任何呼叫來源的舊版 v5 函式與類別（`parse_portfolio_json`、`_apply_portfolio_prompt_overrides`、`run_portfolio_selection`、`StockAuditItem`、`BatchAuditResponse`、`_enforce_post_audit_guards`、`enforce_regime_quotas`、`select_audit_survivors`、`build_audit_record`、`build_audit_block`、`parse_audit_response`、`build_audit_prompt`、`_audit_batch`、`run_red_blue_audit`、`run_audit_stage`、`apply_audit_to_decision`）及對應廢棄常數／未使用匯入（共精簡 1,111 行），並嚴格保留現行 v7.0 與下游共用的 `_exposure_field`、`format_swap_banner`、`_extract_json_text`、`_filter_recent_rss_news`、`_resolve_audit_db_path`、`_taxonomy_sector_resolver`、`_load_prices_for_audit`、`format_audit_lines`、`AUDIT_NEWS_MAX_ITEMS` 與 `NO_PICK_MESSAGE`。
  * 移除 `quant/fundamental_config.py` 中已無呼叫者之舊版 `PROMPT_TEMPLATES["portfolio_selection"]`。
* **同步修剪對應舊版單元測試（[`tests/test_alignment_ai_picker.py`](/tests/test_alignment_ai_picker.py)、[`tests/test_bq_ai_logging.py`](/tests/test_bq_ai_logging.py)、[`tests/test_phase3_microstructure.py`](/tests/test_phase3_microstructure.py)、[`tests/test_stage_guards.py`](/tests/test_stage_guards.py)、[`tests/test_rebound_v6.py`](/tests/test_rebound_v6.py)）**：移除專測上述廢棄符號的舊測試案例，完整保留現行有效測試。

---

## [v7.0.0] - 2026-12-08
### ✨ 新增功能 & 🔧 架構重構 — 多 Agent 投委會協作協定（4-Agent）× 5 種動態作戰劇本 × 單一限價一鍵掛單就緒 × 全三通道隱私防線
* **強型別投委會 Schema、源頭去識別化隱私防線與客觀結構護欄（[`quant/ai_committee_schemas.py`](/quant/ai_committee_schemas.py)、[`services/portal_publisher.py`](/services/portal_publisher.py)、[`services/ai_service.py`](/services/ai_service.py)）**：
  * 新增 Pydantic v2 強型別結構化輸出模型（`QualitySelectionResponse`、`RedTeamChallengeResponse`、`CIOExecutionResponse`），依防偏誤自回歸順序宣告欄位（原生透過 `google.genai` `t_schema` 遞迴輸出 `propertyOrdering`）。
  * **三通道隱私徹底阻斷**：公開選股管線 Prompt 源頭改採 `anonymize_exposure_for_prompt()`（不再將個人持股代號送進 LLM），並於 `alignment_ai_picker.py`（公用 `AI_Daily_Picks`／報表）與 `portal_publisher.py`（公開 GitHub Pages）疊加 `sanitize_public_text()` 雙重淨化。
  * **台股零股與未來 `MY_STOCK` 一鍵掛單就緒**：所有買進批次皆輸出單一精確浮點限價 `limit_price_twd`（對齊合法 Tick），且「AI 波段規劃層（下檔不受 `-10%` 跌停限制，允許連跌多日深支撐）」與「當日券商執行層（`classify_orderability_today()` 依今日漲跌停區分 `READY_TO_ORDER` 與 `DEFERRED_BELOW_LIMIT_DOWN`）」徹底分離。
  * **策略分層停損上限與風險反推倉位**：依 2 年資料湖 7,791 筆實證回測，設定 19:00 順勢停損上限 `-12%`、22:00 反彈停損上限 `-8%`、明確最低風報比底線（`RR_TP1 >= 1.30`，或順勢帶 `TP2` 時 `>= 1.15` 且混合 `>= 1.60`）與風險預算權重上限；未達標者實質轉為 `VETO_DEMOTE` 移出 `top_picks`，根治 `0% WAIT_OBSERVE` 殭屍卡。
  * **`thought_tokens` 本地＋BigQuery 全鏈路帳單透明化**：`services/ai_service.py` 於 `_ai_calls.log` 與 stdout 補印 `thought_tokens` 與 `total_tokens`，並同步於 `discord_service.ai_prompt_logs` 永久日誌表新增 `thought_tokens`（`INTEGER`、`NULLABLE`）欄位；`save_to_permanent_logs()` 啟用 `SchemaUpdateOption.ALLOW_FIELD_ADDITION`，Batch 與 Online 寫入皆會自動擴欄歸檔（無需手動 `ALTER TABLE`，歷史紀錄自動為 `NULL`）。
* **4-Agent 投委會協作與 5 種動態作戰劇本（[`quant/fundamental_config.py`](/quant/fundamental_config.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`.env.example`](/.env.example)）**：
  * **Agent 1 (`full_diagnosis`)**：新增可選 `handoff_for_committee`（催化時程、估值帶、必查疑點），保留 `trade_plan` 且舊週快取優雅降級不擊穿。
  * **Agent 2 (`quality_selection`)**：注入大盤摘要並新增 `assumptions_for_red_team` 與帶 Stage 1 `score >= 70` 前置門檻之單股快速通道（`AI_SINGLE_CANDIDATE_FASTPATH=true`），完整將 `cross_stock_pk_reasoning` 交棒下游。
  * **Agent 3 (`red_team_challenge`，方案 A2)**：獨立紅軍風控與節奏質疑官，預設走 `AI_MODEL_MID` Vertex Batch 50% off（30 分鐘逾時自動降級 `MID Online`；支援 `AI_RED_TEAM_MODE=batch|online|off`），破除確認偏誤並診斷「踏空風險 vs 接刀風險」。
  * **Agent 4 CIO (`strategic_layout_trend` / `strategic_layout_rebound`)**：拒絕死板 IF-ELSE，匯流三棒情報自主擇優於 5 種劇本（`DIRECT_MARKET_ENTRY` / `SINGLE_SNIPER_PULLBACK` / `TWO_TIER_CORE` / `THREE_TIER_LADDER` / `VETO_DEMOTE`），並同步修正反彈 Prompt 殘留之 `45MA` 文案。
* **彈性批次結算、0-Token 反事實對照、戰情室升級與 07:30 隔夜閘門（[`quant/signal_audit_service.py`](/quant/signal_audit_service.py)、[`services/portal_publisher.py`](/services/portal_publisher.py)、[`services/my_stock_publisher.py`](/services/my_stock_publisher.py)、[`web/index.html`](/web/index.html)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  * `signal_audit_service.py` 無痛遷移支援彈性 1~3 批與自訂權重、`CATEGORY_CIO_VETO` 獨立追蹤、0-Token 反事實結算（`cf_direct_return_10d_pct` / `cf_3tier_return_10d_pct`）以及含樣本數警示（`n < 15`）之 `build_recent_audit_calibration_memo()`。
  * 公開戰情室 `web/index.html` 升級動態批次表、作戰劇本徽章與「🗣️ 投委會多 Agent 辯證紀要」；`my_stock_publisher.py` 於加密 `opportunity_pool` 匯出 `execution_playbook` 與含 `orderability_today` 之 `order_tranches`。
  * `taishin_portfolio_service.py` 07:30 晨報新增 `evaluate_preopen_direct_entry_gate()` 隔夜美股開盤前閘門（SOX <= -2.5% / TSM ADR <= -3.0% / VIX >= 25 自動降級直接進場）與 TP1 出半保本停損紀律提示。
* **單元測試補齊（[`tests/test_ai_committee_v70.py`](/tests/test_ai_committee_v70.py)）**：涵蓋 `propertyOrdering` 鎖定、隱私去識別化與淨化、多日深支撐不誤卡 `-10%`、`2026-12-04` 單價回歸、策略分層停損與風險權重上限、紅燈禁直買、07:30 隔夜閘門、彈性批次＋反事實結算與 30 日校準備忘錄。

---

## [v6.5.2] - 2026-12-08
### 🔧 實證校準與優化 — 2 年全市場資料湖（484 交易日／92 萬筆日線）錯殺健檢、7 項量化濾網修復與戰情總部完整公式說明上線
* **四級價位流動性 AND 護欄與量額雙軌 Stage 0（[`finmind_scanner.json`](/finmind_scanner.json)、[`quant/taxonomy_service.py`](/quant/taxonomy_service.py)、[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：
  * 將 `liquidity_tiers` 由 3 級升級為 **4 級**（`30~100 / 100~300 / 300~1,000 / >=1,000 元千金股`，20 日量中位數 `2,000 / 1,000 / 500 / 200 張`、額中位數 `1.2 / 2.0 / 2.5 / 3.0 億`、今日量 `1,000 / 500 / 300 / 120 張`、筆數 `500 / 600 / 400 / 200 筆`），立即救回遭舊張數／筆數門檻誤殺之川湖、旺矽、信驊、穎崴、精測、祥碩、弘塑、雍智、聖暉*、崇越、辛耘、家登等近 30 檔高流動性權值股且零低量垃圾股混入。
  * `build_hard_warnings()` 與 `hard_prefilter()` 改採 **量額雙軌判準**：僅於 `vol_lots < 100` 或 `(vol_lots < 500 且當日與 20 日中位成交額皆 < 1.5 億)` 時判定流動性陷阱，徹底消除高價千金股與 `0.7×` 回檔量縮股被 Stage 0 誤殺之邊界矛盾。
* **修復資料湖掃描 2 大隱蔽 Bug（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)）**：
  * `_scan_universe_from_market_lake()` 與 `_configured_universe()` 於 `only_common_stocks_4digits=true` 時額外排除 `00xx`（修正 `stock_master` 內 8 檔 `0050~0061` ETF 因 `industry_category` 為空字串滲漏之問題）。
  * `_scan_universe_from_market_lake()` 寫入 `prices.csv` 時改套 `allow_volume_contraction=True`（0.7×），僅於評分 `alignment_signals` 時補驗 `1.0×`，解除 22:00 回檔與 Early Radar B (`VCP_COIL`) 量縮標的提前被吞掉的結構漏洞。
* **19:00 多頭趨勢與 22:00 長均線回檔實證參數校準（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`finmind_scanner.json`](/finmind_scanner.json)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`quant/early_radar.py`](/quant/early_radar.py)、[`quant/backtest_lab.py`](/quant/backtest_lab.py)）**：
  * **19:00 多頭排列**：依 2 年樣本外消融回測，將 `alignment_min_ma45_slope_5d_pct` 調為 `-1.0%`（救回 20D `+6.97%` 底部剛翻揚起漲段）、`alignment_min_close_strength` 調為 `0.30`、`alignment_max_bias17_pct` 調為 `10.0%`（配合 AI 三階低接不追高）；2 年平均 20D 報酬由 `+3.67%` 升至 `+4.18%`、勝率升至 `55.3%`、大跌率由 `17.9%` 降至 `17.1%`。
  * **22:00 長均線回檔**：2 年實證揭露 `45MA` 回檔為負期望假支撐（R1 `-5.63%`、R2 `-1.06%`），`117MA`（R2 `+5.72%`、大跌僅 `12.0%`）與 `189MA`（R2 `+2.31%`）才是真實機構支撐牆；新增 `rebound_support_mas: ["117MA", "189MA"]`；R1 放寬反彈空間至 `>= 3.0%`、新增 `K9 > D9 或 MACD 改善` 動能止穩並解除單一 TP1 `R:R >= 1.2` 逆向淘汰（20D 由 `-1.29%` 翻正至 `+2.35%`）；R2 左腳放寬至 `-5.0% ~ +2.0%` 並保留 `R:R >= 1.2`（20D 達 `+4.17%`、10D 勝率 `55.9%`）；預篩與排序改為 **R2 (6 分) > R1 (4 分)**。
  * **早期潛伏雷達 Radar A**：補上 `trust_5d >= -500` 防呆，避免投信劇烈倒貨（如 `-31,573` 張）仍因外資獨買被誤標法人吸籌。
* **量化戰情總部上線完整進入 AI 篩選邏輯與公式說明（[`web/index.html`](/web/index.html)、[`services/portal_publisher.py`](/services/portal_publisher.py)）**：
  * 於戰情總部「🔎 方法與資料透明度」新增可展開區塊「📐 查看進入 AI 篩選的量化漏斗與完整公式（v6.5.2）」，完整揭露階段 0 四級流動性表格、19:00 多頭／22:00 回檔公式、Stage 0 硬排雷、兩階段 AI 審計配額與 Shadow 早期雷達，並同步更新 `DEFAULT_STRATEGIES_CATALOG` 與資料來源透明度標示。

---

## [v6.5.1] - 2026-12-07
### ✨ 新增功能 & 🔧 優化與修正 — 早晨作戰全面升級 Vertex AI Batch（50% 折扣）× 排程提早至 07:30 × Batch 結構化 Schema 支援
* **Vertex AI Batch 引擎支援原生 `response_schema`（[`services/ai_service.py`](/services/ai_service.py)）**：
  * 新增 `_serialize_vertex_batch_response_schema()`（透過 `google.genai._transformers.t_schema()` 將 Pydantic Model 轉為 Vertex AI OpenAPI Schema JSON），擴充 `run_vertex_batch_requests()` / `_run_vertex_batch_sync()` 支援 `response_schema` 參數並自動於 BigQuery 請求列注入 `generationConfig.responseMimeType="application/json"` 與 `generationConfig.responseSchema`。
  * 新增 `get_vertex_batch_poll_seconds()` 統一讀取 `.env` `VERTEX_BATCH_POLL_SECONDS`（預設 `60.0` 秒）。
* **早晨作戰 (`morning-brief`) 全面導入 Vertex AI Batch 與開盤前降級保護（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`.env.example`](/.env.example)）**：
  * **Stage 1 (`MORNING_BRIEF_STRATEGY`, `AI_MODEL_HIGH`)**：當 `VERTEX_BATCH_ENABLED=true`（預設啟用）時改透過 `run_vertex_batch_requests()` 以 Vertex AI Batch 執行（享 50% 折扣並歸檔 BigQuery `VERTEX_BATCH`）；預設單次輪詢上限為 `60` 分鐘（`MORNING_BRIEF_VERTEX_BATCH_TIMEOUT_SECONDS=3600`），若 Batch 失敗、逾時或回傳空值則自動降級改走 Online Vertex AI，確保 09:00 開盤前必能產出完整戰略書。
  * **Stage 2 (`MORNING_BRIEF_EXTRACT`)**：維持優先使用免費 Google AI Studio（`AI_MODEL_BASE`, \$0 且免二度排隊），當免費端無金鑰或失敗需要 Vertex 備援時，改由 `AI_MODEL_MID` + 原生 `response_schema` 走 Vertex AI Batch（逾時上限 20 分鐘），異常時再自動降級回 Online Vertex AI。
  * `morning-brief` CLI 新增 `--batch` 與 `--no-batch` 旗標（與 `finmind_stock_scanner.py` 對齊），並於 `strategy_out` 紀錄 `stage1_call_mode` / `stage2_call_mode`。
* **調整早晨作戰 `systemd` 排程至 07:30（[`deploy/taishin-morning-brief.timer`](/deploy/taishin-morning-brief.timer)、[`deploy/taishin-morning-brief.service`](/deploy/taishin-morning-brief.service)）**：
  * `OnCalendar` 由 `08:15:00` 提早至 `07:30:00 Asia/Taipei`（美股冬令 05:00 已收盤，留足 90 分鐘緩衝給 Vertex Batch 排隊與極端降級）。
* **單元測試補齊（[`tests/test_vertex_batch.py`](/tests/test_vertex_batch.py)、[`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py)）**：新增 Batch `response_schema` 序列化、晨報 Stage 1 Batch + Stage 2 免費優先、Stage 2 Vertex Batch Schema 備援、Batch 逾時/失敗自動降級 Online 及 `--batch`/`--no-batch` CLI 測試。

---

## [v6.5.0] - 2026-12-07
### ✨ 新增功能 — PLAN 1~3 全方位量化引擎升級（寧缺勿濫篩選 × 本地全市場 SQLite 資料湖 × 起漲前早期雷達與回測實驗室）
* **PLAN 1：分級 `AND` 零股流動性護欄與 19:00／22:00 公式升級（[`quant/taxonomy_service.py`](/quant/taxonomy_service.py)、[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`finmind_scanner.json`](/finmind_scanner.json)）**：
  * `fetch_twse_tpex_daily_snapshot()` 保留完整 OHLCV、成交筆數 (`transactions`) 與 `spread`；`update_registry_with_daily_snapshot()` 同步滾存 `turnover_history_20d`、`tx_history_20d` 與三項 20 日**中位數**。
  * 新增 `volume_filter_mode: "tiered_and"` 與 `resolve_liquidity_tier()`，統一最低股價 `>= 30 元`，針對盤中零股滑價依 `30~100 / 100~500 / >=500 元` 嚴格檢核 20 日量中位數（`2,000 / 1,200 / 800` 張）、20 日額中位數（`1.2 / 2.0 / 5.0` 億）、當日量與成交筆數中位數；`HARD_MIN_VOLUME_LOTS` 由 `300` 調升至 `500`。
  * **19:00 `classify_latest_signal()` 修正**：新增 `close >= max(MA17, MA45)`（消除 MA3 滯後導致連跌停破線股入榜）、對稱慢線分母 `(MA17-MA45)/MA45`、強制斜率收斂（消除剛死叉誤標「即將金叉」）、`bias17 <= +8%`、單日跌幅 `>= -3%`、收盤強度 `>= 0.45`、20 日相對大盤 `RS >= -2%`、以及通用 `detect_uncompensated_corporate_action_gap()`（`>11%` 攔截減資／分割假跳空）與 `apply_corporate_actions()`。
  * **22:00 `classify_rebound_signal()` & `compute_rebound_trade_setup()` 修正**：跌幅改採連續波動度標準化（`drop_pct >= 10%` 且 `>= 3.5 ATR14`）；R1 加入回檔量縮與單日重挫 `<= -4.5%` 防接刀；R2 補齊左腳下限 `-4.0% ~ +2.0%` 並收窄 `close_gap <= +7.0%`；停損緊貼左腳 `l12 - 0.3 ATR`（防急跌 ATR 膨脹死結）、強制 `TP1 > close_t` 與 `R:R >= 1.2`；新增雙口徑 `room_from_close_pct` / `room_from_support_pct`，報表與排序全面 **R1 優先於 R2**。
  * `_score_rebound_candidate()` 改為 `R1 (6分) > R2 (3分)`，並修復冷啟動 0 分偏差（優先查本地 `market_lake`，仍缺時給予籌碼 `16/40`、基本面 `14/35` 中性基準分）。
* **PLAN 2：本地全市場 SQLite 量化資料湖（[`quant/market_lake.py`](/quant/market_lake.py)、[`deploy/market-lake-weekly.service`](/deploy/market-lake-weekly.service)、[`deploy/market-lake-weekly.timer`](/deploy/market-lake-weekly.timer)、[`.gitignore`](/.gitignore)）**：
  * 零新增套件依賴（WAL 模式 SQLite，`data/` 列入 `.gitignore`），內建 13 張公用表（`stock_master` 永久保留 `DELISTED` 防倖存者偏差、`daily_bars`、`corporate_actions` 含 TWSE `TWT49U`/`TWTAUU` 與 TPEx `revivt` 減資、`daily_institutional`、`daily_margin`、`daily_valuation`、`weekly_tdcc`、`monthly_revenue`、`quarterly_financials`、`daily_alerts`、`index_daily`、`sheet_signal_history`、`ingest_progress` 斷點續傳）。
  * 內建 per-host 序列化 `RateLimitedSession`（嚴格 TLS + 隨機抖動 + 指數退避重試，避開 TPEx WAF 斷線）與 **Point-in-Time `available_date`** 揭露日控管。
  * 個人台新對帳單鏡像嚴格實體隔離於獨立 `data/private_trades_local.sqlite3`（不含 `account_no`，自動修復 `50→0050`/`881→00881` ETF 前導零）。
  * `19:00 scan-all` 整合資料湖秒級掃描快路徑（達 `>= 200` 完整交易日即 0-FinMind 額度 ~10 秒全市場掃描；未達門檻自動無縫退回 FinMind）。
* **PLAN 3：三軌「起漲前」早期潛伏雷達與回測實驗室（[`quant/early_radar.py`](/quant/early_radar.py)、[`quant/backtest_lab.py`](/quant/backtest_lab.py)）**：
  * 新增 **Shadow 模式早期雷達**（`FUND_CHIP_ACCUM` 營收籌碼先行 / `VCP_COIL` 波動壓縮 / `STAGE1_TURNAROUND` 底部翻揚初升，多軌共振加權，0 AI Token 寫入 `daily/{date}_early_radar_signals.csv`）。
  * 新增無未來函數回測實驗室（`Open_{T+1} + 0.585%` 雙邊摩擦成本、停損優先、T+5/10/20/40 多期追蹤）：支援 `mine-winners`（飆股 T-15~T-1 指紋與 Cohen's d）、`compare-strategies`（9 策略消融 PK × 大盤紅黃綠燈分層）、`audit-ai`（AI 勝率校準與選用 `PRIVATE_` 行為偏誤報告）。
  * `finmind_stock_scanner.py` 新增 6 個 CLI 子命令：`lake-sync-daily`、`lake-backfill`、`lake-sync-sheets`、`lake-status`、`early-radar`、`backtest-lab`。

### 🔧 優化與修正
* 修復 [`finmind_stock_scanner.py`](/finmind_stock_scanner.py) `scan_configured_universe()` 內 `publish_portal_data(output_root=output_directory)` 變數名錯誤（正名為 `output_root`，解除 19:00 靜默 `NameError`）並移除重複的 `fetch_or_load_market_regime()` 呼叫。
* **單元測試補齊**：新增 [`tests/test_market_lake.py`](/tests/test_market_lake.py) 與 [`tests/test_early_radar_and_backtest.py`](/tests/test_early_radar_and_backtest.py)，並更新 [`tests/test_finmind_stock_scanner.py`](/tests/test_finmind_stock_scanner.py)、[`tests/test_rebound_v6.py`](/tests/test_rebound_v6.py)、[`tests/test_taxonomy_and_prefilter.py`](/tests/test_taxonomy_and_prefilter.py)、[`tests/test_alignment_ai_picker.py`](/tests/test_alignment_ai_picker.py)。

---

## [v6.4.1] - 2026-12-03
### 🔧 優化與修正 — AI 成本第二波無損優化（Stage 1 週維度快取＋四重防過期護欄、緊湊 Markdown 表格瘦身、精煉審計筆記）
* **修復 Stage 1 單股財報快取每日被 `max_chip_raw_date` 擊穿並實作四重防過期護欄（[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)、[`services/news_intel_service.py`](/services/news_intel_service.py)）**：
  * `_compute_stage1_cache_period()` 將 `ai_cached_period` 由每日必變的 `max_chip_raw_date` 改為 ISO 週維度 `f"{last_fin}_{last_rev}_{max_div}_{iso_week}"`（週一自動刷新，最長不逾 5 個交易日），消除 21:30／22:00 連續多日重複上榜標的每天重跑 Stage 1 的冗餘消耗。
  * 新增四重防過期強制失效護欄（任一命中立即重算，確保品質零妥協）：(1) 新季報／月營收／股利或跨 ISO 週（並設 7 日曆天 TTL 上限）；(2) 同週股價異動達 `±8%`（`STAGE1_CACHE_PRICE_MOVE_PCT`，於 `ai_summary_json` 寫入 `diag_close` 比對）；(3) 籌碼象限翻轉（寫入 `diag_chip_quadrant` 比對 `07_Chip_Summary.chip_quadrant_tag`）；(4) 本地新聞情報快取偵測到更新之法說會日曆或重大指引新聞（新增零網路／零 AI 之 `news_intel_service.has_newer_stock_intel_event()`）。
* **Stage 1 輸入表格零損耗緊湊化與輸出精煉審計筆記（[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)、[`quant/fundamental_config.py`](/quant/fundamental_config.py)）**：
  * 新增 `_df_to_compact_markdown()` 取代 `build_markdown_context()` 與 `build_latest_ma_context()` 內全 8 處 `to_markdown()` 呼叫：移除無意義空白對齊字元與整欄皆空／`NaN` 之欄位（完整保留所有數值與 `0.00` 事實），降低約 20%～25% Input Token。
  * 微調 `PROMPT_TEMPLATES["full_diagnosis"]`：完整保留 Step 1～Step 7 先審計後打分之 CoT 推論與所有風控鐵則，新增精煉審計筆記紀律（每步限 2～4 點、禁止逐季重抄原始表格歷史數字，合計約 1,500～2,200 字），在不硬截斷 `===SUMMARY_JSON===` 前提下大幅縮減冗餘輸出。
* **單元測試補齊（[`tests/test_fundamental_analyzer.py`](/tests/test_fundamental_analyzer.py)）**：新增同週跨日快取命中、四重護欄失效（±8% 股價異動／籌碼翻轉／新法說新聞／跨週）、緊湊 Markdown 渲染與本地新聞事件偵測等測試。

---

## [v6.4.0] - 2026-12-01
### ✨ 新增功能 — 公開戰情總部依優化模板改版
* **[`web/index.html`](/web/index.html)**：改為淺色單欄版面：首屏結論、大盤環境儀表、近 30 日績效、今日名單、方法與資料透明度、免責聲明。Watchlist／Avoid 改為跨策略獨立分頁；價位計畫新增距現價與風險報酬比；桌機／手機尺規合併為直式 `price-ruler`。保留搜尋、戰情室抽屜、長期統計與 T+0／T+1 雙模式。
* **[`services/portal_publisher.py`](/services/portal_publisher.py)**：`market_overview` 新增 `metrics`（漲跌幅、均線、融資、倉位基準）；`rolling_30d_summary` 新增 `equity_curve`、`max_drawdown_pct`、`payoff_ratio`（資金均分 N 筆、不複利）。既有欄位不變。
* **[`tests/test_v62_step3_portal_publisher.py`](/tests/test_v62_step3_portal_publisher.py)**：補齊新欄位與版面測試。

---

## [v6.3.6] - 2026-11-30
### 🔧 錯誤修正 — Gemini 4 Vertex AI 改採 `thinkingLevel` 並補齊 Batch 逐筆錯誤觀測
* **修復 `gemini-4-*` 不支援 `thinkingBudget` 導致 Vertex Online／Batch 全數 `INVALID_ARGUMENT`（[`services/ai_service.py`](/services/ai_service.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`.env.example`](/.env.example)）**：
  * 新增 `get_vertex_thinking_level()` 與 `resolve_vertex_thinking_config()`，改用環境變數 `VERTEX_MID_THINKING_LEVEL`（預設 `LOW`）與 `VERTEX_HIGH_THINKING_LEVEL`（預設 `MEDIUM`；設 `auto` 可恢復動態思考），於 `gemini-3*`/`gemini-4*` 自動改送 `thinkingLevel`（Online `ThinkingConfig(thinking_level=...)`、Batch `generationConfig.thinkingConfig.thinkingLevel`），同時向下相容舊版 `gemini-2.5-*` 的 `thinkingBudget`（若舊呼叫端對 Gemini 4 傳入數字 `thinking_budget` 亦會安全映射為合法等級，避免送出不支援的 `MINIMAL`）。
  * `taishin_portfolio_service.py` 08:15 晨報 Stage 2 Vertex fallback 改以 `thinking_level="LOW"` 呼叫 `AI_MODEL_MID`（實測 `gemini-4-hydrogen` 最低支援 `LOW`，不支援 `MINIMAL`）。
* **補齊 Vertex AI Batch BigQuery 輸出列 `status` 錯誤印出與歸檔（[`services/ai_service.py`](/services/ai_service.py)）**：
  * 新增 `_extract_batch_row_error()`，於 `_run_vertex_batch_sync()` 解析輸出表時若 `status` 非空，立即將精簡後的真實 API 錯誤訊息印至 stdout／log 並寫入永久日誌表 `response_raw`，解決先前 Job 顯示 `JOB_STATE_SUCCEEDED` 卻靜默吞掉逐筆錯誤的問題。
* **單元測試更新（[`tests/test_ai_service.py`](/tests/test_ai_service.py)、[`tests/test_vertex_batch.py`](/tests/test_vertex_batch.py)）**：補齊 `thinkingLevel` 解析、Batch `thinkingLevel` 注入與 `status` 錯誤歸檔測試。

---

## [v6.3.5] - 2026-11-30
### 🔧 優化與修正 — AI 成本第一波優化（Vertex 思考 Token 分級上限、Online 思考計費可觀測性補齊、08:15 晨報 Stage 2 免費化）
* **Vertex AI（Online ＋ Batch）分級思考 Token 上限（[`services/ai_service.py`](/services/ai_service.py)、[`.env.example`](/.env.example)）**：
  * 新增 `get_vertex_thinking_budget()` 與環境變數 `VERTEX_MID_THINKING_BUDGET`（預設 `512`）、`VERTEX_HIGH_THINKING_BUDGET`（預設 `1536`；填 `-1` 或 `auto` 可恢復動態無上限思考），同步注入 `_call_vertex_ai_once()`（`ThinkingConfig`）與 `_run_vertex_batch_sync()`（`generationConfig.thinkingConfig.thinkingBudget`），並支援呼叫端以 `thinking_budget` 覆寫，大幅壓低 Batch／Online 隱藏思考 Token 消耗。
* **補齊 `ONLINE_GEMINI` 思考 Token BigQuery 歸檔（[`services/ai_service.py`](/services/ai_service.py)）**：
  * `AIResponse` 新增選用欄位 `thought_tokens` 與 `total_tokens`；新增 `_usage_details()` 擷取 `thoughts_token_count` 與 `total_token_count`；`_archive_online_call_sync()` 改寫入真實 `total_tokens` 並於 `response_raw.usageMetadata` 補寫 `thoughtsTokenCount`／`totalTokenCount`（無需變更 BigQuery 13 欄位 Schema），與 `VERTEX_BATCH` 計費口徑完全對齊。
* **08:15 晨報 Stage 2 JSON 萃取免費化（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`services/ai_service.py`](/services/ai_service.py)）**：
  * `call_google_ai_structured()` 擴充支援 `custom_id`、`blocking_bq_log` 與 `thinking_budget`；`run_morning_battle_ai_review()` 的 Stage 2 (`MORNING_BRIEF_EXTRACT`) 改優先呼叫免費 Google AI Studio `AI_MODEL_BASE`（`thinking_budget=0`、`temperature=0.0`），僅於無 `GEMINI_API_KEY` 或免費端異常時自動 fallback 至 Vertex AI `AI_MODEL_MID`（同樣 `thinking_budget=0`）。
* **單元測試補齊（[`tests/test_ai_service.py`](/tests/test_ai_service.py)、[`tests/test_vertex_batch.py`](/tests/test_vertex_batch.py)、[`tests/test_bq_ai_logging.py`](/tests/test_bq_ai_logging.py)、[`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py)）**：補齊 Vertex Thinking Budget 解析、Batch `thinkingConfig` 注入、`ONLINE_GEMINI` 思考 Token 歸檔與晨報 Stage 2 免費路由測試。

---

## [v6.3.4] - 2026-11-25
### 🔧 優化與修正 — 資安：移除誤提交的加密金鑰
* **[`.env.example`](/.env.example)**：`MY_STOCK_ENC_PASSPHRASE` / `MY_STOCK_KDF_SALT` 先前誤貼 `gen-my-stock-secret` 輸出的真實值（自 `6dbd928` 起進入 git 歷史），已改為佔位字串，並註明請勿將真實值貼回此檔。舊金鑰視同外流，需重新產生並重新發佈 `private/*` 加密頁面。

---

## [v6.3.3] - 2026-11-24
### ✨ 新增功能 & 🧹 債務清理 — 共用新聞情報服務全排程落地（高內聚低耦合）＋ 國際盤十大硬指標升級 ＋ 全面移除舊爬蟲髒碼
* **新建並優化統一共用新聞情報服務（[`services/news_intel_service.py`](/services/news_intel_service.py)）**：
  * **高含金量美股／總經／外匯資料源與去重清洗（純 `requests` ＋ Python 標準庫）**：國際總經採分區配額防單一事件洗版（鉅亨網 `us_stock` 6 篇 ＋ `wd_macro` 4 篇 ＋ `forex` 2 篇，上限 12 篇含完整正文，專注美股、Fed／利率匯率與國際政經）；個股以鉅亨網 `TWS:{sid}:STOCK/news`（180 天深度報導＋`台股預估` FactSet 共識目標價）＋ Yahoo 股市 RSS（抓取 MOPS 完整頁並剝離公版表頭、將法說／說明會／除息轉譯民國年抽離為 `calendar_events`）；升級 `_norm_title_key()` 支援中文數字／股名／本公司正規化，100% 合併 Yahoo 與鉅亨網重複重訊，並清除 `# 高檔出貨 79.17 %`／優分析頁尾、節流避免 cnyes 空正文與 Prompt B/C 區去重。
  * **嚴格零費用免費輕量 AI 事實整理員**：1 次呼叫整合全部國際頭條、1 次呼叫整合單一檔個股（零跨股張冠李戴）；內建 `<= 12 RPM` 節流（`NEWS_INTEL_MIN_INTERVAL_SEC=5.0`）、`temperature=0.1` 與 Pydantic `response_schema` 強制 `[MM-DD｜來源]` / `[YYYY-MM-DD｜來源]` 溯源；撞限流或 `ENABLE_NEWS_INTEL_AI=false` 時降級為 Python 清洗原文摘錄，**絕不偷切付費 Vertex AI**；提供 `stock_card_to_alignable_items()` 零重複爬取對接量價反應。
  * **跨排程本地差異化 TTL 快取（`finmind_reports/.state/news_intel_cache/`）**：國際總經 2h TTL（21:30 與 22:00 共用、隔早 08:15 刷新）、個股即時新聞 6h TTL、個股 180 日法說展望 7d TTL（偵測新法說／財測自動提早失效刷新），不消耗 Google Sheets 配額。
  * **4 套場景專屬 View Adapter ＋ 獨立 CLI**：`render_macro_prompt_block()`、`render_stage1_stock_block()`、`render_cross_stock_block()`、`render_morning_brief_stock_block()`（含 `🎙️ 法說財測` 讓 08:15 晨報即時掌握官方財測下修／展望）。
* **擴充免費版結構化呼叫與獨立日誌開關（[`services/ai_service.py`](/services/ai_service.py)）**：新增 `call_google_ai_structured()`、`get_news_intel_model()`（`NEWS_INTEL_MODEL` ➔ `AI_MODEL_BASE`）與 `is_news_intel_prompt_logging_enabled()`（`NEWS_INTEL_LOG_PROMPTS`，預設 `true` 寫入本地日誌與 BigQuery `ai_prompt_logs`，穩定後可設 `false` 關閉）。
* **Phase 2 全排程無縫接線、國際盤十大指標升級與舊爬蟲髒碼清除**：
  * **[`taishin/macro_context.py`](/taishin/macro_context.py)**：新增 3 項免費國際硬指標——**台灣 ETF (`EWT`)**、**美債 10 年殖利率 (`^TNX`)**、**美元指數 (`DX-Y.NYB`)**（升格為十大國際指標）；全面刪除舊 Google News RSS XML 爬蟲與黑名單髒碼（淨減 124 行），新聞區塊統一委派 `services.news_intel_service`。
  * **[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)**：刪除 `_fetch_google_news_rss()`、`_fetch_yahoo_stock_rss()` 與 `fetch_earnings_call_and_outlook()`（淨減 152 行），Stage 1（`ai-pick` / `rebound` / `/stock_ai`）全面改用 `render_stage1_stock_block()`，實測成功萃取如聯詠 Q4 官方毛利率財測、鈊象法說原話與達發 100G 放量進度，徹底終結 Step 3A「無資料」盲區。
  * **[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)** & **[`quant/fundamental_config.py`](/quant/fundamental_config.py)**：Pass 1 紅藍軍審計、AI #2 跨股選拔與 AI #3 戰略布局全數改讀同晚 6h 快取零重複爬取，並於 AI #3 補齊入選標的之機構共識／催化劑／法說日曆提示與十大國際指標說明。
  * **[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)** & **[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)**：`08:15 morning-brief` 持股區全面改接 `render_morning_brief_stock_block()`（分離事件日曆、機構共識、法說財測與量價反應，例行公告自動減噪），新增 `morning-brief --dump-prompt-only`（0-Token 匯出完整 Stage 1 Prompt 至 `daily/{date}_preview_morning_prompt.md`，不呼叫 AI、不寫 Sheet/BQ/Discord），並刪除 `finmind_stock_scanner.py` 已無呼叫之粗糙 HTML 截斷函式 `fetch_news_excerpt()`。
* **測試全數通過（[`tests/test_news_intel_service.py`](/tests/test_news_intel_service.py)、[`tests/test_stage_guards.py`](/tests/test_stage_guards.py)、[`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py)、[`tests/test_rebound_v6.py`](/tests/test_rebound_v6.py)）**：新增 MOPS 跨來源去重、B/C 區 Prompt 去重、十大國際指標、差異化快取與零付費降級等測試，全專案 258 項測試 100% 通過。

---

## [v6.3.2] - 2026-11-24
### 🔧 優化與修正 — AI #2 / AI #3 防偏誤自回歸欄位改序（陣列外統一排名配資）、反方辯證與風報比驗算、Parser 逃生閥 Bug 修復
* **維持單階段 Vertex AI Batch 架構並徹底消除「先行承諾偏誤」（[`quant/fundamental_config.py`](/quant/fundamental_config.py)）**：
  * **AI #2 (`quality_selection`)**：頂層最先輸出 `cross_stock_pk_reasoning`（250~300 字跨股橫向比較）再寫 `selection_summary`；`quality_picks[]` 強制先輸出 `bear_case_and_rebuttal`（正面回應 `[D]` 區新聞利多出貨、OCF/NI 異常或估值風險與豁免理由），最後才打獨立 `quality_score` / `quality_grade`，並**移除各股內 `rank`（改由 Python 依分數自動排序）**，同時將理由欄位字數上限放寬約 1.5 倍（150 ➔ 200 字、90 ➔ 130 字、80 ➔ 120 字）。
  * **AI #3 (`strategic_layout_trend` / `strategic_layout_rebound`)**：頂層先輸出 `market_comment`（放寬至 200 字）再決定 `market_light` 與 `recommended_total_exposure_pct`；`strategic_picks[]` 逐檔獨立完成 `current_tech_and_chip_diagnosis`（180 字）、三階掛單（各 110 字）、加權成本、TP1/TP2/停損價、強制風報比驗算欄 `rr_math_and_sizing_rationale`、`action` 與獨立 `score`（**不填 `rank` 與 `allocation_weight_pct`**）；待全部候選股皆算妥後，於 JSON 最尾端新增 **`final_ranking_and_allocation[]`** 一次橫向拍板所有標的之最終 `rank`、`allocation_weight_pct` 與 `sizing_note`。
* **修復 AI #3 Parser 兩大逃生閥 Bug、支援陣列外配資合併與最終確定性重排（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：
  * 修復 `parse_strategic_layout_json()` 漏解析 `action` 欄位（導致下游 `ai_action` 恆為空字串）與 `allocation_weight_pct: 0` 被 Python `or` 誤覆寫為均分權重之 Bug，確保 AI #3 主動喊出 `WAIT_OBSERVE` + `0%`（如大盤熔斷）時 100% 生效。
  * `parse_quality_selection_json()` 無顯式 `rank` 時自動依 `quality_score` 降冪排序；`parse_strategic_layout_json()` 自動將尾端 `final_ranking_and_allocation` 合併至各股（完全向後相容舊版內嵌欄位）；`execute_v61_quality_and_strategic_pipeline()` 將 AI #2 的 `bear_case_and_rebuttal` 傳遞至 AI #3 Prompt 並寫入 `audit_rec["Bear_Case_Warning"]` / `RR_Math_Rationale` / `Sizing_Note`，並於最終輸出做確定性重排（**可執行買進優先於 `WAIT_OBSERVE` ➔ 權重降冪 ➔ AI #3 尾端名次 ➔ 分數降冪**），避免 `0%` 觀望股佔據 `#1`。
* **補充單元測試（[`tests/test_rebound_v6.py`](/tests/test_rebound_v6.py)）**：新增 AI #2 / AI #3 陣列外統一排名配資 Schema 斷言、無 `rank` 自動依分排序、`action=WAIT_OBSERVE` 與 `0%` 權重保留、反方辯證端到端接線及多股最終確定性重排回歸測試。
* **修復 Google Sheets `basicFilter` 導致財報快取 `append_rows` 寫入錯位與漏抓 Q3 財報（[`quant/fundamental_cache.py`](/quant/fundamental_cache.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`tests/test_fundamental_cache.py`](/tests/test_fundamental_cache.py)）**：
  * `_upsert_delta()` 呼叫 `worksheet.append_rows()` 時明確傳入 `insert_data_option="INSERT_ROWS"` 與 `table_range="A1"`，防止預設 `OVERWRITE` 搭配篩選器造成新增列寫入錯位或截斷。
  * `ensure_workbook_schema()` 新增 `_clear_basic_filters_on_managed_tabs()`，若受管財報快取分頁被手動開啟 Google Sheets 基本篩選器 (`basicFilter`)，於寫入前自動發送 `clearBasicFilter` 清除以保護寫入完整性。
  * `load_public_deep_fundamental_context()` 晨報自癒保險絲擴充「期別過期檢核」（`should_bypass_quarterly_cache` / `should_bypass_revenue_cache`）：22:45 保鮮已更新時為 0 次 API 呼叫，僅於快取空白或落後應公告季報／月營收水位時才觸發單股補抓。
* **修復 AI #3 與 `--dump-prompt-only` 漏取同業中位 PE (`sector_benchmark_pe`) 並同步於 `MORNING-BRIEF` 補齊 Python 明算估值錨點（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py)）**：
  * `execute_v61_quality_and_strategic_pipeline()` 與 `dump_strategic_layout_prompt_only()` 改優先讀取 `forward_valuation["sector_benchmark_pe"]`（向後相容 `sector_median_pe`），確保 AI #3 戰術 Prompt 完整印出「同業中位 PE 合理價」與「保守估值底」。
  * `build_strategic_tech_and_chip_package()` 回傳新增 `val_floors_line`；`taishin_portfolio_service.py` 於 `MORNING-BRIEF` Stage 1 緊接 `🔮 Phase 2 本業前瞻估值` 下方新增 `🛡️ Python 明算估值錨點（防心算誤差）`（同業中位 PE 合理價／保守估值底／4% 殖利率保護價），即使個股日線快取缺失仍可由 Phase 2 特徵直接換算輸出。
* **優化 `MY_STOCK` 手機版頂部固定列排版與 Stage 1 戰略書入口（[`web/private/index.html`](/web/private/index.html)）**：將「早盤跳空壓力測試滑桿」、「國際盤／台股燈號條」與警示橫幅移出 `position: sticky` 頂部列改為自然捲動區，手機版頂部固定列瘦身為單行約 `48px`（次要工具收納至 `☰` 展開列），徹底解決手機畫面被佔用三分之二的問題；並於頂部導覽列新增 `📜 戰略書` 快捷鈕，同時將 `#brief-card` 內的 `📜 閱讀完整盤前戰略書` / `原地展開` 按鈕移至卡片頂端，一眼可見。

---

## [v6.3.1] - 2026-11-24
### ✨ 新增功能 & 🔧 優化與修正 — 兩階段《盤前實戰戰略簡報》、高出低進波段狀態機與 3 大資料層 Bug 修復
* **修復 3 大晨報資料層 Bug（[`taishin/macro_context.py`](/taishin/macro_context.py)、[`quant/fundamental_cache.py`](/quant/fundamental_cache.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  * **修復國際盤氣候燈號 VIX 誤判**：`classify_macro_risk_tone()` 改採「VIX 水位＋單日變動方向」聯合判斷，當美股費半／ADR 強彈且 VIX 單日重挫（`<= -8%`）時正確判為 `🟢 國際恐慌急退強彈`，不再因絕對值 `>= 26` 誤標為 `🔴 國際逆風警戒`。
  * **修復追蹤持股日線缺漏扁平化與公用財報 `N/A`**：`FundamentalCacheManager._read_stock_rows()` 正規化 `stock_id`（移除前導 `'` 與 `.0`）；`load_public_deep_fundamental_context()` 遇追蹤股 `05_AI_Metrics_Wide` / `01_Monthly_Revenue` 為空時自動觸發單股自癒同步，並回溯最近 5 個 `*_prices.csv` 補齊缺漏日線；若仍無日線則標註 `⚠️ 技術面日線快取缺失`，嚴禁餵給 AI 扁平假均線。
  * **統一大盤 189MA 摘要**：`load_local_technical_context()` 自動以 `prices.csv` 算妥之大盤 `MA189` 補齊 `market_regime["summary"]` 中 `189MA 資料不足` 矛盾文字。
* **升級 `08:15 morning-brief` 為兩階段《盤前實戰戰略簡報》與高出低進閉環（[`taishin/taishin_config.py`](/taishin/taishin_config.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  * **Stage 1（`AI_MODEL_HIGH`，`MORNING_BRIEF_STRATEGY` / `_S1`）**：改採原則導向《投資人授權書＋第一性原理》憲法 Prompt（`TAISHIN_MORNING_STRATEGY_PROMPT`），解除純 JSON 格式稅，產出完整深度 Markdown《盤前實戰戰略書》（含盤中多情境劇本、高出低進與換股 PK），文末固定附純人類可讀之 `## 📋 決策錨點總表`，並落盤至 `finmind_reports/daily/{date}_morning_strategy.md`。
  * **Stage 2（`AI_MODEL_MID` + Vertex AI 原生 `response_schema`，`MORNING_BRIEF_EXTRACT` / `_S2`）**：以 `temperature=0.0` 精準萃取結構化 JSON，涵蓋 `intraday_playbook`（強彈／拉回／盤後檢驗）、`capital_efficiency_verdict`、`tp_upgrade_proposal`（僅供建議不覆寫鎖死錨點）與完整不截斷之 `next_day_memory_digest`（寫入 `recent_battle_log` 供隔日對答案）。
  * **高出低進安全墊、帳戶真實資金結構與價位階梯**：由 `01_Account_Statement` 即時計算 `wave_realized_log`、`wave_realized_pnl` 與 `wave_net_breakeven_price`（含已實現利潤之真實波段淨損益兩平價），新增台股 ±10% 合法 Tick 漲跌停（`compute_tw_daily_price_limits`）與由高至低排序之 `價位階梯`；狀態機新增 `RELOADED_AFTER_TRIM`（減碼後逢低回補），不新增 Google Sheet 欄位；並於 Stage 1 注入「帳戶真實資金與股票部位結構」（拆分波段追蹤池 vs 長投/其他股票庫存，搭配非阻塞 `TaishinClient.fetch_available_cash_safe()` 與選填 `.env` `TAISHIN_AVAILABLE_CASH_TWD`），徹底防範 AI 將未追蹤股票庫存誤判為閒置現金。
* **整合 `MY_STOCK (private/)` 雙層閱讀體驗（[`services/my_stock_publisher.py`](/services/my_stock_publisher.py)、[`web/private/index.html`](/web/private/index.html)）**：
  * `my_stock_publisher.py` 完整封裝 Stage 1 戰略書全文（`full_markdown`）與 Stage 2 多情境劇本／資金效率裁決／波段淨成本安全墊，並全面支援 `RELOADED_AFTER_TRIM`。
  * `web/private/index.html` 內建零外部依賴、全走 `document.createTextNode()` 之純 DOM 安全 Markdown 渲染器，主頁提供 `📜 閱讀完整盤前戰略書` 專屬閱讀視窗，各股 Drilldown Tab 1 同步呈現 `🎭 盤中多情境應對劇本`、`⚖️ 資金效率與換股裁決` 與 `💰 波段已實現戰果與淨成本安全墊`。
* **補充單元測試（[`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py)）**：新增 VIX 急挫反彈燈號、高出低進 `RELOADED_AFTER_TRIM` 與 `wave_net_breakeven_price`、台股漲跌停 Tick、以及兩階段 `MORNING_BRIEF_STRATEGY` ➔ `MORNING_BRIEF_EXTRACT` 端到端測試。

---

## [v6.3.0] - 2026-11-23
### ✨ 新增功能 — MY_STOCK 私人持股總覽與早晨戰情指揮中心（Phase 1 ~ Phase 3 全階段落地）
* **模式 B 端到端認證加密與雙向路徑隔離管線（[`services/my_stock_publisher.py`](/services/my_stock_publisher.py)、[`services/github_uploader.py`](/services/github_uploader.py)、[`services/portal_publisher.py`](/services/portal_publisher.py)、[`pyproject.toml`](/pyproject.toml)）**：
  * 顯式納入 `cryptography>=43.0.0`，實作「JSON ➔ Gzip (`mtime=0`) ➔ 4-byte 長度標頭＋隨機填充對齊 32 KB 倍數 ➔ `AES-256-GCM` (`PBKDF2-HMAC-SHA256` 600,000 iter、固定部署級 `MY_STOCK_KDF_SALT`、單檔獨立 12-byte 隨機 IV、AAD 路徑綁定)」端到端加密封裝，徹底防止長度側漏與跨檔調包。
  * 擴充 `sync_portal_batch()` 支援 `scope="public" | "private"` 雙向路徑隔離護欄：公開總部嚴禁觸碰 `charts/*` 與 `private/*`（同步於根目錄發布 `robots.txt` 禁止檢索 `/private/`）；私人發布強制 Path Allowlist 僅允許操作 `private/*`，自動清理超過 14 交易日之 `private/data/daily/*.enc`，並共用跨平台檔案鎖 `finmind_reports/.state/portal_publish.lock` 與固定零側漏 Commit Message (`chore(private): sync encrypted payload`)。
  * 落地本地晨報快取 `finmind_reports/.state/my_stock_morning_state.json` 與本地 14 日溫備份，支援同日三階段無損合併刷新與 `--rotate-all` 一鍵緊急全裝置金鑰輪換撤銷。
* **完整實戰交易核心與 0-Token 知行合一紀律引擎（[`services/my_stock_publisher.py`](/services/my_stock_publisher.py)）**：
  * **T+2 / T+1 / T+0 交割款三時槽拆解**：結合 `01_Account_Statement` 近 2 日成交明細與 `03_Settlement_And_PnL` 交叉彙總，嚴禁包含已廢棄之 `bank_balance` / `shortfall_alert` 欄位。
  * **0-Token 知行合一執行紀律檢核 (`evaluate_position_discipline`)**：自動比對 `recent_battle_log` 晨報指令／收盤觸價事實與對帳單實際成交，若昨日收盤破線未砍或達標 TP1 未鎖利，自動標註 `⚠️ 破線未砍` 並於隔日早盤強制升格為 P0 置頂警戒。
  * **v6.2.3 實戰資料全整合**：封裝三階分批子彈藍圖 (`Tier1~3` + `wave_buy_log`)、投信/外資 20d/60d VWAP 與 60 日 POC/下檔大量支撐節點、近 5 日逐日價量籌碼軌跡表、既有持股 `🔥 昨晚再度入榜` 偵測、機會池 `evaluate_candidate_exposure()` 汰弱換股配對（直接點名建議替換弱勢持股 `weakest_holding_to_swap`），以及冷資料包 `history_pnl.enc` 串接 `data/signal_audit.db` 實盤 vs 系統 `TOP_PICK` 回測勝率對照。
* **零外部依賴加密 SPA 與 PWA 前端（[`web/private/index.html`](/web/private/index.html)、[`web/private/manifest.webmanifest`](/web/private/manifest.webmanifest)）**：
  * 嚴格 CSP 與 `noindex, nofollow, noarchive`；以 Web Crypto API 衍生 `extractable: false` 之 `CryptoKey` 存於本機 `IndexedDB`，支援首次解鎖後跨日／F5 秒開免重登、800ms 暴力試探延遲與遠端金鑰輪換自動強制登出。
  * 完整實作 Zone 1～5、資金池三視角切換（全部 / 波段 / 長投）、**08:30 試撮／盤中現價單點覆寫 ＋ 頂部大盤跳空壓力測試滑桿 (`-5% ~ +5%`)**、**早盤一鍵掛單票匣（含底部靜態買賣總額加總）**、手動老闆鍵 (`H`) ＋ 切頁/閒置自動防窺遮罩、0050 五日進度燈與 12 週微笑曲線 SVG、個股 Drilldown 四大深度分頁（含多錨點優先權價格尺規、三階子彈進度卡、近 5 日晨報 vs 盤後事實時間軸、盤中加減碼/停利試算沙盤）、以及 Lazy Load `績效與風控` 分頁（次產業集中度 SVG、60 日高相關矩陣、月度損益 SVG 與知行合一對照表）。
* **排程與 CLI 無縫整合（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  * `morning-brief`、`eval-dca-0050` 與 `sync-memory` 全面遵循「先加密發布網頁、後推播 Discord（非阻塞降級）」，並於私人 Discord 推播首行附加乾淨的 `🔐 [開啟 MY_STOCK 私人戰情指揮中心](.../private/)` 連結；同時維持原有 Guardrail 6（`taishin_portfolio_service.py` 不直接匯入 `github_uploader`，強制由 `my_stock_publisher.py` 單一加密閘道出口）。
  * 新增 CLI 子命令：`gen-my-stock-secret`（僅印於終端不落盤）與 `publish-my-stock [--date] [--phase] [--dry-run] [--rotate-all] [--no-macro]`。
* **新增單元測試（[`tests/test_my_stock_publisher.py`](/tests/test_my_stock_publisher.py)）**：完整驗證 AES-256-GCM 加解密與 32 KB Padding、1-bit 竄改與 AAD 攔截、雙向路徑隔離、三時槽交割、0-Token 紀律檢核、汰弱換股配對、空庫存 0-Token 模式、全檔靜態明文掃描、金鑰輪換 (`--rotate-all`) 與前端 CSP／零外部依賴檢核。

---

## [v6.2.3] - 2026-11-23
### ✨ 新增功能 & 🔧 優化與修正 — 台新持股連續劇記憶閉環（22:45 ➔ 08:15 ➔ `portfolio-advisor` Skill）
* **擴充 `05_Position_Thesis_Memory` 三階建倉藍圖、波段分批買進帳本與滾動戰略日記（[`taishin/taishin_config.py`](/taishin/taishin_config.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  * `TAISHIN_SHEET_SCHEMAS["05_Position_Thesis_Memory"]` 尾端擴充 6 個欄位：`Allocation_Weight_Pct`、`Tier1_Entry_Plan`、`Tier2_Entry_Plan`、`Tier3_Entry_Plan`、`wave_buy_log`（波段分批買進紀錄）與 `recent_battle_log`（滾動戰略日記）。
  * **同日零股自動合併批次（`wave_buy_log`）**：`compute_holding_waves_from_statements()` 與 `_resolve_wave_buy_log()` 將同一交易日的多筆買單自動合併為同一批（如 `已買 1 批：第1批(2026-11-18) 買 50 股 @ 788.0 元`），並支援跨 7 日對帳單同步視窗增量合併；客觀記錄已買批次與原定 `Tier1~3` 計畫，由 AI 根據剩餘資金與支撐位導引**加碼價位區間與進場觸發條件**（不強行預設固定買進股數）。
  * **雙軌滾動戰略日記（`recent_battle_log`）**：置頂保留 `[YYYY-MM-DD 建倉]` 初始錨點，每日由 `08:15 morning-brief`（`AI_MODEL_HIGH`）寫入 `[YYYY-MM-DD 盤前晨報]`（操作標籤、防守價、掛單指令與劇本檢核），並由 `22:45 sync-memory` 以 **0-Token 純 Python** 寫入 `[YYYY-MM-DD 盤後事實]`（當日買賣或「無買賣操作（續抱 N 股）」＋收盤價、漲跌幅、均線位階＋外資/投信/融資單日變化），即使當日未交易亦完整保留連續 5 個交易日之「晨報預判 vs. 盤後事實」閉環。
  * **既有 `OPEN` 記憶卡無縫自動回補**：`reconcile_position_memory()` 針對已建倉之 `OPEN` / `TP1_PARTIAL_TAKEN` 記憶卡，若缺漏 `Tier1~3_Entry_Plan`、`wave_buy_log` 或 `recent_battle_log`，自動從歷史嚴選榜單、本地 `prices.csv` 近 10 日 K 線與 `.state/daily_chips/{stock_id}.csv` 回補完整日記與三階藍圖，且嚴格鎖死原 `initial_tp1` / `initial_tp2` / `initial_sl` 不漂移。
* **升級 `08:15 morning-brief` 注入「近 3~5 日美股＋近 5 日大盤融資＋個股近 5 日價量籌碼與下檔大量支撐定位包」（[`taishin/macro_context.py`](/taishin/macro_context.py)、[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`taishin/taishin_config.py`](/taishin/taishin_config.py)）**：
  * **國際美股近 3~5 日連續軌跡**：`fetch_yahoo_quote_snapshot()` 提取近 3~4 個美東交易日之收盤與單日漲跌幅序列（`recent_3d`、`trend_3d_str`），於 `fetch_global_macro_context()` 輸出 `近 3~5 日國際關鍵指標連續軌跡`（如 `SOX`、`TSM ADR`、`NVDA`、`VIX`、`TWD=X` 連續變化），讓晨報一眼判讀恐慌是在升溫還是鈍化。
  * **台股大盤與融資近 5 日軌跡**：`load_local_technical_context()` 呼叫 `build_market_daily_trend_block(..., days=5)` 注入 `market_regime["daily_trend_block_5d"]` 至晨報 Prompt Section 1。
  * **個股近 5 日價量籌碼表與下檔大量支撐定位器**：`build_strategic_tech_and_chip_package()` 新增 `table_days: int = 20` 參數（AI #3 維持 20 日，08:15 晨報傳入 `table_days=5`），為每檔嚴選庫存股注入近 5 日 OHLC/均線/KD/RSI/MACD/外資/投信/融資逐日小表，以及現價下方分價量最大支撐區（`Lower Support POC #1/#2`）、近 60 日爆量紅 K 防守低點、投信/外資 60d 買超成本均價（`VWAP`）、均線扣抵與相對大盤強弱（`RS / 60d Beta`）。
  * **昨晚嚴選再度入榜聯動（`find_latest_pick_reselection`）**：21:30 / 22:00 選股維持 100% 獨立客觀；當已持有之波段庫存股再度入選昨晚最新 `AI_Daily_Picks` 或 `Rebound_Watchlist` 時，於晨報 Section 2 新星榜加註 `📌【已在您的波段庫存中】`，並於該股持倉作戰卡自動附上 `🔥【昨晚最新 AI 嚴選再度入榜】` 與最新低接支撐參考（原建倉 `initial_tp1/tp2` 維持鎖死）。
  * **晨報 Prompt 新增「規則 0：連續劇記憶校準與三階分批子彈導引鐵則」**，並同步升級 `dump-context` 與 [`.agent/skills/portfolio-advisor/SKILL.md`](/.agent/skills/portfolio-advisor/SKILL.md)。
* **修復 `--dump-prompt-only` 庫存曝險載入參數錯誤（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：修正 `dump_strategic_layout_prompt_only()` 呼叫 `load_portfolio_exposure_inputs()` 時誤傳 `prices` DataFrame 之問題，改為正確傳入 `(daily_dir, _taxonomy_sector_resolver(config))`。
* **補充單元測試（[`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py)）**：涵蓋三階藍圖繼承、同日零股合併批次、盤前晨報＋盤後事實雙軌戰略日記、既有 `OPEN` 卡無縫回補、嚴選再度入榜標註與美股 3 日連續軌跡。

---

## [v6.2.2] - 2026-11-23
### 🔧 優化與修正 — 修復大盤融資餘額時間軸錯位 1 日 Bug 與 21:30 過期快取自動補刷
* **修復 `fetch_market_margin_snapshot()` 未核對官方交易日導致融資錯位 1 日之問題（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)）**：
  * 新增 `_parse_tw_api_date()`，並將 TWSE / TPEx 抓取順序調整為優先使用含「全市場合計列與明確交易日 (`date`)」之官方 RWD 端點（OpenAPI 作為備援），嚴格以 **API 實際交易日** 作為 key 寫入 `finmind_reports/.state/market_margin_history.json`，徹底根除 19:00 官方尚未公布當日融資時將前一日（T-1）數據硬寫為當日（T）所造成的 `+0.0` 假凍結與全表時間軸遞延。
  * **跨市公告不同步防呆**：若 TWSE 與 TPEx 公告日期不一致（例如僅單一市場更新 T 日），自動將較新市場退回使用其「前日餘額」對齊至較舊共同交易日，避免跨日混加。
  * **官方精確單日增減與過期標記**：優先直接採用 API 內建「前日餘額」計算並保存 `margin_chg_1d_yi`（同步供 `build_market_daily_trend_block()` 與 [`taishin_portfolio_service.py`](/taishin_portfolio_service.py) 0050 DCA 讀取）；回傳新增 `as_of_date` 與 `is_stale`，當為前一日舊資料時 `evaluate_market_regime()` 會在摘要中明確標註 `截至 MM/DD`。
* **修復 21:30 / 22:00 讀取 19:00 過期融資快取未刷新之問題（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)）**：
  * `fetch_or_load_market_regime()` 命中當日 `{date}_market_regime.json` 快取時，若發現快取內 `margin_info.date < today`，會自動重抓一次最新融資；一旦官方已公布當日數據即重算並覆寫更新快取。
* **修復 AI #3 戰略布局（`strategic_layout_trend` / `strategic_layout_rebound`）三階低接價位倒掛、破線前提衝突、美股重複計價與幻覺溫床（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`taishin/macro_context.py`](/taishin/macro_context.py)、[`quant/fundamental_config.py`](/quant/fundamental_config.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：
  * **破線防禦與三階單調性護欄**：修正 `build_strategic_tech_and_chip_package()` 預設三階公式，當個股急殺跌破 `17MA / 45MA` 時自動切換為「破線防禦模式」改依現價下方結構階梯定位，並於 Python 產出與 AI #3 解析後雙重強制 `現價 >= 第1批 > 第2批 > 第3批 > 硬停損`，徹底杜絕價位倒掛；同步於 Prompt 補齊破線分流規則與「暫緩追價觀望」逃生閥。
  * **補齊缺失數據並防腦補**：在基本面鐵底行明數印出「本業前瞻 EPS 與同業中位 PE 合理價」；`build_market_daily_trend_block()` 新增 OTC 櫃買指數近 5 日摘要（無 OTC 時明確聲明勿編造）；將 Prompt 與 20 日表標題之 `5MA` 修正為 `MA3`、簡體錯字修正為繁體，並將「三大法人」統一改為「**外資與投信**」，杜絕 AI 腦補自營商動向；於第一層補上「台新帳戶庫存共伴曝險降權規則」。
  * **美股時間軸防重複計價**：`fetch_global_macro_context()` 新增 `context_mode="post_market"` 與 `tw_latest_date` 參數，印出美東實際收盤日並於美股日期早於台股今日時自動附加防重複計價提醒，並移除盤後不合時宜之「早盤嚴防跳空」晨報用語。
  * **相對大盤強弱 (RS / 60日Beta)、近 8～12 週集保大戶濃縮摘要與 R/R < 1.5 留現金逃生閥**：
    * 新增 `compute_relative_strength_and_beta()` 純本地計算近 5 日 / 20 日超額報酬與 60 日 Beta 注入 AI #3（零外部配額）。
    * 新增 `summarize_tdcc_multiweek_trend()` 並擴充 `fetch_or_cache_tdcc_holding()` 至 12～13 週（95 天），依動態門檻（股價 `> 200` 或股本 `< 50` 億看 400 張，否則看 1000 張）輸出含基準日之單行濃縮摘要（大戶近 1/4/8 週增減與連增減週數、10 張以下散戶近 4 週變動、總股東人數近 4 週增減）。
    * AI #3 權重總和放寬為 `<= 100%`（未分配保留現金），新增 `action: "BUY_3TIER | WAIT_OBSERVE"` 與 `R/R < 1.5` 強制歸零權重保留現金觀望防呆；補齊「極端股災熔斷（VIX > 30 或費半 < -5% 總倉位壓低至 0%～20%）」與「集保僅有單週快照嚴禁腦補趨勢」規則。
    * 修正 `build_strategic_tech_and_chip_package()` 下檔大量支撐區過濾條件為 `區間上緣 <= 現價`（杜絕高於現價之套牢區誤標為下檔支撐），且區間上下緣相同時只印單一價位。
  * **新增 `--dump-prompt-only` 0-Token 全真預覽 CLI（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：`analyze-alignment` 與 `analyze-rebound` 支援 `--dump-prompt-only [--stocks 3293,2207]`，完整執行所有免費／快取資料流（日線、大盤融資、美股、法人與融資 60 日表／VWAP、TDCC 12 週集保、前瞻 EPS 與台新庫存共伴曝險）並匯出 AI #3 Prompt 至 `daily/{date}_preview_{mode}_prompt.md`，完全不呼叫任何 AI。
* **補充單元測試（[`tests/test_margin_features.py`](/tests/test_margin_features.py)、[`tests/test_rebound_v6.py`](/tests/test_rebound_v6.py)）**：新增 API 實際日期入帳防錯位、上市櫃跨日自動對齊、21:30 過期快取自動刷新、破線股三階防倒掛與前瞻 EPS 明數、OTC 防腦補、盤後美股防重複計價、RS/Beta 與近 8～12 週集保動態門檻摘要，以及 `R/R < 1.5` / `WAIT_OBSERVE` 留現金逃生閥等回歸測試。

---

## [v6.2.1] - 2026-11-19
### 🔧 優化與修正 — Discord 選股推播瘦身為單則精簡卡片、先發布網頁再推播，並修正晨報反彈新星篩選邏輯
* **修正 08:15 晨間報告「型態 A 反彈潛力新星」誤納 AI 剔除股之問題（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  * `build_fresh_top_picks_block()` 讀取 `Rebound_Watchlist` 時改為嚴格過濾僅納入已通過 AI 戰略布局（具合法 `Audit_Grade` 或 `Allocation_Weight_Pct > 0`，且排除 `REJECT`/`AVOID`/`FAIL`/`DROP`）之標的，並依 `Allocation_Weight_Pct`（降冪）→ `Audit_Grade` 評級階層（降冪）→ `potential_return_pct`（降冪）排序取前 3 檔；若當日無任何通過 AI 嚴選之反彈標的，則不再回退推薦純量化初篩股，改輸出明確無嚴選提示。
  * 補充單元測試（[`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py)）。
* **新增單則精簡 Discord 通知模式（`discord_compact_mode: true`）（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`finmind_scanner.json`](/finmind_scanner.json)）**：
  * 新增 `format_compact_pick_notification()`、`format_compact_alignment_notification()` 與 `format_compact_rebound_notification()`：19:00、21:30 與 22:00 公開選股推播全面瘦身為**單則精簡作戰卡片**（頂部戰情總部連結、大盤紅綠燈與總持倉水位、嚴選股三批低接價／TP1／停損／玩股網直達、觀察與避開檔數統計），完整藍紅軍長文與明細留存於戰情總部網頁與本機 `.md`；08:15 晨報、13:15 0050、22:45 記憶與 `/stock_ai` 維持完整推播不變。
* **調整發布順序（先網頁、後通知）**：19:00 `scan-all`、21:30 `analyze-alignment` 與 22:00 `analyze-rebound` 皆調整為先執行 `publish_portal_data()` 推送至 GitHub Pages 後再發送 Discord 推播，確保收到通知當下點開總部連結即為最新資料。
* **補充單元測試（[`tests/test_v62_step3_portal_publisher.py`](/tests/test_v62_step3_portal_publisher.py)）**。

---

## [v6.2.0] - 2026-11-19
### ✨ 新增功能 — SASD v6.2.0 Step 3 & Step 4（量化戰情總部網頁、GitHub Git Trees 單次發布與 30 交易日自動清理）
* **Step 3 — 新增 GitHub Git Trees API 單次批次同步（[`services/github_uploader.py`](/services/github_uploader.py)）**：
  * 新增 `sync_portal_batch()` 與 `get_github_pages_base_url()`，單一 Commit 完成多檔上傳與過期 `data/daily/*.json` 刪除（`sha: null`）。
  * 內建 Git Blob SHA 本地比對（未變動檔案如未改版之 `index.html` 自動略過）、HTTP `422` non-fast-forward 併發衝突自動重試（最多 3 次）與 `charts/` 永久保留硬性護欄（絕不刪除任何個股戰情室 HTML）。
* **Step 3 — 新增量化戰情總部資料打包與發布模組（[`services/portal_publisher.py`](/services/portal_publisher.py)）**：
  * 本地唯一事實來源全量重建近 30 個交易日之 `data/daily/YYYY-MM-DD.json`、`data/manifest.json`（含近 30 日勝率摘要與跨策略＋`/stock_ai` 手動查詢搜尋索引）與永久統計 `data/audit_summary.json`（週／月／策略別勝率與獲利因子），並於 `web/index.html` 存在時自動納入發布。
  * 透過跨平台檔案鎖 `finmind_reports/.state/portal_publish.lock`（Linux `fcntl` / Windows `msvcrt`）防止 21:30 與 22:00 併發發布衝突；發布失敗僅記 `[warn]` 絕不中斷主流程。
  * 19:00 剛掃完尚未跑 21:30 AI 時自動輸出 `status: "PENDING_AI"` 與 `⏳ 等待 21:30 AI 審計` 初選清單；歷史日期自動組裝買點命中、TP1/TP2/停損、洗盤穿價與錯殺飆股等白話徽章。
* **Step 3 — 排程、`/stock_ai` 與 CLI 整合（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`services/stock_ai_command.py`](/services/stock_ai_command.py)、[`finmind_scanner.json`](/finmind_scanner.json)）**：
  * 於 19:00 `scan-all`、21:30 `analyze-alignment` 與 22:00 `analyze-rebound` 結尾自動觸發 `publish_portal_data()`（由 `enable_portal_publish` 與 `portal_retention_trading_days` 控管）；`/stock_ai` 單股查詢自動透過 `record_manual_stock_ai_query()` 收錄至搜尋索引。
  * 新增 CLI 子命令 `publish-portal [--date YYYY-MM-DD] [--dry-run]` 供隨時本地預覽或手動發布。
* **Step 4 — 建置純唯讀量化戰情總部前端與 Discord 頂部入口連結（[`web/index.html`](/web/index.html)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)）**：
  * 撰寫零外部依賴暗黑看盤風格單頁戰情總部 `web/index.html`，支援近 30 日日曆切換（含 `?date=` 深層連結）、跨策略與 `/stock_ai` 即時搜尋、動態策略分頁、可展開長期週／月統計、T+0「明日掛單作戰模式」與 T+1+「預估 vs. 實際對答案模式」自動切換、紅燈空手防禦橫幅、外部看盤唯一玩股網直達鈕及 `cache: "no-store"` 防快取機制。
  * 實作 `768px` RWD 差異化體驗：電腦版採右側滑出抽屜內嵌戰情室＋雙欄對照＋完整 7 點交錯價格尺規；手機版（含 Discord 內建瀏覽器）改直接開新分頁瀏覽戰情室＋單欄堆疊＋3 錨點簡化進度條，避免雙層捲動卡死與標籤重疊。
  * 於 19:00、21:30 與 22:00 每日 Discord 推播報告第一行自動附上 `🌐 [開啟今日量化戰情總部](.../?date=YYYY-MM-DD)`。
* **新增單元測試（[`tests/test_v62_step3_portal_publisher.py`](/tests/test_v62_step3_portal_publisher.py)）**。

---

## [v6.2.0-phase1] - 2026-11-19
### ✨ 新增功能 & 🔧 優化與修正 — SASD v6.2.0 Step 1 & Step 2（玩股網直達連結、K 線點位標線與事後對答案引擎升級）
* **Step 2 — 升級 `signal_audit.db` 事後對答案引擎與修復 v6.1 留痕 Bug（[`quant/signal_audit_service.py`](/quant/signal_audit_service.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)）**：
  * **資料表重建遷移與自動備份**：`SignalAuditStore._ensure_schema()` 偵測舊版 `UNIQUE (signal_date, stock_id)` 資料表時，自動備份為 `signal_audit.db.bak_YYYYMMDD` 並於單一交易內無痛遷移至新結構 `UNIQUE (signal_date, strategy_id, stock_id)`，擴充 `strategy_id`、`pick_category`（`TOP_PICK` / `WATCHLIST` / `AVOID`）、`tier1/2/3_entry_price`、`tp2_price`、`filled_tiers_text`、`period_high_price`、`period_low_price`、`latest_close_price` 與 `bars_elapsed` 欄位（同步更新 `Signal_Audit_Log` Google Sheets 表頭）。
  * **三批低接 5 交易日判定與 TP2 延伸觀察**：將 `PULLBACK_FILL_WINDOW` 統一由 3 日改為 **5 個交易日**，`evaluate_forward_path()` 支援三批（30%/40%/30%）各自觸價與權重正規化加權成本計算、即時記錄期間高低價，並於觸及 TP1 後持續觀察至 T+10 是否觸及 TP2（勝率與獲利因子維持保守 TP1 口徑）；新增 `parse_plan_price()` 過濾非價格數字並自動退回 Python 確定性錨點。
  * **修復 `execute_v61_quality_and_strategic_pipeline()` 留痕鍵名不一致 Bug**：改以 `_record_v62_decision_signals()` 正確寫入 `21:30`（`alignment_2130`）與 `22:00`（`rebound_2200`）之 `Top Picks`、`Watchlist` 與 `Avoid`（含 Stage 0 預篩淘汰股）；`run_signal_audit_backfill()` 於啟用 FinMind 備援時套用 `FinMindRequestLimiter` 速率控管。
* **Step 1 — 植入玩股網唯一外部看盤入口與 K 線目標價/低接區/停損標線（[`quant/chart_generator.py`](/quant/chart_generator.py)、[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`services/stock_ai_command.py`](/services/stock_ai_command.py)）**：
  * 統一外部看盤連結僅保留 **玩股網技術線圖**（`https://www.wantgoo.com/stock/{stock_id}/technical-chart`），同步植入每日 Discord 選股推播 `_links()`、`/stock_ai` 互動按鈕 `StockWarRoomView` 與戰情室網頁頂部導覽列。
  * `chart_generator.py` 新增 `_add_trade_level_overlays()`，於個股 Plotly K 線主圖自動疊加 **TP1 綠虛線**、**TP2 淺綠點線**、**低接支撐區藍框 (`add_hrect`)** 與 **硬停損紅虛線**；`alignment_ai_picker.py` 對每日嚴選股自動帶入確定性價位重新發布戰情室，`/stock_ai` 亦自動從 `trade_plan` 解析標線。
* **新增單元測試（[`tests/test_v62_step1_and_step2.py`](/tests/test_v62_step1_and_step2.py)）**：涵蓋舊版 DB 自動備份遷移、價格解析、三批 5 日加權成交與 TP2 判定、Top/Watchlist/Avoid 留痕、玩股網連結與 Plotly K 線標線渲染。

---

## [v6.1.2] - 2026-11-18
### 🔧 優化與修正 — 修復 Discord 報告單一區塊超過 2000 字元導致 HTTP 400 推播失敗
* **修復 `format_pick_report` 與 `post_messages_to_discord` 超長訊息分段（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`tests/test_alignment_ai_picker.py`](/tests/test_alignment_ai_picker.py)）**：
  * 修正當 `avoid` / `watchlist` 多檔列舉、`top_picks` 或 `raw_text` 單一區塊長度超過 `DISCORD_CHUNK_LIMIT`（1800 字元）時未自動依行切分，導致單則訊息突破 Discord 2000 字元上限（HTTP 400 `BASE_TYPE_MAX_LENGTH`）之問題。
  * 新增共用切分輔助函式 `_split_text_to_limit()`，於 `format_pick_report()` 依行界線自動拆分為多個 `<= 1800` 字元續篇區塊，並於 `post_messages_to_discord()` 推播前再次確保每則訊息皆 `<= 2000` 字元且正確回覆首則訊息。
  * 擴充 `tests/test_alignment_ai_picker.py` 單元測試驗證 11 檔長原因 `avoid`、`raw_text` 回退與超長單則推播自動分段行為。

---

## [v6.0.2] - 2026-11-17
### 🔧 優化與修正 — 移除早期測試用伺服器心跳與台北天氣功能
* **移除伺服器 6 小時心跳與台北天氣排程／指令（[`bot_server.py`](/bot_server.py)、[`services/bot.py`](/services/bot.py)、[`services/__init__.py`](/services/__init__.py)、[`.env.example`](/.env.example)）**：
  * 刪除 `services/weather_service.py`（Open-Meteo 氣象抓取與 `/weather` 指令）。
  * 移除 `bot_server.py` 的 `scheduled_task`（每 6 小時心跳通知）、`daily_weather_task`（每日 08:00 天氣推播）及 `register_weather_command` 註冊與未使用之 `ANNOUNCE_CHANNEL_ID`、`GCP_VM_SERVER_CHANNEL_ID` 設定。
  * 移除 `services/bot.py` 中的 `register_weather_command`。
  * 將 `tests/test_ai_weather.py` 移除氣象測試並更名為 [`tests/test_ai_service.py`](/tests/test_ai_service.py)。
  * 同步更新 [`README.md`](/README.md) 與 [`discord_service_sasd.md`](/discord_service_sasd.md)。

---

## [v6.1.1] - 2026-11-18
### 🔧 優化與修正 — 統一三級 AI 模型變數 (`AI_MODEL_BASE / MID / HIGH`)、修復 SASD v6.1 總經/曝險錯誤，並放寬 Batch 逾時至 2 小時
* **統一全系統 AI 模型環境變數為三級分層（[`services/ai_service.py`](/services/ai_service.py)、[`quant/taxonomy_service.py`](/quant/taxonomy_service.py)、[`.env.example`](/.env.example)）**：
  * 移除原本互相覆蓋的 7 個舊變數，統一改以 **`AI_MODEL_BASE`**（基礎輕量：`/ai`、`TAXONOMY`）、**`AI_MODEL_MID`**（中級主力：`/stock_ai`、AI #1 單股財報、`22:45 sync-memory`）與 **`AI_MODEL_HIGH`**（高級旗艦：AI #2 績優選拔、AI #3 戰略低接、`08:15` 開盤晨報）控管，程式碼仍完整保留舊變數向後相容 fallback。
  * 同步修正 `.env.example` 去除會觸發 `404 NOT_FOUND` 的舊預設值 `gemini-2.5-pro` 與 `gemini-2.5-flash-lite`。
* **修復 22:00 `rebound-ai` AI #2/#3 執行期錯誤（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：
  * 修正 `execute_v61_quality_and_strategic_pipeline()` 誤匯入不存在之 `fetch_macro_context(..., as_of=...)`，改為正確呼叫 `taishin.macro_context.fetch_global_macro_context()`。
  * 修正 `evaluate_candidate_exposure()` 傳入不存在之關鍵字參數 `candidate_id` / `candidate_name` / `candidate_sector`，對齊實際簽章 `(sid, sub_ind, holdings, candidate_prices=..., holding_prices=...)`。
* **放寬 Vertex AI Batch 逾時上限至 2 小時 / `7200` 秒（[`services/ai_service.py`](/services/ai_service.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`finmind_scanner.json`](/finmind_scanner.json)、[`.env.example`](/.env.example)）**：
  * 針對 21:30 `finmind-ai-pick` 遇 GCP 尖峰排隊逾時（`1813.9s > 1800.0s`）失敗問題，將 `DEFAULT_VERTEX_BATCH_TIMEOUT_SECONDS` 由 `1800.0`（30 分鐘）調升至 `7200.0`（2 小時），並支援透過 `finmind_scanner.json` (`vertex_batch_timeout_seconds`) 與 `.env` (`VERTEX_BATCH_TIMEOUT_SECONDS`) 覆寫，全面串接至 Stage 1、AI #2 (`run_quality_selection`) 與 AI #3 (`run_strategic_entry_planner`)。
* **新增端到端測試（[`tests/test_rebound_v6.py`](/tests/test_rebound_v6.py)）**：新增 `test_v61_execute_pipeline_end_to_end_and_batch_timeout_2h` 驗證真實匯入、函式簽章與 2 小時逾時設定。

---

## [v6.1.0] - 2026-11-17
### ✨ 新增功能 & 🔧 優化與修正 — SASD v6.1 三階段專職分工（「績優股選拔」與「戰略回檔低接＋雙層籌碼分配」徹底解耦）
* **重構盤後 AI 選股為三階段 Vertex AI Batch 專職分工架構（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`quant/fundamental_config.py`](/quant/fundamental_config.py)）**：
  * **AI #1 (`STAGE1_DIAGNOSIS`)**：移除 `PROMPT_TEMPLATES["full_diagnosis"]` 中因 17MA 短線下彎而抹殺基本面體質評分並強制歸入觀望避開之條款，讓 21:30 順勢、22:00 反彈與 `/stock_ai` 能完美共用單股財報快取。
  * **AI #2 (`run_quality_selection` — 跨股績優股選拔委員會）**：以 `gemini-4-argon`（Vertex AI Batch 單一跨股請求，`AI_PICK_QUALITY_SELECT` / `REBOUND_QUALITY_SELECT`）取代原本單股盲砍的 `RED_BLUE_AUDIT`，純看基本面三率/FCF（45%）、法說未來性與話題催化劑（35%）及法人大戶底氣（20%），豁免大盤紅燈與短線乖離，精選出 Top 3~5 檔真績優股，並修復重複注入 `【基本面與前瞻估值審計摘要】` 之問題。
  * **AI #3 (`run_strategic_entry_planner` — 戰略低接點位與雙層籌碼分配軍師）**：僅針對 AI #2 入選的 Top 3~5 檔績優股，依 21:30 順勢版（`strategic_layout_trend`）與 22:00 反彈版（`strategic_layout_rebound`，17MA 為上方 TP1 反壓）兩套專屬戰術 Prompt，產出 **第一層（建議總持倉水位 `recommended_total_exposure_pct` ＋ 各股資金權重 `Allocation_Weight_Pct`）** 與 **第二層（嚴禁現價追高之第 1 批 30% 試單、第 2 批 40% 核心、第 3 批 30% 黃金坑回檔掛單價與觸發條件）**。
* **新增 20 日逐日價量均線指標籌碼合一表與「三大大量支撐定位器」（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`quant/fundamental_cache.py`](/quant/fundamental_cache.py)）**：
  * `add_momentum_indicators()` 擴充純向量化 `RSI14`、`MACD_DIF`、`MACD_DEA` 與布林通道（`BB_MID`、`BB_UPPER`、`BB_LOWER`）。
  * `FundamentalCacheManager` 新增 `_save_daily_chip_history()` 與 `get_daily_chip_history()`，保留近 60 日逐日三大法人與個股融資融券明細至本地快取 `finmind_reports/.state/daily_chips/{stock_id}.csv`。
  * 新增 `build_strategic_tech_and_chip_package()` 與 `build_market_daily_trend_block()`，自動組裝個股「近 20 日 OHLC+影線+成交量+五線歷史均線+KD/RSI14/MACD+三大法人+個股融資逐日對齊大表」、提煉「三大大量支撐定位器（60日分價量 POC/VAH/VAL 與現價下方最大量支撐區 Lower Support POC #1/#2、近60日爆量紅K/長下影承接防守低點、投信/外資 20d/60d 買超加權成本均價 VWAP）」、未回補跳空缺口、五線均線未來 5 日扣抵價、基本面價值鐵底價、台股大盤近 10 日趨勢與隔夜美股七大指標（`SOX/IXIC/GSPC/TSM/NVDA/VIX/TWD`）。
  * `SHEET_SCHEMAS["AI_Daily_Picks"]` 與 `SHEET_SCHEMAS["Rebound_Watchlist"]` 擴充 `Allocation_Weight_Pct`、`Tier1_Entry_Plan`、`Tier2_Entry_Plan`、`Tier3_Entry_Plan` 四欄（由 `ensure_workbook_schema()` 自動於試算表尾端新增）。
* **BigQuery AI 日誌 `task_type` 全來源區分（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`quant/taxonomy_service.py`](/quant/taxonomy_service.py)、[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)、[`services/stock_ai_command.py`](/services/stock_ai_command.py)）**：
  * 21:30 順勢選股寫入 `AI_PICK_TAXONOMY`、`AI_PICK_STAGE1_DIAGNOSIS` / `AI_PICK_STAGE1_GROUNDING`、`AI_PICK_QUALITY_SELECT`、`AI_PICK_STRATEGIC_LAYOUT`。
  * 22:00 型態 A 反彈選股寫入 `REBOUND_TAXONOMY`、`REBOUND_STAGE1_DIAGNOSIS` / `REBOUND_STAGE1_GROUNDING`、`REBOUND_QUALITY_SELECT`、`REBOUND_STRATEGIC_LAYOUT`。
  * Discord `/stock_ai` 即時指令改寫入 `STOCK_AI_CMD_DIAGNOSIS`、`STOCK_AI_CMD_QUERY`、`STOCK_AI_CMD_COMPARE` 與 `STOCK_AI_CMD_TAXONOMY`。
* **`/stock_ai` `tier` 選項與說明文字改由 `.env` 模型設定動態產生（[`services/stock_ai_command.py`](/services/stock_ai_command.py)）**：
  * 移除寫死的 `"標準 (3.8 Flash)"` 與 `"大師 (ARGON)"`，改於註冊指令時讀取 `get_stage1_model()`（`STAGE1_MODEL`）與 `get_vertex_stage1_model()`（`VERTEX_STAGE1_MODEL`），動態組合 `標準 (<model>)` 與 `大師 (<model>)` 顯示名稱（內部值分別為 `"standard"` / `"master"`），並確保不超過 Discord 100 字元上限。
* **新增單元測試（[`tests/test_stock_ai_command.py`](/tests/test_stock_ai_command.py)）**。

---

## [v6.0.0] - 2026-11-16
### ✨ 新增功能 & 🔧 優化與修正 — SASD v6.0 型態 A 反彈雙劇本引擎、三層結構錨點、籌碼/基本面修復與紅藍軍全鏈路貫通
* **修復 `01_Monthly_Revenue` 月增率 100 倍放大失真與戰略擴產負 FCF 豁免（[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)）**：
  * 新增 `_normalize_monthly_revenue_pcts()`，於讀取月營收資料時以相鄰月份營收驗算 `mom_pct`，自動修正 Google Sheets 百分比格式導致的 100 倍放大誤差（如 `55.00%` 還原為 `0.55`），並同步套用於 `compute_fundamental_features()`、`build_markdown_context()` 與 `build_quant_snapshot()`。
  * 新增 `_evaluate_fcf_capex_semantics()` 與 `FundamentalFeatureSummary.fcf_semantics`：當單季 `FCF < 0` 但同時滿足 `OCF/NI >= 90%`、`|CapEx| >= 0.8 × OCF` 且營收 YoY `>= 15%` 時，標註為 `STRATEGIC_CAPEX_EXPANSION`（戰略性資本支出擴產），禁止初篩與 AI 誤判扣分。
* **升級雙劇本反彈掃描器與反彈確定性錨點選單（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)）**：
  * `add_moving_averages()` 擴充純向量化 `K9`、`D9`（9 日 KD）與 `MACD_OSC`（12, 26, 9 柱狀體）。
  * `classify_rebound_signal()` 支撐均線擴充至 `(45MA, 117MA, 189MA)`（含權值股深跌特例），並拆分為 **R1 (`REBOUND_TOUCH_HOLD`)**（當日回踩止穩 + 連跌 MACD 綠柱擴大且 KD 死叉防接刀）與 **R2 (`W_BOTTOM_PULLBACK_SETUP`)**（近 12 日觸及長均線左腳見底 + KD 金叉 + MACD 改善 + 逼近上壓量縮/上影線預掛右腳）。
  * 新增 `round_tw_tick()`、`_snap_to_psychological_support()`（整數關卡 1% 內磁吸）與 `compute_rebound_trade_setup()`，產出買進區間、硬停損、TP1、風報比與三層結構錨點選單（積極防線 / 0.786 洗盤防線 / 極限左腳防線）。
* **籌碼四象限土洋對作修正與 Python 100 分制反彈菁英預篩（[`quant/fundamental_cache.py`](/quant/fundamental_cache.py)、[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：
  * `_sync_chip_summary()` 提前讀取 TDCC 千張大戶資料，當三大法人 5D 賣超且融資增加、但 `投信 5D 買超 >= 500 張` 且 `(融資使用率 < 6% 或 千張大戶 >= 70%)` 時，標註為 `🛡️土洋對作/投信鎖碼護盤(投信買+大戶穩)`；`build_hard_warnings()` 同步豁免該情境。
  * 新增 `prefilter_rebound_candidates()`（技術 25 + 籌碼 40 + 基本面 35 = 100 分制），篩選 Top 12 菁英標的進入 AI 審計。
* **全鏈路貫通 `run_rebound_pipeline()` 紅藍軍審計、`Rebound_Watchlist` 擴充與晨報記憶歸因（[`quant/fundamental_config.py`](/quant/fundamental_config.py)、[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`finmind_scanner.json`](/finmind_scanner.json)）**：
  * `SHEET_SCHEMAS["Rebound_Watchlist"]` 與 `build_rebound_watchlist_rows()` 擴充 `rebound_subtype` 與 9 個確定性紅藍軍審計欄位（`Audit_Grade`、`Execution_Tactic`、`Ideal_Buy_Or_Ref`、`Chase_Limit_Price`、`Hard_Stop_Loss`、`TP1_Target_Or_POC`、`Deterministic_RR`、`Bear_Case_Warning`、`Invalidation_Triggers`），且於未啟動 AI 時亦自動填入 `compute_rebound_trade_setup()` 確定性點位。
  * `taishin_portfolio_service.py` 的 `attribute_new_buy_to_pick()` 與 `build_fresh_top_picks_block()` 同步繼承 `Rebound_Watchlist` 之 `Hard_Stop_Loss`、`TP1_Target_Or_POC` 與 `Ideal_Buy_Or_Ref` 寫入 `05_Position_Thesis_Memory`。
  * `get_hard_screen_metrics()` 補齊 `trust_net_buy_5d_lots` 與 `tdcc_1000_lots_pct`；`_score_rebound_candidate()` 加入日期排序、月營收正規化與 Stage 0 硬傷扣分；`finmind_scanner.json` 啟用 `rebound_auto_run_ai: true` 並設定 `rebound_ai_min_candidates: 1`、`rebound_prefilter_top_n: 12`。
  * `run_audit_stage(..., selection_mode="rebound")` 串接 `compute_rebound_trade_setup()` 與三層錨點選單；`apply_audit_to_decision(..., selection_mode="rebound")` 保留 AI 規劃之分批買進與停利價，僅於缺漏時補齊 Python 確定性點位。
  * `_apply_portfolio_prompt_overrides(..., selection_mode="rebound")` 直接注入反彈雙劇本、三層錨點分批建倉、賣壓歸因錯殺辨識與法說事件 If-Then 應變預案規則。
* **新增單元測試（[`tests/test_rebound_v6.py`](/tests/test_rebound_v6.py)）**。

---

## [v5.9.3] - 2026-11-16
### ✨ 新增功能 & 🔧 優化與修正 — 紅藍軍審計 Vertex Batch 化、Stage 1 結論注入與單位/族群廣度資料斷鏈修復
* **Pass 1 紅藍軍審計 (`RED_BLUE_AUDIT`) 升級支援 Vertex AI Batch 與 Stage 1 結論注入（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：
  * `run_red_blue_audit()` 新增 `use_vertex_batch`、`poll_interval`、`target_date` 參數，預設使用 `get_vertex_batch_stage1_model()`（`gemini-3.8-flash`），於 `use_vertex_batch=True` 時將每檔候選股獨立為單筆 Batch Request（`custom_id` 為 `stock_id`），失敗時自動退回即時模式；`_audit_batch()` 改以 `|` 串接多檔 `stock_id` 避免 BigQuery/Pandas 誤判千分位整數。
  * `run_audit_stage()` 新增 `stage1_results`、`use_vertex_batch`、`poll_interval` 參數，強制將 Stage 1 量化財務快照 (`snapshot`) 與單股財報審計結論 (`summary`) 注入審計資料卡消除盲審，並調整 `micro_lines` 大盤雙指數氣候描述。
  * `run_pipeline()` 呼叫 `run_audit_stage()` 時改以 `get_vertex_batch_stage1_model()` 並傳入 `stage1_results=results`、`use_vertex_batch=stage1_batch` 與 `poll_interval=batch_poll`。
* **修復百萬元股本／淨利單位換算（[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)）**：
  * `_extract_quarter_eps_and_ni()` 於 `0 < abs(ni_val) < 1e6` 且 `abs(eps_val) >= 0.05`（`abs(ni_val / eps_val) < 1e5`）時自動乘以 `1e6` 還原為「元」。
  * `FundamentalAnalyzer.compute_fundamental_features()` 讀取 `capital_stock` 時，若 `0 < paid_in_capital_twd < 1e7` 自動乘以 `1e6` 轉為「元」，修復前瞻 EPS 與集保大戶估算。
* **修復細分產業廣度「共 1 檔」盲區（[`quant/taxonomy_service.py`](/quant/taxonomy_service.py)）**：
  * `compute_sector_breadth()` 當 `sub_industry` 匹配樣本數 `< 3` 檔時，依序自動回退至 `official_industry` 或 `sector_group` 計算資金共振度與同業報酬 PR 值。
* **事後審計分頁更名為 `Signal_Audit_Log` 並校正 SASD 架構文件（[`quant/signal_audit_service.py`](/quant/signal_audit_service.py)、[`finmind_scanner.json`](/finmind_scanner.json)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`discord_service_sasd.md`](/discord_service_sasd.md)、[`README.md`](/README.md)）**：
  * 將 `SIGNAL_AUDIT_GSHEET_TAB` 與 `signal_audit_gsheet_tab_name` 預設值由 `09_Signal_Audit_Log` 統一更名為 `Signal_Audit_Log`（與編號 `00~08` 核心快取表區隔）。
  * 全面校準 [`discord_service_sasd.md`](/discord_service_sasd.md) 第 2.3、3.2、3.4、4.1、4.2、4.5 節，刪除過時之 `09_Shareholding_Dispersion` / `10_SubSector_Taxonomy` / `11_Guidance_Claims` / `12_AI_Diagnosis_Cache` 與 `Google Search Grounding` 描述，100% 對齊 `SHEET_SCHEMAS` 實作並揭露 FinMind 免費版 `TaiwanStockHoldingSharesPer` 權限限制。
* **串接 TDCC 官方免費 Open Data 並擴充至 `07_Chip_Summary`（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`quant/fundamental_config.py`](/quant/fundamental_config.py)、[`quant/fundamental_cache.py`](/quant/fundamental_cache.py)、[`scripts/fetch_tdcc_opendata.py`](/scripts/fetch_tdcc_opendata.py)、[`scripts/inspect_stock_report.py`](/scripts/inspect_stock_report.py)）**：
  * 新增 `fetch_tdcc_opendata_map()` 串接台灣集保結算所官方免費 CSV（`https://opendata.tdcc.com.tw/getOD.ashx?id=1-5`，強制走 IPv4 並帶標準瀏覽器 Header 避免美國 GCP 機房觸發 302 轉向被擋，預設 timeout 60s；每日快取於 `tdcc_opendata_latest.json`），並讓 `fetch_or_cache_tdcc_holding()` 於 FinMind 免費版權限不足時自動回退至 TDCC Open Data。
  * `07_Chip_Summary` 擴充 `tdcc_date`、`tdcc_400_lots_pct`、`tdcc_1000_lots_pct`、`tdcc_1000_lots_diff_pct` 與 `tdcc_total_shareholders` 五欄，並同步於 `FundamentalAnalyzer.build_markdown_context()` 表 6 餵入 `/stock_ai` 與 Stage 1 診斷。
  * 新增測試與查詢腳本 `scripts/fetch_tdcc_opendata.py` 與 `scripts/inspect_stock_report.py`。
* **同步更新單元測試（[`tests/test_bq_ai_logging.py`](/tests/test_bq_ai_logging.py)、[`tests/test_alignment_ai_picker.py`](/tests/test_alignment_ai_picker.py)、[`tests/test_fundamental_analyzer.py`](/tests/test_fundamental_analyzer.py)、[`tests/test_taxonomy_and_prefilter.py`](/tests/test_taxonomy_and_prefilter.py)）**。

---

## [v5.9.2] - 2026-11-16
### ✨ 新增功能 & 🔧 優化與修正 — 機構級財經新聞白名單與標題殺手過濾器
* **國際盤與總經新聞檢索淨化（[`taishin/macro_context.py`](/taishin/macro_context.py)）**：
  * 更新 `GOOGLE_NEWS_MACRO_RSS_URL` 鎖定機構級通訊社與原生財經媒體（鉅亨網、MoneyDJ、財經M平方、中央社、路透、彭博、華爾街日報、經濟日報、工商時報、Reuters、Bloomberg、CNBC）。
  * 新增 `TRUSTED_MACRO_SOURCES` 與 `_is_trusted_macro_item()`，並擴充 `_MACRO_NOISE_PATTERNS` 封殺綜合電視台農場、娛樂八卦與標題黨句型；`fetch_macro_news_headlines()` 採 Tier-1 機構新聞優先、非黑名單備援。
* **台股個股新聞、MOPS 重訊與法說展望白名單化（[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)）**：
  * 擴充 `NOISE_TITLE_PATTERNS` 並新增 `BLACKLISTED_MEDIA_SOURCES`、`TRUSTED_TW_STOCK_MEDIA_KEYWORDS` 與 `_detect_institutional_source_tier()`；升級 `filter_and_clean_rss()` 自動剔除低含金量媒體並將 Tier-1 機構級來源排序置頂。
  * 升級 `fetch_free_stock_news_and_search()` 與 `fetch_earnings_call_and_outlook()` 的 Google News 檢索詞限定機構級財經媒體。
* **Pass 1 紅藍軍審計與晨間作戰室新聞源對齊（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  * `run_audit_stage()` 改以 Yahoo 個股 RSS + `filter_and_clean_rss()` 為主源，不足時再查限定媒體之 Google News RSS。
  * `load_public_deep_fundamental_context()` 串接 `filter_and_clean_rss()` 過濾個股近期新聞並附帶媒體來源標籤。
* **擴充單元測試（[`tests/test_fundamental_analyzer.py`](/tests/test_fundamental_analyzer.py)、[`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py)）**。

---

## [v5.9.0 / v5.9.1] - 2026-11-12
### ✨ 新增功能 & 🔧 架構升級 — 全鏈路武器掛載、瑤姐主動式 AI 授權與防衝突補丁
* **解除 `_enforce_post_audit_guards()` 死板硬攔截，改為風險標註授權 CIO 決策（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：
  * `_enforce_post_audit_guards()` 不再將低風報比、處置過熱、大盤紅燈或產業廣度偏低之候選股強制覆寫為 `REJECT_TRAP`，改為將量化風險觀察附加至 `conflict_resolution_reasoning` 與 `bear_case_flaws` 供 Stage 2 CIO 綜合裁量（僅保留 `PORTFOLIO_SWAP_ONLY` 與處置股改採 `STYLE_B_PULLBACK_LIMIT`）。
  * `AUDITOR_SYSTEM_PROMPT` 同步調整第 3、5 條鐵律（低風報比改採 `STYLE_B_PULLBACK_LIMIT`、換股優於現股改採 `PORTFOLIO_SWAP_ONLY`），避免 Pass 1 與 Pass 2 邏輯衝突；`apply_audit_to_decision()` 補齊 TP1/TP2 防倒掛機制（若原 `target_price_2 <= py_tp1` 自動順延 `+8%`）；`enforce_regime_quotas()` 於紅燈 `max_rb == 0` 時豁免保留 1 檔 `score >= 85` 之高分突破龍頭。
  * `build_audit_record()` 與 `run_audit_stage()` 新增 `Microstructure_Summary`（籌碼微結構與融資效率）與 `Recent_News_Reactions`（近 3 則新聞與量價反應標籤）；`run_rebound_pipeline()` 維持輕量 `analyzer.build_quant_snapshot()` 注入而不誤調 `17MA` 順勢點位審計。
* **升級 Stage 2 選股總裁決 Prompt（[`quant/fundamental_config.py`](/quant/fundamental_config.py)）**：
  * `PROMPT_TEMPLATES["portfolio_selection"]` 全面導入瑤姐 CIO/CRO 主動式視角：授權綜合權衡紅藍軍報告、本業前瞻 EPS / 同業 PE 比值 / QTD Run-Rate、集保 400/1000 張大戶與新聞利多出貨訊號，不再因單一量化瑕疵錯殺長線主流強勢股。
* **晨間作戰室掛載全 9 大武器與雙核心大盤路由（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  * `load_local_technical_context()` 新增同細分產業 17MA 資金廣度 (`sector_breadth_pct`)、處置過熱雷達 (`disposition_tag`)，並於本地快取缺少 `regime_quota` 時自動呼叫 `RegimeRouter.fetch_live_dual_regime()` 補齊加權 + 櫃買 OTC 雙核心與外資期貨淨空單狀態。
  * `load_public_deep_fundamental_context()` 改以 `FundamentalCacheManager` + `FundamentalAnalyzer` 串接 `compute_fundamental_features()`（Phase 2 本業前瞻 EPS / Sector PE Ratio / QTD Run-Rate / 三率趨勢語意）、`evaluate_weekly_tdcc_anchor()`（週集保 400/1000 張大戶）、`classify_daily_margin_efficiency()`（日融資 K 棒效率）、強制回補日曆與個股 Yahoo RSS 新聞量價反應（`align_news_with_price_action(..., excerpt_fetcher=None)` 關閉外部二次爬蟲保障秒級回應）。
  * `build_fresh_top_picks_block()` 升級為雙池整合版，同時呈現昨晚 `AI_Daily_Picks`（`TOP_PICK`）與 `Rebound_Watchlist`（型態 A 回踩長均線反彈績優股）。
  * `run_morning_battle_ai_review()` 與 `run_morning_brief()` 將上述 Phase 2/3 武器、記憶卡建倉審計備忘 (`Audit_Grade` / `Bear_Case_Warning` / `Invalidation_Triggers`) 與處置風險完整注入 Morning Battle Dossier。
* **同步更新晨間作戰 Prompt 與單元測試（[`taishin/taishin_config.py`](/taishin/taishin_config.py)、[`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py)、[`tests/test_alignment_ai_picker.py`](/tests/test_alignment_ai_picker.py)、[`tests/test_stage_guards.py`](/tests/test_stage_guards.py)）**：
  * `TAISHIN_MORNING_BATTLE_PROMPT` 納入前瞻估值、集保大戶、處置預警與新聞量價反應判定準則，並同步更新對應單元測試。

---

## [v5.8.1] - 2026-11-12
### 🔧 優化與錯誤修正 (Fixed & Changed) — 追蹤股公用快取自動保鮮與深層財報欄位／單位校準
* **新增 `sync_memory()` 追蹤中波段持股公用基本面／籌碼快取自動保鮮（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  * 於 `reconcile_position_memory(...)` 寫入 `MEMORY_SHEET_NAME` 後、`format_memory_sync_discord_report(...)` 前，針對 `status` 為 `OPEN` 或 `TP1_PARTIAL_TAKEN` 的去重追蹤股（且 `not dry_run`），安全呼叫 `FundamentalCacheManager().check_and_sync_stock(sno)` 逐檔保鮮公用基本面與籌碼快取；單檔異常或限流僅記錄 `logger.warning(...)`，確保不中斷盤後記憶同步排程。
* **校準 `load_public_deep_fundamental_context()` 分頁欄位映射、百萬元單位換算與缺值顯示（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  * 對齊 `quant/fundamental_config.py` `SHEET_SCHEMAS`：`05_AI_Metrics_Wide` 改以 `year_qtr` 排序並讀取 `contract_liab_亿元`、`ocf_亿元`、`fcf_亿元`；補上 `03_Balance_Sheet`（`inventory`、`contract_liab_current`、`parent_equity`、`capital_stock`）、`04_Cash_Flow`、`01_Monthly_Revenue` 與 `06_Dividend_Policy` 串接；`07_Chip_Summary` 對齊 `foreign_net_buy_5d_lots`、`trust_net_buy_5d_lots`、`three_inst_net_5d_lots` 與 `raw_date`/`as_of_date` 排序。
  * `_opt_yi()` 補齊「百萬元（`1e2 <= abs(num) < 1e6`）」除以 `1e2` 換算邏輯，避免如 `13310` 百萬元誤判為 `13310.0` 億元；同時支援依持股現價即時計算 `PE`、`PB` 與現金殖利率，並將缺值統一顯示為 `N/A`（避免 `0.0 億元` 誤導 AI）。
* **新增反彈第一反壓錨點 (`rebound_resistance_target`) 與防接刀護欄（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py) & [`taishin/taishin_config.py`](/taishin/taishin_config.py)）**：
  * `build_tracked_position_gatekeeper_signals()` 新增 `rebound_resistance_target`（取高於現價之 `189MA`、`60日POC`、`avg_cost` 最小值，無則退回 `TP1`）並注入 Morning Battle Dossier，鎖死 `TP1/TP2` 不漂移。
  * 於 `TAISHIN_MORNING_BATTLE_PROMPT` 情境 A/B 明確加入「防接刀鐵則」（外資大賣＋散戶融資增且維持率未洗淨時降級為 `🛡️ 破線轉價值防守` 觀察 `rebound_resistance_target`）。
* **擴充單元測試（[`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py)）**：
  * 新增 `test_load_public_deep_fundamental_context_matches_sheet_schemas_and_na_handling`，驗證 `SHEET_SCHEMAS` 欄位對齊、百萬元轉億元換算、PE/PB/殖利率計算與 `N/A` 缺值處理。

---

## [v5.8.0] - 2026-11-12
### ✨ 新增功能與架構升級 (Added & Upgraded) — 00981A 主動式基金經理人智慧雙軌決策引擎 (`morning-brief`)
* **升級 `TAISHIN_MORNING_BATTLE_PROMPT` 與操作標籤系統（[`taishin/taishin_config.py`](/taishin/taishin_config.py)）**：
  * 導入 00981A 主動式基金經理人（瑤姐）四維度穿透式審判架構，區分「系統性錯殺逢低加碼／左側價值防守」與「基本面實質惡化停損／趁彈換股」。
  * 於 `AI_ACTION_TAG_MAP` 新增 `🛡️ 破線轉價值防守`（同義詞：`價值防守`、`暫緩停損`、`左側防守`）與 `🔄 趁彈減碼換股`（同義詞：`減碼換股`、`汰弱留強`、`換股操作`），並擴充 `🎯 逢低加碼` 同義詞（`左側低接`、`錯殺低接`）。
* **強化盤前技術微結構、深度財報與機會成本上下文供給（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  * 升級 `load_local_technical_context()`：直接於記憶體計算 `bias_ma17_pct`、`bias_ma189_pct`、`prev_high`、`prev_low`、`atr14`、`vol_poc_60d`、`rsi_14` 與全市場當日漲跌幅同業百分位 `daily_return_pr`。
  * 新增 `load_public_deep_fundamental_context()` 與 `build_fresh_top_picks_block()`：唯讀串接公用 Google Sheet（`01_Income_Statement`、`02_Balance_Sheet`、`03_Cash_Flow`、`04_Monthly_Revenue`、`05_AI_Metrics_Wide`/`05_Valuation_PER_PBR`、`07_Chip_Summary`、`08_Stock_Taxonomy`）以及昨晚最新 `TOP_PICK` 清單作為換股機會成本對照。
  * 升級 `build_tracked_position_gatekeeper_signals()`、`run_morning_battle_ai_review()` 與 `run_morning_brief()`：新增 `left_side_structural_floor` 左側結構防線計算與雙軌停損定錨（Dual-Track Stop Anchoring），當跌破右側防線但 `thesis_intact=True` 且動作為 `🎯 逢低加碼` 或 `🛡️ 破線轉價值防守` 時，允許將 `trailing_stop` 重定錨至左側結構防線；右側順勢續抱則維持棘輪只升不降保護。
* **擴充單元測試（[`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py)）**：
  * 新增 `test_yao_style_morning_battle_left_side_stop_reanchoring`，驗證新標籤正規化、深層財報/微結構/Top Picks Prompt 組裝與左側停損重定錨行為。

---

## [v5.7.5] - 2026-11-12
### 🔧 優化與錯誤修正 (Fixed & Changed) — 修復 Stage 0 Yahoo 業務摘要抓取與 Stage 1 新聞改用 Yahoo 個股 RSS 實質摘要
* **修復 Stage 0 `fetch_yahoo_company_profile()` 永遠回傳空字串之 Regex 缺陷（[`quant/taxonomy_service.py`](/quant/taxonomy_service.py)）**：
  * Yahoo 股市個股 `/profile` 頁面「主要經營業務」實際為多層 `<span>` 接含括號 class 的 `<div>`（如 `<span>主要經營業務</span></span><div class="Py(8px)...">...</div>`），舊版 Regex `主要經營業務[</\w\s\"=-]*?>([^<]{10,300})<` 因字元集未包含 `>`、`(`、`)` 導致全面失效、全市場皆退回內建知識庫。
  * 新增 `_extract_yahoo_business_summary()` 解析結構化 `<div>` 內容並清洗換行空白（保留舊版結構相容 fallback），同步於 [`tests/test_taxonomy_and_prefilter.py`](/tests/test_taxonomy_and_prefilter.py) 補齊單元測試。
* **升級 Stage 1 `fetch_free_stock_news_and_search()` 改以 Yahoo 股市個股 RSS 為主源並附帶實質內文摘要（[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)）**：
  * 原 Google News RSS 的 `description` 僅重複「標題 + 媒體名稱」、未依發布時間排序且未過濾 `cmoney.tw/forum` 論壇貼文，加上 AI 端未啟用網頁瀏覽工具，導致模型僅能憑單一舊論壇標題推測因果。
  * 新增 `_fetch_yahoo_stock_rss()`（`https://tw.stock.yahoo.com/rss?s=<stock_id>`），優先取近 30 天（無則放寬至 180 天）依發布時間由新到舊排序之官方新聞與 MOPS 重大訊息公告，並附上實質內文 `摘要：`（最多 200 字）及距今天數 `(N 天前)`。
  * Yahoo RSS 失敗或無結果時才退回 Google News RSS（優先 `when:30d`）；強化 `filter_and_clean_rss()` 剔除 `cmoney.tw/forum` 論壇連結與「標題 + 來源」空殼摘要，並於無摘要時明確標註 `（僅標題，無內文摘要，嚴禁單憑標題推論因果）`。同步於 [`tests/test_stage_guards.py`](/tests/test_stage_guards.py) 補齊單元測試。

---

## [v5.7.4] - 2026-11-12
### 🔧 優化與錯誤修正 (Fixed & Changed) — 修復 BigQuery 永久日誌表 Schema 型別衝突與超時截斷
* **修復 `save_to_permanent_logs()` BigQuery LoadJob Schema 不相容導致全系統日誌寫入失敗（[`services/ai_service.py`](/services/ai_service.py)）**：
  * `discord_service.ai_prompt_logs` 線上實際分區表為 `created_at: TIMESTAMP` 且全 13 個欄位皆為 `NULLABLE`；先前的 `v5.7.2` LoadJobConfig 將 `created_at` 寫死為 `STRING` 並將部分欄位設為 `REQUIRED`，導致 BigQuery 拒絕所有 Batch 與 Online 寫入（`400 Provided Schema does not match Table ... Field created_at has changed type from TIMESTAMP to STRING`）。現已精準對齊為 `TIMESTAMP` 與全欄位 `NULLABLE`。
  * 失敗時除了 `logger.warning()` 外同步輸出至 `sys.stderr`，避免 `logging.ERROR` 等級的 CLI 行程靜默吞掉 BigQuery 錯誤訊息。
  * 將 `flush_bq_archives()` 預設逾時由 `15.0s` 放寬至 `45.0s`，避免單次 BigQuery Load Job 與 OAuth 交握耗時接近 15 秒時被提早放棄。
* **新增 BigQuery AI 日誌全路徑整合自檢腳本（[`scripts/check_bq_ai_log_flow.py`](/scripts/check_bq_ai_log_flow.py)）**：
  * 自動複製正式表結構（含時間分區設定）建立暫存 Sandbox 測試表，可免汙染正式資料實測直接寫入、Online 同步寫入、背景執行緒 + `flush_bq_archives()` 以及 Vertex AI Batch 全鏈路寫入。
* **強化單元測試（[`tests/test_bq_ai_logging.py`](/tests/test_bq_ai_logging.py)）**：
  * `test_save_to_permanent_logs_enforces_schema` 新增驗證 `created_at` 型別必為 `TIMESTAMP` 且所有欄位為 `NULLABLE`。

---

## [v5.7.3] - 2026-11-11
### ✨ 新增功能與架構升級 (Added & Upgraded) — 三階段漏斗（Stage 0 ➔ Stage 1 ➔ Stage 2）Prompt 與資料流最佳實踐全面升級
* **【Stage 0 產業定錨】Yahoo SEO 樣板字過濾、互斥六大板塊重構與 `valuation_regime` 估值定價屬性（[`quant/taxonomy_service.py`](/quant/taxonomy_service.py) & [`quant/fundamental_config.py`](/quant/fundamental_config.py)）**：
  * **過濾無效 SEO 樣板字（GIGO 防護）**：`fetch_yahoo_company_profile()` 新增 `_is_yahoo_boilerplate()` 檢核，優先擷取真實業務與營收比重段落，若僅抓到 `Yahoo股市提供公司基本資料、統一編號...` 等空殼 Meta Description 則自動標註無效，並於 Stage 0 Prompt 授權 AI 依台股知識庫進行實質價值鏈判定。
  * **重構互斥六大 `sector_group` 並新增 `valuation_regime`**：將 `sector_group` 升級為 `["半導體", "AI與電子硬體組裝", "電子零組件", "生技醫療與綠能重電", "傳產製造與原物料", "金融、航運與內需服務"]`（向下相容舊版名稱自動映射），並於 `08_Stock_Taxonomy` 新增 `valuation_regime`（`景氣循環股` / `穩健價值與高息股` / `成長型科技與利基股` / `高本益比/題材研發股`）。
* **【Stage 0 ➔ Stage 1 交接棒與數據供給】表頭預先算妥估值錨點、表 2~5 統一轉為「億元」、補齊表 6 融資維持率欄位與 Stale Data Guard（[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)）**：
  * **消除「零捏造原則」與「要求 AI 算 PE/殖利率」之結構矛盾**：於 `build_markdown_context()` 頂部直接注入 `【Stage 0 產業定錨】`（含 `sector_group`、`sub_industry`、`valuation_regime`、`peers`）與 `【Python 預先計算估值與技術錨點】`（含最新收盤、`PE`、`PB`、`近一年現金殖利率`、`17MA 乖離率`、`17MA+12% 極值價`、`收盤 -4% 硬停損上限價`），徹底免除 LLM 心算除法風險。
  * **表 2～表 5 金額單位全面統一為「億元（小數點後兩位）」**：新增 `_scale_cols_to_yi()` 將資產負債表、現金流量表與月營收表中高達 10 位數之「元」欄位除以 `1e8`，消除表內單位混搭與位數幻覺並節省約 25% Prompt Tokens。
  * **修復表 6 漏列 v5.5.0 信用籌碼欄位之盲區**：於 `build_markdown_context()` 表 6 補齊 `chip_quadrant_tag`、`margin_balance_lots`、`margin_utilization_pct`、`margin_chg_5d_lots`、`margin_chg_20d_lots`、`short_margin_ratio_pct` 與 `est_margin_maint_pct` 共 7 個融資融券與維持率欄位。
  * **月營收資料新鮮度守門員（`check_revenue_staleness`）**：自動檢查 `rev_ym` 是否落後系統基準日逾 65 天（如停留在 `2024-11`），於 Stage 1 表 5 與 Stage 2 資料卡 `[B]` 自動標註 `⚠️ 資料缺漏/過期`，指示 AI 改以最新季報 `qtr_rev_yoy_pct` 為準。
  * **解除超漲股目標價防呆死鎖（`sanitize_stage1_json` & `_first_price`）**：當個股因正乖離 `> +12%` 判定為 `"🚫 觀望避開"` 或填寫 `"超漲不設目標價（待拉回 17MA 重估）"` / `"N/A"` 時，豁免 `target_price <= latest_close` 警告，且剔除 `"17MA"` 等非價格字串誤判。
* **【Stage 1 ➔ Stage 2 門檻統一與投資長決策升級】（[`quant/fundamental_config.py`](/quant/fundamental_config.py) & [`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：
  * **統一全鏈路硬傷與量比門檻**：全階段統一 `日量 < 300 張`（流動性陷阱）、`量比 > 4.0x`（天量過熱，同步更新 `_is_overheated_candidate`）與戰術分類枚舉值（`🎯 短中期波段 (5~20日) | ⚡ 短線動能價差 | 🏦 長線價值抱單 | 🚫 觀望避開`）。
  * **補齊量比連續區間與跨區資料衝突裁決鐵則**：新增 `【零、跨區資料衝突裁決鐵則（Data Integrity Rule）】`（明確定義 `[B]` vs `[C]` 衝突時之優先級），將量比規則無縫覆蓋 `< 0.75x`、`0.75x ~ 3.0x`、`3.0x ~ 4.0x` 與 `> 4.0x` 四個連續區間，並顯式授權大盤紅燈或無合格標的時輸出空陣列 `"top_picks": []`（消除 LLM 強行湊數傾向）。
  * **資料卡 `[A]` 與 `[B]` 擴充**：`[A]` 區顯示 `⚖️ 估值屬性：{valuation_regime}`，`[B]` 區估值錨點補齊 `近一年現金殖利率`。

---

## [v5.7.2] - 2026-11-11
### 🔧 優化與錯誤修正 (Fixed & Changed) — 全系統 AI 呼叫 BigQuery 日誌寫入保障與短命 CLI 防護
* **全系統 AI 呼叫（Online 與 Batch）全面接入 BigQuery 永久日誌歸檔與 Schema 嚴格鎖定（[`services/ai_service.py`](/services/ai_service.py)）**：
  * **底層生成函數自動歸檔**：`_generate_with_fallback`（Google AI Studio）與 `_generate_vertex_with_retry`（Vertex AI）在成功產出時統一觸發 `_archive_online_call()`，確保呼叫 `ask_gemini()`、`ask_vertex_ai()` 或 Discord `/ai` 斜線指令時皆保證寫入 BigQuery，徹底杜絕裸跑漏記。
  * **BigQuery 永久表 Schema 嚴格鎖定**：`save_to_permanent_logs()` 載入作業明確注入標準 13 欄位 Schema（含 `custom_id`, `created_at`, `call_mode`, `task_type`, `stock_id`, `model_name`, `duration_sec`, `prompt_tokens`, `completion_tokens`, `total_tokens`, `prompt_text`, `response_text`, `response_raw`），即使表不存在亦能自動建立並精確按 Schema 追加。
  * **背景執行緒追蹤與優雅退出（Graceful Flush）**：實作 `flush_bq_archives(timeout_seconds=15.0)` 並註冊 `atexit`，支援剩餘超時動態計算與等待日誌輸出，防止 systemd oneshot 服務（如 `taishin-morning-brief`）提前結束行程導致 daemon thread 被 kill。
  * **擴充 `blocking_bq_log` 參數**：`ask_gemini_with_meta()`、`ask_gemini_diagnosis_with_meta()` 與 `ask_vertex_ai_with_meta()` 均支援同步等待寫入完成。
* **盤後選股與紅藍軍審計 BigQuery Metadata 與日誌同步補全（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：
  * Stage 2 跨股總決策（`run_portfolio_selection`）在 `use_vertex_batch=False` 線上即時模式下，明確傳入 `task_type="STAGE2_PORTFOLIO"`、`stock_id="PORTFOLIO"`、帶時間戳記之 `custom_id` 與 `blocking_bq_log=True`。
  * Pass 1 紅藍軍審計批次（`_audit_batch`）明確傳入 `task_type="RED_BLUE_AUDIT"`、候選股票代號清單 `stock_id`、精確 `custom_id` 與 `blocking_bq_log=True`。
  * `run_pipeline()` 與 `run_rebound_pipeline()` 退出前顯式調用 `flush_bq_archives()`，確保所有審計與選股日誌全數入庫。
* **基本面分析與產業分類服務日誌補全（[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py) & [`quant/taxonomy_service.py`](/quant/taxonomy_service.py)）**：
  * 個股深度財報診斷啟用精確時分秒 `custom_id`（`STAGE1_YYYYMMDD_HHMMSS_{stock_id}`）與 `blocking_bq_log=True`。
  * 產業分類生成（`TaxonomyService`）補齊 `task_type="TAXONOMY"`、`stock_id`、精確時間戳 `custom_id` 與 `blocking_bq_log=True`。
* **台新帳務與晨報日誌同步保證與時間戳記擴充（[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  * `run_morning_battle_ai_review()`（開盤作戰指令）與 `run_portfolio_ai_diagnosis()`（持股健診與建倉劇本同步）啟用 `blocking_bq_log=True`，且在函式結尾顯式調用 `flush_bq_archives()`。
  * `custom_id` 由年月日擴充為精確時分秒時間戳記（`MORNING_BRIEF_YYYYMMDD_HHMMSS` 與 `THESIS_YYYYMMDD_HHMMSS_PORTFOLIO`），消除同一天多次手動重跑時 ID 碰撞無法識別的問題。
* **新增單元測試（[`tests/test_bq_ai_logging.py`](/tests/test_bq_ai_logging.py)）**：
  * 覆蓋永久日誌 Schema 鎖定、`ask_gemini` / `ask_vertex_ai` 寫入保證、Stage 2 線上選股與紅藍軍審計之 metadata 傳遞。

---

## [v5.7.1] - 2026-11-11
### 🔧 優化與排程時間調整 (Changed)
* **AI 嚴選選股定時排程由 21:00 調整至 21:30**：
  * 修改 [`deploy/finmind-ai-pick.timer`](/deploy/finmind-ai-pick.timer) 觸發時間為 `21:30`（`OnCalendar=Mon..Fri *-*-* 21:30:00 Asia/Taipei`），預留充足時間讓 19:00 全市場均線與流動性護欄掃描任務（`finmind-scan`，遇 API 延遲或重試時可能耗時 2~2.5 小時）完整產出當日 `alignment_signals.csv` 與 `prices.csv`，避免盤後 AI 嚴選因掃描尚未落盤而提早略過。
* **型態 A 跌深反彈排程調整至 22:00 並移除舊資料防呆回退（[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py) & [`deploy/finmind-rebound-ai.timer`](/deploy/finmind-rebound-ai.timer)）**：
  * 移除 `run_rebound_pipeline` 在找不到當日 `{target_date}_prices.csv` 時自動回溯歷史候選檔案的防呆機制；若當日價格資料未落盤直接誠實略過，杜絕誤用前一交易日舊資料進行反彈判斷。
  * 修改 [`deploy/finmind-rebound-ai.timer`](/deploy/finmind-rebound-ai.timer) 觸發時間由 `20:50` 改為 `22:00`（`OnCalendar=Mon..Fri *-*-* 22:00:00 Asia/Taipei`），排於 21:30 AI 嚴選之後，確保在 19:00 全市場掃描必定完成後才執行。
  * 同步更新系統現況手冊 [`README.md`](/README.md) 與系統設計架構文件 [`discord_service_sasd.md`](/discord_service_sasd.md)。

---

## [v5.7.0] - 2026-11-09
### ✨ 新增功能 (Added) — SASD Phase 3：台股微結構過濾、雙核心大盤路由與無未來函數審計閉環（含 Phase 1~3 全鏈路接線）
* **台股微結構過濾與除權息補償（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py) & [`finmind_scanner.json`](/finmind_scanner.json)）**：
  * 實作並接入 `passes_liquidity_median_guard()`（近 20 日成交金額中位數 $\ge 5,000$ 萬台幣硬門檻，防範單日爆量殭屍股）與 `evaluate_disposition_risk()`（近 5/10 日急漲與高週轉注意／處置分盤交易預警）。
  * 實作並接入 `compensate_ex_dividend_gaps()` 與 `extract_ex_dividend_dates()`（以 T 日現價為 1.0 基準對歷史 OHLC 做前複權回溯補償，消除 6～9 月除權息假死叉與假 Volume POC 套牢區）。
  * 實作三層籌碼微結構拆解：`is_mandatory_margin_covering_window()`（3/15～4/25 股東會與除權息前 7 交易日強制回補失真註記）、`fetch_or_cache_tdcc_holding()` + `evaluate_weekly_tdcc_anchor()`（依實收資本額 $\ge 30$ 億動態切換 1,000 張／400 張大戶週底氣，附 `tdcc_base_date`）與 `classify_daily_margin_efficiency()`（日融資增減 × K 線實體效率四象限分類，精準區分 `MAIN_FORCE_MARGIN_LOCK` 主力鎖碼與 `RETAIL_MARGIN_CHASING_TRAP` 散戶套牢）。
* **加權＋櫃買（OTC）雙核心紅綠燈與外資期貨避險路由（[`taishin/macro_context.py`](/taishin/macro_context.py)）**：
  * 新增 `RegimeQuotaConfig`、`evaluate_market_regime_quota()`、`fetch_yahoo_daily_closes()`、`fetch_foreign_tx_futures_net_short()` 與 `RegimeRouter`，結合加權指數、櫃買指數（OTC）MA20 位階斜率與外資台指期淨空單變化，動態輸出 `GREEN_BULL` / `YELLOW_ROTATION` / `RED_DEFENSIVE` 策略配額（右側突破上限、Style B 低接上限、族群共振門檻與相對估值上限），並接入 `fetch_or_load_market_regime()`。
* **同細分產業資金共振度（[`quant/taxonomy_service.py`](/quant/taxonomy_service.py)）**：
  * 新增 `build_sector_metrics_from_prices()` 與 `compute_sector_breadth()`，統計同細分產業站上 17MA 比例與日報酬同業百分位（PR 值），攔截孤掌難鳴之假突破。
* **無未來函數事後審計閉環與 CLI（[`quant/signal_audit_service.py`](/quant/signal_audit_service.py) & [`finmind_stock_scanner.py`](/finmind_stock_scanner.py)）**：
  * 新增 SQLite `signal_audit_log`（`data/signal_audit.db`，嚴守 Leading Commas SQL 規範）、`evaluate_forward_path()` 三條防自欺鐵律（`Open_{T+1} * 1.005` 摩擦成本與低接成交分離、同日碰撞停損優先悲觀認定 `STOP_LOSS_HIT` + `is_whipsawed`、`REJECT_TRAP` 錯殺率 `is_false_negative_miss`）、`SignalAuditStore`（含 `sync_to_gsheet` 同步至 `09_Signal_Audit_Log`）與 `format_weekly_summary_markdown()`。
  * 新增 CLI 子命令 `audit-signals`，並將事後回填與 Google Sheets 同步完整接入 19:00 `scan_configured_universe()` 與 21:00 `run_pipeline()`（每逢週五盤後自動附加 `Weekly Quantitative Audit Summary` 推播）。

### 🔧 優化與全鏈路補齊 (Changed & Verified across Phase 1~3)
* **Pass 1 紅藍軍審計全鏈路接線與原生 Structured Output（[`services/ai_service.py`](/services/ai_service.py) & [`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：
  * `ask_vertex_ai_with_meta()` 新增 `response_schema`、`system_instruction`、`temperature` 支援，Pass 1 紅藍軍審計透過 `GenerateContentConfig(response_mime_type="application/json", response_schema=BatchAuditResponse)` 原生鎖定自回歸防偏誤順序；新增 `_filter_recent_rss_news()` 精準保留近 5 交易日新聞；`_enforce_post_audit_guards()` 與 `enforce_regime_quotas()` 完整串接處置禁追高、紅黃燈配額、族群廣度與橫斷面相對 PE 硬攔截。
* **Phase 2 橫斷面同業 PE 自動串接（[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)）**：
  * 新增 `compute_fundamental_features()` 與 `compute_cross_sectional_pe_map()`，自動由 `08_Stock_Taxonomy` 計算動態同業中位數 PE，並由 `03_Balance_Sheet` 提取實收資本額供集保大戶門檻判定。
* **Google Sheets 9 個確定性審計欄位擴充與傳遞（[`quant/fundamental_config.py`](/quant/fundamental_config.py)、[`taishin/taishin_config.py`](/taishin/taishin_config.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)）**：
  * `AI_Daily_Picks` 與 `05_Position_Thesis_Memory` 同步擴充 `Audit_Grade`、`Execution_Tactic`、`Ideal_Buy_Or_Ref`、`Chase_Limit_Price`、`Hard_Stop_Loss`、`TP1_Target_Or_POC`、`Deterministic_RR`、`Bear_Case_Warning`、`Invalidation_Triggers` 共 9 欄，於 22:45 `sync-memory` 自動繼承鎖定 Python 硬停損與 TP1 點位（維持 12+5 核心表數不變）。
* **測試覆蓋**：新增與擴充 [`tests/test_phase3_microstructure.py`](/tests/test_phase3_microstructure.py)、[`tests/test_stage_guards.py`](/tests/test_stage_guards.py)、[`tests/test_margin_features.py`](/tests/test_margin_features.py)、[`tests/test_finmind_stock_scanner.py`](/tests/test_finmind_stock_scanner.py)，全儲存庫單元測試 100% 通過。

---
## [v5.6.1] - 2026-11-09
### 🔧 優化與修正 (Fixed & Changed)
* **修復 08:15 晨報呼叫 Vertex AI 404 NOT_FOUND 錯誤（AI 端點與 BigQuery Location 職責分離）**：
  * **問題成因**：`services/ai_service.py` 中的 `get_vertex_location()` 先前包含了 `or os.getenv("GOOGLE_CLOUD_LOCATION")` 作為 fallback，導致當 `.env` 設定 `GOOGLE_CLOUD_LOCATION=us-central1`（原供 BigQuery 使用）且未明訂 `VERTEX_LOCATION` 時，AI 模型呼叫被導向 `us-central1` 地區端點；而在 `us-central1` 找不到 `gemini-4-argon` / `gemini-3.8-flash` 等新世代模型，導致 08:15 晨報在調用 `VERTEX_STAGE2_MODEL` 時拋出 `ClientError: 404 NOT_FOUND Publisher model ... was not found`。
  * **端點責任分離**：
    * [`services/ai_service.py`](/services/ai_service.py)：修改 `get_vertex_location()`，使其僅讀取 `VERTEX_LOCATION` 或預設 `DEFAULT_VERTEX_LOCATION = "global"`，不再回退污染至 `GOOGLE_CLOUD_LOCATION`。BigQuery 資料集與儲存（`get_bq_location()`）則維持讀取 `BQ_LOCATION` 或 `GOOGLE_CLOUD_LOCATION`（預設 `"us-central1"`）。
    * [`.env`](/.env) & [`.env.example`](/.env.example)：明確新增 `VERTEX_LOCATION=global` 與 `BQ_LOCATION=us-central1`，並保留 `GOOGLE_CLOUD_LOCATION=us-central1` 以相容其他 GCP 儲存指令。
    * [`tests/test_ai_weather.py`](/tests/test_ai_weather.py)：更新測試環境，驗證 `VERTEX_LOCATION` 設定生效，並新增測試確保在僅有 `GOOGLE_CLOUD_LOCATION=us-central1` 時，AI 模型端點仍能正確安全預設為 `"global"`。
    * 同步更新 [`README.md`](/README.md) 與 [`discord_service_sasd.md`](/discord_service_sasd.md)。

---

## [v5.6.0] - 2026-11-05
### ✨ 新增功能 (Added)
* **Phase 2：無盲點基本面特徵工程與事件驅動快取**（規格：`gemini-code-1793867722705.md`）
  * [`quant/fundamental_config.py`](/quant/fundamental_config.py)：新增 `FundamentalEngineConfig` 資料類別與 `DEFAULT_FUNDAMENTAL_ENGINE_CONFIG`，集中管理股數反推安全門檻（`MIN_SAFE_EPS_FOR_SHARE_INFERENCE = 0.25`）、本業前瞻稅後係數（`0.80`）、一般月份均線容忍度（`0.95`）、季內達成率門檻（`0.36` / `0.72`）、三率變動門檻（`±1.5` 百分點）與橫斷面估值折溢價比值（`0.85` / `1.35`）。
  * [`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)：
    * 實作三層防呆真實流通股數還原 `_infer_safe_weighted_shares()`（Tier 1 最新季 `|EPS| >= 0.25`、Tier 2 回溯過去 8 季、Tier 3 市值／收盤價保底），消除彈性面額股 10 倍誤差與微利轉機股除以零／四捨五入膨脹誤差。
    * 實作含農曆春節豁免之右側營收動能引擎 `_analyze_revenue_momentum()`（1～2 月自動啟動 `LUNAR_NEW_YEAR_EXEMPT_MODE` 檢驗 1～2 月累計營收 YoY 是否大於去年 Q4 YoY；3～12 月檢驗加權 3M YoY 與近 3 月均線 `* 0.95` 保護並識別高基期滑落）與本季營收達成率（QTD Run-Rate）。
    * 實作本業年化前瞻估值 `_compute_forward_valuation()`（以近兩季平均營益率 OPM 推算 `Implied Core Forward EPS` 與 `Implied Forward PE`，對齊同業中位數 PE 計算 `Sector PE Ratio`）。
    * 實作三率擴張與收縮語意工程 `_evaluate_margin_trends()`（自動標記 `MARGIN_TRIPLE_EXPANSION`、`OPERATING_LEVERAGE_BREAKOUT`、`FAKE_REVENUE_DILUTION` 殺價搶單警訊、`MARGIN_NEUTRAL`）與 `build_ai_fundamental_prompt_block()` 高密度語意特徵區塊。
  * [`quant/fundamental_cache.py`](/quant/fundamental_cache.py)：新增 `should_bypass_revenue_cache()`、`should_bypass_quarterly_cache()`、`should_bypass_cache_for_calendar_event()` 與 `record_live_check_timestamp()`，於每月 5 日起營收開獎窗口自動對落後快取觸發 Event-Driven Bypass，並具備 6 小時冷卻期保護 FinMind API Quota。
  * [`quant/taxonomy_service.py`](/quant/taxonomy_service.py)：新增 `compute_sector_median_pe()`（過濾 `PE <= 0` 或 `PE > 120` 離群值，同細分產業有效樣本 $\ge 4$ 檔取中位數，不足自動回退大分類中位數或預設基準 `20.0`）。
  * [`tests/test_fundamental_analyzer.py`](/tests/test_fundamental_analyzer.py) & [`tests/test_fundamental_cache.py`](/tests/test_fundamental_cache.py)：新增並通過全部 Phase 2 規格驗收測試。
* **Phase 1：AI 紅藍軍審計架構（Pass 1）與庫存曝險耦合**（規格：`gemini-code-1793865428763.md`）
  * [`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)：新增 `StockAuditItem` / `BatchAuditResponse` 自回歸防偏誤 Schema（先 `bear_case_flaws`、最後才 `verdict_grade`）、`AUDITOR_SYSTEM_PROMPT`、`run_red_blue_audit()`（每 3 檔一批、`asyncio.gather` 並行）、`_enforce_post_audit_guards()`（風報比 < 1.8 的 S 級降級／淘汰、庫存滿載強制 `PORTFOLIO_SWAP_ONLY`）與 Zero-Pick Veto（全數淘汰輸出「今日無符合高勝率標準之標的，建議空手觀望」）；`run_pipeline()` 於 Stage 2 前串接 `run_audit_stage()`，Stage 2 的 `target_price_1` / `stop_loss_price` 改沿用 Python 確定性點位。
  * [`finmind_stock_scanner.py`](/finmind_stock_scanner.py)：新增 `compute_deterministic_trade_setup()`（ATR14、60 日量 POC、`RIGHT_BREAKOUT` / `STYLE_B_PULLBACK` 雙軌追價上限／硬停損／TP1、`deterministic_rr_ratio`）與 `align_news_with_price_action()`（新聞發布日量價反應標籤、250 字摘要，逾時 3 秒降級回標題）。
  * [`taishin_portfolio_service.py`](/taishin_portfolio_service.py)：新增 `PortfolioExposureCheckResult`、`evaluate_candidate_exposure()`（同產業 ≥ 2 檔／權重 > 35%、60 日日報酬皮爾森相關係數 ≥ 0.70 警示／≥ 0.80 僅限換股）與 `load_portfolio_exposure_inputs()`。
  * [`tests/test_alignment_ai_picker.py`](/tests/test_alignment_ai_picker.py)：新增 5 項規格驗收測試與 2 項輔助測試。
  * 新增選填設定 `finmind_scanner.json` → `ai_picker_red_blue_audit`（預設 `true`，設為 `false` 可停用審計）；新增相依套件 `pydantic`。

### 🔧 優化與修正 (Changed)
* 審計流程任一環節失敗（庫存讀取、新聞抓取、AI 呼叫）一律優雅降級，不中斷 21:00 選股主流程。
* `top_picks` 與 `ai_recommendations.json` 新增 `audit` 欄位（`Audit_Grade`、`Execution_Tactic`、`Chase_Limit_Price`、`Hard_Stop_Loss`、`Deterministic_RR`、`Bear_Case_Warning`、`Invalidation_Triggers` 等）；Discord 卡片顯示審計行與 `🔄 僅限換股` 標示。

---

## [v5.5.1] - 2026-11-05
### 🔧 優化與修正 (Changed & Removed)
* **全面移除台新交割銀行餘額查詢 (`bank_balance`) 與交割餘額預警 (`shortfall_alert`)**：
  * 因台新 SDK 銀行餘額 API (`bank_balance`) 於非盤中或未開通狀態會回傳 `OA0022: 查詢作業錯誤` 導致 `22:45` 與 `08:15` 排程中斷，且使用者不需系統代查銀行餘額與交割餘額缺口，故全面移除相關邏輯：
  * [`taishin/taishin_client.py`](/taishin/taishin_client.py)：移除 `fetch_bank_balance()` 方法與 `inspect-sdk --live` 之 `bank_balance` 探測項目；同時將 `OA0022` / `查詢作業錯誤` 納入 `_is_no_data_sdk_error()` 容錯清單。
  * [`taishin/taishin_config.py`](/taishin/taishin_config.py)：從 `03_Settlement_And_PnL` 工作表 Schema 移除 `bank_balance` 與 `shortfall_alert` 欄位。
  * [`taishin_portfolio_service.py`](/taishin_portfolio_service.py)：移除 `_sync_taishin_core_accounting()`、`sync_daily()`、`run_morning_brief()`、`dump_portfolio_context()` 及 `normalize_settlement_or_pnl_record()` 中所有 `bank_balance` 與交割餘額檢查邏輯。
  * 同步更新 [`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py)、[`.agent/skills/portfolio-advisor/SKILL.md`](/.agent/skills/portfolio-advisor/SKILL.md)、[`deploy/taishin-morning-brief.service`](/deploy/taishin-morning-brief.service)、[`README.md`](/README.md) 與 [`discord_service_sasd.md`](/discord_service_sasd.md)。

---

## [v5.5.0] - 2026-11-04
### ✨ 新增功能 (Added)
* **大盤層級融資籌碼風控整合**：
  * [`finmind_stock_scanner.py`](/finmind_stock_scanner.py) 新增 `fetch_market_margin_snapshot()`，直接串接 TWSE / TPEx 官方免費 OpenAPI 與官方 RWD 備援，不消耗 FinMind 配額，本地自動維護 `finmind_reports/.state/market_margin_history.json` 滾動 30 交易日紀錄。
  * 升級 `evaluate_market_regime()`：依據大盤均線位階與全市場融資增減判定 `margin_regime`（如 `🚨 散戶凹單未洗清（提防多殺多斷頭）`、`⚡ 融資斷頭宣洩（留意止穩黃金坑）`、`⚠️ 高檔散戶槓桿過熱`、`🟢 籌碼健康`）與建議總資金投入上限 (`recommended_max_exposure_pct`)、動態限制入選檔數。
* **個股層級 07_Chip_Summary 融資維持率與資法人對作標籤擴充**：
  * [`quant/fundamental_config.py`](/quant/fundamental_config.py) 擴充 `SHEET_SCHEMAS["07_Chip_Summary"]` 7 個新欄位：`margin_balance_lots`、`margin_utilization_pct`、`margin_chg_5d_lots`、`margin_chg_20d_lots`、`short_margin_ratio_pct`、`est_margin_maint_pct`、`chip_quadrant_tag`。
  * [`quant/fundamental_cache.py`](/quant/fundamental_cache.py) 的 `_sync_chip_summary()` 串接 FinMind `TaiwanStockMarginPurchaseShortSale`，精確計算近 20 日融資買進成交量加權成本（VWAP）與估算維持率 (`est_margin_maint_pct`)，並依據法人與融資動態自動分類「資法人對作四象限標籤」。
* **Stage 0 硬性排雷與 Stage 1/2 Prompt 賦能**：
  * [`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py) 的 `get_hard_screen_metrics()` 讀取最新融資數據，`build_hard_warnings()` 新增「主力出貨／散戶接刀硬傷」與「融資維持率逼近 130% 追繳臨界區之斷頭踩踏警戒」硬性排雷；資料卡 [B] 區新增信用籌碼與維持率診斷行。
  * [`quant/fundamental_config.py`](/quant/fundamental_config.py) 的 Stage 1 `full_diagnosis` Step 4 與 Stage 2 `portfolio_selection` Prompt 全面升級，納入融資對作風控與建議持倉水位。
* **0050 智慧定投恐慌殺融資加碼**：
  * [`taishin_portfolio_service.py`](/taishin_portfolio_service.py) 的 `evaluate_0050_dip_decision()` 與 `run_eval_dca_0050()` 結合大盤融資變化：當大盤融資單日暴減 $\le -40$ 億或 5 日累計暴減 $\le -90$ 億時自動觸發「大盤融資斷頭清洗」加碼訊號（分數 +15，定投倍數逼近 1.5x）。
* **單元測試套件**：新增 [`tests/test_margin_features.py`](/tests/test_margin_features.py) 完整覆蓋大盤融資解析、四象限分類、維持率估算、硬傷警告與 0050 殺融資加碼。

### 🔧 優化與修正 (Changed & Decoupled)
* **全專案硬編碼排程時間字串徹底解耦**：
  * 清理 [`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)、[`quant/fundamental_config.py`](/quant/fundamental_config.py)、[`services/ai_service.py`](/services/ai_service.py)、[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`taishin/taishin_config.py`](/taishin/taishin_config.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py) 與 [`taishin/macro_context.py`](/taishin/macro_context.py) 中殘留之所有硬編碼時間字串（`22:00`、`22:30`、`20:50`、`21:00`、`08:15`、`22:45`、`13:15`、`11:00`、`19:00`），全面改為功能與策略導向描述。
  * 全系統排程時間集中由 [`discord_service_sasd.md`](/discord_service_sasd.md) 第 2.4 節（Single Source of Truth）與 `systemd` 定時器控制。
  * 更新 [`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py) 之保底定投斷言字串。

---
## [v5.4.0] - 2026-11-04
### ✨ 新增功能 (Added)
* **Vertex AI Batch 改用 BigQuery 交換媒介**：[`services/ai_service.py`](/services/ai_service.py) 的 `run_vertex_batch_requests()` 改為每批建立獨立 `vertex_batch_staging.input_{seq}`（`load_table_from_json`）並由 Vertex 寫入 `predictions_{seq}`；新增 `ensure_staging_dataset()`（`default_table_expiration_ms = 432000000`，5 天自動到期）與單表 `expires` 雙重保險。
* **AI 日誌集中化**：新增 `extract_prompt_log_record()`、`save_to_permanent_logs()`；Batch（`VERTEX_BATCH`）與 Online（`ONLINE_GEMINI`，背景執行緒、非阻塞）呼叫皆以免費 Batch Load 追加至 `discord_service.ai_prompt_logs`，失敗僅記 Warning。
* `ask_gemini_with_meta` / `ask_gemini_diagnosis_with_meta` / `ask_vertex_ai_with_meta` 新增選填 `task_type`、`stock_id`、`custom_id`；[`fundamental_analyzer.py`](/quant/fundamental_analyzer.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`stock_ai_command.py`](/services/stock_ai_command.py)、[`alignment_ai_picker.py`](/quant/alignment_ai_picker.py) 已傳入對應 metadata。
* `.env` 新增 `BQ_STAGING_DATASET`、`BQ_PERM_DATASET`、`BQ_PERM_TABLE`、`BQ_LOG_ENABLED`。
### 🔧 優化與修正 (Changed)
* 移除 `GCS_BUCKET_NAME` / `GCS_BATCH_PREFIX` 與 `google.cloud.storage` 依賴；`pyproject.toml` 以 `google-cloud-bigquery>=3.0.0` 取代 `google-cloud-storage`。
* [`tests/test_vertex_batch.py`](/tests/test_vertex_batch.py) 改寫為 BigQuery / genai Mock 測試。

---
## [v5.3.0] - 2026-11-03
### 🔧 優化與修正 (Fixed)
* **大盤紅綠燈快取補上 189MA**：[`finmind_stock_scanner.py`](/finmind_stock_scanner.py) 的 `evaluate_market_regime()` 原本只計算並儲存 17/45/117MA，現在 `{date}_market_regime.json` 與 summary 都會包含 `MA189`（資料不足時為 null / 顯示「資料不足」）；舊快取缺少 `MA189` 時會自動重新計算。
* **持股追蹤補上 189MA**：[`taishin/taishin_config.py`](/taishin/taishin_config.py) 的 `02_Portfolio_Holdings` 新增 `ma189` 欄位（接在 `ma117` 後，開啟時自動補表頭）；[`taishin_portfolio_service.py`](/taishin_portfolio_service.py) 持股資料、盤前/盤後報告、AI 診斷提示與嚴選建倉追蹤提示均加入 189MA。
### ✨ 新增功能 (Added)
* **21:00 AI 順勢選股與 20:50 反彈選股導入 Vertex AI Batch API 離線批次 (SASD v5.3.0)**：
  * [`services/ai_service.py`](/services/ai_service.py) 新增 `run_vertex_batch_requests()`（JSONL 打包 ➔ GCS 上傳 ➔ Batch Job ➔ 原地輪詢 ➔ 依 `custom_id` 解析並寫入 `YYYY-MM-DD_ai_calls.log`）、`_ensure_gcp_credentials_env()`、`is_vertex_batch_enabled()`、`get_vertex_batch_stage1_model()` / `get_vertex_batch_stage2_model()` / `get_gcs_bucket_name()`。
  * [`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py) 將診斷拆為 `prepare_diagnosis_context()` 與 `finalize_diagnosis_from_ai()`，`run_full_diagnosis()` 行為不變。
  * [`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py) 的 `analyze_candidates()` 與 `run_portfolio_selection()` 支援 Batch（Cache-First，僅 Cache Miss 送批次，單股失敗隔離）。
  * [`finmind_stock_scanner.py`](/finmind_stock_scanner.py) `analyze-alignment` / `analyze-rebound` 新增 `--batch` / `--no-batch`。
  * 新增 `.env` 變數 `VERTEX_BATCH_ENABLED`、`GCS_BUCKET_NAME`、`GCS_BATCH_PREFIX`、`VERTEX_BATCH_POLL_SECONDS`、`VERTEX_BATCH_STAGE1_MODEL`、`VERTEX_BATCH_STAGE2_MODEL`；[`finmind_scanner.json`](/finmind_scanner.json) 新增 `ai_picker_use_vertex_batch`、`ai_picker_stage2_use_vertex_batch`、`vertex_batch_poll_interval_seconds`；`pyproject.toml` 新增 `google-cloud-storage>=2.14.0`。
  * 新增 [`tests/test_vertex_batch.py`](/tests/test_vertex_batch.py)（JSONL 對齊、輪詢、Location 萃取、快取混合、失敗拋錯）。

### 🔧 優化與修正 (Changed & Fixed)
* [`deploy/finmind-ai-pick.service`](/deploy/finmind-ai-pick.service) 與 [`deploy/finmind-rebound-ai.service`](/deploy/finmind-rebound-ai.service) 確認含 `TimeoutStartSec=infinity` 與 `PYTHONUNBUFFERED=1`，避免 oneshot 逾時殺掉等待中的批次。
* `_cleanup_old_daily_reports()` 同步清理 `finmind_reports/.state/batch/` 過期 `.jsonl`。

---

## [v5.2.0] - 2026-11-02
### ✨ 新增功能 (Added)
* **台新證券 AI 建倉記憶錨定、風格 B 分批移動停利與 08:15 開盤作戰晨報架構 (SASD v5.2.0)**：
  * **第 5 張個人 Google Sheet `05_Position_Thesis_Memory`（建倉記憶與目標價鎖定表）**：
    * 於 [`taishin/taishin_config.py`](/taishin/taishin_config.py) 新增第 5 張分頁 `05_Position_Thesis_Memory`（主鍵 `position_id = {stock_no}_{entry_date}_{wave_seq}`），升級 [`taishin_portfolio_service.py`](/taishin_portfolio_service.py) 之 `TaishinSheetManager.ensure_schema()` 支援不破壞歷史資料自動向右補齊新欄位。
    * 實作 `compute_holding_waves_from_statements()` 波段切分與 `match_entry_to_picks()` 嚴選限定歸因：由 `01_Account_Statement` 自動還原每次從 `0 股 -> 買進 -> 清倉` 的完整波段（加碼自動重算均價與 `peak_qty`，不覆寫初始目標價），僅回溯買進日往前 **5 個交易日內**依序配對 `22:00 AI_Daily_Picks (TOP_PICK)` ➔ `22:00 AI_Daily_Picks (WATCHLIST)` ➔ `22:30 Rebound_Watchlist`，鎖定買進當時的 `initial_tp1`、`initial_tp2`、`initial_sl`、`entry_thesis` 與 `invalidation_rule`，徹底消除「每日重算導致目標價漂移」問題。未命中嚴選榜單之長投／自主買進股（如 `0050`）不建立記憶卡、不強派目標價，僅顯示 `📦 帳面損益觀察`。
  * **風格 B 分批停利（含單張盤中零股拆賣）＋ 單向棘輪移動停利 (`trailing_stop`)**：
    * 實作 `compute_style_b_trim_plan()` 與 `compute_ratchet_trailing_stop()`：當 `OPEN` 部位達標或逼近 `initial_tp1` 時，自動觸發賣出約 50% 部位建議（`>= 2,000` 股建議賣整張現股；單張 `1,000` 股或零股自動建議掛 `盤中零股` 賣出 `qty // 2` 如 500 股鎖利）；偵測對帳單完成減碼後自動推進為 `TP1_PARTIAL_TAKEN` 並改看 `initial_tp2`。
    * `trailing_stop` 採「單向往上棘輪 (`max(prev_trailing_stop, candidate)`)」，隨獲利墊高至保本價（`avg_cost * 1.006` 含稅費）與 `17MA` 動態支撐，絕不因回檔而下修防守線。
  * **隔夜美股與國際情勢自動觀測模組 (`taishin/macro_context.py`)**：
    * 新增 [`taishin/macro_context.py`](/taishin/macro_context.py)，自動抓取費城半導體 (`^SOX`)、那斯達克 (`^IXIC`)、標普 500 (`^GSPC`)、台積電 ADR (`TSM`)、輝達 (`NVDA`)、`^VIX` 恐慌指數與美元兌台幣 (`TWD=X`) 漲跌幅，結合近 48 小時國際總經／半導體 Google News RSS 標題（經雜訊過濾），自動判定 `RISK_ON` / `NEUTRAL` / `RISK_OFF` 國際風險燈號。
  * **本地 Antigravity 專屬顧問技能 (`portfolio-advisor` Skill + `dump-context` CLI)**：
    * 新增 [`taishin_portfolio_service.py`](/taishin_portfolio_service.py) 唯讀子命令 `dump-context`（支援 `--refresh-live` 即時登入台新 API 更新庫存）與 [`.agent/skills/portfolio-advisor/SKILL.md`](/.agent/skills/portfolio-advisor/SKILL.md)，讓使用者在本地 Antigravity 對話詢問庫存時可隨時調閱精準成本均價、建倉記憶與國際盤數據進行深度互動（維持零 Discord 斜線指令暴露個人資產之資安隔離）。

### 🔧 優化與修正 (Changed & Fixed)
* **19:00 MA 均線排列訊號與 20:50 型態 A 反彈清單推播頻道改至 `alignment_signals` 並升級手機／LINE 雙行卡片版型**：
  * 於 [`finmind_scanner.json`](/finmind_scanner.json)、[`.env`](/.env) 與 [`.env.example`](/.env.example) 新增 `alignment_channel_id`、`rebound_channel_id` 與 `ALIGNMENT_SIGNALS_CHANNEL_ID=1566830891299508426`，將 19:00 均線排列訊號與 20:50 型態 A 高點回跌回踩長均線反彈清單獨立推播至專屬頻道 `alignment_signals#1566830891299508426`（21:00 AI 嚴選報告維持推播至 `STOCK_CHANNEL_ID`）。
  * 重構 [`finmind_stock_scanner.py`](/finmind_stock_scanner.py) 之 `format_alignment_report()` 與 `format_rebound_report()`，導入**精簡標頭 ＋ 數字序號 (`1.`, `2.`) ＋ 緊湊單換行（每檔股票間無空行） ＋ 完整細分產業與相似同業標籤 (`└─ 🏷️`)**，並在 `recalc_from_cache` 與 `run_rebound_pipeline` 加入細分產業自動補齊機制，大幅提升轉傳 LINE 與手機窄螢幕閱讀體驗。
  * 同步更新 [`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`tests/test_finmind_stock_scanner.py`](/tests/test_finmind_stock_scanner.py) 與 [`README.md`](/README.md)。
* **型態 A 跌深反彈掃描定時排程由 22:30 改至 20:50**：
  * 將 [`deploy/finmind-rebound-ai.timer`](/deploy/finmind-rebound-ai.timer) 觸發時間由 `22:30` 調整為 `20:50`（`OnCalendar=Mon..Fri *-*-* 20:50:00 Asia/Taipei`），在 19:00~20:00 全市場掃描完成後、21:00 AI 嚴選選股前 10 分鐘精準產出型態 A 跌深回踩均線之績優股。
  * 強化 [`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py) 之 `run_rebound_pipeline` 與成交量回補函式，若當日日線未及產出時自動向前回溯讀取最新交易日之 `prices.csv` 與大盤燈號快取，提供雙重防禦保護。
  * 同步更新 [`finmind_stock_scanner.py`](/finmind_stock_scanner.py)、[`taishin/taishin_config.py`](/taishin/taishin_config.py) 與 [`README.md`](/README.md) 排程時間軸、服務部署設定與說明文件。
* **AI 嚴選選股定時排程由 22:00 提早至 21:00**：
  * 將 [`deploy/finmind-ai-pick.timer`](/deploy/finmind-ai-pick.timer) 觸發時間由 `22:00` 提前至 `21:00`（`OnCalendar=Mon..Fri *-*-* 21:00:00 Asia/Taipei`），緊隨於 19:00~20:00 全市場均線掃描完成後執行，減少盤後等待時間。
  * 同步更新 [`finmind_stock_scanner.py`](/finmind_stock_scanner.py) CLI 說明與 [`README.md`](/README.md) 時間軸、服務設定與環境變數說明。
* **22:00 `AI_Daily_Picks` 結構化交易計畫欄位擴充**：
  * 於 [`quant/fundamental_config.py`](/quant/fundamental_config.py) 的 `SHEET_SCHEMAS["AI_Daily_Picks"]` 末端新增 `tactical_type`、`target_price_1`、`target_price_2`、`stop_loss_price` 四欄，並更新 [`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py) 的 `build_pick_rows()` 自動寫入 Stage 2 / Stage 1 `trade_plan` 目標價與停損價，供盤後建倉記憶精準錨定。
* **台新排程收斂重整（退役 `11:00` 盤中排程，升級為 `22:45` 記憶歸因 ＋ `08:15` 開盤作戰晨報）**：
  * 移除舊版 `11:00` `deploy/taishin-statement.service` 與 `deploy/taishin-statement.timer`（避免盤中追高殺低與錯失 09:00 交割補款時機）。
  * 新增 [`deploy/taishin-memory-sync.service`](/deploy/taishin-memory-sync.service) ＋ [`deploy/taishin-memory-sync.timer`](/deploy/taishin-memory-sync.timer)（週一至週五 `22:45` 執行 `sync-memory`，平時靜默同步、僅新綁定／分批停利／平倉結案時推播快訊）。
  * 新增 [`deploy/taishin-morning-brief.service`](/deploy/taishin-morning-brief.service) ＋ [`deploy/taishin-morning-brief.timer`](/deploy/taishin-morning-brief.timer)（週一至週五 `08:15` 執行 `morning-brief`，整合 09:00 前 T+2 交割款預警、隔夜美股國際盤與 `VERTEX_STAGE2_MODEL` 嚴選持股開盤掛單建議；若無嚴選記憶持股自動切換 **0-Token 純 Python 快報模式**）。
  * 擴充 [`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py) 與 [`tests/test_alignment_ai_picker.py`](/tests/test_alignment_ai_picker.py) 單元測試（全專案 125 項測試全數通過）。

---

## [v5.1.0] - 2026-11-01
### ✨ 新增功能 (Added)
* **台新證券 Nova API 歷史對帳單回補、帳務同步與 AI 持股健診模組 (SASD v5.1.0)**：
  * **純背景排程與 CLI 架構（零侵入既有系統）**：完全不修改 `bot_server.py`、`fundamental_config.py` 與 `fundamental_cache.py`，新增獨立設定與提示詞模組 [`taishin_config.py`](/taishin_config.py)、SDK 封裝器 [`taishin_client.py`](/taishin_client.py) 與帳務主服務 [`taishin_portfolio_service.py`](/taishin_portfolio_service.py)。
  * **獨立個人 Google Sheet 4 大分頁 (`TAISHIN_GSHEET_SPREADSHEET_ID`)**：
    * `01_Account_Statement`（全歷史交易對帳單與成交總表）、`02_Portfolio_Holdings`（目前持股庫存與 AI 均價操作建議表）、`03_Settlement_And_PnL`（交割款預警與歷史已實現損益表）、`04_DCA_0050_Tracker`（0050 每週不定期定額智慧尋底表）。
    * 實作主鍵冪等去重、每批次最多 500 筆 `append_rows(..., value_input_option="USER_ENTERED")`、HTTP `429` 指數退避重試（`2s, 4s, 8s`），以及 ETF 股票代號與委託單號前導零保護（如 `'0050`、`'00878`）。
  * **Rust PyO3 二進位物件正規化與動態簽章探測 (`taishin_client.py`)**：
    * 實作 `normalize_sdk_obj()` 遞迴轉型無 `__dict__` 之 Rust PyO3 擴充物件；相容官方 `account_statment` 拼字與 `call_sdk_with_date_range()` 自動探測 `(acc, YYYYMMDD, YYYYMMDD)` ➔ `(acc, YYYY-MM-DD, YYYY-MM-DD)` ➔ `(acc)` 並於 Python 端精確過濾日期區間。
  * **全歷史對帳單 30 天分塊回補 (`backfill-history`)**：
    * 自動將查詢區間切分為 30 天 Chunks，單一 Process 僅呼叫 1 次 `sdk.login()`、Chunk 間 `sleep(1.5)` 秒限流保護，並交叉比對 `account_statment` 與 `filled_history` / `filled_history_detail` 自動補遺缺漏成交紀錄與估算稅費。
  * **每日 11:00 帳務同步與 AI 持股買入均價診斷 (`sync-daily`)**：
    * 同步近 7 日對帳單、今日交割款、分戶帳餘額（自動判定 `⚠️餘額不足`）與最新庫存；若 API 未回傳買入均價則自動由 `01_Account_Statement` 歷史買進紀錄加權計算。
    * 跨表串聯本地 `prices.csv` 五線均線與公用 `00_Watchlist_Master` 快取，呼叫 `STAGE1_MODEL`（備援 `VERTEX_STAGE1_MODEL`）輸出成本安全墊評估、操作標籤與具體保本停利/目標價，推播至 `TAISHIN_ALERT_CHANNEL_ID`（严禁上傳 GitHub Pages）。
  * **週一至週五 13:15 `0050` 每週不定期定額智慧尋底引擎 (`eval-dca-0050`)**：
    * 週一至週四偵測「17MA 負乖離 <= -1.5%」、「回踩 45MA」、「RSI(14)<=40 或 KD_K<=30」、「近 10 日高點回落 >= 2.5%」四大低點訊號；週五 13:15 若本週尚未買進則強制執行保底定投（依 `dip_score` 動態調整 `0.6x ~ 1.5x` 股數）。支援 `TAISHIN_ENABLE_TRADING` 與 `--confirm-live-order` 雙重下單安全閘門。
  * **新增 `systemd` 定時排程與完整單元測試**：
    * 新增 [`deploy/taishin-statement.service`](/deploy/taishin-statement.service)、[`deploy/taishin-statement.timer`](/deploy/taishin-statement.timer)、[`deploy/taishin-dca-0050.service`](/deploy/taishin-dca-0050.service)、[`deploy/taishin-dca-0050.timer`](/deploy/taishin-dca-0050.timer) 與 [`tests/test_taishin_nova.py`](/tests/test_taishin_nova.py)。

### 🔧 優化與修正 (Changed & Fixed)
* **專案目錄結構進階模組化整理（保留 3 大主入口，13 個內部模組依領域分層收納）**：
  * **根目錄精簡為 3 大主入口**：根目錄僅保留 [`bot_server.py`](/bot_server.py)（Discord Bot 常駐主程式）、[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)（19:00/22:00/22:30 台股量化與 AI 選股 CLI 主入口）與 [`taishin_portfolio_service.py`](/taishin_portfolio_service.py)（11:00/13:15 台新證券個人帳務與 0050 定投 CLI 主入口），確保 GCP Linux VM 上所有 `systemd` 服務與平時習慣之 CLI 指令 100% 免修改向下相容。
  * **三大功能子套件分層 (`services/`、`quant/`、`taishin/`)**：
    * [`services/`](/services/__init__.py)：收納 [`services/ai_service.py`](/services/ai_service.py)、[`services/weather_service.py`](/services/weather_service.py)、[`services/github_uploader.py`](/services/github_uploader.py)、[`services/stock_ai_command.py`](/services/stock_ai_command.py) 與 [`services/bot.py`](/services/bot.py)。
    * [`quant/`](/quant/__init__.py)：收納 [`quant/fundamental_config.py`](/quant/fundamental_config.py)、[`quant/fundamental_cache.py`](/quant/fundamental_cache.py)、[`quant/fundamental_analyzer.py`](/quant/fundamental_analyzer.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)、[`quant/taxonomy_service.py`](/quant/taxonomy_service.py) 與 [`quant/chart_generator.py`](/quant/chart_generator.py)。
    * [`taishin/`](/taishin/__init__.py)：收納 [`taishin/taishin_config.py`](/taishin/taishin_config.py) 與 [`taishin/taishin_client.py`](/taishin/taishin_client.py)。
  * **雜項檔案歸檔與冗餘清理**：將台新/富果 API 參考索引移入 [`docs/llms.txt`](/docs/llms.txt)、本地連線測試腳本移入 `scripts/test_log.py`，並移除已被 `pyproject.toml` + `uv.lock` 取代的舊版 `requirements.txt`。
* **憑證與金鑰目錄清理、集中收納與跨平台路徑智慧容錯 (`certs/sheetbot.json`)**：
  * **金鑰移入 `certs/` 集中管理**：確認官方與版控規範為 `certs/`，將 Google 服務帳號金鑰正式移入憑證目錄 [`certs/sheetbot.json`](/certs/sheetbot.json)，與台新證券 `.pfx` 憑證集中受 [`.gitignore`](/.gitignore)（阻擋 `certs/`）防護，徹底清除歷史殘留的拼錯資料夾 `crets/`。
  * **台新憑證路徑探測強化 (`taishin_client.py`)**：[`taishin_client.py`](/taishin_client.py) 的 `TaishinCredentials.from_env()` 新增多層 fallback 探測順序（`TAISHIN_CERT_PATH` ➔ `certs/taishin_cert.pfx` ➔ `certs/{person_id}.pfx` ➔ `certs/*.pfx`），確保身分證字號命名之憑證在未明確指定環境變數時亦能正確載入。
  * **Google 服務帳號金鑰跨環境容錯與向後相容**：在 [`fundamental_cache.py`](/fundamental_cache.py)、[`taishin_portfolio_service.py`](/taishin_portfolio_service.py)、[`finmind_stock_scanner.py`](/finmind_stock_scanner.py) 與 [`taxonomy_service.py`](/taxonomy_service.py) 中，實作雙向相容探測順序（`GOOGLE_APPLICATION_CREDENTIALS` ➔ `certs/sheetbot.json` ➔ `./sheetbot.json`），無論本地 Windows 將金鑰收納於 `certs/` 或 Linux 伺服器放在舊有路徑，皆能無縫自動偵測。
  * **文件與環境範例同步更新**：同步更新 [`README.md`](/README.md)（補齊 GCP VM PSCP 雙向下載與上傳指令教學）與 [`.env.example`](/.env.example) 之 `GOOGLE_APPLICATION_CREDENTIALS=certs/sheetbot.json` 說明。

---

## [v5.0.1] - 2026-10-30
### 🔧 優化與修正 (Changed & Fixed)
* **GitHub Pages 戰情室上傳自動重試與單股診斷容錯隔離**：
  * [`github_uploader.py`](/github_uploader.py) 新增 `_request_with_retry()`，針對 GitHub Contents API 的 `429/500/502/503/504` 與網路瞬斷自動執行指數退避重試（`2s, 4s, 8s`）。
  * [`fundamental_analyzer.py`](/fundamental_analyzer.py) 的 `run_full_diagnosis()` 將 `render_and_publish_war_room_html()` 包覆於 `try...except` 中，確保偶發上傳失敗時仍能將 `ai_summary_json` 寫入 `00_Watchlist_Master` 並保留該股參與 Stage 2 決選（解決 `2834 臺企銀` 因 GitHub HTTP 500 整檔報廢的問題）。
* **控股／金控／特殊產業資產負債表總權益自動校正與科目別名擴充**：
  * [`fundamental_config.py`](/fundamental_config.py) 的 `ACCOUNT_ANCHOR_MAP` 調整將 `"TotalEquity"` 與 `"TotalLiabilities"` 優先於 `"Equity"` 與 `"Liabilities"`，並補齊 `資產合計`、`負債合計`、`權益合計`、`股東權益總計` 等別名。
  * [`fundamental_cache.py`](/fundamental_cache.py) 的 `_normalize_quarterly_statement()` 在處理資產負債表時，若資產與負債總額皆有效但 `total_equity` 缺漏或因非控制權益差額導致失衡（如 `2905 三商`），自動以 `total_assets - total_liabilities` 校正 `total_equity`（同時保留原始 `parent_equity` 供母公司 ROE 計算）。
* **股利政策表 30 天 TTL 判定修正與 `DataLoader` 登入複用**：
  * [`fundamental_cache.py`](/fundamental_cache.py) 的 `need_div` 改以 `06_Dividend_Policy.updated_at`（上次同步時間）判定 30 天 TTL，並在到期重查無新配息時刷新最新一筆 `updated_at`，解決除息旺季過後每日重複下載 `TaiwanStockDividend` 的問題。
  * [`chart_generator.py`](/chart_generator.py) 新增 `_get_finmind_loader()` 複用已登入的 `DataLoader` 實例，消除每檔股票繪製戰情室 K 線時重複呼叫 `login_by_token` 與觸發限流等待的額外耗時。
* **Google AI Studio 請求逾時調整**：
  * [`ai_service.py`](/ai_service.py) 將 `GOOGLE_AI_HTTP_TIMEOUT_MS` 設定為 `300_000`（300 秒），並同步更新 [`tests/test_ai_weather.py`](/tests/test_ai_weather.py)、[`tests/test_stock_features.py`](/tests/test_stock_features.py)、[`tests/test_fundamental_analyzer.py`](/tests/test_fundamental_analyzer.py)、[`tests/test_fundamental_cache.py`](/tests/test_fundamental_cache.py) 單元測試。

---

## [v5.0.0] - 2026-10-29
### ✨ 新增功能 (Added)
* **SASD v5.0 全市場動態掃描與雙軌量能守門員**：
  * 新增 [`taxonomy_service.py`](/taxonomy_service.py)：`fetch_twse_tpex_daily_snapshot`（TWSE/TPEx 盤後快照）、`update_registry_with_daily_snapshot`（20 日滾動均量＋連續缺漏自動標記 DELISTED）、`passes_dual_track_liquidity`（當日量 / 20 日均量 / 成交金額任一達標即放行）。
  * `finmind_scanner.json` 改為 `industries: ["ALL"]` 並新增量能門檻、Taxonomy / Registry 路徑等設定鍵（[`finmind_scanner.json`](/finmind_scanner.json)）。
  * 新增 CLI 子命令 `init-universe`：以 FinMind 近 30 日日線初始化 `stock_universe_registry.json`（7 天內已處理者跳過，支援斷點續傳；無近期日線標記下市）。
* **細分產業與同業知識庫**：新增第 12 張工作表 `08_Stock_Taxonomy`（[`fundamental_config.py`](/fundamental_config.py)）與本地快取 `finmind_reports/.state/stock_taxonomy.json`（TTL 90 天）；Yahoo 業務簡介 RAG ＋ `GEMINI_MODEL` 產生標籤，同業代號經真實股票字典防幻覺校驗；AI 失敗時不寫入快取。
* **報表整合**：19:00 / 22:30 Discord 快報、22:00 Stage 2 dossier 與 AI 嚴選報告附加「🏷️ 細分產業｜🔗 相似同業」；`/stock_ai` 報告首段與 `{stock_id}_fund.html` 戰情室標頭同步顯示（[`fundamental_analyzer.py`](/fundamental_analyzer.py)、[`alignment_ai_picker.py`](/alignment_ai_picker.py)）。

### 🔧 優化與修正 (Changed & Fixed)
* `_configured_universe()` 支援 `ALL` / `*`、4 碼普通股過濾與 Stage 1 預篩，並加入**跨產業全域去重 (seen_stock_ids)**，徹底消除 FinMind 電子工業與細分次產業重複掛名導致的個股雙重掃描；所有 FinMind 限流 context 統一加上 `only_hosts=("finmindtrade.com",)`，避免 TWSE/TPEx/Yahoo 呼叫誤耗配額（[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)）。
* `limit_stage2_candidates()`（同細分最多 3 檔）與 `enforce_sector_cap()`（同細分最多 2 檔）改以 `sub_industry` 為優先分群鍵，缺值退回官方 `industry_category`。
* 新增測試 [`tests/test_taxonomy_and_prefilter.py`](/tests/test_taxonomy_and_prefilter.py)。

---

## [v4.0.0] - 2026-10-29
### ✨ 新增功能與架構升級 (Added & Changed)
* **SASD v4.0 實戰邏輯邊界補丁**：
  * **AI 模型路由更新（Stage1/Stage2 分離）**：`/stock_ai` 的「專題問答」與「多股比較」改走 Vertex AI（`VERTEX_STAGE1_MODEL`）；22:00 單股診斷仍先走 Google AI Studio（`STAGE1_MODEL`）重試，失敗後自動升級至 Vertex AI（`VERTEX_STAGE1_MODEL`）；跨股 Stage 2 決策固定走 Vertex AI（`VERTEX_STAGE2_MODEL`）（[`ai_service.py`](/ai_service.py), [`stock_ai_command.py`](/stock_ai_command.py), [`alignment_ai_picker.py`](/alignment_ai_picker.py), [`README.md`](/README.md)）。
  * **Stage 2 Prompt 分流（22:30 反彈 vs 22:00 趨勢）**：反彈模式不再套用「17MA 持續下彎扣 15 分」條款，改以「45MA/117MA 守穩 + 收盤強度 >= 0.55 + 反彈至 17MA 空間 >= 5%」檢核，且第一目標價優先設為 17MA 反壓（[`alignment_ai_picker.py`](/alignment_ai_picker.py)）。
  * **Stage 2 前 12 檔 Python 排序改良**：裁剪不再僅依 Stage 1 score，新增「天量過熱(>4.5x) / 已超漲(>17MA+12%)」降權，並在進入 Stage 2 Prompt 前強制同產業最多 3 檔（[`alignment_ai_picker.py`](/alignment_ai_picker.py), [`tests/test_alignment_ai_picker.py`](/tests/test_alignment_ai_picker.py)）。
  * **舊快取自動升級（Schema Check）**：命中快取時若 `ai_summary_json` 缺少 `trade_plan` 或 `trend_tags`，視為 cache miss 重新呼叫 Stage 1 更新快取（[`fundamental_analyzer.py`](/fundamental_analyzer.py), [`tests/test_fundamental_analyzer.py`](/tests/test_fundamental_analyzer.py)）。

* **SASD v4.0 雙軌 AI 診斷與嚴選升級**（Stage 0 Python 預篩 → Stage 1 單股審計 → Stage 2 紅藍軍辯證）：
  * **Stage 1 Prompt 全面改寫**：Step 1~7 先審計、最後才評分（避免錨定偏誤）；亮點/風險改為 1~4 點動態（重質不重量，天量過熱/法人倒貨/業外扭曲不得遺漏）；`SUMMARY_JSON` 新增 `trend_tags`（含 `fcf_nature` 區分戰略擴產 vs 結構性失血）與 `trade_plan`（進場觸發、目標價、停損、紅軍失效條件）。
  * **Stage 0 RSS 清洗與 Sanitizer**：新增 `filter_and_clean_rss()`（剔除盤中標題黨、逾 180 天舊聞、標題與摘要重複 > 85% 之空殼並標註無內文）、`sanitize_stage1_json()`（法說無內容強制 `無/無資料`、亮點/風險 1~4 點、補齊結構、`2026Q9` → `2026-09`、目標價不高於收盤加註警示）。
  * **Stage 0 硬性排雷**：`/stock_ai` 為軟性「🚨 系統硬傷警示」；22:00 排程對「日量 < 300 張」或「營益率 < 0 且合約負債 < 1 億」直接硬性攔截並併入最終 `avoid`（`hard_prefilter` / `merge_pre_filtered_avoid`，日量攔截於 Stage 1 之前執行以節省 Token）。
  * **Stage 1 模型路由**：預設改為付費版 `gemini-3.8-flash`（`.env` `STAGE1_MODEL`），不再降級 flash-lite（`STAGE1_FALLBACK_MODEL` 可選填）。
  * **`/stock_ai` 新增 `tier` 參數**：`標準 (3.8 Flash)`（預設）或 `大師 (ARGON)`（Vertex AI `VERTEX_MODEL`）；回覆最後附「交易計畫」Embed。
  * **Stage 2 Prompt 改寫（CIO/CRO 紅藍軍）**：條件式進場觸發 `entry_zone_and_trigger`、目標價防呆、景氣循環股 P/E 上限、FCF 擴產豁免與一票否決；輸出欄位改為 `bull_thesis` / `bear_case_and_invalidation` / `sector`。Discord 推播與 `AI_Daily_Picks`（`entry_thesis` / `risk_note`）同步改讀新欄位（保留舊欄位 fallback）。
  * **Stage 2 組合風控**：候選 > 15 檔時依 Stage 1 評分保留前 12 檔（`limit_stage2_candidates`）；**同產業最多入選 2 檔**由 Python 強制執行（`enforce_sector_cap`，超額移入 watchlist）。
  * **資料卡 [B] 擴充**：新增 PE/PB、毛利率/營益率 QoQ·YoY、近 3 月平均營收 YoY 與動能判讀（`build_snapshot_trend_lines`）。
  * 相關檔案：[`fundamental_config.py`](/fundamental_config.py), [`fundamental_analyzer.py`](/fundamental_analyzer.py), [`ai_service.py`](/ai_service.py), [`stock_ai_command.py`](/stock_ai_command.py), [`alignment_ai_picker.py`](/alignment_ai_picker.py), [`tests/test_alignment_ai_picker.py`](/tests/test_alignment_ai_picker.py), [`tests/test_stage_guards.py`](/tests/test_stage_guards.py)

### 🔧 優化與修正 (Changed)
* `/stock_ai` 人類可讀診斷文字截斷上限由 3800 提高至 6000 字（Step 1~7 內容較長）。

---

## [v3.5.1] - 2026-10-28
### ✨ 新增功能與架構升級 (Added & Changed)
* **Google AI Studio 呼叫升級為 `models.generate_content` + ThinkingConfig(128)，並新增單次 AI 呼叫日誌（每日單檔）**：
  * Google AI Studio 由舊版 `client.interactions.create` 全面切換為 `client.models.generate_content(..., config=GenerateContentConfig(thinking_config=ThinkingConfig(thinking_budget=128)))`。
  * 新增 `finmind_reports/logs/YYYY-MM-DD_ai_calls.log`：每次 AI 呼叫以「完整 Prompt + 完整 Output」寫入，並透過鎖定確保不互相穿插（供追查與除錯）。
  * 相關檔案：[`ai_service.py`](/ai_service.py), [`deploy/finmind-ai-pick.service`](/deploy/finmind-ai-pick.service)

* **22:00 單股診斷升級：主模型 `gemini-flash-latest` + 429/503 長等待重試 + 降級 `gemini-flash-lite-latest`**：
  * 依 SASD v3.5.1 規格，將單股基本面診斷改為「主模型 → 重試 → 降級模型 → 重試」的策略，降低 free-tier 額度波動造成的失敗率。
  * 相關檔案：[`ai_service.py`](/ai_service.py), [`fundamental_analyzer.py`](/fundamental_analyzer.py)

* **「分析模型：{response.model_version}」全面寫入 Discord 回覆、戰情室與 Google Sheets 快取**：
  * 單股診斷、專題問答、多股比較與 22:00/22:30 Vertex AI 決策報告皆會顯示實際 `model_version`。
  * 新增 `00_Watchlist_Master.ai_model_version` 欄位，並將 `model_version` 寫入 `ai_summary_json`（快取命中仍可顯示）。
  * 相關檔案：[`fundamental_config.py`](/fundamental_config.py), [`fundamental_analyzer.py`](/fundamental_analyzer.py), [`stock_ai_command.py`](/stock_ai_command.py), [`alignment_ai_picker.py`](/alignment_ai_picker.py)

### 🔧 優化與修正 (Changed)
* **修正 22:00/22:30 候選股戰情室發布範圍：落實「只要經過 AI 分析即上傳戰情室 HTML 並回填 Google Sheets」**：
  * **問題成因**：原先 `finmind_scanner.json` 中 `publish_war_room_for_all_candidates` 設為 `false`，且決策後僅對 `decision["top_picks"]`（5 檔）執行 HTML 生成與上傳，導致其餘完成 AI 深度分析的標的（如次佳名單 WATCHLIST、避開名單 AVOID 等 6 檔）未生成戰情室網頁，其 `war_room_url` 亦未寫入 `00_Watchlist_Master` 與 `AI_Daily_Picks`。
  * **修正邏輯**：
    1. 將 `finmind_scanner.json` 的 `publish_war_room_for_all_candidates` 預設值調整為 `true`，`alignment_ai_picker.py` 讀取 config 之 fallback 亦改為 `True`。
    2. 深度分析階段讓所有進入個股診斷的標的皆自動發布戰情室 HTML 並上傳 GitHub。
    3. 跨股決策後加入安全巡檢機制，遍歷 `results`（及 22:30 `ai_results`）中所有完成分析之標的，若尚未具備網址則自動補發布戰情室並同步回填 `00_Watchlist_Master`，確保寫入 `AI_Daily_Picks` / `Rebound_Watchlist` 時所有分析過個股均帶有完整 GitHub Pages URL。
  * 相關檔案：[`alignment_ai_picker.py`](/alignment_ai_picker.py), [`finmind_scanner.json`](/finmind_scanner.json), [`README.md`](/README.md), [`tests/test_alignment_ai_picker.py`](/tests/test_alignment_ai_picker.py)

* **22:00 AI 單股分析呼叫節流時間調整為 13 秒**：
  * `ai_picker_call_interval_seconds: 4.5 → 13.0`，避免連續多檔診斷觸發 429。
  * 相關檔案：[`finmind_scanner.json`](/finmind_scanner.json), [`alignment_ai_picker.py`](/alignment_ai_picker.py)

* **保留期清理擴充：同步刪除過期 AI 呼叫日誌**：
  * `_cleanup_old_daily_reports` 會一併清理 `logs/*_ai_calls.log`（超過 retention_days）。
  * 相關檔案：[`finmind_stock_scanner.py`](/finmind_stock_scanner.py)

* **systemd service 日誌同步輸出到 Serial Console**：
  * `StandardOutput=journal+console` / `StandardError=journal+console`，讓 GCP serial console 可看到每次 AI 呼叫的單行 telemetry。
  * 相關檔案：[`deploy/finmind-scan.service`](/deploy/finmind-scan.service), [`deploy/finmind-ai-pick.service`](/deploy/finmind-ai-pick.service), [`deploy/finmind-rebound-ai.service`](/deploy/finmind-rebound-ai.service)

* **單元測試同步更新**：
  * 更新 AI 呼叫 mock（`interactions.create` → `models.generate_content`）與新增 log cleanup/model_version 相關測試。
  * 相關檔案：[`tests/test_ai_weather.py`](/tests/test_ai_weather.py), [`tests/test_alignment_ai_picker.py`](/tests/test_alignment_ai_picker.py), [`tests/test_fundamental_analyzer.py`](/tests/test_fundamental_analyzer.py), [`tests/test_finmind_stock_scanner.py`](/tests/test_finmind_stock_scanner.py)

---

## [v3.4.1] - 2026-10-27
### 🔧 優化與修正 (Changed)
* **關閉財報 Markdown 表格科學記號顯示 ([`fundamental_analyzer.py`](/fundamental_analyzer.py))**：
  * 將 `build_markdown_context`（表 1 ~ 表 6）與 `build_latest_ma_context`（表 7）中所有 `to_markdown(index=False)` 呼叫全面加上 `floatfmt=".2f"`，強制關閉 `tabulate` 預設對大數值轉為科學記號（如 `2.89105e+08`）的行為，改以固定小數點後兩位完整呈現原始數值。

---

## [v3.4.0] - 2026-10-26
### ✨ 新增功能与架構升級 (Added & Changed)
* **解耦舊版 `ai_weather.py`，徹底拆分為獨立之 [`ai_service.py`](/ai_service.py) 與 [`weather_service.py`](/weather_service.py)**：
  * 移除舊時代混合檔案 `ai_weather.py`，將台北氣象預報（Open-Meteo API 與 `/weather` 指令）完全獨立至 [`weather_service.py`](/weather_service.py)。
  * 新增 [`ai_service.py`](/ai_service.py) 統一管理所有 AI 模型呼叫與 `/ai` 指令，並全面更新 [`bot_server.py`](/bot_server.py)、[`bot.py`](/bot.py)、[`fundamental_analyzer.py`](/fundamental_analyzer.py)、[`stock_ai_command.py`](/stock_ai_command.py) 與 [`alignment_ai_picker.py`](/alignment_ai_picker.py) 之模組引用。
* **導入「雙軌 AI 供應商分流架構」：22:00 跨股彙總選股升級使用付費版 Vertex AI，其餘維持免費版 Google AI Studio ([`ai_service.py`](/ai_service.py), [`alignment_ai_picker.py`](/alignment_ai_picker.py))**：
  * **付費版 Vertex AI (`ask_vertex_ai` / `get_vertex_model`)**：專用於 22:00（及 22:30 反彈開啟 AI 時）的 `run_portfolio_selection` 跨股總決策選股。
    * 固定以 `.env` 中的 `VERTEX_MODEL` 為主（覆蓋 `finmind_scanner.json` 的 `ai_picker_portfolio_model`），搭配 `GOOGLE_CLOUD_PROJECT_ID`、`GOOGLE_CLOUD_LOCATION` 與 `VERTEX_API_KEY` 初始化 `genai.Client(vertexai=True, ...)`。
    * **堅持決策品質不降級**：遇到網路或 429/500/502/503/504 (`deadline_exceeded`) 暫時性錯誤時，僅在 Vertex AI 內部進行指數退避重試（3s / 6s / 12s）；若仍失敗則直接報錯並推播提醒至 Discord，絕不降級至免費版模型。
  * **免費版 Google AI Studio (`ask_gemini` / `get_gemini_model`)**：用於 22:00 第一階段逐股基本面財報診斷 (`FundamentalAnalyzer`)、`/stock_ai` 單股/多股問答與 `/ai` 日常問答，兼顧零成本與高效率；即使未指定 `fallback_model`，遇到 `504 deadline_exceeded` 等暫時性錯誤亦會自動退避重試。
* **擴充暫時性錯誤重試特徵與單元測試 ([`ai_service.py`](/ai_service.py), [`tests/test_ai_weather.py`](/tests/test_ai_weather.py), [`tests/test_alignment_ai_picker.py`](/tests/test_alignment_ai_picker.py))**：
  * 將 `502`、`504`、`deadline_exceeded`、`deadline expired`、`timed out`、`timeout`、`internalservererror` 納入 `_RETRYABLE_ERROR_MARKERS`，解決長 Prompt 偶發 `504 Deadline expired before operation could complete` 時未觸發重試即中斷的問題。
  * 新增 `VertexAiTests` 與 `504 deadline_exceeded` 自動重試測試（全專案 82 項單元測試全數通過）。

---

## [v3.3.1] - 2026-10-22
### 🔧 優化與修正 (Changed)
* **Discord 分段推播在「關聯回覆」續篇不再重複標題，直接接續股票條目 ([`alignment_ai_picker.py`](/alignment_ai_picker.py), [`finmind_stock_scanner.py`](/finmind_stock_scanner.py))**：
  * 當第 2 段起訊息以 `message_reference` 回覆第 1 段時，自動移除續篇內重複的標題與 `（續）`，讓閱讀更聚焦。
  * 同步擴充測試覆蓋續篇 trim 行為（[`tests/test_alignment_ai_picker.py`](/tests/test_alignment_ai_picker.py), [`tests/test_finmind_stock_scanner.py`](/tests/test_finmind_stock_scanner.py)）。
* **22:30 型態 A 反彈清單移除 Markdown 粗體符號 `**`，改善複製到 LINE 的可讀性 ([`finmind_stock_scanner.py`](/finmind_stock_scanner.py))**：
  * 將標題區與個股條目中的 `**...**` 改為純文字，避免跨平台貼上出現 `**` 雜訊。

---

## [v3.3.0] - 2026-10-21
### ✨ 新增功能 (Added)
* **補足左側反彈契機：「型態 A（高點急跌回踩長均線反彈）」量化掃描系統 ([`finmind_stock_scanner.py`](/finmind_stock_scanner.py), [`alignment_ai_picker.py`](/alignment_ai_picker.py))**：
  * 新增 `classify_rebound_signal` 與 `scan_rebound_from_prices`：從 `daily/{date}_prices.csv` 讀取近 60 個交易日數據，嚴格篩選同時滿足五大條件之均值回歸標的：
    1. **長線護體**：`MA45 >= MA117 > MA189`（長期多頭結構未破壞）。
    2. **高點回跌門檻（位階分級 ＋ 跌幅 >= 10%）**：`30~150元` 回跌 $\ge 10$ 元、`150~500元` 回跌 $\ge 30$ 元、`500~1,000元` 回跌 $\ge 100$ 元、`>=1,000元` 回跌 $\ge 300$ 元，且自近 60 日高點 (`high_60d`) 跌幅 $\ge 10\%$。
    3. **下有長均線支撐**：今日收盤價落在下方 `45MA`（季線）或 `117MA`（半年線）的 `-1.5% ~ +2.5%` 區間內。
    4. **上有反彈空間**：收盤價低於 `17MA`，且反彈至 `17MA` 的空間 $\ge 5\%$。
    5. **K 線收盤強度濾網**：計算 `收盤強度 = (Close - Min) / (Max - Min)`，硬性要求 $\ge 0.55$（排除長上影線假反彈股）。
  * 產出本地檔案：`daily/{date}_rebound_signals.csv` 與 `daily/{date}_rebound_failures.csv`。
* **大盤總經視角連動：大盤環境紅綠燈機制 (`Market Regime Filter`) ([`finmind_stock_scanner.py`](/finmind_stock_scanner.py), [`alignment_ai_picker.py`](/alignment_ai_picker.py))**：
  * 新增 `evaluate_market_regime` 與 `fetch_or_load_market_regime`（預設以加權指數 **`TAIEX`** 為大盤基準並快取至 `daily/{date}_market_regime.json`）：
    * `🟢綠燈`（大盤 $\ge 17\text{MA}$ 與 $45\text{MA}$ 且 $17\text{MA}$ 向上）：偏多環境，順勢主推「17/45MA 金叉突破」。
    * `🟡黃燈`（大盤跌破 $17\text{MA}$ 但守住 $45\text{MA}/117\text{MA}$）：震盪盤整，系統提高「型態 A 反彈清單」推薦權重。
    * `🔴紅燈`（大盤跌破 $45\text{MA}$ 且季線下彎）：空頭警戒，強制在 AI 報告與 Discord 標註防禦警示，嚴格過濾基本面。
  * **免除產業排除干擾並自動快取日線**：大盤紅綠燈採定向獨立抓取，完全不受 `excluded_industry_categories`（排除 ETF/大盤）影響；並在 19:00 自動將 `TAIEX` 日線追加進 `prices.csv`，使 22:00 與 22:30 秒級重算零額外 API 消耗。
* **Google Sheets 擴充第 11 張工作表 `Rebound_Watchlist` ([`fundamental_config.py`](/fundamental_config.py), [`finmind_stock_scanner.py`](/finmind_stock_scanner.py))**：
  * 新增 `Rebound_Watchlist` Schema 與 `sync_rebound_watchlist_to_gsheet`，完整記錄 `pk_key`, `stock_id`, `stock_name`, `industry_category`, `scan_date`, `close_price`, `high_60d`, `drop_amount`, `drop_pct`, `support_ma`, `support_price`, `target_ma17`, `potential_return_pct`, `volume_status`, `market_light`, `ai_summary_json`, `war_room_url`。
* **新增每日 22:30 獨立排程與 CLI 子命令 `analyze-rebound` ([`deploy/finmind-rebound-ai.service`](/deploy/finmind-rebound-ai.service), [`deploy/finmind-rebound-ai.timer`](/deploy/finmind-rebound-ai.timer), [`finmind_scanner.json`](/finmind_scanner.json))**：
  * 新增 `python finmind_stock_scanner.py analyze-rebound`（支援 `--date`、`--run-ai`、`--no-ai`、`--force-ai`、`--dry-run`）。
  * 支援兩階段彈性決策：第一階段預設 `rebound_auto_run_ai: false`，先推播「今日符合反彈條件標的總數」與清單至 Discord 並寫入 `Rebound_Watchlist`；當開啟 `rebound_auto_run_ai: true`（且檔數落於 `3 ~ 15` 檔區間）或傳入 `--run-ai` 時，自動銜接 AI 深度財報診斷與推播。

### 🔧 優化與修正 (Changed)
* **AI 嚴選總決策 Prompt (`portfolio_selection`) 四大法人操盤規範全面升級 ([`fundamental_config.py`](/fundamental_config.py), [`alignment_ai_picker.py`](/alignment_ai_picker.py))**：
  1. **大盤環境背景宣告**：動態注入當日 `🟢綠燈 / 🟡黃燈 / 🔴紅燈` 狀態，要求 AI 動態調整進場防守係數。
  2. **戰術操作定位分流 (`tactical_type`)**：強制將每檔入選股歸類為 `🎯 短中期波段持有 (5~20日)`、`⚡ 短線價差/當沖` 或 `🏦 長線價值抱單` 並標註依附均線。
  3. **法人測幅三刀流 (`target_price_1`, `target_price_2`, `stop_loss_price`)**：結合 `05_AI_Metrics_Wide` 之 `TTM_EPS` 與本益比區間、`17MA 正乖離極值 (+12%)` 及 `N 字箱型等幅測距`，在結構化 JSON 與 Discord 報告具體輸出第一目標價、第二目標價與嚴格停損價（-4% 或跌破支撐）。
  4. **勝率優化與排雷確認**：強制審視近 5 日法人買賣超與自由現金流（FCF），若技術面反彈但法人連續大賣且 FCF 為負，強制列入風險警示或降級 (`avoid` / `watchlist`)。
* **Discord 超長文字自動分段推播支援「關聯回覆 (Message Reference)」機制 ([`alignment_ai_picker.py`](/alignment_ai_picker.py), [`finmind_stock_scanner.py`](/finmind_stock_scanner.py))**：
  * 解決 22:00 AI 總決策、22:30 型態 A 反彈與 19:00 均線快報在文字超過 1,800 字元被截斷分段發送時，接續訊息與首則訊息各自獨立、無關聯性的問題。
  * 系統自動擷取首則推播訊息之 Discord Message ID，後續接續分段一律帶入 `message_reference: {"message_id": first_id, "fail_if_not_exists": False}` 與 `allowed_mentions: {"replied_user": False}`，呈現與 `/stock_ai` 完全一致的回覆串連線條，確保閱讀體驗統一。
* **單元測試擴充**：於 [`tests/test_finmind_stock_scanner.py`](/tests/test_finmind_stock_scanner.py) 與 [`tests/test_alignment_ai_picker.py`](/tests/test_alignment_ai_picker.py) 新增型態 A 篩選、K 線收盤強度濾網、大盤紅綠燈、`Rebound_Watchlist`、戰術定位測幅渲染與 Discord 超長分段關聯回覆測試（共 75 項測試全數通過）。

---

## [v3.2.4] - 2026-10-21
### 🔧 優化與修正 (Changed)
* **移除舊版 `{date}_signals.csv` 產出，統一以 `{date}_alignment_signals.csv` 作為均線清單資料源 ([`finmind_stock_scanner.py`](/finmind_stock_scanner.py), [`alignment_ai_picker.py`](/alignment_ai_picker.py))**：
  * 19:00 掃描不再產生 `daily/{date}_signals.csv`（含每市場/產業中繼 `signals_*.csv`），僅保留 `prices`／`alignment_signals`／`failures`。
  * `MA_Signal_Tracker` 同步資料來源改為 `alignment_signals`（自動欄位相容：`MA17_MA45_gap_percent` → `gap_percent`），並將設定鍵更名為 `sync_alignment_to_gsheet`（`sync_signals_to_gsheet` 保留向下相容）。
  * 調整本地保留期清理規則：不再自動刪除歷史 `daily/*_signals.csv` 舊檔，避免誤刪。
  * 測試同步更新：[`tests/test_finmind_stock_scanner.py`](/tests/test_finmind_stock_scanner.py)。

* **縮減 19:00 Discord 均線排列快報每檔輸出欄位，提高可讀性 ([`finmind_stock_scanner.py`](/finmind_stock_scanner.py))**：
  * `format_alignment_report` 移除每檔股票後段的 `MA3/MA17/MA45/MA117/MA189` 數值與 `17/45 差`，僅保留「訊號類型、收盤、量能狀態、17MA 走勢」等關鍵資訊。

---

## [v3.2.3] - 2026-10-20
### ✨ 新增功能：資料層／策略層拆分，秒級重算 (Added)
* **新增 CLI 子命令 `recalc-signals` ([`finmind_stock_scanner.py`](/finmind_stock_scanner.py))**：直接讀取 19:00 已存檔的 `daily/{date}_prices.csv`（內含近一年算好的 MA 與成交量），以純本地運算重新套用訊號規則，**0 次 FinMind 請求、約 2 秒完成**（原本需重抓約 1 小時）。
  * 新增 `recalc_signals_from_prices`（純函式）與 `recalc_from_cache`（讀檔／寫檔／Sheets／Discord 編排），並抽出 `SIGNAL_CSV_COLUMNS`、`ALIGNMENT_CSV_COLUMNS` 常數。
  * 參數：`--date`、`--dry-run`（只預覽不寫入）、`--no-gsheet`、`--no-discord`、`--output-dir`、`--config`。
  * 19:00／22:00 `systemd` 兩班車流程與服務檔完全不變；調整門檻後可 `recalc-signals` ➔ `analyze-alignment`，22:00 對已分析股票直接命中 Sheets 快取。
  * 測試：[`tests/test_finmind_stock_scanner.py`](/tests/test_finmind_stock_scanner.py) 新增 `RecalcFromCacheTests`。

### ✨ 均線排列訊號邏輯升級 (Improved)
* **17/45MA 雙區間訊號判讀全面重構（「-1.5% ~ 0% 即將金叉」＋「0% ~ +2.5% 剛金叉起漲」）([`finmind_stock_scanner.py`](/finmind_stock_scanner.py))**：
  * **解決舊版 `1%` 門檻過於嚴苛之痛點**：舊版限制 `1%` 導致強勢股剛黃金交叉 2~3 天（17MA 與 45MA 開口拉開至 1.2%~2.5%）即過早自追蹤表剔除，無法追蹤「初升段」與「首次量縮回測 17MA 支撐」之安全甜蜜買點。
  * **雙區間訊號標準化**：
    * `即將金叉`（差距 `-1.5% <= gap < 0%`）：17MA 處於 45MA 下方 1.5% 內且 3MA 已率先站上所有均線，蓄勢即將金叉。同時排除落後超過 -1.5%（如 -5%）之假反彈弱勢股。
    * `剛金叉起漲`（差距 `0% <= gap <= +2.5%`）：17MA 正式站上 45MA，五線標準多頭排列（`3MA >= 17MA >= 45MA > 117MA > 189MA`），開口處於 +2.5% 內之初升段安全起漲區。
  * **Google Sheets 與 Discord 視覺化同步升級**：
    * `MA_Signal_Tracker` 每日執行狀況智慧辨識：當訊號由「即將金叉」轉為「剛金叉起漲」，自動標記 `🔥 轉強突破（即將金叉 ➔ 剛金叉起漲｜連 X 日｜差距 X.XX%）`；反之標記 `⚠️ 均線拉回`。
    * 條件格式上色：`剛金叉起漲`（含舊版 `已超過`）標記為**暖橘紅底深橘字**；`即將金叉`（含舊版 `接近`）標記為**柔和藍底深藍字**。
    * 19:00 Discord 快報條件標題與篩選規則同步更新為雙區間標準。

### 🔧 錯誤修正 (Fixed)
* **22:00 AI 嚴選報告導入多階自我修復式 JSON 解析器 (`parse_portfolio_json`) ([`alignment_ai_picker.py`](/alignment_ai_picker.py), [`fundamental_config.py`](/fundamental_config.py))**：
  * **根治 LLM 結尾幻覺與陣列未閉合造成的解析中斷**：針對 Gemini 生成長篇 JSON 在末端偶發漏閉合 `]` 或附加尾隨單詞（如 `} questionnaires}`）的情況，導入四階容錯修復流程（精確切片 ➔ 尾部雜字與漏閉合修復 ➔ 尾隨逗號清洗 ➔ 括號平衡重構），徹底避免前段 99% 精準分析因末尾微小語法問題而降級為未結構化文字。
  * **Prompt 約束升級**：在 `portfolio_selection` 提示詞中強化結尾結構規範（嚴禁額外雜字、註解，陣列必須以 `]` 正確閉合）。


---

## [v3.2.2] - 2026-10-19
### ✨ 新增功能 (Added)
* **專業操盤手視角「黃金量能三維度」全面導入 ([`finmind_stock_scanner.py`](/finmind_stock_scanner.py), [`fundamental_config.py`](/fundamental_config.py), [`alignment_ai_picker.py`](/alignment_ai_picker.py), [`fundamental_analyzer.py`](/fundamental_analyzer.py))**：
  * **零額外 API 額度消耗**：直接從 FinMind `taiwan_stock_daily` 既有 `Trading_Volume`（股數）換算「張數 (`/ 1000`)」，同步計算 **`成交量(張)`**、**`5日均量(張)`（1 週短線動能）**、**`20日均量(張)`（1 個月機構基準量）** 與 **`量能狀態(量比)`（今日量 ÷ 20MA 均量 ＋ 5MA vs 20MA 多頭量構）**。
  * **6 大量能狀態智慧判讀 (`describe_volume_status`)**：
    * `🔥 放量點火 (>= 2.0x)`：主力真金白銀進場點火，突破最具可信度。
    * `📈 溫和放量 (1.2x ~ 2.0x)`：健康推升量，籌碼穩定換手。
    * `➡️ 量能平穩 (0.8x ~ 1.2x)`：正常量能。
    * `💧 量縮整理 (< 0.8x)`：拉回不破 `17MA` 屬主力鎖碼惜售；突破日若無量則提防假突破。
    * `⚠️ 天量過熱 (> 4.5x)`：爆出超過月均量 4.5 倍以上天量，警示短線隔日沖或主力趁利多倒貨風險。
    * `⚠️ 低量冷門 (< 500張)`：20 日均量與今日量皆低於 500 張，警示流動性不足與滑價風險。
  * **Google Sheets `MA_Signal_Tracker` 擴充與視覺化上色**：
    * 新增 4 欄：`成交量(張)`、`5日均量(張)`、`20日均量(張)`、`量能狀態(量比)`（共 22 欄，支援既有歷史資料與 `{date}_prices.csv` 自動回填）。
    * 自動套用千分位整數格式 `#,##0`；`量能狀態(量比)` 含 `🔥` 或 `📈` 自動標示**橘紅底粗體**，含 `低量冷門` 自動標示**淺灰底深灰字**。
  * **19:00 Discord 強勢股快報、22:00 AI 嚴選與 `/stock_ai` 全面連動**：
    * **19:00 快報 (`format_alignment_report`)**：每檔標的直接顯示 `量能: 🔥 放量點火 (2.45x｜5MA>20MA) [今 5,820張 / 5MA 3,410張 / 20MA 2,380張]`。
    * **22:00 AI 嚴選 (`alignment_ai_picker.py`)**：Dossier 與 Discord 推播卡片同步納入量能結構，並升級 `portfolio_selection` Prompt，引導 AI 優先加分「帶量突破 (`1.5x ~ 3.5x`) 或強勢股量縮回測 17MA 支撐」，自動降評 `< 500 張` 殭屍股與 `> 4.5x` 天量爆量股。
    * **`/stock_ai` 單股診斷 (`fundamental_analyzer.py`)**：表 7 新增當日量能結構摘要與近 5 日成交量（張）明細，Prompt 第 6 節升級為「技術面與量價配合綜合結論」。

### 🔧 錯誤修正 (Fixed)
* **修正 22:00 AI 嚴選個股戰情室網址未回寫與過期網頁未覆蓋問題 ([`alignment_ai_picker.py`](/alignment_ai_picker.py), [`fundamental_analyzer.py`](/fundamental_analyzer.py))**：
  * **修正未寫回 `00_Watchlist_Master.war_room_url`**：過去 22:00 選出 `TOP_PICK` 時，在產生並上傳 HTML 後未呼叫 `cache._update_watchlist_master`，導致 Google Sheets 欄位維持空白（僅 Discord 與 `AI_Daily_Picks` 有網址）。已修正為發布成功後立即自動同步回寫。
  * **修正「已曾分析過之個股」戰情室 HTML 停留在舊日期未更新**：過去因判斷 `if report.war_room_url: continue`，只要該股先前曾分析過，便會跳過發布，導致網頁停留在舊版。已修正為若當日重新執行 AI 診斷（`not report.cached`），一律強制重新渲染最新全方位戰情室 HTML 並推播至 GitHub Pages。
  * **已立即手動回補**：將今日 22:00 嚴選出的長榮航 (2618)、樺漢 (6414)、宏正 (6277) 之 `war_room_url` 完整寫回 Google Sheets，並重新發布威鋒電子 (6756) 之全方位戰情室 HTML 至最新版本。


---

## [v3.2.1] - 2026-10-18
### ✨ 新增功能與介面大升級 (Added & Improved)
* **全方位投資戰情室（基本面財報 ＋ 技術面 K 線）二合一整合 ([`fundamental_analyzer.py`](/fundamental_analyzer.py), [`chart_generator.py`](/chart_generator.py))**：
  * 在 [`chart_generator.py`](/chart_generator.py) 新增 `build_stock_technical_chart_html`，將「近半年日 K 線、17MA/45MA/117MA/189MA 四線均線、成交量、KD(9,3,3)、MACD 與拖曳框選高低均價計算器」無縫嵌入戰情室 HTML。
  * 戰情室頁首新增**懸浮快速導覽列 (Sticky Navbar)**，方便手機與電腦快速跳轉：`[🤖 AI 深度診斷]` ➔ `[📈 技術面 K 線與均線]` ➔ `[📊 基本面六大指標圖表]`。
* **解決「圖例擠在最底部」痛點：改為 6 大獨立互動卡片，每張圖頂部配置專屬圖例**：
  * 將原本 1500px 單一超長 Subplot 畫布重構為 6 張獨立的 Plotly 互動卡片。
  * **每張圖右上角皆有獨立 Legend 圖例**，點擊即可即時開關線條；並啟用 `hovermode="x unified"`（垂直十字對齊懸浮窗），同一月份/季度的所有指標一次對比。
  * 針對雙單位圖表（月營收 vs YoY%、單季 EPS vs TTM EPS、現金流億元 vs 獲利含金量%）配置**獨立左右雙 Y 軸**，徹底解決折線被壓扁問題。
* **貼心「💡 財報與技術專有名詞白話小抄」（琥珀金提示框）**：
  * 在每張圖表頂部直接內嵌白話教學（YoY、三率三升、ROE 資金效率、營業費用率、DIO/DSO/DPO/CCC 存貨與收現天數、單季與近四季 TTM EPS 創高意義、OCF 營業現金流、CapEx 資本支出、FCF 自由現金流、獲利含金量 OCF/NI）。
* **手機好讀與一鍵複製轉傳優化 ([`stock_ai_command.py`](/stock_ai_command.py))**：
  * `/stock_ai` 回傳格式由不可選取複製的 Discord Embed 改為純文字 Markdown（超過 2,000 字自動智慧分段），手機版長按 1 秒即可「複製文字」轉傳他人。
  * 移除易超時失效的「🔄 重新呼叫 AI 分析」互動按鈕，統一收斂為乾淨直覺的 **`[📊 全方位戰情室（含財報+K線）]`** 連結按鈕。
* **整頓清理舊指令**：
  * 正式從主機器人 [`bot_server.py`](/bot_server.py) 中卸載舊版單一功能 `/stock` 指令，所有查股需求由功能完整 10 倍的 `/stock_ai` 統一服務。

### 🔧 錯誤修正 (Fixed)
* **修正 Discord 訊息 Markdown 超連結語法 ([`alignment_ai_picker.py`](/alignment_ai_picker.py))**：
  * 移除網址外層多餘的 `<>`（`[文字](<url>)` ➔ `[文字](url)`），解決 Discord Markdown 無法辨識導致變成純文字的問題；並在 Webhook 帶入 `"flags": 4` (`SUPPRESS_EMBEDS`)，避免超連結產生巨型預覽卡片洗版。
* **修正 `fundamental_analyzer.py` 缺失 `asyncio` 與 `logger` 模組宣告**。
* **修正 `discord.py` 2.7+ `view=None` 造成的 `TypeError`**。

---

## [v3.2.0] - 2026-10-18
### ✨ 新增功能 (Added)
* **每日 22:00 強勢股財報批次分析與 AI 嚴選進場決策系統 ([`alignment_ai_picker.py`](/alignment_ai_picker.py))**：
  * 新增 CLI 子命令 `python finmind_stock_scanner.py analyze-alignment --config finmind_scanner.json`（支援 `--date`、`--force-ai`、`--dry-run`）。
  * 自動讀取當日 19:00 產出之 `{date}_alignment_signals.csv`，結合 `MA_Signal_Tracker` 的「當日新進 (`is_new`)」、「連續符合天數 (`streak`)」與「每日執行狀況」，並在超過候選上限（預設 25 檔）時依「新進/剛突破 ➔ 17MA 上揚 ➔ 17/45MA 差距最小」自動預篩。
  * 新增 `systemd` 排程設定 [`deploy/finmind-ai-pick.service`](/deploy/finmind-ai-pick.service) 與 [`deploy/finmind-ai-pick.timer`](/deploy/finmind-ai-pick.timer)（週一至週五 22:00 自動執行）。
* **法說會未來展望定向檢索與「財報領先指標交叉佐證」([`fundamental_analyzer.py`](/fundamental_analyzer.py))**：
  * 新增 `fetch_earnings_call_and_outlook(stock_id, stock_name)`：透過 Google News RSS 定向檢索近 180 天內該公司之「法說、展望、訂單、產能、資本支出、毛利率、財測」報導與摘要（純 Python 執行，0 AI 額度消耗）。
  * 升級單股診斷 Prompt (`PROMPT_TEMPLATES["full_diagnosis"]`)：要求 AI 先提煉法說展望 (Step A)，再強制對照 **表 2 合約負債、表 3 資本支出、表 1 毛利率/營益率、表 5 月營收 YoY、表 6 法人買賣超** 進行真實性驗證 (Step B)，給出 `🟢高度可信 / 🟡待驗證 / 🔴存疑` 評級。
* **雙層 Gemini 模型分工與免費額度 429 自動降級保護 ([`ai_weather.py`](/ai_weather.py))**：
  * 第一階段（單股財報＋法說驗證）維持使用高配額 `gemini-flash-lite-latest`（15 RPM / 500 RPD）。
  * 第二階段（22:00 跨股綜合評選，每晚僅 1 次）指定使用高階推理模型 `gemini-3.8-flash`（5 RPM / 20 RPD），若遇 `429 RESOURCE_EXHAUSTED` 或 `503` 自動無縫降級至 `gemini-flash-lite-latest`。
* **Google Sheets 第 10 張工作表 `AI_Daily_Picks` ([`fundamental_config.py`](/fundamental_config.py))**：
  * 自動記錄每日 22:00 AI 嚴選出的 `TOP_PICK`、`WATCHLIST` 與 `AVOID` 清單、推薦時收盤價、17MA/45MA 支撐防守價、單股體質分、總決策推薦分與法說展望評級，方便長期回測追蹤。

### 🔧 優化與修正 (Changed & Fixed)
* **結構化 `ai_summary_json`**：單股 AI 輸出新增 `===SUMMARY_JSON===` 結構化區塊，完整保留結論、評分、亮點、風險、ROE/FCF、籌碼、法說驗證與技術面觀察，解決原本 `ai_text[:1500]` 硬截斷導致後半段資訊遺失的問題。
* **批次模式 Google Sheets 記憶體快取就地更新 (`enable_batch_mode`)**：修正每次寫入即清空整張表快取的問題，避免批次同步 20+ 檔股票時觸發 Google Sheets 每分鐘 60 次讀取上限 (`429 Too Many Requests`)。
* **修正單股 AI 快取指紋 (`cache_period`)**：移除 `check_and_sync_stock` 提前寫入 `ai_cache_day` 的邏輯，改以純資料水位 (`last_fin_qtr` + `last_rev_ym` + `max_div_raw_date` + `max_chip_raw_date`) 判定快取命中，且空白摘要不再誤判為命中。
* **FinMind 限流器支援 Host 過濾 (`only_hosts`)**：22:00 批次執行時僅對 `finmindtrade.com` 計入 FinMind 滑動視窗配額，不誤擋 Google Sheets、Gemini 與 Discord 請求。

---

## [v3.1.5] - 2026-10-16
### ✨ 新增功能 (Added)
* **五線均線強勢排列升級 (`MA3 / MA17 / MA45 / MA117 / MA189`) ([`finmind_stock_scanner.py`](/finmind_stock_scanner.py))**：
  * 新增 `3MA` 條件（`MA3` 必須 `>=` 所有均線），確保短線動能維持強勢。
  * 新增 `describe_ma17_trend`：比對今日 `17MA` 與前 1 日、前 5 日變化，自動分類為 `📈 連漲上揚`、`↗️ 轉折向上`、`➡️ 走平整理`、`↘️ 漲勢收斂`、`📉 持續下彎`。
* **Google Sheets `MA_Signal_Tracker` 訊號追蹤工作表**：
  * 每日 19:00 掃描後自動與歷史紀錄比對，計算「當日新進（🆕 是 / 🔄 否）」、「連續天數 (`streak`)」與「每日執行狀況（如 🔥 轉強突破、⚠️ 訊號收斂）」，並透過 Google Sheets API 自動套用條件格式底色與欄寬美化。
* **單股基本面 AI 診斷整合「表 7：近期日線與均線排列動態」([`fundamental_analyzer.py`](/fundamental_analyzer.py))**：
  * `/stock_ai` 自動搜尋本地最新 `prices.csv`，將個股最新收盤價、五條均線與 `17MA` 走勢注入 AI 數據包。

---

## [v3.1.0] - 2026-10-14
### ✨ 新增功能 (Added)
* **`/stock_ai` 台股基本面三大財報、股利與籌碼智慧快取分析系統 ([`stock_ai_command.py`](/stock_ai_command.py), [`fundamental_cache.py`](/fundamental_cache.py), [`fundamental_analyzer.py`](/fundamental_analyzer.py))**：
  * 建立 Google Sheets 8 張核心財報與籌碼分頁（`00_Watchlist_Master` ~ `07_Chip_Summary`），支援法定截止日水位檢查與回補 1 期增量更新。
  * 實作現金流量表 Q2/Q3/Q4 累季轉單季拆解演算法、資產負債表平衡驗證與自由現金流驗算。
  * 支援單股完整體質診斷、特定財報問題追問 (`prompt`)、以及多股橫向比較（如 `/stock_ai symbol:2357,2330`，最多 4 檔）。
  * 自動生成 Plotly 6 宮格互動式財報戰情室網頁 (`{stock_id}_fund.html`) 並上傳至 GitHub Pages，於 Discord 提供三顆互動按鈕。

---

## [v2.0.0] - 早期基礎版本
* **`/stock` 技術面互動式 K 線圖 ([`chart_generator.py`](/chart_generator.py), [`github_uploader.py`](/github_uploader.py))**：整合 FinMind 日 K 與 Yahoo Finance 成交量，繪製 MA/KD/MACD 互動圖表並自動發布至 GitHub Pages。
* **每日 19:00 五大產業均線批次掃描器 ([`finmind_stock_scanner.py`](/finmind_stock_scanner.py))**：含 SQLite 滑動視窗限流器（540 次/小時）與 Discord 自動分段推播。
* **生活與系統助理 ([`ai_weather.py`](/ai_weather.py), [`bot_server.py`](/bot_server.py))**：提供 `/ai` 萬用問答、`/weather` 即時天氣、每日 08:00 早安台北天氣排程、每 6 小時伺服器心跳通知與 `/card`、`/ping`、`/say`、`/roll`、`/buttons` 工具指令。
