"""SASD v6.2.0 Step 3（網站打包器、30 日 JSON 清理、併發鎖與 GitHub Git Trees 單次發布）測試。"""

from __future__ import annotations

from datetime import date
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
for _sub in (_ROOT, _ROOT / "services", _ROOT / "quant", _ROOT / "taishin"):
    if str(_sub) not in sys.path:
        sys.path.insert(0, str(_sub))

from github_uploader import (
    GitHubUploadError,
    _compute_git_blob_sha,
    get_github_pages_base_url,
    sync_portal_batch,
)
from portal_publisher import (
    _build_market_metrics,
    _next_trading_date,
    _build_performance_detail,
    build_portal_bundle,
    publish_portal_data,
    DEFAULT_STRATEGIES_CATALOG,
    _assign_signal_ids,
    _build_active_signals,
    _mark_promotions,
    record_manual_stock_ai_query,
)
from signal_audit_service import (
    CATEGORY_AVOID,
    CATEGORY_TOP_PICK,
    CATEGORY_WATCHLIST,
    FILL_T1,
    OUTCOME_TIME_EXIT,
    STRATEGY_ALIGNMENT_2130,
    SignalAuditStore,
)


def _mock_resp(status_code: int, payload: dict | None = None, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload or {}
    resp.text = text or json.dumps(payload or {})
    return resp


class TestGitHubPortalBatchSync(unittest.TestCase):
    def test_get_github_pages_base_url(self) -> None:
        self.assertEqual(
            get_github_pages_base_url("NickChung0725/Discord_Service"),
            "https://NickChung0725.github.io/Discord_Service",
        )
        self.assertEqual(
            get_github_pages_base_url("nick/nick.github.io"),
            "https://nick.github.io",
        )

    def test_single_commit_skips_unchanged_deletes_expired_daily_never_deletes_charts(self) -> None:
        unchanged_html = b"<html>same</html>"
        unchanged_sha = _compute_git_blob_sha(unchanged_html)
        new_manifest = b'{"updated_at":"2026-11-19"}'

        posted_trees: list[dict] = []
        created_blobs: list[dict] = []

        def _fake_get(url: str, **kwargs):
            if "/git/ref/heads/" in url:
                return _mock_resp(200, {"object": {"sha": "head_sha_1"}})
            if "/git/commits/" in url:
                return _mock_resp(200, {"tree": {"sha": "base_tree_1"}})
            if "/git/trees/" in url:
                return _mock_resp(
                    200,
                    {
                        "tree": [
                            {"path": "index.html", "type": "blob", "sha": unchanged_sha},
                            {"path": "charts/2330_fund.html", "type": "blob", "sha": "chart_sha"},
                            {"path": "data/daily/2026-09-01.json", "type": "blob", "sha": "old_json_sha"},
                            {"path": "data/daily/2026-11-18.json", "type": "blob", "sha": "keep_json_sha"},
                        ]
                    },
                )
            raise AssertionError(f"Unexpected GET {url}")

        def _fake_post(url: str, **kwargs):
            body = kwargs.get("json") or {}
            if url.endswith("/git/blobs"):
                created_blobs.append(body)
                return _mock_resp(201, {"sha": f"blob_sha_{len(created_blobs)}"})
            if url.endswith("/git/trees"):
                posted_trees.append(body)
                return _mock_resp(201, {"sha": "new_tree_sha"})
            if url.endswith("/git/commits"):
                return _mock_resp(201, {"sha": "new_commit_sha"})
            raise AssertionError(f"Unexpected POST {url}")

        def _fake_patch(url: str, **kwargs):
            return _mock_resp(200, {"object": {"sha": "new_commit_sha"}})

        with (
            patch("github_uploader.requests.get", side_effect=_fake_get),
            patch("github_uploader.requests.post", side_effect=_fake_post),
            patch("github_uploader.requests.patch", side_effect=_fake_patch),
        ):
            res = sync_portal_batch(
                {
                    "index.html": unchanged_html,
                    "data/manifest.json": new_manifest,
                },
                delete_paths=["charts/2330_fund.html"],  # 故意測試：必須被安全護欄擋下
                keep_daily_dates={"2026-11-18", "2026-11-19"},
                token="fake-token",
                repository="NickChung0725/Discord_Service",
                branch="gh-pages",
            )

        self.assertEqual(res["commit_sha"], "new_commit_sha")
        self.assertEqual(res["uploaded"], ["data/manifest.json"])
        self.assertEqual(res["skipped_unchanged"], ["index.html"])
        self.assertEqual(res["deleted"], ["data/daily/2026-09-01.json"])
        self.assertEqual(len(created_blobs), 1)
        self.assertEqual(len(posted_trees), 1)
        tree_entries = {e["path"]: e["sha"] for e in posted_trees[0]["tree"]}
        self.assertIn("data/manifest.json", tree_entries)
        self.assertIsNone(tree_entries["data/daily/2026-09-01.json"])
        self.assertNotIn("charts/2330_fund.html", tree_entries)

    def test_conflict_422_retries_and_succeeds(self) -> None:
        patch_calls = 0

        def _fake_get(url: str, **kwargs):
            if "/git/ref/heads/" in url:
                return _mock_resp(200, {"object": {"sha": f"head_{patch_calls}"}})
            if "/git/commits/" in url:
                return _mock_resp(200, {"tree": {"sha": f"tree_{patch_calls}"}})
            if "/git/trees/" in url:
                return _mock_resp(200, {"tree": []})
            raise AssertionError(url)

        def _fake_post(url: str, **kwargs):
            if url.endswith("/git/blobs"):
                return _mock_resp(201, {"sha": "blob_1"})
            if url.endswith("/git/trees"):
                return _mock_resp(201, {"sha": "new_tree"})
            if url.endswith("/git/commits"):
                return _mock_resp(201, {"sha": f"commit_{patch_calls}"})
            raise AssertionError(url)

        def _fake_patch(url: str, **kwargs):
            nonlocal patch_calls
            patch_calls += 1
            if patch_calls == 1:
                return _mock_resp(422, {"message": "Update is not a fast forward"})
            return _mock_resp(200, {"object": {"sha": "commit_1"}})

        with (
            patch("github_uploader.requests.get", side_effect=_fake_get),
            patch("github_uploader.requests.post", side_effect=_fake_post),
            patch("github_uploader.requests.patch", side_effect=_fake_patch),
            patch("github_uploader.time.sleep"),
        ):
            res = sync_portal_batch(
                {"data/manifest.json": "{}"},
                token="fake-token",
                repository="NickChung0725/Discord_Service",
                branch="gh-pages",
            )
        self.assertEqual(patch_calls, 2)
        self.assertEqual(res["commit_sha"], "commit_1")


class TestPortalPublisher(unittest.TestCase):
    def test_build_portal_bundle_pending_verified_manual_queries_and_retention(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            daily_dir = root / "daily"
            state_dir = root / ".state"
            daily_dir.mkdir(parents=True)
            state_dir.mkdir(parents=True)
            db_path = root / "signal_audit.db"

            # 建立 3 個交易日資料：最舊 2026-10-01、已驗證 2026-11-05、19:00 待審計 2026-11-19
            (daily_dir / "2026-10-01_market_regime.json").write_text(
                json.dumps({"light": "🟢綠燈", "summary": "舊日測試"}), encoding="utf-8"
            )
            (daily_dir / "2026-11-05_market_regime.json").write_text(
                json.dumps(
                    {
                        "light": "🟡黃燈",
                        "summary": "區間震盪",
                        "recommended_max_exposure_pct": "60%",
                        "regime_quota": {"regime_state": "YELLOW_ROTATION"},
                    }
                ),
                encoding="utf-8",
            )
            (daily_dir / "2026-11-05_ai_recommendations.json").write_text(
                json.dumps(
                    {
                        "date": "2026-11-05",
                        "portfolio_model": "gemini-4-argon",
                        "total_signals": 18,
                        "analyzed": 15,
                        "decision": {
                            "market_comment": "【建議總持倉水位：60%】優先布局網通龍頭。",
                            "recommended_total_exposure_pct": 60,
                            "top_picks": [
                                {
                                    "rank": 1,
                                    "stock_id": "2379",
                                    "stock_name": "瑞昱",
                                    "sector": "IC設計",
                                    "score": 88,
                                    "outlook_verdict": "高度可信",
                                    "target_price_1": "545.0",
                                    "target_price_2": "580.0",
                                    "stop_loss_price": "468.0",
                                    "bull_thesis": "Wi-Fi 7 放量",
                                    "bear_case_and_invalidation": "營收 YoY < 10%",
                                }
                            ],
                            "watchlist": [{"stock_id": "3017", "stock_name": "奇鋐", "reason": "等拉回"}],
                            "avoid": [{"stock_id": "2606", "stock_name": "裕民", "reason": "爆量留上影"}],
                        },
                        "audit": {
                            "2379": {
                                "Allocation_Weight_Pct": 35,
                                "Tier1_Entry_Plan": "【第1批 30% 試單】回測 17MA (500.0)",
                                "Tier2_Entry_Plan": "【第2批 40% 核心】回踩 45MA (488.0)",
                                "Tier3_Entry_Plan": "【第3批 30% 黃金坑】60日量 POC (475.0)",
                                "Tier1_Entry_Price": 500.0,
                                "Tier2_Entry_Price": 488.0,
                                "Tier3_Entry_Price": 475.0,
                                "Chase_Limit_Price": 520.0,
                                "TP1_Target_Or_POC": 545.0,
                                "TP2_Target_Price": 580.0,
                                "Hard_Stop_Loss": 468.0,
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # 19:00 剛掃完（尚無 ai_recommendations.json）
            (daily_dir / "2026-11-19_market_regime.json").write_text(
                json.dumps({"light": "🟢綠燈", "summary": "多頭排列"}), encoding="utf-8"
            )
            pd.DataFrame(
                [
                    {
                        "stock_id": "2330",
                        "stock_name": "台積電",
                        "industry_category": "半導體業",
                        "close": 1050.0,
                        "signal": "剛金叉起漲",
                        "vol_status": "🔥 放量點火 (2.1x)",
                    }
                ]
            ).to_csv(daily_dir / "2026-11-19_alignment_signals.csv", index=False)

            # 寫入並回填 signal_audit.db
            store = SignalAuditStore(db_path)
            store.record_signal(
                {
                    "signal_date": "2026-11-05",
                    "strategy_id": STRATEGY_ALIGNMENT_2130,
                    "pick_category": CATEGORY_TOP_PICK,
                    "stock_id": "2379",
                    "stock_name": "瑞昱",
                    "sector_name": "IC設計",
                    "regime_state": "YELLOW_ROTATION",
                    "scanner_signal_type": "STYLE_B_PULLBACK",
                    "ai_verdict_grade": "S_TIER_CORE",
                    "execution_strategy_type": "STRATEGIC_3TIER_PULLBACK",
                    "close_t": 510.0,
                    "tier1_entry_price": 500.0,
                    "tier2_entry_price": 488.0,
                    "tier3_entry_price": 475.0,
                    "chase_limit_price": 520.0,
                    "hard_stop_loss": 468.0,
                    "tp1_price": 545.0,
                    "tp2_price": 580.0,
                    "deterministic_rr_ratio": 2.0,
                }
            )
            store.record_signal(
                {
                    "signal_date": "2026-11-05",
                    "strategy_id": STRATEGY_ALIGNMENT_2130,
                    "pick_category": CATEGORY_AVOID,
                    "stock_id": "2606",
                    "stock_name": "裕民",
                    "sector_name": "航運",
                    "regime_state": "YELLOW_ROTATION",
                    "scanner_signal_type": "RIGHT_BREAKOUT",
                    "ai_verdict_grade": "REJECT_TRAP",
                    "execution_strategy_type": "NO_TRADE",
                    "close_t": 62.5,
                    "chase_limit_price": 64.0,
                    "hard_stop_loss": 57.5,
                    "tp1_price": 67.5,
                    "deterministic_rr_ratio": 0.0,
                }
            )
            store.backfill_pending(
                lambda sid, _dt: [
                    {"open": 505.0, "high": 510.0, "low": 498.5, "close": 506.0},
                    {"open": 508.0, "high": 552.0, "low": 505.0, "close": 548.0},
                ]
                if sid == "2379"
                else [
                    {"open": 62.0, "high": 72.0, "low": 61.5, "close": 70.5},
                ]
            )

            # 模擬 /stock_ai 手動查詢紀錄
            record_manual_stock_ai_query(
                "2454",
                stock_name="聯發科",
                sector="手機晶片",
                score=86,
                war_room_url="https://example.github.io/charts/2454_fund.html",
                query_date=date(2026, 11, 18),
                output_root=root,
            )

            fake_index = root / "index.html"
            fake_index.write_text("<!doctype html><html><body>PORTAL</body></html>", encoding="utf-8")

            bundle = build_portal_bundle(
                as_of=date(2026, 11, 19),
                output_root=root,
                audit_db_path=db_path,
                web_index_path=fake_index,
                retention_trading_days=2,  # 驗證只保留最新 2 個交易日（剔除 2026-10-01）
            )

            self.assertEqual(bundle["keep_dates"], ["2026-11-19", "2026-11-05"])
            self.assertIn("index.html", bundle["files"])
            self.assertIn("data/manifest.json", bundle["files"])
            self.assertIn("data/audit_summary.json", bundle["files"])
            self.assertNotIn("data/daily/2026-10-01.json", bundle["files"])

            # 驗證 2026-11-19 19:00 待審計狀態
            day19 = bundle["daily_payloads"]["2026-11-19"]
            self.assertEqual(len(day19["strategies"]), 1)
            self.assertEqual(day19["strategies"][0]["status"], "PENDING_AI")
            self.assertIn("等待盤後 AI 審計", day19["strategies"][0]["status_badge"])
            self.assertEqual(day19["strategies"][0]["pending_candidates"][0]["stock_id"], "2330")

            # 驗證 2026-11-05 對答案與單一玩股網外部連結
            day05 = bundle["daily_payloads"]["2026-11-05"]
            strat = day05["strategies"][0]
            self.assertEqual(strat["status"], "READY")
            self.assertTrue(strat["has_false_negative_alert"])
            pick = strat["top_picks"][0]
            self.assertEqual(set(pick["links"].keys()), {"wantgoo", "war_room"})
            self.assertEqual(pick["links"]["wantgoo"], "https://www.wantgoo.com/stock/2379/technical-chart")
            self.assertFalse(pick["actual_verification"]["is_pending"])
            self.assertIn("達標 TP1", pick["actual_verification"]["outcome_badge"])
            self.assertIn("命中第1批", pick["actual_verification"]["entry_result_badge"])
            self.assertEqual(pick["signal_id"], "20261105-2379")
            self.assertTrue(pick["predicted_plan"]["entry_mode"] is not None)

            # 驗證 /stock_ai 手動查詢納入 manifest 搜尋索引
            search_idx = bundle["manifest"]["stock_search_index"]
            self.assertIn("2454", search_idx)
            self.assertEqual(search_idx["2454"]["appearances"][0]["category"], "MANUAL_QUERY")
            self.assertEqual(search_idx["2454"]["appearances"][0]["strategy_id"], "manual_stock_ai")

            # 驗證 dry_run 寫出本地預覽與非致命錯誤防護
            dry_res = publish_portal_data(
                {"enable_portal_publish": True},
                as_of=date(2026, 11, 19),
                output_root=root,
                audit_db_path=db_path,
                web_index_path=fake_index,
                dry_run=True,
            )
            self.assertTrue(dry_res["dry_run"])
            self.assertTrue((root / "portal" / "data" / "manifest.json").is_file())

            with patch("portal_publisher.sync_portal_batch", side_effect=GitHubUploadError("boom")):
                err_res = publish_portal_data(
                    {"enable_portal_publish": True},
                    as_of=date(2026, 11, 19),
                    output_root=root,
                    audit_db_path=db_path,
                    dry_run=False,
                    raise_on_error=False,
                )
            self.assertIn("error", err_res)


class TestPortalDashboardFields(unittest.TestCase):
    def test_market_metrics_change_and_missing_values(self) -> None:
        regime = {
            "benchmark": "TAIEX",
            "close": 38195.43,
            "MA17": 40814.56,
            "MA189": None,
            "margin_info": {"date": "2026-11-25", "total_margin_yi": 5620.2},
        }
        m = _build_market_metrics(regime, ("2026-11-24", {"benchmark": "TAIEX", "close": 40122.35}))
        self.assertEqual((m["change_pct"], m["change_base_date"]), (-4.8, "2026-11-24"))
        self.assertIsNone(m["ma189"])
        self.assertEqual(m["margin_total_yi"], 5620.2)
        # 基準不同（例如 0050）不可互比；無資料回傳 None
        other = _build_market_metrics(regime, ("2026-11-24", {"benchmark": "0050", "close": 190.0}))
        self.assertIsNone(other["change_pct"])
        self.assertIsNone(_build_market_metrics({}, None))

    def test_performance_detail_equal_capital_curve(self) -> None:
        def row(dt: str, ret: float, **kw) -> dict:
            return {
                "signal_date": dt,
                "pick_category": CATEGORY_TOP_PICK,
                "entry_fill_status": FILL_T1,
                "outcome_status_10d": OUTCOME_TIME_EXIT,
                "net_return_10d_pct": ret,
                **kw,
            }

        perf = _build_performance_detail(
            [
                row("2026-11-03", -4.0),
                row("2026-11-02", 6.0),
                row("2026-11-03", 50.0, pick_category=CATEGORY_AVOID),
            ],
            {"2026-11-02": 100.0, "2026-11-03": 90.0},
        )
        self.assertEqual([p["cum_return_pct"] for p in perf["equity_curve"]], [3.0, 1.0])
        self.assertEqual([p["benchmark_pct"] for p in perf["equity_curve"]], [0.0, -10.0])
        self.assertEqual(perf["max_drawdown_pct"], 2.0)
        self.assertEqual(perf["payoff_ratio"], 1.5)
        empty = _build_performance_detail([], {})
        self.assertEqual(empty, {"max_drawdown_pct": None, "payoff_ratio": None, "equity_curve": []})


class TestWarRoomPortalFields(unittest.TestCase):
    def test_next_trading_date_uses_lake_then_estimates_weekday(self) -> None:
        dates = ["2026-12-04", "2026-12-07"]
        self.assertEqual(_next_trading_date("2026-12-03", dates), ("2026-12-04", False))
        self.assertEqual(_next_trading_date("2026-12-04", dates), ("2026-12-07", False))
        # 最新一日（週五）尚無後續資料：推估下週一
        self.assertEqual(_next_trading_date("2026-12-11", dates), ("2026-12-14", True))

    def test_market_metrics_carry_ma_direction_only_when_present(self) -> None:
        base = {"benchmark": "TAIEX", "close": 36814.0, "MA17": 39245.0, "MA45": 42813.0}
        new = _build_market_metrics({**base, "ma17_up": False, "ma45_down": True}, None)
        self.assertIs(new["ma17_up"], False)
        self.assertIs(new["ma45_down"], True)
        old = _build_market_metrics(base, None)
        self.assertIsNone(old["ma17_up"])
        self.assertIsNone(old["ma45_down"])

    def test_bundle_has_date_lights_and_applies_to_date(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "daily").mkdir()
            (root / "daily" / "2026-12-11_market_regime.json").write_text(
                json.dumps({"light": "🔴紅燈", "benchmark": "TAIEX", "close": 36814.0}), encoding="utf-8"
            )
            bundle = build_portal_bundle(
                {"market_lake_db_path": str(root / "no_lake.sqlite3")},
                output_root=root,
                audit_db_path=root / "no_audit.db",
                web_index_path=root / "no_index.html",
            )
            day = bundle["daily_payloads"]["2026-12-11"]
            self.assertEqual(day["applies_to_date"], "2026-12-14")
            self.assertTrue(day["applies_to_estimated"])
            self.assertEqual(bundle["manifest"]["date_lights"], {"2026-12-11": "r"})


class TestSignalTransparencyFields(unittest.TestCase):
    @staticmethod
    def _day(day: str, **buckets: list[str]) -> dict:
        strategy = {"id": "alignment_2130"}
        for name in ("top_picks", "watchlist", "avoid"):
            strategy[name] = [{"stock_id": sid} for sid in buckets.get(name, [])]
        return {"date": day, "strategies": [strategy]}

    def test_signal_id_stays_unique_across_strategies(self) -> None:
        day = self._day("2026-12-10", top_picks=["3293"])
        day["strategies"].append({"id": "rebound_2200", "watchlist": [{"stock_id": "3293"}]})
        ids = _assign_signal_ids(day)
        self.assertEqual(ids[("alignment_2130", "3293")], "20261210-3293")
        self.assertEqual(ids[("rebound_2200", "3293")], "20261210-3293-2")

    def test_promotion_only_when_latest_prior_listing_was_watchlist(self) -> None:
        payloads = {
            "2026-12-10": self._day("2026-12-10", top_picks=["1111", "2222"]),
            "2026-12-09": self._day("2026-12-09", watchlist=["1111"], avoid=["2222"]),
            "2026-12-08": self._day("2026-12-08", watchlist=["2222"]),
        }
        _mark_promotions(payloads, ["2026-12-10", "2026-12-09", "2026-12-08"])
        picks = payloads["2026-12-10"]["strategies"][0]["top_picks"]
        self.assertEqual(picks[0]["promoted_from_date"], "2026-12-09")
        self.assertNotIn("promoted_from_date", picks[1])

    def test_active_signals_keep_only_unsettled_top_picks(self) -> None:
        base = {"signal_date": "2026-12-09", "strategy_id": "alignment_2130", "pick_category": "TOP_PICK",
                "outcome_status_10d": "PENDING", "tier1_entry_price": 100.0, "latest_price_date": "2026-12-11"}
        rows = [
            {**base, "stock_id": "1111", "entry_fill_status": "PENDING"},
            {**base, "stock_id": "2222", "entry_fill_status": "FILLED_PULLBACK", "effective_entry_price": 98.5},
            {**base, "stock_id": "3333", "outcome_status_10d": "TP1_HIT_WIN"},
            {**base, "stock_id": "4444", "pick_category": "WATCHLIST"},
            {**base, "stock_id": "5555", "signal_date": "2026-10-01"},
        ]
        active = _build_active_signals(rows, keep_dates={"2026-12-09"}, signal_ids={})
        self.assertEqual([a["stock_id"] for a in active], ["1111", "2222"])
        self.assertEqual([a["status_label"] for a in active], ["模擬掛單未觸發", "模擬持有追蹤中"])
        self.assertEqual([a["entry_price"] for a in active], [100.0, 98.5])
        self.assertEqual(active[0]["signal_id"], "20261209-1111")
        self.assertEqual(active[0]["price_date"], "12/11")

    def test_strategy_catalog_has_fixed_name_without_codes(self) -> None:
        self.assertEqual(
            [s["name"] for s in DEFAULT_STRATEGIES_CATALOG],
            ["順勢突破", "長均線反彈"],
        )


class TestStep4WebPortalAndDiscordHeader(unittest.TestCase):
    def test_web_index_html_has_rwd_cache_bust_dual_mode_and_only_wantgoo(self) -> None:
        index_path = _ROOT / "web" / "index.html"
        self.assertTrue(index_path.is_file())
        content = index_path.read_text(encoding="utf-8")

        self.assertIn("https://www.wantgoo.com/stock/", content)
        self.assertNotIn("tradingview.com", content.lower())
        self.assertNotIn("histock.tw", content.lower())
        self.assertNotIn("tw.stock.yahoo.com", content.lower())
        self.assertIn('cache: "no-store"', content)
        self.assertIn("min-width: 768px", content)
        self.assertIn("明日掛單作戰模式", content)
        self.assertIn("今日大盤防禦空手觀望", content)
        self.assertIn("price-ruler", content)
        for section in ("今日結論", "大盤環境儀表", "近 30 日已結算績效", "今日名單", "方法與資料透明度", "免責聲明"):
            self.assertIn(section, content)
        for guide_key in ("查看進入 AI 篩選的量化漏斗與完整公式", "四級價位流動性 AND 護欄", "117MA（半年線）與 189MA（年線）", "財務與籌碼硬性排雷"):
            self.assertIn(guide_key, content)
        # 原型的佔位文字不得進入正式頁
        for placeholder in ("示意", "待標示", "優化原型"):
            self.assertNotIn(placeholder, content)
        # 純唯讀工具：不使用 localStorage
        self.assertNotIn("localStorage", content)

    def test_discord_reports_include_portal_link_on_first_line(self) -> None:
        from alignment_ai_picker import format_pick_report
        from finmind_stock_scanner import format_alignment_report, format_rebound_report

        with patch.dict("os.environ", {"GITHUB_REPO": "NickChung0725/Discord_Service"}):
            align_msgs = format_alignment_report(pd.DataFrame(), as_of=date(2026, 11, 19))
            rebound_msgs = format_rebound_report(pd.DataFrame(), as_of=date(2026, 11, 19))
            pick_msgs = format_pick_report(
                date(2026, 11, 19),
                {"market_comment": "觀望", "top_picks": [], "watchlist": [], "avoid": []},
                "",
                pd.DataFrame(columns=["stock_id", "stock_name"]),
                {},
                [],
                total_signals=0,
                skipped=0,
                model="gemini-4-argon",
            )

        expected = "https://NickChung0725.github.io/Discord_Service/?date=2026-11-19"
        for msgs in (align_msgs, rebound_msgs, pick_msgs):
            first_line = msgs[0].splitlines()[0]
            self.assertIn("開啟今日量化戰情總部", first_line)
            self.assertIn(expected, first_line)

    def test_compact_discord_notifications_fit_single_message(self) -> None:
        from alignment_ai_picker import format_compact_pick_notification
        from finmind_stock_scanner import (
            format_compact_alignment_notification,
            format_compact_rebound_notification,
        )

        # 20 檔初選股仍必須濃縮在單則 <= 1950 字元訊息內
        align_df = pd.DataFrame(
            [
                {
                    "stock_id": f"{2300 + i}",
                    "stock_name": f"測試股{i}",
                    "close": 100.0 + i,
                    "signal": "剛金叉起漲",
                    "vol_lots": 2500,
                    "vol_status": "🔥 放量點火 (2.5x)",
                }
                for i in range(20)
            ]
        )
        rebound_df = pd.DataFrame(
            [
                {
                    "stock_id": "2379",
                    "stock_name": "瑞昱",
                    "close": 717.0,
                    "drop_pct": 15.15,
                    "support_ma": "117MA",
                }
            ]
        )
        decision = {
            "recommended_total_exposure_pct": 40,
            "top_picks": [
                {
                    "rank": 1,
                    "stock_id": "3617",
                    "stock_name": "碩天",
                    "score": 95,
                    "target_price_1": "289.0",
                    "stop_loss_price": "225.0",
                    "bull_thesis": "很長的藍軍基本面分析不應出現在精簡推播中" * 20,
                    "bear_case_and_invalidation": "很長的紅軍失效條件不應出現在精簡推播中" * 20,
                }
            ],
            "watchlist": [{"stock_id": "3017", "reason": "觀察"}],
            "avoid": [{"stock_id": "2606", "reason": "避開"}],
        }
        audits = {
            "3617": {
                "Allocation_Weight_Pct": 30,
                "Tier1_Entry_Price": 252.5,
                "Tier2_Entry_Price": 247.5,
                "Tier3_Entry_Price": 241.0,
                "TP1_Target_Or_POC": 289.0,
                "Hard_Stop_Loss": 225.0,
            }
        }

        with patch.dict("os.environ", {"GITHUB_REPO": "NickChung0725/Discord_Service"}):
            c_align = format_compact_alignment_notification(
                align_df, as_of=date(2026, 11, 19), market_regime={"light": "🟢綠燈"}
            )
            c_reb = format_compact_rebound_notification(
                rebound_df, as_of=date(2026, 11, 19), market_regime={"light": "🔴紅燈"}, ai_executed=True
            )
            c_pick = format_compact_pick_notification(
                date(2026, 11, 19),
                decision,
                align_df,
                total_signals=20,
                analyzed_count=15,
                audit_records=audits,
                market_regime={"light": "🔴紅燈", "status": "空頭防禦警戒（跌破45MA）"},
            )

        self.assertEqual(len(c_align), 1)
        self.assertIn("另有 5 檔", c_align[0])
        self.assertEqual(len(c_reb), 1)
        self.assertIn("2379", c_reb[0])
        self.assertEqual(len(c_pick), 1)
        self.assertIn("252.5 / 247.5 / 241.0", c_pick[0])
        self.assertIn("https://www.wantgoo.com/stock/3617/technical-chart", c_pick[0])
        self.assertNotIn("很長的藍軍基本面分析", c_pick[0])
        self.assertIn("次佳觀察 1 檔", c_pick[0])
        self.assertIn("建議避開 1 檔", c_pick[0])


if __name__ == "__main__":
    unittest.main()
