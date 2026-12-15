"""全市場盤後快照預篩器 (MarketUniversePrefilter) 與 細分產業同業知識庫服務 (TaxonomyService)。"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import statistics
import time
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import gspread
import pandas as pd
import requests

from ai_service import ask_gemini_with_meta, get_gemini_model
from fundamental_config import SHEET_SCHEMAS

logger = logging.getLogger(__name__)

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
FOUR_DIGIT_RE = re.compile(r"^\d{4}$")

VALID_SECTOR_GROUPS = (
    "半導體",
    "AI與電子硬體組裝",
    "電子零組件",
    "生技醫療與綠能重電",
    "傳產製造與原物料",
    "金融、航運與內需服務",
)

VALID_VALUATION_REGIMES = (
    "景氣循環股",
    "穩健價值與高息股",
    "成長型科技與利基股",
    "高本益比/題材研發股",
)

VALID_COMPONENT_NATURES = (
    "主動元件",
    "被動元件",
    "機構與模組周邊",
    "系統與終端設備",
    "非電子/不適用",
)

VALID_SUPPLY_CHAIN_ROLES = (
    "上游(IP/材料/原物料/研發)",
    "中游(製造/封測/零組件/製劑加工)",
    "下游(品牌/系統組裝/通路/終端服務)",
    "垂直整合(IDM/一條龍)",
)

TAXONOMY_SHEET_NAME = "08_Stock_Taxonomy"
TAXONOMY_HEADERS = list(SHEET_SCHEMAS[TAXONOMY_SHEET_NAME])


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp")
    try:
        tmp_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp_path.replace(path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def _parse_int_clean(val: object) -> int:
    if val is None:
        return 0
    text = str(val).replace(",", "").strip()
    if not text or text in ("--", "-", "N/A"):
        return 0
    try:
        return int(float(text))
    except ValueError:
        return 0


def _parse_float_clean(val: object) -> float:
    if val is None:
        return 0.0
    text = str(val).replace(",", "").strip()
    if not text or text in ("--", "-", "N/A"):
        return 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0


# --------------------------------------------------------------------------- #
# Part 1: TWSE / TPEx 全市場當日收盤快照與雙軌流動性預篩器
# --------------------------------------------------------------------------- #
DEFAULT_MIN_STOCK_PRICE_TWD = 30.0
DEFAULT_LIQUIDITY_TIERS: tuple[dict[str, float | int | None], ...] = (
    {
        "max_price": 100.0,
        "min_med_vol_20d_lots": 2000,
        "min_med_turnover_20d_twd": 120_000_000.0,
        "min_today_vol_lots": 1000,
        "min_med_tx_20d": 500,
    },
    {
        "max_price": 300.0,
        "min_med_vol_20d_lots": 1000,
        "min_med_turnover_20d_twd": 200_000_000.0,
        "min_today_vol_lots": 500,
        "min_med_tx_20d": 600,
    },
    {
        "max_price": 1000.0,
        "min_med_vol_20d_lots": 500,
        "min_med_turnover_20d_twd": 250_000_000.0,
        "min_today_vol_lots": 300,
        "min_med_tx_20d": 400,
    },
    {
        "max_price": None,
        "min_med_vol_20d_lots": 200,
        "min_med_turnover_20d_twd": 300_000_000.0,
        "min_today_vol_lots": 120,
        "min_med_tx_20d": 200,
    },
)


def _median_float(values: list[float]) -> float:
    clean = sorted(float(v) for v in values if v is not None and v == v)
    n = len(clean)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2 == 1:
        return clean[mid]
    return (clean[mid - 1] + clean[mid]) / 2.0


def resolve_liquidity_tier(
    price: float,
    tiers: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...] | None = None,
) -> dict[str, float]:
    """依股價回傳對應之分級 AND 流動性門檻（SASD v6.5.0）。"""
    active = list(tiers) if tiers else list(DEFAULT_LIQUIDITY_TIERS)
    chosen: Mapping[str, Any] = active[-1]
    for tier in active:
        max_p = tier.get("max_price")
        if max_p is None or float(price) < float(max_p):
            chosen = tier
            break
    return {
        "min_med_vol_20d_lots": float(chosen.get("min_med_vol_20d_lots", 1000)),
        "min_med_turnover_20d_twd": float(chosen.get("min_med_turnover_20d_twd", 120_000_000.0)),
        "min_today_vol_lots": float(chosen.get("min_today_vol_lots", 500)),
        "min_med_tx_20d": float(chosen.get("min_med_tx_20d", 500)),
    }


def fetch_twse_tpex_daily_snapshot(timeout: int = 15) -> dict[str, dict[str, Any]]:
    """從證交所與櫃買中心 OpenAPI 抓取當日全市場收盤快照（0 FinMind 額度，耗時約 2 秒）。

    SASD v6.5.0：同步保留完整 OHLCV、成交筆數 (`transactions`)、漲跌 (`spread`) 與 `stock_name`，
    兼供流動性預篩與本地資料湖 (`quant/market_lake.py`) 共用，零額外網路請求。
    """
    snapshot: dict[str, dict[str, Any]] = {}
    headers = {"User-Agent": "Mozilla/5.0 (compatible; DiscordStockAssistant/5.0)"}

    # 1. 上市 (TWSE) 全市場當日收盤表（多軌備援：MI_INDEX -> STOCK_DAY_ALL -> OpenAPI）
    headers_browser = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json, text/javascript, */*; q=0.01",
    }
    twse_loaded = False

    def _signed_spread(dir_val: object, diff_val: object) -> float:
        mag = _parse_float_clean(diff_val)
        d_txt = str(dir_val or "")
        if "-" in d_txt:
            return -abs(mag)
        return mag

    # 備援軌 A：TWSE 官網全市場盤後收盤總表 (MI_INDEX)
    try:
        url_mi = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&type=ALL"
        resp_mi = requests.get(url_mi, headers=headers_browser, timeout=timeout)
        if resp_mi.status_code == 200:
            data_json = resp_mi.json()
            raw_dt = str(data_json.get("date") or "").strip()
            iso_dt = (
                f"{raw_dt[:4]}-{raw_dt[4:6]}-{raw_dt[6:8]}"
                if len(raw_dt) == 8 and raw_dt.isdigit()
                else ""
            )
            tables = data_json.get("tables", [])
            target_table = next(
                (t for t in tables if "每日收盤行情" in t.get("title", "")),
                None,
            )
            if target_table:
                fields = target_table.get("fields", [])
                code_idx = fields.index("證券代號") if "證券代號" in fields else 0
                name_idx = fields.index("證券名稱") if "證券名稱" in fields else 1
                vol_idx = fields.index("成交股數") if "成交股數" in fields else 2
                tx_idx = fields.index("成交筆數") if "成交筆數" in fields else 3
                amt_idx = fields.index("成交金額") if "成交金額" in fields else 4
                open_idx = fields.index("開盤價") if "開盤價" in fields else 5
                high_idx = fields.index("最高價") if "最高價" in fields else 6
                low_idx = fields.index("最低價") if "最低價" in fields else 7
                close_idx = fields.index("收盤價") if "收盤價" in fields else 8
                dir_idx = next((i for i, f in enumerate(fields) if "漲跌" in f and "價差" not in f), 9)
                diff_idx = fields.index("漲跌價差") if "漲跌價差" in fields else 10
                for row_data in target_table.get("data", []):
                    code = str(row_data[code_idx]).strip()
                    if not FOUR_DIGIT_RE.match(code):
                        continue
                    shares = _parse_int_clean(row_data[vol_idx])
                    tx_cnt = _parse_int_clean(row_data[tx_idx]) if tx_idx < len(row_data) else 0
                    turnover = _parse_float_clean(row_data[amt_idx])
                    open_p = _parse_float_clean(row_data[open_idx]) if open_idx < len(row_data) else 0.0
                    high_p = _parse_float_clean(row_data[high_idx]) if high_idx < len(row_data) else 0.0
                    low_p = _parse_float_clean(row_data[low_idx]) if low_idx < len(row_data) else 0.0
                    close_price = _parse_float_clean(row_data[close_idx])
                    spread_v = (
                        _signed_spread(row_data[dir_idx], row_data[diff_idx])
                        if max(dir_idx, diff_idx) < len(row_data)
                        else 0.0
                    )
                    if turnover <= 0 and shares > 0 and close_price > 0:
                        turnover = shares * close_price
                    snapshot[code] = {
                        "stock_name": str(row_data[name_idx]).strip() if name_idx < len(row_data) else "",
                        "trade_date": iso_dt,
                        "volume_shares": shares,
                        "vol_lots": round(shares / 1000.0, 2),
                        "turnover_twd": turnover,
                        "transactions": tx_cnt,
                        "open": open_p if open_p > 0 else close_price,
                        "high": high_p if high_p > 0 else close_price,
                        "low": low_p if low_p > 0 else close_price,
                        "close": close_price,
                        "spread": round(spread_v, 4),
                        "market": "上市",
                    }
                if len(snapshot) >= 800:
                    twse_loaded = True
    except Exception as exc:  # noqa: BLE001
        logger.debug("TWSE MI_INDEX 抓取失敗: %s", exc)

    # 備援軌 B：TWSE OpenAPI STOCK_DAY_ALL
    if not twse_loaded:
        try:
            url_sda = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
            resp_sda = requests.get(url_sda, headers=headers_browser, timeout=timeout)
            if resp_sda.status_code == 200:
                for row in resp_sda.json():
                    code = str(row.get("Code", "")).strip()
                    if not FOUR_DIGIT_RE.match(code):
                        continue
                    shares = _parse_int_clean(row.get("TradeVolume"))
                    tx_cnt = _parse_int_clean(row.get("Transaction"))
                    turnover = _parse_float_clean(row.get("TradeValue"))
                    open_p = _parse_float_clean(row.get("OpeningPrice"))
                    high_p = _parse_float_clean(row.get("HighestPrice"))
                    low_p = _parse_float_clean(row.get("LowestPrice"))
                    close_price = _parse_float_clean(row.get("ClosingPrice"))
                    spread_v = _parse_float_clean(row.get("Change"))
                    if turnover <= 0 and shares > 0 and close_price > 0:
                        turnover = shares * close_price
                    snapshot[code] = {
                        "stock_name": str(row.get("Name", "")).strip(),
                        "trade_date": "",
                        "volume_shares": shares,
                        "vol_lots": round(shares / 1000.0, 2),
                        "turnover_twd": turnover,
                        "transactions": tx_cnt,
                        "open": open_p if open_p > 0 else close_price,
                        "high": high_p if high_p > 0 else close_price,
                        "low": low_p if low_p > 0 else close_price,
                        "close": close_price,
                        "spread": round(spread_v, 4),
                        "market": "上市",
                    }
                if len(snapshot) >= 800:
                    twse_loaded = True
        except Exception as exc:  # noqa: BLE001
            logger.debug("TWSE STOCK_DAY_ALL 抓取失敗: %s", exc)

    # 備援軌 C：TWSE OpenAPI MI_INDEX_ALL (原始規格路徑)
    if not twse_loaded:
        try:
            twse_url = "https://openapi.twse.com.tw/v1/exchangeReport/MI_INDEX_ALL"
            resp = requests.get(twse_url, headers=headers_browser, timeout=timeout)
            resp.raise_for_status()
            for row in resp.json():
                code = str(row.get("Code", "")).strip()
                if not FOUR_DIGIT_RE.match(code):
                    continue
                shares = _parse_int_clean(row.get("TradeVolume"))
                tx_cnt = _parse_int_clean(row.get("Transaction"))
                turnover = _parse_float_clean(row.get("TradeValue"))
                open_p = _parse_float_clean(row.get("OpeningPrice"))
                high_p = _parse_float_clean(row.get("HighestPrice"))
                low_p = _parse_float_clean(row.get("LowestPrice"))
                close_price = _parse_float_clean(row.get("ClosingPrice"))
                spread_v = _parse_float_clean(row.get("Change"))
                if turnover <= 0 and shares > 0 and close_price > 0:
                    turnover = shares * close_price
                snapshot[code] = {
                    "stock_name": str(row.get("Name", "")).strip(),
                    "trade_date": "",
                    "volume_shares": shares,
                    "vol_lots": round(shares / 1000.0, 2),
                    "turnover_twd": turnover,
                    "transactions": tx_cnt,
                    "open": open_p if open_p > 0 else close_price,
                    "high": high_p if high_p > 0 else close_price,
                    "low": low_p if low_p > 0 else close_price,
                    "close": close_price,
                    "spread": round(spread_v, 4),
                    "market": "上市",
                }
                twse_loaded = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("TWSE 所有快照管道皆抓取失敗: %s", exc)

    # 2. 上櫃 (TPEx) 全市場當日收盤表
    tpex_url = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
    try:
        resp = requests.get(tpex_url, headers=headers, timeout=timeout)
        resp.raise_for_status()
        for row in resp.json():
            code = str(row.get("SecuritiesCompanyCode", "")).strip()
            if not FOUR_DIGIT_RE.match(code):
                continue
            shares = _parse_int_clean(row.get("TradingShares"))
            tx_cnt = _parse_int_clean(row.get("TransactionNumber"))
            turnover = _parse_float_clean(row.get("TransactionAmount"))
            open_p = _parse_float_clean(row.get("Open"))
            high_p = _parse_float_clean(row.get("High"))
            low_p = _parse_float_clean(row.get("Low"))
            close_price = _parse_float_clean(row.get("Close"))
            spread_v = _parse_float_clean(row.get("Change"))
            raw_td = str(row.get("Date", "")).strip()
            iso_td = ""
            if len(raw_td) == 7 and raw_td.isdigit():
                iso_td = f"{int(raw_td[:3]) + 1911:04d}-{raw_td[3:5]}-{raw_td[5:7]}"
            if turnover <= 0 and shares > 0 and close_price > 0:
                turnover = shares * close_price
            snapshot[code] = {
                "stock_name": str(row.get("CompanyName", "")).strip(),
                "trade_date": iso_td,
                "volume_shares": shares,
                "vol_lots": round(shares / 1000.0, 2),
                "turnover_twd": turnover,
                "transactions": tx_cnt,
                "open": open_p if open_p > 0 else close_price,
                "high": high_p if high_p > 0 else close_price,
                "low": low_p if low_p > 0 else close_price,
                "close": close_price,
                "spread": round(spread_v, 4),
                "market": "上櫃",
            }
    except Exception as exc:  # noqa: BLE001
        logger.warning("TPEx OpenAPI 快照抓取失敗: %s", exc)

    return snapshot


def load_universe_registry(registry_path: Path) -> dict[str, Any]:
    if registry_path.is_file():
        try:
            data = json.loads(registry_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("stocks"), dict):
                return data
        except Exception:  # noqa: BLE001
            pass
    return {"updated_at": "", "last_snapshot_date": "", "stocks": {}}


def update_registry_with_daily_snapshot(
    registry_path: Path,
    stock_info: pd.DataFrame,
    snapshot: Mapping[str, Mapping[str, float]],
    as_of: date,
    delisted_threshold: int = 5,
) -> dict[str, Any]:
    """用當日 TWSE/TPEx 快照更新本地 20 日滾動成交量與下市偵測計數器。"""
    reg = load_universe_registry(registry_path)
    stocks_map: dict[str, dict[str, Any]] = reg.setdefault("stocks", {})
    today_iso = as_of.isoformat()
    is_new_day = reg.get("last_snapshot_date") != today_iso

    # 若快照總檔數 < 800，代表當日休市或官網 API 異常，不遞增 missing_count
    snapshot_valid = len(snapshot) >= 800
    if not snapshot_valid:
        return reg

    info_df = stock_info.drop_duplicates(subset=["stock_id"])
    for row in info_df.itertuples(index=False):
        sid = str(row.stock_id).strip()
        if not FOUR_DIGIT_RE.match(sid):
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

        snap_item = snapshot.get(sid)
        if snap_item is not None and float(snap_item.get("close", 0.0) or 0.0) > 0:
            vol_lots = float(snap_item.get("vol_lots", 0.0) or 0.0)
            turnover = float(snap_item.get("turnover_twd", 0.0) or 0.0)
            tx_cnt = float(snap_item.get("transactions", 0.0) or 0.0)
            close_px = float(snap_item.get("close", 0.0) or 0.0)
            entry["status"] = "ACTIVE"
            entry["missing_count"] = 0
            entry["latest_close"] = close_px
            entry["latest_vol_lots"] = vol_lots
            entry["latest_turnover_twd"] = turnover
            entry["latest_tx"] = tx_cnt
            entry["last_seen"] = today_iso
            hist: list[float] = list(entry.get("vol_history_20d") or [])
            t_hist: list[float] = list(entry.get("turnover_history_20d") or [])
            tx_hist: list[float] = list(entry.get("tx_history_20d") or [])
            if is_new_day or not hist:
                hist.append(vol_lots)
            else:
                hist[-1] = vol_lots
            if is_new_day or not t_hist:
                t_hist.append(turnover)
            else:
                t_hist[-1] = turnover
            if tx_cnt > 0:
                if is_new_day or not tx_hist:
                    tx_hist.append(tx_cnt)
                else:
                    tx_hist[-1] = tx_cnt
            hist = hist[-20:]
            t_hist = t_hist[-20:]
            tx_hist = tx_hist[-20:]
            entry["vol_history_20d"] = hist
            entry["turnover_history_20d"] = t_hist
            entry["tx_history_20d"] = tx_hist
            entry["vol_ma20_lots"] = round(sum(hist) / len(hist), 1) if hist else vol_lots
            entry["vol_median_20d_lots"] = round(_median_float(hist), 1) if hist else vol_lots
            entry["turnover_median_20d_twd"] = round(_median_float(t_hist), 0) if t_hist else turnover
            entry["tx_median_20d"] = round(_median_float(tx_hist), 1) if tx_hist else tx_cnt
        else:
            if is_new_day and entry.get("status") != "DELISTED":
                entry["missing_count"] = int(entry.get("missing_count", 0)) + 1
                if entry["missing_count"] >= delisted_threshold:
                    entry["status"] = "DELISTED"
                    entry["reason"] = f"連續 {entry['missing_count']} 個交易日無收盤報價（自動判定下市/終止買賣）"

    reg["updated_at"] = datetime.now(TAIPEI_TZ).isoformat()
    reg["last_snapshot_date"] = today_iso
    _atomic_write_json(registry_path, reg)
    return reg


DEFAULT_REGISTRY_PATH = Path("finmind_reports/.state/stock_universe_registry.json")


def load_registry_stock_map(
    registry_path: Path = DEFAULT_REGISTRY_PATH,
) -> dict[str, str]:
    """從 stock_universe_registry.json 取得 {stock_id: stock_name}，供同業代號防幻覺校驗（無網路消耗）。"""
    stocks = load_universe_registry(registry_path).get("stocks", {})
    return {
        str(sid): str(info.get("stock_name", sid))
        for sid, info in stocks.items()
        if isinstance(info, Mapping) and info.get("status") != "DELISTED"
    }


def passes_dual_track_liquidity(
    stock_id: str,
    snapshot: Mapping[str, Mapping[str, Any]],
    registry_stocks: Mapping[str, Mapping[str, Any]],
    *,
    min_lots: int = 1000,
    min_turnover_twd: float = 100_000_000.0,
    mode: str = "today_or_ma20_or_turnover",
    min_price_twd: float | None = None,
    liquidity_tiers: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...] | None = None,
) -> bool:
    """流動性守門員：排除已下市與低量殭屍股；SASD v6.5.0 新增 `tiered_and` 分級 AND 護欄（保護盤中零股滑價）。"""
    reg_info = registry_stocks.get(stock_id, {})
    if reg_info.get("status") == "DELISTED":
        return False

    snap_valid = len(snapshot) >= 800
    snap_item = snapshot.get(stock_id)

    today_close = 0.0
    today_tx = 0.0
    if snap_valid:
        if snap_item is None or float(snap_item.get("close", 0.0) or 0.0) <= 0:
            # 當日無收盤價（已下市或暫停交易）
            return False
        today_close = float(snap_item.get("close", 0.0) or 0.0)
        today_vol = float(snap_item.get("vol_lots", 0.0) or 0.0)
        today_turnover = float(snap_item.get("turnover_twd", 0.0) or 0.0)
        today_tx = float(snap_item.get("transactions", 0.0) or 0.0)
    else:
        # 當日官方快照連線失敗時，Fallback 使用本地 Registry 快取
        if reg_info.get("status") == "DORMANT":
            return False
        if not reg_info:
            return True
        today_close = float(reg_info.get("latest_close", 0.0) or 0.0)
        today_vol = float(reg_info.get("latest_vol_lots", 0.0) or 0.0)
        today_turnover = float(reg_info.get("latest_turnover_twd", 0.0) or 0.0)
        today_tx = float(reg_info.get("latest_tx", 0.0) or 0.0)

    ma20_vol = float(reg_info.get("vol_ma20_lots", 0.0) or 0.0)

    if mode == "tiered_and":
        price_floor = DEFAULT_MIN_STOCK_PRICE_TWD if min_price_twd is None else float(min_price_twd)
        if today_close > 0 and today_close < price_floor:
            return False
        ref_price = today_close if today_close > 0 else 100.0
        tier = resolve_liquidity_tier(ref_price, liquidity_tiers)

        if today_vol < tier["min_today_vol_lots"]:
            return False

        # 20 日量中位數（優先取 vol_median_20d_lots 或 vol_history_20d；冷啟動不足 5 日時退回當日量）
        v_hist = list(reg_info.get("vol_history_20d") or [])
        med_vol = reg_info.get("vol_median_20d_lots")
        if med_vol is None and len(v_hist) >= 5:
            med_vol = _median_float(v_hist)
        if med_vol is not None and len(v_hist) >= 5:
            if float(med_vol) < tier["min_med_vol_20d_lots"]:
                return False
        elif today_vol < tier["min_med_vol_20d_lots"] * 0.75:
            return False

        # 20 日成交金額中位數（冷啟動不足 5 日時退回當日成交額）
        t_hist = list(reg_info.get("turnover_history_20d") or [])
        med_turn = reg_info.get("turnover_median_20d_twd")
        if med_turn is None and len(t_hist) >= 5:
            med_turn = _median_float(t_hist)
        if med_turn is not None and len(t_hist) >= 5:
            if float(med_turn) < tier["min_med_turnover_20d_twd"]:
                return False
        elif today_turnover < tier["min_med_turnover_20d_twd"] * 0.75:
            return False

        # 20 日成交筆數中位數（僅於快照／快取有提供筆數時檢核，避免舊測試缺欄位誤殺）
        tx_hist = list(reg_info.get("tx_history_20d") or [])
        med_tx = reg_info.get("tx_median_20d")
        if med_tx is None and len(tx_hist) >= 5:
            med_tx = _median_float(tx_hist)
        if med_tx is not None and float(med_tx) > 0 and len(tx_hist) >= 5:
            if float(med_tx) < tier["min_med_tx_20d"]:
                return False
        elif today_tx > 0 and today_tx < tier["min_med_tx_20d"] * 0.6:
            return False
        return True

    if min_price_twd is not None and today_close > 0 and today_close < float(min_price_twd):
        return False

    if mode == "today":
        return today_vol >= min_lots
    if mode == "today_or_ma20":
        return today_vol >= min_lots or ma20_vol >= min_lots
    # 預設 "today_or_ma20_or_turnover"（向下相容舊呼叫端）
    return (
        today_vol >= min_lots
        or ma20_vol >= min_lots
        or today_turnover >= min_turnover_twd
    )


# --------------------------------------------------------------------------- #
# Part 2: Yahoo 台股業務簡介抓取 + Gemini Lite 細分產業與同業知識庫
# --------------------------------------------------------------------------- #
_YAHOO_BOILERPLATE_PATTERNS = (
    "提供公司基本資料",
    "股務相關基本資料",
    "Yahoo奇摩股市",
    "Yahoo股市",
    "即時股價",
    "技術線圖",
)


def _is_yahoo_boilerplate(text: str) -> bool:
    cleaned = str(text or "").strip()
    if not cleaned:
        return True
    return any(pat in cleaned for pat in _YAHOO_BOILERPLATE_PATTERNS)


def _extract_yahoo_business_summary(page_html: str) -> str:
    """從 Yahoo 奇摩股市 profile 頁面 HTML 解析『主要經營業務』欄位內容。"""
    match = re.search(
        r"主要經營業務</span>.*?<div[^>]*>(.*?)</div>",
        page_html,
        flags=re.S,
    )
    if match:
        raw = re.sub(r"<[^>]+>", " ", match.group(1))
        raw = raw.replace("\\r\\n", "\n").replace("\\n", "\n")
        lines = [line.strip() for line in re.split(r"[\r\n]+", raw) if line.strip()]
        cleaned = re.sub(r"\s+", " ", " ".join(lines)).strip()
        if cleaned and not _is_yahoo_boilerplate(cleaned):
            return cleaned
    # 相容舊版或簡化 HTML 結構的 fallback
    legacy = re.search(r"主要經營業務[</\w\s\"=-]*?>([^<]{10,300})<", page_html)
    if legacy:
        biz_str = legacy.group(1).strip()
        if not _is_yahoo_boilerplate(biz_str):
            return biz_str
    return ""


def fetch_yahoo_company_profile(stock_id: str, timeout: int = 8) -> str:
    """從 Yahoo 奇摩股市抓取公司『主要經營業務』簡述（250字內），自動過濾無效 SEO 預設樣板字。"""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    for suffix in (".TW", ".TWO"):
        url = f"https://tw.stock.yahoo.com/quote/{stock_id}{suffix}/profile"
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
            if resp.status_code != 200:
                continue
            text = html.unescape(resp.text)
            desc_parts: list[str] = []
            biz_str = _extract_yahoo_business_summary(text)
            if biz_str:
                desc_parts.append(biz_str)
            meta_match = re.search(
                r'<meta\s+name="description"\s+content="([^"]+)"', text
            )
            if meta_match:
                meta_str = meta_match.group(1).strip()
                if not _is_yahoo_boilerplate(meta_str):
                    desc_parts.append(meta_str)
            combined = "｜".join(desc_parts).strip()
            if combined:
                return combined[:250]
        except Exception:  # noqa: BLE001
            continue
    return ""


def infer_valuation_regime(
    sector_group: str = "",
    sub_industry: str = "",
    official_industry: str = "",
) -> str:
    """根據產業與次產業名稱自動推導估值體系屬性（供舊快取無縫相容與 AI 輸出防呆）。"""
    text = f"{sector_group} {sub_industry} {official_industry}".strip()
    if any(
        k in text
        for k in (
            "航運",
            "貨櫃",
            "散裝",
            "航空",
            "鋼鐵",
            "塑化",
            "塑膠",
            "造紙",
            "水泥",
            "面板",
            "營建",
            "建材",
            "標準型記憶體",
            "DRAM",
            "玻璃",
            "橡膠",
        )
    ):
        return "景氣循環股"
    if any(k in text for k in ("IP", "矽智財", "新藥", "資安", "高階IC")):
        return "高本益比/題材研發股"
    if any(
        k in text
        for k in (
            "半導體",
            "IC",
            "晶圓",
            "封測",
            "AI",
            "伺服器",
            "先進封裝",
            "散熱",
            "高速傳輸",
            "重電",
            "特用化學",
            "PCB",
            "載板",
            "綠能",
            "儲能",
            "醫材",
            "被動元件",
            "連接器",
            "電源",
            "網通",
            "光電",
            "電子零組件",
            "AI與電子硬體組裝",
        )
    ):
        return "成長型科技與利基股"
    return "穩健價值與高息股"


def fetch_tpex_industry_chain(stock_id: str, timeout: int = 8) -> list[str]:
    """從證交所／櫃買中心官方《產業價值鏈資訊平台》抓取個股申報之細分產業鏈節點（純靜態 HTML，0 反爬）。"""
    sid = str(stock_id or "").strip()
    if not sid:
        return []
    url = f"https://ic.tpex.org.tw/company_chain.php?stk_code={sid}"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
        if resp.status_code != 200:
            return []
        resp.encoding = "utf-8"
        text = html.unescape(resp.text)
        clean = re.sub(r"<[^>]+>", " ", text)
        clean = re.sub(r"\s+", " ", clean).strip()
        anchor = "所屬產業鏈如下:"
        start_idx = clean.find(anchor)
        if start_idx == -1:
            anchor = "所屬產業鏈如下："
            start_idx = clean.find(anchor)
        if start_idx == -1:
            return []
        tail = clean[start_idx + len(anchor) :]
        for stop_kw in ("使用條款", "本網站之個體公司面資料", "版權所有"):
            stop_idx = tail.find(stop_kw)
            if stop_idx != -1:
                tail = tail[:stop_idx]
        chains: list[str] = []
        seen: set[str] = set()
        for seg in tail.split("►"):
            s = seg.strip(" |\t\r\n")
            if ">" not in s:
                continue
            parts = [p.strip() for p in s.split(">") if p.strip()]
            if len(parts) >= 2:
                node = " > ".join(parts[:2])
                if node not in seen and len(node) <= 50:
                    seen.add(node)
                    chains.append(node)
        return chains[:8]
    except Exception:  # noqa: BLE001
        return []


def fetch_moneydj_revenue_mix(stock_id: str, timeout: int = 8) -> dict[str, Any]:
    """從公開券商基本資料表 (zca) 解析產品營收比重、同業平均本益比與近一年真實本益比區間。"""
    sid = str(stock_id or "").strip()
    if not sid:
        return {}
    url = f"https://justdata.moneydj.com/z/zc/zca/zca_{sid}.djhtm"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
        if resp.status_code != 200:
            return {}
        raw_bytes = resp.content
        text = raw_bytes.decode("big5", errors="replace")
        clean = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text))).strip()

        out: dict[str, Any] = {}
        rev_idx = clean.find("營收比重")
        if rev_idx != -1:
            rev_tail = clean[rev_idx + len("營收比重") :].strip()
            for stop_kw in ("公司電話", "網址", "公司地址", "年度"):
                si = rev_tail.find(stop_kw)
                if si != -1:
                    rev_tail = rev_tail[:si]
            rev_mix = rev_tail.strip(" ：:|")
            if rev_mix and rev_mix not in ("N/A", "-", "--"):
                out["revenue_mix"] = rev_mix[:160]

        def _extract_num(label: str) -> float | None:
            m = re.search(rf"{re.escape(label)}\s+([0-9]+(?:\.[0-9]+)?)", clean)
            if not m:
                return None
            try:
                v = float(m.group(1))
                return v if 0.0 < v < 120.0 else None
            except ValueError:
                return None

        peer_pe = _extract_num("同業平均本益比")
        pe_hi = _extract_num("一年來最高本益比")
        pe_lo = _extract_num("一年來最低本益比")
        if peer_pe is not None:
            out["peer_avg_pe"] = round(peer_pe, 2)
        if pe_lo is not None and pe_hi is not None and pe_lo <= pe_hi:
            out["hist_pe_low"] = round(pe_lo, 2)
            out["hist_pe_high"] = round(pe_hi, 2)
            out["hist_pe_range"] = f"{pe_lo:.1f}x~{pe_hi:.1f}x"
        return out
    except Exception:  # noqa: BLE001
        return {}


_NON_FINANCIAL_TERMS_RE = re.compile(
    r"保險絲|金融科技|金融軟體|金融資訊|金融IT|銀行核心系統|銀行系統|金融系統|證券系統|保險經紀系統"
)
_IP_SEMI_CONTEXT_RE = re.compile(r"IC|半導體|矽|晶片|SoC|ASIC|設計服務", re.IGNORECASE)


def strip_non_financial_terms(text: str) -> str:
    """去除含金融字樣之非金融產業詞，供金融股判定與標準產業碼共用。"""
    return _NON_FINANCIAL_TERMS_RE.sub(" ", str(text or ""))


def normalize_canonical_sector(
    sub_industry: str,
    official_industry: str = "",
    *,
    stock_id: str = "",
    ic_chain_tags: list[str] | tuple[str, ...] | None = None,
) -> str:
    """將自由文字細分產業收斂為標準產業碼（Canonical Sector Key），供同產業上限與集中度風控統一比對。"""
    sub = str(sub_industry or "").strip()
    off = str(official_industry or "").strip()
    chain_txt = " ".join(str(x) for x in (ic_chain_tags or ()))
    combined = f"{sub} {off} {chain_txt}".strip()
    sid = str(stock_id or "").strip()
    sub_f = strip_non_financial_terms(sub)
    combined_f = strip_non_financial_terms(combined)

    # 1) 金融保險族群收斂（避免公股金控／商業銀行／金控銀行各寫不同字串而繞過上限）
    if (
        "壽險" in sub_f or "產險" in sub_f or "人壽" in sub_f or "產物保險" in sub_f
    ) and "金控" not in sub_f:
        return "保險金融"
    if (
        (any(k in sub_f for k in ("證券", "期貨", "票券")) and "金控" not in sub_f and "銀行" not in sub_f)
        or (len(sid) == 4 and sid.startswith("60"))
    ):
        return "證券金融"
    if (
        "金控" in combined_f
        or "銀行" in combined_f
        or off in ("金融保險", "金融業")
        or (len(sid) == 4 and sid.startswith("28") and (not off or any(w in off for w in ("金融", "保險", "其他"))))
        or sid.startswith(("5880", "5876"))
    ):
        return "金控銀行"

    # 2) 高頻電子／傳產標準群組收斂（先比對 sub_industry，未命中再參考官方產業鏈 ic_chain_tags）
    canonical_rules: tuple[tuple[tuple[str, ...], str], ...] = (
        (("晶圓代工",), "晶圓代工"),
        (("IC設計", "矽智財", "IP設計", "電源管理IC", "驅動IC", "類比IC"), "IC設計與IP"),
        (("封測", "封裝測試"), "半導體封測"),
        (("伺服器", "AI伺服器", "雲端運算 > 伺服器"), "AI伺服器與系統組裝"),
        (("散熱",), "散熱模組"),
        (("PCB", "載板", "印刷電路板", "銅箔基板", "CCL"), "PCB與載板"),
        (("被動元件", "MLCC", "電感", "電阻"), "被動元件"),
        (("連接器", "連接線"), "連接器與線材"),
        (("電源供應", "電源模組"), "電源供應器"),
        (("重電", "變壓器", "配電"), "重電設備"),
        (("貨櫃", "海運"), "貨櫃航運"),
        (("航空運輸", "航空公司", "航空客", "航空貨", "航空業", "空運"), "航空客貨運"),
        (("電信服務", "電信業", "電信營運", "行動通訊服務"), "電信服務"),
        (("營建", "建設"), "營建不動產"),
        (("鋼鐵",), "鋼鐵金屬"),
        (("塑化", "石化"), "石化塑膠"),
    )
    # 獨立「IP」僅於半導體語境歸 IC設計（排除遊戲IP授權、IP Cam 網路攝影機等）
    if re.search(r"(?<![A-Za-z])IP(?![A-Za-z])", sub) and _IP_SEMI_CONTEXT_RE.search(f"{sub} {off}") and not re.search(
        r"IP\s*Cam|遊戲|授權|文創|動漫", sub, flags=re.IGNORECASE
    ):
        return "IC設計與IP"
    if sub in ("電信", "航空"):
        return "電信服務" if sub == "電信" else "航空客貨運"
    for keywords, canonical in canonical_rules:
        if any(k in sub for k in keywords):
            return canonical
    if chain_txt:
        for keywords, canonical in canonical_rules:
            if any(k in chain_txt for k in keywords):
                return canonical
    return sub or off or "未分類"


def build_taxonomy_prompt(
    stock_id: str,
    stock_name: str,
    official_industry: str,
    business_summary: str = "",
    *,
    ic_chain_tags: list[str] | None = None,
    revenue_mix: str = "",
) -> str:
    clean_biz = "" if _is_yahoo_boilerplate(business_summary) else business_summary.strip()
    biz_display = clean_biz if clean_biz else "（無公開摘要或為入口網站預設字串，請直接調用內建知識庫）"
    chain_display = "、".join(ic_chain_tags) if ic_chain_tags else "（無官方產業鏈申報資料）"
    rev_mix_display = revenue_mix.strip() if revenue_mix else "（無公開營收比重資料）"
    return f"""你是一位精通台灣上市櫃供應鏈與產業鏈結的資深產業研究員。請針對台股「{stock_id} {stock_name}」進行細分產業與直接競爭對手定義。

【系統提供之參考背景】
- 證交所/櫃買中心官方分類：{official_industry}
- 官方產業價值鏈節點：{chain_display}
- 公開產品營收比重：{rev_mix_display}
- 業務與產品描述摘要：{biz_display}
（注意：請優先參考上方「官方產業價值鏈節點」與「公開產品營收比重」定義細分產業與主力產品；若業務摘要為入口網站預設字串或空泛，請忽略該摘要並調用內建台灣上市櫃知識庫。）

【分類與判準鐵則】
1. sector_group（六大板塊，供後續投資組合分散風控使用，請嚴格擇一）：
   - "半導體"（IC設計、晶圓代工、封測、半導體設備與材料）
   - "AI與電子硬體組裝"（伺服器、PC/NB、網通設備、系統整合、光電面板）
   - "電子零組件"（PCB、被動元件、散熱、機殼、連接器、電源供應器、記憶體模組）
   - "生技醫療與綠能重電"（製藥、醫材、再生能源、重電設備、儲能、環保工程）
   - "傳產製造與原物料"（塑化、鋼鐵、造紙、紡織、化工、水泥、汽車零組件、機械工具機、營建建材）
   - "金融、航運與內需服務"（金控銀行、保險、貨櫃/散裝/航空運輸、電信、百貨零售、觀光餐飲、軟體資訊服務）
2. valuation_regime（估值體系屬性，決定後續目標價本益比乘數上限，請嚴格擇一）：
   - "景氣循環股"（航運、鋼鐵、塑化、造紙、水泥、面板、標準型記憶體、營建，合理 PE 8~10x）
   - "穩健價值與高息股"（金融、電信、成熟傳產、通路、成熟電子代工，合理 PE 10~15x）
   - "成長型科技與利基股"（AI伺服器、先進封裝設備、高速傳輸、散熱、重電、特用化學，合理 PE 16~25x）
   - "高本益比/題材研發股"（IP矽智財、新藥研發、高階IC設計、資安軟體，適用高 PE 或 PSR/PBR 估值）
3. peers（同業競爭對手）：必須為台灣上市櫃「真實存在且業務高度重疊」的 2~4 家最直接競爭同業（格式：4碼代號+空白+股名）。嚴禁湊數填入上下游關係或無關之大型權值股。

請嚴格輸出單一合法 JSON 物件（不要加上 Markdown 程式碼區塊語法，不要任何前後導言）：
{{
  "sector_group": "從上方六大板塊嚴格擇一",
  "sub_industry": "具體細分次產業名稱（15字內，如：學名藥與癌症特殊劑型、被動元件-MLCC、航空客貨運）",
  "valuation_regime": "從上方四大估值體系嚴格擇一",
  "component_nature": "從 {list(VALID_COMPONENT_NATURES)} 擇一",
  "supply_chain_role": "從 {list(VALID_SUPPLY_CHAIN_ROLES)} 擇一",
  "core_products": "主力產品或核心業務（以頓號分隔，35字內）",
  "theme_tags": ["核心題材標籤1", "核心題材標籤2"],
  "peers": ["同業4碼代號1 同業股名1", "同業4碼代號2 同業股名2"]
}}"""


def sanitize_taxonomy_record(
    raw_data: Mapping[str, Any],
    *,
    stock_id: str,
    stock_name: str,
    official_industry: str,
    valid_stock_map: Mapping[str, str],
    as_of: date | None = None,
) -> dict[str, Any]:
    """對 AI 回傳的分類結果執行 Enum 防呆與真實台股代號防幻覺清洗。"""
    today_iso = (as_of or datetime.now(TAIPEI_TZ).date()).isoformat()
    sub_industry = str(raw_data.get("sub_industry", "")).strip() or official_industry
    combined_ind = f"{official_industry} {sub_industry}".strip()

    sector_group = str(raw_data.get("sector_group", "")).strip()
    # 相容舊版板塊名稱映射
    if sector_group == "生技醫療與綠能":
        sector_group = "生技醫療與綠能重電"
    elif sector_group == "電子硬體與零組件":
        if any(
            k in combined_ind
            for k in ("零組件", "被動", "PCB", "載板", "散熱", "機殼", "連接器", "電源", "記憶體模組")
        ):
            sector_group = "電子零組件"
        else:
            sector_group = "AI與電子硬體組裝"
    elif sector_group == "軟體、網通與資安":
        sector_group = "AI與電子硬體組裝" if "網通" in combined_ind else "金融、航運與內需服務"

    if sector_group not in VALID_SECTOR_GROUPS:
        if "半導體" in combined_ind:
            sector_group = "半導體"
        elif any(
            k in combined_ind
            for k in ("零組件", "被動", "PCB", "載板", "散熱", "機殼", "連接器", "電源", "記憶體模組")
        ):
            sector_group = "電子零組件"
        elif any(k in combined_ind for k in ("電子", "電腦", "光電", "通信", "網通", "伺服器")):
            sector_group = "AI與電子硬體組裝"
        elif any(k in combined_ind for k in ("生技", "醫療", "製藥", "醫材", "綠能", "重電", "環保", "儲能")):
            sector_group = "生技醫療與綠能重電"
        elif any(
            k in combined_ind
            for k in ("金融", "銀行", "保險", "航運", "貿易", "居家", "觀光", "百貨", "餐飲", "電信", "軟體", "資訊", "數位")
        ):
            sector_group = "金融、航運與內需服務"
        else:
            sector_group = "傳產製造與原物料"

    valuation_regime = str(raw_data.get("valuation_regime", "")).strip()
    if valuation_regime not in VALID_VALUATION_REGIMES:
        valuation_regime = infer_valuation_regime(sector_group, sub_industry, official_industry)

    component_nature = str(raw_data.get("component_nature", "")).strip()
    if component_nature not in VALID_COMPONENT_NATURES:
        if "半導體" in combined_ind:
            component_nature = "主動元件"
        elif any(k in combined_ind for k in ("電子", "電腦", "光電", "通信", "零組件")):
            component_nature = "機構與模組周邊"
        else:
            component_nature = "非電子/不適用"

    supply_chain_role = str(raw_data.get("supply_chain_role", "")).strip()
    if supply_chain_role == "上游(IP/材料/晶圓/原物料)":
        supply_chain_role = "上游(IP/材料/原物料/研發)"
    elif supply_chain_role == "中游(製造/封測/零組件/加工)":
        supply_chain_role = "中游(製造/封測/零組件/製劑加工)"
    if supply_chain_role not in VALID_SUPPLY_CHAIN_ROLES:
        supply_chain_role = "中游(製造/封測/零組件/製劑加工)"

    core_products = str(raw_data.get("core_products", "")).strip()[:60]

    raw_tags = raw_data.get("theme_tags")
    if isinstance(raw_tags, str):
        try:
            raw_tags = json.loads(raw_tags)
        except Exception:  # noqa: BLE001
            raw_tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    theme_tags = [str(t).strip() for t in (raw_tags or []) if str(t).strip()][:3]

    # 防幻覺校驗 peers：必須存在於 valid_stock_map 且不可為自己
    raw_peers = raw_data.get("peers")
    if isinstance(raw_peers, str):
        try:
            raw_peers = json.loads(raw_peers)
        except Exception:  # noqa: BLE001
            raw_peers = [p.strip() for p in raw_peers.split(",") if p.strip()]
    verified_peers: list[str] = []
    seen_codes: set[str] = {stock_id}
    for item in raw_peers or []:
        match = re.search(r"\b(\d{4})\b", str(item))
        if not match:
            continue
        code = match.group(1)
        if code not in seen_codes and code in valid_stock_map:
            seen_codes.add(code)
            verified_peers.append(f"{code} {valid_stock_map[code]}")
        if len(verified_peers) >= 4:
            break

    ic_tags_list = _parse_str_list(raw_data.get("ic_chain_tags"))[:8]
    canonical_sector_key = normalize_canonical_sector(
        sub_industry,
        official_industry,
        stock_id=stock_id,
        ic_chain_tags=ic_tags_list or None,
    )

    out_rec: dict[str, Any] = {
        "stock_id": stock_id,
        "stock_name": stock_name,
        "official_industry": official_industry,
        "sector_group": sector_group,
        "sub_industry": sub_industry,
        "canonical_sector_key": canonical_sector_key,
        "valuation_regime": valuation_regime,
        "component_nature": component_nature,
        "supply_chain_role": supply_chain_role,
        "core_products": core_products,
        "theme_tags": json.dumps(theme_tags, ensure_ascii=False),
        "peers": json.dumps(verified_peers, ensure_ascii=False),
        "updated_at": today_iso,
        "revenue_mix": str(raw_data.get("revenue_mix") or "").strip()[:160],
        "ic_chain_tags": json.dumps(ic_tags_list, ensure_ascii=False) if ic_tags_list else "",
        "hist_pe_range": str(raw_data.get("hist_pe_range") or "").strip(),
        "peer_avg_pe": (
            round(float(raw_data["peer_avg_pe"]), 2)
            if raw_data.get("peer_avg_pe") not in (None, "", 0, 0.0)
            else ""
        ),
    }
    return out_rec


def _parse_str_list(raw: object) -> list[str]:
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except Exception:  # noqa: BLE001
            return [x.strip() for x in raw.split(",") if x.strip()]
    elif isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    return []


def format_taxonomy_badge(rec: Mapping[str, Any] | None) -> str:
    """產生供 Discord 報表與戰情室嵌入的單行標籤字串。"""
    if not rec:
        return ""
    nature = str(rec.get("component_nature", "")).strip()
    sub_ind = str(rec.get("sub_industry", "")).strip()
    products = str(rec.get("core_products", "")).strip()
    rev_mix = str(rec.get("revenue_mix", "")).strip()
    peers_list = _parse_str_list(rec.get("peers", "[]"))

    nature_tag = f"【{nature}】" if nature and nature != "非電子/不適用" else ""
    prod_part = f"（{products}）" if products else ""
    mix_part = f"｜營收比重：{rev_mix[:80]}" if rev_mix else ""
    peers_str = "、".join(peers_list[:4]) if peers_list else "無直接對標"
    return f"🏷️ 細分產業：{nature_tag}{sub_ind}{prod_part}{mix_part} ｜ 🔗 相似同業：{peers_str}"


def format_stage1_taxonomy_header(rec: Mapping[str, Any] | None) -> str:
    """產生注入基本面審計表頭的產業定錨、業務營收來源、估值屬性與同業對標字串。"""
    if not rec:
        return ""
    sid = str(rec.get("stock_id", "")).strip()
    sector_group = str(rec.get("sector_group", "")).strip() or "未分類"
    sub_ind = str(rec.get("sub_industry", "")).strip() or str(rec.get("official_industry", "")).strip() or "未分類"
    canonical_key = str(rec.get("canonical_sector_key", "")).strip() or normalize_canonical_sector(
        sub_ind,
        str(rec.get("official_industry", "")).strip(),
        stock_id=sid,
        ic_chain_tags=_parse_str_list(rec.get("ic_chain_tags")) or None,
    )
    val_regime = str(rec.get("valuation_regime", "")).strip()
    if val_regime not in VALID_VALUATION_REGIMES:
        val_regime = infer_valuation_regime(
            sector_group,
            sub_ind,
            str(rec.get("official_industry", "")).strip(),
        )
    supply_role = str(rec.get("supply_chain_role", "")).strip()
    core_products = str(rec.get("core_products", "")).strip()
    rev_mix = str(rec.get("revenue_mix", "")).strip()
    theme_tags = _parse_str_list(rec.get("theme_tags", "[]"))
    ic_chains = _parse_str_list(rec.get("ic_chain_tags", []))
    hist_pe = str(rec.get("hist_pe_range", "")).strip()
    peers_list = _parse_str_list(rec.get("peers", "[]"))
    peers_str = "、".join(peers_list[:4]) if peers_list else "無直接對標"

    line1_parts = [f"產業定錨：{sector_group} 〉{sub_ind}（標準產業：{canonical_key}）"]
    if supply_role:
        line1_parts.append(f"價值鏈：{supply_role}")
    line1_parts.append(f"估值屬性：{val_regime}")
    line1_parts.append(f"同業：{peers_str}")
    lines = ["｜".join(line1_parts)]

    detail_parts: list[str] = []
    if core_products:
        detail_parts.append(f"主力業務：{core_products}")
    if rev_mix:
        detail_parts.append(f"產品營收比重：{rev_mix}")
    merged_tags = list(dict.fromkeys([*theme_tags, *ic_chains]))[:5]
    if merged_tags:
        detail_parts.append(f"概念與產業鏈：{'、'.join(merged_tags)}")
    if hist_pe:
        detail_parts.append(f"近一年真實PE區間：{hist_pe}")
    peer_avg_pe_val = _parse_float_clean(rec.get("peer_avg_pe"))
    if 0.0 < peer_avg_pe_val <= MAX_VALID_PE_THRESHOLD:
        detail_parts.append(f"同業參考PE：{peer_avg_pe_val:.1f}x")
    if detail_parts:
        lines.append("【業務營收與產業鏈事實】" + "｜".join(detail_parts))
    return "\n".join(lines)


DEFAULT_SECTOR_BENCHMARK_PE: float = 20.0
MIN_VALID_SECTOR_PE_SAMPLES: int = 4
# v7.0.3：寡占細分產業（如電信三雄）真實同業僅 3 檔，不應退回大類（13x）失真；細分產業門檻放寬為 3 檔
MIN_SUBSECTOR_PE_SAMPLES: int = 3
MAX_VALID_PE_THRESHOLD: float = 120.0


def _filter_valid_pes(values: list[ Any] | tuple[Any, ...]) -> list[float]:
    valid: list[float] = []
    for v in values:
        try:
            if v is None or pd.isna(v):
                continue
            num = float(v)
        except (TypeError, ValueError):
            continue
        if 0.0 < num <= MAX_VALID_PE_THRESHOLD:
            valid.append(num)
    return valid


def _infer_broad_sector_group(sector_name: str) -> str:
    text = str(sector_name or "").strip()
    if any(k in text for k in ("半導體", "IC", "晶圓", "封測", "IP")):
        return "半導體"
    if any(k in text for k in ("零組件", "PCB", "載板", "被動元件", "MLCC", "散熱", "機殼", "連接器", "電源", "記憶體模組")):
        return "電子零組件"
    if any(k in text for k in ("電子", "電腦", "伺服器", "光電", "網通", "通信")):
        return "AI與電子硬體組裝"
    if any(k in text for k in ("生技", "醫療", "製藥", "醫材", "綠能", "重電", "環保", "儲能")):
        return "生技醫療與綠能重電"
    if any(k in text for k in ("金融", "銀行", "保險", "航運", "貿易", "觀光", "餐飲", "百貨", "電信", "軟體", "資安", "資訊", "內需")):
        return "金融、航運與內需服務"
    return "傳產製造與原物料"


def compute_sector_median_pe(
    sector_name: str,
    stock_pe_map: Mapping[str, Any] | list[float] | tuple[float, ...],
    *,
    taxonomy_records: Mapping[str, Mapping[str, Any]] | None = None,
    fallback_sector: str | None = None,
    default_pe: float = DEFAULT_SECTOR_BENCHMARK_PE,
) -> float:
    """計算同細分產業中位數本益比（Sector Benchmark PE）。

    規則（SASD v5.4.0 Phase 2）：
    1. 過濾掉同細分產業內 ``PE <= 0``（虧損）或 ``PE > 120``（極端離群值）的樣本。
    2. 若同細分產業有效樣本數 >= 4 檔，取其中位數（Median）作為 ``sector_benchmark_pe``。
    3. 若細分產業樣本數 < 4 檔，自動向上回退（Fallback）至大分類（如「半導體業」或「電子工業」）中位數，或預設基準 ``20.0``。
    """
    target_sector = str(sector_name or "").strip()

    if isinstance(stock_pe_map, (list, tuple)):
        valid = _filter_valid_pes(stock_pe_map)
        if len(valid) >= MIN_VALID_SECTOR_PE_SAMPLES:
            return round(float(statistics.median(valid)), 2)
        return float(default_pe)

    if not isinstance(stock_pe_map, Mapping) or not stock_pe_map:
        return float(default_pe)

    # Case A: stock_pe_map 是 {sector_name: [pe1, pe2, ...]} 結構
    first_val = next(iter(stock_pe_map.values()))
    if isinstance(first_val, (list, tuple)):
        direct_pes = _filter_valid_pes(list(stock_pe_map.get(target_sector, [])))
        if len(direct_pes) >= MIN_SUBSECTOR_PE_SAMPLES:
            return round(float(statistics.median(direct_pes)), 2)
        broad_Candidates = [
            fallback_sector,
            _infer_broad_sector_group(target_sector),
            "半導體業" if "半導體" in _infer_broad_sector_group(target_sector) else "電子工業",
        ]
        for b_key in broad_Candidates:
            if b_key and b_key in stock_pe_map:
                broad_pes = _filter_valid_pes(list(stock_pe_map[b_key]))
                if len(broad_pes) >= MIN_VALID_SECTOR_PE_SAMPLES:
                    return round(float(statistics.median(broad_pes)), 2)
        return float(default_pe)

    # Case B: stock_pe_map 是 {stock_id: pe} 或 {stock_id: {"pe": pe, "sub_industry": ..., ...}}
    tax_map: Mapping[str, Mapping[str, Any]] = taxonomy_records or {}
    if not tax_map:
        default_cache_path = Path("finmind_reports/.state/stock_taxonomy.json")
        if default_cache_path.is_file():
            try:
                loaded = json.loads(default_cache_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    tax_map = loaded
            except Exception:  # noqa: BLE001
                tax_map = {}

    sub_sector_pes: list[float] = []
    broad_sector_pes: list[float] = []
    all_valid_pes: list[float] = []
    has_any_sector_metadata = False

    inferred_broad = fallback_sector or _infer_broad_sector_group(target_sector)

    for sid, entry in stock_pe_map.items():
        sid_str = str(sid).strip()
        if isinstance(entry, Mapping):
            raw_pe = entry.get("pe", entry.get("trailing_pe", entry.get("forward_pe")))
            sub_ind = str(entry.get("sub_industry") or entry.get("sector") or "").strip()
            sec_grp = str(entry.get("sector_group") or entry.get("official_industry") or "").strip()
            if sub_ind or sec_grp:
                has_any_sector_metadata = True
        else:
            raw_pe = entry
            rec = tax_map.get(sid_str) if isinstance(tax_map, Mapping) else None
            if isinstance(rec, Mapping):
                has_any_sector_metadata = True
                sub_ind = str(rec.get("sub_industry") or "").strip()
                sec_grp = str(rec.get("sector_group") or rec.get("official_industry") or "").strip()
            else:
                sub_ind = ""
                sec_grp = ""

        valid_list = _filter_valid_pes([raw_pe])
        if not valid_list:
            continue
        pe_val = valid_list[0]
        all_valid_pes.append(pe_val)

        if target_sector and sub_ind == target_sector:
            sub_sector_pes.append(pe_val)
            if sec_grp and not fallback_sector:
                inferred_broad = sec_grp

        if sec_grp and (
            sec_grp == inferred_broad
            or sec_grp == target_sector
            or (inferred_broad in sec_grp)
            or (sec_grp in inferred_broad)
            or ("半導體" in inferred_broad and "半導體" in sec_grp)
            or ("電子" in inferred_broad and "電子" in sec_grp)
        ):
            broad_sector_pes.append(pe_val)

    # 若呼叫端直接傳入「同細分產業個股之 {stock_id: pe} 映射」（無額外分類 metadata）
    if not has_any_sector_metadata:
        if len(all_valid_pes) >= MIN_VALID_SECTOR_PE_SAMPLES:
            return round(float(statistics.median(all_valid_pes)), 2)
        return float(default_pe)

    if len(sub_sector_pes) >= MIN_SUBSECTOR_PE_SAMPLES:
        return round(float(statistics.median(sub_sector_pes)), 2)

    if len(broad_sector_pes) >= MIN_VALID_SECTOR_PE_SAMPLES:
        return round(float(statistics.median(broad_sector_pes)), 2)

    return float(default_pe)


def build_sector_metrics_from_prices(prices_df: pd.DataFrame | None) -> dict[str, dict[str, Any]]:
    """從 `daily/{date}_prices.csv` 快速彙整全市場個股最新 `{close, ma17, ret_pct, industry_category}`。"""
    if prices_df is None or prices_df.empty or "stock_id" not in prices_df.columns:
        return {}
    frame = prices_df.copy()
    frame["stock_id"] = frame["stock_id"].astype(str).str.strip()
    if "date" in frame.columns:
        frame = frame.sort_values(["stock_id", "date"], kind="stable")

    metrics: dict[str, dict[str, Any]] = {}
    for sid, grp in frame.groupby("stock_id", sort=False):
        if not sid or grp.empty:
            continue
        last = grp.iloc[-1]
        try:
            close_f = float(last.get("close"))
        except (TypeError, ValueError):
            continue
        if pd.isna(close_f) or close_f <= 0:
            continue
        ma17_raw = last.get("MA17")
        try:
            ma17_f = float(ma17_raw) if ma17_raw is not None and not pd.isna(ma17_raw) else None
        except (TypeError, ValueError):
            ma17_f = None
        if ma17_f is None and len(grp) >= 17:
            c_tail = pd.to_numeric(grp["close"], errors="coerce").dropna().tail(17)
            if len(c_tail) == 17:
                ma17_f = float(c_tail.mean())
        if ma17_f is None or ma17_f <= 0:
            continue

        ret_pct = 0.0
        if len(grp) >= 2:
            try:
                prev_c = float(grp.iloc[-2].get("close"))
                if prev_c > 0 and not pd.isna(prev_c):
                    ret_pct = round((close_f - prev_c) / prev_c * 100.0, 2)
            except (TypeError, ValueError):
                ret_pct = 0.0
        metrics[str(sid)] = {
            "close": close_f,
            "ma17": ma17_f,
            "ret_pct": ret_pct,
            "industry_category": str(last.get("industry_category") or "").strip(),
        }
    return metrics


def compute_sector_breadth(
    sector_name: str,
    stock_metrics: Mapping[str, Mapping[str, Any]],
    *,
    taxonomy_records: Mapping[str, Mapping[str, Any]],
    target_stock_id: str | None = None,
) -> dict[str, Any]:
    """計算同細分產業資金共振度（SASD v5.9.3：若細分 sub_industry 樣本 < 3 檔，自動回退至官方 industry_category 或 sector_group）。"""
    target = str(sector_name or "").strip()
    members = [
        sid for sid, rec in taxonomy_records.items()
        if str(rec.get("sub_industry") or "").strip() == target and sid in stock_metrics
    ]
    if len(members) < 3 and target_stock_id and str(target_stock_id) in taxonomy_records:
        t_rec = taxonomy_records[str(target_stock_id)]
        off_ind = str(t_rec.get("official_industry") or "").strip()
        sec_grp = str(t_rec.get("sector_group") or "").strip()
        if off_ind:
            off_members = [
                sid for sid, rec in taxonomy_records.items()
                if str(rec.get("official_industry") or "").strip() == off_ind and sid in stock_metrics
            ]
            if len(off_members) >= len(members):
                members = off_members
                target = off_ind
        if len(members) < 3 and sec_grp:
            grp_members = [
                sid for sid, rec in taxonomy_records.items()
                if str(rec.get("sector_group") or "").strip() == sec_grp and sid in stock_metrics
            ]
            if len(grp_members) >= len(members):
                members = grp_members
                target = sec_grp
    if not members and target:
        members = [
            sid for sid, m in stock_metrics.items()
            if isinstance(m, Mapping) and str(m.get("industry_category") or "").strip() == target
        ]
    above = 0
    valid = 0
    for sid in members:
        m = stock_metrics[sid]
        try:
            close, ma17 = float(m["close"]), float(m["ma17"])
        except (KeyError, TypeError, ValueError):
            continue
        if pd.isna(close) or pd.isna(ma17):
            continue
        valid += 1
        above += 1 if close >= ma17 else 0

    percentile: float | None = None
    if target_stock_id is not None and str(target_stock_id) in members and len(members) >= 2:
        rets = {sid: float(stock_metrics[sid].get("ret_pct") or 0.0) for sid in members}
        mine = rets[str(target_stock_id)]
        below = sum(1 for v in rets.values() if v < mine)
        percentile = round(below / (len(rets) - 1) * 100.0, 1)

    return {
        "sector_name": target,
        "member_count": valid,
        "above_ma17_count": above,
        "breadth_pct": round(above / valid * 100.0, 1) if valid else 0.0,
        "return_percentile": percentile,
    }


class TaxonomyService:
    """管理本地 stock_taxonomy.json 與 Google Sheets [08_Stock_Taxonomy] 雙向快取與 AI 生成。"""

    def __init__(
        self,
        cache_path: Path = Path("finmind_reports/.state/stock_taxonomy.json"),
        ttl_days: int = 90,
        sheet_tab_name: str = TAXONOMY_SHEET_NAME,
    ) -> None:
        self.cache_path = cache_path
        self.ttl_days = ttl_days
        self.sheet_tab_name = sheet_tab_name
        self._records: dict[str, dict[str, Any]] = {}
        self._loaded = False

    def load(self) -> dict[str, dict[str, Any]]:
        if self._loaded:
            return self._records
        if self.cache_path.is_file():
            try:
                data = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for sid_k, rec_v in data.items():
                        if isinstance(rec_v, dict) and not str(rec_v.get("canonical_sector_key") or "").strip():
                            rec_v["canonical_sector_key"] = normalize_canonical_sector(
                                str(rec_v.get("sub_industry") or ""),
                                str(rec_v.get("official_industry") or ""),
                                stock_id=str(rec_v.get("stock_id") or sid_k),
                                ic_chain_tags=_parse_str_list(rec_v.get("ic_chain_tags")) or None,
                            )
                    self._records = data
                    self._loaded = True
                    return self._records
            except Exception:  # noqa: BLE001
                logger.warning("Failed to load local taxonomy JSON, trying Google Sheets")
        # Fallback: 從 Google Sheets 08_Stock_Taxonomy 拉取重建
        self._pull_from_gsheet()
        self._loaded = True
        return self._records

    def save_local(self) -> None:
        _atomic_write_json(self.cache_path, self._records)

    def _is_fresh(self, rec: Mapping[str, Any], as_of: date) -> bool:
        updated_str = str(rec.get("updated_at", "")).strip()
        if not updated_str or not rec.get("sub_industry"):
            return False
        try:
            updated_date = date.fromisoformat(updated_str[:10])
            return (as_of - updated_date).days <= self.ttl_days
        except ValueError:
            return False

    def get_cached(self, stock_id: str) -> dict[str, Any] | None:
        self.load()
        rec = self._records.get(str(stock_id).strip())
        if rec:
            if not str(rec.get("valuation_regime", "")).strip():
                rec["valuation_regime"] = infer_valuation_regime(
                    str(rec.get("sector_group", "")),
                    str(rec.get("sub_industry", "")),
                    str(rec.get("official_industry", "")),
                )
            if not str(rec.get("canonical_sector_key", "")).strip():
                rec["canonical_sector_key"] = normalize_canonical_sector(
                    str(rec.get("sub_industry", "")),
                    str(rec.get("official_industry", "")),
                    stock_id=str(stock_id).strip(),
                    ic_chain_tags=_parse_str_list(rec.get("ic_chain_tags")) or None,
                )
        return rec

    def compute_sector_median_pe(
        self,
        sector_name: str,
        stock_pe_map: Mapping[str, Any] | list[float] | tuple[float, ...],
        *,
        fallback_sector: str | None = None,
        default_pe: float = DEFAULT_SECTOR_BENCHMARK_PE,
    ) -> float:
        """透過本地已載入之 08_Stock_Taxonomy 分類知識庫計算同產業 PE 中位數。"""
        self.load()
        return compute_sector_median_pe(
            sector_name,
            stock_pe_map,
            taxonomy_records=self._records,
            fallback_sector=fallback_sector,
            default_pe=default_pe,
        )

    def compute_sector_breadth(
        self,
        sector_name: str,
        stock_metrics: Mapping[str, Mapping[str, Any]],
        *,
        target_stock_id: str | None = None,
    ) -> dict[str, Any]:
        """透過本地 08_Stock_Taxonomy 分類知識庫計算細分產業資金共振度 (SectorBreadth)。"""
        self.load()
        return compute_sector_breadth(
            sector_name,
            stock_metrics,
            taxonomy_records=self._records,
            target_stock_id=target_stock_id,
        )

    def get_or_create_sync(
        self,
        stock_id: str,
        stock_name: str = "",
        official_industry: str = "",
        valid_stock_map: Mapping[str, str] | None = None,
        as_of: date | None = None,
        sync_sheet: bool = False,
        task_type: str = "TAXONOMY",
    ) -> dict[str, Any]:
        """同步取得單股細分產業與同業資訊（若快取未命中則呼叫免費版 Gemini Lite）。"""
        self.load()
        sid = str(stock_id).strip()
        today = as_of or datetime.now(TAIPEI_TZ).date()
        existing = self._records.get(sid)
        if existing and self._is_fresh(existing, today):
            if not str(existing.get("valuation_regime", "")).strip():
                existing["valuation_regime"] = infer_valuation_regime(
                    str(existing.get("sector_group", "")),
                    str(existing.get("sub_industry", "")),
                    str(existing.get("official_industry", "")),
                )
            if (
                not os.getenv("PYTEST_CURRENT_TEST")
                and not existing.get("tax_v2_probed")
                and not str(existing.get("revenue_mix") or "").strip()
                and not _parse_str_list(existing.get("ic_chain_tags"))
            ):
                ic_chains = fetch_tpex_industry_chain(sid)
                moneydj_info = fetch_moneydj_revenue_mix(sid)
                if ic_chains:
                    existing["ic_chain_tags"] = json.dumps(ic_chains, ensure_ascii=False)
                if moneydj_info.get("revenue_mix"):
                    existing["revenue_mix"] = str(moneydj_info["revenue_mix"]).strip()[:160]
                if moneydj_info.get("hist_pe_range"):
                    existing["hist_pe_range"] = str(moneydj_info["hist_pe_range"]).strip()
                if moneydj_info.get("peer_avg_pe"):
                    existing["peer_avg_pe"] = round(float(moneydj_info["peer_avg_pe"]), 2)
                existing["canonical_sector_key"] = normalize_canonical_sector(
                    str(existing.get("sub_industry") or ""),
                    str(existing.get("official_industry") or ""),
                    stock_id=sid,
                    ic_chain_tags=ic_chains or _parse_str_list(existing.get("ic_chain_tags")) or None,
                )
                existing["tax_v2_probed"] = today.isoformat()
                self.save_local()
                if sync_sheet:
                    self.sync_to_gsheet()
            return existing

        s_name = stock_name or (existing or {}).get("stock_name", "") or (valid_stock_map or {}).get(sid, sid)
        off_ind = official_industry or (existing or {}).get("official_industry", "其他")
        ic_chains: list[str] = []
        moneydj_info: dict[str, Any] = {}
        if not os.getenv("PYTEST_CURRENT_TEST"):
            ic_chains = fetch_tpex_industry_chain(sid)
            moneydj_info = fetch_moneydj_revenue_mix(sid)
        raw_dict: dict[str, Any] = {}
        if os.getenv("GEMINI_API_KEY", "").strip():
            biz_desc = fetch_yahoo_company_profile(sid)
            prompt = build_taxonomy_prompt(
                sid,
                s_name,
                off_ind,
                biz_desc,
                ic_chain_tags=ic_chains,
                revenue_mix=str(moneydj_info.get("revenue_mix") or ""),
            )

            model_name = get_gemini_model()
            try:
                meta = asyncio.run(
                    ask_gemini_with_meta(
                        prompt,
                        model=model_name,
                        tag=f"taxonomy_{sid}",
                        task_type=task_type,
                        stock_id=sid,
                        custom_id=f"{task_type}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{sid}",
                        blocking_bq_log=True,
                    )
                )
                text = re.sub(r"^```(?:json)?|```$", "", str(meta.text or "").strip(), flags=re.MULTILINE).strip()
                start, end = text.find("{"), text.rfind("}")
                if start >= 0 and end > start:
                    raw_dict = json.loads(text[start : end + 1])
            except Exception as exc:  # noqa: BLE001
                logger.warning("Gemini taxonomy generation failed for %s: %s", sid, exc)

        stock_map = dict(valid_stock_map) if valid_stock_map else {}
        if not stock_map:
            stock_map = load_registry_stock_map()
            for k, v in self._records.items():
                stock_map.setdefault(k, str(v.get("stock_name", k)))
        if ic_chains and "ic_chain_tags" not in raw_dict:
            raw_dict["ic_chain_tags"] = ic_chains
        if moneydj_info.get("revenue_mix") and "revenue_mix" not in raw_dict:
            raw_dict["revenue_mix"] = moneydj_info["revenue_mix"]
        if moneydj_info.get("hist_pe_range") and "hist_pe_range" not in raw_dict:
            raw_dict["hist_pe_range"] = moneydj_info["hist_pe_range"]
        if moneydj_info.get("peer_avg_pe") and "peer_avg_pe" not in raw_dict:
            raw_dict["peer_avg_pe"] = moneydj_info["peer_avg_pe"]
        record = sanitize_taxonomy_record(
            raw_dict,
            stock_id=sid,
            stock_name=s_name,
            official_industry=off_ind,
            valid_stock_map=stock_map,
            as_of=today,
        )
        if not raw_dict or not str(raw_dict.get("sub_industry") or "").strip():
            # AI 失敗：回傳官方分類退回值但不寫入快取，避免毒化 90 天 TTL。
            return record
        self._records[sid] = record
        self.save_local()
        if sync_sheet:
            self.sync_to_gsheet()
        return record

    def ensure_batch(
        self,
        stocks_df: pd.DataFrame,
        valid_stock_map: Mapping[str, str],
        *,
        as_of: date | None = None,
        call_interval_sec: float = 4.2,
        sync_sheet: bool = True,
        task_type: str = "TAXONOMY",
    ) -> dict[str, dict[str, Any]]:
        """批次補齊訊號股之細分產業與同業標籤，若有任何新增則同步寫回本地 JSON 與 Google Sheets。"""
        self.load()
        today = as_of or datetime.now(TAIPEI_TZ).date()
        updated_any = False

        if stocks_df is not None and not stocks_df.empty:
            dedup = stocks_df.drop_duplicates(subset=["stock_id"])
            for row in dedup.itertuples(index=False):
                sid = str(row.stock_id).strip()
                if not sid or sid == "-":
                    continue
                existing = self._records.get(sid)
                need_v2_static = bool(
                    existing
                    and self._is_fresh(existing, today)
                    and not os.getenv("PYTEST_CURRENT_TEST")
                    and not existing.get("tax_v2_probed")
                    and not str(existing.get("revenue_mix") or "").strip()
                    and not _parse_str_list(existing.get("ic_chain_tags"))
                )
                if existing and self._is_fresh(existing, today) and not need_v2_static:
                    continue
                s_name = str(getattr(row, "stock_name", "") or valid_stock_map.get(sid, sid)).strip()
                off_ind = str(getattr(row, "industry_category", "") or "其他").strip()
                before_snapshot = dict(existing) if isinstance(existing, dict) else None
                rec_after = self.get_or_create_sync(
                    sid,
                    stock_name=s_name,
                    official_industry=off_ind,
                    valid_stock_map=valid_stock_map,
                    as_of=today,
                    sync_sheet=False,
                    task_type=task_type,
                )
                if before_snapshot is None or rec_after != before_snapshot:
                    updated_any = True
                time.sleep(0.35 if need_v2_static else call_interval_sec)

        if updated_any and sync_sheet:
            self.sync_to_gsheet()
        return self._records

    def _pull_from_gsheet(self) -> None:
        creds = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
        if creds and Path(creds).is_file():
            pass
        elif Path("certs/sheetbot.json").is_file():
            creds = "certs/sheetbot.json"
        elif Path("sheetbot.json").is_file():
            creds = "sheetbot.json"
        sheet_id = os.getenv("GSHEET_SPREADSHEET_ID", "").strip()
        if not creds or not sheet_id:
            return
        try:
            gc = gspread.service_account(filename=creds)
            sh = gc.open_by_key(sheet_id)
            ws = sh.worksheet(self.sheet_tab_name)
            rows = ws.get_all_records()
            for r in rows:
                sid = str(r.get("stock_id", "")).strip()
                if sid:
                    self._records[sid] = {col: r.get(col, "") for col in TAXONOMY_HEADERS}
            if self._records:
                self.save_local()
        except Exception:  # noqa: BLE001
            pass

    def sync_to_gsheet(self) -> int:
        creds = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
        if creds and Path(creds).is_file():
            pass
        elif Path("certs/sheetbot.json").is_file():
            creds = "certs/sheetbot.json"
        elif Path("sheetbot.json").is_file():
            creds = "sheetbot.json"
        sheet_id = os.getenv("GSHEET_SPREADSHEET_ID", "").strip()
        if not creds or not sheet_id or not self._records:
            return 0
        try:
            gc = gspread.service_account(filename=creds)
            sh = gc.open_by_key(sheet_id)
            existing_tabs = {ws.title: ws for ws in sh.worksheets()}
            if self.sheet_tab_name not in existing_tabs:
                ws = sh.add_worksheet(
                    title=self.sheet_tab_name,
                    rows=max(len(self._records) + 100, 500),
                    cols=len(TAXONOMY_HEADERS),
                )
            else:
                ws = existing_tabs[self.sheet_tab_name]

            sorted_recs = [
                self._records[k] for k in sorted(self._records.keys())
            ]
            matrix: list[list[Any]] = [TAXONOMY_HEADERS]
            for rec in sorted_recs:
                row_vals: list[Any] = []
                for col in TAXONOMY_HEADERS:
                    val = rec.get(col, "")
                    if val is None:
                        val = ""
                    elif isinstance(val, (list, dict)):
                        val = json.dumps(val, ensure_ascii=False)
                    row_vals.append(val)
                matrix.append(row_vals)

            ws.clear()
            end_cell = gspread.utils.rowcol_to_a1(len(matrix), len(TAXONOMY_HEADERS))
            ws.update(
                range_name=f"A1:{end_cell}",
                values=matrix,
                value_input_option="USER_ENTERED",
            )
            return len(sorted_recs)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to sync 08_Stock_Taxonomy to Google Sheets: %s", exc)
            return 0
