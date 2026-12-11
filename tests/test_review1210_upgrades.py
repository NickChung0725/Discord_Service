"""Comprehensive unit tests for 2026-12-11 system upgrades:
- 5 technical formula fixes (R2 upside, MA17/MA45 gap, 支撐#1, subsequent bull-bar break, limit-up/down candles)
- Macro 10-day unified structure card, split TWSE/TPEx margin, SQLite market breadth, signed TX futures OI
- Taxonomy 2.0 (canonical sector key, TPEx chain & MoneyDJ parsers, enriched Stage 1 header)
- Funnel-end 14d earnings call digest & subject matching (replacing general daily stock news)
- Financial stock Stage 2 tags & >30% QoQ balance sheet jump alert
- Stage 1 MA-copy / SL>=entry post-validators, CIO chase R/R auto-clamp, portfolio constraints
"""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
for _sub in (_ROOT, _ROOT / "services", _ROOT / "quant", _ROOT / "taishin"):
    if str(_sub) not in sys.path:
        sys.path.insert(0, str(_sub))


class TechnicalFormulaFixesTests(unittest.TestCase):
    def test_limit_up_and_limit_down_candle_classification(self) -> None:
        from finmind_stock_scanner import _classify_candle_shadow

        # 2880 11/25 case: open=45.00, high=46.50, low=42.75, close=42.75, pct_chg=-10.00
        tag_down = _classify_candle_shadow(45.00, 46.50, 42.75, 42.75, pct_chg=-10.00)
        self.assertEqual(tag_down, "🟢跌停長黑")
        self.assertEqual(_classify_candle_shadow(40.0, 40.0, 40.0, 40.0, pct_chg=-9.9), "🟢跌停鎖死")
        self.assertEqual(_classify_candle_shadow(40.0, 44.0, 40.0, 44.0, pct_chg=10.0), "🔴漲停長紅")
        self.assertEqual(_classify_candle_shadow(44.0, 44.0, 44.0, 44.0, pct_chg=10.0), "🔴漲停鎖死")

    def test_compute_rebound_trade_setup_does_not_mislabel_overhead_ma_as_support(self) -> None:
        from finmind_stock_scanner import compute_rebound_trade_setup

        n = 200
        dates = pd.bdate_range("2026-03-01", periods=n)
        # Price rose earlier then fell sharply so ALL MAs (45/117/189) are above latest close
        closes = np.concatenate([np.linspace(60.0, 75.0, 170), np.linspace(74.0, 35.0, 30)])
        df = pd.DataFrame(
            {
                "date": dates.strftime("%Y-%m-%d"),
                "open": closes + 0.5,
                "high": closes + 1.0,
                "low": closes - 0.5,
                "close": closes,
                "Trading_Volume": [1_000_000] * n,
            }
        )
        setup = compute_rebound_trade_setup(df)
        self.assertIsNotNone(setup)
        assert setup is not None
        t1_label = setup["anchor_tiers"]["tier1_aggressive_support"]
        self.assertIn("現價／短線整數關卡", t1_label)
        self.assertNotIn("117MA", t1_label)
        self.assertNotIn("189MA", t1_label)

    def test_bullish_bar_subsequent_close_break_annotation(self) -> None:
        from finmind_stock_scanner import build_strategic_tech_and_chip_package

        n = 70
        dates = pd.bdate_range("2026-08-01", periods=n)
        closes = np.full(n, 43.0)
        opens = np.full(n, 42.5)
        highs = np.full(n, 44.0)
        lows = np.full(n, 42.0)
        vols = np.full(n, 10_000_000.0)
        # Huge bullish bar at day 50 with low=41.40, close=45.30
        vols[50] = 60_000_000.0
        lows[50] = 41.40
        closes[50] = 45.30
        # Day 60 closes at 40.75 (< 41.40), then recovers to 41.45 by day 69
        closes[60] = 40.75
        lows[60] = 40.00
        closes[-1] = 41.45
        lows[-1] = 41.40
        df = pd.DataFrame(
            {
                "date": dates.strftime("%Y-%m-%d"),
                "open": opens,
                "high": highs,
                "low": lows,
                "close": closes,
                "Trading_Volume": vols,
            }
        )
        pkg = build_strategic_tech_and_chip_package("2880", "華南金", df, selection_mode="rebound")
        pb = str(pkg["prompt_block"])
        self.assertIn("曾收盤跌破後站回（支撐效力減弱）", pb)

    def test_ma17_ma45_gap_uses_ma45_as_denominator(self) -> None:
        from fundamental_analyzer import FundamentalAnalyzer

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            daily = root / "daily"
            daily.mkdir(parents=True, exist_ok=True)
            dates = pd.bdate_range("2026-03-01", periods=200)
            df = pd.DataFrame(
                {
                    "stock_id": ["2884"] * 200,
                    "date": dates.strftime("%Y-%m-%d"),
                    "close": [40.0] * 200,
                    "Trading_Volume": [10_000_000] * 200,
                    "MA3": [39.0] * 200,
                    "MA17": [40.0] * 200,
                    "MA45": [50.0] * 200,
                    "MA117": [42.0] * 200,
                    "MA189": [38.0] * 200,
                }
            )
            df.to_csv(daily / "2026-12-10_prices.csv", index=False)
            analyzer = FundamentalAnalyzer(cache=MagicMock(), reports_dir=root)
            block = analyzer.build_latest_ma_context("2884")
            # (40 - 50) / 50 = -20.00% (NOT (40 - 50) / 40 = -25.00%)
            self.assertIn("17MA與45MA差距：-20.00%", block)


class MacroStructureAndBreadthTests(unittest.TestCase):
    def test_market_breadth_snapshot_from_sqlite(self) -> None:
        from market_lake import MARKET_LAKE_SCHEMA_SQL, get_market_breadth_snapshot

        with tempfile.TemporaryDirectory() as tmpdir:
            db_p = Path(tmpdir) / "lake.sqlite3"
            with closing(sqlite3.connect(str(db_p))) as conn:
                conn.executescript(MARKET_LAKE_SCHEMA_SQL)
                rows = [
                    # ETF excluded
                    ("0050", "2026-12-07", "上市", 100.0, 100.0, 99.0, 100.0, 1000, 100000.0, 10, -2.0),
                    # 上市: 1 advancer, 1 decliner (limit down), 1 unchanged
                    ("2330", "2026-12-07", "上市", 100.0, 102.0, 99.0, 102.0, 1000, 100000.0, 10, 2.0),
                    ("2880", "2026-12-07", "上市", 45.0, 45.0, 40.5, 40.5, 1000, 100000.0, 10, -4.5),
                    ("2884", "2026-12-07", "上市", 40.0, 40.5, 39.5, 40.0, 1000, 100000.0, 10, 0.0),
                    # 上櫃: 1 limit up, 1 decliner
                    ("3293", "2026-12-07", "上櫃", 100.0, 110.0, 100.0, 110.0, 1000, 100000.0, 10, 10.0),
                    ("8045", "2026-12-07", "上櫃", 50.0, 50.0, 48.0, 48.0, 1000, 100000.0, 10, -2.0),
                ]
                conn.executemany(
                    "INSERT INTO daily_bars (stock_id, date, market, open, high, low, close, volume_shares, turnover_twd, transactions, spread) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    rows,
                )
                conn.commit()
            snap = get_market_breadth_snapshot(trade_date="2026-12-07", db_path=db_p)
            self.assertIsNotNone(snap)
            assert snap is not None
            self.assertEqual(snap["markets"]["上市"]["advancers"], 1)
            self.assertEqual(snap["markets"]["上市"]["decliners"], 1)
            self.assertEqual(snap["markets"]["上市"]["limit_down"], 1)
            self.assertEqual(snap["markets"]["上市"]["total"], 3)
            self.assertEqual(snap["markets"]["上櫃"]["limit_up"], 1)

    def test_market_daily_trend_block_includes_4line_structure_and_split_margin(self) -> None:
        from finmind_stock_scanner import build_market_daily_trend_block

        dates = pd.bdate_range("2026-07-01", periods=120)
        closes = np.concatenate([np.linspace(45000.0, 49000.0, 60), np.linspace(48500.0, 38880.0, 60)])
        df = pd.DataFrame(
            {
                "stock_id": ["TAIEX"] * 120,
                "date": dates.strftime("%Y-%m-%d"),
                "open": closes + 50.0,
                "max": closes + 200.0,
                "min": closes - 200.0,
                "close": closes,
                "Trading_Volume": [10_000_000_000] * 120,
                "Trading_money": [700_000_000_000.0] * 120,
            }
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            mpath = Path(tmpdir) / "margin.json"
            last_dt = dates[-1].strftime("%Y-%m-%d")
            mpath.write_text(
                json.dumps(
                    {
                        last_dt: {
                            "date": last_dt,
                            "twse_margin_yi": 4100.5,
                            "tpex_margin_yi": 1576.3,
                            "total_margin_yi": 5676.8,
                            "twse_chg_1d_yi": 32.1,
                            "tpex_chg_1d_yi": 17.0,
                        }
                    }
                ),
                encoding="utf-8",
            )
            breadth = {
                "date": last_dt,
                "markets": {
                    "上市": {"total": 1000, "advancers": 41, "decliners": 940, "limit_up": 2, "limit_down": 59},
                    "上櫃": {"total": 800, "advancers": 80, "decliners": 700, "limit_up": 5, "limit_down": 72},
                },
            }
            fut = {"signed_net_oi": -38500.0, "net_oi_chg_1d": -2400.0}
            blk = build_market_daily_trend_block(
                df,
                benchmark_id="TAIEX",
                margin_history_path=mpath,
                days=10,
                breadth_snapshot=breadth,
                futures_info=fut,
            )
            self.assertIn("【台股大盤中長期結構卡】", blk)
            self.assertIn("波段結構座標", blk)
            self.assertIn("45MA 連破", blk)
            self.assertIn("純上市融資 4,100.5 億", blk)
            self.assertIn("外資台指期淨空單 38,500 口", blk)
            self.assertIn("上市 41漲/940跌（漲停 2 / 跌停 59）", blk)
            self.assertIn("上市融資(億)", blk)
            self.assertIn("上櫃融資(億)", blk)
            self.assertIn("上櫃單日(億)", blk)
            self.assertIn("+17.0", blk)

    def test_fetch_foreign_tx_futures_net_oi_signed(self) -> None:
        from macro_context import fetch_foreign_tx_futures_net_oi, fetch_foreign_tx_futures_net_short

        fake_resp = MagicMock()
        fake_resp.json.return_value = {
            "data": [
                {"date": "2026-12-09", "name": "外資", "open_interest_net": 1200},
                {"date": "2026-12-10", "name": "外資", "open_interest_net": 2500},
            ]
        }
        fake_session = MagicMock()
        fake_session.get.return_value = fake_resp
        oi = fetch_foreign_tx_futures_net_oi(as_of_date="2026-12-10", session=fake_session)
        self.assertEqual(oi, (1300.0, 2500.0, "2026-12-10"))
        # Backward-compatible net_short returns 0 magnitude when net long
        chg_s, tot_s = fetch_foreign_tx_futures_net_short(as_of_date="2026-12-10", session=fake_session)
        self.assertEqual((chg_s, tot_s), (-1300.0, 0.0))


class Taxonomy2AndEarningsCallTests(unittest.TestCase):
    def test_normalize_canonical_sector_and_parsers(self) -> None:
        from taxonomy_service import (
            fetch_moneydj_revenue_mix,
            fetch_tpex_industry_chain,
            format_stage1_taxonomy_header,
            normalize_canonical_sector,
        )

        self.assertEqual(normalize_canonical_sector("金控與商業銀行", "金融保險", stock_id="2880"), "金控銀行")
        self.assertEqual(normalize_canonical_sector("大型公股金控與商業銀行", "金融保險", stock_id="2892"), "金控銀行")
        self.assertEqual(normalize_canonical_sector("商業銀行", "金融保險", stock_id="2834"), "金控銀行")

        fake_ic = MagicMock(status_code=200, text="個體公司所屬產業鏈 2382 廣達 所屬產業鏈如下: &#9658; 電腦及週邊設備 &gt; 筆記型電腦 &#9658; 雲端運算 &gt; 伺服器 使用條款")
        fake_zca_html = "營收比重 電子產品99.79%、其他產品0.21% (2025年) 公司電話 03-327 同業平均本益比 26.39 一年來最高本益比 20.97 一年來最低本益比 10.28".encode("big5")
        fake_zca = MagicMock(status_code=200, content=fake_zca_html)
        with patch("taxonomy_service.requests.get", side_effect=[fake_ic, fake_zca]):
            chains = fetch_tpex_industry_chain("2382")
            mix = fetch_moneydj_revenue_mix("2382")
        self.assertEqual(chains, ["電腦及週邊設備 > 筆記型電腦", "雲端運算 > 伺服器"])
        self.assertIn("電子產品99.79%", mix["revenue_mix"])
        self.assertEqual(mix["hist_pe_range"], "10.3x~21.0x")

        hdr = format_stage1_taxonomy_header(
            {
                "stock_id": "2382",
                "sector_group": "AI與電子硬體組裝",
                "sub_industry": "AI伺服器組裝",
                "valuation_regime": "成長型科技與利基股",
                "supply_chain_role": "下游(品牌/系統組裝/通路/終端服務)",
                "core_products": "AI伺服器、筆電",
                "revenue_mix": mix["revenue_mix"],
                "ic_chain_tags": chains,
                "hist_pe_range": mix["hist_pe_range"],
                "peers": '["3231 緯創"]',
            }
        )
        self.assertIn("標準產業：AI伺服器與系統組裝", hdr)
        self.assertIn("產品營收比重：電子產品99.79%", hdr)
        self.assertIn("近一年真實PE區間：10.3x~21.0x", hdr)

    def test_earnings_call_subject_filter_and_negative_cache(self) -> None:
        from services.news_intel_service import (
            _is_stock_subject_match,
            _strip_stock_name_prefix,
            get_earnings_call_intel,
        )

        self.assertFalse(_is_stock_subject_match("金麗科受邀參加永豐金證券所舉辦之線上法說會", "2884", "玉山金"))
        self.assertFalse(_is_stock_subject_match("XX公司受邀參加玉山證券法說會", "2884", "玉山金"))
        self.assertTrue(_is_stock_subject_match("玉山金控受邀參加Citi線上法說會", "2884", "玉山金"))
        # Prevent "玉山金控" -> "控受邀參加"
        self.assertEqual(_strip_stock_name_prefix("玉山金控受邀參加Citi法說會", "玉山金"), "玉山金控受邀參加Citi法說會")

        with tempfile.TemporaryDirectory() as tmpdir:
            cdir = Path(tmpdir)
            t0 = datetime(2026, 12, 11, 2, 0, tzinfo=timezone.utc)
            with patch("services.news_intel_service.fetch_earnings_call_articles", return_value=[]) as mock_fetch:
                c1 = get_earnings_call_intel("2884", "玉山金", cache_dir=cdir, now_utc=t0, enable_ai=False)
                c2 = get_earnings_call_intel("2884", "玉山金", cache_dir=cdir, now_utc=t0, enable_ai=False)
            self.assertEqual(c1.mode, "no_call")
            self.assertTrue(c2.from_cache)
            mock_fetch.assert_called_once()


class FinancialRulesAndPostValidatorTests(unittest.TestCase):
    def test_financial_stock_stage2_features_avoid_manufacturing_fcf_and_20x_pe(self) -> None:
        from fundamental_analyzer import compute_fundamental_features

        q_rows = [
            {
                "year_qtr": "2026Q3",
                "revenue": 280e8,
                "parent_roe_pct": 13.32,
                "op_expense_pct": 46.8,
                "parent_net_margin_pct": 39.8,
                "free_cf": 314.42e8,
                "ocf_to_ni_pct": 349.2,
                "ttm_eps": 2.35,
                "net_income_parent": 80e8,
            }
        ]
        feat = compute_fundamental_features(
            "2880",
            "華南金",
            "金控與商業銀行",
            quarterly_statements=q_rows,
            monthly_revenues=[{"rev_ym": "2026-10", "revenue": 60e8, "mom_pct": 1.7, "yoy_pct": 2.8}],
            latest_close_price=41.45,
            sector_benchmark_pe=None,
            pb_ratio=2.31,
            dividend_yield_pct=3.26,
        )
        pb = feat.prompt_block
        self.assertIn("FINANCIAL_PROFITABILITY", pb)
        self.assertIn("FINANCIAL_DIVIDEND_CASHFLOW", pb)
        self.assertNotIn("POSITIVE_FCF", pb)
        self.assertNotIn("MARGIN_NEUTRAL", pb)
        self.assertNotIn("20.0x", pb)

    def test_stage1_sanitizer_flags_ma_copy_and_sl_overlap(self) -> None:
        from fundamental_analyzer import sanitize_stage1_json

        raw = {
            "guidance": {"claims": "無", "verdict": "高度可信"},
            "handoff_for_committee": {"valuation_band_twd": "30.10 / 33.35 / 37.46"},
            "trade_plan": {
                "tactical_type": "🏦 長線價值抱單",
                "entry_trigger": "回測 189MA (39.14元) 支撐區低接，日量達 5 日均量 1.2 倍以上進場",
                "target_price_1": "43.82元",
                "target_price_2": "47.09元",
                "stop_loss_price": "39.14元（跌破 189MA）",
            },
        }
        fixed = sanitize_stage1_json(
            raw,
            latest_close=41.45,
            ma_levels={"MA17": 37.46, "MA45": 40.03, "MA117": 36.75, "MA189": 33.35},
        )
        self.assertIn("估值帶疑涉技術均線", fixed["handoff_for_committee"]["valuation_band_twd"])
        self.assertIn("停損價 39.14 未嚴格低於進場區間下緣 39.14", fixed["trade_plan"]["stop_loss_price"])

    def test_cio_chase_rr_auto_clamp_and_portfolio_constraints(self) -> None:
        from ai_committee_schemas import validate_and_normalize_cio_plan
        from alignment_ai_picker import enforce_cio_portfolio_constraints

        # 2880 case: weighted avg = 40.20 (RR 2.32), chase_limit=41.45 (RR=0.66 < 1.30!)
        pick = {
            "stock_id": "2880",
            "execution_playbook": "TWO_TIER_CORE",
            "entry_tranches": [
                {"tranche_no": 1, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 40.80, "weight_pct": 40, "trigger_rationale": "t1"},
                {"tranche_no": 2, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 39.80, "weight_pct": 60, "trigger_rationale": "t2"},
            ],
            "chase_limit_price": 41.45,
            "target_price_1": 43.10,
            "target_price_2": 44.60,
            "stop_loss_price": 38.95,
        }
        res = validate_and_normalize_cio_plan(
            pick,
            close_ref=41.45,
            selection_mode="rebound",
            market_light="🔴紅燈",
            ai_allocation_weight_pct=10.0,
        )
        self.assertFalse(res["demoted"])
        # chase_limit_price must be clamped down to <= (43.10 + 1.3 * 38.95) / 2.3 = 40.75 (or highest_entry 40.80)
        self.assertLessEqual(res["chase_limit_price"], 40.80)
        self.assertTrue(any("追價上限最差 R/R" in n for n in res["guard_notes"]))

        # Portfolio constraints: 2880 + 2892 both canonical 金控銀行, red light sector cap <= 15% & total <= 20%
        top_picks = [
            {"rank": 1, "stock_id": "2880", "sector": "金控與商業銀行", "entry_zone_and_trigger": "資金權重 10%", "audit": {"Allocation_Weight_Pct": 10, "Guard_Notes": []}},
            {"rank": 2, "stock_id": "2892", "sector": "大型公股金控與商業銀行", "entry_zone_and_trigger": "資金權重 10%", "audit": {"Allocation_Weight_Pct": 10, "Guard_Notes": []}},
        ]
        audits = {p["stock_id"]: p["audit"] for p in top_picks}
        enforce_cio_portfolio_constraints(
            top_picks,
            audits,
            recommended_total_exposure_pct=20,
            market_light="🔴紅燈",
            taxonomy_records={},
        )
        self.assertEqual(top_picks[0]["audit"]["Allocation_Weight_Pct"], 10)
        self.assertEqual(top_picks[1]["audit"]["Allocation_Weight_Pct"], 5)
        self.assertEqual(sum(p["audit"]["Allocation_Weight_Pct"] for p in top_picks), 15)


class ReviewDetailsFollowupTests(unittest.TestCase):
    def test_taxonomy_schema_sync_ic_chain_canonical_and_60xx_securities(self) -> None:
        from fundamental_config import SHEET_SCHEMAS
        from taxonomy_service import normalize_canonical_sector, sanitize_taxonomy_record

        cols = SHEET_SCHEMAS["08_Stock_Taxonomy"]
        for expected in ("canonical_sector_key", "revenue_mix", "ic_chain_tags", "hist_pe_range", "peer_avg_pe"):
            self.assertIn(expected, cols)

        self.assertEqual(
            normalize_canonical_sector("其他電子業", ic_chain_tags=["雲端運算 > 伺服器"]),
            "AI伺服器與系統組裝",
        )
        self.assertEqual(normalize_canonical_sector("投資業務", stock_id="6005"), "證券金融")

        rec = sanitize_taxonomy_record(
            {
                "sector_group": "AI與半導體",
                "sub_industry": "網通設備",
                "ic_chain_tags": ["雲端運算 > 伺服器"],
                "revenue_mix": "伺服器 80%",
                "hist_pe_range": "12.0x~20.0x",
                "peer_avg_pe": 15.5,
            },
            stock_id="2382",
            stock_name="廣達",
            official_industry="電腦及週邊設備業",
            valid_stock_map={"2382": "廣達"},
        )
        self.assertEqual(json.loads(rec["ic_chain_tags"]), ["雲端運算 > 伺服器"])
        self.assertEqual(rec["peer_avg_pe"], 15.5)

    def test_has_newer_stock_intel_event_detects_earnings_call_without_stock_cache(self) -> None:
        from news_intel_service import has_newer_stock_intel_event

        with tempfile.TemporaryDirectory() as tmpdir:
            cdir = Path(tmpdir)
            (cdir / "earnings_call_2330.json").write_text(
                json.dumps({"stock_id": "2330", "mode": "ai", "call_date": "2026-12-10"}),
                encoding="utf-8",
            )
            hit, reason = has_newer_stock_intel_event(
                "2330",
                "2026-12-01",
                cache_dir=cdir,
                today_date=date(2026, 12, 11),
            )
            self.assertTrue(hit)
            self.assertIn("2026-12-10", reason)

    def test_compute_fundamental_features_uses_moneydj_peer_avg_pe_when_few_local_peers(self) -> None:
        from fundamental_analyzer import FundamentalAnalyzer

        analyzer = FundamentalAnalyzer(cache=MagicMock())
        wide_df = pd.DataFrame([{"year_qtr": "2026Q3", "parent_eps": 2.0, "ttm_eps": 8.0, "op_margin_pct": 12.0}])
        is_df = pd.DataFrame([{"year_qtr": "2026Q3", "revenue": 1e9, "op_income": 1.2e8, "net_income_parent": 1e8, "eps": 2.0}])
        rev_df = pd.DataFrame([{"rev_ym": "2026-11", "revenue": 4e8, "mom_pct": 5.0, "yoy_pct": 20.0}])

        fake_tax = MagicMock()
        fake_tax.get_cached.return_value = {"sub_industry": "特化材料", "official_industry": "化學工業", "peer_avg_pe": 16.5}
        fake_tax.compute_sector_median_pe.side_effect = lambda _sub, _map, **kw: float(kw.get("default_pe", 20.0))

        with patch("taxonomy_service.TaxonomyService", return_value=fake_tax):
            feat = analyzer.compute_fundamental_features(
                "4755",
                close=100.0,
                sector_pe_lookup={"2330": 22.0},
                wide_df=wide_df,
                is_df=is_df,
                rev_df=rev_df,
                bs_df=pd.DataFrame(),
            )
        self.assertEqual(feat.forward_valuation.get("sector_benchmark_pe"), 16.5)

    def test_mops_monthly_revenue_negative_cooldown_avoids_repeated_fetches(self) -> None:
        import fundamental_cache as fc

        orig_cache = dict(fc._MOPS_REV_CACHE)
        try:
            fc._MOPS_REV_CACHE["fetched_at"] = None
            fc._MOPS_REV_CACHE["by_stock"] = {}
            with patch("fundamental_cache._fetch_mops_monthly_revenue_rows", return_value={}) as mock_fetch:
                self.assertIsNone(fc._get_mops_monthly_revenue_for_stock("2330"))
                self.assertIsNone(fc._get_mops_monthly_revenue_for_stock("2317"))
                self.assertEqual(mock_fetch.call_count, 1)
        finally:
            fc._MOPS_REV_CACHE.update(orig_cache)

    def test_enforce_cio_portfolio_constraints_syncs_separate_audit_dict(self) -> None:
        from alignment_ai_picker import enforce_cio_portfolio_constraints

        top_picks = [
            {"rank": 1, "stock_id": "2880", "sector": "金控與商業銀行", "entry_zone_and_trigger": "資金權重 15%", "audit": {"Allocation_Weight_Pct": 15, "Execution_Tactic": "LIMIT_PULLBACK", "Guard_Notes": []}},
            {"rank": 2, "stock_id": "2892", "sector": "大型公股金控與商業銀行", "entry_zone_and_trigger": "資金權重 10%", "audit": {"Allocation_Weight_Pct": 10, "Execution_Tactic": "LIMIT_PULLBACK", "Guard_Notes": []}},
        ]
        # Distinct dict copies in audit_records
        audits = {p["stock_id"]: dict(p["audit"], Guard_Notes=[]) for p in top_picks}
        enforce_cio_portfolio_constraints(
            top_picks,
            audits,
            recommended_total_exposure_pct=30,
            market_light="🔴紅燈",
            taxonomy_records={},
        )
        self.assertEqual(top_picks[1]["audit"]["Allocation_Weight_Pct"], 0)
        self.assertEqual(audits["2892"]["Allocation_Weight_Pct"], 0)
        self.assertEqual(audits["2892"]["Execution_Tactic"], "WAIT_OBSERVE")

    def test_fetch_live_dual_regime_reuses_futures_oi_tuple(self) -> None:
        from macro_context import RegimeRouter

        series = [20000.0 + i * 10.0 for i in range(25)]
        with patch("macro_context.fetch_foreign_tx_futures_net_short") as mock_short:
            res = RegimeRouter.fetch_live_dual_regime(
                taiex_closes=series,
                otc_closes=series,
                futures_oi_tuple=(-1000.0, -35000.0, "2026-12-10"),
            )
        mock_short.assert_not_called()
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["futures"]["foreign_net_short_change"], 1000.0)
        self.assertEqual(res["futures"]["foreign_total_net_short"], 35000.0)


if __name__ == "__main__":
    unittest.main()
