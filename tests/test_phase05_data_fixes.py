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

    def test_ewt_ex_dividend_return_adjusted_via_dividends_event(self) -> None:
        """EWT 除息日（80.57 -> 70.92，配息 $8.40）須以 (curr + div - prev)/prev 還原為 -1.55%，而非假暴跌 -11.98%。"""
        from taishin.macro_context import fetch_global_macro_context, fetch_yahoo_quote_snapshot

        t_dec11 = int(datetime(2026, 12, 11, 14, 30, tzinfo=timezone.utc).timestamp())
        t_dec14 = int(datetime(2026, 12, 14, 14, 30, tzinfo=timezone.utc).timestamp())
        t_dec15 = int(datetime(2026, 12, 15, 14, 30, tzinfo=timezone.utc).timestamp())
        payload = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "regularMarketPrice": 70.92,
                            "regularMarketTime": t_dec15,
                            "currentTradingPeriod": {
                                "regular": {"start": t_dec15, "end": t_dec15 + 6 * 3600},
                            },
                        },
                        "timestamp": [t_dec11, t_dec14, t_dec15],
                        "events": {
                            "dividends": {
                                str(t_dec15): {"amount": 8.40, "date": t_dec15},
                            }
                        },
                        "indicators": {
                            "quote": [{"close": [82.39, 80.57, 70.92]}],
                            # 模擬 Yahoo 剛收盤時 adjclose 尚未更新之情境
                            "adjclose": [{"adjclose": [82.39, 80.57, 70.92]}],
                        },
                    }
                ]
            }
        }
        sess = self._make_session(payload)
        snap = fetch_yahoo_quote_snapshot("EWT", session=sess)
        assert snap is not None
        self.assertEqual(snap["price"], 70.92)
        self.assertAlmostEqual(snap["ex_dividend"], 8.40, places=2)
        # ((70.92 + 8.40) - 80.57) / 80.57 * 100 = -1.5514... -> -1.55%
        self.assertAlmostEqual(snap["change_pct"], -1.55, places=2)
        self.assertIn("除息$8.40", snap["trend_3d_str"])
        self.assertNotIn("-11.98%", snap["trend_3d_str"])

        # 確認 fetch_global_macro_context 摘要行會透明註記除息已還原
        from unittest.mock import patch

        with patch("taishin.macro_context.fetch_yahoo_quote_snapshot", side_effect=lambda s, session=None: snap if s == "EWT" else None):
            ctx = fetch_global_macro_context(include_news=False)
        self.assertIn("台灣ETF -1.55%（除息 $8.40 已還原）", ctx["compact_line"])

    def test_adjclose_fallback_when_dividends_event_absent(self) -> None:
        """若 Yahoo 未回傳 events.dividends 但已更新 adjclose，應自動以 adjclose 計算含息漲跌幅。"""
        from taishin.macro_context import fetch_yahoo_quote_snapshot

        t_dec14 = int(datetime(2026, 12, 14, 14, 30, tzinfo=timezone.utc).timestamp())
        t_dec15 = int(datetime(2026, 12, 15, 14, 30, tzinfo=timezone.utc).timestamp())
        payload = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "regularMarketPrice": 70.92,
                            "regularMarketTime": t_dec15,
                        },
                        "timestamp": [t_dec14, t_dec15],
                        "indicators": {
                            "quote": [{"close": [80.57, 70.92]}],
                            "adjclose": [{"adjclose": [72.04, 70.92]}],
                        },
                    }
                ]
            }
        }
        snap = fetch_yahoo_quote_snapshot("EWT", session=self._make_session(payload))
        assert snap is not None
        self.assertEqual(snap["price"], 70.92)
        # (70.92 - 72.04) / 72.04 * 100 = -1.55%
        self.assertAlmostEqual(snap["change_pct"], -1.55, places=2)
        self.assertEqual(snap["ex_dividend"], 0.0)

    def test_ny_timezone_post_close_utc_rollover_and_date_first_matching(self) -> None:
        """美東 19:30 EST（已跨 UTC 午夜 00:30）仍須對齊美東 12-15 除息日，且即使最後日 K 尚未刷新亦正確抓前收。"""
        from services.my_stock_publisher import _build_macro_section
        from taishin.macro_context import fetch_yahoo_quote_snapshot

        t_dec14_open = int(datetime(2026, 12, 14, 14, 30, tzinfo=timezone.utc).timestamp())
        t_dec15_open = int(datetime(2026, 12, 15, 14, 30, tzinfo=timezone.utc).timestamp())
        # 美東 2026-12-15 19:30 EST == UTC 2026-12-16 00:30（舊版 UTC 換算會跨日變成 2026-12-16 漏配除息！）
        t_dec15_post_close_ny = int(datetime(2026, 12, 16, 0, 30, tzinfo=timezone.utc).timestamp())

        # Case 1: 最後日 K 已有 12-15，但 regularMarketTime 跨 UTC 午夜
        payload_rollover = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "exchangeTimezoneName": "America/New_York",
                            "regularMarketPrice": 70.92,
                            "regularMarketTime": t_dec15_post_close_ny,
                        },
                        "timestamp": [t_dec14_open, t_dec15_open],
                        "events": {"dividends": {str(t_dec15_open): {"amount": 8.40, "date": t_dec15_open}}},
                        "indicators": {"quote": [{"close": [80.57, 70.92]}]},
                    }
                ]
            }
        }
        snap1 = fetch_yahoo_quote_snapshot("EWT", session=self._make_session(payload_rollover))
        assert snap1 is not None
        self.assertEqual(snap1["as_of_date"], "2026-12-15")
        self.assertAlmostEqual(snap1["ex_dividend"], 8.40, places=2)
        self.assertAlmostEqual(snap1["change_pct"], -1.55, places=2)

        # Case 2: 除息日最後日 K 尚未刷新（只到 12-14 80.57），regularMarketPrice 已是 12-15 70.92
        payload_delayed_bar = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "exchangeTimezoneName": "America/New_York",
                            "regularMarketPrice": 70.92,
                            "regularMarketTime": t_dec15_post_close_ny,
                        },
                        "timestamp": [t_dec14_open],
                        "events": {"dividends": {str(t_dec15_open): {"amount": 8.40, "date": t_dec15_open}}},
                        "indicators": {"quote": [{"close": [80.57]}]},
                    }
                ]
            }
        }
        snap2 = fetch_yahoo_quote_snapshot("EWT", session=self._make_session(payload_delayed_bar))
        assert snap2 is not None
        self.assertEqual(snap2["prev_close"], 80.57)
        self.assertAlmostEqual(snap2["change_pct"], -1.55, places=2)

        # Case 3: 私人戰情總部 us_indices 正確透傳 ex_dividend
        macro_out = _build_macro_section(
            {"quotes": {"EWT": {**snap1, "label": "台灣ETF"}}},
            {"light": "🔴紅燈"},
        )
        ewt_pill = next(u for u in macro_out["us_indices"] if u["key"] == "EWT")
        self.assertAlmostEqual(ewt_pill["ex_dividend"], 8.40, places=2)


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


class PostStage1ReviewFixTests(unittest.TestCase):
    def test_precomputed_ma189_preserved_on_120row_prices_csv(self) -> None:
        from finmind_stock_scanner import backfill_market_regime_ma189, evaluate_market_regime

        n = 120
        dates = pd.date_range("2026-06-20", periods=n, freq="B")
        bench = pd.DataFrame(
            {
                "date": dates.strftime("%Y-%m-%d"),
                "close": np.linspace(46000.0, 38633.29, n),
                "MA189": np.linspace(41000.0, 42495.94, n),
            }
        )
        # 1) evaluate_market_regime 應直接保留 120 列 DataFrame 中已算好的真實 MA189
        reg_direct = evaluate_market_regime(bench, benchmark_label="TAIEX")
        self.assertAlmostEqual(float(reg_direct["MA189"]), 42495.94, places=2)
        self.assertIn("189MA 42,495.94", str(reg_direct["summary"]))
        self.assertNotIn("189MA 資料不足", str(reg_direct["summary"]))

        # 2) backfill_market_regime_ma189 同時可修「資料不足」與被 120MA 汙染的錯數 (44,726.23 -> 42,495.94)
        reg_missing = {"summary": "🔴紅燈｜TAIEX（189MA 資料不足）", "MA189": None}
        self.assertTrue(backfill_market_regime_ma189(reg_missing, bench))
        self.assertIn("189MA 42,495.94", reg_missing["summary"])

        reg_wrong = {"summary": "🔴紅燈｜TAIEX（189MA 44,726.23）", "MA189": 44726.23}
        self.assertTrue(backfill_market_regime_ma189(reg_wrong, bench))
        self.assertIn("189MA 42,495.94", reg_wrong["summary"])
        self.assertAlmostEqual(float(reg_wrong["MA189"]), 42495.94, places=2)

    def test_broken_bullish_bars_and_low_volume_vacuum_and_bvps_floor(self) -> None:
        from finmind_stock_scanner import build_strategic_tech_and_chip_package, compute_rebound_trade_setup

        n = 70
        dates = pd.date_range("2026-08-25", periods=n, freq="B")
        # 模擬 2886：前段 52~56 元爆量，末段急跌至 45.50 且最後一天 44.10~45.50 量僅 1%
        closes = np.concatenate([np.linspace(52.0, 54.5, 50), np.linspace(53.0, 45.5, 19), [45.5]])
        opens = closes - 0.3
        highs = closes + 0.8
        lows = closes - 0.5
        vols = np.concatenate([np.full(50, 50000.0), np.full(19, 60000.0), [20000.0]])
        vols[45] = 150000.0  # 高檔爆量紅K（低點遠高於 45.50）
        lows[-1] = 44.10
        prices = pd.DataFrame(
            {
                "date": dates.strftime("%Y-%m-%d"),
                "open": opens,
                "high": highs,
                "low": lows,
                "close": closes,
                "volume": vols,
            }
        )
        pkg = build_strategic_tech_and_chip_package(
            "2886",
            "兆豐金",
            prices,
            annual_cash_dividend=1.75,
            bvps=27.53,
            selection_mode="rebound",
        )
        pb = str(pkg["prompt_block"])
        self.assertIn("上方已跌破套牢反壓牆", pb)
        self.assertIn("下檔量能真空", pb)
        self.assertIn("每股淨值(BVPS)=27.53元", pb)
        self.assertNotIn("0.786深度回檔", pb)
        self.assertNotIn("Python 大量支撐定位器", pb)
        self.assertNotIn("Python 結構化支撐錨點參考", pb)

        setup = compute_rebound_trade_setup(prices)
        self.assertIsNotNone(setup)
        assert setup is not None
        self.assertIn("短波回測/破線洗盤區", setup["anchor_tiers"]["tier2_steady_washout"])

    def test_low_beta_label_decoupled_from_positive_rs(self) -> None:
        from finmind_stock_scanner import compute_relative_strength_and_beta

        n = 70
        dates = pd.date_range("2026-08-25", periods=n, freq="B")
        rng = np.random.default_rng(42)
        b_ret = rng.normal(0.0, 0.02, n)
        # 個股 Beta 約 0.3，但最後 5 日微幅落後大盤
        s_ret = 0.30 * b_ret + rng.normal(0.0, 0.002, n)
        b_ret[-5:] = -0.01
        s_ret[-5:] = -0.012
        b_close = 40000.0 * np.cumprod(1.0 + b_ret)
        s_close = 50.0 * np.cumprod(1.0 + s_ret)
        b_df = pd.DataFrame(
            {
                "date": dates.strftime("%Y-%m-%d"),
                "open": b_close,
                "high": b_close * 1.005,
                "low": b_close * 0.995,
                "close": b_close,
                "volume": np.full(n, 100000.0),
            }
        )
        s_df = pd.DataFrame(
            {
                "date": dates.strftime("%Y-%m-%d"),
                "open": s_close,
                "high": s_close * 1.005,
                "low": s_close * 0.995,
                "close": s_close,
                "volume": np.full(n, 20000.0),
            }
        )
        res = compute_relative_strength_and_beta(s_df, b_df)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertLessEqual(float(res["beta_60d"]), 0.65)
        self.assertIn("低Beta", str(res["rs_tag"]))
        self.assertNotIn("隨大盤同步", str(res["rs_tag"]))

    def test_news_intel_enable_ai_false_preserves_existing_ai_cache(self) -> None:
        import json
        import tempfile
        from datetime import datetime, timezone
        from pathlib import Path
        from unittest.mock import patch

        from services.news_intel_service import get_stock_intel

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            cache_file = cdir / "stock_2886.json"
            old_ts = datetime(2026, 12, 9, 14, 0, tzinfo=timezone.utc).timestamp()
            cache_file.write_text(
                json.dumps(
                    {
                        "stock_id": "2886",
                        "stock_name": "兆豐金",
                        "as_of": "2026-12-09T22:00:00+08:00",
                        "mode": "ai",
                        "model_version": "gemini-3.5-flash-lite",
                        "calendar_events": [],
                        "factset_consensus": [],
                        "recent_catalysts": ["既有催化"],
                        "risk_flags": ["子公司訴訟風險 [12-04｜公開資訊觀測站]"],
                        "outlook_claims": ["前十月獲利創高"],
                        "outlook_has_substance": True,
                        "raw_recent_articles": [],
                        "raw_outlook_articles": [],
                        "recent_fetched_at_epoch": old_ts,
                        "outlook_fetched_at_epoch": old_ts,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            fake_bundle = {
                "calendar_events": [],
                "factset_articles": [],
                "recent_articles": [
                    {
                        "title": "隔夜新重訊",
                        "source": "公開資訊觀測站",
                        "mm_dd": "12-10",
                        "pub_ts": datetime(2026, 12, 9, 23, 0, tzinfo=timezone.utc).timestamp(),
                        "body": "測試內文",
                    }
                ],
                "outlook_articles": [],
            }
            now_morning = datetime(2026, 12, 9, 23, 30, tzinfo=timezone.utc)
            with patch("services.news_intel_service.fetch_stock_news_bundle", return_value=fake_bundle):
                card = get_stock_intel(
                    "2886",
                    "兆豐金",
                    enable_ai=False,
                    cache_dir=cdir,
                    recent_ttl_seconds=3 * 3600,
                    now_utc=now_morning,
                )
            self.assertEqual(len(card.raw_recent_articles), 1)
            self.assertEqual(card.risk_flags, ["子公司訴訟風險 [12-04｜公開資訊觀測站]"])
            # 磁碟快取未被 fallback_excerpt 覆寫
            on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
            self.assertEqual(on_disk["mode"], "ai")
            self.assertEqual(on_disk["risk_flags"], ["子公司訴訟風險 [12-04｜公開資訊觀測站]"])

    def test_parser_ai_prompt_keeps_markdown_unwrapped_and_audit_memo_clean(self) -> None:
        import importlib.util
        import tempfile
        from pathlib import Path
        from quant import signal_audit_service as sas

        spec = importlib.util.spec_from_file_location("parser_ai_prompt", Path("scripts/parser_ai_prompt.py"))
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        md_in = "# 🌅 台股盤前實戰戰略書\n\n- 重點一"
        md_out = mod.format_response(md_in)
        self.assertNotIn("```json", md_out)
        self.assertIn("# 🌅 台股盤前實戰戰略書", md_out)

        json_out = mod.format_response('{"ok": true}')
        self.assertIn("```json", json_out)
        self.assertIn('"ok": true', json_out)

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "audit.db"
            store = sas.SignalAuditStore(db_path)
            sig_date = pd.Timestamp.now().strftime("%Y-%m-%d")
            store.record_signal(
                {
                    "signal_date": sig_date,
                    "strategy_id": "rebound_2200",
                    "stock_id": "2886",
                    "stock_name": "兆豐金",
                    "pick_category": sas.CATEGORY_TOP_PICK,
                    "scanner_signal_type": "REBOUND_TOUCH_HOLD",
                    "ai_verdict_grade": "A",
                    "execution_strategy_type": "STYLE_B_PULLBACK",
                    "close_t": 45.5,
                    "chase_limit_price": 45.8,
                    "hard_stop_loss": 43.5,
                    "tp1_price": 49.1,
                    "deterministic_rr_ratio": 2.5,
                }
            )
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute(
                    "UPDATE signal_audit_log SET outcome_status_10d = ?, net_return_10d_pct = ? WHERE stock_id = ?",
                    (sas.OUTCOME_TP1, 8.0, "2886"),
                )
                conn.commit()
            memo = sas.build_recent_audit_calibration_memo(db_path, strategy_id="rebound_2200", lookback_days=30)
            self.assertIn("長均線反彈策略", memo)
            self.assertNotIn("rebound_2200", memo)


if __name__ == "__main__":
    unittest.main()
