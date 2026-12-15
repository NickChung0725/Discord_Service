"""Offline unit tests for custom /stock_ai committee pipeline and portal custom_reports."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd

from quant import alignment_ai_picker as picker
from services import portal_publisher


class TestCustomCommitteeGuardrails(unittest.TestCase):
    def test_cio_portfolio_constraints_relaxes_sector_weight_cap_in_custom_mode(self) -> None:
        # 紅燈時同產業標準上限 15%；自選模式 enforce_sector_weight_cap=False 不應把第 2、3 檔金控歸零
        picks = [
            {
                "rank": 1,
                "stock_id": "2886",
                "sector": "金控",
                "entry_zone_and_trigger": "資金權重 10%",
                "audit": {"Allocation_Weight_Pct": 10, "Execution_Tactic": "TWO_TIER_CORE", "Guard_Notes": []},
            },
            {
                "rank": 2,
                "stock_id": "2884",
                "sector": "金控",
                "entry_zone_and_trigger": "資金權重 10%",
                "audit": {"Allocation_Weight_Pct": 10, "Execution_Tactic": "TWO_TIER_CORE", "Guard_Notes": []},
            },
            {
                "rank": 3,
                "stock_id": "2891",
                "sector": "金控",
                "entry_zone_and_trigger": "資金權重 10%",
                "audit": {"Allocation_Weight_Pct": 10, "Execution_Tactic": "TWO_TIER_CORE", "Guard_Notes": []},
            },
        ]
        audits = {p["stock_id"]: p["audit"] for p in picks}
        tax = {
            sid: {"canonical_sector_key": "FIN_HOLDING", "sub_industry": "金控", "official_industry": "金融保險業"}
            for sid in ("2886", "2884", "2891")
        }

        out = picker.enforce_cio_portfolio_constraints(
            picks,
            audits,
            recommended_total_exposure_pct=40,
            market_light="🔴紅燈",
            taxonomy_records=tax,
            enforce_sector_weight_cap=False,
        )
        weights = [p["audit"]["Allocation_Weight_Pct"] for p in out]
        self.assertEqual(weights, [10, 10, 10])
        self.assertTrue(any("同產業" in n for n in out[1]["audit"]["Guard_Notes"]))
        self.assertNotEqual(out[1]["audit"]["Execution_Tactic"], "WAIT_OBSERVE")

    def test_single_fastpath_low_score_returns_caution_grade(self) -> None:
        grade = picker._resolve_single_fastpath_quality_grade(
            {"stock_id": "2330", "stock_name": "台積電", "sub_industry": "晶圓代工"},
            {"score": 52, "trade_plan": {"tactical_type": "觀望避開"}},
            52.0,
        )
        self.assertEqual(grade, "B_TIER_CAUTION")

    def test_load_custom_prices_uses_csv_and_finmind_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            daily_dir = Path(tmp) / "daily"
            daily_dir.mkdir(parents=True, exist_ok=True)
            csv_df = pd.DataFrame(
                [
                    {"stock_id": "2330", "date": "2026-12-15", "open": 1040, "max": 1060, "min": 1035, "close": 1055, "Trading_Volume": 20000000},
                    {"stock_id": "TAIEX", "date": "2026-12-15", "open": 22800, "max": 23000, "min": 22750, "close": 22950, "Trading_Volume": 0},
                ]
            )
            csv_df.to_csv(daily_dir / "2026-12-15_prices.csv", index=False)

            mock_loader = MagicMock()
            mock_loader.taiwan_stock_daily.return_value = pd.DataFrame(
                [{"date": "2026-12-15", "open": 1300, "max": 1330, "min": 1295, "close": 1320, "Trading_Volume": 5000000}]
            )

            cfg = {"market_lake_db_path": str(Path(tmp) / "missing_lake.sqlite3"), "market_benchmark_id": "TAIEX"}
            df = picker.load_custom_prices_dataframe(
                ["2330", "2454"],
                target_date=date(2026, 12, 15),
                daily_dir=daily_dir,
                config=cfg,
                loader=mock_loader,
            )
            sids = set(df["stock_id"].unique())
            self.assertIn("2330", sids)
            self.assertIn("2454", sids)
            self.assertIn("TAIEX", sids)
            mock_loader.taiwan_stock_daily.assert_called_once()


class TestCustomCommitteeIsolation(unittest.IsolatedAsyncioTestCase):
    async def test_custom_mode_skips_personal_exposure_and_audit_and_bypasses_low_score_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            daily_dir = Path(tmp) / "daily"
            daily_dir.mkdir(parents=True, exist_ok=True)
            analyzed = pd.DataFrame(
                [
                    {
                        "stock_id": "2498",
                        "stock_name": "宏達電",
                        "industry_category": "通信網路業",
                        "sub_industry": "AR/VR",
                        "close": 50.0,
                        "MA3": 49.5,
                        "MA17": 51.0,
                        "MA45": 52.0,
                        "MA117": 53.0,
                        "MA189": 54.0,
                        "vol_lots": 5000,
                        "vol_ma5_lots": 4000,
                        "vol_ma20_lots": 3500,
                        "vol_status": "正常",
                        "signal": "自選健診｜空頭排列弱勢",
                    }
                ]
            )
            prices_df = pd.DataFrame(
                [
                    {"stock_id": "2498", "date": f"2026-11-{d:02d}", "open": 50.0, "max": 51.0, "min": 49.0, "close": 50.0, "Trading_Volume": 5000000}
                    for d in range(1, 25)
                ]
            )
            stage1_results = {
                "2498": {
                    "snapshot": "本業虧損",
                    "summary": json.dumps(
                        {
                            "score": 45,
                            "verdict": "基本面偏弱",
                            "risks": ["連續虧損"],
                            "trade_plan": {"tactical_type": "觀望避開", "invalidation": "破前低"},
                        },
                        ensure_ascii=False,
                    ),
                }
            }

            red_team_called = False
            cio_called = False
            captured_blocks: list[str] = []

            async def _fake_rt(blocks, **kwargs):
                nonlocal red_team_called
                red_team_called = True
                captured_blocks.extend(blocks)
                return MagicMock(
                    text=json.dumps(
                        {
                            "macro_risk_assessment": "大盤震盪",
                            "stock_challenges": [
                                {
                                    "stock_id": "2498",
                                    "stock_name": "宏達電",
                                    "assumption_stress_test": "本業虧損未改善",
                                    "key_objections": ["基本面虧損"],
                                    "timing_and_unfilled_diagnosis": "空頭格局不宜接刀",
                                    "timing_regime": "FALLING_KNIFE_OR_DISTRIBUTION",
                                    "recommended_playbook_challenge": "VETO_DEMOTE",
                                    "kill_switch_severity": "CRITICAL",
                                }
                            ],
                        },
                        ensure_ascii=False,
                    )
                )

            async def _fake_cio(blocks, **kwargs):
                nonlocal cio_called
                cio_called = True
                return MagicMock(
                    model_version="gemini-4-neon",
                    text=json.dumps(
                        {
                            "market_comment": "弱勢股建議避開",
                            "market_light": "🟡黃燈",
                            "recommended_total_exposure_pct": 30,
                            "strategic_picks": [
                                {
                                    "stock_id": "2498",
                                    "stock_name": "宏達電",
                                    "sector": "AR/VR",
                                    "public_tech_and_chip_diagnosis": "均線空頭排列",
                                    "debate_resolution": {
                                        "red_team_stance": "VETO_CONCEDE",
                                        "cio_ruling": "基本面與技術面皆弱，同意紅軍否決。",
                                    },
                                    "execution_playbook": "VETO_DEMOTE",
                                    "playbook_rationale": "不宜進場",
                                    "tactical_type": "觀望避開",
                                    "entry_tranches": [],
                                    "chase_limit_price": 50.0,
                                    "target_price_1": 55.0,
                                    "target_price_1_basis": "前高",
                                    "stop_loss_price": 46.0,
                                    "stop_loss_basis": "前低",
                                    "invalidation_rule": "破前低",
                                    "rr_math_and_sizing_rationale": "不進場",
                                    "veto_target_bucket": "avoid",
                                    "score": 40,
                                }
                            ],
                            "final_ranking_and_allocation": [
                                {"stock_id": "2498", "rank": 1, "allocation_weight_pct": 0, "sizing_note": "避開"}
                            ],
                        },
                        ensure_ascii=False,
                    ),
                )

            mock_cache = MagicMock()
            mock_cache.get_daily_chip_history.return_value = pd.DataFrame()
            mock_analyzer = MagicMock()

            with (
                patch("taishin_portfolio_service.load_portfolio_exposure_inputs") as mock_load_personal,
                patch("services.news_intel_service.get_earnings_call_intel", return_value=None),
                patch.object(picker, "run_red_team_challenge", side_effect=_fake_rt),
                patch.object(picker, "run_strategic_entry_planner", side_effect=_fake_cio),
                patch.object(picker, "_record_v62_decision_signals") as mock_audit,
            ):
                decision, _, _, _ = await picker.execute_v61_quality_and_strategic_pipeline(
                    analyzed,
                    {"enable_signal_audit": True, "market_benchmark_id": "TAIEX"},
                    target_date=date(2026, 12, 15),
                    daily_dir=daily_dir,
                    cache=mock_cache,
                    analyzer=mock_analyzer,
                    stage1_results=stage1_results,
                    market_regime={"light": "🟡黃燈", "summary": "🟡黃燈"},
                    max_top=1,
                    model="gemini-4-neon",
                    use_vertex_batch=False,
                    poll_interval=1.0,
                    selection_mode="custom",
                    dry_run=False,
                    prices_override=prices_df,
                    enforce_sector_cap_enabled=False,
                    enforce_sector_weight_cap=False,
                    include_personal_exposure=False,
                    bypass_single_low_score_gate=True,
                    record_signal_audit=False,
                    task_type_prefix="STOCK_AI",
                )

            mock_load_personal.assert_not_called()
            mock_audit.assert_not_called()
            self.assertTrue(red_team_called)
            self.assertTrue(cio_called)
            self.assertTrue(any("B_TIER_CAUTION" in b for b in captured_blocks))
            self.assertTrue(any("單股基本面體質分偏低" in b for b in captured_blocks))
            self.assertEqual(len(decision["top_picks"]), 0)
            self.assertEqual(len(decision["avoid"]), 1)
            self.assertEqual(decision["avoid"][0]["stock_id"], "2498")


class TestPortalCustomReportsPackaging(unittest.TestCase):
    def test_custom_reports_bundled_without_polluting_daily_or_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "finmind_reports"
            payload = {
                "run_id": "20261215_151000_2330_2454",
                "date": "2026-12-15",
                "created_at": "2026-12-15 15:10:00",
                "online_mode": True,
                "elapsed_seconds": 45.2,
                "stock_ids": ["2330", "2454"],
                "market_regime": {"light": "🟡黃燈", "status": "震盪"},
                "portfolio_model_version": "gemini-4-neon",
                "candidate_rows": {
                    "2330": {"stock_id": "2330", "stock_name": "台積電", "sector": "晶圓代工", "close": 1055.0},
                    "2454": {"stock_id": "2454", "stock_name": "聯發科", "sector": "IC設計", "close": 1320.0},
                },
                "stage1_summaries": {
                    "2330": {"score": 88, "verdict": "基本面強勁", "highlights": ["毛利率走升"], "risks": [], "hard_warnings": []},
                    "2454": {"score": 76, "verdict": "穩健", "highlights": ["旗艦晶片放量"], "risks": ["乖離略大"], "hard_warnings": []},
                },
                "decision": {
                    "recommended_total_exposure_pct": 40,
                    "cross_stock_pk_reasoning": "2330 優於 2454。",
                    "market_comment": "黃燈分批布局。",
                    "top_picks": [
                        {
                            "rank": 1,
                            "stock_id": "2330",
                            "stock_name": "台積電",
                            "sector": "晶圓代工",
                            "score": 90,
                            "outlook_verdict": "高度可信",
                            "tactical_type": "二階防踏空",
                            "target_price_1": "1150",
                            "stop_loss_price": "985",
                            "bull_thesis": "AI 需求強勁",
                            "bear_case_and_invalidation": "破季線退場",
                            "audit": {
                                "Execution_Playbook": "TWO_TIER_CORE",
                                "Allocation_Weight_Pct": 25,
                                "Entry_Tranches": [
                                    {"tranche_no": 1, "order_type": "OPEN_OR_LIMIT", "limit_price_twd": 1050.0, "weight_pct": 50, "trigger_rationale": "底倉"},
                                    {"tranche_no": 2, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 1020.0, "weight_pct": 50, "trigger_rationale": "月線"},
                                ],
                                "TP1_Target_Or_POC": 1150.0,
                                "Hard_Stop_Loss": 985.0,
                                "RR_TP1": 2.1,
                                "Red_Team_Severity": "LOW",
                            },
                        }
                    ],
                    "watchlist": [{"stock_id": "2454", "stock_name": "聯發科", "reason": "等拉回", "red_team_severity": "MEDIUM"}],
                    "avoid": [],
                },
                "audit": {},
                "failures": [],
            }
            portal_publisher.save_custom_committee_report(payload, output_root=root)
            bundle = portal_publisher.build_portal_bundle(
                {"output_directory": str(root)},
                as_of=date(2026, 12, 15),
                output_root=root,
                audit_db_path=root / "missing_audit.db",
            )
            self.assertIn("data/custom_reports.json", bundle["files"])
            self.assertIn("data/custom/20261215_151000_2330_2454.json", bundle["files"])
            self.assertEqual(bundle["keep_custom_run_ids"], ["20261215_151000_2330_2454"])
            # 不污染每日策略清單
            self.assertEqual(bundle["daily_payloads"], {})
            # 搜尋索引帶入 run_id 供點擊跳轉
            search_idx = bundle["manifest"]["stock_search_index"]
            self.assertIn("2330", search_idx)
            app = search_idx["2330"]["appearances"][0]
            self.assertEqual(app["strategy_id"], "manual_stock_ai")
            self.assertEqual(app["run_id"], "20261215_151000_2330_2454")

            custom_detail = json.loads(bundle["files"]["data/custom/20261215_151000_2330_2454.json"].decode("utf-8"))
            self.assertEqual(len(custom_detail["comparison_rows"]), 2)
            self.assertEqual(custom_detail["execution_mode_label"], "即時模式")


if __name__ == "__main__":
    unittest.main()
