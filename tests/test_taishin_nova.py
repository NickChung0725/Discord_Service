"""Unit tests for Taishin Securities Nova API module (SASD v5.1.0).

100% mocks external credentials, Taishin SDK binary calls, Google Sheets, and Discord HTTP requests.
"""

from __future__ import annotations

from datetime import date
import json
import os
import unittest
from unittest.mock import MagicMock, patch

from gspread.exceptions import APIError
import pandas as pd

import tests  # noqa: F401
import fundamental_config
from taishin_client import (
    BSAction,
    MarketType,
    TaishinClient,
    TaishinCredentials,
    call_sdk_with_date_range,
    get_statement_method,
    iter_date_chunks,
    normalize_sdk_obj,
)
from macro_context import classify_macro_risk_tone, fetch_global_macro_context
from taishin_config import (
    DCA_0050_SHEET_NAME,
    HOLDINGS_SHEET_NAME,
    MEMORY_SHEET_NAME,
    SETTLEMENT_SHEET_NAME,
    STATEMENT_SHEET_NAME,
    TAISHIN_SHEET_SCHEMAS,
    UNTRACKED_HOLDING_TAG,
    build_statement_unique_key,
    clean_leading_zero_code,
    protect_leading_zero,
)
from taishin_portfolio_service import (
    TaishinPortfolioError,
    TaishinSheetManager,
    apply_ai_diagnosis_to_holdings,
    backfill_history,
    build_fresh_top_picks_block,
    build_portfolio_holdings_rows,
    compute_0050_technical_indicators,
    compute_ratchet_trailing_stop,
    compute_style_b_trim_plan,
    compute_weighted_avg_cost_from_statements,
    dump_portfolio_context,
    eval_dca_0050,
    evaluate_0050_dip_decision,
    extract_first_price,
    merge_statement_and_fills,
    normalize_settlement_or_pnl_record,
    normalize_statement_record,
    parse_portfolio_ai_response,
    reconcile_position_memory,
    run_morning_brief,
    sync_daily,
    sync_memory,
)


class FakePyO3Object:
    """Simulate a Rust PyO3 extension object without `__dict__` using `__slots__`."""

    __slots__ = ("stock_no", "stock_name", "qty", "price", "action", "_internal_ptr")

    def __init__(self, stock_no: str, stock_name: str, qty: int, price: float, action: Any) -> None:
        self.stock_no = stock_no
        self.stock_name = stock_name
        self.qty = qty
        self.price = price
        self.action = action
        self._internal_ptr = 0xDEADBEEF

    def some_method(self) -> str:
        return "should_be_ignored"


class TestTaishinNova(unittest.TestCase):
    # ----------------------------------------------------------------------- #
    # 1. Zero-Intrusion & Security Guardrails
    # ----------------------------------------------------------------------- #
    def test_zero_intrusion_on_public_fundamental_schemas_and_no_github_uploader(self) -> None:
        self.assertEqual(len(fundamental_config.SHEET_SCHEMAS), 12)
        self.assertEqual(len(TAISHIN_SHEET_SCHEMAS), 5)
        self.assertIn(MEMORY_SHEET_NAME, TAISHIN_SHEET_SCHEMAS)
        for tab in TAISHIN_SHEET_SCHEMAS:
            self.assertNotIn(tab, fundamental_config.SHEET_SCHEMAS)

        # Guardrail 6: Ensure github_uploader is never referenced in Taishin modules,
        # and bot_server.py never imports personal Taishin accounting modules.
        for mod_name in (
            "taishin/taishin_config.py",
            "taishin/taishin_client.py",
            "taishin/macro_context.py",
            "taishin_portfolio_service.py",
        ):
            with open(mod_name, encoding="utf-8") as fh:
                source = fh.read()
            self.assertNotIn("github_uploader", source)

        with open("bot_server.py", encoding="utf-8") as bot_fh:
            bot_source = bot_fh.read()
        self.assertNotIn("taishin_portfolio_service", bot_source)
        self.assertNotIn("taishin_client", bot_source)

    def test_sheet_manager_rejects_same_spreadsheet_id_as_public_cache(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GSHEET_SPREADSHEET_ID": "PUBLIC_SHEET_123",
                "TAISHIN_GSHEET_SPREADSHEET_ID": "PUBLIC_SHEET_123",
            },
        ):
            with self.assertRaises(TaishinPortfolioError):
                TaishinSheetManager()

    # ----------------------------------------------------------------------- #
    # 2. Rust PyO3 Binary Object Normalization
    # ----------------------------------------------------------------------- #
    def test_normalize_sdk_obj_converts_pyo3_slots_object_to_json_serializable_dict(self) -> None:
        pyo3_obj = FakePyO3Object("0050", "元大台灣50", 200, 188.5, BSAction.Buy)
        self.assertFalse(hasattr(pyo3_obj, "__dict__"))

        normalized = normalize_sdk_obj(pyo3_obj)
        self.assertIsInstance(normalized, dict)
        self.assertEqual(normalized["stock_no"], "0050")
        self.assertEqual(normalized["stock_name"], "元大台灣50")
        self.assertEqual(normalized["qty"], 200)
        self.assertEqual(normalized["price"], 188.5)
        self.assertNotIn("_internal_ptr", normalized)
        self.assertNotIn("some_method", normalized)

        # Must be directly JSON-serializable
        dumped = json.dumps(normalized, ensure_ascii=False)
        self.assertIn("0050", dumped)

    # ----------------------------------------------------------------------- #
    # 3. Statement Method Spelling Compatibility & Dynamic Date Probing
    # ----------------------------------------------------------------------- #
    def test_get_statement_method_supports_account_statment_and_account_statement(self) -> None:
        class SdkWithTypo:
            def account_statment(self, acc: Any) -> list[Any]:
                return []

        class SdkWithFixedName:
            def account_statement(self, acc: Any) -> list[Any]:
                return []

        self.assertIsNotNone(get_statement_method(SdkWithTypo()))
        self.assertIsNotNone(get_statement_method(SdkWithFixedName()))

    def test_call_sdk_with_date_range_probes_formats_and_filters_by_trade_date(self) -> None:
        # Case A: SDK rejects YYYYMMDD with ValueError, accepts YYYY-MM-DD
        calls_a: list[tuple[Any, ...]] = []

        def fn_iso_only(acc: Any, start_str: str, end_str: str) -> list[Any]:
            calls_a.append((acc, start_str, end_str))
            if "-" not in start_str:
                raise ValueError("Expected YYYY-MM-DD date format")
            return [
                {"trade_date": "2026-09-30", "stock_no": "2330", "qty": 1000},
                {"trade_date": "2026-10-15", "stock_no": "0050", "qty": 200},
                {"trade_date": "2026-11-05", "stock_no": "2317", "qty": 1000},
            ]

        res_a = call_sdk_with_date_range(fn_iso_only, "ACC1", "2026-10-01", "2026-10-31")
        self.assertEqual(len(calls_a), 2)
        self.assertEqual(calls_a[0][1:], ("20261001", "20261031"))
        self.assertEqual(calls_a[1][1:], ("2026-10-01", "2026-10-31"))
        self.assertEqual(len(res_a), 1)
        self.assertEqual(res_a[0]["stock_no"], "0050")

        # Case B: SDK only accepts 1 argument (acc)
        def fn_acc_only(acc: Any) -> list[Any]:
            return [
                {"trade_date": "20261010", "stock_no": "2357", "qty": 1000},
                {"trade_date": "20260801", "stock_no": "2357", "qty": 1000},
            ]

        res_b = call_sdk_with_date_range(fn_acc_only, "ACC1", "2026-10-01", "2026-10-31")
        self.assertEqual(len(res_b), 1)
        self.assertEqual(res_b[0]["trade_date"], "2026-10-10")

    # ----------------------------------------------------------------------- #
    # 4. 30-Day Chunked Historical Backfill & Single Login Guardrail
    # ----------------------------------------------------------------------- #
    def test_iter_date_chunks_splits_into_30_day_windows(self) -> None:
        chunks = iter_date_chunks("2026-01-01", "2026-03-15", chunk_days=30)
        self.assertEqual(
            chunks,
            [
                (date(2026, 1, 1), date(2026, 1, 30)),
                (date(2026, 1, 31), date(2026, 3, 1)),
                (date(2026, 3, 2), date(2026, 3, 15)),
            ],
        )

    def test_backfill_history_chunks_single_login_and_supplements_filled_history(self) -> None:
        fake_sdk = MagicMock()
        fake_sdk.login.return_value = [{"account": "9876543"}]

        def fake_statment(acc: Any, start_s: str, end_s: str) -> list[dict[str, Any]]:
            if start_s == "20260101":
                return [
                    {
                        "trade_date": "2026-01-10",
                        "order_no": "00123",
                        "stock_no": "0050",
                        "stock_name": "元大台灣50",
                        "action": "BUY",
                        "filled_qty": 100,
                        "filled_price": 180.0,
                        "fee": 25,
                        "tax": 0,
                        "net_amount": -18025,
                    }
                ]
            return []

        def fake_fills(acc: Any, start_s: str, end_s: str) -> list[dict[str, Any]]:
            if start_s == "20260101":
                # 1 duplicate already in statement + 1 missing trade that must be supplemented
                return [
                    {
                        "trade_date": "2026-01-10",
                        "order_no": "00123",
                        "stock_no": "0050",
                        "stock_name": "元大台灣50",
                        "action": "BUY",
                        "filled_qty": 100,
                        "filled_price": 180.0,
                    },
                    {
                        "trade_date": "2026-01-15",
                        "order_no": "00456",
                        "stock_no": "00878",
                        "stock_name": "國泰永續高股息",
                        "action": "SELL",
                        "filled_qty": 1000,
                        "filled_price": 22.5,
                    },
                ]
            return []

        fake_sdk.account_statment.side_effect = fake_statment
        fake_sdk.filled_history.side_effect = fake_fills
        fake_sdk.filled_history_detail.return_value = []
        fake_sdk.realized_profit_and_loses.return_value = [
            {
                "record_date": "2026-01-15",
                "stock_no": "00878",
                "stock_name": "國泰永續高股息",
                "qty": 1000,
                "buy_price": 20.0,
                "sell_price": 22.5,
                "net_amount": 22446,
                "realized_pnl": 2446,
                "realized_return_pct": 12.23,
            }
        ]
        fake_sdk.history_settlement.return_value = []

        creds = TaishinCredentials("A123456789", "pw", "certs/taishin_cert.pfx", "cert_pw", "9876543")
        client = TaishinClient(sdk=fake_sdk, credentials=creds)

        mock_sheet_mgr = MagicMock()
        mock_sheet_mgr.append_deduplicated_rows.side_effect = lambda tab, rows, **kw: len(rows)
        sleeps: list[float] = []

        result = backfill_history(
            client=client,
            sheet_mgr=mock_sheet_mgr,
            from_date="2026-01-01",
            to_date="2026-02-15",
            chunk_days=30,
            sleep_seconds=1.5,
            dry_run=False,
            sleep_fn=sleeps.append,
        )

        self.assertEqual(result["chunks_count"], 2)
        self.assertEqual(client.login_count, 1)
        fake_sdk.login.assert_called_once()
        self.assertEqual(sleeps, [1.5])
        self.assertEqual(result["fetched_statements"], 2)

        # Verify supplemented FILLED_HISTORY row has estimated ETF tax (0.1%) and source_api="FILLED_HISTORY"
        written_stmt_rows = mock_sheet_mgr.append_deduplicated_rows.call_args_list[0].args[1]
        supp_row = [r for r in written_stmt_rows if r["stock_no"] == "00878"][0]
        self.assertEqual(supp_row["source_api"], "FILLED_HISTORY")
        self.assertEqual(supp_row["tax"], 22)  # 22500 * 0.001 = 22.5 -> 22

    # ----------------------------------------------------------------------- #
    # 5. ETF Leading-Zero Protection, Deduplication & Batch Append with 429 Retry
    # ----------------------------------------------------------------------- #
    def test_etf_leading_zero_protection_and_batch_dedup_with_429_retry(self) -> None:
        self.assertEqual(protect_leading_zero("0050"), "'0050")
        self.assertEqual(protect_leading_zero("00878"), "'00878")
        self.assertEqual(protect_leading_zero("2330"), "2330")
        self.assertEqual(clean_leading_zero_code("'0050"), "0050")

        mock_ws = MagicMock()
        mock_ws.title = STATEMENT_SHEET_NAME
        headers = TAISHIN_SHEET_SCHEMAS[STATEMENT_SHEET_NAME]
        # Existing sheet already has 1 record for 0050 on 2026-10-01
        existing_row = [
            "2026-10-01",
            "2026-10-03",
            "STATEMENT",
            "9876543",
            "00100",
            "0050",
            "元大台灣50",
            "盤中零股",
            "BUY",
            "100",
            "185.5",
            "18550",
            "26",
            "0",
            "-18576",
            "{}",
            "2026-10-01T11:00:00+08:00",
        ]
        mock_ws.get_all_values.return_value = [headers, existing_row]

        # Simulate HTTP 429 on the first append_rows call, then succeed
        fake_resp = MagicMock()
        fake_resp.status_code = 429
        fake_resp.text = "Quota exceeded"
        api_err_429 = APIError(fake_resp)

        call_counter = {"append": 0}

        def flaky_append_rows(batch: list[list[Any]], **kwargs: Any) -> dict[str, Any]:
            call_counter["append"] += 1
            if call_counter["append"] == 1:
                raise api_err_429
            return {"updates": {"updatedRows": len(batch)}}

        mock_ws.append_rows.side_effect = flaky_append_rows

        mock_sp = MagicMock()
        mock_sp.worksheets.return_value = [mock_ws]
        mock_ws.row_values.return_value = headers

        retry_sleeps: list[float] = []
        mgr = TaishinSheetManager(
            spreadsheet_id="PRIVATE_TAISHIN_SHEET",
            spreadsheet=mock_sp,
            sleep_fn=retry_sleeps.append,
        )

        # Prepare 1 duplicate of existing row + 505 new rows (to test 500-row batch splitting)
        incoming: list[dict[str, Any]] = [
            {
                "trade_date": "2026-10-01",
                "settlement_date": "2026-10-03",
                "source_api": "STATEMENT",
                "account_no": "9876543",
                "order_no": "00100",
                "stock_no": "0050",
                "stock_name": "元大台灣50",
                "order_type": "盤中零股",
                "action": "BUY",
                "filled_qty": 100,
                "filled_price": 185.5,
                "gross_amount": 18550,
                "fee": 26,
                "tax": 0,
                "net_amount": -18576,
                "raw_json": "{}",
                "synced_at": "2026-10-01T11:00:00+08:00",
            }
        ]
        for i in range(1, 506):
            incoming.append(
                {
                    "trade_date": "2026-10-02",
                    "settlement_date": "2026-10-06",
                    "source_api": "STATEMENT",
                    "account_no": "9876543",
                    "order_no": f"0{i:04d}",
                    "stock_no": "0050",
                    "stock_name": "元大台灣50",
                    "order_type": "盤中零股",
                    "action": "BUY",
                    "filled_qty": i,
                    "filled_price": 186.0,
                    "gross_amount": i * 186,
                    "fee": 1,
                    "tax": 0,
                    "net_amount": -(i * 186 + 1),
                    "raw_json": "{}",
                    "synced_at": "2026-10-02T11:00:00+08:00",
                }
            )

        added = mgr.append_deduplicated_rows(STATEMENT_SHEET_NAME, incoming, sort_key="trade_date")
        self.assertEqual(added, 505)
        # 505 rows split into 500 + 5 -> 2 batches; first batch retried once on 429 -> total 3 calls
        self.assertEqual(call_counter["append"], 3)
        self.assertEqual(retry_sleeps, [2.0])
        mock_ws.append_row.assert_not_called()

        # Verify leading-zero single quote was applied to order_no and stock_no in the batch payload
        first_batch_matrix = mock_ws.append_rows.call_args_list[0].args[0]
        order_no_idx = headers.index("order_no")
        stock_no_idx = headers.index("stock_no")
        self.assertEqual(first_batch_matrix[0][stock_no_idx], "'0050")
        self.assertTrue(str(first_batch_matrix[0][order_no_idx]).startswith("'0"))

    # ----------------------------------------------------------------------- #
    # 6. Weighted Average Cost Fallback & AI Holdings Diagnosis Parsing
    # ----------------------------------------------------------------------- #
    def test_weighted_avg_cost_fallback_and_ai_diagnosis_merge(self) -> None:
        statements = [
            {"trade_date": "2026-09-01", "order_no": "1", "stock_no": "0050", "action": "BUY", "filled_qty": 100, "filled_price": 180.0},
            {"trade_date": "2026-09-15", "order_no": "2", "stock_no": "0050", "action": "BUY", "filled_qty": 300, "filled_price": 190.0},
        ]
        avg_costs = compute_weighted_avg_cost_from_statements(statements)
        # (100*180 + 300*190) / 400 = 75000 / 400 = 187.5
        self.assertEqual(avg_costs["0050"], 187.5)

        raw_inv = [{"stock_no": "0050", "stock_name": "元大台灣50", "qty": 400, "avg_cost_price": 0, "current_price": 200.0}]
        holdings = build_portfolio_holdings_rows(
            raw_inv,
            statement_records=statements,
            tech_map={"0050": {"close": 200.0, "ma17": 195.0, "ma45": 190.0, "ma117": 182.0}},
            public_cache={"0050": {"war_room_url": "https://example.com/0050_fund.html"}},
            snapshot_date=date(2026, 11, 1),
        )
        self.assertEqual(len(holdings), 1)
        self.assertEqual(holdings[0]["avg_cost_price"], 187.5)
        self.assertEqual(holdings[0]["total_cost"], 75000)
        self.assertEqual(holdings[0]["market_value"], 80000)
        self.assertEqual(holdings[0]["unrealized_pnl"], 5000)
        self.assertEqual(holdings[0]["war_room_url"], "https://example.com/0050_fund.html")

        ai_raw = """```json
        {
          "portfolio_overview": "投組穩健，0050 具安全墊優勢。",
          "holdings": [
            {
              "stock_no": "0050",
              "order_type": "盤中零股",
              "ai_action_tag": "順勢續抱",
              "ai_target_price": 215.0,
              "ai_stop_loss": 193.5,
              "ai_advice_summary": "現價高於買入均價 187.5 元達 +6.67%，守穩 17MA 續抱。"
            }
          ]
        }
        ```"""
        parsed = parse_portfolio_ai_response(ai_raw)
        merged = apply_ai_diagnosis_to_holdings(holdings, parsed)
        self.assertEqual(merged[0]["ai_action_tag"], "🟢 順勢續抱")
        self.assertEqual(merged[0]["ai_target_price"], 215.0)
        self.assertEqual(merged[0]["ai_stop_loss"], 193.5)

    def test_normalize_settlement_or_pnl_record_without_bank_balance(self) -> None:
        pnl_row = normalize_settlement_or_pnl_record(
            {
                "record_date": "2026-11-01",
                "stock_no": "2330",
                "stock_name": "台積電",
                "qty": 1000,
                "buy_price": 1000.0,
                "sell_price": 1050.0,
                "net_amount": 1045512,
                "realized_pnl": 44087,
                "realized_return_pct": 4.41,
            },
            record_type="REALIZED_PNL",
        )
        self.assertEqual(pnl_row["stock_no"], "2330")
        self.assertEqual(pnl_row["realized_pnl"], 44087)
        self.assertNotIn("bank_balance", pnl_row)
        self.assertNotIn("shortfall_alert", pnl_row)

    # ----------------------------------------------------------------------- #
    # 7. 0050 Smart Weekly Dip-Buying DCA Engine & Order Safety Gate
    # ----------------------------------------------------------------------- #
    def test_0050_dca_mon_thu_dip_trigger_and_friday_forced_buy_and_safety_gate(self) -> None:
        # Build synthetic 45-day price series for 0050 with a dip on the last day
        rows = []
        for i in range(44):
            rows.append({"date": f"2026-09-{i+1:02d}", "close": 190.0, "max": 191.0, "min": 189.0})
        rows.append({"date": "2026-10-28", "close": 184.0, "max": 186.0, "min": 183.5})
        df = pd.DataFrame(rows)

        metrics = compute_0050_technical_indicators(df)
        self.assertLessEqual(metrics["bias_ma17_pct"], -1.5)
        self.assertGreaterEqual(metrics["drop_10d_pct"], 2.5)

        # Case 1: Wednesday (2026-10-28 is Wednesday) with dip -> triggers buy immediately
        wed_decision = evaluate_0050_dip_decision(
            metrics,
            eval_date=date(2026, 10, 28),
            already_bought_this_week=False,
            weekly_budget_twd=10000,
        )
        self.assertTrue(wed_decision["should_buy"])
        self.assertGreater(wed_decision["order_qty_shares"], 0)
        self.assertIn("觸發低點訊號", wed_decision["trigger_reason"])

        # Case 2: Thursday without dip -> waits for Friday
        calm_metrics = {
            "close_price": 195.0,
            "intraday_low": 194.5,
            "ma17": 193.0,
            "ma45": 188.0,
            "rsi_14": 58.0,
            "kd_k": 65.0,
            "bias_ma17_pct": 1.04,
            "drop_10d_pct": 0.5,
        }
        thu_decision = evaluate_0050_dip_decision(
            calm_metrics,
            eval_date=date(2026, 10, 29),  # Thursday
            already_bought_this_week=False,
            weekly_budget_twd=10000,
        )
        self.assertFalse(thu_decision["should_buy"])
        self.assertEqual(thu_decision["order_qty_shares"], 0)

        # Case 3: Friday (2026-10-30) without Mon-Thu buy -> forces baseline DCA (0.6x ~ 1.5x)
        fri_decision = evaluate_0050_dip_decision(
            calm_metrics,
            eval_date=date(2026, 10, 30),  # Friday
            already_bought_this_week=False,
            weekly_budget_twd=10000,
        )
        self.assertTrue(fri_decision["should_buy"])
        self.assertIn("週五保底定投", fri_decision["trigger_reason"])
        self.assertGreaterEqual(fri_decision["multiplier"], 0.6)
        self.assertLessEqual(fri_decision["multiplier"], 1.5)
        self.assertGreater(fri_decision["order_qty_shares"], 0)

        # Case 4: Already bought this week -> skips even on Friday or dip
        skip_decision = evaluate_0050_dip_decision(
            metrics,
            eval_date=date(2026, 10, 30),
            already_bought_this_week=True,
            weekly_budget_twd=10000,
        )
        self.assertFalse(skip_decision["should_buy"])
        self.assertEqual(skip_decision["order_qty_shares"], 0)

        # Case 5: Order safety gate (DRY_RUN vs LIVE_ORDER with MarketType.IntradayOdd)
        fake_sdk = MagicMock()
        fake_sdk.login.return_value = [{"account": "9876543"}]
        fake_sdk.stock.place_order.return_value = {"order_no": "ODD99988"}
        creds = TaishinCredentials("A123456789", "pw", "certs/taishin_cert.pfx", "cert_pw", "9876543")
        client = TaishinClient(sdk=fake_sdk, credentials=creds)

        with (
            patch("my_stock_publisher.publish_my_stock_portal", return_value={"ok": False, "skipped": True}),
            patch("taishin_portfolio_service.TaishinSheetManager", side_effect=RuntimeError("offline")),
        ):
            # When enable_trading=False -> DRY_RUN, place_order NOT called
            res_dry = eval_dca_0050(
                client=client,
                sheet_mgr=None,
                price_df=df,
                eval_date=date(2026, 10, 28),
                already_bought_override=False,
                enable_trading=False,
                confirm_live_order=True,
                post_discord=False,
                dry_run=False,
            )
            self.assertEqual(res_dry["order_mode"], "DRY_RUN")
            fake_sdk.stock.place_order.assert_not_called()

            # When enable_trading=True AND confirm_live_order=True -> LIVE_ORDER, place_order called
            res_live = eval_dca_0050(
                client=client,
                sheet_mgr=None,
                price_df=df,
                eval_date=date(2026, 10, 28),
                already_bought_override=False,
                enable_trading=True,
                confirm_live_order=True,
                post_discord=False,
                dry_run=False,
            )
        self.assertEqual(res_live["order_mode"], "LIVE_ORDER")
        self.assertEqual(res_live["order_no"], "ODD99988")
        fake_sdk.stock.place_order.assert_called_once()
        placed_order = fake_sdk.stock.place_order.call_args.args[1]
        self.assertEqual(placed_order.market_type, MarketType.IntradayOdd)
        self.assertEqual(placed_order.symbol, "0050")

    # ----------------------------------------------------------------------- #
    # 8. SASD v5.2.0: Price Extractor, Attribution, Style B Trim & Ratchet Lock
    # ----------------------------------------------------------------------- #
    def test_extract_first_price_ignores_ma_percent_and_dates(self) -> None:
        self.assertEqual(extract_first_price("1,020 元 (17MA+12%)"), 1020.0)
        self.assertEqual(extract_first_price("於 17MA 支撐 985.5 元防守"), 985.5)
        self.assertEqual(extract_first_price("收盤 -4% 或 95.2 元"), 95.2)
        self.assertEqual(extract_first_price("2026Q3 合理 18倍PE 約 245 元"), 245.0)
        self.assertEqual(extract_first_price(1150.0), 1150.0)

    def test_style_b_trim_plan_handles_multi_lot_and_single_lot_intraday_odd(self) -> None:
        # >= 2 lots -> whole lots via 整張現股
        plan_3lots = compute_style_b_trim_plan(3000)
        self.assertEqual(plan_3lots["trim_qty"], 1000)
        self.assertEqual(plan_3lots["remain_qty"], 2000)
        self.assertEqual(plan_3lots["order_method"], "整張現股")

        plan_2lots = compute_style_b_trim_plan(2000)
        self.assertEqual(plan_2lots["trim_qty"], 1000)
        self.assertEqual(plan_2lots["remain_qty"], 1000)
        self.assertEqual(plan_2lots["order_method"], "整張現股")

        # 1 lot (1,000 shares) -> 500 shares via 盤中零股
        plan_1lot = compute_style_b_trim_plan(1000)
        self.assertEqual(plan_1lot["trim_qty"], 500)
        self.assertEqual(plan_1lot["remain_qty"], 500)
        self.assertEqual(plan_1lot["order_method"], "盤中零股")

    def test_position_memory_attribution_scale_in_partial_tp1_and_close_lifecycle(self) -> None:
        picks_bundle = {
            "ai_daily_picks": [
                {
                    "scan_date": "2026-10-30",
                    "rank": 1,
                    "category": "TOP_PICK",
                    "stock_id": "2330",
                    "stock_name": "台積電",
                    "close_at_pick": 1000,
                    "tactical_type": "🎯 短中期波段 (5~20日)",
                    "target_price_1": "1,120 元 (17MA+12%)",
                    "target_price_2": "1,220 元 (20倍PE)",
                    "stop_loss_price": "960 元 (-4%)",
                    "entry_thesis": "Q3 毛利率創高 + 法人連買",
                    "risk_note": "跌破 45MA 退場",
                    "war_room_url": "https://example.com/2330_fund.html",
                },
                {
                    "scan_date": "2026-10-30",
                    "rank": "W1",
                    "category": "WATCHLIST",
                    "stock_id": "2317",
                    "stock_name": "鴻海",
                    "close_at_pick": 200,
                    "entry_thesis": "拉回 17MA 低接",
                },
            ],
            "rebound_watchlist": [
                {
                    "scan_date": "2026-10-30",
                    "stock_id": "3008",
                    "stock_name": "大立光",
                    "close_price": 2300,
                    "high_60d": 2800,
                    "support_ma": "117MA",
                    "support_price": 2280,
                    "target_ma17": 2480,
                }
            ],
            "watchlist_master": {
                "2317": {
                    "stock_name": "鴻海",
                    "ai_summary_json": json.dumps(
                        {
                            "verdict": "AI伺服器動能強",
                            "trade_plan": {
                                "tactical_type": "波段",
                                "target_price_1": "225 元",
                                "target_price_2": "245 元",
                                "stop_loss_price": "192 元",
                                "invalidation": "月營收YoY轉負",
                            },
                        }
                    ),
                }
            },
        }

        statements_t1 = [
            # Matched TOP_PICK #1
            {"trade_date": "2026-10-31", "order_no": "1", "stock_no": "2330", "action": "BUY", "filled_qty": 1000, "filled_price": 1005.0},
            # Matched WATCHLIST W1
            {"trade_date": "2026-10-31", "order_no": "2", "stock_no": "2317", "action": "BUY", "filled_qty": 1000, "filled_price": 202.0},
            # Matched Rebound_Watchlist
            {"trade_date": "2026-10-31", "order_no": "3", "stock_no": "3008", "action": "BUY", "filled_qty": 100, "filled_price": 2310.0},
            # Untracked: 0050 DCA + legacy stock 2881 bought long ago
            {"trade_date": "2026-10-31", "order_no": "4", "stock_no": "0050", "action": "BUY", "filled_qty": 100, "filled_price": 190.0},
            {"trade_date": "2026-05-10", "order_no": "5", "stock_no": "2881", "action": "BUY", "filled_qty": 2000, "filled_price": 70.0},
        ]

        raw_inv_t1 = [
            {"stock_no": "2330", "stock_name": "台積電", "qty": 1000, "avg_cost_price": 1005.0, "current_price": 1015.0},
            {"stock_no": "2317", "stock_name": "鴻海", "qty": 1000, "avg_cost_price": 202.0, "current_price": 204.0},
            {"stock_no": "3008", "stock_name": "大立光", "qty": 100, "avg_cost_price": 2310.0, "current_price": 2330.0},
            {"stock_no": "0050", "stock_name": "元大台灣50", "qty": 100, "avg_cost_price": 190.0, "current_price": 192.0},
            {"stock_no": "2881", "stock_name": "富邦金", "qty": 2000, "avg_cost_price": 70.0, "current_price": 85.0},
        ]
        holdings_t1 = build_portfolio_holdings_rows(
            raw_inv_t1,
            statement_records=statements_t1,
            tech_map={"2330": {"close": 1015.0, "ma17": 995.0, "ma45": 970.0, "ma117": 930.0}},
            public_cache={},
            snapshot_date=date(2026, 10, 31),
        )

        # Day 1: Reconcile creates 3 memory cards; 0050 & 2881 stay untracked!
        mem_t1, proj_t1, events_t1 = reconcile_position_memory(
            existing_memory_rows=[],
            holdings_rows=holdings_t1,
            statement_records=statements_t1,
            settlement_records=[],
            picks_bundle=picks_bundle,
            as_of=date(2026, 10, 31),
        )
        self.assertEqual(len(mem_t1), 3)
        self.assertEqual({m["stock_no"] for m in mem_t1}, {"2330", "2317", "3008"})
        self.assertEqual(len([e for e in events_t1 if e["type"] == "NEW_BOUND"]), 3)

        card_2330 = [m for m in mem_t1 if m["stock_no"] == "2330"][0]
        self.assertEqual(card_2330["entry_source"], "AI_DAILY_TOP_PICK")
        self.assertEqual(card_2330["initial_tp1"], 1120.0)
        self.assertEqual(card_2330["initial_tp2"], 1220.0)
        self.assertEqual(card_2330["initial_sl"], 960.0)
        card_2330["user_note"] = "法說展望超預期"

        card_2317 = [m for m in mem_t1 if m["stock_no"] == "2317"][0]
        self.assertEqual(card_2317["entry_source"], "AI_DAILY_WATCHLIST")
        self.assertEqual(card_2317["initial_tp1"], 225.0)

        card_3008 = [m for m in mem_t1 if m["stock_no"] == "3008"][0]
        self.assertEqual(card_3008["entry_source"], "REBOUND_WATCHLIST")
        self.assertEqual(card_3008["initial_tp1"], 2480.0)

        # Verify untracked holdings have blank target/stop and UNTRACKED_HOLDING_TAG
        hold_0050 = [h for h in proj_t1 if h["stock_no"] == "0050"][0]
        self.assertEqual(hold_0050["ai_action_tag"], UNTRACKED_HOLDING_TAG)
        self.assertEqual(hold_0050["ai_target_price"], "")
        self.assertEqual(hold_0050["ai_stop_loss"], "")

        # Day 2: Scale-in (add another 1,000 shares of 2330 at 995 -> avg 1000) AND 2330 re-appears on picks with TP1=1190
        # Anchor TP1=1120 & user_note MUST stay locked without drifting!
        picks_bundle_t2 = {
            **picks_bundle,
            "ai_daily_picks": [
                *picks_bundle["ai_daily_picks"],
                {
                    "scan_date": "2026-11-02",
                    "rank": 1,
                    "category": "TOP_PICK",
                    "stock_id": "2330",
                    "target_price_1": "1,190 元",
                    "target_price_2": "1,300 元",
                    "stop_loss_price": "980 元",
                },
            ],
        }
        statements_t2 = [
            *statements_t1,
            {"trade_date": "2026-11-03", "order_no": "6", "stock_no": "2330", "action": "BUY", "filled_qty": 1000, "filled_price": 995.0},
        ]
        raw_inv_t2 = [
            {"stock_no": "2330", "stock_name": "台積電", "qty": 2000, "avg_cost_price": 1000.0, "current_price": 1125.0},
            {"stock_no": "2317", "stock_name": "鴻海", "qty": 1000, "avg_cost_price": 202.0, "current_price": 205.0},
            {"stock_no": "3008", "stock_name": "大立光", "qty": 100, "avg_cost_price": 2310.0, "current_price": 2340.0},
        ]
        holdings_t2 = build_portfolio_holdings_rows(
            raw_inv_t2,
            statement_records=statements_t2,
            tech_map={"2330": {"close": 1125.0, "ma17": 1060.0, "ma45": 1010.0, "ma117": 950.0}},
            public_cache={},
            snapshot_date=date(2026, 11, 3),
        )
        mem_t2, _, _ = reconcile_position_memory(
            existing_memory_rows=mem_t1,
            holdings_rows=holdings_t2,
            statement_records=statements_t2,
            settlement_records=[],
            picks_bundle=picks_bundle_t2,
            as_of=date(2026, 11, 3),
        )
        card_2330_t2 = [m for m in mem_t2 if m["stock_no"] == "2330"][0]
        self.assertEqual(card_2330_t2["peak_qty"], 2000)
        self.assertEqual(card_2330_t2["avg_cost_price"], 1000.0)
        self.assertEqual(card_2330_t2["initial_tp1"], 1120.0)  # Locked! Did NOT drift to 1190!
        self.assertEqual(card_2330_t2["user_note"], "法說展望超預期")
        self.assertGreaterEqual(card_2330_t2["trailing_stop"], 1006.0)  # Ratcheted to breakeven+!

        # Day 3: User sells half (1,000 shares) of 2330 at TP1 (1125) and sells all of 2317
        statements_t3 = [
            *statements_t2,
            {"trade_date": "2026-11-04", "order_no": "7", "stock_no": "2330", "action": "SELL", "filled_qty": 1000, "filled_price": 1125.0},
            {"trade_date": "2026-11-04", "order_no": "8", "stock_no": "2317", "action": "SELL", "filled_qty": 1000, "filled_price": 210.0},
        ]
        settlements_t3 = [
            {"record_date": "2026-11-04", "record_type": "REALIZED_PNL", "stock_no": "2317", "realized_pnl": 7100}
        ]
        raw_inv_t3 = [
            {"stock_no": "2330", "stock_name": "台積電", "qty": 1000, "avg_cost_price": 1000.0, "current_price": 1110.0},
            {"stock_no": "3008", "stock_name": "大立光", "qty": 100, "avg_cost_price": 2310.0, "current_price": 2340.0},
        ]
        holdings_t3 = build_portfolio_holdings_rows(
            raw_inv_t3,
            statement_records=statements_t3,
            tech_map={"2330": {"close": 1110.0, "ma17": 1065.0, "ma45": 1015.0, "ma117": 955.0}},
            public_cache={},
            snapshot_date=date(2026, 11, 4),
        )
        mem_t3, proj_t3, events_t3 = reconcile_position_memory(
            existing_memory_rows=mem_t2,
            holdings_rows=holdings_t3,
            statement_records=statements_t3,
            settlement_records=settlements_t3,
            picks_bundle=picks_bundle_t2,
            as_of=date(2026, 11, 4),
        )
        card_2330_t3 = [m for m in mem_t3 if m["stock_no"] == "2330"][0]
        self.assertEqual(card_2330_t3["status"], "TP1_PARTIAL_TAKEN")
        # Active target on 02_Portfolio_Holdings now advances to TP2 (1220.0)!
        hold_2330_t3 = [h for h in proj_t3 if h["stock_no"] == "2330"][0]
        self.assertEqual(hold_2330_t3["ai_target_price"], 1220.0)

        card_2317_t3 = [m for m in mem_t3 if m["stock_no"] == "2317"][0]
        self.assertEqual(card_2317_t3["status"], "CLOSED")
        self.assertEqual(card_2317_t3["realized_pnl"], 7100)
        self.assertTrue(any(e["type"] == "PARTIAL_TAKEN" and e["stock_no"] == "2330" for e in events_t3))
        self.assertTrue(any(e["type"] == "CLOSED" and e["stock_no"] == "2317" for e in events_t3))

        # Verify Ratchet Stop never decreases even if price later pulls back
        prev_stop = card_2330_t3["trailing_stop"]
        dipped_stop = compute_ratchet_trailing_stop(
            prev_trailing_stop=prev_stop,
            initial_sl=960.0,
            avg_cost_price=1000.0,
            current_price=1010.0,
            initial_tp1=1120.0,
            ma17=1020.0,
            status="TP1_PARTIAL_TAKEN",
        )
        self.assertGreaterEqual(dipped_stop, prev_stop)

    # ----------------------------------------------------------------------- #
    # 9. SASD v5.2.0: 08:15 Morning Brief (0-Token Mode vs AI_MODEL_HIGH) & Macro/Dump
    # ----------------------------------------------------------------------- #
    def test_morning_brief_skips_ai_when_only_untracked_holdings_and_calls_vertex_when_tracked(self) -> None:
        fake_sdk = MagicMock()
        fake_sdk.login.return_value = [{"account": "9876543"}]
        fake_sdk.account_statment.return_value = []
        fake_sdk.filled_history.return_value = []
        fake_sdk.filled_history_detail.return_value = []
        fake_sdk.realized_profit_and_loses.return_value = []
        fake_sdk.history_settlement.return_value = []
        fake_sdk.today_settlement.return_value = [
            {"record_date": "2026-11-02", "stock_no": "0050", "qty": 100, "net_amount": -19000}
        ]
        # Path A: Only 0050 in inventory -> 0 tracked memory cards -> 0 AI calls!
        fake_sdk.inventories.return_value = [
            {"stock_no": "0050", "stock_name": "元大台灣50", "qty": 500, "avg_cost_price": 185.0, "current_price": 192.0}
        ]

        creds = TaishinCredentials("A123456789", "pw", "certs/taishin_cert.pfx", "cert_pw", "9876543")
        client = TaishinClient(sdk=fake_sdk, credentials=creds)

        fake_macro = {
            "risk_tone": "🟢 國際順風偏多",
            "risk_note": "費半大漲",
            "compact_line": "費半指數 +2.45% ｜ 台積電ADR +3.10% ｜ 美元/台幣 32.05 (-0.12%)",
            "headlines": [{"title": "費半強彈創波段高", "source": "Reuters", "pub_time": "11-02 05:30"}],
            "prompt_block": "- 費半 +2.45%",
        }

        with (
            patch("taishin_portfolio_service.ask_vertex_ai_with_meta") as mock_vertex,
            patch(
                "taishin_portfolio_service.load_public_picks_for_attribution",
                return_value={"ai_daily_picks": [], "rebound_watchlist": [], "watchlist_master": {}},
            ),
            patch("taishin_portfolio_service.load_public_watchlist_cache", return_value={}),
            patch("taishin_portfolio_service.load_public_deep_fundamental_context", return_value={}),
            patch("services.news_intel_service.fetch_overnight_mops_filings", return_value=[]),
            patch("my_stock_publisher.publish_my_stock_portal", return_value={"ok": False, "skipped": True}),
        ):
            res_zero_token = run_morning_brief(
                client=client,
                sheet_mgr=None,
                as_of=date(2026, 11, 2),
                post_discord=False,
                dry_run=True,
                macro_context_override=fake_macro,
                picks_bundle_override={"ai_daily_picks": [], "rebound_watchlist": [], "watchlist_master": {}},
            )
            self.assertFalse(res_zero_token["ai_called"])
            self.assertEqual(res_zero_token["active_tracked_count"], 0)
            mock_vertex.assert_not_called()
            joined_zero = "\n".join(res_zero_token["messages"])
            self.assertIn("純規則觀望模式", joined_zero)
            self.assertIn("費半指數 +2.45%", joined_zero)

        # Path B: Tracked 2330 holding (1,000 shares single lot reaching TP1 1120) -> calls AI_MODEL_HIGH!
        fake_sdk.account_statment.return_value = [
            {"trade_date": "2026-10-31", "order_no": "10", "stock_no": "2330", "action": "BUY", "filled_qty": 1000, "filled_price": 1000.0}
        ]
        fake_sdk.inventories.return_value = [
            {"stock_no": "2330", "stock_name": "台積電", "qty": 1000, "avg_cost_price": 1000.0, "current_price": 1122.0},
            {"stock_no": "0050", "stock_name": "元大台灣50", "qty": 500, "avg_cost_price": 185.0, "current_price": 192.0},
        ]

        async def _fake_vertex_call(prompt: str, **kwargs: Any) -> Any:
            self.assertIn("達標減碼紀律參考", prompt)
            self.assertNotIn("賣出 500 股", prompt)
            # AI tries to suggest a lower stop (950.0) than breakeven ratchet (~1006.0) -> Python must clamp it up!
            resp_json = json.dumps(
                {
                    "morning_battle_headline": "費半強彈助攻，2330 達標 TP1 執行賣半鎖利。",
                    "positions": [
                        {
                            "position_id": "2026-10-31_2330",
                            "stock_no": "2330",
                            "ai_action_tag": "💰 分批停利",
                            "recommended_trailing_stop": 950.0,
                            "thesis_intact": True,
                            "order_instruction": "09:00 掛盤中零股賣出 500 股鎖利，餘 500 股續抱看 TP2 1,220 元",
                            "pm_rationale": "已觸及原定 TP1 1,120 元且 ADR 大漲，順勢落袋一半。",
                        }
                    ],
                },
                ensure_ascii=False,
            )
            mock_meta = MagicMock()
            mock_meta.text = f"```json\n{resp_json}\n```"
            mock_meta.model_version = "gemini-2.5-pro-002"
            return mock_meta

        picks_with_2330 = {
            "ai_daily_picks": [
                {
                    "scan_date": "2026-10-30",
                    "rank": 1,
                    "category": "TOP_PICK",
                    "stock_id": "2330",
                    "stock_name": "台積電",
                    "target_price_1": "1,120 元",
                    "target_price_2": "1,220 元",
                    "stop_loss_price": "960 元",
                    "entry_thesis": "法說優於預期",
                    "risk_note": "跌破 45MA",
                }
            ],
            "rebound_watchlist": [],
            "watchlist_master": {},
        }

        with (
            patch("taishin_portfolio_service.ask_vertex_ai_with_meta", side_effect=_fake_vertex_call) as mock_v2,
            patch(
                "taishin_portfolio_service.load_public_picks_for_attribution",
                return_value={"ai_daily_picks": [], "rebound_watchlist": [], "watchlist_master": {}},
            ),
            patch("taishin_portfolio_service.load_public_watchlist_cache", return_value={}),
            patch("taishin_portfolio_service.load_public_deep_fundamental_context", return_value={}),
            patch("services.news_intel_service.fetch_overnight_mops_filings", return_value=[]),
            patch("my_stock_publisher.publish_my_stock_portal", return_value={"ok": False, "skipped": True}),
        ):
            res_tracked = run_morning_brief(
                client=client,
                sheet_mgr=None,
                as_of=date(2026, 11, 2),
                post_discord=False,
                dry_run=True,
                use_vertex_batch=False,
                macro_context_override=fake_macro,
                picks_bundle_override=picks_with_2330,
            )
            self.assertTrue(res_tracked["ai_called"])
            mock_v2.assert_called_once()
            mem_card = res_tracked["memory_rows"][0]
            # Clamped to breakeven floor (>= 1006.0) despite AI suggesting 950.0!
            self.assertGreaterEqual(mem_card["trailing_stop"], 1006.0)
            joined_battle = "\n".join(res_tracked["messages"])
            self.assertIn("掛盤中零股賣出 500 股鎖利", joined_battle)
            self.assertIn("0050 元大台灣50", joined_battle)

    def test_macro_risk_tone_and_dump_portfolio_context_for_skill(self) -> None:
        tone_bear, _ = classify_macro_risk_tone({"SOX": {"change_pct": -3.2}, "VIX": {"price": 27.5, "change_pct": 18.0}})
        self.assertIn("🔴", tone_bear)
        tone_bull, _ = classify_macro_risk_tone({"SOX": {"change_pct": 2.1}, "TSM": {"change_pct": 2.5}, "IXIC": {"change_pct": 1.1}, "VIX": {"price": 15.2, "change_pct": -4.0}})
        self.assertIn("🟢", tone_bull)

        mock_mgr = MagicMock()
        mock_mgr.read_records.side_effect = lambda tab: (
            [{"stock_no": "2330", "stock_name": "台積電", "order_type": "現股", "qty": 1000, "avg_cost_price": 1000.0, "total_cost": 1000000, "current_price": 1080.0, "market_value": 1080000, "unrealized_pnl": 80000, "return_pct": 8.0, "weight_pct": 100.0}]
            if tab == HOLDINGS_SHEET_NAME
            else (
                [{"position_id": "2026-10-31_2330", "stock_no": "2330", "stock_name": "台積電", "status": "OPEN", "entry_source": "AI_DAILY_TOP_PICK", "source_scan_date": "2026-10-30", "source_rank": "1", "opened_date": "2026-10-31", "initial_qty": 1000, "peak_qty": 1000, "current_qty": 1000, "avg_cost_price": 1000.0, "initial_tp1": 1120.0, "initial_tp2": 1220.0, "initial_sl": 960.0, "trailing_stop": 1006.0, "entry_thesis": "Q3創高", "invalidation_rule": "破45MA"}]
                if tab == MEMORY_SHEET_NAME
                else []
            )
        )
        with patch("taishin_portfolio_service.load_public_watchlist_cache", return_value={}):
            ctx = dump_portfolio_context(sheet_mgr=mock_mgr, refresh_live=False, include_macro=False, as_of=date(2026, 11, 2))
            ctx_default_date = dump_portfolio_context(sheet_mgr=mock_mgr, refresh_live=False, include_macro=False)
        self.assertEqual(ctx["account_summary"]["tracked_positions_count"], 1)
        self.assertEqual(ctx_default_date["account_summary"]["tracked_positions_count"], 1)
        self.assertNotIn("bank_balance", ctx["account_summary"])
        self.assertEqual(ctx["tracked_positions"][0]["initial_tp1"], 1120.0)
        self.assertEqual(ctx["tracked_positions"][0]["live_metrics"]["trim_plan"]["trim_qty"], 500)

    def test_yao_style_morning_battle_left_side_stop_reanchoring(self) -> None:
        """Verify Yao-style dual-track stop anchoring: breakdown with intact thesis allows left-side structural floor."""
        import asyncio
        from types import SimpleNamespace
        import taishin_portfolio_service as svc
        from taishin_config import normalize_ai_action_tag

        self.assertEqual(normalize_ai_action_tag("🛡️ 破線轉價值防守"), "🛡️ 破線轉價值防守")
        self.assertEqual(normalize_ai_action_tag("價值防守"), "🛡️ 破線轉價值防守")
        self.assertEqual(normalize_ai_action_tag("🔄 趁彈減碼換股"), "🔄 趁彈減碼換股")
        self.assertEqual(normalize_ai_action_tag("汰弱留強"), "🔄 趁彈減碼換股")

        active_memories = [
            {
                "position_id": "2026-10-22_3034",
                "stock_no": "3034",
                "stock_name": "聯詠",
                "status": "OPEN",
                "entry_source": "AI_DAILY_TOP_PICK",
                "source_scan_date": "2026-10-22",
                "source_rank": "1",
                "tactical_type": "🎯 短中期波段持有 (5~20日)",
                "opened_date": "2026-10-22",
                "initial_qty": 100,
                "peak_qty": 100,
                "current_qty": 100,
                "avg_cost_price": 582.82,
                "initial_tp1": 641.1,
                "initial_tp2": 692.39,
                "initial_sl": 542.63,
                "trailing_stop": 542.63,
                "entry_thesis": "2026Q2 EPS 10.4元、毛利率42.42%、單季FCF 48.11億元",
                "invalidation_rule": "存貨升至 133.10 億元，DIO 增至 66.8 天",
            }
        ]
        agg_holdings = {
            "3034": {
                "stock_no": "3034",
                "stock_name": "聯詠",
                "qty": 100,
                "avg_cost_price": 582.82,
                "current_price": 471.0,
                "return_pct": -19.19,
                "unrealized_pnl": -11182,
                "weight_pct": 1.9,
                "ma17": 561.59,
                "ma45": 549.51,
                "ma117": 526.64,
                "ma189": 524.09,
            }
        }
        tech_map = {
            "3034": {
                "close": 471.0,
                "ma17": 561.59,
                "ma45": 549.51,
                "ma117": 526.64,
                "ma189": 524.09,
                "bias_ma17_pct": -16.1,
                "bias_ma189_pct": -10.1,
                "prev_high": 480.0,
                "prev_low": 468.0,
                "atr14": 12.0,
                "vol_poc_60d": 465.0,
                "rsi_14": 24.5,
                "daily_return_pr": 68.0,
            }
        }
        deep_fund_map = {
            "3034": {
                "income": {"period": "2026Q2", "eps": 10.4, "gross_margin_pct": 42.42, "operating_margin_pct": 26.1, "gm_qoq_pp": 1.2},
                "balance": {"period": "2026Q2", "inventory_yi": 125.0, "contract_liabilities_yi": 15.2, "dio_days": "62.1", "dso_days": "45.0"},
                "cashflow": {"ocf_yi": 55.0, "fcf_yi": 48.11},
                "valuation": {"pe": "11.2", "pb": "3.4", "dividend_yield": "6.8"},
                "chip": {"foreign_5d_lots": "+850", "trust_5d_lots": "+320", "margin_chg_5d_lots": "-1200", "est_margin_maint_pct": "131.5", "chip_quadrant_tag": "🟢 法人買＋融資減"},
            }
        }

        fake_ai_json = """```json
        {
          "morning_battle_headline": "大盤殺融資564億後迎費半暴漲6.85%報復性強彈！嚴禁開盤砍殺基本面頂尖之錯殺股。",
          "positions": [
            {
              "position_id": "2026-10-22_3034",
              "stock_no": "3034",
              "ai_action_tag": "🎯 逢低加碼",
              "recommended_trailing_stop": 460.0,
              "thesis_intact": true,
              "order_instruction": "早盤開高勿追，待拉回測試475元守穩昨低時，掛盤中零股加碼50股攤平。",
              "pm_rationale": "雖跌破右側防守價，但17MA負乖離達-16.1%屬系統性錯殺，Q2 FCF 48億且存貨未惡化，權重僅1.9%具低接空間。"
            }
          ]
        }
        ```"""

        captured_prompts = []

        async def _fake_ask_vertex(prompt, **kwargs):
            captured_prompts.append(prompt)
            return SimpleNamespace(text=fake_ai_json, model_version="gemini-4-argon")

        with patch.object(svc, "ask_vertex_ai_with_meta", side_effect=_fake_ask_vertex):
            enriched, decisions, headline, model_ver = asyncio.run(
                svc.run_morning_battle_ai_review(
                    active_memories,
                    agg_holdings=agg_holdings,
                    public_cache={},
                    market_regime={"light": "🔴紅燈", "summary": "大盤融資斷頭宣洩"},
                    macro_context={"prompt_block": "費半 +6.85%"},
                    eval_date=date(2026, 11, 10),
                    tech_map=tech_map,
                    deep_fund_map=deep_fund_map,
                    fresh_top_picks_block="- 候選 #1 `2330 台積電`",
                    use_vertex_batch=False,
                )
            )

        self.assertEqual(len(captured_prompts), 1)
        sent_prompt = captured_prompts[0]
        self.assertIn("17MA乖離 -16.1%", sent_prompt)
        self.assertIn("估算融資維持率=`131.5%`", sent_prompt)
        self.assertIn("最新存貨=`125.0` 億元", sent_prompt)
        self.assertIn("rebound_resistance_target", sent_prompt)
        self.assertIn("2330 台積電", sent_prompt)

        self.assertEqual(enriched[0]["last_ai_action"], "🎯 逢低加碼")
        # Verify stop was allowed to re-anchor to 460.0 instead of being clamped back to 542.63
        self.assertEqual(enriched[0]["trailing_stop"], 460.0)
        self.assertEqual(decisions["3034"]["trailing_stop"], 460.0)

    def test_load_public_deep_fundamental_context_matches_sheet_schemas_and_na_handling(self) -> None:
        """Verify v5.9.0 load_public_deep_fundamental_context integrates FundamentalCacheManager, Phase 2, and N/A handling."""
        from types import SimpleNamespace
        import pandas as pd
        import taishin_portfolio_service as svc

        fake_tabs: dict[str, pd.DataFrame] = {
            "05_AI_Metrics_Wide": pd.DataFrame([
                {
                    "pk_key": "3034_2026Q1", "stock_id": "3034", "raw_date": "2026-03-31", "year_qtr": "2026Q1",
                    "gross_margin_pct": 39.06, "op_margin_pct": 20.10, "eps": 8.5, "ttm_eps": 35.0,
                    "dio_days": 64.0, "dso_days": 59.0, "contract_liab_亿元": 12.0, "ocf_亿元": 40.0, "fcf_亿元": 35.0,
                },
                {
                    "pk_key": "3034_2026Q2", "stock_id": "3034", "raw_date": "2026-06-30", "year_qtr": "2026Q2",
                    "gross_margin_pct": 42.42, "op_margin_pct": 22.56, "eps": 10.4, "ttm_eps": 40.0,
                    "dio_days": 66.8, "dso_days": 61.0, "contract_liab_亿元": 15.2, "ocf_亿元": 55.0, "fcf_亿元": 48.11,
                },
                {
                    "pk_key": "9999_2026Q2", "stock_id": "9999", "raw_date": "2026-06-30", "year_qtr": "2026Q2",
                    "gross_margin_pct": 30.0, "op_margin_pct": 10.0, "eps": 1.0, "ttm_eps": "",
                    "dio_days": "N/A", "dso_days": "N/A", "contract_liab_亿元": "", "ocf_亿元": "", "fcf_亿元": "",
                },
            ]),
            "02_Income_Statement": pd.DataFrame(),
            "03_Balance_Sheet": pd.DataFrame([
                {
                    "pk_key": "3034_2026Q2", "stock_id": "3034", "raw_date": "2026-06-30", "year_qtr": "2026Q2",
                    "inventory": 13310.0, "contract_liab_current": 1520000000.0,
                    "parent_equity": 60850000000.0, "capital_stock": 6085000000.0,
                },
                {
                    "pk_key": "9999_2026Q2", "stock_id": "9999", "raw_date": "2026-06-30", "year_qtr": "2026Q2",
                    "inventory": "", "contract_liab_current": "", "parent_equity": "", "capital_stock": "",
                },
            ]),
            "01_Monthly_Revenue": pd.DataFrame([
                {"pk_key": "3034_2026-09", "stock_id": "3034", "raw_date": "2026-09-30", "rev_ym": "2026-09", "revenue": 10000000000.0, "yoy_pct": 8.0},
                {"pk_key": "3034_2026-10", "stock_id": "3034", "raw_date": "2026-10-31", "rev_ym": "2026-10", "revenue": 10345000000.0, "yoy_pct": 12.8},
            ]),
            "06_Dividend_Policy": pd.DataFrame([
                {"pk_key": "3034_2025", "stock_id": "3034", "raw_date": "2026-06-01", "div_year": "2025", "cash_dividend": 32.0},
            ]),
            "07_Chip_Summary": pd.DataFrame([
                {
                    "pk_key": "3034_2026-11-11", "stock_id": "3034", "raw_date": "2026-11-11", "trade_week": "2026-W46",
                    "foreign_net_buy_5d_lots": 850.0, "trust_net_buy_5d_lots": 320.0, "three_inst_net_5d_lots": 1170.0,
                    "margin_chg_5d_lots": -120.0, "est_margin_maint_pct": 131.5, "chip_quadrant_tag": "🟢 法人買＋融資減",
                },
                {
                    "pk_key": "9999_2026-11-11", "stock_id": "9999", "raw_date": "2026-11-11", "trade_week": "2026-W46",
                    "foreign_net_buy_5d_lots": 0.0, "trust_net_buy_5d_lots": 0.0, "three_inst_net_5d_lots": 0.0,
                    "margin_chg_5d_lots": "", "est_margin_maint_pct": "", "chip_quadrant_tag": "未分類",
                },
            ]),
        }

        class _FakeCache:
            def enable_batch_mode(self) -> None:
                pass

            def _get_worksheet(self, title: str) -> str:
                return title

            def _read_stock_rows(self, ws_name: str, sid: str) -> pd.DataFrame:
                df = fake_tabs.get(ws_name, pd.DataFrame())
                if df.empty or "stock_id" not in df.columns:
                    return pd.DataFrame()
                return df.loc[df["stock_id"] == sid].copy()

        class _FakeTaxSvc:
            def load(self) -> dict[str, dict[str, str]]:
                return {"3034": {"stock_name": "聯詠", "sector_group": "半導體", "sub_industry": "驅動IC設計", "valuation_regime": "穩健價值與高息股", "peers": '["3545"]'}}

            def get_cached(self, sid: str) -> dict[str, str] | None:
                return self.load().get(sid)

        class _FakeAnalyzer:
            def __init__(self, cache: Any, reports_dir: Any = None) -> None:
                pass

            def compute_cross_sectional_pe_map(self, close_lookup: Any) -> dict[str, float]:
                return {"驅動IC設計": 14.0}

            def compute_fundamental_features(self, sid: str, **kwargs: Any) -> Any:
                return SimpleNamespace(
                    revenue_momentum={"summary_line": "QTD +10%", "qtd_line": "達成率 35%"},
                    margin_trends={"summary_line": "毛利率連兩季擴張"},
                    forward_valuation={
                        "summary_line": "Forward PE 11.8x (折價)",
                        "implied_core_forward_eps": 40.0,
                        "implied_forward_pe": 11.78,
                        "sector_benchmark_pe": 14.0,
                        "sector_pe_ratio": 0.84,
                    },
                    paid_in_capital_twd=6085000000.0,
                    safe_weighted_shares=608500000.0,
                )

            def _fetch_yahoo_stock_rss(self, sid: str) -> list[dict[str, Any]]:
                return []

        import fundamental_analyzer as fa_mod
        import fundamental_cache as fc_mod
        import taxonomy_service as ts_mod

        with (
            patch.object(fc_mod, "FundamentalCacheManager", return_value=_FakeCache()),
            patch.object(fa_mod, "FundamentalAnalyzer", _FakeAnalyzer),
            patch.object(ts_mod, "TaxonomyService", _FakeTaxSvc),
            patch("quant.fundamental_cache.FundamentalCacheManager", return_value=_FakeCache()),
            patch("quant.fundamental_analyzer.FundamentalAnalyzer", _FakeAnalyzer),
            patch("quant.taxonomy_service.TaxonomyService", _FakeTaxSvc),
            patch("services.news_intel_service.get_stock_intel", side_effect=RuntimeError("skip_net_in_test")),
        ):
            deep = svc.load_public_deep_fundamental_context(
                {"3034", "9999"},
                tech_map={"3034": {"close": 471.0}},
            )

        d3034 = deep["3034"]
        self.assertEqual(d3034["income"]["period"], "2026Q2")
        self.assertEqual(d3034["income"]["eps"], 10.4)
        self.assertEqual(d3034["income"]["gm_qoq_pp"], 3.36)
        self.assertEqual(d3034["balance"]["inventory_yi"], 133.1)
        self.assertEqual(d3034["balance"]["contract_liabilities_yi"], 15.2)
        self.assertEqual(d3034["cashflow"]["ocf_yi"], 55.0)
        self.assertEqual(d3034["cashflow"]["fcf_yi"], 48.11)
        self.assertEqual(d3034["revenue"]["rev_ym"], "2026-10")
        self.assertEqual(d3034["revenue"]["mom_pct"], 3.45)
        self.assertEqual(d3034["revenue"]["yoy_pct"], 12.8)
        self.assertEqual(d3034["valuation"]["pe"], f"{471.0 / 40.0:.2f}")
        self.assertEqual(d3034["valuation"]["pb"], "4.71")
        self.assertEqual(d3034["valuation"]["dividend_yield"], f"{32.0 / 471.0 * 100.0:.2f}")
        self.assertEqual(d3034["chip"]["foreign_5d_lots"], "+850.0")
        self.assertEqual(d3034["chip"]["trust_5d_lots"], "+320.0")
        self.assertEqual(d3034["chip"]["three_inst_5d_lots"], "+1170.0")
        self.assertEqual(d3034["chip"]["est_margin_maint_pct"], "131.5%")
        self.assertEqual(d3034["phase2_features"]["implied_forward_eps"], 40.0)

        # Missing values must degrade to N/A rather than misleading 0.0
        d9999 = deep["9999"]
        self.assertEqual(d9999["balance"]["inventory_yi"], "N/A")
        self.assertEqual(d9999["balance"]["contract_liabilities_yi"], "N/A")
        self.assertEqual(d9999["cashflow"]["ocf_yi"], "N/A")
        self.assertEqual(d9999["cashflow"]["fcf_yi"], "N/A")
        self.assertEqual(d9999["chip"]["margin_chg_5d_lots"], "N/A")
        self.assertEqual(d9999["chip"]["est_margin_maint_pct"], "N/A")

    def test_fetch_macro_news_headlines_delegates_to_news_intel_service(self) -> None:
        from datetime import datetime, timezone
        from macro_context import fetch_macro_news_headlines
        from services.news_intel_service import MacroIntelCard

        fake_card = MacroIntelCard(
            as_of="2026-11-16T10:00:00+08:00",
            mode="ai",
            core_drivers=["費半勁揚2% 輝達領漲 [11-16｜鉅亨網美股]"],
            raw_articles=[
                {"title": "費半勁揚2% 輝達領漲", "source": "鉅亨網美股", "pub_date": "2026-11-16 09:00"},
                {"title": "台積電ADR創高", "source": "鉅亨網國際", "pub_date": "2026-11-16 08:30"},
            ],
        )
        with patch("services.news_intel_service.get_macro_intel", return_value=fake_card):
            headlines = fetch_macro_news_headlines(
                max_items=2,
                now_utc=datetime(2026, 11, 16, 2, 0, tzinfo=timezone.utc),
            )
        self.assertEqual([h["source"] for h in headlines], ["鉅亨網美股", "鉅亨網國際"])

    def test_build_fresh_top_picks_block_filters_ai_selected_rebound_and_sorts_by_weight_and_grade(self) -> None:
        picks_bundle = {
            "ai_daily_picks": [],
            "rebound_watchlist": [
                # 量化反彈空間高但被 AI 剔除（無 Audit_Grade、無 Allocation_Weight_Pct）
                {
                    "scan_date": "2026-11-18",
                    "stock_id": "3311",
                    "stock_name": "閎暉",
                    "close_price": 38.25,
                    "support_ma": "189MA",
                    "support_price": 35.3,
                    "TP1_Target_Or_POC": 37.5,
                    "potential_return_pct": 10.57,
                    "Ideal_Buy_Or_Ref": "35.50~35.85",
                    "Hard_Stop_Loss": 31.95,
                    "Audit_Grade": "",
                    "Allocation_Weight_Pct": "",
                },
                # 明確被拒絕的評級也必須排除
                {
                    "scan_date": "2026-11-18",
                    "stock_id": "8050",
                    "stock_name": "廣積",
                    "close_price": 72.0,
                    "support_ma": "189MA",
                    "support_price": 70.0,
                    "TP1_Target_Or_POC": 80.0,
                    "potential_return_pct": 15.0,
                    "Audit_Grade": "REJECT",
                    "Allocation_Weight_Pct": 0,
                },
                # 通過 AI 戰略布局：和碩（權重 25%、A_TIER_GROWTH）
                {
                    "scan_date": "2026-11-18",
                    "stock_id": "4938",
                    "stock_name": "和碩",
                    "close_price": 85.4,
                    "support_ma": "189MA",
                    "support_price": 84.04,
                    "TP1_Target_Or_POC": 90.1,
                    "potential_return_pct": 12.94,
                    "Ideal_Buy_Or_Ref": "預估均價 83.02（權重 25.0%）",
                    "Hard_Stop_Loss": 78.6,
                    "Audit_Grade": "A_TIER_GROWTH",
                    "Allocation_Weight_Pct": 25.0,
                },
                # 通過 AI 戰略布局：日月光投控（權重 35%、S_TIER_CORE）
                {
                    "scan_date": "2026-11-18",
                    "stock_id": "3711",
                    "stock_name": "日月光投控",
                    "close_price": 548,
                    "support_ma": "189MA",
                    "support_price": 547.95,
                    "TP1_Target_Or_POC": 603,
                    "potential_return_pct": 10.54,
                    "Ideal_Buy_Or_Ref": "預估均價 529.25（權重 35.0%）",
                    "Hard_Stop_Loss": 492,
                    "Audit_Grade": "S_TIER_CORE",
                    "Allocation_Weight_Pct": 35.0,
                },
                # 通過 AI 戰略布局：達發（權重 40%、S_TIER_CORE，應排第 1）
                {
                    "scan_date": "2026-11-18",
                    "stock_id": "6526",
                    "stock_name": "達發",
                    "close_price": 620,
                    "support_ma": "117MA",
                    "support_price": 612,
                    "TP1_Target_Or_POC": 680,
                    "potential_return_pct": 9.68,
                    "Ideal_Buy_Or_Ref": "預估均價 605.00（權重 40.0%）",
                    "Hard_Stop_Loss": 570,
                    "Audit_Grade": "S_TIER_CORE",
                    "Allocation_Weight_Pct": 40.0,
                },
            ],
        }
        block = build_fresh_top_picks_block(picks_bundle, max_picks=3)
        self.assertNotIn("3311 閎暉", block)
        self.assertNotIn("8050 廣積", block)
        self.assertIn("6526 達發", block)
        self.assertIn("3711 日月光投控", block)
        self.assertIn("4938 和碩", block)
        # 順序須依 Allocation_Weight_Pct / Audit_Grade 降冪：6526 (40%) > 3711 (35%) > 4938 (25%)
        self.assertLess(block.index("6526 達發"), block.index("3711 日月光投控"))
        self.assertLess(block.index("3711 日月光投控"), block.index("4938 和碩"))

    def test_build_fresh_top_picks_block_skips_rebound_when_no_ai_selected_picks(self) -> None:
        picks_bundle = {
            "ai_daily_picks": [],
            "rebound_watchlist": [
                {
                    "scan_date": "2026-11-18",
                    "stock_id": "3311",
                    "stock_name": "閎暉",
                    "close_price": 38.25,
                    "support_ma": "189MA",
                    "support_price": 35.3,
                    "TP1_Target_Or_POC": 37.5,
                    "potential_return_pct": 10.57,
                    "Audit_Grade": "",
                    "Allocation_Weight_Pct": "",
                }
            ],
        }
        block = build_fresh_top_picks_block(picks_bundle, max_picks=3)
        self.assertNotIn("3311 閎暉", block)
        self.assertIn("無通過 AI 戰略布局之嚴選標的", block)

    # ----------------------------------------------------------------------- #
    # 10. SASD v6.2.3: Continuous Memory Closed Loop (3-Tier, Wave Buy Log, Rolling Battle Log, 5d Trajectory)
    # ----------------------------------------------------------------------- #
    def test_v623_continuous_memory_3tier_inheritance_wave_buy_log_and_rolling_battle_log(self) -> None:
        import asyncio
        from types import SimpleNamespace
        import taishin_portfolio_service as svc

        # Ensure schema has the 6 new v6.2.3 columns at the tail
        mem_cols = TAISHIN_SHEET_SCHEMAS[MEMORY_SHEET_NAME]
        for col in (
            "Allocation_Weight_Pct",
            "Tier1_Entry_Plan",
            "Tier2_Entry_Plan",
            "Tier3_Entry_Plan",
            "wave_buy_log",
            "recent_battle_log",
        ):
            self.assertIn(col, mem_cols)

        picks_bundle = {
            "ai_daily_picks": [
                {
                    "scan_date": "2026-11-17",
                    "rank": 1,
                    "category": "TOP_PICK",
                    "stock_id": "2330",
                    "stock_name": "台積電",
                    "close_at_pick": 790.0,
                    "tactical_type": "🎯 短中期波段 (5~20日)",
                    "target_price_1": "850 元",
                    "target_price_2": "900 元",
                    "stop_loss_price": "733 元",
                    "entry_thesis": "CoWoS 產能翻倍＋法人連買",
                    "risk_note": "跌破 117MA 退場",
                    "Allocation_Weight_Pct": "30%",
                    "Tier1_Entry_Plan": "785~790 元（試單 30%）",
                    "Tier2_Entry_Plan": "755~765 元（回測 45MA 加碼 40%）",
                    "Tier3_Entry_Plan": "740~750 元（117MA 價值重錘 30%）",
                }
            ],
            "rebound_watchlist": [],
            "watchlist_master": {},
        }

        # User buys 20 shares and 30 shares on the SAME day (2026-11-18) -> must merge into 1 batch (50 shares @ 788.0)
        statements_1118 = [
            {"trade_date": "2026-11-18", "order_no": "A1", "stock_no": "2330", "action": "BUY", "filled_qty": 20, "filled_price": 785.0},
            {"trade_date": "2026-11-18", "order_no": "A2", "stock_no": "2330", "action": "BUY", "filled_qty": 30, "filled_price": 790.0},
        ]
        tech_map = {
            "2330": {
                "close": 754.0,
                "ma5": 775.0,
                "ma17": 780.0,
                "ma45": 768.0,
                "ma117": 748.0,
                "ma189": 720.0,
                "recent_bars_by_date": {
                    "2026-11-18": {
                        "close": 788.0,
                        "pct_chg": 0.51,
                        "ma5": 786.0,
                        "ma17": 782.0,
                        "ma45": 770.0,
                        "ma117": 747.0,
                        "ma189": 719.0,
                    },
                    "2026-11-19": {
                        "close": 754.0,
                        "pct_chg": -4.31,
                        "ma5": 775.0,
                        "ma17": 780.0,
                        "ma45": 768.0,
                        "ma117": 748.0,
                        "ma189": 720.0,
                    },
                },
            }
        }
        raw_inv_1118 = [
            {"stock_no": "2330", "stock_name": "台積電", "qty": 50, "avg_cost_price": 788.0, "current_price": 788.0}
        ]
        holdings_1118 = build_portfolio_holdings_rows(
            raw_inv_1118,
            statement_records=statements_1118,
            tech_map=tech_map,
            public_cache={},
            snapshot_date=date(2026, 11, 18),
        )

        # Step 1: 2026-11-18 22:45 sync-memory creates card with 3-tier plans, 1 merged batch, and [11-18 建倉] + [11-18 盤後事實]
        with patch.object(
            svc,
            "_load_daily_chip_map_for_stock",
            return_value={
                "2026-11-18": {"foreign_net_lots": 320.0, "trust_net_lots": 85.0, "margin_chg_lots": -45.0},
                "2026-11-19": {"foreign_net_lots": 159.0, "trust_net_lots": 59.0, "margin_chg_lots": -42.0},
            },
        ):
            mem_1118, _, _ = reconcile_position_memory(
                existing_memory_rows=[],
                holdings_rows=holdings_1118,
                statement_records=statements_1118,
                settlement_records=[],
                picks_bundle=picks_bundle,
                tech_map=tech_map,
                as_of=date(2026, 11, 18),
                is_pre_market=False,
            )

        card = mem_1118[0]
        self.assertEqual(card["Allocation_Weight_Pct"], "30%")
        self.assertEqual(card["Tier1_Entry_Plan"], "785~790 元（試單 30%）")
        self.assertEqual(card["Tier2_Entry_Plan"], "755~765 元（回測 45MA 加碼 40%）")
        self.assertEqual(card["Tier3_Entry_Plan"], "740~750 元（117MA 價值重錘 30%）")
        self.assertEqual(card["wave_buy_log"], "已買 1 批：第1批(2026-11-18) 買 50 股 @ 788.0 元")
        self.assertIn("[2026-11-18 建倉]", card["recent_battle_log"])
        self.assertIn("[2026-11-18 盤後事實] 建倉買進 50股@788.00", card["recent_battle_log"])
        self.assertIn("外資+320張、投信+85張、融資-45張", card["recent_battle_log"])

        # Step 2: 2026-11-19 08:15 morning-brief runs pre-market (does NOT write 11-19 盤後事實 yet) and AI writes [2026-11-19 盤前晨報]
        mem_1119_am, _, _ = reconcile_position_memory(
            existing_memory_rows=mem_1118,
            holdings_rows=holdings_1118,
            statement_records=statements_1118,
            settlement_records=[],
            picks_bundle=picks_bundle,
            tech_map=tech_map,
            as_of=date(2026, 11, 19),
            is_pre_market=True,
        )
        self.assertNotIn("[2026-11-19 盤後事實]", mem_1119_am[0]["recent_battle_log"])

        captured_prompts: list[str] = []
        fake_ai_1119 = """```json
        {
          "morning_battle_headline": "美股回檔測試支撐，2330 僅持有第1批試單，靜待第2批 755~765 區間承接。",
          "positions": [
            {
              "position_id": "2026-11-18_2330",
              "stock_no": "2330",
              "ai_action_tag": "🟢 順勢續抱",
              "recommended_trailing_stop": 733.0,
              "thesis_intact": true,
              "order_instruction": "第1批 50 股續抱，若盤中回測 755~765 元且量縮守穩可評估第2批低接。",
              "pm_rationale": "昨日建倉第1批試單，法人續買融資減，保留第2/3批子彈於 Tier2 區間待命。"
            }
          ]
        }
        ```"""

        async def _fake_vertex_1119(prompt: str, **kwargs: Any) -> Any:
            captured_prompts.append(prompt)
            return SimpleNamespace(text=fake_ai_1119, model_version="gemini-2.5-pro")

        deep_fund_map = {
            "2330": {
                "strategic_tech_pkg": {
                    "daily_table_markdown": "| 2026-11-18 | 788.0 (+0.5%) | 35,000 | +320 | +85 | -45 |",
                    "lower_poc_1": "760.0 元",
                    "lower_poc_2": "745.0 元",
                    "vol_support_str": "2026-11-05 爆量紅K低點 748.0 元",
                    "trust_vwap_60d": "772.5",
                    "foreign_vwap_60d": "765.0",
                    "rs_vs_twii_20d_pct": "+3.2%",
                    "beta_60d": 1.15,
                    "ma_deduction_line": "17MA扣抵 760 / 45MA扣抵 740",
                }
            }
        }

        with patch.object(svc, "ask_vertex_ai_with_meta", side_effect=_fake_vertex_1119):
            enriched_1119, _, _, _ = asyncio.run(
                svc.run_morning_battle_ai_review(
                    mem_1119_am,
                    agg_holdings={"2330": {"stock_no": "2330", "stock_name": "台積電", "qty": 50, "avg_cost_price": 788.0, "current_price": 788.0, "return_pct": 0.0, "unrealized_pnl": 0, "weight_pct": 15.0}},
                    public_cache={},
                    market_regime={"light": "🟡黃燈", "summary": "震盪整理", "daily_trend_block_5d": "### 📊 台股大盤與市場融資近 5 日逐日軌跡\n| 2026-11-18 | 22,500 |"},
                    macro_context={"prompt_block": "- 近 3~5 日國際關鍵指標連續軌跡：\n  * 費半指數(SOX): 11-16 5000 (+1.0%) ➔ 11-17 4920 (-1.6%)"},
                    eval_date=date(2026, 11, 19),
                    tech_map=tech_map,
                    deep_fund_map=deep_fund_map,
                    picks_bundle=picks_bundle,
                    use_vertex_batch=False,
                )
            )

        prompt_1119 = captured_prompts[0]
        self.assertIn("台股大盤與市場融資近 5 日逐日軌跡", prompt_1119)
        self.assertIn("近 3~5 日國際關鍵指標連續軌跡", prompt_1119)
        self.assertIn("755~765 元（回測 45MA 加碼 40%）", prompt_1119)
        self.assertIn("近 5 日滾動戰略日記 (`recent_battle_log`", prompt_1119)
        self.assertIn("最新下檔大量支撐定位器", prompt_1119)
        self.assertIn("近 5 個交易日「價、量、五線歷史均線", prompt_1119)
        self.assertIn("[2026-11-19 盤前晨報] 🟢 順勢續抱", enriched_1119[0]["recent_battle_log"])

        # Step 3: 2026-11-19 22:45 sync-memory (no trade on 11-19) appends [2026-11-19 盤後事實] while keeping [2026-11-19 盤前晨報]!
        raw_inv_1119 = [
            {"stock_no": "2330", "stock_name": "台積電", "qty": 50, "avg_cost_price": 788.0, "current_price": 754.0}
        ]
        holdings_1119 = build_portfolio_holdings_rows(
            raw_inv_1119,
            statement_records=statements_1118,
            tech_map=tech_map,
            public_cache={},
            snapshot_date=date(2026, 11, 19),
        )
        with patch.object(
            svc,
            "_load_daily_chip_map_for_stock",
            return_value={
                "2026-11-18": {"foreign_net_lots": 320.0, "trust_net_lots": 85.0, "margin_chg_lots": -45.0},
                "2026-11-19": {"foreign_net_lots": 159.0, "trust_net_lots": 59.0, "margin_chg_lots": -42.0},
            },
        ):
            mem_1119_pm, _, _ = reconcile_position_memory(
                existing_memory_rows=enriched_1119,
                holdings_rows=holdings_1119,
                statement_records=statements_1118,
                settlement_records=[],
                picks_bundle=picks_bundle,
                tech_map=tech_map,
                as_of=date(2026, 11, 19),
                is_pre_market=False,
            )

        log_1119_pm = mem_1119_pm[0]["recent_battle_log"]
        self.assertIn("[2026-11-18 建倉]", log_1119_pm)
        self.assertIn("[2026-11-18 盤後事實]", log_1119_pm)
        self.assertIn("[2026-11-19 盤前晨報]", log_1119_pm)
        self.assertIn("[2026-11-19 盤後事實] 無買賣操作（續抱50股/均價788.00）｜收754.00(-4.31%)", log_1119_pm)
        self.assertIn("外資+159張、投信+59張、融資-42張", log_1119_pm)
        # Verify chronological ordering: 盤前晨報 comes before 盤後事實 on the same date
        self.assertLess(log_1119_pm.index("[2026-11-19 盤前晨報]"), log_1119_pm.index("[2026-11-19 盤後事實]"))

        # Step 4: Verify seamless backfill on an already-OPEN pre-v6.2.3 memory card without mutating locked TP1/TP2/SL
        legacy_open_card = [
            {
                "position_id": "2026-11-18_2330",
                "stock_no": "2330",
                "stock_name": "台積電",
                "status": "OPEN",
                "entry_source": "AI_DAILY_TOP_PICK",
                "source_scan_date": "2026-11-17",
                "source_rank": "1",
                "tactical_type": "波段",
                "opened_date": "2026-11-18",
                "initial_qty": 50,
                "peak_qty": 50,
                "current_qty": 50,
                "avg_cost_price": 788.0,
                "initial_tp1": 850.0,
                "initial_tp2": 900.0,
                "initial_sl": 733.0,
                "trailing_stop": 733.0,
                "entry_thesis": "CoWoS 產能翻倍",
                "invalidation_rule": "跌破 117MA",
                "last_eval_date": "2026-11-19",
                "last_ai_action": "🟢 順勢續抱",
                "last_ai_summary": "第1批續抱觀察 117MA",
            }
        ]
        with patch.object(
            svc,
            "_load_daily_chip_map_for_stock",
            return_value={
                "2026-11-18": {"foreign_net_lots": 320.0, "trust_net_lots": 85.0, "margin_chg_lots": -45.0},
                "2026-11-19": {"foreign_net_lots": 159.0, "trust_net_lots": 59.0, "margin_chg_lots": -42.0},
            },
        ):
            backfilled_mem, _, _ = reconcile_position_memory(
                existing_memory_rows=legacy_open_card,
                holdings_rows=holdings_1119,
                statement_records=statements_1118,
                settlement_records=[],
                picks_bundle=picks_bundle,
                tech_map=tech_map,
                as_of=date(2026, 11, 19),
                is_pre_market=False,
            )
        bf_card = backfilled_mem[0]
        self.assertEqual(bf_card["initial_tp1"], 850.0)
        self.assertEqual(bf_card["initial_tp2"], 900.0)
        self.assertEqual(bf_card["initial_sl"], 733.0)
        self.assertEqual(bf_card["Tier2_Entry_Plan"], "755~765 元（回測 45MA 加碼 40%）")
        self.assertEqual(bf_card["wave_buy_log"], "已買 1 批：第1批(2026-11-18) 買 50 股 @ 788.0 元")
        self.assertIn("[2026-11-19 盤前晨報] 🟢 順勢續抱", bf_card["recent_battle_log"])
        self.assertIn("[2026-11-19 盤後事實]", bf_card["recent_battle_log"])

    def test_v623_reselection_annotation_and_macro_3d_trajectory(self) -> None:
        from macro_context import fetch_yahoo_quote_snapshot
        from taishin_portfolio_service import find_latest_pick_reselection

        picks_bundle = {
            "ai_daily_picks": [
                {
                    "scan_date": "2026-11-22",
                    "rank": 1,
                    "category": "TOP_PICK",
                    "stock_id": "2330",
                    "stock_name": "台積電",
                    "close_at_pick": 755.0,
                    "target_price_1": "860 元",
                    "stop_loss_price": "730 元",
                    "entry_thesis": "回測 117MA 下影線收腳",
                    "Tier1_Entry_Plan": "750~755 元",
                    "Tier2_Entry_Plan": "735~740 元",
                }
            ],
            "rebound_watchlist": [],
            "watchlist_master": {},
        }
        resel = find_latest_pick_reselection("2330", "2026-11-18", picks_bundle, source_scan_date="2026-11-17")
        self.assertIsNotNone(resel)
        assert resel is not None
        self.assertEqual(resel["scan_date"], "2026-11-22")
        self.assertIn("750~755 元", resel["tier1_plan"])

        block = build_fresh_top_picks_block(picks_bundle, max_picks=3, tracked_stock_ids={"2330"})
        self.assertIn("📌【已在您的波段庫存中", block)

        # Verify macro_context 3~5 day trajectory extraction
        fake_yahoo_json = {
            "chart": {
                "result": [
                    {
                        "meta": {"regularMarketPrice": 4800.0, "chartPreviousClose": 5000.0},
                        "timestamp": [1731888000, 1731974400, 1732060800, 1732147200],
                        "indicators": {"quote": [{"close": [5200.0, 5100.0, 5000.0, 4800.0]}]},
                    }
                ]
            }
        }
        fake_resp = MagicMock()
        fake_resp.json.return_value = fake_yahoo_json
        fake_session = MagicMock()
        fake_session.get.return_value = fake_resp

        snap = fetch_yahoo_quote_snapshot("^SOX", session=fake_session)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(len(snap["recent_3d"]), 3)
        self.assertIn("➔", snap["trend_3d_str"])

    # ----------------------------------------------------------------------- #
    # 11. SASD v6.3.1: Data-Layer Bug Fixes, High-Sell/Low-Buy & Two-Stage Strategic Brief
    # ----------------------------------------------------------------------- #
    def test_v631_macro_vix_collapse_rebound_not_mislabeled_bearish(self) -> None:
        tone, note = classify_macro_risk_tone(
            {
                "SOX": {"change_pct": 14.03},
                "TSM": {"change_pct": 14.08},
                "IXIC": {"change_pct": 6.51},
                "VIX": {"price": 26.62, "change_pct": -25.83},
            }
        )
        self.assertIn("🟢", tone)
        self.assertIn("恐慌急退強彈", tone)
        self.assertNotIn("逆風警戒", tone)
        self.assertIn("切忌" if "切忌" in note else "嚴禁", note)

    def test_v631_wave_realized_log_net_breakeven_and_reloaded_after_trim_lifecycle(self) -> None:
        from taishin_portfolio_service import compute_holding_waves_from_statements

        stmts = [
            {"trade_date": "2026-11-19", "order_no": "1", "stock_no": "6526", "action": "BUY", "filled_qty": 50, "filled_price": 650.0},
            {"trade_date": "2026-11-24", "order_no": "2", "stock_no": "6526", "action": "SELL", "filled_qty": 25, "filled_price": 712.0},
            {"trade_date": "2026-11-26", "order_no": "3", "stock_no": "6526", "action": "BUY", "filled_qty": 25, "filled_price": 650.0},
        ]
        waves = compute_holding_waves_from_statements(stmts)
        w = waves["6526"]
        self.assertEqual(w["wave_trim_count"], 1)
        self.assertGreater(w["wave_realized_pnl"], 1300)
        self.assertLess(w["wave_net_breakeven_price"], 630.0)
        self.assertIn("本波段已減碼 1 批", w["wave_realized_log"])

        # State machine: TP1_PARTIAL_TAKEN (25 shares) -> reload to 50 shares -> RELOADED_AFTER_TRIM
        existing_mem = [
            {
                "position_id": "2026-11-19_6526",
                "stock_no": "6526",
                "stock_name": "達發",
                "status": "TP1_PARTIAL_TAKEN",
                "entry_source": "AI_DAILY_TOP_PICK",
                "source_scan_date": "2026-11-18",
                "source_rank": "1",
                "opened_date": "2026-11-19",
                "initial_qty": 50,
                "peak_qty": 50,
                "current_qty": 25,
                "avg_cost_price": 650.0,
                "initial_tp1": 712.0,
                "initial_tp2": 760.0,
                "initial_sl": 590.0,
                "trailing_stop": 654.0,
            }
        ]
        holdings_reloaded = build_portfolio_holdings_rows(
            [{"stock_no": "6526", "stock_name": "達發", "qty": 50, "avg_cost_price": 650.0, "current_price": 655.0}],
            statement_records=stmts,
            tech_map={"6526": {"close": 655.0, "ma17": 660.0, "ma45": 680.0, "ma117": 640.0, "ma189": 620.0}},
            public_cache={},
            snapshot_date=date(2026, 11, 26),
        )
        mem_out, _, evs = reconcile_position_memory(
            existing_memory_rows=existing_mem,
            holdings_rows=holdings_reloaded,
            statement_records=stmts,
            settlement_records=[],
            picks_bundle={"ai_daily_picks": [], "rebound_watchlist": [], "watchlist_master": {}},
            as_of=date(2026, 11, 26),
        )
        self.assertEqual(mem_out[0]["status"], "RELOADED_AFTER_TRIM")
        self.assertTrue(any(e["type"] == "RELOADED_AFTER_TRIM" for e in evs))

    def test_v631_two_stage_morning_strategy_and_structured_extract_pipeline(self) -> None:
        import asyncio
        from types import SimpleNamespace
        import taishin_portfolio_service as svc

        # Verify Taiwan ±10% tick-rounded price limits
        up_px, dn_px = svc.compute_tw_daily_price_limits(607.0, "6526")
        self.assertEqual(up_px, 667.0)
        self.assertEqual(dn_px, 547.0)

        active_memories = [
            {
                "position_id": "2026-11-19_6526",
                "stock_no": "6526",
                "stock_name": "達發",
                "status": "OPEN",
                "entry_source": "AI_DAILY_TOP_PICK",
                "source_scan_date": "2026-11-18",
                "source_rank": "1",
                "tactical_type": "波段",
                "opened_date": "2026-11-19",
                "initial_qty": 50,
                "peak_qty": 50,
                "current_qty": 50,
                "avg_cost_price": 650.92,
                "initial_tp1": 712.0,
                "initial_tp2": 760.0,
                "initial_sl": 590.0,
                "trailing_stop": 590.0,
                "entry_thesis": "10月營收創高",
                "invalidation_rule": "破590停損",
            }
        ]
        agg_holdings = {
            "6526": {
                "stock_no": "6526",
                "stock_name": "達發",
                "qty": 50,
                "avg_cost_price": 650.92,
                "current_price": 607.0,
                "return_pct": -6.75,
                "unrealized_pnl": -2196,
                "weight_pct": 1.4,
            }
        }

        calls: list[dict[str, Any]] = []
        stage1_md = (
            "## 🧭 今日大盤與國際氣候作戰總綱\n隔夜費半大漲且VIX急挫，今日早盤防追高。\n\n"
            "## 🎯 逐檔持股深度戰略與盤中多情境劇本\n### 6526 達發\n漲停價 667 元正好貼近均線反壓。\n\n"
            "## 📋 決策錨點總表\n**今日晨會總評**：費半強彈不追高。\n"
            "### 2026-11-19_6526 | 6526 達發\n- **最終行動標籤**：🛡️ 破線轉價值防守\n- **最終防守底線**：590.0\n"
        )
        stage2_json = json.dumps(
            {
                "morning_battle_headline": "費半強彈且VIX急挫，今日早盤嚴禁追高，逢拉回檢視支撐與換股效率。",
                "positions": [
                    {
                        "position_id": "2026-11-19_6526",
                        "stock_no": "6526",
                        "ai_action_tag": "🛡️ 破線轉價值防守",
                        "recommended_trailing_stop": 590.0,
                        "thesis_intact": True,
                        "order_instruction": "早盤勿追高，觀察漲停 667 元反壓與法說會反應，守 590 元。",
                        "intraday_playbook": {
                            "bull_scenario": "若跳空直攻 667 元漲停鎖死則續抱；若開板爆量逾 2,600 張留長上影則先減碼鎖利。",
                            "pullback_scenario": "若遇壓拉回 595~605 元量縮止穩且外資轉買，可評估第 2 批低接。",
                            "next_day_watch": "檢視今日法說會展望與外資是否由賣轉買。",
                        },
                        "capital_efficiency_verdict": "續抱觀察法說會，暫優於換股至 2006 東和鋼鐵。",
                        "tp_upgrade_proposal": "",
                        "next_day_memory_digest": "續守590防線，盤後必驗今日法說展望及667反壓量價與外資是否轉買。",
                        "pm_rationale": "昨鎖漲停收復590防線，輕倉續守觀察法說與外資動向。",
                    }
                ],
            },
            ensure_ascii=False,
        )

        async def _fake_two_stage(prompt: str, **kwargs: Any) -> Any:
            calls.append({"prompt": prompt, "kwargs": kwargs})
            if len(calls) == 1:
                return SimpleNamespace(text=stage1_md, model_version="gemini-4-neon")
            return SimpleNamespace(text=stage2_json, model_version="gemini-3.8-flash")

        strat_out: dict[str, Any] = {}
        with (
            patch.dict("os.environ", {"GEMINI_API_KEY": ""}, clear=False),
            patch.object(svc, "ask_vertex_ai_with_meta", side_effect=_fake_two_stage),
        ):
            enriched, decisions, headline, model_ver = asyncio.run(
                svc.run_morning_battle_ai_review(
                    active_memories,
                    agg_holdings=agg_holdings,
                    public_cache={},
                    market_regime={"light": "🔴紅燈", "summary": "大盤紅燈"},
                    macro_context={"prompt_block": "費半 +14%"},
                    eval_date=date(2026, 11, 24),
                    tech_map={},  # Missing tech_map -> must trigger tech_missing warning!
                    strategy_out=strat_out,
                    use_vertex_batch=False,
                )
            )

        self.assertEqual(len(calls), 2)
        # Stage 1 checks
        self.assertEqual(calls[0]["kwargs"]["task_type"], "MORNING_BRIEF_STRATEGY")
        self.assertTrue(str(calls[0]["kwargs"]["custom_id"]).endswith("_S1"))
        self.assertIn("今日漲停 `667.0` / 跌停 `547.0`", calls[0]["prompt"])
        self.assertIn("技術面日線快取缺失", calls[0]["prompt"])
        self.assertIn("今日關鍵價位階梯", calls[0]["prompt"])
        # Stage 2 checks
        self.assertEqual(calls[1]["kwargs"]["task_type"], "MORNING_BRIEF_EXTRACT")
        self.assertTrue(str(calls[1]["kwargs"]["custom_id"]).endswith("_S2"))
        self.assertEqual(calls[1]["kwargs"]["temperature"], 0.0)
        self.assertIsNotNone(calls[1]["kwargs"]["response_schema"])
        # Outputs
        self.assertEqual(strat_out["markdown"], stage1_md.strip())
        self.assertEqual(strat_out["stage2_model"], "gemini-3.8-flash")
        self.assertEqual(model_ver, "gemini-4-neon")
        self.assertIn("續守590防線，盤後必驗今日法說展望", enriched[0]["recent_battle_log"])
        self.assertEqual(
            decisions["6526"]["intraday_playbook"]["bull_scenario"],
            "若跳空直攻 667 元漲停鎖死則續抱；若開板爆量逾 2,600 張留長上影則先減碼鎖利。",
        )
        self.assertIn("2006 東和鋼鐵", decisions["6526"]["capital_efficiency_verdict"])
        # Verify anti-hallucination capital structure summary when cash is unavailable
        self.assertIn("帳戶真實資金與股票部位結構", calls[0]["prompt"])
        self.assertIn("絕非閒置現金", calls[0]["prompt"])

    def test_v631_fetch_available_cash_safe_and_capital_summary_injection(self) -> None:
        # Case 1: SDK returns bank_balance cleanly
        fake_sdk_ok = MagicMock()
        fake_sdk_ok.login.return_value = [{"account": "9876543"}]
        fake_sdk_ok.bank_balance.return_value = [{"available_balance": "350000"}]
        creds = TaishinCredentials("A123456789", "pw", "certs/taishin_cert.pfx", "cert_pw", "9876543")
        client_ok = TaishinClient(sdk=fake_sdk_ok, credentials=creds)
        res_ok = client_ok.fetch_available_cash_safe()
        self.assertEqual(res_ok["cash_twd"], 350000)
        self.assertEqual(res_ok["source"], "SDK_BANK_BALANCE")

        # Case 2: SDK raises OA0022 -> gracefully falls back to env TAISHIN_AVAILABLE_CASH_TWD without raising!
        fake_sdk_err = MagicMock()
        fake_sdk_err.login.return_value = [{"account": "9876543"}]
        fake_sdk_err.bank_balance.side_effect = RuntimeError("OA0022: 查詢作業錯誤")
        fake_sdk_err.skbank_balance.side_effect = RuntimeError("OA0022: 查詢作業錯誤")
        fake_sdk_err.bank_remain.side_effect = RuntimeError("OA0022: 查詢作業錯誤")
        client_err = TaishinClient(sdk=fake_sdk_err, credentials=creds)
        with patch.dict(os.environ, {"TAISHIN_AVAILABLE_CASH_TWD": "280,000"}):
            res_env = client_err.fetch_available_cash_safe()
        self.assertEqual(res_env["cash_twd"], 280000)
        self.assertEqual(res_env["source"], "ENV_MANUAL")

        with patch.dict(os.environ, {"TAISHIN_AVAILABLE_CASH_TWD": ""}):
            res_none = client_err.fetch_available_cash_safe()
        self.assertIsNone(res_none["cash_twd"])
        self.assertEqual(res_none["source"], "UNAVAILABLE")

    def test_morning_brief_injects_python_valuation_price_anchors(self) -> None:
        import taishin_portfolio_service as svc

        # 1. Direct helper: computes fair PE price, conservative floor, and 4% dividend floor even without strat_pkg
        line = svc._format_morning_valuation_anchors(
            p2={"implied_forward_eps": 46.30, "sector_benchmark_pe": 20.0},
            val={"cash_dividend": 36.0},
            strat_pkg=None,
            stock_no="3293",
        )
        self.assertIn("本業前瞻EPS=46.30元", line)
        self.assertIn("同業中位20.0x PE合理價=926.00元", line)
        self.assertIn("保守底15.6x PE=722.00元", line)
        self.assertIn("4%殖利率保護價=900.00元", line)

        # 2. Prefers pre-computed strat_pkg["val_floors_line"] when present
        pre = svc._format_morning_valuation_anchors(
            p2={"implied_forward_eps": 10.0, "sector_benchmark_pe": 15.0},
            val={},
            strat_pkg={"val_floors_line": "本業前瞻EPS=32.59元（同業中位30.0x PE合理價=978.00元／保守底23.4x PE=763.00元）"},
            stock_no="3034",
        )
        self.assertIn("同業中位30.0x PE合理價=978.00元", pre)

    def test_morning_brief_dump_prompt_only_writes_md_without_calling_ai(self) -> None:
        import asyncio
        from datetime import date
        from pathlib import Path
        import tempfile
        import taishin_portfolio_service as svc

        parser = svc.build_arg_parser()
        parsed = parser.parse_args(["morning-brief", "--dump-prompt-only"])
        self.assertTrue(parsed.dump_prompt_only)

        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp)
            active_mem = [
                {
                    "position_id": "2026-11-19_3293",
                    "stock_no": "3293",
                    "stock_name": "鈊象",
                    "status": "OPEN",
                    "qty": 50,
                    "peak_qty": 50,
                    "avg_cost": 789.12,
                    "initial_tp1": 820.0,
                    "initial_tp2": 885.6,
                    "initial_sl": 720.0,
                    "trailing_stop": 720.0,
                    "entry_source": "AI_DAILY_TOP_PICK",
                    "source_scan_date": "2026-11-19",
                    "source_rank": "1",
                    "tactical_type": "🎯 強勢股拉回三階低接",
                    "entry_thesis": "授權毛利率97.6%",
                    "invalidation_rule": "跌破725",
                }
            ]
            agg_holdings = {
                "3293": {
                    "stock_no": "3293",
                    "stock_name": "鈊象",
                    "qty": 50,
                    "avg_cost": 789.12,
                    "current_price": 785.0,
                    "market_value": 39250.0,
                    "unrealized_pnl": -206.0,
                    "return_pct": -0.52,
                }
            }
            strategy_out: dict[str, Any] = {}
            with (
                patch("taishin_portfolio_service.ask_vertex_ai_with_meta") as mock_ai,
                patch("taishin_portfolio_service.run_vertex_batch_requests") as mock_batch,
            ):
                reviewed, decisions, headline, mver = asyncio.run(
                    svc.run_morning_battle_ai_review(
                        active_mem,
                        agg_holdings=agg_holdings,
                        public_cache={},
                        market_regime={"light": "🔴紅燈", "summary": "🔴紅燈"},
                        macro_context={"prompt_block": "- 國際盤氣候：🟢 強彈"},
                        eval_date=date(2026, 11, 24),
                        reports_dir=rdir,
                        strategy_out=strategy_out,
                        dump_prompt_only=True,
                    )
                )
            mock_ai.assert_not_called()
            mock_batch.assert_not_called()
            self.assertEqual(mver, "DUMP_PROMPT_ONLY")
            self.assertEqual(decisions, {})
            self.assertEqual(headline, "")
            self.assertEqual(len(reviewed), 1)
            out_path = rdir / "daily" / "2026-11-24_preview_morning_prompt.md"
            self.assertTrue(out_path.is_file())
            txt = out_path.read_text(encoding="utf-8")
            self.assertIn("3293 鈊象", txt)
            self.assertIn("國際盤氣候", txt)

    def test_morning_brief_stage2_prefers_free_google_ai_with_zero_thinking(self) -> None:
        import asyncio
        from types import SimpleNamespace
        import taishin_portfolio_service as svc

        active_memories = [
            {
                "position_id": "2026-11-20_6526",
                "stock_no": "6526",
                "stock_name": "達發",
                "status": "OPEN",
                "opened_date": "2026-11-20",
                "entry_avg_price": 578.0,
                "initial_tp1": 620.0,
                "initial_tp2": 680.0,
                "initial_sl": 560.0,
                "trailing_stop": 590.0,
                "entry_thesis": "多頭突破",
                "invalidation_rule": "跌破 590",
            }
        ]
        agg_holdings = {
            "6526": {
                "stock_no": "6526",
                "stock_name": "達發",
                "total_qty": 100,
                "avg_cost": 578.0,
                "current_price": 606.0,
                "market_value": 60600.0,
                "unrealized_pnl": 2800.0,
                "return_pct": 4.84,
            }
        }
        stage1_md = "### 晨間戰略報告\n達發續抱守 590。"
        stage2_json = json.dumps(
            {
                "morning_battle_headline": "達發續抱觀察。",
                "positions": [
                    {
                        "position_id": "2026-11-20_6526",
                        "stock_no": "6526",
                        "action": "HOLD_WATCH",
                        "order_instruction": "續抱觀望，守 590 防線。",
                        "pm_rationale": "結構維持偏多。",
                    }
                ],
            },
            ensure_ascii=False,
        )

        vertex_calls: list[dict[str, Any]] = []
        free_calls: list[dict[str, Any]] = []

        async def _fake_vertex(prompt: str, **kwargs: Any) -> Any:
            vertex_calls.append(kwargs)
            return SimpleNamespace(text=stage1_md, model_version="gemini-4-neon")

        def _fake_free(prompt: str, **kwargs: Any) -> Any:
            free_calls.append(kwargs)
            return SimpleNamespace(text=stage2_json, model_version="gemini-3.5-flash-lite")

        strat_out: dict[str, Any] = {}
        with (
            patch.dict("os.environ", {"GEMINI_API_KEY": "free-key", "AI_MODEL_BASE": "gemini-3.5-flash-lite"}, clear=False),
            patch.object(svc, "ask_vertex_ai_with_meta", side_effect=_fake_vertex),
            patch.object(svc, "call_google_ai_structured", side_effect=_fake_free),
        ):
            _, decisions, headline, model_ver = asyncio.run(
                svc.run_morning_battle_ai_review(
                    active_memories,
                    agg_holdings=agg_holdings,
                    public_cache={},
                    market_regime={"light": "🔴紅燈", "summary": "🔴紅燈"},
                    macro_context={"prompt_block": "費半 +1.5%"},
                    eval_date=date(2026, 11, 24),
                    strategy_out=strat_out,
                    use_vertex_batch=False,
                )
            )

        self.assertEqual(len(vertex_calls), 1)
        self.assertEqual(vertex_calls[0]["task_type"], "MORNING_BRIEF_STRATEGY")
        self.assertEqual(len(free_calls), 1)
        self.assertEqual(free_calls[0]["task_type"], "MORNING_BRIEF_EXTRACT")
        self.assertEqual(free_calls[0]["model"], "gemini-3.5-flash-lite")
        self.assertEqual(free_calls[0]["thinking_budget"], 0)
        self.assertEqual(free_calls[0]["temperature"], 0.0)
        self.assertTrue(free_calls[0]["blocking_bq_log"])
        self.assertEqual(strat_out["stage2_model"], "gemini-3.5-flash-lite")
        self.assertEqual(model_ver, "gemini-4-neon")
        self.assertEqual(headline, "達發續抱觀察。")
        self.assertIn("守 590 防線", decisions["6526"]["order_instruction"])

    def test_morning_brief_vertex_batch_stage1_and_free_stage2(self) -> None:
        import asyncio
        from types import SimpleNamespace
        import taishin_portfolio_service as svc

        active_memories = [
            {
                "position_id": "2026-11-20_6526",
                "stock_no": "6526",
                "stock_name": "達發",
                "status": "OPEN",
                "opened_date": "2026-11-20",
                "avg_cost_price": 578.0,
                "initial_tp1": 620.0,
                "initial_tp2": 680.0,
                "initial_sl": 560.0,
                "trailing_stop": 590.0,
                "entry_thesis": "多頭突破",
                "invalidation_rule": "跌破 590",
            }
        ]
        agg_holdings = {
            "6526": {
                "stock_no": "6526",
                "stock_name": "達發",
                "qty": 100,
                "avg_cost_price": 578.0,
                "current_price": 606.0,
                "market_value": 60600.0,
                "unrealized_pnl": 2800.0,
                "return_pct": 4.84,
            }
        }
        stage1_md = "## 🧭 今日大盤\n偏多震盪。\n## 📋 決策錨點總表\n達發續抱守 590。"
        stage2_json = json.dumps(
            {
                "morning_battle_headline": "Batch 戰略完成，達發續抱。",
                "positions": [
                    {
                        "position_id": "2026-11-20_6526",
                        "stock_no": "6526",
                        "ai_action_tag": "🟢 順勢續抱",
                        "recommended_trailing_stop": 590.0,
                        "thesis_intact": True,
                        "order_instruction": "續抱觀望，嚴守 590 元防線。",
                        "pm_rationale": "結構維持偏多。",
                    }
                ],
            },
            ensure_ascii=False,
        )

        batch_calls: list[dict[str, Any]] = []

        async def _fake_batch(requests_map: dict[str, str], **kwargs: Any) -> dict[str, Any]:
            batch_calls.append({"requests_map": dict(requests_map), "kwargs": dict(kwargs)})
            cid = next(iter(requests_map))
            return {cid: SimpleNamespace(text=stage1_md, model_version="gemini-4-neon")}

        def _fake_free(prompt: str, **kwargs: Any) -> Any:
            return SimpleNamespace(text=stage2_json, model_version="gemini-flash-lite-latest")

        strat_out: dict[str, Any] = {}
        with (
            patch.dict(
                "os.environ",
                {
                    "VERTEX_BATCH_ENABLED": "true",
                    "AI_MODEL_HIGH": "gemini-4-neon",
                    "AI_MODEL_BASE": "gemini-flash-lite-latest",
                    "GEMINI_API_KEY": "free-key",
                },
                clear=False,
            ),
            patch.object(svc, "run_vertex_batch_requests", side_effect=_fake_batch),
            patch.object(svc, "call_google_ai_structured", side_effect=_fake_free),
            patch.object(svc, "ask_vertex_ai_with_meta") as mock_online,
        ):
            _, decisions, headline, model_ver = asyncio.run(
                svc.run_morning_battle_ai_review(
                    active_memories,
                    agg_holdings=agg_holdings,
                    public_cache={},
                    market_regime={"light": "🟡黃燈", "summary": "🟡黃燈"},
                    macro_context={"prompt_block": "費半 +1.5%"},
                    eval_date=date(2026, 12, 8),
                    strategy_out=strat_out,
                )
            )

        mock_online.assert_not_called()
        self.assertEqual(len(batch_calls), 1)
        self.assertEqual(batch_calls[0]["kwargs"]["task_type"], "MORNING_BRIEF_STRATEGY")
        self.assertEqual(batch_calls[0]["kwargs"]["model"], "gemini-4-neon")
        self.assertEqual(batch_calls[0]["kwargs"]["timeout_seconds"], 4500.0)
        cid = next(iter(batch_calls[0]["requests_map"]))
        self.assertTrue(cid.endswith("_S1"))
        self.assertEqual(batch_calls[0]["kwargs"]["stock_ids"], {cid: "PORTFOLIO"})
        self.assertEqual(strat_out["stage1_call_mode"], "VERTEX_BATCH")
        self.assertEqual(strat_out["stage2_call_mode"], "FREE_GOOGLE_AI")
        self.assertEqual(model_ver, "gemini-4-neon")
        self.assertEqual(headline, "Batch 戰略完成，達發續抱。")
        self.assertIn("嚴守 590 元防線", decisions["6526"]["order_instruction"])

    def test_morning_brief_vertex_batch_stage2_fallback_uses_batch_with_schema(self) -> None:
        import asyncio
        from types import SimpleNamespace
        import taishin_portfolio_service as svc

        active_memories = [
            {
                "position_id": "2026-11-20_6526",
                "stock_no": "6526",
                "stock_name": "達發",
                "status": "OPEN",
                "opened_date": "2026-11-20",
                "avg_cost_price": 578.0,
                "initial_tp1": 620.0,
                "initial_tp2": 680.0,
                "initial_sl": 560.0,
                "trailing_stop": 590.0,
                "entry_thesis": "多頭突破",
                "invalidation_rule": "跌破 590",
            }
        ]
        agg_holdings = {
            "6526": {
                "stock_no": "6526",
                "stock_name": "達發",
                "qty": 100,
                "avg_cost_price": 578.0,
                "current_price": 606.0,
                "market_value": 60600.0,
                "unrealized_pnl": 2800.0,
                "return_pct": 4.84,
            }
        }
        stage1_md = "## 🧭 今日大盤\n偏多。\n## 📋 決策錨點總表\n達發續抱守 590。"
        stage2_json = json.dumps(
            {
                "morning_battle_headline": "Stage 2 Batch 備援萃取成功。",
                "positions": [
                    {
                        "position_id": "2026-11-20_6526",
                        "stock_no": "6526",
                        "ai_action_tag": "🟢 順勢續抱",
                        "recommended_trailing_stop": 592.0,
                        "thesis_intact": True,
                        "order_instruction": "續抱觀望，守 592 元。",
                        "pm_rationale": "Stage 2 Batch 萃取驗證。",
                    }
                ],
            },
            ensure_ascii=False,
        )

        batch_calls: list[dict[str, Any]] = []

        async def _fake_batch(requests_map: dict[str, str], **kwargs: Any) -> dict[str, Any]:
            batch_calls.append({"requests_map": dict(requests_map), "kwargs": dict(kwargs)})
            cid = next(iter(requests_map))
            if kwargs["task_type"] == "MORNING_BRIEF_STRATEGY":
                return {cid: SimpleNamespace(text=stage1_md, model_version="gemini-4-neon")}
            return {cid: SimpleNamespace(text=stage2_json, model_version="gemini-4-hydrogen")}

        strat_out: dict[str, Any] = {}
        with (
            patch.dict(
                "os.environ",
                {
                    "VERTEX_BATCH_ENABLED": "true",
                    "AI_MODEL_MID": "gemini-4-hydrogen",
                    "AI_MODEL_HIGH": "gemini-4-neon",
                    "GEMINI_API_KEY": "",
                },
                clear=False,
            ),
            patch.object(svc, "run_vertex_batch_requests", side_effect=_fake_batch),
            patch.object(svc, "ask_vertex_ai_with_meta") as mock_online,
        ):
            _, decisions, headline, _ = asyncio.run(
                svc.run_morning_battle_ai_review(
                    active_memories,
                    agg_holdings=agg_holdings,
                    public_cache={},
                    market_regime={"light": "🟡黃燈", "summary": "🟡黃燈"},
                    macro_context={"prompt_block": "費半 +1.5%"},
                    eval_date=date(2026, 12, 8),
                    strategy_out=strat_out,
                )
            )

        mock_online.assert_not_called()
        self.assertEqual(len(batch_calls), 2)
        self.assertEqual(batch_calls[0]["kwargs"]["task_type"], "MORNING_BRIEF_STRATEGY")
        self.assertEqual(batch_calls[1]["kwargs"]["task_type"], "MORNING_BRIEF_EXTRACT")
        self.assertEqual(batch_calls[1]["kwargs"]["model"], "gemini-4-hydrogen")
        self.assertEqual(batch_calls[1]["kwargs"]["temperature"], 0.0)
        self.assertEqual(batch_calls[1]["kwargs"]["thinking_level"], "LOW")
        self.assertIsNotNone(batch_calls[1]["kwargs"]["response_schema"])
        self.assertLessEqual(batch_calls[1]["kwargs"]["timeout_seconds"], 1200.0)
        self.assertEqual(strat_out["stage1_call_mode"], "VERTEX_BATCH")
        self.assertEqual(strat_out["stage2_call_mode"], "VERTEX_BATCH")
        self.assertEqual(strat_out["stage2_model"], "gemini-4-hydrogen")
        self.assertEqual(headline, "Stage 2 Batch 備援萃取成功。")
        self.assertEqual(decisions["6526"]["trailing_stop"], 592.0)

    def test_morning_brief_vertex_batch_failure_falls_back_to_online_and_cli_flags(self) -> None:
        import asyncio
        from types import SimpleNamespace
        import taishin_portfolio_service as svc

        parser = svc.build_arg_parser()
        self.assertIsNone(parser.parse_args(["morning-brief"]).batch)
        self.assertTrue(parser.parse_args(["morning-brief", "--batch"]).batch)
        self.assertFalse(parser.parse_args(["morning-brief", "--no-batch"]).batch)

        active_memories = [
            {
                "position_id": "2026-11-20_6526",
                "stock_no": "6526",
                "stock_name": "達發",
                "status": "OPEN",
                "opened_date": "2026-11-20",
                "avg_cost_price": 578.0,
                "initial_tp1": 620.0,
                "initial_tp2": 680.0,
                "initial_sl": 560.0,
                "trailing_stop": 590.0,
                "entry_thesis": "多頭突破",
                "invalidation_rule": "跌破 590",
            }
        ]
        agg_holdings = {
            "6526": {
                "stock_no": "6526",
                "stock_name": "達發",
                "qty": 100,
                "avg_cost_price": 578.0,
                "current_price": 606.0,
                "market_value": 60600.0,
                "unrealized_pnl": 2800.0,
                "return_pct": 4.84,
            }
        }
        stage1_md = "## 🧭 今日大盤\nOnline 降級備援完成。"
        stage2_json = json.dumps(
            {
                "morning_battle_headline": "Batch 逾時已自動降級 Online 產出完整晨報。",
                "positions": [
                    {
                        "position_id": "2026-11-20_6526",
                        "stock_no": "6526",
                        "ai_action_tag": "🟢 順勢續抱",
                        "recommended_trailing_stop": 590.0,
                        "thesis_intact": True,
                        "order_instruction": "Online 備援續抱守 590 元。",
                        "pm_rationale": "降級保險絲生效。",
                    }
                ],
            },
            ensure_ascii=False,
        )

        online_calls: list[dict[str, Any]] = []

        async def _fake_online(prompt: str, **kwargs: Any) -> Any:
            online_calls.append(kwargs)
            if kwargs["task_type"] == "MORNING_BRIEF_STRATEGY":
                return SimpleNamespace(text=stage1_md, model_version="gemini-4-neon")
            return SimpleNamespace(text=stage2_json, model_version="gemini-4-hydrogen")

        strat_out: dict[str, Any] = {}
        with (
            patch.dict("os.environ", {"VERTEX_BATCH_ENABLED": "true", "GEMINI_API_KEY": ""}, clear=False),
            patch.object(svc, "run_vertex_batch_requests", side_effect=TimeoutError("Vertex Batch timeout")),
            patch.object(svc, "ask_vertex_ai_with_meta", side_effect=_fake_online),
        ):
            _, decisions, headline, _ = asyncio.run(
                svc.run_morning_battle_ai_review(
                    active_memories,
                    agg_holdings=agg_holdings,
                    public_cache={},
                    market_regime={"light": "🟡黃燈", "summary": "🟡黃燈"},
                    macro_context={"prompt_block": "費半 +1.5%"},
                    eval_date=date(2026, 12, 8),
                    strategy_out=strat_out,
                    use_vertex_batch=True,
                )
            )

        self.assertEqual(len(online_calls), 2)
        self.assertEqual(online_calls[0]["task_type"], "MORNING_BRIEF_STRATEGY")
        self.assertEqual(online_calls[1]["task_type"], "MORNING_BRIEF_EXTRACT")
        self.assertEqual(strat_out["stage1_call_mode"], "ONLINE_VERTEX")
        self.assertEqual(strat_out["stage2_call_mode"], "ONLINE_VERTEX")
        self.assertEqual(headline, "Batch 逾時已自動降級 Online 產出完整晨報。")
        self.assertIn("Online 備援續抱", decisions["6526"]["order_instruction"])

    def test_rsi14_wilder_ema_matches_scanner_daily_table_and_0050(self) -> None:
        from pathlib import Path
        import tempfile
        from finmind_stock_scanner import add_momentum_indicators, build_strategic_tech_and_chip_package
        from taishin_portfolio_service import load_local_technical_context

        # 刻意構造前段急跌、近兩週震盪的序列，讓 SMA-14 與 Wilder EMA-14 明顯分歧
        closes = [
            48.5, 48.0, 47.2, 46.5, 45.8, 44.0, 43.2, 42.1, 41.0, 40.5,
            39.8, 39.2, 38.6, 38.4, 38.9, 39.5, 39.1, 38.25, 37.6, 37.4,
            37.95, 38.0, 38.2,
        ]
        dates = pd.bdate_range("2026-11-18", periods=len(closes))
        df_stock = pd.DataFrame(
            {
                "stock_id": ["2884"] * len(closes),
                "date": dates.strftime("%Y-%m-%d"),
                "open": closes,
                "max": [c + 0.4 for c in closes],
                "min": [c - 0.4 for c in closes],
                "close": closes,
                "Trading_Volume": [35_000_000] * len(closes),
            }
        )

        # 1) 基準：finmind_stock_scanner 逐日表 Wilder EMA RSI(14)
        mom_df = add_momentum_indicators(df_stock)
        expected_rsi_1d = round(float(mom_df["RSI14"].iloc[-1]), 1)
        expected_rsi_2d = round(float(mom_df["RSI14"].iloc[-1]), 2)

        # 2) load_local_technical_context 快取應與逐日表完全一致
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            daily_dir = root / "daily"
            daily_dir.mkdir(parents=True, exist_ok=True)
            df_stock.to_csv(daily_dir / "2026-12-21_prices.csv", index=False)
            tech_map, _ = load_local_technical_context(reports_dir=root, as_of=date(2026, 12, 21))

        self.assertEqual(tech_map["2884"]["rsi_14"], expected_rsi_1d)

        # 3) build_strategic_tech_and_chip_package 應回傳同口徑 rsi_14
        pkg = build_strategic_tech_and_chip_package("2884", "玉山金", df_stock, table_days=5)
        self.assertEqual(pkg["rsi_14"], expected_rsi_1d)

        # 4) compute_0050_technical_indicators 亦應統一為 Wilder EMA
        dca_metrics = compute_0050_technical_indicators(df_stock)
        self.assertAlmostEqual(dca_metrics["rsi_14"], expected_rsi_2d, places=2)

    def test_wave_net_breakeven_price_includes_buy_fee_and_sell_fee_tax(self) -> None:
        from taishin_portfolio_service import compute_holding_waves_from_statements

        # 情境 1：2884 玉山金單筆買進 1,000 股 @ 38.10（實付買進手續費 54 元），尚未減碼
        stmts_2884 = [
            {
                "trade_date": "2026-12-14",
                "order_no": "A001",
                "stock_no": "2884",
                "action": "BUY",
                "filled_qty": 1000,
                "filled_price": 38.10,
                "fee": 54,
            }
        ]
        w_2884 = compute_holding_waves_from_statements(stmts_2884)["2884"]
        # (38100 + 54) / (1000 * (1 - 0.001425 - 0.003)) = 38.3236 -> 38.32（嚴格高於券商買入均價 38.15）
        self.assertAlmostEqual(w_2884["wave_net_breakeven_price"], 38.32, places=2)
        self.assertGreater(w_2884["wave_net_breakeven_price"], 38.15)
        # 買進明細仍維持實際成交價 38.1
        self.assertIn("@ 38.1 元", w_2884["wave_buy_log"])

        # 情境 2：未提供 fee 時，自動以表定費率估算買進手續費，結果同樣精確
        stmts_no_fee = [
            {
                "trade_date": "2026-12-14",
                "order_no": "A002",
                "stock_no": "2884",
                "action": "BUY",
                "filled_qty": 1000,
                "filled_price": 38.10,
            }
        ]
        w_no_fee = compute_holding_waves_from_statements(stmts_no_fee)["2884"]
        self.assertAlmostEqual(w_no_fee["wave_net_breakeven_price"], 38.32, places=2)

        # 情境 3：00 開頭 ETF 證交稅採 0.1%（顯著低於個股 0.3%）
        stmts_etf = [
            {"trade_date": "2026-12-14", "order_no": "E1", "stock_no": "0050", "action": "BUY", "filled_qty": 1000, "filled_price": 100.0},
            {"trade_date": "2026-12-14", "order_no": "S1", "stock_no": "2330", "action": "BUY", "filled_qty": 1000, "filled_price": 100.0},
        ]
        waves_pair = compute_holding_waves_from_statements(stmts_etf)
        self.assertAlmostEqual(waves_pair["0050"]["wave_net_breakeven_price"], 100.39, places=2)
        self.assertAlmostEqual(waves_pair["2330"]["wave_net_breakeven_price"], 100.59, places=2)


if __name__ == "__main__":
    unittest.main()
