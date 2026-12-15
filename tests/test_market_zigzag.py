"""Unit tests for 60-day market ZigZag swing structure & Dow classification."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np
import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
for _sub in (_ROOT, _ROOT / "services", _ROOT / "quant", _ROOT / "taishin"):
    if str(_sub) not in sys.path:
        sys.path.insert(0, str(_sub))


def _make_market_df(
    closes: list[float],
    *,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
    moneys: list[float] | None = None,
    rsis: list[float] | None = None,
    start_date: str = "2026-09-14",
    include_money: bool = True,
) -> pd.DataFrame:
    n = len(closes)
    dates = pd.bdate_range(start_date, periods=n)
    c_arr = np.asarray(closes, dtype=float)
    h_arr = np.asarray(highs, dtype=float) if highs is not None else c_arr + 80.0
    l_arr = np.asarray(lows, dtype=float) if lows is not None else c_arr - 80.0
    data: dict[str, object] = {
        "stock_id": ["TAIEX"] * n,
        "date": dates.strftime("%Y-%m-%d"),
        "open": c_arr,
        "high": h_arr,
        "low": l_arr,
        "close": c_arr,
        "Trading_Volume": [8_000_000_000] * n,
    }
    if include_money:
        data["Trading_money"] = moneys if moneys is not None else [700_000_000_000.0] * n
    if rsis is not None:
        data["RSI14"] = rsis
    return pd.DataFrame(data)


class MarketZigZagTests(unittest.TestCase):
    def test_bearish_lh_ll_with_noise_filter_and_bullish_divergence(self) -> None:
        from finmind_stock_scanner import compute_market_zigzag_structure, format_market_zigzag_lines

        # 構造階梯式下跌：45500 -> 頂 49969 -> 腳1 37837 -> 頭1 44525 -> 腳2 35442 -> (中間洗盤雜訊) -> 頭2 42655 -> 回測 36744
        closes = (
            [45500, 46400, 47400, 48400, 49200, 49800]
            + [48200, 46400, 44400, 42400, 40400, 38800, 38000]
            + [39500, 41200, 42800, 44200]
            + [42400, 40400, 38400, 36600, 35600]
            + [38200, 36900]  # 短線急彈急洗雜訊（在高波動區間被自適應門檻過濾）
            + [38600, 40200, 41600, 42400]
            + [41100, 39800, 38700, 37700, 36900]
        )
        highs = [c + 200.0 for c in closes]
        lows = [c - 200.0 for c in closes]
        # 適度提高最後 14 日日內振幅 (ATR/Close ~ 3.6% -> 門檻 ~ 9.0%)，同時保持非轉折日不超越指定樞紐極值
        for idx in range(18, len(closes)):
            highs[idx] = closes[idx] + 450.0
            lows[idx] = closes[idx] - 450.0

        highs[5] = 49969.0
        lows[12] = 37837.0
        highs[16] = 44525.0
        lows[21] = 35442.0
        highs[22] = 38600.0  # +8.9% 反彈，小於自適應門檻 (~9.4%) 而被濾除
        lows[23] = 36500.0
        highs[27] = 42655.0
        lows[32] = 36744.0

        moneys = [700_000_000_000.0] * len(closes)
        moneys[12] = 1_320_000_000_000.0
        moneys[21] = 1_080_000_000_000.0
        moneys[32] = 620_000_000_000.0

        rsis = [50.0] * len(closes)
        rsis[12] = 20.5
        rsis[21] = 30.2
        rsis[32] = 36.1

        df = _make_market_df(closes, highs=highs, lows=lows, moneys=moneys, rsis=rsis)
        struct = compute_market_zigzag_structure(df, window=60)
        self.assertIsNotNone(struct)
        assert struct is not None
        self.assertGreater(struct["threshold"], 0.085)
        self.assertEqual([p["type"] for p in struct["pivots"]], ["H", "L", "H", "L", "H"])
        self.assertEqual(struct["dow_label"], "空頭下降結構 (LH + LL)")
        self.assertIn("殺盤量縮＋RSI 底背離", struct["divergence_note"])

        lines = format_market_zigzag_lines(df, window=60)
        self.assertEqual(len(lines), 2)
        self.assertIn("頂 49,969", lines[0])
        self.assertIn("腳1 37,837", lines[0])
        self.assertIn("1.32兆", lines[0])
        self.assertIn("頭1 44,525", lines[0])
        self.assertIn("腳2 35,442", lines[0])
        self.assertIn("頭2 42,655", lines[0])
        self.assertIn("下行尋底中，暫定低點 36,744", lines[0])
        self.assertIn("未確認", lines[0])
        self.assertIn("空頭下降結構 (LH + LL)", lines[1])
        self.assertIn("結構翻多頸線：42,655", lines[1])
        self.assertIn("破底警戒線：35,442", lines[1])
        self.assertIn("兩腳呈現殺盤量縮＋RSI 底背離", lines[1])

    def test_bullish_hh_hl_with_bearish_rsi_divergence(self) -> None:
        from finmind_stock_scanner import compute_market_zigzag_structure, format_market_zigzag_lines

        # 緩步階梯上漲（每段約 7%~14%，日內波動 ~1.5% -> 門檻 ~4%）：
        # L1(20000) -> H1(22500) -> L2(20900) -> H2(24000) -> L3(22200) -> 現正推升 23850
        legs = [
            np.linspace(20600, 20050, 4, endpoint=False),
            np.linspace(20050, 22450, 7, endpoint=False),
            np.linspace(22450, 20950, 6, endpoint=False),
            np.linspace(20950, 23950, 8, endpoint=False),
            np.linspace(23950, 22250, 6, endpoint=False),
            np.linspace(22250, 23800, 5, endpoint=True),
        ]
        closes = [round(float(x), 1) for seg in legs for x in seg]
        highs = [c + 60.0 for c in closes]
        lows = [c - 60.0 for c in closes]
        # 精準對齊轉折索引
        idx_l1, idx_h1, idx_l2, idx_h2, idx_l3 = 4, 11, 17, 25, 31
        lows[idx_l1] = 20000.0
        highs[idx_h1] = 22500.0
        lows[idx_l2] = 20900.0
        highs[idx_h2] = 24000.0
        lows[idx_l3] = 22200.0
        highs[-1] = 23850.0

        moneys = [500_000_000_000.0] * len(closes)
        moneys[idx_h1] = 800_000_000_000.0
        moneys[idx_h2] = 650_000_000_000.0
        rsis = [55.0] * len(closes)
        rsis[idx_h1] = 74.0
        rsis[idx_h2] = 67.0

        df = _make_market_df(closes, highs=highs, lows=lows, moneys=moneys, rsis=rsis)
        struct = compute_market_zigzag_structure(df, window=60)
        self.assertIsNotNone(struct)
        assert struct is not None
        self.assertEqual(struct["dow_label"], "多頭上升結構 (HH + HL)")
        self.assertIn("漲勢量縮＋RSI 頂背離", struct["divergence_note"])

        lines = format_market_zigzag_lines(df, window=60)
        self.assertEqual(len(lines), 2)
        self.assertIn("多頭上升結構 (HH + HL)", lines[1])
        self.assertIn("結構轉空頸線：22,200", lines[1])
        self.assertIn("前高壓力：24,000", lines[1])
        self.assertIn("兩頭呈現漲勢量縮＋RSI 頂背離", lines[1])

    def test_v_shaped_breakout_above_neckline_detected_realtime(self) -> None:
        from finmind_stock_scanner import format_market_zigzag_lines

        # H1(22400) -> L1(17400) -> H2(19850) -> L2(18200) -> 強彈突破 19850 至 21800（收盤站上頸線）
        legs = [
            np.linspace(21800, 22350, 3, endpoint=False),
            np.linspace(22350, 17450, 10, endpoint=False),
            np.linspace(17450, 19800, 6, endpoint=False),
            np.linspace(19800, 18250, 5, endpoint=False),
            np.linspace(18250, 21800, 8, endpoint=True),
        ]
        closes = [round(float(x), 1) for seg in legs for x in seg]
        highs = [c + 60.0 for c in closes]
        lows = [c - 60.0 for c in closes]
        highs[3] = 22400.0
        lows[13] = 17400.0
        highs[19] = 19850.0
        lows[24] = 18200.0
        highs[-1] = 21900.0

        df = _make_market_df(closes, highs=highs, lows=lows)
        lines = format_market_zigzag_lines(df, window=60)
        self.assertEqual(len(lines), 2)
        self.assertIn("收斂整理結構 (LH + HL)", lines[1])
        self.assertIn("已站上翻多頸線 19,850（多頭翻轉中）", lines[1])

    def test_realtime_breakdown_below_prior_low_warning(self) -> None:
        from finmind_stock_scanner import format_market_zigzag_lines

        # H1(24000) -> L1(22000) -> H2(23500) -> L2(21500) -> H3(22900) -> 破底 20850
        legs = [
            np.linspace(23400, 23950, 3, endpoint=False),
            np.linspace(23950, 22050, 5, endpoint=False),
            np.linspace(22050, 23450, 4, endpoint=False),
            np.linspace(23450, 21550, 5, endpoint=False),
            np.linspace(21550, 22850, 4, endpoint=False),
            np.linspace(22850, 20900, 5, endpoint=True),
        ]
        closes = [round(float(x), 1) for seg in legs for x in seg]
        highs = [c + 50.0 for c in closes]
        lows = [c - 50.0 for c in closes]
        highs[3] = 24000.0
        lows[8] = 22000.0
        highs[12] = 23500.0
        lows[17] = 21500.0
        highs[21] = 22900.0
        lows[-1] = 20850.0

        df = _make_market_df(closes, highs=highs, lows=lows)
        lines = format_market_zigzag_lines(df, window=60)
        self.assertEqual(len(lines), 2)
        self.assertIn("破底下探中，暫定低點 20,850", lines[0])
        self.assertIn("⚠️ 已跌破前低警戒線 21,500（展開新跌段）", lines[1])

    def test_single_pivot_and_flat_market_degrade_gracefully(self) -> None:
        from finmind_stock_scanner import compute_market_zigzag_structure, format_market_zigzag_lines

        # 單邊緩漲：無 >= 4% 回檔，僅 1 個確認低點
        up_closes = np.linspace(21000.0, 24500.0, 30).tolist()
        df_up = _make_market_df(up_closes)
        s_up = compute_market_zigzag_structure(df_up, window=60)
        self.assertIsNotNone(s_up)
        assert s_up is not None
        self.assertEqual(s_up["dow_label"], "單邊上升波段（尚無雙頭雙腳）")
        lines_up = format_market_zigzag_lines(df_up, window=60)
        self.assertEqual(len(lines_up), 2)
        self.assertIn("單邊上升波段", lines_up[1])

        # 極平盤整：波幅 < 4%，0 個確認點
        flat_closes = [22000.0 + (i % 3) * 40.0 for i in range(25)]
        df_flat = _make_market_df(flat_closes)
        s_flat = compute_market_zigzag_structure(df_flat, window=60)
        self.assertIsNotNone(s_flat)
        assert s_flat is not None
        self.assertEqual(s_flat["pivots"], [])
        self.assertEqual(s_flat["dow_label"], "低波動區間盤整（波幅未達轉折門檻）")
        lines_flat = format_market_zigzag_lines(df_flat, window=60)
        self.assertIn("區間窄幅震盪", lines_flat[0])
        self.assertIn("低波動區間盤整", lines_flat[1])

    def test_threshold_upper_clamp_and_pivot_truncation(self) -> None:
        from finmind_stock_scanner import compute_market_zigzag_structure, format_market_zigzag_lines

        # 極端波動 ATR/Close ~ 8% -> 門檻必須被夾緊於 12%
        wild_closes = [10000.0 + (400.0 if i % 2 == 0 else -400.0) for i in range(30)]
        wild_highs = [c + 450.0 for c in wild_closes]
        wild_lows = [c - 450.0 for c in wild_closes]
        df_wild = _make_market_df(wild_closes, highs=wild_highs, lows=wild_lows)
        s_wild = compute_market_zigzag_structure(df_wild, window=60, min_threshold=0.04, max_threshold=0.12)
        self.assertIsNotNone(s_wild)
        assert s_wild is not None
        self.assertAlmostEqual(s_wild["threshold"], 0.12, places=6)

        # 超過 5 個確認轉折點 -> 輸出應前綴「… ➔ 」截斷
        wave_pts = [20000, 21500, 20100, 21800, 20200, 22000, 20400, 22300, 20500, 22600]
        closes_many: list[float] = []
        for a, b in zip(wave_pts[:-1], wave_pts[1:]):
            closes_many.extend(np.linspace(a, b, 5, endpoint=False).tolist())
        closes_many.append(float(wave_pts[-1]))
        df_many = _make_market_df(closes_many)
        lines_many = format_market_zigzag_lines(df_many)
        self.assertEqual(len(lines_many), 2)
        self.assertIn("… ➔ ", lines_many[0])

    def test_120d_compute_catches_older_anchor_and_truncates_to_5_pivots(self) -> None:
        from finmind_stock_scanner import format_market_zigzag_lines

        # 前 35 日走完關鍵波段，後 65 日窄幅盤整：若只切 60 日會漏抓波段頭腳，改 120 日計算可完整保留結構
        legs = [
            np.linspace(21000, 24000, 8, endpoint=False),
            np.linspace(24000, 20500, 9, endpoint=False),
            np.linspace(20500, 22800, 9, endpoint=False),
            np.linspace(22800, 21200, 9, endpoint=False),
            np.linspace(21200, 22200, 65, endpoint=True),
        ]
        closes = [round(float(x), 1) for seg in legs for x in seg]
        df = _make_market_df(closes, start_date="2026-06-01")
        lines_60 = format_market_zigzag_lines(df, window=60)
        lines_120 = format_market_zigzag_lines(df)  # 預設 window=120, max_display_pivots=5
        self.assertIn("尚無雙頭雙腳", lines_60[1])
        self.assertIn("近 120 日波段轉折結構", lines_120[0])
        self.assertIn("收斂整理結構 (LH + HL)", lines_120[1])

    def test_outside_bar_does_not_double_switch_same_day(self) -> None:
        from finmind_stock_scanner import compute_market_zigzag_structure

        # 前段確立 find_L（H 25000 -> 跌逾 5%），第 6 天 Outside Bar 同時創低 22000 且高點 24000 (+9%)，
        # 最後一天收斂在 22500，未再於次日觸發反轉，應保持 pending L 22000（不可同日切換為確認 L + pending H）
        closes = [24900, 25000, 24000, 23200, 22800, 23000, 22400]
        highs = [24950, 25050, 24100, 23300, 22900, 24000, 22500]
        lows = [24850, 24950, 23900, 23100, 22700, 22000, 22300]
        df = _make_market_df(closes, highs=highs, lows=lows)
        struct = compute_market_zigzag_structure(df, window=60, min_threshold=0.04, max_threshold=0.12)
        self.assertIsNotNone(struct)
        assert struct is not None
        self.assertEqual([p["type"] for p in struct["pivots"]], ["H"])
        self.assertIsNotNone(struct["pending"])
        self.assertEqual(struct["pending"]["type"], "L")
        self.assertAlmostEqual(struct["pending"]["price"], 22000.0)

    def test_missing_trading_money_and_low_price_benchmark_precision(self) -> None:
        from finmind_stock_scanner import format_market_zigzag_lines

        # 模擬 0050 (< 1000 元) 且缺 Trading_money：應保留兩位小數且不出現 None／多餘逗號
        closes = [180.25, 195.45, 178.10, 192.30, 170.55, 185.40, 175.80]
        highs = [c + 1.0 for c in closes]
        lows = [c - 1.0 for c in closes]
        df = _make_market_df(closes, highs=highs, lows=lows, include_money=False)
        lines = format_market_zigzag_lines(df, window=60)
        self.assertEqual(len(lines), 2)
        self.assertNotIn("None", lines[0])
        self.assertNotIn(", ,", lines[0])
        self.assertNotIn("億", lines[0])
        self.assertIn("196.45", lines[0])
        self.assertIn("169.55", lines[0])

    def test_intraday_false_breakdown_spring_hammer_distinguished_from_confirmed_break(self) -> None:
        from finmind_stock_scanner import format_market_zigzag_lines

        # H1(24000) -> L1(22000) -> H2(23500) -> L2(21500) -> H3(22900) -> 盤中刺破 21500 至 21200，但收盤站回 21950
        legs = [
            np.linspace(23400, 23950, 3, endpoint=False),
            np.linspace(23950, 22050, 5, endpoint=False),
            np.linspace(22050, 23450, 4, endpoint=False),
            np.linspace(23450, 21550, 5, endpoint=False),
            np.linspace(21550, 22850, 4, endpoint=False),
            np.linspace(22850, 21950, 4, endpoint=True),
        ]
        closes = [round(float(x), 1) for seg in legs for x in seg]
        highs = [c + 50.0 for c in closes]
        lows = [c - 50.0 for c in closes]
        highs[3] = 24000.0
        lows[8] = 22000.0
        highs[12] = 23500.0
        lows[17] = 21500.0
        highs[21] = 22900.0
        lows[-1] = 21200.0  # 盤中刺破 21500，但收盤 21950 > 21500

        df = _make_market_df(closes, highs=highs, lows=lows)
        lines = format_market_zigzag_lines(df, window=60)
        self.assertEqual(len(lines), 2)
        self.assertIn("破底警戒線：21,500（盤中曾刺破，收盤站回）", lines[1])
        self.assertNotIn("展開新跌段", lines[1])

    def test_bull_trend_breakdown_below_turn_bearish_neckline_wording(self) -> None:
        from finmind_stock_scanner import format_market_zigzag_lines

        # L1(20000) -> H1(22500) -> L2(21000) -> H2(24000) -> 收盤重挫跌破 L2(21000) 至 20600
        legs = [
            np.linspace(20600, 20050, 4, endpoint=False),
            np.linspace(20050, 22450, 7, endpoint=False),
            np.linspace(22450, 21050, 5, endpoint=False),
            np.linspace(21050, 23950, 8, endpoint=False),
            np.linspace(23950, 20600, 8, endpoint=True),
        ]
        closes = [round(float(x), 1) for seg in legs for x in seg]
        highs = [c + 60.0 for c in closes]
        lows = [c - 60.0 for c in closes]
        lows[4] = 20000.0
        highs[11] = 22500.0
        lows[16] = 21000.0
        highs[24] = 24000.0
        lows[-1] = 20550.0

        df = _make_market_df(closes, highs=highs, lows=lows)
        lines = format_market_zigzag_lines(df, window=60)
        self.assertEqual(len(lines), 2)
        self.assertIn("多頭上升結構 (HH + HL)", lines[1])
        self.assertIn("⚠️ 已跌破結構轉空頸線 21,000（多頭結構遭破壞）", lines[1])

    def test_broadening_top_divergence_displays_high_pivot_rsi_in_line1(self) -> None:
        from finmind_stock_scanner import format_market_zigzag_lines

        # 擴張震盪 HH + LL：H1(23000, RSI 74) -> L1(21000) -> H2(24200, RSI 66) -> L2(20200) -> 反彈至 22800 (pending H)
        legs = [
            np.linspace(22200, 22950, 3, endpoint=False),
            np.linspace(22950, 21050, 6, endpoint=False),
            np.linspace(21050, 24150, 8, endpoint=False),
            np.linspace(24150, 20250, 9, endpoint=False),
            np.linspace(20250, 22800, 6, endpoint=True),
        ]
        closes = [round(float(x), 1) for seg in legs for x in seg]
        highs = [c + 50.0 for c in closes]
        lows = [c - 50.0 for c in closes]
        idx_h1, idx_l1, idx_h2, idx_l2 = 3, 9, 17, 26
        highs[idx_h1] = 23000.0
        lows[idx_l1] = 21000.0
        highs[idx_h2] = 24200.0
        lows[idx_l2] = 20200.0
        highs[-1] = 22850.0

        moneys = [600_000_000_000.0] * len(closes)
        moneys[idx_l1] = 600_000_000_000.0
        moneys[idx_l2] = 750_000_000_000.0  # 無殺盤量縮
        rsis = [50.0] * len(closes)
        rsis[idx_h1] = 74.0
        rsis[idx_h2] = 66.0  # 頂背離
        rsis[idx_l1] = 28.0
        rsis[idx_l2] = 24.0  # 無底背離

        df = _make_market_df(closes, highs=highs, lows=lows, moneys=moneys, rsis=rsis)
        lines = format_market_zigzag_lines(df, window=60)
        self.assertEqual(len(lines), 2)
        self.assertIn("擴張震盪結構 (HH + LL)", lines[1])
        self.assertIn("兩頭呈現 RSI 頂背離", lines[1])
        self.assertIn("RSI 74.0", lines[0])
        self.assertIn("RSI 66.0", lines[0])

    def test_integration_in_market_daily_trend_block_before_separator(self) -> None:
        from finmind_stock_scanner import build_market_daily_trend_block

        closes = (
            [45500, 47500, 49500]
            + [47000, 44000, 41000, 38000]
            + [40500, 42500, 44500]
            + [41500, 38500, 35500]
            + [38500, 41000, 42600]
            + [40500, 38500, 37000]
        )
        dates = pd.bdate_range("2026-10-01", periods=len(closes))
        df = pd.DataFrame(
            {
                "stock_id": ["TAIEX"] * len(closes),
                "date": dates.strftime("%Y-%m-%d"),
                "open": closes,
                "max": [c + 200.0 for c in closes],
                "min": [c - 200.0 for c in closes],
                "close": closes,
                "Trading_Volume": [9_000_000_000] * len(closes),
                "Trading_money": [750_000_000_000.0] * len(closes),
            }
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            mpath = Path(tmpdir) / "margin.json"
            mpath.write_text(json.dumps({}), encoding="utf-8")
            blk = build_market_daily_trend_block(df, benchmark_id="TAIEX", margin_history_path=mpath, days=10)

        self.assertIn("【台股大盤中長期結構卡】", blk)
        struct_part = blk.split("\n\n", 1)[0]
        self.assertIn("📈 近 120 日波段轉折結構", struct_part)
        self.assertIn("🧭 道氏結構判定", struct_part)

    def test_upside_zigzag_neutral_wording_both_variants(self) -> None:
        from finmind_stock_scanner import format_market_zigzag_lines

        # 1) 上升段未過前高 -> 反彈上行中，暫定高點
        legs_rebound = [
            np.linspace(23400, 23950, 3, endpoint=False),
            np.linspace(23950, 21500, 6, endpoint=False),
            np.linspace(21500, 23000, 5, endpoint=True),
        ]
        closes_reb = [round(float(x), 1) for seg in legs_rebound for x in seg]
        df_reb = _make_market_df(closes_reb)
        lines_reb = format_market_zigzag_lines(df_reb)
        self.assertIn("反彈上行中，暫定高點", lines_reb[0])

        # 2) 上升段已過前高 -> 創高推進中，暫定高點
        legs_break = [
            np.linspace(21800, 22350, 3, endpoint=False),
            np.linspace(22350, 20400, 6, endpoint=False),
            np.linspace(20400, 23500, 7, endpoint=True),
        ]
        closes_brk = [round(float(x), 1) for seg in legs_break for x in seg]
        df_brk = _make_market_df(closes_brk)
        lines_brk = format_market_zigzag_lines(df_brk)
        self.assertIn("創高推進中，暫定高點", lines_brk[0])

    def test_futures_net_oi_daily_change_sign_and_direction(self) -> None:
        from finmind_stock_scanner import build_market_structure_summary_lines

        df = _make_market_df([37000.0] * 10)
        df["date_str"] = df["date"]

        # 1) 外資淨空單由 -96,653 回補至 -91,932 (signed chg = +4,721) -> 空單減少 -4,721 口／回補
        lines_cover = build_market_structure_summary_lines(
            df, futures_info={"signed_net_oi": -91932.0, "net_oi_chg_1d": 4721.0}
        )
        txt_cover = "\n".join(lines_cover)
        self.assertIn("外資台指期淨空單 91,932 口（單日空單 -4,721 口／回補）", txt_cover)

        # 2) 外資淨空單由 -36,100 加空至 -38,500 (signed chg = -2,400) -> 空單增加 +2,400 口／加空
        lines_add_short = build_market_structure_summary_lines(
            df, futures_info={"signed_net_oi": -38500.0, "net_oi_chg_1d": -2400.0}
        )
        txt_add = "\n".join(lines_add_short)
        self.assertIn("外資台指期淨空單 38,500 口（單日空單 +2,400 口／加空）", txt_add)

        # 3) 外資淨多單 +12,000 (signed chg = +1,500) -> 多單增加 +1,500 口／加多
        lines_long = build_market_structure_summary_lines(
            df, futures_info={"signed_net_oi": 12000.0, "net_oi_chg_1d": 1500.0}
        )
        txt_long = "\n".join(lines_long)
        self.assertIn("外資台指期淨多單 12,000 口（單日多單 +1,500 口／加多）", txt_long)

    def test_after_hours_news_does_not_misalign_to_same_day_candle(self) -> None:
        from finmind_stock_scanner import align_news_with_price_action
        from news_intel_service import StockIntelCard, stock_card_to_alignable_items

        prices = pd.DataFrame(
            {
                "date": pd.bdate_range("2026-10-26", periods=7),
                "open": [100, 100, 100, 100, 100, 100, 104],
                "max": [101, 101, 101, 101, 101, 101, 110],
                "min": [99, 99, 99, 99, 99, 99, 100],
                "close": [100, 100, 100, 100, 100, 100, 100],
                "Trading_Volume": [1000, 1000, 1000, 1000, 1000, 1000, 2200],
            }
        )
        # 1) 最後一日 2026-11-03 16:45 盤後發布，尚未有次日 K 線 -> 不得誤判為 11-03 疑似利多出貨
        news_ah = [{"title": "法說釋出大單", "pub_date": "2026-11-03 16:45", "url": "", "summary": "盤後重訊"}]
        aligned_ah = align_news_with_price_action(news_ah, prices)
        self.assertEqual(aligned_ah[0]["session_timing"], "盤後")
        self.assertEqual(aligned_ah[0]["reaction_date"], "")
        self.assertIn("盤後發布：待次日開盤驗證量價", str(aligned_ah[0]["reaction_tag"]))

        # 2) 前一日 2026-11-02 15:30 盤後發布 -> 應對齊次日 2026-11-03 K 線
        news_prev_ah = [{"title": "前日盤後利多", "pub_date": "2026-11-02 15:30", "url": "", "summary": "盤後發布"}]
        aligned_prev = align_news_with_price_action(news_prev_ah, prices)
        self.assertEqual(aligned_prev[0]["session_timing"], "盤後")
        self.assertEqual(aligned_prev[0]["reaction_date"], "2026-11-03")
        self.assertIn("疑似利多出貨", str(aligned_prev[0]["reaction_tag"]))

        # 3) stock_card_to_alignable_items 應優先保留含時分之 pub_date
        card = StockIntelCard(
            stock_id="2886",
            stock_name="兆豐金",
            as_of="2026-11-03",
            mode="raw",
            raw_recent_articles=[{"title": "自結盈餘", "pub_date": "2026-11-03 17:10", "ymd": "2026-11-03"}],
        )
        items = stock_card_to_alignable_items(card)
        self.assertEqual(items[0]["pub_date"], "2026-11-03 17:10")

    def test_stage1_anti_early_exit_strict_4_of_4_per_price_rr_and_prompt_rules(self) -> None:
        from fundamental_config import PROMPT_TEMPLATES
        from taishin_config import TAISHIN_MORNING_STRATEGY_PROMPT
        import taishin_portfolio_service as tps

        # 1) 防賣飛嚴格 4/4：3/4（跌破 17MA、但低 Beta + 投信買 + 無爆量出貨）不得誤判為 STRONG_ONE_THIRD
        prof_3_of_4 = tps.compute_anti_early_exit_profile(
            cur_price=38.25,
            ma17=39.33,
            ma17_slope5_pct=-0.8,
            trust_5d_lots=5472.5,
            three_inst_5d_lots=-5174.3,
            is_climax_sell_bar=False,
            macro_tone="🔴 國際逆風警戒",
            beta_60d=0.30,
        )
        self.assertEqual(prof_3_of_4["passed_count"], 3)
        self.assertEqual(prof_3_of_4["mode"], "STANDARD_TRIM")
        self.assertNotIn("333 股", prof_3_of_4["summary_hint"])

        # 2) 各價位獨立 R/R 計算（含追價上限與 <1.3 警示）
        rr_txt = tps.compute_per_price_rr_summary(
            [{"tranche_no": 1, "limit_price_twd": 45.25}],
            chase_limit_price=45.50,
            tp1_price=48.35,
            sl_price=43.50,
        )
        self.assertIn("T1 45.25 ➔ R/R 1.77", rr_txt)
        self.assertIn("追價上限 45.50 ➔ R/R 1.43", rr_txt)

        rr_warn = tps.compute_per_price_rr_summary(
            [{"tranche_no": 1, "limit_price_twd": 46.20}],
            tp1_price=48.35,
            sl_price=43.50,
        )
        self.assertIn("⚠️<1.3", rr_warn)

        # 3) 憲法移除靜態 <= 25% 寫死且指向動態標頭；Stage 1 改以歷史 PE 區間優先
        self.assertNotIn("🔴紅燈 <= 25%", TAISHIN_MORNING_STRATEGY_PROMPT)
        self.assertIn("建議總持倉上限 為準", TAISHIN_MORNING_STRATEGY_PROMPT)
        self.assertIn("優先以個股近一年真實 PE 區間", PROMPT_TEMPLATES["full_diagnosis"])


if __name__ == "__main__":
    unittest.main()
