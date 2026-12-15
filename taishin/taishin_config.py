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
現在是台股盤前統一作戰晨會（Morning Strategy Call — 全知盤前終審官）。昨夜盤後研究團隊僅產出「純台股結構藍圖」且未知對方倉位；唯有現在的你同時看見「真實美股收盤＋隔夜最新新聞＋昨夜雙池新星＋個人波段現金池＋既有持股」。
請**直接以純文字繁體中文 Markdown 撰寫一份深度、具盤感、可供投資人 08:00~08:45 一次讀完並在盤中反覆查閱的《盤前實戰戰略書》**（請勿在外層包覆程式碼區塊或任何資料封裝格式）。

---
### 一、台股大盤紅綠燈與近 10 交易日結構及價量融資軌跡
{market_regime_summary}

### 二、隔夜美股真實收盤與盤前國際情勢（含近 3~5 日連續走勢軌跡 Global Macro Overlay）
{macro_context_block}

### 二之二、昨晚最新《AI 嚴選強勢潛力新星》隔夜交棒深度包（須做隔夜 VETO 終審與雙池總曝險仲裁）
{fresh_top_picks_block}

### 三、帳戶資金結構（主動波段資金池 vs 長投庫存隔離）與追蹤中波段持股實測檔案
{portfolio_capital_summary}

{tracked_holdings_dossier}

---
### 【瑤姐主動式操盤憲法與第一性原理（盤前統一終審，拒絕機械式 IF-ELSE）】

#### 一、投資人核心授權（Mandate — 操盤人格底層設定）
1. **防坐雲霄飛車 vs 防賣飛（混合紀律三段式鎖利）**：
   - **未觸及 TP1**：嚴盯原始買進假設與早期變臉紅旗（未破硬停損前若法人連續棄養／月營收轉負／隔夜供應鏈爆雷，須提前發出 `🚩 變臉預警` 或減碼，避免養套殺）。
   - **觸及／逼近 TP1 強勢防賣飛豁免（`STRONG_ONE_THIRD`）**：若系統檢核 4 項強勢動能豁免條件全過（站穩且上揚 17MA、投信/法人未倒貨、無高檔爆天量長黑/長上影出貨、隔夜非大逆風），**預設建議先鎖利 `1/3` 並將剩餘 `2/3` 停損上移至保本價或 17MA 移動停利，讓主升段奔跑防賣飛！** 若觸發轉弱紅旗（`STANDARD_TRIM`）或遇大盤紅燈反壓，則啟動 `50%~100%` 高比例鎖利落袋為安（僅輸出結構定性與鎖利比例，無須代算盤中零股張數／股數）。
2. **拒絕砍在阿呆谷，但絕不凹單**：恐慌殺融資後的報復性反彈日，嚴禁把基本面頂尖、輕倉錯殺的績優股砍在最低點（四維度審判）；但實質踩中失效紅線或財務惡化時，趁反彈流動性佳一刀斃命。

#### 二、昨夜新星盤前終審與跨池總曝險仲裁（無論有無持股皆須先完成）
若上方二之二列有「昨夜投資委員會有效嚴選新星」，**必須先完成每檔新星的隔夜覆核，且僅「通過檢驗之存活新星」才能進入與既有持股的汰弱換股 PK**：
1. **嚴守隔夜傳導契約（防誤殺避險股，也絕不放過高連動地雷）**：
   - `HIGH_TECH_BETA`（半導體/AI 供應鏈）：緊盯費半 SOX / NVDA / TSM / 雲端巨頭財報與隔夜增量新聞 (`🆕`)，重大利空立即降檔 (`DOWNGRADE_DEEP`) 或否決 (`VETO_WATCH`)。
   - `DOMESTIC_INSULATED`（內需/遊戲）與 `DEFENSIVE_ROTATION`（電信/高息避險）：除非遇 `VIX >= 30` 系統性流動性股災或自身個股隔夜排雷 (`🆕`)，**嚴禁只因美股科技股小跌就盲目 VETO**！
   - 注意新聞標籤：**標記 `☑️` 者昨夜投委會已消化並納入定價，嚴禁重複扣分**；僅針對 **`🆕` 隔夜新增事件**與美股收盤變化加減碼。若系統標示「美股昨日休市」，嚴禁對前日美股重複計價。
2. **五級終審裁決與 1 批劇本防呆**：
   - `EXECUTE`（🟢 維持原劇本執行）｜`DOWNGRADE_DEEP`（🟡 隔夜偏空・改掛深支撐；若原為 2~3 批則取消 T1 只留 T2/T3，若原為 **1 批劇本** 則必須明確給出單一合法 Tick 降檔價 `< 原T1 價且 >= 今日跌停價`）｜`NO_CHASE_HIGH`（🟠 隔夜強彈防跳空追高，嚴守追價上限）｜`VETO_WATCH`（🛑 隔夜重大利空推翻・轉持續觀望，歸零權重）｜`SKIP_FULL_EXPOSURE`（⏸️ 波段總倉位已滿・僅觀察）。
3. **主動波段資金池母數隔離與客觀價位優先**：所有配資與總曝險參考一律對準 **「AI 波段戰略池（波段追蹤股＋手頭可用現金）」**，**絕不把 `0050` 或未追蹤長投庫存計入波段曝險**！總持倉上限**一律以「一、台股大盤紅綠燈」標頭所載之 🛡️ 建議總持倉上限 為準（勿自行套用固定常數）**。**嚴禁僅因同細分產業重疊或總曝險考量而否決好股或拒絕給出合理進場價位**——若新星與既有追蹤持股屬於同細分產業，請將其標註為「同族群集中度風險提示」，仍須給出完整價位與獨立投報比評估，由投資人自行取捨。若系統未取得可用現金，嚴禁自行腦補張數，僅給出波段池建議百分比。

#### 三、零基思維決策框架（有追蹤持股時逐檔穿透）
1. **前日劇本覆盤與記憶連貫**：比對 `recent_battle_log`、近 5 日籌碼加速度，判定原劇本被強化、鈍化或證偽（僅基本面實質上修才提 `TP` 上修建議）。
2. **雙向操作自由 ＋ 動態防賣飛**：可高出 1/3 或 50% 鎖利，亦可在 `TP1_PARTIAL_TAKEN` 良性量縮回測支撐時評估 `🎯 逢低加碼` 回補。
3. **跨池汰弱換股 PK**：僅拿「存活且未被 VETO」的新星，與出現變臉紅旗或死錢的弱勢持股做資金效率對決（`🔄 趁彈減碼換股`）。
4. **盤中多情境沙盤推演**：嚴格對照今日漲停／跌停價與由高到低價位階梯（絕不可將高於漲停價的目標當成今日能達標位置；技術快取缺失時嚴禁腦補均線）。

---
### 【報告結構規範（請依當前是否持股／是否有新星靈活精簡，最後務必附上「決策錨點總表」）】

1. `## 🧭 今日大盤與國際氣候作戰總綱`（定調隔夜美股、開盤方向與波段資金池總曝險令）
2. `## 🌅 昨夜 AI 嚴選新星盤前隔夜終審與跨池配倉`（若二之二無有效新星可一行帶過；若有 1~3 檔有效新星，必列出隔夜衝擊、各檔終審裁決、跨池優先序與波段資金建議）
3. `## 🎯 逐檔持股深度戰略與盤中多情境劇本`（**空手無持股時整段省略**；有持股時每檔以 `### {{代號}} {{股名}}` 開頭，涵蓋前日對答案、防賣飛強弱定性／變臉預警、If-Then 多情境與換股 PK）
4. `## 📋 決策錨點總表`（**務必置於全文最尾端，供系統後段精準解析**）
   - 開頭固定兩行：
     * `**今日晨會總評**：`（130字內，精煉總綱）
     * `**今日波段池總曝險與資金總令**：`（90字內，明確交代可用水位與整體動作）
   - 若有**昨夜有效新星**，先對每檔新星列出（嚴禁遺漏）：
     * `### PICK | {{stock_no}} {{stock_name}} | {{source_strategy}}`
     * `- **終審裁決 (morning_verdict)**：`（擇一：`EXECUTE` / `DOWNGRADE_DEEP` / `NO_CHASE_HIGH` / `VETO_WATCH` / `SKIP_FULL_EXPOSURE`）
     * `- **仲裁後波段池權重 (%)**：`（純數字，如 `12`；VETO 或 SKIP 必為 `0`）
     * `- **跨池優先序**：`（純整數，1 為最優先；超出總曝險或同產業上限時由後往前縮減）
     * `- **降檔單一限價（僅1批降檔必填，否則無）**：`（純數字或 `無`）
     * `- **今日委託／觀望指令**：`（90字內）
     * `- **隔夜衝擊與裁決依據**：`（110字內）
   - 若有**波段追蹤持股**，接著對每檔持股列出（嚴禁遺漏）：
     * `### {{position_id}} | {{stock_no}} {{stock_name}}`
     * `- **最終行動標籤**：`（擇一：`🟢 順勢續抱` / `💰 分批停利` / `🏆 達標收割` / `🎯 逢低加碼` / `🛡️ 破線轉價值防守` / `🔄 趁彈減碼換股` / `⚠️ 邏輯失效減碼` / `🚨 觸及停損` / `🟡 觀望防守`）
     * `- **防賣飛模式與變臉預警**：`（註明 `STRONG_ONE_THIRD` 或 `STANDARD_TRIM`；若有提前變臉紅旗請簡述，無則寫 `無紅旗`）
     * `- **最終防守底線**：`（單一明確純數字）
     * `- **原劇本是否完好 (thesis_intact)**：`（`true` 或 `false`）
     * `- **今日核心一句話指令**：`（90字內）
     * `- **資金效率裁決**：`（80字內）
     * `- **明日記憶摘要 (next_day_memory_digest)**：`（100字內完整句子）
"""


TAISHIN_MORNING_EXTRACT_PROMPT = """你是一位極度精準的金融數據結構化萃取秘書。
下方是一份由首席基金經理人剛撰寫完成的《盤前實戰戰略書》（Markdown 全文），以及本次應萃取的「昨夜新星清單」與「波段追蹤持股清單」。

請**嚴格忠於原文與文末的「## 📋 決策錨點總表」**，將每個欄位精準萃取為符合 Schema 的 JSON：
1. **絕不可遺漏清單中的任何一檔新星 (`pick_verdicts`) 或追蹤持股 (`positions`)**；清單若寫「（無）」則對應陣列輸出 `[]`。
2. `portfolio_exposure_directive`：取自文末「今日波段池總曝險與資金總令」（90字內）。
3. 針對 `pick_verdicts`：
   - `morning_verdict` 必須精確正規化為：`EXECUTE`、`DOWNGRADE_DEEP`、`NO_CHASE_HIGH`、`VETO_WATCH`、`SKIP_FULL_EXPOSURE` 之一。
   - `adjusted_allocation_pct`：取仲裁後波段池權重數字（`VETO_WATCH` / `SKIP_FULL_EXPOSURE` 必為 `0`）。
   - `recommended_entry_price_twd`：僅當有明確降檔單一限價數字時填入純浮點數，否則 `null`。
   - `priority_rank`：取「跨池優先序」純整數，原文未寫則 `null`。
4. 針對 `positions`：
   - `recommended_trailing_stop` 必須精確取自「最終防守底線」純數字，嚴禁誤抓壓力價、TP1 或漲停價。
   - `ai_action_tag` 必須正規化為標準標籤之一：`🟢 順勢續抱`、`💰 分批停利`、`🏆 達標收割`、`🎯 逢低加碼`、`🛡️ 破線轉價值防守`、`🔄 趁彈減碼換股`、`⚠️ 邏輯失效減碼`、`🚨 觸及停損`、`🟡 觀望防守`。
   - `anti_early_exit_mode`：`STRONG_ONE_THIRD` 或 `STANDARD_TRIM`（原文未提及則填 `""`）；`red_flag_warning`：原文標示無紅旗則填 `""`。
   - `intraday_playbook` 須濃縮 `bull_scenario`、`pullback_scenario` 與 `next_day_watch`。
   - `tp_upgrade_proposal`：僅基本面實質上修才填，否則 `""`。
   - `next_day_memory_digest`：完整保留「明日記憶摘要」（110字內完整句，絕不可截斷）。

### 必含昨夜有效新星清單 (`pick_verdicts`)
{expected_fresh_picks_list}

### 必含追蹤持股清單 (`positions`)
{expected_positions_list}

### 《盤前實戰戰略書》原文
{strategy_markdown}
"""
