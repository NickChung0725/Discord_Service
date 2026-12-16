"""SASD v6.5.0 PLAN 2 單元測試：本地 SQLite 全市場資料湖 (`quant/market_lake.py`)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock

import pandas as pd

import tests  # noqa: F401
from market_lake import (
    MarketLakeStore,
    monthly_revenue_available_date,
    normalize_tw_symbol,
    parse_monthly_revenue_openapi,
    parse_tdcc_csv,
    parse_tpex_capred,
    parse_tpex_daily_close,
    parse_tw_date,
    parse_twse_bwibbu,
    parse_twse_mi_index,
    parse_twse_mi_margn,
    parse_twse_t86,
    parse_twse_twt49u,
    parse_twse_twtauu,
    quarterly_financial_available_date,
)


class MarketLakeTests(unittest.TestCase):
    def test_date_and_point_in_time_helpers(self) -> None:
        self.assertEqual(parse_tw_date("115/12/04"), "2026-12-04")
        self.assertEqual(parse_tw_date("1151204"), "2026-12-04")
        self.assertEqual(parse_tw_date("20261204"), "2026-12-04")
        self.assertEqual(parse_tw_date("115年12月04日"), "2026-12-04")
        self.assertEqual(monthly_revenue_available_date("2026-10"), "2026-11-10")
        self.assertEqual(monthly_revenue_available_date("2026-12"), "2027-01-10")
        self.assertEqual(monthly_revenue_available_date("11510"), "2026-11-10")
        self.assertEqual(quarterly_financial_available_date("2026Q1"), "2026-05-15")
        self.assertEqual(quarterly_financial_available_date("2026Q2"), "2026-08-14")
        self.assertEqual(quarterly_financial_available_date("2026Q3"), "2026-11-14")
        self.assertEqual(quarterly_financial_available_date("2026Q4"), "2027-03-31")

    def test_normalize_tw_symbol_restores_etf_leading_zeros(self) -> None:
        self.assertEqual(normalize_tw_symbol(50), ("0050", True))
        self.assertEqual(normalize_tw_symbol("'0050"), ("0050", True))
        self.assertEqual(normalize_tw_symbol(52), ("0052", True))
        self.assertEqual(normalize_tw_symbol(881), ("00881", True))
        self.assertEqual(normalize_tw_symbol("00631L"), ("00631L", True))
        self.assertEqual(normalize_tw_symbol("2330"), ("2330", False))

    def test_official_parsers_extract_full_ohlcv_and_chips(self) -> None:
        mi_payload = {
            "stat": "OK",
            "date": "20261204",
            "tables": [
                {
                    "title": "價格指數(臺灣證券交易所)",
                    "fields": ["指數", "收盤指數"],
                    "data": [["發行量加權股價指數", "23,123.45"]],
                },
                {
                    "title": "每日收盤行情(全部)",
                    "fields": [
                        "證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額",
                        "開盤價", "最高價", "最低價", "收盤價", "漲跌(+/-)", "漲跌價差",
                    ],
                    "data": [
                        ["2330", "台積電", "35,000,000", "42,100", "38,500,000,000", "1,090", "1,105", "1,085", "1,100", "+", "15.00"],
                        ["0050", "元大台灣50", "10,000,000", "9,000", "1,900,000,000", "190", "191", "189", "190", "-", "1.00"],
                        ["3702A", "特股", "100", "1", "5,000", "50", "50", "50", "50", "+", "0.00"],
                    ],
                },
            ],
        }
        bars, taiex = parse_twse_mi_index(mi_payload, "2026-12-04")
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0]["stock_id"], "2330")
        self.assertEqual(bars[0]["transactions"], 42100)
        self.assertEqual(bars[0]["open"], 1090.0)
        self.assertEqual(bars[0]["spread"], 15.0)
        self.assertEqual(bars[1]["spread"], -1.0)
        assert taiex is not None
        self.assertEqual(taiex["close"], 23123.45)

        tpex_bars = parse_tpex_daily_close(
            [
                {
                    "Date": "1151204",
                    "SecuritiesCompanyCode": "3293",
                    "CompanyName": "鈊象",
                    "Open": "785",
                    "High": "795",
                    "Low": "780",
                    "Close": "790",
                    "Change": "+10",
                    "TradingShares": "2,484,000",
                    "TransactionAmount": "1,960,000,000",
                    "TransactionNumber": "3,120",
                }
            ],
            "2026-12-04",
        )
        self.assertEqual(len(tpex_bars), 1)
        self.assertEqual(tpex_bars[0]["date"], "2026-12-04")
        self.assertEqual(tpex_bars[0]["transactions"], 3120)

        t86 = parse_twse_t86(
            {
                "stat": "OK",
                "date": "20261204",
                "fields": [
                    "證券代號", "證券名稱",
                    "外陸資買賣超股數(不含外資自營商)", "外資自營商買賣超股數",
                    "投信買賣超股數", "自營商買賣超股數(自行買賣)", "自營商買賣超股數(避險)",
                    "三大法人買賣超股數",
                ],
                "data": [["2330", "台積電", "5,000,000", "200,000", "1,500,000", "-100,000", "50,000", "6,650,000"]],
            },
            "2026-12-04",
        )
        self.assertEqual(t86[0]["foreign_net_shares"], 5200000)
        self.assertEqual(t86[0]["trust_net_shares"], 1500000)

        margn_rows = [["2330", "台積電", "100", "80", "0", "1,000", "1,020", "50,000", "10", "5", "0", "200", "205", "50,000", "3", ""]] * 50
        mm = parse_twse_mi_margn({"stat": "OK", "date": "20261204", "tables": [{"fields": ["代號"], "data": margn_rows}]}, "2026-12-04")
        self.assertEqual(len(mm), 50)
        self.assertEqual(mm[0]["margin_balance"], 1020)

        bw = parse_twse_bwibbu(
            {
                "stat": "OK",
                "date": "20261204",
                "fields": ["證券代號", "證券名稱", "收盤價", "殖利率(%)", "股利年度", "本益比", "股價淨值比"],
                "data": [["2330", "台積電", "1,100", "1.82", "114", "24.5", "6.2"]],
            },
            "2026-12-04",
        )
        self.assertEqual(bw[0]["pe"], 24.5)

        ex_r = parse_twse_twt49u(
            {
                "stat": "OK",
                "fields": ["資料日期", "股票代號", "股票名稱", "除權息前收盤價", "除權息參考價", "權值+息值", "權/息"],
                "data": [["115年11月10日", "2330", "台積電", "1,000", "996", "4.0", "息"]],
            }
        )
        self.assertAlmostEqual(ex_r[0]["ratio"], 0.996, places=5)

        cr = parse_twse_twtauu(
            {
                "stat": "OK",
                "fields": ["恢復買賣日期", "股票代號", "名稱", "停止買賣前收盤價格", "恢復買賣參考價"],
                "data": [["115/11/16", "3714", "富采", "56.7", "101.0"]],
            }
        )
        self.assertEqual(cr[0]["action_type"], "CAPITAL_REDUCTION")
        self.assertAlmostEqual(cr[0]["ratio"], 101.0 / 56.7, places=4)

        tp_cr = parse_tpex_capred(
            {
                "tables": [
                    {
                        "fields": ["恢復買賣日期", "股票代號", "名稱", "最後交易日之收盤價格", "減資恢復買賣開始日參考價格"],
                        "data": [["115/10/01", "8069", "測試", "50.0", "100.0"]],
                    }
                ]
            }
        )
        self.assertAlmostEqual(tp_cr[0]["ratio"], 2.0, places=4)

        rev = parse_monthly_revenue_openapi(
            [
                {
                    "資料年月": "11510",
                    "公司代號": "2330",
                    "營業收入-當月營收": "300000000",
                    "營業收入-上月比較增減(%)": "5.2",
                    "營業收入-去年同月增減(%)": "31.4",
                    "累計營業收入-當月累計營收": "2500000000",
                    "累計營業收入-前期比較增減(%)": "29.0",
                }
            ],
            "TWSE_OPENAPI",
        )
        self.assertEqual(rev[0]["rev_ym"], "2026-10")
        self.assertEqual(rev[0]["available_date"], "2026-11-10")
        self.assertEqual(rev[0]["revenue"], 300_000_000_000.0)

        tdcc_csv = (
            "資料日期,證券代號,持股分級,人數,股數,占集保庫存數比例%\n"
            "20261204,2330,1,500000,100000000,2.5\n"
            "20261204,2330,12,200,120000000,5.0\n"
            "20261204,2330,15,1500,20000000000,82.5\n"
            "20261204,2330,17,1200000,25900000000,100.0\n"
        )
        tdcc = parse_tdcc_csv(tdcc_csv)
        self.assertEqual(len(tdcc), 1)
        self.assertEqual(tdcc[0]["total_holders"], 1200000)
        self.assertEqual(tdcc[0]["pct_400_plus"], 87.5)
        self.assertEqual(tdcc[0]["pct_1000_plus"], 82.5)
        self.assertEqual(tdcc[0]["pct_retail_under_10"], 2.5)

    def test_store_capital_reduction_recompute_and_pit_queries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "market_lake.sqlite3"
            store = MarketLakeStore(db_path)

            # 模擬 3714 富采減資前後 K 線：56.7 -> 101.0 (ratio = 101/56.7)
            store.upsert_daily_bars(
                [
                    {"stock_id": "3714", "stock_name": "富采", "date": "2026-11-04", "market": "上市", "open": 56.0, "high": 57.0, "low": 55.0, "close": 56.7, "volume_shares": 8000000, "turnover_twd": 450000000, "transactions": 3000},
                    {"stock_id": "3714", "stock_name": "富采", "date": "2026-11-16", "market": "上市", "open": 101.0, "high": 101.5, "low": 86.6, "close": 87.4, "volume_shares": 7184000, "turnover_twd": 650000000, "transactions": 4000},
                ]
            )
            store.upsert_corporate_actions(
                [
                    {"stock_id": "3714", "ex_date": "2026-11-16", "action_type": "CAPITAL_REDUCTION", "prev_close": 56.7, "ref_price": 101.0, "ratio": 101.0 / 56.7, "source": "TWSE_TWTAUU"}
                ]
            )
            updated = store.recompute_adjusted_prices(["3714"])
            self.assertEqual(updated, 1)

            df_adj = store.load_bars_dataframe("2026-11-01", "2026-11-20", stock_ids=["3714"], adjusted=True)
            self.assertAlmostEqual(float(df_adj.iloc[0]["close"]), 101.0, delta=0.1)
            self.assertEqual(float(df_adj.iloc[0]["raw_close"]), 56.7)
            self.assertEqual(float(df_adj.iloc[1]["close"]), 87.4)

            # Point-in-Time 防未來函數測試：2026-10 月營收 available_date = 2026-11-10
            store.upsert_monthly_revenue(
                [
                    {"stock_id": "3714", "rev_ym": "2026-09", "revenue": 1e9, "mom_pct": 1.0, "yoy_pct": 10.0, "available_date": "2026-10-10"},
                    {"stock_id": "3714", "rev_ym": "2026-10", "revenue": 1.5e9, "mom_pct": 50.0, "yoy_pct": 45.0, "available_date": "2026-11-10"},
                ]
            )
            _, yoy_before = store.get_latest_chip_and_rev_summary("3714", as_of="2026-11-09")
            _, yoy_on = store.get_latest_chip_and_rev_summary("3714", as_of="2026-11-10")
            self.assertEqual(yoy_before, 10.0)
            self.assertEqual(yoy_on, 45.0)

    def test_backfill_resumable_skips_completed_dates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mock_http = MagicMock()
            mock_http.get_json.return_value = {"stat": "很抱歉，沒有符合條件的資料!"}
            store = MarketLakeStore(Path(td) / "lake.sqlite3", http=mock_http)
            res1 = store.backfill_range(
                date(2026, 12, 3),
                date(2026, 12, 4),
                datasets=("bars",),
                include_actions=False,
            )
            self.assertEqual(res1["days_processed"], 2)
            self.assertEqual(res1["days_skipped"], 0)
            calls_after_first = mock_http.get_json.call_count

            # 重跑同一區間應全部跳過，不發出任何 HTTP 請求
            res2 = store.backfill_range(
                date(2026, 12, 3),
                date(2026, 12, 4),
                datasets=("bars",),
                include_actions=False,
            )
            self.assertEqual(res2["days_processed"], 0)
            self.assertEqual(res2["days_skipped"], 2)
            self.assertEqual(mock_http.get_json.call_count, calls_after_first)

    def test_tpex_exright_parser_both_formats_and_forward_adjustment(self) -> None:
        from quant.market_lake import MarketLakeStore, parse_tpex_exright

        # 1) 新版 TPEx `tables` 格式
        modern_payload = {
            "tables": [
                {
                    "fields": ["除權息日期", "代號", "名稱", "除權息前收盤價", "除權息參考價", "權值", "息值", "權值+息值", "權/息"],
                    "data": [["115/12/15", "6488", "環球晶", "500.00", "490.00", "0.00", "10.00", "10.00", "除息"]],
                }
            ]
        }
        rows_modern = parse_tpex_exright(modern_payload)
        self.assertEqual(len(rows_modern), 1)
        self.assertEqual(rows_modern[0]["stock_id"], "6488")
        self.assertEqual(rows_modern[0]["ex_date"], "2026-12-15")
        self.assertAlmostEqual(rows_modern[0]["cash_div"], 10.0)
        self.assertAlmostEqual(rows_modern[0]["ratio"], 0.98, places=4)
        self.assertEqual(rows_modern[0]["source"], "TPEX_EXRIGHT")

        # 2) 舊版 TPEx `aaData` 備援格式
        legacy_payload = {
            "aaData": [["115/12/15", "3293", "鈊象", "800.00", "760.00", "0.00", "40.00", "40.00", "除息"]]
        }
        rows_legacy = parse_tpex_exright(legacy_payload)
        self.assertEqual(len(rows_legacy), 1)
        self.assertEqual(rows_legacy[0]["stock_id"], "3293")
        self.assertAlmostEqual(rows_legacy[0]["cash_div"], 40.0)
        self.assertAlmostEqual(rows_legacy[0]["ratio"], 0.95, places=4)

        # 3) sync_corporate_actions_range 自動拉取 TPEx 上櫃除權息並重算 daily_bars 前複權價
        with tempfile.TemporaryDirectory() as tmp:
            mock_http = MagicMock()

            def _fake_get_json(url: str) -> dict:
                if "exright/dailyQry" in url:
                    return modern_payload
                return {"stat": "OK", "fields": [], "data": [], "tables": []}

            mock_http.get_json.side_effect = _fake_get_json
            store = MarketLakeStore(Path(tmp) / "lake.sqlite3", http=mock_http)
            store.upsert_daily_bars(
                [
                    {
                        "stock_id": "6488",
                        "date": "2026-12-14",
                        "market": "TPEX",
                        "open": 500.0,
                        "high": 505.0,
                        "low": 495.0,
                        "close": 500.0,
                        "volume_shares": 1_000_000,
                        "turnover_twd": 500_000_000.0,
                    },
                    {
                        "stock_id": "6488",
                        "date": "2026-12-15",
                        "market": "TPEX",
                        "open": 490.0,
                        "high": 495.0,
                        "low": 488.0,
                        "close": 492.0,
                        "volume_shares": 1_200_000,
                        "turnover_twd": 590_000_000.0,
                    },
                ]
            )
            synced = store.sync_corporate_actions_range(date(2026, 12, 14), date(2026, 12, 15))
            self.assertEqual(synced, 1)
            bars = store.load_bars_dataframe("2026-12-01", "2026-12-20", stock_ids=["6488"], adjusted=True)
            # 12/14 前複權收盤應乘以 0.98 -> 490.0；12/15 維持 492.0（消除假性除息跳空）
            c_14 = float(bars.loc[bars["date"] == "2026-12-14", "close"].iloc[0])
            c_15 = float(bars.loc[bars["date"] == "2026-12-15", "close"].iloc[0])
            self.assertAlmostEqual(c_14, 490.0, places=2)
            self.assertAlmostEqual(c_15, 492.0, places=2)


if __name__ == "__main__":
    unittest.main()
