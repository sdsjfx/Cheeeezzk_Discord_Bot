"""실제 파일이나 외부 서비스에 연결하지 않고 설정, 명령어, API 응답을 검증한다."""

import asyncio
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import discord

from bot_case import BotCase


def interaction():
    return SimpleNamespace(
        guild_id=1, guild=SimpleNamespace(me=object()), user=MagicMock(spec=discord.Member),
        response=AsyncMock(), followup=AsyncMock(), channel_id=42, channel=MagicMock(spec=discord.TextChannel),
    )


class Settings(BotCase):
    def test_startup(self):
        bot = self.bot
        with patch.dict(os.environ, {}, clear=True), patch.object(bot, "load_dotenv"), patch.object(bot.client, "run") as run:
            with self.assertRaisesRegex(SystemExit, "DISCORD_TOKEN"):
                bot.main()
            os.environ["DISCORD_TOKEN"] = "dummy"
            for name, value in (("CHECK_INTERVAL", "0"), ("CM_CHECK_INTERVAL", "-1"), ("CHECK_INTERVAL", "bad")):
                with patch.dict(os.environ, {name: value}), self.assertRaisesRegex(SystemExit, name):
                    bot.main()
            run.assert_not_called()
            bot.main()
            run.assert_called_once_with("dummy", log_formatter=ANY, log_level=logging.INFO)
            self.assertIsInstance(run.call_args.kwargs["log_formatter"], bot.KSTFormatter)
            self.assertEqual((bot.CHECK_INTERVAL, bot.CM_CHECK_INTERVAL), (60, 120))

    def test_kst_console_and_discord_log_at_midnight(self):
        bot = self.bot
        instant = datetime(2026, 12, 20, 15, 5, 7, tzinfo=timezone.utc)
        expected = "[2026-12-21 00:05:07 KST]"
        record = logging.makeLogRecord({"created": instant.timestamp(), "msg": "connected"})
        formatter = bot.KSTFormatter("[%(asctime)s] %(message)s")
        with patch("time.localtime", side_effect=AssertionError("host timezone used")):
            self.assertEqual(formatter.format(record), f"{expected} connected")
        self.assertIn(expected, bot.logger.handlers[0].formatter.format(record))

    def test_log_levels(self):
        bot = self.bot
        with patch.dict(os.environ, {"DISCORD_TOKEN": "dummy"}, clear=True), patch.object(bot, "load_dotenv"), patch.object(bot.client, "run") as run:
            os.environ["LOG_LEVEL"] = "invalid"
            with self.assertRaisesRegex(SystemExit, "LOG_LEVEL"):
                bot.main()
            os.environ["LOG_LEVEL"] = "debug"
            bot.main()
            self.assertEqual(bot.logger.level, logging.DEBUG)
            self.assertEqual(run.call_args.kwargs["log_level"], logging.INFO)

    def test_change_account_and_restart(self):
        bot = self.bot
        bot.save_login_cookies("a", "b", "first")
        bot.state["last_live"]["abc"] = True
        bot.persist_state()
        bot.save_login_cookies(None, None)
        self.assertIsNone(bot.config["NID_AUT"])
        bot.save_login_cookies("c", "d", "first")
        bot.initialize_storage()
        self.assertTrue(bot.state["last_live"]["abc"])
        bot.save_login_cookies("e", "f", "second")
        self.assertFalse(bot.state["last_live"])
        bot.initialize_storage()
        self.assertFalse(bot.state["last_live"])
        self.assertEqual(bot.state["tracking_id"], bot.config["tracking_id"])

    def test_failed_writes_and_retry(self):
        bot = self.bot
        original = Path(bot.CONFIG_FILE).read_bytes()
        with patch.object(bot.os, "replace", side_effect=OSError()):
            self.assertFalse(bot.save_bot_config(notify_channel=123))
            self.assertIsNone(bot.config["notify_channel"])
            self.assertEqual(Path(bot.CONFIG_FILE).read_bytes(), original)
            self.assertFalse(list(self.directory.glob(".json-*.tmp")))
            bot.state["community_initialized"] = True
            bot.persist_state()
            self.assertTrue(bot.pending_state_save)
        bot.persist_state()
        self.assertFalse(bot.pending_state_save)
        self.assertTrue(json.loads(Path(bot.STATE_FILE).read_text(encoding="utf8"))["community_initialized"])

    def test_invalid_storage(self):
        bot = self.bot
        Path(bot.CONFIG_FILE).write_text("{", encoding="utf8")
        Path(bot.STATE_FILE).write_text('{"last_live": 1}', encoding="utf8")
        bot.initialize_storage()
        self.assertEqual(Path(bot.CONFIG_FILE + ".corrupt").read_text(encoding="utf8"), "{")
        self.assertEqual(bot.state["last_live"], {})

    def test_timestamp_and_embed_limits(self):
        bot = self.bot
        for value in (1704067200, "1704067200000", "20240101090000", "2024-01-01T00:00:00Z"):
            self.assertEqual(bot.parse_timestamp_value(value), 1704067200)
        for invalid in (False, "invalid", {}, float("inf")):
            self.assertIsNone(bot.parse_timestamp_value(invalid))
        self.assertLessEqual(len(bot.embed_text("🎮" * 4096, 4096).encode("utf-16-le")), 8192)


class Commands(BotCase):
    async def test_permissions_and_private_denial(self):
        bot = self.bot
        ctx = interaction()
        for flag in ("manage_channels", "manage_guild", "administrator"):
            ctx.user.guild_permissions = discord.Permissions(**{flag: True})
            self.assertTrue(await bot.tree.interaction_check(ctx))
        ctx.guild_id = None
        self.assertFalse(await bot.tree.interaction_check(ctx))
        ctx.guild_id = 1
        ctx.user.guild_permissions = discord.Permissions.none()
        self.assertFalse(await bot.tree.interaction_check(ctx))
        self.assertEqual(ctx.response.send_message.await_count, 2)
        for call in ctx.response.send_message.await_args_list:
            self.assertTrue(call.kwargs["ephemeral"])

    async def test_channel_permissions(self):
        bot = self.bot
        ctx = interaction()
        permissions = discord.Permissions.none()
        ctx.channel.permissions_for.return_value = permissions
        await bot.setchannel.callback(ctx)
        self.assertIsNone(bot.config["notify_channel"])
        permissions.update(view_channel=True, send_messages=True, embed_links=True)
        await bot.setchannel.callback(ctx)
        self.assertEqual(bot.config["notify_channel"], 42)
        self.assertIn("메시지 기록 보기", ctx.response.send_message.call_args.args[0])

    async def test_login_info_logout(self):
        bot = self.bot
        ctx = interaction()
        bot.login_account_info = AsyncMock(side_effect=[
            None, {"loggedIn": False}, {"loggedIn": True, "userIdHash": "id"}, {"loggedIn": True, "nickname": "tester"}
        ])
        for _ in range(2):
            await bot.login.callback(ctx, "a", "b")
            self.assertIsNone(bot.config["NID_AUT"])
        await bot.login.callback(ctx, " a ", " b ")
        self.assertEqual(bot.config["NID_AUT"], "a")
        await bot.info.callback(ctx)
        self.assertIn("tester", [field.value for field in ctx.followup.send.call_args.kwargs["embed"].fields])
        await bot.logout.callback(ctx)
        self.assertIsNone(bot.config["NID_SES"])
        self.assertTrue(all(call.kwargs["ephemeral"] for call in ctx.followup.send.await_args_list))

    async def test_help_and_client_lifecycle(self):
        bot = self.bot
        ctx = interaction()
        await bot.show_help.callback(ctx)
        self.assertIn("`/로그인`", ctx.response.send_message.call_args.args[0])
        bot.tree.sync = AsyncMock(return_value=[SimpleNamespace(name="로그인", id=123)])
        bot.client.wait_until_ready = asyncio.Event().wait
        try:
            await bot.client.setup_hook()
            tasks = [bot.check_task, bot.community_task, bot.replay_task]
            await bot.client.setup_hook()
            self.assertEqual(tasks, [bot.check_task, bot.community_task, bot.replay_task])
            await bot.show_help.callback(ctx)
            self.assertIn("</로그인:123>", ctx.response.send_message.call_args.args[0])
        finally:
            await bot.client.close()
        self.assertTrue(all(task.done() for task in tasks))
        self.assertTrue(bot.session.closed)


class Api(BotCase):
    def response(self, status, data):
        session = self.bot.session = MagicMock(closed=False)
        response = session.get.return_value.__aenter__.return_value
        response.status = status
        response.json = AsyncMock(return_value=data)
        return session

    async def test_api_log_omits_private_data(self):
        bot = self.bot
        session = self.response(200, {"code": 200, "content": {"channelPosts": ["private-post"]}})
        with self.assertLogs(bot.logger, level="DEBUG") as logs:
            await bot.fetch_community_posts("private-aut", "private-ses")
            session.get.side_effect = ValueError("private-error")
            await bot.fetch_community_posts("private-aut", "private-ses")
        text = " ".join(logs.output)
        self.assertIn("HTTP 200", text)
        self.assertIn("ValueError", text)
        self.assertNotIn("private-", text)

    async def test_live_list_validation(self):
        bot = self.bot
        for data in (None, [], {"code": 500}, {"code": 200, "content": {"followingList": {}}}):
            self.response(200, data)
            self.assertIsNone(await bot.fetch_live_followings("a", "b"))
        for page, expected in ((None, True), ({"next": "more"}, False), ("bad", False)):
            self.response(200, {"code": 200, "content": {"followingList": [], "page": page}})
            self.assertEqual(await bot.fetch_live_followings("a", "b"), ([], expected))

    async def test_account_and_redirects(self):
        bot = self.bot
        session = self.response(401, None)
        self.assertEqual(await bot.login_account_info("a", "b"), {"loggedIn": False})
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])
        self.assertIsNone(await bot.fetch_live_followings("a", "b"))
        self.response(200, {"code": 200, "content": {"loggedIn": 1}})
        self.assertIsNone(await bot.login_account_info("a", "b"))

    async def test_api_timeout_and_invalid_community(self):
        bot = self.bot
        session = self.response(200, {"code": 200, "content": {}})
        self.assertIsNone(await bot.fetch_community_posts("a", "b"))
        session.get.side_effect = asyncio.TimeoutError()
        self.assertIsNone(await bot.fetch_live_followings("a", "b"))
        self.assertEqual(await bot.fetch_replay_videos("abc", "a", "b"), [])
