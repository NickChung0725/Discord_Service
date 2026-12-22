# Discord_Service 系統分析與設計規格書 (SASD)

* **專案名稱**：Discord_Service — 台股量化分析、AI 雙層診斷與台新證券智慧作戰系統
* **版本**：v7.6.0 (非對稱／高凸性獨立策略線 Stage 1 MVP：0-Token 核心幾何引擎 × 本地紙上複盤帳本 × 無未來函數回測實驗室)
* **最後更新日期**：2026-12-17
* **運行環境**：Google Cloud Platform (GCP Compute Engine) + Linux `systemd` + Python 3.11 (`uv`)

---

## 目錄 (Table of Contents)

1. [第一章：需求分析 (Requirements Analysis)](#第一章需求分析-requirements-analysis)
   * 1.1 專案背景與核心痛點
   * 1.2 功能性需求 (Functional Requirements)
   * 1.3 非功能性需求 (Non-Functional Requirements)
2. [第二章：系統解決方案與整體架構 (System Architecture & Solutions)](#第二章系統解決方案與整體架構-system-architecture--solutions)
   * 2.1 痛點與技術解決方案對照表
   * 2.2 系統高階模組架構圖
   * 2.3 雲端與本地資料儲存設計 (12+5 分頁架構)
   * 2.4 全日自動化排程與時序圖
3. [第三章：核心業務流程設計 (Core Business Workflows)](#第三章核心業務流程設計-core-business-workflows)
   * 3.1 盤後量化掃描與兩階段 Pre-filter 漏斗流程
   * 3.2 Vertex AI Batch 離線批次與雙層基本面診斷流程
   * 3.3 建倉記憶錨定與「風格 B」棘輪移動停利流程
   * 3.4 4-Agent 投委會協作與 5 種動態作戰劇本 (SASD v7.0)
4. [第四章：AI 賦能盤點與 Prompt 資訊供給規格 (AI Context Inventory)](#第四章ai-賦能盤點與-prompt-資訊供給規格-ai-context-inventory)
   * 4.1 任務一：Stage 0 細分產業分類與同業定錨
   * 4.2 任務二：4-Agent 夜間投委會：單股深潛 ➔ 跨股選拔 ➔ 獨立紅軍 ➔ CIO 動態劇本
   * 4.3 任務三：07:30 開盤作戰晨報 AI 劇本生成 (Vertex Batch)
   * 4.4 任務四：22:45 建倉記憶歸因與盤後持股健診
   * 4.5 ★ AI 資訊供給充足度評估與未來擴充建議表
5. [第五章：系統效益分析 (Benefits Analysis)](#第五章系統效益分析-benefits-analysis)
   * 5.1 API 與 AI 運算成本效益
   * 5.2 交易紀律與風險控制效益
   * 5.3 投研時間與系統維運效益
6. [第六章：架構決策與版本演進紀錄 (ADR & Release History)](#第六章架構決策與版本演進紀錄-adr--release-history)

---

## 第一章：需求分析 (Requirements Analysis)

### 1.1 專案背景與核心痛點

個人投資者在台股波段操作與資產管理中，普遍面臨以下五大結構性痛點：

1. **資訊高度碎片化與時間成本過高**：每日盤後需跨越技術線圖、三大法人籌碼、月營收、季財報（損益表、資產負債表、現金流量表）以及隔夜美股總經數據進行交叉比對，人工檢視超過 1,800 檔上市櫃股票耗時且易有盲點。
2. **公司法說指引與實際財報落差（吹噓陷阱）**：許多題材股對外釋出樂觀指引，但實際財報卻出現「自由現金流為負」、「應收帳款與存貨週轉天數暴增」或「毛利率未如期提升」等警訊，單靠技術面極易買在主力出貨高點。
3. **進場後的主觀情緒干擾與「交易失憶症」**：買進時設定好停損與停利計畫，但盤中受價格波動影響而出現「賺一點就跑」或「跌破支撐卻凹單成長期股東」，忘記當初買進的核心假說（Thesis）。
4. **長短天期趨勢保護不足**：僅看短中期均線（如 17MA、45MA、117MA）容易在大型景氣循環轉折或長線走空時誤判支撐，缺乏長天期年線級別（189MA）的多空分水嶺保護。
5. **AI 即時推論成本高昂與連線逾時風險**：盤後對數十檔候選標的同時發起 LLM 即時請求（Online API），容易觸發 Rate Limit（429 錯誤）、等待時間過長，且 Token 費用居高不下。

---

### 1.2 功能性需求 (Functional Requirements)

| 需求編號 | 模組領域 | 需求描述 |
| :--- | :--- | :--- |
| **FR-01** | **大盤環境判讀** | 每日自動計算加權指數（TAIEX）與櫃買（OTC）之 17MA、45MA、117MA、189MA、上市／上櫃市場寬度（排除 ETF）、上市／上櫃拆分融資與有符號外資期貨淨未平倉，判定大盤紅綠燈並產出統一 10 日結構卡。 |
| **FR-02** | **量化雙策略選股** | 支援「均線多頭順勢排列（Alignment）」與「型態 A 跌深支撐反彈（Rebound）」兩種量化策略，並針對產業特性與流動性進行前置過濾（Pre-filter）。 |
| **FR-03** | **雙層 AI 財報診斷** | 結合產業分類規則（Sub-sector Taxonomy）與 Google Sheets 12 分頁財報快取，對候選股執行「真實性檢驗（Reality Check）」，並支援單筆即時與 Vertex AI Batch 離線批次雙模式。 |
| **FR-04** | **互動式圖表戰情室** | 自動產出包含 K 線、四條核心均線（17/45/117/189MA）、成交量、法人買賣超與財報儀表板的 Plotly 互動網頁，並自動發布至 GitHub Pages。 |
| **FR-05** | **台新證券帳務與交割連動** | 串接台新證券 Nova API，同步庫存成本、歷史已實現損益、計算 $T+2$ 交割款需求，並提供 0050 智慧不定期定額評估。 |
| **FR-06** | **建倉記憶與紀律風控** | 自動記錄每筆買進部位的「初始目標價（TP1/TP2）、初始停損價（SL）與進場理由」，每日 07:30 結合隔夜美股透過 Vertex AI Batch 生成開盤作戰晨報，並於 22:45 執行盤後歸因健診。 |

---

### 1.3 非功能性需求 (Non-Functional Requirements)

* **NFR-01 成本最佳化**：盤後批次選股必須支援 GCP Vertex AI Batch API（享標準定價 50% 折扣），並透過本地與雲端多級快取減少重複呼叫。
* **NFR-02 容錯與高可用性**：當外部 API（FinMind、Google Sheets、Vertex AI、台新 API）發生瞬斷時，需具備指數退避重試（Exponential Backoff）與降級（Fallback）機制。
* **NFR-03 結構化輸出保證**：所有 AI 診斷結果必須通過嚴格的 JSON Schema 驗證與正規表達式修復，確保後續數值計算與表單寫入不中斷。
* **NFR-04 可觀測性與稽核**：所有 AI 請求與回應（含 Prompt 長度、Token 消耗含 `thought_tokens`／`total_tokens`、模型名稱、耗時）必須完整寫入本地 `finmind_reports/logs/YYYY-MM-DD_ai_calls.log` 並以 14 欄位 Schema（啟用 `ALLOW_FIELD_ADDITION` 自動擴欄）歸檔至 BigQuery `discord_service.ai_prompt_logs`。

---

## 第二章：系統解決方案與整體架構 (System Architecture & Solutions)

### 2.1 痛點與技術解決方案對照表

| 核心痛點 | 系統設計解決方案 | 對應核心模組 |
| :--- | :--- | :--- |
| **資料抓取緩慢與配額限制** | 建立 **Google Sheets 12 分頁智慧快取架構**，區分季報、月營收與日籌碼之 TTL（存活時間），搭配本地 JSON 快取。 | `quant/fundamental_cache.py` |
| **產業標準不一（拿電子股標準審金融/營建）** | 建立 **Taxonomy 2.0 產業專屬評估引擎**（TPEx 官方產業鏈＋MoneyDJ 產品營收＋標準產業碼 `canonical_sector_key`）並統一金融股免除製造業 FCF 與 `20x PE` 硬性門檻。 | `quant/taxonomy_service.py`<br>`quant/fundamental_config.py`<br>`quant/fundamental_analyzer.py` |
| **無效標的浪費 AI Token** | 設計 **兩階段量化守門員（Stage Guards）**，先剔除日均量不足、淨值比異常或財務硬傷標的，僅放行高勝率候選股進入 AI 診斷。 | `finmind_stock_scanner.py`<br>`quant/alignment_ai_picker.py` |
| **批次選股 API 逾時與高成本** | 將診斷流程拆解為 `prepare_diagnosis_context()` 與 `finalize_diagnosis_from_ai()`，導入 **Vertex AI Batch API + BigQuery（input_/predictions_ 暫存表）** 離線非同步推論。 | `services/ai_service.py`<br>`quant/fundamental_analyzer.py` |
| **散戶凹單與停利過早** | 設計 **05_Position_Thesis_Memory 建倉記憶庫**，強制錨定初始 TP/SL，並實作 **風格 B（觸及 TP1 賣一半 + 單向棘輪移動停利）**。 | `taishin_portfolio_service.py`<br>`taishin/taishin_config.py` |
| **缺乏長線保護與國際視野** | 全面納入 **189MA（長線多空線）** 監控，並於盤前自動抓取費半、TSM ADR、NVDA、VIX、匯率計算 **Macro Regime**。 | `taishin/macro_context.py`<br>`finmind_stock_scanner.py` |

---

### 2.2 系統高階模組架構圖

```mermaid
graph TB
    subgraph External_Data["外部資料源與雲端服務"]
        FM["TWSE/TPEx OpenAPI ＋ FinMind API<br/>(全市場日K/籌碼/財報/TDCC)"]
        YF["Yahoo Finance ＋ 鉅亨網/MOPS<br/>(隔夜美股/ADR/VIX/匯率/FactSet新聞)"]
        TS["台新證券 Nova API<br/>(即時庫存/委託/交割帳務)"]
    end

    subgraph Core_Engine["Discord_Service 核心引擎 (GCP Compute Engine)"]
        BOT["bot_server.py / services/bot.py<br/>(Discord 互動指令與常駐排程)"]
        SCAN["finmind_stock_scanner.py<br/>(大盤紅綠燈 + 17/45/117/189MA 掃描)"]
        LAKE["quant/market_lake.py + early_radar.py<br/>(SQLite 資料湖 + 潛伏雷達)"]
        ASYM["quant/asymmetry_{engine,ledger,backtest}.py<br/>(非對稱獨立策略線：5態棘輪 + 紙上帳本 + 回測)"]
        PICK["quant/alignment_ai_picker.py + ai_committee_schemas.py<br/>(4-Agent 投委會 + 組合層紅15%/黃30%/綠50% 確定性風控)"]
        AUDIT["quant/signal_audit_service.py<br/>(彈性 1~3 階結算 + 0-Token 反事實 + 30日校準)"]
        FA["quant/fundamental_analyzer.py<br/>(脈絡組裝 + 金融股規則 + 雙層財報真實性與後置校驗)"]
        NEWS["services/news_intel_service.py<br/>(晨間美股總經新聞 + 14天法說摘要快取)"]
        TAX["quant/taxonomy_service.py<br/>(Taxonomy 2.0: TPEx產業鏈/營收佔比/標準產業碼)"]
        PORT["taishin_portfolio_service.py<br/>(07:30 開盤晨報/0050定投/22:45 記憶歸因)"]
        MACRO["taishin/macro_context.py<br/>(國際總經 RISK_ON/OFF 判讀)"]
        PUB["services/portal_publisher.py + my_stock_publisher.py<br/>(公開戰情總部 + MY_STOCK 模式 B 端到端加密)"]
        CHART["quant/chart_generator.py<br/>(Plotly K線與財報儀表板生成)"]
    end

    subgraph AI_Layer["Google AI 與雲端批次層"]
        GEMINI["Gemini / Vertex Online API<br/>(Stage 0 產業分類 / /stock_ai / 新聞事實整理)"]
        BQ["BigQuery staging ＋ ai_prompt_logs<br/>(vertex_batch_staging 5天到期 ＋ 14欄含thought_tokens)"]
        VERTEX["Vertex AI Batch API<br/>(離線批次大規模推論，享 50% 折扣)"]
    end

    subgraph Storage_Output["持久化快取與終端輸出"]
        GS_FUND["Google Sheets (12分頁)<br/>基本面與AI診斷智慧快取"]
        GS_PORT["Google Sheets (5分頁)<br/>台新部位與建倉記憶庫"]
        GHP["GitHub Pages<br/>(公開戰情總部 + /private/ 加密中心)"]
        DC["Discord 專屬頻道群<br/>(選股/晨報/風控推播)"]
    end

    FM --> SCAN
    FM --> LAKE
    FM --> FA
    YF --> MACRO
    YF --> NEWS
    TS --> PORT

    SCAN --> PICK
    LAKE --> SCAN
    TAX --> FA
    NEWS --> FA
    NEWS --> PICK
    NEWS --> PORT
    PICK --> FA
    PICK --> AUDIT
    PICK --> PUB
    PORT --> PUB
    MACRO --> PORT

    FA <--> GS_FUND
    PORT <--> GS_PORT

    FA --> GEMINI
    NEWS --> GEMINI
    PORT --> GEMINI
    PICK --> BQ
    FA --> BQ
    PORT --> BQ
    BQ <--> VERTEX
    VERTEX --> PICK
    VERTEX --> PORT

    CHART --> PUB
    PUB --> GHP
    PICK --> DC
    PORT --> DC
    BOT --> DC
```

---

### 2.3 雲端與本地資料儲存設計 (12+5 分頁架構)

系統採用雙 Google Spreadsheets 作為輕量級雲端關聯式資料庫與視覺化後台，結構如下：

#### A. 基本面智慧快取表 (`Fundamental_Cache`，共 12 張核心分頁 + 1 張事後審計輔助分頁)
定義於 `quant/fundamental_config.py` 之 `SHEET_SCHEMAS`：
1. `00_Watchlist_Master`：主控索引與 AI 快取表（記錄股名、產業、各表最新資料水位 `last_rev_ym` / `last_fin_qtr` / `max_div_raw_date` / `max_chip_raw_date`、探測冷卻時間 `last_probe_at`、Stage 1 結構化診斷快取 `ai_summary_json`、`ai_model_version` 與 `war_room_url`）。
2. `01_Monthly_Revenue`：月營收動能表（單月營收、`mom_pct`、`yoy_pct`）。
3. `02_Income_Statement`：季度綜合損益表（單季營收、營業成本、毛利、營業費用、營業利益、業外收支、稅前/稅後淨利、母公司淨利、EPS）。
4. `03_Balance_Sheet`：季度資產負債表（現金、金融資產、應收帳款、存貨、PPE、短長期借款、合約負債、應付帳款、實收股本 `capital_stock`、保留盈餘、母公司權益與總權益）。
5. `04_Cash_Flow`：單季現金流量表（自動將 FinMind Q2/Q3/Q4 累季值拆解為單季真實流量，含折舊攤銷、AR/存貨/AP 營運資金變動、營業現金流 OCF、資本支出 CapEx、自由現金流 FCF）。
6. `05_AI_Metrics_Wide`：AI 衍生財務比率寬表（後端 Pandas 精確算妥之毛利率、費用率、營益率、業外佔比、母公司淨利率、單季與 TTM EPS、年化 ROE、DIO/DSO/DPO/CCC 週轉天數、合約負債、OCF/CapEx/FCF、OCF/NI 含金量、EBITDA、有息負債、淨負債比、流動/速動比、利息保障倍數與單季營收 YoY）。
7. `06_Dividend_Policy`：歷年股利政策表（西元股利年度、現金股利、股票股利、總股利、現金股利總額、年度 EPS、配息率 `payout_ratio_pct`、除息日與發放日）。
8. `07_Chip_Summary`：三大法人籌碼、個股信用交易與 TDCC 集保大戶快取表（外資持股比例與 20 日變化、外資/投信/自營商及三大法人近 5 日與 20 日買賣超張數、`margin_balance_lots`、`margin_utilization_pct`、`margin_chg_5d_lots`、`margin_chg_20d_lots`、`short_margin_ratio_pct`、`est_margin_maint_pct` 估算融資維持率、`chip_quadrant_tag` 資法人對作四象限標籤；v5.9.4 新增 TDCC 官方免費 Open Data 集保欄位：`tdcc_date`、`tdcc_400_lots_pct`、`tdcc_1000_lots_pct`、`tdcc_1000_lots_diff_pct`、`tdcc_total_shareholders`）。
9. `08_Stock_Taxonomy`：細分次產業分類知識庫與同業標籤快取（`official_industry`、`sector_group`、`sub_industry`、`valuation_regime`、`component_nature`、`supply_chain_role`、`core_products`、`theme_tags`、`peers`，同步本地快取 `finmind_reports/.state/stock_taxonomy.json`）。
10. `MA_Signal_Tracker`：19:00 均線與量能強勢股追蹤表（記錄每日符合五線排列之個股、新進/連榜天數、17MA 走勢、量能狀態與五條均線數值）。
11. `AI_Daily_Picks`：21:15 夜間順勢 AI 嚴選進場歷史追蹤表（記錄每日 `TOP_PICK` / `WATCHLIST` / `AVOID`、推薦當下收盤與均線、財報分、總決策分、法說展望評級、進退場點位與 9 個確定性紅藍軍審計欄位）。
12. `Rebound_Watchlist`：19:00 初選同步／21:15 接棒 AI 型態 A 長均線回踩反彈清單（記錄 60 日高點跌幅、回踩支撐均線、17MA 反彈目標潛在空間與 AI 診斷結果）。
* **事後審計輔助分頁 (`Signal_Audit_Log`)**：由 `quant/signal_audit_service.py` 獨立維護本地 SQLite `data/signal_audit.db`，並於 19:00 / 21:15 夜間 AI / `audit-signals` 執行時將無未來函數事後追蹤紀錄同步至同一試算表之 `Signal_Audit_Log` 分頁（v7.0 新增 `CATEGORY_CIO_VETO` 紀錄、`execution_playbook`、`entry_tranches_json`、`red_team_severity`、`timing_regime`、彈性 1~3 階進場結算、0-Token 反事實對照 `cf_direct_return_10d_pct` / `cf_3tier_return_10d_pct` 與近 30 日勝率校準備忘錄）。

#### B. 台新個人投資作戰中心 (`Taishin_Portfolio`，共 5 分頁)
定義於 `taishin/taishin_config.py` 之 `TAISHIN_SHEET_SCHEMAS`：
1. `01_Account_Statement`：全歷史買賣交易對帳單與成交總表。
2. `02_Portfolio_Holdings`：即時庫存明細，包含成本均價、市價、損益率，以及技術面五均線 **`ma3`、`ma17`、`ma45`、`ma117`、`ma189`** 與開盤 AI 建議。
3. `03_Settlement_And_PnL`：歷史交割與已實現損益紀錄。
4. `04_DCA_0050_Tracker`：0050 每週不定期定額智慧尋底追蹤表。
5. `05_Position_Thesis_Memory`：**AI 建倉記憶核心表（v7.0.2 擴充）**，鎖定 `initial_tp1`、`initial_tp2`、`initial_sl`、`trailing_stop`、`entry_thesis`、`invalidation_rule`、9 個確定性審計與風控欄位、**6 個連續劇記憶欄位**（`Allocation_Weight_Pct`、`Tier1~3_Entry_Plan`、`wave_buy_log`、`recent_battle_log`），以及 **3 個 v7.0 動態劇本交棒欄位**（`Execution_Playbook`、`Entry_Tranches_Json`、`Committee_Debate_Summary`）。

#### C. 本地資料湖與 BigQuery 稽核表 (`Market Lake & BigQuery`)
* `data/market_lake.sqlite3`：全市場公用 SQLite WAL 資料湖（13 張公用表，含全市場日線、三大法人、資券、TDCC、月營收與除權息／減資前複權），支援 19:00 0-FinMind 額度秒級掃描與 `backtest-lab` 歷史回測。
* `data/private_trades_local.sqlite3`：私人對帳單與庫存實體隔離鏡像（`lake-sync-sheets --include-private`，不寫入公用資料湖且已將 `data/` 列入 `.gitignore`）。
* `data/asymmetry_ledger.sqlite3`：[v7.6.0] 非對稱獨立策略線本地紙上複盤帳本（`asymmetry_watchlist` + `asymmetry_paper_positions` 兩張表，支援冪等補填與除權息 `EX_DIV_ADJUST` 換算；純供個人查閱達標狀況，與 `signal_audit.db` 及 AI 管線 100% 實體隔離）。
* BigQuery `discord_service.ai_prompt_logs`：全系統 14 欄位（含 `thought_tokens`、`total_tokens`，啟用 `SchemaUpdateOption.ALLOW_FIELD_ADDITION` 自動擴欄）AI 呼叫永久稽核表；Batch 交換暫存置於 `vertex_batch_staging.input_*` / `predictions_*`（5 天自動到期）。

---

### 2.4 全日自動化排程與時序圖 (Single Source of Truth)

> 📌 **開發鐵則**：以下排程時間僅由作業系統層級之 `systemd` timers 控制，**嚴禁在 Python 業務邏輯、函式預設參數、Prompt 模板或 Discord 訊息標題中寫死時間字串**。所有報表標題與程式碼邏輯一律改為「功能導向描述」。

| 排程時間 (CST) | Systemd Timer / Service | 執行入口與核心職責 | 標準化 Discord 報表標題（無時間前綴） |
| :--- | :--- | :--- | :--- |
| **07:30** | `taishin-morning-brief.timer` | 盤前隔夜美股與波段持股開盤作戰指令 (`taishin_portfolio_service.py morning-brief`，Vertex AI Batch) | `☀️ 【台新證券 盤前開盤作戰晨報】` |
| **13:15** | `taishin-dca-0050.timer` | 0050 每週智慧尋底定投評估 (`taishin_portfolio_service.py eval-dca-0050`) | `📈 【0050 每週智慧尋底定投評估】` |
| **19:00** | `finmind-scan.timer` | 全市場日K、均線、型態 A 反彈量化初選、大盤紅綠燈與融資水位掃描 (`finmind_stock_scanner.py scan-all`) | `📊 【台股盤後量化掃描快報】` / `🪃 【型態 A：長均線反彈快報】` |
| **21:15** | `finmind-ai-pick.timer` | 夜間雙軌 AI 投委會循序整合 (`finmind_stock_scanner.py analyze-all`)：待 ~21:00 融資更新後先執行順勢 `trend` 模式，完成後自動接跑型態 A 反彈 `rebound` 模式（沿用 19:00 `rebound_signals.csv`；兩者錯誤隔離，並保留獨立 `analyze-alignment` / `analyze-rebound` / `finmind-rebound-ai.service`） | `🎯 【AI 嚴選進場決策報告】` / `🎯 【型態 A 反彈 AI 嚴選決策報告】` |
| **週六 10:00（選用）** | `market-lake-weekly.timer` | 本地全市場資料湖 TDCC/月營收/Sheets 唯讀鏡像維護 (`finmind_stock_scanner.py lake-sync-daily`) | 無（背景資料湖維護） |
| **22:45** | `taishin-memory-sync.timer` | 0-Token 盤後對帳單同步與建倉記憶歸因／盤後事實寫入 (`taishin_portfolio_service.py sync-memory`) | `🌙 【台新 盤後持股記憶歸因快訊】` |

```mermaid
sequenceDiagram
    autonumber
    participant Timer as systemd / Bot Scheduler
    participant Core as 量化與帳務核心模組
    participant Data as TWSE/FinMind / Yahoo / 台新 API
    participant Cache as Google Sheets (12+5分頁) & SQLite
    participant AI as Gemini / Vertex AI Batch
    participant DC as GitHub Pages & Discord 頻道

    Note over Timer,DC: 【盤前階段】07:30 (Vertex Batch)
    Timer->>Core: 07:30 觸發開盤作戰晨報 (taishin-morning-brief)
    Core->>Data: 抓取隔夜美股 (^SOX, TSM, NVDA, VIX 等 10 指標)、新聞情報與台新庫存/交割款
    Core->>Cache: 讀取 02_Holdings (含189MA)、05_Thesis_Memory 與昨夜選股單（含 07:30 隔夜休克閘門）
    Core->>AI: Stage 1 寫入 BigQuery 提交 Vertex AI Batch (AI_MODEL_HIGH)；Stage 2 免費 Google AI 優先（Vertex Batch 備援）
    AI-->>Core: 回傳今日開盤作戰戰略書與風格 B 停利/停損指令（Batch 逾時自動降級 Online）
    Core->>DC: 發布 MY_STOCK 模式 B 加密頁並推播【開盤作戰晨報】與 T+2 交割提醒

    Note over Timer,DC: 【盤中階段】13:15
    Timer->>Core: 13:15 觸發 0050 智慧定投評估 (taishin-dca-0050)
    Core->>Data: 取得 0050 即時報價、均線乖離與大盤紅綠燈
    Core->>DC: 推播定投加碼倍數建議或執行狀態（啟用 MY_STOCK 時同步更新）

    Note over Timer,DC: 【盤後量化與 4-Agent 投委會階段】19:00 - 22:30
    Timer->>Core: 19:00 觸發全市場掃描 (finmind-scan)
    Core->>Data: 優先以官方 OpenAPI 同步 data/market_lake.sqlite3，計算 MA17/45/117/189、型態 A 反彈清單、潛伏雷達與大盤紅綠燈
    Core->>DC: 發布戰情總部（雙策略初選）並推播多頭與反彈掃描快報
    Timer->>Core: 21:15 觸發夜間雙軌 AI 整合 (analyze-all：順勢完畢自動接跑反彈，沿用 19:00 反彈清單)
    Core->>Cache: 量化預篩與 Stage 0 補齊後，讀取/回補 12 分頁基本面快取
    Core->>AI: Agent 1 單股深潛 ➔ Agent 2 跨股選拔 ➔ Agent 3 獨立紅軍 (Batch A2) ➔ Agent 4 CIO (5 動態劇本)
    AI-->>Core: 通過結構化 Pydantic Schema 與客觀風控護欄（-12%/-8% SL 上限、R/R 與風險權重上限）
    Core->>Cache: 回寫 00_Watchlist_Master、AI_Daily_Picks / Rebound_Watchlist 與 Signal_Audit_Log (含反事實)
    Core->>DC: 先發布戰情總部（含辯證紀要）與 MY_STOCK 加密機會池，再推播精簡 Discord 選股報告

    Note over Timer,DC: 【盤後帳務同步與歸因階段】22:45 (0-Token 確定性運算)
    Timer->>Core: 22:45 觸發建倉記憶同步與歸因 (taishin-memory-sync)
    Core->>Data: 同步近 7 日對帳單/成交明細與當日收盤價量籌碼
    Core->>Cache: 純 Python 合併批次帳本 (wave_buy_log)、鎖定新倉初始 TP/SL、更新盤後事實日記並保鮮持股財報快取
    Core->>DC: 僅於新綁定、TP1 減碼或平倉結案時推播精簡歸因快訊
```

---

## 第三章：核心業務流程設計 (Core Business Workflows)

### 3.1 盤後量化掃描與兩階段 Pre-filter 漏斗流程

為了避免將全市場 1,800 檔股票直接送入 AI 造成巨額費用與雜訊，系統設計了嚴格的漏斗篩選機制：

```mermaid
flowchart TD
    A["全市場上市櫃股票 (~1,800 檔)"] --> B["第一層：技術面型態初篩 (19:00)"]
    B -->|順勢策略| B1["收盤價 > MA17 > MA45 > MA117<br/>且均線斜率向上、具成交量支撐"]
    B -->|反彈策略| B2["長線多頭 (MA45 > MA117 > MA189)<br/>短線回測關鍵均線支撐不破且量縮止穩"]
    B1 --> C["第二層：Stage 1 量化流動性與籌碼守門員"]
    B2 --> C
    C --> C1{"日均量與市值達標？<br/>法人未出現毀滅性連賣？"}
    C1 -->|否| X1["剔除 (不消耗財報 API 與 AI Token)"]
    C1 -->|是| D["第三層：Stage 2 基本面硬傷守門員 (Stage Guards)"]
    D --> D1{"讀取 12 分頁財報快取<br/>檢視是否存在致命財務地雷？"}
    D1 -->|觸發硬傷| X2["剔除並記錄原因 (如連續虧損/現金流枯竭)"]
    D1 -->|通過| E["進入最終候選池 (Top N 檔)"]
    E --> F["送入 Vertex AI Batch 執行深度診斷"]
```

---

### 3.2 Vertex AI Batch 離線批次與雙層基本面診斷流程 (v5.3.0 核心)

在 `quant/fundamental_analyzer.py` 與 `services/ai_service.py` 中，單筆即時模式（Discord `/stock_ai` 指令）與排程批次模式（21:30 / 22:00）共用相同的商業邏輯，透過「前後端解耦」實現：

1. **脈絡準備階段 (`prepare_diagnosis_context`)**：
   * 確認個股次產業分類（`08_Stock_Taxonomy`），載入估值屬性（`valuation_regime`）與產業專屬的觀察指標（例如：金融業不看毛利率與自由現金流；營建業重看合約負債與完工入帳週期）。
   * 透過共用新聞情報服務（`services/news_intel_service.py`）抓取鉅亨網多區 JSON API＋Yahoo/MOPS 完整報導與事件日曆＋FactSet 目標價共識，經免費輕量 AI 清洗為含 `[日期｜來源]` 溯源之 `StockIntelCard`（並綁定新聞發布日量價反應標籤）。
   * 組裝完整的基本面（表 1~5）、股利與法人融資籌碼（表 6）、五線均線與量價（表 7），生成標準化的 Stage 1 單股診斷 Prompt（`STAGE1_DIAGNOSIS`）與唯一識別碼 `custom_id`（格式如 `diag_{date}_{stock_id}`）。
2. **批次提交與輪詢階段 (`run_vertex_batch_requests`)**：
   * **端點分流設計**：AI 模型推論端點（Vertex AI API / Batch）一律固定使用 `VERTEX_LOCATION="global"`（避免 `AI_MODEL_HIGH` 如 `gemini-4-neon`、`AI_MODEL_MID` 如 `gemini-4-hydrogen` 等新世代模型在區域端點發生 `404 NOT_FOUND`）；BigQuery 暫存與永久表則存放在 `BQ_LOCATION="us-central1"`。
   * 將所有候選股的請求寫入專屬 BigQuery 輸入表（`bq://{project}.vertex_batch_staging.input_{seq}`，5 天自動到期）。
   * 呼叫 Vertex AI Batch Prediction Job 提交任務，系統以非同步輪詢（Polling）監控任務狀態，完成後讀取 BigQuery `predictions_{seq}` 輸出表，並以免費 Batch Load 歸檔至 `discord_service.ai_prompt_logs`。
3. **結果回填與快取階段 (`finalize_diagnosis_from_ai`)**：
   * 依據 `custom_id` 將 AI 回傳的 `===SUMMARY_JSON===` 解析並經過 `sanitize_stage1_json()` 防呆校驗（例如：無實質內文時強制將 `guidance.verdict` 標記為 `"無資料"`）。
   * 寫入 `00_Watchlist_Master`（`ai_summary_json`）與本地 `finmind_reports/logs/YYYY-MM-DD_ai_calls.log`。

---

### 3.3 建倉記憶錨定與「風格 B」棘輪移動停利流程

系統透過 `05_Position_Thesis_Memory` 解決散戶「忘記初衷」與「抱上抱下」的問題：

* **初始建倉錨定**：當 `taishin-memory-sync` 偵測到新買進庫存時，會自動調閱最近一次 AI 選股報告或即時觸發診斷，將買進當下的：
  * 初始第一目標價 $TP_1$
  * 初始第二目標價 $TP_2$
  * 初始防守停損價 $SL_{init}$
  * 進場核心理由（`entry_thesis`）
  寫入記憶庫並鎖定（不可隨每日股價波動而任意下修停損）。
* **風格 B（分批鎖利 + 單向棘輪防守）運算邏輯**：
  * **階段一（未達 $TP_1$）**：防守線為 $\max(SL_{init}, \text{關鍵防守均線})$。若收盤跌破 $SL_{init}$，觸發無條件停損警報。
  * **階段二（觸及或突破 $TP_1$）**：
    1. 系統將 `tp1_hit_flag` 設為 `True`，於 07:30 晨報強制提示：**「執行風格 B：建議先調節 50% 部位（可掛盤中零股）鎖定獲利，並將剩餘部位停損線拉升至保本價以上」**。
    2. 剩餘 50% 部位啟動 **單向棘輪移動停利（Ratchet Trailing Stop）**，新防守價計算公式為：
       $$SL_{new} = \max\left(SL_{prev}, \text{Cost}_{avg}, MA_{17}, MA_{45}\right)$$
       防守價**只升不降**（$SL_t \ge SL_{t-1}$），確保波段獲利不會回吐變成虧損，並一路追蹤至 $TP_2$ 或跌破移動停利線為止。

### 3.4 4-Agent 投委會協作與 5 種動態作戰劇本 (SASD v7.0 / v7.0.1)

為徹底解決過往「把選股與擇時混為一談」與「不論多強勢或急殺都僵化輸出制式三階低接（造成強勢股踏空、連跌股被當天 `-10%` 跌停板框住）」的痛點，SASD v7.0 重構為 **四棒多 Agent 投資委員會（[`quant/ai_committee_schemas.py`](/quant/ai_committee_schemas.py)、[`quant/alignment_ai_picker.py`](/quant/alignment_ai_picker.py)）**：

```
[Agent 1: STAGE1_DIAGNOSIS / STAGE1_GROUNDING] (AI_MODEL_MID, Batch + 週快取)
   └─ 單股近 8 季四大報表、12 個月營收與共用新聞事實卡深潛；交棒可選 `handoff_for_committee`（催化時程、估值帶、疑點）
   ↓
[Agent 2: QUALITY_SELECT] (AI_MODEL_HIGH, Batch + 原生 Structured Output `QualitySelectionResponse`)
   ├─ 識別碼：順勢 `AI_PICK_QUALITY_SELECT` ／ 反彈 `REBOUND_QUALITY_SELECT`
   ├─ 先輸出 `cross_stock_pk_reasoning`，再逐檔評估護城河、未來催化與法人籌碼，並交棒 `assumptions_for_red_team`
   └─ 選股與擇時解耦：知悉大盤摘要但不因短線乖離誤殺好公司；單股候選且 Stage 1 `score >= 70` 支援快速通道 (`AI_SINGLE_CANDIDATE_FASTPATH=true`)
   ↓
[Python 戰略武器庫 + 隱私去識別化組裝] (僅針對入選績優股)
   ├─ `build_strategic_tech_and_chip_package()`：近 20 日價量/5線均線/KD/RSI/MACD/三大法人/融資對齊表 + 3 大大量支撐定位器 + RS/Beta + TDCC 大戶
   ├─ `build_market_daily_trend_block()` ＋ `get_market_breadth_snapshot()` ＋ `fetch_foreign_tx_futures_net_oi()`：統一 10 日台股雙指數結構卡、上市／上櫃市場寬度、拆分融資與有符號期貨未平倉
   ├─ `anonymize_exposure_for_prompt()`：源頭去識別化，只傳匿名現金水位、產業佔比與風險燈號，嚴禁送出個人持股代號與損益
   └─ `build_recent_audit_calibration_memo()`：僅供個人事後複盤查閱，預設不注入 AI Prompt（僅於 `AI_INJECT_AUDIT_CALIBRATION_MEMO=true` 或 `ai_inject_audit_calibration_memo: true` 時才選用注入）
   ↓
[Agent 3: RED_TEAM (方案 A2)] (AI_MODEL_MID, Vertex Batch 50% off, 30分鐘逾時降級 Online)
   ├─ 識別碼：順勢 `AI_PICK_RED_TEAM` ／ 反彈 `REBOUND_RED_TEAM`（由 `AI_RED_TEAM_MODE=batch|online|off` 控制）
   ├─ 獨立上下文專職 Devil's Advocate，檢驗 `assumptions_for_red_team` 與高檔爆量出貨/假外資/支撐空洞破綻
   └─ 裁定個股疑慮等級 (`LOW` / `MEDIUM` / `HIGH` / `CRITICAL`) 與「踏空風險 vs 接刀風險」微結構節奏診斷
   ↓
[Agent 4 CIO: STRATEGIC_LAYOUT] (AI_MODEL_HIGH, Batch + 原生 Structured Output `CIOExecutionResponse`)
   ├─ 識別碼：順勢 `AI_PICK_STRATEGIC_LAYOUT` (`strategic_layout_trend`) ／ 反彈 `REBOUND_STRATEGIC_LAYOUT` (`strategic_layout_rebound`，17MA 為 TP1 反壓)
   ├─ 匯流前三棒情報，自主擇優於 5 種非 if-else 作戰劇本，並為每批買進輸出單一精確浮點限價 `limit_price_twd`（對齊合法 Tick，可一鍵下單零股）：
   │   • `DIRECT_MARKET_ENTRY`（現價/小幅掛買直入，紅燈環境禁用）
   │   • `SINGLE_SNIPER_PULLBACK`（單一核心伏擊點全倉狙擊）
   │   • `TWO_TIER_CORE`（雙批分層進場，自訂權重）
   │   • `THREE_TIER_LADDER`（三階金字塔深跌低接）
   │   • `VETO_DEMOTE`（實質否決踢出 `top_picks` 移入 `watchlist`/`avoid`，記為 `CIO_VETO`）
   └─ 規劃層 vs 執行層分離 + 客觀風控防線：波段低接價不受當日 `-10%` 跌停限制（允許連跌多日深支撐）；19:00 停損上限 `-12%`、22:00 `-8%`、最低 R/R 底線與風險反推權重上限 (`3.0% / SL距離%`)
```

* **下游全面連動**：
  1. **Sheets 與 `Signal_Audit_Log`**：`AI_Daily_Picks`／`Rebound_Watchlist` 寫入 `Allocation_Weight_Pct`、`Tier1~3_Entry_Plan` 與審計欄位；`signal_audit_service.py` 支援彈性 1~3 階加權結算與 0-Token 反事實回測（`cf_direct_return_10d_pct` / `cf_3tier_return_10d_pct`）。
  2. **公開戰情總部 (`web/index.html`) ＋ 私人 `MY_STOCK` (`my_stock_publisher.py`)**：公開頁呈現動態劇本標籤、批次權重表與「🗣️ 投委會多 Agent 辯證紀要」（疊加 `sanitize_public_text()` 隱私防線），並於每張嚴選卡提供「📋 複製盤中複核包」（前端 `buildIntradayReviewPack()` 以 `details.sl_basis`／`tp1_basis`／`overnight_contract` 等夜間錨點組成固定中立範本，只准維持／減碼／取消未成交掛單／依停損出場，供使用者貼到外部對話 AI 搭配盤中截圖複核；盤前終審結論不進公開 JSON）；私人加密 `opportunity_pool` 匯出每批 `limit_price_twd` 與 `classify_orderability_today()`（區分今日可掛單 `READY_TO_ORDER` 與深支撐暫緩 `DEFERRED_BELOW_LIMIT_DOWN`）。
  3. **隔日 07:30 開盤檢核 (`evaluate_preopen_direct_entry_gate`)**：開盤前若隔夜費半 `<= -2.5%`、TSM ADR `<= -3.0%` 或 `VIX >= 25`，自動將 `DIRECT_MARKET_ENTRY` 降級提醒改掛低接，並對持股提醒 TP1 賣半鎖利與保本停損。

---

## 第四章：AI 賦能盤點與 Prompt 資訊供給規格 (AI Context Inventory)

本章節完整盤點系統在核心 AI 任務中**實際餵給模型的每一項數據欄位**，與程式碼實作 100% 對齊。

---

### 4.1 任務一：Stage 0 細分產業分類與同業定錨 (`TAXONOMY`)

* **觸發時機**：個股首次進入候選池或 `/stock_ai` 查詢，且 `08_Stock_Taxonomy`（TTL 90 天）尚未快取時。
* **使用模型與資料源**：`AI_MODEL_BASE`（`gemini-flash-lite-latest`）+ **TPEx 官方產業鏈 (`ic.tpex.org.tw`)** + **MoneyDJ 產品營收比重 (`justdata.moneydj.com`)** + Yahoo 股市公司業務簡介（`_extract_yahoo_business_summary()`）。
* **餵給 AI 的資訊 (Inputs)**：
  * 股票代號 (`stock_id`)、股票名稱 (`stock_name`)、證交所/FinMind 官方大類 (`official_industry`)、TPEx 上中下游分類、產品營收比重與 Yahoo 股市實質業務描述。
* **要求 AI 產出的結構化欄位 (`08_Stock_Taxonomy`)**：
  1. `sector_group`（互斥六大板塊）、`sub_industry`（細分次產業）、`canonical_sector_key`（由 `normalize_canonical_sector()` 標準化輸出，供 Stage 2 與晨間同產業曝險控管）。
  2. `valuation_regime`（`景氣循環股` / `穩健價值與高息股` / `成長型科技與利基股` / `高本益比/題材研發股`）。
  3. `component_nature`、`supply_chain_role`、`core_products`、`theme_tags`、`peers`（經 Python 真實代號防幻覺校驗）。

---

### 4.2 任務二：4-Agent 夜間投委會：單股深潛 (`STAGE1_DIAGNOSIS`) ➔ 跨股選拔 (`QUALITY_SELECT`) ➔ 獨立紅軍 (`RED_TEAM`) ➔ CIO 動態劇本 (`STRATEGIC_LAYOUT`)

* **觸發時機與 `task_type` 識別碼**：
  * **21:15 順勢選股 (`analyze-all` 棒次 1 / 獨立 `analyze-alignment`)**：`AI_PICK_TAXONOMY` / `AI_PICK_STAGE1_DIAGNOSIS` / `AI_PICK_STAGE1_GROUNDING` / `AI_PICK_QUALITY_SELECT` / `AI_PICK_RED_TEAM` / `AI_PICK_STRATEGIC_LAYOUT`
  * **21:15 反彈選股 (`analyze-all` 棒次 2 / 獨立 `analyze-rebound`)**：`REBOUND_TAXONOMY` / `REBOUND_STAGE1_DIAGNOSIS` / `REBOUND_STAGE1_GROUNDING` / `REBOUND_QUALITY_SELECT` / `REBOUND_RED_TEAM` / `REBOUND_STRATEGIC_LAYOUT`
  * **Discord `/stock_ai`（自選單股／多股完整投委會）**：`STOCK_AI_TAXONOMY` / `STOCK_AI_STAGE1_DIAGNOSIS` / `STOCK_AI_QUALITY_SELECT` / `STOCK_AI_RED_TEAM` / `STOCK_AI_STRATEGIC_LAYOUT`（預設走 Vertex AI Batch API，`online_mode=True` 改走 Vertex AI Online；背景非同步執行並由 Bot Token 編輯動態進度卡；嚴格隔離於 `AI_Daily_Picks`、`signal_audit.db` 與個人台新持股曝險，獨立打包至 `data/custom_reports.json` 與 `data/custom/{run_id}.json` 呈現於戰情總部「自選健診」頁籤）。
* **餵給 AI 的完整資料清單 (Context Payload)**：

| 資訊維度 | 餵入 AI Prompt 的具體數據欄位與計算邏輯 | 資料時間跨度 |
| :--- | :--- | :--- |
| **1. Stage 0 產業定錨與預計算錨點** | • `sector_group`、`sub_industry`、`valuation_regime`、直接同業清單<br/>• Python 預先算妥之 `PE`、`PB`、`近一年現金殖利率`、`17MA 乖離率`、`17MA+12% 極值價` | 靜態規則庫 + 最新日資料 |
| **2. 法說摘要與行事曆情報** | • **已移除日常個股新聞搜尋**（杜絕業配與盤後雜訊幹擾）；改由 `get_earnings_call_intel()` 提供 14 天 TTL 法說會重點／法人 QA 摘要快取（無紀錄寫入 7 天負向快取；AI 濃縮失敗之原文片段僅保留 6 小時）<br/>• 護欄 D `has_newer_stock_intel_event(probe_network=True)`：法說快取逾 1 天時以共用標題規則 `_filter_earnings_call_items()` 輕量探測新法說（不抓內文、不呼叫 AI），命中即作廢舊法說快取以確保重審重新濃縮<br/>• 盤前昨夜新星僅以 `fetch_overnight_mops_filings()` 單次 Yahoo RSS 比對**官方重大訊息**（`substantive_mops`）之 🆕隔夜新增／☑️已消化，不納入媒體稿、不寫快取<br/>• 搭配精準股票名稱／代號過濾之行事曆事件並保留 `HH:MM` 與 `[盤後發布，尚未反映於今日 K 線]` 時間錨點 | 14 天法說快取 ＋ 當日行事曆 |
| **3. 獲利能力 (表 1 損益結構)** | • 單季營收（億元）、毛利率、營業費用率、營益率、業外佔稅前淨利比 (`non_op_share_pct`)、母公司淨利率<br/>• 單季 EPS、近四季累積 $EPS_{TTM}$ 與單季營收 YoY | 近 8 季趨勢 |
| **4. 營收動能 (表 5 月營收)** | • 單月營收（億元）、月增率 ($\text{MoM } \%$)、年增率 ($\text{YoY } \%$)<br/>• Phase 2 擴充：含春節豁免之加權 3M YoY 與本季達成率 (`QTD Run-Rate`) | 近 12 個月 |
| **5. 領先指標與營運效率 (表 2)** | • **現金轉換週期 ($CCC$)**：$$\text{CCC} = \text{DSO (應收天數)} + \text{DIO (存貨天數)} - \text{DPO (應付天數)}$$<br/>• **合約負債 (`contract_liab_亿元`)**：預收貨款/在手訂單領先指標 | 近 8 季比較 |
| **6. 現金流品質 (表 3)** | • 單季營業現金流 ($OCF$)、資本支出 ($CapEx$)、自由現金流 ($FCF$)、折舊攤銷、AR/存貨/AP 營運資金變動<br/>• **盈餘品質比率**：$\text{OCF} / \text{NI}$（%） | 近 8 季 |
| **7. 償債與財務結構 (表 4)** | • 有息負債總額、淨負債比率 (`net_debt_ratio_pct`)、流動比率、速動比率、利息保障倍數、年化 ROE、EBITDA | 近 8 季 |
| **8. 股利與法人/信用籌碼 (表 6)** | • 近 5 年現金/股票股利、配息率 (`payout_ratio_pct`)<br/>• 外資持股比與 20 日變化、外資/投信/自營商/三大法人近 5 日與 20 日買賣超（張）<br/>• 融資餘額、融資使用率、5D/20D 融資增減、券資比、估算融資維持率 (`est_margin_maint_pct`)、`chip_quadrant_tag` | 近 5 年配息 + 最新週/日籌碼 |
| **9. 技術微結構與匿名曝險 (表 7 & 武器庫)** | • 收盤價、今日量/5日均量/20日均量、量比狀態與 **五條均線**：$\text{MA}_{3}, \text{MA}_{17}, \text{MA}_{45}, \text{MA}_{117}, \text{MA}_{189}$<br/>• **Agent 3 / 4 戰略武器庫**：近 20 日 OHLC+影線+法人+融資對齊大表、3 大大量支撐定位器（60D Volume POC / Lower Support POC #1/#2、爆量紅K低點、法人 VWAP）、黃金分割回檔、ATR14、處置過熱預警、同族群 17MA 廣度、RS/60D Beta、台股大盤 10 日趨勢與匿名曝險等級（`anonymize_exposure_for_prompt()`）；歷史審計統計預設僅供投資人自行複盤，不注入 AI Prompt | 近 5 ~ 120 交易日 |

* **Agent 1 (`STAGE1_DIAGNOSIS` / `STAGE1_GROUNDING`) 產出之 `===SUMMARY_JSON===` 欄位**：
  * `verdict`（一句話核心結論）、`score`（$0 \sim 100$ 整數）、`trend_tags`（`margin_trend` / `rev_momentum` / `fcf_nature`）。
  * `highlights`（1~4 點含期別數據）、`risks`（1~4 點含硬傷與期別數據）、`fcf_and_roe`、`chip_and_dividend`。
  * `guidance`：`claims`、`reality_check`、`verdict`（僅限 `"高度可信"` | `"待驗證"` | `"存疑"` | `"無資料"` 四選一）。
  * `technical_view`、`handoff_for_committee`（`catalyst_timeline`、`red_flags_to_verify`、`valuation_band_twd`，供下游投委會交棒）與 `trade_plan`（保留供 `/stock_ai` Discord Embed 顯示）。
* **Agent 2 / Agent 3 / Agent 4 原生 Structured Output Schema 銜接產出**：
  * **Agent 2 (`QualitySelectionResponse`)**：依序輸出 `market_brief` ➔ `cross_stock_pk_reasoning` ➔ 各檔 `bear_case_and_rebuttal` / `assumptions_for_red_team` ➔ `quality_score` / `quality_grade`（單股候選且 `score >= 70` 可走 fastpath）。
  * **Agent 3 (`RedTeamChallengeResponse`)**：獨立質疑官輸出 `regime_risk_assessment`、各檔反方質疑理由、`doubt_severity`、`entry_timing_diagnosis`（踏空 vs 接刀）與 `timing_regime`。
  * **Agent 4 CIO (`CIOExecutionResponse`)**：匯流三棒情報後依自回歸順序輸出 `market_comment`、`recommended_total_exposure_pct`、`execution_playbook`、單一浮點限價 `tranches`（1~3 階）、`target_price_1` / `target_price_2` / `stop_loss_price`、`rr_math_and_sizing_rationale` ➔ 最終由 `final_ranking_and_allocation` 拍板，並先後經過 `validate_and_normalize_cio_plan()`（追價 R/R 自動夾緊、-12%/-8% SL 上限與第 1 批獨立 R/R 警告）及 `enforce_cio_portfolio_constraints()`（紅 15% / 黃 30% / 綠 50% 同標準產業上限與總權重 `<= recommended_total_exposure_pct`）確定性校驗；其中 `recommended_total_exposure_pct` 先經 `resolve_effective_total_exposure_pct()` 與系統燈號×融資上限取小（單一來源 `regime_exposure_caps()`：取 `recommended_max_exposure_pct` 區間上緣，缺融資資料退回紅 25／黃 50／綠 80）。`overnight_sensitivity` 之 `watch_factors` 限定 10 項監測指標，否決條件改為結構化 `veto_triggers`（`factor`/`op`/`threshold`，任一成立即觸發；VIX/TNX/DXY/USDTWD 比水位、其餘比單日漲跌 %）與選填 `news_condition`。

---

### 4.3 任務三：07:30 四態統一盤前戰略書 (`morning-brief` / Vertex Batch 至 08:45)

* **觸發時機與四態統一路由**：每週一至週五 07:30 (`taishin-morning-brief`，支援 `--batch` / `--no-batch`，預設 `MORNING_BRIEF_USE_VERTEX_BATCH=true`、`MORNING_BRIEF_VERTEX_BATCH_TIMEOUT_SECONDS=4500` 秒 / 75 分鐘至 08:45 逾時自動降級 Online；設 `false` 可走 Online)。無論持倉與否皆先執行 0-Token 前置確定性檢核（十大隔夜指標＋美股休市日提醒＋最近台股交易日新星驗證＋`generated_at` 增量新聞標記＋波段池隔離 0050 母數＋四項強勢防賣飛評估），再依持倉與有效新星狀態統一分派：
  * **State A (`UNIFIED`) / State B (`HOLDINGS_ONLY`) / State C (`EMPTY_PREOPEN_REVIEW`)**：單次統一兩階段呼叫——Stage 1 (`MORNING_BRIEF_STRATEGY`, `AI_MODEL_HIGH`) 產出完整《盤前實戰戰略書》；Stage 2 (`MORNING_BRIEF_EXTRACT`, 免費 `AI_MODEL_BASE` 優先，失敗依序降級 `AI_MODEL_MID` Batch/Online) 萃取 `morning_battle_headline`、`portfolio_exposure_directive`、`pick_verdicts` 與 `positions`（含 `anti_early_exit_mode` / `red_flag_warning`），並經 `normalize_and_guard_pick_verdicts()` 執行分流版隔夜閘門、1 批降檔價上下界夾緊與漏萃 `UNVERIFIED_MANUAL_CHECK` 鎖票匣；接著由 `enforce_cross_pool_exposure_caps()` 將順勢＋反彈兩池合併，依盤前 AI 填寫之 `priority_rank`（缺值退回夜間權重）由後往前裁減，確保同標準產業（`canonical_sector_key`）合計 `<=` 燈號產業上限、新星合計 `<=` 系統總曝險上限扣除現有波段水位（無可用現金時僅檢查新星合計），歸零者轉 `SKIP_FULL_EXPOSURE` 移出票匣。隔夜契約改為結構化 `veto_triggers`，由 `evaluate_overnight_contract()` 以隔夜實值判定觸發（僅記錄、不改 AI 裁決）；契約觸發但 AI 原始裁決仍為 `EXECUTE`／`NO_CHASE_HIGH` 且未被分流閘門降檔者標記 `override=True`。同步將 `morning_verdict` 與 `morning_override` 回寫 `data/signal_audit.db` 供訊號級反事實統計；`override` 單成交建卡時，其裁決依據（推翻前提）附加於不覆寫之 `invalidation_rule`，供每日追蹤逐日檢驗。
  * **State D (`ZERO_TOKEN_WATCH`)**：空手且無有效昨夜新星時維持 0-Token 總經觀望簡報。
* **餵給 AI 的完整資料清單 (Context Payload)**：
  1. **隔夜國際總經數據與近 3~5 日連續軌跡 (`macro_context.py`)**：
     * 費城半導體指數 (`^SOX`)、那斯達克 (`^IXIC`)、標普 500 (`^GSPC`) 最新漲跌幅與 **近 3~4 個美東交易日連續收盤/漲跌幅軌跡 (`recent_3d` / `trend_3d_str`)**。
     * 台積電 ADR (`TSM`)、輝達 (`NVDA`) 最新漲跌幅與近 3~4 日連續軌跡。
     * 恐慌指數 (`^VIX`) 水位與近 3~4 日連續變化、美元兌台幣匯率 (`TWD=X`) 軌跡。
     * 系統量化判定之總經環境標籤：`RISK_ON`（積極偏多）、`NEUTRAL`（震盪分歧）、`RISK_OFF`（避險防守）。
  2. **台股大盤紅綠燈與統一近 10 日大盤結構／融資軌跡**：
     * 加權指數收盤價與 $\text{MA}_{17}, \text{MA}_{45}, \text{MA}_{117}, \text{MA}_{189}$ 相對位階、櫃買（OTC）雙核心摘要與 4 行【台股大盤中長期結構卡】（含上市／上櫃市場寬度與有符號外資台指期淨未平倉）。
     * **台股大盤與上市／上櫃拆分融資近 10 日逐日軌跡表 (`daily_trend_block_10d`／向後相容別名 `daily_trend_block_5d`)**：呼叫 `build_market_daily_trend_block(..., days=10)` 注入近 10 個交易日大盤收盤、五線均線、KD/RSI/MACD 與上市／上櫃拆分融資單日增減序列。
  3. **帳戶資金與交割狀態**：
     * 今日與明日 ($T+1, T+2$) 應收付交割款淨額、帳戶可用現金水位。
  4. **個別持股部位、三階建倉進度、滾動戰略日記與近 5 日戰略定位包**：
     * 每檔庫存股之：代號、名稱、持有股數、成本均價、最新市價、未實現損益金額與百分比、佔總持倉權重 (`weight_pct`)。
     * **三階建倉藍圖與波段分批進度 (`wave_buy_log`)**：原嚴選規劃之 `Allocation_Weight_Pct`、`Tier1_Entry_Plan`、`Tier2_Entry_Plan`、`Tier3_Entry_Plan`，以及由對帳單合併同日零股還原之客觀分批買進紀錄（如 `已買 1 批：第1批(2026-11-18) 買 50 股 @ 788.0 元`）。
     * **滾動戰略日記 (`recent_battle_log`)**：置頂保留 `[YYYY-MM-DD 建倉]` 錨點，並按時間序排列近 5 個交易日成對之 `[YYYY-MM-DD 盤前晨報]`（前幾日 AI 給出的操作標籤、防守價與指令）與 `[YYYY-MM-DD 盤後事實]`（當日實際買賣或無買賣續抱、收盤價、均線得失與外資/投信/融資單日變化）。
     * **個股近 5 日逐日價量籌碼表與下檔大量支撐定位包 (`strategic_tech_pkg`)**：呼叫 `build_strategic_tech_and_chip_package(..., table_days=5)` 注入近 5 日 OHLC+影線+量+五線均線+KD/RSI14/MACD+外資+投信+融資逐日對齊小表，以及現價下方最大量支撐區（`Lower Support POC #1/#2`）、近 60 日爆量紅 K 防守低點、投信/外資 60d 買超成本均價（`VWAP`）、均線未來 5 日扣抵與相對大盤強弱（`RS / 60d Beta`）。
     * 技術微結構與支撐位：該股最新 $\text{MA}_{17}, \text{MA}_{45}, \text{MA}_{117}, \text{MA}_{189}$、17MA/189MA 乖離率、`RSI(14)`、昨高/昨低、`ATR(14)`、60 日大量 POC、當日漲跌幅同業百分位 `daily_return_pr`、同細分產業 17MA 資金廣度 (`sector_breadth_pct`)、處置過熱預警 (`disposition_tag`)，以及右側棘輪防守參考 (`ratchet_stop_floor`)、左側結構支撐參考 (`left_side_structural_floor`) 與反彈第一反壓參考 (`rebound_resistance_target`)。
     * 深度基本面與籌碼微結構（由 `FundamentalCacheManager` + `FundamentalAnalyzer` 整合）：最新季報 EPS / 三率、`存貨 / 合約負債 / DIO / DSO`、單季 OCF / FCF、月營收 YoY/MoM、Phase 2 本業前瞻估值（`Implied Core Forward EPS` / `Sector PE Ratio` / `QTD Run-Rate` / 三率趨勢語意）、近 5 日外資/投信/融資與估算融資維持率、週集保 400/1000 張大戶底氣 (`tdcc_summary`)、日融資 K 棒效率 (`daily_margin_eff_tag`)、強制回補日曆與精簡無新聞雜訊之庫存資訊（已停用日常個股新聞搜尋）。
     * 記憶庫錨定值：`initial_tp1`、`initial_tp2`、`initial_sl`、目前移動停利價 `trailing_stop`、`status`、當初買進理由 `entry_thesis`、失效紅線 `invalidation_rule`，以及建倉時紅藍軍審計備忘（`Audit_Grade`、`Execution_Tactic`、`Deterministic_RR`、`Bear_Case_Warning`、`Invalidation_Triggers`）。
  5. **昨晚最新《AI 嚴選強勢潛力新星》（`fresh_top_picks_block` 雙池整合與已持有庫存聯動）**：
     * 同時彙整最新掃描日順勢 `AI_Daily_Picks` (`TOP_PICK`) 與型態 A 回踩長均線反彈 `Rebound_Watchlist`，作為破線股執行 `🔄 趁彈減碼換股` 汰弱留強之機會成本對照；若已持有之波段追蹤股再度入選昨晚最新嚴選榜單（`find_latest_pick_reselection`），自動於新星榜加註 `📌【已在您的波段庫存中】` 並於該股持倉作戰卡附上 `🔥【昨晚最新 AI 嚴選再度入榜】` 最新低接支撐參考（原建倉 `initial_tp1/tp2` 維持鎖死）。
* **要求 AI 產出的內容（連續劇記憶校準 ＋ 智慧雙軌決策引擎）**：
  * 今日台股開盤跳空方向預判與資金控管總綱。
  * **規則 0（連續劇記憶校準與三階分批子彈導引）**：先對照 `recent_battle_log` 檢驗前幾日晨報預期的支撐與籌碼劇本在盤後事實中是否兌現，再決定延續或修正策略；若 `wave_buy_log` 顯示僅買進第 1 批或第 2 批，須優先結合 `Tier2/Tier3_Entry_Plan` 與下檔大量支撐定位器給出下一批子彈的**加碼觀察價位區間與進場觸發條件**（不強行預設固定買進股數），並將今日決策寫回 `[YYYY-MM-DD 盤前晨報]`。
  * 逐檔持股之今日盤中具體操作指令與雙軌停損定錨：右側順勢嚴守 `ratchet_stop_floor`（達 TP1 執行風格 B 賣半鎖利）；跌破防線時透過四維度穿透審判區分「`🎯 逢低加碼` / `🛡️ 破線轉價值防守`（`thesis_intact=true` 可重定錨至左側結構防線）」與「`🔄 趁彈減碼換股` / `🚨 觸及停損` / `⚠️ 邏輯失效減碼`」。

---

### 4.4 任務四：22:45 建倉記憶歸因、三階進度對帳與 0-Token 盤後事實日記 (`sync-memory`)

* **觸發時機**：每週一至週五 22:45 (`taishin-memory-sync`)。
* **核心處理邏輯（0-Token 純 Python 確定性歸因與記帳）**：
  * **波段切分與同日零股批次合併 (`wave_buy_log`)**：由 `01_Account_Statement` 還原未平倉波段，將同一交易日的多筆買單合併為同一批（如 `第1批(2026-11-18) 買 50 股 @ 788.0 元`），並支援跨 7 日對帳單視窗無損合併既有批次。
  * **三階建倉藍圖繼承與既有 `OPEN` 卡無縫回補**：新倉匹配近 5 交易日 `AI_Daily_Picks` / `Rebound_Watchlist` 時，除鎖定 `initial_tp1`、`initial_tp2`、`initial_sl`、`entry_thesis` 與 9 個審計欄外，同步繼承 `Allocation_Weight_Pct`、`Tier1_Entry_Plan`、`Tier2_Entry_Plan`、`Tier3_Entry_Plan`；對於已建倉之既有 `OPEN` 記憶卡，若缺漏三階欄位或戰略日記，亦自動從歷史榜單與本地日線/籌碼快取無縫回補（絕不改動已鎖死之 `initial_tp1/tp2/sl`）。
  * **0-Token 盤後事實驗證寫入 (`recent_battle_log`)**：自動結合當日對帳單買賣紀錄（無交易則記為 `無買賣操作（續抱 N 股/均價 X）`）、本地 `prices.csv` 實際收盤價/漲跌幅/均線位階，以及 `.state/daily_chips/{stock_id}.csv` 外資/投信/融資單日變化，寫入 `[YYYY-MM-DD 盤後事實]`，與當日早上 `07:30` 寫入之 `[YYYY-MM-DD 盤前晨報]` 成對保存近 5 個交易日（最多 10 行滾動紀錄 ＋ 置頂 `[建倉]` 行）。
* **追蹤股公用快取自動保鮮**：
  * 於 `reconcile_position_memory(...)` 寫入 `05_Position_Thesis_Memory` 後，針對所有 `OPEN` / `TP1_PARTIAL_TAKEN` 追蹤股（非 `--dry-run` 時）呼叫 `FundamentalCacheManager.check_and_sync_stock(sno)` 自動同步最新季報、月營收與籌碼快取，確保隔日 07:30 `morning-brief` 取得最新實測數據；單檔失敗僅記錄警告，不影響排程完成。

---

### 4.5 ★ AI 資訊供給充足度評估與未來擴充建議表

為了協助您評估「目前餵給 AI 的資訊是否足夠」，以下針對各維度進行診斷：

| 評估維度 | 目前供給給 AI 的資訊量 | 充足度評級 | 潛在盲點分析與未來可擴充之高價值資訊 |
| :--- | :--- | :---: | :--- |
| **基本面三表與現金流** | 涵蓋毛利/營益率、EPS、ROE、合約負債、CCC、OCF/NI、FCF、淨負債比、月營收 YoY/MoM、Phase 2 本業前瞻 EPS 與同業中位數 PE 對齊。 | **⭐⭐⭐⭐⭐<br/>(極度充足)** | 目前財務比率與橫斷面同業 PE 比值已達機構法人級別。唯一可再微調的是加入 **「同次產業毛利率橫向百分位數」**，減少 AI 對單一數值高低的誤判。 |
| **技術面趨勢與支撐** | 涵蓋收盤價、量能倍數、3/17/45/117/189MA、17MA 斜率與乖離率、ATR14、近 60 日大量成交密集區（Volume POC）與確定性 TP1/停損點位。 | **⭐⭐⭐⭐⭐<br/>(v5.6.0 補齊)** | 五線均線骨架與 60 日 Volume POC 已完整實作。未來若要強化突破真偽判斷，可補充 **「盤中分時均價線 (VWAP) 收斂度」** 或 **「歷史前波頸線壓力位」**。 |
| **籌碼面結構** | 涵蓋外資/投信/自營商 5D & 20D 買賣超、外資持股比例、融資使用率與維持率、日融資 K 線效率，以及 **TDCC 集保中心官方免費 Open Data (`smart.tdcc.com.tw`)** 400/1,000 張大戶與總股東人數。 | **⭐⭐⭐⭐⭐<br/>(v5.9.4 / v6.5.0 補齊)** | 已於 `07_Chip_Summary` 與 `data/market_lake.sqlite3` 零成本補齊 TDCC 週集保大戶歷史序列與近 8~12 週摘要。 |
| **法說指引與總經新聞** | 日常個股新聞已停用，夜間改以 `get_earnings_call_intel()` 14 天法說會重點＋QA 摘要快取（7 天負向快取）配合行事曆時間錨點交叉驗證；晨間保留鉅亨網美股總經新聞。 | **⭐⭐⭐⭐⭐<br/>(v7.2.0 優化)** | 消除個股新聞雜訊與雙重扣分風險，同時保留法說問答作為紅軍壓力測試依據。 |
| **盤前晨報與帳務風控** | 涵蓋美股四大指數/TSM/NVDA/VIX/匯率、庫存均價、3~189MA、單一持股權重 (`weight_pct`)、同產業與 60 日報酬相關係數曝險、初始 TP/SL/Thesis 與棘輪防守價。 | **⭐⭐⭐⭐⭐<br/>(極度充足)** | 部位權重、同產業集中度與雙軌停損定錨已全面閉環。 |

---

## 第五章：系統效益分析 (Benefits Analysis)

### 5.1 API 與 AI 運算成本效益

1. **Vertex AI Batch API 節省 50% 推論費用**：
   * 每日 21:15 夜間雙軌選股排程改由 BigQuery + Vertex AI Batch 循序執行，相較於即時 Online API，直接降低 $50\%$ 的 Token 計費成本，並徹底消除昔日 21:30/22:00 併發碰撞與 `429 Resource Exhausted` 錯誤。
2. **兩階段 Pre-filter 與 12 分頁快取攔截 75% 以上無效消耗**：
   * 全市場約 1,800 檔股票經技術面初篩與 `StageGuards` 基本面硬傷過濾後，每日僅約 $10 \sim 25$ 檔高價值標的進入 AI 深度診斷；加上季報與月營收採用 Google Sheets 分頁快取，FinMind API 每日呼叫次數控制在安全配額內。

### 5.2 交易紀律與風險控制效益

1. **消除「交易失憶症」與凹單行為**：
   * 透過 `05_Position_Thesis_Memory` 強制記錄買進當下的 $TP_1, TP_2, SL_{init}$ 與進場理由，每日 07:30 與 22:45 自動拿「當初的自己」對照「現在的盤勢」，杜絕盤中臨時改口凹單。
2. **「風格 B」機械化鎖利提高資金周轉率**：
   * 觸及 $TP_1$ 先調節 $50\%$ 部位落袋為安，剩餘部位以單向棘輪移動停利保護，兼顧「落袋現金流」與「捕捉大波段趨勢」的雙重優勢。
3. **189MA 長線多空防線**：
   * 在大盤紅綠燈與個股庫存全面納入 `189MA`，當大盤或個股跌破長線生命線時提供明確降檔警訊，避免在空頭初期過早接刀。

### 5.3 投研時間與系統維運效益

* **每日節省 2.5 小時人工研究時間**：原本需人工翻閱數十檔股票財報、計算三率與現金流、繪製均線圖與核對台新交割款的工作，全部壓縮為 Discord 頻道中可一鍵點開的 Plotly 互動圖表與精煉作戰摘要。
* **全自動無狀態恢復**：透過 `systemd` Timer 排程機制，即使 GCP VM 重啟或網路瞬斷，排程與快取皆能自動銜接。

---

## 第六章：架構決策與版本演進紀錄 (ADR & Release History)

> 💡 **文件治理說明**：本章節整合專案關鍵架構決策（Architecture Decision Records, ADR）與重大版本演進快照，可直接作為專案的歷史演進索引，取代傳統獨立且易瑣碎化的 `CHANGELOG.md`。

| 版本號 | 發布日期 | 核心架構決策與改版重點 (Key Changes & ADRs) | 影響模組 |
| :--- | :--- | :--- | :--- |
| **v7.6.1** | 2026-12-22 | **晨報實測四項數據與新聞萃取升級（上櫃融資缺值防呆 × Wilder RSI 統一 × 淨損益兩平價含買賣稅費 × 總經新聞深度擴充）**：<br/>1. **融資歷史防覆寫與缺值跳過**：`finmind_stock_scanner.py` 新增 `_parse_positive_margin()`、`_sanitize_margin_record()` 與 `_resolve_margin_window_base()`，單市抓取失敗時不再將缺值強轉 `0.0` 或覆寫既有完整紀錄，亦不把單市數值存為 `total_margin_yi`；次日官方帶回前日餘額時自動修補前一日單邊缺漏；10 日表對 `<= 0` 列標 `N/A`，1 日／5 日差值自動跳過缺值日避免邊界失真。<br/>2. **全站 `RSI(14)` 統一 Wilder EMA**：`taishin_portfolio_service.py` 新增 `_compute_wilder_rsi14()` 取代持股快取與 `0050` DCA 原用之 SMA-14，並由 `build_strategic_tech_and_chip_package()` 同步輸出 `rsi_14` 消除快取與逐日表落差。<br/>3. **波段淨損益兩平價含雙邊成本**：`compute_holding_waves_from_statements()` 將買進手續費計入 `running_cost` 並依賣出手續費與證交稅（個股 `0.3%`／ETF `0.1%`）換算 `wave_net_breakeven_price`，杜絕未減碼時兩平價低於買入均價。<br/>4. **總經新聞摘要擴充深度與跨資產維度**：`services/news_intel_service.py` 單篇正文上限由 `900` 放寬至 `1,400` 字，`MacroIntelAIOutput`／`MacroIntelCard` 新增向下相容之 `commodities_and_cross_asset`（`【原物料、能源與跨資產動向】`，0~3 條），其餘三區擴充至 `5 / 4 / 4` 條、每條 `50~90` 字，強化拆解〈美股盤後〉等綜合總覽並保留原油、美債、FedWatch 機率、日銀利率與跨類股輪動量化事實。<br/>5. **BigQuery `ai_prompt_logs` 擴充 `system_instruction` 第 15 欄與解析呈現**：`services/ai_service.py` 透過 `ALLOW_FIELD_ADDITION` 自動新增 `system_instruction` 欄位並於 Online／Batch 歸檔鏈路透傳，`scripts/parser_ai_prompt.py` 於最上方 `PROMPT:` 之前呈現 `SYSTEM_INSTRUCTION:`（無則留空），`scripts/export_prompt_logs_to_csv.py` 同步匯出。 | `finmind_stock_scanner.py`<br>`taishin_portfolio_service.py`<br>`services/news_intel_service.py`<br>`services/ai_service.py`<br>`scripts/parser_ai_prompt.py`<br>`scripts/export_prompt_logs_to_csv.py`<br>`tests/test_margin_features.py`<br>`tests/test_taishin_nova.py`<br>`tests/test_news_intel_service.py`<br>`tests/test_bq_ai_logging.py` |
| **v7.6.0** | 2026-12-17 | **非對稱／高凸性獨立策略線（Stage 1 MVP，0 AI Token，與既有主線 100% 實體隔離）**：<br/>1. **核心幾何與精簡 5 態狀態機（ADR：左尾機械硬停損＋右側加碼＋無上限追蹤）**：新增 `quant/asymmetry_engine.py`，整合 `early_radar` 三軌與順勢訊號（前置去重後取確定性 Top 5），採雙模式凍結進場（潛伏型 10 日高樞紐突破 `T+1~T+5`／已表態型 `T+1` 開盤試單）、單一夾緊停損 `SL_1 ∈ [-6%, -2.5%]`（強制 `< close_T`）、共用 `classify_ma_regime_light()` 均線三色燈風險縮放（綠 `1.0R`/黃 `0.75R`/紅 `0.5R`）、閉式右側加碼公式（開盤優先於新單、受 100% 總曝險與 25% 單股上限裁切）、10 日死錢停損、跌停鎖死順延與 `max(SL_prev, BE, MA45, PeakClose - 3×ATR14)` 無上限單向棘輪，並預留 `AsymmetryGatekeeperProtocol` 擴充點。<br/>2. **獨立紙上帳本與無未來函數回測**：新增 `quant/asymmetry_ledger.py`（`data/asymmetry_ledger.sqlite3` 兩表冪等設計、漏跑逐日補填、除權息 `EX_DIV_ADJUST` 防假停損、純業務語意日報與複盤表）與 `quant/asymmetry_backtest.py`（全訊號 R 分佈、兩階加碼 vs 單筆消融、三色燈分層與模擬資金池淨值/MDD），19:00 `scan-all` 以錯誤隔離模式掛接並新增 `asymmetry-scan` / `asymmetry-backtest` / `asymmetry-review` CLI。 | `quant/asymmetry_engine.py`<br>`quant/asymmetry_ledger.py`<br>`quant/asymmetry_backtest.py`<br>`finmind_stock_scanner.py`<br>`finmind_scanner.json`<br>`tests/test_asymmetry_track.py` |
| **v7.5.1** | 2026-12-16 | **跨市場除權息還原全面補洞（美股/ETF 含息還原 × 私人戰情頁連動 × 台股資料湖補上櫃除權息）**：<br/>1. **美股／海外 ETF 除息還原與美東時區對齊**：`taishin/macro_context.py` 的 `fetch_yahoo_quote_snapshot()` 改帶 `events="div,split"`，新增 `_calc_dividend_adjusted_return()`（優先 `((curr + div) - prev) / prev`，次以 `adjclose` 備援）與 `_ts_to_market_date()`（改採 `America/New_York` 防盤後跨 UTC 午夜漏配除息，並以美東日期優先比對當日 K 棒是否已入列取代 3% 價差猜測）。<br/>2. **私人戰情頁前後端連動**：`services/my_stock_publisher.py` `us_indices` 補傳 `ex_dividend`，`web/private/index.html` `renderUsPill()` 於除息日顯示 `(除息)` 提示。<br/>3. **本地資料湖補齊 TPEx 上櫃除權息**：`quant/market_lake.py` 新增 `parse_tpex_exright()`（相容 `www/zh-tw/exright/dailyQry` 與舊版 `exDailyQ_result.php` 備援）納入 `sync_corporate_actions_range()` 自動重算上櫃個股前複權價。 | `taishin/macro_context.py`<br>`services/my_stock_publisher.py`<br>`web/private/index.html`<br>`quant/market_lake.py`<br>`tests/test_phase05_data_fixes.py`<br>`tests/test_market_lake.py` |
| **v7.4.4** | 2026-12-15 | **夜間投委會三項純 Python 補洞（零 Prompt 變更封版收尾）**：<br/>1. **反彈初篩子型態直通紅軍與 CIO**：`quant/alignment_ai_picker.py` 新增 `_format_rebound_subtype_line()`，將既有的 `REBOUND_TOUCH_HOLD`／`W_BOTTOM_PULLBACK_SETUP` 與防守均線乖離印入 `strategic_blocks`。<br/>2. **單股快速通道評級修復**：新增 `_resolve_single_fastpath_quality_grade()`，依 `is_financial_entity()`、`valuation_regime` 與戰術定位正確分流 `A_TIER_DEFENSIVE`（修正金融／高息防禦股誤貼 `A_TIER_GROWTH`）。<br/>3. **Stage 1 表頭補印 `peer_avg_pe`**：`quant/taxonomy_service.py` `format_stage1_taxonomy_header()` 補印 `同業參考PE`，讓 v7.4.3 之歷史／同業 PE 校準閉環。 | `quant/alignment_ai_picker.py`<br>`quant/taxonomy_service.py`<br>`tests/test_rebound_v6.py` |
| **v7.4.3** | 2026-12-15 | **實盤晨報回饋階段 1 修正（資料正確性 × 各價位獨立 R/R × 解除靜態規則錨定）**：<br/>1. **期貨與盤後新聞時戳修正**：`build_market_structure_summary_lines()` 修正外資淨空單日變動未變號 Bug（改以 `-c_oi` 並加註 `加空／回補`）；`stock_card_to_alignable_items()` 改優先保留含 `%H:%M` 之 `pub_date`，`align_news_with_price_action()` 依台股時段標註 `盤前／盤中／盤後`，盤後新聞嚴格對齊次一交易日（未開盤則標待驗證）。<br/>2. **防賣飛 4/4 與獨立 R/R**：`compute_anti_early_exit_profile()` 門檻收緊為 `4/4` 與憲法對齊並改輸出鎖利比例（去除零股股數微管理）；新增 `compute_per_price_rr_summary()` 於盤前交棒卡明列各批次與追價上限之獨立 R/R。<br/>3. **Prompt 與文案中性化**：晨報憲法移除靜態 `🔴紅燈 <= 25%` 寫死改依標頭動態上限且禁因同產業拒給價位；Stage 1 改以個股近一年真實 PE 區間優先校準；ZigZag 未確認末段四象限全面改為「暫定低點／暫定高點」中性文案。 | `finmind_stock_scanner.py`<br>`services/news_intel_service.py`<br>`taishin_portfolio_service.py`<br>`taishin/taishin_config.py`<br>`quant/fundamental_config.py`<br>`tests/test_market_zigzag.py` |
| **v7.4.2** | 2026-12-14 | **大盤中長期結構卡新增近 120 日計算／近 5 轉折截斷 ZigZag 與道氏結構判定**：<br/>1. **演算法與防呆**：`finmind_stock_scanner.py` 新增 `compute_market_zigzag_structure()` 與 `format_market_zigzag_lines()`，採「120 交易日計算、輸出截斷最近 5 個已確認轉折＋末段未確認極值」策略，搭配自適應門檻 `min(12%, max(4%, 2.5 × ATR14 / Close))`、Outside Bar 延至次日確認防呆與低價基準（`< 1,000`）兩位小數精度保留。<br/>2. **道氏 5 態與背離判讀**：自動標註 `HH+HL` / `LH+LL` / `LH+HL` / `HH+LL` / 轉折不足降級、翻多／轉空頸線、破底警戒線、即時收盤或盤中越線感知（區分收盤跌破與盤中破底翻）與 5% 量縮／`±2.0` RSI 背離。<br/>3. **ADR（大盤做、個股不做 × 單點注入）**：串入 `build_market_structure_summary_lines()`，僅 +2 行且零額外 API 同步供給夜間研究總監／紅軍／CIO 與晨間終審官；個股卡維持 POC／爆量紅 K／VWAP 精密支撐不導入 ZigZag。 | `finmind_stock_scanner.py`<br>`tests/test_market_zigzag.py` |
| **v7.4.0** | 2026-12-13 | **訊號模擬追蹤資訊透明度**：公開頁常駐模擬聲明與狀態詞調整；`manifest.json` 新增 `active_signals`；每日 JSON 新增 `signal_id`、`promoted_from_date`、`predicted_plan.entry_mode`、`actual_verification.price_date`；`strategies_catalog` 新增 `name`（固定策略名稱，不含代號與版本號）；`signal_audit_log` 新增 `latest_price_date`。ADR：統計維持「獨立訊號筆數」不去重；系統無分數門檻，前端不呈現門檻或級距。私人戰情中心比照呈現，`opportunity_pool` 新增 `promoted_from_date`。 | `services/portal_publisher.py`<br>`services/my_stock_publisher.py`<br>`quant/signal_audit_service.py`<br>`web/index.html`<br>`web/private/index.html` |
| **v7.3.0** | 2026-12-13 | **戰情總部個股優先改版**：<br/>1. **公開頁版面**：分「個股／盤勢／績效／方法」四分頁；個股為單一分組清單＋詳情（電腦左右分欄、手機全螢幕），`#stock=` 深層連結、`&s=` 策略篩選、返回鍵以 `history` 狀態處理。顏色統一紅漲綠跌，警戒用琥珀色。<br/>2. **資料結構**：`evaluate_market_regime()` 與 `market_overview.metrics` 新增 `ma17_up`／`ma45_down`（布林；舊資料為 `null`，前端略過轉燈條件）；每日 JSON 新增 `applies_to_date`／`applies_to_estimated`；`manifest.json` 新增 `date_lights`（`{日期: "r"|"y"|"g"}`）。<br/>3. **ADR**：適用日優先取本地資料湖的下一個交易日；最新一日尚無後續資料，以下一個平日推估並標記 `applies_to_estimated`（專案無未來休市行事曆，前端顯示「預計」）。分享預覽採固定站台簡介，不做每日動態預覽（避開 Pages 部署延遲與 Discord 快取）。<br/>4. **私人頁版面**：以「今日要動作」為首屏（指標卡縮成摘要條、行動佇列新增「新星可進場」組、盤勢與 0050 獨立畫面、手機底部分頁行動／持股／新星／更多）；抽屜支援上一檔／下一檔與返回鍵，`history` 僅記抽屜開啟狀態、不含股票代號。曝險百分比缺分母，不在前端推算。<br/>5. **公開頁韌性**：深色模式跟隨系統、骨架畫面；以 Cache Storage（非 `localStorage`）保留上次的 `manifest.json`／`audit_summary.json`／每日 JSON，網路超過 600ms 或請求失敗時先顯示並標示「離線資料」，超出保留期間的每日資料自動清除。 | `web/index.html`<br>`web/private/index.html`<br>`services/portal_publisher.py`<br>`finmind_stock_scanner.py`<br>`tests/test_v62_step3_portal_publisher.py` |
| **v7.2.2** | 2026-12-11 | **公開戰情總部盤中複核包**：嚴選卡新增「📋 複製盤中複核包」，以夜間原定計畫＋固定「只准減、不准加」提問範本供外部對話 AI 搭配盤中截圖複核（ADR：不新增盤中報價來源與系統 AI 呼叫；盤前終審結論因可能含個人資金脈絡不進公開 JSON，由使用者手動補貼）；`portal_publisher.py` 於 `details` 新增 `sl_basis`／`tp1_basis`／`overnight_contract`。 | `web/index.html`<br>`services/portal_publisher.py`<br>`tests/test_exposure_caps_and_overnight_contract.py` |
| **v7.2.1** | 2026-12-11 | **倉位上限確定性執行 × 隔夜契約結構化（僅記錄） × 推翻前提寫入持股記憶**：<br/>1. **單一數值上限來源**：新增 `regime_exposure_caps()`／`parse_exposure_cap_pct()`，夜間 CIO、盤前跨池與私人戰情室統一取系統燈號×融資上限（區間上緣；缺融資資料紅 25／黃 50／綠 80），淘汰盤前 25/55/100 與私人端預設 60。<br/>2. **夜間**：`resolve_effective_total_exposure_pct()` 將 CIO 自填總曝險與系統上限取小並回寫 `exposure_guard_note`。<br/>3. **盤前跨池**：抽取 schema 新增 `priority_rank`，`enforce_cross_pool_exposure_caps()` 依 AI 跨池優先序裁減同產業與總曝險，歸零轉 `SKIP_FULL_EXPOSURE`。<br/>4. **隔夜契約（ADR：先只記錄、觀察觸發率後再改盤前預設規則）**：`VetoTrigger` 結構化條件＋`evaluate_overnight_contract()`，`override` 旗標寫入晨報狀態 JSON 與 `signal_audit_log.morning_override`；CIO prompt 以結構化欄位取代冗長指標清單。<br/>5. **持股記憶**：`override` 單建卡時將推翻前提附加於 `invalidation_rule`。 | `quant/ai_committee_schemas.py`<br>`quant/alignment_ai_picker.py`<br>`quant/fundamental_config.py`<br>`quant/signal_audit_service.py`<br>`taishin/taishin_config.py`<br>`taishin_portfolio_service.py`<br>`services/my_stock_publisher.py`<br>`tests/test_exposure_caps_and_overnight_contract.py` |
| **v7.2.0** | 2026-12-11 | **結構公式校準 × 統一 10 日大盤結構與寬度 × Taxonomy 2.0 × 停用日常個股新聞改接 14 天法說摘要 × 組合確定性風控總控**：<br/>1. **數據與大盤結構統一**：修正 R2 `room_from_close_pct` 分母、反彈支撐#1 低於現價濾網、60 日新高曾跌破站回加註、漲跌停 K 棒優先分類、`17MA/45MA` 分母及 MOPS 2 小時營收記憶體疊加（含 10 分鐘失敗冷卻）；夜間（含 `run_rebound_pipeline()`）與晨間統一注入 **近 10 日大盤結構卡**（含 `get_market_breadth_snapshot()` 排除 ETF 市場寬度、上市／上櫃融資 90 日拆分追蹤／`上櫃單日(億)` 與有符號 `fetch_foreign_tx_futures_net_oi()` 且消弭 `RegimeRouter` 重複呼叫）。<br/>2. **Taxonomy 2.0 與情報去雜訊**：新增 TPEx 產業鏈＋MoneyDJ 產品營收比重與標準產業碼 `normalize_canonical_sector()`（支援 `ic_chain_tags` 與 `60xx` 券商），同步擴充 `SHEET_SCHEMAS["08_Stock_Taxonomy"]` 尾端 5 欄（`canonical_sector_key`/`revenue_mix`/`ic_chain_tags`/`hist_pe_range`/`peer_avg_pe`）與既有快取靜態回補；`compute_fundamental_features()` 本地同業 `<3` 時優先採 MoneyDJ `peer_avg_pe`；移除日常個股新聞搜尋（僅保留晨間美股總經新聞），改以 14 天法說摘要快取＋護欄 D 同步檢查 `earnings_call_{sid}.json`＋行事曆精準過濾＋`is_financial_entity()` 金融股規則與 `>30%` 負債跳升告警強化審計品質。<br/>3. **Prompt 契約與確定性後置護欄**：Stage 1 `sanitize_stage1_json()` 新增均線複製偵測／SL 重疊檢查／程式碼區塊剝離；CIO `validate_and_normalize_cio_plan()` 新增 `chase_limit_price` R/R 自動夾緊（`floor_tw_tick()` 無條件捨去 tick），搭配 `enforce_cio_portfolio_constraints()` 強制控管紅／黃／綠燈單一標準產業 15%／30%／50% 與總曝險上限，並於降載歸零後同步 `audit_records` 且重新排序 `rank`。<br/>4. **二次複審修正**：`is_financial_entity()` 與 `normalize_canonical_sector()` 共用 `strip_non_financial_terms()` 去誤判詞（保險絲／金融科技／銀行核心系統），獨立 `IP` 限半導體語境；`enrich_with_taxonomy()` 寫入 `canonical_sector_key`，選股與組合兩道產業上限共用同一產業碼；`_extract_twd_prices_from_text()`／`_first_price()` 支援千分位並排除天數、批數、指標前綴（PE/RSI/EPS）與年度季別；鉅亨個股新聞支援分頁回溯。 | `finmind_stock_scanner.py`<br>`quant/market_lake.py`<br>`quant/fundamental_cache.py`<br>`quant/fundamental_analyzer.py`<br>`quant/taxonomy_service.py`<br>`services/news_intel_service.py`<br>`quant/fundamental_config.py`<br>`quant/ai_committee_schemas.py`<br>`quant/alignment_ai_picker.py`<br>`taishin/macro_context.py`<br>`taishin/taishin_config.py`<br>`taishin_portfolio_service.py`<br>`tests/test_review1210_upgrades.py` |
| **v7.1.2** | 2026-12-10 | **19:00 雙軌清單一次落盤 × 21:15 夜間 AI 循序接棒（保留獨立執行）**：<br/>1. **19:00 `scan-all` 併掃型態 A 反彈清單**：`scan_configured_universe()` 寫出 `prices.csv` 後立即執行 `scan_rebound_from_prices()`，同步 `08_Stock_Taxonomy`、初版 `Rebound_Watchlist`、單次發布戰情總部雙分頁並推播清單卡片（具備錯誤隔離不影響多頭主流程，由 `enable_rebound_in_scan_all` 控制）。<br/>2. **21:15 `analyze-all` 循序接棒與預計算沿用**：考量 TWSE / FinMind 融資約 21:00 才齊備，將 `finmind-ai-pick.timer` 調至 **21:15** 執行 `analyze-all`（先順勢、完畢即接跑反彈，錯誤隔離並退役獨立 `finmind-rebound-ai.timer`）；`run_rebound_pipeline()` 預設沿用 19:00 `rebound_signals.csv` 並略過重複清單推播，同時完整保留獨立 `analyze-alignment` / `analyze-rebound`（含 `--rescan` / `--post-scan-list`）與 `finmind-rebound-ai.service`。 | `finmind_stock_scanner.py`<br>`finmind_scanner.json`<br>`quant/alignment_ai_picker.py`<br>`deploy/finmind-ai-pick.*`<br>`tests/test_finmind_stock_scanner.py`<br>`tests/test_rebound_v6.py` |
| **v7.1.1** | 2026-12-10 | **全鏈路實戰 Review 修復（真 189MA 年線對齊 × 支撐/套牢自動分流 × 金融股審計分流 × 隔夜契約對齊與盤前零重跑）**：<br/>1. **真 `189MA` 全鏈路一致**：`evaluate_market_regime()`、`backfill_market_regime_ma189()` 與 `taishin_portfolio_service.py` `tech_map` 一律優先採用 `prices.csv` 內已預計算之非空 `MA189`（及各均線）欄位，解決 6 個月截留日線（~120 筆）導致夜間印「資料不足」、晨報誤算 120MA（偏差逾 2,200 點）與持股年線失真。<br/>2. **量價結構定位與金融股分流**：60 日下檔量能 `<5%` 改標「下檔量能真空／Support POC 空洞」；近 60 日爆量紅 K 依現價自動分流為「下檔支撐」vs「上方已跌破套牢反壓牆」；反彈支撐#2/#3 去重疊且去衝突 0.786 標籤；解耦 `Beta <= 0.65` 與 `rs_5d >= 1.0` 標籤；Stage 1 依細分產業／代號識別金融金控股注入專屬審計指引與 `BVPS/PB` 價值底（不誤判航空／電信股）。<br/>3. **隔夜契約鎖定、零無謂重跑與防呆淨化**：夜間 CIO `watch_factors` 鎖定盤前實際監測之 10 項國際指標與隔夜新聞；修正估值帶標籤（`保守支撐/合理中樞/樂觀`）、CIO 段落編號、單股舊快取重複行與按行截斷新聞事件卡；07:30 隔夜增量新聞比對改以 `enable_ai=False` 不重跑 LLM 且保留既有 AI 快取；晨報後端新增意外 Markdown 外殼剝離防呆與 `scripts/parser_ai_prompt.py` 純 Markdown 支援；清除 Prompt 殘留開發代號與排程時刻。 | `finmind_stock_scanner.py`<br>`quant/alignment_ai_picker.py`<br>`quant/fundamental_analyzer.py`<br>`quant/fundamental_config.py`<br>`quant/signal_audit_service.py`<br>`taishin_portfolio_service.py`<br>`taishin/taishin_config.py`<br>`services/news_intel_service.py`<br>`scripts/parser_ai_prompt.py`<br>`tests/test_phase05_data_fixes.py` |
| **v7.1.0** | 2026-12-09 | **階段 1：方案 2 夜間純台股藍圖 × 07:30 四態統一盤前終審官 × 防賣飛混合紀律 × 反事實審計閉環**：<br/>1. **夜間純化與單點交棒契約（ADR：夜間只出純台股結構藍圖，隔夜裁決統一歸 07:30 私人終審官）**：`alignment_ai_picker.py` 移除夜間 `fetch_global_macro_context()` 與 `extreme_meltdown` 死碼，補齊多股模式 Stage 1 估值帶與催化劑回填；`CIOStrategicPick` 新增 `overnight_sensitivity`（`HIGH_TECH_BETA`/`MACRO_RATE_FX`/`DOMESTIC_INSULATED`/`DEFENSIVE_ROTATION`）與 `TP1/TP2/SL_Basis` 並落地本地 JSON。<br/>2. **07:30 四態統一引擎（Batch 4500s 至 08:45）與三道確定性護欄**：`MORNING_BRIEF_USE_VERTEX_BATCH` 預設 `true`、`DEFAULT_MORNING_BRIEF_BATCH_TIMEOUT_SECONDS=4500.0`；State A/B/C 共用單次兩階段呼叫、State D 0-Token；前置納入週一見週五／過期 `STALE_EXPIRED`、美股休市日提醒、依 `generated_at`＋標題去重增量新聞、主動波段池隔離 0050 與四維強勢防賣飛（`STRONG_ONE_THIRD` 1/3 鎖利 vs `STANDARD_TRIM` 50%+）；`normalize_and_guard_pick_verdicts()` 實施傳導型別/Beta 分流閘門、1 批降檔價上下界檢查與漏萃 `UNVERIFIED_MANUAL_CHECK` 安全鎖（已持有豁免誤鎖）；`reconcile_position_memory()` 建卡回溯 3 日 `[YYYY-MM-DD 晨報終審]` 寫入 `recent_battle_log` 不覆寫原權重。<br/>3. **反事實審計與 `MY_STOCK` 防手滑連動**：`signal_audit_log` 新增 `morning_verdict` / `morning_adjusted_alloc_pct` / `morning_rationale` 與訊號級 VETO 反事實摘要；`MY_STOCK` 私人端呈現 07:30 終審與防賣飛／紅旗徽章並自動將 VETO/未覆核/滿額/過期移出可掛單票匣。 | `quant/ai_committee_schemas.py`<br>`quant/fundamental_config.py`<br>`quant/alignment_ai_picker.py`<br>`quant/signal_audit_service.py`<br>`taishin/taishin_config.py`<br>`taishin_portfolio_service.py`<br>`services/my_stock_publisher.py`<br>`web/private/index.html`<br>`.env.example`<br>`tests/test_stage1_dual_morning_brief.py` |
| **v7.0.3** | 2026-12-09 | **階段 0.5：Prompt 數據地基修復 × 新聞路線 A「排雷＋硬事實雷達」× 去季節化前瞻 EPS**：<br/>1. **新聞（ADR：確定性正則先行，AI 僅萃取事實）**：`services/news_intel_service.py` 個股端新增三道規則門（排雷關鍵字涵蓋現增／私募／可轉債／`CB`／`ECB`／處置／董監轉讓減持／砍單／資產減損等且排除 `PCB` 與董監增持利多誤殺，媒體稿與 MOPS 官方重訊命中排雷皆優先置頂；公關稿黑名單；一般稿須含硬事實關鍵字），國際端移除 `wd_macro` 雜訊源並加社會雜訊黑名單＋財經科技白名單雙閘。<br/>2. **`macro_context` 盤中防偽與盤前防誤砍**：以 Yahoo `currentTradingPeriod.regular` 完整區間（`reg_start <= reg_ts < reg_end - 300` 且 `reg_start <= now_ts < reg_end`）偵測盤中並回退最近完整收盤，同時確保美股盤前與週末保留前一日真實收盤不誤退 T-2。<br/>3. **去季節化前瞻 EPS 與 Prompt 數據修復**：`fundamental_analyzer.py` 新增去季節化年化營收上限（`min(近2月×12, 近12月實績×(1+近期YoY))`）、智慧 OPM 視窗（結構擴張留 2Q、季節震盪改 4Q）與近 4 季中位數稅後轉化率（限幅 `[0.65, 0.85]`）；`finmind_stock_scanner.py`／`alignment_ai_picker.py` 修復 `189MA` 回補、反彈買區 ≤ 現價（連帶 TP1）、黃金分割依高低點時序區分拉回／反彈波、K 棒實體 ≥2% 門檻、法人大買日「當日低~高（收）」、Forward PE 口徑、融資 5D/10D/20D 分段變化與中段急升接刀警示；`taxonomy_service.py` 細分產業 PE 門檻放寬為 3 檔；`signal_audit_service.py` 補印到期結算筆數；單股快速通道去重並補傳 Stage 1 估值帶與催化劑時間軸。 | `services/news_intel_service.py`<br>`taishin/macro_context.py`<br>`quant/fundamental_analyzer.py`<br>`finmind_stock_scanner.py`<br>`quant/alignment_ai_picker.py`<br>`quant/taxonomy_service.py`<br>`quant/signal_audit_service.py`<br>`tests/test_phase05_data_fixes.py`<br>`CHANGELOG.md`<br>`README.md`<br>`discord_service_sasd.md` |
| **v7.0.2** | 2026-12-08 | **階段 0：4-Agent 動態 1~3 批劇本貫通持倉記憶 × 空手日 07:30 隔夜閘門修復 × `MY_STOCK` 前端簡潔升級**：<br/>1. **動態劇本全鏈路打通**：`05_Position_Thesis_Memory` 尾端擴充 `Execution_Playbook`、`Entry_Tranches_Json`、`Committee_Debate_Summary`；`load_public_picks_for_attribution()` 改以本地順勢＋反彈 JSON 原地補齊 Sheets 遺失之結構化批次與紅軍辯證，並以 `resolve_dynamic_tranches_from_record()` 統一 1～3 批真實子彈進度；同步清理廢棄之 `TAISHIN_MORNING_BATTLE_PROMPT`。<br/>2. **隔夜閘門正式格式修復與空手日補洞**：修復 `evaluate_preopen_direct_entry_gate()` 讀取 `macro_ctx["quotes"]` 與 VIX `price` 水位；`run_morning_brief()` 無論空手與否皆執行隔夜休克降級與強漲追價提醒，並於 Discord 與 `MY_STOCK` 同步呈現昨夜新星開盤前校準清單。<br/>3. **`MY_STOCK` 精簡改版**：精簡首屏 5 大國際指標條（點擊展開全部 10 指標與要聞）、新增 `#preopen-gate-banner` 紅牌與跳空快速預設鈕、持股表／抽屜／機會池與「📋 今日掛單票匣」全面升級為 v7.0 動態 1~3 批單價按鈕（區分 `READY_TO_ORDER` 與 `⏳暫緩`）及摺疊式投委會辯證紀要。 | `quant/ai_committee_schemas.py`<br>`taishin/taishin_config.py`<br>`taishin_portfolio_service.py`<br>`services/my_stock_publisher.py`<br>`web/private/index.html`<br>`tests/test_ai_committee_v70.py`<br>`tests/test_my_stock_publisher.py`<br>`CHANGELOG.md`<br>`README.md`<br>`discord_service_sasd.md` |
| **v7.0.1** | 2026-12-08 | **舊版 v5 選股與 Pass 1 審計死碼清理（-1,865 行）與全文件基準校準**：<br/>移除 `quant/alignment_ai_picker.py` 16 個已停用之舊版 v5 函式／類別與 `PROMPT_TEMPLATES["portfolio_selection"]`，修剪 5 支對應舊測試檔（全測試套件 `282/282 OK`）；同步徹底校準 `discord_service_sasd.md` 與 `README.md` 對齊 v7.0.1 實作。 | `quant/alignment_ai_picker.py`<br>`quant/fundamental_config.py`<br>`tests/test_*.py`<br>`CHANGELOG.md`<br>`README.md`<br>`discord_service_sasd.md` |
| **v7.0.0** | 2026-12-08 | **4-Agent 投資委員會 × 5 種動態作戰劇本 × 單一限價一鍵掛單就緒 × 全三通道隱私防線 × BQ `thought_tokens` 自動擴欄**：<br/>1. **ADR（4-Agent 投委會與方案 A2 獨立紅軍）**：夜間選股 (`ai-pick` / `rebound`) 升級為 Agent 1 (`STAGE1_DIAGNOSIS`, 週快取 + `handoff_for_committee`) ➔ Agent 2 (`QUALITY_SELECT`, `QualitySelectionResponse` + 單股 `score>=70` 快速通道) ➔ Agent 3 (`*_RED_TEAM`, 方案 A2 `AI_MODEL_MID` Vertex Batch 50% off, 30 分鐘逾時降級 Online) ➔ Agent 4 CIO (`*_STRATEGIC_LAYOUT`, `CIOExecutionResponse`, 5 種動態劇本與 `VETO_DEMOTE` 實質剔除記為 `CIO_VETO`)。<br/>2. **ADR（規劃層 vs 執行層分離 ＋ 單一 Tick 限價）**：AI 每批輸出單一浮點限價 `limit_price_twd`，下檔不受單日 `-10%` 跌停限制（允許連跌深支撐）；`my_stock_publisher.py` 以 `classify_orderability_today()` 區分今日可掛單與延後掛單；`validate_and_normalize_cio_plan()` 執行 19:00 `-12%` / 22:00 `-8%` 停損上限、最低 R/R 底線與風險預算權重上限。<br/>3. **ADR（三通道隱私與全鏈路 `thought_tokens`）**：`anonymize_exposure_for_prompt()` ＋ `sanitize_public_text()` 杜絕個人持股外洩；`services/ai_service.py` 補印 `thought_tokens` 並於 BigQuery `ai_prompt_logs` 啟用 `ALLOW_FIELD_ADDITION` 自動新增第 14 欄 `thought_tokens`；07:30 新增隔夜休克閘門與 `signal_audit_service.py` 0-Token 反事實結算／30 日校準備忘錄。 | `quant/ai_committee_schemas.py`<br>`quant/alignment_ai_picker.py`<br>`quant/fundamental_config.py`<br>`quant/signal_audit_service.py`<br>`services/ai_service.py`<br>`services/portal_publisher.py`<br>`services/my_stock_publisher.py`<br>`taishin_portfolio_service.py`<br>`web/index.html`<br>`tests/test_ai_committee_v70.py` |
| **v6.5.2** | 2026-12-08 | **2 年全市場資料湖（484 日／92 萬筆）實證錯殺修復 × 量化濾網校準 × 戰情總部公式說明上線**：<br/>1. **ADR（四級價位流動性 AND ＋ 量額雙軌 Stage 0）**：`liquidity_tiers` 升級為 `30~100 / 100~300 / 300~1,000 / >=1,000 元` 四級（20D 量 `2,000/1,000/500/200 張`、額 `1.2/2.0/2.5/3.0 億`、今日量 `1,000/500/300/120 張`、筆數 `500/600/400/200`），救回川湖／信驊／旺矽／穎崴／弘塑／聖暉*等近 30 檔高流動性千金與半導體設備股；`build_hard_warnings()` 改為 `<100 張` 或 `(<500 張且當日與 20 日中位成交額皆 <1.5 億)` 徹底消除高價股與回檔量縮誤殺。<br/>2. **資料湖掃描 2 大隱蔽 Bug 修復**：排除 `00xx` ETF 滲漏；`_scan_universe_from_market_lake()` 寫入 `prices.csv` 改用 `allow_volume_contraction=True`（0.7×），避免量縮回檔與 VCP 潛伏股提前被吞掉，僅於 `alignment_signals` 補驗 `1.0×`。<br/>3. **19:00／22:00 實證校準與 Radar A 防呆**：19:00 放寬 `ma45_slope_5d >= -1.0%`、`close_strength >= 0.30`、`bias17 <= 10.0%`（20D `+3.67% → +4.18%`、大跌率 `17.9% → 17.1%`）；22:00 實證移除負期望假支撐 `45MA` 僅採 `117MA/189MA`、R1 改 `room >= 3%` ＋動能止穩＋解除單一 TP1 `R:R` 誤殺（`-1.29% → +2.35%`）、R2 左腳放寬至 `-5%` 且保留 `R:R >= 1.2`（`+2.90% → +4.17%`, 10D 勝率 `55.9%`）並改採 `R2 > R1` 權重；Radar A 補 `trust_5d >= -500`。<br/>4. **戰情總部透明化**：`web/index.html` 新增「📐 查看進入 AI 篩選的量化漏斗與完整公式（v6.5.2）」完整說明區塊並同步 `portal_publisher.py` 策略描述。 | `finmind_scanner.json`<br>`finmind_stock_scanner.py`<br>`quant/taxonomy_service.py`<br>`quant/fundamental_analyzer.py`<br>`quant/alignment_ai_picker.py`<br>`quant/early_radar.py`<br>`quant/backtest_lab.py`<br>`web/index.html`<br>`services/portal_publisher.py` |
| **v6.5.1** | 2026-12-07 | **早晨作戰 (`morning-brief`) 全面 Vertex AI Batch 化 × 排程提早至 07:30 × Batch 結構化 `response_schema` 支援**：<br/>1. **ADR（07:30 提早觸發＋60 分鐘 Batch 上限＋自動降級 Online 保險絲）**：為讓早晨作戰同步享有 Vertex AI Batch 50% 折扣且零開盤延誤風險，將 `taishin-morning-brief.timer` 由 `08:15` 提早至 `07:30`（美股冬令 05:00 已收盤，預留 90 分鐘緩衝）；Stage 1 (`MORNING_BRIEF_STRATEGY`, `AI_MODEL_HIGH`) 改走 `run_vertex_batch_requests()`（預設 `MORNING_BRIEF_VERTEX_BATCH_TIMEOUT_SECONDS=3600`），異常或逾時自動降級 Online Vertex AI。<br/>2. **Stage 2 維持免費優先、Vertex 備援同步 Batch 化**：Stage 2 (`MORNING_BRIEF_EXTRACT`) 維持優先免費 Google AI Studio (`AI_MODEL_BASE`, \$0 且免二度排隊)，於無金鑰或免費端失敗時改走 `AI_MODEL_MID` Vertex Batch（最長 20 分鐘，失敗再降級 Online）；`services/ai_service.py` 擴充 `_serialize_vertex_batch_response_schema()` 支援於 Batch BigQuery `generationConfig` 注入原生 `responseMimeType`/`responseSchema` 並新增 `get_vertex_batch_poll_seconds()`；`morning-brief` CLI 新增 `--batch`/`--no-batch` 旗標。 | `services/ai_service.py`<br>`taishin_portfolio_service.py`<br>`deploy/taishin-morning-brief.timer`<br>`deploy/taishin-morning-brief.service`<br>`.env.example`<br>`tests/test_vertex_batch.py`<br>`tests/test_taishin_nova.py` |
| **v6.5.0** | 2026-12-07 | **寧缺勿濫篩選引擎升級 × 本地全市場 SQLite 資料湖 × 起漲前早期雷達與回測實驗室（PLAN 1~3）**：<br/>1. **ADR（分級 `AND` 零股流動性護欄取代寬鬆 `OR`）**：`taxonomy_service.py` 擴充快照保留完整 OHLCV/成交筆數並滾存 20 日量/額/筆數中位數；`tiered_and` 統一股價 `>= 30 元` 並依 `30~100 / 100~500 / >=500 元` 強制檢核中位數張數（`2,000/1,200/800`）、金額（`1.2/2.0/5.0 億`）、當日量與筆數（保護盤中零股 5 秒撮合滑價）；`HARD_MIN_VOLUME_LOTS` 升至 `500`。<br/>2. **19:00／22:00 寧缺勿濫公式修正與 Bug 修復**：`classify_latest_signal()` 補齊 `close >= max(MA17, MA45)`、對稱慢線分母、斜率收斂（防剛死叉誤判）、`bias17 <= 8%`、單日跌幅 `>= -3%`、收盤強度 `>= 0.45`、20 日 `RS >= -2%` 與未複權異常跳空防呆（`>11%` 攔截減資/分割）；`classify_rebound_signal()` 改採連續 `ATR14` 跌幅（`>= 3.5x`）、R1 量縮與單日 `-4.5%` 防接刀、R2 左腳下限 `-4%` / `close_gap <= 7%`、緊貼左腳停損 `l12 - 0.3 ATR`、`TP1 > close_t`、`R:R >= 1.2`、R1 優先排序與 `_score_rebound_candidate()` 冷啟動中性基準分；同步修復 `scan_configured_universe()` `output_directory` `NameError` 與重複查詢大盤氣候。<br/>3. **ADR（純 SQLite WAL 本地全市場資料湖＋嚴格私人隔離）**：新建 `quant/market_lake.py`（13 張公用表、per-host 序列化 `RateLimitedSession` 嚴格 TLS 避開 TPEx WAF、除權息 `TWT49U` ＋減資 `TWTAUU`/`revivt` 前複權重算、Point-in-Time `available_date` 防未來函數、保留 `DELISTED` 防倖存者偏差、斷點續傳 `ingest_progress`）；達 `>= 200` 完整交易日時 19:00 自動切為 ~10 秒 0-FinMind 額度全市場掃描，未達時無縫退回 FinMind；個人對帳單鏡像實體隔離於 `data/private_trades_local.sqlite3`（不含 `account_no`），`data/` 全目錄加入 `.gitignore`。<br/>4. **早期潛伏雷達與量化回測實驗室**：新建 `quant/early_radar.py`（A 營收籌碼 / B VCP 壓縮 / C Stage 1→2 底部翻揚，Shadow 模式 0 AI Token）與 `quant/backtest_lab.py`（`Open_{T+1} + 0.585%`、停損優先、T+5/10/20/40，`mine-winners` / `compare-strategies` / `audit-ai`），並新增 6 個 CLI 子命令與 `deploy/market-lake-weekly.{service,timer}`。 | `quant/market_lake.py`<br>`quant/early_radar.py`<br>`quant/backtest_lab.py`<br>`quant/taxonomy_service.py`<br>`quant/fundamental_analyzer.py`<br>`quant/alignment_ai_picker.py`<br>`finmind_stock_scanner.py`<br>`finmind_scanner.json`<br>`.gitignore`<br>`deploy/market-lake-weekly.*`<br>`tests/test_market_lake.py`<br>`tests/test_early_radar_and_backtest.py` |
| **v6.4.1** | 2026-12-03 | **AI 成本第二波無損優化（Stage 1 週維度快取＋四重防過期護欄、緊湊表格與精煉審計筆記）**：<br/>1. **ADR（Stage 1 改採 ISO 週維度快取＋四重事件失效護欄，取代每日籌碼日擊穿）**：`quant/fundamental_analyzer.py` 將 `ai_cached_period` 改為 `f"{last_fin}_{last_rev}_{max_div}_{iso_week}"`（不再綁死每日必變之 `max_chip_raw_date`），並於 `ai_summary_json` 寫入 `diag_close` 與 `diag_chip_quadrant` 實作四重防過期護欄（新財報/跨週/7日 TTL、股價 `±8%` 異動、籌碼象限翻轉、以及 `services/news_intel_service.py` 零網路 `has_newer_stock_intel_event()` 偵測新法說/重大新聞），在零犧牲下游 AI #2/#3 最新量價籌碼與新聞品質下消除同週重複送審。<br/>2. **Stage 1 輸入緊湊化與精煉 CoT 筆記**：新增 `_df_to_compact_markdown()` 取代 8 處 `to_markdown()`（去對齊空格＋省略全空欄、嚴格保留 `0.00` 數值）；微調 `PROMPT_TEMPLATES["full_diagnosis"]` 保留完整 Step 1～7 先審計後打分流程但禁止逐季重抄表格歷史數字（控制於 1,500～2,200 字），兼顧推論品質與輸出成本。 | `quant/fundamental_analyzer.py`<br>`quant/fundamental_config.py`<br>`services/news_intel_service.py`<br>`tests/test_fundamental_analyzer.py` |
| **v6.4.0** | 2026-12-01 | **公開戰情總部改版與結構化儀表資料**：<br/>1. `web/index.html` 改為模板式淺色版面，Watchlist／Avoid 跨策略彙整，直式價位尺規取代桌機／手機雙尺規。<br/>2. `portal_publisher.py` 新增 `_build_market_metrics()`（`market_overview.metrics`；與前一收錄交易日且同基準才計算漲跌幅）與 `_build_performance_detail()`（`rolling_30d_summary.equity_curve`／`max_drawdown_pct`／`payoff_ratio`）。<br/>3. ADR：累計曲線採「資金均分 N 筆、不複利」，避免逐筆報酬直接加總造成回撤超過 100% 的誤導；VIX／匯率未落地為結構化資料，前端不以 AI 文字反推數值。 |
| **v6.3.6** | 2026-11-30 | **修復 Gemini 4 `thinkingBudget` 不相容錯誤（全面改用 `thinkingLevel`）與補齊 Vertex Batch `status` 錯誤可觀測性**：<br/>1. **ADR（Gemini 3+/4+ 強制走 `thinkingLevel`，舊版 2.5 維持相容）**：因 `gemini-4-hydrogen` / `gemini-4-neon` 拒絕 `thinkingBudget`（回傳 `400 INVALID_ARGUMENT: Thinking budget is not supported for this model. Use thinking level instead.`）且 `gemini-4-hydrogen` 不支援 `MINIMAL`，`services/ai_service.py` 新增 `get_vertex_thinking_level()` 與 `resolve_vertex_thinking_config()`，改以 `.env` `VERTEX_MID_THINKING_LEVEL=LOW` / `VERTEX_HIGH_THINKING_LEVEL=MEDIUM`（`auto` 恢復動態思考）同步驅動 Online 與 Batch；`taishin_portfolio_service.py` 晨報 Stage 2 Vertex fallback 改送 `thinking_level="LOW"`。<br/>2. **Batch 逐筆 `status` 錯誤透出與歸檔**：`_run_vertex_batch_sync()` 新增 `_extract_batch_row_error()` 讀取 BigQuery 輸出表 `status` 欄位，即時印出錯誤並寫入永久表 `response_raw`，避免 Batch Job `JOB_STATE_SUCCEEDED` 時靜默吞錯。 | `services/ai_service.py`<br>`taishin_portfolio_service.py`<br>`.env.example`<br>`tests/test_ai_service.py`<br>`tests/test_vertex_batch.py` |
| **v6.3.5** | 2026-11-30 | **AI 成本第一波優化（Vertex Thinking Budget 分級上限、Online 思考計費可觀測性補齊、晨報 Stage 2 免費化）**：<br/>1. **ADR（付費 Vertex AI 強制分級 `thinkingBudget` 上限）**：`services/ai_service.py` 新增 `get_vertex_thinking_budget()`（由 `.env` `VERTEX_MID_THINKING_BUDGET=512` / `VERTEX_HIGH_THINKING_BUDGET=1536` 控制，設 `-1`/`auto` 可解除上限），同步注入 Vertex Online (`_call_vertex_ai_once`) 與 Vertex Batch (`_run_vertex_batch_sync` 之 `generationConfig.thinkingConfig.thinkingBudget`)，防止隱藏思考 Token 失控膨脹。<br/>2. **Online 思考 Token BigQuery 歸檔對齊**：`AIResponse` 擴充 `thought_tokens` / `total_tokens`，`_archive_online_call_sync()` 寫入真實 `total_token_count` 與 `response_raw.usageMetadata.thoughtsTokenCount`（維持既有 13 欄位 Schema 免改表），消除 Online 隱藏思考計費盲區。<br/>3. **08:15 晨報 Stage 2 (`MORNING_BRIEF_EXTRACT`) 改優先走免費層**：`taishin_portfolio_service.py` 優先以 `call_google_ai_structured()` 呼叫免費 `AI_MODEL_BASE`（`thinking_budget=0`、`temperature=0.0`、`response_schema`），僅於無金鑰或免費端失敗時安全降級至 Vertex `AI_MODEL_MID`（`thinking_budget=0`）。 | `services/ai_service.py`<br>`taishin_portfolio_service.py`<br>`.env.example`<br>`tests/test_ai_service.py`<br>`tests/test_vertex_batch.py`<br>`tests/test_bq_ai_logging.py`<br>`tests/test_taishin_nova.py` |
| **v6.3.3** | 2026-11-24 | **共用新聞情報服務全排程落地（高內聚低耦合）、國際盤十大硬指標升級與舊爬蟲髒碼清除**：<br/>1. **ADR（統一情報層 ＋ 免費輕量 AI 事實整理 ＋ 零付費降級）**：新建 `services/news_intel_service.py`，以鉅亨網美股／總經／外匯配額 JSON API（`us_stock`/`wd_macro`/`forex` 防洗版；個股 180 日報導＋FactSet 目標價共識）＋ Yahoo MOPS 完整頁去表頭與事件日曆抽取取代全專案散落之純標題 RSS；1 檔 1 呼叫搭配 `<= 12 RPM` 節流、中文數字/股名跨來源去重與 B/C 區去重，撞限流絕不偷切付費 Vertex AI，改降級為 Python 清洗原文摘錄。<br/>2. **跨排程差異化 TTL 快取與 4 套 View Adapter**：本地落盤於 `finmind_reports/.state/news_intel_cache/`（國際 2h / 個股即時 6h / 180日法說 7d 遇新法說提早失效），不佔 Google Sheets 配額；輸出標準 `MacroIntelCard` / `StockIntelCard`（強制 `[日期｜來源]` 溯源）並由 `services/ai_service.py` 提供 `call_google_ai_structured()` 與 `NEWS_INTEL_LOG_PROMPTS` 獨立日誌開關。<br/>3. **四大排程全面接線、國際盤擴充與舊碼清除**：`taishin/macro_context.py` 新增 `EWT`、`^TNX`、`DX-Y.NYB` 升格為十大硬指標並刪除 124 行舊 RSS 髒碼；`quant/fundamental_analyzer.py` 刪除 152 行舊 RSS 爬蟲改接 Stage 1 事實卡（打通 Step 3A 法說財測驗證）；`quant/alignment_ai_picker.py`（Pass 1 / AI #2 / AI #3）與 `taishin_portfolio_service.py`（`08:15 morning-brief`）全數改讀同快取並對齊量價反應，同步移除 `finmind_stock_scanner.py` 無用之 `fetch_news_excerpt()`。 | `services/news_intel_service.py`<br>`services/ai_service.py`<br>`taishin/macro_context.py`<br>`quant/fundamental_analyzer.py`<br>`quant/alignment_ai_picker.py`<br>`quant/fundamental_config.py`<br>`taishin_portfolio_service.py`<br>`finmind_stock_scanner.py`<br>`tests/test_news_intel_service.py` |
| **v6.3.2** | 2026-11-24 | **AI #2 / AI #3 維持單階段 Vertex Batch JSON 並升級為「陣列外統一排名配資」、修復 Parser 逃生閥 Bug**：<br/>1. **ADR（不照搬 `morning-brief` 兩階段長文萃取）**：因 21:30 `ai-pick` 與 22:00 `rebound` 均跑在 Vertex AI Batch（各已 3 段 Batch 串行，且核實 `_run_vertex_batch_sync()` 未誤鎖 `thinking_budget=128`），採「單階段 JSON 欄位改序＋陣列外統一排名配資＋放寬字數」取代雙呼叫，以零額外成本與排隊時間消除自回歸與先行承諾偏誤。<br/>2. **AI #2 (`quality_selection`) & AI #3 (`strategic_layout_trend` / `rebound`) Schema 升級**：AI #2 頂層新增 `cross_stock_pk_reasoning`，個股新增 `bear_case_and_rebuttal` 強制回應 `[D]` 新聞利多出貨與 OCF/NI 異常，移除各股 `rank` 改由 Python 依獨立 `quality_score` 排序；AI #3 頂層先推演 `market_comment` 再定 `recommended_total_exposure_pct`，`strategic_picks[]` 逐檔獨立算妥三階點位、TP1/SL、`rr_math_and_sizing_rationale`、`action` 與 `score`（不填 `rank`/`allocation_weight_pct`），待全部候選股算完後於最尾端 `final_ranking_and_allocation[]` 一次橫向拍板最終名次、資金權重與 `sizing_note`，並將理由字數上限放寬約 1.5 倍。<br/>3. **修復 `parse_strategic_layout_json()` 兩大逃生閥 Bug 與最終確定性重排**：補齊漏解析之 `action` 欄位、修正 `allocation_weight_pct: 0` 被 Python `or` 覆寫為均分權重之問題，支援合併 `final_ranking_and_allocation`（向後相容舊格式），將 AI #2 `bear_case_and_rebuttal` 接線傳入 AI #3 Prompt 與 `audit_rec["Bear_Case_Warning"]`，並於 `execute_v61_quality_and_strategic_pipeline()` 結尾做確定性重排（可買優先於 `WAIT_OBSERVE` ➔ 權重降冪 ➔ AI #3 尾端名次 ➔ 分數降冪）。 | `quant/fundamental_config.py`<br>`quant/alignment_ai_picker.py`<br>`tests/test_rebound_v6.py` |
| **v6.3.1** | 2026-11-24 | **兩階段《盤前實戰戰略簡報》、高出低進波段安全墊與 3 大資料層 Bug 修復**：<br/>1. **3 大資料層 Bug 修復**：`macro_context.py` `classify_macro_risk_tone()` 改採「VIX 絕對值＋單日方向」聯合判讀（恐慌急挫＋美股強彈判為 `🟢 國際恐慌急退強彈`）；`fundamental_cache.py` `_read_stock_rows()` 正規化 `stock_id` 並於 `load_public_deep_fundamental_context()` 加入缺漏財報自癒同步與近 5 日 `prices.csv` 回溯補齊，同時攔截扁平假均線（標註 `⚠️ 技術面日線快取缺失`）；`load_local_technical_context()` 統一修補大盤摘要 `189MA 資料不足`。<br/>2. **兩階段戰略管線 (`MORNING_BRIEF_STRATEGY` ➔ `MORNING_BRIEF_EXTRACT`)**：Stage 1 (`AI_MODEL_HIGH`, `_S1`) 採原則導向《投資人授權書＋第一性原理》Prompt 產出完整深度 Markdown《盤前實戰戰略書》＋文末 `## 📋 決策錨點總表`（落盤本機 `.md` 並加密進 `private/data/latest.enc`）；Stage 2 (`AI_MODEL_MID`, `_S2`, `temperature=0.0` + Vertex AI 原生 `response_schema`) 萃取結構化 JSON（含 `intraday_playbook`、`capital_efficiency_verdict`、`tp_upgrade_proposal` 與不截斷之 `next_day_memory_digest`）。<br/>3. **高出低進、帳戶資金防幻覺與 `MY_STOCK private/` 雙層閱讀**：從 `01_Account_Statement` 即時計算 `wave_realized_log` / `wave_net_breakeven_price`、新增 `RELOADED_AFTER_TRIM` 狀態、台股 ±10% 合法 Tick 漲跌停與排序價位階梯；新增非阻塞 `TaishinClient.fetch_available_cash_safe()`（支援分戶帳 API 探測與 `.env` `TAISHIN_AVAILABLE_CASH_TWD` 備援）並於晨報注入「帳戶真實資金與股票部位結構」防範 AI 將長投庫存誤判為閒置現金；`web/private/index.html` 內建純 DOM 安全 Markdown 渲染器（全走 `document.createTextNode`）提供 `📜 閱讀完整盤前戰略書` 視窗，並於個股 Drilldown Tab 1 呈現盤中多情境劇本與資金效率裁決。 | `taishin/macro_context.py`<br>`quant/fundamental_cache.py`<br>`taishin/taishin_config.py`<br>`taishin_portfolio_service.py`<br>`services/my_stock_publisher.py`<br>`web/private/index.html`<br>`tests/test_taishin_nova.py` |
| **v6.3.0** | 2026-11-23 | **MY_STOCK 私人持股總覽與早晨戰情指揮中心（Phase 1 ~ Phase 3 全階段落地，對應獨立規格書 `sasd/my_stock_sasd_v6_3_0.md`）**：<br/>1. **模式 B 端到端認證加密與雙向路徑隔離**：新增 `services/my_stock_publisher.py`（`Gzip mtime=0` + `32 KB` 隨機區塊填充 + `AES-256-GCM` + `PBKDF2 600K` + 路徑綁定 AAD）；擴充 `github_uploader.py` `sync_portal_batch(scope="public"|"private")` 硬性雙向路徑隔離，並與 `portal_publisher.py` 共用 `portal_publish.lock`（公開總部同步發布 `robots.txt` 禁止檢索 `/private/`）。`taishin_portfolio_service.py` 維持不直接引用 `github_uploader`，所有上雲流量強制經由 `my_stock_publisher.py` 加密閘道出口。<br/>2. **零外部依賴加密 SPA 與 PWA (`web/private/index.html`、`manifest.webmanifest`)**：採 Web Crypto API 衍生 `extractable: false` 之 `CryptoKey` 存於本機 `IndexedDB`（搭配嚴格 CSP、`noindex` 與防窺遮罩）；整合資金池三視角、T+2/T+1/T+0 交割三時槽、08:30 試撮價覆寫與大盤跳空滑桿 (`-5%~+5%`)、早盤掛單票匣（含底部靜態買賣總額加總）、v6.2.3 三階子彈進度與法人 VWAP/POC 多錨點尺規、近 5 日晨報 vs 盤後事實時間軸、0050 微笑曲線 SVG、機會池汰弱換股配對、盤中試算沙盤與 Lazy Load `history_pnl.enc` 復盤帳本。<br/>3. **0-Token 知行合一執行紀律引擎與排程串接**：自動比對晨報指令／觸價事實與實際對帳單成交，破線未砍隔日升格 P0 警戒並於績效頁對照 `signal_audit.db` 系統理論勝率；串接 `morning-brief`、`eval-dca-0050`、`sync-memory`（先發布後通知＋本地晨報快取 `my_stock_morning_state.json`），並新增 `gen-my-stock-secret` 與 `publish-my-stock [--dry-run] [--rotate-all]` CLI。 | `services/my_stock_publisher.py`<br>`services/github_uploader.py`<br>`services/portal_publisher.py`<br>`web/private/index.html`<br>`web/private/manifest.webmanifest`<br>`taishin_portfolio_service.py`<br>`pyproject.toml`<br>`tests/test_my_stock_publisher.py` |
| **v6.2.3** | 2026-11-23 | **台新持股連續劇記憶閉環（22:45 ➔ 08:15 ➔ `portfolio-advisor` Skill）**：<br/>1. **`05_Position_Thesis_Memory` 擴充 6 欄與既有 `OPEN` 卡無縫回補**：尾端新增 `Allocation_Weight_Pct`、`Tier1_Entry_Plan`、`Tier2_Entry_Plan`、`Tier3_Entry_Plan`、`wave_buy_log` 與 `recent_battle_log`；同日多筆零股買單自動合併為同一批（如 `已買 1 批：第1批(2026-11-18) 買 50 股 @ 788.0 元`），並對已建倉之 `OPEN` 記憶卡自動從歷史榜單與本地日線/籌碼快取回補三階計畫与日記（原 `initial_tp1/tp2/sl` 維持鎖死）。<br/>2. **雙軌滾動戰略日記 (`recent_battle_log`)**：置頂 `[YYYY-MM-DD 建倉]`，每日由 `08:15 morning-brief` (`AI_MODEL_HIGH`) 寫入 `[YYYY-MM-DD 盤前晨報]`，並由 `22:45 sync-memory` 以 0-Token 純 Python 寫入 `[YYYY-MM-DD 盤後事實]`（當日有無買賣＋收盤價/均線＋外資/投信/融資單日變化），保留近 5 個交易日（10 行）連續記憶。<br/>3. **`08:15 morning-brief` 注入近 3~5 日美股＋近 5 日大盤融資＋個股近 5 日價量籌碼與下檔大量支撐定位包**：`macro_context.py` 新增近 3~4 日美股指標連續軌跡（`recent_3d` / `trend_3d_str`）；`load_local_technical_context()` 注入 `build_market_daily_trend_block(..., days=5)`；`load_public_deep_fundamental_context()` 呼叫 `build_strategic_tech_and_chip_package(..., table_days=5)` 注入個股近 5 日價量籌碼表與下檔 `Lower Support POC #1/#2`、爆量紅 K 低點、法人 `VWAP`、RS/Beta；新增 `find_latest_pick_reselection()` 標註昨晚嚴選再度入榜之庫存股，並於 `TAISHIN_MORNING_BATTLE_PROMPT` 加入「規則 0：連續劇記憶校準與三階分批子彈導引鐵則」。 | `taishin/taishin_config.py`<br>`taishin/macro_context.py`<br>`taishin_portfolio_service.py`<br>`finmind_stock_scanner.py`<br>`quant/alignment_ai_picker.py`<br>`.agent/skills/portfolio-advisor/SKILL.md`<br>`tests/test_taishin_nova.py` |
| **v6.2.2** | 2026-11-23 | **修復大盤融資時間軸錯位 1 日 Bug、21:30 過期快取補刷與 AI #3 戰略布局防呆升級**：<br/>1. `fetch_market_margin_snapshot()` 優先改打含全市場合計與明確交易日之 TWSE/TPEx RWD 端點，新增 `_parse_tw_api_date()` 嚴格以 API 實際交易日寫入 `market_margin_history.json`，加入上市櫃公告不同步對齊防呆與官方 `margin_chg_1d_yi`；`fetch_or_load_market_regime()` 於快取融資過期時自動補刷。<br/>2. 修正 `build_strategic_tech_and_chip_package()` 破線急殺股三階低接價倒掛（強制 `現價 >= t1 > t2 > t3 > 硬停損`）、明數印出本業前瞻 EPS、`build_market_daily_trend_block()` 補齊 OTC 摘要／防腦補聲明；`fetch_global_macro_context()` 支援 `post_market` 模式標註美東收盤日並防昨日美股重複計價；AI #3 Prompt 補齊破線防禦分流、庫存共伴曝險降權、`MA3~MA17` 與「外資與投信」（防腦補自營商）。<br/>3. 新增純本地 `compute_relative_strength_and_beta()`（5/20 日超額報酬 RS ＋ 60 日 Beta）、`summarize_tdcc_multiweek_trend()`（動態 400/1000 張門檻之近 8～12 週集保大戶／10 張以下散戶／總股東人數含基準日濃縮摘要）、放寬 AI #3 權重總和為 `<= 100%` 搭配 `R/R < 1.5` / `WAIT_OBSERVE` 留現金逃生閥與極端股災熔斷（VIX > 30 或費半 < -5% 壓低至 0%～20%），修正下檔大量支撐區嚴格低於現價，並於 `analyze-alignment` / `analyze-rebound` 新增 `--dump-prompt-only` 0-Token 全真 Prompt 預覽模式。 | `finmind_stock_scanner.py`<br>`taishin/macro_context.py`<br>`quant/fundamental_config.py`<br>`quant/alignment_ai_picker.py`<br>`taishin_portfolio_service.py`<br>`tests/test_margin_features.py`<br>`tests/test_rebound_v6.py` |
| **v6.2.1** | 2026-11-19 | **Discord 選股推播單則精簡化與「先網頁、後通知」流程調整**：<br/>1. 透過 `finmind_scanner.json` 之 `discord_compact_mode: true`，將 19:00、21:30、22:00 Discord 公開選股推播瘦身為單則精簡卡片（保留總部連結、大盤水位、三批低接價／TP1／停損與玩股網直達），完整藍紅軍與淘汰明細改由戰情總部網頁呈現（私密帳務 08:15 / 13:15 / 22:45 與 `/stock_ai` 維持完整推播）。<br/>2. 調整 19:00 / 21:30 / 22:00 執行順序為先 `publish_portal_data()` 再推播 Discord，確保點擊連結即見最新資料。 | `quant/alignment_ai_picker.py`<br>`finmind_stock_scanner.py`<br>`finmind_scanner.json`<br>`tests/test_v62_step3_portal_publisher.py` |
| **v6.2.0** | 2026-11-19 | **量化戰情總部網頁、打包器與 GitHub Git Trees 單次發布 (Step 3 & Step 4)**：<br/>1. **GitHub Git Trees API 單次提交與 30 交易日清理**：`github_uploader.py` 新增 `sync_portal_batch()`，以 Blob SHA 差量上傳、自動刪除超過 30 個交易日之遠端 `data/daily/*.json`（嚴格保護 `charts/` 永久不刪）並內建 HTTP 422 衝突重試。<br/>2. **本地單一事實來源與併發鎖**：新增 `services/portal_publisher.py` 以跨平台檔案鎖從本地 `signal_audit.db` 與 `daily/*` 全量重建 `manifest.json`、`audit_summary.json` 與每日 JSON（含 19:00 `PENDING_AI` 初選狀態與 `/stock_ai` 手動查詢索引），串接 19:00/21:30/22:00 排程、`/stock_ai` 與 `publish-portal` CLI。<br/>3. **純唯讀單頁戰情總部 (`web/index.html`) 與 Discord 首行連結**：暗黑看盤介面、T+0 明日掛單／T+1+ 歷史對答案雙模式自動切換、紅燈空手橫幅、玩股網單一外部看盤連結、`cache: "no-store"` 防快取，並實作 `768px` RWD 差異化（電腦右側抽屜＋7 點尺規；手機直接開新分頁＋單欄＋3 錨點進度條）；19:00/21:30/22:00 Discord 報告首行自動附戰情總部網址。 | `web/index.html`<br>`services/portal_publisher.py`<br>`services/github_uploader.py`<br>`finmind_stock_scanner.py`<br>`quant/alignment_ai_picker.py`<br>`services/stock_ai_command.py`<br>`finmind_scanner.json`<br>`tests/test_v62_step3_portal_publisher.py` |
| **v6.2.0-phase1** | 2026-11-19 | **事後對答案引擎升級 (Step 2) ＋ 玩股網單一外部看盤與 K 線標線 (Step 1)**：<br/>1. **SQLite `signal_audit_log` 重建遷移與三階 5 日對答案**：自動備份舊庫並遷移唯一鍵至 `(signal_date, strategy_id, stock_id)`，擴充 `strategy_id`、`pick_category`（`TOP_PICK`/`WATCHLIST`/`AVOID`）、三批買點價、`tp2_price` 與期間高低價；`PULLBACK_FILL_WINDOW` 統一為 5 交易日、支援三批加權成本與 TP2 觀察（勝率維持保守 TP1 口徑），並修復 v6.1 留痕鍵名不一致 Bug 與補齊 FinMind 備援限流。<br/>2. **玩股網直達與 Plotly K 線標線**：Discord 選股推播、`/stock_ai` 按鈕與戰情室頂部統一加入唯一外部連結「玩股網技術線圖」；K 線圖自動疊加 TP1/TP2 綠線、低接支撐區藍框與硬停損紅線。 | `quant/signal_audit_service.py`<br>`quant/alignment_ai_picker.py`<br>`quant/chart_generator.py`<br>`quant/fundamental_analyzer.py`<br>`services/stock_ai_command.py`<br>`finmind_stock_scanner.py`<br>`tests/test_v62_step1_and_step2.py` |
| **v6.1.1** | 2026-11-18 | **三層級 AI 模型變數統一 (`BASE` / `MID` / `HIGH`)、反彈宏觀 Context 修復與 Vertex Batch 逾時擴充**：<br/>1. **統一三層級模型環境變數**：將分散的 7 個模型環境變數整併為 `AI_MODEL_BASE` (`gemini-flash-lite-latest`，用於 `/ai` 與產業分類)、`AI_MODEL_MID` (`gemini-3.8-flash`，用於 `/stock_ai`、`STAGE1_DIAGNOSIS`、記憶卡片提取) 與 `AI_MODEL_HIGH` (`gemini-4-argon`，用於 AI #2 選拔、AI #3 戰略布局、早報戰情)，並保留舊環境變數向後相容。<br/>2. **反彈排程與 Batch 穩定性修復**：補齊 `fetch_global_macro_context` 與 `evaluate_candidate_exposure` 匯入/邏輯接線，並將 Vertex Batch 預設逾時延長至 `7200s` (2 小時)。 | `services/ai_service.py`<br>`quant/taxonomy_service.py`<br>`quant/alignment_ai_picker.py`<br>`.env.example` |
| **v6.0.0** | 2026-11-16 | **型態 A 反彈策略 (SASD v6.0) 雙劇本引擎、三層結構錨點與全鏈路紅藍軍審計貫通**：<br/>1. **資料層 Bug 修復**：`fundamental_analyzer.py` 新增 `_normalize_monthly_revenue_pcts()` 自動還原 Google Sheets `%` 格式造成的 `mom_pct` 100 倍放大失真，並新增 `_evaluate_fcf_capex_semantics()` 實作 `STRATEGIC_CAPEX_EXPANSION`（`OCF/NI >= 90%` 且 `\|CapEx\| >= 0.8×OCF` 且營收 YoY `>= 15%` 之戰略擴產負 FCF 豁免）。<br/>2. **雙劇本掃描器與三層錨點**：`add_moving_averages()` 擴充 `K9/D9/MACD_OSC`；`classify_rebound_signal()` 納入 `189MA` 與權值股深跌特例，拆分為 **R1 (`REBOUND_TOUCH_HOLD`)** 與 **R2 (`W_BOTTOM_PULLBACK_SETUP`)**；新增 `compute_rebound_trade_setup()` 與 `_snap_to_psychological_support()` 產出三層結構錨點選單。<br/>3. **籌碼四象限修正與 100 分制預篩**：`fundamental_cache.py` 與 `build_hard_warnings()` 針對投信 5D 買超 $\ge 500$ 張且低融資或千張大戶 $\ge 70\%$ 標註為 `🛡️土洋對作/投信鎖碼護盤` 並豁免散戶接刀硬傷；`alignment_ai_picker.py` 新增 `prefilter_rebound_candidates()` 挑選 Top 12 菁英。<br/>4. **反彈全鏈路審計與 CIO 沙盤推演**：`run_rebound_pipeline()` 完整串接 `run_audit_stage(..., selection_mode="rebound")` 與 `apply_audit_to_decision(..., selection_mode="rebound")`，並升級 `_apply_portfolio_prompt_overrides()` 要求 AI 產出賣壓歸因、三層錨點分批建倉與事件 If-Then 預案。 | `finmind_stock_scanner.py`<br>`quant/alignment_ai_picker.py`<br>`quant/fundamental_analyzer.py`<br>`quant/fundamental_cache.py`<br>`tests/test_rebound_v6.py` |
| **v5.9.3** | 2026-11-16 | **紅藍軍審計 Vertex Batch 化、資料斷鏈修復與 SASD 事實校準**：<br/>1. **Pass 1 紅藍軍審計 Batch 化與去盲審**：`run_red_blue_audit()` 支援 `VERTEX_BATCH`（一檔一筆請求，預設 `get_vertex_batch_stage1_model()` 即 `gemini-3.8-flash`）與失敗自動退回即時模式；`_audit_batch()` 以 `\|` 串接 `stock_id` 防 BigQuery 千分位誤判；`run_audit_stage()` 注入 `stage1_results` 財務快照與單股審計結論並由 `run_pipeline()` 串接 `stage1_batch`。<br/>2. **百萬元單位換算修復**：`_extract_quarter_eps_and_ni()` 與 `compute_fundamental_features()` 自動將百萬元級別之 `net_income_parent` 與 `capital_stock` 乘以 `1e6` 還原為「元」，確保前瞻 EPS 與週集保大戶計算正常。<br/>3. **產業廣度樣本回退機制**：`compute_sector_breadth()` 當 `sub_industry` 樣本數 `< 3` 檔時自動回退至 `official_industry` 或 `sector_group`，消除「共 1 檔」盲區。<br/>4. **事後審計分頁更名為 `Signal_Audit_Log` 與 SASD 規格對齊**：將 `SIGNAL_AUDIT_GSHEET_TAB` 及 `finmind_scanner.json` 之 `signal_audit_gsheet_tab_name` 由 `09_Signal_Audit_Log` 改為 `Signal_Audit_Log`；全面校準本文件第 2.3、3.2、3.4、4.1、4.2、4.5 節以 100% 反映 `SHEET_SCHEMAS` 實況。 | `quant/alignment_ai_picker.py`<br>`quant/fundamental_analyzer.py`<br>`quant/taxonomy_service.py`<br>`quant/signal_audit_service.py`<br>`finmind_stock_scanner.py`<br>`finmind_scanner.json`<br>`tests/test_bq_ai_logging.py`<br>`tests/test_alignment_ai_picker.py`<br>`tests/test_fundamental_analyzer.py`<br>`tests/test_taxonomy_and_prefilter.py` |
| **v5.9.2** | 2026-11-16 | **機構級財經新聞白名單與標題殺手過濾器**：<br/>1. **國際盤總經新聞淨化**：`taishin/macro_context.py` 新增 `TRUSTED_MACRO_SOURCES` 與 `_is_trusted_macro_item()`，擴充 `_MACRO_NOISE_PATTERNS` 與 `GOOGLE_NEWS_MACRO_RSS_URL`，`fetch_macro_news_headlines()` 採 Tier-1 機構新聞優先。<br/>2. **個股新聞與法說白名單分級**：`quant/fundamental_analyzer.py` 新增 `BLACKLISTED_MEDIA_SOURCES`、`TRUSTED_TW_STOCK_MEDIA_KEYWORDS` 與 `_detect_institutional_source_tier()`，`filter_and_clean_rss()` 自動剔除農場標題並將機構級來源置頂；`fetch_free_stock_news_and_search()` 與 `fetch_earnings_call_and_outlook()` 鎖定機構級媒體檢索詞。<br/>3. **全鏈路對齊**：`quant/alignment_ai_picker.py` `run_audit_stage()` 與 `taishin_portfolio_service.py` `load_public_deep_fundamental_context()` 統一經過 `filter_and_clean_rss()` 過濾新聞源。 | `taishin/macro_context.py`<br>`quant/fundamental_analyzer.py`<br>`quant/alignment_ai_picker.py`<br>`taishin_portfolio_service.py`<br>`tests/test_fundamental_analyzer.py`<br>`tests/test_taishin_nova.py` |
| **v5.9.0 / v5.9.1** | 2026-11-12 | **全鏈路武器掛載、瑤姐主動式 AI 授權與防衝突補丁**：<br/>1. **紅藍軍審計去僵化授權 CIO**：`_enforce_post_audit_guards()` 取消硬砍 `REJECT_TRAP`，改為附加 `[量化風控備註]` 至 `conflict_resolution_reasoning` / `bear_case_flaws` 交由 Stage 2 綜合裁量；同步更新 `AUDITOR_SYSTEM_PROMPT` 第 3/5 條與 `PROMPT_TEMPLATES["portfolio_selection"]`。<br/>2. **TP1/TP2 防倒掛與紅燈豁免**：`apply_audit_to_decision()` 防止 `target_price_2 <= py_tp1`（自動順延 `+8%`）；`enforce_regime_quotas()` 於紅燈 `max_rb == 0` 時豁免保留 1 檔 `score >= 85` 之高分抗跌真龍頭；`run_rebound_pipeline()` 改採輕量 `build_quant_snapshot()` 注入。<br/>3. **晨間作戰室掛載全 9 大武器與雙核心路由**：`load_local_technical_context()` 補齊同細分產業 17MA 廣度、處置預警與 `RegimeRouter`（`regime_summary_tag`＋外資期貨淨空單）雙核心摘要；`load_public_deep_fundamental_context()` 串接 `FundamentalCacheManager`、`FundamentalAnalyzer` Phase 2 前瞻估值、TDCC 週集保大戶、日融資 K 棒效率、強制回補日曆與個股 Yahoo RSS 新聞量價反應（`excerpt_fetcher=None`）；`build_fresh_top_picks_block()` 雙池整合 `AI_Daily_Picks` 與 `Rebound_Watchlist`。 | `quant/alignment_ai_picker.py`<br>`quant/fundamental_config.py`<br>`taishin_portfolio_service.py`<br>`taishin/taishin_config.py`<br>`tests/test_taishin_nova.py`<br>`tests/test_alignment_ai_picker.py`<br>`tests/test_stage_guards.py` |
| 版本號 | 發布日期 | 重大架構演進與功能變更摘要 | 關鍵涉及檔案 |
| :--- | :--- | :--- | :--- |
| **v6.1.0** | 2026-11-17 | **三階段專職分工（「績優股選拔」與「戰略回檔低接＋雙層籌碼分配」徹底解耦）**：<br/>1. **AI #1 (`STAGE1_DIAGNOSIS`)**：移除 17MA 短線下彎對基本面體質之強制扣分，讓順勢與反彈排程完美共用單股財報快取。<br/>2. **AI #2 (`QUALITY_SELECT`)**：由 `gemini-4-argon`（Vertex Batch）擔任跨股績優股選拔官，純看基本面三率/FCF、法說未來性與法人大戶底氣（21:30 驗證業績成長真實性、22:00 進行急跌賣壓錯殺歸因），豁免大盤紅燈與短線乖離，精選出 Top 3~5 檔真績優股。<br/>3. **Python 戰略武器庫與大量支撐定位器**：快取並合併近 60 日三大法人與個股融資逐日明細，針對入選 Top 3~5 檔產出「近 20 日 OHLC+影線+成交量+五線歷史均線+KD/RSI14/MACD+法人+融資逐日對齊大表」、「三大大量支撐定位器（現價下方分價量最大支撐區 Lower Support POC #1/#2、近60日爆量紅K/長下影承接低點、投信/外資 20d/60d 買超加權成本 VWAP）」、「大盤近 10 日價量均線與大盤融資趨勢」及「隔夜美股七大指標 (`SOX/IXIC/GSPC/TSM/NVDA/VIX/TWD`)」。<br/>4. **AI #3 (`STRATEGIC_LAYOUT`)**：拆分為 21:30 順勢版與 22:00 反彈版兩套專屬戰術 Prompt，輸出「建議總持倉水位 (%) ＋ 各股資金權重 (%)」與「第 1 批(30%)/第 2 批(40%)/第 3 批(30%) 三階回檔低接掛單價」，並擴充 `AI_Daily_Picks` 與 `Rebound_Watchlist` 四個結構化欄位。 | `finmind_stock_scanner.py`<br>`quant/fundamental_cache.py`<br>`quant/fundamental_config.py`<br>`quant/alignment_ai_picker.py`<br>`tests/test_rebound_v6.py` |
| **v5.8.1** | 2026-11-12 | **追蹤股公用快取自動保鮮、深層財報單位校準與反彈減碼錨點**：<br/>1. `sync_memory()` 於寫入記憶表後針對未平倉追蹤股呼叫 `FundamentalCacheManager().check_and_sync_stock(sno)` 自動保鮮快取。<br/>2. 對齊 `SHEET_SCHEMAS` 表頭與單位換算（百萬元除以 `1e2`、缺值顯示 `N/A`），補齊 `rebound_resistance_target` 與 `TAISHIN_MORNING_BATTLE_PROMPT` 防接刀鐵則。 | `taishin_portfolio_service.py`<br>`taishin/taishin_config.py`<br>`tests/test_taishin_nova.py` |
| **v5.8.0** | 2026-11-12 | **00981A 主動式基金經理人智慧雙軌決策引擎 (`morning-brief`)**：<br/>1. 導入四維度穿透式審判架構與 `🛡️ 破線轉價值防守` / `🔄 趁彈減碼換股` 標籤系統。<br/>2. 新增 `left_side_structural_floor` 左側結構防線重定錨、`load_public_deep_fundamental_context()` 與 `build_fresh_top_picks_block()` 機會成本對照。 | `taishin_portfolio_service.py`<br>`taishin/taishin_config.py`<br>`tests/test_taishin_nova.py` |
| **v5.7.5** | 2026-11-12 | **Stage 0 Yahoo 業務摘要修復與 Stage 1 新聞實質摘要升級**：<br/>1. 修復 `fetch_yahoo_company_profile()` Regex 無法跨過 `</span></span><div class="Py(8px)...">` 導致全市場業務摘要抓空之問題，改由 `_extract_yahoo_business_summary()` 擷取並清洗內文。<br/>2. `fetch_free_stock_news_and_search()` 改以 Yahoo 股市個股 RSS（`tw.stock.yahoo.com/rss?s=<id>`）為主源，提供近 30 天依時間排序之財經報導與 MOPS 重大訊息摘要（附距今天數），僅於失敗時退回 Google News RSS（`when:30d`）並對空殼標題加註嚴禁推論警示；`filter_and_clean_rss()` 同步排除 `cmoney.tw/forum` 論壇貼文與「標題 + 來源」空殼摘要。 | `quant/taxonomy_service.py`<br>`quant/fundamental_analyzer.py`<br>`tests/test_taxonomy_and_prefilter.py`<br>`tests/test_stage_guards.py` |
| **v5.7.4** | 2026-11-12 | **修復 BigQuery 永久日誌表 Schema 型別衝突與超時截斷**：<br/>1. 修正 `save_to_permanent_logs()` 的 `LoadJobConfig` Schema，將 `created_at` 由 `STRING` 改為 `TIMESTAMP` 且全 13 欄位改為 `NULLABLE`，與線上已分區之 `discord_service.ai_prompt_logs` 結構完全一致。<br/>2. 寫入失敗時同步輸出至 `sys.stderr`，避免短命 CLI 靜默吞掉錯誤；將 `flush_bq_archives()` 預設逾時由 `15.0s` 放寬至 `45.0s`。<br/>3. 新增端到端 Sandbox 自檢腳本 `scripts/check_bq_ai_log_flow.py`。 | `services/ai_service.py`<br>`scripts/check_bq_ai_log_flow.py`<br>`tests/test_bq_ai_logging.py` |
| **v5.7.3** | 2026-11-11 | **三階段漏斗（Stage 0 ➔ Stage 1 ➔ Stage 2）Prompt 與資料流最佳實踐全面升級**：<br/>1. **Stage 0 產業定錨強化**：新增 `_is_yahoo_boilerplate()` 過濾 Yahoo 股市無效 SEO 空殼樣板字，重構互斥六大 `sector_group`，並於 `08_Stock_Taxonomy` 新增 `valuation_regime`（估值定價邏輯：景氣循環 / 穩健高息 / 成長科技 / 高本益比題材）。<br/>2. **Stage 0 ➔ Stage 1 交接與單位正規化**：於 `build_markdown_context()` 頂部注入 Stage 0 產業定錨與 Python 預先算妥之 `PE`、`PB`、`近一年現金殖利率`、`17MA 乖離率` 及 `-4% 停損參考價`（消除零捏造原則與要求 AI 心算估值之矛盾）；將表 2～表 5 原始「元」欄位統一除以 `1e8` 轉為「億元」；補齊表 6 漏列之 7 個融資融券與維持率欄位。<br/>3. **Stale Data Guard 與超漲目標價防呆解鎖**：新增 `check_revenue_staleness()` 標註落後逾 65 天之過期月營收；`sanitize_stage1_json()` 豁免「🚫 觀望避開」或超漲待拉回重估標的之目標價警告死鎖。<br/>4. **Stage 2 跨區衝突裁決與空陣列授權**：統一全階段量能門檻（`< 300 張` 低量、`> 4.0x` 天量），補齊量比連續區間（`<0.75x` / `0.75~3.0x` / `3.0~4.0x` / `>4.0x`），新增 `[B]` vs `[C]` 跨區資料衝突裁決鐵則，並顯式授權無合格標的時輸出 `"top_picks": []`。 | `quant/fundamental_config.py`<br>`quant/taxonomy_service.py`<br>`quant/fundamental_analyzer.py`<br>`quant/alignment_ai_picker.py` |
| **v5.7.2** | 2026-11-11 | **全系統 AI 呼叫 BigQuery 日誌寫入保障與短命 CLI 防護**：<br/>1. 參考 `finmind-ai-pick` 健全實作，修復短命 CLI / systemd oneshot 服務的 BigQuery 歸檔 Race Condition，實作 `flush_bq_archives()` 與 Python `atexit` 機制，確保行程退出前必定等待 BigQuery load job 完成。<br/>2. 全系統生成底層函數（`_generate_with_fallback` / `_generate_vertex_with_retry`）統一自動觸發歸檔，徹底消除直接調用 `ask_gemini` / `ask_vertex_ai` 或 `/ai` 斜線指令之漏記死角。<br/>3. `save_to_permanent_logs` 注入標準 13 欄位 Schema 嚴格鎖定（含 `custom_id`、`task_type`、`stock_id` 等），避免表格未建或類型推斷失敗。<br/>4. 全面補全 Stage 2 投組選股（Online 模式）、Pass 1 紅藍軍審計、個股診斷、產業分類、台新晨報與盤後健診之 `task_type`、時分秒 `custom_id` 與 `blocking_bq_log=True`。 | `services/ai_service.py`<br>`taishin_portfolio_service.py`<br>`quant/alignment_ai_picker.py`<br>`quant/fundamental_analyzer.py`<br>`quant/taxonomy_service.py` |
| **v5.7.0** | 2026-11-09 | 1. **Phase 3 台股微結構過濾與除權息補償**：強制 20 日成交金額中位數 $\ge 5,000$ 萬護欄（`passes_liquidity_median_guard`）、注意／處置過熱預警（`evaluate_disposition_risk`）與除權息前複權回溯補償（`compensate_ex_dividend_gaps`）。<br/>2. **三層籌碼微結構與同族群資金共振度**：停資券日曆窗口、週集保大戶底氣（`evaluate_weekly_tdcc_anchor`）、日融資 K 線實體效率四象限（`classify_daily_margin_efficiency`）與同細分產業站上 17MA 廣度（`compute_sector_breadth`）。<br/>3. **加權＋櫃買（OTC）雙核心路由（`RegimeRouter`）**：結合櫃買 MA20 斜率與外資台指期淨空單變化動態控管右側突破與 Style B 低接配額。<br/>4. **無未來函數事後審計閉環（`quant/signal_audit_service.py`）**：SQLite `data/signal_audit.db` 與 `Signal_Audit_Log` 同步，嚴守 `Open_{T+1} + 0.5%` 摩擦成本、停損優先悲觀認定與 `REJECT_TRAP` 錯殺率追蹤，週五自動推播 `Weekly Quantitative Audit Summary`。<br/>5. **Phase 1~3 全鏈路貫通**：Vertex Structured Output `response_schema`、`AI_Daily_Picks` 與 `05_Position_Thesis_Memory` 同步擴充 9 個確定性審計欄。 | `finmind_stock_scanner.py`<br>`finmind_scanner.json`<br>`taishin/macro_context.py`<br>`quant/taxonomy_service.py`<br>`quant/signal_audit_service.py`<br>`quant/alignment_ai_picker.py`<br>`quant/fundamental_analyzer.py`<br>`quant/fundamental_config.py`<br>`taishin/taishin_config.py`<br>`taishin_portfolio_service.py`<br>`services/ai_service.py` |
| **v5.6.0** | 2026-11-05 | 1. **Phase 1 AI 紅藍軍審計**：自回歸防偏誤 Schema、有罪推定 Prompt、Zero-Pick Veto。<br/>2. **算術歸 Python**：ATR / 量 POC / 追價上限 / 硬停損 / TP1 / 風報比確定性計算。<br/>3. **庫存曝險耦合**：同產業上限與 60 日報酬相關係數攔截。<br/>4. **新聞量價反應綁定**：辨識利多出貨。<br/>5. **Phase 2 無盲點基本面特徵工程與事件驅動快取**：三層防呆真實流通股數還原（`|EPS| >= 0.25`）、含農曆春節豁免之右側營收動能與 QTD Run-Rate、本業前瞻 EPS 與同產業中位數 PE 對齊、三率變動語意標籤（含殺價搶單警訊）與每月 5 日起營收開獎窗口 Event-Driven Cache Bypass（含 6 小時冷卻保護）。 | `quant/alignment_ai_picker.py`<br>`quant/fundamental_analyzer.py`<br>`quant/fundamental_config.py`<br>`quant/fundamental_cache.py`<br>`quant/taxonomy_service.py`<br>`finmind_stock_scanner.py`<br>`taishin_portfolio_service.py` |
| **v5.5.0** | 2026-11-04 | 1. **大盤與個股融資籌碼風控整合**：串接 TWSE/TPEx 官方免費 OpenAPI 取得大盤融資（`fetch_market_margin_snapshot`），升級 `evaluate_market_regime` 辨識「散戶凹單未洗清」與「融資斷頭宣洩」並動態給出建議總持倉上限 (`recommended_max_exposure_pct`)。<br/>2. **07_Chip_Summary 融資擴充**：串接 FinMind `TaiwanStockMarginPurchaseShortSale` 實作估算融資維持率 (`est_margin_maint_pct`) 與「資法人對作四象限標籤 (`chip_quadrant_tag`)」，賦能 Stage 0 硬性排雷與 Stage 1/2 Prompt。<br/>3. **全專案硬編碼時間字串徹底解耦**：移除所有程式碼、Docstring、Prompt 與報表標題之寫死排程時間，統一由本規格書第 2.4 節與 `systemd` 控制。<br/>4. **0050 DCA 恐慌殺融資加碼**：當大盤融資單日暴減 $\le -40$ 億或 5 日累計暴減 $\le -90$ 億時自動提高定投評分與加碼倍數。 | `finmind_stock_scanner.py`<br>`quant/fundamental_cache.py`<br>`quant/fundamental_config.py`<br>`quant/fundamental_analyzer.py`<br>`quant/alignment_ai_picker.py`<br>`services/ai_service.py`<br>`taishin_portfolio_service.py`<br>`taishin/taishin_config.py` |
| **v5.4.0** | 2026-11-04 | 1. **Vertex AI Batch 改用 BigQuery 交換媒介**：每批獨立 `input_{seq}` / `predictions_{seq}` 暫存表（`vertex_batch_staging`，5 天自動到期），移除 GCS 依賴。<br/>2. **AI 日誌集中化**：Batch 與 Online Gemini 呼叫皆以免費 `load_table_from_json` 寫入 `discord_service.ai_prompt_logs`（失敗只記 Warning，不中斷主流程）。 | `services/ai_service.py`<br>`quant/alignment_ai_picker.py`<br>`quant/fundamental_analyzer.py`<br>`taishin_portfolio_service.py`<br>`services/stock_ai_command.py` |
| **v5.3.0** | 2026-11-03 | 1. **導入 Vertex AI Batch API 離線批次架構**：將 20:50 反彈與 21:00 順勢選股改為打包 JSONL 上傳 GCS 非同步推論，並將 `fundamental_analyzer.py` 拆分為 `prepare_diagnosis_context()` 與 `finalize_diagnosis_from_ai()`。<br/>2. **全面整合 189MA 長天期均線**：大盤紅綠燈快取 (`evaluate_market_regime`) 與台新持股表 (`02_Portfolio_Holdings`)、AI 晨報/健診 Prompt 全面補齊 `MA189`。 | `services/ai_service.py`<br>`quant/fundamental_analyzer.py`<br>`quant/alignment_ai_picker.py`<br>`finmind_stock_scanner.py`<br>`taishin_portfolio_service.py` |
| **v5.2.x** | 2026-10 | 1. **台新開盤作戰晨報與建倉記憶庫上線**：新增 `05_Position_Thesis_Memory`，實作「風格 B（TP1 調節 50% + 單向棘輪移動停利）」。<br/>2. **整合隔夜美股總經 (`macro_context.py`)**：盤前自動抓取費半、TSM ADR、NVDA、VIX、匯率判定 `RISK_ON / NEUTRAL / RISK_OFF`。 | `taishin_portfolio_service.py`<br>`taishin/macro_context.py`<br>`taishin/taishin_config.py` |
| **v5.1.x** | 2026-09 | 1. **次產業專屬財報規則 (`SubSectorRules`) 與兩階段 Pre-filter (`StageGuards`)**：解決不同產業財報標準差異，並在呼叫 AI 前攔截流動性不足與財務硬傷股。<br/>2. **擴充型態 A 跌深反彈選股 (`finmind-rebound-ai.timer`)**。 | `quant/taxonomy_service.py`<br>`quant/fundamental_config.py`<br>`quant/alignment_ai_picker.py` |
| **v5.0.x** | 2026-08 | 1. **Google Sheets 12 分頁基本面智慧快取架構**：整合損益表、資產負債表、現金流量表（FCF、CCC、合約負債）與雙層 Gemini 真實性檢驗（Reality Check）。<br/>2. **台新證券 Nova API 帳務與 0050 智慧定投串接**。 | `quant/fundamental_cache.py`<br>`taishin/taishin_client.py` |
| **v4.x** | 2026-06 ~ 07 | 1. 建立 FinMind 台股技術面（17/45/117MA）與法人籌碼自動掃描。<br/>2. 實作 Plotly 互動式看盤戰情室並自動發布至 GitHub Pages。<br/>3. 完成 GCP Compute Engine `systemd` 服務常駐與 Open-Meteo 氣象推播。 | `finmind_stock_scanner.py`<br>`quant/chart_generator.py`<br>`services/github_uploader.py` |

## Phase 1 ~ Phase 3 完整閉環總覽（v5.7.0）
- **規格文件**：Phase 1 (`gemini-code-1793865428763.md`)、Phase 2 (`gemini-code-1793867722705.md`)、Phase 3 (`gemini-code-1794215693400.md`)。
- **端到端實盤資料流**：
  1. **19:00 盤後掃描 (`scan-all`)**：`RegimeRouter`（加權 + 櫃買 OTC + 外資台指期）產出 `regime_quota` → `finmind_stock_scanner.py` 執行 20 日成交金額中位數護欄（$\ge 5,000$ 萬）與除權息前複權補償 → 盤後自動觸發 `run_signal_audit_backfill()` 回填 `data/signal_audit.db` 之 T+1~T+10 實盤悲觀路徑並同步至 Google Sheets `Signal_Audit_Log`。
  2. **21:30 AI 嚴選 (`analyze-alignment`)**：Event-Driven Cache Bypass（每月 5 日起營收開獎窗口）→ Phase 2 無盲點基本面特徵（三層安全股數、春節豁免營收動能、本業前瞻 EPS × 橫斷面同業中位數 PE、三率語意標籤）→ Phase 3 微結構（除權息前複權 POC/ATR、處置過熱預警、停資券日曆＋週集保大戶底氣＋日融資 K 線效率、同細分產業 `SectorBreadth`）+ 台新庫存相關係數曝險 + 近 5 交易日新聞量價對齊 → Pass 1 紅藍軍審計（Vertex Structured Output `BatchAuditResponse`）→ Python 後置輕量風控標註與配額調控（`enforce_regime_quotas`）→ 全數留痕 `signal_audit.db`、寫入 `AI_Daily_Picks`（含 9 個確定性審計欄）並同步 `Signal_Audit_Log`（每週五盤後自動附加 `Weekly Quantitative Audit Summary` 推播）。
  3. **22:45 建倉記憶歸因 (`sync-memory`)**：自動由 `AI_Daily_Picks` 繼承 Python 確定性硬停損、TP1 與 9 個紅藍軍審計欄位寫入 `05_Position_Thesis_Memory`，銜接隔日 08:15 開盤作戰晨報。
