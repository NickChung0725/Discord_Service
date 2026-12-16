"""Global Macro & Overnight US Tech / Rates / FX Sensor (`taishin/macro_context.py`).

SASD v6.3.3:
- Uses zero extra third-party packages (`requests`).
- Fetches overnight US indices (`^SOX`, `^IXIC`, `^GSPC`), key AI/TW bellwethers (`TSM`, `NVDA`, `EWT`),
  risk gauge (`^VIX`), rates/USD (`^TNX`, `DX-Y.NYB`), and FX (`TWD=X`) from Yahoo Finance v8 Chart API.
- Delegates 48h international macro news crawling & free-tier AI fact distillation to
  `services.news_intel_service` (high cohesion, low coupling).
- Degrades gracefully on network errors so scheduled runs never crash.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import logging
import math
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)

YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
DEFAULT_TIMEOUT_SECONDS = 12
USER_AGENT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}

MACRO_SYMBOLS: tuple[tuple[str, str, str], ...] = (
    ("^SOX", "SOX", "費半指數"),
    ("^IXIC", "IXIC", "那斯達克"),
    ("^GSPC", "SP500", "標普500"),
    ("TSM", "TSM", "台積電ADR"),
    ("NVDA", "NVDA", "輝達NVDA"),
    ("EWT", "EWT", "台灣ETF"),
    ("^VIX", "VIX", "VIX恐慌"),
    ("^TNX", "TNX", "美債10年殖利率"),
    ("DX-Y.NYB", "DXY", "美元指數"),
    ("TWD=X", "USDTWD", "美元/台幣"),
)

_FX_24H_YAHOO_SYMBOLS = frozenset({"TWD=X", "DX-Y.NYB"})  # 近 24h 報價商品，不套用美股盤中偵測
_LEVEL_GAUGE_YAHOO_SYMBOLS = frozenset({"^VIX", "TWD=X", "^TNX", "DX-Y.NYB"})
_LEVEL_GAUGE_KEYS = frozenset({"VIX", "USDTWD", "TNX", "DXY"})
_US_EASTERN_TZ = ZoneInfo("America/New_York")


def _ts_to_market_date(ts_val: int | float | None, tz: ZoneInfo = _US_EASTERN_TZ) -> str:
    """將 Unix timestamp 轉為指定市場時區（預設美東 America/New_York）之 YYYY-MM-DD 日期字串。"""
    if ts_val is None:
        return ""
    try:
        return datetime.fromtimestamp(int(ts_val), tz=tz).strftime("%Y-%m-%d")
    except (OSError, TypeError, ValueError):
        return ""


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return num


def _calc_dividend_adjusted_return(
    cur_close: float,
    prev_close: float | None,
    *,
    cur_div: float = 0.0,
    cur_adj: float | None = None,
    prev_adj: float | None = None,
) -> tuple[float, float]:
    """計算含息還原之單日漲跌點數與漲跌幅 %（優先以當日 Dividends 加回分子，次以 adjclose 備援）。"""
    if prev_close is None or prev_close <= 0:
        return 0.0, 0.0
    if cur_div > 0:
        change = (cur_close + cur_div) - prev_close
        return change, (change / prev_close) * 100.0
    if (
        cur_adj is not None
        and prev_adj is not None
        and cur_adj > 0
        and prev_adj > 0
        and abs((cur_adj / prev_adj) - (cur_close / prev_close)) > 1e-3
    ):
        pct = ((cur_adj - prev_adj) / prev_adj) * 100.0
        return prev_close * (pct / 100.0), pct
    change = cur_close - prev_close
    return change, (change / prev_close) * 100.0


def fetch_yahoo_quote_snapshot(
    yahoo_symbol: str,
    *,
    session: Any | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any] | None:
    """Fetch latest daily close and dividend-adjusted 1-day change % for `yahoo_symbol` from Yahoo v8 Chart API."""
    encoded = quote(yahoo_symbol, safe="")
    url = YAHOO_CHART_URL.format(symbol=encoded)
    http = session or requests
    try:
        resp = http.get(
            url,
            params={"range": "10d", "interval": "1d", "events": "div,split"},
            headers=USER_AGENT_HEADERS,
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception as err:  # noqa: BLE001
        logger.warning("Macro Yahoo quote fetch failed for %s: %s", yahoo_symbol, err)
        return None

    try:
        result_list = (payload or {}).get("chart", {}).get("result") or []
        if not result_list:
            return None
        res0 = result_list[0]
        meta = res0.get("meta") or {}
        timestamps = res0.get("timestamp") or []
        indicators = res0.get("indicators") or {}
        quote_list = (indicators.get("quote") or [{}])[0]
        raw_closes = quote_list.get("close") or []
        adj_container = indicators.get("adjclose") or []
        raw_adjcloses = (
            (adj_container[0].get("adjclose") or [])
            if adj_container and isinstance(adj_container[0], Mapping)
            else []
        )

        # 解析 Yahoo v8 `events.dividends`（依美東市場交易日彙整當日現金股利，避免 UTC 午夜跨日漏配對）
        market_tz = _US_EASTERN_TZ
        tz_name = str(meta.get("exchangeTimezoneName") or "").strip()
        if tz_name:
            try:
                market_tz = ZoneInfo(tz_name)
            except Exception:  # noqa: BLE001
                market_tz = _US_EASTERN_TZ

        dividends_by_date: dict[str, float] = {}
        raw_divs = (res0.get("events") or {}).get("dividends") or {}
        if isinstance(raw_divs, Mapping):
            for ts_key, div_rec in raw_divs.items():
                if not isinstance(div_rec, Mapping):
                    continue
                amt = _safe_float(div_rec.get("amount"))
                if amt is None or amt <= 0:
                    continue
                div_ts = _safe_float(div_rec.get("date")) or _safe_float(ts_key)
                d_key = _ts_to_market_date(div_ts, tz=market_tz)
                if d_key:
                    dividends_by_date[d_key] = dividends_by_date.get(d_key, 0.0) + float(amt)

        valid_points: list[tuple[int | None, float, float | None]] = []
        for idx, raw_c in enumerate(raw_closes):
            c_val = _safe_float(raw_c)
            if c_val is not None and c_val > 0:
                ts = int(timestamps[idx]) if idx < len(timestamps) and timestamps[idx] is not None else None
                adj_val = _safe_float(raw_adjcloses[idx]) if idx < len(raw_adjcloses) else None
                if adj_val is not None and adj_val <= 0:
                    adj_val = None
                valid_points.append((ts, c_val, adj_val))

        # v7.0.3：僅當美股處於「已開盤且尚未收盤」之盤中時段（reg_start <= reg_ts < reg_end - 300 且 reg_start <= now_ts < reg_end），
        # 才丟棄當日未完成 K 棒並回退至最近一個已完成交易日；盤前（台灣 21:30 冬令）與週末 reg_ts < reg_start，必保留前一日真實收盤。
        reg_period = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
        reg_start = _safe_float(reg_period.get("start"))
        reg_end = _safe_float(reg_period.get("end"))
        reg_ts = _safe_float(meta.get("regularMarketTime"))
        now_ts = datetime.now(timezone.utc).timestamp()
        is_intraday = bool(
            yahoo_symbol not in _FX_24H_YAHOO_SYMBOLS
            and reg_start
            and reg_end
            and reg_ts
            and reg_start <= reg_ts < reg_end - 300
            and reg_start <= now_ts < reg_end
        )
        intraday_dropped = False
        if is_intraday and len(valid_points) >= 3:
            last_ts_pt = valid_points[-1][0]
            if last_ts_pt is not None and (
                _ts_to_market_date(last_ts_pt, tz=market_tz) == _ts_to_market_date(reg_ts, tz=market_tz)
            ):
                valid_points = valid_points[:-1]
                meta = {
                    **meta,
                    "regularMarketPrice": valid_points[-1][1],
                    "regularMarketTime": valid_points[-1][0],
                }
                intraday_dropped = True

        latest_price = _safe_float(meta.get("regularMarketPrice"))
        latest_ts: int | None = None
        latest_adj: float | None = None
        if valid_points:
            latest_ts, last_close, latest_adj = valid_points[-1]
            if latest_price is None or latest_price <= 0:
                latest_price = last_close

        if latest_price is None or latest_price <= 0:
            return None

        market_ts = meta.get("regularMarketTime") or latest_ts
        as_of_date = _ts_to_market_date(market_ts, tz=market_tz)
        last_bar_date = _ts_to_market_date(latest_ts, tz=market_tz)

        # 優先以美東交易日比對最後一根日 K 是否就是當日（避免除息日或大波動日 >3% 價差誤判）
        if as_of_date and last_bar_date:
            last_bar_is_today = last_bar_date == as_of_date
        else:
            last_bar_is_today = bool(
                valid_points and abs(valid_points[-1][1] - latest_price) / latest_price < 0.03
            )

        prev_close: float | None = None
        prev_adj: float | None = None
        if len(valid_points) >= 2:
            if last_bar_is_today:
                prev_close = valid_points[-2][1]
                prev_adj = valid_points[-2][2]
            else:
                prev_close = valid_points[-1][1]
                prev_adj = valid_points[-1][2]
                latest_adj = None
        elif len(valid_points) == 1 and not last_bar_is_today:
            prev_close = valid_points[-1][1]
            prev_adj = valid_points[-1][2]
            latest_adj = None
        if prev_close is None or prev_close <= 0:
            prev_close = _safe_float(meta.get("previousClose")) or _safe_float(meta.get("chartPreviousClose"))

        latest_div = dividends_by_date.get(as_of_date, 0.0) if as_of_date else 0.0
        change, change_pct = _calc_dividend_adjusted_return(
            latest_price,
            prev_close,
            cur_div=latest_div,
            cur_adj=latest_adj,
            prev_adj=prev_adj,
        )

        # Build recent 3~5 trading-day close & dividend-adjusted daily change % trajectory
        series_points: list[tuple[str, float, float | None]] = []
        for idx_pt, (ts_val, c_val, a_val) in enumerate(valid_points):
            d_label = _ts_to_market_date(ts_val, tz=market_tz)
            key_label = d_label or f"T-{len(valid_points) - idx_pt}"
            if series_points and series_points[-1][0] == key_label:
                series_points[-1] = (key_label, c_val, a_val)
            else:
                series_points.append((key_label, c_val, a_val))

        if series_points:
            last_d, last_c, last_a = series_points[-1]
            if last_bar_is_today or (as_of_date and as_of_date == last_d):
                series_points[-1] = (as_of_date or last_d, latest_price, last_a)
            elif as_of_date and as_of_date != last_d:
                series_points.append((as_of_date, latest_price, None))

        recent_3d: list[dict[str, Any]] = []
        if len(series_points) >= 2:
            start_idx = max(1, len(series_points) - 4)
            for i in range(start_idx, len(series_points)):
                d_str, cur_c, cur_a = series_points[i]
                prev_c, prev_a = series_points[i - 1][1], series_points[i - 1][2]
                step_div = dividends_by_date.get(d_str, 0.0) if not d_str.startswith("T-") else 0.0
                _, pct = _calc_dividend_adjusted_return(
                    cur_c, prev_c, cur_div=step_div, cur_adj=cur_a, prev_adj=prev_a
                )
                recent_3d.append(
                    {
                        "date": d_str if not d_str.startswith("T-") else "",
                        "close": round(cur_c, 2),
                        "change_pct": round(pct, 2),
                        "ex_dividend": round(step_div, 4),
                    }
                )
        elif latest_price > 0:
            recent_3d.append(
                {
                    "date": as_of_date,
                    "close": round(latest_price, 2),
                    "change_pct": round(change_pct, 2),
                    "ex_dividend": round(latest_div, 4),
                }
            )

        is_level_gauge = yahoo_symbol in _LEVEL_GAUGE_YAHOO_SYMBOLS
        step_strs: list[str] = []
        for step in recent_3d[-4:]:
            mm_dd = f"{step['date'][5:]} " if len(str(step.get("date", ""))) >= 10 else ""
            ex_d = _safe_float(step.get("ex_dividend")) or 0.0
            div_tag = f", 除息${ex_d:.2f}" if ex_d > 0 else ""
            if is_level_gauge:
                step_strs.append(f"{mm_dd}{step['close']:.2f} ({step['change_pct']:+.2f}%)")
            else:
                step_strs.append(f"{mm_dd}{step['change_pct']:+.2f}% (收{step['close']:.2f}{div_tag})")
        trend_3d_str = " ➔ ".join(step_strs)

        return {
            "symbol": yahoo_symbol,
            "price": round(latest_price, 2),
            "prev_close": round(prev_close, 2) if prev_close else None,
            "change": round(change, 2),
            "change_pct": round(change_pct, 2),
            "ex_dividend": round(latest_div, 4),
            "as_of_date": as_of_date,
            "intraday_dropped": intraday_dropped,
            "recent_3d": recent_3d,
            "trend_3d_str": trend_3d_str,
        }
    except Exception as err:  # noqa: BLE001
        logger.warning("Failed to parse Yahoo macro response for %s: %s", yahoo_symbol, err)
        return None


def fetch_macro_news_headlines(
    *,
    max_items: int = 8,
    session: Any | None = None,
    now_utc: datetime | None = None,
) -> list[dict[str, str]]:
    """Delegate macro news retrieval to `services.news_intel_service` (zero duplicated crawling)."""
    try:
        from services.news_intel_service import get_macro_intel

        card = get_macro_intel(session=session, now_utc=now_utc)
        out: list[dict[str, str]] = []
        for art in list(card.raw_articles or [])[:max_items]:
            out.append(
                {
                    "title": str(art.get("title") or "").strip(),
                    "source": str(art.get("source") or "").strip(),
                    "pub_time": str(art.get("pub_date") or "")[5:16],
                }
            )
        return out
    except Exception as err:  # noqa: BLE001
        logger.warning("Macro news delegation failed: %s", err)
        return []


def classify_macro_risk_tone(
    quotes: Mapping[str, Mapping[str, Any]],
    *,
    context_mode: str = "morning",
) -> tuple[str, str]:
    """Classify overnight international sentiment into 🔴 / 🟢 / 🟡 with tactical guidance."""
    if not quotes:
        return "🟡 國際資料待更新", "外部國際指數暫無即時報價，請以台股大盤紅綠燈與個股防守均線為主。"

    sox_chg = _safe_float((quotes.get("SOX") or {}).get("change_pct")) or 0.0
    tsm_chg = _safe_float((quotes.get("TSM") or {}).get("change_pct")) or 0.0
    ixic_chg = _safe_float((quotes.get("IXIC") or {}).get("change_pct")) or 0.0
    vix_price = _safe_float((quotes.get("VIX") or {}).get("price")) or 0.0
    vix_chg = _safe_float((quotes.get("VIX") or {}).get("change_pct")) or 0.0
    is_post_market = str(context_mode or "").strip().lower() == "post_market"

    # Panic-relief / sharp VIX collapse + strong semiconductor/equity rebound MUST NOT be mislabeled as 🔴 逆風
    if (sox_chg >= 2.0 or tsm_chg >= 2.5) and ixic_chg >= 1.0 and vix_chg <= -8.0:
        if is_post_market:
            return (
                "🟢 國際恐慌急退強彈",
                "最近一次美股費半與科技股強勁反彈且VIX恐慌顯著急挫，有助緩解賣壓；惟波動率水準仍偏高，布局宜守拉回支撐分批低接、切忌追高。",
            )
        return (
            "🟢 國際恐慌急退強彈",
            "隔夜美股費半／台積電ADR強勁反彈且VIX恐慌顯著急挫，有利台股早盤迎報復性反彈；惟VIX絕對水位仍偏高、震盪難免，嚴禁早盤盲目追高，宜藉彈檢視弱勢股或待盤中拉回支撐低接。",
        )

    vix_elevated_and_not_cooling = vix_price >= 26.0 and vix_chg > -5.0
    if sox_chg <= -2.5 or tsm_chg <= -3.0 or ixic_chg <= -2.2 or vix_elevated_and_not_cooling or vix_chg >= 15.0:
        if is_post_market:
            return (
                "🔴 國際逆風警戒",
                "最近一次美股費半／台積電ADR顯著回檔或VIX恐慌升溫，總體倉位宜採保守分批低接策略，嚴守下檔支撐與停損紀律。",
            )
        return (
            "🔴 國際逆風警戒",
            "隔夜費半／台積電ADR顯著回檔或VIX恐慌升溫，早盤嚴防權值與AI族群跳空賣壓，達標股優先鎖利、跌破防守線嚴禁凹單。",
        )

    if (sox_chg >= 1.2 or tsm_chg >= 1.5) and ixic_chg >= 0.5 and (vix_price == 0.0 or vix_price < 23.0):
        if is_post_market:
            return (
                "🟢 國際順風偏多",
                "最近一次美股科技與半導體走強，有利台股多頭情緒；惟布局仍須嚴守拉回支撐分批低接，切忌追高。",
            )
        return (
            "🟢 國際順風偏多",
            "隔夜美股科技與半導體走強，有利台股多頭續航；惟早盤若大幅開高逼近目標價，切忌追高，可順勢執行達標分批鎖利。",
        )

    if is_post_market:
        return (
            "🟡 國際中性震盪",
            "最近一次美股表現溫和或漲跌互見，回歸台股大盤結構、個股基本面與關鍵支撐紀律布局。",
        )
    return (
        "🟡 國際中性震盪",
        "隔夜國際盤表現溫和或漲跌互見，早盤回歸個股基本面劇本與關鍵均線支撐紀律操作。",
    )


def fetch_global_macro_context(
    *,
    session: Any | None = None,
    include_news: bool = True,
    context_mode: str = "morning",
    tw_latest_date: str | None = None,
) -> dict[str, Any]:
    """Assemble overnight US indices, TSM/NVDA/EWT, VIX, TNX, DXY, USD/TWD, and distilled macro news."""
    quotes: dict[str, dict[str, Any]] = {}
    for yahoo_sym, key, label in MACRO_SYMBOLS:
        snap = fetch_yahoo_quote_snapshot(yahoo_sym, session=session)
        if snap is not None:
            quotes[key] = {**snap, "key": key, "label": label}

    macro_news_block = ""
    headlines: list[dict[str, str]] = []
    macro_intel_card: Any | None = None
    if include_news:
        try:
            from services.news_intel_service import get_macro_intel, render_macro_prompt_block

            macro_intel_card = get_macro_intel(session=session)
            macro_news_block = render_macro_prompt_block(macro_intel_card)
            headlines = [
                {
                    "title": str(a.get("title") or "").strip(),
                    "source": str(a.get("source") or "").strip(),
                    "pub_time": str(a.get("pub_date") or "")[5:16],
                }
                for a in list(macro_intel_card.raw_articles or [])[:8]
            ]
        except Exception as err:  # noqa: BLE001
            logger.warning("Macro news intel fetch failed: %s", err)
            macro_news_block = "- 近 48 小時國際財經與產業事實摘要：暫無連線資料"

    risk_tone, risk_note = classify_macro_risk_tone(quotes, context_mode=context_mode)

    # 萃取美股實際收盤交易日（優先以費半/那指/標普為準）
    us_as_of_date = ""
    for k in ("SOX", "IXIC", "SP500", "TSM", "NVDA", "EWT"):
        d_str = str((quotes.get(k) or {}).get("as_of_date") or "").strip()
        if d_str:
            us_as_of_date = d_str
            break

    chip_parts: list[str] = []
    trajectory_lines: list[str] = []
    for _, key, label in MACRO_SYMBOLS:
        q = quotes.get(key)
        if not q:
            continue
        if key in _LEVEL_GAUGE_KEYS:
            chip_parts.append(f"{label} {q['price']} ({q['change_pct']:+.2f}%)")
        else:
            ex_d = _safe_float(q.get("ex_dividend")) or 0.0
            div_note = f"（除息 ${ex_d:.2f} 已還原）" if ex_d > 0 else ""
            chip_parts.append(f"{label} {q['change_pct']:+.2f}%{div_note}")
        t_str = str(q.get("trend_3d_str") or "").strip()
        if t_str:
            trajectory_lines.append(f"  * {label} ({key})：{t_str}")

    compact_line = " ｜ ".join(chip_parts) if chip_parts else "國際指數暫無連線報價"
    date_tag = f"（美東交易日 {us_as_of_date} 收盤）" if us_as_of_date else ""

    prompt_lines: list[str] = [
        f"- 國際盤氣候：{risk_tone}（{risk_note}）",
        f"- 隔夜關鍵指標{date_tag}：{compact_line}",
    ]
    if trajectory_lines:
        prompt_lines.append("- 近 3~5 日國際關鍵指標連續軌跡（判讀恐慌升溫/鈍化、利率美元與外資匯率趨勢）：")
        prompt_lines.extend(trajectory_lines)
    is_post_market = str(context_mode or "").strip().lower() == "post_market"
    tw_d = str(tw_latest_date or "").strip()
    if is_post_market and us_as_of_date and tw_d and us_as_of_date < tw_d:
        prompt_lines.append(
            f"- ⚠️ 時間軸防重複計價提醒：上述美股報價為美東 {us_as_of_date} 收盤（美東 {tw_d} 尚未收盤），"
            f"該日漲跌已於今日（{tw_d}）台股盤勢中消化反映，判讀總體倉位與進場節奏時請勿對前一日美股利空／利多重複計價。"
        )
    if macro_news_block:
        prompt_lines.append(macro_news_block)
    elif include_news:
        prompt_lines.append("- 近 48 小時國際財經與產業事實摘要：無重大異常新聞")

    return {
        "risk_tone": risk_tone,
        "risk_note": risk_note,
        "us_as_of_date": us_as_of_date,
        "quotes": quotes,
        "headlines": headlines,
        "macro_intel": macro_intel_card.to_dict() if macro_intel_card is not None else None,
        "compact_line": compact_line,
        "trajectory_lines": trajectory_lines,
        "prompt_block": "\n".join(prompt_lines),
    }


# --------------------------------------------------------------------------- #
# SASD v5.4.0-Phase3：加權 + 櫃買 (OTC) 雙核心紅綠燈策略路由
# --------------------------------------------------------------------------- #
from collections.abc import Sequence  # noqa: E402
from dataclasses import asdict, dataclass  # noqa: E402
import os  # noqa: E402
from typing import Literal  # noqa: E402

FUTURES_NET_SHORT_SURGE_LOTS = 3_500
FUTURES_TOTAL_NET_SHORT_LIMIT = 42_000


@dataclass(frozen=True)
class RegimeQuotaConfig:
    regime_state: Literal["GREEN_BULL", "YELLOW_ROTATION", "RED_DEFENSIVE"]
    max_right_breakout_picks: int      # 右側帶量突破單每日入選上限
    max_style_b_pullback_picks: int    # Style B 支撐回測低接單每日入選上限
    min_sector_breadth_pct: float      # 所屬細分產業站上 MA17 家數比最低門檻 (%)
    max_allowed_sector_pe_ratio: float # 允許之最高同產業相對本益比比值
    regime_summary_tag: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate_market_regime_quota(
    *,
    taiex_close: float,
    taiex_ma20: float,
    taiex_ma20_slope: float,
    otc_close: float,
    otc_ma20: float,
    otc_ma20_slope: float,
    foreign_futures_net_short_change: float = 0.0,
    foreign_futures_total_net_short: float = 0.0,
    futures_net_short_surge_lots: float = FUTURES_NET_SHORT_SURGE_LOTS,
    futures_total_net_short_limit: float = FUTURES_TOTAL_NET_SHORT_LIMIT,
) -> RegimeQuotaConfig:
    """依加權、櫃買與外資台指期淨空單，輸出當日策略配額。

    - `*_slope`：MA20 今日減前一日（< 0 代表下彎）。
    - `foreign_futures_net_short_change`：外資台指期單日淨空單增加口數（正值＝增加空單）。
    - `foreign_futures_total_net_short`：外資台指期總淨空單口數（正值）。
    """
    taiex_below = taiex_close < taiex_ma20
    otc_below = otc_close < otc_ma20
    both_below = taiex_below and otc_below
    slopes_down = taiex_ma20_slope < 0 and otc_ma20_slope < 0

    if both_below and slopes_down:
        return RegimeQuotaConfig(
            "RED_DEFENSIVE", 0, 1, 50.0, 0.85,
            "🔴 空頭防禦：加權與櫃買雙破 MA20 且下彎，關閉右側追高，Style B 最多 1 檔",
        )

    futures_stress = (
        foreign_futures_net_short_change >= futures_net_short_surge_lots
        or foreign_futures_total_net_short > futures_total_net_short_limit
    )
    if taiex_below or otc_below or futures_stress:
        return RegimeQuotaConfig(
            "YELLOW_ROTATION", 1, 3, 45.0, 1.05,
            "🟡 震盪分歧：僅限最強族群龍頭右側 1 檔，Style B 低接 3 檔",
        )

    return RegimeQuotaConfig(
        "GREEN_BULL", 3, 2, 30.0, 1.30,
        "🟢 多頭進攻：加權與櫃買站上 MA20，右側突破 3 檔、回測低接 2 檔",
    )


def fetch_yahoo_daily_closes(
    yahoo_symbol: str,
    *,
    range_str: str = "60d",
    session: Any | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> list[float]:
    """從 Yahoo Finance v8 Chart API 取得近期有效日收盤價序列（用於 `^TWII` 加權與 `^TWOII` 櫃買 MA20）。"""
    encoded = quote(yahoo_symbol, safe="")
    url = YAHOO_CHART_URL.format(symbol=encoded)
    http = session or requests
    try:
        resp = http.get(
            url,
            params={"range": range_str, "interval": "1d"},
            headers=USER_AGENT_HEADERS,
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        result_list = (payload or {}).get("chart", {}).get("result") or []
        if not result_list:
            return []
        quote_list = ((result_list[0].get("indicators") or {}).get("quote") or [{}])[0]
        raw_closes = quote_list.get("close") or []
        return [val for raw in raw_closes if (val := _safe_float(raw)) is not None and val > 0]
    except Exception as err:  # noqa: BLE001
        logger.debug("Yahoo daily closes fetch failed for %s: %s", yahoo_symbol, err)
        return []


def fetch_foreign_tx_futures_net_oi(
    *,
    as_of_date: str | None = None,
    finmind_token: str | None = None,
    session: Any | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[float, float, str] | None:
    """查詢 FinMind `TaiwanFuturesInstitutionalInvestors` 外資台指期 (TX) 有號淨未平倉口數與單日增減。

    回傳 ``(net_oi_change_1d_lots, signed_net_oi_lots, latest_date)``（正值=淨多單、負值=淨空單）；
    失敗或無資料時回傳 ``None``。
    """
    token = (finmind_token if finmind_token is not None else os.getenv("FINMIND_API_TOKEN", "")).strip()
    end_dt = datetime.strptime(as_of_date[:10], "%Y-%m-%d") if as_of_date else datetime.now(timezone.utc)
    start_str = (end_dt - timedelta(days=14)).strftime("%Y-%m-%d")
    end_str = end_dt.strftime("%Y-%m-%d")
    params: dict[str, str] = {
        "dataset": "TaiwanFuturesInstitutionalInvestors",
        "data_id": "TX",
        "start_date": start_str,
        "end_date": end_str,
    }
    if token:
        params["token"] = token

    http = session or requests
    try:
        resp = http.get("https://api.finmindtrade.com/api/v4/data", params=params, timeout=timeout)
        resp.raise_for_status()
        rows = (resp.json() or {}).get("data") or []
    except Exception as err:  # noqa: BLE001
        logger.debug("FinMind TX futures institutional fetch skipped/failed: %s", err)
        return None

    by_date: dict[str, float] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("name") or row.get("institutional_investors") or "").strip()
        if name not in ("外資", "外資及陸資", "Foreign_Investor"):
            continue
        dt = str(row.get("date") or "").strip()[:10]
        if not dt:
            continue
        net_oi = _safe_float(row.get("open_interest_net"))
        if net_oi is None:
            long_oi = _safe_float(row.get("long_open_interest_balance_volume")) or 0.0
            short_oi = _safe_float(row.get("short_open_interest_balance_volume")) or 0.0
            net_oi = long_oi - short_oi
        by_date[dt] = float(net_oi)

    if not by_date:
        return None
    sorted_dates = sorted(by_date.keys())
    latest_oi = by_date[sorted_dates[-1]]
    prev_oi = by_date[sorted_dates[-2]] if len(sorted_dates) >= 2 else latest_oi
    chg = round(latest_oi - prev_oi, 1)
    return chg, round(latest_oi, 1), sorted_dates[-1]


def fetch_foreign_tx_futures_net_short(
    *,
    as_of_date: str | None = None,
    finmind_token: str | None = None,
    session: Any | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[float, float]:
    """查詢 FinMind `TaiwanFuturesInstitutionalInvestors` 外資台指期 (TX) 未平倉淨空單與單日增減。

    回傳 ``(net_short_change_1d_lots, total_net_short_lots)``；失敗或無資料時優雅降級回 ``(0.0, 0.0)``。
    """
    res = fetch_foreign_tx_futures_net_oi(
        as_of_date=as_of_date,
        finmind_token=finmind_token,
        session=session,
        timeout=timeout,
    )
    if res is None:
        return 0.0, 0.0
    oi_chg, latest_oi, _ = res
    return round(-oi_chg, 1), round(max(0.0, -latest_oi), 1)


def quota_from_market_regime(market_regime: Mapping[str, Any] | None) -> RegimeQuotaConfig:
    """從 `market_regime` 字典還原 `RegimeQuotaConfig`；若無雙核心欄位則依燈號保守推導。"""
    if isinstance(market_regime, Mapping):
        raw_q = market_regime.get("regime_quota")
        if isinstance(raw_q, RegimeQuotaConfig):
            return raw_q
        if isinstance(raw_q, Mapping) and raw_q.get("regime_state") in (
            "GREEN_BULL",
            "YELLOW_ROTATION",
            "RED_DEFENSIVE",
        ):
            return RegimeQuotaConfig(
                regime_state=raw_q["regime_state"],
                max_right_breakout_picks=int(raw_q.get("max_right_breakout_picks", 1)),
                max_style_b_pullback_picks=int(raw_q.get("max_style_b_pullback_picks", 2)),
                min_sector_breadth_pct=float(raw_q.get("min_sector_breadth_pct", 45.0)),
                max_allowed_sector_pe_ratio=float(raw_q.get("max_allowed_sector_pe_ratio", 1.05)),
                regime_summary_tag=str(raw_q.get("regime_summary_tag") or ""),
            )
        light = str(market_regime.get("light") or "")
        if "🔴" in light:
            return RegimeQuotaConfig(
                "RED_DEFENSIVE", 0, 1, 50.0, 0.85,
                "🔴 空頭防禦：大盤紅燈防禦態勢，關閉右側追高，Style B 最多 1 檔",
            )
        if "🟢" in light:
            return RegimeQuotaConfig(
                "GREEN_BULL", 3, 2, 30.0, 1.30,
                "🟢 多頭進攻：大盤綠燈偏多，右側突破 3 檔、回測低接 2 檔",
            )
    return RegimeQuotaConfig(
        "YELLOW_ROTATION", 1, 3, 45.0, 1.05,
        "🟡 震盪分歧：僅限最強族群龍頭右側 1 檔，Style B 低接 3 檔",
    )


class RegimeRouter:
    """SASD v5.4.0 Phase 3 加權 + 櫃買 (OTC) 雙核心紅綠燈與外資期貨避險路由器。"""

    @staticmethod
    def compute_ma20_and_slope(closes: Sequence[float]) -> tuple[float, float, float] | None:
        clean = [float(c) for c in closes if _safe_float(c) is not None and float(c) > 0]
        if len(clean) < 20:
            return None
        close_t = clean[-1]
        ma20_t = sum(clean[-20:]) / 20.0
        ma20_prev = (sum(clean[-21:-1]) / 20.0) if len(clean) >= 21 else ma20_t
        return round(close_t, 2), round(ma20_t, 2), round(ma20_t - ma20_prev, 4)

    @classmethod
    def evaluate_from_series(
        cls,
        taiex_closes: Sequence[float],
        otc_closes: Sequence[float],
        *,
        foreign_futures_net_short_change: float = 0.0,
        foreign_futures_total_net_short: float = 0.0,
        futures_net_short_surge_lots: float = FUTURES_NET_SHORT_SURGE_LOTS,
        futures_total_net_short_limit: float = FUTURES_TOTAL_NET_SHORT_LIMIT,
    ) -> dict[str, Any] | None:
        t_stats = cls.compute_ma20_and_slope(taiex_closes)
        o_stats = cls.compute_ma20_and_slope(otc_closes)
        if t_stats is None or o_stats is None:
            return None
        quota = evaluate_market_regime_quota(
            taiex_close=t_stats[0],
            taiex_ma20=t_stats[1],
            taiex_ma20_slope=t_stats[2],
            otc_close=o_stats[0],
            otc_ma20=o_stats[1],
            otc_ma20_slope=o_stats[2],
            foreign_futures_net_short_change=foreign_futures_net_short_change,
            foreign_futures_total_net_short=foreign_futures_total_net_short,
            futures_net_short_surge_lots=futures_net_short_surge_lots,
            futures_total_net_short_limit=futures_total_net_short_limit,
        )
        return {
            "quota": quota.to_dict(),
            "taiex": {"close": t_stats[0], "ma20": t_stats[1], "ma20_slope": t_stats[2]},
            "otc": {"close": o_stats[0], "ma20": o_stats[1], "ma20_slope": o_stats[2]},
            "futures": {
                "foreign_net_short_change": foreign_futures_net_short_change,
                "foreign_total_net_short": foreign_futures_total_net_short,
            },
        }

    @classmethod
    def fetch_live_dual_regime(
        cls,
        *,
        taiex_closes: Sequence[float] | None = None,
        otc_closes: Sequence[float] | None = None,
        as_of_date: str | None = None,
        finmind_token: str | None = None,
        session: Any | None = None,
        futures_net_short_surge_lots: float = FUTURES_NET_SHORT_SURGE_LOTS,
        futures_total_net_short_limit: float = FUTURES_TOTAL_NET_SHORT_LIMIT,
        futures_oi_tuple: tuple[float, float, str] | None = None,
    ) -> dict[str, Any] | None:
        t_series = list(taiex_closes) if taiex_closes else fetch_yahoo_daily_closes("^TWII", session=session)
        o_series = list(otc_closes) if otc_closes else fetch_yahoo_daily_closes("^TWOII", session=session)
        if len(t_series) < 20 or len(o_series) < 20:
            return None
        if futures_oi_tuple is not None:
            oi_chg, latest_oi, _ = futures_oi_tuple
            fut_chg = round(-oi_chg, 1)
            fut_tot = round(max(0.0, -latest_oi), 1)
        else:
            fut_chg, fut_tot = fetch_foreign_tx_futures_net_short(
                as_of_date=as_of_date, finmind_token=finmind_token, session=session
            )
        return cls.evaluate_from_series(
            t_series,
            o_series,
            foreign_futures_net_short_change=fut_chg,
            foreign_futures_total_net_short=fut_tot,
            futures_net_short_surge_lots=futures_net_short_surge_lots,
            futures_total_net_short_limit=futures_total_net_short_limit,
        )
