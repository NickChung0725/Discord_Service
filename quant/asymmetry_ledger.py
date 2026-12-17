"""非對稱／高凸性策略獨立紙上複盤帳本與每日清單輸出 (`quant/asymmetry_ledger.py`).

設計重點：
1. 實體隔離之本地 SQLite（預設 `data/asymmetry_ledger.sqlite3`），僅兩張表：
   - `asymmetry_watchlist`：每日盤後精選清單快照（唯一鍵 `(strategy_id, stock_id, signal_date)`）。
   - `asymmetry_paper_positions`：紙上模擬部位與達標複盤紀錄（含 `last_processed_date` 與 `event_log_json`）。
2. 嚴格冪等與漏跑逐日補填：同日重跑不重複寫入、不重複套用除權息調整；漏跑多日時自上次處理日逐日推進。
3. 除權息防假停損：每日回填前查詢資料湖 `corporate_actions`，對當日除權息個股同步換算價位錨點。
4. 純供個人查閱過去分析是否達標，絕不寫入 `signal_audit.db` / Sheets / 公開網頁，且絕不餵給任何 AI。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import pandas as pd

try:
    from asymmetry_engine import (
        ACTIVE_STATES,
        AsymmetryCandidate,
        AsymmetryConfig,
        AsymmetryGatekeeperProtocol,
        AsymmetryPosition,
        DailyBar,
        ENTRY_MODE_OPEN,
        OPEN_POSITION_STATES,
        REGIME_YELLOW,
        SOURCE_ACCUM,
        SOURCE_ALIGNMENT,
        SOURCE_TURNAROUND,
        SOURCE_VCP,
        STATE_CLOSED,
        STATE_EXPIRED,
        STATE_HALF,
        STATE_PENDING,
        STATE_TRAIL,
        STRATEGY_ID,
        classify_index_series_regimes,
        normalize_regime_light,
        position_from_candidate,
        select_daily_asymmetry_candidates,
        step_portfolio_one_day,
    )
except ImportError:  # pragma: no cover
    from quant.asymmetry_engine import (
        ACTIVE_STATES,
        AsymmetryCandidate,
        AsymmetryConfig,
        AsymmetryGatekeeperProtocol,
        AsymmetryPosition,
        DailyBar,
        ENTRY_MODE_OPEN,
        OPEN_POSITION_STATES,
        REGIME_YELLOW,
        SOURCE_ACCUM,
        SOURCE_ALIGNMENT,
        SOURCE_TURNAROUND,
        SOURCE_VCP,
        STATE_CLOSED,
        STATE_EXPIRED,
        STATE_HALF,
        STATE_PENDING,
        STATE_TRAIL,
        STRATEGY_ID,
        classify_index_series_regimes,
        normalize_regime_light,
        position_from_candidate,
        select_daily_asymmetry_candidates,
        step_portfolio_one_day,
    )

logger = logging.getLogger(__name__)
TAIPEI_TZ = ZoneInfo("Asia/Taipei")
DEFAULT_PAPER_POOL_EQUITY_TWD = 1_000_000.0
DISCORD_API_BASE_URL = "https://discord.com/api/v10"

_SOURCE_DISPLAY_LABELS: dict[str, str] = {
    SOURCE_VCP: "波動壓縮",
    SOURCE_ACCUM: "營收籌碼潛伏",
    SOURCE_TURNAROUND: "底部翻揚",
    SOURCE_ALIGNMENT: "均線順勢",
}

_ENTRY_MODE_LABELS: dict[str, str] = {
    "PIVOT_BREAKOUT": "樞紐突破觸發",
    "OPEN_TRIAL": "開盤限價試單",
}

_STATE_LABELS: dict[str, str] = {
    STATE_PENDING: "待觸發觀察",
    STATE_HALF: "試單持有中",
    STATE_TRAIL: "趨勢追蹤中",
    STATE_CLOSED: "已結案",
    STATE_EXPIRED: "逾期作廢",
}

_EXIT_REASON_LABELS: dict[str, str] = {
    "STOP_LOSS": "硬停損出場",
    "TIME_STOP": "十日無動能換倉",
    "TRAIL_STOP": "移動停利清倉",
    "SKIPPED_CAP": "額度上限略過",
}

ASYMMETRY_LEDGER_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS asymmetry_watchlist (
    strategy_id TEXT NOT NULL,
    signal_date TEXT NOT NULL,
    stock_id TEXT NOT NULL,
    stock_name TEXT NOT NULL DEFAULT '',
    industry_category TEXT NOT NULL DEFAULT '',
    market TEXT NOT NULL DEFAULT '',
    rank_no INTEGER NOT NULL DEFAULT 0,
    entry_mode TEXT NOT NULL,
    sources TEXT NOT NULL DEFAULT '',
    radar_count INTEGER NOT NULL DEFAULT 1,
    market_light TEXT NOT NULL DEFAULT '',
    regime_risk_mult REAL NOT NULL DEFAULT 1.0,
    close_raw REAL NOT NULL,
    plan_entry_raw REAL NOT NULL,
    chase_cap_raw REAL NOT NULL,
    sl1_raw REAL NOT NULL,
    add_trigger_raw REAL NOT NULL,
    breakeven_raw REAL NOT NULL,
    stop_distance_pct REAL NOT NULL,
    rs_20d_pct REAL,
    valid_bars INTEGER NOT NULL DEFAULT 5,
    suggested_half_weight_pct REAL NOT NULL DEFAULT 0.0,
    suggested_full_weight_pct REAL NOT NULL DEFAULT 0.0,
    close_adj REAL NOT NULL,
    adj_factor REAL NOT NULL DEFAULT 1.0,
    plan_entry_adj REAL NOT NULL,
    pivot_adj REAL,
    chase_cap_adj REAL NOT NULL,
    sl1_adj REAL NOT NULL,
    add_trigger_adj REAL NOT NULL,
    breakeven_adj REAL NOT NULL,
    atr14_adj REAL NOT NULL DEFAULT 0.0,
    summary_note TEXT NOT NULL DEFAULT '',
    gatekeeper_note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (strategy_id, stock_id, signal_date)
);

CREATE TABLE IF NOT EXISTS asymmetry_paper_positions (
    strategy_id TEXT NOT NULL,
    signal_date TEXT NOT NULL,
    stock_id TEXT NOT NULL,
    stock_name TEXT NOT NULL DEFAULT '',
    industry_category TEXT NOT NULL DEFAULT '',
    entry_mode TEXT NOT NULL,
    sources TEXT NOT NULL DEFAULT '',
    radar_count INTEGER NOT NULL DEFAULT 1,
    market_light_at_signal TEXT NOT NULL DEFAULT '',
    regime_risk_mult REAL NOT NULL DEFAULT 1.0,
    plan_entry REAL NOT NULL,
    pivot_price REAL,
    chase_cap REAL NOT NULL,
    sl1_price REAL NOT NULL,
    valid_bars INTEGER NOT NULL DEFAULT 5,
    risk_unit_dollars REAL NOT NULL,
    use_pyramid INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'PENDING',
    pending_bars_elapsed INTEGER NOT NULL DEFAULT 0,
    entry_date TEXT,
    entry_price REAL,
    q1_shares INTEGER NOT NULL DEFAULT 0,
    add_date TEXT,
    add_price REAL,
    add_shares INTEGER NOT NULL DEFAULT 0,
    total_shares INTEGER NOT NULL DEFAULT 0,
    avg_cost REAL,
    breakeven_price REAL,
    add_trigger_price REAL,
    trailing_stop REAL,
    peak_high REAL,
    peak_close REAL,
    bars_held INTEGER NOT NULL DEFAULT 0,
    pending_add INTEGER NOT NULL DEFAULT 0,
    pending_exit_reason TEXT,
    exit_date TEXT,
    exit_price REAL,
    exit_reason TEXT,
    realized_pnl_dollars REAL,
    realized_return_pct REAL,
    realized_r REAL,
    limit_down_delayed INTEGER NOT NULL DEFAULT 0,
    slippage_over_plan_r INTEGER NOT NULL DEFAULT 0,
    rs_20d_pct REAL,
    stop_distance_pct REAL NOT NULL DEFAULT 0.0,
    last_processed_date TEXT NOT NULL,
    event_log_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (strategy_id, stock_id, signal_date)
);

CREATE INDEX IF NOT EXISTS idx_asym_pos_state
    ON asymmetry_paper_positions (strategy_id, state, last_processed_date);
"""

WATCHLIST_CSV_COLUMNS: list[str] = [
    "signal_date",
    "rank_no",
    "stock_id",
    "stock_name",
    "industry_category",
    "entry_mode",
    "sources",
    "radar_count",
    "market_light",
    "regime_risk_mult",
    "close_raw",
    "plan_entry_raw",
    "chase_cap_raw",
    "sl1_raw",
    "add_trigger_raw",
    "breakeven_raw",
    "stop_distance_pct",
    "rs_20d_pct",
    "valid_bars",
    "suggested_half_weight_pct",
    "suggested_full_weight_pct",
    "summary_note",
]


def _now_iso() -> str:
    return datetime.now(TAIPEI_TZ).isoformat(timespec="seconds")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", delete=False, dir=str(path.parent), suffix=".tmp"
    ) as tmp:
        tmp.write(text)
        tmp_path = Path(tmp.name)
    tmp_path.replace(path)


def _format_sources_display(raw_sources: str) -> str:
    parts = [s.strip() for s in str(raw_sources or "").split(",") if s.strip()]
    return "＋".join(_SOURCE_DISPLAY_LABELS.get(p, p) for p in parts) or "量化共振"


def fetch_ex_div_ratios_for_date(lake_store: Any | None, trade_date: str) -> dict[str, float]:
    """自資料湖 `corporate_actions` 查詢指定交易日之除權息還原比例 `ratio`（無資料湖時回空）。"""
    if lake_store is None:
        return {}
    ratios: dict[str, float] = {}
    try:
        with closing(lake_store._connect()) as conn:  # noqa: SLF001
            rows = conn.execute(
                """
                SELECT stock_id, ratio, prev_close, ref_price, cash_div, stock_div
                FROM corporate_actions
                WHERE ex_date = ?
                """,
                (str(trade_date)[:10],),
            ).fetchall()
        for r in rows:
            sid = str(r[0]).strip()
            ratio = float(r[1]) if r[1] not in (None, "") else None
            if ratio is None or ratio <= 0:
                pc = float(r[2]) if r[2] not in (None, "") else None
                rp = float(r[3]) if r[3] not in (None, "") else None
                if pc and rp and pc > 0 and rp > 0:
                    ratio = rp / pc
                elif pc and pc > 0:
                    cd = float(r[4] or 0.0)
                    sd_per = float(r[5] or 0.0) / 10.0
                    if pc > cd and (1.0 + sd_per) > 0:
                        ratio = ((pc - cd) / (1.0 + sd_per)) / pc
            if ratio is not None and ratio > 0 and abs(ratio - 1.0) > 1e-6:
                ratios[sid] = ratios.get(sid, 1.0) * ratio
    except Exception:  # noqa: BLE001
        logger.debug("查詢 %s 除權息表略過", trade_date, exc_info=True)
    return ratios


def build_daily_bars_map_from_prices(
    prices_df: pd.DataFrame,
    *,
    stock_ids: Sequence[str] | None = None,
) -> tuple[list[str], dict[str, dict[str, DailyBar]]]:
    """將日線 DataFrame 轉為 `{trade_date: {stock_id: DailyBar}}`（每筆 bar 含 <= 當日之 MA17/MA45/ATR14）。"""
    if prices_df is None or prices_df.empty or "date" not in prices_df.columns:
        return [], {}

    df = prices_df.copy()
    df["stock_id"] = df["stock_id"].astype(str).str.strip()
    if stock_ids is not None:
        target = {str(s).strip() for s in stock_ids}
        df = df[df["stock_id"].isin(target)]
    if df.empty:
        return [], {}

    df["_dt"] = pd.to_datetime(df["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    df = df.dropna(subset=["_dt"]).sort_values(["stock_id", "_dt"])

    hi_col = "max" if "max" in df.columns else ("high" if "high" in df.columns else "close")
    lo_col = "min" if "min" in df.columns else ("low" if "low" in df.columns else "close")
    op_col = "open" if "open" in df.columns else "close"

    by_date: dict[str, dict[str, DailyBar]] = {}
    for sid, grp in df.groupby("stock_id", sort=False):
        g = grp.drop_duplicates(subset=["_dt"], keep="last").reset_index(drop=True)
        c_s = pd.to_numeric(g["close"], errors="coerce")
        o_s = pd.to_numeric(g[op_col], errors="coerce").fillna(c_s)
        h_s = pd.to_numeric(g[hi_col], errors="coerce").fillna(c_s)
        l_s = pd.to_numeric(g[lo_col], errors="coerce").fillna(c_s)
        ma17_s = pd.to_numeric(g["MA17"], errors="coerce") if "MA17" in g.columns else c_s.rolling(17, min_periods=17).mean()
        ma45_s = pd.to_numeric(g["MA45"], errors="coerce") if "MA45" in g.columns else c_s.rolling(45, min_periods=45).mean()
        prev_c = c_s.shift(1)
        tr_s = pd.concat([(h_s - l_s).abs(), (h_s - prev_c).abs(), (l_s - prev_c).abs()], axis=1).max(axis=1)
        atr14_s = tr_s.rolling(14, min_periods=2).mean()
        af_s = pd.to_numeric(g["adj_factor"], errors="coerce").fillna(1.0) if "adj_factor" in g.columns else pd.Series([1.0] * len(g))

        for i in range(len(g)):
            cl = c_s.iloc[i]
            if pd.isna(cl) or float(cl) <= 0:
                continue
            dt_s = str(g["_dt"].iloc[i])
            bar = DailyBar(
                date=dt_s,
                open=float(o_s.iloc[i]),
                high=float(h_s.iloc[i]),
                low=float(l_s.iloc[i]),
                close=float(cl),
                prev_close=float(prev_c.iloc[i]) if pd.notna(prev_c.iloc[i]) else None,
                ma17=float(ma17_s.iloc[i]) if pd.notna(ma17_s.iloc[i]) else None,
                ma45=float(ma45_s.iloc[i]) if pd.notna(ma45_s.iloc[i]) else None,
                atr14=float(atr14_s.iloc[i]) if pd.notna(atr14_s.iloc[i]) else None,
                adj_factor=float(af_s.iloc[i]) if float(af_s.iloc[i]) > 0 else 1.0,
            )
            by_date.setdefault(dt_s, {})[str(sid)] = bar

    all_dates = sorted(by_date.keys())
    return all_dates, by_date


class AsymmetryLedgerStore:
    """獨立本地 SQLite 紙上複盤帳本（嚴格冪等、支援逐日補填與除權息同步）。"""

    def __init__(self, db_path: Path | str = "data/asymmetry_ledger.sqlite3") -> None:
        self.db_path = Path(db_path)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(ASYMMETRY_LEDGER_SCHEMA_SQL)
            conn.commit()

    def _row_to_position(self, row: sqlite3.Row) -> tuple[AsymmetryPosition, str]:
        try:
            ev_log = list(json.loads(row["event_log_json"] or "[]"))
        except (ValueError, TypeError):
            ev_log = []
        pos = AsymmetryPosition(
            stock_id=str(row["stock_id"]),
            stock_name=str(row["stock_name"] or ""),
            industry_category=str(row["industry_category"] or ""),
            signal_date=str(row["signal_date"]),
            entry_mode=str(row["entry_mode"]),
            sources=str(row["sources"] or ""),
            radar_count=int(row["radar_count"] or 1),
            market_light_at_signal=str(row["market_light_at_signal"] or ""),
            regime_risk_mult=float(row["regime_risk_mult"] or 1.0),
            plan_entry=float(row["plan_entry"]),
            pivot_price=float(row["pivot_price"]) if row["pivot_price"] is not None else None,
            chase_cap=float(row["chase_cap"]),
            sl1_price=float(row["sl1_price"]),
            valid_bars=int(row["valid_bars"] or 5),
            risk_unit_dollars=float(row["risk_unit_dollars"]),
            use_pyramid=bool(row["use_pyramid"]),
            state=str(row["state"]),
            pending_bars_elapsed=int(row["pending_bars_elapsed"] or 0),
            entry_date=row["entry_date"],
            entry_price=float(row["entry_price"]) if row["entry_price"] is not None else None,
            q1_shares=int(row["q1_shares"] or 0),
            add_date=row["add_date"],
            add_price=float(row["add_price"]) if row["add_price"] is not None else None,
            add_shares=int(row["add_shares"] or 0),
            total_shares=int(row["total_shares"] or 0),
            avg_cost=float(row["avg_cost"]) if row["avg_cost"] is not None else None,
            breakeven_price=float(row["breakeven_price"]) if row["breakeven_price"] is not None else None,
            add_trigger_price=float(row["add_trigger_price"]) if row["add_trigger_price"] is not None else None,
            trailing_stop=float(row["trailing_stop"]) if row["trailing_stop"] is not None else None,
            peak_high=float(row["peak_high"]) if row["peak_high"] is not None else None,
            peak_close=float(row["peak_close"]) if row["peak_close"] is not None else None,
            bars_held=int(row["bars_held"] or 0),
            pending_add=bool(row["pending_add"]),
            pending_exit_reason=row["pending_exit_reason"],
            exit_date=row["exit_date"],
            exit_price=float(row["exit_price"]) if row["exit_price"] is not None else None,
            exit_reason=row["exit_reason"],
            realized_pnl_dollars=float(row["realized_pnl_dollars"]) if row["realized_pnl_dollars"] is not None else None,
            realized_return_pct=float(row["realized_return_pct"]) if row["realized_return_pct"] is not None else None,
            realized_r=float(row["realized_r"]) if row["realized_r"] is not None else None,
            limit_down_delayed=bool(row["limit_down_delayed"]),
            slippage_over_plan_r=bool(row["slippage_over_plan_r"]),
            rs_20d_pct=float(row["rs_20d_pct"]) if row["rs_20d_pct"] is not None else None,
            stop_distance_pct=float(row["stop_distance_pct"] or 0.0),
            event_log=ev_log,
        )
        return pos, str(row["last_processed_date"])

    def _upsert_position(
        self,
        conn: sqlite3.Connection,
        pos: AsymmetryPosition,
        *,
        last_processed_date: str,
        strategy_id: str = STRATEGY_ID,
    ) -> None:
        now = _now_iso()
        conn.execute(
            """
            INSERT INTO asymmetry_paper_positions (
                strategy_id, signal_date, stock_id, stock_name, industry_category,
                entry_mode, sources, radar_count, market_light_at_signal, regime_risk_mult,
                plan_entry, pivot_price, chase_cap, sl1_price, valid_bars, risk_unit_dollars,
                use_pyramid, state, pending_bars_elapsed, entry_date, entry_price, q1_shares,
                add_date, add_price, add_shares, total_shares, avg_cost, breakeven_price,
                add_trigger_price, trailing_stop, peak_high, peak_close, bars_held,
                pending_add, pending_exit_reason, exit_date, exit_price, exit_reason,
                realized_pnl_dollars, realized_return_pct, realized_r,
                limit_down_delayed, slippage_over_plan_r, rs_20d_pct, stop_distance_pct,
                last_processed_date, event_log_json, updated_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?
            )
            ON CONFLICT (strategy_id, stock_id, signal_date) DO UPDATE SET
                state = excluded.state,
                pending_bars_elapsed = excluded.pending_bars_elapsed,
                entry_date = excluded.entry_date,
                entry_price = excluded.entry_price,
                q1_shares = excluded.q1_shares,
                add_date = excluded.add_date,
                add_price = excluded.add_price,
                add_shares = excluded.add_shares,
                total_shares = excluded.total_shares,
                avg_cost = excluded.avg_cost,
                breakeven_price = excluded.breakeven_price,
                add_trigger_price = excluded.add_trigger_price,
                trailing_stop = excluded.trailing_stop,
                peak_high = excluded.peak_high,
                peak_close = excluded.peak_close,
                bars_held = excluded.bars_held,
                pending_add = excluded.pending_add,
                pending_exit_reason = excluded.pending_exit_reason,
                exit_date = excluded.exit_date,
                exit_price = excluded.exit_price,
                exit_reason = excluded.exit_reason,
                realized_pnl_dollars = excluded.realized_pnl_dollars,
                realized_return_pct = excluded.realized_return_pct,
                realized_r = excluded.realized_r,
                limit_down_delayed = excluded.limit_down_delayed,
                slippage_over_plan_r = excluded.slippage_over_plan_r,
                plan_entry = excluded.plan_entry,
                pivot_price = excluded.pivot_price,
                chase_cap = excluded.chase_cap,
                sl1_price = excluded.sl1_price,
                last_processed_date = excluded.last_processed_date,
                event_log_json = excluded.event_log_json,
                updated_at = excluded.updated_at
            """,
            (
                strategy_id,
                pos.signal_date,
                pos.stock_id,
                pos.stock_name,
                pos.industry_category,
                pos.entry_mode,
                pos.sources,
                pos.radar_count,
                pos.market_light_at_signal,
                pos.regime_risk_mult,
                pos.plan_entry,
                pos.pivot_price,
                pos.chase_cap,
                pos.sl1_price,
                pos.valid_bars,
                pos.risk_unit_dollars,
                1 if pos.use_pyramid else 0,
                pos.state,
                pos.pending_bars_elapsed,
                pos.entry_date,
                pos.entry_price,
                pos.q1_shares,
                pos.add_date,
                pos.add_price,
                pos.add_shares,
                pos.total_shares,
                pos.avg_cost,
                pos.breakeven_price,
                pos.add_trigger_price,
                pos.trailing_stop,
                pos.peak_high,
                pos.peak_close,
                pos.bars_held,
                1 if pos.pending_add else 0,
                pos.pending_exit_reason,
                pos.exit_date,
                pos.exit_price,
                pos.exit_reason,
                pos.realized_pnl_dollars,
                pos.realized_return_pct,
                pos.realized_r,
                1 if pos.limit_down_delayed else 0,
                1 if pos.slippage_over_plan_r else 0,
                pos.rs_20d_pct,
                pos.stop_distance_pct,
                last_processed_date,
                json.dumps(pos.event_log, ensure_ascii=False),
                now,
            ),
        )

    def get_active_stock_ids(self, *, strategy_id: str = STRATEGY_ID) -> set[str]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT stock_id FROM asymmetry_paper_positions
                WHERE strategy_id = ? AND state IN ('PENDING', 'HALF', 'TRAIL')
                """,
                (strategy_id,),
            ).fetchall()
            return {str(r[0]).strip() for r in rows}

    def get_cooldown_stock_ids(
        self,
        *,
        as_of_date: str,
        trading_dates: Sequence[str],
        cooldown_days: int = 10,
        strategy_id: str = STRATEGY_ID,
    ) -> set[str]:
        """查詢於近 `cooldown_days` 個交易日內平倉的個股代號。"""
        if cooldown_days <= 0:
            return set()
        valid_dates = sorted({str(d)[:10] for d in trading_dates if str(d)[:10] <= str(as_of_date)[:10]})
        if valid_dates:
            cutoff = valid_dates[-min(len(valid_dates), cooldown_days)]
        else:
            cutoff = str(as_of_date)[:10]
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT stock_id FROM asymmetry_paper_positions
                WHERE strategy_id = ? AND state = 'CLOSED' AND exit_date >= ? AND exit_date <= ?
                """,
                (strategy_id, cutoff, str(as_of_date)[:10]),
            ).fetchall()
            return {str(r[0]).strip() for r in rows}

    def get_current_equity(
        self,
        *,
        initial_equity: float = DEFAULT_PAPER_POOL_EQUITY_TWD,
        strategy_id: str = STRATEGY_ID,
    ) -> float:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(realized_pnl_dollars), 0.0)
                FROM asymmetry_paper_positions
                WHERE strategy_id = ? AND state = 'CLOSED'
                """,
                (strategy_id,),
            ).fetchone()
            realized = float(row[0] or 0.0) if row else 0.0
            return max(10_000.0, round(initial_equity + realized, 2))

    def record_daily_candidates(
        self,
        candidates: Sequence[AsymmetryCandidate],
        *,
        cfg: AsymmetryConfig,
        initial_equity: float = DEFAULT_PAPER_POOL_EQUITY_TWD,
        strategy_id: str = STRATEGY_ID,
    ) -> int:
        """冪等寫入當日 Top N 清單，並為新進個股建立 `PENDING` 紙上部位（重跑絕不重複建立）。"""
        if not candidates:
            return 0
        equity = self.get_current_equity(initial_equity=initial_equity, strategy_id=strategy_id)
        now = _now_iso()
        inserted_positions = 0
        with closing(self._connect()) as conn:
            for rank_no, c in enumerate(candidates, start=1):
                conn.execute(
                    """
                    INSERT INTO asymmetry_watchlist (
                        strategy_id, signal_date, stock_id, stock_name, industry_category, market,
                        rank_no, entry_mode, sources, radar_count, market_light, regime_risk_mult,
                        close_raw, plan_entry_raw, chase_cap_raw, sl1_raw, add_trigger_raw, breakeven_raw,
                        stop_distance_pct, rs_20d_pct, valid_bars,
                        suggested_half_weight_pct, suggested_full_weight_pct,
                        close_adj, adj_factor, plan_entry_adj, pivot_adj, chase_cap_adj,
                        sl1_adj, add_trigger_adj, breakeven_adj, atr14_adj,
                        summary_note, gatekeeper_note, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    ON CONFLICT (strategy_id, stock_id, signal_date) DO UPDATE SET
                        rank_no = excluded.rank_no,
                        market_light = excluded.market_light,
                        regime_risk_mult = excluded.regime_risk_mult,
                        summary_note = excluded.summary_note,
                        gatekeeper_note = excluded.gatekeeper_note,
                        updated_at = excluded.updated_at
                    """,
                    (
                        strategy_id,
                        c.signal_date,
                        c.stock_id,
                        c.stock_name,
                        c.industry_category,
                        c.market,
                        rank_no,
                        c.entry_mode,
                        ",".join(c.sources),
                        c.radar_count,
                        c.market_light,
                        c.regime_risk_mult,
                        c.close_raw,
                        c.plan_entry_raw,
                        c.chase_cap_raw,
                        c.sl1_raw,
                        c.add_trigger_raw,
                        c.breakeven_raw,
                        c.stop_distance_pct,
                        c.rs_20d_pct,
                        c.valid_bars,
                        c.suggested_half_weight_pct,
                        c.suggested_full_weight_pct,
                        c.close_adj,
                        c.adj_factor,
                        c.plan_entry_adj,
                        c.pivot_adj,
                        c.chase_cap_adj,
                        c.sl1_adj,
                        c.add_trigger_adj,
                        c.breakeven_adj,
                        c.atr14_adj,
                        c.summary_note,
                        c.gatekeeper_note,
                        now,
                    ),
                )
                exists = conn.execute(
                    """
                    SELECT 1 FROM asymmetry_paper_positions
                    WHERE strategy_id = ? AND stock_id = ? AND signal_date = ?
                    """,
                    (strategy_id, c.stock_id, c.signal_date),
                ).fetchone()
                if not exists:
                    pos = position_from_candidate(
                        c,
                        equity=equity,
                        use_pyramid=True,
                        base_risk_per_trade_pct=cfg.base_risk_per_trade_pct,
                    )
                    self._upsert_position(
                        conn, pos, last_processed_date=c.signal_date, strategy_id=strategy_id
                    )
                    inserted_positions += 1
            conn.commit()
        return inserted_positions

    def backfill_until(
        self,
        *,
        as_of_date: str,
        prices_df: pd.DataFrame,
        cfg: AsymmetryConfig,
        regime_by_date: Mapping[str, str] | None = None,
        default_market_light: str = REGIME_YELLOW,
        lake_store: Any | None = None,
        initial_equity: float = DEFAULT_PAPER_POOL_EQUITY_TWD,
        strategy_id: str = STRATEGY_ID,
    ) -> dict[str, Any]:
        """自每個進行中部位之 `last_processed_date` 逐日補填至 `as_of_date`（冪等且含除權息換算）。"""
        target_dt = str(as_of_date)[:10]
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM asymmetry_paper_positions
                WHERE strategy_id = ? AND state IN ('PENDING', 'HALF', 'TRAIL')
                ORDER BY signal_date ASC, stock_id ASC
                """,
                (strategy_id,),
            ).fetchall()

        if not rows:
            return {"days_replayed": 0, "exited": 0, "added": 0, "filled": 0}

        loaded = [self._row_to_position(r) for r in rows]
        active_sids = list({p.stock_id for p, _ in loaded})
        min_last_dt = min(last_dt for _, last_dt in loaded)

        all_dates, bars_by_date = build_daily_bars_map_from_prices(prices_df, stock_ids=active_sids)
        replay_dates = [d for d in all_dates if min_last_dt < d <= target_dt]
        if not replay_dates:
            return {"days_replayed": 0, "exited": 0, "added": 0, "filled": 0}

        equity = self.get_current_equity(initial_equity=initial_equity, strategy_id=strategy_id)
        tot_exited = 0
        tot_added = 0
        tot_filled = 0

        # Track per-position last_processed_date in memory
        pos_list = [p for p, _ in loaded]
        last_dt_map = {id(p): ldt for p, ldt in loaded}

        for dt_s in replay_dates:
            eligible = [p for p in pos_list if p.state in ACTIVE_STATES and last_dt_map[id(p)] < dt_s]
            if not eligible:
                continue
            day_bars = bars_by_date.get(dt_s, {})
            ex_ratios = fetch_ex_div_ratios_for_date(lake_store, dt_s)
            light = normalize_regime_light(
                (regime_by_date or {}).get(dt_s, default_market_light)
            )
            step_res = step_portfolio_one_day(
                eligible,
                trade_date=dt_s,
                bars_by_stock=day_bars,
                market_light=light,
                equity=equity,
                cfg=cfg,
                ex_div_ratios=ex_ratios,
                enforce_portfolio_caps=True,
            )
            equity = max(10_000.0, equity + float(step_res["realized_pnl_today"]))
            tot_exited += len(step_res["exited_today"])
            tot_added += len(step_res["added_today"])
            tot_filled += len(step_res["filled_today"])
            for p in eligible:
                last_dt_map[id(p)] = dt_s

        with closing(self._connect()) as conn:
            for p in pos_list:
                self._upsert_position(
                    conn, p, last_processed_date=last_dt_map[id(p)], strategy_id=strategy_id
                )
            conn.commit()

        return {
            "days_replayed": len(replay_dates),
            "exited": tot_exited,
            "added": tot_added,
            "filled": tot_filled,
        }

    def list_positions(
        self,
        *,
        states: Sequence[str] | None = None,
        strategy_id: str = STRATEGY_ID,
    ) -> list[AsymmetryPosition]:
        sql = "SELECT * FROM asymmetry_paper_positions WHERE strategy_id = ?"
        params: list[Any] = [strategy_id]
        if states:
            placeholders = ",".join("?" for _ in states)
            sql += f" AND state IN ({placeholders})"
            params.extend(states)
        sql += " ORDER BY signal_date DESC, stock_id ASC"
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_position(r)[0] for r in rows]


# --------------------------------------------------------------------------- #
# Human-Readable Daily Watchlist & Self-Review Report Generators
# (Strict compliance with AGENTS.md Rule #3: business language only!)
# --------------------------------------------------------------------------- #
def format_daily_watchlist_markdown(
    *,
    signal_date: str,
    market_light: str,
    candidates: Sequence[AsymmetryCandidate],
    active_positions: Sequence[AsymmetryPosition] | None = None,
    latest_closes: Mapping[str, float] | None = None,
) -> str:
    """產出每日盤後非對稱潛伏與追蹤作戰卡（純業務語言，零內部開發代號）。"""
    risk_pct = round(1.0 * (candidates[0].regime_risk_mult if candidates else (1.0 if "綠" in market_light else (0.5 if "紅" in market_light else 0.75))), 2)
    lines = [
        f"# 🎯 非對稱波段潛伏清單（{signal_date}）",
        "",
        f"- **盤勢溫度**：{market_light}｜**單筆風險上限**：子池 `{risk_pct:.2f}%`（試單半倉承擔一半風險）",
        f"- **今日精選候選**：**{len(candidates)} 檔**（左尾硬停損機械控管、右側獲利加碼、無上限趨勢追蹤）",
        "",
    ]

    if not candidates:
        lines.append("> 今日盤後無符合非對稱條件之新候選標的，維持既有追蹤紀律與現金彈性。")
    else:
        lines.extend(
            [
                "## 一、今日新進候選清單（皆為原始價合法檔位）",
                "",
                "| 順位 | 代號／名稱 | 產業 | 進場方式 | 訊號共振 | 現價 | 觸發／計畫價 | 追價上限 | 硬停損（距%） | 加碼價(+1R) | 預估半倉/滿倉 |",
                "| :---: | :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | :---: |",
            ]
        )
        for idx, c in enumerate(candidates, start=1):
            mode_lbl = _ENTRY_MODE_LABELS.get(c.entry_mode, c.entry_mode)
            src_lbl = _format_sources_display(",".join(c.sources))
            if c.radar_count >= 2:
                src_lbl = f"⭐ {src_lbl}"
            lines.append(
                f"| {idx} | `{c.stock_id}` {c.stock_name} | {c.industry_category or '-'} | {mode_lbl} | {src_lbl} | "
                f"{c.close_raw:.2f} | **{c.plan_entry_raw:.2f}** | {c.chase_cap_raw:.2f} | "
                f"{c.sl1_raw:.2f} (-{c.stop_distance_pct:.1f}%) | {c.add_trigger_raw:.2f} | "
                f"{c.suggested_half_weight_pct:.0f}% / {c.suggested_full_weight_pct:.0f}% |"
            )
        lines.append("")
        lines.append("### 進場與風控重點備忘")
        for c in candidates:
            win_txt = "未來 5 個交易日盤中過價觸發" if c.entry_mode != ENTRY_MODE_OPEN else "次一交易日開盤限價試單"
            rs_txt = f"｜20日相對強度 {c.rs_20d_pct:+.1f}%" if c.rs_20d_pct is not None else ""
            lines.append(
                f"- **`{c.stock_id}` {c.stock_name}**：{win_txt}（逾追價上限 {c.chase_cap_raw:.2f} 或開低破停損 {c.sl1_raw:.2f} 即放棄）{rs_txt}。{c.summary_note}"
            )

    open_list = [p for p in (active_positions or []) if p.state in OPEN_POSITION_STATES]
    pending_list = [p for p in (active_positions or []) if p.state == STATE_PENDING]
    closes = latest_closes or {}

    if open_list or pending_list:
        lines.extend(["", "## 二、目前追蹤中模擬部位（供個人複盤對照）", ""])
        if open_list:
            lines.append("| 代號／名稱 | 狀態 | 進場日 | 均價 | 現價 | 目前 R | 有效防守線 | 持有天數 | 次日待辦 |")
            lines.append("| :--- | :--- | :---: | ---: | ---: | ---: | ---: | ---: | :--- |")
            for p in open_list:
                cur_px = closes.get(p.stock_id) or p.peak_close or p.avg_cost or p.plan_entry
                cur_r = p.current_r_at(cur_px)
                r_txt = f"{cur_r:+.2f}R" if cur_r is not None else "-"
                stop_px = p.trailing_stop if p.state == STATE_TRAIL else p.sl1_price
                todo = "預約開盤加碼" if p.pending_add else (
                    _EXIT_REASON_LABELS.get(p.pending_exit_reason or "", p.pending_exit_reason or "")
                    if p.pending_exit_reason else "續抱追蹤"
                )
                lines.append(
                    f"| `{p.stock_id}` {p.stock_name} | {_STATE_LABELS.get(p.state, p.state)} | {p.entry_date or '-'} | "
                    f"{(p.avg_cost or 0.0):.2f} | {cur_px:.2f} | {r_txt} | {(stop_px or 0.0):.2f} | {p.bars_held} | {todo} |"
                )
        if pending_list:
            lines.append("")
            lines.append(
                "- **觀察中待觸發標的**："
                + "、".join(
                    f"`{p.stock_id}` {p.stock_name}（觸發 {p.plan_entry:.2f}／停損 {p.sl1_price:.2f}，第 {p.pending_bars_elapsed}/{p.valid_bars} 日）"
                    for p in pending_list
                )
            )

    lines.append("")
    return "\n".join(lines)


def format_ledger_review_markdown(
    store: AsymmetryLedgerStore,
    *,
    as_of_date: str,
    latest_closes: Mapping[str, float] | None = None,
) -> str:
    """產出個人複盤總表（純供人眼檢視過去達標狀況，絕不回餵給 AI）。"""
    all_pos = store.list_positions()
    open_pos = [p for p in all_pos if p.state in OPEN_POSITION_STATES]
    pending_pos = [p for p in all_pos if p.state == STATE_PENDING]
    closed_pos = [p for p in all_pos if p.state == STATE_CLOSED]
    expired_pos = [p for p in all_pos if p.state == STATE_EXPIRED]
    closes = latest_closes or {}

    r_vals = [float(p.realized_r) for p in closed_pos if p.realized_r is not None]
    wins = [r for r in r_vals if r > 0]
    losses = [r for r in r_vals if r <= 0]
    avg_r = (sum(r_vals) / len(r_vals)) if r_vals else None
    avg_win_r = (sum(wins) / len(wins)) if wins else None
    avg_loss_r = (abs(sum(losses) / len(losses))) if losses else None
    payoff = (avg_win_r / avg_loss_r) if (avg_win_r is not None and avg_loss_r and avg_loss_r > 0) else None
    win_rate = (len(wins) / len(r_vals) * 100.0) if r_vals else None
    pyramid_cnt = sum(1 for p in closed_pos if p.add_shares > 0)

    lines = [
        f"# 📒 非對稱波段個人複盤帳本（截至 {as_of_date}）",
        "",
        "## 一、帳本概況",
        f"- **持有中**：{len(open_pos)} 檔｜**觀察中待觸發**：{len(pending_pos)} 檔｜**已結案**：{len(closed_pos)} 筆｜**未觸發逾期／略過**：{len(expired_pos)} 筆",
    ]
    if r_vals:
        pf_sum_l = abs(sum(losses))
        pf = (sum(wins) / pf_sum_l) if pf_sum_l > 0 else float("inf")
        pf_txt = "∞" if pf == float("inf") else f"{pf:.2f}"
        payoff_txt = f"{payoff:.2f}x" if payoff is not None else "N/A"
        lines.append(
            f"- **已結案表現**：勝率 `{win_rate:.1f}%`（{len(wins)}勝／{len(losses)}敗）｜"
            f"單筆均期望 **`{avg_r:+.2f}R`**｜盈虧比 **`{payoff_txt}`**｜獲利因子 **`{pf_txt}`**｜觸發右側加碼 `{pyramid_cnt}` 筆"
        )
    else:
        lines.append("- **已結案表現**：尚無已結案紀錄。")

    if open_pos:
        lines.extend(
            [
                "",
                "## 二、持有中追蹤明細",
                "",
                "| 代號／名稱 | 狀態 | 來源 | 進場日 | 均價 | 現價 | 浮動 R | 防守線 | 持有日 |",
                "| :--- | :--- | :--- | :---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for p in open_pos:
            cur_px = closes.get(p.stock_id) or p.peak_close or p.avg_cost or p.plan_entry
            cur_r = p.current_r_at(cur_px)
            r_txt = f"{cur_r:+.2f}R" if cur_r is not None else "-"
            stop_px = p.trailing_stop if p.state == STATE_TRAIL else p.sl1_price
            lines.append(
                f"| `{p.stock_id}` {p.stock_name} | {_STATE_LABELS.get(p.state, p.state)} | "
                f"{_format_sources_display(p.sources)} | {p.entry_date or '-'} | {(p.avg_cost or 0.0):.2f} | "
                f"{cur_px:.2f} | {r_txt} | {(stop_px or 0.0):.2f} | {p.bars_held} |"
            )

    if closed_pos:
        lines.extend(
            [
                "",
                "## 三、近期已結案明細（最近 30 筆）",
                "",
                "| 訊號日 | 代號／名稱 | 來源 | 進場日 | 出場日 | 出場原因 | 加碼 | 報酬% | 實算 R |",
                "| :---: | :--- | :--- | :---: | :---: | :--- | :---: | ---: | ---: |",
            ]
        )
        for p in sorted(closed_pos, key=lambda x: (x.exit_date or "", x.stock_id), reverse=True)[:30]:
            reason_lbl = _EXIT_REASON_LABELS.get(p.exit_reason or "", p.exit_reason or "-")
            if p.limit_down_delayed:
                reason_lbl += "（跌停順延）"
            add_lbl = "是" if p.add_shares > 0 else "否"
            ret_txt = f"{p.realized_return_pct:+.2f}%" if p.realized_return_pct is not None else "-"
            r_txt = f"{p.realized_r:+.2f}R" if p.realized_r is not None else "-"
            lines.append(
                f"| {p.signal_date} | `{p.stock_id}` {p.stock_name} | {_format_sources_display(p.sources)} | "
                f"{p.entry_date or '-'} | {p.exit_date or '-'} | {reason_lbl} | {add_lbl} | {ret_txt} | {r_txt} |"
            )

    lines.append("")
    return "\n".join(lines)


def post_asymmetry_report_to_discord(
    markdown_text: str,
    *,
    channel_id: str,
    bot_token: str,
    timeout_seconds: float = 20.0,
) -> int:
    """選填推播至獨立 Discord 頻道（預設關閉，超過 1900 字自動分段）。"""
    cid = str(channel_id or "").strip()
    token = str(bot_token or "").strip()
    if not cid.isdigit() or not token or not markdown_text.strip():
        return 0
    chunks: list[str] = []
    cur = ""
    for line in markdown_text.splitlines():
        if len(cur) + len(line) + 1 > 1900:
            if cur:
                chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)

    sent = 0
    for chunk in chunks:
        req = Request(
            f"{DISCORD_API_BASE_URL}/channels/{cid}/messages",
            data=json.dumps({"content": chunk, "flags": 4}, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bot {token}",
                "Content-Type": "application/json",
                "User-Agent": "DiscordService (asymmetry watchlist)",
            },
            method="POST",
        )
        with urlopen(req, timeout=timeout_seconds):  # noqa: S310
            sent += 1
    return sent


def run_daily_asymmetry_pipeline(
    *,
    signal_date: str,
    prices_df: pd.DataFrame,
    early_radar_df: pd.DataFrame | None = None,
    alignment_df: pd.DataFrame | None = None,
    market_light: str = REGIME_YELLOW,
    benchmark_close: pd.Series | None = None,
    config: Mapping[str, Any] | None = None,
    output_dir: Path | str = "finmind_reports",
    lake_store: Any | None = None,
    gatekeeper: AsymmetryGatekeeperProtocol | None = None,
    dry_run: bool = False,
    post_discord: bool | None = None,
) -> dict[str, Any]:
    """執行單日非對稱清單掃描、紙上帳本回填與本地獨立產出。"""
    cfg = AsymmetryConfig.from_scanner_config(config)
    out_root = Path(output_dir)
    daily_dir = out_root / "daily"
    asym_dir = out_root / "asymmetry"
    dt_iso = str(signal_date)[:10]

    ledger_path = Path(cfg.ledger_db_path)
    store: AsymmetryLedgerStore | None = (
        AsymmetryLedgerStore(ledger_path) if (not dry_run or ledger_path.is_file()) else None
    )

    # 1. 建立歷史燈號對照（若漏跑多日補填用）
    regime_by_date: dict[str, str] = {}
    if benchmark_close is not None and not benchmark_close.empty:
        regime_by_date = classify_index_series_regimes(benchmark_close)
    light_today = normalize_regime_light(market_light)
    regime_by_date[dt_iso] = light_today

    # 2. 先回填既有追蹤中部位至今日（確認今日是否有出場／加碼／釋放名額）
    backfill_summary = {"days_replayed": 0, "exited": 0, "added": 0, "filled": 0}
    if not dry_run and store is not None:
        backfill_summary = store.backfill_until(
            as_of_date=dt_iso,
            prices_df=prices_df,
            cfg=cfg,
            regime_by_date=regime_by_date,
            default_market_light=light_today,
            lake_store=lake_store,
        )

    # 3. 查詢排除名單（處置股 + 進行中 + 10 日冷卻）與產業對照（讀 stock_master.industry_category）
    disp_ids: set[str] = set()
    industry_map: dict[str, str] = {}
    if lake_store is not None:
        try:
            disp_ids = lake_store.get_active_disposition_ids(dt_iso)
        except Exception:  # noqa: BLE001
            disp_ids = set()
        try:
            with closing(lake_store._connect()) as conn:  # noqa: SLF001
                for r in conn.execute("SELECT stock_id, industry_category FROM stock_master").fetchall():
                    if r[1]:
                        industry_map[str(r[0]).strip()] = str(r[1]).strip()
        except Exception:  # noqa: BLE001
            industry_map = {}

    active_ids = store.get_active_stock_ids() if store is not None else set()
    all_price_dates: list[str] = []
    latest_closes: dict[str, float] = {}
    if prices_df is not None and not prices_df.empty and "date" in prices_df.columns:
        tmp = prices_df.copy()
        tmp["_dt"] = pd.to_datetime(tmp["date"], errors="coerce").dt.strftime("%Y-%m-%d")
        tmp = tmp.dropna(subset=["_dt"])
        tmp = tmp[tmp["_dt"] <= dt_iso]
        all_price_dates = sorted(tmp["_dt"].unique().tolist())
        last_rows = tmp.sort_values("_dt").groupby("stock_id", sort=False).tail(1)
        for row in last_rows.to_dict("records"):
            sid = str(row.get("stock_id") or "").strip()
            try:
                cl = float(row.get("close"))
                if cl > 0:
                    latest_closes[sid] = cl
            except (TypeError, ValueError):
                pass

    cooldown_ids = (
        store.get_cooldown_stock_ids(
            as_of_date=dt_iso,
            trading_dates=all_price_dates,
            cooldown_days=cfg.same_stock_cooldown_days,
        )
        if store is not None
        else set()
    )

    # 4. 篩選今日 Top N（前置去重完成後才取 Top 5）
    candidates = select_daily_asymmetry_candidates(
        signal_date=dt_iso,
        prices_df=prices_df,
        early_radar_df=early_radar_df,
        alignment_df=alignment_df,
        market_light=light_today,
        disposition_ids=disp_ids,
        excluded_active_ids=active_ids,
        cooldown_ids=cooldown_ids,
        industry_map=industry_map,
        cfg=cfg,
        gatekeeper=gatekeeper,
    )

    # 5. 寫入帳本與產出獨立檔案（dry_run 不改帳本與不發 Discord）
    inserted_pos = 0
    if not dry_run and store is not None:
        inserted_pos = store.record_daily_candidates(candidates, cfg=cfg)

    active_positions = (
        store.list_positions(states=(STATE_PENDING, STATE_HALF, STATE_TRAIL))
        if store is not None
        else []
    )
    watchlist_md = format_daily_watchlist_markdown(
        signal_date=dt_iso,
        market_light=light_today,
        candidates=candidates,
        active_positions=active_positions,
        latest_closes=latest_closes,
    )
    review_md = (
        format_ledger_review_markdown(store, as_of_date=dt_iso, latest_closes=latest_closes)
        if store is not None
        else f"# 📒 非對稱波段個人複盤帳本（截至 {dt_iso}）\n\n- 目前尚未建立本地紙上複盤帳本。\n"
    )

    paths: dict[str, Path] = {}
    if not dry_run:
        daily_dir.mkdir(parents=True, exist_ok=True)
        asym_dir.mkdir(parents=True, exist_ok=True)

        csv_rows = []
        for idx, c in enumerate(candidates, start=1):
            rec = c.to_record()
            rec["rank_no"] = idx
            csv_rows.append(rec)
        csv_df = pd.DataFrame(csv_rows, columns=WATCHLIST_CSV_COLUMNS)
        csv_path = daily_dir / f"{dt_iso}_asymmetry_watchlist.csv"
        _atomic_write_text(csv_path, "\ufeff" + csv_df.to_csv(index=False))

        json_payload = {
            "strategy_id": STRATEGY_ID,
            "signal_date": dt_iso,
            "market_light": light_today,
            "regime_risk_mult": candidates[0].regime_risk_mult if candidates else (1.0 if "綠" in light_today else (0.5 if "紅" in light_today else 0.75)),
            "candidates": [c.to_record() for c in candidates],
            "backfill_summary": backfill_summary,
        }
        json_path = daily_dir / f"{dt_iso}_asymmetry_watchlist.json"
        _atomic_write_text(json_path, json.dumps(json_payload, ensure_ascii=False, indent=2))

        md_path = daily_dir / f"{dt_iso}_asymmetry_watchlist.md"
        _atomic_write_text(md_path, watchlist_md)

        rev_path = asym_dir / "ledger_review.md"
        _atomic_write_text(rev_path, review_md)

        paths = {
            "watchlist_csv": csv_path,
            "watchlist_json": json_path,
            "watchlist_md": md_path,
            "ledger_review_md": rev_path,
        }

        should_post = cfg.post_to_discord if post_discord is None else bool(post_discord)
        if should_post and cfg.discord_channel_id:
            bot_token = (os.getenv("DISCORD_TOKEN") or os.getenv("BOT_TOKEN") or "").strip()
            if bot_token:
                try:
                    post_asymmetry_report_to_discord(
                        watchlist_md,
                        channel_id=cfg.discord_channel_id,
                        bot_token=bot_token,
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("非對稱清單 Discord 推播失敗（不影響主流程）", exc_info=True)

    return {
        "signal_date": dt_iso,
        "market_light": light_today,
        "candidate_count": len(candidates),
        "candidates": candidates,
        "inserted_positions": inserted_pos,
        "backfill_summary": backfill_summary,
        "watchlist_markdown": watchlist_md,
        "review_markdown": review_md,
        "paths": paths,
    }
