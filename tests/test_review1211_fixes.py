"""Regression tests for the 2026-12-11 second-review fixes.

These tests patch only the lowest HTTP-ish layer (raw list fetchers / article body) by their REAL
attribute names via ``patch.object`` — a wrong function name raises AttributeError here instead of
being silently swallowed by production ``except Exception`` blocks.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
for _sub in (_ROOT, _ROOT / "services", _ROOT / "quant", _ROOT / "taishin"):
    if str(_sub) not in sys.path:
        sys.path.insert(0, str(_sub))

_TPE = timezone(timedelta(hours=8))


def _item(title: str, dt: datetime, *, category: str = "Yahoo股市", url: str = "") -> dict:
    return {
        "news_id": "",
        "title": title,
        "category": category,
        "source": "Yahoo股市",
        "pub_dt": dt,
        "pub_date": dt.strftime("%Y-%m-%d %H:%M"),
        "ymd": dt.strftime("%Y-%m-%d"),
        "mm_dd": dt.strftime("%m-%d"),
        "pub_ts": dt.timestamp(),
        "url": url or f"https://example.invalid/{abs(hash(title))}",
        "rss_desc": "",
    }


class EarningsCallFetchAndProbeTests(unittest.TestCase):
    def test_fetch_earnings_call_articles_uses_real_raw_fetchers_and_filters_notices(self) -> None:
        import news_intel_service as n

        now = datetime(2026, 12, 11, 8, 0, tzinfo=_TPE)
        cnyes = [
            _item("奇鋐:本公司受邀參加富邦證券法人說明會", now - timedelta(days=3), category="台股公告"),
            _item("奇鋐法說會：AI 散熱訂單能見度看到明年下半年", now - timedelta(days=2), category="台股新聞"),
        ]
        with patch.object(n, "_fetch_cnyes_stock_raw", return_value=cnyes) as m_cnyes, patch.object(
            n, "_fetch_yahoo_stock_rss_raw", return_value=[]
        ) as m_yahoo, patch.object(n, "fetch_article_body_html", return_value="毛利率維持高檔，產能持續擴充"):
            arts = n.fetch_earnings_call_articles("3017", "奇鋐", now_utc=now.astimezone(timezone.utc))
        m_cnyes.assert_called_once()
        m_yahoo.assert_called_once()
        self.assertEqual(len(arts), 1)
        self.assertIn("訂單能見度", arts[0]["title"])

    def test_probe_matches_stock_name_only_title_and_invalidates_stale_cache(self) -> None:
        import news_intel_service as n

        today = datetime.now(_TPE).date()
        call_dt = datetime.combine(today - timedelta(days=1), datetime.min.time(), tzinfo=_TPE)
        with tempfile.TemporaryDirectory() as tmpdir:
            cdir = Path(tmpdir)
            ec_path = cdir / "earnings_call_2330.json"
            # 舊的 no_call 快取（3 天前抓取）：未過 7 天 TTL，但超過 1 天探測門檻
            ec_path.write_text(
                json.dumps(
                    {
                        "stock_id": "2330",
                        "mode": "no_call",
                        "fetched_at_epoch": (datetime.now(timezone.utc) - timedelta(days=3)).timestamp(),
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(
                n, "_fetch_cnyes_stock_raw", return_value=[_item("台積電法說報喜 第四季毛利率上看六成", call_dt)]
            ), patch.object(n, "_fetch_yahoo_stock_rss_raw", return_value=[]):
                hit, reason = n.has_newer_stock_intel_event(
                    "2330",
                    (today - timedelta(days=5)).isoformat(),
                    cache_dir=cdir,
                    today_date=today,
                    probe_network=True,
                    stock_name="台積電",
                )
            self.assertTrue(hit)
            self.assertIn("新法說會", reason)
            self.assertFalse(ec_path.exists(), "命中新法說後須作廢舊法說快取，重審時才會重新濃縮")

    def test_probe_ignores_invitation_notice_and_fresh_cache_skips_network(self) -> None:
        import news_intel_service as n

        today = datetime.now(_TPE).date()
        dt = datetime.combine(today, datetime.min.time(), tzinfo=_TPE)
        with tempfile.TemporaryDirectory() as tmpdir:
            cdir = Path(tmpdir)
            with patch.object(
                n,
                "_fetch_cnyes_stock_raw",
                return_value=[_item("【公告】台積電公告本公司受邀參加法人說明會", dt, category="台股公告")],
            ), patch.object(n, "_fetch_yahoo_stock_rss_raw", return_value=[]):
                hit, _ = n.has_newer_stock_intel_event(
                    "2330", (today - timedelta(days=5)).isoformat(), cache_dir=cdir, today_date=today,
                    probe_network=True, stock_name="台積電",
                )
            self.assertFalse(hit)

            (cdir / "earnings_call_2330.json").write_text(
                json.dumps({"stock_id": "2330", "mode": "no_call", "fetched_at_epoch": datetime.now(timezone.utc).timestamp()}),
                encoding="utf-8",
            )
            with patch.object(n, "_fetch_cnyes_stock_raw") as m_cnyes, patch.object(n, "_fetch_yahoo_stock_rss_raw") as m_y:
                n.has_newer_stock_intel_event(
                    "2330", (today - timedelta(days=5)).isoformat(), cache_dir=cdir, today_date=today,
                    probe_network=True, stock_name="台積電",
                )
            m_cnyes.assert_not_called()
            m_y.assert_not_called()

    def test_fallback_excerpt_cache_expires_after_short_ttl(self) -> None:
        import news_intel_service as n

        with tempfile.TemporaryDirectory() as tmpdir:
            cdir = Path(tmpdir)
            (cdir / "earnings_call_2330.json").write_text(
                json.dumps(
                    {
                        "stock_id": "2330",
                        "mode": "fallback_excerpt",
                        "highlights": ["舊片段"],
                        "fetched_at_epoch": (datetime.now(timezone.utc) - timedelta(hours=7)).timestamp(),
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(n, "fetch_earnings_call_articles", return_value=[]) as m_fetch:
                card = n.get_earnings_call_intel("2330", "台積電", cache_dir=cdir, enable_ai=False)
            m_fetch.assert_called_once()
            self.assertEqual(card.mode, "no_call")


class OvernightMopsFilingsTests(unittest.TestCase):
    def test_fetch_overnight_mops_filings_keeps_only_substantive_filings(self) -> None:
        import news_intel_service as n

        night = datetime(2026, 12, 10, 22, 15, tzinfo=_TPE)
        yahoo = [
            _item("【公告】鴻海代子公司公告取得使用權資產", night + timedelta(hours=2), category="台股公告"),
            _item("【公告】鴻海董事會決議辦理現金增資", night - timedelta(days=1), category="台股公告"),
            _item("鴻海股價強勢 外資連買", night + timedelta(hours=3)),
        ]
        with patch.object(n, "_fetch_yahoo_stock_rss_raw", return_value=yahoo), patch.object(
            n, "_fetch_cnyes_stock_raw"
        ) as m_cnyes, patch.object(n, "fetch_article_body_html") as m_body:
            out = n.fetch_overnight_mops_filings("2317", "鴻海", since_epoch=night.timestamp())
        m_cnyes.assert_not_called()
        m_body.assert_not_called()
        titles = [x["title"] for x in out]
        self.assertTrue(all(t.startswith("【公告】") for t in titles))
        self.assertTrue(any(x["after_since"] for x in out))

    def test_portfolio_overnight_delta_reports_new_official_filing(self) -> None:
        import services.news_intel_service as sn
        from taishin_portfolio_service import _fetch_overnight_stock_news_delta

        night = datetime(2026, 12, 10, 22, 15, tzinfo=_TPE)
        yahoo = [_item("【公告】鴻海董事會決議辦理現金增資", night + timedelta(hours=1), category="台股公告")]
        with patch.object(sn, "_fetch_yahoo_stock_rss_raw", return_value=yahoo):
            ov_new, known = _fetch_overnight_stock_news_delta(
                {"stock_no": "2317", "stock_name": "鴻海", "generated_at": night.isoformat()},
                eval_date=date(2026, 12, 11),
            )
        self.assertEqual(len(ov_new), 1)
        self.assertIn("現金增資", ov_new[0])
        self.assertEqual(known, [])

    def test_hydrate_preserves_kind(self) -> None:
        import news_intel_service as n

        now = datetime(2026, 12, 11, 8, 0, tzinfo=_TPE)
        yahoo = [_item("【公告】鴻海董事會決議辦理現金增資", now - timedelta(hours=5), category="台股公告")]
        with patch.object(n, "_fetch_cnyes_stock_raw", return_value=[]), patch.object(
            n, "_fetch_yahoo_stock_rss_raw", return_value=yahoo
        ), patch.object(n, "fetch_article_body_html", return_value="內文"):
            bundle = n.fetch_stock_news_bundle("2317", "鴻海", now_utc=now.astimezone(timezone.utc))
        arts = list(bundle["recent_articles"])
        self.assertTrue(arts)
        self.assertEqual(arts[0]["_kind"], "substantive_mops")


class EnrichTaxonomyCanonicalKeyTests(unittest.TestCase):
    def test_enrich_with_taxonomy_fills_every_row_when_canonical_key_missing(self) -> None:
        import taxonomy_service as ts
        from alignment_ai_picker import enrich_with_taxonomy

        records = {
            "2330": {"stock_name": "台積電", "sub_industry": "晶圓代工", "official_industry": "半導體業"},
            "2454": {
                "stock_name": "聯發科",
                "sub_industry": "手機晶片",
                "official_industry": "半導體業",
                "ic_chain_tags": json.dumps(["IC設計"], ensure_ascii=False),
            },
            "2382": {"stock_name": "廣達", "sub_industry": "AI伺服器", "official_industry": "電腦及週邊設備業"},
        }

        class _FakeSvc:
            def __init__(self, *a, **k) -> None:
                pass

            def load(self):
                return records

            def ensure_batch(self, *a, **k) -> None:
                return None

            def get_cached(self, sid):
                return records.get(sid)

        frame = pd.DataFrame(
            {
                "stock_id": ["2330", "2454", "2382"],
                "stock_name": ["台積電", "聯發科", "廣達"],
                "industry_category": ["半導體業", "半導體業", "電腦及週邊設備業"],
            }
        )
        with patch.object(ts, "TaxonomyService", _FakeSvc), patch.object(ts, "load_registry_stock_map", return_value={}):
            out = enrich_with_taxonomy(frame, {}, date(2026, 12, 11))
        self.assertEqual(list(out["canonical_sector_key"]), ["晶圓代工", "IC設計與IP", "AI伺服器與系統組裝"])
        self.assertEqual(list(out["sub_industry"]), ["晶圓代工", "手機晶片", "AI伺服器"])


class PriceAndRuleEdgeCaseTests(unittest.TestCase):
    def test_first_price_skips_cjk_adjacent_ma_and_days(self) -> None:
        from fundamental_analyzer import _first_price

        self.assertEqual(_first_price("跌破189MA（39.14元）"), 39.14)
        self.assertIsNone(_first_price("觀察20天"))

    def test_extract_prices_edge_cases(self) -> None:
        from fundamental_analyzer import _extract_twd_prices_from_text as ex

        self.assertEqual(ex("1,020~1,050 元分批", latest_close=1030), [1020.0, 1050.0])
        self.assertEqual(ex("52~54 元分批，觀察 20 天量能", latest_close=53), [52.0, 54.0])
        self.assertEqual(ex("分 3 批 52~54 元"), [52.0, 54.0])
        self.assertEqual(ex("第1批 38~40 元，參考 PE 15 止穩進場", latest_close=40), [38.0, 40.0])
        self.assertEqual(ex("2026-Q3 營收成長 10-20%"), [])
        self.assertEqual(ex("30.10 / 33.35 / 37.46", latest_close=41.45), [30.1, 33.35, 37.46])

    def test_sl_overlap_no_false_positive_on_day_count(self) -> None:
        from fundamental_analyzer import sanitize_stage1_json

        fixed = sanitize_stage1_json(
            {
                "trade_plan": {
                    "tactical_type": "波段",
                    "entry_trigger": "52~54 元分批，觀察 20 天量能",
                    "target_price_1": "60元",
                    "stop_loss_price": "49.5元",
                }
            },
            latest_close=53.0,
        )
        self.assertEqual(fixed["trade_plan"]["stop_loss_price"], "49.5元")

    def test_canonical_sector_ip_and_financial_false_positives(self) -> None:
        from taxonomy_service import normalize_canonical_sector as ncs

        self.assertNotEqual(ncs("遊戲IP授權", "文化創意業", stock_id="3293"), "IC設計與IP")
        self.assertNotEqual(ncs("網路攝影機(IP Cam)", "光電業", stock_id="3454"), "IC設計與IP")
        self.assertEqual(ncs("矽智財IP", "半導體業"), "IC設計與IP")
        self.assertEqual(ncs("電源管理IC", "半導體業"), "IC設計與IP")
        self.assertNotEqual(ncs("金融科技軟體-銀行核心系統", "資訊服務業", stock_id="6214"), "金控銀行")
        self.assertEqual(ncs("商業銀行", "金融保險業", stock_id="2882"), "金控銀行")

    def test_is_financial_entity_false_positives(self) -> None:
        from fundamental_analyzer import is_financial_entity

        self.assertFalse(is_financial_entity("6224", "聚鼎", "被動元件-保險絲"))
        self.assertFalse(is_financial_entity("2841", "台開", "營建", "建材營造"))
        self.assertFalse(is_financial_entity("6214", "精誠", "金融科技軟體-銀行核心系統"))
        self.assertTrue(is_financial_entity("2881", "富邦金", "金控"))
        self.assertTrue(is_financial_entity("2882", "國泰金", "", "金融保險業"))

    def test_floor_tw_tick_never_rounds_up(self) -> None:
        from ai_committee_schemas import floor_tw_tick

        self.assertEqual(floor_tw_tick(41.48), 41.45)
        self.assertEqual(floor_tw_tick(41.45), 41.45)
        self.assertEqual(floor_tw_tick(49.99), 49.95)
        self.assertEqual(floor_tw_tick(123.4), 123.0)


class SingleTrancheLadderTests(unittest.TestCase):
    """2892 第一金案例：CIO 單點 100% 於 35.4，價位尺規卻出現量化預設階梯之第2批 36.0／第3批 35.1。"""

    _TR = [{"tranche_no": 1, "order_type": "LIMIT_PULLBACK", "limit_price_twd": 35.4, "weight_pct": 100}]

    def test_tranche_prices_by_slot(self) -> None:
        from alignment_ai_picker import tranche_prices_by_slot

        self.assertEqual(tranche_prices_by_slot(self._TR), (35.4, None, None))
        self.assertEqual(tranche_prices_by_slot(json.dumps(self._TR)), (35.4, None, None))
        self.assertIsNone(tranche_prices_by_slot([]))
        self.assertIsNone(tranche_prices_by_slot(None))

    def test_portal_db_row_path_uses_tranches(self) -> None:
        from portal_publisher import _tranche_slots_from_json

        self.assertEqual(_tranche_slots_from_json(json.dumps(self._TR)), (35.4, None, None))
        self.assertIsNone(_tranche_slots_from_json(""))

    def test_upsert_clears_stale_tiers_when_cio_tranches_present(self) -> None:
        from signal_audit_service import SignalAuditStore

        with tempfile.TemporaryDirectory() as tmpdir:
            svc = SignalAuditStore(Path(tmpdir) / "audit.db")
            base = {
                "signal_date": "2026-12-11",
                "stock_id": "2892",
                "stock_name": "第一金",
                "ai_verdict_grade": "S_TIER_CORE",
                "execution_strategy_type": "SNIPER",
                "scanner_signal_type": "STYLE_B_PULLBACK",
                "regime_state": "NEUTRAL",
                "close_t": 36.3,
                "chase_limit_price": 35.8,
                "hard_stop_loss": 34.5,
                "tp1_price": 37.3,
                "deterministic_rr_ratio": 2.1,
            }
            svc.record_signal({**base, "tier1_entry_price": 35.4, "tier2_entry_price": 36.0, "tier3_entry_price": 35.1})
            svc.record_signal(
                {
                    **base,
                    "tier1_entry_price": 35.4,
                    "tier2_entry_price": None,
                    "tier3_entry_price": None,
                    "entry_tranches_json": json.dumps(self._TR),
                }
            )
            row = [r for r in svc.fetch_all_rows() if r["stock_id"] == "2892"][0]
            self.assertEqual(row["tier1_entry_price"], 35.4)
            self.assertIsNone(row["tier2_entry_price"])
            self.assertIsNone(row["tier3_entry_price"])


if __name__ == "__main__":
    unittest.main()
