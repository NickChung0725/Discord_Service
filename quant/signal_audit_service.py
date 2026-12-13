"""無未來函數事後審計閉環 (`quant/signal_audit_service.py`).

SASD v6.2.0：
- SQLite `signal_audit_log` 審計表（預設 `data/signal_audit.db`），支援多策略
  (`alignment_2130` / `rebound_2200`)、三級名單 (`TOP_PICK` / `WATCHLIST` / `AVOID`)、
  三階買點 (`tier1/2/3_entry_price`) 與自動備份重建遷移。
- `evaluate_forward_path()`：三條防自欺鐵律（0.5% 摩擦成本、停損優先悲觀認定、
  REJECT_TRAP/AVOID 錯殺率追蹤），加上 5 交易日三批低接加權成本與 TP2 延伸觀察。
- `SignalAuditStore`：記錄訊號、盤後回填、週報統計與 Google Sheets 同步。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

DEFAULT_AUDIT_DB_PATH = Path("data") / "signal_audit.db"
SIGNAL_AUDIT_GSHEET_TAB = "Signal_Audit_Log"
SIGNAL_AUDIT_GSHEET_HEADERS: list[str] = [
    "audit_id",
    "signal_date",
    "strategy_id",
    "pick_category",
    "stock_id",
    "stock_name",
    "sector_name",
    "regime_state",
    "scanner_signal_type",
    "ai_verdict_grade",
    "execution_strategy_type",
    "close_t",
    "tier1_entry_price",
    "tier2_entry_price",
    "tier3_entry_price",
    "ideal_buy_zone_low",
    "ideal_buy_zone_high",
    "chase_limit_price",
    "hard_stop_loss",
    "tp1_price",
    "tp2_price",
    "deterministic_rr_ratio",
    "open_t1",
    "effective_entry_price",
    "entry_fill_status",
    "filled_tiers_text",
    "was_buy_zone_filled",
    "outcome_status_10d",
    "period_high_price",
    "period_low_price",
    "latest_close_price",
    "bars_elapsed",
    "net_return_5d_pct",
    "net_return_10d_pct",
    "mfe_10d_pct",
    "mae_10d_pct",
    "is_whipsawed",
    "is_false_negative_miss",
    "created_at",
    "updated_at",
]

FRICTION_MULTIPLIER = 1.005  # 0.5% 雙邊摩擦成本（手續費、證交稅、滑價）
HORIZON_BARS = 10  # 追蹤 T+1 ~ T+10
PULLBACK_FILL_WINDOW = 5  # SASD v6.2.0：三批低接 / Style B 限價單有效 T+1 ~ T+5
FALSE_NEGATIVE_MFE_PCT = 8.0
TIER_WEIGHTS: tuple[tuple[int, float], ...] = ((1, 0.30), (2, 0.40), (3, 0.30))

STRATEGY_ALIGNMENT_2130 = "alignment_2130"
STRATEGY_REBOUND_2200 = "rebound_2200"

CATEGORY_TOP_PICK = "TOP_PICK"
CATEGORY_WATCHLIST = "WATCHLIST"
CATEGORY_AVOID = "AVOID"
CATEGORY_CIO_VETO = "CIO_VETO"

SIGNAL_RIGHT_BREAKOUT = "RIGHT_BREAKOUT"
SIGNAL_STYLE_B_PULLBACK = "STYLE_B_PULLBACK"
GRADE_REJECT_TRAP = "REJECT_TRAP"
GRADE_S_TIER = "S_TIER_SNIPER"

FILL_PENDING = "PENDING"
FILL_T1 = "FILLED_T1"
FILL_PULLBACK = "FILLED_PULLBACK"
FILL_UNFILLED = "UNFILLED_MISSED"
FILL_SKIPPED = "SKIPPED_GAP_TOO_HIGH"

OUTCOME_PENDING = "PENDING"
OUTCOME_TP1 = "TP1_HIT_WIN"
OUTCOME_TP2 = "TP2_HIT_WIN"
OUTCOME_STOP = "STOP_LOSS_HIT"
OUTCOME_TIME_EXIT = "TIME_EXIT_HOLD"
OUTCOME_UNFILLED = "UNFILLED"

_SIGNAL_AUDIT_TABLE_DEF = """
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT
  , signal_date TEXT NOT NULL
  , strategy_id TEXT NOT NULL DEFAULT 'alignment_2130'
  , pick_category TEXT NOT NULL DEFAULT 'TOP_PICK'
  , stock_id TEXT NOT NULL
  , stock_name TEXT NOT NULL
  , sector_name TEXT
  , regime_state TEXT NOT NULL
  , scanner_signal_type TEXT NOT NULL
  , ai_verdict_grade TEXT NOT NULL
  , execution_strategy_type TEXT NOT NULL
  , close_t REAL NOT NULL
  , tier1_entry_price REAL
  , tier2_entry_price REAL
  , tier3_entry_price REAL
  , ideal_buy_zone_low REAL
  , ideal_buy_zone_high REAL
  , chase_limit_price REAL NOT NULL
  , hard_stop_loss REAL NOT NULL
  , tp1_price REAL NOT NULL
  , tp2_price REAL
  , deterministic_rr_ratio REAL NOT NULL
  , open_t1 REAL
  , effective_entry_price REAL
  , entry_fill_status TEXT DEFAULT 'PENDING'
  , filled_tiers_text TEXT DEFAULT ''
  , was_buy_zone_filled INTEGER DEFAULT 0
  , outcome_status_10d TEXT DEFAULT 'PENDING'
  , period_high_price REAL
  , period_low_price REAL
  , latest_close_price REAL
  , latest_price_date TEXT
  , bars_elapsed INTEGER DEFAULT 0
  , net_return_5d_pct REAL
  , net_return_10d_pct REAL
  , mfe_10d_pct REAL
  , mae_10d_pct REAL
  , is_whipsawed INTEGER DEFAULT 0
  , is_false_negative_miss INTEGER DEFAULT 0
  , execution_playbook TEXT
  , entry_tranches_json TEXT
  , red_team_severity TEXT
  , timing_regime TEXT
  , cf_direct_return_10d_pct REAL
  , cf_3tier_return_10d_pct REAL
  , morning_verdict TEXT
  , morning_adjusted_alloc_pct REAL
  , morning_rationale TEXT
  , morning_override INTEGER DEFAULT 0
  , created_at TEXT NOT NULL
  , updated_at TEXT NOT NULL
  , UNIQUE (signal_date, strategy_id, stock_id)
"""

SIGNAL_AUDIT_SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS signal_audit_log (
{_SIGNAL_AUDIT_TABLE_DEF}
);

CREATE INDEX IF NOT EXISTS idx_signal_audit_lookup
    ON signal_audit_log (signal_date, strategy_id, pick_category);

CREATE INDEX IF NOT EXISTS idx_signal_audit_date_grade
    ON signal_audit_log (signal_date, ai_verdict_grade);
"""

_EXPECTED_NEW_COLUMNS: tuple[tuple[str, str], ...] = (
    ("strategy_id", "TEXT NOT NULL DEFAULT 'alignment_2130'"),
    ("pick_category", "TEXT NOT NULL DEFAULT 'TOP_PICK'"),
    ("tier1_entry_price", "REAL"),
    ("tier2_entry_price", "REAL"),
    ("tier3_entry_price", "REAL"),
    ("tp2_price", "REAL"),
    ("filled_tiers_text", "TEXT DEFAULT ''"),
    ("period_high_price", "REAL"),
    ("period_low_price", "REAL"),
    ("latest_close_price", "REAL"),
    ("latest_price_date", "TEXT"),
    ("bars_elapsed", "INTEGER DEFAULT 0"),
    ("execution_playbook", "TEXT"),
    ("entry_tranches_json", "TEXT"),
    ("red_team_severity", "TEXT"),
    ("timing_regime", "TEXT"),
    ("cf_direct_return_10d_pct", "REAL"),
    ("cf_3tier_return_10d_pct", "REAL"),
    ("morning_verdict", "TEXT"),
    ("morning_adjusted_alloc_pct", "REAL"),
    ("morning_rationale", "TEXT"),
    ("morning_override", "INTEGER DEFAULT 0"),
)

_RE_BRACKET_PREFIX = re.compile(r"【[^】]*】")
_RE_NON_PRICE_TOKENS = re.compile(
    r"(?:\d+(?:\.\d+)?\s*%"
    r"|\b\d+\s*MA\b"
    r"|第\s*\d+\s*批"
    r"|\d+\s*[日天週周月季年]"
    r"|\bT\+\d+\b"
    r"|\b0\.(?:236|382|500|618|786)\b)",
    re.IGNORECASE,
)
_RE_PRICE_RANGE = re.compile(r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*[~～\-－至到]\s*(\d+(?:,\d{3})*(?:\.\d+)?)")
_RE_PAREN_PRICE = re.compile(r"[（(]\s*(\d+(?:,\d{3})*(?:\.\d+)?)\s*元?\s*[)）]")
_RE_PLAIN_PRICE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")


def _f(value: Any) -> float | None:
    try:
        if value is None:
            return None
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result else None


def parse_plan_price(
    value: Any,
    *,
    close_ref: float | None = None,
    fallback: float | None = None,
    pick: str = "high",
) -> float | None:
    """從文字或數值解析價格（如 `【第1批 30% 試單】回測 17MA (500.0)` 或 `498.5~502.0`）。

    過濾百分比、均線天數 (`17MA`)、天數 (`60日`)、批次 (`第1批`) 與費波那契比率 (`0.618`)，
    解析失敗或不合理時退回 `fallback`。
    """
    direct = _f(value)
    if direct is not None and direct > 0:
        if close_ref is None or close_ref <= 0 or (close_ref * 0.2 <= direct <= close_ref * 5.0):
            return round(direct, 2)

    if not isinstance(value, str) or not value.strip():
        return round(fallback, 2) if (fallback is not None and fallback > 0) else None

    cleaned = _RE_BRACKET_PREFIX.sub(" ", value)
    cleaned = _RE_NON_PRICE_TOKENS.sub(" ", cleaned)

    def _plausible(num: float) -> bool:
        if num <= 0:
            return False
        if close_ref is not None and close_ref > 0:
            return close_ref * 0.25 <= num <= close_ref * 4.0
        return True

    def _to_float(token: str) -> float | None:
        return _f(token.replace(",", ""))

    # 1. 優先匹配區間格式 `low~high`
    for m in _RE_PRICE_RANGE.finditer(cleaned):
        a, b = _to_float(m.group(1)), _to_float(m.group(2))
        if a is not None and b is not None and _plausible(a) and _plausible(b):
            chosen = max(a, b) if pick == "high" else (min(a, b) if pick == "low" else (a + b) / 2.0)
            return round(chosen, 2)

    # 2. 次優先：括號內明確標示價位 `(500.0)` / `（500.0元）`
    for m in _RE_PAREN_PRICE.finditer(cleaned):
        num = _to_float(m.group(1))
        if num is not None and _plausible(num):
            return round(num, 2)

    # 3. 最後取文字中第一個合理價位
    for m in _RE_PLAIN_PRICE.finditer(cleaned):
        num = _to_float(m.group(0))
        if num is not None and _plausible(num):
            return round(num, 2)

    return round(fallback, 2) if (fallback is not None and fallback > 0) else None


def _ret_pct(exit_price: float, entry_price: float) -> float:
    return round((exit_price - entry_price) / entry_price * 100.0, 4)


def _walk_path(
    bars: Sequence[Mapping[str, Any]],
    entry_price: float,
    hard_stop: float,
    tp1: float,
    *,
    bars_before_entry: int,
    tp2: float | None = None,
) -> dict[str, Any]:
    """自成交日起逐日走停損優先路徑。`bars` 為成交日(含)起至 T+10 的 K 線。"""
    outcome = OUTCOME_TIME_EXIT
    exit_price: float | None = None
    exit_day: int | None = None  # 以 T+N 計
    whipsawed = 0
    mfe_high = entry_price
    mae_low = entry_price
    valid_tp2 = tp2 if (tp2 is not None and tp2 > tp1) else None

    for idx, bar in enumerate(bars):
        high = float(bar["high"])
        low = float(bar["low"])
        mfe_high = max(mfe_high, high)
        mae_low = min(mae_low, low)
        day_no = bars_before_entry + idx + 1  # T+N

        # 鐵律 2：同日同時碰到停損與停利 → 悲觀認定停損
        if low <= hard_stop:
            outcome = OUTCOME_STOP
            exit_price = hard_stop
            exit_day = day_no
            if max((float(b["high"]) for b in bars[idx + 1:]), default=0.0) >= tp1:
                whipsawed = 1
            break
        if high >= tp1:
            outcome = OUTCOME_TP1
            exit_price = tp1  # 保守口徑：勝率與獲利因子鎖定 TP1 出場報酬
            exit_day = day_no
            # SASD v6.2.0：觸及 TP1 後持續沿路徑觀察至 T+10 是否進一步觸及 TP2
            if valid_tp2 is not None:
                tp2_max = max((float(b["high"]) for b in bars[idx:]), default=0.0)
                if tp2_max >= valid_tp2:
                    outcome = OUTCOME_TP2
                    mfe_high = max(mfe_high, tp2_max)
            break

    if exit_price is None and bars:
        exit_price = float(bars[-1]["close"])
        exit_day = bars_before_entry + len(bars)

    return {
        "outcome": outcome,
        "exit_price": exit_price,
        "exit_day": exit_day,
        "whipsawed": whipsawed,
        "mfe_pct": _ret_pct(mfe_high, entry_price),
        "mae_pct": _ret_pct(mae_low, entry_price),
    }


def _format_filled_tiers_text(filled_tiers: Sequence[tuple[int, float, float]]) -> str:
    if not filled_tiers:
        return ""
    nums = "+".join(str(t_no) for t_no, _, _ in filled_tiers)
    total_pct = int(round(sum(w for _, w, _ in filled_tiers) * 100))
    return f"第{nums}批({total_pct}%)"


def _parse_entry_tranches_json(raw: Any) -> list[dict[str, Any]]:
    if not raw:
        return []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str):
        try:
            loaded = json.loads(raw)
            items = loaded if isinstance(loaded, list) else []
        except (json.JSONDecodeError, ValueError):
            return []
    else:
        return []
    out: list[dict[str, Any]] = []
    for idx, it in enumerate(items[:3], start=1):
        if not isinstance(it, Mapping):
            continue
        px = _f(it.get("limit_price_twd") or it.get("price"))
        wt = _f(it.get("weight_pct"))
        if px is None or px <= 0 or wt is None or wt <= 0:
            continue
        out.append(
            {
                "tranche_no": int(it.get("tranche_no") or idx),
                "order_type": str(it.get("order_type") or "LIMIT_PULLBACK").strip().upper(),
                "limit_price_twd": px,
                "weight": wt / 100.0 if wt > 1.0 else wt,
            }
        )
    return out


def _compute_counterfactual_returns(
    bars: Sequence[Mapping[str, Any]],
    *,
    open_t1: float,
    close_t: float,
    chase_limit: float,
    hard_stop: float,
    tp1: float,
    tp2: float | None,
    legacy_tiers: Sequence[tuple[int, float, float]],
) -> tuple[float | None, float | None]:
    """0-Token Counterfactual Settlement: compute (cf_direct_10d, cf_3tier_10d) with identical SL/TP1/TP2."""
    if not bars or open_t1 <= 0 or hard_stop <= 0 or tp1 <= 0:
        return (None, None)
    cf_direct: float | None = None
    eff_chase = max(chase_limit, round(close_t * 1.015, 2)) if close_t > 0 else chase_limit
    if open_t1 <= eff_chase:
        d_entry = round(open_t1 * FRICTION_MULTIPLIER, 2)
    elif float(bars[0]["low"]) <= eff_chase:
        d_entry = round(eff_chase * FRICTION_MULTIPLIER, 2)
    else:
        d_entry = None
    if d_entry is not None and d_entry > hard_stop:
        w = _walk_path(bars, d_entry, hard_stop, tp1, bars_before_entry=0, tp2=tp2)
        if w["exit_price"] is not None and (w["outcome"] != OUTCOME_TIME_EXIT or len(bars) >= HORIZON_BARS):
            cf_direct = _ret_pct(w["exit_price"], d_entry)

    cf_3tier: float | None = None
    tiers = list(legacy_tiers)
    if not tiers and close_t > 0:
        tiers = [
            (1, 0.30, round(close_t * 0.985, 2)),
            (2, 0.40, round(close_t * 0.96, 2)),
            (3, 0.30, round(close_t * 0.935, 2)),
        ]
    filled: dict[int, tuple[float, float]] = {}
    first_idx: int | None = None
    ex_p: float | None = None
    oc = OUTCOME_TIME_EXIT
    for idx, bar in enumerate(bars):
        op, hi, lo = float(bar["open"]), float(bar["high"]), float(bar["low"])
        if idx < PULLBACK_FILL_WINDOW:
            for t_no, w_t, lim_p in tiers:
                if t_no not in filled and lo <= lim_p:
                    filled[t_no] = (w_t, min(op, lim_p))
                    if first_idx is None:
                        first_idx = idx
        if first_idx is None:
            continue
        if lo <= hard_stop:
            ex_p = hard_stop
            oc = OUTCOME_STOP
            break
        if hi >= tp1:
            ex_p = tp1
            oc = OUTCOME_TP1
            break
    if first_idx is not None and filled:
        w_sum = sum(v[0] for v in filled.values())
        e_p = round(sum(v[0] * v[1] for v in filled.values()) / w_sum * FRICTION_MULTIPLIER, 2)
        if ex_p is None and len(bars) >= HORIZON_BARS:
            ex_p = float(bars[-1]["close"])
        if ex_p is not None and (oc != OUTCOME_TIME_EXIT or len(bars) >= HORIZON_BARS):
            cf_3tier = _ret_pct(ex_p, e_p)
    return (cf_direct, cf_3tier)


def evaluate_forward_path(
    signal: Mapping[str, Any],
    forward_bars: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """依三條鐵律與三階低接規則計算單筆訊號的事後績效。

    `forward_bars`：T+1 起升冪的日 K（open/high/low/close）。回傳可直接寫入
    `signal_audit_log` 對應欄位之 dict。資料不足以完成成交判定時回傳 PENDING。
    """
    bars = list(forward_bars)[:HORIZON_BARS]
    result: dict[str, Any] = {
        "open_t1": None,
        "effective_entry_price": None,
        "entry_fill_status": FILL_PENDING,
        "filled_tiers_text": "",
        "was_buy_zone_filled": 0,
        "outcome_status_10d": OUTCOME_PENDING,
        "period_high_price": None,
        "period_low_price": None,
        "latest_close_price": None,
        "latest_price_date": None,
        "bars_elapsed": len(bars),
        "net_return_5d_pct": None,
        "net_return_10d_pct": None,
        "mfe_10d_pct": None,
        "mae_10d_pct": None,
        "is_whipsawed": 0,
        "is_false_negative_miss": 0,
        "cf_direct_return_10d_pct": None,
        "cf_3tier_return_10d_pct": None,
    }
    if not bars:
        return result

    open_t1 = float(bars[0]["open"])
    result["open_t1"] = open_t1
    result["period_high_price"] = round(max(float(b["high"]) for b in bars), 2)
    result["period_low_price"] = round(min(float(b["low"]) for b in bars), 2)
    result["latest_close_price"] = round(float(bars[-1]["close"]), 2)
    result["latest_price_date"] = bars[-1].get("date")

    signal_type = str(signal.get("scanner_signal_type") or "")
    grade = str(signal.get("ai_verdict_grade") or "")
    category = str(signal.get("pick_category") or "").upper()
    chase_limit = float(signal["chase_limit_price"])
    hard_stop = float(signal["hard_stop_loss"])
    tp1 = float(signal["tp1_price"])
    tp2 = _f(signal.get("tp2_price"))
    if tp2 is not None and tp2 <= tp1:
        tp2 = None
    is_reject = grade == GRADE_REJECT_TRAP or category in (CATEGORY_AVOID, CATEGORY_CIO_VETO)
    playbook = str(signal.get("execution_playbook") or signal.get("execution_strategy_type") or "").strip().upper()
    custom_tranches = _parse_entry_tranches_json(signal.get("entry_tranches_json"))

    tier_defs: list[tuple[int, float, float]] = []
    for tier_no, weight in TIER_WEIGHTS:
        tp_val = _f(signal.get(f"tier{tier_no}_entry_price"))
        if tp_val is not None and tp_val > 0:
            tier_defs.append((tier_no, weight, tp_val))

    if not is_reject and category in ("", CATEGORY_TOP_PICK):
        cf_dir, cf_3t = _compute_counterfactual_returns(
            bars,
            open_t1=open_t1,
            close_t=_f(signal.get("close_t")) or open_t1,
            chase_limit=chase_limit,
            hard_stop=hard_stop,
            tp1=tp1,
            tp2=tp2,
            legacy_tiers=tier_defs,
        )
        result["cf_direct_return_10d_pct"] = cf_dir
        result["cf_3tier_return_10d_pct"] = cf_3t

    entry_idx: int | None = None
    entry_price: float | None = None

    if is_reject:
        # 鐵律 3：淘汰/CIO否決股以 Open_{T+1} * 1.005 為假設成本追蹤錯殺
        entry_idx = 0
        entry_price = round(open_t1 * FRICTION_MULTIPLIER, 2)
        result["entry_fill_status"] = FILL_T1
    elif playbook == "DIRECT_MARKET_ENTRY":
        eff_lim = custom_tranches[0]["limit_price_twd"] if custom_tranches else chase_limit
        if open_t1 <= eff_lim:
            entry_idx = 0
            entry_price = round(open_t1 * FRICTION_MULTIPLIER, 2)
            result["entry_fill_status"] = FILL_T1
            result["was_buy_zone_filled"] = 1
            result["filled_tiers_text"] = f"T1({round(open_t1, 2)})"
        elif float(bars[0]["low"]) <= eff_lim:
            entry_idx = 0
            entry_price = round(eff_lim * FRICTION_MULTIPLIER, 2)
            result["entry_fill_status"] = FILL_T1
            result["was_buy_zone_filled"] = 1
            result["filled_tiers_text"] = f"T1({round(eff_lim, 2)})"
        else:
            result["entry_fill_status"] = FILL_SKIPPED
            result["outcome_status_10d"] = OUTCOME_UNFILLED
            return result
    elif custom_tranches or (signal_type == SIGNAL_STYLE_B_PULLBACK and tier_defs):
        # SASD v6.2 / v7.0：彈性 1~3 批（支援自訂權重與首批 OPEN_OR_LIMIT ＋ 後續 LIMIT_PULLBACK）
        active_tranches: list[tuple[int, float, float, str]] = (
            [
                (tr["tranche_no"], tr["weight"], tr["limit_price_twd"], tr["order_type"])
                for tr in custom_tranches
            ]
            if custom_tranches
            else [(t_no, w, lim_p, "LIMIT_PULLBACK") for t_no, w, lim_p in tier_defs]
        )
        filled_map: dict[int, tuple[int, float, float]] = {}  # tier_no -> (tier_no, weight, fill_price)
        outcome = OUTCOME_TIME_EXIT
        exit_price: float | None = None
        exit_day: int | None = None
        whipsawed = 0
        mfe_high: float | None = None
        mae_low: float | None = None

        for idx, bar in enumerate(bars):
            open_p = float(bar["open"])
            high_p = float(bar["high"])
            low_p = float(bar["low"])
            day_no = idx + 1

            # T+1 ~ T+5 檢查未成交批次是否觸價成交
            if idx < PULLBACK_FILL_WINDOW:
                for tier_no, weight, limit_p, order_type in active_tranches:
                    if tier_no in filled_map:
                        continue
                    if order_type == "OPEN_OR_LIMIT" and idx == 0:
                        if open_p <= limit_p:
                            filled_map[tier_no] = (tier_no, weight, open_p)
                            if entry_idx is None:
                                entry_idx = idx
                        elif low_p <= limit_p:
                            filled_map[tier_no] = (tier_no, weight, limit_p)
                            if entry_idx is None:
                                entry_idx = idx
                    elif low_p <= limit_p:
                        fill_p = min(open_p, limit_p)
                        filled_map[tier_no] = (tier_no, weight, fill_p)
                        if entry_idx is None:
                            entry_idx = idx

            if entry_idx is None:
                continue

            # 已有倉位：以當下所有已成交批次計算加權均價（含 0.5% 摩擦成本）
            ordered_fills = [filled_map[k] for k in sorted(filled_map)]
            w_sum = sum(w for _, w, _ in ordered_fills)
            raw_avg = sum(w * p for _, w, p in ordered_fills) / w_sum
            entry_price = round(raw_avg * FRICTION_MULTIPLIER, 2)

            if mfe_high is None:
                mfe_high = max(entry_price, high_p)
                mae_low = min(entry_price, low_p)
            else:
                mfe_high = max(mfe_high, high_p)
                mae_low = min(mae_low, low_p)

            # 鐵律 2：停損優先悲觀認定
            if low_p <= hard_stop:
                outcome = OUTCOME_STOP
                exit_price = hard_stop
                exit_day = day_no
                if max((float(b["high"]) for b in bars[idx + 1:]), default=0.0) >= tp1:
                    whipsawed = 1
                break
            if high_p >= tp1:
                outcome = OUTCOME_TP1
                exit_price = tp1  # 保守口徑鎖定 TP1
                exit_day = day_no
                if tp2 is not None:
                    tp2_max = max((float(b["high"]) for b in bars[idx:]), default=0.0)
                    if tp2_max >= tp2:
                        outcome = OUTCOME_TP2
                        mfe_high = max(mfe_high, tp2_max)
                break

        if entry_idx is None:
            if len(bars) < PULLBACK_FILL_WINDOW:
                return result  # 尚未滿 5 日，仍待回填（但保留期間高低價）
            result["entry_fill_status"] = FILL_UNFILLED
            result["outcome_status_10d"] = OUTCOME_UNFILLED
            hypo_entry = round(open_t1 * FRICTION_MULTIPLIER, 2)
            hypo = _walk_path(bars, hypo_entry, hard_stop, tp1, bars_before_entry=0, tp2=tp2)
            if hypo["exit_price"] is not None and (
                hypo["outcome"] != OUTCOME_TIME_EXIT or len(bars) >= HORIZON_BARS
            ):
                result["net_return_10d_pct"] = _ret_pct(hypo["exit_price"], hypo_entry)
                result["mfe_10d_pct"] = hypo["mfe_pct"]
                result["mae_10d_pct"] = hypo["mae_pct"]
            return result

        assert entry_price is not None and mfe_high is not None and mae_low is not None
        ordered_fills = [filled_map[k] for k in sorted(filled_map)]
        result["entry_fill_status"] = FILL_PULLBACK
        result["was_buy_zone_filled"] = 1
        result["filled_tiers_text"] = _format_filled_tiers_text(ordered_fills)
        result["effective_entry_price"] = entry_price

        if exit_price is None:
            exit_price = float(bars[-1]["close"])
            exit_day = len(bars)

        finished = outcome != OUTCOME_TIME_EXIT or len(bars) >= HORIZON_BARS
        result["outcome_status_10d"] = outcome if finished else OUTCOME_PENDING
        result["mfe_10d_pct"] = _ret_pct(mfe_high, entry_price)
        result["mae_10d_pct"] = _ret_pct(mae_low, entry_price)
        result["is_whipsawed"] = whipsawed
        if finished:
            result["net_return_10d_pct"] = _ret_pct(exit_price, entry_price)
        if outcome != OUTCOME_TIME_EXIT and exit_day is not None and exit_day <= 5:
            result["net_return_5d_pct"] = _ret_pct(exit_price, entry_price)
        elif len(bars) >= 5 and entry_idx <= 4:
            result["net_return_5d_pct"] = _ret_pct(float(bars[4]["close"]), entry_price)
        return result
    elif signal_type == SIGNAL_STYLE_B_PULLBACK:
        zone_high = _f(signal.get("ideal_buy_zone_high"))
        if zone_high is None:
            zone_high = chase_limit
        window = bars[:PULLBACK_FILL_WINDOW]
        for idx, bar in enumerate(window):
            if float(bar["low"]) <= zone_high:
                entry_idx = idx
                entry_price = round(min(float(bar["open"]), zone_high) * FRICTION_MULTIPLIER, 2)
                result["entry_fill_status"] = FILL_PULLBACK
                result["was_buy_zone_filled"] = 1
                break
        if entry_idx is None:
            if len(window) < PULLBACK_FILL_WINDOW:
                return result  # 尚未滿 5 日，仍待回填
            result["entry_fill_status"] = FILL_UNFILLED
            result["outcome_status_10d"] = OUTCOME_UNFILLED
            # 逆向選擇檢驗：未成交者以 Open_{T+1} 假設進場之報酬（僅供統計，不計入實盤損益）
            hypo_entry = round(open_t1 * FRICTION_MULTIPLIER, 2)
            hypo = _walk_path(bars, hypo_entry, hard_stop, tp1, bars_before_entry=0, tp2=tp2)
            if hypo["exit_price"] is not None and (
                hypo["outcome"] != OUTCOME_TIME_EXIT or len(bars) >= HORIZON_BARS
            ):
                result["net_return_10d_pct"] = _ret_pct(hypo["exit_price"], hypo_entry)
                result["mfe_10d_pct"] = hypo["mfe_pct"]
                result["mae_10d_pct"] = hypo["mae_pct"]
            return result
    else:  # RIGHT_BREAKOUT
        if open_t1 <= chase_limit:
            entry_idx = 0
            entry_price = round(open_t1 * FRICTION_MULTIPLIER, 2)
            result["entry_fill_status"] = FILL_T1
        elif float(bars[0]["low"]) <= chase_limit:
            entry_idx = 0
            entry_price = round(chase_limit * FRICTION_MULTIPLIER, 2)
            result["entry_fill_status"] = FILL_T1
        else:
            result["entry_fill_status"] = FILL_SKIPPED
            result["outcome_status_10d"] = OUTCOME_UNFILLED
            return result

    assert entry_idx is not None and entry_price is not None
    result["effective_entry_price"] = entry_price
    path_bars = bars[entry_idx:]
    walk = _walk_path(path_bars, entry_price, hard_stop, tp1, bars_before_entry=entry_idx, tp2=tp2)

    result["outcome_status_10d"] = walk["outcome"]
    result["mfe_10d_pct"] = walk["mfe_pct"]
    result["mae_10d_pct"] = walk["mae_pct"]
    result["is_whipsawed"] = walk["whipsawed"]

    finished = walk["outcome"] != OUTCOME_TIME_EXIT or len(bars) >= HORIZON_BARS
    if not finished:
        result["outcome_status_10d"] = OUTCOME_PENDING

    if walk["exit_price"] is not None and finished:
        # 觸發停損／停利即鎖定報酬，不以第 10 日收盤美化
        result["net_return_10d_pct"] = _ret_pct(walk["exit_price"], entry_price)

    # T+5 報酬：若 T+5 前已出場則鎖定出場報酬，否則取第 5 根收盤
    if walk["outcome"] != OUTCOME_TIME_EXIT and walk["exit_day"] is not None and walk["exit_day"] <= 5:
        result["net_return_5d_pct"] = _ret_pct(walk["exit_price"], entry_price)
    elif len(bars) >= 5 and entry_idx <= 4:
        result["net_return_5d_pct"] = _ret_pct(float(bars[4]["close"]), entry_price)

    if is_reject and finished:
        never_stopped = walk["outcome"] != OUTCOME_STOP
        hit_big = walk["outcome"] in (OUTCOME_TP1, OUTCOME_TP2) or walk["mfe_pct"] >= FALSE_NEGATIVE_MFE_PCT
        result["is_false_negative_miss"] = 1 if (never_stopped and hit_big) else 0

    return result


BarsFetcher = Callable[[str, str], Sequence[Mapping[str, Any]]]

_UPDATE_COLUMNS = (
    "open_t1",
    "effective_entry_price",
    "entry_fill_status",
    "filled_tiers_text",
    "was_buy_zone_filled",
    "outcome_status_10d",
    "period_high_price",
    "period_low_price",
    "latest_close_price",
    "latest_price_date",
    "bars_elapsed",
    "net_return_5d_pct",
    "net_return_10d_pct",
    "mfe_10d_pct",
    "mae_10d_pct",
    "is_whipsawed",
    "is_false_negative_miss",
    "cf_direct_return_10d_pct",
    "cf_3tier_return_10d_pct",
)


class SignalAuditStore:
    """`signal_audit_log` 的存取、盤後回填與週報統計。"""

    def __init__(self, db_path: str | Path = DEFAULT_AUDIT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._memory_conn: sqlite3.Connection | None = None
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        if str(self.db_path) == ":memory:":
            if self._memory_conn is None:
                self._memory_conn = sqlite3.connect(":memory:")
                self._memory_conn.row_factory = sqlite3.Row
            return self._memory_conn
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _backup_before_migration(self) -> Path | None:
        if str(self.db_path) == ":memory:" or not self.db_path.is_file():
            return None
        stamp = datetime.now().strftime("%Y%m%d")
        backup_path = self.db_path.with_name(f"{self.db_path.name}.bak_{stamp}")
        if backup_path.exists():
            stamp_full = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = self.db_path.with_name(f"{self.db_path.name}.bak_{stamp_full}")
        shutil.copy2(self.db_path, backup_path)
        logger.info("Backed up legacy signal_audit DB before v6.2 migration: %s", backup_path)
        return backup_path

    def _ensure_schema(self) -> None:
        conn = self._connect()
        with closing(conn) if str(self.db_path) != ":memory:" else _noclose(conn):
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'signal_audit_log'"
            ).fetchone()
            if not exists:
                conn.executescript(SIGNAL_AUDIT_SCHEMA_SQL)
                conn.commit()
                return

            existing_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(signal_audit_log)").fetchall()
            }
            if "strategy_id" not in existing_cols:
                # 舊版 v5.4 表（UNIQUE(signal_date, stock_id)）需備份後單一交易重建遷移至 v6.2
                self._backup_before_migration()
                legacy_cols = [
                    "audit_id",
                    "signal_date",
                    "stock_id",
                    "stock_name",
                    "sector_name",
                    "regime_state",
                    "scanner_signal_type",
                    "ai_verdict_grade",
                    "execution_strategy_type",
                    "close_t",
                    "ideal_buy_zone_low",
                    "ideal_buy_zone_high",
                    "chase_limit_price",
                    "hard_stop_loss",
                    "tp1_price",
                    "deterministic_rr_ratio",
                    "open_t1",
                    "effective_entry_price",
                    "entry_fill_status",
                    "was_buy_zone_filled",
                    "outcome_status_10d",
                    "net_return_5d_pct",
                    "net_return_10d_pct",
                    "mfe_10d_pct",
                    "mae_10d_pct",
                    "is_whipsawed",
                    "is_false_negative_miss",
                    "created_at",
                    "updated_at",
                ]
                copy_cols = [c for c in legacy_cols if c in existing_cols]
                col_list = ", ".join(copy_cols)
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute("DROP TABLE IF EXISTS signal_audit_log_v62")
                    conn.execute(f"CREATE TABLE signal_audit_log_v62 ({_SIGNAL_AUDIT_TABLE_DEF})")
                    conn.execute(
                        f"""
                        INSERT INTO signal_audit_log_v62 (
                            {col_list}
                            , strategy_id
                            , pick_category
                            , bars_elapsed
                        )
                        SELECT
                            {col_list}
                            , '{STRATEGY_ALIGNMENT_2130}'
                            , CASE
                                WHEN ai_verdict_grade = '{GRADE_REJECT_TRAP}' THEN '{CATEGORY_AVOID}'
                                ELSE '{CATEGORY_TOP_PICK}'
                              END
                            , CASE
                                WHEN outcome_status_10d IS NOT NULL AND outcome_status_10d != '{OUTCOME_PENDING}' THEN {HORIZON_BARS}
                                ELSE 0
                              END
                        FROM signal_audit_log
                        """
                    )
                    conn.execute("DROP TABLE signal_audit_log")
                    conn.execute("ALTER TABLE signal_audit_log_v62 RENAME TO signal_audit_log")
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_signal_audit_lookup "
                        "ON signal_audit_log (signal_date, strategy_id, pick_category)"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_signal_audit_date_grade "
                        "ON signal_audit_log (signal_date, ai_verdict_grade)"
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                return

            # 已是 v6.2+ 結構：防禦性補齊可能缺少的新欄位與索引
            for col_name, col_def in _EXPECTED_NEW_COLUMNS:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE signal_audit_log ADD COLUMN {col_name} {col_def}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_signal_audit_lookup "
                "ON signal_audit_log (signal_date, strategy_id, pick_category)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_signal_audit_date_grade "
                "ON signal_audit_log (signal_date, ai_verdict_grade)"
            )
            conn.commit()

    @staticmethod
    def _now() -> str:
        return datetime.now().isoformat(timespec="seconds")

    def record_signal(self, signal: Mapping[str, Any]) -> None:
        """寫入（或更新未回填的）訊號；同 (signal_date, strategy_id, stock_id) 不重複。"""
        now = self._now()
        strategy_id = str(signal.get("strategy_id") or STRATEGY_ALIGNMENT_2130).strip() or STRATEGY_ALIGNMENT_2130
        grade = str(signal["ai_verdict_grade"])
        default_category = CATEGORY_AVOID if grade == GRADE_REJECT_TRAP else CATEGORY_TOP_PICK
        pick_category = str(signal.get("pick_category") or default_category).strip().upper() or default_category
        conn = self._connect()
        with closing(conn) if str(self.db_path) != ":memory:" else _noclose(conn):
            conn.execute(
                """
                INSERT INTO signal_audit_log (
                    signal_date
                    , strategy_id
                    , pick_category
                    , stock_id
                    , stock_name
                    , sector_name
                    , regime_state
                    , scanner_signal_type
                    , ai_verdict_grade
                    , execution_strategy_type
                    , close_t
                    , tier1_entry_price
                    , tier2_entry_price
                    , tier3_entry_price
                    , ideal_buy_zone_low
                    , ideal_buy_zone_high
                    , chase_limit_price
                    , hard_stop_loss
                    , tp1_price
                    , tp2_price
                    , deterministic_rr_ratio
                    , execution_playbook
                    , entry_tranches_json
                    , red_team_severity
                    , timing_regime
                    , created_at
                    , updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (signal_date, strategy_id, stock_id) DO UPDATE SET
                    pick_category = excluded.pick_category
                    , stock_name = excluded.stock_name
                    , sector_name = COALESCE(excluded.sector_name, signal_audit_log.sector_name)
                    , regime_state = excluded.regime_state
                    , scanner_signal_type = excluded.scanner_signal_type
                    , ai_verdict_grade = excluded.ai_verdict_grade
                    , execution_strategy_type = excluded.execution_strategy_type
                    , close_t = excluded.close_t
                    , tier1_entry_price = CASE WHEN excluded.entry_tranches_json IS NOT NULL
                        THEN excluded.tier1_entry_price
                        ELSE COALESCE(excluded.tier1_entry_price, signal_audit_log.tier1_entry_price) END
                    , tier2_entry_price = CASE WHEN excluded.entry_tranches_json IS NOT NULL
                        THEN excluded.tier2_entry_price
                        ELSE COALESCE(excluded.tier2_entry_price, signal_audit_log.tier2_entry_price) END
                    , tier3_entry_price = CASE WHEN excluded.entry_tranches_json IS NOT NULL
                        THEN excluded.tier3_entry_price
                        ELSE COALESCE(excluded.tier3_entry_price, signal_audit_log.tier3_entry_price) END
                    , ideal_buy_zone_low = CASE WHEN excluded.entry_tranches_json IS NOT NULL
                        THEN excluded.ideal_buy_zone_low
                        ELSE COALESCE(excluded.ideal_buy_zone_low, signal_audit_log.ideal_buy_zone_low) END
                    , ideal_buy_zone_high = CASE WHEN excluded.entry_tranches_json IS NOT NULL
                        THEN excluded.ideal_buy_zone_high
                        ELSE COALESCE(excluded.ideal_buy_zone_high, signal_audit_log.ideal_buy_zone_high) END
                    , chase_limit_price = excluded.chase_limit_price
                    , hard_stop_loss = excluded.hard_stop_loss
                    , tp1_price = excluded.tp1_price
                    , tp2_price = COALESCE(excluded.tp2_price, signal_audit_log.tp2_price)
                    , deterministic_rr_ratio = excluded.deterministic_rr_ratio
                    , execution_playbook = COALESCE(excluded.execution_playbook, signal_audit_log.execution_playbook)
                    , entry_tranches_json = COALESCE(excluded.entry_tranches_json, signal_audit_log.entry_tranches_json)
                    , red_team_severity = COALESCE(excluded.red_team_severity, signal_audit_log.red_team_severity)
                    , timing_regime = COALESCE(excluded.timing_regime, signal_audit_log.timing_regime)
                    , updated_at = excluded.updated_at
                """,
                (
                    str(signal["signal_date"]),
                    strategy_id,
                    pick_category,
                    str(signal["stock_id"]),
                    str(signal.get("stock_name") or signal["stock_id"]),
                    signal.get("sector_name"),
                    str(signal.get("regime_state") or "YELLOW_ROTATION"),
                    str(signal["scanner_signal_type"]),
                    grade,
                    str(signal.get("execution_strategy_type") or "NO_TRADE"),
                    float(signal["close_t"]),
                    _f(signal.get("tier1_entry_price")),
                    _f(signal.get("tier2_entry_price")),
                    _f(signal.get("tier3_entry_price")),
                    _f(signal.get("ideal_buy_zone_low")),
                    _f(signal.get("ideal_buy_zone_high")),
                    float(signal["chase_limit_price"]),
                    float(signal["hard_stop_loss"]),
                    float(signal["tp1_price"]),
                    _f(signal.get("tp2_price")),
                    float(_f(signal.get("deterministic_rr_ratio")) or 0.0),
                    signal.get("execution_playbook"),
                    signal.get("entry_tranches_json"),
                    signal.get("red_team_severity"),
                    signal.get("timing_regime"),
                    now,
                    now,
                ),
            )
            conn.commit()

    def backfill_pending(self, bars_fetcher: BarsFetcher) -> int:
        """回填尚未結算或仍在 T+1~T+10 觀察視窗內的訊號。"""
        conn = self._connect()
        updated = 0
        recent_cutoff = (datetime.now() - timedelta(days=35)).strftime("%Y-%m-%d")
        with closing(conn) if str(self.db_path) != ":memory:" else _noclose(conn):
            rows = conn.execute(
                """
                SELECT * FROM signal_audit_log
                WHERE outcome_status_10d = ?
                   OR entry_fill_status = ?
                   OR (COALESCE(bars_elapsed, 0) < ? AND signal_date >= ?)
                """,
                (OUTCOME_PENDING, FILL_PENDING, HORIZON_BARS, recent_cutoff),
            ).fetchall()
            for row in rows:
                try:
                    bars = bars_fetcher(row["stock_id"], row["signal_date"])
                except Exception:
                    logger.exception("audit backfill fetch failed: %s", row["stock_id"])
                    continue
                if not bars:
                    continue
                result = evaluate_forward_path(dict(row), bars)
                sets = ", ".join(f"{c} = ?" for c in _UPDATE_COLUMNS)
                conn.execute(
                    f"UPDATE signal_audit_log SET {sets}, updated_at = ? WHERE audit_id = ?",
                    (*[result[c] for c in _UPDATE_COLUMNS], self._now(), row["audit_id"]),
                )
                updated += 1
            conn.commit()
        return updated

    def build_weekly_summary(self) -> dict[str, Any]:
        """產出系統健康度週報：獲利因子、逆向選擇 Delta、AI 錯殺率與調整建議。"""
        conn = self._connect()
        with closing(conn) if str(self.db_path) != ":memory:" else _noclose(conn):
            rows = [dict(r) for r in conn.execute("SELECT * FROM signal_audit_log").fetchall()]

        def _is_avoid(r: Mapping[str, Any]) -> bool:
            return r.get("ai_verdict_grade") == GRADE_REJECT_TRAP or str(r.get("pick_category") or "").upper() == CATEGORY_AVOID

        def _is_watchlist(r: Mapping[str, Any]) -> bool:
            return str(r.get("pick_category") or "").upper() == CATEGORY_WATCHLIST

        settled = [
            r for r in rows
            if not _is_avoid(r)
            and not _is_watchlist(r)
            and r["entry_fill_status"] in (FILL_T1, FILL_PULLBACK)
            and r["outcome_status_10d"] in (OUTCOME_TP1, OUTCOME_TP2, OUTCOME_STOP, OUTCOME_TIME_EXIT)
            and r["net_return_10d_pct"] is not None
        ]
        returns = [r["net_return_10d_pct"] for r in settled]
        gains = sum(x for x in returns if x > 0)
        losses = abs(sum(x for x in returns if x < 0))
        profit_factor = (gains / losses) if losses > 0 else (None if gains == 0 else float("inf"))

        def _win_rate(items: list[dict[str, Any]]) -> float | None:
            vals = [r["net_return_10d_pct"] for r in items if r["net_return_10d_pct"] is not None]
            return (sum(1 for v in vals if v > 0) / len(vals)) if vals else None

        filled_pullback = [r for r in settled if r["entry_fill_status"] == FILL_PULLBACK]
        unfilled = [
            r for r in rows
            if not _is_avoid(r) and not _is_watchlist(r) and r["entry_fill_status"] == FILL_UNFILLED
        ]
        filled_wr = _win_rate(filled_pullback)
        unfilled_wr = _win_rate(unfilled)
        adverse_delta = (
            unfilled_wr - filled_wr if filled_wr is not None and unfilled_wr is not None else None
        )

        rejects = [
            r for r in rows
            if _is_avoid(r) and r["outcome_status_10d"] != OUTCOME_PENDING
        ]
        fn_rate = (
            sum(r["is_false_negative_miss"] for r in rejects) / len(rejects) if rejects else None
        )

        s_tier = [r for r in settled if r["ai_verdict_grade"] == GRADE_S_TIER]
        s_stop_rate = (
            sum(1 for r in s_tier if r["outcome_status_10d"] == OUTCOME_STOP) / len(s_tier)
            if s_tier else None
        )

        suggestions: list[str] = []
        if adverse_delta is not None and adverse_delta > 0.10:
            suggestions.append("未成交標的勝率顯著高於低接成交者，建議將 ideal_buy_zone_high 由 MA17+0.4ATR 放寬至 MA17+0.6ATR。")
        if fn_rate is not None and fn_rate > 0.30:
            suggestions.append("AI 錯殺率 > 30%，建議放寬 Prompt 空頭審計標準。")
        if s_stop_rate is not None and s_stop_rate > 0.35:
            suggestions.append("S_TIER_SNIPER 停損率 > 35%，建議收緊微結構過濾。")
        if profit_factor is not None and profit_factor < 2.0:
            suggestions.append("實戰獲利因子低於目標 2.0，請檢視停損與目標價設定。")

        return {
            "settled_trades": len(settled),
            "profit_factor": profit_factor,
            "filled_win_rate": filled_wr,
            "unfilled_hypothetical_win_rate": unfilled_wr,
            "adverse_selection_delta": adverse_delta,
            "false_negative_rate": fn_rate,
            "s_tier_stop_rate": s_stop_rate,
            "suggestions": suggestions,
        }

    def fetch_all_rows(self) -> list[dict[str, Any]]:
        """依 `signal_date DESC, strategy_id ASC, stock_id ASC` 回傳完整審計表列。"""
        conn = self._connect()
        with closing(conn) if str(self.db_path) != ":memory:" else _noclose(conn):
            rows = conn.execute(
                "SELECT * FROM signal_audit_log ORDER BY signal_date DESC, strategy_id ASC, stock_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def sync_to_gsheet(
        self,
        *,
        spreadsheet_id: str | None = None,
        credentials_path: str | None = None,
        tab_name: str = SIGNAL_AUDIT_GSHEET_TAB,
    ) -> int:
        """將 `signal_audit_log` 增量／全表同步至 Google Sheets 專屬分頁（預設 `Signal_Audit_Log`）。"""
        rows = self.fetch_all_rows()
        if not rows:
            return 0
        creds = (
            credentials_path
            if credentials_path is not None
            else os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
        )
        if creds and Path(creds).is_file():
            pass
        elif Path("certs/sheetbot.json").is_file():
            creds = "certs/sheetbot.json"
        elif Path("sheetbot.json").is_file():
            creds = "sheetbot.json"
        sheet_id = (
            spreadsheet_id
            if spreadsheet_id is not None
            else os.getenv("GSHEET_SPREADSHEET_ID", "").strip()
        )
        if not creds or not sheet_id:
            return 0

        try:
            import gspread

            gc = gspread.service_account(filename=creds)
            sh = gc.open_by_key(sheet_id)
            existing_tabs = {ws.title: ws for ws in sh.worksheets()}
            headers = list(SIGNAL_AUDIT_GSHEET_HEADERS)
            if tab_name not in existing_tabs:
                ws = sh.add_worksheet(
                    title=tab_name,
                    rows=max(len(rows) + 100, 500),
                    cols=len(headers),
                )
            else:
                ws = existing_tabs[tab_name]
            matrix: list[list[Any]] = [headers]
            for r in rows:
                matrix.append(["" if r.get(col) is None else r.get(col) for col in headers])
            if ws.row_count < len(matrix) + 20 or ws.col_count < len(headers):
                ws.resize(rows=max(ws.row_count, len(matrix) + 50), cols=max(ws.col_count, len(headers)))
            ws.clear()
            end_cell = gspread.utils.rowcol_to_a1(len(matrix), len(headers))
            ws.update(range_name=f"A1:{end_cell}", values=matrix, value_input_option="USER_ENTERED")
            return len(rows)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to sync %s to Google Sheets: %s", tab_name, exc)
            return 0


def format_weekly_summary_markdown(summary: Mapping[str, Any], *, as_of_str: str = "") -> str:
    """格式化每週五盤後 `Weekly Quantitative Audit Summary` 報告區塊。"""
    def _pct(val: Any) -> str:
        return f"{float(val) * 100:.1f}%" if isinstance(val, (int, float)) else "N/A"

    pf = summary.get("profit_factor")
    if pf is None:
        pf_str = "N/A"
    elif pf == float("inf"):
        pf_str = "∞（無虧損交易）"
    else:
        pf_str = f"{float(pf):.2f}"

    title_date = f" ({as_of_str})" if as_of_str else ""
    lines = [
        f"📊 【Weekly Quantitative Audit Summary 事後審計週報】{title_date}",
        f"- 已結算實戰訊號：{summary.get('settled_trades', 0)} 筆｜實戰淨獲利因子 (Profit Factor)：{pf_str}",
        (
            f"- 逆向選擇監控：低接成交勝率 {_pct(summary.get('filled_win_rate'))} vs "
            f"未成交飆股假設勝率 {_pct(summary.get('unfilled_hypothetical_win_rate'))} "
            f"（Delta: {_pct(summary.get('adverse_selection_delta'))}）"
        ),
        (
            f"- AI 審計校準：REJECT_TRAP 錯殺率 {_pct(summary.get('false_negative_rate'))}｜"
            f"S_TIER_SNIPER 停損率 {_pct(summary.get('s_tier_stop_rate'))}"
        ),
    ]
    suggestions = list(summary.get("suggestions") or [])
    if suggestions:
        lines.append("- 🔧 系統自適應調參建議：")
        for s in suggestions:
            lines.append(f"  - {s}")
    else:
        lines.append("- ✅ 系統健康度診斷：各項核心指標均在健康區間內，維持現行參數。")
    return "\n".join(lines)


def _df_to_ohlc_bars(df: pd.DataFrame, after_date_iso: str) -> list[dict[str, float]]:
    if df is None or df.empty or "date" not in df.columns:
        return []
    work = df.copy()
    work["_dt"] = pd.to_datetime(work["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    work = work.dropna(subset=["_dt"])
    work = work.loc[work["_dt"] > str(after_date_iso)[:10]].sort_values("_dt").drop_duplicates(subset=["_dt"], keep="last")
    if work.empty:
        return []
    high_col = "high" if "high" in work.columns else ("max" if "max" in work.columns else "close")
    low_col = "low" if "low" in work.columns else ("min" if "min" in work.columns else "close")
    open_col = "open" if "open" in work.columns else "close"
    bars: list[dict[str, Any]] = []
    for row in work.head(HORIZON_BARS).to_dict("records"):
        o, h, l, c = _f(row.get(open_col)), _f(row.get(high_col)), _f(row.get(low_col)), _f(row.get("close"))
        if None in (o, h, l, c):
            continue
        bars.append({"date": row["_dt"], "open": float(o), "high": float(h), "low": float(l), "close": float(c)})
    return bars


def build_local_and_finmind_bars_fetcher(
    daily_dir: Path | None,
    *,
    loader: Any | None = None,
    extra_prices_df: pd.DataFrame | None = None,
) -> BarsFetcher:
    """建立優先查詢本地 `daily/*_prices.csv`、缺漏才退回 FinMind 的 T+1~T+10 日 K 擷取器。"""
    frames: list[pd.DataFrame] = []
    if isinstance(extra_prices_df, pd.DataFrame) and not extra_prices_df.empty:
        frames.append(extra_prices_df)
    if daily_dir is not None and daily_dir.is_dir():
        # 取最新幾個 prices.csv（每個皆含近 6 個月日線，讀最新 2 份即可涵蓋所有近期與過往交易日）
        price_files = sorted(daily_dir.glob("*_prices.csv"))[-2:]
        for p in price_files:
            try:
                frames.append(pd.read_csv(p, dtype={"stock_id": str}))
            except Exception:  # noqa: BLE001
                continue

    combined = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    by_stock: dict[str, pd.DataFrame] = {}
    if not combined.empty and "stock_id" in combined.columns:
        combined["stock_id"] = combined["stock_id"].astype(str).str.strip()
        for sid, grp in combined.groupby("stock_id", sort=False):
            by_stock[str(sid)] = grp

    def _fetch(stock_id: str, signal_date: str) -> Sequence[Mapping[str, Any]]:
        sid = str(stock_id).strip()
        local_df = by_stock.get(sid)
        bars = _df_to_ohlc_bars(local_df, signal_date) if local_df is not None else []
        if bars or loader is None or not hasattr(loader, "taiwan_stock_daily"):
            return bars
        try:
            start_dt = (datetime.strptime(signal_date[:10], "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
            end_dt = (datetime.strptime(signal_date[:10], "%Y-%m-%d") + timedelta(days=25)).strftime("%Y-%m-%d")
            remote_df = loader.taiwan_stock_daily(stock_id=sid, start_date=start_dt, end_date=end_dt)
            if isinstance(remote_df, pd.DataFrame) and not remote_df.empty:
                by_stock[sid] = remote_df
                return _df_to_ohlc_bars(remote_df, signal_date)
        except Exception as exc:  # noqa: BLE001
            logger.debug("FinMind fallback bars fetch failed for %s: %s", sid, exc)
        return bars

    return _fetch


def record_morning_pick_verdicts(
    db_path: Path | str,
    trade_date: str | date,
    pick_verdicts: Sequence[Mapping[str, Any]],
) -> int:
    """回寫 07:30 隔夜終審裁決 (`morning_verdict` / 仲裁權重 / 理由) 至最近 5 日內對應夜間訊號。

    注意：此紀錄僅用於檢驗 07:30 VETO 救命 vs 錯殺之「訊號級事後 T+10 理論反事實表現」，
    與券商個人實際成交損益分開計算。
    """
    if not pick_verdicts:
        return 0
    t_str = trade_date.isoformat() if isinstance(trade_date, date) else str(trade_date or "").strip()[:10]
    try:
        ref_d = date.fromisoformat(t_str)
    except ValueError:
        ref_d = datetime.now().date()
        t_str = ref_d.isoformat()
    cutoff = (ref_d - timedelta(days=5)).isoformat()

    store = SignalAuditStore(db_path)
    conn = store._connect()  # noqa: SLF001
    updated = 0
    now_iso = datetime.now().isoformat(timespec="seconds")
    with closing(conn) if str(store.db_path) != ":memory:" else _noclose(conn):
        for item in pick_verdicts:
            if not isinstance(item, Mapping):
                continue
            sid = str(item.get("stock_no") or item.get("stock_id") or "").strip()
            if not sid:
                continue
            verdict = str(item.get("morning_verdict") or "").strip().upper()
            if not verdict:
                continue
            strategy_id = str(item.get("source_strategy") or "").strip()
            try:
                adj_alloc = float(item.get("adjusted_allocation_pct")) if item.get("adjusted_allocation_pct") not in (None, "") else None
            except (TypeError, ValueError):
                adj_alloc = None
            rationale = str(item.get("overnight_impact_rationale") or item.get("adjusted_entry_instruction") or "").strip()[:240]
            override_flag = 1 if bool(item.get("override")) else 0

            if strategy_id:
                row = conn.execute(
                    """
                    SELECT audit_id FROM signal_audit_log
                    WHERE stock_id = ? AND strategy_id = ? AND signal_date <= ? AND signal_date >= ?
                    ORDER BY signal_date DESC, audit_id DESC LIMIT 1
                    """,
                    (sid, strategy_id, t_str, cutoff),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT audit_id FROM signal_audit_log
                    WHERE stock_id = ? AND signal_date <= ? AND signal_date >= ?
                    ORDER BY signal_date DESC, audit_id DESC LIMIT 1
                    """,
                    (sid, t_str, cutoff),
                ).fetchone()
            if not row:
                continue
            conn.execute(
                """
                UPDATE signal_audit_log
                SET morning_verdict = ?, morning_adjusted_alloc_pct = ?, morning_rationale = ?,
                    morning_override = ?, updated_at = ?
                WHERE audit_id = ?
                """,
                (verdict, adj_alloc, rationale, override_flag, now_iso, int(row["audit_id"])),
            )
            updated += 1
        conn.commit()
    return updated


def build_recent_audit_calibration_memo(
    db_path: Path | str,
    *,
    strategy_id: str,
    lookback_days: int = 30,
) -> str:
    """0-Token 閉環學習：萃取近 30 日真實結算統計供投委會（Agent 3/4）自我校準。

    強制標註樣本數 `n`；若 `n < 15` 則明示樣本不足僅供微弱參考，防範近期偏誤。
    """
    p = Path(db_path)
    if not p.exists():
        return "（尚無近 30 日實戰結算紀錄，請依當前數據客觀研判。）"
    cutoff = (datetime.now() - timedelta(days=max(7, int(lookback_days)))).strftime("%Y-%m-%d")
    try:
        conn = sqlite3.connect(str(p))
        conn.row_factory = sqlite3.Row
        with closing(conn):
            rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT pick_category, outcome_status_10d, net_return_10d_pct, is_whipsawed,
                           is_false_negative_miss, execution_playbook, cf_direct_return_10d_pct, cf_3tier_return_10d_pct,
                           morning_verdict
                    FROM signal_audit_log
                    WHERE strategy_id = ? AND signal_date >= ? AND outcome_status_10d != ?
                    """,
                    (strategy_id, cutoff, OUTCOME_PENDING),
                ).fetchall()
            ]
    except Exception:  # noqa: BLE001
        return "（近 30 日結算資料庫讀取失敗，略過校準備忘錄。）"

    strat_display = {
        "alignment_2130": "順勢突破策略",
        "rebound_2200": "長均線反彈策略",
    }.get(str(strategy_id or "").strip().lower(), str(strategy_id or "核心選股策略"))

    top_rows = [r for r in rows if str(r.get("pick_category") or "").upper() in ("", CATEGORY_TOP_PICK)]
    veto_rows = [r for r in rows if str(r.get("pick_category") or "").upper() == CATEGORY_CIO_VETO]
    n_tot = len(top_rows)
    if n_tot == 0:
        return f"（{strat_display} 近 {lookback_days} 日尚無已結算嚴選樣本 n=0。）"

    n_win = sum(1 for r in top_rows if r.get("outcome_status_10d") in (OUTCOME_TP1, OUTCOME_TP2))
    n_sl = sum(1 for r in top_rows if r.get("outcome_status_10d") == OUTCOME_STOP)
    n_unf = sum(1 for r in top_rows if r.get("outcome_status_10d") == OUTCOME_UNFILLED)
    n_whip = sum(1 for r in top_rows if int(r.get("is_whipsawed") or 0) == 1)
    filled_rets = [
        float(r["net_return_10d_pct"])
        for r in top_rows
        if r.get("outcome_status_10d") != OUTCOME_UNFILLED and r.get("net_return_10d_pct") is not None
    ]
    avg_ret = sum(filled_rets) / len(filled_rets) if filled_rets else 0.0
    n_filled = max(1, n_tot - n_unf)
    n_expired = max(0, (n_tot - n_unf) - n_win - n_sl)  # T+10 到期結算（未觸 TP1 亦未觸停損）

    warn_line = (
        f"⚠️ 樣本數不足 (n={n_tot} < 15)，以下統計僅供微弱參考，嚴禁據此盲目改變作戰劇本！"
        if n_tot < 15
        else f"統計樣本 n={n_tot}（近 {lookback_days} 日已結算）"
    )
    parts = [
        f"- **近 {lookback_days} 日實戰校準（{strat_display}）**：{warn_line}",
        f"  - TOP_PICK 成交 {n_tot - n_unf}/{n_tot} 筆（踏空率 {n_unf / n_tot * 100:.0f}%）｜停利勝率 {n_win / n_filled * 100:.0f}% ({n_win}勝/{n_sl}停損/{n_expired}到期結算)｜成交均報酬 {avg_ret:+.2f}%｜洗盤被掃 {n_whip} 筆",
    ]
    if veto_rows:
        veto_fn = sum(1 for r in veto_rows if int(r.get("is_false_negative_miss") or 0) == 1)
        parts.append(f"  - CIO 否決股追蹤：共 {len(veto_rows)} 檔，其中事後大漲 >=8% 錯殺 {veto_fn} 檔")
    m_veto_rows = [r for r in top_rows if str(r.get("morning_verdict") or "").upper() == "VETO_WATCH"]
    if m_veto_rows:
        mv_saved = sum(1 for r in m_veto_rows if r.get("outcome_status_10d") == OUTCOME_STOP)
        mv_miss = sum(1 for r in m_veto_rows if r.get("outcome_status_10d") in (OUTCOME_TP1, OUTCOME_TP2))
        parts.append(
            f"  - 盤前隔夜 VETO 反事實追蹤（訊號級理論表現，非實盤損益）：共 {len(m_veto_rows)} 檔，避開停損 {mv_saved} 檔 / 錯殺達標 {mv_miss} 檔"
        )
    return "\n".join(parts)


class _noclose:
    """讓 in-memory 連線能共用 `with` 區塊而不被關閉。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self.conn

    def __exit__(self, *exc: object) -> None:
        return None
