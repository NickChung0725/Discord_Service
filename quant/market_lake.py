"""本地全市場台股量化資料湖 (`quant/market_lake.py`).

SASD v6.5.0（PLAN 2）：
- 零外部新依賴：採純標準庫 SQLite（WAL 模式）儲存全市場歷史日 K、三大法人買賣超、
  個股融資融券、每日 PE/PB/殖利率、除權息與減資公司行動、週集保大戶分散、月營收、
  季財報寬表、官方注意/處置公告、大盤指數與 Google Sheets 歷史訊號鏡像。
- 90%+ 來源使用免費官方 TWSE / TPEx / TDCC OpenAPI（每日增量約 10 秒、0 FinMind 額度）。
- Per-host 序列化限流（`1.2~1.8s` + 隨機抖動 + 嚴格 TLS + 指數退避重試），避開 TPEx WAF 斷線。
- 兩大回測防呆鐵律：
  1. Point-in-Time (`available_date`)：月營收以次月 10 日、季報依法定截止日 (5/15, 8/14, 11/14, 3/31) 揭露。
  2. 保留已下市股 (`stock_master.status = 'DELISTED'`) 避免倖存者偏差。
- 嚴格隱私隔離：個人台新對帳單鏡像一律寫入獨立 `data/private_trades_local.sqlite3`（不含 `account_no`），
  僅於明確指定 `--include-private` 時執行，絕不混入 `data/market_lake.sqlite3`。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from datetime import date, datetime, timedelta
import csv
import io
import json
import logging
import os
from pathlib import Path
import random
import re
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import pandas as pd
import requests

logger = logging.getLogger(__name__)

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
DEFAULT_MARKET_LAKE_PATH = Path("data") / "market_lake.sqlite3"
DEFAULT_PRIVATE_TRADES_PATH = Path("data") / "private_trades_local.sqlite3"

FOUR_DIGIT_RE = re.compile(r"^\d{4}$")
ROC_DATE_RE = re.compile(r"^(\d{2,3})[/\-年.](\d{1,2})[/\-月.](\d{1,2})")
ISO_DATE_RE = re.compile(r"^(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})")
COMPACT_ISO_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
COMPACT_ROC_RE = re.compile(r"^(\d{3})(\d{2})(\d{2})$")
YM_RE = re.compile(r"^(\d{4})[/\-]?(\d{2})$")
YQ_RE = re.compile(r"^(\d{4})\s*Q([1-4])$", re.IGNORECASE)

# 常見 Google Sheets 被轉成數字而遺失前導零之台股 ETF 對照
_KNOWN_ZERO_PREFIX_ETFS: dict[str, str] = {
    "50": "0050",
    "51": "0051",
    "52": "0052",
    "53": "0053",
    "55": "0055",
    "56": "0056",
    "57": "0057",
    "61": "0061",
    "692": "00692",
    "713": "00713",
    "733": "00733",
    "757": "00757",
    "850": "00850",
    "878": "00878",
    "881": "00881",
    "891": "00891",
    "892": "00892",
    "900": "00900",
    "915": "00915",
    "919": "00919",
    "929": "00929",
    "939": "00939",
    "940": "00940",
    "6208": "006208",
}

MARKET_LAKE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS stock_master (
    stock_id TEXT PRIMARY KEY,
    stock_name TEXT NOT NULL DEFAULT '',
    market TEXT NOT NULL DEFAULT '',
    industry_category TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    first_seen TEXT NOT NULL DEFAULT '',
    last_seen TEXT NOT NULL DEFAULT '',
    missing_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS daily_bars (
    stock_id TEXT NOT NULL,
    date TEXT NOT NULL,
    market TEXT NOT NULL DEFAULT '',
    open REAL,
    high REAL,
    low REAL,
    close REAL NOT NULL,
    volume_shares INTEGER NOT NULL DEFAULT 0,
    turnover_twd REAL NOT NULL DEFAULT 0.0,
    transactions INTEGER NOT NULL DEFAULT 0,
    spread REAL NOT NULL DEFAULT 0.0,
    adj_factor REAL NOT NULL DEFAULT 1.0,
    adj_open REAL,
    adj_high REAL,
    adj_low REAL,
    adj_close REAL,
    PRIMARY KEY (stock_id, date)
);
CREATE INDEX IF NOT EXISTS idx_daily_bars_date ON daily_bars (date);

CREATE TABLE IF NOT EXISTS corporate_actions (
    stock_id TEXT NOT NULL,
    ex_date TEXT NOT NULL,
    action_type TEXT NOT NULL,
    cash_div REAL NOT NULL DEFAULT 0.0,
    stock_div REAL NOT NULL DEFAULT 0.0,
    prev_close REAL,
    ref_price REAL,
    ratio REAL,
    source TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (stock_id, ex_date, action_type)
);

CREATE TABLE IF NOT EXISTS daily_institutional (
    stock_id TEXT NOT NULL,
    date TEXT NOT NULL,
    foreign_net_shares INTEGER NOT NULL DEFAULT 0,
    trust_net_shares INTEGER NOT NULL DEFAULT 0,
    dealer_self_net_shares INTEGER NOT NULL DEFAULT 0,
    dealer_hedge_net_shares INTEGER NOT NULL DEFAULT 0,
    total_net_shares INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (stock_id, date)
);
CREATE INDEX IF NOT EXISTS idx_daily_inst_date ON daily_institutional (date);

CREATE TABLE IF NOT EXISTS daily_margin (
    stock_id TEXT NOT NULL,
    date TEXT NOT NULL,
    margin_buy INTEGER NOT NULL DEFAULT 0,
    margin_sell INTEGER NOT NULL DEFAULT 0,
    margin_balance INTEGER NOT NULL DEFAULT 0,
    margin_limit INTEGER NOT NULL DEFAULT 0,
    short_buy INTEGER NOT NULL DEFAULT 0,
    short_sell INTEGER NOT NULL DEFAULT 0,
    short_balance INTEGER NOT NULL DEFAULT 0,
    offset_qty INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (stock_id, date)
);
CREATE INDEX IF NOT EXISTS idx_daily_margin_date ON daily_margin (date);

CREATE TABLE IF NOT EXISTS daily_valuation (
    stock_id TEXT NOT NULL,
    date TEXT NOT NULL,
    close REAL,
    pe REAL,
    pb REAL,
    dividend_yield REAL,
    PRIMARY KEY (stock_id, date)
);
CREATE INDEX IF NOT EXISTS idx_daily_val_date ON daily_valuation (date);

CREATE TABLE IF NOT EXISTS weekly_tdcc (
    stock_id TEXT NOT NULL,
    week_date TEXT NOT NULL,
    total_holders INTEGER NOT NULL DEFAULT 0,
    pct_400_plus REAL NOT NULL DEFAULT 0.0,
    pct_1000_plus REAL NOT NULL DEFAULT 0.0,
    pct_retail_under_10 REAL NOT NULL DEFAULT 0.0,
    shares_1000_plus INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (stock_id, week_date)
);
CREATE INDEX IF NOT EXISTS idx_weekly_tdcc_date ON weekly_tdcc (week_date);

CREATE TABLE IF NOT EXISTS monthly_revenue (
    stock_id TEXT NOT NULL,
    rev_ym TEXT NOT NULL,
    revenue REAL,
    mom_pct REAL,
    yoy_pct REAL,
    cum_revenue REAL,
    cum_yoy_pct REAL,
    available_date TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (stock_id, rev_ym)
);
CREATE INDEX IF NOT EXISTS idx_monthly_rev_avail ON monthly_revenue (available_date, stock_id);

CREATE TABLE IF NOT EXISTS quarterly_financials (
    stock_id TEXT NOT NULL,
    year_qtr TEXT NOT NULL,
    revenue REAL,
    gross_margin_pct REAL,
    op_margin_pct REAL,
    net_margin_pct REAL,
    eps REAL,
    ttm_eps REAL,
    roe_pct REAL,
    ocf REAL,
    capex REAL,
    fcf REAL,
    ocf_to_ni_pct REAL,
    contract_liab REAL,
    inventory REAL,
    ar REAL,
    available_date TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (stock_id, year_qtr)
);
CREATE INDEX IF NOT EXISTS idx_qtr_fin_avail ON quarterly_financials (available_date, stock_id);

CREATE TABLE IF NOT EXISTS daily_alerts (
    stock_id TEXT NOT NULL,
    date TEXT NOT NULL,
    alert_type TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    match_interval_min INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (stock_id, date, alert_type)
);

CREATE TABLE IF NOT EXISTS index_daily (
    symbol TEXT NOT NULL,
    date TEXT NOT NULL,
    open REAL,
    high REAL,
    low REAL,
    close REAL NOT NULL,
    volume REAL NOT NULL DEFAULT 0.0,
    margin_total_yi REAL,
    futures_foreign_net_oi REAL,
    regime_light TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (symbol, date)
);

CREATE TABLE IF NOT EXISTS sheet_signal_history (
    source_tab TEXT NOT NULL,
    pk_key TEXT NOT NULL,
    signal_date TEXT NOT NULL DEFAULT '',
    strategy_id TEXT NOT NULL DEFAULT '',
    pick_category TEXT NOT NULL DEFAULT '',
    stock_id TEXT NOT NULL DEFAULT '',
    stock_name TEXT NOT NULL DEFAULT '',
    score REAL,
    audit_grade TEXT NOT NULL DEFAULT '',
    outcome_status_10d TEXT NOT NULL DEFAULT '',
    net_return_5d_pct REAL,
    net_return_10d_pct REAL,
    mfe_10d_pct REAL,
    mae_10d_pct REAL,
    is_whipsawed INTEGER NOT NULL DEFAULT 0,
    is_false_negative_miss INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (source_tab, pk_key)
);
CREATE INDEX IF NOT EXISTS idx_sheet_sig_tab_date ON sheet_signal_history (source_tab, signal_date);

CREATE TABLE IF NOT EXISTS ingest_progress (
    dataset TEXT NOT NULL,
    target_date TEXT NOT NULL,
    status TEXT NOT NULL,
    row_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    error_msg TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (dataset, target_date)
);
"""

PRIVATE_TRADES_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS personal_statement (
    pk_key TEXT PRIMARY KEY,
    trade_date TEXT NOT NULL,
    settlement_date TEXT NOT NULL DEFAULT '',
    order_no TEXT NOT NULL DEFAULT '',
    stock_no TEXT NOT NULL,
    stock_name TEXT NOT NULL DEFAULT '',
    is_etf INTEGER NOT NULL DEFAULT 0,
    order_type TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    filled_qty REAL NOT NULL DEFAULT 0.0,
    filled_price REAL NOT NULL DEFAULT 0.0,
    gross_amount REAL NOT NULL DEFAULT 0.0,
    fee REAL NOT NULL DEFAULT 0.0,
    tax REAL NOT NULL DEFAULT 0.0,
    net_amount REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS personal_realized_pnl (
    pk_key TEXT PRIMARY KEY,
    record_date TEXT NOT NULL,
    record_type TEXT NOT NULL DEFAULT '',
    stock_no TEXT NOT NULL,
    stock_name TEXT NOT NULL DEFAULT '',
    is_etf INTEGER NOT NULL DEFAULT 0,
    qty REAL NOT NULL DEFAULT 0.0,
    buy_price REAL NOT NULL DEFAULT 0.0,
    sell_price REAL NOT NULL DEFAULT 0.0,
    net_amount REAL NOT NULL DEFAULT 0.0,
    realized_pnl REAL NOT NULL DEFAULT 0.0,
    realized_return_pct REAL
);

CREATE TABLE IF NOT EXISTS personal_thesis_memory (
    position_id TEXT PRIMARY KEY,
    stock_no TEXT NOT NULL,
    stock_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    entry_source TEXT NOT NULL DEFAULT '',
    opened_date TEXT NOT NULL DEFAULT '',
    current_qty REAL NOT NULL DEFAULT 0.0,
    avg_cost_price REAL NOT NULL DEFAULT 0.0,
    initial_tp1 REAL,
    initial_tp2 REAL,
    initial_sl REAL,
    trailing_stop REAL
);
"""


# --------------------------------------------------------------------------- #
# Pure Parsing & Point-in-Time Utilities
# --------------------------------------------------------------------------- #
def _now_iso() -> str:
    return datetime.now(TAIPEI_TZ).isoformat(timespec="seconds")


def clean_int(val: object, default: int = 0) -> int:
    if val is None:
        return default
    txt = str(val).strip().replace(",", "").replace(" ", "")
    if txt in ("", "-", "--", "---", "N/A", "nan", "None", "X", "除息", "除權", "除權息"):
        return default
    try:
        return int(round(float(txt)))
    except (ValueError, TypeError):
        return default


def clean_float(val: object, default: float | None = None) -> float | None:
    if val is None:
        return default
    txt = str(val).strip().replace(",", "").replace("%", "").replace(" ", "")
    if txt in ("", "-", "--", "---", "N/A", "nan", "None", "X", "除息", "除權", "除權息"):
        return default
    try:
        out = float(txt)
        return out if out == out else default
    except (ValueError, TypeError):
        return default


def parse_tw_date(raw: object) -> str | None:
    """將民國年 (115/12/04、1151204、115年12月04日) 或西元年轉為 YYYY-MM-DD。"""
    if raw is None:
        return None
    txt = str(raw).strip().replace("日", "")
    if not txt:
        return None
    m = ISO_DATE_RE.match(txt)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1990 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m = COMPACT_ISO_RE.match(txt)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1990 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m = ROC_DATE_RE.match(txt)
    if m:
        y, mo, d = int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3))
        if 1990 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m = COMPACT_ROC_RE.match(txt)
    if m:
        y, mo, d = int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3))
        if 1990 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


def parse_roc_or_iso_ym(raw: object) -> str | None:
    """將 '11510' / '115/10' / '2026-10' / '202610' 轉為 'YYYY-MM'。"""
    if raw is None:
        return None
    txt = str(raw).strip()
    if not txt:
        return None
    m = YM_RE.match(txt)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if 1990 <= y <= 2100 and 1 <= mo <= 12:
            return f"{y:04d}-{mo:02d}"
    m_roc = re.match(r"^(\d{2,3})[/\-]?(\d{2})$", txt)
    if m_roc:
        y, mo = int(m_roc.group(1)) + 1911, int(m_roc.group(2))
        if 1990 <= y <= 2100 and 1 <= mo <= 12:
            return f"{y:04d}-{mo:02d}"
    return None


def monthly_revenue_available_date(rev_ym: str) -> str:
    """台股月營收 Point-in-Time 法定揭露日（預設次月 10 日，嚴防回測偷看未來）。"""
    parsed = parse_roc_or_iso_ym(rev_ym) or rev_ym
    m = YM_RE.match(parsed)
    if not m:
        return "2099-12-31"
    y, mo = int(m.group(1)), int(m.group(2))
    if mo == 12:
        return f"{y + 1:04d}-01-10"
    return f"{y:04d}-{mo + 1:02d}-10"


def quarterly_financial_available_date(year_qtr: str) -> str:
    """台股季財報 Point-in-Time 法定申報截止日（Q1->5/15, Q2->8/14, Q3->11/14, Q4->次年3/31）。"""
    m = YQ_RE.match(str(year_qtr or "").strip())
    if not m:
        return "2099-12-31"
    y, q = int(m.group(1)), int(m.group(2))
    if q == 1:
        return f"{y:04d}-05-15"
    if q == 2:
        return f"{y:04d}-08-14"
    if q == 3:
        return f"{y:04d}-11-14"
    return f"{y + 1:04d}-03-31"


def normalize_tw_symbol(raw: object) -> tuple[str, bool]:
    """正規化台股代號（修復 Google Sheets 數字欄位遺失前導零之 ETF 如 50->0050、881->00881）。

    回傳 ``(normalized_symbol, is_etf)``。
    """
    txt = str(raw or "").strip().lstrip("'").strip().upper()
    if txt in _KNOWN_ZERO_PREFIX_ETFS:
        return _KNOWN_ZERO_PREFIX_ETFS[txt], True
    if txt.isdigit() and len(txt) <= 3:
        # 2~3 碼純數字在台股通常是被去零的 ETF（如 50->0050, 881->00881）
        padded = txt.zfill(4) if len(txt) == 2 else txt.zfill(5)
        return padded, True
    if txt.startswith("00"):
        return txt, True
    return txt, False


def resolve_gsheet_creds_path(raw: str | None = None) -> Path:
    """解析 Google Service Account 憑證路徑（自動容錯 Windows 下 `.env` 誤加前導斜線 `/certs/sheetbot.json`）。"""
    val = (raw or os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or "certs/sheetbot.json").strip()
    p = Path(val)
    if p.is_file():
        return p
    stripped = Path(val.lstrip("/\\"))
    if stripped.is_file():
        return stripped
    default_p = Path("certs") / "sheetbot.json"
    if default_p.is_file():
        return default_p
    return p


def _signed_twse_spread(dir_val: object, diff_val: object) -> float:
    mag = clean_float(diff_val, 0.0) or 0.0
    if "-" in str(dir_val or ""):
        return -abs(mag)
    return mag


def _col_index(fields: Sequence[str], *candidates: str, fallback: int = -1) -> int:
    for cand in candidates:
        for i, f in enumerate(fields):
            if cand == f.strip():
                return i
    for cand in candidates:
        for i, f in enumerate(fields):
            if cand in f:
                return i
    return fallback


def _extract_match_interval_min(text: str) -> int:
    m = re.search(r"每\s*(\d+)\s*分鐘", str(text or ""))
    if m:
        return int(m.group(1))
    m2 = re.search(r"(\d+)\s*min", str(text or ""), re.IGNORECASE)
    return int(m2.group(1)) if m2 else 0


# --------------------------------------------------------------------------- #
# Polite Per-Host Rate-Limited HTTP Session (Strict TLS)
# --------------------------------------------------------------------------- #
class RateLimitedSession:
    """Per-host 單執行緒序列化限流 HTTP Session（保留嚴格 TLS 驗證，避免觸發 TPEx WAF）。"""

    DEFAULT_HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
    }

    def __init__(
        self,
        *,
        min_delay_sec: float = 1.4,
        jitter_sec: float = 0.35,
        timeout_sec: float = 15.0,
        max_retries: int = 3,
        session: requests.Session | None = None,
    ) -> None:
        self.min_delay_sec = max(0.0, float(min_delay_sec))
        self.jitter_sec = max(0.0, float(jitter_sec))
        self.timeout_sec = float(timeout_sec)
        self.max_retries = max(1, int(max_retries))
        self._session = session or requests.Session()
        self._host_locks: dict[str, threading.Lock] = {}
        self._host_last_ts: dict[str, float] = {}
        self._meta_lock = threading.Lock()

    def _get_host_lock(self, host: str) -> threading.Lock:
        with self._meta_lock:
            lock = self._host_locks.get(host)
            if lock is None:
                lock = threading.Lock()
                self._host_locks[host] = lock
            return lock

    def get(self, url: str, *, timeout: float | None = None) -> requests.Response:
        host = (urlparse(url).hostname or "").lower()
        lock = self._get_host_lock(host)
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            with lock:
                if self.min_delay_sec > 0:
                    prev = self._host_last_ts.get(host, 0.0)
                    wait_for = self.min_delay_sec + (random.uniform(0.0, self.jitter_sec) if self.jitter_sec > 0 else 0.0)
                    remain = wait_for - (time.monotonic() - prev)
                    if remain > 0:
                        time.sleep(remain)
                try:
                    resp = self._session.get(
                        url,
                        headers=self.DEFAULT_HEADERS,
                        timeout=timeout or self.timeout_sec,
                        verify=True,
                    )
                    self._host_last_ts[host] = time.monotonic()
                    if resp.status_code in (429, 500, 502, 503, 504) and attempt + 1 < self.max_retries:
                        backoff = (2.0 ** attempt) * max(1.0, self.min_delay_sec)
                        logger.debug("HTTP %s from %s, retrying in %.1fs", resp.status_code, host, backoff)
                        time.sleep(backoff)
                        continue
                    return resp
                except requests.RequestException as exc:
                    self._host_last_ts[host] = time.monotonic()
                    last_exc = exc
                    if attempt + 1 < self.max_retries:
                        backoff = (2.0 ** attempt) * max(1.2, self.min_delay_sec)
                        logger.debug("Request error (%s) on %s, retrying in %.1fs", type(exc).__name__, host, backoff)
                        time.sleep(backoff)
        assert last_exc is not None
        raise last_exc

    def get_json(self, url: str, *, timeout: float | None = None) -> Any:
        resp = self.get(url, timeout=timeout)
        if resp.status_code != 200:
            raise requests.HTTPError(f"HTTP {resp.status_code} for {url}", response=resp)
        return resp.json()


# --------------------------------------------------------------------------- #
# Official TWSE / TPEx / TDCC Pure Parsers (Easily Unit-Testable)
# --------------------------------------------------------------------------- #
def parse_twse_mi_index(payload: Mapping[str, Any], target_date: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """解析 TWSE MI_INDEX JSON，回傳 (個股日 K 列, TAIEX 指數列 or None)。"""
    stat = str(payload.get("stat") or "").upper()
    if stat and stat != "OK":
        return [], None
    actual_dt = parse_tw_date(payload.get("date")) or target_date
    tables = payload.get("tables") or []
    bars: list[dict[str, Any]] = []
    taiex_row: dict[str, Any] | None = None

    for tbl in tables:
        title = str(tbl.get("title") or "")
        fields = [str(f) for f in (tbl.get("fields") or [])]
        rows = tbl.get("data") or []
        if not rows:
            continue
        if taiex_row is None and ("價格指數" in title or "大盤統計資訊" in title):
            idx_name_c = _col_index(fields, "指數", fallback=0)
            idx_close_c = _col_index(fields, "收盤指數", fallback=1)
            for r in rows:
                if len(r) > max(idx_name_c, idx_close_c) and "發行量加權股價指數" in str(r[idx_name_c]):
                    c_val = clean_float(r[idx_close_c])
                    if c_val and c_val > 0:
                        taiex_row = {
                            "symbol": "TAIEX",
                            "date": actual_dt,
                            "open": c_val,
                            "high": c_val,
                            "low": c_val,
                            "close": c_val,
                            "volume": 0.0,
                        }
                        break
        if "每日收盤行情" in title:
            c_code = _col_index(fields, "證券代號", fallback=0)
            c_name = _col_index(fields, "證券名稱", fallback=1)
            c_vol = _col_index(fields, "成交股數", fallback=2)
            c_tx = _col_index(fields, "成交筆數", fallback=3)
            c_amt = _col_index(fields, "成交金額", fallback=4)
            c_open = _col_index(fields, "開盤價", fallback=5)
            c_high = _col_index(fields, "最高價", fallback=6)
            c_low = _col_index(fields, "最低價", fallback=7)
            c_close = _col_index(fields, "收盤價", fallback=8)
            c_dir = _col_index(fields, "漲跌(+/-)", "漲跌", fallback=9)
            c_diff = _col_index(fields, "漲跌價差", fallback=10)
            for r in rows:
                if len(r) <= c_close:
                    continue
                sid = str(r[c_code]).strip()
                if not FOUR_DIGIT_RE.match(sid):
                    continue
                close_p = clean_float(r[c_close])
                if close_p is None or close_p <= 0:
                    continue
                shares = clean_int(r[c_vol]) if c_vol < len(r) else 0
                tx = clean_int(r[c_tx]) if c_tx < len(r) else 0
                amt = clean_float(r[c_amt], 0.0) or 0.0
                if amt <= 0 and shares > 0:
                    amt = shares * close_p
                op = clean_float(r[c_open]) if c_open < len(r) else None
                hi = clean_float(r[c_high]) if c_high < len(r) else None
                lo = clean_float(r[c_low]) if c_low < len(r) else None
                sp = _signed_twse_spread(r[c_dir], r[c_diff]) if max(c_dir, c_diff) < len(r) else 0.0
                bars.append(
                    {
                        "stock_id": sid,
                        "stock_name": str(r[c_name]).strip() if c_name < len(r) else "",
                        "date": actual_dt,
                        "market": "上市",
                        "open": op if (op and op > 0) else close_p,
                        "high": hi if (hi and hi > 0) else close_p,
                        "low": lo if (lo and lo > 0) else close_p,
                        "close": close_p,
                        "volume_shares": shares,
                        "turnover_twd": amt,
                        "transactions": tx,
                        "spread": round(sp, 4),
                    }
                )
    return bars, taiex_row


def parse_tpex_daily_close(payload: Any, target_date: str) -> list[dict[str, Any]]:
    """相容 TPEx OpenAPI (`list[dict]`) 與歷史查詢 API (`tables[]` / `aaData`)。"""
    bars: list[dict[str, Any]] = []
    if isinstance(payload, list):
        for r in payload:
            sid = str(r.get("SecuritiesCompanyCode") or "").strip()
            if not FOUR_DIGIT_RE.match(sid):
                continue
            close_p = clean_float(r.get("Close"))
            if close_p is None or close_p <= 0:
                continue
            actual_dt = parse_tw_date(r.get("Date")) or target_date
            shares = clean_int(r.get("TradingShares"))
            amt = clean_float(r.get("TransactionAmount"), 0.0) or 0.0
            if amt <= 0 and shares > 0:
                amt = shares * close_p
            tx = clean_int(r.get("TransactionNumber"))
            op = clean_float(r.get("Open"))
            hi = clean_float(r.get("High"))
            lo = clean_float(r.get("Low"))
            sp = clean_float(r.get("Change"), 0.0) or 0.0
            bars.append(
                {
                    "stock_id": sid,
                    "stock_name": str(r.get("CompanyName") or "").strip(),
                    "date": actual_dt,
                    "market": "上櫃",
                    "open": op if (op and op > 0) else close_p,
                    "high": hi if (hi and hi > 0) else close_p,
                    "low": lo if (lo and lo > 0) else close_p,
                    "close": close_p,
                    "volume_shares": shares,
                    "turnover_twd": amt,
                    "transactions": tx,
                    "spread": round(sp, 4),
                }
            )
        return bars

    if not isinstance(payload, Mapping):
        return []
    actual_dt = parse_tw_date(payload.get("date") or payload.get("reportDate")) or target_date
    tables = payload.get("tables") or []
    rows_iter: list[tuple[list[str], list[list[Any]]]] = []
    for t in tables:
        if t.get("data"):
            rows_iter.append(([str(f) for f in (t.get("fields") or [])], t["data"]))
    if not rows_iter and payload.get("aaData"):
        rows_iter.append(([], payload["aaData"]))

    for fields, rows in rows_iter:
        c_code = _col_index(fields, "代號", "證券代號", fallback=0)
        c_name = _col_index(fields, "名稱", "證券名稱", fallback=1)
        c_close = _col_index(fields, "收盤", "收盤價", fallback=2)
        c_sp = _col_index(fields, "漲跌", fallback=3)
        c_open = _col_index(fields, "開盤", "開盤價", fallback=4)
        c_high = _col_index(fields, "最高", "最高價", fallback=5)
        c_low = _col_index(fields, "最低", "最低價", fallback=6)
        c_vol = _col_index(fields, "成交股數", fallback=8)
        c_amt = _col_index(fields, "成交金額", "成交金額(元)", fallback=9)
        c_tx = _col_index(fields, "成交筆數", fallback=10)
        for r in rows:
            if len(r) <= max(c_code, c_close):
                continue
            sid = str(r[c_code]).strip()
            if not FOUR_DIGIT_RE.match(sid):
                continue
            close_p = clean_float(r[c_close])
            if close_p is None or close_p <= 0:
                continue
            shares = clean_int(r[c_vol]) if c_vol < len(r) else 0
            amt = clean_float(r[c_amt], 0.0) if c_amt < len(r) else 0.0
            amt = amt or 0.0
            if amt <= 0 and shares > 0:
                amt = shares * close_p
            tx = clean_int(r[c_tx]) if c_tx < len(r) else 0
            op = clean_float(r[c_open]) if c_open < len(r) else None
            hi = clean_float(r[c_high]) if c_high < len(r) else None
            lo = clean_float(r[c_low]) if c_low < len(r) else None
            sp = clean_float(r[c_sp], 0.0) if c_sp < len(r) else 0.0
            bars.append(
                {
                    "stock_id": sid,
                    "stock_name": str(r[c_name]).strip() if c_name < len(r) else "",
                    "date": actual_dt,
                    "market": "上櫃",
                    "open": op if (op and op > 0) else close_p,
                    "high": hi if (hi and hi > 0) else close_p,
                    "low": lo if (lo and lo > 0) else close_p,
                    "close": close_p,
                    "volume_shares": shares,
                    "turnover_twd": amt,
                    "transactions": tx,
                    "spread": round(sp or 0.0, 4),
                }
            )
    return bars


def parse_twse_t86(payload: Mapping[str, Any], target_date: str) -> list[dict[str, Any]]:
    if str(payload.get("stat") or "").upper() not in ("", "OK"):
        return []
    actual_dt = parse_tw_date(payload.get("date")) or target_date
    fields = [str(f) for f in (payload.get("fields") or [])]
    rows = payload.get("data") or []
    if not rows:
        return []
    c_code = _col_index(fields, "證券代號", fallback=0)
    c_f1 = _col_index(fields, "外陸資買賣超股數(不含外資自營商)", "外資買賣超股數", fallback=4)
    c_f2 = _col_index(fields, "外資自營商買賣超股數", fallback=-1)
    c_trust = _col_index(fields, "投信買賣超股數", fallback=10)
    c_ds = _col_index(fields, "自營商買賣超股數(自行買賣)", fallback=14)
    c_dh = _col_index(fields, "自營商買賣超股數(避險)", fallback=17)
    c_tot = _col_index(fields, "三大法人買賣超股數", fallback=-1)
    out: list[dict[str, Any]] = []
    for r in rows:
        if len(r) <= c_code:
            continue
        sid = str(r[c_code]).strip()
        if not FOUR_DIGIT_RE.match(sid):
            continue
        f_net = (clean_int(r[c_f1]) if 0 <= c_f1 < len(r) else 0) + (
            clean_int(r[c_f2]) if 0 <= c_f2 < len(r) else 0
        )
        t_net = clean_int(r[c_trust]) if 0 <= c_trust < len(r) else 0
        ds_net = clean_int(r[c_ds]) if 0 <= c_ds < len(r) else 0
        dh_net = clean_int(r[c_dh]) if 0 <= c_dh < len(r) else 0
        tot = clean_int(r[c_tot]) if 0 <= c_tot < len(r) else (f_net + t_net + ds_net + dh_net)
        out.append(
            {
                "stock_id": sid,
                "date": actual_dt,
                "foreign_net_shares": f_net,
                "trust_net_shares": t_net,
                "dealer_self_net_shares": ds_net,
                "dealer_hedge_net_shares": dh_net,
                "total_net_shares": tot,
            }
        )
    return out


def parse_tpex_institutional(payload: Mapping[str, Any], target_date: str) -> list[dict[str, Any]]:
    actual_dt = parse_tw_date(payload.get("date") or payload.get("reportDate")) or target_date
    tables = payload.get("tables") or []
    rows_iter: list[tuple[list[str], list[list[Any]]]] = []
    for t in tables:
        if t.get("data"):
            rows_iter.append(([str(f) for f in (t.get("fields") or [])], t["data"]))
    if not rows_iter and payload.get("aaData"):
        rows_iter.append(([], payload["aaData"]))
    out: list[dict[str, Any]] = []
    for fields, rows in rows_iter:
        c_code = _col_index(fields, "代號", fallback=0)
        c_f = _col_index(fields, "外資及陸資(不含外資自營商)-買賣超股數", "外資及陸資-買賣超股數", "外資及陸資淨買股數", fallback=10)
        c_t = _col_index(fields, "投信-買賣超股數", "投信買賣超股數", fallback=13)
        c_ds = _col_index(fields, "自營商(自行買賣)-買賣超股數", fallback=16)
        c_dh = _col_index(fields, "自營商(避險)-買賣超股數", fallback=19)
        c_tot = _col_index(fields, "三大法人買賣超股數合計", "三大法人買賣超股數", fallback=23)
        for r in rows:
            if len(r) <= c_code:
                continue
            sid = str(r[c_code]).strip()
            if not FOUR_DIGIT_RE.match(sid):
                continue
            f_net = clean_int(r[c_f]) if 0 <= c_f < len(r) else 0
            t_net = clean_int(r[c_t]) if 0 <= c_t < len(r) else 0
            ds_net = clean_int(r[c_ds]) if 0 <= c_ds < len(r) else 0
            dh_net = clean_int(r[c_dh]) if 0 <= c_dh < len(r) else 0
            tot = clean_int(r[c_tot]) if 0 <= c_tot < len(r) else (f_net + t_net + ds_net + dh_net)
            out.append(
                {
                    "stock_id": sid,
                    "date": actual_dt,
                    "foreign_net_shares": f_net,
                    "trust_net_shares": t_net,
                    "dealer_self_net_shares": ds_net,
                    "dealer_hedge_net_shares": dh_net,
                    "total_net_shares": tot,
                }
            )
    return out


def parse_twse_mi_margn(payload: Mapping[str, Any], target_date: str) -> list[dict[str, Any]]:
    """解析 TWSE MI_MARGN JSON 之個股融資融券明細表（單位：張）。"""
    if str(payload.get("stat") or "").upper() not in ("", "OK"):
        return []
    actual_dt = parse_tw_date(payload.get("date")) or target_date
    tables = payload.get("tables") or []
    out: list[dict[str, Any]] = []
    for tbl in tables:
        rows = tbl.get("data") or []
        fields = [str(f) for f in (tbl.get("fields") or [])]
        if len(rows) < 50:
            continue
        c_code = _col_index(fields, "代號", "股票代號", fallback=0)
        for r in rows:
            if len(r) < 15:
                continue
            sid = str(r[c_code]).strip()
            if not FOUR_DIGIT_RE.match(sid):
                continue
            # TWSE MI_MARGN 標準 16 欄：代號, 名稱, 資買, 資賣, 現償, 前資餘, 今資餘, 資限, 券買, 券賣, 券償, 前券餘, 今券餘, 券限, 資券互抵, 註記
            out.append(
                {
                    "stock_id": sid,
                    "date": actual_dt,
                    "margin_buy": clean_int(r[2]),
                    "margin_sell": clean_int(r[3]),
                    "margin_balance": clean_int(r[6]),
                    "margin_limit": clean_int(r[7]),
                    "short_buy": clean_int(r[8]),
                    "short_sell": clean_int(r[9]),
                    "short_balance": clean_int(r[12]),
                    "offset_qty": clean_int(r[14]),
                }
            )
    return out


def parse_tpex_margin(payload: Mapping[str, Any], target_date: str) -> list[dict[str, Any]]:
    actual_dt = parse_tw_date(payload.get("date") or payload.get("reportDate")) or target_date
    tables = payload.get("tables") or []
    rows_iter: list[list[list[Any]]] = [t["data"] for t in tables if t.get("data")]
    if not rows_iter and payload.get("aaData"):
        rows_iter.append(payload["aaData"])
    out: list[dict[str, Any]] = []
    for rows in rows_iter:
        for r in rows:
            if len(r) < 17:
                continue
            sid = str(r[0]).strip()
            if not FOUR_DIGIT_RE.match(sid):
                continue
            # TPEx 融資融券標準：0代號, 1名稱, 2前資, 3資買, 4資賣, 5現償, 6資餘, ..., 9資限, 10前券, 11券賣, 12券買, 13券償, 14券餘, ..., 16資券互抵
            out.append(
                {
                    "stock_id": sid,
                    "date": actual_dt,
                    "margin_buy": clean_int(r[3]),
                    "margin_sell": clean_int(r[4]),
                    "margin_balance": clean_int(r[6]),
                    "margin_limit": clean_int(r[9]),
                    "short_buy": clean_int(r[12]),
                    "short_sell": clean_int(r[11]),
                    "short_balance": clean_int(r[14]),
                    "offset_qty": clean_int(r[16]) if len(r) > 16 else 0,
                }
            )
    return out


def parse_twse_bwibbu(payload: Mapping[str, Any], target_date: str) -> list[dict[str, Any]]:
    if str(payload.get("stat") or "").upper() not in ("", "OK"):
        return []
    actual_dt = parse_tw_date(payload.get("date")) or target_date
    fields = [str(f) for f in (payload.get("fields") or [])]
    rows = payload.get("data") or []
    c_code = _col_index(fields, "證券代號", fallback=0)
    c_close = _col_index(fields, "收盤價", fallback=2)
    c_dy = _col_index(fields, "殖利率(%)", fallback=3)
    c_pe = _col_index(fields, "本益比", fallback=5)
    c_pb = _col_index(fields, "股價淨值比", fallback=6)
    out: list[dict[str, Any]] = []
    for r in rows:
        if len(r) <= c_code:
            continue
        sid = str(r[c_code]).strip()
        if not FOUR_DIGIT_RE.match(sid):
            continue
        out.append(
            {
                "stock_id": sid,
                "date": actual_dt,
                "close": clean_float(r[c_close]) if 0 <= c_close < len(r) else None,
                "pe": clean_float(r[c_pe]) if 0 <= c_pe < len(r) else None,
                "pb": clean_float(r[c_pb]) if 0 <= c_pb < len(r) else None,
                "dividend_yield": clean_float(r[c_dy]) if 0 <= c_dy < len(r) else None,
            }
        )
    return out


def parse_tpex_valuation(payload: Any, target_date: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if isinstance(payload, list):
        for r in payload:
            sid = str(r.get("SecuritiesCompanyCode") or "").strip()
            if not FOUR_DIGIT_RE.match(sid):
                continue
            out.append(
                {
                    "stock_id": sid,
                    "date": parse_tw_date(r.get("Date")) or target_date,
                    "close": None,
                    "pe": clean_float(r.get("PriceEarningRatio")),
                    "pb": clean_float(r.get("PriceBookRatio")),
                    "dividend_yield": clean_float(r.get("YieldRatio")),
                }
            )
        return out
    if isinstance(payload, Mapping):
        actual_dt = parse_tw_date(payload.get("date") or payload.get("reportDate")) or target_date
        for t in payload.get("tables") or []:
            fields = [str(f) for f in (t.get("fields") or [])]
            c_code = _col_index(fields, "股票代號", "代號", fallback=0)
            c_pe = _col_index(fields, "本益比", fallback=2)
            c_dy = _col_index(fields, "殖利率(%)", "殖利率", fallback=5)
            c_pb = _col_index(fields, "股價淨值比", fallback=6)
            for r in t.get("data") or []:
                if len(r) <= c_code:
                    continue
                sid = str(r[c_code]).strip()
                if not FOUR_DIGIT_RE.match(sid):
                    continue
                out.append(
                    {
                        "stock_id": sid,
                        "date": actual_dt,
                        "close": None,
                        "pe": clean_float(r[c_pe]) if 0 <= c_pe < len(r) else None,
                        "pb": clean_float(r[c_pb]) if 0 <= c_pb < len(r) else None,
                        "dividend_yield": clean_float(r[c_dy]) if 0 <= c_dy < len(r) else None,
                    }
                )
    return out


def parse_twse_twt49u(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """解析 TWSE 除權息計算結果表 (TWT49U)。"""
    if str(payload.get("stat") or "").upper() not in ("", "OK"):
        return []
    fields = [str(f) for f in (payload.get("fields") or [])]
    rows = payload.get("data") or []
    c_dt = _col_index(fields, "資料日期", fallback=0)
    c_code = _col_index(fields, "股票代號", fallback=1)
    c_pc = _col_index(fields, "除權息前收盤價", fallback=3)
    c_ref = _col_index(fields, "除權息參考價", fallback=4)
    c_val = _col_index(fields, "權值+息值", fallback=5)
    c_kind = _col_index(fields, "權/息", fallback=6)
    out: list[dict[str, Any]] = []
    for r in rows:
        if len(r) <= max(c_dt, c_code, c_pc, c_ref):
            continue
        sid = str(r[c_code]).strip()
        ex_dt = parse_tw_date(r[c_dt])
        pc = clean_float(r[c_pc])
        ref = clean_float(r[c_ref])
        if not (FOUR_DIGIT_RE.match(sid) and ex_dt and pc and ref and pc > 0 and ref > 0):
            continue
        val = clean_float(r[c_val], 0.0) if 0 <= c_val < len(r) else 0.0
        kind = str(r[c_kind]) if 0 <= c_kind < len(r) else ""
        out.append(
            {
                "stock_id": sid,
                "ex_date": ex_dt,
                "action_type": "EX_DIVIDEND",
                "cash_div": (val or 0.0) if "息" in kind else 0.0,
                "stock_div": 0.0,
                "prev_close": pc,
                "ref_price": ref,
                "ratio": round(ref / pc, 8),
                "source": "TWSE_TWT49U",
            }
        )
    return out


def parse_twse_twtauu(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """解析 TWSE 減資恢復買賣參考價 (TWTAUU)。"""
    if str(payload.get("stat") or "").upper() not in ("", "OK"):
        return []
    fields = [str(f) for f in (payload.get("fields") or [])]
    rows = payload.get("data") or []
    c_dt = _col_index(fields, "恢復買賣日期", fallback=0)
    c_code = _col_index(fields, "股票代號", fallback=1)
    c_pc = _col_index(fields, "停止買賣前收盤價格", "停止買賣前收盤價", fallback=3)
    c_ref = _col_index(fields, "恢復買賣參考價", fallback=4)
    out: list[dict[str, Any]] = []
    for r in rows:
        if len(r) <= max(c_dt, c_code, c_pc, c_ref):
            continue
        sid = str(r[c_code]).strip()
        ex_dt = parse_tw_date(r[c_dt])
        pc = clean_float(r[c_pc])
        ref = clean_float(r[c_ref])
        if not (FOUR_DIGIT_RE.match(sid) and ex_dt and pc and ref and pc > 0 and ref > 0):
            continue
        out.append(
            {
                "stock_id": sid,
                "ex_date": ex_dt,
                "action_type": "CAPITAL_REDUCTION",
                "cash_div": 0.0,
                "stock_div": 0.0,
                "prev_close": pc,
                "ref_price": ref,
                "ratio": round(ref / pc, 8),
                "source": "TWSE_TWTAUU",
            }
        )
    return out


def parse_tpex_exright(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """解析 TPEx 上櫃除權息計算結果表（同時相容新版 `www/zh-tw/exright/dailyQry` `tables` 與舊版 `aaData`）。"""
    out: list[dict[str, Any]] = []

    def _emit_row(
        sid_raw: Any,
        dt_raw: Any,
        pc_raw: Any,
        ref_raw: Any,
        *,
        cash_raw: Any = None,
        stock_raw: Any = None,
        total_raw: Any = None,
        kind_raw: Any = "",
    ) -> None:
        sid = str(sid_raw).strip()
        ex_dt = parse_tw_date(dt_raw)
        pc = clean_float(pc_raw)
        ref = clean_float(ref_raw)
        if not (FOUR_DIGIT_RE.match(sid) and ex_dt and pc and ref and pc > 0 and ref > 0):
            return
        kind = str(kind_raw or "")
        cash_v = clean_float(cash_raw, None)
        stock_v = clean_float(stock_raw, None)
        total_v = clean_float(total_raw, 0.0) or 0.0
        if cash_v is None:
            cash_v = total_v if "息" in kind else 0.0
        if stock_v is None:
            stock_v = total_v if ("權" in kind and "息" not in kind) else 0.0
        out.append(
            {
                "stock_id": sid,
                "ex_date": ex_dt,
                "action_type": "EX_DIVIDEND",
                "cash_div": float(cash_v or 0.0),
                "stock_div": float(stock_v or 0.0),
                "prev_close": pc,
                "ref_price": ref,
                "ratio": round(ref / pc, 8),
                "source": "TPEX_EXRIGHT",
            }
        )

    tables = payload.get("tables") or []
    if tables:
        for t in tables:
            fields = [str(f) for f in (t.get("fields") or [])]
            c_dt = _col_index(fields, "除權息日期", "資料日期", fallback=0)
            c_code = _col_index(fields, "代號", "股票代號", fallback=1)
            c_pc = _col_index(fields, "除權息前收盤價", fallback=3)
            c_ref = _col_index(fields, "除權息參考價", fallback=4)
            c_stock = _col_index(fields, "權值", fallback=-1)
            c_cash = _col_index(fields, "息值", fallback=-1)
            c_tot = _col_index(fields, "權值+息值", fallback=-1)
            c_kind = _col_index(fields, "權/息", fallback=-1)
            for r in t.get("data") or []:
                if len(r) <= max(c_dt, c_code, c_pc, c_ref):
                    continue
                _emit_row(
                    r[c_code],
                    r[c_dt],
                    r[c_pc],
                    r[c_ref],
                    cash_raw=r[c_cash] if 0 <= c_cash < len(r) else None,
                    stock_raw=r[c_stock] if 0 <= c_stock < len(r) else None,
                    total_raw=r[c_tot] if 0 <= c_tot < len(r) else None,
                    kind_raw=r[c_kind] if 0 <= c_kind < len(r) else "",
                )
        return out

    for r in payload.get("aaData") or []:
        if not isinstance(r, (list, tuple)) or len(r) <= 4:
            continue
        _emit_row(
            r[1],
            r[0],
            r[3],
            r[4],
            stock_raw=r[5] if len(r) > 5 else None,
            cash_raw=r[6] if len(r) > 6 else None,
            total_raw=r[7] if len(r) > 7 else None,
            kind_raw=r[8] if len(r) > 8 else "",
        )
    return out


def parse_tpex_capred(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """解析 TPEx 上櫃減資恢復買賣參考價 (`bulletin/revivt`)。"""
    out: list[dict[str, Any]] = []
    for t in payload.get("tables") or []:
        fields = [str(f) for f in (t.get("fields") or [])]
        c_dt = _col_index(fields, "恢復買賣日期", fallback=0)
        c_code = _col_index(fields, "股票代號", "代號", fallback=1)
        c_pc = _col_index(fields, "最後交易日之收盤價格", "停止買賣前收盤價", fallback=3)
        c_ref = _col_index(fields, "減資恢復買賣開始日參考價格", "恢復買賣參考價", fallback=4)
        for r in t.get("data") or []:
            if len(r) <= max(c_dt, c_code, c_pc, c_ref):
                continue
            sid = str(r[c_code]).strip()
            ex_dt = parse_tw_date(r[c_dt])
            pc = clean_float(r[c_pc])
            ref = clean_float(r[c_ref])
            if not (FOUR_DIGIT_RE.match(sid) and ex_dt and pc and ref and pc > 0 and ref > 0):
                continue
            out.append(
                {
                    "stock_id": sid,
                    "ex_date": ex_dt,
                    "action_type": "CAPITAL_REDUCTION",
                    "cash_div": 0.0,
                    "stock_div": 0.0,
                    "prev_close": pc,
                    "ref_price": ref,
                    "ratio": round(ref / pc, 8),
                    "source": "TPEX_REVIVT",
                }
            )
    return out


def parse_monthly_revenue_openapi(rows: Sequence[Mapping[str, Any]], source: str) -> list[dict[str, Any]]:
    """解析 TWSE `t187ap05_L` / TPEx `mopsfin_t187ap05_O` 全市場月營收 OpenAPI。"""
    out: list[dict[str, Any]] = []
    for r in rows:
        sid = str(r.get("公司代號") or "").strip()
        if not FOUR_DIGIT_RE.match(sid):
            continue
        rev_ym = parse_roc_or_iso_ym(r.get("資料年月"))
        if not rev_ym:
            continue
        # 單位為千元 -> 轉為元，與 FinMind 統一
        rev_k = clean_float(r.get("營業收入-當月營收"))
        cum_k = clean_float(r.get("累計營業收入-當月累計營收"))
        mom = clean_float(r.get("營業收入-上月比較增減(%)"))
        yoy = clean_float(r.get("營業收入-去年同月增減(%)"))
        cum_yoy = clean_float(r.get("累計營業收入-前期比較增減(%)"))
        out.append(
            {
                "stock_id": sid,
                "rev_ym": rev_ym,
                "revenue": round(rev_k * 1000.0, 2) if rev_k is not None else None,
                "mom_pct": round(mom, 2) if mom is not None else None,
                "yoy_pct": round(yoy, 2) if yoy is not None else None,
                "cum_revenue": round(cum_k * 1000.0, 2) if cum_k is not None else None,
                "cum_yoy_pct": round(cum_yoy, 2) if cum_yoy is not None else None,
                "available_date": monthly_revenue_available_date(rev_ym),
                "source": source,
            }
        )
    return out


def parse_tdcc_csv(csv_text: str) -> list[dict[str, Any]]:
    """解析 TDCC 集保戶股權分散表 OpenData (`id=1-5`) CSV。"""
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for r in reader:
        sid = str(r.get("證券代號") or r.get("stock_id") or "").strip()
        if not FOUR_DIGIT_RE.match(sid):
            continue
        wk = parse_tw_date(r.get("資料日期") or r.get("date"))
        if not wk:
            continue
        lvl = clean_int(r.get("持股分級"), default=-1)
        holders = clean_int(r.get("人數"), default=0)
        shares = clean_int(r.get("股數"), default=0)
        pct = clean_float(r.get("占集保庫存數比例%"), 0.0) or 0.0
        b = buckets.setdefault(
            (sid, wk),
            {
                "stock_id": sid,
                "week_date": wk,
                "total_holders": 0,
                "pct_400_plus": 0.0,
                "pct_1000_plus": 0.0,
                "pct_retail_under_10": 0.0,
                "shares_1000_plus": 0,
            },
        )
        # TDCC 分級：1~15 為各級距（1~4: <10張；12~15: >=400張；15: >=1000張；17: 合計）
        if lvl == 17:
            b["total_holders"] = holders
        elif 1 <= lvl <= 15:
            if lvl <= 4:
                b["pct_retail_under_10"] += pct
            if lvl >= 12:
                b["pct_400_plus"] += pct
            if lvl == 15:
                b["pct_1000_plus"] += pct
                b["shares_1000_plus"] += shares
    out: list[dict[str, Any]] = []
    for b in buckets.values():
        b["pct_400_plus"] = round(b["pct_400_plus"], 2)
        b["pct_1000_plus"] = round(b["pct_1000_plus"], 2)
        b["pct_retail_under_10"] = round(b["pct_retail_under_10"], 2)
        out.append(b)
    return out


# --------------------------------------------------------------------------- #
# MarketLakeStore
# --------------------------------------------------------------------------- #
class MarketLakeStore:
    """本地全市場 SQLite 量化資料湖管理器。"""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_MARKET_LAKE_PATH,
        *,
        http: RateLimitedSession | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.http = http or RateLimitedSession()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(MARKET_LAKE_SCHEMA_SQL)
            conn.commit()

    # ---------------------- Upsert Methods ---------------------- #
    def upsert_daily_bars(self, rows: Sequence[Mapping[str, Any]], *, update_master: bool = True) -> int:
        if not rows:
            return 0
        now = _now_iso()
        bar_tuples = []
        master_tuples = []
        for r in rows:
            op = r.get("open")
            hi = r.get("high")
            lo = r.get("low")
            cl = float(r["close"])
            bar_tuples.append(
                (
                    str(r["stock_id"]).strip(),
                    str(r["date"])[:10],
                    str(r.get("market") or ""),
                    float(op) if op is not None else cl,
                    float(hi) if hi is not None else cl,
                    float(lo) if lo is not None else cl,
                    cl,
                    int(r.get("volume_shares") or 0),
                    float(r.get("turnover_twd") or 0.0),
                    int(r.get("transactions") or 0),
                    float(r.get("spread") or 0.0),
                    float(r.get("adj_factor") or 1.0),
                    float(r.get("adj_open") if r.get("adj_open") is not None else (op if op is not None else cl)),
                    float(r.get("adj_high") if r.get("adj_high") is not None else (hi if hi is not None else cl)),
                    float(r.get("adj_low") if r.get("adj_low") is not None else (lo if lo is not None else cl)),
                    float(r.get("adj_close") if r.get("adj_close") is not None else cl),
                )
            )
            if update_master:
                dt_s = str(r["date"])[:10]
                master_tuples.append(
                    (
                        str(r["stock_id"]).strip(),
                        str(r.get("stock_name") or "").strip(),
                        str(r.get("market") or ""),
                        str(r.get("industry_category") or "").strip(),
                        dt_s,
                        dt_s,
                        now,
                    )
                )
        with closing(self._connect()) as conn:
            conn.executemany(
                """
                INSERT INTO daily_bars (
                    stock_id, date, market, open, high, low, close,
                    volume_shares, turnover_twd, transactions, spread,
                    adj_factor, adj_open, adj_high, adj_low, adj_close
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(stock_id, date) DO UPDATE SET
                    market = COALESCE(NULLIF(excluded.market, ''), daily_bars.market),
                    open = excluded.open,
                    high = excluded.high,
                    low = excluded.low,
                    close = excluded.close,
                    volume_shares = excluded.volume_shares,
                    turnover_twd = excluded.turnover_twd,
                    transactions = excluded.transactions,
                    spread = excluded.spread
                """,
                bar_tuples,
            )
            if update_master and master_tuples:
                conn.executemany(
                    """
                    INSERT INTO stock_master (
                        stock_id, stock_name, market, industry_category,
                        status, first_seen, last_seen, missing_count, updated_at
                    ) VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, 0, ?)
                    ON CONFLICT(stock_id) DO UPDATE SET
                        stock_name = COALESCE(NULLIF(excluded.stock_name, ''), stock_master.stock_name),
                        market = COALESCE(NULLIF(excluded.market, ''), stock_master.market),
                        industry_category = COALESCE(NULLIF(excluded.industry_category, ''), stock_master.industry_category),
                        first_seen = CASE
                            WHEN stock_master.first_seen = '' OR excluded.first_seen < stock_master.first_seen
                            THEN excluded.first_seen ELSE stock_master.first_seen END,
                        last_seen = CASE
                            WHEN excluded.last_seen > stock_master.last_seen
                            THEN excluded.last_seen ELSE stock_master.last_seen END,
                        updated_at = excluded.updated_at
                    """,
                    master_tuples,
                )
            conn.commit()
        return len(bar_tuples)

    def upsert_stock_master_from_info(self, stock_info: pd.DataFrame) -> int:
        if stock_info is None or stock_info.empty:
            return 0
        now = _now_iso()
        mkt_map = {"twse": "上市", "tpex": "上櫃", "emerging": "興櫃"}
        tuples = []
        for r in stock_info.drop_duplicates(subset=["stock_id"]).to_dict("records"):
            sid = str(r.get("stock_id") or "").strip()
            if not FOUR_DIGIT_RE.match(sid):
                continue
            mkt_raw = str(r.get("type") or r.get("market") or "").strip().lower()
            tuples.append(
                (
                    sid,
                    str(r.get("stock_name") or "").strip(),
                    mkt_map.get(mkt_raw, str(r.get("market") or "").strip()),
                    str(r.get("industry_category") or "").strip(),
                    now,
                )
            )
        if not tuples:
            return 0
        with closing(self._connect()) as conn:
            conn.executemany(
                """
                INSERT INTO stock_master (stock_id, stock_name, market, industry_category, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(stock_id) DO UPDATE SET
                    stock_name = COALESCE(NULLIF(excluded.stock_name, ''), stock_master.stock_name),
                    market = COALESCE(NULLIF(excluded.market, ''), stock_master.market),
                    industry_category = COALESCE(NULLIF(excluded.industry_category, ''), stock_master.industry_category),
                    updated_at = excluded.updated_at
                """,
                tuples,
            )
            conn.commit()
        return len(tuples)

    def mark_delisted_stale_stocks(self, active_as_of: str, *, missing_days_threshold: int = 10) -> int:
        """標記超過 N 個交易日未出現報價者為 DELISTED（保留全部歷史 K 線，防倖存者偏差）。"""
        with closing(self._connect()) as conn:
            cur = conn.execute(
                "SELECT DISTINCT date FROM daily_bars WHERE date <= ? ORDER BY date DESC LIMIT ?",
                (active_as_of, missing_days_threshold),
            )
            recent_dates = [row[0] for row in cur.fetchall()]
            if len(recent_dates) < missing_days_threshold:
                return 0
            cutoff = recent_dates[-1]
            res = conn.execute(
                """
                UPDATE stock_master
                SET status = 'DELISTED', updated_at = ?
                WHERE status = 'ACTIVE' AND last_seen != '' AND last_seen < ?
                """,
                (_now_iso(), cutoff),
            )
            conn.commit()
            return int(res.rowcount or 0)

    def upsert_corporate_actions(self, rows: Sequence[Mapping[str, Any]]) -> int:
        if not rows:
            return 0
        tuples = [
            (
                str(r["stock_id"]).strip(),
                str(r["ex_date"])[:10],
                str(r.get("action_type") or "EX_DIVIDEND"),
                float(r.get("cash_div") or 0.0),
                float(r.get("stock_div") or 0.0),
                r.get("prev_close"),
                r.get("ref_price"),
                r.get("ratio"),
                str(r.get("source") or ""),
            )
            for r in rows
        ]
        with closing(self._connect()) as conn:
            conn.executemany(
                """
                INSERT INTO corporate_actions (
                    stock_id, ex_date, action_type, cash_div, stock_div,
                    prev_close, ref_price, ratio, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(stock_id, ex_date, action_type) DO UPDATE SET
                    cash_div = excluded.cash_div,
                    stock_div = excluded.stock_div,
                    prev_close = COALESCE(excluded.prev_close, corporate_actions.prev_close),
                    ref_price = COALESCE(excluded.ref_price, corporate_actions.ref_price),
                    ratio = COALESCE(excluded.ratio, corporate_actions.ratio),
                    source = excluded.source
                """,
                tuples,
            )
            conn.commit()
        return len(tuples)

    def upsert_institutional(self, rows: Sequence[Mapping[str, Any]]) -> int:
        if not rows:
            return 0
        tuples = [
            (
                str(r["stock_id"]).strip(),
                str(r["date"])[:10],
                int(r.get("foreign_net_shares") or 0),
                int(r.get("trust_net_shares") or 0),
                int(r.get("dealer_self_net_shares") or 0),
                int(r.get("dealer_hedge_net_shares") or 0),
                int(r.get("total_net_shares") or 0),
            )
            for r in rows
        ]
        with closing(self._connect()) as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO daily_institutional (
                    stock_id, date, foreign_net_shares, trust_net_shares,
                    dealer_self_net_shares, dealer_hedge_net_shares, total_net_shares
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                tuples,
            )
            conn.commit()
        return len(tuples)

    def upsert_margin(self, rows: Sequence[Mapping[str, Any]]) -> int:
        if not rows:
            return 0
        tuples = [
            (
                str(r["stock_id"]).strip(),
                str(r["date"])[:10],
                int(r.get("margin_buy") or 0),
                int(r.get("margin_sell") or 0),
                int(r.get("margin_balance") or 0),
                int(r.get("margin_limit") or 0),
                int(r.get("short_buy") or 0),
                int(r.get("short_sell") or 0),
                int(r.get("short_balance") or 0),
                int(r.get("offset_qty") or 0),
            )
            for r in rows
        ]
        with closing(self._connect()) as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO daily_margin (
                    stock_id, date, margin_buy, margin_sell, margin_balance, margin_limit,
                    short_buy, short_sell, short_balance, offset_qty
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                tuples,
            )
            conn.commit()
        return len(tuples)

    def upsert_valuation(self, rows: Sequence[Mapping[str, Any]]) -> int:
        if not rows:
            return 0
        tuples = [
            (
                str(r["stock_id"]).strip(),
                str(r["date"])[:10],
                r.get("close"),
                r.get("pe"),
                r.get("pb"),
                r.get("dividend_yield"),
            )
            for r in rows
        ]
        with closing(self._connect()) as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO daily_valuation (stock_id, date, close, pe, pb, dividend_yield)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                tuples,
            )
            conn.commit()
        return len(tuples)

    def upsert_weekly_tdcc(self, rows: Sequence[Mapping[str, Any]]) -> int:
        if not rows:
            return 0
        tuples = [
            (
                str(r["stock_id"]).strip(),
                str(r["week_date"])[:10],
                int(r.get("total_holders") or 0),
                float(r.get("pct_400_plus") or 0.0),
                float(r.get("pct_1000_plus") or 0.0),
                float(r.get("pct_retail_under_10") or 0.0),
                int(r.get("shares_1000_plus") or 0),
            )
            for r in rows
        ]
        with closing(self._connect()) as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO weekly_tdcc (
                    stock_id, week_date, total_holders, pct_400_plus,
                    pct_1000_plus, pct_retail_under_10, shares_1000_plus
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                tuples,
            )
            conn.commit()
        return len(tuples)

    def upsert_monthly_revenue(self, rows: Sequence[Mapping[str, Any]]) -> int:
        if not rows:
            return 0
        tuples = [
            (
                str(r["stock_id"]).strip(),
                str(r["rev_ym"]),
                r.get("revenue"),
                r.get("mom_pct"),
                r.get("yoy_pct"),
                r.get("cum_revenue"),
                r.get("cum_yoy_pct"),
                str(r.get("available_date") or monthly_revenue_available_date(str(r["rev_ym"]))),
                str(r.get("source") or ""),
            )
            for r in rows
        ]
        with closing(self._connect()) as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO monthly_revenue (
                    stock_id, rev_ym, revenue, mom_pct, yoy_pct,
                    cum_revenue, cum_yoy_pct, available_date, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                tuples,
            )
            conn.commit()
        return len(tuples)

    def upsert_quarterly_financials(self, rows: Sequence[Mapping[str, Any]]) -> int:
        if not rows:
            return 0
        tuples = [
            (
                str(r["stock_id"]).strip(),
                str(r["year_qtr"]).strip().upper(),
                r.get("revenue"),
                r.get("gross_margin_pct"),
                r.get("op_margin_pct"),
                r.get("net_margin_pct"),
                r.get("eps"),
                r.get("ttm_eps"),
                r.get("roe_pct"),
                r.get("ocf"),
                r.get("capex"),
                r.get("fcf"),
                r.get("ocf_to_ni_pct"),
                r.get("contract_liab"),
                r.get("inventory"),
                r.get("ar"),
                str(r.get("available_date") or quarterly_financial_available_date(str(r["year_qtr"]))),
                str(r.get("source") or ""),
            )
            for r in rows
        ]
        with closing(self._connect()) as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO quarterly_financials (
                    stock_id, year_qtr, revenue, gross_margin_pct, op_margin_pct,
                    net_margin_pct, eps, ttm_eps, roe_pct, ocf, capex, fcf,
                    ocf_to_ni_pct, contract_liab, inventory, ar, available_date, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                tuples,
            )
            conn.commit()
        return len(tuples)

    def upsert_alerts(self, rows: Sequence[Mapping[str, Any]]) -> int:
        if not rows:
            return 0
        tuples = [
            (
                str(r["stock_id"]).strip(),
                str(r["date"])[:10],
                str(r["alert_type"]),
                str(r.get("detail") or "")[:300],
                int(r.get("match_interval_min") or 0),
            )
            for r in rows
        ]
        with closing(self._connect()) as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO daily_alerts (stock_id, date, alert_type, detail, match_interval_min)
                VALUES (?, ?, ?, ?, ?)
                """,
                tuples,
            )
            conn.commit()
        return len(tuples)

    def upsert_index_daily(self, rows: Sequence[Mapping[str, Any]]) -> int:
        if not rows:
            return 0
        tuples = [
            (
                str(r["symbol"]).strip(),
                str(r["date"])[:10],
                r.get("open"),
                r.get("high"),
                r.get("low"),
                float(r["close"]),
                float(r.get("volume") or 0.0),
                r.get("margin_total_yi"),
                r.get("futures_foreign_net_oi"),
                str(r.get("regime_light") or ""),
            )
            for r in rows
        ]
        with closing(self._connect()) as conn:
            conn.executemany(
                """
                INSERT INTO index_daily (
                    symbol, date, open, high, low, close, volume,
                    margin_total_yi, futures_foreign_net_oi, regime_light
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, date) DO UPDATE SET
                    open = COALESCE(excluded.open, index_daily.open),
                    high = COALESCE(excluded.high, index_daily.high),
                    low = COALESCE(excluded.low, index_daily.low),
                    close = excluded.close,
                    volume = CASE WHEN excluded.volume > 0 THEN excluded.volume ELSE index_daily.volume END,
                    margin_total_yi = COALESCE(excluded.margin_total_yi, index_daily.margin_total_yi),
                    futures_foreign_net_oi = COALESCE(excluded.futures_foreign_net_oi, index_daily.futures_foreign_net_oi),
                    regime_light = COALESCE(NULLIF(excluded.regime_light, ''), index_daily.regime_light)
                """,
                tuples,
            )
            conn.commit()
        return len(tuples)

    def _record_progress(self, dataset: str, target_date: str, status: str, row_count: int = 0, error_msg: str = "") -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO ingest_progress (dataset, target_date, status, row_count, updated_at, error_msg)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (dataset, target_date, status, int(row_count), _now_iso(), error_msg[:400]),
            )
            conn.commit()

    def is_done(self, dataset: str, target_date: str) -> bool:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT status FROM ingest_progress WHERE dataset = ? AND target_date = ?",
                (dataset, target_date),
            ).fetchone()
            return bool(row and row[0] in ("OK", "HOLIDAY"))

    # ---------------------- Forward-Adjusted Recompute ---------------------- #
    def recompute_adjusted_prices(self, stock_ids: Iterable[str] | None = None) -> int:
        """依 `corporate_actions`（除權息 + 減資）對 `daily_bars` 重算最新前複權 `adj_*`（最新日 = 1.0）。"""
        updated_stocks = 0
        with closing(self._connect()) as conn:
            if stock_ids is None:
                target_ids = [
                    r[0]
                    for r in conn.execute("SELECT DISTINCT stock_id FROM corporate_actions").fetchall()
                ]
            else:
                target_ids = sorted({str(s).strip() for s in stock_ids if str(s).strip()})

            for sid in target_ids:
                actions = conn.execute(
                    """
                    SELECT ex_date, cash_div, stock_div, prev_close, ref_price, ratio
                    FROM corporate_actions
                    WHERE stock_id = ?
                    ORDER BY ex_date ASC
                    """,
                    (sid,),
                ).fetchall()
                if not actions:
                    continue
                bars = conn.execute(
                    """
                    SELECT date, open, high, low, close
                    FROM daily_bars
                    WHERE stock_id = ?
                    ORDER BY date ASC
                    """,
                    (sid,),
                ).fetchall()
                if len(bars) < 2:
                    continue

                dates = [b["date"] for b in bars]
                factors = [1.0] * len(bars)
                for act in actions:
                    ex_dt = act["ex_date"]
                    ratio = clean_float(act["ratio"])
                    if ratio is None or ratio <= 0:
                        pc = clean_float(act["prev_close"])
                        rp = clean_float(act["ref_price"])
                        if pc and rp and pc > 0 and rp > 0:
                            ratio = rp / pc
                    if ratio is None or ratio <= 0:
                        # 退回以 bar 前一日收盤搭配 cash_div / stock_div 計算
                        idx_pos = next((i for i, d in enumerate(dates) if d >= ex_dt), None)
                        if idx_pos is not None and idx_pos > 0:
                            pc_bar = float(bars[idx_pos - 1]["close"])
                            cd = float(act["cash_div"] or 0.0)
                            sd_per = float(act["stock_div"] or 0.0) / 10.0
                            if pc_bar > cd and (1.0 + sd_per) > 0:
                                ratio = ((pc_bar - cd) / (1.0 + sd_per)) / pc_bar
                    if ratio is None or ratio <= 0 or abs(ratio - 1.0) <= 1e-6:
                        continue
                    for i, d in enumerate(dates):
                        if d < ex_dt:
                            factors[i] *= ratio
                        else:
                            break

                updates = []
                for b, f in zip(bars, factors):
                    op = float(b["open"] if b["open"] is not None else b["close"])
                    hi = float(b["high"] if b["high"] is not None else b["close"])
                    lo = float(b["low"] if b["low"] is not None else b["close"])
                    cl = float(b["close"])
                    updates.append(
                        (
                            round(f, 8),
                            round(op * f, 2),
                            round(hi * f, 2),
                            round(lo * f, 2),
                            round(cl * f, 2),
                            sid,
                            b["date"],
                        )
                    )
                conn.executemany(
                    """
                    UPDATE daily_bars
                    SET adj_factor = ?, adj_open = ?, adj_high = ?, adj_low = ?, adj_close = ?
                    WHERE stock_id = ? AND date = ?
                    """,
                    updates,
                )
                updated_stocks += 1
            conn.commit()
        return updated_stocks

    # ---------------------- Live / Historical Fetchers ---------------------- #
    def sync_single_date(
        self,
        as_of: date,
        *,
        datasets: Sequence[str] = ("bars", "inst", "margin", "val"),
        skip_done: bool = False,
        use_latest_openapi_for_tpex: bool = False,
    ) -> dict[str, int]:
        """抓取單一交易日之全市場免費 TWSE + TPEx 數據並寫入 SQLite。"""
        iso = as_of.isoformat()
        ymd = as_of.strftime("%Y%m%d")
        tpex_dt = as_of.strftime("%Y/%m/%d")
        tpex_q = tpex_dt.replace("/", "%2F")
        counts: dict[str, int] = {}

        if "bars" in datasets and not (skip_done and self.is_done("bars", iso)):
            rows: list[dict[str, Any]] = []
            idx_rows: list[dict[str, Any]] = []
            errs: list[str] = []
            try:
                twse_j = self.http.get_json(
                    f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&type=ALL&date={ymd}"
                )
                twse_bars, taiex_row = parse_twse_mi_index(twse_j, iso)
                rows.extend(twse_bars)
                if taiex_row:
                    idx_rows.append(taiex_row)
            except Exception as exc:  # noqa: BLE001
                errs.append(f"TWSE:{type(exc).__name__}")
            try:
                if use_latest_openapi_for_tpex:
                    tpex_j = self.http.get_json(
                        "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
                    )
                else:
                    tpex_j = self.http.get_json(
                        f"https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?date={tpex_q}&type=EW&response=json"
                    )
                tpex_bars = parse_tpex_daily_close(tpex_j, iso)
                if use_latest_openapi_for_tpex:
                    tpex_bars = [b for b in tpex_bars if b["date"] == iso] or tpex_bars
                rows.extend(tpex_bars)
            except Exception as exc:  # noqa: BLE001
                errs.append(f"TPEx:{type(exc).__name__}")

            n = self.upsert_daily_bars(rows)
            if idx_rows:
                self.upsert_index_daily(idx_rows)
            counts["bars"] = n
            if n > 0:
                self._record_progress("bars", iso, "OK", n, ";".join(errs))
            elif not errs:
                self._record_progress("bars", iso, "HOLIDAY", 0, "")
            else:
                self._record_progress("bars", iso, "ERROR", 0, ";".join(errs))

        if "inst" in datasets and not (skip_done and self.is_done("inst", iso)):
            rows_i: list[dict[str, Any]] = []
            errs_i: list[str] = []
            try:
                j_t86 = self.http.get_json(
                    f"https://www.twse.com.tw/rwd/zh/fund/T86?response=json&selectType=ALLBUT0999&date={ymd}"
                )
                rows_i.extend(parse_twse_t86(j_t86, iso))
            except Exception as exc:  # noqa: BLE001
                errs_i.append(f"TWSE:{type(exc).__name__}")
            try:
                j_tpex_i = self.http.get_json(
                    f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={tpex_q}&response=json"
                )
                rows_i.extend(parse_tpex_institutional(j_tpex_i, iso))
            except Exception as exc:  # noqa: BLE001
                errs_i.append(f"TPEx:{type(exc).__name__}")
            n = self.upsert_institutional(rows_i)
            counts["inst"] = n
            status = "OK" if n > 0 else ("HOLIDAY" if not errs_i else "ERROR")
            self._record_progress("inst", iso, status, n, ";".join(errs_i))

        if "margin" in datasets and not (skip_done and self.is_done("margin", iso)):
            rows_m: list[dict[str, Any]] = []
            errs_m: list[str] = []
            try:
                j_mm = self.http.get_json(
                    f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?response=json&selectType=ALL&date={ymd}"
                )
                rows_m.extend(parse_twse_mi_margn(j_mm, iso))
            except Exception as exc:  # noqa: BLE001
                errs_m.append(f"TWSE:{type(exc).__name__}")
            try:
                j_tpex_m = self.http.get_json(
                    f"https://www.tpex.org.tw/www/zh-tw/margin/balance?date={tpex_q}&response=json"
                )
                rows_m.extend(parse_tpex_margin(j_tpex_m, iso))
            except Exception as exc:  # noqa: BLE001
                errs_m.append(f"TPEx:{type(exc).__name__}")
            n = self.upsert_margin(rows_m)
            counts["margin"] = n
            status = "OK" if n > 0 else ("HOLIDAY" if not errs_m else "ERROR")
            self._record_progress("margin", iso, status, n, ";".join(errs_m))

        if "val" in datasets and not (skip_done and self.is_done("val", iso)):
            rows_v: list[dict[str, Any]] = []
            errs_v: list[str] = []
            try:
                j_bw = self.http.get_json(
                    f"https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?response=json&selectType=ALL&date={ymd}"
                )
                rows_v.extend(parse_twse_bwibbu(j_bw, iso))
            except Exception as exc:  # noqa: BLE001
                errs_v.append(f"TWSE:{type(exc).__name__}")
            try:
                if use_latest_openapi_for_tpex:
                    j_tpex_v = self.http.get_json(
                        "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis"
                    )
                else:
                    j_tpex_v = self.http.get_json(
                        f"https://www.tpex.org.tw/www/zh-tw/afterTrading/peQryDate?date={tpex_q}&response=json"
                    )
                rows_v.extend(parse_tpex_valuation(j_tpex_v, iso))
            except Exception as exc:  # noqa: BLE001
                errs_v.append(f"TPEx:{type(exc).__name__}")
            n = self.upsert_valuation(rows_v)
            counts["val"] = n
            status = "OK" if n > 0 else ("HOLIDAY" if not errs_v else "ERROR")
            self._record_progress("val", iso, status, n, ";".join(errs_v))

        return counts

    def sync_corporate_actions_range(self, start_date: date, end_date: date) -> int:
        """同步 TWSE 除權息 (`TWT49U`)、TPEx 上櫃除權息 (`exright/dailyQry`)、TWSE 減資 (`TWTAUU`) 與 TPEx 減資 (`bulletin/revivt`)。"""
        s_ymd = start_date.strftime("%Y%m%d")
        e_ymd = end_date.strftime("%Y%m%d")
        s_slash = start_date.strftime("%Y/%m/%d").replace("/", "%2F")
        e_slash = end_date.strftime("%Y/%m/%d").replace("/", "%2F")
        s_roc = f"{start_date.year - 1911}/{start_date.month:02d}/{start_date.day:02d}"
        e_roc = f"{end_date.year - 1911}/{end_date.month:02d}/{end_date.day:02d}"
        collected: list[dict[str, Any]] = []
        try:
            j_ex = self.http.get_json(
                f"https://www.twse.com.tw/rwd/zh/exRight/TWT49U?response=json&startDate={s_ymd}&endDate={e_ymd}"
            )
            collected.extend(parse_twse_twt49u(j_ex))
        except Exception as exc:  # noqa: BLE001
            logger.warning("TWSE TWT49U 同步失敗: %s", exc)
        tpex_ex_rows: list[dict[str, Any]] = []
        try:
            j_tp_ex = self.http.get_json(
                f"https://www.tpex.org.tw/www/zh-tw/exright/dailyQry?startDate={s_slash}&endDate={e_slash}&response=json"
            )
            tpex_ex_rows = parse_tpex_exright(j_tp_ex)
        except Exception as exc:  # noqa: BLE001
            logger.warning("TPEx exright/dailyQry 同步失敗（嘗試舊版端點備援）: %s", exc)
        if not tpex_ex_rows:
            try:
                j_tp_ex_old = self.http.get_json(
                    f"https://www.tpex.org.tw/web/stock/exright/dailyquo/exDailyQ_result.php?l=zh-tw&d={s_roc}&ed={e_roc}"
                )
                tpex_ex_rows = parse_tpex_exright(j_tp_ex_old)
            except Exception as exc:  # noqa: BLE001
                logger.warning("TPEx exDailyQ_result 備援同步失敗: %s", exc)
        collected.extend(tpex_ex_rows)
        try:
            j_cr = self.http.get_json(
                f"https://www.twse.com.tw/rwd/zh/reducation/TWTAUU?response=json&startDate={s_ymd}&endDate={e_ymd}"
            )
            collected.extend(parse_twse_twtauu(j_cr))
        except Exception as exc:  # noqa: BLE001
            logger.warning("TWSE TWTAUU 減資表同步失敗: %s", exc)
        try:
            j_tp_cr = self.http.get_json(
                f"https://www.tpex.org.tw/www/zh-tw/bulletin/revivt?startDate={s_slash}&endDate={e_slash}&response=json"
            )
            collected.extend(parse_tpex_capred(j_tp_cr))
        except Exception as exc:  # noqa: BLE001
            logger.warning("TPEx revivt 減資表同步失敗: %s", exc)

        count = self.upsert_corporate_actions(collected)
        if count > 0:
            self.recompute_adjusted_prices([r["stock_id"] for r in collected])
        return count

    def sync_alerts(self, as_of: date, *, lookback_days: int = 14) -> int:
        """同步 TWSE 與 TPEx 官方注意股／處置股名單。"""
        start = as_of - timedelta(days=lookback_days)
        s_ymd = start.strftime("%Y%m%d")
        e_ymd = as_of.strftime("%Y%m%d")
        alerts: list[dict[str, Any]] = []
        try:
            j_p = self.http.get_json(
                f"https://www.twse.com.tw/rwd/zh/announcement/punish?response=json&startDate={s_ymd}&endDate={e_ymd}"
            )
            fields = [str(f) for f in (j_p.get("fields") or [])]
            c_dt = _col_index(fields, "公布日期", fallback=1)
            c_code = _col_index(fields, "證券代號", fallback=2)
            c_det = _col_index(fields, "處置措施", "處置內容", fallback=len(fields) - 1)
            for r in j_p.get("data") or []:
                sid = str(r[c_code]).strip() if c_code < len(r) else ""
                dt_s = parse_tw_date(r[c_dt]) if c_dt < len(r) else None
                if FOUR_DIGIT_RE.match(sid) and dt_s:
                    det = str(r[c_det]) if 0 <= c_det < len(r) else ""
                    alerts.append(
                        {
                            "stock_id": sid,
                            "date": dt_s,
                            "alert_type": "DISPOSITION",
                            "detail": det,
                            "match_interval_min": _extract_match_interval_min(det),
                        }
                    )
        except Exception as exc:  # noqa: BLE001
            logger.debug("TWSE punish 略過: %s", exc)
        try:
            j_n = self.http.get_json(
                f"https://www.twse.com.tw/rwd/zh/announcement/notice?response=json&startDate={s_ymd}&endDate={e_ymd}"
            )
            fields = [str(f) for f in (j_n.get("fields") or [])]
            c_dt = _col_index(fields, "日期", "公布日期", fallback=5)
            c_code = _col_index(fields, "證券代號", fallback=1)
            c_det = _col_index(fields, "注意交易資訊", fallback=4)
            for r in j_n.get("data") or []:
                sid = str(r[c_code]).strip() if c_code < len(r) else ""
                dt_s = parse_tw_date(r[c_dt]) if 0 <= c_dt < len(r) else as_of.isoformat()
                if FOUR_DIGIT_RE.match(sid) and dt_s:
                    alerts.append(
                        {
                            "stock_id": sid,
                            "date": dt_s,
                            "alert_type": "ATTENTION",
                            "detail": str(r[c_det]) if 0 <= c_det < len(r) else "",
                            "match_interval_min": 0,
                        }
                    )
        except Exception as exc:  # noqa: BLE001
            logger.debug("TWSE notice 略過: %s", exc)
        try:
            tp_p = self.http.get_json("https://www.tpex.org.tw/openapi/v1/tpex_disposal_information")
            if isinstance(tp_p, list):
                for r in tp_p:
                    sid = str(r.get("SecuritiesCompanyCode") or "").strip()
                    dt_s = parse_tw_date(r.get("Date")) or as_of.isoformat()
                    if FOUR_DIGIT_RE.match(sid):
                        det = str(r.get("DisposalCondition") or r.get("DispositionReasons") or "")
                        alerts.append(
                            {
                                "stock_id": sid,
                                "date": dt_s,
                                "alert_type": "DISPOSITION",
                                "detail": det,
                                "match_interval_min": _extract_match_interval_min(det),
                            }
                        )
        except Exception as exc:  # noqa: BLE001
            logger.debug("TPEx disposal 略過: %s", exc)
        try:
            tp_n = self.http.get_json("https://www.tpex.org.tw/openapi/v1/tpex_trading_warning_information")
            if isinstance(tp_n, list):
                for r in tp_n:
                    sid = str(r.get("SecuritiesCompanyCode") or "").strip()
                    dt_s = parse_tw_date(r.get("Date")) or as_of.isoformat()
                    if FOUR_DIGIT_RE.match(sid):
                        alerts.append(
                            {
                                "stock_id": sid,
                                "date": dt_s,
                                "alert_type": "ATTENTION",
                                "detail": str(r.get("TradingInformation") or ""),
                                "match_interval_min": 0,
                            }
                        )
        except Exception as exc:  # noqa: BLE001
            logger.debug("TPEx notice 略過: %s", exc)
        return self.upsert_alerts(alerts)

    def sync_monthly_revenue_latest(self) -> int:
        """透過官方免費 OpenAPI 一次抓取最新全市場上市＋上櫃月營收。"""
        rows: list[dict[str, Any]] = []
        try:
            twse_r = self.http.get_json("https://openapi.twse.com.tw/v1/opendata/t187ap05_L")
            if isinstance(twse_r, list):
                rows.extend(parse_monthly_revenue_openapi(twse_r, "TWSE_OPENAPI"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("TWSE 月營收 OpenAPI 失敗: %s", exc)
        try:
            tpex_r = self.http.get_json("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O")
            if isinstance(tpex_r, list):
                rows.extend(parse_monthly_revenue_openapi(tpex_r, "TPEX_OPENAPI"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("TPEx 月營收 OpenAPI 失敗: %s", exc)
        return self.upsert_monthly_revenue(rows)

    def sync_weekly_tdcc_latest(self) -> int:
        """下載 TDCC 集保大戶分散表 OpenData (`id=1-5`) 並 append 進 `weekly_tdcc` 永久歷史表。"""
        url = "https://opendata.tdcc.com.tw/getOD.ashx?id=1-5"
        resp = self.http.get(url, timeout=30.0)
        if resp.status_code != 200:
            raise requests.HTTPError(f"TDCC HTTP {resp.status_code}", response=resp)
        resp.encoding = "utf-8-sig"
        rows = parse_tdcc_csv(resp.text)
        return self.upsert_weekly_tdcc(rows)

    def sync_daily(
        self,
        as_of: date | None = None,
        *,
        with_monthly_rev: bool = False,
        with_tdcc: bool = False,
        with_actions: bool = True,
        with_alerts: bool = True,
    ) -> dict[str, int]:
        """每日盤後一鍵免費同步（~10 秒、0 FinMind 額度）。"""
        target = as_of or datetime.now(TAIPEI_TZ).date()
        res = self.sync_single_date(target, use_latest_openapi_for_tpex=True)
        if with_actions:
            res["actions"] = self.sync_corporate_actions_range(target - timedelta(days=30), target)
        if with_alerts:
            res["alerts"] = self.sync_alerts(target)
        if with_monthly_rev or target.day in (10, 11, 12, 15):
            res["monthly_rev"] = self.sync_monthly_revenue_latest()
        if with_tdcc or target.weekday() in (4, 5):
            try:
                res["weekly_tdcc"] = self.sync_weekly_tdcc_latest()
            except Exception as exc:  # noqa: BLE001
                logger.warning("TDCC 週檔同步略過: %s", exc)
                res["weekly_tdcc"] = 0
        if res.get("bars", 0) >= 800:
            res["delisted_marked"] = self.mark_delisted_stale_stocks(target.isoformat())
        return res

    def backfill_range(
        self,
        start_date: date,
        end_date: date,
        *,
        datasets: Sequence[str] = ("bars", "inst", "margin", "val"),
        include_actions: bool = True,
        progress_callback: Any | None = None,
    ) -> dict[str, int]:
        """斷點續傳回補歷史全市場交易日（自動跳過週末與已完成日期）。"""
        totals: dict[str, int] = {k: 0 for k in datasets}
        totals["days_processed"] = 0
        totals["days_skipped"] = 0

        if include_actions:
            totals["actions"] = self.sync_corporate_actions_range(start_date, end_date)

        # 由近往遠回補，讓最新 200 交易日最快就緒
        weekdays: list[date] = []
        cur = end_date
        while cur >= start_date:
            if cur.weekday() < 5:
                weekdays.append(cur)
            cur -= timedelta(days=1)

        total_days = len(weekdays)
        for idx, dt in enumerate(weekdays, start=1):
            iso = dt.isoformat()
            if all(self.is_done(ds, iso) for ds in datasets):
                totals["days_skipped"] += 1
                continue
            day_counts = self.sync_single_date(dt, datasets=datasets, skip_done=True)
            totals["days_processed"] += 1
            for k, v in day_counts.items():
                totals[k] = totals.get(k, 0) + v
            if progress_callback is not None:
                progress_callback(idx, total_days, iso, day_counts)

        if include_actions:
            totals["recomputed_stocks"] = self.recompute_adjusted_prices()
        return totals

    # ---------------------- Google Sheets Read-Only Mirror ---------------------- #
    def mirror_public_google_sheet(
        self,
        *,
        spreadsheet_id: str | None = None,
        creds_path: str | Path | None = None,
    ) -> dict[str, int]:
        """唯讀鏡像公用 Google Sheet（月營收、季報寬表、股利、產業分類與歷史訊號/審計表）。"""
        import gspread

        sid = (spreadsheet_id or os.getenv("GSHEET_SPREADSHEET_ID") or "").strip()
        if not sid:
            raise ValueError("未設定 GSHEET_SPREADSHEET_ID，無法鏡像公用 Google Sheet。")
        cpath = resolve_gsheet_creds_path(str(creds_path) if creds_path else None)
        gc = gspread.service_account(filename=str(cpath))
        sh = gc.open_by_key(sid)
        existing_titles = {ws.title for ws in sh.worksheets()}
        counts: dict[str, int] = {}

        if "01_Monthly_Revenue" in existing_titles:
            recs = sh.worksheet("01_Monthly_Revenue").get_all_records()
            rev_rows = []
            for r in recs:
                code = str(r.get("stock_id") or "").strip()
                ym = parse_roc_or_iso_ym(r.get("rev_ym"))
                if not (FOUR_DIGIT_RE.match(code) and ym):
                    continue
                mom = clean_float(r.get("mom_pct"))
                yoy = clean_float(r.get("yoy_pct"))
                rev_rows.append(
                    {
                        "stock_id": code,
                        "rev_ym": ym,
                        "revenue": clean_float(r.get("revenue")),
                        "mom_pct": mom,
                        "yoy_pct": yoy,
                        "cum_revenue": None,
                        "cum_yoy_pct": None,
                        "available_date": monthly_revenue_available_date(ym),
                        "source": "GSHEET_01",
                    }
                )
            counts["monthly_revenue"] = self.upsert_monthly_revenue(rev_rows)

        if "05_AI_Metrics_Wide" in existing_titles:
            recs = sh.worksheet("05_AI_Metrics_Wide").get_all_records()
            q_rows = []
            for r in recs:
                code = str(r.get("stock_id") or "").strip()
                yq = str(r.get("year_qtr") or "").strip().upper()
                if not (FOUR_DIGIT_RE.match(code) and YQ_RE.match(yq)):
                    continue
                q_rows.append(
                    {
                        "stock_id": code,
                        "year_qtr": yq,
                        "revenue": clean_float(r.get("rev_亿元")),
                        "gross_margin_pct": clean_float(r.get("gross_margin_pct")),
                        "op_margin_pct": clean_float(r.get("op_margin_pct")),
                        "net_margin_pct": clean_float(r.get("net_margin_pct")),
                        "eps": clean_float(r.get("eps")),
                        "ttm_eps": clean_float(r.get("ttm_eps")),
                        "roe_pct": clean_float(r.get("parent_roe_pct") or r.get("roe_pct")),
                        "ocf": clean_float(r.get("ocf_亿元")),
                        "capex": clean_float(r.get("capex_亿元")),
                        "fcf": clean_float(r.get("fcf_亿元")),
                        "ocf_to_ni_pct": clean_float(r.get("ocf_to_ni_pct")),
                        "contract_liab": clean_float(r.get("contract_liab_亿元")),
                        "inventory": clean_float(r.get("inventory_亿元")),
                        "ar": clean_float(r.get("ar_亿元")),
                        "available_date": quarterly_financial_available_date(yq),
                        "source": "GSHEET_05",
                    }
                )
            counts["quarterly_financials"] = self.upsert_quarterly_financials(q_rows)

        if "06_Dividend_Policy" in existing_titles:
            recs = sh.worksheet("06_Dividend_Policy").get_all_records()
            d_rows = []
            for r in recs:
                code = str(r.get("stock_id") or "").strip()
                ex_dt = parse_tw_date(r.get("ex_dividend_date") or r.get("ex_date"))
                if not (FOUR_DIGIT_RE.match(code) and ex_dt):
                    continue
                cd = clean_float(r.get("cash_dividend"), 0.0) or 0.0
                sd = clean_float(r.get("stock_dividend"), 0.0) or 0.0
                if cd + sd > 0:
                    d_rows.append(
                        {
                            "stock_id": code,
                            "ex_date": ex_dt,
                            "action_type": "EX_DIVIDEND",
                            "cash_div": cd,
                            "stock_div": sd,
                            "prev_close": None,
                            "ref_price": None,
                            "ratio": None,
                            "source": "GSHEET_06",
                        }
                    )
            counts["corporate_actions_div"] = self.upsert_corporate_actions(d_rows)

        sig_tuples = []
        for tab in ("MA_Signal_Tracker", "AI_Daily_Picks", "Rebound_Watchlist", "Signal_Audit_Log"):
            if tab not in existing_titles:
                continue
            recs = sh.worksheet(tab).get_all_records()
            tab_cnt = 0
            for idx, r in enumerate(recs):
                if tab == "MA_Signal_Tracker":
                    s_dt = str(r.get("執行日期") or r.get("K線日期") or "").strip()[:10]
                    code = str(r.get("股票代號") or "").strip()
                    name = str(r.get("股票名稱") or "").strip()
                    pk = f"{s_dt}_{code}"
                    strat = "alignment_1900"
                    cat = str(r.get("訊號類型") or "")
                    sc = None
                    grade = ""
                elif tab == "AI_Daily_Picks":
                    s_dt = str(r.get("scan_date") or "").strip()[:10]
                    code = str(r.get("stock_id") or "").strip()
                    name = str(r.get("stock_name") or "").strip()
                    pk = str(r.get("pk_key") or f"{s_dt}_{code}_{idx}")
                    strat = "alignment_2130"
                    cat = str(r.get("category") or "")
                    sc = clean_float(r.get("final_pick_score") or r.get("fundamental_score"))
                    grade = str(r.get("Audit_Grade") or "")
                elif tab == "Rebound_Watchlist":
                    s_dt = str(r.get("scan_date") or "").strip()[:10]
                    code = str(r.get("stock_id") or "").strip()
                    name = str(r.get("stock_name") or "").strip()
                    pk = str(r.get("pk_key") or f"{s_dt}_{code}_{idx}")
                    strat = "rebound_2200"
                    cat = str(r.get("rebound_subtype") or "REBOUND")
                    sc = None
                    grade = ""
                else:  # Signal_Audit_Log
                    s_dt = str(r.get("signal_date") or "").strip()[:10]
                    code = str(r.get("stock_id") or "").strip()
                    name = str(r.get("stock_name") or "").strip()
                    strat = str(r.get("strategy_id") or "alignment_2130")
                    pk = str(r.get("audit_id") or f"{s_dt}_{strat}_{code}_{idx}")
                    cat = str(r.get("pick_category") or "")
                    sc = clean_float(r.get("deterministic_rr_ratio"))
                    grade = str(r.get("ai_verdict_grade") or "")
                if not code:
                    continue
                sig_tuples.append(
                    (
                        tab,
                        pk,
                        s_dt,
                        strat,
                        cat,
                        code,
                        name,
                        sc,
                        grade,
                        str(r.get("outcome_status_10d") or ""),
                        clean_float(r.get("net_return_5d_pct")),
                        clean_float(r.get("net_return_10d_pct")),
                        clean_float(r.get("mfe_10d_pct")),
                        clean_float(r.get("mae_10d_pct")),
                        clean_int(r.get("is_whipsawed"), 0),
                        clean_int(r.get("is_false_negative_miss"), 0),
                        json.dumps(r, ensure_ascii=False, default=str),
                    )
                )
                tab_cnt += 1
            counts[tab] = tab_cnt

        if sig_tuples:
            with closing(self._connect()) as conn:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO sheet_signal_history (
                        source_tab, pk_key, signal_date, strategy_id, pick_category,
                        stock_id, stock_name, score, audit_grade, outcome_status_10d,
                        net_return_5d_pct, net_return_10d_pct, mfe_10d_pct, mae_10d_pct,
                        is_whipsawed, is_false_negative_miss, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    sig_tuples,
                )
                conn.commit()
        return counts

    # ---------------------- Query / Read Methods ---------------------- #
    def trading_day_count(self) -> int:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM (SELECT date FROM daily_bars GROUP BY date HAVING COUNT(*) >= 500)"
            ).fetchone()
            return int(row[0]) if row else 0

    def status_summary(self) -> dict[str, Any]:
        tables = (
            "stock_master",
            "daily_bars",
            "corporate_actions",
            "daily_institutional",
            "daily_margin",
            "daily_valuation",
            "weekly_tdcc",
            "monthly_revenue",
            "quarterly_financials",
            "daily_alerts",
            "index_daily",
            "sheet_signal_history",
        )
        counts: dict[str, int] = {}
        with closing(self._connect()) as conn:
            for t in tables:
                counts[t] = int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            dr = conn.execute("SELECT MIN(date), MAX(date), COUNT(DISTINCT date) FROM daily_bars").fetchone()
            delisted = int(
                conn.execute("SELECT COUNT(*) FROM stock_master WHERE status = 'DELISTED'").fetchone()[0]
            )
            full_days = int(
                conn.execute(
                    "SELECT COUNT(*) FROM (SELECT date FROM daily_bars GROUP BY date HAVING COUNT(*) >= 500)"
                ).fetchone()[0]
            )
        size_mb = round(self.db_path.stat().st_size / (1024 * 1024), 2) if self.db_path.is_file() else 0.0
        return {
            "db_path": str(self.db_path),
            "size_mb": size_mb,
            "min_date": dr[0] or "",
            "max_date": dr[1] or "",
            "distinct_bar_dates": int(dr[2] or 0),
            "full_trading_days": full_days,
            "delisted_stocks": delisted,
            "tables": counts,
        }

    def load_bars_dataframe(
        self,
        start_date: str,
        end_date: str,
        *,
        stock_ids: Sequence[str] | None = None,
        adjusted: bool = True,
        include_delisted: bool = True,
    ) -> pd.DataFrame:
        """讀取日 K 並輸出與 FinMind 完全相容欄位（`open, max, min, close, Trading_Volume, Trading_money, Trading_turnover`）。"""
        o_col = "COALESCE(b.adj_open, b.open)" if adjusted else "b.open"
        h_col = "COALESCE(b.adj_high, b.high)" if adjusted else "b.high"
        l_col = "COALESCE(b.adj_low, b.low)" if adjusted else "b.low"
        c_col = "COALESCE(b.adj_close, b.close)" if adjusted else "b.close"
        sql = f"""
            SELECT
                b.stock_id,
                COALESCE(m.stock_name, '') AS stock_name,
                COALESCE(m.industry_category, '') AS industry_category,
                COALESCE(NULLIF(b.market, ''), m.market, '') AS market,
                b.date,
                b.volume_shares AS Trading_Volume,
                b.turnover_twd AS Trading_money,
                {o_col} AS open,
                {h_col} AS max,
                {l_col} AS min,
                {c_col} AS close,
                b.spread,
                b.transactions AS Trading_turnover,
                b.adj_factor,
                b.open AS raw_open,
                b.close AS raw_close,
                b.high AS raw_max,
                b.low AS raw_min
            FROM daily_bars b
            LEFT JOIN stock_master m ON m.stock_id = b.stock_id
            WHERE b.date >= ? AND b.date <= ?
        """
        params: list[Any] = [start_date, end_date]
        if not include_delisted:
            sql += " AND COALESCE(m.status, 'ACTIVE') != 'DELISTED'"
        if stock_ids:
            placeholders = ",".join("?" for _ in stock_ids)
            sql += f" AND b.stock_id IN ({placeholders})"
            params.extend(str(s).strip() for s in stock_ids)
        sql += " ORDER BY b.stock_id ASC, b.date ASC"
        with closing(self._connect()) as conn:
            return pd.read_sql_query(sql, conn, params=params)

    def get_active_disposition_ids(self, as_of: str, *, lookback_days: int = 14) -> set[str]:
        start = (date.fromisoformat(as_of) - timedelta(days=lookback_days)).isoformat()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT stock_id FROM daily_alerts
                WHERE alert_type = 'DISPOSITION' AND date >= ? AND date <= ?
                """,
                (start, as_of),
            ).fetchall()
            return {str(r[0]) for r in rows}

    def get_latest_chip_and_rev_summary(
        self,
        stock_id: str,
        *,
        as_of: str | None = None,
    ) -> tuple[dict[str, float | None], float | None]:
        """Point-in-Time 查詢單股近 5 日法人/資券/集保摘要與最新可用月營收 YoY。"""
        sid = str(stock_id).strip()
        cutoff = as_of or datetime.now(TAIPEI_TZ).date().isoformat()
        chip: dict[str, float | None] = {}
        rev_yoy: float | None = None
        with closing(self._connect()) as conn:
            inst_rows = conn.execute(
                """
                SELECT trust_net_shares, total_net_shares
                FROM daily_institutional
                WHERE stock_id = ? AND date <= ?
                ORDER BY date DESC LIMIT 5
                """,
                (sid, cutoff),
            ).fetchall()
            if inst_rows:
                chip["trust_net_buy_5d_lots"] = round(sum(int(r[0]) for r in inst_rows) / 1000.0, 1)
                chip["three_inst_net_5d_lots"] = round(sum(int(r[1]) for r in inst_rows) / 1000.0, 1)

            m_row = conn.execute(
                """
                SELECT margin_balance, margin_limit
                FROM daily_margin
                WHERE stock_id = ? AND date <= ?
                ORDER BY date DESC LIMIT 1
                """,
                (sid, cutoff),
            ).fetchone()
            if m_row and int(m_row[1] or 0) > 0:
                chip["margin_utilization_pct"] = round(int(m_row[0]) / int(m_row[1]) * 100.0, 2)

            t_row = conn.execute(
                """
                SELECT pct_1000_plus, pct_400_plus
                FROM weekly_tdcc
                WHERE stock_id = ? AND week_date <= ?
                ORDER BY week_date DESC LIMIT 1
                """,
                (sid, cutoff),
            ).fetchone()
            if t_row:
                chip["tdcc_1000_lots_pct"] = float(t_row[0])
                chip["tdcc_400_lots_pct"] = float(t_row[1])

            rev_row = conn.execute(
                """
                SELECT yoy_pct
                FROM monthly_revenue
                WHERE stock_id = ? AND available_date <= ?
                ORDER BY rev_ym DESC LIMIT 1
                """,
                (sid, cutoff),
            ).fetchone()
            if rev_row and rev_row[0] is not None:
                rev_yoy = float(rev_row[0])
        return chip, rev_yoy

    def load_index_close_series(self, symbol: str, start_date: str, end_date: str) -> pd.Series:
        with closing(self._connect()) as conn:
            df = pd.read_sql_query(
                "SELECT date, close FROM index_daily WHERE symbol = ? AND date >= ? AND date <= ? ORDER BY date ASC",
                conn,
                params=[symbol, start_date, end_date],
            )
        if df.empty:
            return pd.Series(dtype=float)
        return pd.Series(df["close"].astype(float).values, index=df["date"].astype(str).values)


# --------------------------------------------------------------------------- #
# Strictly Isolated Private Personal Statement Mirror (NEVER mixed with Lake)
# --------------------------------------------------------------------------- #
def mirror_private_taishin_sheet(
    private_db_path: Path | str = DEFAULT_PRIVATE_TRADES_PATH,
    *,
    spreadsheet_id: str | None = None,
    creds_path: str | Path | None = None,
) -> dict[str, int]:
    """將個人台新 Google Sheet 唯讀鏡像至獨立加密隔離目錄 `data/private_trades_local.sqlite3`（不存 account_no）。"""
    import gspread

    sid = (spreadsheet_id or os.getenv("TAISHIN_GSHEET_SPREADSHEET_ID") or "").strip()
    if not sid:
        raise ValueError("未設定 TAISHIN_GSHEET_SPREADSHEET_ID，無法鏡像個人對帳單。")
    cpath = resolve_gsheet_creds_path(str(creds_path) if creds_path else None)
    gc = gspread.service_account(filename=str(cpath))
    sh = gc.open_by_key(sid)
    existing = {ws.title for ws in sh.worksheets()}

    p_path = Path(private_db_path)
    p_path.parent.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}

    with closing(sqlite3.connect(p_path, timeout=30.0)) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.executescript(PRIVATE_TRADES_SCHEMA_SQL)

        if "01_Account_Statement" in existing:
            recs = sh.worksheet("01_Account_Statement").get_all_records()
            tuples = []
            for idx, r in enumerate(recs):
                sym, is_etf = normalize_tw_symbol(r.get("stock_no"))
                if not sym:
                    continue
                td = str(r.get("trade_date") or "").strip()[:10]
                ono = str(r.get("order_no") or "").strip()
                act = str(r.get("action") or "").strip().upper()
                qty = clean_float(r.get("filled_qty"), 0.0) or 0.0
                px = clean_float(r.get("filled_price"), 0.0) or 0.0
                gross = clean_float(r.get("gross_amount"), 0.0) or (qty * px)
                pk = f"{td}_{ono}_{sym}_{act}_{qty}_{px}_{idx}"
                tuples.append(
                    (
                        pk,
                        td,
                        str(r.get("settlement_date") or "").strip()[:10],
                        ono,
                        sym,
                        str(r.get("stock_name") or "").strip(),
                        1 if is_etf else 0,
                        str(r.get("order_type") or "").strip(),
                        act,
                        qty,
                        px,
                        gross,
                        clean_float(r.get("fee"), 0.0) or 0.0,
                        clean_float(r.get("tax"), 0.0) or 0.0,
                        clean_float(r.get("net_amount"), 0.0) or 0.0,
                    )
                )
            conn.executemany(
                """
                INSERT OR REPLACE INTO personal_statement (
                    pk_key, trade_date, settlement_date, order_no, stock_no, stock_name,
                    is_etf, order_type, action, filled_qty, filled_price, gross_amount,
                    fee, tax, net_amount
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                tuples,
            )
            counts["personal_statement"] = len(tuples)

        if "03_Settlement_And_PnL" in existing:
            recs = sh.worksheet("03_Settlement_And_PnL").get_all_records()
            tuples_p = []
            for idx, r in enumerate(recs):
                sym, is_etf = normalize_tw_symbol(r.get("stock_no"))
                if not sym:
                    continue
                rd = str(r.get("record_date") or "").strip()[:10]
                rtype = str(r.get("record_type") or "").strip()
                qty = clean_float(r.get("qty"), 0.0) or 0.0
                rpnl = clean_float(r.get("realized_pnl"), 0.0) or 0.0
                pk = f"{rd}_{rtype}_{sym}_{qty}_{rpnl}_{idx}"
                tuples_p.append(
                    (
                        pk,
                        rd,
                        rtype,
                        sym,
                        str(r.get("stock_name") or "").strip(),
                        1 if is_etf else 0,
                        qty,
                        clean_float(r.get("buy_price"), 0.0) or 0.0,
                        clean_float(r.get("sell_price"), 0.0) or 0.0,
                        clean_float(r.get("net_amount"), 0.0) or 0.0,
                        rpnl,
                        clean_float(r.get("realized_return_pct")),
                    )
                )
            conn.executemany(
                """
                INSERT OR REPLACE INTO personal_realized_pnl (
                    pk_key, record_date, record_type, stock_no, stock_name,
                    is_etf, qty, buy_price, sell_price, net_amount,
                    realized_pnl, realized_return_pct
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                tuples_p,
            )
            counts["personal_realized_pnl"] = len(tuples_p)

        if "05_Position_Thesis_Memory" in existing:
            recs = sh.worksheet("05_Position_Thesis_Memory").get_all_records()
            tuples_m = []
            for r in recs:
                pid = str(r.get("position_id") or "").strip()
                sym, _ = normalize_tw_symbol(r.get("stock_no"))
                if not pid or not sym:
                    continue
                tuples_m.append(
                    (
                        pid,
                        sym,
                        str(r.get("stock_name") or "").strip(),
                        str(r.get("status") or "").strip(),
                        str(r.get("entry_source") or "").strip(),
                        str(r.get("opened_date") or "").strip()[:10],
                        clean_float(r.get("current_qty"), 0.0) or 0.0,
                        clean_float(r.get("avg_cost_price"), 0.0) or 0.0,
                        clean_float(r.get("initial_tp1")),
                        clean_float(r.get("initial_tp2")),
                        clean_float(r.get("initial_sl")),
                        clean_float(r.get("trailing_stop")),
                    )
                )
            conn.executemany(
                """
                INSERT OR REPLACE INTO personal_thesis_memory (
                    position_id, stock_no, stock_name, status, entry_source,
                    opened_date, current_qty, avg_cost_price,
                    initial_tp1, initial_tp2, initial_sl, trailing_stop
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                tuples_m,
            )
            counts["personal_thesis_memory"] = len(tuples_m)

        conn.commit()
    return counts


def get_market_breadth_snapshot(
    trade_date: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    """從本地 market_lake.sqlite3 聚合最新（或指定）交易日全市場上市／上櫃漲跌與漲跌停寬度（排除 00* ETF）。"""
    resolved_db = Path(db_path) if db_path is not None else DEFAULT_MARKET_LAKE_PATH
    if not resolved_db.is_file():
        return None
    try:
        with closing(sqlite3.connect(str(resolved_db), timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            target_dt = str(trade_date or "").strip()[:10]
            if not target_dt:
                row = conn.execute("SELECT MAX(date) AS max_dt FROM daily_bars").fetchone()
                target_dt = str(row["max_dt"] or "").strip() if row else ""
            if not target_dt:
                return None

            sql = """
                SELECT
                    market,
                    COUNT(*) AS total,
                    SUM(CASE WHEN spread > 0 THEN 1 ELSE 0 END) AS advancers,
                    SUM(CASE WHEN spread < 0 THEN 1 ELSE 0 END) AS decliners,
                    SUM(CASE WHEN spread = 0 THEN 1 ELSE 0 END) AS unchanged,
                    SUM(CASE WHEN (close - spread) > 0 AND (spread / (close - spread)) >= 0.095 THEN 1 ELSE 0 END) AS limit_up,
                    SUM(CASE WHEN (close - spread) > 0 AND (spread / (close - spread)) <= -0.095 THEN 1 ELSE 0 END) AS limit_down
                FROM daily_bars
                WHERE date = ? AND stock_id NOT LIKE '00%' AND close > 0
                GROUP BY market
            """
            rows = conn.execute(sql, (target_dt,)).fetchall()
            if not rows:
                return None

            markets: dict[str, dict[str, int]] = {}
            tot_adv = tot_dec = tot_unc = tot_lu = tot_ld = tot_all = 0
            for r in rows:
                mkt = str(r["market"] or "").strip() or "其他"
                adv = int(r["advancers"] or 0)
                dec = int(r["decliners"] or 0)
                unc = int(r["unchanged"] or 0)
                lu = int(r["limit_up"] or 0)
                ld = int(r["limit_down"] or 0)
                cnt = int(r["total"] or 0)
                markets[mkt] = {
                    "total": cnt,
                    "advancers": adv,
                    "decliners": dec,
                    "unchanged": unc,
                    "limit_up": lu,
                    "limit_down": ld,
                }
                tot_adv += adv
                tot_dec += dec
                tot_unc += unc
                tot_lu += lu
                tot_ld += ld
                tot_all += cnt
            return {
                "date": target_dt,
                "markets": markets,
                "total": tot_all,
                "advancers": tot_adv,
                "decliners": tot_dec,
                "unchanged": tot_unc,
                "limit_up": tot_lu,
                "limit_down": tot_ld,
            }
    except Exception:  # noqa: BLE001
        logger.debug("get_market_breadth_snapshot failed", exc_info=True)
        return None
