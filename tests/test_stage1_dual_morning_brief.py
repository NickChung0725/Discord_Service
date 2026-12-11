"""SASD v7.1.0 (Stage 1): Night Pure-TW Blueprint × 07:30 Dual-Mode Morning Brief Unit Tests."""

from __future__ import annotations

from datetime import date, datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
for sub in (ROOT, ROOT / "quant", ROOT / "services", ROOT / "taishin"):
    if str(sub) not in sys.path:
        sys.path.insert(0, str(sub))

import ai_committee_schemas as acs  # noqa: E402
import alignment_ai_picker as picker  # noqa: E402
import my_stock_publisher as msp  # noqa: E402
import signal_audit_service as sas  # noqa: E402
import taishin_portfolio_service as tps  # noqa: E402


class _FakeTaishinClient:
    def fetch_available_cash_safe(self) -> dict[str, object]:
        return {"cash_twd": 1_000_000.0, "source": "MOCK"}


class TestNightScheme2AndSchemas(unittest.TestCase):
    def test_overnight_sensitivity_schema_and_parse(self) -> None:
        raw_json = json.dumps(
            {
                "market_comment": "台股純結構藍圖：內外資輪動穩健",
                "strategic_picks": [
                    {
                        "rank": 1,
                        "stock_id": "4904",
                        "stock_name": "遠傳",
                        "sector": "電信服務",
                        "action": "BUY",
                        "execution_playbook": "STAGED_PULLBACK",
                        "playbook_rationale": "防禦型高殖利率，回踩支撐分批布局",
                        "entry_tranches": [
                            {"tranche_no": 1, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 88.5, "weight_pct": 50.0},
                            {"tranche_no": 2, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 87.0, "weight_pct": 50.0},
                        ],
                        "target_price_1": 94.0,
                        "target_price_1_basis": "前高密集壓力 94.0 元與布林上軌",
                        "target_price_2": 98.0,
                        "target_price_2_basis": "前瞻 EPS 轉盈估值帶上緣",
                        "stop_loss_price": 84.5,
                        "stop_loss_basis": "跌破 117MA 85.0 元以下 0.5 元",
                        "invalidation_rule": "連兩日收盤跌破 117MA 或單季獲利下修",
                        "overnight_sensitivity": {
                            "transmission_type": "DEFENSIVE_ROTATION",
                            "watch_factors": ["VIX", "USDTWD"],
                            "veto_triggers": [
                                {"factor": "VIX", "op": ">=", "threshold": 30},
                                {"factor": "USDTWD", "op": ">=", "threshold": 33.5},
                            ],
                            "news_condition": "隔夜電信業重大利空",
                        },
                    }
                ],
                "final_ranking_and_allocation": [
                    {"stock_id": "4904", "rank": 1, "allocation_weight_pct": 25.0, "sizing_note": "主動波段池 25%"}
                ],
            },
            ensure_ascii=False,
        )
        parsed = picker.parse_strategic_layout_json(raw_json, {"4904"}, max_top=3)
        self.assertIsNotNone(parsed)
        pick = parsed["strategic_picks"][0]
        self.assertEqual(pick["target_price_1_basis"], "前高密集壓力 94.0 元與布林上軌")
        self.assertEqual(pick["target_price_2_basis"], "前瞻 EPS 轉盈估值帶上緣")
        self.assertEqual(pick["stop_loss_basis"], "跌破 117MA 85.0 元以下 0.5 元")
        self.assertEqual(pick["overnight_sensitivity"]["transmission_type"], "DEFENSIVE_ROTATION")

        ov_model = acs.OvernightSensitivity(**pick["overnight_sensitivity"])
        self.assertEqual(ov_model.transmission_type, "DEFENSIVE_ROTATION")
        self.assertEqual([t.factor for t in ov_model.veto_triggers], ["VIX", "USDTWD"])

        # 舊格式（自由文字 watch_factors / veto_trigger_hint）在盤前以 dict 讀取時仍能顯示、不報錯
        legacy = {
            "transmission_type": "DEFENSIVE_ROTATION",
            "watch_factors": ["VIX 恐慌飆升 > 30"],
            "veto_trigger_hint": "除非全局流動性恐慌 VIX >= 30，否則費半震盪勿誤殺",
        }
        self.assertIn("VIX >= 30", acs.format_overnight_contract_conditions(legacy))
        legacy_eval = acs.evaluate_overnight_contract(legacy, {"quotes": {"VIX": {"price": 35.0}}})
        self.assertFalse(legacy_eval["triggered"])
        self.assertFalse(legacy_eval["evaluable"])

    def test_split_preopen_direct_entry_gate(self) -> None:
        local_semi_shock = {"sox_change_pct": -3.2, "tsm_adr_change_pct": -3.5, "vix_close": 21.0}
        tech_gate = acs.evaluate_preopen_direct_entry_gate(
            local_semi_shock, transmission_type="HIGH_TECH_BETA", beta_60d=1.25
        )
        self.assertTrue(tech_gate["triggered"])
        self.assertFalse(tech_gate["global_meltdown"])
        self.assertTrue(tech_gate["enforce_downgrade"])
        self.assertFalse(tech_gate["exempted_low_beta"])

        defensive_gate = acs.evaluate_preopen_direct_entry_gate(
            local_semi_shock, transmission_type="DEFENSIVE_ROTATION", beta_60d=0.35
        )
        self.assertTrue(defensive_gate["triggered"])
        self.assertFalse(defensive_gate["enforce_downgrade"])
        self.assertTrue(defensive_gate["exempted_low_beta"])

        domestic_gate = acs.evaluate_preopen_direct_entry_gate(
            local_semi_shock, transmission_type="DOMESTIC_INSULATED", beta_60d=0.45
        )
        self.assertFalse(domestic_gate["enforce_downgrade"])
        self.assertTrue(domestic_gate["exempted_low_beta"])

        global_crash = {"sox_change_pct": -4.0, "vix_close": 31.5}
        crash_defensive = acs.evaluate_preopen_direct_entry_gate(
            global_crash, transmission_type="DEFENSIVE_ROTATION", beta_60d=0.30
        )
        self.assertTrue(crash_defensive["global_meltdown"])
        self.assertTrue(crash_defensive["enforce_downgrade"])
        self.assertFalse(crash_defensive["exempted_low_beta"])


class TestSignalAuditMorningVerdicts(unittest.TestCase):
    def test_record_and_summarize_counterfactual_veto(self) -> None:
        today_str = datetime.now().strftime("%Y-%m-%d")
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "signal_audit.db"
            store = sas.SignalAuditStore(db_path)
            for sid, sname, close_p, tp1, sl in (
                ("2330", "台積電", 1050.0, 1120.0, 1000.0),
                ("2454", "聯發科", 1300.0, 1400.0, 1240.0),
            ):
                store.record_signal(
                    {
                        "signal_date": today_str,
                        "strategy_id": "alignment_2130",
                        "pick_category": "TOP_PICK",
                        "stock_id": sid,
                        "stock_name": sname,
                        "scanner_signal_type": "PERFECT_ALIGNMENT",
                        "ai_verdict_grade": "A",
                        "execution_strategy_type": "STYLE_B_PULLBACK",
                        "close_t": close_p,
                        "chase_limit_price": close_p * 1.015,
                        "hard_stop_loss": sl,
                        "tp1_price": tp1,
                        "deterministic_rr_ratio": 1.6,
                    }
                )

            upd = sas.record_morning_pick_verdicts(
                db_path,
                today_str,
                [
                    {
                        "stock_no": "2330",
                        "source_strategy": "alignment_2130",
                        "morning_verdict": "VETO_WATCH",
                        "adjusted_allocation_pct": 0.0,
                        "overnight_impact_rationale": "隔夜 ADR 重挫",
                    },
                    {
                        "stock_no": "2454",
                        "source_strategy": "alignment_2130",
                        "morning_verdict": "EXECUTE",
                        "adjusted_allocation_pct": 20.0,
                        "overnight_impact_rationale": "維持原劇本",
                    },
                ],
            )
            self.assertEqual(upd, 2)

            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            conn.execute(
                "UPDATE signal_audit_log SET outcome_status_10d = ?, net_return_10d_pct = ?, bars_elapsed = 10 WHERE stock_id = '2330'",
                (sas.OUTCOME_STOP, -5.2),
            )
            conn.execute(
                "UPDATE signal_audit_log SET outcome_status_10d = ?, net_return_10d_pct = ?, bars_elapsed = 10 WHERE stock_id = '2454'",
                (sas.OUTCOME_TP1, 7.1),
            )
            conn.commit()
            conn.close()

            memo = sas.build_recent_audit_calibration_memo(db_path, strategy_id="alignment_2130", lookback_days=30)
            self.assertIn("VETO 反事實追蹤", memo)
            self.assertIn("訊號級理論表現，非實盤損益", memo)
            self.assertIn("避開停損 1 檔", memo)


class TestMorningBriefEngineAndGuardrails(unittest.TestCase):
    def test_batch_flag_defaults_and_timeout_4500s(self) -> None:
        self.assertEqual(tps.DEFAULT_MORNING_BRIEF_BATCH_TIMEOUT_SECONDS, 4500.0)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MORNING_BRIEF_USE_VERTEX_BATCH", None)
            self.assertTrue(tps._resolve_morning_brief_use_batch())
            self.assertFalse(tps._resolve_morning_brief_use_batch(False))
            os.environ["MORNING_BRIEF_USE_VERTEX_BATCH"] = "false"
            self.assertFalse(tps._resolve_morning_brief_use_batch())
            self.assertTrue(tps._resolve_morning_brief_use_batch(True))

    def test_monday_picks_from_friday_and_stale_expiry(self) -> None:
        monday = date(2026, 12, 7)  # Monday
        latest_tw = tps._resolve_latest_tw_trade_date(monday)
        self.assertEqual(latest_tw, "2026-12-04")  # Friday

        bundle = {
            "ai_daily_picks": [
                {
                    "scan_date": "2026-12-04",
                    "category": "TOP_PICK",
                    "stock_id": "2382",
                    "stock_name": "廣達",
                    "sub_industry": "AI伺服器",
                    "close_price": 300.0,
                    "Allocation_Weight_Pct": 25.0,
                    "Execution_Playbook": "STAGED_PULLBACK",
                    "Tier1_Entry_Plan": "295.0",
                    "Tier2_Entry_Plan": "288.0",
                },
                {
                    "scan_date": "2026-12-04",
                    "category": "TOP_PICK",
                    "stock_id": "3231",
                    "stock_name": "緯創",
                    "sub_industry": "AI伺服器",
                    "close_price": 115.0,
                    "Allocation_Weight_Pct": 20.0,
                },
            ],
            "rebound_watchlist": [
                {
                    "scan_date": "2026-12-02",  # Stale!
                    "stock_id": "4904",
                    "stock_name": "遠傳",
                    "Audit_Grade": "B+",
                    "Allocation_Weight_Pct": 15.0,
                    "Ideal_Buy_Or_Ref": "90.0",
                }
            ],
        }
        res = tps.extract_valid_fresh_picks(bundle, eval_date=monday)
        self.assertEqual(len(res["valid_picks"]), 2)
        self.assertEqual(len(res["stale_picks"]), 1)
        self.assertEqual(res["stale_picks"][0]["stock_no"], "4904")
        self.assertEqual(res["stale_picks"][0]["morning_verdict"], "STALE_EXPIRED")
        self.assertTrue(any("AI伺服器" in p for p in res["same_sub_industry_pairs"]))

    def test_us_holiday_notice_and_active_swing_pool_cap(self) -> None:
        notice = tps._build_us_holiday_notice({"us_as_of_date": "2026-12-04"}, "2026-12-08")
        self.assertIn("美股休市防重複計價提醒", notice)
        self.assertEqual(tps._build_us_holiday_notice({"us_as_of_date": "2026-12-08"}, "2026-12-08"), "")

        picks = [
            {
                "stock_no": "2382",
                "stock_name": "廣達",
                "source_strategy": "alignment_2130",
                "strategy_label": "順勢",
                "scan_date": "2026-12-08",
                "generated_at": "2026-12-08T21:40:00+08:00",
                "sub_industry": "AI伺服器",
                "beta_60d": 1.2,
                "close_ref": 300.0,
                "limit_up_price": 330.0,
                "limit_down_price": 270.0,
                "audit_grade": "A",
                "execution_playbook": "STAGED_PULLBACK",
                "execution_playbook_label": "回檔分批",
                "tranches": [{"tranche_no": 1, "limit_price_twd": 295.0, "weight_pct": 50.0, "orderability_today": {"status": "READY"}}],
                "total_tiers": 1,
                "allocation_weight_pct": 30.0,
                "chase_limit_price": 302.0,
                "tp1_price": 325.0,
                "tp1_basis": "前高",
                "sl_price": 280.0,
                "sl_basis": "17MA下",
            }
        ]
        # Tracked swing = 400k, available cash = 600k -> swing pool = 1M (40% + 30% = 70% > yellow cap 55%)
        dossier = tps.build_fresh_top_picks_dossier(
            picks,
            eval_date=date(2026, 12, 9),
            macro_ctx={"us_as_of_date": "2026-12-08"},
            tracked_stock_mv=400_000.0,
            available_cash_twd=600_000.0,
            tw_regime={"light": "🟡黃燈"},
            fetch_overnight_news=False,
        )
        self.assertIn("1,000,000", dossier)
        self.assertIn("70.0%", dossier)
        self.assertIn("超過 🟡黃燈 波段池建議上限", dossier)

    def test_anti_early_exit_one_third_vs_standard_trim(self) -> None:
        trim_plan = tps.compute_style_b_trim_plan(6000)
        self.assertEqual(trim_plan["trim_qty"], 3000)
        self.assertEqual(trim_plan["trim_one_third_qty"], 2000)
        self.assertEqual(trim_plan["remain_two_thirds_qty"], 4000)

        strong = tps.compute_anti_early_exit_profile(
            cur_price=110.0,
            ma17=105.0,
            ma17_slope5_pct=1.2,
            trust_5d_lots=350.0,
            three_inst_5d_lots=420.0,
            is_climax_sell_bar=False,
            macro_tone="🟢 多頭",
            beta_60d=1.0,
            trim_plan=trim_plan,
        )
        self.assertEqual(strong["mode"], "STRONG_ONE_THIRD")
        self.assertEqual(strong["passed_count"], 4)

        climax = tps.compute_anti_early_exit_profile(
            cur_price=110.0,
            ma17=105.0,
            ma17_slope5_pct=1.2,
            trust_5d_lots=350.0,
            three_inst_5d_lots=420.0,
            is_climax_sell_bar=True,
            macro_tone="🟢 多頭",
            beta_60d=1.0,
            trim_plan=trim_plan,
        )
        self.assertEqual(climax["mode"], "STANDARD_TRIM")
        self.assertTrue(any("爆量" in rf for rf in climax["red_flags"]))

    def test_three_deterministic_post_guardrails(self) -> None:
        valid_picks = [
            {
                "stock_no": "2382",
                "stock_name": "廣達",
                "source_strategy": "alignment_2130",
                "execution_playbook": "DIRECT_MARKET_ENTRY",
                "total_tiers": 1,
                "tranches": [{"tranche_no": 1, "limit_price_twd": 300.0}],
                "chase_limit_price": 300.0,
                "limit_down_price": 270.0,
                "support_price": 290.0,
                "ma17": 292.0,
                "beta_60d": 1.3,
                "overnight_sensitivity": {"transmission_type": "HIGH_TECH_BETA"},
            },
            {
                "stock_no": "4904",
                "stock_name": "遠傳",
                "source_strategy": "rebound_2200",
                "execution_playbook": "DIRECT_MARKET_ENTRY",
                "total_tiers": 1,
                "tranches": [{"tranche_no": 1, "limit_price_twd": 90.0}],
                "limit_down_price": 81.0,
                "beta_60d": 0.35,
                "overnight_sensitivity": {"transmission_type": "DEFENSIVE_ROTATION"},
            },
            {
                "stock_no": "3231",
                "stock_name": "緯創",
                "source_strategy": "alignment_2130",
                "execution_playbook": "STAGED_PULLBACK",
                "total_tiers": 2,
                "tranches": [{"tranche_no": 1, "limit_price_twd": 115.0}, {"tranche_no": 2, "limit_price_twd": 110.0}],
                "beta_60d": 1.1,
                "overnight_sensitivity": {"transmission_type": "HIGH_TECH_BETA"},
            },
        ]
        raw_verdicts = [
            {
                "stock_no": "2382",
                "morning_verdict": "EXECUTE",
                "adjusted_allocation_pct": 20.0,
                "recommended_entry_price_twd": 305.0,  # >= orig_T1=300 -> must clamp down!
                "adjusted_entry_instruction": "開盤買",
                "overnight_impact_rationale": "AI 誤給開盤買進",
            },
            {
                "stock_no": "4904",
                "morning_verdict": "EXECUTE",
                "adjusted_allocation_pct": 25.0,
                "recommended_entry_price_twd": 90.0,
                "adjusted_entry_instruction": "防禦輪動照執行",
                "overnight_impact_rationale": "電信股受費半影響極低",
            },
        ]
        macro = {"sox_change_pct": -3.1, "vix_close": 22.0}
        guarded = tps.normalize_and_guard_pick_verdicts(valid_picks, raw_verdicts, macro_context=macro)

        g2382 = guarded["2382"]
        self.assertEqual(g2382["morning_verdict"], "DOWNGRADE_DEEP")
        self.assertIsNotNone(g2382["recommended_entry_price_twd"])
        self.assertLess(g2382["recommended_entry_price_twd"], 300.0)
        self.assertGreaterEqual(g2382["recommended_entry_price_twd"], 270.0)
        self.assertTrue(g2382["order_ticket_eligible"])

        g4904 = guarded["4904"]
        self.assertEqual(g4904["morning_verdict"], "EXECUTE")
        self.assertTrue(g4904["order_ticket_eligible"])

        g3231 = guarded["3231"]
        self.assertEqual(g3231["morning_verdict"], "UNVERIFIED_MANUAL_CHECK")
        self.assertEqual(g3231["adjusted_allocation_pct"], 0.0)
        self.assertFalse(g3231["order_ticket_eligible"])

    def test_three_day_verdict_lookback_preserves_allocation_and_entry_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reports_dir = Path(tmp)
            msp.save_morning_brief_state(
                reports_dir,
                trade_date="2026-12-07",
                headline_summary="2026-12-07 morning",
                full_markdown="# Brief",
                decisions_by_sno={},
                pick_verdicts={
                    "2382": {
                        "stock_no": "2382",
                        "morning_verdict": "DOWNGRADE_DEEP",
                        "verdict_label": "🟡 隔夜偏空・降檔改掛深支撐",
                        "adjusted_allocation_pct": 15.0,
                        "adjusted_entry_instruction": "改掛 T2 深支撐 290 元",
                        "overnight_impact_rationale": "費半拉回改等 T2",
                    }
                },
            )
            found = tps._lookup_recent_morning_verdict(reports_dir, "2382", "2026-12-09")
            self.assertIsNotNone(found)
            self.assertEqual(found[0], "2026-12-07")

            # New holding fills on 2026-12-08 (Day 2 after 2026-12-07 morning verdict) -> auto-binds new card
            updated, _, _ = tps.reconcile_position_memory(
                existing_memory_rows=[],
                holdings_rows=[
                    {
                        "stock_no": "2382",
                        "stock_name": "廣達",
                        "qty": 1000,
                        "avg_cost_price": 290.0,
                        "current_price": 292.0,
                        "market_value": 292000,
                    }
                ],
                statement_records=[
                    {
                        "trade_date": "2026-12-08",
                        "order_no": "ORD1",
                        "stock_no": "2382",
                        "action": "BUY",
                        "filled_qty": 1000,
                        "filled_price": 290.0,
                    }
                ],
                settlement_records=[],
                picks_bundle={
                    "ai_daily_picks": [
                        {
                            "scan_date": "2026-12-06",
                            "category": "TOP_PICK",
                            "stock_id": "2382",
                            "stock_name": "廣達",
                            "close_price": 300.0,
                            "TP1_Target_Or_POC": 325.0,
                            "TP2_Target_Price": 345.0,
                            "Hard_Stop_Loss": 275.0,
                            "Allocation_Weight_Pct": 25.0,
                            "Execution_Playbook": "STAGED_PULLBACK",
                            "Tier1_Entry_Plan": "298.0",
                            "Tier2_Entry_Plan": "290.0",
                        }
                    ]
                },
                public_cache={},
                as_of=date(2026, 12, 9),
                updated_at="2026-12-09T07:30:00+08:00",
                reports_dir=reports_dir,
                is_pre_market=True,
            )
            mem = updated[0]
            self.assertEqual(float(mem["Allocation_Weight_Pct"]), 25.0)
            self.assertIn("[2026-12-08 建倉]", mem["recent_battle_log"])
            self.assertIn("[2026-12-07 晨報終審]", mem["recent_battle_log"])
            self.assertIn("仲裁建議 15.0%", mem["recent_battle_log"])

    def test_state_d_zero_token_when_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_core = {
                "holdings_rows": [],
                "existing_memories": [],
                "combined_statements": [],
                "combined_settlements": [],
                "picks_bundle": {},
                "public_cache": {},
                "tech_map": {},
                "market_regime": {"light": "🟡黃燈", "date": "2026-12-08"},
                "now_iso": "2026-12-09T07:30:00+08:00",
            }
            with patch.object(tps, "_sync_taishin_core_accounting", return_value=fake_core):
                res = tps.run_morning_brief(
                    client=_FakeTaishinClient(),
                    sheet_mgr=None,
                    as_of=date(2026, 12, 9),
                    run_ai=True,
                    post_discord=False,
                    dry_run=True,
                    reports_dir=Path(tmp),
                    macro_context_override={"us_as_of_date": "2026-12-08"},
                    picks_bundle_override={},
                )
            self.assertEqual(res["morning_mode"], "ZERO_TOKEN_WATCH")
            self.assertFalse(res["ai_called"])


class TestMyStockPublisherVerdictIntegration(unittest.TestCase):
    def test_bundle_exposes_verdicts_ticket_blocking_and_downgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            picks_bundle = {
                "ai_daily_picks": [
                    {
                        "scan_date": "2026-12-08",
                        "category": "TOP_PICK",
                        "stock_id": "2330",
                        "stock_name": "台積電",
                        "sub_industry": "晶圓代工",
                        "close_price": 1050.0,
                        "Allocation_Weight_Pct": 25.0,
                        "Execution_Playbook": "STAGED_PULLBACK",
                        "Tier1_Entry_Plan": "1040.0",
                        "Tier2_Entry_Plan": "1015.0",
                        "TP1_Target_Or_POC": "1120.0",
                        "Hard_Stop_Loss": "990.0",
                    },
                    {
                        "scan_date": "2026-12-08",
                        "category": "TOP_PICK",
                        "stock_id": "2382",
                        "stock_name": "廣達",
                        "sub_industry": "AI伺服器",
                        "close_price": 300.0,
                        "Allocation_Weight_Pct": 20.0,
                        "Execution_Playbook": "DIRECT_MARKET_ENTRY",
                        "Entry_Tranches_Json": json.dumps(
                            [{"tranche_no": 1, "order_type": "OPEN_OR_LIMIT", "limit_price_twd": 300.0, "weight_pct": 100.0}]
                        ),
                        "TP1_Target_Or_POC": "335.0",
                        "Hard_Stop_Loss": "282.0",
                    },
                    {
                        "scan_date": "2026-12-08",
                        "category": "TOP_PICK",
                        "stock_id": "3231",
                        "stock_name": "緯創",
                        "sub_industry": "AI伺服器",
                        "close_price": 115.0,
                        "Allocation_Weight_Pct": 15.0,
                        "Execution_Playbook": "STAGED_PULLBACK",
                        "Tier1_Entry_Plan": "114.0",
                        "Tier2_Entry_Plan": "110.0",
                        "TP1_Target_Or_POC": "126.0",
                        "Hard_Stop_Loss": "106.0",
                    },
                ],
                "rebound_watchlist": [],
            }
            pick_verdicts = {
                "2330": {
                    "stock_no": "2330",
                    "morning_verdict": "VETO_WATCH",
                    "verdict_label": "🛑 隔夜重大利空推翻・轉持續觀望",
                    "adjusted_allocation_pct": 0.0,
                    "overnight_impact_rationale": "隔夜 ADR 重挫且爆出利空",
                    "order_ticket_eligible": False,
                },
                "2382": {
                    "stock_no": "2382",
                    "morning_verdict": "DOWNGRADE_DEEP",
                    "verdict_label": "🟡 隔夜偏空・降檔改掛深支撐",
                    "adjusted_allocation_pct": 15.0,
                    "recommended_entry_price_twd": 289.0,
                    "adjusted_entry_instruction": "改掛 289 元深支撐",
                    "overnight_impact_rationale": "費半收黑降檔接回",
                    "order_ticket_eligible": True,
                },
                "3231": {
                    "stock_no": "3231",
                    "morning_verdict": "UNVERIFIED_MANUAL_CHECK",
                    "verdict_label": "⚠️ 隔夜未覆核・請人工檢視戰略書確認",
                    "adjusted_allocation_pct": 0.0,
                    "overnight_impact_rationale": "Stage 2 漏萃鎖定",
                    "order_ticket_eligible": False,
                },
            }

            msp.save_morning_brief_state(
                root,
                trade_date=date(2026, 12, 9),
                headline_summary="07:30 雙軌總綱",
                full_markdown="# 盤前戰略書",
                decisions_by_sno={
                    "4904": {
                        "stock_no": "4904",
                        "ai_action_tag": "🟢 達標防賣飛・1/3 鎖利",
                        "anti_early_exit_mode": "STRONG_ONE_THIRD",
                        "red_flag_warning": "",
                    }
                },
                pick_verdicts=pick_verdicts,
                portfolio_exposure_directive="控管波段曝險 <= 55%",
                morning_mode="UNIFIED",
            )
            self.assertTrue((root / ".state" / msp.MORNING_STATE_FILENAME).is_file())
            self.assertTrue((root / "daily" / "2026-12-09_morning_brief_state.json").is_file())

            bundle = msp.build_my_stock_bundles(
                phase="MORNING_BRIEF",
                trade_date=date(2026, 12, 9),
                holdings_rows=[
                    {
                        "stock_no": "4904",
                        "stock_name": "遠傳",
                        "qty": 3000,
                        "avg_cost_price": 86.0,
                        "current_price": 94.0,
                        "market_value": 282000,
                        "cost_basis": 258000,
                    }
                ],
                memory_rows=[
                    {
                        "position_id": "4904_20261120",
                        "stock_no": "4904",
                        "stock_name": "遠傳",
                        "status": "OPEN",
                        "opened_date": "2026-11-20",
                        "initial_qty": 3000,
                        "current_qty": 3000,
                        "avg_cost_price": 86.0,
                        "initial_tp1": 94.0,
                        "initial_tp2": 99.0,
                        "initial_sl": 82.0,
                        "trailing_stop": 84.0,
                    }
                ],
                statement_rows=[],
                settlement_rows=[],
                dca_rows=[],
                tech_map={"4904": {"close": 94.0, "ma17": 89.0, "ma17_slope5_pct": 0.8}},
                market_regime={"light": "🟡黃燈", "date": "2026-12-08"},
                picks_bundle=picks_bundle,
                reports_dir=root,
            )

            latest = bundle["latest"]
            ov = latest["morning_brief_overview"]
            self.assertEqual(ov["morning_mode"], "UNIFIED")
            self.assertEqual(ov["portfolio_exposure_directive"], "控管波段曝險 <= 55%")
            self.assertEqual(latest["holdings"][0]["anti_early_exit_mode"], "STRONG_ONE_THIRD")

            opp_by_id = {o["stock_id"]: o for o in latest["opportunity_pool"]}
            self.assertFalse(opp_by_id["2330"]["order_ticket_eligible"])
            self.assertFalse(opp_by_id["3231"]["order_ticket_eligible"])
            self.assertTrue(opp_by_id["2382"]["order_ticket_eligible"])
            self.assertEqual(opp_by_id["2382"]["adjusted_allocation_pct"], 15.0)
            self.assertEqual(len(opp_by_id["2382"]["order_tranches"]), 1)
            self.assertEqual(opp_by_id["2382"]["order_tranches"][0]["limit_price_twd"], 289.0)


if __name__ == "__main__":
    unittest.main()
