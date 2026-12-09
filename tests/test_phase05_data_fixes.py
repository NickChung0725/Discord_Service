"""v7.0.3 階段 0.5：Prompt 數據地基修復 ＋ 路線 A「排雷＋硬事實雷達」測試。"""

from __future__ import annotations

from datetime import datetime, timezone
import sys
from pathlib import Path
import unittest

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT, ROOT / "quant", ROOT / "taishin", ROOT / "services"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from finmind_stock_scanner import (  # noqa: E402
    _classify_candle_shadow,
    backfill_market_regime_ma189,
)
from services.news_intel_service import (  # noqa: E402
    has_hard_fact_signal,
    is_pr_fluff_title,
    is_relevant_macro_article,
    is_risk_event_title,
)
from quant.taxonomy_service import compute_sector_median_pe  # noqa: E402


class CandleThresholdTests(unittest.TestCase):
    def test_small_black_candle_not_long_black(self) -> None:
        # 12/08 遠傳：開 106.0 高 106.5 低 104.5 收 104.5（實體 -1.4%）
        self.assertNotEqual(_classify_candle_shadow(106.0, 106.5, 104.5, 104.5), "🌧️實體長黑")

    def test_real_long_black_still_flagged(self) -> None:
        self.assertEqual(_classify_candle_shadow(110.0, 110.2, 104.9, 105.0), "🌧️實體長黑")


class Ma189BackfillTests(unittest.TestCase):
    def test_backfill_replaces_insufficient_text(self) -> None:
        n = 260
        prices = pd.DataFrame(
            {
                "date": pd.date_range("2025-01-01", periods=n, freq="B").strftime("%Y-%m-%d"),
                "open": np.linspace(100, 130, n),
                "high": np.linspace(101, 131, n),
                "low": np.linspace(99, 129, n),
                "close": np.linspace(100, 130, n),
                "volume": [1000] * n,
            }
        )
        regime = {"summary": "🔴紅燈｜0050（189MA 資料不足）", "MA189": None}
        self.assertTrue(backfill_market_regime_ma189(regime, prices))
        self.assertNotIn("資料不足", regime["summary"])
        self.assertIsNotNone(regime["MA189"])

    def test_backfill_noop_when_already_present(self) -> None:
        regime = {"summary": "189MA 42,469.70"}
        self.assertFalse(backfill_market_regime_ma189(regime, pd.DataFrame()))


class SectorPeTests(unittest.TestCase):
    def test_three_peer_telecom_not_fallback_to_default(self) -> None:
        pe_map = {"telecom": [23.0, 25.0, 26.0], "其他": [10.0, 11.0, 12.0, 13.0]}
        self.assertEqual(compute_sector_median_pe("telecom", pe_map), 25.0)


class NewsRouteATests(unittest.TestCase):
    def test_risk_events_detected(self) -> None:
        for t in (
            "XX公司董事會通過現金增資發行新股 折價發行",
            "YY董事長申報轉讓持股 逾千張",
            "ZZ列入處置股票 分盤交易",
            "AA客戶砍單衝擊本季出貨",
            "BB公司擬發行無擔保CB 30億元",
            "CC公司認列資產減損衝擊單季獲利",
        ):
            self.assertTrue(is_risk_event_title(t), t)

    def test_insider_buying_not_flagged_as_risk(self) -> None:
        for t in (
            "XX董事長自掏腰包增持自家股票500張",
            "YY大股東買超自家股票展現信心",
            "ZZ公司AI伺服器PCB產能滿載 訂單看至明年",
        ):
            self.assertFalse(is_risk_event_title(t), t)

    def test_pr_fluff_dropped_but_hard_fact_kept(self) -> None:
        fluff = "遠傳攜手博弘雲端 加速企業AI落地"
        self.assertTrue(is_pr_fluff_title(fluff))
        self.assertFalse(has_hard_fact_signal(fluff))
        self.assertTrue(is_pr_fluff_title("AI賦能社區共照 醫療科技展登場"))
        hard = "鈊象11月營收22.45億元 年增35% 創同期新高"
        self.assertTrue(has_hard_fact_signal(hard))

    def test_macro_noise_filtered_and_finance_kept(self) -> None:
        self.assertFalse(is_relevant_macro_article("紐約地鐵亞裔女子遭襲擊 警方通緝嫌犯", "社會新聞"))
        self.assertFalse(is_relevant_macro_article("德國極右翼取得邦總理席次", "AI 地方選舉"))
        self.assertTrue(is_relevant_macro_article("輝達延後申報10-Q 甲骨文CDS創高", ""))
        self.assertTrue(is_relevant_macro_article("全球半導體設備資本支出回溫", ""))
        self.assertTrue(is_relevant_macro_article("台灣強震波及台積電晶圓廠 市場關注產能", ""))
        self.assertTrue(is_relevant_macro_article("標題中性", "聯準會本週決議利率 市場押注暫停升息"))


class MacroIntradayTests(unittest.TestCase):
    def _make_session(self, payload: dict):
        class _Resp:
            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict:
                return payload

        class _Sess:
            def get(self, *a, **k):
                return _Resp()

        return _Sess()

    def test_intraday_bar_dropped_not_labeled_close(self) -> None:
        from taishin.macro_context import fetch_yahoo_quote_snapshot

        now = int(datetime.now(timezone.utc).timestamp())
        day = 86400
        ts = [now - 3 * day, now - 2 * day, now - day, now - 600]
        closes = [100.0, 98.0, 96.0, 96.5]  # 最後一根為盤中未完成 K 棒
        payload = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "regularMarketPrice": 96.5,
                            "regularMarketTime": now - 600,
                            "currentTradingPeriod": {"regular": {"start": now - 3600, "end": now + 3 * 3600}},
                        },
                        "timestamp": ts,
                        "indicators": {"quote": [{"close": closes}]},
                    }
                ]
            }
        }
        snap = fetch_yahoo_quote_snapshot("^SOX", session=self._make_session(payload))
        assert snap is not None
        self.assertTrue(snap["intraday_dropped"])
        self.assertEqual(snap["price"], 96.0)  # 回退至最近完整收盤

    def test_premarket_does_not_drop_yesterday_completed_close(self) -> None:
        """台灣時間 21:30 冬令（美東 08:30 盤前）：regular 已指向今日盤，但 reg_ts 為昨日收盤，嚴禁誤砍退回 T-2。"""
        from taishin.macro_context import fetch_yahoo_quote_snapshot

        now = int(datetime.now(timezone.utc).timestamp())
        day = 86400
        yday_close_ts = now - 16 * 3600
        ts = [yday_close_ts - 2 * day, yday_close_ts - day, yday_close_ts]
        closes = [100.0, 98.0, 96.5]
        payload = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "regularMarketPrice": 96.5,
                            "regularMarketTime": yday_close_ts,
                            "currentTradingPeriod": {
                                "regular": {"start": now + 3600, "end": now + 7 * 3600},
                            },
                        },
                        "timestamp": ts,
                        "indicators": {"quote": [{"close": closes}]},
                    }
                ]
            }
        }
        snap = fetch_yahoo_quote_snapshot("^SOX", session=self._make_session(payload))
        assert snap is not None
        self.assertFalse(snap["intraday_dropped"])
        self.assertEqual(snap["price"], 96.5)  # 必須保留昨日完整收盤，不可誤砍變 98.0


class DeseasonalizedForwardEpsTests(unittest.TestCase):
    def test_seasonal_telecom_peak_not_inflated(self) -> None:
        """4904 遠傳 9~10 月 iPhone 旺季不可因近 2 月 × 12 與淡季高 OPM 錯配膨脹到 5.14 元。"""
        from quant.fundamental_analyzer import _analyze_revenue_momentum, _compute_forward_valuation

        # 真實 4904 近 12 個月營收（單位：元，newest first）
        revs_yi = [
            ("2026-10", 116.18, 5.32),
            ("2026-09", 109.62, 8.71),
            ("2026-08", 95.47, 15.65),
            ("2026-07", 92.52, 14.87),
            ("2026-06", 96.22, 15.90),
            ("2026-05", 95.02, 13.73),
            ("2026-04", 95.40, 11.34),
            ("2026-03", 91.36, 3.65),
            ("2026-02", 90.05, 5.09),
            ("2026-01", 96.63, 11.60),
            ("2025-12", 113.41, 13.50),
            ("2025-11", 103.12, 10.50),
        ]
        monthly = [{"rev_ym": ym, "revenue": v * 1e8, "yoy_pct": yoy} for ym, v, yoy in revs_yi]
        rev_res = _analyze_revenue_momentum(monthly)
        # 舊法 112.90 * 12 = 1354.8 億；去季節化上限壓回約 1295 億
        self.assertLess(float(rev_res["implied_annual_revenue"]), 1310.0 * 1e8)

        stmts = [
            {"year_qtr": "2026Q3", "op_margin_pct": 16.63, "parent_net_margin_pct": 12.35},
            {"year_qtr": "2026Q2", "op_margin_pct": 17.52, "parent_net_margin_pct": 13.99},
            {"year_qtr": "2026Q1", "op_margin_pct": 17.63, "parent_net_margin_pct": 13.34},
            {"year_qtr": "2025Q4", "op_margin_pct": 14.21, "parent_net_margin_pct": 11.22},
        ]
        val = _compute_forward_valuation(
            implied_annual_revenue=float(rev_res["implied_annual_revenue"]),
            quarterly_statements=stmts,
            safe_weighted_shares=36.07 * 1e8,
            latest_close_price=104.5,
            sector_benchmark_pe=25.0,
            trailing_pe=25.0,
        )
        fwd_eps = float(val["implied_core_forward_eps"])
        self.assertGreater(fwd_eps, 4.35)
        self.assertLess(fwd_eps, 4.75)  # 擺脫 5.14 虛高，合理落在 4.5~4.6 元（對應 TTM 4.18 成長 ~9%）

    def test_step_up_growth_and_margin_expansion_not_penalized(self) -> None:
        """結構性階梯爆發成長股＋毛利擴張轉機股不可被去季節化或 4 季 OPM 誤傷。"""
        from quant.fundamental_analyzer import _analyze_revenue_momentum, _compute_forward_valuation

        monthly = [
            {"rev_ym": "2026-10", "revenue": 18e8, "yoy_pct": 80.0},
            {"rev_ym": "2026-09", "revenue": 18e8, "yoy_pct": 80.0},
            *[
                {"rev_ym": f"2026-{m:02d}", "revenue": 10e8, "yoy_pct": 10.0}
                for m in range(8, 0, -1)
            ],
            {"rev_ym": "2025-12", "revenue": 10e8, "yoy_pct": 10.0},
            {"rev_ym": "2025-11", "revenue": 10e8, "yoy_pct": 10.0},
        ]
        rev_res = _analyze_revenue_momentum(monthly)
        # 完整保留 18億 * 12 = 216億（不被壓低）
        self.assertAlmostEqual(float(rev_res["implied_annual_revenue"]), 216e8, delta=1e6)

        stmts = [
            {"year_qtr": "2026Q3", "op_margin_pct": 15.0, "parent_net_margin_pct": 12.0},
            {"year_qtr": "2026Q2", "op_margin_pct": 14.0, "parent_net_margin_pct": 11.2},
            {"year_qtr": "2026Q1", "op_margin_pct": 6.0, "parent_net_margin_pct": 4.8},
            {"year_qtr": "2025Q4", "op_margin_pct": 5.0, "parent_net_margin_pct": 4.0},
        ]
        val = _compute_forward_valuation(
            implied_annual_revenue=float(rev_res["implied_annual_revenue"]),
            quarterly_statements=stmts,
            safe_weighted_shares=1e8,
            latest_close_price=300.0,
        )
        # 完整保留近 2 季結構性擴張 OPM 14.5%（不被前兩季 5~6% 拖累）
        self.assertAlmostEqual(float(val["opm_avg_2q_pct"]), 14.5, places=1)


class MarginSegmentSummaryTests(unittest.TestCase):
    def test_margin_mid_window_surge_flagged(self) -> None:
        from finmind_stock_scanner import build_strategic_tech_and_chip_package

        n = 65
        dates = pd.date_range("2026-09-01", periods=n, freq="B")
        prices = pd.DataFrame(
            {
                "date": dates.strftime("%Y-%m-%d"),
                "open": np.full(n, 104.0),
                "high": np.full(n, 106.0),
                "low": np.full(n, 102.0),
                "close": np.full(n, 104.5),
                "volume": np.full(n, 5000),
            }
        )
        # 構造類似 4904 的 20 日融資：第 1 天大減 -614 讓 20D 淨減，但自低點 582 急升至 1600、最新 1281
        m_bal = np.full(n, 1527.0)
        m_chg = np.zeros(n)
        tail_vals = [
            (913, -614), (901, -12), (655, -246), (582, -73), (650, 68),
            (640, -10), (805, 165), (1594, 789), (1534, -60), (1120, -414),
            (1143, 23), (1070, -73), (1066, -4), (1049, -17), (1600, 551),
            (1506, -94), (1516, 10), (1522, 6), (1240, -282), (1281, 41),
        ]
        for idx_offset, (b_v, c_v) in enumerate(tail_vals):
            m_bal[n - 20 + idx_offset] = b_v
            m_chg[n - 20 + idx_offset] = c_v
        chip_df = pd.DataFrame(
            {
                "date": dates.strftime("%Y-%m-%d"),
                "foreign_net_lots": np.zeros(n),
                "trust_net_lots": np.full(n, 100.0),
                "dealer_net_lots": np.zeros(n),
                "margin_balance_lots": m_bal,
                "margin_chg_lots": m_chg,
            }
        )
        pkg = build_strategic_tech_and_chip_package("4904", "遠傳", prices, daily_chip_df=chip_df)
        pb = str(pkg["prompt_block"])
        self.assertIn("融資結構分段變化", pb)
        self.assertIn("近5日 -319 張", pb)
        self.assertIn("近10日 +161 張", pb)
        self.assertIn("近20日 -246 張", pb)
        self.assertIn("須防中段急跌散戶接刀浮額", pb)


if __name__ == "__main__":
    unittest.main()
