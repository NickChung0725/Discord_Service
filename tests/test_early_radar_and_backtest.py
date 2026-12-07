"""SASD v6.5.0 PLAN 3 單元測試：早期潛伏雷達 (`quant/early_radar.py`) 與回測實驗室 (`quant/backtest_lab.py`)."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

import numpy as np
import pandas as pd

import tests  # noqa: F401
from backtest_lab import (
    audit_ai_and_behavior,
    compare_strategies,
    compute_cohens_d,
    evaluate_trade_horizons,
    mine_winner_fingerprints,
    summarize_return_series,
)
from early_radar import (
    evaluate_radar_a_accum,
    evaluate_radar_b_vcp,
    evaluate_radar_c_turnaround,
    scan_early_radars,
)
from market_lake import MarketLakeStore, PRIVATE_TRADES_SCHEMA_SQL


class EarlyRadarAndBacktestTests(unittest.TestCase):
    def test_radar_a_b_c_unit_rules(self) -> None:
        base_tech = {
            "close": 102.0,
            "ma17": 100.0,
            "ma45": 99.5,
            "ma117": 105.0,
            "ma189": 104.0,
            "bias17_pct": 2.0,
            "ma17_ma45_gap_pct": 0.5,
            "day_ret_pct": 1.2,
            "close_strength": 0.80,
            "vol_ratio_5_20": 0.62,
            "day_vol_ratio": 1.8,
            "ma17_rising": True,
            "ma189_slope_20d": 0.1,
            "bb_width_pct_rank": 12.0,
            "rs_20d_pct": 4.5,
        }
        ok_a, sc_a, _ = evaluate_radar_a_accum(
            base_tech,
            rev_info={"yoy_pct": 32.0, "prev_yoy_pct": 24.0, "mom_pct": 5.0},
            inst_info={"trust_5d_lots": 600.0, "inst_5d_lots": 1200.0, "inst_pos_days_5d": 4},
            tdcc_info={"pct_1000_diff": 0.8},
        )
        self.assertTrue(ok_a)
        self.assertGreater(sc_a, 70.0)

        # 股價已起飛 (bias17 = +9%) -> Radar A 應排除
        over_tech = dict(base_tech, bias17_pct=9.0)
        self.assertFalse(
            evaluate_radar_a_accum(
                over_tech,
                rev_info={"yoy_pct": 40.0, "prev_yoy_pct": 20.0, "mom_pct": 10.0},
                inst_info={"trust_5d_lots": 1000.0, "inst_5d_lots": 2000.0, "inst_pos_days_5d": 5},
            )[0]
        )

        # Radar B: VCP 壓縮命中；若量未縮 (vol_ratio=1.1) 應拒絕
        ok_b, sc_b, _ = evaluate_radar_b_vcp(base_tech)
        self.assertTrue(ok_b)
        self.assertGreater(sc_b, 40.0)
        self.assertFalse(evaluate_radar_b_vcp(dict(base_tech, vol_ratio_5_20=1.1))[0])

        # Radar C: Stage 1->2 底部轉強命中；若已經 45>117>189 則留給 19:00 右側策略
        ok_c, sc_c, _ = evaluate_radar_c_turnaround(base_tech, inst_info={"inst_5d_lots": 300.0})
        self.assertTrue(ok_c)
        self.assertGreater(sc_c, 50.0)
        self.assertFalse(evaluate_radar_c_turnaround(dict(base_tech, ma45=110.0, ma117=105.0, ma189=100.0))[0])

    def test_scan_early_radars_respects_pit_revenue_and_disposition(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = MarketLakeStore(Path(td) / "lake.sqlite3")
            dates = pd.bdate_range("2026-06-01", periods=90)
            # 先寬幅震盪（每日漲跌 < 5%，不觸發 11% 異常跳空防呆）、最後 25 日橫盤收斂＋近 6 日量縮
            closes = [100.0 + 6.0 * float(np.sin(i * 0.5)) for i in range(60)] + [102.0 + (0.15 if i % 2 == 0 else -0.15) for i in range(30)]
            vols = [5_000_000] * 84 + [2_000_000] * 6
            bars = []
            for d, c, v in zip(dates, closes, vols):
                bars.append(
                    {
                        "stock_id": "2301",
                        "stock_name": "測試光寶",
                        "date": d.strftime("%Y-%m-%d"),
                        "market": "上市",
                        "open": c,
                        "high": c + 0.5,
                        "low": c - 0.5,
                        "close": c,
                        "volume_shares": v,
                        "turnover_twd": c * v,
                        "transactions": 1500,
                    }
                )
            store.upsert_daily_bars(bars)
            last_iso = dates[-1].strftime("%Y-%m-%d")
            # 塞入一筆「尚未揭露」的未來月營收 (available_date > last_iso)
            store.upsert_monthly_revenue(
                [{"stock_id": "2301", "rev_ym": "2026-10", "revenue": 2e9, "mom_pct": 15.0, "yoy_pct": 55.0, "available_date": "2099-01-10"}]
            )
            store.upsert_institutional(
                [{"stock_id": "2301", "date": d.strftime("%Y-%m-%d"), "trust_net_shares": 300_000, "total_net_shares": 600_000} for d in dates[-5:]]
            )

            prices_df = store.load_bars_dataframe("2026-06-01", last_iso)
            res = scan_early_radars(prices_df, as_of=last_iso, lake_store=store)
            self.assertEqual(len(res), 1)
            # 因為月營收尚未揭露，絕對不可觸發 FUND_CHIP_ACCUM（僅應命中 VCP_COIL）
            self.assertEqual(res.iloc[0]["radars_hit"], "VCP_COIL")

            # 若標記為處置股 -> 直接排除
            res_disp = scan_early_radars(prices_df, as_of=last_iso, lake_store=store, disposition_ids={"2301"})
            self.assertTrue(res_disp.empty)

    def test_evaluate_trade_horizons_pessimistic_stop_first_and_friction(self) -> None:
        future = pd.DataFrame(
            [
                {"open": 100.0, "max": 115.0, "min": 90.0, "close": 108.0},  # 同日觸及 SL=92 與 TP=112
                {"open": 108.0, "max": 110.0, "min": 105.0, "close": 109.0},
                {"open": 109.0, "max": 111.0, "min": 107.0, "close": 110.0},
                {"open": 110.0, "max": 112.0, "min": 108.0, "close": 111.0},
                {"open": 111.0, "max": 113.0, "min": 109.0, "close": 112.0},
            ]
        )
        ev = evaluate_trade_horizons(future, friction_pct=0.585, stop_loss=92.0, take_profit=112.0)
        assert ev is not None
        self.assertEqual(ev["outcome_sl_tp"], "STOP_LOSS")
        self.assertAlmostEqual(ev["entry_price"], 100.585, places=3)
        self.assertAlmostEqual(ev["ret_5d_pct"], (112.0 / 100.585 - 1.0) * 100.0, places=2)
        self.assertIsNone(ev["ret_10d_pct"])

    def test_cohens_d_and_return_summary(self) -> None:
        d = compute_cohens_d([10, 12, 11, 13, 14], [1, 2, 3, 2, 1])
        assert d is not None
        self.assertGreater(d, 5.0)
        sm = summarize_return_series([10.0, -5.0, -2.0, -3.0, 20.0])
        self.assertEqual(sm["count"], 5)
        self.assertEqual(sm["win_rate_pct"], 40.0)
        self.assertEqual(sm["profit_factor"], 3.0)
        self.assertEqual(sm["max_consec_losses"], 3)

    def test_mine_winners_compare_and_audit_ai_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_p = Path(td) / "lake.sqlite3"
            priv_p = Path(td) / "private.sqlite3"
            store = MarketLakeStore(db_p)
            dates = pd.bdate_range("2025-01-01", periods=250)
            # 構造緩漲 + 一段 20 日 +35% 波段飆股
            closes = [80.0 + i * 0.05 for i in range(195)] + [89.75 * (1.018 ** k) for k in range(1, 31)] + [145.0] * 25
            bars = [
                {
                    "stock_id": "2382",
                    "stock_name": "測試廣達",
                    "date": dt.strftime("%Y-%m-%d"),
                    "market": "上市",
                    "open": c,
                    "high": c * 1.01,
                    "low": c * 0.99,
                    "close": c,
                    "volume_shares": 4_000_000,
                    "turnover_twd": c * 4_000_000,
                    "transactions": 2500,
                }
                for dt, c in zip(dates, closes)
            ]
            store.upsert_daily_bars(bars)
            store.upsert_index_daily(
                [{"symbol": "TAIEX", "date": dt.strftime("%Y-%m-%d"), "close": 22000.0 + i * 5.0} for i, dt in enumerate(dates)]
            )

            # 寫入模擬 Signal_Audit_Log & 私人隔離 DB
            with closing(sqlite3.connect(db_p)) as conn:
                conn.execute(
                    """
                    INSERT INTO sheet_signal_history (
                        source_tab, pk_key, signal_date, strategy_id, pick_category,
                        stock_id, stock_name, score, audit_grade, outcome_status_10d,
                        net_return_5d_pct, net_return_10d_pct, mfe_10d_pct, mae_10d_pct
                    ) VALUES ('Signal_Audit_Log', '1', '2026-11-01', 'alignment_2130', 'TOP_PICK', '2382', '測試廣達', 2.1, 'S_TIER_SNIPER', 'TP1_HIT_WIN', 4.5, 9.2, 11.0, -1.5)
                    """
                )
                conn.commit()
            with closing(sqlite3.connect(priv_p)) as pconn:
                pconn.executescript(PRIVATE_TRADES_SCHEMA_SQL)
                pconn.execute(
                    "INSERT INTO personal_realized_pnl VALUES ('p1','2026-11-10','REALIZED_PNL','2382','測試廣達',0,200,100,105,21000,900,4.5)"
                )
                pconn.execute(
                    "INSERT INTO personal_realized_pnl VALUES ('p2','2026-11-15','REALIZED_PNL','3034','聯詠',0,100,582,455,45500,-12700,-22.0)"
                )
                pconn.commit()

            mw = mine_winner_fingerprints(db_p, output_path=Path(td) / "wf.md")
            self.assertGreaterEqual(mw["winner_events"], 1)
            self.assertTrue((Path(td) / "wf.md").is_file())

            cs = compare_strategies(db_p, sample_step_days=2, output_path=Path(td) / "cs.md")
            self.assertTrue((Path(td) / "cs.md").is_file())
            self.assertIn("alignment_v65", cs["records"])

            aa = audit_ai_and_behavior(db_p, private_db_path=priv_p, output_path=Path(td) / "PRIVATE_aa.md")
            self.assertTrue(aa["is_private"])
            self.assertIn("處置效應比值", aa["markdown"])


if __name__ == "__main__":
    unittest.main()
