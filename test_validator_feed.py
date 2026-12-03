import http.client
import io
import json
import unittest
from unittest.mock import patch

import validator_feed as feed


KEY = "02" + "a1" * 32
NOW = 1800000000


def snapshot(now, status="green", codes=(), member=True, window="in", sync=True):
    row = {"id": 279, "secp": KEY.upper(), "name": "example",
           "metrics": {"in_sync": sync}, "rotation": {"window": window},
           "compliance": {"status": status, "reasons": [{"code": c, "name": c} for c in codes]},
           "staking": {"in_consensus": member, "in_snapshot": False}}
    return {"network": "testnet", "chain_id": "10143", "published_at_epoch": now,
            "fetched_at_epoch": now - 1, "count": 1, "validators": [row]}


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.st = {}
        self.now = NOW

    def tick(self, doc, now=None):
        if now is None:
            now = self.now
            self.now += feed.POLL
        with patch.object(feed, "fetch", side_effect=doc if isinstance(doc, Exception) else None,
                          return_value=doc):
            return feed.poll(self.st, "testnet", KEY, "ru", now)

    def test_realistic_baseline_and_no_poll_before_due(self):
        self.assertEqual(self.tick(snapshot(NOW)), [])
        row = self.st["validator_feed"]["row"]
        self.assertTrue(row["member"])
        with patch.object(feed, "fetch", side_effect=AssertionError("unexpected request")):
            self.assertEqual(feed.poll(self.st, "testnet", KEY, "ru", NOW + 299), [])
            self.assertEqual(feed.poll({}, "", "", "ru", NOW), [])

    def test_equivalent_timestamp_formats(self):
        legacy = snapshot(NOW)
        current = dict(legacy)
        current["published_at_ts"] = current.pop("published_at_epoch")
        current["generated_at_ts"] = current.pop("fetched_at_epoch")
        expected = feed.parse(legacy, "testnet", KEY, NOW, None)
        self.assertEqual(expected["published"], NOW)
        self.assertEqual(expected["fetched"], NOW - 1)
        for doc in (current, {**legacy, **current}):
            self.assertEqual(feed.parse(doc, "testnet", KEY, NOW, None), expected)

    def test_exact_future_and_staleness_boundaries(self):
        for offset, age, error in ((60, 0, None), (61, 0, "invalid"),
                                   (0, 1200, None), (0, 1201, "stale")):
            doc = snapshot(NOW)
            doc.update(published_at_epoch=NOW + offset, fetched_at_epoch=NOW - age)
            with self.subTest(offset=offset, age=age):
                if error:
                    with self.assertRaisesRegex(feed.FeedError, error):
                        feed.parse(doc, "testnet", KEY, NOW, None)
                else:
                    self.assertEqual(feed.parse(doc, "testnet", KEY, NOW, None)["fetched"], NOW - age)

    def test_invalid_stale_and_older_timestamp_pairs(self):
        legacy = snapshot(NOW)
        previous = feed.parse(legacy, "testnet", KEY, NOW, None)
        base = dict(legacy)
        del base["published_at_epoch"], base["fetched_at_epoch"]
        valid = {"published_at_ts": NOW, "generated_at_ts": NOW - 1}
        for fields, issue in [
                ({}, "invalid"),
                ({"published_at_ts": NOW}, "invalid"),
                ({"generated_at_ts": NOW - 1, "published_at_epoch": NOW}, "invalid"),
                ({**valid, "published_at_epoch": NOW - 2, "fetched_at_epoch": NOW - 3}, "invalid"),
                ({**valid, "generated_at_ts": None}, "invalid"),
                ({**valid, "generated_at_ts": True}, "invalid"),
                ({**valid, "published_at_ts": str(NOW)}, "invalid"),
                ({**valid, "published_at_ts": NOW + 61}, "invalid"),
                ({**valid, "generated_at_ts": NOW + 1}, "invalid"),
                ({**valid, "generated_at_ts": NOW - feed.MAX_AGE - 1}, "stale"),
                ({**valid, "published_at_ts": NOW - 1}, "older"),
                ({**valid, "generated_at_ts": NOW - 2}, "older")]:
            with self.subTest(fields=fields), self.assertRaisesRegex(feed.FeedError, issue):
                feed.parse({**base, **fields}, "testnet", KEY, NOW, previous)

    def test_persisted_alert_clears_once_on_new_format_and_legacy_can_follow(self):
        self.tick(snapshot(NOW))
        self.tick({})
        self.assertIn("некорректный снимок", self.tick({})[0])
        self.st = json.loads(json.dumps(self.st))
        doc = snapshot(self.now)
        doc["published_at_ts"] = doc.pop("published_at_epoch")
        doc["generated_at_ts"] = doc.pop("fetched_at_epoch")
        self.assertEqual(self.tick(doc), ["✅ MonadInfra · testnet · внешние данные: снова доступны"])
        state = self.st["validator_feed"]
        self.assertNotIn("issue", state)
        self.assertEqual(state["failures"], 0)
        self.assertEqual(state["row"]["fetched"], doc["generated_at_ts"])
        self.assertEqual(self.tick(doc), [])
        self.assertEqual(self.tick(snapshot(self.now)), [])

    def test_compliance_transitions_including_changed_reasons_and_recovery(self):
        self.assertEqual(self.tick(snapshot(NOW)), [])
        for status, codes, expected in [
            ("amber", ["wrong_version"], "рекомендованной"),
            ("red", ["no_metrics"], "нет метрик"),
            ("red", ["out_of_sync"], "нода отстаёт"),
            ("red", ["out_of_sync"], None),
            ("dark", ["decommissioned"], "вывод из эксплуатации"),
            ("green", [], "✅")]:
            alerts = self.tick(snapshot(self.now, status, codes))
            if expected: self.assertIn(expected, alerts[0])
            else: self.assertEqual(alerts, [])

    def test_unhealthy_first_snapshot_and_unknown_reason(self):
        doc = snapshot(NOW, "red", ["new_reason"])
        doc["validators"][0]["compliance"]["reasons"][0]["name"] = "Example failure"
        self.assertIn("Example failure", self.tick(doc)[0])
        for lang in ("ru", "de", "en"):
            self.assertIn("Example failure", feed.describe(self.st["validator_feed"], lang, NOW))

    def test_membership_vs_snapshot_and_rotation_context(self):
        self.tick(snapshot(NOW))
        doc = snapshot(self.now, member=True)
        doc["validators"][0]["staking"]["in_snapshot"] = True
        self.assertEqual(self.tick(doc), [])
        alerts = self.tick(snapshot(self.now, member=False, window="out", sync=True))
        self.assertEqual(len(alerts), 1)
        for part in ("ℹ️", "набор: вне", "ротации: вне", "синхронизация: да"):
            self.assertIn(part, alerts[0])
        self.assertIn("набор: внутри", self.tick(snapshot(self.now, member=True))[0])
        self.assertIn("нет данных", self.tick(snapshot(self.now, window=None, sync=None))[0])

    def test_stale_fetch_with_republished_file_does_not_apply_bad_health(self):
        self.tick(snapshot(NOW))
        doc = snapshot(self.now, "red", ["no_metrics"], False, "out")
        doc["fetched_at_epoch"] = self.now - feed.MAX_AGE - 1
        self.assertIn("старше", self.tick(doc)[0])
        self.assertEqual(self.tick(doc), [])
        self.assertEqual(self.st["validator_feed"]["row"]["status"], "green")
        # state survives restarts and re-reading the same stale data
        self.st = json.loads(json.dumps(self.st))
        self.assertEqual(self.tick(doc), [])
        self.assertIn("снова доступны", self.tick(snapshot(self.now))[0])

    def test_download_failure_dedup_and_recovery_plus_real_transition(self):
        self.tick(snapshot(NOW))
        self.assertEqual(self.tick(TimeoutError()), [])
        self.assertIn("загрузить", self.tick(http.client.IncompleteRead(b""))[0])
        self.assertEqual(self.tick(OSError()), [])
        alerts = self.tick(snapshot(self.now, "red", ["no_metrics"]))
        self.assertEqual(len(alerts), 2)
        self.assertIn("снова доступны", alerts[0])
        self.assertIn("red", alerts[1])

    def test_bad_or_wrong_rows_do_not_replace_last_good_sample(self):
        self.tick(snapshot(NOW))
        good = self.st["validator_feed"]["row"]
        for attr, value, expected in [
                ("chain_id", "143", "invalid"), ("network", "mainnet", "invalid"),
                ("count", 2, "invalid"), ("published_at_epoch", NOW+999, "invalid"),
                ("published_at_epoch", NOW-3, "invalid"), ("validators", [], "invalid")]:
            doc = snapshot(NOW)
            doc[attr] = value
            with self.subTest(attr=attr), self.assertRaisesRegex(feed.FeedError, expected):
                feed.parse(doc, "testnet", KEY, NOW, good)
        doc = snapshot(NOW)
        doc["validators"][0]["secp"] = "03" + "11" * 32
        self.assertEqual(self.tick(doc), [])
        self.assertIn("ключ валидатора", self.tick(doc)[0])
        self.assertEqual(self.st["validator_feed"]["row"], good)
        doc = snapshot(NOW)
        doc["validators"] *= 2
        doc["count"] = 2
        with self.assertRaisesRegex(feed.FeedError, "invalid"):
            feed.parse(doc, "testnet", KEY, NOW, good)
        fresh = self.now
        self.assertIn("снова доступны", self.tick(snapshot(fresh))[0])
        self.assertEqual(self.tick(snapshot(fresh - 1)), [])
        self.assertIn("ранний", self.tick(snapshot(fresh - 1))[0])

    def test_cadence_and_degraded_display_even_if_bot_was_offline(self):
        self.tick(snapshot(NOW))
        for lang, part in [("ru", "старше"), ("en", "older"), ("de", "älter")]:
            self.assertIn(part, feed.describe(self.st["validator_feed"], lang, NOW+feed.MAX_AGE+2))
        with patch.object(feed.urllib.request, "urlopen", return_value=io.BytesIO(b" "*(feed.MAX_BYTES+1))):
            with self.assertRaisesRegex(feed.FeedError,"invalid"):
                feed.fetch("testnet")

    def test_mainnet_window_optional(self):
        doc = snapshot(NOW)
        doc.update(network="mainnet", chain_id="143")
        doc["validators"][0]["rotation"] = {"static": False}
        self.assertEqual(feed.parse(doc,"mainnet",KEY,NOW,None)["window"], "unknown")

    def test_monitor_calls_provider_and_delivers_even_on_provider_error(self):
        from test_monitoring import bot
        from contextlib import ExitStack
        for error in (False,True):
            with self.subTest(error=error), ExitStack() as stack:
                def stub(name, value):
                    return stack.enter_context(patch.object(bot, name, return_value=value))
                stub("validator_lookup",("unknown", {}))
                stack.enter_context(patch.object(bot,"SERVICES",[]))
                stub("get_sync", {"height":None,"lag":None})
                stub("get_disk",{"pct":None});stub("sh_try",(False,""))
                stub("watchdog_restart_count",None);stub("watchdog_alive",(None,None))
                stub("watchdog_needs_attention",False);stub("prometheus_alerts",[])
                stub("retry_pending",None); saved=stub("save_state",None); sent=stub("broadcast",None)
                feed_call=stack.enter_context(patch.object(feed,"poll",side_effect=ValueError("fixture") if error else None,return_value=["external notice"]))
                bot.monitor({})
                self.assertTrue(feed_call.called and saved.called and sent.called)
                self.assertIn("RPC", sent.call_args.args[0])
                self.assertEqual("external notice" in sent.call_args.args[0],not error)

    def test_validator_command_appends_cached_view_without_external_fetch(self):
        from test_monitoring import bot
        self.tick(snapshot(NOW))
        with patch.object(bot,"FEED_NETWORK","testnet"), patch.object(bot,"FEED_SECP",KEY), \
             patch.object(bot,"fmt_validator",return_value="local"), patch.object(bot,"load_state",return_value=self.st), \
             patch.object(bot,"send") as send, patch.object(feed,"fetch",side_effect=AssertionError):
            bot.dispatch(1,"validator")
            self.assertIn("local\n\nMonadInfra",send.call_args.args[1])
