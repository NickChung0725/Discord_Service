"""Tests for the 2026-12-11 risk-cap & overnight-contract upgrade:
1. Single numeric regime exposure cap (night CIO clamp + pre-market cross-pool trim by AI priority).
2. Structured overnight veto contract evaluation and record-only `override` flag.
3. Override premise pinned into the position memory card's invalidation rule.
"""

from __future__ import annotations

from contextlib import closing
from datetime import date
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

_ROOT = Path(__file__).resolve().parent.parent
for _sub in (_ROOT, _ROOT / "services", _ROOT / "quant", _ROOT / "taishin"):
    if str(_sub) not in sys.path:
        sys.path.insert(0, str(_sub))

import ai_committee_schemas as acs  # noqa: E402


MACRO_1211 = {
    "quotes": {
        "SOX": {"price": 8794.94, "change_pct": -4.69},
        "SP500": {"price": 7046.57, "change_pct": -2.91},
        "TSM": {"price": 324.26, "change_pct": -5.03},
        "EWT": {"price": 83.20, "change_pct": -5.31},
        "VIX": {"price": 26.23, "change_pct": 26.53},
        "TNX": {"price": 4.93, "change_pct": -0.16},
        "USDTWD": {"price": 33.03, "change_pct": 0.23},
    }
}


def _pick(sno: str, name: str, strat: str, weight: float, sub: str = "金控與商業銀行", **extra) -> dict:
    base = {
        "stock_no": sno,
        "stock_name": name,
        "source_strategy": strat,
        "sub_industry": sub,
        "execution_playbook": "SINGLE_SNIPER_PULLBACK",
        "tranches": [{"tranche_no": 1, "limit_price_twd": 35.35, "weight_pct": 100}],
        "total_tiers": 1,
        "allocation_weight_pct": weight,
        "close_ref": 36.25,
        "limit_down_price": 32.65,
        "beta_60d": 0.44,
        "overnight_sensitivity": {
            "transmission_type": "DEFENSIVE_ROTATION",
            "veto_triggers": [{"factor": "SP500", "op": "<=", "threshold": -1.5}],
        },
        "raw_row": {},
    }
    base.update(extra)
    return base


def _verdict(sno: str, verdict: str, alloc: float, rank: int | None = None, rationale: str = "") -> dict:
    return {
        "stock_no": sno,
        "morning_verdict": verdict,
        "adjusted_allocation_pct": alloc,
        "adjusted_entry_instruction": "依原劇本掛單",
        "overnight_impact_rationale": rationale or "隔夜衝擊判讀",
        "priority_rank": rank,
    }


class RegimeExposureCapsTests(unittest.TestCase):
    def test_upper_bound_parsing_and_light_fallback(self) -> None:
        trapped = acs.regime_exposure_caps({"light": "🔴紅燈", "recommended_max_exposure_pct": "<= 25%"})
        self.assertEqual((trapped["total_cap_pct"], trapped["sector_cap_pct"]), (25.0, 15.0))
        # 紅燈＋融資斷頭宣洩（系統設計之黃金坑分支）取區間上緣 50
        flush = acs.regime_exposure_caps({"light": "🔴紅燈", "recommended_max_exposure_pct": "35% ~ 50%"})
        self.assertEqual(flush["total_cap_pct"], 50.0)
        self.assertEqual(flush["source"], "regime")
        for light, cap in (("🔴紅燈", 25.0), ("🟡黃燈", 50.0), ("🟢綠燈", 80.0)):
            fb = acs.regime_exposure_caps({"light": light})
            self.assertEqual(fb["total_cap_pct"], cap)
            self.assertEqual(fb["source"], "light_fallback")

    def test_night_cio_total_exposure_clamped_to_regime(self) -> None:
        from alignment_ai_picker import resolve_effective_total_exposure_pct

        eff, note = resolve_effective_total_exposure_pct(40, {"light": "🔴紅燈", "recommended_max_exposure_pct": "<= 25%"})
        self.assertEqual(eff, 25)
        self.assertIn("40%", note)
        eff2, note2 = resolve_effective_total_exposure_pct(40, {"light": "🔴紅燈", "recommended_max_exposure_pct": "35% ~ 50%"})
        self.assertEqual((eff2, note2), (40, ""))
        eff3, note3 = resolve_effective_total_exposure_pct(None, {"light": "🟢綠燈"})
        self.assertEqual(eff3, 80)
        self.assertTrue(note3)


class CrossPoolCapTests(unittest.TestCase):
    def _run(self, picks, verdicts, regime, swing_pct=None, macro=None):
        from taishin_portfolio_service import enforce_cross_pool_exposure_caps, normalize_and_guard_pick_verdicts

        guarded = normalize_and_guard_pick_verdicts(picks, verdicts, macro_context=macro or {})
        return enforce_cross_pool_exposure_caps(guarded, picks, market_regime=regime, current_swing_pct=swing_pct)

    def test_same_sector_and_total_cap_trim_follows_ai_priority(self) -> None:
        picks = [
            _pick("2880", "華南金", "rebound_2200", 10),
            _pick("2892", "第一金", "rebound_2200", 10),
            _pick("2882", "國泰金", "alignment_2130", 12),
            _pick("2330", "台積電", "alignment_2130", 13, sub="晶圓代工"),
        ]
        verdicts = [
            _verdict("2880", "EXECUTE", 10, rank=4),
            _verdict("2892", "EXECUTE", 10, rank=1),
            _verdict("2882", "EXECUTE", 12, rank=2),
            _verdict("2330", "EXECUTE", 13, rank=3),
        ]
        out = self._run(picks, verdicts, {"light": "🔴紅燈", "recommended_max_exposure_pct": "<= 25%"})
        # 金控同產業 15%：第一金(優先1) 10 → 國泰金(優先2) 只剩 5 → 華南金(優先4) 歸零
        self.assertEqual(out["2892"]["adjusted_allocation_pct"], 10)
        self.assertEqual(out["2882"]["adjusted_allocation_pct"], 5)
        self.assertEqual(out["2880"]["adjusted_allocation_pct"], 0)
        self.assertEqual(out["2880"]["morning_verdict"], "SKIP_FULL_EXPOSURE")
        self.assertFalse(out["2880"]["order_ticket_eligible"])
        # 總曝險 25%：10 + 5 已用 15，台積電(優先3) 只剩 10
        self.assertEqual(out["2330"]["adjusted_allocation_pct"], 10)
        self.assertIn("總曝險", out["2330"]["cross_pool_cap_note"])
        total = sum(v["adjusted_allocation_pct"] for v in out.values())
        self.assertLessEqual(total, 25)

    def test_missing_priority_falls_back_to_night_weight_and_swing_exposure_deducted(self) -> None:
        picks = [
            _pick("2330", "台積電", "alignment_2130", 20, sub="晶圓代工"),
            _pick("2454", "聯發科", "alignment_2130", 15, sub="IC設計"),
        ]
        verdicts = [_verdict("2330", "EXECUTE", 20), _verdict("2454", "EXECUTE", 15)]
        out = self._run(picks, verdicts, {"light": "🟡黃燈"}, swing_pct=30.0)
        # 黃燈退回 50%，扣現有波段 30% 剩 20：夜間權重較大的台積電先拿滿 20，聯發科歸零
        self.assertEqual(out["2330"]["adjusted_allocation_pct"], 20)
        self.assertEqual(out["2454"]["adjusted_allocation_pct"], 0)
        self.assertEqual(out["2454"]["morning_verdict"], "SKIP_FULL_EXPOSURE")

    def test_veto_and_within_cap_untouched(self) -> None:
        picks = [_pick("2880", "華南金", "rebound_2200", 10), _pick("2892", "第一金", "rebound_2200", 10)]
        verdicts = [_verdict("2880", "VETO_WATCH", 0, rank=1), _verdict("2892", "EXECUTE", 10, rank=2)]
        out = self._run(picks, verdicts, {"light": "🔴紅燈", "recommended_max_exposure_pct": "<= 25%"})
        self.assertEqual(out["2880"]["morning_verdict"], "VETO_WATCH")
        self.assertEqual(out["2892"]["adjusted_allocation_pct"], 10)
        self.assertNotIn("cross_pool_cap_note", out["2892"])


class OvernightContractTests(unittest.TestCase):
    def test_1211_data_triggers_contract_and_formats_conditions(self) -> None:
        ov = {
            "transmission_type": "DEFENSIVE_ROTATION",
            "veto_triggers": [
                {"factor": "SP500", "op": "<=", "threshold": -1.5},
                {"factor": "VIX", "op": ">=", "threshold": 22},
                {"factor": "XLF", "op": "<=", "threshold": -2},  # 未監測指標：略過不報錯
            ],
            "news_condition": "隔夜金融股重大利空",
        }
        res = acs.evaluate_overnight_contract(ov, MACRO_1211)
        self.assertTrue(res["triggered"])
        self.assertEqual(len(res["checks"]), 2)
        self.assertIn("-2.91%", res["hit_summary"])
        self.assertIn("26.23", res["hit_summary"])
        text = acs.format_overnight_contract_conditions(ov)
        self.assertIn("標普500 <= -1.50%", text)
        self.assertIn("VIX >= 22.00", text)
        self.assertIn("隔夜金融股重大利空", text)

    def test_override_flag_record_only(self) -> None:
        from taishin_portfolio_service import normalize_and_guard_pick_verdicts

        picks = [_pick("2880", "華南金", "rebound_2200", 10), _pick("2892", "第一金", "rebound_2200", 10)]
        verdicts = [
            _verdict("2880", "EXECUTE", 10, rationale="雖觸發但屬低 Beta 金控，外資賣的是科技權值"),
            _verdict("2892", "VETO_WATCH", 0),
        ]
        out = normalize_and_guard_pick_verdicts(picks, verdicts, macro_context=MACRO_1211)
        self.assertTrue(out["2880"]["override"])
        self.assertEqual(out["2880"]["morning_verdict"], "EXECUTE")  # AI 裁決不被改動
        self.assertTrue(out["2892"]["overnight_contract_triggered"])
        self.assertFalse(out["2892"]["override"])

    def test_direct_entry_downgraded_by_gate_is_not_override(self) -> None:
        from taishin_portfolio_service import normalize_and_guard_pick_verdicts

        picks = [
            _pick(
                "2330",
                "台積電",
                "alignment_2130",
                10,
                sub="晶圓代工",
                execution_playbook="DIRECT_MARKET_ENTRY",
                beta_60d=1.2,
                overnight_sensitivity={
                    "transmission_type": "HIGH_TECH_BETA",
                    "veto_triggers": [{"factor": "SOX", "op": "<=", "threshold": -2.0}],
                },
            )
        ]
        out = normalize_and_guard_pick_verdicts(picks, [_verdict("2330", "EXECUTE", 10)], macro_context=MACRO_1211)
        self.assertEqual(out["2330"]["morning_verdict"], "DOWNGRADE_DEEP")
        self.assertTrue(out["2330"]["overnight_contract_triggered"])
        self.assertFalse(out["2330"]["override"])


class OverrideAuditTests(unittest.TestCase):
    def test_morning_override_written_to_signal_audit(self) -> None:
        from signal_audit_service import SignalAuditStore, record_morning_pick_verdicts

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "audit.db"
            store = SignalAuditStore(db)
            with closing(store._connect()) as conn:  # noqa: SLF001
                cols = {r[1] for r in conn.execute("PRAGMA table_info(signal_audit_log)")}
                self.assertIn("morning_override", cols)
                conn.execute(
                    "INSERT INTO signal_audit_log (signal_date, strategy_id, stock_id, stock_name, regime_state, "
                    "scanner_signal_type, ai_verdict_grade, execution_strategy_type, close_t, chase_limit_price, "
                    "hard_stop_loss, tp1_price, deterministic_rr_ratio, created_at, updated_at) "
                    "VALUES ('2026-12-10', 'rebound_2200', '2880', '華南金', 'RED', 'REBOUND', 'A', 'TWO_TIER_CORE', "
                    "41.45, 41.45, 38.95, 43.1, 2.32, 'x', 'x')"
                )
                conn.commit()
            n = record_morning_pick_verdicts(
                db,
                date(2026, 12, 11),
                [{"stock_no": "2880", "source_strategy": "rebound_2200", "morning_verdict": "EXECUTE",
                  "adjusted_allocation_pct": 10, "override": True}],
            )
            self.assertEqual(n, 1)
            with closing(sqlite3.connect(db)) as c2:
                self.assertEqual(c2.execute("SELECT morning_override FROM signal_audit_log").fetchone()[0], 1)


class OverridePremiseMemoryTests(unittest.TestCase):
    def _bind(self, reports_dir: Path, override: bool) -> dict:
        import my_stock_publisher as msp
        import taishin_portfolio_service as tps

        msp.save_morning_brief_state(
            reports_dir,
            trade_date="2026-12-11",
            headline_summary="h",
            full_markdown="# Brief",
            decisions_by_sno={},
            pick_verdicts={
                "2880": {
                    "stock_no": "2880",
                    "morning_verdict": "EXECUTE",
                    "adjusted_allocation_pct": 10.0,
                    "adjusted_entry_instruction": "依原劇本掛 40.80",
                    "overnight_impact_rationale": "前提：外資賣的是科技權值非金融；若外資連 2 日賣超金融股則前提失效",
                    "override": override,
                }
            },
        )
        updated, _, _ = tps.reconcile_position_memory(
            existing_memory_rows=[],
            holdings_rows=[{"stock_no": "2880", "stock_name": "華南金", "qty": 1000,
                            "avg_cost_price": 40.8, "current_price": 40.55, "market_value": 40550}],
            statement_records=[{"trade_date": "2026-12-11", "order_no": "O1", "stock_no": "2880",
                                "action": "BUY", "filled_qty": 1000, "filled_price": 40.8}],
            settlement_records=[],
            picks_bundle={"ai_daily_picks": [{
                "scan_date": "2026-12-10", "category": "TOP_PICK", "stock_id": "2880", "stock_name": "華南金",
                "close_price": 41.45, "TP1_Target_Or_POC": 43.1, "TP2_Target_Price": 44.6, "Hard_Stop_Loss": 38.95,
                "Allocation_Weight_Pct": 10.0, "Invalidation_Triggers": "收盤跌破 38.95 元",
            }]},
            public_cache={},
            as_of=date(2026, 12, 12),
            updated_at="2026-12-12T07:30:00+08:00",
            reports_dir=reports_dir,
            is_pre_market=True,
        )
        return updated[0]

    def test_override_premise_pinned_into_invalidation_rule(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mem = self._bind(Path(tmp), override=True)
            self.assertIn("收盤跌破 38.95 元", mem["invalidation_rule"])
            self.assertIn("盤前推翻隔夜契約之前提", mem["invalidation_rule"])
            self.assertIn("外資連 2 日賣超金融股", mem["invalidation_rule"])

    def test_non_override_card_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mem = self._bind(Path(tmp), override=False)
            self.assertNotIn("盤前推翻隔夜契約之前提", mem["invalidation_rule"])


class IntradayReviewPackTests(unittest.TestCase):
    def test_public_pick_details_carry_review_anchors(self) -> None:
        import portal_publisher as pp

        rec = {
            "decision": {
                "top_picks": [
                    {
                        "stock_id": "2880",
                        "stock_name": "華南金",
                        "bull_thesis": "殖利率支撐",
                        "bear_case_and_invalidation": "收盤跌破 39.6",
                        "audit": {
                            "SL_Basis": "189MA 下緣",
                            "TP1_Basis": "前高套牢區",
                            "Overnight_Sensitivity": {
                                "transmission_type": "MACRO_RATE",
                                "veto_triggers": [{"factor": "USDTWD", "op": ">=", "threshold": 33.2}],
                                "news_condition": "",
                            },
                        },
                    }
                ]
            }
        }
        out = pp._build_strategy_from_rec_json(
            "alignment_2130", rec, csv_by_sid={}, audit_by_key={}, taxonomy_lookup={}, signal_date="2026-12-10"
        )
        d = out["top_picks"][0]["details"]
        self.assertEqual(d["sl_basis"], "189MA 下緣")
        self.assertEqual(d["tp1_basis"], "前高套牢區")
        self.assertIn("33.2", d["overnight_contract"])

    def test_web_has_copy_pack_with_reduce_only_template(self) -> None:
        html = (_ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn("複製盤中複核包", html)
        self.assertIn("維持計畫／減碼／取消未成交掛單／依停損出場", html)
        self.assertIn("不得建議加碼、追價、提高掛單價或下移停損", html)


if __name__ == "__main__":
    unittest.main()
