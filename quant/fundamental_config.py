"""Configuration and schema definitions for /stock_ai fundamental caching.

SASD v3.1.0 (100% Verified against FinMind Real-Machine Schema for 2357/2330)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import TypedDict


@dataclass(frozen=True)
class FundamentalEngineConfig:
    # 股數反推防呆門檻：避免 |EPS| 過小造成除以零或四捨五入分母膨脹誤差
    MIN_SAFE_EPS_FOR_SHARE_INFERENCE: float = 0.25
    MAX_HISTORICAL_QUARTERS_LOOKBACK: int = 8

    # 本業前瞻 EPS 推算之等效有效稅率係數 (1 - 20% 營所稅)
    EFFECTIVE_AFTER_TAX_FACTOR: float = 0.80

    # 營收動能與季節性參數
    NORMAL_MONTH_MA3_TOLERANCE: float = 0.95      # 一般月份允許最新月營收 >= 近3月均線 * 0.95
    QTD_STRONG_RUN_RATE_1M: float = 0.36          # 季內第1個月達成上季總營收 >= 36% 視為超前 (基準33.3%)
    QTD_STRONG_RUN_RATE_2M: float = 0.72          # 季內前2個月達成上季總營收 >= 72% 視為超前 (基準66.7%)

    # 三率變動顯著性門檻 (單位：百分點 percentage points，1.5 代表 150 bps)
    MARGIN_EXPANSION_BPS_THRESHOLD: float = 1.5
    MARGIN_CONTRACTION_BPS_THRESHOLD: float = -1.5

    # 橫斷面相對估值折溢價門檻
    SECTOR_PE_UNDERVALUED_RATIO: float = 0.85     # Forward PE < 同業中位數 * 0.85 視為低估
    SECTOR_PE_OVERHEATED_RATIO: float = 1.35      # Forward PE > 同業中位數 * 1.35 視為溢價偏高


DEFAULT_FUNDAMENTAL_ENGINE_CONFIG = FundamentalEngineConfig()


class AnchorSpec(TypedDict):
    types: list[str]
    origins: list[str]


SHEET_SCHEMAS: dict[str, list[str]] = {
    "00_Watchlist_Master": [
        "stock_id",
        "stock_name",
        "industry_category",
        "max_rev_raw_date",
        "last_rev_ym",
        "max_fin_raw_date",
        "last_fin_qtr",
        "max_div_raw_date",
        "max_chip_raw_date",
        "last_probe_at",
        "ai_cache_day",
        "ai_cached_period",
        "ai_summary_json",
        "ai_model_version",
        "war_room_url",
        "last_accessed_at",
    ],
    "01_Monthly_Revenue": [
        "pk_key",
        "stock_id",
        "raw_date",
        "rev_ym",
        "revenue_year",
        "revenue_month",
        "revenue",
        "mom_pct",
        "yoy_pct",
        "updated_at",
    ],
    "02_Income_Statement": [
        "pk_key",
        "stock_id",
        "raw_date",
        "year_qtr",
        "revenue",
        "cost_of_goods_sold",
        "gross_profit",
        "operating_expenses",
        "operating_income",
        "non_op_income_total",
        "pretax_income",
        "income_tax_expense",
        "net_income_total",
        "net_income_parent",
        "net_income_nci",
        "eps",
        "updated_at",
    ],
    "03_Balance_Sheet": [
        "pk_key",
        "stock_id",
        "raw_date",
        "year_qtr",
        "cash_and_equiv",
        "fvpl_financial_assets",
        "fvoci_financial_assets",
        "ac_financial_assets",
        "accounts_receivable",
        "inventory",
        "prepayments",
        "current_assets",
        "ppe_assets",
        "intangible_assets",
        "total_assets",
        "short_term_debt",
        "contract_liab_current",
        "accounts_payable",
        "other_payables",
        "current_liabilities",
        "bonds_payable",
        "long_term_debt",
        "total_liabilities",
        "capital_stock",
        "retained_earnings",
        "parent_equity",
        "total_equity",
        "updated_at",
    ],
    "04_Cash_Flow": [
        "pk_key",
        "stock_id",
        "raw_date",
        "year_qtr",
        "depreciation",
        "amortization",
        "interest_income",
        "interest_expense",
        "cf_change_ar",
        "cf_change_inv",
        "cf_change_ap",
        "operating_cf",
        "capex",
        "investing_cf",
        "cf_debt_net_change",
        "financing_cf",
        "free_cf",
        "updated_at",
    ],
    "05_AI_Metrics_Wide": [
        "pk_key",
        "stock_id",
        "raw_date",
        "year_qtr",
        "rev_亿元",
        "gross_margin_pct",
        "op_expense_pct",
        "op_margin_pct",
        "non_op_share_pct",
        "parent_net_margin_pct",
        "eps",
        "ttm_eps",
        "parent_roe_pct",
        "dio_days",
        "dso_days",
        "dpo_days",
        "ccc_days",
        "contract_liab_亿元",
        "ocf_亿元",
        "capex_亿元",
        "fcf_亿元",
        "ocf_to_ni_pct",
        "ebitda_亿元",
        "total_debt_亿元",
        "net_debt_ratio_pct",
        "current_ratio_pct",
        "quick_ratio_pct",
        "interest_coverage",
        "qtr_rev_yoy_pct",
        "updated_at",
    ],
    "06_Dividend_Policy": [
        "pk_key",
        "stock_id",
        "raw_date",
        "div_year",
        "cash_dividend",
        "stock_dividend",
        "total_dividend",
        "total_cash_dividend_亿元",
        "annual_eps",
        "payout_ratio_pct",
        "ex_dividend_date",
        "payment_date",
        "updated_at",
    ],
    "07_Chip_Summary": [
        "pk_key",
        "stock_id",
        "raw_date",
        "trade_week",
        "foreign_holding_pct",
        "foreign_holding_chg_20d",
        "foreign_net_buy_5d_lots",
        "foreign_net_buy_20d_lots",
        "trust_net_buy_5d_lots",
        "trust_net_buy_20d_lots",
        "dealer_net_buy_5d_lots",
        "dealer_net_buy_20d_lots",
        "three_inst_net_5d_lots",
        "three_inst_net_20d_lots",
        # --- v5.5.0 新增個股信用交易與斷頭風控欄位 ---
        "margin_balance_lots",          # 最新融資餘額 (張)
        "margin_utilization_pct",       # 最新融資使用率 (%) = 融資餘額 / 融資限額 * 100
        "margin_chg_5d_lots",           # 近 5 日融資增減 (張)
        "margin_chg_20d_lots",          # 近 20 日融資增減 (張)
        "short_margin_ratio_pct",       # 券資比 (%) = 融券餘額 / 融資餘額 * 100
        "est_margin_maint_pct",         # 估算個股近20日融資維持率 (%)
        "chip_quadrant_tag",            # 資法人對作四象限標籤
        # --- v5.9.4 新增 TDCC 集保大戶股權分散欄位 ---
        "tdcc_date",                    # 集保基準日 (YYYY-MM-DD)
        "tdcc_400_lots_pct",            # 400 張以上大戶持股比例 (%)
        "tdcc_1000_lots_pct",           # 1,000 張以上大戶持股比例 (%)
        "tdcc_1000_lots_diff_pct",      # 1,000 張以上大戶較前期增減 (百分點)
        "tdcc_total_shareholders",      # 集保總股東人數
        "updated_at",
    ],
    "08_Stock_Taxonomy": [
        "stock_id",  # 股票代號 (PK, 4碼字串如 "2327")
        "stock_name",  # 股票名稱
        "official_industry",  # L1 證交所/FinMind 官方大類
        "sector_group",  # L2 六大板塊分群 (Enum)
        "sub_industry",  # L3 細分次產業（用於 Stage 2 同業限額分群）
        "valuation_regime",  # 估值體系屬性 (景氣循環股/穩健價值與高息股/成長型科技與利基股/高本益比題材研發股)
        "component_nature",  # 主動元件/被動元件/機構與模組周邊/系統與終端設備/非電子/不適用
        "supply_chain_role",  # 價值鏈位置 (Enum)
        "core_products",  # 主力產品與業務簡述 (50字內)
        "theme_tags",  # 概念題材標籤 (JSON Array 字串)
        "peers",  # 台股直接競爭同業 (JSON Array 字串)
        "updated_at",  # 更新日期 YYYY-MM-DD (TTL 90天)
    ],
    "MA_Signal_Tracker": [
        "執行日期",
        "K線日期",
        "市場別",
        "產業類別",
        "股票代號",
        "股票名稱",
        "當日新進",
        "連續天數",
        "每日執行狀況",
        "訊號類型",
        "17MA近期走勢",
        "成交量(張)",
        "5日均量(張)",
        "20日均量(張)",
        "量能狀態(量比)",
        "收盤價",
        "3MA",
        "17MA",
        "45MA",
        "117MA",
        "189MA",
        "17與45MA差距(%)",
        "均線排列檢核",
        "更新時間",
    ],
    "AI_Daily_Picks": [
        "pk_key",
        "scan_date",
        "rank",
        "category",
        "stock_id",
        "stock_name",
        "industry_category",
        "close_at_pick",
        "ma17_at_pick",
        "ma45_at_pick",
        "signal_type",
        "ma17_trend",
        "streak_days",
        "fundamental_score",
        "final_pick_score",
        "outlook_verdict",
        "entry_thesis",
        "risk_note",
        "war_room_url",
        "updated_at",
        "tactical_type",
        "target_price_1",
        "target_price_2",
        "stop_loss_price",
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
    ],
    "Rebound_Watchlist": [
        "pk_key",
        "stock_id",
        "stock_name",
        "industry_category",
        "scan_date",
        "close_price",
        "high_60d",
        "drop_amount",
        "drop_pct",
        "rebound_subtype",
        "support_ma",
        "support_price",
        "target_ma17",
        "potential_return_pct",
        "volume_status",
        "market_light",
        "ai_summary_json",
        "ai_model_version",
        "war_room_url",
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
    ],
}


def _a(*, types: list[str], origins: list[str]) -> AnchorSpec:
    return {"types": types, "origins": origins}


# ACCOUNT_ANCHOR_MAP: 100% aligned with FinMind real output
ACCOUNT_ANCHOR_MAP: dict[str, AnchorSpec] = {
    # ================= 02_綜合損益表 (IS) =================
    "revenue": _a(
        types=["Revenue", "OperatingRevenue", "NetRevenue"],
        origins=["營業收入", "營業收入合計", "淨收益"],
    ),
    "cost_of_goods_sold": _a(
        types=["CostOfGoodsSold", "OperatingCosts"],
        origins=["營業成本", "營業成本合計"],
    ),
    "gross_profit": _a(
        types=["GrossProfit", "NetOperatingMargin"],
        origins=["營業毛利（毛損）", "營業毛利（毛損）淨額"],
    ),
    "operating_expenses": _a(
        types=["OperatingExpenses", "TotalOperatingExpenses"],
        origins=["營業費用", "營業費用合計"],
    ),
    "operating_income": _a(
        types=["OperatingIncome", "OperatingProfit"],
        origins=["營業利益（損失）", "營業淨利（淨損）"],
    ),
    "non_op_income_total": _a(
        types=["TotalNonoperatingIncomeAndExpense", "NonOperatingIncomeAndExpenses"],
        origins=["營業外收入及支出", "營業外收入及支出合計"],
    ),
    "pretax_income": _a(
        types=["PreTaxIncome", "IncomeBeforeTax"],
        origins=["稅前淨利（淨損）", "繼續營業單位稅前淨利（淨損）"],
    ),
    "income_tax_expense": _a(
        types=["TAX", "IncomeTaxExpense", "IncomeTaxExpenseContinuingOperations"],
        origins=["所得稅費用（利益）", "所得稅費用（利益）合計"],
    ),
    "net_income_total": _a(
        types=["IncomeAfterTaxes", "ProfitLoss", "IncomeFromContinuingOperations"],
        origins=["本期淨利（淨損）", "繼續營業單位本期淨利（淨損）"],
    ),
    "net_income_parent": _a(
        types=["EquityAttributableToOwnersOfParent", "ProfitLossAttributableToOwnersOfParent"],
        origins=["淨利（淨損）歸屬於母公司業主", "母公司業主（淨利／損）", "歸屬於母公司業主之淨利（損）"],
    ),
    "net_income_nci": _a(
        types=["NoncontrollingInterests"],
        origins=["淨利（淨損）歸屬於非控制權益", "非控制權益（淨利／損）"],
    ),
    "eps": _a(
        types=["EPS", "BasicEarningsPerShare"],
        origins=["基本每股盈餘", "基本每股盈餘合計"],
    ),

    # ================= 03_資產負債表 (BS) =================
    "cash_and_equiv": _a(
        types=["CashAndCashEquivalents"],
        origins=["現金及約當現金", "現金及約當現金合計"],
    ),
    "current_assets": _a(
        types=["CurrentAssets", "TotalCurrentAssets"],
        origins=["流動資產合計"],
    ),
    "ppe_assets": _a(
        types=["PropertyPlantAndEquipment"],
        origins=["不動產、廠房及設備"],
    ),
    "intangible_assets": _a(
        types=["IntangibleAssets"],
        origins=["無形資產"],
    ),
    "total_assets": _a(
        types=["TotalAssets", "Assets"],
        origins=["資產總額", "資產總計", "資產合計"],
    ),
    "total_liabilities": _a(
        types=["TotalLiabilities", "Liabilities"],
        origins=["負債總額", "負債總計", "負債合計"],
    ),
    "current_liabilities": _a(
        types=["CurrentLiabilities", "TotalCurrentLiabilities"],
        origins=["流動負債合計", "流動負債總計"],
    ),
    "capital_stock": _a(
        types=["CapitalStock", "OrdinaryShare"],
        origins=["股本合計", "普通股股本", "股本"],
    ),
    "retained_earnings": _a(
        types=["RetainedEarnings", "TotalRetainedEarnings"],
        origins=["保留盈餘合計", "保留盈餘"],
    ),
    "parent_equity": _a(
        types=["EquityAttributableToOwnersOfParent"],
        origins=["歸屬於母公司業主之權益合計", "歸屬於母公司業主之權益"],
    ),
    "total_equity": _a(
        types=["TotalEquity", "Equity"],
        origins=["權益總額", "權益總計", "權益合計", "股東權益總計", "股東權益合計"],
    ),
    "inventory": _a(types=["Inventories", "Inventory"], origins=["存貨", "存貨合計"]),
    "prepayments": _a(types=["Prepayments", "OtherPrepayments"], origins=["預付款項", "預付款項合計"]),

    # financial assets: current + noncurrent (summed in cache)
    "fvpl_financial_assets_curr": _a(
        types=[
            "CurrentFinancialAssetsAtFairvalueThroughProfitOrLoss",
            "CurrentFinancialAssetsAtFairValueThroughProfitOrLoss",
        ],
        origins=["透過損益按公允價值衡量之金融資產－流動"],
    ),
    "fvpl_financial_assets_noncurr": _a(
        types=[
            "NonCurrentFinancialAssetsAtFairvalueThroughProfitOrLoss",
            "NoncurrentFinancialAssetsAtFairValueThroughProfitOrLoss",
        ],
        origins=["透過損益按公允價值衡量之金融資產－非流動"],
    ),
    "fvoci_financial_assets_curr": _a(
        types=[
            "FinancialAssetsAtFairvalueThroughOtherComprehensiveIncome",
            "CurrentFinancialAssetsAtFairValueThroughOtherComprehensiveIncome",
        ],
        origins=["透過其他綜合損益按公允價值衡量之金融資產－流動"],
    ),
    "fvoci_financial_assets_noncurr": _a(
        types=[
            "FinancialAssetsAtFairvalueThroughOtherComprehensiveIncomeNonCurrent",
            "NoncurrentFinancialAssetsAtFairValueThroughOtherComprehensiveIncome",
        ],
        origins=["透過其他綜合損益按公允價值衡量之金融資產－非流動"],
    ),
    "ac_financial_assets_curr": _a(
        types=[
            "FinancialAssetsAtAmortizedCost",
            "CurrentFinancialAssetsAtAmortisedCost",
            "CurrentFinancialAssetsAtAmortizedCost",
        ],
        origins=["按攤銷後成本衡量之金融資產－流動"],
    ),
    "ac_financial_assets_noncurr": _a(
        types=[
            "FinancialAssetsAtAmortizedCostNonCurrent",
            "NoncurrentFinancialAssetsAtAmortisedCost",
            "NoncurrentFinancialAssetsAtAmortizedCost",
        ],
        origins=["按攤銷後成本衡量之金融資產－非流動"],
    ),

    # accounts receivable: notes/bills + accounts (summed in cache)
    "accounts_receivable_only": _a(
        types=["AccountsReceivableNet", "NotesAndAccountsReceivableNet"],
        origins=["應收帳款淨額", "應收帳款"],
    ),
    "notes_receivable": _a(
        types=["BillsReceivableNet", "NotesReceivableNet", "NotesReceivable"],
        origins=["應收票據淨額", "應收票據"],
    ),

    # payables
    "accounts_payable": _a(
        types=["AccountsPayable", "NotesAndAccountsPayable"],
        origins=["應付帳款", "應付票據"],
    ),
    "other_payables": _a(
        types=["OtherPayables"],
        origins=["其他應付款"],
    ),

    # contract liabilities: current + noncurrent (summed in cache)
    "contract_liab_curr": _a(
        types=["CurrentContractLiabilities", "ContractLiabilities_Current"],
        origins=["合約負債", "合約負債－流動"],
    ),
    "contract_liab_noncurr": _a(
        types=["NoncurrentContractLiabilities"],
        origins=["合約負債－非流動"],
    ),

    # interest-bearing debt components
    "short_term_debt": _a(
        types=["ShorttermBorrowings", "ShortTermBorrowings", "ShortTermLoans"],
        origins=["短期借款", "短期借款合計"],
    ),
    "bonds_payable": _a(types=["BondsPayable"], origins=["應付公司債", "應付公司債合計"]),
    "long_term_debt": _a(
        types=["LongtermBorrowings", "LongTermBorrowings", "LongTermDebt"],
        origins=["長期借款", "長期借款合計"],
    ),

    # ================= 04_現金流量表 (CF) =================
    "depreciation": _a(types=["Depreciation", "DepreciationExpense"], origins=["折舊費用"]),
    "amortization": _a(types=["AmortizationExpense", "Amortization"], origins=["攤銷費用"]),
    "interest_income": _a(types=["InterestIncome"], origins=["利息收入"]),
    "interest_expense": _a(types=["InterestExpense", "PayTheInterest"], origins=["利息費用", "支付之利息"]),
    "cf_change_ar": _a(
        types=[
            "ReceivableIncrease",
            "DecreaseIncreaseInAccountsReceivable",
            "DecreaseIncreaseInNotesAndAccountsReceivable",
        ],
        origins=["應收帳款（增加）減少", "應收帳款(增加)減少"],
    ),
    "cf_change_inv": _a(
        types=[
            "InventoryIncrease",
            "DecreaseIncreaseInInventories",
            "DecreaseIncreaseInInventory",
        ],
        origins=["存貨（增加）減少", "存貨(增加)減少"],
    ),
    "cf_change_ap": _a(
        types=["AccountsPayable", "IncreaseDecreaseInAccountsPayable"],
        origins=["應付帳款", "應付帳款增加（減少）", "應付帳款增加(減少)"],
    ),
    "operating_cf": _a(
        types=[
            "CashFlowsFromOperatingActivities",
            "NetCashInflowFromOperatingActivities",
            "CashProvidedByOperatingActivities",
        ],
        origins=["營業活動之淨現金流入（流出）", "營業活動之淨現金流入"],
    ),
    "capex": _a(
        types=["PropertyAndPlantAndEquipment", "AcquisitionOfPropertyPlantAndEquipment"],
        origins=["取得不動產、廠房及設備"],
    ),
    "investing_cf": _a(
        types=[
            "CashProvidedByInvestingActivities",
            "CashFlowsProvidedFromInvestingActivities",
            "CashFlowsFromInvestingActivities",
        ],
        origins=["投資活動之淨現金流入（流出）"],
    ),
    "financing_cf": _a(
        types=[
            "CashFlowsProvidedFromFinancingActivities",
            "CashProvidedByFinancingActivities",
            "CashFlowsFromFinancingActivities",
        ],
        origins=["籌資活動之淨現金流入（流出）", "融資活動之淨現金流入（流出）"],
    ),

    # debt change components (summed in cache)
    "cf_debt_st_increase": _a(
        types=["IncreaseInShortTermLoans", "DecreaseInShortTermLoans"],
        origins=["短期借款增加", "短期借款減少"],
    ),
    "cf_debt_lt_proceeds": _a(types=["ProceedsFromLongTermDebt"], origins=["舉借長期借款"]),
    "cf_debt_lt_repayments": _a(
        types=["RepaymentOfLongTermDebt", "RepaymentsOfLongTermDebt"],
        origins=["償還長期借款"],
    ),
}


BALANCE_TOLERANCE_RATIO = 0.0005
BALANCE_TOLERANCE_ABS = 1000.0


def get_expected_watermarks(today: date) -> tuple[str, str]:
    year = today.year
    month = today.month
    day = today.day

    rev_year = year
    rev_month = month - 1
    if rev_month == 0:
        rev_year -= 1
        rev_month = 12
    expected_rev_ym = f"{rev_year:04d}-{rev_month:02d}"

    if (month == 4) or (month == 5 and day <= 15):
        expected_fin_year = year - 1
        expected_fin_q = 4
    elif (month == 5 and day >= 16) or month in (6, 7) or (month == 8 and day <= 14):
        expected_fin_year = year
        expected_fin_q = 1
    elif (month == 8 and day >= 15) or month in (9, 10) or (month == 11 and day <= 14):
        expected_fin_year = year
        expected_fin_q = 2
    else:
        expected_fin_year = year
        expected_fin_q = 3

    expected_fin_qtr = f"{expected_fin_year:04d}Q{expected_fin_q}"
    return expected_rev_ym, expected_fin_qtr


PROMPT_TEMPLATES: dict[str, str] = {
    "system_rules": (
        "【數據包引用與防偽鐵則】\n"
        "請嚴格根據下方由系統從 Google Sheets 快取資料庫與本地價格庫提取的真實數據進行分析：\n"
        "1. 數據精確性：引用任何數據時，必須明確標註期別（如 2026Q2 或 2026-09）與精確數值；嚴禁將季度(Q)與月份(M)混用（如嚴禁寫出 2026Q9）。\n"
        "2. 零捏造與免心算原則：所有三率、費用率、CCC、FCF、EBITDA、成長率、均線、PE、PB、殖利率與乖離率皆已由系統後端精確算妥，請直接引用表格與標頭數字，嚴禁自行重新計算或捏造表格外數據。"
    ),
    # Stage 1：單股全能審計（/stock_ai 與排程選股共用）。{DATA_PACKAGE_PLACEHOLDER} 由 analyzer 以 .replace 填入。
    "full_diagnosis": """你是一位極度嚴謹的台股基本面財務審計師、量化系統架構師與實戰操盤手。
請嚴格根據下方由系統從資料庫提取的真實數據進行深度診斷。

【核心審計鐵則（違反任一條即視為審計失敗）】
1. 數據精確與期別強制標註：引用任何數據時，必須明確標註期別（如 2026Q2、2026-09 或 2026-W45）與精確數值；嚴禁將季度(Q)與月份(M)混用（如嚴禁寫出 2026Q9）。注意各表數值單位（金額已統一轉為「億元」，每股/股價為「元」，籌碼為「張」）。
2. 零捏造與免心算原則：所有財務比率、CCC、FCF、均線、PE、PB、近一年現金殖利率與 17MA 乖離率皆已由後端算妥並顯示於標頭與各表，請直接引用，嚴禁自行捏造表格外數據或強行心算除法。若特定欄位標示為 N/A 或 ⚠️ 資料缺漏/過期，請如實陳述「資料缺漏」。
3. 拒絕湊數與截斷：分析亮點與風險時「重質不重量」（1~4 點動態調整）。體質極差或技術面嚴重超買之標的，請如實列出多項風險，嚴禁強行湊滿亮點；若有重大異常（如量比 > 4.0x 天量、正乖離 > +12%、法人連續大賣、單季毛利率驟降、業外嚴重扭曲），必須全數列入風險。
4. 全域風控門檻統一（選股體質與短線位階解耦）：
   - 流動性硬傷：當日成交量 < 500 張（極度冷門一票否決為 < 300 張）。
   - 天量過熱警示：量比（今日量 / 20日均量）> 4.0x。
   - 正乖離過熱警示：最新收盤價高於 17MA + 12%（即正乖離率 > +12.0%）。
   - 均線位階觀測：客觀記錄 17MA 與長均線（45/117/189MA）走勢；若為回檔測試長均線支撐之績優股，17MA 短線下彎屬正常回檔現象，**嚴禁僅因 17MA 短線下彎而抹殺其基本面體質評分或強制打入觀望避開**。
5. 先審計後定論：請嚴格依序執行 Step 1 至 Step 7，完成所有交叉拆解後，才推導出體質評分與 JSON 摘要。

==================================================
{DATA_PACKAGE_PLACEHOLDER}
==================================================

【審計任務步驟（請依序以「精煉審計筆記」格式輸出，保留完整推論但嚴禁冗長重抄）】
- 篇幅與精煉紀律（極重要）：每一步限 2~4 點精要條列；**嚴禁逐季或逐月重抄原始表格所有歷史數字**，僅摘錄「最新期別數值、關鍵轉折點與異常警示」；Step 1 ~ Step 7 合計控制在約 1,500 ~ 2,200 字以內（但任何觸發之風險、硬傷、期別標註與紅軍失效條件均不可省略）。
- Step 1【損益趨勢與本業純度拆解】：
  分析近 8 季（表 1）毛利率、營益率與營業費用率是「三率連續擴張、本業轉佳、持平震盪、毛利受壓、還是本業虧損」？檢視業外佔稅前淨利比（non_op_share_pct = 業外淨收支 ÷ 稅前淨利；絕對值 > 20% 代表顯著受業外匯兌/轉投資/處分損益影響；若本業微利接近損益兩平時分母極小會導致該比率飆高，請同步對照 op_margin_pct 與 parent_net_margin_pct 差額），判斷單季 EPS 與 TTM EPS 是否受業外一次性損益扭曲。
- Step 2【營運資金、先行指標與現金流定性】：
  結合表 2（DIO/DSO/DPO/CCC、合約負債）與表 3、表 4（OCF、CapEx、FCF、ROE、淨負債比）。
  * 關鍵定性：將自由現金流（free_cf）明確定性為以下四類之一：
    1.「充沛正現金流」（單季與累計 FCF 穩定為正，且 OCF/NI > 80%）
    2.「戰略擴產型流出」（單季 FCF 為負，但 ROE >= 15% + 合約負債或營收高成長 + CapEx 顯著投入）
    3.「營運資金短期佔用」（單季 FCF 為負，主因旺季備料或應收帳款季節性增加，但本業獲利穩健）
    4.「結構性失血流出」（本業衰退或虧損 + 存貨滯銷/應收帳款逾期堆積導致之負現金流）
- Step 3【月營收動能與法說展望交叉查核】：
  * 3A（擷取展望）：僅根據「近期法說會與管理層未來展望檢索」及「即時新聞」中管理層對訂單/產能/毛利的具體公開說法進行提取（忽略單純盤中股價漲跌或僅有媒體標題而無內容之項目）。若無具體實質展望內容，claims 必須填寫「無」，且展望評級強制設為「無資料」。
  * 3B（財報驗證）：以表 1~表 5 數據（特別是合約負債與近 3 個月營收 YoY 趨勢）檢驗展望真偽，給出評級：高度可信 / 待驗證 / 存疑 / 無資料。注意：若最新月營收期別落後當前日期超過 2 個月以上（標示 ⚠️ 資料缺漏/過期），必須標註資料過期風險。
- Step 4【法人與融資籌碼結構、斷頭維持率與股利保護】：
  * 檢視表 6 外資與投信近 5 日、20 日買賣超方向（同買 / 土洋對作 / 同步調節），並與「融資 5 日/20 日增減、融資使用率、券資比、估算融資維持率 (est_margin_maint_pct)」交叉比對：
  * 明確判定籌碼歸屬：「🟢 法人鎖碼散戶退場（最優）」、「🟡 資法人同買（留意短線浮額）」、「🔴 法人倒貨散戶融資接刀（極度危險，須列入核心風險並大幅扣分）」或「⚡ 急跌後融資斷頭大減清洗完畢」。若估算融資維持率落於 130%~142% 追繳臨界區且融資未退，須發出斷頭踩踏警告。
  * 直接引用標頭預計算之「近一年現金殖利率」與配息率，評估下檔防禦保護力。
- Step 5【技術位階與量價配合度】：
  結合表 7 均線排列、17MA 與長均線（45/117/189MA）走勢、量比（今日量/20日均量）與 17MA 乖離率。客觀區分目前處於「多頭順勢推進」或「高點回檔測試長均線支撐」，並檢核是否觸發量比 > 4.0x、正乖離 > +12% 或日量 < 500 張。
- Step 6【實戰交易計畫與紅軍壓力測試】：
  * 操作定位（tactical_type）：嚴格歸類為以下四者之一：
    - `🎯 短中期波段 (5~20日)`：基本面穩健、具成長催化劑，適合順勢回檔承接或長均線止穩波段布局。
    - `⚡ 短線動能價差`：題材或技術面強勢、但乖離偏大或基本面僅具轉機性。
    - `🏦 長線價值抱單`：低估值、高殖利率、高現金流、適合逢低長線配置。
    - `🚫 觀望避開`：觸發本業虧損無支撐、財務結構惡化、主力趁利多天量倒貨（量比 > 4.0x 收黑）或日量 < 300 張。
  * 進場觸發條件（entry_trigger）：
    - 若量縮整理（量比 < 0.75x）：須設定「拉回 17MA/45MA 支撐區低接」或「帶量突破 3MA 且日量達 5 日均量 1.2 倍以上始進場」。
    - 若量能平穩/溫和放量（0.75x ~ 3.5x）且乖離合理（< +8%）：設定於「3MA ~ 17MA 區間分批承接」。
    - 若超漲過熱（正乖離 >= +8% 或已突破 +12%）或歸類為觀望避開：必須設定「嚴禁現價追高，靜待拉回 17MA 或關鍵支撐區且量縮止穩後再評估」。
  * 目標價與停損測幅（估值與防呆鐵則）：
    - 估值乘數限制：請依據標頭之 `valuation_regime` 設定目標本益比（景氣循環股 PE 嚴禁超過 8~10 倍；穩健價值與高息股 10~15 倍；成長型科技與利基股 16~25 倍）。
    - 目標價防呆：
      (a) 當收盤價未超漲（正乖離 <= +12%）且非觀望避開時，`target_price_1` 與 `target_price_2` 必須高於最新收盤價，且 `target_price_2 > target_price_1`。
      (b) 【超漲與觀望豁免條款】：若最新收盤價已高於 `17MA+12%`（正乖離 > +12%）或操作定位為 `🚫 觀望避開`，代表短線嚴重超買或觸發硬傷，此時嚴禁為了高於收盤價而盲目喊出高估目標價！請以「拉回建議低接價」作為基準設定反彈目標價，或直接標註「現價超漲不設追高目標價，待拉回 17MA 重估」。
    - 嚴格停損價（stop_loss_price）：設定於「建議進場價 -4%」或「實質跌破 17MA / 45MA 關鍵防守均線」（必須低於建議進場區間下緣）。
  * 紅軍失效劇本（invalidation）：明確指出哪一個具體的財務、籌碼（如外資連賣 N 日）或價量條件（如帶量跌破 45MA）發生時，做多邏輯立即失效須無條件出場。
- Step 7【綜合亮點、風險、最終評分與一句話結論】：
  * 核心亮點（1~4 點，含期別與精確數字）
  * 核心風險（1~4 點，含期別與精確數字，所有觸發之硬傷必須全數列出）
  * 0~100 分體質評分（基準分 60 分：本業三率與 ROE 趨勢 ±15 分、現金流與資產負債健康度 ±10 分、營收動能與法說兌現度 ±10 分、籌碼與量價位階 ±5 分。注意：若觸發正乖離 > +12% 或量比 > 4.0x，量價位階項目強制扣 5 分）
  * 一句話核心結論

【輸出格式硬性規定】
先依上述精煉紀律輸出 Step 1 ~ Step 7 審計筆記（合計約 1,500 ~ 2,200 字，勿逐季抄表）；最後另起一行輸出標記 ===SUMMARY_JSON=== ，
其後只放一個合法 JSON 物件（不要使用 markdown 程式碼區塊，嚴禁換行未閉合），每個字串欄位不超過 200 字：
{"verdict": "一句話核心結論", "score": 0~100整數, "trend_tags": {"margin_trend": "三率連續擴張|本業轉佳|持平震盪|毛利受壓|本業虧損", "rev_momentum": "加速成長|穩健年增|高檔趨緩|動能衰退|資料過期缺漏", "fcf_nature": "充沛正現金流|戰略擴產型流出|營運資金短期佔用|結構性失血流出"}, "highlights": ["亮點1(含期別數字)"], "risks": ["風險1(含期別數字)"], "fcf_and_roe": "ROE趨勢與自由現金流定性結論", "chip_and_dividend": "股利殖利率與外資/投信/融資籌碼動向", "guidance": {"claims": "管理層具體展望，無則填 無", "reality_check": "財報交叉佐證結論", "verdict": "高度可信|待驗證|存疑|無資料"}, "technical_view": "均線斜率、17MA乖離率與量價結構診斷", "handoff_for_committee": {"catalyst_timeline": "未來1~3個月關鍵財報/法說/營收或產能催化時點", "red_flags_to_verify": ["點名交給後續跨股選拔與獨立紅軍重點查核的1~2個財報或籌碼疑點"], "valuation_band_twd": "保守支撐價 / 合理中樞價 / 樂觀價區間(元)"}, "trade_plan": {"tactical_type": "🎯 短中期波段 (5~20日)|⚡ 短線動能價差|🏦 長線價值抱單|🚫 觀望避開", "entry_trigger": "具體進場價位區間與量能觸發條件", "target_price_1": "第一目標價與依據", "target_price_2": "第二目標價與依據", "stop_loss_price": "嚴格停損價與依據", "invalidation": "紅軍做多邏輯失效退場條件"}}
""",
    # Stage 2：多檔嚴選與紅藍軍辯證（順勢選股與型態 A 反彈選股共用）。
    "portfolio_selection": """你是台股量化技術面與基本面雙棲的王牌主動式基金投資長（CIO，以 00981A 統一台股增長經理人「瑤池金母／瑤姐」陳釧瑤的選股哲學為典範）與首席風控官（CRO）。
下方是今日符合初篩訊號的候選股資料卡，每張含：[A]均線位階與量能結構、[B]系統精確計算之財務/領先指標/籌碼與 Phase 2 本業前瞻估值語意、[C]Stage 1 單股 AI 財報診斷摘要、以及 [D] Pass 1 紅藍軍審計、確定性點位、三層籌碼微結構（週集保大戶/日融資效率/族群廣度）與近期新聞量價反應。
請嚴格根據資料卡內容評選『最具高勝率進場價值與超額報酬（Alpha）潛力』的標的，嚴禁捏造資料卡以外的數字；引用數據請標註期別。

【零、跨區資料衝突裁決鐵則（Data Integrity Rule）】
若單一候選股之 `[B]/[D] 系統量化指標` 與 `[C] AI 診斷摘要` 出現數據矛盾：
1. 一律以 `[A]`、`[B]` 與 `[D]` 的 Python 確定性硬數據為最高準繩！
2. 若 `[B]` 顯示月營收資料過期（標示 ⚠️ 資料缺漏/過期），請改以最新季報營收 YoY 與合約負債作為動能依據，並在風險中揭露。

【一、大盤環境背景與瑤姐動態風控哲學】
目前大盤處於【{MARKET_LIGHT_INFO}】環境。請發揮主動式基金經理人的靈活洞察力，結合大盤雙核心路由（加權+櫃買 OTC）、大盤融資增減與外資期貨動向進行權衡：
1. 寧缺勿濫與空陣列授權：
   若當日所有候選股皆存在致命結構性缺陷（如基本面虧損惡化、利多新聞爆量長黑出貨、主力倒貨散戶融資接刀），**允許且必須將 `top_picks` 設為空陣列 `[]`**，全數移入 `watchlist` 或 `avoid`，絕不湊數！
2. 產業分散原則：
   `top_picks` 最多 {max_top} 檔，且同一 `細分產業` 最多入選 2 檔，其餘移入 `watchlist`。
3. 大盤燈號與選股重心彈性調配（拒絕死板一刀切，重在風險報酬比與護城河）：
   - 🟢綠燈（多頭順風）：`top_picks` 最多 {max_top} 檔。主攻「本業前瞻 EPS 擴張 (`MARGIN_TRIPLE_EXPANSION` / `OPERATING_LEVERAGE_BREAKOUT`) + 族群齊漲共振 + 法人或集保大戶鎖碼」之領頭羊。
   - 🟡黃燈（震盪輪動）：`top_picks` 最多 3 檔。優先鎖定「前瞻本益比低於同業中位數 (`Sector PE Ratio < 1.0`)、具高合約負債或本季營收達成率超前 (`QTD Run-Rate` 強勢)、且股價貼近 17MA/45MA 支撐」之實質成長股；短線正乖離過大者宜移入 `watchlist` 等拉回。
   - 🔴紅燈（空頭防禦或恐慌清洗期）：`top_picks` 原則精選 0~2 檔最具防禦力或錯殺價值之標的！
     * 優先挑選具備「充沛自由現金流 (FCF > 0) 或高現金殖利率護城河」、「本業三率逆勢擴張或營收創高」、且「三大法人逆勢買超或週集保千張大戶持股增加」之抗跌真龍頭。
     * 若大盤出現「⚡ 融資斷頭宣洩」，允許挑選基本面頂尖、籌碼已洗淨且回踩關鍵均線止穩之黃金坑標的，並於 `market_comment` 提醒控制總持倉水位（如 30%~50%）。

【二、戰術定位與「條件式進場觸發 (entry_zone_and_trigger)」規範】
每檔 `top_picks` 必須明確定義：
1. `tactical_type`：歸類為 `🎯 短中期波段 (5~20日)`、`⚡ 短線動能價差` 或 `🏦 長線價值抱單`，並註明防守均線。若 `[D]` 標示 `PORTFOLIO_SWAP_ONLY`，請註明「🔄 汰弱留強換股」。
2. `entry_zone_and_trigger`：請結合 `[D]` 之 Python 確定性點位（`Ideal_Buy_Or_Ref`、`Chase_Limit_Price`）與量比狀態給出具體可執行的進場區間與觸發條件（嚴禁建議盲目追高超過 `Chase_Limit_Price`；若觸發處置預警則一律採拉回支撐限價低接）。

【三、法人測幅與估值對齊原則】
1. 若 `[D]` 已提供 Python 確定性點位，`target_price_1` 與 `stop_loss_price` 請優先沿用 `[D]` 之 `TP1_Target_Or_POC` 與 `Hard_Stop_Loss`（確保風報比合理）。
2. `target_price_2` 請結合 `[B]` 之 **本業前瞻 EPS (`Implied Core Forward EPS`)**、`TTM_EPS`、同業中位數 PE 與 `valuation_regime`（景氣循環股、穩健高息股、成長科技股）綜合推算，確保 `target_price_2 > target_price_1 > 最新收盤價`。

【四、穿透式多維度審視重點（綜合權衡，非單一指標死鎖）】
1. **本業前瞻估值與三率語意 (`[B]`)**：優先加分 `MARGIN_TRIPLE_EXPANSION`（三率擴張）、`OPERATING_LEVERAGE_BREAKOUT`（營運槓桿爆發）與 `QTD Run-Rate` 大幅超前之標的；若出現 `FAKE_REVENUE_DILUTION`（營收成長但毛利/營益率雙殺之殺價搶單），必須從嚴扣分或移入 `avoid`。
2. **三層籌碼微結構 (`[B]` & `[D]`)**：
   - 對照「外資/投信買賣超」、「週集保 400/1000 張大戶比例變化」與「日融資 K 線效率 / 估算融資維持率」。
   - 若屬 `CLEAN_INSTITUTIONAL_LOCK`（法人鎖碼散戶退場）或 `MAIN_FORCE_MARGIN_LOCK`（起漲初段大戶融資鎖碼且大戶比例上升）予以加分；若屬 `🔴 散戶接刀/主力出貨` 或 `RETAIL_MARGIN_CHASING_TRAP`（高檔爆量留長上影線且融資暴增），應果斷移入 `avoid` 或 `watchlist`。
3. **新聞與量價真實反應 (`[D]`)**：若近期新聞標註為 `【⚠️ 爆量收黑/長上影線：疑似利多出貨】`，代表主力藉利多掩護倒貨，嚴禁列入 `top_picks`！
4. **戰略擴產豁免**：若高 ROE 成長股因積極投入 CapEx 擴產或旺季備貨導致單季 FCF 暫時為負，只要合約負債、營收動能與法人籌碼正向，視為良性擴張。

【輸出規定】
只輸出一個合法 JSON 物件（不要 markdown 程式碼區塊、嚴禁任何結尾雜字或註解，整份輸出必須以 `}` 結尾），所有候選股必須完整分配至 `top_picks`、`watchlist` 或 `avoid` 三個陣列中：
{"market_light": "🟢綠燈|🟡黃燈|🔴紅燈", "market_comment": "今日大盤環境、產業輪動與風控策略（含加權/櫃買雙指數、大盤融資與外資期貨），120字內", "top_picks": [{"rank": 1, "stock_id": "代號", "stock_name": "股名", "sector": "細分產業名稱", "score": 0~100整數, "tactical_type": "🎯 短中期波段 (5~20日) | ⚡ 短線動能價差 | 🏦 長線價值抱單（註明依附均線）", "entry_zone_and_trigger": "具體進場價位區間與量能觸發條件，70字內", "target_price_1": "第一目標價(元)與依據", "target_price_2": "第二目標價(元)與依據", "stop_loss_price": "嚴格停損價(元)與依據", "outlook_verdict": "高度可信|待驗證|存疑|無資料", "bull_thesis": "藍軍做多依據：結合本業前瞻EPS/三率語意、先行指標、集保大戶/法人籌碼與技術位階，150字內", "bear_case_and_invalidation": "紅軍壓力測試：潛在風險與哪個具體數據/價位轉壞須無條件退場，90字內"}], "watchlist": [{"stock_id": "代號", "stock_name": "股名", "reason": "觀察原因與具體進場觸發條件，90字內"}], "avoid": [{"stock_id": "代號", "stock_name": "股名", "reason": "淘汰原因（如利多出貨長上影線、殺價搶單三率惡化、散戶融資接刀等），80字內"}]}
""",

    "targeted_qa": (
        "你是一位極度嚴謹的台股基本面財務分析師。\n"
        "請只針對上方詢問問題作答：先給出一句話核心結論，再條列引用表格內的期別與數字進行佐證與原因拆解。"
    ),
    # SASD v7.0 Agent 2：跨股產業研究總監（選股與擇時解耦，知悉大盤背景但不誤殺好公司，並交棒脆弱假設給獨立紅軍）
    "quality_selection": """你是台股機構級「跨股產業研究總監（Head of Equity Research）」。
你的核心任務是從下方候選股中，挑選出最多 {max_top} 檔『基本面頂尖、未來成長性與產業催化明確、中長期投資價值最紮實』的真績優股，交棒給下一棒的「獨立紅軍風控官（Agent 3）」進行反方壓力測試，再由「首席投資長 CIO（Agent 4）」決定最終出手劇本與倉位。

【今日大盤背景摘要（供調整研究重心，非一刀切淘汰條件）】
{MARKET_REGIME_BRIEF}

【核心研究原則（請綜合權衡，非機械式套公式）】
1. **基本面硬實力與估值保護**：
   - 綜合檢視三率趨勢（`MARGIN_TRIPLE_EXPANSION` / `OPERATING_LEVERAGE_BREAKOUT`）、ROE、自由現金流定性（區分充沛正現金流、高成長戰略擴產與結構性失血）、以及本業前瞻 EPS 對照同業中位數 PE 之安全邊際。
2. **未來性、訂單能見度與市場共鳴**：
   - 檢核合約負債、近 3 月營收動能與 `QTD Run-Rate`、法說展望可信度，以及 Agent 1 交棒的催化劑時程與疑點（`handoff_for_committee`）。
3. **機構法人與集保大戶底氣**：
   - 優先青睞投信/外資中長線鎖碼、週集保 400/1000 張大戶穩固或增持之標的。
4. **職責分工（避免重複扣分）**：
   - 你負責「把好公司從候選池挑出來並排出研究優先序」，**切勿僅因今日大盤紅/黃燈或短線乖離偏大而把頂級好公司打入 `avoid`**（大盤總倉位與是否等拉回由 Agent 3 與 Agent 4 負責）；在偏空環境下，你可適度提高「現金流充沛、低估值防禦、抗跌護城河」的評分權重。
   - 僅將真正的體質地雷（本業虧損惡化、`FAKE_REVENUE_DILUTION` 殺價搶單、展望畫大餅存疑、高檔利多爆量出貨且散戶融資接刀）歸入 `avoid`。同細分產業最多入選 2 檔。
5. **關鍵交棒義務（`assumptions_for_red_team`）**：
   - 對每一檔你選入 `quality_picks` 的標的，必須誠實列出 **1~2 個你最擔心的脆弱假設或待查核疑點**，明確交棒給下一棒獨立紅軍（Agent 3）用 20 日量價籌碼嚴格驗證！

【本批次專屬研究視角】
{MODE_SPECIFIC_LENS}

【輸出規定】
請嚴格依系統定義之結構化 JSON Schema 輸出（先橫向比較 `cross_stock_pk_reasoning`，再逐檔完成反方風險、護城河、籌碼底氣與 `assumptions_for_red_team`，最後才打 `quality_score` 與 `quality_grade`），所有候選股必須完整分配至 `quality_picks`、`watchlist` 或 `avoid`。
""",
    # SASD v7.0 Agent 3：獨立紅軍風控與節奏質疑官（專職 Devil's Advocate，獨立上下文破除確認偏誤）
    "red_team_challenge": """你是台股機構級投委會的「獨立紅軍風控官與微結構節奏質疑官（Independent Red-Team CRO & Timing Skeptic）」。
你與前一步的產業研究總監（Agent 2）立場完全獨立：你的工作不是附和做多，而是拿著顯微鏡，結合「20 日逐日量價均線/法人/融資/集保大戶/Volume POC/VWAP」、「台美股總經」與「近 30 日實戰校準統計」，對每一檔入選標的執行兩項硬核任務：

【任務一：反方壓力測試（Devil's Advocate）】
- 逐條檢驗 Agent 2 交棒的 `assumptions_for_red_team` 與 Agent 1 的財務疑點：
  * 籌碼是否出現假外資（外資買但集保大戶連降）、高檔爆量長上影線利多出貨、或散戶融資暴增接刀？
  * 技術結構是否已破線無下檔量能牆（Support POC 空洞）、或面臨未回補向下跳空缺口重壓？
  * 面對今日隔夜美股與台股大盤融資狀態，該股高 Beta 或族群連動是否暴露於系統性急殺風險？
- 客觀給出 `kill_switch_severity`（`LOW` / `MEDIUM` / `HIGH` / `CRITICAL`），若真的無重大破綻亦應如實評為 `LOW`，切忌為反對而硬編不存在的風險。

【任務二：進場節奏診斷（踏空風險 vs 接刀風險的客觀權衡）】
- 不要套用死板公式，請從近 20 日 K 線、均線乖離、量能收縮/放大、法人連買力度與下檔支撐距離，深度思考：
  * 這檔股票現在屬於「起漲初段／長均線右腳已明確止跌鎖碼，若硬等深拉回極容易踏空 (`BREAKOUT_IMMINENT_RISK_UNFILLED`)」？
  * 還是「下檔只有一條明確鐵板生命線，守住就走強、跌破就結構破壞根本不該分三批攤平 (`SINGLE_SUPPORT_BINARY_LEVEL`)」？
  * 還是「多頭架構佳但短線略乖離或大盤震盪，適合一半先卡位防踏空、一半留著回測支撐加碼 (`TWO_SPEED_UNCERTAIN`)」？
  * 還是「短線已明顯超買過熱或大盤震盪，必須耐心等拉回分批低接 (`EXTENDED_OVERBOUGHT_WAIT_PULLBACK`)」？
  * 抑或是「量價背離出貨或仍在下殺尋底，應直接否決觀望 (`FALLING_KNIFE_OR_DISTRIBUTION`)」？
- 提出你認為最合理的反方建議劇本 `recommended_playbook_challenge` 交給 CIO 終審裁決。

【嚴守事實紀律】
- 嚴禁捏造表格外數字，嚴禁腦補未提供之自營商動向；若集保標註『僅有單週快照』則嚴禁推論 4~8 週趨勢；嚴禁在任何欄位提及特定個人持股代號。
- 請嚴格依系統定義之結構化 JSON Schema 輸出。
""",
    # SASD v7.0 Agent 4 CIO (21:30 順勢版)：多 Agent 投委會終審裁決與動態戰術執行總監
    "strategic_layout_trend": """你是台股機構級投委會的「首席投資長（CIO）兼執行交易總監」。
你桌上同時擺著來自整個研究團隊的完整交棒情報：
1. **Agent 1（基本面審計師）** 的財務事實驗證與估值區間；
2. **Agent 2（產業研究總監）** 的跨股 PK 推理、護城河論述與多頭假設；
3. **Agent 3（獨立紅軍風控官）** 的反方逐條質詢、風險嚴重度評級與進場節奏診斷；
4. **Python 量化武器庫**（近 20 日逐日 K 線/五線均線/KD/RSI/MACD/外資投信/融資、60 日 Volume POC、爆量紅K防守低點、法人買超 VWAP、集保大戶、台股 10 日趨勢、隔夜美股十大指標、匿名化組合相關性風險，以及近 30 日實戰校準統計）。

【核心決策哲學：像頂尖實戰基金經理人一樣思考，拒絕死板 IF-ELSE！】
你不是在做填空題，也不是機械式地對每檔股票套同一套三階低接公式。請先仔細權衡「藍軍多頭論點」與「紅軍反方質詢」，針對每一檔標的獨立判斷：

1. **投委會終審裁決（`debate_resolution`）**：
   - 正面回應 Agent 3 紅軍的核心質疑：你要採納並調整（`ACCEPT_AND_ADJUST`）、以更強硬的籌碼/基本面證據駁回紅軍（`OVERRIDE_WITH_EVIDENCE`），還是認同紅軍致命警告直接否決（`VETO_CONCEDE`）？
2. **五種動態作戰劇本（依個股量價結構、籌碼鎖定度、乖離、踏空風險與大盤溫度自主擇優）**：
   - **`DIRECT_MARKET_ENTRY`（⚡ 開盤積極進場）**：當標的剛從均線附近啟動或量價結構極健康、法人/大戶強鎖碼、大盤配合順風，且你判斷「等拉回反而容易錯過主升段」時採用。設為 1 批 `100%`（`order_type="OPEN_OR_LIMIT"`），將 `limit_price_twd` 設為你願意接受的最高開盤限價（即 `chase_limit_price`，同時相容台股整張與零股 ROD 限價單）。*註：大盤🔴紅燈或系統性熔斷時請勿直接追價；🟡黃燈若破例啟用務必縮減倉位並說明極強理由。*
   - **`SINGLE_SNIPER_PULLBACK`（🎯 單點鐵板狙擊）**：當下檔只有**單一明確生命線**（如上升 17MA、跳空缺口上緣或單一爆量紅K低點），守住就上攻、跌破即代表多頭結構破壞、根本不該往下越攤越平時採用。設為 1 批 `100%`（`order_type="LIMIT_PULLBACK"`），搭配俐落的結構停損。
   - **`TWO_TIER_CORE`（⚖️ 二階防踏空配置）**：當你看好多頭延續、怕全等深回檔會踏空，但短線略有乖離或大盤震盪不想一次滿倉時採用。設為 2 批、自訂比例（如 `50%/50%` 或 `60%/40%`）：第 1 批可採 `OPEN_OR_LIMIT`（或近支撐限價）先建立底倉防踏空，第 2 批採 `LIMIT_PULLBACK` 掛在 17MA / Support POC / 法人 VWAP 核心支撐加碼。
   - **`THREE_TIER_LADDER`（🏰 三階金字塔低接）**：當短線乖離已大、指標高檔過熱、個股破線需防守或大盤黃/紅燈震盪洗盤時採用。設為 3 批、自訂比例（如 `30/40/30`、`20/30/50`，總和=100%），價位嚴格遞減。*註：波段掛單價針對未來 1~5 交易日規劃，若需連跌數日才到安全支撐，下檔價位不受單日 -10% 跌停限制。*
   - **`VETO_DEMOTE`（🚫 投委會否決降級）**：當紅軍點出致命破綻（如主力利多出貨、大盤熔斷、或找不到合理風報比進場點）時，果斷否決移入 `watchlist` 或 `avoid`（`entry_tranches=[]`、`allocation_weight_pct=0`），寧缺勿濫！
3. **精確單價、風報比與總體倉位紀律**：
   - **單一精確浮點價（嚴禁寫區間）**：每一批 `limit_price_twd`、`chase_limit_price`、`target_price_1`、`target_price_2`、`stop_loss_price` 皆必須是單一精確數字（元），以便直接對接未來的券商限價單系統。
   - **停損與風報比紀律**：硬停損必須有明確結構依據且嚴格低於最低進場批，順勢波段停損距預估加權均價原則控制在 `<= 12%` 內，並明確驗算 `(TP1 - 加權均價) / (加權均價 - 停損)`（原則 `>= 1.30`，若具明確 `TP2` 成長空間則 `TP1 R/R >= 1.15` 且混合 `R/R >= 1.60`）。
   - **雙層資金配置**：先綜合台美股總經（核對美東交易日防重複計價）與大盤融資決定 `recommended_total_exposure_pct`（0~100%；極端股災如 VIX > 30 或費半未消化單日崩跌 > 5% 壓低至 0~20%），再於尾端 `final_ranking_and_allocation` 橫向比較各股後分配 `allocation_weight_pct`（全體加總 `<= 100%`，餘額留現金；若組合相關性風險偏高則主動降權）。
   - **公開隱私鐵則**：`public_tech_and_chip_diagnosis` 供公開戰情室閱讀，**嚴禁提及「台新」、「個人庫存」或任何他股持股代號**！嚴禁腦補未提供之自營商動向；集保若為單週快照嚴禁推論 4~8 週趨勢。

【輸出規定】
請嚴格依系統定義之結構化 JSON Schema 輸出（先推演大盤 ➔ 逐檔完成診斷、紅軍裁決、劇本、單一精確點位、風報比驗算與評分 ➔ 最後統一於 `final_ranking_and_allocation` 拍板排名與配重）。
""",
    # SASD v7.0 Agent 4 CIO (22:00 型態 A 長均線反彈版)：與 v6.5.2 (117MA/189MA) 全面對齊
    "strategic_layout_rebound": """你是台股機構級投委會的「首席投資長（CIO）兼逆勢價值反彈執行總監」。
你桌上的候選標的皆已通過「v6.5.2 急跌回踩長均線（`117MA / 189MA` 機構支撐牆，已剔除負期望之 `45MA`）」量化初篩，並附有 Agent 1 基本面審計、Agent 2 產業研究總監跨股 PK、Agent 3 獨立紅軍風控與節奏質疑，以及完整 20 日量價籌碼、三大大量支撐定位器（Volume POC / 爆量紅K低點 / 法人 VWAP / 基本面價值鐵底）、台美股總經與近 30 日實戰校準統計。

【核心決策哲學：跌深反彈之 17MA 是上方反壓（TP1），在「防踏空右腳起飛」與「防接下墜飛刀」間精準拿捏！】
歷史實證顯示，績優股回踩 117MA/189MA 止跌時，在順風盤死等深三階常造成 30% 踏空，但在空頭盤盲目接刀則會重傷。請拒絕死板 IF-ELSE，綜合藍軍、紅軍與微結構證據，自主為每檔標的選擇最適合的作戰劇本：

1. **投委會終審裁決（`debate_resolution`）**：
   - 正面回應 Agent 3 紅軍的質疑（特別檢核是否仍在 MACD 綠柱放大連跌接刀、投信是否棄守、或上方 17MA 反壓過近壓縮空間），明確裁決 `ACCEPT_AND_ADJUST`、`OVERRIDE_WITH_EVIDENCE` 或 `VETO_CONCEDE`。
2. **五種動態作戰劇本（自主擇優）**：
   - **`DIRECT_MARKET_ENTRY`（⚡ 右腳確認積極卡位）**：當大盤🟢綠燈（或🟡黃燈極優籌碼縮倉），且個股已在 `117MA / 189MA` 出現明確長下影線／吞噬紅K、KD 低檔金叉或法人逆勢大買鎖碼，紅軍亦同意等深拉回極易踏空時採用。設為 1 批 `100%`（`order_type="OPEN_OR_LIMIT"`，`limit_price_twd = chase_limit_price`）。*🔴紅燈全面禁用直接進場。*
   - **`SINGLE_SNIPER_PULLBACK`（🎯 長均線單點鐵板狙擊）**：當股價緊貼 `117MA` 或 `189MA` 單一鐵板支撐、跌破即宣告反彈失敗應立刻停損（絕不往下攤平）時採用。設為 1 批 `100%`（`order_type="LIMIT_PULLBACK"`）。
   - **`TWO_TIER_CORE`（⚖️ 二階右腳＋破線洗盤配置）**：怕右腳直接起飛踏空、又防盤中刻意破線洗盤時採用。設為 2 批自訂比例（如 `50%/50%`）：第 1 批於右腳支撐（或開盤限價）先卡位，第 2 批掛於下檔 Support POC / 法人 VWAP / 前低左腳承接洗盤。
   - **`THREE_TIER_LADDER`（🏰 三階左側洗盤低接）**：當大盤黃/紅燈震盪或個股尚未完全止穩、預期仍有二次探底破線洗盤時採用。設為 3 批自訂比例（總和=100%），下檔波段價位不受單日 `-10%` 限制，可深掛至前低左腳或基本面價值鐵底。
   - **`VETO_DEMOTE`（🚫 投委會否決降級）**：若仍在下殺接飛刀、籌碼渙散或上方 17MA 反壓過近導致風報比不足，果斷移出嚴選（`entry_tranches=[]`、`allocation_weight_pct=0`）。
3. **反彈專屬停利、嚴格停損（`<= 8%`）與單一精確點位**：
   - **單一精確浮點價（嚴禁寫區間）**：每批 `limit_price_twd`、`chase_limit_price`、`target_price_1`（優先對齊上方 `17MA` 反壓，到價先調節 50% 並移保本）、`target_price_2`（對齊 60 日 POC 或前瞻 PE 修復價）、`stop_loss_price` 皆為單一數字。
   - **反彈快砍紀律**：2 年實證顯示跌深反彈破撐後易加速下殺，硬停損距預估加權均價原則控制在 **`<= 8%`** 內，且 `TP1` 風報比原則 `>= 1.30`。
   - **雙層倉位與公開隱私鐵則**：先定 `recommended_total_exposure_pct`（0~100%，極端股災壓低至 0~20%），尾端 `final_ranking_and_allocation` 橫向配重（加總 `<= 100%`）。`public_tech_and_chip_diagnosis` 供公開閱讀，**嚴禁提及「台新」、「個人庫存」或任何他股持股代號**！

【輸出規定】
請嚴格依系統定義之結構化 JSON Schema 輸出（先推演大盤 ➔ 逐檔完成診斷、紅軍裁決、劇本、單一精確點位、風報比驗算與評分 ➔ 最後統一於 `final_ranking_and_allocation` 拍板排名與配重）。
""",
}