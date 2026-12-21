"""구버전의 JSON 구조를 임시 폴더에 재현해 실제 시작 경로를 검사한다."""

import json
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot_case import BotCase
from migration import needs_migration, version_numbers


class Migration(BotCase):
    def setUp(self):
        super().setUp()
        self.config = Path(self.bot.CONFIG_FILE)
        self.state = Path(self.bot.STATE_FILE)
        self.backups = self.directory / ".migration-backups"
        self.now = int(time.time())
        # 2114543의 config 및 state 기본값과 실제로 기록하는 필드. 버전 키는 없었다.
        self.settings = {"notify_channel": 123, "NID_AUT": "private-aut", "NID_SES": "private-ses"}
        self.history = {
            "last_live": {"abc": True, "ended": False},
            "last_title": {"abc": "title", "ended": "old"},
            "last_category": {"abc": "game"},
            "last_tags": {"abc": ["tag"]},
            "last_live_event_id": {"abc": "7"},
            "live_replay_links": {"abc": {"mid_replay_url": "https://chzzk.naver.com/video/11",
                                          "mid_replay_id": 11}},
            "replay_tracking": {},
            "community_seen_comments": [14, 15, 15],
        }

    def write_pair(self):
        self.bot.save_json(self.config, self.settings)
        self.bot.save_json(self.state, self.history)
        return self.config.read_bytes(), self.state.read_bytes()

    def test_version_boundaries(self):
        self.assertEqual(self.bot.VERSION, "Main_V2.0.0")
        self.assertLess(version_numbers("dev_version_V1.2.9"), version_numbers("dev_version_V1.2.10"))
        self.assertEqual(version_numbers("beta_V1.3.0.1"), (1, 3, 0, 1))
        for label in (r"dev\_version\_V1.2.10", "v1.2.13", "main _ V1.3", "Main_V1.3.0.1"):
            self.assertTrue(needs_migration({"VERSION": label}, self.bot.VERSION))
        for label in ("custom_2.0", "release_2.0.0", "dev_V2.0.0.0"):
            self.assertFalse(needs_migration({"version": label}, self.bot.VERSION))

    def test_refuse_unsupported_versions_before_any_write(self):
        for path, key, label in ((self.settings, "VERSION", "dev_version_V1.2.9"),
                                 (self.history, "storage_version", "2.0.0.1"),
                                 (self.history, "version", "invalid")):
            with self.subTest(label=label), patch.dict(path, {key: label}):
                before = self.write_pair()
                self.assertFalse(self.bot.initialize_storage())
                self.assertEqual(before, (self.config.read_bytes(), self.state.read_bytes()))
                self.assertFalse(self.backups.exists())

    def test_unversioned_129_and_empty_git_template(self):
        # 899f2a2의 상태에는 live_replay_links가 없다.
        self.history.pop("live_replay_links")
        before = self.write_pair()
        self.assertFalse(self.bot.initialize_storage())
        self.assertEqual(before, (self.config.read_bytes(), self.state.read_bytes()))
        self.history = {key: {} for key in ("last_live", "last_title", "last_category", "last_tags")}
        self.write_pair()
        self.assertTrue(self.bot.initialize_storage())
        self.assertEqual(self.bot.state, self.bot.new_state(self.bot.config["tracking_id"]))

    def test_corrupt_state_stops_before_writing_config(self):
        config_bytes, _ = self.write_pair()
        self.state.write_bytes(b"{")
        self.assertFalse(self.bot.initialize_storage())
        self.assertEqual(self.config.read_bytes(), config_bytes)
        self.assertEqual(self.state.read_bytes(), b"{")
        self.assertEqual(self.state.with_suffix(".json.corrupt").read_bytes(), b"{")

    def test_backup_and_idempotent_restart(self):
        bot = self.bot
        before = self.write_pair()
        with self.assertLogs(bot.logger) as logs:
            self.assertTrue(bot.initialize_storage())
        self.assertNotIn("private-", " ".join(logs.output))
        folder, = self.backups.iterdir()
        self.assertEqual(before, ((folder / "config.json").read_bytes(), (folder / "state.json").read_bytes()))
        self.assertEqual(bot.config["notify_channel"], 123)
        self.assertEqual(bot.config["NID_AUT"], self.settings["NID_AUT"])
        self.assertEqual(bot.config["NID_SES"], self.settings["NID_SES"])
        self.assertTrue(bot.config["tracking_id"])
        self.assertEqual(bot.config["tracking_id"], bot.state["tracking_id"])
        for path, data in ((self.config, bot.config), (self.state, bot.state)):
            self.assertEqual(data["storage_version"], "2.0.0")
            self.assertEqual(json.loads(path.read_bytes()), data)
        self.assertEqual(bot.state["last_live"], {"abc": True})
        self.assertEqual(bot.state["community_seen_comments"], ["14", "15"])
        self.assertTrue(bot.state["community_initialized"])
        self.assertEqual(bot.state["live_replay_links"]["abc"]["videos"], {"11": 0})
        previous = bot.config, bot.state
        with patch.object(bot, "save_json", side_effect=AssertionError("unexpected write")):
            self.assertTrue(bot.initialize_storage())
        self.assertEqual((bot.config, bot.state), previous)
        self.assertEqual(list(self.backups.iterdir()), [folder])

    async def test_ongoing_stream_and_community_after_restart(self):
        self.write_pair()
        bot = self.load_bot()
        channel = SimpleNamespace(id=123, send=AsyncMock())
        item = {"channelId": "abc", "liveId": 7,
                "channel": {"personalData": {"following": {"notification": True}}},
                "liveInfo": {"liveTitle": "title", "liveCategoryValue": "game", "tags": ["tag"]}}
        bot.fetch_live_followings = AsyncMock(return_value=([item], True))
        bot.fetch_live_detail = AsyncMock(return_value={"liveId": 7, "openDate": self.now - 72000})
        await bot.poll_live(bot.config, bot.state, channel, set())
        channel.send.assert_not_awaited()
        bot.fetch_community_posts = AsyncMock(return_value=[
            {"comment": {"commentId": 16, "content": "new"}}, {"comment": {"commentId": 15}},
        ])
        await bot.poll_community(bot.config, bot.state, channel)
        channel.send.assert_awaited_once()
        self.assertEqual(channel.send.call_args.kwargs["embed"].description, "new")
        self.assertEqual(self.load_bot().state["community_seen_comments"], ["14", "15", "16"])

    async def test_legacy_end_message_gets_late_video(self):
        # 498123a는 종료 메시지 ID만 저장했다. seen_video_ids 자체는 링크가 아니다.
        url = "https://chzzk.naver.com/video/21"
        record = {"channel_id": "ended", "expires_at": self.now + 900, "seen_video_ids": [20, 21],
                  "message_id": 456, "notify_channel_id": 123, "activated": False,
                  "replay_urls": [url], "replay_url": url, "mid_replay_url": url,
                  "wait_until": self.now - 300, "open_ts": self.now - 72000, "close_ts": self.now - 300}
        key = f"ended:{self.now - 300}:{self.now - 72000}"
        self.history["replay_tracking"] = {key: record, "missing": dict(record, message_id=None),
                                           "expired": dict(record, expires_at=self.now - 1)}
        self.history["live_replay_links"]["abc"]["open_ts"] = self.now - 500
        self.write_pair()
        bot = self.load_bot()
        self.assertEqual(list(bot.state["replay_tracking"]), [key])
        self.assertEqual(bot.state["live_replay_links"]["abc"]["open_ts"], self.now - 500)
        message = SimpleNamespace(edit=AsyncMock())
        channel = SimpleNamespace(fetch_message=AsyncMock(return_value=message))
        bot.client.get_channel = lambda number: channel if number == 123 else None
        bot.fetch_replay_videos = AsyncMock(return_value=[
            {"videoType": "REPLAY", "videoNo": 22, "createdDate": self.now - 100},
        ])
        await bot.poll_replays(bot.config, bot.state)
        channel.fetch_message.assert_awaited_once_with(456)
        message.edit.assert_awaited_once()
        self.assertEqual([btn.url for btn in message.edit.call_args.kwargs["view"].children],
                         [url, "https://chzzk.naver.com/video/22", "https://chzzk.naver.com/ended"])

    async def test_identify_account_before_cookie_refresh(self):
        self.write_pair()
        bot = self.load_bot()
        bot.login_account_info = AsyncMock(return_value={"loggedIn": True, "userIdHash": "first"})
        await bot.identify_saved_account()
        await bot.identify_saved_account()
        bot.login_account_info.assert_awaited_once()
        bot = self.load_bot()
        bot.save_login_cookies("fresh", "session", "first")
        self.assertTrue(bot.state["last_live"])
        bot.save_login_cookies("fresh", "other", "second")
        self.assertFalse(bot.state["last_live"])
        self.assertFalse(bot.state["community_seen_comments"])

    def test_never_adopt_another_tracking_id(self):
        self.settings["tracking_id"] = "first"
        for other in (None, "second"):
            with self.subTest(other=other):
                if other:
                    self.history["tracking_id"] = other
                self.write_pair()
                self.assertTrue(self.bot.initialize_storage())
                self.assertEqual(self.bot.state, self.bot.new_state("first"))

    def test_backup_failure_keeps_originals(self):
        before = self.write_pair()
        with patch("migration.shutil.copyfile", side_effect=PermissionError()):
            self.assertFalse(self.bot.initialize_storage())
        self.assertEqual(before, (self.config.read_bytes(), self.state.read_bytes()))

    def test_interruption_and_resume(self):
        bot = self.bot
        self.write_pair()
        save = bot.save_json

        def fail_state(path, data):
            if path == bot.STATE_FILE:
                raise OSError()
            save(path, data)

        with patch.object(bot, "save_json", side_effect=fail_state):
            self.assertFalse(bot.initialize_storage())
        partial = json.loads(self.config.read_bytes())
        self.assertIn("pending_state_digest", partial)
        original = self.state.read_bytes()
        self.state.write_bytes(original + b" ")
        self.assertFalse(bot.initialize_storage())
        self.assertEqual(self.state.read_bytes(), original + b" ")
        self.state.write_bytes(original)
        self.assertTrue(bot.initialize_storage())
        self.assertEqual(bot.state["tracking_id"], partial["tracking_id"])
        self.assertEqual(bot.state["last_live"], {"abc": True})
        self.assertNotIn("pending_state_digest", json.loads(self.config.read_bytes()))
        self.assertEqual(len(list(self.backups.iterdir())), 1)
