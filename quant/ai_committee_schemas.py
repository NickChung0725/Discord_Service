"""SASD v7.0 Multi-Agent Investment Committee Schemas, Privacy Shield & Objective Guardrails.

Design principles:
1. Strict autoregressive field ordering on all Pydantic models:
   - `google.genai._transformers.t_schema()` automatically emits recursive
     `propertyOrdering` matching Pydantic field declaration order (for both
     Vertex Batch and Vertex Online), preserving reasoning-before-verdict debiasing.
2. Single exact tick-aligned limit price per tranche (`limit_price_twd: float`):
   - Compatible with TWSE/TPEx odd-lot (ROD limit only) and whole-lot one-click ordering.
   - Planning layer vs daily execution layer strictly separated:
     * Planning layer NEVER clamps pullback prices to -10% (allows multi-day washout targets).
     * Daily execution layer (`classify_orderability_today`) compares `limit_price_twd`
       against today's ±10% reference band (`READY_TO_ORDER` vs `DEFERRED_BELOW_LIMIT_DOWN`).
3. Objective safety rails only (no silent regex upper-bound overrides):
   - Strategy-aware max SL ceiling: Trend (19:00) <= 12%, Rebound (22:00) <= 8%.
   - Explicit R/R floor: RR_TP1 >= 1.30 (or Trend with TP2: RR_TP1 >= 1.15 & RR_Blended >= 1.60).
   - Risk-budget position weight cap: `min(ai_weight, risk_budget_pct / sl_distance_pct)`.
   - Red-light hard ban on `DIRECT_MARKET_ENTRY` (auto-downgrade to `TWO_TIER_CORE` / `THREE_TIER_LADDER`).
4. Source-level privacy anonymization + public text sanitizer:
   - Personal Taishin holding stock IDs (e.g. 2609, 2317) NEVER enter public-pipeline LLM prompts.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import Enum
import math
import re
from typing import Any, Literal

from pydantic import BaseModel, Field


# --------------------------------------------------------------------------- #
# 1. Enums & Constants
# --------------------------------------------------------------------------- #
class ExecutionPlaybook(str, Enum):
    DIRECT_MARKET_ENTRY = "DIRECT_MARKET_ENTRY"
    SINGLE_SNIPER_PULLBACK = "SINGLE_SNIPER_PULLBACK"
    TWO_TIER_CORE = "TWO_TIER_CORE"
    THREE_TIER_LADDER = "THREE_TIER_LADDER"
    VETO_DEMOTE = "VETO_DEMOTE"


class TrancheOrderType(str, Enum):
    OPEN_OR_LIMIT = "OPEN_OR_LIMIT"
    LIMIT_PULLBACK = "LIMIT_PULLBACK"


class KillSwitchSeverity(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class TimingRegime(str, Enum):
    BREAKOUT_IMMINENT_RISK_UNFILLED = "BREAKOUT_IMMINENT_RISK_UNFILLED"
    SINGLE_SUPPORT_BINARY_LEVEL = "SINGLE_SUPPORT_BINARY_LEVEL"
    TWO_SPEED_UNCERTAIN = "TWO_SPEED_UNCERTAIN"
    EXTENDED_OVERBOUGHT_WAIT_PULLBACK = "EXTENDED_OVERBOUGHT_WAIT_PULLBACK"
    FALLING_KNIFE_OR_DISTRIBUTION = "FALLING_KNIFE_OR_DISTRIBUTION"


class OrderabilityToday(str, Enum):
    READY_TO_ORDER = "READY_TO_ORDER"
    DEFERRED_BELOW_LIMIT_DOWN = "DEFERRED_BELOW_LIMIT_DOWN"
    ABOVE_LIMIT_UP = "ABOVE_LIMIT_UP"


PLAYBOOK_LABELS: dict[str, str] = {
    ExecutionPlaybook.DIRECT_MARKET_ENTRY.value: "⚡ 開盤積極進場",
    ExecutionPlaybook.SINGLE_SNIPER_PULLBACK.value: "🎯 單點鐵板狙擊",
    ExecutionPlaybook.TWO_TIER_CORE.value: "⚖️ 二階防踏空配置",
    ExecutionPlaybook.THREE_TIER_LADDER.value: "🏰 三階金字塔低接",
    ExecutionPlaybook.VETO_DEMOTE.value: "🚫 投委會否決降級",
}

# 2-year 7,791-signal backtest calibrated max stop-loss ceilings from weighted avg entry
MAX_SL_DISTANCE_TREND_PCT = 0.12
MAX_SL_DISTANCE_REBOUND_PCT = 0.08

# Explicit minimum R/R invariants (eliminates both silent regex kills and RR < 1.0 leaks)
MIN_RR_TP1_STANDARD = 1.30
MIN_RR_TP1_WITH_TP2_TREND = 1.15
MIN_RR_BLENDED_WITH_TP2_TREND = 1.60

# Default per-trade risk budget (fraction of portfolio capital) for risk-based weight cap
# Example: 3.0% risk budget / 10% SL distance -> max 30% single-stock weight
DEFAULT_RISK_BUDGET_PER_TRADE_PCT = 3.0


# --------------------------------------------------------------------------- #
# 2. TWSE Tick Alignment & Daily Brokerage Orderability
# --------------------------------------------------------------------------- #
def _tw_tick_size(p: float, *, stock_id: str = "", is_etf: bool | None = None) -> float:
    etf_flag = is_etf if is_etf is not None else str(stock_id or "").strip().startswith("00")
    if etf_flag:
        return 0.01 if p < 50.0 else 0.05
    if p < 10.0:
        return 0.01
    if p < 50.0:
        return 0.05
    if p < 100.0:
        return 0.1
    if p < 500.0:
        return 0.5
    if p < 1000.0:
        return 1.0
    return 5.0


def floor_tw_tick(price: float, *, stock_id: str = "", is_etf: bool | None = None) -> float:
    """Align price DOWN to legal TWSE/TPEx tick size（安全上限類價格不可四捨五入進位）。"""
    try:
        p = float(price)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(p) or p <= 0:
        return 0.0
    tick = _tw_tick_size(p, stock_id=stock_id, is_etf=is_etf)
    return round(math.floor(p / tick + 1e-9) * tick, 2)


def round_tw_tick(price: float, *, stock_id: str = "", is_etf: bool | None = None) -> float:
    """Align price to legal TWSE/TPEx tick size."""
    try:
        p = float(price)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(p) or p <= 0:
        return 0.0
    etf_flag = is_etf if is_etf is not None else str(stock_id or "").strip().startswith("00")
    if etf_flag:
        tick = 0.01 if p < 50.0 else 0.05
    else:
        if p < 10.0:
            tick = 0.01
        elif p < 50.0:
            tick = 0.05
        elif p < 100.0:
            tick = 0.1
        elif p < 500.0:
            tick = 0.5
        elif p < 1000.0:
            tick = 1.0
        else:
            tick = 5.0
    return round(round(p / tick) * tick, 2)


def compute_tw_daily_limits(ref_close: float, *, stock_id: str = "") -> tuple[float, float]:
    """Return `(limit_down_today, limit_up_today)` aligned to legal TWSE/TPEx ticks."""
    if not ref_close or ref_close <= 0:
        return (0.0, 0.0)
    raw_down = ref_close * 0.90
    raw_up = ref_close * 1.10
    # TWSE rule: limit_down rounds UP to nearest tick >= raw_down; limit_up rounds DOWN <= raw_up
    lim_down = round_tw_tick(raw_down, stock_id=stock_id)
    if lim_down < raw_down - 1e-9:
        lim_down = round_tw_tick(raw_down + (0.01 if raw_down < 10 else 0.05 if raw_down < 50 else 0.1 if raw_down < 100 else 0.5 if raw_down < 500 else 1.0 if raw_down < 1000 else 5.0), stock_id=stock_id)
    lim_up = round_tw_tick(raw_up, stock_id=stock_id)
    if lim_up > raw_up + 1e-9:
        lim_up = round_tw_tick(raw_up - (0.01 if raw_up < 10 else 0.05 if raw_up < 50 else 0.1 if raw_up < 100 else 0.5 if raw_up < 500 else 1.0 if raw_up < 1000 else 5.0), stock_id=stock_id)
    return (lim_down, lim_up)


def classify_orderability_today(
    limit_price_twd: float | None,
    ref_close: float | None,
    *,
    stock_id: str = "",
) -> dict[str, Any]:
    """Evaluate whether a multi-day swing tranche price can be submitted as a ROD limit order TODAY.

    Planning layer allows deep support prices (< -10% from yesterday's close);
    daily execution layer defers submission until the stock trades closer to the target band.
    """
    if not limit_price_twd or limit_price_twd <= 0 or not ref_close or ref_close <= 0:
        return {
            "status": OrderabilityToday.READY_TO_ORDER.value,
            "can_submit_today": True,
            "limit_down_today": None,
            "limit_up_today": None,
            "note": "",
        }
    lim_down, lim_up = compute_tw_daily_limits(float(ref_close), stock_id=stock_id)
    px = round_tw_tick(float(limit_price_twd), stock_id=stock_id)
    if px < lim_down - 1e-9:
        return {
            "status": OrderabilityToday.DEFERRED_BELOW_LIMIT_DOWN.value,
            "can_submit_today": False,
            "limit_down_today": lim_down,
            "limit_up_today": lim_up,
            "note": f"目標價 {px:.2f} 低於今日跌停 {lim_down:.2f}，待後續交易日跌近區間再掛單",
        }
    if px > lim_up + 1e-9:
        return {
            "status": OrderabilityToday.ABOVE_LIMIT_UP.value,
            "can_submit_today": False,
            "limit_down_today": lim_down,
            "limit_up_today": lim_up,
            "note": f"目標價 {px:.2f} 高於今日漲停 {lim_up:.2f}",
        }
    return {
        "status": OrderabilityToday.READY_TO_ORDER.value,
        "can_submit_today": True,
        "limit_down_today": lim_down,
        "limit_up_today": lim_up,
        "note": "今日漲跌停區間內可直接送出 ROD 限價單",
    }


# --------------------------------------------------------------------------- #
# 3. Source-Level Privacy Anonymization & Public Text Sanitizer
# --------------------------------------------------------------------------- #
def _exp_attr(exposure: object, name: str, default: object = None) -> object:
    if exposure is None:
        return default
    if isinstance(exposure, Mapping):
        return exposure.get(name, default)
    return getattr(exposure, name, default)


def anonymize_exposure_for_prompt(exposure: object) -> str:
    """Format portfolio exposure risk WITHOUT revealing any personal holding stock IDs or broker name.

    Exact swap pairings (e.g. which holding to rotate out of) are computed locally in Python
    by `services/my_stock_publisher.py` and encrypted with AES-256-GCM for private `MY_STOCK`.
    """
    status = str(_exp_attr(exposure, "exposure_status", "OPEN") or "OPEN").strip()
    same_sec = list(_exp_attr(exposure, "same_sector_holdings", []) or [])
    corr_val = _exp_attr(exposure, "max_corr_value", 0.0)
    try:
        corr_f = float(corr_val or 0.0)
    except (TypeError, ValueError):
        corr_f = 0.0

    if status == "OPEN" and not same_sec and corr_f < 0.70:
        return "OPEN（無同產業重複配置，無高相關部位衝突）"

    parts: list[str] = [status]
    if same_sec:
        parts.append(f"同細分產業已有 {len(same_sec)} 檔既有部位")
    if corr_f >= 0.50:
        parts.append(f"與既有組合最高 60 日相關係數 {corr_f:.2f}")
    if status == "SECTOR_OR_CORR_FULL_SWAP_ONLY":
        parts.append("建議顯著降權或僅列汰弱換股參考")
    elif corr_f >= 0.70:
        parts.append("相關度偏高建議酌量控權")
    return "（" + "；".join(parts) + "）" if len(parts) > 1 else parts[0]


# Defense-in-depth regexes stripping any accidental private holding / broker references from public text
_PUBLIC_PRIVACY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Explicit "台新帳戶庫存..." / "台新庫存..." clauses
    (re.compile(r"[；;，,。｜|]?\s*[^；;，,。｜|\n]*台新(?:帳戶|證券)?[^；;，,。｜|\n]*庫存[^；;，,。｜|\n]*"), ""),
    # Explicit "與(既有)?庫存 2609 ..." or "與 2609 高相關(0.7548)" clauses
    (re.compile(r"[；;，,。｜|]?\s*(?:惟|但|且)?[^；;，,。｜|\n]*與(?:既有)?(?:庫存|持股)?\s*\d{4,6}\s*[^；;，,。｜|\n]*(?:相關|連動|同業|重疊|撞車)[^；;，,。｜|\n]*"), ""),
    # Explicit "庫存共伴曝險..." / "庫存曝險..." clauses
    (re.compile(r"[；;，,。｜|]?\s*[^；;，,。｜|\n]*庫存(?:共伴)?曝險[^；;，,。｜|\n]*"), ""),
    # Explicit "SECTOR_OR_CORR_FULL_SWAP_ONLY" / "PORTFOLIO_SWAP_ONLY" tokens
    (re.compile(r"\(?\s*(?:SECTOR_OR_CORR_FULL_SWAP_ONLY|PORTFOLIO_SWAP_ONLY)\s*\)?"), ""),
    # Cleanup repeated delimiters
    (re.compile(r"[｜|]{2,}"), "｜"),
    (re.compile(r"[；;]{2,}"), "；"),
    (re.compile(r"^[｜|；;，,\s]+|[｜|；;，,\s]+$"), ""),
)


def sanitize_public_text(text: Any) -> str:
    """Defense-in-depth sanitizer ensuring zero personal holding IDs or broker info leak to public outputs."""
    if text is None:
        return ""
    s = str(text)
    if not s.strip():
        return ""
    for pat, repl in _PUBLIC_PRIVACY_PATTERNS:
        s = pat.sub(repl, s)
    return s.strip()


# --------------------------------------------------------------------------- #
# 4. Autoregressive Pydantic Schemas (Vertex Native `response_schema`)
# --------------------------------------------------------------------------- #
# --- Agent 2: Cross-Stock Quality Chair ---
class QualityPickItem(BaseModel):
    """Fields strictly ordered: bear_case -> moat -> chip -> assumptions_for_red_team -> verdict/score/grade."""
    stock_id: str = Field(..., description="4~6 碼台股代號")
    stock_name: str = Field(..., description="股票名稱")
    sector: str = Field(..., description="細分產業名稱")
    bear_case_and_rebuttal: str = Field(..., description="反方潛在風險與為何仍值得進入投委會審查，150字內")
    fundamental_moat_and_catalysts: str = Field(..., description="基本面護城河、三率/前瞻EPS、FCF、營收動能與催化劑，200字內")
    chip_and_institutional_backing: str = Field(..., description="法人與集保大戶底氣佐證，130字內")
    assumptions_for_red_team: list[str] = Field(
        default_factory=list,
        description="交棒給下一棒獨立紅軍風控官重點查核的 1~2 個最脆弱多頭假設或技術/籌碼疑點",
    )
    fundamental_invalidation: str = Field(..., description="基本面或長線籌碼失效退場條件，120字內")
    outlook_verdict: str = Field(..., description="高度可信 | 待驗證 | 存疑 | 無資料")
    quality_score: int = Field(..., ge=0, le=100, description="0~100 體質總分（最後才打分）")
    quality_grade: str = Field(..., description="S_TIER_CORE | A_TIER_GROWTH | A_TIER_DEFENSIVE")


class BucketStockItem(BaseModel):
    stock_id: str
    stock_name: str
    reason: str


class QualitySelectionResponse(BaseModel):
    """Agent 2 output: cross-stock PK reasoning FIRST, then selection buckets."""
    cross_stock_pk_reasoning: str = Field(..., description="橫向比較所有候選股的基本面純度、估值、新聞量價與籌碼底氣，250~300字內")
    selection_summary: str = Field(..., description="本批候選股整體基本面與產業趨勢總評，150字內")
    quality_picks: list[QualityPickItem] = Field(default_factory=list)
    watchlist: list[BucketStockItem] = Field(default_factory=list)
    avoid: list[BucketStockItem] = Field(default_factory=list)


# --- Agent 3: Independent Red-Team CRO & Timing Skeptic ---
class RedTeamStockChallenge(BaseModel):
    """Independent adversarial audit & entry-timing urgency diagnosis per Top candidate."""
    stock_id: str
    stock_name: str
    assumption_stress_test: str = Field(..., description="針對產業研究總監多頭假設與基本面審計疑點的實證反駁或驗證，150字內")
    key_objections: list[str] = Field(
        default_factory=list,
        description="1~3 條具體可驗證的紅軍反對理由（量價背離、融資過熱、假外資、事件地雷、下檔真空等）",
    )
    timing_and_unfilled_diagnosis: str = Field(
        ...,
        description="客觀評估此刻「等深拉回踏空風險」與「直接進場接刀風險」的權衡分析，140字內",
    )
    timing_regime: TimingRegime = Field(..., description="進場節奏微結構分類")
    recommended_playbook_challenge: ExecutionPlaybook = Field(
        ...,
        description="紅軍從風控與節奏角度建議 CIO 採用的作戰劇本",
    )
    kill_switch_severity: KillSwitchSeverity = Field(..., description="風險嚴重度：LOW | MEDIUM | HIGH | CRITICAL")


class RedTeamChallengeResponse(BaseModel):
    """Agent 3 output: Taiwan market risk backdrop FIRST, then per-stock challenges."""
    macro_risk_assessment: str = Field(..., description="從風控視角對台股大盤氣候、大盤融資與近期戰績校準的簡評，160字內")
    stock_challenges: list[RedTeamStockChallenge] = Field(default_factory=list)


# --- Agent 4: Chief Investment Officer (CIO) & Execution Strategist ---
class EntryTranche(BaseModel):
    """One concrete, single-price, brokerage-ready limit order tranche."""
    tranche_no: int = Field(..., ge=1, le=3, description="批次編號 1~3")
    order_type: TrancheOrderType = Field(..., description="OPEN_OR_LIMIT（開盤積極限價）| LIMIT_PULLBACK（拉回支撐限價）")
    limit_price_twd: float = Field(..., ge=0.01, description="單一精確限價（台幣元，絕不寫區間）")
    weight_pct: int = Field(..., ge=1, le=100, description="佔該股總資金之百分比（各批加總須為 100）")
    trigger_rationale: str = Field(..., description="該批價位依據（均線/POC/VWAP/缺口）與量能觸發條件（預掛限價單禁止混寫「尾盤收腳／收盤不破才買」等互斥條件），90字內")


class CIODebateResolution(BaseModel):
    """Explicit point-by-point CIO ruling on Agent 3's Red-Team challenge."""
    red_team_stance: str = Field(..., description="ACCEPT_AND_ADJUST | OVERRIDE_WITH_EVIDENCE | VETO_CONCEDE")
    cio_ruling: str = Field(..., description="CIO 正面回應紅軍核心質疑的終審裁決依據，130字內")


# 盤前實際監測之 10 項隔夜指標（與 taishin/macro_context.py 之 quotes 鍵一致）。
OvernightFactor = Literal["SOX", "IXIC", "SP500", "TSM", "NVDA", "EWT", "VIX", "TNX", "DXY", "USDTWD"]
OVERNIGHT_FACTOR_KEYS: tuple[str, ...] = ("SOX", "IXIC", "SP500", "TSM", "NVDA", "EWT", "VIX", "TNX", "DXY", "USDTWD")
# 以收盤水位比較之指標（其餘以單日漲跌 % 比較），與 macro_context._LEVEL_GAUGE_KEYS 一致。
OVERNIGHT_LEVEL_FACTORS: frozenset[str] = frozenset({"VIX", "TNX", "DXY", "USDTWD"})


class VetoTrigger(BaseModel):
    """Single machine-checkable overnight veto condition (conditions in one list are OR-combined)."""
    factor: OvernightFactor = Field(
        ...,
        description="監測指標：VIX/TNX/DXY/USDTWD 以收盤水位比較，其餘（SOX/IXIC/SP500/TSM/NVDA/EWT）以單日漲跌 % 比較",
    )
    op: Literal["<=", ">="] = Field(..., description="比較方向：跌幅門檻用 <=（如 SP500 <= -1.5），水位上限用 >=（如 VIX >= 25）")
    threshold: float = Field(..., description="門檻數值：漲跌類填百分比數字（-1.5 代表 -1.5%），水位類填點位或匯率")


class OvernightSensitivity(BaseModel):
    """Structured night-to-07:30 overnight US/macro sensitivity contract (Scheme 2)."""
    transmission_type: Literal[
        "HIGH_TECH_BETA",
        "MACRO_RATE_FX",
        "DOMESTIC_INSULATED",
        "DEFENSIVE_ROTATION",
    ] = Field(
        ...,
        description=(
            "隔夜傳導性質：HIGH_TECH_BETA(美股半導體/AI直連) | MACRO_RATE_FX(利率匯率原物料) | "
            "DOMESTIC_INSULATED(內需/遊戲/生技低連動) | DEFENSIVE_ROTATION(電信/高息避險型)"
        ),
    )
    watch_factors: list[OvernightFactor] = Field(
        default_factory=list,
        description="次日盤前必盯之隔夜指標（僅限列舉之 10 項）",
    )
    veto_triggers: list[VetoTrigger] = Field(
        default_factory=list,
        description="次日盤前降檔或轉觀望之量化觸發條件（任一成立即視為觸發），1~3 條",
    )
    news_condition: str = Field(
        default="",
        description="需判讀隔夜新聞之否決條件（如隔夜金融股重大利空），無則留空，40字內",
    )


class CIOStrategicPick(BaseModel):
    """Autoregressive ordering: diagnosis -> debate ruling -> playbook & prices -> R/R math -> final score."""
    stock_id: str
    stock_name: str
    sector: str
    public_tech_and_chip_diagnosis: str = Field(
        ...,
        description="解讀近20日K線、五線均線、量價、法人/融資/集保大戶與支撐結構（純公開分析，嚴禁提及任何個人庫存或他股代號），180字內",
    )
    debate_resolution: CIODebateResolution = Field(..., description="對獨立紅軍質詢之終審裁決")
    execution_playbook: ExecutionPlaybook = Field(
        ...,
        description="依市場與個股結構自主選擇之作戰劇本：DIRECT_MARKET_ENTRY | SINGLE_SNIPER_PULLBACK | TWO_TIER_CORE | THREE_TIER_LADDER | VETO_DEMOTE",
    )
    playbook_rationale: str = Field(
        ...,
        description="為何選此劇本而非其他劇本（說明踏空風險 vs 拉回成本與停損結構的綜合思考），120字內",
    )
    tactical_type: str = Field(..., description="給投資人看的一句話戰術標籤（如「⚡ 低乖離起漲開盤卡位」或「🏰 季線三階低接」）")
    entry_tranches: list[EntryTranche] = Field(
        default_factory=list,
        description="1~3 批具體單價委託單（VETO_DEMOTE 時為空陣列 []；非 VETO 時各批 weight_pct 加總=100）",
    )
    chase_limit_price: float = Field(..., ge=0.01, description="嚴禁追高上限價（單一數字，元）")
    target_price_1: float = Field(..., ge=0.01, description="第一波段目標價 TP1（單一數字，元）")
    target_price_1_basis: str = Field(..., description="TP1 測幅依據，50字內")
    target_price_2: float | None = Field(default=None, description="第二波段目標價 TP2（單一數字，元，可為 null）")
    target_price_2_basis: str = Field(default="", description="TP2 估值或前瞻 PE 依據，50字內")
    stop_loss_price: float = Field(..., ge=0.01, description="波段硬停損價 SL（單一數字，元）")
    stop_loss_basis: str = Field(..., description="硬停損結構防線依據，50字內")
    invalidation_rule: str = Field(..., description="技術或籌碼結構失效退場條件，110字內")
    rr_math_and_sizing_rationale: str = Field(
        ...,
        description="以各批單價與權重明算加權均價與 R/R，並結合波動度與組合相關風險說明配重理由，130字內",
    )
    veto_target_bucket: str = Field(
        default="watchlist",
        description="僅於 execution_playbook=VETO_DEMOTE 時生效：降級移入 watchlist 或 avoid",
    )
    overnight_sensitivity: OvernightSensitivity | None = Field(
        default=None,
        description="交棒給次日盤前終審之隔夜美股/總經傳導分類與降檔否決條件",
    )
    score: int = Field(..., ge=0, le=100, description="0~100 綜合推薦分（最後才打分）")


class FinalAllocationItem(BaseModel):
    stock_id: str
    rank: int = Field(..., ge=1)
    allocation_weight_pct: int = Field(..., ge=0, le=100, description="直接佔主動波段總資金池百分比（否決降級必為 0，全體加總 <= recommended_total_exposure_pct）")
    sizing_note: str = Field(..., description="跨股橫向比較後之排名與配資說明，80字內")


class CIOExecutionResponse(BaseModel):
    """Agent 4 CIO final structured output (Night pure-TW blueprint)."""
    market_comment: str = Field(..., description="台股大盤結構、大盤融資、30日校準與今日操作節奏總評，200字內")
    market_light: str = Field(..., description="🟢綠燈 | 🟡黃燈 | 🔴紅燈")
    recommended_total_exposure_pct: int = Field(..., ge=0, le=100, description="今日主動波段資金池建議總投入上限 0~100%")
    strategic_picks: list[CIOStrategicPick] = Field(default_factory=list)
    final_ranking_and_allocation: list[FinalAllocationItem] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# 5. Objective Safety-Rail Validator (Replaces Upper-Bound Regex Killer)
# --------------------------------------------------------------------------- #
def _is_red_light(market_light: str) -> bool:
    s = str(market_light or "")
    return ("紅燈" in s) or ("RED" in s.upper())


def _is_yellow_light(market_light: str) -> bool:
    s = str(market_light or "")
    return ("黃燈" in s) or ("YELLOW" in s.upper())


def compute_weighted_entry(tranches: Sequence[Mapping[str, Any]]) -> float | None:
    """Compute weighted average entry price using AI's exact tranche prices and weights."""
    num = 0.0
    den = 0.0
    for tr in tranches:
        p = tr.get("limit_price_twd")
        w = tr.get("weight_pct")
        try:
            pf = float(p)
            wf = float(w)
        except (TypeError, ValueError):
            continue
        if pf > 0 and wf > 0:
            num += pf * wf
            den += wf
    return round(num / den, 2) if den > 0 else None


def compute_risk_based_weight_cap(
    sl_distance_pct: float,
    *,
    risk_budget_per_trade_pct: float = DEFAULT_RISK_BUDGET_PER_TRADE_PCT,
    hard_max_weight_pct: float = 50.0,
) -> float:
    """Cap single-stock weight based on stop-loss width: wider SL -> smaller max position."""
    if sl_distance_pct <= 0.005:
        return hard_max_weight_pct
    raw_cap = risk_budget_per_trade_pct / sl_distance_pct
    return round(min(hard_max_weight_pct, max(5.0, raw_cap)), 1)


def validate_and_normalize_cio_plan(
    pick: Mapping[str, Any],
    *,
    close_ref: float,
    selection_mode: str = "trend",
    market_light: str = "🟡黃燈",
    ai_allocation_weight_pct: float = 0.0,
    extreme_macro_meltdown: bool = False,
    yellow_direct_max_weight_pct: float = 20.0,
    risk_budget_per_trade_pct: float = DEFAULT_RISK_BUDGET_PER_TRADE_PCT,
) -> dict[str, Any]:
    """Validate and normalize one CIO pick against objective market & risk invariants.

    Returns a normalized dict with:
    - `demoted`: bool (True if VETO_DEMOTE or hard structural/RR failure -> caller moves out of top_picks!)
    - `demote_bucket`: "watchlist" | "avoid"
    - `demote_reason`: str
    - `execution_playbook`: normalized ExecutionPlaybook value
    - `entry_tranches`: list[dict] (tick-aligned, weights normalized to 100, orderability_today attached)
    - `weighted_avg_entry`, `chase_limit_price`, `stop_loss_price`, `tp1_price`, `tp2_price`
    - `rr_tp1`, `rr_blended`, `sl_distance_pct`, `allocation_weight_pct`, `guard_notes`
    """
    sid = str(pick.get("stock_id") or "").strip()
    is_rebound = (selection_mode or "").strip().lower() == "rebound"
    max_sl_pct = MAX_SL_DISTANCE_REBOUND_PCT if is_rebound else MAX_SL_DISTANCE_TREND_PCT
    guard_notes: list[str] = []

    raw_pb = str(pick.get("execution_playbook") or ExecutionPlaybook.THREE_TIER_LADDER.value).strip().upper()
    try:
        playbook = ExecutionPlaybook(raw_pb)
    except ValueError:
        playbook = ExecutionPlaybook.THREE_TIER_LADDER

    veto_bucket = str(pick.get("veto_target_bucket") or "watchlist").strip().lower()
    if veto_bucket not in ("watchlist", "avoid"):
        veto_bucket = "watchlist"

    if playbook == ExecutionPlaybook.VETO_DEMOTE or float(ai_allocation_weight_pct or 0.0) <= 0.0:
        reason = str(
            ((pick.get("debate_resolution") or {}).get("cio_ruling") if isinstance(pick.get("debate_resolution"), Mapping) else "")
            or pick.get("playbook_rationale")
            or "CIO 投委會評估風報比或籌碼結構未達出手門檻，降級觀望"
        ).strip()
        return {
            "demoted": True,
            "demote_bucket": veto_bucket,
            "demote_reason": sanitize_public_text(reason),
            "execution_playbook": ExecutionPlaybook.VETO_DEMOTE.value,
            "entry_tranches": [],
            "weighted_avg_entry": None,
            "chase_limit_price": round_tw_tick(float(pick.get("chase_limit_price") or close_ref), stock_id=sid),
            "stop_loss_price": round_tw_tick(float(pick.get("stop_loss_price") or close_ref * 0.92), stock_id=sid),
            "tp1_price": round_tw_tick(float(pick.get("target_price_1") or close_ref * 1.08), stock_id=sid),
            "tp2_price": round_tw_tick(float(pick["target_price_2"]), stock_id=sid) if pick.get("target_price_2") else None,
            "rr_tp1": None,
            "rr_blended": None,
            "sl_distance_pct": None,
            "allocation_weight_pct": 0.0,
            "guard_notes": guard_notes,
        }

    # 1) Normalize tranches (tick align, deduplicate, ensure non-empty)
    raw_tranches = list(pick.get("entry_tranches") or [])
    norm_tranches: list[dict[str, Any]] = []
    _, lim_up_t1 = compute_tw_daily_limits(close_ref, stock_id=sid) if close_ref > 0 else (0.0, 0.0)

    for idx, tr in enumerate(raw_tranches[:3], start=1):
        if not isinstance(tr, Mapping):
            continue
        p_raw = tr.get("limit_price_twd")
        w_raw = tr.get("weight_pct")
        try:
            px = round_tw_tick(float(p_raw), stock_id=sid)
            wt = int(round(float(w_raw)))
        except (TypeError, ValueError):
            continue
        if px <= 0 or wt <= 0:
            continue
        ot_raw = str(tr.get("order_type") or TrancheOrderType.LIMIT_PULLBACK.value).strip().upper()
        try:
            ot = TrancheOrderType(ot_raw)
        except ValueError:
            ot = TrancheOrderType.LIMIT_PULLBACK

        # Planning layer: ONLY cap OPEN_OR_LIMIT upper bound at T+1 limit-up; NEVER clamp pullback lower bound!
        if ot == TrancheOrderType.OPEN_OR_LIMIT and lim_up_t1 > 0 and px > lim_up_t1:
            px = lim_up_t1
            guard_notes.append(f"第{idx}批開盤限價上限校準至漲停價 {lim_up_t1:.2f}")

        norm_tranches.append(
            {
                "tranche_no": idx,
                "order_type": ot.value,
                "limit_price_twd": px,
                "weight_pct": wt,
                "trigger_rationale": sanitize_public_text(tr.get("trigger_rationale") or ""),
                "orderability_today": classify_orderability_today(px, close_ref, stock_id=sid),
            }
        )

    if not norm_tranches:
        return {
            "demoted": True,
            "demote_bucket": "watchlist",
            "demote_reason": "CIO 未提供有效委託批次，自動降級觀察",
            "execution_playbook": ExecutionPlaybook.VETO_DEMOTE.value,
            "entry_tranches": [],
            "weighted_avg_entry": None,
            "chase_limit_price": round_tw_tick(close_ref, stock_id=sid),
            "stop_loss_price": round_tw_tick(close_ref * (1.0 - max_sl_pct), stock_id=sid),
            "tp1_price": round_tw_tick(close_ref * 1.08, stock_id=sid),
            "tp2_price": None,
            "rr_tp1": None,
            "rr_blended": None,
            "sl_distance_pct": None,
            "allocation_weight_pct": 0.0,
            "guard_notes": ["missing_tranches"],
        }

    # 2) Red-light / extreme meltdown hard ban on DIRECT_MARKET_ENTRY (Option 1)
    if playbook == ExecutionPlaybook.DIRECT_MARKET_ENTRY and (_is_red_light(market_light) or extreme_macro_meltdown):
        playbook = ExecutionPlaybook.SINGLE_SNIPER_PULLBACK if len(norm_tranches) == 1 else ExecutionPlaybook.TWO_TIER_CORE
        for tr in norm_tranches:
            tr["order_type"] = TrancheOrderType.LIMIT_PULLBACK.value
            if close_ref > 0 and tr["limit_price_twd"] > close_ref:
                tr["limit_price_twd"] = round_tw_tick(close_ref * 0.99, stock_id=sid)
                tr["orderability_today"] = classify_orderability_today(tr["limit_price_twd"], close_ref, stock_id=sid)
        guard_notes.append("🔴紅燈/熔斷禁用直接開盤進場，已自動降級為限價低接")

    # 3) Sort multi-tier tranches strictly descending by price and normalize weights to sum == 100
    norm_tranches.sort(key=lambda x: x["limit_price_twd"], reverse=True)
    total_w = sum(tr["weight_pct"] for tr in norm_tranches)
    if total_w != 100 and total_w > 0:
        scaled = [max(1, int(round(tr["weight_pct"] * 100.0 / total_w))) for tr in norm_tranches]
        diff = 100 - sum(scaled)
        scaled[0] = max(1, scaled[0] + diff)
        for tr, sw in zip(norm_tranches, scaled):
            tr["weight_pct"] = sw
    for idx, tr in enumerate(norm_tranches, start=1):
        tr["tranche_no"] = idx

    # Sync playbook label if tranche count cleanly dictates it (unless DIRECT)
    if playbook != ExecutionPlaybook.DIRECT_MARKET_ENTRY:
        if len(norm_tranches) == 1:
            playbook = ExecutionPlaybook.SINGLE_SNIPER_PULLBACK
        elif len(norm_tranches) == 2:
            playbook = ExecutionPlaybook.TWO_TIER_CORE
        elif len(norm_tranches) >= 3:
            playbook = ExecutionPlaybook.THREE_TIER_LADDER

    weighted_entry = compute_weighted_entry(norm_tranches) or close_ref
    highest_entry = norm_tranches[0]["limit_price_twd"]
    lowest_entry = norm_tranches[-1]["limit_price_twd"]

    chase_px = round_tw_tick(float(pick.get("chase_limit_price") or highest_entry), stock_id=sid)
    if chase_px < highest_entry:
        chase_px = highest_entry
    if lim_up_t1 > 0 and chase_px > lim_up_t1:
        chase_px = lim_up_t1

    # For DIRECT_MARKET_ENTRY, enforce tranche 1 limit_price_twd == chase_limit_price (odd-lot ROD limit ready)
    if playbook == ExecutionPlaybook.DIRECT_MARKET_ENTRY and norm_tranches:
        norm_tranches[0]["order_type"] = TrancheOrderType.OPEN_OR_LIMIT.value
        norm_tranches[0]["limit_price_twd"] = chase_px
        norm_tranches[0]["orderability_today"] = classify_orderability_today(chase_px, close_ref, stock_id=sid)
        weighted_entry = compute_weighted_entry(norm_tranches) or chase_px
        highest_entry = norm_tranches[0]["limit_price_twd"]
        lowest_entry = norm_tranches[-1]["limit_price_twd"]

    tp1_px = round_tw_tick(float(pick.get("target_price_1") or 0.0), stock_id=sid)
    tp2_raw = pick.get("target_price_2")
    tp2_px = round_tw_tick(float(tp2_raw), stock_id=sid) if tp2_raw not in (None, "", 0) else None
    if tp2_px is not None and tp2_px <= tp1_px:
        tp2_px = None

    sl_px = round_tw_tick(float(pick.get("stop_loss_price") or 0.0), stock_id=sid)

    # 4) Strategy-aware max SL ceiling (19:00 <= 12%, 22:00 <= 8% from weighted_avg_entry)
    min_allowed_sl = round_tw_tick(weighted_entry * (1.0 - max_sl_pct), stock_id=sid)
    if sl_px <= 0 or sl_px >= lowest_entry:
        # Structural failure: SL at or above lowest entry
        return {
            "demoted": True,
            "demote_bucket": "watchlist",
            "demote_reason": f"停損價 {sl_px:.2f} 高於或等於最低進場價 {lowest_entry:.2f}，結構無效降級觀察",
            "execution_playbook": ExecutionPlaybook.VETO_DEMOTE.value,
            "entry_tranches": [],
            "weighted_avg_entry": weighted_entry,
            "chase_limit_price": chase_px,
            "stop_loss_price": sl_px,
            "tp1_price": tp1_px,
            "tp2_price": tp2_px,
            "rr_tp1": None,
            "rr_blended": None,
            "sl_distance_pct": None,
            "allocation_weight_pct": 0.0,
            "guard_notes": ["invalid_sl_geometry"],
        }

    if sl_px < min_allowed_sl and min_allowed_sl < lowest_entry:
        old_sl = sl_px
        sl_px = min_allowed_sl
        guard_notes.append(
            f"硬停損距離逾 {int(max_sl_pct * 100)}% 上限，由 {old_sl:.2f} 收斂至 {sl_px:.2f}"
        )

    sl_dist_pct = (weighted_entry - sl_px) / weighted_entry if weighted_entry > 0 else 0.0

    # 5) Explicit R/R invariant check (no silent 0% zombie: demote cleanly if below floor!)
    if tp1_px <= weighted_entry or sl_dist_pct <= 0:
        return {
            "demoted": True,
            "demote_bucket": "watchlist",
            "demote_reason": f"TP1 ({tp1_px:.2f}) 未高於預估進場均價 ({weighted_entry:.2f})，自動降級觀察",
            "execution_playbook": ExecutionPlaybook.VETO_DEMOTE.value,
            "entry_tranches": [],
            "weighted_avg_entry": weighted_entry,
            "chase_limit_price": chase_px,
            "stop_loss_price": sl_px,
            "tp1_price": tp1_px,
            "tp2_price": tp2_px,
            "rr_tp1": 0.0,
            "rr_blended": None,
            "sl_distance_pct": round(sl_dist_pct * 100.0, 2),
            "allocation_weight_pct": 0.0,
            "guard_notes": ["invalid_tp1_geometry"],
        }

    risk_per_share = weighted_entry - sl_px
    rr_tp1 = round((tp1_px - weighted_entry) / risk_per_share, 2)
    rr_blended: float | None = None
    if tp2_px is not None and tp2_px > tp1_px:
        blended_tp = 0.5 * tp1_px + 0.5 * tp2_px
        rr_blended = round((blended_tp - weighted_entry) / risk_per_share, 2)

    rr_ok = rr_tp1 >= MIN_RR_TP1_STANDARD or (
        not is_rebound
        and rr_blended is not None
        and rr_tp1 >= MIN_RR_TP1_WITH_TP2_TREND
        and rr_blended >= MIN_RR_BLENDED_WITH_TP2_TREND
    )
    if not rr_ok:
        return {
            "demoted": True,
            "demote_bucket": "watchlist",
            "demote_reason": (
                f"實算風報比不足（TP1 R/R={rr_tp1:.2f}"
                + (f"，混合 R/R={rr_blended:.2f}" if rr_blended is not None else "")
                + f"，門檻 >= {MIN_RR_TP1_STANDARD:.2f}），移出嚴選改列觀察"
            ),
            "execution_playbook": ExecutionPlaybook.VETO_DEMOTE.value,
            "entry_tranches": [],
            "weighted_avg_entry": weighted_entry,
            "chase_limit_price": chase_px,
            "stop_loss_price": sl_px,
            "tp1_price": tp1_px,
            "tp2_price": tp2_px,
            "rr_tp1": rr_tp1,
            "rr_blended": rr_blended,
            "sl_distance_pct": round(sl_dist_pct * 100.0, 2),
            "allocation_weight_pct": 0.0,
            "guard_notes": ["below_min_rr_floor"],
        }

    # 5B) Worst-case chase_limit_price R/R auto-clamp & Tranche-1 standalone R/R check
    if chase_px > sl_px:
        chase_rr = (tp1_px - chase_px) / (chase_px - sl_px)
        min_chase_rr = MIN_RR_TP1_WITH_TP2_TREND if (not is_rebound and rr_blended is not None) else MIN_RR_TP1_STANDARD
        if chase_rr < min_chase_rr:
            max_safe_chase = floor_tw_tick(
                (tp1_px + min_chase_rr * sl_px) / (1.0 + min_chase_rr),
                stock_id=sid,
            )
            # 確保鎖低後仍不低於最高進場批（若最高進場批本身就低於門檻，至少鎖回最高進場批並記錄警語）
            clamped_chase = max(highest_entry, min(chase_px, max_safe_chase))
            if clamped_chase < chase_px:
                old_chase = chase_px
                chase_px = round_tw_tick(clamped_chase, stock_id=sid)
                new_chase_rr = round((tp1_px - chase_px) / (chase_px - sl_px), 2) if chase_px > sl_px else 0.0
                guard_notes.append(
                    f"追價上限最差 R/R ({chase_rr:.2f}) 低於 {min_chase_rr:.2f}，由 {old_chase:.2f} 鎖低至 {chase_px:.2f} (R/R {new_chase_rr:.2f})"
                )
    if len(norm_tranches) >= 2 and highest_entry > sl_px:
        t1_rr = (tp1_px - highest_entry) / (highest_entry - sl_px)
        if t1_rr < MIN_RR_TP1_WITH_TP2_TREND:
            guard_notes.append(f"第一批單批風報比偏低 ({t1_rr:.2f} < {MIN_RR_TP1_WITH_TP2_TREND:.2f})，嚴控首筆部位")

    # 6) Risk-budget position weight cap + Yellow-light DIRECT weight cap
    final_w = float(ai_allocation_weight_pct)
    risk_cap = compute_risk_based_weight_cap(
        sl_dist_pct,
        risk_budget_per_trade_pct=risk_budget_per_trade_pct,
    )
    if final_w > risk_cap:
        guard_notes.append(f"依停損寬度 {sl_dist_pct * 100:.1f}% 風險預算，權重由 {final_w:.0f}% 降載至 {risk_cap:.0f}%")
        final_w = risk_cap

    if playbook == ExecutionPlaybook.DIRECT_MARKET_ENTRY and _is_yellow_light(market_light):
        if final_w > yellow_direct_max_weight_pct:
            guard_notes.append(f"🟡黃燈直接進場縮倉上限，權重由 {final_w:.0f}% 調整至 {yellow_direct_max_weight_pct:.0f}%")
            final_w = yellow_direct_max_weight_pct

    return {
        "demoted": False,
        "demote_bucket": "",
        "demote_reason": "",
        "execution_playbook": playbook.value,
        "entry_tranches": norm_tranches,
        "weighted_avg_entry": weighted_entry,
        "chase_limit_price": chase_px,
        "stop_loss_price": sl_px,
        "tp1_price": tp1_px,
        "tp2_price": tp2_px,
        "rr_tp1": rr_tp1,
        "rr_blended": rr_blended,
        "sl_distance_pct": round(sl_dist_pct * 100.0, 2),
        "allocation_weight_pct": round(final_w, 1),
        "guard_notes": guard_notes,
    }


def evaluate_preopen_direct_entry_gate(
    macro_ctx: Mapping[str, Any] | None,
    *,
    sox_drop_threshold_pct: float = -2.5,
    tsm_adr_drop_threshold_pct: float = -3.0,
    vix_threshold: float = 25.0,
    transmission_type: str | None = None,
    beta_60d: float | None = None,
) -> dict[str, Any]:
    """07:30 Morning Brief & MY_STOCK deterministic overnight US-market gate for DIRECT_MARKET_ENTRY.

    When `transmission_type` / `beta_60d` are supplied:
    - Global meltdown (VIX >= 30.0) always enforces downgrade (`global_meltdown=True`).
    - Local tech/semi shock only enforces downgrade for `HIGH_TECH_BETA` or `beta_60d >= 0.85`;
      low-beta DOMESTIC_INSULATED / DEFENSIVE_ROTATION picks are exempted for 07:30 AI review.
    Returns `{triggered, reasons, action, global_meltdown, enforce_downgrade, exempted_low_beta}`.
    """
    if not isinstance(macro_ctx, Mapping):
        return {
            "triggered": False,
            "reasons": [],
            "action": "ALLOW",
            "global_meltdown": False,
            "enforce_downgrade": False,
            "exempted_low_beta": False,
        }

    sources: list[Mapping[str, Any]] = []
    for sub_k in ("quotes", "metrics"):
        sub = macro_ctx.get(sub_k)
        if isinstance(sub, Mapping):
            sources.append(sub)
    sources.append(macro_ctx)
    reasons: list[str] = []

    def _pct(keys: tuple[str, ...]) -> float | None:
        for src in sources:
            for k in keys:
                v = src.get(k)
                if isinstance(v, Mapping):
                    v = v.get("change_pct") if v.get("change_pct") is not None else v.get("pct_chg")
                if v not in (None, ""):
                    try:
                        return float(v)
                    except (TypeError, ValueError):
                        pass
        return None

    def _level(keys: tuple[str, ...]) -> float | None:
        for src in sources:
            for k in keys:
                v = src.get(k)
                if isinstance(v, Mapping):
                    v = (
                        v.get("price")
                        if v.get("price") is not None
                        else (v.get("close") if v.get("close") is not None else v.get("level"))
                    )
                if v not in (None, ""):
                    try:
                        return float(v)
                    except (TypeError, ValueError):
                        pass
        return None

    sox = _pct(("sox_change_pct", "SOX", "^SOX"))
    tsm = _pct(("tsm_adr_change_pct", "TSM", "tsm_change_pct"))
    vix = _level(("vix_level", "vix_close", "VIX", "^VIX"))

    if sox is not None and sox <= sox_drop_threshold_pct:
        reasons.append(f"隔夜費半 SOX {sox:+.2f}% <= {sox_drop_threshold_pct:.1f}%")
    if tsm is not None and tsm <= tsm_adr_drop_threshold_pct:
        reasons.append(f"台積電 ADR {tsm:+.2f}% <= {tsm_adr_drop_threshold_pct:.1f}%")
    if vix is not None and vix >= vix_threshold:
        reasons.append(f"VIX 恐慌指數 {vix:.2f} >= {vix_threshold:.1f}")

    triggered = bool(reasons)
    global_meltdown = bool(vix is not None and vix >= 30.0)

    exempted_low_beta = False
    enforce_downgrade = triggered
    if triggered and not global_meltdown and (transmission_type is not None or beta_60d is not None):
        tt = str(transmission_type or "").strip().upper()
        is_high_beta = beta_60d is not None and float(beta_60d) >= 0.85
        if is_high_beta or tt == "HIGH_TECH_BETA":
            enforce_downgrade = True
        elif tt in ("DOMESTIC_INSULATED", "DEFENSIVE_ROTATION", "MACRO_RATE_FX"):
            enforce_downgrade = False
            exempted_low_beta = True
        elif beta_60d is not None and float(beta_60d) < 0.85 and not tt:
            enforce_downgrade = False
            exempted_low_beta = True

    action = "ALLOW"
    if triggered:
        action = "DOWNGRADE_TO_PULLBACK" if enforce_downgrade else "ALLOW_AI_REVIEW"

    return {
        "triggered": triggered,
        "reasons": reasons,
        "action": action,
        "global_meltdown": global_meltdown,
        "enforce_downgrade": enforce_downgrade,
        "exempted_low_beta": exempted_low_beta,
    }


# --------------------------------------------------------------------------- #
# 7. Regime Exposure Caps (single numeric source of truth for night & pre-market)
# --------------------------------------------------------------------------- #
# 缺融資資料（`recommended_max_exposure_pct` 為空）時依燈號退回之總曝險上限 %。
REGIME_FALLBACK_TOTAL_CAP_PCT: dict[str, float] = {"RED": 25.0, "YELLOW": 50.0, "GREEN": 80.0}
# 單一標準產業（canonical_sector_key）合併曝險上限 %。
REGIME_SECTOR_CAP_PCT: dict[str, float] = {"RED": 15.0, "YELLOW": 30.0, "GREEN": 50.0}


def _light_bucket(light: Any) -> str:
    s = str(light or "")
    if "🔴" in s or "紅" in s or "RED" in s.upper():
        return "RED"
    if "🟢" in s or "綠" in s or "GREEN" in s.upper():
        return "GREEN"
    return "YELLOW"


def parse_exposure_cap_pct(raw: Any) -> float | None:
    """Parse `recommended_max_exposure_pct` ("<= 25%", "35% ~ 50%", "50%", 60) into the range's upper bound."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw) if math.isfinite(float(raw)) else None
    if isinstance(raw, str):
        nums = re.findall(r"\d+(?:\.\d+)?", raw)
        if nums:
            return float(nums[-1])
    return None


def regime_exposure_caps(regime: Mapping[str, Any] | str | None) -> dict[str, Any]:
    """Return numeric `{total_cap_pct, sector_cap_pct, light_bucket, source}` for the active-swing pool.

    - total cap = upper bound of the system's light×margin `recommended_max_exposure_pct`
      (e.g. red + margin flush "35% ~ 50%" -> 50; red + retail trapped "<= 25%" -> 25);
      falls back to light-only REGIME_FALLBACK_TOTAL_CAP_PCT when margin data is missing.
    - sector cap = REGIME_SECTOR_CAP_PCT by light.
    """
    if isinstance(regime, Mapping):
        light = regime.get("light") or regime.get("market_light") or ""
        raw_cap = regime.get("recommended_max_exposure_pct")
    else:
        light = regime or ""
        raw_cap = None
    bucket = _light_bucket(light)
    parsed = parse_exposure_cap_pct(raw_cap)
    if parsed is not None:
        total_cap = max(0.0, min(100.0, parsed))
        source = "regime"
    else:
        total_cap = REGIME_FALLBACK_TOTAL_CAP_PCT[bucket]
        source = "light_fallback"
    return {
        "total_cap_pct": total_cap,
        "sector_cap_pct": REGIME_SECTOR_CAP_PCT[bucket],
        "light_bucket": bucket,
        "source": source,
    }


# --------------------------------------------------------------------------- #
# 8. Overnight Sensitivity Contract Evaluation (record-only; AI keeps final verdict)
# --------------------------------------------------------------------------- #
_OVERNIGHT_FACTOR_LABELS: dict[str, str] = {
    "SOX": "費半",
    "IXIC": "那斯達克",
    "SP500": "標普500",
    "TSM": "台積電ADR",
    "NVDA": "輝達",
    "EWT": "台灣ETF",
    "VIX": "VIX",
    "TNX": "美債10年殖利率",
    "DXY": "美元指數",
    "USDTWD": "美元/台幣",
}


def _iter_veto_triggers(ov_sens: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Leniently extract well-formed triggers; unknown factors / ops / thresholds are skipped."""
    if not isinstance(ov_sens, Mapping):
        return []
    raw = ov_sens.get("veto_triggers")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    out: list[dict[str, Any]] = []
    for t in raw:
        if not isinstance(t, Mapping):
            continue
        factor = str(t.get("factor") or "").strip().upper().lstrip("^")
        op = str(t.get("op") or "").strip()
        if factor not in OVERNIGHT_FACTOR_KEYS or op not in ("<=", ">="):
            continue
        try:
            thr = float(t.get("threshold"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(thr):
            continue
        out.append({"factor": factor, "op": op, "threshold": thr})
    return out


def _fmt_trigger_value(factor: str, value: float) -> str:
    return f"{value:.2f}" if factor in OVERNIGHT_LEVEL_FACTORS else f"{value:+.2f}%"


def format_overnight_contract_conditions(ov_sens: Mapping[str, Any] | None) -> str:
    """Human-readable contract conditions (falls back to legacy free-text `veto_trigger_hint`)."""
    if not isinstance(ov_sens, Mapping):
        return ""
    parts = [
        f"{_OVERNIGHT_FACTOR_LABELS[t['factor']]} {t['op']} {_fmt_trigger_value(t['factor'], t['threshold'])}"
        for t in _iter_veto_triggers(ov_sens)
    ]
    text = "或".join(parts)
    news = str(ov_sens.get("news_condition") or "").strip()
    if news:
        text = f"{text}；或{news}" if text else news
    if not text:
        text = str(ov_sens.get("veto_trigger_hint") or "").strip()
    return text


def evaluate_overnight_contract(
    ov_sens: Mapping[str, Any] | None,
    macro_ctx: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Deterministically check each structured veto trigger against actual overnight quotes.

    Returns `{checks, triggered, evaluable, hit_summary}`; triggers without data are skipped
    (`actual=None`, `hit=None`). Legacy free-text-only contracts return `evaluable=False`.
    """
    triggers = _iter_veto_triggers(ov_sens)
    quotes: Mapping[str, Any] = {}
    if isinstance(macro_ctx, Mapping):
        q = macro_ctx.get("quotes")
        quotes = q if isinstance(q, Mapping) else {}

    checks: list[dict[str, Any]] = []
    for t in triggers:
        factor = t["factor"]
        q = quotes.get(factor)
        actual: float | None = None
        if isinstance(q, Mapping):
            if factor in OVERNIGHT_LEVEL_FACTORS:
                raw_v = q.get("price") if q.get("price") is not None else q.get("close")
            else:
                raw_v = q.get("change_pct")
            try:
                actual = float(raw_v) if raw_v not in (None, "") else None
            except (TypeError, ValueError):
                actual = None
        hit: bool | None = None
        if actual is not None:
            hit = actual <= t["threshold"] if t["op"] == "<=" else actual >= t["threshold"]
        checks.append({**t, "actual": actual, "hit": hit})

    hits = [c for c in checks if c["hit"]]
    hit_summary = "；".join(
        f"{_OVERNIGHT_FACTOR_LABELS[c['factor']]} {_fmt_trigger_value(c['factor'], c['actual'])}"
        f"（門檻 {c['op']} {_fmt_trigger_value(c['factor'], c['threshold'])}）"
        for c in hits
    )
    return {
        "checks": checks,
        "triggered": bool(hits),
        "evaluable": any(c["actual"] is not None for c in checks),
        "hit_summary": hit_summary,
    }
