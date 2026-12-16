"""SASD v7.0 Multi-Agent Investment Committee & Adaptive Playbook Unit Tests."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import date
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
for sub in (ROOT, ROOT / "quant", ROOT / "services", ROOT / "taishin"):
    if str(sub) not in sys.path:
        sys.path.insert(0, str(sub))

import ai_committee_schemas as acs  # noqa: E402
import ai_service  # noqa: E402
import alignment_ai_picker as picker  # noqa: E402
import portal_publisher  # noqa: E402
import signal_audit_service as sas  # noqa: E402


class TestAICommitteeSchemasAndGuardrails(unittest.TestCase):
    def test_property_ordering_preserved_in_vertex_batch_schema(self) -> None:
        """Autoregressive debiasing: Pydantic field order must emit matching propertyOrdering."""
        for schema_cls, expected_first, expected_last in (
            (acs.QualitySelectionResponse, "cross_stock_pk_reasoning", "avoid"),
            (acs.RedTeamChallengeResponse, "macro_risk_assessment", "stock_challenges"),
            (acs.CIOExecutionResponse, "market_comment", "final_ranking_and_allocation"),
        ):
            dumped = ai_service._serialize_vertex_batch_response_schema(schema_cls)
            self.assertIsInstance(dumped, dict)
            ordering = dumped.get("propertyOrdering")
            self.assertIsInstance(ordering, list)
            self.assertEqual(ordering[0], expected_first)
            self.assertEqual(ordering[-1], expected_last)

    def test_privacy_anonymization_and_sanitizer(self) -> None:
        """Personal holding IDs (2609, 2317) and broker name must never leak."""
        exposure = {
            "exposure_status": "SECTOR_OR_CORR_FULL_SWAP_ONLY",
            "same_sector_holdings": ["2609"],
            "max_corr_holding_id": "2317",
            "max_corr_value": 0.7548,
        }
        anon = acs.anonymize_exposure_for_prompt(exposure)
        self.assertNotIn("2609", anon)
        self.assertNotIn("2317", anon)
        self.assertNotIn("台新", anon)
        self.assertIn("0.75", anon)

        dirty = "籌碼鎖碼；與庫存2609高相關(0.7548)宜降權｜台新帳戶庫存共伴曝險 OPEN｜外資連買"
        cleaned = acs.sanitize_public_text(dirty)
        self.assertNotIn("2609", cleaned)
        self.assertNotIn("台新", cleaned)
        self.assertIn("籌碼鎖碼", cleaned)
        self.assertIn("外資連買", cleaned)

    def test_orderability_allows_deep_multiday_pullback_without_clamping(self) -> None:
        """Planning layer allows deep support (< -10%); execution layer marks DEFERRED_BELOW_LIMIT_DOWN."""
        pick = {
            "stock_id": "2330",
            "execution_playbook": "THREE_TIER_LADDER",
            "entry_tranches": [
                {"tranche_no": 1, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 95.0, "weight_pct": 30, "trigger_rationale": "17MA"},
                {"tranche_no": 2, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 90.0, "weight_pct": 40, "trigger_rationale": "POC"},
                {"tranche_no": 3, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 85.0, "weight_pct": 30, "trigger_rationale": "連跌三日深支撐"},
            ],
            "chase_limit_price": 100.0,
            "target_price_1": 108.0,
            "target_price_2": 115.0,
            "stop_loss_price": 80.0,
        }
        res = acs.validate_and_normalize_cio_plan(
            pick, close_ref=100.0, selection_mode="trend", market_light="🟡黃燈", ai_allocation_weight_pct=25.0
        )
        self.assertFalse(res["demoted"])
        # Tier 3 at 85.0 (< -10% limit down 90.0) is NOT clamped up!
        t3 = res["entry_tranches"][2]
        self.assertEqual(t3["limit_price_twd"], 85.0)
        self.assertEqual(t3["orderability_today"]["status"], acs.OrderabilityToday.DEFERRED_BELOW_LIMIT_DOWN.value)
        self.assertFalse(t3["orderability_today"]["can_submit_today"])
        # Tier 1 at 95.0 is ready today
        self.assertTrue(res["entry_tranches"][0]["orderability_today"]["can_submit_today"])

    def test_2026_12_04_regression_single_price_not_killed_by_regex(self) -> None:
        """Reproduces 12/04 2006 case: exact single-price tranches with RR=1.60 pass cleanly."""
        pick = {
            "stock_id": "2006",
            "execution_playbook": "THREE_TIER_LADDER",
            "entry_tranches": [
                {"tranche_no": 1, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 82.0, "weight_pct": 30, "trigger_rationale": "右腳"},
                {"tranche_no": 2, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 80.5, "weight_pct": 40, "trigger_rationale": "POC"},
                {"tranche_no": 3, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 78.5, "weight_pct": 30, "trigger_rationale": "左腳"},
            ],
            "chase_limit_price": 83.0,
            "target_price_1": 86.5,
            "stop_loss_price": 76.5,
        }
        res = acs.validate_and_normalize_cio_plan(
            pick, close_ref=83.2, selection_mode="rebound", market_light="🔴紅燈", ai_allocation_weight_pct=15.0
        )
        self.assertFalse(res["demoted"])
        self.assertGreaterEqual(res["rr_tp1"], 1.50)
        self.assertEqual(res["allocation_weight_pct"], 15.0)

    def test_strategy_aware_sl_cap_and_risk_weight_cap(self) -> None:
        """Rebound SL capped at -8% (vs Trend -12%); wide SL caps position weight."""
        reb_pick = {
            "stock_id": "2637",
            "execution_playbook": "SINGLE_SNIPER_PULLBACK",
            "entry_tranches": [
                {"tranche_no": 1, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 100.0, "weight_pct": 100, "trigger_rationale": "117MA"},
            ],
            "chase_limit_price": 101.0,
            "target_price_1": 115.0,
            "stop_loss_price": 80.0,  # -20% too wide for rebound!
        }
        res = acs.validate_and_normalize_cio_plan(
            reb_pick, close_ref=100.5, selection_mode="rebound", market_light="🟢綠燈", ai_allocation_weight_pct=60.0
        )
        self.assertFalse(res["demoted"])
        self.assertEqual(res["stop_loss_price"], 92.0)  # Capped to -8%
        self.assertLessEqual(res["allocation_weight_pct"], 37.5)  # 3.0% risk budget / 8% SL = 37.5%

    def test_red_light_bans_direct_market_entry(self) -> None:
        pick = {
            "stock_id": "3293",
            "execution_playbook": "DIRECT_MARKET_ENTRY",
            "entry_tranches": [
                {"tranche_no": 1, "order_type": "OPEN_OR_LIMIT", "limit_price_twd": 805.0, "weight_pct": 100, "trigger_rationale": "開盤上車"},
            ],
            "chase_limit_price": 805.0,
            "target_price_1": 890.0,
            "stop_loss_price": 750.0,
        }
        res = acs.validate_and_normalize_cio_plan(
            pick, close_ref=800.0, selection_mode="trend", market_light="🔴紅燈", ai_allocation_weight_pct=20.0
        )
        self.assertFalse(res["demoted"])
        self.assertNotEqual(res["execution_playbook"], "DIRECT_MARKET_ENTRY")
        self.assertEqual(res["entry_tranches"][0]["order_type"], "LIMIT_PULLBACK")

    def test_low_rr_demotes_cleanly_instead_of_zero_zombie(self) -> None:
        pick = {
            "stock_id": "6505",
            "execution_playbook": "SINGLE_SNIPER_PULLBACK",
            "entry_tranches": [
                {"tranche_no": 1, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 100.0, "weight_pct": 100, "trigger_rationale": "支撐"},
            ],
            "chase_limit_price": 100.0,
            "target_price_1": 105.0,
            "stop_loss_price": 93.0,  # RR = 5/7 = 0.71 < 1.30
        }
        res = acs.validate_and_normalize_cio_plan(
            pick, close_ref=101.0, selection_mode="rebound", market_light="🟢綠燈", ai_allocation_weight_pct=20.0
        )
        self.assertTrue(res["demoted"])
        self.assertEqual(res["execution_playbook"], "VETO_DEMOTE")
        self.assertEqual(res["allocation_weight_pct"], 0.0)

    def test_0730_preopen_overnight_gate(self) -> None:
        gate_ok = acs.evaluate_preopen_direct_entry_gate({"sox_change_pct": 1.2, "tsm_adr_change_pct": 0.8, "vix_level": 16.5})
        self.assertFalse(gate_ok["triggered"])

        gate_hit = acs.evaluate_preopen_direct_entry_gate({"sox_change_pct": -3.1, "tsm_adr_change_pct": -1.0, "vix_level": 26.2})
        self.assertTrue(gate_hit["triggered"])
        self.assertEqual(gate_hit["action"], "DOWNGRADE_TO_PULLBACK")
        self.assertEqual(len(gate_hit["reasons"]), 2)


class TestSignalAuditV70PlaybooksAndCounterfactuals(unittest.TestCase):
    def test_direct_and_two_tier_and_counterfactual_settlement(self) -> None:
        bars = [
            {"date": "2026-12-08", "open": 100.5, "high": 103.0, "low": 99.5, "close": 102.0},
            {"date": "2026-12-09", "open": 102.0, "high": 111.0, "low": 101.5, "close": 110.0},
        ]
        sig_direct = {
            "signal_date": "2026-12-07",
            "strategy_id": "alignment_2130",
            "pick_category": "TOP_PICK",
            "scanner_signal_type": "RIGHT_BREAKOUT",
            "ai_verdict_grade": "S_TIER_CORE",
            "execution_playbook": "DIRECT_MARKET_ENTRY",
            "entry_tranches_json": json.dumps([
                {"tranche_no": 1, "order_type": "OPEN_OR_LIMIT", "limit_price_twd": 101.5, "weight_pct": 100}
            ]),
            "close_t": 100.0,
            "chase_limit_price": 101.5,
            "hard_stop_loss": 93.0,
            "tp1_price": 110.0,
            "tp2_price": 118.0,
        }
        out = sas.evaluate_forward_path(sig_direct, bars)
        self.assertEqual(out["entry_fill_status"], sas.FILL_T1)
        self.assertEqual(out["outcome_status_10d"], sas.OUTCOME_TP1)
        self.assertIsNotNone(out["cf_direct_return_10d_pct"])
        self.assertGreater(out["net_return_10d_pct"], 0.0)

    def test_30d_calibration_memo_warns_when_small_sample(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "audit.db"
            store = sas.SignalAuditStore(db_path)
            store.record_signal(
                {
                    "signal_date": date.today().isoformat(),
                    "strategy_id": "alignment_2130",
                    "pick_category": "TOP_PICK",
                    "stock_id": "2330",
                    "stock_name": "台積電",
                    "regime_state": "GREEN_BULL",
                    "scanner_signal_type": "RIGHT_BREAKOUT",
                    "ai_verdict_grade": "S_TIER_CORE",
                    "execution_strategy_type": "DIRECT_MARKET_ENTRY",
                    "execution_playbook": "DIRECT_MARKET_ENTRY",
                    "close_t": 1000.0,
                    "chase_limit_price": 1010.0,
                    "hard_stop_loss": 920.0,
                    "tp1_price": 1120.0,
                    "deterministic_rr_ratio": 1.5,
                }
            )
            # Backfill with a winning bar
            store.backfill_pending(
                lambda sid, dt: [{"date": "2026-12-09", "open": 1005.0, "high": 1130.0, "low": 1000.0, "close": 1125.0}]
            )
            memo = sas.build_recent_audit_calibration_memo(db_path, strategy_id="alignment_2130", lookback_days=30)
            self.assertIn("樣本數不足", memo)
            self.assertIn("n=1", memo)


class TestPhase0MorningAndMemoryAlignment(unittest.TestCase):
    def test_preopen_gate_supports_real_macro_quotes_and_vix_price_level(self) -> None:
        # Real fetch_global_macro_context() output puts quotes under `quotes`, and VIX level in `price` (not `change_pct`)
        macro_ok = {
            "quotes": {
                "SOX": {"price": 5100.0, "change_pct": -1.2},
                "TSM": {"price": 195.0, "change_pct": -0.8},
                "VIX": {"price": 18.5, "change_pct": 28.0},  # high % change, low level -> should NOT trigger >= 25
            }
        }
        res_ok = acs.evaluate_preopen_direct_entry_gate(macro_ok)
        self.assertFalse(res_ok["triggered"])

        macro_hit = {
            "quotes": {
                "SOX": {"price": 4800.0, "change_pct": -3.4},
                "TSM": {"price": 182.0, "change_pct": -4.1},
                "VIX": {"price": 27.3, "change_pct": 6.5},
            }
        }
        res_hit = acs.evaluate_preopen_direct_entry_gate(macro_hit)
        self.assertTrue(res_hit["triggered"])
        self.assertEqual(res_hit["action"], "DOWNGRADE_TO_PULLBACK")
        self.assertEqual(len(res_hit["reasons"]), 3)

    def test_load_picks_enriches_v70_tranches_and_rebound_json_and_memory_inherits_dynamic_tiers(self) -> None:
        from unittest.mock import patch
        import taishin_portfolio_service as tps

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            daily = root / "daily"
            daily.mkdir(parents=True)
            # Trend pick JSON (1-tranche SINGLE_SNIPER_PULLBACK)
            trend_payload = {
                "date": "2026-12-07",
                "decision": {
                    "top_picks": [
                        {
                            "rank": 1,
                            "stock_id": "2330",
                            "stock_name": "台積電",
                            "tactical_type": "🎯 單點狙擊",
                            "target_price_1": "1150",
                            "target_price_2": "1240",
                            "stop_loss_price": "960",
                            "bull_thesis": "CoWoS 擴產",
                            "audit": {
                                "Audit_Grade": "S_TIER_CORE",
                                "Execution_Tactic": "SINGLE_SNIPER_PULLBACK",
                                "Execution_Playbook": "SINGLE_SNIPER_PULLBACK",
                                "Allocation_Weight_Pct": 25.0,
                                "Entry_Tranches": [
                                    {
                                        "tranche_no": 1,
                                        "order_type": "LIMIT_PULLBACK",
                                        "limit_price_twd": 1005.0,
                                        "weight_pct": 100,
                                        "trigger_rationale": "回測 17MA 單點狙擊",
                                    }
                                ],
                                "Tier1_Entry_Plan": "【第1批 100% 拉回限價】1005.00元",
                                "Hard_Stop_Loss": 960.0,
                                "TP1_Target_Or_POC": 1150.0,
                                "Red_Team_Severity": "LOW",
                                "Committee_Debate_Summary": "CIO(ACCEPT_AND_ADJUST): 維持單點狙擊",
                            },
                        }
                    ]
                },
            }
            (daily / "2026-12-07_ai_recommendations.json").write_text(
                json.dumps(trend_payload, ensure_ascii=False), encoding="utf-8"
            )
            # Rebound pick JSON (2-tranche TWO_TIER_CORE)
            rebound_payload = {
                "date": "2026-12-07",
                "decision": {
                    "top_picks": [
                        {
                            "rank": 1,
                            "stock_id": "2006",
                            "stock_name": "東和鋼鐵",
                            "tactical_type": "⚖️ 二階核心",
                            "target_price_1": "88",
                            "target_price_2": "94",
                            "stop_loss_price": "76",
                            "bull_thesis": "高殖利率防禦",
                            "audit": {
                                "Audit_Grade": "S_TIER_CORE",
                                "Execution_Tactic": "TWO_TIER_CORE",
                                "Execution_Playbook": "TWO_TIER_CORE",
                                "Allocation_Weight_Pct": 20.0,
                                "Entry_Tranches": [
                                    {"tranche_no": 1, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 82.0, "weight_pct": 50, "trigger_rationale": "117MA"},
                                    {"tranche_no": 2, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 79.0, "weight_pct": 50, "trigger_rationale": "前波左腳"},
                                ],
                                "Hard_Stop_Loss": 76.0,
                                "TP1_Target_Or_POC": 88.0,
                                "Red_Team_Severity": "MEDIUM",
                                "Committee_Debate_Summary": "CIO(ACCEPT_AND_ADJUST): 兩批低接控風險",
                            },
                        }
                    ]
                },
            }
            (daily / "2026-12-07_rebound_ai_recommendations.json").write_text(
                json.dumps(rebound_payload, ensure_ascii=False), encoding="utf-8"
            )

            with patch.dict("os.environ", {"GSHEET_SPREADSHEET_ID": ""}):
                bundle = tps.load_public_picks_for_attribution(reports_dir=root)

            m_trend = tps.match_entry_to_picks(
                "2330",
                "2026-12-08",
                ai_daily_picks=bundle["ai_daily_picks"],
                rebound_watchlist=bundle["rebound_watchlist"],
                avg_cost_price=1005.0,
            )
            self.assertIsNotNone(m_trend)
            self.assertEqual(m_trend["Execution_Playbook"], "SINGLE_SNIPER_PULLBACK")
            self.assertIn("1005.0", m_trend["Entry_Tranches_Json"])
            self.assertIn("[紅軍:LOW]", m_trend["Committee_Debate_Summary"])
            dyn_t = tps.resolve_dynamic_tranches_from_record(m_trend)
            self.assertEqual(dyn_t["total_tiers"], 1)
            self.assertEqual(dyn_t["tranches"][0]["weight_pct"], 100)

            m_reb = tps.match_entry_to_picks(
                "2006",
                "2026-12-08",
                ai_daily_picks=bundle["ai_daily_picks"],
                rebound_watchlist=bundle["rebound_watchlist"],
                avg_cost_price=82.0,
            )
            self.assertIsNotNone(m_reb)
            self.assertEqual(m_reb["Execution_Playbook"], "TWO_TIER_CORE")
            dyn_r = tps.resolve_dynamic_tranches_from_record(m_reb)
            self.assertEqual(dyn_r["total_tiers"], 2)

    def test_empty_position_morning_brief_still_triggers_preopen_gate_and_fresh_picks_block(self) -> None:
        from unittest.mock import MagicMock, patch
        import taishin_portfolio_service as tps

        fake_client = MagicMock()
        fake_client.login_count = 1
        fake_client.get_account_no_str.return_value = "ACC"
        fake_client.fetch_account_statement.return_value = []
        fake_client.fetch_filled_history.return_value = []
        fake_client.fetch_filled_history_detail.return_value = []
        fake_client.fetch_realized_profit_and_losses.return_value = []
        fake_client.fetch_history_settlement.return_value = []
        fake_client.fetch_today_settlement.return_value = []
        fake_client.fetch_inventories.return_value = []

        picks_bundle = {
            "ai_daily_picks": [
                {
                    "scan_date": "2026-12-07",
                    "category": "TOP_PICK",
                    "stock_id": "2330",
                    "stock_name": "台積電",
                    "close_price": 1000.0,
                    "Execution_Playbook": "DIRECT_MARKET_ENTRY",
                    "Execution_Tactic": "DIRECT_MARKET_ENTRY",
                    "Chase_Limit_Price": 1015.0,
                    "TP1_Target_Or_POC": 1120.0,
                    "Hard_Stop_Loss": 940.0,
                    "Entry_Tranches": [
                        {"tranche_no": 1, "order_type": "OPEN_OR_LIMIT", "limit_price_twd": 1015.0, "weight_pct": 100}
                    ],
                }
            ],
            "rebound_watchlist": [],
            "watchlist_master": {},
        }
        shock_macro = {
            "risk_tone": "🔴 國際逆風警戒",
            "compact_line": "費半 -3.80% ｜ 台積ADR -4.20% ｜ VIX 26.5",
            "quotes": {
                "SOX": {"price": 4700.0, "change_pct": -3.8},
                "TSM": {"price": 180.0, "change_pct": -4.2},
                "VIX": {"price": 26.5, "change_pct": 14.0},
            },
            "headlines": [],
        }

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(tps, "load_local_technical_context", return_value=({}, {"light": "🟡黃燈", "summary": "🟡黃燈"})),
            patch.object(tps, "flush_bq_archives"),
            patch("services.news_intel_service.fetch_overnight_mops_filings", return_value=[]),
            patch("my_stock_publisher.publish_my_stock_portal", return_value={"ok": False, "skipped": True}),
            patch.object(tps, "run_vertex_batch_requests", side_effect=RuntimeError("GOOGLE_CLOUD_PROJECT_ID is not configured.")),
            patch.object(tps, "ask_vertex_ai_with_meta", side_effect=RuntimeError("GOOGLE_CLOUD_PROJECT_ID is not configured.")),
        ):
            res = tps.run_morning_brief(
                client=fake_client,
                sheet_mgr=None,
                as_of=date(2026, 12, 8),
                run_ai=True,
                post_discord=False,
                dry_run=True,
                reports_dir=Path(tmp),
                macro_context_override=shock_macro,
                picks_bundle_override=picks_bundle,
            )

        self.assertEqual(res["morning_mode"], "EMPTY_PREOPEN_REVIEW")
        self.assertTrue(res["preopen_gate"]["triggered"])
        joined = "\n".join(res["messages"])
        self.assertIn("盤前隔夜美股警報", joined)
        self.assertIn("盤前隔夜終審裁決", joined)
        self.assertIn("隔夜未覆核", joined)
        self.assertIn("2330", joined)


class TestAuditCalibrationMemoOptIn(unittest.TestCase):
    def test_should_inject_audit_calibration_memo_defaults_false_and_respects_overrides(self) -> None:
        from unittest.mock import patch
        import alignment_ai_picker as picker

        with patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("AI_INJECT_AUDIT_CALIBRATION_MEMO", None)
            self.assertFalse(picker.should_inject_audit_calibration_memo(None))
            self.assertFalse(picker.should_inject_audit_calibration_memo({}))
            self.assertFalse(picker.should_inject_audit_calibration_memo({"ai_inject_audit_calibration_memo": False}))
            self.assertTrue(picker.should_inject_audit_calibration_memo({"ai_inject_audit_calibration_memo": True}))

        with patch.dict("os.environ", {"AI_INJECT_AUDIT_CALIBRATION_MEMO": "true"}):
            self.assertTrue(picker.should_inject_audit_calibration_memo({"ai_inject_audit_calibration_memo": False}))

        with patch.dict("os.environ", {"AI_INJECT_AUDIT_CALIBRATION_MEMO": "false"}):
            self.assertFalse(picker.should_inject_audit_calibration_memo({"ai_inject_audit_calibration_memo": True}))

    def test_prompts_and_schemas_do_not_expect_30d_calibration_by_default(self) -> None:
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        import alignment_ai_picker as picker
        from fundamental_config import PROMPT_TEMPLATES

        for key in ("red_team_challenge", "strategic_layout_trend", "strategic_layout_rebound"):
            self.assertNotIn("30 日實戰校準", PROMPT_TEMPLATES[key])
            self.assertNotIn("30 日勝率", PROMPT_TEMPLATES[key])

        self.assertNotIn("戰績校準", acs.RedTeamChallengeResponse.model_fields["macro_risk_assessment"].description or "")
        self.assertNotIn("30日校準", acs.CIOExecutionResponse.model_fields["market_comment"].description or "")

        captured_prompts: list[str] = []

        async def _fake_ask(prompt: str, **kwargs: object) -> object:
            captured_prompts.append(prompt)
            return SimpleNamespace(text="{}", model_version="mock")

        with (
            patch.dict("os.environ", {"AI_RED_TEAM_MODE": "online"}),
            patch.object(picker, "ask_vertex_ai_with_meta", new=AsyncMock(side_effect=_fake_ask)),
        ):
            asyncio.run(
                picker.run_red_team_challenge(
                    ["[2330] block"],
                    cross_stock_pk_reasoning="PK reasoning",
                    calibration_memo="",
                    use_vertex_batch=False,
                )
            )
            asyncio.run(
                picker.run_strategic_entry_planner(
                    ["[2330] block"],
                    cross_stock_pk_reasoning="PK reasoning",
                    red_team_block="RT block",
                    calibration_memo="",
                    use_vertex_batch=False,
                )
            )

        self.assertEqual(len(captured_prompts), 2)
        rt_prompt, cio_prompt = captured_prompts
        self.assertNotIn("實戰結算校準備忘錄", rt_prompt)
        self.assertIn("【一、台股大盤結構", rt_prompt)
        self.assertIn("【二、產業研究總監跨股 PK 推理交棒】", rt_prompt)
        self.assertIn("【三、待審查之 Top 候選股", rt_prompt)

        self.assertNotIn("實戰結算校準備忘錄", cio_prompt)
        self.assertIn("【一、台股大盤雙指數氣候", cio_prompt)
        self.assertIn("【二、產業研究總監跨股 PK 推理與總評交棒】", cio_prompt)
        self.assertIn("【三、獨立紅軍風控官逐檔質詢與進場節奏診斷】", cio_prompt)
        self.assertIn("【四、入選 Top 績優股", cio_prompt)


if __name__ == "__main__":
    unittest.main()
