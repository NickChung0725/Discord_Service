"""非對稱／高凸性獨立策略線核心引擎 (`quant/asymmetry_engine.py`).

核心設計（Stage 1 MVP，0 Token，與既有順勢／反彈主線完全隔離）：
1. 候選池：整合 `early_radar`（VCP 壓縮／籌碼潛伏／底部翻揚）與 19:00 `alignment` 訊號，
   於取每日 Top 5 之前排除處置股、觀察中、持倉中與冷卻期標的，確保確定性排序。
2. 雙模式觸發：
   - 潛伏型（`PIVOT_BREAKOUT`）：T 日收盤凍結近 10 日高點樞紐價，`T+1~T+5` 盤中突破成交。
   - 已表態型（`OPEN_TRIAL`）：`T+1` 開盤限價試單（跳空逾 +3% 或開低破停損即跳過）。
3. 單一無矛盾硬停損：`SL_1 = clamp(min(Low[T-9..T]) * 0.995, 0.94 * plan_entry, 0.975 * plan_entry)`，
   鎖定停損距離在 `2.5% ~ 6.0%`，搭配大盤三色燈動態風險縮放（綠 1.0R / 黃 0.75R / 紅 0.5R）。
4. 精簡 5 態狀態機（`PENDING -> EXPIRED | HALF -> TRAIL -> CLOSED`）：
   - `HALF`：50% 試單、盤中硬停損 `SL_1`、10 交易日未摸 `+0.5R` 死錢時間停損。
   - 右側加碼：收盤 `Close >= P_2` 且 `Close > MA17` ➔ 次日開盤依閉式風險公式加碼（優先於新單），
     隨後進入 `TRAIL`（單向不減棘輪 `max(SL_prev, BE, MA45, PeakClose - 3*ATR14)`，收盤跌破次日開盤清倉）。
   - 支援 `use_pyramid=False` 單筆 100% 消融模式與 `AsymmetryGatekeeperProtocol` 日後擴充介面。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import math
from typing import Any, Protocol

import pandas as pd

try:
    from ai_committee_schemas import _tw_tick_size, floor_tw_tick, round_tw_tick
except ImportError:  # pragma: no cover
    from quant.ai_committee_schemas import _tw_tick_size, floor_tw_tick, round_tw_tick


# --------------------------------------------------------------------------- #
# 1. Constants & Config
# --------------------------------------------------------------------------- #
STRATEGY_ID = "asymmetry_v1"

ENTRY_MODE_PIVOT = "PIVOT_BREAKOUT"
ENTRY_MODE_OPEN = "OPEN_TRIAL"

STATE_PENDING = "PENDING"
STATE_EXPIRED = "EXPIRED"
STATE_HALF = "HALF"
STATE_TRAIL = "TRAIL"
STATE_CLOSED = "CLOSED"

ACTIVE_STATES: frozenset[str] = frozenset({STATE_PENDING, STATE_HALF, STATE_TRAIL})
OPEN_POSITION_STATES: frozenset[str] = frozenset({STATE_HALF, STATE_TRAIL})

SOURCE_VCP = "VCP_COIL"
SOURCE_ACCUM = "FUND_CHIP_ACCUM"
SOURCE_TURNAROUND = "STAGE1_TURNAROUND"
SOURCE_ALIGNMENT = "ALIGNMENT_TREND"

BREAKOUT_SOURCES: frozenset[str] = frozenset({SOURCE_TURNAROUND, SOURCE_ALIGNMENT})
PREBREAKOUT_SOURCES: frozenset[str] = frozenset({SOURCE_VCP, SOURCE_ACCUM})

DEFAULT_FRICTION_PCT = 0.585
BREAKEVEN_MULTIPLIER = 1.006  # 覆蓋手續費 + 0.3% 證交稅
BASE_RISK_PER_TRADE_PCT = 0.01  # 1R = 1% 子池資金
MIN_STOP_LOSS_PCT = 0.025  # -2.5% 最緊防呆
MAX_STOP_LOSS_PCT = 0.060  # -6.0% 最寬上限
STRUCTURAL_LOW_BUFFER = 0.995
GAP_CHASE_LIMIT_PCT = 0.03  # 開盤跳空追價上限 +3%
PIVOT_LOOKBACK_DAYS = 10
PIVOT_VALID_BARS = 5
OPEN_VALID_BARS = 1
TIME_STOP_DAYS = 10
TIME_STOP_MIN_R = 0.5
CHANDELIER_ATR_MULT = 3.0
RED_LIGHT_MIN_RS_20D_PCT = 5.0
LIMIT_DOWN_LOCK_DROP_PCT = -0.093  # 前複權口徑下判定一字鎖跌停門檻

REGIME_GREEN = "🟢綠燈"
REGIME_YELLOW = "🟡黃燈"
REGIME_RED = "🔴紅燈"

REGIME_RISK_MULTIPLIERS: dict[str, float] = {
    REGIME_GREEN: 1.0,
    REGIME_YELLOW: 0.75,
    REGIME_RED: 0.5,
}


@dataclass(frozen=True)
class AsymmetryConfig:
    """非對稱策略線精簡設定（對應 `finmind_scanner.json` 10 個必要開關）。"""

    enabled: bool = True
    max_daily_picks: int = 5
    max_concurrent_positions: int = 8
    max_gross_exposure_pct: float = 100.0
    max_single_weight_pct: float = 25.0
    max_per_sector: int = 3
    same_stock_cooldown_days: int = 10
    ledger_db_path: str = "data/asymmetry_ledger.sqlite3"
    post_to_discord: bool = False
    discord_channel_id: str = ""
    friction_pct: float = DEFAULT_FRICTION_PCT
    base_risk_per_trade_pct: float = BASE_RISK_PER_TRADE_PCT

    @classmethod
    def from_scanner_config(cls, config: Mapping[str, Any] | None) -> "AsymmetryConfig":
        cfg = config or {}
        return cls(
            enabled=bool(cfg.get("enable_asymmetry_track", True)),
            max_daily_picks=max(1, int(cfg.get("asymmetry_max_daily_picks", 5))),
            max_concurrent_positions=max(1, int(cfg.get("asymmetry_max_concurrent_positions", 8))),
            max_gross_exposure_pct=max(10.0, min(100.0, float(cfg.get("asymmetry_max_gross_exposure_pct", 100.0)))),
            max_single_weight_pct=max(5.0, min(100.0, float(cfg.get("asymmetry_max_single_weight_pct", 25.0)))),
            max_per_sector=max(1, int(cfg.get("asymmetry_max_per_sector", 3))),
            same_stock_cooldown_days=max(0, int(cfg.get("asymmetry_same_stock_cooldown_days", 10))),
            ledger_db_path=str(cfg.get("asymmetry_ledger_db_path") or "data/asymmetry_ledger.sqlite3"),
            post_to_discord=bool(cfg.get("asymmetry_post_to_discord", False)),
            discord_channel_id=str(cfg.get("asymmetry_discord_channel_id") or "").strip(),
        )


# --------------------------------------------------------------------------- #
# 2. Stage 2 Extensibility Interface (Protocol + Null Default)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class GatekeeperVerdict:
    """日後接入輕量基本面排雷／右尾催化過濾之回傳結構（絕不覆寫價格點位）。"""

    stock_id: str
    pass_minefield: bool = True
    has_right_tail_catalyst: bool = True
    note: str = ""

    @property
    def accepted(self) -> bool:
        return bool(self.pass_minefield and self.has_right_tail_catalyst)


class AsymmetryGatekeeperProtocol(Protocol):
    """預留擴充介面：僅做二元排雷與右尾確認，不修改既有量化價位。"""

    def filter_candidates(
        self,
        candidates: Sequence["AsymmetryCandidate"],
        *,
        as_of_date: str,
    ) -> list[GatekeeperVerdict]: ...


class NullGatekeeper:
    """預設純量化放行閘門（零 AI 呼叫）。"""

    def filter_candidates(
        self,
        candidates: Sequence["AsymmetryCandidate"],
        *,
        as_of_date: str,
    ) -> list[GatekeeperVerdict]:
        return [GatekeeperVerdict(stock_id=c.stock_id) for c in candidates]


# --------------------------------------------------------------------------- #
# 3. Shared Regime & Tick Helpers
# --------------------------------------------------------------------------- #
def classify_ma_regime_light(
    close: float,
    ma17: float,
    prev_ma17: float,
    ma45: float,
    prev_ma45: float,
) -> str:
    """均線大盤紅綠燈純函式（與 `finmind_stock_scanner.evaluate_market_regime` 100% 同口徑）。"""
    if close < ma45 and ma45 < prev_ma45:
        return REGIME_RED
    if close >= ma17 and close >= ma45 and ma17 >= prev_ma17:
        return REGIME_GREEN
    return REGIME_YELLOW


def classify_index_series_regimes(index_series: pd.Series) -> dict[str, str]:
    """依指數收盤序列逐日重建與實盤一致的均線紅綠燈（供離線回測使用）。"""
    if index_series is None or index_series.empty:
        return {}
    s = pd.to_numeric(index_series, errors="coerce").dropna().sort_index()
    if s.empty:
        return {}
    ma17 = s.rolling(17, min_periods=17).mean()
    ma45 = s.rolling(45, min_periods=45).mean()
    out: dict[str, str] = {}
    for i, (dt_key, c_val) in enumerate(s.items()):
        m17 = ma17.iloc[i]
        m45 = ma45.iloc[i]
        dt_str = dt_key.strftime("%Y-%m-%d") if hasattr(dt_key, "strftime") else str(dt_key)[:10]
        if pd.isna(m17) or pd.isna(m45):
            out[dt_str] = REGIME_YELLOW
            continue
        p17 = float(ma17.iloc[i - 1]) if i > 0 and pd.notna(ma17.iloc[i - 1]) else float(m17)
        p45 = float(ma45.iloc[i - 1]) if i > 0 and pd.notna(ma45.iloc[i - 1]) else float(m45)
        out[dt_str] = classify_ma_regime_light(float(c_val), float(m17), p17, float(m45), p45)
    return out


def normalize_regime_light(raw_light: Any) -> str:
    text = str(raw_light or "").strip()
    if "🔴" in text or "紅" in text or "RED" in text.upper():
        return REGIME_RED
    if "🟢" in text or "綠" in text or "GREEN" in text.upper():
        return REGIME_GREEN
    return REGIME_YELLOW


def regime_risk_multiplier(market_light: Any) -> float:
    return REGIME_RISK_MULTIPLIERS[normalize_regime_light(market_light)]


def is_red_light(market_light: Any) -> bool:
    return normalize_regime_light(market_light) == REGIME_RED


def ceil_tw_tick(price: float, *, stock_id: str = "", is_etf: bool | None = None) -> float:
    """無條件進位至台股合法 Tick（用於樞紐突破價 `pivot = tick_up(...)`）。"""
    try:
        p = float(price)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(p) or p <= 0:
        return 0.0
    tick = _tw_tick_size(p, stock_id=stock_id, is_etf=is_etf)
    return round(math.ceil(p / tick - 1e-9) * tick, 2)


def to_raw_tick_price(
    adj_price: float,
    adj_factor: float = 1.0,
    *,
    stock_id: str = "",
    mode: str = "round",
) -> float:
    """將前複權價依當日 `adj_factor` 換算回原始價並對齊台股合法 Tick。"""
    if not math.isfinite(adj_price) or adj_price <= 0:
        return 0.0
    factor = float(adj_factor) if (adj_factor and math.isfinite(adj_factor) and adj_factor > 0) else 1.0
    raw = float(adj_price) / factor
    if mode == "ceil":
        return ceil_tw_tick(raw, stock_id=stock_id)
    if mode == "floor":
        return floor_tw_tick(raw, stock_id=stock_id)
    return round_tw_tick(raw, stock_id=stock_id)


def _safe_float(val: Any) -> float | None:
    try:
        if val is None or val == "":
            return None
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# 4. Candidate Geometry & Top-N Selection
# --------------------------------------------------------------------------- #
@dataclass
class AsymmetryCandidate:
    """T 日收盤凍結之非對稱候選股作戰規格（所有計算欄位採前複權，顯示價位採原始價合法 Tick）。"""

    signal_date: str
    stock_id: str
    stock_name: str
    industry_category: str
    market: str
    entry_mode: str  # PIVOT_BREAKOUT | OPEN_TRIAL
    sources: tuple[str, ...]
    radar_count: int
    market_light: str
    regime_risk_mult: float
    close_adj: float
    adj_factor: float
    plan_entry_adj: float
    pivot_adj: float | None
    chase_cap_adj: float
    sl1_adj: float
    add_trigger_adj: float
    breakeven_adj: float
    stop_distance_pct: float
    atr14_adj: float
    rs_20d_pct: float | None
    valid_bars: int
    # 原始價合法 Tick（供每日清單與人眼複盤直接閱讀）
    close_raw: float
    plan_entry_raw: float
    chase_cap_raw: float
    sl1_raw: float
    add_trigger_raw: float
    breakeven_raw: float
    suggested_half_weight_pct: float
    suggested_full_weight_pct: float
    summary_note: str = ""
    gatekeeper_note: str = ""

    def to_record(self) -> dict[str, Any]:
        return {
            "strategy_id": STRATEGY_ID,
            "signal_date": self.signal_date,
            "stock_id": self.stock_id,
            "stock_name": self.stock_name,
            "industry_category": self.industry_category,
            "market": self.market,
            "entry_mode": self.entry_mode,
            "sources": ",".join(self.sources),
            "radar_count": self.radar_count,
            "market_light": self.market_light,
            "regime_risk_mult": self.regime_risk_mult,
            "close_raw": self.close_raw,
            "plan_entry_raw": self.plan_entry_raw,
            "chase_cap_raw": self.chase_cap_raw,
            "sl1_raw": self.sl1_raw,
            "add_trigger_raw": self.add_trigger_raw,
            "breakeven_raw": self.breakeven_raw,
            "stop_distance_pct": self.stop_distance_pct,
            "atr14_adj": self.atr14_adj,
            "rs_20d_pct": self.rs_20d_pct,
            "valid_bars": self.valid_bars,
            "suggested_half_weight_pct": self.suggested_half_weight_pct,
            "suggested_full_weight_pct": self.suggested_full_weight_pct,
            "close_adj": self.close_adj,
            "adj_factor": self.adj_factor,
            "plan_entry_adj": self.plan_entry_adj,
            "pivot_adj": self.pivot_adj,
            "chase_cap_adj": self.chase_cap_adj,
            "sl1_adj": self.sl1_adj,
            "add_trigger_adj": self.add_trigger_adj,
            "breakeven_adj": self.breakeven_adj,
            "summary_note": self.summary_note,
            "gatekeeper_note": self.gatekeeper_note,
        }


def compute_atr14(df: pd.DataFrame) -> float | None:
    """以 `<= T` 日線計算 14 日均真波幅 (ATR14)。"""
    if df is None or len(df) < 2:
        return None
    hi_col = "max" if "max" in df.columns else ("high" if "high" in df.columns else "close")
    lo_col = "min" if "min" in df.columns else ("low" if "low" in df.columns else "close")
    hi = pd.to_numeric(df[hi_col], errors="coerce")
    lo = pd.to_numeric(df[lo_col], errors="coerce")
    cl = pd.to_numeric(df["close"], errors="coerce")
    prev_c = cl.shift(1)
    tr = pd.concat([(hi - lo).abs(), (hi - prev_c).abs(), (lo - prev_c).abs()], axis=1).max(axis=1)
    tr = tr.dropna()
    if tr.empty:
        return None
    window = min(14, len(tr))
    val = float(tr.tail(window).mean())
    return val if (math.isfinite(val) and val > 0) else None


def compute_frozen_stop_loss(
    plan_entry_adj: float,
    low_10d_adj: float,
    *,
    min_stop_pct: float = MIN_STOP_LOSS_PCT,
    max_stop_pct: float = MAX_STOP_LOSS_PCT,
) -> float:
    """單一無矛盾硬停損公式：`SL_1 = clamp(low_10d * 0.995, 0.94 * plan_entry, 0.975 * plan_entry)`。"""
    if plan_entry_adj <= 0 or not math.isfinite(plan_entry_adj):
        raise ValueError(f"無效計畫進場價：{plan_entry_adj}")
    lower = plan_entry_adj * (1.0 - max_stop_pct)
    upper = plan_entry_adj * (1.0 - min_stop_pct)
    raw_struct = (low_10d_adj * STRUCTURAL_LOW_BUFFER) if (low_10d_adj and low_10d_adj > 0) else lower
    clamped = min(upper, max(lower, raw_struct))
    return round(clamped, 4)


def build_candidate_plan(
    *,
    signal_date: str,
    stock_id: str,
    stock_name: str,
    industry_category: str,
    market: str,
    sources: Sequence[str],
    history_df: pd.DataFrame,
    market_light: str,
    rs_20d_pct: float | None = None,
    summary_note: str = "",
    cfg: AsymmetryConfig | None = None,
) -> AsymmetryCandidate | None:
    """僅以 `<= signal_date` 之日線歷史建立單檔凍結作戰規格。"""
    conf = cfg or AsymmetryConfig()
    if history_df is None or history_df.empty:
        return None

    work = history_df.copy()
    work["_dt"] = pd.to_datetime(work["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    work = work.dropna(subset=["_dt"])
    work = work[work["_dt"] <= str(signal_date)[:10]].sort_values("_dt").reset_index(drop=True)
    if len(work) < 10:
        return None

    hi_col = "max" if "max" in work.columns else ("high" if "high" in work.columns else "close")
    lo_col = "min" if "min" in work.columns else ("low" if "low" in work.columns else "close")
    last = work.iloc[-1]
    close_adj = _safe_float(last.get("close"))
    if close_adj is None or close_adj <= 0:
        return None

    adj_factor = _safe_float(last.get("adj_factor")) or 1.0
    if adj_factor <= 0:
        adj_factor = 1.0

    win10 = work.tail(PIVOT_LOOKBACK_DAYS)
    high_10d = _safe_float(pd.to_numeric(win10[hi_col], errors="coerce").max())
    low_10d = _safe_float(pd.to_numeric(win10[lo_col], errors="coerce").min())
    if high_10d is None or low_10d is None or high_10d <= 0 or low_10d <= 0:
        return None

    atr14 = compute_atr14(work.tail(30)) or round(close_adj * 0.025, 4)
    uniq_sources = tuple(dict.fromkeys(str(s).strip() for s in sources if str(s).strip()))
    if not uniq_sources:
        return None
    radar_count = len(uniq_sources)

    light = normalize_regime_light(market_light)
    risk_mult = regime_risk_multiplier(light)
    if light == REGIME_RED:
        if radar_count < 2 and (rs_20d_pct is None or rs_20d_pct < RED_LIGHT_MIN_RS_20D_PCT):
            return None

    is_breakout = any(s in BREAKOUT_SOURCES for s in uniq_sources)
    if is_breakout:
        entry_mode = ENTRY_MODE_OPEN
        plan_entry_adj = round(close_adj, 4)
        pivot_adj = None
        valid_bars = OPEN_VALID_BARS
        plan_entry_raw = to_raw_tick_price(plan_entry_adj, adj_factor, stock_id=stock_id, mode="round")
    else:
        entry_mode = ENTRY_MODE_PIVOT
        pivot_raw = to_raw_tick_price(max(high_10d, close_adj), adj_factor, stock_id=stock_id, mode="ceil")
        pivot_adj = round(pivot_raw * adj_factor, 4)
        plan_entry_adj = pivot_adj
        valid_bars = PIVOT_VALID_BARS
        plan_entry_raw = pivot_raw

    if plan_entry_adj <= 0 or plan_entry_raw <= 0:
        return None

    sl1_adj = compute_frozen_stop_loss(plan_entry_adj, low_10d)
    # 停損價必須嚴格低於計畫價與當日收盤價（若潛伏股現價尚低於樞紐下 -6%，代表離突破點過遠，待收斂靠近再納入）
    if sl1_adj >= plan_entry_adj or sl1_adj >= close_adj:
        return None

    stop_dist_ratio = (plan_entry_adj - sl1_adj) / plan_entry_adj
    stop_dist_pct = round(stop_dist_ratio * 100.0, 2)
    chase_cap_adj = round(plan_entry_adj * (1.0 + GAP_CHASE_LIMIT_PCT), 4)
    add_trigger_adj = round(plan_entry_adj + (plan_entry_adj - sl1_adj), 4)
    breakeven_adj = round(plan_entry_adj * BREAKEVEN_MULTIPLIER, 4)

    close_raw = to_raw_tick_price(close_adj, adj_factor, stock_id=stock_id, mode="round")
    chase_cap_raw = to_raw_tick_price(chase_cap_adj, adj_factor, stock_id=stock_id, mode="floor")
    sl1_raw = to_raw_tick_price(sl1_adj, adj_factor, stock_id=stock_id, mode="round")
    if sl1_raw >= plan_entry_raw:
        sl1_raw = floor_tw_tick(plan_entry_raw * (1.0 - MIN_STOP_LOSS_PCT), stock_id=stock_id)
    add_trigger_raw = to_raw_tick_price(add_trigger_adj, adj_factor, stock_id=stock_id, mode="ceil")
    breakeven_raw = to_raw_tick_price(breakeven_adj, adj_factor, stock_id=stock_id, mode="ceil")

    # 預估佔子池部位 %（試單半倉 0.5R、滿倉 1.0R，受單股上限裁切）
    raw_full_w = (conf.base_risk_per_trade_pct * risk_mult / stop_dist_ratio) * 100.0
    full_w = round(min(conf.max_single_weight_pct, raw_full_w), 1)
    half_w = round(min(conf.max_single_weight_pct, raw_full_w * 0.5), 1)

    return AsymmetryCandidate(
        signal_date=str(signal_date)[:10],
        stock_id=str(stock_id).strip(),
        stock_name=str(stock_name or "").strip(),
        industry_category=str(industry_category or "").strip(),
        market=str(market or "").strip(),
        entry_mode=entry_mode,
        sources=uniq_sources,
        radar_count=radar_count,
        market_light=light,
        regime_risk_mult=risk_mult,
        close_adj=round(close_adj, 4),
        adj_factor=round(adj_factor, 8),
        plan_entry_adj=plan_entry_adj,
        pivot_adj=pivot_adj,
        chase_cap_adj=chase_cap_adj,
        sl1_adj=sl1_adj,
        add_trigger_adj=add_trigger_adj,
        breakeven_adj=breakeven_adj,
        stop_distance_pct=stop_dist_pct,
        atr14_adj=round(atr14, 4),
        rs_20d_pct=round(float(rs_20d_pct), 2) if rs_20d_pct is not None else None,
        valid_bars=valid_bars,
        close_raw=close_raw,
        plan_entry_raw=plan_entry_raw,
        chase_cap_raw=chase_cap_raw,
        sl1_raw=sl1_raw,
        add_trigger_raw=add_trigger_raw,
        breakeven_raw=breakeven_raw,
        suggested_half_weight_pct=half_w,
        suggested_full_weight_pct=full_w,
        summary_note=summary_note,
    )


def candidate_rank_key(c: AsymmetryCandidate) -> tuple[int, float, float, str]:
    """確定性排序鍵：多軌共振優先 ➔ 停損窄度升冪 ➔ 20 日 RS 降冪 ➔ 代號升冪。"""
    rs_sort = -(c.rs_20d_pct if c.rs_20d_pct is not None else -999.0)
    return (-int(c.radar_count), float(c.stop_distance_pct), rs_sort, str(c.stock_id))


def select_daily_asymmetry_candidates(
    *,
    signal_date: str,
    prices_df: pd.DataFrame,
    early_radar_df: pd.DataFrame | None = None,
    alignment_df: pd.DataFrame | None = None,
    market_light: str = REGIME_YELLOW,
    disposition_ids: set[str] | None = None,
    excluded_active_ids: set[str] | None = None,
    cooldown_ids: set[str] | None = None,
    industry_map: Mapping[str, str] | None = None,
    cfg: AsymmetryConfig | None = None,
    gatekeeper: AsymmetryGatekeeperProtocol | None = None,
) -> list[AsymmetryCandidate]:
    """整合早期雷達與順勢突破候選，先去重與排雷，再取確定性 Top N。"""
    conf = cfg or AsymmetryConfig()
    disp = {str(s).strip() for s in (disposition_ids or set())}
    active = {str(s).strip() for s in (excluded_active_ids or set())}
    cooldown = {str(s).strip() for s in (cooldown_ids or set())}
    skip_ids = disp | active | cooldown

    merged: dict[str, dict[str, Any]] = {}

    if early_radar_df is not None and not early_radar_df.empty:
        for row in early_radar_df.to_dict("records"):
            sid = str(row.get("stock_id") or "").strip()
            if not sid or sid in skip_ids:
                continue
            raw_hits = [s.strip() for s in str(row.get("radars_hit") or "").split(",") if s.strip()]
            if not raw_hits:
                continue
            rec = merged.setdefault(
                sid,
                {
                    "stock_name": str(row.get("stock_name") or "").strip(),
                    "industry_category": str(row.get("industry_category") or "").strip(),
                    "market": str(row.get("market") or "").strip(),
                    "sources": [],
                    "rs_20d_pct": _safe_float(row.get("rs_20d_pct")),
                    "notes": [],
                },
            )
            for h in raw_hits:
                if h not in rec["sources"]:
                    rec["sources"].append(h)
            note = str(row.get("summary_note") or "").strip()
            if note:
                rec["notes"].append(note)

    if alignment_df is not None and not alignment_df.empty:
        for row in alignment_df.to_dict("records"):
            sid = str(row.get("stock_id") or "").strip()
            if not sid or sid in skip_ids:
                continue
            rec = merged.setdefault(
                sid,
                {
                    "stock_name": str(row.get("stock_name") or "").strip(),
                    "industry_category": str(row.get("industry_category") or "").strip(),
                    "market": str(row.get("market") or "").strip(),
                    "sources": [],
                    "rs_20d_pct": _safe_float(row.get("rs_20d_pct")),
                    "notes": [],
                },
            )
            if SOURCE_ALIGNMENT not in rec["sources"]:
                rec["sources"].append(SOURCE_ALIGNMENT)
            if rec["rs_20d_pct"] is None:
                rec["rs_20d_pct"] = _safe_float(row.get("rs_20d_pct"))
            sig_t = str(row.get("signal_type") or "順勢多頭排列").strip()
            rec["notes"].append(f"[順勢] {sig_t}")

    if not merged or prices_df is None or prices_df.empty:
        return []

    p_frame = prices_df.copy()
    p_frame["stock_id"] = p_frame["stock_id"].astype(str).str.strip()
    by_sid = {sid: grp for sid, grp in p_frame[p_frame["stock_id"].isin(merged)].groupby("stock_id", sort=False)}

    ind_map = industry_map or {}
    built: list[AsymmetryCandidate] = []
    for sid, meta in merged.items():
        hist = by_sid.get(sid)
        if hist is None or hist.empty:
            continue
        industry = str(ind_map.get(sid) or meta["industry_category"] or "").strip()
        if not industry and "industry_category" in hist.columns:
            industry = str(hist.iloc[-1].get("industry_category") or "").strip()
        cand = build_candidate_plan(
            signal_date=signal_date,
            stock_id=sid,
            stock_name=meta["stock_name"] or str(hist.iloc[-1].get("stock_name") or ""),
            industry_category=industry,
            market=meta["market"] or str(hist.iloc[-1].get("market") or ""),
            sources=meta["sources"],
            history_df=hist,
            market_light=market_light,
            rs_20d_pct=meta["rs_20d_pct"],
            summary_note=" ｜ ".join(meta["notes"]),
            cfg=conf,
        )
        if cand is not None:
            built.append(cand)

    built.sort(key=candidate_rank_key)

    gk = gatekeeper or NullGatekeeper()
    verdicts = {v.stock_id: v for v in gk.filter_candidates(built, as_of_date=signal_date)}
    kept: list[AsymmetryCandidate] = []
    for c in built:
        v = verdicts.get(c.stock_id)
        if v is not None and not v.accepted:
            continue
        if v is not None and v.note:
            c.gatekeeper_note = v.note
        kept.append(c)

    return kept[: conf.max_daily_picks]


# --------------------------------------------------------------------------- #
# 5. Unified 5-State Position Simulator (Shared by Ledger & Backtest)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class DailyBar:
    """單日已對齊之前複權 K 棒（與移動均線、ATR14）。"""

    date: str
    open: float
    high: float
    low: float
    close: float
    prev_close: float | None = None
    ma17: float | None = None
    ma45: float | None = None
    atr14: float | None = None
    adj_factor: float = 1.0


def is_limit_down_locked(bar: DailyBar) -> bool:
    """判定台股一字鎖跌停（開高低收相等且單日跌幅近跌停，當日無法成交出場）。"""
    if bar.prev_close is None or bar.prev_close <= 0:
        return False
    flat = (
        abs(bar.open - bar.close) <= 1e-6
        and abs(bar.high - bar.low) <= 1e-6
        and abs(bar.high - bar.close) <= 1e-6
    )
    if not flat:
        return False
    ret = (bar.close / bar.prev_close) - 1.0
    return ret <= LIMIT_DOWN_LOCK_DROP_PCT


@dataclass
class AsymmetryPosition:
    """統一 5 態持倉物件（回測與本地紙上帳本共用同一狀態機邏輯）。"""

    stock_id: str
    stock_name: str
    industry_category: str
    signal_date: str
    entry_mode: str
    sources: str
    radar_count: int
    market_light_at_signal: str
    regime_risk_mult: float
    plan_entry: float
    pivot_price: float | None
    chase_cap: float
    sl1_price: float
    valid_bars: int
    risk_unit_dollars: float  # 1R = 0.01 * m * equity_at_entry
    use_pyramid: bool = True
    state: str = STATE_PENDING
    pending_bars_elapsed: int = 0
    # Filled position fields
    entry_date: str | None = None
    entry_price: float | None = None  # P_1
    q1_shares: int = 0
    add_date: str | None = None
    add_price: float | None = None  # P_add
    add_shares: int = 0
    total_shares: int = 0
    avg_cost: float | None = None
    breakeven_price: float | None = None  # P_1 * 1.006
    add_trigger_price: float | None = None  # P_2 = P_1 + (P_1 - SL_1)
    trailing_stop: float | None = None
    peak_high: float | None = None
    peak_close: float | None = None
    bars_held: int = 0
    pending_add: bool = False
    pending_exit_reason: str | None = None
    # Exit fields
    exit_date: str | None = None
    exit_price: float | None = None
    exit_reason: str | None = None
    realized_pnl_dollars: float | None = None
    realized_return_pct: float | None = None
    realized_r: float | None = None
    limit_down_delayed: bool = False
    slippage_over_plan_r: bool = False
    rs_20d_pct: float | None = None
    stop_distance_pct: float = 0.0
    event_log: list[str] = field(default_factory=list)

    @property
    def current_market_value(self) -> float:
        ref = self.peak_close or self.avg_cost or self.entry_price or self.plan_entry
        return float(self.total_shares) * float(ref)

    def position_value_at(self, price: float) -> float:
        return float(self.total_shares) * float(price)

    def current_r_at(self, price: float, *, friction_pct: float = DEFAULT_FRICTION_PCT) -> float | None:
        if self.total_shares <= 0 or not self.avg_cost or self.risk_unit_dollars <= 0:
            return None
        pnl = compute_net_pnl_dollars(
            self.total_shares, self.avg_cost, price, friction_pct=friction_pct
        )
        return round(pnl / self.risk_unit_dollars, 3)


def compute_net_pnl_dollars(
    shares: int,
    avg_cost: float,
    exit_price: float,
    *,
    friction_pct: float = DEFAULT_FRICTION_PCT,
) -> float:
    """統一雙邊摩擦淨損益（買進／賣出各計半邊，合計 `0.585%`）。"""
    if shares <= 0 or avg_cost <= 0 or exit_price <= 0:
        return 0.0
    half_f = (float(friction_pct) / 100.0) * 0.5
    gross = shares * (exit_price - avg_cost)
    friction = shares * (avg_cost + exit_price) * half_f
    return round(gross - friction, 2)


def compute_initial_shares(
    *,
    entry_price: float,
    sl1_price: float,
    risk_unit_dollars: float,
    equity: float,
    available_gross_dollars: float,
    max_single_weight_pct: float,
    use_pyramid: bool = True,
) -> int:
    """以實際成交價 `P_1 - SL_1` 計算首批股數，嚴格防除零並受單股／總曝險上限裁切。"""
    risk_per_share = entry_price - sl1_price
    if risk_per_share <= 0 or entry_price <= 0 or risk_unit_dollars <= 0 or equity <= 0:
        return 0
    risk_slice = (0.5 * risk_unit_dollars) if use_pyramid else risk_unit_dollars
    raw_shares = math.floor(risk_slice / risk_per_share)
    max_single_dollars = equity * (max_single_weight_pct / 100.0)
    cap_dollars = max(0.0, min(max_single_dollars, available_gross_dollars))
    cap_shares = math.floor(cap_dollars / entry_price)
    return max(0, min(raw_shares, cap_shares))


def compute_pyramid_add_shares(
    *,
    q1_shares: int,
    p_add: float,
    breakeven_price: float,
    risk_unit_dollars: float,
    current_position_value: float,
    equity: float,
    available_gross_dollars: float,
    max_single_weight_pct: float,
    friction_pct: float = DEFAULT_FRICTION_PCT,
) -> int:
    """閉式風險預算反推第 2 批加碼股數：確保回落至 `BE` 之合計虧損 `<= 0.5R` 且不超曝險上限。"""
    if q1_shares <= 0 or p_add <= breakeven_price or breakeven_price <= 0 or risk_unit_dollars <= 0:
        return 0
    f_rate = float(friction_pct) / 100.0
    denom = (p_add - breakeven_price) + (f_rate * p_add)
    if denom <= 0:
        return 0
    raw_add = math.floor((0.5 * risk_unit_dollars) / denom)
    max_single_dollars = equity * (max_single_weight_pct / 100.0)
    rem_single_dollars = max(0.0, max_single_dollars - current_position_value)
    cap_dollars = max(0.0, min(rem_single_dollars, available_gross_dollars))
    cap_shares = math.floor(cap_dollars / p_add)
    return max(0, min(q1_shares, raw_add, cap_shares))


def apply_corporate_action_adjustment(
    pos: AsymmetryPosition,
    *,
    ratio: float,
    ex_date: str,
) -> bool:
    """除權息日同步將未平倉／觀察中價位錨點乘上還原比例 `ratio`，防止假停損。"""
    if not math.isfinite(ratio) or ratio <= 0 or abs(ratio - 1.0) <= 1e-6:
        return False
    if pos.state not in ACTIVE_STATES:
        return False

    def _scale(val: float | None) -> float | None:
        return round(val * ratio, 4) if (val is not None and val > 0) else val

    pos.plan_entry = round(pos.plan_entry * ratio, 4)
    pos.pivot_price = _scale(pos.pivot_price)
    pos.chase_cap = round(pos.chase_cap * ratio, 4)
    pos.sl1_price = round(pos.sl1_price * ratio, 4)
    pos.entry_price = _scale(pos.entry_price)
    pos.add_price = _scale(pos.add_price)
    pos.avg_cost = _scale(pos.avg_cost)
    pos.breakeven_price = _scale(pos.breakeven_price)
    pos.add_trigger_price = _scale(pos.add_trigger_price)
    pos.trailing_stop = _scale(pos.trailing_stop)
    pos.peak_high = _scale(pos.peak_high)
    pos.peak_close = _scale(pos.peak_close)
    pos.event_log.append(f"{ex_date} EX_DIV_ADJUST ratio={ratio:.6f}")
    return True


def _close_position(
    pos: AsymmetryPosition,
    *,
    exit_date: str,
    exit_price: float,
    exit_reason: str,
    friction_pct: float,
) -> None:
    pos.state = STATE_CLOSED
    pos.exit_date = exit_date
    pos.exit_price = round(exit_price, 4)
    pos.exit_reason = exit_reason
    pos.pending_exit_reason = None
    pos.pending_add = False
    if pos.total_shares > 0 and pos.avg_cost and pos.avg_cost > 0:
        pnl = compute_net_pnl_dollars(pos.total_shares, pos.avg_cost, exit_price, friction_pct=friction_pct)
        cost_basis = pos.total_shares * pos.avg_cost
        pos.realized_pnl_dollars = pnl
        pos.realized_return_pct = round((pnl / cost_basis) * 100.0, 3) if cost_basis > 0 else 0.0
        pos.realized_r = round(pnl / pos.risk_unit_dollars, 3) if pos.risk_unit_dollars > 0 else 0.0
        planned_max_loss_r = -0.55 if pos.use_pyramid else -1.05
        if exit_reason == "STOP_LOSS" and pos.realized_r < planned_max_loss_r:
            pos.slippage_over_plan_r = True
    else:
        pos.realized_pnl_dollars = 0.0
        pos.realized_return_pct = 0.0
        pos.realized_r = 0.0
    pos.event_log.append(
        f"{exit_date} CLOSED({exit_reason}) @ {exit_price:.2f} R={pos.realized_r:+.2f}"
    )


def process_pending_exit_at_open(
    pos: AsymmetryPosition,
    bar: DailyBar | None,
    *,
    friction_pct: float = DEFAULT_FRICTION_PCT,
) -> bool:
    """階段 A（開盤先出場）：處理前日預約之 `TIME_STOP` / `TRAIL_STOP` 或跌停順延出場。"""
    if pos.state not in OPEN_POSITION_STATES or not pos.pending_exit_reason:
        return False
    if bar is None:
        return False
    if is_limit_down_locked(bar):
        pos.limit_down_delayed = True
        pos.event_log.append(f"{bar.date} LIMIT_DOWN_LOCKED defer {pos.pending_exit_reason}")
        return False
    _close_position(
        pos,
        exit_date=bar.date,
        exit_price=bar.open,
        exit_reason=pos.pending_exit_reason,
        friction_pct=friction_pct,
    )
    return True


def process_pending_pyramid_at_open(
    pos: AsymmetryPosition,
    bar: DailyBar | None,
    *,
    market_light: str,
    equity: float,
    available_gross_dollars: float,
    max_single_weight_pct: float,
    friction_pct: float = DEFAULT_FRICTION_PCT,
) -> float:
    """階段 B（開盤優先加碼既有贏家，高於新開倉）：回傳本次實際動用之資金金額。"""
    if pos.state != STATE_HALF or not pos.pending_add or bar is None:
        return 0.0

    pos.pending_add = False
    be = pos.breakeven_price or (pos.entry_price * BREAKEVEN_MULTIPLIER if pos.entry_price else 0.0)
    p2 = pos.add_trigger_price or 0.0
    p_add = bar.open
    add_cap = p2 * (1.0 + GAP_CHASE_LIMIT_PCT) if p2 > 0 else 0.0
    spent = 0.0

    can_add = (
        pos.use_pyramid
        and not is_red_light(market_light)
        and not is_limit_down_locked(bar)
        and be > 0
        and p_add > be
        and (add_cap <= 0 or p_add <= add_cap)
    )
    if can_add:
        cur_val = pos.position_value_at(p_add)
        q_add = compute_pyramid_add_shares(
            q1_shares=pos.q1_shares,
            p_add=p_add,
            breakeven_price=be,
            risk_unit_dollars=pos.risk_unit_dollars,
            current_position_value=cur_val,
            equity=equity,
            available_gross_dollars=available_gross_dollars,
            max_single_weight_pct=max_single_weight_pct,
            friction_pct=friction_pct,
        )
        if q_add > 0 and pos.entry_price:
            new_total = pos.q1_shares + q_add
            pos.add_date = bar.date
            pos.add_price = round(p_add, 4)
            pos.add_shares = q_add
            pos.total_shares = new_total
            pos.avg_cost = round((pos.q1_shares * pos.entry_price + q_add * p_add) / new_total, 4)
            spent = q_add * p_add
            pos.event_log.append(f"{bar.date} PYRAMID_ADD +{q_add}sh @ {p_add:.2f}")
        else:
            pos.event_log.append(f"{bar.date} PYRAMID_SKIP_CAP")
    else:
        pos.event_log.append(f"{bar.date} PYRAMID_SKIP_GUARD @ {p_add:.2f}")

    # 不論是否成功加碼，達標轉 TRAIL 並將防守線拉升至保本價（只升不降）
    pos.state = STATE_TRAIL
    pos.trailing_stop = round(max(pos.trailing_stop or pos.sl1_price, be), 4)
    return spent


def process_pending_entry_day(
    pos: AsymmetryPosition,
    bar: DailyBar | None,
    *,
    market_light: str,
    equity: float,
    available_gross_dollars: float,
    can_open_new_slot: bool,
    max_single_weight_pct: float,
    friction_pct: float = DEFAULT_FRICTION_PCT,
) -> float:
    """階段 C（檢核 `PENDING` 單當日是否觸發成交或逾期）：回傳新動用資金金額。"""
    if pos.state != STATE_PENDING or bar is None:
        return 0.0

    pos.pending_bars_elapsed += 1
    triggered_price: float | None = None

    if pos.entry_mode == ENTRY_MODE_OPEN:
        if pos.sl1_price < bar.open <= pos.chase_cap and not is_limit_down_locked(bar):
            triggered_price = bar.open
    else:
        pivot = pos.pivot_price or pos.plan_entry
        if (
            bar.high >= pivot
            and pos.sl1_price < bar.open <= pos.chase_cap
            and not is_limit_down_locked(bar)
        ):
            triggered_price = max(bar.open, pivot)

    if triggered_price is None:
        if pos.pending_bars_elapsed >= pos.valid_bars:
            pos.state = STATE_EXPIRED
            pos.event_log.append(f"{bar.date} EXPIRED")
        return 0.0

    if not can_open_new_slot:
        pos.state = STATE_EXPIRED
        pos.exit_reason = "SKIPPED_CAP"
        pos.event_log.append(f"{bar.date} SKIPPED_CAP")
        return 0.0

    q1 = compute_initial_shares(
        entry_price=triggered_price,
        sl1_price=pos.sl1_price,
        risk_unit_dollars=pos.risk_unit_dollars,
        equity=equity,
        available_gross_dollars=available_gross_dollars,
        max_single_weight_pct=max_single_weight_pct,
        use_pyramid=pos.use_pyramid,
    )
    if q1 <= 0:
        pos.state = STATE_EXPIRED
        pos.exit_reason = "SKIPPED_CAP"
        pos.event_log.append(f"{bar.date} SKIPPED_CAP_ZERO_SHARES")
        return 0.0

    pos.state = STATE_HALF
    pos.entry_date = bar.date
    pos.entry_price = round(triggered_price, 4)
    pos.q1_shares = q1
    pos.total_shares = q1
    pos.avg_cost = pos.entry_price
    pos.breakeven_price = round(pos.entry_price * BREAKEVEN_MULTIPLIER, 4)
    pos.add_trigger_price = round(pos.entry_price + (pos.entry_price - pos.sl1_price), 4)
    pos.trailing_stop = pos.sl1_price
    pos.bars_held = 1
    pos.peak_high = bar.high
    pos.peak_close = bar.close
    pos.event_log.append(f"{bar.date} FILLED {q1}sh @ {pos.entry_price:.2f} SL={pos.sl1_price:.2f}")

    # 同日觸發又觸停損：悲觀認定當日停損
    if bar.low <= pos.sl1_price:
        if is_limit_down_locked(bar):
            pos.pending_exit_reason = "STOP_LOSS"
            pos.limit_down_delayed = True
            pos.event_log.append(f"{bar.date} SAME_DAY_SL_LIMIT_DOWN_DEFER")
        else:
            _close_position(
                pos,
                exit_date=bar.date,
                exit_price=min(bar.open, pos.sl1_price),
                exit_reason="STOP_LOSS",
                friction_pct=friction_pct,
            )
        return 0.0

    # 成交當日收盤即強勢突破 +1R 並站穩 17MA
    if bar.close >= pos.add_trigger_price and (bar.ma17 is None or bar.close > bar.ma17):
        if pos.use_pyramid and not is_red_light(market_light):
            pos.pending_add = True
            pos.event_log.append(f"{bar.date} QUEUE_PYRAMID_ADD")
        else:
            pos.state = STATE_TRAIL
            pos.trailing_stop = round(max(pos.sl1_price, pos.breakeven_price), 4)
            pos.event_log.append(f"{bar.date} PROMOTE_TRAIL BE={pos.trailing_stop:.2f}")

    return q1 * pos.entry_price


def process_open_position_eod(
    pos: AsymmetryPosition,
    bar: DailyBar | None,
    *,
    market_light: str,
    friction_pct: float = DEFAULT_FRICTION_PCT,
) -> None:
    """階段 D（既有持倉當日盤中停損與收盤狀態推進；當日剛進場之單不重複呼叫）。"""
    if pos.state not in OPEN_POSITION_STATES or pos.pending_exit_reason or bar is None:
        return

    pos.bars_held += 1

    if pos.state == STATE_HALF:
        # 1. 未獲利前盤中硬停損優先（嚴鎖左尾）
        if bar.low <= pos.sl1_price:
            if is_limit_down_locked(bar):
                pos.pending_exit_reason = "STOP_LOSS"
                pos.limit_down_delayed = True
                pos.event_log.append(f"{bar.date} SL_LIMIT_DOWN_DEFER")
            else:
                _close_position(
                    pos,
                    exit_date=bar.date,
                    exit_price=min(bar.open, pos.sl1_price),
                    exit_reason="STOP_LOSS",
                    friction_pct=friction_pct,
                )
            return

        pos.peak_high = max(pos.peak_high or bar.high, bar.high)
        pos.peak_close = max(pos.peak_close or bar.close, bar.close)

        # 2. 收盤確認站上 P_2 (+1R) 且站穩 17MA ➔ 預約次日開盤加碼或直入 TRAIL
        p2 = pos.add_trigger_price or (
            pos.entry_price + (pos.entry_price - pos.sl1_price) if pos.entry_price else 0.0
        )
        if p2 > 0 and bar.close >= p2 and (bar.ma17 is None or bar.close > bar.ma17):
            if pos.use_pyramid and not is_red_light(market_light):
                pos.pending_add = True
                pos.event_log.append(f"{bar.date} QUEUE_PYRAMID_ADD")
            else:
                be = pos.breakeven_price or (pos.entry_price * BREAKEVEN_MULTIPLIER if pos.entry_price else pos.sl1_price)
                pos.state = STATE_TRAIL
                pos.trailing_stop = round(max(pos.trailing_stop or pos.sl1_price, be), 4)
                pos.event_log.append(f"{bar.date} PROMOTE_TRAIL BE={pos.trailing_stop:.2f}")
            return

        # 3. 10 日死錢時間停損（以期間最高價 High 判定是否摸過 +0.5R）
        if pos.entry_price:
            min_prog = pos.entry_price + TIME_STOP_MIN_R * (pos.entry_price - pos.sl1_price)
            if pos.bars_held >= TIME_STOP_DAYS and (pos.peak_high or 0.0) < min_prog:
                pos.pending_exit_reason = "TIME_STOP"
                pos.event_log.append(f"{bar.date} QUEUE_TIME_STOP bars={pos.bars_held}")
        return

    # STATE_TRAIL：收盤更新單向不減棘輪，收破次日開盤清倉
    pos.peak_high = max(pos.peak_high or bar.high, bar.high)
    pos.peak_close = max(pos.peak_close or bar.close, bar.close)

    candidates = [v for v in (pos.trailing_stop, pos.breakeven_price, pos.sl1_price) if v and v > 0]
    if bar.ma45 is not None and bar.ma45 > 0:
        candidates.append(bar.ma45)
    if bar.atr14 is not None and bar.atr14 > 0 and pos.peak_close:
        chand = pos.peak_close - CHANDELIER_ATR_MULT * bar.atr14
        if chand > 0:
            candidates.append(chand)
    if candidates:
        pos.trailing_stop = round(max(candidates), 4)

    if pos.trailing_stop and bar.close < pos.trailing_stop:
        pos.pending_exit_reason = "TRAIL_STOP"
        pos.event_log.append(
            f"{bar.date} QUEUE_TRAIL_STOP close={bar.close:.2f} < trail={pos.trailing_stop:.2f}"
        )


def position_from_candidate(
    cand: AsymmetryCandidate,
    *,
    equity: float,
    use_pyramid: bool = True,
    base_risk_per_trade_pct: float = BASE_RISK_PER_TRADE_PCT,
) -> AsymmetryPosition:
    """由 T 日凍結候選建立初始 `PENDING` 部位物件。"""
    risk_dollars = round(equity * base_risk_per_trade_pct * cand.regime_risk_mult, 2)
    return AsymmetryPosition(
        stock_id=cand.stock_id,
        stock_name=cand.stock_name,
        industry_category=cand.industry_category,
        signal_date=cand.signal_date,
        entry_mode=cand.entry_mode,
        sources=",".join(cand.sources),
        radar_count=cand.radar_count,
        market_light_at_signal=cand.market_light,
        regime_risk_mult=cand.regime_risk_mult,
        plan_entry=cand.plan_entry_adj,
        pivot_price=cand.pivot_adj,
        chase_cap=cand.chase_cap_adj,
        sl1_price=cand.sl1_adj,
        valid_bars=cand.valid_bars,
        risk_unit_dollars=risk_dollars,
        use_pyramid=use_pyramid,
        rs_20d_pct=cand.rs_20d_pct,
        stop_distance_pct=cand.stop_distance_pct,
        event_log=[f"{cand.signal_date} PENDING mode={cand.entry_mode} plan={cand.plan_entry_adj:.2f} SL1={cand.sl1_adj:.2f}"],
    )


def pending_sort_key(pos: AsymmetryPosition) -> tuple[int, float, float, str, str]:
    """同日多檔 `PENDING` 同時觸發時之確定性優先序（與 Top 5 排序完全一致）。"""
    rs_sort = -(pos.rs_20d_pct if pos.rs_20d_pct is not None else -999.0)
    return (-int(pos.radar_count), float(pos.stop_distance_pct), rs_sort, str(pos.stock_id), str(pos.signal_date))


def step_portfolio_one_day(
    positions: Sequence[AsymmetryPosition],
    *,
    trade_date: str,
    bars_by_stock: Mapping[str, DailyBar],
    market_light: str,
    equity: float,
    cfg: AsymmetryConfig,
    ex_div_ratios: Mapping[str, float] | None = None,
    enforce_portfolio_caps: bool = True,
) -> dict[str, Any]:
    """單一交易日之完整確定性組合推進（帳本增量回填與歷史資金池回測 100% 共用）。

    執行時序：
    0. 除權息比例同步調整（`EX_DIV_ADJUST`，若有）
    A. 處理前日預約平倉（`TIME_STOP` / `TRAIL_STOP` / 跌停順延）
    B. 開盤優先執行既有贏家之預約加碼（`pending_add`，優先於新開倉）
    C. 依確定性排序檢核 `PENDING` 單當日觸發（受併發、總曝險 100%、同產業 3 檔上限控制）
    D. 推進既有持倉當日盤中停損與收盤狀態（不含當日剛成交之新倉，因階段 C 已檢核當日路徑）
    """
    realized_pnl_today = 0.0
    exited_today: list[AsymmetryPosition] = []
    added_today: list[AsymmetryPosition] = []
    filled_today: list[AsymmetryPosition] = []
    newly_filled_ids: set[int] = set()

    # 0. 除權息調整（僅套用於進行中或觀察中之部位）
    if ex_div_ratios:
        for pos in positions:
            if pos.state in ACTIVE_STATES and pos.stock_id in ex_div_ratios:
                apply_corporate_action_adjustment(
                    pos, ratio=float(ex_div_ratios[pos.stock_id]), ex_date=trade_date
                )

    # A. 開盤先平倉前日預約出場之部位，釋放現金與名額
    for pos in positions:
        if pos.state in OPEN_POSITION_STATES and pos.pending_exit_reason:
            bar = bars_by_stock.get(pos.stock_id)
            if process_pending_exit_at_open(pos, bar, friction_pct=cfg.friction_pct):
                realized_pnl_today += float(pos.realized_pnl_dollars or 0.0)
                exited_today.append(pos)

    cur_equity = max(1.0, equity + realized_pnl_today)

    def _current_gross_exposure_dollars() -> float:
        total = 0.0
        for p in positions:
            if p.state in OPEN_POSITION_STATES and p.total_shares > 0:
                b = bars_by_stock.get(p.stock_id)
                px = b.open if b is not None else (p.peak_close or p.avg_cost or p.entry_price or p.plan_entry)
                total += p.position_value_at(px)
        return total

    def _available_gross_dollars() -> float:
        if not enforce_portfolio_caps:
            return cur_equity * 100.0
        max_gross = cur_equity * (cfg.max_gross_exposure_pct / 100.0)
        return max(0.0, max_gross - _current_gross_exposure_dollars())

    # B. 開盤優先執行既有贏家之右側加碼
    for pos in sorted(
        (p for p in positions if p.state == STATE_HALF and p.pending_add),
        key=pending_sort_key,
    ):
        bar = bars_by_stock.get(pos.stock_id)
        spent = process_pending_pyramid_at_open(
            pos,
            bar,
            market_light=market_light,
            equity=cur_equity,
            available_gross_dollars=_available_gross_dollars(),
            max_single_weight_pct=cfg.max_single_weight_pct if enforce_portfolio_caps else 100.0,
            friction_pct=cfg.friction_pct,
        )
        if spent > 0:
            added_today.append(pos)

    # C. 依確定性順序檢核 PENDING 單進場（含同日已表態開盤與盤中樞紐突破）
    pending_list = sorted(
        (p for p in positions if p.state == STATE_PENDING and p.signal_date < trade_date),
        key=pending_sort_key,
    )
    for pos in pending_list:
        bar = bars_by_stock.get(pos.stock_id)
        if bar is None:
            continue
        open_positions = [p for p in positions if p.state in OPEN_POSITION_STATES]
        if enforce_portfolio_caps:
            slot_ok = len(open_positions) < cfg.max_concurrent_positions
            sec = str(pos.industry_category or "").strip()
            if slot_ok and sec:
                sec_cnt = sum(1 for p in open_positions if str(p.industry_category or "").strip() == sec)
                if sec_cnt >= cfg.max_per_sector:
                    slot_ok = False
        else:
            slot_ok = True

        prev_state = pos.state
        process_pending_entry_day(
            pos,
            bar,
            market_light=market_light,
            equity=cur_equity,
            available_gross_dollars=_available_gross_dollars(),
            can_open_new_slot=slot_ok,
            max_single_weight_pct=cfg.max_single_weight_pct if enforce_portfolio_caps else 100.0,
            friction_pct=cfg.friction_pct,
        )
        if prev_state == STATE_PENDING and pos.entry_date == trade_date:
            newly_filled_ids.add(id(pos))
            filled_today.append(pos)
            if pos.state == STATE_CLOSED:
                realized_pnl_today += float(pos.realized_pnl_dollars or 0.0)
                exited_today.append(pos)

    # D. 既有持倉當日盤中停損與收盤狀態推進
    for pos in positions:
        if id(pos) in newly_filled_ids:
            continue
        if pos.state not in OPEN_POSITION_STATES:
            continue
        bar = bars_by_stock.get(pos.stock_id)
        prev_state = pos.state
        process_open_position_eod(
            pos,
            bar,
            market_light=market_light,
            friction_pct=cfg.friction_pct,
        )
        if prev_state in OPEN_POSITION_STATES and pos.state == STATE_CLOSED:
            realized_pnl_today += float(pos.realized_pnl_dollars or 0.0)
            exited_today.append(pos)

    # 計算當日收盤總淨值（已實現淨損益 + 持倉未實現淨損益）
    unrealized_today = 0.0
    for pos in positions:
        if pos.state in OPEN_POSITION_STATES and pos.total_shares > 0 and pos.avg_cost:
            bar = bars_by_stock.get(pos.stock_id)
            mark_px = bar.close if bar is not None else (pos.peak_close or pos.avg_cost)
            unrealized_today += compute_net_pnl_dollars(
                pos.total_shares, pos.avg_cost, mark_px, friction_pct=cfg.friction_pct
            )

    return {
        "trade_date": trade_date,
        "realized_pnl_today": round(realized_pnl_today, 2),
        "unrealized_pnl_eod": round(unrealized_today, 2),
        "exited_today": exited_today,
        "added_today": added_today,
        "filled_today": filled_today,
    }

