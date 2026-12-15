"""Discord command registration for /stock_ai.

Upgraded to run the full on-demand Investment Committee pipeline (single-stock
deep diagnosis or multi-stock horizontal comparison) with Vertex AI Batch API
default (`online_mode=False`) and optional real-time Vertex AI Online Mode
(`online_mode=True`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import logging
from pathlib import Path
import re
import sys
from typing import Any

import discord
from discord import app_commands

_ROOT = Path(__file__).resolve().parent.parent
for _sub in (_ROOT, _ROOT / "services", _ROOT / "quant", _ROOT / "taishin"):
    if str(_sub) not in sys.path:
        sys.path.insert(0, str(_sub))

from ai_committee_schemas import PLAYBOOK_LABELS
from alignment_ai_picker import run_custom_committee_pipeline, wantgoo_chart_url
from fundamental_analyzer import FundamentalAnalyzer
from fundamental_cache import FundamentalCacheManager
from portal_publisher import record_and_publish_custom_report

logger = logging.getLogger(__name__)

_STOCK_ID_PATTERN = re.compile(r"^\d{4,6}$")
_MAX_MULTI_STOCKS = 6
_MAX_CONCURRENT_TASKS = 2
_RANK_EMOJI = {1: "🥇", 2: "🥈", 3: "🥉"}

# 追蹤執行中之背景分析任務，避免重複送出與過度併發
_ACTIVE_TASKS: dict[tuple[int, tuple[str, ...]], asyncio.Task[Any]] = {}


def _parse_symbols(raw_symbol: str) -> list[str]:
    """解析單股或逗號／空白分隔多股（如 '2357, 2330'），去重並保留順序。"""
    tokens = [t.strip() for t in re.split(r"[,，\s]+", raw_symbol.strip()) if t.strip()]
    unique_tokens: list[str] = []
    for t in tokens:
        if t not in unique_tokens:
            unique_tokens.append(t)
    return unique_tokens


def _split_discord_chunks(text: str, max_len: int = 1900) -> list[str]:
    """將過長文字安全切分成符合 Discord 單則限制 (<= 2000 字) 的文字塊，優先在換行處切割。"""
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in text.splitlines(keepends=True):
        if current_len + len(line) > max_len and current:
            chunks.append("".join(current))
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += len(line)
    if current:
        chunks.append("".join(current))
    return chunks


def _fmt_elapsed(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return ""
    sec_i = int(round(seconds))
    if sec_i < 60:
        return f"{sec_i} 秒"
    mins, rem = divmod(sec_i, 60)
    return f"{mins} 分 {rem} 秒"


def _clip_text(text: object, limit: int) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)] + "…"


class StockWarRoomView(discord.ui.View):
    def __init__(
        self,
        *,
        war_room_url: str | None = None,
        chart_url: str | None = None,
        stock_id: str | None = None,
        portal_report_url: str | None = None,
    ) -> None:
        super().__init__(timeout=None)
        if portal_report_url:
            self.add_item(
                discord.ui.Button(
                    label="🌐 開啟完整比較戰情頁",
                    style=discord.ButtonStyle.link,
                    url=portal_report_url,
                )
            )
        if stock_id:
            self.add_item(
                discord.ui.Button(
                    label="📈 玩股網技術線圖",
                    style=discord.ButtonStyle.link,
                    url=wantgoo_chart_url(stock_id),
                )
            )
        if war_room_url:
            self.add_item(
                discord.ui.Button(
                    label="📊 全方位戰情室（含財報+K線）",
                    style=discord.ButtonStyle.link,
                    url=war_room_url,
                )
            )
        elif chart_url:
            self.add_item(
                discord.ui.Button(
                    label="📈 開啟技術面互動 K 線圖",
                    style=discord.ButtonStyle.link,
                    url=chart_url,
                )
            )


def _format_ack_text(
    stock_ids: list[str],
    *,
    online_mode: bool,
    force_refresh: bool,
    progress_line: str,
) -> str:
    mode_desc = (
        "⚡ 即時模式（預估 1~3 分鐘）"
        if online_mode
        else "📦 離線批次模式（省 50% 費用，預估 15~45 分鐘）"
    )
    refresh_desc = "強制重抓最新財報並重審" if force_refresh else "沿用當期財報快取"
    return (
        "🚀 **已受理自選投資委員會深度分析**\n"
        f"• 標的：`{'`、`'.join(stock_ids)}`（共 {len(stock_ids)} 檔）\n"
        f"• 模式：{mode_desc}\n"
        f"• 資料更新：{refresh_desc}\n"
        f"• 目前進度：{progress_line}\n"
        "※ 完成後將在本頻道標記您並附上結論與戰情比較頁連結。"
    )


def format_custom_committee_discord_message(
    payload: Mapping[str, Any],
    *,
    user_mention: str = "",
    custom_report_url: str | None = None,
) -> str:
    """將自選投資委員會結果格式化為精簡、手機好讀之 Discord 決策快報。"""
    stock_ids = [str(s) for s in (payload.get("stock_ids") or [])]
    dt_str = str(payload.get("date") or "")
    online_mode = bool(payload.get("online_mode", False))
    mode_label = "即時模式" if online_mode else "離線批次模式"
    elapsed_str = _fmt_elapsed(payload.get("elapsed_seconds"))
    decision = payload.get("decision") if isinstance(payload.get("decision"), Mapping) else {}
    audit_map = payload.get("audit") if isinstance(payload.get("audit"), Mapping) else {}
    cand_rows = payload.get("candidate_rows") if isinstance(payload.get("candidate_rows"), Mapping) else {}
    war_rooms = payload.get("war_room_urls") if isinstance(payload.get("war_room_urls"), Mapping) else {}
    market_regime = payload.get("market_regime") if isinstance(payload.get("market_regime"), Mapping) else {}
    failures = list(payload.get("failures") or [])

    top_picks = list(decision.get("top_picks") or [])
    watchlist = list(decision.get("watchlist") or [])
    avoid = list(decision.get("avoid") or [])

    lines: list[str] = []
    done_meta = "｜".join(p for p in (f"耗時 {elapsed_str}" if elapsed_str else "", mode_label) if p)
    prefix = f"{user_mention} " if user_mention else ""
    lines.append(f"{prefix}✅ 自選投資委員會分析完成！（{done_meta}）")
    if custom_report_url:
        lines.append(f"🌐 [開啟本次完整比較戰情頁（含橫向對照表、價位尺規與內嵌 K 線）]({custom_report_url})")

    scope_label = f"{len(stock_ids)} 檔橫向比較" if len(stock_ids) > 1 else "單股深度健診"
    lines.append(f"🎯 **【自選投資委員會深度診斷】{dt_str}｜{scope_label}**")

    regime_parts: list[str] = []
    if market_regime.get("light"):
        light_s = str(market_regime.get("light")).strip()
        status_s = str(market_regime.get("status") or "").split("（")[0].strip()
        regime_parts.append(f"{light_s} {status_s}".strip())
    rec_exp = decision.get("recommended_total_exposure_pct")
    if rec_exp is not None and rec_exp != "":
        regime_parts.append(f"建議總持倉上限 {rec_exp}%")
    if regime_parts:
        lines.append("🚦 " + " ｜ ".join(regime_parts))

    pk_reason = str(decision.get("cross_stock_pk_reasoning") or "").strip()
    if len(stock_ids) > 1 and pk_reason:
        lines.append(f"⚖️ **跨股比較總結論**：{_clip_text(pk_reason, 220)}")
    elif decision.get("market_comment"):
        lines.append(f"📝 {_clip_text(decision.get('market_comment'), 180)}")

    def _name_of(sid: str, item: Mapping[str, Any]) -> str:
        crow = cand_rows.get(sid) if isinstance(cand_rows.get(sid), Mapping) else {}
        return str(item.get("stock_name") or crow.get("stock_name") or "").strip()

    def _inline_links(sid: str) -> str:
        parts = [f"📈 [玩股網](<{wantgoo_chart_url(sid)}>)"]
        wr = war_rooms.get(sid)
        if wr:
            parts.append(f"📊 [戰情室](<{wr}>)")
        return " ".join(parts)

    if top_picks:
        lines.append("")
        for idx, pick in enumerate(top_picks, start=1):
            sid = str(pick.get("stock_id") or "")
            sname = _name_of(sid, pick)
            rank_no = pick.get("rank", idx)
            medal = _RANK_EMOJI.get(rank_no, "🏅")
            score = pick.get("score", "N/A")
            aud = (
                pick.get("audit")
                if isinstance(pick.get("audit"), Mapping)
                else (audit_map.get(sid) if isinstance(audit_map.get(sid), Mapping) else {})
            ) or {}
            w_pct = aud.get("Allocation_Weight_Pct")
            pb_code = str(aud.get("Execution_Playbook") or aud.get("Execution_Tactic") or "")
            pb_label = PLAYBOOK_LABELS.get(pb_code, pb_code)
            head_tags = [f"綜合 {score} 分"]
            if w_pct not in (None, ""):
                head_tags.append(f"權重 {w_pct}%")
            if pb_label:
                head_tags.append(pb_label)
            lines.append(f"{medal} **#{rank_no} `{sid}` {sname}**（{'｜'.join(head_tags)}）")

            tranches = aud.get("Entry_Tranches") if isinstance(aud.get("Entry_Tranches"), list) else []
            if tranches:
                t_prices = " / ".join(
                    f"{float(tr['limit_price_twd']):.1f}"
                    for tr in tranches
                    if isinstance(tr, Mapping) and tr.get("limit_price_twd")
                )
            else:
                t_prices = " / ".join(
                    f"{float(p):.1f}"
                    for p in (
                        aud.get("Tier1_Entry_Price"),
                        aud.get("Tier2_Entry_Price"),
                        aud.get("Tier3_Entry_Price"),
                    )
                    if p not in (None, "")
                )
            plan_parts: list[str] = []
            if t_prices:
                plan_parts.append(f"掛單 `{t_prices}`")
            if aud.get("TP1_Target_Or_POC") not in (None, ""):
                plan_parts.append(f"TP1 `{float(aud['TP1_Target_Or_POC']):.1f}`")
            if aud.get("Hard_Stop_Loss") not in (None, ""):
                plan_parts.append(f"停損 `{float(aud['Hard_Stop_Loss']):.1f}`")
            rr_val = aud.get("RR_TP1") or aud.get("Deterministic_RR")
            if rr_val not in (None, ""):
                plan_parts.append(f"R/R `{rr_val}`")
            if aud.get("Red_Team_Severity"):
                plan_parts.append(f"紅軍 `{aud['Red_Team_Severity']}`")
            plan_parts.append(_inline_links(sid))
            lines.append("   └ " + "｜".join(plan_parts))

            note_txt = aud.get("Sizing_Note") or pick.get("tactical_type") or ""
            if note_txt:
                lines.append(f"   └ {_clip_text(note_txt, 110)}")
            if len(stock_ids) == 1 and aud.get("Committee_Debate_Summary"):
                lines.append(f"   └ 🗣️ {_clip_text(aud['Committee_Debate_Summary'], 150)}")
    else:
        lines.append("\n🛡️ **本次無達標進場標的（0 檔嚴選）**，請參考下方觀察／避開診斷理由。")

    if watchlist:
        lines.append("\n👀 **觀察名單**")
        for item in watchlist:
            sid = str(item.get("stock_id") or "")
            sname = _name_of(sid, item)
            lines.append(
                f"• `{sid}` {sname}：{_clip_text(item.get('reason'), 120)} {_inline_links(sid)}"
            )

    if avoid:
        lines.append("\n⚠️ **建議避開**")
        for item in avoid:
            sid = str(item.get("stock_id") or "")
            sname = _name_of(sid, item)
            lines.append(
                f"• `{sid}` {sname}：{_clip_text(item.get('reason'), 120)} {_inline_links(sid)}"
            )

    if failures:
        fail_str = "、".join(f"`{f.get('stock_id')}`（{_clip_text(f.get('reason'), 40)}）" for f in failures)
        lines.append(f"\n❗ 無法完成分析：{fail_str}")

    lines.append("\n※ 本報告為台股盤後基本面與結構基準藍圖（不含隔夜美股波動），僅供研究參考，不構成投資建議。")
    return "\n".join(lines)


def register_stock_ai_command(tree: app_commands.CommandTree) -> None:
    cache = FundamentalCacheManager()
    analyzer = FundamentalAnalyzer(cache)

    @tree.command(
        name="stock_ai",
        description="自選單股／多股完整投資委員會分析（基本面、研究總監、紅軍風控、首席投資長）",
    )
    @app_commands.describe(
        symbol="台股代號（必填，單股如 2357，或多股比較如 2357,2330，最多 6 檔）",
        online_mode="即時模式（預設 False 走離線批次省 50% 約 15~45 分鐘；True 約 1~3 分鐘）",
        force_refresh="是否強制重抓最新財報並重跑基本面審計（預設 False 沿用快取）",
    )
    async def stock_ai(
        interaction: discord.Interaction,
        symbol: str,
        online_mode: bool = False,
        force_refresh: bool = False,
    ) -> None:
        stock_ids = _parse_symbols(symbol)
        if not stock_ids or any(not _STOCK_ID_PATTERN.fullmatch(sid) for sid in stock_ids):
            await interaction.response.send_message(
                "⚠️ `symbol` 必須是 4~6 位數字台股代號（多股請用逗號或空白分隔，例如 `2357,2330`）。",
                ephemeral=True,
            )
            return

        if len(stock_ids) > _MAX_MULTI_STOCKS:
            await interaction.response.send_message(
                f"⚠️ 單次比較最多支援 {_MAX_MULTI_STOCKS} 檔股票。",
                ephemeral=True,
            )
            return

        # 清理已結束任務並檢查防重入與併發上限
        for k, t in list(_ACTIVE_TASKS.items()):
            if t.done():
                _ACTIVE_TASKS.pop(k, None)

        channel_id = int(getattr(interaction.channel, "id", 0) or 0)
        task_key = (channel_id, tuple(stock_ids))
        if task_key in _ACTIVE_TASKS:
            await interaction.response.send_message(
                "⏳ 相同標的組合正在分析中，請稍候本頻道完成通知。",
                ephemeral=True,
            )
            return
        if len(_ACTIVE_TASKS) >= _MAX_CONCURRENT_TASKS:
            await interaction.response.send_message(
                f"⚠️ 目前已有 {_MAX_CONCURRENT_TASKS} 筆自選分析執行中，請待其中一筆完成後再試。",
                ephemeral=True,
            )
            return

        # 依實際執行階段動態計算總步數（單股略過跨股研究總監）
        stage_order = (
            ["sync", "stage1", "red_team", "cio", "publish"]
            if len(stock_ids) == 1
            else ["sync", "stage1", "quality_select", "red_team", "cio", "publish"]
        )
        total_steps = len(stage_order)

        await interaction.response.send_message(
            _format_ack_text(
                stock_ids,
                online_mode=online_mode,
                force_refresh=force_refresh,
                progress_line=f"⏳ [1/{total_steps}] 啟動分析任務中…",
            )
        )

        # 取得 Bot Token 驅動之 PartialMessage，徹底避開 15 分鐘 Interaction Webhook 逾時
        bot_ack_msg: Any = None
        channel = interaction.channel
        try:
            orig_msg = await interaction.original_response()
            if channel is not None and hasattr(channel, "get_partial_message"):
                bot_ack_msg = channel.get_partial_message(orig_msg.id)
            else:
                bot_ack_msg = orig_msg
        except Exception:  # noqa: BLE001
            bot_ack_msg = None

        user_mention = getattr(interaction.user, "mention", "") or ""

        async def _safe_edit_ack(progress_line: str) -> None:
            if bot_ack_msg is None:
                return
            try:
                await bot_ack_msg.edit(
                    content=_format_ack_text(
                        stock_ids,
                        online_mode=online_mode,
                        force_refresh=force_refresh,
                        progress_line=progress_line,
                    )
                )
            except Exception:  # noqa: BLE001
                logger.debug("Skipped editing /stock_ai progress message", exc_info=True)

        async def _on_progress(stage_key: str, detail: str) -> None:
            idx = stage_order.index(stage_key) + 1 if stage_key in stage_order else 1
            await _safe_edit_ack(f"⏳ [{idx}/{total_steps}] {detail}")

        async def _send_to_channel(content: str, *, view: discord.ui.View | None = None) -> None:
            kwargs: dict[str, Any] = {
                "allowed_mentions": discord.AllowedMentions(users=True),
            }
            if view is not None:
                kwargs["view"] = view
            if channel is not None and hasattr(channel, "send"):
                if bot_ack_msg is not None:
                    kwargs["reference"] = bot_ack_msg
                await channel.send(content, **kwargs)
            else:
                kwargs.pop("reference", None)
                await interaction.followup.send(content, **kwargs)

        async def _background_runner() -> None:
            try:
                payload = await run_custom_committee_pipeline(
                    stock_ids,
                    online_mode=online_mode,
                    force_refresh=force_refresh,
                    cache=cache,
                    analyzer=analyzer,
                    on_progress=_on_progress,
                )

                custom_report_url: str | None = None
                try:
                    pub_info = await asyncio.to_thread(record_and_publish_custom_report, payload)
                    custom_report_url = pub_info.get("custom_report_url")
                except Exception:  # noqa: BLE001
                    logger.warning("Failed to publish custom report to portal", exc_info=True)

                await _safe_edit_ack(f"✅ [{total_steps}/{total_steps}] 分析與報告發布完成！")

                full_msg = format_custom_committee_discord_message(
                    payload,
                    user_mention=user_mention,
                    custom_report_url=custom_report_url,
                )
                war_rooms = payload.get("war_room_urls") if isinstance(payload.get("war_room_urls"), Mapping) else {}
                single_sid = stock_ids[0] if len(stock_ids) == 1 else None
                view = StockWarRoomView(
                    war_room_url=str(war_rooms.get(single_sid)) if (single_sid and war_rooms.get(single_sid)) else None,
                    stock_id=single_sid,
                    portal_report_url=custom_report_url,
                )

                chunks = _split_discord_chunks(full_msg)
                for idx_c, chunk in enumerate(chunks):
                    await _send_to_channel(chunk, view=view if idx_c == len(chunks) - 1 else None)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Custom /stock_ai committee pipeline failed for %s", stock_ids)
                await _safe_edit_ack(f"❌ 執行失敗：{type(exc).__name__}")
                err_msg = (
                    f"{user_mention} ❌ 自選投資委員會分析失敗（`{'`、`'.join(stock_ids)}`）："
                    f"{_clip_text(exc, 250)}"
                ).strip()
                try:
                    await _send_to_channel(err_msg)
                except Exception:  # noqa: BLE001
                    logger.exception("Failed to notify user of /stock_ai failure")
            finally:
                _ACTIVE_TASKS.pop(task_key, None)

        task = asyncio.create_task(_background_runner())
        _ACTIVE_TASKS[task_key] = task
