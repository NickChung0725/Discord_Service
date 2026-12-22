"""Taishin Securities Nova API Historical Backfill, Daily Accounting Sync, AI Portfolio Diagnosis & 0050 Smart DCA Service.

SASD v6.3.0:
- Pure background scheduled & CLI service (zero Discord slash commands; never modifies `bot_server.py`).
- Writes exclusively to personal Google Sheet (`TAISHIN_GSHEET_SPREADSHEET_ID`), never polluting `GSHEET_SPREADSHEET_ID`.
- Strictly forbids uploading plaintext personal accounting data to GitHub Pages; private dashboard publishing
  is exclusively handled via `services/my_stock_publisher.py` with Mode B AES-256-GCM end-to-end encryption (`private/*.enc`).
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import logging
import math
import os
from pathlib import Path
import re
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
import gspread
from gspread.exceptions import APIError
import pandas as pd

import taishin  # noqa: F401 - registers services/, quant/, taishin/ on sys.path
from ai_service import (
    ask_gemini_diagnosis_with_meta,
    ask_vertex_ai_with_meta,
    call_google_ai_structured,
    flush_bq_archives,
    get_gemini_model,
    get_stage1_model,
    get_vertex_batch_poll_seconds,
    get_vertex_batch_stage1_model,
    get_vertex_batch_stage2_model,
    get_vertex_stage2_model,
    is_vertex_batch_enabled,
    run_vertex_batch_requests,
)
from macro_context import fetch_global_macro_context
from taishin_client import (
    TaishinClient,
    TaishinClientError,
    extract_record_date,
    format_iso_date,
    inspect_sdk_capabilities,
    iter_date_chunks,
    normalize_sdk_obj,
    parse_flexible_date,
)
from taishin_config import (
    ACTIVE_POSITION_STATUSES,
    BACKFILL_CHUNK_SLEEP_SECONDS,
    BREAKEVEN_BUFFER_MULTIPLIER,
    DCA_0050_SHEET_NAME,
    DCA_0050_SYMBOL,
    DCA_10D_DROP_TRIGGER_PCT,
    DCA_KDK_TRIGGER,
    DCA_MA17_NEG_BIAS_TRIGGER_PCT,
    DCA_MAX_MULTIPLIER,
    DCA_MIN_MULTIPLIER,
    DCA_RSI14_TRIGGER,
    DEFAULT_ATTRIBUTION_LOOKBACK_TRADING_DAYS,
    DEFAULT_ATTRIBUTION_MAX_CALENDAR_DAYS,
    DEFAULT_BACKFILL_CHUNK_DAYS,
    DEFAULT_BACKFILL_FROM_DATE,
    DEFAULT_DCA_0050_WEEKLY_BUDGET_TWD,
    GSHEET_APPEND_BATCH_SIZE,
    GSHEET_RETRY_DELAYS_SECONDS,
    HOLDINGS_SHEET_NAME,
    LEADING_ZERO_PROTECTED_FIELDS,
    MEMORY_SHEET_NAME,
    RATCHET_PROFIT_TRIGGER_PCT,
    SETTLEMENT_SHEET_NAME,
    STANDARD_ETF_TAX_RATE,
    STANDARD_FEE_RATE,
    STANDARD_STOCK_TAX_RATE,
    STATEMENT_SHEET_NAME,
    TAISHIN_MORNING_EXTRACT_PROMPT,
    TAISHIN_MORNING_STRATEGY_PROMPT,
    TAISHIN_PORTFOLIO_AI_PROMPT,
    TAISHIN_SHEET_SCHEMAS,
    UNTRACKED_HOLDING_TAG,
    clean_leading_zero_code,
    get_unique_key_for_tab,
    normalize_ai_action_tag,
    protect_leading_zero,
)

logger = logging.getLogger(__name__)

TAIPEI_TIMEZONE = ZoneInfo("Asia/Taipei")
DISCORD_API_BASE_URL = "https://discord.com/api/v10"
DISCORD_CHUNK_LIMIT = 1800
REQUEST_TIMEOUT_SECONDS = 30
# 07:30 晨報 Vertex Batch 輪詢上限預設 4500 秒（1 小時 15 分鐘 ➔ 最晚 08:45 自動降級 Online 確保開盤前送達）
DEFAULT_MORNING_BRIEF_BATCH_TIMEOUT_SECONDS = 4500.0
DEFAULT_MORNING_BRIEF_EXTRACT_BATCH_TIMEOUT_SECONDS = 1200.0


def _resolve_morning_brief_use_batch(override: bool | None = None) -> bool:
    """Resolve whether 07:30 morning-brief uses Vertex Batch (defaults to Batch ON unless MORNING_BRIEF_USE_VERTEX_BATCH=false)."""
    if override is not None:
        return bool(override)
    raw = (os.getenv("MORNING_BRIEF_USE_VERTEX_BATCH") or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    return is_vertex_batch_enabled(None)


def _resolve_morning_brief_batch_timeout(override: float | None = None) -> float:
    """Resolve Stage 1 Vertex Batch timeout for morning-brief (default 4500s = 1h15m so 07:30 falls back by 08:45)."""
    if override is not None and float(override) > 0:
        return float(override)
    raw = (os.getenv("MORNING_BRIEF_VERTEX_BATCH_TIMEOUT_SECONDS") or "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_MORNING_BRIEF_BATCH_TIMEOUT_SECONDS


class TaishinPortfolioError(RuntimeError):
    """Raised when Taishin portfolio service encounters a configuration or data error."""


def _today_in_taipei() -> date:
    return datetime.now(TAIPEI_TIMEZONE).date()


def _now_iso_in_taipei() -> str:
    return datetime.now(TAIPEI_TIMEZONE).isoformat(timespec="seconds")


def _to_float(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        if math.isnan(value) or math.isinf(value):
            return default
        return float(value)
    text = str(value).strip().replace(",", "").rstrip("%").strip()
    if not text or text == "None":
        return default
    try:
        return float(text)
    except ValueError:
        return default


def _to_int(value: Any, default: int = 0) -> int:
    return int(round(_to_float(value, float(default))))


def _prepend_my_stock_link(messages: list[str]) -> list[str]:
    """若已啟用 MY_STOCK 加密發布且設定 GITHUB_REPO，於私人 Discord 推播首行附加乾淨網址。"""
    if not messages:
        return messages
    try:
        from my_stock_publisher import get_my_stock_portal_url, is_my_stock_publish_enabled
    except Exception:  # noqa: BLE001
        return messages
    if not is_my_stock_publish_enabled():
        return messages
    url = get_my_stock_portal_url()
    if not url or url in messages[0]:
        return messages
    header = f"🔐 [開啟 MY_STOCK 私人戰情指揮中心]({url})"
    updated = list(messages)
    updated[0] = f"{header}\n{updated[0]}"
    return updated


# --------------------------------------------------------------------------- #
# Guardrail 5: Isolated Personal Google Sheet Manager with Batching & Dedup
# --------------------------------------------------------------------------- #
class TaishinSheetManager:
    """Manage the 4 tabs in `TAISHIN_GSHEET_SPREADSHEET_ID` with batch writes and leading-zero protection."""

    def __init__(
        self,
        spreadsheet_id: str | None = None,
        credentials_path: str | None = None,
        gspread_client: Any | None = None,
        spreadsheet: Any | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        resolved_sheet_id = (
            spreadsheet_id
            if spreadsheet_id is not None
            else (os.getenv("TAISHIN_GSHEET_SPREADSHEET_ID") or "").strip()
        )
        public_sheet_id = (os.getenv("GSHEET_SPREADSHEET_ID") or "").strip()
        if not resolved_sheet_id:
            raise TaishinPortfolioError("TAISHIN_GSHEET_SPREADSHEET_ID 未設定，無法寫入個人帳務 Google Sheet。")
        if public_sheet_id and resolved_sheet_id == public_sheet_id:
            raise TaishinPortfolioError(
                "安全攔截：TAISHIN_GSHEET_SPREADSHEET_ID 不可與公用財報表 GSHEET_SPREADSHEET_ID 相同！"
            )

        resolved_creds = (
            credentials_path
            if credentials_path is not None
            else (os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or "certs/sheetbot.json").strip()
        )
        if resolved_creds and Path(resolved_creds).is_file():
            pass
        elif Path("certs/sheetbot.json").is_file():
            resolved_creds = "certs/sheetbot.json"
        elif Path("sheetbot.json").is_file():
            resolved_creds = "sheetbot.json"

        self.spreadsheet_id = resolved_sheet_id
        self.credentials_path = resolved_creds
        self._sleep = sleep_fn
        self._gc = gspread_client
        self._spreadsheet = spreadsheet
        self._worksheet_objs: dict[str, Any] = {}
        self._schema_ensured = False

    @property
    def spreadsheet(self) -> Any:
        if self._spreadsheet is None:
            if self._gc is None:
                self._gc = gspread.service_account(filename=self.credentials_path)
            self._spreadsheet = self._gspread_call(self._gc.open_by_key, self.spreadsheet_id)
        return self._spreadsheet

    def _gspread_call(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Execute a gspread API call with 2s, 4s, 8s exponential backoff on HTTP 429 / 5xx."""
        delays = (*GSHEET_RETRY_DELAYS_SECONDS, None)
        for attempt, delay in enumerate(delays, start=1):
            try:
                return func(*args, **kwargs)
            except APIError as err:
                status = getattr(getattr(err, "response", None), "status_code", None)
                if status is None and "429" in str(err):
                    status = 429
                if status in (429, 500, 502, 503, 504) and delay is not None:
                    logger.warning(
                        "Taishin GSheet API %s rate-limited; retrying in %.1fs (attempt %d)...",
                        status,
                        delay,
                        attempt,
                    )
                    self._sleep(delay)
                    continue
                raise

    def ensure_schema(self) -> None:
        if self._schema_ensured:
            return
        worksheets = self._gspread_call(self.spreadsheet.worksheets)
        existing = {ws.title: ws for ws in worksheets}
        self._worksheet_objs.update(existing)

        for tab_name, headers in TAISHIN_SHEET_SCHEMAS.items():
            if tab_name not in existing:
                ws = self._gspread_call(
                    self.spreadsheet.add_worksheet,
                    title=tab_name,
                    rows=1000,
                    cols=len(headers),
                )
                self._gspread_call(
                    ws.update,
                    range_name=f"A1:{gspread.utils.rowcol_to_a1(1, len(headers))}",
                    values=[headers],
                )
                self._worksheet_objs[tab_name] = ws
                continue

            ws = existing[tab_name]
            first_row = [str(h).strip() for h in (self._gspread_call(ws.row_values, 1) or [])]
            if not first_row:
                self._gspread_call(
                    ws.update,
                    range_name=f"A1:{gspread.utils.rowcol_to_a1(1, len(headers))}",
                    values=[headers],
                )
            else:
                missing = [h for h in headers if h not in first_row]
                if missing:
                    merged_headers = first_row + missing
                    col_cnt = getattr(ws, "col_count", None)
                    if isinstance(col_cnt, int) and col_cnt < len(merged_headers):
                        self._gspread_call(ws.resize, cols=len(merged_headers))
                    self._gspread_call(
                        ws.update,
                        range_name=f"A1:{gspread.utils.rowcol_to_a1(1, len(merged_headers))}",
                        values=[merged_headers],
                    )
        self._schema_ensured = True

    def get_worksheet(self, tab_name: str) -> Any:
        self.ensure_schema()
        if tab_name not in self._worksheet_objs:
            self._worksheet_objs[tab_name] = self._gspread_call(self.spreadsheet.worksheet, tab_name)
        return self._worksheet_objs[tab_name]

    def read_records(self, tab_name: str) -> list[dict[str, Any]]:
        """Read all records from `tab_name` using unformatted values and clean leading-zero quotes."""
        ws = self.get_worksheet(tab_name)
        rows = self._gspread_call(
            ws.get_all_values,
            value_render_option=gspread.utils.ValueRenderOption.unformatted,
            date_time_render_option=gspread.utils.DateTimeOption.formatted_string,
        )
        if not rows or len(rows) < 2:
            return []
        headers = [str(h).strip() for h in rows[0]]
        records: list[dict[str, Any]] = []
        for raw_row in rows[1:]:
            padded = list(raw_row) + [""] * max(0, len(headers) - len(raw_row))
            rec: dict[str, Any] = {}
            for i, col in enumerate(headers):
                if not col:
                    continue
                val = padded[i]
                if col in LEADING_ZERO_PROTECTED_FIELDS:
                    val = clean_leading_zero_code(val)
                rec[col] = val
            if any(v not in ("", None) for v in rec.values()):
                records.append(rec)
        return records

    @staticmethod
    def _format_cell_for_sheet(col: str, val: Any) -> Any:
        if val is None:
            return ""
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return ""
        if col in LEADING_ZERO_PROTECTED_FIELDS:
            return protect_leading_zero(val)
        return val

    def append_deduplicated_rows(
        self,
        tab_name: str,
        rows: list[dict[str, Any]],
        *,
        sort_key: str | None = None,
        batch_size: int = GSHEET_APPEND_BATCH_SIZE,
    ) -> int:
        """Deduplicate against existing Unique Keys in `tab_name` and batch-append at most 500 rows per call."""
        if not rows:
            return 0

        headers = TAISHIN_SHEET_SCHEMAS[tab_name]
        existing_records = self.read_records(tab_name)
        seen_keys: set[str] = {
            get_unique_key_for_tab(tab_name, rec)
            for rec in existing_records
        }

        new_rows: list[dict[str, Any]] = []
        for row in rows:
            ukey = get_unique_key_for_tab(tab_name, row)
            if not ukey or ukey in seen_keys:
                continue
            seen_keys.add(ukey)
            new_rows.append(row)

        if not new_rows:
            return 0

        if sort_key:
            new_rows.sort(key=lambda r: (str(r.get(sort_key, "")), str(r.get("order_no", ""))))

        matrix = [
            [self._format_cell_for_sheet(col, r.get(col, "")) for col in headers]
            for r in new_rows
        ]

        ws = self.get_worksheet(tab_name)
        for idx in range(0, len(matrix), batch_size):
            batch = matrix[idx : idx + batch_size]
            self._gspread_call(
                ws.append_rows,
                batch,
                value_input_option="USER_ENTERED",
            )
        return len(new_rows)

    def overwrite_tab(self, tab_name: str, rows: list[dict[str, Any]]) -> int:
        """Overwrite an entire tab (used by `02_Portfolio_Holdings`) with leading-zero protection."""
        headers = TAISHIN_SHEET_SCHEMAS[tab_name]
        ws = self.get_worksheet(tab_name)
        self._gspread_call(ws.clear)

        matrix: list[list[Any]] = [list(headers)]
        for r in rows:
            matrix.append([self._format_cell_for_sheet(col, r.get(col, "")) for col in headers])

        self._gspread_call(
            ws.update,
            range_name=f"A1:{gspread.utils.rowcol_to_a1(len(matrix), len(headers))}",
            values=matrix,
            value_input_option="USER_ENTERED",
        )
        return len(rows)


# --------------------------------------------------------------------------- #
# Record Mapping & Cross-Verification Logic
# --------------------------------------------------------------------------- #
def _normalize_action(raw_action: Any) -> str:
    text = str(raw_action or "").strip().upper()
    if any(tok in text for tok in ("BUY", "B", "買", "買進", "現買", "資買", "券買")):
        return "BUY"
    if any(tok in text for tok in ("SELL", "S", "賣", "賣出", "現賣", "資賣", "券賣")):
        return "SELL"
    return text or "BUY"


def _normalize_order_type(raw_type: Any, filled_qty: int = 0) -> str:
    text = str(raw_type or "").strip()
    upper = text.upper()
    if any(tok in upper for tok in ("INTRADAYODD", "ODD", "零股")):
        return "盤中零股"
    if any(tok in upper for tok in ("MARGIN", "融資")):
        return "融資"
    if any(tok in upper for tok in ("SHORT", "融券")):
        return "融券"
    if 0 < filled_qty < 1000 and not text:
        return "盤中零股"
    return "現股"


def _pick_first(rec: Mapping[str, Any], *keys: str, default: Any = "") -> Any:
    for k in keys:
        if k in rec and rec[k] not in (None, ""):
            return rec[k]
    return default


def normalize_statement_record(
    raw: Mapping[str, Any],
    *,
    source_api: str = "STATEMENT",
    default_account_no: str = "",
    synced_at: str | None = None,
) -> dict[str, Any]:
    """Normalize a raw SDK statement or filled_history record into `01_Account_Statement` schema."""
    now_iso = synced_at or _now_iso_in_taipei()
    trade_date_dt = extract_record_date(raw)
    trade_date = trade_date_dt.isoformat() if trade_date_dt else format_iso_date(
        _pick_first(raw, "trade_date", "filled_date", "t_date", "tdate", "ord_date", "order_date", "date")
    )
    settlement_date = format_iso_date(
        _pick_first(raw, "settlement_date", "settle_date", "s_date", "sdate"),
        default=trade_date,
    )
    account_no = clean_leading_zero_code(
        _pick_first(raw, "account_no", "account", "acct_no", "cust_id", default=default_account_no)
    )
    order_no = clean_leading_zero_code(
        _pick_first(raw, "order_no", "ord_no", "seq_no", "mkt_seq_no", "dseq", "filled_no", default="")
    )
    stock_no = clean_leading_zero_code(
        _pick_first(raw, "stock_no", "symbol", "stock_id", "code", default="")
    )
    stock_name = str(
        _pick_first(raw, "stock_name", "symbol_name", "sname", "name", default="")
    ).strip()
    filled_qty = _to_int(
        _pick_first(raw, "filled_qty", "filled_quantity", "qty", "quantity", "mat_qty", "shares", default=0)
    )
    order_type = _normalize_order_type(
        _pick_first(raw, "order_type_name", "market_type", "order_type", "trade_type", default=""),
        filled_qty=filled_qty,
    )
    action = _normalize_action(
        _pick_first(raw, "action", "buy_sell", "buy_sell_name", "bs", "side", default="BUY")
    )
    filled_price = round(
        _to_float(
            _pick_first(raw, "filled_price", "filled_avg_price", "price", "mat_price", "deal_price", default=0.0)
        ),
        4,
    )

    gross_raw = _pick_first(raw, "gross_amount", "filled_amount", "payment", "amount", "deal_amt", default=None)
    gross_amount = _to_int(gross_raw) if gross_raw is not None else int(round(filled_qty * filled_price))

    fee_raw = _pick_first(raw, "fee", "commission", default=None)
    if fee_raw is not None:
        fee = _to_int(fee_raw)
    elif source_api == "FILLED_HISTORY" and gross_amount > 0:
        fee = max(1, int(round(gross_amount * STANDARD_FEE_RATE)))
    else:
        fee = 0

    tax_raw = _pick_first(raw, "tax", "trans_tax", default=None)
    if tax_raw is not None:
        tax = _to_int(tax_raw)
    elif source_api == "FILLED_HISTORY" and action == "SELL" and gross_amount > 0:
        tax_rate = STANDARD_ETF_TAX_RATE if stock_no.startswith("00") else STANDARD_STOCK_TAX_RATE
        tax = int(round(gross_amount * tax_rate))
    else:
        tax = 0

    net_raw = _pick_first(raw, "net_amount", "net_amt", "settle_amt", default=None)
    if net_raw is not None and _to_int(net_raw) != 0:
        net_amount = _to_int(net_raw)
        if action == "BUY" and net_amount > 0:
            net_amount = -net_amount
    else:
        net_amount = -(gross_amount + fee) if action == "BUY" else (gross_amount - fee - tax)

    return {
        "trade_date": trade_date,
        "settlement_date": settlement_date,
        "source_api": source_api,
        "account_no": account_no,
        "order_no": order_no,
        "stock_no": stock_no,
        "stock_name": stock_name,
        "order_type": order_type,
        "action": action,
        "filled_qty": filled_qty,
        "filled_price": filled_price,
        "gross_amount": gross_amount,
        "fee": fee,
        "tax": tax,
        "net_amount": net_amount,
        "raw_json": json.dumps(normalize_sdk_obj(raw), ensure_ascii=False, default=str),
        "synced_at": now_iso,
    }


def merge_statement_and_fills(
    statement_rows: list[dict[str, Any]],
    fill_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Cross-compare `STATEMENT` rows with `FILLED_HISTORY` rows; supplement missing trades."""
    merged = list(statement_rows)
    exact_keys: set[str] = set()
    loose_keys: set[tuple[str, str, str, int, float]] = set()
    statement_order_keys: set[tuple[str, str, str, str]] = set()

    for r in statement_rows:
        exact_keys.add(get_unique_key_for_tab(STATEMENT_SHEET_NAME, r))
        t_date = str(r.get("trade_date", ""))
        ord_no = clean_leading_zero_code(r.get("order_no", ""))
        stk_no = clean_leading_zero_code(r.get("stock_no", ""))
        act = str(r.get("action", "")).upper()
        if ord_no:
            statement_order_keys.add((t_date, ord_no, stk_no, act))
        loose_keys.add(
            (
                t_date,
                stk_no,
                act,
                _to_int(r.get("filled_qty", 0)),
                round(_to_float(r.get("filled_price", 0.0)), 4),
            )
        )

    supplemented = 0
    for f in fill_rows:
        ukey = get_unique_key_for_tab(STATEMENT_SHEET_NAME, f)
        t_date = str(f.get("trade_date", ""))
        ord_no = clean_leading_zero_code(f.get("order_no", ""))
        stk_no = clean_leading_zero_code(f.get("stock_no", ""))
        act = str(f.get("action", "")).upper()
        lkey = (
            t_date,
            stk_no,
            act,
            _to_int(f.get("filled_qty", 0)),
            round(_to_float(f.get("filled_price", 0.0)), 4),
        )
        if (
            ukey in exact_keys
            or lkey in loose_keys
            or (ord_no and (t_date, ord_no, stk_no, act) in statement_order_keys)
        ):
            continue
        exact_keys.add(ukey)
        loose_keys.add(lkey)
        merged.append(f)
        supplemented += 1

    return merged, supplemented


def normalize_settlement_or_pnl_record(
    raw: Mapping[str, Any],
    *,
    record_type: str,
    synced_at: str | None = None,
) -> dict[str, Any]:
    """Normalize a settlement or realized PnL record into `03_Settlement_And_PnL` schema."""
    now_iso = synced_at or _now_iso_in_taipei()
    rec_dt = extract_record_date(raw)
    record_date = rec_dt.isoformat() if rec_dt else (
        format_iso_date(_pick_first(raw, "record_date", "s_date", "t_date", "settlement_date", "settle_date", "date"))
        or _today_in_taipei().isoformat()
    )
    stock_no = clean_leading_zero_code(_pick_first(raw, "stock_no", "symbol", "stock_id", "code", default=""))
    stock_name = str(_pick_first(raw, "stock_name", "symbol_name", "sname", "name", default="")).strip()
    if stock_name and not stock_no and stock_name == str(raw.get("name", "")).strip():
        stock_name = ""
    qty = _to_int(_pick_first(raw, "qty", "closed_quantity", "quantity", "filled_qty", "shares", default=0))
    buy_detail = raw.get("buy_detail") if isinstance(raw.get("buy_detail"), Mapping) else {}
    sell_detail = raw.get("sell_detail") if isinstance(raw.get("sell_detail"), Mapping) else {}
    buy_price = round(
        _to_float(
            _pick_first(raw, "buy_price", "cost_price", "avg_price", default=None)
            or _pick_first(buy_detail, "filled_price", "price", default=0.0)
        ),
        4,
    )
    if buy_price <= 0 and qty > 0 and _to_float(raw.get("cost"), 0.0) > 0:
        buy_price = round(_to_float(raw.get("cost")) / qty, 2)
    sell_price = round(
        _to_float(
            _pick_first(raw, "sell_price", "filled_price", "deal_price", "price", default=None)
            or _pick_first(sell_detail, "filled_price", "price", default=0.0)
        ),
        4,
    )
    net_amount = _to_int(
        _pick_first(raw, "net_amount", "income", "settle_amount", "net_amt", "amount", default=0)
    )
    realized_pnl = _to_int(_pick_first(raw, "realized_pnl", "profit_loss", "pnl", "profit", default=0))
    realized_return_pct = round(
        _to_float(_pick_first(raw, "realized_return_pct", "profit_loss_rate", "return_pct", "profit_rate", default=0.0)),
        2,
    )

    return {
        "record_date": record_date,
        "record_type": record_type,
        "stock_no": stock_no,
        "stock_name": stock_name,
        "qty": qty,
        "buy_price": buy_price,
        "sell_price": sell_price,
        "net_amount": net_amount,
        "realized_pnl": realized_pnl,
        "realized_return_pct": realized_return_pct,
        "raw_json": json.dumps(normalize_sdk_obj(raw), ensure_ascii=False, default=str),
        "synced_at": now_iso,
    }


def compute_weighted_avg_cost_from_statements(
    statements: list[dict[str, Any]],
) -> dict[str, float]:
    """Compute weighted average buy cost per `stock_no` from historical `01_Account_Statement` records."""
    sorted_rows = sorted(
        statements,
        key=lambda r: (str(r.get("trade_date", "")), str(r.get("order_no", ""))),
    )
    # Track both running position cost and cumulative BUY-only fallback
    pos_qty: dict[str, int] = {}
    pos_cost: dict[str, float] = {}
    buy_qty_total: dict[str, int] = {}
    buy_cost_total: dict[str, float] = {}

    for r in sorted_rows:
        stock_no = clean_leading_zero_code(r.get("stock_no", ""))
        if not stock_no:
            continue
        action = str(r.get("action", "")).upper()
        qty = _to_int(r.get("filled_qty", 0))
        price = _to_float(r.get("filled_price", 0.0))
        if qty <= 0 or price <= 0:
            continue

        if action == "BUY":
            pos_qty[stock_no] = pos_qty.get(stock_no, 0) + qty
            pos_cost[stock_no] = pos_cost.get(stock_no, 0.0) + (qty * price)
            buy_qty_total[stock_no] = buy_qty_total.get(stock_no, 0) + qty
            buy_cost_total[stock_no] = buy_cost_total.get(stock_no, 0.0) + (qty * price)
        elif action == "SELL":
            cur_q = pos_qty.get(stock_no, 0)
            if cur_q > 0:
                avg_p = pos_cost[stock_no] / cur_q
                rem_q = max(0, cur_q - qty)
                pos_qty[stock_no] = rem_q
                pos_cost[stock_no] = rem_q * avg_p

    result: dict[str, float] = {}
    all_stocks = set(buy_qty_total.keys()) | set(pos_qty.keys())
    for stock_no in all_stocks:
        if pos_qty.get(stock_no, 0) > 0:
            result[stock_no] = round(pos_cost[stock_no] / pos_qty[stock_no], 2)
        elif buy_qty_total.get(stock_no, 0) > 0:
            result[stock_no] = round(buy_cost_total[stock_no] / buy_qty_total[stock_no], 2)
    return result


# --------------------------------------------------------------------------- #
# Section 4.1: Chunked Historical Backfill (`backfill-history`)
# --------------------------------------------------------------------------- #
def backfill_history(
    *,
    client: TaishinClient,
    sheet_mgr: TaishinSheetManager | None,
    from_date: date | str = DEFAULT_BACKFILL_FROM_DATE,
    to_date: date | str | None = None,
    chunk_days: int = DEFAULT_BACKFILL_CHUNK_DAYS,
    sleep_seconds: float = BACKFILL_CHUNK_SLEEP_SECONDS,
    dry_run: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Fetch all historical statements, fills, settlements, and realized PnL in 30-day chunks."""
    end_dt = parse_flexible_date(to_date) if to_date else _today_in_taipei()
    start_dt = parse_flexible_date(from_date)
    if start_dt is None or end_dt is None:
        raise ValueError(f"Invalid backfill date range: {from_date!r} ~ {to_date!r}")

    chunks = iter_date_chunks(start_dt, end_dt, chunk_days=chunk_days)
    # Guardrail 4: Only 1 sdk.login() across the entire process
    client.ensure_logged_in()
    account_no = client.get_account_no_str()
    now_iso = _now_iso_in_taipei()

    all_statement_rows: list[dict[str, Any]] = []
    all_settlement_rows: list[dict[str, Any]] = []
    chunk_summaries: list[dict[str, Any]] = []

    for idx, (c_start, c_end) in enumerate(chunks):
        raw_stmt = client.fetch_account_statement(c_start, c_end)
        raw_fills = client.fetch_filled_history(c_start, c_end)
        raw_fill_details = client.fetch_filled_history_detail(c_start, c_end)
        raw_pnl = client.fetch_realized_profit_and_losses(c_start, c_end)
        raw_hist_settle = client.fetch_history_settlement(c_start, c_end)

        stmt_rows = [
            normalize_statement_record(
                r,
                source_api="STATEMENT",
                default_account_no=account_no,
                synced_at=now_iso,
            )
            for r in raw_stmt
        ]
        fill_rows = [
            normalize_statement_record(
                r,
                source_api="FILLED_HISTORY",
                default_account_no=account_no,
                synced_at=now_iso,
            )
            for r in [*raw_fills, *raw_fill_details]
        ]
        merged_stmt, supp_count = merge_statement_and_fills(stmt_rows, fill_rows)
        all_statement_rows.extend(merged_stmt)

        pnl_rows = [
            normalize_settlement_or_pnl_record(r, record_type="REALIZED_PNL", synced_at=now_iso)
            for r in raw_pnl
        ]
        settle_rows = [
            normalize_settlement_or_pnl_record(r, record_type="HISTORY_SETTLEMENT", synced_at=now_iso)
            for r in raw_hist_settle
        ]
        all_settlement_rows.extend(pnl_rows)
        all_settlement_rows.extend(settle_rows)

        summary = {
            "chunk_start": c_start.isoformat(),
            "chunk_end": c_end.isoformat(),
            "statement_fetched": len(stmt_rows),
            "fill_supplemented": supp_count,
            "pnl_and_settlement_fetched": len(pnl_rows) + len(settle_rows),
        }
        chunk_summaries.append(summary)
        print(
            f"[backfill] 區間 {c_start.isoformat()} ~ {c_end.isoformat()}："
            f"對帳單 {len(stmt_rows)} 筆、成交明細補遺 {supp_count} 筆、"
            f"已實現損益/交割 {len(pnl_rows) + len(settle_rows)} 筆"
        )

        if idx < len(chunks) - 1 and sleep_seconds > 0:
            sleep_fn(sleep_seconds)

    added_statements = 0
    added_settlements = 0
    if not dry_run and sheet_mgr is not None:
        added_statements = sheet_mgr.append_deduplicated_rows(
            STATEMENT_SHEET_NAME,
            all_statement_rows,
            sort_key="trade_date",
        )
        added_settlements = sheet_mgr.append_deduplicated_rows(
            SETTLEMENT_SHEET_NAME,
            all_settlement_rows,
            sort_key="record_date",
        )
        print(
            f"[backfill] 寫入完成：01_Account_Statement 新增 {added_statements} 筆、"
            f"03_Settlement_And_PnL 新增 {added_settlements} 筆。"
        )
    else:
        print(
            f"[backfill][DRY-RUN] 共擷取對帳單 {len(all_statement_rows)} 筆、"
            f"交割與已實現損益 {len(all_settlement_rows)} 筆（未寫入 Google Sheet）。"
        )

    return {
        "chunks_count": len(chunks),
        "login_count": client.login_count,
        "fetched_statements": len(all_statement_rows),
        "fetched_settlements": len(all_settlement_rows),
        "added_statements": added_statements,
        "added_settlements": added_settlements,
        "chunks": chunk_summaries,
    }


# --------------------------------------------------------------------------- #
# Section 4.2: Daily Accounting Sync & AI Holdings Diagnosis (`sync-daily`)
# --------------------------------------------------------------------------- #
def _compute_wilder_rsi14(closes: pd.Series) -> float:
    """Compute Wilder's EMA RSI(14), aligned with `finmind_stock_scanner.add_momentum_indicators`."""
    s = pd.to_numeric(closes, errors="coerce").dropna()
    if len(s) < 2:
        return 50.0
    delta = s.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / 14.0, min_periods=1, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / 14.0, min_periods=1, adjust=False).mean()
    last_gain = float(avg_gain.iloc[-1])
    last_loss = float(avg_loss.iloc[-1])
    if pd.isna(last_gain) or pd.isna(last_loss):
        return 50.0
    if last_loss == 0.0:
        return 100.0 if last_gain > 0.0 else 50.0
    rs = last_gain / last_loss
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return float(min(100.0, max(0.0, rsi)))


def load_local_technical_context(
    reports_dir: Path | None = None,
    as_of: date | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Load per-stock MA3/17/45/117/189, microstructure (ATR14, 60d POC, RSI14, bias), and market regime."""
    root = reports_dir or Path(os.getenv("FINMIND_REPORTS_DIR") or "finmind_reports")
    daily_dir = root / "daily"
    if not daily_dir.is_dir():
        return {}, {"light": "🟡黃燈", "summary": "無本地大盤紅綠燈快取"}

    target_iso = (as_of or _today_in_taipei()).isoformat()
    prices_path = daily_dir / f"{target_iso}_prices.csv"
    if not prices_path.is_file():
        candidates = sorted(daily_dir.glob("*_prices.csv"))
        prices_path = candidates[-1] if candidates else prices_path

    regime_path = daily_dir / f"{target_iso}_market_regime.json"
    if not regime_path.is_file():
        r_candidates = sorted(daily_dir.glob("*_market_regime.json"))
        regime_path = r_candidates[-1] if r_candidates else regime_path

    market_regime: dict[str, Any] = {"light": "🟡黃燈", "summary": "無本地大盤紅綠燈快取"}
    if regime_path.is_file():
        try:
            loaded_regime = json.loads(regime_path.read_text(encoding="utf-8"))
            if isinstance(loaded_regime, dict):
                market_regime = loaded_regime
                if isinstance(market_regime.get("summary"), str) and "💳 大盤融資 " in market_regime["summary"]:
                    market_regime["summary"] = market_regime["summary"].replace("💳 大盤融資 ", "💳 上市櫃總融資 ")
        except Exception:  # noqa: BLE001
            pass

    if not market_regime.get("regime_quota"):
        try:
            try:
                from taishin.macro_context import RegimeRouter
            except ImportError:
                from macro_context import RegimeRouter  # type: ignore[no-redef]

            live_dual = RegimeRouter.fetch_live_dual_regime(as_of_date=target_iso)
            if isinstance(live_dual, Mapping) and live_dual.get("quota"):
                quota = dict(live_dual["quota"])
                market_regime["regime_quota"] = quota
                for k in ("taiex", "otc", "futures"):
                    if k in live_dual and k not in market_regime:
                        market_regime[k] = live_dual[k]
                tag = str(quota.get("regime_summary_tag") or "").strip()
                fut = live_dual.get("futures") if isinstance(live_dual.get("futures"), Mapping) else {}
                fut_txt = ""
                if fut and (fut.get("foreign_total_net_short") or fut.get("foreign_net_short_change")):
                    fut_txt = (
                        f"｜外資台指期淨空單 {fut.get('foreign_total_net_short', 0):,.0f} 口 "
                        f"(單日 {fut.get('foreign_net_short_change', 0):+,.0f} 口)"
                    )
                if tag:
                    cur_sum = str(market_regime.get("summary") or "")
                    if cur_sum in ("", "無本地大盤紅綠燈快取"):
                        market_regime["summary"] = f"{tag}{fut_txt}"
                    elif tag not in cur_sum:
                        market_regime["summary"] = f"{cur_sum}｜🧭 雙核心路由：{tag}{fut_txt}"
        except Exception as reg_err:  # noqa: BLE001
            logger.debug("Dual-index RegimeRouter fallback skipped: %s", reg_err)

    tech_map: dict[str, dict[str, Any]] = {}
    if prices_path.is_file():
        try:
            df = pd.read_csv(prices_path, dtype={"stock_id": str})
            if not df.empty and "stock_id" in df.columns and "close" in df.columns:
                df["stock_id"] = df["stock_id"].astype(str).str.strip()
                df["close"] = pd.to_numeric(df["close"], errors="coerce")
                high_col = "max" if "max" in df.columns else ("high" if "high" in df.columns else None)
                low_col = "min" if "min" in df.columns else ("low" if "low" in df.columns else None)
                vol_col = (
                    "Trading_Volume"
                    if "Trading_Volume" in df.columns
                    else ("volume" if "volume" in df.columns else None)
                )
                if high_col:
                    df[high_col] = pd.to_numeric(df[high_col], errors="coerce")
                if low_col:
                    df[low_col] = pd.to_numeric(df[low_col], errors="coerce")
                if vol_col:
                    df[vol_col] = pd.to_numeric(df[vol_col], errors="coerce")

                daily_ret_map: dict[str, float] = {}
                for sid, group in df.groupby("stock_id"):
                    g = group.sort_values("date").dropna(subset=["close"])
                    if g.empty:
                        continue
                    closes = g["close"]
                    latest_close = float(closes.iloc[-1])
                    prev_close = float(closes.iloc[-2]) if len(closes) >= 2 else latest_close
                    daily_ret = ((latest_close - prev_close) / prev_close * 100.0) if prev_close > 0 else 0.0
                    daily_ret_map[str(sid)] = daily_ret

                    def _resolve_latest_ma(col_name: str, window: int) -> float:
                        if col_name in g.columns:
                            s_ma = pd.to_numeric(g[col_name], errors="coerce").dropna()
                            if not s_ma.empty and float(s_ma.iloc[-1]) > 0:
                                return round(float(s_ma.iloc[-1]), 2)
                        return round(float(closes.tail(window).mean()), 2)

                    ma3 = _resolve_latest_ma("MA3", 3)
                    ma17 = _resolve_latest_ma("MA17", 17)
                    ma45 = _resolve_latest_ma("MA45", 45)
                    ma117 = _resolve_latest_ma("MA117", 117)
                    ma189 = _resolve_latest_ma("MA189", 189)

                    ma17_series = closes.rolling(window=17, min_periods=1).mean()
                    ma17_prev5 = float(ma17_series.iloc[-6]) if len(ma17_series) >= 6 else float(ma17_series.iloc[0])
                    ma17_slope5 = round(((ma17 - ma17_prev5) / ma17_prev5 * 100.0), 2) if ma17_prev5 > 0 else 0.0

                    bias_17 = round(((latest_close - ma17) / ma17 * 100.0), 2) if ma17 > 0 else 0.0
                    bias_189 = round(((latest_close - ma189) / ma189 * 100.0), 2) if ma189 > 0 else 0.0

                    highs = g[high_col].fillna(closes) if high_col else closes
                    lows = g[low_col].fillna(closes) if low_col else closes
                    prev_high = round(float(highs.iloc[-1]), 2)
                    prev_low = round(float(lows.iloc[-1]), 2)
                    prev_open = round(float(g["open"].iloc[-1]), 2) if "open" in g.columns and pd.notna(g["open"].iloc[-1]) else prev_close

                    vol_ratio = 1.0
                    if vol_col and g[vol_col].notna().any():
                        v_series = g[vol_col].fillna(0.0)
                        v_last = float(v_series.iloc[-1])
                        v_ma20 = float(v_series.tail(20).mean())
                        if v_ma20 > 0:
                            vol_ratio = round(v_last / v_ma20, 2)
                    rng_last = prev_high - prev_low
                    upper_last = prev_high - max(prev_open, latest_close)
                    body_pct_last = ((latest_close - prev_open) / prev_open * 100.0) if prev_open > 0 else 0.0
                    is_long_black_last = body_pct_last <= -2.0 and rng_last > 0 and abs(latest_close - prev_open) >= rng_last * 0.65
                    is_upper_shadow_last = rng_last > 0 and upper_last >= rng_last * 0.42 and upper_last > (min(prev_open, latest_close) - prev_low) * 1.3
                    is_climax_sell_bar = bool(vol_ratio >= 2.0 and (is_long_black_last or is_upper_shadow_last))

                    # ATR(14) calculation
                    prev_closes = closes.shift(1).fillna(closes)
                    tr1 = (highs - lows).abs()
                    tr2 = (highs - prev_closes).abs()
                    tr3 = (lows - prev_closes).abs()
                    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
                    atr14 = round(float(tr.tail(14).mean()), 2) if not tr.empty else round(latest_close * 0.025, 2)

                    # 60-day Volume POC (weighted average price of top-5 highest volume bars in last 60 days)
                    vol_poc_60d = round(latest_close, 2)
                    if vol_col:
                        g60 = g.tail(60).copy()
                        g60_valid = g60[g60[vol_col] > 0]
                        if not g60_valid.empty:
                            top_vol = g60_valid.nlargest(min(5, len(g60_valid)), vol_col)
                            v_sum = float(top_vol[vol_col].sum())
                            if v_sum > 0:
                                vol_poc_60d = round(
                                    float((top_vol["close"] * top_vol[vol_col]).sum() / v_sum),
                                    2,
                                )

                    # RSI(14) calculation (Wilder EMA, aligned with finmind_stock_scanner.add_momentum_indicators)
                    rsi_14 = _compute_wilder_rsi14(closes)

                    # Recent 10 trading-day bars for deterministic rolling battle log close-fact reconstruction
                    recent_bars_by_date: dict[str, dict[str, float]] = {}
                    if "date" in g.columns:
                        g_ma17 = (
                            pd.to_numeric(g["MA17"], errors="coerce").fillna(closes.rolling(window=17, min_periods=1).mean())
                            if "MA17" in g.columns
                            else closes.rolling(window=17, min_periods=1).mean()
                        )
                        g_ma45 = (
                            pd.to_numeric(g["MA45"], errors="coerce").fillna(closes.rolling(window=45, min_periods=1).mean())
                            if "MA45" in g.columns
                            else closes.rolling(window=45, min_periods=1).mean()
                        )
                        g_ma117 = (
                            pd.to_numeric(g["MA117"], errors="coerce").fillna(closes.rolling(window=117, min_periods=1).mean())
                            if "MA117" in g.columns
                            else closes.rolling(window=117, min_periods=1).mean()
                        )
                        g_ma189 = (
                            pd.to_numeric(g["MA189"], errors="coerce").fillna(closes.rolling(window=189, min_periods=1).mean())
                            if "MA189" in g.columns
                            else closes.rolling(window=189, min_periods=1).mean()
                        )
                        g_pct = (closes.pct_change() * 100.0).fillna(0.0)
                        for idx_bar in g.tail(10).index:
                            d_raw = str(g.loc[idx_bar, "date"]).strip()[:10]
                            if not d_raw:
                                continue
                            recent_bars_by_date[d_raw] = {
                                "close": round(float(closes.loc[idx_bar]), 2),
                                "pct_chg": round(float(g_pct.loc[idx_bar]), 2),
                                "ma17": round(float(g_ma17.loc[idx_bar]), 2),
                                "ma45": round(float(g_ma45.loc[idx_bar]), 2),
                                "ma117": round(float(g_ma117.loc[idx_bar]), 2),
                                "ma189": round(float(g_ma189.loc[idx_bar]), 2),
                            }

                    tech_map[str(sid)] = {
                        "close": round(latest_close, 2),
                        "ma3": ma3,
                        "ma17": ma17,
                        "ma45": ma45,
                        "ma117": ma117,
                        "ma189": ma189,
                        "bias_ma17_pct": bias_17,
                        "bias_ma189_pct": bias_189,
                        "prev_high": prev_high,
                        "prev_low": prev_low,
                        "atr14": atr14,
                        "vol_poc_60d": vol_poc_60d,
                        "rsi_14": round(float(rsi_14), 1),
                        "daily_return_pct": round(daily_ret, 2),
                        "daily_return_pr": 50.0,
                        "ma17_slope5_pct": ma17_slope5,
                        "vol_ratio": vol_ratio,
                        "is_climax_sell_bar": is_climax_sell_bar,
                        "latest_bar_date": str(g["date"].iloc[-1]).strip()[:10] if "date" in g.columns else "",
                        "recent_bars_by_date": recent_bars_by_date,
                    }

                # Compute market-wide daily return percentile & Phase 3 Sector Breadth / Disposition Risk
                if len(daily_ret_map) >= 2:
                    s_rets = pd.Series(daily_ret_map)
                    ranks = (s_rets.rank(pct=True) * 100.0).round(0)
                    for sid, pr_val in ranks.items():
                        if sid in tech_map and not pd.isna(pr_val):
                            tech_map[sid]["daily_return_pr"] = float(pr_val)

                try:
                    try:
                        from quant.finmind_stock_scanner import (
                            build_market_daily_trend_block,
                            evaluate_disposition_risk,
                        )
                        from quant.taxonomy_service import TaxonomyService, build_sector_metrics_from_prices
                    except ImportError:
                        from finmind_stock_scanner import (  # type: ignore[no-redef]
                            build_market_daily_trend_block,
                            evaluate_disposition_risk,
                        )
                        from taxonomy_service import (  # type: ignore[no-redef]
                            TaxonomyService,
                            build_sector_metrics_from_prices,
                        )

                    bench_id = str(market_regime.get("benchmark") or "TAIEX").strip()
                    if bench_id in ("", "加權指數"):
                        bench_id = "TAIEX"
                    bench_tech = tech_map.get(bench_id) or {}
                    bench_ma189 = _to_float(bench_tech.get("ma189"), 0.0)
                    prev_reg_ma189 = _to_float(market_regime.get("MA189"), 0.0)
                    if bench_ma189 > 0 and (
                        market_regime.get("MA189") is None
                        or "189MA 資料不足" in str(market_regime.get("summary") or "")
                        or abs(prev_reg_ma189 - bench_ma189) >= 1.0
                    ):
                        market_regime["MA189"] = round(bench_ma189, 2)
                        cur_sum = str(market_regime.get("summary") or "")
                        if "189MA 資料不足" in cur_sum:
                            market_regime["summary"] = cur_sum.replace("189MA 資料不足", f"189MA {bench_ma189:,.2f}")
                        elif "189MA " in cur_sum:
                            market_regime["summary"] = re.sub(
                                r"189MA\s+[0-9,]+(?:\.[0-9]+)?",
                                f"189MA {bench_ma189:,.2f}",
                                cur_sum,
                                count=1,
                            )
                    trend_10d = build_market_daily_trend_block(
                        df,
                        benchmark_id=bench_id,
                        margin_history_path=root / ".state" / "market_margin_history.json",
                        days=10,
                        futures_info=market_regime.get("futures_oi_info"),
                    )
                    if trend_10d and "無本地大盤" not in trend_10d and "未包含大盤" not in trend_10d:
                        market_regime["daily_trend_block_10d"] = trend_10d
                        market_regime["daily_trend_block_5d"] = trend_10d

                    tax_svc = TaxonomyService()
                    tax_records = tax_svc.load()
                    sec_metrics = build_sector_metrics_from_prices(df)
                    for sid, t_entry in tech_map.items():
                        sub_df = df.loc[df["stock_id"] == sid]
                        t_entry["disposition_tag"] = evaluate_disposition_risk(sub_df)
                        t_rec = tax_records.get(sid) or {}
                        sub_ind = str(t_rec.get("sub_industry") or "").strip()
                        if sub_ind and sec_metrics:
                            b_info = tax_svc.compute_sector_breadth(sub_ind, sec_metrics, target_stock_id=sid)
                            t_entry["sector_breadth_pct"] = b_info.get("breadth_pct")
                            t_entry["sector_member_count"] = b_info.get("member_count", 0)
                            if b_info.get("return_percentile") is not None:
                                t_entry["sector_return_pr"] = b_info.get("return_percentile")
                except Exception as sub_err:  # noqa: BLE001
                    logger.debug("Optional sector breadth / disposition enrichment skipped: %s", sub_err)
        except Exception as err:  # noqa: BLE001
            logger.warning("Failed to read local prices.csv for technical enrichment: %s", err)

    return tech_map, market_regime


def load_public_watchlist_cache(stock_ids: set[str]) -> dict[str, dict[str, str]]:
    """Read `ai_summary_json` and `war_room_url` from public `GSHEET_SPREADSHEET_ID` (`00_Watchlist_Master`) read-only."""
    if not stock_ids:
        return {}
    public_sheet_id = (os.getenv("GSHEET_SPREADSHEET_ID") or "").strip()
    creds_path = (os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or "certs/sheetbot.json").strip()
    if creds_path and Path(creds_path).is_file():
        pass
    elif Path("certs/sheetbot.json").is_file():
        creds_path = "certs/sheetbot.json"
    elif Path("sheetbot.json").is_file():
        creds_path = "sheetbot.json"
    if not public_sheet_id or not Path(creds_path).is_file():
        return {}
    try:
        gc = gspread.service_account(filename=creds_path)
        sp = gc.open_by_key(public_sheet_id)
        ws = sp.worksheet("00_Watchlist_Master")
        rows = ws.get_all_values()
        if not rows or len(rows) < 2:
            return {}
        headers = [str(h).strip() for h in rows[0]]
        result: dict[str, dict[str, str]] = {}
        for r in rows[1:]:
            padded = list(r) + [""] * max(0, len(headers) - len(r))
            rec = {headers[i]: padded[i] for i in range(len(headers)) if headers[i]}
            sid = clean_leading_zero_code(rec.get("stock_id", ""))
            if sid in stock_ids:
                result[sid] = {
                    "stock_name": str(rec.get("stock_name", "")).strip(),
                    "ai_summary_json": str(rec.get("ai_summary_json", "")).strip(),
                    "war_room_url": str(rec.get("war_room_url", "")).strip(),
                }
        return result
    except Exception as err:  # noqa: BLE001
        logger.warning("Failed to read public 00_Watchlist_Master cache: %s", err)
        return {}


def load_public_deep_fundamental_context(
    stock_ids: set[str],
    *,
    tech_map: Mapping[str, Mapping[str, Any]] | None = None,
    prices_by_sid: Mapping[str, float] | None = None,
    reports_dir: Path | None = None,
    as_of: date | None = None,
) -> dict[str, dict[str, Any]]:
    """Assemble full institutional arsenal for tracked holdings in Morning Brief:
    1. Quarterly & Monthly fundamentals (`05_AI_Metrics_Wide`, `01_Monthly_Revenue`, `03_Balance_Sheet`, `06_Dividend_Policy`, `07_Chip_Summary`, `08_Stock_Taxonomy`)
    2. Phase 2 Forward Valuation & Margin Semantics (`FundamentalAnalyzer.compute_fundamental_features`: Implied Core Forward EPS, Forward PE, Sector PE Ratio, QTD Run-Rate, Margin Trend Tag)
    3. Phase 3 Chip Microstructure (`evaluate_weekly_tdcc_anchor` 400/1000-lot major holders, `classify_daily_margin_efficiency`, mandatory covering calendar)
    4. Recent Stock News + Price Action Reaction (`_fetch_yahoo_stock_rss` + `align_news_with_price_action`)
    """
    clean_ids = {clean_leading_zero_code(s) for s in stock_ids if clean_leading_zero_code(s)}
    if not clean_ids:
        return {}

    today = as_of or _today_in_taipei()
    root = reports_dir or Path(os.getenv("FINMIND_REPORTS_DIR") or "finmind_reports")
    daily_dir = root / "daily"
    result: dict[str, dict[str, Any]] = {sid: {} for sid in clean_ids}

    def _opt_float(val: Any) -> float | None:
        if val in ("", None, "N/A", "nan", "NaN"):
            return None
        try:
            num = float(str(val).replace(",", "").strip())
            return None if pd.isna(num) else num
        except (TypeError, ValueError):
            return None

    try:
        try:
            from quant.fundamental_cache import (
                FundamentalCacheManager,
                should_bypass_quarterly_cache,
                should_bypass_revenue_cache,
            )
            from quant.fundamental_analyzer import FundamentalAnalyzer
            from quant.finmind_stock_scanner import (
                MARGIN_CALENDAR_NOTE,
                align_news_with_price_action,
                build_strategic_tech_and_chip_package,
                classify_daily_margin_efficiency,
                compensate_ex_dividend_gaps,
                evaluate_weekly_tdcc_anchor,
                extract_ex_dividend_dates,
                fetch_or_cache_tdcc_holding,
                is_mandatory_margin_covering_window,
            )
            from quant.taxonomy_service import TaxonomyService
        except ImportError:
            from fundamental_cache import (  # type: ignore[no-redef]
                FundamentalCacheManager,
                should_bypass_quarterly_cache,
                should_bypass_revenue_cache,
            )
            from fundamental_analyzer import FundamentalAnalyzer  # type: ignore[no-redef]
            from finmind_stock_scanner import (  # type: ignore[no-redef]
                MARGIN_CALENDAR_NOTE,
                align_news_with_price_action,
                build_strategic_tech_and_chip_package,
                classify_daily_margin_efficiency,
                compensate_ex_dividend_gaps,
                evaluate_weekly_tdcc_anchor,
                extract_ex_dividend_dates,
                fetch_or_cache_tdcc_holding,
                is_mandatory_margin_covering_window,
            )
            from taxonomy_service import TaxonomyService  # type: ignore[no-redef]

        cache = FundamentalCacheManager()
        cache.enable_batch_mode()
        analyzer = FundamentalAnalyzer(cache, reports_dir=root)
        tax_svc = TaxonomyService()
        tax_map = tax_svc.load()

        # Precompute cross-sectional PE map across universe for accurate Sector Median PE
        close_lookup = {
            sid: float(info.get("close") or 0.0)
            for sid, info in (tech_map or {}).items()
            if float(info.get("close") or 0.0) > 0
        }
        if not close_lookup and prices_by_sid:
            close_lookup = {
                clean_leading_zero_code(sid): float(px)
                for sid, px in prices_by_sid.items()
                if clean_leading_zero_code(sid) and _to_float(px, 0.0) > 0
            }
        sector_pe_lookup = analyzer.compute_cross_sectional_pe_map(close_lookup) if close_lookup else {}

        # Load local prices.csv once for news reaction, daily margin candle efficiency & 5d strategic support package
        prices_df: pd.DataFrame | None = None
        bench_prices_df: pd.DataFrame | None = None
        if daily_dir.is_dir():
            p_files = sorted(daily_dir.glob("*_prices.csv"))
            if p_files:
                try:
                    prices_df = pd.read_csv(p_files[-1], dtype={"stock_id": str})
                    prices_df["stock_id"] = prices_df["stock_id"].astype(str).str.strip()
                    # Backfill any tracked stock missing from latest prices.csv (e.g. OTC skipped in Stage 1)
                    present_sids = set(prices_df["stock_id"].unique())
                    missing_for_pkg = clean_ids - present_sids
                    if missing_for_pkg and len(p_files) > 1:
                        extra_frames: list[pd.DataFrame] = []
                        for older_p in reversed(p_files[:-1][-5:]):
                            if not missing_for_pkg:
                                break
                            try:
                                odf = pd.read_csv(older_p, dtype={"stock_id": str})
                                if "stock_id" not in odf.columns:
                                    continue
                                odf["stock_id"] = odf["stock_id"].astype(str).str.strip()
                                hit = odf.loc[odf["stock_id"].isin(missing_for_pkg)].copy()
                                if not hit.empty:
                                    extra_frames.append(hit)
                                    missing_for_pkg -= set(hit["stock_id"].unique())
                            except Exception:  # noqa: BLE001
                                continue
                        if extra_frames:
                            prices_df = pd.concat([prices_df, *extra_frames], ignore_index=True)
                    for b_cand in ("TAIEX", "0050"):
                        b_sub = prices_df.loc[prices_df["stock_id"] == b_cand].copy()
                        if not b_sub.empty:
                            bench_prices_df = b_sub
                            break
                except Exception:  # noqa: BLE001
                    prices_df = None

        for sid in clean_ids:
            t_info = (tech_map or {}).get(sid, {})
            close_px = _to_float(t_info.get("close"), 0.0) or _to_float((prices_by_sid or {}).get(sid), 0.0) or None

            wide_df = cache._read_stock_rows(cache._get_worksheet("05_AI_Metrics_Wide"), sid)  # noqa: SLF001
            is_df = cache._read_stock_rows(cache._get_worksheet("02_Income_Statement"), sid)  # noqa: SLF001
            bs_df = cache._read_stock_rows(cache._get_worksheet("03_Balance_Sheet"), sid)  # noqa: SLF001
            rev_df = cache._read_stock_rows(cache._get_worksheet("01_Monthly_Revenue"), sid)  # noqa: SLF001
            div_df = cache._read_stock_rows(cache._get_worksheet("06_Dividend_Policy"), sid)  # noqa: SLF001
            chip_df = cache._read_stock_rows(cache._get_worksheet("07_Chip_Summary"), sid)  # noqa: SLF001

            # Self-healing safety net: sync if a tracked holding is missing OR stale in public cache
            # (0-cost in-memory watermark check when 22:45 sync-memory already kept data fresh).
            cached_qtr = (
                str(wide_df.sort_values("raw_date").iloc[-1].get("year_qtr") or "").strip()
                if not wide_df.empty and "raw_date" in wide_df.columns
                else None
            )
            cached_rev_ym = (
                str(rev_df.sort_values("raw_date").iloc[-1].get("rev_ym") or "").strip()
                if not rev_df.empty and "raw_date" in rev_df.columns
                else None
            )
            is_stale_fin = (not wide_df.empty) and should_bypass_quarterly_cache(cached_qtr, today, stock_id=sid)
            is_stale_rev = (not rev_df.empty) and should_bypass_revenue_cache(cached_rev_ym, today, stock_id=sid)
            if (wide_df.empty or rev_df.empty or is_stale_fin or is_stale_rev) and hasattr(
                cache, "check_and_sync_stock"
            ):
                try:
                    cache.check_and_sync_stock(sid)
                    wide_df = cache._read_stock_rows(cache._get_worksheet("05_AI_Metrics_Wide"), sid)  # noqa: SLF001
                    is_df = cache._read_stock_rows(cache._get_worksheet("02_Income_Statement"), sid)  # noqa: SLF001
                    bs_df = cache._read_stock_rows(cache._get_worksheet("03_Balance_Sheet"), sid)  # noqa: SLF001
                    rev_df = cache._read_stock_rows(cache._get_worksheet("01_Monthly_Revenue"), sid)  # noqa: SLF001
                    div_df = cache._read_stock_rows(cache._get_worksheet("06_Dividend_Policy"), sid)  # noqa: SLF001
                    chip_df = cache._read_stock_rows(cache._get_worksheet("07_Chip_Summary"), sid)  # noqa: SLF001
                except Exception as heal_err:  # noqa: BLE001
                    logger.warning("Self-healing public fundamental sync skipped for %s: %s", sid, heal_err)

            for df_tmp in (wide_df, is_df, bs_df, rev_df, div_df, chip_df):
                if not df_tmp.empty and "raw_date" in df_tmp.columns:
                    df_tmp.sort_values("raw_date", inplace=True)

            # 1. Taxonomy
            t_rec = tax_svc.get_cached(sid) or tax_map.get(sid) or {}
            sub_ind = str(t_rec.get("sub_industry") or "").strip()
            sname = str(t_rec.get("stock_name") or "").strip()
            result[sid]["taxonomy"] = {
                "sector_group": str(t_rec.get("sector_group") or "").strip(),
                "sub_industry": sub_ind,
                "valuation_regime": str(t_rec.get("valuation_regime") or "標準估值").strip(),
                "peers": str(t_rec.get("peers") or "").strip(),
            }

            # 2. Income, Balance, Cashflow & Valuation from Wide + BS + Div
            if not wide_df.empty:
                last_w = wide_df.iloc[-1].to_dict()
                prev_w = wide_df.iloc[-2].to_dict() if len(wide_df) >= 2 else {}
                q_label = str(last_w.get("year_qtr") or "最新季").strip()
                gm = round(_to_float(last_w.get("gross_margin_pct"), 0.0), 2)
                opm = round(_to_float(last_w.get("op_margin_pct"), 0.0), 2)
                eps = round(_to_float(last_w.get("eps"), 0.0), 2)
                ttm_eps = round(_to_float(last_w.get("ttm_eps"), 0.0), 2)
                prev_gm = _to_float(prev_w.get("gross_margin_pct"), gm)
                result[sid]["income"] = {
                    "period": q_label,
                    "eps": eps,
                    "ttm_eps": ttm_eps,
                    "gross_margin_pct": gm,
                    "operating_margin_pct": opm,
                    "gm_qoq_pp": round(gm - prev_gm, 2) if prev_w else 0.0,
                }
                ocf_opt = _opt_float(last_w.get("ocf_亿元"))
                fcf_opt = _opt_float(last_w.get("fcf_亿元"))
                result[sid]["cashflow"] = {
                    "ocf_yi": round(ocf_opt, 2) if ocf_opt is not None else "N/A",
                    "fcf_yi": round(fcf_opt, 2) if fcf_opt is not None else "N/A",
                    "ocf_to_ni_pct": round(_to_float(last_w.get("ocf_to_ni_pct"), 0.0), 1),
                }
                inv_yi: float | str = "N/A"
                if not bs_df.empty:
                    inv_opt = _opt_float(bs_df.iloc[-1].get("inventory"))
                    if inv_opt is not None:
                        inv_yi = (
                            round(inv_opt / 1e8, 2)
                            if abs(inv_opt) >= 1e6
                            else (round(inv_opt / 1e2, 2) if abs(inv_opt) >= 1e2 else round(inv_opt, 2))
                        )
                cl_opt = _opt_float(last_w.get("contract_liab_亿元"))
                result[sid]["balance"] = {
                    "period": q_label,
                    "inventory_yi": inv_yi,
                    "contract_liabilities_yi": round(cl_opt, 2) if cl_opt is not None else "N/A",
                    "dio_days": last_w.get("dio_days", "N/A"),
                    "dso_days": last_w.get("dso_days", "N/A"),
                }

                # Valuation (PE / PB / Yield)
                pe_str = f"{close_px / ttm_eps:.2f}" if (close_px and ttm_eps > 0) else "N/A"
                pb_str = "N/A"
                if close_px and not bs_df.empty:
                    p_eq = _to_float(bs_df.iloc[-1].get("parent_equity"), 0.0)
                    cap_s = _to_float(bs_df.iloc[-1].get("capital_stock"), 0.0)
                    if p_eq > 0 and cap_s > 0:
                        bps = p_eq / (cap_s / 10.0)
                        if bps > 0:
                            pb_str = f"{close_px / bps:.2f}"
                dy_str = "N/A"
                cash_div_val: float | None = None
                if close_px and not div_df.empty:
                    c_div = _to_float(div_df.iloc[-1].get("cash_dividend"), -1.0)
                    if c_div >= 0:
                        dy_str = f"{c_div / close_px * 100.0:.2f}"
                    if c_div > 0:
                        cash_div_val = round(c_div, 4)
                elif not div_df.empty:
                    c_div = _to_float(div_df.iloc[-1].get("cash_dividend"), -1.0)
                    if c_div > 0:
                        cash_div_val = round(c_div, 4)
                result[sid]["valuation"] = {
                    "pe": pe_str,
                    "pb": pb_str,
                    "dividend_yield": dy_str,
                    "cash_dividend": cash_div_val,
                }

            # 3. Monthly Revenue (with fresh MoM calculation from raw revenue to avoid 100x formatting bug)
            if not rev_df.empty:
                last_r = rev_df.iloc[-1]
                ym = str(last_r.get("rev_ym") or "").strip()
                cur_rev_val = _to_float(last_r.get("revenue"), 0.0)
                prev_rev_val = _to_float(rev_df.iloc[-2].get("revenue"), 0.0) if len(rev_df) >= 2 else 0.0
                mom_calc = round((cur_rev_val - prev_rev_val) / prev_rev_val * 100.0, 2) if (cur_rev_val > 0 and prev_rev_val > 0) else None
                yoy_val = round(_to_float(last_r.get("yoy_pct"), 0.0), 2)
                result[sid]["revenue"] = {
                    "rev_ym": ym,
                    "rev_yi": round(cur_rev_val / 1e8, 2) if cur_rev_val > 0 else 0.0,
                    "mom_pct": mom_calc,
                    "yoy_pct": yoy_val,
                }

            # 4. Phase 2 Forward Valuation & Margin Semantics (`compute_fundamental_features`)
            try:
                feat = analyzer.compute_fundamental_features(
                    sid,
                    close=close_px,
                    stock_name=sname,
                    sub_industry=sub_ind,
                    sector_pe_lookup=sector_pe_lookup,
                    wide_df=wide_df,
                    is_df=is_df,
                    rev_df=rev_df,
                    bs_df=bs_df,
                )
                result[sid]["phase2_features"] = {
                    "rev_momentum_line": feat.revenue_momentum.get("summary_line", ""),
                    "qtd_line": feat.revenue_momentum.get("qtd_line", ""),
                    "margin_trend_line": feat.margin_trends.get("summary_line", ""),
                    "forward_val_line": feat.forward_valuation.get("summary_line", ""),
                    "implied_forward_eps": feat.forward_valuation.get("implied_core_forward_eps"),
                    "implied_forward_pe": feat.forward_valuation.get("implied_forward_pe"),
                    "sector_benchmark_pe": feat.forward_valuation.get("sector_benchmark_pe"),
                    "sector_pe_ratio": feat.forward_valuation.get("sector_pe_ratio"),
                    "paid_in_capital_twd": feat.paid_in_capital_twd,
                    "safe_shares": feat.safe_weighted_shares,
                }
            except Exception as f_err:  # noqa: BLE001
                logger.debug("Phase 2 feature computation skipped for %s: %s", sid, f_err)

            # 5. Chip Summary + Phase 3 TDCC Major Holders + Daily Margin Efficiency
            chip_entry: dict[str, Any] = {}
            if not chip_df.empty:
                last_c = chip_df.iloc[-1].to_dict()
                f5 = _to_float(last_c.get("foreign_net_buy_5d_lots"), 0.0)
                it5 = _to_float(last_c.get("trust_net_buy_5d_lots"), 0.0)
                inst5 = _to_float(last_c.get("three_inst_net_5d_lots"), f5 + it5)
                m5_raw = last_c.get("margin_chg_5d_lots", "")
                maint_raw = last_c.get("est_margin_maint_pct", "")
                chip_entry = {
                    "foreign_5d_lots": f"{f5:+.1f}",
                    "trust_5d_lots": f"{it5:+.1f}",
                    "three_inst_5d_lots": f"{inst5:+.1f}",
                    "margin_chg_5d_lots": f"{_to_float(m5_raw):+.0f}" if m5_raw not in ("", None) else "N/A",
                    "est_margin_maint_pct": f"{_to_float(maint_raw):.1f}%" if maint_raw not in ("", None) else "N/A",
                    "chip_quadrant_tag": str(last_c.get("chip_quadrant_tag") or "未分類").strip(),
                }

                # Phase 3: TDCC weekly 400/1000-lot anchor
                paid_cap = float((result[sid].get("phase2_features") or {}).get("paid_in_capital_twd") or 0.0)
                safe_sh = (result[sid].get("phase2_features") or {}).get("safe_shares")
                try:
                    tdcc_df = fetch_or_cache_tdcc_holding(
                        sid,
                        as_of=today,
                        cache_path=root / ".state" / "tdcc_holding_cache.json",
                        loader=getattr(cache, "_finmind", None),
                    )
                    tdcc_info = evaluate_weekly_tdcc_anchor(tdcc_df, paid_cap)
                    if isinstance(tdcc_info, Mapping) and tdcc_info.get("summary"):
                        chip_entry["tdcc_summary"] = str(tdcc_info["summary"])
                except Exception:  # noqa: BLE001
                    pass

                # Phase 3: Daily Margin K-bar Efficiency & Mandatory Covering Calendar
                try:
                    ex_dates = extract_ex_dividend_dates(div_df)
                    if is_mandatory_margin_covering_window(today, ex_dates):
                        chip_entry["calendar_note"] = MARGIN_CALENDAR_NOTE
                except Exception:  # noqa: BLE001
                    pass

                if prices_df is not None and not prices_df.empty:
                    sub_p = prices_df.loc[prices_df["stock_id"] == sid].sort_values("date")
                    if len(sub_p) >= 2:
                        try:
                            lb = sub_p.iloc[-1]
                            b_open = float(lb.get("open", lb.get("close", 0.0)) or 0.0)
                            b_high = float(lb.get("max", lb.get("high", b_open)) or b_open)
                            b_low = float(lb.get("min", lb.get("low", b_open)) or b_open)
                            b_close = float(lb.get("close", 0.0) or 0.0)
                            prev_c = float(sub_p.iloc[-2]["close"])
                            c_10d = float(sub_p.iloc[-11]["close"]) if len(sub_p) >= 11 else float(sub_p.iloc[0]["close"])
                            ret_10d = ((b_close - c_10d) / c_10d * 100.0) if c_10d > 0 else 0.0
                            b_vol = (
                                float(lb.get("Trading_Volume", 0.0) or 0.0) / 1000.0
                                if "Trading_Volume" in lb
                                else float(lb.get("vol_lots", 0.0) or 0.0)
                            )
                            t_hold_pct = (
                                max(0.0, float(last_c.get("trust_net_buy_20d_lots", 0.0) or 0.0) * 1000.0 / float(safe_sh) * 100.0)
                                if (safe_sh and float(safe_sh) > 0)
                                else 0.0
                            )
                            eff = classify_daily_margin_efficiency(
                                open_p=b_open,
                                high_p=b_high,
                                low_p=b_low,
                                close_p=b_close,
                                prev_close_p=max(prev_c, 0.01),
                                volume_lots=b_vol,
                                margin_net_change_lots=float(last_c.get("margin_chg_5d_lots", 0.0) or 0.0) / 5.0,
                                inst_net_buy_lots=inst5 / 5.0,
                                trust_holding_pct=t_hold_pct,
                                trust_3d_net_buy_lots=it5 * 0.6,
                                return_10d_pct=ret_10d,
                            )
                            chip_entry["daily_margin_eff_tag"] = eff.semantic_tag
                        except Exception:  # noqa: BLE001
                            pass
            result[sid]["chip"] = chip_entry

            # 6. 已移除日常個股新聞雜訊，盤前聚焦美股總經、財報與量價籌碼結構
            result[sid]["recent_news"] = []

            # 7. SASD v6.2.3: 5-Day Daily Price/MA/Chip Table + Lower Support POC #1/#2 + Volume Red-K + Institutional VWAP + RS/Beta
            if prices_df is not None and not prices_df.empty:
                try:
                    sub_p_raw = prices_df.loc[prices_df["stock_id"] == sid].copy()
                    if not sub_p_raw.empty:
                        sub_p_tech = sub_p_raw
                        if not div_df.empty:
                            try:
                                sub_p_tech = compensate_ex_dividend_gaps(sub_p_raw, div_df)
                            except Exception:  # noqa: BLE001
                                sub_p_tech = sub_p_raw

                        daily_chip_df = pd.DataFrame()
                        chip_csv_path = root / ".state" / "daily_chips" / f"{sid}.csv"
                        if chip_csv_path.is_file():
                            try:
                                daily_chip_df = pd.read_csv(chip_csv_path, dtype={"date": str})
                            except Exception:  # noqa: BLE001
                                daily_chip_df = pd.DataFrame()
                        elif hasattr(cache, "get_daily_chip_history"):
                            try:
                                daily_chip_df = cache.get_daily_chip_history(sid, 60)
                            except Exception:  # noqa: BLE001
                                daily_chip_df = pd.DataFrame()

                        p2_feat = result[sid].get("phase2_features") or {}
                        paid_cap_v = _opt_float(p2_feat.get("paid_in_capital_twd"))
                        fwd_eps_v = _opt_float(p2_feat.get("implied_forward_eps"))
                        peer_pe_v = _opt_float(p2_feat.get("sector_benchmark_pe"))
                        ann_div_v = _opt_float(div_df.iloc[-1].get("cash_dividend")) if not div_df.empty else None
                        tdcc_for_pkg = None
                        try:
                            tdcc_for_pkg = fetch_or_cache_tdcc_holding(
                                sid,
                                as_of=today,
                                cache_path=root / ".state" / "tdcc_holding_cache.json",
                                loader=getattr(cache, "_finmind", None),
                            )
                        except Exception:  # noqa: BLE001
                            tdcc_for_pkg = None

                        strategic_pkg = build_strategic_tech_and_chip_package(
                            sid,
                            sname or sid,
                            sub_p_tech,
                            daily_chip_df=daily_chip_df,
                            benchmark_prices=bench_prices_df,
                            tdcc_holding_df=tdcc_for_pkg,
                            paid_in_capital_twd=paid_cap_v,
                            forward_eps=fwd_eps_v,
                            peer_median_pe=peer_pe_v,
                            annual_cash_dividend=ann_div_v,
                            selection_mode="trend",
                            table_days=5,
                        )
                        result[sid]["strategic_tech_pkg"] = strategic_pkg
                except Exception as pkg_err:  # noqa: BLE001
                    logger.debug("Strategic 5d tech/chip package skipped for %s: %s", sid, pkg_err)

    except Exception as err:  # noqa: BLE001
        logger.warning("Failed to assemble deep fundamental context: %s", err)

    return result


def _rebound_audit_grade_rank(grade: Any) -> int:
    """Return ordinal rank for a Rebound_Watchlist `Audit_Grade` (-1=rejected, 0=missing, 1..4=valid)."""
    text = str(grade or "").strip().upper()
    if not text:
        return 0
    if any(token in text for token in ("REJECT", "AVOID", "FAIL", "DROP")):
        return -1
    if text == "S" or text.startswith("S_"):
        return 4
    if text == "A" or text.startswith("A_"):
        return 3
    if text == "B" or text.startswith("B_"):
        return 2
    return 1


def _is_ai_selected_rebound_row(row: Mapping[str, Any]) -> bool:
    """Return True only when a `Rebound_Watchlist` row passed AI strategic selection."""
    grade_rank = _rebound_audit_grade_rank(row.get("Audit_Grade"))
    if grade_rank < 0:
        return False
    alloc_w = _to_float(row.get("Allocation_Weight_Pct"), default=0.0)
    return grade_rank > 0 or alloc_w > 0.0


def find_latest_pick_reselection(
    stock_no: str,
    opened_date: str,
    picks_bundle: Mapping[str, Any] | None,
    *,
    source_scan_date: str = "",
) -> dict[str, Any] | None:
    """Check if an already-held stock was re-selected in the latest `AI_Daily_Picks` or `Rebound_Watchlist` scan."""
    if not picks_bundle:
        return None
    sno = clean_leading_zero_code(stock_no)
    if not sno:
        return None
    ref_date = str(source_scan_date or opened_date or "").strip()

    ai_picks = list(picks_bundle.get("ai_daily_picks") or [])
    if ai_picks:
        valid_dates = [str(r.get("scan_date") or "").strip() for r in ai_picks if str(r.get("scan_date") or "").strip()]
        if valid_dates:
            latest_date = max(valid_dates)
            if not ref_date or latest_date > ref_date:
                for row in ai_picks:
                    if str(row.get("scan_date") or "").strip() != latest_date:
                        continue
                    if clean_leading_zero_code(row.get("stock_id") or row.get("stock_no") or "") != sno:
                        continue
                    cat = str(row.get("category") or row.get("pick_category") or "").strip().upper()
                    if cat not in ("TOP_PICK", "WATCHLIST"):
                        continue
                    t1 = str(row.get("Tier1_Entry_Plan") or "").strip()
                    t2 = str(row.get("Tier2_Entry_Plan") or "").strip()
                    t3 = str(row.get("Tier3_Entry_Plan") or "").strip()
                    ideal = str(row.get("Ideal_Buy_Or_Ref") or "").strip()
                    w_pct = row.get("Allocation_Weight_Pct", "")
                    grade = str(row.get("Audit_Grade") or cat).strip()
                    rank = row.get("rank", "")
                    tier_parts = [p for p in (f"T1={t1}" if t1 else "", f"T2={t2}" if t2 else "", f"T3={t3}" if t3 else "") if p]
                    tier_txt = "｜".join(tier_parts) if tier_parts else (ideal or "維持分批低接")
                    w_txt = f"｜建議權重 `{w_pct}%`" if w_pct not in ("", None) else ""
                    return {
                        "scan_date": latest_date,
                        "source_type": f"盤後順勢嚴選 {cat} #{rank}".strip(),
                        "audit_grade": grade,
                        "allocation_weight_pct": w_pct,
                        "tier1_plan": t1,
                        "tier2_plan": t2,
                        "tier3_plan": t3,
                        "ideal_buy_ref": ideal,
                        "summary_line": (
                            f"🔥【昨晚最新 AI 嚴選再度入榜（`{latest_date}` 順勢 {cat} #{rank}｜評級 `{grade}`{w_txt}）】"
                            f"最新支撐與低接參考：{tier_txt}（註：僅供低接加碼支撐參考，原建倉收割目標 TP1/TP2 釘死不變）"
                        ),
                    }

    reb_picks = list(picks_bundle.get("rebound_watchlist") or [])
    if reb_picks:
        r_dates = [str(r.get("scan_date") or "").strip() for r in reb_picks if str(r.get("scan_date") or "").strip()]
        if r_dates:
            latest_r_date = max(r_dates)
            if not ref_date or latest_r_date > ref_date:
                for row in reb_picks:
                    if str(row.get("scan_date") or "").strip() != latest_r_date:
                        continue
                    if clean_leading_zero_code(row.get("stock_id") or row.get("stock_no") or "") != sno:
                        continue
                    if not _is_ai_selected_rebound_row(row):
                        continue
                    t1 = str(row.get("Tier1_Entry_Plan") or "").strip()
                    t2 = str(row.get("Tier2_Entry_Plan") or "").strip()
                    t3 = str(row.get("Tier3_Entry_Plan") or "").strip()
                    ideal = str(row.get("Ideal_Buy_Or_Ref") or "").strip()
                    w_pct = row.get("Allocation_Weight_Pct", "")
                    grade = str(row.get("Audit_Grade") or "REBOUND").strip()
                    tier_parts = [p for p in (f"T1={t1}" if t1 else "", f"T2={t2}" if t2 else "", f"T3={t3}" if t3 else "") if p]
                    tier_txt = "｜".join(tier_parts) if tier_parts else (ideal or f"回踩 {row.get('support_ma', '')} 支撐 {row.get('support_price', '')}")
                    w_txt = f"｜建議權重 `{w_pct}%`" if w_pct not in ("", None) else ""
                    return {
                        "scan_date": latest_r_date,
                        "source_type": "盤後型態A反彈嚴選",
                        "audit_grade": grade,
                        "allocation_weight_pct": w_pct,
                        "tier1_plan": t1,
                        "tier2_plan": t2,
                        "tier3_plan": t3,
                        "ideal_buy_ref": ideal,
                        "summary_line": (
                            f"🔥【昨晚最新 AI 嚴選再度入榜（`{latest_r_date}` 型態A反彈｜評級 `{grade}`{w_txt}）】"
                            f"最新支撐與低接參考：{tier_txt}（註：僅供低接加碼支撐參考，原建倉收割目標 TP1/TP2 釘死不變）"
                        ),
                    }
    return None


def _extract_tranche_weight_pct(plan_text: str, default_weight: int = 0) -> int:
    """Extract tranche weight percentage (e.g. '30%', '50%') from TierX_Entry_Plan text."""
    m = re.search(r"(\d{1,3})\s*%", str(plan_text or ""))
    if m:
        val = int(m.group(1))
        if 1 <= val <= 100:
            return val
    return default_weight


def resolve_dynamic_tranches_from_record(rec: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve v7.0 dynamic playbook & 1~3 entry tranches from a pick or memory record.

    Priority:
      1. Structured `Entry_Tranches` list or `Entry_Tranches_Json` JSON string.
      2. `Execution_Playbook` / `Execution_Tactic` + `Tier1~3_Entry_Plan` text parsing.
      3. Graceful legacy fallback (keeps 3-tier assumption only when no v7.0 clues exist).
    """
    from ai_committee_schemas import PLAYBOOK_LABELS

    pb_raw = str(rec.get("Execution_Playbook") or rec.get("execution_playbook") or "").strip().upper()
    tactic_raw = str(rec.get("Execution_Tactic") or rec.get("execution_tactic") or "").strip().upper()
    playbook = pb_raw if pb_raw in PLAYBOOK_LABELS else (tactic_raw if tactic_raw in PLAYBOOK_LABELS else "")
    if not playbook:
        if tactic_raw in ("STRATEGIC_3TIER_PULLBACK", "STYLE_B_PULLBACK_LIMIT", "PORTFOLIO_SWAP_ONLY"):
            playbook = "THREE_TIER_LADDER"
        elif tactic_raw:
            playbook = tactic_raw

    raw_tranches: list[Any] = []
    if isinstance(rec.get("Entry_Tranches"), list):
        raw_tranches = list(rec["Entry_Tranches"])
    elif isinstance(rec.get("entry_tranches"), list):
        raw_tranches = list(rec["entry_tranches"])
    else:
        raw_json = str(rec.get("Entry_Tranches_Json") or rec.get("entry_tranches_json") or "").strip()
        if raw_json:
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, list):
                    raw_tranches = parsed
            except (json.JSONDecodeError, ValueError):
                raw_tranches = []

    tranches: list[dict[str, Any]] = []
    for idx, tr in enumerate(raw_tranches[:3], start=1):
        if not isinstance(tr, Mapping):
            continue
        px = _to_float(tr.get("limit_price_twd") or tr.get("price"), 0.0)
        wt = _to_int(tr.get("weight_pct"), 0)
        if px <= 0 and wt <= 0:
            continue
        ot = str(tr.get("order_type") or "LIMIT_PULLBACK").strip().upper()
        tr_no = _to_int(tr.get("tranche_no"), idx)
        rat = str(tr.get("trigger_rationale") or "").strip()
        plan_fallback = str(rec.get(f"Tier{tr_no}_Entry_Plan") or "").strip()
        ot_lbl = "開盤限價" if ot == "OPEN_OR_LIMIT" else "拉回限價"
        tranches.append(
            {
                "tranche_no": tr_no,
                "order_type": ot,
                "limit_price_twd": round(px, 2) if px > 0 else None,
                "weight_pct": wt,
                "label": f"第{tr_no}批 ({wt}% {ot_lbl})" if wt > 0 else f"第{tr_no}批 ({ot_lbl})",
                "trigger_rationale": rat,
                "plan_text": plan_fallback or (f"{px:.2f}元（{rat}）" if (px > 0 and rat) else (f"{px:.2f}元" if px > 0 else rat)),
                "orderability_today": tr.get("orderability_today") if isinstance(tr.get("orderability_today"), Mapping) else None,
            }
        )

    if not tranches:
        t_plans = [
            (1, str(rec.get("Tier1_Entry_Plan") or "").strip(), _to_float(rec.get("Tier1_Entry_Price"), 0.0)),
            (2, str(rec.get("Tier2_Entry_Plan") or "").strip(), _to_float(rec.get("Tier2_Entry_Price"), 0.0)),
            (3, str(rec.get("Tier3_Entry_Plan") or "").strip(), _to_float(rec.get("Tier3_Entry_Price"), 0.0)),
        ]
        non_empty = [(n, txt, px) for n, txt, px in t_plans if txt or px > 0]
        if playbook in ("DIRECT_MARKET_ENTRY", "SINGLE_SNIPER_PULLBACK"):
            expected_n = 1
        elif playbook == "TWO_TIER_CORE":
            expected_n = 2
        elif non_empty:
            expected_n = len(non_empty)
        else:
            expected_n = 3

        default_weights_map = {1: (100,), 2: (50, 50), 3: (30, 40, 30)}
        def_weights = default_weights_map.get(expected_n, (30, 40, 30))
        def_roles_map = {
            1: ("全倉進場" if playbook == "DIRECT_MARKET_ENTRY" else "單點狙擊",),
            2: ("核心首倉", "支撐補倉"),
            3: ("試單", "核心", "黃金坑"),
        }
        def_roles = def_roles_map.get(expected_n, ("試單", "核心", "黃金坑"))

        for i in range(expected_n):
            tr_no, txt, explicit_px = t_plans[i]
            px = explicit_px if explicit_px > 0 else extract_first_price(txt, 0.0)
            wt = _extract_tranche_weight_pct(txt, def_weights[i])
            ot = "OPEN_OR_LIMIT" if (tr_no == 1 and playbook == "DIRECT_MARKET_ENTRY") else "LIMIT_PULLBACK"
            role_lbl = "開盤限價" if ot == "OPEN_OR_LIMIT" else def_roles[i]
            tranches.append(
                {
                    "tranche_no": tr_no,
                    "order_type": ot,
                    "limit_price_twd": round(px, 2) if px > 0 else None,
                    "weight_pct": wt,
                    "label": f"第{tr_no}批 ({wt}% {role_lbl})",
                    "trigger_rationale": "",
                    "plan_text": txt,
                    "orderability_today": None,
                }
            )

    if not playbook:
        playbook = {1: "SINGLE_SNIPER_PULLBACK", 2: "TWO_TIER_CORE"}.get(len(tranches), "THREE_TIER_LADDER")
    pb_label = PLAYBOOK_LABELS.get(playbook, playbook)
    return {
        "execution_playbook": playbook,
        "execution_playbook_label": pb_label,
        "tranches": tranches,
        "total_tiers": max(1, len(tranches)),
    }


def _evaluate_overnight_gap_up_warning(macro_ctx: Mapping[str, Any] | None) -> list[str]:
    """Detect strong overnight US surge that risks gapping past CIO's chase_limit_price at 09:00 open."""
    if not isinstance(macro_ctx, Mapping):
        return []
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

    sox = _pct(("sox_change_pct", "SOX", "^SOX"))
    tsm = _pct(("tsm_adr_change_pct", "TSM", "tsm_change_pct"))
    if sox is not None and sox >= 2.5:
        reasons.append(f"隔夜費半 SOX {sox:+.2f}%")
    if tsm is not None and tsm >= 3.0:
        reasons.append(f"台積電 ADR {tsm:+.2f}%")
    return reasons


def build_fresh_top_picks_block(
    picks_bundle: Mapping[str, Any] | None,
    max_picks: int = 3,
    *,
    tracked_stock_ids: set[str] | None = None,
    macro_ctx: Mapping[str, Any] | None = None,
) -> str:
    """Format latest `AI_Daily_Picks` (TOP_PICK) and AI-selected `Rebound_Watchlist` with v7.0 playbooks & 07:30 gate.

    SASD v7.0 / Phase 0：
    - 支援 5 種動態劇本 (`Execution_Playbook`)、1~3 批單價限價 (`Entry_Tranches`) 與今日可掛單狀態。
    - 針對 `DIRECT_MARKET_ENTRY` 標的執行 07:30 隔夜美股開盤前閘門檢核（無論是否空手皆運作）。
    - 隔夜美股強漲時主動提醒嚴守各股 `Chase_Limit_Price` 切勿盲目追高。
    """
    from ai_committee_schemas import PLAYBOOK_LABELS, classify_orderability_today, evaluate_preopen_direct_entry_gate

    if not picks_bundle:
        return "- 暫無昨晚最新 AI 嚴選清單快取（以既有部位控管為主）。"

    preopen_gate = evaluate_preopen_direct_entry_gate(macro_ctx)
    gap_up_reasons = _evaluate_overnight_gap_up_warning(macro_ctx)
    held_set = {clean_leading_zero_code(s) for s in (tracked_stock_ids or set()) if clean_leading_zero_code(s)}
    lines: list[str] = []
    if preopen_gate.get("triggered"):
        lines.append(
            "- ⚠️ **【盤前隔夜美股開盤前閘門觸發】**："
            + "；".join(preopen_gate.get("reasons") or [])
            + " ➔ 昨夜所有 `DIRECT_MARKET_ENTRY`（直接開盤進場）標的自動降級為「改掛支撐限價或觀望」，嚴禁開盤追價！"
        )
    elif gap_up_reasons:
        lines.append(
            "- ⚡ **【盤前隔夜跳空追價提醒】**："
            + "；".join(gap_up_reasons)
            + " ➔ 早盤易跳空開高，新倉切勿追越各股 `追價上限 (Chase Limit)`，拉回支撐限價再承接！"
        )

    def _fmt_tranches_brief(row: Mapping[str, Any], sid: str, close_ref: float) -> str:
        dyn = resolve_dynamic_tranches_from_record(row)
        parts: list[str] = []
        for tr in dyn["tranches"]:
            px = tr.get("limit_price_twd")
            if not px:
                continue
            ord_info = tr.get("orderability_today") or (
                classify_orderability_today(px, close_ref, stock_id=sid) if close_ref > 0 else {}
            )
            defer = "⏳低於今日跌停" if ord_info.get("status") == "DEFERRED_BELOW_LIMIT_DOWN" else ""
            wt = tr.get("weight_pct")
            wt_s = f"({wt}%)" if wt else ""
            parts.append(f"T{tr['tranche_no']}{wt_s} {px:.2f}{defer}")
        return " / ".join(parts)

    ai_picks = list(picks_bundle.get("ai_daily_picks") or [])
    reb_picks = list(picks_bundle.get("rebound_watchlist") or [])

    if ai_picks:
        valid_dates = [str(r.get("scan_date") or "").strip() for r in ai_picks if str(r.get("scan_date") or "").strip()]
        if valid_dates:
            latest_date = max(valid_dates)
            top_rows = [
                r for r in ai_picks
                if str(r.get("scan_date") or "").strip() == latest_date
                and str(r.get("category") or r.get("pick_category") or "").strip().upper() == "TOP_PICK"
            ][:max_picks]
            if top_rows:
                lines.append(f"- **【順勢突破嚴選 (`{latest_date}` TOP_PICK)】**：")
                for idx, row in enumerate(top_rows, start=1):
                    sid = clean_leading_zero_code(row.get("stock_id") or row.get("stock_no") or "")
                    sname = str(row.get("stock_name") or "").strip()
                    tactic = str(row.get("tactical_type") or "波段嚴選").strip()
                    close_ref = _to_float(row.get("close_price") or row.get("close_at_pick") or row.get("close"), 0.0)
                    tp1 = _pick_first(row, "TP1_Target_Or_POC", "target_price_1", default="N/A")
                    sl = _pick_first(row, "Hard_Stop_Loss", "stop_loss_price", default="N/A")
                    chase = _pick_first(row, "Chase_Limit_Price", default="")
                    rr = _pick_first(row, "Deterministic_RR", default="")
                    rr_str = f"｜風報比 `{rr}`" if rr not in ("", None) else ""
                    chase_str = f"｜追上限 `{chase}`" if chase not in ("", None) else ""
                    thesis = str(_pick_first(row, "entry_thesis", "bull_thesis", default="")).strip()
                    pb_code = str(row.get("Execution_Playbook") or row.get("Execution_Tactic") or "").strip().upper()
                    pb_lbl = PLAYBOOK_LABELS.get(pb_code, pb_code)
                    gate_tag = (
                        " ⬇️【隔夜美股閘門降級：禁開盤直買，改掛支撐限價】"
                        if (preopen_gate.get("triggered") and pb_code == "DIRECT_MARKET_ENTRY")
                        else (f"｜{pb_lbl}" if pb_lbl else "")
                    )
                    tr_brief = _fmt_tranches_brief(row, sid, close_ref)
                    tr_str = f"｜委託 `{tr_brief}`" if tr_brief else ""
                    held_badge = " 📌【已在您的波段庫存中 — 由下方持股卡片統籌加碼與風控】" if sid in held_set else ""
                    lines.append(
                        f"  {idx}. **`{sid} {sname}`**{held_badge}（{tactic}{gate_tag}{tr_str}{chase_str}｜🎯 TP1 `{tp1}` / 🛡️ SL `{sl}`{rr_str}）：{thesis[:85]}"
                    )
            else:
                lines.append(f"- 順勢選股 (`{latest_date}`) 無 TOP_PICK 入選（大盤防禦空手觀望中）。")

    if reb_picks:
        r_dates = [str(r.get("scan_date") or "").strip() for r in reb_picks if str(r.get("scan_date") or "").strip()]
        if r_dates:
            latest_r_date = max(r_dates)
            r_candidates = [
                r for r in reb_picks
                if str(r.get("scan_date") or "").strip() == latest_r_date
                and _is_ai_selected_rebound_row(r)
            ]
            r_candidates.sort(
                key=lambda r: (
                    -_to_float(r.get("Allocation_Weight_Pct"), default=-1.0),
                    -_rebound_audit_grade_rank(r.get("Audit_Grade")),
                    -_to_float(r.get("potential_return_pct"), default=-1.0),
                )
            )
            r_rows = r_candidates[:max_picks]
            if r_rows:
                lines.append(f"- **【型態 A 急跌回踩長均線反彈 (`{latest_r_date}` Rebound_Watchlist AI 嚴選)】**：")
                for idx, row in enumerate(r_rows, start=1):
                    sid = clean_leading_zero_code(row.get("stock_id") or "")
                    sname = str(row.get("stock_name") or "").strip()
                    audit_grade = str(row.get("Audit_Grade") or "").strip()
                    grade_prefix = f"`{audit_grade}`｜" if audit_grade else ""
                    close_p = row.get("close_price", "")
                    close_ref = _to_float(close_p, 0.0)
                    sup_ma = row.get("support_ma", "117/189MA")
                    sup_p = row.get("support_price", "")
                    t_ma17 = row.get("TP1_Target_Or_POC") or row.get("target_ma17", "")
                    pot_ret = row.get("potential_return_pct", "")
                    ideal_buy = str(row.get("Ideal_Buy_Or_Ref") or "").strip()
                    hard_sl = row.get("Hard_Stop_Loss", "")
                    pb_code = str(row.get("Execution_Playbook") or row.get("Execution_Tactic") or "").strip().upper()
                    pb_lbl = PLAYBOOK_LABELS.get(pb_code, pb_code)
                    gate_tag = (
                        " ⬇️【隔夜美股閘門降級：禁開盤直買，改掛支撐限價】"
                        if (preopen_gate.get("triggered") and pb_code == "DIRECT_MARKET_ENTRY")
                        else (f"｜{pb_lbl}" if pb_lbl else "")
                    )
                    tr_brief = _fmt_tranches_brief(row, sid, close_ref)
                    extra_setup = (
                        f"｜委託 `{tr_brief}` / 🛡️ 硬停損 `{hard_sl}`"
                        if tr_brief
                        else (
                            f"｜🎯 預掛 `{ideal_buy}` / 🛡️ 硬停損 `{hard_sl}`"
                            if ideal_buy or hard_sl not in ("", None)
                            else ""
                        )
                    )
                    held_badge = " 📌【已在您的波段庫存中 — 由下方持股卡片統籌加碼與風控】" if sid in held_set else ""
                    lines.append(
                        f"  {idx}. **`{sid} {sname}`**{held_badge}（{grade_prefix}收盤 `{close_p}` 回踩 `{sup_ma}` 支撐 `{sup_p}`"
                        f"{gate_tag}｜反彈目標 `{t_ma17}` 空間 `+{pot_ret}%`{extra_setup}）"
                    )
            else:
                lines.append(f"- 型態 A 反彈 (`{latest_r_date}`) 無通過 AI 戰略布局之嚴選標的（不列入換股建議）。")

    return "\n".join(lines) if lines else "- 暫無昨晚最新 AI 嚴選或型態 A 反彈紀錄。"


MORNING_VERDICT_LABELS: dict[str, str] = {
    "EXECUTE": "🟢 維持原劇本執行",
    "DOWNGRADE_DEEP": "🟡 隔夜偏空・降檔改掛深支撐",
    "NO_CHASE_HIGH": "🟠 隔夜過熱・嚴禁開盤追高",
    "VETO_WATCH": "🛑 隔夜重大利空推翻・轉持續觀望",
    "SKIP_FULL_EXPOSURE": "⏸️ 波段總倉位已滿・僅列觀察",
    "UNVERIFIED_MANUAL_CHECK": "⚠️ 隔夜未覆核・請人工檢視戰略書確認",
    "STALE_EXPIRED": "⌛ 選股已過期・不列入今日掛單",
}
_VALID_MORNING_VERDICTS = frozenset(MORNING_VERDICT_LABELS.keys())
_BLOCK_ORDER_TICKET_VERDICTS = frozenset(
    {"VETO_WATCH", "SKIP_FULL_EXPOSURE", "UNVERIFIED_MANUAL_CHECK", "STALE_EXPIRED"}
)


def _resolve_latest_tw_trade_date(
    eval_date: date,
    *,
    tech_map: Mapping[str, Mapping[str, Any]] | None = None,
    market_regime: Mapping[str, Any] | None = None,
) -> str:
    """Resolve the most recent Taiwan trading day strictly on or before yesterday (or latest bar in tech_map)."""
    latest_bar = ""
    if isinstance(market_regime, Mapping):
        for k in ("latest_trade_date", "as_of_date", "date"):
            cand = str(market_regime.get(k) or "").strip()[:10]
            if len(cand) == 10 and cand <= eval_date.isoformat():
                latest_bar = max(latest_bar, cand)
    if tech_map:
        for entry in tech_map.values():
            if not isinstance(entry, Mapping):
                continue
            cand = str(entry.get("latest_bar_date") or "").strip()[:10]
            if len(cand) == 10 and cand <= eval_date.isoformat():
                latest_bar = max(latest_bar, cand)
    if latest_bar:
        return latest_bar

    # Fallback: most recent weekday strictly prior to eval_date (e.g. Friday for Monday 07:30)
    probe = eval_date - timedelta(days=1)
    while probe.weekday() >= 5:
        probe -= timedelta(days=1)
    return probe.isoformat()


def _build_us_holiday_notice(
    macro_context: Mapping[str, Any] | None,
    latest_tw_trade_date: str,
) -> str:
    """Detect when US market was closed on `latest_tw_trade_date` night so 07:30 AI does not double-count."""
    if not isinstance(macro_context, Mapping) or not latest_tw_trade_date:
        return ""
    us_dt = str(macro_context.get("us_as_of_date") or "").strip()[:10]
    if len(us_dt) == 10 and us_dt < latest_tw_trade_date:
        return (
            f"⚠️ **【美股休市防重複計價提醒】**：美股昨日休市（最新完整收盤仍停留在 `{us_dt}`），"
            f"無新增隔夜美股盤勢衝擊，嚴禁對前日美股漲跌重複扣分。"
        )
    return ""


def _parse_iso_ts_epoch(raw_ts: Any) -> float | None:
    s = str(raw_ts or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TAIPEI_TIMEZONE)
        return dt.timestamp()
    except ValueError:
        return None


def _norm_news_title_key(title: str) -> str:
    return re.sub(r"[\W_]+", "", (title or "")).lower()[:24]


def extract_valid_fresh_picks(
    picks_bundle: Mapping[str, Any] | None,
    *,
    eval_date: date,
    latest_tw_trade_date: str = "",
    tracked_stock_ids: set[str] | None = None,
    max_per_strategy: int = 2,
    max_total: int = 3,
    tech_map: Mapping[str, Mapping[str, Any]] | None = None,
    market_regime: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract only picks from the latest Taiwan trading day; mark older picks STALE_EXPIRED."""
    ref_tw_date = latest_tw_trade_date or _resolve_latest_tw_trade_date(
        eval_date, tech_map=tech_map, market_regime=market_regime
    )
    held_set = {clean_leading_zero_code(s) for s in (tracked_stock_ids or set()) if clean_leading_zero_code(s)}
    if not picks_bundle:
        return {
            "valid_picks": [],
            "stale_picks": [],
            "latest_tw_trade_date": ref_tw_date,
            "same_sub_industry_pairs": [],
        }

    raw_items: list[dict[str, Any]] = []

    ai_picks = list(picks_bundle.get("ai_daily_picks") or [])
    if ai_picks:
        valid_dates = [str(r.get("scan_date") or "").strip() for r in ai_picks if str(r.get("scan_date") or "").strip()]
        if valid_dates:
            latest_ai_dt = max(valid_dates)
            for row in ai_picks:
                if str(row.get("scan_date") or "").strip() != latest_ai_dt:
                    continue
                if str(row.get("category") or row.get("pick_category") or "").strip().upper() != "TOP_PICK":
                    continue
                raw_items.append({**row, "_source_strategy": "alignment_2130", "_strategy_label": "順勢突破嚴選", "_scan_date": latest_ai_dt})

    reb_picks = list(picks_bundle.get("rebound_watchlist") or [])
    if reb_picks:
        r_dates = [str(r.get("scan_date") or "").strip() for r in reb_picks if str(r.get("scan_date") or "").strip()]
        if r_dates:
            latest_r_dt = max(r_dates)
            r_rows = [
                row
                for row in reb_picks
                if str(row.get("scan_date") or "").strip() == latest_r_dt and _is_ai_selected_rebound_row(row)
            ]
            r_rows.sort(
                key=lambda r: (
                    -_to_float(r.get("Allocation_Weight_Pct"), default=-1.0),
                    -_rebound_audit_grade_rank(r.get("Audit_Grade")),
                    -_to_float(r.get("potential_return_pct"), default=-1.0),
                )
            )
            for row in r_rows:
                raw_items.append({**row, "_source_strategy": "rebound_2200", "_strategy_label": "型態A反彈嚴選", "_scan_date": latest_r_dt})

    valid_candidates: list[dict[str, Any]] = []
    stale_picks: list[dict[str, Any]] = []
    per_strategy_count: dict[str, int] = {}

    for row in raw_items:
        sid = clean_leading_zero_code(row.get("stock_id") or row.get("stock_no") or "")
        if not sid:
            continue
        scan_dt = str(row.get("_scan_date") or row.get("scan_date") or "").strip()[:10]
        sname = str(row.get("stock_name") or "").strip()
        src_strat = str(row["_source_strategy"])

        # Only accept picks generated on the latest Taiwan trading day (or eval_date itself); mark older STALE_EXPIRED
        is_fresh = bool(scan_dt and (scan_dt == ref_tw_date or scan_dt >= ref_tw_date))
        if not is_fresh:
            stale_picks.append(
                {
                    "stock_no": sid,
                    "stock_name": sname,
                    "source_strategy": src_strat,
                    "scan_date": scan_dt,
                    "expected_date": ref_tw_date,
                    "morning_verdict": "STALE_EXPIRED",
                }
            )
            continue

        if per_strategy_count.get(src_strat, 0) >= max_per_strategy:
            continue

        tech_entry = (tech_map or {}).get(sid) or {}
        close_ref = _to_float(
            row.get("close_price") or row.get("close_at_pick") or row.get("close") or tech_entry.get("close"),
            0.0,
        )
        dyn_tr = resolve_dynamic_tranches_from_record(row)
        norm_tranches: list[dict[str, Any]] = []
        for tr in dyn_tr["tranches"]:
            px = tr.get("limit_price_twd")
            ord_info = tr.get("orderability_today")
            if px and not ord_info and close_ref > 0:
                from ai_committee_schemas import classify_orderability_today

                ord_info = classify_orderability_today(float(px), close_ref, stock_id=sid)
            norm_tranches.append({**tr, "orderability_today": ord_info})

        limit_up, limit_down = compute_tw_daily_price_limits(close_ref, sid) if close_ref > 0 else (0.0, 0.0)
        beta_60d = row.get("Beta_60d")
        try:
            beta_val = float(beta_60d) if beta_60d not in (None, "") else None
        except (TypeError, ValueError):
            beta_val = None

        ov_sens = row.get("Overnight_Sensitivity") if isinstance(row.get("Overnight_Sensitivity"), Mapping) else {}
        sub_ind = str(row.get("Sub_Industry") or row.get("sub_industry") or row.get("sector") or "").strip()

        pick_obj = {
            "stock_no": sid,
            "stock_name": sname,
            "source_strategy": src_strat,
            "strategy_label": row["_strategy_label"],
            "scan_date": scan_dt,
            "generated_at": str(row.get("Generated_At") or "").strip(),
            "already_held": sid in held_set,
            "sub_industry": sub_ind,
            "beta_60d": beta_val,
            "close_ref": round(close_ref, 2),
            "limit_up_price": limit_up,
            "limit_down_price": limit_down,
            "audit_grade": str(row.get("Audit_Grade") or "").strip(),
            "tactical_type": str(row.get("tactical_type") or "").strip(),
            "execution_playbook": dyn_tr["execution_playbook"],
            "execution_playbook_label": dyn_tr["execution_playbook_label"],
            "tranches": norm_tranches,
            "total_tiers": len(norm_tranches),
            "allocation_weight_pct": _to_float(row.get("Allocation_Weight_Pct"), 0.0),
            "chase_limit_price": _to_float(row.get("Chase_Limit_Price"), 0.0),
            "tp1_price": _to_float(_pick_first(row, "TP1_Target_Or_POC", "target_price_1", default=0.0), 0.0),
            "tp2_price": _to_float(_pick_first(row, "TP2_Target_Price", "target_price_2", default=0.0), 0.0),
            "sl_price": _to_float(_pick_first(row, "Hard_Stop_Loss", "stop_loss_price", default=0.0), 0.0),
            "tp1_basis": str(row.get("TP1_Basis") or "").strip(),
            "tp2_basis": str(row.get("TP2_Basis") or "").strip(),
            "sl_basis": str(row.get("SL_Basis") or "").strip(),
            "deterministic_rr": str(row.get("Deterministic_RR") or "").strip(),
            "bear_case_warning": str(row.get("Bear_Case_Warning") or "").strip(),
            "invalidation_triggers": str(row.get("Invalidation_Triggers") or "").strip(),
            "committee_debate_summary": str(row.get("Committee_Debate_Summary") or "").strip(),
            "stage1_valuation_band_twd": str(row.get("Stage1_Valuation_Band_Twd") or "").strip(),
            "overnight_sensitivity": dict(ov_sens),
            "ma17": _to_float(tech_entry.get("ma17"), 0.0),
            "support_price": _to_float(row.get("support_price"), 0.0),
            "entry_thesis": str(_pick_first(row, "entry_thesis", "bull_thesis", default="")).strip(),
            "raw_row": row,
        }
        valid_candidates.append(pick_obj)
        per_strategy_count[src_strat] = per_strategy_count.get(src_strat, 0) + 1

    # Cap total valid picks prioritized by allocation weight / grade
    valid_candidates.sort(key=lambda x: (-float(x.get("allocation_weight_pct") or 0.0), str(x.get("stock_no") or "")))
    valid_picks = valid_candidates[:max_total]

    # Check same sub_industry overlap across the 1~3 picks (simple deterministic check)
    sub_groups: dict[str, list[str]] = {}
    for vp in valid_picks:
        si = vp.get("sub_industry") or ""
        if si:
            sub_groups.setdefault(si, []).append(f"{vp['stock_no']} {vp['stock_name']}({vp['strategy_label']})")
    same_sub_industry_pairs = [
        f"{si}: {' ⚔️ '.join(members)}" for si, members in sub_groups.items() if len(members) >= 2
    ]

    return {
        "valid_picks": valid_picks,
        "stale_picks": stale_picks,
        "latest_tw_trade_date": ref_tw_date,
        "same_sub_industry_pairs": same_sub_industry_pairs,
    }


def _fetch_overnight_stock_news_delta(
    pick_obj: Mapping[str, Any],
    *,
    eval_date: date,
) -> tuple[list[str], list[str]]:
    """Split official MOPS filings (重訊) into 🆕 overnight-after-night-pick vs ☑️ already-known.

    僅採官方重大訊息（不納入媒體稿）：輕量呼叫 ``fetch_overnight_mops_filings``，不抓內文、不呼叫 AI、不寫快取。
    """
    sid = str(pick_obj.get("stock_no") or "").strip()
    sname = str(pick_obj.get("stock_name") or "").strip()
    if not sid:
        return [], []
    gen_epoch = _parse_iso_ts_epoch(pick_obj.get("generated_at"))
    if gen_epoch is None and pick_obj.get("scan_date"):
        try:
            sd = date.fromisoformat(str(pick_obj["scan_date"])[:10])
            gen_epoch = datetime(sd.year, sd.month, sd.day, 22, 15, tzinfo=TAIPEI_TIMEZONE).timestamp()
        except ValueError:
            gen_epoch = None

    try:
        from services.news_intel_service import fetch_overnight_mops_filings

        filings = fetch_overnight_mops_filings(sid, sname, since_epoch=gen_epoch)
    except Exception:  # noqa: BLE001
        return [], []

    overnight_items: list[str] = []
    known_items: list[str] = []
    for f in filings:
        prefix = "⚠️[排雷]" if f.get("is_risk") else ""
        label = f"{prefix}{f.get('title')} [{f.get('mm_dd')}｜{f.get('source')}]"
        if f.get("after_since"):
            overnight_items.append(label)
        elif len(known_items) < 2:
            known_items.append(label)
    return overnight_items[:3], known_items[:2]


def compute_per_price_rr_summary(
    tranches: Sequence[Mapping[str, Any]] | None,
    *,
    chase_limit_price: Any = None,
    tp1_price: Any = None,
    sl_price: Any = None,
) -> str:
    """純 Python 計算各進場批次與追價上限各自對應 TP1 / SL 之獨立風報比 (R/R)。"""
    tp1 = _to_float(tp1_price, 0.0)
    sl = _to_float(sl_price, 0.0)
    if tp1 <= 0 or sl <= 0 or tp1 <= sl:
        return ""

    entries: list[tuple[str, float]] = []
    seen_prices: list[float] = []
    for tr in tranches or []:
        px = _to_float(tr.get("limit_price_twd"), 0.0)
        if px <= 0:
            continue
        t_no = tr.get("tranche_no") or (len(entries) + 1)
        entries.append((f"T{t_no}", px))
        seen_prices.append(px)

    chase_px = _to_float(chase_limit_price, 0.0)
    if chase_px > 0 and all(abs(chase_px - sp) > 1e-4 for sp in seen_prices):
        entries.append(("追價上限", chase_px))

    if not entries:
        return ""

    parts: list[str] = []
    for label, entry in entries:
        risk = entry - sl
        reward = tp1 - entry
        if risk <= 0 or reward <= 0:
            parts.append(f"{label} {entry:.2f} ➔ R/R 無效⚠️")
        else:
            rr = reward / risk
            warn = "⚠️<1.3" if rr < 1.3 else ""
            parts.append(f"{label} {entry:.2f} ➔ R/R {rr:.2f}{warn}")
    return "｜".join(parts)


def build_fresh_top_picks_dossier(
    valid_picks: Sequence[Mapping[str, Any]],
    *,
    eval_date: date,
    macro_ctx: Mapping[str, Any] | None = None,
    tracked_stock_mv: float = 0.0,
    available_cash_twd: float | None = None,
    tw_regime: Mapping[str, Any] | None = None,
    same_sub_industry_pairs: Sequence[str] = (),
    stale_picks: Sequence[Mapping[str, Any]] = (),
    fetch_overnight_news: bool = False,
) -> str:
    """Build lossless night-to-07:30 handoff dossier for valid overnight picks with swing pool math."""
    from ai_committee_schemas import (
        evaluate_preopen_direct_entry_gate,
        format_overnight_contract_conditions,
        regime_exposure_caps,
    )

    lines: list[str] = []
    if stale_picks:
        stale_desc = "、".join(f"`{s['stock_no']} {s['stock_name']}`({s['scan_date']})" for s in stale_picks)
        lines.append(
            f"- ⌛ **【過期選股已自動隔離（不進入掛單票匣與 AI 覆核）】**：{stale_desc} 非最近台股交易日產出。"
        )

    if not valid_picks:
        if not lines:
            return "- 暫無最近一個台股交易日之昨夜 AI 嚴選有效新星。"
        return "\n".join(lines)

    preopen_gate = evaluate_preopen_direct_entry_gate(macro_ctx)
    gap_up_reasons = _evaluate_overnight_gap_up_warning(macro_ctx)
    if preopen_gate.get("triggered"):
        lines.append(
            "- ⚠️ **【盤前隔夜美股警報參考（依傳導性質與 Beta 分流裁決）】**："
            + "；".join(preopen_gate.get("reasons") or [])
            + ("（🔴 屬 VIX >= 30 全局恐慌）" if preopen_gate.get("global_meltdown") else "（局部科技震盪：低 Beta 內需/避險股勿誤殺）")
        )
    elif gap_up_reasons:
        lines.append(
            "- ⚡ **【盤前隔夜跳空防追高提醒】**："
            + "；".join(gap_up_reasons)
            + " ➔ 早盤易開高，嚴守各股 `Chase_Limit_Price`。"
        )

    # Active Swing Pool vs Cross-Pool Combined Exposure Check (isolating 0050/untracked long-term holdings)
    total_fresh_alloc = sum(_to_float(p.get("allocation_weight_pct"), 0.0) for p in valid_picks if not p.get("already_held"))
    tw_light = str((tw_regime or {}).get("light") or "🟡黃燈")
    regime_cap_pct = regime_exposure_caps(tw_regime or tw_light)["total_cap_pct"]
    if isinstance(available_cash_twd, (int, float)) and available_cash_twd >= 0:
        swing_pool_twd = float(tracked_stock_mv) + float(available_cash_twd)
        cur_swing_pct = (float(tracked_stock_mv) / swing_pool_twd * 100.0) if swing_pool_twd > 0 else 0.0
        combined_pct = cur_swing_pct + total_fresh_alloc
        cap_warn = (
            f" 🚨 **超過 {tw_light} 波段池建議上限 `{regime_cap_pct:.0f}%`！請盤前仲裁排序縮倉或否決觀望**"
            if combined_pct > regime_cap_pct
            else ""
        )
        lines.append(
            f"- 💰 **【主動波段資金池母數試算（已隔離長投/0050 庫存）】**：波段追蹤持倉 `NT$ {int(round(tracked_stock_mv)):,}`"
            f" ＋ 可用現金 `NT$ {int(round(available_cash_twd)):,}` ＝ 波段池總額 **`NT$ {int(round(swing_pool_twd)):,}`**"
            f"（現有波段水位 `{cur_swing_pct:.1f}%` ＋ 昨夜兩池新星合計 `{total_fresh_alloc:.0f}%` ＝ **`{combined_pct:.1f}%`**{cap_warn}）"
        )
    else:
        cap_warn = (
            f" 🚨 **雙池孤島合計 `{total_fresh_alloc:.0f}%` 已逾 {tw_light} 上限 `{regime_cap_pct:.0f}%`！請重新配比**"
            if total_fresh_alloc > regime_cap_pct
            else ""
        )
        lines.append(
            f"- 💰 **【主動波段資金池母數說明（已隔離長投/0050 庫存）】**：未取得交割可用現金，"
            f"昨夜兩池新星合計佔波段池基準 `{total_fresh_alloc:.0f}%`（請僅輸出波段池建議百分比，嚴禁自行推算張數{cap_warn}）。"
        )

    if same_sub_industry_pairs:
        lines.append("- ⚠️ **【兩池同細分產業重疊警戒】**：" + "｜".join(same_sub_industry_pairs))

    for idx, p in enumerate(valid_picks, start=1):
        sid = p["stock_no"]
        sname = p["stock_name"]
        held_note = " 📌【已在波段追蹤持股內 — 不重複開新倉，由持股區統籌】" if p.get("already_held") else ""
        beta_str = f"{p['beta_60d']:.2f}" if p.get("beta_60d") is not None else "N/A"
        lines.append(
            f"\n#### 🌟 【昨夜新星 #{idx}】`{sid} {sname}`{held_note}（來源 `{p['strategy_label']}` {p['scan_date']}｜產業 `{p['sub_industry'] or 'N/A'}`｜60日Beta `{beta_str}`｜評級 `{p['audit_grade'] or 'N/A'}`）"
        )
        tr_parts: list[str] = []
        for tr in p.get("tranches") or []:
            px = tr.get("limit_price_twd")
            if not px:
                continue
            ord_st = (tr.get("orderability_today") or {}).get("status")
            defer_s = "⏳低於今日跌停" if ord_st == "DEFERRED_BELOW_LIMIT_DOWN" else ""
            tr_parts.append(f"T{tr['tranche_no']}({tr.get('weight_pct')}% {tr.get('order_type')})={px:.2f}{defer_s}")
        lines.append(
            f"- 昨收 `{p.get('close_ref')}`（今日漲停 `{p.get('limit_up_price')}` / 跌停 `{p.get('limit_down_price')}`）｜"
            f"劇本 `{p.get('execution_playbook_label') or ''}` (`{p.get('execution_playbook') or ''}`, 共 {p.get('total_tiers', 0)} 批)｜昨夜基準權重 `{_to_float(p.get('allocation_weight_pct'), 0.0):.0f}%`｜"
            f"委託批次：`{' / '.join(tr_parts) or 'N/A'}`｜追價上限 `{p.get('chase_limit_price')}`"
        )
        tp2_part = f" / TP2 `{p.get('tp2_price')}`" + (f"({p.get('tp2_basis')})" if p.get("tp2_basis") else "") if p.get("tp2_price") else ""
        lines.append(
            f"- 目標與停損：TP1 `{p.get('tp1_price')}`" + (f"（{p.get('tp1_basis')}）" if p.get("tp1_basis") else "")
            + f"{tp2_part} ｜ SL `{p.get('sl_price')}`" + (f"（{p.get('sl_basis')}）" if p.get("sl_basis") else "")
            + (f" ｜ R/R `{p.get('deterministic_rr')}`" if p.get("deterministic_rr") else "")
        )
        per_px_rr = compute_per_price_rr_summary(
            p.get("tranches"),
            chase_limit_price=p.get("chase_limit_price"),
            tp1_price=p.get("tp1_price"),
            sl_price=p.get("sl_price"),
        )
        if per_px_rr:
            lines.append(f"- 各價位獨立投報比 (對齊 TP1)：{per_px_rr}")
        if p.get("stage1_valuation_band_twd"):
            lines.append(f"- 基本面估值帶（保守支撐/合理中樞/樂觀）：{p['stage1_valuation_band_twd']}")
        if p.get("ma17") or p.get("support_price"):
            sup_anchor = " / ".join(
                s for s in (f"17MA={p['ma17']}" if p.get("ma17") else "", f"長均支撐={p['support_price']}" if p.get("support_price") else "") if s
            )
            if sup_anchor:
                lines.append(f"- 下檔關鍵技術錨點：{sup_anchor}")
        ov = p.get("overnight_sensitivity") or {}
        if ov:
            wf = "、".join(str(x) for x in (ov.get("watch_factors") or []) if str(x).strip())
            veto_cond = format_overnight_contract_conditions(ov)
            lines.append(
                f"- 隔夜傳導契約 (`overnight_sensitivity`)：類型 **`{ov.get('transmission_type', 'N/A')}`**"
                + (f"｜盯防指標：{wf}" if wf else "")
                + (f"｜昨夜設想否決條件：{veto_cond}" if veto_cond else "")
            )
        if p.get("committee_debate_summary"):
            lines.append(f"- 昨夜紅藍辯證：{p['committee_debate_summary']}")
        if p.get("bear_case_warning") or p.get("invalidation_triggers"):
            lines.append(
                f"- 空方警示／失效紅線：{p.get('bear_case_warning') or ''}"
                + (f"｜失效條件：{p['invalidation_triggers']}" if p.get("invalidation_triggers") else "")
            )
        if fetch_overnight_news:
            ov_new, pre_known = _fetch_overnight_stock_news_delta(p, eval_date=eval_date)
            if ov_new:
                lines.append("- **🆕【選股後隔夜新增官方重大訊息】**：" + "；".join(ov_new))
            else:
                lines.append("- **🆕【選股後隔夜新增官方重大訊息】**：無新增重訊")
            if pre_known:
                lines.append("- **☑️【昨夜投委會已消化（勿重複扣分）】**：" + "；".join(pre_known))

    return "\n".join(lines)


def build_portfolio_holdings_rows(
    raw_inventories: list[dict[str, Any]],
    *,
    statement_records: list[dict[str, Any]],
    tech_map: Mapping[str, Mapping[str, Any]],
    public_cache: Mapping[str, Mapping[str, str]],
    snapshot_date: date | None = None,
    updated_at: str | None = None,
) -> list[dict[str, Any]]:
    """Build normalized rows for `02_Portfolio_Holdings`, backfilling missing `avg_cost_price` from statements."""
    snap_str = (snapshot_date or _today_in_taipei()).isoformat()
    now_iso = updated_at or _now_iso_in_taipei()
    fallback_avg_costs = compute_weighted_avg_cost_from_statements(statement_records)

    rows: list[dict[str, Any]] = []
    total_portfolio_mv = 0.0

    for inv in raw_inventories:
        stock_no = clean_leading_zero_code(
            _pick_first(inv, "stock_no", "symbol", "stock_id", "code", default="")
        )
        if not stock_no:
            continue
        qty = _to_int(
            _pick_first(
                inv,
                "qty",
                "current_quantity",
                "quantity",
                "current_qty",
                "hold_qty",
                "prev_day_quantity",
                "shares",
                default=0,
            )
        )
        if qty <= 0:
            continue
        tradable_qty = _to_int(
            _pick_first(inv, "tradable_qty", "avail_qty", "can_sell_qty", "prev_day_quantity", default=qty)
        )
        order_type = _normalize_order_type(
            _pick_first(inv, "order_type_name", "order_type", "trade_type", "market_type", default=""),
            filled_qty=qty,
        )

        tech = tech_map.get(stock_no, {})
        pub = public_cache.get(stock_no, {})
        stock_name = (
            str(_pick_first(inv, "stock_name", "symbol_name", "sname", "name", default="")).strip()
            or str(pub.get("stock_name", "")).strip()
            or stock_no
        )

        api_avg_cost = _to_float(
            _pick_first(
                inv,
                "avg_cost_price",
                "average_price",
                "average_filled_price",
                "avg_price",
                "cost_price",
                "buy_avg_price",
                default=0.0,
            )
        )
        avg_cost_price = round(
            api_avg_cost if api_avg_cost > 0 else fallback_avg_costs.get(stock_no, 0.0),
            2,
        )

        api_total_cost = _to_float(_pick_first(inv, "total_cost", "cost_amount", "cost", default=0.0))
        total_cost = int(round(api_total_cost if api_total_cost > 0 else (qty * avg_cost_price)))

        api_cur_price = _to_float(
            _pick_first(inv, "current_price", "last_price", "close_price", "market_price", "price", default=0.0)
        )
        current_price = round(
            api_cur_price if api_cur_price > 0 else _to_float(tech.get("close"), avg_cost_price),
            2,
        )

        api_mv = _to_float(_pick_first(inv, "market_value", "market_val", default=0.0))
        market_value = int(round(api_mv if api_mv > 0 else (qty * current_price)))
        total_portfolio_mv += market_value

        unrealized_pnl = _to_int(
            _pick_first(
                inv,
                "unrealized_pnl",
                "total_profit",
                "unrealized_profit_loss",
                "unrealized_profit",
                "pnl",
                default=(market_value - total_cost),
            )
        )
        return_pct = round(
            ((market_value - total_cost) / total_cost * 100.0) if total_cost > 0 else 0.0,
            2,
        )

        ma17 = round(_to_float(tech.get("ma17"), current_price), 2)
        ma45 = round(_to_float(tech.get("ma45"), current_price), 2)
        ma117 = round(_to_float(tech.get("ma117"), current_price), 2)
        ma189 = round(_to_float(tech.get("ma189"), current_price), 2)

        # Deterministic baseline advice (replaced by AI when AI diagnosis runs)
        default_tag, default_target, default_stop, default_advice = _build_fallback_holding_advice(
            avg_cost_price=avg_cost_price,
            current_price=current_price,
            return_pct=return_pct,
            ma17=ma17,
            ma45=ma45,
        )

        rows.append(
            {
                "snapshot_date": snap_str,
                "stock_no": stock_no,
                "stock_name": stock_name,
                "order_type": order_type,
                "qty": qty,
                "tradable_qty": tradable_qty,
                "avg_cost_price": avg_cost_price,
                "total_cost": total_cost,
                "current_price": current_price,
                "market_value": market_value,
                "unrealized_pnl": unrealized_pnl,
                "return_pct": return_pct,
                "weight_pct": 0.0,
                "ma17": ma17,
                "ma45": ma45,
                "ma117": ma117,
                "ma189": ma189,
                "ai_action_tag": default_tag,
                "ai_target_price": default_target,
                "ai_stop_loss": default_stop,
                "ai_advice_summary": default_advice,
                "war_room_url": str(pub.get("war_room_url", "")).strip(),
                "updated_at": now_iso,
            }
        )

    for r in rows:
        mv = _to_float(r["market_value"], 0.0)
        r["weight_pct"] = round((mv / total_portfolio_mv * 100.0) if total_portfolio_mv > 0 else 0.0, 2)

    rows.sort(key=lambda r: _to_float(r.get("weight_pct", 0.0)), reverse=True)
    return rows


def _build_fallback_holding_advice(
    *,
    avg_cost_price: float,
    current_price: float,
    return_pct: float,
    ma17: float,
    ma45: float,
) -> tuple[str, float, float, str]:
    """Generate rule-based baseline diagnosis when `--no-ai` is set or AI omits a holding."""
    base_price = current_price if current_price > 0 else avg_cost_price
    if return_pct >= 15.0:
        tag = "💰 分批停利"
        stop = round(max(avg_cost_price * 1.05, min(base_price * 0.96, ma17)), 2)
        target = round(max(base_price * 1.08, ma17), 2)
        advice = f"脫離買入均價安全墊豐厚（{return_pct:+.1f}%），可分批鎖利並以 {stop} 元作為移動保本停利。"
    elif return_pct <= -7.0 or (return_pct < 0 and ma45 > 0 and current_price < ma45 * 0.97):
        tag = "🚨 觸及停損"
        stop = round(min(avg_cost_price * 0.93, base_price * 0.98), 2)
        target = round(max(avg_cost_price, ma17), 2)
        advice = f"現價跌破均線與成本防線（報酬 {return_pct:+.1f}%），建議嚴守停損 {stop} 元控制風險。"
    elif current_price >= ma17 >= ma45 and return_pct >= 2.0:
        tag = "🟢 順勢續抱"
        stop = round(max(avg_cost_price, ma17 * 0.98), 2)
        target = round(base_price * 1.10, 2)
        advice = f"站穩 17MA/45MA 多頭排列且具成本優勢（{return_pct:+.1f}%），防守價設於 {stop} 元續抱。"
    elif ma45 > 0 and abs(current_price - ma45) / ma45 <= 0.025 and current_price >= ma45 * 0.99:
        tag = "🎯 逢低加碼"
        stop = round(ma45 * 0.97, 2)
        target = round(max(ma17, base_price * 1.08), 2)
        advice = f"回踩 45MA 季線支撐區，若基本面無虞可逢低分批布局，跌破 {stop} 元停損。"
    else:
        tag = "🟡 觀望防守"
        stop = round(max(avg_cost_price, ma45 * 0.98) if return_pct > 3.0 else avg_cost_price * 0.95, 2)
        target = round(base_price * 1.06, 2)
        advice = f"處於區間整理（{return_pct:+.1f}%），暫不追高，觀察 {stop} 元支撐力道。"
    return tag, target, stop, advice


def parse_portfolio_ai_response(raw_text: str) -> dict[str, Any]:
    """Extract and parse JSON from AI holdings diagnosis response."""
    text = (raw_text or "").strip()
    if not text:
        return {"portfolio_overview": "", "holdings": []}

    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    candidate = m.group(1) if m else text
    if not m:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            candidate = text[start : end + 1]

    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        return {"portfolio_overview": "", "holdings": []}

    if not isinstance(parsed, dict):
        return {"portfolio_overview": "", "holdings": []}

    holdings_list = parsed.get("holdings")
    if not isinstance(holdings_list, list):
        holdings_list = []

    normalized_items: list[dict[str, Any]] = []
    for item in holdings_list:
        if not isinstance(item, dict):
            continue
        stock_no = clean_leading_zero_code(item.get("stock_no") or item.get("stock_id") or "")
        if not stock_no:
            continue
        normalized_items.append(
            {
                "stock_no": stock_no,
                "order_type": str(item.get("order_type") or "").strip(),
                "ai_action_tag": normalize_ai_action_tag(item.get("ai_action_tag")),
                "ai_target_price": round(_to_float(item.get("ai_target_price"), 0.0), 2),
                "ai_stop_loss": round(_to_float(item.get("ai_stop_loss"), 0.0), 2),
                "ai_advice_summary": str(item.get("ai_advice_summary") or "").strip(),
            }
        )

    return {
        "portfolio_overview": str(parsed.get("portfolio_overview") or "").strip(),
        "holdings": normalized_items,
    }


def apply_ai_diagnosis_to_holdings(
    holdings_rows: list[dict[str, Any]],
    ai_parsed: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Merge structured AI diagnosis fields into `02_Portfolio_Holdings` rows."""
    ai_items = ai_parsed.get("holdings") or []
    by_stock_and_type: dict[tuple[str, str], dict[str, Any]] = {}
    by_stock: dict[str, dict[str, Any]] = {}
    for item in ai_items:
        if not isinstance(item, dict):
            continue
        sno = clean_leading_zero_code(item.get("stock_no", ""))
        otype = str(item.get("order_type", "")).strip()
        if sno:
            by_stock[sno] = item
            if otype:
                by_stock_and_type[(sno, otype)] = item

    updated: list[dict[str, Any]] = []
    for row in holdings_rows:
        r = dict(row)
        sno = clean_leading_zero_code(r.get("stock_no", ""))
        otype = str(r.get("order_type", "")).strip()
        matched = by_stock_and_type.get((sno, otype)) or by_stock.get(sno)
        if matched:
            r["ai_action_tag"] = normalize_ai_action_tag(matched.get("ai_action_tag") or r["ai_action_tag"])
            if _to_float(matched.get("ai_target_price"), 0.0) > 0:
                r["ai_target_price"] = round(_to_float(matched["ai_target_price"]), 2)
            if _to_float(matched.get("ai_stop_loss"), 0.0) > 0:
                r["ai_stop_loss"] = round(_to_float(matched["ai_stop_loss"]), 2)
            if matched.get("ai_advice_summary"):
                r["ai_advice_summary"] = str(matched["ai_advice_summary"]).strip()
        updated.append(r)
    return updated


async def run_portfolio_ai_diagnosis(
    holdings_rows: list[dict[str, Any]],
    *,
    public_cache: Mapping[str, Mapping[str, str]],
    recent_statements: list[dict[str, Any]],
    market_regime: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], str, str]:
    """Invoke `AI_MODEL_MID` (Google AI Studio -> Vertex AI fallback) to diagnose all current holdings."""
    if not holdings_rows:
        return holdings_rows, "目前無庫存持股。", ""

    dossier_lines: list[str] = []
    for idx, h in enumerate(holdings_rows, start=1):
        sno = clean_leading_zero_code(h["stock_no"])
        pub = public_cache.get(sno, {})
        ai_sum_raw = pub.get("ai_summary_json", "")
        fund_brief = "無公用財報快取"
        if ai_sum_raw:
            try:
                ai_sum = json.loads(ai_sum_raw)
                score = ai_sum.get("overall_score", "-")
                verdict = ai_sum.get("one_line_verdict", "")
                fund_brief = f"財報評分={score}｜{verdict}"
            except Exception:  # noqa: BLE001
                fund_brief = ai_sum_raw[:120]

        dossier_lines.append(
            f"{idx}. 【{sno} {h['stock_name']}】({h['order_type']}) "
            f"股數={h['qty']}｜買入均價={h['avg_cost_price']}｜現價={h['current_price']}｜"
            f"未實現損益={h['unrealized_pnl']} ({h['return_pct']:+.2f}%)｜權重={h['weight_pct']:.1f}%｜"
            f"均線：17MA={h['ma17']} / 45MA={h['ma45']} / 117MA={h['ma117']} / 189MA={h['ma189']}｜"
            f"基本面快取：{fund_brief}"
        )

    recent_trades_lines: list[str] = []
    for t in recent_statements[-15:]:
        recent_trades_lines.append(
            f"- {t.get('trade_date')} {t.get('action')} {clean_leading_zero_code(t.get('stock_no'))} "
            f"{t.get('stock_name', '')} {t.get('filled_qty')}股 @ {t.get('filled_price')} "
            f"(淨收付 {t.get('net_amount')})"
        )

    prompt = TAISHIN_PORTFOLIO_AI_PROMPT.format(
        market_regime_summary=str(market_regime.get("summary") or market_regime.get("light") or "🟡黃燈"),
        holdings_dossier="\n".join(dossier_lines),
        recent_trades_summary="\n".join(recent_trades_lines) if recent_trades_lines else "近期無交易紀錄",
    )

    ai_resp = await ask_gemini_diagnosis_with_meta(
        prompt,
        tag="taishin_portfolio_diagnosis",
        task_type="THESIS_SYNC",
        stock_id="PORTFOLIO",
        custom_id=f"THESIS_{datetime.now().strftime('%Y%m%d_%H%M%S')}_PORTFOLIO",
        blocking_bq_log=True,
    )
    parsed = parse_portfolio_ai_response(ai_resp.text)
    enriched_rows = apply_ai_diagnosis_to_holdings(holdings_rows, parsed)
    overview = parsed.get("portfolio_overview") or "已完成持股成本安全墊與均線位階診斷。"
    return enriched_rows, overview, ai_resp.model_version


def format_daily_sync_discord_report(
    *,
    as_of: date,
    holdings_rows: list[dict[str, Any]],
    added_statements: int,
    added_settlements: int,
    portfolio_overview: str,
    model_version: str,
    market_regime: Mapping[str, Any],
) -> list[str]:
    """Format personal accounting & AI holdings diagnosis Discord report."""
    lines: list[str] = []
    light = str(market_regime.get("light") or "🟡黃燈")
    lines.append(f"🏦 【台新證券 個人帳務同步與 AI 持股健診】({as_of.isoformat()})")
    if model_version:
        lines.append(f"🤖 分析模型：{model_version} ｜ 🚦 大盤環境：{light}")
    else:
        lines.append(f"🚦 大盤環境：{light}")

    lines.append(
        f"📥 帳務增量同步：對帳單新增 {added_statements} 筆 ｜ 交割/已實現損益新增 {added_settlements} 筆"
    )

    if portfolio_overview:
        lines.append(f"🧭 投組總評：{portfolio_overview}")

    lines.append("─" * 28)
    if not holdings_rows:
        lines.append("📭 目前無庫存持股。")
    else:
        total_cost = sum(_to_int(r.get("total_cost", 0)) for r in holdings_rows)
        total_mv = sum(_to_int(r.get("market_value", 0)) for r in holdings_rows)
        total_pnl = total_mv - total_cost
        total_ret = (total_pnl / total_cost * 100.0) if total_cost > 0 else 0.0
        lines.append(
            f"📊 總持倉市值：{total_mv:,} 元 ｜ 總成本：{total_cost:,} 元 ｜ "
            f"未實現損益：{total_pnl:+,} 元 ({total_ret:+.2f}%)"
        )
        lines.append("")
        for r in holdings_rows:
            sno = clean_leading_zero_code(r["stock_no"])
            war_link = f" ｜ [戰情室]({r['war_room_url']})" if r.get("war_room_url") else ""
            lines.append(
                f"🔹 {sno} {r['stock_name']}（{r['order_type']}｜權重 {r['weight_pct']:.1f}%）"
                f" ➔ {r['ai_action_tag']}{war_link}"
            )
            lines.append(
                f"   • 庫存：{r['qty']:,} 股（可賣 {r['tradable_qty']:,} 股）｜"
                f"買入均價：{r['avg_cost_price']} ｜ 現價：{r['current_price']} "
                f"({r['return_pct']:+.2f}% / {r['unrealized_pnl']:+,} 元)"
            )
            lines.append(
                f"   • 均線：17MA={r['ma17']} / 45MA={r['ma45']} / 117MA={r['ma117']} / 189MA={r['ma189']} ｜ "
                f"🎯 目標價：{r['ai_target_price']} ｜ 🛡️ 停損/保本價：{r['ai_stop_loss']}"
            )
            lines.append(f"   • 診斷：{r['ai_advice_summary']}")

    return _chunk_discord_messages(lines)


def _chunk_discord_messages(lines: list[str], limit: int = DISCORD_CHUNK_LIMIT) -> list[str]:
    messages: list[str] = []
    current: list[str] = []
    cur_len = 0
    for line in lines:
        add_len = len(line) + 1
        if current and cur_len + add_len > limit:
            messages.append("\n".join(current))
            current = [line]
            cur_len = len(line)
        else:
            current.append(line)
            cur_len += add_len
    if current:
        messages.append("\n".join(current))
    return messages


def post_to_taishin_discord(
    messages: list[str],
    *,
    channel_id: str | None = None,
    bot_token: str | None = None,
) -> int:
    """Post messages to `TAISHIN_ALERT_CHANNEL_ID` (fallback `STOCK_CHANNEL_ID`)."""
    resolved_channel = (
        channel_id
        or (os.getenv("TAISHIN_ALERT_CHANNEL_ID") or "").strip()
        or (os.getenv("STOCK_CHANNEL_ID") or "").strip()
    )
    resolved_token = (
        bot_token
        or (os.getenv("DISCORD_TOKEN") or "").strip()
        or (os.getenv("BOT_TOKEN") or "").strip()
    )
    if not resolved_channel or not resolved_token:
        logger.warning("Discord channel or token not configured; skipping Discord notification.")
        return 0

    url = f"{DISCORD_API_BASE_URL}/channels/{resolved_channel}/messages"
    headers = {
        "Authorization": f"Bot {resolved_token}",
        "Content-Type": "application/json",
        "User-Agent": "DiscordBot (https://github.com/nick_chung0725/Discord_Service, 5.1.0)",
    }
    sent = 0
    first_msg_id: str | None = None
    for idx, content in enumerate(messages):
        payload: dict[str, Any] = {"content": content}
        if idx > 0 and first_msg_id:
            payload["message_reference"] = {"message_id": first_msg_id}
        req = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:  # noqa: S310
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
                if idx == 0 and isinstance(body, dict) and body.get("id"):
                    first_msg_id = str(body["id"])
                sent += 1
        except (HTTPError, URLError) as err:
            logger.error("Failed to post Taishin report to Discord: %s", err)
            break
    return sent


def sync_daily(
    *,
    client: TaishinClient,
    sheet_mgr: TaishinSheetManager | None,
    as_of: date | None = None,
    lookback_days: int = 7,
    run_ai: bool = True,
    post_discord: bool = True,
    dry_run: bool = False,
    reports_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute the daily accounting sync, holdings snapshot, and AI cost-basis diagnosis."""
    today = as_of or _today_in_taipei()
    start_dt = today - timedelta(days=lookback_days)
    now_iso = _now_iso_in_taipei()

    print(f"[sync-daily] 正在登入台新證券 Nova API 並同步帳務 (基準日: {today.isoformat()})...")
    client.ensure_logged_in()
    account_no = client.get_account_no_str()

    # 1. Sync recent 7 days of statements, fills, settlements & realized PnL
    print(f"[sync-daily] 抓取近 {lookback_days} 天對帳單、成交明細與已實現損益紀錄...")
    raw_stmt = client.fetch_account_statement(start_dt, today)
    raw_fills = client.fetch_filled_history(start_dt, today)
    raw_fill_details = client.fetch_filled_history_detail(start_dt, today)
    raw_pnl = client.fetch_realized_profit_and_losses(start_dt, today)
    raw_hist_settle = client.fetch_history_settlement(start_dt, today)
    raw_today_settle = client.fetch_today_settlement()

    stmt_rows = [
        normalize_statement_record(r, source_api="STATEMENT", default_account_no=account_no, synced_at=now_iso)
        for r in raw_stmt
    ]
    fill_rows = [
        normalize_statement_record(
            r, source_api="FILLED_HISTORY", default_account_no=account_no, synced_at=now_iso
        )
        for r in [*raw_fills, *raw_fill_details]
    ]
    recent_statements, _ = merge_statement_and_fills(stmt_rows, fill_rows)

    today_settle_rows = [
        normalize_settlement_or_pnl_record(
            r, record_type="TODAY_SETTLEMENT", synced_at=now_iso
        )
        for r in raw_today_settle
    ]
    hist_settle_rows = [
        normalize_settlement_or_pnl_record(
            r, record_type="HISTORY_SETTLEMENT", synced_at=now_iso
        )
        for r in raw_hist_settle
    ]
    pnl_rows = [
        normalize_settlement_or_pnl_record(
            r, record_type="REALIZED_PNL", synced_at=now_iso
        )
        for r in raw_pnl
    ]
    all_settlement_rows = [*today_settle_rows, *hist_settle_rows, *pnl_rows]

    existing_statements: list[dict[str, Any]] = []
    added_statements = 0
    added_settlements = 0
    if sheet_mgr is not None and not dry_run:
        print("[sync-daily] 寫入 Google Sheet 01_Account_Statement 與 03_Settlement_And_PnL...")
        added_statements = sheet_mgr.append_deduplicated_rows(
            STATEMENT_SHEET_NAME,
            recent_statements,
            sort_key="trade_date",
        )
        added_settlements = sheet_mgr.append_deduplicated_rows(
            SETTLEMENT_SHEET_NAME,
            all_settlement_rows,
            sort_key="record_date",
        )
        existing_statements = sheet_mgr.read_records(STATEMENT_SHEET_NAME)
    elif sheet_mgr is not None:
        try:
            existing_statements = sheet_mgr.read_records(STATEMENT_SHEET_NAME)
        except Exception:  # noqa: BLE001
            existing_statements = []

    combined_statements = [*existing_statements, *recent_statements]

    # 2. Fetch latest holdings (`inventories`) & cross-table technical / fundamental cache
    print("[sync-daily] 抓取即時庫存 (inventories) 與跨表歷史加權成本...")
    raw_inventories = client.fetch_inventories()
    tech_map, market_regime = load_local_technical_context(reports_dir=reports_dir, as_of=today)
    holding_stock_ids = {
        clean_leading_zero_code(_pick_first(inv, "stock_no", "symbol", "stock_id", "code", default=""))
        for inv in raw_inventories
    } - {""}
    public_cache = load_public_watchlist_cache(holding_stock_ids)

    holdings_rows = build_portfolio_holdings_rows(
        raw_inventories,
        statement_records=combined_statements,
        tech_map=tech_map,
        public_cache=public_cache,
        snapshot_date=today,
        updated_at=now_iso,
    )

    # 3. AI Diagnosis (AI_MODEL_MID: Google AI Studio -> fallback Vertex AI)
    portfolio_overview = ""
    model_version = ""
    if run_ai and holdings_rows:
        print(f"[sync-daily] 正在調用 AI (Gemini) 進行 18 檔持股成本安全墊與均線健診分析（大約需 10~25 秒）...")
        try:
            holdings_rows, portfolio_overview, model_version = asyncio.run(
                run_portfolio_ai_diagnosis(
                    holdings_rows,
                    public_cache=public_cache,
                    recent_statements=combined_statements,
                    market_regime=market_regime,
                )
            )
        except Exception as err:  # noqa: BLE001
            logger.warning("AI portfolio diagnosis failed; keeping rule-based fallback advice: %s", err)
            portfolio_overview = f"AI 診斷暫時無法連線（已套用量化均線保本防線規則）：{err}"

    # 4. Overwrite `02_Portfolio_Holdings`
    if sheet_mgr is not None and not dry_run:
        print("[sync-daily] 覆寫 Google Sheet 02_Portfolio_Holdings 最新庫存狀態...")
        sheet_mgr.overwrite_tab(HOLDINGS_SHEET_NAME, holdings_rows)

    # 5. Format & push report
    messages = format_daily_sync_discord_report(
        as_of=today,
        holdings_rows=holdings_rows,
        added_statements=added_statements,
        added_settlements=added_settlements,
        portfolio_overview=portfolio_overview,
        model_version=model_version,
        market_regime=market_regime,
    )
    print("\n\n".join(messages))

    sent_discord = 0
    if post_discord and not dry_run:
        print("[sync-daily] 推播持股健診與帳務報告至 Discord...")
        sent_discord = post_to_taishin_discord(messages)

    flush_bq_archives()

    return {
        "date": today.isoformat(),
        "login_count": client.login_count,
        "added_statements": added_statements,
        "added_settlements": added_settlements,
        "holdings_count": len(holdings_rows),
        "holdings": holdings_rows,
        "messages": messages,
        "sent_discord": sent_discord,
    }


# --------------------------------------------------------------------------- #
# Section 4.3: 0050 Smart Weekly Dip-Buying DCA Engine (`eval-dca-0050`)
# --------------------------------------------------------------------------- #
def compute_0050_technical_indicators(price_df: pd.DataFrame) -> dict[str, float]:
    """Compute close, intraday_low, MA17, MA45, RSI(14), KD_K(9,3,3), bias_ma17_pct, and 10d high drop %."""
    if price_df.empty:
        raise TaishinPortfolioError("0050 價格資料為空，無法計算技術指標。")

    df = price_df.copy()
    if "date" in df.columns:
        df = df.sort_values("date").reset_index(drop=True)

    closes = pd.to_numeric(df["close"], errors="coerce").dropna()
    if closes.empty:
        raise TaishinPortfolioError("0050 缺少有效收盤價。")

    highs = (
        pd.to_numeric(df["max"], errors="coerce")
        if "max" in df.columns
        else (pd.to_numeric(df["high"], errors="coerce") if "high" in df.columns else closes)
    )
    lows = (
        pd.to_numeric(df["min"], errors="coerce")
        if "min" in df.columns
        else (pd.to_numeric(df["low"], errors="coerce") if "low" in df.columns else closes)
    )

    close_price = float(closes.iloc[-1])
    intraday_low = float(lows.dropna().iloc[-1]) if not lows.dropna().empty else close_price
    ma17 = float(closes.tail(17).mean())
    ma45 = float(closes.tail(45).mean())
    bias_ma17_pct = ((close_price - ma17) / ma17 * 100.0) if ma17 > 0 else 0.0

    recent_10d_high = float(highs.tail(10).max()) if not highs.tail(10).dropna().empty else float(closes.tail(10).max())
    ref_low = min(close_price, intraday_low)
    drop_10d_pct = ((recent_10d_high - ref_low) / recent_10d_high * 100.0) if recent_10d_high > 0 else 0.0

    # RSI(14) (Wilder EMA, aligned with finmind_stock_scanner.add_momentum_indicators)
    rsi_14 = _compute_wilder_rsi14(closes)

    # KD_K (9-day RSV, 1/3 smoothing)
    k_val = 50.0
    for idx in range(len(closes)):
        win_start = max(0, idx - 8)
        w_high = float(highs.iloc[win_start : idx + 1].max())
        w_low = float(lows.iloc[win_start : idx + 1].min())
        c_val = float(closes.iloc[idx])
        rsv = ((c_val - w_low) / (w_high - w_low) * 100.0) if w_high > w_low else 50.0
        k_val = (2.0 / 3.0) * k_val + (1.0 / 3.0) * rsv

    return {
        "close_price": round(close_price, 2),
        "intraday_low": round(intraday_low, 2),
        "ma17": round(ma17, 2),
        "ma45": round(ma45, 2),
        "rsi_14": round(float(rsi_14), 2),
        "kd_k": round(float(k_val), 2),
        "bias_ma17_pct": round(bias_ma17_pct, 2),
        "drop_10d_pct": round(drop_10d_pct, 2),
    }


def evaluate_0050_dip_decision(
    metrics: Mapping[str, float],
    *,
    eval_date: date,
    already_bought_this_week: bool,
    weekly_budget_twd: float = DEFAULT_DCA_0050_WEEKLY_BUDGET_TWD,
    market_margin_chg_1d_yi: float | None = None,
    market_margin_chg_5d_yi: float | None = None,
) -> dict[str, Any]:
    """Calculate `dip_score` (0~100), determine whether to trigger 0050 DCA buy, and compute share quantity."""
    close_price = _to_float(metrics.get("close_price"), 0.0)
    intraday_low = _to_float(metrics.get("intraday_low"), close_price)
    ma17 = _to_float(metrics.get("ma17"), close_price)
    ma45 = _to_float(metrics.get("ma45"), close_price)
    rsi_14 = _to_float(metrics.get("rsi_14"), 50.0)
    kd_k = _to_float(metrics.get("kd_k"), 50.0)
    bias_ma17_pct = _to_float(metrics.get("bias_ma17_pct"), 0.0)
    drop_10d_pct = _to_float(metrics.get("drop_10d_pct"), 0.0)

    # Check the 4 Mon-Thu dip triggers
    triggers: list[str] = []
    score = 20

    if bias_ma17_pct <= DCA_MA17_NEG_BIAS_TRIGGER_PCT:
        triggers.append(f"跌破17MA負乖離({bias_ma17_pct:.2f}%<=-1.5%)")
        score += min(30, int(round(abs(bias_ma17_pct) * 10)))

    ref_low = min(close_price, intraday_low)
    if ma45 > 0 and (ref_low <= ma45 * 1.005 or close_price <= ma45 * 1.005):
        triggers.append(f"回踩45MA季線({ma45:.2f})")
        score += 25

    if rsi_14 <= DCA_RSI14_TRIGGER or kd_k <= DCA_KDK_TRIGGER:
        triggers.append(f"指標超賣(RSI={rsi_14:.1f}/K={kd_k:.1f})")
        score += 25

    if drop_10d_pct >= DCA_10D_DROP_TRIGGER_PCT:
        triggers.append(f"近10日高點回落({drop_10d_pct:.2f}%>=2.5%)")
        score += min(20, int(round(drop_10d_pct * 5)))

    # v5.5.0 大盤恐慌殺融資加碼觸發
    if (
        (market_margin_chg_1d_yi is not None and market_margin_chg_1d_yi <= -40.0)
        or (market_margin_chg_5d_yi is not None and market_margin_chg_5d_yi <= -90.0)
    ):
        if market_margin_chg_1d_yi is not None and market_margin_chg_1d_yi <= -40.0:
            triggers.append(f"大盤融資斷頭清洗(單日{market_margin_chg_1d_yi:+.0f}億)")
        else:
            triggers.append(f"大盤融資斷頭清洗(5日{market_margin_chg_5d_yi:+.0f}億)")
        score += 15

    dip_score = max(0, min(100, score))
    iso_cal = eval_date.isocalendar()
    iso_year_week = f"{iso_cal.year:04d}-W{iso_cal.week:02d}"
    weekday = eval_date.weekday()  # 0=Mon .. 4=Fri

    should_buy = False
    if already_bought_this_week:
        trigger_reason = "本週已完成買進，跳過重複扣款"
    elif weekday < 4 and triggers:
        should_buy = True
        trigger_reason = "🎯 觸發低點訊號：" + "、".join(triggers)
    elif weekday == 4:
        should_buy = True
        if triggers:
            trigger_reason = "🎯 週五低點觸發：" + "、".join(triggers)
        else:
            trigger_reason = "📅 週五保底定投（週一至週四未觸發低點）"
    else:
        trigger_reason = "⏳ 尚未出現低點訊號，持續觀望等待"

    # Scale shares by 0.6x ~ 1.5x based on dip_score (0~100)
    multiplier = DCA_MIN_MULTIPLIER + (dip_score / 100.0) * (DCA_MAX_MULTIPLIER - DCA_MIN_MULTIPLIER)
    multiplier = max(DCA_MIN_MULTIPLIER, min(DCA_MAX_MULTIPLIER, round(multiplier, 2)))
    order_qty_shares = (
        max(1, int(round((weekly_budget_twd * multiplier) / close_price)))
        if (should_buy and close_price > 0)
        else 0
    )

    return {
        "iso_year_week": iso_year_week,
        "eval_date": eval_date.isoformat(),
        "close_price": close_price,
        "intraday_low": intraday_low,
        "ma17": ma17,
        "ma45": ma45,
        "rsi_14": rsi_14,
        "kd_k": kd_k,
        "bias_ma17_pct": bias_ma17_pct,
        "dip_score": dip_score,
        "multiplier": multiplier,
        "should_buy": should_buy,
        "trigger_reason": trigger_reason,
        "already_bought_this_week": bool(already_bought_this_week),
        "order_qty_shares": order_qty_shares,
        "order_price": close_price,
    }


def _check_already_bought_0050_this_week(
    sheet_mgr: TaishinSheetManager | None,
    iso_year_week: str,
    eval_date: date,
) -> bool:
    if sheet_mgr is None:
        return False
    try:
        tracker_rows = sheet_mgr.read_records(DCA_0050_SHEET_NAME)
        for r in tracker_rows:
            if (
                str(r.get("iso_year_week", "")).strip() == iso_year_week
                and str(r.get("eval_date", "")).strip() != eval_date.isoformat()
                and _to_int(r.get("order_qty_shares", 0)) > 0
            ):
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _load_0050_price_history(
    reports_dir: Path | None = None,
    as_of: date | None = None,
) -> pd.DataFrame:
    """Load 0050 daily prices from local `finmind_reports/daily/*_prices.csv` or FinMind fallback."""
    target_date = as_of or _today_in_taipei()
    root = reports_dir or Path(os.getenv("FINMIND_REPORTS_DIR") or "finmind_reports")
    daily_dir = root / "daily"
    if daily_dir.is_dir():
        candidates = sorted(daily_dir.glob("*_prices.csv"))
        if candidates:
            try:
                df = pd.read_csv(candidates[-1], dtype={"stock_id": str})
                sub = df.loc[df["stock_id"].astype(str).str.strip() == DCA_0050_SYMBOL].copy()
                if not sub.empty:
                    return sub
            except Exception:  # noqa: BLE001
                pass

    # Fallback to FinMind TaiwanStockPrice for 0050
    from FinMind.data import DataLoader

    loader = DataLoader()
    token = (os.getenv("FINMIND_API_TOKEN") or "").strip()
    if token:
        loader.login_by_token(api_token=token)
    start_str = (target_date - timedelta(days=120)).isoformat()
    df = loader.taiwan_stock_daily(
        stock_id=DCA_0050_SYMBOL,
        start_date=start_str,
        end_date=target_date.isoformat(),
    )
    return df


def eval_dca_0050(
    *,
    client: TaishinClient | None = None,
    sheet_mgr: TaishinSheetManager | None = None,
    price_df: pd.DataFrame | None = None,
    eval_date: date | None = None,
    already_bought_override: bool | None = None,
    enable_trading: bool | None = None,
    confirm_live_order: bool = False,
    weekly_budget_twd: float | None = None,
    post_discord: bool = True,
    dry_run: bool = False,
    reports_dir: Path | None = None,
) -> dict[str, Any]:
    """Run the 0050 Smart Weekly DCA evaluation and optional intraday-odd order placement."""
    today = eval_date or _today_in_taipei()
    iso_cal = today.isocalendar()
    iso_year_week = f"{iso_cal.year:04d}-W{iso_cal.week:02d}"

    budget = (
        weekly_budget_twd
        if weekly_budget_twd is not None
        else _to_float(os.getenv("DCA_0050_WEEKLY_BUDGET_TWD"), DEFAULT_DCA_0050_WEEKLY_BUDGET_TWD)
    )
    trading_enabled = (
        enable_trading
        if enable_trading is not None
        else (os.getenv("TAISHIN_ENABLE_TRADING", "false").strip().lower() == "true")
    )

    df_0050 = price_df if price_df is not None else _load_0050_price_history(reports_dir=reports_dir, as_of=today)
    metrics = compute_0050_technical_indicators(df_0050)

    already_bought = (
        already_bought_override
        if already_bought_override is not None
        else _check_already_bought_0050_this_week(sheet_mgr, iso_year_week, today)
    )

    # Try to load recent market margin changes from history
    m_1d, m_5d = None, None
    m_hist_file = (reports_dir or Path("finmind_reports")) / ".state" / "market_margin_history.json"
    if m_hist_file.is_file():
        try:
            m_hist_data = json.loads(m_hist_file.read_text(encoding="utf-8"))
            if isinstance(m_hist_data, dict) and m_hist_data:
                sorted_d = sorted(m_hist_data.keys())
                today_k = today.isoformat()
                cur_i = sorted_d.index(today_k) if today_k in sorted_d else len(sorted_d) - 1
                cur_rec = m_hist_data[sorted_d[cur_i]]
                cur_tot = float(cur_rec.get("total_margin_yi") or 0.0)
                if cur_rec.get("margin_chg_1d_yi") is not None:
                    m_1d = round(float(cur_rec["margin_chg_1d_yi"]), 2)
                elif cur_i >= 1:
                    m_1d = round(cur_tot - float(m_hist_data[sorted_d[cur_i - 1]].get("total_margin_yi") or 0.0), 2)
                if cur_i >= 5:
                    m_5d = round(cur_tot - float(m_hist_data[sorted_d[cur_i - 5]].get("total_margin_yi") or 0.0), 2)
                elif cur_i > 0:
                    m_5d = round(cur_tot - float(m_hist_data[sorted_d[0]].get("total_margin_yi") or 0.0), 2)
        except Exception:
            pass

    decision = evaluate_0050_dip_decision(
        metrics,
        eval_date=today,
        already_bought_this_week=already_bought,
        weekly_budget_twd=budget,
        market_margin_chg_1d_yi=m_1d,
        market_margin_chg_5d_yi=m_5d,
    )

    order_mode = "DRY_RUN"
    order_no = "NONE"
    if decision["should_buy"] and decision["order_qty_shares"] > 0:
        if trading_enabled and confirm_live_order and not dry_run:
            active_client = client or TaishinClient()
            order_res = active_client.place_0050_intraday_odd_order(
                qty_shares=decision["order_qty_shares"],
                price=decision["order_price"],
                enable_trading=True,
                confirm_live_order=True,
            )
            order_mode = str(order_res.get("order_mode", "LIVE_ORDER"))
            order_no = str(order_res.get("order_no", "LIVE_SUBMITTED"))
        else:
            order_mode = "DRY_RUN"
            order_no = "DRY_RUN"

    tracker_row = {
        "iso_year_week": decision["iso_year_week"],
        "eval_date": decision["eval_date"],
        "close_price": decision["close_price"],
        "intraday_low": decision["intraday_low"],
        "ma17": decision["ma17"],
        "ma45": decision["ma45"],
        "rsi_14": decision["rsi_14"],
        "kd_k": decision["kd_k"],
        "bias_ma17_pct": decision["bias_ma17_pct"],
        "dip_score": decision["dip_score"],
        "trigger_reason": decision["trigger_reason"],
        "already_bought_this_week": "TRUE" if decision["already_bought_this_week"] else "FALSE",
        "order_mode": order_mode,
        "order_qty_shares": decision["order_qty_shares"],
        "order_price": decision["order_price"] if decision["order_qty_shares"] > 0 else 0.0,
        "order_no": order_no,
        "updated_at": _now_iso_in_taipei(),
    }

    if sheet_mgr is not None and not dry_run:
        sheet_mgr.append_deduplicated_rows(DCA_0050_SHEET_NAME, [tracker_row])

    # SASD v6.3.0 §7.4：先加密發布 MY_STOCK、後推播 Discord（非阻塞降級）
    if not dry_run:
        try:
            from my_stock_publisher import (
                PHASE_DCA_0050_EVAL,
                is_my_stock_publish_enabled,
                publish_my_stock_portal,
            )

            if is_my_stock_publish_enabled():
                publish_my_stock_portal(
                    phase=PHASE_DCA_0050_EVAL,
                    trade_date=today,
                    sheet_mgr=sheet_mgr,
                    reports_dir=reports_dir,
                )
        except Exception as pub_err:  # noqa: BLE001
            logger.warning("MY_STOCK publish skipped during eval-dca-0050: %s", pub_err)

    msg = (
        f"📈 【0050 每週智慧尋底定投評估】({today.isoformat()} / {iso_year_week})\n"
        f"• 現價：{decision['close_price']}（盤中低點 {decision['intraday_low']}）｜"
        f"17MA：{decision['ma17']}（乖離 {decision['bias_ma17_pct']:+.2f}%）｜45MA：{decision['ma45']}\n"
        f"• 指標：RSI(14)={decision['rsi_14']:.1f} ｜ KD_K={decision['kd_k']:.1f} ｜ "
        f"低點評分 (Dip Score)：{decision['dip_score']}/100（權重 {decision['multiplier']:.2f}x）\n"
        f"• 判定結果：{decision['trigger_reason']}\n"
        f"• 執行模式：{order_mode} ｜ 建議買進股數：{decision['order_qty_shares']} 股 "
        f"@ {decision['order_price']} 元（委託單號：{order_no}）"
    )
    dca_messages = _prepend_my_stock_link([msg])
    print("\n\n".join(dca_messages))

    if post_discord and not dry_run:
        post_to_taishin_discord(dca_messages)

    return {
        **decision,
        "order_mode": order_mode,
        "order_no": order_no,
        "tracker_row": tracker_row,
        "message": msg,
    }


# --------------------------------------------------------------------------- #
# Section 4.4: Position Thesis Memory, Style B Gatekeeper, Attribution & Battle Brief Engine
# --------------------------------------------------------------------------- #
def extract_first_price(value: Any, default: float = 0.0) -> float:
    """Extract the primary numeric price from free-form text like '1,020 元 (17MA+12%)' or '收盤-4% (95.2元)'.

    Strips moving-average tokens (e.g. '17MA', 'MA45'), percentage tokens ('+12%', '-4%'),
    date/quarter tokens ('2026Q3', '2026-10'), and day/multiplier counts ('20日', '1.5倍')
    so non-price numbers are never mistaken for prices.
    """
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        if math.isnan(value) or math.isinf(value) or value <= 0:
            return default
        return round(float(value), 2)

    text = str(value).strip()
    if not text:
        return default

    # Fast path for pure numeric string
    pure = text.replace(",", "").strip()
    try:
        num = float(pure)
        return round(num, 2) if num > 0 else default
    except ValueError:
        pass

    cleaned = text.replace(",", "")
    # Strip dates / quarters first
    cleaned = re.sub(r"\b20\d{2}\s*Q[1-4]\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b20\d{2}[-/]\d{1,2}(?:[-/]\d{1,2})?\b", " ", cleaned)
    # Strip MA tokens like 17MA, 45MA, MA17, MA117, 17/45MA
    cleaned = re.sub(r"\b\d+(?:/\d+)?\s*MA\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bMA\s*\d+\b", " ", cleaned, flags=re.IGNORECASE)
    # Strip percentages like +12%, -4.5%
    cleaned = re.sub(r"[+-]?\d+(?:\.\d+)?\s*%", " ", cleaned)
    # Strip durations / multipliers / lot counts like 5~20日, 60日, 18倍, 1.5x, 500張
    cleaned = re.sub(r"\d+(?:~\d+)?(?:\.\d+)?\s*(?:日|天|週|季|年|倍|張|[xX])\b", " ", cleaned)

    # Prefer numbers explicitly followed by '元' first
    m_yuan = re.search(r"(?<![A-Za-z0-9_-])(\d+(?:\.\d+)?)\s*元", cleaned)
    if m_yuan:
        val = _to_float(m_yuan.group(1), 0.0)
        if val > 0:
            return round(val, 2)

    m_any = re.search(r"(?<![A-Za-z0-9_-])(\d+(?:\.\d+)?)", cleaned)
    if m_any:
        val = _to_float(m_any.group(1), 0.0)
        if val > 0:
            return round(val, 2)
    return default


def compute_holding_waves_from_statements(
    statements: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Replay historical statements chronologically to identify each stock's current holding wave.

    Whenever running share balance drops to 0 and later increases > 0 on a BUY, a new wave begins
    with a fresh `opened_date`, `initial_qty`, `peak_qty`, and merged same-day buy/sell batch logs.
    """
    sorted_rows = sorted(
        statements,
        key=lambda r: (str(r.get("trade_date", "")), str(r.get("order_no", ""))),
    )
    waves: dict[str, dict[str, Any]] = {}

    for r in sorted_rows:
        stock_no = clean_leading_zero_code(r.get("stock_no", ""))
        if not stock_no:
            continue
        action = str(r.get("action", "")).upper()
        qty = _to_int(r.get("filled_qty", 0))
        price = _to_float(r.get("filled_price", 0.0))
        t_date = str(r.get("trade_date", "")).strip()
        if qty <= 0:
            continue

        state = waves.setdefault(
            stock_no,
            {
                "opened_date": "",
                "initial_qty": 0,
                "peak_qty": 0,
                "running_qty": 0,
                "running_cost": 0.0,
                "last_buy_date": "",
                "last_sell_date": "",
                "buys_by_date": {},
                "sells_by_date": {},
                "buy_batches": [],
                "buy_batch_count": 0,
                "wave_buy_log": "",
                "wave_realized_pnl": 0,
                "wave_trim_count": 0,
                "wave_realized_log": "",
                "wave_net_breakeven_price": 0.0,
            },
        )
        if action == "BUY":
            gross_buy = qty * price if price > 0 else 0.0
            raw_buy_fee = _to_float(r.get("fee"), 0.0)
            buy_fee = raw_buy_fee if raw_buy_fee > 0 else (gross_buy * STANDARD_FEE_RATE if gross_buy > 0 else 0.0)
            total_buy_cost = gross_buy + buy_fee if gross_buy > 0 else 0.0
            if state["running_qty"] <= 0:
                state["opened_date"] = t_date
                state["initial_qty"] = qty
                state["peak_qty"] = qty
                state["running_qty"] = qty
                state["running_cost"] = total_buy_cost
                state["buys_by_date"] = {}
                state["sells_by_date"] = {}
                state["wave_realized_pnl"] = 0
                state["wave_trim_count"] = 0
            else:
                if t_date == state["opened_date"]:
                    state["initial_qty"] += qty
                state["running_qty"] += qty
                if total_buy_cost > 0:
                    state["running_cost"] += total_buy_cost
                state["peak_qty"] = max(state["peak_qty"], state["running_qty"])
            if t_date:
                b_slot = state["buys_by_date"].setdefault(t_date, {"qty": 0, "cost": 0.0})
                b_slot["qty"] += qty
                if gross_buy > 0:
                    b_slot["cost"] += gross_buy
            state["last_buy_date"] = t_date
        elif action == "SELL":
            cur_q = state["running_qty"]
            if cur_q > 0:
                avg_p = (state["running_cost"] / cur_q) if cur_q > 0 else 0.0
                sold_q = min(cur_q, qty)
                rem_q = max(0, cur_q - qty)
                state["running_qty"] = rem_q
                state["running_cost"] = rem_q * avg_p
                if rem_q == 0:
                    state["opened_date"] = ""
                    state["initial_qty"] = 0
                    state["peak_qty"] = 0
                    state["buys_by_date"] = {}
                    state["sells_by_date"] = {}
                    state["wave_realized_pnl"] = 0
                    state["wave_trim_count"] = 0
                elif t_date:
                    s_slot = state["sells_by_date"].setdefault(t_date, {"qty": 0, "proceeds": 0.0, "est_pnl": 0.0})
                    s_slot["qty"] += sold_q
                    if price > 0:
                        gross_s = sold_q * price
                        s_slot["proceeds"] += gross_s
                        if avg_p > 0:
                            tax_rate = STANDARD_ETF_TAX_RATE if stock_no.startswith("00") else STANDARD_STOCK_TAX_RATE
                            scale = (sold_q / qty) if qty > 0 else 1.0
                            raw_sell_fee = _to_float(r.get("fee"), 0.0)
                            raw_sell_tax = _to_float(r.get("tax"), 0.0)
                            sell_fee = (raw_sell_fee * scale) if raw_sell_fee > 0 else (gross_s * STANDARD_FEE_RATE)
                            sell_tax = (raw_sell_tax * scale) if raw_sell_tax > 0 else (gross_s * tax_rate)
                            # `avg_p` 已含買進手續費，此處僅扣除賣出手續費與證交稅避免重複計費
                            est_pnl = gross_s - (sold_q * avg_p) - sell_fee - sell_tax
                            s_slot["est_pnl"] = float(s_slot.get("est_pnl", 0.0)) + est_pnl
                            state["wave_realized_pnl"] = int(round(state["wave_realized_pnl"] + est_pnl))
            state["last_sell_date"] = t_date

    for stock_no, state in waves.items():
        buys_map = state.get("buys_by_date") or {}
        sells_map = state.get("sells_by_date") or {}
        buy_batches: list[dict[str, Any]] = []
        batch_parts: list[str] = []
        for idx, (b_date, b_info) in enumerate(sorted(buys_map.items()), start=1):
            b_qty = int(b_info.get("qty", 0))
            b_cost = float(b_info.get("cost", 0.0))
            b_avg = round(b_cost / b_qty, 2) if (b_qty > 0 and b_cost > 0) else 0.0
            buy_batches.append({"batch_no": idx, "date": b_date, "qty": b_qty, "avg_price": b_avg})
            batch_parts.append(f"第{idx}批({b_date}) 買 {b_qty:,} 股 @ {b_avg} 元")

        sell_parts: list[str] = []
        realized_parts: list[str] = []
        for s_date, s_info in sorted(sells_map.items()):
            s_qty = int(s_info.get("qty", 0))
            s_proc = float(s_info.get("proceeds", 0.0))
            s_avg = round(s_proc / s_qty, 2) if (s_qty > 0 and s_proc > 0) else 0.0
            s_pnl = int(round(float(s_info.get("est_pnl", 0.0))))
            sell_parts.append(f"{s_date} 賣 {s_qty:,} 股 @ {s_avg} 元")
            realized_parts.append(f"{s_date} 賣 {s_qty:,}股@{s_avg}（估實現 {s_pnl:+,} 元）")

        state["buy_batches"] = buy_batches
        state["buy_batch_count"] = len(buy_batches)
        state["wave_trim_count"] = len(sells_map)
        run_q = int(state.get("running_qty", 0))
        run_c = float(state.get("running_cost", 0.0))
        real_pnl = int(state.get("wave_realized_pnl", 0))
        if run_q > 0 and run_c > 0:
            tax_rate = STANDARD_ETF_TAX_RATE if stock_no.startswith("00") else STANDARD_STOCK_TAX_RATE
            net_sell_factor = max(0.5, 1.0 - STANDARD_FEE_RATE - tax_rate)
            net_be = max(0.01, (run_c - real_pnl) / (run_q * net_sell_factor))
            state["wave_net_breakeven_price"] = round(net_be, 2)
        else:
            state["wave_net_breakeven_price"] = 0.0
        if realized_parts:
            state["wave_realized_log"] = (
                f"本波段已減碼 {len(realized_parts)} 批：" + "、".join(realized_parts)
                + f"｜累計估實現損益 {real_pnl:+,} 元｜剩餘 {run_q:,} 股之波段淨損益兩平價 {state['wave_net_breakeven_price']:.2f} 元"
            )
        else:
            state["wave_realized_log"] = ""
        if batch_parts:
            log_txt = f"已買 {len(batch_parts)} 批：" + " ➔ ".join(batch_parts)
            if sell_parts:
                log_txt += "｜已減碼：" + "、".join(sell_parts)
            state["wave_buy_log"] = log_txt
        else:
            state["wave_buy_log"] = ""

    return waves


def _resolve_wave_buy_log(
    existing_wave_buy_log: Any,
    wave_state: Mapping[str, Any] | None,
    *,
    opened_date: str,
    initial_qty: int,
    current_qty: int,
    avg_cost_price: float,
) -> str:
    """Resolve or merge `wave_buy_log` across existing memory card and statement replay (tolerant of 7-day window)."""
    existing_txt = str(existing_wave_buy_log or "").strip()
    w = wave_state or {}
    w_log = str(w.get("wave_buy_log") or "").strip()
    w_opened = str(w.get("opened_date") or "").strip()

    if w_log and (not existing_txt or w_opened == opened_date):
        return w_log

    # Merge any batches parsed from existing_txt with new batches in w
    merged_by_date: dict[str, tuple[int, float]] = {}
    for m in re.finditer(r"第\d+批\((\d{4}-\d{2}-\d{2})\)\s*買\s*([\d,]+)\s*股\s*@\s*([\d.]+)\s*元", existing_txt):
        d_str = m.group(1)
        q_val = _to_int(m.group(2), 0)
        p_val = _to_float(m.group(3), 0.0)
        if d_str and q_val > 0 and (not opened_date or d_str >= opened_date):
            merged_by_date[d_str] = (q_val, p_val)

    for b in w.get("buy_batches") or []:
        if not isinstance(b, Mapping):
            continue
        d_str = str(b.get("date") or "").strip()
        q_val = _to_int(b.get("qty"), 0)
        p_val = _to_float(b.get("avg_price"), 0.0)
        if d_str and q_val > 0 and (not opened_date or d_str >= opened_date):
            merged_by_date[d_str] = (q_val, p_val)

    if merged_by_date:
        parts = [
            f"第{idx}批({d_str}) 買 {q_val:,} 股 @ {p_val} 元"
            for idx, (d_str, (q_val, p_val)) in enumerate(sorted(merged_by_date.items()), start=1)
        ]
        log_txt = f"已買 {len(parts)} 批：" + " ➔ ".join(parts)
        if "｜已減碼：" in w_log:
            log_txt += "｜已減碼：" + w_log.split("｜已減碼：", 1)[1]
        elif "｜已減碼：" in existing_txt:
            log_txt += "｜已減碼：" + existing_txt.split("｜已減碼：", 1)[1]
        return log_txt

    if existing_txt:
        return existing_txt

    qty_val = max(initial_qty, current_qty, 0)
    if opened_date and qty_val > 0:
        return f"已買 1 批：第1批({opened_date}) 買 {qty_val:,} 股 @ {round(avg_cost_price, 2)} 元"
    return ""


def load_public_picks_for_attribution(
    *,
    reports_dir: Path | None = None,
) -> dict[str, Any]:
    """Read `AI_Daily_Picks`, `Rebound_Watchlist`, and `00_Watchlist_Master` read-only for buy attribution."""
    ai_daily_picks: list[dict[str, Any]] = []
    rebound_watchlist: list[dict[str, Any]] = []
    watchlist_master: dict[str, dict[str, str]] = {}

    public_sheet_id = (os.getenv("GSHEET_SPREADSHEET_ID") or "").strip()
    creds_path = (os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or "certs/sheetbot.json").strip()
    if creds_path and Path(creds_path).is_file():
        pass
    elif Path("certs/sheetbot.json").is_file():
        creds_path = "certs/sheetbot.json"
    elif Path("sheetbot.json").is_file():
        creds_path = "sheetbot.json"

    if public_sheet_id and Path(creds_path).is_file():
        try:
            gc = gspread.service_account(filename=creds_path)
            sp = gc.open_by_key(public_sheet_id)

            def _read_ws_dicts(tab: str) -> list[dict[str, Any]]:
                try:
                    ws = sp.worksheet(tab)
                    rows = ws.get_all_values()
                except Exception:  # noqa: BLE001
                    return []
                if not rows or len(rows) < 2:
                    return []
                hdrs = [str(h).strip() for h in rows[0]]
                out: list[dict[str, Any]] = []
                for raw in rows[1:]:
                    padded = list(raw) + [""] * max(0, len(hdrs) - len(raw))
                    rec = {hdrs[i]: padded[i] for i in range(len(hdrs)) if hdrs[i]}
                    if any(v not in ("", None) for v in rec.values()):
                        out.append(rec)
                return out

            ai_daily_picks = _read_ws_dicts("AI_Daily_Picks")
            rebound_watchlist = _read_ws_dicts("Rebound_Watchlist")
            for rec in _read_ws_dicts("00_Watchlist_Master"):
                sid = clean_leading_zero_code(rec.get("stock_id", ""))
                if sid:
                    watchlist_master[sid] = {
                        "stock_name": str(rec.get("stock_name", "")).strip(),
                        "ai_summary_json": str(rec.get("ai_summary_json", "")).strip(),
                        "war_room_url": str(rec.get("war_room_url", "")).strip(),
                    }
        except Exception as err:  # noqa: BLE001
            logger.warning("Failed to read public GSheet picks for attribution: %s", err)

    # Supplement & enrich from local `finmind_reports/daily` JSON/CSV (preserves v7.0 Entry_Tranches & Committee Debate)
    root = reports_dir or Path(os.getenv("FINMIND_REPORTS_DIR") or "finmind_reports")
    daily_dir = root / "daily"
    if daily_dir.is_dir():
        def _compose_debate_summary(aud_rec: Mapping[str, Any]) -> str:
            sev = str(aud_rec.get("Red_Team_Severity") or "").strip().upper()
            deb = str(aud_rec.get("Committee_Debate_Summary") or "").strip()
            if sev and deb and sev not in deb:
                return f"[紅軍:{sev}] {deb}"
            return deb or (f"[紅軍:{sev}]" if sev else "")

        def _enrich_row_with_v70_audit(target_row: dict[str, Any], aud_rec: Mapping[str, Any]) -> None:
            if not aud_rec:
                return
            v70_fields = (
                "Execution_Playbook",
                "Playbook_Rationale",
                "Entry_Tranches",
                "Tier1_Entry_Price",
                "Tier2_Entry_Price",
                "Tier3_Entry_Price",
                "TP2_Target_Price",
                "TP1_Basis",
                "TP2_Basis",
                "SL_Basis",
                "RR_TP1",
                "RR_Blended",
                "SL_Distance_Pct",
                "Guard_Notes",
                "Red_Team_Severity",
                "Timing_Regime",
                "Overnight_Sensitivity",
                "Sub_Industry",
                "Beta_60d",
                "Stage1_Valuation_Band_Twd",
                "Generated_At",
            )
            for k in v70_fields:
                v = aud_rec.get(k)
                if v not in (None, "", []):
                    target_row[k] = v
            deb_txt = _compose_debate_summary(aud_rec)
            if deb_txt and not str(target_row.get("Committee_Debate_Summary") or "").strip():
                target_row["Committee_Debate_Summary"] = deb_txt
            # Also backfill standard audit columns if missing in Sheet
            for k in (
                "Audit_Grade",
                "Execution_Tactic",
                "Allocation_Weight_Pct",
                "Ideal_Buy_Or_Ref",
                "Chase_Limit_Price",
                "Hard_Stop_Loss",
                "TP1_Target_Or_POC",
                "Deterministic_RR",
                "Bear_Case_Warning",
                "Invalidation_Triggers",
                "RR_Math_Rationale",
                "Sizing_Note",
                "Tier1_Entry_Plan",
                "Tier2_Entry_Plan",
                "Tier3_Entry_Plan",
            ):
                val_k = aud_rec.get(k)
                if k == "Invalidation_Triggers" and isinstance(val_k, (list, tuple)):
                    val_k = "；".join(str(t) for t in val_k if str(t).strip())
                if target_row.get(k) in (None, "") and val_k not in (None, ""):
                    target_row[k] = val_k

        ai_picks_by_pk: dict[str, dict[str, Any]] = {}
        for r in ai_daily_picks:
            pk_ex = f"{r.get('scan_date')}_{clean_leading_zero_code(r.get('stock_id'))}"
            if pk_ex:
                ai_picks_by_pk[pk_ex] = r

        for rec_json in sorted(daily_dir.glob("*_ai_recommendations.json")):
            if rec_json.name.endswith("_rebound_ai_recommendations.json"):
                continue
            try:
                payload = json.loads(rec_json.read_text(encoding="utf-8"))
                scan_dt = str(payload.get("date") or rec_json.name.split("_")[0]).strip()
                payload_gen_at = str(payload.get("generated_at") or "").strip()
                dec = payload.get("decision") or {}
                cands = payload.get("candidates") or {}
                audit_map_top = payload.get("audit") if isinstance(payload.get("audit"), Mapping) else {}
                for pick in dec.get("top_picks") or []:
                    sid = clean_leading_zero_code(pick.get("stock_id", ""))
                    pk = f"{scan_dt}_{sid}"
                    if not sid:
                        continue
                    aud_rec = dict(
                        (
                            pick.get("audit")
                            if isinstance(pick.get("audit"), Mapping)
                            else (audit_map_top.get(sid) if isinstance(audit_map_top.get(sid), Mapping) else {})
                        )
                        or {}
                    )
                    if payload_gen_at and not aud_rec.get("Generated_At"):
                        aud_rec["Generated_At"] = payload_gen_at
                    if pk in ai_picks_by_pk:
                        _enrich_row_with_v70_audit(ai_picks_by_pk[pk], aud_rec)
                        continue
                    raw_trigs = aud_rec.get("Invalidation_Triggers", "")
                    trigs_txt = (
                        "；".join(str(t) for t in raw_trigs if str(t).strip())
                        if isinstance(raw_trigs, (list, tuple))
                        else str(raw_trigs or "").strip()
                    )
                    new_row: dict[str, Any] = {
                        "pk_key": pk,
                        "scan_date": scan_dt,
                        "rank": pick.get("rank", ""),
                        "category": "TOP_PICK",
                        "stock_id": sid,
                        "stock_name": pick.get("stock_name", ""),
                        "tactical_type": pick.get("tactical_type", ""),
                        "target_price_1": pick.get("target_price_1", ""),
                        "target_price_2": pick.get("target_price_2", ""),
                        "stop_loss_price": pick.get("stop_loss_price", ""),
                        "entry_thesis": pick.get("bull_thesis", ""),
                        "risk_note": pick.get("bear_case_and_invalidation", ""),
                        "Audit_Grade": aud_rec.get("Audit_Grade", ""),
                        "Execution_Tactic": aud_rec.get("Execution_Tactic", ""),
                        "Ideal_Buy_Or_Ref": aud_rec.get("Ideal_Buy_Or_Ref", ""),
                        "Chase_Limit_Price": aud_rec.get("Chase_Limit_Price", ""),
                        "Hard_Stop_Loss": aud_rec.get("Hard_Stop_Loss", ""),
                        "TP1_Target_Or_POC": aud_rec.get("TP1_Target_Or_POC", ""),
                        "Deterministic_RR": aud_rec.get("Deterministic_RR", ""),
                        "Bear_Case_Warning": aud_rec.get("Bear_Case_Warning", ""),
                        "Invalidation_Triggers": trigs_txt,
                        "Allocation_Weight_Pct": aud_rec.get("Allocation_Weight_Pct", ""),
                        "Tier1_Entry_Plan": aud_rec.get("Tier1_Entry_Plan", ""),
                        "Tier2_Entry_Plan": aud_rec.get("Tier2_Entry_Plan", ""),
                        "Tier3_Entry_Plan": aud_rec.get("Tier3_Entry_Plan", ""),
                    }
                    _enrich_row_with_v70_audit(new_row, aud_rec)
                    ai_daily_picks.append(new_row)
                    ai_picks_by_pk[pk] = new_row
                for idx, watch in enumerate(dec.get("watchlist") or [], start=1):
                    sid = clean_leading_zero_code(watch.get("stock_id", ""))
                    pk = f"{scan_dt}_{sid}"
                    if not sid or pk in ai_picks_by_pk:
                        continue
                    s1_raw = str((cands.get(sid) or {}).get("summary") or "")
                    s1_plan: dict[str, Any] = {}
                    try:
                        s1_obj = json.loads(s1_raw)
                        if isinstance(s1_obj, dict) and isinstance(s1_obj.get("trade_plan"), dict):
                            s1_plan = s1_obj["trade_plan"]
                    except Exception:  # noqa: BLE001
                        pass
                    watch_row = {
                        "pk_key": pk,
                        "scan_date": scan_dt,
                        "rank": f"W{idx}",
                        "category": "WATCHLIST",
                        "stock_id": sid,
                        "stock_name": watch.get("stock_name", ""),
                        "tactical_type": s1_plan.get("tactical_type", ""),
                        "target_price_1": s1_plan.get("target_price_1", ""),
                        "target_price_2": s1_plan.get("target_price_2", ""),
                        "stop_loss_price": s1_plan.get("stop_loss_price", ""),
                        "entry_thesis": watch.get("reason", ""),
                        "risk_note": s1_plan.get("invalidation", ""),
                    }
                    ai_daily_picks.append(watch_row)
                    ai_picks_by_pk[pk] = watch_row
            except Exception:  # noqa: BLE001
                continue

        reb_by_pk: dict[str, dict[str, Any]] = {}
        for r in rebound_watchlist:
            pk_ex = f"{r.get('scan_date')}_{clean_leading_zero_code(r.get('stock_id'))}"
            if pk_ex:
                reb_by_pk[pk_ex] = r

        for reb_csv in sorted(daily_dir.glob("*_rebound_signals.csv")):
            try:
                scan_dt = reb_csv.name.split("_rebound_signals.csv")[0]
                df_reb = pd.read_csv(reb_csv, dtype={"stock_id": str})
                for r in df_reb.to_dict("records"):
                    sid = clean_leading_zero_code(r.get("stock_id", ""))
                    pk = f"{scan_dt}_{sid}"
                    if not sid or pk in reb_by_pk:
                        continue
                    reb_row = {
                        "pk_key": pk,
                        "scan_date": scan_dt,
                        "stock_id": sid,
                        "stock_name": r.get("stock_name", ""),
                        "close_price": r.get("close", r.get("close_price", "")),
                        "high_60d": r.get("high_60d", ""),
                        "support_ma": r.get("support_ma", ""),
                        "support_price": r.get("support_price", ""),
                        "target_ma17": r.get("target_ma17", ""),
                        "potential_return_pct": r.get("potential_return_pct", ""),
                        "Audit_Grade": r.get("Audit_Grade", ""),
                        "Execution_Tactic": r.get("Execution_Tactic", ""),
                        "Ideal_Buy_Or_Ref": r.get("Ideal_Buy_Or_Ref", ""),
                        "Chase_Limit_Price": r.get("Chase_Limit_Price", ""),
                        "Hard_Stop_Loss": r.get("Hard_Stop_Loss", ""),
                        "TP1_Target_Or_POC": r.get("TP1_Target_Or_POC", ""),
                        "Deterministic_RR": r.get("Deterministic_RR", ""),
                        "Bear_Case_Warning": r.get("Bear_Case_Warning", ""),
                        "Invalidation_Triggers": r.get("Invalidation_Triggers", ""),
                        "Allocation_Weight_Pct": r.get("Allocation_Weight_Pct", ""),
                        "Tier1_Entry_Plan": r.get("Tier1_Entry_Plan", ""),
                        "Tier2_Entry_Plan": r.get("Tier2_Entry_Plan", ""),
                        "Tier3_Entry_Plan": r.get("Tier3_Entry_Plan", ""),
                    }
                    rebound_watchlist.append(reb_row)
                    reb_by_pk[pk] = reb_row
            except Exception:  # noqa: BLE001
                continue

        # Also read `*_rebound_ai_recommendations.json` to enrich Rebound picks with v7.0 Entry_Tranches & Debate!
        for reb_json in sorted(daily_dir.glob("*_rebound_ai_recommendations.json")):
            try:
                payload = json.loads(reb_json.read_text(encoding="utf-8"))
                scan_dt = str(payload.get("date") or reb_json.name.split("_")[0]).strip()
                payload_gen_at = str(payload.get("generated_at") or "").strip()
                dec = payload.get("decision") or {}
                audit_map_top = payload.get("audit") if isinstance(payload.get("audit"), Mapping) else {}
                for pick in dec.get("top_picks") or []:
                    sid = clean_leading_zero_code(pick.get("stock_id", ""))
                    pk = f"{scan_dt}_{sid}"
                    if not sid:
                        continue
                    aud_rec = dict(
                        (
                            pick.get("audit")
                            if isinstance(pick.get("audit"), Mapping)
                            else (audit_map_top.get(sid) if isinstance(audit_map_top.get(sid), Mapping) else {})
                        )
                        or {}
                    )
                    if payload_gen_at and not aud_rec.get("Generated_At"):
                        aud_rec["Generated_At"] = payload_gen_at
                    if pk in reb_by_pk:
                        _enrich_row_with_v70_audit(reb_by_pk[pk], aud_rec)
                        if pick.get("target_price_2") and not reb_by_pk[pk].get("target_price_2"):
                            reb_by_pk[pk]["target_price_2"] = pick.get("target_price_2")
                        if pick.get("bull_thesis") and not reb_by_pk[pk].get("entry_thesis"):
                            reb_by_pk[pk]["entry_thesis"] = pick.get("bull_thesis")
                        continue
                    raw_trigs = aud_rec.get("Invalidation_Triggers", "")
                    trigs_txt = (
                        "；".join(str(t) for t in raw_trigs if str(t).strip())
                        if isinstance(raw_trigs, (list, tuple))
                        else str(raw_trigs or "").strip()
                    )
                    new_reb: dict[str, Any] = {
                        "pk_key": pk,
                        "scan_date": scan_dt,
                        "rank": pick.get("rank", ""),
                        "stock_id": sid,
                        "stock_name": pick.get("stock_name", ""),
                        "tactical_type": pick.get("tactical_type", ""),
                        "target_price_1": pick.get("target_price_1", ""),
                        "target_price_2": pick.get("target_price_2", ""),
                        "stop_loss_price": pick.get("stop_loss_price", ""),
                        "entry_thesis": pick.get("bull_thesis", ""),
                        "Invalidation_Triggers": trigs_txt,
                    }
                    _enrich_row_with_v70_audit(new_reb, aud_rec)
                    rebound_watchlist.append(new_reb)
                    reb_by_pk[pk] = new_reb
            except Exception:  # noqa: BLE001
                continue

    return {
        "ai_daily_picks": ai_daily_picks,
        "rebound_watchlist": rebound_watchlist,
        "watchlist_master": watchlist_master,
    }


def _parse_stage1_trade_plan(ai_summary_raw: Any) -> tuple[dict[str, Any], str]:
    """Return `(trade_plan_dict, verdict_text)` from Stage 1 `ai_summary_json`."""
    raw = str(ai_summary_raw or "").strip()
    if not raw:
        return {}, ""
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {}, ""
    if not isinstance(parsed, dict):
        return {}, ""
    plan = parsed.get("trade_plan")
    verdict = str(parsed.get("verdict") or parsed.get("one_line_verdict") or "").strip()
    return (dict(plan) if isinstance(plan, Mapping) else {}), verdict


def match_entry_to_picks(
    stock_no: str,
    opened_date: date | str,
    *,
    ai_daily_picks: list[dict[str, Any]],
    rebound_watchlist: list[dict[str, Any]],
    public_cache: Mapping[str, Mapping[str, str]] | None = None,
    avg_cost_price: float = 0.0,
    lookback_trading_days: int = DEFAULT_ATTRIBUTION_LOOKBACK_TRADING_DAYS,
    max_calendar_days: int = DEFAULT_ATTRIBUTION_MAX_CALENDAR_DAYS,
) -> dict[str, Any] | None:
    """Match a buy wave (`opened_date`, `stock_no`) against recent 5 trading days of picks.

    Priority:
      1. `AI_Daily_Picks` (`category == "TOP_PICK"`)
      2. `AI_Daily_Picks` (`category == "WATCHLIST"`)
      3. `Rebound_Watchlist` (Pattern A Rebound)

    Returns `None` if the stock was NOT in any actionable list within the window (e.g. `0050`,
    legacy holdings, or discretionary trades).
    """
    sno = clean_leading_zero_code(stock_no)
    opened_dt = parse_flexible_date(opened_date)
    if not sno or opened_dt is None:
        return None

    # Gather all observed scan dates <= opened_dt to determine the N-trading-day window
    observed_dates: set[date] = set()
    for row in [*ai_daily_picks, *rebound_watchlist]:
        dt = parse_flexible_date(row.get("scan_date"))
        if dt is not None and dt <= opened_dt:
            observed_dates.add(dt)

    sorted_scan_dates = sorted(observed_dates, reverse=True)
    allowed_trading_dates: set[date] = set(sorted_scan_dates[: max(1, lookback_trading_days)])

    def _in_window(raw_scan_date: Any) -> tuple[bool, date | None]:
        sdt = parse_flexible_date(raw_scan_date)
        if sdt is None or sdt > opened_dt:
            return False, None
        if (opened_dt - sdt).days > max_calendar_days:
            return False, None
        if allowed_trading_dates and sdt not in allowed_trading_dates:
            return False, None
        return True, sdt

    pub_entry = (public_cache or {}).get(sno, {})
    pub_plan, pub_verdict = _parse_stage1_trade_plan(pub_entry.get("ai_summary_json", ""))
    pub_war_room = str(pub_entry.get("war_room_url", "")).strip()

    # 1 & 2. Search AI_Daily_Picks (TOP_PICK first, then WATCHLIST)
    top_matches: list[tuple[date, dict[str, Any]]] = []
    watch_matches: list[tuple[date, dict[str, Any]]] = []
    for row in ai_daily_picks:
        if clean_leading_zero_code(row.get("stock_id", "")) != sno:
            continue
        ok, sdt = _in_window(row.get("scan_date"))
        if not ok or sdt is None:
            continue
        cat = str(row.get("category", "")).strip().upper()
        if cat == "TOP_PICK":
            top_matches.append((sdt, row))
        elif cat == "WATCHLIST":
            watch_matches.append((sdt, row))

    top_matches.sort(key=lambda t: t[0], reverse=True)
    watch_matches.sort(key=lambda t: t[0], reverse=True)

    if top_matches or watch_matches:
        is_top = bool(top_matches)
        sdt, matched = top_matches[0] if is_top else watch_matches[0]
        ref_close = _to_float(matched.get("close_at_pick"), avg_cost_price)
        ref_ma17 = _to_float(matched.get("ma17_at_pick"), ref_close)

        tp1 = (
            extract_first_price(matched.get("TP1_Target_Or_POC"))
            or extract_first_price(matched.get("target_price_1"))
            or extract_first_price(pub_plan.get("target_price_1"))
        )
        tp2 = extract_first_price(matched.get("target_price_2")) or extract_first_price(pub_plan.get("target_price_2"))
        sl = (
            extract_first_price(matched.get("Hard_Stop_Loss"))
            or extract_first_price(matched.get("stop_loss_price"))
            or extract_first_price(pub_plan.get("stop_loss_price"))
        )

        base_px = avg_cost_price if avg_cost_price > 0 else ref_close
        if tp1 <= 0 and base_px > 0:
            tp1 = round(base_px * 1.10, 2)
        if tp2 <= tp1 and tp1 > 0:
            tp2 = round(tp1 * 1.08, 2)
        if sl <= 0 and base_px > 0:
            sl = round(min(base_px * 0.96, ref_ma17 * 0.98 if ref_ma17 > 0 else base_px * 0.96), 2)

        tactical = (
            str(matched.get("tactical_type") or pub_plan.get("tactical_type") or "🎯 短中期波段持有 (5~20日)").strip()
        )
        thesis = str(matched.get("entry_thesis") or pub_verdict or "依據 AI 嚴選訊號建倉").strip()
        invalidation = str(
            matched.get("Invalidation_Triggers")
            or matched.get("risk_note")
            or pub_plan.get("invalidation")
            or "跌破關鍵防守均線或基本面轉弱退場"
        ).strip()
        war_url = str(matched.get("war_room_url") or pub_war_room).strip()

        raw_tranches_m = matched.get("Entry_Tranches")
        tranches_json_m = (
            json.dumps(raw_tranches_m, ensure_ascii=False)
            if isinstance(raw_tranches_m, list) and raw_tranches_m
            else str(matched.get("Entry_Tranches_Json") or "").strip()
        )
        pb_m = str(matched.get("Execution_Playbook") or matched.get("Execution_Tactic") or "").strip().upper()
        debate_m = str(matched.get("Committee_Debate_Summary") or "").strip()
        return {
            "entry_source": "AI_DAILY_TOP_PICK" if is_top else "AI_DAILY_WATCHLIST",
            "source_scan_date": sdt.isoformat(),
            "source_rank": str(matched.get("rank") or ("1" if is_top else "WATCH")).strip(),
            "stock_name": str(matched.get("stock_name") or pub_entry.get("stock_name") or "").strip(),
            "tactical_type": tactical,
            "initial_tp1": round(tp1, 2),
            "initial_tp2": round(tp2, 2),
            "initial_sl": round(sl, 2),
            "entry_thesis": thesis,
            "invalidation_rule": invalidation,
            "war_room_url": war_url,
            "Audit_Grade": str(matched.get("Audit_Grade") or "").strip(),
            "Execution_Tactic": str(matched.get("Execution_Tactic") or "").strip(),
            "Ideal_Buy_Or_Ref": matched.get("Ideal_Buy_Or_Ref", ""),
            "Chase_Limit_Price": matched.get("Chase_Limit_Price", ""),
            "Hard_Stop_Loss": matched.get("Hard_Stop_Loss", round(sl, 2)),
            "TP1_Target_Or_POC": matched.get("TP1_Target_Or_POC", round(tp1, 2)),
            "Deterministic_RR": matched.get("Deterministic_RR", ""),
            "Bear_Case_Warning": str(matched.get("Bear_Case_Warning") or "").strip(),
            "Invalidation_Triggers": str(matched.get("Invalidation_Triggers") or "").strip(),
            "Allocation_Weight_Pct": matched.get("Allocation_Weight_Pct", ""),
            "Tier1_Entry_Plan": str(matched.get("Tier1_Entry_Plan") or "").strip(),
            "Tier2_Entry_Plan": str(matched.get("Tier2_Entry_Plan") or "").strip(),
            "Tier3_Entry_Plan": str(matched.get("Tier3_Entry_Plan") or "").strip(),
            "Execution_Playbook": pb_m,
            "Entry_Tranches_Json": tranches_json_m,
            "Committee_Debate_Summary": debate_m,
        }

    # 3. Search Rebound_Watchlist (Pattern A Rebound)
    reb_matches: list[tuple[date, dict[str, Any]]] = []
    for row in rebound_watchlist:
        if clean_leading_zero_code(row.get("stock_id", "")) != sno:
            continue
        ok, sdt = _in_window(row.get("scan_date"))
        if ok and sdt is not None:
            reb_matches.append((sdt, row))

    reb_matches.sort(key=lambda t: t[0], reverse=True)
    if reb_matches:
        sdt, reb = reb_matches[0]
        reb_plan, reb_verdict = _parse_stage1_trade_plan(reb.get("ai_summary_json") or pub_entry.get("ai_summary_json"))
        close_px = _to_float(reb.get("close_price"), avg_cost_price)
        base_px = avg_cost_price if avg_cost_price > 0 else close_px
        target_ma17 = _to_float(reb.get("target_ma17"), 0.0)
        high_60d = _to_float(reb.get("high_60d"), 0.0)
        support_px = _to_float(reb.get("support_price"), 0.0)
        support_ma = str(reb.get("support_ma") or "45MA/117MA").strip()

        tp1 = (
            _to_float(reb.get("TP1_Target_Or_POC"), 0.0)
            or (target_ma17 if target_ma17 > base_px else extract_first_price(reb_plan.get("target_price_1")))
        )
        if tp1 <= 0 and base_px > 0:
            tp1 = round(base_px * 1.07, 2)

        tp2 = extract_first_price(reb_plan.get("target_price_2"))
        if tp2 <= tp1:
            if high_60d > tp1:
                tp2 = round(min(high_60d, tp1 * 1.12), 2)
            else:
                tp2 = round(tp1 * 1.08, 2)

        sl = _to_float(reb.get("Hard_Stop_Loss"), 0.0) or extract_first_price(reb_plan.get("stop_loss_price"))
        if sl <= 0:
            sl = round(support_px * 0.97, 2) if support_px > 0 else round(base_px * 0.95, 2)

        thesis = (
            f"【型態A反彈】回踩 {support_ma} ({support_px}) 均值回歸，第一目標反壓 17MA ({tp1})"
            + (f"｜{reb_verdict}" if reb_verdict else "")
        )
        invalidation = str(
            reb.get("Invalidation_Triggers")
            or reb_plan.get("invalidation")
            or f"帶量實質跌破 {support_ma} 支撐 ({sl} 元) 反彈失敗無條件停損"
        ).strip()
        war_url = str(reb.get("war_room_url") or pub_war_room).strip()
        det_sl = _to_float(reb.get("Hard_Stop_Loss"), 0.0)
        det_tp1 = _to_float(reb.get("TP1_Target_Or_POC"), 0.0)
        chase_lim = _to_float(reb.get("Chase_Limit_Price"), 0.0)
        det_rr = _to_float(reb.get("Deterministic_RR"), 0.0)

        raw_tranches_r = reb.get("Entry_Tranches")
        tranches_json_r = (
            json.dumps(raw_tranches_r, ensure_ascii=False)
            if isinstance(raw_tranches_r, list) and raw_tranches_r
            else str(reb.get("Entry_Tranches_Json") or "").strip()
        )
        pb_r = str(reb.get("Execution_Playbook") or reb.get("Execution_Tactic") or "").strip().upper()
        debate_r = str(reb.get("Committee_Debate_Summary") or "").strip()
        return {
            "entry_source": "REBOUND_WATCHLIST",
            "source_scan_date": sdt.isoformat(),
            "source_rank": "REBOUND",
            "stock_name": str(reb.get("stock_name") or pub_entry.get("stock_name") or "").strip(),
            "tactical_type": f"⚡ 型態A長均線反彈（防守 {support_ma}）",
            "initial_tp1": round(tp1, 2),
            "initial_tp2": round(tp2, 2),
            "initial_sl": round(sl, 2),
            "entry_thesis": thesis[:220],
            "invalidation_rule": invalidation[:220],
            "war_room_url": war_url,
            "Audit_Grade": str(reb.get("Audit_Grade") or "").strip(),
            "Execution_Tactic": str(reb.get("Execution_Tactic") or "STYLE_B_PULLBACK_LIMIT").strip(),
            "Ideal_Buy_Or_Ref": str(reb.get("Ideal_Buy_Or_Ref") or "").strip(),
            "Chase_Limit_Price": round(chase_lim, 2) if chase_lim > 0 else "",
            "Hard_Stop_Loss": round(det_sl, 2) if det_sl > 0 else round(sl, 2),
            "TP1_Target_Or_POC": round(det_tp1, 2) if det_tp1 > 0 else round(tp1, 2),
            "Deterministic_RR": round(det_rr, 2) if det_rr > 0 else "",
            "Bear_Case_Warning": str(reb.get("Bear_Case_Warning") or "").strip(),
            "Invalidation_Triggers": str(reb.get("Invalidation_Triggers") or "").strip(),
            "Allocation_Weight_Pct": reb.get("Allocation_Weight_Pct", ""),
            "Tier1_Entry_Plan": str(reb.get("Tier1_Entry_Plan") or "").strip(),
            "Tier2_Entry_Plan": str(reb.get("Tier2_Entry_Plan") or "").strip(),
            "Tier3_Entry_Plan": str(reb.get("Tier3_Entry_Plan") or "").strip(),
            "Execution_Playbook": pb_r,
            "Entry_Tranches_Json": tranches_json_r,
            "Committee_Debate_Summary": debate_r,
        }

    return None


def compute_style_b_trim_plan(current_qty: int) -> dict[str, Any]:
    """Calculate exact Style B (~50% standard & ~1/3 anti-early-exit) share counts and order methods.

    - Standard 50%: `>= 2,000` shares sells whole lots; `< 2,000` sells odd lots.
    - Strong Exemption 1/3 (防賣飛): `>= 3,000` shares rounds to whole lots (`max(1, round(lots/3))*1000`);
      `2..2,999` shares sells `max(1, round(qty / 3))` via odd lots, leaving ~2/3 to trail along 17MA.
    """
    qty = max(0, int(current_qty))
    if qty <= 0:
        return {
            "trim_qty": 0,
            "remain_qty": 0,
            "order_method": "無庫存",
            "instruction_hint": "無庫存",
            "trim_one_third_qty": 0,
            "remain_two_thirds_qty": 0,
            "one_third_hint": "無庫存",
        }
    if qty >= 3000:
        total_lots = qty // 1000
        one_third_lots = max(1, int(round(total_lots / 3.0)))
        trim_1_3 = one_third_lots * 1000
        rem_2_3 = qty - trim_1_3
        one_third_hint = f"防賣飛 1/3 鎖利：掛【整張現股】賣出 {trim_1_3:,} 股（{one_third_lots} 張），留 {rem_2_3:,} 股移動停利"
    elif qty >= 2:
        trim_1_3 = max(1, min(qty - 1, int(round(qty / 3.0))))
        rem_2_3 = qty - trim_1_3
        one_third_hint = f"防賣飛 1/3 鎖利：掛【盤中零股】賣出 {trim_1_3:,} 股，留 {rem_2_3:,} 股移動停利"
    else:
        trim_1_3 = 1
        rem_2_3 = 0
        one_third_hint = "僅 1 股：達標直接獲利了結"

    if qty >= 2000:
        lots_to_sell = (qty // 1000) // 2
        if lots_to_sell < 1:
            lots_to_sell = 1
        trim_qty = lots_to_sell * 1000
        remain_qty = qty - trim_qty
        return {
            "trim_qty": trim_qty,
            "remain_qty": remain_qty,
            "order_method": "整張現股",
            "instruction_hint": f"掛【整張現股】賣出 {trim_qty:,} 股（{lots_to_sell} 張）鎖利，留 {remain_qty:,} 股拼 TP2",
            "trim_one_third_qty": trim_1_3,
            "remain_two_thirds_qty": rem_2_3,
            "one_third_hint": one_third_hint,
        }
    if qty >= 2:
        trim_qty = qty // 2
        remain_qty = qty - trim_qty
        return {
            "trim_qty": trim_qty,
            "remain_qty": remain_qty,
            "order_method": "盤中零股",
            "instruction_hint": f"掛【盤中零股】賣出 {trim_qty:,} 股鎖利，留 {remain_qty:,} 股拼 TP2",
            "trim_one_third_qty": trim_1_3,
            "remain_two_thirds_qty": rem_2_3,
            "one_third_hint": one_third_hint,
        }
    return {
        "trim_qty": 1,
        "remain_qty": 0,
        "order_method": "盤中零股",
        "instruction_hint": "掛【盤中零股】賣出 1 股獲利了結",
        "trim_one_third_qty": 1,
        "remain_two_thirds_qty": 0,
        "one_third_hint": one_third_hint,
    }


def compute_anti_early_exit_profile(
    *,
    cur_price: float,
    ma17: float,
    ma17_slope5_pct: float | None = None,
    trust_5d_lots: float | None = None,
    three_inst_5d_lots: float | None = None,
    is_climax_sell_bar: bool = False,
    macro_tone: str = "",
    beta_60d: float | None = None,
    trim_plan: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Mixed-discipline Anti-Early-Exit check: 4 checks decide STRONG_ONE_THIRD (1/3 trim) vs STANDARD_TRIM (50%+)."""
    above_ma17_rising = bool(
        cur_price > 0
        and ma17 > 0
        and cur_price >= ma17 * 0.995
        and (ma17_slope5_pct is None or ma17_slope5_pct >= 0.0)
    )
    if trust_5d_lots is None and three_inst_5d_lots is None:
        inst_not_dumping = True
    else:
        t5 = _to_float(trust_5d_lots, 0.0)
        i5 = _to_float(three_inst_5d_lots, 0.0)
        inst_not_dumping = (t5 >= 0.0) or (i5 > 0.0)
    no_climax_sell_bar = not bool(is_climax_sell_bar)
    macro_not_headwind_or_defensive = bool(
        ("🔴" not in str(macro_tone or "")) or (beta_60d is not None and float(beta_60d) < 0.5)
    )

    checks = {
        "above_ma17_rising": above_ma17_rising,
        "inst_not_dumping": inst_not_dumping,
        "no_climax_sell_bar": no_climax_sell_bar,
        "macro_not_headwind_or_defensive": macro_not_headwind_or_defensive,
    }
    passed_count = sum(1 for v in checks.values() if v)
    red_flags: list[str] = []
    if not above_ma17_rising:
        red_flags.append("收盤未穩居上揚17MA之上")
    if not inst_not_dumping:
        red_flags.append("近5日投信與三大法人同步調節")
    if not no_climax_sell_bar:
        red_flags.append("昨日出現>=2x爆量長黑/長上影出貨訊號")
    if not macro_not_headwind_or_defensive:
        red_flags.append("隔夜美股逆風警戒且非低Beta防禦股")

    if passed_count == 4:
        mode = "STRONG_ONE_THIRD"
        summary_hint = "🚀 符合防賣飛強勢豁免 (4/4) ➔ 達 TP1 建議先鎖利 1/3，剩餘 2/3 上移保本／17MA 移動停利（實際股數由投資人自決）"
    else:
        mode = "STANDARD_TRIM"
        summary_hint = (
            f"⚠️ 觸發轉弱紅旗（{'；'.join(red_flags)}）➔ "
            "達 TP1 建議啟動 50%~100% 鎖利（依結構強弱由投資人自行決定減碼股數）"
        )

    return {
        "mode": mode,
        "passed_count": passed_count,
        "checks": checks,
        "red_flags": red_flags,
        "summary_hint": summary_hint,
    }


def compute_ratchet_trailing_stop(
    *,
    prev_trailing_stop: float,
    initial_sl: float,
    avg_cost_price: float,
    current_price: float,
    initial_tp1: float,
    ma17: float,
    status: str,
) -> float:
    """Compute a strictly non-decreasing (ratchet) trailing stop for long positions."""
    floor = max(_to_float(prev_trailing_stop, 0.0), _to_float(initial_sl, 0.0))
    if avg_cost_price <= 0:
        return round(floor, 2)

    breakeven = round(avg_cost_price * BREAKEVEN_BUFFER_MULTIPLIER, 2)
    ret_pct = ((current_price - avg_cost_price) / avg_cost_price * 100.0) if current_price > 0 else 0.0

    # Once profit >= +8% or TP1 partial profit has been taken, lock at least breakeven
    if ret_pct >= RATCHET_PROFIT_TRIGGER_PCT or status == "TP1_PARTIAL_TAKEN":
        if current_price <= 0 or current_price >= breakeven:
            floor = max(floor, breakeven)

    # After TP1 partial take-profit, trail along min(initial_tp1, ma17) * 0.985 when above breakeven
    if status == "TP1_PARTIAL_TAKEN" and initial_tp1 > 0:
        candidates = [v for v in (initial_tp1 * 0.985, ma17 * 0.985 if ma17 > 0 else 0.0) if v > breakeven]
        if candidates:
            tighter = round(min(candidates), 2)
            if current_price <= 0 or tighter < current_price:
                floor = max(floor, tighter)

    return round(floor, 2)


def _aggregate_holdings_by_stock(holdings_rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Aggregate `02_Portfolio_Holdings` across `現股` and `盤中零股` per `stock_no`."""
    agg: dict[str, dict[str, Any]] = {}
    for r in holdings_rows:
        sno = clean_leading_zero_code(r.get("stock_no", ""))
        if not sno:
            continue
        qty = _to_int(r.get("qty", 0))
        if qty <= 0:
            continue
        cost = _to_float(r.get("total_cost"), qty * _to_float(r.get("avg_cost_price"), 0.0))
        mv = _to_float(r.get("market_value"), qty * _to_float(r.get("current_price"), 0.0))
        if sno not in agg:
            agg[sno] = {
                "stock_no": sno,
                "stock_name": str(r.get("stock_name", sno)).strip(),
                "qty": qty,
                "tradable_qty": _to_int(r.get("tradable_qty", qty)),
                "total_cost": cost,
                "market_value": mv,
                "current_price": _to_float(r.get("current_price"), 0.0),
                "ma17": _to_float(r.get("ma17"), 0.0),
                "ma45": _to_float(r.get("ma45"), 0.0),
                "ma117": _to_float(r.get("ma117"), 0.0),
                "ma189": _to_float(r.get("ma189"), 0.0),
                "weight_pct": _to_float(r.get("weight_pct"), 0.0),
                "war_room_url": str(r.get("war_room_url", "")).strip(),
            }
        else:
            item = agg[sno]
            item["qty"] += qty
            item["tradable_qty"] += _to_int(r.get("tradable_qty", qty))
            item["total_cost"] += cost
            item["market_value"] += mv
            item["weight_pct"] = round(item["weight_pct"] + _to_float(r.get("weight_pct"), 0.0), 2)
            if not item["war_room_url"] and r.get("war_room_url"):
                item["war_room_url"] = str(r["war_room_url"]).strip()

    for sno, item in agg.items():
        q = item["qty"]
        tc = item["total_cost"]
        mv = item["market_value"]
        item["avg_cost_price"] = round(tc / q, 2) if q > 0 else 0.0
        item["unrealized_pnl"] = int(round(mv - tc))
        item["return_pct"] = round(((mv - tc) / tc * 100.0), 2) if tc > 0 else 0.0
    return agg


def _sum_realized_pnl_for_wave(
    settlement_records: list[dict[str, Any]],
    *,
    stock_no: str,
    opened_date: str,
) -> int:
    sno = clean_leading_zero_code(stock_no)
    total = 0
    for rec in settlement_records:
        if str(rec.get("record_type", "")).upper() != "REALIZED_PNL":
            continue
        if clean_leading_zero_code(rec.get("stock_no", "")) != sno:
            continue
        r_date = str(rec.get("record_date", "")).strip()
        if opened_date and r_date and r_date < opened_date:
            continue
        total += _to_int(rec.get("realized_pnl", 0))
    return total


def sync_holdings_with_memory_cards(
    holdings_rows: list[dict[str, Any]],
    memory_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Project active `05_Position_Thesis_Memory` fields onto `02_Portfolio_Holdings` rows.

    Holdings WITHOUT an active memory card (e.g. `0050` or legacy holdings) are cleanly marked
    with `📦 帳面損益觀察` and blank target/stop prices per user rules.
    """
    active_by_stock: dict[str, dict[str, Any]] = {}
    for m in memory_rows:
        st = str(m.get("status", "")).strip().upper()
        if st in ACTIVE_POSITION_STATUSES:
            sno = clean_leading_zero_code(m.get("stock_no", ""))
            if sno:
                active_by_stock[sno] = m

    projected: list[dict[str, Any]] = []
    for row in holdings_rows:
        r = dict(row)
        sno = clean_leading_zero_code(r.get("stock_no", ""))
        mem = active_by_stock.get(sno)
        if mem is None:
            r["ai_action_tag"] = UNTRACKED_HOLDING_TAG
            r["ai_target_price"] = ""
            r["ai_stop_loss"] = ""
            r["ai_advice_summary"] = "非嚴選波段追蹤標的（僅記錄帳面損益，不設定波段目標價）。"
        else:
            st = str(mem.get("status", "OPEN")).upper()
            tp1 = _to_float(mem.get("initial_tp1"), 0.0)
            tp2 = _to_float(mem.get("initial_tp2"), 0.0)
            active_tp = tp2 if (st == "TP1_PARTIAL_TAKEN" and tp2 > 0) else tp1
            t_stop = _to_float(mem.get("trailing_stop"), _to_float(mem.get("initial_sl"), 0.0))
            last_tag = str(mem.get("last_ai_action", "")).strip()
            last_sum = str(mem.get("last_ai_summary", "")).strip()

            r["ai_action_tag"] = normalize_ai_action_tag(last_tag) if last_tag else "🟢 順勢續抱"
            r["ai_target_price"] = round(active_tp, 2) if active_tp > 0 else ""
            r["ai_stop_loss"] = round(t_stop, 2) if t_stop > 0 else ""
            if last_sum:
                r["ai_advice_summary"] = last_sum
            else:
                src_label = f"{mem.get('source_scan_date')} #{mem.get('source_rank')}"
                r["ai_advice_summary"] = (
                    f"【記憶綁定 {src_label}】原定 TP1={tp1} / TP2={tp2}，目前棘輪防守價={t_stop}。"
                )
            if not r.get("war_room_url") and mem.get("war_room_url"):
                r["war_room_url"] = str(mem["war_room_url"]).strip()
        projected.append(r)
    return projected


def _battle_log_sort_key(line: str) -> tuple[str, int]:
    m = re.match(r"^\[(\d{4}-\d{2}-\d{2})\s+([^\]]+)\]", line.strip())
    if not m:
        return ("0000-00-00", 0)
    d_str, stage_txt = m.group(1), m.group(2)
    if "建倉" in stage_txt:
        rank = 0
    elif "盤前" in stage_txt or "晨報" in stage_txt:
        rank = 1
    else:
        rank = 2
    return (d_str, rank)


def _lookup_recent_morning_verdict(
    reports_dir: Path | None,
    stock_no: str,
    as_of_date_str: str,
    *,
    max_lookback_trading_days: int = 3,
) -> tuple[str, dict[str, Any]] | None:
    """Look back up to N trading days in morning brief state snapshots for `pick_verdicts[stock_no]`."""
    sno = clean_leading_zero_code(stock_no)
    if not sno or not reports_dir:
        return None
    daily_dir = Path(reports_dir) / "daily"
    if not daily_dir.is_dir():
        return None
    cutoff_str = as_of_date_str[:10] if as_of_date_str else _today_in_taipei().isoformat()

    candidates: list[Path] = []
    for p in sorted(daily_dir.glob("*_morning_brief_state.json"), reverse=True):
        d_part = p.name.split("_morning_brief_state.json")[0]
        if len(d_part) == 10 and d_part <= cutoff_str:
            candidates.append(p)
    latest_p = daily_dir / "morning_brief_state.json"
    if latest_p.is_file():
        candidates.append(latest_p)

    checked_dates: set[str] = set()
    for p in candidates:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(data, Mapping):
            continue
        td = str(data.get("trade_date") or "").strip()[:10]
        if not td or td > cutoff_str:
            continue
        if td in checked_dates:
            continue
        checked_dates.add(td)
        if len(checked_dates) > max_lookback_trading_days:
            break
        pv = data.get("pick_verdicts")
        if isinstance(pv, Mapping) and isinstance(pv.get(sno), Mapping):
            return td, dict(pv[sno])
    return None


def _upsert_battle_log_entries(
    existing_log: Any,
    new_entries: list[str],
    *,
    opened_date: str = "",
    max_rolling_lines: int = 10,
) -> str:
    """Merge new `[YYYY-MM-DD 階段]` lines into `recent_battle_log` idempotently, keeping `[建倉]` pinned + last 5 days."""
    raw_lines = [ln.strip() for ln in str(existing_log or "").splitlines() if ln.strip()]
    by_key: dict[tuple[str, int], str] = {}
    other_lines: list[str] = []

    for ln in [*raw_lines, *(e.strip() for e in new_entries if e and e.strip())]:
        sk = _battle_log_sort_key(ln)
        if sk[0] == "0000-00-00":
            if ln not in other_lines:
                other_lines.append(ln)
            continue
        if opened_date and sk[0] < opened_date and "晨報終審" not in ln:
            continue
        by_key[sk] = ln

    anchor_lines = [ln for sk, ln in sorted(by_key.items()) if sk[1] == 0]
    rolling_lines = [ln for sk, ln in sorted(by_key.items()) if sk[1] != 0]
    if len(rolling_lines) > max_rolling_lines:
        rolling_lines = rolling_lines[-max_rolling_lines:]

    final_lines = [*(anchor_lines[-1:] if anchor_lines else []), *other_lines[-2:], *rolling_lines]
    return "\n".join(final_lines)


def _load_daily_chip_map_for_stock(
    stock_no: str,
    reports_dir: Path | None = None,
) -> dict[str, dict[str, float]]:
    """Read local `.state/daily_chips/{stock_no}.csv` (0 network calls) into a date-keyed dict."""
    sno = clean_leading_zero_code(stock_no)
    if not sno:
        return {}
    root = reports_dir or Path(os.getenv("FINMIND_REPORTS_DIR") or "finmind_reports")
    chip_path = root / ".state" / "daily_chips" / f"{sno}.csv"
    if not chip_path.is_file():
        return {}
    try:
        df = pd.read_csv(chip_path, dtype={"date": str})
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, dict[str, float]] = {}
    for r in df.to_dict("records"):
        d_str = str(r.get("date") or "").strip()[:10]
        if not d_str:
            continue
        entry: dict[str, float] = {}
        for col in ("foreign_net_lots", "trust_net_lots", "dealer_net_lots", "margin_chg_lots", "margin_balance_lots"):
            v = r.get(col)
            if v not in ("", None) and not pd.isna(v):
                try:
                    entry[col] = float(v)
                except (TypeError, ValueError):
                    pass
        out[d_str] = entry
    return out


def _format_ma_position_brief(close: float, ma17: float, ma45: float, ma117: float, ma189: float) -> str:
    if close <= 0:
        return "無收盤價"
    if ma17 > 0 and ma45 > 0 and close >= ma17 and close >= ma45:
        return f"站穩17MA({ma17:.1f})/45MA({ma45:.1f})"
    if ma17 > 0 and ma45 > 0 and close < ma17 and close >= ma45:
        return f"跌破17MA({ma17:.1f})、守45MA({ma45:.1f})"
    if ma45 > 0 and ma117 > 0 and close < ma45 and close >= ma117:
        return f"跌破17/45MA({ma45:.1f})、守117MA({ma117:.1f})"
    if ma117 > 0 and ma189 > 0 and close < ma117 and close >= ma189:
        return f"回測年線189MA({ma189:.1f})、低於117MA({ma117:.1f})"
    if ma17 > 0:
        return f"破線防守(17MA={ma17:.1f}/45MA={ma45:.1f})"
    return "區間震盪"


def _build_post_market_fact_line(
    *,
    date_str: str,
    opened_date: str,
    cur_qty: int,
    avg_cost: float,
    day_buy_info: Mapping[str, Any] | None,
    day_sell_info: Mapping[str, Any] | None,
    close_price: float,
    pct_chg: float | None,
    ma17: float,
    ma45: float,
    ma117: float,
    ma189: float,
    chip_day: Mapping[str, float] | None = None,
) -> str:
    buy_q = _to_int((day_buy_info or {}).get("qty"), 0)
    buy_c = _to_float((day_buy_info or {}).get("cost"), 0.0)
    buy_p = round(buy_c / buy_q, 2) if (buy_q > 0 and buy_c > 0) else round(avg_cost, 2)

    sell_q = _to_int((day_sell_info or {}).get("qty"), 0)
    sell_proc = _to_float((day_sell_info or {}).get("proceeds"), 0.0)
    sell_p = round(sell_proc / sell_q, 2) if (sell_q > 0 and sell_proc > 0) else round(close_price, 2)

    if buy_q > 0 and sell_q == 0:
        prefix_act = "建倉買進" if date_str == opened_date else "加碼買進"
        trade_txt = f"{prefix_act} {buy_q:,}股@{buy_p:.2f}（持有{cur_qty:,}股/均價{avg_cost:.2f}）"
    elif sell_q > 0 and buy_q == 0:
        trade_txt = f"減碼賣出 {sell_q:,}股@{sell_p:.2f}（剩餘{cur_qty:,}股/均價{avg_cost:.2f}）"
    elif buy_q > 0 and sell_q > 0:
        trade_txt = f"買{buy_q:,}股@{buy_p:.2f}、賣{sell_q:,}股@{sell_p:.2f}（現有{cur_qty:,}股）"
    else:
        trade_txt = f"無買賣操作（續抱{cur_qty:,}股/均價{avg_cost:.2f}）"

    pct_txt = f"({pct_chg:+.2f}%)" if pct_chg is not None else ""
    ma_txt = _format_ma_position_brief(close_price, ma17, ma45, ma117, ma189)

    chip_parts: list[str] = []
    if chip_day:
        if "foreign_net_lots" in chip_day:
            chip_parts.append(f"外資{chip_day['foreign_net_lots']:+.0f}張")
        if "trust_net_lots" in chip_day:
            chip_parts.append(f"投信{chip_day['trust_net_lots']:+.0f}張")
        if "margin_chg_lots" in chip_day:
            chip_parts.append(f"融資{chip_day['margin_chg_lots']:+.0f}張")
    chip_txt = ("｜" + "、".join(chip_parts)) if chip_parts else ""

    return f"[{date_str} 盤後事實] {trade_txt}｜收{close_price:.2f}{pct_txt}（{ma_txt}）{chip_txt}"


def _refresh_position_battle_log(
    mem: Mapping[str, Any],
    *,
    wave_state: Mapping[str, Any] | None,
    hold_info: Mapping[str, Any],
    tech_info: Mapping[str, Any] | None,
    today_iso: str,
    is_pre_market: bool = False,
    reports_dir: Path | None = None,
) -> str:
    """Build or update `recent_battle_log` with `[建倉]`, seeded `[盤前晨報]`, and backfilled `[盤後事實]` lines."""
    sno = clean_leading_zero_code(mem.get("stock_no", ""))
    opened_date = str(mem.get("opened_date") or "").strip()
    init_qty = max(_to_int(mem.get("initial_qty"), 0), _to_int((wave_state or {}).get("initial_qty"), 0), 1)
    cur_qty = _to_int(hold_info.get("qty", mem.get("current_qty", init_qty)))
    avg_cost = _to_float(hold_info.get("avg_cost_price"), _to_float(mem.get("avg_cost_price"), 0.0))
    tp1 = _to_float(mem.get("initial_tp1"), 0.0)
    tp2 = _to_float(mem.get("initial_tp2"), 0.0)
    init_sl = _to_float(mem.get("initial_sl"), 0.0)
    t_stop = _to_float(mem.get("trailing_stop"), init_sl)
    src_info = f"{mem.get('entry_source', '')} {mem.get('source_scan_date', '')} #{mem.get('source_rank', '')}".strip()

    new_entries: list[str] = []
    if opened_date:
        buys_map = (wave_state or {}).get("buys_by_date") or {}
        first_b = buys_map.get(opened_date) or {}
        first_q = _to_int(first_b.get("qty"), init_qty)
        first_c = _to_float(first_b.get("cost"), 0.0)
        first_p = round(first_c / first_q, 2) if (first_q > 0 and first_c > 0) else round(avg_cost, 2)
        new_entries.append(
            f"[{opened_date} 建倉] 買進第1批 {first_q:,}股 @ {first_p:.2f}元（來源 {src_info}｜初始錨點 TP1={tp1} / TP2={tp2} / SL={init_sl}）"
        )

    # Seed previous morning brief decision if stored on legacy columns (`last_eval_date` / `last_ai_summary`)
    last_eval_dt = str(mem.get("last_eval_date") or "").strip()
    last_act = str(mem.get("last_ai_action") or "").strip()
    last_sum = str(mem.get("last_ai_summary") or "").strip()
    existing_txt = str(mem.get("recent_battle_log") or "")
    if last_eval_dt and (last_act or last_sum) and f"[{last_eval_dt} 盤前晨報]" not in existing_txt:
        new_entries.append(f"[{last_eval_dt} 盤前晨報] {last_act}（防守價 {t_stop:.2f}）｜{last_sum[:160]}")

    buys_by_date = (wave_state or {}).get("buys_by_date") or {}
    sells_by_date = (wave_state or {}).get("sells_by_date") or {}
    recent_bars = (tech_info or {}).get("recent_bars_by_date") or {}
    chip_map = _load_daily_chip_map_for_stock(sno, reports_dir=reports_dir)

    if recent_bars:
        for bar_date, b_metrics in sorted(recent_bars.items()):
            if opened_date and bar_date < opened_date:
                continue
            if is_pre_market and bar_date >= today_iso:
                continue
            if not is_pre_market and bar_date > today_iso:
                continue
            new_entries.append(
                _build_post_market_fact_line(
                    date_str=bar_date,
                    opened_date=opened_date,
                    cur_qty=cur_qty,
                    avg_cost=avg_cost,
                    day_buy_info=buys_by_date.get(bar_date),
                    day_sell_info=sells_by_date.get(bar_date),
                    close_price=_to_float(b_metrics.get("close"), _to_float(hold_info.get("current_price"), avg_cost)),
                    pct_chg=b_metrics.get("pct_chg"),
                    ma17=_to_float(b_metrics.get("ma17"), _to_float(hold_info.get("ma17"), 0.0)),
                    ma45=_to_float(b_metrics.get("ma45"), _to_float(hold_info.get("ma45"), 0.0)),
                    ma117=_to_float(b_metrics.get("ma117"), _to_float(hold_info.get("ma117"), 0.0)),
                    ma189=_to_float(b_metrics.get("ma189"), _to_float(hold_info.get("ma189"), 0.0)),
                    chip_day=chip_map.get(bar_date),
                )
            )

    # When running post-market (`is_pre_market=False`) and today_iso was not in recent_bars (e.g. unit test or fresh close)
    if not is_pre_market and today_iso and (not opened_date or today_iso >= opened_date) and today_iso not in recent_bars:
        cur_px = _to_float(hold_info.get("current_price"), avg_cost)
        pct_hint = (tech_info or {}).get("daily_return_pct")
        new_entries.append(
            _build_post_market_fact_line(
                date_str=today_iso,
                opened_date=opened_date,
                cur_qty=cur_qty,
                avg_cost=avg_cost,
                day_buy_info=buys_by_date.get(today_iso),
                day_sell_info=sells_by_date.get(today_iso),
                close_price=cur_px,
                pct_chg=float(pct_hint) if isinstance(pct_hint, (int, float)) else None,
                ma17=_to_float(hold_info.get("ma17"), cur_px),
                ma45=_to_float(hold_info.get("ma45"), cur_px),
                ma117=_to_float(hold_info.get("ma117"), cur_px),
                ma189=_to_float(hold_info.get("ma189"), cur_px),
                chip_day=chip_map.get(today_iso),
            )
        )

    return _upsert_battle_log_entries(existing_txt, new_entries, opened_date=opened_date)


def reconcile_position_memory(
    *,
    existing_memory_rows: list[dict[str, Any]],
    holdings_rows: list[dict[str, Any]],
    statement_records: list[dict[str, Any]],
    settlement_records: list[dict[str, Any]],
    picks_bundle: Mapping[str, Any],
    public_cache: Mapping[str, Mapping[str, str]] | None = None,
    as_of: date | None = None,
    updated_at: str | None = None,
    tech_map: Mapping[str, Mapping[str, Any]] | None = None,
    reports_dir: Path | None = None,
    is_pre_market: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Reconcile `05_Position_Thesis_Memory` with latest Taishin holdings, statements, and recent picks.

    Key guarantees:
    1. Only newly opened waves matching recent 5-trading-day `AI_Daily_Picks` (`TOP_PICK` / `WATCHLIST`)
       or `Rebound_Watchlist` create memory cards. Legacy / ETF (`0050`) / discretionary buys are ignored.
    2. Scale-ins (`current_qty > peak_qty`) update `avg_cost_price` & `peak_qty` WITHOUT overwriting
       `initial_tp1` / `initial_tp2` / `entry_thesis` (zero goalpost drift).
    3. Partial ~50% sell near/above `initial_tp1` transitions `OPEN -> TP1_PARTIAL_TAKEN` and locks breakeven.
    4. Full exit (`current_qty == 0`) transitions `-> CLOSED` and records realized PnL.
    """
    today_iso = (as_of or _today_in_taipei()).isoformat()
    now_iso = updated_at or _now_iso_in_taipei()
    agg_holdings = _aggregate_holdings_by_stock(holdings_rows)
    waves = compute_holding_waves_from_statements(statement_records)

    ai_picks = list(picks_bundle.get("ai_daily_picks") or [])
    reb_picks = list(picks_bundle.get("rebound_watchlist") or [])
    merged_pub_cache: dict[str, dict[str, str]] = {}
    if isinstance(picks_bundle.get("watchlist_master"), Mapping):
        for k, v in picks_bundle["watchlist_master"].items():
            merged_pub_cache[str(k)] = dict(v)
    if public_cache:
        for k, v in public_cache.items():
            merged_pub_cache[str(k)] = {**merged_pub_cache.get(str(k), {}), **dict(v)}

    updated_memory: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    active_handled_stocks: set[str] = set()
    known_position_ids: set[str] = set()

    for raw_mem in existing_memory_rows:
        mem = dict(raw_mem)
        sno = clean_leading_zero_code(mem.get("stock_no", ""))
        mem["stock_no"] = sno
        pid = clean_leading_zero_code(mem.get("position_id", "")) or f"{mem.get('opened_date', '')}_{sno}"
        mem["position_id"] = pid
        known_position_ids.add(pid)

        status = str(mem.get("status", "OPEN")).strip().upper()
        if status == "CLOSED":
            updated_memory.append(mem)
            continue

        active_handled_stocks.add(sno)
        hold = agg_holdings.get(sno)

        if hold is None or _to_int(hold.get("qty", 0)) <= 0:
            # Position was completely sold out!
            realized = _sum_realized_pnl_for_wave(
                settlement_records,
                stock_no=sno,
                opened_date=str(mem.get("opened_date", "")),
            )
            mem["status"] = "CLOSED"
            mem["current_qty"] = 0
            mem["closed_date"] = today_iso
            if realized != 0 or not mem.get("realized_pnl"):
                mem["realized_pnl"] = realized
            mem["updated_at"] = now_iso
            updated_memory.append(mem)
            events.append(
                {
                    "type": "CLOSED",
                    "stock_no": sno,
                    "stock_name": mem.get("stock_name", sno),
                    "position_id": pid,
                    "realized_pnl": mem.get("realized_pnl", 0),
                }
            )
            continue

        # Active holding still open: update qty, avg_cost_price, ratchet stop, and check partial take-profit / reload
        cur_qty = _to_int(hold["qty"])
        prev_recorded_qty = _to_int(mem.get("current_qty", 0))
        prev_peak = max(_to_int(mem.get("peak_qty", 0)), _to_int(mem.get("initial_qty", 0)), 1)
        new_peak = max(prev_peak, cur_qty)
        avg_cost = _to_float(hold["avg_cost_price"], _to_float(mem.get("avg_cost_price"), 0.0))
        cur_price = _to_float(hold["current_price"], avg_cost)
        ma17 = _to_float(hold.get("ma17"), cur_price)
        tp1 = _to_float(mem.get("initial_tp1"), 0.0)
        init_sl = _to_float(mem.get("initial_sl"), 0.0)
        prev_stop = _to_float(mem.get("trailing_stop"), init_sl)

        # Detect high-sell / low-buy reload after TP1 partial take-profit
        if status == "TP1_PARTIAL_TAKEN" and prev_recorded_qty > 0 and cur_qty > prev_recorded_qty:
            status = "RELOADED_AFTER_TRIM"
            events.append(
                {
                    "type": "RELOADED_AFTER_TRIM",
                    "stock_no": sno,
                    "stock_name": mem.get("stock_name") or hold["stock_name"],
                    "position_id": pid,
                    "prev_qty": prev_recorded_qty,
                    "current_qty": cur_qty,
                }
            )

        # Detect Style B partial take-profit execution (~30%+ trimmed near TP1 or after trim advice)
        last_act = str(mem.get("last_ai_action", ""))
        near_tp1 = (tp1 > 0 and cur_price >= tp1 * 0.96) or ("分批停利" in last_act)
        if status in ("OPEN", "RELOADED_AFTER_TRIM") and prev_peak >= 2 and 0 < cur_qty <= int(prev_peak * 0.70) and near_tp1:
            status = "TP1_PARTIAL_TAKEN"
            events.append(
                {
                    "type": "PARTIAL_TAKEN",
                    "stock_no": sno,
                    "stock_name": mem.get("stock_name") or hold["stock_name"],
                    "position_id": pid,
                    "prev_qty": prev_peak,
                    "current_qty": cur_qty,
                    "tp2": _to_float(mem.get("initial_tp2"), 0.0),
                }
            )

        new_stop = compute_ratchet_trailing_stop(
            prev_trailing_stop=prev_stop,
            initial_sl=init_sl,
            avg_cost_price=avg_cost,
            current_price=cur_price,
            initial_tp1=tp1,
            ma17=ma17,
            status=status,
        )

        mem["stock_name"] = str(mem.get("stock_name") or hold["stock_name"]).strip()
        mem["status"] = status
        mem["peak_qty"] = new_peak
        mem["current_qty"] = cur_qty
        mem["avg_cost_price"] = round(avg_cost, 2)
        mem["trailing_stop"] = new_stop
        if hold.get("war_room_url"):
            mem["war_room_url"] = hold["war_room_url"]

        # SASD v6.2.3 / v7.0.2: Auto-backfill missing Tier1~3 / v7.0 Playbook / Entry_Tranches_Json / Debate on already-OPEN cards without altering locked TP1/TP2/SL/thesis
        needs_bf = (
            not any(str(mem.get(k) or "").strip() for k in ("Tier1_Entry_Plan", "Tier2_Entry_Plan", "Tier3_Entry_Plan"))
            or not str(mem.get("Execution_Playbook") or "").strip()
            or not str(mem.get("Entry_Tranches_Json") or "").strip()
        )
        if needs_bf:
            backfill_ref_dt = str(mem.get("source_scan_date") or mem.get("opened_date") or "").strip()
            if backfill_ref_dt:
                bf_match = match_entry_to_picks(
                    sno,
                    backfill_ref_dt,
                    ai_daily_picks=ai_picks,
                    rebound_watchlist=reb_picks,
                    public_cache=merged_pub_cache,
                    avg_cost_price=avg_cost,
                    lookback_trading_days=25,
                    max_calendar_days=45,
                )
                if bf_match is not None:
                    for bf_col in (
                        "Allocation_Weight_Pct",
                        "Tier1_Entry_Plan",
                        "Tier2_Entry_Plan",
                        "Tier3_Entry_Plan",
                        "Audit_Grade",
                        "Execution_Tactic",
                        "Execution_Playbook",
                        "Entry_Tranches_Json",
                        "Committee_Debate_Summary",
                        "Ideal_Buy_Or_Ref",
                        "Chase_Limit_Price",
                        "Deterministic_RR",
                        "Bear_Case_Warning",
                        "Invalidation_Triggers",
                    ):
                        if mem.get(bf_col) in ("", None) and bf_match.get(bf_col) not in ("", None):
                            mem[bf_col] = bf_match[bf_col]

        wave_for_sno = waves.get(sno, {})
        mem["wave_buy_log"] = _resolve_wave_buy_log(
            mem.get("wave_buy_log"),
            wave_for_sno,
            opened_date=str(mem.get("opened_date") or ""),
            initial_qty=_to_int(mem.get("initial_qty"), cur_qty),
            current_qty=cur_qty,
            avg_cost_price=avg_cost,
        )
        mem["recent_battle_log"] = _refresh_position_battle_log(
            mem,
            wave_state=wave_for_sno,
            hold_info=hold,
            tech_info=(tech_map or {}).get(sno),
            today_iso=today_iso,
            is_pre_market=is_pre_market,
            reports_dir=reports_dir,
        )
        mem["updated_at"] = now_iso
        # Explicitly keep `user_note`, `initial_tp1`, `initial_tp2`, `initial_sl`, `entry_thesis` untouched!
        updated_memory.append(mem)

    # Check holdings that do NOT yet have an active memory card
    for sno, hold in agg_holdings.items():
        if sno in active_handled_stocks:
            continue
        wave = waves.get(sno, {})
        opened_str = str(wave.get("opened_date") or "").strip()
        if not opened_str:
            # If statements have no record at all for this holding, do not fabricate a recent buy date
            # unless there is a statement buy on/near today; legacy positions without buy history stay untracked.
            continue

        pid = f"{opened_str}_{sno}"
        if pid in known_position_ids:
            continue

        matched = match_entry_to_picks(
            sno,
            opened_str,
            ai_daily_picks=ai_picks,
            rebound_watchlist=reb_picks,
            public_cache=merged_pub_cache,
            avg_cost_price=_to_float(hold.get("avg_cost_price"), 0.0),
        )
        if matched is None:
            continue

        cur_qty = _to_int(hold["qty"])
        init_qty = max(_to_int(wave.get("initial_qty", cur_qty)), cur_qty)
        peak_qty = max(_to_int(wave.get("peak_qty", cur_qty)), cur_qty)
        avg_cost = _to_float(hold["avg_cost_price"], 0.0)
        cur_price = _to_float(hold["current_price"], avg_cost)
        ma17 = _to_float(hold.get("ma17"), cur_price)
        init_sl = _to_float(matched["initial_sl"], 0.0)
        tp1 = _to_float(matched["initial_tp1"], 0.0)
        tp2 = _to_float(matched["initial_tp2"], 0.0)

        init_trailing = compute_ratchet_trailing_stop(
            prev_trailing_stop=init_sl,
            initial_sl=init_sl,
            avg_cost_price=avg_cost,
            current_price=cur_price,
            initial_tp1=tp1,
            ma17=ma17,
            status="OPEN",
        )

        new_card = {
            "position_id": pid,
            "stock_no": sno,
            "stock_name": str(hold.get("stock_name") or matched.get("stock_name") or sno).strip(),
            "status": "OPEN",
            "entry_source": matched["entry_source"],
            "source_scan_date": matched["source_scan_date"],
            "source_rank": matched["source_rank"],
            "tactical_type": matched["tactical_type"],
            "opened_date": opened_str,
            "initial_qty": init_qty,
            "peak_qty": peak_qty,
            "current_qty": cur_qty,
            "avg_cost_price": round(avg_cost, 2),
            "initial_tp1": tp1,
            "initial_tp2": tp2,
            "initial_sl": init_sl,
            "trailing_stop": init_trailing,
            "entry_thesis": matched["entry_thesis"],
            "invalidation_rule": matched["invalidation_rule"],
            "war_room_url": str(hold.get("war_room_url") or matched.get("war_room_url") or "").strip(),
            "last_eval_date": "",
            "last_ai_action": "🟢 順勢續抱",
            "last_ai_summary": "",
            "closed_date": "",
            "realized_pnl": "",
            "user_note": "",
            "updated_at": now_iso,
            "Audit_Grade": matched.get("Audit_Grade", ""),
            "Execution_Tactic": matched.get("Execution_Tactic", ""),
            "Ideal_Buy_Or_Ref": matched.get("Ideal_Buy_Or_Ref", ""),
            "Chase_Limit_Price": matched.get("Chase_Limit_Price", ""),
            "Hard_Stop_Loss": matched.get("Hard_Stop_Loss", init_sl),
            "TP1_Target_Or_POC": matched.get("TP1_Target_Or_POC", tp1),
            "Deterministic_RR": matched.get("Deterministic_RR", ""),
            "Bear_Case_Warning": matched.get("Bear_Case_Warning", ""),
            "Invalidation_Triggers": matched.get("Invalidation_Triggers", ""),
            "Allocation_Weight_Pct": matched.get("Allocation_Weight_Pct", ""),
            "Tier1_Entry_Plan": matched.get("Tier1_Entry_Plan", ""),
            "Tier2_Entry_Plan": matched.get("Tier2_Entry_Plan", ""),
            "Tier3_Entry_Plan": matched.get("Tier3_Entry_Plan", ""),
            "wave_buy_log": "",
            "recent_battle_log": "",
            "Execution_Playbook": matched.get("Execution_Playbook", ""),
            "Entry_Tranches_Json": matched.get("Entry_Tranches_Json", ""),
            "Committee_Debate_Summary": matched.get("Committee_Debate_Summary", ""),
        }
        new_card["wave_buy_log"] = _resolve_wave_buy_log(
            "",
            wave,
            opened_date=opened_str,
            initial_qty=init_qty,
            current_qty=cur_qty,
            avg_cost_price=avg_cost,
        )
        new_card["recent_battle_log"] = _refresh_position_battle_log(
            new_card,
            wave_state=wave,
            hold_info=hold,
            tech_info=(tech_map or {}).get(sno),
            today_iso=today_iso,
            is_pre_market=is_pre_market,
            reports_dir=reports_dir,
        )
        # v7.1.0 Day 1 -> Day 2 閉環：回溯近 3 交易日 07:30 終審寫入戰略日記（不覆寫原計畫 Allocation_Weight_Pct）
        recent_mv = _lookup_recent_morning_verdict(reports_dir, sno, opened_str or today_iso, max_lookback_trading_days=3)
        if recent_mv is not None:
            v_dt, v_obj = recent_mv
            v_code = str(v_obj.get("morning_verdict") or "").strip()
            v_lbl = MORNING_VERDICT_LABELS.get(v_code, v_code)
            adj_pct = v_obj.get("adjusted_allocation_pct")
            adj_s = f"｜盤前仲裁建議 {adj_pct}%" if adj_pct not in (None, "") else ""
            inst_s = str(v_obj.get("adjusted_entry_instruction") or "").strip()[:80]
            verdict_log_line = f"[{v_dt} 晨報終審] {v_lbl}{adj_s}" + (f"｜{inst_s}" if inst_s else "")
            new_card["recent_battle_log"] = _upsert_battle_log_entries(
                new_card.get("recent_battle_log"),
                [verdict_log_line],
                opened_date=opened_str,
            )
            # 盤前推翻隔夜契約而建倉：把推翻前提釘進不會被覆寫的失效紅線，供每日追蹤逐日檢驗
            if v_obj.get("override"):
                premise = str(v_obj.get("overnight_impact_rationale") or "").strip()
                if premise:
                    base_rule = str(new_card.get("invalidation_rule") or "").strip()
                    tag = "｜盤前推翻隔夜契約之前提（前提不再成立即視同失效）："
                    if tag not in base_rule:
                        new_card["invalidation_rule"] = f"{base_rule}{tag}{premise[:160]}"
        updated_memory.append(new_card)
        known_position_ids.add(pid)
        events.append(
            {
                "type": "NEW_BOUND",
                "stock_no": sno,
                "stock_name": new_card["stock_name"],
                "position_id": pid,
                "entry_source": new_card["entry_source"],
                "source_scan_date": new_card["source_scan_date"],
                "source_rank": new_card["source_rank"],
                "avg_cost_price": new_card["avg_cost_price"],
                "qty": cur_qty,
                "initial_tp1": tp1,
                "initial_tp2": tp2,
                "initial_sl": init_sl,
            }
        )

    # Sort OPEN / TP1_PARTIAL_TAKEN first, then CLOSED by opened_date descending
    status_order = {"OPEN": 0, "RELOADED_AFTER_TRIM": 1, "TP1_PARTIAL_TAKEN": 2, "CLOSED": 3}
    updated_memory.sort(
        key=lambda m: (
            status_order.get(str(m.get("status", "OPEN")).upper(), 9),
            str(m.get("opened_date", "")),
            clean_leading_zero_code(m.get("stock_no", "")),
        )
    )

    projected_holdings = sync_holdings_with_memory_cards(holdings_rows, updated_memory)
    return updated_memory, projected_holdings, events


def format_memory_sync_discord_report(
    *,
    as_of: date,
    events: list[dict[str, Any]],
) -> list[str]:
    """Format concise notification when new memory cards are bound or positions change stage."""
    if not events:
        return []
    lines: list[str] = [f"🌙 【台新 盤後持股記憶歸因快訊】({as_of.isoformat()})"]
    for ev in events:
        etype = ev.get("type")
        sno = ev.get("stock_no")
        sname = ev.get("stock_name")
        if etype == "NEW_BOUND":
            lines.append(
                f"📌 **新建倉綁定**：`{sno} {sname}`（{ev['qty']:,} 股｜買入均價 {ev['avg_cost_price']} 元）\n"
                f"   • 命中來源：`{ev['entry_source']}` ({ev['source_scan_date']} #{ev['source_rank']})\n"
                f"   • 鎖定錨點：🎯 TP1 `{ev['initial_tp1']}` ｜ 🏆 TP2 `{ev['initial_tp2']}` ｜ 🛡️ 初始停損 `{ev['initial_sl']}`"
            )
        elif etype == "PARTIAL_TAKEN":
            lines.append(
                f"💰 **已完成分批停利**：`{sno} {sname}` 持股由 {ev['prev_qty']:,} 股減碼至 {ev['current_qty']:,} 股，"
                f"狀態推進至 `TP1_PARTIAL_TAKEN`，後續主目標鎖定 TP2 `{ev['tp2']}` 元！"
            )
        elif etype == "CLOSED":
            pnl = _to_int(ev.get("realized_pnl", 0))
            pnl_str = f"（波段已實現損益 {pnl:+,} 元）" if pnl != 0 else ""
            lines.append(f"🏁 **波段結案平倉**：`{sno} {sname}` 庫存已歸零結案{pnl_str}。")
    return _chunk_discord_messages(lines)


def parse_morning_battle_ai_response(raw_text: str) -> dict[str, Any]:
    """Extract and normalize JSON output from morning brief AI strategy/extract responses."""
    empty_res: dict[str, Any] = {
        "morning_battle_headline": "",
        "portfolio_exposure_directive": "",
        "pick_verdicts": [],
        "positions": [],
    }
    text = (raw_text or "").strip()
    if not text:
        return empty_res

    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    candidate = m.group(1) if m else text
    if not m:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            candidate = text[start : end + 1]

    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        cleaned = re.sub(r",\s*([\]\}])", r"\1", candidate)
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError:
            return empty_res

    if not isinstance(parsed, dict):
        return empty_res

    pos_list = parsed.get("positions")
    if not isinstance(pos_list, list):
        pos_list = []

    norm_positions: list[dict[str, Any]] = []
    for item in pos_list:
        if not isinstance(item, dict):
            continue
        sno = clean_leading_zero_code(item.get("stock_no") or item.get("stock_id") or "")
        pid = clean_leading_zero_code(item.get("position_id") or "")
        if not sno and not pid:
            continue
        raw_pb = item.get("intraday_playbook")
        pb_dict = (
            {
                "bull_scenario": str(raw_pb.get("bull_scenario") or "").strip(),
                "pullback_scenario": str(raw_pb.get("pullback_scenario") or "").strip(),
                "next_day_watch": str(raw_pb.get("next_day_watch") or "").strip(),
            }
            if isinstance(raw_pb, Mapping)
            else {}
        )
        norm_positions.append(
            {
                "position_id": pid,
                "stock_no": sno,
                "ai_action_tag": normalize_ai_action_tag(item.get("ai_action_tag")),
                "recommended_trailing_stop": round(_to_float(item.get("recommended_trailing_stop"), 0.0), 2),
                "thesis_intact": bool(item.get("thesis_intact", True)),
                "anti_early_exit_mode": str(item.get("anti_early_exit_mode") or "").strip().upper(),
                "red_flag_warning": str(item.get("red_flag_warning") or "").strip(),
                "order_instruction": str(item.get("order_instruction") or "").strip(),
                "pm_rationale": str(item.get("pm_rationale") or "").strip(),
                "intraday_playbook": pb_dict,
                "capital_efficiency_verdict": str(item.get("capital_efficiency_verdict") or "").strip(),
                "tp_upgrade_proposal": str(item.get("tp_upgrade_proposal") or "").strip(),
                "next_day_memory_digest": str(item.get("next_day_memory_digest") or "").strip(),
            }
        )

    raw_picks_v = parsed.get("pick_verdicts")
    if not isinstance(raw_picks_v, list):
        raw_picks_v = []
    norm_pick_verdicts: list[dict[str, Any]] = []
    for pv in raw_picks_v:
        if not isinstance(pv, Mapping):
            continue
        p_sno = clean_leading_zero_code(pv.get("stock_no") or pv.get("stock_id") or "")
        if not p_sno:
            continue
        verdict_code = str(pv.get("morning_verdict") or "").strip().upper()
        if verdict_code not in _VALID_MORNING_VERDICTS:
            verdict_code = "UNVERIFIED_MANUAL_CHECK"
        rec_px_raw = pv.get("recommended_entry_price_twd")
        rec_px = round(_to_float(rec_px_raw, 0.0), 2) if rec_px_raw not in (None, "", 0, "無") else None
        if rec_px is not None and rec_px <= 0:
            rec_px = None
        norm_pick_verdicts.append(
            {
                "stock_no": p_sno,
                "stock_name": str(pv.get("stock_name") or "").strip(),
                "source_strategy": str(pv.get("source_strategy") or "").strip(),
                "morning_verdict": verdict_code,
                "adjusted_allocation_pct": max(0.0, round(_to_float(pv.get("adjusted_allocation_pct"), 0.0), 1)),
                "recommended_entry_price_twd": rec_px,
                "adjusted_entry_instruction": str(pv.get("adjusted_entry_instruction") or "").strip(),
                "overnight_impact_rationale": str(pv.get("overnight_impact_rationale") or "").strip(),
                "priority_rank": _parse_priority_rank(pv.get("priority_rank")),
            }
        )

    return {
        "morning_battle_headline": str(parsed.get("morning_battle_headline") or "").strip(),
        "portfolio_exposure_directive": str(parsed.get("portfolio_exposure_directive") or "").strip(),
        "pick_verdicts": norm_pick_verdicts,
        "positions": norm_positions,
    }


def _tw_tick_step(price: float, stock_no: str = "") -> float:
    p = float(price)
    if clean_leading_zero_code(stock_no).startswith("00"):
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


def _round_tw_tick_nearest(price: float, stock_no: str = "") -> float:
    px = _to_float(price, 0.0)
    if px <= 0:
        return 0.0
    step = _tw_tick_step(px, stock_no)
    return round(round(px / step) * step, 2)


def _format_morning_valuation_anchors(
    p2: Mapping[str, Any] | None,
    val: Mapping[str, Any] | None,
    strat_pkg: Mapping[str, Any] | None = None,
    stock_no: str = "",
) -> str:
    """產出 Python 明算的前瞻 PE 合理價、保守估值底與 4% 殖利率保護價（防晨報 AI 心算誤差）。"""
    if isinstance(strat_pkg, Mapping):
        pre = str(strat_pkg.get("val_floors_line") or "").strip()
        if pre:
            return pre

    parts: list[str] = []
    p2_map = p2 if isinstance(p2, Mapping) else {}
    val_map = val if isinstance(val, Mapping) else {}

    fwd_eps = _to_float(p2_map.get("implied_forward_eps"), 0.0)
    peer_pe = _to_float(p2_map.get("sector_benchmark_pe"), 0.0)
    if fwd_eps > 0:
        conservative_pe = max(10.0, (peer_pe if peer_pe > 0 else 16.0) * 0.78)
        pe_floor = _round_tw_tick_nearest(fwd_eps * conservative_pe, stock_no)
        if peer_pe > 0:
            fair_pe_val = _round_tw_tick_nearest(fwd_eps * peer_pe, stock_no)
            parts.append(
                f"本業前瞻EPS={fwd_eps:.2f}元（同業中位{peer_pe:.1f}x PE合理價={fair_pe_val:.2f}元／保守底{conservative_pe:.1f}x PE={pe_floor:.2f}元）"
            )
        else:
            parts.append(
                f"本業前瞻EPS={fwd_eps:.2f}元（保守估值底{conservative_pe:.1f}x PE={pe_floor:.2f}元）"
            )

    cash_div = _to_float(val_map.get("cash_dividend"), 0.0)
    if cash_div > 0:
        div_4pct_floor = _round_tw_tick_nearest(cash_div / 0.04, stock_no)
        parts.append(f"4%殖利率保護價={div_4pct_floor:.2f}元")

    return " ｜ ".join(parts)


def compute_tw_daily_price_limits(prev_close: float, stock_no: str = "") -> tuple[float, float]:
    """Compute Taiwan ±10% daily limit-up (floor to valid tick) and limit-down (ceil to valid tick)."""
    px = _to_float(prev_close, 0.0)
    if px <= 0:
        return 0.0, 0.0
    raw_up = px * 1.10
    step_up = _tw_tick_step(raw_up, stock_no)
    limit_up = round(math.floor(raw_up / step_up + 1e-9) * step_up, 2)

    raw_dn = px * 0.90
    step_dn = _tw_tick_step(raw_dn, stock_no)
    limit_down = round(math.ceil(raw_dn / step_dn - 1e-9) * step_dn, 2)
    return limit_up, limit_down


def build_sorted_price_ladder(anchors: list[tuple[str, float]]) -> str:
    """Format non-zero key price anchors sorted strictly from highest to lowest for AI spatial accuracy."""
    valid = [(lbl, round(float(val), 2)) for lbl, val in anchors if val is not None and float(val) > 0]
    if not valid:
        return ""
    valid.sort(key=lambda x: x[1], reverse=True)
    return " > ".join(f"{lbl} `{val:.2f}`" for lbl, val in valid)


def _get_morning_brief_extract_schema() -> Any | None:
    """Return Pydantic schema for Stage 2 Vertex AI Structured Outputs (`AI_MODEL_MID`)."""
    try:
        from pydantic import BaseModel, Field

        class IntradayPlaybookSchema(BaseModel):
            bull_scenario: str = Field(description="強彈／突破／鎖漲停情境應對（含爆量標準與壓力位）")
            pullback_scenario: str = Field(description="遇壓拉回／回測支撐情境應對（含低接或高出低進回補條件）")
            next_day_watch: str = Field(description="今日盤後關鍵檢驗點與下個交易日預告")

        class MorningPickVerdictSchema(BaseModel):
            stock_no: str = Field(description="昨夜新星股票代號")
            stock_name: str = Field(default="", description="股名")
            source_strategy: str = Field(default="", description="alignment_2130 或 rebound_2200")
            morning_verdict: str = Field(description="EXECUTE | DOWNGRADE_DEEP | NO_CHASE_HIGH | VETO_WATCH | SKIP_FULL_EXPOSURE")
            adjusted_allocation_pct: float = Field(default=0.0, description="仲裁後佔波段池配置 %（VETO/SKIP 必為 0）")
            recommended_entry_price_twd: float | None = Field(default=None, description="僅1批劇本被降檔時填單一限價，否則 null")
            adjusted_entry_instruction: str = Field(description="今日委託掛單或觀望指令（90字內）")
            overnight_impact_rationale: str = Field(description="隔夜美股與新聞衝擊判讀依據（120字內）")
            priority_rank: int | None = Field(default=None, description="跨池優先序（1 為最優先），取自原文該檔之跨池優先序")

        class MorningBriefPositionSchema(BaseModel):
            position_id: str = Field(description="記憶卡唯一碼（須與清單完全一致）")
            stock_no: str = Field(description="股票代號")
            ai_action_tag: str = Field(description="標準行動標籤")
            recommended_trailing_stop: float = Field(description="最終防守底線純數字")
            thesis_intact: bool = Field(description="原買進劇本是否依然完好")
            anti_early_exit_mode: str = Field(default="", description="STRONG_ONE_THIRD | STANDARD_TRIM | 空字串")
            red_flag_warning: str = Field(default="", description="提前變臉預警摘要，無紅旗填空字串")
            order_instruction: str = Field(description="今日核心一句話指令（90字內）")
            intraday_playbook: IntradayPlaybookSchema
            capital_efficiency_verdict: str = Field(description="資金效率與換股機會成本裁決（80字內）")
            tp_upgrade_proposal: str = Field(default="", description="僅限基本面實質上修才填寫目標價上修建議，否則空字串")
            next_day_memory_digest: str = Field(description="明日記憶摘要（110字內完整句，絕不截斷）")
            pm_rationale: str = Field(description="核心裁決依據摘要（150字內）")

        class MorningBriefExtractSchema(BaseModel):
            morning_battle_headline: str = Field(description="今日晨會總評（140字內）")
            portfolio_exposure_directive: str = Field(default="", description="今日主動波段池總曝險與資金分配總令（90字內）")
            pick_verdicts: list[MorningPickVerdictSchema] = Field(default_factory=list)
            positions: list[MorningBriefPositionSchema] = Field(default_factory=list)

        return MorningBriefExtractSchema
    except Exception:  # noqa: BLE001
        return None


def normalize_and_guard_pick_verdicts(
    valid_fresh_picks: Sequence[Mapping[str, Any]],
    raw_verdicts: Sequence[Mapping[str, Any]],
    *,
    macro_context: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Apply 3 deterministic post-guardrails on 07:30 Stage 2 pick verdicts:

    1. Split overnight gate: VIX>=30 applies globally; local SOX/TSM shock only forces DOWNGRADE_DEEP on
       HIGH_TECH_BETA or beta_60d>=0.85 DIRECT_MARKET_ENTRY picks (exempts low-beta defensive picks).
    2. 1-tranche DOWNGRADE_DEEP bounds check: limit_down <= recommended_entry_price_twd < orig_T1.
    3. Fail-safe on missing Stage 2 extraction: defaults to UNVERIFIED_MANUAL_CHECK (never auto-EXECUTE).

    Record-only overnight contract check: when the night CIO's structured `veto_triggers` fire but the AI's
    raw verdict is still EXECUTE / NO_CHASE_HIGH and the pick stays orderable after guardrail 1,
    the verdict is flagged `override=True` (the AI verdict itself is never changed here).
    """
    from ai_committee_schemas import evaluate_overnight_contract, evaluate_preopen_direct_entry_gate

    by_sno: dict[str, Mapping[str, Any]] = {}
    for rv in raw_verdicts:
        if not isinstance(rv, Mapping):
            continue
        s = clean_leading_zero_code(rv.get("stock_no") or rv.get("stock_id") or "")
        if s and s not in by_sno:
            by_sno[s] = rv

    guarded: dict[str, dict[str, Any]] = {}
    for pick in valid_fresh_picks:
        sno = clean_leading_zero_code(pick.get("stock_no") or "")
        if not sno:
            continue
        sname = str(pick.get("stock_name") or sno).strip()
        src_strat = str(pick.get("source_strategy") or "").strip()
        pb = str(pick.get("execution_playbook") or "").strip().upper()
        tranches = list(pick.get("tranches") or [])
        total_tiers = int(pick.get("total_tiers") or len(tranches) or 1)
        ov_sens = pick.get("overnight_sensitivity") if isinstance(pick.get("overnight_sensitivity"), Mapping) else {}
        t_type = str(ov_sens.get("transmission_type") or "").strip().upper() or None
        beta_60d = pick.get("beta_60d")

        rv = by_sno.get(sno)
        if rv is None:
            if pick.get("already_held"):
                guarded[sno] = {
                    "stock_no": sno,
                    "stock_name": sname,
                    "source_strategy": src_strat,
                    "morning_verdict": "EXECUTE",
                    "verdict_label": "📌 已在庫存中・由持股區統籌",
                    "adjusted_allocation_pct": 0.0,
                    "recommended_entry_price_twd": None,
                    "adjusted_entry_instruction": "已在波段追蹤庫存內，依持股區作戰指令統籌加碼與風控（不重複開新倉）。",
                    "overnight_impact_rationale": "再度入選昨夜新星，統一由持股記憶追蹤卡控管。",
                    "order_ticket_eligible": False,
                    "guard_notes": ["already_held_managed_in_positions"],
                }
                continue
            guarded[sno] = {
                "stock_no": sno,
                "stock_name": sname,
                "source_strategy": src_strat,
                "morning_verdict": "UNVERIFIED_MANUAL_CHECK",
                "verdict_label": MORNING_VERDICT_LABELS["UNVERIFIED_MANUAL_CHECK"],
                "adjusted_allocation_pct": 0.0,
                "recommended_entry_price_twd": None,
                "adjusted_entry_instruction": "⚠️ 隔夜未覆核，請人工檢視戰略書原文確認",
                "overnight_impact_rationale": "系統未取得完整結構化終審結果，已自動鎖定為待人工確認（不放行掛單票匣）。",
                "order_ticket_eligible": False,
                "guard_notes": ["stage2_missing_failsafe"],
            }
            continue

        verdict = str(rv.get("morning_verdict") or "").strip().upper()
        if verdict not in _VALID_MORNING_VERDICTS:
            verdict = "UNVERIFIED_MANUAL_CHECK"
        adj_alloc = max(0.0, round(_to_float(rv.get("adjusted_allocation_pct"), 0.0), 1))
        rec_px_raw = rv.get("recommended_entry_price_twd")
        rec_px = _round_tw_tick_nearest(_to_float(rec_px_raw, 0.0), sno) if rec_px_raw not in (None, "", 0) else None
        if rec_px is not None and rec_px <= 0:
            rec_px = None
        inst = str(rv.get("adjusted_entry_instruction") or "").strip()
        rationale = str(rv.get("overnight_impact_rationale") or "").strip()
        notes: list[str] = []
        raw_ai_verdict = verdict
        contract = evaluate_overnight_contract(ov_sens, macro_context)

        # Guardrail 1: Split overnight gate for DIRECT_MARKET_ENTRY
        if pb == "DIRECT_MARKET_ENTRY" and verdict in ("EXECUTE", "NO_CHASE_HIGH"):
            gate = evaluate_preopen_direct_entry_gate(
                macro_context,
                transmission_type=t_type,
                beta_60d=float(beta_60d) if beta_60d is not None else None,
            )
            if gate.get("enforce_downgrade"):
                verdict = "DOWNGRADE_DEEP"
                notes.append("split_overnight_gate_downgrade")
                g_reasons = "；".join(gate.get("reasons") or [])
                if g_reasons and g_reasons not in rationale:
                    rationale = f"【盤前分流閘門強制降檔：{g_reasons}】{rationale}"

        # Guardrail 2: 1-tranche DOWNGRADE_DEEP single-price bounds validation (prevents empty ticket or invalid order)
        orig_t1 = _to_float(
            (tranches[0].get("limit_price_twd") if tranches else None)
            or pick.get("chase_limit_price")
            or pick.get("close_ref"),
            0.0,
        )
        lim_dn = _to_float(pick.get("limit_down_price"), 0.0)
        if verdict == "DOWNGRADE_DEEP" and total_tiers <= 1 and orig_t1 > 0:
            in_bounds = (
                rec_px is not None
                and rec_px < orig_t1
                and (lim_dn <= 0 or rec_px >= lim_dn)
            )
            if not in_bounds:
                candidates: list[float] = []
                for anc in (pick.get("support_price"), pick.get("ma17"), orig_t1 * 0.985):
                    af = _round_tw_tick_nearest(_to_float(anc, 0.0), sno)
                    if 0 < af < orig_t1 and (lim_dn <= 0 or af >= lim_dn):
                        candidates.append(af)
                if candidates:
                    rec_px = candidates[0]
                else:
                    step = _tw_tick_step(orig_t1, sno)
                    fb_px = _round_tw_tick_nearest(orig_t1 - step, sno)
                    if lim_dn > 0 and fb_px < lim_dn:
                        fb_px = lim_dn
                    rec_px = fb_px if fb_px < orig_t1 else _round_tw_tick_nearest(orig_t1 * 0.99, sno)
                notes.append(f"1tranche_downgrade_bounds_fixed={rec_px:.2f}")
                if str(rec_px) not in inst:
                    inst = f"降檔改掛單批支撐限價 {rec_px:.2f} 元（原開盤/單點價 {orig_t1:.2f} 元取消）"

        # Guardrail 3: Zero allocation and block ticket for non-executable verdicts
        if verdict in _BLOCK_ORDER_TICKET_VERDICTS:
            adj_alloc = 0.0
            eligible = False
        else:
            eligible = not bool(pick.get("already_held"))

        override = bool(
            contract.get("triggered")
            and raw_ai_verdict in ("EXECUTE", "NO_CHASE_HIGH")
            and verdict in ("EXECUTE", "NO_CHASE_HIGH")
            and eligible
        )
        if override:
            notes.append("overnight_contract_override")

        guarded[sno] = {
            "stock_no": sno,
            "stock_name": sname,
            "source_strategy": src_strat,
            "morning_verdict": verdict,
            "verdict_label": MORNING_VERDICT_LABELS.get(verdict, verdict),
            "adjusted_allocation_pct": adj_alloc,
            "recommended_entry_price_twd": rec_px,
            "adjusted_entry_instruction": inst,
            "overnight_impact_rationale": rationale,
            "order_ticket_eligible": eligible,
            "guard_notes": notes,
            "priority_rank": _parse_priority_rank(rv.get("priority_rank")),
            "overnight_contract_triggered": bool(contract.get("triggered")),
            "overnight_contract_hits": str(contract.get("hit_summary") or ""),
            "override": override,
        }

    return guarded


def _parse_priority_rank(raw: Any) -> int | None:
    try:
        val = int(float(raw))
    except (TypeError, ValueError):
        return None
    return val if val >= 1 else None


def enforce_cross_pool_exposure_caps(
    guarded: dict[str, dict[str, Any]],
    valid_fresh_picks: Sequence[Mapping[str, Any]],
    *,
    market_regime: Mapping[str, Any] | None,
    current_swing_pct: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Deterministic cross-pool (trend + rebound) cap after the pre-market AI arbitration.

    Trims orderable picks in the AI's own cross-pool priority (`priority_rank`; missing ranks fall back to
    the night allocation weight) so that:
    - the combined weight of one canonical sector stays <= the light's sector cap, and
    - the combined new weight stays <= system total cap - current swing exposure (when cash is known;
      otherwise only the new picks' total is checked).
    Picks trimmed to 0 become `SKIP_FULL_EXPOSURE` and leave the order ticket box.
    """
    from ai_committee_schemas import regime_exposure_caps
    from taxonomy_service import normalize_canonical_sector

    caps = regime_exposure_caps(market_regime)
    sector_cap = float(caps["sector_cap_pct"])
    total_left = float(caps["total_cap_pct"]) - max(0.0, float(current_swing_pct or 0.0))
    total_left = max(0.0, total_left)

    pick_by_sno = {clean_leading_zero_code(p.get("stock_no") or ""): p for p in valid_fresh_picks}

    def _sort_key(sno: str) -> tuple[int, float, str]:
        g = guarded[sno]
        rank = g.get("priority_rank")
        night_w = _to_float((pick_by_sno.get(sno) or {}).get("allocation_weight_pct"), 0.0)
        return (int(rank) if isinstance(rank, int) else 10_000, -night_w, sno)

    active = [
        sno
        for sno, g in guarded.items()
        if g.get("order_ticket_eligible") and _to_float(g.get("adjusted_allocation_pct"), 0.0) > 0
    ]
    sector_used: dict[str, float] = {}
    for sno in sorted(active, key=_sort_key):
        g = guarded[sno]
        pick = pick_by_sno.get(sno) or {}
        raw_row = pick.get("raw_row") if isinstance(pick.get("raw_row"), Mapping) else {}
        canon = str(raw_row.get("canonical_sector_key") or "").strip() or normalize_canonical_sector(
            str(pick.get("sub_industry") or ""), stock_id=sno
        )
        want = _to_float(g.get("adjusted_allocation_pct"), 0.0)
        allowed = min(want, max(0.0, sector_cap - sector_used.get(canon, 0.0)), total_left)
        allowed = max(0.0, round(allowed, 1))
        if allowed < want:
            reasons: list[str] = []
            if sector_cap - sector_used.get(canon, 0.0) < want:
                reasons.append(f"同產業（{canon}）合計上限 {sector_cap:.0f}%")
            if total_left < want:
                reasons.append(f"波段池總曝險上限 {caps['total_cap_pct']:.0f}%")
            note = f"組合風控：{'、'.join(reasons) or '曝險上限'}，權重由 {want:.0f}% 降為 {allowed:.0f}%"
            g["adjusted_allocation_pct"] = allowed
            g["cross_pool_cap_note"] = note
            g.setdefault("guard_notes", []).append(f"cross_pool_cap {want:.1f}->{allowed:.1f}")
            if allowed <= 0:
                g["morning_verdict"] = "SKIP_FULL_EXPOSURE"
                g["verdict_label"] = MORNING_VERDICT_LABELS["SKIP_FULL_EXPOSURE"]
                g["order_ticket_eligible"] = False
                g["override"] = False
        sector_used[canon] = sector_used.get(canon, 0.0) + allowed
        total_left = max(0.0, total_left - allowed)
    return guarded


def build_tracked_position_gatekeeper_signals(
    mem: Mapping[str, Any],
    hold_agg: Mapping[str, Any],
    tech_info: Mapping[str, Any] | None = None,
    *,
    macro_context: Mapping[str, Any] | None = None,
    chip_info: Mapping[str, Any] | None = None,
    beta_60d: float | None = None,
) -> dict[str, Any]:
    """Run deterministic Python checks (TP1/TP2, stop breach, Style B 50% & 1/3 anti-early-exit, ratchet & left-side floor)."""
    qty = _to_int(hold_agg.get("qty", mem.get("current_qty", 0)))
    avg_cost = _to_float(hold_agg.get("avg_cost_price"), _to_float(mem.get("avg_cost_price"), 0.0))
    cur_price = _to_float(hold_agg.get("current_price"), avg_cost)
    ma17 = _to_float(hold_agg.get("ma17"), cur_price)
    ma45 = _to_float(hold_agg.get("ma45"), cur_price)
    ma117 = _to_float(hold_agg.get("ma117"), cur_price)
    ma189 = _to_float(hold_agg.get("ma189"), cur_price)
    tp1 = _to_float(mem.get("initial_tp1"), 0.0)
    tp2 = _to_float(mem.get("initial_tp2"), 0.0)
    init_sl = _to_float(mem.get("initial_sl"), 0.0)
    prev_stop = _to_float(mem.get("trailing_stop"), init_sl)
    status = str(mem.get("status", "OPEN")).strip().upper()

    t_info = tech_info or {}
    bias_ma17_pct = _to_float(
        t_info.get("bias_ma17_pct"),
        round(((cur_price - ma17) / ma17 * 100.0), 2) if ma17 > 0 else 0.0,
    )
    bias_ma189_pct = _to_float(
        t_info.get("bias_ma189_pct"),
        round(((cur_price - ma189) / ma189 * 100.0), 2) if ma189 > 0 else 0.0,
    )
    prev_high = _to_float(t_info.get("prev_high"), cur_price)
    prev_low = _to_float(t_info.get("prev_low"), cur_price)
    atr14 = _to_float(t_info.get("atr14"), round(cur_price * 0.025, 2))
    vol_poc_60d = _to_float(t_info.get("vol_poc_60d"), cur_price)
    rsi_14 = _to_float(t_info.get("rsi_14"), 50.0)
    daily_return_pr = _to_float(t_info.get("daily_return_pr"), 50.0)

    ratchet_floor = compute_ratchet_trailing_stop(
        prev_trailing_stop=prev_stop,
        initial_sl=init_sl,
        avg_cost_price=avg_cost,
        current_price=cur_price,
        initial_tp1=tp1,
        ma17=ma17,
        status=status,
    )
    trim_plan = compute_style_b_trim_plan(qty)

    # Calculate left-side structural support floor for deeply oversold / breakdown positions
    base_low = min(prev_low, cur_price) if prev_low > 0 else cur_price
    atr_buffer = atr14 * 0.8 if atr14 > 0 else cur_price * 0.02
    poc_candidate = vol_poc_60d if (0 < vol_poc_60d <= cur_price) else base_low
    left_side_structural_floor = round(
        max(cur_price * 0.90, min(base_low * 0.985, poc_candidate, base_low - atr_buffer * 0.5)),
        2,
    )
    if left_side_structural_floor <= 0 and cur_price > 0:
        left_side_structural_floor = round(cur_price * 0.96, 2)

    # Calculate left-side rebound resistance target (for staged trimming on oversold bounce without altering TP1/TP2)
    overhead_candidates = [v for v in (ma189, vol_poc_60d, avg_cost) if v > cur_price > 0]
    rebound_resistance_target = round(min(overhead_candidates), 2) if overhead_candidates else round(tp1, 2)

    tp2_reached = tp2 > 0 and cur_price >= tp2 * 0.995
    tp1_reached = tp1 > 0 and cur_price >= tp1 * 0.99
    stop_breached = ratchet_floor > 0 and cur_price > 0 and cur_price <= ratchet_floor

    sno = clean_leading_zero_code(mem.get("stock_no", ""))
    limit_up_price, limit_down_price = compute_tw_daily_price_limits(cur_price, sno)
    tech_missing = bool(
        (not tech_info)
        or (
            cur_price > 0
            and ma17 == cur_price
            and ma45 == cur_price
            and ma117 == cur_price
            and ma189 == cur_price
            and rsi_14 == 50.0
            and prev_high == cur_price
            and prev_low == cur_price
        )
    )

    flags: list[str] = []
    if tech_missing:
        flags.append("⚠️【技術面日線快取缺失 — 嚴禁自行腦補均線支撐價】")
    if tp2_reached:
        flags.append(f"🏆【已達建倉第二目標價 TP2 ({tp2})】")
    elif tp1_reached and status in ("OPEN", "RELOADED_AFTER_TRIM"):
        flags.append(f"🔔【已達或逼近建倉第一目標價 TP1 ({tp1}) — 可評估分批鎖利】")
    elif status == "TP1_PARTIAL_TAKEN":
        flags.append(f"✅【已完成 TP1 賣半鎖利，目前剩餘部位主攻 TP2 ({tp2})，回檔亦可評估高出低進回補】")
    elif status == "RELOADED_AFTER_TRIM":
        flags.append(f"🔄【本波段曾減碼鎖利後已逢低回補，可再次依 TP1 ({tp1}) / TP2 ({tp2}) 規劃波段操作】")
    if stop_breached:
        flags.append(
            f"⚡【收盤價 {cur_price} 低於右側防守參考價 {ratchet_floor} "
            f"(17MA乖離 {bias_ma17_pct:+.1f}% / 189MA乖離 {bias_ma189_pct:+.1f}%) "
            f"➔ 請啟動瑤姐四維度審判：裁決屬『錯殺低接/價值防守』或『邏輯毀滅停損』】"
        )

    dist_tp1_pct = round(((tp1 - cur_price) / cur_price * 100.0), 2) if (tp1 > 0 and cur_price > 0) else 0.0
    dist_tp2_pct = round(((tp2 - cur_price) / cur_price * 100.0), 2) if (tp2 > 0 and cur_price > 0) else 0.0

    c_info = chip_info or {}
    ma17_slope5_raw = t_info.get("ma17_slope5_pct")
    ma17_slope5 = float(ma17_slope5_raw) if ma17_slope5_raw not in (None, "") else None
    t5_raw = c_info.get("trust_5d_lots", t_info.get("trust_5d_lots"))
    i5_raw = c_info.get("three_inst_5d_lots", t_info.get("three_inst_5d_lots"))
    t5_val = float(t5_raw) if t5_raw not in (None, "") else None
    i5_val = float(i5_raw) if i5_raw not in (None, "") else None
    b60_raw = beta_60d if beta_60d is not None else t_info.get("beta_60d")
    b60_val = float(b60_raw) if b60_raw not in (None, "") else None
    macro_tone = str((macro_context or {}).get("risk_tone") or "")
    anti_early_exit_profile = compute_anti_early_exit_profile(
        cur_price=cur_price,
        ma17=ma17,
        ma17_slope5_pct=ma17_slope5,
        trust_5d_lots=t5_val,
        three_inst_5d_lots=i5_val,
        is_climax_sell_bar=bool(t_info.get("is_climax_sell_bar", False)),
        macro_tone=macro_tone,
        beta_60d=b60_val,
        trim_plan=trim_plan,
    )

    return {
        "qty": qty,
        "avg_cost_price": avg_cost,
        "current_price": cur_price,
        "limit_up_price": limit_up_price,
        "limit_down_price": limit_down_price,
        "tech_missing": tech_missing,
        "return_pct": _to_float(hold_agg.get("return_pct"), 0.0),
        "unrealized_pnl": _to_int(hold_agg.get("unrealized_pnl"), 0),
        "weight_pct": _to_float(hold_agg.get("weight_pct"), 0.0),
        "ma17": ma17,
        "ma45": ma45,
        "ma117": ma117,
        "ma189": ma189,
        "bias_ma17_pct": bias_ma17_pct,
        "bias_ma189_pct": bias_ma189_pct,
        "prev_high": prev_high,
        "prev_low": prev_low,
        "atr14": atr14,
        "vol_poc_60d": vol_poc_60d,
        "rsi_14": rsi_14,
        "daily_return_pr": daily_return_pr,
        "ratchet_stop_floor": ratchet_floor,
        "left_side_structural_floor": left_side_structural_floor,
        "rebound_resistance_target": rebound_resistance_target,
        "trim_plan": trim_plan,
        "tp1_reached": tp1_reached,
        "tp2_reached": tp2_reached,
        "stop_breached": stop_breached,
        "dist_tp1_pct": dist_tp1_pct,
        "dist_tp2_pct": dist_tp2_pct,
        "anti_early_exit_profile": anti_early_exit_profile,
        "flags": flags,
    }


async def run_morning_battle_ai_review(
    active_memories: list[dict[str, Any]],
    *,
    agg_holdings: Mapping[str, Mapping[str, Any]],
    public_cache: Mapping[str, Mapping[str, str]],
    market_regime: Mapping[str, Any],
    macro_context: Mapping[str, Any],
    eval_date: date,
    tech_map: Mapping[str, Mapping[str, Any]] | None = None,
    deep_fund_map: Mapping[str, Mapping[str, Any]] | None = None,
    fresh_top_picks_block: str = "",
    valid_fresh_picks: Sequence[Mapping[str, Any]] | None = None,
    stale_picks: Sequence[Mapping[str, Any]] | None = None,
    picks_bundle: Mapping[str, Any] | None = None,
    waves_by_sno: Mapping[str, Mapping[str, Any]] | None = None,
    reports_dir: Path | None = None,
    strategy_out: dict[str, Any] | None = None,
    available_cash_info: Mapping[str, Any] | None = None,
    dump_prompt_only: bool = False,
    use_vertex_batch: bool | None = None,
    batch_poll_interval: float | None = None,
    batch_timeout_seconds: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], str, str]:
    """Unified 4-State Pre-Market Morning Brief (SASD v7.1.0):
    Routes State A (holdings + fresh picks), State B (holdings only), and State C (empty holdings + fresh picks)
    through one Stage 1 (`AI_MODEL_HIGH`) -> Stage 2 (`AI_MODEL_BASE` free / `AI_MODEL_MID` fallback) call.
    """
    valid_picks = [dict(p) for p in (valid_fresh_picks or [])]
    if not active_memories and not valid_picks:
        return active_memories, {}, "", ""

    dossier_blocks: list[str] = []
    gatekeeper_by_pid: dict[str, dict[str, Any]] = {}
    reselection_by_sno: dict[str, dict[str, Any] | None] = {}
    wave_meta_by_sno: dict[str, dict[str, Any]] = {}
    expected_positions_lines: list[str] = []
    expected_fresh_picks_lines: list[str] = [
        f"- stock_no=`{clean_leading_zero_code(p.get('stock_no') or '')}` ｜ 股名=`{p.get('stock_name', '')}` ｜ source_strategy=`{p.get('source_strategy', '')}`"
        for p in valid_picks
        if clean_leading_zero_code(p.get("stock_no") or "")
    ]

    for idx, mem in enumerate(active_memories, start=1):
        sno = clean_leading_zero_code(mem.get("stock_no", ""))
        pid = str(mem.get("position_id", f"{mem.get('opened_date')}_{sno}"))
        hold = agg_holdings.get(sno, {})
        t_info = dict((tech_map or {}).get(sno, {}))
        deep_pre = (deep_fund_map or {}).get(sno, {})
        chip_pre = deep_pre.get("chip") or {}
        strat_pre = deep_pre.get("strategic_tech_pkg") if isinstance(deep_pre.get("strategic_tech_pkg"), Mapping) else {}
        if strat_pre and strat_pre.get("rsi_14") is not None:
            t_info["rsi_14"] = strat_pre["rsi_14"]
        beta_pre = (strat_pre.get("rs_beta") or {}).get("beta_60d") if isinstance(strat_pre.get("rs_beta"), Mapping) else None
        gk = build_tracked_position_gatekeeper_signals(
            mem,
            hold,
            tech_info=t_info,
            macro_context=macro_context,
            chip_info=chip_pre,
            beta_60d=beta_pre,
        )
        gatekeeper_by_pid[pid] = gk
        expected_positions_lines.append(f"- position_id=`{pid}` ｜ stock_no=`{sno}` ｜ 股名=`{mem.get('stock_name', sno)}`")

        w_info = (waves_by_sno or {}).get(sno) or {}
        wave_meta_by_sno[sno] = {
            "wave_realized_log": str(w_info.get("wave_realized_log") or "").strip(),
            "wave_realized_pnl": _to_int(w_info.get("wave_realized_pnl"), 0),
            "wave_trim_count": _to_int(w_info.get("wave_trim_count"), 0),
            "wave_net_breakeven_price": _to_float(w_info.get("wave_net_breakeven_price"), 0.0),
        }

        reselection = find_latest_pick_reselection(
            sno,
            str(mem.get("opened_date") or ""),
            picks_bundle,
            source_scan_date=str(mem.get("source_scan_date") or ""),
        )
        reselection_by_sno[sno] = reselection

        pub = public_cache.get(sno, {})
        _, fund_verdict = _parse_stage1_trade_plan(pub.get("ai_summary_json", ""))
        fund_line = fund_verdict or "維持建倉時財報結論"
        flag_str = " ".join(gk["flags"]) if gk["flags"] else "🟢【劇本區間行進中】"
        user_note = str(mem.get("user_note") or "").strip()
        note_line = f"\n   - 投資人自訂備註：{user_note}" if user_note else ""

        # Wave buy batch log & dynamic v7.0 entry blueprint (1~3 tranches)
        wave_buy_txt = str(mem.get("wave_buy_log") or "").strip()
        if not wave_buy_txt:
            wave_buy_txt = f"已買 1 批：第1批({mem.get('opened_date', '')}) 買 {gk['qty']:,} 股 @ {gk['avg_cost_price']} 元"
        alloc_w_orig = mem.get("Allocation_Weight_Pct", "")
        dyn_tr = resolve_dynamic_tranches_from_record(mem)
        pb_label = dyn_tr["execution_playbook_label"]
        pb_code = dyn_tr["execution_playbook"]
        tot_tiers = dyn_tr["total_tiers"]
        tier_blueprint_block = ""
        if any(
            (
                mem.get("Tier1_Entry_Plan"),
                mem.get("Tier2_Entry_Plan"),
                mem.get("Tier3_Entry_Plan"),
                mem.get("Entry_Tranches_Json"),
                alloc_w_orig not in ("", None),
            )
        ):
            w_hdr_parts = [f"劇本：`{pb_label}` (`{pb_code}`, 共 {tot_tiers} 批)"]
            if alloc_w_orig not in ("", None):
                w_hdr_parts.append(f"建倉當時建議配置權重：`{alloc_w_orig}%`")
            w_hdr = "（" + "｜".join(w_hdr_parts) + "）"
            t_parts: list[str] = []
            for tr in dyn_tr["tranches"]:
                p_txt = str(tr.get("plan_text") or "").strip()
                if p_txt:
                    t_parts.append(f"     * 原規劃 {tr['label']}：{p_txt}")
                elif tr.get("limit_price_twd"):
                    t_parts.append(f"     * 原規劃 {tr['label']}：{tr['limit_price_twd']:.2f} 元")
            t_parts.append("     * 出場紀律：觸及 TP1 建議先落袋 50%，剩餘 50% 停損上移至成本保本價防獲利回吐")
            tier_blueprint_block = f"\n   - 🧭 建倉當時作戰藍圖{w_hdr}：\n" + "\n".join(t_parts)

        reselection_line = f"\n   - {reselection['summary_line']}" if reselection else ""

        battle_log_txt = str(mem.get("recent_battle_log") or "").strip()
        battle_log_block = ""
        if battle_log_txt:
            indented_log = "\n     * ".join(ln.strip() for ln in battle_log_txt.splitlines() if ln.strip())
            battle_log_block = (
                "\n   - 📜 近 5 日滾動戰略日記 (`recent_battle_log` — 請先比對前幾日晨報預期與收盤事實是否兌現)：\n"
                f"     * {indented_log}"
            )

        # Assemble deep fundamental, valuation, inventory/DIO, and margin maintenance lines
        deep = (deep_fund_map or {}).get(sno, {})
        tax = deep.get("taxonomy") or {}
        inc = deep.get("income") or {}
        bal = deep.get("balance") or {}
        cf = deep.get("cashflow") or {}
        rev = deep.get("revenue") or {}
        val = deep.get("valuation") or {}
        chip = deep.get("chip") or {}
        p2 = deep.get("phase2_features") or {}
        news_list = deep.get("recent_news") or []
        strat_pkg = deep.get("strategic_tech_pkg") if isinstance(deep.get("strategic_tech_pkg"), Mapping) else {}

        # Sector breadth & disposition risk from tech_map
        t_info = (tech_map or {}).get(sno, {})
        b_pct = t_info.get("sector_breadth_pct")
        b_cnt = t_info.get("sector_member_count", 0)
        sec_pr = t_info.get("sector_return_pr", gk["daily_return_pr"])
        disp_warning = str(t_info.get("disposition_tag") or "").strip()
        breadth_txt = (
            f"｜同細分產業站上17MA廣度=`{b_pct}%` (共{b_cnt}檔)｜同業強弱PR=`PR{sec_pr:.0f}`"
            if b_pct is not None
            else f"｜全市場強弱PR=`PR{gk['daily_return_pr']:.0f}`"
        )

        tax_str = ""
        if tax.get("sector_group") or tax.get("sub_industry"):
            tax_str = (
                f"\n   - 產業定位與族群共振：`{tax.get('sector_group', '')} > {tax.get('sub_industry', '')}`"
                f"（估值屬性：`{tax.get('valuation_regime', '標準估值')}`{breadth_txt}｜同業：{tax.get('peers', '')}）"
            )
        if disp_warning:
            tax_str += f"\n   - ⚠️ 處置與流動性雷達：{disp_warning}"

        # Entry Red/Blue Audit & v7.0 Committee Debate anchors stored in 05_Position_Thesis_Memory
        audit_grade = str(mem.get("Audit_Grade") or "").strip()
        exec_tactic = str(mem.get("Execution_Playbook") or mem.get("Execution_Tactic") or "").strip()
        det_rr = str(mem.get("Deterministic_RR") or "").strip()
        bear_warn = str(mem.get("Bear_Case_Warning") or "").strip()
        inv_trig = str(mem.get("Invalidation_Triggers") or "").strip()
        debate_sum = str(mem.get("Committee_Debate_Summary") or "").strip()
        entry_audit_line = ""
        if any((audit_grade, bear_warn, inv_trig, debate_sum)):
            debate_part = f"｜投委會辯證紀要：{debate_sum}" if debate_sum else ""
            entry_audit_line = (
                f"\n   - 建倉時投委會審計備忘：評級=`{audit_grade or 'N/A'}`｜劇本=`{exec_tactic or 'N/A'}`｜"
                f"初始風報比=`{det_rr or 'N/A'}`｜當初空方警告：{bear_warn or '無'}｜當初設定砍倉觸發：{inv_trig or '無'}{debate_part}"
            )

        deep_lines: list[str] = []
        if inc:
            deep_lines.append(
                f"📊 最新季報 ({inc.get('period')})：單季 EPS=`{inc.get('eps')}` 元｜"
                f"毛利率=`{inc.get('gross_margin_pct')}%` (QoQ `{inc.get('gm_qoq_pp'):+.2f}`pp)｜"
                f"營益率=`{inc.get('operating_margin_pct')}%`"
            )
        if bal:
            inv_v = bal.get("inventory_yi")
            inv_str = f"`{inv_v}` 億元" if inv_v not in ("", None, "N/A") else "`N/A`"
            cl_v = bal.get("contract_liabilities_yi")
            cl_str = f"`{cl_v}` 億元" if cl_v not in ("", None, "N/A") else "`N/A`"
            dio_txt = f"｜DIO=`{bal.get('dio_days')}` 天" if bal.get("dio_days") not in ("", None, "N/A") else ""
            dso_txt = f"｜DSO=`{bal.get('dso_days')}` 天" if bal.get("dso_days") not in ("", None, "N/A") else ""
            deep_lines.append(
                f"📦 營運資金實測（核對失效紅線）：最新存貨={inv_str}｜"
                f"合約負債(在手訂單)={cl_str}{dio_txt}{dso_txt}"
            )
        if cf:
            ocf_v = cf.get("ocf_yi")
            ocf_str = f"`{ocf_v}` 億元" if ocf_v not in ("", None, "N/A") else "`N/A`"
            fcf_v = cf.get("fcf_yi")
            fcf_str = f"`{fcf_v}` 億元" if fcf_v not in ("", None, "N/A") else "`N/A`"
            deep_lines.append(
                f"💵 現金流含金量：最新單季 OCF={ocf_str}｜單季 FCF={fcf_str}"
            )
        if rev and rev.get("rev_ym"):
            mom_v = rev.get("mom_pct")
            yoy_v = rev.get("yoy_pct")
            cum_v = rev.get("cum_yoy_pct")
            mom_str = f"`{mom_v:+.2f}%`" if isinstance(mom_v, (int, float)) else "`N/A`"
            yoy_str = f"`{yoy_v:+.2f}%`" if isinstance(yoy_v, (int, float)) else "`N/A`"
            cum_txt = f"｜累計 YoY=`{cum_v:+.2f}%`" if isinstance(cum_v, (int, float)) else ""
            deep_lines.append(
                f"📈 最新月營收 ({rev.get('rev_ym')})：MoM={mom_str}｜YoY={yoy_str}{cum_txt}"
            )
        if val and any(val.get(k) not in ("", None) for k in ("pe", "pb", "dividend_yield")):
            dy_v = val.get("dividend_yield")
            dy_str = f"{dy_v}%" if dy_v not in ("", None, "N/A") else "N/A"
            deep_lines.append(
                f"⚖️ 估值與殖利率護城河：PE=`{val.get('pe') or 'N/A'}`｜PB=`{val.get('pb') or 'N/A'}`｜"
                f"近一年現金殖利率=`{dy_str}`"
            )
        if p2:
            if p2.get("forward_val_line"):
                deep_lines.append(f"🔮 本業前瞻估值：{p2['forward_val_line']}（隱含前瞻EPS=`{p2.get('implied_forward_eps')}元`）")
            val_anchors_line = _format_morning_valuation_anchors(p2, val, strat_pkg, stock_no=sno)
            if val_anchors_line:
                deep_lines.append(f"🛡️ Python 明算估值錨點（防心算誤差）：{val_anchors_line}")
            if p2.get("margin_trend_line"):
                deep_lines.append(f"🧬 三率獲利品質語意：{p2['margin_trend_line']}")
            if p2.get("rev_momentum_line") or p2.get("qtd_line"):
                deep_lines.append(f"🚀 右側營收動能與本季達成率：{p2.get('rev_momentum_line', '')}｜{p2.get('qtd_line', '')}")
        else:
            val_anchors_line = _format_morning_valuation_anchors(p2, val, strat_pkg, stock_no=sno)
            if val_anchors_line:
                deep_lines.append(f"🛡️ Python 明算估值錨點（防心算誤差）：{val_anchors_line}")

        if chip:
            maint_val = str(chip.get("est_margin_maint_pct") or "N/A")
            maint_str = f"`{maint_val}`" if (maint_val == "N/A" or maint_val.endswith("%")) else f"`{maint_val}%`"
            quad_str = chip.get("chip_quadrant_tag") or "未分類"
            inst5_v = chip.get("three_inst_5d_lots")
            inst5_txt = f"｜三大法人近5日=`{inst5_v}` 張" if inst5_v not in ("", None) else ""
            deep_lines.append(
                f"籌碼與融資維持率：外資近5日=`{chip.get('foreign_5d_lots')}` 張｜"
                f"投信近5日=`{chip.get('trust_5d_lots')}` 張{inst5_txt}｜"
                f"融資近5日增減=`{chip.get('margin_chg_5d_lots')}` 張｜估算融資維持率={maint_str}｜資法人對作標籤=`{quad_str}`"
            )
            if chip.get("tdcc_summary"):
                deep_lines.append(f"🐋 週集保大戶底氣：{chip['tdcc_summary']}")
            if chip.get("daily_margin_eff_tag"):
                deep_lines.append(f"⚡ 日融資 K 棒效率：{chip['daily_margin_eff_tag']}")
            if chip.get("calendar_note"):
                deep_lines.append(f"📅 制度性日曆提醒：{chip['calendar_note']}")

        if news_list:
            deep_lines.append("📰 個股近期新聞與量價反應：\n       - " + "\n       - ".join(news_list))

        deep_block_str = ""
        if deep_lines:
            deep_block_str = "\n   - 最新深度財報、估值護城河與籌碼微結構實測（供穿透審判與核對失效紅線）：\n     * " + "\n     * ".join(deep_lines)

        # SASD v6.2.3: Assemble 5-day daily trajectory table & lower support locators from `strategic_tech_pkg`
        strat_block_str = ""
        if strat_pkg:
            s_parts: list[str] = []
            rs_info = strat_pkg.get("rs_beta") if isinstance(strat_pkg.get("rs_beta"), Mapping) else {}
            if rs_info and rs_info.get("summary"):
                s_parts.append(f"⚖️ 相對大盤強弱度 (RS / 60日Beta)：{rs_info['summary']}")
            low_nodes = strat_pkg.get("lower_support_nodes") or []
            if low_nodes:
                s_parts.append(
                    f"🎯 60日分價量密集區與下檔支撐：全區 POC=`{strat_pkg.get('poc_60d')}` 元"
                    f"（70% 密集區 `{strat_pkg.get('val_60d')}~{strat_pkg.get('vah_60d')}` 元）｜"
                    + "；".join(str(n) for n in low_nodes)
                )
            bull_bars = strat_pkg.get("key_bullish_bars") or []
            if bull_bars:
                s_parts.append("🔥 近60日關鍵爆量紅K／長下影鐵板防守低點：" + "；".join(str(b) for b in bull_bars[:2]))
            t_vwap20 = _to_float(strat_pkg.get("trust_vwap_20d"), 0.0)
            t_vwap60 = _to_float(strat_pkg.get("trust_vwap_60d"), 0.0)
            f_vwap20 = _to_float(strat_pkg.get("foreign_vwap_20d"), 0.0)
            f_vwap60 = _to_float(strat_pkg.get("foreign_vwap_60d"), 0.0)
            top_inst = strat_pkg.get("top_inst_days") or []
            s_parts.append(
                f"🏦 法人買超持倉成本錨點 (VWAP)：投信 20日=`{f'{t_vwap20:.2f}元' if t_vwap20 > 0 else '無買超'}` / "
                f"60日=`{f'{t_vwap60:.2f}元' if t_vwap60 > 0 else '無買超'}` ｜ "
                f"外資 20日=`{f'{f_vwap20:.2f}元' if f_vwap20 > 0 else '無買超'}` / "
                f"60日=`{f'{f_vwap60:.2f}元' if f_vwap60 > 0 else '無買超'}`"
                + (f"｜法人大買日區間：{'；'.join(str(x) for x in top_inst[:2])}" if top_inst else "")
            )
            if strat_pkg.get("tier1_default"):
                s_parts.append(
                    f"🧭 今日最新動態三階低接支撐參考：第1批 {strat_pkg.get('tier1_default')} ｜ "
                    f"第2批 {strat_pkg.get('tier2_default')} ｜ 第3批 {strat_pkg.get('tier3_default')}"
                )
            if s_parts:
                strat_block_str += "\n   - 🎯 最新下檔大量支撐定位器（供分批低接加碼與左側防守對位）：\n     * " + "\n     * ".join(s_parts)
            tbl_5d = str(strat_pkg.get("daily_table_markdown") or "").strip()
            if tbl_5d:
                strat_block_str += (
                    "\n   - 📊 近 5 個交易日「價、量、五線歷史均線、KD/RSI/MACD、外資與投信、融資」逐日對齊軌跡表：\n\n"
                    + tbl_5d
                )

        weight_hint = "（輕倉具加碼彈性）" if gk["weight_pct"] < 10.0 else ("（重倉需控管風險）" if gk["weight_pct"] >= 25.0 else "")

        w_meta = wave_meta_by_sno.get(sno) or {}
        realized_line = ""
        if w_meta.get("wave_realized_log"):
            realized_line = f"\n   - 💰 本波段已實現戰果與淨成本安全墊 (`wave_realized_log`)：{w_meta['wave_realized_log']}"

        ladder_anchors: list[tuple[str, float]] = [
            ("初始TP2", _to_float(mem.get("initial_tp2"), 0.0)),
            ("初始TP1", _to_float(mem.get("initial_tp1"), 0.0)),
            ("今日漲停", gk["limit_up_price"]),
            ("券商買入均價", gk["avg_cost_price"]),
            ("波段淨損益兩平價", _to_float(w_meta.get("wave_net_breakeven_price"), 0.0)),
            ("昨收", gk["current_price"]),
            ("右側棘輪防線", gk["ratchet_stop_floor"]),
            ("初始停損SL", _to_float(mem.get("initial_sl"), 0.0)),
            ("左側結構防線", gk["left_side_structural_floor"]),
            ("今日跌停", gk["limit_down_price"]),
        ]
        if not gk["tech_missing"]:
            ladder_anchors.extend(
                [
                    ("17MA", gk["ma17"]),
                    ("45MA", gk["ma45"]),
                    ("117MA", gk["ma117"]),
                    ("189MA", gk["ma189"]),
                    ("60日POC", gk["vol_poc_60d"]),
                    ("投信60dVWAP", _to_float(strat_pkg.get("trust_vwap_60d"), 0.0)),
                    ("外資60dVWAP", _to_float(strat_pkg.get("foreign_vwap_60d"), 0.0)),
                ]
            )
        price_ladder_str = build_sorted_price_ladder(ladder_anchors)
        ladder_line = (
            f"\n   - 🪜 今日關鍵價位階梯（由高至低排序｜漲停 `{gk['limit_up_price']}` / 跌停 `{gk['limit_down_price']}`）：{price_ladder_str}"
            if price_ladder_str
            else ""
        )

        if gk["tech_missing"]:
            tech_line = (
                f"   - 最新技術與微結構快取：⚠️ 技術面日線快取缺失（嚴禁自行腦補均線支撐價；僅以昨收 `{gk['current_price']}`、"
                f"漲跌停 `{gk['limit_up_price']}/{gk['limit_down_price']}` 與原建倉錨點為準）｜ 財報結論：{fund_line}"
            )
        else:
            tech_line = (
                f"   - 最新技術與微結構快取：17MA=`{gk['ma17']}` (乖離 `{gk['bias_ma17_pct']:+.1f}%`) / 45MA=`{gk['ma45']}` / "
                f"117MA=`{gk['ma117']}` / 189MA=`{gk['ma189']}` (乖離 `{gk['bias_ma189_pct']:+.1f}%`) ｜ "
                f"RSI(14)=`{gk['rsi_14']}` ｜ 昨高=`{gk['prev_high']}` / 昨低=`{gk['prev_low']}` ｜ "
                f"ATR(14)=`{gk['atr14']}` ｜ 60日大量POC=`{gk['vol_poc_60d']}` ｜ 財報結論：{fund_line}"
            )

        dossier_blocks.append(
            f"### {idx}. `{sno} {mem.get('stock_name', '')}`（position_id: `{pid}`｜狀態：`{mem.get('status')}`）\n"
            f"   - 系統狀態觀測旗標：{flag_str}\n"
            f"   - 持倉成本與部位：現有 `{gk['qty']:,}` 股（峰值 `{mem.get('peak_qty')}` 股）｜"
            f"買入均價 `{gk['avg_cost_price']}` 元｜昨收 `{gk['current_price']}` 元（今日漲停 `{gk['limit_up_price']}` / 跌停 `{gk['limit_down_price']}`）｜"
            f"未實現 `{gk['unrealized_pnl']:+,}` 元 (`{gk['return_pct']:+.2f}%`)｜**佔總持倉權重 `{gk['weight_pct']:.1f}%`{weight_hint}**\n"
            f"   - 📦 本波段實際買進批次明細 (`wave_buy_log`)：{wave_buy_txt}"
            f"{realized_line}"
            f"{ladder_line}"
            f"{tier_blueprint_block}"
            f"{reselection_line}"
            f"{battle_log_block}"
            f"{tax_str}\n"
            f"   - 釘死建倉錨點（來源 `{mem.get('entry_source')}` {mem.get('source_scan_date')} #{mem.get('source_rank')}｜{mem.get('tactical_type')}）：\n"
            f"     * 初始 TP1：`{mem.get('initial_tp1')}` 元（距離 `{gk['dist_tp1_pct']:+.2f}%`）｜"
            f"初始 TP2：`{mem.get('initial_tp2')}` 元（距離 `{gk['dist_tp2_pct']:+.2f}%`）\n"
            f"     * 初始停損 SL：`{mem.get('initial_sl')}` 元 ｜ **目前右側棘輪防守參考 (`ratchet_stop_floor`)：`{gk['ratchet_stop_floor']}` 元** ｜ "
            f"**左側結構支撐參考 (`left_side_structural_floor`)：`{gk['left_side_structural_floor']}` 元** ｜ "
            f"**反彈第一反壓/調節參考 (`rebound_resistance_target`)：`{gk['rebound_resistance_target']}` 元**\n"
            f"     * 達標減碼紀律參考：強勢豁免全過 (4/4) 建議先鎖利 1/3、否則啟動 50%~100% 鎖利（無須代算零股股數，由投資人自決）\n"
            f"     * 🛡️ 防賣飛強勢動能檢核：{gk['anti_early_exit_profile']['summary_hint']}\n"
            f"   - 當時買進劇本：{mem.get('entry_thesis')}\n"
            f"   - 當時設定失效紅線：{mem.get('invalidation_rule')}"
            f"{entry_audit_line}\n"
            f"{tech_line}"
            f"{deep_block_str}"
            f"{strat_block_str}"
            f"{note_line}"
        )

    resolved_picks_block = (
        fresh_top_picks_block.strip()
        if fresh_top_picks_block and fresh_top_picks_block.strip()
        else "- 暫無昨晚最新 AI 嚴選清單快取（以既有部位控管為主）。"
    )

    regime_summary_block = str(market_regime.get("summary") or market_regime.get("light") or "🟡黃燈")
    trend_txt = str(
        market_regime.get("daily_trend_block_10d")
        or market_regime.get("daily_trend_block_5d")
        or ""
    ).strip()
    if trend_txt and trend_txt not in regime_summary_block:
        regime_summary_block = f"{regime_summary_block}\n\n{trend_txt}"

    # Build explicit account capital structure summary (prevents AI from mistaking untracked holdings for idle cash!)
    tracked_snos_set = {clean_leading_zero_code(m.get("stock_no", "")) for m in active_memories} - {""}
    total_stock_mv = sum(_to_float(h.get("market_value"), 0.0) for h in agg_holdings.values())
    tracked_stock_mv = sum(
        _to_float(h.get("market_value"), 0.0)
        for sno_k, h in agg_holdings.items()
        if sno_k in tracked_snos_set
    )
    untracked_stock_mv = max(0.0, total_stock_mv - tracked_stock_mv)
    untracked_count = sum(1 for sno_k in agg_holdings if sno_k not in tracked_snos_set)
    tracked_mv_pct = (tracked_stock_mv / total_stock_mv * 100.0) if total_stock_mv > 0 else 0.0
    untracked_mv_pct = (untracked_stock_mv / total_stock_mv * 100.0) if total_stock_mv > 0 else 0.0

    cash_twd = (available_cash_info or {}).get("cash_twd")
    cash_source = str((available_cash_info or {}).get("source") or "UNAVAILABLE")
    capital_lines: list[str] = [
        "#### 💰 帳戶真實資金與股票部位結構（必讀，嚴禁誤判現金水位）",
        f"- **總股票庫存市值**：`NT$ {int(round(total_stock_mv)):,}` 元（共 `{len(agg_holdings)}` 檔）",
        f"  * 🎯 波段記憶追蹤池：`{len(active_memories)}` 檔，市值 `NT$ {int(round(tracked_stock_mv)):,}` 元（佔總股票市值 **`{tracked_mv_pct:.1f}%`**）",
        f"  * 📦 長投／其他未追蹤股票庫存：`{untracked_count}` 檔，市值 `NT$ {int(round(untracked_stock_mv)):,}` 元（佔總股票市值 **`{untracked_mv_pct:.1f}%`**）",
    ]
    if isinstance(cash_twd, (int, float)) and cash_twd >= 0:
        cash_int = int(round(cash_twd))
        total_assets = total_stock_mv + cash_int
        stock_asset_pct = (total_stock_mv / total_assets * 100.0) if total_assets > 0 else 0.0
        cash_asset_pct = (cash_int / total_assets * 100.0) if total_assets > 0 else 0.0
        src_label = "台新 API 實時查詢" if cash_source.startswith("SDK_") else "使用者手動設定可用現金"
        capital_lines.append(
            f"- **💵 手頭可用現金餘額**：**`NT$ {cash_int:,}` 元**（來源：{src_label}）｜"
            f"總資產（股票＋現金）`NT$ {int(round(total_assets)):,}` 元｜"
            f"**真實股票總水位 `{stock_asset_pct:.1f}%` ／ 可用現金水位 `{cash_asset_pct:.1f}%`**"
        )
        capital_lines.append(
            "- ⚠️ **資金紀律聲明**：下方各檔持股之「佔總持倉權重」係佔【總股票庫存市值】之比例，其餘為長投／自主持股（非現金）；"
            "評估加碼、開新倉或換股時，請嚴格以實際「手頭可用現金餘額」與「真實股票總水位」做資金調度！"
        )
    else:
        capital_lines.append(
            "- **💵 手頭可用現金餘額**：`系統未取得銀行交割戶餘額`（台新帳戶非分戶帳或未設定手動可用現金）"
        )
        capital_lines.append(
            "- ⚠️ **嚴格防幻覺聲明**：下方各檔持股之「佔總持倉權重」係佔【總股票庫存市值】之比例，其餘 "
            f"`{untracked_mv_pct:.1f}%` 為**長投／其他股票庫存，絕非閒置現金**！嚴禁自行減法推論投資人手握大量閒置現金！"
        )

    capital_lines.append(
        f"  * ⚔️ **AI 波段戰略池母數（已隔離 {untracked_count} 檔長投/0050）**：波段追蹤持倉 `NT$ {int(round(tracked_stock_mv)):,}`"
        + (
            f" ＋ 可用現金 `NT$ {int(round(cash_twd)):,}` ＝ **`NT$ {int(round(tracked_stock_mv + cash_twd)):,}`**"
            if isinstance(cash_twd, (int, float)) and cash_twd >= 0
            else "（可用現金未連線，配資僅能以波段池 % 表示，嚴禁推算張數）"
        )
    )

    latest_tw_dt = _resolve_latest_tw_trade_date(eval_date, tech_map=tech_map, market_regime=market_regime)
    holiday_notice = _build_us_holiday_notice(macro_context, latest_tw_dt)
    macro_block_full = str(macro_context.get("prompt_block") or "無國際盤快取")
    if holiday_notice and holiday_notice not in macro_block_full:
        macro_block_full = f"{holiday_notice}\n{macro_block_full}"

    tracked_dossier_text = (
        "\n\n".join(dossier_blocks)
        if dossier_blocks
        else "- （今日空手，無波段追蹤持股；請全力專注上方二之二「昨夜 AI 嚴選新星盤前隔夜終審與跨池配倉」！）"
    )

    strategy_prompt = TAISHIN_MORNING_STRATEGY_PROMPT.format(
        market_regime_summary=regime_summary_block,
        macro_context_block=macro_block_full,
        fresh_top_picks_block=resolved_picks_block,
        portfolio_capital_summary="\n".join(capital_lines),
        tracked_holdings_dossier=tracked_dossier_text,
    )

    if dump_prompt_only:
        daily_out = Path(reports_dir or (os.getenv("FINMIND_REPORTS_DIR") or "finmind_reports")) / "daily"
        daily_out.mkdir(parents=True, exist_ok=True)
        preview_path = (daily_out / f"{eval_date.isoformat()}_preview_morning_prompt.md").resolve()
        preview_path.write_text(strategy_prompt, encoding="utf-8")
        if strategy_out is not None:
            strategy_out["dump_prompt_path"] = str(preview_path)
            strategy_out["prompt_chars"] = len(strategy_prompt)
        print(f"[dump-prompt] ✅ 已產出 0-Token 全真預覽 Prompt：{preview_path}（共 {len(strategy_prompt)} 字，未呼叫任何 Vertex AI）")
        return [dict(m) for m in active_memories], {}, "", "DUMP_PROMPT_ONLY"

    ts_tag = datetime.now(TAIPEI_TIMEZONE).strftime("%Y%m%d_%H%M%S")
    resolved_use_batch = _resolve_morning_brief_use_batch(use_vertex_batch)
    poll_secs = get_vertex_batch_poll_seconds(batch_poll_interval)
    s1_timeout = _resolve_morning_brief_batch_timeout(batch_timeout_seconds)
    s1_custom_id = f"MORNING_BRIEF_{ts_tag}_S1"

    stage1_resp: Any = None
    stage1_call_mode = "ONLINE_VERTEX"
    if resolved_use_batch:
        stage1_batch_model = get_vertex_batch_stage2_model()
        try:
            s1_batch_res = await run_vertex_batch_requests(
                {s1_custom_id: strategy_prompt},
                model=stage1_batch_model,
                job_prefix=f"morning_brief_s1_{eval_date.isoformat()}",
                poll_interval_seconds=poll_secs,
                tag="taishin_morning_strategy_batch",
                task_type="MORNING_BRIEF_STRATEGY",
                stock_ids={s1_custom_id: "PORTFOLIO"},
                timeout_seconds=s1_timeout,
            )
            candidate_s1 = s1_batch_res.get(s1_custom_id)
            if candidate_s1 is not None and (getattr(candidate_s1, "text", "") or "").strip():
                stage1_resp = candidate_s1
                stage1_call_mode = "VERTEX_BATCH"
            else:
                logger.warning(
                    "Morning brief Stage 1 Vertex Batch returned empty result for %s; falling back to Online Vertex AI.",
                    s1_custom_id,
                )
                print("[morning-brief] ⚠ Stage 1 Vertex Batch 未回傳有效內容，自動降級改走 Online Vertex AI...")
        except Exception as s1_batch_err:  # noqa: BLE001
            logger.warning(
                "Morning brief Stage 1 Vertex Batch failed (%s); falling back to Online Vertex AI.",
                s1_batch_err,
            )
            print(f"[morning-brief] ⚠ Stage 1 Vertex Batch 失敗/逾時 ({s1_batch_err})，自動降級改走 Online Vertex AI...")

    if stage1_resp is None:
        stage1_model = get_vertex_stage2_model()
        stage1_resp = await ask_vertex_ai_with_meta(
            strategy_prompt,
            model=stage1_model,
            tag="taishin_morning_strategy",
            task_type="MORNING_BRIEF_STRATEGY",
            stock_id="PORTFOLIO",
            custom_id=s1_custom_id,
            blocking_bq_log=True,
        )
        stage1_call_mode = "ONLINE_VERTEX"
    strategy_markdown = (stage1_resp.text or "").strip()
    # 防呆清洗：若模型誤將整篇純 Markdown 戰略書包在 ```json 或 ```markdown 程式碼區塊內，自動剝離外殼（保留合法 JSON 向下相容）
    if strategy_markdown.startswith("```") and strategy_markdown.endswith("```"):
        _fence_m = re.match(r"^```(?:json|markdown|md)?\s*\n(.*?)\n```\s*$", strategy_markdown, flags=re.DOTALL | re.IGNORECASE)
        if _fence_m:
            _inner = _fence_m.group(1).strip()
            if not (_inner.startswith("{") and _inner.endswith("}")):
                strategy_markdown = _inner

    # Persist Stage 1 full strategic Markdown locally when reports_dir is available
    if strategy_markdown and reports_dir is not None:
        try:
            daily_out = Path(reports_dir) / "daily"
            daily_out.mkdir(parents=True, exist_ok=True)
            (daily_out / f"{eval_date.isoformat()}_morning_strategy.md").write_text(
                strategy_markdown, encoding="utf-8"
            )
        except Exception as save_err:  # noqa: BLE001
            logger.debug("Failed to save morning strategy markdown: %s", save_err)

    unheld_fresh = [p for p in valid_picks if not p.get("already_held")]

    def _is_extract_ok(p_dict: Mapping[str, Any]) -> bool:
        pos_ok = bool(p_dict.get("positions")) if active_memories else True
        picks_ok = bool(p_dict.get("pick_verdicts")) if unheld_fresh else True
        return pos_ok and picks_ok

    # Check if Stage 1 already returned legacy single-shot JSON (e.g. backward-compatible unit test mocks)
    direct_parsed = parse_morning_battle_ai_response(strategy_markdown)
    stage2_model_ver = ""
    stage2_call_mode = ""
    if _is_extract_ok(direct_parsed) and (direct_parsed.get("positions") or direct_parsed.get("pick_verdicts")):
        parsed = direct_parsed
        stage2_call_mode = "DIRECT_STAGE1"
    else:
        # Stage 2 (`AI_MODEL_BASE` free-tier + Native `response_schema`, fallback `AI_MODEL_MID` Vertex Batch -> Online)
        extract_prompt = TAISHIN_MORNING_EXTRACT_PROMPT.format(
            expected_fresh_picks_list="\n".join(expected_fresh_picks_lines) if expected_fresh_picks_lines else "（無）",
            expected_positions_list="\n".join(expected_positions_lines) if expected_positions_lines else "（無）",
            strategy_markdown=strategy_markdown,
        )
        extract_schema = _get_morning_brief_extract_schema()
        s2_custom_id = f"MORNING_BRIEF_{ts_tag}_S2"
        parsed = {"morning_battle_headline": "", "portfolio_exposure_directive": "", "pick_verdicts": [], "positions": []}
        used_free_extract = False
        if (os.getenv("GEMINI_API_KEY") or "").strip():
            try:
                free_resp = await asyncio.to_thread(
                    call_google_ai_structured,
                    extract_prompt,
                    response_schema=extract_schema,
                    model=get_gemini_model(),
                    temperature=0.0,
                    tag="taishin_morning_extract",
                    task_type="MORNING_BRIEF_EXTRACT",
                    stock_id="PORTFOLIO",
                    custom_id=s2_custom_id,
                    blocking_bq_log=True,
                    thinking_budget=0,
                    log_prompts=True,
                )
                free_parsed = parse_morning_battle_ai_response(free_resp.text)
                if _is_extract_ok(free_parsed):
                    stage2_model_ver = free_resp.model_version
                    stage2_call_mode = "FREE_GOOGLE_AI"
                    parsed = free_parsed
                    used_free_extract = True
                else:
                    if free_parsed.get("positions") or free_parsed.get("pick_verdicts"):
                        parsed = free_parsed
                    logger.warning("Morning brief Stage 2 free-tier extraction incomplete; falling back to Vertex AI.")
            except Exception as free_err:  # noqa: BLE001
                logger.warning("Morning brief Stage 2 free-tier extraction failed (%s); falling back to Vertex AI.", free_err)

        if not used_free_extract:
            used_s2_batch = False
            if resolved_use_batch:
                s2_batch_model = get_vertex_batch_stage1_model()
                s2_timeout = min(s1_timeout, DEFAULT_MORNING_BRIEF_EXTRACT_BATCH_TIMEOUT_SECONDS)
                try:
                    s2_batch_res = await run_vertex_batch_requests(
                        {s2_custom_id: extract_prompt},
                        model=s2_batch_model,
                        job_prefix=f"morning_brief_s2_{eval_date.isoformat()}",
                        poll_interval_seconds=poll_secs,
                        temperature=0.0,
                        thinking_level="LOW",
                        response_schema=extract_schema,
                        tag="taishin_morning_extract_batch",
                        task_type="MORNING_BRIEF_EXTRACT",
                        stock_ids={s2_custom_id: "PORTFOLIO"},
                        timeout_seconds=s2_timeout,
                    )
                    candidate_s2 = s2_batch_res.get(s2_custom_id)
                    if candidate_s2 is not None and (getattr(candidate_s2, "text", "") or "").strip():
                        batch_parsed = parse_morning_battle_ai_response(candidate_s2.text)
                        if _is_extract_ok(batch_parsed):
                            stage2_model_ver = candidate_s2.model_version
                            stage2_call_mode = "VERTEX_BATCH"
                            parsed = batch_parsed
                            used_s2_batch = True
                        else:
                            if batch_parsed.get("positions") or batch_parsed.get("pick_verdicts"):
                                parsed = batch_parsed
                            logger.warning(
                                "Morning brief Stage 2 Vertex Batch incomplete; falling back to Online Vertex AI."
                            )
                    else:
                        logger.warning(
                            "Morning brief Stage 2 Vertex Batch returned empty result for %s; falling back to Online Vertex AI.",
                            s2_custom_id,
                        )
                except Exception as s2_batch_err:  # noqa: BLE001
                    logger.warning(
                        "Morning brief Stage 2 Vertex Batch failed (%s); falling back to Online Vertex AI.",
                        s2_batch_err,
                    )
                    print(f"[morning-brief] ⚠ Stage 2 Vertex Batch 失敗/逾時 ({s2_batch_err})，自動降級改走 Online Vertex AI...")

            if not used_s2_batch:
                extract_model = get_stage1_model()
                try:
                    stage2_resp = await ask_vertex_ai_with_meta(
                        extract_prompt,
                        model=extract_model,
                        tag="taishin_morning_extract",
                        task_type="MORNING_BRIEF_EXTRACT",
                        stock_id="PORTFOLIO",
                        custom_id=s2_custom_id,
                        response_schema=extract_schema,
                        temperature=0.0,
                        thinking_level="LOW",
                        blocking_bq_log=True,
                    )
                    stage2_model_ver = stage2_resp.model_version
                    stage2_call_mode = "ONLINE_VERTEX"
                    s2_online_parsed = parse_morning_battle_ai_response(stage2_resp.text)
                    if s2_online_parsed.get("positions") or s2_online_parsed.get("pick_verdicts") or s2_online_parsed.get("morning_battle_headline"):
                        parsed = s2_online_parsed
                except Exception as s2_err:  # noqa: BLE001
                    logger.warning("Morning brief Stage 2 structured extraction failed; falling back to gatekeeper/failsafe rules: %s", s2_err)

    guarded_pick_verdicts = normalize_and_guard_pick_verdicts(
        valid_picks,
        parsed.get("pick_verdicts") or [],
        macro_context=macro_context,
    )
    cash_twd = (available_cash_info or {}).get("cash_twd")
    current_swing_pct: float | None = None
    if isinstance(cash_twd, (int, float)) and not isinstance(cash_twd, bool) and cash_twd >= 0:
        tracked_snos = {clean_leading_zero_code(m.get("stock_no") or "") for m in active_memories}
        tracked_mv = sum(
            _to_float((agg_holdings.get(sno) or {}).get("market_value"), 0.0) for sno in tracked_snos if sno
        )
        pool_twd = tracked_mv + float(cash_twd)
        current_swing_pct = (tracked_mv / pool_twd * 100.0) if pool_twd > 0 else 0.0
    guarded_pick_verdicts = enforce_cross_pool_exposure_caps(
        guarded_pick_verdicts,
        valid_picks,
        market_regime=market_regime,
        current_swing_pct=current_swing_pct,
    )
    portfolio_exposure_directive = str(parsed.get("portfolio_exposure_directive") or "").strip()

    if strategy_out is not None:
        strategy_out["markdown"] = strategy_markdown
        strategy_out["stage1_model"] = stage1_resp.model_version
        strategy_out["stage1_call_mode"] = stage1_call_mode
        strategy_out["stage2_model"] = stage2_model_ver
        strategy_out["stage2_call_mode"] = stage2_call_mode
        strategy_out["pick_verdicts"] = guarded_pick_verdicts
        strategy_out["portfolio_exposure_directive"] = portfolio_exposure_directive
        strategy_out["stale_picks"] = list(stale_picks or [])

    by_pid: dict[str, dict[str, Any]] = {}
    by_sno: dict[str, dict[str, Any]] = {}
    for item in parsed.get("positions") or []:
        if item.get("position_id"):
            by_pid[item["position_id"]] = item
        if item.get("stock_no"):
            by_sno[item["stock_no"]] = item

    decisions_by_sno: dict[str, dict[str, Any]] = {}
    enriched_memories: list[dict[str, Any]] = []
    now_iso = _now_iso_in_taipei()

    left_side_tags = {"🎯 逢低加碼", "🛡️ 破線轉價值防守"}

    for mem in active_memories:
        m = dict(mem)
        sno = clean_leading_zero_code(m.get("stock_no", ""))
        pid = str(m.get("position_id", f"{m.get('opened_date')}_{sno}"))
        gk = gatekeeper_by_pid[pid]
        w_meta = wave_meta_by_sno.get(sno) or {}
        floor = gk["ratchet_stop_floor"]
        left_floor = gk["left_side_structural_floor"]
        cur_px = gk["current_price"]
        matched_ai = by_pid.get(pid) or by_sno.get(sno)

        if matched_ai:
            tag = normalize_ai_action_tag(matched_ai.get("ai_action_tag"))
            thesis_intact = bool(matched_ai.get("thesis_intact", True))
            # Guardrail: if already took TP1 partial profit (and not reloaded), do not repeat "分批停利" unless TP2 reached
            if m.get("status") == "TP1_PARTIAL_TAKEN" and tag == "💰 分批停利":
                tag = "🏆 達標收割" if gk["tp2_reached"] else "🟢 順勢續抱"

            rec_stop = _to_float(matched_ai.get("recommended_trailing_stop"), 0.0)

            # Dual-Track Stop Anchoring:
            if gk["stop_breached"] and thesis_intact and tag in left_side_tags:
                if cur_px > 0 and (cur_px * 0.85) <= rec_stop <= (cur_px * 0.998):
                    final_stop = round(rec_stop, 2)
                else:
                    final_stop = left_floor if left_floor > 0 else floor
            else:
                if rec_stop < floor:
                    final_stop = floor
                elif cur_px > 0 and rec_stop >= cur_px and not gk["stop_breached"]:
                    final_stop = floor
                else:
                    final_stop = round(rec_stop, 2)

            order_inst = matched_ai.get("order_instruction") or ""
            rationale = matched_ai.get("pm_rationale") or ""
            intraday_pb = matched_ai.get("intraday_playbook") or {}
            cap_verdict = matched_ai.get("capital_efficiency_verdict") or ""
            tp_upgrade = matched_ai.get("tp_upgrade_proposal") or ""
            next_digest = matched_ai.get("next_day_memory_digest") or ""
            anti_mode = matched_ai.get("anti_early_exit_mode") or gk["anti_early_exit_profile"]["mode"]
            red_flag_warn = matched_ai.get("red_flag_warning") or (
                "；".join(gk["anti_early_exit_profile"]["red_flags"])
                if gk["anti_early_exit_profile"]["red_flags"]
                else ""
            )
            combined_summary = f"{order_inst}｜{rationale}".strip("｜")
        else:
            if gk["stop_breached"]:
                tag = "🚨 觸及停損"
                order_inst = f"現價跌破防守線 {floor} 元，建議嚴格執行停損出場。"
            elif gk["tp2_reached"]:
                tag = "🏆 達標收割"
                order_inst = f"達成原定第二目標價 TP2 ({m.get('initial_tp2')} 元)，建議獲利收割。"
            elif gk["tp1_reached"] and m.get("status") in ("OPEN", "RELOADED_AFTER_TRIM"):
                tag = "💰 分批停利"
                anti_prof = gk["anti_early_exit_profile"]
                order_inst = (
                    gk["trim_plan"]["one_third_hint"]
                    if anti_prof.get("mode") == "STRONG_ONE_THIRD"
                    else gk["trim_plan"]["instruction_hint"]
                )
            else:
                tag = "🟢 順勢續抱"
                order_inst = f"劇本完好續抱，嚴守棘輪防守價 {floor} 元。"
            final_stop = floor
            rationale = "依建倉原定目標與棘輪防線規則執行。"
            intraday_pb = {}
            cap_verdict = ""
            tp_upgrade = ""
            next_digest = ""
            anti_mode = gk["anti_early_exit_profile"]["mode"]
            red_flag_warn = "；".join(gk["anti_early_exit_profile"]["red_flags"]) if gk["anti_early_exit_profile"]["red_flags"] else ""
            combined_summary = f"{order_inst}｜{rationale}"

        m["trailing_stop"] = final_stop
        m["last_eval_date"] = eval_date.isoformat()
        m["last_ai_action"] = tag
        m["last_ai_summary"] = combined_summary[:220]
        if next_digest:
            morning_entry_line = f"[{eval_date.isoformat()} 盤前晨報] {tag}（防守價 {final_stop:.2f}）｜{next_digest}"
        else:
            morning_entry_line = (
                f"[{eval_date.isoformat()} 盤前晨報] {tag}（防守價 {final_stop:.2f}）"
                f"｜指令：{order_inst[:95]}｜檢核：{rationale[:110]}"
            )
        m["recent_battle_log"] = _upsert_battle_log_entries(
            m.get("recent_battle_log"),
            [morning_entry_line],
            opened_date=str(m.get("opened_date") or ""),
        )
        m["updated_at"] = now_iso
        enriched_memories.append(m)

        decisions_by_sno[sno] = {
            "ai_action_tag": tag,
            "trailing_stop": final_stop,
            "order_instruction": order_inst,
            "pm_rationale": rationale,
            "intraday_playbook": intraday_pb,
            "capital_efficiency_verdict": cap_verdict,
            "tp_upgrade_proposal": tp_upgrade,
            "next_day_memory_digest": next_digest,
            "anti_early_exit_mode": anti_mode,
            "red_flag_warning": red_flag_warn,
            "wave_realized_log": w_meta.get("wave_realized_log", ""),
            "wave_net_breakeven_price": w_meta.get("wave_net_breakeven_price", 0.0),
            "limit_up_price": gk["limit_up_price"],
            "limit_down_price": gk["limit_down_price"],
            "gatekeeper": gk,
            "reselection": reselection_by_sno.get(sno),
        }

    headline = parsed.get("morning_battle_headline") or "已完成建倉劇本、棘輪防線與隔夜國際盤交叉檢核。"
    return enriched_memories, decisions_by_sno, headline, stage1_resp.model_version


def format_morning_brief_discord_report(
    *,
    as_of: date,
    holdings_rows: list[dict[str, Any]],
    memory_rows: list[dict[str, Any]],
    decisions_by_sno: Mapping[str, Mapping[str, Any]],
    market_regime: Mapping[str, Any],
    macro_context: Mapping[str, Any],
    battle_headline: str,
    model_version: str,
    preopen_gate: Mapping[str, Any] | None = None,
    fresh_top_picks_block: str = "",
    pick_verdicts: Mapping[str, Mapping[str, Any]] | None = None,
    portfolio_exposure_directive: str = "",
    morning_mode: str = "",
    stale_picks: Sequence[Mapping[str, Any]] = (),
) -> list[str]:
    """Format Pre-Market Battle Plan report for Discord (unified 4-state brief)."""
    lines: list[str] = []
    tw_light = str(market_regime.get("light") or "🟡黃燈")
    macro_tone = str(macro_context.get("risk_tone") or "🟡 國際中性震盪")
    lines.append(f"☀️ 【台新證券 盤前開盤作戰晨報】({as_of.isoformat()})")
    if model_version:
        mode_labels_tw = {
            "UNIFIED": "持股＋新星聯審",
            "HOLDINGS_ONLY": "持股專審",
            "EMPTY_PREOPEN_REVIEW": "新星盤前覆核",
            "ZERO_TOKEN_WATCH": "空手觀望",
        }
        mode_zh = mode_labels_tw.get(morning_mode, "")
        mode_tag = f"（{mode_zh}）" if mode_zh else ""
        lines.append(f"🤖 決策模型：{model_version}{mode_tag} ｜ 🚦 台股：{tw_light} ｜ 🌍 國際：{macro_tone}")
    else:
        lines.append(f"🚦 台股環境：{tw_light} ｜ 🌍 國際環境：{macro_tone}（無波段股且無昨夜新星，純規則觀望模式）")

    # 1. Global macro compact snapshot
    compact_macro = str(macro_context.get("compact_line") or "").strip()
    if compact_macro:
        lines.append(f"🌎 隔夜美股與匯率：{compact_macro}")
    headlines = macro_context.get("headlines") or []
    if headlines:
        top_news = "；".join(h.get("title", "") for h in headlines[:2] if h.get("title"))
        if top_news:
            lines.append(f"📰 國際要聞：{top_news}")
    if isinstance(preopen_gate, Mapping) and preopen_gate.get("triggered"):
        gate_reasons = "；".join(str(r) for r in (preopen_gate.get("reasons") or []) if str(r).strip())
        lines.append(
            f"🚨 **【盤前隔夜美股警報】**：{gate_reasons}（高 Beta 科技股依分流閘門自動降檔，低 Beta 防禦股由盤前 AI 獨立裁決）"
        )
    if portfolio_exposure_directive:
        lines.append(f"💰 **波段總曝險令**：{portfolio_exposure_directive}")
    if battle_headline:
        lines.append(f"🧭 晨會總評：{battle_headline}")

    lines.append("─" * 28)

    agg = _aggregate_holdings_by_stock(holdings_rows)
    active_memories = [
        m for m in memory_rows if str(m.get("status", "")).upper() in ACTIVE_POSITION_STATUSES
    ]
    tracked_snos = {clean_leading_zero_code(m.get("stock_no", "")) for m in active_memories}

    # 3. Tracked Position Memory Battle Cards
    if active_memories:
        lines.append("")
        lines.append(f"🎯 **【嚴選波段記憶追蹤 — 09:00 開盤作戰指令】（共 {len(active_memories)} 檔）**")
        for mem in active_memories:
            sno = clean_leading_zero_code(mem.get("stock_no", ""))
            hold = agg.get(sno, {})
            dec = decisions_by_sno.get(sno, {})
            gk = dec.get("gatekeeper") or build_tracked_position_gatekeeper_signals(mem, hold)
            tag = dec.get("ai_action_tag") or mem.get("last_ai_action") or "🟢 順勢續抱"
            war_link = f" ｜ [戰情室]({mem['war_room_url']})" if mem.get("war_room_url") else ""
            st_str = str(mem.get("status") or "").upper()
            stage_badge = (
                "已賣半鎖利"
                if st_str == "TP1_PARTIAL_TAKEN"
                else ("減碼後已回補" if st_str == "RELOADED_AFTER_TRIM" else "建倉持有中")
            )

            lines.append(
                f"🔹 **{sno} {mem.get('stock_name', '')}**（{stage_badge}｜來源 {mem.get('source_scan_date')} #{mem.get('source_rank')}）"
                f" ➔ **{tag}**{war_link}"
            )
            lines.append(
                f"   • 部位：{gk['qty']:,} 股｜買入均價：`{gk['avg_cost_price']}` ｜ "
                f"昨收：`{gk['current_price']}` (`{gk['return_pct']:+.2f}%` / `{gk['unrealized_pnl']:+,}` 元)"
            )
            wave_log_txt = str(mem.get("wave_buy_log") or "").strip()
            if wave_log_txt:
                lines.append(f"   • 📦 建倉進度：{wave_log_txt}")
            dyn_tr = resolve_dynamic_tranches_from_record(mem)
            tr_items: list[str] = []
            for tr in dyn_tr["tranches"]:
                tr_txt = str(tr.get("plan_text") or "").strip()
                if not tr_txt and tr.get("limit_price_twd"):
                    tr_txt = f"{float(tr['limit_price_twd']):.2f}元"
                if tr_txt:
                    tr_items.append(f"T{tr['tranche_no']}({tr['weight_pct']}%): {tr_txt}")
            if tr_items:
                lines.append(f"   • 🧭 原劇本（{dyn_tr['execution_playbook_label']}）：" + " ｜ ".join(tr_items))
            resel = dec.get("reselection")
            if isinstance(resel, Mapping) and resel.get("summary_line"):
                lines.append(f"   • {resel['summary_line']}")
            lines.append(
                f"   • 釘死目標：TP1 `{mem.get('initial_tp1')}` ({gk['dist_tp1_pct']:+.1f}%) / "
                f"TP2 `{mem.get('initial_tp2')}` ({gk['dist_tp2_pct']:+.1f}%) ｜ "
                f"🛡️ 棘輪防守價：`{mem.get('trailing_stop')}`（初始停損 {mem.get('initial_sl')}）"
            )
            order_inst = dec.get("order_instruction") or mem.get("last_ai_summary") or ""
            rationale = dec.get("pm_rationale") or ""
            if order_inst:
                lines.append(f"   • ⚡ **09:00 掛單指令**：{order_inst}")
            anti_mode_d = str(dec.get("anti_early_exit_mode") or "")
            red_warn_d = str(dec.get("red_flag_warning") or "")
            if anti_mode_d == "STRONG_ONE_THIRD":
                lines.append("   • 🚀 **防賣飛模式**：強勢豁免（達 TP1 預設先鎖利 1/3，留 2/3 上移保本／17MA 移動停利）")
            if red_warn_d:
                lines.append(f"   • 🚩 **提前變臉預警**：{red_warn_d}")
            if rationale:
                lines.append(f"   • 📝 劇本檢核：{rationale}")
    else:
        lines.append("")
        lines.append("📭 目前無命中嚴選記憶卡之波段追蹤部位。")

    # 3.5 Fresh Overnight 4-Agent Picks 07:30 Unified Verdicts (or deterministic fallback)
    pv_map = dict(pick_verdicts or {})
    if pv_map:
        lines.append("")
        lines.append(f"🌟 **【昨夜 AI 嚴選新星 — 盤前隔夜終審裁決】（共 {len(pv_map)} 檔）**")
        for sno_p, pv in pv_map.items():
            lbl = str(pv.get("verdict_label") or pv.get("morning_verdict") or "")
            adj_w = _to_float(pv.get("adjusted_allocation_pct"), 0.0)
            rec_px = pv.get("recommended_entry_price_twd")
            px_s = f"｜降檔單價 `{rec_px:.2f}`" if rec_px else ""
            w_s = f"｜配重 `{adj_w:.0f}%`" if adj_w > 0 else "｜配重 `0%`"
            lines.append(f"  • **`{sno_p} {pv.get('stock_name', '')}`** ➔ **{lbl}**{w_s}{px_s}")
            if pv.get("adjusted_entry_instruction"):
                lines.append(f"    └ 指令：{pv['adjusted_entry_instruction']}")
            if pv.get("overnight_impact_rationale"):
                lines.append(f"    └ 依據：{pv['overnight_impact_rationale']}")
            if pv.get("cross_pool_cap_note"):
                lines.append(f"    └ {pv['cross_pool_cap_note']}")
    else:
        clean_fresh_block = (fresh_top_picks_block or "").strip()
        has_actionable_fresh = bool(
            clean_fresh_block
            and "暫無昨晚最新" not in clean_fresh_block
            and ("TOP_PICK" in clean_fresh_block or "Rebound_Watchlist" in clean_fresh_block)
        )
        if has_actionable_fresh and (not active_memories or (isinstance(preopen_gate, Mapping) and preopen_gate.get("triggered"))):
            lines.append("")
            lines.append("🌟 **【昨夜 AI 嚴選新星 — 今早開盤前校準】**")
            gate_already_shown = bool(isinstance(preopen_gate, Mapping) and preopen_gate.get("triggered"))
            for ln in clean_fresh_block.splitlines():
                if not ln.strip():
                    continue
                if gate_already_shown and "【盤前隔夜美股開盤前閘門觸發】" in ln:
                    continue
                lines.append(ln)
    if stale_picks:
        stale_names = "、".join(f"`{s.get('stock_no')} {s.get('stock_name', '')}`({s.get('scan_date', '')})" for s in stale_picks)
        lines.append(f"⌛ **已自動隔離過期選股（不進掛單票匣）**：{stale_names}")

    # 4. Untracked Holdings (0050 / legacy stocks -> pure PnL display, zero target nagging)
    untracked_rows = [
        r for r in holdings_rows if clean_leading_zero_code(r.get("stock_no", "")) not in tracked_snos
    ]
    if untracked_rows:
        lines.append("")
        lines.append(f"📦 **【長投與其他庫存帳面快照（不設定波段目標價）】（共 {len(untracked_rows)} 筆）**")
        for r in untracked_rows:
            sno = clean_leading_zero_code(r.get("stock_no", ""))
            lines.append(
                f"   • `{sno} {r['stock_name']}`（{r['order_type']}）：{r['qty']:,} 股 ｜ "
                f"均價 {r['avg_cost_price']} ➔ 現價 {r['current_price']} "
                f"({r['return_pct']:+.2f}% / {r['unrealized_pnl']:+,} 元｜權重 {r['weight_pct']:.1f}%)"
            )

    return _chunk_discord_messages(lines)


def _sync_taishin_core_accounting(
    *,
    client: TaishinClient,
    sheet_mgr: TaishinSheetManager | None,
    today: date,
    lookback_days: int,
    dry_run: bool,
    reports_dir: Path | None,
) -> dict[str, Any]:
    """Shared helper to fetch statements, fills, settlements, inventories & technicals."""
    start_dt = today - timedelta(days=lookback_days)
    now_iso = _now_iso_in_taipei()

    client.ensure_logged_in()
    account_no = client.get_account_no_str()

    raw_stmt = client.fetch_account_statement(start_dt, today)
    raw_fills = client.fetch_filled_history(start_dt, today)
    raw_fill_details = client.fetch_filled_history_detail(start_dt, today)
    raw_pnl = client.fetch_realized_profit_and_losses(start_dt, today)
    raw_hist_settle = client.fetch_history_settlement(start_dt, today)
    raw_today_settle = client.fetch_today_settlement()
    raw_inventories = client.fetch_inventories()

    stmt_rows = [
        normalize_statement_record(r, source_api="STATEMENT", default_account_no=account_no, synced_at=now_iso)
        for r in raw_stmt
    ]
    fill_rows = [
        normalize_statement_record(r, source_api="FILLED_HISTORY", default_account_no=account_no, synced_at=now_iso)
        for r in [*raw_fills, *raw_fill_details]
    ]
    recent_statements, _ = merge_statement_and_fills(stmt_rows, fill_rows)

    today_settle_rows = [
        normalize_settlement_or_pnl_record(
            r, record_type="TODAY_SETTLEMENT", synced_at=now_iso
        )
        for r in raw_today_settle
    ]
    hist_settle_rows = [
        normalize_settlement_or_pnl_record(
            r, record_type="HISTORY_SETTLEMENT", synced_at=now_iso
        )
        for r in raw_hist_settle
    ]
    pnl_rows = [
        normalize_settlement_or_pnl_record(
            r, record_type="REALIZED_PNL", synced_at=now_iso
        )
        for r in raw_pnl
    ]
    all_settlement_rows = [*today_settle_rows, *hist_settle_rows, *pnl_rows]

    existing_statements: list[dict[str, Any]] = []
    existing_settlements: list[dict[str, Any]] = []
    existing_memories: list[dict[str, Any]] = []
    added_statements = 0
    added_settlements = 0

    if sheet_mgr is not None and not dry_run:
        added_statements = sheet_mgr.append_deduplicated_rows(
            STATEMENT_SHEET_NAME,
            recent_statements,
            sort_key="trade_date",
        )
        added_settlements = sheet_mgr.append_deduplicated_rows(
            SETTLEMENT_SHEET_NAME,
            all_settlement_rows,
            sort_key="record_date",
        )
        existing_statements = sheet_mgr.read_records(STATEMENT_SHEET_NAME)
        existing_settlements = sheet_mgr.read_records(SETTLEMENT_SHEET_NAME)
        existing_memories = sheet_mgr.read_records(MEMORY_SHEET_NAME)
    elif sheet_mgr is not None:
        try:
            existing_statements = sheet_mgr.read_records(STATEMENT_SHEET_NAME)
            existing_settlements = sheet_mgr.read_records(SETTLEMENT_SHEET_NAME)
            existing_memories = sheet_mgr.read_records(MEMORY_SHEET_NAME)
        except Exception:  # noqa: BLE001
            pass

    # Deduplicate combined statements in memory
    seen_stmt_keys: set[str] = set()
    combined_statements: list[dict[str, Any]] = []
    for r in [*existing_statements, *recent_statements]:
        uk = get_unique_key_for_tab(STATEMENT_SHEET_NAME, r)
        if uk and uk not in seen_stmt_keys:
            seen_stmt_keys.add(uk)
            combined_statements.append(r)

    combined_settlements = [*existing_settlements, *all_settlement_rows]
    tech_map, market_regime = load_local_technical_context(reports_dir=reports_dir, as_of=today)
    holding_stock_ids = {
        clean_leading_zero_code(_pick_first(inv, "stock_no", "symbol", "stock_id", "code", default=""))
        for inv in raw_inventories
    } - {""}
    picks_bundle = load_public_picks_for_attribution(reports_dir=reports_dir)
    public_cache = dict(picks_bundle.get("watchlist_master") or {})
    missing_pub_ids = holding_stock_ids - set(public_cache.keys())
    if missing_pub_ids:
        public_cache.update(load_public_watchlist_cache(missing_pub_ids))

    holdings_rows = build_portfolio_holdings_rows(
        raw_inventories,
        statement_records=combined_statements,
        tech_map=tech_map,
        public_cache=public_cache,
        snapshot_date=today,
        updated_at=now_iso,
    )

    return {
        "now_iso": now_iso,
        "added_statements": added_statements,
        "added_settlements": added_settlements,
        "combined_statements": combined_statements,
        "combined_settlements": combined_settlements,
        "existing_memories": existing_memories,
        "holdings_rows": holdings_rows,
        "tech_map": tech_map,
        "market_regime": market_regime,
        "picks_bundle": picks_bundle,
        "public_cache": public_cache,
    }


def sync_memory(
    *,
    client: TaishinClient,
    sheet_mgr: TaishinSheetManager | None,
    as_of: date | None = None,
    lookback_days: int = 7,
    post_discord: bool = True,
    force_discord: bool = False,
    dry_run: bool = False,
    reports_dir: Path | None = None,
    picks_bundle_override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute evening sync: match today's buys to recent AI picks & lock `05_Position_Thesis_Memory`."""
    today = as_of or _today_in_taipei()
    print(f"[sync-memory] 正在執行盤後成交對帳單同步與嚴選記憶歸因 (基準日: {today.isoformat()})...")

    core = _sync_taishin_core_accounting(
        client=client,
        sheet_mgr=sheet_mgr,
        today=today,
        lookback_days=lookback_days,
        dry_run=dry_run,
        reports_dir=reports_dir,
    )
    picks_bundle = picks_bundle_override if picks_bundle_override is not None else core["picks_bundle"]

    updated_memory, projected_holdings, events = reconcile_position_memory(
        existing_memory_rows=core["existing_memories"],
        holdings_rows=core["holdings_rows"],
        statement_records=core["combined_statements"],
        settlement_records=core["combined_settlements"],
        picks_bundle=picks_bundle,
        public_cache=core["public_cache"],
        as_of=today,
        updated_at=core["now_iso"],
        tech_map=core["tech_map"],
        reports_dir=reports_dir,
        is_pre_market=False,
    )

    if sheet_mgr is not None and not dry_run:
        sheet_mgr.overwrite_tab(MEMORY_SHEET_NAME, updated_memory)
        sheet_mgr.overwrite_tab(HOLDINGS_SHEET_NAME, projected_holdings)

    # Auto-refresh public fundamental / chip cache for tracked swarm positions (never interrupts sync_memory)
    tracked_open_sids = sorted(
        {
            clean_leading_zero_code(m.get("stock_no", ""))
            for m in updated_memory
            if str(m.get("status", "")).strip().upper() in ACTIVE_POSITION_STATUSES
        }
        - {""}
    )
    if tracked_open_sids and not dry_run:
        try:
            try:
                from quant.fundamental_cache import FundamentalCacheManager as _FundCache
            except ImportError:
                from fundamental_cache import FundamentalCacheManager as _FundCache  # type: ignore[no-redef]
            fund_cache = _FundCache()
            for sno in tracked_open_sids:
                try:
                    fund_cache.check_and_sync_stock(sno)
                except Exception as stock_err:  # noqa: BLE001
                    logger.warning("Fundamental cache refresh failed for tracked stock %s: %s", sno, stock_err)
        except Exception as err:  # noqa: BLE001
            logger.warning("Fundamental cache auto-refresh skipped for tracked positions: %s", err)

    # SASD v6.3.0 §7.4：盤後記憶同步先加密更新 MY_STOCK（含 history_pnl.enc 與知行合一紀律檢核），再推播 Discord
    if not dry_run:
        try:
            from my_stock_publisher import (
                PHASE_MEMORY_SYNC,
                is_my_stock_publish_enabled,
                publish_my_stock_portal,
            )

            if is_my_stock_publish_enabled():
                publish_my_stock_portal(
                    phase=PHASE_MEMORY_SYNC,
                    trade_date=today,
                    sheet_mgr=sheet_mgr,
                    holdings_rows=projected_holdings,
                    memory_rows=updated_memory,
                    statement_rows=core["combined_statements"],
                    settlement_rows=core["combined_settlements"],
                    tech_map=core["tech_map"],
                    market_regime=core["market_regime"],
                    picks_bundle=picks_bundle,
                    reports_dir=reports_dir,
                )
        except Exception as pub_err:  # noqa: BLE001
            logger.warning("MY_STOCK publish skipped during sync-memory: %s", pub_err)

    messages = format_memory_sync_discord_report(as_of=today, events=events)
    if force_discord and not messages:
        active_cnt = sum(
            1 for m in updated_memory if str(m.get("status", "")).upper() in ACTIVE_POSITION_STATUSES
        )
        messages = [
            f"🌙 【台新 盤後持股記憶歸因同步完成】({today.isoformat()})\n"
            f"• 今日無新綁定或平倉異動 ｜ 目前追蹤中波段記憶卡：{active_cnt} 檔。"
        ]

    if messages:
        messages = _prepend_my_stock_link(messages)
        print("\n\n".join(messages))
    else:
        print(f"[sync-memory] 同步完成（今日無新綁定或平倉事件，保持靜默不發推播）。")

    sent_discord = 0
    if post_discord and not dry_run and messages:
        sent_discord = post_to_taishin_discord(messages)

    return {
        "date": today.isoformat(),
        "login_count": client.login_count,
        "added_statements": core["added_statements"],
        "added_settlements": core["added_settlements"],
        "memory_rows": updated_memory,
        "holdings": projected_holdings,
        "events": events,
        "messages": messages,
        "sent_discord": sent_discord,
    }


def run_morning_brief(
    *,
    client: TaishinClient,
    sheet_mgr: TaishinSheetManager | None,
    as_of: date | None = None,
    lookback_days: int = 7,
    run_ai: bool = True,
    post_discord: bool = True,
    dry_run: bool = False,
    dump_prompt_only: bool = False,
    use_vertex_batch: bool | None = None,
    reports_dir: Path | None = None,
    macro_context_override: Mapping[str, Any] | None = None,
    picks_bundle_override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute Pre-Market Battle Plan: US/Macro overlay + Style B AI review."""
    today = as_of or _today_in_taipei()
    if dump_prompt_only:
        dry_run = True
        post_discord = False
    print(f"[morning-brief] 正在執行盤前隔夜國際盤與持股記憶作戰晨報 (基準日: {today.isoformat()})...")

    core = _sync_taishin_core_accounting(
        client=client,
        sheet_mgr=sheet_mgr,
        today=today,
        lookback_days=lookback_days,
        dry_run=dry_run,
        reports_dir=reports_dir,
    )
    picks_bundle = picks_bundle_override if picks_bundle_override is not None else core["picks_bundle"]

    updated_memory, holdings_rows, _ = reconcile_position_memory(
        existing_memory_rows=core["existing_memories"],
        holdings_rows=core["holdings_rows"],
        statement_records=core["combined_statements"],
        settlement_records=core["combined_settlements"],
        picks_bundle=picks_bundle,
        public_cache=core["public_cache"],
        as_of=today,
        updated_at=core["now_iso"],
        tech_map=core["tech_map"],
        reports_dir=reports_dir,
        is_pre_market=True,
    )

    macro_context = (
        dict(macro_context_override)
        if macro_context_override is not None
        else fetch_global_macro_context()
    )

    active_memories = [
        m for m in updated_memory if str(m.get("status", "")).upper() in ACTIVE_POSITION_STATUSES
    ]
    closed_memories = [
        m for m in updated_memory if str(m.get("status", "")).upper() not in ACTIVE_POSITION_STATUSES
    ]
    agg_holdings = _aggregate_holdings_by_stock(holdings_rows)

    from ai_committee_schemas import evaluate_preopen_direct_entry_gate

    decisions_by_sno: dict[str, dict[str, Any]] = {}
    deep_fund_map: dict[str, dict[str, Any]] = {}
    battle_headline = ""
    model_version = ""
    strategy_out: dict[str, Any] = {}
    ai_called = False

    tracked_sids = {clean_leading_zero_code(m.get("stock_no", "")) for m in active_memories} - {""}
    preopen_gate = evaluate_preopen_direct_entry_gate(macro_context)

    latest_tw_dt = _resolve_latest_tw_trade_date(today, tech_map=core["tech_map"], market_regime=core["market_regime"])
    fresh_extracted = extract_valid_fresh_picks(
        picks_bundle,
        eval_date=today,
        latest_tw_trade_date=latest_tw_dt,
        tracked_stock_ids=tracked_sids,
        tech_map=core["tech_map"],
        market_regime=core["market_regime"],
    )
    valid_fresh_picks: list[dict[str, Any]] = fresh_extracted["valid_picks"]
    stale_picks: list[dict[str, Any]] = fresh_extracted["stale_picks"]
    same_sub_pairs: list[str] = fresh_extracted["same_sub_industry_pairs"]

    tracked_stock_mv = sum(
        _to_float(h.get("market_value"), 0.0)
        for sno_k, h in agg_holdings.items()
        if sno_k in tracked_sids
    )
    available_cash_info: dict[str, Any] = {"cash_twd": None, "source": "UNAVAILABLE"}
    if (run_ai or dump_prompt_only) and (active_memories or valid_fresh_picks):
        try:
            available_cash_info = client.fetch_available_cash_safe()
        except Exception:  # noqa: BLE001
            available_cash_info = {"cash_twd": None, "source": "UNAVAILABLE"}

    fresh_top_picks_block = build_fresh_top_picks_dossier(
        valid_fresh_picks,
        eval_date=today,
        macro_ctx=macro_context,
        tracked_stock_mv=tracked_stock_mv,
        available_cash_twd=available_cash_info.get("cash_twd"),
        tw_regime=core["market_regime"],
        same_sub_industry_pairs=same_sub_pairs,
        stale_picks=stale_picks,
        fetch_overnight_news=True,
    )

    if active_memories and valid_fresh_picks:
        morning_mode = "UNIFIED"
    elif active_memories:
        morning_mode = "HOLDINGS_ONLY"
    elif valid_fresh_picks:
        morning_mode = "EMPTY_PREOPEN_REVIEW"
    else:
        morning_mode = "ZERO_TOKEN_WATCH"

    pick_verdicts: dict[str, dict[str, Any]] = {}
    portfolio_exposure_directive = ""
    eff_reports_dir = reports_dir or Path(os.getenv("FINMIND_REPORTS_DIR") or "finmind_reports")

    if (run_ai or dump_prompt_only) and (active_memories or valid_fresh_picks):
        if dump_prompt_only:
            print(f"[morning-brief] 啟動模式 `{morning_mode}`（追蹤股 {len(active_memories)} / 有效新星 {len(valid_fresh_picks)}），組裝 0-Token Prompt 預覽...")
        else:
            resolved_batch = _resolve_morning_brief_use_batch(use_vertex_batch)
            s1_mode_label = "Vertex Batch" if resolved_batch else "Vertex Online"
            print(
                f"[morning-brief] 啟動模式 `{morning_mode}`（追蹤股 {len(active_memories)} / 有效新星 {len(valid_fresh_picks)}），執行單次統一兩階段戰略書"
                f"（Stage 1 旗艦長文 [{s1_mode_label}] ➔ Stage 2 結構化萃取 [免費優先 / {s1_mode_label} 備援]）..."
            )
        try:
            prices_by_sid = {
                sno: _to_float(hold.get("current_price"), 0.0)
                for sno, hold in agg_holdings.items()
                if _to_float(hold.get("current_price"), 0.0) > 0
            }
            deep_fund_map = (
                load_public_deep_fundamental_context(
                    tracked_sids,
                    tech_map=core["tech_map"],
                    prices_by_sid=prices_by_sid,
                    reports_dir=reports_dir,
                    as_of=today,
                )
                if tracked_sids
                else {}
            )
            waves_by_sno = compute_holding_waves_from_statements(core["combined_statements"])
            reviewed_active, decisions_by_sno, battle_headline, model_version = asyncio.run(
                run_morning_battle_ai_review(
                    active_memories,
                    agg_holdings=agg_holdings,
                    public_cache=core["public_cache"],
                    market_regime=core["market_regime"],
                    macro_context=macro_context,
                    eval_date=today,
                    tech_map=core["tech_map"],
                    deep_fund_map=deep_fund_map,
                    fresh_top_picks_block=fresh_top_picks_block,
                    valid_fresh_picks=valid_fresh_picks,
                    stale_picks=stale_picks,
                    picks_bundle=picks_bundle,
                    waves_by_sno=waves_by_sno,
                    reports_dir=eff_reports_dir,
                    strategy_out=strategy_out,
                    available_cash_info=available_cash_info,
                    dump_prompt_only=dump_prompt_only,
                    use_vertex_batch=use_vertex_batch,
                )
            )
            if dump_prompt_only:
                return {
                    "status": "dump_prompt_only",
                    "as_of": today.isoformat(),
                    "morning_mode": morning_mode,
                    "dump_prompt_path": strategy_out.get("dump_prompt_path"),
                    "prompt_chars": strategy_out.get("prompt_chars"),
                    "tracked_count": len(active_memories),
                    "fresh_picks_count": len(valid_fresh_picks),
                }
            ai_called = True
            updated_memory = [*reviewed_active, *closed_memories]
            pick_verdicts = dict(strategy_out.get("pick_verdicts") or {})
            portfolio_exposure_directive = str(strategy_out.get("portfolio_exposure_directive") or "")
        except Exception as err:  # noqa: BLE001
            if dump_prompt_only:
                raise
            logger.warning("Pre-market battle Vertex AI review failed; applying deterministic gatekeeper/failsafe rules: %s", err)
            battle_headline = f"AI 暫無法連線，已自動套用建倉目標價／棘輪防守／隔夜未覆核人工鎖定規則（{err}）。"
            if valid_fresh_picks:
                pick_verdicts = normalize_and_guard_pick_verdicts(valid_fresh_picks, [], macro_context=macro_context)
    else:
        macro_tone_lbl = str(macro_context.get("risk_tone") or "🟡 國際中性震盪")
        if dump_prompt_only:
            return {"status": "dump_prompt_only_empty", "as_of": today.isoformat(), "morning_mode": morning_mode, "tracked_count": 0}
        if not run_ai and (active_memories or valid_fresh_picks):
            print(f"[morning-brief] 已停用 AI (--no-ai)，以確定性規則產出開盤前校準（追蹤 {len(active_memories)} / 新星 {len(valid_fresh_picks)}）。")
            if preopen_gate.get("triggered"):
                gate_txt = "；".join(preopen_gate.get("reasons") or [])
                battle_headline = f"盤前隔夜閘門校準｜⚠️ {gate_txt}，高連動直接進場降檔改掛支撐限價。"
            else:
                gap_up_r = _evaluate_overnight_gap_up_warning(macro_context)
                battle_headline = (
                    f"盤前開盤校準｜{macro_tone_lbl}"
                    + (f"（{'；'.join(gap_up_r)}），嚴守追價上限。" if gap_up_r else "，依既有規則與限價單從容掛單。")
                )
        else:
            print("[morning-brief] 目前空手且無有效昨夜新星（ZERO_TOKEN_WATCH），啟動 0-Token 總經觀望簡報模式。")
            battle_headline = f"空手觀望｜{macro_tone_lbl}，無波段持股亦無有效昨夜新星，保留現金靜待訊號。"

    final_holdings = sync_holdings_with_memory_cards(holdings_rows, updated_memory)

    if sheet_mgr is not None and not dry_run:
        sheet_mgr.overwrite_tab(MEMORY_SHEET_NAME, updated_memory)
        sheet_mgr.overwrite_tab(HOLDINGS_SHEET_NAME, final_holdings)

    # Record morning pick verdicts to signal_audit.db for signal-level counterfactual validation
    if pick_verdicts and not dry_run:
        try:
            from signal_audit_service import record_morning_pick_verdicts

            audit_db_path = Path(os.getenv("SIGNAL_AUDIT_DB_PATH") or (eff_reports_dir / ".state" / "signal_audit.db"))
            record_morning_pick_verdicts(audit_db_path, today, list(pick_verdicts.values()))
        except Exception as audit_err:  # noqa: BLE001
            logger.warning("Morning pick verdict audit recording skipped: %s", audit_err)

    messages = format_morning_brief_discord_report(
        as_of=today,
        holdings_rows=final_holdings,
        memory_rows=updated_memory,
        decisions_by_sno=decisions_by_sno,
        market_regime=core["market_regime"],
        macro_context=macro_context,
        battle_headline=battle_headline,
        model_version=model_version,
        preopen_gate=preopen_gate,
        fresh_top_picks_block=fresh_top_picks_block,
        pick_verdicts=pick_verdicts,
        portfolio_exposure_directive=portfolio_exposure_directive,
        morning_mode=morning_mode,
        stale_picks=stale_picks,
    )
    stage1_md = str(strategy_out.get("markdown") or "").strip()
    full_brief_markdown = (
        stage1_md
        if (stage1_md and not stage1_md.lstrip().startswith("{") and not stage1_md.lstrip().startswith("```json"))
        else "\n\n".join(messages)
    )

    # SASD v6.3.0 §7.3~7.4 / v7.1.0：先落地本地晨報狀態快取並加密發布 MY_STOCK，再推播 Discord（非阻塞降級）
    if not dry_run:
        try:
            from my_stock_publisher import (
                PHASE_MORNING_BRIEF,
                is_my_stock_publish_enabled,
                publish_my_stock_portal,
                save_morning_brief_state,
            )

            save_morning_brief_state(
                Path(reports_dir or "finmind_reports"),
                trade_date=today,
                headline_summary=battle_headline,
                full_markdown=full_brief_markdown,
                decisions_by_sno=decisions_by_sno,
                macro_context=macro_context,
                model_version=model_version,
                pick_verdicts=pick_verdicts,
                portfolio_exposure_directive=portfolio_exposure_directive,
                morning_mode=morning_mode,
                stale_picks=stale_picks,
            )
            if is_my_stock_publish_enabled():
                publish_my_stock_portal(
                    phase=PHASE_MORNING_BRIEF,
                    trade_date=today,
                    sheet_mgr=sheet_mgr,
                    holdings_rows=final_holdings,
                    memory_rows=updated_memory,
                    statement_rows=core["combined_statements"],
                    settlement_rows=core["combined_settlements"],
                    tech_map=core["tech_map"],
                    market_regime=core["market_regime"],
                    macro_context=macro_context,
                    picks_bundle=picks_bundle,
                    deep_fund_map=deep_fund_map or None,
                    decisions_by_sno=decisions_by_sno,
                    headline_summary=battle_headline,
                    full_markdown=full_brief_markdown,
                    reports_dir=reports_dir,
                    pick_verdicts=pick_verdicts,
                    portfolio_exposure_directive=portfolio_exposure_directive,
                    morning_mode=morning_mode,
                    stale_picks=stale_picks,
                )
        except Exception as pub_err:  # noqa: BLE001
            logger.warning("MY_STOCK publish skipped during morning-brief: %s", pub_err)

    messages = _prepend_my_stock_link(messages)
    print("\n\n".join(messages))

    sent_discord = 0
    if post_discord and not dry_run:
        sent_discord = post_to_taishin_discord(messages)

    flush_bq_archives()

    return {
        "date": today.isoformat(),
        "morning_mode": morning_mode,
        "ai_called": ai_called,
        "model_version": model_version,
        "active_tracked_count": len(active_memories),
        "pick_verdicts": pick_verdicts,
        "stale_picks": stale_picks,
        "portfolio_exposure_directive": portfolio_exposure_directive,
        "memory_rows": updated_memory,
        "holdings": final_holdings,
        "macro_context": macro_context,
        "preopen_gate": preopen_gate,
        "messages": messages,
        "sent_discord": sent_discord,
    }


def dump_portfolio_context(
    *,
    sheet_mgr: TaishinSheetManager | None = None,
    client: TaishinClient | None = None,
    refresh_live: bool = False,
    include_macro: bool = True,
    as_of: date | None = None,
    reports_dir: Path | None = None,
) -> dict[str, Any]:
    """Assemble read-only portfolio + thesis memory + technical + macro dossier for Antigravity Skill."""
    today = as_of or _today_in_taipei()
    mgr = sheet_mgr or TaishinSheetManager()

    holdings_rows = mgr.read_records(HOLDINGS_SHEET_NAME)
    memory_rows = mgr.read_records(MEMORY_SHEET_NAME)
    statement_rows = mgr.read_records(STATEMENT_SHEET_NAME)

    tech_map, market_regime = load_local_technical_context(reports_dir=reports_dir, as_of=today)

    if refresh_live:
        active_client = client or TaishinClient()
        active_client.ensure_logged_in()
        raw_inv = active_client.fetch_inventories()
        sids = {
            clean_leading_zero_code(_pick_first(inv, "stock_no", "symbol", "stock_id", "code", default=""))
            for inv in raw_inv
        } - {""}
        pub_cache = load_public_watchlist_cache(sids)
        holdings_rows = build_portfolio_holdings_rows(
            raw_inv,
            statement_records=statement_rows,
            tech_map=tech_map,
            public_cache=pub_cache,
            snapshot_date=today,
        )
        holdings_rows = sync_holdings_with_memory_cards(holdings_rows, memory_rows)

    holding_sids = {clean_leading_zero_code(r.get("stock_no", "")) for r in holdings_rows} - {""}
    public_cache = load_public_watchlist_cache(holding_sids)
    agg = _aggregate_holdings_by_stock(holdings_rows)
    waves = compute_holding_waves_from_statements(statement_rows)
    today_iso = today.isoformat()

    active_cards: list[dict[str, Any]] = []
    for raw_mem in memory_rows:
        if str(raw_mem.get("status", "")).upper() not in ACTIVE_POSITION_STATUSES:
            continue
        mem = dict(raw_mem)
        sno = clean_leading_zero_code(mem.get("stock_no", ""))
        hold = agg.get(sno, {})
        wave_for_sno = waves.get(sno, {})
        cur_qty = _to_int(hold.get("qty", mem.get("current_qty", 0)))
        avg_cost = _to_float(hold.get("avg_cost_price"), _to_float(mem.get("avg_cost_price"), 0.0))
        mem["wave_buy_log"] = _resolve_wave_buy_log(
            mem.get("wave_buy_log"),
            wave_for_sno,
            opened_date=str(mem.get("opened_date") or ""),
            initial_qty=_to_int(mem.get("initial_qty"), cur_qty),
            current_qty=cur_qty,
            avg_cost_price=avg_cost,
        )
        t_info_sno = tech_map.get(sno) or {}
        has_today_bar = today_iso in (t_info_sno.get("recent_bars_by_date") or {})
        mem["recent_battle_log"] = _refresh_position_battle_log(
            mem,
            wave_state=wave_for_sno,
            hold_info=hold,
            tech_info=t_info_sno,
            today_iso=today_iso,
            is_pre_market=not has_today_bar,
            reports_dir=reports_dir,
        )
        gk = build_tracked_position_gatekeeper_signals(mem, hold, tech_info=tech_map.get(sno))
        pub_plan, pub_verdict = _parse_stage1_trade_plan((public_cache.get(sno) or {}).get("ai_summary_json", ""))
        active_cards.append(
            {
                **mem,
                "live_metrics": gk,
                "latest_fundamental_verdict": pub_verdict,
                "latest_stage1_trade_plan": pub_plan,
            }
        )

    tracked_snos = {clean_leading_zero_code(c.get("stock_no", "")) for c in active_cards}
    untracked_holdings = [
        r for r in holdings_rows if clean_leading_zero_code(r.get("stock_no", "")) not in tracked_snos
    ]
    closed_cards = [
        m for m in memory_rows if str(m.get("status", "")).upper() == "CLOSED"
    ][-10:]

    macro_ctx = fetch_global_macro_context() if include_macro else {}

    total_cost = sum(_to_int(r.get("total_cost", 0)) for r in holdings_rows)
    total_mv = sum(_to_int(r.get("market_value", 0)) for r in holdings_rows)

    sorted_recent_trades = sorted(
        statement_rows,
        key=lambda r: (str(r.get("trade_date", "")), str(r.get("order_no", ""))),
        reverse=True,
    )[:15]
    clean_recent_trades = [
        {k: v for k, v in rec.items() if k != "raw_json"}
        for rec in sorted_recent_trades
    ]

    return {
        "as_of": today.isoformat(),
        "refresh_live": refresh_live,
        "account_summary": {
            "total_cost": total_cost,
            "total_market_value": total_mv,
            "total_unrealized_pnl": total_mv - total_cost,
            "total_return_pct": round(((total_mv - total_cost) / total_cost * 100.0), 2) if total_cost > 0 else 0.0,
            "tracked_positions_count": len(active_cards),
            "untracked_holdings_count": len(untracked_holdings),
        },
        "market_regime": market_regime,
        "macro_context": macro_ctx,
        "tracked_positions": active_cards,
        "untracked_holdings": untracked_holdings,
        "recent_closed_positions": closed_cards,
        "recent_trades": clean_recent_trades,
    }


# --------------------------------------------------------------------------- #
# Section 5: CLI Entrypoint (`taishin_portfolio_service.py`)
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# SASD v5.4.0 Phase 1：候選股 × 庫存曝險與跨產業相關係數耦合
# --------------------------------------------------------------------------- #
EXPOSURE_OPEN = "OPEN"
EXPOSURE_HIGH_CORR = "HIGH_CORR_WARNING"
EXPOSURE_SWAP_ONLY = "SECTOR_OR_CORR_FULL_SWAP_ONLY"
EXPOSURE_SECTOR_LIMIT = 2
EXPOSURE_SECTOR_WEIGHT_LIMIT_PCT = 35.0
EXPOSURE_CORR_WARN = 0.70
EXPOSURE_CORR_BLOCK = 0.80
EXPOSURE_MIN_OVERLAP_DAYS = 30
EXPOSURE_CORR_WINDOW = 60


@dataclass
class PortfolioExposureCheckResult:
    stock_id: str
    candidate_sector: str
    same_sector_holdings: list[str]
    max_corr_holding_id: str | None
    max_corr_value: float
    exposure_status: str  # OPEN / HIGH_CORR_WARNING / SECTOR_OR_CORR_FULL_SWAP_ONLY
    weakest_holding_to_swap: str | None


def _close_series(prices: Any) -> pd.Series:
    """將 Series 或含 date/close 的 DataFrame 統一成以日期為索引之收盤價序列。"""
    if isinstance(prices, pd.Series):
        series = prices.copy()
        series.index = pd.to_datetime(series.index, errors="coerce")
    else:
        frame = pd.DataFrame(prices)
        series = pd.Series(
            pd.to_numeric(frame["close"], errors="coerce").to_numpy(),
            index=pd.to_datetime(frame["date"], errors="coerce"),
        )
    series = pd.to_numeric(series, errors="coerce")
    series = series[~series.index.isna()].dropna()
    return series[~series.index.duplicated(keep="last")].sort_index()


def compute_return_correlation(
    candidate_prices: Any,
    holding_prices: Any,
    *,
    window: int = EXPOSURE_CORR_WINDOW,
    min_overlap: int = EXPOSURE_MIN_OVERLAP_DAYS,
) -> float | None:
    """近 window 個交易日日報酬皮爾森相關係數；重疊交易日 < min_overlap 回傳 None。"""
    cand = _close_series(candidate_prices).tail(window + 1).pct_change().dropna()
    hold = _close_series(holding_prices).tail(window + 1).pct_change().dropna()
    overlap = cand.index.intersection(hold.index)
    if len(overlap) < min_overlap:
        return None
    value = cand.loc[overlap].corr(hold.loc[overlap], method="pearson")
    return None if pd.isna(value) else float(value)


def evaluate_candidate_exposure(
    stock_id: str,
    candidate_sector: str,
    holdings: list[Mapping[str, Any]],
    *,
    candidate_prices: Any,
    holding_prices: Mapping[str, Any],
    sector_limit: int = EXPOSURE_SECTOR_LIMIT,
) -> PortfolioExposureCheckResult:
    """比對候選股與台新庫存：同細分產業檔數 / 市值占比，以及 60 日報酬相關係數。

    holdings 每筆需含 stock_id（或 stock_no）、sector；選填 return_pct、weight_pct。
    - 同產業 >= sector_limit 檔（或同產業權重 > 35%）或 max_corr >= 0.80 → SECTOR_OR_CORR_FULL_SWAP_ONLY
    - 0.70 <= max_corr < 0.80 → HIGH_CORR_WARNING；其餘 OPEN
    """
    from taxonomy_service import normalize_canonical_sector

    sid = str(stock_id).strip()
    sector = str(candidate_sector or "").strip()
    cand_canon = normalize_canonical_sector(sector, stock_id=sid) if sector else ""
    normalized: list[dict[str, Any]] = []
    for row in holdings:
        hid = str(row.get("stock_id") or row.get("stock_no") or "").strip()
        if not hid or hid == sid:
            continue
        h_sec = str(row.get("sector") or "").strip()
        h_canon = normalize_canonical_sector(h_sec, stock_id=hid) if h_sec else ""
        normalized.append({**row, "stock_id": hid, "sector": h_sec, "_canon_sector": h_canon})

    same_sector = [h for h in normalized if cand_canon and h["_canon_sector"] == cand_canon]
    same_sector_ids = list(dict.fromkeys(h["stock_id"] for h in same_sector))
    sector_weight = sum(_to_float(h.get("weight_pct")) for h in same_sector)

    max_id: str | None = None
    max_corr = 0.0
    corr_by_id: dict[str, float] = {}
    for holding in normalized:
        hid = holding["stock_id"]
        if hid not in holding_prices:
            continue
        corr = compute_return_correlation(candidate_prices, holding_prices[hid])
        if corr is None:
            continue
        corr_by_id[hid] = corr
        if max_id is None or corr > max_corr:
            max_id, max_corr = hid, corr

    sector_full = len(same_sector_ids) >= sector_limit or sector_weight > EXPOSURE_SECTOR_WEIGHT_LIMIT_PCT
    if sector_full or (max_id is not None and max_corr >= EXPOSURE_CORR_BLOCK):
        status = EXPOSURE_SWAP_ONLY
    elif max_id is not None and max_corr >= EXPOSURE_CORR_WARN:
        status = EXPOSURE_HIGH_CORR
    else:
        status = EXPOSURE_OPEN

    weakest: str | None = None
    if status == EXPOSURE_SWAP_ONLY:
        pool = same_sector if same_sector else [h for h in normalized if h["stock_id"] == max_id]
        if pool:
            weakest = min(pool, key=lambda h: _to_float(h.get("return_pct"), 0.0))["stock_id"]

    return PortfolioExposureCheckResult(
        stock_id=sid,
        candidate_sector=sector,
        same_sector_holdings=same_sector_ids,
        max_corr_holding_id=max_id,
        max_corr_value=round(max_corr, 4) if max_id is not None else 0.0,
        exposure_status=status,
        weakest_holding_to_swap=weakest,
    )


def load_portfolio_exposure_inputs(
    daily_dir: Path,
    sector_resolver: Callable[[str], str] | None = None,
    *,
    sheet_mgr: Any | None = None,
) -> tuple[list[dict[str, Any]], dict[str, pd.DataFrame]]:
    """讀取最新台新庫存快照與其本地日 K（prices.csv），供 evaluate_candidate_exposure 使用。

    任何環節失敗皆回傳空庫存（不阻斷選股流程）。回傳 (holdings, {stock_id: prices_df})。
    """
    try:
        mgr = sheet_mgr or TaishinSheetManager()
        records = mgr.read_records(HOLDINGS_SHEET_NAME)
    except Exception as error:  # noqa: BLE001
        logging.getLogger(__name__).warning("無法讀取台新庫存，略過庫存曝險檢查：%s", error)
        return [], {}
    if not records:
        return [], {}
    latest_snapshot = max(str(r.get("snapshot_date") or "") for r in records)
    holdings: list[dict[str, Any]] = []
    for rec in records:
        if str(rec.get("snapshot_date") or "") != latest_snapshot:
            continue
        hid = str(rec.get("stock_no") or "").strip()
        if not hid or _to_float(rec.get("qty")) <= 0:
            continue
        holdings.append(
            {
                "stock_id": hid,
                "sector": sector_resolver(hid) if sector_resolver else "",
                "return_pct": _to_float(rec.get("return_pct")),
                "weight_pct": _to_float(rec.get("weight_pct")),
            }
        )
    prices_by_id: dict[str, pd.DataFrame] = {}
    price_files = sorted(Path(daily_dir).glob("*_prices.csv"))
    if holdings and price_files:
        try:
            frame = pd.read_csv(price_files[-1], dtype={"stock_id": str})
            frame["stock_id"] = frame["stock_id"].astype(str).str.strip()
            for holding in holdings:
                sub = frame.loc[frame["stock_id"] == holding["stock_id"], ["date", "close"]]
                if not sub.empty:
                    prices_by_id[holding["stock_id"]] = sub
        except Exception as error:  # noqa: BLE001
            logging.getLogger(__name__).warning("讀取庫存日 K 失敗：%s", error)
    return holdings, prices_by_id


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="台新證券 Nova API 歷史對帳單回補、持倉建倉記憶追蹤、盤前作戰晨報與 0050 智慧定投服務 (SASD v5.2.0)"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # 1. inspect-sdk
    p_inspect = subparsers.add_parser("inspect-sdk", help="探測已安裝之 taishin_sdk 所有方法簽章與回傳結構")
    p_inspect.add_argument("--live", action="store_true", help="實際登入並印出各 API 原始回傳欄位結構")

    # 2. auth-init
    subparsers.add_parser(
        "auth-init",
        help="首次開通台新 API 認證 (執行 login + register_api_auth，收到開通通知 15 日內執行一次)",
    )

    # 3. backfill-history
    p_backfill = subparsers.add_parser(
        "backfill-history",
        help="分段撈取歷史所有對帳單、歷史成交與已實現損益並寫入個人 Google Sheet",
    )
    p_backfill.add_argument(
        "--from-date",
        default=DEFAULT_BACKFILL_FROM_DATE,
        help=f"起始日期 YYYY-MM-DD（預設 {DEFAULT_BACKFILL_FROM_DATE}）",
    )
    p_backfill.add_argument("--to-date", default=None, help="結束日期 YYYY-MM-DD（預設今日）")
    p_backfill.add_argument(
        "--chunk-days",
        type=int,
        default=DEFAULT_BACKFILL_CHUNK_DAYS,
        help=f"單次查詢區間天數（預設 {DEFAULT_BACKFILL_CHUNK_DAYS} 天）",
    )
    p_backfill.add_argument("--dry-run", action="store_true", help="僅預覽抓取筆數，不寫入 Google Sheet")

    # 4. sync-daily (legacy compatible)
    p_sync = subparsers.add_parser(
        "sync-daily",
        help="[相容舊版] 同步近期對帳單 + 最新庫存 + 單次持股健診",
    )
    p_sync.add_argument("--date", default=None, help="指定基準日期 YYYY-MM-DD（預設今日）")
    p_sync.add_argument("--dry-run", action="store_true", help="僅在終端機預覽，不寫入 Sheet 亦不發送 Discord")
    p_sync.add_argument("--no-ai", action="store_true", help="僅同步帳務與庫存至 Sheet，不跑 AI 診斷")
    p_sync.add_argument("--no-discord", action="store_true", help="僅寫入 Sheet，不發送 Discord 推播")

    # 5. sync-memory (Evening Attribution Sync)
    p_mem = subparsers.add_parser(
        "sync-memory",
        help="同步當日成交與庫存，自動回查近 5 交易日嚴選榜單建立/更新 05_Position_Thesis_Memory",
    )
    p_mem.add_argument("--date", default=None, help="指定基準日期 YYYY-MM-DD（預設今日）")
    p_mem.add_argument("--dry-run", action="store_true", help="僅預覽歸因結果，不寫入 Sheet 亦不發送 Discord")
    p_mem.add_argument("--no-discord", action="store_true", help="不發送 Discord 推播")
    p_mem.add_argument("--force-discord", action="store_true", help="即使今日無新綁定/平倉事件亦強制發送確認訊息")

    # 6. morning-brief (Pre-Market Battle Plan)
    p_morn = subparsers.add_parser(
        "morning-brief",
        help="整合隔夜美股國際盤 + AI_MODEL_HIGH 嚴選記憶持股開盤作戰建議",
    )
    p_morn.add_argument("--date", default=None, help="指定基準日期 YYYY-MM-DD（預設今日）")
    p_morn.add_argument("--dry-run", action="store_true", help="僅在終端機預覽，不寫入 Sheet 亦不發送 Discord")
    p_morn.add_argument("--no-ai", action="store_true", help="強制跳過 AI 呼叫，僅輸出量化規則與帳務美股快報")
    p_morn.add_argument(
        "--dump-prompt-only",
        action="store_true",
        help="0-Token 預覽模式：完整組裝 Stage 1 戰略書 Prompt 並寫入 daily/{date}_preview_morning_prompt.md，不呼叫 Vertex AI、不寫 Sheet、不發 Discord",
    )
    p_morn.add_argument(
        "--batch",
        dest="batch",
        action="store_true",
        default=None,
        help="強制啟用 Vertex AI Batch（未指定時讀 VERTEX_BATCH_ENABLED，預設啟用；異常自動降級 Online）",
    )
    p_morn.add_argument(
        "--no-batch",
        dest="batch",
        action="store_false",
        help="強制改用即時 Vertex AI Online API，不使用 Vertex AI Batch",
    )
    p_morn.add_argument("--no-discord", action="store_true", help="僅寫入 Sheet，不發送 Discord 推播")

    # 7. dump-context (Read-only context exporter for Antigravity portfolio-advisor Skill)
    p_dump = subparsers.add_parser(
        "dump-context",
        help="唯讀匯出完整持股均價、05_Position_Thesis_Memory 記憶卡、均線財報與國際盤 JSON（供 Antigravity Skill 使用）",
    )
    p_dump.add_argument("--date", default=None, help="指定基準日期 YYYY-MM-DD（預設今日）")
    p_dump.add_argument("--refresh-live", action="store_true", help="即時登入台新 API 拉取盤中最新庫存")
    p_dump.add_argument("--no-macro", action="store_true", help="略過抓取外部 Yahoo 國際指數與新聞")

    # 8. eval-dca-0050
    p_dca = subparsers.add_parser(
        "eval-dca-0050",
        help="0050 每週智慧尋底定投評估",
    )
    p_dca.add_argument("--date", default=None, help="指定評估日期 YYYY-MM-DD（預設今日）")
    p_dca.add_argument("--dry-run", action="store_true", help="僅預覽評估結果，不寫入 Sheet 亦不下單")
    p_dca.add_argument(
        "--confirm-live-order",
        action="store_true",
        help="確認執行真實盤中零股下單（需同時於 .env 開啟 TAISHIN_ENABLE_TRADING=true）",
    )
    p_dca.add_argument("--no-discord", action="store_true", help="不發送 Discord 推播")

    # 9. publish-my-stock (SASD v6.3.0)
    p_pub = subparsers.add_parser(
        "publish-my-stock",
        help="將個人持股、建倉記憶、0050 定投與復盤帳本以 AES-256-GCM 加密並發布至 GitHub Pages /private/",
    )
    p_pub.add_argument("--date", default=None, help="指定基準交易日 YYYY-MM-DD（預設今日）")
    p_pub.add_argument(
        "--phase",
        default="MANUAL_PUBLISH",
        choices=("MORNING_BRIEF", "DCA_0050_EVAL", "MEMORY_SYNC", "MANUAL_PUBLISH"),
        help="標記資料階段徽章（預設 MANUAL_PUBLISH）",
    )
    p_pub.add_argument("--dry-run", action="store_true", help="僅打包並加密寫入本地鏡像目錄，不推送至 GitHub")
    p_pub.add_argument(
        "--rotate-all",
        action="store_true",
        help="金鑰輪換模式：以目前 .env 新金鑰重新加密覆寫全部近 14 日快照與所有 .enc 檔案",
    )
    p_pub.add_argument("--no-macro", action="store_true", help="略過即時抓取 Yahoo 國際指數與新聞")

    # 10. gen-my-stock-secret (SASD v6.3.0)
    subparsers.add_parser(
        "gen-my-stock-secret",
        help="於終端機安全產生 MY_STOCK_ENC_PASSPHRASE 與 MY_STOCK_KDF_SALT（僅印出於終端，絕不寫入磁碟）",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.command == "inspect-sdk":
        info = inspect_sdk_capabilities(live=bool(args.live))
        print(json.dumps(info, ensure_ascii=False, indent=2, default=str))
        return 0

    if args.command == "auth-init":
        client = TaishinClient()
        res = client.register_api_auth()
        print("[auth-init] 台新 API 首次開通認證完成：", json.dumps(res, ensure_ascii=False, default=str))
        return 0

    if args.command == "backfill-history":
        client = TaishinClient()
        sheet_mgr = None if args.dry_run else TaishinSheetManager()
        backfill_history(
            client=client,
            sheet_mgr=sheet_mgr,
            from_date=args.from_date,
            to_date=args.to_date,
            chunk_days=args.chunk_days,
            dry_run=bool(args.dry_run),
        )
        return 0

    if args.command == "sync-daily":
        client = TaishinClient()
        sheet_mgr = None if args.dry_run else TaishinSheetManager()
        target_dt = parse_flexible_date(args.date) if args.date else None
        sync_daily(
            client=client,
            sheet_mgr=sheet_mgr,
            as_of=target_dt,
            run_ai=not bool(args.no_ai),
            post_discord=not bool(args.no_discord),
            dry_run=bool(args.dry_run),
        )
        return 0

    def _make_sheet_mgr(dry: bool) -> TaishinSheetManager | None:
        if not dry:
            return TaishinSheetManager()
        try:
            return TaishinSheetManager()
        except TaishinPortfolioError:
            return None

    if args.command == "sync-memory":
        client = TaishinClient()
        sheet_mgr = _make_sheet_mgr(bool(args.dry_run))
        target_dt = parse_flexible_date(args.date) if args.date else None
        sync_memory(
            client=client,
            sheet_mgr=sheet_mgr,
            as_of=target_dt,
            post_discord=not bool(args.no_discord),
            force_discord=bool(args.force_discord),
            dry_run=bool(args.dry_run),
        )
        return 0

    if args.command == "morning-brief":
        client = TaishinClient()
        sheet_mgr = _make_sheet_mgr(bool(args.dry_run or args.dump_prompt_only))
        target_dt = parse_flexible_date(args.date) if args.date else None
        run_morning_brief(
            client=client,
            sheet_mgr=sheet_mgr,
            as_of=target_dt,
            run_ai=not bool(args.no_ai),
            post_discord=not bool(args.no_discord),
            dry_run=bool(args.dry_run),
            dump_prompt_only=bool(args.dump_prompt_only),
            use_vertex_batch=args.batch,
        )
        return 0

    if args.command == "dump-context":
        target_dt = parse_flexible_date(args.date) if args.date else None
        ctx = dump_portfolio_context(
            refresh_live=bool(args.refresh_live),
            include_macro=not bool(args.no_macro),
            as_of=target_dt,
        )
        print(json.dumps(ctx, ensure_ascii=False, indent=2, default=str))
        return 0

    if args.command == "eval-dca-0050":
        target_dt = parse_flexible_date(args.date) if args.date else None
        sheet_mgr = None if args.dry_run else TaishinSheetManager()
        eval_dca_0050(
            sheet_mgr=sheet_mgr,
            eval_date=target_dt,
            confirm_live_order=bool(args.confirm_live_order),
            post_discord=not bool(args.no_discord),
            dry_run=bool(args.dry_run),
        )
        return 0

    if args.command == "gen-my-stock-secret":
        from my_stock_publisher import generate_my_stock_secret

        sec = generate_my_stock_secret()
        print("# 請將以下設定複製貼上至本機與 GCP VM 的 .env（此指令絕不會寫入任何檔案）：")
        print("MY_STOCK_PUBLISH_ENABLED=true")
        print(f"MY_STOCK_ENC_PASSPHRASE={sec['MY_STOCK_ENC_PASSPHRASE']}")
        print(f"MY_STOCK_KDF_SALT={sec['MY_STOCK_KDF_SALT']}")
        print("MY_STOCK_RETENTION_TRADING_DAYS=14")
        return 0

    if args.command == "publish-my-stock":
        from my_stock_publisher import publish_my_stock_portal

        target_dt = parse_flexible_date(args.date) if args.date else None
        macro_ctx = None if args.no_macro else fetch_global_macro_context()
        res = publish_my_stock_portal(
            phase=str(args.phase),
            trade_date=target_dt,
            macro_context=macro_ctx,
            dry_run=bool(args.dry_run),
            rotate_all=bool(args.rotate_all),
            raise_on_error=True,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
