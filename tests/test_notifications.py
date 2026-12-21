"""실제 계정과 디스코드 연결 없이 알림 흐름을 검증한다."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from bot_case import BotCase


def buttons(view):
    return [(item.label, item.url, item.disabled) for item in view.children]


def video(number, created, event=1):
    return {"videoType": "REPLAY", "videoNo": number, "createdDate": created, "liveId": event}


def post(number, created=None):
    return {"comment": {"commentId": number, "createdDate": created, "content": str(number)}}


class Notifications(BotCase):
    def setUp(self):
        super().setUp()
        self.bot.save_bot_config(notify_channel=10, tracking_id="test")
        self.messages = {}
        self.channel = SimpleNamespace(id=10, send=AsyncMock(side_effect=self.send),
                                       fetch_message=AsyncMock(side_effect=self.messages.__getitem__))
        self.missing = set()
        self.now = int(time.time())
        self.opened = self.now - 3600
        self.connect()

    def connect(self):
        bot = self.bot
        bot.client.get_channel = lambda number: self.channel if number == self.channel.id else None
        bot.fetch_live_followings = AsyncMock(return_value=([], True))
        bot.fetch_live_detail = AsyncMock(return_value=None)
        bot.fetch_replay_videos = AsyncMock(return_value=[])
        bot.fetch_community_posts = AsyncMock(return_value=[])

    def restart(self):
        self.bot = self.load_bot()
        self.connect()

    def send(self, *, embed, view=None):
        message = SimpleNamespace(id=len(self.messages) + 1, view=view, embed=embed, edit=AsyncMock())
        self.messages[message.id] = message
        return message

    async def live(self, event=1):
        bot = self.bot
        items = []
        if event:
            items.append({"channelId": "abc", "liveId": event, "liveInfo": {"liveTitle": "title"},
                          "channel": {"channelName": "name", "personalData": {"following": {"notification": True}}}})
            bot.fetch_live_detail.return_value = {"status": "OPEN", "liveId": event, "openDate": self.opened}
        bot.fetch_live_followings.return_value = items, True
        await bot.poll_live(bot.config, bot.state, self.channel, self.missing)

    async def end(self, detail=True):
        self.bot.fetch_live_detail.return_value = (
            {"status": "CLOSE", "liveId": 1, "closeDate": self.now - 60} if detail else None
        )
        await self.live(None)
        await self.live(None)

    async def replay(self, *items):
        bot = self.bot
        bot.fetch_replay_videos.return_value = list(items)
        await bot.poll_replays(bot.config, bot.state)

    async def community(self, items):
        bot = self.bot
        bot.fetch_community_posts.return_value = items
        await bot.poll_community(bot.config, bot.state, self.channel)

    async def test_start_end_restart_and_retry(self):
        await self.live()
        start = self.messages[1]
        self.assertEqual([b.label for b in start.view.children], ["방송보기", "채널로 가기"])
        self.restart()
        await self.end()
        end = self.messages[2]
        await self.replay()
        self.assertEqual(buttons(start.edit.call_args.kwargs["view"]), buttons(end.view))
        self.assertTrue(end.view.children[0].disabled)
        self.assertEqual(list(start.edit.call_args.kwargs), ["view"])
        start.edit.side_effect = RuntimeError()
        await self.replay(video(2, self.now), video(3, self.now, 99))
        self.assertEqual(end.edit.await_count, 1)
        self.restart()
        start.edit.side_effect = None
        await self.replay()
        self.assertEqual(end.edit.await_count, 1)
        self.assertEqual(start.edit.await_count, 3)
        await self.replay(video("2", self.now), video(1, self.now - 10), video(1, self.now - 10))
        for message in (start, end):
            view = message.edit.call_args.kwargs["view"]
            self.assertEqual(buttons(view), [
                ("다시보기 1", "https://chzzk.naver.com/video/1", False),
                ("다시보기 2", "https://chzzk.naver.com/video/2", False),
                ("채널로 가기", "https://chzzk.naver.com/abc", False),
            ])
        await self.replay(video(2, self.now))
        self.assertEqual(end.edit.await_count, 2)
        self.assertEqual(start.edit.await_count, 4)
        self.assertEqual(len(self.messages), 2)

    async def test_long_live_and_missing_close(self):
        self.opened = self.now - 18 * 3600
        await self.live()
        await self.replay(video(1, self.now - 200), video(2, self.opened + 10))
        self.messages[1].edit.assert_not_awaited()
        await self.end(detail=False)
        self.assertTrue(self.messages[2].view.children[0].url.endswith("/video/1"))
        await self.replay(video(3, self.now, None))
        self.messages[2].edit.assert_not_awaited()
        self.bot.fetch_live_detail.return_value = {"liveId": 1, "closeDate": self.now - 60}
        await self.replay(video(3, self.now, None))
        self.assertEqual(len(self.messages[2].edit.call_args.kwargs["view"].children), 3)

    async def test_next_broadcast_and_deleted_start(self):
        await self.live()
        self.opened = self.now - 30
        await self.live(2)
        self.messages[1].edit.side_effect = discord.NotFound(SimpleNamespace(status=404, reason="gone"), "")
        await self.replay(video(10, self.now, 2), video(12, self.now, None), video(11, self.now, 1))
        view = self.messages[2].edit.call_args.kwargs["view"]
        self.assertEqual(len(view.children), 2)
        self.assertTrue(view.children[0].url.endswith("/video/11"))
        self.messages[3].edit.assert_not_awaited()
        await self.replay()
        self.assertEqual(self.messages[1].edit.await_count, 1)

    async def test_community_embed_created_time(self):
        await self.community([])
        # 모두 한국 시각 2024-01-01 18:30:00을 나타낸다.
        values = [
            "202401011830", 202401011830, "20240101183000", 20240101183000.0,
            20240101183000123, "2024-01-01 18:30:00", "2024-01-01T09:30:00Z",
            "2024-01-01T18:30:00.123+09:00", 1704101400, "1704101400123",
        ]
        await self.community([post(index, value) for index, value in enumerate(values, 1)])
        self.assertEqual(len(self.messages), len(values))
        for message in self.messages.values():
            with self.subTest(post=message.embed.description):
                fields = {field.name: field.value for field in message.embed.fields}
                self.assertEqual(fields.get("작성시간"), "<t:1704101400:t>")

    async def test_community_rejects_invalid_time_without_losing_post(self):
        await self.community([])
        invalid = [None, True, 0, "202402301830", "20240101256100", "2024-01-01", "bad", 9999999999]
        await self.community([post(index, value) for index, value in enumerate(invalid, 1)])
        self.assertEqual(len(self.messages), len(invalid))
        for message in self.messages.values():
            self.assertNotIn("작성시간", [field.name for field in message.embed.fields])

    async def test_community_baseline_sort_and_restart(self):
        await self.community(None)
        await self.community([{}])
        self.assertFalse(self.bot.state["community_initialized"])
        await self.community([post(1)])
        self.channel.send.assert_not_awaited()
        self.restart()
        await self.community([post(3, self.now), post("1"), post(2, self.now - 1), post("2"), post(4)])
        self.assertEqual([msg.embed.description for msg in self.messages.values()], ["2", "3", "4"])
        self.restart()
        await self.community([post(2), post("3"), post("4")])
        self.assertEqual(len(self.messages), 3)

    async def test_empty_baseline_and_delivery_failure(self):
        await self.community([])
        self.restart()
        self.channel.send.side_effect = RuntimeError()
        await self.community([post(10)])
        self.channel.send.side_effect = self.send
        await self.community([post(10)])
        self.assertEqual(len(self.messages), 1)

    async def test_previous_tracker_and_time_window(self):
        tracker = {
            "channel_id": "abc", "notify_channel_id": 10, "message_id": 1,
            "expires_at": self.now + 5, "close_ts": self.now - 1300,
            "replay_urls": ["https://chzzk.naver.com/video/1"],
        }
        self.bot.state["replay_tracking"]["old"] = tracker
        end = self.send(embed=None)
        await self.replay(video(1, self.now - 1300), video(2, self.now - 100), video(3, self.now - 99))
        self.assertEqual(len(end.edit.call_args.kwargs["view"].children), 3)
        self.assertEqual(set(tracker["videos"]), {"1", "2"})
        tracker["expires_at"] = self.now - 3600
        await self.replay(video(4, self.now - 101))
        self.assertFalse(self.bot.state["replay_tracking"])
        self.assertEqual(end.edit.await_count, 1)

    async def test_button_limit_and_account_switch(self):
        await self.live()
        await self.end()
        await self.replay(*(video(n, self.now) for n in range(1, 30)))
        for message in self.messages.values():
            view = message.edit.call_args.kwargs["view"]
            self.assertEqual(len(view.children), 25)
            self.assertEqual(view.children[-1].label, "채널로 가기")
            message.edit.reset_mock()

        async def switch(*args):
            self.bot.save_bot_config(tracking_id="other")
            return [video(30, self.now - 20)]

        self.bot.fetch_replay_videos.side_effect = switch
        await self.replay()
        self.assertFalse(self.bot.state["replay_tracking"])
        for message in self.messages.values():
            message.edit.assert_not_awaited()

    async def test_live_snapshot_and_disabled_notifications(self):
        await self.live()
        await self.live()
        self.assertEqual(len(self.messages), 1)
        bot = self.bot
        for snapshot in (([], True), None, ([], True), ([], False), ([], True), ([{}], True)):
            bot.fetch_live_followings.return_value = snapshot
            await bot.poll_live(bot.config, bot.state, self.channel, self.missing)
            self.assertTrue(bot.state["last_live"]["abc"])
        item = {"channelId": "abc", "channel": {"personalData": {"following": {"notification": False}}}}
        bot.fetch_live_followings.return_value = [item], True
        await bot.poll_live(bot.config, bot.state, self.channel, self.missing)
        self.assertFalse(bot.state["last_live"])
        self.assertEqual(len(self.messages), 1)

    async def test_live_retry_and_restart(self):
        self.channel.send.side_effect = RuntimeError()
        await self.live()
        self.assertFalse(self.bot.state["last_live"])
        self.channel.send.side_effect = self.send
        await self.live()
        self.restart()
        await self.live()
        self.assertEqual(len(self.messages), 1)
        self.channel.send.side_effect = RuntimeError()
        await self.end()
        self.assertTrue(self.bot.state["last_live"]["abc"])
        self.channel.send.side_effect = self.send
        await self.live(None)
        self.assertEqual(len(self.messages), 2)

    async def test_one_failed_notification_does_not_block_other_channels(self):
        await self.live()
        bot = self.bot
        item = bot.fetch_live_followings.return_value[0][0]
        item["liveInfo"] = {"liveTitle": "new", "liveCategoryValue": "game"}
        bot.fetch_live_detail.return_value["tags"] = ["tag"]
        bot.fetch_live_followings.return_value = [item, dict(item, channelId="def")], True
        self.channel.send.side_effect = [RuntimeError(), SimpleNamespace(id=42)]
        await bot.poll_live(bot.config, bot.state, self.channel, self.missing)
        self.assertTrue(bot.state["last_live"]["def"])
        self.assertEqual(bot.state["last_title"]["abc"], "title")
        self.channel.send.side_effect = self.send
        await bot.poll_live(bot.config, bot.state, self.channel, self.missing)
        self.assertEqual([field.name for field in self.messages[2].embed.fields], ["제목", "카테고리", "태그"])
        self.assertEqual(bot.state["last_title"]["abc"], "new")

    async def test_cancelled_send_propagates(self):
        self.channel.send.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.live()
        self.assertFalse(self.bot.state["last_live"])

    async def test_tag_only_change_and_retry(self):
        await self.live()
        bot = self.bot
        record = bot.state["live_replay_links"]["abc"]
        await self.live()
        self.assertEqual(bot.fetch_live_detail.await_count, 1)
        record["tags_checked_at"] = self.now - bot.TAG_CHECK_INTERVAL
        bot.fetch_live_detail.return_value = None
        await bot.poll_live(bot.config, bot.state, self.channel, self.missing)
        self.assertEqual(len(self.messages), 1)
        bot.fetch_live_detail.return_value = {"liveId": 1, "tags": ["music", "chat"]}
        await bot.poll_live(bot.config, bot.state, self.channel, self.missing)
        self.assertEqual([field.name for field in self.messages[2].embed.fields], ["태그"])
        bot.fetch_live_followings.return_value[0][0]["liveInfo"]["tags"] = ["chat", "music"]
        await bot.poll_live(bot.config, bot.state, self.channel, self.missing)
        self.assertEqual(len(self.messages), 2)

    async def test_notification_logs(self):
        with self.assertLogs(self.bot.logger, level="DEBUG") as logs:
            await self.live()
            await self.end()
            await self.replay(video(42, self.now))
            await self.community([])
            await self.community([post(51, self.now)])
            await self.community([post(51, self.now)])
        text = "\n".join(logs.output)
        for expected in ("목록 1개", "첫 누락", "종료 알림 전송", "새 영상 1개",
                         "시작 알림 버튼 갱신", "종료 알림 버튼 갱신",
                         "신규 1건 | 전송 1건 | 실패 0건", "신규 0건 | 전송 0건"):
            self.assertIn(expected, text)
