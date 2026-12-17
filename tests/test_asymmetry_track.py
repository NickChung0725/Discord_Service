"""100% 離線單元測試：非對稱／高凸性獨立策略線（引擎、紙上複盤帳本與回測實驗室）。"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import tempfile
import unittest

import pandas as pd

import quant  # noqa: F401
import finmind_stock_scanner as scanner
from asymmetry_backtest import run_asymmetry_backtest, simulate_capital_pool, summarize_r_trades
from asymmetry_engine import (
    AsymmetryConfig,
    AsymmetryPosition,
    DailyBar,
    ENTRY_MODE_OPEN,
    ENTRY_MODE_PIVOT,
    GatekeeperVerdict,
    REGIME_GREEN,
    REGIME_RED,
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
    apply_corporate_action_adjustment,
    build_candidate_plan,
    ceil_tw_tick,
    classify_index_series_regimes,
    classify_ma_regime_light,
    compute_frozen_stop_loss,
    compute_initial_shares,
    compute_pyramid_add_shares,
    is_limit_down_locked,
    position_from_candidate,
    select_daily_asymmetry_candidates,
    step_portfolio_one_day,
    to_raw_tick_price,
)
from asymmetry_ledger import (
    AsymmetryLedgerStore,
    format_daily_watchlist_markdown,
    run_daily_asymmetry_pipeline,
)
from market_lake import MarketLakeStore


def _make_stock_history(
    stock_id: str,
    dates: list[str],
    closes: list[float],
    *,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
    opens: list[float] | None = None,
    vol_lots: float = 3000.0,
    industry: str = "半導體業",
    adj_factor: float = 1.0,
) -> pd.DataFrame:
    rows = []
    for i, (dt, cl) in enumerate(zip(dates, closes)):
        op = opens[i] if opens is not None else cl
        hi = highs[i] if highs is not None else round(cl * 1.015, 2)
        lo = lows[i] if lows is not None else round(cl * 0.985, 2)
        rows.append(
            {
                "stock_id": stock_id,
                "stock_name": f"測試{stock_id}",
                "market": "上市",
                "industry_category": industry,
                "date": dt,
                "open": op,
                "max": hi,
                "min": lo,
                "close": cl,
                "Trading_Volume": int(vol_lots * 1000),
                "Trading_money": float(vol_lots * 1000 * cl),
                "Trading_turnover": 800,
                "adj_factor": adj_factor,
            }
        )
    return pd.DataFrame(rows)


class AsymmetryEngineTests(unittest.TestCase):
    def test_shared_regime_classifier_matches_live_and_fixes_bear_bounce(self) -> None:
        # 空頭反彈：close >= MA17 但 close < MA45 且 MA45 下彎 ➔ 必須判為 🔴紅燈，不可誤判綠燈
        self.assertEqual(
            classify_ma_regime_light(close=19500.0, ma17=19300.0, prev_ma17=19200.0, ma45=20000.0, prev_ma45=20050.0),
            REGIME_RED,
        )
        # 站上雙線且 17MA 上揚 ➔ 🟢綠燈
        self.assertEqual(
            classify_ma_regime_light(close=21000.0, ma17=20500.0, prev_ma17=20400.0, ma45=20200.0, prev_ma45=20150.0),
            REGIME_GREEN,
        )
        # 跌破 17MA 但守住 45MA ➔ 🟡黃燈
        self.assertEqual(
            classify_ma_regime_light(close=20300.0, ma17=20500.0, prev_ma17=20480.0, ma45=20200.0, prev_ma45=20150.0),
            REGIME_YELLOW,
        )
        # 與 finmind_stock_scanner.evaluate_market_regime 一致
        dts = pd.bdate_range("2026-01-02", periods=60).strftime("%Y-%m-%d").tolist()
        vals = [20000.0 + i * 25.0 for i in range(60)]
        df = pd.DataFrame({"date": dts, "close": vals, "open": vals, "max": vals, "min": vals, "Trading_Volume": 1000})
        live_res = scanner.evaluate_market_regime(df)
        series_map = classify_index_series_regimes(pd.Series(vals, index=dts))
        self.assertEqual(live_res["light"], series_map[dts[-1]])

    def test_stop_loss_clamping_and_tick_alignment(self) -> None:
        # 過緊低點（-0.5%）➔ 夾至 -2.5%
        self.assertAlmostEqual(compute_frozen_stop_loss(100.0, 99.5), 97.5, places=2)
        # 合理結構低點（-4.0%）➔ 保留 low * 0.995 = 95.52
        self.assertAlmostEqual(compute_frozen_stop_loss(100.0, 96.0), 95.52, places=2)
        # 過深低點（-12.0%）➔ 夾至 -6.0%
        self.assertAlmostEqual(compute_frozen_stop_loss(100.0, 88.0), 94.0, places=2)
        # Tick 無條件進位與還原換算
        self.assertEqual(ceil_tw_tick(100.1), 100.5)
        self.assertEqual(ceil_tw_tick(50.01), 50.1)
        self.assertEqual(to_raw_tick_price(90.0, 0.9, stock_id="2330", mode="ceil"), 100.0)
        # 潛伏股現價若低於樞紐下 -6%（導致 SL1 >= close），應自動過濾不產出停損高於現價之卡片
        dts = pd.bdate_range("2026-06-01", periods=12).strftime("%Y-%m-%d").tolist()
        hist_far = _make_stock_history(
            "8213", dts, [40.0] * 12, highs=[40.5] * 4 + [43.5] + [40.5] * 7, lows=[38.0] * 12
        )
        far_cand = build_candidate_plan(
            signal_date=dts[-1],
            stock_id="8213",
            stock_name="遠離樞紐",
            industry_category="電子",
            market="上市",
            sources=[SOURCE_VCP],
            history_df=hist_far,
            market_light=REGIME_GREEN,
        )
        self.assertIsNone(far_cand)

    def test_zero_division_guards_and_closed_form_pyramid_sizing(self) -> None:
        # 進場價 <= 停損價 ➔ 0 股不除零
        self.assertEqual(
            compute_initial_shares(
                entry_price=95.0,
                sl1_price=95.0,
                risk_unit_dollars=10_000.0,
                equity=1_000_000.0,
                available_gross_dollars=1_000_000.0,
                max_single_weight_pct=25.0,
            ),
            0,
        )
        # P_add <= BE ➔ 0 股不除零
        self.assertEqual(
            compute_pyramid_add_shares(
                q1_shares=1000,
                p_add=100.5,
                breakeven_price=100.6,
                risk_unit_dollars=10_000.0,
                current_position_value=100_500.0,
                equity=1_000_000.0,
                available_gross_dollars=800_000.0,
                max_single_weight_pct=25.0,
            ),
            0,
        )
        # 跳空高開加碼：反推股數使回落至 BE（含雙邊摩擦）總虧損 <= 0.5R
        p_add = 108.0
        be = 100.6
        r_dollars = 10_000.0
        q_add = compute_pyramid_add_shares(
            q1_shares=1000,
            p_add=p_add,
            breakeven_price=be,
            risk_unit_dollars=r_dollars,
            current_position_value=108_000.0,
            equity=1_000_000.0,
            available_gross_dollars=800_000.0,
            max_single_weight_pct=25.0,
            friction_pct=0.585,
        )
        self.assertGreater(q_add, 0)
        self.assertLess(q_add, 1000)  # 跳空較高，自動縮量
        worst_loss = q_add * ((p_add - be) + 0.00585 * p_add)
        self.assertLessEqual(worst_loss, 0.5 * r_dollars + 1e-6)

    def test_open_trial_gap_guards_allow_small_dip_and_skip_broken_sl(self) -> None:
        cfg = AsymmetryConfig()
        dts = pd.bdate_range("2026-06-01", periods=15).strftime("%Y-%m-%d").tolist()
        hist = _make_stock_history("2330", dts, [100.0] * 15, lows=[97.0] * 15)
        cand = build_candidate_plan(
            signal_date=dts[-1],
            stock_id="2330",
            stock_name="測試台積",
            industry_category="半導體業",
            market="上市",
            sources=[SOURCE_ALIGNMENT],
            history_df=hist,
            market_light=REGIME_GREEN,
            rs_20d_pct=4.0,
            cfg=cfg,
        )
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand.entry_mode, ENTRY_MODE_OPEN)

        # 小開低（99.2 > SL1 ~96.5）➔ 應正常成交（不可誤殺更好買點）
        p_dip = position_from_candidate(cand, equity=1_000_000.0, use_pyramid=True)
        step_portfolio_one_day(
            [p_dip],
            trade_date="2026-06-22",
            bars_by_stock={"2330": DailyBar("2026-06-22", 99.2, 101.0, 98.5, 100.5, prev_close=100.0, ma17=99.0, ma45=97.0, atr14=2.0)},
            market_light=REGIME_GREEN,
            equity=1_000_000.0,
            cfg=cfg,
        )
        self.assertEqual(p_dip.state, STATE_HALF)
        self.assertEqual(p_dip.entry_price, 99.2)

        # 開低已破停損（Open <= SL1）➔ 直接跳過不買
        p_gap = position_from_candidate(cand, equity=1_000_000.0, use_pyramid=True)
        step_portfolio_one_day(
            [p_gap],
            trade_date="2026-06-22",
            bars_by_stock={"2330": DailyBar("2026-06-22", cand.sl1_adj - 0.5, 99.0, 95.0, 98.0, prev_close=100.0)},
            market_light=REGIME_GREEN,
            equity=1_000_000.0,
            cfg=cfg,
        )
        self.assertEqual(p_gap.state, STATE_EXPIRED)

    def test_same_day_trigger_and_stop_pessimistic_and_limit_down_defer(self) -> None:
        cfg = AsymmetryConfig()
        pos = AsymmetryPosition(
            stock_id="2454",
            stock_name="聯發科",
            industry_category="半導體業",
            signal_date="2026-06-01",
            entry_mode=ENTRY_MODE_PIVOT,
            sources=SOURCE_VCP,
            radar_count=1,
            market_light_at_signal=REGIME_GREEN,
            regime_risk_mult=1.0,
            plan_entry=100.0,
            pivot_price=100.0,
            chase_cap=103.0,
            sl1_price=95.0,
            valid_bars=5,
            risk_unit_dollars=10_000.0,
        )
        # 同日高點觸發 100.0 且低點打到 94.0 ➔ 悲觀認定當日停損
        step_portfolio_one_day(
            [pos],
            trade_date="2026-06-02",
            bars_by_stock={"2454": DailyBar("2026-06-02", 99.0, 101.0, 94.0, 96.0, prev_close=98.5)},
            market_light=REGIME_GREEN,
            equity=1_000_000.0,
            cfg=cfg,
        )
        self.assertEqual(pos.state, STATE_CLOSED)
        self.assertEqual(pos.exit_reason, "STOP_LOSS")
        self.assertEqual(pos.exit_price, 95.0)

        # 跌停鎖死順延至下個打開日開盤出場
        pos2 = AsymmetryPosition(
            stock_id="2454",
            stock_name="聯發科",
            industry_category="半導體業",
            signal_date="2026-06-01",
            entry_mode=ENTRY_MODE_OPEN,
            sources=SOURCE_ALIGNMENT,
            radar_count=1,
            market_light_at_signal=REGIME_GREEN,
            regime_risk_mult=1.0,
            plan_entry=100.0,
            pivot_price=None,
            chase_cap=103.0,
            sl1_price=95.0,
            valid_bars=1,
            risk_unit_dollars=10_000.0,
            state=STATE_HALF,
            entry_date="2026-06-02",
            entry_price=100.0,
            q1_shares=1000,
            total_shares=1000,
            avg_cost=100.0,
            breakeven_price=100.6,
            add_trigger_price=105.0,
            trailing_stop=95.0,
            bars_held=1,
        )
        lock_bar = DailyBar("2026-06-03", 90.0, 90.0, 90.0, 90.0, prev_close=100.0)
        self.assertTrue(is_limit_down_locked(lock_bar))
        step_portfolio_one_day(
            [pos2],
            trade_date="2026-06-03",
            bars_by_stock={"2454": lock_bar},
            market_light=REGIME_GREEN,
            equity=1_000_000.0,
            cfg=cfg,
        )
        self.assertEqual(pos2.state, STATE_HALF)  # 跌停鎖死不得假設以 95 成交
        self.assertTrue(pos2.limit_down_delayed)
        self.assertEqual(pos2.pending_exit_reason, "STOP_LOSS")

        # 隔日打開開盤 88.0 ➔ 以 88.0 出場且標記滑價超損
        step_portfolio_one_day(
            [pos2],
            trade_date="2026-06-04",
            bars_by_stock={"2454": DailyBar("2026-06-04", 88.0, 89.5, 87.0, 88.5, prev_close=90.0)},
            market_light=REGIME_GREEN,
            equity=1_000_000.0,
            cfg=cfg,
        )
        self.assertEqual(pos2.state, STATE_CLOSED)
        self.assertEqual(pos2.exit_price, 88.0)
        self.assertTrue(pos2.slippage_over_plan_r)

    def test_pyramid_priority_over_new_entry_and_unlimited_ratchet_exit(self) -> None:
        cfg = AsymmetryConfig(max_gross_exposure_pct=100.0, max_single_weight_pct=100.0, max_concurrent_positions=8)
        # 舊贏家已滿 80% 資金池，今日預約加碼；同時有新單想開盤搶剩下的 20%
        winner = AsymmetryPosition(
            stock_id="1111",
            stock_name="贏家",
            industry_category="電子",
            signal_date="2026-06-01",
            entry_mode=ENTRY_MODE_OPEN,
            sources=SOURCE_ALIGNMENT,
            radar_count=2,
            market_light_at_signal=REGIME_GREEN,
            regime_risk_mult=1.0,
            plan_entry=100.0,
            pivot_price=None,
            chase_cap=103.0,
            sl1_price=95.0,
            valid_bars=1,
            risk_unit_dollars=10_000.0,
            state=STATE_HALF,
            entry_date="2026-06-02",
            entry_price=100.0,
            q1_shares=8000,
            total_shares=8000,
            avg_cost=100.0,
            breakeven_price=100.6,
            add_trigger_price=105.0,
            trailing_stop=95.0,
            peak_high=106.0,
            peak_close=106.0,
            bars_held=2,
            pending_add=True,
        )
        newcomer = AsymmetryPosition(
            stock_id="2222",
            stock_name="新單",
            industry_category="航運",
            signal_date="2026-06-03",
            entry_mode=ENTRY_MODE_OPEN,
            sources=SOURCE_ALIGNMENT,
            radar_count=1,
            market_light_at_signal=REGIME_GREEN,
            regime_risk_mult=1.0,
            plan_entry=100.0,
            pivot_price=None,
            chase_cap=103.0,
            sl1_price=95.0,
            valid_bars=1,
            risk_unit_dollars=10_000.0,
            state=STATE_PENDING,
        )
        res = step_portfolio_one_day(
            [winner, newcomer],
            trade_date="2026-06-04",
            bars_by_stock={
                "1111": DailyBar("2026-06-04", 106.0, 112.0, 100.0, 111.0, prev_close=106.0, ma17=103.0, ma45=99.0, atr14=2.0),
                "2222": DailyBar("2026-06-04", 100.0, 102.0, 99.0, 101.0, prev_close=100.0, ma17=98.0, ma45=95.0, atr14=2.0),
            },
            market_light=REGIME_GREEN,
            equity=1_000_000.0,
            cfg=cfg,
        )
        # 贏家優先加碼並進入 TRAIL，即使盤中 Low=100.0 摸到 BE 也不會被盤中洗掉（TRAIL 採收盤確認）
        self.assertGreater(winner.add_shares, 0)
        self.assertEqual(winner.state, STATE_TRAIL)
        self.assertEqual(len(res["added_today"]), 1)
        # 棘輪應上移至 max(BE=100.6, MA45=99.0, PeakClose(111)-3*2=105.0) = 105.0
        self.assertAlmostEqual(winner.trailing_stop or 0.0, 105.0, places=2)

        # 續漲至 150 ➔ 棘輪跟升至 144（絕不被固定 TP1/TP2 鎖頂）
        step_portfolio_one_day(
            [winner],
            trade_date="2026-06-05",
            bars_by_stock={
                "1111": DailyBar("2026-06-05", 145.0, 152.0, 144.0, 150.0, prev_close=111.0, ma17=120.0, ma45=108.0, atr14=2.0)
            },
            market_light=REGIME_GREEN,
            equity=1_000_000.0,
            cfg=cfg,
        )
        self.assertAlmostEqual(winner.trailing_stop or 0.0, 144.0, places=2)

        # 回檔但未破 144（ATR 放大不使棘輪倒退，嚴格只升不降）
        step_portfolio_one_day(
            [winner],
            trade_date="2026-06-08",
            bars_by_stock={
                "1111": DailyBar("2026-06-08", 148.0, 149.0, 142.0, 145.0, prev_close=150.0, ma17=125.0, ma45=110.0, atr14=5.0)
            },
            market_light=REGIME_GREEN,
            equity=1_000_000.0,
            cfg=cfg,
        )
        self.assertAlmostEqual(winner.trailing_stop or 0.0, 144.0, places=2)
        self.assertIsNone(winner.pending_exit_reason)

        # 收盤跌破 144 ➔ 預約次日開盤清倉
        step_portfolio_one_day(
            [winner],
            trade_date="2026-06-09",
            bars_by_stock={
                "1111": DailyBar("2026-06-09", 144.5, 145.0, 141.0, 142.0, prev_close=145.0, ma17=128.0, ma45=112.0, atr14=4.0)
            },
            market_light=REGIME_GREEN,
            equity=1_000_000.0,
            cfg=cfg,
        )
        self.assertEqual(winner.pending_exit_reason, "TRAIL_STOP")

        step_portfolio_one_day(
            [winner],
            trade_date="2026-06-10",
            bars_by_stock={
                "1111": DailyBar("2026-06-10", 141.0, 143.0, 140.0, 141.5, prev_close=142.0)
            },
            market_light=REGIME_GREEN,
            equity=1_000_000.0,
            cfg=cfg,
        )
        self.assertEqual(winner.state, STATE_CLOSED)
        self.assertEqual(winner.exit_reason, "TRAIL_STOP")
        self.assertEqual(winner.exit_price, 141.0)
        self.assertGreater(winner.realized_r or 0.0, 20.0)

    def test_dead_money_time_stop_and_halted_day_freeze(self) -> None:
        cfg = AsymmetryConfig()
        pos = AsymmetryPosition(
            stock_id="3008",
            stock_name="死魚股",
            industry_category="光電業",
            signal_date="2026-06-01",
            entry_mode=ENTRY_MODE_OPEN,
            sources=SOURCE_VCP,
            radar_count=1,
            market_light_at_signal=REGIME_GREEN,
            regime_risk_mult=1.0,
            plan_entry=100.0,
            pivot_price=None,
            chase_cap=103.0,
            sl1_price=95.0,
            valid_bars=1,
            risk_unit_dollars=10_000.0,
            state=STATE_HALF,
            entry_date="2026-06-02",
            entry_price=100.0,
            q1_shares=1000,
            total_shares=1000,
            avg_cost=100.0,
            breakeven_price=100.6,
            add_trigger_price=105.0,
            trailing_stop=95.0,
            peak_high=101.0,
            peak_close=100.5,
            bars_held=8,
        )
        # 停牌日（無 bar）：不計入持有日
        step_portfolio_one_day(
            [pos],
            trade_date="2026-06-12",
            bars_by_stock={},
            market_light=REGIME_GREEN,
            equity=1_000_000.0,
            cfg=cfg,
        )
        self.assertEqual(pos.bars_held, 8)
        self.assertIsNone(pos.pending_exit_reason)

        # 第 9 日（未滿 10 日）
        step_portfolio_one_day(
            [pos],
            trade_date="2026-06-15",
            bars_by_stock={"3008": DailyBar("2026-06-15", 100.0, 101.5, 99.0, 100.0, prev_close=100.5)},
            market_light=REGIME_GREEN,
            equity=1_000_000.0,
            cfg=cfg,
        )
        self.assertEqual(pos.bars_held, 9)
        self.assertIsNone(pos.pending_exit_reason)

        # 第 10 日仍未觸及 100 + 0.5*5 = 102.5 ➔ 預約次日開盤 TIME_STOP
        step_portfolio_one_day(
            [pos],
            trade_date="2026-06-16",
            bars_by_stock={"3008": DailyBar("2026-06-16", 100.0, 102.0, 99.0, 100.2, prev_close=100.0)},
            market_light=REGIME_GREEN,
            equity=1_000_000.0,
            cfg=cfg,
        )
        self.assertEqual(pos.bars_held, 10)
        self.assertEqual(pos.pending_exit_reason, "TIME_STOP")

        step_portfolio_one_day(
            [pos],
            trade_date="2026-06-17",
            bars_by_stock={"3008": DailyBar("2026-06-17", 100.1, 101.0, 99.5, 100.0, prev_close=100.2)},
            market_light=REGIME_GREEN,
            equity=1_000_000.0,
            cfg=cfg,
        )
        self.assertEqual(pos.state, STATE_CLOSED)
        self.assertEqual(pos.exit_reason, "TIME_STOP")

    def test_pre_top5_dedup_red_light_filter_and_gatekeeper_hook(self) -> None:
        cfg = AsymmetryConfig(max_daily_picks=2)
        dts = pd.bdate_range("2026-05-01", periods=15).strftime("%Y-%m-%d").tolist()
        frames = [
            _make_stock_history("1001", dts, [100.0] * 15, lows=[97.0] * 15),
            _make_stock_history("1002", dts, [100.0] * 15, lows=[97.0] * 15),
            _make_stock_history("1003", dts, [100.0] * 15, lows=[97.0] * 15),
            _make_stock_history("1004", dts, [100.0] * 15, lows=[97.0] * 15),
        ]
        prices = pd.concat(frames, ignore_index=True)
        er_df = pd.DataFrame(
            [
                {"stock_id": "1001", "stock_name": "已持倉", "radars_hit": f"{SOURCE_VCP},{SOURCE_ACCUM}", "rs_20d_pct": 12.0},
                {"stock_id": "1002", "stock_name": "紅燈低RS", "radars_hit": SOURCE_VCP, "rs_20d_pct": 1.0},
                {"stock_id": "1003", "stock_name": "紅燈共振", "radars_hit": f"{SOURCE_VCP},{SOURCE_ACCUM}", "rs_20d_pct": 2.0},
                {"stock_id": "1004", "stock_name": "紅燈高RS", "radars_hit": SOURCE_VCP, "rs_20d_pct": 8.0},
            ]
        )

        class _Reject1004:
            def filter_candidates(self, candidates, *, as_of_date):
                return [
                    GatekeeperVerdict(stock_id=c.stock_id, pass_minefield=(c.stock_id != "1004"))
                    for c in candidates
                ]

        # 1001 在既有持倉 ➔ 前置排除；1002 單軌且 RS<5% 在紅燈排除；1004 被閘門排除 ➔ 留下 1003
        picked = select_daily_asymmetry_candidates(
            signal_date=dts[-1],
            prices_df=prices,
            early_radar_df=er_df,
            market_light=REGIME_RED,
            excluded_active_ids={"1001"},
            cfg=cfg,
            gatekeeper=_Reject1004(),
        )
        self.assertEqual([c.stock_id for c in picked], ["1003"])


class AsymmetryLedgerAndBacktestTests(unittest.TestCase):
    def test_ledger_idempotency_ex_div_adjust_and_clean_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            lake_path = root / "lake.sqlite3"
            ledger_path = root / "ledger.sqlite3"
            lake = MarketLakeStore(lake_path)

            # 寫入一筆 2026-06-05 除息 ratio=0.90（除息後股價自 100 變 90，不應誤觸原 95 停損！）
            with closing(lake._connect()) as conn:  # noqa: SLF001
                conn.execute(
                    """
                    INSERT INTO corporate_actions (stock_id, ex_date, action_type, cash_div, stock_div, prev_close, ref_price, ratio, source)
                    VALUES ('2330', '2026-06-05', 'EX_DIV', 10.0, 0.0, 100.0, 90.0, 0.90, 'TEST')
                    """
                )
                conn.commit()

            dts = pd.bdate_range("2026-05-15", periods=15).strftime("%Y-%m-%d").tolist()
            # 確保 dts[-2] = 2026-06-04, dts[-1] = 2026-06-05
            dts = dts[:13] + ["2026-06-04", "2026-06-05"]
            closes_day1 = [100.0] * 14
            prices_d1 = _make_stock_history("2330", dts[:14], closes_day1, lows=[97.0] * 14)
            er_d1 = pd.DataFrame([{"stock_id": "2330", "stock_name": "台積電", "radars_hit": f"{SOURCE_VCP},{SOURCE_ACCUM}", "rs_20d_pct": 6.0}])
            cfg_dict = {"asymmetry_ledger_db_path": str(ledger_path)}

            # 同日連跑兩次：冪等不重複
            r1 = run_daily_asymmetry_pipeline(
                signal_date="2026-06-04",
                prices_df=prices_d1,
                early_radar_df=er_d1,
                market_light=REGIME_GREEN,
                config=cfg_dict,
                output_dir=root / "reports",
                lake_store=lake,
            )
            r2 = run_daily_asymmetry_pipeline(
                signal_date="2026-06-04",
                prices_df=prices_d1,
                early_radar_df=er_d1,
                market_light=REGIME_GREEN,
                config=cfg_dict,
                output_dir=root / "reports",
                lake_store=lake,
            )
            self.assertEqual(r1["inserted_positions"], 1)
            self.assertEqual(r2["inserted_positions"], 0)
            # 文案不可包含內部開發代號（AGENTS.md 第 3 條）
            for forbidden in ("Stage 1", "0 Token", "19:00", "alignment_v65", "asymmetry_v1", "SASD"):
                self.assertNotIn(forbidden, r1["watchlist_markdown"])

            # 先將該部位推進至 HALF (entry=100, SL1=96.5)，再測 2026-06-05 除息價 90.0（調整後 SL1=86.85）不被誤殺
            store = AsymmetryLedgerStore(ledger_path)
            with closing(store._connect()) as conn:  # noqa: SLF001
                conn.execute(
                    """
                    UPDATE asymmetry_paper_positions
                    SET state='HALF', entry_date='2026-06-04', entry_price=100.0, q1_shares=1000,
                        total_shares=1000, avg_cost=100.0, sl1_price=96.5, breakeven_price=100.6,
                        add_trigger_price=103.5, trailing_stop=96.5, bars_held=1, last_processed_date='2026-06-04'
                    WHERE stock_id='2330'
                    """
                )
                conn.commit()

            prices_d2 = _make_stock_history("2330", dts, [100.0] * 14 + [90.5], lows=[97.0] * 14 + [89.0], highs=[101.0] * 14 + [91.5])
            bf1 = store.backfill_until(
                as_of_date="2026-06-05",
                prices_df=prices_d2,
                cfg=AsymmetryConfig.from_scanner_config(cfg_dict),
                default_market_light=REGIME_GREEN,
                lake_store=lake,
            )
            self.assertEqual(bf1["days_replayed"], 1)
            pos_after = store.list_positions()[0]
            self.assertEqual(pos_after.state, STATE_HALF)  # 除息後 89.0 > 86.85，未誤觸停損！
            self.assertAlmostEqual(pos_after.sl1_price, 96.5 * 0.90, places=2)
            self.assertTrue(any("EX_DIV_ADJUST" in e for e in pos_after.event_log))

            # 同日再跑一次回填：不可二次乘上 0.90
            bf2 = store.backfill_until(
                as_of_date="2026-06-05",
                prices_df=prices_d2,
                cfg=AsymmetryConfig.from_scanner_config(cfg_dict),
                default_market_light=REGIME_GREEN,
                lake_store=lake,
            )
            self.assertEqual(bf2["days_replayed"], 0)
            pos_after2 = store.list_positions()[0]
            self.assertAlmostEqual(pos_after2.sl1_price, 96.5 * 0.90, places=2)

    def test_backtest_insufficient_data_graceful_and_synthetic_full_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            # 1. 空資料湖友善防呆不崩潰
            empty_lake = root / "empty.sqlite3"
            MarketLakeStore(empty_lake)
            res_empty = run_asymmetry_backtest(empty_lake, output_path=root / "empty_report.md")
            self.assertEqual(res_empty["status"], "INSUFFICIENT_DATA")
            self.assertTrue((root / "empty_report.md").is_file())

            # 2. 合成多月資料（含大盤 TAIEX、VCP 壓縮後飆漲股、震盪死魚股）跑完完整四節報表
            syn_lake = root / "syn.sqlite3"
            store = MarketLakeStore(syn_lake)
            dts = pd.bdate_range("2025-01-02", periods=130).strftime("%Y-%m-%d").tolist()

            with closing(store._connect()) as conn:  # noqa: SLF001
                conn.execute(
                    "INSERT INTO stock_master (stock_id, stock_name, market, industry_category, status) VALUES ('2330', '台積電', '上市', '半導體業', 'ACTIVE')"
                )
                conn.execute(
                    "INSERT INTO stock_master (stock_id, stock_name, market, industry_category, status) VALUES ('2603', '長榮', '上市', '航運業', 'ACTIVE')"
                )
                # TAIEX 穩步偏多
                for i, dt in enumerate(dts):
                    idx_c = 20000.0 + i * 20.0
                    conn.execute(
                        "INSERT INTO index_daily (symbol, date, open, high, low, close, volume) VALUES ('TAIEX', ?, ?, ?, ?, ?, 100000)",
                        (dt, idx_c, idx_c * 1.005, idx_c * 0.995, idx_c),
                    )
                    # 2330：前 50 日大波動、50~70 日極致量縮壓縮(VCP)、71~110 日噴出飆漲、111~129 日回檔破線出場
                    if i < 50:
                        cl = 100.0 + (8.0 if i % 4 < 2 else -8.0)
                        vol = 5_000_000
                    elif i < 72:
                        cl = 100.0 + (i - 50) * 0.05
                        vol = 2_000_000
                    elif i < 110:
                        cl = 101.2 + (i - 71) * 1.8
                        vol = 6_000_000
                    else:
                        cl = max(120.0, 170.0 - (i - 109) * 3.0)
                        vol = 4_000_000
                    op, hi, lo = cl, round(cl * 1.01, 2), round(cl * 0.99, 2)
                    conn.execute(
                        """
                        INSERT INTO daily_bars (stock_id, date, market, open, high, low, close, volume_shares, turnover_twd, transactions, adj_factor, adj_open, adj_high, adj_low, adj_close)
                        VALUES ('2330', ?, '上市', ?, ?, ?, ?, ?, ?, 1500, 1.0, ?, ?, ?, ?)
                        """,
                        (dt, op, hi, lo, cl, vol, vol * cl, op, hi, lo, cl),
                    )
                conn.commit()

            report_p = root / "syn_report.md"
            res = run_asymmetry_backtest(syn_lake, output_path=report_p)
            self.assertEqual(res["status"], "OK")
            self.assertTrue(report_p.is_file())
            md = res["markdown"]
            self.assertIn("一、全訊號無上限 R 倍數分佈", md)
            self.assertIn("二、消融對照：兩階右側加碼 vs 單筆 100% 不加碼", md)
            self.assertIn("三、大盤三色燈分層檢核", md)
            self.assertIn("四、模擬資金池表現", md)
            # VCP 壓縮應成功捕捉這檔趨勢贏家
            self.assertGreaterEqual(res["signal_stats_pyramid"]["vcp_coil"]["signals"], 1)

    def test_config_validation_accepts_asymmetry_keys(self) -> None:
        cfg = scanner.load_scan_config(Path("finmind_scanner.json"))
        self.assertTrue(cfg["enable_asymmetry_track"])
        self.assertEqual(cfg["asymmetry_max_daily_picks"], 5)
        self.assertEqual(cfg["asymmetry_max_concurrent_positions"], 8)
        self.assertEqual(cfg["asymmetry_max_gross_exposure_pct"], 100)


if __name__ == "__main__":
    unittest.main()
