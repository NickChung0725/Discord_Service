"""List Taiwan stock markets and scan FinMind prices for MA45/MA17 signals."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import gspread
from gspread.exceptions import APIError
import pandas as pd
import requests
from dotenv import load_dotenv
from FinMind.data import DataLoader

import quant  # noqa: F401 - registers services/, quant/, taishin/ on sys.path
from fundamental_config import SHEET_SCHEMAS

logger = logging.getLogger(__name__)

MARKET_TYPES = {
    "上市": {"twse"},
    "上櫃": {"tpex"},
    "興櫃": {"emerging", "rotc", "esb"},
}
MARKET_CODES = {"上市": "twse", "上櫃": "tpex", "興櫃": "emerging"}
STOCK_INFO_COLUMNS = {"stock_id", "stock_name", "industry_category", "type"}
PRICE_COLUMNS = {"date", "close"}
MOVING_AVERAGE_PERIODS = (3, 17, 45, 117, 189)
ALIGNMENT_MIN_GAP_PERCENT = -1.5
ALIGNMENT_MAX_GAP_PERCENT = 2.5
ALIGNMENT_MIN_PRICE_TWD = 30.0
ALIGNMENT_MAX_BIAS17_PCT = 10.0
ALIGNMENT_MIN_CLOSE_STRENGTH = 0.30
ALIGNMENT_MAX_DAILY_DROP_PCT = -3.0
ALIGNMENT_MIN_MA45_SLOPE_5D_PCT = -1.0
CORPORATE_ACTION_GAP_GUARD_PCT = 11.0
NEAR_CROSS_PERCENT = ALIGNMENT_MAX_GAP_PERCENT
REQUEST_PAUSE_SECONDS = 6.2
REQUEST_TIMEOUT_SECONDS = 30
INDICATOR_HISTORY_MONTHS = 12
REPORT_HISTORY_MONTHS = 6
DISCORD_API_BASE_URL = "https://discord.com/api/v10"
TAIPEI_TIMEZONE = ZoneInfo("Asia/Taipei")
DISCORD_POST_PAUSE_SECONDS = 1.0
SIGNAL_TRACKER_SHEET_NAME = "MA_Signal_Tracker"
SIGNAL_TRACKER_HEADERS = list(SHEET_SCHEMAS[SIGNAL_TRACKER_SHEET_NAME])
REBOUND_WATCHLIST_SHEET_NAME = "Rebound_Watchlist"
REBOUND_WATCHLIST_HEADERS = list(SHEET_SCHEMAS[REBOUND_WATCHLIST_SHEET_NAME])
REBOUND_SUPPORT_MIN_PCT = -1.5
REBOUND_SUPPORT_MAX_PCT = 2.5
REBOUND_MIN_RETURN_TO_MA17_PCT = 5.0
REBOUND_R1_MIN_ROOM_PCT = 3.0
REBOUND_MIN_CLOSE_STRENGTH = 0.55
REBOUND_LOOKBACK_DAYS = 60
REBOUND_R2_MAX_CLOSE_GAP_PCT = 7.0
REBOUND_R2_MIN_L12_GAP_PCT = -5.0
REBOUND_MIN_DROP_ATR_MULT = 3.5
REBOUND_MIN_RR_RATIO = 1.2
REBOUND_CSV_COLUMNS = [
    "market",
    "industry_category",
    "stock_id",
    "stock_name",
    "date",
    "close",
    "high_60d",
    "drop_amount",
    "drop_pct",
    "rebound_subtype",
    "support_ma",
    "support_price",
    "support_gap_pct",
    "target_ma17",
    "potential_return_pct",
    "close_strength",
    "K9",
    "D9",
    "MACD_OSC",
    "MA3",
    "MA17",
    "MA45",
    "MA117",
    "MA189",
    "ideal_buy_zone_low",
    "ideal_buy_zone_high",
    "chase_limit_price",
    "hard_stop_loss",
    "tp1_price",
    "deterministic_rr_ratio",
    "vol_lots",
    "vol_ma5_lots",
    "vol_ma20_lots",
    "vol_status",
    "room_from_close_pct",
    "room_from_support_pct",
    "drop_atr_mult",
    "med_vol_20d_lots",
    "med_turnover_20d_yi",
]
EXCLUDED_INDUSTRY_CATEGORIES = {
    "ETF",
    "ETN",
    "Index",
    "大盤",
    "所有證券",
    "受益證券",
    "上櫃ETF",
    "上櫃指數股票型基金(ETF)",
    "指數投資證券(ETN)",
}


def _today_in_taipei() -> date:
    return datetime.now(TAIPEI_TIMEZONE).date()


class FinMindRequestLimiter:
    """Persist a rolling-window FinMind request budget across process restarts."""

    def __init__(
        self,
        database_path: Path,
        max_requests_per_hour: int,
        min_interval_seconds: float,
    ) -> None:
        if not 1 <= max_requests_per_hour <= 540:
            raise ValueError(
                "max_requests_per_hour must be between 1 and 540 to reserve "
                "at least 60 requests of the 600/hour account limit."
            )
        if min_interval_seconds < 3600 / max_requests_per_hour:
            raise ValueError(
                "min_interval_seconds must be at least "
                "3600 / max_requests_per_hour."
            )

        self.database_path = database_path
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.max_requests_per_hour = max_requests_per_hour
        self.min_interval_seconds = min_interval_seconds
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS request_times ("
                "requested_at REAL PRIMARY KEY)"
            )
            connection.commit()

    def wait_for_slot(self) -> None:
        while True:
            now = time.time()
            with closing(
                sqlite3.connect(self.database_path, timeout=30)
            ) as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "DELETE FROM request_times WHERE requested_at <= ?",
                    (now - 3600,),
                )
                row = connection.execute(
                    "SELECT COUNT(*), MIN(requested_at), MAX(requested_at) "
                    "FROM request_times"
                ).fetchone()
                request_count, oldest_request, latest_request = row
                wait_seconds = 0.0
                if request_count >= self.max_requests_per_hour:
                    wait_seconds = oldest_request + 3600 - now
                if latest_request is not None:
                    wait_seconds = max(
                        wait_seconds,
                        self.min_interval_seconds - (now - latest_request),
                    )
                if wait_seconds <= 0:
                    connection.execute(
                        "INSERT INTO request_times (requested_at) VALUES (?)",
                        (now,),
                    )
                    connection.commit()
                    return
                connection.rollback()
            time.sleep(wait_seconds + 0.05)


@contextmanager
def _rate_limit_finmind_http_requests(
    limiter: FinMindRequestLimiter,
    only_hosts: tuple[str, ...] | None = None,
):
    """Throttle HTTP requests. If `only_hosts` is given, only matching URLs consume the budget."""
    original_send = requests.adapters.HTTPAdapter.send

    def rate_limited_send(
        adapter: requests.adapters.HTTPAdapter,
        request: requests.PreparedRequest,
        *args: object,
        **kwargs: object,
    ) -> requests.Response:
        if only_hosts is None or any(host in (request.url or "") for host in only_hosts):
            limiter.wait_for_slot()
        return original_send(adapter, request, *args, **kwargs)

    requests.adapters.HTTPAdapter.send = rate_limited_send
    try:
        yield
    finally:
        requests.adapters.HTTPAdapter.send = original_send


def _atomic_write_csv(frame: pd.DataFrame, path: Path) -> None:
    temporary_path = path.with_name(f".{path.name}.tmp")
    try:
        frame.to_csv(temporary_path, index=False, encoding="utf-8-sig")
        temporary_path.replace(path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def _validate_stock_info(stock_info: pd.DataFrame) -> None:
    missing = sorted(STOCK_INFO_COLUMNS.difference(stock_info.columns))
    if missing:
        raise RuntimeError(
            "FinMind 股票清單缺少必要欄位：" + ", ".join(missing)
        )


def _get_market_types(market: str) -> set[str]:
    try:
        return MARKET_TYPES[market]
    except KeyError as error:
        raise ValueError(
            f"不支援的市場 {market!r}；請選擇："
            + "、".join(MARKET_TYPES)
        ) from error


def _filter_market(stock_info: pd.DataFrame, market: str) -> pd.DataFrame:
    _validate_stock_info(stock_info)
    accepted_types = _get_market_types(market)
    market_mask = stock_info["type"].astype(str).str.strip().str.lower().isin(
        accepted_types
    )
    matched = stock_info.loc[market_mask].copy()
    if matched.empty:
        available = sorted(stock_info["type"].dropna().astype(str).unique())
        raise RuntimeError(
            f"FinMind 未回傳{market}股票（預期市場代碼："
            f"{', '.join(sorted(accepted_types))}；實際代碼："
            f"{', '.join(available)}）。"
        )
    return matched


def list_markets(stock_info: pd.DataFrame) -> pd.DataFrame:
    _validate_stock_info(stock_info)
    counts = stock_info["type"].astype(str).str.strip().str.lower().value_counts()
    rows = [
        {
            "market": market,
            "market_code": code,
            "stock_count": int(sum(counts.get(item, 0) for item in aliases)),
        }
        for market, aliases in MARKET_TYPES.items()
        for code in [MARKET_CODES[market]]
    ]
    known_codes = set().union(*MARKET_TYPES.values())
    rows.extend(
        {
            "market": f"其他（{market_type}）",
            "market_code": market_type,
            "stock_count": int(count),
        }
        for market_type, count in counts.items()
        if market_type not in known_codes
    )
    return pd.DataFrame(rows)


def list_industries(
    stock_info: pd.DataFrame, market: str | None = None
) -> pd.DataFrame:
    _validate_stock_info(stock_info)
    selected = (
        _filter_market(stock_info, market)
        if market is not None
        else stock_info.copy()
    )
    return (
        selected.dropna(subset=["industry_category"])
        .groupby("industry_category", as_index=False)
        .agg(stock_count=("stock_id", "nunique"))
        .sort_values("industry_category")
        .reset_index(drop=True)
    )


def select_stocks(
    stock_info: pd.DataFrame, market: str, industry: str
) -> pd.DataFrame:
    market_stocks = _filter_market(stock_info, market)
    selected = market_stocks.loc[
        market_stocks["industry_category"].astype(str).str.strip() == industry
    ].copy()
    if selected.empty:
        industries = sorted(
            market_stocks["industry_category"].dropna().astype(str).unique()
        )
        raise ValueError(
            f"{market}找不到產業「{industry}」。可用產業："
            + "、".join(industries)
        )
    return selected.drop_duplicates(subset=["stock_id"]).reset_index(drop=True)


def add_momentum_indicators(prices: pd.DataFrame) -> pd.DataFrame:
    """純向量化補齊 9 日 KD (K9, D9)、MACD(12,26,9) 柱狀體 (MACD_OSC) 與成交量均線，不覆蓋既有 MA3~MA189。"""
    result = prices.copy()
    result["date"] = pd.to_datetime(result["date"], errors="coerce")
    result["close"] = pd.to_numeric(result["close"], errors="coerce")
    result = (
        result.dropna(subset=["date", "close"])
        .sort_values("date")
        .drop_duplicates(subset=["date"], keep="last")
        .reset_index(drop=True)
    )
    if "Trading_Volume" in result.columns and "vol_lots" not in result.columns:
        vol_shares = pd.to_numeric(result["Trading_Volume"], errors="coerce")
        result["vol_lots"] = (vol_shares / 1000.0).round(0)
        result["vol_ma5_lots"] = (
            result["vol_lots"].rolling(window=5, min_periods=1).mean().round(0)
        )
        result["vol_ma20_lots"] = (
            result["vol_lots"].rolling(window=20, min_periods=1).mean().round(0)
        )

    ema12 = result["close"].ewm(span=12, adjust=False).mean()
    ema26 = result["close"].ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    result["MACD_DIF"] = dif.round(4)
    result["MACD_DEA"] = dea.round(4)
    result["MACD_OSC"] = (dif - dea).round(4)

    delta = result["close"].diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / 14.0, min_periods=1, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / 14.0, min_periods=1, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, float("nan"))
    rsi = 100.0 - (100.0 / (1.0 + rs))
    result["RSI14"] = rsi.fillna(50.0).clip(0.0, 100.0).round(2)

    bb_mid = result["close"].rolling(window=20, min_periods=5).mean()
    bb_std = result["close"].rolling(window=20, min_periods=5).std(ddof=0).fillna(0.0)
    result["BB_MID"] = bb_mid.round(2)
    result["BB_UPPER"] = (bb_mid + 2.0 * bb_std).round(2)
    result["BB_LOWER"] = (bb_mid - 2.0 * bb_std).round(2)

    high_col = "high" if "high" in result.columns else ("max" if "max" in result.columns else None)
    low_col = "low" if "low" in result.columns else ("min" if "min" in result.columns else None)
    if high_col and low_col:
        high_s = pd.to_numeric(result[high_col], errors="coerce")
        low_s = pd.to_numeric(result[low_col], errors="coerce")
        low_9 = low_s.rolling(window=9, min_periods=1).min()
        high_9 = high_s.rolling(window=9, min_periods=1).max()
        denom = (high_9 - low_9).replace(0.0, float("nan"))
        rsv = ((result["close"] - low_9) / denom * 100.0).fillna(50.0).clip(0.0, 100.0)
        result["K9"] = rsv.ewm(com=2, adjust=False).mean().round(2)
        result["D9"] = result["K9"].ewm(com=2, adjust=False).mean().round(2)
    else:
        result["K9"] = float("nan")
        result["D9"] = float("nan")
    return result


def add_moving_averages(prices: pd.DataFrame) -> pd.DataFrame:
    missing = sorted(PRICE_COLUMNS.difference(prices.columns))
    if missing:
        raise RuntimeError("FinMind 日線資料缺少必要欄位：" + ", ".join(missing))

    result = prices.copy()
    result["date"] = pd.to_datetime(result["date"], errors="coerce")
    result["close"] = pd.to_numeric(result["close"], errors="coerce")
    result = (
        result.dropna(subset=["date", "close"])
        .sort_values("date")
        .drop_duplicates(subset=["date"], keep="last")
        .reset_index(drop=True)
    )
    for period in MOVING_AVERAGE_PERIODS:
        result[f"MA{period}"] = result["close"].rolling(
            window=period, min_periods=period
        ).mean()

    if "Trading_Volume" in result.columns:
        vol_shares = pd.to_numeric(result["Trading_Volume"], errors="coerce")
        result["vol_lots"] = (vol_shares / 1000.0).round(0)
        result["vol_ma5_lots"] = (
            result["vol_lots"].rolling(window=5, min_periods=1).mean().round(0)
        )
        result["vol_ma20_lots"] = (
            result["vol_lots"].rolling(window=20, min_periods=1).mean().round(0)
        )

    return add_momentum_indicators(result)


# --------------------------------------------------------------------------- #
# SASD v5.4.0 Phase 1：確定性結構點位（算術歸 Python）與新聞量價反應對齊
# --------------------------------------------------------------------------- #
SIGNAL_RIGHT_BREAKOUT = "RIGHT_BREAKOUT"
SIGNAL_STYLE_B_PULLBACK = "STYLE_B_PULLBACK"
RR_WARNING_THRESHOLD = 1.8
NEWS_TAG_DISTRIBUTION = "【⚠️ 爆量收黑/長上影線：疑似利多出貨】"
NEWS_TAG_STRONG_BUY = "【🔥 帶量長紅實質表態：市場正面買單】"
NEWS_TAG_NEUTRAL = "【➖ 量價反應中性】"


def _normalize_ohlcv(prices: pd.DataFrame) -> pd.DataFrame:
    """統一 OHLCV 欄位（支援 FinMind 的 max/min/Trading_Volume 與一般 high/low/volume），依日期升冪。"""
    frame = prices.copy()
    rename: dict[str, str] = {}
    if "high" not in frame.columns and "max" in frame.columns:
        rename["max"] = "high"
    if "low" not in frame.columns and "min" in frame.columns:
        rename["min"] = "low"
    if "volume" not in frame.columns:
        if "Trading_Volume" in frame.columns:
            rename["Trading_Volume"] = "volume"
        elif "vol_lots" in frame.columns:
            rename["vol_lots"] = "volume"
    frame = frame.rename(columns=rename)
    for column in ("open", "high", "low", "close", "volume"):
        if column not in frame.columns:
            frame[column] = float("nan") if column != "open" else frame.get("close")
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    return (
        frame.dropna(subset=["date", "close", "high", "low"])
        .sort_values("date")
        .drop_duplicates(subset=["date"], keep="last")
        .reset_index(drop=True)
    )


def compute_atr(frame: pd.DataFrame, period: int = 14) -> float | None:
    """近 period 日真實波動幅度均值（輸入需為已正規化、升冪之 OHLC）。"""
    if len(frame) < period + 1:
        return None
    prev_close = frame["close"].shift(1)
    true_range = pd.concat(
        [
            frame["high"] - frame["low"],
            (frame["high"] - prev_close).abs(),
            (frame["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    value = true_range.tail(period).mean()
    return float(value) if pd.notna(value) else None


def compute_volume_poc(frame: pd.DataFrame, window: int = 60, top_n: int = 3) -> float | None:
    """近 window 日成交量前 top_n 大交易日之典型價格 (H+L+C)/3 成交量加權均價。"""
    recent = frame.tail(window).dropna(subset=["volume"])
    recent = recent.loc[recent["volume"] > 0]
    if recent.empty:
        return None
    top = recent.nlargest(top_n, "volume")
    typical = (top["high"] + top["low"] + top["close"]) / 3.0
    total_volume = float(top["volume"].sum())
    if total_volume <= 0:
        return None
    return float((typical * top["volume"]).sum() / total_volume)


def infer_signal_type(prices: pd.DataFrame) -> str:
    """收盤仍貼近 17MA（≤ MA17 + 0.4 ATR）視為回測型，否則視為右側突破型。"""
    frame = _normalize_ohlcv(prices)
    atr = compute_atr(frame)
    if atr is None or len(frame) < 17:
        return SIGNAL_RIGHT_BREAKOUT
    ma17 = float(frame["close"].tail(17).mean())
    close_t = float(frame["close"].iloc[-1])
    return SIGNAL_STYLE_B_PULLBACK if close_t <= ma17 + 0.4 * atr else SIGNAL_RIGHT_BREAKOUT


def compute_deterministic_trade_setup(
    prices: pd.DataFrame,
    signal_type: str | None = None,
) -> dict[str, object] | None:
    """計算確定性交易點位（ATR、60 日量 POC、追價上限、硬停損、TP1、風報比）。

    資料不足（< 15 根 K 線）回傳 None。價格一律由 Python 產生，禁止 AI 自行捏造。
    """
    frame = _normalize_ohlcv(prices)
    atr = compute_atr(frame)
    if atr is None or atr <= 0 or len(frame) < 15:
        return None
    close_t = float(frame["close"].iloc[-1])
    low_t = float(frame["low"].iloc[-1])
    ma17 = float(frame["close"].tail(17).mean())
    resolved = signal_type or infer_signal_type(frame)

    poc = compute_volume_poc(frame)
    if poc is not None and poc > close_t and (poc - close_t) / close_t > 0.015:
        tp1_price = round(poc, 2)
        tp1_source = "VOLUME_POC_RESISTANCE"
    else:
        tp1_price = round(close_t + 3.0 * atr, 2)
        tp1_source = "ATR_3X_TARGET"

    if resolved == SIGNAL_STYLE_B_PULLBACK:
        buy_low = round(ma17, 2)
        buy_high = round(min(close_t, ma17 + 0.4 * atr), 2)
        buy_high = max(buy_high, buy_low)
        entry_ref = buy_high
        chase_limit = buy_high
        hard_stop = round(buy_low - 1.0 * atr, 2)
    else:
        resolved = SIGNAL_RIGHT_BREAKOUT
        entry_ref = round(close_t, 2)
        buy_low = buy_high = entry_ref
        chase_limit = round(min(close_t + 0.8 * atr, close_t * 1.035), 2)
        hard_stop = round(min(low_t, ma17) - 0.2 * atr, 2)

    risk = entry_ref - hard_stop
    rr_ratio: float | None = None
    rr_warning = ""
    if risk <= 0:
        rr_warning = "POOR_RR_RATIO"
    else:
        rr_ratio = round((tp1_price - entry_ref) / risk, 2)
        if rr_ratio < RR_WARNING_THRESHOLD:
            rr_warning = "POOR_RR_RATIO"

    return {
        "signal_type": resolved,
        "close_t": round(close_t, 2),
        "ma17_t": round(ma17, 2),
        "atr_14": round(atr, 2),
        "volume_poc_60d": round(poc, 2) if poc is not None else None,
        "entry_reference_price": entry_ref,
        "ideal_buy_zone_low": buy_low,
        "ideal_buy_zone_high": buy_high,
        "chase_limit_price": chase_limit,
        "hard_stop_loss": hard_stop,
        "tp1_price": tp1_price,
        "tp1_source": tp1_source,
        "deterministic_rr_ratio": rr_ratio,
        "rr_warning": rr_warning,
    }


def round_tw_tick(price: float) -> float:
    """依台股升降單位規則將價格對齊至合法 Tick。"""
    if price < 10.0:
        step = 0.01
    elif price < 50.0:
        step = 0.05
    elif price < 100.0:
        step = 0.1
    elif price < 500.0:
        step = 0.5
    elif price < 1000.0:
        step = 1.0
    else:
        step = 5.0
    return round(round(float(price) / step) * step, 2)


def _snap_to_psychological_support(raw_price: float) -> float:
    """台股整數心理關卡磁吸函數：若落在 50 元倍數（<100 則 10 元倍數）下方 1.0% 以內，向上吸附至關卡價。"""
    if raw_price <= 0:
        return raw_price
    unit = 50.0 if raw_price >= 95.0 else 10.0
    next_level = ((int(raw_price // unit)) + 1) * unit
    gap_ratio = (next_level - raw_price) / next_level
    if 0.0 < gap_ratio <= 0.01:
        return round_tw_tick(next_level)
    return round_tw_tick(raw_price)


def compute_rebound_trade_setup(
    prices: pd.DataFrame,
    *,
    support_ma: str | None = None,
    support_price: float | None = None,
    rebound_subtype: str | None = None,
) -> dict[str, object] | None:
    """計算型態 A 反彈專屬確定性點位與 3 層結構錨點選單 (SASD v6.0)。"""
    frame = _normalize_ohlcv(prices)
    atr = compute_atr(frame)
    if atr is None or atr <= 0 or len(frame) < 15:
        return None

    close_t = float(frame["close"].iloc[-1])
    last_row = frame.iloc[-1]
    ma17 = _parse_optional_float(last_row.get("MA17")) or float(frame["close"].tail(17).mean())
    ma45 = _parse_optional_float(last_row.get("MA45")) or (
        float(frame["close"].tail(45).mean()) if len(frame) >= 45 else ma17
    )
    ma117 = _parse_optional_float(last_row.get("MA117")) or (
        float(frame["close"].tail(117).mean()) if len(frame) >= 117 else ma45
    )
    ma189 = _parse_optional_float(last_row.get("MA189")) or (
        float(frame["close"].tail(189).mean()) if len(frame) >= 189 else ma117
    )

    ma_lookup = {"45MA": ma45, "117MA": ma117, "189MA": ma189}
    resolved_ma_name = support_ma if support_ma in ma_lookup else None
    p_ma = float(support_price) if (support_price is not None and support_price > 0) else 0.0
    if p_ma <= 0:
        if resolved_ma_name:
            p_ma = ma_lookup[resolved_ma_name]
        else:
            # 自動挑選最貼近 close_t 且 <= close_t * 1.005 的長均線（嚴禁把上方壓力當成下檔支撐）
            below_candidates = [(name, val) for name, val in ma_lookup.items() if 0 < val <= close_t * 1.005]
            if below_candidates:
                resolved_ma_name, p_ma = min(below_candidates, key=lambda item: abs(close_t - item[1]))
            else:
                resolved_ma_name, p_ma = "", close_t

    recent_12 = frame.tail(12)
    l12_idx = recent_12["low"].idxmin()
    l12 = float(recent_12.loc[l12_idx, "low"])
    after_l12 = frame.loc[l12_idx:]
    h_rebound = float(after_l12["high"].max()) if not after_l12.empty else float(recent_12["high"].max())
    h_rebound = max(h_rebound, close_t, l12)

    p_fib_30 = l12 + 0.30 * (h_rebound - l12)
    p_fib_786 = l12 + 0.214 * (h_rebound - l12)
    magnet_ma = _snap_to_psychological_support(p_ma)

    buy_low = round_tw_tick(p_ma * 1.005)
    buy_high = round_tw_tick(max(p_fib_30, magnet_ma, buy_low))
    if rebound_subtype == "REBOUND_TOUCH_HOLD" and close_t < buy_low:
        buy_low = round_tw_tick(min(close_t, p_ma * 1.005))
        buy_high = round_tw_tick(max(close_t, magnet_ma))

    # v7.0.3：買區上緣不得高於現價（支撐必須位於現價下方或等於現價，嚴禁把上方壓力當支撐）
    close_tick = round_tw_tick(close_t)
    buy_high = min(buy_high, close_tick)
    buy_low = min(buy_low, buy_high)
    entry_ref = round_tw_tick((buy_low + buy_high) / 2.0)
    chase_limit = buy_high
    # SASD v6.5.0：停損緊貼左腳結構低點 (l12 - 0.3 ATR)，避免急跌後 ATR14 膨脹把停損拉遠至 -15% 導致 R:R 死結
    struct_stop = min(l12 * 0.994, l12 - 0.3 * atr)
    max_below_l12 = min(l12 * 0.994, l12 * 0.96)
    hard_stop = round_tw_tick(max(struct_stop, max_below_l12))
    if hard_stop >= l12:
        hard_stop = round_tw_tick(l12 * 0.994)

    poc = compute_volume_poc(frame)
    # TP1 必須同時高於買區上緣 (+3%) 與今日收盤 (+0.5%)，杜絕 TP1 低於今日收盤價之失真
    tp1_floor = max(buy_high * 1.03, close_t * 1.005)
    overhead_candidates: list[tuple[float, str]] = []
    if ma17 > tp1_floor:
        overhead_candidates.append((ma17, "MA17_RESISTANCE"))
    if ma117 > tp1_floor and abs(ma117 - p_ma) > 1e-6:
        overhead_candidates.append((ma117, "MA117_RESISTANCE"))
    if ma45 > tp1_floor and abs(ma45 - p_ma) > 1e-6:
        overhead_candidates.append((ma45, "MA45_RESISTANCE"))
    if poc is not None and poc > tp1_floor:
        overhead_candidates.append((poc, "VOLUME_POC_RESISTANCE"))

    if overhead_candidates:
        raw_tp1, tp1_source = min(overhead_candidates, key=lambda item: item[0])
        tp1_price = round_tw_tick(raw_tp1)
    else:
        tp1_price = round_tw_tick(max(buy_high, close_t) + 2.5 * atr)
        tp1_source = "ATR_2_5X_REBOUND_TARGET"

    risk = buy_high - hard_stop
    rr_ratio: float | None = None
    rr_warning = ""
    if risk <= 0:
        rr_warning = "POOR_RR_RATIO"
    else:
        rr_ratio = round((tp1_price - buy_high) / risk, 2)
        if rr_ratio < RR_WARNING_THRESHOLD:
            rr_warning = "POOR_RR_RATIO"

    tier2_high = round_tw_tick(min(max(p_fib_786, buy_low * 0.992), buy_low * 0.995))
    if tier2_high >= buy_low:
        tier2_high = round_tw_tick(buy_low * 0.99)
    tier2_low = round_tw_tick(min(p_fib_786, buy_low * 0.985, tier2_high))
    tier3_low = round_tw_tick(l12)
    raw_tier3_high = round_tw_tick(max(l12 * 1.015, hard_stop + 0.5 * atr))
    # 嚴格避免支撐#3 與支撐#2 區間重疊
    tier3_high = round_tw_tick(min(raw_tier3_high, tier2_low * 0.995)) if tier2_low > tier3_low else tier3_low
    if tier3_high < tier3_low:
        tier3_high = tier3_low

    def _fmt_band(lo_v: float, hi_v: float) -> str:
        lo_s, hi_s = (lo_v, hi_v) if lo_v <= hi_v else (hi_v, lo_v)
        return f"{hi_s:.2f}" if abs(hi_s - lo_s) < 1e-6 else f"{lo_s:.2f}~{hi_s:.2f}"

    tier1_label = (
        f"{resolved_ma_name}與整數關卡"
        if (resolved_ma_name and p_ma <= close_t * 1.005)
        else "現價／短線整數關卡"
    )
    return {
        "signal_type": SIGNAL_STYLE_B_PULLBACK,
        "rebound_subtype": rebound_subtype or "REBOUND_TOUCH_HOLD",
        "support_ma": resolved_ma_name or "現價",
        "support_price": round(p_ma, 2),
        "close_t": round(close_t, 2),
        "ma17_t": round(ma17, 2),
        "atr_14": round(atr, 2),
        "left_foot_low_12d": round(l12, 2),
        "rebound_high_12d": round(h_rebound, 2),
        "volume_poc_60d": round(poc, 2) if poc is not None else None,
        "entry_reference_price": entry_ref,
        "ideal_buy_zone_low": buy_low,
        "ideal_buy_zone_high": buy_high,
        "chase_limit_price": chase_limit,
        "hard_stop_loss": hard_stop,
        "tp1_price": tp1_price,
        "tp1_source": tp1_source,
        "deterministic_rr_ratio": rr_ratio,
        "rr_warning": rr_warning,
        "tier1_price": buy_high,
        "tier2_price": tier2_high,
        "tier3_price": tier3_high,
        "anchor_tiers": {
            "tier1_aggressive_support": f"{_fmt_band(buy_low, buy_high)}（{tier1_label}）",
            "tier2_steady_washout": f"{_fmt_band(tier2_low, tier2_high)}（短波回測/破線洗盤區）",
            "tier3_extreme_left_foot": f"{_fmt_band(tier3_low, tier3_high)}（前波左腳低點防守區）",
        },
    }


def _classify_candle_shadow(
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    pct_chg: float | None = None,
) -> str:
    rng = high_p - low_p
    if pct_chg is not None:
        if pct_chg >= 9.5:
            return "🔴漲停鎖死" if rng <= 0 else "🔴漲停長紅"
        if pct_chg <= -9.5:
            return "🟢跌停鎖死" if rng <= 0 else "🟢跌停長黑"
    if rng <= 0:
        return "一字/平盤"
    body = abs(close_p - open_p)
    upper = high_p - max(open_p, close_p)
    lower = min(open_p, close_p) - low_p
    # v7.0.3：長紅/長黑除「實體佔振幅 >= 65%」外，另需實體絕對幅度 >= 2.0%（避免 -0.5% 小黑被誤標長黑）
    body_pct = (body / open_p * 100.0) if open_p > 0 else 0.0
    big_body = body_pct >= 2.0
    if lower >= rng * 0.42 and lower > upper * 1.3:
        return "🛡️長下影承接"
    if upper >= rng * 0.42 and upper > lower * 1.3:
        return "⚠️長上影壓力"
    if close_p > open_p and body >= rng * 0.65 and big_body:
        return "🔥實體長紅"
    if close_p < open_p and body >= rng * 0.65 and big_body:
        return "🌧️實體長黑"
    return "一般震盪"


def compute_relative_strength_and_beta(
    stock_prices: pd.DataFrame,
    benchmark_prices: pd.DataFrame | None,
) -> dict[str, Any] | None:
    """純本地計算個股相對大盤之近 5 日 / 20 日超額報酬 (RS) 與 60 日 Beta 值（零外部 API 配額）。"""
    if (
        stock_prices is None
        or stock_prices.empty
        or benchmark_prices is None
        or benchmark_prices.empty
    ):
        return None
    s_norm = _normalize_ohlcv(stock_prices)
    b_norm = _normalize_ohlcv(benchmark_prices)
    if s_norm.empty or b_norm.empty:
        return None

    s_df = s_norm[["date", "close"]].rename(columns={"close": "s_close"}).drop_duplicates(subset=["date"], keep="last")
    b_df = b_norm[["date", "close"]].rename(columns={"close": "b_close"}).drop_duplicates(subset=["date"], keep="last")
    merged = pd.merge(s_df, b_df, on="date", how="inner").sort_values("date").reset_index(drop=True)
    if len(merged) < 6:
        return None

    s_close = merged["s_close"].astype(float)
    b_close = merged["b_close"].astype(float)

    def _window_ret(series: pd.Series, window: int) -> float | None:
        if len(series) <= window:
            return None
        base = float(series.iloc[-(window + 1)])
        cur = float(series.iloc[-1])
        if base <= 0:
            return None
        return round((cur / base - 1.0) * 100.0, 2)

    s_ret_5d = _window_ret(s_close, 5)
    b_ret_5d = _window_ret(b_close, 5)
    rs_5d = round(s_ret_5d - b_ret_5d, 2) if (s_ret_5d is not None and b_ret_5d is not None) else None

    s_ret_20d = _window_ret(s_close, 20)
    b_ret_20d = _window_ret(b_close, 20)
    rs_20d = round(s_ret_20d - b_ret_20d, 2) if (s_ret_20d is not None and b_ret_20d is not None) else None

    beta_60d: float | None = None
    ret_df = pd.DataFrame({
        "s_ret": s_close.pct_change(),
        "b_ret": b_close.pct_change(),
    }).dropna().tail(60)
    if len(ret_df) >= 20:
        var_b = float(ret_df["b_ret"].var())
        if var_b > 1e-12:
            cov_sb = float(ret_df["s_ret"].cov(ret_df["b_ret"]))
            beta_60d = round(cov_sb / var_b, 2)

    if rs_5d is None and rs_20d is None and beta_60d is None:
        return None

    # 抗跌／強弱風格標籤（解耦低 Beta 波動屬性與短線 RS 強弱，避免 Beta=0.34 被誤標「隨大盤同步」）
    tag = "➖ 隨大盤同步"
    if beta_60d is not None and beta_60d <= 0.85 and (rs_5d or 0.0) >= 1.0:
        tag = "🛡️ 低Beta相對抗跌防禦"
    elif (rs_5d or 0.0) >= 2.0 and (rs_20d or 0.0) >= 3.0:
        tag = "🔥 強於大盤領漲強勢"
    elif beta_60d is not None and beta_60d >= 1.25 and (rs_5d or 0.0) <= -2.0:
        tag = "⚠️ 高Beta補跌弱勢"
    elif beta_60d is not None and beta_60d <= 0.65:
        tag = "🛡️ 低Beta低波動防禦（短線偏弱修正）" if (rs_5d or 0.0) <= -2.0 else "🛡️ 低Beta低波動防禦（短線同步整理）"
    elif (rs_5d or 0.0) <= -2.0 and (rs_20d or 0.0) <= -3.0:
        tag = "⚠️ 弱於大盤修正"

    parts: list[str] = []
    if rs_5d is not None:
        parts.append(f"近5日超額報酬 {rs_5d:+.2f}%（個股 {s_ret_5d:+.2f}% vs 大盤 {b_ret_5d:+.2f}%）")
    if rs_20d is not None:
        parts.append(f"近20日超額報酬 {rs_20d:+.2f}%")
    if beta_60d is not None:
        parts.append(f"60日 Beta={beta_60d:.2f}（{tag}）")

    return {
        "rs_5d_pct": rs_5d,
        "rs_20d_pct": rs_20d,
        "beta_60d": beta_60d,
        "rs_tag": tag,
        "summary": "｜".join(parts),
    }


def summarize_tdcc_multiweek_trend(
    df_holding: pd.DataFrame | None,
    *,
    paid_in_capital_twd: float | None = None,
    close_price: float | None = None,
) -> dict[str, Any] | None:
    """將近 8~12 週集保股權分散表濃縮成高訊號單行摘要（含動態 400/1000 張門檻與資料基準日）。

    動態大戶門檻：
    - 股價 > 200 元 或 股本 < 50 億（含缺股本）➔ 採 400 張以上大戶
    - 股本 >= 50 億 且 股價 <= 200 元 ➔ 採 1,000 張以上大戶
    """
    if df_holding is None or not isinstance(df_holding, pd.DataFrame) or df_holding.empty:
        return None
    frame = df_holding.copy()
    if "date" not in frame.columns or "HoldingSharesLevel" not in frame.columns:
        return None
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame["percent"] = pd.to_numeric(frame.get("percent"), errors="coerce")
    frame = frame.dropna(subset=["date", "percent"])
    if frame.empty:
        return None

    dates = sorted(frame["date"].unique())
    if not dates:
        return None

    use_1000 = (
        paid_in_capital_twd is not None
        and paid_in_capital_twd >= 5_000_000_000
        and (close_price is None or close_price <= 200.0)
    )
    big_lots = 1000 if use_1000 else 400
    threshold_shares = big_lots * 1000

    def _calc_day_stats(day: object) -> tuple[float, float, int | None]:
        day_rows = frame.loc[frame["date"] == day]
        major_pct = 0.0
        retail_pct = 0.0
        for row in day_rows.itertuples(index=False):
            lvl_raw = str(row.HoldingSharesLevel).strip()
            lower = _holding_level_lower_bound(lvl_raw)
            if lower is None:
                continue
            pct_v = float(row.percent)
            if lower >= threshold_shares:
                major_pct += pct_v
            # 10 張以下散戶：級距 1 (1-999)、2 (1,000-5,000)、3 (5,001-10,000) -> lower <= 5001
            if lower <= 5001.0:
                retail_pct += pct_v

        people_total: int | None = None
        if "people" in frame.columns:
            lvl_s = day_rows["HoldingSharesLevel"].astype(str).str.strip().str.lower()
            tot_rows = day_rows.loc[(lvl_s == "17") | lvl_s.str.contains("total|合計", regex=True)]
            if not tot_rows.empty:
                p_vals = pd.to_numeric(tot_rows["people"], errors="coerce").dropna()
                if not p_vals.empty and float(p_vals.iloc[0]) > 0:
                    people_total = int(round(float(p_vals.iloc[0])))
            if people_total is None:
                non_diff = day_rows.loc[~lvl_s.isin(["16"]) & ~lvl_s.str.contains("差異", regex=False)]
                p_sum = float(pd.to_numeric(non_diff["people"], errors="coerce").sum())
                if p_sum > 0:
                    people_total = int(round(p_sum))
        return round(major_pct, 2), round(retail_pct, 2), people_total

    weekly_stats: list[tuple[pd.Timestamp, float, float, int | None]] = []
    for d in dates:
        m_pct, r_pct, ppl = _calc_day_stats(d)
        weekly_stats.append((pd.Timestamp(d), m_pct, r_pct, ppl))

    latest_dt, latest_major, latest_retail, latest_people = weekly_stats[-1]
    base_date = latest_dt.strftime("%Y-%m-%d")

    def _pick_ago(weeks_ago: int) -> tuple[float, float, int | None] | None:
        if len(weekly_stats) <= weeks_ago:
            return None
        _, mp, rp, pp = weekly_stats[-(weeks_ago + 1)]
        return mp, rp, pp

    w1 = _pick_ago(1)
    w4 = _pick_ago(4)
    w8 = _pick_ago(8)
    w12 = _pick_ago(12)

    diff_1w = round(latest_major - w1[0], 2) if w1 else None
    diff_4w = round(latest_major - w4[0], 2) if w4 else None
    diff_8w = round(latest_major - w8[0], 2) if w8 else None
    diff_12w = round(latest_major - w12[0], 2) if w12 else None

    retail_diff_4w = round(latest_retail - w4[1], 2) if w4 else None
    people_diff_4w = (
        int(latest_people - w4[2])
        if (w4 and latest_people is not None and w4[2] is not None)
        else None
    )

    # 計算大戶連續增減週數
    streak_text = ""
    if len(weekly_stats) >= 2:
        last_step = round(weekly_stats[-1][1] - weekly_stats[-2][1], 4)
        if last_step != 0:
            direction = 1 if last_step > 0 else -1
            streak = 1
            for idx in range(len(weekly_stats) - 2, 0, -1):
                step = round(weekly_stats[idx][1] - weekly_stats[idx - 1][1], 4)
                if (direction > 0 and step > 0) or (direction < 0 and step < 0):
                    streak += 1
                else:
                    break
            if streak >= 2:
                streak_text = f"，連 {streak} 週{'增' if direction > 0 else '減'}"

    major_diffs: list[str] = []
    if diff_1w is not None:
        major_diffs.append(f"近1週 {diff_1w:+.1f}%")
    if diff_4w is not None:
        major_diffs.append(f"近4週 {diff_4w:+.1f}%")
    if diff_8w is not None:
        major_diffs.append(f"近8週 {diff_8w:+.1f}%")
    elif diff_12w is not None:
        major_diffs.append(f"近12週 {diff_12w:+.1f}%")
    major_diff_str = f"（{' / '.join(major_diffs)}{streak_text}）" if major_diffs else "（僅有單週快照）"

    retail_part = f"10張以下散戶 {latest_retail:.1f}%"
    if retail_diff_4w is not None:
        retail_part += f"（近4週 {retail_diff_4w:+.1f}%）"

    people_part = ""
    if latest_people is not None:
        people_part = f"｜總股東人數 {latest_people:,} 人"
        if people_diff_4w is not None:
            people_part += f"（近4週 {people_diff_4w:+,} 人）"

    summary = (
        f"基準日 {base_date}：{big_lots}張以上大戶 {latest_major:.1f}%{major_diff_str}"
        f"｜{retail_part}{people_part}"
    )
    return {
        "tdcc_base_date": base_date,
        "major_threshold_lots": big_lots,
        "latest_major_pct": latest_major,
        "diff_1w_pct": diff_1w,
        "diff_4w_pct": diff_4w,
        "diff_8w_pct": diff_8w,
        "latest_retail_pct": latest_retail,
        "retail_diff_4w_pct": retail_diff_4w,
        "latest_total_shareholders": latest_people,
        "people_diff_4w": people_diff_4w,
        "weeks_available": len(weekly_stats),
        "summary": summary,
    }


def build_strategic_tech_and_chip_package(
    stock_id: str,
    stock_name: str,
    prices: pd.DataFrame,
    *,
    daily_chip_df: pd.DataFrame | None = None,
    benchmark_prices: pd.DataFrame | None = None,
    tdcc_holding_df: pd.DataFrame | None = None,
    paid_in_capital_twd: float | None = None,
    forward_eps: float | None = None,
    peer_median_pe: float | None = None,
    annual_cash_dividend: float | None = None,
    bvps: float | None = None,
    selection_mode: str = "trend",
    table_days: int = 20,
) -> dict[str, object]:
    """SASD v6.1：為 AI #3 組裝單一績優股之「20日逐日價量均線指標籌碼合一表」與「三大大量支撐定位器 + 60/120日結構錨點」。"""
    norm = _normalize_ohlcv(prices)
    if norm.empty:
        return {"prompt_block": f"### {stock_id} {stock_name}（無日線資料）"}

    enriched = add_momentum_indicators(norm)
    for period in MOVING_AVERAGE_PERIODS:
        col = f"MA{period}"
        if col not in enriched.columns or enriched[col].isna().all():
            enriched[col] = enriched["close"].rolling(window=period, min_periods=1).mean()
        else:
            enriched[col] = pd.to_numeric(enriched[col], errors="coerce").fillna(
                enriched["close"].rolling(window=period, min_periods=1).mean()
            )
    if "vol_lots" not in enriched.columns:
        vol_s = pd.to_numeric(enriched["volume"], errors="coerce").fillna(0.0)
        is_shares = "Trading_Volume" in prices.columns or ("vol_lots" not in prices.columns and vol_s.max() > 500_000)
        enriched["vol_lots"] = (vol_s / 1000.0).round(0) if is_shares else vol_s.round(0)
    else:
        enriched["vol_lots"] = pd.to_numeric(enriched["vol_lots"], errors="coerce").fillna(0.0).round(0)
    enriched["vol_ma5_lots"] = enriched["vol_lots"].rolling(window=5, min_periods=1).mean().round(0)
    enriched["vol_ma20_lots"] = enriched["vol_lots"].rolling(window=20, min_periods=1).mean().round(0)
    enriched["date_str"] = enriched["date"].dt.strftime("%Y-%m-%d")
    enriched["pct_chg"] = (enriched["close"].pct_change() * 100.0).fillna(0.0).round(2)

    # 合併逐日三大法人與融資明細
    chip_cols = ["foreign_net_lots", "trust_net_lots", "dealer_net_lots", "margin_chg_lots", "margin_balance_lots"]
    if daily_chip_df is not None and not daily_chip_df.empty and "date" in daily_chip_df.columns:
        c_df = daily_chip_df.copy()
        c_df["date_str"] = pd.to_datetime(c_df["date"], errors="coerce").dt.strftime("%Y-%m-%d")
        c_df = c_df.dropna(subset=["date_str"]).drop_duplicates(subset=["date_str"], keep="last")
        keep_c = ["date_str", *[c for c in chip_cols if c in c_df.columns]]
        enriched = pd.merge(enriched, c_df[keep_c], on="date_str", how="left")
    for c in chip_cols:
        if c not in enriched.columns:
            enriched[c] = float("nan")
        enriched[c] = pd.to_numeric(enriched[c], errors="coerce")

    close_t = float(enriched["close"].iloc[-1])
    atr = compute_atr(enriched) or round(close_t * 0.03, 2)
    w60 = enriched.tail(60).copy()
    w120 = enriched.tail(120).copy()

    # 1) 三大大量支撐定位器 (High-Volume Support Locator)
    # 1A. 60日分價量表 (Volume Profile: POC / VAH / VAL + 現價下方最大量支撐區 Lower Support POC #1 & #2)
    poc_60d = compute_volume_poc(w60) or close_t
    w60["typical_price"] = (w60["high"] + w60["low"] + w60["close"]) / 3.0
    total_v60 = float(w60["vol_lots"].sum()) or 1.0
    p_min_60, p_max_60 = float(w60["low"].min()), float(w60["high"].max())
    n_bins = 12
    lower_support_nodes: list[str] = []
    vah_60d, val_60d = round_tw_tick(p_max_60), round_tw_tick(p_min_60)
    if p_max_60 > p_min_60 and len(w60) >= 5:
        bin_edges = [p_min_60 + i * (p_max_60 - p_min_60) / n_bins for i in range(n_bins + 1)]
        bin_vols: list[tuple[float, float, float, float]] = []
        for b_idx in range(n_bins):
            b_lo, b_hi = bin_edges[b_idx], bin_edges[b_idx + 1]
            b_mid = (b_lo + b_hi) / 2.0
            mask = (w60["typical_price"] >= b_lo) & (
                w60["typical_price"] <= b_hi if b_idx == n_bins - 1 else w60["typical_price"] < b_hi
            )
            v_sum = float(w60.loc[mask, "vol_lots"].sum())
            bin_vols.append((b_lo, b_hi, b_mid, v_sum))
        sorted_bins = sorted(bin_vols, key=lambda x: x[3], reverse=True)
        acc_v = 0.0
        va_lows, va_highs = [], []
        for b_lo, b_hi, _b_mid, v_sum in sorted_bins:
            va_lows.append(b_lo)
            va_highs.append(b_hi)
            acc_v += v_sum
            if acc_v >= total_v60 * 0.70:
                break
        if va_lows and va_highs:
            val_60d = round_tw_tick(min(va_lows))
            vah_60d = round_tw_tick(max(va_highs))
        below_bins = [b for b in sorted_bins if b[1] <= close_t and b[3] > 0]
        if not below_bins:
            # 若現價正落於最低分箱內，退而允許區間中點 <= 現價
            below_bins = [b for b in sorted_bins if b[2] <= close_t and b[3] > 0]
        significant_below = [b for b in below_bins if (b[3] / total_v60 * 100.0) >= 5.0]
        if significant_below:
            for rank_i, (b_lo, b_hi, _b_mid, v_sum) in enumerate(significant_below[:2], start=1):
                share_pct = round(v_sum / total_v60 * 100.0, 1)
                lo_t, hi_t = round_tw_tick(b_lo), round_tw_tick(b_hi)
                zone_txt = f"{lo_t:.2f}" if lo_t == hi_t else f"{lo_t:.2f}~{hi_t:.2f}"
                lower_support_nodes.append(
                    f"下檔大量支撐區 #{rank_i}：{zone_txt} 元"
                    f"（累計 {int(v_sum):,} 張，佔60日量 {share_pct}%）"
                )
        elif below_bins:
            b_lo, b_hi, _b_mid, v_sum = below_bins[0]
            share_pct = round(v_sum / total_v60 * 100.0, 1)
            lo_t, hi_t = round_tw_tick(b_lo), round_tw_tick(b_hi)
            zone_txt = f"{lo_t:.2f}" if lo_t == hi_t else f"{lo_t:.2f}~{hi_t:.2f}"
            lower_support_nodes.append(
                f"⚠️ 下檔量能真空／Support POC 空洞（現價下方最大量僅在 {zone_txt} 元，"
                f"累計 {int(v_sum):,} 張、佔60日量 {share_pct}% < 5%，非厚實大量支撐）"
            )
    if not lower_support_nodes:
        lower_support_nodes.append(f"⚠️ 現價處於近60日底部量能空洞區（60日最低 {round_tw_tick(p_min_60):.2f} 元）")

    # 1B. 近60日前3大「爆量紅K／長下影線承接日」依現價與後續收盤是否曾跌破自動分流
    w60_for_bull = w60.reset_index(drop=True)
    bull_mask = (w60_for_bull["vol_lots"] >= w60_for_bull["vol_ma20_lots"] * 1.2) & (
        (w60_for_bull["close"] >= w60_for_bull["open"])
        | (
            (w60_for_bull[["open", "close"]].min(axis=1) - w60_for_bull["low"])
            >= (w60_for_bull["high"] - w60_for_bull["low"]) * 0.38
        )
    )
    bull_bars = w60_for_bull.loc[bull_mask].nlargest(3, "vol_lots")
    if bull_bars.empty:
        bull_bars = w60_for_bull.nlargest(3, "vol_lots")
    key_bullish_bars: list[str] = []
    support_bull_bars: list[str] = []
    broken_bull_bars: list[str] = []
    for b_pos, brow in bull_bars.iterrows():
        f_txt = f"，外資{brow['foreign_net_lots']:+.0f}張" if pd.notna(brow.get("foreign_net_lots")) else ""
        t_txt = f"，投信{brow['trust_net_lots']:+.0f}張" if pd.notna(brow.get("trust_net_lots")) else ""
        b_low = float(brow["low"])
        b_close = float(brow["close"])
        subsequent_bars = w60_for_bull.iloc[int(b_pos) + 1 :]
        ever_closed_below = (
            not subsequent_bars.empty and float(subsequent_bars["close"].min()) < b_low * 0.999
        )
        if b_low <= close_t * 1.005:
            breach_tag = "｜⚠️曾收盤跌破後站回（支撐效力減弱）" if ever_closed_below else ""
            item_txt = (
                f"[{brow['date_str']}] 爆量 {int(brow['vol_lots']):,} 張（20MA量 {int(brow['vol_ma20_lots']):,} 張）"
                f"｜下檔防守低點 {b_low:.2f} 元 ～ 收盤 {b_close:.2f} 元{breach_tag}{t_txt}{f_txt}"
            )
            support_bull_bars.append(item_txt)
        else:
            item_txt = (
                f"[{brow['date_str']}] 爆量 {int(brow['vol_lots']):,} 張（20MA量 {int(brow['vol_ma20_lots']):,} 張）"
                f"｜⚠️已跌破轉上方套牢反壓牆（原低點 {b_low:.2f} 元 ～ 收盤 {b_close:.2f} 元）{t_txt}{f_txt}"
            )
            broken_bull_bars.append(item_txt)
        key_bullish_bars.append(item_txt)

    # 1C. 投信／外資近20日與60日買超加權成本均價 (Institutional VWAP) 與最大買超日
    def _calc_inst_vwap(df_window: pd.DataFrame, col_name: str) -> float | None:
        sub = df_window.dropna(subset=[col_name]).loc[lambda d: d[col_name] > 0]
        if sub.empty:
            return None
        w_sum = float(sub[col_name].sum())
        if w_sum <= 0:
            return None
        typ = (sub["high"] + sub["low"] + sub["close"]) / 3.0
        return round_tw_tick(float((typ * sub[col_name]).sum() / w_sum))

    w20 = enriched.tail(20).copy()
    trust_vwap_20 = _calc_inst_vwap(w20, "trust_net_lots")
    trust_vwap_60 = _calc_inst_vwap(w60, "trust_net_lots")
    foreign_vwap_20 = _calc_inst_vwap(w20, "foreign_net_lots")
    foreign_vwap_60 = _calc_inst_vwap(w60, "foreign_net_lots")

    top_inst_days: list[str] = []
    if w60["trust_net_lots"].notna().any() or w60["foreign_net_lots"].notna().any():
        w60["inst_buy_score"] = w60["trust_net_lots"].fillna(0.0) * 1.5 + w60["foreign_net_lots"].fillna(0.0)
        top_inst = w60.loc[w60["inst_buy_score"] > 0].nlargest(3, "inst_buy_score")
        for _, irow in top_inst.iterrows():
            t_v = 0.0 if pd.isna(irow.get("trust_net_lots")) else float(irow["trust_net_lots"])
            f_v = 0.0 if pd.isna(irow.get("foreign_net_lots")) else float(irow["foreign_net_lots"])
            top_inst_days.append(
                f"[{irow['date_str']}] 當日低~高 {float(irow['low']):.2f}~{float(irow['high']):.2f}（收 {float(irow['close']):.2f}）元"
                f"（投信 {t_v:+.0f} 張 / 外資 {f_v:+.0f} 張）"
            )

    # 1D. v7.0.3 融資結構分段變化（近 5D / 10D / 20D 與 20 日區間水位，破除單看 20 日起訖淨額盲點）
    margin_segment_line = ""
    if "margin_balance_lots" in w20.columns and w20["margin_balance_lots"].notna().any():
        m_bal_s = w20["margin_balance_lots"].dropna()
        m_chg_s = w20["margin_chg_lots"].dropna() if "margin_chg_lots" in w20.columns else pd.Series(dtype=float)
        latest_m_bal = int(round(float(m_bal_s.iloc[-1])))
        min_m_bal = int(round(float(m_bal_s.min())))
        max_m_bal = int(round(float(m_bal_s.max())))
        min_m_date = str(w20.loc[m_bal_s.idxmin(), "date_str"])
        chg_5d = int(round(float(m_chg_s.tail(5).sum()))) if len(m_chg_s) >= 1 else None
        chg_10d = int(round(float(m_chg_s.tail(10).sum()))) if len(m_chg_s) >= 6 else None
        chg_20d = int(round(float(m_chg_s.tail(20).sum()))) if len(m_chg_s) >= 11 else None
        if chg_5d is None and len(m_bal_s) >= 5:
            chg_5d = int(round(float(m_bal_s.iloc[-1] - m_bal_s.iloc[-5])))
        if chg_10d is None and len(m_bal_s) >= 10:
            chg_10d = int(round(float(m_bal_s.iloc[-1] - m_bal_s.iloc[-10])))
        if chg_20d is None and len(m_bal_s) >= 2:
            chg_20d = int(round(float(m_bal_s.iloc[-1] - m_bal_s.iloc[0])))
        seg_parts: list[str] = []
        if chg_5d is not None:
            seg_parts.append(f"近5日 {chg_5d:+d} 張")
        if chg_10d is not None:
            seg_parts.append(f"近10日 {chg_10d:+d} 張")
        if chg_20d is not None:
            seg_parts.append(f"近20日 {chg_20d:+d} 張")
        from_low = latest_m_bal - min_m_bal
        span_m = max(max_m_bal - min_m_bal, 1)
        pos_pct = (latest_m_bal - min_m_bal) / span_m * 100.0
        warn_mid = ""
        if (
            chg_20d is not None
            and chg_20d < 0
            and min_m_bal > 0
            and from_low / max(min_m_bal, 1) >= 0.30
            and pos_pct >= 50.0
        ):
            warn_mid = "（⚠️ 雖近20日淨減，但自區間低點已顯著回升，須防中段急跌散戶接刀浮額）"
        margin_segment_line = (
            f"  4. **融資結構分段變化（破除單看20日起訖盲點）**：最新餘額 {latest_m_bal:,} 張｜"
            + (" / ".join(seg_parts) if seg_parts else "分段資料不足")
            + f"｜20日區間 {min_m_bal:,}({min_m_date})~{max_m_bal:,} 張（距低點 {from_low:+d} 張，處區間 {pos_pct:.0f}% 水位）{warn_mid}"
        )

    # 2) 近60/120日高低點、黃金分割回檔、未回補跳空缺口、均線斜率與未來5日扣抵價、基本面價值鐵底
    h60_idx, l60_idx = w60["high"].idxmax(), w60["low"].idxmin()
    h60_val, h60_date = float(w60.loc[h60_idx, "high"]), str(w60.loc[h60_idx, "date_str"])
    l60_val, l60_date = float(w60.loc[l60_idx, "low"]), str(w60.loc[l60_idx, "date_str"])
    h120_val = float(w120["high"].max())
    l120_val = float(w120["low"].min())
    span_60 = max(h60_val - l60_val, 0.01)
    fib_236 = round_tw_tick(h60_val - 0.236 * span_60)
    fib_382 = round_tw_tick(h60_val - 0.382 * span_60)
    fib_500 = round_tw_tick(h60_val - 0.500 * span_60)
    fib_618 = round_tw_tick(h60_val - 0.618 * span_60)
    fib_786 = round_tw_tick(h60_val - 0.786 * span_60)

    # 未回補跳空缺口 (Unfilled Gaps in 60d)
    unfilled_up_gaps: list[str] = []
    unfilled_down_gaps: list[str] = []
    w60_reset = w60.reset_index(drop=True)
    for idx in range(1, len(w60_reset)):
        prev_hi = float(w60_reset.loc[idx - 1, "high"])
        prev_lo = float(w60_reset.loc[idx - 1, "low"])
        cur_lo = float(w60_reset.loc[idx, "low"])
        cur_hi = float(w60_reset.loc[idx, "high"])
        g_date = str(w60_reset.loc[idx, "date_str"])
        subsequent = w60_reset.iloc[idx + 1 :]
        if cur_lo > prev_hi * 1.003:
            min_after = float(subsequent["low"].min()) if not subsequent.empty else cur_lo
            if min_after > prev_hi:
                unfilled_up_gaps.append(f"[{g_date} 向上突破缺口支撐] {prev_hi:.2f}~{cur_lo:.2f} 元")
        elif cur_hi < prev_lo * 0.997:
            max_after = float(subsequent["high"].max()) if not subsequent.empty else cur_hi
            if max_after < prev_lo:
                unfilled_down_gaps.append(f"[{g_date} 向下跳空缺口反壓] {cur_hi:.2f}~{prev_lo:.2f} 元")

    # 五線均線斜率與未來5日扣抵價
    last_r = enriched.iloc[-1]
    ma_deduction_parts: list[str] = []
    for p in (3, 17, 45, 117, 189):
        ma_v = float(last_r.get(f"MA{p}") or close_t)
        bias_pct = (close_t - ma_v) / ma_v * 100.0 if ma_v > 0 else 0.0
        prev5_idx = max(0, len(enriched) - 6)
        ma_prev5 = float(enriched.iloc[prev5_idx].get(f"MA{p}") or ma_v)
        slope5 = (ma_v - ma_prev5) / ma_prev5 * 100.0 if ma_prev5 > 0 else 0.0
        if p >= 5 and len(enriched) >= p:
            ded_idx = min(len(enriched) - 1, max(0, len(enriched) - p + 4))
            ded_price = float(enriched.iloc[ded_idx]["close"])
            ded_txt = f"/5日後扣抵{ded_price:.2f}"
        else:
            ded_txt = ""
        ma_deduction_parts.append(
            f"MA{p}={ma_v:.2f}(乖離{bias_pct:+.1f}%/5日斜率{slope5:+.1f}%{ded_txt})"
        )

    # 基本面價值鐵底與前瞻 EPS 參考（明數輸出，避免 AI 反推算術誤差）
    val_floors: list[str] = []
    if forward_eps and forward_eps > 0:
        fwd_pe_now = close_t / forward_eps
        val_floors.append(f"以現價計 Forward PE={fwd_pe_now:.1f}x（前瞻EPS口徑；基本面報告的 Trailing PE 為歷史EPS口徑，兩者勿混用）")
        conservative_pe = max(10.0, (peer_median_pe or 16.0) * 0.78)
        pe_floor = round_tw_tick(forward_eps * conservative_pe)
        if peer_median_pe and peer_median_pe > 0:
            fair_pe_val = round_tw_tick(forward_eps * peer_median_pe)
            val_floors.append(
                f"本業前瞻EPS={forward_eps:.2f}元（同業中位{peer_median_pe:.1f}x PE合理價={fair_pe_val:.2f}元／保守底{conservative_pe:.1f}x PE={pe_floor:.2f}元）"
            )
        else:
            val_floors.append(
                f"本業前瞻EPS={forward_eps:.2f}元（保守估值底{conservative_pe:.1f}x PE={pe_floor:.2f}元）"
            )
    elif bvps and bvps > 0:
        pb_now = close_t / bvps
        val_floors.append(
            f"每股淨值(BVPS)={bvps:.2f}元（現價 PB={pb_now:.2f}x｜1.0x PB淨值底={round_tw_tick(bvps):.2f}元／1.3x PB參考={round_tw_tick(bvps * 1.3):.2f}元）"
        )
    if annual_cash_dividend and annual_cash_dividend > 0:
        div_4pct_floor = round_tw_tick(annual_cash_dividend / 0.04)
        val_floors.append(f"4%殖利率保護價={div_4pct_floor:.2f}元")

    # 3) 組裝近 table_days 個交易日「價、量、五線均線、KD/RSI/MACD、外資與投信、融資」合一逐日大表
    w_table = enriched.tail(max(1, int(table_days))).copy()
    table_lines = [
        "| 日期 | 開盤 | 最高 | 最低 | 收盤 | 漲跌% | K棒特徵 | 量(張)/20MA量 | MA3 | MA17 | MA45 | MA117 | MA189 | K9/D9 | RSI14 | MACD柱 | 外資(張) | 投信(張) | 融資增減(餘額) |",
        "|:---|---:|---:|---:|---:|---:|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in w_table.iterrows():
        c_tag = _classify_candle_shadow(
            float(r["open"]),
            float(r["high"]),
            float(r["low"]),
            float(r["close"]),
            pct_chg=float(r["pct_chg"]) if pd.notna(r.get("pct_chg")) else None,
        )
        f_str = f"{r['foreign_net_lots']:+.0f}" if pd.notna(r.get("foreign_net_lots")) else "-"
        t_str = f"{r['trust_net_lots']:+.0f}" if pd.notna(r.get("trust_net_lots")) else "-"
        if pd.notna(r.get("margin_chg_lots")) and pd.notna(r.get("margin_balance_lots")):
            m_str = f"{r['margin_chg_lots']:+.0f}({int(r['margin_balance_lots'])})"
        elif pd.notna(r.get("margin_balance_lots")):
            m_str = f"-({int(r['margin_balance_lots'])})"
        else:
            m_str = "-"
        table_lines.append(
            f"| {r['date_str']} | {float(r['open']):.2f} | {float(r['high']):.2f} | {float(r['low']):.2f} | "
            f"{float(r['close']):.2f} | {float(r['pct_chg']):+.2f}% | {c_tag} | "
            f"{int(r['vol_lots'])}/{int(r['vol_ma20_lots'])} | {float(r['MA3']):.2f} | {float(r['MA17']):.2f} | "
            f"{float(r['MA45']):.2f} | {float(r['MA117']):.2f} | {float(r['MA189']):.2f} | "
            f"{float(r['K9']):.1f}/{float(r['D9']):.1f} | {float(r['RSI14']):.1f} | {float(r['MACD_OSC']):+.2f} | "
            f"{f_str} | {t_str} | {m_str} |"
        )

    # 預設三階回檔錨點供 Python 兜底與 AI #3 參考
    if (selection_mode or "").strip().lower() == "rebound":
        base_setup = compute_rebound_trade_setup(enriched) or {}
        anchor_tiers = base_setup.get("anchor_tiers") or {}
        t1_ref = str(anchor_tiers.get("tier1_aggressive_support") or f"{round_tw_tick(close_t * 0.98):.2f}")
        t2_ref = str(anchor_tiers.get("tier2_steady_washout") or f"{fib_618:.2f}~{fib_500:.2f}")
        t3_ref = str(anchor_tiers.get("tier3_extreme_left_foot") or f"{l60_val:.2f}~{fib_786:.2f}")
        t1_price = float(base_setup.get("tier1_price") or base_setup.get("ideal_buy_zone_high") or round_tw_tick(close_t * 0.98))
        t2_price = float(base_setup.get("tier2_price") or round_tw_tick(max(fib_618, fib_500)))
        t3_price = float(base_setup.get("tier3_price") or round_tw_tick(max(l60_val, fib_786)))
        chase_lim = float(base_setup.get("chase_limit_price") or round_tw_tick(close_t))
        hard_sl = float(base_setup.get("hard_stop_loss") or round_tw_tick(l60_val * 0.98))
        tp1_def = float(base_setup.get("tp1_price") or round_tw_tick(float(last_r["MA17"])))
    else:
        ma17_v = float(last_r["MA17"])
        ma45_v = float(last_r["MA45"])
        ma117_v = float(last_r["MA117"])
        ma189_v = float(last_r.get("MA189") or ma117_v)
        is_broken_below_ma = (close_t < ma17_v) or (close_t < ma45_v)

        def _fmt_zone(a: float, b: float) -> str:
            lo_v, hi_v = min(a, b), max(a, b)
            return f"{lo_v:.2f}" if abs(hi_v - lo_v) < 1e-6 else f"{lo_v:.2f}~{hi_v:.2f}"

        if is_broken_below_ma:
            # 破線防禦模式：現價已跌破 17MA 或 45MA，嚴禁將上方均線當支撐，改依現價下方結構階梯承接
            t1_high = round_tw_tick(close_t * 0.99)
            t1_low = round_tw_tick(min(t1_high, close_t - 0.5 * atr))
            t2_high = round_tw_tick(min(t1_low * 0.99, close_t - 1.0 * atr))
            lower_ma_anchor = max(v for v in (ma117_v, ma189_v, l60_val) if v < t2_high) if any(
                v < t2_high for v in (ma117_v, ma189_v, l60_val)
            ) else round_tw_tick(t2_high - 0.5 * atr)
            t2_low = round_tw_tick(min(t2_high, max(lower_ma_anchor, close_t - 1.5 * atr)))
            t3_high = round_tw_tick(min(t2_low * 0.99, close_t - 1.8 * atr))
            t3_low = round_tw_tick(min(t3_high, max(l60_val * 0.98, close_t - 2.3 * atr)))
            t1_ref = f"{_fmt_zone(t1_low, t1_high)}（⚠️破線防禦：現價下方止穩試單區，上方17MA/45MA已轉反壓）"
            t2_ref = f"{_fmt_zone(t2_low, t2_high)}（下檔大量支撐/MA117核心承接區）"
            t3_ref = f"{_fmt_zone(t3_low, t3_high)}（左側極限黃金坑/MA189與前低防守區）"
            t1_price = max(t1_low, t1_high)
            t2_price = max(t2_low, t2_high)
            t3_price = max(t3_low, t3_high)
            chase_lim = round_tw_tick(close_t)
            hard_sl = round_tw_tick(min(min(t3_low, t3_high) * 0.97, ma189_v * 0.97, l60_val * 0.97))
            tp1_def = round_tw_tick(max(ma17_v, ma45_v, close_t + 1.5 * atr))
        else:
            # 正常多頭排列模式：強制嚴格遞減 t3 < t2 < t1 <= close_t
            t1_high = round_tw_tick(min(close_t * 0.995, max(ma17_v, close_t - 0.3 * atr)))
            t1_low = round_tw_tick(min(t1_high, max(ma17_v, min(fib_236, close_t * 0.985))))
            t2_high = round_tw_tick(min(t1_low * 0.995, max(ma17_v, fib_382) if max(ma17_v, fib_382) < t1_low else t1_low * 0.98))
            t2_low = round_tw_tick(min(t2_high, min(ma17_v, fib_382) if min(ma17_v, fib_382) <= t2_high else t2_high * 0.98))
            t3_high = round_tw_tick(min(t2_low * 0.995, max(ma45_v, fib_500) if max(ma45_v, fib_500) < t2_low else t2_low * 0.98))
            t3_low = round_tw_tick(min(t3_high, min(ma45_v, fib_618) if min(ma45_v, fib_618) <= t3_high else t3_high * 0.98))
            t1_ref = f"{_fmt_zone(t1_low, t1_high)}（回測MA3~MA17/0.236回檔量縮區）"
            t2_ref = f"{_fmt_zone(t2_low, t2_high)}（回測17MA與0.382黃金分割核心支撐區）"
            t3_ref = f"{_fmt_zone(t3_low, t3_high)}（大盤急殺回測45MA季線/0.618黃金坑防守區）"
            t1_price = max(t1_low, t1_high)
            t2_price = max(t2_low, t2_high)
            t3_price = max(t3_low, t3_high)
            chase_lim = round_tw_tick(min(close_t, ma17_v * 1.06))
            hard_sl = round_tw_tick(min(min(t3_low, t3_high) * 0.97, ma45_v * 0.97, ma117_v, close_t - 2.2 * atr))
            tp1_def = round_tw_tick(max(h60_val, close_t + 2.5 * atr))

    # 最終單調性護欄：確保 t3_price < t2_price < t1_price <= close_t 且 hard_sl < t3_price
    if t1_price > close_t:
        t1_price = round_tw_tick(close_t * 0.995)
        t1_ref = f"{t1_price:.2f}（已校正至現價下方止穩區）"
    if t2_price >= t1_price:
        t2_price = round_tw_tick(t1_price * 0.98)
    if t3_price >= t2_price:
        t3_price = round_tw_tick(t2_price * 0.98)
    if hard_sl >= t3_price:
        hard_sl = round_tw_tick(t3_price * 0.97)

    rs_beta_info = compute_relative_strength_and_beta(prices, benchmark_prices)
    tdcc_summary_info = summarize_tdcc_multiweek_trend(
        tdcc_holding_df,
        paid_in_capital_twd=paid_in_capital_twd,
        close_price=close_t,
    )

    # v7.0.3：黃金分割依高低點時序判斷波段方向（高點在前低點在後 = 下跌後反彈波，不得稱「回檔」）
    if h60_date and l60_date and str(h60_date) < str(l60_date):
        rebound_pct = (close_t - l60_val) / span_60 * 100.0
        rb = {r: round_tw_tick(l60_val + r * span_60) for r in (0.236, 0.382, 0.5, 0.618, 0.786)}
        fib_line_text = (
            f"- **📐 波段高低點與黃金分割（下跌後反彈波）**：近60日高點 {h60_val:.2f}({h60_date}) 先、低點 {l60_val:.2f}({l60_date}) 後"
            f"（120日高低：{h120_val:.2f}~{l120_val:.2f}）｜現價自低點僅反彈 {rebound_pct:.1f}% ｜"
            f"上方反彈壓力位 0.236={rb[0.236]:.2f} / 0.382={rb[0.382]:.2f} / 0.500={rb[0.5]:.2f} / 0.618={rb[0.618]:.2f} / 0.786={rb[0.786]:.2f}（非回檔支撐）"
        )
    else:
        fib_line_text = (
            f"- **📐 波段高低點與黃金分割回檔位（上漲波）**：近60日高點 {h60_val:.2f}({h60_date}) ～ 低點 {l60_val:.2f}({l60_date})"
            f"（120日高低：{h120_val:.2f}~{l120_val:.2f}）｜回檔 0.236={fib_236:.2f} / 0.382={fib_382:.2f} / 0.500={fib_500:.2f} / 0.618={fib_618:.2f} / 0.786={fib_786:.2f}"
        )

    prompt_lines = [
        f"#### 📌 【{stock_id} {stock_name} — 技術、籌碼與大量支撐定位全覽】",
        f"- **最新收盤**：{close_t:.2f} 元｜ATR(14)：{atr:.2f} 元｜布林通道(20,2)：上軌 {float(last_r['BB_UPPER']):.2f} / 中軌 {float(last_r['BB_MID']):.2f} / 下軌 {float(last_r['BB_LOWER']):.2f}",
        f"- **五線均線位階、斜率與未來5日扣抵價**：{' ｜ '.join(ma_deduction_parts)}",
        f"- **動能指標現況**：K9={float(last_r['K9']):.2f}, D9={float(last_r['D9']):.2f}｜RSI(14)={float(last_r['RSI14']):.2f}｜MACD_DIF={float(last_r['MACD_DIF']):+.3f}, DEA={float(last_r['MACD_DEA']):+.3f}, OSC柱={float(last_r['MACD_OSC']):+.3f}",
        *(
            [f"- **⚖️ 相對大盤強弱度 (RS / 60日Beta)**：{rs_beta_info['summary']}"]
            if rs_beta_info
            else []
        ),
        *(
            [f"- **📦 集保大戶籌碼**：{tdcc_summary_info['summary']}"]
            if tdcc_summary_info
            else []
        ),
        "- **🎯 【系統量化量價結構定位器（自動區分下檔支撐 vs 上方套牢反壓）】**：",
        f"  1. **60日分價量密集區 (Volume Profile)**：全區最大量 POC={round_tw_tick(poc_60d):.2f} 元｜70%籌碼密集區 VAL={val_60d:.2f} ~ VAH={vah_60d:.2f} 元｜" + "；".join(lower_support_nodes),
        (
            "  2. **近60日關鍵爆量紅K／長下影線位階（依現價分流）**："
            + (
                " ｜ ".join(
                    part
                    for part in (
                        ("【下檔支撐】" + "；".join(support_bull_bars)) if support_bull_bars else "",
                        ("【上方已跌破套牢反壓牆】" + "；".join(broken_bull_bars)) if broken_bull_bars else "",
                    )
                    if part
                )
                if (support_bull_bars or broken_bull_bars)
                else "無明顯爆量紅K"
            )
        ),
        (
            f"  3. **法人買超持倉成本錨點 (VWAP)**：投信 20日成本={f'{trust_vwap_20:.2f}元' if trust_vwap_20 else '無買超'} / 60日成本={f'{trust_vwap_60:.2f}元' if trust_vwap_60 else '無買超'}"
            f"｜外資 20日成本={f'{foreign_vwap_20:.2f}元' if foreign_vwap_20 else '無買超'} / 60日成本={f'{foreign_vwap_60:.2f}元' if foreign_vwap_60 else '無買超'}"
            + (f"｜法人大買日區間：{'；'.join(top_inst_days)}" if top_inst_days else "")
        ),
        *([margin_segment_line] if margin_segment_line else []),
        fib_line_text,
        (
            "- **🕳️ 近60日未回補跳空缺口**："
            + ("；".join(unfilled_up_gaps[-2:] + unfilled_down_gaps[-2:]) if (unfilled_up_gaps or unfilled_down_gaps) else "無未回補缺口")
        ),
        "- **🛡️ 基本面價值鐵底參考**：" + (" ｜ ".join(val_floors) if val_floors else "依長均線與前波低點防守"),
        f"- **🧭 系統量化支撐錨點參考（現價 {close_t:.2f}；供 CIO 依盤勢自主擇優劇本，非強制三階）**：支撐#1 {t1_ref}｜支撐#2 {t2_ref}｜支撐#3 {t3_ref}｜結構硬停損參考 {hard_sl:.2f}｜TP1參考 {tp1_def:.2f}",
        f"- **📊 近 {len(w_table)} 個交易日「價、量、五線歷史均線、KD/RSI/MACD、外資與投信、融資」逐日對齊明細表**：",
        "",
        *table_lines,
    ]

    return {
        "stock_id": stock_id,
        "close_t": round(close_t, 2),
        "atr_14": round(atr, 2),
        "rsi_14": round(float(last_r["RSI14"]), 1),
        "poc_60d": round_tw_tick(poc_60d),
        "val_60d": val_60d,
        "vah_60d": vah_60d,
        "lower_support_nodes": lower_support_nodes,
        "key_bullish_bars": key_bullish_bars,
        "trust_vwap_20d": trust_vwap_20,
        "trust_vwap_60d": trust_vwap_60,
        "foreign_vwap_20d": foreign_vwap_20,
        "foreign_vwap_60d": foreign_vwap_60,
        "top_inst_days": top_inst_days,
        "ma_deduction_line": " ｜ ".join(ma_deduction_parts),
        "tier1_default": t1_ref,
        "tier2_default": t2_ref,
        "tier3_default": t3_ref,
        "tier1_price": t1_price,
        "tier2_price": t2_price,
        "tier3_price": t3_price,
        "chase_limit_price": chase_lim,
        "hard_stop_loss": hard_sl,
        "tp1_price": tp1_def,
        "val_floors_line": " ｜ ".join(val_floors),
        "rs_beta": rs_beta_info,
        "tdcc_summary": tdcc_summary_info,
        "daily_table_markdown": "\n".join(table_lines),
        "prompt_block": "\n".join(prompt_lines),
    }


def _format_twd_turnover(money_twd: float | None) -> str:
    """將成交金額（元）格式化為精簡台股單位（兆 / 億），無效或不足 1 億回傳空字串。"""
    val = _parse_optional_float(money_twd)
    if val is None or val <= 0:
        return ""
    if val >= 1e12:
        return f"{val / 1e12:.2f}兆"
    if val >= 1e8:
        return f"{val / 1e8:,.0f}億"
    return ""


def _fmt_zigzag_price(price: float) -> str:
    """大盤點位 (>= 1000) 取整數千分位；低價基準如 0050 (< 1000) 保留兩位小數。"""
    return f"{price:,.0f}" if abs(price) >= 1000.0 else f"{price:,.2f}"


def compute_market_zigzag_structure(
    norm: pd.DataFrame | None,
    *,
    window: int = 120,
    min_threshold: float = 0.04,
    max_threshold: float = 0.12,
    atr_mult: float = 2.5,
) -> dict[str, Any] | None:
    """以確定性雙狀態機計算近 window 日大盤 ZigZag 波段轉折、道氏結構、頸線與量價／RSI 背離。"""
    if norm is None or norm.empty:
        return None

    frame = norm.copy()
    rename: dict[str, str] = {}
    if "high" not in frame.columns and "max" in frame.columns:
        rename["max"] = "high"
    if "low" not in frame.columns and "min" in frame.columns:
        rename["min"] = "low"
    if rename:
        frame = frame.rename(columns=rename)

    if not {"date", "high", "low", "close"}.issubset(frame.columns):
        return None

    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    for col in ("high", "low", "close"):
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    frame = (
        frame.dropna(subset=["date", "high", "low", "close"])
        .sort_values("date")
        .drop_duplicates(subset=["date"], keep="last")
        .reset_index(drop=True)
    )
    if len(frame) < 5:
        return None

    if "RSI14" not in frame.columns or pd.to_numeric(frame["RSI14"], errors="coerce").isna().all():
        delta = frame["close"].diff()
        gain = delta.clip(lower=0.0)
        loss = (-delta).clip(lower=0.0)
        avg_gain = gain.ewm(alpha=1.0 / 14.0, min_periods=1, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1.0 / 14.0, min_periods=1, adjust=False).mean()
        rs = avg_gain / avg_loss.replace(0.0, float("nan"))
        frame["RSI14"] = (100.0 - (100.0 / (1.0 + rs))).fillna(50.0).clip(0.0, 100.0).round(2)

    atr14 = compute_atr(frame, 14)
    latest_close = float(frame.iloc[-1]["close"])
    if atr14 is not None and atr14 > 0 and latest_close > 0:
        raw_th = atr_mult * (atr14 / latest_close)
        threshold = min(max_threshold, max(min_threshold, raw_th))
    else:
        threshold = 0.05

    w = frame.tail(window).reset_index(drop=True)
    range_high = float(w["high"].max())
    range_low = float(w["low"].min())

    has_money = "Trading_money" in w.columns
    has_rsi = "RSI14" in w.columns

    def _make_pt(kind: str, idx: int) -> dict[str, Any]:
        row = w.iloc[idx]
        price = float(row["high"] if kind == "H" else row["low"])
        money_val = _parse_optional_float(row["Trading_money"]) if has_money else None
        rsi_val = _parse_optional_float(row["RSI14"]) if has_rsi else None
        return {
            "type": kind,
            "idx": int(idx),
            "date": row["date"].strftime("%m/%d"),
            "price": price,
            "money": money_val,
            "rsi": rsi_val,
        }

    pivots: list[dict[str, Any]] = []
    hi_idx = 0
    lo_idx = 0
    hi_val = float(w.iloc[0]["high"])
    lo_val = float(w.iloc[0]["low"])
    mode: str | None = None
    start_i = 1

    # 初始化階段：以既有波段高低點為基準，偵測首段達門檻之反轉並確立狀態機方向（避免單日寬幅 K 棒自我觸發）
    for i in range(1, len(w)):
        h = float(w.iloc[i]["high"])
        l = float(w.iloc[i]["low"])
        drop_from_hi = (hi_val - l) / hi_val if hi_val > 0 else 0.0
        rise_from_lo = (h - lo_val) / lo_val if lo_val > 0 else 0.0
        if drop_from_hi >= threshold and rise_from_lo >= threshold:
            if hi_idx <= lo_idx:
                pivots.append(_make_pt("H", hi_idx))
                mode = "find_L"
                lo_idx, lo_val = i, l
            else:
                pivots.append(_make_pt("L", lo_idx))
                mode = "find_H"
                hi_idx, hi_val = i, h
            start_i = i + 1
            break
        if drop_from_hi >= threshold:
            pivots.append(_make_pt("H", hi_idx))
            mode = "find_L"
            lo_idx, lo_val = i, l
            start_i = i + 1
            break
        if rise_from_lo >= threshold:
            pivots.append(_make_pt("L", lo_idx))
            mode = "find_H"
            hi_idx, hi_val = i, h
            start_i = i + 1
            break
        if h > hi_val:
            hi_val, hi_idx = h, i
        if l < lo_val:
            lo_val, lo_idx = l, i

    pending: dict[str, Any] | None = None
    if mode is not None:
        # 主迴圈採 if/elif，確保單日寬幅反轉棒 (Outside Bar) 僅更新極值並延至次日確認轉折
        for i in range(start_i, len(w)):
            h = float(w.iloc[i]["high"])
            l = float(w.iloc[i]["low"])
            if mode == "find_L":
                if l < lo_val:
                    lo_val, lo_idx = l, i
                elif lo_val > 0 and (h - lo_val) / lo_val >= threshold:
                    pivots.append(_make_pt("L", lo_idx))
                    mode = "find_H"
                    hi_idx, hi_val = i, h
            else:
                if h > hi_val:
                    hi_val, hi_idx = h, i
                elif hi_val > 0 and (hi_val - l) / hi_val >= threshold:
                    pivots.append(_make_pt("H", hi_idx))
                    mode = "find_L"
                    lo_idx, lo_val = i, l
        pending = _make_pt("L", lo_idx) if mode == "find_L" else _make_pt("H", hi_idx)

    confirmed_highs = [p for p in pivots if p["type"] == "H"]
    confirmed_lows = [p for p in pivots if p["type"] == "L"]
    last_h = confirmed_highs[-1] if confirmed_highs else None
    last_l = confirmed_lows[-1] if confirmed_lows else None

    if len(confirmed_highs) >= 2 and len(confirmed_lows) >= 2:
        hh = confirmed_highs[-1]["price"] > confirmed_highs[-2]["price"]
        hl = confirmed_lows[-1]["price"] > confirmed_lows[-2]["price"]
        if hh and hl:
            dow_label = "多頭上升結構 (HH + HL)"
            trend_bias = "BULL"
        elif (not hh) and (not hl):
            dow_label = "空頭下降結構 (LH + LL)"
            trend_bias = "BEAR"
        elif (not hh) and hl:
            dow_label = "收斂整理結構 (LH + HL)"
            trend_bias = "CONSOLIDATE"
        else:
            dow_label = "擴張震盪結構 (HH + LL)"
            trend_bias = "BROADEN"
    else:
        trend_bias = "INSUFFICIENT"
        if not pivots:
            dow_label = "低波動區間盤整（波幅未達轉折門檻）"
        elif len(pivots) == 1:
            dow_label = (
                "單邊上升波段（尚無雙頭雙腳）"
                if pivots[0]["type"] == "L"
                else "單邊下跌波段（尚無雙頭雙腳）"
            )
        else:
            dow_label = "區間過渡波段（尚無雙頭雙腳）"

    key_levels: list[str] = []
    if pending is not None and pending["type"] == "H" and last_h is not None and trend_bias != "BULL":
        if latest_close > last_h["price"]:
            key_levels.append(f"已站上翻多頸線 {_fmt_zigzag_price(last_h['price'])}（多頭翻轉中）")
            if last_l is not None:
                key_levels.append(f"破底警戒線：{_fmt_zigzag_price(last_l['price'])}")
        elif pending["price"] > last_h["price"]:
            key_levels.append(f"翻多頸線：{_fmt_zigzag_price(last_h['price'])}（盤中曾突破）")
            if last_l is not None:
                key_levels.append(f"破底警戒線：{_fmt_zigzag_price(last_l['price'])}")
    elif pending is not None and pending["type"] == "L" and last_l is not None and (
        latest_close < last_l["price"] or pending["price"] < last_l["price"]
    ):
        if last_h is not None:
            h_lbl = "前高壓力" if trend_bias == "BULL" else "結構翻多頸線"
            key_levels.append(f"{h_lbl}：{_fmt_zigzag_price(last_h['price'])}")
        if latest_close < last_l["price"]:
            if trend_bias == "BULL":
                key_levels.append(f"⚠️ 已跌破結構轉空頸線 {_fmt_zigzag_price(last_l['price'])}（多頭結構遭破壞）")
            else:
                key_levels.append(f"⚠️ 已跌破前低警戒線 {_fmt_zigzag_price(last_l['price'])}（展開新跌段）")
        else:
            l_lbl = "結構轉空頸線" if trend_bias == "BULL" else "破底警戒線"
            key_levels.append(f"{l_lbl}：{_fmt_zigzag_price(last_l['price'])}（盤中曾刺破，收盤站回）")

    if not key_levels:
        if trend_bias == "BULL" and last_h is not None and last_l is not None:
            key_levels.append(f"前高壓力：{_fmt_zigzag_price(last_h['price'])}")
            key_levels.append(f"結構轉空頸線：{_fmt_zigzag_price(last_l['price'])}")
        elif trend_bias in ("BEAR", "CONSOLIDATE", "BROADEN") and last_h is not None and last_l is not None:
            key_levels.append(f"結構翻多頸線：{_fmt_zigzag_price(last_h['price'])}")
            key_levels.append(f"破底警戒線：{_fmt_zigzag_price(last_l['price'])}")
        else:
            if last_h is not None:
                key_levels.append(f"波段高點壓力：{_fmt_zigzag_price(last_h['price'])}")
            if last_l is not None:
                key_levels.append(f"波段起漲支撐：{_fmt_zigzag_price(last_l['price'])}")
            if not key_levels:
                key_levels.append(f"區間高點：{_fmt_zigzag_price(range_high)}")
                key_levels.append(f"區間低點：{_fmt_zigzag_price(range_low)}")

    divergence_note = ""
    if len(confirmed_lows) >= 2:
        l1, l2 = confirmed_lows[-2], confirmed_lows[-1]
        if l2["price"] < l1["price"]:
            vol_shrink = (
                l1["money"] is not None
                and l2["money"] is not None
                and l1["money"] > 0
                and l2["money"] > 0
                and l2["money"] <= l1["money"] * 0.95
            )
            rsi_bull_div = (
                l1["rsi"] is not None
                and l2["rsi"] is not None
                and l2["rsi"] >= l1["rsi"] + 2.0
            )
            if vol_shrink and rsi_bull_div:
                divergence_note = "兩腳呈現殺盤量縮＋RSI 底背離"
            elif rsi_bull_div:
                divergence_note = "兩腳呈現 RSI 底背離"
            elif vol_shrink:
                divergence_note = "兩腳呈現殺盤量縮"

    if (
        not divergence_note
        and len(confirmed_highs) >= 2
        and (trend_bias == "BULL" or (pending is not None and pending["type"] == "H"))
    ):
        h1, h2 = confirmed_highs[-2], confirmed_highs[-1]
        if h2["price"] > h1["price"]:
            top_vol_shrink = (
                h1["money"] is not None
                and h2["money"] is not None
                and h1["money"] > 0
                and h2["money"] > 0
                and h2["money"] <= h1["money"] * 0.95
            )
            rsi_bear_div = (
                h1["rsi"] is not None
                and h2["rsi"] is not None
                and h2["rsi"] <= h1["rsi"] - 2.0
            )
            if top_vol_shrink and rsi_bear_div:
                divergence_note = "兩頭呈現漲勢量縮＋RSI 頂背離"
            elif rsi_bear_div:
                divergence_note = "兩頭呈現 RSI 頂背離"
            elif top_vol_shrink:
                divergence_note = "兩頭呈現漲勢量縮"

    return {
        "window": int(window),
        "actual_bars": len(w),
        "threshold": float(threshold),
        "atr14": float(atr14) if atr14 is not None else None,
        "latest_close": latest_close,
        "range_high": range_high,
        "range_low": range_low,
        "pivots": pivots,
        "pending": pending,
        "confirmed_highs": confirmed_highs,
        "confirmed_lows": confirmed_lows,
        "dow_label": dow_label,
        "trend_bias": trend_bias,
        "key_levels": key_levels,
        "divergence_note": divergence_note,
    }


def format_market_zigzag_lines(
    norm: pd.DataFrame | None,
    *,
    window: int = 120,
    min_threshold: float = 0.04,
    max_threshold: float = 0.12,
    atr_mult: float = 2.5,
    max_display_pivots: int = 5,
) -> list[str]:
    """將大盤近 window 日（預設 120 日計算、輸出截斷最近 5 個已確認轉折＋進行中末段）ZigZag 與道氏結構濃縮為 2 行。"""
    struct = compute_market_zigzag_structure(
        norm,
        window=window,
        min_threshold=min_threshold,
        max_threshold=max_threshold,
        atr_mult=atr_mult,
    )
    if not struct:
        return []

    pivots: list[dict[str, Any]] = struct["pivots"]
    pending: dict[str, Any] | None = struct["pending"]
    divergence_note: str = struct["divergence_note"]
    last_h = struct["confirmed_highs"][-1] if struct["confirmed_highs"] else None
    last_l = struct["confirmed_lows"][-1] if struct["confirmed_lows"] else None

    truncated = len(pivots) > max_display_pivots
    shown = pivots[-max_display_pivots:] if truncated else pivots

    shown_highs = [p for p in shown if p["type"] == "H"]
    use_peak_top = (
        bool(shown)
        and shown[0]["type"] == "H"
        and len(shown_highs) >= 2
        and shown[0]["price"] == max(p["price"] for p in shown_highs)
    )
    include_peak_meta = "頂背離" in divergence_note or "漲勢量縮" in divergence_note

    def _fmt_meta(pt: Mapping[str, Any], include_vol_rsi: bool) -> str:
        meta = [str(pt["date"])]
        if include_vol_rsi:
            m_str = _format_twd_turnover(pt.get("money"))
            if m_str:
                meta.append(m_str)
            if pt.get("rsi") is not None:
                meta.append(f"RSI {float(pt['rsi']):.1f}")
        return ", ".join(meta)

    chain_parts: list[str] = []
    h_num = 0
    l_num = 0
    for idx, pt in enumerate(shown):
        if pt["type"] == "H":
            if idx == 0 and use_peak_top:
                lbl = "頂"
            else:
                h_num += 1
                lbl = f"頭{h_num}"
            meta_txt = _fmt_meta(pt, include_vol_rsi=include_peak_meta)
        else:
            l_num += 1
            lbl = f"腳{l_num}"
            meta_txt = _fmt_meta(pt, include_vol_rsi=True)
        chain_parts.append(f"{lbl} {_fmt_zigzag_price(pt['price'])} ({meta_txt})")

    if pending is not None:
        if pending["type"] == "L":
            pend_action = (
                "破底下探中，暫定低點"
                if (last_l is not None and pending["price"] < last_l["price"])
                else "下行尋底中，暫定低點"
            )
        else:
            pend_action = (
                "創高推進中，暫定高點"
                if (last_h is not None and pending["price"] > last_h["price"])
                else "反彈上行中，暫定高點"
            )
        pend_meta = _fmt_meta(pending, include_vol_rsi=True)
        chain_parts.append(f"{pend_action} {_fmt_zigzag_price(pending['price'])} ({pend_meta}，未確認)")
    else:
        chain_parts.append(
            f"區間窄幅震盪 {_fmt_zigzag_price(struct['range_low'])}~{_fmt_zigzag_price(struct['range_high'])}（未達轉折門檻）"
        )

    chain_str = ("… ➔ " if truncated else "") + " ➔ ".join(chain_parts)
    line_zigzag = f"- **📈 近 {struct['window']} 日波段轉折結構 (ZigZag {struct['threshold'] * 100:.1f}%)**：{chain_str}"

    div_suffix = f"（{divergence_note}）" if divergence_note else ""
    line_dow = f"- **🧭 道氏結構判定**：{struct['dow_label']}｜{'｜'.join(struct['key_levels'])}{div_suffix}"
    return [line_zigzag, line_dow]


def build_market_structure_summary_lines(
    norm: pd.DataFrame,
    *,
    margin_map: Mapping[str, Mapping[str, Any]] | None = None,
    breadth_snapshot: Mapping[str, Any] | None = None,
    futures_info: Mapping[str, Any] | None = None,
) -> list[str]:
    """組裝『大盤中長期結構卡』（60/120 日波段座標、均線破線天數與量能比、上市櫃融資／外資期貨、全市場寬度及近 120 日計算／近 5 轉折截斷 ZigZag 與道氏結構）。"""
    if norm is None or norm.empty:
        return []
    latest = norm.iloc[-1]
    latest_close = float(latest["close"])
    latest_date = str(latest.get("date_str") or "")[:10]

    # 1) 60/120 日波段結構座標
    w120 = norm.tail(120)
    w60 = norm.tail(60)
    high_120 = float(w120["high"].max()) if "high" in w120.columns else float(w120["close"].max())
    high_60 = float(w60["high"].max()) if "high" in w60.columns else float(w60["close"].max())
    peak_val = max(high_120, high_60)
    peak_lbl = "120日" if high_120 > high_60 else "60日"
    dd_pct = ((latest_close - peak_val) / peak_val * 100.0) if peak_val > 0 else 0.0

    low_60 = float(w60["low"].min()) if "low" in w60.columns else float(w60["close"].min())
    buf_pct = ((latest_close - low_60) / low_60 * 100.0) if low_60 > 0 else 0.0
    line1 = (
        f"- **📐 波段結構座標**：近{peak_lbl}高點 {peak_val:,.2f}（累計回檔 {dd_pct:+.2f}%）"
        f"｜近60日左腳低點 {low_60:,.2f}（距破底緩衝 {buf_pct:+.2f}%）"
    )

    # 2) 均線多空延續天數與量能比
    def _streak_below_or_above(col: str) -> str:
        if col not in norm.columns:
            return "資料不足"
        s_close = pd.to_numeric(norm["close"], errors="coerce")
        s_ma = pd.to_numeric(norm[col], errors="coerce")
        valid = norm.loc[s_close.notna() & s_ma.notna()]
        if valid.empty:
            return "資料不足"
        is_below = bool(float(valid.iloc[-1]["close"]) < float(valid.iloc[-1][col]))
        cnt = 0
        for idx_i in range(len(valid) - 1, -1, -1):
            c_v = float(valid.iloc[idx_i]["close"])
            m_v = float(valid.iloc[idx_i][col])
            if (c_v < m_v) == is_below:
                cnt += 1
            else:
                break
        return f"連{'破' if is_below else '站上'} {cnt} 日"

    streak_45 = _streak_below_or_above("MA45")
    streak_189 = _streak_below_or_above("MA189")
    vol_ratio_str = "無量能資料"
    if "vol_lots" in norm.columns:
        v_s = pd.to_numeric(norm["vol_lots"], errors="coerce").dropna()
        if len(v_s) >= 20 and float(v_s.tail(20).mean()) > 0:
            v_cur = float(v_s.iloc[-1])
            v_ma20 = float(v_s.tail(20).mean())
            vol_ratio_str = f"成交量/20日均量 {v_cur / v_ma20:.2f}x"
            if "Trading_money" in norm.columns:
                m_s = pd.to_numeric(norm["Trading_money"], errors="coerce").dropna()
                if len(m_s) >= 20 and float(m_s.tail(20).mean()) > 0:
                    m_cur = float(m_s.iloc[-1]) / 1e8
                    m_ma20 = float(m_s.tail(20).mean()) / 1e8
                    vol_ratio_str += f"（金額 {m_cur:,.0f}億 / 20日均 {m_ma20:,.0f}億 = {m_cur / m_ma20:.2f}x）"
    line2 = f"- **📊 均線天數與量能比**：45MA {streak_45}｜189MA {streak_189}｜{vol_ratio_str}"

    # 3) 純上市／上櫃融資與外資台指期水位
    m_map = margin_map or {}
    sorted_m_dates = sorted(m_map.keys())
    m_latest = m_map.get(latest_date) or (m_map.get(sorted_m_dates[-1]) if sorted_m_dates else None)
    m_parts: list[str] = []
    if isinstance(m_latest, Mapping):
        twse_v = _parse_optional_float(m_latest.get("twse_margin_yi"))
        tpex_v = _parse_optional_float(m_latest.get("tpex_margin_yi"))
        twse_1d = _parse_optional_float(m_latest.get("twse_chg_1d_yi"))
        tpex_1d = _parse_optional_float(m_latest.get("tpex_chg_1d_yi"))
        if twse_v is not None and twse_v > 0:
            twse_vals = [
                float(m_map[d]["twse_margin_yi"])
                for d in sorted_m_dates[-60:]
                if _parse_optional_float((m_map.get(d) or {}).get("twse_margin_yi"))
            ]
            dd_str = ""
            if len(twse_vals) >= 10 and max(twse_vals) > 0:
                hi_twse = max(twse_vals)
                dd_twse = (twse_v - hi_twse) / hi_twse * 100.0
                dd_str = f"／距{len(twse_vals)}日高 {dd_twse:+.2f}%"
            t1_str = f"單日 {twse_1d:+.1f}億" if twse_1d is not None else ""
            m_parts.append(f"純上市融資 {twse_v:,.1f} 億（{t1_str}{dd_str}）".replace("（）", ""))
        if tpex_v is not None and tpex_v > 0:
            p1_str = f"（單日 {tpex_1d:+.1f}億）" if tpex_1d is not None else ""
            m_parts.append(f"上櫃融資 {tpex_v:,.1f} 億{p1_str}")
        if not m_parts and _parse_optional_float(m_latest.get("total_margin_yi")) is not None:
            tot_v = float(m_latest["total_margin_yi"])
            tot_1d = _parse_optional_float(m_latest.get("margin_chg_1d_yi"))
            m_parts.append(f"上市櫃總融資 {tot_v:,.1f} 億" + (f"（單日 {tot_1d:+.1f}億）" if tot_1d is not None else ""))

    if isinstance(futures_info, Mapping) and futures_info.get("signed_net_oi") is not None:
        s_oi = float(futures_info["signed_net_oi"])
        c_oi = float(futures_info.get("net_oi_chg_1d") or 0.0)
        if s_oi < 0:
            short_chg = -c_oi
            if short_chg > 0:
                chg_str = f"單日空單 +{short_chg:,.0f} 口／加空"
            elif short_chg < 0:
                chg_str = f"單日空單 {short_chg:,.0f} 口／回補"
            else:
                chg_str = "單日持平"
            m_parts.append(f"外資台指期淨空單 {abs(s_oi):,.0f} 口（{chg_str}）")
        else:
            if c_oi > 0:
                chg_str = f"單日多單 +{c_oi:,.0f} 口／加多"
            elif c_oi < 0:
                chg_str = f"單日多單 {c_oi:,.0f} 口／減多"
            else:
                chg_str = "單日持平"
            m_parts.append(f"外資台指期淨多單 {abs(s_oi):,.0f} 口（{chg_str}）")
    line3 = "- **💳 純上市／上櫃融資與期貨**：" + ("｜".join(m_parts) if m_parts else "尚無融資／期貨歷史紀錄")

    # 4) 全市場寬度
    line4 = ""
    if isinstance(breadth_snapshot, Mapping) and isinstance(breadth_snapshot.get("markets"), Mapping):
        mkts = breadth_snapshot["markets"]
        b_parts: list[str] = []
        for m_name in ("上市", "上櫃"):
            info = mkts.get(m_name)
            if isinstance(info, Mapping) and int(info.get("total") or 0) > 0:
                b_parts.append(
                    f"{m_name} {int(info.get('advancers', 0))}漲/{int(info.get('decliners', 0))}跌"
                    f"（漲停 {int(info.get('limit_up', 0))} / 跌停 {int(info.get('limit_down', 0))}）"
                )
        if b_parts:
            b_dt = str(breadth_snapshot.get("date") or latest_date)
            line4 = f"- **🌊 全市場寬度 ({b_dt})**：" + "｜".join(b_parts)

    out = [line1, line2, line3]
    if line4:
        out.append(line4)
    out.extend(format_market_zigzag_lines(norm))
    return out


def _parse_positive_margin(value: Any) -> float | None:
    """僅接受大於 0 的合法融資餘額（億元），0 或負值視為資料缺漏。"""
    v = _parse_optional_float(value)
    return v if (v is not None and v > 0.0) else None


def _sanitize_margin_record(rec: Mapping[str, Any] | None) -> dict[str, Any]:
    """清理單筆融資歷史紀錄：將 <= 0 缺值正規化為 None，並阻擋單市數值偽裝為兩市合計。"""
    if not isinstance(rec, Mapping):
        return {}
    out: dict[str, Any] = dict(rec)
    has_split_keys = ("twse_margin_yi" in rec) or ("tpex_margin_yi" in rec)
    twse = _parse_positive_margin(rec.get("twse_margin_yi"))
    tpex = _parse_positive_margin(rec.get("tpex_margin_yi"))
    tot = _parse_positive_margin(rec.get("total_margin_yi"))

    if has_split_keys:
        out["twse_margin_yi"] = round(twse, 2) if twse is not None else None
        out["tpex_margin_yi"] = round(tpex, 2) if tpex is not None else None
        if twse is not None and tpex is not None:
            if tot is not None and abs(tot - (twse + tpex)) <= 0.15:
                out["total_margin_yi"] = round(tot, 2)
            else:
                out["total_margin_yi"] = round(twse + tpex, 2)
        else:
            out["total_margin_yi"] = None
            out.pop("margin_chg_1d_yi", None)
    else:
        out["total_margin_yi"] = round(tot, 2) if tot is not None else None

    if out.get("twse_margin_yi") is None:
        out.pop("twse_chg_1d_yi", None)
    if out.get("tpex_margin_yi") is None:
        out.pop("tpex_chg_1d_yi", None)
    if out.get("total_margin_yi") is None:
        out.pop("margin_chg_1d_yi", None)
    return out


def _resolve_margin_window_base(
    sorted_dates: Sequence[str],
    history: Mapping[str, Mapping[str, Any]],
    cur_idx: int,
    field: str,
    *,
    lookback: int = 5,
) -> float | None:
    """取得距 cur_idx 往前 lookback 交易日之有效融資基準；若邊界日缺值則跳過缺值日取最近有效日。"""
    if cur_idx <= 0:
        return None
    target_idx = max(0, cur_idx - lookback)
    for j in range(target_idx, -1, -1):
        val = _parse_positive_margin((history.get(sorted_dates[j]) or {}).get(field))
        if val is not None:
            return val
    for j in range(target_idx + 1, cur_idx):
        val = _parse_positive_margin((history.get(sorted_dates[j]) or {}).get(field))
        if val is not None:
            return val
    return None


def build_market_daily_trend_block(
    prices: pd.DataFrame | None,
    *,
    benchmark_id: str = "0050",
    margin_history_path: Path = Path("finmind_reports/.state/market_margin_history.json"),
    days: int = 10,
    breadth_snapshot: Mapping[str, Any] | None = None,
    futures_info: Mapping[str, Any] | None = None,
) -> str:
    """SASD v6.1：組裝台股大盤基準近 10 日「中長期結構卡（含近 120 日計算／近 5 轉折截斷 ZigZag 與道氏結構 2 行）＋ 收盤/均線/KD/RSI/MACD/上市櫃拆分融資」逐日趨勢表。"""
    margin_map: dict[str, dict[str, object]] = {}
    if margin_history_path.is_file():
        try:
            raw_m = json.loads(margin_history_path.read_text(encoding="utf-8"))
            if isinstance(raw_m, dict):
                margin_map = {
                    str(k): _sanitize_margin_record(v)
                    for k, v in raw_m.items()
                    if isinstance(v, Mapping)
                }
        except Exception:  # noqa: BLE001
            margin_map = {}

    sorted_m_dates = sorted(margin_map.keys())
    margin_chg_by_date: dict[str, float] = {}
    twse_chg_by_date: dict[str, float] = {}
    tpex_chg_by_date: dict[str, float] = {}
    for idx, d_key in enumerate(sorted_m_dates):
        rec = margin_map.get(d_key) or {}
        cur_tot = _parse_positive_margin(rec.get("total_margin_yi"))
        explicit_chg = _parse_optional_float(rec.get("margin_chg_1d_yi")) if cur_tot is not None else None
        if explicit_chg is not None:
            margin_chg_by_date[d_key] = round(explicit_chg, 2)
        elif idx > 0 and cur_tot is not None:
            prev_tot = _parse_positive_margin((margin_map.get(sorted_m_dates[idx - 1]) or {}).get("total_margin_yi"))
            if prev_tot is not None:
                margin_chg_by_date[d_key] = round(cur_tot - prev_tot, 2)

        c_tw = _parse_positive_margin(rec.get("twse_margin_yi"))
        exp_twse = _parse_optional_float(rec.get("twse_chg_1d_yi")) if c_tw is not None else None
        if exp_twse is not None:
            twse_chg_by_date[d_key] = round(exp_twse, 2)
        elif idx > 0 and c_tw is not None:
            p_tw = _parse_positive_margin((margin_map.get(sorted_m_dates[idx - 1]) or {}).get("twse_margin_yi"))
            if p_tw is not None:
                twse_chg_by_date[d_key] = round(c_tw - p_tw, 2)

        c_tp = _parse_positive_margin(rec.get("tpex_margin_yi"))
        exp_tpex = _parse_optional_float(rec.get("tpex_chg_1d_yi")) if c_tp is not None else None
        if exp_tpex is not None:
            tpex_chg_by_date[d_key] = round(exp_tpex, 2)
        elif idx > 0 and c_tp is not None:
            p_tp = _parse_positive_margin((margin_map.get(sorted_m_dates[idx - 1]) or {}).get("tpex_margin_yi"))
            if p_tp is not None:
                tpex_chg_by_date[d_key] = round(c_tp - p_tp, 2)

    if prices is None or prices.empty:
        return "（無本地大盤逐日歷史日線）"

    sub = prices.loc[prices["stock_id"].astype(str) == str(benchmark_id)].copy()
    if sub.empty:
        sub = prices.loc[prices["stock_id"].astype(str).isin(["TAIEX", "0050"])].copy()
    if sub.empty:
        return "（prices.csv 未包含大盤基準日線）"

    norm = add_momentum_indicators(_normalize_ohlcv(sub))
    for p in MOVING_AVERAGE_PERIODS:
        c = f"MA{p}"
        if c not in norm.columns or norm[c].isna().all():
            norm[c] = norm["close"].rolling(window=p, min_periods=1).mean()
    norm["date_str"] = norm["date"].dt.strftime("%Y-%m-%d")
    norm["pct_chg"] = (norm["close"].pct_change() * 100.0).fillna(0.0).round(2)
    recent = norm.tail(days)

    resolved_breadth = breadth_snapshot
    if resolved_breadth is None and not recent.empty:
        try:
            from market_lake import get_market_breadth_snapshot

            latest_dt = str(recent.iloc[-1]["date_str"])
            resolved_breadth = get_market_breadth_snapshot(trade_date=latest_dt)
        except Exception:  # noqa: BLE001
            resolved_breadth = None

    has_split_margin = any(
        _parse_optional_float((margin_map.get(str(r["date_str"])) or {}).get("twse_margin_yi")) is not None
        for _, r in recent.iterrows()
    )

    structure_lines = build_market_structure_summary_lines(
        norm,
        margin_map=margin_map,
        breadth_snapshot=resolved_breadth,
        futures_info=futures_info,
    )

    lines: list[str] = []
    if structure_lines:
        lines.append("【台股大盤中長期結構卡】")
        lines.extend(structure_lines)
        lines.append("")

    if has_split_margin:
        lines.extend([
            f"【台股大盤基準 ({benchmark_id}) 近 {len(recent)} 交易日價量、五線均線、KD/RSI/MACD 與上市／上櫃融資趨勢】",
            "",
            "| 日期 | 收盤 | 漲跌% | MA3 | MA17 | MA45 | MA117 | MA189 | K9/D9 | RSI14 | MACD柱 | 上市融資(億) | 上市單日(億) | 上櫃融資(億) | 上櫃單日(億) |",
            "|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])
        for _, r in recent.iterrows():
            ds = str(r["date_str"])
            has_rec = ds in margin_map
            missing_tok = "N/A" if has_rec else "-"
            m_rec = margin_map.get(ds) or {}
            m_twse = _parse_positive_margin(m_rec.get("twse_margin_yi"))
            m_twse_chg = twse_chg_by_date.get(ds) if m_twse is not None else None
            m_tpex = _parse_positive_margin(m_rec.get("tpex_margin_yi"))
            m_tpex_chg = tpex_chg_by_date.get(ds) if m_tpex is not None else None
            lines.append(
                f"| {ds} | {float(r['close']):.2f} | {float(r['pct_chg']):+.2f}% | "
                f"{float(r['MA3']):.2f} | {float(r['MA17']):.2f} | {float(r['MA45']):.2f} | "
                f"{float(r['MA117']):.2f} | {float(r['MA189']):.2f} | "
                f"{float(r['K9']):.1f}/{float(r['D9']):.1f} | {float(r['RSI14']):.1f} | {float(r['MACD_OSC']):+.2f} | "
                f"{f'{m_twse:.1f}' if m_twse is not None else missing_tok} | "
                f"{f'{m_twse_chg:+.1f}' if m_twse_chg is not None else missing_tok} | "
                f"{f'{m_tpex:.1f}' if m_tpex is not None else missing_tok} | "
                f"{f'{m_tpex_chg:+.1f}' if m_tpex_chg is not None else missing_tok} |"
            )
    else:
        lines.extend([
            f"【台股大盤基準 ({benchmark_id}) 近 {len(recent)} 交易日價量、五線均線、KD/RSI/MACD 與大盤整體融資趨勢】",
            "",
            "| 日期 | 收盤 | 漲跌% | MA3 | MA17 | MA45 | MA117 | MA189 | K9/D9 | RSI14 | MACD柱 | 大盤總融資(億) | 融資單日增減(億) |",
            "|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])
        for _, r in recent.iterrows():
            ds = str(r["date_str"])
            has_rec = ds in margin_map
            missing_tok = "N/A" if has_rec else "-"
            m_rec = margin_map.get(ds) or {}
            m_tot = _parse_positive_margin(m_rec.get("total_margin_yi"))
            m_chg = margin_chg_by_date.get(ds) if m_tot is not None else None
            lines.append(
                f"| {ds} | {float(r['close']):.2f} | {float(r['pct_chg']):+.2f}% | "
                f"{float(r['MA3']):.2f} | {float(r['MA17']):.2f} | {float(r['MA45']):.2f} | "
                f"{float(r['MA117']):.2f} | {float(r['MA189']):.2f} | "
                f"{float(r['K9']):.1f}/{float(r['D9']):.1f} | {float(r['RSI14']):.1f} | {float(r['MACD_OSC']):+.2f} | "
                f"{f'{m_tot:.1f}' if m_tot is not None else missing_tok} | {f'{m_chg:+.1f}' if m_chg is not None else missing_tok} |"
            )

    # 補充 OTC 櫃買指數近 5 日摘要（若有本地日線則提供，若無則明確聲明以避免 AI 腦補）
    otc_sub = prices.loc[prices["stock_id"].astype(str).isin(["TPEx", "OTC"])].copy()
    if not otc_sub.empty and str(benchmark_id) not in ("TPEx", "OTC"):
        otc_norm = add_momentum_indicators(_normalize_ohlcv(otc_sub))
        for p in MOVING_AVERAGE_PERIODS:
            c = f"MA{p}"
            if c not in otc_norm.columns or otc_norm[c].isna().all():
                otc_norm[c] = otc_norm["close"].rolling(window=p, min_periods=1).mean()
        otc_norm["date_str"] = otc_norm["date"].dt.strftime("%Y-%m-%d")
        otc_norm["pct_chg"] = (otc_norm["close"].pct_change() * 100.0).fillna(0.0).round(2)
        otc_recent = otc_norm.tail(min(5, days))
        lines.extend([
            "",
            f"【櫃買指數 (OTC) 近 {len(otc_recent)} 交易日價量與五線均線摘要】",
            "| 日期 | OTC收盤 | 漲跌% | MA3 | MA17 | MA45 | MA117 | MA189 |",
            "|:---|---:|---:|---:|---:|---:|---:|---:|",
        ])
        for _, orow in otc_recent.iterrows():
            lines.append(
                f"| {orow['date_str']} | {float(orow['close']):.2f} | {float(orow['pct_chg']):+.2f}% | "
                f"{float(orow['MA3']):.2f} | {float(orow['MA17']):.2f} | {float(orow['MA45']):.2f} | "
                f"{float(orow['MA117']):.2f} | {float(orow['MA189']):.2f} |"
            )
    elif str(benchmark_id) not in ("TPEx", "OTC"):
        lines.append("")
        lines.append("（註：本次本地日線僅提供主基準指數，無 OTC 櫃買指數日線數據，請勿自行編造 OTC 點位。）")

    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# SASD v5.4.0 Phase 3：台股微結構過濾（流動性中位數、處置風險、除權息補償、籌碼效率）
# --------------------------------------------------------------------------- #
MIN_MEDIAN_TURNOVER_20D_TWD = 50_000_000  # 近 20 日成交金額中位數硬門檻（5,000 萬）
DISPOSITION_RISK_TAG = (
    "【🚨 處置股過熱預警：短線急漲或高週轉，隨時面臨證交所注意/分盤處置導致流動性驟降，嚴禁右側追高】"
)
MARGIN_CALENDAR_NOTE = (
    "【ℹ️ 制度性停資券窗口：近期資券減少受股東會/除權息強制回補影響，降低籌碼沉澱加分權重】"
)


def passes_liquidity_median_guard(
    df_kline: pd.DataFrame,
    min_median_turnover: float = MIN_MEDIAN_TURNOVER_20D_TWD,
    *,
    min_price: float | None = None,
    liquidity_tiers: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...] | None = None,
    allow_volume_contraction: bool = False,
) -> bool:
    """近 20 日流動性「中位數」硬護欄（嚴禁使用平均數，防單日爆量誘多與盤中零股滑價）。

    - 未傳 ``liquidity_tiers`` 時維持舊版金額中位數檢核（向下相容）。
    - 傳入 ``liquidity_tiers`` 時啟用 SASD v6.5.0 分級 AND 護欄：同時檢核最低股價、
      20 日張數中位數、20 日成交金額中位數、當日張數（回檔模式可放寬至 0.7x）與 20 日成交筆數中位數。
    """
    if df_kline is None or df_kline.empty:
        return True

    latest_close: float | None = None
    if "close" in df_kline.columns:
        c_ser = pd.to_numeric(df_kline["close"], errors="coerce").dropna()
        if not c_ser.empty:
            latest_close = float(c_ser.iloc[-1])

    if min_price is not None and latest_close is not None and latest_close < float(min_price):
        return False

    if liquidity_tiers:
        from taxonomy_service import DEFAULT_MIN_STOCK_PRICE_TWD, resolve_liquidity_tier

        price_floor = DEFAULT_MIN_STOCK_PRICE_TWD if min_price is None else float(min_price)
        if latest_close is not None and latest_close < price_floor:
            return False
        tier = resolve_liquidity_tier(latest_close if latest_close is not None else 100.0, liquidity_tiers)

        if "Trading_money" in df_kline.columns:
            money = pd.to_numeric(df_kline["Trading_money"], errors="coerce").dropna().tail(20)
            if len(money) >= 20 and float(money.median()) < tier["min_med_turnover_20d_twd"]:
                return False

        vol_lots_ser: pd.Series | None = None
        if "vol_lots" in df_kline.columns:
            vol_lots_ser = pd.to_numeric(df_kline["vol_lots"], errors="coerce").dropna()
        elif "Trading_Volume" in df_kline.columns:
            vol_lots_ser = (pd.to_numeric(df_kline["Trading_Volume"], errors="coerce").dropna()) / 1000.0
        if vol_lots_ser is not None and not vol_lots_ser.empty:
            today_mult = 0.7 if allow_volume_contraction else 1.0
            if float(vol_lots_ser.iloc[-1]) < tier["min_today_vol_lots"] * today_mult:
                return False
            if len(vol_lots_ser) >= 20 and float(vol_lots_ser.tail(20).median()) < tier["min_med_vol_20d_lots"]:
                return False

        tx_col = (
            "Trading_turnover"
            if "Trading_turnover" in df_kline.columns
            else ("transactions" if "transactions" in df_kline.columns else None)
        )
        if tx_col is not None:
            tx_ser = pd.to_numeric(df_kline[tx_col], errors="coerce").dropna().tail(20)
            if len(tx_ser) >= 20 and float(tx_ser.max()) > 0 and float(tx_ser.median()) < tier["min_med_tx_20d"]:
                return False
        return True

    if "Trading_money" not in df_kline.columns:
        return True
    money = pd.to_numeric(df_kline["Trading_money"], errors="coerce").dropna().tail(20)
    if len(money) < 20:
        return True
    return float(money.median()) >= float(min_median_turnover)


def apply_corporate_actions(
    df_kline: pd.DataFrame,
    actions_df: pd.DataFrame | None,
) -> pd.DataFrame:
    """套用一般公司行動（除權息、減資、分割）前複權回溯補償（以最新交易日為 1.0）。

    ``actions_df`` 支援欄位：``ex_date`` 與 (``ratio``) 或 (``prev_close``, ``ref_price``)。
    """
    if df_kline is None or df_kline.empty or actions_df is None or actions_df.empty:
        return df_kline
    df = df_kline.sort_values("date").copy().reset_index(drop=True)
    if "adj_factor" not in df.columns or df["adj_factor"].isna().all():
        df["adj_factor"] = 1.0
    else:
        df["adj_factor"] = pd.to_numeric(df["adj_factor"], errors="coerce").fillna(1.0)

    ratio_map: dict[str, float] = {}
    for rec in actions_df.to_dict("records"):
        ex_raw = rec.get("ex_date")
        if not ex_raw:
            continue
        ts = pd.to_datetime(ex_raw, errors="coerce")
        if pd.isna(ts):
            continue
        key = ts.strftime("%Y-%m-%d")
        ratio_v = _parse_optional_float(rec.get("ratio"))
        if ratio_v is None or ratio_v <= 0:
            pc = _parse_optional_float(rec.get("prev_close"))
            rp = _parse_optional_float(rec.get("ref_price"))
            if pc and rp and pc > 0 and rp > 0:
                ratio_v = rp / pc
        if ratio_v is not None and ratio_v > 0 and abs(ratio_v - 1.0) > 1e-6:
            ratio_map[key] = ratio_map.get(key, 1.0) * float(ratio_v)

    if not ratio_map:
        return df

    date_keys = pd.to_datetime(df["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    applied = False
    for idx in range(1, len(df)):
        ratio_v = ratio_map.get(date_keys.iloc[idx])
        if ratio_v is None:
            continue
        df.loc[: idx - 1, "adj_factor"] *= ratio_v
        applied = True

    if not applied:
        return df
    for col in ("open", "high", "low", "close", "max", "min"):
        if col in df.columns:
            raw_col = f"raw_{col}"
            base = (
                pd.to_numeric(df[raw_col], errors="coerce")
                if raw_col in df.columns and df[raw_col].notna().any()
                else pd.to_numeric(df[col], errors="coerce")
            )
            if raw_col not in df.columns:
                df[raw_col] = df[col]
            df[col] = (base * df["adj_factor"]).round(2)
    return df


def detect_uncompensated_corporate_action_gap(
    df_kline: pd.DataFrame,
    *,
    lookback: int = 60,
    max_gap_pct: float = CORPORATE_ACTION_GAP_GUARD_PCT,
) -> tuple[bool, float]:
    """偵測近 ``lookback`` 日是否殘留未前複權之異常跳空（如減資換股、股票分割）。

    台股一般單日漲跌幅上限 10%，若已補償後之 ``|open_t / close_{t-1} - 1| > max_gap_pct``
    （預設 11%），且該日未發生 ``adj_factor`` 調整，即判定為失真均線。
    回傳 ``(has_anomaly, max_abs_gap_pct)``。
    """
    if df_kline is None or len(df_kline) < 2 or max_gap_pct <= 0:
        return False, 0.0
    tail = df_kline.sort_values("date").tail(lookback).reset_index(drop=True)
    close_s = pd.to_numeric(tail["close"], errors="coerce")
    prev_c = close_s.shift(1)
    adj_s = (
        pd.to_numeric(tail["adj_factor"], errors="coerce")
        if "adj_factor" in tail.columns
        else pd.Series([float("nan")] * len(tail))
    )
    prev_adj = adj_s.shift(1)
    already_adjusted = (
        adj_s.notna() & prev_adj.notna() & ((adj_s - prev_adj).abs() > 1e-4)
    )

    has_open = "open" in tail.columns and pd.to_numeric(tail["open"], errors="coerce").notna().any()
    if has_open:
        open_s = pd.to_numeric(tail["open"], errors="coerce")
        valid = prev_c.notna() & (prev_c > 0) & open_s.notna() & (open_s > 0) & (~already_adjusted)
        if not valid.any():
            return False, 0.0
        gaps = ((open_s[valid] / prev_c[valid] - 1.0).abs() * 100.0)
        max_gap = float(gaps.max())
        return max_gap > float(max_gap_pct), round(max_gap, 2)

    # 若資料表無 open 欄位（如簡易合成序列），僅攔截極端分割／減資等級跳空 (> 30%)
    valid_c = prev_c.notna() & (prev_c > 0) & close_s.notna() & (close_s > 0) & (~already_adjusted)
    if not valid_c.any():
        return False, 0.0
    extreme_threshold = max(30.0, float(max_gap_pct) * 2.5)
    c_gaps = ((close_s[valid_c] / prev_c[valid_c] - 1.0).abs() * 100.0)
    max_c_gap = float(c_gaps.max())
    return max_c_gap > extreme_threshold, round(max_c_gap, 2)


def evaluate_disposition_risk(
    df_kline: pd.DataFrame,
    shares_outstanding: float | None = None,
) -> str:
    """注意／處置股（分盤交易）過熱預警；觸發回傳 `DISPOSITION_RISK_TAG`，否則空字串。

    - 短線急漲：近 5 日累積漲幅 >= 25% 或近 10 日 >= 40%。
    - 高週轉：近 3 日平均週轉率 >= 15% 且當日振幅 >= 8%（需提供 ``shares_outstanding``）。
    """
    if df_kline is None or df_kline.empty or "close" not in df_kline.columns:
        return ""
    frame = _normalize_ohlcv(df_kline)
    if len(frame) < 6:
        fallback = df_kline.copy()
        fallback["date"] = pd.to_datetime(fallback.get("date"), errors="coerce")
        fallback["close"] = pd.to_numeric(fallback["close"], errors="coerce")
        fallback = fallback.dropna(subset=["close"]).sort_values("date").reset_index(drop=True)
        if len(fallback) < 6:
            return ""
        c_ser = fallback["close"]
        c_t = float(c_ser.iloc[-1])
        r5 = (c_t / float(c_ser.iloc[-6]) - 1.0) * 100.0
        r10 = (c_t / float(c_ser.iloc[-11]) - 1.0) * 100.0 if len(c_ser) >= 11 else 0.0
        return DISPOSITION_RISK_TAG if (r5 >= 25.0 or r10 >= 40.0) else ""
    close = frame["close"]
    close_t = float(close.iloc[-1])
    ret5 = (close_t / float(close.iloc[-6]) - 1.0) * 100.0
    ret10 = (
        (close_t / float(close.iloc[-11]) - 1.0) * 100.0 if len(frame) >= 11 else 0.0
    )
    if ret5 >= 25.0 or ret10 >= 40.0:
        return DISPOSITION_RISK_TAG

    if shares_outstanding and shares_outstanding > 0 and "volume" in frame.columns:
        vol_shares = frame["volume"].tail(3)
        # _normalize_ohlcv 的 volume 可能是股數（Trading_Volume）或張數（vol_lots）
        if "Trading_Volume" not in df_kline.columns and "vol_lots" in df_kline.columns:
            vol_shares = vol_shares * 1000.0
        turnover = float((vol_shares / float(shares_outstanding)).mean()) * 100.0
        prev_close = float(close.iloc[-2])
        amplitude = (
            (float(frame["high"].iloc[-1]) - float(frame["low"].iloc[-1])) / prev_close * 100.0
            if prev_close > 0 else 0.0
        )
        if turnover >= 15.0 and amplitude >= 8.0:
            return DISPOSITION_RISK_TAG
    return ""


def _build_dividend_event_map(df_dividend: pd.DataFrame | None) -> dict[str, dict[str, float]]:
    """相容標準化 `(ex_date/ex_dividend_date, cash_dividend, stock_dividend)` 與 FinMind 原始 `TaiwanStockDividend`。"""
    if df_dividend is None or not isinstance(df_dividend, pd.DataFrame) or df_dividend.empty:
        return {}
    div_map: dict[str, dict[str, float]] = {}

    def _add(dt_val: object, cash: float, stock: float) -> None:
        if dt_val is None or str(dt_val).strip() in ("", "None", "nan", "NaT"):
            return
        ts = pd.to_datetime(dt_val, errors="coerce")
        if pd.isna(ts):
            return
        key = ts.strftime("%Y-%m-%d")
        bucket = div_map.setdefault(key, {"cash_dividend": 0.0, "stock_dividend": 0.0})
        bucket["cash_dividend"] += max(0.0, cash)
        bucket["stock_dividend"] += max(0.0, stock)

    for record in df_dividend.to_dict("records"):
        ex_dt = record.get("ex_date") or record.get("ex_dividend_date")
        if ex_dt is not None and str(ex_dt).strip() not in ("", "None", "nan"):
            c_val = float(record.get("cash_dividend", 0.0) or 0.0)
            s_val = float(record.get("stock_dividend", 0.0) or 0.0)
            _add(ex_dt, c_val, s_val)
            continue
        # Raw FinMind TaiwanStockDividend columns
        c_earn = float(record.get("CashEarningsDistribution", 0.0) or 0.0)
        c_surp = float(record.get("CashStatutorySurplus", 0.0) or 0.0)
        s_earn = float(record.get("StockEarningsDistribution", 0.0) or 0.0)
        s_surp = float(record.get("StockStatutorySurplus", 0.0) or 0.0)
        if c_earn + c_surp > 0:
            _add(record.get("CashExDividendTradingDate"), c_earn + c_surp, 0.0)
        if s_earn + s_surp > 0:
            _add(record.get("StockExDividendTradingDate"), 0.0, s_earn + s_surp)
    return div_map


def extract_ex_dividend_dates(df_dividend: pd.DataFrame | None) -> list[date]:
    """從股利表擷取所有有效除權息日期，供強制回補日曆窗口檢核使用。"""
    div_map = _build_dividend_event_map(df_dividend)
    out: list[date] = []
    for k in sorted(div_map.keys()):
        try:
            out.append(date.fromisoformat(k))
        except ValueError:
            continue
    return out


def compensate_ex_dividend_gaps(
    df_kline: pd.DataFrame,
    df_dividend: pd.DataFrame | None,
) -> pd.DataFrame:
    """對 K 線做除權息「前複權回溯補償」（以最新交易日 T 為 1.0 基準）。

    ``df_dividend`` 支援 ``(ex_date/ex_dividend_date, cash_dividend, stock_dividend)`` 或 FinMind
    ``TaiwanStockDividend`` 原始欄位。除權息日之前的 OHLC（含 FinMind ``max`` / ``min``）乘上
    ``(前收 - 現金股利) / (1 + 股票股利/10) / 前收``；原價保留於 ``raw_*``。
    """
    df = df_kline.sort_values("date").copy().reset_index(drop=True)
    div_map = _build_dividend_event_map(df_dividend)
    if not div_map:
        return df

    df["adj_factor"] = 1.0
    date_keys = pd.to_datetime(df["date"], errors="coerce").dt.strftime("%Y-%m-%d")

    for idx in range(1, len(df)):
        record = div_map.get(date_keys.iloc[idx])
        if record is None:
            continue
        prev_close = float(df.loc[idx - 1, "close"])
        cash_div = float(record.get("cash_dividend", 0.0) or 0.0)
        stock_div_per_share = float(record.get("stock_dividend", 0.0) or 0.0) / 10.0
        if prev_close > cash_div and (1.0 + stock_div_per_share) > 0:
            ex_ref_price = (prev_close - cash_div) / (1.0 + stock_div_per_share)
            df.loc[: idx - 1, "adj_factor"] *= ex_ref_price / prev_close

    for col in ("open", "high", "low", "close", "max", "min"):
        if col in df.columns:
            df[f"raw_{col}"] = df[col]
            df[col] = (pd.to_numeric(df[col], errors="coerce") * df["adj_factor"]).round(2)
    return df


def is_mandatory_margin_covering_window(
    as_of: date,
    ex_dividend_dates: list[date] | None = None,
    *,
    trading_days_before_ex: int = 7,
) -> bool:
    """3/15~4/25 股東會停資券期，或除權息日前 7 個交易日（以工作日近似）內為 True。"""
    if date(as_of.year, 3, 15) <= as_of <= date(as_of.year, 4, 25):
        return True
    for ex_date in ex_dividend_dates or []:
        if ex_date < as_of:
            continue
        if len(pd.bdate_range(as_of, ex_date)) - 1 <= trading_days_before_ex:
            return True
    return False


TDCC_OPENDATA_CSV_URL = "https://opendata.tdcc.com.tw/getOD.ashx?id=1-5"

# TDCC 集保官方持股分級代碼 (1~15) 對應持股下限（股）
TDCC_LEVEL_LOWER_BOUNDS: dict[str, float] = {
    "1": 1.0,
    "2": 1000.0,
    "3": 5001.0,
    "4": 10001.0,
    "5": 15001.0,
    "6": 20001.0,
    "7": 30001.0,
    "8": 40001.0,
    "9": 50001.0,
    "10": 100001.0,
    "11": 200001.0,
    "12": 400001.0,
    "13": 600001.0,
    "14": 800001.0,
    "15": 1000001.0,
}

_TDCC_OPENDATA_MEM_CACHE: dict[str, dict[str, dict[str, Any]]] = {}


def _holding_level_lower_bound(level: object) -> float | None:
    """解析 FinMind 或 TDCC 官方股權分散級距的持股下限（股）。"""
    raw = str(level).strip()
    if raw in TDCC_LEVEL_LOWER_BOUNDS:
        return TDCC_LEVEL_LOWER_BOUNDS[raw]
    if raw in ("16", "17"):
        return None
    text = raw.lower().replace(",", "")
    if "total" in text or "差異" in text or "合計" in text:
        return None
    numbers = re.findall(r"\d+", text)
    if not numbers:
        return None
    return float(numbers[0])


def fetch_tdcc_opendata_map(
    *,
    as_of: date | None = None,
    cache_dir: Path = Path("finmind_reports/.state"),
    timeout: int = 60,
) -> dict[str, dict[str, Any]]:
    """抓取台灣集保結算所（TDCC）官方免費 Open Data 全市場股權分散表（週五更新）。

    每日最多下載一次並快取於記憶體與 ``tdcc_opendata_latest.json``，回傳
    ``{stock_id: {"tdcc_date": "YYYY-MM-DD", "pct_400_lots": float,
    "pct_1000_lots": float, "total_shareholders": int, "rows": list[dict]}}``。
    """
    today = as_of or _today_in_taipei()
    today_str = today.isoformat()
    if today_str in _TDCC_OPENDATA_MEM_CACHE:
        return _TDCC_OPENDATA_MEM_CACHE[today_str]

    snapshot_path = cache_dir / "tdcc_opendata_latest.json"
    if snapshot_path.is_file():
        try:
            saved = json.loads(snapshot_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict) and saved.get("fetched_at") == today_str and isinstance(saved.get("stocks"), dict):
                _TDCC_OPENDATA_MEM_CACHE[today_str] = saved["stocks"]
                return saved["stocks"]
        except Exception:  # noqa: BLE001
            pass

    import csv
    import http.client
    import io
    import socket
    import ssl
    import urllib.request

    class _IPv4HTTPSConnection(http.client.HTTPSConnection):
        def connect(self) -> None:
            infos = socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_STREAM)
            last_err: OSError | None = None
            for family, socktype, proto, _, sockaddr in infos:
                sock = None
                try:
                    sock = socket.socket(family, socktype, proto)
                    sock.settimeout(self.timeout)
                    sock.connect(sockaddr)
                    self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                    return
                except OSError as exc:
                    last_err = exc
                    if sock is not None:
                        sock.close()
            if last_err is not None:
                raise last_err

    class _IPv4HTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request):  # type: ignore[override]
            return self.do_open(_IPv4HTTPSConnection, req, context=self._context)

    req = Request(
        TDCC_OPENDATA_CSV_URL,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/130.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        },
    )
    opener = urllib.request.build_opener(_IPv4HTTPSHandler(context=ssl.create_default_context()))
    with opener.open(req, timeout=timeout) as resp:
        csv_text = resp.read().decode("utf-8-sig", errors="replace")

    stocks: dict[str, dict[str, Any]] = {}
    reader = csv.DictReader(io.StringIO(csv_text))
    for r in reader:
        sid = str(r.get("證券代號") or "").strip()
        if not sid:
            continue
        raw_dt = str(r.get("資料日期") or "").strip()
        fmt_dt = f"{raw_dt[:4]}-{raw_dt[4:6]}-{raw_dt[6:8]}" if len(raw_dt) == 8 and raw_dt.isdigit() else raw_dt
        lvl = str(r.get("持股分級") or "").strip()
        try:
            people = int(float(str(r.get("人數") or 0).replace(",", "")))
        except ValueError:
            people = 0
        try:
            pct = float(str(r.get("占集保庫存數比例%") or 0).replace(",", ""))
        except ValueError:
            pct = 0.0

        entry = stocks.setdefault(
            sid,
            {
                "tdcc_date": fmt_dt,
                "pct_400_lots": 0.0,
                "pct_1000_lots": 0.0,
                "total_shareholders": 0,
                "rows": [],
            },
        )
        if lvl in ("12", "13", "14", "15"):
            entry["pct_400_lots"] = round(float(entry["pct_400_lots"]) + pct, 2)
        if lvl == "15":
            entry["pct_1000_lots"] = round(pct, 2)
        if lvl == "17":
            entry["total_shareholders"] = people
        if lvl != "16":
            entry["rows"].append(
                {
                    "date": fmt_dt,
                    "HoldingSharesLevel": lvl,
                    "percent": pct,
                    "people": people,
                }
            )

    if stocks:
        _TDCC_OPENDATA_MEM_CACHE[today_str] = stocks
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            snapshot_path.write_text(
                json.dumps({"fetched_at": today_str, "stocks": stocks}, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Failed to write TDCC opendata snapshot cache: %s", exc)
    return stocks


def evaluate_weekly_tdcc_anchor(
    df_holding: pd.DataFrame | None,
    paid_in_capital_twd: float | None = None,
) -> dict[str, object] | None:
    """週級別集保大戶底氣（股權分散表最新兩週比較）。

    實收資本額 >= 30 億採 1,000 張以上，否則 400 張以上持股比例。輸出含 ``tdcc_base_date``，
    避免 AI 將上週五集保誤認為今日盤後籌碼。資料不足（不足兩週）回傳 None。
    """
    if df_holding is None or not isinstance(df_holding, pd.DataFrame) or df_holding.empty:
        return None
    frame = df_holding.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame["percent"] = pd.to_numeric(frame.get("percent"), errors="coerce")
    frame = frame.dropna(subset=["date", "percent"])
    dates = sorted(frame["date"].unique())
    if len(dates) < 2:
        return None

    big_lots = 1000 if (paid_in_capital_twd or 0) >= 3_000_000_000 else 400
    threshold_shares = big_lots * 1000

    def _major_pct(day: object) -> float:
        day_rows = frame.loc[frame["date"] == day]
        total = 0.0
        for row in day_rows.itertuples(index=False):
            lower = _holding_level_lower_bound(row.HoldingSharesLevel)
            # 級距下限 >= 門檻 (如 "400,001-600,000" 之 400001 >= 400000)
            if lower is not None and lower >= threshold_shares:
                total += float(row.percent)
        return total

    def _people(day: object) -> float | None:
        if "people" not in frame.columns:
            return None
        rows = frame.loc[frame["date"] == day]
        lvl = rows["HoldingSharesLevel"].astype(str).str.strip().str.lower()
        total_rows = rows.loc[(lvl == "17") | lvl.str.contains("total|合計", regex=True)]
        if not total_rows.empty:
            val = float(pd.to_numeric(total_rows["people"], errors="coerce").dropna().iloc[0])
            return val if val > 0 else None
        non_diff = rows.loc[~lvl.isin(["16"]) & ~lvl.str.contains("差異", regex=False)]
        return float(pd.to_numeric(non_diff["people"], errors="coerce").sum()) or None

    latest_day = dates[-1]
    prev_day = dates[-2] if len(dates) < 3 else dates[-3]
    latest_pct = _major_pct(latest_day)
    prev_pct = _major_pct(prev_day)
    people_latest, people_prev = _people(latest_day), _people(prev_day)
    people_chg = (
        round((people_latest / people_prev - 1.0) * 100.0, 2)
        if people_latest and people_prev else None
    )
    base_date = pd.Timestamp(latest_day).strftime("%Y-%m-%d")
    diff = round(latest_pct - prev_pct, 2)
    return {
        "tdcc_base_date": base_date,
        "major_threshold_lots": big_lots,
        "latest_major_pct": round(latest_pct, 2),
        "major_holder_2w_diff": diff,
        "total_shareholders_chg_pct": people_chg,
        "summary": (
            f"集保基準日 {base_date}：{big_lots} 張以上大戶持股 {latest_pct:.2f}%"
            f"（近兩週 {diff:+.2f} 個百分點）"
        ),
    }


def fetch_or_cache_tdcc_holding(
    stock_id: str,
    *,
    as_of: date | None = None,
    cache_path: Path = Path("finmind_reports/.state/tdcc_holding_cache.json"),
    loader: DataLoader | None = None,
    ttl_days: int = 6,
) -> pd.DataFrame | None:
    """讀取或抓取集保股權分散表（優先 FinMind，權限不足或失敗時自動改採 TDCC 官方免費 Open Data）。"""
    today = as_of or _today_in_taipei()
    sid = str(stock_id).strip()
    store: dict[str, Any] = {}
    if cache_path.is_file():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                store = loaded
        except Exception:  # noqa: BLE001
            store = {}
    entry = store.get(sid)
    existing_rows: list[dict[str, Any]] = []
    if isinstance(entry, Mapping):
        if isinstance(entry.get("rows"), list):
            existing_rows = [r for r in entry["rows"] if isinstance(r, dict)]
        try:
            fetched_dt = date.fromisoformat(str(entry.get("fetched_at", ""))[:10])
            if (today - fetched_dt).days <= ttl_days and existing_rows:
                return pd.DataFrame(existing_rows)
        except ValueError:
            pass

    records: list[dict[str, Any]] = []
    if loader is not None and hasattr(loader, "taiwan_stock_holding_shares_per"):
        try:
            start_str = (today - timedelta(days=95)).isoformat()
            df = loader.taiwan_stock_holding_shares_per(
                stock_id=sid, start_date=start_str, end_date=today.isoformat()
            )
            if isinstance(df, pd.DataFrame) and not df.empty:
                cols = [c for c in ("date", "HoldingSharesLevel", "percent", "people") if c in df.columns]
                slim_rows = df[cols].copy()
                slim_rows["date"] = pd.to_datetime(slim_rows["date"], errors="coerce").dt.strftime("%Y-%m-%d")
                records = slim_rows.dropna(subset=["date"]).to_dict("records")
        except Exception as exc:  # noqa: BLE001
            logger.debug("FinMind TDCC fetch skipped for %s (%s); falling back to TDCC Open Data", sid, exc)

    if not records:
        try:
            tdcc_map = fetch_tdcc_opendata_map(as_of=today, cache_dir=cache_path.parent)
            tdcc_entry = tdcc_map.get(sid)
            if isinstance(tdcc_entry, Mapping) and isinstance(tdcc_entry.get("rows"), list):
                new_rows = [dict(r) for r in tdcc_entry["rows"]]
                new_dates = {str(r.get("date", "")) for r in new_rows}
                kept_old = [r for r in existing_rows if str(r.get("date", "")) not in new_dates]
                records = kept_old + new_rows
        except Exception as exc:  # noqa: BLE001
            logger.debug("TDCC Open Data fallback skipped for %s: %s", sid, exc)

    if not records:
        return pd.DataFrame(existing_rows) if existing_rows else None

    # 僅保留最新 13 週去重紀錄，避免本地快取無限膨脹
    unique_dates = sorted({str(r.get("date", "")) for r in records if r.get("date")})
    if len(unique_dates) > 13:
        keep_dates = set(unique_dates[-13:])
        records = [r for r in records if str(r.get("date", "")) in keep_dates]

    store[sid] = {"fetched_at": today.isoformat(), "rows": records}
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        logger.debug("Failed to persist TDCC cache for %s: %s", sid, exc)
    return pd.DataFrame(records)


# Spec aliases for SASD v5.4.0 Phase 3 internal helpers
_evaluate_disposition_risk = evaluate_disposition_risk
_compensate_ex_dividend_gaps = compensate_ex_dividend_gaps
_is_mandatory_margin_covering_window = is_mandatory_margin_covering_window
_evaluate_weekly_tdcc_anchor = evaluate_weekly_tdcc_anchor


@dataclass(frozen=True)
class MarginMicrostructureResult:
    margin_pattern: str  # MAIN_FORCE_MARGIN_LOCK / CLEAN_INSTITUTIONAL_LOCK / RETAIL_MARGIN_CHASING_TRAP / CHIP_NEUTRAL
    semantic_tag: str


def classify_daily_margin_efficiency(
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    prev_close_p: float,
    volume_lots: float,
    margin_net_change_lots: float,
    inst_net_buy_lots: float,
    trust_holding_pct: float,
    trust_3d_net_buy_lots: float,
    return_10d_pct: float,
) -> MarginMicrostructureResult:
    """日融資增減 × K 線實體效率四象限分類。量與融資/法人單位皆為「張」。"""
    candle_range = max(high_p - low_p, 0.01)
    close_pos_in_range = (close_p - low_p) / candle_range
    upper_shadow_ratio = (high_p - max(open_p, close_p)) / candle_range
    day_ret_pct = (close_p - prev_close_p) / prev_close_p * 100.0

    margin_vol_ratio = margin_net_change_lots / max(volume_lots, 1.0)
    inst_vol_ratio = inst_net_buy_lots / max(volume_lots, 1.0)

    if inst_vol_ratio >= 0.15 and margin_net_change_lots <= 0:
        sweet_spot_note = ""
        if 0.5 <= trust_holding_pct <= 8.0 and trust_3d_net_buy_lots > 0:
            sweet_spot_note = f"（投信持股比 {trust_holding_pct:.1f}% 處於初買鎖碼甜蜜點）"
        return MarginMicrostructureResult(
            "CLEAN_INSTITUTIONAL_LOCK",
            f"【💎 法人鎖碼散戶下車：三大法人買超佔成交量 {inst_vol_ratio*100:.1f}% 且融資逆勢減少 "
            f"{abs(int(margin_net_change_lots))} 張{sweet_spot_note}】",
        )

    if margin_vol_ratio >= 0.12 and margin_net_change_lots >= 200:
        if (
            day_ret_pct >= 3.0
            and close_p > open_p
            and close_pos_in_range >= 0.75
            and upper_shadow_ratio <= 0.25
            and return_10d_pct <= 16.0
        ):
            return MarginMicrostructureResult(
                "MAIN_FORCE_MARGIN_LOCK",
                f"【🔥 主力融資鎖碼：起漲初期帶量長紅收高 (收盤位階 {close_pos_in_range*100:.0f}%) "
                f"伴隨融資大增 {int(margin_net_change_lots)} 張，屬內資大戶槓桿建倉】",
            )
        if close_p <= open_p or upper_shadow_ratio >= 0.40 or return_10d_pct > 18.0:
            return MarginMicrostructureResult(
                "RETAIL_MARGIN_CHASING_TRAP",
                f"【🚨 散戶融資套牢警訊：融資暴增 {int(margin_net_change_lots)} 張 "
                f"(佔量 {margin_vol_ratio*100:.1f}%) 卻留上影線/收弱或處於波段高檔，籌碼極度凌亂】",
            )

    return MarginMicrostructureResult(
        "CHIP_NEUTRAL",
        f"【➖ 日籌碼中性：法人淨買賣佔量 {inst_vol_ratio*100:.1f}%，融資增減 {int(margin_net_change_lots)} 張】",
    )


def _classify_news_reaction(
    *, vol_ratio_5d: float, close: float, open_: float, high: float, day_return_pct: float, upper_shadow_ratio: float
) -> str:
    if vol_ratio_5d >= 1.5 and (close < open_ or upper_shadow_ratio >= 0.45):
        return NEWS_TAG_DISTRIBUTION
    if day_return_pct >= 2.5 and close >= high * 0.985:
        return NEWS_TAG_STRONG_BUY
    return NEWS_TAG_NEUTRAL


def align_news_with_price_action(
    news_items: list[Mapping[str, object]],
    prices: pd.DataFrame,
    *,
    excerpt_fetcher: Callable[[str], str] | None = None,
    max_chars: int = 250,
) -> list[dict[str, object]]:
    """將新聞發布日對齊日 K，生成量價反應標籤（發布日無交易則取其後第一個交易日）。

    news_items 欄位：title、pub_date（或 pubDate）、url（或 link）、summary（選填）。
    vol_ratio_5d 以「反應日前 5 個交易日」均量為分母。
    """
    frame = _normalize_ohlcv(prices)
    aligned: list[dict[str, object]] = []
    for item in news_items:
        title = str(item.get("title") or "").strip()
        raw_pub = item.get("pub_date") or item.get("pubDate") or ""
        url = str(item.get("url") or item.get("link") or "").strip()
        summary = str(item.get("summary") or item.get("description") or "").strip()
        if not summary and url and excerpt_fetcher is not None:
            try:
                summary = (excerpt_fetcher(url) or "").strip()
            except Exception:  # noqa: BLE001
                summary = ""
        summary = (summary or title)[:max_chars]
        entry: dict[str, object] = {
            "title": title,
            "url": url,
            "pub_date": str(raw_pub),
            "session_timing": "",
            "summary": summary,
            "reaction_tag": NEWS_TAG_NEUTRAL,
            "reaction_date": "",
        }
        pub = pd.to_datetime(raw_pub, errors="coerce", utc=False)
        if pd.notna(pub) and getattr(pub, "tzinfo", None) is not None:
            pub = pub.tz_convert("Asia/Taipei").tz_localize(None)
        if pd.isna(pub) or frame.empty:
            aligned.append(entry)
            continue
        has_clock = ":" in str(raw_pub)
        session_timing = ""
        if has_clock:
            hm = (int(pub.hour), int(pub.minute))
            if hm < (9, 0):
                session_timing = "盤前"
            elif hm < (13, 30):
                session_timing = "盤中"
            else:
                session_timing = "盤後"
            entry["session_timing"] = session_timing
        if session_timing == "盤後":
            positions = frame.index[frame["date"] > pub.normalize()]
            if len(positions) == 0:
                entry["reaction_tag"] = "【🕒 盤後發布：待次日開盤驗證量價】"
                aligned.append(entry)
                continue
        else:
            positions = frame.index[frame["date"] >= pub.normalize()]
            if len(positions) == 0:
                aligned.append(entry)
                continue
        pos = int(positions[0])
        bar = frame.iloc[pos]
        prev_close = float(frame["close"].iloc[pos - 1]) if pos > 0 else float(bar["open"])
        day_return = (float(bar["close"]) - prev_close) / prev_close * 100.0 if prev_close else 0.0
        span = float(bar["high"]) - float(bar["low"])
        upper_shadow = (
            (float(bar["high"]) - max(float(bar["open"]), float(bar["close"]))) / span if span > 0 else 0.0
        )
        prior_vol = frame["volume"].iloc[max(0, pos - 5) : pos].dropna()
        vol_ratio = (
            float(bar["volume"]) / float(prior_vol.mean())
            if len(prior_vol) and float(prior_vol.mean()) > 0 and pd.notna(bar["volume"])
            else 1.0
        )
        entry.update(
            {
                "reaction_date": bar["date"].date().isoformat(),
                "day_return_pct": round(day_return, 2),
                "upper_shadow_ratio": round(upper_shadow, 2),
                "vol_ratio_5d": round(vol_ratio, 2),
                "reaction_tag": _classify_news_reaction(
                    vol_ratio_5d=vol_ratio,
                    close=float(bar["close"]),
                    open_=float(bar["open"]),
                    high=float(bar["high"]),
                    day_return_pct=day_return,
                    upper_shadow_ratio=upper_shadow,
                ),
            }
        )
        aligned.append(entry)
    return aligned


def describe_volume_status(
    vol_lots: float | None,
    vol_ma5_lots: float | None,
    vol_ma20_lots: float | None,
) -> str:
    """依操盤手實戰角度評估量比 (今日量/20日均量)、短中均量結構與低流動性警示。"""
    if vol_lots is None or pd.isna(vol_lots):
        return "-"
    vol = float(vol_lots)
    ma5 = float(vol_ma5_lots) if (vol_ma5_lots is not None and not pd.isna(vol_ma5_lots)) else vol
    ma20 = float(vol_ma20_lots) if (vol_ma20_lots is not None and not pd.isna(vol_ma20_lots) and float(vol_ma20_lots) > 0) else 0.0

    ratio = (vol / ma20) if ma20 > 0 else 1.0
    trend_tag = "｜5MA>20MA" if (ma20 > 0 and ma5 > ma20) else ""

    if vol < 500 and ma20 < 500:
        return f"⚠️ 低量冷門 ({ratio:.2f}x｜<500張)"
    if ratio > 4.5:
        return f"⚠️ 天量過熱 ({ratio:.2f}x{trend_tag})"
    if ratio >= 2.0:
        return f"🔥 放量點火 ({ratio:.2f}x{trend_tag})"
    if ratio >= 1.2:
        return f"📈 溫和放量 ({ratio:.2f}x{trend_tag})"
    if ratio >= 0.8:
        return f"➡️ 量能平穩 ({ratio:.2f}x{trend_tag})"
    return f"💧 量縮整理 ({ratio:.2f}x)"


def describe_ma17_trend(ma17_series: pd.Series) -> str:
    """綜合比對今日 MA17 與前 1 日、前 5 日變化，判斷 MA17 近期走勢。"""
    valid = pd.to_numeric(ma17_series, errors="coerce").dropna()
    if valid.empty:
        return "-"
    latest = float(valid.iloc[-1])
    if latest <= 0:
        return "-"
    prev_1d = float(valid.iloc[-2]) if len(valid) >= 2 else latest
    prev_5d = float(valid.iloc[-6]) if len(valid) >= 6 else float(valid.iloc[0])

    chg_1d_pct = ((latest - prev_1d) / prev_1d * 100.0) if prev_1d > 0 else 0.0
    chg_5d_pct = ((latest - prev_5d) / prev_5d * 100.0) if prev_5d > 0 else 0.0

    if abs(chg_1d_pct) < 0.01 and abs(chg_5d_pct) < 0.05:
        return f"➡️ 走平整理 (5日 {chg_5d_pct:+.2f}%)"
    if chg_1d_pct >= 0 and chg_5d_pct >= 0:
        return f"📈 連漲上揚 (5日 {chg_5d_pct:+.2f}%)"
    if chg_1d_pct > 0 and chg_5d_pct < 0:
        return f"↗️ 轉折向上 (日 {chg_1d_pct:+.2f}%｜5日 {chg_5d_pct:+.2f}%)"
    if chg_1d_pct < 0 and chg_5d_pct > 0:
        return f"↘️ 漲勢收斂 (日 {chg_1d_pct:+.2f}%｜5日 {chg_5d_pct:+.2f}%)"
    return f"📉 持續下彎 (5日 {chg_5d_pct:+.2f}%)"


def _extract_latest_volume_metrics(usable: pd.DataFrame) -> dict[str, object]:
    """從已計算均線的日線 DataFrame 提取最新一筆的張數與量能狀態。"""
    latest = usable.iloc[-1]
    vol_lots: float | None = None
    vol_ma5: float | None = None
    vol_ma20: float | None = None

    if "vol_lots" in usable.columns and pd.notna(latest.get("vol_lots")):
        vol_lots = round(float(latest["vol_lots"]))
        vol_ma5 = (
            round(float(latest["vol_ma5_lots"]))
            if "vol_ma5_lots" in usable.columns and pd.notna(latest.get("vol_ma5_lots"))
            else vol_lots
        )
        vol_ma20 = (
            round(float(latest["vol_ma20_lots"]))
            if "vol_ma20_lots" in usable.columns and pd.notna(latest.get("vol_ma20_lots"))
            else vol_lots
        )
    elif "Trading_Volume" in usable.columns:
        vol_series = pd.to_numeric(usable["Trading_Volume"], errors="coerce") / 1000.0
        if pd.notna(vol_series.iloc[-1]):
            vol_lots = round(float(vol_series.iloc[-1]))
            vol_ma5 = round(float(vol_series.tail(5).mean()))
            vol_ma20 = round(float(vol_series.tail(20).mean()))

    vol_status = describe_volume_status(vol_lots, vol_ma5, vol_ma20)
    return {
        "vol_lots": vol_lots if vol_lots is not None else "",
        "vol_ma5_lots": vol_ma5 if vol_ma5 is not None else "",
        "vol_ma20_lots": vol_ma20 if vol_ma20 is not None else "",
        "vol_status": vol_status,
    }


def _extract_median_liquidity_metrics(usable: pd.DataFrame) -> dict[str, object]:
    """提取近 20 日成交量中位數（張）與成交金額中位數（億），供報表與預篩檢視。"""
    med_vol: float | str = ""
    med_amt_yi: float | str = ""
    if "vol_lots" in usable.columns:
        v_ser = pd.to_numeric(usable["vol_lots"], errors="coerce").dropna().tail(20)
        if not v_ser.empty:
            med_vol = round(float(v_ser.median()))
    elif "Trading_Volume" in usable.columns:
        v_ser = (pd.to_numeric(usable["Trading_Volume"], errors="coerce").dropna().tail(20)) / 1000.0
        if not v_ser.empty:
            med_vol = round(float(v_ser.median()))
    if "Trading_money" in usable.columns:
        m_ser = pd.to_numeric(usable["Trading_money"], errors="coerce").dropna().tail(20)
        if not m_ser.empty:
            med_amt_yi = round(float(m_ser.median()) / 1e8, 2)
    return {"med_vol_20d_lots": med_vol, "med_turnover_20d_yi": med_amt_yi}


def _compute_rs_20d_pct(
    stock_df: pd.DataFrame,
    benchmark_close: pd.Series | None,
) -> float | None:
    """計算個股近 20 個交易日相對大盤之超額報酬（%）。"""
    if benchmark_close is None or benchmark_close.empty or len(stock_df) < 21:
        return None
    s_close = pd.to_numeric(stock_df["close"], errors="coerce").dropna()
    b_close = pd.to_numeric(benchmark_close, errors="coerce").dropna()
    if len(s_close) < 21 or len(b_close) < 21:
        return None
    s_base = float(s_close.iloc[-21])
    b_base = float(b_close.iloc[-21])
    if s_base <= 0 or b_base <= 0:
        return None
    s_ret = (float(s_close.iloc[-1]) / s_base - 1.0) * 100.0
    b_ret = (float(b_close.iloc[-1]) / b_base - 1.0) * 100.0
    return round(s_ret - b_ret, 2)


def classify_latest_signal(
    analyzed_prices: pd.DataFrame,
    *,
    min_price: float = ALIGNMENT_MIN_PRICE_TWD,
    max_bias17_pct: float = ALIGNMENT_MAX_BIAS17_PCT,
    min_close_strength: float = ALIGNMENT_MIN_CLOSE_STRENGTH,
    max_daily_drop_pct: float = ALIGNMENT_MAX_DAILY_DROP_PCT,
    min_ma45_slope_5d_pct: float = ALIGNMENT_MIN_MA45_SLOPE_5D_PCT,
    require_converging_slope: bool = True,
    gap_guard_pct: float = CORPORATE_ACTION_GAP_GUARD_PCT,
    benchmark_close: pd.Series | None = None,
    min_rs_20d_pct: float | None = None,
) -> dict[str, object] | None:
    """SASD v6.5.0 寧缺勿濫版 19:00 多頭趨勢初篩。

    修正重點：
    1. 強制 `close >= max(MA17, MA45)`（消滅 MA3 滯後導致連跌停破線股入榜）。
    2. 強制斜率收斂方向（消滅剛死叉被誤標「即將金叉」）。
    3. 限制 `bias17 <= max_bias17_pct`（預設 +8%）與當日 K 線品質（跌幅 / 收盤強度）。
    4. 異常跳空防呆（排除未前複權之減資／分割失真均線）。
    5. 最低股價門檻 (`>= 30 元`) 與選用 20 日相對大盤強弱 (`RS`) 檢核。
    """
    required_columns = ("MA3", "MA17", "MA45", "MA117", "MA189")
    if not set(required_columns).issubset(analyzed_prices.columns):
        return None
    usable = analyzed_prices.dropna(subset=list(required_columns))
    if usable.empty:
        return None

    latest = usable.iloc[-1]
    ma3, ma17, ma45, ma117, ma189 = (
        float(latest[column]) for column in required_columns
    )
    close = float(latest["close"])
    if min(close, ma3, ma17, ma45, ma117, ma189) <= 0:
        return None

    # 0. 最低股價門檻與未複權異常跳空防呆（減資／分割）
    if min_price > 0 and close < float(min_price):
        return None
    if gap_guard_pct > 0:
        has_jump, _ = detect_uncompensated_corporate_action_gap(
            analyzed_prices, lookback=60, max_gap_pct=float(gap_guard_pct)
        )
        if has_jump:
            return None

    # 1. 收盤價必須站穩 17MA 與 45MA 之上，且三日線 (MA3) >= 所有均線
    if close < max(ma17, ma45):
        return None
    if ma3 < max(ma17, ma45, ma117, ma189):
        return None

    # 2. 長均線多頭排列：45MA > 117MA > 189MA
    if not (ma45 > ma117 and ma117 > ma189):
        return None

    # 3. 以慢線 45MA 為對稱基準計算差距百分比：(17MA - 45MA) / 45MA * 100
    gap_percent = (ma17 - ma45) / ma45 * 100.0
    rounded_gap = round(gap_percent, 2)
    if rounded_gap < 0:
        if rounded_gap >= ALIGNMENT_MIN_GAP_PERCENT:
            signal = "即將金叉"
        else:
            return None
    elif rounded_gap <= ALIGNMENT_MAX_GAP_PERCENT:
        signal = "剛金叉起漲"
    else:
        return None

    # 4. 斜率與收斂方向檢核（防剛死叉假金叉）
    if require_converging_slope and len(usable) >= 2:
        prev_row = usable.iloc[-2]
        prev_ma17 = float(prev_row["MA17"])
        prev_ma45 = float(prev_row["MA45"])
        if prev_ma17 > 0 and prev_ma45 > 0:
            prev_gap = (prev_ma17 - prev_ma45) / prev_ma45 * 100.0
            if ma17 < prev_ma17:
                return None
            if signal == "即將金叉" and gap_percent <= prev_gap:
                return None
        if len(usable) >= 6:
            ma45_prev5 = float(usable.iloc[-6]["MA45"])
            if ma45_prev5 > 0:
                ma45_slope_5d = (ma45 - ma45_prev5) / ma45_prev5 * 100.0
                if ma45_slope_5d < float(min_ma45_slope_5d_pct):
                    return None

    # 5. 短線乖離與當日 K 線品質檢核
    bias17_pct = (close - ma17) / ma17 * 100.0
    if max_bias17_pct > 0 and bias17_pct > float(max_bias17_pct):
        return None

    day_ret_pct: float | None = None
    if len(usable) >= 2:
        prev_close = float(usable.iloc[-2]["close"])
        if prev_close > 0:
            day_ret_pct = (close / prev_close - 1.0) * 100.0
            if day_ret_pct < float(max_daily_drop_pct):
                return None

    close_strength: float | None = None
    day_max = _parse_optional_float(latest.get("max") if "max" in latest else latest.get("high"))
    day_min = _parse_optional_float(latest.get("min") if "min" in latest else latest.get("low"))
    if day_max is not None and day_min is not None:
        if day_max > day_min:
            close_strength = (close - day_min) / (day_max - day_min)
            if close_strength < float(min_close_strength):
                return None
        else:
            close_strength = 1.0

    # 6. 相對大盤強弱 (20 日超額報酬)
    rs_20d_pct = _compute_rs_20d_pct(analyzed_prices, benchmark_close)
    if min_rs_20d_pct is not None and rs_20d_pct is not None and rs_20d_pct < float(min_rs_20d_pct):
        return None

    ma17_trend = describe_ma17_trend(usable["MA17"])
    vol_metrics = _extract_latest_volume_metrics(usable)
    med_liq = _extract_median_liquidity_metrics(usable)

    return {
        "date": latest["date"].strftime("%Y-%m-%d") if hasattr(latest["date"], "strftime") else str(latest["date"])[:10],
        "close": close,
        "MA3": ma3,
        "MA17": ma17,
        "MA45": ma45,
        "MA117": ma117,
        "MA189": ma189,
        "gap_percent": gap_percent,
        "signal": signal,
        "ma17_trend": ma17_trend,
        **vol_metrics,
        "bias17_pct": round(bias17_pct, 2),
        "close_strength": round(close_strength, 2) if close_strength is not None else "",
        "day_ret_pct": round(day_ret_pct, 2) if day_ret_pct is not None else "",
        "rs_20d_pct": rs_20d_pct if rs_20d_pct is not None else "",
        **med_liq,
    }


def classify_latest_alignment_signal(
    analyzed_prices: pd.DataFrame,
    **kwargs: Any,
) -> dict[str, object] | None:
    signal_data = classify_latest_signal(analyzed_prices, **kwargs)
    if signal_data is None:
        return None

    return {
        "date": signal_data["date"],
        "close": signal_data["close"],
        "MA3": signal_data["MA3"],
        "MA17": signal_data["MA17"],
        "MA45": signal_data["MA45"],
        "MA117": signal_data["MA117"],
        "MA189": signal_data["MA189"],
        "MA17_MA45_gap_percent": signal_data["gap_percent"],
        "signal": signal_data["signal"],
        "ma17_trend": signal_data["ma17_trend"],
        "vol_lots": signal_data.get("vol_lots", ""),
        "vol_ma5_lots": signal_data.get("vol_ma5_lots", ""),
        "vol_ma20_lots": signal_data.get("vol_ma20_lots", ""),
        "vol_status": signal_data.get("vol_status", "-"),
        "bias17_pct": signal_data.get("bias17_pct", ""),
        "close_strength": signal_data.get("close_strength", ""),
        "day_ret_pct": signal_data.get("day_ret_pct", ""),
        "rs_20d_pct": signal_data.get("rs_20d_pct", ""),
        "med_vol_20d_lots": signal_data.get("med_vol_20d_lots", ""),
        "med_turnover_20d_yi": signal_data.get("med_turnover_20d_yi", ""),
    }


def _rebound_min_drop_amount(price: float) -> float | None:
    """依股價位階回傳型態 A 要求的最低高點回跌金額（元）；低於 30 元不納入。"""
    if price < 30.0:
        return None
    if price < 150.0:
        return 10.0
    if price < 500.0:
        return 30.0
    if price < 1000.0:
        return 100.0
    return 300.0


def _ma_slope_non_negative(series: pd.Series, lookback: int = 5) -> bool:
    valid = pd.to_numeric(series, errors="coerce").dropna()
    if len(valid) < 2:
        return True
    prev_idx = max(0, len(valid) - 1 - lookback)
    return float(valid.iloc[-1]) >= float(valid.iloc[prev_idx])


def classify_rebound_signal(
    analyzed_prices: pd.DataFrame,
    *,
    lookback_days: int = REBOUND_LOOKBACK_DAYS,
    min_price: float = ALIGNMENT_MIN_PRICE_TWD,
    enable_r2: bool = True,
    support_mas: Sequence[str] | None = None,
    r1_min_room_pct: float | None = None,
    r1_min_rr_ratio: float | None = None,
    r1_require_momentum_turn: bool = False,
    r2_max_close_gap_pct: float = REBOUND_R2_MAX_CLOSE_GAP_PCT,
    r2_min_l12_gap_pct: float = REBOUND_R2_MIN_L12_GAP_PCT,
    min_drop_atr_mult: float = REBOUND_MIN_DROP_ATR_MULT,
    min_rr_ratio: float = REBOUND_MIN_RR_RATIO,
    require_volume_contraction: bool = True,
    gap_guard_pct: float = CORPORATE_ACTION_GAP_GUARD_PCT,
) -> dict[str, object] | None:
    """型態 A（SASD v6.5.0 寧缺勿濫雙劇本引擎）：高點超跌（跌幅 >= 10% 且 >= 3.5 ATR）回踩或 W 底回測長均線。

    - 劇本 R1 (`REBOUND_TOUCH_HOLD`)：當日回踩上揚長均線 (-1.5% ~ +2.5%) 止穩、量縮（或帶量收紅強收腳）、
      非單日重挫 (> -4.5%) 且非 MACD 綠柱擴大 + KD 死叉接刀。
    - 劇本 R2 (`W_BOTTOM_PULLBACK_SETUP`)：近 12 日左腳回測長均線（`-4.0% <= l12_gap <= +2.0%`，防深破線死貓跳）、
      現價未過度反彈（`+2.5% < close_gap <= +7.0%`）、KD 金叉、MACD 改善、逼近壓力後量縮/上影線。
    - 共同門檻：排除未複權異常跳空、且確定性風報比 `deterministic_rr_ratio >= min_rr_ratio` (預設 1.2)。
    """
    required_columns = ("MA3", "MA17", "MA45", "MA117", "MA189")
    if not set(required_columns).issubset(analyzed_prices.columns):
        return None
    usable = analyzed_prices.dropna(subset=list(required_columns))
    if usable.empty:
        return None

    latest = usable.iloc[-1]
    ma3, ma17, ma45, ma117, ma189 = (
        float(latest[column]) for column in required_columns
    )
    close = float(latest["close"])
    if min(close, ma3, ma17, ma45, ma117, ma189) <= 0:
        return None

    # 0. 最低股價與異常跳空防呆
    if min_price > 0 and close < float(min_price):
        return None
    if gap_guard_pct > 0:
        has_jump, _ = detect_uncompensated_corporate_action_gap(
            analyzed_prices, lookback=60, max_gap_pct=float(gap_guard_pct)
        )
        if has_jump:
            return None

    # 1. 長線護體：MA45 >= MA117 > MA189 或權值股深跌特例 (MA117 > MA189 且 MA189 斜率 > 0 且收盤 > MA189 * 0.985)
    ma189_valid = pd.to_numeric(usable["MA189"], errors="coerce").dropna()
    ma189_slope_pos = len(ma189_valid) >= 2 and float(ma189_valid.iloc[-1]) > float(
        ma189_valid.iloc[max(0, len(ma189_valid) - 6)]
    )
    standard_bull = ma45 >= ma117 and ma117 > ma189
    deep_pullback_bull = ma117 > ma189 and ma189_slope_pos and close > (ma189 * 0.985)
    if not (standard_bull or deep_pullback_bull):
        return None

    # 2. 近 60 個交易日高點與連續波動度標準化跌幅（消除 499->500 / 999->1000 元斷崖跳躍）
    window = analyzed_prices.tail(lookback_days)
    if "max" in window.columns and window["max"].notna().any():
        high_series = pd.to_numeric(window["max"], errors="coerce").dropna()
        high_60d = float(high_series.max()) if not high_series.empty else float(window["close"].max())
    else:
        high_60d = float(pd.to_numeric(window["close"], errors="coerce").max())

    if high_60d <= close or high_60d <= 0:
        return None

    drop_amount = high_60d - close
    drop_pct = (drop_amount / high_60d) * 100.0
    if round(drop_pct, 4) < 10.0:
        return None

    norm_ohlc = _normalize_ohlcv(analyzed_prices)
    atr14 = compute_atr(norm_ohlc, period=14)
    drop_atr_mult: float | None = None
    if atr14 is not None and atr14 > 0:
        drop_atr_mult = drop_amount / atr14
        if min_drop_atr_mult > 0 and round(drop_atr_mult, 4) < float(min_drop_atr_mult):
            return None
    else:
        min_drop_req = _rebound_min_drop_amount(close)
        if min_drop_req is None or round(drop_amount, 4) < min_drop_req:
            return None

    # K 線收盤強度與單日漲跌幅
    day_max = _parse_optional_float(latest.get("max"))
    day_min = _parse_optional_float(latest.get("min"))
    if day_max is not None and day_min is not None:
        if day_max > day_min:
            close_strength = (close - day_min) / (day_max - day_min)
        elif day_max == day_min and close >= day_max:
            close_strength = 1.0
        else:
            close_strength = 0.0
    else:
        close_strength = 1.0

    day_ret_pct: float | None = None
    if len(usable) >= 2:
        prev_c = float(usable.iloc[-2]["close"])
        if prev_c > 0:
            day_ret_pct = (close / prev_c - 1.0) * 100.0

    # 指標：K9, D9, MACD_OSC
    k9 = _parse_optional_float(latest.get("K9"))
    d9 = _parse_optional_float(latest.get("D9"))
    osc_t = _parse_optional_float(latest.get("MACD_OSC"))
    osc_prev = _parse_optional_float(usable.iloc[-2].get("MACD_OSC")) if len(usable) >= 2 else None
    osc_prev2 = _parse_optional_float(usable.iloc[-3].get("MACD_OSC")) if len(usable) >= 3 else None

    vol_metrics = _extract_latest_volume_metrics(usable)
    med_liq = _extract_median_liquidity_metrics(usable)
    vol_lots_num = _parse_optional_float(vol_metrics.get("vol_lots"))
    vol_ma5_num = _parse_optional_float(vol_metrics.get("vol_ma5_lots"))
    vol_ma20_num = _parse_optional_float(vol_metrics.get("vol_ma20_lots"))

    allowed_support_mas = {str(m).strip().upper() for m in support_mas} if support_mas else {"45MA", "117MA", "189MA"}
    support_candidates = [
        item
        for item in (
            ("45MA", ma45, _ma_slope_non_negative(usable["MA45"])),
            ("117MA", ma117, _ma_slope_non_negative(usable["MA117"])),
            ("189MA", ma189, _ma_slope_non_negative(usable["MA189"])),
        )
        if item[0] in allowed_support_mas
    ]

    # 3A. 嘗試劇本 R1：REBOUND_TOUCH_HOLD（當日回踩支撐止穩）
    r1_matches: list[tuple[str, float, float]] = []
    for ma_name, ma_val, slope_ok in support_candidates:
        if not slope_ok or ma_val <= 0:
            continue
        gap = (close - ma_val) / ma_val * 100.0
        if REBOUND_SUPPORT_MIN_PCT <= round(gap, 2) <= REBOUND_SUPPORT_MAX_PCT:
            r1_matches.append((ma_name, ma_val, gap))

    rebound_subtype: str | None = None
    support_ma = ""
    support_price = 0.0
    support_gap_pct = 0.0
    room_from_close_pct = (ma17 - close) / close * 100.0 if close > 0 else 0.0
    room_from_support_pct = room_from_close_pct
    potential_return_pct = room_from_close_pct

    eff_r1_room_min = float(r1_min_room_pct) if r1_min_room_pct is not None else REBOUND_MIN_RETURN_TO_MA17_PCT
    if r1_matches and close < ma17 and round(room_from_close_pct, 4) >= eff_r1_room_min:
        if round(close_strength, 4) >= REBOUND_MIN_CLOSE_STRENGTH:
            # 動能防接刀：拒絕單日重挫 <= -4.5%，或連跌 + MACD 綠柱擴大 + KD 死叉
            single_day_crash = day_ret_pct is not None and day_ret_pct <= -4.5
            prev_falling = len(usable) >= 3 and float(usable.iloc[-2]["close"]) < float(usable.iloc[-3]["close"])
            falling_knife = single_day_crash or (
                prev_falling
                and osc_t is not None
                and osc_prev is not None
                and osc_t < 0
                and osc_prev < 0
                and osc_t < osc_prev
                and k9 is not None
                and d9 is not None
                and k9 < d9
            )
            # SASD v6.5.1：R1 動能止穩確認（KD 金叉或 MACD 柱狀改善；缺指標時不誤殺）
            mom_turn_ok = True
            if r1_require_momentum_turn:
                has_kd = k9 is not None and d9 is not None
                has_osc = osc_t is not None and osc_prev is not None
                if has_kd or has_osc:
                    mom_turn_ok = (has_kd and k9 > d9) or (has_osc and osc_t > osc_prev)
            # 回檔量縮止穩檢核（若爆量 > 1.5x 僅在收紅且強收腳 >= 0.70 視為換手止跌放行）
            vol_ok = True
            if require_volume_contraction and vol_lots_num is not None and vol_ma20_num is not None and vol_ma20_num > 0:
                vol_ratio = vol_lots_num / vol_ma20_num
                ma5_contracted = vol_ma5_num is not None and vol_ma5_num <= vol_ma20_num * 1.15
                strong_reversal_bar = (day_ret_pct is None or day_ret_pct >= 0.0) and close_strength >= 0.70
                if vol_ratio > 1.5 and not strong_reversal_bar:
                    vol_ok = False
                elif vol_ratio > 1.2 and not (ma5_contracted or strong_reversal_bar):
                    vol_ok = False

            if not falling_knife and vol_ok and mom_turn_ok:
                support_ma, support_price, support_gap_pct = min(r1_matches, key=lambda x: abs(x[2]))
                room_from_support_pct = (ma17 - support_price) / support_price * 100.0 if support_price > 0 else room_from_close_pct
                potential_return_pct = room_from_close_pct
                rebound_subtype = "REBOUND_TOUCH_HOLD"

    # 3B. 若未觸發 R1 且啟用 R2，嘗試劇本 R2：W_BOTTOM_PULLBACK_SETUP（W 底左腳完成，預掛右腳回測買點）
    if rebound_subtype is None and enable_r2 and len(usable) >= 3:
        recent_12 = analyzed_prices.tail(12)
        if "min" in recent_12.columns and recent_12["min"].notna().any():
            l12 = float(pd.to_numeric(recent_12["min"], errors="coerce").dropna().min())
        else:
            l12 = float(pd.to_numeric(recent_12["close"], errors="coerce").dropna().min())

        r2_matches: list[tuple[str, float, float]] = []
        for ma_name, ma_val, slope_ok in support_candidates:
            if not slope_ok or ma_val <= 0:
                continue
            l12_gap = (l12 - ma_val) / ma_val * 100.0
            close_gap = (close - ma_val) / ma_val * 100.0
            if (
                float(r2_min_l12_gap_pct) <= round(l12_gap, 2) <= 2.0
                and 2.5 < round(close_gap, 2) <= float(r2_max_close_gap_pct)
            ):
                r2_matches.append((ma_name, ma_val, close_gap))

        kd_bull = k9 is not None and d9 is not None and k9 > d9 and k9 < 75.0
        osc_ref = osc_prev2 if osc_prev2 is not None else osc_prev
        macd_improving = osc_t is not None and osc_ref is not None and osc_t > osc_ref

        recent_3 = analyzed_prices.tail(3)
        if "max" in recent_3.columns and recent_3["max"].notna().any():
            high_3d = float(pd.to_numeric(recent_3["max"], errors="coerce").dropna().max())
        else:
            high_3d = float(pd.to_numeric(recent_3["close"], errors="coerce").dropna().max())

        overhead_res = [r for r in (ma17, ma117) if r > close * 0.975]
        near_resistance = any((abs(r - high_3d) / r * 100.0) < 2.5 or high_3d >= r * 0.975 for r in overhead_res)
        pullback_clue = (
            (vol_lots_num is not None and vol_ma5_num is not None and vol_lots_num < vol_ma5_num)
            or close_strength < REBOUND_MIN_CLOSE_STRENGTH
        )

        if r2_matches and kd_bull and macd_improving and near_resistance and pullback_clue and close <= ma17 * 1.02:
            cand_ma, cand_val, cand_gap = min(r2_matches, key=lambda x: abs((l12 - x[1]) / x[1]))
            room_from_support = (ma17 - cand_val) / cand_val * 100.0
            if round(room_from_support, 4) >= REBOUND_MIN_RETURN_TO_MA17_PCT:
                support_ma, support_price, support_gap_pct = cand_ma, cand_val, cand_gap
                room_from_support_pct = room_from_support
                potential_return_pct = room_from_close_pct
                rebound_subtype = "W_BOTTOM_PULLBACK_SETUP"

    if rebound_subtype is None:
        return None

    setup_info = (
        compute_rebound_trade_setup(
            analyzed_prices,
            support_ma=support_ma,
            support_price=support_price,
            rebound_subtype=rebound_subtype,
        )
        or {}
    )
    rr_val = _parse_optional_float(setup_info.get("deterministic_rr_ratio"))
    eff_min_rr = (
        float(r1_min_rr_ratio)
        if (rebound_subtype == "REBOUND_TOUCH_HOLD" and r1_min_rr_ratio is not None)
        else float(min_rr_ratio)
    )
    if eff_min_rr > 0 and rr_val is not None and rr_val < eff_min_rr:
        return None

    date_val = (
        latest["date"].strftime("%Y-%m-%d")
        if hasattr(latest["date"], "strftime")
        else str(latest["date"])[:10]
    )

    return {
        "date": date_val,
        "close": round(close, 2),
        "high_60d": round(high_60d, 2),
        "drop_amount": round(drop_amount, 2),
        "drop_pct": round(drop_pct, 2),
        "rebound_subtype": rebound_subtype,
        "support_ma": support_ma,
        "support_price": round(support_price, 2),
        "support_gap_pct": round(support_gap_pct, 2),
        "target_ma17": round(ma17, 2),
        "potential_return_pct": round(potential_return_pct, 2),
        "close_strength": round(close_strength, 2),
        "K9": round(k9, 2) if k9 is not None else "",
        "D9": round(d9, 2) if d9 is not None else "",
        "MACD_OSC": round(osc_t, 4) if osc_t is not None else "",
        "MA3": round(ma3, 2),
        "MA17": round(ma17, 2),
        "MA45": round(ma45, 2),
        "MA117": round(ma117, 2),
        "MA189": round(ma189, 2),
        "ideal_buy_zone_low": setup_info.get("ideal_buy_zone_low", ""),
        "ideal_buy_zone_high": setup_info.get("ideal_buy_zone_high", ""),
        "chase_limit_price": setup_info.get("chase_limit_price", ""),
        "hard_stop_loss": setup_info.get("hard_stop_loss", ""),
        "tp1_price": setup_info.get("tp1_price", ""),
        "deterministic_rr_ratio": setup_info.get("deterministic_rr_ratio", ""),
        "vol_lots": vol_metrics.get("vol_lots", ""),
        "vol_ma5_lots": vol_metrics.get("vol_ma5_lots", ""),
        "vol_ma20_lots": vol_metrics.get("vol_ma20_lots", ""),
        "vol_status": vol_metrics.get("vol_status", "-"),
        "room_from_close_pct": round(room_from_close_pct, 2),
        "room_from_support_pct": round(room_from_support_pct, 2),
        "drop_atr_mult": round(drop_atr_mult, 2) if drop_atr_mult is not None else "",
        **med_liq,
    }


def _parse_tw_api_date(raw: Any) -> str | None:
    """解析 TWSE/TPEx API 回傳之西元或民國日期字串為 YYYY-MM-DD。"""
    s = str(raw or "").strip()
    if not s:
        return None
    # 西元 YYYY-MM-DD 或 YYYY/MM/DD
    m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            return None
    # 西元 YYYYMMDD
    if re.fullmatch(r"\d{8}", s):
        try:
            return date(int(s[:4]), int(s[4:6]), int(s[6:8])).isoformat()
        except ValueError:
            return None
    # 民國 YYY/MM/DD 或 YYY-MM-DD
    m_roc = re.match(r"^(\d{2,3})[-/](\d{1,2})[-/](\d{1,2})$", s)
    if m_roc:
        try:
            return date(int(m_roc.group(1)) + 1911, int(m_roc.group(2)), int(m_roc.group(3))).isoformat()
        except ValueError:
            return None
    # 民國 YYYMMDD (7 碼)
    if re.fullmatch(r"\d{7}", s):
        try:
            return date(int(s[:3]) + 1911, int(s[3:5]), int(s[5:7])).isoformat()
        except ValueError:
            return None
    return None


def fetch_market_margin_snapshot(
    history_path: Path | None = None,
    as_of: date | None = None,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """官方免費抓取上市櫃融資總表（TWSE / TPEx RWD 與 OpenAPI 備援），並以 API 實際交易日入帳。

    - 解析 TWSE / TPEx 回傳之實際交易日 (`date`)，避免 19:00 尚未公布當日融資時將前一日 (T-1)
      數據誤寫為當日 (T) 導致整條融資時間軸錯位。
    - 若上市與上櫃公告日期不同步（例如一市已更新 T 日、另一市仍停在 T-1 日），自動將較新市場
      退回使用其「前日餘額」對齊至同一交易日 (`min(twse_date, tpex_date)`)，不混加跨日數據。
    - 不消耗 FinMind 配額，網路異常 Graceful Degradation 回傳空 dict。
    """
    today = as_of or _today_in_taipei()
    today_str = today.isoformat()

    twse_today_yi: float | None = None
    twse_prev_yi: float | None = None
    twse_date: str | None = None
    tpex_today_yi: float | None = None
    tpex_prev_yi: float | None = None
    tpex_date: str | None = None

    # 1. 上市 (TWSE) 信用交易統計：優先使用含全市場合計與明確交易日期之 RWD 端點
    twse_urls = [
        "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?response=json",
        "https://openapi.twse.com.tw/v1/exchangeReport/MI_MARGN",
    ]
    for url in twse_urls:
        try:
            req = Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
            with urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict):
                parsed_d = _parse_tw_api_date(data.get("date"))
                tables = data.get("tables", [])
                for t in tables:
                    table_data = t.get("data", [])
                    for row in table_data:
                        if isinstance(row, list) and len(row) >= 6 and "融資金額" in str(row[0]):
                            prev_val = str(row[4]).replace(",", "").strip()
                            today_val = str(row[5]).replace(",", "").strip()
                            p_yi = float(prev_val) / 100000.0 if prev_val else 0.0
                            t_yi = float(today_val) / 100000.0 if today_val else 0.0
                            if t_yi > 0:
                                twse_prev_yi = p_yi if p_yi > 0 else None
                                twse_today_yi = t_yi
                                twse_date = parsed_d
                                break
                    if twse_today_yi is not None:
                        break
            elif isinstance(data, list):
                for row in data:
                    item_name = str(row.get("項目") or row.get("股票名稱") or "")
                    if "融資金額" in item_name or "融資(仟元)" in item_name:
                        prev_val = str(row.get("前日餘額") or row.get("融資前日餘額") or "").replace(",", "").strip()
                        today_val = str(row.get("今日餘額") or row.get("融資今日餘額") or "").replace(",", "").strip()
                        if prev_val and today_val:
                            p_yi = float(prev_val) / 100000.0
                            t_yi = float(today_val) / 100000.0
                            if t_yi > 0:
                                twse_prev_yi = p_yi if p_yi > 0 else None
                                twse_today_yi = t_yi
                                twse_date = _parse_tw_api_date(row.get("日期") or row.get("Date"))
                                break
            if twse_today_yi is not None:
                break
        except Exception:
            logger.debug("Failed to fetch TWSE margin from %s", url, exc_info=True)

    # 2. 上櫃 (TPEx) 信用交易統計：優先使用含全市場合計與明確交易日期之 RWD 端點
    tpex_urls = [
        "https://www.tpex.org.tw/web/stock/margin_trading/margin_balance/margin_bal_result.php?l=zh-tw&o=json",
        "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_margin_balance",
    ]
    for url in tpex_urls:
        try:
            req = Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
            with urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict):
                top_d = _parse_tw_api_date(data.get("date"))
                tables = data.get("tables", [])
                for t in tables:
                    table_d = _parse_tw_api_date(t.get("date")) or top_d
                    summary = t.get("summary", [])
                    for srow in summary:
                        if isinstance(srow, list) and len(srow) >= 7 and "融資" in str(srow[1]):
                            prev_val = str(srow[2]).replace(",", "").strip()
                            today_val = str(srow[6]).replace(",", "").strip()
                            if prev_val and today_val:
                                p_yi = float(prev_val) / 100000.0
                                t_yi = float(today_val) / 100000.0
                                if t_yi > 0:
                                    tpex_prev_yi = p_yi if p_yi > 0 else None
                                    tpex_today_yi = t_yi
                                    tpex_date = table_d
                                    break
                    if tpex_today_yi is not None:
                        break
            elif isinstance(data, list):
                for row in data:
                    cname = str(row.get("CompanyName") or "")
                    if "融資" in cname or "合計" in cname:
                        prev_val = str(row.get("MarginPurchaseBalancePreviousDay") or "").replace(",", "").strip()
                        today_val = str(row.get("MarginPurchaseBalance") or "").replace(",", "").strip()
                        if prev_val and today_val:
                            p_yi = float(prev_val) / 100000.0
                            t_yi = float(today_val) / 100000.0
                            if t_yi > 0:
                                tpex_prev_yi = p_yi if p_yi > 0 else None
                                tpex_today_yi = t_yi
                                tpex_date = _parse_tw_api_date(row.get("Date"))
                                break
            if tpex_today_yi is not None:
                break
        except Exception:
            logger.debug("Failed to fetch TPEx margin from %s", url, exc_info=True)

    if twse_today_yi is None and tpex_today_yi is None:
        return {}

    # 若兩市公告日期不一致（如 20:10 僅單一市場更新），自動對齊至較舊共同交易日，避免跨日混加
    aligned_fallback = False
    if twse_date and tpex_date and twse_date != tpex_date:
        if twse_date > tpex_date and twse_prev_yi is not None:
            twse_today_yi = twse_prev_yi
            twse_prev_yi = None
            data_date = tpex_date
            aligned_fallback = True
        elif tpex_date > twse_date and tpex_prev_yi is not None:
            tpex_today_yi = tpex_prev_yi
            tpex_prev_yi = None
            data_date = twse_date
            aligned_fallback = True
        else:
            data_date = min(twse_date, tpex_date)
            aligned_fallback = True
    else:
        data_date = twse_date or tpex_date or today_str

    # 3. 先讀取並清理本地滾動歷史紀錄（防止單市抓取失敗時以 0.0 覆寫既有正確紀錄）
    hist_file = history_path or Path("finmind_reports/.state/market_margin_history.json")
    history: dict[str, dict[str, Any]] = {}
    if hist_file.is_file():
        try:
            loaded = json.loads(hist_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                history = {
                    str(k): _sanitize_margin_record(v)
                    for k, v in loaded.items()
                    if isinstance(v, Mapping)
                }
            elif isinstance(loaded, list):
                history = {
                    str(item.get("date")): _sanitize_margin_record(item)
                    for item in loaded
                    if isinstance(item, Mapping) and item.get("date")
                }
        except Exception:
            logger.debug("Failed to load existing margin history from %s", hist_file, exc_info=True)

    existing_today = history.get(data_date) or {}
    preserved_twse = False
    preserved_tpex = False
    if twse_today_yi is None:
        prev_saved_twse = _parse_positive_margin(existing_today.get("twse_margin_yi"))
        if prev_saved_twse is not None:
            twse_today_yi = prev_saved_twse
            preserved_twse = True
    if tpex_today_yi is None:
        prev_saved_tpex = _parse_positive_margin(existing_today.get("tpex_margin_yi"))
        if prev_saved_tpex is not None:
            tpex_today_yi = prev_saved_tpex
            preserved_tpex = True

    twse_margin_yi = round(twse_today_yi, 2) if (twse_today_yi is not None and twse_today_yi > 0) else None
    tpex_margin_yi = round(tpex_today_yi, 2) if (tpex_today_yi is not None and tpex_today_yi > 0) else None
    total_margin_yi = (
        round(twse_margin_yi + tpex_margin_yi, 2)
        if (twse_margin_yi is not None and tpex_margin_yi is not None)
        else None
    )

    # 若雙市皆未跨日回退且各有前日餘額，直接以官方前日餘額計算最精確單日增減
    official_chg_1d: float | None = None
    official_twse_chg_1d: float | None = None
    official_tpex_chg_1d: float | None = None
    if not aligned_fallback:
        if twse_margin_yi is not None and twse_prev_yi is not None:
            official_twse_chg_1d = round(twse_margin_yi - twse_prev_yi, 2)
        elif preserved_twse:
            official_twse_chg_1d = _parse_optional_float(existing_today.get("twse_chg_1d_yi"))

        if tpex_margin_yi is not None and tpex_prev_yi is not None:
            official_tpex_chg_1d = round(tpex_margin_yi - tpex_prev_yi, 2)
        elif preserved_tpex:
            official_tpex_chg_1d = _parse_optional_float(existing_today.get("tpex_chg_1d_yi"))

        if total_margin_yi is not None:
            if twse_prev_yi is not None and tpex_prev_yi is not None:
                official_chg_1d = round(total_margin_yi - (twse_prev_yi + tpex_prev_yi), 2)
            elif official_twse_chg_1d is not None and official_tpex_chg_1d is not None:
                official_chg_1d = round(official_twse_chg_1d + official_tpex_chg_1d, 2)

    # 若官方帶回前日餘額，順手修補前一個鄰近交易日（<= 5 曆日）可能缺漏的單邊餘額
    if not aligned_fallback and (twse_prev_yi is not None or tpex_prev_yi is not None):
        prior_dates = sorted(d for d in history if d < data_date)
        if prior_dates:
            prev_d = prior_dates[-1]
            try:
                gap_days = (date.fromisoformat(data_date) - date.fromisoformat(prev_d)).days
            except ValueError:
                gap_days = 99
            if 0 < gap_days <= 5:
                prev_rec = dict(history[prev_d])
                healed = False
                if twse_prev_yi is not None and _parse_positive_margin(prev_rec.get("twse_margin_yi")) is None:
                    prev_rec["twse_margin_yi"] = round(twse_prev_yi, 2)
                    healed = True
                if tpex_prev_yi is not None and _parse_positive_margin(prev_rec.get("tpex_margin_yi")) is None:
                    prev_rec["tpex_margin_yi"] = round(tpex_prev_yi, 2)
                    healed = True
                if healed:
                    history[prev_d] = _sanitize_margin_record(prev_rec)

    entry: dict[str, Any] = {
        "date": data_date,
        "twse_margin_yi": twse_margin_yi,
        "tpex_margin_yi": tpex_margin_yi,
        "total_margin_yi": total_margin_yi,
    }
    if official_chg_1d is not None and total_margin_yi is not None:
        entry["margin_chg_1d_yi"] = official_chg_1d
    if official_twse_chg_1d is not None and twse_margin_yi is not None:
        entry["twse_chg_1d_yi"] = official_twse_chg_1d
    if official_tpex_chg_1d is not None and tpex_margin_yi is not None:
        entry["tpex_chg_1d_yi"] = official_tpex_chg_1d
    history[data_date] = entry

    sorted_dates = sorted(history.keys())
    if len(sorted_dates) > 90:
        sorted_dates = sorted_dates[-90:]
        history = {d: history[d] for d in sorted_dates}

    try:
        hist_file.parent.mkdir(parents=True, exist_ok=True)
        hist_file.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        logger.debug("Failed to persist margin history to %s", hist_file, exc_info=True)

    cur_idx = sorted_dates.index(data_date) if data_date in sorted_dates else len(sorted_dates) - 1

    margin_chg_1d_yi: float | None = None
    if total_margin_yi is not None:
        if official_chg_1d is not None:
            margin_chg_1d_yi = official_chg_1d
        elif cur_idx >= 1:
            prev_tot = _parse_positive_margin((history.get(sorted_dates[cur_idx - 1]) or {}).get("total_margin_yi"))
            margin_chg_1d_yi = round(total_margin_yi - prev_tot, 2) if prev_tot is not None else 0.0
        else:
            margin_chg_1d_yi = 0.0

    twse_chg_1d_yi: float | None = None
    if twse_margin_yi is not None:
        if official_twse_chg_1d is not None:
            twse_chg_1d_yi = official_twse_chg_1d
        elif cur_idx >= 1:
            prev_twse = _parse_positive_margin((history.get(sorted_dates[cur_idx - 1]) or {}).get("twse_margin_yi"))
            twse_chg_1d_yi = round(twse_margin_yi - prev_twse, 2) if prev_twse is not None else 0.0
        else:
            twse_chg_1d_yi = 0.0

    tpex_chg_1d_yi: float | None = None
    if tpex_margin_yi is not None:
        if official_tpex_chg_1d is not None:
            tpex_chg_1d_yi = official_tpex_chg_1d
        elif cur_idx >= 1:
            prev_tpex = _parse_positive_margin((history.get(sorted_dates[cur_idx - 1]) or {}).get("tpex_margin_yi"))
            tpex_chg_1d_yi = round(tpex_margin_yi - prev_tpex, 2) if prev_tpex is not None else 0.0
        else:
            tpex_chg_1d_yi = 0.0

    tot_base_5 = _resolve_margin_window_base(sorted_dates, history, cur_idx, "total_margin_yi", lookback=5)
    twse_base_5 = _resolve_margin_window_base(sorted_dates, history, cur_idx, "twse_margin_yi", lookback=5)
    tpex_base_5 = _resolve_margin_window_base(sorted_dates, history, cur_idx, "tpex_margin_yi", lookback=5)

    margin_chg_5d_yi = (
        round(total_margin_yi - tot_base_5, 2)
        if (total_margin_yi is not None and tot_base_5 is not None)
        else margin_chg_1d_yi
    )
    twse_chg_5d_yi = (
        round(twse_margin_yi - twse_base_5, 2)
        if (twse_margin_yi is not None and twse_base_5 is not None)
        else twse_chg_1d_yi
    )
    tpex_chg_5d_yi = (
        round(tpex_margin_yi - tpex_base_5, 2)
        if (tpex_margin_yi is not None and tpex_base_5 is not None)
        else tpex_chg_1d_yi
    )

    twse_60_vals = [
        v
        for d in sorted_dates[-60:]
        if (v := _parse_positive_margin((history.get(d) or {}).get("twse_margin_yi"))) is not None
    ]
    twse_dd_pct: float | None = None
    if twse_margin_yi is not None and len(twse_60_vals) >= 10 and max(twse_60_vals) > 0:
        twse_dd_pct = round((twse_margin_yi - max(twse_60_vals)) / max(twse_60_vals) * 100.0, 2)

    return {
        "date": data_date,
        "as_of_date": today_str,
        "is_stale": bool(data_date < today_str),
        "twse_margin_yi": twse_margin_yi,
        "tpex_margin_yi": tpex_margin_yi,
        "total_margin_yi": total_margin_yi,
        "margin_chg_1d_yi": margin_chg_1d_yi,
        "margin_chg_5d_yi": margin_chg_5d_yi,
        "twse_chg_1d_yi": twse_chg_1d_yi,
        "tpex_chg_1d_yi": tpex_chg_1d_yi,
        "twse_chg_5d_yi": twse_chg_5d_yi,
        "tpex_chg_5d_yi": tpex_chg_5d_yi,
        "twse_drawdown_from_high_pct": twse_dd_pct,
        "twse_high_days_count": len(twse_60_vals),
    }


def evaluate_market_regime(
    benchmark_prices: pd.DataFrame,
    benchmark_label: str = "0050",
    margin_info: Mapping[str, Any] | None = None,
) -> dict[str, object]:
    """依據大盤基準（0050 或 TAIEX）日線均線位階與融資水位計算大盤環境紅綠燈。

    - 🟢綠燈：大盤 >= 17MA 且 17MA 向上（偏多環境，順勢主推 17/45MA 金叉突破）
    - 🟡黃燈：大盤跌破 17MA 但守住 45MA/117MA，或處於震盪整理（提高型態 A 反彈清單權重）
    - 🔴紅燈：大盤跌破 45MA 且 45MA 下彎（空頭警戒，強制防禦警示）
    """
    default_regime = {
        "light": "🟡黃燈",
        "status": "震盪整理（無基準日線，預設中性風控）",
        "benchmark": benchmark_label,
        "close": None,
        "MA17": None,
        "MA45": None,
        "MA117": None,
        "MA189": None,
        "ma17_up": None,
        "ma45_down": None,
        "margin_info": dict(margin_info) if margin_info else None,
        "margin_regime": None,
        "recommended_max_exposure_pct": None,
        "recommended_top_picks_cap": 5,
        "summary": f"🟡黃燈（{benchmark_label} 預設震盪中性）",
    }
    if benchmark_prices is None or benchmark_prices.empty or "close" not in benchmark_prices.columns:
        return default_regime

    # 若輸入 DataFrame（如 6 個月截留版 prices.csv）已內含完整預計算 MA189，先保留最新值避免 add_moving_averages(min_periods=189) 洗成 NaN
    precomputed_ma189: float | None = None
    if "MA189" in benchmark_prices.columns:
        try:
            tmp_bp = benchmark_prices.copy()
            if "date" in tmp_bp.columns:
                tmp_bp["_d_sort"] = pd.to_datetime(tmp_bp["date"], errors="coerce")
                tmp_bp = tmp_bp.sort_values("_d_sort")
            pre_s = pd.to_numeric(tmp_bp["MA189"], errors="coerce").dropna()
            if not pre_s.empty:
                precomputed_ma189 = float(pre_s.iloc[-1])
        except Exception:  # noqa: BLE001
            precomputed_ma189 = None

    try:
        analyzed = add_moving_averages(benchmark_prices)
    except Exception:
        return default_regime

    usable = analyzed.dropna(subset=["close", "MA17", "MA45"])
    if usable.empty:
        return default_regime

    latest = usable.iloc[-1]
    close = float(latest["close"])
    ma17 = float(latest["MA17"])
    ma45 = float(latest["MA45"])
    ma117 = float(latest["MA117"]) if pd.notna(latest.get("MA117")) else ma45
    ma189_raw = latest.get("MA189")
    ma189 = float(ma189_raw) if pd.notna(ma189_raw) else precomputed_ma189

    prev_ma17 = float(usable.iloc[-2]["MA17"]) if len(usable) >= 2 else ma17
    prev_ma45 = float(usable.iloc[-2]["MA45"]) if len(usable) >= 2 else ma45
    ma17_up = ma17 >= prev_ma17
    ma45_down = ma45 < prev_ma45

    from asymmetry_engine import classify_ma_regime_light

    light = classify_ma_regime_light(close, ma17, prev_ma17, ma45, prev_ma45)
    if light == "🔴紅燈":
        status = "空頭防禦警戒（跌破 45MA 且季線下彎，嚴格過濾基本面與現金流）"
    elif light == "🟢綠燈":
        status = "偏多順勢環境（站上 17MA 與 45MA 且短均向上，主推 17/45MA 金叉突破）"
    else:
        status = "震盪盤整環境（跌破或測試 17MA 但守住長均線，提高型態 A 反彈權重）"

    ma189_text = f"{ma189:,.2f}" if ma189 is not None else "資料不足"  # 夜間管線由 backfill_market_regime_ma189 以 TAIEX 日線補齊
    summary = (
        f"{light}｜{benchmark_label} 收盤 {close:,.2f}"
        f"（17MA {ma17:,.2f}／45MA {ma45:,.2f}／117MA {ma117:,.2f}／189MA {ma189_text}）— {status}"
    )

    margin_regime: str | None = None
    recommended_max_exposure_pct: str | None = None
    recommended_top_picks_cap = 5

    if margin_info and margin_info.get("total_margin_yi") is not None:
        total_yi = float(margin_info.get("total_margin_yi") or 0.0)
        chg_1d = float(margin_info.get("margin_chg_1d_yi") or 0.0)
        chg_5d = float(margin_info.get("margin_chg_5d_yi") or 0.0)

        if light in ("🟡黃燈", "🔴紅燈"):
            if chg_1d <= -40.0 or chg_5d <= -90.0:
                margin_regime = "⚡ 融資斷頭宣洩（留意止穩黃金坑）"
                recommended_max_exposure_pct = "35% ~ 50%"
                recommended_top_picks_cap = 3
            elif chg_1d > 0 or chg_5d > -15.0:
                margin_regime = "🚨 散戶凹單未洗清（提防多殺多斷頭）"
                recommended_max_exposure_pct = "<= 25%"
                recommended_top_picks_cap = 2
            else:
                margin_regime = "🟢 籌碼逐步沉澱"
                recommended_max_exposure_pct = "35% ~ 50%"
                recommended_top_picks_cap = 3
        else:  # 🟢綠燈
            if chg_5d >= 80.0:
                margin_regime = "⚠️ 高檔散戶槓桿過熱"
                recommended_max_exposure_pct = "50%"
                recommended_top_picks_cap = 3
            else:
                margin_regime = "🟢 籌碼健康"
                recommended_max_exposure_pct = "70% ~ 80%"
                recommended_top_picks_cap = 5

        stale_prefix = ""
        m_date_str = str(margin_info.get("date") or "").strip()
        if margin_info.get("is_stale") and m_date_str:
            mm_dd = m_date_str[5:].replace("-", "/") if len(m_date_str) >= 10 else m_date_str
            stale_prefix = f"截至 {mm_dd}，"

        twse_yi = _parse_optional_float(margin_info.get("twse_margin_yi"))
        tpex_yi = _parse_optional_float(margin_info.get("tpex_margin_yi"))
        twse_1d = _parse_optional_float(margin_info.get("twse_chg_1d_yi"))
        tpex_1d = _parse_optional_float(margin_info.get("tpex_chg_1d_yi"))
        if twse_yi is not None and tpex_yi is not None and twse_yi > 0 and tpex_yi > 0:
            twse_1d_txt = f" 單日 {twse_1d:+.1f} 億" if twse_1d is not None else ""
            tpex_1d_txt = f" 單日 {tpex_1d:+.1f} 億" if tpex_1d is not None else ""
            summary += (
                f"｜💳 上市融資 {twse_yi:,.1f} 億{twse_1d_txt} / 上櫃融資 {tpex_yi:,.1f} 億{tpex_1d_txt}"
                f"（{stale_prefix}兩市合計 {total_yi:,.1f} 億｜單日 {chg_1d:+.1f} 億 / 5日 {chg_5d:+.1f} 億｜{margin_regime}）"
                f"｜🛡️ 建議總持倉上限：{recommended_max_exposure_pct}"
            )
        else:
            summary += (
                f"｜💳 上市櫃總融資 {total_yi:,.1f} 億"
                f"（{stale_prefix}單日 {chg_1d:+.1f} 億 / 5日 {chg_5d:+.1f} 億｜{margin_regime}）"
                f"｜🛡️ 建議總持倉上限：{recommended_max_exposure_pct}"
            )

    return {
        "light": light,
        "status": status,
        "benchmark": benchmark_label,
        "close": round(close, 2),
        "MA17": round(ma17, 2),
        "MA45": round(ma45, 2),
        "MA117": round(ma117, 2),
        "MA189": round(ma189, 2) if ma189 is not None else None,
        "ma17_up": bool(ma17_up),
        "ma45_down": bool(ma45_down),
        "margin_info": dict(margin_info) if margin_info else None,
        "margin_regime": margin_regime,
        "recommended_max_exposure_pct": recommended_max_exposure_pct,
        "recommended_top_picks_cap": recommended_top_picks_cap,
        "summary": summary,
    }


def backfill_market_regime_ma189(
    market_regime: dict[str, Any] | None,
    benchmark_prices: pd.DataFrame | None,
) -> bool:
    """v7.0.3+：以完整 TAIEX 日線補齊大盤紅綠燈摘要中的「189MA 資料不足」或不一致數值。

    優先採用 `prices.csv` 已預計算之真實 `MA189` 欄位（避免僅截留 6 個月 ~120 筆日線時，
    重跑 `add_moving_averages(min_periods=189)` 將真實 189MA 洗成 NaN）；僅在欄位缺漏時才重算。
    """
    if not isinstance(market_regime, dict):
        return False
    summary = str(market_regime.get("summary") or "")
    if benchmark_prices is None or benchmark_prices.empty or "close" not in benchmark_prices.columns:
        return False

    ma189: float | None = None
    if "MA189" in benchmark_prices.columns:
        try:
            tmp_bp = benchmark_prices.copy()
            if "date" in tmp_bp.columns:
                tmp_bp["_d_sort"] = pd.to_datetime(tmp_bp["date"], errors="coerce")
                tmp_bp = tmp_bp.sort_values("_d_sort")
            pre_s = pd.to_numeric(tmp_bp["MA189"], errors="coerce").dropna()
            if not pre_s.empty:
                ma189 = float(pre_s.iloc[-1])
        except Exception:  # noqa: BLE001
            ma189 = None

    if ma189 is None:
        try:
            analyzed = add_moving_averages(benchmark_prices)
            ma_series = analyzed["MA189"].dropna()
            if not ma_series.empty:
                ma189 = float(ma_series.iloc[-1])
        except Exception:  # noqa: BLE001
            return False

    if ma189 is None or ma189 <= 0:
        return False

    prev_ma189 = _parse_optional_float(market_regime.get("MA189"))
    needs_update = ("189MA 資料不足" in summary) or (prev_ma189 is None) or (abs(prev_ma189 - ma189) >= 1.0)
    if not needs_update:
        return False

    market_regime["MA189"] = round(ma189, 2)
    if "189MA 資料不足" in summary:
        market_regime["summary"] = summary.replace("189MA 資料不足", f"189MA {ma189:,.2f}")
    elif "189MA " in summary:
        market_regime["summary"] = re.sub(r"189MA\s+[0-9,]+(?:\.[0-9]+)?", f"189MA {ma189:,.2f}", summary, count=1)
    return True


def _attach_dual_index_regime_quota(
    regime: dict[str, object],
    *,
    as_of: date,
    enable_live_router: bool,
    prices_df: pd.DataFrame | None = None,
    futures_surge_lots: float = 3500.0,
    futures_total_limit: float = 42000.0,
) -> dict[str, object]:
    """為大盤紅綠燈字典附加 SASD v5.4.0 Phase 3 `regime_quota` 策略配額。"""
    try:
        from macro_context import RegimeRouter, quota_from_market_regime
    except Exception:  # noqa: BLE001
        return regime

    if enable_live_router:
        try:
            from macro_context import fetch_foreign_tx_futures_net_oi

            oi_res = fetch_foreign_tx_futures_net_oi(as_of_date=as_of.isoformat())
            if oi_res is not None:
                regime["futures_oi_info"] = {
                    "net_oi_chg_1d": oi_res[0],
                    "signed_net_oi": oi_res[1],
                    "date": oi_res[2],
                }
        except Exception:  # noqa: BLE001
            oi_res = None
        try:
            t_closes: list[float] | None = None
            o_closes: list[float] | None = None
            if prices_df is not None and not prices_df.empty and "stock_id" in prices_df.columns:
                t_sub = prices_df.loc[prices_df["stock_id"].astype(str).str.strip() == "TAIEX"]
                if len(t_sub) >= 20:
                    t_closes = pd.to_numeric(t_sub.sort_values("date")["close"], errors="coerce").dropna().tolist()
                o_sub = prices_df.loc[prices_df["stock_id"].astype(str).str.strip().isin(("TPEx", "OTC"))]
                if len(o_sub) >= 20:
                    o_closes = pd.to_numeric(o_sub.sort_values("date")["close"], errors="coerce").dropna().tolist()
            dual = RegimeRouter.fetch_live_dual_regime(
                taiex_closes=t_closes,
                otc_closes=o_closes,
                as_of_date=as_of.isoformat(),
                futures_net_short_surge_lots=futures_surge_lots,
                futures_total_net_short_limit=futures_total_limit,
                futures_oi_tuple=oi_res,
            )
            if dual and isinstance(dual.get("quota"), dict):
                q_dict = dual["quota"]
                regime["regime_quota"] = q_dict
                regime["dual_index_detail"] = dual
                tag = str(q_dict.get("regime_summary_tag") or "").strip()
                if tag and tag not in str(regime.get("summary") or ""):
                    regime["summary"] = f"{regime.get('summary', '')}｜🧭 雙核心路由：{tag}".lstrip("｜")
                if q_dict.get("regime_state") == "RED_DEFENSIVE":
                    regime["light"] = "🔴紅燈"
                elif q_dict.get("regime_state") == "YELLOW_ROTATION" and "🟢" in str(regime.get("light") or ""):
                    regime["light"] = "🟡黃燈"
                return regime
        except Exception:  # noqa: BLE001
            logger.debug("Dual-index regime router live fetch failed, using fallback", exc_info=True)

    regime["regime_quota"] = quota_from_market_regime(regime).to_dict()
    return regime


def fetch_or_load_market_regime(
    *,
    daily_directory: Path | None = None,
    as_of: date | None = None,
    loader: DataLoader | None = None,
    benchmark_id: str = "0050",
    margin_info: Mapping[str, Any] | None = None,
    enable_dual_index_router: bool = False,
    futures_surge_lots: float = 3500.0,
    futures_total_limit: float = 42000.0,
) -> dict[str, object]:
    """優先從當日緩存或本地 prices.csv 讀取大盤紅綠燈，若無則透過 FinMind 抓取基準日線並快取。"""
    today = as_of or _today_in_taipei()
    cache_path = (
        daily_directory / f"{today.isoformat()}_market_regime.json"
        if daily_directory is not None
        else None
    )
    today_str = today.isoformat()
    hist_p = daily_directory.parent / ".state" / "market_margin_history.json" if daily_directory else None

    if cache_path is not None and cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and cached.get("light") and "MA189" in cached:
                cached_margin = cached.get("margin_info") if isinstance(cached.get("margin_info"), dict) else None
                cached_margin_date = str((cached_margin or {}).get("date") or "").strip()
                margin_is_stale = margin_info is None and (not cached_margin or cached_margin_date < today_str)

                refreshed_margin: dict[str, Any] | None = None
                if margin_is_stale:
                    try:
                        cand = fetch_market_margin_snapshot(hist_p, as_of=today)
                        cand_date = str(cand.get("date") or "").strip() if isinstance(cand, dict) else ""
                        if cand and cand.get("total_margin_yi") is not None and cand_date > cached_margin_date:
                            refreshed_margin = cand
                    except Exception:
                        refreshed_margin = None

                if refreshed_margin is not None:
                    # 官方已公布更新交易日之融資數據 -> 走下方流程用新融資重算並刷新快取
                    margin_info = refreshed_margin
                elif ("margin_regime" in cached or margin_info is None) and (
                    not enable_dual_index_router or "regime_quota" in cached
                ):
                    if "regime_quota" not in cached:
                        _attach_dual_index_regime_quota(cached, as_of=today, enable_live_router=False)
                    if enable_dual_index_router and "futures_oi_info" not in cached:
                        try:
                            from macro_context import fetch_foreign_tx_futures_net_oi

                            oi_res = fetch_foreign_tx_futures_net_oi(as_of_date=today.isoformat())
                            if oi_res is not None:
                                cached["futures_oi_info"] = {
                                    "net_oi_chg_1d": oi_res[0],
                                    "signed_net_oi": oi_res[1],
                                    "date": oi_res[2],
                                }
                                cache_path.write_text(
                                    json.dumps(cached, ensure_ascii=False, indent=2), encoding="utf-8"
                                )
                        except Exception:  # noqa: BLE001
                            pass
                    if isinstance(cached.get("summary"), str) and "💳 大盤融資 " in cached["summary"]:
                        cached["summary"] = cached["summary"].replace("💳 大盤融資 ", "💳 上市櫃總融資 ")
                    return cached
        except Exception:
            pass

    if margin_info is None:
        try:
            margin_info = fetch_market_margin_snapshot(hist_p, as_of=today)
        except Exception:
            margin_info = None

    local_prices_df: pd.DataFrame | None = None
    if daily_directory is not None:
        prices_path = daily_directory / f"{today.isoformat()}_prices.csv"
        if prices_path.is_file():
            try:
                local_prices_df = pd.read_csv(prices_path, dtype={"stock_id": str})
                sub = local_prices_df.loc[local_prices_df["stock_id"].astype(str).str.strip() == benchmark_id].copy()
                if not sub.empty:
                    regime = evaluate_market_regime(sub, benchmark_label=benchmark_id, margin_info=margin_info)
                    _attach_dual_index_regime_quota(
                        regime,
                        as_of=today,
                        enable_live_router=enable_dual_index_router,
                        prices_df=local_prices_df,
                        futures_surge_lots=futures_surge_lots,
                        futures_total_limit=futures_total_limit,
                    )
                    if cache_path is not None:
                        cache_path.write_text(
                            json.dumps(regime, ensure_ascii=False, indent=2), encoding="utf-8"
                        )
                    return regime
            except Exception:
                pass

    if loader is not None:
        try:
            start_date = (pd.Timestamp(today) - pd.DateOffset(months=INDICATOR_HISTORY_MONTHS)).strftime("%Y-%m-%d")
            df = _fetch_stock_prices(loader, benchmark_id, start_date, today.isoformat())
            if not df.empty:
                regime = evaluate_market_regime(df, benchmark_label=benchmark_id, margin_info=margin_info)
                _attach_dual_index_regime_quota(
                    regime,
                    as_of=today,
                    enable_live_router=enable_dual_index_router,
                    prices_df=local_prices_df,
                    futures_surge_lots=futures_surge_lots,
                    futures_total_limit=futures_total_limit,
                )
                if cache_path is not None:
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    cache_path.write_text(
                        json.dumps(regime, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                return regime
        except Exception:
            logger.warning("Failed to fetch market regime benchmark %s", benchmark_id, exc_info=True)

    fallback_regime = evaluate_market_regime(pd.DataFrame(), benchmark_label=benchmark_id, margin_info=margin_info)
    _attach_dual_index_regime_quota(
        fallback_regime,
        as_of=today,
        enable_live_router=enable_dual_index_router,
        prices_df=local_prices_df,
        futures_surge_lots=futures_surge_lots,
        futures_total_limit=futures_total_limit,
    )
    return fallback_regime


TAXONOMY_CACHE_DEFAULT_PATH = Path("finmind_reports/.state/stock_taxonomy.json")


def _load_taxonomy_cache_readonly(
    path: Path = TAXONOMY_CACHE_DEFAULT_PATH,
) -> dict[str, dict[str, object]]:
    """唯讀載入本地細分產業快取（不觸發網路），失敗時回傳空字典。"""
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:  # noqa: BLE001
        logger.warning("無法讀取細分產業快取 %s", path, exc_info=True)
    return {}


def _taxonomy_report_line(
    stock_id: object, taxonomy_map: Mapping[str, Mapping[str, object]]
) -> str:
    """回傳縮排的細分產業與同業標籤（無資料回傳空字串）。"""
    rec = taxonomy_map.get(str(stock_id).strip())
    if not rec:
        return ""
    try:
        from taxonomy_service import format_taxonomy_badge

        badge = format_taxonomy_badge(rec)
    except Exception:  # noqa: BLE001
        return ""
    return f"   └─ {badge}" if badge else ""


def _compact_vol_tag(vol_status: object) -> str:
    """將量能狀態濃縮為適合手機與 LINE 閱讀的短標籤（如 '💧量縮 0.46x'）。"""
    if vol_status is None or pd.isna(vol_status):
        return ""
    s = str(vol_status).strip()
    if not s or s in ("-", "nan"):
        return ""
    ratio_match = re.search(r"(\d+(?:\.\d+)?x)", s)
    ratio_part = f" {ratio_match.group(1)}" if ratio_match else ""
    short_map = (
        ("量縮整理", "💧量縮"),
        ("量能平穩", "➡️平穩"),
        ("溫和放量", "📈溫和放量"),
        ("放量點火", "🔥放量"),
        ("天量過熱", "⚠️天量"),
        ("低量冷門", "⚠️低量"),
    )
    for key, label in short_map:
        if key in s:
            return f"{label}{ratio_part}"
    return s


def _compact_industry(industry: object) -> str:
    """濃縮台股產業分類名稱，減少手機版面折行。"""
    if industry is None or pd.isna(industry):
        return ""
    s = str(industry).strip()
    if not s or s == "nan":
        return ""
    s = s.replace("電腦及週邊設備業", "電腦週邊").replace("電子零組件業", "電子零組件")
    if len(s) > 2 and s.endswith("工業"):
        return s[:-2]
    if len(s) > 2 and s.endswith(("業", "類")):
        return s[:-1]
    return s


def _format_compact_regime_tag(market_regime: Mapping[str, object] | None) -> str:
    """回傳精簡的大盤燈號標籤（如 '🟡黃燈（震盪盤整）'）。"""
    if not market_regime:
        return ""
    light = str(market_regime.get("light", "")).strip()
    status_full = str(market_regime.get("status", "")).strip()
    if light and light != "⚪未知":
        short_status = status_full.split("（", 1)[0].replace("環境", "").strip()
        return f"{light}（{short_status}）" if short_status else light
    summary = str(market_regime.get("summary", "")).strip()
    return summary


def _format_compact_regime_note(
    market_regime: Mapping[str, object] | None, *, mode: str = "alignment"
) -> str:
    """回傳單行精簡大盤操作提示。"""
    if not market_regime:
        return ""
    light = str(market_regime.get("light", "")).strip()
    status_full = str(market_regime.get("status", "")).strip()
    detail = (
        status_full.split("（", 1)[1].rstrip("）").strip()
        if "（" in status_full
        else ""
    )
    if "無基準日線" in detail:
        detail = ""
    if mode == "rebound":
        if "🔴" in light:
            return "🛡️ 警示：大盤跌破 45MA 且下彎，搶反彈請嚴濾現金流並嚴守停損"
        if "🟡" in light:
            return f"💡 說明：{detail or '跌破或測試 17MA 但守長均線，提高反彈權重'}"
    if detail:
        return f"💡 說明：{detail}"
    return ""


def format_alignment_report(
    alignment_signals: pd.DataFrame,
    as_of: date | None = None,
    failed_count: int = 0,
    market_regime: Mapping[str, object] | None = None,
) -> list[str]:
    from github_uploader import get_github_pages_base_url

    report_date = (as_of or _today_in_taipei()).isoformat()
    count = len(alignment_signals)
    regime_tag = _format_compact_regime_tag(market_regime)
    regime_part = f" ｜ 🚦 大盤：{regime_tag}" if regime_tag else ""
    portal_base = get_github_pages_base_url()
    heading_lines = []
    if portal_base:
        heading_lines.append(f"🌐 [開啟今日量化戰情總部]({portal_base}/?date={report_date})")
    heading_lines.extend(
        [
            f"📊【MA 均線排列起漲訊號】{report_date}",
            f"🎯 符合標的：{count} 檔{regime_part}",
        ]
    )
    regime_note = _format_compact_regime_note(market_regime, mode="alignment")
    if regime_note:
        heading_lines.append(regime_note)
    if failed_count:
        heading_lines.append(
            f"⚠️ 有 {failed_count} 檔股票資料抓取失敗，以下僅列成功分析的股票。"
        )
    heading_lines.append("━━━━━━━━━━━━━━━━━━━━")
    heading = "\n".join(heading_lines)
    if alignment_signals.empty:
        return [heading + "\n今日沒有符合條件的股票。"]

    taxonomy_map = _load_taxonomy_cache_readonly()
    chunks: list[str] = []
    current = heading
    for idx, row in enumerate(alignment_signals.itertuples(index=False), start=1):
        signal_label = getattr(row, "signal", None)
        signal_part = f"｜{signal_label}" if signal_label else ""
        trend_label = getattr(row, "ma17_trend", None)

        vol_lots = _parse_optional_float(getattr(row, "vol_lots", None))
        vol_status = getattr(row, "vol_status", None)
        vol_tag = _compact_vol_tag(vol_status)
        vol_part = ""
        if vol_lots is not None:
            status_str = f" ({vol_tag})" if vol_tag else ""
            vol_part = f"｜量 {int(round(vol_lots)):,}張{status_str}"

        sub_lines: list[str] = []
        if trend_label and str(trend_label).strip() not in ("", "-", "nan"):
            sub_lines.append(f"   └ 17MA：{trend_label}")
        tax_line = _taxonomy_report_line(row.stock_id, taxonomy_map)
        if tax_line:
            sub_lines.append(tax_line)

        sub_block = ("\n" + "\n".join(sub_lines)) if sub_lines else ""
        line = (
            f"\n{idx}. {row.stock_id} {row.stock_name}{signal_part}"
            f"｜收盤 {float(row.close):,.2f}{vol_part}"
            f"{sub_block}"
        )
        if len(current) + len(line) > 1800:
            chunks.append(current)
            current = heading_lines[0] + "\n（續）"
            line = (
                f"\n{idx}. {row.stock_id} {row.stock_name}{signal_part}"
                f"｜收盤 {float(row.close):,.2f}{vol_part}"
                f"{sub_block}"
            )
        current += line

    footer = (
        "\n━━━━━━━━━━━━━━━━━━━━\n"
        "📌 完整均線數據已記錄於 Sheets「MA_Signal_Tracker」"
    )
    if len(current) + len(footer) <= 1950:
        current += footer
    chunks.append(current)
    return chunks


def _trim_reply_continuation(content: str, *, marker: str = "（續）", scan_lines: int = 50) -> str:
    """Trim repeated heading for continuation chunks.

    Some scheduled Discord reports format continuation chunks as "<heading>\n（續）\n...".
    When the chunk is posted as a reply to the first message (message_reference),
    the heading context is already visible, so we strip everything up to and
    including the marker line.
    """

    lines = content.splitlines()
    for idx, line in enumerate(lines[:scan_lines]):
        if line.strip() == marker:
            trimmed = "\n".join(lines[idx + 1 :]).lstrip("\n")
            return trimmed or content
    return content


def format_compact_alignment_notification(
    alignment_signals: pd.DataFrame,
    as_of: date | None = None,
    failed_count: int = 0,
    market_regime: Mapping[str, object] | None = None,
    *,
    max_preview: int = 15,
) -> list[str]:
    """精簡單則 19:00 均線掃描 Discord 通知（完整名單導流至戰情總部網頁）。"""
    from github_uploader import get_github_pages_base_url

    report_date = (as_of or _today_in_taipei()).isoformat()
    count = len(alignment_signals)
    regime_tag = _format_compact_regime_tag(market_regime)
    regime_part = f" ｜ 🚦 大盤：{regime_tag}" if regime_tag else ""
    portal_base = get_github_pages_base_url()

    lines: list[str] = []
    if portal_base:
        lines.append(f"🌐 [開啟今日量化戰情總部]({portal_base}/?date={report_date})")
    lines.append(f"📊 **【MA 均線排列初選快報】{report_date}**")
    lines.append(f"🎯 符合標的：**{count} 檔**{regime_part}")
    if failed_count:
        lines.append(f"⚠️ {failed_count} 檔資料抓取失敗（已略過）")

    if alignment_signals.empty:
        lines.append("今日沒有符合條件的股票。")
    else:
        for idx, row in enumerate(alignment_signals.head(max_preview).itertuples(index=False), start=1):
            sig = str(getattr(row, "signal", "") or "").strip()
            vol_lots = _parse_optional_float(getattr(row, "vol_lots", None))
            vol_tag = _compact_vol_tag(getattr(row, "vol_status", None))
            vol_part = f"｜量 {int(round(vol_lots)):,}張" + (f"({vol_tag})" if vol_tag else "") if vol_lots is not None else ""
            sig_part = f"｜{sig}" if sig else ""
            lines.append(f"{idx}. `{row.stock_id}` {row.stock_name} `{float(row.close):,.1f}`{sig_part}{vol_part}")
        if count > max_preview:
            lines.append(f"… 另有 {count - max_preview} 檔，完整清單請點上方戰情總部。")
        lines.append("⏳ 盤後 AI 深度財報與交易計畫將自動更新至總部網頁。")

    text = "\n".join(lines)
    return [text[:1950]]


def post_alignment_report_to_discord(
    alignment_signals: pd.DataFrame,
    channel_id: str,
    bot_token: str,
    as_of: date | None = None,
    failed_count: int = 0,
    market_regime: Mapping[str, object] | None = None,
    *,
    compact: bool = False,
) -> int:
    if not channel_id.isdigit():
        raise ValueError("STOCK_CHANNEL_ID 必須是 Discord 頻道 ID 數字。")
    if not bot_token.strip():
        raise ValueError("DISCORD_TOKEN (or BOT_TOKEN) is required to post the report.")

    if compact:
        messages = format_compact_alignment_notification(
            alignment_signals,
            as_of,
            failed_count=failed_count,
            market_regime=market_regime,
        )
    else:
        messages = format_alignment_report(
            alignment_signals,
            as_of,
            failed_count=failed_count,
            market_regime=market_regime,
        )
    sent_count = 0
    first_message_id: str | None = None
    for index, content in enumerate(messages):
        content_to_send = content
        if index > 0 and first_message_id:
            content_to_send = _trim_reply_continuation(content)

        payload_dict: dict[str, Any] = {
            "content": content_to_send,
            "flags": 4,
        }
        if index > 0 and first_message_id:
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
                "User-Agent": "DiscordService (FinMind stock scanner)",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                if response.status not in (200, 201):
                    raise RuntimeError(
                        f"Discord returned unexpected HTTP status {response.status}."
                    )
                resp_body = response.read()
                if isinstance(resp_body, bytes):
                    resp_text = resp_body.decode("utf-8", errors="replace")
                elif isinstance(resp_body, str):
                    resp_text = resp_body
                else:
                    resp_text = ""
                try:
                    resp_data = json.loads(resp_text) if resp_text else {}
                    if index == 0 and isinstance(resp_data, dict) and resp_data.get("id"):
                        first_message_id = str(resp_data["id"])
                except Exception:
                    pass
        except HTTPError as error:
            response_body = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Discord rejected the report (HTTP {error.code}): {response_body}"
            ) from error
        except URLError as error:
            raise RuntimeError(f"Failed to reach Discord: {error.reason}") from error
        sent_count += 1
        if index + 1 < len(messages):
            time.sleep(DISCORD_POST_PAUSE_SECONDS)
    return sent_count


def format_rebound_report(
    rebound_signals: pd.DataFrame,
    as_of: date | None = None,
    failed_count: int = 0,
    market_regime: Mapping[str, object] | None = None,
    ai_executed: bool = False,
) -> list[str]:
    """格式化型態 A（高點急跌回踩長均線反彈）Discord 快報（手機/LINE 雙行卡片版）。"""
    from github_uploader import get_github_pages_base_url

    report_date = (as_of or _today_in_taipei()).isoformat()
    count = len(rebound_signals)
    regime_tag = _format_compact_regime_tag(market_regime)
    regime_part = f" ｜ 🚦 大盤：{regime_tag}" if regime_tag else ""
    portal_base = get_github_pages_base_url()
    heading_lines = []
    if portal_base:
        heading_lines.append(f"🌐 [開啟今日量化戰情總部]({portal_base}/?date={report_date})")
    heading_lines.extend(
        [
            f"🪃【型態 A：高點回跌回踩長均線反彈清單】{report_date}",
            f"🎯 符合標的：{count} 檔{regime_part}",
        ]
    )
    regime_note = _format_compact_regime_note(market_regime, mode="rebound")
    if regime_note:
        heading_lines.append(regime_note)
    if failed_count:
        heading_lines.append(f"⚠️ 有 {failed_count} 檔股票分析過程發生異常。")
    heading_lines.append("━━━━━━━━━━━━━━━━━━━━")
    heading = "\n".join(heading_lines)

    if rebound_signals.empty:
        return [heading + "\n今日沒有符合型態 A 反彈條件的股票。"]

    taxonomy_map = _load_taxonomy_cache_readonly()
    chunks: list[str] = []
    current = heading
    has_subtype_col = "rebound_subtype" in rebound_signals.columns
    if has_subtype_col:
        r1_df = rebound_signals[rebound_signals["rebound_subtype"] == "REBOUND_TOUCH_HOLD"]
        r2_df = rebound_signals[rebound_signals["rebound_subtype"] == "W_BOTTOM_PULLBACK_SETUP"]
        other_df = rebound_signals[
            ~rebound_signals["rebound_subtype"].isin(["REBOUND_TOUCH_HOLD", "W_BOTTOM_PULLBACK_SETUP"])
        ]
        sections: list[tuple[str, pd.DataFrame]] = []
        if not r1_df.empty:
            sections.append((f"\n🎯 **【R1 當下觸線止穩 — {len(r1_df)} 檔】**", r1_df))
        if not r2_df.empty:
            sections.append((f"\n⏳ **【R2 W底右腳預掛（待拉回）— {len(r2_df)} 檔】**", r2_df))
        if not other_df.empty:
            sections.append(("", other_df))
    else:
        sections = [("", rebound_signals)]

    idx = 0
    for sec_header, sec_df in sections:
        if sec_header:
            if len(current) + len(sec_header) > 1800:
                chunks.append(current)
                current = heading_lines[0] + "\n（續）"
            current += sec_header
        for row in sec_df.itertuples(index=False):
            idx += 1
            ind_short = _compact_industry(getattr(row, "industry_category", ""))
            ind_part = f"（{ind_short}）" if ind_short else ""
            vol_lots = _parse_optional_float(getattr(row, "vol_lots", None))
            vol_status = getattr(row, "vol_status", "-")
            vol_tag = _compact_vol_tag(vol_status)
            if vol_lots is not None:
                tag_str = f" ({vol_tag})" if vol_tag else ""
                vol_str = f" ｜ 量 {int(round(vol_lots)):,}張{tag_str}"
            else:
                vol_str = ""

            subtype_raw = str(getattr(row, "rebound_subtype", "") or "").strip()
            subtype_badge = (
                " [R2 W底右腳預掛]"
                if subtype_raw == "W_BOTTOM_PULLBACK_SETUP"
                else (" [R1 觸線止穩]" if subtype_raw == "REBOUND_TOUCH_HOLD" else "")
            )
            rm_close = _parse_optional_float(getattr(row, "room_from_close_pct", None))
            rm_sup = _parse_optional_float(getattr(row, "room_from_support_pct", None))
            if subtype_raw == "W_BOTTOM_PULLBACK_SETUP" and rm_close is not None and rm_sup is not None:
                room_str = f"距 17MA 現價 {rm_close:+.1f}%／支撐 {rm_sup:+.1f}%"
            else:
                room_str = f"距 17MA +{float(row.potential_return_pct):.1f}%"
            sub_lines = [
                f"   └ 踩 {row.support_ma} ({float(row.support_gap_pct):+.1f}%){subtype_badge}"
                f" ｜ {room_str}{vol_str}"
            ]
            b_low = _parse_optional_float(getattr(row, "ideal_buy_zone_low", None))
            b_high = _parse_optional_float(getattr(row, "ideal_buy_zone_high", None))
            h_sl = _parse_optional_float(getattr(row, "hard_stop_loss", None))
            tp1_v = _parse_optional_float(getattr(row, "tp1_price", None))
            rr_v = _parse_optional_float(getattr(row, "deterministic_rr_ratio", None))
            if b_low is not None and b_high is not None and h_sl is not None and tp1_v is not None:
                rr_str = f" (RR {rr_v:.2f})" if rr_v is not None else ""
                sub_lines.append(
                    f"   └ 🎯 預掛 {b_low:.2f}~{b_high:.2f} ｜ 🛡️ 硬停損 {h_sl:.2f} ｜ TP1 {tp1_v:.2f}{rr_str}"
                )
            tax_line = _taxonomy_report_line(row.stock_id, taxonomy_map)
            if tax_line:
                sub_lines.append(tax_line)
            sub_block = "\n".join(sub_lines)
            line = (
                f"\n{idx}. {row.stock_id} {row.stock_name}{ind_part}"
                f"｜收盤 {float(row.close):,.2f}｜強度 {float(row.close_strength):.2f}\n"
                f"{sub_block}"
            )
            if len(current) + len(line) > 1800:
                chunks.append(current)
                current = heading_lines[0] + "\n（續）"
            current += line

    if not ai_executed and count > 0:
        footer = (
            "\n━━━━━━━━━━━━━━━━━━━━\n"
            "📌 詳細篩選條件已記錄於 Sheets「Rebound_Watchlist」"
        )
        if len(current) + len(footer) <= 1950:
            current += footer
    chunks.append(current)
    return chunks


def format_compact_rebound_notification(
    rebound_signals: pd.DataFrame,
    as_of: date | None = None,
    failed_count: int = 0,
    market_regime: Mapping[str, object] | None = None,
    ai_executed: bool = False,
    *,
    max_preview: int = 12,
) -> list[str]:
    """精簡單則 22:00 型態 A 反彈掃描 Discord 通知（完整名單導流至戰情總部網頁）。"""
    from github_uploader import get_github_pages_base_url

    report_date = (as_of or _today_in_taipei()).isoformat()
    count = len(rebound_signals)
    regime_tag = _format_compact_regime_tag(market_regime)
    regime_part = f" ｜ 🚦 大盤：{regime_tag}" if regime_tag else ""
    portal_base = get_github_pages_base_url()

    lines: list[str] = []
    if portal_base:
        lines.append(f"🌐 [開啟今日量化戰情總部]({portal_base}/?date={report_date})")
    lines.append(f"🪃 **【型態 A：長均線反彈快報】{report_date}**")
    lines.append(f"🎯 符合標的：**{count} 檔**{regime_part}")
    if failed_count:
        lines.append(f"⚠️ {failed_count} 檔分析過程異常（已略過）")

    if rebound_signals.empty:
        lines.append("今日沒有符合型態 A 反彈條件的股票。")
    else:
        for idx, row in enumerate(rebound_signals.head(max_preview).itertuples(index=False), start=1):
            sup_ma = getattr(row, "support_ma", "") or ""
            subtype_raw = str(getattr(row, "rebound_subtype", "") or "").strip()
            tag = "[R1]" if subtype_raw == "REBOUND_TOUCH_HOLD" else ("[R2預掛]" if subtype_raw == "W_BOTTOM_PULLBACK_SETUP" else "")
            drop_pct = _parse_optional_float(getattr(row, "drop_pct", None))
            rr_v = _parse_optional_float(getattr(row, "deterministic_rr_ratio", None))
            drop_part = f"｜跌 -{drop_pct:.1f}%" if drop_pct is not None else ""
            sup_part = f"｜踩 {sup_ma}" if sup_ma else ""
            rr_part = f"｜RR {rr_v:.2f}" if rr_v is not None else ""
            tag_part = f" {tag}" if tag else ""
            lines.append(f"{idx}. `{row.stock_id}` {row.stock_name}{tag_part} `{float(row.close):,.1f}`{drop_part}{sup_part}{rr_part}")
        if count > max_preview:
            lines.append(f"… 另有 {count - max_preview} 檔，完整清單請點上方戰情總部。")
        if ai_executed:
            lines.append("✅ 已完成 AI 深度診斷與三階低接布局（詳見總部網頁與 AI 嚴選快報）。")

    text = "\n".join(lines)
    return [text[:1950]]


def post_rebound_report_to_discord(
    rebound_signals: pd.DataFrame,
    channel_id: str,
    bot_token: str,
    as_of: date | None = None,
    failed_count: int = 0,
    market_regime: Mapping[str, object] | None = None,
    ai_executed: bool = False,
    *,
    compact: bool = False,
) -> int:
    if not channel_id.isdigit():
        raise ValueError("STOCK_CHANNEL_ID 必須是 Discord 頻道 ID 數字。")
    if not bot_token.strip():
        raise ValueError("DISCORD_TOKEN (or BOT_TOKEN) is required to post the report.")

    if compact:
        messages = format_compact_rebound_notification(
            rebound_signals,
            as_of=as_of,
            failed_count=failed_count,
            market_regime=market_regime,
            ai_executed=ai_executed,
        )
    else:
        messages = format_rebound_report(
            rebound_signals,
            as_of=as_of,
            failed_count=failed_count,
            market_regime=market_regime,
            ai_executed=ai_executed,
        )
    sent_count = 0
    first_message_id: str | None = None
    for index, content in enumerate(messages):
        content_to_send = content
        if index > 0 and first_message_id:
            content_to_send = _trim_reply_continuation(content)

        payload_dict: dict[str, Any] = {
            "content": content_to_send,
            "flags": 4,
        }
        if index > 0 and first_message_id:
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
                "User-Agent": "DiscordService (FinMind rebound scanner)",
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
                    if index == 0 and isinstance(resp_data, dict) and resp_data.get("id"):
                        first_message_id = str(resp_data["id"])
                except Exception:
                    pass
        except HTTPError as error:
            response_body = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Discord rejected the report (HTTP {error.code}): {response_body}") from error
        except URLError as error:
            raise RuntimeError(f"Failed to reach Discord: {error.reason}") from error
        sent_count += 1
        if index + 1 < len(messages):
            time.sleep(DISCORD_POST_PAUSE_SECONDS)
    return sent_count


def _gspread_call_with_retry(func, *args, **kwargs):
    """包裝 gspread API 呼叫，遇到 429 / 5xx 自動指數退避重試。"""
    max_retries = 4
    for attempt in range(max_retries):
        try:
            return func(*args, **kwargs)
        except APIError as error:
            status = getattr(getattr(error, "response", None), "status_code", None)
            if status in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                wait_sec = (2 ** attempt) * 2.0 + 1.0
                logger.warning(
                    "Google Sheets API %s rate-limited, retrying in %.1fs (%d/%d)...",
                    status,
                    wait_sec,
                    attempt + 1,
                    max_retries,
                )
                time.sleep(wait_sec)
            else:
                raise


def _parse_optional_float(value: object) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return None if pd.isna(value) else float(value)
    text = str(value).replace("%", "").replace(",", "").strip()
    if not text or text == "-":
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _normalize_existing_tracker_record(raw: Mapping[str, object]) -> dict[str, object]:
    """相容中英文欄位名稱，統一正規化為 SIGNAL_TRACKER_HEADERS 結構。"""
    scan_date = str(raw.get("執行日期") or raw.get("scan_date") or raw.get("date") or "").strip()
    data_date = str(raw.get("K線日期") or raw.get("date") or scan_date).strip()
    market = str(raw.get("市場別") or raw.get("market") or "").strip()
    industry = str(raw.get("產業類別") or raw.get("industry_category") or "").strip()
    stock_id = str(raw.get("股票代號") or raw.get("stock_id") or "").strip()
    stock_name = str(raw.get("股票名稱") or raw.get("stock_name") or "").strip()
    is_new = str(raw.get("當日新進") or raw.get("is_new_stock") or "").strip()
    streak_raw = raw.get("連續天數") if "連續天數" in raw else raw.get("streak_days", 0)
    try:
        streak_days = int(float(str(streak_raw).strip() or "0"))
    except ValueError:
        streak_days = 0
    daily_status = str(raw.get("每日執行狀況") or raw.get("daily_status") or "").strip()
    signal = str(raw.get("訊號類型") or raw.get("signal") or "").strip()
    ma17_trend = str(raw.get("17MA近期走勢") or raw.get("ma17_trend") or "-").strip()

    vol_lots = _parse_optional_float(
        raw.get("成交量(張)") if "成交量(張)" in raw else raw.get("vol_lots")
    )
    vol_ma5 = _parse_optional_float(
        raw.get("5日均量(張)") if "5日均量(張)" in raw else raw.get("vol_ma5_lots")
    )
    vol_ma20 = _parse_optional_float(
        raw.get("20日均量(張)") if "20日均量(張)" in raw else raw.get("vol_ma20_lots")
    )
    vol_status = str(
        raw.get("量能狀態(量比)")
        or raw.get("vol_status")
        or (describe_volume_status(vol_lots, vol_ma5, vol_ma20) if vol_lots is not None else "-")
    ).strip()

    close_val = _parse_optional_float(raw.get("收盤價") if "收盤價" in raw else raw.get("close"))
    ma3_val = _parse_optional_float(raw.get("3MA") if "3MA" in raw else raw.get("MA3"))
    ma17_val = _parse_optional_float(raw.get("17MA") if "17MA" in raw else raw.get("MA17"))
    ma45_val = _parse_optional_float(raw.get("45MA") if "45MA" in raw else raw.get("MA45"))
    ma117_val = _parse_optional_float(raw.get("117MA") if "117MA" in raw else raw.get("MA117"))
    ma189_val = _parse_optional_float(raw.get("189MA") if "189MA" in raw else raw.get("MA189"))
    gap_val = _parse_optional_float(
        raw.get("17與45MA差距(%)")
        if "17與45MA差距(%)" in raw
        else raw.get("gap_percent")
    )
    alignment = str(
        raw.get("均線排列檢核")
        or raw.get("ma_alignment")
        or ("3MA >= 各線 & 45MA > 117MA > 189MA ✓" if stock_id and stock_id != "-" else "-")
    ).strip()
    updated_at = str(raw.get("更新時間") or raw.get("updated_at") or "").strip()

    return {
        "執行日期": scan_date,
        "K線日期": data_date,
        "市場別": market,
        "產業類別": industry,
        "股票代號": stock_id,
        "股票名稱": stock_name,
        "當日新進": is_new,
        "連續天數": streak_days,
        "每日執行狀況": daily_status,
        "訊號類型": signal,
        "17MA近期走勢": ma17_trend,
        "成交量(張)": "" if vol_lots is None else int(round(vol_lots)),
        "5日均量(張)": "" if vol_ma5 is None else int(round(vol_ma5)),
        "20日均量(張)": "" if vol_ma20 is None else int(round(vol_ma20)),
        "量能狀態(量比)": vol_status,
        "收盤價": "" if close_val is None else round(close_val, 2),
        "3MA": "" if ma3_val is None else round(ma3_val, 2),
        "17MA": "" if ma17_val is None else round(ma17_val, 2),
        "45MA": "" if ma45_val is None else round(ma45_val, 2),
        "117MA": "" if ma117_val is None else round(ma117_val, 2),
        "189MA": "" if ma189_val is None else round(ma189_val, 2),
        "17與45MA差距(%)": "" if gap_val is None else round(gap_val, 2),
        "均線排列檢核": alignment,
        "更新時間": updated_at,
    }


def build_signal_tracker_rows(
    signals_df: pd.DataFrame,
    existing_records: list[Mapping[str, object]] | None = None,
    as_of: date | None = None,
    updated_at: str | None = None,
    replace_date: bool = True,
) -> list[dict[str, object]]:
    """將當日均線排列清單資料與歷史紀錄比對，標註『當日新進』、『連續天數』與『每日執行狀況』。"""
    scan_date_str = (as_of or _today_in_taipei()).isoformat()
    now_str = updated_at or datetime.now(TAIPEI_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")

    normalized_existing = [
        _normalize_existing_tracker_record(rec)
        for rec in (existing_records or [])
        if str(rec.get("執行日期") or rec.get("scan_date") or rec.get("date") or "").strip()
    ]

    prior_records = [
        rec for rec in normalized_existing if rec["執行日期"] != scan_date_str
    ]
    same_day_records = [
        rec
        for rec in normalized_existing
        if rec["執行日期"] == scan_date_str and rec["股票代號"] not in ("", "-")
    ]

    # 建立先前的日期 -> 股票代號索引（僅納入早於 scan_date_str 的有效股票紀錄）
    history_by_date: dict[str, dict[str, dict[str, object]]] = {}
    for rec in prior_records:
        rec_date = str(rec["執行日期"])
        rec_sid = str(rec["股票代號"])
        if rec_date < scan_date_str and rec_sid and rec_sid != "-":
            history_by_date.setdefault(rec_date, {})[rec_sid] = rec

    prev_dates_desc = sorted(history_by_date.keys(), reverse=True)
    latest_prev_map = history_by_date[prev_dates_desc[0]] if prev_dates_desc else {}

    # 若為單一市場/產業掃描 (replace_date=False)，保留同日其他市場/產業已寫入的股票並以新結果覆寫同股
    working_df = signals_df.copy() if signals_df is not None else pd.DataFrame()
    if not replace_date and same_day_records:
        new_ids = (
            set(working_df["stock_id"].astype(str).str.strip())
            if not working_df.empty and "stock_id" in working_df.columns
            else set()
        )
        retained_rows = []
        for rec in same_day_records:
            if str(rec["股票代號"]) not in new_ids:
                retained_rows.append(
                    {
                        "market": rec["市場別"],
                        "industry_category": rec["產業類別"],
                        "stock_id": rec["股票代號"],
                        "stock_name": rec["股票名稱"],
                        "date": rec["K線日期"],
                        "close": rec["收盤價"],
                        "MA3": rec["3MA"],
                        "MA17": rec["17MA"],
                        "MA45": rec["45MA"],
                        "MA117": rec["117MA"],
                        "MA189": rec["189MA"],
                        "gap_percent": rec["17與45MA差距(%)"],
                        "signal": rec["訊號類型"],
                        "ma17_trend": rec["17MA近期走勢"],
                        "vol_lots": rec.get("成交量(張)", ""),
                        "vol_ma5_lots": rec.get("5日均量(張)", ""),
                        "vol_ma20_lots": rec.get("20日均量(張)", ""),
                        "vol_status": rec.get("量能狀態(量比)", "-"),
                    }
                )
        if retained_rows:
            retained_df = pd.DataFrame(retained_rows)
            working_df = (
                pd.concat([retained_df, working_df], ignore_index=True)
                if not working_df.empty
                else retained_df
            )

    today_rows: list[dict[str, object]] = []
    if not working_df.empty:
        working_df = working_df.drop_duplicates(subset=["stock_id"], keep="last")
        for _, row in working_df.iterrows():
            stock_id = str(row.get("stock_id", "")).strip()
            if not stock_id or stock_id == "-":
                continue
            stock_name = str(row.get("stock_name", "")).strip()
            market = str(row.get("market", "")).strip()
            industry = str(row.get("industry_category", "")).strip()
            data_date = str(row.get("date", scan_date_str)).strip()
            signal = str(row.get("signal", "")).strip()
            ma17_trend = str(row.get("ma17_trend", "") or "-").strip()

            vol_lots_raw = _parse_optional_float(
                row.get("vol_lots") if "vol_lots" in row else row.get("成交量(張)")
            )
            vol_ma5_raw = _parse_optional_float(
                row.get("vol_ma5_lots") if "vol_ma5_lots" in row else row.get("5日均量(張)")
            )
            vol_ma20_raw = _parse_optional_float(
                row.get("vol_ma20_lots") if "vol_ma20_lots" in row else row.get("20日均量(張)")
            )
            vol_lots_val: object = "" if vol_lots_raw is None else int(round(vol_lots_raw))
            vol_ma5_val: object = "" if vol_ma5_raw is None else int(round(vol_ma5_raw))
            vol_ma20_val: object = "" if vol_ma20_raw is None else int(round(vol_ma20_raw))
            vol_status_raw = str(row.get("vol_status") or row.get("量能狀態(量比)") or "").strip()
            if not vol_status_raw or vol_status_raw in ("-", "nan"):
                vol_status_val = describe_volume_status(vol_lots_raw, vol_ma5_raw, vol_ma20_raw)
            else:
                vol_status_val = vol_status_raw

            close_val = round(float(row["close"]), 2)
            ma3_raw = _parse_optional_float(row.get("MA3"))
            ma3_val = "" if ma3_raw is None else round(ma3_raw, 2)
            ma17_val = round(float(row["MA17"]), 2)
            ma45_val = round(float(row["MA45"]), 2)
            ma117_val = round(float(row["MA117"]), 2)
            ma189_val = round(float(row["MA189"]), 2)
            gap_val = round(float(row["gap_percent"]), 2)

            streak = 1
            for prev_d in prev_dates_desc:
                if stock_id in history_by_date[prev_d]:
                    streak += 1
                else:
                    break

            is_new = stock_id not in latest_prev_map
            if is_new:
                is_new_label = "🆕 是（新進榜）"
                daily_status = f"🆕 當日新產生｜{signal}（差距 {gap_val:.2f}%）"
            else:
                is_new_label = "🔄 否（持續符合）"
                prev_rec = latest_prev_map[stock_id]
                prev_signal = str(prev_rec.get("訊號類型", "")).strip()
                prev_gap = _parse_optional_float(prev_rec.get("17與45MA差距(%)"))
                if prev_signal and prev_signal != signal:
                    if "剛金叉" in signal or signal == "已超過":
                        daily_status = (
                            f"🔥 轉強突破（{prev_signal} ➔ {signal}｜連 {streak} 日｜差距 {gap_val:.2f}%）"
                        )
                    else:
                        daily_status = (
                            f"⚠️ 均線拉回（{prev_signal} ➔ {signal}｜連 {streak} 日｜差距 {gap_val:.2f}%）"
                        )
                elif prev_gap is not None:
                    daily_status = (
                        f"🔄 持續符合（連 {streak} 日｜前次 {prev_gap:.2f}% ➔ 本次 {gap_val:.2f}%）"
                    )
                else:
                    daily_status = f"🔄 持續符合（連 {streak} 日｜本次差距 {gap_val:.2f}%）"

            today_rows.append(
                {
                    "執行日期": scan_date_str,
                    "K線日期": data_date,
                    "市場別": market,
                    "產業類別": industry,
                    "股票代號": stock_id,
                    "股票名稱": stock_name,
                    "當日新進": is_new_label,
                    "連續天數": streak,
                    "每日執行狀況": daily_status,
                    "訊號類型": signal,
                    "17MA近期走勢": ma17_trend,
                    "成交量(張)": vol_lots_val,
                    "5日均量(張)": vol_ma5_val,
                    "20日均量(張)": vol_ma20_val,
                    "量能狀態(量比)": vol_status_val,
                    "收盤價": close_val,
                    "3MA": ma3_val,
                    "17MA": ma17_val,
                    "45MA": ma45_val,
                    "117MA": ma117_val,
                    "189MA": ma189_val,
                    "17與45MA差距(%)": gap_val,
                    "均線排列檢核": "3MA >= 各線 & 45MA > 117MA > 189MA ✓",
                    "更新時間": now_str,
                }
            )
    else:
        today_rows.append(
            {
                "執行日期": scan_date_str,
                "K線日期": scan_date_str,
                "市場別": "-",
                "產業類別": "-",
                "股票代號": "-",
                "股票名稱": "（今日無符合條件股票）",
                "當日新進": "-",
                "連續天數": 0,
                "每日執行狀況": "✅ 每日掃描執行完成，今日無符合條件之個股",
                "訊號類型": "-",
                "17MA近期走勢": "-",
                "成交量(張)": "",
                "5日均量(張)": "",
                "20日均量(張)": "",
                "量能狀態(量比)": "-",
                "收盤價": "",
                "3MA": "",
                "17MA": "",
                "45MA": "",
                "117MA": "",
                "189MA": "",
                "17與45MA差距(%)": "",
                "均線排列檢核": "-",
                "更新時間": now_str,
            }
        )

    all_records = today_rows + prior_records

    def _sort_key(rec: dict[str, object]) -> tuple[object, ...]:
        # 日期由新到舊排序（負整數轉換 YYYYMMDD）
        date_str = str(rec.get("執行日期", ""))
        try:
            date_num = -int(date_str.replace("-", ""))
        except ValueError:
            date_num = 0
        is_new_rank = (
            0
            if "🆕" in str(rec.get("當日新進", ""))
            else (2 if str(rec.get("股票代號", "")) == "-" else 1)
        )
        is_golden = "剛金叉" in str(rec.get("訊號類型", "")) or str(rec.get("訊號類型", "")) == "已超過"
        signal_rank = 0 if is_golden else 1
        gap_num = _parse_optional_float(rec.get("17與45MA差距(%)"))
        return (
            date_num,
            is_new_rank,
            signal_rank,
            999.0 if gap_num is None else gap_num,
            str(rec.get("股票代號", "")),
        )

    all_records.sort(key=_sort_key)
    return all_records


def _ensure_tracker_signal_columns(frame: pd.DataFrame) -> pd.DataFrame:
    """Ensure tracker-required columns exist when feeding alignment_signals into tracker logic."""
    if frame is None:
        return pd.DataFrame()
    df = frame.copy()
    if "stock_id" in df.columns:
        df["stock_id"] = df["stock_id"].astype(str).str.strip()
    if "gap_percent" not in df.columns and "MA17_MA45_gap_percent" in df.columns:
        df["gap_percent"] = df["MA17_MA45_gap_percent"]
    for col, default in (
        ("MA3", ""),
        ("ma17_trend", "-"),
        ("vol_lots", ""),
        ("vol_ma5_lots", ""),
        ("vol_ma20_lots", ""),
        ("vol_status", "-"),
    ):
        if col not in df.columns:
            df[col] = default
    return df


def _load_local_prior_signals(
    daily_directory: Path | None, before_date: date
) -> list[dict[str, object]]:
    """若工作表尚無歷史資料，從本地 daily/*_alignment_signals.csv 載入符合新均線邏輯的歷史訊號以銜接連續天數。"""
    if daily_directory is None or not daily_directory.is_dir():
        return []

    pattern = re.compile(r"^(\d{4}-\d{2}-\d{2})_alignment_signals\.csv$")
    matched_files: list[tuple[date, Path]] = []
    for path in daily_directory.iterdir():
        m = pattern.fullmatch(path.name)
        if not m or not path.is_file():
            continue
        file_date = date.fromisoformat(m.group(1))
        if file_date < before_date:
            matched_files.append((file_date, path))

    matched_files.sort(key=lambda item: item[0])
    seeded_records: list[dict[str, object]] = []
    for file_date, csv_path in matched_files:
        try:
            df = pd.read_csv(csv_path, dtype={"stock_id": str})
        except Exception:
            continue
        df = _ensure_tracker_signal_columns(df)
        if not df.empty:
            for col in ("MA3", "MA17", "MA45", "MA117", "MA189"):
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce")
            df = df.dropna(subset=["MA17", "MA45", "MA117", "MA189"])
            df = df.loc[(df["MA45"] > df["MA117"]) & (df["MA117"] > df["MA189"])].copy()
            if "MA3" in df.columns and df["MA3"].notna().any():
                df = df.loc[
                    df["MA3"] >= df[["MA17", "MA45", "MA117", "MA189"]].max(axis=1)
                ].copy()
        seeded_records = build_signal_tracker_rows(
            df,
            existing_records=seeded_records,
            as_of=file_date,
            updated_at=f"{file_date.isoformat()} 00:00:00",
            replace_date=True,
        )
    return seeded_records


def _format_signal_tracker_worksheet(
    spreadsheet: gspread.Spreadsheet,
    worksheet: gspread.Worksheet,
    records: list[dict[str, object]],
) -> None:
    """為 MA_Signal_Tracker 套用凍結表頭、自動篩選、欄寬、數值格式與當日新進醒目底色。"""
    sheet_id = worksheet.id
    num_cols = len(SIGNAL_TRACKER_HEADERS)
    total_rows = max(len(records) + 1, 2)

    column_widths = [
        105,  # 0: 執行日期
        105,  # 1: K線日期
        75,   # 2: 市場別
        130,  # 3: 產業類別
        85,   # 4: 股票代號
        105,  # 5: 股票名稱
        135,  # 6: 當日新進
        85,   # 7: 連續天數
        320,  # 8: 每日執行狀況
        145,  # 9: 訊號類型
        215,  # 10: 17MA近期走勢
        105,  # 11: 成交量(張)
        105,  # 12: 5日均量(張)
        105,  # 13: 20日均量(張)
        210,  # 14: 量能狀態(量比)
        95,   # 15: 收盤價
        95,   # 16: 3MA
        95,   # 17: 17MA
        95,   # 18: 45MA
        95,   # 19: 117MA
        95,   # 20: 189MA
        130,  # 21: 17與45MA差距(%)
        225,  # 22: 均線排列檢核
        155,  # 23: 更新時間
    ]

    requests_payload: list[dict[str, object]] = [
        # 1. 凍結第一列 (表頭)
        {
            "updateSheetProperties": {
                "properties": {
                    "sheetId": sheet_id,
                    "gridProperties": {"frozenRowCount": 1},
                },
                "fields": "gridProperties.frozenRowCount",
            }
        },
        # 2. 啟用表頭篩選器
        {
            "setBasicFilter": {
                "filter": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 0,
                        "endRowIndex": total_rows,
                        "startColumnIndex": 0,
                        "endColumnIndex": num_cols,
                    }
                }
            }
        },
        # 3. 表頭深海藍底白字粗體置中
        {
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 0,
                    "endRowIndex": 1,
                    "startColumnIndex": 0,
                    "endColumnIndex": num_cols,
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {"red": 0.12, "green": 0.31, "blue": 0.47},
                        "horizontalAlignment": "CENTER",
                        "verticalAlignment": "MIDDLE",
                        "textFormat": {
                            "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
                            "bold": True,
                            "fontSize": 10,
                        },
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,horizontalAlignment,verticalAlignment,textFormat)",
            }
        },
        # 4. 清除資料列預設背景色並設定垂直置中與字體大小
        {
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 1,
                    "endRowIndex": total_rows,
                    "startColumnIndex": 0,
                    "endColumnIndex": num_cols,
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
                        "verticalAlignment": "MIDDLE",
                        "textFormat": {
                            "foregroundColor": {"red": 0.15, "green": 0.15, "blue": 0.15},
                            "bold": False,
                            "fontSize": 10,
                        },
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,verticalAlignment,textFormat)",
            }
        },
        # 5. 成交量與均量欄位 (index 11..14) 整數千分位 #,##0
        {
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 1,
                    "endRowIndex": total_rows,
                    "startColumnIndex": 11,
                    "endColumnIndex": 14,
                },
                "cell": {
                    "userEnteredFormat": {
                        "numberFormat": {"type": "NUMBER", "pattern": "#,##0"},
                        "horizontalAlignment": "RIGHT",
                    }
                },
                "fields": "userEnteredFormat(numberFormat,horizontalAlignment)",
            }
        },
        # 6. 收盤價與各均線欄位 (index 15..21) 數值格式 #,##0.00
        {
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 1,
                    "endRowIndex": total_rows,
                    "startColumnIndex": 15,
                    "endColumnIndex": 21,
                },
                "cell": {
                    "userEnteredFormat": {
                        "numberFormat": {"type": "NUMBER", "pattern": "#,##0.00"},
                        "horizontalAlignment": "RIGHT",
                    }
                },
                "fields": "userEnteredFormat(numberFormat,horizontalAlignment)",
            }
        },
        # 7. 差距百分比欄位 (index 21..22) 數值格式 0.00
        {
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 1,
                    "endRowIndex": total_rows,
                    "startColumnIndex": 21,
                    "endColumnIndex": 22,
                },
                "cell": {
                    "userEnteredFormat": {
                        "numberFormat": {"type": "NUMBER", "pattern": "0.00"},
                        "horizontalAlignment": "RIGHT",
                    }
                },
                "fields": "userEnteredFormat(numberFormat,horizontalAlignment)",
            }
        },
    ]

    # 設定各欄寬度
    for col_idx, px in enumerate(column_widths[:num_cols]):
        requests_payload.append(
            {
                "updateDimensionProperties": {
                    "range": {
                        "sheetId": sheet_id,
                        "dimension": "COLUMNS",
                        "startIndex": col_idx,
                        "endIndex": col_idx + 1,
                    },
                    "properties": {"pixelSize": px},
                    "fields": "pixelSize",
                }
            }
        )

    # 依每列狀態套用醒目視覺標記（當日新進整列淺綠底＋綠字粗體；已超過暖橘底；接近淺藍底；放量點火亮橘紅字）
    for idx, rec in enumerate(records, start=1):
        is_new_str = str(rec.get("當日新進", ""))
        signal_str = str(rec.get("訊號類型", ""))
        vol_status_str = str(rec.get("量能狀態(量比)", ""))
        if "🆕" in is_new_str:
            # 整列柔和薄荷綠底色，一眼看出是當日新產生的股票
            requests_payload.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": sheet_id,
                            "startRowIndex": idx,
                            "endRowIndex": idx + 1,
                            "startColumnIndex": 0,
                            "endColumnIndex": num_cols,
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "backgroundColor": {"red": 0.91, "green": 0.97, "blue": 0.92},
                            }
                        },
                        "fields": "userEnteredFormat.backgroundColor",
                    }
                }
            )
            # 當日新進欄位加粗深綠字
            requests_payload.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": sheet_id,
                            "startRowIndex": idx,
                            "endRowIndex": idx + 1,
                            "startColumnIndex": 6,
                            "endColumnIndex": 7,
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "backgroundColor": {"red": 0.80, "green": 0.94, "blue": 0.83},
                                "horizontalAlignment": "CENTER",
                                "textFormat": {
                                    "foregroundColor": {"red": 0.08, "green": 0.45, "blue": 0.20},
                                    "bold": True,
                                },
                            }
                        },
                        "fields": "userEnteredFormat(backgroundColor,horizontalAlignment,textFormat)",
                    }
                }
            )
        if "剛金叉" in signal_str or signal_str == "已超過":
            requests_payload.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": sheet_id,
                            "startRowIndex": idx,
                            "endRowIndex": idx + 1,
                            "startColumnIndex": 9,
                            "endColumnIndex": 10,
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "backgroundColor": {"red": 1.0, "green": 0.91, "blue": 0.84},
                                "horizontalAlignment": "CENTER",
                                "textFormat": {
                                    "foregroundColor": {"red": 0.72, "green": 0.25, "blue": 0.05},
                                    "bold": True,
                                },
                            }
                        },
                        "fields": "userEnteredFormat(backgroundColor,horizontalAlignment,textFormat)",
                    }
                }
            )
        elif "即將金叉" in signal_str or "接近" in signal_str:
            requests_payload.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": sheet_id,
                            "startRowIndex": idx,
                            "endRowIndex": idx + 1,
                            "startColumnIndex": 9,
                            "endColumnIndex": 10,
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "backgroundColor": {"red": 0.88, "green": 0.94, "blue": 1.0},
                                "horizontalAlignment": "CENTER",
                                "textFormat": {
                                    "foregroundColor": {"red": 0.10, "green": 0.36, "blue": 0.68},
                                    "bold": True,
                                },
                            }
                        },
                        "fields": "userEnteredFormat(backgroundColor,horizontalAlignment,textFormat)",
                    }
                }
            )
        if "🔥" in vol_status_str or "📈" in vol_status_str:
            requests_payload.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": sheet_id,
                            "startRowIndex": idx,
                            "endRowIndex": idx + 1,
                            "startColumnIndex": 14,
                            "endColumnIndex": 15,
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "textFormat": {
                                    "foregroundColor": {"red": 0.80, "green": 0.22, "blue": 0.08},
                                    "bold": True,
                                },
                            }
                        },
                        "fields": "userEnteredFormat.textFormat",
                    }
                }
            )
        elif "低量冷門" in vol_status_str:
            requests_payload.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": sheet_id,
                            "startRowIndex": idx,
                            "endRowIndex": idx + 1,
                            "startColumnIndex": 14,
                            "endColumnIndex": 15,
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "textFormat": {
                                    "foregroundColor": {"red": 0.55, "green": 0.55, "blue": 0.55},
                                    "bold": False,
                                },
                            }
                        },
                        "fields": "userEnteredFormat.textFormat",
                    }
                }
            )

    _gspread_call_with_retry(spreadsheet.batch_update, {"requests": requests_payload})


def sync_alignment_to_gsheet(
    alignment_signals_df: pd.DataFrame,
    *,
    as_of: date | None = None,
    spreadsheet_id: str | None = None,
    credentials_path: str | None = None,
    tab_name: str = SIGNAL_TRACKER_SHEET_NAME,
    daily_directory: Path | None = None,
    replace_date: bool = True,
) -> int:
    """將均線排列清單（alignment_signals）同步至 Google Sheets MA_Signal_Tracker。"""
    resolved_credentials = (
        credentials_path
        if credentials_path is not None
        else os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    )
    if resolved_credentials and Path(resolved_credentials).is_file():
        pass
    elif Path("certs/sheetbot.json").is_file():
        resolved_credentials = "certs/sheetbot.json"
    elif Path("sheetbot.json").is_file():
        resolved_credentials = "sheetbot.json"
    resolved_spreadsheet_id = (
        spreadsheet_id
        if spreadsheet_id is not None
        else os.getenv("GSHEET_SPREADSHEET_ID", "").strip()
    )
    if not resolved_credentials:
        raise ValueError("GOOGLE_APPLICATION_CREDENTIALS 未設定，無法寫入 Google Sheets。")
    if not resolved_spreadsheet_id:
        raise ValueError("GSHEET_SPREADSHEET_ID 未設定，無法寫入 Google Sheets。")

    today = as_of or _today_in_taipei()
    gc = gspread.service_account(filename=resolved_credentials)
    spreadsheet = _gspread_call_with_retry(gc.open_by_key, resolved_spreadsheet_id)

    worksheets = _gspread_call_with_retry(spreadsheet.worksheets)
    existing_tabs = {ws.title: ws for ws in worksheets}

    if tab_name not in existing_tabs:
        worksheet = _gspread_call_with_retry(
            spreadsheet.add_worksheet,
            title=tab_name,
            rows=1000,
            cols=len(SIGNAL_TRACKER_HEADERS),
        )
        _gspread_call_with_retry(worksheet.append_row, SIGNAL_TRACKER_HEADERS)
        raw_rows = [SIGNAL_TRACKER_HEADERS]
    else:
        worksheet = existing_tabs[tab_name]
        raw_rows = _gspread_call_with_retry(
            worksheet.get_all_values,
            value_render_option=gspread.utils.ValueRenderOption.unformatted,
            date_time_render_option=gspread.utils.DateTimeOption.formatted_string,
        )

    existing_records: list[dict[str, object]] = []
    if raw_rows and len(raw_rows) > 1:
        headers = [str(h).strip() for h in raw_rows[0]]
        for row in raw_rows[1:]:
            padded = list(row) + [""] * (len(headers) - len(row))
            record = {headers[i]: padded[i] for i in range(len(headers)) if headers[i]}
            if any(str(v).strip() for v in record.values()):
                existing_records.append(record)

    # 若工作表內尚無早於今日的歷史紀錄，自動從本地 daily/*_alignment_signals.csv 補齊歷史基準
    has_prior_history = any(
        str(rec.get("執行日期") or rec.get("scan_date") or "").strip() < today.isoformat()
        for rec in existing_records
        if str(rec.get("執行日期") or rec.get("scan_date") or "").strip()
    )
    if not has_prior_history and daily_directory is not None:
        seeded = _load_local_prior_signals(daily_directory, before_date=today)
        if seeded:
            existing_records = seeded + existing_records

    tracker_df = _ensure_tracker_signal_columns(alignment_signals_df)

    merged_records = build_signal_tracker_rows(
        tracker_df,
        existing_records=existing_records,
        as_of=today,
        replace_date=replace_date,
    )

    matrix: list[list[object]] = [SIGNAL_TRACKER_HEADERS]
    for rec in merged_records:
        matrix.append([rec.get(col, "") for col in SIGNAL_TRACKER_HEADERS])

    required_rows = max(len(matrix) + 50, 200)
    required_cols = len(SIGNAL_TRACKER_HEADERS)
    if worksheet.row_count < required_rows or worksheet.col_count < required_cols:
        _gspread_call_with_retry(
            worksheet.resize,
            rows=max(worksheet.row_count, required_rows),
            cols=max(worksheet.col_count, required_cols),
        )

    _gspread_call_with_retry(worksheet.clear)
    end_cell = gspread.utils.rowcol_to_a1(len(matrix), required_cols)
    _gspread_call_with_retry(
        worksheet.update,
        range_name=f"A1:{end_cell}",
        values=matrix,
        value_input_option="USER_ENTERED",
    )

    try:
        _format_signal_tracker_worksheet(spreadsheet, worksheet, merged_records)
    except Exception:
        logger.warning("Failed to apply visual formatting to %s", tab_name, exc_info=True)

    return len(merged_records)


def _fetch_stock_prices(
    loader: DataLoader, stock_id: str, start_date: str, end_date: str
) -> pd.DataFrame:
    return loader.taiwan_stock_daily(
        stock_id=stock_id,
        start_date=start_date,
        end_date=end_date,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )


def _output_stem(market: str, industry: str) -> str:
    safe_industry = re.sub(r"[^\w.-]+", "_", industry, flags=re.UNICODE).strip("_")
    timestamp = datetime.now(TAIPEI_TIMEZONE).strftime("%Y%m%d_%H%M%S")
    return f"{timestamp}_{MARKET_CODES[market]}_{safe_industry or 'industry'}"


def _fetch_or_cache_dividend_events(
    loader: DataLoader | None,
    stock_id: str,
    start_date: str,
    end_date: str,
    *,
    cache_path: Path = Path("finmind_reports/.state/dividend_events_cache.json"),
    ttl_days: int = 30,
) -> pd.DataFrame | None:
    """快取個股除權息事件表（TTL 30 日），僅於 K 線出現除權息等級向下跳空時查詢。"""
    sid = str(stock_id).strip()
    today = _today_in_taipei()
    store: dict[str, Any] = {}
    if cache_path.is_file():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                store = loaded
        except Exception:  # noqa: BLE001
            store = {}
    cached = store.get(sid)
    if isinstance(cached, Mapping):
        try:
            fetched_dt = date.fromisoformat(str(cached.get("fetched_at", ""))[:10])
            if (today - fetched_dt).days <= ttl_days and isinstance(cached.get("events"), list):
                return pd.DataFrame(cached["events"])
        except ValueError:
            pass
    if loader is None or not hasattr(loader, "taiwan_stock_dividend"):
        return None
    try:
        raw_div = loader.taiwan_stock_dividend(stock_id=sid, start_date=start_date, end_date=end_date)
        if not isinstance(raw_div, pd.DataFrame):
            return None
        div_map = _build_dividend_event_map(raw_div)
        events = [{"ex_date": k, **v} for k, v in sorted(div_map.items())]
        store[sid] = {"fetched_at": today.isoformat(), "events": events}
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
        return pd.DataFrame(events)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Dividend events fetch skipped for %s: %s", sid, exc)
        return None


def scan_industry(
    loader: DataLoader,
    stocks: pd.DataFrame,
    market: str,
    industry: str,
    output_dir: Path,
    as_of: date | None = None,
    request_pause_seconds: float | None = REQUEST_PAUSE_SECONDS,
    min_median_turnover: float = MIN_MEDIAN_TURNOVER_20D_TWD,
    enable_ex_dividend_compensation: bool = False,
    min_price: float | None = None,
    liquidity_tiers: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...] | None = None,
    signal_kwargs: Mapping[str, Any] | None = None,
) -> tuple[Path, Path, Path | None, int]:
    today = as_of or _today_in_taipei()
    report_start_date = (
        pd.Timestamp(today) - pd.DateOffset(months=REPORT_HISTORY_MONTHS)
    ).strftime("%Y-%m-%d")
    fetch_start_date = (
        pd.Timestamp(today) - pd.DateOffset(months=INDICATOR_HISTORY_MONTHS)
    ).strftime("%Y-%m-%d")
    end_date = today.isoformat()
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = _output_stem(market, industry)

    all_prices: list[pd.DataFrame] = []
    alignment_signals: list[dict[str, object]] = []
    failures: list[dict[str, str]] = []
    stock_count = len(stocks)
    sig_opts = dict(signal_kwargs or {})

    for index, stock in enumerate(stocks.itertuples(index=False), start=1):
        stock_id = str(stock.stock_id)
        try:
            prices = _fetch_stock_prices(
                loader, stock_id, fetch_start_date, end_date
            )
            if prices.empty:
                raise ValueError("FinMind 未回傳日線資料")
            if not passes_liquidity_median_guard(
                prices,
                min_median_turnover,
                min_price=min_price,
                liquidity_tiers=liquidity_tiers,
            ):
                raise ValueError("近 20 日流動性中位數低於門檻，流動性不足")
            if enable_ex_dividend_compensation and "close" in prices.columns:
                c_series = pd.to_numeric(prices.sort_values("date")["close"], errors="coerce")
                if (c_series.pct_change() <= -0.02).any():
                    div_df = _fetch_or_cache_dividend_events(
                        loader, stock_id, fetch_start_date, end_date
                    )
                    if div_df is not None and not div_df.empty:
                        prices = compensate_ex_dividend_gaps(prices, div_df)
            analyzed = add_moving_averages(prices)
            analyzed = analyzed.loc[
                analyzed["date"] >= pd.Timestamp(report_start_date)
            ].copy()
            alignment_signal = classify_latest_alignment_signal(analyzed, **sig_opts)
            if analyzed["MA189"].notna().sum() == 0:
                raise ValueError("近一年有效日線不足 189 個交易日，無法計算 MA189")

            analyzed["stock_id"] = stock_id
            analyzed["stock_name"] = str(stock.stock_name)
            analyzed["industry_category"] = industry
            analyzed["market"] = market
            metadata_columns = [
                "stock_id",
                "stock_name",
                "industry_category",
                "market",
            ]
            analyzed = analyzed.loc[
                :, metadata_columns + [
                    column for column in analyzed.columns
                    if column not in metadata_columns
                ]
            ]
            all_prices.append(analyzed)
            if alignment_signal is not None:
                alignment_signals.append(
                    {
                        "market": market,
                        "industry_category": industry,
                        "stock_id": stock_id,
                        "stock_name": str(stock.stock_name),
                        **alignment_signal,
                    }
                )
            print(f"[{index}/{stock_count}] {stock_id} {stock.stock_name} 完成")
        except Exception as error:
            logger.exception("FinMind scan failed for stock %s", stock_id)
            failures.append(
                {
                    "stock_id": stock_id,
                    "stock_name": str(stock.stock_name),
                    "error": str(error),
                }
            )
            print(
                f"[{index}/{stock_count}] {stock_id} 失敗：{error}",
                file=sys.stderr,
            )
        if index < stock_count and request_pause_seconds is not None:
            time.sleep(request_pause_seconds)

    price_path = output_dir / f"prices_{stem}.csv"
    alignment_path = output_dir / f"alignment_signals_{stem}.csv"
    failure_path = output_dir / f"failures_{stem}.csv" if failures else None

    price_frame = (
        pd.concat(all_prices, ignore_index=True)
        if all_prices
        else pd.DataFrame(
            columns=[
                "stock_id",
                "stock_name",
                "industry_category",
                "market",
                "date",
                "close",
                *(f"MA{period}" for period in MOVING_AVERAGE_PERIODS),
            ]
        )
    )
    alignment_frame = pd.DataFrame(
        alignment_signals,
        columns=ALIGNMENT_CSV_COLUMNS,
    )
    _atomic_write_csv(price_frame, price_path)
    _atomic_write_csv(alignment_frame, alignment_path)
    if failure_path is not None:
        _atomic_write_csv(pd.DataFrame(failures), failure_path)

    return (
        price_path,
        alignment_path,
        failure_path,
        len(alignment_signals),
    )


def load_scan_config(config_path: Path) -> dict[str, object]:
    try:
        with config_path.open(encoding="utf-8") as config_file:
            config = json.load(config_file)
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"無法讀取掃描設定檔 {config_path}: {error}") from error
    if not isinstance(config, dict):
        raise ValueError("掃描設定檔最上層必須是 JSON object。")

    markets = config.get("markets")
    industries = config.get("industries")
    excluded_stocks = config.get("excluded_stocks")
    excluded_categories = config.get("excluded_industry_categories")
    request_limit = config.get("max_requests_per_hour")
    request_interval = config.get("min_request_interval_seconds")
    retention_days = config.get("local_retention_days")
    if not isinstance(markets, list) or not markets:
        raise ValueError("設定 markets 必須是非空市場清單。")
    unknown_markets = sorted(set(markets).difference(MARKET_TYPES))
    if unknown_markets:
        raise ValueError(f"設定包含不支援的市場：{', '.join(unknown_markets)}")
    if not isinstance(industries, list) or not industries or not all(
        isinstance(item, str) and item.strip() for item in industries
    ):
        raise ValueError("設定 industries 必須是非空產業名稱清單。")
    if not isinstance(excluded_stocks, list) or not all(
        isinstance(item, dict)
        and isinstance(item.get("stock_id"), str)
        and item["stock_id"].isascii()
        and item["stock_id"].isalnum()
        and isinstance(item.get("stock_name"), str)
        and isinstance(item.get("reason"), str)
        for item in excluded_stocks
    ):
        raise ValueError(
            "設定 excluded_stocks 必須是包含 stock_id、stock_name、reason 的清單。"
        )
    if not isinstance(excluded_categories, list) or not all(
        isinstance(item, str) for item in excluded_categories
    ):
        raise ValueError(
            "設定 excluded_industry_categories 必須是產業類別字串清單。"
        )
    if not isinstance(request_limit, int) or isinstance(request_limit, bool):
        raise ValueError("設定 max_requests_per_hour 必須是整數。")
    if not isinstance(request_interval, (int, float)) or isinstance(
        request_interval, bool
    ):
        raise ValueError("設定 min_request_interval_seconds 必須是數字。")
    if not isinstance(retention_days, int) or retention_days < 1:
        raise ValueError("設定 local_retention_days 必須是正整數。")
    if not isinstance(config.get("daily_start_time"), str):
        raise ValueError("設定 daily_start_time 必須是 HH:MM 格式字串。")
    if config.get("timezone") != "Asia/Taipei":
        raise ValueError("目前排程設定 timezone 必須是 Asia/Taipei。")
    if not isinstance(config.get("post_alignment_to_discord"), bool):
        raise ValueError("設定 post_alignment_to_discord 必須是布林值。")
    if not isinstance(config.get("stock_channel_id"), str):
        raise ValueError("設定 stock_channel_id 必須是字串。")
    if config["post_alignment_to_discord"] and not config["stock_channel_id"].isdigit():
        raise ValueError(
            "post_alignment_to_discord 為 true 時，stock_channel_id 必須是數字 ID。"
        )
    for channel_key in ("alignment_channel_id", "rebound_channel_id"):
        if channel_key in config:
            if not isinstance(config.get(channel_key), str) or not str(
                config[channel_key]
            ).isdigit():
                raise ValueError(f"設定 {channel_key} 必須是數字 ID 字串。")
    if "sync_alignment_to_gsheet" in config and not isinstance(
        config.get("sync_alignment_to_gsheet"), bool
    ):
        raise ValueError("設定 sync_alignment_to_gsheet 必須是布林值。")
    if "sync_signals_to_gsheet" in config and not isinstance(
        config.get("sync_signals_to_gsheet"), bool
    ):
        raise ValueError(
            "設定 sync_signals_to_gsheet 必須是布林值（舊鍵，建議改用 sync_alignment_to_gsheet）。"
        )
    if "gsheet_tab_name" in config and (
        not isinstance(config.get("gsheet_tab_name"), str)
        or not str(config.get("gsheet_tab_name")).strip()
    ):
        raise ValueError("設定 gsheet_tab_name 必須是非空字串。")
    if not isinstance(config.get("output_directory"), str):
        raise ValueError("設定 output_directory 必須是路徑字串。")
    if not 1 <= request_limit <= 540:
        raise ValueError("max_requests_per_hour 必須介於 1 到 540。")
    if float(request_interval) < 3600 / request_limit:
        raise ValueError(
            "min_request_interval_seconds 不可小於 "
            "3600 / max_requests_per_hour。"
        )
    try:
        datetime.strptime(config["daily_start_time"], "%H:%M")
    except ValueError as error:
        raise ValueError("daily_start_time 必須符合 HH:MM 格式。") from error
    for bool_key in (
        "enable_ex_dividend_compensation",
        "ai_picker_red_blue_audit",
        "enable_dual_index_regime_router",
        "enable_signal_audit",
        "ai_inject_audit_calibration_memo",
        "enable_portal_publish",
        "discord_compact_mode",
        "rebound_enable_r2",
        "rebound_require_volume_contraction",
        "enable_market_lake",
        "enable_early_radar",
        "early_radar_shadow_mode",
        "early_radar_record_audit",
        "enable_asymmetry_track",
        "asymmetry_post_to_discord",
    ):
        if bool_key in config and not isinstance(config.get(bool_key), bool):
            raise ValueError(f"設定 {bool_key} 必須是布林值。")
    for num_key in (
        "min_stock_price_twd",
        "min_median_turnover_20d_twd",
        "alignment_max_bias17_pct",
        "alignment_min_close_strength",
        "alignment_max_daily_drop_pct",
        "alignment_min_rs_20d_pct",
        "corporate_action_gap_guard_pct",
        "rebound_r2_max_close_gap_pct",
        "rebound_r2_min_l12_gap_pct",
        "rebound_min_drop_atr_mult",
        "rebound_min_rr_ratio",
        "futures_net_short_surge_lots",
        "futures_total_net_short_limit",
        "portal_retention_trading_days",
        "market_lake_min_trading_days",
        "asymmetry_max_daily_picks",
        "asymmetry_max_concurrent_positions",
        "asymmetry_max_gross_exposure_pct",
        "asymmetry_max_single_weight_pct",
        "asymmetry_max_per_sector",
        "asymmetry_same_stock_cooldown_days",
    ):
        if num_key in config and (
            not isinstance(config.get(num_key), (int, float))
            or isinstance(config.get(num_key), bool)
        ):
            raise ValueError(f"設定 {num_key} 必須是數字。")
    if "asymmetry_discord_channel_id" in config:
        asym_cid = config.get("asymmetry_discord_channel_id")
        if not isinstance(asym_cid, str) or (asym_cid.strip() and not asym_cid.strip().isdigit()):
            raise ValueError("設定 asymmetry_discord_channel_id 必須是空字串或數字 ID 字串。")
    if "asymmetry_ledger_db_path" in config and (
        not isinstance(config.get("asymmetry_ledger_db_path"), str)
        or not str(config.get("asymmetry_ledger_db_path")).strip()
    ):
        raise ValueError("設定 asymmetry_ledger_db_path 必須是非空路徑字串。")
    if "liquidity_tiers" in config and (
        not isinstance(config.get("liquidity_tiers"), list)
        or not all(isinstance(t, dict) for t in config["liquidity_tiers"])
    ):
        raise ValueError("設定 liquidity_tiers 必須是 dict 清單。")
    return config


def _configured_universe(
    stock_info: pd.DataFrame,
    config: Mapping[str, object],
    daily_snapshot: Mapping[str, Mapping[str, float]] | None = None,
    registry_stocks: Mapping[str, Mapping[str, object]] | None = None,
) -> dict[tuple[str, str], pd.DataFrame]:
    _validate_stock_info(stock_info)
    excluded_ids = {item["stock_id"] for item in config["excluded_stocks"]}
    if registry_stocks:
        for sid, info in registry_stocks.items():
            if isinstance(info, Mapping) and info.get("status") == "DELISTED":
                excluded_ids.add(str(sid))

    excluded_categories = EXCLUDED_INDUSTRY_CATEGORIES.union(
        config["excluded_industry_categories"]
    )
    only_4digits = bool(config.get("only_common_stocks_4digits", False))
    enable_prefilter = bool(config.get("enable_twse_tpex_prefilter", False))
    min_lots = int(config.get("min_trading_volume_lots", 1000))
    min_turnover = float(config.get("min_turnover_twd", 100_000_000.0))
    vol_mode = str(config.get("volume_filter_mode", "today_or_ma20_or_turnover"))
    min_price_cfg = config.get("min_stock_price_twd")
    min_price_val = float(min_price_cfg) if isinstance(min_price_cfg, (int, float)) and not isinstance(min_price_cfg, bool) else None
    tiers_cfg = config.get("liquidity_tiers") if isinstance(config.get("liquidity_tiers"), list) else None

    configured_industries = list(config["industries"])
    available_industries = sorted(
        set(stock_info["industry_category"].dropna().astype(str).str.strip())
        - excluded_categories
    )
    if "ALL" in configured_industries or "*" in configured_industries:
        target_industries = available_industries
    else:
        missing_industries = sorted(
            set(configured_industries).difference(
                set(stock_info["industry_category"].dropna().astype(str))
            )
        )
        if missing_industries:
            raise ValueError(
                "FinMind 股票清單不存在設定的產業：" + "、".join(missing_industries)
            )
        target_industries = configured_industries

    from taxonomy_service import FOUR_DIGIT_RE, passes_dual_track_liquidity

    universe: dict[tuple[str, str], pd.DataFrame] = {}
    for market in config["markets"]:
        market_stocks = _filter_market(stock_info, market)
        sid_series = market_stocks["stock_id"].astype(str).str.strip()
        mask = (
            ~market_stocks["industry_category"].isin(excluded_categories)
            & ~sid_series.isin(excluded_ids)
        )
        if only_4digits:
            mask = mask & sid_series.str.match(FOUR_DIGIT_RE) & (~sid_series.str.startswith("00"))
        market_stocks = market_stocks.loc[mask].copy()

        if enable_prefilter and (daily_snapshot is not None or registry_stocks is not None):
            snap = daily_snapshot or {}
            reg_map = registry_stocks or {}
            keep_ids = {
                str(sid).strip()
                for sid in market_stocks["stock_id"]
                if passes_dual_track_liquidity(
                    str(sid).strip(),
                    snap,
                    reg_map,
                    min_lots=min_lots,
                    min_turnover_twd=min_turnover,
                    mode=vol_mode,
                    min_price_twd=min_price_val,
                    liquidity_tiers=tiers_cfg,
                )
            }
            market_stocks = market_stocks.loc[
                market_stocks["stock_id"].astype(str).str.strip().isin(keep_ids)
            ].copy()

        for industry in target_industries:
            selected = market_stocks.loc[
                market_stocks["industry_category"].astype(str).str.strip() == industry
            ].copy()
            universe[(market, industry)] = (
                selected.drop_duplicates(subset=["stock_id"]).reset_index(drop=True)
            )

    # SASD v5.0: 全市場掃描時（ALL 或包含多產業），避免同一檔個股在不同群組重複掃描
    if len(target_industries) > 1:
        seen_stock_ids: set[str] = set()
        dedup_universe: dict[tuple[str, str], pd.DataFrame] = {}
        for key, df in universe.items():
            if df.empty:
                dedup_universe[key] = df
                continue
            mask = ~df["stock_id"].astype(str).str.strip().isin(seen_stock_ids)
            filtered = df.loc[mask].reset_index(drop=True)
            seen_stock_ids.update(filtered["stock_id"].astype(str).str.strip())
            dedup_universe[key] = filtered
        return dedup_universe

    return universe


def _combine_csvs(paths: list[Path], columns: list[str]) -> pd.DataFrame:
    frames = [pd.read_csv(path, dtype={"stock_id": str}) for path in paths]
    frames = [frame for frame in frames if not frame.empty]
    if not frames:
        return pd.DataFrame(columns=columns)
    return pd.concat(frames, ignore_index=True)


def _cleanup_old_daily_reports(
    daily_directory: Path, as_of: date, retention_days: int
) -> None:
    cutoff = as_of - timedelta(days=retention_days)
    filename_pattern = re.compile(
        r"^\d{4}-\d{2}-\d{2}_("
        r"(prices|alignment_signals|failures|rebound_signals|rebound_failures|early_radar_signals|asymmetry_watchlist)\.csv|"
        r"(ai_recommendations|rebound_ai_recommendations|asymmetry_watchlist)\.(json|md)|"
        r"market_regime\.json"
        r")$"
    )

    # SASD v3.5.1: also cleanup consolidated AI call logs (finmind_reports/logs/YYYY-MM-DD_ai_calls.log)
    logs_dir = daily_directory.parent / "logs"
    ai_log_pattern = re.compile(r"^(\d{4}-\d{2}-\d{2})_ai_calls\.log$")
    for path in daily_directory.iterdir():
        match = filename_pattern.fullmatch(path.name)
        if match is None or not path.is_file():
            continue
        file_date = date.fromisoformat(path.name[:10])
        if file_date < cutoff:
            path.unlink()

    # SASD v5.3.0: cleanup local Vertex AI Batch input JSONL (finmind_reports/.state/batch/*.jsonl)
    batch_dir = daily_directory.parent / ".state" / "batch"
    if batch_dir.is_dir():
        cutoff_ts = datetime.combine(cutoff, datetime.min.time()).timestamp()
        for path in batch_dir.iterdir():
            if path.is_file() and path.suffix == ".jsonl" and path.stat().st_mtime < cutoff_ts:
                path.unlink()

    if logs_dir.is_dir():
        for path in logs_dir.iterdir():
            if not path.is_file():
                continue
            match = ai_log_pattern.fullmatch(path.name)
            if match is None:
                continue
            try:
                file_date = date.fromisoformat(match.group(1))
            except ValueError:
                continue
            if file_date < cutoff:
                path.unlink()


def _signal_kwargs_from_config(
    config: Mapping[str, object] | None,
    *,
    benchmark_close: pd.Series | None = None,
) -> dict[str, Any]:
    if not config:
        return {"benchmark_close": benchmark_close} if benchmark_close is not None else {}
    out: dict[str, Any] = {
        "min_price": float(config.get("min_stock_price_twd", ALIGNMENT_MIN_PRICE_TWD)),
        "max_bias17_pct": float(config.get("alignment_max_bias17_pct", ALIGNMENT_MAX_BIAS17_PCT)),
        "min_close_strength": float(config.get("alignment_min_close_strength", ALIGNMENT_MIN_CLOSE_STRENGTH)),
        "max_daily_drop_pct": float(config.get("alignment_max_daily_drop_pct", ALIGNMENT_MAX_DAILY_DROP_PCT)),
        "min_ma45_slope_5d_pct": float(
            config.get("alignment_min_ma45_slope_5d_pct", ALIGNMENT_MIN_MA45_SLOPE_5D_PCT)
        ),
        "gap_guard_pct": float(config.get("corporate_action_gap_guard_pct", CORPORATE_ACTION_GAP_GUARD_PCT)),
    }
    if benchmark_close is not None:
        out["benchmark_close"] = benchmark_close
        if config.get("alignment_min_rs_20d_pct") is not None:
            out["min_rs_20d_pct"] = float(config["alignment_min_rs_20d_pct"])
    return out


def _extract_benchmark_series(prices: pd.DataFrame, benchmark_id: str = "TAIEX") -> pd.Series | None:
    if prices is None or prices.empty or "stock_id" not in prices.columns:
        return None
    sub = prices[prices["stock_id"].astype(str).str.strip() == benchmark_id]
    if sub.empty:
        return None
    sub = sub.sort_values("date")
    return pd.to_numeric(sub["close"], errors="coerce").dropna().reset_index(drop=True)


def scan_rebound_from_prices(
    prices: pd.DataFrame,
    *,
    lookback_days: int = REBOUND_LOOKBACK_DAYS,
    config: Mapping[str, object] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """從 daily/{date}_prices.csv 讀取近 60 個交易日數據，篩選「型態 A：高點回跌回踩長均線反彈」清單。

    SASD v6.5.0：支援套用分級流動性護欄（允許回檔量縮至 0.7x）、跳過大盤指數列，
    並將 R1 (當下觸線止穩) 優先排於 R2 (W底右腳預掛) 之前。
    """
    rebounds: list[dict[str, object]] = []
    failures: list[dict[str, str]] = []
    if prices.empty:
        return (
            pd.DataFrame(columns=REBOUND_CSV_COLUMNS),
            pd.DataFrame(columns=["stock_id", "stock_name", "error"]),
        )

    cfg = config or {}
    tiers_cfg = cfg.get("liquidity_tiers") if (str(cfg.get("volume_filter_mode", "")) == "tiered_and" and isinstance(cfg.get("liquidity_tiers"), list)) else None
    min_price_val = float(cfg.get("min_stock_price_twd", ALIGNMENT_MIN_PRICE_TWD))
    rebound_opts: dict[str, Any] = {
        "lookback_days": lookback_days,
        "min_price": min_price_val,
        "enable_r2": bool(cfg.get("rebound_enable_r2", True)),
        "support_mas": cfg.get("rebound_support_mas") if isinstance(cfg.get("rebound_support_mas"), list) else None,
        "r1_min_room_pct": (
            float(cfg["rebound_r1_min_room_pct"])
            if cfg.get("rebound_r1_min_room_pct") is not None
            else None
        ),
        "r1_min_rr_ratio": (
            float(cfg["rebound_r1_min_rr_ratio"])
            if cfg.get("rebound_r1_min_rr_ratio") is not None
            else None
        ),
        "r1_require_momentum_turn": bool(cfg.get("rebound_r1_require_momentum_turn", False)),
        "r2_max_close_gap_pct": float(cfg.get("rebound_r2_max_close_gap_pct", REBOUND_R2_MAX_CLOSE_GAP_PCT)),
        "r2_min_l12_gap_pct": float(cfg.get("rebound_r2_min_l12_gap_pct", REBOUND_R2_MIN_L12_GAP_PCT)),
        "min_drop_atr_mult": float(cfg.get("rebound_min_drop_atr_mult", REBOUND_MIN_DROP_ATR_MULT)),
        "min_rr_ratio": float(cfg.get("rebound_min_rr_ratio", REBOUND_MIN_RR_RATIO)),
        "require_volume_contraction": bool(cfg.get("rebound_require_volume_contraction", True)),
        "gap_guard_pct": float(cfg.get("corporate_action_gap_guard_pct", CORPORATE_ACTION_GAP_GUARD_PCT)),
    }
    benchmark_ids = {"TAIEX", "TPEx", "OTC", str(cfg.get("market_benchmark_id") or "TAIEX")}

    frame = prices.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame = frame.dropna(subset=["date"]).sort_values(["stock_id", "date"])
    for stock_id, group in frame.groupby("stock_id", sort=False):
        sid = str(stock_id).strip()
        if sid in benchmark_ids:
            continue
        first = group.iloc[0]
        sname = str(first.get("stock_name", "")).strip()
        if str(first.get("industry_category", "")).strip() == "大盤":
            continue
        meta = {
            "market": first.get("market", ""),
            "industry_category": first.get("industry_category", ""),
            "stock_id": sid,
            "stock_name": sname,
        }
        try:
            if tiers_cfg is not None and not passes_liquidity_median_guard(
                group,
                float(cfg.get("min_median_turnover_20d_twd", MIN_MEDIAN_TURNOVER_20D_TWD)),
                min_price=min_price_val,
                liquidity_tiers=tiers_cfg,
                allow_volume_contraction=True,
            ):
                continue
            working = group
            if not set(("MA3", "MA17", "MA45", "MA117", "MA189")).issubset(working.columns):
                working = add_moving_averages(working)
            elif not set(("K9", "D9", "MACD_OSC")).issubset(working.columns):
                working = add_momentum_indicators(working)
            signal = classify_rebound_signal(working, **rebound_opts)
            if signal is not None:
                rebounds.append({**meta, **signal})
        except Exception as error:  # noqa: BLE001
            failures.append({"stock_id": sid, "stock_name": sname, "error": str(error)})

    rebound_df = pd.DataFrame(rebounds, columns=REBOUND_CSV_COLUMNS)
    if not rebound_df.empty:
        rebound_df["_subtype_rank"] = rebound_df["rebound_subtype"].map(
            lambda s: 0 if str(s) == "W_BOTTOM_PULLBACK_SETUP" else 1
        )
        rebound_df["_rr_sort"] = pd.to_numeric(rebound_df["deterministic_rr_ratio"], errors="coerce").fillna(0.0)
        rebound_df["_room_sort"] = pd.to_numeric(rebound_df["room_from_close_pct"], errors="coerce").fillna(0.0)
        rebound_df = (
            rebound_df.sort_values(
                ["_subtype_rank", "_rr_sort", "_room_sort", "drop_pct", "stock_id"],
                ascending=[True, False, False, False, True],
                kind="stable",
            )
            .drop(columns=["_subtype_rank", "_rr_sort", "_room_sort"])
            .reset_index(drop=True)
        )
    failure_df = pd.DataFrame(failures, columns=["stock_id", "stock_name", "error"])
    return rebound_df, failure_df


def build_rebound_watchlist_rows(
    rebound_df: pd.DataFrame,
    *,
    as_of: date | None = None,
    market_light: str = "🟡黃燈",
    ai_results: Mapping[str, Mapping[str, object]] | None = None,
    audit_records: Mapping[str, Mapping[str, object]] | None = None,
    existing_master_map: Mapping[str, Mapping[str, object]] | None = None,
) -> list[dict[str, object]]:
    """建立寫入 Google Sheets Rebound_Watchlist 的結構化列。"""
    scan_date_str = (as_of or _today_in_taipei()).isoformat()
    if rebound_df is None or rebound_df.empty:
        return []

    rows: list[dict[str, object]] = []
    for _, row in rebound_df.drop_duplicates(subset=["stock_id"], keep="last").iterrows():
        sid = str(row.get("stock_id", "")).strip()
        if not sid:
            continue
        ai_summary = ""
        ai_model_version = ""
        war_room_url = ""
        if ai_results and sid in ai_results:
            item = ai_results[sid]
            ai_summary = str(item.get("summary", "") or "")
            report = item.get("report")
            ai_model_version = str(getattr(report, "model_version", "") or item.get("model_version", "") or "")
            war_room_url = str(getattr(report, "war_room_url", "") or item.get("war_room_url", "") or "")
        elif existing_master_map and sid in existing_master_map:
            m_row = existing_master_map[sid]
            ai_summary = str(m_row.get("ai_summary_json", "") or "")
            ai_model_version = str(m_row.get("ai_model_version", "") or "")
            war_room_url = str(m_row.get("war_room_url", "") or "")

        aud = (audit_records or {}).get(sid) or {}
        b_low = _parse_optional_float(row.get("ideal_buy_zone_low"))
        b_high = _parse_optional_float(row.get("ideal_buy_zone_high"))
        default_ideal = (
            f"{b_low:.2f}~{b_high:.2f}"
            if (b_low is not None and b_high is not None and b_low != b_high)
            else (f"{b_high:.2f}" if b_high is not None else "")
        )
        ideal_buy = str(aud.get("Ideal_Buy_Or_Ref") or default_ideal).strip()
        chase_limit = aud.get("Chase_Limit_Price")
        if chase_limit in (None, ""):
            chase_limit = b_high if b_high is not None else ""
        hard_sl = aud.get("Hard_Stop_Loss")
        if hard_sl in (None, ""):
            sl_val = _parse_optional_float(row.get("hard_stop_loss"))
            hard_sl = sl_val if sl_val is not None else ""
        tp1_target = aud.get("TP1_Target_Or_POC")
        if tp1_target in (None, ""):
            tp1_val = _parse_optional_float(row.get("tp1_price")) or _parse_optional_float(row.get("target_ma17"))
            tp1_target = tp1_val if tp1_val is not None else ""
        det_rr = aud.get("Deterministic_RR")
        if det_rr in (None, ""):
            rr_val = _parse_optional_float(row.get("deterministic_rr_ratio"))
            det_rr = rr_val if rr_val is not None else ""
        triggers_raw = aud.get("Invalidation_Triggers") or []
        triggers_str = (
            "；".join(str(t) for t in triggers_raw)
            if isinstance(triggers_raw, (list, tuple))
            else str(triggers_raw or "")
        )

        rows.append(
            {
                "pk_key": f"{scan_date_str}_{sid}",
                "stock_id": sid,
                "stock_name": str(row.get("stock_name", "")).strip(),
                "industry_category": str(row.get("industry_category", "")).strip(),
                "scan_date": scan_date_str,
                "close_price": round(float(row["close"]), 2) if pd.notna(row.get("close")) else "",
                "high_60d": round(float(row["high_60d"]), 2) if pd.notna(row.get("high_60d")) else "",
                "drop_amount": round(float(row["drop_amount"]), 2) if pd.notna(row.get("drop_amount")) else "",
                "drop_pct": round(float(row["drop_pct"]), 2) if pd.notna(row.get("drop_pct")) else "",
                "rebound_subtype": str(row.get("rebound_subtype") or aud.get("Rebound_Subtype") or "").strip(),
                "support_ma": str(row.get("support_ma", "")).strip(),
                "support_price": round(float(row["support_price"]), 2) if pd.notna(row.get("support_price")) else "",
                "target_ma17": round(float(row["target_ma17"]), 2) if pd.notna(row.get("target_ma17")) else "",
                "potential_return_pct": (
                    round(float(row["potential_return_pct"]), 2)
                    if pd.notna(row.get("potential_return_pct"))
                    else ""
                ),
                "volume_status": str(row.get("vol_status") or row.get("volume_status") or "-").strip(),
                "market_light": market_light,
                "ai_summary_json": ai_summary,
                "ai_model_version": ai_model_version,
                "war_room_url": war_room_url,
                "Audit_Grade": str(aud.get("Audit_Grade") or "").strip(),
                "Execution_Tactic": str(aud.get("Execution_Tactic") or "STYLE_B_PULLBACK_LIMIT").strip(),
                "Ideal_Buy_Or_Ref": ideal_buy,
                "Chase_Limit_Price": chase_limit,
                "Hard_Stop_Loss": hard_sl,
                "TP1_Target_Or_POC": tp1_target,
                "Deterministic_RR": det_rr,
                "Bear_Case_Warning": str(aud.get("Bear_Case_Warning") or "").strip(),
                "Invalidation_Triggers": triggers_str,
                "Allocation_Weight_Pct": aud.get("Allocation_Weight_Pct", ""),
                "Tier1_Entry_Plan": str(aud.get("Tier1_Entry_Plan") or "").strip(),
                "Tier2_Entry_Plan": str(aud.get("Tier2_Entry_Plan") or "").strip(),
                "Tier3_Entry_Plan": str(aud.get("Tier3_Entry_Plan") or "").strip(),
            }
        )
    return rows


def sync_rebound_watchlist_to_gsheet(
    rebound_df: pd.DataFrame,
    *,
    as_of: date | None = None,
    market_light: str = "🟡黃燈",
    ai_results: Mapping[str, Mapping[str, object]] | None = None,
    audit_records: Mapping[str, Mapping[str, object]] | None = None,
    spreadsheet_id: str | None = None,
    credentials_path: str | None = None,
    tab_name: str = REBOUND_WATCHLIST_SHEET_NAME,
    replace_date: bool = True,
) -> int:
    """將型態 A 反彈清單同步寫入 Google Sheets Rebound_Watchlist。"""
    resolved_credentials = (
        credentials_path
        if credentials_path is not None
        else os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    )
    if resolved_credentials and Path(resolved_credentials).is_file():
        pass
    elif Path("certs/sheetbot.json").is_file():
        resolved_credentials = "certs/sheetbot.json"
    elif Path("sheetbot.json").is_file():
        resolved_credentials = "sheetbot.json"
    resolved_spreadsheet_id = (
        spreadsheet_id
        if spreadsheet_id is not None
        else os.getenv("GSHEET_SPREADSHEET_ID", "").strip()
    )
    if not resolved_credentials:
        raise ValueError("GOOGLE_APPLICATION_CREDENTIALS 未設定，無法寫入 Google Sheets。")
    if not resolved_spreadsheet_id:
        raise ValueError("GSHEET_SPREADSHEET_ID 未設定，無法寫入 Google Sheets。")

    today = as_of or _today_in_taipei()
    today_iso = today.isoformat()
    gc = gspread.service_account(filename=resolved_credentials)
    spreadsheet = _gspread_call_with_retry(gc.open_by_key, resolved_spreadsheet_id)

    worksheets = _gspread_call_with_retry(spreadsheet.worksheets)
    existing_tabs = {ws.title: ws for ws in worksheets}

    # 讀取 00_Watchlist_Master 既有快取（若未啟動 AI 診斷時可自動帶入既有 ai_summary_json 與 war_room_url）
    master_map: dict[str, dict[str, object]] = {}
    if "00_Watchlist_Master" in existing_tabs:
        try:
            master_raw = _gspread_call_with_retry(
                existing_tabs["00_Watchlist_Master"].get_all_values,
                value_render_option=gspread.utils.ValueRenderOption.unformatted,
                date_time_render_option=gspread.utils.DateTimeOption.formatted_string,
            )
            if master_raw and len(master_raw) > 1:
                m_headers = [str(h).strip() for h in master_raw[0]]
                for r in master_raw[1:]:
                    padded = list(r) + [""] * (len(m_headers) - len(r))
                    rec = {m_headers[i]: padded[i] for i in range(len(m_headers)) if m_headers[i]}
                    sid = str(rec.get("stock_id", "")).strip()
                    if sid:
                        master_map[sid] = rec
        except Exception:
            logger.warning("Failed to read 00_Watchlist_Master for rebound enrichment", exc_info=True)

    headers = list(REBOUND_WATCHLIST_HEADERS)
    if tab_name not in existing_tabs:
        worksheet = _gspread_call_with_retry(
            spreadsheet.add_worksheet,
            title=tab_name,
            rows=1000,
            cols=len(headers),
        )
        _gspread_call_with_retry(worksheet.append_row, headers)
        raw_rows = [headers]
    else:
        worksheet = existing_tabs[tab_name]
        raw_rows = _gspread_call_with_retry(
            worksheet.get_all_values,
            value_render_option=gspread.utils.ValueRenderOption.unformatted,
            date_time_render_option=gspread.utils.DateTimeOption.formatted_string,
        )

    existing_records: list[dict[str, object]] = []
    if raw_rows and len(raw_rows) > 1:
        sheet_headers = [str(h).strip() for h in raw_rows[0]]
        for row in raw_rows[1:]:
            padded = list(row) + [""] * (len(sheet_headers) - len(row))
            record = {sheet_headers[i]: padded[i] for i in range(len(sheet_headers)) if sheet_headers[i]}
            if any(str(v).strip() for v in record.values()):
                existing_records.append(record)

    prior_records = (
        [rec for rec in existing_records if str(rec.get("scan_date", "")).strip() != today_iso]
        if replace_date
        else existing_records
    )

    today_rows = build_rebound_watchlist_rows(
        rebound_df,
        as_of=today,
        market_light=market_light,
        ai_results=ai_results,
        audit_records=audit_records,
        existing_master_map=master_map,
    )
    merged_records = today_rows + prior_records

    matrix: list[list[object]] = [headers]
    for rec in merged_records:
        matrix.append([rec.get(col, "") for col in headers])

    required_rows = max(len(matrix) + 50, 200)
    required_cols = len(headers)
    if worksheet.row_count < required_rows or worksheet.col_count < required_cols:
        _gspread_call_with_retry(
            worksheet.resize,
            rows=max(worksheet.row_count, required_rows),
            cols=max(worksheet.col_count, required_cols),
        )

    _gspread_call_with_retry(worksheet.clear)
    end_cell = gspread.utils.rowcol_to_a1(len(matrix), required_cols)
    _gspread_call_with_retry(
        worksheet.update,
        range_name=f"A1:{end_cell}",
        values=matrix,
        value_input_option="USER_ENTERED",
    )
    return len(today_rows)


def _scan_universe_from_market_lake(
    lake_store: Any,
    stock_info: pd.DataFrame,
    config: Mapping[str, object],
    *,
    as_of: date,
) -> dict[str, pd.DataFrame] | None:
    """SASD v6.5.0：若本地 SQLite 資料湖已達交易日門檻，執行 ~10 秒全市場 0-FinMind 額度掃描。"""
    min_days = int(config.get("market_lake_min_trading_days", 200))
    if lake_store.trading_day_count() < min_days:
        return None

    fetch_start = (pd.Timestamp(as_of) - pd.DateOffset(months=INDICATOR_HISTORY_MONTHS)).strftime("%Y-%m-%d")
    report_start = (pd.Timestamp(as_of) - pd.DateOffset(months=REPORT_HISTORY_MONTHS)).strftime("%Y-%m-%d")
    end_iso = as_of.isoformat()

    excluded_ids = {str(item["stock_id"]).strip() for item in (config.get("excluded_stocks") or [])}
    excluded_cats = EXCLUDED_INDUSTRY_CATEGORIES.union(config.get("excluded_industry_categories") or [])
    allowed_markets = set(config.get("markets") or ("上市", "上櫃"))
    only_4digits = bool(config.get("only_common_stocks_4digits", True))
    tiers_cfg = (
        config.get("liquidity_tiers")
        if (str(config.get("volume_filter_mode", "")) == "tiered_and" and isinstance(config.get("liquidity_tiers"), list))
        else None
    )
    min_med_turn = float(config.get("min_median_turnover_20d_twd", MIN_MEDIAN_TURNOVER_20D_TWD))
    min_price_cfg = config.get("min_stock_price_twd")
    min_price_val = (
        float(min_price_cfg)
        if isinstance(min_price_cfg, (int, float)) and not isinstance(min_price_cfg, bool)
        else ALIGNMENT_MIN_PRICE_TWD
    )

    info_lookup: dict[str, dict[str, str]] = {}
    if stock_info is not None and not stock_info.empty:
        mkt_map = {"twse": "上市", "tpex": "上櫃", "emerging": "興櫃"}
        for r in stock_info.drop_duplicates(subset=["stock_id"]).to_dict("records"):
            sid_k = str(r.get("stock_id") or "").strip()
            info_lookup[sid_k] = {
                "stock_name": str(r.get("stock_name") or "").strip(),
                "industry_category": str(r.get("industry_category") or "").strip(),
                "market": mkt_map.get(str(r.get("type") or "").strip().lower(), ""),
            }

    bars_all = lake_store.load_bars_dataframe(
        fetch_start, end_iso, adjusted=True, include_delisted=False
    )
    if bars_all.empty:
        return None

    benchmark_id = str(config.get("market_benchmark_id") or "TAIEX")
    bench_s = lake_store.load_index_close_series(benchmark_id, fetch_start, end_iso)
    bench_close = bench_s.reset_index(drop=True) if not bench_s.empty else None
    sig_opts = _signal_kwargs_from_config(config, benchmark_close=bench_close)
    disp_ids = lake_store.get_active_disposition_ids(end_iso)

    from taxonomy_service import FOUR_DIGIT_RE

    all_prices: list[pd.DataFrame] = []
    alignment_signals: list[dict[str, object]] = []
    failures: list[dict[str, str]] = []
    meta_cols = ["stock_id", "stock_name", "industry_category", "market"]

    for sid_raw, grp in bars_all.groupby("stock_id", sort=False):
        sid = str(sid_raw).strip()
        if sid in excluded_ids or (only_4digits and (not FOUR_DIGIT_RE.match(sid) or sid.startswith("00"))):
            continue
        meta_info = info_lookup.get(sid, {})
        first = grp.iloc[0]
        sname = meta_info.get("stock_name") or str(first.get("stock_name") or "").strip() or sid
        ind = meta_info.get("industry_category") or str(first.get("industry_category") or "").strip() or "其他"
        mkt = str(first.get("market") or "").strip() or meta_info.get("market") or "上市"
        if ind in excluded_cats or (allowed_markets and mkt not in allowed_markets):
            continue
        # prices.csv 同步供給 22:00 回檔與 VCP 潛伏雷達，故納入 0.7x 量縮容許；
        # 19:00 多頭訊號另行要求 1.0x 完整當日量能，避免量縮回檔/VCP 標的提前被吞掉。
        if not passes_liquidity_median_guard(
            grp,
            min_med_turn,
            min_price=min_price_val,
            liquidity_tiers=tiers_cfg,
            allow_volume_contraction=True,
        ):
            continue
        passes_strict_today_liq = passes_liquidity_median_guard(
            grp,
            min_med_turn,
            min_price=min_price_val,
            liquidity_tiers=tiers_cfg,
            allow_volume_contraction=False,
        )
        try:
            analyzed = add_moving_averages(grp)
            analyzed = analyzed.loc[analyzed["date"] >= pd.Timestamp(report_start)].copy()
            if analyzed.empty or analyzed["MA189"].notna().sum() == 0:
                continue
            analyzed["stock_id"] = sid
            analyzed["stock_name"] = sname
            analyzed["industry_category"] = ind
            analyzed["market"] = mkt
            analyzed = analyzed.loc[:, meta_cols + [c for c in analyzed.columns if c not in meta_cols]]
            all_prices.append(analyzed)
            if sid not in disp_ids and passes_strict_today_liq:
                sig = classify_latest_alignment_signal(analyzed, **sig_opts)
                if sig is not None:
                    alignment_signals.append(
                        {
                            "market": mkt,
                            "industry_category": ind,
                            "stock_id": sid,
                            "stock_name": sname,
                            **sig,
                        }
                    )
        except Exception as err:  # noqa: BLE001
            failures.append({"stock_id": sid, "stock_name": sname, "error": str(err)})

    price_frame = (
        pd.concat(all_prices, ignore_index=True)
        if all_prices
        else pd.DataFrame(columns=[*meta_cols, "date", "close", *(f"MA{p}" for p in MOVING_AVERAGE_PERIODS)])
    )
    align_frame = pd.DataFrame(alignment_signals, columns=ALIGNMENT_CSV_COLUMNS)
    fail_frame = pd.DataFrame(failures, columns=["stock_id", "stock_name", "error"])
    return {
        "prices": price_frame.drop_duplicates(subset=["stock_id", "date"]).reset_index(drop=True),
        "alignment_signals": align_frame.drop_duplicates(subset=["stock_id"]).reset_index(drop=True),
        "failures": fail_frame.drop_duplicates(subset=["stock_id"]).reset_index(drop=True),
    }


def scan_configured_universe(
    loader: DataLoader,
    stock_info: pd.DataFrame,
    config: Mapping[str, object],
    output_dir: Path | None = None,
    as_of: date | None = None,
    request_limiter: FinMindRequestLimiter | None = None,
) -> tuple[dict[str, Path], int, int, int]:
    today = as_of or _today_in_taipei()
    output_root = output_dir or Path(config["output_directory"])
    daily_directory = output_root / "daily"
    daily_directory.mkdir(parents=True, exist_ok=True)
    limiter = request_limiter or FinMindRequestLimiter(
        output_root / ".state" / "finmind_request_history.sqlite3",
        int(config["max_requests_per_hour"]),
        float(config["min_request_interval_seconds"]),
    )
    daily_snapshot: dict[str, dict[str, float]] | None = None
    registry_stocks: dict[str, dict[str, object]] | None = None
    if config.get("enable_twse_tpex_prefilter"):
        try:
            from taxonomy_service import (
                fetch_twse_tpex_daily_snapshot,
                update_registry_with_daily_snapshot,
            )

            daily_snapshot = fetch_twse_tpex_daily_snapshot()
            registry = update_registry_with_daily_snapshot(
                Path(
                    str(
                        config.get(
                            "universe_registry_path",
                            output_root / ".state" / "stock_universe_registry.json",
                        )
                    )
                ),
                stock_info,
                daily_snapshot,
                today,
                int(config.get("delisted_missing_days_threshold", 5)),
            )
            registry_stocks = registry.get("stocks", {})
        except Exception:
            logger.warning("Stage 1 全市場快照預篩失敗，退回不預篩", exc_info=True)
    universe = _configured_universe(
        stock_info, config, daily_snapshot, registry_stocks
    )

    all_prices: list[Path] = []
    all_alignments: list[Path] = []
    all_failures: list[Path] = []
    failed_groups: list[str] = []

    lake_store: Any | None = None
    lake_report_files: dict[str, pd.DataFrame] | None = None
    if config.get("enable_market_lake"):
        try:
            from market_lake import DEFAULT_MARKET_LAKE_PATH, MarketLakeStore

            lake_path = Path(str(config.get("market_lake_db_path") or DEFAULT_MARKET_LAKE_PATH))
            lake_store = MarketLakeStore(lake_path)
            if stock_info is not None and not stock_info.empty:
                lake_store.upsert_stock_master_from_info(stock_info)
            try:
                lake_store.sync_daily(today)
            except Exception:
                logger.warning("Market Lake 每日免費增量同步失敗（改用既有本地水位）", exc_info=True)
            lake_report_files = _scan_universe_from_market_lake(
                lake_store, stock_info, config, as_of=today
            )
            if lake_report_files is not None:
                print(
                    f"[market-lake] ⚡ 已啟用本地資料湖秒級全市場掃描（合格池 "
                    f"{lake_report_files['prices']['stock_id'].nunique()} 檔、"
                    f"訊號 {len(lake_report_files['alignment_signals'])} 檔，0 FinMind 額度）。"
                )
            else:
                print(
                    f"[market-lake] 本地資料湖目前 {lake_store.trading_day_count()} 個完整交易日"
                    f"（未達 {int(config.get('market_lake_min_trading_days', 200))} 日門檻），"
                    "自動退回 FinMind 掃描（已同步累積今日快照）。"
                )
        except Exception:
            logger.warning("Market Lake 初始化失敗，自動退回 FinMind 掃描", exc_info=True)
            lake_store = None
            lake_report_files = None

    tiers_cfg = (
        config.get("liquidity_tiers")
        if (str(config.get("volume_filter_mode", "")) == "tiered_and" and isinstance(config.get("liquidity_tiers"), list))
        else None
    )
    min_price_cfg = config.get("min_stock_price_twd")
    min_price_val = (
        float(min_price_cfg)
        if isinstance(min_price_cfg, (int, float)) and not isinstance(min_price_cfg, bool)
        else None
    )
    sig_opts_cfg = _signal_kwargs_from_config(config)

    with tempfile.TemporaryDirectory(prefix="finmind-daily-") as temp_path:
        temporary_output = Path(temp_path)
        if lake_report_files is not None:
            report_files = lake_report_files
        else:
            with _rate_limit_finmind_http_requests(limiter, only_hosts=("finmindtrade.com",)):
                for (market, industry), stocks in universe.items():
                    if stocks.empty:
                        logger.warning("No eligible stocks for %s / %s", market, industry)
                        continue
                    try:
                        paths = scan_industry(
                            loader=loader,
                            stocks=stocks,
                            market=market,
                            industry=industry,
                            output_dir=temporary_output,
                            as_of=today,
                            request_pause_seconds=None,
                            min_median_turnover=float(
                                config.get("min_median_turnover_20d_twd", MIN_MEDIAN_TURNOVER_20D_TWD)
                            ),
                            enable_ex_dividend_compensation=bool(
                                config.get("enable_ex_dividend_compensation", False)
                            ),
                            min_price=min_price_val,
                            liquidity_tiers=tiers_cfg,
                            signal_kwargs=sig_opts_cfg,
                        )
                    except Exception:
                        logger.exception("Failed to scan %s / %s", market, industry)
                        failed_groups.append(f"{market}/{industry}")
                        continue
                    all_prices.append(paths[0])
                    all_alignments.append(paths[1])
                    if paths[2] is not None:
                        all_failures.append(paths[2])

            raw_prices = _combine_csvs(
                all_prices,
                [
                    "stock_id",
                    "stock_name",
                    "industry_category",
                    "market",
                    "date",
                    "close",
                    *(f"MA{period}" for period in MOVING_AVERAGE_PERIODS),
                ],
            )
            raw_signals = _combine_csvs(all_alignments, ALIGNMENT_CSV_COLUMNS)
            report_files = {
                "prices": raw_prices.drop_duplicates(subset=["stock_id", "date"]).reset_index(drop=True),
                "alignment_signals": raw_signals.drop_duplicates(subset=["stock_id"]).reset_index(drop=True),
                "failures": _combine_csvs(
                    all_failures, ["stock_id", "stock_name", "error"]
                ).drop_duplicates(subset=["stock_id"]).reset_index(drop=True),
            }

        # 若設定了大盤基準（例如 TAIEX），在掃描完成後一併抓取並快取大盤日線，同時追加進 prices.csv
        market_regime: dict[str, object] | None = None
        if config.get("enable_market_regime"):
            benchmark_id = str(config.get("market_benchmark_id") or "TAIEX")
            with _rate_limit_finmind_http_requests(limiter, only_hosts=("finmindtrade.com",)):
                market_regime = fetch_or_load_market_regime(
                    daily_directory=daily_directory,
                    as_of=today,
                    loader=loader,
                    benchmark_id=benchmark_id,
                    enable_dual_index_router=bool(config.get("enable_dual_index_regime_router", False)),
                    futures_surge_lots=float(config.get("futures_net_short_surge_lots", 3500.0)),
                    futures_total_limit=float(config.get("futures_total_net_short_limit", 42000.0)),
                )
            # 若 prices.csv 尚未包含該大盤代號，將大盤基準日線追加至 prices.csv，方便後續 AI 嚴選流程秒級重算
            prices_frame = report_files["prices"]
            if not prices_frame.empty and benchmark_id not in prices_frame["stock_id"].astype(str).values:
                try:
                    start_date = (pd.Timestamp(today) - pd.DateOffset(months=REPORT_HISTORY_MONTHS)).strftime("%Y-%m-%d")
                    fetch_start_date = (pd.Timestamp(today) - pd.DateOffset(months=INDICATOR_HISTORY_MONTHS)).strftime("%Y-%m-%d")
                    bench_raw = _fetch_stock_prices(loader, benchmark_id, fetch_start_date, today.isoformat())
                    if not bench_raw.empty:
                        bench_analyzed = add_moving_averages(bench_raw)
                        bench_analyzed = bench_analyzed.loc[bench_analyzed["date"] >= pd.Timestamp(start_date)].copy()
                        bench_analyzed["stock_id"] = benchmark_id
                        bench_analyzed["stock_name"] = "加權指數" if benchmark_id == "TAIEX" else benchmark_id
                        bench_analyzed["industry_category"] = "大盤"
                        bench_analyzed["market"] = "上市"
                        report_files["prices"] = pd.concat([prices_frame, bench_analyzed], ignore_index=True)
                except Exception:
                    logger.warning("Failed to append benchmark %s to prices.csv", benchmark_id, exc_info=True)

            # FinMind 路徑補算 RS 20d 過濾（確保與資料湖路徑口徑一致）
            if lake_report_files is None and not report_files["alignment_signals"].empty:
                bench_ser = _extract_benchmark_series(report_files["prices"], benchmark_id)
                if bench_ser is not None and config.get("alignment_min_rs_20d_pct") is not None:
                    min_rs = float(config["alignment_min_rs_20d_pct"])
                    kept_rows = []
                    for r in report_files["alignment_signals"].to_dict("records"):
                        g_sub = report_files["prices"][report_files["prices"]["stock_id"].astype(str) == str(r["stock_id"])]
                        rs_v = _compute_rs_20d_pct(g_sub.sort_values("date"), bench_ser)
                        r["rs_20d_pct"] = rs_v if rs_v is not None else ""
                        if rs_v is None or rs_v >= min_rs:
                            kept_rows.append(r)
                    report_files["alignment_signals"] = pd.DataFrame(kept_rows, columns=ALIGNMENT_CSV_COLUMNS)

        report_paths = {
            name: daily_directory / f"{today.isoformat()}_{name}.csv"
            for name in report_files
        }
        for name, frame in report_files.items():
            _atomic_write_csv(frame, report_paths[name])

        # SASD v6.5.0：三軌「起漲前」早期潛伏雷達（預設 Shadow 模式，僅寫本地 CSV，0 AI Token）
        er_df: pd.DataFrame | None = None
        if config.get("enable_early_radar") and not report_files["prices"].empty:
            try:
                from early_radar import scan_early_radars

                er_df = scan_early_radars(
                    report_files["prices"],
                    as_of=today,
                    config=config,
                    lake_store=lake_store,
                )
                er_path = daily_directory / f"{today.isoformat()}_early_radar_signals.csv"
                _atomic_write_csv(er_df, er_path)
                report_paths["early_radar_signals"] = er_path
                print(f"[early-radar] Shadow 掃描完成：命中 {len(er_df)} 檔 → {er_path.name}")
            except Exception:
                logger.warning("Early radar shadow 掃描略過", exc_info=True)

        # 非對稱／高凸性獨立策略線（0 Token，完全錯誤隔離，不影響主線）
        if config.get("enable_asymmetry_track") and not report_files["prices"].empty:
            try:
                from asymmetry_ledger import run_daily_asymmetry_pipeline

                asym_bench_id = str(config.get("market_benchmark_id") or "TAIEX")
                asym_bench_sub = report_files["prices"][
                    report_files["prices"]["stock_id"].astype(str).str.strip() == asym_bench_id
                ].copy()
                asym_bench_series = None
                if not asym_bench_sub.empty:
                    asym_bench_sub["_dt"] = pd.to_datetime(
                        asym_bench_sub["date"], errors="coerce"
                    ).dt.strftime("%Y-%m-%d")
                    asym_bench_sub = asym_bench_sub.dropna(subset=["_dt"]).sort_values("_dt")
                    asym_bench_series = pd.Series(
                        pd.to_numeric(asym_bench_sub["close"], errors="coerce").to_numpy(),
                        index=asym_bench_sub["_dt"].to_numpy(),
                    ).dropna()
                asym_light = str((market_regime or {}).get("light") or "🟡黃燈")
                asym_res = run_daily_asymmetry_pipeline(
                    signal_date=today.isoformat(),
                    prices_df=report_files["prices"],
                    early_radar_df=er_df,
                    alignment_df=report_files["alignment_signals"],
                    market_light=asym_light,
                    benchmark_close=asym_bench_series,
                    config=config,
                    output_dir=output_root,
                    lake_store=lake_store,
                    dry_run=False,
                )
                if asym_res.get("paths", {}).get("watchlist_md"):
                    report_paths["asymmetry_watchlist"] = asym_res["paths"]["watchlist_md"]
                print(
                    f"[asymmetry] 盤後獨立清單完成：精選 {asym_res['candidate_count']} 檔"
                    f"（補填 {asym_res['backfill_summary']['days_replayed']} 日）。"
                )
            except Exception:
                logger.warning("盤後非對稱獨立清單執行略過（不影響主流程）", exc_info=True)

        # 型態 A 高點回跌回踩長均線反彈清單（純本地 prices.csv 運算，0 額外 FinMind 額度）
        rebound_signals: pd.DataFrame | None = None
        rebound_failures: pd.DataFrame | None = None
        if bool(config.get("enable_rebound_in_scan_all", True)) and not report_files["prices"].empty:
            try:
                rebound_signals, rebound_failures = scan_rebound_from_prices(
                    report_files["prices"], config=config
                )
                reb_path = daily_directory / f"{today.isoformat()}_rebound_signals.csv"
                reb_fail_path = daily_directory / f"{today.isoformat()}_rebound_failures.csv"
                _atomic_write_csv(rebound_signals, reb_path)
                _atomic_write_csv(rebound_failures, reb_fail_path)
                report_paths["rebound_signals"] = reb_path
                report_paths["rebound_failures"] = reb_fail_path
                print(
                    f"[rebound] 型態 A 反彈清單掃描完成：符合條件 {len(rebound_signals)} 檔"
                    f"（失敗 {len(rebound_failures)} 檔）。"
                )
            except Exception:
                logger.warning("19:00 型態 A 反彈掃描略過（不影響多頭主流程）", exc_info=True)
                rebound_signals = None
                rebound_failures = None

    failures = report_files["failures"]
    alignment_signals = report_files["alignment_signals"]

    # Stage 3: 為入榜訊號股補齊細分產業與同業標籤（失敗不影響主流程）
    tax_frames = [
        df for df in (alignment_signals, rebound_signals) if df is not None and not df.empty
    ]
    if tax_frames:
        try:
            from taxonomy_service import TaxonomyService

            tax_input = (
                pd.concat(tax_frames, ignore_index=True)
                .drop_duplicates(subset=["stock_id"])
                .reset_index(drop=True)
            )
            valid_stock_map = dict(
                zip(
                    stock_info["stock_id"].astype(str).str.strip(),
                    stock_info["stock_name"].astype(str).str.strip(),
                )
            )
            TaxonomyService(
                cache_path=Path(
                    str(
                        config.get(
                            "taxonomy_cache_path",
                            output_root / ".state" / "stock_taxonomy.json",
                        )
                    )
                ),
                ttl_days=int(config.get("taxonomy_ttl_days", 90)),
                sheet_tab_name=str(
                    config.get("taxonomy_gsheet_tab_name", "08_Stock_Taxonomy")
                ),
            ).ensure_batch(tax_input, valid_stock_map, as_of=today)
        except Exception:
            logger.warning("細分產業知識庫補齊失敗", exc_info=True)

    if config.get("sync_alignment_to_gsheet") or config.get("sync_signals_to_gsheet"):
        tab_name = str(config.get("gsheet_tab_name") or SIGNAL_TRACKER_SHEET_NAME)
        sync_alignment_to_gsheet(
            alignment_signals,
            as_of=today,
            tab_name=tab_name,
            daily_directory=daily_directory,
            replace_date=True,
        )

    if config.get("sync_rebound_to_gsheet") and rebound_signals is not None:
        try:
            rebound_tab = str(config.get("rebound_gsheet_tab_name") or REBOUND_WATCHLIST_SHEET_NAME)
            market_light = str((market_regime or {}).get("light") or "🟡黃燈")
            synced_rebound = sync_rebound_watchlist_to_gsheet(
                rebound_signals,
                as_of=today,
                market_light=market_light,
                ai_results=None,
                audit_records=None,
                tab_name=rebound_tab,
                replace_date=True,
            )
            print(f"[rebound] 已同步 {synced_rebound} 筆反彈初選標的至 Google Sheets [{rebound_tab}]。")
        except Exception:
            logger.warning("19:00 同步 Rebound_Watchlist 失敗（略過，不影響主流程）", exc_info=True)

    # SASD v6.2.0：盤後自動回填 signal_audit_log 之 T+1~T+10 實盤路徑（含速率控管之 FinMind 備援）並同步 Google Sheets
    if config.get("enable_signal_audit"):
        try:
            run_signal_audit_backfill(
                config,
                as_of=today,
                daily_directory=daily_directory,
                extra_prices_df=report_files["prices"],
                loader=loader,
                limiter=limiter,
                sync_gsheet=bool(config.get("sync_alignment_to_gsheet") or config.get("sync_signals_to_gsheet")),
            )
        except Exception:
            logger.warning("盤後事後審計 (signal_audit) 回填略過", exc_info=True)

    # SASD v6.2.0：先發布戰情總部網頁再發 Discord，確保點開連結即為最新資料
    if config.get("enable_portal_publish"):
        try:
            from portal_publisher import publish_portal_data

            publish_portal_data(
                config,
                as_of=today,
                output_root=output_root,
                commit_message=f"Update quant portal 19:00 scan ({today.isoformat()})",
            )
        except Exception:
            logger.warning("19:00 戰情總部發布失敗（略過，不影響主流程）", exc_info=True)

    if config["post_alignment_to_discord"]:
        bot_token = (
            os.getenv("DISCORD_TOKEN") or os.getenv("BOT_TOKEN") or ""
        ).strip()
        target_channel = str(
            config.get("alignment_channel_id")
            or config.get("stock_channel_id")
            or os.getenv("ALIGNMENT_SIGNALS_CHANNEL_ID")
            or os.getenv("STOCK_CHANNEL_ID")
            or ""
        ).strip()
        post_alignment_report_to_discord(
            alignment_signals,
            channel_id=target_channel,
            bot_token=bot_token,
            as_of=today,
            failed_count=len(failures) + len(failed_groups),
            market_regime=market_regime,
            compact=bool(config.get("discord_compact_mode", False)),
        )

    if config.get("post_rebound_to_discord") and rebound_signals is not None:
        try:
            bot_token = (
                os.getenv("DISCORD_TOKEN") or os.getenv("BOT_TOKEN") or ""
            ).strip()
            rebound_channel = str(
                config.get("rebound_channel_id")
                or config.get("alignment_channel_id")
                or config.get("stock_channel_id")
                or os.getenv("ALIGNMENT_SIGNALS_CHANNEL_ID")
                or os.getenv("STOCK_CHANNEL_ID")
                or ""
            ).strip()
            post_rebound_report_to_discord(
                rebound_signals,
                channel_id=rebound_channel,
                bot_token=bot_token,
                as_of=today,
                failed_count=0 if rebound_failures is None else len(rebound_failures),
                market_regime=market_regime,
                ai_executed=False,
                compact=bool(config.get("discord_compact_mode", False)),
            )
        except Exception:
            logger.warning("19:00 推播型態 A 反彈清單快報失敗（略過，不影響主流程）", exc_info=True)

    _cleanup_old_daily_reports(
        daily_directory, today, int(config["local_retention_days"])
    )
    return report_paths, len(failures), len(alignment_signals), len(failed_groups)


SIGNAL_CSV_COLUMNS = [
    "market",
    "industry_category",
    "stock_id",
    "stock_name",
    "date",
    "close",
    "MA3",
    "MA17",
    "MA45",
    "MA117",
    "MA189",
    "gap_percent",
    "signal",
    "ma17_trend",
    "vol_lots",
    "vol_ma5_lots",
    "vol_ma20_lots",
    "vol_status",
    "bias17_pct",
    "close_strength",
    "day_ret_pct",
    "rs_20d_pct",
    "med_vol_20d_lots",
    "med_turnover_20d_yi",
]
ALIGNMENT_CSV_COLUMNS = [
    "MA17_MA45_gap_percent" if column == "gap_percent" else column
    for column in SIGNAL_CSV_COLUMNS
]


def recalc_signals_from_prices(
    prices: pd.DataFrame,
    *,
    config: Mapping[str, object] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """純本地運算：以已存檔的 prices.csv（內含完整均線與成交量）重新套用訊號規則。

    不呼叫 FinMind API；prices.csv 內的 MA3~MA189 為盤後掃描以近一年資料算好的值，
    因此直接沿用，不在截短後的半年視窗內重算（否則 MA189 會變空值）。
    """
    signals: list[dict[str, object]] = []
    alignments: list[dict[str, object]] = []
    if prices.empty:
        return (
            pd.DataFrame(columns=SIGNAL_CSV_COLUMNS),
            pd.DataFrame(columns=ALIGNMENT_CSV_COLUMNS),
        )

    cfg = config or {}
    benchmark_id = str(cfg.get("market_benchmark_id") or "TAIEX")
    benchmark_ids = {"TAIEX", "TPEx", "OTC", benchmark_id}
    tiers_cfg = (
        cfg.get("liquidity_tiers")
        if (str(cfg.get("volume_filter_mode", "")) == "tiered_and" and isinstance(cfg.get("liquidity_tiers"), list))
        else None
    )
    min_price_val = (
        float(cfg["min_stock_price_twd"])
        if isinstance(cfg.get("min_stock_price_twd"), (int, float))
        and not isinstance(cfg.get("min_stock_price_twd"), bool)
        else None
    )

    frame = prices.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame = frame.dropna(subset=["date"]).sort_values(["stock_id", "date"])
    bench_close = _extract_benchmark_series(frame, benchmark_id)
    sig_opts = _signal_kwargs_from_config(config, benchmark_close=bench_close)

    for stock_id, group in frame.groupby("stock_id", sort=False):
        sid = str(stock_id).strip()
        if sid in benchmark_ids:
            continue
        first = group.iloc[0]
        if str(first.get("industry_category", "")).strip() == "大盤":
            continue
        if tiers_cfg is not None and not passes_liquidity_median_guard(
            group,
            float(cfg.get("min_median_turnover_20d_twd", MIN_MEDIAN_TURNOVER_20D_TWD)),
            min_price=min_price_val,
            liquidity_tiers=tiers_cfg,
        ):
            continue
        meta = {
            "market": first.get("market", ""),
            "industry_category": first.get("industry_category", ""),
            "stock_id": sid,
            "stock_name": first.get("stock_name", ""),
        }
        signal = classify_latest_signal(group, **sig_opts)
        if signal is not None:
            signals.append({**meta, **signal})
        alignment = classify_latest_alignment_signal(group, **sig_opts)
        if alignment is not None:
            alignments.append({**meta, **alignment})

    return (
        pd.DataFrame(signals, columns=SIGNAL_CSV_COLUMNS),
        pd.DataFrame(alignments, columns=ALIGNMENT_CSV_COLUMNS),
    )


def recalc_from_cache(
    config: Mapping[str, object],
    *,
    as_of: date | None = None,
    output_dir: Path | None = None,
    dry_run: bool = False,
    skip_gsheet: bool = False,
    skip_discord: bool = False,
) -> pd.DataFrame:
    """讀取 {date}_prices.csv 秒級重算訊號，並（非 dry-run 時）覆寫 CSV／Sheets／Discord。"""
    today = as_of or _today_in_taipei()
    output_root = output_dir or Path(str(config["output_directory"]))
    daily_directory = output_root / "daily"
    prices_path = daily_directory / f"{today.isoformat()}_prices.csv"
    if not prices_path.is_file():
        raise FileNotFoundError(
            f"找不到 {prices_path}；請先執行 scan-all 抓取當日日線資料。"
        )

    prices = pd.read_csv(prices_path, dtype={"stock_id": str})
    signals, alignments = recalc_signals_from_prices(prices, config=config)
    print(
        f"[recalc] 讀取 {prices_path.name}（{prices['stock_id'].nunique()} 檔）；"
        f"均線排列清單 {len(alignments)} 檔。"
    )
    if not alignments.empty:
        display_columns = [
            "stock_id",
            "stock_name",
            "signal",
            "MA17_MA45_gap_percent",
            "vol_status",
        ]
        print(alignments[display_columns].to_string(index=False))

    if not alignments.empty and not dry_run:
        try:
            from taxonomy_service import TaxonomyService

            stock_map = dict(
                zip(
                    prices["stock_id"].astype(str).str.strip(),
                    prices["stock_name"].astype(str).str.strip()
                    if "stock_name" in prices.columns
                    else prices["stock_id"].astype(str).str.strip(),
                )
            )
            tax_path = Path(
                str(
                    config.get(
                        "taxonomy_cache_path",
                        output_root / ".state" / "stock_taxonomy.json",
                    )
                )
            )
            TaxonomyService(
                cache_path=tax_path,
                ttl_days=int(config.get("taxonomy_ttl_days", 90)),
                sheet_tab_name=str(
                    config.get("taxonomy_gsheet_tab_name", "08_Stock_Taxonomy")
                ),
            ).ensure_batch(alignments, stock_map, as_of=today)
        except Exception:
            logger.warning("[recalc] 細分產業知識庫補齊失敗", exc_info=True)

    if dry_run:
        print("[recalc] --dry-run：未寫入任何檔案、Google Sheets 與 Discord。")
        return alignments

    _atomic_write_csv(
        alignments, daily_directory / f"{today.isoformat()}_alignment_signals.csv"
    )
    print(f"[recalc] 已覆寫 {today.isoformat()}_alignment_signals.csv。")

    if (config.get("sync_alignment_to_gsheet") or config.get("sync_signals_to_gsheet")) and not skip_gsheet:
        tab_name = str(config.get("gsheet_tab_name") or SIGNAL_TRACKER_SHEET_NAME)
        tracker_source = _ensure_tracker_signal_columns(alignments)
        rows = sync_alignment_to_gsheet(
            tracker_source,
            as_of=today,
            tab_name=tab_name,
            daily_directory=daily_directory,
            replace_date=True,
        )
        print(f"[recalc] 已覆寫 Google Sheets [{tab_name}] 今日資料（共 {rows} 筆紀錄）。")

    if config.get("post_alignment_to_discord") and not skip_discord:
        failures_path = daily_directory / f"{today.isoformat()}_failures.csv"
        failed_count = 0
        if failures_path.is_file():
            try:
                failed_count = len(pd.read_csv(failures_path))
            except pd.errors.EmptyDataError:
                failed_count = 0
        bot_token = (
            os.getenv("DISCORD_TOKEN") or os.getenv("BOT_TOKEN") or ""
        ).strip()
        target_channel = str(
            config.get("alignment_channel_id")
            or config.get("stock_channel_id")
            or os.getenv("ALIGNMENT_SIGNALS_CHANNEL_ID")
            or os.getenv("STOCK_CHANNEL_ID")
            or ""
        ).strip()
        post_alignment_report_to_discord(
            alignments,
            channel_id=target_channel,
            bot_token=bot_token,
            as_of=today,
            failed_count=failed_count,
        )
        print("[recalc] 已重發 Discord 均線快報。")
    return alignments


def init_universe_registry(
    loader: DataLoader,
    stock_info: pd.DataFrame,
    config: Mapping[str, object],
    *,
    output_dir: Path | None = None,
    as_of: date | None = None,
    request_limiter: FinMindRequestLimiter | None = None,
    skip_recent_days: int = 7,
    stale_days: int = 15,
) -> dict[str, object]:
    """以 FinMind 近 30 日日線初始化 stock_universe_registry.json（支援中斷續傳）。

    - registry 內 last_seen 在 skip_recent_days 內者自動跳過。
    - 無日線或最後交易日距今 > stale_days 者標記為 DELISTED。
    - 計算近 20 日均量寫入 vol_ma20_lots 與 vol_history_20d。
    """
    from taxonomy_service import (
        FOUR_DIGIT_RE,
        _atomic_write_json,
        load_universe_registry,
    )

    today = as_of or _today_in_taipei()
    output_root = output_dir or Path(str(config["output_directory"]))
    registry_path = Path(
        str(
            config.get(
                "universe_registry_path",
                output_root / ".state" / "stock_universe_registry.json",
            )
        )
    )
    limiter = request_limiter or FinMindRequestLimiter(
        output_root / ".state" / "finmind_request_history.sqlite3",
        int(config["max_requests_per_hour"]),
        float(config["min_request_interval_seconds"]),
    )
    registry = load_universe_registry(registry_path)
    stocks_map: dict[str, dict[str, object]] = registry.setdefault("stocks", {})
    start_date = (pd.Timestamp(today) - pd.Timedelta(days=45)).strftime("%Y-%m-%d")

    candidates = stock_info.drop_duplicates(subset=["stock_id"])
    processed = skipped = delisted = 0
    with _rate_limit_finmind_http_requests(limiter, only_hosts=("finmindtrade.com",)):
        for row in candidates.itertuples(index=False):
            sid = str(row.stock_id).strip()
            if not FOUR_DIGIT_RE.match(sid):
                continue
            if str(row.industry_category).strip() in EXCLUDED_INDUSTRY_CATEGORIES.union(
                config.get("excluded_industry_categories", [])
            ):
                continue
            entry = stocks_map.get(sid)
            last_seen = str((entry or {}).get("last_seen", "")).strip()
            if last_seen:
                try:
                    if (today - date.fromisoformat(last_seen)).days <= skip_recent_days:
                        skipped += 1
                        continue
                except ValueError:
                    pass
            try:
                prices = _fetch_stock_prices(loader, sid, start_date, today.isoformat())
            except Exception:
                logger.warning("init-universe 抓取 %s 失敗", sid, exc_info=True)
                continue
            entry = stocks_map.setdefault(
                sid,
                {
                    "stock_name": str(row.stock_name).strip(),
                    "industry_category": str(row.industry_category).strip(),
                    "status": "ACTIVE",
                    "missing_count": 0,
                    "vol_history_20d": [],
                    "vol_ma20_lots": 0.0,
                    "latest_vol_lots": 0.0,
                    "latest_turnover_twd": 0.0,
                    "last_seen": "",
                },
            )
            entry["stock_name"] = str(row.stock_name).strip()
            entry["industry_category"] = str(row.industry_category).strip()
            last_trade: date | None = None
            if prices is not None and not prices.empty:
                frame = prices.sort_values("date")
                last_trade = pd.Timestamp(frame["date"].iloc[-1]).date()
            if last_trade is None or (today - last_trade).days > stale_days:
                entry["status"] = "DELISTED"
                entry["reason"] = "init-universe：無近期日線（判定下市/終止買賣）"
                delisted += 1
            else:
                volumes = (
                    pd.to_numeric(frame["Trading_Volume"], errors="coerce")
                    .fillna(0.0)
                    .div(1000.0)
                    .round(2)
                    .tolist()
                )[-20:]
                entry["status"] = "ACTIVE"
                entry["missing_count"] = 0
                entry["vol_history_20d"] = volumes
                entry["vol_ma20_lots"] = round(sum(volumes) / len(volumes), 1)
                entry["latest_vol_lots"] = volumes[-1]
                if "Trading_money" in frame.columns:
                    entry["latest_turnover_twd"] = float(
                        pd.to_numeric(frame["Trading_money"], errors="coerce")
                        .fillna(0.0)
                        .iloc[-1]
                    )
                entry["last_seen"] = last_trade.isoformat()
            processed += 1
            if processed % 25 == 0:
                registry["updated_at"] = datetime.now(TAIPEI_TIMEZONE).isoformat()
                _atomic_write_json(registry_path, registry)  # 斷點續傳

    registry["updated_at"] = datetime.now(TAIPEI_TIMEZONE).isoformat()
    _atomic_write_json(registry_path, registry)
    return {
        "path": registry_path,
        "processed": processed,
        "skipped": skipped,
        "delisted": delisted,
    }


def _make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="使用 FinMind 列出台股市場／產業，並掃描 MA45 與 MA17。"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("list-markets", help="列出上市、上櫃、興櫃與其他類別")
    all_parser = subparsers.add_parser(
        "scan-all", help="依 JSON 設定掃描多個市場及產業並產生日報"
    )
    all_parser.add_argument(
        "--config",
        type=Path,
        default=Path("finmind_scanner.json"),
        help="JSON 設定檔路徑（預設：finmind_scanner.json）",
    )
    all_parser.add_argument(
        "--output-dir",
        type=Path,
        help="覆寫設定檔的 output_directory",
    )

    industries_parser = subparsers.add_parser(
        "list-industries", help="列出台灣產業清單與各產業股票數"
    )
    industries_parser.add_argument(
        "--market",
        choices=[*MARKET_TYPES, "全部"],
        default="全部",
        help="只列出指定市場的產業，預設列出所有市場",
    )

    scan_parser = subparsers.add_parser("scan", help="掃描指定市場與產業")
    scan_parser.add_argument("--market", choices=MARKET_TYPES, required=True)
    scan_parser.add_argument("--industry", required=True, help="完整產業名稱，例如半導體業")
    scan_parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("finmind_reports"),
        help="CSV 輸出資料夾（預設：finmind_reports）",
    )
    scan_parser.add_argument(
        "--post-to-discord",
        action="store_true",
        help="將 MA17/MA45 對 MA117/MA189 特別清單傳至 STOCK_CHANNEL_ID",
    )
    scan_parser.add_argument(
        "--channel-id",
        default=(
            os.getenv("ALIGNMENT_SIGNALS_CHANNEL_ID", "").strip()
            or os.getenv("STOCK_CHANNEL_ID", "").strip()
        ),
        help="Discord 頻道 ID（預設讀取 ALIGNMENT_SIGNALS_CHANNEL_ID 或 STOCK_CHANNEL_ID 環境變數）",
    )
    scan_parser.add_argument(
        "--no-sync-gsheet",
        action="store_true",
        help="停用將均線排列清單同步寫入 Google Sheets MA_Signal_Tracker",
    )

    recalc_parser = subparsers.add_parser(
        "recalc-signals",
        help="秒級重算：不呼叫 FinMind，直接讀當日 prices.csv 重新套用訊號規則（調參／回測用）",
    )
    recalc_parser.add_argument(
        "--config",
        type=Path,
        default=Path("finmind_scanner.json"),
        help="JSON 設定檔路徑（預設：finmind_scanner.json）",
    )
    recalc_parser.add_argument("--date", help="指定日期 YYYY-MM-DD（預設今日）")
    recalc_parser.add_argument("--output-dir", type=Path, help="覆寫設定檔的 output_directory")
    recalc_parser.add_argument(
        "--dry-run", action="store_true", help="只在終端機印出結果，不寫 CSV／Sheets／Discord"
    )
    recalc_parser.add_argument("--no-gsheet", action="store_true", help="不更新 Google Sheets")
    recalc_parser.add_argument("--no-discord", action="store_true", help="不重發 Discord 快報")

    analyze_parser = subparsers.add_parser(
        "analyze-alignment",
        help="AI 嚴選流程：對當日 alignment_signals 做財報/法說分析並由 AI 嚴選進場標的",
    )
    analyze_parser.add_argument(
        "--config",
        type=Path,
        default=Path("finmind_scanner.json"),
        help="JSON 設定檔路徑（預設：finmind_scanner.json）",
    )
    analyze_parser.add_argument("--date", help="指定分析日期 YYYY-MM-DD（預設今日）")
    analyze_parser.add_argument("--force-ai", action="store_true", help="忽略單股 AI 快取，強制重新診斷")
    analyze_parser.add_argument("--dry-run", action="store_true", help="不寫入 Sheets、不推播 Discord，只輸出結果")
    analyze_parser.add_argument(
        "--dump-prompt-only",
        action="store_true",
        help="0-Token 全真預覽：完整執行所有免費/快取資料流並匯出 AI #3 Prompt 至 daily/{date}_preview_trend_prompt.md，不呼叫任何 AI",
    )
    analyze_parser.add_argument("--stocks", help="搭配 --dump-prompt-only 指定預覽股號（逗號分隔，如 3293,2207）")
    analyze_parser.add_argument(
        "--batch",
        dest="batch",
        action="store_true",
        default=None,
        help="強制啟用 Vertex AI Batch（未指定時讀 ai_picker_use_vertex_batch 與 VERTEX_BATCH_ENABLED）",
    )
    analyze_parser.add_argument("--no-batch", dest="batch", action="store_false", help="強制改用即時 API，不使用 Vertex AI Batch")

    init_parser = subparsers.add_parser(
        "init-universe",
        help="初始化全市場 stock_universe_registry.json（近 30 日日線、20 日均量、下市標記；支援斷點續傳）",
    )
    init_parser.add_argument(
        "--config",
        type=Path,
        default=Path("finmind_scanner.json"),
        help="JSON 設定檔路徑（預設：finmind_scanner.json）",
    )
    init_parser.add_argument("--output-dir", type=Path, help="覆寫設定檔的 output_directory")

    rebound_parser = subparsers.add_parser(
        "analyze-rebound",
        help="型態 A 反彈流程：執行型態 A（高點回跌回踩長均線反彈）掃描、寫入 Rebound_Watchlist 並彈性決定是否啟動 AI 嚴選",
    )
    rebound_parser.add_argument(
        "--config",
        type=Path,
        default=Path("finmind_scanner.json"),
        help="JSON 設定檔路徑（預設：finmind_scanner.json）",
    )
    rebound_parser.add_argument("--date", help="指定分析日期 YYYY-MM-DD（預設今日）")
    rebound_parser.add_argument("--output-dir", type=Path, help="覆寫設定檔的 output_directory")
    rebound_parser.add_argument(
        "--run-ai",
        action="store_true",
        help="強制啟動 AI 深度財報診斷與嚴選（預設依設定檔 rebound_auto_run_ai 或第一階段僅輸出清單）",
    )
    rebound_parser.add_argument(
        "--no-ai",
        action="store_true",
        help="強制僅執行量化掃描與推播觀看標的數量，不呼叫 AI 深度診斷",
    )
    rebound_parser.add_argument("--force-ai", action="store_true", help="忽略單股 AI 快取，強制重新診斷")
    rebound_parser.add_argument("--dry-run", action="store_true", help="只在終端機印出結果，不寫入 Sheets 與 Discord")
    rebound_parser.add_argument(
        "--dump-prompt-only",
        action="store_true",
        help="0-Token 全真預覽：完整執行所有免費/快取資料流並匯出反彈 AI #3 Prompt 至 daily/{date}_preview_rebound_prompt.md，不呼叫任何 AI",
    )
    rebound_parser.add_argument("--stocks", help="搭配 --dump-prompt-only 指定預覽股號（逗號分隔，如 3293,2207）")
    rebound_parser.add_argument("--no-gsheet", action="store_true", help="不更新 Google Sheets Rebound_Watchlist")
    rebound_parser.add_argument("--no-discord", action="store_true", help="不推播 Discord 訊息")
    rebound_parser.add_argument(
        "--rescan",
        action="store_true",
        help="忽略盤後掃描已產出之 rebound_signals.csv，強制從 prices.csv 重新計算反彈清單",
    )
    rebound_parser.add_argument(
        "--post-scan-list",
        action="store_true",
        help="即使沿用盤後掃描已產出之清單，仍強制推播一次純量化反彈清單卡片至 Discord",
    )
    rebound_parser.add_argument(
        "--batch",
        dest="batch",
        action="store_true",
        default=None,
        help="強制啟用 Vertex AI Batch（未指定時讀 ai_picker_use_vertex_batch 與 VERTEX_BATCH_ENABLED）",
    )
    rebound_parser.add_argument("--no-batch", dest="batch", action="store_false", help="強制改用即時 API，不使用 Vertex AI Batch")

    nightly_parser = subparsers.add_parser(
        "analyze-all",
        help="夜間 AI 嚴選整合流程：先執行順勢突破 AI 嚴選，完成後自動接棒執行型態 A 反彈 AI 嚴選（兩者錯誤隔離）",
    )
    nightly_parser.add_argument(
        "--config",
        type=Path,
        default=Path("finmind_scanner.json"),
        help="JSON 設定檔路徑（預設：finmind_scanner.json）",
    )
    nightly_parser.add_argument("--date", help="指定分析日期 YYYY-MM-DD（預設今日）")
    nightly_parser.add_argument("--output-dir", type=Path, help="覆寫設定檔的 output_directory")
    nightly_parser.add_argument("--force-ai", action="store_true", help="忽略單股 AI 快取，強制重新診斷")
    nightly_parser.add_argument("--dry-run", action="store_true", help="只在終端機印出結果，不寫入 Sheets 與 Discord")
    nightly_parser.add_argument("--no-gsheet", action="store_true", help="不更新 Google Sheets")
    nightly_parser.add_argument("--no-discord", action="store_true", help="不推播 Discord 訊息")
    nightly_parser.add_argument(
        "--batch",
        dest="batch",
        action="store_true",
        default=None,
        help="強制啟用 Vertex AI Batch（未指定時讀 ai_picker_use_vertex_batch 與 VERTEX_BATCH_ENABLED）",
    )
    nightly_parser.add_argument("--no-batch", dest="batch", action="store_false", help="強制改用即時 API，不使用 Vertex AI Batch")
    nightly_parser.add_argument("--skip-alignment", action="store_true", help="跳過順勢突破 AI 嚴選，僅接跑反彈 AI")
    nightly_parser.add_argument("--skip-rebound", action="store_true", help="跳過型態 A 反彈 AI 嚴選，僅執行順勢 AI")
    nightly_parser.add_argument(
        "--rescan-rebound",
        action="store_true",
        help="反彈階段忽略已產出之 rebound_signals.csv，強制從 prices.csv 重新掃描",
    )
    nightly_parser.add_argument(
        "--post-rebound-scan-list",
        action="store_true",
        help="即使沿用盤後掃描已產出之反彈清單，仍強制推播一次純量化反彈清單卡片至 Discord",
    )

    audit_parser = subparsers.add_parser(
        "audit-signals",
        help="SASD v5.4.0 Phase 3：盤後回填 signal_audit.db 事後績效、同步 Signal_Audit_Log 並產出審計週報",
    )
    audit_parser.add_argument(
        "--config",
        type=Path,
        default=Path("finmind_scanner.json"),
        help="JSON 設定檔路徑（預設：finmind_scanner.json）",
    )
    audit_parser.add_argument("--date", help="指定審計基準日期 YYYY-MM-DD（預設今日）")
    audit_parser.add_argument("--db-path", type=Path, help="覆寫 signal_audit.db 路徑")
    audit_parser.add_argument("--weekly-summary", action="store_true", help="輸出 Weekly Quantitative Audit Summary")
    audit_parser.add_argument("--post-to-discord", action="store_true", help="將審計週報推播至 Discord")
    audit_parser.add_argument("--no-gsheet", action="store_true", help="不同步 Google Sheets Signal_Audit_Log")
    audit_parser.add_argument("--dry-run", action="store_true", help="僅顯示審計摘要，不同步 Sheets / Discord")

    portal_parser = subparsers.add_parser(
        "publish-portal",
        help="SASD v6.2.0 Step 3：打包近 30 個交易日戰情總部 JSON 並透過 GitHub Git Trees API 單次發布與清理舊檔",
    )
    portal_parser.add_argument(
        "--config",
        type=Path,
        default=Path("finmind_scanner.json"),
        help="JSON 設定檔路徑（預設：finmind_scanner.json）",
    )
    portal_parser.add_argument("--date", help="指定發布基準日期 YYYY-MM-DD（預設今日）")
    portal_parser.add_argument("--output-dir", type=Path, help="覆寫 finmind_reports 根目錄")
    portal_parser.add_argument("--dry-run", action="store_true", help="僅於本地 finmind_reports/portal 產出預覽 JSON，不上傳 GitHub")

    # --- SASD v6.5.0：本地全市場資料湖 (PLAN 2) ＋ 早期潛伏雷達與回測實驗室 (PLAN 3) ---
    lsd_parser = subparsers.add_parser(
        "lake-sync-daily",
        help="SASD v6.5.0：抓取單日免費 TWSE/TPEx 全市場日K、法人、資券、估值與公告寫入本地 SQLite 資料湖",
    )
    lsd_parser.add_argument("--config", type=Path, default=Path("finmind_scanner.json"))
    lsd_parser.add_argument("--date", help="指定交易日 YYYY-MM-DD（預設今日）")
    lsd_parser.add_argument("--db-path", type=Path, help="覆寫 market_lake.sqlite3 路徑")
    lsd_parser.add_argument("--delay", type=float, default=1.4, help="per-host 請求間隔秒數（預設 1.4）")
    lsd_parser.add_argument("--with-monthly-rev", action="store_true", help="同步最新全市場上市/上櫃月營收")
    lsd_parser.add_argument("--with-tdcc", action="store_true", help="同步最新 TDCC 週集保大戶分散表")
    lsd_parser.add_argument("--no-actions", action="store_true", help="略過近 30 日除權息／減資表同步")
    lsd_parser.add_argument("--no-alerts", action="store_true", help="略過注意／處置股名單同步")

    lbf_parser = subparsers.add_parser(
        "lake-backfill",
        help="SASD v6.5.0：斷點續傳回補歷史全市場免費數據（TWSE/TPEx），預設 2 年（可隨時 Ctrl+C 續跑）",
    )
    lbf_parser.add_argument("--config", type=Path, default=Path("finmind_scanner.json"))
    lbf_parser.add_argument("--years", type=float, default=2.0, help="回補年數（預設 2.0）")
    lbf_parser.add_argument("--from-date", help="起始日 YYYY-MM-DD（優先於 --years）")
    lbf_parser.add_argument("--to-date", help="結束日 YYYY-MM-DD（預設今日）")
    lbf_parser.add_argument("--db-path", type=Path, help="覆寫 market_lake.sqlite3 路徑")
    lbf_parser.add_argument("--delay", type=float, default=1.5, help="per-host 禮貌限速秒數（預設 1.5，避開 TPEx WAF）")
    lbf_parser.add_argument("--datasets", default="bars,inst,margin,val", help="回補資料集（逗號分隔：bars,inst,margin,val）")
    lbf_parser.add_argument("--no-actions", action="store_true", help="略過除權息／減資表同步與前複權重算")

    lss_parser = subparsers.add_parser(
        "lake-sync-sheets",
        help="SASD v6.5.0：唯讀鏡像公用 Google Sheet（月營收/季報/股利/歷史訊號/Signal_Audit_Log）至本地資料湖",
    )
    lss_parser.add_argument("--config", type=Path, default=Path("finmind_scanner.json"))
    lss_parser.add_argument("--db-path", type=Path, help="覆寫 market_lake.sqlite3 路徑")
    lss_parser.add_argument(
        "--include-private",
        action="store_true",
        help="同時唯讀鏡像個人台新 Google Sheet 至獨立隔離之 data/private_trades_local.sqlite3（不含 account_no）",
    )
    lss_parser.add_argument("--private-db-path", type=Path, help="覆寫 private_trades_local.sqlite3 路徑")

    lst_parser = subparsers.add_parser(
        "lake-status",
        help="SASD v6.5.0：檢視本地 market_lake.sqlite3 各表筆數、日期區間與秒級掃描就緒狀態",
    )
    lst_parser.add_argument("--config", type=Path, default=Path("finmind_scanner.json"))
    lst_parser.add_argument("--db-path", type=Path, help="覆寫 market_lake.sqlite3 路徑")

    er_parser = subparsers.add_parser(
        "early-radar",
        help="SASD v6.5.0：執行三軌「起漲前」早期潛伏雷達（A 營收籌碼 / B VCP 壓縮 / C 底部翻揚）",
    )
    er_parser.add_argument("--config", type=Path, default=Path("finmind_scanner.json"))
    er_parser.add_argument("--date", help="指定基準日 YYYY-MM-DD（預設今日）")
    er_parser.add_argument("--output-dir", type=Path, help="覆寫 output_directory")
    er_parser.add_argument("--db-path", type=Path, help="覆寫 market_lake.sqlite3 路徑")
    er_parser.add_argument("--dry-run", action="store_true", help="僅印出結果，不寫入 CSV")

    bt_parser = subparsers.add_parser(
        "backtest-lab",
        help="SASD v6.5.0：無未來函數量化回測、飆股前兆指紋逆向工程與 AI／行為審計實驗室",
    )
    bt_parser.add_argument("lab_action", choices=["mine-winners", "compare-strategies", "audit-ai"])
    bt_parser.add_argument("--config", type=Path, default=Path("finmind_scanner.json"))
    bt_parser.add_argument("--db-path", type=Path, help="覆寫 market_lake.sqlite3 路徑")
    bt_parser.add_argument("--from-date", help="回測起始日 YYYY-MM-DD")
    bt_parser.add_argument("--to-date", help="回測結束日 YYYY-MM-DD")
    bt_parser.add_argument("--friction-pct", type=float, default=0.585, help="雙邊摩擦成本 %%（預設 0.585）")
    bt_parser.add_argument("--step-days", type=int, default=1, help="策略回測取樣步長（預設 1 每日；設 2~5 可加速）")
    bt_parser.add_argument("--min-gain-pct", type=float, default=20.0, help="mine-winners 20 日漲幅門檻 %%（預設 20）")
    bt_parser.add_argument("--max-dd-pct", type=float, default=-8.0, help="mine-winners 期間最大回撤下限 %%（預設 -8）")
    bt_parser.add_argument("--include-private", action="store_true", help="audit-ai 附掛個人隔離 DB 行為復盤（另存 PRIVATE_ 檔）")
    bt_parser.add_argument("--private-db-path", type=Path, help="覆寫 private_trades_local.sqlite3 路徑")
    bt_parser.add_argument("--output", type=Path, help="覆寫輸出 Markdown 報告路徑")

    # --- 非對稱／高凸性獨立策略線 CLI（0 Token，完全隔離於既有主線） ---
    ascan_parser = subparsers.add_parser(
        "asymmetry-scan",
        help="產出每日非對稱波段潛伏獨立清單並回填本地紙上複盤帳本（不影響現有主線）",
    )
    ascan_parser.add_argument("--config", type=Path, default=Path("finmind_scanner.json"))
    ascan_parser.add_argument("--date", help="指定基準日 YYYY-MM-DD（預設今日）")
    ascan_parser.add_argument("--output-dir", type=Path, help="覆寫 output_directory")
    ascan_parser.add_argument("--db-path", type=Path, help="覆寫 market_lake.sqlite3 路徑")
    ascan_parser.add_argument("--ledger-db-path", type=Path, help="覆寫 asymmetry_ledger.sqlite3 路徑")
    ascan_parser.add_argument("--dry-run", action="store_true", help="僅於終端機預覽，不寫入帳本與檔案")
    ascan_parser.add_argument("--post-discord", action="store_true", help="強制推播至設定之獨立 Discord 頻道")

    abt_parser = subparsers.add_parser(
        "asymmetry-backtest",
        help="以本地資料湖執行無未來函數非對稱策略回測（全訊號 R 分佈＋加碼消融＋模擬資金池）",
    )
    abt_parser.add_argument("--config", type=Path, default=Path("finmind_scanner.json"))
    abt_parser.add_argument("--db-path", type=Path, help="覆寫 market_lake.sqlite3 路徑")
    abt_parser.add_argument("--from-date", help="回測起始日 YYYY-MM-DD")
    abt_parser.add_argument("--to-date", help="回測結束日 YYYY-MM-DD")
    abt_parser.add_argument("--friction-pct", type=float, default=0.585, help="雙邊摩擦成本 %%（預設 0.585）")
    abt_parser.add_argument("--output", type=Path, help="覆寫輸出 Markdown 報告路徑")

    arev_parser = subparsers.add_parser(
        "asymmetry-review",
        help="補填本地非對稱紙上複盤帳本至指定日期並輸出個人複盤報表",
    )
    arev_parser.add_argument("--config", type=Path, default=Path("finmind_scanner.json"))
    arev_parser.add_argument("--date", help="指定複盤基準日 YYYY-MM-DD（預設今日）")
    arev_parser.add_argument("--output-dir", type=Path, help="覆寫 output_directory")
    arev_parser.add_argument("--db-path", type=Path, help="覆寫 market_lake.sqlite3 路徑")
    arev_parser.add_argument("--ledger-db-path", type=Path, help="覆寫 asymmetry_ledger.sqlite3 路徑")
    arev_parser.add_argument("--dry-run", action="store_true", help="僅檢視現況，不執行補填與寫檔")
    return parser


def run_signal_audit_backfill(
    config: Mapping[str, object],
    *,
    as_of: date | None = None,
    daily_directory: Path | None = None,
    extra_prices_df: pd.DataFrame | None = None,
    loader: DataLoader | None = None,
    limiter: FinMindRequestLimiter | None = None,
    db_path: Path | None = None,
    sync_gsheet: bool = True,
    emit_weekly_summary: bool = False,
    post_discord: bool = False,
) -> dict[str, Any]:
    """執行 `SignalAuditStore` 盤後 T+1~T+10 路徑回填、Google Sheets 同步與週報輸出。"""
    from signal_audit_service import (
        DEFAULT_AUDIT_DB_PATH,
        SIGNAL_AUDIT_GSHEET_TAB,
        SignalAuditStore,
        build_local_and_finmind_bars_fetcher,
        format_weekly_summary_markdown,
    )

    today = as_of or _today_in_taipei()
    output_root = Path(str(config.get("output_directory") or "finmind_reports"))
    daily_dir = daily_directory or (output_root / "daily")
    resolved_db = db_path or Path(str(config.get("signal_audit_db_path") or DEFAULT_AUDIT_DB_PATH))
    tab_name = str(config.get("signal_audit_gsheet_tab_name") or SIGNAL_AUDIT_GSHEET_TAB)

    store = SignalAuditStore(resolved_db)
    fetcher = build_local_and_finmind_bars_fetcher(
        daily_dir, loader=loader, extra_prices_df=extra_prices_df
    )
    if loader is not None:
        resolved_limiter = limiter or FinMindRequestLimiter(
            output_root / ".state" / "finmind_request_history.sqlite3",
            int(config.get("max_requests_per_hour") or DEFAULT_MAX_REQUESTS_PER_HOUR),
            float(config.get("min_request_interval_seconds") or DEFAULT_MIN_REQUEST_INTERVAL_SECONDS),
        )
        with _rate_limit_finmind_http_requests(resolved_limiter, only_hosts=("finmindtrade.com",)):
            updated_count = store.backfill_pending(fetcher)
    else:
        updated_count = store.backfill_pending(fetcher)
    synced_rows = store.sync_to_gsheet(tab_name=tab_name) if sync_gsheet else 0

    is_friday = today.weekday() == 4
    summary = store.build_weekly_summary()
    summary_md = ""
    if emit_weekly_summary or is_friday:
        summary_md = format_weekly_summary_markdown(summary, as_of_str=today.isoformat())
        if post_discord and summary_md:
            bot_token = (os.getenv("DISCORD_TOKEN") or os.getenv("BOT_TOKEN") or "").strip()
            channel_id = str(config.get("stock_channel_id") or os.getenv("STOCK_CHANNEL_ID") or "").strip()
            if bot_token and channel_id.isdigit():
                req = Request(
                    f"{DISCORD_API_BASE_URL}/channels/{channel_id}/messages",
                    data=json.dumps({"content": summary_md, "flags": 4}, ensure_ascii=False).encode("utf-8"),
                    headers={
                        "Authorization": f"Bot {bot_token}",
                        "Content-Type": "application/json",
                        "User-Agent": "DiscordService (signal audit)",
                    },
                    method="POST",
                )
                with urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS):  # noqa: S310
                    pass

    return {
        "updated_count": updated_count,
        "synced_rows": synced_rows,
        "summary": summary,
        "summary_markdown": summary_md,
    }


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.ERROR, format="%(levelname)s: %(message)s")
    load_dotenv()
    args = _make_parser().parse_args(argv)
    api_token = os.getenv("FINMIND_API_TOKEN", "").strip()

    try:
        if args.command == "analyze-alignment":
            if getattr(args, "dump_prompt_only", False):
                from alignment_ai_picker import dump_strategic_layout_prompt_only

                sids = [s.strip() for s in str(args.stocks or "").split(",") if s.strip()] or None
                dump_strategic_layout_prompt_only(
                    config_path=args.config,
                    target_date=args.date,
                    selection_mode="trend",
                    stock_ids=sids,
                )
                return 0
            from alignment_ai_picker import run_from_cli

            return run_from_cli(
                config_path=args.config,
                target_date=args.date,
                force_ai=args.force_ai,
                dry_run=args.dry_run,
                use_batch=args.batch,
            )

        if args.command == "analyze-rebound":
            if getattr(args, "dump_prompt_only", False):
                from alignment_ai_picker import dump_strategic_layout_prompt_only

                sids = [s.strip() for s in str(args.stocks or "").split(",") if s.strip()] or None
                dump_strategic_layout_prompt_only(
                    config_path=args.config,
                    target_date=args.date,
                    selection_mode="rebound",
                    stock_ids=sids,
                    output_dir=args.output_dir,
                )
                return 0
            from alignment_ai_picker import run_rebound_from_cli

            return run_rebound_from_cli(
                config_path=args.config,
                target_date=args.date,
                output_dir=args.output_dir,
                run_ai=True if args.run_ai else (False if args.no_ai else None),
                force_ai=args.force_ai,
                dry_run=args.dry_run,
                skip_gsheet=args.no_gsheet,
                skip_discord=args.no_discord,
                use_batch=args.batch,
                rescan=bool(getattr(args, "rescan", False)),
                post_scan_list=True if getattr(args, "post_scan_list", False) else None,
            )

        if args.command == "analyze-all":
            from alignment_ai_picker import run_nightly_ai_from_cli

            return run_nightly_ai_from_cli(
                config_path=args.config,
                target_date=args.date,
                output_dir=args.output_dir,
                force_ai=args.force_ai,
                dry_run=args.dry_run,
                skip_gsheet=args.no_gsheet,
                skip_discord=args.no_discord,
                use_batch=args.batch,
                skip_alignment=bool(getattr(args, "skip_alignment", False)),
                skip_rebound=bool(getattr(args, "skip_rebound", False)),
                rescan_rebound=bool(getattr(args, "rescan_rebound", False)),
                post_rebound_scan_list=(
                    True if getattr(args, "post_rebound_scan_list", False) else None
                ),
            )

        if args.command == "recalc-signals":
            config = load_scan_config(args.config)
            recalc_from_cache(
                config,
                as_of=date.fromisoformat(args.date) if args.date else None,
                output_dir=args.output_dir,
                dry_run=args.dry_run,
                skip_gsheet=args.no_gsheet,
                skip_discord=args.no_discord,
            )
            return 0

        if args.command == "audit-signals":
            config = load_scan_config(args.config)
            as_of_dt = date.fromisoformat(args.date) if args.date else _today_in_taipei()
            loader_opt = DataLoader(token=api_token) if (api_token and not args.dry_run) else None
            audit_res = run_signal_audit_backfill(
                config,
                as_of=as_of_dt,
                loader=loader_opt,
                db_path=args.db_path,
                sync_gsheet=(not args.no_gsheet and not args.dry_run),
                emit_weekly_summary=True,
                post_discord=(args.post_to_discord and not args.dry_run),
            )
            print(
                f"[audit-signals] 已更新回填 {audit_res['updated_count']} 筆訊號"
                f"｜同步 Google Sheets {audit_res['synced_rows']} 筆。"
            )
            if audit_res["summary_markdown"]:
                print("\n" + audit_res["summary_markdown"])
            return 0

        if args.command == "publish-portal":
            from portal_publisher import publish_portal_data

            config = load_scan_config(args.config)
            as_of_dt = date.fromisoformat(args.date) if args.date else _today_in_taipei()
            pub_cfg = dict(config)
            pub_cfg["enable_portal_publish"] = True
            res = publish_portal_data(
                pub_cfg,
                as_of=as_of_dt,
                output_root=args.output_dir,
                dry_run=bool(args.dry_run),
                raise_on_error=True,
            )
            if args.dry_run:
                print(
                    f"[publish-portal] --dry-run 完成：共打包 {res.get('dates_count', 0)} 個交易日"
                    f"（{res.get('files_count', 0)} 個檔案）至 {res.get('mirror_dir')}。"
                )
            else:
                print(
                    f"[publish-portal] 發布完成：上傳 {len(res.get('uploaded', []))} 檔、"
                    f"略過未變更 {len(res.get('skipped_unchanged', []))} 檔、"
                    f"清理過期 {len(res.get('deleted', []))} 檔｜Commit: {res.get('commit_sha', '')[:8]}"
                    + (f"｜網址：{res.get('portal_url')}" if res.get("portal_url") else "")
                )
            return 0

        if args.command == "lake-status":
            from market_lake import DEFAULT_MARKET_LAKE_PATH, MarketLakeStore

            config = load_scan_config(args.config)
            db_p = args.db_path or Path(str(config.get("market_lake_db_path") or DEFAULT_MARKET_LAKE_PATH))
            store = MarketLakeStore(db_p)
            st = store.status_summary()
            min_days = int(config.get("market_lake_min_trading_days", 200))
            ready = "✅ 已就緒（19:00 將啟用秒級本地掃描）" if st["full_trading_days"] >= min_days else f"⏳ 累積中（{st['full_trading_days']}/{min_days} 個完整交易日）"
            print(f"[lake-status] DB: {st['db_path']} ({st['size_mb']} MB)")
            print(f"  日期區間：{st['min_date'] or '-'} ~ {st['max_date'] or '-'}（共 {st['distinct_bar_dates']} 日｜完整日 {st['full_trading_days']}）")
            print(f"  已下市保留股數：{st['delisted_stocks']} 檔｜秒級掃描狀態：{ready}")
            for tbl, cnt in st["tables"].items():
                print(f"    - {tbl:22s}: {cnt:,} rows")
            return 0

        if args.command == "lake-sync-daily":
            from market_lake import DEFAULT_MARKET_LAKE_PATH, MarketLakeStore, RateLimitedSession

            config = load_scan_config(args.config)
            db_p = args.db_path or Path(str(config.get("market_lake_db_path") or DEFAULT_MARKET_LAKE_PATH))
            as_of_dt = date.fromisoformat(args.date) if args.date else _today_in_taipei()
            store = MarketLakeStore(db_p, http=RateLimitedSession(min_delay_sec=args.delay))
            res = store.sync_daily(
                as_of_dt,
                with_monthly_rev=bool(args.with_monthly_rev),
                with_tdcc=bool(args.with_tdcc),
                with_actions=(not args.no_actions),
                with_alerts=(not args.no_alerts),
            )
            print(f"[lake-sync-daily] {as_of_dt.isoformat()} 完成：{res} → {db_p}")
            return 0

        if args.command == "lake-backfill":
            from market_lake import DEFAULT_MARKET_LAKE_PATH, MarketLakeStore, RateLimitedSession

            config = load_scan_config(args.config)
            db_p = args.db_path or Path(str(config.get("market_lake_db_path") or DEFAULT_MARKET_LAKE_PATH))
            end_dt = date.fromisoformat(args.to_date) if args.to_date else _today_in_taipei()
            start_dt = (
                date.fromisoformat(args.from_date)
                if args.from_date
                else (end_dt - timedelta(days=int(round(float(args.years) * 365.25))))
            )
            ds_list = [d.strip() for d in str(args.datasets).split(",") if d.strip()]
            store = MarketLakeStore(db_p, http=RateLimitedSession(min_delay_sec=args.delay))
            print(
                f"[lake-backfill] 開始斷點續傳回補：{start_dt.isoformat()} ~ {end_dt.isoformat()}"
                f"｜datasets={ds_list}｜delay={args.delay}s → {db_p}"
            )

            def _cb(i: int, tot: int, iso: str, cnts: Mapping[str, int]) -> None:
                print(f"  [{i}/{tot}] {iso} -> {dict(cnts)}", flush=True)

            totals = store.backfill_range(
                start_dt,
                end_dt,
                datasets=ds_list,
                include_actions=(not args.no_actions),
                progress_callback=_cb,
            )
            print(f"[lake-backfill] 完成彙總：{totals}")
            return 0

        if args.command == "lake-sync-sheets":
            from market_lake import (
                DEFAULT_MARKET_LAKE_PATH,
                DEFAULT_PRIVATE_TRADES_PATH,
                MarketLakeStore,
                mirror_private_taishin_sheet,
            )

            config = load_scan_config(args.config)
            db_p = args.db_path or Path(str(config.get("market_lake_db_path") or DEFAULT_MARKET_LAKE_PATH))
            store = MarketLakeStore(db_p)
            pub_counts = store.mirror_public_google_sheet()
            print(f"[lake-sync-sheets] 公用 Google Sheet 鏡像完成：{pub_counts} → {db_p}")
            if args.include_private:
                priv_p = args.private_db_path or DEFAULT_PRIVATE_TRADES_PATH
                priv_counts = mirror_private_taishin_sheet(priv_p)
                print(f"[lake-sync-sheets] 🔒 個人對帳單已隔離鏡像完成：{priv_counts} → {priv_p}（嚴禁上傳）")
            return 0

        if args.command == "early-radar":
            from early_radar import scan_early_radars
            from market_lake import DEFAULT_MARKET_LAKE_PATH, MarketLakeStore

            config = load_scan_config(args.config)
            output_root = args.output_dir or Path(str(config["output_directory"]))
            daily_dir = output_root / "daily"
            as_of_dt = date.fromisoformat(args.date) if args.date else _today_in_taipei()
            db_p = args.db_path or Path(str(config.get("market_lake_db_path") or DEFAULT_MARKET_LAKE_PATH))
            lake_opt = MarketLakeStore(db_p) if db_p.is_file() else None
            prices_path = daily_dir / f"{as_of_dt.isoformat()}_prices.csv"
            if prices_path.is_file():
                prices_df = pd.read_csv(prices_path, dtype={"stock_id": str})
            elif lake_opt is not None and lake_opt.trading_day_count() >= 60:
                f_start = (pd.Timestamp(as_of_dt) - pd.DateOffset(months=INDICATOR_HISTORY_MONTHS)).strftime("%Y-%m-%d")
                prices_df = lake_opt.load_bars_dataframe(f_start, as_of_dt.isoformat(), adjusted=True, include_delisted=False)
            else:
                raise FileNotFoundError(f"找不到 {prices_path} 且本地資料湖交易日不足 60 日。")

            bench_s = None
            if lake_opt is not None:
                f_start = (pd.Timestamp(as_of_dt) - pd.DateOffset(months=INDICATOR_HISTORY_MONTHS)).strftime("%Y-%m-%d")
                idx_s = lake_opt.load_index_close_series(str(config.get("market_benchmark_id") or "TAIEX"), f_start, as_of_dt.isoformat())
                if not idx_s.empty:
                    bench_s = idx_s.reset_index(drop=True)

            er_df = scan_early_radars(
                prices_df,
                as_of=as_of_dt,
                config=config,
                lake_store=lake_opt,
                benchmark_close=bench_s,
            )
            print(f"[early-radar] {as_of_dt.isoformat()} 命中 {len(er_df)} 檔早期潛伏股：")
            if not er_df.empty:
                cols = ["stock_id", "stock_name", "close", "resonance_tag", "radars_hit", "composite_score", "bias17_pct", "rs_20d_pct", "summary_note"]
                print(er_df[[c for c in cols if c in er_df.columns]].head(25).to_string(index=False))
            if not args.dry_run:
                out_csv = daily_dir / f"{as_of_dt.isoformat()}_early_radar_signals.csv"
                _atomic_write_csv(er_df, out_csv)
                print(f"[early-radar] 已寫入 {out_csv}")
            return 0

        if args.command == "backtest-lab":
            from backtest_lab import audit_ai_and_behavior, compare_strategies, mine_winner_fingerprints
            from market_lake import DEFAULT_MARKET_LAKE_PATH, DEFAULT_PRIVATE_TRADES_PATH

            config = load_scan_config(args.config)
            db_p = args.db_path or Path(str(config.get("market_lake_db_path") or DEFAULT_MARKET_LAKE_PATH))
            if args.lab_action == "mine-winners":
                res = mine_winner_fingerprints(
                    db_p,
                    from_date=args.from_date,
                    to_date=args.to_date,
                    min_gain_pct=float(args.min_gain_pct),
                    max_dd_pct=float(args.max_dd_pct),
                    config=config,
                    output_path=args.output,
                )
                print(f"[backtest-lab] 飆股指紋分析完成（{res['winner_events']} 筆事件）→ {res['report_path']}")
            elif args.lab_action == "compare-strategies":
                res = compare_strategies(
                    db_p,
                    from_date=args.from_date,
                    to_date=args.to_date,
                    friction_pct=float(args.friction_pct),
                    sample_step_days=int(args.step_days),
                    config=config,
                    output_path=args.output,
                )
                print(f"[backtest-lab] 策略對決回測完成：{res['records']} → {res['report_path']}")
            else:
                priv_p = (args.private_db_path or DEFAULT_PRIVATE_TRADES_PATH) if args.include_private else None
                res = audit_ai_and_behavior(
                    db_p,
                    private_db_path=priv_p,
                    output_path=args.output,
                )
                print(f"[backtest-lab] AI 審計報告完成（audit={res['audit_rows']} / picks={res['picks_rows']}）→ {res['report_path']}")
            return 0

        if args.command == "asymmetry-scan":
            from asymmetry_engine import classify_index_series_regimes
            from asymmetry_ledger import run_daily_asymmetry_pipeline
            from early_radar import scan_early_radars
            from market_lake import DEFAULT_MARKET_LAKE_PATH, MarketLakeStore

            config = load_scan_config(args.config)
            if args.ledger_db_path:
                config["asymmetry_ledger_db_path"] = str(args.ledger_db_path)
            output_root = args.output_dir or Path(str(config["output_directory"]))
            daily_dir = output_root / "daily"
            as_of_dt = date.fromisoformat(args.date) if args.date else _today_in_taipei()
            dt_iso = as_of_dt.isoformat()
            db_p = args.db_path or Path(str(config.get("market_lake_db_path") or DEFAULT_MARKET_LAKE_PATH))
            lake_opt = MarketLakeStore(db_p) if db_p.is_file() else None

            prices_path = daily_dir / f"{dt_iso}_prices.csv"
            if prices_path.is_file():
                prices_df = pd.read_csv(prices_path, dtype={"stock_id": str})
            elif lake_opt is not None and lake_opt.trading_day_count() >= 60:
                f_start = (pd.Timestamp(as_of_dt) - pd.DateOffset(months=INDICATOR_HISTORY_MONTHS)).strftime("%Y-%m-%d")
                prices_df = lake_opt.load_bars_dataframe(f_start, dt_iso, adjusted=True, include_delisted=False)
            else:
                raise FileNotFoundError(f"找不到 {prices_path} 且本地資料湖交易日不足 60 日。")

            bench_id = str(config.get("market_benchmark_id") or "TAIEX")
            bench_series = None
            if lake_opt is not None:
                f_start = (pd.Timestamp(as_of_dt) - pd.DateOffset(months=INDICATOR_HISTORY_MONTHS)).strftime("%Y-%m-%d")
                idx_s = lake_opt.load_index_close_series(bench_id, f_start, dt_iso)
                if not idx_s.empty:
                    bench_series = idx_s
            if bench_series is None and "stock_id" in prices_df.columns:
                bsub = prices_df[prices_df["stock_id"].astype(str).str.strip() == bench_id].copy()
                if not bsub.empty:
                    bsub["_dt"] = pd.to_datetime(bsub["date"], errors="coerce").dt.strftime("%Y-%m-%d")
                    bsub = bsub.dropna(subset=["_dt"]).sort_values("_dt")
                    bench_series = pd.Series(
                        pd.to_numeric(bsub["close"], errors="coerce").to_numpy(),
                        index=bsub["_dt"].to_numpy(),
                    ).dropna()

            er_path = daily_dir / f"{dt_iso}_early_radar_signals.csv"
            if er_path.is_file():
                er_df = pd.read_csv(er_path, dtype={"stock_id": str})
            else:
                er_df = scan_early_radars(
                    prices_df,
                    as_of=as_of_dt,
                    config=config,
                    lake_store=lake_opt,
                    benchmark_close=bench_series.reset_index(drop=True) if bench_series is not None else None,
                )

            al_path = daily_dir / f"{dt_iso}_alignment_signals.csv"
            al_df = pd.read_csv(al_path, dtype={"stock_id": str}) if al_path.is_file() else None

            regime_light = "🟡黃燈"
            mr_path = daily_dir / f"{dt_iso}_market_regime.json"
            if mr_path.is_file():
                try:
                    mr_json = json.loads(mr_path.read_text(encoding="utf-8"))
                    regime_light = str(mr_json.get("light") or regime_light)
                except Exception:  # noqa: BLE001
                    pass
            elif bench_series is not None and not bench_series.empty:
                rmap = classify_index_series_regimes(bench_series)
                regime_light = rmap.get(dt_iso, list(rmap.values())[-1] if rmap else regime_light)

            res = run_daily_asymmetry_pipeline(
                signal_date=dt_iso,
                prices_df=prices_df,
                early_radar_df=er_df,
                alignment_df=al_df,
                market_light=regime_light,
                benchmark_close=bench_series,
                config=config,
                output_dir=output_root,
                lake_store=lake_opt,
                dry_run=bool(args.dry_run),
                post_discord=True if args.post_discord else None,
            )
            print(res["watchlist_markdown"])
            if not args.dry_run and res.get("paths"):
                for k, p in res["paths"].items():
                    print(f"[asymmetry-scan] {k}: {p}")
            return 0

        if args.command == "asymmetry-backtest":
            from asymmetry_backtest import run_asymmetry_backtest
            from market_lake import DEFAULT_MARKET_LAKE_PATH

            config = load_scan_config(args.config)
            db_p = args.db_path or Path(str(config.get("market_lake_db_path") or DEFAULT_MARKET_LAKE_PATH))
            res = run_asymmetry_backtest(
                db_p,
                from_date=args.from_date,
                to_date=args.to_date,
                config=config,
                output_path=args.output,
                friction_pct=float(args.friction_pct),
            )
            print(f"[asymmetry-backtest] 狀態={res['status']} → {res['report_path']}")
            if res["status"] != "OK":
                print(res["markdown"])
            return 0

        if args.command == "asymmetry-review":
            from asymmetry_engine import AsymmetryConfig, classify_index_series_regimes
            from asymmetry_ledger import (
                AsymmetryLedgerStore,
                format_ledger_review_markdown,
            )
            from market_lake import DEFAULT_MARKET_LAKE_PATH, MarketLakeStore

            config = load_scan_config(args.config)
            if args.ledger_db_path:
                config["asymmetry_ledger_db_path"] = str(args.ledger_db_path)
            asym_cfg = AsymmetryConfig.from_scanner_config(config)
            output_root = args.output_dir or Path(str(config["output_directory"]))
            daily_dir = output_root / "daily"
            as_of_dt = date.fromisoformat(args.date) if args.date else _today_in_taipei()
            dt_iso = as_of_dt.isoformat()
            db_p = args.db_path or Path(str(config.get("market_lake_db_path") or DEFAULT_MARKET_LAKE_PATH))
            lake_opt = MarketLakeStore(db_p) if db_p.is_file() else None

            ledger_p = Path(asym_cfg.ledger_db_path)
            if args.dry_run and not ledger_p.is_file():
                print(f"# 📒 非對稱波段個人複盤帳本（截至 {dt_iso}）\n\n- 尚無本地紙上複盤帳本（{ledger_p}）。")
                return 0
            store = AsymmetryLedgerStore(ledger_p)
            prices_df = pd.DataFrame()
            prices_path = daily_dir / f"{dt_iso}_prices.csv"
            if prices_path.is_file():
                prices_df = pd.read_csv(prices_path, dtype={"stock_id": str})
            elif lake_opt is not None and lake_opt.trading_day_count() > 0:
                f_start = (pd.Timestamp(as_of_dt) - pd.DateOffset(months=6)).strftime("%Y-%m-%d")
                prices_df = lake_opt.load_bars_dataframe(f_start, dt_iso, adjusted=True, include_delisted=True)

            latest_closes: dict[str, float] = {}
            if not prices_df.empty:
                tmp = prices_df.copy()
                tmp["_dt"] = pd.to_datetime(tmp["date"], errors="coerce").dt.strftime("%Y-%m-%d")
                tmp = tmp.dropna(subset=["_dt"])
                tmp = tmp[tmp["_dt"] <= dt_iso]
                for row in tmp.sort_values("_dt").groupby("stock_id", sort=False).tail(1).to_dict("records"):
                    sid = str(row.get("stock_id") or "").strip()
                    try:
                        cl = float(row.get("close"))
                        if cl > 0:
                            latest_closes[sid] = cl
                    except (TypeError, ValueError):
                        pass

            if not args.dry_run and not prices_df.empty:
                bench_id = str(config.get("market_benchmark_id") or "TAIEX")
                rmap: dict[str, str] = {}
                if lake_opt is not None:
                    f_start = (pd.Timestamp(as_of_dt) - pd.DateOffset(months=6)).strftime("%Y-%m-%d")
                    idx_s = lake_opt.load_index_close_series(bench_id, f_start, dt_iso)
                    if not idx_s.empty:
                        rmap = classify_index_series_regimes(idx_s)
                bf = store.backfill_until(
                    as_of_date=dt_iso,
                    prices_df=prices_df,
                    cfg=asym_cfg,
                    regime_by_date=rmap,
                    lake_store=lake_opt,
                )
                print(f"[asymmetry-review] 補填完成：{bf}")

            rev_md = format_ledger_review_markdown(store, as_of_date=dt_iso, latest_closes=latest_closes)
            print(rev_md)
            if not args.dry_run:
                rev_path = output_root / "asymmetry" / "ledger_review.md"
                rev_path.parent.mkdir(parents=True, exist_ok=True)
                rev_path.write_text(rev_md, encoding="utf-8")
                print(f"[asymmetry-review] 已更新 {rev_path}")
            return 0

        if args.command == "init-universe":
            config = load_scan_config(args.config)
            output_dir = args.output_dir or Path(config["output_directory"])
            request_limiter = FinMindRequestLimiter(
                output_dir / ".state" / "finmind_request_history.sqlite3",
                int(config["max_requests_per_hour"]),
                float(config["min_request_interval_seconds"]),
            )
            with _rate_limit_finmind_http_requests(
                request_limiter, only_hosts=("finmindtrade.com",)
            ):
                loader = DataLoader(token=api_token)
                stock_info = loader.taiwan_stock_info(timeout=REQUEST_TIMEOUT_SECONDS)
            if stock_info.empty:
                raise RuntimeError("FinMind 股票總覽沒有回傳任何資料。")
            result = init_universe_registry(
                loader,
                stock_info,
                config,
                output_dir=output_dir,
                request_limiter=request_limiter,
            )
            print(
                f"init-universe 完成：處理 {result['processed']} 檔、"
                f"跳過 {result['skipped']} 檔、標記下市 {result['delisted']} 檔 → {result['path']}"
            )
            return 0

        if args.command == "scan-all":
            config = load_scan_config(args.config)
            output_dir = args.output_dir or Path(config["output_directory"])
            request_limiter = FinMindRequestLimiter(
                output_dir / ".state" / "finmind_request_history.sqlite3",
                int(config["max_requests_per_hour"]),
                float(config["min_request_interval_seconds"]),
            )
            with _rate_limit_finmind_http_requests(request_limiter, only_hosts=("finmindtrade.com",)):
                loader = DataLoader(token=api_token)
                stock_info = loader.taiwan_stock_info(
                    timeout=REQUEST_TIMEOUT_SECONDS
                )
            if stock_info.empty:
                raise RuntimeError("FinMind 股票總覽沒有回傳任何資料。")
            report_paths, failure_count, alignment_count, failed_groups = (
                scan_configured_universe(
                    loader=loader,
                    stock_info=stock_info,
                    config=config,
                    output_dir=output_dir,
                    request_limiter=request_limiter,
                )
            )
            for report_name, path in report_paths.items():
                print(f"{report_name}: {path}")
            print(
                f"均線排列特別訊號 {alignment_count} 檔；"
                f"股票資料失敗 {failure_count} 檔；"
                f"市場／產業批次失敗 {failed_groups} 組。"
            )
            return 1 if failure_count or failed_groups else 0

        loader = DataLoader(token=api_token)
        stock_info = loader.taiwan_stock_info(timeout=REQUEST_TIMEOUT_SECONDS)
        if stock_info.empty:
            raise RuntimeError("FinMind 股票總覽沒有回傳任何資料。")

        if args.command == "list-markets":
            print(list_markets(stock_info).to_string(index=False))
            return 0
        if args.command == "list-industries":
            market = None if args.market == "全部" else args.market
            print(list_industries(stock_info, market).to_string(index=False))
            return 0

        stocks = select_stocks(stock_info, args.market, args.industry)
        print(
            f"開始掃描：{args.market} / {args.industry}，"
            f"{len(stocks)} 檔；下載近 {INDICATOR_HISTORY_MONTHS} 個月以計算均線，"
            f"輸出近 {REPORT_HISTORY_MONTHS} 個月，"
            f"每檔間隔 {REQUEST_PAUSE_SECONDS:g} 秒"
        )
        (price_path, alignment_path, failure_path, alignment_count) = scan_industry(
            loader=loader,
            stocks=stocks,
            market=args.market,
            industry=args.industry,
            output_dir=args.output_dir,
        )
        print(
            f"\n符合均線排列訊號（MA45 > MA117 > MA189）："
            f"{alignment_count} 檔"
        )
        alignment_df = pd.read_csv(alignment_path, dtype={"stock_id": str})
        if alignment_count:
            print(alignment_df.to_string(index=False))
        print(f"\n近六個月交易資料（均線使用近一年計算）：{price_path}")
        print(f"均線排列特別清單：{alignment_path}")
        if (
            not args.no_sync_gsheet
            and os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
            and os.getenv("GSHEET_SPREADSHEET_ID", "").strip()
        ):
            tracker_source = _ensure_tracker_signal_columns(alignment_df)
            synced_rows = sync_alignment_to_gsheet(
                tracker_source,
                daily_directory=args.output_dir / "daily",
                replace_date=False,
            )
            print(
                f"已將均線排列清單同步寫入 Google Sheets [{SIGNAL_TRACKER_SHEET_NAME}]（共 {synced_rows} 筆紀錄）。"
            )
        failures = pd.read_csv(failure_path) if failure_path is not None else None
        if args.post_to_discord:
            bot_token = (
                os.getenv("DISCORD_TOKEN") or os.getenv("BOT_TOKEN") or ""
            ).strip()
            sent_count = post_alignment_report_to_discord(
                pd.read_csv(alignment_path, dtype={"stock_id": str}),
                channel_id=args.channel_id,
                bot_token=bot_token,
                failed_count=0 if failures is None else len(failures),
            )
            print(f"已將均線排列特別清單傳送至 Discord（{sent_count} 則訊息）。")
        if failure_path is not None:
            print(f"失敗明細（{len(failures)} 檔）：{failure_path}")
            return 1
        return 0
    except Exception:
        logger.exception("FinMind stock scan failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
