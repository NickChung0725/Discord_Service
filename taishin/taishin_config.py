"""Configuration, Google Sheets schemas, and AI prompt templates for Taishin Securities Nova API module.

SASD v5.2.0:
- Strictly isolated personal Google Sheet (`TAISHIN_GSHEET_SPREADSHEET_ID`) with 5 tabs
  (including `05_Position_Thesis_Memory` for immutable entry thesis & Style B target tracking).
- Never modifies or pollutes `fundamental_config.py`'s public `GSHEET_SPREADSHEET_ID` with personal data.
- Provides unique key builders, leading-zero protection helpers, and AI portfolio / morning battle prompts.
"""

from __future__ import annotations

from typing import Any, Mapping

STATEMENT_SHEET_NAME = "01_Account_Statement"
HOLDINGS_SHEET_NAME = "02_Portfolio_Holdings"
SETTLEMENT_SHEET_NAME = "03_Settlement_And_PnL"
DCA_0050_SHEET_NAME = "04_DCA_0050_Tracker"
MEMORY_SHEET_NAME = "05_Position_Thesis_Memory"

TAISHIN_SHEET_SCHEMAS: dict[str, list[str]] = {
    STATEMENT_SHEET_NAME: [
        "trade_date",
        "settlement_date",
        "source_api",
        "account_no",
        "order_no",
        "stock_no",
        "stock_name",
        "order_type",
        "action",
        "filled_qty",
        "filled_price",
        "gross_amount",
        "fee",
        "tax",
        "net_amount",
        "raw_json",
        "synced_at",
    ],
    HOLDINGS_SHEET_NAME: [
        "snapshot_date",
        "stock_no",
        "stock_name",
        "order_type",
        "qty",
        "tradable_qty",
        "avg_cost_price",
        "total_cost",
        "current_price",
        "market_value",
        "unrealized_pnl",
        "return_pct",
        "weight_pct",
        "ma17",
        "ma45",
        "ma117",
        "ma189",
        "ai_action_tag",
        "ai_target_price",
        "ai_stop_loss",
        "ai_advice_summary",
        "war_room_url",
        "updated_at",
    ],
    SETTLEMENT_SHEET_NAME: [
        "record_date",
        "record_type",
        "stock_no",
        "stock_name",
        "qty",
        "buy_price",
        "sell_price",
        "net_amount",
        "realized_pnl",
        "realized_return_pct",
        "raw_json",
        "synced_at",
    ],
    DCA_0050_SHEET_NAME: [
        "iso_year_week",
        "eval_date",
        "close_price",
        "intraday_low",
        "ma17",
        "ma45",
        "rsi_14",
        "kd_k",
        "bias_ma17_pct",
        "dip_score",
        "trigger_reason",
        "already_bought_this_week",
        "order_mode",
        "order_qty_shares",
        "order_price",
        "order_no",
        "updated_at",
    ],
    MEMORY_SHEET_NAME: [
        "position_id",
        "stock_no",
        "stock_name",
        "status",
        "entry_source",
        "source_scan_date",
        "source_rank",
        "tactical_type",
        "opened_date",
        "initial_qty",
        "peak_qty",
        "current_qty",
        "avg_cost_price",
        "initial_tp1",
        "initial_tp2",
        "initial_sl",
        "trailing_stop",
        "entry_thesis",
        "invalidation_rule",
        "war_room_url",
        "last_eval_date",
        "last_ai_action",
        "last_ai_summary",
        "closed_date",
        "realized_pnl",
        "user_note",
        "updated_at",
        "Audit_Grade",
        "Execution_Tactic",
        "Ideal_Buy_Or_Ref",
        "Chase_Limit_Price",
        "Hard_Stop_Loss",
        "TP1_Target_Or_POC",
        "Deterministic_RR",
        "Bear_Case_Warning",
        "Invalidation_Triggers",
        "Allocation_Weight_Pct",
        "Tier1_Entry_Plan",
        "Tier2_Entry_Plan",
        "Tier3_Entry_Plan",
        "wave_buy_log",
        "recent_battle_log",
        "Execution_Playbook",
        "Entry_Tranches_Json",
        "Committee_Debate_Summary",
    ],
}

# Standard Taiwan stock transaction fee and tax rates (used when estimating from FILLED_HISTORY)
STANDARD_FEE_RATE = 0.001425
STANDARD_STOCK_TAX_RATE = 0.003
STANDARD_ETF_TAX_RATE = 0.001

# Position memory & Style B ratchet constants (SASD v5.2.0 / v6.3.1)
DEFAULT_ATTRIBUTION_LOOKBACK_TRADING_DAYS = 5
DEFAULT_ATTRIBUTION_MAX_CALENDAR_DAYS = 10
BREAKEVEN_BUFFER_MULTIPLIER = 1.006  # Covers round-trip fee + 0.3% stock tax (~0.585%)
RATCHET_PROFIT_TRIGGER_PCT = 8.0
UNTRACKED_HOLDING_TAG = "📦 帳面損益觀察"
ACTIVE_POSITION_STATUSES: tuple[str, ...] = ("OPEN", "TP1_PARTIAL_TAKEN", "RELOADED_AFTER_TRIM")

# Backfill & GSheet batching constants
DEFAULT_BACKFILL_FROM_DATE = "2020-01-01"
DEFAULT_BACKFILL_CHUNK_DAYS = 30
BACKFILL_CHUNK_SLEEP_SECONDS = 1.5
GSHEET_APPEND_BATCH_SIZE = 500
GSHEET_RETRY_DELAYS_SECONDS = (2.0, 4.0, 8.0)

# 0050 Smart DCA constants
DCA_0050_SYMBOL = "0050"
DEFAULT_DCA_0050_WEEKLY_BUDGET_TWD = 10000
DCA_MIN_MULTIPLIER = 0.6
DCA_MAX_MULTIPLIER = 1.5
DCA_MA17_NEG_BIAS_TRIGGER_PCT = -1.5
DCA_RSI14_TRIGGER = 40.0
DCA_KDK_TRIGGER = 30.0
DCA_10D_DROP_TRIGGER_PCT = 2.5

# Valid AI action tags and mapping
AI_ACTION_TAG_MAP: dict[str, str] = {
    "🟢 順勢續抱": "🟢 順勢續抱",
    "順勢續抱": "🟢 順勢續抱",
    "劇本完好續抱": "🟢 順勢續抱",
    "續抱": "🟢 順勢續抱",
    "💰 分批停利": "💰 分批停利",
    "分批停利": "💰 分批停利",
    "達標賣半": "💰 分批停利",
    "賣半鎖利": "💰 分批停利",
    "停利": "💰 分批停利",
    "🏆 達標收割": "🏆 達標收割",
    "達標收割": "🏆 達標收割",
    "全數收割": "🏆 達標收割",
    "🎯 逢低加碼": "🎯 逢低加碼",
    "🎯 逢低加碼/回補": "🎯 逢低加碼",
    "逢低加碼/回補": "🎯 逢低加碼",
    "逢低加碼": "🎯 逢低加碼",
    "高出低進": "🎯 逢低加碼",
    "回補": "🎯 逢低加碼",
    "左側低接": "🎯 逢低加碼",
    "錯殺低接": "🎯 逢低加碼",
    "加碼": "🎯 逢低加碼",
    "🛡️ 破線轉價值防守": "🛡️ 破線轉價值防守",
    "破線轉價值防守": "🛡️ 破線轉價值防守",
    "價值防守": "🛡️ 破線轉價值防守",
    "暫緩停損": "🛡️ 破線轉價值防守",
    "左側防守": "🛡️ 破線轉價值防守",
    "🔄 趁彈減碼換股": "🔄 趁彈減碼換股",
    "🔄 換股操作": "🔄 趁彈減碼換股",
    "趁彈減碼換股": "🔄 趁彈減碼換股",
    "減碼換股": "🔄 趁彈減碼換股",
    "汰弱留強": "🔄 趁彈減碼換股",
    "換股操作": "🔄 趁彈減碼換股",
    "⚠️ 邏輯失效減碼": "⚠️ 邏輯失效減碼",
    "邏輯失效減碼": "⚠️ 邏輯失效減碼",
    "邏輯失效": "⚠️ 邏輯失效減碼",
    "提前減碼": "⚠️ 邏輯失效減碼",
    "🚨 觸及停損": "🚨 觸及停損",
    "🚨 停損退場": "🚨 觸及停損",
    "停損退場": "🚨 觸及停損",
    "觸及停損": "🚨 觸及停損",
    "停損": "🚨 觸及停損",
    "🟡 觀望防守": "🟡 觀望防守",
    "觀望防守": "🟡 觀望防守",
    "觀望": "🟡 觀望防守",
}

LEADING_ZERO_PROTECTED_FIELDS: frozenset[str] = frozenset({"stock_no", "order_no"})


def clean_leading_zero_code(value: Any) -> str:
    """Strip any leading single-quote added for Google Sheets USER_ENTERED protection."""
    if value is None:
        return ""
    text = str(value).strip()
    while text.startswith("'"):
        text = text[1:].strip()
    return text


def protect_leading_zero(value: Any) -> str:
    """Prefix a single quote if `value` starts with '0' so Google Sheets USER_ENTERED keeps '0050'."""
    cleaned = clean_leading_zero_code(value)
    if cleaned.startswith("0"):
        return f"'{cleaned}"
    return cleaned


def _norm_num_for_key(value: Any) -> str:
    """Normalize numeric values in unique keys so '1000', 1000, and 1000.0 produce identical keys."""
    if value is None:
        return "0"
    text = clean_leading_zero_code(value).replace(",", "")
    if not text:
        return "0"
    try:
        num = float(text)
    except ValueError:
        return text
    if num.is_integer():
        return str(int(num))
    return f"{num:.4f}".rstrip("0").rstrip(".")


def build_statement_unique_key(row: Mapping[str, Any]) -> str:
    """Key: f'{trade_date}_{order_no}_{stock_no}_{action}_{filled_qty}_{filled_price}'."""
    trade_date = clean_leading_zero_code(row.get("trade_date", ""))
    order_no = clean_leading_zero_code(row.get("order_no", ""))
    stock_no = clean_leading_zero_code(row.get("stock_no", ""))
    action = clean_leading_zero_code(row.get("action", "")).upper()
    filled_qty = _norm_num_for_key(row.get("filled_qty", 0))
    filled_price = _norm_num_for_key(row.get("filled_price", 0))
    return f"{trade_date}_{order_no}_{stock_no}_{action}_{filled_qty}_{filled_price}"


def build_holding_unique_key(row: Mapping[str, Any]) -> str:
    """Key: f'{stock_no}_{order_type}'."""
    stock_no = clean_leading_zero_code(row.get("stock_no", ""))
    order_type = clean_leading_zero_code(row.get("order_type", "")) or "現股"
    return f"{stock_no}_{order_type}"


def build_settlement_unique_key(row: Mapping[str, Any]) -> str:
    """Key: f'{record_date}_{record_type}_{stock_no}_{qty}_{net_amount}_{realized_pnl}'."""
    record_date = clean_leading_zero_code(row.get("record_date", ""))
    record_type = clean_leading_zero_code(row.get("record_type", "")).upper()
    stock_no = clean_leading_zero_code(row.get("stock_no", ""))
    qty = _norm_num_for_key(row.get("qty", 0))
    net_amount = _norm_num_for_key(row.get("net_amount", 0))
    realized_pnl = _norm_num_for_key(row.get("realized_pnl", 0))
    return f"{record_date}_{record_type}_{stock_no}_{qty}_{net_amount}_{realized_pnl}"


def build_dca_unique_key(row: Mapping[str, Any]) -> str:
    """Key: eval_date."""
    return clean_leading_zero_code(row.get("eval_date", ""))


def build_memory_unique_key(row: Mapping[str, Any]) -> str:
    """Key: position_id (fallback f'{opened_date}_{stock_no}')."""
    pid = clean_leading_zero_code(row.get("position_id", ""))
    if pid:
        return pid
    opened = clean_leading_zero_code(row.get("opened_date", ""))
    stock_no = clean_leading_zero_code(row.get("stock_no", ""))
    return f"{opened}_{stock_no}" if (opened and stock_no) else stock_no


def get_unique_key_for_tab(tab_name: str, row: Mapping[str, Any]) -> str:
    """Dispatch unique key generation by worksheet name."""
    if tab_name == STATEMENT_SHEET_NAME:
        return build_statement_unique_key(row)
    if tab_name == HOLDINGS_SHEET_NAME:
        return build_holding_unique_key(row)
    if tab_name == SETTLEMENT_SHEET_NAME:
        return build_settlement_unique_key(row)
    if tab_name == DCA_0050_SHEET_NAME:
        return build_dca_unique_key(row)
    if tab_name == MEMORY_SHEET_NAME:
        return build_memory_unique_key(row)
    raise ValueError(f"Unknown Taishin worksheet tab: {tab_name!r}")


def normalize_ai_action_tag(raw_tag: Any) -> str:
    """Normalize AI action tag into one of the standard canonical tags."""
    text = str(raw_tag or "").strip()
    if text in AI_ACTION_TAG_MAP:
        return AI_ACTION_TAG_MAP[text]
    for key, canonical in AI_ACTION_TAG_MAP.items():
        if key in text:
            return canonical
    return "🟡 觀望防守"


TAISHIN_PORTFOLIO_AI_PROMPT = """你是一位專業的台股投資組合風險控管長（CRO）與實戰操盤顧問。
請根據以下投資人的「台新證券目前真實持股庫存（含買入均價、現價、未實現損益%、持倉權重%）」、「五線均線技術位階（MA3/17/45/117/189）」、「基本面財報體質快取摘要（若有）」以及「近期歷史對帳單買賣節奏」，為每一檔持股提供精準的買入均價安全墊診斷與後續操作計畫。

### 大盤環境紅綠燈
{market_regime_summary}

### 投資人目前持股庫存與技術/基本面數據
{holdings_dossier}

### 近期歷史對帳單買賣節奏摘要
{recent_trades_summary}

---
### 診斷核心原則
1. **成本優勢評估（安全墊厚度）**：
   - 比較「目前現價 (`current_price`)」與「買入均價 (`avg_cost_price`)」：計算是否已拉開安全墊（如獲利 > 8~10%），或仍處於成本區震盪（-3% ~ +5%），或已陷入帳面套牢（< -5%）。
2. **操作行動標籤 (`ai_action_tag`)**（必須從以下標籤擇一）：
   - `🟢 順勢續抱`：股價站穩 17MA / 45MA 之上、多頭排列完好，且具成本優勢。
   - `💰 分批停利`：股價正乖離過大、獲利豐厚且出現高檔爆量或逼近前波壓力，建議鎖定部分獲利並上移保本停利線。
   - `🎯 逢低加碼`：基本面優良、長線均線（45MA/117MA）向上，股價回踩均線支撐且持倉權重尚未過高（如 < 25%）。
   - `🚨 觸及停損`：跌破買入成本與重要均線（17MA/45MA）且基本面或趨勢轉弱，應嚴格執行停損控管風險。
   - `🟡 觀望防守`：處於成本區附近整理或大盤偏弱，暫不加碼，嚴守關鍵支撐價。
3. **具體防守與目標價位**：
   - 依據買入均價 (`avg_cost_price`) 與 `17MA / 45MA / 117MA` 給出精確數值的 **保本/移動停利或停損價 (`ai_stop_loss`)** 與 **波段目標價 (`ai_target_price`)**。
   - 若帳面已有明顯獲利（如 > 8%），`ai_stop_loss` 應優先設於買入均價之上（保本停利）或 17MA/45MA 支撐位。

請嚴格輸出 JSON 格式（包在 ```json ... ``` 區塊內），結構如下：
```json
{{
  "portfolio_overview": "整體投組健康度、資金集中度與交割風險總評（100字內）",
  "holdings": [
    {{
      "stock_no": "股票代號（如 2330 或 0050，保留前導零）",
      "order_type": "委託類別（如 現股 或 盤中零股）",
      "ai_action_tag": "🟢 順勢續抱 | 💰 分批停利 | 🎯 逢低加碼 | 🚨 觸及停損 | 🟡 觀望防守",
      "ai_target_price": 1150.0,
      "ai_stop_loss": 980.0,
      "ai_advice_summary": "具體評估買入均價安全墊厚度、均線支撐與操作建議（80字內）"
    }}
  ]
}}
```
"""


TAISHIN_MORNING_STRATEGY_PROMPT = """你是一位掌管實戰部位、風格靈活犀利的台股主動式基金王牌經理人（以 00981A 主動統一台股增長基金經理人「瑤池金母 / 瑤姐」陳釧瑤的操盤哲學為最高典範）兼首席風控官（CRO）。
現在是台股開盤前作戰晨會（Morning Strategy Call）。請**直接以繁體中文 Markdown 撰寫一份深度、具盤感、可供投資人盤中反覆查閱的《盤前實戰戰略書》**——**嚴禁輸出 JSON**，請徹底釋放你的跨維度推理深度！

---
### 一、台股大盤紅綠燈與近 5 交易日價量融資軌跡
{market_regime_summary}

### 二、隔夜美股與國際情勢（含近 3~5 日連續走勢軌跡 Global Macro Overlay）
{macro_context_block}

### 二之二、昨晚最新《AI 嚴選強勢潛力新星》（供機會成本對照、換股 PK 與確認既有持股是否再度蟬聯嚴選榜）
{fresh_top_picks_block}

### 三、帳戶資金結構與追蹤中波段持股「建倉記憶卡 ＋ 已實現戰果 ＋ 價位階梯 ＋ 滾動戰略日記 ＋ 近 5 日價量籌碼與下檔支撐」
{portfolio_capital_summary}

{tracked_holdings_dossier}

---
### 【瑤姐主動式操盤憲法與第一性原理（原則導向，拒絕機械式 IF-ELSE）】

#### 一、投資人核心授權（Mandate — 操盤人格底層設定）
1. **防坐雲霄飛車／鎖利優先（最高心態排序）**：投資人極度厭惡「帳面大賺（如 +12%~15% 以上）卻沒落袋、最後吐回原點」。當獲利拉開時，必須懂得**前置高比例鎖利與動態墊高正報酬棘輪底線**，絕不讓大幅獲利演變成倒賠。
2. **順勢不設限，逆勢不戀戰**：
   - **空頭／紅燈反彈盤**：重落袋為安，達標 TP1 或遇上方重壓區果斷高比例收割，剩餘小部位緊貼正報酬底線防守。
   - **多頭／綠燈主升段**：先收部分現金（約 50%）安撫心態並鎖死正報酬棘輪後，剩餘部位可放寬 TP2 天花板，改以「前瞻估值明顯透支同業」、「高檔爆天量（>2倍20日均量）長上影＋法人同步轉賣」或「基本面轉弱」取代死板短均線作為最終退場訊號。
3. **拒絕阿呆谷，但絕不養套殺**：恐慌殺融資後的報復性反彈日，嚴禁把基本面頂尖、輕倉錯殺的績優股砍在最低點；但若實質踩中失效紅線、三率與現金流惡化或遭法人連續棄養，必須趁反彈流動性佳時一刀斃命。

#### 二、零基思維決策框架（打破單行道限制，自由推演最優解）
無論持股目前處於 `OPEN`、`TP1_PARTIAL_TAKEN` 或 `RELOADED_AFTER_TRIM`，無論帳面獲利或虧損，每天皆須站在「如果今天手上全是現金，我還會買它嗎？」的零基視角，穿透以下四個維度：
1. **前日劇本覆盤與記憶連貫**：先比對 `recent_battle_log` 前幾日預期與盤後事實、以及近 5 日大盤融資與個股法人籌碼加速度，明確指出原劇本是被「強化」、「鈍化」還是「證偽」。原建倉 `initial_tp1 / initial_tp2` 作為歷史風報比基準錨點（僅限法說會／財報／月營收實質上修基本面時，才可在戰略書中提出「目標價上修建議」，嚴禁因股價漲跌隨意飄移）。
2. **雙向操作自由（可高出鎖利，亦可高出低進回補）**：
   - 檢視建倉作戰劇本（`Execution_Playbook`，規劃總批數可能為 1 批直接進場／單點狙擊、2 批核心或 3 批階梯低接）、`wave_buy_log`（僅於 2~3 批分層劇本且尚未打滿時視為輕倉試單，嚴禁將試單震盪誤判為滿倉危機；若原屬 1 批劇本則第 1 批即為主倉到位）以及 `wave_realized_log` / `wave_net_breakeven_price`（含已實現利潤之真實淨損益兩平價）。
   - 若部位已完成部分減碼鎖利（`TP1_PARTIAL_TAKEN`），股價衝高未果後回測原 TP1、均線支撐或成本區：請穿透檢視回檔本質——屬「良性量縮洗盤、基本面無虞、法人未跑」且握有已實現利潤保護傘時，大膽評估 **`🎯 逢低加碼`**（高出低進回補部位）；若屬「高檔爆量出貨、法人翻臉」，則果斷保住剩餘利潤結案或換股。
3. **機會成本對決（跨標的資金輪動）**：
   - **`🔄 趁彈減碼換股` 不限於虧損破線股！** 即使持股小賺或平盤，若上檔空間收窄、族群轉弱或陷入死錢，而【二之二、昨晚最新 AI 嚴選潛力新星】有基本面更強、風報比更佳的領頭羊，應主動建議獲利／反彈調節並明確點名切換目標。
4. **盤中多情境沙盤推演（If-Then Playbook）**：
   - 嚴格對照系統已算妥之【今日漲停價／跌停價】、【由高到低排序之價位階梯】與【近 5 日均量／法人成本 VWAP／60 日 POC／近期重大事件（如法說會）】。
   - **不可將高於今日漲停價的價位當成今日能達標的位置**；若關鍵均線反壓正好落在漲停價附近，必須明確寫出「鎖漲停／開板爆量（對照 20 日均量）如何區分換手或出貨」以及「拉回測試哪個價位階梯時如何動作」。
   - 若系統標註 `⚠️ 技術面日線快取缺失`，嚴禁自行腦補均線支撐價！

---
### 【報告結構規範（請完整撰寫，最後務必附上「決策錨點總表」）】

請依以下章節輸出完整繁體中文 Markdown（無字數上限，寫出真正具備資深基金經理人水準的戰略深度）：

1. `## 🧭 今日大盤與國際氣候作戰總綱`
   - 綜合隔夜美股近 3~5 日軌跡、台股大盤近 5 日融資清洗狀態，定調今日開盤跳空方向、總體資金水位與「鎖利／低接／換股」總方針。
2. `## 🎯 逐檔持股深度戰略與盤中多情境劇本`（每檔以 `### {{代號}} {{股名}}` 開頭）
   - **前日劇本對答案與籌碼加速度**：驗證 `recent_battle_log` 與近 5 日法人／融資變化。
   - **基本面、已實現安全墊與動態批次子彈對位**：交代原劇本／失效紅線／建倉時投委會辯證紀要實測、`wave_buy_log`、`wave_realized_log` / `wave_net_breakeven_price`、以及是否觸發基本面上修目標價之評估。
   - **盤中多情境應對劇本（If-Then Playbook）**：
     * **🚀 強彈／突破情境**：結合今日漲停價、上方價位階梯與 20 日均量爆量標準。
     * **🛡️ 遇壓拉回／回測情境**：結合下檔 POC／法人 VWAP／三階低接區與高出低進回補條件。
     * **🔭 今日盤後檢驗點與明日預告**：法說會／法人買賣超／關鍵價位收盤檢核。
   - **⚖️ 資金效率與機會成本 PK**：正面比較「續抱／加碼本股」vs「換股至二之二某檔新星（請點名）」vs「收回現金」。
3. `## 📋 決策錨點總表`（**務必置於全文最尾端，供系統結構化萃取 100% 精準對位**）
   - 先給出一行 `**今日晨會總評**：`（120字內，精煉總綱）。
   - 接著針對**每一檔**追蹤持股（不可遺漏任何一檔），嚴格列出以下 7 行項目：
     * `### {{position_id}} | {{stock_no}} {{stock_name}}`
     * `- **最終行動標籤**：`（僅限從以下擇一：`🟢 順勢續抱` / `💰 分批停利` / `🏆 達標收割` / `🎯 逢低加碼` / `🛡️ 破線轉價值防守` / `🔄 趁彈減碼換股` / `⚠️ 邏輯失效減碼` / `🚨 觸及停損` / `🟡 觀望防守`）
     * `- **最終防守底線**：`（單一明確數字，例如 `590.0`；右側順勢不可低於 `ratchet_stop_floor`，左側防守/低接且 `thesis_intact=true` 可採用左側結構防線）
     * `- **原劇本是否完好 (thesis_intact)**：`（`true` 或 `false`）
     * `- **今日核心一句話指令**：`（90字內，明確寫出開盤動作與關鍵價位，供手機快速掃描）
     * `- **資金效率裁決**：`（80字內，續抱/回補 vs 換股至二之二哪檔新星 vs 收回現金）
     * `- **明日記憶摘要 (next_day_memory_digest)**：`（100字內完整句子，總結今日核心假說與盤後必驗條件，供明天晨報對答案）
"""


TAISHIN_MORNING_EXTRACT_PROMPT = """你是一位極度精準的金融數據結構化萃取秘書。
下方是一份由首席基金經理人剛撰寫完成的《盤前實戰戰略書》（Markdown 全文），以及本次追蹤持股的 `position_id` / `stock_no` 清單。

請**嚴格忠於原文與文末的「## 📋 決策錨點總表」**，將每個欄位精準萃取為符合 Schema 的 JSON：
1. **絕不可遺漏任何一檔清單中的持股**，且 `position_id` 與 `stock_no` 必須與清單完全一致。
2. `recommended_trailing_stop` 必須精確取自文末「決策錨點總表」的「最終防守底線」純數字，嚴禁誤抓上方壓力價、TP1 或漲停價。
3. `ai_action_tag` 必須正規化為標準標籤之一：`🟢 順勢續抱`、`💰 分批停利`、`🏆 達標收割`、`🎯 逢低加碼`、`🛡️ 破線轉價值防守`、`🔄 趁彈減碼換股`、`⚠️ 邏輯失效減碼`、`🚨 觸及停損`、`🟡 觀望防守`。
4. `intraday_playbook` 須從該股的「盤中多情境應對劇本」完整濃縮出 `bull_scenario`（強彈/突破情境）、`pullback_scenario`（遇壓拉回/回測情境）與 `next_day_watch`（盤後檢驗點）。
5. `tp_upgrade_proposal`：僅當原文明確指出「因法說會／財報／月營收實質上修基本面而建議調高 TP1/TP2」時才填寫簡短說明，否則一律填空字串 `""`。
6. `next_day_memory_digest`：完整保留文末「明日記憶摘要」（110字內完整句，絕不可截斷在半句）。

### 必含追蹤持股清單
{expected_positions_list}

### 《盤前實戰戰略書》原文
{strategy_markdown}
"""
