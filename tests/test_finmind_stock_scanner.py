from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pandas as pd
import requests

from finmind_stock_scanner import (
    SIGNAL_TRACKER_HEADERS,
    SIGNAL_TRACKER_SHEET_NAME,
    add_moving_averages,
    build_signal_tracker_rows,
    classify_latest_alignment_signal,
    classify_latest_signal,
    FinMindRequestLimiter,
    _rate_limit_finmind_http_requests,
    format_alignment_report,
    load_scan_config,
    list_industries,
    list_markets,
    post_alignment_report_to_discord,
    scan_configured_universe,
    scan_industry,
    select_stocks,
    sync_alignment_to_gsheet,
    _cleanup_old_daily_reports,
)


def sample_stock_info() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "stock_id": "2330",
                "stock_name": "台積電",
                "industry_category": "半導體業",
                "type": "twse",
            },
            {
                "stock_id": "2303",
                "stock_name": "聯電",
                "industry_category": "半導體業",
                "type": "twse",
            },
            {
                "stock_id": "6488",
                "stock_name": "環球晶",
                "industry_category": "半導體業",
                "type": "tpex",
            },
            {
                "stock_id": "7777",
                "stock_name": "興櫃測試",
                "industry_category": "半導體業",
                "type": "emerging",
            },
            {
                "stock_id": "1101",
                "stock_name": "台泥",
                "industry_category": "水泥工業",
                "type": "twse",
            },
        ]
    )


class RecalcFromCacheTests(unittest.TestCase):
    def _prices_csv_frame(self) -> pd.DataFrame:
        from finmind_stock_scanner import add_moving_averages

        series = [90.0] * 100 + [100.0] * 75 + [100.0] * 28 + [103.0] * 14 + [104.0] * 3
        raw = pd.DataFrame(
            {
                "date": pd.date_range("2025-01-01", periods=len(series), freq="B"),
                "close": series,
                "Trading_Volume": [1_000_000] * len(series),
            }
        )
        analyzed = add_moving_averages(raw)
        analyzed.insert(0, "market", "上市")
        analyzed.insert(0, "industry_category", "半導體業")
        analyzed.insert(0, "stock_name", "測試")
        analyzed.insert(0, "stock_id", "9999")
        return analyzed

    def test_recalc_uses_saved_moving_averages_without_api(self) -> None:
        from finmind_stock_scanner import recalc_signals_from_prices

        _, alignments = recalc_signals_from_prices(self._prices_csv_frame())

        self.assertIn("MA17_MA45_gap_percent", alignments.columns)
        self.assertEqual(list(alignments["stock_id"]), ["9999"])
        self.assertEqual(alignments.iloc[0]["signal"], "剛金叉起漲")
        self.assertEqual(alignments.iloc[0]["vol_lots"], 1000)

    def test_recalc_from_cache_overwrites_csvs_and_dry_run_does_not(self) -> None:
        from finmind_stock_scanner import recalc_from_cache

        with tempfile.TemporaryDirectory() as tmp:
            daily = Path(tmp) / "daily"
            daily.mkdir()
            self._prices_csv_frame().to_csv(daily / "2026-10-20_prices.csv", index=False)
            config = {"output_directory": tmp}

            recalc_from_cache(config, as_of=date(2026, 10, 20), dry_run=True)
            self.assertFalse((daily / "2026-10-20_alignment_signals.csv").exists())

            recalc_from_cache(config, as_of=date(2026, 10, 20))
            saved = pd.read_csv(
                daily / "2026-10-20_alignment_signals.csv", dtype={"stock_id": str}
            )
            self.assertEqual(list(saved["stock_id"]), ["9999"])

    def test_recalc_from_cache_requires_prices_csv(self) -> None:
        from finmind_stock_scanner import recalc_from_cache

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                recalc_from_cache({"output_directory": tmp}, as_of=date(2026, 10, 20))


class FinMindStockScannerTests(unittest.TestCase):
    def test_lists_market_counts_and_industries(self) -> None:
        info = sample_stock_info()

        markets = list_markets(info).set_index("market")
        industries = list_industries(info, "上市")

        self.assertEqual(markets.loc["上市", "stock_count"], 3)
        self.assertEqual(markets.loc["上櫃", "stock_count"], 1)
        self.assertEqual(markets.loc["興櫃", "stock_count"], 1)
        self.assertEqual(
            industries.to_dict("records"),
            [
                {"industry_category": "半導體業", "stock_count": 2},
                {"industry_category": "水泥工業", "stock_count": 1},
            ],
        )

    def test_selects_by_market_and_industry(self) -> None:
        selected = select_stocks(sample_stock_info(), "上櫃", "半導體業")

        self.assertEqual(selected["stock_id"].tolist(), ["6488"])

    def test_configuration_excludes_deregistered_codes_and_etf_categories(self) -> None:
        from finmind_stock_scanner import _configured_universe

        info = pd.concat(
            [
                sample_stock_info(),
                pd.DataFrame(
                    [
                        {
                            "stock_id": "0050",
                            "stock_name": "ETF 測試",
                            "industry_category": "ETF",
                            "type": "twse",
                        },
                        {
                            "stock_id": "2473",
                            "stock_name": "已下市測試",
                            "industry_category": "半導體業",
                            "type": "twse",
                        },
                    ]
                ),
            ],
            ignore_index=True,
        )
        config = {
            "markets": ["上市", "上櫃"],
            "industries": ["半導體業"],
            "excluded_stocks": [
                {
                    "stock_id": "2473",
                    "stock_name": "已下市測試",
                    "reason": "已下市",
                }
            ],
            "excluded_industry_categories": ["ETF"],
        }

        universe = _configured_universe(info, config)

        self.assertEqual(universe[("上市", "半導體業")]["stock_id"].tolist(), ["2330", "2303"])
        self.assertEqual(universe[("上櫃", "半導體業")]["stock_id"].tolist(), ["6488"])

    def test_loads_project_scan_configuration(self) -> None:
        config = load_scan_config(Path("finmind_scanner.json"))

        self.assertEqual(config["markets"], ["上市", "上櫃"])
        self.assertEqual(config["max_requests_per_hour"], 540)
        self.assertEqual(config["min_request_interval_seconds"], 6.7)
        excluded_ids = {item["stock_id"] for item in config["excluded_stocks"]}
        self.assertIn("3702A", excluded_ids)
        self.assertIn("3036A", excluded_ids)

    def test_request_limiter_enforces_rolling_hour_across_calls(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            current_time = [1000.0]
            limiter = FinMindRequestLimiter(
                Path(directory) / "request_history.sqlite3",
                max_requests_per_hour=2,
                min_interval_seconds=1800,
            )
            with (
                patch(
                    "finmind_stock_scanner.time.time",
                    side_effect=lambda: current_time[0],
                ),
                patch(
                    "finmind_stock_scanner.time.sleep",
                    side_effect=lambda duration: current_time.__setitem__(
                        0, current_time[0] + duration
                    ),
                ) as sleep,
            ):
                limiter.wait_for_slot()
                limiter.wait_for_slot()
                limiter.wait_for_slot()

            self.assertEqual(sleep.call_count, 2)
            with closing(sqlite3.connect(limiter.database_path)) as connection:
                timestamps = [
                    row[0]
                    for row in connection.execute(
                        "SELECT requested_at FROM request_times ORDER BY requested_at"
                    )
                ]
            self.assertEqual(len(timestamps), 2)
            self.assertGreaterEqual(timestamps[-1] - 1000.0, 3600)

    def test_http_limiter_counts_each_outbound_attempt_including_retries_and_login(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            limiter = FinMindRequestLimiter(
                Path(directory) / "request_history.sqlite3",
                max_requests_per_hour=10,
                min_interval_seconds=360,
            )
            with (
                patch.object(limiter, "wait_for_slot") as wait_for_slot,
                patch(
                    "finmind_stock_scanner.requests.adapters.HTTPAdapter.send",
                    autospec=True,
                ) as adapter_send,
            ):
                # Each login and retry sends a separate outbound HTTP attempt.
                with _rate_limit_finmind_http_requests(limiter):
                    adapter = requests.adapters.HTTPAdapter()
                    request = requests.Request(
                        "GET", "https://example.invalid"
                    ).prepare()
                    for _ in range(4):
                        adapter.send(request)

            self.assertEqual(adapter_send.call_count, 4)
            self.assertEqual(wait_for_slot.call_count, 4)

    def test_calculates_ma17_and_ma45_and_classifies_near_cross(self) -> None:
        prices = pd.DataFrame(
            {
                "date": pd.date_range("2025-01-01", periods=220, freq="B"),
                "close": [100.0] * 190 + [100.5] * 30,
            }
        )

        analyzed = add_moving_averages(prices)
        signal = classify_latest_signal(analyzed)

        self.assertIsNotNone(signal)
        assert signal is not None
        self.assertEqual(signal["signal"], "剛金叉起漲")
        self.assertGreaterEqual(signal["MA3"], signal["MA17"])
        self.assertGreater(signal["MA45"], signal["MA117"])
        self.assertGreater(signal["MA117"], signal["MA189"])
        self.assertLessEqual(signal["gap_percent"], 2.5)
        self.assertGreater(signal["gap_percent"], 0.0)
        self.assertIn("ma17_trend", signal)

    def test_classifies_ma45_above_ma17(self) -> None:
        # Construct series where close >= MA3 >= MA45 > MA17 (-1.5% <= gap < 0%), MA17 rising & converging toward MA45
        prices = pd.DataFrame(
            {
                "date": pd.date_range("2025-01-01", periods=220, freq="B"),
                "close": [90.0] * 100 + [100.0] * 60 + [106.0] * 42 + [103.0] * 14 + [106.5, 107.0, 107.5, 108.0],
            }
        )

        signal = classify_latest_signal(add_moving_averages(prices))

        self.assertIsNotNone(signal)
        assert signal is not None
        self.assertEqual(signal["signal"], "即將金叉")
        self.assertGreaterEqual(signal["close"], signal["MA45"])
        self.assertGreaterEqual(signal["MA3"], signal["MA45"])
        self.assertGreaterEqual(signal["MA45"], signal["MA17"])
        self.assertGreater(signal["MA45"], signal["MA117"])
        self.assertGreater(signal["MA117"], signal["MA189"])
        self.assertGreaterEqual(signal["gap_percent"], -1.5)
        self.assertLess(signal["gap_percent"], 0.0)

    def test_v65_rejects_limit_down_crash_death_cross_and_cap_reduction_gap(self) -> None:
        # 1. 連兩日跌停破線（3374 精材情境）：MA3 仍滯後 >= MA45，但 close 已跌破 MA17/MA45 -> 必須拒絕
        crash_closes = [90.0] * 100 + [100.0] * 75 + [100.0] * 28 + [103.0] * 14 + [112.0, 109.0, 99.0]
        self.assertIsNone(
            classify_latest_signal(
                add_moving_averages(
                    pd.DataFrame({"date": pd.date_range("2025-01-01", periods=len(crash_closes), freq="B"), "close": crash_closes})
                )
            )
        )

        # 2. 剛死叉下彎（1709 和益情境）：MA17 剛由上往下穿破 MA45 且斜率向下 -> 不可誤標「即將金叉」
        dc_closes = [80.0] * 100 + [95.0] * 70 + [110.0] * 33 + [102.0] * 15 + [106.0, 106.5]
        dc_df = add_moving_averages(
            pd.DataFrame({"date": pd.date_range("2025-01-01", periods=len(dc_closes), freq="B"), "close": dc_closes})
        )
        self.assertIsNone(classify_latest_signal(dc_df))

        # 3. 疑似減資未前複權跳空（3714 富采情境）：open 較前收跳空 +78% -> 必須拒絕
        gap_closes = [56.0] * 218 + [87.4, 88.0]
        gap_opens = [56.0] * 218 + [101.0, 87.5]
        gap_df = add_moving_averages(
            pd.DataFrame(
                {
                    "date": pd.date_range("2025-01-01", periods=220, freq="B"),
                    "open": gap_opens,
                    "close": gap_closes,
                }
            )
        )
        self.assertIsNone(classify_latest_signal(gap_df))

        # 4. 低價股 (< 30 元) -> 必須拒絕
        low_px = pd.DataFrame(
            {
                "date": pd.date_range("2025-01-01", periods=220, freq="B"),
                "close": [15.0] * 190 + [15.1] * 30,
            }
        )
        self.assertIsNone(classify_latest_signal(add_moving_averages(low_px)))

    def test_rejects_signal_when_gap_is_below_negative_1_point_5(self) -> None:
        # MA45 >= MA17, but gap is below -1.5% (e.g. -5.8%), not yet close enough to golden cross
        prices = pd.DataFrame(
            {
                "date": pd.date_range("2025-01-01", periods=220, freq="B"),
                "close": [90.0] * 100 + [100.0] * 75 + [120.0] * 28 + [108.0] * 14 + [118.0] * 3,
            }
        )
        self.assertIsNone(classify_latest_signal(add_moving_averages(prices)))

    def test_classifies_golden_cross_in_extended_range(self) -> None:
        # Gap between 1.0% and 2.5% (e.g. ~1.9%), previously rejected, now accepted as 剛金叉起漲
        prices = pd.DataFrame(
            {
                "date": pd.date_range("2025-01-01", periods=220, freq="B"),
                "close": [90.0] * 100 + [100.0] * 75 + [100.0] * 28 + [103.0] * 14 + [104.0] * 3,
            }
        )
        signal = classify_latest_signal(add_moving_averages(prices))
        self.assertIsNotNone(signal)
        assert signal is not None
        self.assertEqual(signal["signal"], "剛金叉起漲")
        self.assertGreater(signal["gap_percent"], 1.0)
        self.assertLessEqual(signal["gap_percent"], 2.5)

    def test_rejects_signal_when_gap_exceeds_positive_2_point_5(self) -> None:
        # Gap > 2.5%, over-extended beyond initial takeoff
        prices = pd.DataFrame(
            {
                "date": pd.date_range("2025-01-01", periods=220, freq="B"),
                "close": [90.0] * 100 + [100.0] * 75 + [100.0] * 28 + [105.0] * 14 + [108.0] * 3,
            }
        )
        self.assertIsNone(classify_latest_signal(add_moving_averages(prices)))

    def test_rejects_signal_when_ma3_is_not_above_all_lines(self) -> None:
        # MA45 >= MA17 and MA45 > MA117 > MA189, but MA3 < MA45
        prices = pd.DataFrame(
            {
                "date": pd.date_range("2025-01-01", periods=220, freq="B"),
                "close": [90.0] * 100 + [100.0] * 75 + [120.0] * 28 + [110.0] * 17,
            }
        )
        analyzed = add_moving_averages(prices)
        latest = analyzed.iloc[-1]
        self.assertGreaterEqual(latest["MA45"], latest["MA17"])
        self.assertLess(latest["MA3"], latest["MA45"])
        self.assertIsNone(classify_latest_signal(analyzed))

    def test_rejects_signal_when_ma189_is_not_below_ma117(self) -> None:
        # Make MA189 > MA117 while MA45 is near MA17
        prices = pd.DataFrame(
            {
                "date": pd.date_range("2025-01-01", periods=220, freq="B"),
                "close": [150.0] * 103 + [90.0] * 72 + [105.0] * 44 + [105.2],
            }
        )
        analyzed = add_moving_averages(prices)
        latest = analyzed.iloc[-1]
        self.assertGreater(latest["MA189"], latest["MA117"])
        self.assertIsNone(classify_latest_signal(analyzed))

    def test_does_not_select_stocks_well_below_ma17(self) -> None:
        prices = pd.DataFrame(
            {
                "date": pd.date_range("2025-01-01", periods=220, freq="B"),
                "close": [90.0] * 100 + [100.0] * 119 + [200.0],
            }
        )

        self.assertIsNone(classify_latest_signal(add_moving_averages(prices)))

    def test_classifies_alignment_when_fast_averages_are_above_long_averages(self) -> None:
        prices = pd.DataFrame(
            {
                "date": pd.date_range("2025-01-01", periods=220, freq="B"),
                "close": [100.0] * 190 + [100.5] * 30,
            }
        )

        signal = classify_latest_alignment_signal(add_moving_averages(prices))

        self.assertIsNotNone(signal)
        assert signal is not None
        self.assertGreaterEqual(signal["MA3"], signal["MA17"])
        self.assertGreater(signal["MA45"], signal["MA117"])
        self.assertGreater(signal["MA117"], signal["MA189"])
        self.assertLessEqual(signal["MA17_MA45_gap_percent"], 2.5)

    def test_does_not_classify_alignment_if_fast_averages_are_not_both_above(self) -> None:
        prices = pd.DataFrame(
            {
                "date": pd.date_range("2025-01-01", periods=220, freq="B"),
                "close": [100.0] * 190 + [99.5] * 30,
            }
        )

        self.assertIsNone(
            classify_latest_alignment_signal(add_moving_averages(prices))
        )

    def test_formats_empty_alignment_report(self) -> None:
        report = format_alignment_report(
            pd.DataFrame(), as_of=date(2026, 10, 12), failed_count=3
        )

        self.assertEqual(len(report), 1)
        self.assertIn("2026-10-12", report[0])
        self.assertIn("今日沒有符合條件", report[0])
        self.assertIn("3 檔股票資料抓取失敗", report[0])

    def test_posts_alignment_report_with_bot_authentication(self) -> None:
        signals = pd.DataFrame(
            [
                {
                    "stock_id": "2330",
                    "stock_name": "台積電",
                    "close": 1000,
                    "MA17": 100,
                    "MA45": 100.5,
                    "MA117": 99,
                    "MA189": 98,
                    "MA17_MA45_gap_percent": 0.5,
                }
            ]
        )
        response = MagicMock(status=200)
        response.__enter__.return_value = response
        with patch(
            "finmind_stock_scanner.urlopen", return_value=response
        ) as urlopen:
            sent_count = post_alignment_report_to_discord(
                signals,
                channel_id="123456789",
                bot_token="test-token",
                as_of=date(2026, 10, 12),
            )

        self.assertEqual(sent_count, 1)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://discord.com/api/v10/channels/123456789/messages")
        self.assertEqual(request.get_header("Authorization"), "Bot test-token")

    def test_post_alignment_report_multi_chunk_replies_to_first_message(self) -> None:
        signals = pd.DataFrame(
            [
                {
                    "stock_id": f"{2000+i}",
                    "stock_name": f"測試股{i}",
                    "industry_category": "半導體業",
                    "close": 100.0,
                    "MA3": 101.0,
                    "MA17": 99.0,
                    "MA45": 98.0,
                    "gap_percent": 1.0,
                    "vol_lots": 1500,
                    "vol_status": "量能平穩",
                }
                for i in range(80)  # 產生超過 1800 字元的超長報告以觸發分段
            ]
        )
        calls = []

        def fake_urlopen(request, timeout=10):
            payload = json.loads(request.data.decode("utf-8"))
            calls.append(payload)
            mock_resp = MagicMock(status=200)
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.read.return_value = json.dumps({"id": "align-first-123"}).encode("utf-8")
            return mock_resp

        with patch("finmind_stock_scanner.urlopen", side_effect=fake_urlopen):
            with patch("time.sleep", return_value=None):
                sent_count = post_alignment_report_to_discord(
                    signals,
                    channel_id="123456789",
                    bot_token="test-token",
                    as_of=date(2026, 10, 12),
                )

        self.assertGreater(sent_count, 1)
        self.assertNotIn("message_reference", calls[0])
        self.assertIn("message_reference", calls[1])
        self.assertEqual(calls[1]["message_reference"]["message_id"], "align-first-123")
        self.assertFalse(calls[1]["message_reference"]["fail_if_not_exists"])
        self.assertEqual(calls[1]["allowed_mentions"], {"replied_user": False})
        # Continuation should not repeat heading / （續）
        self.assertNotIn("（續）", calls[1]["content"])
        self.assertIn("1. 2000 測試股0", calls[0]["content"])
        self.assertNotIn("`", calls[0]["content"])
        # Alignment report should not contain Markdown bold markers
        self.assertNotIn("**", calls[0]["content"])
        self.assertNotIn("**", calls[1]["content"])

    def test_post_rebound_report_multi_chunk_replies_to_first_message(self) -> None:
        rebound = pd.DataFrame(
            [
                {
                    "stock_id": f"{3000+i}",
                    "stock_name": f"反彈股{i}",
                    "industry_category": "半導體業",
                    "close": 120.0,
                    "high_60d": 150.0,
                    "drop_amount": 30.0,
                    "drop_pct": 20.0,
                    "support_ma": "45MA",
                    "support_price": 119.0,
                    "support_gap_pct": 0.84,
                    "target_ma17": 130.0,
                    "potential_return_pct": 8.33,
                    "close_strength": 0.75,
                    "vol_lots": 2000,
                    "vol_status": "量能平穩",
                }
                for i in range(50)
            ]
        )
        calls = []

        def fake_urlopen(request, timeout=10):
            payload = json.loads(request.data.decode("utf-8"))
            calls.append(payload)
            mock_resp = MagicMock(status=200)
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.read.return_value = json.dumps({"id": "rebound-first-456"}).encode("utf-8")
            return mock_resp

        from finmind_stock_scanner import post_rebound_report_to_discord

        with patch("finmind_stock_scanner.urlopen", side_effect=fake_urlopen):
            with patch("time.sleep", return_value=None):
                sent_count = post_rebound_report_to_discord(
                    rebound,
                    channel_id="123456789",
                    bot_token="test-token",
                    as_of=date(2026, 10, 12),
                )

        self.assertGreater(sent_count, 1)
        self.assertNotIn("message_reference", calls[0])
        self.assertIn("message_reference", calls[1])
        self.assertEqual(calls[1]["message_reference"]["message_id"], "rebound-first-456")
        self.assertFalse(calls[1]["message_reference"]["fail_if_not_exists"])
        self.assertEqual(calls[1]["allowed_mentions"], {"replied_user": False})
        # Continuation should not repeat heading / （續）
        self.assertNotIn("（續）", calls[1]["content"])
        self.assertIn("1. 3000 反彈股0", calls[0]["content"])
        self.assertIn("└ 踩 45MA (+0.8%)", calls[0]["content"])
        self.assertNotIn("`", calls[0]["content"])

    def test_scan_writes_prices_signals_and_failures(self) -> None:
        prices = pd.DataFrame(
            {
                "date": pd.date_range(
                    end="2026-03-31", periods=220, freq="B"
                ),
                "close": [100.0] * 190 + [100.5] * 30,
                "open": [100.0] * 220,
                "Trading_Volume": [1000] * 220,
                "stock_id": ["from-finmind"] * 220,
            }
        )
        loader = Mock()
        loader.taiwan_stock_daily.side_effect = [prices, pd.DataFrame()]
        stocks = select_stocks(sample_stock_info(), "上市", "半導體業")

        with tempfile.TemporaryDirectory() as directory, patch.object(
            FinMindRequestLimiter, "wait_for_slot"
        ):
            (prices_path, alignment_path, failures_path, alignment_count) = scan_industry(
                loader=loader,
                stocks=stocks,
                market="上市",
                industry="半導體業",
                output_dir=Path(directory),
                as_of=date(2026, 3, 31),
            )

            self.assertTrue(prices_path.is_file())
            self.assertTrue(alignment_path.is_file())
            self.assertIsNotNone(failures_path)
            assert failures_path is not None
            self.assertTrue(failures_path.is_file())
            self.assertEqual(alignment_count, 1)
            saved_prices = pd.read_csv(
                prices_path, dtype={"stock_id": str}, parse_dates=["date"]
            )
            saved_alignment = pd.read_csv(alignment_path)
            saved_failures = pd.read_csv(failures_path, dtype={"stock_id": str})

        self.assertTrue((saved_prices["date"] >= pd.Timestamp("2025-09-30")).all())
        self.assertTrue((saved_prices["date"] <= pd.Timestamp("2026-03-31")).all())
        self.assertLess(len(saved_prices), 220)
        self.assertEqual(saved_prices["stock_id"].unique().tolist(), ["2330"])
        self.assertEqual(len(saved_alignment), 1)
        self.assertIn("MA189", saved_prices.columns)
        self.assertEqual(saved_failures["stock_id"].tolist(), ["2303"])
        self.assertEqual(loader.taiwan_stock_daily.call_count, 2)

    def test_configured_scan_writes_consolidated_daily_csvs(self) -> None:
        prices = pd.DataFrame(
            {
                "date": pd.date_range(
                    end="2026-03-31", periods=220, freq="B"
                ),
                "close": [100.0] * 190 + [100.5] * 30,
                "open": [100.0] * 220,
                "Trading_Volume": [1000] * 220,
            }
        )
        loader = Mock()
        loader.taiwan_stock_daily.return_value = prices
        config = {
            "markets": ["上市", "上櫃"],
            "industries": ["半導體業"],
            "excluded_stocks": [],
            "excluded_industry_categories": ["ETF"],
            "max_requests_per_hour": 540,
            "min_request_interval_seconds": 6.7,
            "local_retention_days": 30,
            "post_alignment_to_discord": False,
            "stock_channel_id": "123456",
            "output_directory": "ignored",
        }
        with tempfile.TemporaryDirectory() as directory, patch(
            "finmind_stock_scanner.time.sleep"
        ):
            reports, failure_count, alignment_count, group_failure_count = (
                scan_configured_universe(
                    loader,
                    sample_stock_info(),
                    config,
                    output_dir=Path(directory),
                    as_of=date(2026, 3, 31),
                )
            )

            self.assertTrue(reports["prices"].is_file())
            self.assertTrue(reports["alignment_signals"].is_file())
            self.assertTrue(reports["failures"].is_file())
            self.assertEqual(failure_count, 0)
            self.assertEqual(group_failure_count, 0)
            self.assertEqual(alignment_count, 3)
            saved_prices = pd.read_csv(
                reports["prices"], dtype={"stock_id": str}
            )

        self.assertEqual(set(saved_prices["market"]), {"上市", "上櫃"})
        self.assertEqual(set(saved_prices["stock_id"]), {"2330", "2303", "6488"})
        self.assertGreater(len(saved_prices), 0)
        self.assertLess(len(saved_prices), 660)

    def test_build_signal_tracker_rows_tracks_new_and_continuing_stocks(self) -> None:
        day1_df = pd.DataFrame(
            [
                {
                    "market": "上市",
                    "industry_category": "半導體業",
                    "stock_id": "2330",
                    "stock_name": "台積電",
                    "date": "2026-10-15",
                    "close": 1000.0,
                    "MA17": 990.0,
                    "MA45": 985.0,
                    "MA117": 950.0,
                    "MA189": 910.0,
                    "gap_percent": -0.50,
                    "signal": "即將金叉",
                }
            ]
        )
        day1_rows = build_signal_tracker_rows(
            day1_df,
            existing_records=[],
            as_of=date(2026, 10, 15),
            updated_at="2026-10-15 18:00:00",
        )
        self.assertEqual(len(day1_rows), 1)
        self.assertEqual(day1_rows[0]["當日新進"], "🆕 是（新進榜）")
        self.assertEqual(day1_rows[0]["連續天數"], 1)

        day2_df = pd.DataFrame(
            [
                {
                    "market": "上市",
                    "industry_category": "半導體業",
                    "stock_id": "2330",
                    "stock_name": "台積電",
                    "date": "2026-10-16",
                    "close": 1010.0,
                    "MA17": 992.0,
                    "MA45": 985.0,
                    "MA117": 955.0,
                    "MA189": 915.0,
                    "gap_percent": 0.71,
                    "signal": "剛金叉起漲",
                },
                {
                    "market": "上櫃",
                    "industry_category": "半導體業",
                    "stock_id": "6488",
                    "stock_name": "環球晶",
                    "date": "2026-10-16",
                    "close": 500.0,
                    "MA17": 490.0,
                    "MA45": 487.0,
                    "MA117": 460.0,
                    "MA189": 430.0,
                    "gap_percent": 0.61,
                    "signal": "剛金叉起漲",
                },
            ]
        )
        day2_rows = build_signal_tracker_rows(
            day2_df,
            existing_records=day1_rows,
            as_of=date(2026, 10, 16),
            updated_at="2026-10-16 18:00:00",
        )

        self.assertEqual(len(day2_rows), 3)
        # 最新日期排最前面，且當日新進排在同日最上方
        self.assertEqual(day2_rows[0]["執行日期"], "2026-10-16")
        self.assertEqual(day2_rows[0]["股票代號"], "6488")
        self.assertEqual(day2_rows[0]["當日新進"], "🆕 是（新進榜）")
        self.assertEqual(day2_rows[0]["連續天數"], 1)

        self.assertEqual(day2_rows[1]["執行日期"], "2026-10-16")
        self.assertEqual(day2_rows[1]["股票代號"], "2330")
        self.assertEqual(day2_rows[1]["當日新進"], "🔄 否（持續符合）")
        self.assertEqual(day2_rows[1]["連續天數"], 2)
        self.assertIn("轉強突破", str(day2_rows[1]["每日執行狀況"]))

    def test_cleanup_does_not_delete_legacy_signals_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            daily = Path(tmp) / "daily"
            daily.mkdir()
            (daily / "2026-01-01_signals.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            (daily / "2026-01-01_alignment_signals.csv").write_text(
                "stock_id,MA17_MA45_gap_percent\n2330,0.1\n", encoding="utf-8"
            )

            logs = Path(tmp) / "logs"
            logs.mkdir()
            (logs / "2026-01-01_ai_calls.log").write_text("log\n", encoding="utf-8")
            (logs / "2026-02-10_ai_calls.log").write_text("keep\n", encoding="utf-8")

            _cleanup_old_daily_reports(daily, as_of=date(2026, 2, 15), retention_days=30)

            self.assertTrue((daily / "2026-01-01_signals.csv").exists())
            self.assertFalse((daily / "2026-01-01_alignment_signals.csv").exists())
            self.assertFalse((logs / "2026-01-01_ai_calls.log").exists())
            self.assertTrue((logs / "2026-02-10_ai_calls.log").exists())

    def test_sync_alignment_to_gsheet_auto_creates_worksheet_and_writes_rows(self) -> None:
        signals_df = pd.DataFrame(
            [
                {
                    "market": "上市",
                    "industry_category": "半導體業",
                    "stock_id": "2330",
                    "stock_name": "台積電",
                    "date": "2026-10-16",
                    "close": 1000.0,
                    "MA17": 990.0,
                    "MA45": 985.0,
                    "MA117": 950.0,
                    "MA189": 910.0,
                    "MA17_MA45_gap_percent": 0.51,
                    "signal": "剛金叉起漲",
                }
            ]
        )
        fake_ws = MagicMock()
        fake_ws.id = 42
        fake_ws.row_count = 1000
        fake_ws.col_count = len(SIGNAL_TRACKER_HEADERS)

        fake_spreadsheet = MagicMock()
        fake_spreadsheet.worksheets.return_value = []
        fake_spreadsheet.add_worksheet.return_value = fake_ws

        fake_gc = MagicMock()
        fake_gc.open_by_key.return_value = fake_spreadsheet

        with patch("finmind_stock_scanner.gspread.service_account", return_value=fake_gc):
            row_count = sync_alignment_to_gsheet(
                signals_df,
                as_of=date(2026, 10, 16),
                spreadsheet_id="test-sheet-id",
                credentials_path="sheetbot.json",
            )

        self.assertEqual(row_count, 1)
        fake_spreadsheet.add_worksheet.assert_called_once_with(
            title=SIGNAL_TRACKER_SHEET_NAME,
            rows=1000,
            cols=len(SIGNAL_TRACKER_HEADERS),
        )
        fake_ws.update.assert_called_once()
        updated_values = fake_ws.update.call_args.kwargs["values"]
        self.assertEqual(updated_values[0], SIGNAL_TRACKER_HEADERS)
        self.assertEqual(updated_values[1][4], "2330")
        self.assertIn("🆕", updated_values[1][6])


class ReboundAndMarketRegimeTests(unittest.TestCase):
    def _make_rebound_series(
        self,
        *,
        latest_close: float = 113.0,
        latest_max: float = 114.0,
        latest_min: float = 111.5,
    ) -> pd.DataFrame:
        # 溫和階梯回檔至 45MA (~114.2) 附近止穩量縮（非單日跌停接刀），符合 SASD v6.5.0 寧缺勿濫條件：
        # high_60d = 130.0, drop = 17.0 (13.1% >= 10%, >= 3.5 ATR), room to MA17 >= 5%, R:R >= 1.2
        closes = (
            [85.0] * 80
            + [100.0] * 85
            + [105.0] * 35
            + [129.0] * 14
            + [125.0, 120.0, 115.0, 112.5, 113.0, latest_close]
        )
        maxs = [c + 1.0 for c in closes[:-1]] + [latest_max]
        mins = [c - 1.0 for c in closes[:-1]] + [latest_min]
        vols = [2_500_000] * (len(closes) - 5) + [1_400_000] * 5  # 回檔量縮
        df = pd.DataFrame(
            {
                "stock_id": ["2357"] * len(closes),
                "stock_name": ["華碩"] * len(closes),
                "industry_category": ["電腦及週邊設備業"] * len(closes),
                "market": ["上市"] * len(closes),
                "date": pd.date_range("2025-06-01", periods=len(closes), freq="B"),
                "close": closes,
                "max": maxs,
                "min": mins,
                "Trading_Volume": vols,
            }
        )
        return add_moving_averages(df)

    def test_classify_rebound_signal_matches_valid_type_a_setup(self) -> None:
        from finmind_stock_scanner import classify_rebound_signal

        analyzed = self._make_rebound_series(
            latest_close=113.0, latest_max=114.0, latest_min=110.0
        )
        sig = classify_rebound_signal(analyzed)
        self.assertIsNotNone(sig)
        assert sig is not None
        self.assertEqual(sig["support_ma"], "45MA")
        self.assertGreaterEqual(sig["drop_amount"], 10.0)
        self.assertGreaterEqual(sig["drop_pct"], 10.0)
        self.assertGreaterEqual(sig["potential_return_pct"], 5.0)
        self.assertGreaterEqual(sig["close_strength"], 0.55)

    def test_classify_rebound_rejects_weak_close_strength_upper_shadow(self) -> None:
        from finmind_stock_scanner import classify_rebound_signal

        # Close near daily low -> close_strength = (113 - 112.5) / (118 - 112.5) = 0.09 < 0.55
        analyzed = self._make_rebound_series(
            latest_close=113.0, latest_max=118.0, latest_min=112.5
        )
        self.assertIsNone(classify_rebound_signal(analyzed))

    def test_rebound_min_drop_amount_tiers(self) -> None:
        from finmind_stock_scanner import _rebound_min_drop_amount

        self.assertIsNone(_rebound_min_drop_amount(25.0))
        self.assertEqual(_rebound_min_drop_amount(80.0), 10.0)
        self.assertEqual(_rebound_min_drop_amount(250.0), 30.0)
        self.assertEqual(_rebound_min_drop_amount(600.0), 100.0)
        self.assertEqual(_rebound_min_drop_amount(1200.0), 300.0)

    def test_evaluate_market_regime_lights(self) -> None:
        from finmind_stock_scanner import evaluate_market_regime

        # Green light: close >= MA17 and MA17 rising
        green_df = pd.DataFrame(
            {
                "date": pd.date_range("2026-01-01", periods=130, freq="B"),
                "close": [150.0] * 100 + [160.0] * 25 + [165.0] * 5,
            }
        )
        res_g = evaluate_market_regime(green_df, "0050")
        self.assertEqual(res_g["light"], "🟢綠燈")
        self.assertTrue(res_g["ma17_up"])
        self.assertFalse(res_g["ma45_down"])

        # Yellow light: close < MA17 but >= MA45
        yellow_df = pd.DataFrame(
            {
                "date": pd.date_range("2026-01-01", periods=130, freq="B"),
                "close": [140.0] * 85 + [160.0] * 40 + [153.0] * 5,
            }
        )
        res_y = evaluate_market_regime(yellow_df, "0050")
        self.assertEqual(res_y["light"], "🟡黃燈")

        # Red light: close < MA45 and MA45 falling
        red_df = pd.DataFrame(
            {
                "date": pd.date_range("2026-01-01", periods=130, freq="B"),
                "close": [180.0] * 80 + [170.0] * 30 + [140.0] * 20,
            }
        )
        res_r = evaluate_market_regime(red_df, "0050")
        self.assertEqual(res_r["light"], "🔴紅燈")
        self.assertTrue(res_r["ma45_down"])

    def test_build_rebound_watchlist_rows_matches_09_schema(self) -> None:
        from finmind_stock_scanner import (
            REBOUND_WATCHLIST_HEADERS,
            build_rebound_watchlist_rows,
            scan_rebound_from_prices,
        )

        analyzed = self._make_rebound_series(
            latest_close=113.0, latest_max=114.0, latest_min=110.0
        )
        rebound_df, failures_df = scan_rebound_from_prices(analyzed)
        self.assertEqual(len(failures_df), 0)
        self.assertEqual(len(rebound_df), 1)

        rows = build_rebound_watchlist_rows(
            rebound_df,
            as_of=date(2026, 10, 21),
            market_light="🟡黃燈",
            existing_master_map={"2357": {"ai_summary_json": '{"score":85}', "war_room_url": "https://x/2357.html"}},
        )
        self.assertEqual(len(rows), 1)
        for col in REBOUND_WATCHLIST_HEADERS:
            self.assertIn(col, rows[0])
        self.assertEqual(rows[0]["stock_id"], "2357")
        self.assertEqual(rows[0]["market_light"], "🟡黃燈")
        self.assertEqual(rows[0]["war_room_url"], "https://x/2357.html")

    def test_liquidity_median_filters_single_day_volume_spike(self) -> None:
        from finmind_stock_scanner import passes_liquidity_median_guard

        dates = pd.bdate_range("2026-09-01", periods=20)
        # 19 天皆僅 800 萬成交值，最後 1 天暴衝 15 億（平均 > 8,000 萬，但中位數僅 800 萬 < 5,000 萬）
        turnovers = [8_000_000.0] * 19 + [1_500_000_000.0]
        df_zombie = pd.DataFrame(
            {
                "date": [d.strftime("%Y-%m-%d") for d in dates],
                "close": [100.0] * 20,
                "Trading_Volume": [t / 100.0 for t in turnovers],
                "Trading_money": turnovers,
            }
        )
        self.assertFalse(passes_liquidity_median_guard(df_zombie, min_median_turnover=50_000_000.0))

        df_healthy = pd.DataFrame(
            {
                "date": [d.strftime("%Y-%m-%d") for d in dates],
                "close": [100.0] * 20,
                "Trading_Volume": [800_000.0] * 20,
                "Trading_money": [80_000_000.0] * 20,
            }
        )
        self.assertTrue(passes_liquidity_median_guard(df_healthy, min_median_turnover=50_000_000.0))

    def test_ex_dividend_gap_compensation_prevents_false_poc_resistance(self) -> None:
        from finmind_stock_scanner import (
            compensate_ex_dividend_gaps,
            compute_deterministic_trade_setup,
        )

        dates = pd.bdate_range("2026-06-01", periods=65)
        rows = []
        for idx, dt in enumerate(dates):
            if idx < 54:
                # 除息前密集在 105.0 元（除息前一日收 106.0 元；配息 6 元後等效價約 99.06 元）
                c = 106.0 if idx == 53 else 105.0
                vol = 8_000_000.0 if idx >= 49 else 2_000_000.0
            else:
                # 10 個交易日前除息 6 元（100.0 元開出）後緩步墊高至今日 102.0 元
                c = round(100.0 + (idx - 54) * 0.2, 2)
                vol = 2_000_000.0
            rows.append(
                {
                    "date": dt.strftime("%Y-%m-%d"),
                    "open": round(c - 0.2, 2),
                    "max": round(c + 0.5, 2),
                    "min": round(c - 0.5, 2),
                    "close": c,
                    "Trading_Volume": vol,
                }
            )
        raw_df = pd.DataFrame(rows)
        ex_dt_str = dates[54].strftime("%Y-%m-%d")
        # 同時測試 FinMind 原始欄位格式 (CashExDividendTradingDate + CashEarningsDistribution)
        div_df = pd.DataFrame(
            [
                {
                    "CashExDividendTradingDate": ex_dt_str,
                    "CashEarningsDistribution": 6.0,
                    "CashStatutorySurplus": 0.0,
                }
            ]
        )

        unadjusted_setup = compute_deterministic_trade_setup(raw_df)
        compensated_df = compensate_ex_dividend_gaps(raw_df, div_df)
        compensated_setup = compute_deterministic_trade_setup(compensated_df)

        # 未還原前 POC 落在 105 元（誤判為上方巨量套牢壓力且跌破 17MA）；前複權還原後 105 元換算為 ~99.06 元（低於現價 102.0 元之底部支撐）
        self.assertAlmostEqual(float(unadjusted_setup["volume_poc_60d"]), 105.0, delta=0.5)
        self.assertEqual(unadjusted_setup["tp1_source"], "VOLUME_POC_RESISTANCE")
        self.assertGreater(float(unadjusted_setup["ma17_t"]), float(unadjusted_setup["close_t"]))
        self.assertAlmostEqual(float(compensated_setup["volume_poc_60d"]), 99.06, delta=0.2)
        self.assertLess(float(compensated_setup["volume_poc_60d"]), float(compensated_setup["close_t"]))
        self.assertLess(float(compensated_setup["ma17_t"]), float(compensated_setup["close_t"]))
        self.assertLess(float(compensated_setup["atr_14"]), float(unadjusted_setup["atr_14"]))
        self.assertEqual(compensated_setup["tp1_source"], "ATR_3X_TARGET")
        self.assertIn("raw_max", compensated_df.columns)

    def test_configured_scan_writes_rebound_csvs_and_isolates_errors(self) -> None:
        prices = pd.DataFrame(
            {
                "date": pd.date_range(end="2026-03-31", periods=220, freq="B"),
                "close": [100.0] * 190 + [100.5] * 30,
                "open": [100.0] * 220,
                "Trading_Volume": [1000] * 220,
            }
        )
        loader = Mock()
        loader.taiwan_stock_daily.return_value = prices
        config = {
            "markets": ["上市"],
            "industries": ["半導體業"],
            "excluded_stocks": [],
            "excluded_industry_categories": ["ETF"],
            "max_requests_per_hour": 540,
            "min_request_interval_seconds": 6.7,
            "local_retention_days": 30,
            "post_alignment_to_discord": False,
            "sync_alignment_to_gsheet": False,
            "enable_rebound_in_scan_all": True,
            "sync_rebound_to_gsheet": True,
            "post_rebound_to_discord": True,
            "rebound_channel_id": "999888777",
            "stock_channel_id": "123456",
            "output_directory": "ignored",
        }
        fake_reb_df = pd.DataFrame(
            [{"stock_id": "2330", "stock_name": "台積電", "support_ma": "117MA", "support_gap_pct": 0.5, "close": 100.5, "close_strength": 0.8, "potential_return_pct": 5.0}]
        )
        fake_fail_df = pd.DataFrame(columns=["stock_id", "stock_name", "error"])

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("finmind_stock_scanner.time.sleep"),
            patch("finmind_stock_scanner.scan_rebound_from_prices", return_value=(fake_reb_df, fake_fail_df)) as mock_reb_scan,
            patch("finmind_stock_scanner.sync_rebound_watchlist_to_gsheet", return_value=1) as mock_reb_gs,
            patch("finmind_stock_scanner.post_rebound_report_to_discord", return_value=1) as mock_reb_dc,
            patch.dict("os.environ", {"BOT_TOKEN": "tok"}, clear=False),
        ):
            reports, failure_count, alignment_count, group_failure_count = scan_configured_universe(
                loader,
                sample_stock_info(),
                config,
                output_dir=Path(directory),
                as_of=date(2026, 3, 31),
            )
            self.assertEqual(failure_count, 0)
            self.assertEqual(group_failure_count, 0)
            self.assertEqual(alignment_count, 2)
            self.assertTrue(reports["rebound_signals"].is_file())
            self.assertTrue(reports["rebound_failures"].is_file())
            mock_reb_scan.assert_called_once()
            mock_reb_gs.assert_called_once()
            mock_reb_dc.assert_called_once()
            self.assertFalse(mock_reb_dc.call_args.kwargs["ai_executed"])

        # Rebound scan failure must not break alignment scan
        with (
            tempfile.TemporaryDirectory() as directory2,
            patch("finmind_stock_scanner.time.sleep"),
            patch("finmind_stock_scanner.scan_rebound_from_prices", side_effect=RuntimeError("boom")),
        ):
            reports2, fail2, align2, grp2 = scan_configured_universe(
                loader,
                sample_stock_info(),
                config,
                output_dir=Path(directory2),
                as_of=date(2026, 3, 31),
            )
            self.assertEqual((fail2, align2, grp2), (0, 2, 0))
            self.assertTrue(reports2["alignment_signals"].is_file())
            self.assertNotIn("rebound_signals", reports2)

    def test_cli_parser_supports_analyze_all_and_standalone_commands(self) -> None:
        from finmind_stock_scanner import _make_parser

        parser = _make_parser()
        args_all = parser.parse_args(
            ["analyze-all", "--date", "2026-12-10", "--skip-alignment", "--rescan-rebound", "--no-batch"]
        )
        self.assertEqual(args_all.command, "analyze-all")
        self.assertEqual(args_all.date, "2026-12-10")
        self.assertTrue(args_all.skip_alignment)
        self.assertFalse(args_all.skip_rebound)
        self.assertTrue(args_all.rescan_rebound)
        self.assertFalse(args_all.batch)

        args_align = parser.parse_args(["analyze-alignment", "--date", "2026-12-10", "--dry-run"])
        self.assertEqual(args_align.command, "analyze-alignment")
        self.assertTrue(args_align.dry_run)

        args_reb = parser.parse_args(
            ["analyze-rebound", "--date", "2026-12-10", "--rescan", "--post-scan-list", "--run-ai"]
        )
        self.assertEqual(args_reb.command, "analyze-rebound")
        self.assertTrue(args_reb.rescan)
        self.assertTrue(args_reb.post_scan_list)
        self.assertTrue(args_reb.run_ai)


if __name__ == "__main__":
    unittest.main()
