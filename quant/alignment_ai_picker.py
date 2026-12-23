"""Daily AI stock selection pipeline: fundamental + earnings-outlook analysis of alignment_signals,
followed by a single cross-stock AI call that picks the best entry candidates.

Stages (SASD v3.2.0):
1. Load `{date}_alignment_signals.csv`, enrich with streak/new-entry state, cap candidate count.
2. Per stock: incremental FinMind/Sheets sync (FinMind-only rate limiting) + single-stock AI
   diagnosis (`ai_summary_json`, cached by data watermark).
3. One portfolio-level AI call (high-tier model, auto-fallback) over all dossiers.
4. Persist (local JSON/MD, `AI_Daily_Picks` sheet) and push to Discord.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pandas as pd
from dotenv import load_dotenv

import sys

_ROOT = Path(__file__).resolve().parent.parent
for _sub in (_ROOT, _ROOT / "services", _ROOT / "quant", _ROOT / "taishin"):
    if str(_sub) not in sys.path:
        sys.path.insert(0, str(_sub))

from ai_service import (
    ask_vertex_ai_with_meta,
    flush_bq_archives,
    get_vertex_batch_stage1_model,
    get_vertex_batch_stage2_model,
    get_vertex_batch_timeout_seconds,
    get_vertex_stage2_model,
    is_vertex_batch_enabled,
    run_vertex_batch_requests,
)
from finmind_stock_scanner import (
    DISCORD_API_BASE_URL,
    DISCORD_POST_PAUSE_SECONDS,
    REBOUND_WATCHLIST_SHEET_NAME,
    REQUEST_TIMEOUT_SECONDS,
    FinMindRequestLimiter,
    _atomic_write_csv,
    _cleanup_old_daily_reports,
    _extract_latest_volume_metrics,
    _ensure_tracker_signal_columns,
    _load_local_prior_signals,
    _rate_limit_finmind_http_requests,
    _today_in_taipei,
    add_moving_averages,
    build_rebound_watchlist_rows,
    build_signal_tracker_rows,
    fetch_or_load_market_regime,
    format_rebound_report,
    load_scan_config,
    post_rebound_report_to_discord,
    scan_rebound_from_prices,
    sync_rebound_watchlist_to_gsheet,
)
from fundamental_analyzer import FundamentalAnalyzer, build_hard_warnings
from fundamental_cache import FundamentalCacheError, FundamentalCacheManager
from fundamental_config import PROMPT_TEMPLATES

logger = logging.getLogger(__name__)
PICKS_SHEET_NAME = "AI_Daily_Picks"
FINMIND_HOSTS = ("finmindtrade.com",)
DEFAULT_MAX_CANDIDATES = 25
DEFAULT_MAX_TOP_PICKS = 5
DEFAULT_CALL_INTERVAL_SECONDS = 13.0
DEFAULT_BATCH_POLL_SECONDS = 60.0
DISCORD_CHUNK_LIMIT = 1800
DISCORD_MAX_MESSAGE_LENGTH = 2000

_VERDICT_EMOJI = {"高度可信": "🟢", "待驗證": "🟡", "存疑": "🔴"}
_RANK_EMOJI = {1: "🥇", 2: "🥈", 3: "🥉"}


# --------------------------------------------------------------------------- #
# Stage 1: candidates
# --------------------------------------------------------------------------- #
def load_alignment_candidates(daily_dir: Path, target_date: date) -> pd.DataFrame | None:
    """Return the day's alignment signals, or None when the daily scanner job produced no file."""
    path = daily_dir / f"{target_date.isoformat()}_alignment_signals.csv"
    if not path.is_file():
        return None
    frame = pd.read_csv(path, dtype={"stock_id": str})
    if frame.empty:
        return frame
    frame["stock_id"] = frame["stock_id"].astype(str).str.strip()
    if "gap_percent" not in frame.columns and "MA17_MA45_gap_percent" in frame.columns:
        frame["gap_percent"] = frame["MA17_MA45_gap_percent"]
    return frame.drop_duplicates(subset=["stock_id"], keep="last").reset_index(drop=True)


def _backfill_volume_from_prices(
    frame: pd.DataFrame, daily_dir: Path, target_date: date
) -> pd.DataFrame:
    """若舊版 alignment_signals.csv 尚未帶入 vol_lots，自動從同日 prices.csv 回補成交量與均量。"""
    result = frame.copy()
    for col, default in (
        ("vol_lots", ""),
        ("vol_ma5_lots", ""),
        ("vol_ma20_lots", ""),
        ("vol_status", "-"),
    ):
        if col not in result.columns:
            result[col] = default

    has_vol = result["vol_lots"].astype(str).str.strip().replace({"nan": "", "None": ""}) != ""
    if has_vol.all():
        return result

    prices_path = daily_dir / f"{target_date.isoformat()}_prices.csv"
    if not prices_path.is_file():
        candidates = sorted(daily_dir.glob("*_prices.csv"))
        if candidates:
            prices_path = candidates[-1]
            try:
                date_str = prices_path.stem.split("_")[0]
                target_date = date.fromisoformat(date_str)
            except Exception:
                pass
    if not prices_path.is_file():
        return result
    try:
        prices_df = pd.read_csv(prices_path, dtype={"stock_id": str})
    except Exception:  # noqa: BLE001
        return result
    if prices_df.empty or "stock_id" not in prices_df.columns:
        return result

    prices_df["stock_id"] = prices_df["stock_id"].astype(str).str.strip()
    for idx, sid in result["stock_id"].items():
        if bool(has_vol.loc[idx]):
            continue
        sub = prices_df.loc[prices_df["stock_id"] == str(sid)].copy()
        if sub.empty:
            continue
        try:
            analyzed = add_moving_averages(sub)
            metrics = _extract_latest_volume_metrics(analyzed)
            for k, v in metrics.items():
                result.at[idx, k] = v
        except Exception:  # noqa: BLE001
            continue
    return result


def enrich_with_tracker(frame: pd.DataFrame, daily_dir: Path, target_date: date) -> pd.DataFrame:
    """Add is_new / streak / daily_status / volume metrics using the same tracker logic as MA_Signal_Tracker."""
    result = _backfill_volume_from_prices(frame, daily_dir, target_date)
    result["is_new"] = False
    result["streak"] = 1
    result["daily_status"] = ""
    if result.empty:
        return result
    try:
        prior = _load_local_prior_signals(daily_dir, target_date)
        tracker_source = _ensure_tracker_signal_columns(result)
        rows = build_signal_tracker_rows(
            tracker_source, existing_records=prior, as_of=target_date, replace_date=True
        )
    except Exception as error:  # noqa: BLE001
        print(f"[warn] 無法計算連續天數/新進狀態，使用預設值：{error}")
        return result

    today_iso = target_date.isoformat()
    info = {
        str(row["股票代號"]): row
        for row in rows
        if str(row.get("執行日期")) == today_iso and str(row.get("股票代號")) not in ("", "-")
    }
    for index, stock_id in result["stock_id"].items():
        row = info.get(str(stock_id))
        if row is None:
            continue
        result.at[index, "is_new"] = "🆕" in str(row.get("當日新進", ""))
        result.at[index, "streak"] = int(row.get("連續天數") or 1)
        result.at[index, "daily_status"] = str(row.get("每日執行狀況", ""))
    return result


def tranche_prices_by_slot(raw_tranches: object) -> tuple[float | None, float | None, float | None] | None:
    """將 CIO 定稿之 Entry_Tranches（list 或 JSON 字串）依 tranche_no 轉為 (第1批, 第2批, 第3批) 價格；無有效分批回傳 None。"""
    if isinstance(raw_tranches, str):
        try:
            raw_tranches = json.loads(raw_tranches)
        except (TypeError, ValueError):
            return None
    if not isinstance(raw_tranches, list):
        return None
    slots: list[float | None] = [None, None, None]
    found = False
    for idx, tr in enumerate(raw_tranches[:3], start=1):
        if not isinstance(tr, Mapping):
            continue
        try:
            px = float(tr.get("limit_price_twd") or tr.get("price") or 0.0)
            no = int(tr.get("tranche_no") or idx)
        except (TypeError, ValueError):
            continue
        if px > 0 and 1 <= no <= 3:
            slots[no - 1] = px
            found = True
    return (slots[0], slots[1], slots[2]) if found else None


def enrich_with_taxonomy(
    frame: pd.DataFrame,
    config: Mapping[str, object],
    target_date: date,
    *,
    task_type: str = "TAXONOMY",
) -> pd.DataFrame:
    """為候選股補齊 08_Stock_Taxonomy 的細分次產業 (sub_industry)、主被動元件屬性與同業標籤。"""
    result = frame.copy()
    if "industry_category" in result.columns:
        result["sub_industry"] = result["industry_category"]
    else:
        result["sub_industry"] = ""
    result["component_nature"] = ""
    result["sector_group"] = ""
    result["valuation_regime"] = ""
    result["taxonomy_badge"] = ""
    result["canonical_sector_key"] = ""
    if result.empty:
        return result

    try:
        from taxonomy_service import (
            TaxonomyService,
            format_taxonomy_badge,
            load_registry_stock_map,
        )

        tax_path = Path(
            str(config.get("taxonomy_cache_path", "finmind_reports/.state/stock_taxonomy.json"))
        )
        tax_tab = str(config.get("taxonomy_gsheet_tab_name", "08_Stock_Taxonomy"))
        tax_svc = TaxonomyService(
            cache_path=tax_path,
            ttl_days=int(config.get("taxonomy_ttl_days", 90)),
            sheet_tab_name=tax_tab,
        )
        tax_map = tax_svc.load()

        # 建立 valid_stock_map (先用本地已快取 + 候選股名單)
        valid_map = load_registry_stock_map(
            Path(
                str(
                    config.get(
                        "universe_registry_path",
                        "finmind_reports/.state/stock_universe_registry.json",
                    )
                )
            )
        )
        valid_map.update({k: str(v.get("stock_name", k)) for k, v in tax_map.items()})
        for r in result.itertuples(index=False):
            valid_map[str(r.stock_id).strip()] = str(getattr(r, "stock_name", "")).strip()

        tax_svc.ensure_batch(
            result, valid_map, as_of=target_date, sync_sheet=True, task_type=task_type
        )
        for idx, sid in result["stock_id"].items():
            rec = tax_svc.get_cached(str(sid))
            if rec:
                result.at[idx, "sub_industry"] = (
                    str(rec.get("sub_industry") or result.at[idx, "sub_industry"]).strip()
                )
                result.at[idx, "sector_group"] = str(rec.get("sector_group", "")).strip()
                result.at[idx, "valuation_regime"] = str(rec.get("valuation_regime", "")).strip()
                result.at[idx, "component_nature"] = str(rec.get("component_nature", "")).strip()
                result.at[idx, "taxonomy_badge"] = format_taxonomy_badge(rec)
                canon_key = str(rec.get("canonical_sector_key") or "").strip()
                if not canon_key:
                    from taxonomy_service import _parse_str_list, normalize_canonical_sector

                    canon_key = normalize_canonical_sector(
                        str(result.at[idx, "sub_industry"]),
                        str(result.at[idx, "industry_category"]) if "industry_category" in result.columns else "",
                        stock_id=str(sid),
                        ic_chain_tags=_parse_str_list(rec.get("ic_chain_tags")) or None,
                    )
                result.at[idx, "canonical_sector_key"] = canon_key
    except Exception as error:  # noqa: BLE001
        print(f"[warn] 無法載入細分產業知識庫，退回使用官方分類：{error}")
    return result


def prefilter_candidates(frame: pd.DataFrame, max_candidates: int) -> tuple[pd.DataFrame, int]:
    """Cap candidates: fresh/breakout first, then rising 17MA, stronger RS, lower bias17, smallest gap."""
    if len(frame) <= max_candidates:
        return frame.reset_index(drop=True), 0

    def trend_rank(trend: object) -> int:
        text = str(trend)
        if text.startswith(("📈", "↗️")):
            return 0
        if text.startswith(("📉", "↘️")):
            return 2
        return 1

    ranked = frame.copy()
    ranked["_priority"] = [
        0 if (bool(row.is_new) or "轉強突破" in str(row.daily_status)) else 1
        for row in ranked.itertuples(index=False)
    ]
    ranked["_trend"] = ranked["ma17_trend"].map(trend_rank)
    rs_col = ranked["rs_20d_pct"] if "rs_20d_pct" in ranked.columns else pd.Series([0.0] * len(ranked))
    bias_col = ranked["bias17_pct"] if "bias17_pct" in ranked.columns else pd.Series([0.0] * len(ranked))
    ranked["_neg_rs"] = -pd.to_numeric(rs_col, errors="coerce").fillna(0.0)
    ranked["_bias"] = pd.to_numeric(bias_col, errors="coerce").abs().fillna(99.0)
    ranked["_gap"] = pd.to_numeric(ranked["gap_percent"], errors="coerce").abs().fillna(999.0)
    ranked = ranked.sort_values(
        ["_priority", "_trend", "_neg_rs", "_bias", "_gap", "stock_id"],
        kind="stable",
    )
    selected = ranked.head(max_candidates).drop(
        columns=["_priority", "_trend", "_neg_rs", "_bias", "_gap"]
    )
    return selected.reset_index(drop=True), len(frame) - len(selected)


def _load_lake_chip_and_rev_fallback(stock_id: str) -> tuple[dict[str, float | None], float | None]:
    """SASD v6.5.0：若 Sheets 快取尚無資料，嘗試自本地 market_lake.sqlite3 補讀法人/資券/月營收。"""
    db_path = Path("data") / "market_lake.sqlite3"
    if not db_path.is_file():
        return {}, None
    try:
        from market_lake import MarketLakeStore

        store = MarketLakeStore(db_path)
        return store.get_latest_chip_and_rev_summary(stock_id)
    except Exception:  # noqa: BLE001
        return {}, None


def _score_rebound_candidate(
    row: Mapping[str, object],
    *,
    cache: object | None = None,
    analyzer: object | None = None,
) -> float:
    """SASD v6.5.2 反彈菁英 100 分制預篩計分：技術共振 (25) + 籌碼底氣 (40) + 基本面硬實力 (35)。

    實證校準（2 年全市場資料湖 484 日回測）：
    - R2 (W 底右腳預掛，117/189MA 20D +4.17%, 10D 勝率 55.9%) 實證表現優於 R1 (+2.35%)，
      權重調整為 R2 6 分 vs R1 4 分；搭配距現價空間與確定性 R:R 加權。
    - 冷啟動修復：首次入榜且快取無舊資料者，先查本地 market_lake，仍缺資料時給中性基準分
      （籌碼 16/40、基本面 14/35），避免無條件輸給舊熟面孔 75 分。
    """
    sid = str(row.get("stock_id", "")).strip()
    tech_score = 0.0
    k9 = _parse_optional_num(row.get("K9"))
    d9 = _parse_optional_num(row.get("D9"))
    osc = _parse_optional_num(row.get("MACD_OSC"))
    subtype = str(row.get("rebound_subtype") or "")
    room_close = _parse_optional_num(row.get("room_from_close_pct"))
    pot_ret = room_close if room_close is not None else (_parse_optional_num(row.get("potential_return_pct")) or 0.0)
    rr_ratio = _parse_optional_num(row.get("deterministic_rr_ratio"))

    if k9 is not None and d9 is not None and k9 > d9 and k9 < 75.0:
        tech_score += 8.0
    elif k9 is not None and d9 is not None and k9 >= d9:
        tech_score += 4.0
    if osc is not None and osc >= -0.5:
        tech_score += 4.0
    if subtype == "W_BOTTOM_PULLBACK_SETUP":
        tech_score += 6.0
    elif subtype == "REBOUND_TOUCH_HOLD":
        tech_score += 4.0
    if rr_ratio is not None:
        if rr_ratio >= 2.0:
            tech_score += 4.0
        elif rr_ratio >= 1.5:
            tech_score += 2.5
        elif rr_ratio >= 1.2:
            tech_score += 1.0
    tech_score += min(3.0, max(0.0, pot_ret / 4.0))

    chip_score = 0.0
    fund_score = 0.0
    has_chip_data = False
    has_fund_data = False
    vol_lots = _parse_optional_num(row.get("vol_lots"))
    close_px = _parse_optional_num(row.get("close"))
    med_turn_yi = _parse_optional_num(row.get("med_turnover_20d_yi"))
    hard_metrics: dict[str, object] = {"vol_lots": vol_lots}
    if close_px is not None and close_px > 0:
        hard_metrics["close"] = close_px
        if vol_lots is not None:
            hard_metrics["turnover_twd"] = vol_lots * close_px * 1000.0
    if med_turn_yi is not None and med_turn_yi > 0:
        hard_metrics["med_turnover_20d_yi"] = med_turn_yi

    if cache is not None:
        try:
            chip_df = cache._read_stock_rows(cache._get_worksheet("07_Chip_Summary"), sid)  # noqa: SLF001
            if chip_df is not None and not chip_df.empty:
                has_chip_data = True
                if "raw_date" in chip_df.columns:
                    chip_df = chip_df.sort_values("raw_date")
                c_row = chip_df.iloc[-1].to_dict()
                trust_5d = _parse_optional_num(c_row.get("trust_net_buy_5d_lots")) or 0.0
                tdcc_1000 = _parse_optional_num(c_row.get("tdcc_1000_lots_pct"))
                m_util = _parse_optional_num(c_row.get("margin_utilization_pct"))
                inst_5d = _parse_optional_num(c_row.get("three_inst_net_5d_lots"))
                m_chg_5d = _parse_optional_num(c_row.get("margin_chg_5d_lots"))
                est_mmr = _parse_optional_num(c_row.get("est_margin_maint_pct"))
                hard_metrics.update(
                    {
                        "three_inst_net_5d_lots": inst_5d,
                        "trust_net_buy_5d_lots": trust_5d,
                        "margin_chg_5d_lots": m_chg_5d,
                        "margin_utilization_pct": m_util,
                        "est_margin_maint_pct": est_mmr,
                        "tdcc_1000_lots_pct": tdcc_1000,
                    }
                )
                if trust_5d >= 1000:
                    chip_score += 18.0
                elif trust_5d >= 500:
                    chip_score += 12.0
                elif trust_5d > 0:
                    chip_score += 6.0
                if tdcc_1000 is not None and tdcc_1000 >= 70.0:
                    chip_score += 12.0
                elif tdcc_1000 is not None and tdcc_1000 >= 50.0:
                    chip_score += 6.0
                if m_util is not None and m_util < 6.0:
                    chip_score += 10.0
                elif m_util is not None and m_util < 15.0:
                    chip_score += 5.0
                elif (inst_5d or 0.0) > 0:
                    chip_score += 4.0
        except Exception:  # noqa: BLE001
            pass

        try:
            from fundamental_analyzer import _normalize_monthly_revenue_pcts

            wide_df = cache._read_stock_rows(cache._get_worksheet("05_AI_Metrics_Wide"), sid)  # noqa: SLF001
            rev_df = cache._read_stock_rows(cache._get_worksheet("01_Monthly_Revenue"), sid)  # noqa: SLF001
            if (wide_df is not None and not wide_df.empty) or (rev_df is not None and not rev_df.empty):
                has_fund_data = True
            if wide_df is not None and not wide_df.empty and "raw_date" in wide_df.columns:
                wide_df = wide_df.sort_values("raw_date")
            if rev_df is not None and not rev_df.empty:
                rev_df = _normalize_monthly_revenue_pcts(rev_df)
            w_row = wide_df.iloc[-1].to_dict() if (wide_df is not None and not wide_df.empty) else {}
            prev_w = wide_df.iloc[-2].to_dict() if (wide_df is not None and len(wide_df) >= 2) else {}
            hard_metrics["op_margin_pct"] = _parse_optional_num(w_row.get("op_margin_pct"))
            hard_metrics["contract_liab"] = _parse_optional_num(w_row.get("contract_liab_亿元"))
            rev_yoy = None
            if rev_df is not None and not rev_df.empty and "yoy_pct" in rev_df.columns:
                rev_yoy = _parse_optional_num(rev_df.iloc[-1].get("yoy_pct"))
            if rev_yoy is None:
                rev_yoy = _parse_optional_num(w_row.get("qtr_rev_yoy_pct"))
            if rev_yoy is not None and rev_yoy >= 30.0:
                fund_score += 12.0
            elif rev_yoy is not None and rev_yoy >= 15.0:
                fund_score += 8.0
            elif rev_yoy is not None and rev_yoy > 0:
                fund_score += 4.0

            gm_cur = _parse_optional_num(w_row.get("gross_margin_pct"))
            gm_prev = _parse_optional_num(prev_w.get("gross_margin_pct"))
            om_cur = _parse_optional_num(w_row.get("op_margin_pct"))
            om_prev = _parse_optional_num(prev_w.get("op_margin_pct"))
            if gm_cur is not None and gm_prev is not None and om_cur is not None and om_prev is not None:
                if gm_cur > gm_prev and om_cur > om_prev:
                    fund_score += 12.0
                elif om_cur > om_prev:
                    fund_score += 6.0

            fcf = _parse_optional_num(w_row.get("fcf_亿元"))
            ocf = _parse_optional_num(w_row.get("ocf_亿元"))
            capex = _parse_optional_num(w_row.get("capex_亿元"))
            ocf_to_ni = _parse_optional_num(w_row.get("ocf_to_ni_pct"))
            is_strategic_capex = (
                fcf is not None
                and fcf < 0
                and ocf is not None
                and ocf > 0
                and ocf_to_ni is not None
                and ocf_to_ni >= 90.0
                and capex is not None
                and abs(capex) >= 0.8 * ocf
                and (rev_yoy is not None and rev_yoy >= 15.0)
            )
            if is_strategic_capex or (fcf is not None and fcf > 0 and (ocf_to_ni or 0.0) >= 80.0):
                fund_score += 11.0
            elif ocf_to_ni is not None and ocf_to_ni >= 80.0:
                fund_score += 6.0
        except Exception:  # noqa: BLE001
            pass

        # 若 Sheets 尚無資料，改查本地 market_lake；仍缺者給予中性基準分消除冷啟動偏差
        if not has_chip_data or not has_fund_data:
            lake_chip, lake_rev_yoy = _load_lake_chip_and_rev_fallback(sid)
            if not has_chip_data:
                if lake_chip:
                    has_chip_data = True
                    t5 = lake_chip.get("trust_net_buy_5d_lots") or 0.0
                    i5 = lake_chip.get("three_inst_net_5d_lots") or 0.0
                    td1000 = lake_chip.get("tdcc_1000_lots_pct")
                    m_u = lake_chip.get("margin_utilization_pct")
                    if t5 >= 1000:
                        chip_score += 18.0
                    elif t5 >= 500:
                        chip_score += 12.0
                    elif t5 > 0:
                        chip_score += 6.0
                    if td1000 is not None and td1000 >= 70.0:
                        chip_score += 12.0
                    elif td1000 is not None and td1000 >= 50.0:
                        chip_score += 6.0
                    if m_u is not None and m_u < 6.0:
                        chip_score += 10.0
                    elif m_u is not None and m_u < 15.0:
                        chip_score += 5.0
                    elif i5 > 0:
                        chip_score += 4.0
                else:
                    chip_score = 16.0  # 中性基準分 (40% of 40)
            if not has_fund_data:
                if lake_rev_yoy is not None:
                    fund_score = 10.0 + (12.0 if lake_rev_yoy >= 30 else (8.0 if lake_rev_yoy >= 15 else (4.0 if lake_rev_yoy > 0 else 0.0)))
                else:
                    fund_score = 14.0  # 中性基準分 (40% of 35)

    penalty = -50.0 if build_hard_warnings(hard_metrics) else 0.0
    return round(tech_score + chip_score + fund_score + penalty, 2)


def prefilter_rebound_candidates(
    frame: pd.DataFrame,
    *,
    cache: object | None = None,
    analyzer: object | None = None,
    max_candidates: int = 12,
) -> tuple[pd.DataFrame, int]:
    """SASD v6.0 反彈菁英預篩：依技術(25)+籌碼(40)+基本面(35) 100分制排序，保留 Top max_candidates 檔。"""
    if frame is None or frame.empty:
        return frame.reset_index(drop=True) if frame is not None else pd.DataFrame(), 0

    ranked = frame.copy()
    ranked["_rebound_score"] = [
        _score_rebound_candidate(row, cache=cache, analyzer=analyzer)
        for row in ranked.to_dict("records")
    ]
    ranked = ranked.sort_values(
        ["_rebound_score", "potential_return_pct", "stock_id"],
        ascending=[False, False, True],
        kind="stable",
    )
    if len(ranked) <= max_candidates:
        return ranked.rename(columns={"_rebound_score": "rebound_prefilter_score"}).reset_index(drop=True), 0
    selected = ranked.head(max_candidates).rename(columns={"_rebound_score": "rebound_prefilter_score"})
    return selected.reset_index(drop=True), len(ranked) - len(selected)


# --------------------------------------------------------------------------- #
# Stage 2: dossiers
# --------------------------------------------------------------------------- #
def _parse_optional_num(value: object) -> float | None:
    try:
        if value is None or pd.isna(value) or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _num(value: object, digits: int = 2) -> str:
    try:
        if value is None or pd.isna(value):
            return "N/A"
        return f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return "N/A"


def _fmt_volume_line(row: Mapping[str, object]) -> str:
    vol = _num(row.get("vol_lots"), 0)
    ma5 = _num(row.get("vol_ma5_lots"), 0)
    ma20 = _num(row.get("vol_ma20_lots"), 0)
    status = str(row.get("vol_status", "") or "-").strip()
    if vol == "N/A":
        return "無成交量資料"
    return f"今日 {vol} 張｜5日均量 {ma5} 張｜20日均量 {ma20} 張｜狀態：{status}"


def build_dossier(index: int, row: Mapping[str, object], snapshot: str, summary: str) -> str:
    new_label = "🆕 是（新進榜）" if row.get("is_new") else "🔄 否（持續符合）"
    close_val = _parse_optional_num(row.get("close"))
    ma17_val = _parse_optional_num(row.get("MA17"))
    ma45_val = _parse_optional_num(row.get("MA45"))
    high_60d_val = _parse_optional_num(row.get("high_60d"))
    ma17_plus_12 = f"{ma17_val * 1.12:,.2f}" if ma17_val else "N/A"
    stop_minus_4 = f"{close_val * 0.96:,.2f}" if close_val else "N/A"

    tech_lines = [
        (
            f"  - 收盤價：{_num(row.get('close'))}｜3MA：{_num(row.get('MA3'))}｜17MA：{_num(row.get('MA17'))}"
            f"｜45MA：{_num(row.get('MA45'))}｜117MA：{_num(row.get('MA117'))}｜189MA：{_num(row.get('MA189'))}"
        )
    ]
    if row.get("support_ma") and high_60d_val is not None:
        tech_lines.append(
            f"  - 【型態 A：高點回跌回踩長均線反彈】近60日高點：{_num(row.get('high_60d'))}"
            f"｜回跌金額：{_num(row.get('drop_amount'))} 元（-{_num(row.get('drop_pct'))}%）"
            f"｜回踩支撐：{row.get('support_ma')}（{_num(row.get('support_price'))}，差距 {_num(row.get('support_gap_pct'))}%）"
            f"｜反彈至 17MA 目標：{_num(row.get('target_ma17'))}（空間 +{_num(row.get('potential_return_pct'))}%）"
            f"｜K線收盤強度：{_num(row.get('close_strength'))}"
        )
    else:
        tech_lines.append(
            f"  - 訊號類型：{row.get('signal', '')}（17MA 與 45MA 差距：{_num(row.get('gap_percent'))}%）"
            f"｜17MA 走勢：{row.get('ma17_trend', '')}"
        )
        tech_lines.append(
            f"  - 進榜狀態：{new_label}｜連續符合天數：{row.get('streak', 1)} 日｜動態：{row.get('daily_status', '')}"
        )

    tech_lines.append(f"  - 量能結構：{_fmt_volume_line(row)}")
    tax_badge = str(row.get("taxonomy_badge", "") or "").strip()
    val_regime = str(row.get("valuation_regime", "") or "").strip()
    if tax_badge:
        regime_suffix = f" ｜ ⚖️ 估值屬性：{val_regime}" if val_regime else ""
        tech_lines.insert(0, f"  - {tax_badge}{regime_suffix}")
    tech_lines.append(
        f"  - 法人測幅參考錨點：17MA={_num(ma17_val)}｜17MA正乖離極值(+12%)={ma17_plus_12}"
        f"｜45MA防守={_num(ma45_val)}｜收盤-4%停損={stop_minus_4}"
    )

    handoff_lines: list[str] = []
    try:
        s1_obj = json.loads(summary) if summary else {}
    except (json.JSONDecodeError, ValueError):
        s1_obj = {}
    if isinstance(s1_obj, Mapping) and isinstance(s1_obj.get("handoff_for_committee"), Mapping):
        hf = s1_obj["handoff_for_committee"]
        cat_t = str(hf.get("catalyst_timeline") or "").strip()
        val_b = str(hf.get("valuation_band_twd") or "").strip()
        flags = hf.get("red_flags_to_verify") or []
        if cat_t:
            handoff_lines.append(f"  - 催化劑時程：{cat_t}")
        if val_b:
            handoff_lines.append(f"  - 基本面估值帶：{val_b}")
        if isinstance(flags, list) and flags:
            handoff_lines.append("  - 交棒必查疑點：" + "；".join(str(x) for x in flags if str(x).strip()))

    parts = [
        f"### 【候選標的 #{index}】{row['stock_id']} {row.get('stock_name', '')}"
        f"（{row.get('market', '')}｜{row.get('industry_category', '')}）",
        "- [A. 均線訊號、位階動態與量能結構]",
        *tech_lines,
        "- [B. 核心量化財務與領先指標（系統自 Google Sheets 精確提取）]",
        snapshot,
        "- [C. 單股 AI 財報診斷與法說展望交叉驗證 (ai_summary_json)]",
        f"  {summary}",
    ]
    if handoff_lines:
        parts.extend(["- [C2. 基本面審計交棒重點摘要]", *handoff_lines])
    return "\n".join(parts)


def _supported_kwargs(fn: object, extra: Mapping[str, object]) -> dict[str, object]:
    """僅傳入目標函式簽章明確支援（或含 **kwargs）的選填參數，確保相容精簡版測試替身。"""
    import inspect

    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(extra)
    return {k: v for k, v in extra.items() if k in params}


async def analyze_candidates(
    frame: pd.DataFrame,
    cache: FundamentalCacheManager,
    analyzer: FundamentalAnalyzer,
    *,
    force_ai: bool,
    publish_all: bool,
    call_interval: float,
    use_vertex_batch: bool = False,
    batch_model: str | None = None,
    poll_interval: float = 60.0,
    timeout_seconds: float | None = None,
    target_date: date | None = None,
    stage1_task_type: str = "STAGE1_DIAGNOSIS",
    online_task_type: str = "STAGE1_GROUNDING",
    taxonomy_task_type: str = "TAXONOMY",
    stage1_master: bool = False,
    force_sync_cache: bool = False,
) -> tuple[dict[str, dict[str, object]], list[tuple[str, str]]]:
    """Sync + diagnose each candidate; one stock failing never aborts the batch.

    SASD v5.3.0: with ``use_vertex_batch`` the cache-miss stocks are packed into a single
    Vertex AI Batch job (Phase A prepare -> Phase B batch -> Phase C finalize).
    """
    if use_vertex_batch:
        return await _analyze_candidates_batch(
            frame,
            cache,
            analyzer,
            force_ai=force_ai,
            publish_all=publish_all,
            batch_model=batch_model,
            poll_interval=poll_interval,
            timeout_seconds=timeout_seconds,
            target_date=target_date,
            stage1_task_type=stage1_task_type,
            taxonomy_task_type=taxonomy_task_type,
            force_sync_cache=force_sync_cache,
        )
    results: dict[str, dict[str, object]] = {}
    failures: list[tuple[str, str]] = []
    total = len(frame)
    for position, row in enumerate(frame.itertuples(index=False), start=1):
        stock_id = str(row.stock_id)
        label = f"{stock_id} {getattr(row, 'stock_name', '')}"
        try:
            await asyncio.to_thread(cache.check_and_sync_stock, stock_id, force_sync_cache)
            report = await analyzer.run_full_diagnosis(
                stock_id,
                force_ai=force_ai,
                publish_war_room=publish_all,
                **_supported_kwargs(
                    analyzer.run_full_diagnosis,
                    {
                        "master": stage1_master,
                        "task_type": online_task_type,
                        "taxonomy_task_type": taxonomy_task_type,
                    },
                ),
            )
            snapshot = await asyncio.to_thread(
                analyzer.build_quant_snapshot,
                stock_id,
                close=_parse_optional_num(getattr(row, "close", None)),
            )
        except FundamentalCacheError as error:
            failures.append((stock_id, f"財報資料不足：{error}"))
            print(f"[{position}/{total}] {label} ✗ {error}")
            continue
        except Exception as error:  # noqa: BLE001
            failures.append((stock_id, f"分析失敗：{type(error).__name__}: {error}"))
            print(f"[{position}/{total}] {label} ✗ {type(error).__name__}: {error}")
            continue

        results[stock_id] = {
            "report": report,
            "snapshot": snapshot,
            "summary": report.summary_json or report.ai_text,
        }
        print(f"[{position}/{total}] {label} ✓ cached={report.cached}")
        if not report.cached and position < total and call_interval > 0:
            await asyncio.sleep(call_interval)  # stay under the free-tier RPM
    return results, failures


async def _analyze_candidates_batch(
    frame: pd.DataFrame,
    cache: FundamentalCacheManager,
    analyzer: FundamentalAnalyzer,
    *,
    force_ai: bool,
    publish_all: bool,
    batch_model: str | None,
    poll_interval: float,
    target_date: date | None,
    timeout_seconds: float | None = None,
    stage1_task_type: str = "STAGE1_DIAGNOSIS",
    taxonomy_task_type: str = "TAXONOMY",
    force_sync_cache: bool = False,
) -> tuple[dict[str, dict[str, object]], list[tuple[str, str]]]:
    results: dict[str, dict[str, object]] = {}
    failures: list[tuple[str, str]] = []
    pending_preps: dict[str, dict] = {}
    batch_prompts: dict[str, str] = {}
    closes: dict[str, float | None] = {}
    labels: dict[str, str] = {}
    total = len(frame)

    # Phase A: FinMind sync + cache check (only cache misses go into the batch JSONL)
    for position, row in enumerate(frame.itertuples(index=False), start=1):
        stock_id = str(row.stock_id)
        label = f"{stock_id} {getattr(row, 'stock_name', '')}"
        labels[stock_id] = label
        close = _parse_optional_num(getattr(row, "close", None))
        closes[stock_id] = close
        try:
            await asyncio.to_thread(cache.check_and_sync_stock, stock_id, force_sync_cache)
            prep = await analyzer.prepare_diagnosis_context(
                stock_id,
                force_ai=force_ai,
                publish_war_room=publish_all,
                **_supported_kwargs(
                    analyzer.prepare_diagnosis_context,
                    {"taxonomy_task_type": taxonomy_task_type},
                ),
            )
            if prep["cached"] is True:
                report = prep["report"]
                snapshot = await asyncio.to_thread(analyzer.build_quant_snapshot, stock_id, close=close)
                results[stock_id] = {
                    "report": report,
                    "snapshot": snapshot,
                    "summary": report.summary_json or report.ai_text,
                }
                print(f"[{position}/{total}] {label} ✓ cached=True")
            else:
                pending_preps[stock_id] = prep
                batch_prompts[stock_id] = prep["prompt"]
                print(f"[{position}/{total}] {label} → 納入 Vertex Batch")
        except FundamentalCacheError as error:
            failures.append((stock_id, f"財報資料不足：{error}"))
            print(f"[{position}/{total}] {label} ✗ {error}")
        except Exception as error:  # noqa: BLE001
            failures.append((stock_id, f"分析失敗：{type(error).__name__}: {error}"))
            print(f"[{position}/{total}] {label} ✗ {type(error).__name__}: {error}")

    # Phase B: submit one batch job and block-poll (skipped when everything was cached)
    batch_outputs: dict[str, object] = {}
    if batch_prompts:
        day = (target_date or date.today()).isoformat()
        try:
            batch_outputs = await run_vertex_batch_requests(
                batch_prompts,
                model=batch_model or get_vertex_batch_stage1_model(),
                job_prefix=f"stage1_diag_{day}",
                poll_interval_seconds=poll_interval,
                tag="stage1_batch",
                task_type=stage1_task_type,
                timeout_seconds=timeout_seconds,
            )
        except Exception as error:  # noqa: BLE001
            for stock_id in pending_preps:
                failures.append((stock_id, f"Vertex Batch 失敗：{type(error).__name__}: {error}"))
            print(f"[vertex-batch] Stage 1 批次失敗：{type(error).__name__}: {error}")
            pending_preps = {}

    # Phase C: finalize each stock; a single bad response only fails that stock
    for stock_id, prep in pending_preps.items():
        ai_meta = batch_outputs.get(stock_id)
        if ai_meta is None:
            failures.append((stock_id, "Vertex Batch 未回傳該股結果"))
            print(f"{labels[stock_id]} ✗ Vertex Batch 未回傳該股結果")
            continue
        try:
            report = await analyzer.finalize_diagnosis_from_ai(
                stock_id, prep, ai_meta, publish_war_room=publish_all
            )
            snapshot = await asyncio.to_thread(
                analyzer.build_quant_snapshot, stock_id, close=closes.get(stock_id)
            )
        except Exception as error:  # noqa: BLE001
            failures.append((stock_id, f"分析失敗：{type(error).__name__}: {error}"))
            print(f"{labels[stock_id]} ✗ {type(error).__name__}: {error}")
            continue
        results[stock_id] = {
            "report": report,
            "snapshot": snapshot,
            "summary": report.summary_json or report.ai_text,
        }
        print(f"{labels[stock_id]} ✓ cached=False (vertex-batch)")
    return results, failures


# --------------------------------------------------------------------------- #
# SASD v4.0 Stage 0 硬性攔截 / Stage 2 候選上限 / 同產業限額
# --------------------------------------------------------------------------- #
STAGE2_TRIM_THRESHOLD = 15  # 候選股 > 15 檔時才裁剪
STAGE2_MAX_CANDIDATES = 12  # 裁剪後交給 Stage 2 (ARGON) 的最大檔數
SECTOR_PICK_CAP = 2  # 同產業最多入選 top_picks 檔數
HARD_FILTER_TAG = "【Stage 0 硬性攔截】"


def hard_prefilter(
    frame: pd.DataFrame,
    metrics_lookup: Mapping[str, Mapping[str, object]],
) -> tuple[pd.DataFrame, list[dict[str, str]]]:
    """Stage 0 硬性排雷：`vol_lots < 300` 或 `(op_margin_pct < 0 且 contract_liab < 1.0 億)` 直接歸入 avoid。

    回傳 (保留的候選 frame, pre_filtered_avoid)。日量以 frame 的 `vol_lots` 為主，缺漏時改用 metrics_lookup；
    兩者皆無資料者不判定（不誤殺）。被攔截者不進入 Stage 2 Prompt。
    """
    if frame.empty:
        return frame.reset_index(drop=True), []
    kept_index: list[int] = []
    pre_filtered: list[dict[str, str]] = []
    for position, row in enumerate(frame.to_dict("records")):
        stock_id = str(row.get("stock_id", ""))
        metrics = dict(metrics_lookup.get(stock_id, {}))
        vol = _parse_optional_num(row.get("vol_lots"))
        if vol is not None:
            metrics["vol_lots"] = vol
        close_px = _parse_optional_num(row.get("close"))
        if close_px is not None and close_px > 0:
            metrics.setdefault("close", close_px)
            if vol is not None:
                metrics.setdefault("turnover_twd", vol * close_px * 1000.0)
        med_turn_yi = _parse_optional_num(row.get("med_turnover_20d_yi"))
        if med_turn_yi is not None and med_turn_yi > 0:
            metrics.setdefault("med_turnover_20d_yi", med_turn_yi)
        warnings = build_hard_warnings(metrics)
        if warnings:
            pre_filtered.append({"stock_id": stock_id, "reason": HARD_FILTER_TAG + "；".join(warnings)})
        else:
            kept_index.append(position)
    return frame.iloc[kept_index].reset_index(drop=True), pre_filtered


def _stage1_score(results: Mapping[str, Mapping[str, object]], stock_id: str) -> float:
    try:
        parsed = json.loads(str(results.get(stock_id, {}).get("summary", "")))
        return float(parsed.get("score", 0)) if isinstance(parsed, dict) else 0.0
    except (json.JSONDecodeError, ValueError, TypeError):
        return 0.0


def _volume_ratio_from_row(row: Mapping[str, object]) -> float | None:
    """Try to parse volume ratio (today / 20MA) from vol_status like "... (4.52x...)"."""
    text = str(row.get("vol_status") or "").strip()
    if not text:
        return None
    match = re.search(r"\((\d+(?:\.\d+)?)x", text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _is_overheated_candidate(row: Mapping[str, object]) -> bool:
    """Stage 2 前置 Python 排雷：天量過熱或已超漲逼近 17MA+12%。

    規則（與 Stage 1 & Stage 2 Prompt 統一門檻）：
    - 量比 > 4.0x（天量過熱）
    - 或 收盤價 > 17MA * 1.12（短線超漲）

    缺資料者不判定（避免誤殺）。
    """

    ratio = _volume_ratio_from_row(row)
    close_val = _parse_optional_num(row.get("close"))
    ma17_val = _parse_optional_num(row.get("MA17"))

    if ratio is not None and ratio > 4.0:
        return True
    if close_val is not None and ma17_val is not None and ma17_val > 0 and close_val > ma17_val * 1.12:
        return True
    return False


def _stage2_rank_score(row: Mapping[str, object], results: Mapping[str, Mapping[str, object]]) -> float:
    base = _stage1_score(results, str(row.get("stock_id", "")))
    penalty = 20.0 if _is_overheated_candidate(row) else 0.0
    return base - penalty


def _effective_sector_key(row: Mapping[str, object]) -> str:
    """優先回傳標準產業碼 canonical_sector_key（或由 sub_industry 歸一化），若無才退回官方 industry_category。"""
    from taxonomy_service import normalize_canonical_sector

    canon = str(row.get("canonical_sector_key") or "").strip()
    if canon:
        return canon
    sub = str(row.get("sub_industry") or "").strip()
    ind = str(row.get("industry_category") or "").strip()
    sid = str(row.get("stock_id") or "").strip()
    if sub or ind:
        return normalize_canonical_sector(sub, ind, stock_id=sid)
    return f"__NO_SECTOR__:{row.get('stock_id')}"


def limit_stage2_candidates(
    frame: pd.DataFrame,
    results: Mapping[str, Mapping[str, object]],
    *,
    threshold: int = STAGE2_TRIM_THRESHOLD,
    keep: int = STAGE2_MAX_CANDIDATES,
) -> pd.DataFrame:
    """候選股 > threshold 檔時，以 Python 排序後保留前 keep 檔。

    改良點（SASD v4.0）：
    1) 不只看 Stage 1 score：天量過熱(>4.5x) 或 已超漲(>17MA+12%) 先扣 20 分。
    2) 決賽名單產業多元：同產業最多取 3 檔進入 Stage 2 Prompt。

    同分維持原順序；缺資料者不判定（避免誤殺）。
    """

    if len(frame) <= threshold:
        return frame

    # 以 sub_industry（細分次產業，缺值退回 industry_category）做 3 檔上限；缺資料者視為獨立類別。
    rows = frame.to_dict("records")
    ranked_rows = [
        (i, row, _stage2_rank_score(row, results)) for i, row in enumerate(rows)
    ]
    ranked_rows.sort(key=lambda t: (-t[2], t[0]))

    picked_positions: list[int] = []
    sector_counts: dict[str, int] = {}
    for position, row, _score in ranked_rows:
        sector = _effective_sector_key(row)
        if sector_counts.get(sector, 0) >= 3:
            continue
        sector_counts[sector] = sector_counts.get(sector, 0) + 1
        picked_positions.append(position)
        if len(picked_positions) >= keep:
            break

    # 依挑選順序（已按 rank score 高→低）輸出，讓較高勝率候選優先進入 Stage 2 Prompt。
    return frame.iloc[picked_positions].reset_index(drop=True)


def resolve_effective_total_exposure_pct(
    cio_total_exposure_pct: float | int | None,
    market_regime: Mapping[str, Any] | None,
    market_light: str = "",
) -> tuple[int, str]:
    """Clamp the CIO's self-declared total exposure to the system light×margin cap.

    Returns `(effective_pct, note)`; `note` is non-empty only when the CIO number was lowered
    (or missing and replaced by the system cap).
    """
    from ai_committee_schemas import regime_exposure_caps

    regime_src: Mapping[str, Any] = dict(market_regime or {})
    if market_light and not regime_src.get("light"):
        regime_src = {**regime_src, "light": market_light}
    caps = regime_exposure_caps(regime_src)
    sys_cap = int(round(caps["total_cap_pct"]))
    cio_val = _parse_optional_num(cio_total_exposure_pct)
    if cio_val is None:
        return sys_cap, f"首席投資長未填總曝險，採系統燈號上限 {sys_cap}%"
    cio_int = max(0, int(round(float(cio_val))))
    if cio_int > sys_cap:
        return sys_cap, f"首席投資長總曝險 {cio_int}% 超過系統燈號上限 {sys_cap}%，已調降為 {sys_cap}%"
    return cio_int, ""


def enforce_cio_portfolio_constraints(
    top_picks: list[dict],
    audit_records: dict[str, dict[str, object]],
    *,
    recommended_total_exposure_pct: float | int | None,
    market_light: str,
    taxonomy_records: Mapping[str, Mapping[str, Any]] | None = None,
    enforce_sector_weight_cap: bool = True,
) -> list[dict]:
    """CIO 終審後組合層風險總控：
    1) 依標準產業碼 (canonical_sector_key) 控管單一產業合併曝險上限（紅燈 15%、黃燈 30%、綠燈 50%）；
       當 `enforce_sector_weight_cap=False`（自選多股同業比較模式）時，不強制歸零權重，僅附加集中度軟提醒。
    2) 鎖定單層主動波段資金池口徑：確保所有標的權重加總 <= recommended_total_exposure_pct
       （呼叫端須先以 `resolve_effective_total_exposure_pct()` 與系統燈號上限取小）。
    """
    if not top_picks:
        return top_picks
    from ai_committee_schemas import regime_exposure_caps
    from taxonomy_service import _parse_str_list, normalize_canonical_sector

    sector_cap = int(round(regime_exposure_caps(str(market_light or ""))["sector_cap_pct"]))

    def _get_w(p: Mapping[str, Any]) -> float:
        aud = p.get("audit") if isinstance(p.get("audit"), Mapping) else {}
        return float(_parse_optional_num(aud.get("Allocation_Weight_Pct")) or 0.0)

    def _set_w(p: dict, new_w: int, note: str) -> None:
        sid = str(p.get("stock_id") or "")
        aud = p.get("audit")
        if isinstance(aud, dict):
            aud["Allocation_Weight_Pct"] = new_w
            gnotes = list(aud.get("Guard_Notes") or [])
            if note:
                gnotes.append(note)
            aud["Guard_Notes"] = gnotes
            if new_w <= 0 and str(aud.get("Execution_Tactic") or "") != "WAIT_OBSERVE":
                aud["Execution_Tactic"] = "WAIT_OBSERVE"
                aud["Ideal_Buy_Or_Ref"] = f"🛡️ 組合風控降載觀望（權重 0%）"
        if sid in audit_records and isinstance(audit_records[sid], dict):
            audit_records[sid]["Allocation_Weight_Pct"] = new_w
            if new_w <= 0 and str(audit_records[sid].get("Execution_Tactic") or "") != "WAIT_OBSERVE":
                audit_records[sid]["Execution_Tactic"] = "WAIT_OBSERVE"
                audit_records[sid]["Ideal_Buy_Or_Ref"] = f"🛡️ 組合風控降載觀望（權重 0%）"
            if note:
                g2 = list(audit_records[sid].get("Guard_Notes") or [])
                if note not in g2:
                    g2.append(note)
                audit_records[sid]["Guard_Notes"] = g2
        entry_str = str(p.get("entry_zone_and_trigger") or "")
        if "資金權重 " in entry_str:
            p["entry_zone_and_trigger"] = re.sub(r"資金權重\s+[0-9.]+%", f"資金權重 {new_w}%", entry_str, count=1)

    # 1) 同標準產業合併曝險上限
    sector_used: dict[str, int] = {}
    for p in top_picks:
        w_cur = int(round(_get_w(p)))
        if w_cur <= 0:
            continue
        sid = str(p.get("stock_id") or "")
        tax_rec = (taxonomy_records or {}).get(sid) or {}
        canon = str(tax_rec.get("canonical_sector_key") or "").strip() or normalize_canonical_sector(
            str(p.get("sector") or tax_rec.get("sub_industry") or ""),
            str(tax_rec.get("official_industry") or ""),
            stock_id=sid,
            ic_chain_tags=_parse_str_list(tax_rec.get("ic_chain_tags")) or None,
        )
        used = sector_used.get(canon, 0)
        rem = max(0, sector_cap - used)
        if w_cur > rem:
            if enforce_sector_weight_cap:
                _set_w(p, rem, f"同標準產業({canon})曝險上限 {sector_cap}%，權重由 {w_cur}% 降載至 {rem}%")
                w_cur = rem
            else:
                soft_note = f"同產業({canon})多檔比較中，實戰合併配置建議不高於 {sector_cap}%"
                aud = p.get("audit")
                if isinstance(aud, dict):
                    gnotes = list(aud.get("Guard_Notes") or [])
                    if soft_note not in gnotes:
                        gnotes.append(soft_note)
                    aud["Guard_Notes"] = gnotes
                if sid in audit_records and isinstance(audit_records[sid], dict):
                    g2 = list(audit_records[sid].get("Guard_Notes") or [])
                    if soft_note not in g2:
                        g2.append(soft_note)
                    audit_records[sid]["Guard_Notes"] = g2
        sector_used[canon] = used + w_cur

    # 2) 總曝險不超過 recommended_total_exposure_pct（單層口徑不變量）
    if recommended_total_exposure_pct is not None:
        cap_total = max(0, int(round(float(recommended_total_exposure_pct))))
        total_w = sum(int(round(_get_w(p))) for p in top_picks)
        if total_w > cap_total:
            if cap_total == 0:
                for p in top_picks:
                    w_cur = int(round(_get_w(p)))
                    if w_cur > 0:
                        _set_w(p, 0, f"總曝險上限 {cap_total}%，權重由 {w_cur}% 歸零")
            else:
                # 優先保留高排名標的，從尾端依序縮減至總和 <= cap_total
                excess = total_w - cap_total
                for p in reversed(top_picks):
                    if excess <= 0:
                        break
                    w_cur = int(round(_get_w(p)))
                    if w_cur <= 0:
                        continue
                    cut = min(w_cur, excess)
                    new_w = w_cur - cut
                    _set_w(p, new_w, f"總曝險上限 {cap_total}%（單層總資金池口徑），權重由 {w_cur}% 調降為 {new_w}%")
                    excess -= cut
    return top_picks


def enforce_sector_cap(
    decision: dict,
    frame: pd.DataFrame,
    *,
    cap: int = SECTOR_PICK_CAP,
) -> dict:
    """同產業 top_picks 最多 cap 檔；超額者（依 rank 後者）移入 watchlist 並重排 rank。"""
    from taxonomy_service import normalize_canonical_sector

    industries = {
        str(r.get("stock_id")): _effective_sector_key(r)
        for r in frame.to_dict("records")
    }
    counts: dict[str, int] = {}
    kept: list[dict] = []
    demoted: list[dict] = []
    for pick in decision.get("top_picks", []):
        raw_sec = str(pick.get("sector", "") or "").strip()
        sector = industries.get(pick["stock_id"]) or (
            normalize_canonical_sector(raw_sec, stock_id=str(pick["stock_id"])) if raw_sec else str(pick["stock_id"])
        )
        if counts.get(sector, 0) >= cap:
            demoted.append(
                {
                    "stock_id": pick["stock_id"],
                    "reason": f"同產業名額限制（{sector} 已入選 {cap} 檔），移入觀察；待拉回或名額釋出再評估。",
                }
            )
            continue
        counts[sector] = counts.get(sector, 0) + 1
        kept.append(pick)
    for rank, pick in enumerate(kept, start=1):
        pick["rank"] = rank
    decision["top_picks"] = kept
    decision["watchlist"] = [*decision.get("watchlist", []), *demoted]
    return decision


def merge_pre_filtered_avoid(decision: dict, pre_filtered_avoid: list[dict[str, str]]) -> dict:
    """把 Stage 0 攔截名單併回最終 avoid（置於前段；AI 已列入其他分類者不重複）。"""
    taken = {i["stock_id"] for i in decision.get("top_picks", [])} | {
        i["stock_id"] for i in decision.get("watchlist", [])
    }
    existing = {i["stock_id"] for i in decision.get("avoid", [])}
    merged = [i for i in pre_filtered_avoid if i["stock_id"] not in taken and i["stock_id"] not in existing]
    decision["avoid"] = [*merged, *decision.get("avoid", [])]
    return decision


# --------------------------------------------------------------------------- #
# SASD v5.4.0 Phase 1：AI 紅藍軍審計（Pass 1）與庫存曝險耦合
# --------------------------------------------------------------------------- #
AUDIT_NEWS_MAX_ITEMS = 3
NO_PICK_MESSAGE = "今日無符合高勝率標準之標的，建議空手觀望"


def _exposure_field(exposure: object, name: str, default: object = None) -> object:
    if exposure is None:
        return default
    if isinstance(exposure, Mapping):
        return exposure.get(name, default)
    return getattr(exposure, name, default)


def format_swap_banner(exposure: object) -> str:
    holding = _exposure_field(exposure, "max_corr_holding_id") or _exposure_field(
        exposure, "weakest_holding_to_swap"
    )
    return f"🔄 僅限換股（需先減碼現有共伴持股：{holding or '同題材庫存'}）"


def _extract_json_text(raw: str) -> str:
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, flags=re.DOTALL)
    if fenced:
        return fenced.group(1)
    start, end = raw.find("{"), raw.rfind("}")
    return raw[start : end + 1] if start != -1 and end > start else raw


def _filter_recent_rss_news(
    raw_news: list[Mapping[str, object]],
    stock_prices: pd.DataFrame | None,
    *,
    trading_days: int = 5,
    target_date: date | None = None,
) -> list[dict[str, object]]:
    """過濾保留近 5 個交易日內的即時 RSS 新聞（若無日期或無法解析則保留以維持相容）。"""
    if not raw_news:
        return []
    from datetime import timedelta
    from email.utils import parsedate_to_datetime

    cutoff: date | None = None
    if stock_prices is not None and not stock_prices.empty and "date" in stock_prices.columns:
        parsed_dates: list[date] = []
        for raw_dt in stock_prices["date"].dropna().astype(str).unique():
            try:
                parsed_dates.append(date.fromisoformat(raw_dt[:10]))
            except ValueError:
                continue
        if parsed_dates:
            parsed_dates.sort()
            idx = max(0, len(parsed_dates) - max(1, trading_days))
            cutoff = parsed_dates[idx]
    if cutoff is None and target_date is not None:
        cutoff = target_date - timedelta(days=9)
    if cutoff is None:
        return [dict(it) for it in raw_news]

    filtered: list[dict[str, object]] = []
    for it in raw_news:
        pub_raw = str(it.get("pubDate") or it.get("pub_date") or "").strip()
        if not pub_raw:
            filtered.append(dict(it))
            continue
        pub_d: date | None = None
        try:
            pub_d = parsedate_to_datetime(pub_raw).date()
        except Exception:  # noqa: BLE001
            try:
                pub_d = date.fromisoformat(pub_raw[:10])
            except ValueError:
                pub_d = None
        if pub_d is None or pub_d >= cutoff:
            filtered.append(dict(it))
    return filtered


def _resolve_audit_db_path(config: Mapping[str, object], output_root: Path) -> Path:
    raw = str(config.get("signal_audit_db_path", "data/signal_audit.db") or "data/signal_audit.db").strip()
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate
    if str(output_root) and output_root != Path("finmind_reports") and raw == "data/signal_audit.db":
        return output_root / ".state" / "signal_audit.db"
    return _ROOT / candidate


def _taxonomy_sector_resolver(config: Mapping[str, object]):
    try:
        from taxonomy_service import TaxonomyService

        service = TaxonomyService(
            cache_path=Path(str(config.get("taxonomy_cache_path", "finmind_reports/.state/stock_taxonomy.json"))),
            ttl_days=int(config.get("taxonomy_ttl_days", 90)),
            sheet_tab_name=str(config.get("taxonomy_gsheet_tab_name", "08_Stock_Taxonomy")),
        )
        service.load()

        def resolve(stock_id: str) -> str:
            record = service.get_cached(str(stock_id)) or {}
            return str(record.get("sub_industry") or "").strip()

        return resolve
    except Exception as error:  # noqa: BLE001
        print(f"[warn] 無法載入細分產業知識庫，庫存同產業比對將略過：{error}")
        return None


def _load_prices_for_audit(daily_dir: Path, target_date: date) -> pd.DataFrame | None:
    path = daily_dir / f"{target_date.isoformat()}_prices.csv"
    if not path.is_file():
        found = sorted(daily_dir.glob("*_prices.csv"))
        if not found:
            return None
        path = found[-1]
    frame = pd.read_csv(path, dtype={"stock_id": str})
    frame["stock_id"] = frame["stock_id"].astype(str).str.strip()
    return frame


def format_audit_lines(pick: Mapping[str, object]) -> list[str]:
    from ai_committee_schemas import PLAYBOOK_LABELS

    audit = pick.get("audit")
    if not isinstance(audit, Mapping):
        return []
    pb_code = str(audit.get("Execution_Playbook") or audit.get("Execution_Tactic") or "")
    pb_label = PLAYBOOK_LABELS.get(pb_code, pb_code)
    lines = [
        f"審計：{audit.get('Audit_Grade')}｜劇本：{pb_label}"
        + (
            f"｜建議資金權重 {audit.get('Allocation_Weight_Pct')}%"
            if audit.get("Allocation_Weight_Pct") not in (None, "")
            else f"｜風報比 {audit.get('Deterministic_RR')}"
        )
        + f"｜追價上限 {audit.get('Chase_Limit_Price')}"
        + f"｜建倉參考 {audit.get('Ideal_Buy_Or_Ref')}"
    ]
    t1 = str(audit.get("Tier1_Entry_Plan") or "").strip()
    t2 = str(audit.get("Tier2_Entry_Plan") or "").strip()
    t3 = str(audit.get("Tier3_Entry_Plan") or "").strip()
    if t1 or t2 or t3:
        if t1:
            lines.append(f"🎯 {t1}")
        if t2:
            lines.append(f"🛡️ {t2}")
        if t3:
            lines.append(f"💎 {t3}")
    if audit.get("Committee_Debate_Summary"):
        lines.append(f"🗣️ 投委會辯證：{audit['Committee_Debate_Summary']}")
    if audit.get("Bear_Case_Warning"):
        lines.append(f"頭號風險：{audit['Bear_Case_Warning']}")
    triggers = audit.get("Invalidation_Triggers") or []
    if triggers:
        lines.append("失效砍倉：" + "；".join(str(t) for t in triggers))
    return lines


# --------------------------------------------------------------------------- #
# SASD v7.0：4-Agent 投委會（Agent 1 審計 ➔ Agent 2 研究 ➔ Agent 3 紅軍 ➔ Agent 4 CIO）
# --------------------------------------------------------------------------- #
_QUALITY_LENS_TREND = (
    "1. 【順勢強勢股視角 — 成長動能真實性驗證】：本批候選股處於均線多頭排列，請優先檢驗股價轉強背後是否有『實質本業三率擴張、前瞻 EPS 爆發與訂單能見度』支撐，剔除無業績支撐之純題材炒作股。\n"
    "2. 【選股與擇時解耦】：勿因短線正乖離偏大或大盤紅黃燈誤殺頂級好公司，請選出基本面與產業催化最紮實之標的，並明確寫出 `assumptions_for_red_team` 交棒給下一棒獨立紅軍風控官與首席投資長（CIO）決定最適合的作戰劇本！"
)

_QUALITY_LENS_REBOUND = (
    "1. 【型態 A 長均線反彈視角 — 急跌賣壓歸因（錯殺 vs 基本面崩壞）】：本批候選股已通過長均線回檔篩選，從高點急跌 10~30% 回踩長均線（`117MA / 189MA` 機構支撐牆），請優先辨識是否為『大盤系統性修正或外資短線提款造成之流動性錯殺（且投信或千張大戶逆勢鎖碼）』，剔除掉單或毛利崩跌之價值陷阱。\n"
    "2. 【豁免 17MA 下彎與戰略擴產負 FCF】：回踩長均線之反彈股 17MA 必為下彎，且高成長股投入 CapEx 擴產（`STRATEGIC_CAPEX_EXPANSION`）屬良性資本支出，請選出基本面最硬的錯殺真龍頭，交棒給獨立紅軍風控官與首席投資長（CIO）決定右腳卡位或分批低接劇本！"
)

_QUALITY_LENS_CUSTOM = (
    "1. 【自選標的全面健診與跨股比較視角】：本批為使用者主動指定之研究標的，未必已通過均線多頭排列或長均線反彈篩選（可能處於強勢上攻、區間整理、高檔回檔或空頭走弱格局）。請依各股實際均線位階、量價籌碼與財報基本面客觀評價，切勿預設其皆為多頭起漲股。\n"
    "2. 【橫向排序與實戰價值】：多股比較時請在 `cross_stock_pk_reasoning` 明確指出各股在獲利成長、估值安全邊際、籌碼底氣與技術位階的優劣差異與優先序；對基本面紮實且值得進場評估之標的送入 `quality_picks` 交由獨立紅軍風控官與首席投資長（CIO）定出作戰劇本，對體質弱或風險顯著者如實歸入 `watchlist` 或 `avoid` 並說明原因。"
)


def parse_quality_selection_json(raw: str, valid_ids: set[str], max_top: int) -> dict | None:
    """解析 AI #2 (`quality_selection`) 回傳之結構化 JSON。"""
    text = _extract_json_text((raw or "").strip())
    data: dict | None = None
    try:
        loaded = json.loads(text)
        if isinstance(loaded, dict):
            data = loaded
    except json.JSONDecodeError:
        repaired = re.sub(r",(\s*[\]}])", r"\1", text)
        try:
            loaded = json.loads(repaired)
            if isinstance(loaded, dict):
                data = loaded
        except json.JSONDecodeError:
            data = None
    if data is None:
        return None

    seen: set[str] = set()
    qp_candidates: list[tuple[float | None, float, int, dict]] = []
    raw_qp = data.get("quality_picks") if isinstance(data.get("quality_picks"), list) else data.get("top_picks", [])
    if isinstance(raw_qp, list):
        for orig_idx, item in enumerate(raw_qp):
            if not isinstance(item, dict):
                continue
            sid = str(item.get("stock_id", "")).strip()
            if not sid or sid not in valid_ids or sid in seen:
                continue
            seen.add(sid)
            ai_rank = _parse_optional_num(item.get("rank"))
            explicit_rank = float(ai_rank) if (ai_rank is not None and ai_rank > 0) else None
            raw_qscore = _parse_optional_num(item.get("quality_score"))
            if raw_qscore is None:
                raw_qscore = _parse_optional_num(item.get("score"))
            qscore_val = float(raw_qscore) if raw_qscore is not None else 80.0
            qp_candidates.append(
                (
                    explicit_rank,
                    qscore_val,
                    orig_idx,
                    {
                        "rank": orig_idx + 1,
                        "stock_id": sid,
                        "stock_name": str(item.get("stock_name", "")).strip(),
                        "sector": str(item.get("sector", "")).strip(),
                        "bear_case_and_rebuttal": str(item.get("bear_case_and_rebuttal") or "").strip(),
                        "quality_score": raw_qscore if raw_qscore is not None else 80,
                        "quality_grade": str(item.get("quality_grade") or "S_TIER_CORE").strip(),
                        "outlook_verdict": str(item.get("outlook_verdict") or "高度可信").strip(),
                        "fundamental_moat_and_catalysts": str(
                            item.get("fundamental_moat_and_catalysts") or item.get("bull_thesis") or ""
                        ).strip(),
                        "chip_and_institutional_backing": str(
                            item.get("chip_and_institutional_backing") or ""
                        ).strip(),
                        "assumptions_for_red_team": [
                            str(a).strip()
                            for a in (item.get("assumptions_for_red_team") or [])
                            if str(a).strip()
                        ]
                        if isinstance(item.get("assumptions_for_red_team"), list)
                        else [],
                        "fundamental_invalidation": str(
                            item.get("fundamental_invalidation") or item.get("bear_case_and_invalidation") or ""
                        ).strip(),
                    },
                )
            )
    has_explicit_rank = any(t[0] is not None for t in qp_candidates)
    if has_explicit_rank:
        qp_candidates.sort(key=lambda t: (t[0] if t[0] is not None else float(10_000 + t[2]), -t[1], t[2]))
    else:
        qp_candidates.sort(key=lambda t: (-t[1], t[2]))
    qp_out: list[dict] = []
    for _, _, _, entry in qp_candidates[:max_top]:
        entry["rank"] = len(qp_out) + 1
        qp_out.append(entry)

    def _clean_sub(items_obj: object) -> list[dict]:
        out_list: list[dict] = []
        if not isinstance(items_obj, list):
            return out_list
        for it in items_obj:
            if not isinstance(it, dict):
                continue
            sid = str(it.get("stock_id", "")).strip()
            if not sid or sid not in valid_ids or sid in seen:
                continue
            seen.add(sid)
            out_list.append(
                {
                    "stock_id": sid,
                    "stock_name": str(it.get("stock_name", "")).strip(),
                    "reason": str(it.get("reason", "")).strip(),
                }
            )
        return out_list

    return {
        "cross_stock_pk_reasoning": str(data.get("cross_stock_pk_reasoning") or "").strip(),
        "selection_summary": str(data.get("selection_summary") or data.get("market_comment") or "").strip(),
        "quality_picks": qp_out,
        "watchlist": _clean_sub(data.get("watchlist")),
        "avoid": _clean_sub(data.get("avoid")),
    }


async def run_quality_selection(
    dossiers: list[str],
    *,
    max_top: int,
    model: str | None = None,
    selection_mode: str = "trend",
    market_regime: Mapping[str, object] | None = None,
    use_vertex_batch: bool = True,
    poll_interval: float = DEFAULT_BATCH_POLL_SECONDS,
    timeout_seconds: float | None = None,
    task_type: str = "AI_PICK_QUALITY_SELECT",
) -> object:
    """SASD v7.0 Agent 2：跨股產業研究總監（原生 response_schema + 大盤摘要感知）。"""
    from ai_committee_schemas import QualitySelectionResponse

    mode_norm = (selection_mode or "").strip().lower()
    if mode_norm == "rebound":
        lens = _QUALITY_LENS_REBOUND
    elif mode_norm == "custom":
        lens = _QUALITY_LENS_CUSTOM
    else:
        lens = _QUALITY_LENS_TREND
    regime_brief = (
        str(market_regime.get("summary") or market_regime.get("light") or "🟡黃燈（無詳細大盤摘要）")
        if isinstance(market_regime, Mapping)
        else "🟡黃燈（無詳細大盤摘要）"
    )
    structure_snippet = (
        str(market_regime.get("structure_summary_block") or "").strip()
        if isinstance(market_regime, Mapping)
        else ""
    )
    if structure_snippet and structure_snippet not in regime_brief:
        regime_brief = f"{regime_brief}\n{structure_snippet}"
    prompt = (
        PROMPT_TEMPLATES["quality_selection"]
        .replace("{max_top}", str(max_top))
        .replace("{MODE_SPECIFIC_LENS}", lens)
        .replace("{MARKET_REGIME_BRIEF}", regime_brief)
        + "\n\n==================================================\n"
        + f"【今日候選基本面與籌碼資料卡（共 {len(dossiers)} 檔）】\n\n"
        + "\n\n".join(dossiers)
    )
    resolved_model = model or (get_vertex_batch_stage2_model() if use_vertex_batch else get_vertex_stage2_model())
    agent2_thinking = (os.getenv("AI_AGENT2_THINKING_LEVEL") or "").strip().upper() or None
    if use_vertex_batch:
        batch_kwargs: dict[str, object] = {
            "model": resolved_model,
            "job_prefix": "stage2_quality_select",
            "poll_interval_seconds": poll_interval,
            "tag": "quality_select_batch",
            "task_type": task_type,
            "stock_ids": {"QUALITY_SELECT_STAGE2": "PORTFOLIO"},
            "timeout_seconds": timeout_seconds,
            "response_schema": QualitySelectionResponse,
        }
        if agent2_thinking:
            batch_kwargs["thinking_level"] = agent2_thinking
        batch_res = await run_vertex_batch_requests(
            {"QUALITY_SELECT_STAGE2": prompt},
            **_supported_kwargs(run_vertex_batch_requests, batch_kwargs),
        )
        meta = batch_res.get("QUALITY_SELECT_STAGE2")
        if meta is None:
            raise RuntimeError("Vertex Batch 未回傳 AI #2 績優股選拔結果")
        return meta
    online_kwargs: dict[str, object] = {
        "model": resolved_model,
        "tag": "quality_select",
        "task_type": task_type,
        "stock_id": "PORTFOLIO",
        "custom_id": f"{task_type}_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
        "blocking_bq_log": True,
        "response_schema": QualitySelectionResponse,
    }
    if agent2_thinking:
        online_kwargs["thinking_level"] = agent2_thinking
    return await ask_vertex_ai_with_meta(
        prompt,
        **_supported_kwargs(ask_vertex_ai_with_meta, online_kwargs),
    )


def parse_red_team_challenge_json(raw: str, valid_ids: set[str]) -> dict[str, Any] | None:
    """解析 SASD v7.0 Agent 3 獨立紅軍風控官回傳之結構化 JSON。"""
    text = _extract_json_text((raw or "").strip())
    data: dict | None = None
    try:
        loaded = json.loads(text)
        if isinstance(loaded, dict):
            data = loaded
    except json.JSONDecodeError:
        repaired = re.sub(r",(\s*[\]}])", r"\1", text)
        try:
            loaded = json.loads(repaired)
            if isinstance(loaded, dict):
                data = loaded
        except json.JSONDecodeError:
            data = None
    if data is None:
        return None
    by_sid: dict[str, dict[str, Any]] = {}
    for it in data.get("stock_challenges") or []:
        if not isinstance(it, dict):
            continue
        sid = str(it.get("stock_id") or "").strip()
        if not sid or (valid_ids and sid not in valid_ids) or sid in by_sid:
            continue
        by_sid[sid] = {
            "stock_id": sid,
            "stock_name": str(it.get("stock_name") or "").strip(),
            "assumption_stress_test": str(it.get("assumption_stress_test") or "").strip(),
            "key_objections": [str(x).strip() for x in (it.get("key_objections") or []) if str(x).strip()]
            if isinstance(it.get("key_objections"), list)
            else [],
            "timing_and_unfilled_diagnosis": str(it.get("timing_and_unfilled_diagnosis") or "").strip(),
            "timing_regime": str(it.get("timing_regime") or "").strip(),
            "recommended_playbook_challenge": str(it.get("recommended_playbook_challenge") or "").strip(),
            "kill_switch_severity": str(it.get("kill_switch_severity") or "MEDIUM").strip().upper(),
        }
    return {
        "macro_risk_assessment": str(data.get("macro_risk_assessment") or "").strip(),
        "by_sid": by_sid,
    }


def should_inject_audit_calibration_memo(config: Mapping[str, object] | None = None) -> bool:
    """Return True only when explicitly opted in via env or scanner config.

    Historical signal audit stats are intended for the user's own post-mortem review
    and are NOT injected into AI prompts by default.
    """
    raw_env = os.getenv("AI_INJECT_AUDIT_CALIBRATION_MEMO")
    if raw_env is not None and raw_env.strip() != "":
        val = raw_env.strip().lower()
        if val in ("1", "true", "yes", "on"):
            return True
        if val in ("0", "false", "no", "off"):
            return False
    if isinstance(config, Mapping) and "ai_inject_audit_calibration_memo" in config:
        return bool(config.get("ai_inject_audit_calibration_memo"))
    return False


async def run_red_team_challenge(
    strategic_blocks: list[str],
    *,
    cross_stock_pk_reasoning: str = "",
    market_regime: Mapping[str, object] | None = None,
    macro_block: str = "",
    market_daily_block: str = "",
    calibration_memo: str = "",
    selection_mode: str = "trend",
    use_vertex_batch: bool = True,
    poll_interval: float = DEFAULT_BATCH_POLL_SECONDS,
    task_type: str = "AI_PICK_RED_TEAM",
) -> object | None:
    """SASD v7.0 Agent 3：獨立紅軍風控與節奏質疑官（方案 A2 預設走 AI_MODEL_MID Batch 50% off，30分逾時降級 Online）。"""
    from ai_committee_schemas import RedTeamChallengeResponse

    mode = (os.getenv("AI_RED_TEAM_MODE") or "batch").strip().lower()
    if mode in ("off", "false", "0", "disabled"):
        return None

    market_light_str = (
        str(market_regime.get("summary") or market_regime.get("light") or "🟡黃燈")
        if market_regime
        else "🟡黃燈"
    )
    cn_nums = ("一", "二", "三", "四", "五", "六")
    sec_idx = 0

    def _next_sec(title: str) -> str:
        nonlocal sec_idx
        label = cn_nums[sec_idx] if sec_idx < len(cn_nums) else str(sec_idx + 1)
        sec_idx += 1
        return f"【{label}、{title}】"

    prompt_parts = [
        PROMPT_TEMPLATES["red_team_challenge"],
        "\n==================================================",
        _next_sec("台股大盤結構與大盤融資背景（純台股盤後結構藍圖；隔夜美股由次日盤前終審）"),
        f"- 大盤即時狀態：{market_light_str}",
        macro_block.strip() if macro_block and macro_block.strip() else "",
        market_daily_block.strip() or "",
    ]
    if calibration_memo.strip():
        prompt_parts.extend(
            [
                "\n==================================================",
                _next_sec("近 30 日實戰結算校準備忘錄（歷史結算回饋）"),
                calibration_memo.strip(),
            ]
        )
    if cross_stock_pk_reasoning.strip():
        prompt_parts.extend(
            [
                "\n==================================================",
                _next_sec("產業研究總監跨股 PK 推理交棒"),
                cross_stock_pk_reasoning.strip(),
            ]
        )
    prompt_parts.extend(
        [
            "\n==================================================",
            _next_sec(f"待審查之 Top 候選股（共 {len(strategic_blocks)} 檔，策略模式：{selection_mode}）"),
            "\n\n---\n\n".join(strategic_blocks),
        ]
    )
    full_prompt = "\n".join(p for p in prompt_parts if p)
    mid_model = get_vertex_batch_stage1_model()
    rt_timeout = float(os.getenv("AI_RED_TEAM_BATCH_TIMEOUT_SECONDS") or "1800")
    rt_thinking = (os.getenv("AI_RED_TEAM_THINKING_LEVEL") or "MEDIUM").strip().upper() or "MEDIUM"

    if mode == "batch" and use_vertex_batch:
        try:
            batch_res = await run_vertex_batch_requests(
                {"RED_TEAM_STAGE3": full_prompt},
                **_supported_kwargs(
                    run_vertex_batch_requests,
                    {
                        "model": mid_model,
                        "job_prefix": "stage3_red_team",
                        "poll_interval_seconds": poll_interval,
                        "tag": "red_team_batch",
                        "task_type": task_type,
                        "stock_ids": {"RED_TEAM_STAGE3": "PORTFOLIO"},
                        "timeout_seconds": rt_timeout,
                        "thinking_level": rt_thinking,
                        "response_schema": RedTeamChallengeResponse,
                    },
                ),
            )
            meta = batch_res.get("RED_TEAM_STAGE3")
            if meta is not None and str(getattr(meta, "text", "") or "").strip():
                return meta
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] Agent 3 紅軍 Vertex Batch 逾時或失敗，自動降級 MID Online 保底：{exc}")

    try:
        return await ask_vertex_ai_with_meta(
            full_prompt,
            **_supported_kwargs(
                ask_vertex_ai_with_meta,
                {
                    "model": mid_model,
                    "tag": "red_team_online",
                    "task_type": task_type,
                    "stock_id": "PORTFOLIO",
                    "custom_id": f"{task_type}_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
                    "blocking_bq_log": True,
                    "thinking_level": rt_thinking,
                    "response_schema": RedTeamChallengeResponse,
                },
            ),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] Agent 3 紅軍執行失敗（略過，由 CIO 直接終審）：{exc}")
        return None


def parse_strategic_layout_json(raw: str, valid_ids: set[str], max_top: int) -> dict | None:
    """解析 AI #3 (`strategic_layout_trend` / `strategic_layout_rebound`) 回傳之結構化 JSON。"""
    text = _extract_json_text((raw or "").strip())
    data: dict | None = None
    try:
        loaded = json.loads(text)
        if isinstance(loaded, dict):
            data = loaded
    except json.JSONDecodeError:
        repaired = re.sub(r",(\s*[\]}])", r"\1", text)
        try:
            loaded = json.loads(repaired)
            if isinstance(loaded, dict):
                data = loaded
        except json.JSONDecodeError:
            data = None
    if data is None:
        return None

    alloc_by_sid: dict[str, dict] = {}
    raw_alloc = data.get("final_ranking_and_allocation")
    if isinstance(raw_alloc, list):
        for alloc_idx, a_item in enumerate(raw_alloc):
            if not isinstance(a_item, dict):
                continue
            a_sid = str(a_item.get("stock_id", "")).strip()
            if not a_sid or a_sid not in valid_ids or a_sid in alloc_by_sid:
                continue
            alloc_by_sid[a_sid] = {
                "rank": _parse_optional_num(a_item.get("rank")),
                "order_idx": alloc_idx,
                "allocation_weight_pct": _parse_optional_num(a_item.get("allocation_weight_pct")),
                "sizing_note": str(a_item.get("sizing_note") or "").strip(),
            }

    raw_picks = data.get("strategic_picks") if isinstance(data.get("strategic_picks"), list) else data.get("top_picks", [])
    seen: set[str] = set()
    picks_candidates: list[tuple[float | None, float, float, int, dict]] = []
    if isinstance(raw_picks, list):
        for orig_idx, item in enumerate(raw_picks):
            if not isinstance(item, dict):
                continue
            sid = str(item.get("stock_id", "")).strip()
            if not sid or sid not in valid_ids or sid in seen:
                continue
            seen.add(sid)
            alloc_entry = alloc_by_sid.get(sid) or {}
            ai_rank = alloc_entry.get("rank")
            if ai_rank is None:
                ai_rank = _parse_optional_num(item.get("rank"))
            explicit_rank = float(ai_rank) if (ai_rank is not None and ai_rank > 0) else None
            action_val = str(item.get("action") or "").strip().upper()
            raw_w = alloc_entry.get("allocation_weight_pct")
            if raw_w is None:
                raw_w = _parse_optional_num(item.get("allocation_weight_pct"))
            if raw_w is None:
                w_val: float = 0.0 if action_val == "WAIT_OBSERVE" else round(100.0 / max(1, len(valid_ids)), 0)
            else:
                w_val = max(0.0, float(raw_w))
            raw_score = _parse_optional_num(item.get("score"))
            score_val = float(raw_score) if raw_score is not None else 85.0
            sizing_note = str(alloc_entry.get("sizing_note") or "").strip()
            picks_candidates.append(
                (
                    explicit_rank,
                    w_val,
                    score_val,
                    orig_idx,
                    {
                        "rank": orig_idx + 1,
                        "stock_id": sid,
                        "stock_name": str(item.get("stock_name", "")).strip(),
                        "sector": str(item.get("sector", "")).strip(),
                        "score": raw_score if raw_score is not None else 85,
                        "action": action_val,
                        "execution_playbook": str(item.get("execution_playbook") or "").strip().upper(),
                        "playbook_rationale": str(item.get("playbook_rationale") or "").strip(),
                        "debate_resolution": item.get("debate_resolution") if isinstance(item.get("debate_resolution"), dict) else {},
                        "entry_tranches": item.get("entry_tranches") if isinstance(item.get("entry_tranches"), list) else [],
                        "veto_target_bucket": str(item.get("veto_target_bucket") or "watchlist").strip().lower(),
                        "allocation_weight_pct": w_val,
                        "tactical_type": str(item.get("tactical_type") or "🎯 績優股動態作戰計畫").strip(),
                        "current_tech_and_chip_diagnosis": str(
                            item.get("public_tech_and_chip_diagnosis")
                            or item.get("current_tech_and_chip_diagnosis")
                            or ""
                        ).strip(),
                        "tier1_entry": str(item.get("tier1_entry") or "").strip(),
                        "tier2_entry": str(item.get("tier2_entry") or "").strip(),
                        "tier3_entry": str(item.get("tier3_entry") or "").strip(),
                        "weighted_avg_entry_price": str(item.get("weighted_avg_entry_price") or "").strip(),
                        "chase_limit_price": item.get("chase_limit_price") if item.get("chase_limit_price") not in (None, "") else "",
                        "target_price_1": item.get("target_price_1") if item.get("target_price_1") not in (None, "") else "",
                        "target_price_1_basis": str(item.get("target_price_1_basis") or "").strip(),
                        "target_price_2": item.get("target_price_2") if item.get("target_price_2") not in (None, "") else "",
                        "target_price_2_basis": str(item.get("target_price_2_basis") or "").strip(),
                        "stop_loss_price": item.get("stop_loss_price") if item.get("stop_loss_price") not in (None, "") else "",
                        "stop_loss_basis": str(item.get("stop_loss_basis") or "").strip(),
                        "invalidation_rule": str(item.get("invalidation_rule") or "").strip(),
                        "rr_math_and_sizing_rationale": str(item.get("rr_math_and_sizing_rationale") or "").strip(),
                        "sizing_note": sizing_note,
                        "overnight_sensitivity": (
                            dict(item["overnight_sensitivity"])
                            if isinstance(item.get("overnight_sensitivity"), Mapping)
                            else None
                        ),
                    },
                )
            )
    picks_candidates.sort(
        key=lambda t: (
            t[0] if t[0] is not None else float(10_000 + t[3]),
            -t[1],
            -t[2],
            t[3],
        )
    )
    picks_out: list[dict] = []
    for _, _, _, _, entry in picks_candidates[:max_top]:
        entry["rank"] = len(picks_out) + 1
        picks_out.append(entry)

    exp_pct = _parse_optional_num(data.get("recommended_total_exposure_pct"))
    return {
        "market_light": str(data.get("market_light", "")).strip(),
        "recommended_total_exposure_pct": int(exp_pct) if exp_pct is not None else None,
        "market_comment": str(data.get("market_comment", "")).strip(),
        "strategic_picks": picks_out,
    }


async def run_strategic_entry_planner(
    strategic_blocks: list[str],
    *,
    model: str | None = None,
    market_regime: Mapping[str, object] | None = None,
    macro_block: str = "",
    market_daily_block: str = "",
    cross_stock_pk_reasoning: str = "",
    selection_summary: str = "",
    red_team_block: str = "",
    calibration_memo: str = "",
    selection_mode: str = "trend",
    use_vertex_batch: bool = True,
    poll_interval: float = DEFAULT_BATCH_POLL_SECONDS,
    timeout_seconds: float | None = None,
    task_type: str = "AI_PICK_STRATEGIC_LAYOUT",
) -> object:
    """SASD v7.0 Agent 4 CIO：匯流 Agent 1/2/3 交棒情報、20日量價籌碼與台美總經，以原生 response_schema 拍板 5 種動態作戰劇本。"""
    from ai_committee_schemas import CIOExecutionResponse

    template_key = (
        "strategic_layout_rebound"
        if (selection_mode or "").strip().lower() == "rebound"
        else "strategic_layout_trend"
    )
    market_light_str = (
        str(market_regime.get("summary") or market_regime.get("light") or "🟡黃燈")
        if market_regime
        else "🟡黃燈"
    )
    cn_nums = ("一", "二", "三", "四", "五", "六")
    sec_idx = 0

    def _next_sec(title: str) -> str:
        nonlocal sec_idx
        label = cn_nums[sec_idx] if sec_idx < len(cn_nums) else str(sec_idx + 1)
        sec_idx += 1
        return f"【{label}、{title}】"

    sections = [
        PROMPT_TEMPLATES[template_key],
    ]
    if macro_block and macro_block.strip():
        sections.extend(
            [
                "\n==================================================",
                "【零、外部總經參考（手動覆寫）】",
                macro_block.strip(),
            ]
        )
    sections.extend(
        [
            "\n==================================================",
            _next_sec("台股大盤雙指數氣候與近 10 交易日價量、均線及大盤整體融資趨勢（純台股盤後結構藍圖）"),
            f"- 大盤即時狀態：{market_light_str}",
            market_daily_block.strip() or "",
        ]
    )
    if calibration_memo.strip():
        sections.extend(
            [
                "\n==================================================",
                _next_sec("近 30 日實戰結算校準備忘錄（歷史結算回饋）"),
                calibration_memo.strip(),
            ]
        )
    if cross_stock_pk_reasoning.strip() or selection_summary.strip():
        sections.extend(
            [
                "\n==================================================",
                _next_sec("產業研究總監跨股 PK 推理與總評交棒"),
                f"- 跨股 PK 推理：{cross_stock_pk_reasoning.strip()}" if cross_stock_pk_reasoning.strip() else "",
                f"- 產業趨勢總評：{selection_summary.strip()}" if selection_summary.strip() else "",
            ]
        )
    if red_team_block.strip():
        sections.extend(
            [
                "\n==================================================",
                _next_sec("獨立紅軍風控官逐檔質詢與進場節奏診斷"),
                red_team_block.strip(),
            ]
        )
    sections.extend(
        [
            "\n==================================================",
            _next_sec(f"入選 Top 績優股（共 {len(strategic_blocks)} 檔）— 20日逐日價量均線指標籌碼合一表 ＋ 系統量化結構定位器"),
            "\n\n---\n\n".join(strategic_blocks),
        ]
    )
    prompt = "\n".join(s for s in sections if s)
    resolved_model = model or (get_vertex_batch_stage2_model() if use_vertex_batch else get_vertex_stage2_model())
    if use_vertex_batch:
        batch_res = await run_vertex_batch_requests(
            {"STRATEGIC_LAYOUT_STAGE3": prompt},
            **_supported_kwargs(
                run_vertex_batch_requests,
                {
                    "model": resolved_model,
                    "job_prefix": "stage3_strategic_layout",
                    "poll_interval_seconds": poll_interval,
                    "tag": "strategic_layout_batch",
                    "task_type": task_type,
                    "stock_ids": {"STRATEGIC_LAYOUT_STAGE3": "PORTFOLIO"},
                    "timeout_seconds": timeout_seconds,
                    "response_schema": CIOExecutionResponse,
                },
            ),
        )
        meta = batch_res.get("STRATEGIC_LAYOUT_STAGE3")
        if meta is None:
            raise RuntimeError("Vertex Batch 未回傳 AI #4 CIO 戰略作戰計畫結果")
        return meta
    return await ask_vertex_ai_with_meta(
        prompt,
        **_supported_kwargs(
            ask_vertex_ai_with_meta,
            {
                "model": resolved_model,
                "tag": "strategic_layout",
                "task_type": task_type,
                "stock_id": "PORTFOLIO",
                "custom_id": f"{task_type}_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
                "blocking_bq_log": True,
                "response_schema": CIOExecutionResponse,
            },
        ),
    )


def _resolve_single_fastpath_quality_grade(
    row: Mapping[str, object],
    s1_obj: Mapping[str, object],
    s1_score: float,
) -> str:
    """單股快速通道評級分流：低分歸 B_TIER_CAUTION；高分歸 S_TIER_CORE；防禦／金融高息價值股分流 A_TIER_DEFENSIVE。"""
    if s1_score < 70:
        return "B_TIER_CAUTION"
    if s1_score >= 82:
        return "S_TIER_CORE"
    sid = str(row.get("stock_id") or "").strip()
    sname = str(row.get("stock_name") or "").strip()
    sub_ind = str(row.get("sub_industry") or row.get("industry_category") or "").strip()
    off_ind = str(row.get("official_industry") or row.get("industry_category") or "").strip()
    val_regime = str(row.get("valuation_regime") or "").strip()
    tp = s1_obj.get("trade_plan") if isinstance(s1_obj.get("trade_plan"), Mapping) else {}
    tactical = str(tp.get("tactical_type") or "")
    try:
        from fundamental_analyzer import is_financial_entity

        is_fin = is_financial_entity(
            sid,
            stock_name=sname,
            sub_industry=sub_ind,
            official_industry=off_ind,
        )
    except Exception:  # noqa: BLE001
        is_fin = False
    if is_fin or val_regime == "穩健價值與高息股" or ("長線價值" in tactical):
        return "A_TIER_DEFENSIVE"
    return "A_TIER_GROWTH"


def _format_rebound_subtype_line(row: Mapping[str, object]) -> str:
    """將量化初篩之長均線反彈子型態格式化為紅軍／CIO 客觀盤面標籤。"""
    subtype = str(row.get("rebound_subtype") or "").strip().upper()
    if not subtype:
        return ""
    label_map = {
        "REBOUND_TOUCH_HOLD": "當日回踩長均線止穩 (REBOUND_TOUCH_HOLD)",
        "W_BOTTOM_PULLBACK_SETUP": "W底左腳已成・反彈遇壓待右腳回測預掛 (W_BOTTOM_PULLBACK_SETUP)",
    }
    label = label_map.get(subtype, subtype)
    sup_ma = str(row.get("support_ma") or "").strip()
    sup_px = _parse_optional_num(row.get("support_price"))
    gap_pct = _parse_optional_num(row.get("support_gap_pct"))
    if sup_ma and sup_px is not None and sup_px > 0:
        gap_part = f"，現價距支撐 {gap_pct:+.2f}%" if gap_pct is not None else ""
        return f"{label}｜量化防守均線：{sup_ma}（{sup_px:,.2f}{gap_part}）"
    return label


async def execute_v61_quality_and_strategic_pipeline(
    analyzed: pd.DataFrame,
    config: Mapping[str, object],
    *,
    target_date: date,
    daily_dir: Path,
    cache: FundamentalCacheManager,
    analyzer: FundamentalAnalyzer,
    stage1_results: Mapping[str, Mapping[str, object]],
    market_regime: Mapping[str, object] | None,
    max_top: int,
    model: str | None,
    use_vertex_batch: bool,
    poll_interval: float,
    timeout_seconds: float | None = None,
    selection_mode: str = "trend",
    dry_run: bool = False,
    prices_override: pd.DataFrame | None = None,
    enforce_sector_cap_enabled: bool = True,
    enforce_sector_weight_cap: bool = True,
    include_personal_exposure: bool = True,
    bypass_single_low_score_gate: bool = False,
    record_signal_audit: bool = True,
    task_type_prefix: str | None = None,
    on_progress: object | None = None,
) -> tuple[dict | None, dict[str, dict[str, object]], str, str]:
    """SASD v6.1 雙階段跨股決策管線：
    1. AI #2 (`run_quality_selection`)：從 Stage 1 合格候選股中選出 Top 3~5 檔真績優股（選股與擇時解耦）。
    2. Python 戰略武器庫組裝：為入選之 Top 3~5 檔提取 20日逐日價量均線指標籌碼合一表、三大大量支撐定位器、台股大盤10日趨勢與美股七大指標。
    3. AI #3 (`run_strategic_entry_planner`)：規劃雙層資金配置（總倉位% + 各股權重%）與三階金字塔回檔低接掛單（30%/40%/30%）。
    """
    from finmind_stock_scanner import (
        build_market_daily_trend_block,
        build_strategic_tech_and_chip_package,
        compensate_ex_dividend_gaps,
    )
    from services.news_intel_service import (
        get_earnings_call_intel,
        render_earnings_call_red_team_block,
    )
    from taishin.macro_context import fetch_global_macro_context
    from taxonomy_service import build_sector_metrics_from_prices
    from taishin_portfolio_service import evaluate_candidate_exposure, load_portfolio_exposure_inputs

    async def _emit_progress(stage_key: str, detail: str = "") -> None:
        if callable(on_progress):
            try:
                maybe_coro = on_progress(stage_key, detail)
                if asyncio.iscoroutine(maybe_coro):
                    await maybe_coro
            except Exception:  # noqa: BLE001
                logger.debug("Progress callback ignored error at %s", stage_key, exc_info=True)

    is_rebound = (selection_mode or "").strip().lower() == "rebound"
    if task_type_prefix:
        prefix = str(task_type_prefix).strip().upper()
        q_task_type = f"{prefix}_QUALITY_SELECT"
        rt_task_type_resolved = f"{prefix}_RED_TEAM"
        s_task_type = f"{prefix}_STRATEGIC_LAYOUT"
    else:
        q_task_type = "REBOUND_QUALITY_SELECT" if is_rebound else "AI_PICK_QUALITY_SELECT"
        rt_task_type_resolved = "REBOUND_RED_TEAM" if is_rebound else "AI_PICK_RED_TEAM"
        s_task_type = "REBOUND_STRATEGIC_LAYOUT" if is_rebound else "AI_PICK_STRATEGIC_LAYOUT"

    prices = (
        prices_override
        if (prices_override is not None and not prices_override.empty)
        else _load_prices_for_audit(daily_dir, target_date)
    )
    if include_personal_exposure:
        holdings, holding_prices = await asyncio.to_thread(
            load_portfolio_exposure_inputs, daily_dir, _taxonomy_sector_resolver(config)
        )
    else:
        holdings, holding_prices = [], {}
    close_map: dict[str, float] = {}
    if prices is not None and not prices.empty:
        u_metrics = build_sector_metrics_from_prices(prices)
        close_map = {sid: float(m["close"]) for sid, m in u_metrics.items() if float(m.get("close", 0)) > 0}

    sector_pe_lookup: dict[str, float] = {}
    if hasattr(analyzer, "compute_cross_sectional_pe_map") and close_map:
        try:
            sector_pe_lookup = await asyncio.to_thread(analyzer.compute_cross_sectional_pe_map, close_map)
        except Exception:  # noqa: BLE001
            sector_pe_lookup = {}

    benchmark_id = str(_cfg(config, "market_benchmark_id", "0050"))
    pre_market_daily_block = build_market_daily_trend_block(
        prices,
        benchmark_id=benchmark_id,
        margin_history_path=daily_dir.parent / ".state" / "market_margin_history.json",
        days=10,
        futures_info=market_regime.get("futures_oi_info") if isinstance(market_regime, Mapping) else None,
    )
    if isinstance(market_regime, dict) and pre_market_daily_block and "【台股大盤中長期結構卡】" in pre_market_daily_block:
        struct_part = pre_market_daily_block.split("\n\n", 1)[0].strip()
        if struct_part:
            market_regime["structure_summary_block"] = struct_part

    # Step 1: 組裝跨股研究總監資料卡（已移除日常個股新聞雜訊，僅附 14 天法說快取與真實同業 PE 定錨）
    quality_dossiers: list[str] = []
    earnings_call_by_sid: dict[str, Any] = {}
    for idx, row in enumerate(analyzed.to_dict("records"), start=1):
        sid = str(row["stock_id"])
        sname = str(row.get("stock_name") or "")
        ec_card = None
        if not os.getenv("PYTEST_CURRENT_TEST"):
            try:
                ec_card = await asyncio.to_thread(get_earnings_call_intel, sid, sname)
            except Exception:  # noqa: BLE001
                ec_card = None
        if ec_card is not None:
            earnings_call_by_sid[sid] = ec_card

        snap_txt = str(stage1_results.get(sid, {}).get("snapshot") or "").strip()
        if sector_pe_lookup and hasattr(analyzer, "build_quant_snapshot"):
            try:
                close_px = close_map.get(sid) or _parse_optional_num(row.get("close"))
                refreshed_snap = await asyncio.to_thread(
                    analyzer.build_quant_snapshot,
                    sid,
                    **_supported_kwargs(
                        analyzer.build_quant_snapshot,
                        {"close": close_px, "sector_pe_lookup": sector_pe_lookup},
                    ),
                )
                if refreshed_snap:
                    snap_txt = str(refreshed_snap).strip()
            except Exception:  # noqa: BLE001
                pass
        sum_txt = str(stage1_results.get(sid, {}).get("summary") or "").strip()
        dossier = build_dossier(idx, row, snap_txt, sum_txt)
        ec_block = render_earnings_call_red_team_block(ec_card)
        if ec_block:
            dossier += "\n- [D. 法說會重點與風險摘要（14天快取）]\n" + ec_block
        quality_dossiers.append(dossier)

    valid_ids = set(analyzed["stock_id"].astype(str))
    q_raw = ""
    q_model_ver = ""
    q_parsed: dict | None = None

    # SASD v7.0 帶 Stage 1 體質門檻之單股快速通道（len == 1 省去一次 AI_MODEL_HIGH 跨股 PK）
    enable_single_fastpath = (os.getenv("AI_SINGLE_CANDIDATE_FASTPATH", "true").strip().lower() not in ("0", "false", "no", "off"))
    if len(analyzed) == 1 and enable_single_fastpath:
        only_row = analyzed.to_dict("records")[0]
        only_sid = str(only_row["stock_id"])
        only_sname = str(only_row.get("stock_name") or only_sid)
        only_sec = str(only_row.get("sub_industry") or only_row.get("industry_category") or "")
        s1_raw_str = str(stage1_results.get(only_sid, {}).get("summary") or "").strip()
        try:
            s1_obj = json.loads(s1_raw_str) if s1_raw_str else {}
        except (json.JSONDecodeError, ValueError):
            s1_obj = {}
        s1_score = _parse_optional_num(s1_obj.get("score")) if isinstance(s1_obj, Mapping) else None
        s1_tp = s1_obj.get("trade_plan") if isinstance(s1_obj, Mapping) and isinstance(s1_obj.get("trade_plan"), Mapping) else {}
        s1_tactic = str(s1_tp.get("tactical_type") or "")
        is_low_score_or_caution = (s1_score is not None and s1_score < 70) or ("觀望避開" in s1_tactic)
        if is_low_score_or_caution and not bypass_single_low_score_gate:
            reason_fp = (
                "單股前置門檻攔截："
                + (f"單股基本面體質分 {int(s1_score)} < 70" if (s1_score is not None and s1_score < 70) else "")
                + ("｜單股診斷評定觀望避開" if "觀望避開" in s1_tactic else "")
            ).strip("｜")
            q_parsed = {
                "cross_stock_pk_reasoning": f"單股快速通道（僅 {only_sid} {only_sname} 1 檔）：{reason_fp}",
                "selection_summary": reason_fp,
                "quality_picks": [],
                "watchlist": [{"stock_id": only_sid, "stock_name": only_sname, "reason": reason_fp}],
                "avoid": [],
            }
            q_model_ver = "single-fastpath-gate"
        elif (s1_score is not None and s1_score >= 70) or bypass_single_low_score_gate:
            eff_s1_score = float(s1_score) if s1_score is not None else 60.0
            hf = s1_obj.get("handoff_for_committee") if isinstance(s1_obj.get("handoff_for_committee"), Mapping) else {}
            flags = [str(x).strip() for x in (hf.get("red_flags_to_verify") or []) if str(x).strip()] if isinstance(hf.get("red_flags_to_verify"), list) else []
            if not flags and isinstance(s1_obj.get("risks"), list):
                flags = [str(x).strip() for x in s1_obj["risks"][:2] if str(x).strip()]
            if is_low_score_or_caution or s1_score is None:
                caution_flag = (
                    f"單股基本面體質分偏低（{int(eff_s1_score)} 分"
                    + ("／原診斷評定觀望避開" if "觀望避開" in s1_tactic else "")
                    + "），請獨立紅軍風控官從嚴檢視基本面破綻、籌碼風險與是否應否決觀望"
                )
                flags = [caution_flag, *flags]
            g_dict = s1_obj.get("guidance") if isinstance(s1_obj.get("guidance"), Mapping) else {}
            q_parsed = {
                "cross_stock_pk_reasoning": (
                    f"單股直通深度審查（僅 {only_sid} {only_sname} 1 檔，基本面體質分 {int(eff_s1_score)} 分，"
                    + (
                        "體質分偏低，交棒獨立紅軍風控官與首席投資長從嚴審查風險）。"
                        if is_low_score_or_caution or s1_score is None
                        else "直接交棒獨立紅軍風控官與首席投資長深度審查）。"
                    )
                ),
                "selection_summary": str(s1_obj.get("verdict") or f"{only_sid} {only_sname} 進入投資委員會深度審查"),
                "quality_picks": [
                    {
                        "rank": 1,
                        "stock_id": only_sid,
                        "stock_name": only_sname,
                        "sector": only_sec,
                        # 僅放單股基本面風險總結；紅旗清單只放 assumptions_for_red_team（杜絕兩行逐字重複）
                        "bear_case_and_rebuttal": (
                            "；".join(str(x).strip() for x in (s1_obj.get("risks") or [])[:2] if str(x).strip())
                            if isinstance(s1_obj.get("risks"), list) and s1_obj.get("risks")
                            else "（單一標的免跨股 PK，請獨立紅軍風控官自行檢核量價籌碼與大盤共振風險）"
                        ),
                        "stage1_valuation_band_twd": str(hf.get("valuation_band_twd") or "").strip(),
                        "stage1_catalyst_timeline": str(hf.get("catalyst_timeline") or "").strip(),
                        "quality_score": int(eff_s1_score),
                        "quality_grade": _resolve_single_fastpath_quality_grade(only_row, s1_obj, eff_s1_score),
                        "outlook_verdict": str(g_dict.get("verdict") or "待驗證"),
                        "fundamental_moat_and_catalysts": str(s1_obj.get("verdict") or "") + "｜" + str(s1_obj.get("fcf_and_roe") or ""),
                        "chip_and_institutional_backing": str(s1_obj.get("chip_and_dividend") or ""),
                        "assumptions_for_red_team": flags,
                        "fundamental_invalidation": str(s1_tp.get("invalidation") or ""),
                    }
                ],
                "watchlist": [],
                "avoid": [],
            }
            q_model_ver = "single-fastpath-caution" if (is_low_score_or_caution or s1_score is None) else "single-fastpath-pass"

    if q_parsed is None:
        await _emit_progress("quality_select", "產業研究總監跨股比較與選拔中…")
        q_meta = await run_quality_selection(
            quality_dossiers,
            max_top=max_top,
            model=model,
            selection_mode=selection_mode,
            market_regime=market_regime,
            use_vertex_batch=use_vertex_batch,
            poll_interval=poll_interval,
            timeout_seconds=timeout_seconds,
            task_type=q_task_type,
        )
        q_raw = str(getattr(q_meta, "text", "") or "")
        q_model_ver = str(getattr(q_meta, "model_version", "") or "")
        q_parsed = parse_quality_selection_json(q_raw, valid_ids, max_top)
        if q_parsed is None:
            return None, {}, q_raw, q_model_ver

    # 同產業最多 2 檔控管（自選多股比較模式可透過 enforce_sector_cap_enabled=False 放寬同業 PK）
    temp_dec = {
        "top_picks": q_parsed["quality_picks"],
        "watchlist": q_parsed["watchlist"],
        "avoid": q_parsed["avoid"],
    }
    if enforce_sector_cap_enabled:
        temp_dec = enforce_sector_cap(temp_dec, analyzed)
    quality_picks = temp_dec["top_picks"]
    watchlist_items = temp_dec["watchlist"]
    avoid_items = temp_dec["avoid"]

    # v7.1.0 多股無損交棒修復：無論單股或 >=2 檔經 Agent 2 選拔，皆自 Stage 1 回填估值帶與催化劑時間軸直達紅軍與 CIO
    for _qp in quality_picks:
        _sid_q = str(_qp.get("stock_id") or "").strip()
        if not _sid_q:
            continue
        if not str(_qp.get("stage1_valuation_band_twd") or "").strip() or not str(_qp.get("stage1_catalyst_timeline") or "").strip():
            _s1_str = str((stage1_results.get(_sid_q) or {}).get("summary") or "").strip()
            try:
                _s1_dict = json.loads(_s1_str) if _s1_str else {}
            except (json.JSONDecodeError, ValueError):
                _s1_dict = {}
            _hf_q = _s1_dict.get("handoff_for_committee") if isinstance(_s1_dict, Mapping) else None
            if isinstance(_hf_q, Mapping):
                if not str(_qp.get("stage1_valuation_band_twd") or "").strip():
                    _qp["stage1_valuation_band_twd"] = str(_hf_q.get("valuation_band_twd") or "").strip()
                if not str(_qp.get("stage1_catalyst_timeline") or "").strip():
                    _qp["stage1_catalyst_timeline"] = str(_hf_q.get("catalyst_timeline") or "").strip()

    if not quality_picks:
        from ai_committee_schemas import sanitize_public_text as _sanitize_empty_txt

        empty_decision = {
            "market_light": str((market_regime or {}).get("light", "")),
            "market_comment": q_parsed.get("selection_summary") or (NO_PICK_MESSAGE + "（跨股體質選拔無合格標的）。"),
            "cross_stock_pk_reasoning": _sanitize_empty_txt(q_parsed.get("cross_stock_pk_reasoning") or ""),
            "selection_summary": _sanitize_empty_txt(q_parsed.get("selection_summary") or ""),
            "top_picks": [],
            "watchlist": watchlist_items,
            "avoid": avoid_items,
        }
        if record_signal_audit and bool(_cfg(config, "enable_signal_audit", False)) and not dry_run:
            _record_v62_decision_signals(
                config=config,
                output_root=daily_dir.parent,
                target_date=target_date,
                strategy_id="rebound_2200" if is_rebound else "alignment_2130",
                market_regime=market_regime,
                top_picks=[],
                watchlist=watchlist_items,
                avoid=avoid_items,
                row_map=_row_lookup(analyzed),
                close_map=close_map,
                tech_packages={},
                audit_records={},
            )
        return empty_decision, {}, q_raw, q_model_ver

    # Step 2: 為入選之 Top 3~5 績優股組裝「20日逐日價量均線指標籌碼大表 ＋ 三大大量支撐定位器」（方案 2：夜間徹底移除美股與國際新聞，留交 07:30 終審）
    macro_block = ""

    market_daily_block = pre_market_daily_block
    bench_prices_df: pd.DataFrame | None = None
    if prices is not None and not prices.empty and "stock_id" in prices.columns:
        for b_cand in ("TAIEX", benchmark_id, "0050"):
            b_sub = prices.loc[prices["stock_id"].astype(str) == str(b_cand)].copy()
            if not b_sub.empty:
                bench_prices_df = b_sub
                break

    from finmind_stock_scanner import backfill_market_regime_ma189, fetch_or_cache_tdcc_holding

    try:
        backfill_market_regime_ma189(market_regime, bench_prices_df)
    except Exception:  # noqa: BLE001
        pass

    tdcc_cache_path = daily_dir.parent / ".state" / "tdcc_holding_cache.json"
    finmind_loader = getattr(cache, "_finmind", None)

    row_map = _row_lookup(analyzed)
    strategic_blocks: list[str] = []
    tech_packages: dict[str, dict[str, object]] = {}
    exposures_by_sid: dict[str, object] = {}
    enable_ex_div = bool(_cfg(config, "enable_ex_dividend_compensation", True))
    try:
        from taxonomy_service import TaxonomyService

        _tax_records = TaxonomyService().load()
    except Exception:  # noqa: BLE001
        _tax_records = {}

    for q_item in quality_picks:
        sid = str(q_item["stock_id"])
        row = row_map.get(sid, {})
        sname = str(row.get("stock_name") or q_item.get("stock_name") or "")
        sub_ind = str(row.get("sub_industry") or row.get("industry_category") or "")

        raw_stock_prices = (
            prices.loc[prices["stock_id"] == sid].copy()
            if prices is not None and not prices.empty
            else pd.DataFrame()
        )
        div_df: pd.DataFrame | None = None
        if hasattr(analyzer, "cache"):
            try:
                div_df = await asyncio.to_thread(
                    analyzer.cache._read_stock_rows,  # noqa: SLF001
                    analyzer.cache._get_worksheet("06_Dividend_Policy"),  # noqa: SLF001
                    sid,
                )
            except Exception:  # noqa: BLE001
                div_df = None

        prices_for_tech = raw_stock_prices
        if not raw_stock_prices.empty and enable_ex_div and div_df is not None and not div_df.empty:
            try:
                prices_for_tech = compensate_ex_dividend_gaps(raw_stock_prices, div_df)
            except Exception:  # noqa: BLE001
                prices_for_tech = raw_stock_prices

        daily_chip_df = await asyncio.to_thread(cache.get_daily_chip_history, sid, 60)

        feat_obj = None
        if hasattr(analyzer, "compute_fundamental_features"):
            try:
                feat_obj = await asyncio.to_thread(
                    analyzer.compute_fundamental_features,
                    sid,
                    close=_parse_optional_num(row.get("close")),
                    stock_name=sname,
                    sub_industry=sub_ind,
                    sector_pe_lookup=sector_pe_lookup,
                )
            except Exception:  # noqa: BLE001
                feat_obj = None
        fwd_val = getattr(feat_obj, "forward_valuation", {}) if feat_obj is not None else {}
        fwd_eps = _parse_optional_num(fwd_val.get("implied_core_forward_eps")) if isinstance(fwd_val, Mapping) else None
        peer_pe = (
            _parse_optional_num(
                fwd_val.get("sector_benchmark_pe")
                if fwd_val.get("sector_benchmark_pe") is not None
                else fwd_val.get("sector_median_pe")
            )
            if isinstance(fwd_val, Mapping)
            else None
        )
        cap_twd: float | None = None
        if feat_obj is not None:
            cs_val = getattr(feat_obj, "capital_stock", None)
            if cs_val is None and isinstance(fwd_val, Mapping):
                cs_val = fwd_val.get("capital_stock")
            cap_num = _parse_optional_num(cs_val)
            if cap_num and cap_num > 0:
                cap_twd = cap_num * 1e6 if cap_num < 1_000_000 else cap_num

        tdcc_df: pd.DataFrame | None = None
        try:
            tdcc_df = await asyncio.to_thread(
                fetch_or_cache_tdcc_holding,
                sid,
                as_of=target_date,
                cache_path=tdcc_cache_path,
                loader=finmind_loader,
            )
        except Exception:  # noqa: BLE001
            tdcc_df = None

        ann_div: float | None = None
        if div_df is not None and not div_df.empty and "cash_dividend" in div_df.columns:
            div_vals = pd.to_numeric(div_df["cash_dividend"], errors="coerce").dropna()
            if not div_vals.empty:
                ann_div = float(div_vals.iloc[-1])

        bvps_val = _parse_optional_num(fwd_val.get("bvps")) if isinstance(fwd_val, Mapping) else None
        pkg = build_strategic_tech_and_chip_package(
            sid,
            sname,
            prices_for_tech,
            daily_chip_df=daily_chip_df,
            benchmark_prices=bench_prices_df,
            tdcc_holding_df=tdcc_df,
            paid_in_capital_twd=cap_twd,
            forward_eps=fwd_eps,
            peer_median_pe=peer_pe,
            annual_cash_dividend=ann_div,
            bvps=bvps_val,
            selection_mode=selection_mode,
        )
        tech_packages[sid] = pkg

        exposure = evaluate_candidate_exposure(
            sid,
            sub_ind,
            holdings,
            candidate_prices=raw_stock_prices,
            holding_prices=holding_prices,
        )
        exposures_by_sid[sid] = exposure
        exp_status = _exposure_field(exposure, "exposure_status", "OPEN")

        block_lines = [
            f"### 🏆 【入選績優股 #{q_item['rank']}】{sid} {sname}（{sub_ind}｜產業研究評級：{q_item['quality_grade']}｜體質分：{q_item['quality_score']}｜法說展望：{q_item['outlook_verdict']}）",
        ]
        _rebound_subtype_txt = _format_rebound_subtype_line(row) if is_rebound else ""
        if _rebound_subtype_txt:
            block_lines.append(f"- **量化初篩反彈型態**：{_rebound_subtype_txt}")
        block_lines.extend(
            [
                f"- **產業研究核心理由**：{q_item['fundamental_moat_and_catalysts']}",
                f"- **法人與大戶底氣**：{q_item['chip_and_institutional_backing']}",
            ]
        )
        _tax_rec = _tax_records.get(sid) or {}
        _canon_key = str(_tax_rec.get("canonical_sector_key") or "").strip()
        _rev_mix = str(_tax_rec.get("revenue_mix") or "").strip()
        if _canon_key or _rev_mix:
            _tax_meta_parts: list[str] = []
            if _canon_key:
                _tax_meta_parts.append(f"標準產業：`{_canon_key}`")
            if _rev_mix:
                _tax_meta_parts.append(f"產品營收比重：{_rev_mix[:120]}")
            block_lines.append("- **標準產業與營收結構**：" + "｜".join(_tax_meta_parts))
        bear_txt = str(q_item.get("bear_case_and_rebuttal") or "").strip()
        if bear_txt:
            block_lines.append(f"- **產業研究總監自評風險與反方重點**：{bear_txt}")
        rt_assumptions = q_item.get("assumptions_for_red_team") or []
        if isinstance(rt_assumptions, list) and rt_assumptions:
            rt_joined = "；".join(str(a).strip() for a in rt_assumptions if str(a).strip())
            if rt_joined and rt_joined != bear_txt:
                block_lines.append("- **交棒紅軍必查假設**：" + rt_joined)
        if str(q_item.get("stage1_valuation_band_twd") or "").strip():
            block_lines.append("- **基本面估值區間（保守支撐/合理中樞/樂觀，元）**：" + str(q_item["stage1_valuation_band_twd"]))
        if str(q_item.get("stage1_catalyst_timeline") or "").strip():
            block_lines.append("- **基本面催化劑時間軸**：" + str(q_item["stage1_catalyst_timeline"]))
        if sid in earnings_call_by_sid:
            ec_txt = render_earnings_call_red_team_block(earnings_call_by_sid[sid])
            if ec_txt.strip():
                block_lines.append("- **法說會保守變數與管理層指引（14天快取）**：\n" + ec_txt)
        from ai_committee_schemas import anonymize_exposure_for_prompt

        block_lines.extend(
            [
                f"- **投資組合集中度與相關性風險（匿名化）**：{anonymize_exposure_for_prompt(exposure)}",
                str(pkg.get("prompt_block") or ""),
            ]
        )
        strategic_blocks.append("\n".join(block_lines))

    # Step 2.5: 預設不注入過去 30 日勝率校準備忘錄（審計紀錄僅供投資人自行複盤）；
    # 僅於顯式啟用 `AI_INJECT_AUDIT_CALIBRATION_MEMO=true` 或 config `ai_inject_audit_calibration_memo=true` 時注入。
    calibration_memo = ""
    if should_inject_audit_calibration_memo(config):
        from signal_audit_service import build_recent_audit_calibration_memo

        strategy_id_str = "rebound_2200" if is_rebound else "alignment_2130"
        calibration_memo = build_recent_audit_calibration_memo(
            _resolve_audit_db_path(config, daily_dir.parent),
            strategy_id=strategy_id_str,
            lookback_days=30,
        )
    qp_ids = {str(it["stock_id"]) for it in quality_picks}
    rt_task_type = rt_task_type_resolved
    await _emit_progress("red_team", "獨立紅軍風控官壓力測試與節奏診斷中…")
    rt_meta = await run_red_team_challenge(
        strategic_blocks,
        cross_stock_pk_reasoning=str(q_parsed.get("cross_stock_pk_reasoning") or ""),
        market_regime=market_regime,
        macro_block=macro_block,
        market_daily_block=market_daily_block,
        calibration_memo=calibration_memo,
        selection_mode=selection_mode,
        use_vertex_batch=use_vertex_batch,
        poll_interval=poll_interval,
        task_type=rt_task_type,
    )
    rt_parsed = (
        parse_red_team_challenge_json(str(getattr(rt_meta, "text", "") or ""), qp_ids)
        if rt_meta is not None
        else None
    )
    rt_by_sid = (rt_parsed or {}).get("by_sid") or {}
    rt_lines: list[str] = []
    if rt_parsed and rt_parsed.get("macro_risk_assessment"):
        rt_lines.append(f"- **紅軍總經風險視角**：{rt_parsed['macro_risk_assessment']}")
    for q_item in quality_picks:
        sid_rt = str(q_item["stock_id"])
        ch = rt_by_sid.get(sid_rt)
        if not ch:
            continue
        objs = "；".join(ch.get("key_objections") or []) or "無重大致命破綻"
        rt_lines.append(
            f"- **[{sid_rt} {ch.get('stock_name') or q_item.get('stock_name')}] "
            f"風險級別 `{ch.get('kill_switch_severity')}`｜節奏 `{ch.get('timing_regime')}`｜"
            f"紅軍建議劇本 `{ch.get('recommended_playbook_challenge')}`**：\n"
            f"  * 假設壓力測試：{ch.get('assumption_stress_test')}\n"
            f"  * 核心反對理由：{objs}\n"
            f"  * 踏空 vs 接刀診斷：{ch.get('timing_and_unfilled_diagnosis')}"
        )
    red_team_block = "\n".join(rt_lines)

    # Step 3: 呼叫 Agent 4 CIO (`run_strategic_entry_planner`) 匯流所有情報拍板 5 種動態劇本
    await _emit_progress("cio", "首席投資長終審裁決與擬定掛單計畫中…")
    s_meta = await run_strategic_entry_planner(
        strategic_blocks,
        model=model,
        market_regime=market_regime,
        macro_block=macro_block,
        market_daily_block=market_daily_block,
        cross_stock_pk_reasoning=str(q_parsed.get("cross_stock_pk_reasoning") or ""),
        selection_summary=str(q_parsed.get("selection_summary") or ""),
        red_team_block=red_team_block,
        calibration_memo=calibration_memo,
        selection_mode=selection_mode,
        use_vertex_batch=use_vertex_batch,
        poll_interval=poll_interval,
        timeout_seconds=timeout_seconds,
        task_type=s_task_type,
    )
    s_raw = str(getattr(s_meta, "text", "") or "")
    s_model_ver = str(getattr(s_meta, "model_version", "") or q_model_ver)
    s_parsed = parse_strategic_layout_json(s_raw, qp_ids, max_top)

    s_by_sid = (
        {str(it["stock_id"]): it for it in s_parsed.get("strategic_picks", [])}
        if isinstance(s_parsed, dict)
        else {}
    )

    from ai_committee_schemas import (
        PLAYBOOK_LABELS,
        evaluate_preopen_direct_entry_gate,
        sanitize_public_text,
        validate_and_normalize_cio_plan,
    )
    from signal_audit_service import parse_plan_price

    resolved_light = (
        str(s_parsed.get("market_light") or "") if isinstance(s_parsed, dict) else ""
    ) or str((market_regime or {}).get("light", "🟡黃燈"))
    # v7.1.0 方案 2：夜間已剝離美股，不再檢查過期/盤中 macro_ctx；🔴紅燈已於 validate_and_normalize_cio_plan 禁用 DIRECT
    extreme_meltdown = False
    night_generated_at = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")

    top_picks_final: list[dict] = []
    cio_veto_items: list[dict] = []
    audit_records: dict[str, dict[str, object]] = {}
    default_w = round(100.0 / max(1, len(quality_picks)), 0)

    for rank_idx, q_item in enumerate(quality_picks, start=1):
        sid = str(q_item["stock_id"])
        s_item = s_by_sid.get(sid) or {}
        pkg = tech_packages.get(sid) or {}
        exposure = exposures_by_sid.get(sid)
        rt_ch = rt_by_sid.get(sid) or {}
        swap = _exposure_field(exposure, "exposure_status") == "SECTOR_OR_CORR_FULL_SWAP_ONLY"
        close_ref = _parse_optional_num(pkg.get("close_t")) or _parse_optional_num(row_map.get(sid, {}).get("close")) or 0.0

        w_pct = s_item.get("allocation_weight_pct")
        if w_pct is None or w_pct == "":
            w_pct = default_w
        tech_diag = sanitize_public_text(s_item.get("current_tech_and_chip_diagnosis") or "")
        inv_rule = sanitize_public_text(s_item.get("invalidation_rule") or q_item.get("fundamental_invalidation") or "")
        q_bear = sanitize_public_text(q_item.get("bear_case_and_rebuttal") or "")
        rr_rationale = sanitize_public_text(s_item.get("rr_math_and_sizing_rationale") or "")
        sizing_note = sanitize_public_text(s_item.get("sizing_note") or "")
        rr_rationale_full = (
            f"{rr_rationale}｜配資裁決：{sizing_note}"
            if (sizing_note and rr_rationale and sizing_note not in rr_rationale)
            else (rr_rationale or sizing_note)
        )

        # Build 3-way committee debate summary
        debate_res = s_item.get("debate_resolution") if isinstance(s_item.get("debate_resolution"), Mapping) else {}
        debate_parts: list[str] = []
        if rt_ch:
            objs_short = "；".join(rt_ch.get("key_objections") or [])
            debate_parts.append(f"紅軍({rt_ch.get('kill_switch_severity')}/{rt_ch.get('timing_regime')}): {objs_short or rt_ch.get('timing_and_unfilled_diagnosis', '')}")
        if debate_res.get("cio_ruling"):
            debate_parts.append(f"CIO({debate_res.get('red_team_stance', 'RULING')}): {sanitize_public_text(debate_res['cio_ruling'])}")
        committee_debate_summary = sanitize_public_text(" ｜ ".join(p for p in debate_parts if p))

        is_v70_structured = bool(s_item.get("execution_playbook"))
        if is_v70_structured:
            # SASD v7.0 Structured Single-Price Playbook Path
            val_res = validate_and_normalize_cio_plan(
                s_item,
                close_ref=close_ref,
                selection_mode=selection_mode,
                market_light=resolved_light,
                ai_allocation_weight_pct=float(_parse_optional_num(w_pct) or 0.0),
                extreme_macro_meltdown=extreme_meltdown,
            )
            if val_res["demoted"]:
                demote_entry = {
                    "stock_id": sid,
                    "stock_name": str(q_item.get("stock_name") or ""),
                    "reason": f"【首席投資長／投委會否決降級】{val_res['demote_reason']}"
                    + (f"｜{committee_debate_summary}" if committee_debate_summary else ""),
                    "red_team_severity": str(rt_ch.get("kill_switch_severity") or ""),
                    "timing_regime": str(rt_ch.get("timing_regime") or ""),
                }
                if val_res["demote_bucket"] == "avoid":
                    avoid_items.append(demote_entry)
                else:
                    watchlist_items.append(demote_entry)
                cio_veto_items.append(
                    {
                        **demote_entry,
                        "sector": str(q_item.get("sector") or ""),
                    }
                )
                continue

            norm_tranches = val_res["entry_tranches"]
            playbook_code = val_res["execution_playbook"]
            pb_label = PLAYBOOK_LABELS.get(playbook_code, playbook_code)
            w_pct = val_res["allocation_weight_pct"]
            t1_num = norm_tranches[0]["limit_price_twd"] if len(norm_tranches) >= 1 else None
            t2_num = norm_tranches[1]["limit_price_twd"] if len(norm_tranches) >= 2 else None
            t3_num = norm_tranches[2]["limit_price_twd"] if len(norm_tranches) >= 3 else None

            def _fmt_tr(idx_0: int) -> str:
                if idx_0 >= len(norm_tranches):
                    return ""
                tr = norm_tranches[idx_0]
                ot_lbl = "開盤限價" if tr["order_type"] == "OPEN_OR_LIMIT" else "拉回限價"
                ord_info = tr.get("orderability_today") or {}
                defer_tag = " [⏳低於今日跌停待後續交易日]" if ord_info.get("status") == "DEFERRED_BELOW_LIMIT_DOWN" else ""
                return f"【第{tr['tranche_no']}批 {tr['weight_pct']}% {ot_lbl}】{tr['limit_price_twd']:.2f}元{defer_tag}（{tr.get('trigger_rationale') or ''}）"

            t1_plan, t2_plan, t3_plan = _fmt_tr(0), _fmt_tr(1), _fmt_tr(2)
            avg_entry = f"{val_res['weighted_avg_entry']:.2f}" if val_res["weighted_avg_entry"] else ""
            chase_num = val_res["chase_limit_price"]
            chase_lim = f"{chase_num:.2f}"
            tp1_num = val_res["tp1_price"]
            tp2_num = val_res["tp2_price"]
            sl_num = val_res["stop_loss_price"]
            tp1_basis = sanitize_public_text(s_item.get("target_price_1_basis") or "")
            tp2_basis = sanitize_public_text(s_item.get("target_price_2_basis") or "")
            sl_basis = sanitize_public_text(s_item.get("stop_loss_basis") or "")
            tp1_str = f"{tp1_num:.2f}元" + (f"（{tp1_basis}）" if tp1_basis else "")
            tp2_str = (f"{tp2_num:.2f}元" + (f"（{tp2_basis}）" if tp2_basis else "")) if tp2_num else ""
            sl_str = f"{sl_num:.2f}元" + (f"（{sl_basis}）" if sl_basis else "")
            rr_val = val_res["rr_tp1"]
            tactic_code = playbook_code
            ideal_summary = f"{pb_label}｜均價 {avg_entry}（權重 {w_pct}%）"
            audit_rec = {
                "Audit_Grade": str(q_item.get("quality_grade") or "S_TIER_CORE"),
                "Execution_Tactic": tactic_code,
                "Execution_Playbook": playbook_code,
                "Playbook_Rationale": sanitize_public_text(s_item.get("playbook_rationale") or ""),
                "Allocation_Weight_Pct": w_pct,
                "Entry_Tranches": norm_tranches,
                "Tier1_Entry_Plan": t1_plan,
                "Tier2_Entry_Plan": t2_plan,
                "Tier3_Entry_Plan": t3_plan,
                "Tier1_Entry_Price": t1_num,
                "Tier2_Entry_Price": t2_num,
                "Tier3_Entry_Price": t3_num,
                "Ideal_Buy_Or_Ref": ideal_summary,
                "Chase_Limit_Price": chase_num,
                "Hard_Stop_Loss": sl_num,
                "TP1_Target_Or_POC": tp1_num,
                "TP2_Target_Price": tp2_num,
                "TP1_Basis": tp1_basis,
                "TP2_Basis": tp2_basis,
                "SL_Basis": sl_basis,
                "Deterministic_RR": rr_val,
                "RR_TP1": rr_val,
                "RR_Blended": val_res["rr_blended"],
                "SL_Distance_Pct": val_res["sl_distance_pct"],
                "Guard_Notes": val_res["guard_notes"],
                "Committee_Debate_Summary": committee_debate_summary,
                "Red_Team_Severity": str(rt_ch.get("kill_switch_severity") or ""),
                "Timing_Regime": str(rt_ch.get("timing_regime") or ""),
                "RR_Math_Rationale": rr_rationale_full,
                "Sizing_Note": sizing_note,
                "Bear_Case_Warning": q_bear or tech_diag,
                "Invalidation_Triggers": [inv_rule] if inv_rule else [],
                "Exposure_Status": _exposure_field(exposure, "exposure_status", "OPEN"),
                "Overnight_Sensitivity": s_item.get("overnight_sensitivity"),
                "Sub_Industry": str(q_item.get("sector") or row_map.get(sid, {}).get("sub_industry") or ""),
                "Beta_60d": (pkg.get("rs_beta") or {}).get("beta_60d") if isinstance(pkg.get("rs_beta"), Mapping) else None,
                "Stage1_Valuation_Band_Twd": str(q_item.get("stage1_valuation_band_twd") or ""),
                "Generated_At": night_generated_at,
            }
        else:
            # Backward-compatible v6.1 legacy text-range parser path (for legacy mocks/tests)
            t1_plan = str(s_item.get("tier1_entry") or f"【第1批 30% 試單】{pkg.get('tier1_default', '')}").strip()
            t2_plan = str(s_item.get("tier2_entry") or f"【第2批 40% 核心】{pkg.get('tier2_default', '')}").strip()
            t3_plan = str(s_item.get("tier3_entry") or f"【第3批 30% 黃金坑】{pkg.get('tier3_default', '')}").strip()
            avg_entry = str(s_item.get("weighted_avg_entry_price") or pkg.get("close_t") or "").strip()
            chase_lim = s_item.get("chase_limit_price") or pkg.get("chase_limit_price") or ""
            tp1_str = str(s_item.get("target_price_1") or f"{pkg.get('tp1_price', '')}（Python 確定性目標）").strip()
            tp2_str = str(s_item.get("target_price_2") or "").strip()
            sl_str = str(s_item.get("stop_loss_price") or f"{pkg.get('hard_stop_loss', '')}（Python 結構硬停損）").strip()
            ideal_summary = f"預估均價 {avg_entry}（權重 {w_pct}%）" if avg_entry else f"權重 {w_pct}% 三階低接"
            tactic_code = "PORTFOLIO_SWAP_ONLY" if swap else "STRATEGIC_3TIER_PULLBACK"

            t1_fallback = _parse_optional_num(pkg.get("tier1_price")) or parse_plan_price(
                pkg.get("tier1_default"), close_ref=close_ref
            )
            t2_fallback = _parse_optional_num(pkg.get("tier2_price")) or parse_plan_price(
                pkg.get("tier2_default"), close_ref=close_ref
            )
            t3_fallback = _parse_optional_num(pkg.get("tier3_price")) or parse_plan_price(
                pkg.get("tier3_default"), close_ref=close_ref
            )
            t1_num = parse_plan_price(t1_plan, close_ref=close_ref, fallback=t1_fallback)
            t2_num = parse_plan_price(t2_plan, close_ref=close_ref, fallback=t2_fallback)
            t3_num = parse_plan_price(t3_plan, close_ref=close_ref, fallback=t3_fallback)
            valid_tiers = [v for v in (t1_num, t2_num, t3_num) if v is not None and v > 0]
            if len(valid_tiers) == 3 and not (t1_num > t2_num > t3_num):  # type: ignore[operator]
                desc_tiers = sorted(valid_tiers, reverse=True)
                t1_num, t2_num, t3_num = desc_tiers[0], desc_tiers[1], desc_tiers[2]
                if t2_num >= t1_num and t2_fallback and t2_fallback < t1_num:
                    t2_num = t2_fallback
                if t3_num >= t2_num and t3_fallback and t3_fallback < t2_num:
                    t3_num = t3_fallback
            tp1_num = parse_plan_price(tp1_str, close_ref=close_ref, fallback=_parse_optional_num(pkg.get("tp1_price")))
            tp2_num = parse_plan_price(tp2_str, close_ref=close_ref, fallback=None)
            if tp1_num is not None and tp2_num is not None and tp2_num <= tp1_num:
                tp2_num = None
            sl_num = parse_plan_price(
                sl_str, close_ref=close_ref, fallback=_parse_optional_num(pkg.get("hard_stop_loss")), pick="low"
            )
            chase_num = parse_plan_price(
                chase_lim, close_ref=close_ref, fallback=_parse_optional_num(pkg.get("chase_limit_price"))
            )
            if t1_num and t2_num and t3_num:
                entry_for_rr = round(0.3 * t1_num + 0.4 * t2_num + 0.3 * t3_num, 2)
            else:
                entry_for_rr = t1_num or close_ref or 0.0
            rr_val: float | str = ""
            if tp1_num and sl_num and entry_for_rr > sl_num:
                rr_val = round((tp1_num - entry_for_rr) / (entry_for_rr - sl_num), 2)

            ai_action = str(s_item.get("action") or "").strip().upper()
            w_pct_num = _parse_optional_num(w_pct)
            is_wait_observe = (
                ai_action == "WAIT_OBSERVE"
                or (w_pct_num is not None and w_pct_num <= 0.0)
                or (isinstance(rr_val, float) and rr_val < 1.5)
            )
            if is_wait_observe:
                w_pct = 0
                if not swap:
                    tactic_code = "WAIT_OBSERVE"
                ideal_summary = f"🛡️ 保留現金觀望（權重 0%｜R/R {rr_val if rr_val != '' else 'N/A'}）"
            audit_rec = {
                "Audit_Grade": str(q_item.get("quality_grade") or "S_TIER_CORE"),
                "Execution_Tactic": tactic_code,
                "Allocation_Weight_Pct": w_pct,
                "Tier1_Entry_Plan": t1_plan,
                "Tier2_Entry_Plan": t2_plan,
                "Tier3_Entry_Plan": t3_plan,
                "Tier1_Entry_Price": t1_num,
                "Tier2_Entry_Price": t2_num,
                "Tier3_Entry_Price": t3_num,
                "Ideal_Buy_Or_Ref": ideal_summary,
                "Chase_Limit_Price": chase_num if chase_num is not None else chase_lim,
                "Hard_Stop_Loss": sl_num if sl_num is not None else (pkg.get("hard_stop_loss") or sl_str),
                "TP1_Target_Or_POC": tp1_num if tp1_num is not None else (pkg.get("tp1_price") or tp1_str),
                "TP2_Target_Price": tp2_num,
                "Deterministic_RR": rr_val,
                "RR_Math_Rationale": rr_rationale_full,
                "Sizing_Note": sizing_note,
                "Bear_Case_Warning": q_bear or tech_diag,
                "Invalidation_Triggers": [inv_rule] if inv_rule else [],
                "Exposure_Status": _exposure_field(exposure, "exposure_status", "OPEN"),
                "Swap_Banner": format_swap_banner(exposure) if swap else "",
                "TP1_Basis": str(s_item.get("target_price_1_basis") or ""),
                "TP2_Basis": str(s_item.get("target_price_2_basis") or ""),
                "SL_Basis": str(s_item.get("stop_loss_basis") or ""),
                "Overnight_Sensitivity": s_item.get("overnight_sensitivity"),
                "Sub_Industry": str(q_item.get("sector") or row_map.get(sid, {}).get("sub_industry") or ""),
                "Beta_60d": (pkg.get("rs_beta") or {}).get("beta_60d") if isinstance(pkg.get("rs_beta"), Mapping) else None,
                "Stage1_Valuation_Band_Twd": str(q_item.get("stage1_valuation_band_twd") or ""),
                "Generated_At": night_generated_at,
            }

        audit_records[sid] = audit_rec

        bull_combined = q_item.get("fundamental_moat_and_catalysts", "")
        if q_item.get("chip_and_institutional_backing"):
            bull_combined += f"｜籌碼底氣：{q_item['chip_and_institutional_backing']}"
        if tech_diag:
            bull_combined += f"｜技術與支撐定位：{tech_diag}"
        bull_combined = sanitize_public_text(bull_combined)

        bear_combined = sanitize_public_text(
            f"{q_bear}｜失效退場：{inv_rule}" if (q_bear and inv_rule) else (q_bear or inv_rule)
        )
        entry_combined = f"資金權重 {w_pct}%｜預估加權成本 {avg_entry}｜嚴禁追高上限 {chase_lim}"
        top_picks_final.append(
            {
                "rank": rank_idx,
                "stock_id": sid,
                "stock_name": str(q_item.get("stock_name") or ""),
                "sector": str(q_item.get("sector") or ""),
                "score": int(_parse_optional_num(s_item.get("score") or q_item.get("quality_score")) or 85),
                "tactical_type": str(s_item.get("tactical_type") or "🎯 績優股動態作戰計畫"),
                "entry_zone_and_trigger": entry_combined,
                "target_price_1": tp1_str,
                "target_price_2": tp2_str,
                "stop_loss_price": sl_str,
                "outlook_verdict": str(q_item.get("outlook_verdict") or "高度可信"),
                "bull_thesis": bull_combined,
                "bear_case_and_invalidation": bear_combined,
                "audit": audit_rec,
            }
        )

    # 最終確定性重排：可執行買進 (非 WAIT_OBSERVE) 優先 ➔ 權重降冪 ➔ AI #3 尾端名次升冪 ➔ 分數降冪
    def _final_pick_sort_key(pair: tuple[int, dict]) -> tuple[int, float, float, float, int]:
        orig_i, p = pair
        sid_k = str(p.get("stock_id") or "")
        aud_k = p.get("audit") if isinstance(p.get("audit"), Mapping) else {}
        tactic_k = str(aud_k.get("Execution_Tactic") or "")
        is_wait_k = 1 if tactic_k == "WAIT_OBSERVE" else 0
        w_k = float(_parse_optional_num(aud_k.get("Allocation_Weight_Pct")) or 0.0)
        s_rank_raw = _parse_optional_num((s_by_sid.get(sid_k) or {}).get("rank"))
        ai3_rank_k = float(s_rank_raw) if (s_rank_raw is not None and s_rank_raw > 0) else float(10_000 + orig_i)
        score_k = float(_parse_optional_num(p.get("score")) or 0.0)
        return (is_wait_k, -w_k, ai3_rank_k, -score_k, orig_i)

    top_picks_final = [p for _, p in sorted(enumerate(top_picks_final), key=_final_pick_sort_key)]
    cio_exp_raw = s_parsed.get("recommended_total_exposure_pct") if isinstance(s_parsed, dict) else None
    rec_exp_pct, exposure_guard_note = resolve_effective_total_exposure_pct(
        cio_exp_raw, market_regime, market_light=resolved_light
    )
    if exposure_guard_note:
        logger.info("CIO total exposure clamped: %s", exposure_guard_note)
    top_picks_final = enforce_cio_portfolio_constraints(
        top_picks_final,
        audit_records,
        recommended_total_exposure_pct=rec_exp_pct,
        market_light=resolved_light,
        taxonomy_records=_tax_records,
        enforce_sector_weight_cap=enforce_sector_weight_cap,
    )
    # 若組合層風控將部分標的降載歸零為 WAIT_OBSERVE，須再次重排確保有積極權重者優先於 0% 標的
    top_picks_final = [p for _, p in sorted(enumerate(top_picks_final), key=_final_pick_sort_key)]
    for final_idx, pick_obj in enumerate(top_picks_final, start=1):
        pick_obj["rank"] = final_idx

    m_comment = (
        str(s_parsed.get("market_comment") or "")
        if isinstance(s_parsed, dict)
        else ""
    ) or str(q_parsed.get("selection_summary") or "")
    if rec_exp_pct is not None and f"{rec_exp_pct}%" not in m_comment:
        m_comment = f"【建議總持倉水位：{rec_exp_pct}%】{m_comment}"

    final_decision = {
        "generated_at": night_generated_at,
        "market_light": (
            str(s_parsed.get("market_light") or "") if isinstance(s_parsed, dict) else ""
        )
        or str((market_regime or {}).get("light", "🟡黃燈")),
        "recommended_total_exposure_pct": rec_exp_pct,
        "exposure_guard_note": exposure_guard_note,
        "market_comment": m_comment,
        "cross_stock_pk_reasoning": sanitize_public_text(q_parsed.get("cross_stock_pk_reasoning") or ""),
        "selection_summary": sanitize_public_text(q_parsed.get("selection_summary") or ""),
        "top_picks": top_picks_final,
        "watchlist": watchlist_items,
        "avoid": avoid_items,
    }

    # 訊號留痕寫入 signal_audit.db（SASD v7.0：支援彈性劇本、反事實結算與 CIO_VETO 獨立追蹤）
    if record_signal_audit and bool(_cfg(config, "enable_signal_audit", False)) and not dry_run:
        _record_v62_decision_signals(
            config=config,
            output_root=daily_dir.parent,
            target_date=target_date,
            strategy_id="rebound_2200" if is_rebound else "alignment_2130",
            market_regime=market_regime,
            top_picks=top_picks_final,
            watchlist=watchlist_items,
            avoid=avoid_items,
            cio_veto=cio_veto_items,
            row_map=row_map,
            close_map=close_map,
            tech_packages=tech_packages,
            audit_records=audit_records,
        )

    return final_decision, audit_records, s_raw or q_raw, s_model_ver


execute_v70_committee_pipeline = execute_v61_quality_and_strategic_pipeline


def _resolve_regime_state_code(market_regime: Mapping[str, object] | None) -> str:
    if isinstance(market_regime, Mapping):
        rq = market_regime.get("regime_quota")
        if isinstance(rq, Mapping):
            code = str(rq.get("regime_state") or rq.get("regime") or "").strip()
            if code:
                return code
        light_txt = str(market_regime.get("light") or "")
        if "🟢" in light_txt:
            return "GREEN_BULL"
        if "🔴" in light_txt:
            return "RED_DEFENSIVE"
    return "YELLOW_ROTATION"


def _record_v62_decision_signals(
    *,
    config: Mapping[str, object],
    output_root: Path,
    target_date: date,
    strategy_id: str,
    market_regime: Mapping[str, object] | None,
    top_picks: Sequence[Mapping[str, object]],
    watchlist: Sequence[Mapping[str, object]],
    avoid: Sequence[Mapping[str, object]],
    row_map: Mapping[str, Mapping[str, object]],
    cio_veto: Sequence[Mapping[str, object]] = (),
    close_map: Mapping[str, float] | None = None,
    tech_packages: Mapping[str, Mapping[str, object]] | None = None,
    audit_records: Mapping[str, Mapping[str, object]] | None = None,
) -> int:
    """將 Top Picks / CIO_VETO / Watchlist / Avoid 留痕寫入 `signal_audit.db`（SASD v7.0）。"""
    try:
        from signal_audit_service import (
            CATEGORY_AVOID,
            CATEGORY_CIO_VETO,
            CATEGORY_TOP_PICK,
            CATEGORY_WATCHLIST,
            GRADE_REJECT_TRAP,
            SIGNAL_RIGHT_BREAKOUT,
            SIGNAL_STYLE_B_PULLBACK,
            SignalAuditStore,
            parse_plan_price,
        )

        store = SignalAuditStore(_resolve_audit_db_path(config, output_root))
        regime_str = _resolve_regime_state_code(market_regime)
        sig_date_str = target_date.isoformat()
        pkgs = tech_packages or {}
        audits = audit_records or {}
        closes = close_map or {}
        recorded = 0
        seen_sids: set[str] = set()

        def _lookup_close(sid: str) -> float:
            pkg_c = _parse_optional_num((pkgs.get(sid) or {}).get("close_t"))
            if pkg_c and pkg_c > 0:
                return float(pkg_c)
            row_c = _parse_optional_num((row_map.get(sid) or {}).get("close"))
            if row_c and row_c > 0:
                return float(row_c)
            map_c = _parse_optional_num(closes.get(sid))
            return float(map_c) if (map_c and map_c > 0) else 0.0

        def _lookup_name_sector(sid: str, item: Mapping[str, object]) -> tuple[str, str]:
            row = row_map.get(sid) or {}
            sname = str(item.get("stock_name") or row.get("stock_name") or sid).strip()
            sector = str(
                item.get("sector")
                or row.get("sub_industry")
                or row.get("industry_category")
                or ""
            ).strip()
            return sname, sector

        for pick_it in top_picks:
            sid = str(pick_it.get("stock_id") or "").strip()
            if not sid:
                continue
            close_v = _lookup_close(sid)
            if close_v <= 0:
                continue
            pkg = pkgs.get(sid) or {}
            aud = audits.get(sid) or (pick_it.get("audit") if isinstance(pick_it.get("audit"), Mapping) else {}) or {}
            sname, sector = _lookup_name_sector(sid, pick_it)

            t1_p = _parse_optional_num(aud.get("Tier1_Entry_Price")) or parse_plan_price(
                aud.get("Tier1_Entry_Plan"),
                close_ref=close_v,
                fallback=_parse_optional_num(pkg.get("tier1_price"))
                or parse_plan_price(pkg.get("tier1_default"), close_ref=close_v)
                or round(close_v * 0.985, 2),
            )
            t2_p = _parse_optional_num(aud.get("Tier2_Entry_Price")) or parse_plan_price(
                aud.get("Tier2_Entry_Plan"),
                close_ref=close_v,
                fallback=_parse_optional_num(pkg.get("tier2_price"))
                or parse_plan_price(pkg.get("tier2_default"), close_ref=close_v),
            )
            t3_p = _parse_optional_num(aud.get("Tier3_Entry_Price")) or parse_plan_price(
                aud.get("Tier3_Entry_Plan"),
                close_ref=close_v,
                fallback=_parse_optional_num(pkg.get("tier3_price"))
                or parse_plan_price(pkg.get("tier3_default"), close_ref=close_v),
            )
            # CIO 已定稿分批（Entry_Tranches）時以其為唯一依據：單點／兩批策略不得以量化預設階梯補齊不存在之第 2／3 批
            cio_tranche_px = tranche_prices_by_slot(aud.get("Entry_Tranches"))
            if cio_tranche_px is not None:
                t1_p = cio_tranche_px[0] or t1_p
                t2_p, t3_p = cio_tranche_px[1], cio_tranche_px[2]
            valid_tiers = [p for p in (t1_p, t2_p, t3_p) if p is not None and p > 0]
            zone_low = min(valid_tiers) if valid_tiers else None
            zone_high = max(valid_tiers) if valid_tiers else None

            chase_p = parse_plan_price(
                aud.get("Chase_Limit_Price"),
                close_ref=close_v,
                fallback=_parse_optional_num(pkg.get("chase_limit_price")) or close_v,
            ) or close_v
            sl_p = parse_plan_price(
                aud.get("Hard_Stop_Loss") or pick_it.get("stop_loss_price"),
                close_ref=close_v,
                fallback=_parse_optional_num(pkg.get("hard_stop_loss")) or round(close_v * 0.92, 2),
                pick="low",
            ) or round(close_v * 0.92, 2)
            tp1_p = parse_plan_price(
                aud.get("TP1_Target_Or_POC") or pick_it.get("target_price_1"),
                close_ref=close_v,
                fallback=_parse_optional_num(pkg.get("tp1_price")) or round(close_v * 1.10, 2),
            ) or round(close_v * 1.10, 2)
            tp2_p = _parse_optional_num(aud.get("TP2_Target_Price")) or parse_plan_price(
                pick_it.get("target_price_2"), close_ref=close_v, fallback=None
            )
            if tp2_p is not None and tp2_p <= tp1_p:
                tp2_p = None

            entry_ref = t1_p or close_v
            rr_num = _parse_optional_num(aud.get("Deterministic_RR"))
            if rr_num is None and entry_ref > sl_p:
                rr_num = round((tp1_p - entry_ref) / (entry_ref - sl_p), 2)

            tranches_raw = aud.get("Entry_Tranches")
            tranches_json_str = (
                json.dumps(tranches_raw, ensure_ascii=False)
                if isinstance(tranches_raw, list) and tranches_raw
                else None
            )
            pb_code = str(aud.get("Execution_Playbook") or aud.get("Execution_Tactic") or "THREE_TIER_LADDER")
            sig_type = (
                SIGNAL_RIGHT_BREAKOUT
                if pb_code == "DIRECT_MARKET_ENTRY"
                else SIGNAL_STYLE_B_PULLBACK
            )

            store.record_signal(
                {
                    "signal_date": sig_date_str,
                    "strategy_id": strategy_id,
                    "pick_category": CATEGORY_TOP_PICK,
                    "stock_id": sid,
                    "stock_name": sname,
                    "sector_name": sector,
                    "regime_state": regime_str,
                    "scanner_signal_type": sig_type,
                    "ai_verdict_grade": str(aud.get("Audit_Grade") or "S_TIER_CORE"),
                    "execution_strategy_type": str(aud.get("Execution_Tactic") or pb_code),
                    "execution_playbook": pb_code,
                    "entry_tranches_json": tranches_json_str,
                    "red_team_severity": str(aud.get("Red_Team_Severity") or "") or None,
                    "timing_regime": str(aud.get("Timing_Regime") or "") or None,
                    "close_t": close_v,
                    "tier1_entry_price": t1_p,
                    "tier2_entry_price": t2_p,
                    "tier3_entry_price": t3_p,
                    "ideal_buy_zone_low": zone_low,
                    "ideal_buy_zone_high": zone_high,
                    "chase_limit_price": chase_p,
                    "hard_stop_loss": sl_p,
                    "tp1_price": tp1_p,
                    "tp2_price": tp2_p,
                    "deterministic_rr_ratio": rr_num or 0.0,
                }
            )
            seen_sids.add(sid)
            recorded += 1

        for v_it in cio_veto:
            sid = str(v_it.get("stock_id") or "").strip()
            if not sid or sid in seen_sids:
                continue
            close_v = _lookup_close(sid)
            if close_v <= 0:
                continue
            sname, sector = _lookup_name_sector(sid, v_it)
            store.record_signal(
                {
                    "signal_date": sig_date_str,
                    "strategy_id": strategy_id,
                    "pick_category": CATEGORY_CIO_VETO,
                    "stock_id": sid,
                    "stock_name": sname,
                    "sector_name": sector,
                    "regime_state": regime_str,
                    "scanner_signal_type": SIGNAL_RIGHT_BREAKOUT,
                    "ai_verdict_grade": "CIO_VETO",
                    "execution_strategy_type": "VETO_DEMOTE",
                    "execution_playbook": "VETO_DEMOTE",
                    "red_team_severity": str(v_it.get("red_team_severity") or "") or None,
                    "timing_regime": str(v_it.get("timing_regime") or "") or None,
                    "close_t": close_v,
                    "chase_limit_price": round(close_v, 2),
                    "hard_stop_loss": round(close_v * 0.92, 2),
                    "tp1_price": round(close_v * 1.10, 2),
                    "deterministic_rr_ratio": 0.0,
                }
            )
            seen_sids.add(sid)
            recorded += 1

        for w_it in watchlist:
            sid = str(w_it.get("stock_id") or "").strip()
            if not sid or sid in seen_sids:
                continue
            close_v = _lookup_close(sid)
            if close_v <= 0:
                continue
            sname, sector = _lookup_name_sector(sid, w_it)
            row = row_map.get(sid) or {}
            ma17_v = _parse_optional_num(row.get("MA17"))
            buy_hi = round(ma17_v, 2) if (ma17_v and 0 < ma17_v < close_v) else round(close_v * 0.97, 2)
            store.record_signal(
                {
                    "signal_date": sig_date_str,
                    "strategy_id": strategy_id,
                    "pick_category": CATEGORY_WATCHLIST,
                    "stock_id": sid,
                    "stock_name": sname,
                    "sector_name": sector,
                    "regime_state": regime_str,
                    "scanner_signal_type": SIGNAL_STYLE_B_PULLBACK,
                    "ai_verdict_grade": "WATCHLIST",
                    "execution_strategy_type": "WATCHLIST_WAIT",
                    "close_t": close_v,
                    "ideal_buy_zone_low": round(buy_hi * 0.98, 2),
                    "ideal_buy_zone_high": buy_hi,
                    "chase_limit_price": round(close_v, 2),
                    "hard_stop_loss": round(close_v * 0.92, 2),
                    "tp1_price": round(close_v * 1.10, 2),
                    "deterministic_rr_ratio": 0.0,
                }
            )
            seen_sids.add(sid)
            recorded += 1

        for a_it in avoid:
            sid = str(a_it.get("stock_id") or "").strip()
            if not sid or sid in seen_sids:
                continue
            close_v = _lookup_close(sid)
            if close_v <= 0:
                continue
            sname, sector = _lookup_name_sector(sid, a_it)
            store.record_signal(
                {
                    "signal_date": sig_date_str,
                    "strategy_id": strategy_id,
                    "pick_category": CATEGORY_AVOID,
                    "stock_id": sid,
                    "stock_name": sname,
                    "sector_name": sector,
                    "regime_state": regime_str,
                    "scanner_signal_type": SIGNAL_RIGHT_BREAKOUT,
                    "ai_verdict_grade": GRADE_REJECT_TRAP,
                    "execution_strategy_type": "NO_TRADE",
                    "close_t": close_v,
                    "chase_limit_price": round(close_v * 1.03, 2),
                    "hard_stop_loss": round(close_v * 0.92, 2),
                    "tp1_price": round(close_v * 1.08, 2),
                    "deterministic_rr_ratio": 0.0,
                }
            )
            seen_sids.add(sid)
            recorded += 1

        return recorded
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 訊號留痕寫入失敗（略過）：{exc}")
        return 0


def wantgoo_chart_url(stock_id: str) -> str:
    """回傳玩股網個股技術線圖直達連結（上市與上櫃網址一致）。"""
    return f"https://www.wantgoo.com/stock/{str(stock_id).strip()}/technical-chart"


def _extract_trade_levels_for_chart(
    decision: Mapping[str, object] | None,
    audit_records: Mapping[str, Mapping[str, object]] | None,
    stock_id: str,
) -> dict[str, float] | None:
    """提取個股之 TP1 / TP2 / 低接支撐區 / 硬停損數值，供 K 線圖疊加水平標線。"""
    if not decision:
        return None
    top_picks = decision.get("top_picks")
    if not isinstance(top_picks, Sequence):
        return None
    target_pick = next(
        (p for p in top_picks if isinstance(p, Mapping) and str(p.get("stock_id")) == str(stock_id)),
        None,
    )
    if target_pick is None:
        return None

    from signal_audit_service import parse_plan_price

    aud = (audit_records or {}).get(str(stock_id)) or (
        target_pick.get("audit") if isinstance(target_pick.get("audit"), Mapping) else {}
    ) or {}
    levels: dict[str, float] = {}
    tp1 = _parse_optional_num(aud.get("TP1_Target_Or_POC")) or parse_plan_price(target_pick.get("target_price_1"))
    tp2 = _parse_optional_num(aud.get("TP2_Target_Price")) or parse_plan_price(target_pick.get("target_price_2"))
    sl = _parse_optional_num(aud.get("Hard_Stop_Loss")) or parse_plan_price(
        target_pick.get("stop_loss_price"), pick="low"
    )
    tiers = [
        p
        for p in (
            _parse_optional_num(aud.get("Tier1_Entry_Price")) or parse_plan_price(aud.get("Tier1_Entry_Plan")),
            _parse_optional_num(aud.get("Tier2_Entry_Price")) or parse_plan_price(aud.get("Tier2_Entry_Plan")),
            _parse_optional_num(aud.get("Tier3_Entry_Price")) or parse_plan_price(aud.get("Tier3_Entry_Plan")),
        )
        if p is not None and p > 0
    ]
    if tp1 and tp1 > 0:
        levels["tp1"] = float(tp1)
    if tp2 and tp2 > 0 and (not tp1 or tp2 > tp1):
        levels["tp2"] = float(tp2)
    if sl and sl > 0:
        levels["stop_loss"] = float(sl)
    if tiers:
        levels["buy_zone_low"] = float(min(tiers))
        levels["buy_zone_high"] = float(max(tiers))
    return levels or None


# --------------------------------------------------------------------------- #
# Stage 4: report, persistence, Discord
# --------------------------------------------------------------------------- #
def chart_url(stock_id: str) -> str | None:
    owner_repo = (os.getenv("GITHUB_REPO", "") or "").strip().split("/")
    if len(owner_repo) != 2 or not all(owner_repo):
        return None
    owner, repo = owner_repo
    if repo.lower() == f"{owner}.github.io".lower():
        return f"https://{owner}.github.io/charts/{stock_id}.html"
    return f"https://{owner}.github.io/{repo}/charts/{stock_id}.html"


def _links(stock_id: str, war_room_url: str | None) -> str:
    parts = [f"[📈 玩股網技術線圖]({wantgoo_chart_url(stock_id)})"]
    if war_room_url:
        parts.append(f"[📊 全方位戰情室（含財報+K線）]({war_room_url})")
    else:
        chart = chart_url(stock_id)
        if chart:
            parts.append(f"[📈 K 線圖]({chart})")
    return " ｜ ".join(parts)


def _row_lookup(frame: pd.DataFrame) -> dict[str, dict[str, object]]:
    return {str(r["stock_id"]): r for r in frame.to_dict("records")}


def format_compact_pick_notification(
    target_date: date,
    decision: dict | None,
    frame: pd.DataFrame,
    *,
    total_signals: int,
    analyzed_count: int = 0,
    audit_records: Mapping[str, Mapping[str, object]] | None = None,
    market_regime: Mapping[str, object] | None = None,
    title_label: str = "AI 嚴選進場決策快報",
    weekly_summary_md: str = "",
) -> list[str]:
    """精簡單則 Discord 作戰通知卡片（完整 AI 理由、觀察/避開名單與歷史對答案導流至戰情總部）。"""
    from github_uploader import get_github_pages_base_url
    from signal_audit_service import parse_plan_price

    rows = _row_lookup(frame)
    portal_base = get_github_pages_base_url()
    top_picks = list((decision or {}).get("top_picks") or [])
    watchlist = list((decision or {}).get("watchlist") or [])
    avoid = list((decision or {}).get("avoid") or [])
    audits = audit_records or {}

    lines: list[str] = []
    if portal_base:
        lines.append(f"🌐 [開啟今日量化戰情總部]({portal_base}/?date={target_date.isoformat()})")
    lines.append(
        f"🎯 **【{title_label}】{target_date.isoformat()}**"
        f"｜候選 {total_signals} ➔ 深度 {analyzed_count} ➔ 嚴選 **{len(top_picks)} 檔**"
    )
    lines.append("※ 本報為台股盤後基本面與結構基準藍圖（不含當晚美股波動）；次日開盤前請自行留意美股收盤與突發重訊。")

    regime_parts: list[str] = []
    if market_regime and market_regime.get("light"):
        light_s = str(market_regime.get("light")).strip()
        status_s = str(market_regime.get("status") or "").split("（")[0].strip()
        regime_parts.append(f"{light_s} {status_s}".strip())
    rec_exp = (decision or {}).get("recommended_total_exposure_pct")
    if rec_exp is not None and rec_exp != "":
        regime_parts.append(f"建議總持倉 {rec_exp}%")
    if regime_parts:
        lines.append("🚦 " + " ｜ ".join(regime_parts))

    if decision is None:
        lines.append("⚠️ AI 輸出解析異常，請至戰情總部或本地日誌檢視。")
    elif not top_picks:
        lines.append(f"🛡️ **今日防禦空手觀望（0 檔嚴選）**｜觀察 {len(watchlist)} 檔・避開 {len(avoid)} 檔（詳見戰情總部）")
    else:
        for idx, pick in enumerate(top_picks, start=1):
            sid = str(pick.get("stock_id") or "")
            row = rows.get(sid, {})
            sname = str(pick.get("stock_name") or row.get("stock_name") or "").strip()
            rank_emoji = _RANK_EMOJI.get(pick.get("rank", idx), "🏅")
            score = pick.get("score", "N/A")
            aud = audits.get(sid) or (pick.get("audit") if isinstance(pick.get("audit"), Mapping) else {}) or {}
            w_pct = aud.get("Allocation_Weight_Pct")
            w_part = f"｜權重 {w_pct}%" if w_pct not in (None, "") else ""

            t1 = _parse_optional_num(aud.get("Tier1_Entry_Price")) or parse_plan_price(aud.get("Tier1_Entry_Plan"))
            t2 = _parse_optional_num(aud.get("Tier2_Entry_Price")) or parse_plan_price(aud.get("Tier2_Entry_Plan"))
            t3 = _parse_optional_num(aud.get("Tier3_Entry_Price")) or parse_plan_price(aud.get("Tier3_Entry_Plan"))
            tp1 = _parse_optional_num(aud.get("TP1_Target_Or_POC")) or parse_plan_price(pick.get("target_price_1"))
            sl = _parse_optional_num(aud.get("Hard_Stop_Loss")) or parse_plan_price(pick.get("stop_loss_price"), pick="low")

            tiers_txt = " / ".join(f"{p:.1f}" for p in (t1, t2, t3) if p is not None)
            plan_parts: list[str] = []
            if tiers_txt:
                plan_parts.append(f"低接 `{tiers_txt}`")
            if tp1 is not None:
                plan_parts.append(f"TP1 `{tp1:.1f}`")
            if sl is not None:
                plan_parts.append(f"停損 `{sl:.1f}`")
            plan_parts.append(f"[📈玩股網]({wantgoo_chart_url(sid)})")

            lines.append(f"{rank_emoji} **#{pick.get('rank', idx)} `{sid}` {sname}**（分 {score}{w_part}）")
            lines.append("   └ " + "｜".join(plan_parts))

        lines.append(
            f"👀 次佳觀察 {len(watchlist)} 檔 ｜ ⚠️ 建議避開 {len(avoid)} 檔"
            "（完整理由、財報戰情室與歷史對答案請點上方總部）"
        )

    out = ["\n".join(lines)[:DISCORD_CHUNK_LIMIT]]
    if weekly_summary_md:
        out.append(weekly_summary_md[:DISCORD_CHUNK_LIMIT])
    return out


def format_pick_report(
    target_date: date,
    decision: dict | None,
    raw_text: str,
    frame: pd.DataFrame,
    results: Mapping[str, Mapping[str, object]],
    failures: list[tuple[str, str]],
    *,
    total_signals: int,
    skipped: int,
    model: str,
    model_version: str = "",
    market_regime: Mapping[str, object] | None = None,
    title_label: str = "AI 嚴選進場決策報告",
) -> list[str]:
    """Render Discord messages (each <= DISCORD_CHUNK_LIMIT chars)."""
    from github_uploader import get_github_pages_base_url

    rows = _row_lookup(frame)
    top_count = len(decision["top_picks"]) if decision else 0
    portal_base = get_github_pages_base_url()
    portal_line = (
        f"🌐 [開啟今日量化戰情總部]({portal_base}/?date={target_date.isoformat()})\n"
        if portal_base
        else ""
    )
    heading = (
        f"{portal_line}"
        f"🎯 【{title_label}】{target_date.isoformat()}"
        f"\n候選訊號股 {total_signals} 檔 ➔ 深度分析 {len(results)} 檔 ➔ 嚴選 {top_count} 檔"
        f"｜決策模型：Vertex AI ({model})"
        + (f"｜分析模型：{model_version}" if model_version else "")
    )
    if market_regime and market_regime.get("summary"):
        heading += f"\n🚦 大盤紅綠燈：{market_regime['summary']}"
        if "🔴" in str(market_regime.get("light", "")):
            heading += "\n🛡️ **空頭防禦警示**：目前大盤跌破 45MA 且下彎，請縮小部位、嚴格過濾基本面與現金流並收緊停損！"
    heading += "\n※ 本報為台股盤後基本面與結構基準藍圖（不含當晚美股波動）；次日開盤前請自行留意美股收盤與突發重訊。"
    blocks: list[str] = []

    def name_of(stock_id: str) -> str:
        row = rows.get(stock_id, {})
        return f"{stock_id} {row.get('stock_name', '')}".strip()

    if decision is None:
        blocks.append("⚠️ AI 輸出無法解析為結構化格式，以下為原始回覆：\n" + raw_text.strip()[:3000])
    else:
        if decision["market_comment"]:
            blocks.append(f"📝 {decision['market_comment']}")
        if not decision["top_picks"]:
            blocks.append(f"🏆 {NO_PICK_MESSAGE}（寧缺勿濫）。")
        for pick in decision["top_picks"]:
            stock_id = pick["stock_id"]
            row = rows.get(stock_id, {})
            report = results.get(stock_id, {}).get("report")
            verdict = str(pick.get("outlook_verdict", "無資料"))
            emoji = _VERDICT_EMOJI.get(verdict, "⚪")
            vol_str = _fmt_volume_line(row)
            vol_line = [f"量能：{vol_str}"] if vol_str != "無成交量資料" else []

            tactical_type = str(pick.get("tactical_type", "")).strip()
            tp1 = str(pick.get("target_price_1", "")).strip()
            tp2 = str(pick.get("target_price_2", "")).strip()
            sl = str(pick.get("stop_loss_price", "")).strip()
            tactical_lines: list[str] = []
            if tactical_type:
                tactical_lines.append(f"定位：{tactical_type}")
            if tp1 or tp2 or sl:
                parts_tp = []
                if tp1:
                    parts_tp.append(f"第一目標價 {tp1}")
                if tp2:
                    parts_tp.append(f"第二目標價 {tp2}")
                if sl:
                    parts_tp.append(f"嚴格停損 {sl}")
                tactical_lines.append("測幅：" + "｜".join(parts_tp))

            entry_trigger = str(pick.get("entry_zone_and_trigger", "")).strip()
            entry_lines = [f"進場觸發：{entry_trigger}"] if entry_trigger else []
            tax_line = [str(row["taxonomy_badge"])] if row.get("taxonomy_badge") else []

            if row.get("support_ma") and row.get("high_60d") is not None:
                price_line = (
                    f"收盤 {_num(row.get('close'))}｜60日高 {_num(row.get('high_60d'))}"
                    f"（跌 {_num(row.get('drop_amount'))}元/-{_num(row.get('drop_pct'))}%）"
                    f"｜支撐 {row.get('support_ma')} {_num(row.get('support_price'))}"
                    f"｜17MA目標 {_num(row.get('target_ma17'))}（+{_num(row.get('potential_return_pct'))}%）"
                )
            else:
                price_line = (
                    f"收盤 {_num(row.get('close'))}｜17MA {_num(row.get('MA17'))}（短線支撐）"
                    f"｜45MA {_num(row.get('MA45'))}（波段防守）｜{row.get('signal', '')}"
                    f"｜連 {row.get('streak', 1)} 日"
                )

            blocks.append(
                "\n".join(
                    [
                        f"{_RANK_EMOJI.get(pick['rank'], '🏅')} #{pick['rank']} {name_of(stock_id)}"
                        f"｜推薦分 {pick.get('score', 'N/A')}｜法說展望 {emoji}{verdict}",
                        price_line,
                        *tax_line,
                        *vol_line,
                        *tactical_lines,
                        *entry_lines,
                        *format_audit_lines(pick),
                        f"理由（藍軍）：{pick.get('bull_thesis') or pick.get('thesis', '')}",
                        f"風險與失效（紅軍）：{pick.get('bear_case_and_invalidation') or pick.get('risk', '')}",
                        _links(stock_id, getattr(report, "war_room_url", None)),
                    ]
                ).rstrip()
            )
        if decision["watchlist"]:
            lines = ["👀 次佳觀察名單"]
            lines += [f"- {name_of(i['stock_id'])}：{i.get('reason', '')}" for i in decision["watchlist"]]
            blocks.append("\n".join(lines))
        if decision["avoid"]:
            lines = ["⚠️ 訊號背離／建議避開（切勿單看均線追高）"]
            lines += [f"- {name_of(i['stock_id'])}：{i.get('reason', '')}" for i in decision["avoid"]]
            blocks.append("\n".join(lines))

    footer = []
    if skipped:
        footer.append(f"ℹ️ 另有 {skipped} 檔因超過候選上限未進入深度分析。")
    if failures:
        footer.append(
            "❗ 分析失敗／財報不足：" + "、".join(f"{sid}（{reason[:30]}）" for sid, reason in failures)
        )
    if footer:
        blocks.append("\n".join(footer))
    blocks.append("本報告僅為資料整理與 AI 輔助評選，非投資建議。")

    chunks: list[str] = []
    continuation_heading = heading + "\n（續）"
    current = heading

    def _flush_and_reset() -> None:
        nonlocal current
        chunks.append(current)
        current = continuation_heading

    for block in blocks:
        if len(current) + len(block) + 2 <= DISCORD_CHUNK_LIMIT:
            current += "\n\n" + block
            continue
        if current not in (heading, continuation_heading):
            _flush_and_reset()
        if len(current) + len(block) + 2 <= DISCORD_CHUNK_LIMIT:
            current += "\n\n" + block
            continue
        # Block exceeds remaining chunk space even on a fresh chunk; split by lines.
        sep = "\n\n"
        budget = max(1, DISCORD_CHUNK_LIMIT - len(continuation_heading) - 2)
        for line in block.splitlines():
            pieces = _split_text_to_limit(line, budget) if len(line) > budget else [line]
            for piece in pieces:
                if len(current) + len(sep) + len(piece) > DISCORD_CHUNK_LIMIT and current not in (
                    heading,
                    continuation_heading,
                ):
                    _flush_and_reset()
                    sep = "\n\n"
                current += sep + piece
                sep = "\n"
    chunks.append(current)
    return chunks


def _split_text_to_limit(text: str, limit: int) -> list[str]:
    """Split text into chunks of at most ``limit`` characters, preferring line boundaries."""
    if limit <= 0:
        raise ValueError("limit must be positive")
    if len(text) <= limit:
        return [text]

    parts: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(line) > limit:
            if current:
                parts.append(current.rstrip("\n"))
                current = ""
            stripped = line.rstrip("\n")
            for idx in range(0, len(stripped), limit):
                parts.append(stripped[idx : idx + limit])
            continue
        if len(current) + len(line) > limit:
            parts.append(current.rstrip("\n"))
            current = line
        else:
            current += line
    if current:
        parts.append(current.rstrip("\n"))
    return [part for part in parts if part] or [text[:limit]]


def _trim_reply_continuation(content: str, *, marker: str = "（續）", scan_lines: int = 50) -> str:
    """Trim repeated heading for continuation chunks.

    The scheduled reports may build continuation chunks as "<heading>\n（續）\n...".
    When we are replying to the first message via message_reference, the heading is
    already visible in the reply preview, so we strip everything up to and
    including the marker line.
    """

    lines = content.splitlines()
    for idx, line in enumerate(lines[:scan_lines]):
        if line.strip() == marker:
            trimmed = "\n".join(lines[idx + 1 :]).lstrip("\n")
            return trimmed or content
    return content


def post_messages_to_discord(messages: list[str], channel_id: str, bot_token: str) -> int:
    if not channel_id.isdigit():
        raise ValueError("stock_channel_id 必須是 Discord 頻道 ID 數字。")
    if not bot_token.strip():
        raise ValueError("DISCORD_TOKEN (or BOT_TOKEN) is required to post the report.")
    sent = 0
    first_message_id: str | None = None
    for index, content in enumerate(messages):
        content_to_send = content
        if index > 0 and first_message_id:
            content_to_send = _trim_reply_continuation(content)
        parts = _split_text_to_limit(content_to_send, DISCORD_MAX_MESSAGE_LENGTH)

        for part_idx, part in enumerate(parts):
            payload_dict: dict[str, Any] = {
                "content": part,
                "flags": 4,
            }
            if sent > 0 and first_message_id:
                payload_dict["message_reference"] = {
                    "message_id": str(first_message_id),
                    "fail_if_not_exists": False,
                }
                payload_dict["allowed_mentions"] = {"replied_user": False}

            request = Request(
                f"{DISCORD_API_BASE_URL}/channels/{channel_id}/messages",
                data=json.dumps(payload_dict, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Authorization": f"Bot {bot_token.strip()}",
                    "Content-Type": "application/json",
                    "User-Agent": "DiscordService (alignment AI picker)",
                },
                method="POST",
            )
            try:
                with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                    if response.status not in (200, 201):
                        raise RuntimeError(f"Discord returned unexpected HTTP status {response.status}.")
                    resp_body = response.read()
                    if isinstance(resp_body, bytes):
                        resp_text = resp_body.decode("utf-8", errors="replace")
                    elif isinstance(resp_body, str):
                        resp_text = resp_body
                    else:
                        resp_text = ""
                    try:
                        resp_data = json.loads(resp_text) if resp_text else {}
                        if sent == 0 and isinstance(resp_data, dict) and resp_data.get("id"):
                            first_message_id = str(resp_data["id"])
                    except Exception:
                        pass
            except HTTPError as error:
                body = error.read().decode("utf-8", errors="replace")
                raise RuntimeError(f"Discord rejected the report (HTTP {error.code}): {body}") from error
            except URLError as error:
                raise RuntimeError(f"Failed to reach Discord: {error.reason}") from error
            sent += 1
            if part_idx + 1 < len(parts) or index + 1 < len(messages):
                time.sleep(DISCORD_POST_PAUSE_SECONDS)
    return sent


def _atomic_write_text(path: Path, text: str) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def build_pick_rows(
    target_date: date,
    decision: dict,
    frame: pd.DataFrame,
    results: Mapping[str, Mapping[str, object]],
    audit_records: Mapping[str, Mapping[str, object]] | None = None,
) -> list[dict[str, object]]:
    """Rows for AI_Daily_Picks (including SASD v5.4.0 Phase 1 deterministic audit columns)."""
    rows = _row_lookup(frame)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    output: list[dict[str, object]] = []

    def _stage1_summary_dict(stock_id: str) -> dict[str, object]:
        summary = str(results.get(stock_id, {}).get("summary", ""))
        try:
            parsed = json.loads(summary)
            return parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, ValueError):
            return {}

    def fundamental_score(stock_id: str) -> object:
        return _stage1_summary_dict(stock_id).get("score", "")

    def entry_thesis(item: Mapping[str, object]) -> str:
        from ai_committee_schemas import sanitize_public_text

        bull = sanitize_public_text(item.get("bull_thesis") or item.get("thesis") or item.get("reason") or "")
        entry = sanitize_public_text(item.get("entry_zone_and_trigger", "") or "")
        return f"【進場】{entry}｜{bull}" if entry else bull

    def build(category: str, rank: object, item: Mapping[str, object]) -> dict[str, object]:
        stock_id = str(item["stock_id"])
        row = rows.get(stock_id, {})
        report = results.get(stock_id, {}).get("report")
        s1_dict = _stage1_summary_dict(stock_id)
        s1_plan = s1_dict.get("trade_plan") if isinstance(s1_dict.get("trade_plan"), Mapping) else {}
        is_actionable = category in ("TOP_PICK", "WATCHLIST")
        audit_map: Mapping[str, object] = (
            item.get("audit")
            if isinstance(item.get("audit"), Mapping)
            else ((audit_records or {}).get(stock_id) or {})
        )

        tactical_type = (
            str(item.get("tactical_type") or (s1_plan.get("tactical_type") if is_actionable else "") or "").strip()
        )
        tp1 = str(item.get("target_price_1") or (s1_plan.get("target_price_1") if is_actionable else "") or "").strip()
        tp2 = str(item.get("target_price_2") or (s1_plan.get("target_price_2") if is_actionable else "") or "").strip()
        sl = str(item.get("stop_loss_price") or (s1_plan.get("stop_loss_price") if is_actionable else "") or "").strip()
        risk_val = (
            str(
                item.get("bear_case_and_invalidation")
                or item.get("risk")
                or (s1_plan.get("invalidation") if category == "WATCHLIST" else "")
                or ""
            ).strip()
        )
        raw_triggers = audit_map.get("Invalidation_Triggers", "")
        if isinstance(raw_triggers, (list, tuple)):
            triggers_str = "；".join(str(t) for t in raw_triggers if str(t).strip())
        else:
            triggers_str = str(raw_triggers or "").strip()

        def _audit_cell(key: str) -> object:
            val = audit_map.get(key, "")
            return "" if val is None else val

        return {
            "pk_key": f"{target_date.isoformat()}_{stock_id}",
            "scan_date": target_date.isoformat(),
            "rank": rank,
            "category": category,
            "stock_id": stock_id,
            "stock_name": row.get("stock_name", ""),
            "industry_category": row.get("industry_category", ""),
            "close_at_pick": row.get("close", ""),
            "ma17_at_pick": row.get("MA17", ""),
            "ma45_at_pick": row.get("MA45", ""),
            "signal_type": row.get("signal", ""),
            "ma17_trend": row.get("ma17_trend", ""),
            "streak_days": row.get("streak", ""),
            "fundamental_score": fundamental_score(stock_id),
            "final_pick_score": item.get("score", ""),
            "outlook_verdict": item.get("outlook_verdict") or (
                s1_dict.get("guidance", {}).get("verdict", "")
                if isinstance(s1_dict.get("guidance"), Mapping) and category == "WATCHLIST"
                else ""
            ),
            "entry_thesis": entry_thesis(item),
            "risk_note": risk_val,
            "war_room_url": getattr(report, "war_room_url", "") or "",
            "updated_at": now,
            "tactical_type": tactical_type,
            "target_price_1": tp1,
            "target_price_2": tp2,
            "stop_loss_price": sl,
            "Audit_Grade": _audit_cell("Audit_Grade"),
            "Execution_Tactic": _audit_cell("Execution_Tactic"),
            "Ideal_Buy_Or_Ref": _audit_cell("Ideal_Buy_Or_Ref"),
            "Chase_Limit_Price": _audit_cell("Chase_Limit_Price"),
            "Hard_Stop_Loss": _audit_cell("Hard_Stop_Loss"),
            "TP1_Target_Or_POC": _audit_cell("TP1_Target_Or_POC"),
            "Deterministic_RR": _audit_cell("Deterministic_RR"),
            "Bear_Case_Warning": _audit_cell("Bear_Case_Warning"),
            "Invalidation_Triggers": triggers_str,
            "Allocation_Weight_Pct": _audit_cell("Allocation_Weight_Pct"),
            "Tier1_Entry_Plan": _audit_cell("Tier1_Entry_Plan"),
            "Tier2_Entry_Plan": _audit_cell("Tier2_Entry_Plan"),
            "Tier3_Entry_Plan": _audit_cell("Tier3_Entry_Plan"),
        }

    for pick in decision["top_picks"]:
        output.append(build("TOP_PICK", pick["rank"], pick))
    for index, item in enumerate(decision["watchlist"], start=1):
        output.append(build("WATCHLIST", f"W{index}", item))
    for item in decision["avoid"]:
        output.append(build("AVOID", "", item))
    return output


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def _cfg(config: Mapping[str, object], key: str, default: object) -> object:
    value = config.get(key, default)
    return default if value is None else value


def resolve_batch_settings(
    config: Mapping[str, object], use_batch: bool | None
) -> tuple[bool, bool, float]:
    """Return (stage1_batch, stage2_batch, poll_interval). Priority: CLI > scanner json > env."""
    if use_batch is not None:
        stage1 = bool(use_batch)
        stage2 = bool(use_batch)
    else:
        cfg1 = config.get("ai_picker_use_vertex_batch")
        cfg2 = config.get("ai_picker_stage2_use_vertex_batch")
        stage1 = is_vertex_batch_enabled(None if cfg1 is None else bool(cfg1))
        stage2 = is_vertex_batch_enabled(None if cfg2 is None else bool(cfg2))
    try:
        env_poll = float(os.getenv("VERTEX_BATCH_POLL_SECONDS") or DEFAULT_BATCH_POLL_SECONDS)
    except ValueError:
        env_poll = DEFAULT_BATCH_POLL_SECONDS
    poll = float(_cfg(config, "vertex_batch_poll_interval_seconds", env_poll))
    return stage1, stage2, poll


def resolve_batch_timeout(config: Mapping[str, object]) -> float:
    """Return Vertex AI Batch timeout in seconds. Priority: scanner json > env > 7200s (2h)."""
    cfg_val = config.get("vertex_batch_timeout_seconds")
    if cfg_val is not None:
        try:
            parsed = float(cfg_val)
            if parsed > 0:
                return parsed
        except (TypeError, ValueError):
            pass
    return get_vertex_batch_timeout_seconds()


async def run_pipeline(
    config: Mapping[str, object],
    *,
    target_date: date,
    output_dir: Path | None = None,
    force_ai: bool = False,
    dry_run: bool = False,
    skip_gsheet: bool = False,
    skip_discord: bool = False,
    use_batch: bool | None = None,
) -> int:
    output_root = output_dir or Path(str(config["output_directory"]))
    daily_dir = output_root / "daily"
    max_candidates = int(_cfg(config, "ai_picker_max_candidates", DEFAULT_MAX_CANDIDATES))
    max_top = int(_cfg(config, "ai_picker_max_top_picks", DEFAULT_MAX_TOP_PICKS))
    stage1_batch, stage2_batch, batch_poll = resolve_batch_settings(config, use_batch)
    batch_timeout = resolve_batch_timeout(config)
    portfolio_model = get_vertex_batch_stage2_model() if stage2_batch else get_vertex_stage2_model()
    call_interval = float(_cfg(config, "ai_picker_call_interval_seconds", DEFAULT_CALL_INTERVAL_SECONDS))
    publish_all = bool(_cfg(config, "publish_war_room_for_all_candidates", True))
    post_discord = bool(_cfg(config, "post_ai_picks_to_discord", True)) and not dry_run and not skip_discord
    save_gsheet = bool(_cfg(config, "save_ai_picks_to_gsheet", True)) and not dry_run and not skip_gsheet
    channel_id = str(config.get("stock_channel_id", ""))
    bot_token = (os.getenv("DISCORD_TOKEN") or os.getenv("BOT_TOKEN") or "").strip()

    candidates = load_alignment_candidates(daily_dir, target_date)
    if candidates is None:
        print(f"[skip] 找不到 {target_date.isoformat()}_alignment_signals.csv（休市或盤後掃描任務未產出）。")
        return 0
    if candidates.empty:
        message = f"📭 今日 ({target_date.isoformat()}) 無符合強勢均線排列之個股，AI 財報選股略過。"
        print(message)
        if post_discord:
            post_messages_to_discord([message], channel_id, bot_token)
        return 0

    total_signals = len(candidates)
    enriched = enrich_with_tracker(candidates, daily_dir, target_date)
    selected, skipped = prefilter_candidates(enriched, max_candidates)
    selected = enrich_with_taxonomy(selected, config, target_date, task_type="AI_PICK_TAXONOMY")
    print(f"候選訊號股 {total_signals} 檔，進入深度分析 {len(selected)} 檔（略過 {skipped} 檔）。")

    # Stage 0 硬性攔截（日量 < 300 張）：先於 Stage 1 剔除，不消耗 Token；財務類硬傷於財報同步後再判斷。
    selected_all = selected
    selected, pre_filtered_avoid = hard_prefilter(selected_all, {})
    if pre_filtered_avoid:
        print(f"Stage 0 硬性攔截（日量）{len(pre_filtered_avoid)} 檔：{[i['stock_id'] for i in pre_filtered_avoid]}")

    limiter = FinMindRequestLimiter(
        output_root / ".state" / "finmind_request_history.sqlite3",
        int(config["max_requests_per_hour"]),
        float(config["min_request_interval_seconds"]),
    )
    cache = FundamentalCacheManager()
    cache.enable_batch_mode()
    analyzer = FundamentalAnalyzer(cache)

    with _rate_limit_finmind_http_requests(limiter, only_hosts=FINMIND_HOSTS):
        market_regime = fetch_or_load_market_regime(
            daily_directory=daily_dir,
            as_of=target_date,
            loader=getattr(cache, "_finmind", None),
            benchmark_id=str(_cfg(config, "market_benchmark_id", "0050")),
            enable_dual_index_router=bool(_cfg(config, "enable_dual_index_regime_router", False)),
        )
        results, failures = await analyze_candidates(
            selected,
            cache,
            analyzer,
            force_ai=force_ai,
            publish_all=publish_all,
            call_interval=call_interval,
            use_vertex_batch=stage1_batch,
            poll_interval=batch_poll,
            timeout_seconds=batch_timeout,
            target_date=target_date,
            stage1_task_type="AI_PICK_STAGE1_DIAGNOSIS",
            online_task_type="AI_PICK_STAGE1_GROUNDING",
            taxonomy_task_type="AI_PICK_TAXONOMY",
        )

    analyzed = selected.loc[selected["stock_id"].isin(results.keys())].reset_index(drop=True)
    if analyzed.empty and not pre_filtered_avoid:
        message = f"❌ {target_date.isoformat()} AI 選股失敗：所有候選股的財報分析皆失敗。"
        print(message)
        if post_discord:
            post_messages_to_discord([message], channel_id, bot_token)
        return 1

    # Stage 0 硬性攔截（財務：本業虧損且合約負債 < 1 億）＋ Stage 2 候選上限（> 15 檔取 Stage 1 評分前 12 檔）
    metrics_lookup = {
        str(sid): await asyncio.to_thread(analyzer.get_hard_screen_metrics, str(sid)) for sid in results
    }
    analyzed, financial_avoid = hard_prefilter(analyzed, metrics_lookup)
    pre_filtered_avoid = [*pre_filtered_avoid, *financial_avoid]
    before_trim = len(analyzed)
    analyzed = limit_stage2_candidates(analyzed, results)
    if len(analyzed) < before_trim:
        print(f"Stage 2 候選 {before_trim} 檔 > {STAGE2_TRIM_THRESHOLD}，依 Stage 1 評分保留前 {len(analyzed)} 檔。")

    # SASD v6.1 三階段專職分工：AI #2 跨股績優股選拔 (QUALITY_SELECT) ➔ AI #3 戰略回檔低接與雙層籌碼分配 (STRATEGIC_LAYOUT)
    audit_records: dict[str, dict[str, object]] = {}
    raw_text = ""
    portfolio_model_version = ""
    decision: dict | None = None
    if not analyzed.empty:
        try:
            decision, audit_records, raw_text, portfolio_model_version = (
                await execute_v61_quality_and_strategic_pipeline(
                    analyzed,
                    config,
                    target_date=target_date,
                    daily_dir=daily_dir,
                    cache=cache,
                    analyzer=analyzer,
                    stage1_results=results,
                    market_regime=market_regime,
                    max_top=max_top,
                    model=portfolio_model,
                    use_vertex_batch=stage2_batch,
                    poll_interval=batch_poll,
                    timeout_seconds=batch_timeout,
                    selection_mode="trend",
                    dry_run=dry_run,
                )
            )
            print(
                f"SASD v6.1 績優股選拔與戰略低接布局完成：入選 Top {len((decision or {}).get('top_picks', []))} 檔。"
            )
        except Exception as error:  # noqa: BLE001
            message = (
                f"❌ {target_date.isoformat()} AI 績優股選拔與戰略布局失敗"
                f"（Vertex AI 模型 `{portfolio_model}` 呼叫異常，為確保決策品質未降級至免費版）："
                f"{type(error).__name__}: {error}"
            )
            print(message)
            if post_discord:
                post_messages_to_discord([message], channel_id, bot_token)
            return 1
    else:
        decision = {
            "market_light": str((market_regime or {}).get("light", "")),
            "market_comment": "今日候選股皆未通過流動性與財報硬性排雷門檻，無符合條件之進場標的。",
            "top_picks": [],
            "watchlist": [],
            "avoid": [],
        }
    if decision is not None:
        decision = merge_pre_filtered_avoid(decision, pre_filtered_avoid)
    if bool(_cfg(config, "enable_signal_audit", False)) and not dry_run and pre_filtered_avoid:
        _record_v62_decision_signals(
            config=config,
            output_root=output_root,
            target_date=target_date,
            strategy_id="alignment_2130",
            market_regime=market_regime,
            top_picks=[],
            watchlist=[],
            avoid=pre_filtered_avoid,
            row_map=_row_lookup(selected_all),
        )

    # 只要有經過 AI 分析，即確保所有完成深度分析的標的皆已生成戰情室 HTML 並發布至 GitHub，
    # 且 war_room_url 確實寫入 00_Watchlist_Master（供後續寫入 AI_Daily_Picks 與 Discord 連結使用）。
    if results:
        watchlist_sheet = cache._get_worksheet("00_Watchlist_Master")
        for sid, res_data in results.items():
            report = res_data.get("report")
            if report is None:
                continue
            trade_levels = _extract_trade_levels_for_chart(decision, audit_records, sid)
            need_publish = (not bool(getattr(report, "war_room_url", None))) or (
                bool(trade_levels) and not dry_run
            )
            if need_publish:
                try:
                    if trade_levels:
                        try:
                            report.war_room_url = await analyzer.render_and_publish_war_room_html(
                                sid, getattr(report, "ai_text", ""), trade_levels=trade_levels
                            )
                        except TypeError:
                            report.war_room_url = await analyzer.render_and_publish_war_room_html(
                                sid, getattr(report, "ai_text", "")
                            )
                    else:
                        report.war_room_url = await analyzer.render_and_publish_war_room_html(
                            sid, getattr(report, "ai_text", "")
                        )
                except Exception as error:  # noqa: BLE001
                    print(f"[warn] {sid} 戰情室發布失敗：{error}")

            if getattr(report, "war_room_url", None):
                try:
                    cache._update_watchlist_master(
                        watchlist_sheet,
                        sid,
                        {"war_room_url": report.war_room_url},
                    )
                except Exception as error:  # noqa: BLE001
                    print(f"[warn] 更新 {sid} war_room_url 到 00_Watchlist_Master 失敗：{error}")

    messages = format_pick_report(
        target_date,
        decision,
        raw_text,
        selected_all,
        results,
        failures,
        total_signals=total_signals,
        skipped=skipped,
        model=portfolio_model,
        model_version=portfolio_model_version,
        market_regime=market_regime,
    )

    # Phase 3.5: 週五盤後勝率歸因與 False Negative 檢討報告 + Signal_Audit_Log 同步
    audit_store = None
    weekly_summary_md = ""
    if bool(_cfg(config, "enable_signal_audit", False)):
        try:
            from signal_audit_service import SignalAuditStore, format_weekly_summary_markdown

            audit_store = SignalAuditStore(_resolve_audit_db_path(config, output_root))
            if target_date.weekday() == 4:
                weekly_summary = audit_store.build_weekly_summary()
                if (weekly_summary.get("settled_trades", 0) or 0) > 0 or (
                    weekly_summary.get("false_negative_rate") is not None
                ):
                    weekly_summary_md = format_weekly_summary_markdown(
                        weekly_summary, as_of_str=target_date.isoformat()
                    )[:DISCORD_CHUNK_LIMIT]
                    messages.append(weekly_summary_md)
        except Exception as error:  # noqa: BLE001
            print(f"[warn] 產生週五訊號勝率歸因摘要失敗（略過）：{error}")

    if dry_run:
        print("\n\n".join(messages))
        return 0

    payload = {
        "date": target_date.isoformat(),
        "generated_at": (decision or {}).get("generated_at") or datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "portfolio_model": portfolio_model,
        "portfolio_model_version": portfolio_model_version,
        "total_signals": total_signals,
        "analyzed": len(results),
        "skipped": skipped,
        "failures": [{"stock_id": sid, "reason": reason} for sid, reason in failures],
        "decision": decision,
        "audit": audit_records,
        "raw_response": raw_text if decision is None else None,
        "candidates": {
            sid: {"summary": data["summary"], "snapshot": data["snapshot"]} for sid, data in results.items()
        },
    }
    daily_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(
        daily_dir / f"{target_date.isoformat()}_ai_recommendations.json",
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
    )
    _atomic_write_text(
        daily_dir / f"{target_date.isoformat()}_ai_recommendations.md",
        "\n\n".join(messages),
    )

    if save_gsheet and decision is not None:
        try:
            cache.ensure_workbook_schema()
            picks = pd.DataFrame(
                build_pick_rows(target_date, decision, selected_all, results, audit_records=audit_records)
            )
            if not picks.empty:
                worksheet = cache._get_worksheet(PICKS_SHEET_NAME)  # noqa: SLF001
                cache._upsert_delta(worksheet, picks, key_col="pk_key")  # noqa: SLF001
        except Exception as error:  # noqa: BLE001
            print(f"[warn] 寫入 {PICKS_SHEET_NAME} 失敗：{error}")

    if save_gsheet and audit_store is not None:
        try:
            audit_tab = str(_cfg(config, "signal_audit_gsheet_tab_name", "Signal_Audit_Log"))
            synced_audit = audit_store.sync_to_gsheet(tab_name=audit_tab)
            if synced_audit > 0:
                print(f"已同步 {synced_audit} 筆訊號留痕至 Google Sheets [{audit_tab}]。")
        except Exception as error:  # noqa: BLE001
            print(f"[warn] 同步訊號留痕至 Google Sheets 失敗：{error}")

    # 先發布戰情總部網頁再發 Discord，確保點開通知連結即見最新資料
    if bool(_cfg(config, "enable_portal_publish", False)):
        try:
            from portal_publisher import publish_portal_data

            publish_portal_data(
                config,
                as_of=target_date,
                output_root=output_root,
                commit_message=f"Update quant portal nightly alignment ({target_date.isoformat()})",
            )
        except Exception as error:  # noqa: BLE001
            print(f"[warn] 夜間戰情總部發布失敗（略過）：{error}")

    if post_discord:
        discord_msgs = (
            format_compact_pick_notification(
                target_date,
                decision,
                selected_all,
                total_signals=total_signals,
                analyzed_count=len(results),
                audit_records=audit_records,
                market_regime=market_regime,
                weekly_summary_md=weekly_summary_md,
            )
            if bool(_cfg(config, "discord_compact_mode", False))
            else messages
        )
        sent = post_messages_to_discord(discord_msgs, channel_id, bot_token)
        print(f"已推播 AI 嚴選報告（{sent} 則訊息）。")

    _cleanup_old_daily_reports(daily_dir, target_date, int(config["local_retention_days"]))
    flush_bq_archives()
    return 0


def run_from_cli(
    *,
    config_path: Path,
    target_date: str | None = None,
    output_dir: Path | None = None,
    force_ai: bool = False,
    dry_run: bool = False,
    skip_gsheet: bool = False,
    skip_discord: bool = False,
    use_batch: bool | None = None,
) -> int:
    config = load_scan_config(config_path)
    parsed_date = date.fromisoformat(target_date) if target_date else _today_in_taipei()
    return asyncio.run(
        run_pipeline(
            config,
            target_date=parsed_date,
            output_dir=output_dir,
            force_ai=force_ai,
            dry_run=dry_run,
            skip_gsheet=skip_gsheet,
            skip_discord=skip_discord,
            use_batch=use_batch,
        )
    )


async def run_rebound_pipeline(
    config: Mapping[str, object],
    *,
    target_date: date,
    output_dir: Path | None = None,
    run_ai: bool | None = None,
    force_ai: bool = False,
    dry_run: bool = False,
    skip_gsheet: bool = False,
    skip_discord: bool = False,
    use_batch: bool | None = None,
    rescan: bool = False,
    post_scan_list: bool | None = None,
) -> int:
    """型態 A（高點急跌回踩長均線反彈）獨立量化掃描、Rebound_Watchlist 同步與彈性 AI 嚴選流程。"""
    output_root = output_dir or Path(str(config["output_directory"]))
    daily_dir = output_root / "daily"
    rebound_csv_path = daily_dir / f"{target_date.isoformat()}_rebound_signals.csv"
    rebound_fail_path = daily_dir / f"{target_date.isoformat()}_rebound_failures.csv"
    loaded_from_precomputed_csv = False

    if (not rescan) and rebound_csv_path.is_file():
        try:
            rebound_df = pd.read_csv(rebound_csv_path, dtype={"stock_id": str})
        except pd.errors.EmptyDataError:
            rebound_df = pd.DataFrame()
        if not rebound_df.empty and "stock_id" in rebound_df.columns:
            rebound_df["stock_id"] = rebound_df["stock_id"].astype(str).str.strip()
        if rebound_fail_path.is_file():
            try:
                rebound_failures_df = pd.read_csv(rebound_fail_path, dtype={"stock_id": str})
            except pd.errors.EmptyDataError:
                rebound_failures_df = pd.DataFrame(columns=["stock_id", "stock_name", "error"])
        else:
            rebound_failures_df = pd.DataFrame(columns=["stock_id", "stock_name", "error"])
        loaded_from_precomputed_csv = True
        print(
            f"[rebound] {target_date.isoformat()} 沿用盤後掃描已產出之 {rebound_csv_path.name}"
            f"（共 {len(rebound_df)} 檔，略過重複量化重掃）。"
        )
    else:
        prices_path = daily_dir / f"{target_date.isoformat()}_prices.csv"
        if not prices_path.is_file():
            print(f"[skip] 找不到 {prices_path}（休市或盤後掃描任務未產出）。")
            return 0
        prices = pd.read_csv(prices_path, dtype={"stock_id": str})
        rebound_df, rebound_failures_df = scan_rebound_from_prices(prices, config=config)

    total_rebounds = len(rebound_df)
    scan_fail_count = len(rebound_failures_df)

    limiter = FinMindRequestLimiter(
        output_root / ".state" / "finmind_request_history.sqlite3",
        int(config["max_requests_per_hour"]),
        float(config["min_request_interval_seconds"]),
    )
    benchmark_id = str(_cfg(config, "market_benchmark_id", "0050"))

    # 取得大盤紅綠燈（優先讀本地快取或 prices.csv，若無且有 FINMIND_API_TOKEN 則查 0050）
    from FinMind.data import DataLoader

    api_token = os.getenv("FINMIND_API_TOKEN", "").strip()
    loader = DataLoader(token=api_token) if (api_token and not dry_run) else None
    with _rate_limit_finmind_http_requests(limiter, only_hosts=FINMIND_HOSTS):
        market_regime = fetch_or_load_market_regime(
            daily_directory=daily_dir if not dry_run else None,
            as_of=target_date,
            loader=loader,
            benchmark_id=benchmark_id,
            enable_dual_index_router=bool(_cfg(config, "enable_dual_index_regime_router", False)),
            futures_surge_lots=float(_cfg(config, "futures_net_short_surge_lots", 3500.0)),
            futures_total_limit=float(_cfg(config, "futures_total_net_short_limit", 42000.0)),
        )

    market_light = str(market_regime.get("light", "🟡黃燈"))
    print(
        f"[rebound] {target_date.isoformat()} 型態 A 反彈掃描完成：符合條件 {total_rebounds} 檔"
        f"（失敗 {scan_fail_count} 檔）｜大盤環境：{market_regime.get('summary', market_light)}"
    )
    if not rebound_df.empty:
        try:
            rebound_df = enrich_with_taxonomy(
                rebound_df, config, target_date, task_type="REBOUND_TAXONOMY"
            )
        except Exception:
            logger.warning('[rebound] 細分產業補齊失敗', exc_info=True)
        preview_cols = [
            c
            for c in [
                "stock_id",
                "stock_name",
                "close",
                "high_60d",
                "drop_amount",
                "drop_pct",
                "support_ma",
                "support_price",
                "target_ma17",
                "potential_return_pct",
                "close_strength",
                "vol_status",
            ]
            if c in rebound_df.columns
        ]
        print(rebound_df[preview_cols].to_string(index=False))

    if not dry_run and not loaded_from_precomputed_csv:
        daily_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_csv(rebound_df, rebound_csv_path)
        _atomic_write_csv(rebound_failures_df, rebound_fail_path)

    # 彈性決策點：決定是否啟動 AI 深度診斷
    # 1. CLI 明確指定 --run-ai 或 --no-ai 時優先遵循
    # 2. 否則讀取 finmind_scanner.json 的 rebound_auto_run_ai（第一階段預設 False，先觀察標的數量）
    #    若 rebound_auto_run_ai 為 True，則檢查標的數量是否落在合理區間 [min_count, max_count]（預設 3 ~ 15 檔）
    min_ai_count = int(_cfg(config, "rebound_ai_min_candidates", 1))
    auto_ai_cfg = bool(_cfg(config, "rebound_auto_run_ai", False))
    if run_ai is not None:
        should_run_ai = bool(run_ai) and total_rebounds > 0
    else:
        # SASD v6.0：由 prefilter_rebound_candidates 負責裁剪至 Top 12，不再因候選數 > 15 而跳過 AI
        should_run_ai = auto_ai_cfg and (total_rebounds >= min_ai_count)

    post_discord = (
        bool(_cfg(config, "post_rebound_to_discord", True))
        and not dry_run
        and not skip_discord
    )
    save_gsheet = (
        bool(_cfg(config, "sync_rebound_to_gsheet", True))
        and not dry_run
        and not skip_gsheet
    )
    channel_id = str(config.get("stock_channel_id", ""))
    bot_token = (os.getenv("DISCORD_TOKEN") or os.getenv("BOT_TOKEN") or "").strip()

    ai_results: dict[str, dict[str, object]] = {}
    audit_records: dict[str, dict[str, object]] = {}
    ai_failures: list[tuple[str, str]] = []
    ai_messages: list[str] = []

    if should_run_ai and not rebound_df.empty:
        max_candidates = int(_cfg(config, "rebound_prefilter_top_n", 12))
        max_top = int(_cfg(config, "ai_picker_max_top_picks", DEFAULT_MAX_TOP_PICKS))
        stage1_batch, stage2_batch, batch_poll = resolve_batch_settings(config, use_batch)
        batch_timeout = resolve_batch_timeout(config)
        portfolio_model = get_vertex_batch_stage2_model() if stage2_batch else get_vertex_stage2_model()
        call_interval = float(_cfg(config, "ai_picker_call_interval_seconds", DEFAULT_CALL_INTERVAL_SECONDS))
        publish_all = bool(_cfg(config, "publish_war_room_for_all_candidates", True))

        cache = FundamentalCacheManager()
        cache.enable_batch_mode()
        analyzer = FundamentalAnalyzer(cache)

        enriched_rebound = enrich_with_taxonomy(
            rebound_df, config, target_date, task_type="REBOUND_TAXONOMY"
        )
        vol_filtered, pre_filtered_avoid = hard_prefilter(enriched_rebound, {})
        selected, skipped = prefilter_rebound_candidates(
            vol_filtered,
            cache=cache,
            analyzer=analyzer,
            max_candidates=max_candidates,
        )
        if skipped > 0:
            print(f"[rebound] Python 100分制菁英預篩：保留前 {len(selected)} 檔進入 AI 審計（篩除 {skipped} 檔）。")

        with _rate_limit_finmind_http_requests(limiter, only_hosts=FINMIND_HOSTS):
            ai_results, ai_failures = await analyze_candidates(
                selected,
                cache,
                analyzer,
                force_ai=force_ai,
                publish_all=publish_all,
                call_interval=call_interval,
                use_vertex_batch=stage1_batch,
                poll_interval=batch_poll,
                timeout_seconds=batch_timeout,
                target_date=target_date,
                stage1_task_type="REBOUND_STAGE1_DIAGNOSIS",
                online_task_type="REBOUND_STAGE1_GROUNDING",
                taxonomy_task_type="REBOUND_TAXONOMY",
            )

        analyzed = selected.loc[selected["stock_id"].isin(ai_results.keys())].reset_index(drop=True)
        if not analyzed.empty:
            metrics_lookup = {
                str(sid): await asyncio.to_thread(analyzer.get_hard_screen_metrics, str(sid))
                for sid in ai_results
            }
            analyzed, financial_avoid = hard_prefilter(analyzed, metrics_lookup)
            pre_filtered_avoid = [*pre_filtered_avoid, *financial_avoid]

        if not analyzed.empty or pre_filtered_avoid:
            raw_text = ""
            portfolio_model_version = ""
            decision: dict | None = None
            if not analyzed.empty:
                try:
                    decision, audit_records, raw_text, portfolio_model_version = (
                        await execute_v61_quality_and_strategic_pipeline(
                            analyzed,
                            config,
                            target_date=target_date,
                            daily_dir=daily_dir,
                            cache=cache,
                            analyzer=analyzer,
                            stage1_results=ai_results,
                            market_regime=market_regime,
                            max_top=max_top,
                            model=portfolio_model,
                            use_vertex_batch=stage2_batch,
                            poll_interval=batch_poll,
                            timeout_seconds=batch_timeout,
                            selection_mode="rebound",
                            dry_run=dry_run,
                        )
                    )
                    print(
                        f"[rebound] SASD v6.1 績優股選拔與戰略低接布局完成：入選 Top {len((decision or {}).get('top_picks', []))} 檔。"
                    )
                except Exception as error:  # noqa: BLE001
                    print(f"[warn] [rebound] AI #2/#3 執行異常（保留量化清單與戰情室發布）：{type(error).__name__}: {error}")
                    decision = None
                    raw_text = f"AI #2/#3 呼叫異常（{type(error).__name__}: {error}）"
            else:
                decision = {
                    "market_light": str((market_regime or {}).get("light", "")),
                    "market_comment": "今日型態 A 候選股皆未通過流動性與財報硬性排雷門檻，建議觀望。",
                    "top_picks": [],
                    "watchlist": [],
                    "avoid": [],
                }
            if decision is not None:
                decision = merge_pre_filtered_avoid(decision, pre_filtered_avoid)
            if bool(_cfg(config, "enable_signal_audit", False)) and not dry_run and pre_filtered_avoid:
                _record_v62_decision_signals(
                    config=config,
                    output_root=output_root,
                    target_date=target_date,
                    strategy_id="rebound_2200",
                    market_regime=market_regime,
                    top_picks=[],
                    watchlist=[],
                    avoid=pre_filtered_avoid,
                    row_map=_row_lookup(selected),
                )

            # 只要有經過 AI 分析，即確保所有反彈標的皆生成戰情室 HTML 並發布至 GitHub，且 war_room_url 寫入 00_Watchlist_Master
            if ai_results:
                watchlist_sheet = cache._get_worksheet("00_Watchlist_Master")
                for sid, res_data in ai_results.items():
                    report = res_data.get("report")
                    if report is None:
                        continue
                    trade_levels = _extract_trade_levels_for_chart(decision, audit_records, sid)
                    need_publish = (not bool(getattr(report, "war_room_url", None))) or (
                        bool(trade_levels) and not dry_run
                    )
                    if need_publish:
                        try:
                            if trade_levels:
                                try:
                                    report.war_room_url = await analyzer.render_and_publish_war_room_html(
                                        sid, getattr(report, "ai_text", ""), trade_levels=trade_levels
                                    )
                                except TypeError:
                                    report.war_room_url = await analyzer.render_and_publish_war_room_html(
                                        sid, getattr(report, "ai_text", "")
                                    )
                            else:
                                report.war_room_url = await analyzer.render_and_publish_war_room_html(
                                    sid, getattr(report, "ai_text", "")
                                )
                        except Exception as error:  # noqa: BLE001
                            print(f"[warn] {sid} 戰情室發布失敗：{error}")
                    if getattr(report, "war_room_url", None):
                        try:
                            cache._update_watchlist_master(
                                watchlist_sheet,
                                sid,
                                {"war_room_url": report.war_room_url},
                            )
                        except Exception as error:  # noqa: BLE001
                            print(f"[warn] 更新 {sid} war_room_url 失敗：{error}")

            ai_messages = format_pick_report(
                target_date,
                decision,
                raw_text,
                analyzed,
                ai_results,
                ai_failures,
                total_signals=total_rebounds,
                skipped=skipped,
                model=portfolio_model,
                model_version=portfolio_model_version,
                market_regime=market_regime,
                title_label="型態 A 反彈 AI 嚴選決策報告",
            )
            if not dry_run:
                payload = {
                    "date": target_date.isoformat(),
                    "generated_at": (decision or {}).get("generated_at") or datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
                    "market_regime": market_regime,
                    "portfolio_model": portfolio_model,
                    "portfolio_model_version": portfolio_model_version,
                    "total_signals": total_rebounds,
                    "analyzed": len(ai_results),
                    "skipped": skipped,
                    "failures": [{"stock_id": sid, "reason": r} for sid, r in ai_failures],
                    "decision": decision,
                    "audit": audit_records,
                }
                _atomic_write_text(
                    daily_dir / f"{target_date.isoformat()}_rebound_ai_recommendations.json",
                    json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                )
                _atomic_write_text(
                    daily_dir / f"{target_date.isoformat()}_rebound_ai_recommendations.md",
                    "\n\n".join(ai_messages),
                )

    if save_gsheet and ((not loaded_from_precomputed_csv) or bool(ai_results)):
        try:
            tab_name = str(_cfg(config, "rebound_gsheet_tab_name", REBOUND_WATCHLIST_SHEET_NAME))
            synced_count = sync_rebound_watchlist_to_gsheet(
                rebound_df,
                as_of=target_date,
                market_light=market_light,
                ai_results=ai_results if ai_results else None,
                audit_records=audit_records if audit_records else None,
                tab_name=tab_name,
                replace_date=True,
            )
            print(f"[rebound] 已同步 {synced_count} 筆反彈標的至 Google Sheets [{tab_name}]。")
        except Exception as error:  # noqa: BLE001
            print(f"[warn] 寫入 {REBOUND_WATCHLIST_SHEET_NAME} 失敗：{error}")

    scan_messages = format_rebound_report(
        rebound_df,
        as_of=target_date,
        failed_count=scan_fail_count,
        market_regime=market_regime,
        ai_executed=bool(ai_messages),
    )

    if dry_run:
        print("\n\n".join(scan_messages))
        if ai_messages:
            print("\n\n" + "\n\n".join(ai_messages))
        return 0

    # 先發布戰情總部網頁再發 Discord，確保點開通知連結即見最新資料
    if bool(_cfg(config, "enable_portal_publish", False)) and ((not loaded_from_precomputed_csv) or bool(ai_messages)):
        try:
            from portal_publisher import publish_portal_data

            publish_portal_data(
                config,
                as_of=target_date,
                output_root=output_root,
                commit_message=f"Update quant portal nightly rebound ({target_date.isoformat()})",
            )
        except Exception as error:  # noqa: BLE001
            print(f"[warn] 夜間戰情總部發布失敗（略過）：{error}")

    if post_discord:
        compact_mode = bool(_cfg(config, "discord_compact_mode", False))
        should_post_scan_card = (
            bool(post_scan_list) if post_scan_list is not None else (not loaded_from_precomputed_csv)
        )
        if should_post_scan_card:
            rebound_channel_id = str(
                config.get("rebound_channel_id")
                or config.get("alignment_channel_id")
                or channel_id
                or os.getenv("ALIGNMENT_SIGNALS_CHANNEL_ID")
                or os.getenv("STOCK_CHANNEL_ID")
                or ""
            ).strip()
            sent_scan = post_rebound_report_to_discord(
                rebound_df,
                channel_id=rebound_channel_id,
                bot_token=bot_token,
                as_of=target_date,
                failed_count=scan_fail_count,
                market_regime=market_regime,
                ai_executed=bool(ai_messages),
                compact=compact_mode,
            )
            print(f"[rebound] 已推播型態 A 反彈清單快報（{sent_scan} 則訊息）。")
        else:
            print("[rebound] 盤後掃描階段已推播量化反彈清單，本次略過重複清單推播。")
        if ai_messages:
            discord_ai_msgs = (
                format_compact_pick_notification(
                    target_date,
                    decision,
                    analyzed,
                    total_signals=total_rebounds,
                    analyzed_count=len(ai_results),
                    audit_records=audit_records,
                    market_regime=market_regime,
                    title_label="型態 A 反彈 AI 嚴選快報",
                )
                if compact_mode
                else ai_messages
            )
            sent_ai = post_messages_to_discord(discord_ai_msgs, channel_id, bot_token)
            print(f"[rebound] 已推播型態 A 反彈 AI 嚴選報告（{sent_ai} 則訊息）。")

    _cleanup_old_daily_reports(daily_dir, target_date, int(config["local_retention_days"]))
    flush_bq_archives()
    return 0


def dump_strategic_layout_prompt_only(
    *,
    config_path: Path,
    target_date: str | None = None,
    selection_mode: str = "trend",
    stock_ids: list[str] | None = None,
    output_dir: Path | None = None,
    max_stocks: int = 5,
) -> Path:
    """0-Token 全真預覽模式：完整執行所有免費／快取資料流並產出 AI #3 Prompt，但不呼叫任何 AI。

    - 完整串接：本地日線、大盤紅綠燈（含融資過期補刷）、OTC 摘要、盤後美股（含美東交易日）、
      Google Sheets 財報快取（前瞻 EPS／同業 PE／股本／股利）、FinMind 60 日法人與融資明細（VWAP）、
      近 12 週 TDCC 集保大戶歷史、以及台新帳戶庫存共伴曝險。
    - 嚴格不呼叫 Gemini / Vertex AI、不寫入 Google Sheets、不推播 Discord。
    """
    load_dotenv()
    config = load_scan_config(config_path)
    as_of = date.fromisoformat(target_date) if target_date else _today_in_taipei()
    base_dir = output_dir or Path(str(_cfg(config, "output_directory", "finmind_reports")))
    daily_dir = base_dir / "daily"
    state_dir = base_dir / ".state"

    prices_csv = daily_dir / f"{as_of.isoformat()}_prices.csv"
    if not prices_csv.is_file():
        raise FileNotFoundError(f"找不到當日日線檔：{prices_csv}")
    prices = pd.read_csv(prices_csv, dtype={"stock_id": str})

    is_rebound = (selection_mode or "").strip().lower() == "rebound"
    sig_csv = daily_dir / f"{as_of.isoformat()}_{'rebound' if is_rebound else 'alignment'}_signals.csv"
    sig_df = pd.read_csv(sig_csv, dtype={"stock_id": str}) if sig_csv.is_file() else pd.DataFrame()
    sig_row_map: dict[str, dict[str, object]] = {}
    if not sig_df.empty and "stock_id" in sig_df.columns:
        for _, r in sig_df.iterrows():
            sig_row_map[str(r["stock_id"]).strip()] = r.to_dict()

    if stock_ids:
        chosen_sids = [s.strip() for s in stock_ids if s.strip()]
    elif not sig_df.empty and "stock_id" in sig_df.columns:
        chosen_sids = [str(s).strip() for s in sig_df["stock_id"].head(max_stocks).tolist()]
    else:
        raise RuntimeError(f"未指定 --stocks 且找不到訊號檔：{sig_csv}")

    tw_latest_date_str = ""
    if not prices.empty and "date" in prices.columns:
        try:
            tw_latest_date_str = str(pd.to_datetime(prices["date"], errors="coerce").dropna().max().strftime("%Y-%m-%d"))
        except Exception:  # noqa: BLE001
            tw_latest_date_str = as_of.isoformat()

    from taishin_portfolio_service import evaluate_candidate_exposure, load_portfolio_exposure_inputs
    from finmind_stock_scanner import (
        backfill_market_regime_ma189,
        build_market_daily_trend_block,
        build_strategic_tech_and_chip_package,
        compensate_ex_dividend_gaps,
        fetch_or_cache_tdcc_holding,
        fetch_or_load_market_regime,
    )

    benchmark_id = str(_cfg(config, "market_benchmark_id", "TAIEX"))
    market_regime = fetch_or_load_market_regime(
        daily_directory=daily_dir,
        as_of=as_of,
        benchmark_id=benchmark_id,
        enable_dual_index_router=bool(_cfg(config, "enable_dual_index_regime_router", True)),
    )
    market_daily_block = build_market_daily_trend_block(
        prices,
        benchmark_id=benchmark_id,
        margin_history_path=state_dir / "market_margin_history.json",
        days=10,
        futures_info=market_regime.get("futures_oi_info") if isinstance(market_regime, Mapping) else None,
    )

    bench_prices_df: pd.DataFrame | None = None
    for b_cand in ("TAIEX", benchmark_id, "0050"):
        b_sub = prices.loc[prices["stock_id"].astype(str) == str(b_cand)].copy()
        if not b_sub.empty:
            bench_prices_df = b_sub
            break

    try:
        backfill_market_regime_ma189(market_regime, bench_prices_df)
    except Exception:  # noqa: BLE001
        pass

    cache: FundamentalCacheManager | None = None
    analyzer: FundamentalAnalyzer | None = None
    try:
        cache = FundamentalCacheManager()
        analyzer = FundamentalAnalyzer(cache=cache)
    except Exception as exc:  # noqa: BLE001
        print(f"[dump-prompt] 初始化財報快取失敗（改以純價格預覽）：{exc}")

    try:
        holdings, holding_prices = load_portfolio_exposure_inputs(daily_dir, _taxonomy_sector_resolver(config))
    except Exception as exc:  # noqa: BLE001
        print(f"[dump-prompt] 讀取台新庫存曝險失敗（略過）：{exc}")
        holdings, holding_prices = [], {}

    sector_pe_lookup: dict[str, float] = {}
    if analyzer is not None and hasattr(analyzer, "compute_cross_sectional_pe_map"):
        try:
            sector_pe_lookup = analyzer.compute_cross_sectional_pe_map(chosen_sids)
        except Exception:  # noqa: BLE001
            sector_pe_lookup = {}

    tdcc_cache_path = state_dir / "tdcc_holding_cache.json"
    finmind_loader = getattr(cache, "_finmind", None) if cache is not None else None
    enable_ex_div = bool(_cfg(config, "enable_ex_dividend_compensation", True))

    strategic_blocks: list[str] = []
    for rank_i, sid in enumerate(chosen_sids, start=1):
        row = sig_row_map.get(sid, {})
        sname = str(row.get("stock_name") or sid)
        sub_ind = str(row.get("sub_industry") or row.get("industry_category") or "未分類")

        raw_stock_prices = prices.loc[prices["stock_id"].astype(str) == sid].copy()
        div_df: pd.DataFrame | None = None
        if analyzer is not None and hasattr(analyzer, "cache"):
            try:
                div_df = analyzer.cache._read_stock_rows(  # noqa: SLF001
                    analyzer.cache._get_worksheet("06_Dividend_Policy"),  # noqa: SLF001
                    sid,
                )
            except Exception:  # noqa: BLE001
                div_df = None

        prices_for_tech = raw_stock_prices
        if not raw_stock_prices.empty and enable_ex_div and div_df is not None and not div_df.empty:
            try:
                prices_for_tech = compensate_ex_dividend_gaps(raw_stock_prices, div_df)
            except Exception:  # noqa: BLE001
                prices_for_tech = raw_stock_prices

        daily_chip_df = pd.DataFrame()
        if cache is not None:
            try:
                daily_chip_df = cache.get_daily_chip_history(sid, 60)
            except Exception as exc:  # noqa: BLE001
                print(f"[dump-prompt] 讀取 {sid} 60日法人/融資明細失敗：{exc}")

        feat_obj = None
        if analyzer is not None and hasattr(analyzer, "compute_fundamental_features"):
            try:
                close_hint = (
                    float(pd.to_numeric(raw_stock_prices["close"], errors="coerce").dropna().iloc[-1])
                    if not raw_stock_prices.empty
                    else _parse_optional_num(row.get("close"))
                )
                feat_obj = analyzer.compute_fundamental_features(
                    sid,
                    close=close_hint,
                    stock_name=sname,
                    sub_industry=sub_ind,
                    sector_pe_lookup=sector_pe_lookup,
                )
            except Exception:  # noqa: BLE001
                feat_obj = None

        fwd_val = getattr(feat_obj, "forward_valuation", {}) if feat_obj is not None else {}
        fwd_eps = _parse_optional_num(fwd_val.get("implied_core_forward_eps")) if isinstance(fwd_val, Mapping) else None
        peer_pe = (
            _parse_optional_num(
                fwd_val.get("sector_benchmark_pe")
                if fwd_val.get("sector_benchmark_pe") is not None
                else fwd_val.get("sector_median_pe")
            )
            if isinstance(fwd_val, Mapping)
            else None
        )
        cap_twd: float | None = None
        if feat_obj is not None:
            cs_val = getattr(feat_obj, "capital_stock", None)
            if cs_val is None and isinstance(fwd_val, Mapping):
                cs_val = fwd_val.get("capital_stock")
            cap_num = _parse_optional_num(cs_val)
            if cap_num and cap_num > 0:
                cap_twd = cap_num * 1e6 if cap_num < 1_000_000 else cap_num

        tdcc_df: pd.DataFrame | None = None
        try:
            tdcc_df = fetch_or_cache_tdcc_holding(
                sid,
                as_of=as_of,
                cache_path=tdcc_cache_path,
                loader=finmind_loader,
            )
        except Exception:  # noqa: BLE001
            tdcc_df = None

        ann_div: float | None = None
        if div_df is not None and not div_df.empty and "cash_dividend" in div_df.columns:
            div_vals = pd.to_numeric(div_df["cash_dividend"], errors="coerce").dropna()
            if not div_vals.empty:
                ann_div = float(div_vals.iloc[-1])

        bvps_val = _parse_optional_num(fwd_val.get("bvps")) if isinstance(fwd_val, Mapping) else None
        pkg = build_strategic_tech_and_chip_package(
            sid,
            sname,
            prices_for_tech,
            daily_chip_df=daily_chip_df,
            benchmark_prices=bench_prices_df,
            tdcc_holding_df=tdcc_df,
            paid_in_capital_twd=cap_twd,
            forward_eps=fwd_eps,
            peer_median_pe=peer_pe,
            annual_cash_dividend=ann_div,
            bvps=bvps_val,
            selection_mode=selection_mode,
        )

        exposure = evaluate_candidate_exposure(
            sid,
            sub_ind,
            holdings,
            candidate_prices=raw_stock_prices,
            holding_prices=holding_prices,
        )
        exp_status = _exposure_field(exposure, "exposure_status", "OPEN")

        from ai_committee_schemas import anonymize_exposure_for_prompt

        block_lines = [
            f"### 🏆 【入選績優股 #{rank_i}】{sid} {sname}（{sub_ind}｜產業研究評級：PREVIEW｜體質分：N/A｜法說展望：PREVIEW）",
            "- **產業研究核心理由**：（預覽模式：未呼叫跨股產業研究模型）",
            "- **法人與大戶底氣**：（預覽模式：未呼叫跨股產業研究模型）",
            f"- **投資組合集中度與相關性風險（匿名化）**：{anonymize_exposure_for_prompt(exposure)}",
            str(pkg.get("prompt_block") or ""),
        ]
        strategic_blocks.append("\n".join(block_lines))

    template_key = "strategic_layout_rebound" if is_rebound else "strategic_layout_trend"
    market_light_str = str(market_regime.get("summary") or market_regime.get("light") or "🟡黃燈")
    full_prompt = (
        PROMPT_TEMPLATES[template_key]
        + "\n\n==================================================\n"
        + "【一、台股大盤雙指數氣候與近 10 交易日價量、均線及大盤整體融資趨勢（純台股盤後結構藍圖）】\n"
        + f"- 大盤即時狀態：{market_light_str}\n"
        + (market_daily_block.strip() or "")
        + "\n\n==================================================\n"
        + f"【二、入選 Top 績優股（共 {len(strategic_blocks)} 檔）— 20日逐日價量均線指標籌碼合一表 ＋ 三大大量支撐定位器】\n\n"
        + "\n\n---\n\n".join(strategic_blocks)
    )
    mode_tag = "rebound" if is_rebound else "trend"
    out_path = (daily_dir / f"{as_of.isoformat()}_preview_{mode_tag}_prompt.md").resolve()
    out_path.write_text(full_prompt, encoding="utf-8")
    print(f"[dump-prompt] ✅ 已產出 0-Token 全真預覽 Prompt：{out_path}（共 {len(full_prompt)} 字，未呼叫任何 AI）")
    return out_path


def run_rebound_from_cli(
    *,
    config_path: Path,
    target_date: str | None = None,
    output_dir: Path | None = None,
    run_ai: bool | None = None,
    force_ai: bool = False,
    dry_run: bool = False,
    skip_gsheet: bool = False,
    skip_discord: bool = False,
    use_batch: bool | None = None,
    rescan: bool = False,
    post_scan_list: bool | None = None,
) -> int:
    config = load_scan_config(config_path)
    parsed_date = date.fromisoformat(target_date) if target_date else _today_in_taipei()
    return asyncio.run(
        run_rebound_pipeline(
            config,
            target_date=parsed_date,
            output_dir=output_dir,
            run_ai=run_ai,
            force_ai=force_ai,
            dry_run=dry_run,
            skip_gsheet=skip_gsheet,
            skip_discord=skip_discord,
            use_batch=use_batch,
            rescan=rescan,
            post_scan_list=post_scan_list,
        )
    )


def run_nightly_ai_from_cli(
    *,
    config_path: Path,
    target_date: str | None = None,
    output_dir: Path | None = None,
    force_ai: bool = False,
    dry_run: bool = False,
    skip_gsheet: bool = False,
    skip_discord: bool = False,
    use_batch: bool | None = None,
    skip_alignment: bool = False,
    skip_rebound: bool = False,
    rescan_rebound: bool = False,
    post_rebound_scan_list: bool | None = None,
) -> int:
    """夜間 AI 嚴選循序接棒：先執行順勢突破 AI 嚴選，完成後自動接跑型態 A 反彈 AI 嚴選（兩者錯誤隔離）。"""
    t0 = time.monotonic()
    align_rc = 0
    rebound_rc = 0

    if not skip_alignment:
        t_align = time.monotonic()
        print("[nightly-ai] 1/2 開始執行順勢突破 AI 嚴選...")
        try:
            align_rc = int(
                run_from_cli(
                    config_path=config_path,
                    target_date=target_date,
                    output_dir=output_dir,
                    force_ai=force_ai,
                    dry_run=dry_run,
                    skip_gsheet=skip_gsheet,
                    skip_discord=skip_discord,
                    use_batch=use_batch,
                )
            )
        except Exception:
            logger.exception("[nightly-ai] 順勢突破 AI 嚴選執行異常（仍接續執行反彈 AI）")
            align_rc = 1
        print(
            f"[nightly-ai] 1/2 順勢突破 AI 結束（rc={align_rc}，耗時 {time.monotonic() - t_align:.1f}s）。"
        )

    if not skip_rebound:
        t_reb = time.monotonic()
        print("[nightly-ai] 2/2 接棒執行型態 A 反彈 AI 嚴選...")
        try:
            rebound_rc = int(
                run_rebound_from_cli(
                    config_path=config_path,
                    target_date=target_date,
                    output_dir=output_dir,
                    run_ai=None,
                    force_ai=force_ai,
                    dry_run=dry_run,
                    skip_gsheet=skip_gsheet,
                    skip_discord=skip_discord,
                    use_batch=use_batch,
                    rescan=rescan_rebound,
                    post_scan_list=post_rebound_scan_list,
                )
            )
        except Exception:
            logger.exception("[nightly-ai] 型態 A 反彈 AI 嚴選執行異常")
            rebound_rc = 1
        print(
            f"[nightly-ai] 2/2 型態 A 反彈 AI 結束（rc={rebound_rc}，耗時 {time.monotonic() - t_reb:.1f}s）。"
        )

    total_sec = time.monotonic() - t0
    print(
        f"[nightly-ai] 夜間雙軌 AI 投委會執行完畢："
        f"alignment_rc={align_rc}｜rebound_rc={rebound_rc}｜總耗時 {total_sec:.1f}s。"
    )
    return 0 if (align_rc == 0 and rebound_rc == 0) else 1


# --------------------------------------------------------------------------- #
# Custom /stock_ai On-Demand Committee Pipeline (Single or Multi-Stock PK)
# --------------------------------------------------------------------------- #
def _describe_custom_ma_state(latest_row: Mapping[str, object]) -> str:
    """當自選標的未符合五線起漲訊號時，以客觀均線位階描述其技術結構。"""
    close_v = _parse_optional_num(latest_row.get("close"))
    ma17 = _parse_optional_num(latest_row.get("MA17"))
    ma45 = _parse_optional_num(latest_row.get("MA45"))
    ma117 = _parse_optional_num(latest_row.get("MA117"))
    ma189 = _parse_optional_num(latest_row.get("MA189"))
    if close_v is None:
        return "自選健診（無近期收盤資料）"
    if all(v is not None for v in (ma17, ma45, ma117, ma189)):
        if close_v >= ma17 >= ma45 >= ma117 >= ma189:  # type: ignore[operator]
            return "自選健診｜多頭排列（非當日起漲訊號）"
        if close_v < ma17 and close_v < ma45 and ma45 < ma117:  # type: ignore[operator]
            return "自選健診｜空頭排列弱勢"
    if ma17 is not None and ma45 is not None:
        if close_v >= ma17 and close_v >= ma45:
            return "自選健診｜月季線上偏多整理"
        if close_v < ma17 and close_v >= ma45:
            return "自選健診｜跌破月線回測季線"
        if close_v < ma45:
            return "自選健診｜季線下回檔整理"
    return "自選健診｜一般均線位階"


def load_custom_prices_dataframe(
    stock_ids: Sequence[str],
    *,
    target_date: date,
    daily_dir: Path,
    config: Mapping[str, object],
    loader: object | None = None,
    lookback_days: int = 430,
) -> pd.DataFrame:
    """三層本地優先日線載入器：1) 本地資料湖 -> 2) 最新 daily/*_prices.csv -> 3) FinMind 即時補抓。"""
    req_ids = [str(s).strip() for s in stock_ids if str(s).strip()]
    benchmark_id = str(_cfg(config, "market_benchmark_id", "TAIEX")).strip() or "TAIEX"
    query_ids: list[str] = []
    for sid in (*req_ids, benchmark_id, "TAIEX", "0050"):
        if sid and sid not in query_ids:
            query_ids.append(sid)

    start_iso = (target_date - timedelta(days=lookback_days)).isoformat()
    end_iso = target_date.isoformat()
    frames: list[pd.DataFrame] = []
    found_ids: set[str] = set()

    # Layer 1: 本地資料湖 data/market_lake.sqlite3
    lake_raw = str(_cfg(config, "market_lake_db_path", "data/market_lake.sqlite3") or "data/market_lake.sqlite3")
    lake_path = Path(lake_raw)
    if not lake_path.is_absolute():
        lake_path = _ROOT / lake_path
    if lake_path.is_file():
        try:
            from market_lake import MarketLakeStore

            store = MarketLakeStore(lake_path)
            lake_df = store.load_bars_dataframe(
                start_iso,
                end_iso,
                stock_ids=query_ids,
                adjusted=True,
                include_delisted=True,
            )
            if lake_df is not None and not lake_df.empty and "stock_id" in lake_df.columns:
                lake_df["stock_id"] = lake_df["stock_id"].astype(str).str.strip()
                frames.append(lake_df)
                found_ids.update(lake_df["stock_id"].dropna().unique().tolist())
        except Exception as exc:  # noqa: BLE001
            logger.debug("MarketLake load skipped for custom stock_ai: %s", exc)

    # Layer 2: 最新本地 daily/*_prices.csv（補齊缺漏標的與 TAIEX 基準）
    missing_for_csv = [sid for sid in query_ids if sid not in found_ids]
    if missing_for_csv:
        csv_df = _load_prices_for_audit(daily_dir, target_date)
        if csv_df is not None and not csv_df.empty and "stock_id" in csv_df.columns:
            sub = csv_df.loc[csv_df["stock_id"].isin(missing_for_csv)].copy()
            if not sub.empty:
                frames.append(sub)
                found_ids.update(sub["stock_id"].dropna().unique().tolist())

    # Layer 3: FinMind 即時補抓（僅針對仍缺漏之使用者指定標的）
    missing_req = [sid for sid in req_ids if sid not in found_ids]
    if missing_req and loader is not None and hasattr(loader, "taiwan_stock_daily"):
        for sid in missing_req:
            try:
                raw_df = loader.taiwan_stock_daily(
                    stock_id=sid,
                    start_date=start_iso,
                    end_date=end_iso,
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
                if isinstance(raw_df, pd.DataFrame) and not raw_df.empty:
                    raw_df = raw_df.copy()
                    raw_df["stock_id"] = sid
                    frames.append(raw_df)
                    found_ids.add(sid)
            except Exception as exc:  # noqa: BLE001
                logger.warning("FinMind fallback price fetch failed for %s: %s", sid, exc)

    if not frames:
        return pd.DataFrame()
    combined = pd.concat(frames, ignore_index=True, sort=False)
    combined["stock_id"] = combined["stock_id"].astype(str).str.strip()
    if "date" in combined.columns:
        combined = combined.sort_values(["stock_id", "date"]).drop_duplicates(
            subset=["stock_id", "date"], keep="last"
        )
    return combined.reset_index(drop=True)


def build_custom_candidates_frame(
    stock_ids: Sequence[str],
    prices_df: pd.DataFrame | None,
    cache: FundamentalCacheManager,
    *,
    target_date: date,
) -> pd.DataFrame:
    """將使用者指定標的與其日線歷史組裝為與夜間投委會相容的候選 DataFrame。"""
    from finmind_stock_scanner import classify_latest_signal, describe_ma17_trend

    rows: list[dict[str, object]] = []
    for raw_sid in stock_ids:
        sid = str(raw_sid).strip()
        if not sid:
            continue
        stock_name = ""
        industry = ""
        market = ""
        try:
            stock_name, industry = cache._get_stock_basic_info(sid)  # noqa: SLF001
        except Exception:  # noqa: BLE001
            stock_name, industry = "", ""

        sub = (
            prices_df.loc[prices_df["stock_id"].astype(str) == sid].copy()
            if (prices_df is not None and not prices_df.empty and "stock_id" in prices_df.columns)
            else pd.DataFrame()
        )
        row_data: dict[str, object] = {
            "stock_id": sid,
            "stock_name": stock_name or sid,
            "industry_category": industry or "",
            "market": market,
            "close": None,
            "MA3": None,
            "MA17": None,
            "MA45": None,
            "MA117": None,
            "MA189": None,
            "gap_percent": None,
            "ma17_trend": "",
            "signal": "自選健診",
            "vol_lots": "",
            "vol_ma5_lots": "",
            "vol_ma20_lots": "",
            "vol_status": "-",
            "is_new": False,
            "streak": 1,
            "daily_status": "自選健診",
            "scan_date": target_date.isoformat(),
        }
        if not sub.empty:
            if not stock_name and "stock_name" in sub.columns:
                non_empty = sub["stock_name"].dropna().astype(str).str.strip()
                non_empty = non_empty[non_empty != ""]
                if not non_empty.empty:
                    row_data["stock_name"] = non_empty.iloc[-1]
            if not industry and "industry_category" in sub.columns:
                non_empty_ind = sub["industry_category"].dropna().astype(str).str.strip()
                non_empty_ind = non_empty_ind[non_empty_ind != ""]
                if not non_empty_ind.empty:
                    row_data["industry_category"] = non_empty_ind.iloc[-1]
            if "market" in sub.columns:
                non_empty_mkt = sub["market"].dropna().astype(str).str.strip()
                non_empty_mkt = non_empty_mkt[non_empty_mkt != ""]
                if not non_empty_mkt.empty:
                    row_data["market"] = non_empty_mkt.iloc[-1]

            try:
                analyzed = add_moving_averages(sub)
                latest = analyzed.iloc[-1]
                for col in ("close", "MA3", "MA17", "MA45", "MA117", "MA189"):
                    if col in analyzed.columns:
                        val = _parse_optional_num(latest.get(col))
                        row_data[col] = round(val, 2) if val is not None else None
                ma17_v = _parse_optional_num(row_data["MA17"])
                ma45_v = _parse_optional_num(row_data["MA45"])
                if ma17_v is not None and ma45_v is not None and ma45_v > 0:
                    row_data["gap_percent"] = round((ma17_v - ma45_v) / ma45_v * 100.0, 2)
                if "MA17" in analyzed.columns:
                    row_data["ma17_trend"] = describe_ma17_trend(analyzed["MA17"])
                vol_metrics = _extract_latest_volume_metrics(analyzed)
                row_data.update(vol_metrics)
                sig_info = classify_latest_signal(analyzed)
                if isinstance(sig_info, Mapping) and sig_info.get("signal"):
                    row_data["signal"] = str(sig_info["signal"])
                else:
                    row_data["signal"] = _describe_custom_ma_state(row_data)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to compute MA metrics for custom stock %s: %s", sid, exc)
        rows.append(row_data)
    return pd.DataFrame(rows)


async def run_custom_committee_pipeline(
    stock_ids: Sequence[str],
    *,
    config: Mapping[str, object] | None = None,
    config_path: Path = Path("finmind_scanner.json"),
    online_mode: bool = False,
    force_refresh: bool = False,
    target_date: date | None = None,
    output_dir: Path | None = None,
    cache: FundamentalCacheManager | None = None,
    analyzer: FundamentalAnalyzer | None = None,
    on_progress: object | None = None,
    publish_war_rooms: bool = True,
) -> dict[str, Any]:
    """對使用者自選之單股或多股執行完整投資委員會分析（完全隔離於官方榜單與審計績效）。"""
    t0 = time.monotonic()
    cfg = dict(config) if config is not None else load_scan_config(config_path)
    as_of = target_date or _today_in_taipei()
    output_root = output_dir or Path(str(_cfg(cfg, "output_directory", "finmind_reports")))
    daily_dir = output_root / "daily"

    clean_ids: list[str] = []
    for raw in stock_ids:
        sid = str(raw).strip()
        if sid and sid not in clean_ids:
            clean_ids.append(sid)
    if not clean_ids:
        raise ValueError("stock_ids 不可為空。")

    async def _emit(stage_key: str, msg: str) -> None:
        if callable(on_progress):
            try:
                maybe = on_progress(stage_key, msg)
                if asyncio.iscoroutine(maybe):
                    await maybe
            except Exception:  # noqa: BLE001
                logger.debug("Custom pipeline progress callback ignored error at %s", stage_key, exc_info=True)

    use_batch = not bool(online_mode)
    _, _, batch_poll = resolve_batch_settings(cfg, use_batch)
    batch_timeout = resolve_batch_timeout(cfg)
    portfolio_model = get_vertex_batch_stage2_model() if use_batch else get_vertex_stage2_model()

    limiter = FinMindRequestLimiter(
        output_root / ".state" / "finmind_request_history.sqlite3",
        int(_cfg(cfg, "max_requests_per_hour", 540)),
        float(_cfg(cfg, "min_request_interval_seconds", 6.7)),
    )
    resolved_cache = cache or FundamentalCacheManager()
    if hasattr(resolved_cache, "enable_batch_mode"):
        resolved_cache.enable_batch_mode()
    resolved_analyzer = analyzer or FundamentalAnalyzer(resolved_cache)

    await _emit("sync", "載入日線結構與同步基本面快取中…")
    with _rate_limit_finmind_http_requests(limiter, only_hosts=FINMIND_HOSTS):
        prices_df = await asyncio.to_thread(
            load_custom_prices_dataframe,
            clean_ids,
            target_date=as_of,
            daily_dir=daily_dir,
            config=cfg,
            loader=getattr(resolved_cache, "_finmind", None),
        )
        candidates = await asyncio.to_thread(
            build_custom_candidates_frame,
            clean_ids,
            prices_df,
            resolved_cache,
            target_date=as_of,
        )
        candidates = await asyncio.to_thread(
            enrich_with_taxonomy,
            candidates,
            cfg,
            as_of,
            task_type="STOCK_AI_TAXONOMY",
        )
        market_regime = await asyncio.to_thread(
            fetch_or_load_market_regime,
            daily_directory=daily_dir,
            as_of=as_of,
            loader=getattr(resolved_cache, "_finmind", None),
            benchmark_id=str(_cfg(cfg, "market_benchmark_id", "TAIEX")),
            enable_dual_index_router=bool(_cfg(cfg, "enable_dual_index_regime_router", True)),
        )
        await _emit(
            "stage1",
            "基本面審計師分析中（即時模式）…" if online_mode else "基本面審計師批次分析中…",
        )
        results, failures = await analyze_candidates(
            candidates,
            resolved_cache,
            resolved_analyzer,
            force_ai=force_refresh,
            publish_all=False,
            call_interval=0.5 if online_mode else float(_cfg(cfg, "ai_picker_call_interval_seconds", DEFAULT_CALL_INTERVAL_SECONDS)),
            use_vertex_batch=use_batch,
            poll_interval=batch_poll,
            timeout_seconds=batch_timeout,
            target_date=as_of,
            stage1_task_type="STOCK_AI_STAGE1_DIAGNOSIS",
            online_task_type="STOCK_AI_STAGE1_DIAGNOSIS",
            taxonomy_task_type="STOCK_AI_TAXONOMY",
            stage1_master=bool(online_mode),
            force_sync_cache=bool(force_refresh),
        )

    analyzed = candidates.loc[candidates["stock_id"].isin(results.keys())].reset_index(drop=True)
    if analyzed.empty:
        reason_str = "；".join(f"{sid}: {msg}" for sid, msg in failures) or "所有指定標的皆無法完成基本面分析"
        raise RuntimeError(f"自選分析失敗：{reason_str}")

    # 收集單股基本面摘要與系統硬傷軟性警示（不做 Stage 0 靜默踢除，完整交由紅軍與 CIO 審查）
    stage1_summaries: dict[str, dict[str, Any]] = {}
    row_map = _row_lookup(analyzed)
    for sid, res_data in results.items():
        s1_raw = str(res_data.get("summary") or "").strip()
        try:
            s1_parsed = json.loads(s1_raw) if s1_raw else {}
            if not isinstance(s1_parsed, dict):
                s1_parsed = {}
        except (json.JSONDecodeError, ValueError):
            s1_parsed = {}
        hard_warnings: list[str] = []
        try:
            metrics = await asyncio.to_thread(resolved_analyzer.get_hard_screen_metrics, str(sid))
            row_m = row_map.get(str(sid), {})
            vol_v = _parse_optional_num(row_m.get("vol_lots"))
            if vol_v is not None:
                metrics["vol_lots"] = vol_v
            close_v = _parse_optional_num(row_m.get("close"))
            if close_v is not None and close_v > 0:
                metrics.setdefault("close", close_v)
                if vol_v is not None:
                    metrics.setdefault("turnover_twd", vol_v * close_v * 1000.0)
            hard_warnings = build_hard_warnings(metrics)
        except Exception:  # noqa: BLE001
            hard_warnings = []
        stage1_summaries[str(sid)] = {
            "score": _parse_optional_num(s1_parsed.get("score")),
            "verdict": str(s1_parsed.get("verdict") or "").strip(),
            "highlights": list(s1_parsed.get("highlights") or [])[:4] if isinstance(s1_parsed.get("highlights"), list) else [],
            "risks": list(s1_parsed.get("risks") or [])[:4] if isinstance(s1_parsed.get("risks"), list) else [],
            "hard_warnings": hard_warnings,
            "cached": bool(getattr(res_data.get("report"), "cached", False)),
        }

    decision, audit_records, raw_text, portfolio_model_version = (
        await execute_v61_quality_and_strategic_pipeline(
            analyzed,
            cfg,
            target_date=as_of,
            daily_dir=daily_dir,
            cache=resolved_cache,
            analyzer=resolved_analyzer,
            stage1_results=results,
            market_regime=market_regime,
            max_top=max(len(analyzed), 1),
            model=portfolio_model,
            use_vertex_batch=use_batch,
            poll_interval=batch_poll,
            timeout_seconds=batch_timeout,
            selection_mode="custom",
            dry_run=False,
            prices_override=prices_df,
            enforce_sector_cap_enabled=False,
            enforce_sector_weight_cap=False,
            include_personal_exposure=False,
            bypass_single_low_score_gate=True,
            record_signal_audit=False,
            task_type_prefix="STOCK_AI",
            on_progress=on_progress,
        )
    )

    # 發布／更新各股戰情室 HTML（入選嚴選者疊加價位線）並更新 00_Watchlist_Master
    war_room_urls: dict[str, str] = {}
    if publish_war_rooms and results:
        await _emit("publish", "更新個股戰情室圖表與發布比較報告中…")
        try:
            watchlist_sheet = resolved_cache._get_worksheet("00_Watchlist_Master")  # noqa: SLF001
        except Exception:  # noqa: BLE001
            watchlist_sheet = None
        for sid, res_data in results.items():
            report = res_data.get("report")
            if report is None:
                continue
            trade_levels = _extract_trade_levels_for_chart(decision, audit_records, sid)
            try:
                if trade_levels:
                    try:
                        report.war_room_url = await resolved_analyzer.render_and_publish_war_room_html(
                            sid, getattr(report, "ai_text", ""), trade_levels=trade_levels
                        )
                    except TypeError:
                        report.war_room_url = await resolved_analyzer.render_and_publish_war_room_html(
                            sid, getattr(report, "ai_text", "")
                        )
                else:
                    report.war_room_url = await resolved_analyzer.render_and_publish_war_room_html(
                        sid, getattr(report, "ai_text", "")
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Custom war room publish failed for %s: %s", sid, exc)
            if getattr(report, "war_room_url", None):
                war_room_urls[str(sid)] = str(report.war_room_url)
                if watchlist_sheet is not None:
                    try:
                        resolved_cache._update_watchlist_master(  # noqa: SLF001
                            watchlist_sheet,
                            sid,
                            {"war_room_url": report.war_room_url},
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Failed to update war_room_url for %s: %s", sid, exc)

    now_tw = datetime.now(timezone(timedelta(hours=8)))
    id_suffix = "_".join(clean_ids[:4]) + (f"_p{len(clean_ids) - 4}" if len(clean_ids) > 4 else "")
    run_id = f"{now_tw.strftime('%Y%m%d_%H%M%S')}_{id_suffix}"
    elapsed_sec = round(time.monotonic() - t0, 1)

    candidate_rows_out: dict[str, dict[str, Any]] = {}
    for rec in candidates.to_dict("records"):
        sid_c = str(rec.get("stock_id") or "").strip()
        if not sid_c:
            continue
        candidate_rows_out[sid_c] = {
            "stock_id": sid_c,
            "stock_name": str(rec.get("stock_name") or sid_c),
            "sector": str(rec.get("sub_industry") or rec.get("industry_category") or ""),
            "close": _parse_optional_num(rec.get("close")),
            "MA17": _parse_optional_num(rec.get("MA17")),
            "MA45": _parse_optional_num(rec.get("MA45")),
            "signal": str(rec.get("signal") or ""),
            "vol_status": str(rec.get("vol_status") or ""),
        }

    flush_bq_archives()
    return {
        "run_id": run_id,
        "date": as_of.isoformat(),
        "created_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "online_mode": bool(online_mode),
        "force_refresh": bool(force_refresh),
        "elapsed_seconds": elapsed_sec,
        "stock_ids": clean_ids,
        "market_regime": market_regime,
        "portfolio_model": portfolio_model,
        "portfolio_model_version": portfolio_model_version,
        "decision": decision,
        "audit": audit_records,
        "raw_response": raw_text if decision is None else None,
        "stage1_summaries": stage1_summaries,
        "candidate_rows": candidate_rows_out,
        "war_room_urls": war_room_urls,
        "failures": [{"stock_id": sid, "reason": reason} for sid, reason in failures],
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    load_dotenv()
    parser = argparse.ArgumentParser(description="alignment_signals 財報分析與 AI 嚴選進場標的")
    parser.add_argument("--config", type=Path, default=Path("finmind_scanner.json"))
    parser.add_argument("--date", help="指定分析日期 YYYY-MM-DD（預設今日）")
    parser.add_argument("--force-ai", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--batch", dest="batch", action="store_true", default=None, help="強制使用 Vertex AI Batch")
    parser.add_argument("--no-batch", dest="batch", action="store_false", help="強制使用即時 API")
    args = parser.parse_args(argv)
    return run_from_cli(
        config_path=args.config,
        target_date=args.date,
        force_ai=args.force_ai,
        dry_run=args.dry_run,
        use_batch=args.batch,
    )


if __name__ == "__main__":
    raise SystemExit(main())
