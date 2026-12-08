"""SASD v5.4.0 Phase 1 ~ Phase 3 端到端整合與微結構風控閉環驗收測試。"""

from __future__ import annotations

from pathlib import Path
import unittest

import pandas as pd

import sys

_ROOT = Path(__file__).resolve().parent.parent
for _sub in (_ROOT, _ROOT / "services", _ROOT / "quant", _ROOT / "taishin"):
    if str(_sub) not in sys.path:
        sys.path.insert(0, str(_sub))

from finmind_stock_scanner import (
    classify_daily_margin_efficiency,
    compensate_ex_dividend_gaps,
    compute_deterministic_trade_setup,
    evaluate_disposition_risk,
    evaluate_weekly_tdcc_anchor,
    extract_ex_dividend_dates,
    is_mandatory_margin_covering_window,
    passes_liquidity_median_guard,
)
from macro_context import RegimeRouter
from taxonomy_service import build_sector_metrics_from_prices, compute_sector_breadth


class TestPhase1To3EndToEndIntegration(unittest.TestCase):
    def test_liquidity_median_and_disposition_risk(self) -> None:
        dates = pd.bdate_range("2026-09-01", periods=20)
        money = [8_000_000.0] * 19 + [600_000_000.0]
        closes = [100.0] * 14 + [105.0, 112.0, 119.0, 126.0, 132.0, 138.0]
        df = pd.DataFrame(
            {
                "date": [d.strftime("%Y-%m-%d") for d in dates],
                "open": [c - 1.0 for c in closes],
                "max": [c + 4.5 for c in closes],
                "min": [c - 4.5 for c in closes],
                "close": closes,
                "Trading_Volume": [16_000_000.0] * 20,
                "Trading_money": money,
            }
        )
        self.assertFalse(passes_liquidity_median_guard(df, min_median_turnover=50_000_000.0))

        # 5 日漲幅 >= 25% (+38%) 觸發處置過熱預警
        disp_tag = evaluate_disposition_risk(df, shares_outstanding=100_000_000.0)
        self.assertIn("處置", disp_tag)

    def test_ex_dividend_compensation_and_covering_calendar(self) -> None:
        dates = pd.bdate_range("2026-10-01", periods=65)
        closes = [105.0] * 45 + [99.0 + i * 0.25 for i in range(20)]
        df = pd.DataFrame(
            {
                "date": [d.strftime("%Y-%m-%d") for d in dates],
                "open": closes,
                "max": [c + 0.5 for c in closes],
                "min": [c - 0.5 for c in closes],
                "close": closes,
                "Trading_Volume": [3_000_000.0] * 45 + [1_500_000.0] * 20,
            }
        )
        ex_str = dates[45].strftime("%Y-%m-%d")
        div_df = pd.DataFrame(
            [{"ex_dividend_date": ex_str, "cash_dividend": 6.0, "stock_dividend": 0.0}]
        )
        ex_dates = extract_ex_dividend_dates(div_df)
        self.assertEqual(ex_dates, [dates[45].date()])
        self.assertTrue(is_mandatory_margin_covering_window(dates[41].date(), ex_dates))

        adj = compensate_ex_dividend_gaps(df, div_df)
        self.assertLess(float(adj["close"].iloc[0]), 100.0)
        self.assertEqual(float(adj["raw_close"].iloc[0]), 105.0)
        setup = compute_deterministic_trade_setup(adj)
        self.assertLess(float(setup["volume_poc_60d"]), float(setup["close_t"]))

    def test_chip_microstructure_and_sector_breadth(self) -> None:
        lock_res = classify_daily_margin_efficiency(
            open_p=100.0,
            high_p=107.0,
            low_p=99.5,
            close_p=106.5,
            prev_close_p=100.0,
            volume_lots=1100.0,
            margin_net_change_lots=220.0,
            inst_net_buy_lots=80.0,
            trust_holding_pct=2.5,
            trust_3d_net_buy_lots=40.0,
            return_10d_pct=9.0,
        )
        self.assertEqual(lock_res.margin_pattern, "MAIN_FORCE_MARGIN_LOCK")
        self.assertIn("主力融資鎖碼", lock_res.semantic_tag)

        trap_res = classify_daily_margin_efficiency(
            open_p=104.0,
            high_p=110.0,
            low_p=100.0,
            close_p=100.5,
            prev_close_p=103.5,
            volume_lots=1100.0,
            margin_net_change_lots=220.0,
            inst_net_buy_lots=-150.0,
            trust_holding_pct=0.0,
            trust_3d_net_buy_lots=-30.0,
            return_10d_pct=20.0,
        )
        self.assertEqual(trap_res.margin_pattern, "RETAIL_MARGIN_CHASING_TRAP")
        self.assertIn("散戶融資套牢警訊", trap_res.semantic_tag)

        rows = []
        for d, big, ppl in (("2026-10-23", 50.0, 10000), ("2026-10-30", 51.0, 9600), ("2026-11-06", 52.5, 9200)):
            rows.append({"date": d, "HoldingSharesLevel": "1-999", "percent": 10.0, "people": ppl - 20})
            rows.append({"date": d, "HoldingSharesLevel": "1,000,001以上", "percent": big, "people": 20})
            rows.append({"date": d, "HoldingSharesLevel": "total", "percent": 100.0, "people": ppl})
        tdcc_info = evaluate_weekly_tdcc_anchor(pd.DataFrame(rows), 5_000_000_000.0)
        self.assertIsNotNone(tdcc_info)
        assert tdcc_info is not None
        self.assertGreater(float(tdcc_info["major_holder_2w_diff"]), 0.0)
        self.assertIn("1000 張以上大戶", str(tdcc_info["summary"]))

        # Sector breadth from prices
        p_dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2026-09-01", periods=20)]
        p_rows = []
        for sid, base, step in (("3017", 100.0, 1.0), ("3324", 100.0, 0.8), ("2421", 100.0, -0.6), ("6230", 100.0, -0.8)):
            for i, d_str in enumerate(p_dates):
                p_rows.append({"stock_id": sid, "date": d_str, "close": base + step * i, "industry_category": "電子零組件"})
        u_metrics = build_sector_metrics_from_prices(pd.DataFrame(p_rows))
        tax_map = {sid: {"sub_industry": "AI伺服器散熱"} for sid in ("3017", "3324", "2421", "6230")}
        breadth = compute_sector_breadth("AI伺服器散熱", u_metrics, taxonomy_records=tax_map, target_stock_id="3017")
        self.assertAlmostEqual(breadth["breadth_pct"], 50.0)
        self.assertGreaterEqual(breadth["return_percentile"], 75.0)

    def test_dual_index_regime_router_series_and_futures_override(self) -> None:
        twse_up = [22000.0 + i * 50.0 for i in range(25)]
        tpex_up = [250.0 + i * 1.0 for i in range(25)]
        router = RegimeRouter()
        q_green = router.evaluate_from_series(
            twse_up,
            tpex_up,
            foreign_futures_net_short_change=0.0,
            foreign_futures_total_net_short=10000.0,
        )
        assert q_green is not None
        self.assertEqual(q_green["quota"]["regime_state"], "GREEN_BULL")
        self.assertEqual(q_green["quota"]["max_right_breakout_picks"], 3)

        q_yellow = router.evaluate_from_series(
            twse_up,
            tpex_up,
            foreign_futures_net_short_change=4000.0,
            foreign_futures_total_net_short=15000.0,
        )
        assert q_yellow is not None
        self.assertEqual(q_yellow["quota"]["regime_state"], "YELLOW_ROTATION")
        self.assertEqual(q_yellow["quota"]["max_right_breakout_picks"], 1)

        twse_down = [23000.0 - i * 60.0 for i in range(25)]
        tpex_down = [270.0 - i * 1.2 for i in range(25)]
        q_red = router.evaluate_from_series(
            twse_down,
            tpex_down,
            foreign_futures_net_short_change=500.0,
            foreign_futures_total_net_short=20000.0,
        )
        assert q_red is not None
        self.assertEqual(q_red["quota"]["regime_state"], "RED_DEFENSIVE")
        self.assertEqual(q_red["quota"]["max_right_breakout_picks"], 0)


if __name__ == "__main__":
    unittest.main()
