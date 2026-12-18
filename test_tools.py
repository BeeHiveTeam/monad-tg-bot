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

    def test_install_offer_once_until_installed(self):
        with tempfile.TemporaryDirectory() as d, patch.object(bot, "TOOLS_PATH", Path(d)/"tools"), \
                patch.object(bot.tools_feed, "report") as check:
            st = {}
            notice, = bot.tools_alerts(st, 0)
            self.assertIn(bot.TOOLS_GUIDE, notice)
            self.assertIn("MONAD_TOOLS_DIR", notice)
            bot.TOOLS_PATH.mkdir()
            st = json.loads(json.dumps(st))
            self.assertEqual(bot.tools_alerts(st, 86400), [])
            check.assert_not_called()
            (bot.TOOLS_PATH/"VERSION").write_text("1.0.0")
            check.return_value = sample(status="current", latest="1.0.0")
            self.assertFalse(bot.tools_alerts(st, 90000))
            self.assertNotIn("tools_alert", st)
            check.return_value = sample(status="critical")
            self.assertIn("releases/tag/", bot.tools_alerts(st, 93600)[0])

    def test_install_offer_localized_and_manual(self):
        with tempfile.TemporaryDirectory() as d, patch.object(bot, "TOOLS_PATH", Path(d)), \
                patch.object(bot, "ALLOWED", {"42"}), patch.object(bot, "send") as send, \
                patch.object(bot.tools_feed, "download") as download, patch("subprocess.run") as run:
            for lang, verb in (("en","Install"), ("ru","Установите"), ("de","Installieren")):
                with patch.object(bot, "_lang", lang):
                    bot.handle({"chat":{"id":42}, "text":"/tools"})
                    text = send.call_args.args[1]
                    self.assertIn(verb, text)
                    self.assertIn("https://github.com/BeeHiveTeam/monad-tools#quick-start", text)
                    self.assertNotIn(d, text)
            run.assert_not_called()
            download.assert_not_called()

    def test_damaged_or_invalid_path_is_not_missing(self):
        with tempfile.TemporaryDirectory() as d, patch.object(bot, "TOOLS_PATH", Path(d)):
            (Path(d)/"VERSION").write_text("1.0.0")
            alert, = bot.tools_alerts({}, 0)
            self.assertNotIn(bot.TOOLS_GUIDE, alert)
            self.assertEqual(bot.tools_check()["integrity"], "unknown")
            with patch.object(Path, "lstat", side_effect=PermissionError):
                self.assertNotIn(bot.TOOLS_GUIDE, bot.tools_status(bot.tools_check()))
            with patch.object(bot, "TOOLS_PATH", Path("relative")):
                self.assertNotIn(bot.TOOLS_GUIDE, bot.tools_status(bot.tools_check()))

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

    def test_check_now_presentation_and_throttling(self):
        with patch.object(bot, "ALLOWED", {"42"}), patch.object(bot, "CB_SEEN", {}), \
                patch.object(bot, "_last_manual_check", None), patch.object(bot, "send") as send, \
                patch.object(bot, "tg", return_value={"ok": True}), \
                patch.object(bot, "tools_check", return_value=sample(checked=3600)) as check:
            cb = {"data": "tools_refresh", "message": {"chat": {"id": 42, "type": "private"}},
                  "from": {"id": 77}}
            bot.handle_callback(cb)
            bot.handle({"chat": {"id": 77}, "text": "/tools_refresh"})
            check.assert_not_called()
            cb["from"]["id"] = 42
            bot.handle_callback(cb)
            check.assert_called_once_with(refresh=True)
            self.assertIn("01:00:00 UTC", send.call_args.args[1])
            bot.handle({"chat": {"id": 42}, "text": "/tools_refresh"})
            self.assertIn("30", send.call_args.args[1])
            check.assert_called_once()
            for lang in ("ru", "en", "de"):
                with patch.object(bot, "_lang", lang):
                    rows = json.loads(bot.keyboard())["inline_keyboard"]
                    self.assertIn([bot.tools_refresh_button()], rows)
                    text = bot.tools_status(sample(checked=3600, source="stale"))
                    for label in bot.TOOLS_TIMING[lang][1:3]:
                        self.assertIn(label, text)

    def test_hourly_feed_and_last_success(self):
        feed = bot.tools_feed
        with tempfile.TemporaryDirectory() as d, patch.object(feed, "cache_dir", return_value=Path(d)), \
                patch.object(feed, "download", return_value=b'{"version":"1.0.1"}') as download, \
                patch.object(feed, "verified", side_effect=json.loads), patch.object(feed, "offline", return_value=False), \
                patch.object(feed.time, "time", return_value=10000) as clock:
            cli = Path(d) / "feed.json"
            original = json.dumps(dict(attempt=9900, ok=True, manifest='{"version":"1.0.0"}'))
            cli.write_text(original)
            self.assertEqual(feed.latest()[1:], ("network", 10000))
            clock.return_value = 13599
            self.assertEqual(feed.latest()[1:], ("cache", 10000))
            download.assert_called_once()
            clock.return_value = 13600
            download.side_effect = TimeoutError()
            self.assertEqual(feed.latest()[1:], ("stale", 10000))
            self.assertEqual(feed.latest()[1:], ("stale", 10000))
            self.assertEqual(download.call_count, 2)
            self.assertEqual(feed.latest(refresh=True, disabled=True), (None, "offline", None))
            download.side_effect = None
            download.return_value = b'{"version":"1.0.0"}'
            self.assertEqual(feed.latest(refresh=True)[1:], ("stale", 10000))
            download.return_value = b'{"version":"1.0.2"}'
            self.assertEqual(feed.latest(refresh=True)[1:], ("network", 13600))
            self.assertEqual(cli.read_text(), original)

    def test_first_failure_has_no_success_time(self):
        feed = bot.tools_feed
        with tempfile.TemporaryDirectory() as d, patch.object(feed, "cache_dir", return_value=Path(d)), \
                patch.object(feed, "download", side_effect=TimeoutError()) as download, \
                patch.object(feed, "offline", return_value=False):
            for _ in range(2):
                self.assertEqual(feed.latest(), (None, "stale", None))
            download.assert_called_once()

    def test_critical_reminder_persists_and_clears(self):
        st = {"tools_attempt": 0}
        with patch.object(bot, "tools_check", return_value=sample(status="critical")) as check:
            self.assertTrue(bot.tools_alerts(st, 0))
            check.assert_called_once_with(refresh=True)
            st = json.loads(json.dumps(st))
            for hour in range(1, 6):
                self.assertFalse(bot.tools_alerts(st, hour * 3600))
            self.assertTrue(bot.tools_alerts(st, 21600))
            check.return_value = sample(status="critical", source="stale")
            self.assertFalse(bot.tools_alerts(st, 43200))
            check.return_value = sample(status="critical")
            self.assertTrue(bot.tools_alerts(st, 46800))
            check.return_value = sample(status="current")
            self.assertFalse(bot.tools_alerts(st, 50400))
            self.assertNotIn("tools_critical_at", st)
            check.return_value = sample()
            self.assertTrue(bot.tools_alerts(st, 54000))
            self.assertFalse(bot.tools_alerts(st, 90000))
