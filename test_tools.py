"""Telegram calls are isolated from live chats and the update service."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

with patch.dict(os.environ, {"MONAD_TG_BOT_CONFIG": "/dev/null", "PREFER_IPV4": "0"}):
    import bot


def sample(**values):
    row = dict(installed="1.0.0", latest="1.1.0", status="recommended",
               integrity="verified", watchdog="match")
    row.update(values)
    return row


class Tools(unittest.TestCase):
    def test_button_and_language(self):
        for lang, caption in (("ru", "Обновления"), ("en", "Tool updates"), ("de", "Tool-Updates")):
            with patch.object(bot, "_lang", lang):
                buttons = json.loads(bot.keyboard())["inline_keyboard"]
                self.assertTrue(any(caption in i["text"] and i["callback_data"] == "tools"
                                    for row in buttons for i in row))

    def test_no_untrusted_commands(self):
        with tempfile.TemporaryDirectory() as d, patch.object(bot, "TOOLS_PATH", Path(d)):
            (Path(d) / "tools-release.json").write_text("{}")
            with patch("subprocess.run") as run:
                self.assertEqual(bot.tools_check()["integrity"], "unknown")
                run.assert_not_called()

    def test_no_checkout(self):
        with tempfile.TemporaryDirectory() as d, patch.object(bot, "TOOLS_PATH", Path(d)):
            self.assertFalse(bot.tools_alerts({}, 10))
            self.assertIn("MONAD_TOOLS_DIR", bot.tools_status(bot.tools_check()))

    def test_only_authorized_button_or_command(self):
        with patch.object(bot, "ALLOWED", {"42"}), patch.object(bot, "tools_check", return_value=sample()) as call, \
                patch.object(bot, "tg", return_value={"ok": True}), patch.object(bot, "send") as send:
            bot.handle({"chat": {"id": 22}, "text": "/tools"})
            bot.handle_callback({"id": "1", "from": {"id": 22}, "data": "tools"})
            call.assert_not_called()
            bot.handle({"chat": {"id": 42}, "text": "/tools"})
            bot.handle_callback({"id": "2", "from": {"id": 42}, "data": "tools"})
            self.assertEqual(call.call_count, 2)
            self.assertIn("v1.1.0", send.call_args[0][1])

    def test_alerts_and_recovery(self):
        st = {}
        with patch.object(bot, "tools_check", return_value=sample()) as call:
            self.assertEqual(len(bot.tools_alerts(st, 0)), 1)
            self.assertFalse(bot.tools_alerts(st, 123))
            call.assert_called_once()
            self.assertFalse(bot.tools_alerts(st, 3600))
            call.return_value = sample(status="critical")
            self.assertTrue(bot.tools_alerts(st, 7200))
            call.return_value = sample(status="unknown")
            self.assertFalse(bot.tools_alerts(st, 10800))
            call.return_value = sample(status="current")
            self.assertFalse(bot.tools_alerts(st, 14400))
            self.assertNotIn("tools_alert", st)
            call.return_value = sample(watchdog="different", status="current")
            self.assertTrue(bot.tools_alerts(st, 18000))
