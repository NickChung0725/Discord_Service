"""三軌「起漲前」早期潛伏雷達 (`quant/early_radar.py`).

SASD v6.5.0（PLAN 3）：
打破現行單向漏斗（只看落後均線金叉／已反彈股）的結構盲區，預設採 Shadow 觀察模式
（產出本地 `daily/{date}_early_radar_signals.csv`，不額外消耗 Vertex AI Token）：

- **Radar A (`FUND_CHIP_ACCUM`) — 基本面／籌碼先行潛伏（反向漏斗）**：
  月營收 YoY >= 15% 且動能維持／加速（嚴守 `available_date <= as_of` 防未來函數）
  ＋ 投信或三大法人近 5 日實質買超（可搭配 TDCC 週集保大戶連增）
  ＋ 股價尚未起飛（`-3.0% <= bias17 <= +5.0%` 且 `close >= MA45`）。
- **Radar B (`VCP_COIL`) — 波動壓縮／均線糾結起漲前夜**：
  布林帶寬處於近 60 日低分位 (`<= PR25`) ＋ 17/45MA 糾結 (`<= 3.0%`)
  ＋ 量能萎縮沉澱 (`vol_ma5 <= vol_ma20 * 0.78`) ＋ 相對大盤抗跌 (`rs_20d >= 0%`)。
- **Radar C (`STAGE1_TURNAROUND`) — Stage 1 → Stage 2 底部翻揚初升段**：
  放寬 `45 > 117 > 189` 鐵律，捕捉年線 `189MA` 走平翻揚、股價剛帶量站穩 `17/45MA`、
  低乖離 (`<= +7%`)、強收盤 (`>= 0.55`) 且跑贏大盤 (`rs_20d >= +2%`) 的初升段。
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from datetime import date
from typing import Any

import pandas as pd

EARLY_RADAR_CSV_COLUMNS: list[str] = [
    "date",
    "market",
    "industry_category",
    "stock_id",
    "stock_name",
    "close",
    "radar_count",
    "resonance_tag",
    "radars_hit",
    "composite_score",
    "accum_score",
    "coil_score",
    "turnaround_score",
    "bias17_pct",
    "ma17_ma45_gap_pct",
    "bb_width_pct_rank",
    "vol_ratio_5_20",
    "day_vol_ratio",
    "rs_20d_pct",
    "close_strength",
    "rev_yoy_pct",
    "rev_mom_pct",
    "trust_5d_lots",
    "inst_5d_lots",
    "tdcc_1000_diff_pct",
    "vol_lots",
    "med_vol_20d_lots",
    "med_turnover_20d_yi",
    "summary_note",
]


def _f(val: object) -> float | None:
    try:
        if val is None or val == "":
            return None
        out = float(val)
        return out if out == out else None
    except (TypeError, ValueError):
        return None


def _bb_width_percentile_rank(close_s: pd.Series, *, bb_window: int = 20, rank_window: int = 60) -> float | None:
    """計算最新布林帶寬 `(Upper - Lower) / Mid` 在近 `rank_window` 日之百分位 (0~100)。"""
    clean = pd.to_numeric(close_s, errors="coerce").dropna()
    if len(clean) < bb_window + 10:
        return None
    mid = clean.rolling(window=bb_window, min_periods=bb_window).mean()
    std = clean.rolling(window=bb_window, min_periods=bb_window).std(ddof=0)
    width = (4.0 * std / mid.replace(0.0, float("nan"))).dropna().tail(rank_window)
    if len(width) < 10:
        return None
    cur = float(width.iloc[-1])
    below_or_eq = int((width <= cur).sum())
    return round(below_or_eq / len(width) * 100.0, 1)


def _extract_common_tech(
    group: pd.DataFrame,
    benchmark_close: pd.Series | None = None,
) -> dict[str, Any] | None:
    if group is None or len(group) < 25:
        return None
    df = group.sort_values("date").reset_index(drop=True)
    last = df.iloc[-1]
    close = _f(last.get("close"))
    ma17 = _f(last.get("MA17"))
    ma45 = _f(last.get("MA45"))
    ma117 = _f(last.get("MA117"))
    ma189 = _f(last.get("MA189"))
    close_s = pd.to_numeric(df["close"], errors="coerce")
    if ma17 is None and len(df) >= 17:
        ma17 = _f(close_s.tail(17).mean())
    if ma45 is None and len(df) >= 45:
        ma45 = _f(close_s.tail(45).mean())
    if close is None or ma17 is None or ma45 is None or min(close, ma17, ma45) <= 0:
        return None

    prev_close = _f(df.iloc[-2].get("close")) if len(df) >= 2 else close
    day_ret = ((close / prev_close) - 1.0) * 100.0 if (prev_close and prev_close > 0) else 0.0

    hi = _f(last.get("max") if "max" in last else last.get("high"))
    lo = _f(last.get("min") if "min" in last else last.get("low"))
    if hi is not None and lo is not None and hi > lo:
        close_strength = (close - lo) / (hi - lo)
    else:
        close_strength = 1.0

    if "vol_lots" in df.columns:
        v_s = pd.to_numeric(df["vol_lots"], errors="coerce").dropna()
    elif "Trading_Volume" in df.columns:
        v_s = pd.to_numeric(df["Trading_Volume"], errors="coerce").dropna() / 1000.0
    else:
        v_s = pd.Series(dtype=float)

    vol_lots = float(v_s.iloc[-1]) if not v_s.empty else 0.0
    vol_ma5 = float(v_s.tail(5).mean()) if not v_s.empty else 0.0
    vol_ma20 = float(v_s.tail(20).mean()) if not v_s.empty else 0.0
    med_vol_20 = float(v_s.tail(20).median()) if not v_s.empty else 0.0
    vol_ratio_5_20 = (vol_ma5 / vol_ma20) if vol_ma20 > 0 else 1.0
    day_vol_ratio = (vol_lots / vol_ma20) if vol_ma20 > 0 else 1.0

    med_amt_yi: float | None = None
    if "Trading_money" in df.columns:
        m_s = pd.to_numeric(df["Trading_money"], errors="coerce").dropna().tail(20)
        if not m_s.empty:
            med_amt_yi = round(float(m_s.median()) / 1e8, 2)

    prev_ma17 = _f(df.iloc[-2].get("MA17")) if len(df) >= 2 else None
    if prev_ma17 is None and len(df) >= 18:
        prev_ma17 = _f(close_s.iloc[-18:-1].mean())
    ma17_rising = prev_ma17 is not None and ma17 >= prev_ma17

    ma189_slope_20d: float | None = None
    if ma189 is not None and "MA189" in df.columns:
        m189_s = pd.to_numeric(df["MA189"], errors="coerce").dropna()
        if len(m189_s) >= 21:
            base_189 = float(m189_s.iloc[-21])
            if base_189 > 0:
                ma189_slope_20d = (float(m189_s.iloc[-1]) / base_189 - 1.0) * 100.0
        elif len(m189_s) >= 2:
            base_189 = float(m189_s.iloc[0])
            if base_189 > 0:
                ma189_slope_20d = (float(m189_s.iloc[-1]) / base_189 - 1.0) * 100.0

    rs_20d: float | None = None
    if benchmark_close is not None and len(close_s.dropna()) >= 21 and len(benchmark_close.dropna()) >= 21:
        s_clean = close_s.dropna()
        b_clean = pd.to_numeric(benchmark_close, errors="coerce").dropna()
        sb, bb = float(s_clean.iloc[-21]), float(b_clean.iloc[-21])
        if sb > 0 and bb > 0:
            rs_20d = round(((float(s_clean.iloc[-1]) / sb) - (float(b_clean.iloc[-1]) / bb)) * 100.0, 2)

    bb_rank = _bb_width_percentile_rank(close_s)
    dt_raw = last.get("date")
    dt_str = dt_raw.strftime("%Y-%m-%d") if hasattr(dt_raw, "strftime") else str(dt_raw)[:10]

    return {
        "date": dt_str,
        "close": round(close, 2),
        "ma17": ma17,
        "ma45": ma45,
        "ma117": ma117,
        "ma189": ma189,
        "bias17_pct": round((close - ma17) / ma17 * 100.0, 2),
        "ma17_ma45_gap_pct": round((ma17 - ma45) / ma45 * 100.0, 2),
        "day_ret_pct": round(day_ret, 2),
        "close_strength": round(close_strength, 2),
        "vol_lots": round(vol_lots),
        "med_vol_20d_lots": round(med_vol_20),
        "med_turnover_20d_yi": med_amt_yi if med_amt_yi is not None else "",
        "vol_ratio_5_20": round(vol_ratio_5_20, 2),
        "day_vol_ratio": round(day_vol_ratio, 2),
        "ma17_rising": ma17_rising,
        "ma189_slope_20d": round(ma189_slope_20d, 2) if ma189_slope_20d is not None else None,
        "bb_width_pct_rank": bb_rank,
        "rs_20d_pct": rs_20d,
    }


def evaluate_radar_a_accum(
    tech: Mapping[str, Any],
    *,
    rev_info: Mapping[str, Any] | None,
    inst_info: Mapping[str, Any] | None,
    tdcc_info: Mapping[str, Any] | None = None,
) -> tuple[bool, float, str]:
    """Radar A (`FUND_CHIP_ACCUM`)：營收成長加速 + 法人吸籌 + 股價尚未噴出。"""
    if not rev_info or not inst_info:
        return False, 0.0, ""
    yoy = _f(rev_info.get("yoy_pct"))
    prev_yoy = _f(rev_info.get("prev_yoy_pct"))
    mom = _f(rev_info.get("mom_pct"))
    if yoy is None or yoy < 15.0:
        return False, 0.0, ""
    momentum_ok = (prev_yoy is not None and yoy >= prev_yoy) or (mom is not None and mom > 0.0)
    if not momentum_ok:
        return False, 0.0, ""

    bias17 = float(tech["bias17_pct"])
    if not (-3.0 <= bias17 <= 5.0):
        return False, 0.0, ""
    if float(tech["close"]) < float(tech["ma45"]) * 0.99:
        return False, 0.0, ""
    if float(tech["day_ret_pct"]) <= -3.5:
        return False, 0.0, ""

    trust_5d = _f(inst_info.get("trust_5d_lots")) or 0.0
    inst_5d = _f(inst_info.get("inst_5d_lots")) or 0.0
    inst_pos_days = int(inst_info.get("inst_pos_days_5d") or 0)
    chip_ok = (trust_5d >= 100.0 and inst_5d >= 0.0) or (
        inst_5d >= 500.0 and inst_pos_days >= 3 and trust_5d >= -500.0
    )
    if not chip_ok:
        return False, 0.0, ""

    score = 0.0
    score += min(35.0, 15.0 + max(0.0, (yoy - 15.0) * 0.5))
    if prev_yoy is not None and yoy > prev_yoy:
        score += 10.0
    if trust_5d >= 500:
        score += 25.0
    elif trust_5d >= 100:
        score += 16.0
    if inst_5d >= 1000:
        score += 15.0
    elif inst_5d > 0:
        score += 8.0
    tdcc_diff = _f((tdcc_info or {}).get("pct_1000_diff"))
    if tdcc_diff is not None and tdcc_diff > 0:
        score += min(10.0, tdcc_diff * 5.0)
    # 愈貼近 17MA（尚未起飛）分數愈高
    score += max(0.0, 5.0 - abs(bias17))
    note = f"營收YoY {yoy:+.1f}%｜投信5D {trust_5d:+.0f}張｜法人5D {inst_5d:+.0f}張｜乖離 {bias17:+.1f}%"
    return True, round(min(100.0, score), 1), note


def evaluate_radar_b_vcp(tech: Mapping[str, Any]) -> tuple[bool, float, str]:
    """Radar B (`VCP_COIL`)：布林帶寬壓縮 (<=PR25) + 17/45MA 糾結 + 量縮沉澱 + 相對抗跌。"""
    bb_rank = _f(tech.get("bb_width_pct_rank"))
    if bb_rank is None or bb_rank > 25.0:
        return False, 0.0, ""
    gap = abs(float(tech["ma17_ma45_gap_pct"]))
    if gap > 3.0:
        return False, 0.0, ""
    vr = float(tech["vol_ratio_5_20"])
    if vr > 0.78:
        return False, 0.0, ""
    if float(tech["close"]) < float(tech["ma45"]) * 0.99:
        return False, 0.0, ""
    bias17 = float(tech["bias17_pct"])
    if not (-3.0 <= bias17 <= 4.5):
        return False, 0.0, ""
    # 排除爆量長黑破壞壓縮結構
    if float(tech["day_ret_pct"]) <= -3.0 or (float(tech["day_vol_ratio"]) > 1.8 and float(tech["day_ret_pct"]) < 0):
        return False, 0.0, ""
    rs_20 = _f(tech.get("rs_20d_pct"))
    if rs_20 is not None and rs_20 < 0.0:
        return False, 0.0, ""

    score = 0.0
    score += (25.0 - bb_rank) * 1.4  # max 35
    score += (3.0 - gap) * 8.0       # max 24
    score += max(0.0, (0.85 - vr) * 60.0)  # max ~25
    if rs_20 is not None:
        score += min(16.0, max(0.0, rs_20 * 1.2))
    else:
        score += 8.0
    note = f"BB帶寬 PR{bb_rank:.0f}｜17/45差距 {gap:.2f}%｜均量比 {vr:.2f}x"
    return True, round(min(100.0, score), 1), note


def evaluate_radar_c_turnaround(
    tech: Mapping[str, Any],
    *,
    inst_info: Mapping[str, Any] | None = None,
) -> tuple[bool, float, str]:
    """Radar C (`STAGE1_TURNAROUND`)：Stage 1 → 2 底部翻揚初升段（放寬 45 > 117 > 189）。"""
    ma45 = _f(tech.get("ma45"))
    ma117 = _f(tech.get("ma117"))
    ma189 = _f(tech.get("ma189"))
    if ma45 is None or ma117 is None or ma189 is None:
        return False, 0.0, ""
    # 鎖定尚未完全多頭排列之初升段（45MA <= 117MA 或 117MA <= 189MA）
    if ma45 > ma117 and ma117 > ma189:
        return False, 0.0, ""
    slope_189 = _f(tech.get("ma189_slope_20d"))
    if slope_189 is not None and slope_189 < -0.5:
        return False, 0.0, ""

    close = float(tech["close"])
    ma17 = float(tech["ma17"])
    if close < max(ma17, ma45):
        return False, 0.0, ""
    if not bool(tech.get("ma17_rising")):
        return False, 0.0, ""
    bias17 = float(tech["bias17_pct"])
    if bias17 > 7.0:
        return False, 0.0, ""
    dvr = float(tech["day_vol_ratio"])
    if not (1.2 <= dvr <= 3.5):
        return False, 0.0, ""
    cs = float(tech["close_strength"])
    if cs < 0.55 or float(tech["day_ret_pct"]) <= 0.0:
        return False, 0.0, ""
    rs_20 = _f(tech.get("rs_20d_pct"))
    if rs_20 is not None and rs_20 < 2.0:
        return False, 0.0, ""
    if inst_info is not None:
        inst_5d = _f(inst_info.get("inst_5d_lots"))
        if inst_5d is not None and inst_5d < 0.0:
            return False, 0.0, ""

    score = 40.0
    score += min(20.0, max(0.0, (dvr - 1.0) * 10.0))
    score += min(15.0, cs * 15.0)
    if rs_20 is not None:
        score += min(15.0, max(0.0, rs_20 * 1.2))
    if slope_189 is not None and slope_189 >= 0:
        score += 10.0
    note = f"底部站上17/45MA｜量比 {dvr:.2f}x｜強度 {cs:.2f}｜189斜率 {slope_189 if slope_189 is not None else 0:+.2f}%"
    return True, round(min(100.0, score), 1), note


def load_pit_maps_from_lake(
    lake_store: Any,
    as_of_iso: str,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]], set[str]]:
    """自 `MarketLakeStore` 批次讀取 Point-in-Time (`<= as_of_iso`) 法人、月營收、週集保與處置名單。"""
    rev_map: dict[str, dict[str, Any]] = {}
    inst_map: dict[str, dict[str, Any]] = {}
    tdcc_map: dict[str, dict[str, Any]] = {}
    disp_ids: set[str] = set()

    if lake_store is None:
        return rev_map, inst_map, tdcc_map, disp_ids

    with closing(lake_store._connect()) as conn:  # noqa: SLF001
        # 1. 月營收（嚴格遵守 available_date <= as_of_iso）
        rows_r = conn.execute(
            """
            SELECT stock_id, rev_ym, mom_pct, yoy_pct
            FROM monthly_revenue
            WHERE available_date <= ?
            ORDER BY stock_id ASC, rev_ym DESC
            """,
            (as_of_iso,),
        ).fetchall()
        for r in rows_r:
            sid = str(r[0])
            if sid not in rev_map:
                rev_map[sid] = {"rev_ym": r[1], "mom_pct": r[2], "yoy_pct": r[3], "prev_yoy_pct": None}
            elif rev_map[sid]["prev_yoy_pct"] is None:
                rev_map[sid]["prev_yoy_pct"] = r[3]

        # 2. 近 5 個交易日三大法人
        recent_dt_rows = conn.execute(
            "SELECT DISTINCT date FROM daily_institutional WHERE date <= ? ORDER BY date DESC LIMIT 5",
            (as_of_iso,),
        ).fetchall()
        if recent_dt_rows:
            min_inst_dt = str(recent_dt_rows[-1][0])
            rows_i = conn.execute(
                """
                SELECT stock_id,
                       SUM(trust_net_shares) / 1000.0 AS trust_5d,
                       SUM(total_net_shares) / 1000.0 AS inst_5d,
                       SUM(CASE WHEN total_net_shares > 0 THEN 1 ELSE 0 END) AS pos_days
                FROM daily_institutional
                WHERE date >= ? AND date <= ?
                GROUP BY stock_id
                """,
                (min_inst_dt, as_of_iso),
            ).fetchall()
            for r in rows_i:
                inst_map[str(r[0])] = {
                    "trust_5d_lots": round(float(r[1] or 0.0), 1),
                    "inst_5d_lots": round(float(r[2] or 0.0), 1),
                    "inst_pos_days_5d": int(r[3] or 0),
                }

        # 3. 週集保大戶近 2 週增減
        rows_t = conn.execute(
            """
            SELECT stock_id, week_date, pct_1000_plus, pct_400_plus
            FROM weekly_tdcc
            WHERE week_date <= ?
            ORDER BY stock_id ASC, week_date DESC
            """,
            (as_of_iso,),
        ).fetchall()
        for r in rows_t:
            sid = str(r[0])
            if sid not in tdcc_map:
                tdcc_map[sid] = {"pct_1000_plus": float(r[2] or 0.0), "pct_1000_diff": None}
            elif tdcc_map[sid]["pct_1000_diff"] is None:
                tdcc_map[sid]["pct_1000_diff"] = round(tdcc_map[sid]["pct_1000_plus"] - float(r[2] or 0.0), 2)

    disp_ids = lake_store.get_active_disposition_ids(as_of_iso)
    return rev_map, inst_map, tdcc_map, disp_ids


def scan_early_radars(
    prices_df: pd.DataFrame,
    *,
    as_of: date | str | None = None,
    config: Mapping[str, object] | None = None,
    lake_store: Any | None = None,
    benchmark_close: pd.Series | None = None,
    rev_map: Mapping[str, Mapping[str, Any]] | None = None,
    inst_map: Mapping[str, Mapping[str, Any]] | None = None,
    tdcc_map: Mapping[str, Mapping[str, Any]] | None = None,
    disposition_ids: set[str] | None = None,
) -> pd.DataFrame:
    """執行三軌「起漲前」早期潛伏雷達掃描，回傳排序後之 DataFrame。"""
    if prices_df is None or prices_df.empty:
        return pd.DataFrame(columns=EARLY_RADAR_CSV_COLUMNS)

    from finmind_stock_scanner import (
        ALIGNMENT_MIN_PRICE_TWD,
        CORPORATE_ACTION_GAP_GUARD_PCT,
        MIN_MEDIAN_TURNOVER_20D_TWD,
        _extract_benchmark_series,
        add_moving_averages,
        detect_uncompensated_corporate_action_gap,
        passes_liquidity_median_guard,
    )

    cfg = config or {}
    min_price = float(cfg.get("min_stock_price_twd", ALIGNMENT_MIN_PRICE_TWD))
    tiers_cfg = (
        cfg.get("liquidity_tiers")
        if (str(cfg.get("volume_filter_mode", "")) == "tiered_and" and isinstance(cfg.get("liquidity_tiers"), list))
        else None
    )
    min_med_turn = float(cfg.get("min_median_turnover_20d_twd", MIN_MEDIAN_TURNOVER_20D_TWD))
    gap_guard = float(cfg.get("corporate_action_gap_guard_pct", CORPORATE_ACTION_GAP_GUARD_PCT))
    benchmark_id = str(cfg.get("market_benchmark_id") or "TAIEX")
    skip_ids = {"TAIEX", "TPEx", "OTC", benchmark_id}

    frame = prices_df.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame = frame.dropna(subset=["date"]).sort_values(["stock_id", "date"])
    if as_of is not None:
        as_of_iso = as_of.isoformat() if isinstance(as_of, date) else str(as_of)[:10]
        frame = frame[frame["date"] <= pd.Timestamp(as_of_iso)]
    else:
        as_of_iso = frame["date"].max().strftime("%Y-%m-%d")

    if frame.empty:
        return pd.DataFrame(columns=EARLY_RADAR_CSV_COLUMNS)

    bench = benchmark_close if benchmark_close is not None else _extract_benchmark_series(frame, benchmark_id)

    if lake_store is not None and (rev_map is None or inst_map is None or tdcc_map is None or disposition_ids is None):
        lk_rev, lk_inst, lk_tdcc, lk_disp = load_pit_maps_from_lake(lake_store, as_of_iso)
        rev_map = lk_rev if rev_map is None else rev_map
        inst_map = lk_inst if inst_map is None else inst_map
        tdcc_map = lk_tdcc if tdcc_map is None else tdcc_map
        disposition_ids = lk_disp if disposition_ids is None else disposition_ids

    r_map = rev_map or {}
    i_map = inst_map or {}
    t_map = tdcc_map or {}
    disp = disposition_ids or set()

    hits: list[dict[str, Any]] = []
    for sid_raw, grp in frame.groupby("stock_id", sort=False):
        sid = str(sid_raw).strip()
        if sid in skip_ids or sid in disp:
            continue
        first = grp.iloc[0]
        if str(first.get("industry_category") or "").strip() == "大盤":
            continue
        if not passes_liquidity_median_guard(
            grp,
            min_med_turn,
            min_price=min_price,
            liquidity_tiers=tiers_cfg,
            allow_volume_contraction=True,  # VCP / 潛伏期本就量縮
        ):
            continue
        if gap_guard > 0:
            has_jump, _ = detect_uncompensated_corporate_action_gap(grp, lookback=60, max_gap_pct=gap_guard)
            if has_jump:
                continue

        working = grp
        if not {"MA17", "MA45"}.issubset(working.columns):
            working = add_moving_averages(working)

        tech = _extract_common_tech(working, bench)
        if tech is None or float(tech["close"]) < min_price:
            continue

        rev_i = r_map.get(sid)
        inst_i = i_map.get(sid)
        tdcc_i = t_map.get(sid)

        ok_a, sc_a, note_a = evaluate_radar_a_accum(tech, rev_info=rev_i, inst_info=inst_i, tdcc_info=tdcc_i)
        ok_b, sc_b, note_b = evaluate_radar_b_vcp(tech)
        ok_c, sc_c, note_c = evaluate_radar_c_turnaround(tech, inst_info=inst_i)

        radars: list[str] = []
        notes: list[str] = []
        scores: list[float] = []
        if ok_a:
            radars.append("FUND_CHIP_ACCUM")
            notes.append(f"[A] {note_a}")
            scores.append(sc_a)
        if ok_b:
            radars.append("VCP_COIL")
            notes.append(f"[B] {note_b}")
            scores.append(sc_b)
        if ok_c:
            radars.append("STAGE1_TURNAROUND")
            notes.append(f"[C] {note_c}")
            scores.append(sc_c)
        if not radars:
            continue

        rc = len(radars)
        # 多軌共振加權（每多 1 軌 +15 分）
        comp = round(min(100.0, (sum(scores) / rc) + (rc - 1) * 15.0), 1)
        hits.append(
            {
                "date": tech["date"],
                "market": str(first.get("market") or ""),
                "industry_category": str(first.get("industry_category") or ""),
                "stock_id": sid,
                "stock_name": str(first.get("stock_name") or ""),
                "close": tech["close"],
                "radar_count": rc,
                "resonance_tag": "⭐ 多軌共振" if rc >= 2 else "單軌潛伏",
                "radars_hit": ",".join(radars),
                "composite_score": comp,
                "accum_score": sc_a if ok_a else "",
                "coil_score": sc_b if ok_b else "",
                "turnaround_score": sc_c if ok_c else "",
                "bias17_pct": tech["bias17_pct"],
                "ma17_ma45_gap_pct": tech["ma17_ma45_gap_pct"],
                "bb_width_pct_rank": tech["bb_width_pct_rank"] if tech["bb_width_pct_rank"] is not None else "",
                "vol_ratio_5_20": tech["vol_ratio_5_20"],
                "day_vol_ratio": tech["day_vol_ratio"],
                "rs_20d_pct": tech["rs_20d_pct"] if tech["rs_20d_pct"] is not None else "",
                "close_strength": tech["close_strength"],
                "rev_yoy_pct": rev_i["yoy_pct"] if (rev_i and rev_i.get("yoy_pct") is not None) else "",
                "rev_mom_pct": rev_i["mom_pct"] if (rev_i and rev_i.get("mom_pct") is not None) else "",
                "trust_5d_lots": inst_i["trust_5d_lots"] if (inst_i and inst_i.get("trust_5d_lots") is not None) else "",
                "inst_5d_lots": inst_i["inst_5d_lots"] if (inst_i and inst_i.get("inst_5d_lots") is not None) else "",
                "tdcc_1000_diff_pct": tdcc_i["pct_1000_diff"] if (tdcc_i and tdcc_i.get("pct_1000_diff") is not None) else "",
                "vol_lots": tech["vol_lots"],
                "med_vol_20d_lots": tech["med_vol_20d_lots"],
                "med_turnover_20d_yi": tech["med_turnover_20d_yi"],
                "summary_note": " ｜ ".join(notes),
            }
        )

    out = pd.DataFrame(hits, columns=EARLY_RADAR_CSV_COLUMNS)
    if not out.empty:
        out["_rs"] = pd.to_numeric(out["rs_20d_pct"], errors="coerce").fillna(-999.0)
        out = (
            out.sort_values(
                ["radar_count", "composite_score", "_rs", "stock_id"],
                ascending=[False, False, False, True],
                kind="stable",
            )
            .drop(columns=["_rs"])
            .reset_index(drop=True)
        )
    return out
