"""非對稱／高凸性策略無未來函數離線回測與消融實驗室 (`quant/asymmetry_backtest.py`).

核心保證：
1. 100% 複用 `backtest_lab.py` 之摩擦成本（`0.585%`）、含下市股讀取（`include_delisted=True`）與 Point-in-Time 營收／籌碼口徑。
2. 100% 複用 `asymmetry_engine.py` 之狀態機（`step_portfolio_one_day`）與實盤一致的均線大盤紅綠燈純函式（絕不讀 `market_regime.json`）。
3. 高速陣列與二分搜尋 Point-in-Time 查詢，2 年近百萬筆全市場日線可於數十秒內完成回測。
4. 同時輸出三組檢核視角：
   - (A) 全訊號無上限 R 倍數分佈（`vcp_coil` / `fund_chip_accum` / `stage1_turnaround` / `early_radar_resonance` / `alignment_v65` / `combined_top5`）
   - (B) 消融與氣候分層（`兩階右側加碼` vs `單筆 100% 不加碼`；🟢綠燈／🟡黃燈／🔴紅燈分層）
   - (C) 模擬資金池（總曝險 100%、單股 25%、同時上限 8 檔、同產業 3 檔、10 日冷卻）淨值與最大回撤。
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import datetime
import math
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

try:
    from asymmetry_engine import (
        ACTIVE_STATES,
        AsymmetryCandidate,
        AsymmetryConfig,
        AsymmetryPosition,
        DailyBar,
        REGIME_GREEN,
        REGIME_RED,
        REGIME_YELLOW,
        SOURCE_ACCUM,
        SOURCE_ALIGNMENT,
        SOURCE_TURNAROUND,
        SOURCE_VCP,
        STATE_CLOSED,
        build_candidate_plan,
        candidate_rank_key,
        classify_index_series_regimes,
        position_from_candidate,
        step_portfolio_one_day,
    )
    from backtest_lab import DEFAULT_FRICTION_PCT, DEFAULT_RESEARCH_DIR
    from early_radar import (
        evaluate_radar_a_accum,
        evaluate_radar_b_vcp,
        evaluate_radar_c_turnaround,
    )
    from market_lake import DEFAULT_MARKET_LAKE_PATH, MarketLakeStore
except ImportError:  # pragma: no cover
    from quant.asymmetry_engine import (
        ACTIVE_STATES,
        AsymmetryCandidate,
        AsymmetryConfig,
        AsymmetryPosition,
        DailyBar,
        REGIME_GREEN,
        REGIME_RED,
        REGIME_YELLOW,
        SOURCE_ACCUM,
        SOURCE_ALIGNMENT,
        SOURCE_TURNAROUND,
        SOURCE_VCP,
        STATE_CLOSED,
        build_candidate_plan,
        candidate_rank_key,
        classify_index_series_regimes,
        position_from_candidate,
        step_portfolio_one_day,
    )
    from quant.backtest_lab import DEFAULT_FRICTION_PCT, DEFAULT_RESEARCH_DIR
    from quant.early_radar import (
        evaluate_radar_a_accum,
        evaluate_radar_b_vcp,
        evaluate_radar_c_turnaround,
    )
    from quant.market_lake import DEFAULT_MARKET_LAKE_PATH, MarketLakeStore

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
DEFAULT_BACKTEST_EQUITY_TWD = 1_000_000.0
MAX_SIM_FORWARD_BARS = 180


def _today_iso() -> str:
    return datetime.now(TAIPEI_TZ).date().isoformat()


def _safe_float(val: Any) -> float | None:
    try:
        if val is None or val == "":
            return None
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _load_fast_pit_aux_maps(
    store: MarketLakeStore,
    start_date: str,
    end_date: str,
) -> tuple[
    dict[str, tuple[list[str], list[float], list[float]]],
    dict[str, tuple[list[str], list[float | None], list[float | None]]],
    dict[str, tuple[list[str], list[float]]],
]:
    """一次載入並預先轉為平鋪有序陣列，供 `bisect_right` O(log N) Point-in-Time 查詢。"""
    inst_map: dict[str, tuple[list[str], list[float], list[float]]] = {}
    rev_map: dict[str, tuple[list[str], list[float | None], list[float | None]]] = {}
    tdcc_map: dict[str, tuple[list[str], list[float]]] = {}

    with closing(store._connect()) as conn:  # noqa: SLF001
        for sid, dt_s, trust, tot in conn.execute(
            """
            SELECT stock_id, date, trust_net_shares, total_net_shares
            FROM daily_institutional
            WHERE date >= ? AND date <= ?
            ORDER BY stock_id ASC, date ASC
            """,
            (start_date, end_date),
        ):
            k = str(sid).strip()
            entry = inst_map.get(k)
            if entry is None:
                inst_map[k] = ([str(dt_s)], [float(trust or 0.0)], [float(tot or 0.0)])
            else:
                entry[0].append(str(dt_s))
                entry[1].append(float(trust or 0.0))
                entry[2].append(float(tot or 0.0))

        for sid, avail_dt, mom, yoy in conn.execute(
            """
            SELECT stock_id, available_date, mom_pct, yoy_pct
            FROM monthly_revenue
            WHERE available_date <= ?
            ORDER BY stock_id ASC, available_date ASC, rev_ym ASC
            """,
            (end_date,),
        ):
            k = str(sid).strip()
            m_val = _safe_float(mom)
            y_val = _safe_float(yoy)
            entry_r = rev_map.get(k)
            if entry_r is None:
                rev_map[k] = ([str(avail_dt)], [m_val], [y_val])
            else:
                entry_r[0].append(str(avail_dt))
                entry_r[1].append(m_val)
                entry_r[2].append(y_val)

        for sid, wdt, pct1000 in conn.execute(
            """
            SELECT stock_id, week_date, pct_1000_plus
            FROM weekly_tdcc
            WHERE week_date <= ?
            ORDER BY stock_id ASC, week_date ASC
            """,
            (end_date,),
        ):
            k = str(sid).strip()
            entry_t = tdcc_map.get(k)
            if entry_t is None:
                tdcc_map[k] = ([str(wdt)], [float(pct1000 or 0.0)])
            else:
                entry_t[0].append(str(wdt))
                entry_t[1].append(float(pct1000 or 0.0))

    return inst_map, rev_map, tdcc_map


def _pit_inst_5d(
    inst_entry: tuple[list[str], list[float], list[float]] | None,
    dt_str: str,
) -> dict[str, Any] | None:
    if inst_entry is None:
        return None
    dts, trusts, tots = inst_entry
    pos = bisect_right(dts, dt_str)
    if pos <= 0:
        return None
    lo = max(0, pos - 5)
    t5 = sum(trusts[lo:pos]) / 1000.0
    i5 = sum(tots[lo:pos]) / 1000.0
    pos_days = sum(1 for x in tots[lo:pos] if x > 0)
    return {
        "trust_5d_lots": round(t5, 1),
        "inst_5d_lots": round(i5, 1),
        "inst_pos_days_5d": pos_days,
    }


def _pit_rev(
    rev_entry: tuple[list[str], list[float | None], list[float | None]] | None,
    dt_str: str,
) -> dict[str, Any] | None:
    if rev_entry is None:
        return None
    dts, moms, yoys = rev_entry
    pos = bisect_right(dts, dt_str)
    if pos <= 0:
        return None
    cur_yoy = yoys[pos - 1]
    if cur_yoy is None:
        return None
    prev_yoy = yoys[pos - 2] if pos >= 2 else None
    return {"yoy_pct": cur_yoy, "prev_yoy_pct": prev_yoy, "mom_pct": moms[pos - 1]}


def _pit_tdcc(
    tdcc_entry: tuple[list[str], list[float]] | None,
    dt_str: str,
) -> dict[str, Any] | None:
    if tdcc_entry is None:
        return None
    dts, vals = tdcc_entry
    pos = bisect_right(dts, dt_str)
    if pos < 2:
        return None
    return {"pct_1000_diff": round(vals[pos - 1] - vals[pos - 2], 2)}


def _load_disposition_windows(
    store: MarketLakeStore,
    start_date: str,
    end_date: str,
) -> tuple[dict[str, set[str]], tuple[str | None, str | None]]:
    """載入資料湖 `daily_alerts` 處置股歷史覆蓋區間與每日處置名單（lookback 14 日）。"""
    with closing(store._connect()) as conn:  # noqa: SLF001
        rng = conn.execute(
            "SELECT MIN(date), MAX(date) FROM daily_alerts WHERE alert_type = 'DISPOSITION'"
        ).fetchone()
        rows = conn.execute(
            """
            SELECT stock_id, date FROM daily_alerts
            WHERE alert_type = 'DISPOSITION' AND date <= ?
            ORDER BY date ASC
            """,
            (end_date,),
        ).fetchall()

    cov = (str(rng[0]) if rng and rng[0] else None, str(rng[1]) if rng and rng[1] else None)
    if not rows:
        return {}, cov

    disp_map: dict[str, set[str]] = {}
    start_ts = pd.to_datetime(start_date)
    end_ts = pd.to_datetime(end_date)
    for sid_raw, dt_s in rows:
        ts = pd.to_datetime(dt_s, errors="coerce")
        if pd.isna(ts):
            continue
        sid = str(sid_raw).strip()
        lo = max(start_ts, ts)
        hi = min(end_ts, ts + pd.Timedelta(days=14))
        if lo <= hi:
            for d in pd.date_range(lo, hi, freq="D"):
                disp_map.setdefault(d.strftime("%Y-%m-%d"), set()).add(sid)
    return disp_map, cov


def _bb_rank_at(bb_w: np.ndarray, i: int) -> float | None:
    cur = bb_w[i]
    if not math.isfinite(cur):
        return None
    lo = max(0, i - 59)
    seg = bb_w[lo : i + 1]
    valid = seg[np.isfinite(seg)]
    if len(valid) < 15:
        return None
    return round(float((valid <= cur).sum()) / len(valid) * 100.0, 1)


def simulate_single_signal_trade(
    cand: AsymmetryCandidate,
    *,
    stock_bars: Sequence[DailyBar],
    regime_by_date: Mapping[str, str],
    cfg: AsymmetryConfig,
    use_pyramid: bool = True,
    equity: float = DEFAULT_BACKTEST_EQUITY_TWD,
    start_idx: int | None = None,
) -> AsymmetryPosition:
    """對單一訊號進行無上限（不設併發名額）之完整狀態機模擬，輸出實算 R 倍數。"""
    pos = position_from_candidate(
        cand,
        equity=equity,
        use_pyramid=use_pyramid,
        base_risk_per_trade_pct=cfg.base_risk_per_trade_pct,
    )
    if start_idx is not None:
        future = stock_bars[start_idx : start_idx + MAX_SIM_FORWARD_BARS]
    else:
        future = [b for b in stock_bars if b.date > cand.signal_date][:MAX_SIM_FORWARD_BARS]
    for bar in future:
        if pos.state not in ACTIVE_STATES:
            break
        light = regime_by_date.get(bar.date, REGIME_YELLOW)
        step_portfolio_one_day(
            [pos],
            trade_date=bar.date,
            bars_by_stock={pos.stock_id: bar},
            market_light=light,
            equity=equity,
            cfg=cfg,
            enforce_portfolio_caps=False,
        )
    return pos


def summarize_r_trades(positions: Sequence[AsymmetryPosition]) -> dict[str, Any]:
    """統計一組交易之非對稱核心指標（勝率、盈虧比、期望值 R、Profit Factor、前 10% 右尾貢獻度）。"""
    total_signals = len(positions)
    filled = [p for p in positions if p.entry_date is not None]
    settled = [p for p in positions if p.state == STATE_CLOSED and p.realized_r is not None]
    settled_sorted = sorted(settled, key=lambda p: (p.signal_date, p.stock_id))

    n_settled = len(settled_sorted)
    if n_settled == 0:
        return {
            "signals": total_signals,
            "filled": len(filled),
            "fill_rate_pct": round(len(filled) / total_signals * 100.0, 1) if total_signals else 0.0,
            "settled": 0,
            "win_rate_pct": None,
            "avg_win_r": None,
            "avg_loss_r": None,
            "payoff_ratio": None,
            "expectancy_r": None,
            "profit_factor": None,
            "max_consec_losses": 0,
            "top10_profit_share_pct": None,
            "time_stop_rate_pct": None,
            "pyramid_rate_pct": None,
            "be_pullback_count": 0,
            "limit_down_delayed_count": 0,
            "slippage_over_plan_r_count": 0,
        }

    r_vals = [float(p.realized_r or 0.0) for p in settled_sorted]
    wins = [r for r in r_vals if r > 0]
    losses = [r for r in r_vals if r <= 0]

    win_rate = round(len(wins) / n_settled * 100.0, 1)
    avg_win = round(sum(wins) / len(wins), 2) if wins else 0.0
    avg_loss = round(abs(sum(losses) / len(losses)), 2) if losses else 0.0
    payoff = round(avg_win / avg_loss, 2) if avg_loss > 0 else (99.9 if avg_win > 0 else 0.0)
    exp_r = round(sum(r_vals) / n_settled, 3)
    sum_w = sum(wins)
    sum_l = abs(sum(losses))
    pf = round(sum_w / sum_l, 2) if sum_l > 0 else (99.9 if sum_w > 0 else 0.0)

    max_cl = 0
    cur_cl = 0
    for r in r_vals:
        if r <= 0:
            cur_cl += 1
            max_cl = max(max_cl, cur_cl)
        else:
            cur_cl = 0

    top10_share: float | None = None
    if wins and sum_w > 0:
        k = max(1, math.ceil(len(wins) * 0.10))
        top_sum = sum(sorted(wins, reverse=True)[:k])
        top10_share = round(top_sum / sum_w * 100.0, 1)

    ts_cnt = sum(1 for p in settled_sorted if p.exit_reason == "TIME_STOP")
    pyr_cnt = sum(1 for p in settled_sorted if p.add_shares > 0)
    be_pullback_cnt = sum(
        1 for p in settled_sorted if p.exit_reason == "TRAIL_STOP" and (p.realized_r or 0.0) <= 0
    )
    ld_cnt = sum(1 for p in settled_sorted if p.limit_down_delayed)
    over_r_cnt = sum(1 for p in settled_sorted if p.slippage_over_plan_r)

    return {
        "signals": total_signals,
        "filled": len(filled),
        "fill_rate_pct": round(len(filled) / total_signals * 100.0, 1) if total_signals else 0.0,
        "settled": n_settled,
        "win_rate_pct": win_rate,
        "avg_win_r": avg_win,
        "avg_loss_r": avg_loss,
        "payoff_ratio": payoff,
        "expectancy_r": exp_r,
        "profit_factor": pf,
        "max_consec_losses": max_cl,
        "top10_profit_share_pct": top10_share,
        "time_stop_rate_pct": round(ts_cnt / n_settled * 100.0, 1),
        "pyramid_rate_pct": round(pyr_cnt / n_settled * 100.0, 1),
        "be_pullback_count": be_pullback_cnt,
        "limit_down_delayed_count": ld_cnt,
        "slippage_over_plan_r_count": over_r_cnt,
    }


def simulate_capital_pool(
    *,
    trading_dates: Sequence[str],
    candidates_by_date: Mapping[str, Sequence[AsymmetryCandidate]],
    bars_by_date: Mapping[str, Mapping[str, DailyBar]],
    regime_by_date: Mapping[str, str],
    cfg: AsymmetryConfig,
    use_pyramid: bool = True,
    initial_equity: float = DEFAULT_BACKTEST_EQUITY_TWD,
) -> dict[str, Any]:
    """模擬受限資金池（總曝險 100%、單股 25%、同時上限 8 檔、同產業 3 檔、10 日冷卻）。"""
    all_positions: list[AsymmetryPosition] = []
    realized_equity = float(initial_equity)
    peak_equity = float(initial_equity)
    max_dd_pct = 0.0
    equity_curve: list[tuple[str, float]] = []
    last_closed_idx: dict[str, int] = {}

    for day_idx, dt_s in enumerate(trading_dates):
        day_bars = bars_by_date.get(dt_s, {})
        light = regime_by_date.get(dt_s, REGIME_YELLOW)

        active = [p for p in all_positions if p.state in ACTIVE_STATES]
        step_res = step_portfolio_one_day(
            active,
            trade_date=dt_s,
            bars_by_stock=day_bars,
            market_light=light,
            equity=realized_equity,
            cfg=cfg,
            enforce_portfolio_caps=True,
        )
        realized_equity = max(10_000.0, realized_equity + float(step_res["realized_pnl_today"]))
        for ex_p in step_res["exited_today"]:
            last_closed_idx[ex_p.stock_id] = day_idx

        mtm_equity = max(1.0, realized_equity + float(step_res["unrealized_pnl_eod"]))
        peak_equity = max(peak_equity, mtm_equity)
        dd = ((mtm_equity / peak_equity) - 1.0) * 100.0 if peak_equity > 0 else 0.0
        max_dd_pct = min(max_dd_pct, dd)
        equity_curve.append((dt_s, round(mtm_equity, 2)))

        raw_cands = candidates_by_date.get(dt_s)
        if not raw_cands:
            continue
        active_sids = {p.stock_id for p in all_positions if p.state in ACTIVE_STATES}
        eligible_cands: list[AsymmetryCandidate] = []
        for c in sorted(raw_cands, key=candidate_rank_key):
            if c.stock_id in active_sids:
                continue
            prev_close_i = last_closed_idx.get(c.stock_id)
            if prev_close_i is not None and (day_idx - prev_close_i) <= cfg.same_stock_cooldown_days:
                continue
            eligible_cands.append(c)
            if len(eligible_cands) >= cfg.max_daily_picks:
                break

        for c in eligible_cands:
            all_positions.append(
                position_from_candidate(
                    c,
                    equity=realized_equity,
                    use_pyramid=use_pyramid,
                    base_risk_per_trade_pct=cfg.base_risk_per_trade_pct,
                )
            )

    end_equity = equity_curve[-1][1] if equity_curve else initial_equity
    total_ret_pct = round(((end_equity / initial_equity) - 1.0) * 100.0, 2)
    n_days = max(1, len(trading_dates))
    years = n_days / 252.0
    cagr_pct = (
        round(((end_equity / initial_equity) ** (1.0 / years) - 1.0) * 100.0, 2)
        if (end_equity > 0 and years >= 0.25)
        else total_ret_pct
    )

    return {
        "initial_equity": initial_equity,
        "end_equity": round(end_equity, 2),
        "total_return_pct": total_ret_pct,
        "cagr_pct": cagr_pct,
        "max_drawdown_pct": round(abs(max_dd_pct), 2),
        "trade_summary": summarize_r_trades(all_positions),
        "positions": all_positions,
    }


def run_asymmetry_backtest(
    db_path: Path | str = DEFAULT_MARKET_LAKE_PATH,
    *,
    from_date: str | None = None,
    to_date: str | None = None,
    config: Mapping[str, object] | None = None,
    output_path: Path | None = None,
    friction_pct: float = DEFAULT_FRICTION_PCT,
    initial_equity: float = DEFAULT_BACKTEST_EQUITY_TWD,
) -> dict[str, Any]:
    """對本地資料湖執行完整無未來函數非對稱策略回測並產出 Markdown 研究報告。"""
    from finmind_stock_scanner import classify_latest_signal
    from taxonomy_service import DEFAULT_MIN_STOCK_PRICE_TWD, resolve_liquidity_tier

    cfg_map = dict(config or {})
    base_cfg = AsymmetryConfig.from_scanner_config(cfg_map)
    asym_cfg = AsymmetryConfig(
        enabled=base_cfg.enabled,
        max_daily_picks=base_cfg.max_daily_picks,
        max_concurrent_positions=base_cfg.max_concurrent_positions,
        max_gross_exposure_pct=base_cfg.max_gross_exposure_pct,
        max_single_weight_pct=base_cfg.max_single_weight_pct,
        max_per_sector=base_cfg.max_per_sector,
        same_stock_cooldown_days=base_cfg.same_stock_cooldown_days,
        ledger_db_path=base_cfg.ledger_db_path,
        post_to_discord=base_cfg.post_to_discord,
        discord_channel_id=base_cfg.discord_channel_id,
        friction_pct=float(friction_pct),
        base_risk_per_trade_pct=base_cfg.base_risk_per_trade_pct,
    )

    store = MarketLakeStore(db_path)
    st = store.status_summary()
    end_dt = to_date or st["max_date"] or _today_iso()
    start_dt = from_date or st["min_date"] or "2020-01-01"
    out_p = output_path or (DEFAULT_RESEARCH_DIR / f"{_today_iso()}_asymmetry_backtest.md")

    bars_df = store.load_bars_dataframe(start_dt, end_dt, adjusted=True, include_delisted=True)
    if bars_df.empty or bars_df["date"].nunique() < 65:
        md = (
            f"# 非對稱策略離線回測報告 ({_today_iso()})\n\n"
            f"⚠️ 本地資料湖 `{db_path}` 日 K 資料不足（目前交易日數：{bars_df['date'].nunique() if not bars_df.empty else 0} 日，"
            f"至少需 65 日）。請先執行 `lake-backfill --years 2` 或於完整資料湖主機執行本指令。\n"
        )
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(md, encoding="utf-8")
        return {"status": "INSUFFICIENT_DATA", "report_path": str(out_p), "markdown": md}

    idx_s = store.load_index_close_series("TAIEX", start_dt, end_dt)
    regime_map = classify_index_series_regimes(idx_s) if not idx_s.empty else {}
    bench_ret20 = ((idx_s / idx_s.shift(20) - 1.0) * 100.0).dropna().to_dict() if len(idx_s) >= 21 else {}

    inst_m, rev_m, tdcc_m = _load_fast_pit_aux_maps(store, start_dt, end_dt)
    disp_by_date, alert_cov = _load_disposition_windows(store, start_dt, end_dt)

    min_price = float(cfg_map.get("min_stock_price_twd", DEFAULT_MIN_STOCK_PRICE_TWD))
    tiers = cfg_map.get("liquidity_tiers") if isinstance(cfg_map.get("liquidity_tiers"), list) else None
    align_max_bias = float(cfg_map.get("alignment_max_bias17_pct", 10.0))
    align_min_cs = float(cfg_map.get("alignment_min_close_strength", 0.30))
    align_max_drop = float(cfg_map.get("alignment_max_daily_drop_pct", -3.0))
    align_min_ma45_slope = float(cfg_map.get("alignment_min_ma45_slope_5d_pct", -1.0))
    align_min_rs = float(cfg_map.get("alignment_min_rs_20d_pct", -2.0))

    bars_by_stock: dict[str, list[DailyBar]] = {}
    bar_idx_by_stock: dict[str, dict[str, int]] = {}
    bars_by_date: dict[str, dict[str, DailyBar]] = {}
    source_candidates: dict[str, list[AsymmetryCandidate]] = {
        "vcp_coil": [],
        "fund_chip_accum": [],
        "stage1_turnaround": [],
        "early_radar_resonance": [],
        "alignment_v65": [],
    }
    daily_merged_cands: dict[str, list[AsymmetryCandidate]] = {}

    for sid_raw, raw_g in bars_df.groupby("stock_id", sort=False):
        sid = str(sid_raw).strip()
        if sid.startswith("00") or len(raw_g) < 60:
            continue

        g = raw_g.sort_values("date").reset_index(drop=True)
        dates_list = g["date"].astype(str).str.slice(0, 10).tolist()
        c_s = pd.to_numeric(g["close"], errors="coerce")
        o_s = pd.to_numeric(g["open"], errors="coerce").fillna(c_s)
        h_s = pd.to_numeric(g["max"], errors="coerce").fillna(c_s)
        l_s = pd.to_numeric(g["min"], errors="coerce").fillna(c_s)
        v_lots_s = pd.to_numeric(g["Trading_Volume"], errors="coerce").fillna(0.0) / 1000.0
        m_twd_s = pd.to_numeric(g["Trading_money"], errors="coerce").fillna(v_lots_s * 1000.0 * c_s)
        af_s = pd.to_numeric(g["adj_factor"], errors="coerce").fillna(1.0) if "adj_factor" in g.columns else pd.Series(1.0, index=g.index)

        ma3_s = c_s.rolling(3, min_periods=3).mean()
        ma17_s = c_s.rolling(17, min_periods=17).mean()
        ma45_s = c_s.rolling(45, min_periods=45).mean()
        ma117_s = c_s.rolling(117, min_periods=117).mean()
        ma189_s = c_s.rolling(189, min_periods=189).mean()
        bb_mid = c_s.rolling(20, min_periods=20).mean()
        bb_std = c_s.rolling(20, min_periods=20).std(ddof=0)
        bb_w_arr = ((4.0 * bb_std) / bb_mid.replace(0.0, np.nan)).to_numpy(dtype=float)

        prev_c_s = c_s.shift(1)
        tr_s = pd.concat([(h_s - l_s).abs(), (h_s - prev_c_s).abs(), (l_s - prev_c_s).abs()], axis=1).max(axis=1)
        atr14_s = tr_s.rolling(14, min_periods=2).mean()

        vol_ma5_s = v_lots_s.rolling(5, min_periods=1).mean()
        vol_ma20_s = v_lots_s.rolling(20, min_periods=1).mean()
        med_vol_20_s = v_lots_s.rolling(20, min_periods=20).median()
        med_money_20_s = m_twd_s.rolling(20, min_periods=20).median()
        s_ret20_s = (c_s / c_s.shift(20) - 1.0) * 100.0

        # 供 classify_latest_signal 呼叫之欄位預先掛齊
        g["MA3"] = ma3_s
        g["MA17"] = ma17_s
        g["MA45"] = ma45_s
        g["MA117"] = ma117_s
        g["MA189"] = ma189_s
        g["vol_lots"] = v_lots_s
        g["vol_ma5_lots"] = vol_ma5_s
        g["vol_ma20_lots"] = vol_ma20_s

        c_arr = c_s.to_numpy(dtype=float)
        o_arr = o_s.to_numpy(dtype=float)
        h_arr = h_s.to_numpy(dtype=float)
        l_arr = l_s.to_numpy(dtype=float)
        pc_arr = prev_c_s.to_numpy(dtype=float)
        ma3_arr = ma3_s.to_numpy(dtype=float)
        ma17_arr = ma17_s.to_numpy(dtype=float)
        ma45_arr = ma45_s.to_numpy(dtype=float)
        ma117_arr = ma117_s.to_numpy(dtype=float)
        ma189_arr = ma189_s.to_numpy(dtype=float)
        atr_arr = atr14_s.to_numpy(dtype=float)
        af_arr = af_s.to_numpy(dtype=float)
        v_arr = v_lots_s.to_numpy(dtype=float)
        vm5_arr = vol_ma5_s.to_numpy(dtype=float)
        vm20_arr = vol_ma20_s.to_numpy(dtype=float)
        medv_arr = med_vol_20_s.to_numpy(dtype=float)
        medm_arr = med_money_20_s.to_numpy(dtype=float)
        sret20_arr = s_ret20_s.to_numpy(dtype=float)

        stock_name = str(g["stock_name"].iloc[-1] or "").strip()
        industry = str(g["industry_category"].iloc[-1] or "").strip()
        market = str(g["market"].iloc[-1] or "").strip()

        s_bars: list[DailyBar] = []
        idx_map: dict[str, int] = {}
        n_bars = len(dates_list)
        for i in range(n_bars):
            cl = c_arr[i]
            if not (math.isfinite(cl) and cl > 0):
                continue
            dt_str = dates_list[i]
            af_v = float(af_arr[i]) if (math.isfinite(af_arr[i]) and af_arr[i] > 0) else 1.0
            bar = DailyBar(
                date=dt_str,
                open=float(o_arr[i]),
                high=float(h_arr[i]),
                low=float(l_arr[i]),
                close=float(cl),
                prev_close=float(pc_arr[i]) if math.isfinite(pc_arr[i]) else None,
                ma17=float(ma17_arr[i]) if math.isfinite(ma17_arr[i]) else None,
                ma45=float(ma45_arr[i]) if math.isfinite(ma45_arr[i]) else None,
                atr14=float(atr_arr[i]) if math.isfinite(atr_arr[i]) else None,
                adj_factor=af_v,
            )
            idx_map[dt_str] = len(s_bars)
            s_bars.append(bar)
            bars_by_date.setdefault(dt_str, {})[sid] = bar
        bars_by_stock[sid] = s_bars
        bar_idx_by_stock[sid] = idx_map

        inst_entry = inst_m.get(sid)
        rev_entry = rev_m.get(sid)
        tdcc_entry = tdcc_m.get(sid)
        last_src_hit: dict[str, int] = {k: -999 for k in ("vcp", "accum", "turn", "align", "resonance")}

        for i in range(45, n_bars - 1):
            c0 = c_arr[i]
            if not (math.isfinite(c0) and c0 >= min_price):
                continue
            mv = medv_arr[i]
            mm = medm_arr[i]
            if not (math.isfinite(mv) and math.isfinite(mm)):
                continue
            tier = resolve_liquidity_tier(c0, tiers)
            if mv < tier["min_med_vol_20d_lots"] or mm < tier["min_med_turnover_20d_twd"]:
                continue

            dt_str = dates_list[i]
            if sid in disp_by_date.get(dt_str, ()):
                continue

            m17 = ma17_arr[i]
            m45 = ma45_arr[i]
            if not (math.isfinite(m17) and math.isfinite(m45) and m17 > 0 and m45 > 0):
                continue

            bias17 = (c0 - m17) / m17 * 100.0
            gap17_45 = (m17 - m45) / m45 * 100.0
            prev_c0 = pc_arr[i] if math.isfinite(pc_arr[i]) and pc_arr[i] > 0 else c0
            day_ret = (c0 / prev_c0 - 1.0) * 100.0
            hi_d, lo_d = h_arr[i], l_arr[i]
            cs_d = (c0 - lo_d) / (hi_d - lo_d) if hi_d > lo_d else 1.0
            vm20 = vm20_arr[i]
            vr_5_20 = (vm5_arr[i] / vm20) if vm20 > 0 else 1.0
            dvr = (v_arr[i] / vm20) if vm20 > 0 else 1.0

            b_ret = bench_ret20.get(dt_str)
            rs_val = round(float(sret20_arr[i] - b_ret), 2) if (b_ret is not None and math.isfinite(sret20_arr[i])) else None

            m117 = ma117_arr[i] if math.isfinite(ma117_arr[i]) else None
            m189 = ma189_arr[i] if math.isfinite(ma189_arr[i]) else None
            m189_prev20 = ma189_arr[max(0, i - 20)]
            slope_189 = (
                ((m189 / m189_prev20) - 1.0) * 100.0
                if (m189 is not None and math.isfinite(m189_prev20) and m189_prev20 > 0)
                else None
            )
            pm17 = ma17_arr[i - 1]
            ma17_rising = math.isfinite(pm17) and m17 >= pm17

            hit_sources: list[str] = []
            ok_b = False
            ok_a = False
            ok_c = False
            ok_align = False

            # Radar B (VCP)：先用 O(1) 廉價條件短路，通過才算 bb_rank
            if abs(gap17_45) <= 3.0 and vr_5_20 <= 0.78 and c0 >= m45 * 0.99 and -3.0 <= bias17 <= 4.5:
                bb_rank = _bb_rank_at(bb_w_arr, i)
                if bb_rank is not None and bb_rank <= 25.0:
                    tech_b = {
                        "close": c0,
                        "ma17": m17,
                        "ma45": m45,
                        "bias17_pct": bias17,
                        "ma17_ma45_gap_pct": gap17_45,
                        "day_ret_pct": day_ret,
                        "vol_ratio_5_20": vr_5_20,
                        "day_vol_ratio": dvr,
                        "bb_width_pct_rank": bb_rank,
                        "rs_20d_pct": rs_val,
                    }
                    ok_b, _, _ = evaluate_radar_b_vcp(tech_b)
                    if ok_b:
                        hit_sources.append(SOURCE_VCP)

            # Radar A (營收＋法人潛伏)：先以乖離／位階短路
            inst_i_cached: dict[str, Any] | None = None
            inst_loaded = False
            if -3.0 <= bias17 <= 5.0 and c0 >= m45 * 0.99 and day_ret > -3.5 and rev_entry is not None and inst_entry is not None:
                rev_i = _pit_rev(rev_entry, dt_str)
                if rev_i is not None and rev_i["yoy_pct"] >= 15.0:
                    inst_i_cached = _pit_inst_5d(inst_entry, dt_str)
                    inst_loaded = True
                    tdcc_i = _pit_tdcc(tdcc_entry, dt_str)
                    tech_a = {
                        "close": c0,
                        "ma45": m45,
                        "bias17_pct": bias17,
                        "day_ret_pct": day_ret,
                    }
                    ok_a, _, _ = evaluate_radar_a_accum(tech_a, rev_info=rev_i, inst_info=inst_i_cached, tdcc_info=tdcc_i)
                    if ok_a:
                        hit_sources.append(SOURCE_ACCUM)

            # Radar C (Stage 1->2 底部翻揚)：先以未完全多排＋站上 17/45MA＋量比短路
            if (
                m117 is not None
                and m189 is not None
                and not (m45 > m117 > m189)
                and c0 >= max(m17, m45)
                and ma17_rising
                and bias17 <= 7.0
                and 1.2 <= dvr <= 3.5
                and cs_d >= 0.55
                and day_ret > 0.0
            ):
                if not inst_loaded:
                    inst_i_cached = _pit_inst_5d(inst_entry, dt_str)
                tech_c = {
                    "close": c0,
                    "ma17": m17,
                    "ma45": m45,
                    "ma117": m117,
                    "ma189": m189,
                    "ma17_rising": ma17_rising,
                    "ma189_slope_20d": slope_189,
                    "bias17_pct": bias17,
                    "day_vol_ratio": dvr,
                    "close_strength": cs_d,
                    "day_ret_pct": day_ret,
                    "rs_20d_pct": rs_val,
                }
                ok_c, _, _ = evaluate_radar_c_turnaround(tech_c, inst_info=inst_i_cached)
                if ok_c:
                    hit_sources.append(SOURCE_TURNAROUND)

            # Alignment v6.5 順勢突破：廉價前置短路後再呼叫共用的 classify_latest_signal
            m3 = ma3_arr[i]
            if (
                i >= 189
                and m117 is not None
                and m189 is not None
                and math.isfinite(m3)
                and m45 > m117 > m189
                and c0 >= max(m17, m45)
                and m3 >= max(m17, m45, m117, m189)
                and bias17 <= align_max_bias
                and cs_d >= align_min_cs
                and day_ret >= align_max_drop
                and (rs_val is None or rs_val >= align_min_rs)
            ):
                win_slice = g.iloc[max(0, i - 10) : i + 1]
                sig_al = classify_latest_signal(
                    win_slice,
                    min_price=min_price,
                    max_bias17_pct=align_max_bias,
                    min_close_strength=align_min_cs,
                    max_daily_drop_pct=align_max_drop,
                    min_ma45_slope_5d_pct=align_min_ma45_slope,
                )
                if sig_al is not None:
                    ok_align = True
                    hit_sources.append(SOURCE_ALIGNMENT)

            if not hit_sources:
                continue

            light = regime_map.get(dt_str, REGIME_YELLOW)
            hist_slice = g.iloc[max(0, i - 25) : i + 1]

            def _make_cand(srcs: Sequence[str]) -> AsymmetryCandidate | None:
                return build_candidate_plan(
                    signal_date=dt_str,
                    stock_id=sid,
                    stock_name=stock_name,
                    industry_category=industry,
                    market=market,
                    sources=srcs,
                    history_df=hist_slice,
                    market_light=light,
                    rs_20d_pct=rs_val,
                    cfg=asym_cfg,
                )

            if ok_b and i - last_src_hit["vcp"] >= 5:
                c_obj = _make_cand([SOURCE_VCP])
                if c_obj is not None:
                    source_candidates["vcp_coil"].append(c_obj)
                    last_src_hit["vcp"] = i
            if ok_a and i - last_src_hit["accum"] >= 5:
                c_obj = _make_cand([SOURCE_ACCUM])
                if c_obj is not None:
                    source_candidates["fund_chip_accum"].append(c_obj)
                    last_src_hit["accum"] = i
            if ok_c and i - last_src_hit["turn"] >= 5:
                c_obj = _make_cand([SOURCE_TURNAROUND])
                if c_obj is not None:
                    source_candidates["stage1_turnaround"].append(c_obj)
                    last_src_hit["turn"] = i
            if ok_align and i - last_src_hit["align"] >= 5:
                c_obj = _make_cand([SOURCE_ALIGNMENT])
                if c_obj is not None:
                    source_candidates["alignment_v65"].append(c_obj)
                    last_src_hit["align"] = i

            early_hits = [s for s in hit_sources if s != SOURCE_ALIGNMENT]
            if len(early_hits) >= 2 and i - last_src_hit["resonance"] >= 5:
                c_res = _make_cand(early_hits)
                if c_res is not None:
                    source_candidates["early_radar_resonance"].append(c_res)
                    last_src_hit["resonance"] = i

            c_all = _make_cand(hit_sources)
            if c_all is not None:
                daily_merged_cands.setdefault(dt_str, []).append(c_all)

    all_trading_dates = sorted(bars_by_date.keys())

    # 建構每日 combined_top5（無資金池上限視角：同股 5 日去重冷卻後每日取 Top 5）
    combined_top5_cands: list[AsymmetryCandidate] = []
    last_top5_idx: dict[str, int] = {}
    for d_idx, dt_s in enumerate(all_trading_dates):
        day_cands = sorted(daily_merged_cands.get(dt_s, []), key=candidate_rank_key)
        picked = 0
        for c in day_cands:
            prev_i = last_top5_idx.get(c.stock_id)
            if prev_i is not None and (d_idx - prev_i) < 5:
                continue
            combined_top5_cands.append(c)
            last_top5_idx[c.stock_id] = d_idx
            picked += 1
            if picked >= asym_cfg.max_daily_picks:
                break
    source_candidates["combined_top5"] = combined_top5_cands

    # (A) 全訊號無上限 R 模擬（兩階右側加碼 vs 單筆 100% 不加碼）
    signal_stats_pyr: dict[str, dict[str, Any]] = {}
    signal_stats_single: dict[str, dict[str, Any]] = {}
    settled_by_source_pyr: dict[str, list[AsymmetryPosition]] = {}

    def _run_cand(c: AsymmetryCandidate, use_pyr: bool) -> AsymmetryPosition:
        s_bars = bars_by_stock.get(c.stock_id, ())
        sig_pos = bar_idx_by_stock.get(c.stock_id, {}).get(c.signal_date)
        st_idx = (sig_pos + 1) if sig_pos is not None else None
        return simulate_single_signal_trade(
            c,
            stock_bars=s_bars,
            regime_by_date=regime_map,
            cfg=asym_cfg,
            use_pyramid=use_pyr,
            equity=initial_equity,
            start_idx=st_idx,
        )

    for src_name, cand_list in source_candidates.items():
        pos_pyr = [_run_cand(c, True) for c in cand_list]
        pos_single = [_run_cand(c, False) for c in cand_list]
        signal_stats_pyr[src_name] = summarize_r_trades(pos_pyr)
        signal_stats_single[src_name] = summarize_r_trades(pos_single)
        settled_by_source_pyr[src_name] = pos_pyr

    # (B) 模擬資金池（兩階右側加碼 vs 單筆 100% 不加碼）
    pool_pyr = simulate_capital_pool(
        trading_dates=all_trading_dates,
        candidates_by_date=daily_merged_cands,
        bars_by_date=bars_by_date,
        regime_by_date=regime_map,
        cfg=asym_cfg,
        use_pyramid=True,
        initial_equity=initial_equity,
    )
    pool_single = simulate_capital_pool(
        trading_dates=all_trading_dates,
        candidates_by_date=daily_merged_cands,
        bars_by_date=bars_by_date,
        regime_by_date=regime_map,
        cfg=asym_cfg,
        use_pyramid=False,
        initial_equity=initial_equity,
    )

    def _f(v: Any, suffix: str = "", signed: bool = False) -> str:
        if v is None:
            return "N/A"
        if signed:
            return f"{float(v):+.2f}{suffix}"
        return f"{v}{suffix}"

    alert_note = (
        f"`{alert_cov[0]}` ~ `{alert_cov[1]}`"
        if alert_cov[0] and alert_cov[1]
        else "無歷史處置股紀錄（僅依流動性濾網）"
    )
    lines = [
        f"# 📊 非對稱／高凸性策略無未來函數回測報告 ({_today_iso()})",
        "",
        f"- **回測區間**：`{all_trading_dates[0]}` ~ `{all_trading_dates[-1]}`（共 {len(all_trading_dates)} 個交易日，含下市股）",
        f"- **雙邊摩擦成本**：`{friction_pct:.3f}%`｜**初始停損範圍**：`2.5% ~ 6.0%`｜**基準風險**：`1R = 1%`（綠 1.0x / 黃 0.75x / 紅 0.5x）",
        f"- **處置股歷史覆蓋**：{alert_note}",
        "",
        "## 一、全訊號無上限 R 倍數分佈（兩階右側加碼組）",
        "",
        "| 進場來源 | 訊號數 | 成交率 | 已結案 | 勝率 | 均賺 R | 均虧 R | 盈虧比 | 期望值 E(R) | Profit Factor | 最大連虧 | 前10%右尾佔比 | 加碼率 | 死錢停損率 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for src_name in ("vcp_coil", "fund_chip_accum", "stage1_turnaround", "early_radar_resonance", "alignment_v65", "combined_top5"):
        s = signal_stats_pyr[src_name]
        lines.append(
            f"| `{src_name}` | {s['signals']} | {_f(s['fill_rate_pct'], '%')} | {s['settled']} | "
            f"{_f(s['win_rate_pct'], '%')} | {_f(s['avg_win_r'], 'R')} | {_f(s['avg_loss_r'], 'R')} | "
            f"{_f(s['payoff_ratio'], 'x')} | **{_f(s['expectancy_r'], 'R', signed=True)}** | "
            f"{_f(s['profit_factor'])} | {s['max_consec_losses']} | {_f(s['top10_profit_share_pct'], '%')} | "
            f"{_f(s['pyramid_rate_pct'], '%')} | {_f(s['time_stop_rate_pct'], '%')} |"
        )

    lines.extend(
        [
            "",
            "## 二、消融對照：兩階右側加碼 vs 單筆 100% 不加碼（全訊號 `combined_top5`）",
            "",
            "| 模式 | 已結案 | 勝率 | 盈虧比 | 期望值 E(R) | Profit Factor | 最大連虧 | 達+1R回落虧損筆數 | 跌停順延筆數 | 滑價超損筆數 |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for lbl, st_obj in (("兩階右側加碼", signal_stats_pyr["combined_top5"]), ("單筆 100% 不加碼", signal_stats_single["combined_top5"])):
        lines.append(
            f"| {lbl} | {st_obj['settled']} | {_f(st_obj['win_rate_pct'], '%')} | {_f(st_obj['payoff_ratio'], 'x')} | "
            f"**{_f(st_obj['expectancy_r'], 'R', signed=True)}** | {_f(st_obj['profit_factor'])} | {st_obj['max_consec_losses']} | "
            f"{st_obj['be_pullback_count']} | {st_obj['limit_down_delayed_count']} | {st_obj['slippage_over_plan_r_count']} |"
        )

    lines.extend(
        [
            "",
            "## 三、大盤三色燈分層檢核（`combined_top5` 兩階右側加碼組）",
            "",
            "| 進場當日大盤氣候 | 訊號數 | 已結案 | 勝率 | 盈虧比 | 期望值 E(R) | Profit Factor |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    top5_pos = settled_by_source_pyr["combined_top5"]
    for light in (REGIME_GREEN, REGIME_YELLOW, REGIME_RED):
        sub = [p for p in top5_pos if p.market_light_at_signal == light]
        sm = summarize_r_trades(sub)
        lines.append(
            f"| {light} | {sm['signals']} | {sm['settled']} | {_f(sm['win_rate_pct'], '%')} | "
            f"{_f(sm['payoff_ratio'], 'x')} | **{_f(sm['expectancy_r'], 'R', signed=True)}** | {_f(sm['profit_factor'])} |"
        )

    lines.extend(
        [
            "",
            f"## 四、模擬資金池表現（總曝險 {asym_cfg.max_gross_exposure_pct:.0f}% / 單股 {asym_cfg.max_single_weight_pct:.0f}% / 併發上限 {asym_cfg.max_concurrent_positions} 檔 / 同產業 {asym_cfg.max_per_sector} 檔 / {asym_cfg.same_stock_cooldown_days} 日冷卻）",
            "",
            "| 模式 | 期初資金 | 期末淨值 | 總報酬 | 年化 CAGR | 最大回撤 MDD | 已結案筆數 | 勝率 | 期望值 E(R) | Profit Factor |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for lbl, pool in (("兩階右側加碼", pool_pyr), ("單筆 100% 不加碼", pool_single)):
        ts = pool["trade_summary"]
        lines.append(
            f"| {lbl} | {pool['initial_equity']:,.0f} | {pool['end_equity']:,.0f} | "
            f"**{pool['total_return_pct']:+.2f}%** | {pool['cagr_pct']:+.2f}% | -{pool['max_drawdown_pct']:.2f}% | "
            f"{ts['settled']} | {_f(ts['win_rate_pct'], '%')} | {_f(ts['expectancy_r'], 'R', signed=True)} | {_f(ts['profit_factor'])} |"
        )

    lines.append("")
    md = "\n".join(lines)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(md, encoding="utf-8")

    return {
        "status": "OK",
        "report_path": str(out_p),
        "markdown": md,
        "signal_stats_pyramid": signal_stats_pyr,
        "signal_stats_single": signal_stats_single,
        "pool_pyramid": {k: v for k, v in pool_pyr.items() if k != "positions"},
        "pool_single": {k: v for k, v in pool_single.items() if k != "positions"},
    }
