"""無未來函數量化回測、飆股指紋逆向工程與 AI／行為審計實驗室 (`quant/backtest_lab.py`).

SASD v6.5.0（PLAN 3）：
1. **嚴格防未來函數**：
   - T 日收盤產生訊號 → **`T+1` 開盤價 × `(1 + friction_pct/100)` 進場**（預設雙邊摩擦成本 `0.585%`，涵蓋折讓手續費、0.3% 證交稅與盤中零股滑價緩衝）。
   - 若同根 K 線同時觸及停利與停損，一律**停損優先悲觀認定**。
   - 月營收與季報強制過濾 `available_date <= signal_date`（Point-in-Time）。
2. **三大研究命令**：
   - `mine_winner_fingerprints()`：從歷史找出「20 日漲幅 >= +20% 且最大回撤 <= -8%」之真實波段股，回溯 **T-15 / T-10 / T-5 / T-1** 的 12 項核心特徵並計算 **Cohen's d** 分離度。
   - `compare_strategies()`：同場 PK 9 組策略（`legacy_alignment_v64`, `alignment_v65`, `legacy_rebound_v64`, `rebound_v65_r1`, `rebound_v65_r2`, `early_radar_a/b/c`, `baseline_ma_5_20_60_120_240`），追蹤 **T+5 / T+10 / T+20 / T+40**，並按大盤綠／黃／紅燈分層。
   - `audit_ai_and_behavior()`：直接讀取鏡像自 Google Sheets 之 `Signal_Audit_Log` + `AI_Daily_Picks` 立即產出 AI 勝率與錯殺率報告；加 `--include-private` 時**另存獨立 `PRIVATE_` 本地報告**對照個人對帳單行為偏誤。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import date, datetime
import math
from pathlib import Path
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from early_radar import (
    evaluate_radar_a_accum,
    evaluate_radar_b_vcp,
    evaluate_radar_c_turnaround,
)
from market_lake import DEFAULT_MARKET_LAKE_PATH, DEFAULT_PRIVATE_TRADES_PATH, MarketLakeStore

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
DEFAULT_FRICTION_PCT = 0.585  # 手續費 + 0.3% 證交稅 + 盤中零股滑價緩衝
DEFAULT_RESEARCH_DIR = Path("finmind_reports") / "research"
HORIZONS: tuple[int, ...] = (5, 10, 20, 40)


def _today_iso() -> str:
    return datetime.now(TAIPEI_TZ).date().isoformat()


def _safe_float(v: object) -> float | None:
    try:
        if v is None or v == "":
            return None
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def evaluate_trade_horizons(
    future_bars: pd.DataFrame,
    *,
    friction_pct: float = DEFAULT_FRICTION_PCT,
    stop_loss: float | None = None,
    take_profit: float | None = None,
    horizons: Sequence[int] = HORIZONS,
) -> dict[str, Any] | None:
    """以 T+1 開盤價加計雙邊摩擦成本計算多期 (T+5/10/20/40) 淨報酬與 MFE/MAE。"""
    if future_bars is None or future_bars.empty:
        return None
    open_t1 = _safe_float(future_bars.iloc[0].get("open"))
    if open_t1 is None or open_t1 <= 0:
        open_t1 = _safe_float(future_bars.iloc[0].get("close"))
    if open_t1 is None or open_t1 <= 0:
        return None

    eff_entry = open_t1 * (1.0 + float(friction_pct) / 100.0)
    out: dict[str, Any] = {"entry_price": round(eff_entry, 4), "outcome_sl_tp": "HOLD"}

    # 悲觀路徑（同日同時觸及 SL 與 TP 一律判停損優先）
    if stop_loss is not None or take_profit is not None:
        exit_ret: float | None = None
        for row in future_bars.head(max(horizons)).itertuples(index=False):
            lo = _safe_float(getattr(row, "min", getattr(row, "low", None)))
            hi = _safe_float(getattr(row, "max", getattr(row, "high", None)))
            if stop_loss is not None and lo is not None and lo <= stop_loss:
                out["outcome_sl_tp"] = "STOP_LOSS"
                exit_ret = (stop_loss / eff_entry - 1.0) * 100.0
                break
            if take_profit is not None and hi is not None and hi >= take_profit:
                out["outcome_sl_tp"] = "TAKE_PROFIT"
                exit_ret = (take_profit / eff_entry - 1.0) * 100.0
                break
        if exit_ret is not None:
            out["sl_tp_return_pct"] = round(exit_ret, 3)

    n = len(future_bars)
    for h in horizons:
        if n >= h:
            c_h = _safe_float(future_bars.iloc[h - 1].get("close"))
            out[f"ret_{h}d_pct"] = round((c_h / eff_entry - 1.0) * 100.0, 3) if (c_h and c_h > 0) else None
        else:
            out[f"ret_{h}d_pct"] = None

    win20 = future_bars.head(20)
    hi_col = "max" if "max" in win20.columns else ("high" if "high" in win20.columns else "close")
    lo_col = "min" if "min" in win20.columns else ("low" if "low" in win20.columns else "close")
    hi_max = pd.to_numeric(win20[hi_col], errors="coerce").max()
    lo_min = pd.to_numeric(win20[lo_col], errors="coerce").min()
    out["mfe_20d_pct"] = round((float(hi_max) / eff_entry - 1.0) * 100.0, 3) if pd.notna(hi_max) else None
    out["mae_20d_pct"] = round((float(lo_min) / eff_entry - 1.0) * 100.0, 3) if pd.notna(lo_min) else None
    return out


def compute_cohens_d(pos_vals: Sequence[float], neg_vals: Sequence[float]) -> float | None:
    """計算飆股組 vs 非飆股母體之 Cohen's d 標準化分離度。"""
    p = [float(x) for x in pos_vals if x is not None and math.isfinite(float(x))]
    n = [float(x) for x in neg_vals if x is not None and math.isfinite(float(x))]
    if len(p) < 5 or len(n) < 5:
        return None
    mp = sum(p) / len(p)
    mn = sum(n) / len(n)
    vp = sum((x - mp) ** 2 for x in p) / (len(p) - 1)
    vn = sum((x - mn) ** 2 for x in n) / (len(n) - 1)
    pooled = math.sqrt(((len(p) - 1) * vp + (len(n) - 1) * vn) / (len(p) + len(n) - 2))
    if pooled <= 1e-12:
        return 0.0
    return round((mp - mn) / pooled, 3)


def summarize_return_series(returns: Sequence[float | None]) -> dict[str, Any]:
    clean = [float(x) for x in returns if x is not None and math.isfinite(float(x))]
    cnt = len(clean)
    if cnt == 0:
        return {
            "count": 0,
            "win_rate_pct": None,
            "mean_pct": None,
            "median_pct": None,
            "profit_factor": None,
            "max_consec_losses": 0,
        }
    wins = [x for x in clean if x > 0]
    losses = [x for x in clean if x < 0]
    sum_w = sum(wins)
    sum_l = abs(sum(losses))
    pf = round(sum_w / sum_l, 2) if sum_l > 0 else (99.9 if sum_w > 0 else 0.0)
    s_clean = sorted(clean)
    mid = cnt // 2
    med = s_clean[mid] if cnt % 2 == 1 else (s_clean[mid - 1] + s_clean[mid]) / 2.0
    max_cl = 0
    cur_cl = 0
    for x in clean:
        if x < 0:
            cur_cl += 1
            max_cl = max(max_cl, cur_cl)
        else:
            cur_cl = 0
    return {
        "count": cnt,
        "win_rate_pct": round(len(wins) / cnt * 100.0, 1),
        "mean_pct": round(sum(clean) / cnt, 2),
        "median_pct": round(med, 2),
        "profit_factor": pf,
        "max_consec_losses": max_cl,
    }


def _classify_index_regimes(index_series: pd.Series) -> dict[str, str]:
    """依 TAIEX 收盤／MA17／MA45 計算每日歷史大盤氣候（🟢綠燈 / 🟡黃燈 / 🔴紅燈）。"""
    if index_series is None or index_series.empty:
        return {}
    s = index_series.sort_index()
    ma17 = s.rolling(17, min_periods=17).mean()
    ma45 = s.rolling(45, min_periods=45).mean()
    out: dict[str, str] = {}
    for i, (dt_s, c) in enumerate(s.items()):
        m17 = ma17.iloc[i]
        m45 = ma45.iloc[i]
        if pd.isna(m17) or pd.isna(m45):
            out[str(dt_s)] = "⚪未知"
            continue
        m17_prev = ma17.iloc[i - 1] if i > 0 else m17
        m45_prev = ma45.iloc[i - 1] if i > 0 else m45
        if c >= m17 and m17 >= m17_prev:
            out[str(dt_s)] = "🟢綠燈"
        elif c < m45 and m45 < m45_prev:
            out[str(dt_s)] = "🔴紅燈"
        else:
            out[str(dt_s)] = "🟡黃燈"
    return out


def _prepare_stock_features(df: pd.DataFrame, bench_ret20_map: Mapping[str, float]) -> pd.DataFrame:
    """為單股日 K 批次向量化計算均線、傳統均線、布林帶寬百分位、量能與 RS。"""
    from finmind_stock_scanner import add_moving_averages

    g = add_moving_averages(df)
    c = pd.to_numeric(g["close"], errors="coerce")
    for p in (5, 20, 60, 120, 240):
        g[f"MA{p}"] = c.rolling(window=p, min_periods=p).mean()
    g["date_str"] = pd.to_datetime(g["date"]).dt.strftime("%Y-%m-%d")
    g["bias17_pct"] = (c - g["MA17"]) / g["MA17"] * 100.0
    g["ma17_ma45_gap_pct"] = (g["MA17"] - g["MA45"]) / g["MA45"] * 100.0
    bb_mid = pd.to_numeric(g["BB_MID"], errors="coerce")
    bb_w = (pd.to_numeric(g["BB_UPPER"], errors="coerce") - pd.to_numeric(g["BB_LOWER"], errors="coerce")) / bb_mid.replace(0.0, float("nan"))
    g["bb_width"] = bb_w
    g["bb_width_pct_rank"] = bb_w.rolling(60, min_periods=15).apply(
        lambda arr: (arr <= arr.iloc[-1]).sum() / len(arr) * 100.0, raw=False
    )
    v = pd.to_numeric(g["vol_lots"], errors="coerce")
    m = pd.to_numeric(g["Trading_money"], errors="coerce") if "Trading_money" in g.columns else (v * 1000.0 * c)
    g["med_vol_20d"] = v.rolling(20, min_periods=20).median()
    g["med_money_20d"] = m.rolling(20, min_periods=20).median()
    g["vol_ratio_5_20"] = pd.to_numeric(g["vol_ma5_lots"], errors="coerce") / pd.to_numeric(g["vol_ma20_lots"], errors="coerce").replace(0.0, float("nan"))
    g["day_vol_ratio"] = v / pd.to_numeric(g["vol_ma20_lots"], errors="coerce").replace(0.0, float("nan"))
    s_ret20 = (c / c.shift(20) - 1.0) * 100.0
    b_ret20 = g["date_str"].map(bench_ret20_map)
    g["rs_20d_pct"] = (s_ret20 - b_ret20).round(2)
    return g


def _legacy_alignment_v64(row_series: pd.Series) -> bool:
    """舊版 v6.4 19:00 公式（對照組：只看 MA3 >= max、無 close>=MA、無斜率收斂、無乖離上限）。"""
    vals = [_safe_float(row_series.get(k)) for k in ("MA3", "MA17", "MA45", "MA117", "MA189")]
    if any(v is None or v <= 0 for v in vals):
        return False
    ma3, ma17, ma45, ma117, ma189 = vals  # type: ignore[misc]
    if ma3 < max(ma17, ma45, ma117, ma189):
        return False
    if not (ma45 > ma117 > ma189):
        return False
    gap = round((ma17 - ma45) / ma17 * 100.0, 2)
    return -1.5 <= gap <= 2.5


def _baseline_traditional_ma(g: pd.DataFrame, i: int) -> bool:
    """市場傳統均線消融對照組：MA(5,20,60,120,240) 剛金叉／即將金叉 + close 站上雙線。"""
    if i < 2:
        return False
    cur = g.iloc[i]
    prev = g.iloc[i - 1]
    vals = [_safe_float(cur.get(k)) for k in ("close", "MA5", "MA20", "MA60", "MA120", "MA240")]
    if any(v is None or v <= 0 for v in vals):
        return False
    cl, ma5, ma20, ma60, ma120, ma240 = vals  # type: ignore[misc]
    if cl < max(ma20, ma60) or ma5 < max(ma20, ma60, ma120, ma240):
        return False
    if not (ma60 > ma120 > ma240):
        return False
    gap = (ma20 - ma60) / ma60 * 100.0
    if not (-1.5 <= round(gap, 2) <= 2.5):
        return False
    pm20 = _safe_float(prev.get("MA20"))
    if pm20 is not None and ma20 < pm20:
        return False
    bias20 = (cl - ma20) / ma20 * 100.0
    return bias20 <= 8.0


def _load_aux_tables_for_backtest(
    store: MarketLakeStore,
    start_date: str,
    end_date: str,
) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame], dict[str, pd.DataFrame], dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
    """一次載入輔助資料表供高速 Point-in-Time 查詢（避免逐日 N+1 SQL）。"""
    with closing(store._connect()) as conn:  # noqa: SLF001
        inst_df = pd.read_sql_query(
            "SELECT stock_id, date, trust_net_shares, total_net_shares FROM daily_institutional WHERE date >= ? AND date <= ? ORDER BY stock_id, date",
            conn,
            params=[start_date, end_date],
        )
        margin_df = pd.read_sql_query(
            "SELECT stock_id, date, margin_balance FROM daily_margin WHERE date >= ? AND date <= ? ORDER BY stock_id, date",
            conn,
            params=[start_date, end_date],
        )
        val_df = pd.read_sql_query(
            "SELECT stock_id, date, pe FROM daily_valuation WHERE date >= ? AND date <= ? ORDER BY stock_id, date",
            conn,
            params=[start_date, end_date],
        )
        rev_df = pd.read_sql_query(
            "SELECT stock_id, rev_ym, mom_pct, yoy_pct, available_date FROM monthly_revenue WHERE available_date <= ? ORDER BY stock_id, available_date, rev_ym",
            conn,
            params=[end_date],
        )
        tdcc_df = pd.read_sql_query(
            "SELECT stock_id, week_date, pct_1000_plus FROM weekly_tdcc WHERE week_date <= ? ORDER BY stock_id, week_date",
            conn,
            params=[end_date],
        )

    def _to_map(df: pd.DataFrame) -> dict[str, pd.DataFrame]:
        if df.empty:
            return {}
        return {str(k): grp.reset_index(drop=True) for k, grp in df.groupby("stock_id", sort=False)}

    return _to_map(inst_df), _to_map(margin_df), _to_map(val_df), _to_map(rev_df), _to_map(tdcc_df)


def _pit_aux_snapshot(
    dt_str: str,
    inst_g: pd.DataFrame | None,
    margin_g: pd.DataFrame | None,
    val_g: pd.DataFrame | None,
    rev_g: pd.DataFrame | None,
    tdcc_g: pd.DataFrame | None,
) -> dict[str, Any]:
    """嚴格 Point-in-Time (<= dt_str) 擷取籌碼／營收／集保／估值特徵。"""
    out: dict[str, Any] = {
        "trust_5d_lots": None,
        "inst_5d_lots": None,
        "inst_pos_days_5d": 0,
        "margin_5d_chg_lots": None,
        "pe": None,
        "rev_yoy_pct": None,
        "rev_mom_pct": None,
        "prev_yoy_pct": None,
        "rev_yoy_accel": None,
        "tdcc_1000_diff": None,
    }
    if inst_g is not None and not inst_g.empty:
        sub = inst_g[inst_g["date"] <= dt_str].tail(5)
        if not sub.empty:
            out["trust_5d_lots"] = round(float(sub["trust_net_shares"].sum()) / 1000.0, 1)
            out["inst_5d_lots"] = round(float(sub["total_net_shares"].sum()) / 1000.0, 1)
            out["inst_pos_days_5d"] = int((sub["total_net_shares"] > 0).sum())
    if margin_g is not None and not margin_g.empty:
        sub = margin_g[margin_g["date"] <= dt_str].tail(6)
        if len(sub) >= 2:
            out["margin_5d_chg_lots"] = float(sub["margin_balance"].iloc[-1] - sub["margin_balance"].iloc[0])
    if val_g is not None and not val_g.empty:
        sub = val_g[val_g["date"] <= dt_str].tail(1)
        if not sub.empty:
            out["pe"] = _safe_float(sub["pe"].iloc[0])
    if rev_g is not None and not rev_g.empty:
        sub = rev_g[rev_g["available_date"] <= dt_str]
        if not sub.empty:
            cur_yoy = _safe_float(sub["yoy_pct"].iloc[-1])
            out["rev_yoy_pct"] = cur_yoy
            out["rev_mom_pct"] = _safe_float(sub["mom_pct"].iloc[-1])
            if len(sub) >= 2:
                py = _safe_float(sub["yoy_pct"].iloc[-2])
                out["prev_yoy_pct"] = py
                if cur_yoy is not None and py is not None:
                    out["rev_yoy_accel"] = round(cur_yoy - py, 2)
    if tdcc_g is not None and not tdcc_g.empty:
        sub = tdcc_g[tdcc_g["week_date"] <= dt_str].tail(2)
        if len(sub) >= 2:
            out["tdcc_1000_diff"] = round(float(sub["pct_1000_plus"].iloc[-1] - sub["pct_1000_plus"].iloc[-2]), 2)
    return out


# --------------------------------------------------------------------------- #
# 1. Winner Fingerprint Reverse Engineering
# --------------------------------------------------------------------------- #
def mine_winner_fingerprints(
    db_path: Path | str = DEFAULT_MARKET_LAKE_PATH,
    *,
    from_date: str | None = None,
    to_date: str | None = None,
    horizon_days: int = 20,
    min_gain_pct: float = 20.0,
    max_dd_pct: float = -8.0,
    cooldown_days: int = 20,
    config: Mapping[str, object] | None = None,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """逆向工程歷史真實波段飆股，統計 T-15 / T-10 / T-5 / T-1 的共通指紋與 Cohen's d。"""
    from taxonomy_service import DEFAULT_MIN_STOCK_PRICE_TWD, resolve_liquidity_tier

    store = MarketLakeStore(db_path)
    st = store.status_summary()
    end_dt = to_date or st["max_date"] or _today_iso()
    start_dt = from_date or st["min_date"] or "2020-01-01"
    cfg = config or {}
    min_price = float(cfg.get("min_stock_price_twd", DEFAULT_MIN_STOCK_PRICE_TWD))
    tiers = cfg.get("liquidity_tiers") if isinstance(cfg.get("liquidity_tiers"), list) else None

    bars_df = store.load_bars_dataframe(start_dt, end_dt, adjusted=True, include_delisted=True)
    if bars_df.empty:
        md = f"# 飆股前兆指紋報告 ({_today_iso()})\n\n⚠️ 資料湖 `{db_path}` 尚無日 K 資料，請先執行 `lake-backfill --years 2`。\n"
        out_p = output_path or (DEFAULT_RESEARCH_DIR / f"{_today_iso()}_winner_fingerprint.md")
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(md, encoding="utf-8")
        return {"winner_events": 0, "baseline_samples": 0, "report_path": str(out_p), "markdown": md}

    idx_s = store.load_index_close_series("TAIEX", start_dt, end_dt)
    bench_ret20 = ((idx_s / idx_s.shift(20) - 1.0) * 100.0).dropna().to_dict() if len(idx_s) >= 21 else {}
    inst_m, margin_m, val_m, rev_m, tdcc_m = _load_aux_tables_for_backtest(store, start_dt, end_dt)

    feature_names = (
        "bias17_pct",
        "ma17_ma45_gap_pct",
        "bb_width_pct_rank",
        "vol_ratio_5_20",
        "rs_20d_pct",
        "trust_5d_lots",
        "inst_5d_lots",
        "margin_5d_chg_lots",
        "tdcc_1000_diff",
        "rev_yoy_pct",
        "rev_yoy_accel",
        "pe",
    )
    offsets = (15, 10, 5, 1)
    winner_feats: dict[int, dict[str, list[float]]] = {
        off: {fn: [] for fn in feature_names} for off in offsets
    }
    base_feats: dict[str, list[float]] = {fn: [] for fn in feature_names}
    winner_examples: list[dict[str, Any]] = []

    for sid_raw, raw_g in bars_df.groupby("stock_id", sort=False):
        sid = str(sid_raw).strip()
        if len(raw_g) < max(65, horizon_days + 25):
            continue
        g = _prepare_stock_features(raw_g, bench_ret20)
        closes = g["close"].to_numpy()
        lows = pd.to_numeric(g["min"], errors="coerce").to_numpy()
        med_vs = g["med_vol_20d"].to_numpy()
        med_ms = g["med_money_20d"].to_numpy()
        dates = g["date_str"].to_numpy()

        last_win_idx = -9999
        for i in range(45, len(g) - horizon_days):
            c0 = float(closes[i])
            if not (math.isfinite(c0) and c0 >= min_price):
                continue
            mv, mm = med_vs[i], med_ms[i]
            if not (math.isfinite(mv) and math.isfinite(mm)):
                continue
            tier = resolve_liquidity_tier(c0, tiers)
            if mv < tier["min_med_vol_20d_lots"] or mm < tier["min_med_turnover_20d_twd"]:
                continue

            fwd_c = closes[i + 1 : i + 1 + horizon_days]
            fwd_l = lows[i + 1 : i + 1 + horizon_days]
            end_gain = (float(fwd_c[-1]) / c0 - 1.0) * 100.0
            max_gain = (float(max(fwd_c)) / c0 - 1.0) * 100.0
            min_dd = (float(min(fwd_l)) / c0 - 1.0) * 100.0
            is_win = (max_gain >= min_gain_pct or end_gain >= min_gain_pct) and min_dd >= max_dd_pct

            if is_win and (i - last_win_idx) >= cooldown_days:
                last_win_idx = i
                winner_examples.append(
                    {
                        "stock_id": sid,
                        "stock_name": str(g.iloc[i].get("stock_name") or ""),
                        "t0_date": str(dates[i]),
                        "close_t0": round(c0, 2),
                        "max_gain_20d_pct": round(max_gain, 1),
                        "min_dd_20d_pct": round(min_dd, 1),
                    }
                )
                for off in offsets:
                    k = i - off
                    if k < 20:
                        continue
                    rk = g.iloc[k]
                    aux = _pit_aux_snapshot(
                        str(dates[k]),
                        inst_m.get(sid),
                        margin_m.get(sid),
                        val_m.get(sid),
                        rev_m.get(sid),
                        tdcc_m.get(sid),
                    )
                    for fn in feature_names:
                        val = _safe_float(rk.get(fn)) if fn in rk.index else _safe_float(aux.get(fn))
                        if val is not None:
                            winner_feats[off][fn].append(val)
            elif i % 10 == 0 and not is_win:
                rk = g.iloc[i]
                aux = _pit_aux_snapshot(
                    str(dates[i]),
                    inst_m.get(sid),
                    margin_m.get(sid),
                    val_m.get(sid),
                    rev_m.get(sid),
                    tdcc_m.get(sid),
                )
                for fn in feature_names:
                    val = _safe_float(rk.get(fn)) if fn in rk.index else _safe_float(aux.get(fn))
                    if val is not None:
                        base_feats[fn].append(val)

    def _med(xs: list[float]) -> str:
        if not xs:
            return "N/A"
        s = sorted(xs)
        m = len(s) // 2
        v = s[m] if len(s) % 2 == 1 else (s[m - 1] + s[m]) / 2.0
        return f"{v:.2f}"

    rows_md = []
    ranked_d: list[tuple[float, str]] = []
    for fn in feature_names:
        d_t1 = compute_cohens_d(winner_feats[1][fn], base_feats[fn])
        d_t5 = compute_cohens_d(winner_feats[5][fn], base_feats[fn])
        ranked_d.append((abs(d_t5) if d_t5 is not None else -1.0, fn))
        rows_md.append(
            f"| `{fn}` | {_med(winner_feats[15][fn])} | {_med(winner_feats[10][fn])} | "
            f"{_med(winner_feats[5][fn])} | {_med(winner_feats[1][fn])} | {_med(base_feats[fn])} | "
            f"{f'{d_t5:+.3f}' if d_t5 is not None else 'N/A'} | {f'{d_t1:+.3f}' if d_t1 is not None else 'N/A'} |"
        )

    lines = [
        f"# 🔬 飆股前兆指紋逆向工程報告 ({_today_iso()})",
        "",
        f"- **資料區間**：`{start_dt}` ~ `{end_dt}`（{st['full_trading_days']} 個完整交易日）",
        f"- **飆股定義**：流動性達標且未來 `{horizon_days}` 交易日漲幅 `>= +{min_gain_pct:g}%`、最大回撤 `>= {max_dd_pct:g}%`（同股冷卻 `{cooldown_days}` 日）",
        f"- **命中獨立飆股事件數**：**{len(winner_examples)} 筆**｜非飆股抽樣基準：**{len(base_feats['bias17_pct'])} 筆**",
        "",
        "## 一、起漲前 T-15 ~ T-1 特徵中位數 vs 非飆股母體（含 Cohen's d 分離度）",
        "",
        "| 特徵欄位 | T-15 | T-10 | T-5 | T-1 | 非飆股基準 | d (T-5) | d (T-1) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        *rows_md,
        "",
        "> 💡 `|Cohen's d| >= 0.2` 具小幅區辨力、`>= 0.5` 中度、`>= 0.8` 高度；`d > 0` 代表飆股該指標高於母體，`d < 0` 代表低於母體（例如量縮比與布林帶寬）。",
    ]
    if winner_examples:
        top_ex = sorted(winner_examples, key=lambda x: -x["max_gain_20d_pct"])[:15]
        lines.extend(
            [
                "",
                "## 二、代表性波段飆股樣本（Top 15）",
                "",
                "| 起漲日 (T0) | 代號 | 名稱 | T0 收盤 | 20日最大漲幅 | 期間最大回撤 |",
                "| :--- | :--- | :--- | ---: | ---: | ---: |",
                *[
                    f"| {e['t0_date']} | `{e['stock_id']}` | {e['stock_name']} | {e['close_t0']:.2f} | +{e['max_gain_20d_pct']:.1f}% | {e['min_dd_20d_pct']:.1f}% |"
                    for e in top_ex
                ],
            ]
        )

    md = "\n".join(lines) + "\n"
    out_p = output_path or (DEFAULT_RESEARCH_DIR / f"{_today_iso()}_winner_fingerprint.md")
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(md, encoding="utf-8")
    return {
        "winner_events": len(winner_examples),
        "baseline_samples": len(base_feats["bias17_pct"]),
        "report_path": str(out_p),
        "markdown": md,
    }


# --------------------------------------------------------------------------- #
# 2. Head-to-Head Strategy Backtest & Ablation Study
# --------------------------------------------------------------------------- #
def compare_strategies(
    db_path: Path | str = DEFAULT_MARKET_LAKE_PATH,
    *,
    from_date: str | None = None,
    to_date: str | None = None,
    friction_pct: float = DEFAULT_FRICTION_PCT,
    sample_step_days: int = 1,
    config: Mapping[str, object] | None = None,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """9 組策略同場無未來函數回測（T+1 開盤進場、含摩擦成本、大盤紅黃綠燈分層）。"""
    from finmind_stock_scanner import classify_latest_signal, classify_rebound_signal
    from taxonomy_service import DEFAULT_MIN_STOCK_PRICE_TWD, resolve_liquidity_tier

    store = MarketLakeStore(db_path)
    st = store.status_summary()
    end_dt = to_date or st["max_date"] or _today_iso()
    start_dt = from_date or st["min_date"] or "2020-01-01"
    cfg = config or {}
    min_price = float(cfg.get("min_stock_price_twd", DEFAULT_MIN_STOCK_PRICE_TWD))
    tiers = cfg.get("liquidity_tiers") if isinstance(cfg.get("liquidity_tiers"), list) else None

    strategy_names = (
        "legacy_alignment_v64",
        "alignment_v65",
        "legacy_rebound_v64",
        "rebound_v65_r1",
        "rebound_v65_r2",
        "early_radar_a_accum",
        "early_radar_b_vcp",
        "early_radar_c_turnaround",
        "baseline_ma_5_20_60_120_240",
    )
    records: dict[str, list[dict[str, Any]]] = {k: [] for k in strategy_names}

    bars_df = store.load_bars_dataframe(start_dt, end_dt, adjusted=True, include_delisted=True)
    if bars_df.empty:
        md = f"# 策略消融回測報告 ({_today_iso()})\n\n⚠️ 資料湖 `{db_path}` 尚無日 K 資料，請先執行 `lake-backfill --years 2`。\n"
        out_p = output_path or (DEFAULT_RESEARCH_DIR / f"{_today_iso()}_strategy_comparison.md")
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(md, encoding="utf-8")
        return {"records": records, "report_path": str(out_p), "markdown": md}

    idx_s = store.load_index_close_series("TAIEX", start_dt, end_dt)
    bench_ret20 = ((idx_s / idx_s.shift(20) - 1.0) * 100.0).dropna().to_dict() if len(idx_s) >= 21 else {}
    regime_map = _classify_index_regimes(idx_s)
    inst_m, margin_m, val_m, rev_m, tdcc_m = _load_aux_tables_for_backtest(store, start_dt, end_dt)

    step = max(1, int(sample_step_days))
    for sid_raw, raw_g in bars_df.groupby("stock_id", sort=False):
        sid = str(sid_raw).strip()
        if len(raw_g) < 200:
            continue
        g = _prepare_stock_features(raw_g, bench_ret20)
        last_hit: dict[str, int] = {k: -999 for k in strategy_names}

        for i in range(189, len(g) - 6, step):
            cur = g.iloc[i]
            dt_str = str(cur["date_str"])
            c0 = _safe_float(cur["close"])
            if c0 is None or c0 <= 0:
                continue
            mv = _safe_float(cur.get("med_vol_20d")) or 0.0
            mm = _safe_float(cur.get("med_money_20d")) or 0.0
            # 舊版只看 5,000 萬；新版套用 tiered_and
            legacy_liq_ok = mm >= 50_000_000.0
            tier = resolve_liquidity_tier(c0, tiers)
            v65_liq_ok = (c0 >= min_price and mv >= tier["min_med_vol_20d_lots"] and mm >= tier["min_med_turnover_20d_twd"])
            if not (legacy_liq_ok or v65_liq_ok):
                continue

            fwd = g.iloc[i + 1 : i + 45]
            regime = regime_map.get(dt_str, "⚪未知")

            def _record(sname: str, sl: float | None = None, tp: float | None = None) -> None:
                if i - last_hit[sname] < 5:
                    return
                ev = evaluate_trade_horizons(fwd, friction_pct=friction_pct, stop_loss=sl, take_profit=tp)
                if ev is not None:
                    ev["stock_id"] = sid
                    ev["signal_date"] = dt_str
                    ev["regime"] = regime
                    records[sname].append(ev)
                    last_hit[sname] = i

            if legacy_liq_ok and _legacy_alignment_v64(cur):
                _record("legacy_alignment_v64")

            if v65_liq_ok:
                win_slice = g.iloc[max(0, i - 65) : i + 1]
                sig_v65 = classify_latest_signal(
                    win_slice,
                    min_price=min_price,
                    max_bias17_pct=float(cfg.get("alignment_max_bias17_pct", 10.0)),
                    min_close_strength=float(cfg.get("alignment_min_close_strength", 0.30)),
                    max_daily_drop_pct=float(cfg.get("alignment_max_daily_drop_pct", -3.0)),
                    min_ma45_slope_5d_pct=float(cfg.get("alignment_min_ma45_slope_5d_pct", -1.0)),
                )
                if sig_v65 is not None:
                    rs_v = _safe_float(cur.get("rs_20d_pct"))
                    if rs_v is None or rs_v >= float(cfg.get("alignment_min_rs_20d_pct", -2.0)):
                        _record("alignment_v65")

                if _baseline_traditional_ma(g, i):
                    _record("baseline_ma_5_20_60_120_240")

                reb_v65 = classify_rebound_signal(
                    win_slice,
                    min_price=min_price,
                    enable_r2=bool(cfg.get("rebound_enable_r2", True)),
                    support_mas=(
                        cfg.get("rebound_support_mas")
                        if isinstance(cfg.get("rebound_support_mas"), list)
                        else None
                    ),
                    r1_min_room_pct=(
                        float(cfg["rebound_r1_min_room_pct"])
                        if cfg.get("rebound_r1_min_room_pct") is not None
                        else None
                    ),
                    r1_min_rr_ratio=(
                        float(cfg["rebound_r1_min_rr_ratio"])
                        if cfg.get("rebound_r1_min_rr_ratio") is not None
                        else None
                    ),
                    r1_require_momentum_turn=bool(cfg.get("rebound_r1_require_momentum_turn", False)),
                    r2_max_close_gap_pct=float(cfg.get("rebound_r2_max_close_gap_pct", 7.0)),
                    r2_min_l12_gap_pct=float(cfg.get("rebound_r2_min_l12_gap_pct", -5.0)),
                    min_drop_atr_mult=float(cfg.get("rebound_min_drop_atr_mult", 3.5)),
                    min_rr_ratio=float(cfg.get("rebound_min_rr_ratio", 1.2)),
                    require_volume_contraction=bool(cfg.get("rebound_require_volume_contraction", True)),
                )
                if reb_v65 is not None:
                    sl_v = _safe_float(reb_v65.get("hard_stop_loss"))
                    tp_v = _safe_float(reb_v65.get("tp1_price"))
                    if reb_v65["rebound_subtype"] == "REBOUND_TOUCH_HOLD":
                        _record("rebound_v65_r1", sl=sl_v, tp=tp_v)
                    else:
                        _record("rebound_v65_r2", sl=sl_v, tp=tp_v)

                # Early radars
                prev_c = _safe_float(g.iloc[i - 1]["close"]) or c0
                hi_d, lo_d = _safe_float(cur.get("max")) or c0, _safe_float(cur.get("min")) or c0
                cs_d = (c0 - lo_d) / (hi_d - lo_d) if hi_d > lo_d else 1.0
                m189_s = _safe_float(g.iloc[max(0, i - 20)].get("MA189"))
                m189_c = _safe_float(cur.get("MA189"))
                tech_snap = {
                    "close": c0,
                    "ma17": _safe_float(cur.get("MA17")) or c0,
                    "ma45": _safe_float(cur.get("MA45")) or c0,
                    "ma117": _safe_float(cur.get("MA117")),
                    "ma189": m189_c,
                    "bias17_pct": _safe_float(cur.get("bias17_pct")) or 0.0,
                    "ma17_ma45_gap_pct": _safe_float(cur.get("ma17_ma45_gap_pct")) or 0.0,
                    "day_ret_pct": (c0 / prev_c - 1.0) * 100.0 if prev_c > 0 else 0.0,
                    "close_strength": cs_d,
                    "vol_ratio_5_20": _safe_float(cur.get("vol_ratio_5_20")) or 1.0,
                    "day_vol_ratio": _safe_float(cur.get("day_vol_ratio")) or 1.0,
                    "ma17_rising": (_safe_float(cur.get("MA17")) or 0.0) >= (_safe_float(g.iloc[i - 1].get("MA17")) or 0.0),
                    "ma189_slope_20d": ((m189_c / m189_s - 1.0) * 100.0) if (m189_c and m189_s and m189_s > 0) else None,
                    "bb_width_pct_rank": _safe_float(cur.get("bb_width_pct_rank")),
                    "rs_20d_pct": _safe_float(cur.get("rs_20d_pct")),
                }
                ok_b, _, _ = evaluate_radar_b_vcp(tech_snap)
                if ok_b:
                    _record("early_radar_b_vcp")
                aux = _pit_aux_snapshot(dt_str, inst_m.get(sid), margin_m.get(sid), val_m.get(sid), rev_m.get(sid), tdcc_m.get(sid))
                rev_i = {"yoy_pct": aux["rev_yoy_pct"], "prev_yoy_pct": aux["prev_yoy_pct"], "mom_pct": aux["rev_mom_pct"]} if aux["rev_yoy_pct"] is not None else None
                inst_i = {"trust_5d_lots": aux["trust_5d_lots"], "inst_5d_lots": aux["inst_5d_lots"], "inst_pos_days_5d": aux["inst_pos_days_5d"]} if aux["inst_5d_lots"] is not None else None
                tdcc_i = {"pct_1000_diff": aux["tdcc_1000_diff"]} if aux["tdcc_1000_diff"] is not None else None
                ok_a, _, _ = evaluate_radar_a_accum(tech_snap, rev_info=rev_i, inst_info=inst_i, tdcc_info=tdcc_i)
                if ok_a:
                    _record("early_radar_a_accum")
                ok_c, _, _ = evaluate_radar_c_turnaround(tech_snap, inst_info=inst_i)
                if ok_c:
                    _record("early_radar_c_turnaround")

            if legacy_liq_ok:
                win_slice = g.iloc[max(0, i - 65) : i + 1]
                reb_old = classify_rebound_signal(
                    win_slice,
                    min_price=30.0,
                    enable_r2=True,
                    r2_max_close_gap_pct=12.0,
                    r2_min_l12_gap_pct=-99.0,
                    min_drop_atr_mult=0.0,
                    min_rr_ratio=0.0,
                    require_volume_contraction=False,
                    gap_guard_pct=0.0,
                )
                if reb_old is not None:
                    _record("legacy_rebound_v64")

    def _fmt(v: Any, suffix: str = "") -> str:
        return f"{v}{suffix}" if v is not None else "N/A"

    lines = [
        f"# 📊 全市場 9 策略無未來函數回測與消融報告 ({_today_iso()})",
        "",
        f"- **區間**：`{start_dt}` ~ `{end_dt}`｜**進場**：`Open_{{T+1}}`｜**雙邊摩擦成本**：`{friction_pct:.3f}%`｜**同股去重冷卻**：5 交易日",
        "",
        "## 一、全期間總覽（以 T+20 為主軸，並列 T+5 / T+10 / T+40 期望值）",
        "",
        "| 策略 | 訊號數 | T+5 均值 | T+10 均值 | T+20 勝率 | T+20 均值 | T+20 中位數 | T+20 PF | T+40 均值 | 平均 MFE20 | 平均 MAE20 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for sname in strategy_names:
        recs = records[sname]
        s5 = summarize_return_series([r.get("ret_5d_pct") for r in recs])
        s10 = summarize_return_series([r.get("ret_10d_pct") for r in recs])
        s20 = summarize_return_series([r.get("ret_20d_pct") for r in recs])
        s40 = summarize_return_series([r.get("ret_40d_pct") for r in recs])
        mfes = [r["mfe_20d_pct"] for r in recs if r.get("mfe_20d_pct") is not None]
        maes = [r["mae_20d_pct"] for r in recs if r.get("mae_20d_pct") is not None]
        mfe_avg = round(sum(mfes) / len(mfes), 2) if mfes else None
        mae_avg = round(sum(maes) / len(maes), 2) if maes else None
        lines.append(
            f"| `{sname}` | {len(recs)} | {_fmt(s5['mean_pct'], '%')} | {_fmt(s10['mean_pct'], '%')} | "
            f"{_fmt(s20['win_rate_pct'], '%')} | {_fmt(s20['mean_pct'], '%')} | {_fmt(s20['median_pct'], '%')} | "
            f"{_fmt(s20['profit_factor'])} | {_fmt(s40['mean_pct'], '%')} | {_fmt(mfe_avg, '%')} | {_fmt(mae_avg, '%')} |"
        )

    lines.extend(["", "## 二、依大盤氣候分層（T+20 勝率 / 均值 / 筆數）", ""])
    lines.append("| 策略 | 🟢綠燈 | 🟡黃燈 | 🔴紅燈 |")
    lines.append("| :--- | :--- | :--- | :--- |")
    for sname in strategy_names:
        recs = records[sname]
        cells = []
        for light in ("🟢綠燈", "🟡黃燈", "🔴紅燈"):
            sub = [r.get("ret_20d_pct") for r in recs if r.get("regime") == light]
            sm = summarize_return_series(sub)
            if sm["count"] == 0:
                cells.append("-")
            else:
                cells.append(f"{sm['win_rate_pct']}% / {sm['mean_pct']:+.2f}% (n={sm['count']})")
        lines.append(f"| `{sname}` | {cells[0]} | {cells[1]} | {cells[2]} |")

    md = "\n".join(lines) + "\n"
    out_p = output_path or (DEFAULT_RESEARCH_DIR / f"{_today_iso()}_strategy_comparison.md")
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(md, encoding="utf-8")
    return {"records": {k: len(v) for k, v in records.items()}, "report_path": str(out_p), "markdown": md}


# --------------------------------------------------------------------------- #
# 3. AI Calibration & Optional Private Trading Behavior Audit
# --------------------------------------------------------------------------- #
def audit_ai_and_behavior(
    db_path: Path | str = DEFAULT_MARKET_LAKE_PATH,
    *,
    private_db_path: Path | str | None = None,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """審計 Google Sheets 鏡像之 `Signal_Audit_Log` / `AI_Daily_Picks` 勝率與錯殺率。

    若提供 `private_db_path`，另附個人對帳單行為偏誤統計，檔名強制加 `PRIVATE_` 前綴且僅存本地。
    """
    store = MarketLakeStore(db_path)
    with closing(store._connect()) as conn:  # noqa: SLF001
        audit_df = pd.read_sql_query(
            "SELECT * FROM sheet_signal_history WHERE source_tab = 'Signal_Audit_Log'", conn
        )
        picks_df = pd.read_sql_query(
            "SELECT * FROM sheet_signal_history WHERE source_tab = 'AI_Daily_Picks'", conn
        )
        tab_counts = dict(
            conn.execute("SELECT source_tab, COUNT(*) FROM sheet_signal_history GROUP BY source_tab").fetchall()
        )

    is_private = private_db_path is not None and Path(private_db_path).is_file()
    lines = [
        f"# 🎯 AI 嚴選勝率校準與審計報告 ({_today_iso()})",
    ]
    if is_private:
        lines.append("> ⚠️ **PRIVATE 本地機密檔**：本報告包含個人對帳單彙整統計，嚴禁上傳至 GitHub 或分享至公開頻道！")
    lines.extend(
        [
            "",
            "## 一、已鏡像歷史紀錄水位",
            "",
            *[f"- `{k}`：**{v} 筆**" for k, v in sorted(tab_counts.items())],
            "",
        ]
    )

    if audit_df.empty:
        lines.append("⚠️ 尚未鏡像 `Signal_Audit_Log`，請先執行 `lake-sync-sheets`。")
    else:
        lines.extend(
            [
                "## 二、Signal_Audit_Log 分類績效（依 `strategy_id × pick_category`）",
                "",
                "| 策略 | 分級 | 總筆數 | 已結算 | 勝率 (TP1/TP2) | T+5 均值 | T+10 均值 | 平均 MFE10 | 平均 MAE10 | 錯殺數 |",
                "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for (strat, cat), grp in audit_df.groupby(["strategy_id", "pick_category"], dropna=False):
            settled = grp[grp["outcome_status_10d"].isin(["TP1_HIT_WIN", "TP2_HIT_WIN", "STOP_LOSS_HIT", "TIME_EXIT_HOLD"])]
            wins = settled[settled["outcome_status_10d"].isin(["TP1_HIT_WIN", "TP2_HIT_WIN"])]
            wr = f"{len(wins) / len(settled) * 100:.1f}%" if len(settled) > 0 else "N/A"
            r5 = pd.to_numeric(grp["net_return_5d_pct"], errors="coerce").dropna()
            r10 = pd.to_numeric(grp["net_return_10d_pct"], errors="coerce").dropna()
            mfe = pd.to_numeric(grp["mfe_10d_pct"], errors="coerce").dropna()
            mae = pd.to_numeric(grp["mae_10d_pct"], errors="coerce").dropna()
            fn_cnt = int(pd.to_numeric(grp["is_false_negative_miss"], errors="coerce").fillna(0).sum())
            lines.append(
                f"| `{strat or '-'}` | `{cat or '-'}` | {len(grp)} | {len(settled)} | {wr} | "
                f"{f'{r5.mean():+.2f}%' if not r5.empty else 'N/A'} | "
                f"{f'{r10.mean():+.2f}%' if not r10.empty else 'N/A'} | "
                f"{f'{mfe.mean():+.2f}%' if not mfe.empty else 'N/A'} | "
                f"{f'{mae.mean():+.2f}%' if not mae.empty else 'N/A'} | {fn_cnt} |"
            )

        # AI verdict grade breakdown
        lines.extend(
            [
                "",
                "## 三、紅藍軍評級 (`audit_grade`) 辨識度檢核",
                "",
                "| 評級 | 筆數 | 10日報酬均值 | 10日勝率 (>0%) | MFE10 >= 8% 佔比 | 洗盤 (`whipsaw`) |",
                "| :--- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for grade, grp in audit_df.groupby("audit_grade", dropna=False):
            r10 = pd.to_numeric(grp["net_return_10d_pct"], errors="coerce").dropna()
            mfe = pd.to_numeric(grp["mfe_10d_pct"], errors="coerce").dropna()
            whip = int(pd.to_numeric(grp["is_whipsawed"], errors="coerce").fillna(0).sum())
            wr10 = f"{(r10 > 0).mean() * 100:.1f}%" if not r10.empty else "N/A"
            big_mfe = f"{(mfe >= 8.0).mean() * 100:.1f}%" if not mfe.empty else "N/A"
            lines.append(
                f"| `{grade or 'N/A'}` | {len(grp)} | "
                f"{f'{r10.mean():+.2f}%' if not r10.empty else 'N/A'} | {wr10} | {big_mfe} | {whip} |"
            )

    if not picks_df.empty and not audit_df.empty:
        # Join AI score vs actual 10d return
        p_sub = picks_df[["signal_date", "stock_id", "score"]].dropna(subset=["score"]).drop_duplicates(subset=["signal_date", "stock_id"])
        merged = pd.merge(
            audit_df[["signal_date", "stock_id", "net_return_10d_pct", "mfe_10d_pct"]],
            p_sub,
            on=["signal_date", "stock_id"],
            how="inner",
        )
        merged["r10"] = pd.to_numeric(merged["net_return_10d_pct"], errors="coerce")
        merged = merged.dropna(subset=["r10", "score"])
        if not merged.empty:
            lines.extend(["", "## 四、AI 評分分層校準（`final_pick_score` vs 實際 T+10 報酬）", ""])
            lines.append("| 分數區間 | 樣本數 | T+10 勝率 (>0%) | T+10 均值 | T+10 中位數 |")
            lines.append("| :--- | ---: | ---: | ---: | ---: |")
            buckets = [
                ("`>= 85`", merged[merged["score"] >= 85]),
                ("`75 ~ 84.9`", merged[(merged["score"] >= 75) & (merged["score"] < 85)]),
                ("`< 75`", merged[merged["score"] < 75]),
            ]
            for label, sub in buckets:
                sm = summarize_return_series(sub["r10"].tolist())
                wr_txt = f"{sm['win_rate_pct']}%" if sm["win_rate_pct"] is not None else "N/A"
                mean_txt = f"{sm['mean_pct']:+.2f}%" if sm["mean_pct"] is not None else "N/A"
                med_txt = f"{sm['median_pct']:+.2f}%" if sm["median_pct"] is not None else "N/A"
                lines.append(f"| {label} | {sm['count']} | {wr_txt} | {mean_txt} | {med_txt} |")

    if is_private:
        with closing(sqlite3.connect(Path(private_db_path))) as pconn:  # type: ignore[arg-type]
            st_df = pd.read_sql_query("SELECT * FROM personal_statement", pconn)
            pnl_df = pd.read_sql_query("SELECT * FROM personal_realized_pnl WHERE record_type = 'REALIZED_PNL'", pconn)
            mem_df = pd.read_sql_query("SELECT * FROM personal_thesis_memory", pconn)
        lines.extend(["", "## 五、個人實盤行為偏誤檢核（PRIVATE）", ""])
        if not st_df.empty:
            buys = st_df[(st_df["action"] == "BUY") & (st_df["is_etf"] == 0)]
            odd_ratio = (buys["filled_qty"] < 1000).mean() * 100.0 if not buys.empty else 0.0
            med_amt = buys["gross_amount"].median() if not buys.empty else 0.0
            total_cost = float(st_df["fee"].sum() + st_df["tax"].sum())
            lines.append(f"- 個股買進筆數：**{len(buys)} 筆**｜零股 (<1,000股) 佔比：**{odd_ratio:.1f}%**｜單筆中位數：**{med_amt:,.0f} 元**")
            lines.append(f"- 累積交易成本（手續費＋證交稅）：**{total_cost:,.0f} 元**")
        if not pnl_df.empty:
            wins = pnl_df[pnl_df["realized_pnl"] > 0]
            losses = pnl_df[pnl_df["realized_pnl"] < 0]
            med_w = wins["realized_return_pct"].dropna().median() if not wins.empty else 0.0
            med_l = losses["realized_return_pct"].dropna().median() if not losses.empty else 0.0
            disp_ratio = abs(med_l / med_w) if med_w > 0 else 0.0
            lines.append(
                f"- 已實現損益：**{len(wins)} 勝 / {len(losses)} 敗**（勝率 **{len(wins)/max(1,len(pnl_df))*100:.1f}%**）｜"
                f"總淨損益：**{pnl_df['realized_pnl'].sum():+,.0f} 元**"
            )
            lines.append(
                f"- **處置效應比值**（`|虧損中位數% / 獲利中位數%|`）：**`{disp_ratio:.2f}x`** "
                f"（獲利中位數 `+{med_w:.2f}%` vs 虧損中位數 `{med_l:.2f}%`；理想目標 `<= 1.0x`）"
            )
        if not mem_df.empty:
            lines.append(f"- 系統嚴選建倉記憶卡：**{len(mem_df)} 檔**（可逐筆檢視是否提早止盈或破停損未執行）。")

    prefix = "PRIVATE_" if is_private else ""
    out_p = output_path or (DEFAULT_RESEARCH_DIR / f"{prefix}{_today_iso()}_ai_and_behavior_audit.md")
    out_p.parent.mkdir(parents=True, exist_ok=True)
    md = "\n".join(lines) + "\n"
    out_p.write_text(md, encoding="utf-8")
    return {
        "audit_rows": len(audit_df),
        "picks_rows": len(picks_df),
        "is_private": is_private,
        "report_path": str(out_p),
        "markdown": md,
    }
