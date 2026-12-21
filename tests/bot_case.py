import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import discord
import dotenv


MAIN = Path(__file__).resolve().parents[1] / "main.py"


class BotCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.bot = self.load_bot()

    def load_bot(self):
        spec = importlib.util.spec_from_file_location("bot", MAIN)
        bot = importlib.util.module_from_spec(spec)
        with patch.object(discord.Client, "run") as run, patch.object(dotenv, "load_dotenv") as load:
            spec.loader.exec_module(bot)
            run.assert_not_called()
            load.assert_not_called()
        bot.CONFIG_FILE = str(self.directory / "config.json")
        bot.STATE_FILE = str(self.directory / "state.json")
        bot.initialize_storage()
        return bot
