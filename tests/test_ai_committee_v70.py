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


if __name__ == "__main__":
    unittest.main()
