"""Tests for /stock_ai command registration, parameters, and async background execution."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from services import stock_ai_command


class TestStockAICommandRegistration(unittest.TestCase):
    def test_command_parameters_are_minimal_three(self) -> None:
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        with (
            patch.object(stock_ai_command, "FundamentalCacheManager"),
            patch.object(stock_ai_command, "FundamentalAnalyzer"),
        ):
            stock_ai_command.register_stock_ai_command(bot.tree)

        cmd = bot.tree.get_command("stock_ai")
        self.assertIsNotNone(cmd)
        param_names = [p.name for p in cmd.parameters]
        self.assertEqual(param_names, ["symbol", "online_mode", "force_refresh"])
        self.assertNotIn("prompt", param_names)
        self.assertNotIn("tier", param_names)

        online_param = next(p for p in cmd.parameters if p.name == "online_mode")
        refresh_param = next(p for p in cmd.parameters if p.name == "force_refresh")
        self.assertIs(online_param.default, False)
        self.assertIs(refresh_param.default, False)

    def test_format_custom_committee_discord_message_multi_stock(self) -> None:
        payload = {
            "run_id": "20261215_150000_2330_2454",
            "date": "2026-12-15",
            "online_mode": False,
            "elapsed_seconds": 125.4,
            "stock_ids": ["2330", "2454"],
            "market_regime": {"light": "🟡黃燈", "status": "區間震盪（正常）"},
            "candidate_rows": {
                "2330": {"stock_id": "2330", "stock_name": "台積電"},
                "2454": {"stock_id": "2454", "stock_name": "聯發科"},
            },
            "war_room_urls": {
                "2330": "https://example.github.io/repo/charts/2330_fund.html",
                "2454": "https://example.github.io/repo/charts/2454_fund.html",
            },
            "decision": {
                "recommended_total_exposure_pct": 40,
                "cross_stock_pk_reasoning": "台積電毛利擴張領先，聯發科短線乖離偏高建議等拉回。",
                "top_picks": [
                    {
                        "rank": 1,
                        "stock_id": "2330",
                        "stock_name": "台積電",
                        "score": 91,
                        "tactical_type": "二階防踏空",
                        "audit": {
                            "Execution_Playbook": "TWO_TIER_CORE",
                            "Allocation_Weight_Pct": 25,
                            "Entry_Tranches": [
                                {"tranche_no": 1, "limit_price_twd": 1050.0, "weight_pct": 50},
                                {"tranche_no": 2, "limit_price_twd": 1020.0, "weight_pct": 50},
                            ],
                            "TP1_Target_Or_POC": 1150.0,
                            "Hard_Stop_Loss": 985.0,
                            "RR_TP1": 2.1,
                            "Red_Team_Severity": "LOW",
                            "Sizing_Note": "基本面與籌碼雙強，優先配置。",
                        },
                    }
                ],
                "watchlist": [
                    {"stock_id": "2454", "stock_name": "聯發科", "reason": "短線乖離偏高，等回測月線。"}
                ],
                "avoid": [],
            },
            "audit": {},
            "failures": [],
        }
        msg = stock_ai_command.format_custom_committee_discord_message(
            payload,
            user_mention="<@123>",
            custom_report_url="https://example.github.io/repo/?tab=custom&run=20261215_150000_2330_2454",
        )
        self.assertIn("<@123>", msg)
        self.assertIn("離線批次模式", msg)
        self.assertIn("2 分 5 秒", msg)
        self.assertIn("跨股比較總結論", msg)
        self.assertIn("2330", msg)
        self.assertIn("1050.0 / 1020.0", msg)
        self.assertIn("2454", msg)
        self.assertIn("?tab=custom&run=20261215_150000_2330_2454", msg)
        # 驗證文案純淨規範（不含開發內部代號）
        for forbidden in ("SASD", "v7.", "Agent 1", "Stage 0", "0-Token"):
            self.assertNotIn(forbidden, msg)


class TestStockAICommandAsyncFlow(unittest.IsolatedAsyncioTestCase):
    async def test_background_task_uses_bot_partial_message_and_channel_send(self) -> None:
        stock_ai_command._ACTIVE_TASKS.clear()
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        with (
            patch.object(stock_ai_command, "FundamentalCacheManager"),
            patch.object(stock_ai_command, "FundamentalAnalyzer"),
        ):
            stock_ai_command.register_stock_ai_command(bot.tree)

        cmd = bot.tree.get_command("stock_ai")
        self.assertIsNotNone(cmd)

        partial_msg = MagicMock()
        partial_msg.edit = AsyncMock()
        channel = MagicMock()
        channel.id = 999
        channel.get_partial_message = MagicMock(return_value=partial_msg)
        channel.send = AsyncMock()

        interaction = MagicMock()
        interaction.channel = channel
        interaction.user = SimpleNamespace(mention="<@42>")
        interaction.response = MagicMock()
        interaction.response.send_message = AsyncMock()
        interaction.original_response = AsyncMock(return_value=SimpleNamespace(id=777))
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()

        fake_payload = {
            "run_id": "20261215_150100_2330",
            "date": "2026-12-15",
            "online_mode": True,
            "elapsed_seconds": 18.0,
            "stock_ids": ["2330"],
            "market_regime": {"light": "🟢綠燈", "status": "多頭"},
            "candidate_rows": {"2330": {"stock_id": "2330", "stock_name": "台積電"}},
            "war_room_urls": {"2330": "https://example.github.io/repo/charts/2330_fund.html"},
            "decision": {"top_picks": [], "watchlist": [], "avoid": [], "market_comment": "測試完成"},
            "audit": {},
            "failures": [],
        }

        async def _fake_pipeline(stock_ids, **kwargs):
            cb = kwargs.get("on_progress")
            if cb:
                await cb("stage1", "基本面審計中…")
            return fake_payload

        with (
            patch.object(stock_ai_command, "run_custom_committee_pipeline", side_effect=_fake_pipeline),
            patch.object(
                stock_ai_command,
                "record_and_publish_custom_report",
                return_value={"custom_report_url": "https://example.github.io/repo/?tab=custom&run=20261215_150100_2330"},
            ),
        ):
            await cmd.callback(interaction, symbol="2330", online_mode=True, force_refresh=False)
            # 等待背景 task 完成
            tasks = list(stock_ai_command._ACTIVE_TASKS.values())
            self.assertEqual(len(tasks), 1)
            await asyncio.gather(*tasks)

        interaction.response.send_message.assert_awaited_once()
        channel.get_partial_message.assert_called_once_with(777)
        self.assertGreaterEqual(partial_msg.edit.await_count, 2)
        channel.send.assert_awaited_once()
        interaction.followup.send.assert_not_awaited()
        self.assertEqual(len(stock_ai_command._ACTIVE_TASKS), 0)

    async def test_rejects_more_than_six_stocks(self) -> None:
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        with (
            patch.object(stock_ai_command, "FundamentalCacheManager"),
            patch.object(stock_ai_command, "FundamentalAnalyzer"),
        ):
            stock_ai_command.register_stock_ai_command(bot.tree)
        cmd = bot.tree.get_command("stock_ai")
        interaction = MagicMock()
        interaction.response = MagicMock()
        interaction.response.send_message = AsyncMock()

        await cmd.callback(interaction, symbol="2330,2454,2317,2382,3017,2881,2882")
        interaction.response.send_message.assert_awaited_once()
        sent_text = interaction.response.send_message.call_args.args[0]
        self.assertIn("最多支援 6 檔", sent_text)


if __name__ == "__main__":
    unittest.main()
