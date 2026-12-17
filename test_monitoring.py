"""Offline checks for the validator lookup, notifications and stall watchdog."""
import io
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from contextlib import ExitStack, contextmanager
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("monitor_bot", ROOT / "bot.py")
bot = importlib.util.module_from_spec(spec)
with patch.dict(os.environ, {"MONAD_TG_BOT_CONFIG": "/dev/null", "PREFER_IPV4": "0"}), \
        patch("subprocess.run"):
    spec.loader.exec_module(bot)


class Monitoring(unittest.TestCase):
    def test_local_public_identity_is_unambiguous_and_reread(self):
        key = "02" + "ab" * 32
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "identity"
            with patch.object(bot, "NODE_PUBKEY_FILE", path), patch.object(bot, "_metrics_text", side_effect=AssertionError):
                self.assertEqual(bot.node_secp(), (None, "pubfile"))
                for record in (f"Secp public key: {key}", f"/backup/public:Secp public key: {key.upper()}"):
                    path.write_text(record + "\nBLS public key: 1234\n")
                    self.assertEqual(bot.node_secp(), (key, None))
                path.write_text(f"Secp public key: {key}\n" * 2)
                self.assertEqual(bot.node_secp(), (None, "many"))
                path.write_text("Secp public key: " + "04" + key[2:])
                self.assertEqual(bot.node_secp(), (None, "nolabel"))

    def test_native_alerts_distinguish_bft_and_rpc(self):
        def alert(service, state="firing"):
            return {"state": state, "labels": {"alertname": "MonadNativeMetricsDown", "service": service,
                                               "severity": "critical"}, "annotations": {"summary": service}}
        for alerts, expected in (([alert("monad-bft"), alert("monad-rpc")], ["monad-bft", "monad-rpc"]),
                                 ([alert("monad-bft", "pending"), alert("monad-rpc")], ["monad-rpc"]),
                                 ([], [])):
            response = io.BytesIO(json.dumps({"status": "success", "data": {"alerts": alerts}}).encode())
            with patch.object(bot.urllib.request, "urlopen", return_value=response):
                self.assertEqual(bot.prometheus_alerts(),
                                 [("MonadNativeMetricsDown:" + service, "critical", service) for service in expected])

    def test_prometheus_failure_and_independent_endpoint_recovery(self):
        bft = ("MonadNativeMetricsDown:monad-bft", "critical", "BFT metrics unavailable")
        rpc = ("MonadNativeMetricsDown:monad-rpc", "critical", "RPC metrics unavailable")
        state = {}
        with ExitStack() as stack:
            def stub(name, value):
                return stack.enter_context(patch.object(bot, name, return_value=value))
            stack.enter_context(patch.object(bot, "SERVICES", []))
            stack.enter_context(patch.object(bot, "_lang", "en"))
            stack.enter_context(patch.object(bot.validator_feed, "poll", return_value=[]))
            stub("validator_lookup", ("unknown", {}))
            stub("get_sync", {"height": 100, "lag": 0})
            stub("waltrace_count", 0)
            stub("get_disk", {"pct": None})
            stub("watchdog_restart_count", None)
            stub("watchdog_alive", (None, None))
            stub("retry_pending", None)
            stub("save_state", None)
            bridge = stub("prometheus_alerts", [])
            sent = stub("broadcast", None)
            for snapshot, active in (([bft, rpc], [bft[0], rpc[0]]), (None, [bft[0], rpc[0]]),
                                     ([rpc], [rpc[0]]), ([], [])):
                bridge.return_value = snapshot
                sent.reset_mock()
                state.pop("last_height", None)
                bot.monitor(state)
                self.assertEqual(state["prom_alerts"], active)
                text = sent.call_args.args[0]
                if snapshot is None:
                    self.assertTrue(state["prom_down"])
                    self.assertNotIn(bft[0], text)
                elif snapshot == [rpc]:
                    self.assertIn(bft[0], text)
                    self.assertNotIn(rpc[0], text)
                elif not snapshot:
                    self.assertIn(rpc[0], text)
                else:
                    self.assertIn(bft[0], text)
                    self.assertIn(rpc[0], text)

    def test_private_atomic_state_for_bot_and_announcement_queue(self):
        from test_mf_announce_watch import maw
        for module, setting in ((bot, "STATE_PATH"), (maw, "STATE")):
            with self.subTest(setting=setting), tempfile.TemporaryDirectory() as directory:
                state = Path(directory) / "state.json"
                with patch.object(module, setting, str(state)):
                    for existing in (False, True):
                        if existing:
                            state.chmod(0o644)
                        module.save_state({"queue": [42]})
                        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
                        self.assertEqual(json.loads(state.read_text()), {"queue": [42]})
                    with self.assertRaises(TypeError):
                        module.save_state({"bad": object()})
                    self.assertEqual(json.loads(state.read_text()), {"queue": [42]})
                    self.assertEqual(list(Path(directory).iterdir()), [state])

    def test_custom_install_directory_and_config_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config.env").write_text("BOT_TOKEN=test-only\n")
            override = root / "other-config"
            override.write_text("BOT_TOKEN=other-test-value\n")
            for overrides in ({}, {"MONAD_TG_BOT_CONFIG": str(override), "MONAD_TG_BOT_STATE": str(root / "other-state"),
                                   "VAL_CACHE": str(root / "other-validator")}):
                with self.subTest(overrides=overrides), patch.dict(os.environ, {"MONAD_BOT_DIR": directory,
                        "PREFER_IPV4": "0", **overrides}, clear=True), patch("subprocess.run"):
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    self.assertEqual(module.TOKEN, "other-test-value" if overrides else "test-only")
                    self.assertEqual(module.STATE_PATH, overrides.get("MONAD_TG_BOT_STATE", str(root / "state.json")))
                    self.assertEqual(module.VAL_CACHE, overrides.get("VAL_CACHE", str(root / "validator.json")))

    def test_malformed_prometheus_response_cannot_clear_firing_alerts(self):
        valid = {"state": "firing", "labels": {"alertname": "HighLag", "severity": "critical"},
                 "annotations": {"summary": "slow"}}
        def read(data):
            response = io.BytesIO(json.dumps(data).encode())
            with patch.object(bot.urllib.request, "urlopen", return_value=response):
                return bot.prometheus_alerts()
        for data in (None, [], {}, {"alerts": None}, {"alerts": [valid, {}]},
                     {"alerts": [{**valid, "labels": []}]}, {"alerts": [{**valid, "annotations": 3}]}):
            with self.subTest(data=data):
                self.assertIsNone(read({"status": "success", "data": data}))
        self.assertEqual(read({"status": "success", "data": {"alerts": []}}), [])
        self.assertEqual(read({"status": "success", "data": {"alerts": [valid]}}), [("HighLag", "critical", "slow")])

    def test_language_and_offset_saved_together_after_poll(self):
        updates = {"ok": True, "result": [{"update_id": 42, "message": {"chat": {"id": 1}, "text": "/lang"}}]}
        with tempfile.TemporaryDirectory() as directory, patch.object(bot, "TOKEN", "fixture"), \
                patch.object(bot, "ALLOWED", {"1"}), patch.object(bot, "_lang", "en"), \
                patch.object(bot, "STATE_PATH", str(Path(directory) / "state.json")), \
                patch.object(bot, "tg", side_effect=[updates, StopIteration]), patch.object(bot, "send"), \
                patch.object(bot, "broadcast"), patch.object(bot, "monitor"):
            bot.save_state({"lang": "en", "pending_alerts": ["fixture"]})
            with self.assertRaises(StopIteration):
                bot.main()
            self.assertEqual(bot.load_state(), {"lang": "ru", "pending_alerts": ["fixture"], "offset": 43})

    def test_transport_error_logs_only_type(self):
        log = io.StringIO()
        with patch.object(bot.urllib.request, "urlopen", side_effect=OSError("private test detail")), \
                patch.object(bot.sys, "stderr", log):
            self.assertIsNone(bot.tg("getUpdates"))
        self.assertIn("OSError", log.getvalue())
        self.assertNotIn("private test detail", log.getvalue())

    def test_stake_metric_domain(self):
        name = "monad_state_node_state_self_stake_bps"
        for value in ("NaN", "+Inf", "-2", "10001", "unreadable"):
            with self.subTest(value=value), patch.object(bot, "_metrics_text", return_value=f"{name} {value}"):
                self.assertEqual(bot.self_stake_bps(), (None, False))
        text = f'{name}_other 0\n{name}{{network="testnet"}} 49 1234'
        with patch.object(bot, "_metrics_text", return_value=text):
            self.assertEqual(bot.self_stake_bps(), (49, True))

    def test_registry_lookup_preserves_unknown(self):
        for missing in (4, 6):
            def read(vid):
                if vid == missing:
                    return None
                return f"{int(vid <= 6):064x}"
            with self.subTest(missing=missing), patch.object(bot, "_get_validator", side_effect=read), \
                    patch.object(bot, "node_secp", return_value=("00" * 33, None)), \
                    patch.object(bot, "_cache_read", return_value={}), patch.object(bot, "_cache_write") as save:
                self.assertEqual(bot.validator_lookup()[0], "unknown")
                save.assert_not_called()

    @contextmanager
    def registry(self, target):
        state = {"top": 450, "target": target, "missing": None, "secp": "key"}
        def record(vid):
            if vid == state["missing"]:
                return None
            return vid if vid <= state["top"] else 0
        with tempfile.TemporaryDirectory() as directory, ExitStack() as mocks:
            mocks.enter_context(patch.object(bot, "VAL_CACHE", str(Path(directory) / "cache.json")))
            mocks.enter_context(patch.object(bot, "VAL_SCAN_BUDGET", 400))
            mocks.enter_context(patch.object(bot, "node_secp", side_effect=lambda: (state["secp"], None)))
            mocks.enter_context(patch.object(bot, "_get_validator", side_effect=record))
            mocks.enter_context(patch.object(bot, "_registered", side_effect=bool))
            mocks.enter_context(patch.object(bot, "_val_secp", side_effect=lambda v: "key" if v == state["target"] else "other"))
            mocks.enter_context(patch.object(bot, "_describe", side_effect=lambda vid, h: {"id": vid}))
            yield state

    def test_registry_resumes_after_budget_and_mid_scan_rpc_outage(self):
        with self.registry(1) as state:
            self.assertEqual(bot.validator_lookup()[1]["scanned"], 400)
            cursor = bot._cache_read()["next_id"]
            self.assertGreater(cursor, 4)
            state["missing"] = cursor - 3
            self.assertEqual(bot.validator_lookup(), ("unknown", {"why": "rpc"}))
            self.assertEqual(bot._cache_read()["next_id"], state["missing"])
            state["missing"] = None
            self.assertEqual(bot.validator_lookup(), ("validator", {"id": 1}))
            self.assertEqual(bot.validator_lookup(), ("validator", {"id": 1}))

    def test_registry_checks_new_ids_before_reporting_absence(self):
        with self.registry(None) as state:
            self.assertEqual(bot.validator_lookup()[0], "unknown")
            state.update(top=451, target=451)
            self.assertEqual(bot.validator_lookup()[0], "unknown")
            self.assertEqual(bot.validator_lookup(), ("validator", {"id": 451}))

    def test_registry_resets_progress_on_key_change_and_shrink(self):
        with self.registry(None) as state:
            self.assertEqual(bot.validator_lookup()[0], "unknown")
            state.update(top=2, target=1)
            self.assertEqual(bot.validator_lookup()[0], "unknown")
            self.assertEqual(bot.validator_lookup(), ("validator", {"id": 1}))
            state.update(top=450, target=450)
            bot._cache_write({"secp": "old-key", "top": 0, "scan_top": 450, "next_id": 2})
            self.assertEqual(bot.validator_lookup(), ("validator", {"id": 450}))

    def test_registry_finishes_negative_scan_and_accepts_legacy_cache(self):
        with self.registry(None) as state:
            self.assertEqual(bot.validator_lookup()[0], "unknown")
            self.assertEqual(bot.validator_lookup()[0], "unknown")
            self.assertEqual(bot.validator_lookup(), ("none", {"top": 450}))
            self.assertEqual(bot._cache_read(), {"secp": "key", "id": None, "top": 450})
            state.update(top=451, target=451)
            self.assertEqual(bot.validator_lookup(), ("validator", {"id": 451}))

    def test_malformed_validator_record(self):
        for reply in ("0x" + "z"*768, "0x" + f"{1:064x}" + "0"*704):
            with self.subTest(reply=reply[:8]), patch.object(bot, "rpc", return_value=reply):
                self.assertIsNone(bot._get_validator(279))

    def test_sync_retains_height_on_bad_timestamp(self):
        with patch.object(bot, "rpc", side_effect=[False, "0xa", {"timestamp": "invalid"}]):
            self.assertEqual(bot.get_sync(), {"syncing": False, "height": 10, "lag": None})

    def test_retry_only_valid_current_recipients(self):
        st = {"pending_alerts": [
            None, {}, {"cid": [], "ts": 995}, {"cid": "active", "ts": "unknown", "text": "broken"},
            {"cid": "active", "ts": 995}, {"cid": "active", "ts": float("nan"), "text": "broken"},
            {"cid": "active", "ts": 1, "text": "expired"},
            {"cid": "removed", "ts": 995, "text": "current"},
            {"cid": "active", "ts": 995, "text": "current"}]}
        with patch.object(bot, "ALLOWED", {"active"}), patch.object(bot, "PENDING_TTL_SEC", 100), \
                patch.object(bot.time, "time", return_value=1000), patch.object(bot, "send", return_value=True) as send:
            bot.retry_pending(st)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(st["pending_alerts"], [])

    def test_retry_keeps_fifo_and_gives_another_chat_a_turn(self):
        now = time.time()
        st = {"pending_alerts": [{"cid": cid, "text": str(i), "ts": now}
                                 for i, cid in enumerate(["A"] * 20 + ["B"])]}
        with patch.object(bot, "ALLOWED", {"A", "B"}), \
                patch.object(bot, "send", side_effect=lambda cid, *a, **kw: cid == "B") as send:
            bot.retry_pending(st)
            self.assertEqual([c.args[0] for c in send.call_args_list], ["A", "B"])
        with patch.object(bot, "ALLOWED", {"A", "B"}), patch.object(bot, "send", return_value=True) as send:
            bot.retry_pending(st)
            self.assertEqual([c.args[1] for c in send.call_args_list],
                             [bot.tr("a_repeat") + str(i) for i in range(20)])
            self.assertEqual(st["pending_alerts"], [])

    def test_retry_rotates_more_chats_than_one_tick_can_service(self):
        ids = [str(i) for i in range(23)]
        st = {"pending_alerts": [{"cid": cid, "text": "test", "ts": time.time()} for cid in ids]}
        with patch.object(bot, "ALLOWED", set(ids)), patch.object(bot, "send", return_value=False) as send:
            bot.retry_pending(st)
            self.assertEqual([c.args[0] for c in send.call_args_list], ids[:20])
            send.reset_mock()
            bot.retry_pending(st)
            self.assertEqual([c.args[0] for c in send.call_args_list[:3]], ids[20:])

    def test_waltrace_command_shows_flood_count_without_watchdog_logs(self):
        with patch.object(bot, "WATCHDOG_LOGS", []), patch.object(bot, "waltrace_count", return_value=0), \
                patch.object(bot, "watchdog_restart_count", return_value=None), \
                patch.object(bot, "last_watchdog_action", return_value=None), \
                patch.object(bot, "watchdog_action_age", return_value=None), \
                patch.object(bot, "watchdog_needs_attention", return_value=None):
            self.assertIn(bot.tr("wd_flood") % 0, bot.fmt_waltrace())

    def test_waltrace_count_distinguishes_empty_log_from_failed_journal(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory) / "journalctl"
            journal.touch(mode=0o700)
            with patch.dict(os.environ, {"PATH": directory + ":" + os.environ["PATH"]}):
                for body, count in (("echo 'no match'", 0), ("echo 'waltrace thread stopped'", 1), ("exit 1", None)):
                    journal.write_text("#!/bin/sh\n" + body + "\n")
                    self.assertEqual(bot.waltrace_count(), count)

    def test_timeout_stops_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "done"
            self.assertEqual(bot.sh_try(f"(sleep 0.3 && touch '{marker}') | cat", timeout=0.05), (False, ""))
            time.sleep(0.4)
            self.assertFalse(marker.exists())


class StallWatchdog(unittest.TestCase):
    def check_stall(self, metric, expect_calls, code=0, start="2020-01-01", restart_rc="0", allow="0",
                    interrupt_rpc=False, role="full-node", ref="ok", syncing="false"):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            def stub(name, body):
                f = d / name
                f.write_text("#!/bin/sh\n" + body + "\n")
                f.chmod(0o700)
            stub("systemctl", 'case "$1" in is-active) echo active;; show) echo "$START";; '
                 'restart) echo "$2" >> "$CALLS"; exit "$RESTART_RC";; *) exit 99;; esac')
            stub("monad-node-role", 'echo "$ROLE_RESPONSE"; '
                 'if [ "$REF" = role_error ] && [ -e "$STATE.ref" ]; then exit 1; fi')
            stub("sleep", "exit 0")
            stub("curl", """case "$*" in
              *reference*eth_chainId*) if [ "$REF" = wrong ]; then v=0x8f; else v=0x279f; fi ;;
              *eth_chainId*) v=0x279f ;;
              *eth_syncing*) echo '{"jsonrpc":"2.0","id":1,"result":'"$SYNCING"'}'; exit ;;
              *reference*eth_blockNumber*)
                if [ -e "$STATE.ref" ] && [ "$REF" != stalled ]; then v=0xd; else v=0xc; fi
                touch "$STATE.ref" ;;
              *eth_blockNumber*) [ "$RPC_UP" = 1 ] || exit 1; v=0xa ;;
              *) [ -z "$METRIC" ] || echo "monad_state_node_state_self_stake_bps $METRIC"
                 if [ "$REF" = stake_change ] && [ -e "$STATE.ref" ]; then echo "monad_state_node_state_self_stake_bps 1"; fi
                 if [ "$REF" = partial ]; then exit 18; fi
                 exit 0 ;;
            esac
            echo '{"jsonrpc":"2.0","id":1,"result":"'"$v"'"}'""")
            state = d / "state"
            state.write_text("10 1 0\n")
            calls = d / "calls"
            env = dict(os.environ, PATH=f"{d}:{os.environ['PATH']}", STATE=str(state),
                       VSTATE=str(d / "old-role"), METRIC=metric, START=start, CALLS=str(calls),
                       RESTART_RC=restart_rc, ALLOW_VALIDATOR_RESTART=allow, RPC_UP="1",
                       ROLE_CHECK=str(d / "monad-node-role"), ROLE_RESPONSE=role, REF=ref,
                       SYNCING=syncing, NET_RPC="http://reference")
            if interrupt_rpc:
                subprocess.run(["bash", str(ROOT / "monad-stall-watchdog")], env={**env, "RPC_UP": "0"},
                               capture_output=True, text=True, timeout=3, check=True)
                self.assertEqual(state.read_text().split()[0], "unknown")
            p = subprocess.run(["bash", str(ROOT / "monad-stall-watchdog")], env=env,
                               capture_output=True, text=True, timeout=3)
            self.assertEqual(p.returncode, code, p.stdout + p.stderr)
            self.assertEqual(calls.read_text().splitlines() if calls.exists() else [], expect_calls)
            if code:
                self.assertNotIn("restarted monad-bft", p.stdout)
                self.assertGreater(int(state.read_text().split()[2]), 1)

    def test_role_controls_restart(self):
        for metric in ("", "NaN", "0.5", "49", "10001"):
            with self.subTest(metric=metric):
                self.check_stall(metric, [])
        self.check_stall("0", ["monad-bft"])
        self.check_stall("0", [], role="unknown")
        self.check_stall("0", [], role="validator-prospective")
        self.check_stall("", [], allow="1")
        self.check_stall("1", [], allow="1")
        self.check_stall("0", [], ref="wrong")
        self.check_stall("0", [], ref="stalled")
        self.check_stall("0", [], syncing="true")

    def test_incomplete_metrics_and_last_minute_role_changes(self):
        for case in ("partial", "role_error", "stake_change"):
            with self.subTest(case=case):
                self.check_stall("0", [], ref=case)

    def test_unknown_start_time(self):
        self.check_stall("0", [], start="")

    def test_failed_restart(self):
        self.check_stall("0", ["monad-bft"], code=1, restart_rc="1")

    def test_rpc_outage_resets_stall_window(self):
        self.check_stall("0", [], interrupt_rpc=True)
